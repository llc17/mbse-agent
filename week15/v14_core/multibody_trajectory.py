"""通用多体爬楼小车物理轨迹确定性判读、活动机构统计与只读追问（V13 M4）。"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
import math
import re
from typing import Any

if __package__:
    from . import design_tools as tools
else:
    import design_tools as tools


MULTIBODY_SCOPE = (
    "通用多体爬楼小车物理轨迹确定性判读（V13MultiBody：支持任意轮数、固定/伸缩/摆臂及串联机构与折线楼梯/高台/平地）。"
)
TOPICS = ("全程", "上楼", "下楼", "可信度", "高度差", "活动机构", "轮组")

PENETRATION_RATIO_LIMIT = 0.20
CENTER_INTRUSION_LIMIT_M = 1e-7
ENERGY_RATIO_LIMIT = 0.01
DISSIPATION_NEG_TOL_J = 1e-7
DISSIPATION_STEP_TOL_J = 1e-6
DISSIPATION_DROP_REL_TOL = 1e-5
ELEVATED_AUX_WHEEL_CLEARANCE_M = 0.02
NAMED_AUX_WHEEL_CLEARANCE_M = 0.005
_AUX_WHEEL_NAME_RE = re.compile(r"(?:nose|aux|helper|caster|anti_?tip|鼻|辅助|防倾|导轮|支轮)", re.IGNORECASE)
_EXPLICIT_WHEEL_ROLE_MAP = {
    "main": "main",
    "primary": "main",
    "主轮": "main",
    "auxiliary": "auxiliary",
    "aux": "auxiliary",
    "辅助轮": "auxiliary",
    "鼻轮": "auxiliary",
}
TORQUE_TOLERANCE_NM = 1e-6
PASSIVE_TORQUE_LIMIT_NM = 1e-7
ACTUATOR_EFFORT_TOL = 1e-6
STOP_PENETRATION_LIMIT_M = 2.0e-3
STOP_CONTACT_EPS_M = 1e-9
SATURATION_RATIO_THRESHOLD = 0.99
SUPPORT_GEOMETRY_TOL_M = 1e-6
STEP_LEVEL_EPS_M = 1e-9
TIP_OVER_RAD = math.pi / 2.0
TERMINAL_STALL_WINDOW_S = 5.0
TERMINAL_STALL_RANGE_M = 0.005
MIN_Z_BELOW_TERRAIN_LIMIT_M = 10.0
MAX_ABS_Z_LIMIT_M = 500.0
MAX_SPEED_LIMIT_M_S = 50.0
FD_MIN_DT_S = 1e-6


def sample(rows: list[dict[str, float]], index: int, *names: str) -> dict[str, Any]:
    row = rows[index]
    previous_distinct = index - 1
    while previous_distinct >= 0 and rows[previous_distinct]["time"] == row["time"]:
        previous_distinct -= 1
    return {
        "csv_row": index + 2,
        "time_s": row["time"],
        "previous_time_s": rows[index - 1]["time"] if index else None,
        "previous_distinct_time_s": rows[previous_distinct]["time"] if previous_distinct >= 0 else None,
        "values": {name: row[name] for name in names if name in row},
    }


def first_sample(rows: list[dict[str, float]], predicate, start: int = 0) -> int | None:
    return next((index for index in range(start, len(rows)) if predicate(rows[index])), None)


def _safe_scale(value: float, factor: float, label: str) -> float:
    scaled = value * factor
    if not math.isfinite(scaled):
        raise ValueError(f"轨迹派生数值溢出或非有限：{label}。")
    return scaled


def _assert_all_finite(obj: Any, path: str = "report") -> None:
    if obj is None or isinstance(obj, (bool, str, int)):
        return
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"轨迹判读结果包含非有限数值：{path}={obj!r}。")
        return
    if isinstance(obj, dict):
        for key, value in obj.items():
            _assert_all_finite(value, f"{path}.{key}")
        return
    if isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _assert_all_finite(item, f"{path}[{idx}]")
        return


def peak(rows: list[dict[str, float]], value, *names: str) -> dict[str, Any]:
    best_idx = 0
    best_val = value(rows[0])
    if not math.isfinite(best_val):
        raise ValueError("轨迹峰值计算产生非有限数值。")
    for position in range(1, len(rows)):
        current = value(rows[position])
        if not math.isfinite(current):
            raise ValueError("轨迹峰值计算产生非有限数值。")
        if current > best_val:
            best_idx = position
            best_val = current
    return sample(rows, best_idx, *names) | {"value": best_val}


def _active_duration_and_count(
    rows: list[dict[str, float]],
    predicate,
) -> tuple[int, float]:
    """统计布尔条件触发次数（上升沿）与梯形/中点积分持续时长（兼容 dt==0 重复事件行）。"""
    flags = [bool(predicate(row)) for row in rows]
    count = 0
    for i, flag in enumerate(flags):
        if flag and (i == 0 or not flags[i - 1]):
            count += 1
    duration = 0.0
    for i in range(1, len(rows)):
        dt = rows[i]["time"] - rows[i - 1]["time"]
        if dt <= 0.0:
            continue
        if flags[i - 1] and flags[i]:
            duration += dt
        elif flags[i - 1] or flags[i]:
            duration += 0.5 * dt
    return count, duration


def _extract_terrain(manifest: dict[str, Any]) -> dict[str, Any]:
    spec = manifest.get("multibody_spec")
    terrain = manifest.get("terrain_arrays")
    if not isinstance(terrain, dict) and isinstance(spec, dict):
        terrain = spec.get("terrain")
    if not isinstance(terrain, dict):
        raise ValueError("通用多体清单缺少 terrain_arrays 或 multibody_spec.terrain。")
    raw_faces = terrain.get("faces")
    raw_levels = terrain.get("levels")
    if not isinstance(raw_faces, list) or not isinstance(raw_levels, list):
        raise ValueError("地形折线缺少数组形式的 faces 或 levels。")
    if len(raw_levels) != len(raw_faces) + 1:
        raise ValueError(f"地形折线长度不一致：faces={len(raw_faces)}，levels={len(raw_levels)}。")
    if "nFaces" in terrain and int(terrain["nFaces"]) != len(raw_faces):
        raise ValueError(f"地形 nFaces={terrain['nFaces']} 与 faces 长度 {len(raw_faces)} 不一致。")
    faces: list[float] = []
    for idx, val in enumerate(raw_faces):
        if not tools.finite(val):
            raise ValueError(f"地形 faces[{idx}] 非有限数值：{val!r}")
        fval = float(val)
        if faces and fval <= faces[-1]:
            raise ValueError(f"地形 faces 须严格递增（第 {idx} 项 {faces[-1]} >= {fval}）。")
        faces.append(fval)
    levels: list[float] = []
    for idx, val in enumerate(raw_levels):
        if not tools.finite(val):
            raise ValueError(f"地形 levels[{idx}] 非有限数值：{val!r}")
        levels.append(float(val))

    ascent_defs: list[dict[str, Any]] = []
    descent_defs: list[dict[str, Any]] = []
    for i, face_x in enumerate(faces):
        z_before = levels[i]
        z_after = levels[i + 1]
        tread_end = faces[i + 1] if i + 1 < len(faces) else math.inf
        if z_after > z_before + STEP_LEVEL_EPS_M:
            ascent_defs.append({
                "step": len(ascent_defs) + 1,
                "face_index": i + 1,
                "face_x_m": face_x,
                "z_low_m": z_before,
                "z_high_m": z_after,
                "rise_m": z_after - z_before,
                "tread_end_x_m": tread_end,
            })
        elif z_after < z_before - STEP_LEVEL_EPS_M:
            descent_defs.append({
                "step": len(descent_defs) + 1,
                "face_index": i + 1,
                "face_x_m": face_x,
                "z_high_m": z_before,
                "z_low_m": z_after,
                "drop_m": z_before - z_after,
                "tread_end_x_m": tread_end,
            })

    terrain_type = terrain.get("terrain_type")
    if not isinstance(terrain_type, str) or not terrain_type.strip():
        if not ascent_defs and not descent_defs:
            terrain_type = "平地"
        elif ascent_defs and not descent_defs:
            terrain_type = "纯上"
        elif descent_defs and not ascent_defs:
            terrain_type = "纯下"
        else:
            terrain_type = "双向"

    return {
        "terrain_type": terrain_type.strip(),
        "faces": faces,
        "levels": levels,
        "ascent_defs": ascent_defs,
        "descent_defs": descent_defs,
    }


def _extract_wheels_and_mechanisms(
    manifest: dict[str, Any],
    rows: list[dict[str, float]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], str, list[dict[str, Any]]]:
    spec = manifest.get("multibody_spec")
    if not isinstance(spec, dict):
        raise ValueError("通用多体清单缺少 multibody_spec。")
    raw_wheels = spec.get("wheels")
    if not isinstance(raw_wheels, list) or not raw_wheels:
        raise ValueError("multibody_spec.wheels 不能为空。")
    params = manifest.get("parameters") or {}
    if not isinstance(params, dict):
        params = {}

    wheels: list[dict[str, Any]] = []
    seen_wids: set[str] = set()
    for order, w in enumerate(raw_wheels):
        if not isinstance(w, dict) or not isinstance(w.get("id"), str) or not w["id"]:
            raise ValueError("multibody_spec.wheels 含无效轮组条目。")
        wid = w["id"]
        if wid in seen_wids:
            raise ValueError(f"multibody_spec.wheels 存在重复轮组 id：{wid}")
        seen_wids.add(wid)

        rad_val = params.get(f"{wid}_radius", w.get("radius"))
        if not tools.finite(rad_val) or float(rad_val) <= 0.0:
            raise ValueError(f"轮组 {wid} 缺少有效正半径。")
        dx_val = params.get(f"{wid}_dx", w.get("dx", 0.0))
        dz_val = params.get(f"{wid}_dz", w.get("dz", 0.0))
        driven = bool(w.get("driven", True))
        mount = str(w.get("mount") or "chassis")

        torque_limit: float | None
        tlim_param = w.get("torque_limit_param")
        tlim_param_name = tlim_param.strip() if isinstance(tlim_param, str) and tlim_param.strip() else None
        tlim_binding_invalid = False
        if not driven:
            torque_limit = 0.0
        else:
            raw_tlim = None
            if tlim_param_name is not None:
                if tlim_param_name in params:
                    raw_tlim = params[tlim_param_name]
                    if tools.finite(raw_tlim) and float(raw_tlim) > 0.0:
                        torque_limit = float(raw_tlim)
                    else:
                        torque_limit = None
                        tlim_binding_invalid = True
                else:
                    torque_limit = None
                    tlim_binding_invalid = True
            else:
                if f"{wid}_torqueLimit" in params:
                    raw_tlim = params[f"{wid}_torqueLimit"]
                elif "torqueLimit" in w:
                    raw_tlim = w["torqueLimit"]
                if raw_tlim is not None and tools.finite(raw_tlim) and float(raw_tlim) > 0.0:
                    torque_limit = float(raw_tlim)
                else:
                    torque_limit = None

        raw_role = w.get("role") if w.get("role") is not None else w.get("角色")
        explicit_role = (
            _EXPLICIT_WHEEL_ROLE_MAP.get(raw_role.strip().lower(), _EXPLICIT_WHEEL_ROLE_MAP.get(raw_role.strip()))
            if isinstance(raw_role, str)
            else None
        )
        wheels.append({
            "id": wid,
            "name": str(w.get("name") or wid),
            "mount": mount,
            "driven": driven,
            "explicit_role": explicit_role,
            "dx": float(dx_val) if tools.finite(dx_val) else 0.0,
            "dz": float(dz_val) if tools.finite(dz_val) else 0.0,
            "radius": float(rad_val),
            "torque_limit_param": tlim_param_name,
            "torque_limit_binding_invalid": tlim_binding_invalid,
            "torque_limit_Nm": torque_limit,
            "_order": order,
        })

    # 核心位姿列检查
    missing_core = [col for col in ("xBody", "zBody", "pitch") if col not in rows[0]]
    for w in wheels:
        for suf in ("x", "z"):
            col = f"{w['id']}_{suf}"
            if col not in rows[0]:
                missing_core.append(col)
    if missing_core:
        raise ValueError("通用多体轨迹缺少核心位姿观测列：" + "、".join(sorted(set(missing_core))))

    # 前到后排序（按车架体坐标系初始纵向坐标降序，同坐标保留声明序）
    ordered_wheels = sorted(
        wheels,
        key=lambda w: (-_body_frame_x0(w, rows[0]), w["_order"]),
    )

    # 主轮 vs 辅助轮分责（优先尊重显式角色；超过 2 组车架主动轮按物理静置初态高度过滤高置不承重辅助轮）
    chassis_spec = spec.get("chassis") if isinstance(spec.get("chassis"), dict) else {}
    if tools.finite(params.get("initialBodyZ")):
        initial_body_z = float(params["initialBodyZ"])
    elif tools.finite(chassis_spec.get("initialBodyZ")):
        initial_body_z = float(chassis_spec["initialBodyZ"])
    else:
        initial_body_z = float(rows[0]["zBody"])

    def _filter_grounded_chassis_wheels(pool: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
        if len(pool) <= 2:
            return pool, False
        bottoms = {w["id"]: initial_body_z + w["dz"] - w["radius"] for w in pool}
        min_bottom = min(bottoms.values())
        grounded: list[dict[str, Any]] = []
        for w in pool:
            elev = bottoms[w["id"]] - min_bottom
            is_named_aux = bool(_AUX_WHEEL_NAME_RE.search(f"{w['id']} {w['name']}"))
            if w["explicit_role"] != "main" and (
                elev > ELEVATED_AUX_WHEEL_CLEARANCE_M + 1e-9
                or (elev > NAMED_AUX_WHEEL_CLEARANCE_M + 1e-9 and is_named_aux)
            ):
                continue
            grounded.append(w)
        if grounded and len(grounded) < len(pool):
            return grounded, True
        return pool, False

    explicit_mains = [w for w in ordered_wheels if w["explicit_role"] == "main"]
    if explicit_mains:
        main_wheels = explicit_mains
        main_rule = "explicit_role"
    else:
        eligible_wheels = [w for w in ordered_wheels if w["explicit_role"] != "auxiliary"]
        has_explicit_aux = len(eligible_wheels) < len(ordered_wheels)
        chassis_wheels = [w for w in eligible_wheels if w["mount"] == "chassis"]
        chassis_driven = [w for w in chassis_wheels if w["driven"]]
        if chassis_driven:
            main_wheels, split_elevated = _filter_grounded_chassis_wheels(chassis_driven)
            if split_elevated:
                main_rule = "chassis_driven_grounded"
            elif has_explicit_aux:
                main_rule = "chassis_driven_explicit_aux"
            else:
                main_rule = "chassis_driven"
        elif chassis_wheels:
            main_wheels, split_elevated = _filter_grounded_chassis_wheels(chassis_wheels)
            main_rule = "chassis_all_passive_grounded_fallback" if split_elevated else "chassis_all_passive_fallback"
        elif eligible_wheels:
            main_wheels = list(eligible_wheels)
            main_rule = "all_wheels_mechanism_mounted_fallback"
        else:
            main_wheels = list(ordered_wheels)
            main_rule = "all_wheels_mechanism_mounted_fallback"

    main_ids = {w["id"] for w in main_wheels}
    aux_wheels = [w for w in ordered_wheels if w["id"] not in main_ids]

    raw_mechs = spec.get("mechanisms")
    if raw_mechs is None:
        raw_mechs = []
    if not isinstance(raw_mechs, list):
        raise ValueError("multibody_spec.mechanisms 须为数组。")
    mechanisms: list[dict[str, Any]] = []
    seen_mids: set[str] = set()
    for m in raw_mechs:
        if not isinstance(m, dict) or not isinstance(m.get("id"), str) or not m["id"]:
            raise ValueError("multibody_spec.mechanisms 含无效机构条目。")
        mid = m["id"]
        if mid in seen_mids:
            raise ValueError(f"multibody_spec.mechanisms 存在重复机构 id：{mid}")
        seen_mids.add(mid)
        ctrl_mode = str(m.get("control_mode") or "位置伺服")
        use_direct = bool(m.get("use_direct")) or ctrl_mode == "直驱"
        mechanisms.append({
            "id": mid,
            "name": str(m.get("name") or mid),
            "type": str(m.get("type") or "直线伸缩"),
            "mount": str(m.get("mount") or "chassis"),
            "control_mode": ctrl_mode,
            "use_direct": use_direct,
            "strategy": str(m.get("strategy") or ""),
        })

    return ordered_wheels, main_wheels, aux_wheels, main_rule, mechanisms


def _body_frame_x0(w: dict[str, Any], row0: dict[str, float]) -> float:
    """计算轮组在 t=0 时刻于车架体坐标系下的纵向坐标（+pitch 绕 -Y 抬起 +X 端）。"""
    if w["mount"] == "chassis":
        return float(w["dx"])
    dx_w = row0[f"{w['id']}_x"] - row0["xBody"]
    dz_w = row0[f"{w['id']}_z"] - row0["zBody"]
    p0 = row0["pitch"]
    return dx_w * math.cos(p0) + dz_w * math.sin(p0)


def _is_strictly_ahead(
    w_front: dict[str, Any],
    w_rear: dict[str, Any],
    row0: dict[str, float],
) -> bool:
    return _body_frame_x0(w_front, row0) > _body_frame_x0(w_rear, row0) + 1e-6


def _all_wheels_past(
    row: dict[str, float],
    wheels: list[dict[str, Any]],
    line_x: float,
    floor_z: float | None,
) -> bool:
    return all(
        row[f"{w['id']}_x"] - w["radius"] > line_x
        and (floor_z is None or row[f"{w['id']}_z"] - w["radius"] >= floor_z - PENETRATION_RATIO_LIMIT * w["radius"])
        for w in wheels
    )


def _compute_force_floor(
    rows: list[dict[str, float]],
    wheels: list[dict[str, Any]],
) -> tuple[float, list[str]]:
    force_columns = [
        f"{w['id']}_{suffix}"
        for w in wheels
        for suffix in ("contactNormal", "contactUp", "contactTangent")
        if f"{w['id']}_{suffix}" in rows[0]
    ]
    max_mag = max((abs(row[col]) for row in rows for col in force_columns), default=0.0)
    return 1e-5 + 1e-8 * max(1.0, max_mag), force_columns


def _contact_support_match(
    row: dict[str, float],
    x_col: str,
    z_col: str,
    cx_col: str,
    cz_col: str,
    cup_col: str,
    cn_col: str,
    radius: float,
    face_x: float,
    tread_end: float,
    target_z: float,
    force_floor: float,
) -> bool:
    cx = row[cx_col]
    cz = row[cz_col]
    cn = row[cn_col]
    cup = row[cup_col]
    return (
        face_x - SUPPORT_GEOMETRY_TOL_M <= cx <= tread_end + SUPPORT_GEOMETRY_TOL_M
        and abs(cz - target_z) <= SUPPORT_GEOMETRY_TOL_M
        and cn > force_floor
        and cup > force_floor
        and cup <= cn + force_floor
        and math.hypot(row[x_col] - cx, row[z_col] - cz) <= radius + SUPPORT_GEOMETRY_TOL_M
    )


def _ascent_step_witness(
    rows: list[dict[str, float]],
    wheel: dict[str, Any],
    role: str,
    step_def: dict[str, Any],
    start: int,
    force_floor: float,
) -> tuple[dict[str, Any], int | None]:
    wid = wheel["id"]
    radius = wheel["radius"]
    face_x = step_def["face_x_m"]
    z_high = step_def["z_high_m"]
    tread_end = step_def["tread_end_x_m"]
    face_index = step_def["face_index"]
    x_col, z_col = f"{wid}_x", f"{wid}_z"

    near = first_sample(rows, lambda r: r[x_col] + radius >= face_x, start)
    if near is None:
        return {"role": role, "status": "未到达"}, None

    edge = first_sample(rows, lambda r: r[x_col] - radius > face_x, near)
    clear = first_sample(
        rows,
        lambda r: r[x_col] - radius > face_x
        and r[z_col] - radius >= z_high - PENETRATION_RATIO_LIMIT * radius,
        near,
    )
    stop = edge + 1 if edge is not None else len(rows)

    result: dict[str, Any] = {
        "role": role,
        "approach": sample(rows, near, x_col, z_col),
    }
    if edge is not None:
        result["rear_edge_first_crossing"] = sample(rows, edge, x_col, z_col)
    if clear is not None:
        result["clearance"] = sample(rows, clear, x_col, z_col)

    ss_col, ts_col = f"{wid}_supportStep", f"{wid}_topSupport"
    if ss_col in rows[0] and ts_col in rows[0]:
        reported = next(
            (
                idx
                for idx in range(near, stop)
                if abs(rows[idx][ss_col] - face_index) <= 1e-9 and rows[idx][ts_col] > 0.0
            ),
            None,
        )
        if reported is not None:
            result["model_support_marker"] = sample(rows, reported, ss_col, ts_col)

    cx_col, cz_col, cup_col, cn_col = (
        f"{wid}_contactX",
        f"{wid}_contactZ",
        f"{wid}_contactUp",
        f"{wid}_contactNormal",
    )
    if not all(col in rows[0] for col in (cx_col, cz_col, cup_col, cn_col)):
        result["status"] = "缺独立支撑信号"
        return result, near

    support = next(
        (
            idx
            for idx in range(near, stop)
            if _contact_support_match(
                rows[idx], x_col, z_col, cx_col, cz_col, cup_col, cn_col,
                radius, face_x, tread_end, z_high, force_floor,
            )
        ),
        None,
    )
    if support is not None:
        result["support"] = sample(rows, support, cx_col, cz_col, cup_col, cn_col)

    if clear is None:
        result["status"] = "轮后缘或轮底尚未满足通过条件"
    elif support is None:
        result["status"] = "通过窗口无实证竖向支撑"
    else:
        result["status"] = "通过"
    return result, near


def _descent_step_witness(
    rows: list[dict[str, float]],
    wheel: dict[str, Any],
    role: str,
    step_def: dict[str, Any],
    start: int,
    force_floor: float,
) -> tuple[dict[str, Any], int | None]:
    wid = wheel["id"]
    radius = wheel["radius"]
    face_x = step_def["face_x_m"]
    z_low = step_def["z_low_m"]
    tread_end = step_def["tread_end_x_m"]
    x_col, z_col = f"{wid}_x", f"{wid}_z"

    near = first_sample(rows, lambda r: r[x_col] + radius >= face_x, start)
    if near is None:
        return {"role": role, "status": "未到达"}, None

    if math.isinf(tread_end):
        land_stop = len(rows)
    else:
        past_tread = first_sample(rows, lambda r: r[x_col] - radius > tread_end, near)
        land_stop = past_tread if past_tread is not None else len(rows)

    clear = first_sample(
        rows,
        lambda r: r[x_col] - radius > face_x
        and r[z_col] - radius >= z_low - PENETRATION_RATIO_LIMIT * radius,
        near,
    )

    result: dict[str, Any] = {
        "role": role,
        "approach": sample(rows, near, x_col, z_col),
    }
    if clear is not None:
        result["clearance"] = sample(rows, clear, x_col, z_col)

    cx_col, cz_col, cup_col, cn_col = (
        f"{wid}_contactX",
        f"{wid}_contactZ",
        f"{wid}_contactUp",
        f"{wid}_contactNormal",
    )
    if not all(col in rows[0] for col in (cx_col, cz_col, cup_col, cn_col)):
        result["status"] = "缺独立支撑信号"
        return result, near

    support = next(
        (
            idx
            for idx in range(near, land_stop)
            if _contact_support_match(
                rows[idx], x_col, z_col, cx_col, cz_col, cup_col, cn_col,
                radius, face_x, tread_end, z_low, force_floor,
            )
        ),
        None,
    )
    if support is not None:
        result["support"] = sample(rows, support, cx_col, cz_col, cup_col, cn_col)

    if clear is None:
        result["status"] = "轮后缘或轮底尚未满足通过条件"
    elif support is None:
        result["status"] = "通过窗口无实证竖向支撑"
    else:
        result["status"] = "通过"
    return result, near


def _evaluate_step_order(
    step_wheels: dict[str, dict[str, Any]],
    main_wheels: list[dict[str, Any]],
    row0: dict[str, float],
) -> tuple[bool, bool | None]:
    main_all_passed = all(step_wheels[w["id"]]["status"] == "通过" for w in main_wheels)
    if len(main_wheels) < 2:
        has_clear = all("clearance" in step_wheels[w["id"]] for w in main_wheels)
        return main_all_passed, (True if has_clear else None)
    if not all("clearance" in step_wheels[w["id"]] for w in main_wheels):
        return main_all_passed, None
    order_ok = True
    for i in range(len(main_wheels)):
        w_front = main_wheels[i]
        t_front = step_wheels[w_front["id"]]["clearance"]["time_s"]
        for j in range(i + 1, len(main_wheels)):
            w_rear = main_wheels[j]
            if not _is_strictly_ahead(w_front, w_rear, row0):
                continue
            t_rear = step_wheels[w_rear["id"]]["clearance"]["time_s"]
            if not (t_front < t_rear):
                order_ok = False
                break
        if not order_ok:
            break
    return main_all_passed, order_ok


def _evaluate_events(
    rows: list[dict[str, float]],
    terrain: dict[str, Any],
    ordered_wheels: list[dict[str, Any]],
    main_wheels: list[dict[str, Any]],
    params: dict[str, Any],
) -> dict[str, Any]:
    force_floor, force_columns = _compute_force_floor(rows, ordered_wheels)
    main_ids = {w["id"] for w in main_wheels}
    ascent_defs = terrain["ascent_defs"]
    descent_defs = terrain["descent_defs"]
    faces = terrain["faces"]
    levels = terrain["levels"]
    n_up = len(ascent_defs)
    n_down = len(descent_defs)
    x_cols = tuple(f"{w['id']}_x" for w in ordered_wheels)
    z_cols = tuple(f"{w['id']}_z" for w in ordered_wheels)

    bidirectional_up_then_down = (
        n_up > 0 and n_down > 0 and ascent_defs[-1]["face_x_m"] < descent_defs[0]["face_x_m"]
    )
    front_main_group = [
        w for w in main_wheels if not _is_strictly_ahead(main_wheels[0], w, rows[0])
    ]

    down_entries: dict[str, int | None] = {}
    down_entry_first: int | None = None
    if n_down > 0:
        down_entry_x = descent_defs[0]["face_x_m"]
        down_entries = {
            w["id"]: first_sample(rows, lambda r, col=f"{w['id']}_x": r[col] > down_entry_x)
            for w in ordered_wheels
        }
        present_main_entries = [down_entries[w["id"]] for w in main_wheels if down_entries[w["id"]] is not None]
        if present_main_entries:
            down_entry_first = min(present_main_entries)

    # 1. 上行逐级反算
    ascent_steps: list[dict[str, Any]] = []
    up_exit_mode: str | None = None
    if n_up > 0:
        up_starts = {w["id"]: 0 for w in ordered_wheels}
        for sdef in ascent_defs:
            step_wheels: dict[str, dict[str, Any]] = {}
            for w in ordered_wheels:
                wid = w["id"]
                role = "main" if wid in main_ids else "auxiliary"
                witness, near = _ascent_step_witness(rows, w, role, sdef, up_starts[wid], force_floor)
                step_wheels[wid] = witness
                up_starts[wid] = near if near is not None else len(rows)
            main_all_passed, main_order_ok = _evaluate_step_order(step_wheels, main_wheels, rows[0])
            tread_end = sdef["tread_end_x_m"]
            ascent_steps.append({
                "step": sdef["step"],
                "face_index": sdef["face_index"],
                "face_x_m": sdef["face_x_m"],
                "z_low_m": sdef["z_low_m"],
                "z_high_m": sdef["z_high_m"],
                "rise_m": sdef["rise_m"],
                "tread_end_x_m": None if math.isinf(tread_end) else tread_end,
                "wheels": step_wheels,
                "main_wheels_all_passed": main_all_passed,
                "main_order_ok": main_order_ok,
                "passed": bool(main_order_ok) and main_all_passed,
            })

        last_up_face_x = ascent_defs[-1]["face_x_m"]
        if "upExitX" in params and params["upExitX"] is not None:
            raw_up_exit = params["upExitX"]
            if not tools.finite(raw_up_exit):
                raise ValueError(f"显式参数 upExitX 非有限数值：{raw_up_exit!r}")
            up_exit_x = float(raw_up_exit)
            if up_exit_x < last_up_face_x - 1e-9:
                raise ValueError(
                    f"显式 upExitX（{up_exit_x} m）不得早于最后一个上行立面（{last_up_face_x} m）。"
                )
            if bidirectional_up_then_down and up_exit_x > descent_defs[0]["face_x_m"] + 1e-9:
                raise ValueError(
                    f"双向楼梯显式 upExitX（{up_exit_x} m）不得越过首个下行立面（{descent_defs[0]['face_x_m']} m）。"
                )
        else:
            up_exit_x = last_up_face_x

        platform_z = levels[bisect_right(faces, max(up_exit_x, last_up_face_x))]
        simultaneous_up_exit_idx = first_sample(
            rows, lambda r: _all_wheels_past(r, ordered_wheels, up_exit_x, platform_z)
        )

        per_wheel_exit_report: dict[str, Any] | None = None
        if bidirectional_up_then_down:
            landing_span = descent_defs[0]["face_x_m"] - up_exit_x
            frontmost_x0 = _body_frame_x0(ordered_wheels[0], rows[0])
            rearmost_x0 = _body_frame_x0(ordered_wheels[-1], rows[0])
            wheel_span = frontmost_x0 - rearmost_x0
            r_frontmost = ordered_wheels[0]["radius"]
            r_rearmost = ordered_wheels[-1]["radius"]
            footprint_span = max(
                wheel_span + r_frontmost + r_rearmost,
                max(_body_frame_x0(w, rows[0]) + w["radius"] for w in ordered_wheels)
                - min(_body_frame_x0(w, rows[0]) - w["radius"] for w in ordered_wheels),
            )
            is_narrow_landing = landing_span <= footprint_span + 1e-6
            if simultaneous_up_exit_idx is not None and (
                not is_narrow_landing
                or down_entry_first is None
                or simultaneous_up_exit_idx < down_entry_first
            ):
                up_exit_idx = simultaneous_up_exit_idx
                up_exit_mode = "simultaneous"
            elif is_narrow_landing:
                up_exit_mode = "narrow_landing_per_wheel"
                per_wheel_idxs = {
                    w["id"]: first_sample(
                        rows,
                        lambda r, wid=w["id"], rad=w["radius"]: (
                            r[f"{wid}_x"] - rad > up_exit_x
                            and r[f"{wid}_z"] - rad >= platform_z - PENETRATION_RATIO_LIMIT * rad
                        ),
                    )
                    for w in ordered_wheels
                }
                per_wheel_exit_report = {
                    w["id"]: (
                        None
                        if per_wheel_idxs[w["id"]] is None
                        else sample(rows, per_wheel_idxs[w["id"]], f"{w['id']}_x", f"{w['id']}_z")
                    )
                    for w in ordered_wheels
                }
                if all(idx is not None for idx in per_wheel_idxs.values()):
                    up_exit_idx = max(idx for idx in per_wheel_idxs.values() if idx is not None)
                else:
                    up_exit_idx = None
            else:
                up_exit_idx = simultaneous_up_exit_idx
                up_exit_mode = "simultaneous"
        else:
            up_exit_idx = simultaneous_up_exit_idx
            up_exit_mode = "simultaneous"

        first_ascent_x = ascent_defs[0]["face_x_m"]
        born_past_first_riser = any(
            rows[0][f"{w['id']}_x"] - w["radius"] > first_ascent_x + 1e-9
            for w in front_main_group
        )
        last_up_main_clear = max(
            (
                st["wheels"][w["id"]]["clearance"]["csv_row"] - 2
                for st in ascent_steps
                for w in main_wheels
                if "clearance" in st["wheels"][w["id"]]
            ),
            default=-1,
        )
        up_completed = bool(
            not born_past_first_riser
            and up_exit_idx is not None
            and up_exit_idx >= last_up_main_clear
            and all(st["passed"] for st in ascent_steps)
        )
        ascent_last_confirmed = next((idx for idx, st in enumerate(ascent_steps) if not st["passed"]), n_up)
        ascent_report: dict[str, Any] = {
            "applicable": True,
            "count": n_up,
            "passed_count": sum(1 for st in ascent_steps if st["passed"]),
            "last_confirmed_step": ascent_last_confirmed,
            "steps": ascent_steps,
            "force_floor_N": force_floor,
            "force_floor_input_columns": force_columns,
            "exit_line_m": up_exit_x,
            "platform_z_m": platform_z,
            "exit_mode": up_exit_mode,
            "exit_geometry": None if up_exit_idx is None else sample(rows, up_exit_idx, *x_cols, *z_cols),
            "born_past_first_riser": born_past_first_riser,
            "completed": up_completed,
        }
        if per_wheel_exit_report is not None:
            ascent_report["per_wheel_exit"] = per_wheel_exit_report
    else:
        up_exit_idx = None
        up_completed = None
        ascent_report = {
            "applicable": False,
            "count": 0,
            "passed_count": 0,
            "last_confirmed_step": 0,
            "steps": [],
            "force_floor_N": force_floor,
            "force_floor_input_columns": force_columns,
            "exit_line_m": None,
            "platform_z_m": None,
            "exit_mode": None,
            "exit_geometry": None,
            "born_past_first_riser": None,
            "completed": None,
        }

    # 2. 下行逐级反算与正向下楼姿态判定
    descent_steps: list[dict[str, Any]] = []
    if n_down > 0:
        down_starts = {w["id"]: 0 for w in ordered_wheels}
        for sdef in descent_defs:
            step_wheels = {}
            for w in ordered_wheels:
                wid = w["id"]
                role = "main" if wid in main_ids else "auxiliary"
                witness, near = _descent_step_witness(rows, w, role, sdef, down_starts[wid], force_floor)
                step_wheels[wid] = witness
                down_starts[wid] = near if near is not None else len(rows)
            main_all_passed, main_order_ok = _evaluate_step_order(step_wheels, main_wheels, rows[0])
            tread_end = sdef["tread_end_x_m"]
            descent_steps.append({
                "step": sdef["step"],
                "face_index": sdef["face_index"],
                "face_x_m": sdef["face_x_m"],
                "z_high_m": sdef["z_high_m"],
                "z_low_m": sdef["z_low_m"],
                "drop_m": sdef["drop_m"],
                "tread_end_x_m": None if math.isinf(tread_end) else tread_end,
                "wheels": step_wheels,
                "main_wheels_all_passed": main_all_passed,
                "main_order_ok": main_order_ok,
                "passed": bool(main_order_ok) and main_all_passed,
            })

        down_entry_x = descent_defs[0]["face_x_m"]
        main_entry_idxs = [down_entries[w["id"]] for w in main_wheels]
        all_main_entered = all(idx is not None for idx in main_entry_idxs)
        entry_first = min(idx for idx in main_entry_idxs if idx is not None) if all_main_entered else None
        entry_last = max(idx for idx in main_entry_idxs if idx is not None) if all_main_entered else None

        if all_main_entered and entry_first is not None and entry_last is not None:
            strictly_ahead_pairs = [
                (main_wheels[i], main_wheels[j])
                for i in range(len(main_wheels))
                for j in range(i + 1, len(main_wheels))
                if _is_strictly_ahead(main_wheels[i], main_wheels[j], rows[0])
            ]
            pair_order_ok = all(
                down_entries[w_a["id"]] <= down_entries[w_b["id"]]  # type: ignore[operator]
                for w_a, w_b in strictly_ahead_pairs
            )
            facing = bool(
                pair_order_ok
                and all(
                    math.cos(r["pitch"]) > 0.0
                    and all(
                        r[f"{w_a['id']}_x"] > r[f"{w_b['id']}_x"]
                        for w_a, w_b in strictly_ahead_pairs
                    )
                    for r in rows[entry_first : entry_last + 1]
                )
            )
        else:
            facing = False

        if bidirectional_up_then_down:
            if up_exit_mode == "narrow_landing_per_wheel":
                last_ascent_step_wheels = ascent_steps[-1]["wheels"]
                front_group_clears = [
                    last_ascent_step_wheels[w["id"]]["clearance"]["csv_row"] - 2
                    for w in front_main_group
                    if "clearance" in last_ascent_step_wheels[w["id"]]
                ]
                front_cleared_before_down = (
                    len(front_group_clears) == len(front_main_group)
                    and entry_first is not None
                    and max(front_group_clears) < entry_first
                )
                entered_ok = bool(
                    facing
                    and entry_first is not None
                    and entry_first > 0
                    and front_cleared_before_down
                )
            else:
                entered_ok = bool(
                    facing
                    and entry_first is not None
                    and entry_first > 0
                    and up_exit_idx is not None
                    and up_exit_idx < entry_first
                )
        else:
            entered_ok = bool(facing and entry_first is not None and entry_first > 0)

        last_down_face_x = descent_defs[-1]["face_x_m"]
        if "downExitX" in params and params["downExitX"] is not None:
            raw_down_exit = params["downExitX"]
            if not tools.finite(raw_down_exit):
                raise ValueError(f"显式参数 downExitX 非有限数值：{raw_down_exit!r}")
            down_exit_x = float(raw_down_exit)
            if down_exit_x < last_down_face_x - 1e-9:
                raise ValueError(
                    f"显式 downExitX（{down_exit_x} m）不得早于最后一个下行立面（{last_down_face_x} m）。"
                )
        else:
            down_exit_x = last_down_face_x

        bottom_floor_z = levels[bisect_right(faces, max(down_exit_x, last_down_face_x))]
        down_exit_idx = first_sample(
            rows,
            lambda r: _all_wheels_past(r, ordered_wheels, down_exit_x, bottom_floor_z),
        )
        last_down_main_clear = max(
            (
                st["wheels"][w["id"]]["clearance"]["csv_row"] - 2
                for st in descent_steps
                for w in main_wheels
                if "clearance" in st["wheels"][w["id"]]
            ),
            default=-1,
        )
        departed_ok = bool(
            down_exit_idx is not None
            and entry_last is not None
            and down_exit_idx >= entry_last
            and down_exit_idx >= last_down_main_clear
        )
        down_completed = bool(entered_ok and departed_ok and all(st["passed"] for st in descent_steps))
        descent_last_confirmed = next((idx for idx, st in enumerate(descent_steps) if not st["passed"]), n_down)
        wheel_entries_report = {
            w["id"]: (
                None
                if down_entries[w["id"]] is None
                else sample(rows, down_entries[w["id"]], f"{w['id']}_x", f"{w['id']}_z", "pitch")
            )
            for w in ordered_wheels
        }
        descent_report: dict[str, Any] = {
            "applicable": True,
            "count": n_down,
            "passed_count": sum(1 for st in descent_steps if st["passed"]),
            "last_confirmed_step": descent_last_confirmed,
            "steps": descent_steps,
            "force_floor_N": force_floor,
            "force_floor_input_columns": force_columns,
            "entry_line_m": down_entry_x,
            "wheel_entries": wheel_entries_report,
            "facing_and_in_order": facing,
            "entered_after_up_exit": entered_ok,
            "exit_line_m": down_exit_x,
            "exit_floor_z_m": bottom_floor_z,
            "whole_vehicle_exit": None if down_exit_idx is None else sample(rows, down_exit_idx, *x_cols, *z_cols),
            "departed_after_entry": departed_ok,
            "completed": down_completed,
        }
    else:
        down_completed = None
        descent_report = {
            "applicable": False,
            "count": 0,
            "passed_count": 0,
            "last_confirmed_step": 0,
            "steps": [],
            "force_floor_N": force_floor,
            "force_floor_input_columns": force_columns,
            "entry_line_m": None,
            "wheel_entries": {},
            "facing_and_in_order": None,
            "entered_after_up_exit": None,
            "exit_line_m": None,
            "exit_floor_z_m": None,
            "whole_vehicle_exit": None,
            "departed_after_entry": None,
            "completed": None,
        }

    # 3. 翻车独立定性（|pitch| >= 90°）
    tip_idx = first_sample(rows, lambda r: abs(r["pitch"]) >= TIP_OVER_RAD)
    max_pitch_peak = peak(rows, lambda r: abs(r["pitch"]), "pitch", "xBody", "zBody")
    tip_over = {
        "threshold_deg": 90.0,
        "occurred": tip_idx is not None,
        "first_event": (
            None
            if tip_idx is None
            else sample(rows, tip_idx, "pitch", "xBody", "zBody")
            | {"pitch_deg": math.degrees(rows[tip_idx]["pitch"])}
        ),
        "max_abs_pitch_rad": max_pitch_peak["value"],
        "max_abs_pitch_deg": math.degrees(max_pitch_peak["value"]),
        "max_abs_pitch_sample": max_pitch_peak,
    }

    task_events_met = bool(
        not tip_over["occurred"]
        and (n_up == 0 or bool(up_completed))
        and (n_down == 0 or bool(down_completed))
    )

    return {
        "terrain_type": terrain["terrain_type"],
        "ascent": ascent_report,
        "descent": descent_report,
        "tip_over": tip_over,
        "task_events_met": task_events_met,
    }


def _sampled_polyline_geometry(
    rows: list[dict[str, float]],
    wheels: list[dict[str, Any]],
    faces: list[float],
    levels: list[float],
) -> dict[str, dict[str, Any]]:
    bounds = [-math.inf, *faces, math.inf]

    def distance(x: float, z: float, radius: float) -> tuple[float, float]:
        if not faces:
            z0 = levels[0]
            if z < z0:
                depth = z0 - z
                return depth, 1.0 + depth / radius
            return 0.0, max(0.0, 1.0 - (z - z0) / radius)
        inside = z < levels[bisect_right(faces, x)]
        left = 0 if inside else bisect_left(faces, x - radius)
        right = len(faces) if inside else bisect_right(faces, x + radius)
        nearest = min(
            math.hypot(max(bounds[i] - x, x - bounds[i + 1], 0.0), z - levels[i])
            for i in range(left, right + 1)
        )
        for i in range(left, right):
            low = min(levels[i], levels[i + 1])
            high = max(levels[i], levels[i + 1])
            nearest = min(nearest, math.hypot(x - faces[i], max(low - z, z - high, 0.0)))
        if inside:
            return nearest, 1.0 + nearest / radius
        return 0.0, max(0.0, 1.0 - nearest / radius)

    result: dict[str, dict[str, Any]] = {}
    for w in wheels:
        wid = w["id"]
        radius = w["radius"]
        x_col, z_col = f"{wid}_x", f"{wid}_z"
        deepest = (0.0, 0)
        greatest = (0.0, 0)
        for idx, row in enumerate(rows):
            depth, ratio = distance(row[x_col], row[z_col], radius)
            if not (math.isfinite(depth) and math.isfinite(ratio)):
                raise ValueError(f"轮组 {wid} 折线几何复算产生非有限数值。")
            if depth > deepest[0]:
                deepest = (depth, idx)
            if ratio > greatest[0]:
                greatest = (ratio, idx)
        result[wid] = {
            "center_intrusion_m": sample(rows, deepest[1], x_col, z_col) | {"value": deepest[0]},
            "penetration_ratio": sample(rows, greatest[1], x_col, z_col) | {"value": greatest[0]},
        }
    return result


def _compute_height_difference(
    rows: list[dict[str, float]],
    ordered_wheels: list[dict[str, Any]],
    main_wheels: list[dict[str, Any]],
    aux_wheels: list[dict[str, Any]],
) -> dict[str, Any]:
    if len(ordered_wheels) < 2:
        return {"status": "未提供", "reason": "轮组数量少于 2，无法计算轮组间高度差。"}

    front_main = main_wheels[0]
    front_aux = [w for w in aux_wheels if _is_strictly_ahead(w, front_main, rows[0])]
    if front_aux:
        w_a = front_aux[0]
        w_b = front_main
    else:
        front_main_bottom_z0 = rows[0][f"{front_main['id']}_z"] - front_main["radius"]
        elevated_aux = [
            w for w in aux_wheels
            if (
                (
                    w["mount"] == "chassis"
                    and front_main["mount"] == "chassis"
                    and (w["dz"] - w["radius"]) - (front_main["dz"] - front_main["radius"]) > ELEVATED_AUX_WHEEL_CLEARANCE_M + 1e-9
                )
                or (rows[0][f"{w['id']}_z"] - w["radius"] > front_main_bottom_z0 + ELEVATED_AUX_WHEEL_CLEARANCE_M + 1e-9)
            )
        ]
        if elevated_aux:
            w_a = elevated_aux[0]
            w_b = front_main
        else:
            w_a = ordered_wheels[0]
            w_b = ordered_wheels[-1]

    za_col, zb_col = f"{w_a['id']}_z", f"{w_b['id']}_z"
    diffs = [r[za_col] - r[zb_col] for r in rows]
    min_idx = min(range(len(rows)), key=lambda i: diffs[i])
    max_idx = max(range(len(rows)), key=lambda i: diffs[i])

    return {
        "status": "已汇总",
        "pair": f"{w_a['id']} - {w_b['id']}",
        "label": f"{w_a['name']} 相对 {w_b['name']}（{w_a['id']}_z - {w_b['id']}_z）",
        "wheel_a": w_a["id"],
        "wheel_b": w_b["id"],
        "start_m": diffs[0],
        "end_m": diffs[-1],
        "minimum": sample(rows, min_idx, za_col, zb_col) | {"value": diffs[min_idx]},
        "maximum": sample(rows, max_idx, za_col, zb_col) | {"value": diffs[max_idx]},
        "z_range_by_wheel_m": {
            w["id"]: {
                "start": rows[0][f"{w['id']}_z"],
                "end": rows[-1][f"{w['id']}_z"],
                "min": min(r[f"{w['id']}_z"] for r in rows),
                "max": max(r[f"{w['id']}_z"] for r in rows),
            }
            for w in ordered_wheels
        },
    }


def _evaluate_credibility_and_components(
    rows: list[dict[str, float]],
    terrain: dict[str, Any],
    ordered_wheels: list[dict[str, Any]],
    main_wheels: list[dict[str, Any]],
    aux_wheels: list[dict[str, Any]],
    main_rule: str,
    mechanisms: list[dict[str, Any]],
    params: dict[str, Any],
    events: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    problems: list[str] = []
    cred: dict[str, Any] = {}
    total_duration_s = max(0.0, rows[-1]["time"] - rows[0]["time"])
    main_ids = {w["id"] for w in main_wheels}

    # 1. 能量守恒与累计耗散非减
    energy_cols = ("mechanicalEnergy", "driveWork", "dissipatedEnergy")
    missing_energy = sorted(set(energy_cols) - rows[0].keys())
    if missing_energy:
        problems.append("缺少能量残差的复算列 " + "、".join(missing_energy))
    else:
        initial = rows[0]

        def energy_residual(row: dict[str, float]) -> float:
            change = row["mechanicalEnergy"] - initial["mechanicalEnergy"]
            work = row["driveWork"] - initial["driveWork"]
            dissipation = row["dissipatedEnergy"] - initial["dissipatedEnergy"]
            denom = max(1.0, abs(change) + abs(work) + dissipation)
            res = abs(change - work + dissipation) / denom
            if not math.isfinite(res):
                raise ValueError("能量残差复算产生非有限数值。")
            return res

        res_peak = peak(rows, energy_residual, *energy_cols)
        cred["integrated_energy_residual_ratio"] = res_peak
        diss_below_init = any(
            row["dissipatedEnergy"] < initial["dissipatedEnergy"] - DISSIPATION_NEG_TOL_J
            for row in rows
        )
        min_step_delta = 0.0
        running_max = initial["dissipatedEnergy"]
        max_drop_from_peak = 0.0
        for i in range(1, len(rows)):
            d_i = rows[i]["dissipatedEnergy"]
            delta = d_i - rows[i - 1]["dissipatedEnergy"]
            if delta < min_step_delta:
                min_step_delta = delta
            drop = running_max - d_i
            if drop > max_drop_from_peak:
                max_drop_from_peak = drop
            if d_i > running_max:
                running_max = d_i
        peak_dissipated = running_max
        diss_drop_tol_J = max(DISSIPATION_STEP_TOL_J, DISSIPATION_DROP_REL_TOL * max(1.0, peak_dissipated))
        diss_decreased = max_drop_from_peak > diss_drop_tol_J
        cred["energy"] = {
            "final_delta_mechanical_energy_J": rows[-1]["mechanicalEnergy"] - initial["mechanicalEnergy"],
            "final_drive_work_J": rows[-1]["driveWork"] - initial["driveWork"],
            "final_dissipated_energy_J": rows[-1]["dissipatedEnergy"] - initial["dissipatedEnergy"],
            "peak_dissipated_energy_J": peak_dissipated,
            "dissipation_non_negative": not diss_below_init,
            "dissipation_non_decreasing": not diss_decreased,
            "min_dissipation_step_delta_J": min_step_delta,
            "max_dissipation_drop_from_peak_J": max_drop_from_peak,
            "dissipation_drop_tolerance_J": diss_drop_tol_J,
        }
        if res_peak["value"] > ENERGY_RATIO_LIMIT:
            problems.append(
                f"积分功能量残差比超出 {ENERGY_RATIO_LIMIT:g}（峰值 {res_peak['value']:.6g}）。"
            )
        if diss_below_init or diss_decreased:
            diss_details: list[str] = []
            if diss_below_init:
                diss_details.append(f"低于初值超过 {DISSIPATION_NEG_TOL_J:g} J")
            if diss_decreased:
                diss_details.append(
                    f"较历史峰值下降 {max_drop_from_peak:.4g} J，超出容差 {diss_drop_tol_J:.4g} J"
                    f"（max({DISSIPATION_STEP_TOL_J:g}, {DISSIPATION_DROP_REL_TOL:g}×max(1, 峰值 {peak_dissipated:.4g} J))）"
                )
            problems.append("累计耗散能量出现非物理下降（" + "；".join(diss_details) + "）。")

    # 2. 独立折线几何压入比与轮心穿入复算
    geom_by_wheel = _sampled_polyline_geometry(rows, ordered_wheels, terrain["faces"], terrain["levels"])
    cred["terrain_geometry_by_wheel"] = geom_by_wheel
    for w in ordered_wheels:
        wid = w["id"]
        g = geom_by_wheel[wid]
        if g["center_intrusion_m"]["value"] > CENTER_INTRUSION_LIMIT_M:
            problems.append(
                f"轮组 {wid} 轮心根据折线地形复算穿入实体（最大 {g['center_intrusion_m']['value']:.4g} m > 1e-7 m）。"
            )
        if g["penetration_ratio"]["value"] > PENETRATION_RATIO_LIMIT + 1e-12:
            problems.append(
                f"轮组 {wid} 压入比根据折线地形复算超出 0.20（最大 {g['penetration_ratio']['value']:.4f}）。"
            )

    # 3. 各轮自报压缩/穿入/驱动扭矩红线及力学统计
    pen_by_wheel: dict[str, Any] = {}
    intr_by_wheel: dict[str, Any] = {}
    torque_by_wheel: dict[str, Any] = {}
    wheels_by_id: dict[str, Any] = {}

    ascent_steps = events["ascent"]["steps"]
    descent_steps = events["descent"]["steps"]

    for w in ordered_wheels:
        wid = w["id"]
        radius = w["radius"]
        comp_col = f"{wid}_compression"
        comp_ratio_col = f"{wid}_compressionRatio"
        intr_col = f"{wid}_centerIntrusion"
        torque_col = f"{wid}_driveTorque"

        reported_comp_ratio_val: float | None = None
        if comp_col in rows[0]:
            p_ratio = peak(rows, lambda r, c=comp_col, rad=radius: r[c] / rad, comp_col)
            pen_by_wheel[wid] = p_ratio
            reported_comp_ratio_val = p_ratio["value"]
            neg_comp = any(r[comp_col] < -1e-9 for r in rows)
            extra_ratio_bad = (
                comp_ratio_col in rows[0]
                and (
                    any(r[comp_ratio_col] < -1e-9 for r in rows)
                    or max(r[comp_ratio_col] for r in rows) > PENETRATION_RATIO_LIMIT
                )
            )
            if p_ratio["value"] > PENETRATION_RATIO_LIMIT or neg_comp or extra_ratio_bad:
                problems.append(f"轮组 {wid} 自报压入比超出 0–0.20。")
        elif comp_ratio_col in rows[0]:
            p_ratio = peak(rows, lambda r, c=comp_ratio_col: r[c], comp_ratio_col)
            pen_by_wheel[wid] = p_ratio
            reported_comp_ratio_val = p_ratio["value"]
            if p_ratio["value"] > PENETRATION_RATIO_LIMIT or any(r[comp_ratio_col] < -1e-9 for r in rows):
                problems.append(f"轮组 {wid} 自报压入比超出 0–0.20。")
        else:
            problems.append(f"轮组 {wid} 缺少压入比复算列（{comp_col} 或 {comp_ratio_col}）。")

        reported_intr_val: float | None = None
        if intr_col in rows[0]:
            p_intr = peak(rows, lambda r, c=intr_col: r[c], intr_col)
            intr_by_wheel[wid] = p_intr
            reported_intr_val = p_intr["value"]
            if p_intr["value"] > CENTER_INTRUSION_LIMIT_M or any(r[intr_col] < -1e-9 for r in rows):
                problems.append(f"轮组 {wid} 自报轮心穿入超出 0–1e-7 m。")
        else:
            problems.append(f"轮组 {wid} 缺少轮心穿入复算列 {intr_col}。")

        max_abs_torque_val: float | None = None
        max_abs_torque_sample: dict[str, Any] | None = None
        util_ratio: float | None = None
        sat_duration_s: float | None = None
        sat_ratio: float | None = None
        tlim = w["torque_limit_Nm"]
        if w["driven"] and w.get("torque_limit_binding_invalid"):
            problems.append(
                f"主动轮 {wid} 已声明绑定限扭参数 {w['torque_limit_param']}，但清单 parameters 缺失或取值非正数。"
            )
        if torque_col in rows[0]:
            t_peak = peak(rows, lambda r, c=torque_col: abs(r[c]), torque_col)
            max_abs_torque_val = t_peak["value"]
            max_abs_torque_sample = t_peak
            torque_by_wheel[wid] = t_peak | {"driven": w["driven"], "limit_Nm": tlim}
            if w["driven"]:
                if tlim is not None:
                    if t_peak["value"] > tlim + TORQUE_TOLERANCE_NM:
                        problems.append(
                            f"主动轮 {wid} 驱动扭矩超限（峰值 {t_peak['value']:.4g} N·m > 限值 {tlim:.4g} N·m）。"
                        )
                    util_ratio = t_peak["value"] / tlim
                    _, sat_dur = _active_duration_and_count(
                        rows,
                        lambda r, c=torque_col, lim=tlim: abs(r[c]) >= SATURATION_RATIO_THRESHOLD * lim,
                    )
                    sat_duration_s = sat_dur
                    sat_ratio = min(1.0, sat_dur / total_duration_s) if total_duration_s > 0.0 else 0.0
            else:
                if t_peak["value"] > PASSIVE_TORQUE_LIMIT_NM:
                    problems.append(
                        f"从动轮 {wid} 出现非零驱动扭矩（峰值 {t_peak['value']:.6g} N·m > 1e-7 N·m）。"
                    )
        else:
            problems.append(f"轮组 {wid} 缺少驱动扭矩复算列 {torque_col}。")

        geom_comp_val = geom_by_wheel[wid]["penetration_ratio"]["value"]
        geom_intr_val = geom_by_wheel[wid]["center_intrusion_m"]["value"]
        max_comp_val = max(
            v for v in (reported_comp_ratio_val, geom_comp_val) if v is not None
        )
        max_intr_val = max(
            v for v in (reported_intr_val, geom_intr_val) if v is not None
        )

        cn_col, cup_col = f"{wid}_contactNormal", f"{wid}_contactUp"
        rel_w_col, cw_col = f"{wid}_relOmega", f"{wid}_omegaCW"
        asc_passed_w = sum(1 for st in ascent_steps if st["wheels"][wid]["status"] == "通过")
        desc_passed_w = sum(1 for st in descent_steps if st["wheels"][wid]["status"] == "通过")

        wheels_by_id[wid] = {
            "id": wid,
            "name": w["name"],
            "role": "main" if wid in main_ids else "auxiliary",
            "mount": w["mount"],
            "driven": w["driven"],
            "dx_m": w["dx"],
            "dz_m": w["dz"],
            "radius_m": radius,
            "x_start_m": rows[0][f"{wid}_x"],
            "x_end_m": rows[-1][f"{wid}_x"],
            "z_min_m": min(r[f"{wid}_z"] for r in rows),
            "z_max_m": max(r[f"{wid}_z"] for r in rows),
            "torque_limit_Nm": tlim,
            "max_abs_torque_Nm": max_abs_torque_val,
            "max_abs_torque_sample": max_abs_torque_sample,
            "torque_utilization_ratio": util_ratio,
            "torque_saturation_duration_s": sat_duration_s,
            "torque_saturation_ratio": sat_ratio,
            "max_compression_ratio": max_comp_val,
            "max_reported_compression_ratio": reported_comp_ratio_val,
            "max_geometry_compression_ratio": geom_comp_val,
            "max_center_intrusion_m": max_intr_val,
            "max_contact_normal_N": max(r[cn_col] for r in rows) if cn_col in rows[0] else None,
            "max_contact_up_N": max(r[cup_col] for r in rows) if cup_col in rows[0] else None,
            "max_abs_rel_omega_rad_s": max(abs(r[rel_w_col]) for r in rows) if rel_w_col in rows[0] else None,
            "max_abs_omega_cw_rad_s": max(abs(r[cw_col]) for r in rows) if cw_col in rows[0] else None,
            "ascent_passed_steps": asc_passed_w,
            "ascent_total_steps": len(ascent_steps),
            "descent_passed_steps": desc_passed_w,
            "descent_total_steps": len(descent_steps),
        }

    cred["penetration_by_wheel"] = pen_by_wheel
    cred["intrusion_by_wheel"] = intr_by_wheel
    cred["torque_by_wheel"] = torque_by_wheel

    # 4. 活动机构限位缓冲（<= 2.0 mm）与执行器出力限幅统计
    mech_cred_by_id: dict[str, Any] = {}
    mechanisms_by_id: dict[str, Any] = {}
    max_stop_pen_overall_m = 0.0

    for m in mechanisms:
        mid = m["id"]
        m_type = m["type"]
        is_prismatic = m_type == "直线伸缩"
        use_direct = bool(m.get("use_direct")) or m.get("control_mode") == "直驱"
        if is_prismatic:
            pos_col, vel_col, eff_col, stop_col = (
                f"{mid}_s", f"{mid}_v", f"{mid}_fDrive", f"{mid}_stopPenetration"
            )
            pos_min_lim = params.get(f"{mid}_sMin")
            pos_max_lim = params.get(f"{mid}_sMax")
            eff_param_name = f"{mid}_maxForce"
            eff_lim = params.get(eff_param_name)
            vel_lim = params.get(f"{mid}_maxSpeed")
            eff_unit = "N"
        else:
            pos_col, vel_col, eff_col, stop_col = (
                f"{mid}_phiDeg", f"{mid}_w", f"{mid}_tauDrive", f"{mid}_stopTipPenetration"
            )
            pos_min_lim = params.get(f"{mid}_phiMinDeg")
            pos_max_lim = params.get(f"{mid}_phiMaxDeg")
            eff_param_name = f"{mid}_maxTorque"
            eff_lim = params.get(eff_param_name)
            vel_lim = params.get(f"{mid}_maxOmega")
            eff_unit = "N·m"

        missing_mcols = [c for c in (pos_col, vel_col, eff_col, stop_col) if c not in rows[0]]
        if missing_mcols:
            problems.append(f"活动机构 {mid} 缺少观测列：" + "、".join(missing_mcols))

        pos_vals = [r[pos_col] for r in rows] if pos_col in rows[0] else []
        max_abs_vel = max((abs(r[vel_col]) for r in rows), default=None) if vel_col in rows[0] else None

        eff_limit_raw = float(eff_lim) if tools.finite(eff_lim) else None
        if eff_limit_raw is None or eff_limit_raw < 0.0:
            problems.append(
                f"活动机构 {mid} 缺少有效的非负出力上限参数 {eff_param_name}（收到 {eff_lim!r}）。"
            )
            eff_limit_val: float | None = None
        else:
            eff_limit_val = eff_limit_raw
        eff_peak = peak(rows, lambda r, c=eff_col: abs(r[c]), eff_col) if eff_col in rows[0] else None
        eff_util: float | None = None
        eff_sat_dur: float | None = None
        eff_sat_ratio: float | None = None
        if eff_peak is not None and eff_limit_val is not None:
            if eff_peak["value"] > eff_limit_val + ACTUATOR_EFFORT_TOL:
                problems.append(
                    f"活动机构 {mid} 执行器出力超限（峰值 {eff_peak['value']:.4g} {eff_unit} > 限值 {eff_limit_val:.4g} {eff_unit}）。"
                )
            if eff_limit_val > 0.0:
                eff_util = eff_peak["value"] / eff_limit_val
                _, sat_dur = _active_duration_and_count(
                    rows,
                    lambda r, c=eff_col, lim=eff_limit_val: abs(r[c]) >= SATURATION_RATIO_THRESHOLD * lim,
                )
                eff_sat_dur = sat_dur
                eff_sat_ratio = min(1.0, sat_dur / total_duration_s) if total_duration_s > 0.0 else 0.0

        stop_peak = peak(rows, lambda r, c=stop_col: r[c], stop_col) if stop_col in rows[0] else None
        stop_count = 0
        stop_dur = 0.0
        within_buffer = True
        max_stop_m = 0.0
        max_stop_mm: float | None = None
        if stop_peak is not None:
            max_stop_m = stop_peak["value"]
            max_stop_mm = _safe_scale(max_stop_m, 1000.0, f"{mid}.max_penetration_mm")
            if max_stop_m > max_stop_pen_overall_m:
                max_stop_pen_overall_m = max_stop_m
            min_stop_m = min(r[stop_col] for r in rows)
            if min_stop_m < -1e-9:
                within_buffer = False
                problems.append(f"活动机构 {mid} 限位压入量出现负值（{min_stop_m:.4g} m）。")
            if max_stop_m > STOP_PENETRATION_LIMIT_M:
                within_buffer = False
                problems.append(
                    f"活动机构 {mid} 机械限位穿透超出 2.0 mm 弹性缓冲上限（最大 {max_stop_mm:.3f} mm）。"
                )
            stop_count, stop_dur = _active_duration_and_count(
                rows,
                lambda r, c=stop_col: r[c] > STOP_CONTACT_EPS_M,
            )

        effort_summary = {
            "quantity": "fDrive" if is_prismatic else "tauDrive",
            "unit": eff_unit,
            "max_abs": None if eff_peak is None else eff_peak["value"],
            "peak_sample": eff_peak,
            "limit": eff_limit_val,
            "utilization_ratio": eff_util,
            "saturation_duration_s": eff_sat_dur,
            "saturation_ratio": eff_sat_ratio,
        }
        stop_summary = {
            "quantity": "stopPenetration" if is_prismatic else "stopTipPenetration",
            "contact_count": stop_count,
            "contact_duration_s": stop_dur,
            "max_penetration_m": max_stop_m if stop_peak is not None else None,
            "max_penetration_mm": max_stop_mm,
            "peak_sample": stop_peak,
            "buffer_limit_mm": STOP_PENETRATION_LIMIT_M * 1000.0,
            "within_buffer": within_buffer if stop_peak is not None else False,
        }
        mech_entry: dict[str, Any] = {
            "id": mid,
            "name": m["name"],
            "type": m_type,
            "mount": m["mount"],
            "control_mode": m["control_mode"],
            "use_direct": use_direct,
            "strategy": m["strategy"],
            "effort": effort_summary,
            "hard_stop": stop_summary,
        }
        vel_limit_val = None if use_direct else (float(vel_lim) if tools.finite(vel_lim) else None)
        if is_prismatic:
            mech_entry["travel_m"] = (
                {
                    "start": pos_vals[0],
                    "end": pos_vals[-1],
                    "min": min(pos_vals),
                    "max": max(pos_vals),
                    "span": max(pos_vals) - min(pos_vals),
                    "s_min_limit": float(pos_min_lim) if tools.finite(pos_min_lim) else None,
                    "s_max_limit": float(pos_max_lim) if tools.finite(pos_max_lim) else None,
                }
                if pos_vals
                else None
            )
            mech_entry["speed_m_s"] = {
                "max_abs": max_abs_vel,
                "limit": vel_limit_val,
                "limit_active": not use_direct,
            }
        else:
            mech_entry["angle_deg"] = (
                {
                    "start": pos_vals[0],
                    "end": pos_vals[-1],
                    "min": min(pos_vals),
                    "max": max(pos_vals),
                    "span": max(pos_vals) - min(pos_vals),
                    "phi_min_deg_limit": float(pos_min_lim) if tools.finite(pos_min_lim) else None,
                    "phi_max_deg_limit": float(pos_max_lim) if tools.finite(pos_max_lim) else None,
                }
                if pos_vals
                else None
            )
            mech_entry["angular_speed_rad_s"] = {
                "max_abs": max_abs_vel,
                "limit": vel_limit_val,
                "limit_active": not use_direct,
            }

        mechanisms_by_id[mid] = mech_entry
        mech_cred_by_id[mid] = {
            "type": m_type,
            "effort_max_abs": effort_summary["max_abs"],
            "effort_limit": effort_summary["limit"],
            "effort_unit": eff_unit,
            "effort_utilization_ratio": eff_util,
            "saturation_ratio": eff_sat_ratio,
            "max_stop_penetration_mm": stop_summary["max_penetration_mm"],
            "within_stop_buffer": stop_summary["within_buffer"],
        }

    if "maxStopPenetration" in rows[0]:
        top_stop_max = max(r["maxStopPenetration"] for r in rows)
        top_stop_min = min(r["maxStopPenetration"] for r in rows)
        top_stop_max_mm = _safe_scale(top_stop_max, 1000.0, "maxStopPenetration_mm")
        if top_stop_max > max_stop_pen_overall_m:
            max_stop_pen_overall_m = top_stop_max
        if top_stop_min < -1e-9:
            problems.append(
                f"模型自报顶层限位压入量 maxStopPenetration 出现负值（最小值 {top_stop_min:.4g} m）。"
            )
        if top_stop_max > STOP_PENETRATION_LIMIT_M:
            problems.append(
                f"模型自报顶层限位压入量 maxStopPenetration 超出 2.0 mm 弹性缓冲上限（最大 {top_stop_max_mm:.3f} mm）。"
            )

    cred["mechanisms_by_id"] = mech_cred_by_id
    cred["max_stop_penetration_m"] = max_stop_pen_overall_m
    cred["max_stop_penetration_mm"] = _safe_scale(
        max_stop_pen_overall_m, 1000.0, "credibility.max_stop_penetration_mm"
    )

    # 5. 物理边界防发散/极端下坠
    z_vals = [r["zBody"] for r in rows]
    z_min = min(z_vals)
    z_max = max(z_vals)
    max_abs_z = max(abs(z_min), abs(z_max))
    min_terrain_z = min(terrain["levels"])
    z_drop_limit = min_terrain_z - MIN_Z_BELOW_TERRAIN_LIMIT_M

    reported_speed_peak = 0.0
    if "vx" in rows[0] and "vz" in rows[0]:
        reported_speed_peak = max((math.hypot(r["vx"], r["vz"]) for r in rows), default=0.0)
    elif "vx" in rows[0]:
        reported_speed_peak = max((abs(r["vx"]) for r in rows), default=0.0)
    elif "vz" in rows[0]:
        reported_speed_peak = max((abs(r["vz"]) for r in rows), default=0.0)

    fd_speed_peak = 0.0
    for i in range(1, len(rows)):
        dt = rows[i]["time"] - rows[i - 1]["time"]
        if dt >= FD_MIN_DT_S:
            spd = math.hypot(
                (rows[i]["xBody"] - rows[i - 1]["xBody"]) / dt,
                (rows[i]["zBody"] - rows[i - 1]["zBody"]) / dt,
            )
            if spd > fd_speed_peak:
                fd_speed_peak = spd
    peak_speed = max(reported_speed_peak, fd_speed_peak)

    cred["physical_bounds"] = {
        "min_terrain_z_m": min_terrain_z,
        "z_drop_limit_m": z_drop_limit,
        "z_min_m": z_min,
        "z_max_m": z_max,
        "max_abs_z_m": max_abs_z,
        "max_planar_speed_m_s": peak_speed,
    }
    if z_min < z_drop_limit:
        problems.append(
            f"车体竖向坐标 zBody 出现极端下坠/穿地（最小值 {z_min:.3g} m < {z_drop_limit:.3g} m）。"
        )
    if max_abs_z > MAX_ABS_Z_LIMIT_M:
        problems.append(
            f"车体竖向坐标 zBody 出现极端发散（峰值 |z| = {max_abs_z:.3g} m > {MAX_ABS_Z_LIMIT_M:g} m）。"
        )
    if peak_speed > MAX_SPEED_LIMIT_M_S:
        problems.append(
            f"车体平面速度出现极端非物理发散（峰值速度 {peak_speed:.3g} m/s > {MAX_SPEED_LIMIT_M_S:g} m/s）。"
        )

    # 6. 轮组间高度差与模型自报诊断峰值
    cred["height_difference_m"] = _compute_height_difference(rows, ordered_wheels, main_wheels, aux_wheels)
    cred["reported_diagnostics"] = {
        name: peak(rows, lambda r, col=name: abs(r[col]), name)
        for name in ("maxCompressionRatio", "maxCenterIntrusion", "maxStopPenetration", "energyResidualRatio")
        if name in rows[0]
    }
    cred["status"] = "证据不足" if problems else "通过"
    cred["problems"] = problems

    wheels_report = {
        "count": len(ordered_wheels),
        "order_front_to_rear": [w["id"] for w in ordered_wheels],
        "main_wheel_ids": [w["id"] for w in main_wheels],
        "auxiliary_wheel_ids": [w["id"] for w in aux_wheels],
        "main_selection_rule": main_rule,
        "by_id": wheels_by_id,
    }
    mechanisms_report = {
        "status": "已汇总" if mechanisms else "无活动机构",
        "count": len(mechanisms),
        "ids": [m["id"] for m in mechanisms],
        "by_id": mechanisms_by_id,
    }
    return cred, wheels_report, mechanisms_report


def _build_observation(rows: list[dict[str, float]], manifest: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    start_s = rows[0]["time"]
    stop_s = rows[-1]["time"]
    configured_stop_s = manifest.get("stop_time_s")
    configured_interval_s = manifest.get("output_interval_s")
    configured_intervals = manifest.get("intervals")

    window_covered = (
        len(rows) >= 2
        and math.isclose(start_s, 0.0, abs_tol=1e-9)
        and (configured_stop_s is None or math.isclose(stop_s, configured_stop_s, abs_tol=1e-7, rel_tol=0.0))
    )

    same_time_rows = 0
    positive_dts: list[float] = []
    for i in range(1, len(rows)):
        dt = rows[i]["time"] - rows[i - 1]["time"]
        if dt == 0.0:
            same_time_rows += 1
        elif dt > 0.0:
            positive_dts.append(dt)
    dt_summary = {
        "min": min(positive_dts) if positive_dts else None,
        "max": max(positive_dts) if positive_dts else None,
        "mean": (sum(positive_dts) / len(positive_dts)) if positive_dts else None,
    }

    grid_summary = None
    if configured_interval_s and configured_intervals:
        grid_points: set[int] = set()
        for row in rows:
            ratio_t = row["time"] / configured_interval_s
            if not math.isfinite(ratio_t):
                raise ValueError("轨迹时间网格复算产生非有限数值。")
            grid_idx = round(ratio_t)
            if (
                0 <= grid_idx <= configured_intervals
                and abs(row["time"] - grid_idx * configured_interval_s) <= configured_interval_s * 1e-6
            ):
                grid_points.add(grid_idx)
        grid_summary = {
            "interval_s": configured_interval_s,
            "observed_points": len(grid_points),
            "expected_points": configured_intervals + 1,
            "complete": len(grid_points) == configured_intervals + 1,
        }

    return {
        "start_s": start_s,
        "stop_s": stop_s,
        "sample_count": len(rows),
        "same_time_rows": same_time_rows,
        "configured_stop_s": configured_stop_s,
        "configured_interval_s": configured_interval_s,
        "window_covered": window_covered,
        "dt_s": dt_summary,
        "grid": grid_summary,
    }, window_covered


def _build_task_summary(
    rows: list[dict[str, float]],
    terrain: dict[str, Any],
    ordered_wheels: list[dict[str, Any]],
    events: dict[str, Any],
    trusted: bool,
) -> dict[str, Any]:
    stop_s = rows[-1]["time"]
    n_up = len(terrain["ascent_defs"])
    n_down = len(terrain["descent_defs"])
    last_cols = (
        "xBody", "zBody", "pitch",
        *(f"{w['id']}_{sig}" for w in ordered_wheels for sig in ("x", "z")),
    )
    last = sample(rows, len(rows) - 1, *last_cols)

    x_start, x_end = rows[0]["xBody"], rows[-1]["xBody"]
    z_start, z_end = rows[0]["zBody"], rows[-1]["zBody"]
    z_vals = [r["zBody"] for r in rows]

    report: dict[str, Any] = {
        "terrain_type": terrain["terrain_type"],
        "last": last,
        "body_pose": {
            "x_start_m": x_start,
            "x_end_m": x_end,
            "net_x_m": x_end - x_start,
            "z_start_m": z_start,
            "z_end_m": z_end,
            "z_min_m": min(z_vals),
            "z_max_m": max(z_vals),
            "max_abs_pitch_deg": events["tip_over"]["max_abs_pitch_deg"],
        },
        "ascent_passed_steps": events["ascent"]["passed_count"],
        "ascent_total_steps": n_up,
        "last_confirmed_ascent_step": events["ascent"]["last_confirmed_step"],
        "descent_passed_steps": events["descent"]["passed_count"],
        "descent_total_steps": n_down,
        "last_confirmed_descent_step": events["descent"]["last_confirmed_step"],
        "tip_over_occurred": events["tip_over"]["occurred"],
    }

    times = [r["time"] for r in rows]
    index = bisect_right(times, stop_s - TERMINAL_STALL_WINDOW_S) - 1
    last_positions: list[float] = []
    if index >= 0:
        last_positions = [r["xBody"] for r in rows[index:]]
        report["terminal_window"] = {
            "start_s": rows[index]["time"],
            "end_s": stop_s,
            "x_range_m": max(last_positions) - min(last_positions),
            "net_x_m": last_positions[-1] - last_positions[0],
        }

    # 结论优先级：① 不可信 -> ② 翻车 -> ③ 平地 -> ④ task_events_met -> ⑤ 仍在推进 -> ⑥ 观察期内未完成
    not_exited = (
        (n_up > 0 and events["ascent"]["exit_geometry"] is None)
        or (n_down > 0 and events["descent"]["whole_vehicle_exit"] is None)
    )
    if not trusted:
        report["conclusion"] = "证据不足"
    elif events["tip_over"]["occurred"]:
        report["conclusion"] = "未完成（发生翻车）"
    elif n_up == 0 and n_down == 0:
        report["conclusion"] = "平地运行完成"
    elif events["task_events_met"]:
        report["conclusion"] = "完成"
    elif not_exited and report.get("terminal_window", {}).get("net_x_m", 0.0) > TERMINAL_STALL_RANGE_M:
        report["conclusion"] = "仍在推进"
    else:
        report["conclusion"] = "观察期内未完成"

    if index >= 0 and report["terminal_window"]["x_range_m"] <= TERMINAL_STALL_RANGE_M:
        minimum, maximum = min(last_positions), max(last_positions)
        stall_start = index
        for position in range(index - 1, -1, -1):
            x_val = rows[position]["xBody"]
            minimum, maximum = min(minimum, x_val), max(maximum, x_val)
            if maximum - minimum > TERMINAL_STALL_RANGE_M:
                break
            stall_start = position
        report["observed_terminal_stall_s"] = stop_s - rows[stall_start]["time"]

    if n_up > 0:
        up_faces = [d["face_x_m"] for d in terrain["ascent_defs"]]
        report["last_ascent_faces_with_rear_edge_past"] = {
            w["id"]: bisect_left(up_faces, rows[-1][f"{w['id']}_x"] - w["radius"])
            for w in ordered_wheels
        }
    if n_down > 0:
        down_faces = [d["face_x_m"] for d in terrain["descent_defs"]]
        report["last_descent_faces_with_rear_edge_past"] = {
            w["id"]: bisect_left(down_faces, rows[-1][f"{w['id']}_x"] - w["radius"])
            for w in ordered_wheels
        }
    return report


def interpret_multibody(
    rows: list[dict[str, float]],
    manifest: dict[str, Any],
    tool_problems: tuple[str, ...] | list[str] = (),
) -> dict[str, Any]:
    """V13MultiBody（confirmed_multibody_v1）通用爬楼/下楼/双向/变阶/平地确定性物理轨迹判读。"""
    if not rows:
        raise ValueError("轨迹没有有效数据行。")

    terrain = _extract_terrain(manifest)
    ordered_wheels, main_wheels, aux_wheels, main_rule, mechanisms = _extract_wheels_and_mechanisms(manifest, rows)
    params = manifest.get("parameters") or {}
    if not isinstance(params, dict):
        params = {}

    readback_problems = list(tool_problems)
    observation, window_covered = _build_observation(rows, manifest)
    if not window_covered:
        readback_problems.append("轨迹未覆盖完整数值观察窗。")

    n_up = len(terrain["ascent_defs"])
    n_down = len(terrain["descent_defs"])
    if n_up > 0 or n_down > 0:
        missing_contact = sorted(
            {
                f"{w['id']}_{sig}"
                for w in main_wheels
                for sig in ("contactX", "contactZ", "contactUp", "contactNormal")
                if f"{w['id']}_{sig}" not in rows[0]
            }
        )
        if missing_contact:
            readback_problems.append("逐级支撑缺少独立复算列 " + "、".join(missing_contact))

    events = _evaluate_events(rows, terrain, ordered_wheels, main_wheels, params)
    credibility_report, wheels_report, mechanisms_report = _evaluate_credibility_and_components(
        rows, terrain, ordered_wheels, main_wheels, aux_wheels, main_rule, mechanisms, params, events
    )
    trusted = not readback_problems and credibility_report["status"] == "通过"
    task = _build_task_summary(rows, terrain, ordered_wheels, events, trusted)

    report = {
        "analysis_status": "PASS" if trusted else "EVIDENCE_INSUFFICIENT",
        "analysis_mode": "multibody",
        "mapping_schema": manifest.get("mapping_schema", "confirmed_multibody_v1"),
        "scope": MULTIBODY_SCOPE,
        "observation": observation,
        "readback_problems": readback_problems,
        "criteria": {
            "terrain_type": terrain["terrain_type"],
            "n_faces": len(terrain["faces"]),
            "n_ascent_steps": n_up,
            "n_descent_steps": n_down,
            "main_wheel_ids": [w["id"] for w in main_wheels],
            "auxiliary_wheel_ids": [w["id"] for w in aux_wheels],
            "main_selection_rule": main_rule,
            "radii_m": {w["id"]: w["radius"] for w in ordered_wheels},
            "step_floor_tolerance_radius_fraction": PENETRATION_RATIO_LIMIT,
            "support_geometry_tolerance_m": SUPPORT_GEOMETRY_TOL_M,
            "center_intrusion_limit_m": CENTER_INTRUSION_LIMIT_M,
            "penetration_ratio_limit": PENETRATION_RATIO_LIMIT,
            "energy_ratio_limit": ENERGY_RATIO_LIMIT,
            "dissipation_negative_tolerance_J": DISSIPATION_NEG_TOL_J,
            "dissipation_step_decrease_tolerance_J": DISSIPATION_STEP_TOL_J,
            "dissipation_drop_relative_tolerance": DISSIPATION_DROP_REL_TOL,
            "torque_tolerance_Nm": TORQUE_TOLERANCE_NM,
            "passive_torque_limit_Nm": PASSIVE_TORQUE_LIMIT_NM,
            "actuator_effort_tolerance": ACTUATOR_EFFORT_TOL,
            "stop_penetration_limit_m": STOP_PENETRATION_LIMIT_M,
            "stop_penetration_limit_mm": STOP_PENETRATION_LIMIT_M * 1000.0,
            "saturation_ratio_threshold": SATURATION_RATIO_THRESHOLD,
            "tip_over_deg": 90.0,
            "terminal_stall_window_s": TERMINAL_STALL_WINDOW_S,
            "terminal_stall_position_range_m": TERMINAL_STALL_RANGE_M,
            "min_z_below_terrain_limit_m": MIN_Z_BELOW_TERRAIN_LIMIT_M,
            "max_abs_z_limit_m": MAX_ABS_Z_LIMIT_M,
            "max_speed_limit_m_s": MAX_SPEED_LIMIT_M_S,
        },
        "credibility": credibility_report,
        "events": events,
        "wheels": wheels_report,
        "mechanisms": mechanisms_report,
        "task": task,
    }
    _assert_all_finite(report)
    return report


def follow_up_multibody(
    report: dict[str, Any],
    topic: str,
    step: int | None,
) -> dict[str, Any]:
    """V13MultiBody 7 主题只读追问（支持 --topic 下楼 --step N 与纯下楼自动定位）。"""
    answer: dict[str, Any] = {}
    for key in (
        "binding", "analysis_status", "analysis_mode", "mapping_schema",
        "scope", "readback_problems", "task",
    ):
        if key in report:
            answer[key] = report[key]

    if step is not None:
        ascent_steps = report.get("events", {}).get("ascent", {}).get("steps", [])
        descent_steps = report.get("events", {}).get("descent", {}).get("steps", [])
        if topic == "下楼":
            if not 1 <= step <= len(descent_steps):
                raise ValueError(f"该运行缺少所选下楼级号（第 {step} 级）的有效观测。")
            answer["descent_step"] = descent_steps[step - 1]
            return answer
        if topic == "上楼":
            if not 1 <= step <= len(ascent_steps):
                raise ValueError(f"该运行缺少所选上楼级号（第 {step} 级）的有效观测。")
            answer["ascent_step"] = ascent_steps[step - 1]
            return answer
        # 未指明上/下楼时：有上楼查上楼；纯下楼自动定位下行第 N 级
        if ascent_steps:
            if not 1 <= step <= len(ascent_steps):
                raise ValueError(f"该运行缺少所选上楼级号（第 {step} 级）的有效观测。")
            answer["ascent_step"] = ascent_steps[step - 1]
            return answer
        if descent_steps:
            if not 1 <= step <= len(descent_steps):
                raise ValueError(f"该运行缺少所选下楼级号（第 {step} 级）的有效观测。")
            answer["descent_step"] = descent_steps[step - 1]
            return answer
        raise ValueError(f"该运行不含台阶观测，缺少第 {step} 级的有效观测。")

    if topic == "上楼":
        if "events" in report:
            answer["ascent"] = report["events"]["ascent"]
            answer["tip_over"] = report["events"]["tip_over"]
        else:
            answer["ascent"] = {"status": "未提供", "reason": "本次运行未能完成轨迹判读。"}
        return answer

    if topic == "下楼":
        if "events" in report:
            answer["descent"] = report["events"]["descent"]
            answer["tip_over"] = report["events"]["tip_over"]
        else:
            answer["descent"] = {"status": "未提供", "reason": "本次运行未能完成轨迹判读。"}
        return answer

    if topic == "可信度":
        if "observation" in report:
            answer["observation"] = report["observation"]
        if "credibility" in report:
            answer["credibility"] = report["credibility"]
        else:
            answer["credibility"] = {
                "status": "证据不足",
                "problems": list(report.get("readback_problems", ())),
            }
        if "events" in report:
            answer["tip_over"] = report["events"]["tip_over"]
        return answer

    if topic == "高度差":
        hd = report.get("credibility", {}).get("height_difference_m")
        if isinstance(hd, dict):
            answer["height_difference"] = hd
        else:
            answer["height_difference"] = {"status": "未提供", "reason": "本次运行缺少轮组高度差观测。"}
        return answer

    if topic == "活动机构":
        if "mechanisms" in report:
            answer["mechanisms"] = report["mechanisms"]
        else:
            answer["mechanisms"] = {"status": "未提供", "count": 0, "ids": [], "by_id": {}}
        return answer

    if topic == "轮组":
        if "wheels" in report:
            answer["wheels"] = report["wheels"]
        else:
            answer["wheels"] = {
                "status": "未提供",
                "count": 0,
                "order_front_to_rear": [],
                "main_wheel_ids": [],
                "auxiliary_wheel_ids": [],
                "by_id": {},
            }
        return answer

    # 默认："全程"
    if "observation" in report:
        answer["observation"] = report["observation"]
    if "events" in report:
        asc = report["events"]["ascent"]
        des = report["events"]["descent"]
        answer["ascent"] = {
            key: asc[key]
            for key in (
                "applicable", "count", "passed_count", "last_confirmed_step",
                "exit_line_m", "exit_mode", "exit_geometry", "born_past_first_riser", "completed",
            )
            if key in asc
        }
        answer["descent"] = {
            key: des[key]
            for key in (
                "applicable", "count", "passed_count", "last_confirmed_step",
                "entry_line_m", "wheel_entries", "facing_and_in_order", "entered_after_up_exit",
                "exit_line_m", "whole_vehicle_exit", "departed_after_entry", "completed",
            )
            if key in des
        }
        answer["tip_over"] = report["events"]["tip_over"]
        answer["task_events_met"] = report["events"]["task_events_met"]
    if "credibility" in report:
        answer["credibility"] = report["credibility"]
    if "wheels" in report:
        answer["wheels"] = report["wheels"]
    if "mechanisms" in report:
        answer["mechanisms"] = report["mechanisms"]
    return answer


def _fmt_num(value: float | int | None, digits: int = 3, suffix: str = "") -> str:
    if value is None:
        return "—"
    return f"{float(value):.{digits}f}{suffix}"


def _fmt_pct(ratio: float | None) -> str:
    if ratio is None:
        return "—"
    return f"{ratio * 100.0:.1f}%"


def _fmt_time(sample_obj: dict[str, Any] | None) -> str:
    if not isinstance(sample_obj, dict) or sample_obj.get("time_s") is None:
        return "未到达"
    return f"t={float(sample_obj['time_s']):.2f}s"


def _format_step_detail(step_obj: dict[str, Any], direction_label: str) -> list[str]:
    lines: list[str] = []
    step_no = step_obj.get("step")
    face_x = step_obj.get("face_x_m")
    passed = step_obj.get("passed")
    status_txt = "通过" if passed else "未通过"
    if direction_label == "上楼":
        z_a = step_obj.get("z_low_m")
        z_b = step_obj.get("z_high_m", step_obj.get("top_z_m"))
        z_txt = f"{_fmt_num(z_a, 3)} -> {_fmt_num(z_b, 3)} m" if z_a is not None else f"顶面 {_fmt_num(z_b, 3)} m"
    else:
        z_a = step_obj.get("z_high_m")
        z_b = step_obj.get("z_low_m")
        z_txt = f"{_fmt_num(z_a, 3)} -> {_fmt_num(z_b, 3)} m"
    lines.append(f"【{direction_label}第 {step_no} 级】结果：{status_txt} | 立面 x={_fmt_num(face_x, 3, ' m')} | 高程 {z_txt}")
    if "main_order_ok" in step_obj:
        ord_val = step_obj["main_order_ok"]
        ord_txt = "通过（前先于后）" if ord_val is True else ("失败" if ord_val is False else "未完整通过")
        lines.append(f"  主轮通过顺序：{ord_txt}")
    elif "front_first" in step_obj:
        ff = step_obj["front_first"]
        lines.append(f"  主轮前先于后：{'通过' if ff is True else ('失败' if ff is False else '未完整通过')}")

    wheels_map = step_obj.get("wheels")
    if isinstance(wheels_map, dict):
        for wid, w in wheels_map.items():
            role_txt = "主轮" if w.get("role") == "main" else "辅助轮"
            lines.append(
                f"  - {wid} ({role_txt}): {w.get('status')} | 接近 {_fmt_time(w.get('approach'))} "
                f"| 支撑 {_fmt_time(w.get('support'))} | 过阶 {_fmt_time(w.get('clearance'))}"
            )
    else:
        for wid in ("Front", "Rear"):
            if wid in step_obj and isinstance(step_obj[wid], dict):
                w = step_obj[wid]
                lines.append(
                    f"  - {wid}: {w.get('status')} | 接近 {_fmt_time(w.get('approach'))} "
                    f"| 支撑 {_fmt_time(w.get('support'))} | 过阶 {_fmt_time(w.get('clearance'))}"
                )
    return lines


def _format_wheels_section(
    wheels_obj: dict[str, Any],
    task: dict[str, Any] | None = None,
) -> list[str]:
    lines = ["【轮组力学与通过统计】"]
    if wheels_obj.get("status") == "未提供":
        lines.append(f"  未提供：{wheels_obj.get('reason', '无逐轮汇总数据。')}")
        return lines
    by_id = wheels_obj.get("by_id") or {}
    if not by_id:
        lines.append("  无轮组数据。")
        return lines
    task_obj = task if isinstance(task, dict) else {}
    up_past_map = task_obj.get("last_ascent_faces_with_rear_edge_past")
    down_past_map = task_obj.get("last_descent_faces_with_rear_edge_past")
    if not isinstance(up_past_map, dict):
        up_past_map = {}
    if not isinstance(down_past_map, dict):
        down_past_map = {}
    order = wheels_obj.get("order_front_to_rear") or list(by_id.keys())
    for wid in order:
        w = by_id.get(wid)
        if not isinstance(w, dict):
            continue
        role_txt = "主轮" if w.get("role") == "main" else "辅助轮"
        drv_txt = "主动" if w.get("driven") else "从动"
        t_peak = w.get("max_abs_torque_Nm")
        t_lim = w.get("torque_limit_Nm")
        if w.get("driven") and t_lim is not None:
            torque_txt = (
                f"峰值扭矩 {_fmt_num(t_peak, 2)}/{_fmt_num(t_lim, 2)} N·m "
                f"(占比 {_fmt_pct(w.get('torque_utilization_ratio'))}, "
                f"饱和 {_fmt_num(w.get('torque_saturation_duration_s'), 2, 's')}/{_fmt_pct(w.get('torque_saturation_ratio'))})"
            )
        elif not w.get("driven"):
            torque_txt = f"从动零矩核验 {_fmt_num(t_peak, 4, ' N·m')}"
        else:
            torque_txt = f"峰值扭矩 {_fmt_num(t_peak, 2, ' N·m')}（未设参数限值）"

        step_parts = []
        if w.get("ascent_total_steps", 0) > 0:
            asc_passed = int(w.get("ascent_passed_steps", 0) or 0)
            asc_txt = f"上 {asc_passed}/{w.get('ascent_total_steps')}"
            raw_up_past = up_past_map.get(wid)
            if isinstance(raw_up_past, (int, float)) and not isinstance(raw_up_past, bool) and int(raw_up_past) > asc_passed:
                asc_txt += f"（末态后缘越立面 {int(raw_up_past)} 级，含悬空跨越）"
            step_parts.append(asc_txt)
        if w.get("descent_total_steps", 0) > 0:
            des_passed = int(w.get("descent_passed_steps", 0) or 0)
            des_txt = f"下 {des_passed}/{w.get('descent_total_steps')}"
            raw_down_past = down_past_map.get(wid)
            if isinstance(raw_down_past, (int, float)) and not isinstance(raw_down_past, bool) and int(raw_down_past) > des_passed:
                des_txt += f"（末态后缘越立面 {int(raw_down_past)} 级，含悬空跨越）"
            step_parts.append(des_txt)
        step_txt = (" | 实支撑过阶：" + " ".join(step_parts)) if step_parts else ""
        lines.append(
            f"  - {wid}「{w.get('name', wid)}」({role_txt}/{drv_txt}, 挂接 {w.get('mount')}, R={_fmt_num(w.get('radius_m'), 3, 'm')}): "
            f"{torque_txt} | 最大压入比 {_fmt_num(w.get('max_compression_ratio'), 4)} "
            f"| 峰值法向力 {_fmt_num(w.get('max_contact_normal_N'), 1, ' N')}{step_txt}"
        )
    return lines


def _format_mechanisms_section(mechs_obj: dict[str, Any]) -> list[str]:
    lines = ["【活动机构统计】"]
    status = mechs_obj.get("status")
    if status == "未提供":
        lines.append(f"  未提供：{mechs_obj.get('reason', '无活动机构数据。')}")
        return lines
    by_id = mechs_obj.get("by_id") or {}
    if not by_id or mechs_obj.get("count", 0) == 0:
        lines.append("  无活动机构（纯固定轴构型）。")
        return lines
    for mid in mechs_obj.get("ids") or list(by_id.keys()):
        m = by_id.get(mid)
        if not isinstance(m, dict):
            continue
        m_type = m.get("type", "")
        if m_type == "直线伸缩":
            tr = m.get("travel_m") or {}
            motion_txt = (
                f"行程 {_fmt_num(tr.get('min'), 4)}~{_fmt_num(tr.get('max'), 4)} m "
                f"(起止 {_fmt_num(tr.get('start'), 4)}->{_fmt_num(tr.get('end'), 4)}, "
                f"限位 [{_fmt_num(tr.get('s_min_limit'), 3)}, {_fmt_num(tr.get('s_max_limit'), 3)}])"
            )
            sp = m.get("speed_m_s") or {}
            is_direct = bool(m.get("use_direct")) or m.get("control_mode") == "直驱" or sp.get("limit_active") is False
            if is_direct:
                speed_txt = f"峰值速度 {_fmt_num(sp.get('max_abs'), 3)} m/s（直驱无限速）"
            else:
                speed_txt = f"峰值速度 {_fmt_num(sp.get('max_abs'), 3)}/{_fmt_num(sp.get('limit'), 3)} m/s"
        else:
            ang = m.get("angle_deg") or {}
            motion_txt = (
                f"摆角 {_fmt_num(ang.get('min'), 2)}~{_fmt_num(ang.get('max'), 2)}° "
                f"(起止 {_fmt_num(ang.get('start'), 2)}->{_fmt_num(ang.get('end'), 2)}°, "
                f"限位 [{_fmt_num(ang.get('phi_min_deg_limit'), 1)}°, {_fmt_num(ang.get('phi_max_deg_limit'), 1)}°])"
            )
            sp = m.get("angular_speed_rad_s") or {}
            is_direct = bool(m.get("use_direct")) or m.get("control_mode") == "直驱" or sp.get("limit_active") is False
            if is_direct:
                speed_txt = f"峰值角速 {_fmt_num(sp.get('max_abs'), 3)} rad/s（直驱无限速）"
            else:
                speed_txt = f"峰值角速 {_fmt_num(sp.get('max_abs'), 3)}/{_fmt_num(sp.get('limit'), 3)} rad/s"

        eff = m.get("effort") or {}
        unit = eff.get("unit", "")
        eff_txt = (
            f"峰值出力 {_fmt_num(eff.get('max_abs'), 2)}/{_fmt_num(eff.get('limit'), 2)} {unit} "
            f"(占比 {_fmt_pct(eff.get('utilization_ratio'))}, "
            f"饱和 {_fmt_num(eff.get('saturation_duration_s'), 2, 's')}/{_fmt_pct(eff.get('saturation_ratio'))})"
        )
        st = m.get("hard_stop") or {}
        buf_txt = "缓冲内" if st.get("within_buffer") else "超限"
        stop_txt = (
            f"限位触碰 {st.get('contact_count', 0)} 次 / {_fmt_num(st.get('contact_duration_s'), 2, 's')}, "
            f"最大压入 {_fmt_num(st.get('max_penetration_mm'), 3, ' mm')} ({buf_txt}, 上限 {_fmt_num(st.get('buffer_limit_mm'), 1, ' mm')})"
        )
        lines.append(
            f"  - {mid}「{m.get('name', mid)}」({m_type}/{m.get('control_mode')}, 挂接 {m.get('mount')}):"
        )
        lines.append(f"    {motion_txt} | {speed_txt}")
        lines.append(f"    {eff_txt}")
        lines.append(f"    {stop_txt}")
    return lines


def _format_descent_facing_text(des: dict[str, Any], payload: dict[str, Any]) -> str:
    """区分下楼入口正向通过、未到达下楼入口与实际进入后的姿态/顺序异常。"""
    if des.get("facing_and_in_order"):
        return "正向通过"
    wheel_entries = des.get("wheel_entries")
    if not isinstance(wheel_entries, dict) or not wheel_entries:
        if des.get("whole_vehicle_exit") is None and not des.get("passed_count"):
            return "未到达下楼入口"
        return "姿态/顺序异常"

    main_ids: list[str] = []
    wheels_obj = payload.get("wheels")
    if isinstance(wheels_obj, dict) and isinstance(wheels_obj.get("main_wheel_ids"), list):
        main_ids = [wid for wid in wheels_obj["main_wheel_ids"] if wid in wheel_entries]
    if not main_ids:
        steps = des.get("steps")
        if isinstance(steps, list) and steps and isinstance(steps[0], dict):
            step_wheels = steps[0].get("wheels")
            if isinstance(step_wheels, dict):
                main_ids = [
                    wid for wid, winfo in step_wheels.items()
                    if isinstance(winfo, dict) and winfo.get("role") == "main" and wid in wheel_entries
                ]
    if not main_ids and {"Front", "Rear"} <= set(wheel_entries):
        main_ids = ["Front", "Rear"]
    if not main_ids:
        main_ids = list(wheel_entries.keys())

    entered_main = [wid for wid in main_ids if wheel_entries.get(wid) is not None]
    if not entered_main:
        return "未到达下楼入口"
    if len(entered_main) < len(main_ids):
        for wid in entered_main:
            entry = wheel_entries.get(wid)
            pitch_val = entry.get("pitch") if isinstance(entry, dict) else None
            if isinstance(pitch_val, (int, float)) and math.cos(float(pitch_val)) <= 0.0:
                return "姿态/顺序异常"
        if main_ids[0] not in entered_main and main_ids[-1] in entered_main:
            return "姿态/顺序异常"
        return "部分主轮进入（尚未全部进入下楼入口）"
    return "姿态/顺序异常"


def _detect_analysis_mode(payload: dict[str, Any]) -> str:
    explicit = payload.get("analysis_mode")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    scope = str(payload.get("scope") or "")
    if "V13MultiBody" in scope:
        return "multibody"
    if "通用独立" in scope or "generic_summary" in payload:
        return "generic"
    if (
        "二维刚性车架" in scope
        or "V13Planar" in scope
        or any(k in payload for k in ("ascent", "descent", "ascent_step", "descent_step"))
    ):
        return "planar"
    for key in ("mechanisms", "wheels"):
        sub = payload.get(key)
        if isinstance(sub, dict) and "V13Planar" in str(sub.get("reason") or ""):
            return "planar"
    return "unknown"


def format_trajectory_brief(
    payload: dict[str, Any],
    topic: str | None = None,
    step: int | None = None,
) -> str:
    """将 judge / follow-up 的结构化判读载荷格式化为分块清晰的中文终端摘要（兼容 multibody / planar / generic）。"""
    mode = _detect_analysis_mode(payload)
    binding = payload.get("binding") or {}
    task = payload.get("task") or {}
    obs = payload.get("observation") or {}

    title_tag = topic or "全程"
    if step is not None:
        title_tag = f"{title_tag} · 第 {step} 级"
    lines: list[str] = [f"=== V13 轨迹判读摘要（{title_tag}） ==="]

    meta_parts = []
    if binding.get("project"):
        meta_parts.append(f"项目：{binding['project']}")
    if binding.get("simulation_attempt") is not None:
        meta_parts.append(f"仿真 #{binding['simulation_attempt']}")
    meta_parts.append(f"模式：{mode}")
    if task.get("terrain_type"):
        meta_parts.append(f"地形：{task['terrain_type']}")
    lines.append(" | ".join(meta_parts))
    lines.append(
        f"判读状态：{payload.get('analysis_status', 'UNKNOWN')} | 任务结论：{task.get('conclusion', '未知')}"
    )

    rb_probs = payload.get("readback_problems") or []
    if rb_probs:
        lines.append("【读回与前置检查问题】")
        for item in rb_probs:
            lines.append(f"  ! {item}")

    if obs:
        cov = "完整" if obs.get("window_covered", True) else "未完整覆盖"
        lines.append(
            f"观察窗：{_fmt_num(obs.get('start_s'), 2)} -> {_fmt_num(obs.get('stop_s'), 2)} s"
            f"（{obs.get('sample_count', 0)} 行，{cov}）"
        )
    pose = task.get("body_pose")
    if isinstance(pose, dict):
        lines.append(
            f"车体位姿：x {_fmt_num(pose.get('x_start_m'), 3)} -> {_fmt_num(pose.get('x_end_m'), 3)} m"
            f" (净位移 {_fmt_num(pose.get('net_x_m'), 3, ' m')}) | "
            f"z {_fmt_num(pose.get('z_start_m'), 3)} -> {_fmt_num(pose.get('z_end_m'), 3)} m | "
            f"最大俯仰角 {_fmt_num(pose.get('max_abs_pitch_deg'), 2, '°')}"
        )
    if task.get("observed_terminal_stall_s") is not None:
        lines.append(f"末端停滞时长：{_fmt_num(task['observed_terminal_stall_s'], 2, ' s')}")

    # 单级追问优先输出
    if "ascent_step" in payload and isinstance(payload["ascent_step"], dict):
        lines.extend(_format_step_detail(payload["ascent_step"], "上楼"))
    elif "descent_step" in payload and isinstance(payload["descent_step"], dict):
        lines.extend(_format_step_detail(payload["descent_step"], "下楼"))
    else:
        # 翻车姿态
        tip = payload.get("tip_over")
        if isinstance(tip, dict):
            if tip.get("occurred"):
                fe = tip.get("first_event") or {}
                lines.append(
                    f"【翻车判定】已发生翻车！首次 {_fmt_time(fe)} "
                    f"(pitch={_fmt_num(fe.get('pitch_deg'), 1, '°')})，峰值 |pitch|={_fmt_num(tip.get('max_abs_pitch_deg'), 1, '°')}"
                )
            else:
                lines.append(
                    f"【姿态稳定】未翻车（峰值 |pitch|={_fmt_num(tip.get('max_abs_pitch_deg'), 2, '°')} < 90°）"
                )

        # 可信度
        cred = payload.get("credibility")
        if isinstance(cred, dict):
            lines.append(f"【数值可信度】状态：{cred.get('status', '未知')}")
            res_obj = cred.get("integrated_energy_residual_ratio")
            metrics = []
            if isinstance(res_obj, dict) and res_obj.get("value") is not None:
                metrics.append(f"能量残差比={res_obj['value']:.4g}")
            pen_vals: list[float] = []
            pen_map = cred.get("penetration_by_wheel")
            if isinstance(pen_map, dict):
                for v in pen_map.values():
                    if isinstance(v, dict) and v.get("value") is not None:
                        pen_vals.append(float(v["value"]))
            geom_map = cred.get("terrain_geometry_by_wheel")
            if isinstance(geom_map, dict):
                for g in geom_map.values():
                    if isinstance(g, dict):
                        pr = g.get("penetration_ratio")
                        if isinstance(pr, dict) and pr.get("value") is not None:
                            pen_vals.append(float(pr["value"]))
            if pen_vals:
                metrics.append(f"最大轮压入比={max(pen_vals):.4f}")
            intr_vals: list[float] = []
            intr_map = cred.get("intrusion_by_wheel")
            if isinstance(intr_map, dict):
                for v in intr_map.values():
                    if isinstance(v, dict) and v.get("value") is not None:
                        intr_vals.append(float(v["value"]))
            if isinstance(geom_map, dict):
                for g in geom_map.values():
                    if isinstance(g, dict):
                        ci = g.get("center_intrusion_m")
                        if isinstance(ci, dict) and ci.get("value") is not None:
                            intr_vals.append(float(ci["value"]))
            if intr_vals:
                metrics.append(f"最大轮心穿入={max(intr_vals):.3g}m")
            if cred.get("max_stop_penetration_mm") is not None:
                metrics.append(f"最大限位压入={cred['max_stop_penetration_mm']:.3f}mm/2.0mm")
            if metrics:
                lines.append("  核心指标：" + " | ".join(metrics))
            for prob in cred.get("problems") or []:
                lines.append(f"  ! {prob}")

        # 上楼段
        asc = payload.get("ascent")
        if isinstance(asc, dict):
            if asc.get("status") == "未提供":
                lines.append(f"【上楼段】未提供：{asc.get('reason', '')}")
            elif asc.get("applicable") is False:
                lines.append("【上楼段】无（本工况不含上行台阶）")
            else:
                cnt = asc.get("count")
                passed_cnt = asc.get("passed_count")
                last_c = asc.get("last_confirmed_step")
                comp_txt = "已完成" if asc.get("completed") else "未完成"
                cnt_txt = f"通过 {passed_cnt}/{cnt} 级，连续确认至第 {last_c} 级" if cnt is not None else f"连续确认至第 {last_c} 级"
                mode_suffix = "（窄平台逐轮过顶）" if asc.get("exit_mode") == "narrow_landing_per_wheel" else ""
                lines.append(
                    f"【上楼段】{comp_txt} | {cnt_txt} | 登顶出口 {_fmt_time(asc.get('exit_geometry'))}{mode_suffix}"
                )
                for st in asc.get("steps") or []:
                    lines.append(
                        f"  - 上第 {st.get('step')} 级 (x={_fmt_num(st.get('face_x_m'), 3)}m, "
                        f"z->{_fmt_num(st.get('z_high_m', st.get('top_z_m')), 3)}m): "
                        f"{'通过' if st.get('passed') else '未通过'}"
                    )

        # 下楼段
        des = payload.get("descent")
        if isinstance(des, dict):
            if des.get("status") == "未提供":
                lines.append(f"【下楼段】未提供：{des.get('reason', '')}")
            elif des.get("applicable") is False:
                lines.append("【下楼段】无（本工况不含下行台阶）")
            else:
                cnt = des.get("count")
                passed_cnt = des.get("passed_count")
                last_c = des.get("last_confirmed_step")
                comp_val = des.get("completed")
                if comp_val is None:
                    comp_val = bool(des.get("entered_after_up_exit") and des.get("departed_after_entry"))
                comp_txt = "已完成" if comp_val else "未完成"
                facing_txt = _format_descent_facing_text(des, payload)
                cnt_txt = f"通过 {passed_cnt}/{cnt} 级（连续 {last_c}） | " if cnt is not None else ""
                lines.append(
                    f"【下楼段】{comp_txt} | {cnt_txt}入口姿态：{facing_txt} | 整车驶离 {_fmt_time(des.get('whole_vehicle_exit'))}"
                )
                for st in des.get("steps") or []:
                    lines.append(
                        f"  - 下第 {st.get('step')} 级 (x={_fmt_num(st.get('face_x_m'), 3)}m, "
                        f"z->{_fmt_num(st.get('z_low_m'), 3)}m): "
                        f"{'通过' if st.get('passed') else '未通过'}"
                    )

        # 高度差
        hd = payload.get("height_difference")
        if isinstance(hd, dict):
            if hd.get("status") == "未提供":
                lines.append(f"【高度差】未提供：{hd.get('reason', '')}")
            else:
                label = hd.get("label", "鼻轮相对前主轮")
                mn = hd.get("minimum") or {}
                mx = hd.get("maximum") or {}
                mn_v = mn.get("value", (mn.get("values") or {}).get("noseFrontHeight"))
                mx_v = mx.get("value", (mx.get("values") or {}).get("noseFrontHeight"))
                lines.append(
                    f"【高度差】{label}：最小 {_fmt_num(mn_v, 4, ' m')} ({_fmt_time(mn)})"
                    f" ~ 最大 {_fmt_num(mx_v, 4, ' m')} ({_fmt_time(mx)})"
                )

        # 轮组与活动机构
        if "wheels" in payload and isinstance(payload["wheels"], dict):
            lines.extend(_format_wheels_section(payload["wheels"], task=task))
        if "mechanisms" in payload and isinstance(payload["mechanisms"], dict):
            lines.extend(_format_mechanisms_section(payload["mechanisms"]))

        # generic 模式补充摘要
        gs = payload.get("generic_summary")
        if isinstance(gs, dict):
            bp = gs.get("body_pose") or {}
            lines.append("【通用轨迹摘要】")
            if bp.get("status") == "已汇总":
                xm = bp.get("x_m") or {}
                zm = bp.get("z_m") or {}
                lines.append(
                    f"  位移：x 净位移 {_fmt_num(xm.get('net_displacement'), 3, ' m')} | "
                    f"z 最大抬升 {_fmt_num(zm.get('max_gain'), 3, ' m')}"
                )
            else:
                lines.append(f"  车体位姿：{bp.get('status', '未提供')}")
            if payload.get("note"):
                lines.append(f"  说明：{payload['note']}")

    if payload.get("evidence_path"):
        lines.append(f"判读证据：{payload['evidence_path']}")
    elif payload.get("trajectory_report"):
        lines.append(f"已绑定判读：{payload['trajectory_report']}")
    if payload.get("tool_ledger_unchanged"):
        lines.append("只读确认：工具账本未变动。")
    return "\n".join(lines)


def _short_sha(value: Any) -> str:
    if isinstance(value, str) and value.strip():
        s = value.strip()
        return f"{s[:16]}..." if len(s) > 16 else s
    return "—"


def format_reopen_brief(payload: dict[str, Any], *, cmd: str | None = None) -> str:
    """将 reopen 只读复开载荷格式化为分块清晰的中文精简摘要（替代裸刷上千行 JSON）。"""
    mode = _detect_analysis_mode(payload)
    binding = payload.get("binding") or {}
    task = payload.get("task") or {}
    obs = payload.get("observation") or {}
    project = str(binding.get("project") or "未命名项目")
    cli_prefix = cmd or "v13"

    lines: list[str] = [f"=== V13 项目复开与证据链验真摘要：{project} ==="]

    # 1. [项目与运行状态]
    lines.append("\n[项目与运行状态]")
    meta_parts = [f"项目：{project}"]
    if binding.get("simulation_attempt") is not None:
        meta_parts.append(f"仿真 #{binding['simulation_attempt']}")
    meta_parts.append(f"判读模式：{mode}")
    if task.get("terrain_type"):
        meta_parts.append(f"地形：{task['terrain_type']}")
    lines.append("  " + " | ".join(meta_parts))

    status = str(payload.get("analysis_status") or "UNKNOWN")
    verify_txt = "通过（只读复算与已保存证据一致）" if status == "PASS" else f"未通过（{status}）"
    lines.append(f"  证据链验真：{verify_txt}")
    lines.append(f"  任务结论：{task.get('conclusion', '未知')}")

    unchanged = payload.get("tool_ledger_unchanged")
    counts = payload.get("tool_attempt_counts") if isinstance(payload.get("tool_attempt_counts"), dict) else {}
    counts_txt = (
        f"parse: {counts.get('parse', 0)} / compile: {counts.get('compile', 0)} / simulate: {counts.get('simulate', 0)}"
        if counts
        else "—"
    )
    unchanged_label = "是（tool_ledger_unchanged: true）" if unchanged is True else f"否（{unchanged!r}）"
    lines.append(f"  工具账本零改动：{unchanged_label} | 执行次数：{counts_txt}")
    if payload.get("tool_ledger_snapshot_sha256"):
        lines.append(f"  账本快照SHA256：{_short_sha(payload['tool_ledger_snapshot_sha256'])}")

    # 2. [关键哈希与证据链]
    lines.append("\n[关键哈希与证据链]")
    hash_items = [
        ("输入记录", binding.get("input_record")),
        ("设计SHA256", binding.get("design_sha256")),
        ("确认回执SHA256", binding.get("confirmation_sha256")),
        ("源码清单SHA256", binding.get("manifest_sha256")),
        ("轨迹CSV SHA256", binding.get("csv_sha256")),
        ("读回回执SHA256", binding.get("readback_sha256")),
    ]
    for label, digest in hash_items:
        lines.append(f"  {label}：{_short_sha(digest)}")
    if binding.get("sources"):
        lines.append(f"  源码目录：{binding['sources']}")
    lines.append(f"  已保存判读：{payload.get('trajectory_report') or '（尚未执行 judge 落盘）'}")

    rb_probs = payload.get("readback_problems") or []
    if rb_probs:
        lines.append("\n[读回与前置检查问题]")
        for item in rb_probs:
            lines.append(f"  ! {item}")

    # 3. [仿真与判读核心指标]
    lines.append("\n[仿真与判读核心指标]")
    if obs:
        cov = "完整" if obs.get("window_covered", True) else "未完整覆盖"
        lines.append(
            f"  观察窗：{_fmt_num(obs.get('start_s'), 2)} -> {_fmt_num(obs.get('stop_s'), 2)} s"
            f"（{obs.get('sample_count', 0)} 行，{cov}）"
        )
    pose = task.get("body_pose")
    if isinstance(pose, dict):
        lines.append(
            f"  车体位姿：x {_fmt_num(pose.get('x_start_m'), 3)} -> {_fmt_num(pose.get('x_end_m'), 3)} m"
            f" (净位移 {_fmt_num(pose.get('net_x_m'), 3, ' m')}) | "
            f"z {_fmt_num(pose.get('z_start_m'), 3)} -> {_fmt_num(pose.get('z_end_m'), 3)} m | "
            f"最大俯仰角 {_fmt_num(pose.get('max_abs_pitch_deg'), 2, '°')}"
        )
    elif isinstance(task.get("last"), dict):
        last_vals = task["last"].get("values") or {}
        if "xBody" in last_vals or "zBody" in last_vals:
            lines.append(
                f"  末态位姿（t={_fmt_num(task['last'].get('time_s'), 2)}s）："
                f"x={_fmt_num(last_vals.get('xBody'), 3)} m | z={_fmt_num(last_vals.get('zBody'), 3)} m"
            )
    if task.get("observed_terminal_stall_s") is not None:
        lines.append(f"  末端停滞时长：{_fmt_num(task['observed_terminal_stall_s'], 2, ' s')}")

    tip = payload.get("tip_over")
    if isinstance(tip, dict):
        if tip.get("occurred"):
            fe = tip.get("first_event") or {}
            lines.append(
                f"  姿态稳定：已发生翻车（首次 {_fmt_time(fe)}，峰值 |pitch|={_fmt_num(tip.get('max_abs_pitch_deg'), 1, '°')}）"
            )
        else:
            lines.append(f"  姿态稳定：未翻车（峰值 |pitch|={_fmt_num(tip.get('max_abs_pitch_deg'), 2, '°')} < 90°）")

    cred = payload.get("credibility")
    if isinstance(cred, dict):
        metrics = []
        res_obj = cred.get("integrated_energy_residual_ratio")
        if isinstance(res_obj, dict) and res_obj.get("value") is not None:
            metrics.append(f"能量残差比={res_obj['value']:.4g}")
        pen_vals: list[float] = []
        for map_key, sub_key in (("penetration_by_wheel", None), ("terrain_geometry_by_wheel", "penetration_ratio")):
            m_obj = cred.get(map_key)
            if isinstance(m_obj, dict):
                for v in m_obj.values():
                    if isinstance(v, dict):
                        target = v.get(sub_key) if sub_key else v
                        if isinstance(target, dict) and target.get("value") is not None:
                            pen_vals.append(float(target["value"]))
        if pen_vals:
            metrics.append(f"最大轮压入比={max(pen_vals):.4f}")
        intr_vals: list[float] = []
        for map_key, sub_key in (("intrusion_by_wheel", None), ("terrain_geometry_by_wheel", "center_intrusion_m")):
            m_obj = cred.get(map_key)
            if isinstance(m_obj, dict):
                for v in m_obj.values():
                    if isinstance(v, dict):
                        target = v.get(sub_key) if sub_key else v
                        if isinstance(target, dict) and target.get("value") is not None:
                            intr_vals.append(float(target["value"]))
        if intr_vals:
            metrics.append(f"最大轮心穿入={max(intr_vals):.3g}m")
        if cred.get("max_stop_penetration_mm") is not None:
            metrics.append(f"最大限位压入={cred['max_stop_penetration_mm']:.3f}mm/2.0mm")
        metric_tail = (" | " + " | ".join(metrics)) if metrics else ""
        lines.append(f"  数值可信度：{cred.get('status', '未知')}{metric_tail}")
        for prob in cred.get("problems") or []:
            lines.append(f"    ! {prob}")

    asc = payload.get("ascent")
    if isinstance(asc, dict) and asc.get("applicable") is not False and asc.get("status") != "未提供":
        cnt = asc.get("count")
        passed_cnt = asc.get("passed_count")
        last_c = asc.get("last_confirmed_step")
        comp_txt = "已完成" if asc.get("completed") else "未完成"
        cnt_txt = f"通过 {passed_cnt}/{cnt} 级（连续确认至第 {last_c} 级）" if cnt is not None else f"连续确认至第 {last_c} 级"
        lines.append(f"  上楼段：{comp_txt} | {cnt_txt} | 登顶出口 {_fmt_time(asc.get('exit_geometry'))}")

    des = payload.get("descent")
    if isinstance(des, dict) and des.get("applicable") is not False and des.get("status") != "未提供":
        cnt = des.get("count")
        passed_cnt = des.get("passed_count")
        comp_val = des.get("completed")
        if comp_val is None:
            comp_val = bool(des.get("entered_after_up_exit") and des.get("departed_after_entry"))
        comp_txt = "已完成" if comp_val else "未完成"
        facing_txt = _format_descent_facing_text(des, payload)
        cnt_txt = f"通过 {passed_cnt}/{cnt} 级 | " if cnt is not None else ""
        lines.append(f"  下楼段：{comp_txt} | {cnt_txt}入口姿态：{facing_txt} | 整车驶离 {_fmt_time(des.get('whole_vehicle_exit'))}")

    gs = payload.get("generic_summary")
    if isinstance(gs, dict):
        bp = gs.get("body_pose") or {}
        if bp.get("status") == "已汇总":
            xm = bp.get("x_m") or {}
            zm = bp.get("z_m") or {}
            lines.append(
                f"  通用轨迹：x 净位移 {_fmt_num(xm.get('net_displacement'), 3, ' m')} | "
                f"z 最大抬升 {_fmt_num(zm.get('max_gain'), 3, ' m')}"
            )

    if isinstance(payload.get("wheels"), dict) and payload["wheels"].get("by_id"):
        lines.append("")
        lines.extend(_format_wheels_section(payload["wheels"], task=task))
    if isinstance(payload.get("mechanisms"), dict) and payload["mechanisms"].get("by_id"):
        lines.append("")
        lines.extend(_format_mechanisms_section(payload["mechanisms"]))

    # 4. [下一步只读建议]
    lines.append("\n[下一步只读建议]")
    if isinstance(asc, dict) and asc.get("applicable") is not False and asc.get("status") != "未提供":
        lines.append(f'  · 追问单级过阶细节：{cli_prefix} follow-up "{project}" --topic 上楼 --step 1 --brief')
    if isinstance(payload.get("mechanisms"), dict) and payload["mechanisms"].get("count", 0) > 0:
        lines.append(f'  · 追问活动机构行程与限位：{cli_prefix} follow-up "{project}" --topic 活动机构 --brief')
    lines.append(f'  · 追问数值可信度明细：{cli_prefix} follow-up "{project}" --topic 可信度 --brief')
    lines.append(f'  · 输出完整原始 JSON（供脚本消费）：{cli_prefix} reopen "{project}" --json')
    return "\n".join(lines)


format_multibody_brief = format_trajectory_brief
