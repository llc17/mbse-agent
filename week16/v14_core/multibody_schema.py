"""V13 M2 通用多体结构化入模参数模式、校验器与人类可读审阅渲染器（与 M1 modules/V13MultiBody.mo 1-to-1 对齐）。"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import json
import math
import re
from typing import Any, Sequence

STRUCTURED_KEYS = ("轮组", "机构", "地形")
CHASSIS_MOUNTS = frozenset({"车架", "chassis"})
MECHANISM_TYPES = ("直线伸缩", "转动摆臂")
CONTROL_MODES = ("位置伺服", "直驱")
TERRAIN_TYPES = ("纯上", "纯下", "双向对称", "双向非对称", "自定义折线", "平地")
WHEEL_ROLE_ALIASES = {
    "主轮": "main",
    "main": "main",
    "primary": "main",
    "辅助轮": "auxiliary",
    "鼻轮": "auxiliary",
    "auxiliary": "auxiliary",
    "aux": "auxiliary",
}

IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Modelica 关键字、内置基本类型与 V13MultiBody 顶层保留实例名
RESERVED_IDS = frozenset({
    "world", "chassis", "ledger", "time", "车架", "V13ControlPrimitives",
    "model", "parameter", "Real", "Integer", "Boolean", "String",
    "algorithm", "and", "annotation", "assert", "block", "break", "class",
    "connect", "connector", "constant", "constrainedby", "der", "discrete",
    "each", "else", "elseif", "elsewhen", "encapsulated", "end", "enumeration",
    "equation", "expandable", "extends", "external", "false", "final", "flow",
    "for", "function", "if", "import", "impure", "in", "initial", "inner",
    "input", "loop", "not", "operator", "or", "outer", "output", "package",
    "partial", "protected", "public", "pure", "record", "redeclare",
    "replaceable", "return", "stream", "then", "true", "type", "when", "while",
    "within",
})

# 与 modules/V13MultiBody.mo 冻结默认值严格一致
WHEEL_DEFAULTS = {
    "driven": True,
    "wheelMass": 1.0,
    "bearingDamping": 0.0,
    "initialRelOmega": 0.0,
}

PRISMATIC_DEFAULTS = {
    "axisX": 0.0,
    "axisZ": -1.0,
    "sInit": 0.0,
    "vInit": 0.0,
    "sliderMass": 1.5,
    "sliderInertia": 0.005,
    "sliderCmX": 0.0,
    "sliderCmZ": 0.0,
    "kp": 12.0,
    "kv": 3000.0,
    "jointDamping": 15.0,
    "stopStiffness": 6.0e5,
    "stopDamping": 1500.0,
}

REVOLUTE_DEFAULTS = {
    "armDz": 0.0,
    "phiInitDeg": 0.0,
    "wInit": 0.0,
    "armMass": 2.0,
    "armInertia": 0.015,
    "kp": 12.0,
    "kw": 200.0,
    "jointDamping": 0.8,
    "stopStiffness": 2.0e4,
    "stopDamping": 60.0,
}

SERVO_GAIN_POLICY_LEGACY = "legacy_fixed"
SERVO_GAIN_POLICY_RATED = "rated_v1"
SERVO_GAIN_POLICIES = frozenset({SERVO_GAIN_POLICY_LEGACY, SERVO_GAIN_POLICY_RATED})
SERVO_GAIN_HEADROOM = 1.25
PRISMATIC_MAX_AUTO_KV = 2.0e5
REVOLUTE_MAX_AUTO_KW = 2.0e3

MAX_WHEEL_BURY_RATIO = 0.20
MAX_MIN_CLEARANCE_M = 0.20
MIN_CHASSIS_NET_MASS_KG = 1e-4
MIN_CHASSIS_PITCH_INERTIA = 1e-6
MIN_REVOLUTE_ARM_LENGTH_M = 1e-6
ELEVATED_AUX_WHEEL_CLEARANCE_M = 0.02
AUX_WHEEL_NAME_RE = re.compile(r"(?:nose|aux|helper|caster|anti_?tip|鼻|辅助|防倾|导轮|支轮)", re.IGNORECASE)
NOSE_WHEEL_NAME_RE = re.compile(r"(?:nose|鼻)", re.IGNORECASE)

REDUNDANT_PLANAR_WHEEL_KEYS = frozenset({
    "axleXNose", "axleZNose",
    "axleXFront", "axleZFront",
    "axleXRear", "axleZRear",
    "radiusMain", "radiusNose",
    "wheelInertiaNose", "wheelInertiaMain", "wheelInertiaRear",
})

WHEEL_ALLOWED_KEYS = frozenset({
    "id", "名称", "挂载点", "dx", "dz", "radius", "wheelInertia",
    "driven", "torqueLimit", "wheelMass", "bearingDamping", "initialRelOmega",
    "contactK", "contactC", "frictionMu", "slipScale",
    "角色", "role",
    "部件编号", "每轮额定扭矩",
})

PRISMATIC_ALLOWED_KEYS = frozenset({
    "id", "名称", "类型", "挂载点", "dx", "dz", "控制模式", "动作策略",
    "sMin", "sMax", "maxForce", "maxSpeed",
    "axisX", "axisZ", "sInit", "vInit",
    "sliderMass", "mass", "sliderInertia", "sliderCmX", "sliderCmZ",
    "kp", "kv", "jointDamping", "stopStiffness", "stopDamping",
})

REVOLUTE_ALLOWED_KEYS = frozenset({
    "id", "名称", "类型", "挂载点", "dx", "dz", "控制模式", "动作策略",
    "armDx", "armDz", "phiMinDeg", "phiMaxDeg", "phiInitDeg", "wInit",
    "maxTorque", "maxOmega",
    "armMass", "mass", "armInertia", "armCmDx", "armCmDz",
    "kp", "kw", "jointDamping", "stopStiffness", "stopDamping",
})

TERRAIN_ALLOWED_KEYS_BY_TYPE = {
    "纯上": frozenset({"类型", "firstRiserX", "stepCount", "stepRise", "stepRun", "rises", "gaps"}),
    "纯下": frozenset({"类型", "firstDropX", "stepCount", "stepDrop", "stepRise", "stepRun", "drops", "gaps"}),
    "双向对称": frozenset({"类型", "firstRiserX", "landingRun", "stepCount", "stepRise", "stepRun", "rises", "gaps"}),
    "双向非对称": frozenset({"类型", "firstRiserX", "landingRun", "upRises", "upGaps", "downDrops", "downGaps"}),
    "自定义折线": frozenset({"类型", "faces", "levels"}),
    "平地": frozenset({"类型", "z"}),
}

_TYPO_SUGGESTIONS = {
    "wheel_mass": "wheelMass",
    "wheel_inertia": "wheelInertia",
    "torque_limit": "torqueLimit",
    "bearing_damping": "bearingDamping",
    "stiffness": "contactK",
    "damping": "contactC",
    "mu": "frictionMu",
    "slip_scale": "slipScale",
    "slideMass": "sliderMass",
    "slider_mass": "sliderMass",
    "slider_inertia": "sliderInertia",
    "arm_mass": "armMass",
    "arm_inertia": "armInertia",
    "phiInit": "phiInitDeg",
    "phiMin": "phiMinDeg",
    "phiMax": "phiMaxDeg",
    "phi_init": "phiInitDeg",
    "initialS": "sInit",
    "s_init": "sInit",
    "max_force": "maxForce",
    "max_speed": "maxSpeed",
    "max_torque": "maxTorque",
    "max_omega": "maxOmega",
    "startX": "firstRiserX（纯下用 firstDropX）",
    "topLanding": "landingRun",
    "stepDepth": "stepRun",
    "ascentRises": "rises 或 upRises",
    "descentDrops": "drops 或 downDrops",
    "ascentGaps": "gaps 或 upGaps",
    "descentGaps": "gaps 或 downGaps",
}

_STEP_COUNT_UNITS = frozenset({
    "级", "级/方向", "级/向", "级/每程", "级/单程", "级/程", "级/单向", "级/每方向", "级/段",
})
_LENGTH_SCALES = {
    "m": Decimal("1"),
    "cm": Decimal("0.01"),
    "mm": Decimal("0.001"),
}
_DIAMETER_TO_RADIUS_SCALES = {
    "m": Decimal("0.5"),
    "cm": Decimal("0.005"),
    "mm": Decimal("0.0005"),
}
_TORQUE_GROUP_SCALES = {
    "N·m/轮": Decimal("2"),
    "N·m/组": Decimal("1"),
}


def _is_finite_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _is_positive_int(value: Any) -> bool:
    return type(value) is int and value >= 1


def _is_nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def default_prismatic_kv(
    max_force: float,
    max_speed: float,
    *,
    policy: str = SERVO_GAIN_POLICY_RATED,
) -> float:
    """按版本化伺服增益策略计算 PrismaticActuator 省略 kv 时的默认速度环增益 (N·s/m)。"""
    base = float(PRISMATIC_DEFAULTS["kv"])
    if (
        policy != SERVO_GAIN_POLICY_RATED
        or not _is_finite_number(max_force)
        or not _is_finite_number(max_speed)
        or float(max_force) <= 0.0
        or float(max_speed) <= 0.0
    ):
        return base
    needed = SERVO_GAIN_HEADROOM * (float(max_force) / float(max_speed))
    return round(min(PRISMATIC_MAX_AUTO_KV, max(base, needed)), 4)


def default_revolute_kw(
    max_torque: float,
    max_omega: float,
    *,
    policy: str = SERVO_GAIN_POLICY_RATED,
) -> float:
    """按版本化伺服增益策略计算 RevoluteActuator 省略 kw 时的默认角速度环增益 (N·m·s/rad)。"""
    base = float(REVOLUTE_DEFAULTS["kw"])
    if (
        policy != SERVO_GAIN_POLICY_RATED
        or not _is_finite_number(max_torque)
        or not _is_finite_number(max_omega)
        or float(max_torque) <= 0.0
        or float(max_omega) <= 0.0
    ):
        return base
    needed = SERVO_GAIN_HEADROOM * (float(max_torque) / float(max_omega))
    return round(min(REVOLUTE_MAX_AUTO_KW, max(base, needed)), 4)


def _close_num(left: float | Decimal, right: float | Decimal) -> bool:
    return math.isclose(float(left), float(right), rel_tol=1e-6, abs_tol=1e-9)


def _fmt_num(value: float | int | Decimal, *, decimals: int = 4) -> str:
    num = float(value)
    if abs(num) < 10 ** (-(decimals + 2)):
        num = 0.0
    text = f"{num:.{decimals}f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


def _sheet_value(value: Any) -> Any:
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    return "空（null）" if value is None else value


def is_valid_identifier(value: Any) -> bool:
    """检查是否为合法且非保留字的 Modelica 标识符。"""
    return isinstance(value, str) and bool(IDENTIFIER_RE.fullmatch(value)) and value not in RESERVED_IDS


def _check_identifier(value: Any, path: str, missing: list[str]) -> str | None:
    if not isinstance(value, str) or not value.strip():
        missing.append(f"{path}.id缺失或须为非空字符串（匹配 ^[A-Za-z_][A-Za-z0-9_]*$；中文展示名请写入「名称」）")
        return None
    if value in RESERVED_IDS:
        missing.append(f"{path}.id（{value!r}）为保留字，不能用作元件标识；中文展示名请写入「名称」")
        return None
    if not IDENTIFIER_RE.fullmatch(value):
        missing.append(
            f"{path}.id（{value!r}）须为合法 Modelica 标识符（匹配 ^[A-Za-z_][A-Za-z0-9_]*$）；中文展示名请写入「名称」"
        )
        return None
    return value


def _check_number_field(
    obj: dict,
    key: str,
    path: str,
    missing: list[str],
    *,
    required: bool = False,
    kind: str = "finite",
    default: float | None = None,
) -> float | None:
    if key not in obj:
        if required:
            missing.append(f"{path}.{key}缺失（必填）")
            return None
        return default
    value = obj[key]
    if not _is_finite_number(value):
        missing.append(f"{path}.{key}须为有限数值（收到 {value!r}）")
        return None
    fval = float(value)
    if kind == "positive" and fval <= 0.0:
        missing.append(f"{path}.{key}须为正数（收到 {value!r}）")
        return None
    if kind == "nonnegative" and fval < 0.0:
        missing.append(f"{path}.{key}须为非负数（收到 {value!r}）")
        return None
    return fval


def _validate_positive_array(
    obj: dict,
    key: str,
    *,
    min_len: int = 1,
    exact_len: int | None = None,
) -> list[float]:
    if key not in obj:
        raise ValueError(f"地形.{key}缺失")
    raw = obj[key]
    if not isinstance(raw, list):
        raise ValueError(f"地形.{key}须为数值数组")
    if exact_len is not None and len(raw) != exact_len:
        raise ValueError(f"地形.{key}长度须为 {exact_len}（实际 {len(raw)}）")
    if len(raw) < min_len:
        raise ValueError(f"地形.{key}至少需要 {min_len} 项（实际 {len(raw)}）")
    out: list[float] = []
    for idx, item in enumerate(raw, 1):
        if not _is_finite_number(item) or float(item) <= 0.0:
            raise ValueError(f"地形.{key}[{idx}]须为正数（收到 {item!r}）")
        out.append(float(item))
    return out


def _validate_finite_array(obj: dict, key: str) -> list[float]:
    if key not in obj:
        raise ValueError(f"地形.{key}缺失")
    raw = obj[key]
    if not isinstance(raw, list):
        raise ValueError(f"地形.{key}须为数值数组")
    out: list[float] = []
    for idx, item in enumerate(raw, 1):
        if not _is_finite_number(item):
            raise ValueError(f"地形.{key}[{idx}]须为有限数值（收到 {item!r}）")
        out.append(float(item))
    return out


def _require_terrain_num(obj: dict, key: str, *, positive: bool = False) -> float:
    if key not in obj:
        raise ValueError(f"地形.{key}缺失")
    val = obj[key]
    if not _is_finite_number(val):
        raise ValueError(f"地形.{key}须为有限数值（收到 {val!r}）")
    fval = float(val)
    if positive and fval <= 0.0:
        raise ValueError(f"地形.{key}须为正数（收到 {val!r}）")
    return fval


def _require_terrain_step_count(obj: dict) -> int:
    if "stepCount" not in obj:
        raise ValueError("地形.stepCount缺失")
    val = obj["stepCount"]
    if not _is_positive_int(val):
        raise ValueError(f"地形.stepCount须为正整数（收到 {val!r}）")
    return val


def evaluate_terrain_profile(terrain: dict) -> dict[str, Any]:
    """解析 5 类通用楼梯/地形定义，返回与 M1 V13MultiBody / V13Planar 1-to-1 对齐的折线 faces/levels 与元信息。"""
    if not isinstance(terrain, dict):
        raise ValueError("地形须为对象")
    t_type = terrain.get("类型")
    if t_type not in TERRAIN_TYPES:
        allowed = "、".join(TERRAIN_TYPES)
        raise ValueError(f"地形.类型无效（收到 {t_type!r}，须为：{allowed}）")

    if t_type == "纯上":
        first_x = _require_terrain_num(terrain, "firstRiserX")
        if "rises" in terrain or "gaps" in terrain:
            rises = _validate_positive_array(terrain, "rises", min_len=1)
            gaps = _validate_positive_array(terrain, "gaps", min_len=0, exact_len=len(rises) - 1)
            if "stepCount" in terrain:
                sc = _require_terrain_step_count(terrain)
                if sc != len(rises):
                    raise ValueError(f"地形.stepCount（{sc}）与 rises 长度（{len(rises)}）不一致")
            faces = [first_x]
            for g in gaps:
                faces.append(faces[-1] + g)
            levels = [0.0]
            for r in rises:
                levels.append(levels[-1] + r)
            uniform_rise = rises[0] if all(_close_num(r, rises[0]) for r in rises) else None
            uniform_run = (
                gaps[0] if gaps and all(_close_num(g, gaps[0]) for g in gaps) else None
            )
            step_count = len(rises)
            is_uniform = False
        else:
            step_count = _require_terrain_step_count(terrain)
            step_rise = _require_terrain_num(terrain, "stepRise", positive=True)
            step_run = _require_terrain_num(terrain, "stepRun", positive=True)
            faces = [first_x + i * step_run for i in range(step_count)]
            levels = [i * step_rise for i in range(step_count + 1)]
            rises = [step_rise] * step_count
            gaps = [step_run] * (step_count - 1)
            uniform_rise = step_rise
            uniform_run = step_run
            is_uniform = True
        return {
            "type": t_type,
            "faces": faces,
            "levels": levels,
            "step_count": step_count,
            "up_count": step_count,
            "down_count": 0,
            "uniform_rise": uniform_rise,
            "uniform_run": uniform_run,
            "is_uniform": is_uniform,
            "rises": rises,
            "drops": None,
            "gaps": gaps,
            "first_riser_x": first_x,
            "first_drop_x": None,
            "landing_run": None,
            "down_entry_x": None,
            "start_z": levels[0],
            "end_z": levels[-1],
            "peak_z": max(levels),
            "min_z": min(levels),
        }

    if t_type == "纯下":
        first_drop_x = _require_terrain_num(terrain, "firstDropX")
        if "drops" in terrain or "gaps" in terrain:
            drops = _validate_positive_array(terrain, "drops", min_len=1)
            gaps = _validate_positive_array(terrain, "gaps", min_len=0, exact_len=len(drops) - 1)
            if "stepCount" in terrain:
                sc = _require_terrain_step_count(terrain)
                if sc != len(drops):
                    raise ValueError(f"地形.stepCount（{sc}）与 drops 长度（{len(drops)}）不一致")
            faces = [first_drop_x]
            for g in gaps:
                faces.append(faces[-1] + g)
            levels = [sum(drops)]
            for d in drops:
                levels.append(levels[-1] - d)
            levels[-1] = 0.0
            uniform_rise = drops[0] if all(_close_num(d, drops[0]) for d in drops) else None
            uniform_run = (
                gaps[0] if gaps and all(_close_num(g, gaps[0]) for g in gaps) else None
            )
            step_count = len(drops)
            is_uniform = False
        else:
            step_count = _require_terrain_step_count(terrain)
            step_run = _require_terrain_num(terrain, "stepRun", positive=True)
            has_drop = "stepDrop" in terrain
            has_rise = "stepRise" in terrain
            if not has_drop and not has_rise:
                raise ValueError("地形.stepDrop（或 stepRise）缺失")
            step_drop = _require_terrain_num(terrain, "stepDrop", positive=True) if has_drop else None
            step_rise = _require_terrain_num(terrain, "stepRise", positive=True) if has_rise else None
            if step_drop is not None and step_rise is not None and not _close_num(step_drop, step_rise):
                raise ValueError(f"地形.stepDrop（{step_drop}）与 stepRise（{step_rise}）不一致")
            drop_val = step_drop if step_drop is not None else step_rise
            assert drop_val is not None
            faces = [first_drop_x + i * step_run for i in range(step_count)]
            levels = [(step_count - i) * drop_val for i in range(step_count + 1)]
            levels[-1] = 0.0
            drops = [drop_val] * step_count
            gaps = [step_run] * (step_count - 1)
            uniform_rise = drop_val
            uniform_run = step_run
            is_uniform = True
        return {
            "type": t_type,
            "faces": faces,
            "levels": levels,
            "step_count": step_count,
            "up_count": 0,
            "down_count": step_count,
            "uniform_rise": uniform_rise,
            "uniform_run": uniform_run,
            "is_uniform": is_uniform,
            "rises": None,
            "drops": drops,
            "gaps": gaps,
            "first_riser_x": None,
            "first_drop_x": first_drop_x,
            "landing_run": None,
            "down_entry_x": first_drop_x,
            "start_z": levels[0],
            "end_z": levels[-1],
            "peak_z": max(levels),
            "min_z": min(levels),
        }

    if t_type == "双向对称":
        first_x = _require_terrain_num(terrain, "firstRiserX")
        landing_run = _require_terrain_num(terrain, "landingRun", positive=True)
        if "rises" in terrain or "gaps" in terrain:
            rises = _validate_positive_array(terrain, "rises", min_len=1)
            gaps = _validate_positive_array(terrain, "gaps", min_len=0, exact_len=len(rises) - 1)
            if "stepCount" in terrain:
                sc = _require_terrain_step_count(terrain)
                if sc != len(rises):
                    raise ValueError(f"地形.stepCount（{sc}）与 rises 长度（{len(rises)}）不一致")
            up_faces = [first_x]
            for g in gaps:
                up_faces.append(up_faces[-1] + g)
            down_entry_x = up_faces[-1] + landing_run
            n = len(rises)
            # 与 V13Planar.mirrorFaces / mirrorLevels 逐项一致
            down_faces = [down_entry_x + (up_faces[-1] - up_faces[n - 1 - i]) for i in range(n)]
            faces = up_faces + down_faces
            up_levels = [0.0]
            for r in rises:
                up_levels.append(up_levels[-1] + r)
            levels = up_levels + [up_levels[n - 1 - i] for i in range(n)]
            uniform_rise = rises[0] if all(_close_num(r, rises[0]) for r in rises) else None
            uniform_run = (
                gaps[0] if gaps and all(_close_num(g, gaps[0]) for g in gaps) else None
            )
            step_count = n
            is_uniform = False
        else:
            step_count = _require_terrain_step_count(terrain)
            step_rise = _require_terrain_num(terrain, "stepRise", positive=True)
            step_run = _require_terrain_num(terrain, "stepRun", positive=True)
            up_faces = [first_x + i * step_run for i in range(step_count)]
            down_entry_x = up_faces[-1] + landing_run
            down_faces = [down_entry_x + i * step_run for i in range(step_count)]
            faces = up_faces + down_faces
            levels = [i * step_rise for i in range(step_count + 1)] + [
                (step_count - 1 - i) * step_rise for i in range(step_count)
            ]
            rises = [step_rise] * step_count
            gaps = [step_run] * (step_count - 1)
            uniform_rise = step_rise
            uniform_run = step_run
            is_uniform = True
        return {
            "type": t_type,
            "faces": faces,
            "levels": levels,
            "step_count": step_count,
            "up_count": step_count,
            "down_count": step_count,
            "uniform_rise": uniform_rise,
            "uniform_run": uniform_run,
            "is_uniform": is_uniform,
            "rises": rises,
            "drops": list(reversed(rises)),
            "gaps": gaps,
            "first_riser_x": first_x,
            "first_drop_x": None,
            "landing_run": landing_run,
            "down_entry_x": down_entry_x,
            "start_z": levels[0],
            "end_z": levels[-1],
            "peak_z": max(levels),
            "min_z": min(levels),
        }

    if t_type == "双向非对称":
        first_x = _require_terrain_num(terrain, "firstRiserX")
        landing_run = _require_terrain_num(terrain, "landingRun", positive=True)
        up_rises = _validate_positive_array(terrain, "upRises", min_len=1)
        up_gaps = _validate_positive_array(terrain, "upGaps", min_len=0, exact_len=len(up_rises) - 1)
        down_drops = _validate_positive_array(terrain, "downDrops", min_len=1)
        down_gaps = _validate_positive_array(terrain, "downGaps", min_len=0, exact_len=len(down_drops) - 1)

        up_faces = [first_x]
        for g in up_gaps:
            up_faces.append(up_faces[-1] + g)
        down_entry_x = up_faces[-1] + landing_run
        down_faces = [down_entry_x]
        for g in down_gaps:
            down_faces.append(down_faces[-1] + g)
        faces = up_faces + down_faces

        levels = [0.0]
        for r in up_rises:
            levels.append(levels[-1] + r)
        for d in down_drops:
            levels.append(levels[-1] - d)
        if abs(levels[-1]) < 1e-12:
            levels[-1] = 0.0
        n_up, n_down = len(up_rises), len(down_drops)
        return {
            "type": t_type,
            "faces": faces,
            "levels": levels,
            "step_count": n_up if n_up == n_down else None,
            "up_count": n_up,
            "down_count": n_down,
            "uniform_rise": None,
            "uniform_run": None,
            "is_uniform": False,
            "rises": up_rises,
            "drops": down_drops,
            "gaps": up_gaps,
            "down_gaps": down_gaps,
            "first_riser_x": first_x,
            "first_drop_x": None,
            "landing_run": landing_run,
            "down_entry_x": down_entry_x,
            "start_z": levels[0],
            "end_z": levels[-1],
            "peak_z": max(levels),
            "min_z": min(levels),
        }

    if t_type == "平地":
        z_val = _require_terrain_num(terrain, "z") if "z" in terrain else 0.0
        return {
            "type": "平地",
            "faces": [],
            "levels": [z_val],
            "step_count": 0,
            "up_count": 0,
            "down_count": 0,
            "uniform_rise": None,
            "uniform_run": None,
            "is_uniform": False,
            "rises": None,
            "drops": None,
            "gaps": None,
            "first_riser_x": None,
            "first_drop_x": None,
            "landing_run": None,
            "down_entry_x": None,
            "start_z": z_val,
            "end_z": z_val,
            "peak_z": z_val,
            "min_z": z_val,
        }

    # 自定义折线
    faces = _validate_finite_array(terrain, "faces")
    levels = _validate_finite_array(terrain, "levels")
    if len(levels) != len(faces) + 1:
        raise ValueError(f"地形.levels长度（{len(levels)}）须等于 len(faces)+1（{len(faces) + 1}）")
    for idx in range(1, len(faces)):
        if faces[idx] <= faces[idx - 1]:
            raise ValueError(
                f"地形.faces须严格递增（第 {idx} 项 {faces[idx - 1]} 不小于第 {idx + 1} 项 {faces[idx]}）"
            )
    is_flat = len(faces) == 0
    return {
        "type": t_type,
        "faces": faces,
        "levels": levels,
        "step_count": 0 if is_flat else None,
        "up_count": 0 if is_flat else None,
        "down_count": 0 if is_flat else None,
        "uniform_rise": None,
        "uniform_run": None,
        "is_uniform": False,
        "rises": None,
        "drops": None,
        "gaps": None,
        "first_riser_x": faces[0] if faces else None,
        "first_drop_x": None,
        "landing_run": None,
        "down_entry_x": None,
        "start_z": levels[0],
        "end_z": levels[-1],
        "peak_z": max(levels),
        "min_z": min(levels),
    }


def normalize_wheel_role(value: Any) -> str | None:
    """将显式轮组角色规范化为 'main' 或 'auxiliary'；非合法枚举返回 None。"""
    if not isinstance(value, str):
        return None
    return WHEEL_ROLE_ALIASES.get(value.strip().lower(), WHEEL_ROLE_ALIASES.get(value.strip()))


def classify_auxiliary_wheel_ids(params: dict) -> set[str]:
    """识别结构化轮组中的辅助轮 id（与 M4 轨迹主/辅轮分责口径一致）。

    判定优先级：
    1. 显式 `角色`/`role`：`"main"` 归主轮，`"auxiliary"` 归辅助轮；
    2. 挂载于活动机构（非车架）的轮组：未显式标 `"main"` 时归辅助轮；
    3. 车架挂载轮组：若 id/名称命中鼻轮/辅助轮语义（nose/aux/鼻/辅助等），归辅助轮；
    4. 车架挂载轮组（排除显式辅助轮）超过 2 组时：底面相对最低着地轮高出 > 0.02 m 的高置轮归辅助轮。
    """
    raw_wheels = params.get("轮组")
    if not isinstance(raw_wheels, list) or not raw_wheels:
        return set()

    entries: list[dict[str, Any]] = []
    for w in raw_wheels:
        if not isinstance(w, dict):
            continue
        wid = w.get("id")
        if not isinstance(wid, str) or not wid:
            continue
        wname = str(w.get("名称") or wid).strip()
        mount_raw = w.get("挂载点")
        mount = "chassis" if mount_raw in CHASSIS_MOUNTS else (str(mount_raw) if isinstance(mount_raw, str) else "")
        explicit_role = normalize_wheel_role(w.get("角色") if w.get("角色") is not None else w.get("role"))
        dz = float(w["dz"]) if _is_finite_number(w.get("dz")) else None
        radius = float(w["radius"]) if _is_finite_number(w.get("radius")) and float(w["radius"]) > 0.0 else None
        entries.append({
            "id": wid,
            "name": wname,
            "mount": mount,
            "explicit_role": explicit_role,
            "dz": dz,
            "radius": radius,
        })

    aux_ids: set[str] = set()
    for e in entries:
        if e["explicit_role"] == "main":
            continue
        if e["explicit_role"] == "auxiliary":
            aux_ids.add(e["id"])
            continue
        if e["mount"] != "chassis":
            aux_ids.add(e["id"])
            continue
        if AUX_WHEEL_NAME_RE.search(f"{e['id']} {e['name']}"):
            aux_ids.add(e["id"])

    chassis_pool = [e for e in entries if e["mount"] == "chassis" and e["explicit_role"] != "auxiliary"]
    if len(chassis_pool) > 2:
        bottoms = {
            e["id"]: e["dz"] - e["radius"]
            for e in chassis_pool
            if e["dz"] is not None and e["radius"] is not None
        }
        if len(bottoms) == len(chassis_pool):
            min_bottom = min(bottoms.values())
            elevated = [
                e["id"]
                for e in chassis_pool
                if e["explicit_role"] != "main"
                and (bottoms[e["id"]] - min_bottom) > ELEVATED_AUX_WHEEL_CLEARANCE_M + 1e-9
            ]
            if elevated and len(elevated) < len(chassis_pool):
                aux_ids.update(elevated)

    return aux_ids


def is_explicit_flat_terrain(params: Any) -> bool:
    """判断入模数值参数是否通过「地形」块显式表达纯平地（nFaces == 0）。"""
    if not isinstance(params, dict) or "地形" not in params:
        return False
    try:
        profile = evaluate_terrain_profile(params["地形"])
    except ValueError:
        return False
    return len(profile["faces"]) == 0


SYSML_AUTHORITATIVE_TAG = "以 model.sysml 为准"


def is_sysml_authoritative_row(row: Any) -> bool:
    """判断字段清单行是否已被工作台修改并标记为「以 model.sysml 为准」（跳过与入模数值的数值比对）。"""
    if not isinstance(row, dict):
        return False
    if row.get("工作台已修改") is True:
        return True
    for key in ("数值基准", "覆盖标记", "依据与假设", "来源说明", "备注"):
        val = row.get(key)
        if isinstance(val, str) and SYSML_AUTHORITATIVE_TAG in val:
            return True
    return False


def table_step_count(field_map: dict | None) -> Decimal | None:
    """从字段清单提取「连续台阶数」的有限数值（若不存在、非数值或以 model.sysml 为准返回 None）。"""
    if not isinstance(field_map, dict):
        return None
    row = field_map.get("连续台阶数")
    if not isinstance(row, dict) or is_sysml_authoritative_row(row):
        return None
    raw_val = row.get("候选值")
    if not _is_finite_number(raw_val):
        raw_val = row.get("用户原值")
    if not _is_finite_number(raw_val):
        return None
    unit = row.get("单位")
    if isinstance(unit, str) and unit.strip():
        base_u = _parse_unit_base(unit)
        if base_u not in _STEP_COUNT_UNITS:
            return None
    try:
        return Decimal(str(raw_val))
    except InvalidOperation:
        return None


def _table_length_nominal_m(field_map: dict | None, field_name: str) -> Decimal | None:
    if not isinstance(field_map, dict):
        return None
    row = field_map.get(field_name)
    if (
        not isinstance(row, dict)
        or is_sysml_authoritative_row(row)
        or not _is_finite_number(row.get("候选值"))
        or not isinstance(row.get("单位"), str)
    ):
        return None
    base_u = _parse_unit_base(row["单位"])
    if base_u not in _LENGTH_SCALES:
        return None
    try:
        return Decimal(str(row["候选值"])) * _LENGTH_SCALES[base_u]
    except InvalidOperation:
        return None


def _in_closed_range(value: float | Decimal, seq: Sequence[float]) -> bool:
    if not seq:
        return False
    low = min(seq)
    high = max(seq)
    tol = 1e-6 * max(1.0, abs(low), abs(high)) + 1e-9
    v = float(value)
    return (low - tol) <= v <= (high + tol)


def terrain_variable_step_range(params: Any, key: str) -> tuple[float, float] | None:
    """当「地形」含非等阶变阶数组时，返回 stepRise 或 stepRun 对应的 [min, max] 区间；等阶或非变阶返回 None。"""
    if not isinstance(params, dict) or "地形" not in params or key not in ("stepRise", "stepRun"):
        return None
    try:
        profile = evaluate_terrain_profile(params["地形"])
    except ValueError:
        return None
    t_type = profile["type"]
    if key == "stepRise":
        if t_type in ("纯上", "纯下", "双向对称"):
            if profile["uniform_rise"] is not None:
                return None
            seq = profile["drops"] if t_type == "纯下" else profile["rises"]
        elif t_type == "双向非对称":
            seq = [*(profile.get("rises") or ()), *(profile.get("drops") or ())]
            if seq and all(_close_num(x, seq[0]) for x in seq):
                return None
        else:
            return None
    else:
        if t_type in ("纯上", "纯下", "双向对称"):
            if profile["uniform_run"] is not None:
                return None
            seq = profile.get("gaps") or []
        elif t_type == "双向非对称":
            seq = [*(profile.get("gaps") or ()), *(profile.get("down_gaps") or ())]
            if seq and all(_close_num(x, seq[0]) for x in seq):
                return None
        else:
            return None
    if not seq:
        return None
    return min(seq), max(seq)


def terrain_height_at(x: float, faces: Sequence[float], levels: Sequence[float]) -> float:
    """与 V13Planar.terrainHeight 完全等价的折线地形高程求值。"""
    if len(levels) != len(faces) + 1:
        raise ValueError(f"levels 长度（{len(levels)}）须等于 len(faces)+1（{len(faces) + 1}）")
    height = float(levels[0])
    for idx, face_x in enumerate(faces):
        if x >= face_x:
            height = float(levels[idx + 1])
        else:
            break
    return height


def _effective_wheel_mass(wheel: dict) -> tuple[float, bool]:
    raw = wheel.get("wheelMass")
    if _is_finite_number(raw) and float(raw) > 0.0:
        return float(raw), False
    return WHEEL_DEFAULTS["wheelMass"], True


def _effective_mech_mass(mech: dict) -> tuple[float, bool]:
    m_type = mech.get("类型")
    primary_key = "sliderMass" if m_type == "直线伸缩" else "armMass"
    default_mass = PRISMATIC_DEFAULTS["sliderMass"] if m_type == "直线伸缩" else REVOLUTE_DEFAULTS["armMass"]
    raw_primary = mech.get(primary_key)
    if _is_finite_number(raw_primary) and float(raw_primary) > 0.0:
        return float(raw_primary), False
    raw_alias = mech.get("mass")
    if _is_finite_number(raw_alias) and float(raw_alias) > 0.0:
        return float(raw_alias), False
    return default_mass, True


def compute_mass_breakdown(params: dict) -> dict[str, Any]:
    """按补漏 1 计算整车总重、轮组质量、活动机构质量与自动扣减后的车架净重。"""
    wheels = params.get("轮组") if isinstance(params.get("轮组"), list) else []
    mechs = params.get("机构") if isinstance(params.get("机构"), list) else []

    wheels_mass = 0.0
    mechs_mass = 0.0
    used_default = False
    wheel_masses: dict[str, float] = {}
    mech_masses: dict[str, float] = {}

    for idx, w in enumerate(wheels, 1):
        if not isinstance(w, dict):
            continue
        m_val, is_def = _effective_wheel_mass(w)
        wheels_mass += m_val
        used_default = used_default or is_def
        wid = w.get("id") if isinstance(w.get("id"), str) and w.get("id") else f"wheel_{idx}"
        wheel_masses[wid] = m_val

    for idx, m in enumerate(mechs, 1):
        if not isinstance(m, dict):
            continue
        m_val, is_def = _effective_mech_mass(m)
        mechs_mass += m_val
        used_default = used_default or is_def
        mid = m.get("id") if isinstance(m.get("id"), str) and m.get("id") else f"mech_{idx}"
        mech_masses[mid] = m_val

    subbody_mass = wheels_mass + mechs_mass
    raw_body = params.get("bodyMass")
    body_mass = float(raw_body) if _is_finite_number(raw_body) and float(raw_body) > 0.0 else None
    chassis_net_mass = (body_mass - subbody_mass) if body_mass is not None else None

    return {
        "body_mass": body_mass,
        "wheels_mass": wheels_mass,
        "mechanisms_mass": mechs_mass,
        "subbody_mass": subbody_mass,
        "chassis_net_mass": chassis_net_mass,
        "wheel_count": sum(1 for w in wheels if isinstance(w, dict)),
        "mechanism_count": sum(1 for m in mechs if isinstance(m, dict)),
        "uses_default_mass": used_default,
        "wheel_masses": wheel_masses,
        "mechanism_masses": mech_masses,
    }


def _resolve_initial_pitch_rad(params: dict) -> float:
    if _is_finite_number(params.get("initialPitchDeg")):
        return math.radians(float(params["initialPitchDeg"]))
    if _is_finite_number(params.get("initialPitch")):
        return float(params["initialPitch"])
    return 0.0


def _check_unknown_keys(
    obj: dict,
    allowed: frozenset[str],
    path: str,
    missing: list[str],
) -> None:
    """拦截未定义或拼写错误的结构化键名，避免静默回退为 M1 默认值。"""
    unknown = sorted(k for k in obj if k not in allowed)
    for key in unknown:
        hint = _TYPO_SUGGESTIONS.get(key)
        if hint:
            missing.append(f"{path}.{key} 为未定义键名（是否想写 {hint}？请使用冻结字段名，避免静默回退默认值）")
        else:
            missing.append(f"{path}.{key} 为未定义键名（请核对拼写与冻结字段清单）")


def _resolve_terrain_for_kinematics(params: dict) -> tuple[list[float], list[float]] | None:
    if "地形" in params:
        try:
            prof = evaluate_terrain_profile(params["地形"])
            return prof["faces"], prof["levels"]
        except ValueError:
            return None
    # 若省略地形块但给出了旧平铺楼梯标量（含 firstRiserX），按对应折线楼梯求高程，防止漏拦初态撞阶
    if (
        _is_finite_number(params.get("firstRiserX"))
        and _is_positive_int(params.get("stepCount"))
        and _is_finite_number(params.get("stepRise")) and float(params["stepRise"]) > 0.0
        and _is_finite_number(params.get("stepRun")) and float(params["stepRun"]) > 0.0
    ):
        first_x = float(params["firstRiserX"])
        n_steps = int(params["stepCount"])
        rise = float(params["stepRise"])
        run = float(params["stepRun"])
        landing = params.get("topLanding")
        if _is_finite_number(landing) and float(landing) > 0.0:
            prof = evaluate_terrain_profile({
                "类型": "双向对称",
                "firstRiserX": first_x,
                "landingRun": float(landing),
                "stepCount": n_steps,
                "stepRise": rise,
                "stepRun": run,
            })
        else:
            prof = evaluate_terrain_profile({
                "类型": "纯上",
                "firstRiserX": first_x,
                "stepCount": n_steps,
                "stepRise": rise,
                "stepRun": run,
            })
        return prof["faces"], prof["levels"]
    return [], [0.0]


def compute_chassis_mass_inertia(params: dict) -> dict[str, Any]:
    """计算 M1 Chassis2D 所需的车架净重、质心偏置补偿 (cmX, cmZ) 与扣除子体平行轴/机构自惯量后的车架净俯仰惯量。"""
    bd = compute_mass_breakdown(params)
    wheels = params.get("轮组") if isinstance(params.get("轮组"), list) else []
    mechs_raw = params.get("机构") if isinstance(params.get("机构"), list) else []

    mech_by_id: dict[str, dict] = {}
    for m in mechs_raw:
        if isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"] and m["id"] not in mech_by_id:
            mech_by_id[m["id"]] = m

    # 在 Chassis2D.frame_b 局部系（原点为期望整车初态质心，姿态角 0）中求解各机构与轮子质心位置
    mech_frame_cache: dict[str, tuple[float, float, float, float, float, float] | None] = {}

    def resolve_mech_local(
        mid: str, visiting: frozenset[str] = frozenset()
    ) -> tuple[float, float, float, float, float, float] | None:
        """返回 (pivot_x, pivot_z, joint_theta, tip_x, tip_z, tip_theta)。"""
        if mid in mech_frame_cache:
            return mech_frame_cache[mid]
        if mid in visiting or mid not in mech_by_id:
            return None
        mech = mech_by_id[mid]
        mount = mech.get("挂载点")
        if mount in CHASSIS_MOUNTS:
            if not (_is_finite_number(mech.get("dx")) and _is_finite_number(mech.get("dz"))):
                mech_frame_cache[mid] = None
                return None
            px, pz, ptheta = 0.0, 0.0, 0.0
            dx, dz = float(mech["dx"]), float(mech["dz"])
        elif isinstance(mount, str) and mount in mech_by_id:
            parent_pose = resolve_mech_local(mount, visiting | {mid})
            if parent_pose is None:
                mech_frame_cache[mid] = None
                return None
            _, _, _, px, pz, ptheta = parent_pose
            dx = float(mech["dx"]) if "dx" in mech and _is_finite_number(mech["dx"]) else (0.0 if "dx" not in mech else None)
            dz = float(mech["dz"]) if "dz" in mech and _is_finite_number(mech["dz"]) else (0.0 if "dz" not in mech else None)
            if dx is None or dz is None:
                mech_frame_cache[mid] = None
                return None
        else:
            mech_frame_cache[mid] = None
            return None

        ax, az = _transform_2d(px, pz, ptheta, dx, dz)
        m_type = mech.get("类型")
        if m_type == "直线伸缩":
            axis_x = float(mech["axisX"]) if "axisX" in mech and _is_finite_number(mech["axisX"]) else (
                PRISMATIC_DEFAULTS["axisX"] if "axisX" not in mech else None
            )
            axis_z = float(mech["axisZ"]) if "axisZ" in mech and _is_finite_number(mech["axisZ"]) else (
                PRISMATIC_DEFAULTS["axisZ"] if "axisZ" not in mech else None
            )
            s_init = float(mech["sInit"]) if "sInit" in mech and _is_finite_number(mech["sInit"]) else (
                PRISMATIC_DEFAULTS["sInit"] if "sInit" not in mech else None
            )
            if axis_x is None or axis_z is None or s_init is None:
                mech_frame_cache[mid] = None
                return None
            norm_sq = axis_x * axis_x + axis_z * axis_z
            if norm_sq <= 1e-12:
                mech_frame_cache[mid] = None
                return None
            norm = math.sqrt(norm_sq)
            tx, tz = _transform_2d(ax, az, ptheta, s_init * axis_x / norm, s_init * axis_z / norm)
            res = (ax, az, ptheta, tx, tz, ptheta)
            mech_frame_cache[mid] = res
            return res

        if m_type == "转动摆臂":
            if not _is_finite_number(mech.get("armDx")):
                mech_frame_cache[mid] = None
                return None
            arm_dx = float(mech["armDx"])
            arm_dz = float(mech["armDz"]) if "armDz" in mech and _is_finite_number(mech["armDz"]) else (
                REVOLUTE_DEFAULTS["armDz"] if "armDz" not in mech else None
            )
            phi_deg = float(mech["phiInitDeg"]) if "phiInitDeg" in mech and _is_finite_number(mech["phiInitDeg"]) else (
                REVOLUTE_DEFAULTS["phiInitDeg"] if "phiInitDeg" not in mech else None
            )
            if arm_dz is None or phi_deg is None:
                mech_frame_cache[mid] = None
                return None
            arm_theta = ptheta + math.radians(phi_deg)
            tx, tz = _transform_2d(ax, az, arm_theta, arm_dx, arm_dz)
            res = (ax, az, arm_theta, tx, tz, arm_theta)
            mech_frame_cache[mid] = res
            return res

        mech_frame_cache[mid] = None
        return None

    sum_mx = 0.0
    sum_mz = 0.0
    subbody_steiner = 0.0
    mech_self_inertia = 0.0
    wheel_spin_inertia = 0.0
    kinematics_complete = True

    for w in wheels:
        if not isinstance(w, dict):
            kinematics_complete = False
            continue
        mount = w.get("挂载点")
        if mount in CHASSIS_MOUNTS:
            if not (_is_finite_number(w.get("dx")) and _is_finite_number(w.get("dz"))):
                kinematics_complete = False
                continue
            wx, wz = float(w["dx"]), float(w["dz"])
        elif isinstance(mount, str) and mount in mech_by_id:
            parent_pose = resolve_mech_local(mount)
            if parent_pose is None:
                kinematics_complete = False
                continue
            _, _, _, px, pz, ptheta = parent_pose
            dx = float(w["dx"]) if "dx" in w and _is_finite_number(w["dx"]) else (0.0 if "dx" not in w else None)
            dz = float(w["dz"]) if "dz" in w and _is_finite_number(w["dz"]) else (0.0 if "dz" not in w else None)
            if dx is None or dz is None:
                kinematics_complete = False
                continue
            wx, wz = _transform_2d(px, pz, ptheta, dx, dz)
        else:
            kinematics_complete = False
            continue

        m_val, _ = _effective_wheel_mass(w)
        sum_mx += m_val * wx
        sum_mz += m_val * wz
        subbody_steiner += m_val * (wx * wx + wz * wz)
        wi = w.get("wheelInertia")
        if _is_finite_number(wi) and float(wi) > 0.0:
            wheel_spin_inertia += float(wi)
        else:
            kinematics_complete = False

    for m in mechs_raw:
        if not isinstance(m, dict):
            kinematics_complete = False
            continue
        mid = m.get("id")
        if not isinstance(mid, str) or mid not in mech_by_id:
            kinematics_complete = False
            continue
        pose = resolve_mech_local(mid)
        if pose is None:
            kinematics_complete = False
            continue
        piv_x, piv_z, joint_theta, tip_x, tip_z, tip_theta = pose
        m_val, _ = _effective_mech_mass(m)
        m_type = m.get("类型")
        if m_type == "直线伸缩":
            cm_lx = float(m["sliderCmX"]) if _is_finite_number(m.get("sliderCmX")) else PRISMATIC_DEFAULTS["sliderCmX"]
            cm_lz = float(m["sliderCmZ"]) if _is_finite_number(m.get("sliderCmZ")) else PRISMATIC_DEFAULTS["sliderCmZ"]
            cmx, cmz = _transform_2d(tip_x, tip_z, tip_theta, cm_lx, cm_lz)
            si = float(m["sliderInertia"]) if _is_finite_number(m.get("sliderInertia")) and float(m["sliderInertia"]) > 0.0 else PRISMATIC_DEFAULTS["sliderInertia"]
            mech_self_inertia += si
        else:
            arm_dx = float(m["armDx"])
            arm_dz = float(m["armDz"]) if _is_finite_number(m.get("armDz")) else REVOLUTE_DEFAULTS["armDz"]
            cm_lx = float(m["armCmDx"]) if _is_finite_number(m.get("armCmDx")) else 0.5 * arm_dx
            cm_lz = float(m["armCmDz"]) if _is_finite_number(m.get("armCmDz")) else 0.5 * arm_dz
            # V13MultiBody.RevoluteActuator 中 armBody 接在 joint.frame_b（转轴旋转后、armLink 之前）
            cmx, cmz = _transform_2d(piv_x, piv_z, joint_theta, cm_lx, cm_lz)
            ai = float(m["armInertia"]) if _is_finite_number(m.get("armInertia")) and float(m["armInertia"]) > 0.0 else REVOLUTE_DEFAULTS["armInertia"]
            mech_self_inertia += ai
        sum_mx += m_val * cmx
        sum_mz += m_val * cmz
        subbody_steiner += m_val * (cmx * cmx + cmz * cmz)

    out: dict[str, Any] = {
        **bd,
        "kinematics_complete": kinematics_complete,
        "chassis_cm_x": None,
        "chassis_cm_z": None,
        "uncompensated_cm_shift_x": None,
        "uncompensated_cm_shift_z": None,
        "inertia_basis": None,
        "target_pitch_inertia": None,
        "wheel_spin_inertia": wheel_spin_inertia if kinematics_complete else None,
        "subbody_steiner_inertia": subbody_steiner if kinematics_complete else None,
        "mechanism_self_inertia": mech_self_inertia if kinematics_complete else None,
        "chassis_cm_steiner_inertia": None,
        "chassis_net_pitch_inertia": None,
    }

    net_mass = bd["chassis_net_mass"]
    body_mass = bd["body_mass"]
    if not kinematics_complete or net_mass is None or body_mass is None or net_mass <= MIN_CHASSIS_NET_MASS_KG:
        return out

    cm_x = -sum_mx / net_mass
    cm_z = -sum_mz / net_mass
    cm_steiner = net_mass * (cm_x * cm_x + cm_z * cm_z)
    out.update({
        "chassis_cm_x": cm_x,
        "chassis_cm_z": cm_z,
        "uncompensated_cm_shift_x": sum_mx / body_mass,
        "uncompensated_cm_shift_z": sum_mz / body_mass,
        "chassis_cm_steiner_inertia": cm_steiner,
    })

    basis = params.get("俯仰惯量口径")
    has_locked = _is_finite_number(params.get("lockedPitchInertia")) and float(params["lockedPitchInertia"]) > 0.0
    has_pitch = _is_finite_number(params.get("pitchInertia")) and float(params["pitchInertia"]) > 0.0

    if has_locked:
        target_locked = float(params["lockedPitchInertia"])
        target_no_spin = target_locked - wheel_spin_inertia
        out["inertia_basis"] = "轮组锁定"
        out["target_pitch_inertia"] = target_locked
        out["chassis_net_pitch_inertia"] = target_no_spin - subbody_steiner - mech_self_inertia - cm_steiner
    elif has_pitch:
        pitch_val = float(params["pitchInertia"])
        if basis == "不含轮组自转":
            out["inertia_basis"] = "不含轮组自转"
            out["target_pitch_inertia"] = pitch_val
            out["chassis_net_pitch_inertia"] = pitch_val - subbody_steiner - mech_self_inertia - cm_steiner
        else:
            out["inertia_basis"] = "轮组锁定"
            out["target_pitch_inertia"] = pitch_val
            out["chassis_net_pitch_inertia"] = (
                pitch_val - wheel_spin_inertia - subbody_steiner - mech_self_inertia - cm_steiner
            )

    return out


def _transform_2d(x: float, z: float, theta: float, lx: float, lz: float) -> tuple[float, float]:
    """按 V13MultiBody 约定（+X 向前、+Z 向上、+theta 绕 -Y 抬头）把局部偏置 (lx, lz) 变换到世界系。"""
    c = math.cos(theta)
    s = math.sin(theta)
    return x + lx * c - lz * s, z + lx * s + lz * c


def compute_initial_wheel_kinematics(params: dict) -> dict[str, dict[str, Any]]:
    """按 V13MultiBody 精确 2D 串联正运动学计算 t=0 每组轮子的世界坐标与初始离地间隙。"""
    wheels = params.get("轮组")
    if not isinstance(wheels, list):
        return {}
    mechs_raw = params.get("机构") if isinstance(params.get("机构"), list) else []
    mech_by_id: dict[str, dict] = {}
    for m in mechs_raw:
        if isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"] and m["id"] not in mech_by_id:
            mech_by_id[m["id"]] = m

    x0 = float(params["initialBodyX"]) if _is_finite_number(params.get("initialBodyX")) else 0.0
    has_world_z = _is_finite_number(params.get("initialBodyZ"))
    z0 = float(params["initialBodyZ"]) if has_world_z else 0.0
    pitch0 = _resolve_initial_pitch_rad(params)
    terrain_pair = _resolve_terrain_for_kinematics(params) if has_world_z else None

    frame_cache: dict[str, tuple[float, float, float, list[str]] | None] = {}

    def resolve_mech_tip(mid: str, visiting: frozenset[str] = frozenset()) -> tuple[float, float, float, list[str]] | None:
        if mid in frame_cache:
            return frame_cache[mid]
        if mid in visiting or mid not in mech_by_id:
            return None
        mech = mech_by_id[mid]
        mount = mech.get("挂载点")
        if mount in CHASSIS_MOUNTS:
            px, pz, ptheta, chain = x0, z0, pitch0, []
            if not (_is_finite_number(mech.get("dx")) and _is_finite_number(mech.get("dz"))):
                frame_cache[mid] = None
                return None
            dx, dz = float(mech["dx"]), float(mech["dz"])
        elif isinstance(mount, str) and mount in mech_by_id:
            parent_pose = resolve_mech_tip(mount, visiting | {mid})
            if parent_pose is None:
                frame_cache[mid] = None
                return None
            px, pz, ptheta, chain = parent_pose
            dx = float(mech["dx"]) if "dx" in mech and _is_finite_number(mech["dx"]) else (0.0 if "dx" not in mech else None)
            dz = float(mech["dz"]) if "dz" in mech and _is_finite_number(mech["dz"]) else (0.0 if "dz" not in mech else None)
            if dx is None or dz is None:
                frame_cache[mid] = None
                return None
        else:
            frame_cache[mid] = None
            return None

        ax, az = _transform_2d(px, pz, ptheta, dx, dz)
        m_type = mech.get("类型")
        if m_type == "直线伸缩":
            axis_x = float(mech["axisX"]) if "axisX" in mech and _is_finite_number(mech["axisX"]) else (
                PRISMATIC_DEFAULTS["axisX"] if "axisX" not in mech else None
            )
            axis_z = float(mech["axisZ"]) if "axisZ" in mech and _is_finite_number(mech["axisZ"]) else (
                PRISMATIC_DEFAULTS["axisZ"] if "axisZ" not in mech else None
            )
            s_init = float(mech["sInit"]) if "sInit" in mech and _is_finite_number(mech["sInit"]) else (
                PRISMATIC_DEFAULTS["sInit"] if "sInit" not in mech else None
            )
            if axis_x is None or axis_z is None or s_init is None:
                frame_cache[mid] = None
                return None
            norm_sq = axis_x * axis_x + axis_z * axis_z
            if norm_sq <= 1e-12:
                frame_cache[mid] = None
                return None
            norm = math.sqrt(norm_sq)
            tx, tz = _transform_2d(ax, az, ptheta, s_init * axis_x / norm, s_init * axis_z / norm)
            res = (tx, tz, ptheta, [*chain, mid])
            frame_cache[mid] = res
            return res

        if m_type == "转动摆臂":
            if not _is_finite_number(mech.get("armDx")):
                frame_cache[mid] = None
                return None
            arm_dx = float(mech["armDx"])
            arm_dz = float(mech["armDz"]) if "armDz" in mech and _is_finite_number(mech["armDz"]) else (
                REVOLUTE_DEFAULTS["armDz"] if "armDz" not in mech else None
            )
            phi_deg = float(mech["phiInitDeg"]) if "phiInitDeg" in mech and _is_finite_number(mech["phiInitDeg"]) else (
                REVOLUTE_DEFAULTS["phiInitDeg"] if "phiInitDeg" not in mech else None
            )
            if arm_dz is None or phi_deg is None:
                frame_cache[mid] = None
                return None
            arm_theta = ptheta + math.radians(phi_deg)
            tx, tz = _transform_2d(ax, az, arm_theta, arm_dx, arm_dz)
            res = (tx, tz, arm_theta, [*chain, mid])
            frame_cache[mid] = res
            return res

        frame_cache[mid] = None
        return None

    result: dict[str, dict[str, Any]] = {}
    for w in wheels:
        if not isinstance(w, dict):
            continue
        wid = w.get("id")
        if not isinstance(wid, str) or not wid or wid in result:
            continue
        radius_raw = w.get("radius")
        if not (_is_finite_number(radius_raw) and float(radius_raw) > 0.0):
            continue
        radius = float(radius_raw)
        mount = w.get("挂载点")
        if mount in CHASSIS_MOUNTS:
            if not (_is_finite_number(w.get("dx")) and _is_finite_number(w.get("dz"))):
                continue
            px, pz, ptheta, chain = x0, z0, pitch0, []
            dx, dz = float(w["dx"]), float(w["dz"])
        elif isinstance(mount, str) and mount in mech_by_id:
            parent_pose = resolve_mech_tip(mount)
            if parent_pose is None:
                continue
            px, pz, ptheta, chain = parent_pose
            dx = float(w["dx"]) if "dx" in w and _is_finite_number(w["dx"]) else (0.0 if "dx" not in w else None)
            dz = float(w["dz"]) if "dz" in w and _is_finite_number(w["dz"]) else (0.0 if "dz" not in w else None)
            if dx is None or dz is None:
                continue
        else:
            continue

        wx, wz = _transform_2d(px, pz, ptheta, dx, dz)
        entry: dict[str, Any] = {
            "id": wid,
            "x": wx,
            "z": wz if has_world_z else None,
            "rel_x": wx - x0,
            "rel_z": wz - z0,
            "radius": radius,
            "z_bottom": (wz - radius) if has_world_z else None,
            "terrain_z": None,
            "clearance": None,
            "chain": chain,
        }
        if has_world_z and terrain_pair is not None:
            faces, levels = terrain_pair
            tz = terrain_height_at(wx, faces, levels)
            entry["terrain_z"] = tz
            entry["clearance"] = (wz - radius) - tz
        result[wid] = entry
    return result


def total_structured_wheel_inertia(params: dict) -> Decimal | None:
    """若入模数值参数含非空合法轮组列表，返回所有轮组 wheelInertia 之和（支持任意轮数）。"""
    wheels = params.get("轮组")
    if not isinstance(wheels, list) or not wheels:
        return None
    total = Decimal("0")
    for w in wheels:
        if not isinstance(w, dict):
            return None
        val = w.get("wheelInertia")
        if not (_is_finite_number(val) and float(val) > 0.0):
            return None
        try:
            total += Decimal(str(val))
        except InvalidOperation:
            return None
    return total


def _parse_unit_base(unit: str) -> str:
    """轻量剥离单位补充说明以与字段清单交叉核对。"""
    text = unit.strip().translate(str.maketrans({"⋅": "·", "∙": "·", "•": "·", "・": "·", "‧": "·"}))
    for sep in (" · ", "· ", " ·", "；", ";"):
        if sep in text:
            head = text.split(sep, 1)[0].strip()
            if head:
                text = head
    while True:
        matched = re.match(r"^(?P<head>.+?)\s*[（(][^（）()]*[）)]\s*$", text)
        if not matched:
            break
        text = matched["head"].strip()
    return text.removesuffix(" 或文字").strip()


def _detect_mechanism_cycles(mech_by_id: dict[str, dict], missing: list[str]) -> set[str]:
    """DFS 检测机构挂载拓扑中的自环与多节点环路，返回涉及环路的机构 id 集合。"""
    state: dict[str, int] = {}  # 0=未访, 1=访问中, 2=安全
    cyclic_nodes: set[str] = set()
    reported_cycles: set[frozenset[str]] = set()

    for start_id in mech_by_id:
        if state.get(start_id, 0) != 0:
            continue
        stack: list[str] = []
        pos_in_stack: dict[str, int] = {}
        cur: str | None = start_id
        while cur is not None and cur in mech_by_id:
            st = state.get(cur, 0)
            if st == 2:
                break
            if st == 1:
                idx = pos_in_stack[cur]
                cycle_nodes = stack[idx:]
                key = frozenset(cycle_nodes)
                cyclic_nodes.update(cycle_nodes)
                if key not in reported_cycles:
                    reported_cycles.add(key)
                    if len(cycle_nodes) == 1:
                        missing.append(f"入模数值参数.机构[{cur}].挂载点不能指向自身（存在自环）")
                    else:
                        loop_str = " -> ".join([*cycle_nodes, cur])
                        missing.append(f"入模数值参数.机构 挂载拓扑存在环路（{loop_str}）")
                break
            state[cur] = 1
            pos_in_stack[cur] = len(stack)
            stack.append(cur)
            parent = mech_by_id[cur].get("挂载点")
            cur = parent if isinstance(parent, str) and parent in mech_by_id else None
        for node in stack:
            state[node] = 2
    return cyclic_nodes


def _check_terrain_consistency(
    profile: dict[str, Any],
    params: dict,
    field_map: dict,
    valid_nums: dict[str, Decimal],
    missing: list[str],
) -> None:
    """补漏 4：防顶层旧标量与地形块双写打架，并核对地形与字段清单的一致性。"""
    t_type = profile["type"]

    # 1. 与顶层旧标量交叉核对
    if "stepCount" in valid_nums:
        sc_top = int(valid_nums["stepCount"])
        if profile["step_count"] is not None:
            if sc_top != profile["step_count"]:
                missing.append(
                    f"入模数值参数.stepCount（{sc_top}）与地形阶数（{profile['step_count']}）不一致"
                )
        elif t_type == "双向非对称":
            missing.append(
                f"入模数值参数.stepCount（{sc_top}）与双向非对称地形上下阶数（上 {profile['up_count']} / 下 {profile['down_count']}）冲突"
            )

    if "stepRise" in valid_nums and t_type in ("纯上", "纯下", "双向对称", "双向非对称"):
        rise_top = valid_nums["stepRise"]
        if t_type == "双向非对称":
            seq = [*(profile.get("rises") or ()), *(profile.get("drops") or ())]
        else:
            seq = profile["drops"] if t_type == "纯下" else profile["rises"]
        if profile["uniform_rise"] is not None:
            if not _close_num(rise_top, profile["uniform_rise"]):
                missing.append(
                    f"入模数值参数.stepRise（{params['stepRise']}）与地形级高/级降（{_fmt_num(profile['uniform_rise'])}）不一致"
                )
        elif seq:
            table_rise = _table_length_nominal_m(field_map, "台阶高度")
            matches_table = table_rise is not None and _close_num(rise_top, table_rise)
            if not (_in_closed_range(rise_top, seq) or matches_table):
                missing.append(
                    f"入模数值参数.stepRise（{params['stepRise']}）超出地形变阶级高/级降范围"
                    f"[{_fmt_num(min(seq))}, {_fmt_num(max(seq))}] m 且与表内标称值不一致"
                )

    if "stepRun" in valid_nums and t_type in ("纯上", "纯下", "双向对称", "双向非对称"):
        run_top = valid_nums["stepRun"]
        if t_type == "双向非对称":
            gaps = [*(profile.get("gaps") or ()), *(profile.get("down_gaps") or ())]
        else:
            gaps = profile.get("gaps") or []
        if profile["uniform_run"] is not None:
            if not _close_num(run_top, profile["uniform_run"]):
                missing.append(
                    f"入模数值参数.stepRun（{params['stepRun']}）与地形踏步深度（{_fmt_num(profile['uniform_run'])}）不一致"
                )
        elif gaps:
            table_run = _table_length_nominal_m(field_map, "踏步深度")
            matches_table = table_run is not None and _close_num(run_top, table_run)
            if not (_in_closed_range(run_top, gaps) or matches_table):
                missing.append(
                    f"入模数值参数.stepRun（{params['stepRun']}）超出地形踏步深度范围"
                    f"[{_fmt_num(min(gaps))}, {_fmt_num(max(gaps))}] m 且与表内标称值不一致"
                )

    if "firstRiserX" in valid_nums and profile["first_riser_x"] is not None:
        if not _close_num(valid_nums["firstRiserX"], profile["first_riser_x"]):
            missing.append(
                f"入模数值参数.firstRiserX（{params['firstRiserX']}）与地形起点（{_fmt_num(profile['first_riser_x'])}）不一致"
            )

    if "topLanding" in valid_nums and profile["landing_run"] is not None:
        if not _close_num(valid_nums["topLanding"], profile["landing_run"]):
            missing.append(
                f"入模数值参数.topLanding（{params['topLanding']}）与地形 landingRun（{_fmt_num(profile['landing_run'])}）不一致"
            )

    # 2. 与字段清单交叉核对（即使省略顶层旧标量也能拦住表内矛盾）
    if not field_map:
        return

    if profile["step_count"] is not None:
        row = field_map.get("连续台阶数")
        if (
            row
            and not is_sysml_authoritative_row(row)
            and _is_finite_number(row.get("候选值"))
            and isinstance(row.get("单位"), str)
        ):
            base_u = _parse_unit_base(row["单位"])
            if base_u in _STEP_COUNT_UNITS:
                expected = Decimal(str(row["候选值"]))
                if not _close_num(profile["step_count"], expected):
                    missing.append(
                        f"入模数值参数.地形阶数（{profile['step_count']}）与字段清单「连续台阶数」"
                        f"（{expected.normalize()}）不一致"
                    )

    if profile["uniform_rise"] is not None and t_type in ("纯上", "纯下", "双向对称"):
        row = field_map.get("台阶高度")
        if (
            row
            and not is_sysml_authoritative_row(row)
            and _is_finite_number(row.get("候选值"))
            and isinstance(row.get("单位"), str)
        ):
            base_u = _parse_unit_base(row["单位"])
            if base_u in _LENGTH_SCALES:
                expected_m = Decimal(str(row["候选值"])) * _LENGTH_SCALES[base_u]
                if not _close_num(profile["uniform_rise"], expected_m):
                    missing.append(
                        f"入模数值参数.地形级高（{_fmt_num(profile['uniform_rise'])} m）与字段清单「台阶高度」"
                        f"换算值（{expected_m.normalize()} m）不一致"
                    )

    if profile["uniform_run"] is not None and t_type in ("纯上", "纯下", "双向对称"):
        row = field_map.get("踏步深度")
        if (
            row
            and not is_sysml_authoritative_row(row)
            and _is_finite_number(row.get("候选值"))
            and isinstance(row.get("单位"), str)
        ):
            base_u = _parse_unit_base(row["单位"])
            if base_u in _LENGTH_SCALES:
                expected_m = Decimal(str(row["候选值"])) * _LENGTH_SCALES[base_u]
                if not _close_num(profile["uniform_run"], expected_m):
                    missing.append(
                        f"入模数值参数.地形踏步深度（{_fmt_num(profile['uniform_run'])} m）与字段清单「踏步深度」"
                        f"换算值（{expected_m.normalize()} m）不一致"
                    )


def validate_structured_model_params(
    params: dict,
    field_map: dict,
    valid_nums: dict[str, Decimal],
    missing: list[str],
    *,
    require_v14_wheel_fields: bool = False,
    design_parts: dict[str, int] | set[str] | None = None,
) -> None:
    """校验入模数值参数中的中文结构化块（轮组 / 机构 / 地形）及 5 项复审硬防护。"""
    if not any(key in params for key in STRUCTURED_KEYS):
        return

    # 初始俯仰若同时给弧度与角度须一致
    if "initialPitch" in valid_nums and "initialPitchDeg" in valid_nums:
        if not _close_num(float(valid_nums["initialPitch"]), math.radians(float(valid_nums["initialPitchDeg"]))):
            missing.append("入模数值参数.initialPitch与initialPitchDeg换算不一致")

    global_ids: dict[str, str] = {}
    mech_by_id: dict[str, dict] = {}
    wheel_ids: set[str] = set()
    valid_wheels_count = 0

    # --- 1. 校验「机构」（先收集所有合法机构 id 以供串联与轮组挂载检查） ---
    raw_mechs = params.get("机构")
    mech_items: list[tuple[int, dict, str | None]] = []
    if "机构" in params:
        if not isinstance(raw_mechs, list):
            missing.append("入模数值参数.机构须为数组")
        else:
            for idx, item in enumerate(raw_mechs, 1):
                path = f"入模数值参数.机构[{idx}]"
                if not isinstance(item, dict):
                    missing.append(f"{path}须为对象")
                    continue
                mid = _check_identifier(item.get("id"), path, missing)
                if mid is not None:
                    if mid in global_ids:
                        missing.append(f"{path}.id（{mid!r}）重复（已由 {global_ids[mid]} 使用，轮组与机构 id 须全局唯一）")
                        mid = None
                    else:
                        global_ids[mid] = path
                        mech_by_id[mid] = item
                label_path = f"入模数值参数.机构[{mid}]" if mid else path

                if "名称" in item and item["名称"] is not None and not _is_nonempty_str(item["名称"]):
                    missing.append(f"{label_path}.名称须为非空字符串")
                if "动作策略" in item and item["动作策略"] is not None and not _is_nonempty_str(item["动作策略"]):
                    missing.append(f"{label_path}.动作策略须为非空字符串")

                ctrl_mode = item.get("控制模式", "位置伺服")
                if "控制模式" in item and ctrl_mode not in CONTROL_MODES:
                    allowed = "、".join(CONTROL_MODES)
                    missing.append(f"{label_path}.控制模式无效（收到 {ctrl_mode!r}，须为：{allowed}）")

                m_type = item.get("类型")
                if m_type not in MECHANISM_TYPES:
                    allowed = "、".join(MECHANISM_TYPES)
                    missing.append(f"{label_path}.类型无效（收到 {m_type!r}，须为：{allowed}）")
                elif m_type == "直线伸缩":
                    _check_unknown_keys(item, PRISMATIC_ALLOWED_KEYS, label_path, missing)
                    s_min = _check_number_field(item, "sMin", label_path, missing, required=True, kind="finite")
                    s_max = _check_number_field(item, "sMax", label_path, missing, required=True, kind="finite")
                    _check_number_field(item, "maxForce", label_path, missing, required=True, kind="nonnegative")
                    _check_number_field(item, "maxSpeed", label_path, missing, required=True, kind="positive")
                    axis_x = _check_number_field(
                        item, "axisX", label_path, missing, default=PRISMATIC_DEFAULTS["axisX"]
                    )
                    axis_z = _check_number_field(
                        item, "axisZ", label_path, missing, default=PRISMATIC_DEFAULTS["axisZ"]
                    )
                    if axis_x is not None and axis_z is not None and (axis_x * axis_x + axis_z * axis_z) <= 1e-12:
                        missing.append(f"{label_path} 伸缩轴向量 (axisX={axis_x}, axisZ={axis_z}) 模长须满足 axisX²+axisZ² > 1e-12")
                    s_init = _check_number_field(
                        item, "sInit", label_path, missing, default=PRISMATIC_DEFAULTS["sInit"]
                    )
                    if s_min is not None and s_max is not None:
                        if s_max < s_min:
                            missing.append(f"{label_path}.sMax（{s_max}）须不小于 sMin（{s_min}）")
                        elif s_init is not None and not (s_min <= s_init <= s_max):
                            note = "（未填默认 0.0）" if "sInit" not in item else ""
                            missing.append(
                                f"{label_path}.sInit（{s_init}{note}）须落在行程区间 [{s_min}, {s_max}] 内"
                            )
                    _check_number_field(item, "vInit", label_path, missing, default=PRISMATIC_DEFAULTS["vInit"])
                    s_mass = _check_number_field(
                        item, "sliderMass", label_path, missing, kind="positive", default=PRISMATIC_DEFAULTS["sliderMass"]
                    )
                    if "mass" in item:
                        a_mass = _check_number_field(item, "mass", label_path, missing, kind="positive")
                        if "sliderMass" in item and s_mass is not None and a_mass is not None and not _close_num(s_mass, a_mass):
                            missing.append(f"{label_path}.sliderMass（{s_mass}）与 mass（{a_mass}）不一致")
                    _check_number_field(item, "sliderInertia", label_path, missing, kind="positive", default=PRISMATIC_DEFAULTS["sliderInertia"])
                    _check_number_field(item, "sliderCmX", label_path, missing, default=PRISMATIC_DEFAULTS["sliderCmX"])
                    _check_number_field(item, "sliderCmZ", label_path, missing, default=PRISMATIC_DEFAULTS["sliderCmZ"])
                    for k in ("kp", "kv", "jointDamping", "stopStiffness", "stopDamping"):
                        _check_number_field(item, k, label_path, missing, kind="nonnegative", default=PRISMATIC_DEFAULTS[k])
                else:  # 转动摆臂
                    _check_unknown_keys(item, REVOLUTE_ALLOWED_KEYS, label_path, missing)
                    arm_dx = _check_number_field(item, "armDx", label_path, missing, required=True, kind="finite")
                    arm_dz = _check_number_field(item, "armDz", label_path, missing, default=REVOLUTE_DEFAULTS["armDz"])
                    if arm_dx is not None and arm_dz is not None and math.hypot(arm_dx, arm_dz) <= MIN_REVOLUTE_ARM_LENGTH_M:
                        missing.append(
                            f"{label_path} 摆臂臂长向量 (armDx={arm_dx}, armDz={arm_dz}) 不能同时为 0"
                            f"（须满足 hypot(armDx, armDz) > {MIN_REVOLUTE_ARM_LENGTH_M:g} m，避免零臂长退化与无效限位压入折算）"
                        )
                    phi_min = _check_number_field(item, "phiMinDeg", label_path, missing, required=True, kind="finite")
                    phi_max = _check_number_field(item, "phiMaxDeg", label_path, missing, required=True, kind="finite")
                    _check_number_field(item, "maxTorque", label_path, missing, required=True, kind="nonnegative")
                    _check_number_field(item, "maxOmega", label_path, missing, required=True, kind="positive")
                    phi_init = _check_number_field(
                        item, "phiInitDeg", label_path, missing, default=REVOLUTE_DEFAULTS["phiInitDeg"]
                    )
                    if phi_min is not None and phi_max is not None:
                        if phi_max < phi_min:
                            missing.append(f"{label_path}.phiMaxDeg（{phi_max}）须不小于 phiMinDeg（{phi_min}）")
                        elif phi_init is not None and not (phi_min <= phi_init <= phi_max):
                            note = "（未填默认 0.0）" if "phiInitDeg" not in item else ""
                            missing.append(
                                f"{label_path}.phiInitDeg（{phi_init}{note}）须落在摆角区间 [{phi_min}, {phi_max}] 内"
                            )
                    _check_number_field(item, "wInit", label_path, missing, default=REVOLUTE_DEFAULTS["wInit"])
                    a_mass = _check_number_field(
                        item, "armMass", label_path, missing, kind="positive", default=REVOLUTE_DEFAULTS["armMass"]
                    )
                    if "mass" in item:
                        alias_m = _check_number_field(item, "mass", label_path, missing, kind="positive")
                        if "armMass" in item and a_mass is not None and alias_m is not None and not _close_num(a_mass, alias_m):
                            missing.append(f"{label_path}.armMass（{a_mass}）与 mass（{alias_m}）不一致")
                    _check_number_field(item, "armInertia", label_path, missing, kind="positive", default=REVOLUTE_DEFAULTS["armInertia"])
                    _check_number_field(
                        item, "armCmDx", label_path, missing, default=(0.5 * arm_dx if arm_dx is not None else 0.0)
                    )
                    _check_number_field(
                        item, "armCmDz", label_path, missing, default=(0.5 * arm_dz if arm_dz is not None else 0.0)
                    )
                    for k in ("kp", "kw", "jointDamping", "stopStiffness", "stopDamping"):
                        _check_number_field(item, k, label_path, missing, kind="nonnegative", default=REVOLUTE_DEFAULTS[k])

                mech_items.append((idx, item, mid))

    # --- 2. 校验「轮组」（补漏 4：禁止空数组） ---
    raw_wheels = params.get("轮组")
    wheel_items: list[tuple[int, dict, str | None]] = []
    if "轮组" in params:
        if not isinstance(raw_wheels, list) or not raw_wheels:
            missing.append("入模数值参数.轮组须为至少包含 1 组轮组的非空数组")
        else:
            for idx, item in enumerate(raw_wheels, 1):
                path = f"入模数值参数.轮组[{idx}]"
                if not isinstance(item, dict):
                    missing.append(f"{path}须为对象")
                    continue
                wid = _check_identifier(item.get("id"), path, missing)
                if wid is not None:
                    if wid in global_ids:
                        missing.append(f"{path}.id（{wid!r}）重复（已由 {global_ids[wid]} 使用，轮组与机构 id 须全局唯一）")
                        wid = None
                    else:
                        global_ids[wid] = path
                        wheel_ids.add(wid)
                label_path = f"入模数值参数.轮组[{wid}]" if wid else path
                _check_unknown_keys(item, WHEEL_ALLOWED_KEYS, label_path, missing)

                if "名称" in item and item["名称"] is not None and not _is_nonempty_str(item["名称"]):
                    missing.append(f"{label_path}.名称须为非空字符串")

                parsed_roles: list[str] = []
                for role_key in ("角色", "role"):
                    if role_key in item and item[role_key] is not None:
                        norm_role = normalize_wheel_role(item[role_key])
                        if norm_role is None:
                            missing.append(
                                f"{label_path}.{role_key}无效（收到 {item[role_key]!r}，须为「主轮」/\"main\"或「辅助轮」/\"auxiliary\"）"
                            )
                        else:
                            parsed_roles.append(norm_role)
                if len(parsed_roles) == 2 and parsed_roles[0] != parsed_roles[1]:
                    missing.append(f"{label_path}.角色与 role 取值冲突（{item.get('角色')!r} vs {item.get('role')!r}）")

                _check_number_field(item, "radius", label_path, missing, required=True, kind="positive")
                _check_number_field(item, "wheelInertia", label_path, missing, required=True, kind="positive")

                driven = WHEEL_DEFAULTS["driven"]
                if "driven" in item:
                    if type(item["driven"]) is not bool:
                        missing.append(f"{label_path}.driven须为布尔值（收到 {item['driven']!r}）")
                    else:
                        driven = item["driven"]

                if "torqueLimit" in item:
                    t_kind = "positive" if driven else "nonnegative"
                    _check_number_field(item, "torqueLimit", label_path, missing, kind=t_kind)

                # V14 合同升级：轮组[].部件编号 与 每轮额定扭矩（对既有 V13 黄金夹具向后兼容）
                part_ref = item.get("部件编号")
                if require_v14_wheel_fields and "部件编号" not in item:
                    missing.append(f"{label_path}.部件编号缺失（V14 合同要求显式绑定整车设计.部件中的编号）")
                elif "部件编号" in item:
                    if not _is_nonempty_str(part_ref):
                        missing.append(f"{label_path}.部件编号须为非空字符串")
                    elif design_parts is not None and part_ref not in design_parts:
                        missing.append(f"{label_path}.部件编号（{part_ref!r}）未在整车设计.部件中定义")

                per_wheel_t_kind = "positive" if driven else "nonnegative"
                per_wheel_t = None
                if require_v14_wheel_fields and "每轮额定扭矩" not in item:
                    missing.append(f"{label_path}.每轮额定扭矩缺失（V14 合同要求提供单轮额定扭矩 N·m/轮；从动轮填 0）")
                elif "每轮额定扭矩" in item:
                    per_wheel_t = _check_number_field(
                        item, "每轮额定扭矩", label_path, missing, required=False, kind=per_wheel_t_kind
                    )
                    if (
                        driven
                        and per_wheel_t is not None
                        and per_wheel_t > 0.0
                        and "torqueLimit" in item
                        and _is_finite_number(item.get("torqueLimit"))
                        and float(item["torqueLimit"]) > 0.0
                    ):
                        t_group = float(item["torqueLimit"])
                        if isinstance(design_parts, dict) and isinstance(part_ref, str) and part_ref in design_parts:
                            expected_group = per_wheel_t * float(design_parts[part_ref])
                            if not _close_num(t_group, expected_group):
                                missing.append(
                                    f"{label_path}.torqueLimit（{t_group:g} N·m/组）与"
                                    f"每轮额定扭矩（{per_wheel_t:g}）× 部件「{part_ref}」数量（{design_parts[part_ref]}）"
                                    f"= {expected_group:g} N·m/组不一致"
                                )
                        elif t_group + 1e-9 < per_wheel_t:
                            missing.append(
                                f"{label_path}.torqueLimit（{t_group:g} N·m/组）不得小于单轮额定扭矩"
                                f"每轮额定扭矩（{per_wheel_t:g} N·m/轮）"
                            )

                _check_number_field(item, "wheelMass", label_path, missing, kind="positive", default=WHEEL_DEFAULTS["wheelMass"])
                _check_number_field(item, "bearingDamping", label_path, missing, kind="nonnegative", default=WHEEL_DEFAULTS["bearingDamping"])
                _check_number_field(item, "initialRelOmega", label_path, missing, kind="finite", default=WHEEL_DEFAULTS["initialRelOmega"])
                if "contactK" in item:
                    _check_number_field(item, "contactK", label_path, missing, kind="positive")
                if "contactC" in item:
                    _check_number_field(item, "contactC", label_path, missing, kind="nonnegative")
                if "frictionMu" in item:
                    _check_number_field(item, "frictionMu", label_path, missing, kind="nonnegative")
                if "slipScale" in item:
                    _check_number_field(item, "slipScale", label_path, missing, kind="positive")

                wheel_items.append((idx, item, wid))
                valid_wheels_count += 1

    # --- 3. 校验「机构」与「轮组」的挂载点、dx/dz 及环路 ---
    for idx, item, mid in mech_items:
        label_path = f"入模数值参数.机构[{mid}]" if mid else f"入模数值参数.机构[{idx}]"
        mount = item.get("挂载点")
        if not _is_nonempty_str(mount):
            missing.append(f"{label_path}.挂载点缺失（须为「车架」/\"chassis\"或已定义的机构 id）")
            continue
        if mount in CHASSIS_MOUNTS:
            _check_number_field(item, "dx", label_path, missing, required=True, kind="finite")
            _check_number_field(item, "dz", label_path, missing, required=True, kind="finite")
        elif mount in mech_by_id:
            _check_number_field(item, "dx", label_path, missing, required=False, kind="finite", default=0.0)
            _check_number_field(item, "dz", label_path, missing, required=False, kind="finite", default=0.0)
        elif mount in wheel_ids:
            missing.append(f"{label_path}.挂载点（{mount!r}）不能指向轮组，须为「车架」/\"chassis\"或已定义的机构 id")
        else:
            missing.append(f"{label_path}.挂载点引用了不存在的机构 id（{mount!r}）")

    _detect_mechanism_cycles(mech_by_id, missing)

    for idx, item, wid in wheel_items:
        label_path = f"入模数值参数.轮组[{wid}]" if wid else f"入模数值参数.轮组[{idx}]"
        mount = item.get("挂载点")
        if not _is_nonempty_str(mount):
            missing.append(f"{label_path}.挂载点缺失（须为「车架」/\"chassis\"或已定义的机构 id）")
            continue
        if mount in CHASSIS_MOUNTS:
            _check_number_field(item, "dx", label_path, missing, required=True, kind="finite")
            _check_number_field(item, "dz", label_path, missing, required=True, kind="finite")
        elif mount in mech_by_id:
            _check_number_field(item, "dx", label_path, missing, required=False, kind="finite", default=0.0)
            _check_number_field(item, "dz", label_path, missing, required=False, kind="finite", default=0.0)
        elif mount in wheel_ids:
            missing.append(f"{label_path}.挂载点（{mount!r}）不能指向轮组，须为「车架」/\"chassis\"或已定义的机构 id")
        else:
            missing.append(f"{label_path}.挂载点引用了不存在的机构 id（{mount!r}）")

    # --- 4. 校验「地形」及补漏 4（防双写打架与表内交叉冲突） ---
    terrain_ok = True
    if "地形" in params:
        raw_terrain = params["地形"]
        if isinstance(raw_terrain, dict) and raw_terrain.get("类型") in TERRAIN_ALLOWED_KEYS_BY_TYPE:
            _check_unknown_keys(
                raw_terrain,
                TERRAIN_ALLOWED_KEYS_BY_TYPE[raw_terrain["类型"]],
                "入模数值参数.地形",
                missing,
            )
        try:
            profile = evaluate_terrain_profile(raw_terrain)
        except ValueError as exc:
            terrain_ok = False
            missing.append(f"入模数值参数.{exc}")
        else:
            _check_terrain_consistency(profile, params, field_map, valid_nums, missing)
    elif "轮组" in params:
        tbl_sc = table_step_count(field_map)
        if tbl_sc is not None and tbl_sc >= 1:
            has_std_legacy = (
                _is_finite_number(params.get("firstRiserX"))
                and _is_positive_int(params.get("stepCount"))
                and _is_finite_number(params.get("stepRise")) and float(params["stepRise"]) > 0.0
                and _is_finite_number(params.get("stepRun")) and float(params["stepRun"]) > 0.0
            )
            if not has_std_legacy:
                missing.append(
                    f"字段清单「连续台阶数」为 {_fmt_num(tbl_sc)} 级（爬楼工况），但入模数值参数缺少「地形」块，"
                    "禁止静默退化为平地；请显式填写「地形」块"
                )

    # --- 4.5 结构化「轮组」与字段清单锁定值交叉核对（防止省略顶层旧标量时漏拦直径/扭矩错配） ---
    if "轮组" in params and wheel_items and field_map:
        valid_radii = [
            Decimal(str(item["radius"]))
            for _, item, _ in wheel_items
            if _is_finite_number(item.get("radius")) and float(item["radius"]) > 0.0
        ]
        for field_name in ("主轮外径", "辅助轮外径"):
            row = field_map.get(field_name)
            if (
                not row
                or is_sysml_authoritative_row(row)
                or not (valid_radii and _is_finite_number(row.get("候选值")) and isinstance(row.get("单位"), str))
            ):
                continue
            base_u = _parse_unit_base(row["单位"])
            if base_u not in _DIAMETER_TO_RADIUS_SCALES:
                continue
            expected_r = Decimal(str(row["候选值"])) * _DIAMETER_TO_RADIUS_SCALES[base_u]
            if not any(_close_num(r, expected_r) for r in valid_radii):
                got_list = "、".join(f"{_fmt_num(r)} m" for r in valid_radii)
                missing.append(
                    f"入模数值参数.轮组 中没有任何轮组半径与字段清单「{field_name}」换算半径"
                    f"（{_fmt_num(expected_r)} m）一致（当前各轮半径：{got_list}；请核对是否遗漏除以 2）"
                )

        driven_torques = [
            Decimal(str(item["torqueLimit"]))
            for _, item, _ in wheel_items
            if item.get("driven", True) is True
            and _is_finite_number(item.get("torqueLimit"))
            and float(item["torqueLimit"]) > 0.0
        ]
        t_row = field_map.get("主驱动额定扭矩")
        if (
            t_row
            and not is_sysml_authoritative_row(t_row)
            and driven_torques
            and _is_finite_number(t_row.get("候选值"))
            and isinstance(t_row.get("单位"), str)
        ):
            base_u = _parse_unit_base(t_row["单位"])
            if base_u in _TORQUE_GROUP_SCALES:
                expected_t = Decimal(str(t_row["候选值"])) * _TORQUE_GROUP_SCALES[base_u]
                if not any(_close_num(t, expected_t) for t in driven_torques):
                    got_t = "、".join(f"{_fmt_num(t)} N·m/组" for t in driven_torques)
                    missing.append(
                        f"入模数值参数.轮组 中没有任何主动轮 torqueLimit 与字段清单「主驱动额定扭矩」"
                        f"换算组扭矩（{_fmt_num(expected_t)} N·m/组）一致（当前：{got_t}；注意单轮须乘 2 得同轴组扭矩）"
                    )

    # --- 4.6 主动辅助轮禁止依赖顶层 torqueLimitMain 静默回退 ---
    if "轮组" in params and wheel_items:
        has_any_torque_spec = (
            "torqueLimitMain" in valid_nums
            or any(
                "torqueLimit" in it and _is_finite_number(it.get("torqueLimit")) and float(it["torqueLimit"]) > 0.0
                for _, it, _ in wheel_items
            )
        )
        has_aux_global = (
            ("torqueLimitNose" in valid_nums and valid_nums["torqueLimitNose"] > 0)
            or ("torqueLimitAux" in valid_nums and valid_nums["torqueLimitAux"] > 0)
        )
        if has_any_torque_spec and not has_aux_global:
            aux_ids = classify_auxiliary_wheel_ids(params)
            for idx, item, wid in wheel_items:
                if wid is None or wid not in aux_ids:
                    continue
                driven_val = item.get("driven", WHEEL_DEFAULTS["driven"])
                if driven_val is True and "torqueLimit" not in item:
                    label_path = f"入模数值参数.轮组[{wid}]"
                    missing.append(
                        f"{label_path} 为主动辅助轮（driven=true），省略局部 torqueLimit 时不得静默继承 torqueLimitMain；"
                        f"请在 {label_path} 中显式填写正数 torqueLimit（N·m/组），或在顶层提供正数 torqueLimitNose / torqueLimitAux"
                        "（若为从动轮请将 driven 设为 false）"
                    )

    # --- 5. 补漏 1 + M2.1 质心与平行轴惯量扣减硬校验 ---
    if ("轮组" in params or "机构" in params) and "bodyMass" in valid_nums:
        comp = compute_chassis_mass_inertia(params)
        net = comp["chassis_net_mass"]
        if net is not None and net <= MIN_CHASSIS_NET_MASS_KG:
            missing.append(
                f"入模数值参数.bodyMass（{_fmt_num(comp['body_mass'])} kg，整车总重口径）须严格大于轮组与机构子体质量之和"
                f"（轮组 {_fmt_num(comp['wheels_mass'])} kg + 机构 {_fmt_num(comp['mechanisms_mass'])} kg = "
                f"{_fmt_num(comp['subbody_mass'])} kg，扣减后车架净重 {_fmt_num(net)} kg 不足）"
            )
        net_iy = comp["chassis_net_pitch_inertia"]
        if net_iy is not None and net_iy <= MIN_CHASSIS_PITCH_INERTIA:
            spin_note = (
                f"轮自转 {_fmt_num(comp['wheel_spin_inertia'], decimals=4)} + "
                if comp["inertia_basis"] == "轮组锁定"
                else ""
            )
            missing.append(
                f"入模数值参数.pitchInertia（{_fmt_num(comp['target_pitch_inertia'])} kg·m²，{comp['inertia_basis']}）"
                f"扣除子体贡献后车架净俯仰惯量不足（{spin_note}"
                f"子体平行轴 {_fmt_num(comp['subbody_steiner_inertia'], decimals=4)} + "
                f"机构自惯量 {_fmt_num(comp['mechanism_self_inertia'], decimals=4)} + "
                f"车架质心补偿 {_fmt_num(comp['chassis_cm_steiner_inertia'], decimals=4)} kg·m²，"
                f"剩余车架净惯量 {_fmt_num(net_iy, decimals=4)} ≤ 0）"
            )

    # --- 6. 补漏 2：初始姿态着地/埋地几何校验 ---
    if "轮组" in params and valid_wheels_count > 0 and "initialBodyZ" in valid_nums and terrain_ok:
        kinematics = compute_initial_wheel_kinematics(params)
        clearances: list[tuple[str, float]] = []
        for wid, info in kinematics.items():
            clr = info["clearance"]
            if clr is None:
                continue
            radius = info["radius"]
            limit_bury = MAX_WHEEL_BURY_RATIO * radius
            if clr < -(limit_bury + 1e-9):
                missing.append(
                    f"入模数值参数.轮组[{wid}] 初始姿态深埋地下"
                    f"（轮底 z={info['z_bottom']:.4f} m，x={info['x']:.4f} m 处地形高 {info['terrain_z']:.4f} m，"
                    f"埋深 {-clr * 1000:.1f} mm，超过 20% 轮半径上限 {limit_bury * 1000:.1f} mm）"
                )
            clearances.append((wid, clr))
        if clearances and len(clearances) == valid_wheels_count:
            lowest_id, min_clr = min(clearances, key=lambda pair: pair[1])
            if min_clr > MAX_MIN_CLEARANCE_M + 1e-9:
                missing.append(
                    f"入模数值参数.轮组 初始姿态全车离地过高"
                    f"（最低轮 {lowest_id} 离地悬高 {min_clr * 1000:.1f} mm，超过上限 {MAX_MIN_CLEARANCE_M * 1000:.1f} mm；"
                    f"请核对 initialBodyZ 或地形起点高度）"
                )


def _display_label(item: dict, *, include_type: bool = False) -> str:
    cid = str(item.get("id") or "?")
    name = item.get("名称")
    m_type = item.get("类型") if include_type else None
    parts: list[str] = []
    if isinstance(name, str) and name.strip() and name.strip() != cid:
        parts.append(name.strip())
    if isinstance(m_type, str) and m_type.strip():
        parts.append(m_type.strip())
    if parts:
        return f"{cid}({'·'.join(parts)})"
    return cid


def format_topology_tree(params: dict) -> str:
    """将车架 → 机构(串联) → 轮组 渲染为一行易读的拓扑树速览。"""
    mechs = [m for m in (params.get("机构") or []) if isinstance(m, dict)] if isinstance(params.get("机构"), list) else []
    wheels = [w for w in (params.get("轮组") or []) if isinstance(w, dict)] if isinstance(params.get("轮组"), list) else []

    mech_by_id: dict[str, dict] = {}
    children: dict[str, list[tuple[str, dict]]] = {"__chassis__": []}
    orphan_nodes: list[str] = []

    for m in mechs:
        mid = m.get("id")
        if isinstance(mid, str) and mid:
            mech_by_id[mid] = m
            children.setdefault(mid, [])

    for m in mechs:
        mount = m.get("挂载点")
        if mount in CHASSIS_MOUNTS:
            children["__chassis__"].append(("mech", m))
        elif isinstance(mount, str) and mount in mech_by_id:
            children[mount].append(("mech", m))
        else:
            orphan_nodes.append(f"{_display_label(m, include_type=True)}[挂 {mount!r}]")

    for w in wheels:
        mount = w.get("挂载点")
        if mount in CHASSIS_MOUNTS:
            children["__chassis__"].append(("wheel", w))
        elif isinstance(mount, str) and mount in mech_by_id:
            children[mount].append(("wheel", w))
        else:
            orphan_nodes.append(f"{_display_label(w)}[挂 {mount!r}]")

    visited: set[str] = set()

    def render_node(kind: str, item: dict, active: frozenset[str]) -> str:
        if kind == "wheel":
            return _display_label(item)
        mid = str(item.get("id") or "?")
        label = _display_label(item, include_type=True)
        if mid in active:
            return f"{label}(环路)"
        visited.add(mid)
        sub_nodes = children.get(mid, [])
        if not sub_nodes:
            return label
        rendered = [render_node(k, sub, active | {mid}) for k, sub in sub_nodes]
        if len(rendered) == 1:
            return f"{label} → {rendered[0]}"
        return f"{label} → [{', '.join(rendered)}]"

    root_items = children["__chassis__"]
    if not root_items:
        tree = "车架（无直接挂接部件）"
    else:
        rendered_roots = [render_node(k, item, frozenset()) for k, item in root_items]
        if len(rendered_roots) == 1:
            tree = f"车架 → {rendered_roots[0]}"
        else:
            tree = f"车架 → [{', '.join(rendered_roots)}]"

    # 若存在环路导致未从车架可达的机构
    unreached = [
        _display_label(m, include_type=True)
        for m in mechs
        if isinstance(m.get("id"), str) and m["id"] not in visited and m.get("挂载点") in mech_by_id
    ]
    extras = orphan_nodes + [f"{label}(环路)" for label in unreached]
    if extras:
        tree += f"；异常挂接：{'、'.join(extras)}"
    return tree


def _format_mass_summary(params: dict) -> str:
    bd = compute_mass_breakdown(params)
    def_note = "（含 M1 默认子体质量）" if bd["uses_default_mass"] else ""
    if bd["body_mass"] is None:
        if bd["mechanism_count"] > 0:
            return (
                f"轮组 {_fmt_num(bd['wheels_mass'])} kg + 机构 {_fmt_num(bd['mechanisms_mass'])} kg = "
                f"子体合计 {_fmt_num(bd['subbody_mass'])} kg{def_note}"
            )
        return f"轮组 {_fmt_num(bd['wheels_mass'])} kg（无活动机构）{def_note}"

    body_s = _fmt_num(bd["body_mass"])
    w_s = _fmt_num(bd["wheels_mass"])
    m_s = _fmt_num(bd["mechanisms_mass"])
    net = bd["chassis_net_mass"]
    assert net is not None
    if net <= MIN_CHASSIS_NET_MASS_KG:
        return (
            f"整车 {body_s} kg ≤ 子体合计 {_fmt_num(bd['subbody_mass'])} kg"
            f"（轮组 {w_s} kg + 机构 {m_s} kg，车架净重不足）{def_note}"
        )
    net_s = _fmt_num(net)
    if bd["mechanism_count"] > 0:
        return f"整车 {body_s} kg = 车架净重 {net_s} kg + 轮组 {w_s} kg + 机构 {m_s} kg{def_note}"
    return f"整车 {body_s} kg = 车架净重 {net_s} kg + 轮组 {w_s} kg（无活动机构）{def_note}"


_SCALAR_GLOSS = {
    "俯仰惯量口径": "俯仰惯量计入轮组自转的口径",
    "bodyMass": "整车总质量",
    "pitchInertia": "整车俯仰转动惯量",
    "lockedPitchInertia": "轮组锁定俯仰惯量",
    "radiusMain": "主轮半径",
    "radiusNose": "鼻轮半径",
    "axleXNose": "鼻轮轴相对质心 X",
    "axleZNose": "鼻轮轴相对质心 Z",
    "axleXFront": "前主轮轴相对质心 X",
    "axleZFront": "前主轮轴相对质心 Z",
    "axleXRear": "后主轮轴相对质心 X",
    "axleZRear": "后主轮轴相对质心 Z",
    "wheelInertiaNose": "鼻轮组自转惯量",
    "wheelInertiaMain": "主轮组自转惯量",
    "wheelInertiaRear": "后主轮组自转惯量",
    "torqueLimitMain": "主轮组驱动扭矩上限",
    "torqueLimitNose": "鼻轮组驱动扭矩上限",
    "torqueLimitAux": "辅助轮组驱动扭矩上限",
    "speedTarget": "目标轮缘线速度",
    "speedScale": "速度误差比例尺度",
    "contactK": "轮胎接触刚度",
    "contactC": "轮胎接触阻尼",
    "frictionMu": "轮胎摩擦系数",
    "slipScale": "滑移速度过渡尺度",
    "gravity": "重力加速度",
    "bodyDamping": "车体平动阻尼",
    "pitchDamping": "车体俯仰阻尼",
    "initialBodyX": "初始质心纵向位置",
    "initialBodyZ": "初始质心离地高度",
    "initialPitch": "初始车身俯仰角",
    "initialPitchDeg": "初始车身俯仰角",
    "stepCount": "连续台阶数",
    "stepRise": "单级台阶高度",
    "stepRun": "单级踏步深度",
    "firstRiserX": "首级台阶立面位置",
    "topLanding": "顶部平台长度",
    "stop_time_s": "仿真观察总时长",
    "output_interval_s": "结果采样间隔",
    "max_step_s": "积分最大步长",
    "tolerance": "求解器相对容差",
    "求解器": "数值积分算法",
}

_SOLVER_SCALAR_KEYS = frozenset({
    "stop_time_s", "output_interval_s", "max_step_s", "tolerance", "求解器",
})

_INERTIA_BASIS_EXPLAIN = {
    "轮组锁定": "轮组锁定（整车转动惯量已包含各轮组自转）",
    "不含轮组自转": "不含轮组自转（整车转动惯量不含轮组自转，轮组惯量另计）",
}


def _describe_axis_dir(ax: float, az: float) -> str:
    if abs(ax) < 1e-9 and az < 0:
        return "竖直向下"
    if abs(ax) < 1e-9 and az > 0:
        return "竖直向上"
    if abs(az) < 1e-9 and ax > 0:
        return "水平向前"
    if abs(az) < 1e-9 and ax < 0:
        return "水平向后"
    h = "前" if ax > 0 else "后"
    v = "上" if az > 0 else "下"
    return f"斜向{h}{v}"


def _format_mount_phrase(item: dict, explained: set[str]) -> str:
    mount = item.get("挂载点")
    if mount in CHASSIS_MOUNTS:
        dx_s = _fmt_num(item["dx"]) if _is_finite_number(item.get("dx")) else "?"
        dz_s = _fmt_num(item["dz"]) if _is_finite_number(item.get("dz")) else "?"
        if "dx_dz" not in explained:
            explained.add("dx_dz")
            return f"挂 车架(dx={dx_s}, dz={dz_s} m；相对质心 +x向前/+z向上)"
        return f"挂 车架(dx={dx_s}, dz={dz_s} m)"
    dx_val = float(item["dx"]) if _is_finite_number(item.get("dx")) else 0.0
    dz_val = float(item["dz"]) if _is_finite_number(item.get("dz")) else 0.0
    if abs(dx_val) < 1e-12 and abs(dz_val) < 1e-12:
        return f"挂 {mount} 末端"
    if "dx_dz" not in explained:
        explained.add("dx_dz")
        return f"挂 {mount} 末端(dx={_fmt_num(dx_val)}, dz={_fmt_num(dz_val)} m；相对安装点 +x向前/+z向上)"
    return f"挂 {mount} 末端(dx={_fmt_num(dx_val)}, dz={_fmt_num(dz_val)} m)"


def _format_wheel_block(wheel: dict, kin_map: dict[str, dict[str, Any]], explained: set[str]) -> str:
    wid = str(wheel.get("id") or "?")
    name = wheel.get("名称")
    header = f"[{wid}] {name.strip()}" if isinstance(name, str) and name.strip() and name.strip() != wid else f"[{wid}]"
    mount_str = _format_mount_phrase(wheel, explained)
    line1 = f"{header}｜{mount_str}"

    r_s = _fmt_num(wheel["radius"]) if _is_finite_number(wheel.get("radius")) else "?"
    i_s = _fmt_num(wheel["wheelInertia"], decimals=6) if _is_finite_number(wheel.get("wheelInertia")) else "?"
    m_val, is_def = _effective_wheel_mass(wheel)
    m_s = f"{_fmt_num(m_val)} kg(默认)" if is_def else f"{_fmt_num(m_val)} kg"

    r_lbl = "R(半径)" if "R" not in explained else "R"
    i_lbl = "I(单组自转惯量)" if "I" not in explained else "I"
    m_lbl = "m(单组重)" if "m" not in explained else "m"
    explained.update({"R", "I", "m"})

    driven = wheel.get("driven", True)
    if driven is False:
        drive_str = "从动"
    elif _is_finite_number(wheel.get("torqueLimit")):
        drive_str = f"主动 ≤{_fmt_num(wheel['torqueLimit'])} N·m/组"
    else:
        drive_str = "主动"

    param_parts = [f"{r_lbl}={r_s} m，{i_lbl}={i_s} kg·m²，{m_lbl}={m_s}", drive_str]

    overrides = []
    for key, sym, gloss in (
        ("contactK", "k", "接触刚度"),
        ("contactC", "c", "接触阻尼"),
        ("frictionMu", "μ", "摩擦系数"),
        ("slipScale", "slip", "滑移过渡速度"),
    ):
        if _is_finite_number(wheel.get(key)):
            tag = f"{sym}({gloss})" if f"ov_{sym}" not in explained else sym
            explained.add(f"ov_{sym}")
            overrides.append(f"{tag}={_fmt_num(wheel[key], decimals=6)}")
    if _is_finite_number(wheel.get("bearingDamping")) and float(wheel["bearingDamping"]) > 0.0:
        overrides.append(f"轴承阻尼={_fmt_num(wheel['bearingDamping'])}")
    if overrides:
        param_parts.append(f"局部覆盖({', '.join(overrides)})")

    lines = [line1, "  参数：" + "｜".join(param_parts)]

    kin = kin_map.get(wid)
    if kin is not None and kin["clearance"] is not None:
        clr_mm = kin["clearance"] * 1000.0
        clr_text = "0.0 mm" if abs(clr_mm) < 0.05 else f"{clr_mm:+.1f} mm"
        if "wheel_pos" not in explained:
            explained.add("wheel_pos")
            lines.append(f"  初态：轮心世界坐标(x={kin['x']:.3f}, z={kin['z']:.3f} m)，轮底离地间隙 {clr_text}")
        else:
            lines.append(f"  初态：轮心(x={kin['x']:.3f}, z={kin['z']:.3f} m)，离地间隙 {clr_text}")

    return "\n".join(lines)


def _format_mech_block(
    mech: dict,
    explained: set[str],
    *,
    show_servo_gain: bool = False,
) -> str:
    mid = str(mech.get("id") or "?")
    name = mech.get("名称")
    m_type = str(mech.get("类型") or "未知类型")
    ctrl = str(mech.get("控制模式") or "位置伺服")
    if ctrl == "位置伺服" and "ctrl_servo" not in explained:
        explained.add("ctrl_servo")
        ctrl_text = "位置伺服：按目标位移/角度跟踪"
    elif ctrl == "直驱" and "ctrl_direct" not in explained:
        explained.add("ctrl_direct")
        ctrl_text = "直驱：直接输入推力/力矩指令"
    else:
        ctrl_text = ctrl

    title_name = f" {name.strip()}" if isinstance(name, str) and name.strip() and name.strip() != mid else ""
    header = f"[{mid}]{title_name}（{m_type}｜{ctrl_text}）"
    mount_str = _format_mount_phrase(mech, explained)
    lines = [f"{header}｜{mount_str}"]

    m_lbl = "m(质量)" if "m" not in explained else "m"
    explained.add("m")

    if m_type == "直线伸缩":
        ax = float(mech["axisX"]) if _is_finite_number(mech.get("axisX")) else PRISMATIC_DEFAULTS["axisX"]
        az = float(mech["axisZ"]) if _is_finite_number(mech.get("axisZ")) else PRISMATIC_DEFAULTS["axisZ"]
        dir_desc = _describe_axis_dir(ax, az)
        s_min = _fmt_num(mech["sMin"]) if _is_finite_number(mech.get("sMin")) else "?"
        s_max = _fmt_num(mech["sMax"]) if _is_finite_number(mech.get("sMax")) else "?"
        s_init = float(mech["sInit"]) if _is_finite_number(mech.get("sInit")) else PRISMATIC_DEFAULTS["sInit"]
        f_max = _fmt_num(mech["maxForce"]) if _is_finite_number(mech.get("maxForce")) else "?"
        v_max = _fmt_num(mech["maxSpeed"]) if _is_finite_number(mech.get("maxSpeed")) else "?"
        m_val, is_def = _effective_mech_mass(mech)
        m_s = f"{_fmt_num(m_val)} kg(默认)" if is_def else f"{_fmt_num(m_val)} kg"
        axis_note = f"{dir_desc}" if "dx_dz" in explained else f"+x向前/+z向上，{dir_desc}"
        servo_tail = ""
        if show_servo_gain and ctrl == "位置伺服":
            if _is_finite_number(mech.get("kv")):
                servo_tail = f"，伺服 kv={_fmt_num(mech['kv'])} N·s/m(显式)"
            elif _is_finite_number(mech.get("maxForce")) and _is_finite_number(mech.get("maxSpeed")):
                kv_eff = default_prismatic_kv(
                    float(mech["maxForce"]),
                    float(mech["maxSpeed"]),
                    policy=SERVO_GAIN_POLICY_RATED,
                )
                servo_tail = f"，伺服 kv={_fmt_num(kv_eff)} N·s/m({SERVO_GAIN_POLICY_RATED})"
        lines.append(
            f"  参数：轴向({_fmt_num(ax)}, {_fmt_num(az)}；{axis_note})，"
            f"行程 [{s_min}, {s_max}] m (初值 {_fmt_num(s_init)} m)，"
            f"限幅 ≤{f_max} N / ≤{v_max} m/s，{m_lbl}={m_s}{servo_tail}"
        )
    elif m_type == "转动摆臂":
        adx = _fmt_num(mech["armDx"]) if _is_finite_number(mech.get("armDx")) else "?"
        adz = float(mech["armDz"]) if _is_finite_number(mech.get("armDz")) else REVOLUTE_DEFAULTS["armDz"]
        if "arm_len" not in explained:
            explained.add("arm_len")
            arm_str = (
                f"臂长(armDx={adx} m；转轴至末端)"
                if abs(adz) < 1e-12
                else f"臂长(armDx={adx}, armDz={_fmt_num(adz)} m；转轴至末端)"
            )
        else:
            arm_str = (
                f"臂长(armDx={adx} m)"
                if abs(adz) < 1e-12
                else f"臂长(armDx={adx}, armDz={_fmt_num(adz)} m)"
            )
        p_min = _fmt_num(mech["phiMinDeg"]) if _is_finite_number(mech.get("phiMinDeg")) else "?"
        p_max = _fmt_num(mech["phiMaxDeg"]) if _is_finite_number(mech.get("phiMaxDeg")) else "?"
        p_init = float(mech["phiInitDeg"]) if _is_finite_number(mech.get("phiInitDeg")) else REVOLUTE_DEFAULTS["phiInitDeg"]
        if "phi_sign" not in explained:
            explained.add("phi_sign")
            angle_str = f"摆角 [{p_min}°, {p_max}°] (向上为正，初角 {_fmt_num(p_init)}°)"
        else:
            angle_str = f"摆角 [{p_min}°, {p_max}°] (初角 {_fmt_num(p_init)}°)"
        t_max = _fmt_num(mech["maxTorque"]) if _is_finite_number(mech.get("maxTorque")) else "?"
        w_max = _fmt_num(mech["maxOmega"]) if _is_finite_number(mech.get("maxOmega")) else "?"
        m_val, is_def = _effective_mech_mass(mech)
        m_s = f"{_fmt_num(m_val)} kg(默认)" if is_def else f"{_fmt_num(m_val)} kg"
        servo_tail = ""
        if show_servo_gain and ctrl == "位置伺服":
            if _is_finite_number(mech.get("kw")):
                servo_tail = f"，伺服 kw={_fmt_num(mech['kw'])} N·m·s/rad(显式)"
            elif _is_finite_number(mech.get("maxTorque")) and _is_finite_number(mech.get("maxOmega")):
                kw_eff = default_revolute_kw(
                    float(mech["maxTorque"]),
                    float(mech["maxOmega"]),
                    policy=SERVO_GAIN_POLICY_RATED,
                )
                servo_tail = f"，伺服 kw={_fmt_num(kw_eff)} N·m·s/rad({SERVO_GAIN_POLICY_RATED})"
        lines.append(
            f"  参数：{arm_str}，{angle_str}，限幅 ≤{t_max} N·m / ≤{w_max} rad/s，{m_lbl}={m_s}{servo_tail}"
        )

    strategy = mech.get("动作策略")
    if isinstance(strategy, str) and strategy.strip():
        lines.append(f"  策略：{strategy.strip()}")

    return "\n".join(lines)


def _format_terrain_summary(terrain: Any) -> str:
    if not isinstance(terrain, dict):
        return f"格式无效（{_sheet_value(terrain)}）"
    try:
        prof = evaluate_terrain_profile(terrain)
    except ValueError as exc:
        return f"定义待修正（{exc}）"

    t_type = prof["type"]
    faces = prof["faces"]
    levels = prof["levels"]

    if t_type == "纯上":
        n = prof["step_count"]
        if prof["is_uniform"]:
            detail = f"{n} 级等阶（级高 {_fmt_num(prof['uniform_rise'])} m × 踏深 {_fmt_num(prof['uniform_run'])} m）"
        else:
            rises_s = "/".join(_fmt_num(v) for v in prof["rises"][:5]) + ("/…" if len(prof["rises"]) > 5 else "")
            detail = f"{n} 级变阶（级高 {rises_s} m）"
        return (
            f"纯上｜{detail}，总升高 {_fmt_num(prof['peak_z'])} m\n"
            f"关键位置：首阶 x={_fmt_num(faces[0])} m，末阶 x={_fmt_num(faces[-1])} m"
        )

    if t_type == "纯下":
        n = prof["step_count"]
        if prof["is_uniform"]:
            detail = f"{n} 级等阶（级降 {_fmt_num(prof['uniform_rise'])} m × 踏深 {_fmt_num(prof['uniform_run'])} m）"
        else:
            drops_s = "/".join(_fmt_num(v) for v in prof["drops"][:5]) + ("/…" if len(prof["drops"]) > 5 else "")
            detail = f"{n} 级变阶（级降 {drops_s} m）"
        return (
            f"纯下｜{detail}，高台起步 z={_fmt_num(prof['start_z'])} m → 终点平地 z=0 m\n"
            f"关键位置：首降 x={_fmt_num(faces[0])} m，末降 x={_fmt_num(faces[-1])} m"
        )

    if t_type == "双向对称":
        n = prof["step_count"]
        land = _fmt_num(prof["landing_run"])
        if prof["is_uniform"]:
            step_desc = f"级高 {_fmt_num(prof['uniform_rise'])} m × 踏深 {_fmt_num(prof['uniform_run'])} m"
        else:
            step_desc = "变阶镜像"
        return (
            f"双向对称｜上行 {n} 级 + 顶平台 {land} m + 下行 {n} 级（{step_desc}），峰高 {_fmt_num(prof['peak_z'])} m\n"
            f"关键位置：首阶 x={_fmt_num(faces[0])} m，下行入口 x={_fmt_num(prof['down_entry_x'])} m，末阶 x={_fmt_num(faces[-1])} m"
        )

    if t_type == "双向非对称":
        up_h = sum(prof["rises"])
        dn_h = sum(prof["drops"])
        return (
            f"双向非对称｜上行 {prof['up_count']} 级(+{_fmt_num(up_h)} m) + 顶平台 {_fmt_num(prof['landing_run'])} m + "
            f"下行 {prof['down_count']} 级(-{_fmt_num(dn_h)} m)，峰高 {_fmt_num(prof['peak_z'])} m，终点 z={_fmt_num(prof['end_z'])} m\n"
            f"关键位置：首阶 x={_fmt_num(faces[0])} m，下行入口 x={_fmt_num(prof['down_entry_x'])} m，末阶 x={_fmt_num(faces[-1])} m"
        )

    if t_type == "平地":
        return f"平地｜高程 z={_fmt_num(levels[0])} m（0 个立面）"

    # 自定义折线
    if not faces:
        return f"自定义折线｜平地 z={_fmt_num(levels[0])} m（0 个立面）"
    return (
        f"自定义折线｜{len(faces)} 个立面，x ∈ [{_fmt_num(faces[0])}, {_fmt_num(faces[-1])}] m\n"
        f"高程范围：[{_fmt_num(prof['min_z'])}, {_fmt_num(prof['peak_z'])}] m"
        f"（起点 z={_fmt_num(prof['start_z'])} m → 终点 z={_fmt_num(prof['end_z'])} m）"
    )


def _format_scalar_line(key: str, value: Any, scalar_spec: dict) -> str:
    gloss = _SCALAR_GLOSS.get(key)
    if key == "俯仰惯量口径":
        explained_val = _INERTIA_BASIS_EXPLAIN.get(value, _sheet_value(value))
        return f"俯仰惯量口径 = {explained_val}"
    spec = scalar_spec.get(key)
    unit = spec[1] if spec and spec[1] and spec[1] != "1" else ""
    if _is_finite_number(value):
        val_text = f"{value:g}" if abs(float(value)) < 1e-3 and float(value) != 0 else _fmt_num(value, decimals=6)
    else:
        val_text = str(_sheet_value(value))
    unit_tail = f" {unit}" if unit else ""
    if gloss:
        return f"{key} ({gloss}) = {val_text}{unit_tail}"
    return f"{key} = {val_text}{unit_tail}"


def _format_chassis_comp_summary(params: dict) -> str | None:
    comp = compute_chassis_mass_inertia(params)
    if comp["chassis_cm_x"] is None:
        return None
    parts = [
        f"质心补偿 cmX={_fmt_num(comp['chassis_cm_x'])} m, cmZ={_fmt_num(comp['chassis_cm_z'])} m"
        "（抵消轮组/机构偏置，保持整车初态质心在原点）"
    ]
    net_iy = comp["chassis_net_pitch_inertia"]
    if net_iy is not None:
        deduct_terms = []
        if comp["inertia_basis"] == "轮组锁定":
            deduct_terms.append(f"轮自转 {_fmt_num(comp['wheel_spin_inertia'])}")
        deduct_terms.append(f"子体平行轴 {_fmt_num(comp['subbody_steiner_inertia'])}")
        if comp["mechanism_self_inertia"] and comp["mechanism_self_inertia"] > 0:
            deduct_terms.append(f"机构自惯量 {_fmt_num(comp['mechanism_self_inertia'])}")
        if comp["chassis_cm_steiner_inertia"] and comp["chassis_cm_steiner_inertia"] > 1e-6:
            deduct_terms.append(f"车架质心偏置 {_fmt_num(comp['chassis_cm_steiner_inertia'])}")
        if net_iy <= MIN_CHASSIS_PITCH_INERTIA:
            parts.append(
                f"车架净惯量不足（{_fmt_num(net_iy)} kg·m² ≤ 0；整车 {_fmt_num(comp['target_pitch_inertia'])} − "
                + " − ".join(deduct_terms) + "）"
            )
        else:
            parts.append(
                f"车架净俯仰惯量 I_chassis={_fmt_num(net_iy)} kg·m²"
                f"（整车 {_fmt_num(comp['target_pitch_inertia'])} − " + " − ".join(deduct_terms) + "）"
            )
    return "\n".join(parts)


def format_model_param_rows(
    params: dict,
    scalar_spec: dict,
    *,
    hide_redundant_planar_keys: bool = False,
) -> list[tuple[str, Any]]:
    """统一服务终端 --brief 与审阅 Excel「设计参数」页的参数渲染；纯平铺旧参数输出逐字不变。"""
    has_structured = any(key in params for key in STRUCTURED_KEYS)
    if not has_structured:
        rows: list[tuple[str, Any]] = []
        for key, value in params.items():
            spec = scalar_spec.get(key)
            unit_label = f" ({spec[1]})" if spec and spec[1] and spec[1] != "1" else ""
            rows.append((f"{key}{unit_label}", _sheet_value(value)))
        return rows

    rows = []
    explained: set[str] = set()

    if "轮组" in params or "机构" in params:
        rows.append(("拓扑结构", format_topology_tree(params)))
        rows.append(("质量拆分", _format_mass_summary(params)))
        comp_text = _format_chassis_comp_summary(params)
        if comp_text is not None:
            rows.append(("车架净参补偿", comp_text))

    if "轮组" in params:
        raw_wheels = params.get("轮组")
        if isinstance(raw_wheels, list) and raw_wheels:
            kin_map = compute_initial_wheel_kinematics(params)
            wheel_blocks = [
                _format_wheel_block(w, kin_map, explained) if isinstance(w, dict) else f"无效轮组项：{_sheet_value(w)}"
                for w in raw_wheels
            ]
            rows.append((f"轮组清单（{len(raw_wheels)} 组）", "\n\n".join(wheel_blocks)))
        else:
            rows.append(("轮组清单", "空或格式无效（至少需 1 组轮组）"))

    if "机构" in params:
        raw_mechs = params.get("机构")
        if isinstance(raw_mechs, list):
            if raw_mechs:
                mech_blocks = [
                    _format_mech_block(m, explained, show_servo_gain=hide_redundant_planar_keys)
                    if isinstance(m, dict)
                    else f"无效机构项：{_sheet_value(m)}"
                    for m in raw_mechs
                ]
                rows.append((f"机构清单（{len(raw_mechs)} 组）", "\n\n".join(mech_blocks)))
            else:
                rows.append(("机构清单", "无活动机构（固定轮构型）"))
        else:
            rows.append(("机构清单", "格式无效（须为数组）"))

    if "地形" in params:
        rows.append(("地形摘要", _format_terrain_summary(params["地形"])))

    is_multibody = isinstance(params.get("轮组"), list) and len(params["轮组"]) > 0
    should_hide_planar = hide_redundant_planar_keys and is_multibody

    vehicle_lines: list[str] = []
    solver_lines: list[str] = []
    hidden_planar_keys: list[str] = []
    for key, value in params.items():
        if key in STRUCTURED_KEYS:
            continue
        if should_hide_planar and key in REDUNDANT_PLANAR_WHEEL_KEYS:
            hidden_planar_keys.append(key)
            continue
        line = _format_scalar_line(key, value, scalar_spec)
        if key in _SOLVER_SCALAR_KEYS:
            solver_lines.append(line)
        else:
            vehicle_lines.append(line)

    if vehicle_lines:
        rows.append(("整车与接触参数", "\n".join(vehicle_lines)))
    if hidden_planar_keys:
        rows.append((
            "冗余旧平面轴位键",
            f"已由上方结构化「轮组」为准，忽略 {len(hidden_planar_keys)} 项冗余旧平面轴位/轮径键"
            f"（{'、'.join(hidden_planar_keys)}；完整原值保留于审阅 Excel 与终端摘录）",
        ))
    if solver_lines:
        rows.append(("仿真求解设置", "\n".join(solver_lines)))

    return rows
