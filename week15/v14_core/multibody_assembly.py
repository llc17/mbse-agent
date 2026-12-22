"""V13 M3 通用多体确定性物理骨架生成、控制区段静态门禁、多库落盘验真与自动装配闭环。"""

from __future__ import annotations

from collections import Counter
from decimal import Decimal
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import sys
from typing import Any

_MODULE_DIR = str(Path(__file__).resolve().parent)
if _MODULE_DIR not in sys.path:
    sys.path.insert(0, _MODULE_DIR)

if __package__:
    from .component_assembly import (
        ORIGINAL_SYSML,
        SYSML_IMPORT_DIFF,
        _can_auto_repair,
        _local_sysml_syntax_issues,
        public_requirements,
        sysml_import_artifacts,
    )
    from .component_budget import MODULES
    from .design_followup import object_at, read_response, request
    from .design_generation import _adaptive_max_output
    from .design_request import json_bytes, project_model, save_files
    from .design_runtime import strict_json
    from .design_tools import IDENTIFIER, digest_file, finite, inside, same_number
    from .model_settings import streaming_settings
    from .multibody_mapping import (
        MULTIBODY_SCHEMA,
        MultibodyMappingError,
        verify_audit_totals,
    )
    from .multibody_schema import RESERVED_IDS
    from .source_gate import (
        _ARRAY_VALUE_ATTRS,
        _find_top_level_equals,
        _mask,
        _match_balanced,
        _scan_to_semicolon,
        _skip_ws,
        _split_top_level,
        check_source,
        find_missing_each_modifiers,
    )
    from .source_repair import extract_source
    from .sysml_connections import build_sysml_skeleton, inspect_connections
else:
    from component_assembly import (
        ORIGINAL_SYSML,
        SYSML_IMPORT_DIFF,
        _can_auto_repair,
        _local_sysml_syntax_issues,
        public_requirements,
        sysml_import_artifacts,
    )
    from component_budget import MODULES
    from design_followup import object_at, read_response, request
    from design_generation import _adaptive_max_output
    from design_request import json_bytes, project_model, save_files
    from design_runtime import strict_json
    from design_tools import IDENTIFIER, digest_file, finite, inside, same_number
    from model_settings import streaming_settings
    from multibody_mapping import (
        MULTIBODY_SCHEMA,
        MultibodyMappingError,
        verify_audit_totals,
    )
    from multibody_schema import RESERVED_IDS
    from source_gate import (
        _ARRAY_VALUE_ATTRS,
        _find_top_level_equals,
        _mask,
        _match_balanced,
        _scan_to_semicolon,
        _skip_ws,
        _split_top_level,
        check_source,
        find_missing_each_modifiers,
    )
    from source_repair import extract_source
    from sysml_connections import build_sysml_skeleton, inspect_connections


MULTIBODY_LIBRARY_KIND = "v13_multibody"
MULTIBODY_LIBRARIES = ("V13Planar.mo", "V13MultiBody.mo")
CONTROL_GATE_VERSION = "v13.2_gate_v1"
SUPPORTED_CONTROL_GATE_VERSIONS = frozenset({CONTROL_GATE_VERSION})
PRIMITIVES_LIBRARY_FILE = "V13ControlPrimitives.mo"
PRIMITIVES_PROBE_FILE = "V13ControlPrimitivesProbe.mo"
MULTIBODY_LIBRARIES_WITH_PRIMITIVES = ("V13Planar.mo", "V13MultiBody.mo", PRIMITIVES_LIBRARY_FILE)
MULTIBODY_PROBE_FILE = "V13MultiBodyProbe.mo"
MULTIBODY_MODEL_NAME = "V13MultiBodyVehicle"
_EXTRA_RESERVED_NAMES = frozenset({"MB", "Modelica", "V13MultiBody", "V13Planar", "V13ControlPrimitives"})
_STANDARD_PROBE_CACHE_ROOT = Path(__file__).resolve().parent.parent / "results" / "component-probe-cache"
_MAX_SOFT_START_S = Decimal("3.0")

# 5 类预验证控制原语精确参数/端口白名单（与 modules/V13ControlPrimitives.mo 1-to-1 对齐）
_PRIMITIVE_SPECS: dict[str, dict[str, Any]] = {
    "ContactConfirm": {
        "params": frozenset({"FnMin", "FnRelease", "tHold", "tRelease", "initConfirmed"}),
        "required_inputs": frozenset({"fn"}),
        "array_inputs": frozenset(),
        "forbidden_inputs": frozenset(),
        "outputs": frozenset({"confirmed", "confirmLevel"}),
    },
    "TractionWheelDrive": {
        "params": frozenset({
            "radius", "torqueLimit", "frictionMu", "maxFrictionUtil",
            "kpVel", "kvSpin", "minAirborneTorque", "fnRef", "smoothWidth",
        }),
        "required_inputs": frozenset({"vTarget", "vActual", "omegaCW", "fn"}),
        "array_inputs": frozenset(),
        "forbidden_inputs": frozenset(),
        "outputs": frozenset({"torque", "torqueEnvelope", "slipSpeed"}),
    },
    "RateLimitedRamp": {
        "params": frozenset({"yInit", "maxRate", "yMin", "yMax", "smoothCorner"}),
        "required_inputs": frozenset({"u"}),
        "array_inputs": frozenset(),
        "forbidden_inputs": frozenset(),
        "outputs": frozenset({"y", "dydt"}),
    },
    "SequentialStageLatch": {
        "params": frozenset({"nStages", "initStage", "minDwell", "allowReset"}),
        "required_inputs": frozenset({"advance"}),
        "array_inputs": frozenset({"advance"}),
        "forbidden_inputs": frozenset({"reset"}),
        "outputs": frozenset({"stage", "isStage", "dwellTime"}),
    },
    "PitchGuard": {
        "params": frozenset({
            "pitchSoftPos", "pitchHardPos", "pitchSoftNeg", "pitchHardNeg",
            "minSpeedScale", "kpGuard", "kdGuard", "maxGuardBias", "pitchRateWeight",
        }),
        "required_inputs": frozenset({"pitch", "pitchRate"}),
        "array_inputs": frozenset(),
        "forbidden_inputs": frozenset(),
        "outputs": frozenset({"speedScale", "guardBias", "severity", "active"}),
    },
}

_PRIMITIVE_DEFAULTS: dict[str, dict[str, Decimal]] = {
    "ContactConfirm": {
        "FnMin": Decimal("20.0"),
        "FnRelease": Decimal("10.0"),
        "tHold": Decimal("0.05"),
        "tRelease": Decimal("0.02"),
    },
    "TractionWheelDrive": {
        "radius": Decimal("0.15"),
        "torqueLimit": Decimal("100.0"),
        "frictionMu": Decimal("0.8"),
        "maxFrictionUtil": Decimal("0.90"),
        "kpVel": Decimal("250.0"),
        "kvSpin": Decimal("15.0"),
        "minAirborneTorque": Decimal("0.5"),
        "fnRef": Decimal("50.0"),
        "smoothWidth": Decimal("1.0"),
    },
    "RateLimitedRamp": {
        "yInit": Decimal("0.0"),
        "maxRate": Decimal("0.5"),
        "yMin": Decimal("-1e9"),
        "yMax": Decimal("1e9"),
        "smoothCorner": Decimal("0.01"),
    },
    "SequentialStageLatch": {
        "nStages": Decimal("4"),
        "initStage": Decimal("1"),
        "minDwell": Decimal("0.05"),
    },
    "PitchGuard": {
        "pitchSoftPos": Decimal("0.35"),
        "pitchHardPos": Decimal("0.55"),
        "pitchSoftNeg": Decimal("0.35"),
        "pitchHardNeg": Decimal("0.55"),
        "minSpeedScale": Decimal("0.15"),
        "kpGuard": Decimal("1.0"),
        "kdGuard": Decimal("0.25"),
        "maxGuardBias": Decimal("1.0"),
        "pitchRateWeight": Decimal("0.20"),
    },
}

_PRIM_DECL_RE = re.compile(r"^V13ControlPrimitives\s*\.\s*([A-Za-z_][A-Za-z0-9_]*)\b([\s\S]*)$")
_PERIODIC_CLOCK_FUNC_RE = re.compile(r"\b(sin|cos|tan|mod|rem|floor|ceil)\s*\(")
_RAW_CONTACT_FORCE_MEMBER_RE = re.compile(
    r"(?<![A-Za-z0-9_.])([A-Za-z_][A-Za-z0-9_]*)\s*\.\s*(contactNormal|contactUp)\b"
)
_RAW_CONTACT_FORCE_IDENT_RE = re.compile(
    r"^([A-Za-z_][A-Za-z0-9_]*)_(contactNormal|contactUp)$"
)
_OMEGA_CW_MEMBER_RE = re.compile(
    r"(?<![A-Za-z0-9_.])([A-Za-z_][A-Za-z0-9_]*)\s*\.\s*omegaCW\b"
)
_OMEGA_CW_IDENT_RE = re.compile(
    r"^([A-Za-z_][A-Za-z0-9_]*)_omegaCW$"
)
_TRANS_VEL_MEMBER_RE = re.compile(
    r"(?<![A-Za-z0-9_.])([A-Za-z_][A-Za-z0-9_]*)\s*\.\s*(vx|vz)\b"
)
_MODELICA_EXPR_KEYWORDS = frozenset({
    "if", "then", "else", "elseif", "and", "or", "not", "true", "false",
    "noEvent", "smooth", "min", "max", "abs", "sign", "sqrt", "exp", "log", "log10",
    "sin", "cos", "tan", "asin", "acos", "atan", "atan2", "sinh", "cosh", "tanh",
    "mod", "rem", "floor", "ceil", "div", "integer", "pre", "edge", "change",
    "initial", "terminal", "der", "reinit", "sample", "delay", "fill", "zeros", "ones",
    "Modelica", "Constants", "pi",
})
_UNSET = object()

FENCE_LOCKED_PARAMS_BEGIN = "// === V13_LOCKED_PARAMS_BEGIN ==="
FENCE_LOCKED_PARAMS_END = "// === V13_LOCKED_PARAMS_END ==="
FENCE_LOCKED_COMPONENTS_BEGIN = "// === V13_LOCKED_COMPONENTS_BEGIN ==="
FENCE_LOCKED_COMPONENTS_END = "// === V13_LOCKED_COMPONENTS_END ==="
FENCE_AI_CONTROL_VARS_BEGIN = "// === V13_AI_CONTROL_VARS_BEGIN ==="
FENCE_AI_CONTROL_VARS_END = "// === V13_AI_CONTROL_VARS_END ==="
FENCE_LOCKED_TOPOLOGY_BEGIN = "// === V13_LOCKED_TOPOLOGY_BEGIN ==="
FENCE_LOCKED_TOPOLOGY_END = "// === V13_LOCKED_TOPOLOGY_END ==="
FENCE_AI_CONTROL_EQUATIONS_BEGIN = "// === V13_AI_CONTROL_EQUATIONS_BEGIN ==="
FENCE_AI_CONTROL_EQUATIONS_END = "// === V13_AI_CONTROL_EQUATIONS_END ==="
FENCE_LOCKED_FOOTER_BEGIN = "// === V13_LOCKED_FOOTER_BEGIN ==="
FENCE_LOCKED_FOOTER_END = "// === V13_LOCKED_FOOTER_END ==="

_ALL_FENCES = (
    FENCE_LOCKED_PARAMS_BEGIN,
    FENCE_LOCKED_PARAMS_END,
    FENCE_LOCKED_COMPONENTS_BEGIN,
    FENCE_LOCKED_COMPONENTS_END,
    FENCE_AI_CONTROL_VARS_BEGIN,
    FENCE_AI_CONTROL_VARS_END,
    FENCE_LOCKED_TOPOLOGY_BEGIN,
    FENCE_LOCKED_TOPOLOGY_END,
    FENCE_AI_CONTROL_EQUATIONS_BEGIN,
    FENCE_AI_CONTROL_EQUATIONS_END,
    FENCE_LOCKED_FOOTER_BEGIN,
    FENCE_LOCKED_FOOTER_END,
)

_FORBIDDEN_CONTROL_PATTERNS = (
    (re.compile(r"\bconnect\s*\("), "connect(...)"),
    (re.compile(r"\bV13MultiBody\s*\."), "V13MultiBody."),
    (re.compile(r"\bV13Planar\s*\."), "V13Planar."),
    (re.compile(r"\bModelica\s*\.\s*Mechanics\b"), "Modelica.Mechanics"),
    (re.compile(r"\bexternal\b|\bExternalObject\b"), "external / ExternalObject"),
    (re.compile(r"\bModelica\s*\.\s*Utilities\b"), "Modelica.Utilities"),
    (re.compile(r"\binitial\s+(?:equation|algorithm)\b"), "initial equation / initial algorithm"),
    (re.compile(r"\balgorithm\b"), "algorithm"),
    (re.compile(r"\bequation\b"), "equation"),
    (re.compile(r"\bparameter\b"), "parameter"),
    (re.compile(r"\bannotation\b"), "annotation"),
    (re.compile(r"\b(?:protected|public)\b"), "protected / public 分节关键字"),
    (re.compile(r"\b(?:import|extends|inner|outer|redeclare|replaceable|within)\b"), "结构导入/重声明关键字"),
    (re.compile(r"\b(?:model|package|block|connector|record|class|function|operator)\b"), "类/函数定义关键字"),
)

_PLACEHOLDER_RE = re.compile(
    r"```|\b(?:TODO|FIXME|placeholder|pseudocode|omitted for brevity)\b|(?:其余略|待补全|此处省略)",
    re.IGNORECASE,
)
_ZERO_LITERAL_RE = re.compile(r"^[+-]?(?:0+(?:\.0*)?|\.0+)(?:[eE][+-]?\d+)?$")
_NUMBER_LITERAL_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
_EXP_NUM_PREFIX_RE = re.compile(r"(?:^|[^A-Za-z0-9_])(?:\d+(?:\.\d*)?|\.\d+)$")
_UNARY_PREV_WORDS = frozenset({"if", "then", "else", "elseif", "and", "or", "not"})
_IDENT_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_STANDALONE_T_RE = re.compile(r"\bt\b")
_FOR_T_LOOP_RE = re.compile(r"\bfor\s+t\s+in\b")
_VAR_DECL_RE = re.compile(
    r"^(?:(?:final|discrete|constant)\s+)*"
    r"(Real|Integer|Boolean|Modelica\.Units\.SI\.[A-Za-z_][A-Za-z0-9_]*)\b(.*)$",
    re.S,
)
_FENCE_SMUGGLE_RE = re.compile(r"V13_LOCKED_|V13_AI_CONTROL_")

MULTIBODY_DUAL_SYSTEM = f"""你正在为 V13 通用多体爬楼小车生成 SysML v2 系统模型与 Modelica 控制区段。
物理零件、参数、地形折线、连接、EnergyLedger 能量台账和全部观测输出均已由程序锁定在确定性物理骨架（V13MultiBody）中，你绝不能改写物理骨架，只需输出控制变量声明与控制方程，程序会自动确定性拼入骨架。

只返回严格 JSON 对象，不要 Markdown 代码围栏或额外说明，包含 4 个字符串字段：
- "model_name"：顶层 Modelica 模型类名（合法 ASCII 标识符，默认 "{MULTIBODY_MODEL_NAME}"）；
- "sysml"：完整合法的 SysML v2 源码；
- "control_vars"：填入 `V13_AI_CONTROL_VARS` 的局部控制辅助变量声明（若无需辅助变量请写空字符串 ""）；
- "control_equations"：填入 `V13_AI_CONTROL_EQUATIONS` 的控制方程（非空）。

【SysML v2 要求】
1. 必须原样保留用户消息中「SysML结构骨架」里的 `package`、`private import ScalarValues::*;`、全部 `part def`、`port`、
   全部映射 `attribute`（原名与精确十进制字面量）、全部 `part` 用法及全部 `connection <编号> connect <端点A.端口A> to <端点B.端口B>`。
2. 禁止删除连接、修改端口或将连接降级为 Boolean 属性；所有 `import` 须带显式可见性（如 `private import`）；保持全部花括号闭合、语法完全合法。

【Modelica 控制区段要求（拼入 V13MultiBody 锁定骨架）】
1. 仔细核对用户消息中的「允许控制接口」与「物理骨架预览」：
   - 每个主动轮 `<wid>`：必须在 `control_equations` 中对 `<wid>_cmdTorque`（单位 N·m）赋值且仅赋值 1 次；禁止全部主动轮恒赋字面量 0。限幅时仅当「允许控制接口」中该轮的 `torque_limit_param` 非空（例如 `<wid>_torqueLimit`）才可使用该参数（如 `noEvent(max(-<wid>_torqueLimit, min(<wid>_torqueLimit, ...)))`）；若 `torque_limit_param` 为空（`null`），则骨架未声明 `<wid>_torqueLimit`，请按确认设计的额定扭矩常量限幅。
     · 转速接口区分：`<wid>.relOmega` 为电机轴相对角速度（与驱动功率对应：`drivePower = driveTorque * relOmega`）；`<wid>.omegaCW` 为世界系绝对顺时针滚速（轮缘线速度近似 `<wid>.omegaCW * <wid>_radius`）。
     · 通用多体控制工程原则（不针对具体车型写死控制律，按确认方案自然实现）：① 主动驱动轮速度闭环优先采用各轮自身轮缘线速度（`<wid>.omegaCW * <wid>_radius`）做独立反馈与限速，防止车体受阻时悬空轮持续空转飞车；② 无明确降额要求时，驱动扭矩限幅可直接使用完整额定扭矩上限（`<wid>_torqueLimit`），不要无故打折。
   - 从动轮（`driven=false`）：已在锁定拓扑区硬连 `<wid>.driveTorque = 0.0`，不暴露 `<wid>_cmdTorque`，严禁对其赋值。
   - 每个直线伸缩机构 `<mid>`：位置伺服须对 `<mid>_cmdS`（m）赋值 1 次；直驱须对 `<mid>_cmdForce`（N）赋值 1 次。
   - 每个转动摆臂机构 `<mid>`：位置伺服须对 `<mid>_cmdDeg`（度 °，锁定骨架会自动乘 `Modelica.Constants.pi / 180.0` 接入 `phiTarget`）赋值 1 次；直驱须对 `<mid>_cmdTorque`（N·m）赋值 1 次。
2. 可读取的锁定状态与参数：Modelica 内置仿真时间变量是 `time`（严禁使用未声明变量 `t`）；车体 `chassis.x`/`chassis.z`/`chassis.pitch`/`chassis.vx`/`chassis.vz`/`chassis.pitchRate`，各轮 `<wid>.x`/`<wid>.z`/`<wid>.vx`/`<wid>.omegaCW`/`<wid>.relOmega`/`<wid>.compression`/`<wid>.supportStep`/`<wid>.topSupport`，各机构 `<mid>.s`/`<mid>.v` 或 `<mid>.phiDeg`/`<mid>.w`，以及「物理骨架预览」中实际声明的顶层锁定参数（含 `totalVehicleMass`、地形通用数组 `nFaces`、`faces[1..nFaces]`、`levels[1..nFaces+1]` 与 `terrainStartZ`/`terrainEndZ`/`terrainPeakZ`，以及当前地形实际导出的标量锚点；禁止引用未在「物理骨架预览」中声明的地形专属锚点）。
3. 阶段切换、限幅和条件分支强烈建议使用 `noEvent(...)` 包裹，避免 DASSL 求解器事件抖振。
4. `control_vars` 仅允许声明局部辅助变量（`Real` / `Integer` / `Boolean` / `constant Real`），严禁写入 `protected` / `public` 分节关键字，不得与任何锁定参数/输出/部件重名；数组属性修饰必须加 `each`（如 `Real buf[2](each start=0.0, each fixed=true);`）；允许对 `control_vars` 中自建状态使用 `der(...)` 或 `reinit(...)`。
5. 严禁在控制区出现：`connect(`、`V13MultiBody.`、`V13Planar.`、`Modelica.Mechanics`、`external`、`Modelica.Utilities`、`initial equation`、`algorithm`、`parameter`、`annotation`、`protected`/`public`、修改锁定组件/端口/输出、或对非自建状态变量使用 `der(...)`。"""

MULTIBODY_MODELICA_REPAIR_SYSTEM = """你正在修复 V13 通用多体装配模型（V13MultiBody）的控制区段。
物理骨架（参数、零件、地形、连接、台账、观测）由程序锁死，你不得重写整份 Modelica 文件，只需输出修复后的控制变量声明和控制方程，程序将自动拼入锁定物理骨架。

只返回严格 JSON 对象（不要代码围栏或说明），包含 2 个字符串字段：
- "control_vars"：修复后的 `V13_AI_CONTROL_VARS` 内容（无辅助变量写 ""；严禁写 `protected`/`public` 分节关键字）；
- "control_equations"：修复后的 `V13_AI_CONTROL_EQUATIONS` 内容（非空）。

请逐项修复「上次失败原因」中的全部静态门禁与编译错误，确保：
1. 每个主动轮 `<wid>_cmdTorque` 与每个机构指令变量（`<mid>_cmdS` / `<mid>_cmdForce` / `<mid>_cmdDeg` / `<mid>_cmdTorque`）恰被赋值 1 次，且不得全部主动轮恒赋 0；
2. 禁止出现 `connect(`、`V13MultiBody.`、`V13Planar.`、`Modelica.Mechanics`、`external`、`Modelica.Utilities`、`initial equation`、`algorithm`、`parameter`、`annotation`、`protected`/`public`、修改非授权/锁定变量或对非自建状态变量使用 `der(...)`；
3. 限幅与地形参数须以用户消息中的「允许控制接口」与「物理骨架」实际声明为准：仅当 `torque_limit_param` 非空时引用 `<wid>_torqueLimit`（否则按确认设计额定扭矩常量限幅），地形可读取 `nFaces`、`faces[1..nFaces]`、`levels[1..nFaces+1]` 及实际导出的标量锚点；Modelica 内置仿真时间变量是 `time`，严禁使用未声明变量 `t`；
4. 数组属性修饰须带 `each`，条件切换与限幅建议使用 `noEvent(...)`；
5. 通用多体控制工程原则：主动驱动轮速度闭环优先采用各轮自身轮缘线速度（`<wid>.omegaCW * <wid>_radius`）做独立反馈与限速，防止车体受阻时悬空轮持续空转飞车；无明确降额要求时，驱动扭矩限幅可直接使用完整额定扭矩上限（`<wid>_torqueLimit`），不要无故打折。"""

MULTIBODY_SYSML_REPAIR_SYSTEM = """交付一份完整且语法合法的 SysML v2 源文件（纯文本，从 package 至最后的右花括号，不要 Markdown 围栏或解释）。
必须原样保留用户消息中提供的「SysML结构骨架」里的 package、private import ScalarValues::*;、所有 part def、port、
全部映射 attribute（原名与精确十进制数值）、所有 part 用法以及所有 connection <编号> connect <端点A.端口A> to <端点B.端口B> 声明，
并逐项修复列出的所有上次失败原因。禁止省略连接、修改端口或把连接写成布尔属性。"""

CONTROL_GATE_V1_PROMPT_NOTE = """
【闭环控制反开环时间表门禁（v13.2_gate_v1，台阶地形 nFaces > 0 生效；平地 nFaces == 0 豁免）】
- 所有爬阶阶段切换、机构动作与驱动分配必须由真实物理传感信号（接触法向力 `<wid>.contactNormal`、轮心/车体位置、仰角 `chassis.pitch`、转速等）闭环驱动，严禁编排按 `time` 定时触发的开环时间表：
  1. `time` 仅允许用于起步短软斜坡（比较阈值须为常数且 `<= 3.0 s`，全模型最多 1 个不同 `time` 切换阈值；延迟斜坡 `(time - t0) / T` 须满足 `t0 <= 3.0` 且 `t0 + T <= 3.0`，`time / T` 须满足 `T <= 3.0`）；
  2. 严禁在 `when` / `elsewhen` 条件或 `sin/cos/tan/mod/rem/floor/ceil(...)` 中使用 `time` 或 `time` 派生变量；
  3. 严禁构造无物理条件 `when ... then reinit(x, 0.0); end when;` 清零的自由运行恒速时钟 `der(x) = 非零常数`（带物理事件 `reinit` 清零的驻留计时器合法放行）。"""

CONTROL_PRIMITIVES_PROMPT_CARD = """
【5 类预验证控制原语接口卡片（V13ControlPrimitives，推荐优先选用以防事件抖振与代数环）】
- 声明规则：仅可在 `control_vars`（`V13_AI_CONTROL_VARS`）中以标量形式声明 `V13ControlPrimitives.<原语名> <实例名>(参数名=值);`（支持无括号默认参数与多行写法，参数值可引用锁定骨架参数如 `radius=rearMain_radius`）；禁止数组型原语实例、禁止 `= rhs` 声明绑定；**括号内仅允许下表所列参数名，严禁把输入/输出端口名（如 `fn=`、`vTarget=`、`pitch=`、`torque=`）写入声明括号**；
- 绑定与读取规则：仅在 `control_equations`（`V13_AI_CONTROL_EQUATIONS`）中对每个实例的**全部必填输入端口**各精确赋值 1 次（`<实例名>.<输入端口> = <表达式>;`，禁止在 `when` 块内绑定输入）；右侧仅允许读取下表所列输出端口（`<实例名>.<输出端口>`），禁止读取内部 protected 变量、禁止对原语实例或端口使用 `der(...)` / `reinit(...)`。
1. `V13ControlPrimitives.ContactConfirm`（轮地接触消抖迟滞确认器）：
   - 参数：`FnMin`(默认 20.0 N)、`FnRelease`(默认 10.0 N，须 `<= FnMin`)、`tHold`(默认 0.05 s)、`tRelease`(默认 0.02 s)、`initConfirmed`(默认 `false`)
   - 必填输入：`fn`（通常接 `<wid>.contactNormal`）
   - 输出：`confirmed`(Boolean)、`confirmLevel`(Real, `[0, 1]`)
2. `V13ControlPrimitives.TractionWheelDrive`（附着包络与打滑感知平滑轮驱）：
   - 参数：`radius`（须填 `<wid>_radius`）、`torqueLimit`（有 `<wid>_torqueLimit` 时填该参数）、`frictionMu`（可填 `<wid>_frictionMu`）、`maxFrictionUtil`(默认 0.90)、`kpVel`(默认 250.0)、`kvSpin`(默认 15.0)、`minAirborneTorque`(默认 0.5)、`fnRef`(默认 50.0)、`smoothWidth`(默认 1.0)
   - 必填输入：`vTarget`(m/s)、`vActual`(m/s，须接入平动速度 `vx` / `chassis.vx` 或 `<wid>_vx` / `<wid>.vx`)、`omegaCW`(rad/s，接 `<wid>.omegaCW`)、`fn`(N，须接经一阶低通滤波后的状态变量)
   - 输出：`torque`(N·m，可直接赋给 `<wid>_cmdTorque`)、`torqueEnvelope`(N·m)、`slipSpeed`(m/s)
   - **重要防抖振与接口警示**：
     1. **`fn` 端口严禁直接（或经纯代数中间变量）接入原始 `<wheel>.contactNormal` 或 `<wheel>.contactUp`**（`V13Planar.contactObservation` 在多接触片切换时函数内不连续跳变，直连代数驱动会引发 DASSL 隐藏抖振与 900s 超时）；必须经一阶低通状态变量滤波后再接入，标准模板：
        在 `control_vars` 声明 `Real rearFnFilt(start=0.0, fixed=true);`，在 `control_equations` 写 `der(rearFnFilt) = (rearMain.contactNormal - rearFnFilt) / 0.05;` 与 `drvRear.fn = rearFnFilt;`（时间常数建议 `0.03~0.08 s`）；
     2. **`vActual` 端口须接入平动速度（`vx` / `chassis.vx` 或 `<wheel>_vx` / `<wheel>.vx`）**，切勿接入 `<wheel>.omegaCW * <wheel>_radius`（内部已通过 `omegaCW` 与 `vActual` 计算滑移速度，接入轮速会导致速度与滑移闭环失效）；
     3. **防极限环选参护栏**：卡阶增驱切勿单靠将 `kpVel` 拉到极端高值（如 `>= 600~1000`）同时压低 `kvSpin`——在 `vActual = chassis.vx ≈ 0` 且 `fn` 经低通滞后时极易诱发失载飞车–砸地高频弹跳极限环（致求解耗时暴涨数十倍）；建议保持 `kvSpin >= 25~50`、适度 `kpVel`（`200~500`）配合合理速度目标或轮缘线速度反馈（注：`TractionWheelDrive` 内部已由 `omegaCW` 提供滑移阻尼，其 `vActual` 仍须接平动速度）；
     4. **多接触片 `contactNormal` 观测口径提示**：单观测信号 `<wheel>.contactNormal` 在多接触片同时受力（如踏面+棱角）时仅报告最强单片法向力，据此自写保守摩擦包络（如直接乘 `0.95*mu*contactNormal`）可能低估真实多接触总附着力。
3. `V13ControlPrimitives.RateLimitedRamp`（C∞ 平滑限速限幅参考生成器，适合摆臂/伸缩平滑过渡）：
   - 参数：`yInit`(默认 0.0)、`maxRate`(默认 0.5)、`yMin`(默认 -1e9)、`yMax`(默认 1e9)、`smoothCorner`(默认 0.01)
   - 必填输入：`u`
   - 输出：`y`、`dydt`
   - 刚性建议：`smoothCorner` 避免过小导致高频刚性（如角度斜坡建议 `>= 0.5 deg`，位移斜坡建议 `>= 0.005 m`）；修改 `yMin` / `yMax` 时请确保 `yMin <= yInit <= yMax`（默认 `yInit=0.0`）。
4. `V13ControlPrimitives.SequentialStageLatch`（通用 N 阶段单调防回退锁存器）：
   - 参数：`nStages`(整数字面量 `>= 2`，默认 4)、`initStage`(默认 1)、`minDwell`(默认 0.05 s)、`allowReset`（**显式禁止 `allowReset=true`**，仅允许省略或 `allowReset=false`）
   - 必填输入：`advance`（长度 `nStages - 1` 的 Boolean 数组；允许逐元素 `<inst>.advance[1] = ...; ... <inst>.advance[nStages-1] = ...;` 或整体字面量 `<inst>.advance = {e1, ..., e_{nStages-1}};`，二者不可混用；**显式禁止使用 `.reset` 端口**，因 Modelica §4.4.5 条件连接器不可在普通方程区赋值）
   - 输出：`stage`(Integer, `1..nStages`)、`isStage`(Boolean 数组 `isStage[1..nStages]`)、`dwellTime`(Real, s)
5. `V13ControlPrimitives.PitchGuard`（非对称预测平滑俯仰保护与降速）：
   - 参数：`pitchSoftPos`(rad，默认 0.35 ≈ 20°)、`pitchHardPos`(rad，默认 0.55 ≈ 31.5°)、`pitchSoftNeg`(rad，默认 0.35)、`pitchHardNeg`(rad，默认 0.55)、`minSpeedScale`(默认 0.15)、`kpGuard`(默认 1.0)、`kdGuard`(默认 0.25)、`maxGuardBias`(默认 1.0)、`pitchRateWeight`(默认 0.20)
   - 必填输入：`pitch`(rad，接 `chassis.pitch`)、`pitchRate`(rad/s，接 `chassis.pitchRate`)
   - 输出：`speedScale`(`∈ [minSpeedScale, 1]`)、`guardBias`、`severity`(`∈ [0, 1]`)、`active`(Boolean)
   - **参数符号警示：`pitchSoftPos`、`pitchHardPos`、`pitchSoftNeg`、`pitchHardNeg` 四项均为非负弧度幅值（`>= 0` 且 `pitchSoftPos < pitchHardPos`、`pitchSoftNeg < pitchHardNeg`），切勿给 `*Neg` 填负数！**
   - **重要几何警示：`PitchGuard` 的 `pitchSoftPos` / `pitchHardPos` 必须高于楼梯几何仰角（车辆跨阶行驶时由楼梯坡度决定的必然最小仰角 + 安全余量），切勿在陡阶盲用 20°（0.35 rad）/ 31.5°（0.55 rad）默认值，否则正常爬阶即会误触发严重降速！**""" + CONTROL_GATE_V1_PROMPT_NOTE


def multibody_system_prompt(
    base_prompt: str,
    *,
    include_primitives: bool = False,
    gate_version: str | None = None,
) -> str:
    """按 2/3 库与门禁版本组装多体系统提示词（保留原始基础提示词所有既有约束）。"""
    if include_primitives:
        return base_prompt + "\n" + CONTROL_PRIMITIVES_PROMPT_CARD
    if gate_version is not None:
        return base_prompt + "\n" + CONTROL_GATE_V1_PROMPT_NOTE
    return base_prompt


def digest(raw: bytes) -> str:
    return sha256(raw).hexdigest()


def _norm_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _fmt_real(value: float | int) -> str:
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"非有限浮点字面量：{value!r}")
    if num == 0.0:
        num = 0.0
    return repr(num)


def _nested_max(exprs: list[str]) -> str:
    if not exprs:
        return "0.0"
    acc = exprs[0]
    for item in exprs[1:]:
        acc = f"max({acc}, {item})"
    return acc


def _fmt_iface_num(value: float) -> str:
    val = float(value)
    if val == 0.0:
        val = 0.0
    if abs(val - round(val)) < 1e-9:
        return str(int(round(val)))
    if abs(val) >= 100.0:
        return f"{val:.1f}".rstrip("0").rstrip(".")
    return f"{val:.4g}"


def _fmt_bound_num(value: float) -> str:
    val = float(value)
    if val == 0.0:
        return "0.0"
    if abs(val) >= 0.1:
        return f"{val:.1f}"
    return f"{val:.4g}"


def _actuator_param(params: dict[str, Any], mech: dict[str, Any], mid: str, key: str) -> float | None:
    raw = params.get(f"{mid}_{key}")
    if raw is None:
        raw = mech.get(key)
    return float(raw) if finite(raw) else None


def control_interface_summary(requirements: dict) -> dict[str, Any]:
    """生成给 AI 提示与静态核查共享的授权控制接口清单。"""
    spec = requirements.get("multibody_spec")
    if not isinstance(spec, dict):
        raise ValueError("requirements 缺少 multibody_spec。")
    params = requirements.get("parameters")
    if not isinstance(params, dict):
        params = {}
    wheels = spec.get("wheels", [])
    mechs = spec.get("mechanisms", [])
    driven_wheels = []
    passive_wheels = []
    for w in wheels:
        wid = w["id"]
        if w.get("driven", True):
            driven_wheels.append({
                "id": wid,
                "name": w.get("name", wid),
                "cmd_var": f"{wid}_cmdTorque",
                "unit": "N·m",
                "torque_limit_param": w.get("torque_limit_param"),
                "radius_param": f"{wid}_radius",
                "rel_omega_signal": f"{wid}.relOmega",
                "abs_omega_signal": f"{wid}.omegaCW",
            })
        else:
            passive_wheels.append({"id": wid, "name": w.get("name", wid), "note": "从动轮，锁定区已硬连 driveTorque = 0.0"})

    actuators = []
    for m in mechs:
        mid = m["id"]
        m_type = m["type"]
        use_direct = bool(m.get("use_direct", m.get("control_mode") == "直驱"))
        if m_type == "直线伸缩":
            cmd_var = f"{mid}_cmdForce" if use_direct else f"{mid}_cmdS"
            unit = "N" if use_direct else "m"
            limits = {"sMin": f"{mid}_sMin", "sMax": f"{mid}_sMax", "maxForce": f"{mid}_maxForce", "maxSpeed": f"{mid}_maxSpeed"}
            state_signals = [f"{mid}.s", f"{mid}.v"]
            axis_x = _actuator_param(params, m, mid, "axisX")
            axis_z = _actuator_param(params, m, mid, "axisZ")
            max_force = _actuator_param(params, m, mid, "maxForce")
            max_speed = _actuator_param(params, m, mid, "maxSpeed")
            kv_val = _actuator_param(params, m, mid, "kv")
            axis_suffix = (
                f"（当前 (axisX, axisZ)=({_fmt_iface_num(axis_x)}, {_fmt_iface_num(axis_z)})）"
                if (axis_x is not None and axis_z is not None)
                else ""
            )
            if use_direct:
                sign_convention = f"正负约定: +cmdForce（与 +s 同向）沿 (axisX, axisZ) 方向伸长{axis_suffix}"
                if max_force is not None:
                    static_effort_bound = (
                        f"直驱模式静态推力上界 = maxForce = {_fmt_bound_num(max_force)} N"
                        "（直接推力限幅，不受位置伺服 kv*maxSpeed 内环约束）"
                    )
                else:
                    static_effort_bound = "直驱模式静态推力上界 = maxForce（直接推力限幅，不受位置伺服 kv*maxSpeed 内环约束）"
            else:
                sign_convention = f"正负约定: +cmdS 沿 (axisX, axisZ) 方向伸长{axis_suffix}"
                if max_force is not None and kv_val is not None and max_speed is not None:
                    bound_f = min(max_force, kv_val * max_speed)
                    static_effort_bound = (
                        f"位置伺服静态推力上界 = min(maxForce, kv*maxSpeed) = "
                        f"min({_fmt_iface_num(max_force)}, {_fmt_iface_num(kv_val)}*{_fmt_iface_num(max_speed)})"
                        f"={_fmt_bound_num(bound_f)} N"
                    )
                else:
                    static_effort_bound = "位置伺服静态推力上界 = min(maxForce, kv*maxSpeed)"
        else:
            cmd_var = f"{mid}_cmdTorque" if use_direct else f"{mid}_cmdDeg"
            unit = "N·m" if use_direct else "deg"
            limits = {
                "phiMinDeg": f"{mid}_phiMinDeg",
                "phiMaxDeg": f"{mid}_phiMaxDeg",
                "maxTorque": f"{mid}_maxTorque",
                "maxOmega": f"{mid}_maxOmega",
            }
            state_signals = [f"{mid}.phiDeg", f"{mid}.w"]
            max_torque = _actuator_param(params, m, mid, "maxTorque")
            max_omega = _actuator_param(params, m, mid, "maxOmega")
            kw_val = _actuator_param(params, m, mid, "kw")
            if use_direct:
                sign_convention = (
                    "正负约定: +cmdTorque（与 +phiDeg 同向）与 +chassis.pitch 同向（相对车架向上抬），"
                    "负值向下压；世界角 = chassis.pitch*180/pi + phiDeg"
                )
                if max_torque is not None:
                    static_effort_bound = (
                        f"直驱模式静态力矩上界 = maxTorque = {_fmt_bound_num(max_torque)} N·m"
                        "（直接力矩限幅，不受位置伺服 kw*maxOmega 内环约束）"
                    )
                else:
                    static_effort_bound = "直驱模式静态力矩上界 = maxTorque（直接力矩限幅，不受位置伺服 kw*maxOmega 内环约束）"
            else:
                sign_convention = (
                    "正负约定: +cmdDeg 与 +chassis.pitch 同向（相对车架向上抬），"
                    "负值向下压；世界角 = chassis.pitch*180/pi + phiDeg"
                )
                if max_torque is not None and kw_val is not None and max_omega is not None:
                    bound_t = min(max_torque, kw_val * max_omega)
                    static_effort_bound = (
                        f"位置伺服静态力矩上界 = min(maxTorque, kw*maxOmega) = "
                        f"min({_fmt_iface_num(max_torque)}, {_fmt_iface_num(kw_val)}*{_fmt_iface_num(max_omega)})"
                        f"={_fmt_bound_num(bound_t)} N·m"
                    )
                else:
                    static_effort_bound = "位置伺服静态力矩上界 = min(maxTorque, kw*maxOmega)"
        actuators.append({
            "id": mid,
            "name": m.get("name", mid),
            "type": m_type,
            "control_mode": m.get("control_mode", "位置伺服"),
            "cmd_var": cmd_var,
            "unit": unit,
            "limits": limits,
            "state_signals": state_signals,
            "sign_convention": sign_convention,
            "static_effort_bound": static_effort_bound,
            "strategy": m.get("strategy", ""),
        })

    return {
        "driven_wheels": driven_wheels,
        "passive_wheels": passive_wheels,
        "actuators": actuators,
        "required_cmd_vars": [item["cmd_var"] for item in driven_wheels] + [item["cmd_var"] for item in actuators],
        "driven_cmd_vars": [item["cmd_var"] for item in driven_wheels],
    }


def build_multibody_skeleton(requirements: dict, model_name: str = MULTIBODY_MODEL_NAME) -> str:
    """根据 confirmed_multibody_v1 映射要求确定性生成 V13MultiBody 物理骨架（物理骨架.mo）。"""
    if (
        not isinstance(model_name, str)
        or not IDENTIFIER.fullmatch(model_name)
        or model_name in RESERVED_IDS
        or model_name in _EXTRA_RESERVED_NAMES
    ):
        raise ValueError(f"无效的 Modelica 模型名：{model_name!r}")
    if not isinstance(requirements, dict) or requirements.get("mapping_schema") != MULTIBODY_SCHEMA:
        raise ValueError("requirements 缺少 confirmed_multibody_v1 模式标识。")

    parameters = requirements.get("parameters")
    terrain_arrays = requirements.get("terrain_arrays")
    audit_totals = requirements.get("audit_totals")
    spec = requirements.get("multibody_spec")
    if not all(isinstance(x, dict) for x in (parameters, terrain_arrays, audit_totals, spec)):
        raise ValueError("requirements 缺少 parameters / terrain_arrays / audit_totals / multibody_spec。")

    verify_audit_totals(audit_totals, parameters)

    n_faces = int(terrain_arrays["nFaces"])
    faces = [float(x) for x in terrain_arrays["faces"]]
    levels = [float(z) for z in terrain_arrays["levels"]]
    if len(faces) != n_faces or len(levels) != n_faces + 1:
        raise ValueError("terrain_arrays 的 nFaces / faces / levels 维度不一致。")
    if parameters.get("nFaces") != n_faces:
        raise ValueError(f"parameters.nFaces（{parameters.get('nFaces')}）与 terrain_arrays.nFaces（{n_faces}）不一致。")

    chassis = spec["chassis"]
    wheels = list(spec.get("wheels", ()))
    mechs = list(spec.get("mechanisms", ()))
    if not wheels:
        raise ValueError("multibody_spec.wheels 不能为空。")

    stop_time_s = float(requirements["stop_time_s"])
    output_interval_s = float(requirements["output_interval_s"])
    tolerance = float(requirements["tolerance"])

    lines: list[str] = [
        "within;",
        f"model {model_name}",
        '  "Deterministically assembled V13MultiBody vehicle model"',
        "  import MB = Modelica.Mechanics.MultiBody;",
        "",
        f"  {FENCE_LOCKED_PARAMS_BEGIN}",
    ]

    # 1. 全部顶层映射标量参数（Integer 与 Real 精确区分）
    for pname, pval in parameters.items():
        if not IDENTIFIER.fullmatch(pname):
            raise ValueError(f"非法参数标识符：{pname!r}")
        if type(pval) is int:
            lines.append(f"  parameter Integer {pname} = {pval};")
        else:
            lines.append(f"  parameter Real {pname} = {_fmt_real(pval)};")

    lines.append(f"  final parameter Real totalVehicleMass = {_fmt_real(audit_totals['bodyMass'])};")
    # OMC 1.25.7 铁律：faces 与 levels 必须绑定为字面量数组以确保 model_init.xml 保留全部 start 值
    if n_faces == 0:
        lines.append("  parameter Real faces[0] = fill(0.0, 0);")
        lines.append(f"  parameter Real levels[1] = {{{_fmt_real(levels[0])}}};")
    else:
        faces_lit = ", ".join(_fmt_real(x) for x in faces)
        levels_lit = ", ".join(_fmt_real(z) for z in levels)
        lines.append(f"  parameter Real faces[nFaces] = {{{faces_lit}}};")
        lines.append(f"  parameter Real levels[nFaces + 1] = {{{levels_lit}}};")
    lines.append(f"  {FENCE_LOCKED_PARAMS_END}")
    lines.append("")

    # 2. 锁定物理组件、命令桥接器、台账与标准顶层观测输出
    lines.append(f"  {FENCE_LOCKED_COMPONENTS_BEGIN}")
    gravity_expr = "gravity" if chassis.get("gravity_param") and "gravity" in parameters else _fmt_real(chassis.get("gravity", 9.81))
    lines.append(f"  inner MB.World world(n={{0.0, 0.0, -1.0}}, g={gravity_expr}, enableAnimation=false);")
    lines.append("  V13MultiBody.Chassis2D chassis(")
    lines.append("    mass=chassisMass,")
    lines.append("    pitchInertia=chassisPitchInertia,")
    lines.append("    cmX=chassisCmX,")
    lines.append("    cmZ=chassisCmZ,")
    lines.append("    bodyDamping=chassisBodyDamping,")
    lines.append("    pitchDamping=chassisPitchDamping,")
    lines.append("    initialX=initialBodyX,")
    lines.append("    initialZ=initialBodyZ,")
    lines.append("    initialPitch=initialPitch,")
    lines.append("    initialVx=initialVx,")
    lines.append("    initialVz=initialVz,")
    lines.append("    initialPitchRate=initialPitchRate);")

    for m in mechs:
        mid = m["id"]
        m_type = m["type"]
        use_direct = bool(m.get("use_direct", m.get("control_mode") == "直驱"))
        lines.append(f"  V13MultiBody.Mount2D mount_{mid}(dx={mid}_dx, dz={mid}_dz);")
        if m_type == "直线伸缩":
            cmd_var = f"{mid}_cmdForce" if use_direct else f"{mid}_cmdS"
            lines.append(f"  Real {cmd_var};")
            lines.append(f"  Modelica.Blocks.Sources.RealExpression {mid}_cmdExpr(y={cmd_var});")
            lines.append(f"  V13MultiBody.PrismaticActuator {mid}(")
            lines.append(f"    useDirectForce={'true' if use_direct else 'false'},")
            lines.append(f"    axisX={mid}_axisX,")
            lines.append(f"    axisZ={mid}_axisZ,")
            lines.append(f"    sMin={mid}_sMin,")
            lines.append(f"    sMax={mid}_sMax,")
            lines.append(f"    sInit={mid}_sInit,")
            lines.append(f"    vInit={mid}_vInit,")
            lines.append(f"    sliderMass={mid}_sliderMass,")
            lines.append(f"    sliderInertia={mid}_sliderInertia,")
            lines.append(f"    sliderCmX={mid}_sliderCmX,")
            lines.append(f"    sliderCmZ={mid}_sliderCmZ,")
            lines.append(f"    maxForce={mid}_maxForce,")
            lines.append(f"    maxSpeed={mid}_maxSpeed,")
            lines.append(f"    kp={mid}_kp,")
            lines.append(f"    kv={mid}_kv,")
            lines.append(f"    jointDamping={mid}_jointDamping,")
            lines.append(f"    stopStiffness={mid}_stopStiffness,")
            lines.append(f"    stopDamping={mid}_stopDamping);")
        else:
            cmd_var = f"{mid}_cmdTorque" if use_direct else f"{mid}_cmdDeg"
            expr_y = cmd_var if use_direct else f"{cmd_var} * Modelica.Constants.pi / 180.0"
            lines.append(f"  Real {cmd_var};")
            lines.append(f"  Modelica.Blocks.Sources.RealExpression {mid}_cmdExpr(y={expr_y});")
            lines.append(f"  V13MultiBody.RevoluteActuator {mid}(")
            lines.append(f"    useDirectTorque={'true' if use_direct else 'false'},")
            lines.append(f"    armDx={mid}_armDx,")
            lines.append(f"    armDz={mid}_armDz,")
            lines.append(f"    armMass={mid}_armMass,")
            lines.append(f"    armCmDx={mid}_armCmDx,")
            lines.append(f"    armCmDz={mid}_armCmDz,")
            lines.append(f"    armInertia={mid}_armInertia,")
            lines.append(f"    phiMin={mid}_phiMinDeg * Modelica.Constants.pi / 180.0,")
            lines.append(f"    phiMax={mid}_phiMaxDeg * Modelica.Constants.pi / 180.0,")
            lines.append(f"    phiInit={mid}_phiInitDeg * Modelica.Constants.pi / 180.0,")
            lines.append(f"    wInit={mid}_wInit,")
            lines.append(f"    maxTorque={mid}_maxTorque,")
            lines.append(f"    maxOmega={mid}_maxOmega,")
            lines.append(f"    kp={mid}_kp,")
            lines.append(f"    kw={mid}_kw,")
            lines.append(f"    jointDamping={mid}_jointDamping,")
            lines.append(f"    stopStiffness={mid}_stopStiffness,")
            lines.append(f"    stopDamping={mid}_stopDamping);")

    for w in wheels:
        wid = w["id"]
        lines.append(f"  V13MultiBody.Mount2D mount_{wid}(dx={wid}_dx, dz={wid}_dz);")
        if w.get("driven", True):
            lines.append(f"  Real {wid}_cmdTorque;")
        lines.append(f"  V13MultiBody.WheelContactUnit {wid}(")
        lines.append("    nFaces=nFaces,")
        lines.append("    faces=faces,")
        lines.append("    levels=levels,")
        lines.append(f"    radius={wid}_radius,")
        lines.append(f"    wheelMass={wid}_wheelMass,")
        lines.append(f"    wheelInertia={wid}_wheelInertia,")
        lines.append(f"    contactK={wid}_contactK,")
        lines.append(f"    contactC={wid}_contactC,")
        lines.append(f"    frictionMu={wid}_frictionMu,")
        lines.append(f"    slipScale={wid}_slipScale,")
        lines.append(f"    bearingDamping={wid}_bearingDamping,")
        lines.append(f"    initialRelOmega={wid}_initialRelOmega);")

    lines.append("  V13MultiBody.EnergyLedger ledger;")

    # 顶层白名单标量输出声明
    for out_name in (
        "xBody", "zBody", "pitch", "vx", "vz", "pitchRate",
        "mechanicalEnergy", "driveWork", "dissipatedEnergy", "energyResidual", "energyResidualRatio",
        "maxCenterIntrusion", "maxCompressionRatio", "maxStopPenetration",
    ):
        lines.append(f"  output Real {out_name};")
    for w in wheels:
        wid = w["id"]
        lines.append(f"  output Real {wid}_x;")
        lines.append(f"  output Real {wid}_z;")
        lines.append(f"  output Real {wid}_vx;")
        lines.append(f"  output Real {wid}_omegaCW;")
        lines.append(f"  output Real {wid}_relOmega;")
        lines.append(f"  output Integer {wid}_supportStep;")
        lines.append(f"  output Real {wid}_topSupport;")
        lines.append(f"  output Real {wid}_contactX;")
        lines.append(f"  output Real {wid}_contactZ;")
        lines.append(f"  output Real {wid}_contactUp;")
        lines.append(f"  output Real {wid}_contactNormal;")
        lines.append(f"  output Real {wid}_compression;")
        lines.append(f"  output Real {wid}_compressionRatio;")
        lines.append(f"  output Real {wid}_centerIntrusion;")
        lines.append(f"  output Real {wid}_driveTorque;")
    for m in mechs:
        mid = m["id"]
        if m["type"] == "直线伸缩":
            lines.append(f"  output Real {mid}_s;")
            lines.append(f"  output Real {mid}_v;")
            lines.append(f"  output Real {mid}_fDrive;")
            lines.append(f"  output Real {mid}_stopPenetration;")
        else:
            lines.append(f"  output Real {mid}_phiDeg;")
            lines.append(f"  output Real {mid}_w;")
            lines.append(f"  output Real {mid}_tauDrive;")
            lines.append(f"  output Real {mid}_stopTipPenetration;")
    lines.append(f"  {FENCE_LOCKED_COMPONENTS_END}")
    lines.append("")

    # 3. AI 控制辅助变量槽位
    lines.append(f"  {FENCE_AI_CONTROL_VARS_BEGIN}")
    lines.append(f"  {FENCE_AI_CONTROL_VARS_END}")
    lines.append("")

    # 4. 锁定拓扑连接、从动轮硬连、全车能量台账与标准观测绑定
    lines.append("equation")
    lines.append(f"  {FENCE_LOCKED_TOPOLOGY_BEGIN}")
    lines.append("  connect(world.frame_b, chassis.frame_world);")

    for m in mechs:
        mid = m["id"]
        parent = "chassis.frame_b" if m["mount"] == "chassis" else f"{m['mount']}.frame_b"
        use_direct = bool(m.get("use_direct", m.get("control_mode") == "直驱"))
        if m["type"] == "直线伸缩":
            cmd_port = "fCmd" if use_direct else "sTarget"
        else:
            cmd_port = "tauCmd" if use_direct else "phiTarget"
        lines.append(f"  connect({parent}, mount_{mid}.frame_a);")
        lines.append(f"  connect(mount_{mid}.frame_b, {mid}.frame_a);")
        lines.append(f"  connect({mid}_cmdExpr.y, {mid}.{cmd_port});")

    for w in wheels:
        wid = w["id"]
        parent = "chassis.frame_b" if w["mount"] == "chassis" else f"{w['mount']}.frame_b"
        lines.append(f"  connect({parent}, mount_{wid}.frame_a);")
        lines.append(f"  connect(mount_{wid}.frame_b, {wid}.frame_a);")
        if w.get("driven", True):
            lines.append(f"  {wid}.driveTorque = {wid}_cmdTorque;")
        else:
            lines.append(f"  {wid}.driveTorque = 0.0;")

    # EnergyLedger 全车汇总（Chassis2D 无 drivePower）
    mech_e_terms = ["chassis.mechanicalEnergy"] + [f"{m['id']}.mechanicalEnergy" for m in mechs] + [f"{w['id']}.mechanicalEnergy" for w in wheels]
    drive_p_terms = [f"{m['id']}.drivePower" for m in mechs] + [f"{w['id']}.drivePower" for w in wheels]
    diss_p_terms = ["chassis.dissipatedPower"] + [f"{m['id']}.dissipatedPower" for m in mechs] + [f"{w['id']}.dissipatedPower" for w in wheels]
    lines.append(f"  ledger.mechanicalEnergy = {' + '.join(mech_e_terms)};")
    lines.append(f"  ledger.drivePower = {' + '.join(drive_p_terms)};")
    lines.append(f"  ledger.dissipatedPower = {' + '.join(diss_p_terms)};")

    # 车体与能量观测
    lines.append("  xBody = chassis.x;")
    lines.append("  zBody = chassis.z;")
    lines.append("  pitch = chassis.pitch;")
    lines.append("  vx = chassis.vx;")
    lines.append("  vz = chassis.vz;")
    lines.append("  pitchRate = chassis.pitchRate;")
    lines.append("  mechanicalEnergy = ledger.mechanicalEnergy;")
    lines.append("  driveWork = ledger.driveWork;")
    lines.append("  dissipatedEnergy = ledger.dissipatedEnergy;")
    lines.append("  energyResidual = ledger.energyResidual;")
    lines.append("  energyResidualRatio = ledger.energyResidualRatio;")

    # 整车红线汇总（嵌套 max 标量方程，无机构时 maxStopPenetration = 0.0）
    intrusion_exprs = [f"{w['id']}.centerIntrusion" for w in wheels]
    compression_exprs = [f"{w['id']}.compressionRatio" for w in wheels]
    lines.append(f"  maxCenterIntrusion = {_nested_max(intrusion_exprs)};")
    lines.append(f"  maxCompressionRatio = {_nested_max(compression_exprs)};")
    stop_exprs = [
        f"{m['id']}.stopPenetration" if m["type"] == "直线伸缩" else f"{m['id']}.stopTipPenetration"
        for m in mechs
    ]
    lines.append(f"  maxStopPenetration = {_nested_max(stop_exprs)};")

    # 每组车轮观测（注意 V13MultiBody.WheelContactUnit.topSupport 已为 Real(unit="N")）
    for w in wheels:
        wid = w["id"]
        lines.append(f"  {wid}_x = {wid}.x;")
        lines.append(f"  {wid}_z = {wid}.z;")
        lines.append(f"  {wid}_vx = {wid}.vx;")
        lines.append(f"  {wid}_omegaCW = {wid}.omegaCW;")
        lines.append(f"  {wid}_relOmega = {wid}.relOmega;")
        lines.append(f"  {wid}_supportStep = {wid}.supportStep;")
        lines.append(f"  {wid}_topSupport = {wid}.topSupport;")
        lines.append(f"  {wid}_contactX = {wid}.contactX;")
        lines.append(f"  {wid}_contactZ = {wid}.contactZ;")
        lines.append(f"  {wid}_contactUp = {wid}.contactUp;")
        lines.append(f"  {wid}_contactNormal = {wid}.contactNormal;")
        lines.append(f"  {wid}_compression = {wid}.compression;")
        lines.append(f"  {wid}_compressionRatio = {wid}.compressionRatio;")
        lines.append(f"  {wid}_centerIntrusion = {wid}.centerIntrusion;")
        lines.append(f"  {wid}_driveTorque = {wid}.driveTorque;")

    # 每个活动机构观测
    for m in mechs:
        mid = m["id"]
        if m["type"] == "直线伸缩":
            lines.append(f"  {mid}_s = {mid}.s;")
            lines.append(f"  {mid}_v = {mid}.v;")
            lines.append(f"  {mid}_fDrive = {mid}.fDrive;")
            lines.append(f"  {mid}_stopPenetration = {mid}.stopPenetration;")
        else:
            lines.append(f"  {mid}_phiDeg = {mid}.phiDeg;")
            lines.append(f"  {mid}_w = {mid}.w;")
            lines.append(f"  {mid}_tauDrive = {mid}.tauDrive;")
            lines.append(f"  {mid}_stopTipPenetration = {mid}.stopTipPenetration;")

    lines.append(f"  {FENCE_LOCKED_TOPOLOGY_END}")
    lines.append("")

    # 5. AI 控制方程槽位
    lines.append(f"  {FENCE_AI_CONTROL_EQUATIONS_BEGIN}")
    lines.append(f"  {FENCE_AI_CONTROL_EQUATIONS_END}")
    lines.append("")

    # 6. 锁定尾部 experiment annotation 与模型结束语句
    lines.append(f"  {FENCE_LOCKED_FOOTER_BEGIN}")
    lines.append(
        f"  annotation(experiment(StartTime=0.0, StopTime={_fmt_real(stop_time_s)}, "
        f"Interval={_fmt_real(output_interval_s)}, Tolerance={_fmt_real(tolerance)}));"
    )
    lines.append(f"  {FENCE_LOCKED_FOOTER_END}")
    lines.append(f"end {model_name};")
    return "\n".join(lines) + "\n"


def _split_skeleton_slots(source_text: str) -> tuple[str, str, str, str, str]:
    """核验全部 6 对围栏唯一且有序，按两个 AI 控制槽位切分为 (part0, vars_body, part1, eqs_body, part2)。"""
    text = _norm_newlines(source_text)
    positions: list[int] = []
    for fence in _ALL_FENCES:
        line_token = f"  {fence}\n"
        count = text.count(line_token)
        if count != 1:
            raise ValueError(f"物理骨架围栏缺失或重复：{fence}（出现 {count} 次）。")
        positions.append(text.index(line_token))
    if positions != sorted(positions):
        raise ValueError("物理骨架围栏顺序被破坏。")

    vb_tok = f"  {FENCE_AI_CONTROL_VARS_BEGIN}\n"
    ve_tok = f"  {FENCE_AI_CONTROL_VARS_END}\n"
    eb_tok = f"  {FENCE_AI_CONTROL_EQUATIONS_BEGIN}\n"
    ee_tok = f"  {FENCE_AI_CONTROL_EQUATIONS_END}\n"

    vb_idx = text.index(vb_tok)
    ve_idx = text.index(ve_tok)
    eb_idx = text.index(eb_tok)
    ee_idx = text.index(ee_tok)

    part0 = text[: vb_idx + len(vb_tok)]
    vars_body = text[vb_idx + len(vb_tok) : ve_idx]
    part1 = text[ve_idx : eb_idx + len(eb_tok)]
    eqs_body = text[eb_idx + len(eb_tok) : ee_idx]
    part2 = text[ee_idx:]
    return part0, vars_body, part1, eqs_body, part2


def _format_slot_body(body: str) -> str:
    cleaned = _norm_newlines(body).strip("\n")
    if not cleaned.strip():
        return ""
    if _FENCE_SMUGGLE_RE.search(cleaned):
        raise ValueError("控制区段内容禁止包含 V13_LOCKED_ 或 V13_AI_CONTROL_ 围栏标记。")
    return cleaned + "\n"


def splice_control_sections(skeleton_text: str, control_vars: str, control_equations: str) -> str:
    """将控制变量与控制方程确定性拼入锁定物理骨架。"""
    if not isinstance(control_vars, str) or not isinstance(control_equations, str):
        raise ValueError("control_vars 与 control_equations 须为字符串。")
    part0, _, part1, _, part2 = _split_skeleton_slots(skeleton_text)
    vars_block = _format_slot_body(control_vars)
    eqs_block = _format_slot_body(control_equations)
    return part0 + vars_block + part1 + eqs_block + part2


def extract_control_sections(modelica_source: str) -> tuple[str, str]:
    """从完整多体 Modelica 源码提取 (control_vars, control_equations) 控制区段。"""
    _, vars_body, _, eqs_body, _ = _split_skeleton_slots(modelica_source)
    return vars_body.strip("\n"), eqs_body.strip("\n")


def _check_balanced_delimiters(code: str, label: str, issues: list[str]) -> bool:
    pairs = {"(": ")", "[": "]", "{": "}"}
    stack: list[str] = []
    for ch in code:
        if ch in pairs:
            stack.append(pairs[ch])
        elif ch in (")", "]", "}"):
            if not stack or stack[-1] != ch:
                issues.append(f"{label}存在未配对的括号或花括号：{ch}")
                return False
            stack.pop()
    if stack:
        issues.append(f"{label}存在未闭合的括号或花括号（缺少 {''.join(reversed(stack))}）。")
        return False
    return True


def _check_forbidden_tokens(masked_code: str, raw_text: str, label: str, issues: list[str]) -> None:
    if _PLACEHOLDER_RE.search(raw_text):
        issues.append(f"{label}包含占位符、省略标记或 Markdown 代码围栏。")
    if "/*" in masked_code or "*/" in masked_code or '"' in masked_code:
        issues.append(f"{label}存在未闭合的块注释（/* ... */）或字符串引号（\"），禁止跨围栏影响锁定物理骨架。")
    for pattern, desc in _FORBIDDEN_CONTROL_PATTERNS:
        if pattern.search(masked_code):
            issues.append(f"{label}包含禁止结构：{desc}")


def _locked_symbol_set(requirements: dict) -> set[str]:
    spec = requirements["multibody_spec"]
    locked: set[str] = set(RESERVED_IDS) | {"quantity", "faces", "levels", "totalVehicleMass"} | set(_EXTRA_RESERVED_NAMES)
    locked.update(requirements["parameters"].keys())
    locked.update(requirements["outputs"])
    for w in spec.get("wheels", ()):
        wid = w["id"]
        locked.add(wid)
        locked.add(f"mount_{wid}")
        if w.get("driven", True):
            locked.add(f"{wid}_cmdTorque")
    for m in spec.get("mechanisms", ()):
        mid = m["id"]
        locked.add(mid)
        locked.add(f"mount_{mid}")
        locked.add(f"{mid}_cmdExpr")
        if m.get("cmd_var"):
            locked.add(m["cmd_var"])
    return locked


def _parse_control_vars(
    control_vars: str,
    locked_symbols: set[str],
    issues: list[str],
    *,
    allow_primitives: bool = False,
) -> tuple[set[str], set[str], dict[str, list[str]], dict[str, dict[str, Any]]]:
    """解析 V13_AI_CONTROL_VARS 局部辅助变量与白名单控制原语声明。

    返回 (ai_vars, inline_assigned, ai_rhs, primitive_instances)。
    原语实例单独存入 primitive_instances，绝不入 ai_vars。
    """
    ai_vars: set[str] = set()
    inline_assigned: set[str] = set()
    ai_rhs: dict[str, list[str]] = {}
    primitive_instances: dict[str, dict[str, Any]] = {}
    if not control_vars.strip():
        return ai_vars, inline_assigned, ai_rhs, primitive_instances

    code = _mask(control_vars)
    _check_forbidden_tokens(code, control_vars, "控制变量区（V13_AI_CONTROL_VARS）", issues)
    if not _check_balanced_delimiters(code, "控制变量区（V13_AI_CONTROL_VARS）", issues):
        return ai_vars, inline_assigned, ai_rhs, primitive_instances

    pos = 0
    length = len(code)
    while pos < length:
        pos = _skip_ws(code, pos)
        if pos >= length:
            break
        semi = _scan_to_semicolon(code, pos)
        if semi is None:
            issues.append(f"控制变量区语句缺少结束分号：{code[pos:pos + 80].strip()}")
            break
        stmt = code[pos:semi].strip()
        pos = semi + 1
        if not stmt:
            continue

        if re.search(r"\bV13ControlPrimitives\b", stmt):
            if not allow_primitives:
                issues.append(
                    "控制变量区禁止使用 V13ControlPrimitives（当前未启用 3 库控制原语模式）。"
                )
                continue
            prim_m = _PRIM_DECL_RE.match(stmt)
            if not prim_m:
                issues.append(
                    f"控制变量区仅允许顶层声明 V13ControlPrimitives.<原语名> <实例名>(...)，收到：{stmt[:100]}"
                )
                continue
            block_name = prim_m.group(1)
            spec = _PRIMITIVE_SPECS.get(block_name)
            if spec is None:
                issues.append(
                    f"控制变量区使用了未在白名单内的控制原语：V13ControlPrimitives.{block_name}"
                    f"（仅允许：{', '.join(_PRIMITIVE_SPECS.keys())}）。"
                )
                continue
            rest = prim_m.group(2).strip()
            if rest.startswith("["):
                issues.append(f"控制变量区禁止声明数组型控制原语实例：{stmt[:100]}")
                continue
            if not rest:
                issues.append(f"控制变量区控制原语声明缺少实例名：{stmt[:100]}")
                continue

            for item, _, _ in _split_top_level(rest, 0, ","):
                item_s = item.strip()
                if not item_s:
                    issues.append(f"控制变量区控制原语声明存在空项：{stmt[:100]}")
                    continue
                name_m = _IDENT_WORD_RE.match(item_s)
                if not name_m:
                    issues.append(f"控制变量区控制原语实例名无效：{item_s[:80]}")
                    continue
                inst_name = name_m.group(0)
                if inst_name in locked_symbols:
                    issues.append(f"控制变量区禁止声明与锁定符号或保留字重名的控制原语实例：{inst_name}")
                    continue
                if inst_name in ai_vars or inst_name in primitive_instances:
                    issues.append(f"控制变量区重复声明标识符：{inst_name}")
                    continue

                dpos = _skip_ws(item_s, name_m.end())
                if dpos < len(item_s) and item_s[dpos] == "[":
                    issues.append(f"控制变量区禁止声明数组型控制原语实例：{inst_name}")
                    continue

                param_exprs: dict[str, str] = {}
                seen_params: set[str] = set()
                n_stages = 4
                if dpos < len(item_s) and item_s[dpos] == "(":
                    end_par = _match_balanced(item_s, dpos)
                    if end_par is None:
                        issues.append(f"控制原语 {inst_name} 参数括号未闭合。")
                        continue
                    mod_body = item_s[dpos + 1 : end_par - 1].strip()
                    dpos = _skip_ws(item_s, end_par)
                    if mod_body:
                        for mod_item, _, _ in _split_top_level(mod_body, 0, ","):
                            ms = mod_item.strip()
                            if not ms:
                                issues.append(f"控制原语 {inst_name} 括号修饰内存在空项。")
                                continue
                            eq_i = _find_top_level_equals(ms, 0)
                            if eq_i is None:
                                issues.append(f"控制原语 {inst_name} 参数修饰缺少 '='：{ms[:80]}")
                                continue
                            pname = ms[:eq_i].strip()
                            pval = ms[eq_i + 1 :].strip()
                            if not pval:
                                issues.append(f"控制原语 {inst_name} 参数 {pname} 缺少赋值表达式。")
                                continue
                            if _find_top_level_equals(pval, 0) is not None:
                                issues.append(f"控制原语 {inst_name} 参数修饰包含多个顶层 '='：{ms[:80]}")
                                continue
                            if re.search(r"\bV13ControlPrimitives\b", pval):
                                issues.append(
                                    f"控制原语 {inst_name} 参数 {pname} 表达式中禁止直接引用 V13ControlPrimitives。"
                                )
                                continue
                            if pname not in spec["params"]:
                                if pname in spec["forbidden_inputs"]:
                                    issues.append(
                                        f"控制原语 {inst_name}（{block_name}）显式禁止使用 .{pname} 条件端口，"
                                        f"不得在声明括号中绑定 {pname}。"
                                    )
                                elif pname in spec["required_inputs"]:
                                    issues.append(
                                        f"控制原语 {inst_name}（{block_name}）声明括号中的 {pname} 是输入端口而非参数，"
                                        f"请改为在 V13_AI_CONTROL_EQUATIONS 中写 `{inst_name}.{pname} = ...;`。"
                                    )
                                elif pname in spec["outputs"]:
                                    issues.append(
                                        f"控制原语 {inst_name}（{block_name}）声明括号中的 {pname} 是输出端口而非参数，"
                                        f"请在 V13_AI_CONTROL_EQUATIONS 中读取 `{inst_name}.{pname}`。"
                                    )
                                else:
                                    issues.append(
                                        f"控制原语 {inst_name}（{block_name}）声明括号包含未在白名单内的参数名：{pname}"
                                        f"（仅允许：{', '.join(sorted(spec['params']))}）。"
                                    )
                                continue
                            if pname in seen_params:
                                issues.append(f"控制原语 {inst_name} 声明括号内重复设置参数：{pname}")
                                continue
                            seen_params.add(pname)
                            param_exprs[pname] = pval

                            if block_name == "SequentialStageLatch":
                                if pname == "allowReset" and pval.strip() != "false":
                                    issues.append(
                                        f"控制原语 {inst_name}（SequentialStageLatch）显式禁止启用 allowReset"
                                        f"（收到 allowReset={pval}；仅允许省略或显式写 allowReset=false）。"
                                    )
                                elif pname == "nStages":
                                    if not re.fullmatch(r"\d+", pval.strip()) or int(pval.strip()) < 2:
                                        issues.append(
                                            f"控制原语 {inst_name}（SequentialStageLatch）的 nStages 必须为 >= 2 的整数字面量，收到：{pval}"
                                        )
                                    else:
                                        n_stages = int(pval.strip())

                if dpos < len(item_s):
                    if item_s[dpos] == "=" and (dpos + 1 >= len(item_s) or item_s[dpos + 1] != "="):
                        issues.append(f"控制变量区禁止在控制原语实例声明中使用 '= rhs' 绑定：{inst_name}")
                    else:
                        issues.append(f"控制变量区控制原语声明含无法识别的后缀：{item_s[:100]}")

                primitive_instances[inst_name] = {
                    "block": block_name,
                    "params": param_exprs,
                    "n_stages": n_stages if block_name == "SequentialStageLatch" else None,
                }
            continue

        matched = _VAR_DECL_RE.match(stmt)
        if not matched:
            allowed_desc = (
                "局部标量/数组变量声明（Real/Integer/Boolean）或白名单控制原语声明（V13ControlPrimitives.<Block>）"
                if allow_primitives
                else "局部标量/数组变量声明（Real/Integer/Boolean）"
            )
            issues.append(f"控制变量区仅允许{allowed_desc}，收到：{stmt[:100]}")
            continue
        rest = matched.group(2).strip()
        # 跳过类型级数组维数（如 Real[2] x）
        rpos = 0
        while rpos < len(rest) and rest[rpos] == "[":
            end_br = _match_balanced(rest, rpos)
            if end_br is None:
                break
            rpos = _skip_ws(rest, end_br)
        decl_list = rest[rpos:]
        if not decl_list:
            issues.append(f"控制变量区声明缺少变量名：{stmt[:100]}")
            continue
        for item, _, _ in _split_top_level(decl_list, 0, ","):
            item_s = item.strip()
            if not item_s:
                issues.append(f"控制变量区存在空声明项：{stmt[:100]}")
                continue
            name_m = _IDENT_WORD_RE.match(item_s)
            if not name_m:
                issues.append(f"控制变量区声明标识符无效：{item_s[:80]}")
                continue
            var_name = name_m.group(0)
            if var_name in locked_symbols:
                issues.append(f"控制变量区禁止声明与锁定符号或保留字重名的变量：{var_name}")
            elif var_name in ai_vars or var_name in primitive_instances:
                issues.append(f"控制变量区重复声明变量：{var_name}")
            else:
                ai_vars.add(var_name)

            dpos = _skip_ws(item_s, name_m.end())
            while dpos < len(item_s) and item_s[dpos] == "[":
                end_br = _match_balanced(item_s, dpos)
                if end_br is None:
                    break
                dpos = _skip_ws(item_s, end_br)
            if dpos < len(item_s) and item_s[dpos] == "(":
                end_par = _match_balanced(item_s, dpos)
                if end_par is not None:
                    dpos = _skip_ws(item_s, end_par)
            if dpos < len(item_s):
                if item_s[dpos] == "=" and (dpos + 1 >= len(item_s) or item_s[dpos + 1] != "="):
                    rhs = item_s[dpos + 1 :].strip()
                    if not rhs:
                        issues.append(f"控制变量区声明绑定缺少右侧表达式：{var_name}")
                    else:
                        inline_assigned.add(var_name)
                        ai_rhs.setdefault(var_name, []).append(rhs)
                else:
                    issues.append(f"控制变量区声明含无法识别的后缀：{item_s[:100]}")
    if allow_primitives and primitive_instances:
        _check_primitive_param_invariants(primitive_instances, ai_rhs, issues)
    return ai_vars, inline_assigned, ai_rhs, primitive_instances


def _fmt_dec(val: Decimal) -> str:
    return f"{float(val):g}"


def _check_primitive_param_invariants(
    primitive_instances: dict[str, dict[str, Any]],
    ai_rhs: dict[str, list[str]],
    issues: list[str],
) -> None:
    """静态核查 5 类控制原语声明参数与 V13ControlPrimitives.mo initial equation 一致的范围不变式。"""
    for inst_name, pinfo in sorted(primitive_instances.items()):
        block_name = pinfo["block"]
        params = pinfo.get("params") or {}
        defaults = _PRIMITIVE_DEFAULTS.get(block_name, {})

        def _val(pname: str) -> tuple[Decimal | None, bool]:
            if pname in params:
                return _eval_constant_number(params[pname], ai_rhs), True
            return defaults.get(pname), False

        def _tag(pname: str, val: Decimal, explicit: bool) -> str:
            return f"{pname}={_fmt_dec(val)}" if explicit else f"{pname}={_fmt_dec(val)}（默认）"

        if block_name == "PitchGuard":
            sp, sp_exp = _val("pitchSoftPos")
            hp, hp_exp = _val("pitchHardPos")
            sn, sn_exp = _val("pitchSoftNeg")
            hn, hn_exp = _val("pitchHardNeg")
            ms, ms_exp = _val("minSpeedScale")

            if sp is not None and sp < 0:
                issues.append(
                    f"控制原语 {inst_name}（PitchGuard）的 {_tag('pitchSoftPos', sp, sp_exp)} 小于 0；"
                    "pitchSoftPos/pitchHardPos 须为非负弧度幅值（>= 0），切勿填负数。"
                )
            if hp is not None and hp < Decimal("1e-3"):
                if hp < 0:
                    issues.append(
                        f"控制原语 {inst_name}（PitchGuard）的 {_tag('pitchHardPos', hp, hp_exp)} 小于 0；"
                        "pitchSoftPos/pitchHardPos 须为非负弧度幅值（>= 1e-3），切勿填负数。"
                    )
                else:
                    issues.append(
                        f"控制原语 {inst_name}（PitchGuard）的 {_tag('pitchHardPos', hp, hp_exp)} 须 >= 1e-3 rad。"
                    )
            if sp is not None and hp is not None and sp >= 0 and hp >= 0 and hp <= sp:
                issues.append(
                    f"控制原语 {inst_name}（PitchGuard）要求 pitchHardPos > pitchSoftPos，"
                    f"当前 {_tag('pitchHardPos', hp, hp_exp)} <= {_tag('pitchSoftPos', sp, sp_exp)}。"
                )

            if sn is not None and sn < 0:
                issues.append(
                    f"控制原语 {inst_name}（PitchGuard）的 {_tag('pitchSoftNeg', sn, sn_exp)} 小于 0；"
                    "pitchSoftNeg/pitchHardNeg 须为非负弧度幅值，切勿填负数。"
                )
            if hn is not None and hn < Decimal("1e-3"):
                if hn < 0:
                    issues.append(
                        f"控制原语 {inst_name}（PitchGuard）的 {_tag('pitchHardNeg', hn, hn_exp)} 小于 0；"
                        "pitchSoftNeg/pitchHardNeg 须为非负弧度幅值，切勿填负数。"
                    )
                else:
                    issues.append(
                        f"控制原语 {inst_name}（PitchGuard）的 {_tag('pitchHardNeg', hn, hn_exp)} 须 >= 1e-3 rad。"
                    )
            if sn is not None and hn is not None and sn >= 0 and hn >= 0 and hn <= sn:
                issues.append(
                    f"控制原语 {inst_name}（PitchGuard）要求 pitchHardNeg > pitchSoftNeg，"
                    f"当前 {_tag('pitchHardNeg', hn, hn_exp)} <= {_tag('pitchSoftNeg', sn, sn_exp)}。"
                )

            if ms is not None and (ms < 0 or ms > 1):
                issues.append(
                    f"控制原语 {inst_name}（PitchGuard）的 {_tag('minSpeedScale', ms, ms_exp)} 须在 [0.0, 1.0] 范围内。"
                )
            for gname in ("kpGuard", "kdGuard", "maxGuardBias", "pitchRateWeight"):
                gv, g_exp = _val(gname)
                if gv is not None and gv < 0:
                    issues.append(
                        f"控制原语 {inst_name}（PitchGuard）的 {_tag(gname, gv, g_exp)} 须 >= 0.0。"
                    )

        elif block_name == "ContactConfirm":
            fn_min, fn_min_exp = _val("FnMin")
            fn_rel, fn_rel_exp = _val("FnRelease")
            t_hold, t_hold_exp = _val("tHold")
            t_rel, t_rel_exp = _val("tRelease")

            if fn_min is not None and fn_min < 0:
                issues.append(
                    f"控制原语 {inst_name}（ContactConfirm）的 {_tag('FnMin', fn_min, fn_min_exp)} 须 >= 0.0。"
                )
            if fn_rel is not None and fn_rel < 0:
                issues.append(
                    f"控制原语 {inst_name}（ContactConfirm）的 {_tag('FnRelease', fn_rel, fn_rel_exp)} 须 >= 0.0。"
                )
            if fn_min is not None and fn_rel is not None and fn_min >= 0 and fn_rel >= 0 and fn_rel > fn_min:
                issues.append(
                    f"控制原语 {inst_name}（ContactConfirm）要求 FnRelease <= FnMin，"
                    f"当前 {_tag('FnRelease', fn_rel, fn_rel_exp)} > {_tag('FnMin', fn_min, fn_min_exp)}。"
                )
            if t_hold is not None and t_hold < 0:
                issues.append(
                    f"控制原语 {inst_name}（ContactConfirm）的 {_tag('tHold', t_hold, t_hold_exp)} 须 >= 0.0。"
                )
            if t_rel is not None and t_rel < 0:
                issues.append(
                    f"控制原语 {inst_name}（ContactConfirm）的 {_tag('tRelease', t_rel, t_rel_exp)} 须 >= 0.0。"
                )

        elif block_name == "RateLimitedRamp":
            y_init, y_init_exp = _val("yInit")
            max_rate, max_rate_exp = _val("maxRate")
            y_min, y_min_exp = _val("yMin")
            y_max, y_max_exp = _val("yMax")
            smooth_c, smooth_c_exp = _val("smoothCorner")

            if max_rate is not None and max_rate <= 0:
                issues.append(
                    f"控制原语 {inst_name}（RateLimitedRamp）的 {_tag('maxRate', max_rate, max_rate_exp)} 须 > 0.0。"
                )
            if smooth_c is not None and smooth_c <= 0:
                issues.append(
                    f"控制原语 {inst_name}（RateLimitedRamp）的 {_tag('smoothCorner', smooth_c, smooth_c_exp)} 须 > 0.0。"
                )
            if y_min is not None and y_max is not None and y_max < y_min:
                issues.append(
                    f"控制原语 {inst_name}（RateLimitedRamp）要求 yMax >= yMin，"
                    f"当前 {_tag('yMax', y_max, y_max_exp)} < {_tag('yMin', y_min, y_min_exp)}。"
                )
            if y_init is not None and y_min is not None and y_init < y_min:
                issues.append(
                    f"控制原语 {inst_name}（RateLimitedRamp）要求 yMin <= yInit <= yMax，"
                    f"当前 {_tag('yInit', y_init, y_init_exp)} < {_tag('yMin', y_min, y_min_exp)}；"
                    "请显式调整 yInit 或放宽 yMin。"
                )
            if y_init is not None and y_max is not None and y_init > y_max:
                issues.append(
                    f"控制原语 {inst_name}（RateLimitedRamp）要求 yMin <= yInit <= yMax，"
                    f"当前 {_tag('yInit', y_init, y_init_exp)} > {_tag('yMax', y_max, y_max_exp)}；"
                    "请显式调整 yInit 或放宽 yMax。"
                )

        elif block_name == "TractionWheelDrive":
            for pname in ("radius", "fnRef", "smoothWidth"):
                pv, p_exp = _val(pname)
                if pv is not None and pv <= 0:
                    issues.append(
                        f"控制原语 {inst_name}（TractionWheelDrive）的 {_tag(pname, pv, p_exp)} 须 > 0.0。"
                    )
            for pname in ("torqueLimit", "minAirborneTorque", "frictionMu", "kpVel", "kvSpin"):
                pv, p_exp = _val(pname)
                if pv is not None and pv < 0:
                    issues.append(
                        f"控制原语 {inst_name}（TractionWheelDrive）的 {_tag(pname, pv, p_exp)} 须 >= 0.0。"
                    )
            mfu, mfu_exp = _val("maxFrictionUtil")
            if mfu is not None and (mfu < 0 or mfu > Decimal("1.2")):
                issues.append(
                    f"控制原语 {inst_name}（TractionWheelDrive）的 {_tag('maxFrictionUtil', mfu, mfu_exp)} 须在 [0.0, 1.2] 范围内。"
                )

        elif block_name == "SequentialStageLatch":
            n_stages = pinfo.get("n_stages", 4)
            n_stages_valid = True
            if "nStages" in params:
                ns_raw = params["nStages"].strip()
                n_stages_valid = bool(re.fullmatch(r"\d+", ns_raw) and int(ns_raw) >= 2)
            init_stage, init_exp = _val("initStage")
            if init_stage is not None:
                is_int = (init_stage == init_stage.to_integral_value())
                if (not is_int) or init_stage < 1 or (n_stages_valid and init_stage > n_stages):
                    issues.append(
                        f"控制原语 {inst_name}（SequentialStageLatch）的 {_tag('initStage', init_stage, init_exp)} 超出 1..{n_stages} 整数范围。"
                    )
            min_dwell, md_exp = _val("minDwell")
            if min_dwell is not None and min_dwell <= 0:
                issues.append(
                    f"控制原语 {inst_name}（SequentialStageLatch）的 {_tag('minDwell', min_dwell, md_exp)} 须 > 0.0。"
                )


def _check_primitive_rhs_access(
    expr_code: str,
    primitive_instances: dict[str, dict[str, Any]],
    label: str,
    issues: list[str],
    seen_msgs: set[str],
) -> None:
    """检查右侧/条件表达式中对控制原语实例成员的读取，仅允许读取白名单 outputs 端口。"""
    if not primitive_instances or not expr_code:
        return

    def _emit(msg: str) -> None:
        if msg not in seen_msgs:
            seen_msgs.add(msg)
            issues.append(msg)

    for m in re.finditer(r"(?<![A-Za-z0-9_.])([A-Za-z_][A-Za-z0-9_]*)\s*\.\s*([A-Za-z_][A-Za-z0-9_]*)", expr_code):
        inst_name, member = m.group(1), m.group(2)
        pinfo = primitive_instances.get(inst_name)
        if pinfo is None:
            continue
        block_name = pinfo["block"]
        spec = _PRIMITIVE_SPECS[block_name]
        if member in spec["forbidden_inputs"]:
            _emit(f"{label}显式禁止访问控制原语禁用端口：{inst_name}.{member}")
            continue
        if member not in spec["outputs"]:
            _emit(
                f"{label}禁止读取控制原语 {inst_name}（{block_name}）非输出字段：{inst_name}.{member}"
                f"（仅允许读取输出端口：{', '.join(sorted(spec['outputs']))}）。"
            )
            continue
        after = _skip_ws(expr_code, m.end())
        if block_name == "SequentialStageLatch" and member == "isStage" and after < len(expr_code) and expr_code[after] == "[":
            end_br = _match_balanced(expr_code, after)
            if end_br is not None:
                idx_txt = expr_code[after + 1 : end_br - 1].strip()
                if re.fullmatch(r"[+-]?\d+", idx_txt):
                    idx_val = int(idx_txt)
                    n_stages = pinfo["n_stages"]
                    if not (1 <= idx_val <= n_stages):
                        _emit(
                            f"{label}访问 {inst_name}.isStage[{idx_val}] 下标越界（有效范围 1..{n_stages}）。"
                        )
                after = _skip_ws(expr_code, end_br)
        if after < len(expr_code) and expr_code[after] == ".":
            _emit(f"{label}禁止访问控制原语输出端口的非法嵌套子字段：{inst_name}.{member}...")


def _check_der_calls(masked_code: str, ai_vars: set[str], label: str, issues: list[str]) -> None:
    for match in re.finditer(r"\bder\s*\(", masked_code):
        open_idx = match.end() - 1
        close_idx = _match_balanced(masked_code, open_idx)
        if close_idx is None:
            issues.append(f"{label}中的 der(...) 括号未闭合。")
            continue
        arg = masked_code[open_idx + 1 : close_idx - 1].strip()
        arg_m = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)(?:\s*\[[^\]]+\])?", arg)
        if not arg_m or arg_m.group(1) not in ai_vars:
            issues.append(f"{label}禁止对非 AI 自建控制状态变量使用 der(...)：der({arg})")


def _find_keyword_at_depth0(code: str, pos: int, keywords: set[str]) -> tuple[str, int, int] | None:
    """在括号深度 0 处查找下一个目标关键字（忽略括号内表达式）。"""
    depth = 0
    idx = pos
    length = len(code)
    while idx < length:
        ch = code[idx]
        if ch in "([{":
            depth += 1
            idx += 1
        elif ch in ")]}":
            if depth > 0:
                depth -= 1
            idx += 1
        elif depth == 0 and (ch.isalpha() or ch == "_"):
            m = _IDENT_WORD_RE.match(code, idx)
            assert m is not None
            word = m.group(0)
            if word in keywords:
                return word, idx, m.end()
            idx = m.end()
        else:
            idx += 1
    return None


def _parse_control_equations(
    control_equations: str,
    required_cmd_vars: list[str],
    ai_vars: set[str],
    ai_inline_assigned: set[str],
    ai_rhs: dict[str, list[str]],
    issues: list[str],
    *,
    primitive_instances: dict[str, dict[str, Any]] | None = None,
    allow_primitives: bool = False,
) -> tuple[Counter[str], dict[str, list[str]], Counter[str], dict[str, set[str]], dict[str, Any]]:
    """递归解析 V13_AI_CONTROL_EQUATIONS，核对授权目标、原语端口、条件分支平衡、重复/遗漏与 der/reinit 限制。"""
    cmd_counts: Counter[str] = Counter()
    cmd_rhs: dict[str, list[str]] = {v: [] for v in required_cmd_vars}
    prim_counts: Counter[str] = Counter()
    prim_advance_modes: dict[str, set[str]] = {}
    eq_meta: dict[str, Any] = {
        "all_exprs": [],
        "rhs_exprs": [],
        "when_conditions": [],
        "der_assignments": [],
        "reinit_events": [],
        "dynamic_ai_vars": set(),
        "prim_input_rhs": {},
    }
    required_set = set(required_cmd_vars)
    prim_map = primitive_instances or {}

    if not control_equations.strip():
        return cmd_counts, cmd_rhs, prim_counts, prim_advance_modes, eq_meta

    code = _mask(control_equations)
    _check_forbidden_tokens(code, control_equations, "控制方程区（V13_AI_CONTROL_EQUATIONS）", issues)
    if re.search(r"\bV13ControlPrimitives\b", code):
        if allow_primitives:
            issues.append(
                "控制方程区禁止直接引用 V13ControlPrimitives.<名称>，"
                "请在 V13_AI_CONTROL_VARS 声明原语实例后于方程区通过 <实例名>.<端口> 绑定。"
            )
        else:
            issues.append("控制方程区禁止使用 V13ControlPrimitives（当前未启用 3 库控制原语模式）。")
    if ":=" in code:
        issues.append("控制方程区（V13_AI_CONTROL_EQUATIONS）禁止使用 algorithm 赋值运算符 ':='，请改用 '='。")
    if not _check_balanced_delimiters(code, "控制方程区（V13_AI_CONTROL_EQUATIONS）", issues):
        return cmd_counts, cmd_rhs, prim_counts, prim_advance_modes, eq_meta

    _check_der_calls(code, ai_vars, "控制方程区", issues)

    length = len(code)

    def parse_block(
        pos: int,
        stop_words: set[str],
        *,
        in_when: bool = False,
        in_for: bool = False,
        when_cond: str | None = None,
        if_conds: tuple[str, ...] = (),
    ) -> tuple[int, Counter[str], dict[str, list[str]], Counter[str], Counter[str]]:
        local_counts: Counter[str] = Counter()
        local_rhs: dict[str, list[str]] = {}
        local_scalar_ai_counts: Counter[str] = Counter()
        local_prim_counts: Counter[str] = Counter()

        while pos < length:
            pos = _skip_ws(code, pos)
            if pos >= length:
                break
            w_m = _IDENT_WORD_RE.match(code, pos)
            word = w_m.group(0) if w_m else ""
            if word in stop_words:
                return pos, local_counts, local_rhs, local_scalar_ai_counts, local_prim_counts

            if word == "if":
                # 解析 if <cond> then <stmts> (elseif <cond> then <stmts>)* (else <stmts>)? end if;
                branches: list[tuple[Counter[str], dict[str, list[str]], Counter[str], Counter[str]]] = []
                branch_conds_seen: list[str] = []
                has_else = False
                cur_pos = w_m.end()
                while True:
                    found_then = _find_keyword_at_depth0(code, cur_pos, {"then"})
                    if found_then is None:
                        issues.append("控制方程区 if 语句缺少 then。")
                        return length, local_counts, local_rhs, local_scalar_ai_counts, local_prim_counts
                    cond_text = code[cur_pos : found_then[1]].strip()
                    if cond_text:
                        eq_meta["all_exprs"].append(cond_text)
                        eq_meta["rhs_exprs"].append(cond_text)
                        branch_conds_seen.append(cond_text)
                    cur_pos = found_then[2]
                    cur_pos, b_cnt, b_rhs, b_ai, b_prim = parse_block(
                        cur_pos,
                        {"elseif", "else", "end"},
                        in_when=in_when,
                        in_for=in_for,
                        when_cond=when_cond,
                        if_conds=if_conds + ((cond_text,) if cond_text else ()),
                    )
                    branches.append((b_cnt, b_rhs, b_ai, b_prim))
                    cur_pos = _skip_ws(code, cur_pos)
                    nxt_m = _IDENT_WORD_RE.match(code, cur_pos)
                    nxt = nxt_m.group(0) if nxt_m else ""
                    if nxt == "elseif":
                        cur_pos = nxt_m.end()
                        continue
                    if nxt == "else":
                        has_else = True
                        cur_pos = nxt_m.end()
                        cur_pos, e_cnt, e_rhs, e_ai, e_prim = parse_block(
                            cur_pos,
                            {"end"},
                            in_when=in_when,
                            in_for=in_for,
                            when_cond=when_cond,
                            if_conds=if_conds + tuple(branch_conds_seen),
                        )
                        branches.append((e_cnt, e_rhs, e_ai, e_prim))
                        cur_pos = _skip_ws(code, cur_pos)
                    end_m = re.match(r"end\s+if\s*;", code[cur_pos:])
                    if not end_m:
                        issues.append("控制方程区 if 语句缺少闭合的 'end if;'。")
                        return length, local_counts, local_rhs, local_scalar_ai_counts, local_prim_counts
                    pos = cur_pos + end_m.end()
                    break

                touched_cmds = set().union(*(set(c.keys()) for c, _, _, _ in branches))
                for var in sorted(touched_cmds):
                    if not has_else:
                        issues.append(f"控制方程区对指令变量 {var} 的 if 分支缺少 else 兜底分支。")
                    per_branch = [c[var] for c, _, _, _ in branches]
                    if any(cnt == 0 for cnt in per_branch):
                        issues.append(f"控制方程区 if/elseif/else 并非所有分支都对 {var} 赋值。")
                    if any(cnt > 1 for cnt in per_branch):
                        issues.append(f"控制方程区 if 的单一分支内对指令变量 {var} 重复赋值。")
                    local_counts[var] += 1
                    for _, br, _, _ in branches:
                        local_rhs.setdefault(var, []).extend(br.get(var, ()))

                touched_prims = set().union(*(set(pc.keys()) for _, _, _, pc in branches))
                for pkey in sorted(touched_prims):
                    if not has_else:
                        issues.append(f"控制方程区对控制原语输入端口 {pkey} 的 if 分支缺少 else 兜底分支。")
                    per_branch = [pc[pkey] for _, _, _, pc in branches]
                    if any(cnt == 0 for cnt in per_branch):
                        issues.append(f"控制方程区 if/elseif/else 并非所有分支都对控制原语输入端口 {pkey} 赋值。")
                    if any(cnt > 1 for cnt in per_branch):
                        issues.append(f"控制方程区 if 的单一分支内对控制原语输入端口 {pkey} 重复赋值。")
                    local_prim_counts[pkey] += 1

                touched_ai = set().union(*(set(ac.keys()) for _, _, ac, _ in branches))
                for var in sorted(touched_ai):
                    local_scalar_ai_counts[var] += 1
                    if local_scalar_ai_counts[var] == 2:
                        issues.append(f"控制方程区在同一非分支块内对标量控制辅助变量 {var} 重复赋值。")
                continue

            if word == "when":
                cur_pos = w_m.end()
                while True:
                    found_then = _find_keyword_at_depth0(code, cur_pos, {"then"})
                    if found_then is None:
                        issues.append("控制方程区 when 语句缺少 then。")
                        return length, local_counts, local_rhs, local_scalar_ai_counts, local_prim_counts
                    w_cond = code[cur_pos : found_then[1]].strip()
                    if w_cond:
                        eq_meta["when_conditions"].append(w_cond)
                        eq_meta["all_exprs"].append(w_cond)
                        eq_meta["rhs_exprs"].append(w_cond)
                    cur_pos = found_then[2]
                    cur_pos, _, _, _, _ = parse_block(
                        cur_pos,
                        {"elsewhen", "end"},
                        in_when=True,
                        in_for=in_for,
                        when_cond=w_cond,
                        if_conds=if_conds,
                    )
                    cur_pos = _skip_ws(code, cur_pos)
                    nxt_m = _IDENT_WORD_RE.match(code, cur_pos)
                    nxt = nxt_m.group(0) if nxt_m else ""
                    if nxt == "elsewhen":
                        cur_pos = nxt_m.end()
                        continue
                    end_m = re.match(r"end\s+when\s*;", code[cur_pos:])
                    if not end_m:
                        issues.append("控制方程区 when 语句缺少闭合的 'end when;'。")
                        return length, local_counts, local_rhs, local_scalar_ai_counts, local_prim_counts
                    pos = cur_pos + end_m.end()
                    break
                continue

            if word == "for":
                found_loop = _find_keyword_at_depth0(code, w_m.end(), {"loop"})
                if found_loop is None:
                    issues.append("控制方程区 for 语句缺少 loop。")
                    return length, local_counts, local_rhs, local_scalar_ai_counts, local_prim_counts
                cur_pos, f_cnt, f_rhs, f_ai, f_prim = parse_block(
                    found_loop[2],
                    {"end"},
                    in_when=in_when,
                    in_for=True,
                    when_cond=when_cond,
                    if_conds=if_conds,
                )
                cur_pos = _skip_ws(code, cur_pos)
                end_m = re.match(r"end\s+for\s*;", code[cur_pos:])
                if not end_m:
                    issues.append("控制方程区 for 语句缺少闭合的 'end for;'。")
                    return length, local_counts, local_rhs, local_scalar_ai_counts, local_prim_counts
                for var in f_cnt:
                    local_counts[var] += f_cnt[var]
                    local_rhs.setdefault(var, []).extend(f_rhs.get(var, ()))
                for pkey in f_prim:
                    local_prim_counts[pkey] += f_prim[pkey]
                for var in f_ai:
                    prev = local_scalar_ai_counts[var]
                    local_scalar_ai_counts[var] += f_ai[var]
                    if prev < 2 <= local_scalar_ai_counts[var]:
                        issues.append(f"控制方程区在同一非分支块内对标量控制辅助变量 {var} 重复赋值。")
                pos = cur_pos + end_m.end()
                continue

            semi = _scan_to_semicolon(code, pos)
            if semi is None:
                issues.append(f"控制方程区语句缺少结束分号：{code[pos:pos + 80].strip()}")
                return length, local_counts, local_rhs, local_scalar_ai_counts, local_prim_counts
            stmt = code[pos:semi].strip()
            pos = semi + 1
            if not stmt:
                continue

            # 允许 assert(...) / terminate(...)
            at_m = re.fullmatch(r"(?:assert|terminate)\s*\(([\s\S]*)\)", stmt)
            if at_m and _match_balanced(stmt, stmt.index("(")) == len(stmt):
                inner = at_m.group(1).strip()
                if inner:
                    eq_meta["all_exprs"].append(inner)
                    eq_meta["rhs_exprs"].append(inner)
                continue

            # 允许对 AI 自建变量（含数组元素）执行 reinit(target, expr)
            reinit_m = re.fullmatch(r"reinit\s*\(([\s\S]*)\)", stmt)
            if reinit_m and _match_balanced(stmt, stmt.index("(")) == len(stmt):
                args = _split_top_level(reinit_m.group(1), 0, ",")
                if len(args) != 2 or not args[0][0].strip() or not args[1][0].strip():
                    issues.append(f"控制方程区 reinit(...) 须恰好包含 2 个非空参数：{stmt[:100]}")
                    continue
                target_arg = args[0][0].strip()
                reinit_rhs = args[1][0].strip()
                eq_meta["all_exprs"].append(reinit_rhs)
                eq_meta["rhs_exprs"].append(reinit_rhs)
                target_m = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)(?:\s*\[[^\]]+\])?", target_arg)
                if not target_m or target_m.group(1) not in ai_vars:
                    issues.append(f"控制方程区禁止对非 AI 控制变量使用 reinit：{stmt[:100]}")
                else:
                    base_var = target_m.group(1)
                    target_norm = re.sub(r"\s+", "", target_arg)
                    eq_meta["dynamic_ai_vars"].add(base_var)
                    eq_meta["reinit_events"].append((target_norm, base_var, reinit_rhs, when_cond))
                continue

            eq_idx = _find_top_level_equals(stmt, 0)
            if eq_idx is None:
                issues.append(f"控制方程区包含无效语句（缺少顶层 '='）：{stmt[:100]}")
                continue
            lhs = stmt[:eq_idx].strip()
            rhs = stmt[eq_idx + 1 :].strip()
            if not rhs:
                issues.append(f"控制方程区方程缺少右侧表达式：{stmt[:100]}")
                continue
            if _find_top_level_equals(rhs, 0) is not None:
                issues.append(f"控制方程区单条方程包含多个顶层 '='：{stmt[:100]}")
                continue

            eq_meta["all_exprs"].append(rhs)
            eq_meta["rhs_exprs"].append(rhs)

            # 1) der(<ai_var>) = rhs
            der_m = re.fullmatch(r"der\s*\(\s*([A-Za-z_][A-Za-z0-9_]*)(?:\s*\[[^\]]+\])?\s*\)", lhs)
            if der_m:
                if der_m.group(1) not in ai_vars:
                    issues.append(f"控制方程区禁止对非 AI 自建状态变量求导：{lhs}")
                else:
                    inner_target = lhs[lhs.index("(") + 1 : lhs.rindex(")")].strip()
                    target_norm = re.sub(r"\s+", "", inner_target)
                    eq_meta["dynamic_ai_vars"].add(der_m.group(1))
                    eq_meta["der_assignments"].append((target_norm, der_m.group(1), rhs, if_conds))
                continue

            # 2) 带点号左侧：仅放行已声明控制原语的白名单输入端口，其余一律禁止
            lhs_base = lhs.split("[", 1)[0].strip()
            if "." in lhs_base:
                prim_lhs_m = re.fullmatch(
                    r"([A-Za-z_][A-Za-z0-9_]*)\s*\.\s*([A-Za-z_][A-Za-z0-9_]*)(?:\s*\[\s*([^\]]+)\s*\])?",
                    lhs,
                )
                if prim_lhs_m and prim_lhs_m.group(1) in prim_map:
                    inst_name = prim_lhs_m.group(1)
                    port_name = prim_lhs_m.group(2)
                    idx_raw = prim_lhs_m.group(3)
                    pinfo = prim_map[inst_name]
                    block_name = pinfo["block"]
                    spec = _PRIMITIVE_SPECS[block_name]

                    if port_name in spec["forbidden_inputs"]:
                        issues.append(
                            f"控制方程区显式禁止向 {inst_name}.{port_name} 赋值"
                            f"（{block_name} 禁止使用条件端口 .{port_name}）。"
                        )
                        continue
                    if port_name in spec["outputs"]:
                        issues.append(
                            f"控制方程区禁止向控制原语输出端口赋值：{inst_name}.{port_name}（仅允许向输入端口赋值）。"
                        )
                        continue
                    if port_name not in spec["required_inputs"]:
                        issues.append(
                            f"控制方程区禁止向控制原语 {inst_name}（{block_name}）未在白名单内的字段赋值：{inst_name}.{port_name}"
                            f"（允许输入端口：{', '.join(sorted(spec['required_inputs']))}）。"
                        )
                        continue
                    if in_when:
                        issues.append(f"控制方程区禁止在 when 离散分支内绑定控制原语输入端口：{lhs}")
                    if in_for:
                        issues.append(f"控制方程区禁止在 for 循环内绑定控制原语输入端口：{lhs}")

                    if port_name in spec["array_inputs"]:
                        expected_len = pinfo["n_stages"] - 1
                        if idx_raw is not None:
                            prim_advance_modes.setdefault(inst_name, set()).add("element")
                            if not re.fullmatch(r"\d+", idx_raw.strip()):
                                issues.append(
                                    f"控制原语 {inst_name}.{port_name} 的下标必须为 1..{expected_len} 的整数字面量，收到：{lhs}"
                                )
                                continue
                            idx_val = int(idx_raw.strip())
                            if not (1 <= idx_val <= expected_len):
                                issues.append(
                                    f"控制原语 {inst_name}.{port_name}[{idx_val}] 下标越界（有效范围 1..{expected_len}）。"
                                )
                                continue
                            local_prim_counts[f"{inst_name}.{port_name}[{idx_val}]"] += 1
                        else:
                            prim_advance_modes.setdefault(inst_name, set()).add("vector")
                            rhs_clean = _strip_outer_parens(rhs)
                            if (
                                not rhs_clean.startswith("{")
                                or not rhs_clean.endswith("}")
                                or _match_balanced(rhs_clean, 0) != len(rhs_clean)
                            ):
                                issues.append(
                                    f"控制原语向量输入 {inst_name}.{port_name} 须使用等长数组字面量 "
                                    f"`{{e1, ..., e{expected_len}}}`，收到：{rhs[:80]}"
                                )
                            else:
                                elems = _split_top_level(rhs_clean[1:-1], 0, ",")
                                if len(elems) != expected_len or any(not e[0].strip() for e in elems):
                                    issues.append(
                                        f"控制原语向量输入 {inst_name}.{port_name} 需要恰好 {expected_len} 个非空元素"
                                        f"（当前收到 {len(elems)} 个）。"
                                    )
                            local_prim_counts[f"{inst_name}.{port_name}"] += 1
                    else:
                        if idx_raw is not None:
                            issues.append(f"控制原语输入端口 {inst_name}.{port_name} 为标量，禁止带数组下标：{lhs}")
                            continue
                        local_prim_counts[f"{inst_name}.{port_name}"] += 1
                        eq_meta["prim_input_rhs"].setdefault(f"{inst_name}.{port_name}", []).append(rhs)
                    continue

                issues.append(f"控制方程区禁止修改锁定组件或端口属性：{lhs}")
                continue

            lhs_m = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)(\s*\[[^\]]+\])?", lhs)
            if not lhs_m:
                issues.append(f"控制方程区左侧目标不合法或未授权：{lhs}")
                continue

            target_name, subscript = lhs_m.group(1), lhs_m.group(2)
            if target_name in required_set:
                if subscript:
                    issues.append(f"控制指令变量 {target_name} 为标量，禁止带数组下标。")
                if in_when:
                    issues.append(f"控制方程区禁止在 when 离散分支内直接赋值连续指令变量：{target_name}")
                if in_for:
                    issues.append(f"控制方程区禁止在 for 循环内重复赋值标量指令变量：{target_name}")
                local_counts[target_name] += 1
                local_rhs.setdefault(target_name, []).append(rhs)
            elif target_name in ai_vars:
                if target_name in ai_inline_assigned:
                    issues.append(f"控制辅助变量 {target_name} 已在变量区绑定，禁止在方程区重复赋值。")
                if in_when:
                    eq_meta["dynamic_ai_vars"].add(target_name)
                if not subscript:
                    local_scalar_ai_counts[target_name] += 1
                    if local_scalar_ai_counts[target_name] == 2:
                        issues.append(f"控制方程区在同一非分支块内对标量控制辅助变量 {target_name} 重复赋值。")
                ai_rhs.setdefault(target_name, []).append(rhs)
            elif target_name in prim_map:
                issues.append(
                    f"控制方程区禁止直接向控制原语实例 {target_name} 整体赋值，请按端口 `{target_name}.<输入端口> = ...;` 绑定。"
                )
            else:
                issues.append(f"控制方程区禁止向非授权或锁定变量赋值：{target_name}")

        return pos, local_counts, local_rhs, local_scalar_ai_counts, local_prim_counts

    end_pos, counts, rhs_map, _, parsed_prim_counts = parse_block(0, set())
    if end_pos < length and code[end_pos:].strip():
        issues.append(f"控制方程区末尾存在无法解析的多余代码：{code[end_pos:end_pos + 80].strip()}")

    cmd_counts.update(counts)
    prim_counts.update(parsed_prim_counts)
    for key, values in rhs_map.items():
        cmd_rhs.setdefault(key, []).extend(values)
    return cmd_counts, cmd_rhs, prim_counts, prim_advance_modes, eq_meta


def _strip_outer_parens(expr: str) -> str:
    text = expr.strip()
    while text.startswith("(") and text.endswith(")") and _match_balanced(text, 0) == len(text):
        text = text[1:-1].strip()
    return text


def _unwrap_noevent(expr: str) -> str:
    text = _strip_outer_parens(expr)
    while True:
        m = re.fullmatch(r"noEvent\s*\(([\s\S]*)\)", text)
        if m and _match_balanced(text, text.index("(")) == len(text):
            text = _strip_outer_parens(m.group(1))
            continue
        break
    return text


def _find_top_level_if_delimiter(text: str, pos: int, targets: set[str]) -> tuple[str, int, int] | None:
    """在括号深度 0 且嵌套 if 深度 0 处查找下一个条件表达式关键字（then / elseif / else）。"""
    depth = 0
    if_depth = 0
    idx = pos
    length = len(text)
    while idx < length:
        ch = text[idx]
        if ch in "([{":
            depth += 1
            idx += 1
        elif ch in ")]}":
            if depth > 0:
                depth -= 1
            idx += 1
        elif depth == 0 and (ch.isalpha() or ch == "_"):
            m = _IDENT_WORD_RE.match(text, idx)
            assert m is not None
            word = m.group(0)
            if word == "if":
                if_depth += 1
            elif word == "else":
                if if_depth == 0 and "else" in targets:
                    return word, idx, m.end()
                if if_depth > 0:
                    if_depth -= 1
            elif if_depth == 0 and word in targets:
                return word, idx, m.end()
            idx = m.end()
        else:
            idx += 1
    return None


def _extract_if_expr_branches(text: str) -> list[str] | None:
    """提取条件表达式 if <c1> then <e1> (elseif <ck> then <ek>)* else <en> 的全部结果分支。"""
    branches: list[str] = []
    cur = 2  # 跳过前导 "if"
    while True:
        then_hit = _find_top_level_if_delimiter(text, cur, {"then"})
        if then_hit is None:
            return None
        delim = _find_top_level_if_delimiter(text, then_hit[2], {"elseif", "else"})
        if delim is None:
            return None
        branch = text[then_hit[2] : delim[1]].strip()
        if not branch:
            return None
        branches.append(branch)
        if delim[0] == "elseif":
            cur = delim[2]
            continue
        tail = text[delim[2] :].strip()
        if not tail:
            return None
        branches.append(tail)
        return branches


def _split_top_level_additive(text: str) -> list[tuple[int, str]]:
    """按顶层二元 + / - 拆分表达式为 [(sign, term), ...]（保留科学计数法与一元符号）。"""
    terms: list[tuple[int, str]] = []
    depth = 0
    cur_sign = 1
    start = 0
    idx = 0
    length = len(text)
    while idx < length:
        ch = text[idx]
        if ch in "([{":
            depth += 1
        elif ch in ")]}" and depth > 0:
            depth -= 1
        elif depth == 0 and ch in "+-":
            is_exp_sign = (
                idx > 0
                and text[idx - 1] in "eE"
                and bool(_EXP_NUM_PREFIX_RE.search(text[: idx - 1]))
            )
            if not is_exp_sign:
                before = text[start:idx].rstrip()
                if not before:
                    if ch == "-":
                        cur_sign = -cur_sign
                    start = idx + 1
                else:
                    prev_word_m = re.search(r"([A-Za-z_][A-Za-z0-9_]*)$", before)
                    is_unary_after_op = before[-1] in "+-*/^,<>=(" or (
                        prev_word_m is not None and prev_word_m.group(1) in _UNARY_PREV_WORDS
                    )
                    if not is_unary_after_op:
                        terms.append((cur_sign, before.strip()))
                        cur_sign = 1 if ch == "+" else -1
                        start = idx + 1
        idx += 1
    terms.append((cur_sign, text[start:].strip()))
    return terms


def _split_top_level_multiplicative(text: str) -> list[tuple[str, str]]:
    """按顶层 * / 拆分乘除因子为 [(op, factor), ...]。"""
    factors: list[tuple[str, str]] = []
    depth = 0
    cur_op = "*"
    start = 0
    for idx, ch in enumerate(text):
        if ch in "([{":
            depth += 1
        elif ch in ")]}" and depth > 0:
            depth -= 1
        elif depth == 0 and ch in "*/" and not (idx > 0 and text[idx - 1] == "."):
            factors.append((cur_op, text[start:idx].strip()))
            cur_op = ch
            start = idx + 1
    factors.append((cur_op, text[start:].strip()))
    return factors


def _eval_constant_number(
    expr: str,
    ai_rhs: dict[str, list[str]],
    seen: frozenset[str] = frozenset(),
) -> Decimal | None:
    """无 eval 折叠纯数值常量表达式（支持括弧、noEvent、Modelica.Constants.pi、局部常量变量、加减乘除）。"""
    text = _unwrap_noevent(expr)
    if not text:
        return None
    if text == "Modelica.Constants.pi":
        return Decimal("3.14159265358979323846")
    if _NUMBER_LITERAL_RE.fullmatch(text):
        try:
            return Decimal(text)
        except ArithmeticError:
            return None
    if _IDENT_WORD_RE.fullmatch(text) and text in ai_rhs and text not in seen:
        rhs_list = ai_rhs[text]
        if not rhs_list:
            return None
        vals = [_eval_constant_number(item, ai_rhs, seen | {text}) for item in rhs_list]
        if any(v is None for v in vals):
            return None
        first = vals[0]
        return first if all(v == first for v in vals) else None
    terms = _split_top_level_additive(text)
    if len(terms) >= 2 or (len(terms) == 1 and terms[0][1] != text):
        acc = Decimal(0)
        try:
            for sign, term in terms:
                val = _eval_constant_number(term, ai_rhs, seen)
                if val is None:
                    return None
                acc += Decimal(sign) * val
        except ArithmeticError:
            return None
        return acc
    factors = _split_top_level_multiplicative(text)
    if len(factors) >= 2:
        acc = Decimal(1)
        try:
            for op, factor in factors:
                val = _eval_constant_number(factor, ai_rhs, seen)
                if val is None:
                    return None
                if op == "*":
                    acc *= val
                else:
                    if val == 0:
                        return None
                    acc /= val
        except ArithmeticError:
            return None
        return acc
    return None


def _is_literal_zero(expr: str, ai_rhs: dict[str, list[str]], seen: frozenset[str] = frozenset()) -> bool:
    """判断控制表达式是否等价于恒定字面量 0（含 noEvent、elseif 链、加减零折叠、乘零与本地辅助变量）。"""
    text = _unwrap_noevent(expr)
    if not text:
        return False
    if _ZERO_LITERAL_RE.fullmatch(text):
        return True
    if _IDENT_WORD_RE.fullmatch(text) and text in ai_rhs and text not in seen:
        rhs_list = ai_rhs[text]
        return bool(rhs_list) and all(_is_literal_zero(item, ai_rhs, seen | {text}) for item in rhs_list)
    # 条件表达式 if <c1> then <e1> (elseif <ck> then <ek>)* else <en>
    if text.startswith("if") and len(text) > 2 and not (text[2].isalnum() or text[2] == "_"):
        branches = _extract_if_expr_branches(text)
        if branches is not None:
            return all(_is_literal_zero(branch, ai_rhs, seen) for branch in branches)
        return False
    # 加减常数折叠与全零项求和（如 1.0 - 1.0、0.0 + 0.0 * x）
    terms = _split_top_level_additive(text)
    if len(terms) == 1 and terms[0][1] != text:
        return _is_literal_zero(terms[0][1], ai_rhs, seen)
    if len(terms) >= 2:
        const_acc = Decimal(0)
        try:
            for sign, term in terms:
                if not term:
                    return False
                if _is_literal_zero(term, ai_rhs, seen):
                    continue
                cval = _eval_constant_number(term, ai_rhs, seen)
                if cval is None:
                    return False
                const_acc += Decimal(sign) * cval
        except ArithmeticError:
            return False
        return const_acc == 0
    # 乘零判断（如 0.0 * <expr>、<expr> * 0.0、(1.0 - 1.0) * x）
    factors = _split_top_level_multiplicative(text)
    if len(factors) >= 2 and all(f for _, f in factors):
        if any(op == "*" and _is_literal_zero(f, ai_rhs, seen) for op, f in factors):
            if not any(op == "/" and _is_literal_zero(f, ai_rhs, seen) for op, f in factors):
                return True
    return False


def _has_undeclared_t(masked_code: str, *, allow_for_loop_var: bool = False) -> bool:
    """检查已剥离注释与字符串字面量的代码片段中是否存在独立未声明标识符 `t`（跳过成员访问 `.t`）。"""
    if not masked_code or (allow_for_loop_var and _FOR_T_LOOP_RE.search(masked_code)):
        return False
    for match in _STANDALONE_T_RE.finditer(masked_code):
        idx = match.start() - 1
        while idx >= 0 and masked_code[idx].isspace():
            idx -= 1
        if idx >= 0 and masked_code[idx] == ".":
            continue
        return True
    return False


def _validate_gate_version(gate_version: str | None) -> str | None:
    if gate_version is None:
        return None
    if not isinstance(gate_version, str) or gate_version not in SUPPORTED_CONTROL_GATE_VERSIONS:
        raise ValueError(
            f"不支持的控制门禁版本：{gate_version!r}（当前仅支持：{', '.join(sorted(SUPPORTED_CONTROL_GATE_VERSIONS))}）。"
        )
    return gate_version


def _requirements_n_faces(requirements: dict) -> int:
    ta = requirements.get("terrain_arrays")
    if isinstance(ta, dict) and type(ta.get("nFaces")) is int:
        return int(ta["nFaces"])
    params = requirements.get("parameters")
    if isinstance(params, dict) and isinstance(params.get("nFaces"), (int, float)):
        return int(params["nFaces"])
    return 0


def _standalone_idents(expr: str) -> set[str]:
    """提取表达式中不以 '.' 开头的独立标识符集合。"""
    found: set[str] = set()
    for m in _IDENT_WORD_RE.finditer(expr):
        idx = m.start() - 1
        while idx >= 0 and expr[idx].isspace():
            idx -= 1
        if idx >= 0 and expr[idx] == ".":
            continue
        found.add(m.group(0))
    return found


def _extract_if_expr_parts(text: str) -> tuple[list[str], list[str]] | None:
    """提取条件表达式 if <c1> then <e1> (elseif <ck> then <ek>)* else <en> 的 (conds, branches)。"""
    conds: list[str] = []
    branches: list[str] = []
    cur = 2  # 跳过前导 "if"
    while True:
        then_hit = _find_top_level_if_delimiter(text, cur, {"then"})
        if then_hit is None:
            return None
        cond = text[cur : then_hit[1]].strip()
        if not cond:
            return None
        conds.append(cond)
        delim = _find_top_level_if_delimiter(text, then_hit[2], {"elseif", "else"})
        if delim is None:
            return None
        branch = text[then_hit[2] : delim[1]].strip()
        if not branch:
            return None
        branches.append(branch)
        if delim[0] == "elseif":
            cur = delim[2]
            continue
        tail = text[delim[2] :].strip()
        if not tail:
            return None
        branches.append(tail)
        return conds, branches


def _split_top_level_logical(text: str, keyword: str) -> list[str]:
    """在括号深度 0 且 if 深度 0 处按逻辑关键字（or / and）拆分表达式。"""
    parts: list[str] = []
    depth = 0
    if_depth = 0
    start = 0
    idx = 0
    length = len(text)
    while idx < length:
        ch = text[idx]
        if ch in "([{":
            depth += 1
            idx += 1
        elif ch in ")]}":
            if depth > 0:
                depth -= 1
            idx += 1
        elif depth == 0 and (ch.isalpha() or ch == "_"):
            m = _IDENT_WORD_RE.match(text, idx)
            assert m is not None
            word = m.group(0)
            if word == "if":
                if_depth += 1
            elif word == "else" and if_depth > 0:
                if_depth -= 1
            elif if_depth == 0 and word == keyword:
                parts.append(text[start:idx].strip())
                start = m.end()
            idx = m.end()
        else:
            idx += 1
    parts.append(text[start:].strip())
    return parts


def _find_top_level_comparison(text: str) -> tuple[int, int, str] | None:
    """在括号深度 0 且 if 深度 0 处查找首个关系比较运算符（<= >= <> == < >）。"""
    depth = 0
    if_depth = 0
    idx = 0
    length = len(text)
    while idx < length:
        ch = text[idx]
        if ch in "([{":
            depth += 1
            idx += 1
        elif ch in ")]}":
            if depth > 0:
                depth -= 1
            idx += 1
        elif depth == 0 and (ch.isalpha() or ch == "_"):
            m = _IDENT_WORD_RE.match(text, idx)
            assert m is not None
            word = m.group(0)
            if word == "if":
                if_depth += 1
            elif word == "else" and if_depth > 0:
                if_depth -= 1
            idx = m.end()
        elif depth == 0 and if_depth == 0:
            two = text[idx : idx + 2]
            if two in ("<=", ">=", "<>", "=="):
                return idx, idx + 2, two
            if ch in ("<", ">"):
                return idx, idx + 1, ch
            idx += 1
        else:
            idx += 1
    return None


def _iter_nested_group_elements(text: str) -> list[str]:
    """提取表达式顶层出现的 (...), [...], {...} 内的全部逗号分隔子表达式。"""
    elems: list[str] = []
    idx = 0
    length = len(text)
    while idx < length:
        ch = text[idx]
        if ch in "([{":
            end = _match_balanced(text, idx)
            if end is None:
                break
            inner = text[idx + 1 : end - 1].strip()
            if inner:
                for item, _, _ in _split_top_level(inner, 0, ","):
                    s = item.strip()
                    if s:
                        elems.append(s)
            idx = end
        else:
            idx += 1
    return elems


def _extract_comparisons(expr: str) -> list[tuple[str, str, str]]:
    """递归提取表达式中的全部关系比较三元组 (lhs, op, rhs)。"""
    results: list[tuple[str, str, str]] = []

    def _walk(raw: str) -> None:
        text = _unwrap_noevent(raw)
        if not text:
            return
        if text.startswith("if") and len(text) > 2 and not (text[2].isalnum() or text[2] == "_"):
            parts = _extract_if_expr_parts(text)
            if parts is not None:
                conds, branches = parts
                for c in conds:
                    _walk(c)
                for b in branches:
                    _walk(b)
                return
        or_parts = _split_top_level_logical(text, "or")
        if len(or_parts) > 1:
            for p in or_parts:
                _walk(p)
            return
        and_parts = _split_top_level_logical(text, "and")
        if len(and_parts) > 1:
            for p in and_parts:
                _walk(p)
            return
        not_m = re.match(r"^not\b(.*)$", text, re.S)
        if not_m:
            _walk(not_m.group(1))
            return
        cmp_hit = _find_top_level_comparison(text)
        if cmp_hit is not None:
            op_start, op_end, op = cmp_hit
            lhs = text[:op_start].strip()
            rhs = text[op_end:].strip()
            if lhs and rhs:
                results.append((lhs, op, rhs))
                _walk(lhs)
                _walk(rhs)
            return
        for elem in _iter_nested_group_elements(text):
            _walk(elem)

    _walk(expr)
    return results


def _eval_const_decimal(
    expr: str,
    ai_rhs: dict[str, list[str]],
    param_consts: dict[str, Decimal],
    dynamic_ai_vars: set[str],
    seen: frozenset[str] = frozenset(),
) -> Decimal | None:
    """无 eval 折叠常量数值（支持局部 constant/Real 常量与锁定参数）。"""
    text = _unwrap_noevent(expr)
    if not text:
        return None
    if text == "Modelica.Constants.pi":
        return Decimal("3.14159265358979323846")
    if _NUMBER_LITERAL_RE.fullmatch(text):
        try:
            return Decimal(text)
        except ArithmeticError:
            return None
    if _IDENT_WORD_RE.fullmatch(text):
        if text in param_consts:
            return param_consts[text]
        if text in ai_rhs and text not in dynamic_ai_vars and text not in seen:
            rhs_list = ai_rhs[text]
            if not rhs_list:
                return None
            vals = [_eval_const_decimal(item, ai_rhs, param_consts, dynamic_ai_vars, seen | {text}) for item in rhs_list]
            if any(v is None for v in vals):
                return None
            first = vals[0]
            return first if all(v == first for v in vals) else None
        return None
    terms = _split_top_level_additive(text)
    if len(terms) >= 2 or (len(terms) == 1 and terms[0][1] != text):
        acc = Decimal(0)
        try:
            for sign, term in terms:
                val = _eval_const_decimal(term, ai_rhs, param_consts, dynamic_ai_vars, seen)
                if val is None:
                    return None
                acc += Decimal(sign) * val
        except ArithmeticError:
            return None
        return acc
    factors = _split_top_level_multiplicative(text)
    if len(factors) >= 2:
        acc = Decimal(1)
        try:
            for op, factor in factors:
                val = _eval_const_decimal(factor, ai_rhs, param_consts, dynamic_ai_vars, seen)
                if val is None:
                    return None
                if op == "*":
                    acc *= val
                else:
                    if val == 0:
                        return None
                    acc /= val
        except ArithmeticError:
            return None
        return acc
    return None


def _eval_time_affine(
    expr: str,
    ai_rhs: dict[str, list[str]],
    param_consts: dict[str, Decimal],
    dynamic_ai_vars: set[str],
    seen: frozenset[str] = frozenset(),
) -> tuple[Decimal, Decimal] | None:
    """若表达式为仿射时间函数 a*time + b，返回 (a, b)；否则返回 None。"""
    text = _unwrap_noevent(expr)
    if not text:
        return None
    if text == "time":
        return Decimal(1), Decimal(0)
    if text == "Modelica.Constants.pi":
        return Decimal(0), Decimal("3.14159265358979323846")
    if _NUMBER_LITERAL_RE.fullmatch(text):
        try:
            return Decimal(0), Decimal(text)
        except ArithmeticError:
            return None
    if _IDENT_WORD_RE.fullmatch(text):
        if text in param_consts:
            return Decimal(0), param_consts[text]
        if text in ai_rhs and text not in dynamic_ai_vars and text not in seen:
            rhs_list = ai_rhs[text]
            if not rhs_list:
                return None
            vals = [_eval_time_affine(item, ai_rhs, param_consts, dynamic_ai_vars, seen | {text}) for item in rhs_list]
            if any(v is None for v in vals):
                return None
            first = vals[0]
            return first if all(v == first for v in vals) else None
        return None
    terms = _split_top_level_additive(text)
    if len(terms) >= 2 or (len(terms) == 1 and terms[0][1] != text):
        acc_a, acc_b = Decimal(0), Decimal(0)
        try:
            for sign, term in terms:
                sub = _eval_time_affine(term, ai_rhs, param_consts, dynamic_ai_vars, seen)
                if sub is None:
                    return None
                acc_a += Decimal(sign) * sub[0]
                acc_b += Decimal(sign) * sub[1]
        except ArithmeticError:
            return None
        return acc_a, acc_b
    factors = _split_top_level_multiplicative(text)
    if len(factors) >= 2:
        acc_a, acc_b = Decimal(0), Decimal(1)
        try:
            for op, factor in factors:
                sub = _eval_time_affine(factor, ai_rhs, param_consts, dynamic_ai_vars, seen)
                if sub is None:
                    return None
                fa, fb = sub
                if op == "*":
                    if acc_a != 0 and fa != 0:
                        return None
                    acc_a, acc_b = acc_a * fb + acc_b * fa, acc_b * fb
                else:
                    if fa != 0 or fb == 0:
                        return None
                    acc_a, acc_b = acc_a / fb, acc_b / fb
        except ArithmeticError:
            return None
        return acc_a, acc_b
    return None


def _check_open_loop_time_schedule(
    requirements: dict,
    ai_vars: set[str],
    ai_inline_assigned: set[str],
    ai_rhs: dict[str, list[str]],
    primitive_instances: dict[str, dict[str, Any]],
    eq_meta: dict[str, Any],
    issues: list[str],
    *,
    gate_version: str | None,
) -> None:
    """版本化反开环时间表与无物理 reinit 自由时钟静态门禁（gate_version=None 跳过，nFaces==0 豁免）。"""
    _validate_gate_version(gate_version)
    if gate_version is None:
        return
    if _requirements_n_faces(requirements) <= 0:
        return

    param_consts: dict[str, Decimal] = {}
    for pname, pval in (requirements.get("parameters") or {}).items():
        if isinstance(pval, (int, float)) and not isinstance(pval, bool) and math.isfinite(float(pval)):
            try:
                param_consts[pname] = Decimal(str(pval))
            except ArithmeticError:
                pass
    audit_totals = requirements.get("audit_totals")
    if isinstance(audit_totals, dict) and isinstance(audit_totals.get("bodyMass"), (int, float)):
        try:
            param_consts["totalVehicleMass"] = Decimal(str(audit_totals["bodyMass"]))
        except ArithmeticError:
            pass

    dynamic_ai_vars: set[str] = set(eq_meta.get("dynamic_ai_vars", ()))
    const_ai_vars: set[str] = set()
    time_affine: dict[str, tuple[Decimal, Decimal]] = {}
    for var in ai_vars - dynamic_ai_vars:
        aff = _eval_time_affine(var, ai_rhs, param_consts, dynamic_ai_vars)
        if aff is not None:
            if aff[0] == 0:
                const_ai_vars.add(var)
            else:
                time_affine[var] = aff

    time_tainted: set[str] = {"time"} | set(time_affine.keys())
    changed = True
    while changed:
        changed = False
        for var in ai_vars:
            if var in time_tainted:
                continue
            for rhs in ai_rhs.get(var, ()):
                if _standalone_idents(rhs) & time_tainted:
                    time_tainted.add(var)
                    changed = True
                    break

    def _expr_has_external_physical(expr: str, excluded_vars: set[str], seen: frozenset[str] = frozenset()) -> bool:
        # 任何非 Modelica. 的带点号成员访问（如 chassis.x / rear.contactNormal / cc.confirmed）均视为物理/原语传感信号
        for dm in re.finditer(r"(?<![A-Za-z0-9_.])([A-Za-z_][A-Za-z0-9_]*)\s*\.", expr):
            if dm.group(1) != "Modelica":
                return True
        for tok in _standalone_idents(expr):
            if (
                tok in _MODELICA_EXPR_KEYWORDS
                or tok == "time"
                or tok in excluded_vars
                or tok in param_consts
                or tok in const_ai_vars
                or tok in time_tainted
            ):
                continue
            if tok in ai_vars:
                if tok in dynamic_ai_vars:
                    return True
                if tok in seen:
                    continue
                rhs_list = ai_rhs.get(tok, ())
                if not rhs_list:
                    return True
                if any(_expr_has_external_physical(r, excluded_vars, seen | {tok}) for r in rhs_list):
                    return True
            else:
                # 锁定输出信号（如 rearMain_contactNormal / xBody / pitch 等）
                return True
        return False

    # 非线性纯时间派生变量（如 t_sq = time * time，排除合法短起步限幅 min/max）
    pure_time_nonlinear: set[str] = set()
    for var in time_tainted - {"time"} - set(time_affine.keys()) - dynamic_ai_vars:
        rhs_list = ai_rhs.get(var, ())
        if rhs_list and not any(_expr_has_external_physical(r, {var}) for r in rhs_list):
            if not all(re.search(r"\b(?:min|max)\s*\(", r) for r in rhs_list):
                pure_time_nonlinear.add(var)

    seen_issues: set[str] = set()

    def _emit(msg: str) -> None:
        if msg not in seen_issues:
            seen_issues.add(msg)
            issues.append(msg)

    # 汇总所有待核查表达式（方程区表达式 + 变量区行内绑定 + 原语参数表达式）
    all_checked_exprs: list[str] = list(eq_meta.get("all_exprs", ()))
    for var in ai_inline_assigned:
        all_checked_exprs.extend(ai_rhs.get(var, ()))
    for pinfo in primitive_instances.values():
        all_checked_exprs.extend(pinfo.get("params", {}).values())

    # Rule 4: when / elsewhen 条件直接或通过别名依赖 time
    for wcond in eq_meta.get("when_conditions", ()):
        if _standalone_idents(wcond) & time_tainted:
            _emit(
                f"反开环时间表门禁（{gate_version}）：禁止在 when/elsewhen 事件条件中使用 time 或 time 派生变量：{wcond[:80]}"
            )

    # Rule 5: 周期/时钟函数 sin/cos/tan/mod/rem/floor/ceil(...) 参数含 time 或其派生变量
    for expr in all_checked_exprs:
        for m in _PERIODIC_CLOCK_FUNC_RE.finditer(expr):
            open_idx = m.end() - 1
            close_idx = _match_balanced(expr, open_idx)
            if close_idx is None:
                continue
            arg = expr[open_idx + 1 : close_idx - 1]
            if _standalone_idents(arg) & time_tainted:
                _emit(
                    f"反开环时间表门禁（{gate_version}）：禁止在周期/时钟函数 {m.group(1)}(...) 中使用 time 或 time 派生变量：{m.group(1)}({arg.strip()[:60]})"
                )

    # Rule 1 & Rule 3: time（含别名与常量展开）比较阈值 <= 3.0 s、必须为常数、且全模型最多 1 个不同阈值
    direct_time_syms = {"time"} | set(time_affine.keys())
    time_thresholds: set[Decimal] = set()
    for expr in all_checked_exprs:
        for lhs, op, rhs in _extract_comparisons(expr):
            lhs_ids = _standalone_idents(lhs)
            rhs_ids = _standalone_idents(rhs)
            if (lhs_ids & direct_time_syms) or (rhs_ids & direct_time_syms):
                la = _eval_time_affine(lhs, ai_rhs, param_consts, dynamic_ai_vars)
                ra = _eval_time_affine(rhs, ai_rhs, param_consts, dynamic_ai_vars)
                if la is not None and ra is not None:
                    coef = la[0] - ra[0]
                    bias = la[1] - ra[1]
                    if coef != 0:
                        thresh = -bias / coef
                        if thresh == 0:
                            thresh = Decimal(0)
                        if thresh < Decimal(0) or thresh > _MAX_SOFT_START_S:
                            _emit(
                                f"反开环时间表门禁（{gate_version}）：禁止 time 比较阈值超出短起步软斜坡上限 3.0 s"
                                f"（检测到等效阈值 {thresh.normalize()} s：{lhs} {op} {rhs}）。"
                            )
                        else:
                            time_thresholds.add(thresh.normalize())
                else:
                    _emit(
                        f"反开环时间表门禁（{gate_version}）：time 比较必须使用 <= 3.0 s 的常数阈值，"
                        f"禁止非常数或非线性时间比较：{lhs} {op} {rhs}"
                    )
            elif (lhs_ids & pure_time_nonlinear) or (rhs_ids & pure_time_nonlinear):
                if not _expr_has_external_physical(lhs, pure_time_nonlinear) and not _expr_has_external_physical(rhs, pure_time_nonlinear):
                    _emit(
                        f"反开环时间表门禁（{gate_version}）：禁止对非线性 time 派生变量执行定时比较：{lhs} {op} {rhs}"
                    )

    if len(time_thresholds) > 1:
        sorted_ts = ", ".join(f"{t.normalize()} s" for t in sorted(time_thresholds))
        _emit(
            f"反开环时间表门禁（{gate_version}）：禁止多段定时切换（检测到 {len(time_thresholds)} 个不同 time 阈值：{sorted_ts}，最多允许 1 个 <= 3.0 s 的起步阈值）。"
        )

    # Rule 2: 延迟斜坡 (time - t0) / T（t0 > 3.0 或 t0 + T > 3.0）及 time / T（T > 3.0）
    def _walk_ramps(raw: str) -> None:
        text = _unwrap_noevent(raw)
        if not text:
            return
        if text.startswith("if") and len(text) > 2 and not (text[2].isalnum() or text[2] == "_"):
            parts = _extract_if_expr_parts(text)
            if parts is not None:
                conds, branches = parts
                for c in conds:
                    _walk_ramps(c)
                for b in branches:
                    _walk_ramps(b)
                return
        or_parts = _split_top_level_logical(text, "or")
        if len(or_parts) > 1:
            for p in or_parts:
                _walk_ramps(p)
            return
        and_parts = _split_top_level_logical(text, "and")
        if len(and_parts) > 1:
            for p in and_parts:
                _walk_ramps(p)
            return
        cmp_hit = _find_top_level_comparison(text)
        if cmp_hit is not None:
            _walk_ramps(text[: cmp_hit[0]])
            _walk_ramps(text[cmp_hit[1] :])
            return

        terms = _split_top_level_additive(text)
        if len(terms) >= 2:
            aff = _eval_time_affine(text, ai_rhs, param_consts, dynamic_ai_vars)
            if aff is not None and abs(aff[0]) == Decimal(1) and aff[1] != 0:
                t_zero = -aff[1] / aff[0]
                if t_zero > _MAX_SOFT_START_S:
                    _emit(
                        f"反开环时间表门禁（{gate_version}）：禁止延迟时间偏移 t0 = {t_zero.normalize()} s > 3.0 s：{text[:80]}"
                    )
            for _, term in terms:
                _walk_ramps(term)
            return

        factors = _split_top_level_multiplicative(text)
        if len(factors) >= 2:
            time_num_factors = [
                f for op, f in factors if op == "*" and (_standalone_idents(f) & direct_time_syms)
            ]
            div_factors = [f for op, f in factors if op == "/"]
            if len(time_num_factors) == 1 and div_factors:
                num_aff = _eval_time_affine(time_num_factors[0], ai_rhs, param_consts, dynamic_ai_vars)
                if num_aff is not None and num_aff[0] != 0:
                    den_prod = Decimal(1)
                    den_const_ok = True
                    for df in div_factors:
                        dv = _eval_const_decimal(df, ai_rhs, param_consts, dynamic_ai_vars)
                        if dv is None or dv == 0:
                            den_const_ok = False
                            break
                        den_prod *= dv
                    if not den_const_ok:
                        _emit(
                            f"反开环时间表门禁（{gate_version}）：时间斜坡除法必须使用常数分母：{text[:80]}"
                        )
                    else:
                        a, b = num_aff
                        t_zero = -b / a
                        duration = abs(den_prod / a)
                        if a * den_prod > 0:
                            if (
                                t_zero > _MAX_SOFT_START_S
                                or duration > _MAX_SOFT_START_S
                                or (t_zero + duration) > _MAX_SOFT_START_S
                            ):
                                _emit(
                                    f"反开环时间表门禁（{gate_version}）：禁止超长或延迟时间斜坡"
                                    f"（t0={t_zero.normalize()} s, T={duration.normalize()} s, t0+T={(t_zero + duration).normalize()} s > 3.0 s）：{text[:80]}"
                                )
                        else:
                            if t_zero > _MAX_SOFT_START_S or duration > _MAX_SOFT_START_S:
                                _emit(
                                    f"反开环时间表门禁（{gate_version}）：禁止超长或延迟时间斜坡"
                                    f"（t0={t_zero.normalize()} s, T={duration.normalize()} s > 3.0 s）：{text[:80]}"
                                )
            for _, factor in factors:
                _walk_ramps(factor)
            return

        for elem in _iter_nested_group_elements(text):
            _walk_ramps(elem)

    for expr in all_checked_exprs:
        _walk_ramps(expr)

    # Rule 6: 无物理事件 reinit 清零的自由运行恒速时钟
    der_assignments = eq_meta.get("der_assignments", ())
    if der_assignments:
        candidate_clocks: list[tuple[str, str, str]] = []
        clock_base_vars: set[str] = set()
        for target_norm, base_var, rhs, enclosing_if_conds in der_assignments:
            if any(_expr_has_external_physical(ic, {base_var}) for ic in enclosing_if_conds):
                continue
            rhs_clean = _unwrap_noevent(rhs)
            cval = _eval_const_decimal(rhs_clean, ai_rhs, param_consts, dynamic_ai_vars)
            is_clock_rhs = False
            if cval is not None:
                is_clock_rhs = (cval != 0)
            elif rhs_clean.startswith("if") and len(rhs_clean) > 2 and not (rhs_clean[2].isalnum() or rhs_clean[2] == "_"):
                parts = _extract_if_expr_parts(rhs_clean)
                if parts is not None:
                    conds, branches = parts
                    branch_vals = [_eval_const_decimal(b, ai_rhs, param_consts, dynamic_ai_vars) for b in branches]
                    if (
                        all(v is not None for v in branch_vals)
                        and any(v != 0 for v in branch_vals)
                        and not any(_expr_has_external_physical(c, {base_var}) for c in conds)
                    ):
                        is_clock_rhs = True
            if is_clock_rhs:
                candidate_clocks.append((target_norm, base_var, rhs))
                clock_base_vars.add(base_var)

        if candidate_clocks:
            physically_reinitialized: set[str] = set()
            for target_norm, base_var, reinit_rhs, when_cond in eq_meta.get("reinit_events", ()):
                if not when_cond:
                    continue
                if _standalone_idents(when_cond) & time_tainted:
                    continue
                if _standalone_idents(reinit_rhs) & time_tainted:
                    continue
                if _expr_has_external_physical(when_cond, clock_base_vars | {base_var}):
                    physically_reinitialized.add(target_norm)

            for target_norm, _, rhs in candidate_clocks:
                if target_norm not in physically_reinitialized:
                    _emit(
                        f"反开环时间表门禁（{gate_version}）：禁止无物理事件 reinit 清零的自由运行恒速时钟 "
                        f"`der({target_norm}) = {rhs}`（若为物理驻留计时器，须在独立于 time 的物理条件 when 块中执行 reinit({target_norm}, 0.0)）。"
                    )


def _find_unfiltered_contact_force(
    expr: str,
    ai_vars: set[str],
    ode_state_vars: set[str],
    ai_rhs: dict[str, list[str]],
    seen: frozenset[str] = frozenset(),
) -> tuple[str, str] | None:
    """沿纯代数 ai_vars 链（不穿透 ode_state_vars）检查表达式是否引用原始 contactNormal / contactUp。"""
    for m in _RAW_CONTACT_FORCE_MEMBER_RE.finditer(expr):
        obj, field = m.group(1), m.group(2)
        if obj != "Modelica":
            return f"{obj}.{field}", obj
    for tok in _standalone_idents(expr):
        if tok in ode_state_vars:
            continue
        if tok in ai_vars:
            if tok in seen:
                continue
            for rhs in ai_rhs.get(tok, ()):
                hit = _find_unfiltered_contact_force(rhs, ai_vars, ode_state_vars, ai_rhs, seen | {tok})
                if hit is not None:
                    return hit
        else:
            m = _RAW_CONTACT_FORCE_IDENT_RE.fullmatch(tok)
            if m:
                return tok, m.group(1)
    return None


def _analyze_vactual_expr(
    expr: str,
    ai_vars: set[str],
    ode_state_vars: set[str],
    ai_rhs: dict[str, list[str]],
    seen: frozenset[str] = frozenset(),
) -> tuple[str | None, bool]:
    """沿代数别名展开检查 TractionWheelDrive.vActual 是否引用 omegaCW 且缺少平动速度信号。"""
    omega_hit: str | None = None
    has_trans_vel = False

    om = _OMEGA_CW_MEMBER_RE.search(expr)
    if om and om.group(1) != "Modelica":
        omega_hit = f"{om.group(1)}.omegaCW"
    tm = _TRANS_VEL_MEMBER_RE.search(expr)
    if tm and tm.group(1) != "Modelica":
        has_trans_vel = True

    for tok in _standalone_idents(expr):
        if tok in ode_state_vars:
            continue
        if tok in ai_vars:
            if tok in seen:
                continue
            for rhs in ai_rhs.get(tok, ()):
                sub_omega, sub_trans = _analyze_vactual_expr(rhs, ai_vars, ode_state_vars, ai_rhs, seen | {tok})
                if omega_hit is None and sub_omega is not None:
                    omega_hit = sub_omega
                if sub_trans:
                    has_trans_vel = True
        else:
            if omega_hit is None and _OMEGA_CW_IDENT_RE.fullmatch(tok):
                omega_hit = tok
            if tok in ("vx", "vz") or tok.endswith("_vx") or tok.endswith("_vz"):
                has_trans_vel = True
    return omega_hit, has_trans_vel


def _check_traction_wheel_drive_inputs(
    primitive_instances: dict[str, dict[str, Any]],
    ai_vars: set[str],
    ai_rhs: dict[str, list[str]],
    eq_meta: dict[str, Any],
    issues: list[str],
) -> None:
    """拦截 TractionWheelDrive.fn 直连原始接触力（未过一阶 ODE 滤波）及 vActual 误接轮速 omegaCW。"""
    ode_state_vars: set[str] = {
        base_var
        for _, base_var, _, _ in eq_meta.get("der_assignments", ())
        if base_var in ai_vars and base_var != "time"
    }
    prim_input_rhs: dict[str, list[str]] = eq_meta.get("prim_input_rhs") or {}

    for inst_name, pinfo in sorted(primitive_instances.items()):
        if pinfo.get("block") != "TractionWheelDrive":
            continue

        fn_reported = False
        for rhs in prim_input_rhs.get(f"{inst_name}.fn", ()):
            hit = _find_unfiltered_contact_force(rhs, ai_vars, ode_state_vars, ai_rhs)
            if hit is not None and not fn_reported:
                raw_sig, wheel_prefix = hit
                filt_name = f"{wheel_prefix}FnFilt"
                issues.append(
                    f"控制原语 {inst_name}（TractionWheelDrive）的输入端口 {inst_name}.fn 严禁直接或经纯代数中间变量接入原始接触力信号 {raw_sig}"
                    "（V13Planar.contactObservation 在多接触片切换时存在函数内不连续跳变，直连代数驱动易诱发 DASSL 隐藏抖振与仿真超时）；"
                    f"请改用一阶低通状态变量滤波后再接入，例如：在 control_vars 声明 `Real {filt_name}(start=0.0, fixed=true);`，"
                    f"在 control_equations 写 `der({filt_name}) = ({wheel_prefix}.contactNormal - {filt_name}) / 0.05;` 且 `{inst_name}.fn = {filt_name};`"
                    "（时间常数建议 0.03~0.08 s；注：ContactConfirm.fn 仍可直接接 contactNormal）。"
                )
                fn_reported = True

        va_reported = False
        for rhs in prim_input_rhs.get(f"{inst_name}.vActual", ()):
            omega_hit, has_trans_vel = _analyze_vactual_expr(rhs, ai_vars, ode_state_vars, ai_rhs)
            if omega_hit is not None and not has_trans_vel and not va_reported:
                issues.append(
                    f"控制原语 {inst_name}（TractionWheelDrive）的输入端口 {inst_name}.vActual 错误引用了轮速 {omega_hit} 且未接入平动速度"
                    "（TractionWheelDrive 内部已用 omegaCW 与 vActual 计算滑移，vActual 接轮缘线速度会导致速度/滑移闭环失效）；"
                    f"请将 {inst_name}.vActual 改为平动速度（如 `vx`、`chassis.vx` 或 `<wheel>_vx` / `<wheel>.vx`）。"
                )
                va_reported = True


def _manifest_has_primitives(manifest: dict | None) -> bool:
    comp = manifest.get("component_manifest") if isinstance(manifest, dict) else None
    if not isinstance(comp, dict):
        return False
    libs = comp.get("libraries")
    return isinstance(libs, list) and any(
        isinstance(entry, dict) and entry.get("filename") == PRIMITIVES_LIBRARY_FILE
        for entry in libs
    )


def _manifest_gate_version(manifest: dict | None) -> str | None:
    comp = manifest.get("component_manifest") if isinstance(manifest, dict) else None
    if not isinstance(comp, dict):
        return None
    if "control_gate_version" not in comp:
        return None
    return comp["control_gate_version"]


def check_multibody_modelica(
    source: str,
    requirements: dict,
    model_name: str,
    *,
    allow_primitives: bool = False,
    gate_version: str | None = None,
) -> dict[str, Any]:
    """V13MultiBody 骨架零篡改门禁 + 控制区段安全性/原语白名单/版本化反开环时间表门禁。"""
    _validate_gate_version(gate_version)
    issues: list[str] = []
    verified: dict[str, Any] = {"model_name": model_name}

    if not isinstance(source, str) or not source.strip():
        return {"status": "FAIL", "issues": ["Modelica 源码为空。"], "verified": verified}
    if not isinstance(model_name, str) or not IDENTIFIER.fullmatch(model_name):
        return {"status": "FAIL", "issues": [f"无效的 Modelica 模型名：{model_name!r}"], "verified": verified}

    try:
        expected_skeleton = build_multibody_skeleton(requirements, model_name)
    except (ValueError, KeyError, TypeError) as exc:
        return {"status": "FAIL", "issues": [f"无法重建预期物理骨架：{exc}"], "verified": verified}

    try:
        s_part0, s_vars, s_part1, s_eqs, s_part2 = _split_skeleton_slots(source)
        e_part0, _, e_part1, _, e_part2 = _split_skeleton_slots(expected_skeleton)
    except ValueError as exc:
        return {"status": "FAIL", "issues": [f"物理骨架围栏不完整或被篡改：{exc}"], "verified": verified}

    # 1. 4 段锁定区及外层包装逐字零篡改校验
    tampered_sections: list[str] = []
    if s_part0 != e_part0:
        # 细化定位被改动的具体锁定段
        p_sep = f"  {FENCE_LOCKED_PARAMS_END}\n"
        if s_part0.split(p_sep, 1)[0] != e_part0.split(p_sep, 1)[0]:
            tampered_sections.append("模型头或 V13_LOCKED_PARAMS")
        if s_part0.split(p_sep, 1)[1:] != e_part0.split(p_sep, 1)[1:]:
            tampered_sections.append("V13_LOCKED_COMPONENTS")
    if s_part1 != e_part1:
        tampered_sections.append("equation 关键字或 V13_LOCKED_TOPOLOGY")
    if s_part2 != e_part2:
        tampered_sections.append("V13_LOCKED_FOOTER 或模型结束语句")
    if tampered_sections:
        issues.append("锁定物理骨架遭到篡改（须逐字保持一致）：" + "、".join(tampered_sections))
    verified["skeleton_locked_intact"] = not tampered_sections

    # 2. 解析并核查 AI 控制变量区与控制方程区
    iface = control_interface_summary(requirements)
    required_cmd_vars: list[str] = iface["required_cmd_vars"]
    driven_cmd_vars: list[str] = iface["driven_cmd_vars"]
    locked_symbols = _locked_symbol_set(requirements)

    control_vars = s_vars.strip("\n")
    control_equations = s_eqs.strip("\n")

    ai_vars, ai_inline_assigned, ai_rhs, primitive_instances = _parse_control_vars(
        control_vars, locked_symbols, issues, allow_primitives=allow_primitives
    )
    if control_vars.strip():
        _check_der_calls(_mask(control_vars), ai_vars, "控制变量区", issues)

    cmd_counts, cmd_rhs, prim_counts, prim_advance_modes, eq_meta = _parse_control_equations(
        control_equations,
        required_cmd_vars,
        ai_vars,
        ai_inline_assigned,
        ai_rhs,
        issues,
        primitive_instances=primitive_instances,
        allow_primitives=allow_primitives,
    )

    # 2b. 核对控制原语必填输入端口完整唯一赋值与右侧输出端口读取白名单
    if primitive_instances:
        for inst_name, pinfo in sorted(primitive_instances.items()):
            block_name = pinfo["block"]
            spec = _PRIMITIVE_SPECS[block_name]
            for port_name in sorted(spec["required_inputs"]):
                if port_name in spec["array_inputs"]:
                    expected_len = pinfo["n_stages"] - 1
                    vec_cnt = prim_counts[f"{inst_name}.{port_name}"]
                    elem_cnts = {k: prim_counts[f"{inst_name}.{port_name}[{k}]"] for k in range(1, expected_len + 1)}
                    modes = prim_advance_modes.get(inst_name, set())
                    used_vec = vec_cnt > 0 or ("vector" in modes)
                    used_elem = any(c > 0 for c in elem_cnts.values()) or ("element" in modes)
                    if used_vec and used_elem:
                        issues.append(
                            f"控制原语 {inst_name} 禁止混用向量写法 `{inst_name}.{port_name} = {{...}}` "
                            f"与逐元素写法 `{inst_name}.{port_name}[k] = ...`。"
                        )
                    elif used_vec:
                        if vec_cnt > 1:
                            issues.append(f"控制原语输入端口 {inst_name}.{port_name} 重复赋值（{vec_cnt} 次）。")
                    elif used_elem:
                        missing_idx = [k for k, c in elem_cnts.items() if c == 0]
                        dup_idx = [k for k, c in elem_cnts.items() if c > 1]
                        if missing_idx:
                            issues.append(
                                f"控制原语 {inst_name}.{port_name} 缺少索引赋值："
                                + "、".join(f"{inst_name}.{port_name}[{k}]" for k in missing_idx)
                            )
                        if dup_idx:
                            issues.append(
                                f"控制原语 {inst_name}.{port_name} 重复赋值："
                                + "、".join(f"{inst_name}.{port_name}[{k}]" for k in dup_idx)
                            )
                    else:
                        issues.append(
                            f"控制原语 {inst_name}（{block_name}）缺少必填输入端口赋值：{inst_name}.{port_name}"
                            f"（须赋值 {inst_name}.{port_name}[1..{expected_len}] 或 {inst_name}.{port_name} = {{...}}）。"
                        )
                else:
                    cnt = prim_counts[f"{inst_name}.{port_name}"]
                    if cnt == 0:
                        issues.append(f"控制原语 {inst_name}（{block_name}）缺少必填输入端口赋值：{inst_name}.{port_name}")
                    elif cnt > 1:
                        issues.append(f"控制原语 {inst_name}（{block_name}）必填输入端口重复赋值：{inst_name}.{port_name}（{cnt} 次）")

        seen_prim_rhs_msgs: set[str] = set()
        for expr in eq_meta["rhs_exprs"]:
            _check_primitive_rhs_access(expr, primitive_instances, "控制方程区", issues, seen_prim_rhs_msgs)
        for var in ai_inline_assigned:
            for rhs in ai_rhs.get(var, ()):
                _check_primitive_rhs_access(rhs, primitive_instances, "控制变量区", issues, seen_prim_rhs_msgs)
        for pinfo in primitive_instances.values():
            for pval in pinfo.get("params", {}).values():
                _check_primitive_rhs_access(pval, primitive_instances, "控制变量区", issues, seen_prim_rhs_msgs)

        if allow_primitives and gate_version is not None:
            _check_traction_wheel_drive_inputs(primitive_instances, ai_vars, ai_rhs, eq_meta, issues)

    if "t" not in ai_vars and "t" not in primitive_instances and "t" not in locked_symbols:
        if control_equations.strip() and _has_undeclared_t(_mask(control_equations), allow_for_loop_var=True):
            issues.append("控制方程中使用了未声明变量 `t`，请改为 Modelica 内置变量 `time`。")
        if (
            any(_has_undeclared_t(rhs) for var in ai_inline_assigned for rhs in ai_rhs.get(var, ()))
            or any(_has_undeclared_t(pval) for pinfo in primitive_instances.values() for pval in pinfo.get("params", {}).values())
        ):
            issues.append("控制变量区表达式中使用了未声明变量 `t`，请改为 Modelica 内置变量 `time`。")

    missing_cmds = [v for v in required_cmd_vars if cmd_counts[v] == 0]
    duplicate_cmds = [v for v in required_cmd_vars if cmd_counts[v] > 1]
    if missing_cmds:
        issues.append("控制方程区缺少必需的轮组/机构指令赋值：" + "、".join(missing_cmds))
    if duplicate_cmds:
        issues.append("控制方程区对指令变量重复赋值：" + "、".join(duplicate_cmds))

    if driven_cmd_vars and all(cmd_counts[v] >= 1 for v in driven_cmd_vars):
        if all(cmd_rhs.get(v) and all(_is_literal_zero(r, ai_rhs) for r in cmd_rhs[v]) for v in driven_cmd_vars):
            issues.append("控制方程区将全部主动轮驱动扭矩恒赋为字面量 0，车辆无有效驱动输入。")

    # 2c. 版本化反开环时间表与无物理 reinit 自由时钟静态门禁
    _check_open_loop_time_schedule(
        requirements,
        ai_vars,
        ai_inline_assigned,
        ai_rhs,
        primitive_instances,
        eq_meta,
        issues,
        gate_version=gate_version,
    )

    # 3. 复用 source_gate 拦截数组缺 each 修饰符
    missing_each = find_missing_each_modifiers(source)
    for item in missing_each:
        hint = f"each {item['attribute']}={item['value']}"
        if item["attribute"] in _ARRAY_VALUE_ATTRS:
            hint += f" 或数组写法 {item['attribute']}={{...}}"
        issues.append(
            f"Modelica 第 {item['line']} 行数组变量 {item['variable']} 的属性修饰 "
            f"{item['attribute']}={item['value']} 缺少 each（非数组标量赋值），请改为 {hint}。"
        )

    verified.update({
        "ai_control_vars": sorted(ai_vars),
        "required_cmd_vars": required_cmd_vars,
        "assigned_cmd_vars": sorted(v for v in required_cmd_vars if cmd_counts[v] == 1),
        "missing_each_modifiers": missing_each,
        "parameters_count": len(requirements["parameters"]),
        "outputs_count": len(requirements["outputs"]),
    })
    # 历史 2 库（allow_primitives=False 且 gate_version=None）保持 0 字段增量
    if allow_primitives:
        verified["control_primitives"] = {
            name: pinfo["block"] for name, pinfo in sorted(primitive_instances.items())
        }
    if gate_version is not None:
        verified["control_gate_version"] = gate_version
    return {"status": "FAIL" if issues else "PASS", "issues": issues, "verified": verified}


def check_multibody_sources(
    sysml_source: str,
    modelica_source: str,
    manifest: dict,
    candidate: dict | None,
    *,
    allow_primitives: bool | None = None,
    gate_version: Any = _UNSET,
) -> dict[str, Any]:
    """统一执行多体 Modelica 骨架/控制门禁与 SysML 骨架/连接/标量属性门禁。"""
    eff_allow_primitives = _manifest_has_primitives(manifest) if allow_primitives is None else bool(allow_primitives)
    eff_gate_version = _manifest_gate_version(manifest) if gate_version is _UNSET else gate_version
    mo_report = check_multibody_modelica(
        modelica_source,
        manifest,
        manifest["model_name"],
        allow_primitives=eff_allow_primitives,
        gate_version=eff_gate_version,
    )
    languages: dict[str, Any] = {"modelica": mo_report}
    if candidate is not None:
        sysml_report = check_source("sysml", sysml_source, manifest, candidate)
        conn_view = inspect_connections(sysml_source, candidate)
        if conn_view.conflicting_connections:
            msg = "SysML 连接定义存在冲突或不受支持的语法：" + "、".join(str(x) for x in conn_view.conflicting_connections)
            if msg not in sysml_report["issues"]:
                sysml_report["issues"].append(msg)
                sysml_report["status"] = "FAIL"
        languages["sysml"] = sysml_report
    return {
        "status": "PASS" if all(item["status"] == "PASS" for item in languages.values()) else "FAIL",
        "languages": languages,
    }


def _verify_multibody_probe_dir(probe_dir: Path, expected_shas: dict[str, str]) -> None:
    """当探针缓存目录实际存在时，核验其 14 项解析校验 PASS、双库/探针字节与同目录 CSV 自洽性。"""
    compile_json = inside(probe_dir / "compile.result.json", probe_dir)
    sim_json = inside(probe_dir / "simulate.result.json", probe_dir)
    if not (compile_json.is_file() and sim_json.is_file()):
        raise ValueError(f"多体探针缓存目录缺少编译或仿真回执：{probe_dir}")
    compiled = strict_json(compile_json.read_bytes())
    sim = strict_json(sim_json.read_bytes())
    if compiled.get("status") != "PASS" or sim.get("status") != "PASS":
        raise ValueError("多体探针缓存回执状态非 PASS。")
    for rec in (compiled, sim):
        if (
            rec.get("library_sha256") != expected_shas["V13MultiBody.mo"]
            or rec.get("probe_sha256") != expected_shas[MULTIBODY_PROBE_FILE]
        ):
            raise ValueError("多体探针缓存记录的库/探针摘要与当前 modules/ 不一致。")
        planar_recorded = rec.get("planar_library_sha256", rec.get("planar_sha256"))
        if planar_recorded != expected_shas["V13Planar.mo"]:
            raise ValueError("多体探针缓存记录的 V13Planar.mo 摘要与当前 modules/ 不一致。")
    checks = sim.get("checks")
    if (
        not isinstance(checks, dict)
        or len(checks) != 14
        or not all(isinstance(c, dict) and c.get("pass") for c in checks.values())
    ):
        raise ValueError("多体探针缓存的 14 项解析校验未全部通过。")
    for filename, expected_sha in expected_shas.items():
        cached_file = inside(probe_dir / filename, probe_dir)
        if not cached_file.is_file() or digest_file(cached_file) != expected_sha:
            raise ValueError(f"多体探针缓存文件 {filename} 缺失或摘要不符。")
    if compiled.get("executable") and compiled.get("executable_sha256"):
        exe_path = inside(compiled["executable"], probe_dir)
        if digest_file(exe_path) != compiled["executable_sha256"]:
            raise ValueError("多体探针缓存可执行文件摘要不符。")
    if not sim.get("csv_path") or not sim.get("csv_sha256"):
        raise ValueError("多体探针缓存缺少同目录 CSV 路径或摘要记录。")
    csv_path = inside(sim["csv_path"], probe_dir)
    if not csv_path.is_file() or digest_file(csv_path) != sim["csv_sha256"]:
        raise ValueError("多体探针缓存 CSV 文件摘要不符。")


def _verify_primitives_probe_dir(probe_dir: Path, expected_shas: dict[str, str]) -> None:
    """当控制原语探针缓存目录实际存在时，核验其编译/仿真回执 PASS、原语库/探针字节与同目录 CSV 自洽性。"""
    compile_json = inside(probe_dir / "compile.result.json", probe_dir)
    sim_json = inside(probe_dir / "simulate.result.json", probe_dir)
    if not (compile_json.is_file() and sim_json.is_file()):
        raise ValueError(f"控制原语探针缓存目录缺少编译或仿真回执：{probe_dir}")
    compiled = strict_json(compile_json.read_bytes())
    sim = strict_json(sim_json.read_bytes())
    if compiled.get("status") != "PASS" or sim.get("status") != "PASS":
        raise ValueError("控制原语探针缓存回执状态非 PASS。")
    for rec in (compiled, sim):
        if (
            rec.get("library_sha256") != expected_shas[PRIMITIVES_LIBRARY_FILE]
            or rec.get("probe_sha256") != expected_shas[PRIMITIVES_PROBE_FILE]
        ):
            raise ValueError("控制原语探针缓存记录的库/探针摘要与当前 modules/ 不一致。")
    checks = sim.get("checks")
    if (
        not isinstance(checks, dict)
        or not checks
        or not all(isinstance(c, dict) and c.get("pass") for c in checks.values())
    ):
        raise ValueError("控制原语探针缓存的解析校验未全部通过。")
    for filename in (PRIMITIVES_LIBRARY_FILE, PRIMITIVES_PROBE_FILE):
        cached_file = inside(probe_dir / filename, probe_dir)
        if not cached_file.is_file() or digest_file(cached_file) != expected_shas[filename]:
            raise ValueError(f"控制原语探针缓存文件 {filename} 缺失或摘要不符。")
    if compiled.get("executable") and compiled.get("executable_sha256"):
        exe_path = inside(compiled["executable"], probe_dir)
        if digest_file(exe_path) != compiled["executable_sha256"]:
            raise ValueError("控制原语探针缓存可执行文件摘要不符。")
    if not sim.get("csv_path") or not sim.get("csv_sha256"):
        raise ValueError("控制原语探针缓存缺少同目录 CSV 路径或摘要记录。")
    csv_path = inside(sim["csv_path"], probe_dir)
    if not csv_path.is_file() or digest_file(csv_path) != sim["csv_sha256"]:
        raise ValueError("控制原语探针缓存 CSV 文件摘要不符。")


def save_multibody_bundle(
    project: Path,
    design_id: str,
    requirements: dict,
    *,
    model_name: str,
    sysml_source: str | bytes,
    control_vars: str,
    control_equations: str,
    probe: dict,
    candidate: dict | None = None,
    request_action: str = "synthetic_local",
    raw_sha256: str | None = None,
    auto_repairs: list[dict] | None = None,
    parent_manifest_sha256: str | None = None,
    extra_manifest: dict | None = None,
    sysml_skeleton: str | bytes | None = None,
    check_sysml_syntax: bool = True,
    primitives_probe: dict | None = None,
    gate_version: str | None = None,
) -> tuple[Path, dict[str, Any], dict[str, Any]]:
    """确定性落盘 V13MultiBody 装配包至 双源码/装配-<manifest_sha>/（兼容 2 库与 3 库），返回 (目录, manifest, report)。"""
    project = Path(project)
    verify_audit_totals(requirements["audit_totals"], requirements["parameters"])

    planar_bytes = (MODULES / "V13Planar.mo").read_bytes()
    mb_bytes = (MODULES / "V13MultiBody.mo").read_bytes()
    probe_file_bytes = (MODULES / MULTIBODY_PROBE_FILE).read_bytes()
    planar_sha = digest(planar_bytes)
    mb_sha = digest(mb_bytes)
    probe_file_sha = digest(probe_file_bytes)

    if probe.get("planar_library_sha256") != planar_sha or probe.get("library_sha256") != mb_sha:
        raise ValueError("多体探针记录的双库摘要与 modules/ 当前文件不一致。")
    if probe.get("probe_sha256") != probe_file_sha:
        raise ValueError("多体探针记录的 V13MultiBodyProbe.mo 摘要与 modules/ 当前文件不一致。")

    prim_lib_bytes: bytes | None = None
    prim_lib_sha: str | None = None
    prim_probe_sha: str | None = None
    if primitives_probe is not None:
        effective_gate_version = _validate_gate_version(
            CONTROL_GATE_VERSION if gate_version is None else gate_version
        )
        prim_lib_bytes = (MODULES / PRIMITIVES_LIBRARY_FILE).read_bytes()
        prim_probe_bytes = (MODULES / PRIMITIVES_PROBE_FILE).read_bytes()
        prim_lib_sha = digest(prim_lib_bytes)
        prim_probe_sha = digest(prim_probe_bytes)
        if primitives_probe.get("library_sha256") != prim_lib_sha:
            raise ValueError("控制原语探针记录的 V13ControlPrimitives.mo 摘要与 modules/ 当前文件不一致。")
        if primitives_probe.get("probe_sha256") != prim_probe_sha:
            raise ValueError("控制原语探针记录的 V13ControlPrimitivesProbe.mo 摘要与 modules/ 当前文件不一致。")
    else:
        effective_gate_version = _validate_gate_version(gate_version)

    mo_skeleton_text = build_multibody_skeleton(requirements, model_name)
    mo_skeleton_bytes = mo_skeleton_text.encode("utf-8")
    modelica_text = splice_control_sections(mo_skeleton_text, control_vars, control_equations)
    modelica_bytes = modelica_text.encode("utf-8")

    if sysml_skeleton is not None:
        sysml_skeleton_bytes = sysml_skeleton.encode("utf-8") if isinstance(sysml_skeleton, str) else bytes(sysml_skeleton)
    else:
        skel_candidate = candidate if isinstance(candidate, dict) and isinstance(candidate.get("整车设计"), dict) else {}
        sysml_skeleton_bytes = build_sysml_skeleton(skel_candidate, requirements["parameters"]).encode("utf-8")

    raw_sysml_bytes = sysml_source.encode("utf-8") if isinstance(sysml_source, str) else bytes(sysml_source)
    eff_sysml_bytes, imp_map, imp_diff = sysml_import_artifacts(raw_sysml_bytes)

    libraries_entries = [
        {"filename": "V13Planar.mo", "sha256": planar_sha},
        {"filename": "V13MultiBody.mo", "sha256": mb_sha},
    ]
    if primitives_probe is not None and prim_lib_sha is not None:
        libraries_entries.append({"filename": PRIMITIVES_LIBRARY_FILE, "sha256": prim_lib_sha})

    comp_manifest: dict[str, Any] = {
        "library_kind": MULTIBODY_LIBRARY_KIND,
        "authority_mode": "shared_budget",
        "design_sha256": design_id,
        "libraries": libraries_entries,
        "library_sha256": mb_sha,
        "probe_sha256": probe_file_sha,
        "probe_csv_sha256": probe.get("csv_sha256", ""),
        "probe_dir": str(probe.get("probe_dir", "")),
        "skeleton_sha256": digest(sysml_skeleton_bytes),
        "modelica_skeleton_sha256": digest(mo_skeleton_bytes),
        "request_action": request_action,
        "auto_repairs": list(auto_repairs or []),
    }
    if raw_sha256 is not None:
        comp_manifest["raw_sha256"] = raw_sha256
    if primitives_probe is not None and prim_lib_sha is not None and prim_probe_sha is not None:
        comp_manifest["primitives_probe"] = {
            "library_sha256": prim_lib_sha,
            "probe_sha256": prim_probe_sha,
            "csv_sha256": primitives_probe.get("csv_sha256", ""),
            "probe_dir": str(primitives_probe.get("probe_dir", "")),
        }
    if effective_gate_version is not None:
        comp_manifest["control_gate_version"] = effective_gate_version

    manifest: dict[str, Any] = dict(
        requirements,
        design_sha256=design_id,
        model_name=model_name,
        modelica_sha256=digest(modelica_bytes),
        sysml_sha256=digest(eff_sysml_bytes),
        component_manifest=comp_manifest,
    )
    if parent_manifest_sha256 is not None:
        manifest["parent_manifest_sha256"] = parent_manifest_sha256
    if imp_map is not None:
        manifest["sysml_import_mapping"] = imp_map
    if extra_manifest:
        manifest.update(extra_manifest)

    report = check_multibody_sources(
        eff_sysml_bytes.decode("utf-8"),
        modelica_text,
        manifest,
        candidate,
        allow_primitives=(primitives_probe is not None),
        gate_version=effective_gate_version,
    )
    if check_sysml_syntax and "sysml" in report["languages"]:
        syntax_issues = _local_sysml_syntax_issues(eff_sysml_bytes.decode("utf-8"))
        if syntax_issues:
            report["languages"]["sysml"]["issues"].extend(syntax_issues)
            report["languages"]["sysml"]["status"] = "FAIL"
            report["status"] = "FAIL"

    checks_bytes = json_bytes(report)
    manifest["checks_sha256"] = digest(checks_bytes)
    manifest_bytes = json_bytes(manifest)

    root = inside(project / "双源码", project)
    root.mkdir(exist_ok=True)
    files: dict[str, bytes] = {
        "manifest.json": manifest_bytes,
        "model.mo": modelica_bytes,
        "model.sysml": eff_sysml_bytes,
        "V13Planar.mo": planar_bytes,
        "V13MultiBody.mo": mb_bytes,
        "SysML骨架.sysml": sysml_skeleton_bytes,
        "物理骨架.mo": mo_skeleton_bytes,
        "装配核查.json": checks_bytes,
    }
    if prim_lib_bytes is not None:
        files[PRIMITIVES_LIBRARY_FILE] = prim_lib_bytes
    if imp_map is not None and imp_diff is not None:
        files[ORIGINAL_SYSML] = raw_sysml_bytes
        files[SYSML_IMPORT_DIFF] = imp_diff

    bundle_dir = save_files(root, "装配", files, digest(manifest_bytes))
    return bundle_dir, manifest, report


def verified_multibody_bundle(
    project: Path,
    source_dir: Path,
    manifest: dict,
    candidate: dict | None = None,
    *,
    contents: dict[str, bytes] | None = None,
) -> tuple[None, dict[str, bytes]]:
    """核验 V13MultiBody 装配包完整性（2/3 库字节、骨架摘要、总量闭合、探针证据与版本化静态门禁）。"""
    del project  # 预留与 component_assembly.verified_bundle 对齐的签名
    directory = Path(source_dir)
    comp = manifest.get("component_manifest")
    if not isinstance(comp, dict) or comp.get("library_kind") != MULTIBODY_LIBRARY_KIND:
        raise ValueError("源码清单不是有效的 v13_multibody 多体装配包。")
    if manifest.get("mapping_schema") != MULTIBODY_SCHEMA:
        raise ValueError(f"多体装配包 mapping_schema 无效：{manifest.get('mapping_schema')!r}")

    # 1. 2 库或 3 库字节与 modules/ 及 manifest 1-to-1 对齐
    libraries_meta = comp.get("libraries")
    lib_filenames = (
        [entry.get("filename") if isinstance(entry, dict) else None for entry in libraries_meta]
        if isinstance(libraries_meta, list)
        else []
    )
    if lib_filenames == list(MULTIBODY_LIBRARIES):
        has_primitives = False
    elif lib_filenames == list(MULTIBODY_LIBRARIES_WITH_PRIMITIVES):
        has_primitives = True
    else:
        raise ValueError(
            "component_manifest.libraries 须按序包含 V13Planar.mo 与 V13MultiBody.mo"
            "（或 3 库模式下追加 V13ControlPrimitives.mo）。"
        )

    gate_version = _validate_gate_version(_manifest_gate_version(manifest))
    if has_primitives and gate_version is None:
        raise ValueError("3 库控制原语装配包缺少有效的 component_manifest.control_gate_version。")
    if not has_primitives and "primitives_probe" in comp:
        raise ValueError("2 库装配包不应包含 component_manifest.primitives_probe。")

    loaded_libs: dict[str, bytes] = {}
    expected_shas: dict[str, str] = {}
    for entry in libraries_meta:
        filename = entry["filename"]
        mod_bytes = (MODULES / filename).read_bytes()
        mod_sha = digest(mod_bytes)
        src_bytes = inside(directory / filename, directory).read_bytes()
        if digest(src_bytes) != mod_sha or entry.get("sha256") != mod_sha:
            raise ValueError(f"源码目录内的 {filename} 与 modules/ 或清单摘要不一致。")
        loaded_libs[filename] = src_bytes
        expected_shas[filename] = mod_sha

    if comp.get("library_sha256") != expected_shas["V13MultiBody.mo"]:
        raise ValueError("component_manifest.library_sha256 与 V13MultiBody.mo 摘要不一致。")

    # 2. 多体探针摘要对齐 modules/V13MultiBodyProbe.mo；若 probe_dir 或本机标准缓存存在则核验缓存完整性
    probe_file_sha = digest((MODULES / MULTIBODY_PROBE_FILE).read_bytes())
    if comp.get("probe_sha256") != probe_file_sha:
        raise ValueError("component_manifest.probe_sha256 与 modules/V13MultiBodyProbe.mo 不一致。")
    mb_probe_expected = {
        "V13Planar.mo": expected_shas["V13Planar.mo"],
        "V13MultiBody.mo": expected_shas["V13MultiBody.mo"],
        MULTIBODY_PROBE_FILE: probe_file_sha,
    }
    probe_dir_str = comp.get("probe_dir")
    probe_path = Path(probe_dir_str) if isinstance(probe_dir_str, str) and probe_dir_str.strip() else None
    if probe_path is not None and probe_path.is_dir():
        _verify_multibody_probe_dir(probe_path, mb_probe_expected)
    else:
        binding = sha256(
            (
                expected_shas["V13Planar.mo"]
                + expected_shas["V13MultiBody.mo"]
                + probe_file_sha
            ).encode("ascii")
        ).hexdigest()
        std_cache = _STANDARD_PROBE_CACHE_ROOT / ("multibody-probe-" + binding[:16])
        if std_cache.is_dir():
            _verify_multibody_probe_dir(std_cache, mb_probe_expected)

    # 2b. 3 库模式下核验控制原语探针摘要与缓存证据
    if has_primitives:
        prim_meta = comp.get("primitives_probe")
        if not isinstance(prim_meta, dict):
            raise ValueError("3 库装配包缺少 component_manifest.primitives_probe 核验记录。")
        prim_probe_file_sha = digest((MODULES / PRIMITIVES_PROBE_FILE).read_bytes())
        if prim_meta.get("library_sha256") != expected_shas[PRIMITIVES_LIBRARY_FILE]:
            raise ValueError("component_manifest.primitives_probe.library_sha256 与 V13ControlPrimitives.mo 不一致。")
        if prim_meta.get("probe_sha256") != prim_probe_file_sha:
            raise ValueError("component_manifest.primitives_probe.probe_sha256 与 modules/V13ControlPrimitivesProbe.mo 不一致。")
        prim_expected = {
            PRIMITIVES_LIBRARY_FILE: expected_shas[PRIMITIVES_LIBRARY_FILE],
            PRIMITIVES_PROBE_FILE: prim_probe_file_sha,
        }
        prim_dir_str = prim_meta.get("probe_dir")
        prim_probe_path = Path(prim_dir_str) if isinstance(prim_dir_str, str) and prim_dir_str.strip() else None
        if prim_probe_path is not None and prim_probe_path.is_dir():
            _verify_primitives_probe_dir(prim_probe_path, prim_expected)
        else:
            prim_binding = sha256(
                (expected_shas[PRIMITIVES_LIBRARY_FILE] + prim_probe_file_sha).encode("ascii")
            ).hexdigest()
            prim_std_cache = _STANDARD_PROBE_CACHE_ROOT / ("control-primitives-probe-" + prim_binding[:16])
            if prim_std_cache.is_dir():
                _verify_primitives_probe_dir(prim_std_cache, prim_expected)

    # 3. 核验 model.mo / model.sysml 与 manifest 摘要
    if contents is not None:
        mo_bytes = contents["modelica"]
        sysml_bytes = contents["sysml"]
    else:
        mo_bytes = inside(directory / "model.mo", directory).read_bytes()
        sysml_bytes = inside(directory / "model.sysml", directory).read_bytes()
    if digest(mo_bytes) != manifest.get("modelica_sha256") or digest(sysml_bytes) != manifest.get("sysml_sha256"):
        raise ValueError("model.mo 或 model.sysml 字节摘要与清单不一致。")

    # 4. 核验 audit_totals 闭合（<= 1e-9）与地形数组一致
    try:
        verify_audit_totals(manifest.get("audit_totals"), manifest.get("parameters"))
    except MultibodyMappingError as exc:
        raise ValueError(f"多体装配包总量审计未闭合：{exc}") from exc

    ta = manifest.get("terrain_arrays")
    if not isinstance(ta, dict):
        raise ValueError("多体装配包缺少 terrain_arrays。")
    faces = ta.get("faces")
    levels = ta.get("levels")
    n_faces = ta.get("nFaces")
    if (
        type(n_faces) is not int
        or n_faces < 0
        or not isinstance(faces, list)
        or not isinstance(levels, list)
        or len(faces) != n_faces
        or len(levels) != n_faces + 1
        or n_faces != manifest["parameters"].get("nFaces")
        or any(not finite(v) for v in (*faces, *levels))
        or any(faces[i] <= faces[i - 1] for i in range(1, len(faces)))
        or not same_number(levels[0], manifest["parameters"].get("terrainStartZ"))
        or not same_number(levels[-1], manifest["parameters"].get("terrainEndZ"))
        or not same_number(max(levels), manifest["parameters"].get("terrainPeakZ"))
    ):
        raise ValueError("多体装配包 terrain_arrays 与地形标量锚点不一致。")

    # 5. 核验 物理骨架.mo 与 SysML骨架.sysml 摘要及重建一致性
    saved_mo_skel = inside(directory / "物理骨架.mo", directory).read_bytes()
    rebuilt_mo_skel = build_multibody_skeleton(manifest, manifest["model_name"]).encode("utf-8")
    if saved_mo_skel != rebuilt_mo_skel or digest(saved_mo_skel) != comp.get("modelica_skeleton_sha256"):
        raise ValueError("物理骨架.mo 与确定性重建结果或清单摘要不符。")

    saved_sysml_skel = inside(directory / "SysML骨架.sysml", directory).read_bytes()
    if digest(saved_sysml_skel) != comp.get("skeleton_sha256"):
        raise ValueError("SysML骨架.sysml 摘要与清单 component_manifest.skeleton_sha256 不符。")
    if candidate is not None and isinstance(candidate.get("整车设计"), dict):
        expected_sysml_skel = build_sysml_skeleton(candidate, manifest["parameters"]).encode("utf-8")
        if saved_sysml_skel != expected_sysml_skel:
            raise ValueError("SysML骨架.sysml 与已确认设计的确定性重建结果不符。")

    # 6. 核验可选 SysML 导入修订回溯
    if "sysml_import_mapping" in manifest:
        original = inside(directory / ORIGINAL_SYSML, directory).read_bytes()
        eff, prov, diff = sysml_import_artifacts(original)
        if (
            prov is None
            or manifest["sysml_import_mapping"] != prov
            or eff != sysml_bytes
            or inside(directory / SYSML_IMPORT_DIFF, directory).read_bytes() != diff
        ):
            raise ValueError("SysML 导入修订、原件或逐行差异与本地重建结果不符。")

    # 7. 按清单声明的版本化门禁复跑多体静态与内容检查并核对 装配核查.json
    report = check_multibody_sources(
        sysml_bytes.decode("utf-8"),
        mo_bytes.decode("utf-8"),
        manifest,
        candidate,
        allow_primitives=has_primitives,
        gate_version=gate_version,
    )
    if report["status"] != "PASS":
        all_issues = [item for lang in report["languages"].values() for item in lang["issues"]]
        raise ValueError("多体装配内容未通过核查。" + " ".join(all_issues[:8]))
    saved = object_at(inside(directory / "装配核查.json", directory))
    if (
        saved.get("status") != "PASS"
        or saved.get("languages", {}).get("modelica") != report["languages"]["modelica"]
        or (candidate is not None and saved != report)
        or digest(json_bytes(saved)) != manifest.get("checks_sha256")
    ):
        raise ValueError("多体装配核查报告与同版源码核查不符。")

    return None, loaded_libs


def extract_control_reply(raw: bytes) -> tuple[str, str]:
    """从 Modelica 控制纠错回复解析 (control_vars, control_equations)（支持 JSON 与带围栏完整源码回退）。"""
    payload = strict_json(raw)
    choices = payload.get("choices") if isinstance(payload, dict) else None
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise ValueError("Modelica 控制区段纠错回复缺少有效的 choices[0] 结构。")
    choice = choices[0]
    finish_reason = choice.get("finish_reason")
    if finish_reason != "stop":
        raise ValueError(f"Modelica 控制区段纠错回复未完整结束（{finish_reason}）。")
    message = choice.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str) or not content.strip():
        raise ValueError(
            "Modelica 控制区段纠错回复正文为空（仅输出思考未输出 JSON 正文，finish=stop），请重试并要求模型直接输出严格合法的非空 JSON 对象。"
        )
    stripped = content.strip()
    fence = re.fullmatch(r"```(?:json|modelica)?[ \t]*\r?\n(.*?)\r?\n```", stripped, re.S | re.I)
    if fence and "```" not in fence[1]:
        stripped = fence[1].strip()
    if stripped.startswith("{"):
        parsed = strict_json(stripped)
        if not isinstance(parsed, dict) or not isinstance(parsed.get("control_equations"), str):
            raise ValueError("Modelica 控制纠错 JSON 缺少有效的 control_equations 字符串字段。")
        ctrl_vars = parsed.get("control_vars", "")
        if not isinstance(ctrl_vars, str):
            raise ValueError("Modelica 控制纠错 JSON 中 control_vars 须为字符串。")
        return ctrl_vars, parsed["control_equations"]
    return extract_control_sections(stripped)


def generate_multibody_assembled(
    project: Path,
    design_id: str,
    version: dict,
    requirements: dict,
    *,
    need: str | None = None,
    probe_info: dict | None = None,
    use_control_primitives: bool | None = None,
    primitives_probe_info: dict | None = None,
) -> int:
    """V13MultiBody 通用多体默认装配路径：探针缓存 + 锁定物理骨架 + AI 控制区段 + 自动打回闭环。"""
    project = Path(project)
    candidate = version["整车候选"]
    if need is None:
        snapshot_path = inside(project / "读表记录" / version["输入记录"] / "设计输入.json", project)
        need = strict_json(snapshot_path.read_bytes()).get("任务原文", "")

    if probe_info is not None:
        probe = dict(probe_info)
    else:
        if __package__:
            from .component_probe import ensure_multibody_probe
        else:
            from component_probe import ensure_multibody_probe
        probe = ensure_multibody_probe(project)

    planar_bytes = (MODULES / "V13Planar.mo").read_bytes()
    mb_bytes = (MODULES / "V13MultiBody.mo").read_bytes()
    if digest(planar_bytes) != probe.get("planar_library_sha256") or digest(mb_bytes) != probe.get("library_sha256"):
        raise ValueError("多体组件库与通过预验证的字节不符。")

    # 显式开关与向后兼容默认规则：
    # - 未传 use_control_primitives 且调用方仅传入 2 库 probe_info（如历史离线单测）时走 2 库 + gate_version=None 0 增量路径；
    # - 否则默认启用 3 库控制原语 + v13.2_gate_v1；
    # - 显式 use_control_primitives=False（--no-primitives）禁用原语，仍受 v13.2_gate_v1 门禁保护。
    if use_control_primitives is None:
        if probe_info is not None and primitives_probe_info is None:
            use_primitives = False
            effective_gate_version: str | None = None
        else:
            use_primitives = True
            effective_gate_version = CONTROL_GATE_VERSION
    elif use_control_primitives:
        use_primitives = True
        effective_gate_version = CONTROL_GATE_VERSION
    else:
        use_primitives = False
        effective_gate_version = CONTROL_GATE_VERSION

    prim_probe: dict | None = None
    if use_primitives:
        if primitives_probe_info is not None:
            prim_probe = dict(primitives_probe_info)
        else:
            if __package__:
                from . import control_primitives_probe
            else:
                import control_primitives_probe
            prim_probe = control_primitives_probe.ensure_primitives_probe(project)
        prim_lib_bytes = (MODULES / PRIMITIVES_LIBRARY_FILE).read_bytes()
        if digest(prim_lib_bytes) != prim_probe.get("library_sha256"):
            raise ValueError("控制原语库 V13ControlPrimitives.mo 与通过预验证的字节不符。")

    sysml_skeleton = build_sysml_skeleton(candidate, requirements["parameters"])
    mo_skeleton_preview = build_multibody_skeleton(requirements, MULTIBODY_MODEL_NAME)
    iface_summary = control_interface_summary(requirements)
    selected_model = project_model(project)

    user_payload = {
        "任务原文": need,
        "确认整车设计": candidate,
        "数值与观测": public_requirements(requirements),
        "planar_library_sha256": probe["planar_library_sha256"],
        "library_sha256": probe["library_sha256"],
        "SysML结构骨架": sysml_skeleton,
        "物理骨架预览": mo_skeleton_preview,
        "允许控制接口": iface_summary,
    }
    if prim_probe is not None:
        user_payload["primitives_library_sha256"] = prim_probe["library_sha256"]

    dual_system_prompt = multibody_system_prompt(
        MULTIBODY_DUAL_SYSTEM,
        include_primitives=use_primitives,
        gate_version=effective_gate_version,
    )
    repair_system_prompt = multibody_system_prompt(
        MULTIBODY_MODELICA_REPAIR_SYSTEM,
        include_primitives=use_primitives,
        gate_version=effective_gate_version,
    )

    messages = [
        {"role": "system", "content": dual_system_prompt},
        {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False, separators=(",", ":"))},
    ]
    body = {
        **streaming_settings(selected_model, max_tokens=_adaptive_max_output(project, selected_model, messages)),
        "response_format": {"type": "json_object"},
        "messages": messages,
    }

    # 同一确认设计的首次双源码生成动作若已存在则直接复用（区分 2 库 / 3 库摘要）
    expected_prim_sha = prim_probe["library_sha256"] if prim_probe is not None else None
    matches = []
    records_dir = project / "执行记录"
    if records_dir.is_dir():
        for slot in sorted(records_dir.glob("后续-[0-9][0-9]")):
            launch = object_at(slot / "启动.json")
            if launch.get("动作") != "双源码生成":
                continue
            original = (slot / "出站请求.json").read_bytes()
            if digest(original) != launch["请求SHA256"]:
                raise ValueError("首次源码生成的请求原文与登记摘要不一致。")
            sent = strict_json(strict_json(original)["messages"][-1]["content"])
            sent_req = sent.get("数值与观测", {})
            if (
                sent_req.get("design_sha256") == design_id
                and sent.get("library_sha256") == probe["library_sha256"]
                and sent.get("planar_library_sha256") == probe["planar_library_sha256"]
                and sent.get("primitives_library_sha256") == expected_prim_sha
            ):
                matches.append((slot, launch))
    if len(matches) > 1:
        raise ValueError("该设计有多份通用多体双源码生成登记，须先核对记录。")
    if matches:
        action, launch = matches[0]
        raw = read_response(action, launch["请求SHA256"])
    else:
        print(f"正在调用 {selected_model} 生成双源码（SysML 骨架 + V13MultiBody 锁定物理骨架与控制区段）...", flush=True)
        raw, action = request(project, version["输入记录"], version["请求SHA256"], "双源码生成", body)

    choice = strict_json(raw)["choices"][0]
    if choice.get("finish_reason") != "stop":
        raise ValueError(f"双源码回复未完整结束（{choice.get('finish_reason')}），原文见 {action}")
    raw_content = choice.get("message", {}).get("content")
    if not isinstance(raw_content, str) or not raw_content.strip():
        raise ValueError(f"双源码回复正文为空（仅输出思考未输出 JSON 正文，finish=stop），原文见 {action}")
    stripped_content = raw_content.strip()
    fence = re.fullmatch(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```", stripped_content, re.S | re.I)
    if fence and "```" not in fence[1]:
        stripped_content = fence[1].strip()
    sources = strict_json(stripped_content)
    if (
        not isinstance(sources, dict)
        or not isinstance(sources.get("model_name"), str)
        or not IDENTIFIER.fullmatch(sources["model_name"])
        or sources["model_name"] in RESERVED_IDS
        or sources["model_name"] in _EXTRA_RESERVED_NAMES
    ):
        raise ValueError(f"双源码回复的 model_name 无效，原文见 {action}")
    if (
        not isinstance(sources.get("sysml"), str)
        or not sources["sysml"].strip()
        or not isinstance(sources.get("control_vars"), str)
        or not isinstance(sources.get("control_equations"), str)
    ):
        raise ValueError(f"双源码回复缺少有效的 sysml / control_vars / control_equations 字符串，原文见 {action}")

    model_name = sources["model_name"]
    mo_skeleton = build_multibody_skeleton(requirements, model_name)
    raw_sysml = sources["sysml"].encode("utf-8")
    cur_ctrl_vars = sources["control_vars"]
    cur_ctrl_eqs = sources["control_equations"]
    repair_history: list[dict[str, Any]] = []

    def _evaluate(sysml_bytes_in: bytes, ctrl_vars_in: str, ctrl_eqs_in: str) -> dict[str, Any]:
        eff_sysml, _, _ = sysml_import_artifacts(sysml_bytes_in)
        try:
            eff_mo_text = splice_control_sections(mo_skeleton, ctrl_vars_in, ctrl_eqs_in)
            splice_err = None
        except ValueError as exc:
            eff_mo_text = mo_skeleton
            splice_err = str(exc)
        temp_manifest = dict(
            requirements,
            design_sha256=design_id,
            model_name=model_name,
            modelica_sha256=digest(eff_mo_text.encode("utf-8")),
            sysml_sha256=digest(eff_sysml),
        )
        rep = check_multibody_sources(
            eff_sysml.decode("utf-8"),
            eff_mo_text,
            temp_manifest,
            candidate,
            allow_primitives=use_primitives,
            gate_version=effective_gate_version,
        )
        if splice_err is not None:
            rep["languages"]["modelica"]["issues"].insert(0, f"控制区段拼接失败：{splice_err}")
            rep["languages"]["modelica"]["status"] = "FAIL"
            rep["status"] = "FAIL"
        syntax_issues = _local_sysml_syntax_issues(eff_sysml.decode("utf-8"))
        if syntax_issues:
            rep["languages"]["sysml"]["issues"].extend(syntax_issues)
            rep["languages"]["sysml"]["status"] = "FAIL"
            rep["status"] = "FAIL"
        return rep

    report = _evaluate(raw_sysml, cur_ctrl_vars, cur_ctrl_eqs)

    # 共享预算纠错额度内自动定向打回
    round_idx = 0
    while report["status"] != "PASS" and _can_auto_repair(project):
        round_idx += 1
        repaired_any = False

        if report["languages"]["sysml"]["status"] != "PASS" and _can_auto_repair(project):
            sysml_issues = list(report["languages"]["sysml"]["issues"])
            print(f"[自动打回 #{round_idx}] SysML 未通过检查（{len(sysml_issues)} 项），正在定向修正...", flush=True)
            eff_sysml_now, _, _ = sysml_import_artifacts(raw_sysml)
            fix_user = {
                "design_sha256": design_id,
                "round": round_idx,
                "任务原文": need,
                "确认整车设计": candidate,
                "数值与观测": public_requirements(requirements),
                "SysML结构骨架": sysml_skeleton,
                "上次失败SysML": eff_sysml_now.decode("utf-8"),
                "上次失败原因": sysml_issues,
            }
            fix_messages = [
                {"role": "system", "content": MULTIBODY_SYSML_REPAIR_SYSTEM},
                {"role": "user", "content": json.dumps(fix_user, ensure_ascii=False, separators=(",", ":"))},
            ]
            fix_body = {
                **streaming_settings(selected_model, max_tokens=_adaptive_max_output(project, selected_model, fix_messages)),
                "messages": fix_messages,
            }
            fix_raw, fix_slot = request(project, version["输入记录"], version["请求SHA256"], "SysML源码纠错", fix_body)
            raw_sysml = extract_source(fix_raw, "sysml")
            repair_history.append({
                "round": round_idx,
                "language": "sysml",
                "slot": fix_slot.name,
                "raw_sha256": digest(fix_raw),
                "issues_before": sysml_issues,
            })
            repaired_any = True

        if report["languages"]["modelica"]["status"] != "PASS" and _can_auto_repair(project):
            mo_issues = list(report["languages"]["modelica"]["issues"])
            print(f"[自动打回 #{round_idx}] Modelica 多体控制区段未通过检查（{len(mo_issues)} 项），正在定向修正...", flush=True)

            def _send_mo_repair(issues_payload: list[str]) -> tuple[bytes, Path]:
                fix_user = {
                    "design_sha256": design_id,
                    "round": round_idx,
                    "任务原文": need,
                    "确认整车设计": candidate,
                    "数值与观测": public_requirements(requirements),
                    "模型名": model_name,
                    "允许控制接口": iface_summary,
                    "物理骨架": mo_skeleton,
                    "上次失败control_vars": cur_ctrl_vars,
                    "上次失败control_equations": cur_ctrl_eqs,
                    "上次失败原因": issues_payload,
                }
                fix_messages = [
                    {"role": "system", "content": repair_system_prompt},
                    {"role": "user", "content": json.dumps(fix_user, ensure_ascii=False, separators=(",", ":"))},
                ]
                fix_body = {
                    **streaming_settings(selected_model, max_tokens=_adaptive_max_output(project, selected_model, fix_messages)),
                    "response_format": {"type": "json_object"},
                    "messages": fix_messages,
                }
                return request(project, version["输入记录"], version["请求SHA256"], "Modelica源码纠错", fix_body)

            fix_raw, fix_slot = _send_mo_repair(mo_issues)
            mo_format_failed = False
            try:
                cur_ctrl_vars, cur_ctrl_eqs = extract_control_reply(fix_raw)
                repair_history.append({
                    "round": round_idx,
                    "language": "modelica",
                    "slot": fix_slot.name,
                    "raw_sha256": digest(fix_raw),
                    "issues_before": mo_issues,
                })
                repaired_any = True
            except ValueError as exc:
                parse_err_msg = str(exc)
                print(f"[自动打回 #{round_idx}] Modelica 控制纠错回复格式解析失败：{parse_err_msg}", flush=True)
                repair_history.append({
                    "round": round_idx,
                    "language": "modelica",
                    "slot": fix_slot.name,
                    "raw_sha256": digest(fix_raw),
                    "issues_before": mo_issues,
                    "parse_error": parse_err_msg,
                })
                if _can_auto_repair(project):
                    print(f"[自动打回 #{round_idx}] 正在共享预算允许内自动定向重发一次格式纠错...", flush=True)
                    retry_issues = [
                        f"上一条回复正文为空或非合法 JSON，请直接输出完整合法 JSON 对象（含 control_vars 与 control_equations 字符串字段；解析原因：{parse_err_msg}）。",
                        *mo_issues,
                    ]
                    retry_raw, retry_slot = _send_mo_repair(retry_issues)
                    try:
                        cur_ctrl_vars, cur_ctrl_eqs = extract_control_reply(retry_raw)
                        repair_history.append({
                            "round": round_idx,
                            "language": "modelica",
                            "slot": retry_slot.name,
                            "raw_sha256": digest(retry_raw),
                            "issues_before": retry_issues,
                            "format_retry": True,
                        })
                        repaired_any = True
                    except ValueError as retry_exc:
                        retry_err_msg = str(retry_exc)
                        print(f"[自动打回 #{round_idx}] 自动格式重试仍解析失败：{retry_err_msg}", flush=True)
                        repair_history.append({
                            "round": round_idx,
                            "language": "modelica",
                            "slot": retry_slot.name,
                            "raw_sha256": digest(retry_raw),
                            "issues_before": retry_issues,
                            "format_retry": True,
                            "parse_error": retry_err_msg,
                        })
                        mo_format_failed = True
                else:
                    mo_format_failed = True

            if mo_format_failed:
                break

        if not repaired_any:
            break
        report = _evaluate(raw_sysml, cur_ctrl_vars, cur_ctrl_eqs)

    # 若拼接最终仍异常（例如控制区携带围栏标记），先置空回退以便安全落盘 FAIL 核查证据
    safe_vars, safe_eqs = cur_ctrl_vars, cur_ctrl_eqs
    try:
        splice_control_sections(mo_skeleton, safe_vars, safe_eqs)
    except ValueError:
        safe_vars, safe_eqs = "", ""

    bundle_dir, _, saved_report = save_multibody_bundle(
        project,
        design_id,
        requirements,
        model_name=model_name,
        sysml_source=raw_sysml,
        control_vars=safe_vars,
        control_equations=safe_eqs,
        probe=probe,
        candidate=candidate,
        request_action=action.name,
        raw_sha256=digest(raw),
        auto_repairs=repair_history,
        sysml_skeleton=sysml_skeleton,
        check_sysml_syntax=True,
        primitives_probe=prim_probe,
        gate_version=effective_gate_version,
    )
    print(f"通用多体整车装配 {saved_report['status']}　{bundle_dir}")
    print(f"确认设计：{design_id} | 自动纠错次数：{len(repair_history)}")
    if saved_report["status"] == "PASS":
        if __package__:
            from .v13_project_cli import cli_cmd
        else:
            from v13_project_cli import cli_cmd
        print(f'下一步：{cli_cmd()} parse "{project.name}"')
    else:
        print("未能通过多体源码核查，以下为具体缺项（已停止进入解析与仿真）：")
        for key, evidence in saved_report["languages"].items():
            for issue in evidence["issues"]:
                print(f"  [{key}] {issue}")
        print("本预算纠错额度已用尽（共享预算与首次请求绑定不可中途覆盖），请检查上述源码缺项或在新建项目时预留更宽裕的 --repairs 额度。")
    return int(saved_report["status"] != "PASS")
