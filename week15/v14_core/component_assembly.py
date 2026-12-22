"""Bind a product-authored vehicle wrapper to a tested V13 Modelica component."""
import ast
from collections import Counter
from datetime import datetime
from difflib import diff_bytes, unified_diff
from hashlib import sha256
import json
import math
import re

from .component_budget import ACTION, MODULES, grant, probe_pass
from .design_followup import object_at, read_response, request, usage
from .design_generation import _adaptive_max_output, mapping
from .design_request import json_bytes, project_model, save_files
from .design_review import load_confirmed_design
from .design_runtime import strict_json
from .design_tools import inside, same_number
from .model_settings import model_settings, streaming_settings
from .source_gate import _mask, check_source, scalar_import_revision
from .source_repair import extract_source
from .sysml_connections import build_sysml_skeleton


MODEL = "V13AssembledVehicle"
LIBRARY = "V13Planar.mo"
ORIGINAL_SYSML = "产品纠错原文.sysml"
SYSML_IMPORT_DIFF = "SysML导入.diff"
NAME = r"[A-Za-z_][A-Za-z_0-9]*"
API = """Modelica 组件 V13Planar.Vehicle 的参数：
nWheels, nFaces, terrainFaces[nFaces], terrainLevels[nFaces+1], bodyMass, lockedPitchInertia,
axleX[nWheels], axleZ[nWheels], radius[nWheels], wheelInertia[nWheels], contactK, contactC,
frictionMu, slipScale, gravity, bodyDamping, pitchDamping, initialBodyX, initialBodyZ,
initialPitch, initialVx, initialVz, initialPitchRate, initialOmega[nWheels]。
输入 driveTorque[nWheels]，正值产生正向滚动。独立的绝对轮组转速 omega[nWheels] 与此扭矩同号。
公开输出 bodyX、bodyZ、pitch、vx、vz、pitchRate、x[]、z[]、omega[]、
supportStep[]、topSupport[]、contactX[]、contactZ[]、contactUp[]、contactTangent[]、
contactNormal[]、compression[]、centerIntrusion[]、netContactX[]、netContactZ[]、
maxCenterIntrusion、maxCompressionRatio、mechanicalEnergy、driveWork、dissipatedEnergy、energyResidualRatio。
normalFront/Rear 取接触点总法力 contactNormal；topSupport 取相应上行支撑竖向合力，单位 N；
contactUp/contactTangent 分别取接触点的法向/切向竖直力分量。无上行支撑时 supportStep 为 0。
V13Planar.mirrorFaces(firstRiserX, gaps, downEntryX) 生成 2*n 由小到大的立面 x，
gaps 是 n-1 个上行相邻竖面间距（包括末两级的特殊间距）。
V13Planar.mirrorLevels(rises) 生成 2*n+1 个对应的水平段高度，rises 是 n 个上行级高。
几何从地面 z=0 开始，紧跟在下行入口右侧的首个水平段比顶部低最后一级的高度。
"""
SYSTEM = f"""从已确认整车设计生成一个可独立加载的 Modelica wrapper，名字为 {MODEL}，
加载依赖 V13Planar 后由 OpenModelica 编译。纯源码，禁止 JSON、代码围栏和说明。
在顶层仅以 数值与观测.parameters 中的精确参数名用独立的 parameter Real 或 Integer 原名 = 十进制数; 声明全部数值映射，stepCount 必须是 Integer（前后主轮对称时共享 wheelInertiaMain，三轮惯量数组写 {{wheelInertiaNose, wheelInertiaMain, wheelInertiaMain}}，勿自造映射外的 wheelInertiaRear）。
使用且只实例化一个 V13Planar.Vehicle，显式设置全部组件参数，轮组顺序由你决定并保持一致。
末级 x 与平台长度可由已确认几何交叉核对，两条出口线仅为读回判据。
地形须以 stepCount 参数化构造（勿把级数或数组长度写死成数字常量）：
nFaces = 2*stepCount；
terrainFaces = V13Planar.mirrorFaces(firstRiserX, cat(1, fill(stepRun, stepCount - 3), {{gap19, gap20}}), downEntryX)；
terrainLevels = V13Planar.mirrorLevels(cat(1, fill(stepRise, stepCount - 2), {{lastRise19, lastRise20}}))。
若声明中间参数数组，其维数须写 [stepCount - 1]、[stepCount]、[2*stepCount]、[2*stepCount + 1]。
用绝对 omega 反馈：各轮额定扭矩乘 (speedTarget-radius*omega)/speedScale 在 [-1,1] 的截断，
使用 min/max；可使用 noEvent。保证控制输出等于组件实际收到的各轮 driveTorque。
全部观测名（含 optional_outputs）须为顶层标量，直接绑定到正确的组件变量和轮位索引
（例如 supportStepFront = vehicle.supportStep[i] 声明为 Integer 或 Real 直接别名，禁止写 1.0 * vehicle.supportStep[i] 等冗余系数）。
轮底取轮心 z 减相应半径，noseFrontHeight 取鼻轮心 z 减前主轮心 z。
参数、数组、别名、驱动等式可用简单声明绑定或无条件 equation。对三个驱动逐项写绑定，
或在组件 driveTorque 修改项中给出三元数组；无需额外 function、algorithm、when 或循环。
模型只连接本次参数、控制逻辑、地形函数及诊断信号；自由运动与力学在被测试组件中。
全部仿真设置由调用方提供。提交前自行核对完整源码、所有参数、三轮和全部输出的实际绑定。
{API}"""


def digest(raw):
    return sha256(raw).hexdigest()


def split_fields(text):
    depth, start = 0, 0
    fields = []
    for i, char in enumerate(text):
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif char == "," and depth == 0:
            fields.append(text[start:i].strip())
            start = i + 1
    fields.append(text[start:].strip())
    if depth or not all(fields):
        raise ValueError("组件修改项或数组的括号不成对。")
    return fields


def assignment(statement):
    left, sep, right = statement.partition("=")
    if not sep or not right.strip():
        raise ValueError(f"预期声明绑定或无条件方程：{statement[:100]}")
    return re.sub(r"\s+", "", left), right.strip()


def arithmetic(op, left, right):
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return {"+": lambda: left + right, "-": lambda: left - right,
                "*": lambda: left * right, "/": lambda: left / right}[op]()
    if op in {"+", "*"}:
        left, right = sorted((left, right), key=repr)
    if op == "-":
        return arithmetic("+", left, arithmetic("*", -1, right))
    return (op, left, right)


# One-dimensional interfaces of the tested Vehicle component.
WHEEL_ARRAYS = frozenset(("axleX", "axleZ", "radius", "wheelInertia", "initialOmega", "driveTorque"))
WHEEL_OUTPUTS = frozenset(("x", "z", "omega", "supportStep", "topSupport", "contactX", "contactZ",
                           "contactUp", "contactTangent", "contactNormal", "compression",
                           "centerIntrusion", "netContactX", "netContactZ", "netContactTorqueCW"))
SCALAR_OUTPUTS = frozenset(("bodyX", "bodyZ", "pitch", "vx", "vz", "pitchRate", "maxCenterIntrusion",
                             "maxCompressionRatio", "mechanicalEnergy", "driveWork", "dissipatedEnergy",
                             "energyResidual", "energyResidualRatio"))
WRAPPER_IMPORTS = {"Modelica.Math": "Math", "V13Planar": "V13Planar"}
WRAPPER_RESERVED = frozenset(("Modelica", "V13Planar", "time", "fill", "zeros", "cat", "size",
                              "min", "max", "noEvent", "true", "false"))
MAX_VECTOR_LENGTH = 2 * 10_000 + 1
ARRAY_SIZE_FOR = {"terrainFaces": "nFaces", "terrainLevels": "nFaces",
                  **dict.fromkeys(WHEEL_ARRAYS, "nWheels")}
EXPRESSION_ERRORS = (ArithmeticError, IndexError, KeyError, RecursionError, SyntaxError, TypeError, ValueError)


class Expressions:
    """Evaluate numeric parameters and retain the source of dynamic scalar aliases."""

    def __init__(self, bindings, component, parameters, component_parameters, declarations):
        self.bindings = bindings
        self.component = component
        self.parameters = parameters
        self.component_parameters = component_parameters
        self.declarations = declarations
        self.cache = {}
        self.pending = set()
        self.dimensions = {}
        self.dimension_pending = set()

    def resolve(self, name, numeric):
        key = (name, numeric)
        if key not in self.cache:
            if key in self.pending or len(self.pending) >= 90:
                raise ValueError(f"绑定存在循环或过深：{name}")
            if name in self.parameters and not numeric:
                return ("param", name)
            if name not in self.bindings:
                raise ValueError(f"引用缺少实际绑定：{name}")
            if numeric and name in self.declarations and self.declarations[name][0] not in {"parameter", "constant"}:
                raise ValueError(f"参数表达式引用了非参数变量：{name}")
            self.pending.add(key)
            try:
                self.cache[key] = self.value(self.bindings[name], numeric)
            finally:
                self.pending.remove(key)
        return self.cache[key]

    def value(self, text, numeric=False):
        return self.evaluate(self.parse(text), numeric)

    @staticmethod
    def parse(text):
        code = " ".join(text.split()).replace("{", "[").replace("}", "]")
        return ast.parse(code, mode="eval").body

    def integer(self, node):
        if self.shape(node) != ("Integer", None):
            raise ValueError(f"预期标量 Integer：{ast.unparse(node)}")
        return self.evaluate(node, True)

    def declaration_shape(self, name):
        if name not in self.dimensions:
            if name in self.dimension_pending or len(self.dimension_pending) >= 90:
                raise ValueError(f"数组维数引用存在循环或过深：{name}")
            _, dtype, dimension = self.declarations[name]
            if dtype.startswith("Modelica.Units.SI."):
                dtype = "Real"
            self.dimension_pending.add(name)
            try:
                length = None
                if dimension == ":":
                    length = self.shape(self.parse(self.bindings[name]))[1]
                    if length is None:
                        raise ValueError(f"{name} 的 [:] 不能从标量推导尺寸。")
                elif dimension is not None:
                    length = self.integer(self.parse(dimension))
                    if not 0 <= length <= MAX_VECTOR_LENGTH:
                        raise ValueError(f"{name} 声明的数组尺寸超出核查范围：{length}")
                self.dimensions[name] = (dtype, length)
            finally:
                self.dimension_pending.remove(name)
        return self.dimensions[name]

    def component_shape(self, name):
        size_parameter = ARRAY_SIZE_FOR.get(name)
        if size_parameter or name in WHEEL_OUTPUTS:
            length = self.resolve(f"{self.component}.{size_parameter or 'nWheels'}", True)
            return ("Integer" if name == "supportStep" else "Real"), length + (name == "terrainLevels")
        if name in self.component_parameters or name in SCALAR_OUTPUTS:
            return ("Integer" if name in {"nWheels", "nFaces"} else "Real"), None
        raise ValueError(f"组件接口没有字段：{name}")

    def shape(self, node):
        """Infer the element type and vector length from the supported wrapper expressions."""
        if isinstance(node, ast.Constant) and type(node.value) in {int, float}:
            if math.isfinite(node.value):
                return ("Integer" if type(node.value) is int else "Real"), None
        if isinstance(node, ast.Name):
            if node.id in self.declarations:
                return self.declaration_shape(node.id)
            if node.id in {"true", "false"}:
                return "Boolean", None
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == self.component:
            return self.component_shape(node.attr)
        if isinstance(node, ast.Subscript):
            dtype, length = self.shape(node.value)
            index = self.integer(node.slice)
            if length is None or not 1 <= index <= length:
                raise ValueError(f"数组索引超出声明范围：{ast.unparse(node)}")
            return dtype, None
        if isinstance(node, ast.List):
            return self.numeric_type(node.elts), len(node.elts)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            return self.numeric_type((node.operand,)), None
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)):
            dtype = self.numeric_type((node.left, node.right))
            return ("Real" if isinstance(node.op, ast.Div) else dtype), None
        if isinstance(node, ast.Call) and not node.keywords:
            name, args = ast.unparse(node.func), node.args
            if name in {"fill", "zeros"} and len(args) == (2 if name == "fill" else 1):
                length = self.integer(args[-1])
                if 0 <= length <= MAX_VECTOR_LENGTH:
                    return (self.numeric_type(args[:1]) if name == "fill" else "Integer"), length
            if name == "cat" and len(args) >= 2 and self.integer(args[0]) == 1:
                vectors = [self.shape(arg) for arg in args[1:]]
                if all(length is not None and dtype in {"Integer", "Real"} for dtype, length in vectors):
                    return ("Real" if any(dtype == "Real" for dtype, _ in vectors) else "Integer",
                            sum(length for _, length in vectors))
            if name == "size" and len(args) == 2 and self.integer(args[1]) == 1:
                if self.shape(args[0])[1] is not None:
                    return "Integer", None
            if name == "noEvent" and len(args) == 1:
                return self.shape(args[0])
            if name in {"min", "max"} and len(args) == 2:
                return self.numeric_type(args), None
            if name == "V13Planar.mirrorFaces" and len(args) == 3:
                self.numeric_type((args[0], args[2]))
                dtype, length = self.shape(args[1])
                if dtype in {"Integer", "Real"} and length is not None:
                    return "Real", 2 * (length + 1)
            if name == "V13Planar.mirrorLevels" and len(args) == 1:
                dtype, length = self.shape(args[0])
                if dtype in {"Integer", "Real"} and length is not None:
                    return "Real", 2 * length + 1
        raise ValueError(f"装配表达式不支持或绑定有误：{ast.unparse(node)[:125]}")

    def numeric_type(self, nodes):
        types = [self.shape(node) for node in nodes]
        if any(length is not None or dtype not in {"Integer", "Real"} for dtype, length in types):
            raise ValueError("预期标量数值表达式。")
        return "Real" if ("Real", None) in types else "Integer"

    def evaluate(self, node, numeric):
        child = lambda part: self.evaluate(part, numeric)
        if isinstance(node, ast.Constant) and type(node.value) in {int, float} and math.isfinite(node.value):
            return node.value
        if isinstance(node, ast.Name):
            if node.id in {"true", "false"}:
                return node.id == "true"
            return self.resolve(node.id, numeric)
        if isinstance(node, ast.List):
            return [child(part) for part in node.elts]
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == self.component:
            if node.attr in self.component_parameters and node.attr != "driveTorque":
                return self.resolve(f"{self.component}.{node.attr}", numeric)
            if numeric:
                raise ValueError("数值配置不能依赖动态变量。")
            return ("component", node.attr)
        if isinstance(node, ast.Subscript):
            index = self.evaluate(node.slice, True)
            if int(index) != index or not 1 <= index <= MAX_VECTOR_LENGTH:
                raise ValueError("无效的数组索引。")
            value = child(node.value)
            if isinstance(value, list):
                return value[int(index) - 1]
            if isinstance(value, tuple) and value[0] == "component" and len(value) == 2:
                return (*value, int(index))
        if isinstance(node, ast.UnaryOp):
            if isinstance(node.op, ast.USub):
                return arithmetic("*", -1, child(node.operand))
            if isinstance(node.op, ast.UAdd):
                return child(node.operand)
        if isinstance(node, ast.BinOp):
            operators = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/"}
            if type(node.op) in operators:
                return arithmetic(operators[type(node.op)], child(node.left), child(node.right))
        if isinstance(node, ast.Call) and not node.keywords:
            func = ast.unparse(node.func)
            if func == "size" and len(node.args) == 2 and self.integer(node.args[1]) == 1:
                length = self.shape(node.args[0])[1]
                if length is not None:
                    return length
            args = [child(arg) for arg in node.args]
            # Array sizes and fill counts always use the confirmed numeric values.
            if func == "fill" and len(args) == 2:
                size = self.evaluate(node.args[1], True)
                if int(size) == size and 0 <= size <= MAX_VECTOR_LENGTH:
                    return [args[0]] * int(size)
            if func == "zeros" and len(args) == 1:
                size = self.evaluate(node.args[0], True)
                if int(size) == size and 0 <= size <= MAX_VECTOR_LENGTH:
                    return [0] * int(size)
            if func == "cat" and len(args) >= 2 and args[0] == 1 and all(isinstance(a, list) for a in args[1:]):
                return [item for group in args[1:] for item in group]
            if func == "noEvent" and len(args) == 1:
                return args[0]
            if func in {"min", "max"} and len(args) == 2:
                if all(isinstance(v, (int, float)) for v in args):
                    return (min if func == "min" else max)(args)
                return (func, *sorted(args, key=repr))
            if func in {"V13Planar.mirrorFaces", "V13Planar.mirrorLevels"}:
                if numeric:
                    if func.endswith("mirrorFaces") and len(args) == 3 and isinstance(args[1], list):
                        first, gaps, down_entry = args
                        ascent = [first]
                        for gap in gaps:
                            ascent.append(ascent[-1] + gap)
                        return ascent + [down_entry + (ascent[-1] - x) for x in reversed(ascent)]
                    if func.endswith("mirrorLevels") and len(args) == 1 and isinstance(args[0], list):
                        ascent = [0]
                        for rise in args[0]:
                            ascent.append(ascent[-1] + rise)
                        return ascent + ascent[-2::-1]
                return (func, *args)
        raise ValueError(f"装配表达式不支持或绑定有误：{ast.unparse(node)[:125]}")


def wrapper_bindings(source, model, parameters):
    code = _mask(source)
    match = re.fullmatch(rf"\s*(?:within\s*;\s*)?model\s+{re.escape(model)}\s+(.*?)\bend\s+{re.escape(model)}\s*;\s*", code, re.S)
    if not match:
        raise ValueError("需完整的单一顶层 wrapper model 与同名结束语句。")
    parts = re.split(r"\bequation\b", match[1])
    if len(parts) > 2:
        raise ValueError("组件装配仅支持一个无条件 equation 段。")
    declaration_text, equations = parts[0], parts[1] if len(parts) == 2 else ""
    if any(block.strip() and not block.rstrip().endswith(";") for block in (declaration_text, equations)):
        raise ValueError("顶层声明或方程缺少结束分号。")
    bindings, modifications, parameter_bindings, declarations = {}, {}, {}, {}
    imports = set()
    component = None

    def add(target, value):
        if target in bindings:
            raise ValueError(f"存在重复或相冲突的值绑定：{target}")
        bindings[target] = value

    for statement in filter(None, map(str.strip, declaration_text.split(";"))):
        imported = re.fullmatch(rf"import\s+({NAME}(?:\s*\.\s*{NAME})*)", statement)
        if imported:
            path = re.sub(r"\s+", "", imported[1])
            name = WRAPPER_IMPORTS.get(path)
            if not name or name in imports or name in declarations or name == component:
                raise ValueError(f"导入超出范围或与现有名字冲突：{path}")
            imports.add(name)
            continue
        instance = re.fullmatch(rf"\bV13Planar\s*\.\s*Vehicle\s+({NAME})\s*\((.*)\)", statement, re.S)
        if instance:
            if component or instance[1] in declarations or instance[1] in imports | WRAPPER_RESERVED:
                raise ValueError("须有且仅有一个组件实例。")
            component = instance[1]
            for field in split_fields(instance[2]):
                key, value = assignment(field)
                if key in modifications:
                    raise ValueError(f"重复的组件配置：{key}")
                modifications[key] = value
            continue
        declaration = re.fullmatch(rf"(?:(?:final\s+)?(parameter|constant|output)\s+)?"
                                   rf"(Real|Integer|Boolean|Modelica\.Units\.SI\.{NAME})\s+({NAME})\s*"
                                   rf"(\[[^;]+?\])?\s*(?:\(\s*(?:each\s+)?(?:unit|displayUnit)\s*=\s*\))?\s*(?:=\s*(.+))?",
                                   statement, re.S)
        if declaration is None:
            raise ValueError(f"装配声明不在可验证范围：{statement[:125]}")
        kind, dtype, name, dims, value = declaration.groups()
        if name in declarations or name == component or name in imports | WRAPPER_RESERVED:
            raise ValueError(f"重复或保留名字：{name}")
        declarations[name] = (kind, dtype, dims[1:-1].strip() if dims else None)
        if name in parameters:
            if kind != "parameter" or dims or dtype == "Boolean" or not value:
                raise ValueError(f"确认参数须为惟一的标量数值参数：{name}")
            parameter_bindings[name] = (dtype, value)
        if value is not None:
            add(name, value)
    if component is None:
        raise ValueError("未找到 V13Planar.Vehicle 实例。")
    for statement in filter(None, map(str.strip, equations.split(";"))):
        target, value = assignment(statement)
        if target not in declarations and not re.fullmatch(rf"{component}\.driveTorque(?:\[[^;]+\])?", target):
            raise ValueError(f"方程不能修改受验证组件状态或未知量：{target}")
        if target in declarations and declarations[target][0] in {"parameter", "constant"}:
            raise ValueError(f"参数与常量须使用声明绑定：{target}")
        add(target, value)
    return component, modifications, bindings, parameter_bindings, declarations


def check_shape(name, expected, actual, dimensions, issues):
    declared_type, declared_length = expected
    actual_type, actual_length = actual
    if declared_length is not None or actual_length is not None:
        dimensions[name] = {"declared": declared_length, "rhs": actual_length}
    if declared_length != actual_length:
        declared = f"[{declared_length}]" if declared_length is not None else "标量"
        rhs = f"[{actual_length}]" if actual_length is not None else "标量"
        issues.append(f"数组维数不符：{name}{declared} 的右侧为 {rhs}。")
    if declared_type != actual_type and (declared_type, actual_type) != ("Real", "Integer"):
        issues.append(f"绑定类型不符：{name} 需要 {declared_type}，右侧为 {actual_type}。")


def parameter_refs(expression):
    if isinstance(expression, tuple) and expression[0] == "param":
        return {expression[1]}
    dependencies = set()
    if isinstance(expression, (list, tuple)):
        for item in expression:
            dependencies.update(parameter_refs(item))
    return dependencies


def check_wrapper(source, manifest):
    """Check active arrays and the binding of every required wheel-specific signal."""
    parameters = manifest["parameters"]
    issues, verified = [], {}
    try:
        component, config, bindings, parameter_bindings, declarations = wrapper_bindings(
            source, manifest["model_name"], parameters)
        qualified_modifications = {f"{component}.{name}": value for name, value in config.items() if name != "driveTorque"}
        expr = Expressions(bindings | qualified_modifications, component, parameters, config, declarations)
        checked = []
        for name, expected in parameters.items():
            declaration = parameter_bindings.get(name)
            if (declaration is None or not re.fullmatch(
                    r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", declaration[1])
                    or not same_number(float(declaration[1]), expected)
                    or name == "stepCount" and declaration[0] != "Integer"
                    or declaration[0] == "Integer" and not float(declaration[1]).is_integer()):
                issues.append(f"确认参数映射缺失或不符：{name}")
            else:
                checked.append(name)
        verified["parameters"] = sorted(checked)

        dimensions = verified["array_dimensions"] = {}
        for name, (kind, _, _) in declarations.items():
            try:
                expected = expr.declaration_shape(name)
                actual = expr.shape(expr.parse(bindings[name]))
                check_shape(name, expected, actual, dimensions, issues)
                if kind in {"parameter", "constant"}:
                    expr.resolve(name, True)
                else:
                    expr.resolve(name, False)
            except EXPRESSION_ERRORS as exc:
                issues.append(f"声明绑定无法核对：{name}（{exc}）")

        expected_scalars = dict.fromkeys(("initialBodyX", "initialPitch", "initialVx",
                                        "initialVz", "initialPitchRate"), "0")
        expected_scalars.update(nWheels="3", nFaces="2*stepCount")
        expected_scalars.update({name: name for name in (
            "bodyMass", "lockedPitchInertia", "contactK", "contactC", "frictionMu", "slipScale",
            "gravity", "bodyDamping", "pitchDamping", "initialBodyZ")})
        expected_arrays = {
            "axleX": "{axleXNose,axleXFront,axleXRear}", "axleZ": "{axleZNose,0,0}",
            "radius": "{radiusNose,radiusMain,radiusMain}",
            "wheelInertia": "{wheelInertiaNose,wheelInertiaMain,wheelInertiaMain}",
            "initialOmega": "{0,0,0}",
        }
        allowed = expected_scalars.keys() | expected_arrays.keys() | {"terrainFaces", "terrainLevels", "driveTorque"}
        if set(config) - allowed:
            issues.append("意外组件修改项：" + "、".join(sorted(set(config) - allowed)))

        component_dimensions = verified["component_array_dimensions"] = {}
        for name in config:
            if name not in allowed:
                continue
            try:
                check_shape(name, expr.component_shape(name), expr.shape(expr.parse(config[name])),
                            component_dimensions, issues)
                if name != "driveTorque":
                    expr.resolve(f"{component}.{name}", True)
            except EXPRESSION_ERRORS as exc:
                issues.append(f"组件接口绑定无法核对：{name}（{exc}）")

        for name, expected in expected_scalars.items():
            numeric = name in {"nFaces", "nWheels"}
            if name not in config or expr.value(config[name], numeric) != expr.value(expected, numeric):
                issues.append(f"组件参数的实际绑定错误：{name}")
        indices = {}
        actual_x = expr.value(config["axleX"])
        required_x = expr.value(expected_arrays["axleX"])
        if not isinstance(actual_x, list) or Counter(actual_x) != Counter(required_x):
            raise ValueError("鼻、前、后三个轴位未与确认映射逐个绑定。")
        for role, axle in zip(("Nose", "Front", "Rear"), required_x):
            indices[role] = actual_x.index(axle) + 1
        verified["wheel_indices"] = indices
        for name, expected in expected_arrays.items():
            actual = expr.value(config[name])
            if (not isinstance(actual, list) or len(actual) != 3 or
                    [actual[i - 1] for i in indices.values()] != expr.value(expected)):
                issues.append(f"三轮按实际轮位核对数组失败：{name}（预期按鼻/前/后轮位绑定 {expected}）")

        expected_geometry = {
            "terrainFaces": "V13Planar.mirrorFaces(firstRiserX,cat(1,fill(stepRun,stepCount-3),{gap19,gap20}),downEntryX)",
            "terrainLevels": "V13Planar.mirrorLevels(cat(1,fill(stepRise,stepCount-2),{lastRise19,lastRise20}))",
        }
        for name, expected in expected_geometry.items():
            if name not in config:
                issues.append(f"缺少组件地形绑定：{name}")
                continue
            actual, required = expr.value(config[name]), expr.value(expected)
            if actual != required:
                missing = sorted(parameter_refs(required) - parameter_refs(actual))
                detail = "，缺少对命名参数的实际引用 " + "、".join(missing) if missing else "，参数顺序或运算不符"
                issues.append(f"组件没有绑定确认的上行及镜像下行地形：{name}{detail}（预期 {expected}）。")
        last = parameters["firstRiserX"] + (parameters["stepCount"] - 3) * parameters["stepRun"]
        last += parameters["gap19"] + parameters["gap20"]
        if (not same_number(last, parameters["lastRiserX"]) or
                not same_number(last + parameters["topLanding"] + parameters["stepRun"], parameters["downEntryX"])):
            issues.append("末级、平台长度和下行入口锚点不一致。")
        verified["geometry"] = {key: parameters[key] for key in ("lastRiserX", "topLanding", "downEntryX")}

        drive = config.get("driveTorque") if f"{component}.driveTorque" not in bindings else bindings[f"{component}.driveTorque"]
        indexed = {key: value for key, value in bindings.items() if key.startswith(f"{component}.driveTorque[")}
        drive_sources = int("driveTorque" in config) + int(f"{component}.driveTorque" in bindings) + bool(indexed)
        if drive_sources != 1:
            raise ValueError("组件须有唯一的扭矩向量或逐轮扭矩输入绑定。")
        if indexed:
            by_index = {expr.integer(expr.parse(key[key.index("[") + 1:-1])): expr.value(value)
                        for key, value in indexed.items()}
            if len(indexed) != 3 or set(by_index) != {1, 2, 3}:
                raise ValueError("逐轮扭矩输入须覆盖三轮，每轮恰有一个输入。")
            for value in indexed.values():
                expr.numeric_type((expr.parse(value),))
            torque = [by_index[i] for i in range(1, 4)]
        else:
            if "driveTorque" not in config:
                check_shape("driveTorque", expr.component_shape("driveTorque"), expr.shape(expr.parse(drive)),
                            component_dimensions, issues)
            torque = expr.value(drive)
            if not isinstance(torque, list) or len(torque) != 3:
                raise ValueError("驱动输入须为三轮组的扭矩向量。")
        expected_outputs = {
            "xBody": f"{component}.bodyX", "zBody": f"{component}.bodyZ", "pitch": f"{component}.pitch",
            "noseFrontHeight": f"{component}.z[{indices['Nose']}]-{component}.z[{indices['Front']}]",
            "maxPenetrationRatio": f"{component}.maxCompressionRatio",
            **{name: f"{component}.{name}" for name in (
                "maxCenterIntrusion", "energyResidualRatio", "mechanicalEnergy", "driveWork", "dissipatedEnergy")},
        }
        wheel_outputs = {"x": "x", "z": "z", "normal": "contactNormal", "topSupport": "topSupport",
                         "supportStep": "supportStep", "contactX": "contactX", "contactZ": "contactZ",
                         "contactUp": "contactUp", "contactTangent": "contactTangent",
                         "penetration": "compression", "centerIntrusion": "centerIntrusion"}
        for role, index in indices.items():
            radius = "radiusNose" if role == "Nose" else "radiusMain"
            limit = "torqueLimitNose" if role == "Nose" else "torqueLimitMain"
            feedback = f"(speedTarget-{radius}*{component}.omega[{index}])/speedScale"
            alternatives = [expr.value(f"{limit}*{law}") for law in (
                f"min(1,max(-1,{feedback}))", f"max(-1,min(1,{feedback}))")]
            if torque[index - 1] not in alternatives:
                issues.append(f"{role} 轮组未使用自身的绝对轮缘速度反馈、确认速度及额定限幅。")
            expected_outputs.update({kind + role: f"{component}.{source}[{index}]"
                                     for kind, source in wheel_outputs.items()})
            expected_outputs["wheelBottom" + role] = f"{component}.z[{index}]-{radius}"
        # A torque alias may be bound to the component input or to the same active control expression.
        observed = []
        for name in (*manifest["outputs"], *manifest.get("optional_outputs", ())):
            if (name not in declarations or name not in bindings
                    or declarations[name][0] in {"constant", "parameter"}
                    or declarations[name][1] == "Boolean" or declarations[name][2] is not None):
                issues.append(f"缺少带实际赋值的标量观测：{name}")
                continue
            actual = expr.resolve(name, False)
            if name.startswith("torque") and name[6:] in indices:
                index = indices[name[6:]]
                matches = actual in (torque[index - 1], ("component", "driveTorque", index))
            else:
                matches = name in expected_outputs and actual == expr.value(expected_outputs[name])
            if matches:
                observed.append(name)
            else:
                hint = f"（预期直接绑定 {expected_outputs[name]}，勿加 1.0* 等冗余系数）" if name in expected_outputs else ""
                issues.append(f"观测连接到错误的轮位、物理量或表达式：{name}{hint}")
        verified["observations"] = observed
    except EXPRESSION_ERRORS as exc:
        issues.append(f"无法核对组件装配：{exc}")
    return {"status": "FAIL" if issues else "PASS", "issues": issues, "verified": verified}


def evidence_slots(project, action):
    records = inside(project / "执行记录", project)
    for path in sorted(records.glob("后续-[0-9][0-9]")):
        slot = inside(path, records)
        launch = object_at(inside(slot / "启动.json", slot))
        if launch.get("动作") == action:
            yield slot, launch


def receipt(slot, launch, *, model, scope, scope_key):
    payload = inside(slot / "出站请求.json", slot).read_bytes()
    request_sha = digest(payload)
    body = strict_json(payload)
    allocation = launch["执行授权"]
    messages = body["messages"]
    if (launch["共享预算编号"] != scope["共享预算编号"]
            or launch["动作"] != allocation["动作"] or allocation.get(scope_key) != scope
            or launch["请求SHA256"] != request_sha or allocation["请求SHA256"] != request_sha
            or body["model"] != model or messages[-1]["role"] != "user"):
        raise ValueError("出站正文、模型或执行回执与原授权不符。")
    for name in ("HTTP.json", "原始回复.json"):
        inside(slot / "响应" / name, slot)
    raw = read_response(slot, request_sha)
    return raw, strict_json(messages[-1]["content"]), {
        "slot": slot.name, "request_sha256": request_sha, "raw_sha256": digest(raw)}


def preserved_sysml(project, permission):
    old = object_at(inside(project / "执行授权" / "双源码纠错.json", project))
    if (permission["共享预算编号"] != old["共享预算编号"] or
            permission["设计SHA256"] != old["设计SHA256"]):
        raise ValueError("此前 SysML 修订与本次已确认设计或共享预算不符。")
    matching = []
    for slot, launch in evidence_slots(project, "SysML源码纠错"):
        raw, supplied, info = receipt(slot, launch, model=old["模型"], scope=old, scope_key="补充授权")
        if (supplied["design_sha256"], supplied["failed_manifest_sha256"]) == (
                permission["设计SHA256"], old["失败清单SHA256"]):
            sy = extract_source(raw, "sysml")
            if digest(sy) != permission["SysMLSHA256"]:
                raise ValueError("已通过内容检查的 SysML 与本次授权的字节摘要不符。")
            matching.append((sy, info))
    if len(matching) != 1:
        raise ValueError("本次装配须保留唯一已核对的 SysML 服务回执。")
    return matching[0]


def source_binding(permission, probe):
    return {
        "design_sha256": permission["设计SHA256"],
        "failed_modelica_sha256": permission["失败ModelicaSHA256"],
        "sysml_sha256": permission["SysMLSHA256"],
        "library_sha256": probe["library_sha256"],
    }


def product_reply(project, permission, probe, *, candidate=None, requirements=None):
    matches = list(evidence_slots(project, ACTION))
    if not matches:
        return None
    if len(matches) != 1:
        raise ValueError("本次装配存在重复产品动作，须先核对请求。")
    slot, launch = matches[0]
    raw, binding, info = receipt(slot, launch, model=permission["模型"],
                                 scope=permission, scope_key="组件授权")
    start, end, launch_time = (datetime.fromisoformat(value) for value in (
        permission["开始UTC"], permission["截止UTC"], launch["启动UTC"]))
    if not start <= launch_time < end or any(binding.get(key) != value
            for key, value in source_binding(permission, probe).items()):
        raise ValueError("产品装配已保存请求与获准时段、当前组件或源码绑定不符。")
    if (candidate is not None and binding.get("确认整车设计") != candidate
            or requirements is not None and binding.get("数值与观测") != public_requirements(requirements)):
        raise ValueError("产品请求的整车设计、数值或观测与当前确认版不一致。")
    choice = strict_json(raw)["choices"][0]
    source = choice["message"]["content"]
    if choice["finish_reason"] != "stop" or not isinstance(source, str) or not source.strip():
        raise ValueError(f"实际 Modelica 回复未完整结束或缺少源码，原文见 {slot}")
    return source.encode("utf-8"), info


def component_record(permission, probe, sysml_info, modelica_info):
    return {
        **source_binding(permission, probe),
        "probe_sha256": probe["probe_sha256"], "probe_csv_sha256": probe["csv_sha256"],
        "grant_sha256": digest(json_bytes(permission)),
        "sysml_receipt": sysml_info, "modelica_receipt": modelica_info,
    }


def public_requirements(requirements):
    return {key: value for key, value in requirements.items() if key != "source"}


def reports(manifest, modelica, sysml, candidate):
    report = {"modelica": check_wrapper(modelica.decode("utf-8"), manifest)}
    if candidate is not None:
        report["sysml"] = check_source("sysml", sysml.decode("utf-8"), manifest, candidate)
    return {"status": "PASS" if all(x["status"] == "PASS" for x in report.values()) else "FAIL",
            "languages": report}


def terrain_artifacts(product_source, parameters):
    from .terrain_mapping import map_terrain
    try:
        effective, changes = map_terrain(product_source, parameters)
        details = {"status": "PASS", "changes": changes}
    except ValueError as exc:
        effective = product_source
        details = {"status": "FAIL", "reason": str(exc)}
    mapping_report = json_bytes(details)
    provenance = {"operation": "V13Planar.mirrorFaces/mirrorLevels", "version": 1,
                  "product_modelica_sha256": digest(product_source), "effective_modelica_sha256": digest(effective),
                  "mapping_report_sha256": digest(mapping_report), "status": details["status"]}
    return effective, provenance, mapping_report


def sysml_import_artifacts(original):
    revision = scalar_import_revision(original.decode("utf-8"))
    if revision is None:
        return original, None, None
    line, source = revision
    effective = source.encode("utf-8")
    diff = b"".join(diff_bytes(unified_diff, original.splitlines(keepends=True), effective.splitlines(keepends=True),
                               fromfile=ORIGINAL_SYSML.encode(), tofile=b"model.sysml", n=0))
    provenance = {"operation": "SysML ScalarValues import visibility", "version": 1, "line": line,
                  "original_sha256": digest(original), "effective_sha256": digest(effective),
                  "diff_sha256": digest(diff)}
    return effective, provenance, diff


def _verify_shared_component_bundle(project, directory, manifest, contents, candidate):
    comp = manifest["component_manifest"]
    from .component_probe import ensure_shared_probe
    probe = ensure_shared_probe(project)
    if comp.get("library_sha256") != probe["library_sha256"] or comp.get("probe_sha256") != probe["probe_sha256"]:
        raise ValueError("组件库或组件预验证证据与当前清单不符。")
    library = inside(directory / LIBRARY, directory).read_bytes()
    if digest(library) != probe["library_sha256"]:
        raise ValueError("源码目录内的 V13Planar.mo 摘要与已验证组件库不符。")
    product_source = inside(directory / "产品装配原文.mo", directory).read_bytes()
    modelica, provenance, report_bytes = terrain_artifacts(product_source, manifest["parameters"])
    if (provenance["status"] != "PASS" or manifest.get("terrain_mapping") != provenance
            or inside(directory / "地形映射.json", directory).read_bytes() != report_bytes
            or contents["modelica"] != modelica):
        raise ValueError("地形映射、原始产品源码或有效 Modelica 与本地重建结果不符。")
    if manifest["model_name"] != MODEL or manifest.get("sysml_sha256") != digest(contents["sysml"]):
        raise ValueError("组件装配模型名或 SysML 摘要与清单不符。")
    report = reports(manifest, modelica, contents["sysml"], candidate)
    if report["status"] != "PASS":
        issues = [issue for language in report["languages"].values() for issue in language["issues"]]
        raise ValueError("装配内容未通过核查。 " + " ".join(issues[:8]))
    saved = object_at(inside(directory / "装配核查.json", directory))
    if (saved.get("status") != "PASS" or saved["languages"]["modelica"] != report["languages"]["modelica"]
            or (candidate is not None and saved != report) or digest(json_bytes(saved)) != manifest.get("checks_sha256")):
        raise ValueError("本次组件装配报告与同版源码核查不符。")
    return None, library


def verified_bundle(project, directory, manifest, contents, candidate):
    if manifest.get("component_manifest", {}).get("authority_mode") == "shared_budget":
        return _verify_shared_component_bundle(project, directory, manifest, contents, candidate)
    permission, probe = grant(project), probe_pass(project)
    sysml, sysml_info = preserved_sysml(project, permission)
    design = permission["设计SHA256"]
    requirements = object_at(inside(project / "生成条件" / design / "映射要求.json", project))
    product_source, modelica_info = product_reply(
        project, permission, probe, candidate=candidate, requirements=requirements) or (None, None)
    if product_source is None:
        raise ValueError("未找到本项目的装配产品回执。")
    if "sysml_import_mapping" in manifest:
        original = sysml
        sysml, provenance, diff = sysml_import_artifacts(original)
        if (provenance is None or manifest["sysml_import_mapping"] != provenance
                or inside(directory / ORIGINAL_SYSML, directory).read_bytes() != original
                or inside(directory / SYSML_IMPORT_DIFF, directory).read_bytes() != diff):
            raise ValueError("SysML 导入修订、产品原件或逐行差异与本地重建结果不符。")
    modelica = product_source
    if "terrain_mapping" in manifest:
        modelica, provenance, report_bytes = terrain_artifacts(product_source, requirements["parameters"])
        if (provenance["status"] != "PASS" or manifest["terrain_mapping"] != provenance
                or inside(directory / "产品装配原文.mo", directory).read_bytes() != product_source
                or inside(directory / "地形映射.json", directory).read_bytes() != report_bytes):
            raise ValueError("地形映射、原始产品源码或变更记录与本地重建结果不符。")
    library = inside(directory / LIBRARY, directory).read_bytes()
    if (manifest["model_name"] != MODEL or manifest["design_sha256"] != permission["设计SHA256"]
            or any(manifest.get(key) != value for key, value in requirements.items())
            or digest(library) != probe["library_sha256"] or contents["sysml"] != sysml
            or manifest.get("sysml_sha256") != digest(sysml)
            or contents["modelica"] != modelica
            or manifest.get("component_manifest") != component_record(permission, probe, sysml_info, modelica_info)):
        raise ValueError("整车装配、工具副本或实际产品回执与组件清单不符。")
    report = reports(manifest, modelica, sysml, candidate)
    if report["status"] != "PASS":
        issues = [issue for language in report["languages"].values() for issue in language["issues"]]
        raise ValueError("装配内容未通过核查。 " + " ".join(issues[:8]))
    saved = object_at(inside(directory / "装配核查.json", directory))
    if (saved.get("status") != "PASS" or saved["languages"]["modelica"] != report["languages"]["modelica"]
            or candidate is not None and saved != report or digest(json_bytes(saved)) != manifest["checks_sha256"]):
        raise ValueError("本次组件装配报告与同版源码核查不符。")
    return permission, library


def assemble(project, design_id, *, saved_only=False):
    permission, probe = grant(project), probe_pass(project)
    if design_id != permission["设计SHA256"]:
        raise ValueError("装配请求须选择本次已确认的设计。")
    version = load_confirmed_design(project, design_id)["设计版本"]
    need, requirements = mapping(project, design_id, version)
    candidate = version["整车候选"]
    original_sysml, sysml_info = preserved_sysml(project, permission)
    library = (MODULES / LIBRARY).read_bytes()
    if digest(library) != probe["library_sha256"]:
        raise ValueError("组件库与通过测试的字节不符。")
    reply = product_reply(project, permission, probe, candidate=candidate, requirements=requirements)
    sysml, import_mapping, import_diff = (sysml_import_artifacts(original_sysml) if reply is not None
                                         else (original_sysml, None, None))
    sysml_report = check_source("sysml", sysml.decode("utf-8"), requirements, candidate)
    if sysml_report["status"] != "PASS":
        raise ValueError("已保留的 SysML 没有通过同版内容核查。 " + " ".join(sysml_report["issues"][:8]))
    if reply is None:
        if saved_only:
            raise ValueError("没有可复用的本项目装配回复，离线复验无法开始。")
        user = {**source_binding(permission, probe), "任务原文": need, "确认整车设计": candidate,
                "数值与观测": public_requirements(requirements)}
        body = {**model_settings(),
                "messages": [{"role": "system", "content": SYSTEM},
                             {"role": "user", "content": json.dumps(user, ensure_ascii=False, separators=(",", ":"))}]}
        estimate = 512 + sum(128 + len(message["content"].encode()) for message in body["messages"])
        if estimate > permission["输入token"]:
            raise ValueError(f"保守估计的装配输入为 {estimate} token，超出已批准的单次上限。")
        request(project, version["输入记录"], version["请求SHA256"], ACTION, body)
        reply = product_reply(project, permission, probe, candidate=candidate, requirements=requirements)
        if reply is None:
            raise ValueError("装配请求尚无可识别的原始产品回执。")
    product_source, modelica_info = reply
    modelica, provenance, report_bytes = terrain_artifacts(product_source, requirements["parameters"])
    manifest = dict(requirements, model_name=MODEL, modelica_sha256=digest(modelica), sysml_sha256=digest(sysml),
                    component_manifest=component_record(permission, probe, sysml_info, modelica_info),
                    terrain_mapping=provenance)
    if import_mapping is not None:
        manifest["sysml_import_mapping"] = import_mapping
    report = reports(manifest, modelica, sysml, candidate)
    if provenance["status"] != "PASS":
        report["status"] = report["languages"]["modelica"]["status"] = "FAIL"
        report["languages"]["modelica"]["issues"].append(strict_json(report_bytes)["reason"])
    checks_bytes = json_bytes(report)
    manifest["checks_sha256"] = digest(checks_bytes)
    manifest_bytes = json_bytes(manifest)
    root = inside(project / "双源码", project)
    root.mkdir(exist_ok=True)
    files = {
        "manifest.json": manifest_bytes, "model.mo": modelica, "model.sysml": sysml,
        LIBRARY: library, "装配核查.json": checks_bytes, "产品装配原文.mo": product_source, "地形映射.json": report_bytes,
    }
    if import_mapping is not None:
        files.update({ORIGINAL_SYSML: original_sysml, SYSML_IMPORT_DIFF: import_diff})
    path = save_files(root, "装配", files, digest(manifest_bytes))
    print(f"组件整车装配 {report['status']}　{path}")
    for key, evidence in report["languages"].items():
        for issue in evidence["issues"]:
            print(f"{key}　{issue}")
    return int(report["status"] != "PASS")


DUAL_COMPONENT_SYSTEM = f"""根据已确认整车设计和任务，同时生成 SysML v2 系统模型和基于预验证组件库 V13Planar 的 Modelica wrapper。
只返回严格 JSON 对象，包含三个字符串字段：model_name（必须为 "{MODEL}"）、sysml、modelica，不用代码围栏。

【SysML v2 要求】
1. 必须原样保留用户消息中提供的「SysML结构骨架」里的 package、private import ScalarValues::*;、所有 part def、port、
   映射 attribute（原名与精确十进制字面量）、所有 part 用法以及所有 connection Jx connect A.portA to B.portB 声明。
2. 禁止删除连接、禁止修改端口名或端点、禁止把连接降级为 Boolean 属性。
3. 可在骨架内补充有依据的 doc 注释、requirement 或非冲突属性，并保持全部花括号闭合、语法完全合法。

【Modelica 组件装配要求】
{SYSTEM}"""


SYSML_SKELETON_REPAIR_SYSTEM = """交付一份完整且语法合法的 SysML v2 源文件（纯文本，从 package 至最后的右花括号，不要 Markdown 围栏或解释）。
必须原样保留用户消息中提供的「SysML结构骨架」里的 package、private import ScalarValues::*;、所有 part def、port、
全部映射 attribute（原名与十进制数值）、所有 part 用法以及所有 connection Jx connect A.portA to B.portB 声明，
并逐项修复列出的所有上次失败原因。禁止省略连接或把连接写成布尔属性。"""


def _local_sysml_syntax_issues(sysml_text: str) -> list[str]:
    try:
        from sysmlpy.antlr_parser import SysMLSyntaxError, parse
    except ImportError:
        return []
    try:
        parse(sysml_text)
        return []
    except SysMLSyntaxError as exc:
        return [f"SysML 真实语法解析错误：{exc}"]
    except Exception as exc:
        return [f"SysML 解析异常：{exc}"]


def _can_auto_repair(project) -> bool:
    shared_path = project / "执行授权" / "共享预算.json"
    if not shared_path.is_file():
        return False
    limits = object_at(shared_path)
    spent = usage(project)
    repair_cap = min(int(limits.get("纠错轮数", 0)), int(limits.get("纠错请求次数", 0)))
    return spent["请求"] < int(limits.get("请求次数", 0)) and spent["纠错请求次数"] < repair_cap


def generate_assembled(project, design_id, version, need, requirements):
    """Default product path for V13Planar-supported designs: programmatic SysML skeleton + V13Planar assembly + auto-repair."""
    from .component_probe import ensure_shared_probe

    candidate = version["整车候选"]
    probe = ensure_shared_probe(project)
    library = (MODULES / LIBRARY).read_bytes()
    if digest(library) != probe["library_sha256"]:
        raise ValueError("组件库与通过预验证的字节不符。")

    skeleton = build_sysml_skeleton(candidate, requirements["parameters"])
    skeleton_bytes = skeleton.encode("utf-8")
    selected_model = project_model(project)

    user_payload = {
        "任务原文": need,
        "确认整车设计": candidate,
        "数值与观测": public_requirements(requirements),
        "library_sha256": probe["library_sha256"],
        "SysML结构骨架": skeleton,
    }
    messages = [
        {"role": "system", "content": DUAL_COMPONENT_SYSTEM},
        {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False, separators=(",", ":"))},
    ]
    body = {
        **streaming_settings(selected_model, max_tokens=_adaptive_max_output(project, selected_model, messages)),
        "response_format": {"type": "json_object"},
        "messages": messages,
    }

    # 同一确认设计的首次双源码生成动作若已存在则直接复用
    matches = []
    for slot in sorted((project / "执行记录").glob("后续-[0-9][0-9]")):
        launch = object_at(slot / "启动.json")
        if launch.get("动作") != "双源码生成":
            continue
        original = (slot / "出站请求.json").read_bytes()
        if digest(original) != launch["请求SHA256"]:
            raise ValueError("首次源码生成的请求原文与登记摘要不一致。")
        sent = strict_json(strict_json(original)["messages"][-1]["content"])
        sent_req = sent.get("数值与观测", {})
        if sent_req.get("design_sha256") == design_id and sent.get("library_sha256") == probe["library_sha256"]:
            matches.append((slot, launch))
    if len(matches) > 1:
        raise ValueError("该设计有多份组件双源码生成登记，须先核对记录。")
    if matches:
        action, launch = matches[0]
        raw = read_response(action, launch["请求SHA256"])
    else:
        print(f"正在调用 {selected_model} 生成双源码（SysML 骨架 + V13Planar 组件装配）...", flush=True)
        raw, action = request(project, version["输入记录"], version["请求SHA256"], "双源码生成", body)

    choice = strict_json(raw)["choices"][0]
    if choice["finish_reason"] != "stop":
        raise ValueError(f"双源码回复未完整结束（{choice['finish_reason']}），原文见 {action}")
    sources = strict_json(choice["message"]["content"])
    if not isinstance(sources, dict) or not isinstance(sources.get("sysml"), str) or not isinstance(sources.get("modelica"), str):
        raise ValueError(f"双源码回复缺少 sysml 或 modelica 字符串，原文见 {action}")

    raw_sysml = sources["sysml"].encode("utf-8")
    product_modelica = sources["modelica"].encode("utf-8")
    repair_history = []

    def _evaluate(cur_sysml_bytes, cur_product_mo_bytes):
        eff_sysml, imp_map, imp_diff = sysml_import_artifacts(cur_sysml_bytes)
        eff_mo, terr_prov, terr_report = terrain_artifacts(cur_product_mo_bytes, requirements["parameters"])
        temp_manifest = dict(requirements, model_name=MODEL,
                             modelica_sha256=digest(eff_mo), sysml_sha256=digest(eff_sysml))
        rep = reports(temp_manifest, eff_mo, eff_sysml, candidate)
        syntax_issues = _local_sysml_syntax_issues(eff_sysml.decode("utf-8"))
        if syntax_issues:
            rep["languages"]["sysml"]["issues"].extend(syntax_issues)
            rep["languages"]["sysml"]["status"] = "FAIL"
            rep["status"] = "FAIL"
        if terr_prov["status"] != "PASS":
            rep["languages"]["modelica"]["status"] = "FAIL"
            rep["languages"]["modelica"]["issues"].append(strict_json(terr_report)["reason"])
            rep["status"] = "FAIL"
        return eff_sysml, imp_map, imp_diff, eff_mo, terr_prov, terr_report, rep

    eff_sysml, imp_map, imp_diff, eff_mo, terr_prov, terr_report, report = _evaluate(raw_sysml, product_modelica)

    # 第 3 层防护：若 SysML 或 Modelica 检查不通过，在共享预算纠错额度内自动定向打回
    round_idx = 0
    while report["status"] != "PASS" and _can_auto_repair(project):
        round_idx += 1
        repaired_any = False
        if report["languages"]["sysml"]["status"] != "PASS" and _can_auto_repair(project):
            sysml_issues = report["languages"]["sysml"]["issues"]
            print(f"[自动打回 #{round_idx}] SysML 未通过检查（{len(sysml_issues)} 项），正在定向修正...", flush=True)
            fix_user = {
                "design_sha256": design_id,
                "round": round_idx,
                "任务原文": need,
                "确认整车设计": candidate,
                "数值与观测": public_requirements(requirements),
                "SysML结构骨架": skeleton,
                "上次失败SysML": eff_sysml.decode("utf-8"),
                "上次失败原因": sysml_issues,
            }
            fix_messages = [
                {"role": "system", "content": SYSML_SKELETON_REPAIR_SYSTEM},
                {"role": "user", "content": json.dumps(fix_user, ensure_ascii=False, separators=(",", ":"))},
            ]
            fix_body = {
                **streaming_settings(selected_model, max_tokens=_adaptive_max_output(project, selected_model, fix_messages)),
                "messages": fix_messages,
            }
            fix_raw, fix_slot = request(project, version["输入记录"], version["请求SHA256"], "SysML源码纠错", fix_body)
            raw_sysml = extract_source(fix_raw, "sysml")
            repair_history.append({"round": round_idx, "language": "sysml", "slot": fix_slot.name,
                                   "raw_sha256": digest(fix_raw), "issues_before": sysml_issues})
            repaired_any = True

        if report["languages"]["modelica"]["status"] != "PASS" and _can_auto_repair(project):
            mo_issues = report["languages"]["modelica"]["issues"]
            print(f"[自动打回 #{round_idx}] Modelica 组件装配未通过检查（{len(mo_issues)} 项），正在定向修正...", flush=True)
            fix_user = {
                "design_sha256": design_id,
                "round": round_idx,
                "任务原文": need,
                "确认整车设计": candidate,
                "数值与观测": public_requirements(requirements),
                "library_sha256": probe["library_sha256"],
                "上次失败Modelica": product_modelica.decode("utf-8"),
                "上次失败原因": mo_issues,
            }
            fix_messages = [
                {"role": "system", "content": SYSTEM},
                {"role": "user", "content": json.dumps(fix_user, ensure_ascii=False, separators=(",", ":"))},
            ]
            fix_body = {
                **streaming_settings(selected_model, max_tokens=_adaptive_max_output(project, selected_model, fix_messages)),
                "messages": fix_messages,
            }
            fix_raw, fix_slot = request(project, version["输入记录"], version["请求SHA256"], "Modelica源码纠错", fix_body)
            product_modelica = extract_source(fix_raw, "modelica")
            repair_history.append({"round": round_idx, "language": "modelica", "slot": fix_slot.name,
                                   "raw_sha256": digest(fix_raw), "issues_before": mo_issues})
            repaired_any = True

        if not repaired_any:
            break
        eff_sysml, imp_map, imp_diff, eff_mo, terr_prov, terr_report, report = _evaluate(raw_sysml, product_modelica)

    comp_manifest = {
        "authority_mode": "shared_budget",
        "design_sha256": design_id,
        "library_sha256": probe["library_sha256"],
        "probe_sha256": probe["probe_sha256"],
        "probe_csv_sha256": probe["csv_sha256"],
        "probe_dir": probe["probe_dir"],
        "skeleton_sha256": digest(skeleton_bytes),
        "request_action": action.name,
        "raw_sha256": digest(raw),
        "auto_repairs": repair_history,
    }
    manifest = dict(
        requirements,
        model_name=MODEL,
        modelica_sha256=digest(eff_mo),
        sysml_sha256=digest(eff_sysml),
        component_manifest=comp_manifest,
        terrain_mapping=terr_prov,
    )
    if imp_map is not None:
        manifest["sysml_import_mapping"] = imp_map
    checks_bytes = json_bytes(report)
    manifest["checks_sha256"] = digest(checks_bytes)
    manifest_bytes = json_bytes(manifest)

    root = inside(project / "双源码", project)
    root.mkdir(exist_ok=True)
    files = {
        "manifest.json": manifest_bytes,
        "model.mo": eff_mo,
        "model.sysml": eff_sysml,
        LIBRARY: library,
        "SysML骨架.sysml": skeleton_bytes,
        "装配核查.json": checks_bytes,
        "产品装配原文.mo": product_modelica,
        "地形映射.json": terr_report,
    }
    if imp_map is not None:
        files.update({ORIGINAL_SYSML: raw_sysml, SYSML_IMPORT_DIFF: imp_diff})
    path = save_files(root, "装配", files, digest(manifest_bytes))
    print(f"组件整车装配 {report['status']}　{path}")
    print(f"确认设计：{design_id} | 自动纠错次数：{len(repair_history)}")
    if report["status"] == "PASS":
        if __package__:
            from .v13_project_cli import cli_cmd
        else:
            from v13_project_cli import cli_cmd
        print(f'下一步：{cli_cmd()} parse "{project.name}"')
    else:
        print("未能通过源码核查，以下为具体缺项（已停止进入解析与仿真）：")
        for key, evidence in report["languages"].items():
            for issue in evidence["issues"]:
                print(f"  [{key}] {issue}")
        print("本预算纠错额度已用尽（共享预算与首次请求绑定不可中途覆盖），请检查上述源码缺项或在新建项目时预留更宽裕的 --repairs 额度。")
    return int(report["status"] != "PASS")
