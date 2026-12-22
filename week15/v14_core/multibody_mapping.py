"""V13 M3 通用多体入模映射：对接 multibody_schema，确定性生成 confirmed_multibody_v1 映射要求。"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import math
import re
from typing import Any

if __package__:
    from .design_contract import MODEL_PARAM_SPEC
    from .design_tools import IDENTIFIER, NUMBER, finite, same_number
    from .multibody_schema import (
        CHASSIS_MOUNTS,
        MIN_CHASSIS_NET_MASS_KG,
        MIN_CHASSIS_PITCH_INERTIA,
        NOSE_WHEEL_NAME_RE,
        PRISMATIC_DEFAULTS,
        RESERVED_IDS,
        REVOLUTE_DEFAULTS,
        SERVO_GAIN_POLICIES,
        SERVO_GAIN_POLICY_LEGACY,
        SERVO_GAIN_POLICY_RATED,
        STRUCTURED_KEYS,
        WHEEL_DEFAULTS,
        classify_auxiliary_wheel_ids,
        compute_chassis_mass_inertia,
        default_prismatic_kv,
        default_revolute_kw,
        evaluate_terrain_profile,
        is_explicit_flat_terrain,
        normalize_wheel_role,
        table_step_count,
        validate_structured_model_params,
    )
else:
    from design_contract import MODEL_PARAM_SPEC
    from design_tools import IDENTIFIER, NUMBER, finite, same_number
    from multibody_schema import (
        CHASSIS_MOUNTS,
        MIN_CHASSIS_NET_MASS_KG,
        MIN_CHASSIS_PITCH_INERTIA,
        NOSE_WHEEL_NAME_RE,
        PRISMATIC_DEFAULTS,
        RESERVED_IDS,
        REVOLUTE_DEFAULTS,
        SERVO_GAIN_POLICIES,
        SERVO_GAIN_POLICY_LEGACY,
        SERVO_GAIN_POLICY_RATED,
        STRUCTURED_KEYS,
        WHEEL_DEFAULTS,
        classify_auxiliary_wheel_ids,
        compute_chassis_mass_inertia,
        default_prismatic_kv,
        default_revolute_kw,
        evaluate_terrain_profile,
        is_explicit_flat_terrain,
        normalize_wheel_role,
        table_step_count,
        validate_structured_model_params,
    )


MULTIBODY_SCHEMA = "confirmed_multibody_v1"

# 与 modules/V13MultiBody.mo WheelContactUnit 冻结默认值 1-to-1 对齐
WHEEL_CONTACT_DEFAULTS = {
    "contactK": 6.0e4,
    "contactC": 1200.0,
    "frictionMu": 0.90,
    "slipScale": 0.02,
}

AUDIT_TOTAL_KEYS = (
    "bodyMass",
    "targetPitchInertia",
    "inertiaBasis",
    "wheelsMass",
    "mechanismsMass",
    "chassisNetMass",
    "chassisCmX",
    "chassisCmZ",
    "wheelSpinInertia",
    "subbodySteinerInertia",
    "mechanismSelfInertia",
    "chassisCmSteinerInertia",
    "chassisNetPitchInertia",
)

BODY_OUTPUTS = ("xBody", "zBody", "pitch", "vx", "vz", "pitchRate")
LEDGER_OUTPUTS = ("mechanicalEnergy", "driveWork", "dissipatedEnergy", "energyResidual", "energyResidualRatio")
REDLINE_OUTPUTS = ("maxCenterIntrusion", "maxCompressionRatio", "maxStopPenetration")
WHEEL_OUTPUT_SUFFIXES = (
    "x",
    "z",
    "vx",
    "omegaCW",
    "relOmega",
    "supportStep",
    "topSupport",
    "contactX",
    "contactZ",
    "contactUp",
    "contactNormal",
    "compression",
    "compressionRatio",
    "centerIntrusion",
    "driveTorque",
)
PRISMATIC_OUTPUT_SUFFIXES = ("s", "v", "fDrive", "stopPenetration")
REVOLUTE_OUTPUT_SUFFIXES = ("phiDeg", "w", "tauDrive", "stopTipPenetration")

_FORBIDDEN_NAMES = (
    frozenset(RESERVED_IDS)
    | frozenset({"quantity", "faces", "levels", "totalVehicleMass", "MB", "Modelica", "V13MultiBody", "V13Planar"})
)
_LEGACY_STAIR_SCALARS = (
    "stepCount",
    "stepRise",
    "stepRun",
    "stepDrop",
    "firstRiserX",
    "firstDropX",
    "topLanding",
    "downEntryX",
    "lastRise19",
    "lastRise20",
    "gap19",
    "gap20",
)
_UNSUPPORTED_LEGACY_STAIR_SCALARS = (
    "stepDrop",
    "firstDropX",
    "downEntryX",
    "lastRise19",
    "lastRise20",
    "gap19",
    "gap20",
)
_CLOSURE_TOL = 1e-9
_SOLVER_RE = re.compile(r"(?:\b[Dd][Aa][Ss][Ss][Ll]\b|变步长隐式(?:求解器|积分|DAE))")


class MultibodyMappingError(ValueError):
    """通用多体映射失败，携带结构化阻断原因清单（兼容 ValueError）。"""

    def __init__(self, message_or_reasons: str | list[Any], message: str | None = None):
        if isinstance(message_or_reasons, list):
            self.reasons = [
                item if isinstance(item, dict) else {"code": "multibody_mapping_error", "detail": str(item)}
                for item in message_or_reasons
            ]
            if message is None:
                message = "；".join(str(item.get("detail") or item) for item in self.reasons) or "通用多体映射失败。"
        else:
            msg = str(message_or_reasons)
            self.reasons = [{"code": "multibody_mapping_error", "detail": msg}]
            message = message or msg
        super().__init__(message)


def has_any_structured_key(params: Any) -> bool:
    """判断入模数值参数是否包含任一中文结构化键（轮组 / 机构 / 地形）。"""
    return isinstance(params, dict) and any(key in params for key in STRUCTURED_KEYS)


def has_structured_multibody(params: Any) -> bool:
    """判断入模数值参数是否包含有效非空数组形式的「轮组」。"""
    if not isinstance(params, dict) or "轮组" not in params:
        return False
    wheels = params.get("轮组")
    return isinstance(wheels, list) and len(wheels) > 0


def has_terrain_only_structured_key(params: Any) -> bool:
    """判断入模数值参数在结构化键中是否仅含「地形」（不含「轮组」与「机构」）。"""
    return (
        isinstance(params, dict)
        and "地形" in params
        and "轮组" not in params
        and "机构" not in params
    )


def verify_planar_terrain_equivalence(terrain: Any, planar_parameters: dict[str, Any]) -> None:
    """核验仅含「地形」的经典平面方案折线与 V13Planar 镜像楼梯参数化折线严格等价，杜绝静默丢地形。"""
    try:
        profile = evaluate_terrain_profile(terrain)
    except ValueError as exc:
        raise MultibodyMappingError(f"入模数值参数.{exc}") from exc

    required = (
        "stepCount", "stepRise", "stepRun", "lastRise19", "lastRise20",
        "gap19", "gap20", "firstRiserX", "downEntryX",
    )
    if not isinstance(planar_parameters, dict) or any(k not in planar_parameters for k in required):
        raise MultibodyMappingError("V13Planar 映射缺少镜像楼梯参数，无法核验结构化「地形」等价性。")

    count = int(planar_parameters["stepCount"])
    rises = [float(planar_parameters["stepRise"])] * (count - 2) + [
        float(planar_parameters["lastRise19"]),
        float(planar_parameters["lastRise20"]),
    ]
    gaps = [float(planar_parameters["stepRun"])] * (count - 3) + [
        float(planar_parameters["gap19"]),
        float(planar_parameters["gap20"]),
    ]
    ascent_faces = [float(planar_parameters["firstRiserX"])]
    for gap in gaps:
        ascent_faces.append(ascent_faces[-1] + gap)
    down_entry_x = float(planar_parameters["downEntryX"])
    down_faces = [down_entry_x + (ascent_faces[-1] - fx) for fx in reversed(ascent_faces)]
    expected_faces = ascent_faces + down_faces

    ascent_levels = [0.0]
    for rise in rises:
        ascent_levels.append(ascent_levels[-1] + rise)
    expected_levels = ascent_levels + ascent_levels[-2::-1]

    got_faces = profile["faces"]
    got_levels = profile["levels"]
    if (
        len(got_faces) != len(expected_faces)
        or len(got_levels) != len(expected_levels)
        or any(not math.isclose(a, b, rel_tol=1e-6, abs_tol=1e-6) for a, b in zip(got_faces, expected_faces))
        or any(not math.isclose(a, b, rel_tol=1e-6, abs_tol=1e-6) for a, b in zip(got_levels, expected_levels))
    ):
        raise MultibodyMappingError(
            f"入模数值参数仅含「地形」块（{len(got_faces)} 立面），与 V13Planar 镜像楼梯折线"
            f"（{len(expected_faces)} 立面）不一致，无法无损路由至 V13Planar；请补充非空「轮组」数组走通用多体路径。"
        )


def _clean_float(value: float | int) -> float:
    val = float(value)
    return 0.0 if val == 0.0 else val


def _extract_valid_nums(
    params: dict,
    issues: list[str],
    field_map: dict | None = None,
) -> dict[str, Decimal]:
    tbl_sc = table_step_count(field_map)
    explicit_flat = is_explicit_flat_terrain(params)
    valid_nums: dict[str, Decimal] = {}
    for key, value in params.items():
        if key in ("俯仰惯量口径", "求解器", *STRUCTURED_KEYS):
            continue
        if not finite(value):
            issues.append(f"入模数值参数.{key}须为有限数值（收到 {value!r}）")
            continue
        try:
            dec = Decimal(str(value))
        except InvalidOperation:
            issues.append(f"入模数值参数.{key}不是合法十进制数值（收到 {value!r}）")
            continue
        rule = MODEL_PARAM_SPEC.get(key)
        if rule is not None:
            kind, _ = rule
            if kind == "int_positive":
                if type(value) is not int or value < 1:
                    issues.append(f"入模数值参数.{key}须为正整数（收到 {value!r}）")
                    continue
            elif kind == "int_nonnegative":
                if type(value) is not int or value < 0:
                    issues.append(f"入模数值参数.{key}须为非负整数（爬楼工况须为正整数，收到 {value!r}）")
                    continue
                if key == "stepCount" and value == 0:
                    if tbl_sc is not None and tbl_sc >= 1:
                        issues.append(
                            f"入模数值参数.stepCount 为 0，但字段清单「连续台阶数」为 {tbl_sc.normalize()} 级（爬楼工况），"
                            "禁止接受 stepCount=0 或静默退化为平地"
                        )
                        continue
                    if not explicit_flat:
                        issues.append(
                            "入模数值参数.stepCount 仅在纯平地工况（地形显式为平地 nFaces=0）时允许为 0，"
                            "其余须为正整数（收到 0）"
                        )
                        continue
            elif kind == "positive" and dec <= 0:
                issues.append(f"入模数值参数.{key}须为正数（收到 {value!r}）")
                continue
            elif kind == "nonnegative" and dec < 0:
                issues.append(f"入模数值参数.{key}须为非负数（收到 {value!r}）")
                continue
        valid_nums[key] = dec
    return valid_nums


def _resolve_terrain(
    params: dict,
    field_map: dict | None = None,
) -> tuple[str, dict[str, Any], dict[str, float | int], dict[str, dict[str, Any]]]:
    """按 multibody_schema 同口径解析地形，返回 (terrain_type, profile, anchor_params, anchor_sources)。"""
    tbl_sc = table_step_count(field_map)
    if "地形" in params:
        try:
            profile = evaluate_terrain_profile(params["地形"])
        except ValueError as exc:
            raise MultibodyMappingError(f"入模数值参数.{exc}") from exc
        terrain_type = "平地" if len(profile["faces"]) == 0 else str(profile["type"])
        if len(profile["faces"]) == 0 and tbl_sc is not None and tbl_sc >= 1:
            raise MultibodyMappingError(
                f"字段清单「连续台阶数」为 {tbl_sc.normalize()} 级（爬楼工况），禁止将地形退化为纯平地（nFaces=0）。"
            )
        src_prefix = "入模数值参数.地形"
    else:
        present_legacy = [k for k in _LEGACY_STAIR_SCALARS if k in params]
        if present_legacy:
            unsupported_legacy = [k for k in _UNSUPPORTED_LEGACY_STAIR_SCALARS if k in params]
            top_landing_ok = (
                "topLanding" not in params
                or (finite(params["topLanding"]) and float(params["topLanding"]) > 0.0)
            )
            can_lossless = (
                not unsupported_legacy
                and top_landing_ok
                and finite(params.get("firstRiserX"))
                and type(params.get("stepCount")) is int and params["stepCount"] >= 1
                and finite(params.get("stepRise")) and float(params["stepRise"]) > 0.0
                and finite(params.get("stepRun")) and float(params["stepRun"]) > 0.0
            )
            if not can_lossless:
                reasons = []
                if unsupported_legacy:
                    reasons.append("含无法由标准等阶旧标量无损表达的字段：" + "、".join(unsupported_legacy))
                if not top_landing_ok:
                    reasons.append(f"topLanding 无效（收到 {params.get('topLanding')!r}）")
                missing_std = [
                    k for k in ("firstRiserX", "stepCount", "stepRise", "stepRun")
                    if k not in params
                ]
                if missing_std:
                    reasons.append("缺少必需标量：" + "、".join(missing_std))
                detail = "；".join(reasons) if reasons else "旧楼梯标量取值不合法"
                raise MultibodyMappingError(
                    f"入模数值参数省略「地形」块但包含旧楼梯标量（{'、'.join(present_legacy)}），"
                    f"无法无损构造折线地形（{detail}），拒绝静默退化为平地；请显式填写「地形」块。"
                )
            first_x = float(params["firstRiserX"])
            n_steps = int(params["stepCount"])
            rise = float(params["stepRise"])
            run = float(params["stepRun"])
            if "topLanding" in params:
                raw_terrain = {
                    "类型": "双向对称",
                    "firstRiserX": first_x,
                    "landingRun": float(params["topLanding"]),
                    "stepCount": n_steps,
                    "stepRise": rise,
                    "stepRun": run,
                }
            else:
                raw_terrain = {
                    "类型": "纯上",
                    "firstRiserX": first_x,
                    "stepCount": n_steps,
                    "stepRise": rise,
                    "stepRun": run,
                }
            try:
                profile = evaluate_terrain_profile(raw_terrain)
            except ValueError as exc:
                raise MultibodyMappingError(f"旧标量楼梯地形构造失败：{exc}") from exc
            terrain_type = str(profile["type"])
            src_prefix = "入模数值参数(旧标量楼梯)"
        else:
            if tbl_sc is not None and tbl_sc >= 1:
                raise MultibodyMappingError(
                    f"字段清单「连续台阶数」为 {tbl_sc.normalize()} 级（爬楼工况），但入模数值参数缺少「地形」块与完整楼梯标量，"
                    "拒绝静默退化为平地；请显式填写「地形」块。"
                )
            profile = {
                "type": "平地",
                "faces": [],
                "levels": [0.0],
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
                "start_z": 0.0,
                "end_z": 0.0,
                "peak_z": 0.0,
                "min_z": 0.0,
            }
            terrain_type = "平地"
            src_prefix = "默认平地兜底"

    faces = [_clean_float(x) for x in profile["faces"]]
    levels = [_clean_float(z) for z in profile["levels"]]
    if len(levels) != len(faces) + 1:
        raise MultibodyMappingError(f"地形折线长度异常：levels={len(levels)}，预期 len(faces)+1={len(faces) + 1}")
    for idx in range(1, len(faces)):
        if faces[idx] <= faces[idx - 1]:
            raise MultibodyMappingError(f"地形 faces 须严格递增（第 {idx} 项 {faces[idx - 1]} >= {faces[idx]}）")

    anchors: dict[str, float | int] = {}
    anchor_sources: dict[str, dict[str, Any]] = {}

    def put_anchor(name: str, value: float | int, unit: str, note: str) -> None:
        anchors[name] = int(value) if type(value) is int else _clean_float(value)
        anchor_sources[name] = {
            "field": src_prefix,
            "literal": str(anchors[name]),
            "unit": unit,
            "scale": "1",
            "quote": f"{src_prefix}.{note}={anchors[name]}",
            "structured": True,
        }

    put_anchor("nFaces", len(faces), "1", "nFaces")
    put_anchor("terrainStartZ", levels[0], "m", "start_z")
    put_anchor("terrainEndZ", levels[-1], "m", "end_z")
    put_anchor("terrainPeakZ", max(levels), "m", "peak_z")

    if terrain_type == "纯上":
        if profile["step_count"] is not None:
            put_anchor("stepCount", int(profile["step_count"]), "1", "stepCount")
        if profile["first_riser_x"] is not None:
            put_anchor("firstRiserX", float(profile["first_riser_x"]), "m", "firstRiserX")
        if profile["uniform_rise"] is not None:
            put_anchor("stepRise", float(profile["uniform_rise"]), "m", "stepRise")
        if profile["uniform_run"] is not None:
            put_anchor("stepRun", float(profile["uniform_run"]), "m", "stepRun")
    elif terrain_type == "纯下":
        if profile["step_count"] is not None:
            put_anchor("stepCount", int(profile["step_count"]), "1", "stepCount")
        if profile["first_drop_x"] is not None:
            put_anchor("firstDropX", float(profile["first_drop_x"]), "m", "firstDropX")
        if profile["uniform_rise"] is not None:
            put_anchor("stepDrop", float(profile["uniform_rise"]), "m", "stepDrop")
        if profile["uniform_run"] is not None:
            put_anchor("stepRun", float(profile["uniform_run"]), "m", "stepRun")
    elif terrain_type == "双向对称":
        if profile["step_count"] is not None:
            put_anchor("stepCount", int(profile["step_count"]), "1", "stepCount")
        if profile["first_riser_x"] is not None:
            put_anchor("firstRiserX", float(profile["first_riser_x"]), "m", "firstRiserX")
        if profile["down_entry_x"] is not None:
            put_anchor("firstDropX", float(profile["down_entry_x"]), "m", "down_entry_x")
        if profile["landing_run"] is not None:
            put_anchor("landingRun", float(profile["landing_run"]), "m", "landingRun")
        if profile["uniform_rise"] is not None:
            put_anchor("stepRise", float(profile["uniform_rise"]), "m", "stepRise")
        if profile["uniform_run"] is not None:
            put_anchor("stepRun", float(profile["uniform_run"]), "m", "stepRun")
    elif terrain_type == "双向非对称":
        if profile["step_count"] is not None:
            put_anchor("stepCount", int(profile["step_count"]), "1", "stepCount")
        if profile["first_riser_x"] is not None:
            put_anchor("firstRiserX", float(profile["first_riser_x"]), "m", "firstRiserX")
        if profile["down_entry_x"] is not None:
            put_anchor("firstDropX", float(profile["down_entry_x"]), "m", "down_entry_x")
        if profile["landing_run"] is not None:
            put_anchor("landingRun", float(profile["landing_run"]), "m", "landingRun")

    normalized_profile = {
        **profile,
        "type": terrain_type,
        "faces": faces,
        "levels": levels,
        "start_z": levels[0],
        "end_z": levels[-1],
        "peak_z": max(levels),
        "min_z": min(levels),
    }
    return terrain_type, normalized_profile, anchors, anchor_sources


def _extract_settings(candidate: dict, params: dict) -> dict[str, float | int]:
    """沿用 design_generation / planar_mapping 口径提取仿真求解设置并校验区间一致性。"""
    if "求解器" in params:
        solver_val = params["求解器"]
        if not isinstance(solver_val, str) or not _SOLVER_RE.search(solver_val):
            raise MultibodyMappingError(
                f"入模数值参数.求解器不受支持（收到 {solver_val!r}，须为 DASSL 或变步长隐式求解器）。"
            )

    defaults = {
        "stop_time_s": 300.0,
        "output_interval_s": 0.01,
        "max_step_s": 0.002,
        "tolerance": 1e-5,
    }
    parsed: dict[str, float] = {}
    for key in defaults:
        if key in params:
            raw_val = params[key]
            if not finite(raw_val) or float(raw_val) <= 0.0:
                raise MultibodyMappingError(f"入模数值参数.{key}须为有限正数（收到 {raw_val!r}）。")
            parsed[key] = float(raw_val)

    if len(parsed) < len(defaults):
        if __package__:
            from .planar_mapping import PUNCTUATION, SOLVER, _normalize_sci_text, quantity
        else:
            from planar_mapping import PUNCTUATION, SOLVER, _normalize_sci_text, quantity

        solver_text = None
        for row in candidate.get("字段清单", []):
            if isinstance(row, dict) and row.get("字段名") == SOLVER and isinstance(row.get("候选值"), str):
                solver_text = row["候选值"]
                break
        if solver_text:
            prepped = _normalize_sci_text(solver_text).translate(PUNCTUATION)

            def _parse_measured(prefix: str, scales: dict[str, str]) -> float | None:
                hits = tuple(re.finditer(prefix + quantity(scales), prepped))
                if len(hits) != 1:
                    return None
                literal, unit = hits[0].groups()
                try:
                    val = float(Decimal(literal) * Decimal(scales[unit]))
                except (InvalidOperation, ValueError):
                    return None
                return val if math.isfinite(val) and val > 0.0 else None

            if "stop_time_s" not in parsed:
                val = _parse_measured(r"观察窗\s*(?:[=:为约]\s*)?0\s*-\s*", {"s": "1"})
                if val is not None:
                    parsed["stop_time_s"] = val
            if "output_interval_s" not in parsed:
                val = _parse_measured(r"(?:输出|采样)间隔\s*(?:[=:为约]\s*)?", {"s": "1", "ms": ".001"})
                if val is not None:
                    parsed["output_interval_s"] = val
            if "max_step_s" not in parsed:
                val = _parse_measured(r"最大(?:内部|积分)?步长\s*(?:[=:为约]\s*)?", {"s": "1", "ms": ".001"})
                if val is not None:
                    parsed["max_step_s"] = val
            if "tolerance" not in parsed:
                rel_hits = tuple(re.finditer(rf"相对容差\s*(?:[=:为约]\s*)?({NUMBER})(?![.\d])", prepped))
                hits = rel_hits if len(rel_hits) == 1 else tuple(
                    re.finditer(rf"(?<!绝对)容差\s*(?:[=:为约]\s*)?({NUMBER})(?![.\d])", prepped)
                )
                if len(hits) == 1:
                    try:
                        val = float(Decimal(hits[0].group(1)))
                    except (InvalidOperation, ValueError):
                        val = None
                    if val is not None and math.isfinite(val) and val > 0.0:
                        parsed["tolerance"] = val

    stop_time_s = parsed.get("stop_time_s", defaults["stop_time_s"])
    output_interval_s = parsed.get("output_interval_s", defaults["output_interval_s"])
    max_step_s = parsed.get("max_step_s", defaults["max_step_s"])
    tolerance = parsed.get("tolerance", defaults["tolerance"])

    if max_step_s > output_interval_s:
        raise MultibodyMappingError(
            f"仿真设置无效：max_step_s（{max_step_s}）须不大于 output_interval_s（{output_interval_s}）。"
        )
    intervals = int(round(stop_time_s / output_interval_s))
    if intervals < 2 or not same_number(output_interval_s, stop_time_s / intervals):
        raise MultibodyMappingError(
            f"仿真设置无效：观察窗 stop_time_s（{stop_time_s}）须恰含至少 2 个整数倍的 output_interval_s（{output_interval_s}）。"
        )
    return {
        "stop_time_s": _clean_float(stop_time_s),
        "output_interval_s": _clean_float(output_interval_s),
        "intervals": intervals,
        "tolerance": _clean_float(tolerance),
        "max_step_s": _clean_float(max_step_s),
    }


def verify_audit_totals(
    audit_totals: Any,
    parameters: dict[str, Any] | None = None,
    *,
    tol: float = _CLOSURE_TOL,
) -> None:
    """硬检整车质量扣减、质心偏置与 Steiner 俯仰惯量拆分闭合（容差 1e-9）。"""
    if not isinstance(audit_totals, dict):
        raise MultibodyMappingError("audit_totals 缺失或格式无效。")
    missing_keys = [k for k in AUDIT_TOTAL_KEYS if k not in audit_totals]
    if missing_keys:
        raise MultibodyMappingError("audit_totals 缺少必需字段：" + "、".join(missing_keys))

    basis = audit_totals["inertiaBasis"]
    if basis not in ("轮组锁定", "不含轮组自转"):
        raise MultibodyMappingError(f"audit_totals.inertiaBasis 无效：{basis!r}")

    for key in AUDIT_TOTAL_KEYS:
        if key == "inertiaBasis":
            continue
        if not finite(audit_totals[key]):
            raise MultibodyMappingError(f"audit_totals.{key} 须为有限数值（收到 {audit_totals[key]!r}）。")

    body_mass = float(audit_totals["bodyMass"])
    wheels_mass = float(audit_totals["wheelsMass"])
    mechs_mass = float(audit_totals["mechanismsMass"])
    net_mass = float(audit_totals["chassisNetMass"])
    cm_x = float(audit_totals["chassisCmX"])
    cm_z = float(audit_totals["chassisCmZ"])
    target_iy = float(audit_totals["targetPitchInertia"])
    wheel_spin = float(audit_totals["wheelSpinInertia"])
    subbody_steiner = float(audit_totals["subbodySteinerInertia"])
    mech_self = float(audit_totals["mechanismSelfInertia"])
    cm_steiner = float(audit_totals["chassisCmSteinerInertia"])
    net_iy = float(audit_totals["chassisNetPitchInertia"])

    if body_mass <= 0.0 or net_mass <= MIN_CHASSIS_NET_MASS_KG:
        raise MultibodyMappingError(f"车架净重不足：bodyMass={body_mass}, chassisNetMass={net_mass}")
    if wheels_mass < 0.0 or mechs_mass < 0.0:
        raise MultibodyMappingError("轮组或机构质量不能为负。")
    if target_iy <= 0.0 or net_iy <= MIN_CHASSIS_PITCH_INERTIA:
        raise MultibodyMappingError(f"车架净俯仰惯量不足：targetPitchInertia={target_iy}, chassisNetPitchInertia={net_iy}")
    if any(val < -tol for val in (wheel_spin, subbody_steiner, mech_self, cm_steiner)):
        raise MultibodyMappingError("惯量拆分子项不能为负。")

    mass_err = abs((net_mass + wheels_mass + mechs_mass) - body_mass)
    if mass_err > tol:
        raise MultibodyMappingError(
            f"质量扣减闭合偏差超限（|{net_mass} + {wheels_mass} + {mechs_mass} - {body_mass}| = {mass_err:.3e} > {tol}）。"
        )

    expected_cm_steiner = net_mass * (cm_x * cm_x + cm_z * cm_z)
    cm_steiner_err = abs(cm_steiner - expected_cm_steiner)
    if cm_steiner_err > tol:
        raise MultibodyMappingError(
            f"车架质心偏置 Steiner 项闭合偏差超限（差值 {cm_steiner_err:.3e} > {tol}）。"
        )

    reconstructed_iy = net_iy + subbody_steiner + mech_self + cm_steiner + (wheel_spin if basis == "轮组锁定" else 0.0)
    inertia_err = abs(reconstructed_iy - target_iy)
    if inertia_err > tol:
        raise MultibodyMappingError(
            f"俯仰惯量 Steiner 闭合偏差超限（|{reconstructed_iy} - {target_iy}| = {inertia_err:.3e} > {tol}）。"
        )

    if isinstance(parameters, dict):
        for param_key, audit_key in (
            ("chassisMass", "chassisNetMass"),
            ("chassisPitchInertia", "chassisNetPitchInertia"),
            ("chassisCmX", "chassisCmX"),
            ("chassisCmZ", "chassisCmZ"),
        ):
            if param_key not in parameters or not finite(parameters[param_key]):
                raise MultibodyMappingError(f"parameters 缺少有效车架净参：{param_key}")
            if abs(float(parameters[param_key]) - float(audit_totals[audit_key])) > tol:
                raise MultibodyMappingError(
                    f"parameters.{param_key}（{parameters[param_key]}）与 audit_totals.{audit_key}（{audit_totals[audit_key]}）不一致。"
                )


def _check_identifier_collisions(
    component_ids: list[str],
    internal_names: list[str],
    param_names: list[str],
    output_names: list[str],
) -> None:
    """硬检全部部件 id、内部骨架名、parameters 与 outputs 合法、无重名且不含 quantity 或保留字。"""
    seen: dict[str, str] = {}
    groups = (
        ("部件id", component_ids),
        ("骨架内部符号", internal_names),
        ("parameters", param_names),
        ("outputs", output_names),
    )
    for group_label, names in groups:
        for name in names:
            if not isinstance(name, str) or not IDENTIFIER.fullmatch(name):
                raise MultibodyMappingError(f"{group_label} 含非法标识符：{name!r}")
            if name in _FORBIDDEN_NAMES:
                raise MultibodyMappingError(f"{group_label} 使用了禁用或保留标识符：{name!r}")
            if name in seen:
                raise MultibodyMappingError(
                    f"命名空间冲突：{group_label} 中的 {name!r} 与 {seen[name]} 重复。"
                )
            seen[name] = group_label


def extract_multibody_mapping(
    version: dict,
    snapshot: dict | None = None,
    *,
    servo_gain_policy: str = SERVO_GAIN_POLICY_RATED,
) -> dict[str, Any]:
    """将已确认的中文结构化入模参数确定性映射为 confirmed_multibody_v1 映射要求。"""
    del snapshot  # 预留与 planar_mapping 相同签名的入参
    if servo_gain_policy not in SERVO_GAIN_POLICIES:
        raise MultibodyMappingError(
            f"不支持的伺服增益策略：{servo_gain_policy!r}"
            f"（须为 {SERVO_GAIN_POLICY_RATED!r} 或 {SERVO_GAIN_POLICY_LEGACY!r}）。"
        )
    if not isinstance(version, dict):
        raise MultibodyMappingError("version 须为字典对象。")
    candidate = version["整车候选"] if "整车候选" in version else version
    if not isinstance(candidate, dict):
        raise MultibodyMappingError("整车候选须为字典对象。")

    params = candidate.get("入模数值参数")
    if not isinstance(params, dict):
        raise MultibodyMappingError("确认设计缺少对象类型的「入模数值参数」，无法进入通用多体映射。")

    if not has_structured_multibody(params):
        if has_terrain_only_structured_key(params):
            raise MultibodyMappingError(
                "入模数值参数仅含「地形」而缺少有效非空「轮组」数组，无法进入通用多体映射（经典平面构型应走 V13Planar 路径）。"
            )
        if has_any_structured_key(params):
            raise MultibodyMappingError("入模数值参数包含「机构」或空/无效「轮组」，但缺少有效非空「轮组」数组，拒绝静默降级。")
        raise MultibodyMappingError("入模数值参数缺少有效非空「轮组」数组。")

    # 1. 调用 M2 multibody_schema 完整校验
    fields = candidate.get("字段清单")
    field_map = (
        {
            row["字段名"]: row
            for row in fields
            if isinstance(row, dict) and isinstance(row.get("字段名"), str)
        }
        if isinstance(fields, list)
        else {}
    )
    issues: list[str] = []
    valid_nums = _extract_valid_nums(params, issues, field_map)
    validate_structured_model_params(params, field_map, valid_nums, issues)
    if issues:
        raise MultibodyMappingError(issues)

    # 2. 检查通用多体必需的整车总重、俯仰惯量口径/取值与初态高度
    if "俯仰惯量口径" in params:
        inertia_basis_raw = params["俯仰惯量口径"]
        if inertia_basis_raw not in ("轮组锁定", "不含轮组自转"):
            raise MultibodyMappingError(
                f"入模数值参数.俯仰惯量口径无效（收到 {inertia_basis_raw!r}，须为「轮组锁定」或「不含轮组自转」）。"
            )
    if "bodyMass" not in valid_nums or float(valid_nums["bodyMass"]) <= 0.0:
        raise MultibodyMappingError("入模数值参数缺少正数 bodyMass（整车含载总质量）。")
    if not (
        ("lockedPitchInertia" in valid_nums and float(valid_nums["lockedPitchInertia"]) > 0.0)
        or ("pitchInertia" in valid_nums and float(valid_nums["pitchInertia"]) > 0.0)
    ):
        raise MultibodyMappingError("入模数值参数缺少正数 pitchInertia 或 lockedPitchInertia。")
    if "initialBodyZ" not in valid_nums:
        raise MultibodyMappingError("入模数值参数缺少 initialBodyZ（车架参考原点初始高度）。")

    # 3. 计算车架净重、质心补偿与 Steiner 净惯量，并硬检 1e-9 闭合
    comp = compute_chassis_mass_inertia(params)
    if (
        not comp.get("kinematics_complete")
        or comp.get("chassis_net_mass") is None
        or comp.get("chassis_cm_x") is None
        or comp.get("chassis_cm_z") is None
        or comp.get("chassis_net_pitch_inertia") is None
        or comp.get("inertia_basis") is None
        or comp.get("target_pitch_inertia") is None
    ):
        raise MultibodyMappingError("车架净参及 Steiner 惯量计算不完整，请检查轮组/机构拓扑与质量惯量参数。")

    audit_totals = {
        "bodyMass": _clean_float(comp["body_mass"]),
        "targetPitchInertia": _clean_float(comp["target_pitch_inertia"]),
        "inertiaBasis": str(comp["inertia_basis"]),
        "wheelsMass": _clean_float(comp["wheels_mass"]),
        "mechanismsMass": _clean_float(comp["mechanisms_mass"]),
        "chassisNetMass": _clean_float(comp["chassis_net_mass"]),
        "chassisCmX": _clean_float(comp["chassis_cm_x"]),
        "chassisCmZ": _clean_float(comp["chassis_cm_z"]),
        "wheelSpinInertia": _clean_float(comp["wheel_spin_inertia"]),
        "subbodySteinerInertia": _clean_float(comp["subbody_steiner_inertia"]),
        "mechanismSelfInertia": _clean_float(comp["mechanism_self_inertia"]),
        "chassisCmSteinerInertia": _clean_float(comp["chassis_cm_steiner_inertia"]),
        "chassisNetPitchInertia": _clean_float(comp["chassis_net_pitch_inertia"]),
    }
    verify_audit_totals(audit_totals, tol=_CLOSURE_TOL)

    # 额外硬检一阶静矩补偿（车架净重 * cm + 子体静矩 == 0）
    sum_mx = float(comp["uncompensated_cm_shift_x"]) * float(comp["body_mass"])
    sum_mz = float(comp["uncompensated_cm_shift_z"]) * float(comp["body_mass"])
    if (
        abs(audit_totals["chassisNetMass"] * audit_totals["chassisCmX"] + sum_mx) > _CLOSURE_TOL
        or abs(audit_totals["chassisNetMass"] * audit_totals["chassisCmZ"] + sum_mz) > _CLOSURE_TOL
    ):
        raise MultibodyMappingError("车架质心偏置静矩补偿闭合偏差超限（> 1e-9）。")

    # 4. 解析地形折线与标量锚点
    terrain_type, terrain_profile, terrain_anchors, terrain_anchor_sources = _resolve_terrain(params, field_map)

    # 5. 解析仿真求解设置
    settings = _extract_settings(candidate, params)

    # 6. 构造扁平 parameters、source、outputs 与 multibody_spec
    parameters: dict[str, float | int] = {}
    sources: dict[str, dict[str, Any]] = {}

    def add_param(name: str, value: float | int, unit: str, field: str, quote: str, *, defaulted: bool = False) -> None:
        val: float | int = int(value) if type(value) is int else _clean_float(value)
        if not finite(val):
            raise MultibodyMappingError(f"映射参数 {name} 非有限数值：{value!r}")
        if name in parameters:
            raise MultibodyMappingError(f"扁平参数键重复：{name}")
        parameters[name] = val
        entry: dict[str, Any] = {
            "field": field,
            "literal": str(val),
            "unit": unit,
            "scale": "1",
            "quote": quote,
            "structured": True,
        }
        if defaulted:
            entry["defaulted"] = True
        sources[name] = entry

    # 6.1 车架净参与初态（严格按计划 2.2 节）
    chassis_body_damping = float(params["bodyDamping"]) if "bodyDamping" in params else 0.0
    chassis_pitch_damping = float(params["pitchDamping"]) if "pitchDamping" in params else 0.0
    if chassis_body_damping < 0.0 or chassis_pitch_damping < 0.0:
        raise MultibodyMappingError("bodyDamping 与 pitchDamping 须为非负数。")
    initial_body_x = float(params["initialBodyX"]) if "initialBodyX" in params else 0.0
    initial_body_z = float(params["initialBodyZ"])
    if "initialPitchDeg" in params:
        initial_pitch = math.radians(float(params["initialPitchDeg"]))
        pitch_quote = f"radians(入模数值参数.initialPitchDeg={params['initialPitchDeg']})"
    elif "initialPitch" in params:
        initial_pitch = float(params["initialPitch"])
        pitch_quote = f"入模数值参数.initialPitch={params['initialPitch']}"
    else:
        initial_pitch = 0.0
        pitch_quote = "默认 initialPitch=0.0"
    initial_vx = float(params["initialVx"]) if "initialVx" in params else 0.0
    initial_vz = float(params["initialVz"]) if "initialVz" in params else 0.0
    initial_pitch_rate = float(params["initialPitchRate"]) if "initialPitchRate" in params else 0.0

    add_param("chassisMass", audit_totals["chassisNetMass"], "kg", "compute_chassis_mass_inertia",
              f"bodyMass({audit_totals['bodyMass']}) - subbody({audit_totals['wheelsMass'] + audit_totals['mechanismsMass']})")
    add_param("chassisPitchInertia", audit_totals["chassisNetPitchInertia"], "kg·m²", "compute_chassis_mass_inertia",
              f"Steiner净惯量({audit_totals['inertiaBasis']})")
    add_param("chassisCmX", audit_totals["chassisCmX"], "m", "compute_chassis_mass_inertia", "质心补偿cmX")
    add_param("chassisCmZ", audit_totals["chassisCmZ"], "m", "compute_chassis_mass_inertia", "质心补偿cmZ")
    add_param("chassisBodyDamping", chassis_body_damping, "N·s/m", "入模数值参数",
              f"入模数值参数.bodyDamping={chassis_body_damping}", defaulted=("bodyDamping" not in params))
    add_param("chassisPitchDamping", chassis_pitch_damping, "N·m·s/rad", "入模数值参数",
              f"入模数值参数.pitchDamping={chassis_pitch_damping}", defaulted=("pitchDamping" not in params))
    add_param("initialBodyX", initial_body_x, "m", "入模数值参数",
              f"入模数值参数.initialBodyX={initial_body_x}", defaulted=("initialBodyX" not in params))
    add_param("initialBodyZ", initial_body_z, "m", "入模数值参数", f"入模数值参数.initialBodyZ={initial_body_z}")
    add_param("initialPitch", initial_pitch, "rad", "入模数值参数", pitch_quote,
              defaulted=("initialPitch" not in params and "initialPitchDeg" not in params))
    add_param("initialVx", initial_vx, "m/s", "入模数值参数",
              f"入模数值参数.initialVx={initial_vx}", defaulted=("initialVx" not in params))
    add_param("initialVz", initial_vz, "m/s", "入模数值参数",
              f"入模数值参数.initialVz={initial_vz}", defaulted=("initialVz" not in params))
    add_param("initialPitchRate", initial_pitch_rate, "rad/s", "入模数值参数",
              f"入模数值参数.initialPitchRate={initial_pitch_rate}", defaulted=("initialPitchRate" not in params))

    # 可选全局控制/重力/任务标量（若确认参数中显式给出则入表供控制与 XML 读回）
    gravity_val = 9.81
    has_gravity_param = False
    if "gravity" in params:
        gravity_val = float(params["gravity"])
        if gravity_val <= 0.0:
            raise MultibodyMappingError(f"入模数值参数.gravity 须为正数（收到 {gravity_val}）。")
        has_gravity_param = True
        add_param("gravity", gravity_val, "m/s²", "入模数值参数", f"入模数值参数.gravity={gravity_val}")
    for opt_key, opt_unit in (
        ("speedTarget", "m/s"),
        ("speedScale", "m/s"),
        ("upExitX", "m"),
        ("downExitX", "m"),
    ):
        if opt_key in valid_nums:
            add_param(opt_key, float(valid_nums[opt_key]), opt_unit, "入模数值参数", f"入模数值参数.{opt_key}={params[opt_key]}")

    # 6.2 轮组参数与规范化描述
    raw_wheels: list[dict] = params["轮组"]
    raw_mechs: list[dict] = params.get("机构") if isinstance(params.get("机构"), list) else []

    component_ids: list[str] = []
    internal_names: list[str] = []
    wheel_specs: list[dict[str, Any]] = []
    mech_specs: list[dict[str, Any]] = []

    top_contact = {
        k: (float(params[k]) if k in valid_nums else default_val)
        for k, default_val in WHEEL_CONTACT_DEFAULTS.items()
    }
    aux_wheel_ids = classify_auxiliary_wheel_ids(params)

    for w in raw_wheels:
        wid = str(w["id"])
        component_ids.append(wid)
        internal_names.append(f"mount_{wid}")
        mount_raw = str(w["挂载点"])
        mount = "chassis" if mount_raw in CHASSIS_MOUNTS else mount_raw
        driven = bool(w.get("driven", WHEEL_DEFAULTS["driven"]))
        dx = float(w["dx"]) if "dx" in w else 0.0
        dz = float(w["dz"]) if "dz" in w else 0.0
        radius = float(w["radius"])
        wheel_mass = float(w["wheelMass"]) if "wheelMass" in w else WHEEL_DEFAULTS["wheelMass"]
        wheel_inertia = float(w["wheelInertia"])
        bearing_damping = float(w["bearingDamping"]) if "bearingDamping" in w else WHEEL_DEFAULTS["bearingDamping"]
        init_rel_omega = float(w["initialRelOmega"]) if "initialRelOmega" in w else WHEEL_DEFAULTS["initialRelOmega"]

        wheel_path = f"入模数值参数.轮组[{wid}]"
        add_param(f"{wid}_dx", dx, "m", wheel_path, f"{wheel_path}.dx={dx}", defaulted=("dx" not in w))
        add_param(f"{wid}_dz", dz, "m", wheel_path, f"{wheel_path}.dz={dz}", defaulted=("dz" not in w))
        add_param(f"{wid}_radius", radius, "m", wheel_path, f"{wheel_path}.radius={radius}")
        add_param(f"{wid}_wheelMass", wheel_mass, "kg", wheel_path, f"{wheel_path}.wheelMass={wheel_mass}",
                  defaulted=("wheelMass" not in w))
        add_param(f"{wid}_wheelInertia", wheel_inertia, "kg·m²", wheel_path, f"{wheel_path}.wheelInertia={wheel_inertia}")
        for ck, unit in (("contactK", "N/m"), ("contactC", "N·s/m"), ("frictionMu", "1"), ("slipScale", "m/s")):
            cval = float(w[ck]) if ck in w else top_contact[ck]
            is_def = (ck not in w) and (ck not in valid_nums)
            cquote = f"{wheel_path}.{ck}={cval}" if ck in w else (
                f"入模数值参数.{ck}={cval}" if ck in valid_nums else f"M1默认.{ck}={cval}"
            )
            add_param(f"{wid}_{ck}", cval, unit, wheel_path, cquote, defaulted=is_def)
        add_param(f"{wid}_bearingDamping", bearing_damping, "N·m·s/rad", wheel_path,
                  f"{wheel_path}.bearingDamping={bearing_damping}", defaulted=("bearingDamping" not in w))
        add_param(f"{wid}_initialRelOmega", init_rel_omega, "rad/s", wheel_path,
                  f"{wheel_path}.initialRelOmega={init_rel_omega}", defaulted=("initialRelOmega" not in w))

        torque_limit_param: str | None = None
        cmd_var: str | None = None
        if driven:
            cmd_var = f"{wid}_cmdTorque"
            internal_names.append(cmd_var)
            is_aux_wheel = wid in aux_wheel_ids
            if "torqueLimit" in w:
                tlim = float(w["torqueLimit"])
                torque_limit_param = f"{wid}_torqueLimit"
                add_param(torque_limit_param, tlim, "N·m", wheel_path, f"{wheel_path}.torqueLimit={tlim}")
            elif is_aux_wheel:
                wname = str(w.get("名称") or wid).strip()
                has_nose_global = "torqueLimitNose" in valid_nums and float(valid_nums["torqueLimitNose"]) > 0.0
                has_aux_global = "torqueLimitAux" in valid_nums and float(valid_nums["torqueLimitAux"]) > 0.0
                fallback_key: str | None = None
                if has_nose_global and has_aux_global:
                    fallback_key = "torqueLimitNose" if NOSE_WHEEL_NAME_RE.search(f"{wid} {wname}") else "torqueLimitAux"
                elif has_nose_global:
                    fallback_key = "torqueLimitNose"
                elif has_aux_global:
                    fallback_key = "torqueLimitAux"
                if fallback_key is not None:
                    tlim = float(valid_nums[fallback_key])
                    torque_limit_param = f"{wid}_torqueLimit"
                    add_param(torque_limit_param, tlim, "N·m", wheel_path, f"入模数值参数.{fallback_key}={tlim}")
                else:
                    raise MultibodyMappingError(
                        f"{wheel_path} 为主动辅助轮（driven=true），省略局部 torqueLimit 时禁止静默继承 torqueLimitMain；"
                        f"请在 {wheel_path} 中显式提供正数 torqueLimit（N·m/组），或在入模数值参数顶层提供正数 torqueLimitNose / torqueLimitAux"
                        "（若该辅助轮为从动轮，请将 driven 设为 false）。"
                    )
            elif "torqueLimitMain" in valid_nums and float(valid_nums["torqueLimitMain"]) > 0.0:
                tlim = float(valid_nums["torqueLimitMain"])
                torque_limit_param = f"{wid}_torqueLimit"
                add_param(torque_limit_param, tlim, "N·m", wheel_path, f"入模数值参数.torqueLimitMain={tlim}")
        elif "torqueLimit" in w and finite(w["torqueLimit"]) and float(w["torqueLimit"]) > 0.0:
            raise MultibodyMappingError(
                f"{wheel_path} 为从动轮（driven=false），禁止填写正数 torqueLimit={w['torqueLimit']}；"
                "从动轮已在锁定物理骨架中硬连 driveTorque = 0.0，请移除 torqueLimit、设为 0 或将 driven 改为 true。"
            )

        wheel_spec_entry: dict[str, Any] = {
            "id": wid,
            "name": str(w.get("名称") or wid).strip(),
            "mount": mount,
            "driven": driven,
            "dx": _clean_float(dx),
            "dz": _clean_float(dz),
            "radius": _clean_float(radius),
            "wheelMass": _clean_float(wheel_mass),
            "wheelInertia": _clean_float(wheel_inertia),
            "torque_limit_param": torque_limit_param,
            "cmd_var": cmd_var,
        }
        explicit_role = normalize_wheel_role(w.get("角色") if w.get("角色") is not None else w.get("role"))
        if explicit_role is not None:
            wheel_spec_entry["role"] = explicit_role
        wheel_specs.append(wheel_spec_entry)

    # 6.3 机构参数与规范化描述
    for m in raw_mechs:
        mid = str(m["id"])
        component_ids.append(mid)
        internal_names.append(f"mount_{mid}")
        internal_names.append(f"{mid}_cmdExpr")
        mount_raw = str(m["挂载点"])
        mount = "chassis" if mount_raw in CHASSIS_MOUNTS else mount_raw
        m_type = str(m["类型"])
        ctrl_mode = str(m.get("控制模式", "位置伺服"))
        dx = float(m["dx"]) if "dx" in m else 0.0
        dz = float(m["dz"]) if "dz" in m else 0.0
        mech_path = f"入模数值参数.机构[{mid}]"

        add_param(f"{mid}_dx", dx, "m", mech_path, f"{mech_path}.dx={dx}", defaulted=("dx" not in m))
        add_param(f"{mid}_dz", dz, "m", mech_path, f"{mech_path}.dz={dz}", defaulted=("dz" not in m))

        if m_type == "直线伸缩":
            use_direct = ctrl_mode == "直驱"
            cmd_var = f"{mid}_cmdForce" if use_direct else f"{mid}_cmdS"
            cmd_port = "fCmd" if use_direct else "sTarget"
            internal_names.append(cmd_var)

            max_force = float(m["maxForce"])
            max_speed = float(m["maxSpeed"])
            kv_val = (
                float(m["kv"])
                if "kv" in m
                else default_prismatic_kv(max_force, max_speed, policy=servo_gain_policy)
            )
            slider_mass = (
                float(m["sliderMass"]) if "sliderMass" in m
                else (float(m["mass"]) if "mass" in m else PRISMATIC_DEFAULTS["sliderMass"])
            )
            mass_defaulted = ("sliderMass" not in m and "mass" not in m)
            p_entries = (
                ("axisX", float(m["axisX"]) if "axisX" in m else PRISMATIC_DEFAULTS["axisX"], "1", "axisX" not in m),
                ("axisZ", float(m["axisZ"]) if "axisZ" in m else PRISMATIC_DEFAULTS["axisZ"], "1", "axisZ" not in m),
                ("sMin", float(m["sMin"]), "m", False),
                ("sMax", float(m["sMax"]), "m", False),
                ("sInit", float(m["sInit"]) if "sInit" in m else PRISMATIC_DEFAULTS["sInit"], "m", "sInit" not in m),
                ("vInit", float(m["vInit"]) if "vInit" in m else PRISMATIC_DEFAULTS["vInit"], "m/s", "vInit" not in m),
                ("sliderMass", slider_mass, "kg", mass_defaulted),
                ("sliderInertia", float(m["sliderInertia"]) if "sliderInertia" in m else PRISMATIC_DEFAULTS["sliderInertia"],
                 "kg·m²", "sliderInertia" not in m),
                ("sliderCmX", float(m["sliderCmX"]) if "sliderCmX" in m else PRISMATIC_DEFAULTS["sliderCmX"], "m", "sliderCmX" not in m),
                ("sliderCmZ", float(m["sliderCmZ"]) if "sliderCmZ" in m else PRISMATIC_DEFAULTS["sliderCmZ"], "m", "sliderCmZ" not in m),
                ("maxForce", max_force, "N", False),
                ("maxSpeed", max_speed, "m/s", False),
                ("kp", float(m["kp"]) if "kp" in m else PRISMATIC_DEFAULTS["kp"], "1/s", "kp" not in m),
                ("kv", kv_val, "N·s/m", "kv" not in m),
                ("jointDamping", float(m["jointDamping"]) if "jointDamping" in m else PRISMATIC_DEFAULTS["jointDamping"],
                 "N·s/m", "jointDamping" not in m),
                ("stopStiffness", float(m["stopStiffness"]) if "stopStiffness" in m else PRISMATIC_DEFAULTS["stopStiffness"],
                 "N/m", "stopStiffness" not in m),
                ("stopDamping", float(m["stopDamping"]) if "stopDamping" in m else PRISMATIC_DEFAULTS["stopDamping"],
                 "N·s/m", "stopDamping" not in m),
            )
            for pkey, pval, punit, is_def in p_entries:
                pquote = (
                    f"{mech_path}.{pkey}={pval} ({SERVO_GAIN_POLICY_RATED})"
                    if pkey == "kv" and is_def and servo_gain_policy == SERVO_GAIN_POLICY_RATED
                    else f"{mech_path}.{pkey}={pval}"
                )
                add_param(f"{mid}_{pkey}", pval, punit, mech_path, pquote, defaulted=is_def)
        else:
            # 转动摆臂
            use_direct = ctrl_mode == "直驱"
            cmd_var = f"{mid}_cmdTorque" if use_direct else f"{mid}_cmdDeg"
            cmd_port = "tauCmd" if use_direct else "phiTarget"
            internal_names.append(cmd_var)

            arm_dx = float(m["armDx"])
            arm_dz = float(m["armDz"]) if "armDz" in m else REVOLUTE_DEFAULTS["armDz"]
            max_torque = float(m["maxTorque"])
            max_omega = float(m["maxOmega"])
            kw_val = (
                float(m["kw"])
                if "kw" in m
                else default_revolute_kw(max_torque, max_omega, policy=servo_gain_policy)
            )
            arm_mass = (
                float(m["armMass"]) if "armMass" in m
                else (float(m["mass"]) if "mass" in m else REVOLUTE_DEFAULTS["armMass"])
            )
            mass_defaulted = ("armMass" not in m and "mass" not in m)
            r_entries = (
                ("armDx", arm_dx, "m", False),
                ("armDz", arm_dz, "m", "armDz" not in m),
                ("phiMinDeg", float(m["phiMinDeg"]), "deg", False),
                ("phiMaxDeg", float(m["phiMaxDeg"]), "deg", False),
                ("phiInitDeg", float(m["phiInitDeg"]) if "phiInitDeg" in m else REVOLUTE_DEFAULTS["phiInitDeg"],
                 "deg", "phiInitDeg" not in m),
                ("wInit", float(m["wInit"]) if "wInit" in m else REVOLUTE_DEFAULTS["wInit"], "rad/s", "wInit" not in m),
                ("armMass", arm_mass, "kg", mass_defaulted),
                ("armInertia", float(m["armInertia"]) if "armInertia" in m else REVOLUTE_DEFAULTS["armInertia"],
                 "kg·m²", "armInertia" not in m),
                ("armCmDx", float(m["armCmDx"]) if "armCmDx" in m else 0.5 * arm_dx, "m", "armCmDx" not in m),
                ("armCmDz", float(m["armCmDz"]) if "armCmDz" in m else 0.5 * arm_dz, "m", "armCmDz" not in m),
                ("maxTorque", max_torque, "N·m", False),
                ("maxOmega", max_omega, "rad/s", False),
                ("kp", float(m["kp"]) if "kp" in m else REVOLUTE_DEFAULTS["kp"], "1/s", "kp" not in m),
                ("kw", kw_val, "N·m·s/rad", "kw" not in m),
                ("jointDamping", float(m["jointDamping"]) if "jointDamping" in m else REVOLUTE_DEFAULTS["jointDamping"],
                 "N·m·s/rad", "jointDamping" not in m),
                ("stopStiffness", float(m["stopStiffness"]) if "stopStiffness" in m else REVOLUTE_DEFAULTS["stopStiffness"],
                 "N·m/rad", "stopStiffness" not in m),
                ("stopDamping", float(m["stopDamping"]) if "stopDamping" in m else REVOLUTE_DEFAULTS["stopDamping"],
                 "N·m·s/rad", "stopDamping" not in m),
            )
            for pkey, pval, punit, is_def in r_entries:
                rquote = (
                    f"{mech_path}.{pkey}={pval} ({SERVO_GAIN_POLICY_RATED})"
                    if pkey == "kw" and is_def and servo_gain_policy == SERVO_GAIN_POLICY_RATED
                    else f"{mech_path}.{pkey}={pval}"
                )
                add_param(f"{mid}_{pkey}", pval, punit, mech_path, rquote, defaulted=is_def)

        mech_specs.append({
            "id": mid,
            "name": str(m.get("名称") or mid).strip(),
            "type": m_type,
            "mount": mount,
            "control_mode": ctrl_mode,
            "use_direct": use_direct,
            "strategy": str(m.get("动作策略") or "").strip(),
            "dx": _clean_float(dx),
            "dz": _clean_float(dz),
            "cmd_var": cmd_var,
            "cmd_port": cmd_port,
        })

    # 6.4 地形标量锚点加入扁平 parameters
    for anchor_name, anchor_val in terrain_anchors.items():
        if anchor_name in parameters:
            raise MultibodyMappingError(f"地形标量锚点与已有参数键重名：{anchor_name}")
        parameters[anchor_name] = anchor_val
        sources[anchor_name] = terrain_anchor_sources[anchor_name]

    # 6.5 通用标准观测输出列表（严格按计划 2.4 节）
    outputs: list[str] = [*BODY_OUTPUTS, *LEDGER_OUTPUTS, *REDLINE_OUTPUTS]
    for w_spec in wheel_specs:
        wid = w_spec["id"]
        outputs.extend(f"{wid}_{suffix}" for suffix in WHEEL_OUTPUT_SUFFIXES)
    for m_spec in mech_specs:
        mid = m_spec["id"]
        suffixes = PRISMATIC_OUTPUT_SUFFIXES if m_spec["type"] == "直线伸缩" else REVOLUTE_OUTPUT_SUFFIXES
        outputs.extend(f"{mid}_{suffix}" for suffix in suffixes)

    # 7. 全局命名空间与保留字硬检
    _check_identifier_collisions(component_ids, internal_names, list(parameters), outputs)

    # 8. 二次复核 audit_totals 与 parameters 车架净参 1e-9 对齐
    verify_audit_totals(audit_totals, parameters, tol=_CLOSURE_TOL)

    terrain_arrays = {
        "terrain_type": terrain_type,
        "nFaces": len(terrain_profile["faces"]),
        "faces": list(terrain_profile["faces"]),
        "levels": list(terrain_profile["levels"]),
    }

    multibody_spec = {
        "chassis": {
            "mass": audit_totals["chassisNetMass"],
            "totalVehicleMass": audit_totals["bodyMass"],
            "pitchInertia": audit_totals["chassisNetPitchInertia"],
            "cmX": audit_totals["chassisCmX"],
            "cmZ": audit_totals["chassisCmZ"],
            "bodyDamping": _clean_float(chassis_body_damping),
            "pitchDamping": _clean_float(chassis_pitch_damping),
            "gravity": _clean_float(gravity_val),
            "gravity_param": has_gravity_param,
            "initialBodyX": _clean_float(initial_body_x),
            "initialBodyZ": _clean_float(initial_body_z),
            "initialPitch": _clean_float(initial_pitch),
            "initialVx": _clean_float(initial_vx),
            "initialVz": _clean_float(initial_vz),
            "initialPitchRate": _clean_float(initial_pitch_rate),
        },
        "mechanisms": mech_specs,
        "wheels": wheel_specs,
        "terrain": {
            **terrain_arrays,
            "start_z": terrain_profile["start_z"],
            "end_z": terrain_profile["end_z"],
            "peak_z": terrain_profile["peak_z"],
            "anchors": dict(terrain_anchors),
        },
    }

    model_notes = (
        "基于 M1 冻结通用多体零件库 V13MultiBody（Modelica.Mechanics.MultiBody + V13Planar.WheelTerrain）"
        "与 M2 结构化合同确定性装配：车架净重、质心偏置 (chassisCmX, chassisCmZ) 与 Steiner 净俯仰惯量"
        "已严格扣减各轮组及活动机构子体贡献（闭合精度 <= 1e-9），物理骨架、折线地形字面量数组、"
        "EnergyLedger 全车汇总与白名单观测信号均由程序锁定；控制区段仅编写主动轮驱动扭矩与活动机构控制指令。"
    )

    result: dict[str, Any] = {
        "mapping_schema": MULTIBODY_SCHEMA,
    }
    if servo_gain_policy == SERVO_GAIN_POLICY_RATED:
        result["servo_gain_policy"] = SERVO_GAIN_POLICY_RATED
    result.update({
        "parameters": parameters,
        "source": sources,
        "outputs": outputs,
        "optional_outputs": [],
        "terrain_arrays": terrain_arrays,
        "audit_totals": audit_totals,
        "multibody_spec": multibody_spec,
        "model_notes": model_notes,
        **settings,
    })
    return result
