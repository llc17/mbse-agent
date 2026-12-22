"""Bind the supported stepped route to an existing product Modelica wrapper."""

import ast
from dataclasses import dataclass
import math
import re

if __package__:
    from .source_gate import _mask
else:
    from source_gate import _mask


_NAME = r"[A-Za-z_][A-Za-z_0-9]*"
_NUMBER = r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
_PARAMETERS = ("stepCount", "stepRise", "stepRun", "lastRise19", "lastRise20",
               "gap19", "gap20", "firstRiserX", "downEntryX")
_MODIFIERS = ("nFaces", "terrainFaces", "terrainLevels")
_GAPS = "cat(1, fill(stepRun, stepCount - 3), {gap19, gap20})"
_RISES = "cat(1, fill(stepRise, stepCount - 2), {lastRise19, lastRise20})"


@dataclass(frozen=True)
class Binding:
    target: str
    value: tuple[int, int]
    statement: tuple[int, int]
    dtype: str | None = None
    size: tuple[int, int] | None = None


def _trim(code, start, end):
    start += len(code[start:end]) - len(code[start:end].lstrip())
    end = start + len(code[start:end].rstrip())
    return start, end


def _parts(code, start, end, separator):
    """Split a masked region at separators outside grouping delimiters."""
    stack = []
    starts = {"(": ")", "[": "]", "{": "}"}
    first = start
    for i in range(start, end):
        char = code[i]
        if char in starts:
            stack.append(starts[char])
        elif char in starts.values():
            if not stack or stack.pop() != char:
                raise ValueError("装配源码的括号不匹配。")
        elif char == separator and not stack:
            yield _trim(code, first, i)
            first = i + 1
    if stack:
        raise ValueError("装配源码的括号未闭合。")
    yield _trim(code, first, end)


def _wrapper(code):
    model = re.fullmatch(rf"\s*(?:within\s*;\s*)?model\s+({_NAME})\b(.*?)\bend\s+\1\s*;\s*",
                         code, re.S)
    if model is None:
        raise ValueError("地形映射需要单个顶层装配 model。")
    start, end = model.span(2)
    if re.search(r"\b(?:model|class|package|block|connector|record|function|algorithm|extends|redeclare)\b",
                 code[start:end]):
        raise ValueError("地形映射支持直接声明 V13Planar.Vehicle 的单层装配。")
    statements = list(_parts(code, start, end, ";"))
    if statements[-1][0] != statements[-1][1]:
        raise ValueError("装配声明或方程缺少结束分号。")
    declarations, equations = {}, []
    component = None
    modifiers = {}
    in_equations = False
    for start, end in statements[:-1]:
        statement = code[start:end]
        section = re.match(r"(?:public|protected|(?:initial\s+)?equation)\b\s*", statement)
        if section:
            start += section.end()
            statement = code[start:end]
            in_equations = "equation" in section[0]
        if in_equations:
            equations.append(statement)
            continue
        if re.match(r"import\s+V13Planar\s*=", statement):
            raise ValueError("装配不得以导入别名替换 V13Planar。")
        vehicle_type = r"\.?V13Planar\s*\.\s*Vehicle"
        if not re.match(r"import\b", statement) and re.search(rf"(?<![.\w]){vehicle_type}\b", statement):
            instance = re.fullmatch(rf"{vehicle_type}\s+({_NAME})\s*\((.*)\)", statement, re.S)
            if instance is None or component is not None:
                raise ValueError("地形映射需要惟一的 V13Planar.Vehicle 实例及具名修改项。")
            component = instance[1]
            left, right = (start + offset for offset in instance.span(2))
            for a, b in _parts(code, left, right, ","):
                match = re.match(rf"(?:each\s+)?(?:final\s+)?({_NAME})\b", code[a:b])
                if match is None:
                    raise ValueError("组件修改项须具名。")
                name = match[1]
                if name in modifiers:
                    raise ValueError(f"重复的组件修改项：{name}")
                modifiers[name] = None
                if name in _MODIFIERS:
                    value = re.fullmatch(rf"{name}\s*=\s*(.+)", code[a:b], re.S)
                    if value is None:
                        raise ValueError(f"地形修改项须为直接赋值：{name}")
                    value_start, value_end = value.span(1)
                    modifiers[name] = Binding(f"{component}.{name}", (a + value_start, a + value_end), (a, b))
            continue
        declaration = re.fullmatch(
            rf"(?:(?:final|protected|public)\s+)*parameter\s+(Real|Integer)\s+({_NAME})\s*"
            rf"(?:\[([^\[\]]+)\]\s*)?(?:\([^()]*\)\s*)?(?:=\s*(.+))?", statement, re.S)
        if declaration:
            dtype, name, size, value = declaration.groups()
            if name in declarations:
                raise ValueError(f"重复的参数声明：{name}")
            if value is None:
                declarations[name] = None
                continue
            a, b = declaration.span(4)
            dimensions = None
            if size is not None:
                left, right = declaration.span(3)
                dimensions = _trim(code, start + left, start + right)
            declarations[name] = Binding(name, (start + a, start + b), (start, end), dtype, dimensions)
    if component is None or any(name not in modifiers for name in _MODIFIERS):
        raise ValueError("需要显式绑定 V13Planar.Vehicle 的 nFaces、terrainFaces 和 terrainLevels。")
    if any(re.match(rf"{component}\s*\.\s*(?:{'|'.join(_MODIFIERS)})\b", equation)
           for equation in equations):
        raise ValueError("组件地形同时出现在修改项与方程中。")
    return component, declarations, modifiers, equations


def _expression(code):
    if not re.fullmatch(r"[A-Za-z_0-9+*.,(){}\-\s]+", code) or re.search(r"\b[0-9]+[A-Za-z_]", code):
        raise SyntaxError("expression outside terrain subset")
    return ast.parse("(" + code.replace("{", "[").replace("}", "]") + ")", mode="eval").body


def _same_expression(code, expected):
    try:
        return ast.dump(_expression(code)) == ast.dump(_expression(expected))
    except SyntaxError:
        return False


def _legacy_length(code, leading):
    """Recognize the old uniform flight followed by the two deliberately special steps."""
    if not code.startswith("{") or not code.endswith("}"):
        return None
    fields = [field.strip() for field in code[1:-1].split(",")]
    if len(fields) < leading + 2 or any(not re.fullmatch(_NUMBER, field) for field in fields):
        return None
    values = [float(field) for field in fields]
    if all(math.isfinite(value) and value > 0 for value in values) and len(set(values[:-2])) <= 1:
        return len(values)
    return None


def _route_geometry(parameters):
    missing = set(_PARAMETERS) - parameters.keys()
    if missing:
        raise ValueError("确认地形缺少参数：" + "、".join(sorted(missing)))
    confirmed = {name: parameters[name] for name in _PARAMETERS}
    try:
        finite = all(type(value) in (int, float) and math.isfinite(value) for value in confirmed.values())
    except OverflowError:
        finite = False
    if not finite:
        raise ValueError("确认地形参数须为有限实数。")
    count = int(confirmed["stepCount"])
    if (confirmed["stepCount"] != count or not 3 <= count <= 10000
            or any(confirmed[name] <= 0 for name in _PARAMETERS[1:7])):
        raise ValueError("地形须由正尺度常规阶与两个尾阶构成，级数须为 3 至 10000 的整数。")
    dimensions = {"rises": count, "gaps": count - 1, "nFaces": 2 * count,
                  "terrainFaces": 2 * count, "terrainLevels": 2 * count + 1}
    first = float(confirmed["firstRiserX"])
    ascent = [first]
    height = 0.0
    rises = [confirmed["stepRise"]] * (count - 2) + [confirmed["lastRise19"], confirmed["lastRise20"]]
    for rise in rises:
        if height + rise <= height:
            raise ValueError("确认地形的级高无法在浮点精度内区分。")
        height += rise
    gaps = [confirmed["stepRun"]] * (count - 3) + [confirmed["gap19"], confirmed["gap20"]]
    for gap in gaps:
        ascent.append(ascent[-1] + gap)
    last = ascent[-1]
    entry = float(confirmed["downEntryX"])
    descent = [entry + (last - face) for face in reversed(ascent)]
    faces = ascent + descent
    if (any(right <= left for left, right in zip(faces, faces[1:]))
            or not all(math.isfinite(value) for value in (last, height, descent[-1]))):
        raise ValueError("确认地形的立面须有限并严格递增。")
    endpoints = {"first_riser_x": first, "last_ascent_riser_x": last, "down_entry_x": entry,
                 "last_descent_riser_x": descent[-1], "platform_height": height}
    return confirmed, dimensions, endpoints


def map_terrain(source: bytes, parameters: dict) -> tuple[bytes, dict]:
    """Patch only established terrain bindings and return reproducible edit evidence."""
    confirmed, dimensions, endpoints = _route_geometry(parameters)
    original = source.decode("utf-8")
    code = _mask(original)
    component, declarations, modifiers, equations = _wrapper(code)
    edits, owned, terrain_statements = {}, {}, set()
    fixed_sizes = []

    def read(span):
        start, end = span
        return code[start:end]

    def parameter(name, dtype, array):
        binding = declarations.get(name)
        if binding is None or binding.dtype != dtype or (binding.size is not None) != array:
            raise ValueError(f"地形参数缺少惟一的 {dtype} 声明绑定：{name}")
        if any(re.match(rf"{name}\s*(?:=|\[)", equation) for equation in equations):
            raise ValueError(f"地形参数同时出现在声明与方程中：{name}")
        return binding

    for name, value in confirmed.items():
        dtype = "Integer" if name == "stepCount" else "Real"
        binding = parameter(name, dtype, False)
        literal = read(binding.value)
        pattern = r"[0-9]+" if dtype == "Integer" else _NUMBER
        if not re.fullmatch(pattern, literal) or float(literal) != value:
            raise ValueError(f"地形标量声明与确认参数不符：{name}")

    def replace(span, target, value):
        start, end = span
        before = original[start:end]
        if _same_expression(read(span), value):
            return
        if before != read(span):
            raise ValueError(f"需改写的地形表达式含有内嵌注释或字符串：{target}")
        edits[span] = {"target": target, "line": original.count("\n", 0, start) + 1,
                       "before": before, "after": value}

    def trace(binding, dtype, size=None, alternate_size=None, stop_name=None):
        seen = set()
        while True:
            terrain_statements.add(binding.statement)
            ref = read(binding.value)
            if not re.fullmatch(_NAME, ref) or ref == stop_name:
                return binding
            if ref in seen or ref in _PARAMETERS:
                raise ValueError(f"地形别名有循环或引用了不同的已确认参数：{ref}")
            seen.add(ref)
            binding = parameter(ref, dtype, size is not None)
            owned[ref] = binding
            if binding.size is not None:
                old_size = read(binding.size)
                if re.fullmatch(r"[0-9]+", old_size):
                    fixed_sizes.append((ref, old_size, size, alternate_size))
                elif not (_same_expression(old_size, size) or
                          alternate_size and _same_expression(old_size, alternate_size)):
                    raise ValueError(f"不支持的地形数组维数：{ref}")
                replace(binding.size, ref + "[]", size)

    nfaces = trace(modifiers["nFaces"], "Integer")
    count_text = read(nfaces.value)
    if not (re.fullmatch(r"[0-9]+", count_text) or _same_expression(count_text, "2*stepCount")):
        raise ValueError("不支持的 nFaces 绑定，需要立面数或 2*stepCount。")
    if re.fullmatch(r"[0-9]+", count_text):
        fixed_sizes.append((nfaces.target, count_text, "2*stepCount", None))
    replace(nfaces.value, nfaces.target, "2*stepCount")

    def helper(binding, function, arg_count):
        start, end = binding.value
        match = re.fullmatch(rf"V13Planar\s*\.\s*{function}\s*\((.*)\)", code[start:end], re.S)
        if match is None:
            raise ValueError(f"组件地形须由 V13Planar.{function} 生成：{binding.target}")
        a, b = match.span(1)
        args = list(_parts(code, start + a, start + b, ","))
        if len(args) != arg_count or any(left == right for left, right in args):
            raise ValueError(f"V13Planar.{function} 的地形参数数量或形状不符。")
        return [Binding(f"{binding.target}:{function}[{i}]", arg, binding.statement)
                for i, arg in enumerate(args, 1)]

    def ascending(binding, size, standard, leading):
        active = trace(binding, "Real", size)
        value = read(active.value)
        length = _legacy_length(value, leading)
        if not _same_expression(value, standard) and length is None:
            raise ValueError(f"不支持的上行地形数组：{active.target}（应使用参数化表达式 {standard}）")
        replace(active.value, active.target, standard)
        return length

    faces = trace(modifiers["terrainFaces"], "Real", "2*stepCount")
    first, gaps, down_entry = helper(faces, "mirrorFaces", 3)
    for binding, name in ((first, "firstRiserX"), (down_entry, "downEntryX")):
        active = trace(binding, "Real", stop_name=name)
        if read(active.value) != name:
            raise ValueError(f"V13Planar.mirrorFaces 的锚点须引用确认参数：{name}")
    gap_length = ascending(gaps, "stepCount - 1", _GAPS, 0)

    levels = trace(modifiers["terrainLevels"], "Real", "2*stepCount + 1", "2*stepCount")
    rises, = helper(levels, "mirrorLevels", 1)
    rise_length = ascending(rises, "stepCount", _RISES, 1)

    if rise_length is not None and gap_length is not None and rise_length != gap_length + 1:
        raise ValueError("旧级高与立面间距的数组长度描述了不同级数。")
    source_counts = {int(confirmed["stepCount"])}
    if rise_length is not None:
        source_counts.add(rise_length)
    if gap_length is not None:
        source_counts.add(gap_length + 1)
    source_sizes = {"stepCount": source_counts, "stepCount - 1": {n - 1 for n in source_counts},
                    "2*stepCount": {2 * n for n in source_counts},
                    "2*stepCount + 1": {2 * n + 1 for n in source_counts}}
    for target, literal, size, alternate in fixed_sizes:
        allowed_sizes = source_sizes[size] | source_sizes.get(alternate, set())
        if literal.lstrip("0") not in {str(n) for n in allowed_sizes}:
            raise ValueError(f"地形数组维数或立面数无法由旧数组或确认级数解释：{target}")

    affected = {name for name, binding in owned.items()
                if any(binding.statement[0] <= span[0] < binding.statement[1] for span in edits)}
    dependencies = {name: set(re.findall(_NAME, read(binding.value))) & owned.keys()
                    for name, binding in owned.items()}
    previous = set()
    while affected != previous:
        previous = affected.copy()
        affected.update(name for name, refs in dependencies.items() if refs & previous)
    for name in sorted(affected):
        for reference in re.finditer(rf"(?<![.\w]){name}\b", code):
            if not any(start <= reference.start() < end for start, end in terrain_statements):
                raise ValueError(f"地形参数也被非地形装配使用，无法独立映射：{name}")

    result = original
    for (start, end), edit in sorted(edits.items(), reverse=True):
        result = result[:start] + edit["after"] + result[end:]
    return result.encode("utf-8"), {"component": component, "parameters": confirmed, "dimensions": dimensions,
                                     "endpoints_m": endpoints, "edits": [edits[span] for span in sorted(edits)]}
