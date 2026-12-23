"""V13.2 Phase 1 定量轨迹力学诊断包（纯本地确定性计算，零 API 费用，与 interpret_multibody 解耦）。

职责：
1. 卡阶定位与减速截断识别：首次/末段停滞窗、观察窗减速截断（time_window_truncated）、车体位姿与各轮相对下一立面/踏面的精确距离；
2. 接地/离地俯仰角几何因果（pitch_geometry）：区分地形锁死仰角与真实离地过仰，并给出 PitchGuard 安全仰角下界参考；
3. 轮组受力瓶颈与辅助轮立面倒推力（aux_wheel_riser_backward_push）：扭矩饱和、接触模式、法向载荷分配、切向滑移与上升立面辅助轮水平向后阻滞推力；
4. 活动机构诊断：卡阶前后位置与行程余量、参考跟踪误差（若导出指令列）、出力饱和与机械限位压入状态；
5. 纯几何离线底盘/摆臂穿阶净距后验检查（2D 中心线/轮轴连线零开销后验检查）；
6. 实测姿态准静态越阶可行性核算（quasi_static_climbing_check）与机械硬瓶颈初判（含活动机构防误杀保护）。

说明：本模块只读消费轨迹 CSV 与 manifest/report，绝不修改 `interpret_multibody()` 返回结构或既有 `trajectory-*.json`。
"""

from __future__ import annotations

from bisect import bisect_right
import csv
import json
import math
from pathlib import Path
from typing import Any

if __package__:
    from . import design_tools as tools, multibody_trajectory as mb_traj
else:
    import design_tools as tools
    import multibody_trajectory as mb_traj


DIAGNOSTIC_SCHEMA_VERSION = "v13.2_mechanics_diag_v1"

# 停滞与诊断判定阈值（确定性常量）
STALL_MIN_DURATION_S = 5.0
STALL_EXACT_RANGE_M = mb_traj.TERMINAL_STALL_RANGE_M  # 0.005 m
STALL_OSCILLATORY_RANGE_M = 0.02  # 20 mm 含微幅振荡的卡阶判据
STALL_STARTUP_GRACE_S = 2.0
STALL_BREAKOUT_ADVANCE_M = 0.05  # 50 mm：窗结束后前向推进 >= 50 mm 且非终点窗视为已克服过渡短停
STALL_MERGE_GAP_S = 0.5  # 首个未克服停滞与终端停滞时间间隔 <= 0.5 s（或区间位移连续）时合并起点
CONTACT_ACTIVE_FORCE_N = 1.0
AIRBORNE_FORCE_N = 1e-3
TREAD_NZ_THRESHOLD = 0.75
RISER_NZ_THRESHOLD = 0.08
SLIP_FRICTION_UTIL_THRESHOLD = 0.90
SLIP_RIM_SPEED_THRESHOLD_M_S = 0.02
NEAR_LIMIT_FRACTION = 0.08
NEAR_LIMIT_DEG_FALLBACK = 5.0
NEAR_LIMIT_M_FALLBACK = 0.005
LINK_INTRUSION_TOL_M = 0.005
PITCH_EXCESS_OVER_SLOPE_DEG = 10.0
PITCH_HIGH_ABS_DEG = 25.0
GROUNDED_CLEARANCE_TOL_M = 0.005
PITCH_EXCESS_LIFT_THRESHOLD_DEG = 5.0
PITCH_GUARD_MARGIN_DEG = 7.0
PITCH_GUARD_MIN_FLOOR_DEG = 20.0
PITCH_GUARD_MAX_FLOOR_DEG = 75.0
AUX_RISER_NX_THRESHOLD = -0.5
AUX_BACKWARD_PUSH_MIN_ACTIVE_RATIO = 0.10
AUX_BACKWARD_PUSH_MIN_MEAN_N = 5.0
TIME_WINDOW_TAIL_S = 10.0
TIME_WINDOW_MIN_SPEED_MPS = 0.02
QUASI_STATIC_MARGIN_HARD_DEFICIT_N = 5.0

# 稳态高频离地弹跳 / 失载飞车判定阈值（经 15 份历史归档标定）
CHATTER_FN_THRESHOLD_N = 5.0
CHATTER_MIN_WINDOW_S = 2.0
CHATTER_MIN_FLIPS = 40
CHATTER_MIN_FLIP_FREQ_HZ = 2.0
SPINAWAY_LOW_BODY_VX_MPS = 0.15
SPINAWAY_RIM_P95_MPS = 0.80
SPINAWAY_SLIP_P95_MPS = 0.60


def _percentile(values: list[float], q: float) -> float:
    """线性插值分位数（q in [0, 1]），空序列返回 0.0。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    n = len(ordered)
    if n == 1:
        return float(ordered[0])
    pos = min(max(q, 0.0), 1.0) * (n - 1)
    lo = int(math.floor(pos))
    hi = min(n - 1, lo + 1)
    frac = pos - lo
    return float(ordered[lo] * (1.0 - frac) + ordered[hi] * frac)


def _finite_float(val: Any) -> float | None:
    if tools.finite(val):
        return float(val)
    return None


def _terrain_height(x: float, faces: list[float], levels: list[float]) -> float:
    return levels[bisect_right(faces, x)]


def _point_to_polyline_signed_clearance(
    x: float,
    z: float,
    faces: list[float],
    levels: list[float],
) -> float:
    """计算点 (x, z) 到折线地形暴露边界的有符号最小距离：>0 在实体上方，<0 穿入实体内部。"""
    n = len(faces)
    px = min(x, faces[0]) if n > 0 else x
    min_dist = math.hypot(x - px, z - levels[0])
    for i, fx in enumerate(faces):
        z_lo = min(levels[i], levels[i + 1])
        z_hi = max(levels[i], levels[i + 1])
        pz = min(max(z, z_lo), z_hi)
        d_riser = math.hypot(x - fx, z - pz)
        if d_riser < min_dist:
            min_dist = d_riser
        px2 = max(x, fx)
        if i + 1 < n:
            px2 = min(px2, faces[i + 1])
        d_tread = math.hypot(x - px2, z - levels[i + 1])
        if d_tread < min_dist:
            min_dist = d_tread
    inside = z < _terrain_height(x, faces, levels)
    return -min_dist if inside else min_dist


def _time_weighted_mean(
    rows: list[dict[str, float]],
    start_idx: int,
    end_idx: int,
    value_fn,
    predicate=None,
) -> tuple[float | None, float]:
    """在 rows[start_idx..end_idx] 上计算时间加权均值（兼容 dt==0 重复事件行）。返回 (mean, active_duration_s)。"""
    if start_idx > end_idx or start_idx < 0 or end_idx >= len(rows):
        return None, 0.0
    if start_idx == end_idx:
        if predicate is None or predicate(rows[start_idx], start_idx):
            return float(value_fn(rows[start_idx], start_idx)), 0.0
        return None, 0.0

    weighted_sum = 0.0
    total_dur = 0.0
    fallback_vals: list[float] = []
    for i in range(start_idx + 1, end_idx + 1):
        dt = rows[i]["time"] - rows[i - 1]["time"]
        if dt <= 0.0:
            continue
        p0 = True if predicate is None else bool(predicate(rows[i - 1], i - 1))
        p1 = True if predicate is None else bool(predicate(rows[i], i))
        if p0 and p1:
            v0 = float(value_fn(rows[i - 1], i - 1))
            v1 = float(value_fn(rows[i], i))
            weighted_sum += 0.5 * (v0 + v1) * dt
            total_dur += dt
        elif p0:
            v0 = float(value_fn(rows[i - 1], i - 1))
            weighted_sum += v0 * (0.5 * dt)
            total_dur += 0.5 * dt
        elif p1:
            v1 = float(value_fn(rows[i], i))
            weighted_sum += v1 * (0.5 * dt)
            total_dur += 0.5 * dt
    if total_dur > 0.0:
        return weighted_sum / total_dur, total_dur
    for i in range(start_idx, end_idx + 1):
        if predicate is None or predicate(rows[i], i):
            fallback_vals.append(float(value_fn(rows[i], i)))
    if fallback_vals:
        return sum(fallback_vals) / len(fallback_vals), 0.0
    return None, 0.0


def _active_duration_slice(
    rows: list[dict[str, float]],
    start_idx: int,
    end_idx: int,
    predicate,
) -> tuple[int, float]:
    """在闭区间 [start_idx, end_idx] 上统计条件触发次数与持续时长。"""
    if start_idx > end_idx or start_idx < 0 or end_idx >= len(rows):
        return 0, 0.0
    count = 0
    prev_flag = False
    duration = 0.0
    for i in range(start_idx, end_idx + 1):
        flag = bool(predicate(rows[i], i))
        if flag and (i == start_idx or not prev_flag):
            count += 1
        if i > start_idx:
            dt = rows[i]["time"] - rows[i - 1]["time"]
            if dt > 0.0:
                if prev_flag and flag:
                    duration += dt
                elif prev_flag or flag:
                    duration += 0.5 * dt
        prev_flag = flag
    return count, duration


def _estimate_total_vehicle_mass(
    manifest: dict[str, Any],
    ordered_wheels: list[dict[str, Any]],
    mechanisms: list[dict[str, Any]],
) -> tuple[float, float]:
    """从 manifest['parameters'] 汇总整车总质量与重力加速度（支持缺省回退）。"""
    params = manifest.get("parameters") or {}
    gravity = _finite_float(params.get("gravity")) or 9.81
    total_mass = _finite_float(params.get("chassisMass")) or 0.0
    for w in ordered_wheels:
        wm = _finite_float(params.get(f"{w['id']}_wheelMass"))
        if wm is not None and wm > 0.0:
            total_mass += wm
    for m in mechanisms:
        mid = m["id"]
        if m["type"] == "直线伸缩":
            mm = _finite_float(params.get(f"{mid}_sliderMass"))
        else:
            mm = _finite_float(params.get(f"{mid}_armMass"))
        if mm is not None and mm > 0.0:
            total_mass += mm
    if total_mass <= 0.0:
        fallback = _finite_float(params.get("bodyMass")) or _finite_float(params.get("totalMass")) or 50.0
        total_mass = fallback
    return total_mass, gravity


def _compute_stair_slope_deg(terrain: dict[str, Any]) -> float | None:
    slopes: list[float] = []
    for sdef in terrain["ascent_defs"]:
        tread_end = sdef["tread_end_x_m"]
        if not math.isinf(tread_end) and tread_end > sdef["face_x_m"] + 1e-9:
            slopes.append(math.degrees(math.atan2(sdef["rise_m"], tread_end - sdef["face_x_m"])))
    for sdef in terrain["descent_defs"]:
        tread_end = sdef["tread_end_x_m"]
        if not math.isinf(tread_end) and tread_end > sdef["face_x_m"] + 1e-9:
            slopes.append(math.degrees(math.atan2(sdef["drop_m"], tread_end - sdef["face_x_m"])))
    if not slopes:
        return None
    return sum(slopes) / len(slopes)


def _detect_terminal_stall(
    rows: list[dict[str, float]],
    span_threshold_m: float,
) -> dict[str, Any]:
    """从轨迹末尾向前扫描，找到 xBody 极差不超过 span_threshold_m 的最长末段停滞窗。"""
    n = len(rows)
    t_end = rows[-1]["time"]
    x_min = rows[-1]["xBody"]
    x_max = rows[-1]["xBody"]
    start_idx = n - 1
    for i in range(n - 2, -1, -1):
        x_val = rows[i]["xBody"]
        cand_min = min(x_min, x_val)
        cand_max = max(x_max, x_val)
        if cand_max - cand_min > span_threshold_m:
            break
        x_min = cand_min
        x_max = cand_max
        start_idx = i
    duration = max(0.0, t_end - rows[start_idx]["time"])
    return {
        "detected": duration >= STALL_MIN_DURATION_S,
        "start_index": start_idx,
        "end_index": n - 1,
        "start_s": rows[start_idx]["time"],
        "end_s": t_end,
        "duration_s": duration,
        "x_range_m": x_max - x_min,
        "threshold_m": span_threshold_m,
    }


def _detect_all_stalls(
    rows: list[dict[str, float]],
    min_duration_s: float = STALL_MIN_DURATION_S,
    span_threshold_m: float = STALL_OSCILLATORY_RANGE_M,
    startup_grace_s: float = STALL_STARTUP_GRACE_S,
    breakout_advance_m: float = STALL_BREAKOUT_ADVANCE_M,
) -> list[dict[str, Any]]:
    """使用单调队列 O(N) 收集全部不重叠停滞窗（持续 >= min_duration_s 且 xBody 波动 <= span_threshold_m），
    并为每个窗计算窗结束后的最大前向位移增量 post_forward_advance_m 与 overcome_transient 标记。"""
    from collections import deque

    n = len(rows)
    if n < 2:
        return []

    t0 = rows[0]["time"]
    t_end = rows[-1]["time"]
    if t_end - t0 < min_duration_s:
        return []

    # 若车辆整体在 startup_grace_s 之后从未移动，也从 t0 + startup_grace_s 开始检测；
    # 若在 startup_grace_s 前已有显著位移（>0.05m），则更早放行。
    start_scan = 0
    x0 = rows[0]["xBody"]
    for i, row in enumerate(rows):
        if row["time"] - t0 >= startup_grace_s or abs(row["xBody"] - x0) > 0.05:
            start_scan = i
            break

    # 预计算后缀最大前向位移 suffix_max_x[i] = max(xBody[i..n-1])（+x 为统一前向推进方向）
    suffix_max_x = [0.0] * n
    suffix_max_x[-1] = rows[-1]["xBody"]
    for i in range(n - 2, -1, -1):
        xv = rows[i]["xBody"]
        suffix_max_x[i] = xv if xv > suffix_max_x[i + 1] else suffix_max_x[i + 1]

    stalls: list[dict[str, Any]] = []
    scan_pos = start_scan

    while scan_pos < n:
        if rows[scan_pos]["time"] + min_duration_s > t_end + 1e-9:
            break
        min_q: deque[int] = deque()
        max_q: deque[int] = deque()
        right = scan_pos
        found_left: int | None = None

        for left in range(scan_pos, n):
            target_t = rows[left]["time"] + min_duration_s
            if target_t > t_end + 1e-9:
                break
            while right < n and rows[right]["time"] <= target_t + 1e-9:
                xv = rows[right]["xBody"]
                while min_q and rows[min_q[-1]]["xBody"] >= xv:
                    min_q.pop()
                min_q.append(right)
                while max_q and rows[max_q[-1]]["xBody"] <= xv:
                    max_q.pop()
                max_q.append(right)
                right += 1
            while min_q and min_q[0] < left:
                min_q.popleft()
            while max_q and max_q[0] < left:
                max_q.popleft()
            if min_q and max_q and right > left:
                span = rows[max_q[0]]["xBody"] - rows[min_q[0]]["xBody"]
                if span <= span_threshold_m:
                    found_left = left
                    break

        if found_left is None:
            break

        # 从 found_left 向右扩展直到 xBody 极差超过 span_threshold_m 或到达轨迹末尾
        x_min = rows[found_left]["xBody"]
        x_max = x_min
        end_idx = found_left
        for j in range(found_left + 1, n):
            xv = rows[j]["xBody"]
            cmin = min(x_min, xv)
            cmax = max(x_max, xv)
            if cmax - cmin > span_threshold_m:
                break
            x_min, x_max = cmin, cmax
            end_idx = j

        is_terminal = end_idx >= n - 1
        post_adv = 0.0 if is_terminal else max(0.0, suffix_max_x[end_idx + 1] - x_max)
        overcome = (not is_terminal) and (post_adv >= breakout_advance_m)

        stalls.append({
            "detected": True,
            "start_index": found_left,
            "end_index": end_idx,
            "start_s": rows[found_left]["time"],
            "end_s": rows[end_idx]["time"],
            "duration_s": max(0.0, rows[end_idx]["time"] - rows[found_left]["time"]),
            "x_range_m": x_max - x_min,
            "x_min_m": x_min,
            "x_max_m": x_max,
            "threshold_m": span_threshold_m,
            "post_forward_advance_m": post_adv,
            "overcome_transient": overcome,
        })
        scan_pos = end_idx + 1

    return stalls


def _detect_first_stall(
    rows: list[dict[str, float]],
    min_duration_s: float = STALL_MIN_DURATION_S,
    span_threshold_m: float = STALL_OSCILLATORY_RANGE_M,
    startup_grace_s: float = STALL_STARTUP_GRACE_S,
) -> dict[str, Any]:
    """复用 _detect_all_stalls 返回首个停滞窗（保持向后兼容）。"""
    stalls = _detect_all_stalls(
        rows,
        min_duration_s=min_duration_s,
        span_threshold_m=span_threshold_m,
        startup_grace_s=startup_grace_s,
    )
    if not stalls:
        return {"detected": False}
    return dict(stalls[0])


def _select_stall_focus_window(
    rows: list[dict[str, float]],
    all_stalls: list[dict[str, Any]],
    term_osc: dict[str, Any],
    *,
    task_completed: bool,
    tip_over_occurred: bool,
) -> tuple[bool, int, int, str, int]:
    """跳过已克服过渡短停并选择诊断聚焦窗，返回 (stall_detected, focus_start, focus_end, focus_mode, transient_stalls_skipped)。"""
    n = len(rows)
    if task_completed or n == 0:
        return False, 0, max(0, n - 1), "full_run", 0

    tip_idx: int | None = None
    if tip_over_occurred:
        tip_idx = next((i for i, r in enumerate(rows) if abs(r["pitch"]) >= mb_traj.TIP_OVER_RAD), None)

    term_is_wreckage = bool(
        tip_over_occurred
        and tip_idx is not None
        and term_osc.get("detected")
        and (
            term_osc["start_index"] >= tip_idx
            or abs(rows[term_osc["end_index"]]["pitch"]) >= mb_traj.TIP_OVER_RAD
        )
    )

    # 1. 翻车后残骸场景：取翻车前最后一个未克服停滞窗（pre_tip_over_stall_window）
    if term_is_wreckage and tip_idx is not None:
        pre_stalls = _detect_all_stalls(rows[:tip_idx]) if tip_idx >= 2 else []
        skipped_pre = sum(1 for s in pre_stalls if s["overcome_transient"])
        unovercome_pre = [s for s in pre_stalls if not s["overcome_transient"]]
        if unovercome_pre:
            chosen = unovercome_pre[-1]
            return True, chosen["start_index"], chosen["end_index"], "pre_tip_over_stall_window", skipped_pre
        return False, 0, n - 1, "full_run", skipped_pre

    # 2. 非翻车后残骸的终端停滞：优先聚焦终端停滞；仅当 first_stall 未克服且与 term_osc 时间/位移连续时合并起点
    if term_osc.get("detected") and not term_is_wreckage:
        skipped = sum(1 for s in all_stalls if s["overcome_transient"])
        if all_stalls:
            first = all_stalls[0]
            if not first["overcome_transient"]:
                gap_s = term_osc["start_s"] - first["end_s"]
                if term_osc["start_index"] <= first["end_index"] or gap_s <= STALL_MERGE_GAP_S:
                    continuous = True
                else:
                    bx_vals = [rows[i]["xBody"] for i in range(first["end_index"], term_osc["start_index"] + 1)]
                    between_span = (max(bx_vals) - min(bx_vals)) if bx_vals else 0.0
                    continuous = between_span < STALL_BREAKOUT_ADVANCE_M
                if continuous:
                    merged_start = min(first["start_index"], term_osc["start_index"])
                    return True, merged_start, term_osc["end_index"], "first_stall_window", skipped
        return True, term_osc["start_index"], term_osc["end_index"], "terminal_stall_window", skipped

    # 3. 无终端停滞：过滤已克服过渡短停，从剩余未克服停滞窗取最长持续段；若全部已克服则交由观察窗截断识别
    skipped = sum(1 for s in all_stalls if s["overcome_transient"])
    remaining = [s for s in all_stalls if not s["overcome_transient"]]
    if remaining:
        chosen = max(remaining, key=lambda s: (s["duration_s"], s["start_index"]))
        mode = (
            "first_stall_window"
            if (skipped == 0 and chosen["start_index"] == all_stalls[0]["start_index"])
            else "longest_stall_window"
        )
        return True, chosen["start_index"], chosen["end_index"], mode, skipped
    return False, 0, n - 1, "full_run", skipped


def _classify_contact_at_row(
    row: dict[str, float],
    wid: str,
) -> tuple[str, float, float, float, float, float | None]:
    """返回 (mode, fn, f_up, nx, nz, angle_from_vertical_deg)。"""
    fn = row.get(f"{wid}_contactNormal", 0.0)
    f_up = row.get(f"{wid}_contactUp", 0.0)
    if fn <= CONTACT_ACTIVE_FORCE_N:
        return "airborne", fn, f_up, 0.0, 1.0, None
    cx = row.get(f"{wid}_contactX")
    cz = row.get(f"{wid}_contactZ")
    wx = row[f"{wid}_x"]
    wz = row[f"{wid}_z"]
    if cx is not None and cz is not None:
        dx = wx - cx
        dz = wz - cz
        dist = math.hypot(dx, dz)
        if dist > 1e-9:
            nx = dx / dist
            nz = dz / dist
        else:
            nz = min(1.0, max(-1.0, f_up / fn))
            nx = -math.sqrt(max(0.0, 1.0 - nz * nz))
    else:
        nz = min(1.0, max(-1.0, f_up / fn))
        nx = -math.sqrt(max(0.0, 1.0 - nz * nz))

    angle_deg = math.degrees(math.atan2(abs(nx), max(0.0, nz)))
    if nz < RISER_NZ_THRESHOLD or (f_up / fn) < RISER_NZ_THRESHOLD:
        mode = "riser_push"
    elif nz < TREAD_NZ_THRESHOLD:
        mode = "corner_wedge"
    else:
        mode = "tread_support"
    return mode, fn, f_up, nx, nz, angle_deg


def _pose_dict(row: dict[str, float]) -> dict[str, float]:
    pitch_rad = row["pitch"]
    return {
        "time_s": row["time"],
        "x_m": row["xBody"],
        "z_m": row["zBody"],
        "vx_m_s": row.get("vx", 0.0),
        "vz_m_s": row.get("vz", 0.0),
        "pitch_rad": pitch_rad,
        "pitch_deg": math.degrees(pitch_rad),
        "pitch_rate_rad_s": row.get("pitchRate", 0.0),
    }


def _wheel_stall_geometry(
    row: dict[str, float],
    wheel: dict[str, Any],
    role: str,
    terrain: dict[str, Any],
    wheel_report: dict[str, Any],
) -> dict[str, Any]:
    wid = wheel["id"]
    radius = wheel["radius"]
    wx = row[f"{wid}_x"]
    wz = row[f"{wid}_z"]
    faces = terrain["faces"]
    levels = terrain["levels"]

    # 查找轮心前方（或尚未通过的）最近立面/台阶
    next_face_idx: int | None = None
    next_face_type: str | None = None
    next_face_x: float | None = None
    next_z_low: float | None = None
    next_z_high: float | None = None
    next_step_delta: float | None = None

    for i, fx in enumerate(faces):
        # 只要轮组后缘尚未越过立面，或者立面仍在轮心前方，均视为前方待越立面
        if wx - radius < fx + 1e-4:
            next_face_idx = i + 1
            next_face_x = fx
            z_before = levels[i]
            z_after = levels[i + 1]
            if z_after > z_before + mb_traj.STEP_LEVEL_EPS_M:
                next_face_type = "ascent_riser"
                next_z_low = z_before
                next_z_high = z_after
                next_step_delta = z_after - z_before
            elif z_after < z_before - mb_traj.STEP_LEVEL_EPS_M:
                next_face_type = "descent_drop"
                next_z_low = z_after
                next_z_high = z_before
                next_step_delta = z_before - z_after
            else:
                next_face_type = "flat_face"
                next_z_low = z_before
                next_z_high = z_after
                next_step_delta = 0.0
            break

    center_to_face_x = None if next_face_x is None else next_face_x - wx
    front_edge_to_face_x = None if next_face_x is None else next_face_x - (wx + radius)
    bottom_to_upper_tread = None if next_z_high is None else (wz - radius) - next_z_high
    rim_to_corner_gap = (
        None
        if (next_face_x is None or next_z_high is None)
        else math.hypot(wx - next_face_x, wz - next_z_high) - radius
    )

    terrain_z = _terrain_height(wx, faces, levels)
    vertical_clearance = (wz - radius) - terrain_z
    polyline_clearance = _point_to_polyline_signed_clearance(wx, wz, faces, levels) - radius

    mode, fn, f_up, _nx, _nz, angle_deg = _classify_contact_at_row(row, wid)

    return {
        "id": wid,
        "name": wheel["name"],
        "role": role,
        "mount": wheel["mount"],
        "radius_m": radius,
        "x_m": wx,
        "z_m": wz,
        "ascent_passed_steps": wheel_report.get("ascent_passed_steps", 0),
        "ascent_total_steps": wheel_report.get("ascent_total_steps", 0),
        "descent_passed_steps": wheel_report.get("descent_passed_steps", 0),
        "descent_total_steps": wheel_report.get("descent_total_steps", 0),
        "next_face_index": next_face_idx,
        "next_face_type": next_face_type,
        "next_face_x_m": next_face_x,
        "next_step_delta_m": next_step_delta,
        "next_step_z_low_m": next_z_low,
        "next_step_z_high_m": next_z_high,
        "center_to_face_x_m": center_to_face_x,
        "front_edge_to_face_x_m": front_edge_to_face_x,
        "bottom_to_upper_tread_m": bottom_to_upper_tread,
        "rim_to_corner_gap_m": rim_to_corner_gap,
        "terrain_z_under_center_m": terrain_z,
        "vertical_clearance_m": vertical_clearance,
        "polyline_clearance_m": polyline_clearance,
        "contact_mode": mode,
        "contact_normal_N": fn,
        "contact_up_N": f_up,
        "contact_normal_angle_from_vertical_deg": angle_deg,
    }


def _reconstruct_wheel_vz_series(
    rows: list[dict[str, float]],
    wid: str,
    start_idx: int,
    end_idx: int,
) -> tuple[list[float], str]:
    """获取轮心垂向速度序列（优先读取 CSV 导出列，否则采用中心/单边有限差分重建）。"""
    vz_col = f"{wid}_vz"
    z_col = f"{wid}_z"
    if vz_col in rows[0]:
        return [rows[i][vz_col] for i in range(start_idx, end_idx + 1)], "csv_column"

    count = end_idx - start_idx + 1
    out = [0.0] * count
    if count <= 1:
        return out, "finite_difference_z"

    for offset in range(count):
        idx = start_idx + offset
        # 寻找前一个和后一个不同时刻样本以规避 dt==0 重复事件行
        prev_i = idx - 1
        while prev_i >= 0 and rows[idx]["time"] - rows[prev_i]["time"] < mb_traj.FD_MIN_DT_S:
            prev_i -= 1
        next_i = idx + 1
        while next_i < len(rows) and rows[next_i]["time"] - rows[idx]["time"] < mb_traj.FD_MIN_DT_S:
            next_i += 1
        if prev_i >= 0 and next_i < len(rows):
            dt = rows[next_i]["time"] - rows[prev_i]["time"]
            out[offset] = (rows[next_i][z_col] - rows[prev_i][z_col]) / dt
        elif next_i < len(rows):
            dt = rows[next_i]["time"] - rows[idx]["time"]
            out[offset] = (rows[next_i][z_col] - rows[idx][z_col]) / dt
        elif prev_i >= 0:
            dt = rows[idx]["time"] - rows[prev_i]["time"]
            out[offset] = (rows[idx][z_col] - rows[prev_i][z_col]) / dt
    return out, "finite_difference_z"


def _analyze_wheel_bottlenecks(
    rows: list[dict[str, float]],
    ordered_wheels: list[dict[str, Any]],
    main_ids: set[str],
    manifest: dict[str, Any],
    report: dict[str, Any],
    focus_start: int,
    focus_end: int,
    weight_N: float,
    stall_detected: bool,
) -> dict[str, Any]:
    params = manifest.get("parameters") or {}
    total_dur = max(0.0, rows[-1]["time"] - rows[0]["time"])
    focus_dur = max(0.0, rows[focus_end]["time"] - rows[focus_start]["time"])
    wheels_report_by_id = report.get("wheels", {}).get("by_id", {})

    by_id: dict[str, Any] = {}
    severity_rank: list[tuple[int, float, str]] = []

    for w in ordered_wheels:
        wid = w["id"]
        role = "main" if wid in main_ids else "auxiliary"
        radius = w["radius"]
        driven = w["driven"]
        tlim = w["torque_limit_Nm"]
        mu_raw = _finite_float(params.get(f"{wid}_frictionMu"))
        mu = 0.8 if mu_raw is None else max(0.0, mu_raw)
        slip_scale = _finite_float(params.get(f"{wid}_slipScale")) or 0.02
        if slip_scale <= 0.0:
            slip_scale = 0.02

        torque_col = f"{wid}_driveTorque"
        fn_col = f"{wid}_contactNormal"
        fup_col = f"{wid}_contactUp"
        vx_col = f"{wid}_vx"
        omega_col = f"{wid}_omegaCW"
        cx_col = f"{wid}_contactX"
        cz_col = f"{wid}_contactZ"

        has_torque = torque_col in rows[0]
        has_fn = fn_col in rows[0]
        has_vx = vx_col in rows[0]
        has_omega = omega_col in rows[0]

        wr = wheels_report_by_id.get(wid, {})
        # 全程基础指标
        _, airborne_run_s = (
            _active_duration_slice(rows, 0, len(rows) - 1, lambda r, _i, c=fn_col: r[c] <= AIRBORNE_FORCE_N)
            if has_fn
            else (0, 0.0)
        )
        full_run = {
            "peak_abs_torque_Nm": wr.get("max_abs_torque_Nm"),
            "peak_utilization_ratio": wr.get("torque_utilization_ratio"),
            "saturation_duration_s": wr.get("torque_saturation_duration_s"),
            "saturation_ratio": wr.get("torque_saturation_ratio"),
            "peak_contact_normal_N": wr.get("max_contact_normal_N"),
            "peak_contact_up_N": wr.get("max_contact_up_N"),
            "airborne_duration_s": airborne_run_s if has_fn else None,
            "airborne_ratio": (min(1.0, airborne_run_s / total_dur) if (has_fn and total_dur > 0.0) else (0.0 if has_fn else None)),
        }

        # 聚焦窗（停滞窗或有效行驶窗）内精细指标
        vz_series, vz_source = _reconstruct_wheel_vz_series(rows, wid, focus_start, focus_end)

        # 预计算聚焦窗每个样本的接触模式、滑移速度和摩擦利用率（与 V13Planar.ContactPatch 符号 100% 一致）
        n_focus = focus_end - focus_start + 1
        modes: list[str] = ["airborne"] * n_focus
        slips: list[float] = [0.0] * n_focus
        rim_slips: list[float] = [0.0] * n_focus
        mu_utils: list[float] = [0.0] * n_focus
        in_contact: list[bool] = [False] * n_focus

        for off in range(n_focus):
            idx = focus_start + off
            r = rows[idx]
            vx = r[vx_col] if has_vx else r.get("vx", 0.0)
            omega = r[omega_col] if has_omega else 0.0
            rim_slips[off] = radius * omega - vx
            if has_fn:
                mode, fn, _fup, nx, nz, _ang = _classify_contact_at_row(r, wid)
                modes[off] = mode
                if fn > CONTACT_ACTIVE_FORCE_N:
                    in_contact[off] = True
                    if cx_col in r and cz_col in r:
                        arm_x = r[cx_col] - r[f"{wid}_x"]
                        arm_z = r[cz_col] - r[f"{wid}_z"]
                    else:
                        arm_x = -radius * nx
                        arm_z = -radius * nz
                    vz = vz_series[off]
                    point_vx = vx + arm_z * omega
                    point_vz = vz - arm_x * omega
                    slip = nz * point_vx - nx * point_vz
                    slips[off] = slip
                    mu_utils[off] = abs(math.tanh(slip / slip_scale))

        # 扭矩统计（聚焦窗）
        if has_torque:
            mean_abs_tau, _ = _time_weighted_mean(
                rows, focus_start, focus_end, lambda r, _i, c=torque_col: abs(r[c])
            )
            peak_abs_tau_focus = max(abs(rows[i][torque_col]) for i in range(focus_start, focus_end + 1))
            if driven and tlim is not None and tlim > 0.0:
                mean_util_focus = (mean_abs_tau / tlim) if mean_abs_tau is not None else 0.0
                _, sat_focus_s = _active_duration_slice(
                    rows,
                    focus_start,
                    focus_end,
                    lambda r, _i, c=torque_col, lim=tlim: abs(r[c]) >= mb_traj.SATURATION_RATIO_THRESHOLD * lim,
                )
                sat_focus_ratio = min(1.0, sat_focus_s / focus_dur) if focus_dur > 0.0 else (1.0 if peak_abs_tau_focus >= mb_traj.SATURATION_RATIO_THRESHOLD * tlim else 0.0)
            else:
                mean_util_focus = None
                sat_focus_s = 0.0
                sat_focus_ratio = 0.0
        else:
            mean_abs_tau = None
            peak_abs_tau_focus = None
            mean_util_focus = None
            sat_focus_s = None
            sat_focus_ratio = None

        # 法向接触与载荷分配统计（聚焦窗）
        if has_fn:
            mean_fn_focus, _ = _time_weighted_mean(rows, focus_start, focus_end, lambda r, _i, c=fn_col: r[c])
            peak_fn_focus = max(rows[i][fn_col] for i in range(focus_start, focus_end + 1))
            mean_fup_focus, _ = (
                _time_weighted_mean(rows, focus_start, focus_end, lambda r, _i, c=fup_col: r[c])
                if fup_col in rows[0]
                else (None, 0.0)
            )
            load_share = (
                (mean_fup_focus / weight_N)
                if (mean_fup_focus is not None and weight_N > 1e-6)
                else None
            )
            _, air_focus_s = _active_duration_slice(
                rows, focus_start, focus_end, lambda _r, i: not in_contact[i - focus_start]
            )
            _, tread_s = _active_duration_slice(
                rows, focus_start, focus_end, lambda _r, i: modes[i - focus_start] == "tread_support"
            )
            _, corner_s = _active_duration_slice(
                rows, focus_start, focus_end, lambda _r, i: modes[i - focus_start] == "corner_wedge"
            )
            _, riser_s = _active_duration_slice(
                rows, focus_start, focus_end, lambda _r, i: modes[i - focus_start] == "riser_push"
            )
            denom_dur = focus_dur if focus_dur > 0.0 else 1.0
            if focus_dur > 0.0:
                air_ratio_f = min(1.0, air_focus_s / denom_dur)
                tread_ratio = min(1.0, tread_s / denom_dur)
                corner_ratio = min(1.0, corner_s / denom_dur)
                riser_ratio = min(1.0, riser_s / denom_dur)
            else:
                air_ratio_f = 1.0 if not in_contact[-1] else 0.0
                tread_ratio = 1.0 if modes[-1] == "tread_support" else 0.0
                corner_ratio = 1.0 if modes[-1] == "corner_wedge" else 0.0
                riser_ratio = 1.0 if modes[-1] == "riser_push" else 0.0
        else:
            mean_fn_focus = None
            peak_fn_focus = None
            mean_fup_focus = None
            load_share = None
            air_focus_s = None
            air_ratio_f = None
            tread_ratio = corner_ratio = riser_ratio = None

        # 滑移与摩擦利用率统计（聚焦窗，仅在接触时段统计）
        contact_dur_s = max(0.0, focus_dur - (air_focus_s or 0.0)) if has_fn else 0.0
        mean_abs_slip, _ = _time_weighted_mean(
            rows,
            focus_start,
            focus_end,
            lambda _r, i: abs(slips[i - focus_start]),
            predicate=lambda _r, i: in_contact[i - focus_start],
        )
        peak_abs_slip = max((abs(slips[k]) for k in range(n_focus) if in_contact[k]), default=0.0)
        mean_rim_slip, _ = _time_weighted_mean(
            rows, focus_start, focus_end, lambda _r, i: rim_slips[i - focus_start]
        )
        peak_abs_rim_slip = max((abs(v) for v in rim_slips), default=0.0)
        mean_mu_util, _ = _time_weighted_mean(
            rows,
            focus_start,
            focus_end,
            lambda _r, i: mu_utils[i - focus_start],
            predicate=lambda _r, i: in_contact[i - focus_start],
        )
        peak_mu_util = max((mu_utils[k] for k in range(n_focus) if in_contact[k]), default=0.0)
        _, sliding_s = _active_duration_slice(
            rows,
            focus_start,
            focus_end,
            lambda _r, i: (
                in_contact[i - focus_start]
                and mu_utils[i - focus_start] >= SLIP_FRICTION_UTIL_THRESHOLD
                and abs(slips[i - focus_start]) >= SLIP_RIM_SPEED_THRESHOLD_M_S
            ),
        )
        if contact_dur_s > 1e-6:
            sliding_ratio_contact = min(1.0, sliding_s / contact_dur_s)
        else:
            any_slide = any(
                in_contact[k]
                and mu_utils[k] >= SLIP_FRICTION_UTIL_THRESHOLD
                and abs(slips[k]) >= SLIP_RIM_SPEED_THRESHOLD_M_S
                for k in range(n_focus)
            )
            sliding_ratio_contact = 1.0 if any_slide else 0.0

        # 确定性瓶颈归类
        tag, label, detail, prio = _classify_wheel_bottleneck(
            wid=wid,
            name=w["name"],
            role=role,
            driven=driven,
            stall_detected=stall_detected,
            air_ratio=air_ratio_f,
            riser_ratio=riser_ratio,
            corner_ratio=corner_ratio,
            sat_ratio_focus=sat_focus_ratio,
            sat_dur_run=full_run.get("saturation_duration_s"),
            mean_util_focus=mean_util_focus,
            mean_fn_focus=mean_fn_focus,
            peak_fn_focus=peak_fn_focus,
            load_share=load_share,
            weight_N=weight_N,
            sliding_ratio=sliding_ratio_contact,
            mean_abs_slip=mean_abs_slip,
            mean_mu_util=mean_mu_util,
        )

        by_id[wid] = {
            "id": wid,
            "name": w["name"],
            "role": role,
            "mount": w["mount"],
            "driven": driven,
            "radius_m": radius,
            "torque_limit_Nm": tlim,
            "friction_mu": mu,
            "slip_scale_m_s": slip_scale,
            "full_run": full_run,
            "focus_window": {
                "mean_abs_torque_Nm": mean_abs_tau,
                "peak_abs_torque_Nm": peak_abs_tau_focus,
                "mean_utilization_ratio": mean_util_focus,
                "saturation_duration_s": sat_focus_s,
                "saturation_ratio": sat_focus_ratio,
                "mean_contact_normal_N": mean_fn_focus,
                "peak_contact_normal_N": peak_fn_focus,
                "mean_contact_up_N": mean_fup_focus,
                "load_share_ratio": load_share,
                "airborne_duration_s": air_focus_s,
                "airborne_ratio": air_ratio_f,
                "contact_mode_ratios": {
                    "tread_support": tread_ratio,
                    "corner_wedge": corner_ratio,
                    "riser_push": riser_ratio,
                    "airborne": air_ratio_f,
                },
                "slip": {
                    "mean_abs_tangential_slip_m_s": mean_abs_slip,
                    "peak_abs_tangential_slip_m_s": peak_abs_slip,
                    "mean_rim_minus_vx_m_s": mean_rim_slip,
                    "peak_abs_rim_minus_vx_m_s": peak_abs_rim_slip,
                    "mean_friction_util_in_contact": mean_mu_util,
                    "peak_friction_util_in_contact": peak_mu_util,
                    "sliding_duration_s": sliding_s,
                    "sliding_ratio_in_contact": sliding_ratio_contact,
                    "vz_source": vz_source,
                },
            },
            "bottleneck_tag": tag,
            "bottleneck_label": label,
            "bottleneck_detail": detail,
        }
        if prio > 0:
            severity_rank.append((prio, (mean_util_focus or 0.0) + (sliding_ratio_contact or 0.0), wid))

    severity_rank.sort(key=lambda item: (-item[0], -item[1]))
    return {
        "by_id": by_id,
        "primary_bottleneck_wheels": [wid for _, _, wid in severity_rank],
    }


def _classify_wheel_bottleneck(
    *,
    wid: str,
    name: str,
    role: str,
    driven: bool,
    stall_detected: bool,
    air_ratio: float | None,
    riser_ratio: float | None,
    corner_ratio: float | None,
    sat_ratio_focus: float | None,
    sat_dur_run: float | None,
    mean_util_focus: float | None,
    mean_fn_focus: float | None,
    peak_fn_focus: float | None,
    load_share: float | None,
    weight_N: float,
    sliding_ratio: float,
    mean_abs_slip: float | None,
    mean_mu_util: float | None,
) -> tuple[str, str, str, int]:
    if not stall_detected:
        return "nominal", "正常（无停滞瓶颈）", f"{name}（{wid}）全程未检出停滞瓶颈。", 0

    is_main = role == "main"
    air_r = air_ratio or 0.0
    riser_r = riser_ratio or 0.0
    corner_r = corner_ratio or 0.0
    sat_r = sat_ratio_focus or 0.0
    mean_u = mean_util_focus or 0.0
    fn_mean = mean_fn_focus or 0.0
    fn_peak = peak_fn_focus or 0.0
    slip_val = mean_abs_slip or 0.0
    mu_u = mean_mu_util or 0.0

    # 1. 悬空未建立支撑
    if air_r >= 0.50:
        prio = 3 if is_main else 2
        return (
            "airborne_no_support",
            "悬空未建立支撑",
            f"{name}（{wid}）在停滞窗内 {air_r*100:.1f}% 时长悬空（均值法向力 {fn_mean:.1f} N），未能提供有效支撑/牵引。",
            prio,
        )

    high_torque = driven and (sat_r >= 0.20 or mean_u >= 0.85 or ((sat_dur_run or 0.0) >= 5.0 and mean_u >= 0.70))
    heavy_sliding = sliding_ratio >= 0.30 and slip_val >= SLIP_RIM_SPEED_THRESHOLD_M_S

    # 2. 满扭矩且持续打滑（驱动轮饱和优先于纯立面分类，避免掩盖真实的满扭矩顶死）
    if high_torque and heavy_sliding:
        prio = 6 if is_main else 4
        contact_note = f"立面占比 {riser_r*100:.1f}%、角点楔入占比 {corner_r*100:.1f}%"
        return (
            "torque_and_friction_saturated",
            "满扭矩顶死且持续打滑",
            (
                f"{name}（{wid}）停滞窗内扭矩均利用率 {mean_u*100:.1f}%（饱和占比 {sat_r*100:.1f}%，全程饱和 {sat_dur_run or 0.0:.2f} s），"
                f"法向力均值 {fn_mean:.1f} N（窗峰值 {fn_peak:.1f} N，{contact_note}），"
                f"同时切向滑移均值 {slip_val:.3f} m/s（接触段滑移占比 {sliding_ratio*100:.1f}%、摩擦利用率 {mu_u*100:.1f}%）。"
            ),
            prio,
        )

    # 3. 动力不足/满扭矩顶死
    if high_torque:
        prio = 5 if is_main else 3
        contact_note = f"立面占比 {riser_r*100:.1f}%、角点楔入占比 {corner_r*100:.1f}%"
        return (
            "torque_saturated_stall",
            "动力不足/满扭矩顶死",
            (
                f"{name}（{wid}）停滞窗内扭矩均利用率 {mean_u*100:.1f}%（饱和占比 {sat_r*100:.1f}%，全程饱和 {sat_dur_run or 0.0:.2f} s），"
                f"法向力均值 {fn_mean:.1f} N（窗峰值 {fn_peak:.1f} N，{contact_note}），"
                f"属驱动力矩触顶受限。"
            ),
            prio,
        )

    # 4. 纯立面顶推无垂向支撑（非满扭矩驱动轮或被动/辅助轮水平顶在立面上）
    if riser_r >= 0.50:
        prio = 4 if is_main else 3
        return (
            "riser_blocked_no_lift",
            "立面水平顶死（无垂向支撑）",
            f"{name}（{wid}）在停滞窗内 {riser_r*100:.1f}% 时长呈纯立面接触（均值法向力 {fn_mean:.1f} N），缺乏垂向承托或抬升爬越能力。",
            prio,
        )

    # 5. 法向力不足/打滑空转
    underloaded = (load_share is not None and load_share < 0.15) or (fn_mean < 0.15 * weight_N)
    if driven and heavy_sliding:
        prio = 4 if is_main else 2
        extra = "且法向载荷严重卸载" if underloaded else "摩擦牵引已饱和"
        return (
            "traction_slip_underloaded",
            "法向力不足/打滑空转",
            (
                f"{name}（{wid}）扭矩未满载（均利用率 {mean_u*100:.1f}%），但停滞窗接触段 {sliding_ratio*100:.1f}% 时长持续打滑"
                f"（均值切向滑移 {slip_val:.3f} m/s、摩擦利用率 {mu_u*100:.1f}%），法向力均值仅 {fn_mean:.1f} N（垂向载荷占比 {(load_share or 0.0)*100:.1f}%），{extra}。"
            ),
            prio,
        )

    # 6. 未满载/控制出力不足或被动轮
    if driven and mean_u < 0.50:
        prio = 2 if is_main else 1
        return (
            "underdriven_control_output",
            "接触未满载（控制输出裕量未用足）",
            (
                f"{name}（{wid}）停滞窗内法向力均值 {fn_mean:.1f} N（垂向载荷占比 {(load_share or 0.0)*100:.1f}%），"
                f"但扭矩均利用率仅 {mean_u*100:.1f}%，未充分利用驱动裕量或受载荷卸载牵连。"
            ),
            prio,
        )

    return (
        "loaded_support_stalled",
        "承重停滞（未达饱和）",
        f"{name}（{wid}）停滞窗内承重 {fn_mean:.1f} N、扭矩均利用率 {mean_u*100:.1f}%，受整车姿态或其他轮组卡滞牵制。",
        1 if is_main else 0,
    )


def _analyze_chatter_bounce(
    rows: list[dict[str, float]],
    start_idx: int,
    end_idx: int,
    ordered_wheels: list[dict[str, Any]],
) -> dict[str, Any]:
    """在聚焦窗 [start_idx, end_idx] 内检测稳态高频离地弹跳（contact_chatter）与低车速持续失载飞车（wheel_spinaway）。"""
    if not rows or start_idx < 0 or end_idx >= len(rows) or start_idx > end_idx:
        return {
            "applicable": False,
            "window_duration_s": 0.0,
            "mean_abs_body_vx_mps": 0.0,
            "chatter_bounce_detected": False,
            "contact_chatter_detected": False,
            "wheel_spinaway_detected": False,
            "affected_wheel_ids": [],
            "max_flip_freq_hz": 0.0,
            "max_flips": 0,
            "max_rim_speed_p95_mps": 0.0,
            "max_slip_p95_mps": 0.0,
            "per_wheel": {},
            "summary": "聚焦窗为空，跳过稳态高频离地弹跳与失载飞车检测。",
            "tuning_hint": "",
        }

    window_dur_s = max(0.0, rows[end_idx]["time"] - rows[start_idx]["time"])
    window_ok = window_dur_s >= CHATTER_MIN_WINDOW_S
    mean_vx_opt, _ = _time_weighted_mean(
        rows, start_idx, end_idx, lambda r, _i: abs(r.get("vx", 0.0))
    )
    mean_abs_body_vx = float(mean_vx_opt) if mean_vx_opt is not None else 0.0

    per_wheel: dict[str, dict[str, Any]] = {}
    affected_wheel_ids: list[str] = []

    for w in ordered_wheels:
        wid = w["id"]
        radius = float(w["radius"])
        fn_col = f"{wid}_contactNormal"
        omega_col = f"{wid}_omegaCW"
        vx_col = f"{wid}_vx"
        has_fn = fn_col in rows[0]
        has_omega = omega_col in rows[0]
        has_vx = vx_col in rows[0]

        fn_zero_flips = 0
        prev_active = (rows[start_idx][fn_col] > CHATTER_FN_THRESHOLD_N) if has_fn else False
        rim_speeds: list[float] = []
        slips: list[float] = []

        for idx in range(start_idx, end_idx + 1):
            r = rows[idx]
            if has_fn:
                active = r[fn_col] > CHATTER_FN_THRESHOLD_N
                if idx > start_idx and active != prev_active:
                    fn_zero_flips += 1
                prev_active = active
            omega = r[omega_col] if has_omega else 0.0
            vx_w = r[vx_col] if has_vx else r.get("vx", 0.0)
            rim_speeds.append(abs(omega) * radius)
            slips.append(abs(omega * radius - vx_w))

        fn_flip_freq_hz = (fn_zero_flips / window_dur_s) if (has_fn and window_dur_s > 1e-9) else 0.0
        rim_speed_p95_mps = _percentile(rim_speeds, 0.95)
        rim_speed_peak_mps = max(rim_speeds) if rim_speeds else 0.0
        slip_p95_mps = _percentile(slips, 0.95)
        slip_peak_mps = max(slips) if slips else 0.0

        if has_fn:
            _, air_s = _active_duration_slice(
                rows, start_idx, end_idx, lambda r, _i, c=fn_col: r[c] <= CHATTER_FN_THRESHOLD_N
            )
            if window_dur_s > 0.0:
                airborne_ratio = min(1.0, air_s / window_dur_s)
            else:
                airborne_ratio = 1.0 if rows[end_idx][fn_col] <= CHATTER_FN_THRESHOLD_N else 0.0
        else:
            airborne_ratio = 0.0

        contact_chatter = bool(
            window_ok
            and has_fn
            and fn_zero_flips >= CHATTER_MIN_FLIPS
            and fn_flip_freq_hz >= CHATTER_MIN_FLIP_FREQ_HZ
        )
        wheel_spinaway = bool(
            window_ok
            and has_omega
            and mean_abs_body_vx <= SPINAWAY_LOW_BODY_VX_MPS
            and rim_speed_p95_mps >= SPINAWAY_RIM_P95_MPS
            and slip_p95_mps >= SPINAWAY_SLIP_P95_MPS
        )
        detected_w = contact_chatter or wheel_spinaway
        if detected_w:
            affected_wheel_ids.append(wid)

        per_wheel[wid] = {
            "id": wid,
            "name": w["name"],
            "fn_zero_flips": fn_zero_flips,
            "fn_flip_freq_hz": fn_flip_freq_hz,
            "rim_speed_p95_mps": rim_speed_p95_mps,
            "rim_speed_peak_mps": rim_speed_peak_mps,
            "slip_p95_mps": slip_p95_mps,
            "slip_peak_mps": slip_peak_mps,
            "airborne_ratio": airborne_ratio,
            "contact_chatter": contact_chatter,
            "wheel_spinaway": wheel_spinaway,
            "detected": detected_w,
        }

    max_flip_freq_hz = max((item["fn_flip_freq_hz"] for item in per_wheel.values()), default=0.0)
    max_flips = max((item["fn_zero_flips"] for item in per_wheel.values()), default=0)
    max_rim_speed_p95_mps = max((item["rim_speed_p95_mps"] for item in per_wheel.values()), default=0.0)
    max_slip_p95_mps = max((item["slip_p95_mps"] for item in per_wheel.values()), default=0.0)
    detected = bool(affected_wheel_ids)
    any_chatter = any(item["contact_chatter"] for item in per_wheel.values())
    any_spinaway = any(item["wheel_spinaway"] for item in per_wheel.values())

    if detected:
        parts: list[str] = []
        for wid in affected_wheel_ids:
            item = per_wheel[wid]
            tags: list[str] = []
            if item["contact_chatter"]:
                tags.append(f"高频离地弹跳({item['fn_zero_flips']}次/{item['fn_flip_freq_hz']:.2f}Hz)")
            if item["wheel_spinaway"]:
                tags.append(
                    f"低速失载飞车(p95轮缘速={item['rim_speed_p95_mps']:.3f}m/s, p95滑移={item['slip_p95_mps']:.3f}m/s)"
                )
            parts.append(f"{wid}: {' + '.join(tags)}")
        summary = (
            f"检出稳态高频离地弹跳/失载飞车（聚焦窗 {window_dur_s:.1f} s，mean|vx|={mean_abs_body_vx:.3f} m/s）："
            + "；".join(parts)
            + "。"
        )
        tuning_hint = (
            "建议降低驱动速度环增益 kpVel、将防飞车阻尼 kvSpin 提高至 >= 25~50，"
            "或改用轮缘线速度反馈（omegaCW * radius）；切勿在车体卡滞（vActual ≈ 0）时盲目拉高速度增益，"
            "以免诱发失载飞车–砸地高频极限环并导致求解耗时飙升。"
        )
    elif not window_ok:
        summary = (
            f"聚焦窗时长 {window_dur_s:.2f} s < {CHATTER_MIN_WINDOW_S:.1f} s，跳过稳态高频离地弹跳/失载飞车判定（不误报）。"
        )
        tuning_hint = ""
    else:
        summary = (
            f"聚焦窗内未检出稳态高频离地弹跳或失载飞车（最高接触翻转 {max_flips} 次 / {max_flip_freq_hz:.2f} Hz，"
            f"最高 p95 轮缘线速度 {max_rim_speed_p95_mps:.3f} m/s）。"
        )
        tuning_hint = ""

    return {
        "applicable": window_ok,
        "window_duration_s": window_dur_s,
        "mean_abs_body_vx_mps": mean_abs_body_vx,
        "chatter_bounce_detected": detected,
        "contact_chatter_detected": any_chatter,
        "wheel_spinaway_detected": any_spinaway,
        "affected_wheel_ids": affected_wheel_ids,
        "max_flip_freq_hz": max_flip_freq_hz,
        "max_flips": max_flips,
        "max_rim_speed_p95_mps": max_rim_speed_p95_mps,
        "max_slip_p95_mps": max_slip_p95_mps,
        "per_wheel": per_wheel,
        "summary": summary,
        "tuning_hint": tuning_hint,
    }


def _analyze_mechanisms(
    rows: list[dict[str, float]],
    mechanisms: list[dict[str, Any]],
    manifest: dict[str, Any],
    report: dict[str, Any],
    focus_start: int,
    focus_end: int,
    stall_detected: bool,
) -> dict[str, Any]:
    params = manifest.get("parameters") or {}
    mechs_report = report.get("mechanisms", {}).get("by_id", {})
    focus_dur = max(0.0, rows[focus_end]["time"] - rows[focus_start]["time"])

    # 卡阶前 2s 索引（供比较卡阶前后位置变化）
    pre_stall_t = rows[focus_start]["time"] - 2.0
    pre_stall_idx = focus_start
    while pre_stall_idx > 0 and rows[pre_stall_idx]["time"] > pre_stall_t:
        pre_stall_idx -= 1

    by_id: dict[str, Any] = {}
    for m in mechanisms:
        mid = m["id"]
        is_prismatic = m["type"] == "直线伸缩"
        if is_prismatic:
            pos_col, vel_col, eff_col, stop_col = (
                f"{mid}_s", f"{mid}_v", f"{mid}_fDrive", f"{mid}_stopPenetration"
            )
            cmd_candidates = (f"{mid}_cmdS", f"{mid}_sTarget", f"{mid}_cmdForce", f"{mid}_fCmd")
            pos_min_lim = _finite_float(params.get(f"{mid}_sMin"))
            pos_max_lim = _finite_float(params.get(f"{mid}_sMax"))
            eff_lim = _finite_float(params.get(f"{mid}_maxForce"))
            vel_lim = _finite_float(params.get(f"{mid}_maxSpeed"))
            unit_pos, unit_vel, unit_effort = "m", "m/s", "N"
            near_fallback = NEAR_LIMIT_M_FALLBACK
        else:
            pos_col, vel_col, eff_col, stop_col = (
                f"{mid}_phiDeg", f"{mid}_w", f"{mid}_tauDrive", f"{mid}_stopTipPenetration"
            )
            cmd_candidates = (f"{mid}_cmdDeg", f"{mid}_phiTargetDeg", f"{mid}_cmdPhi", f"{mid}_cmdTorque", f"{mid}_tauCmd")
            pos_min_lim = _finite_float(params.get(f"{mid}_phiMinDeg"))
            pos_max_lim = _finite_float(params.get(f"{mid}_phiMaxDeg"))
            eff_lim = _finite_float(params.get(f"{mid}_maxTorque"))
            vel_lim = _finite_float(params.get(f"{mid}_maxOmega"))
            unit_pos, unit_vel, unit_effort = "deg", "rad/s", "N·m"
            near_fallback = NEAR_LIMIT_DEG_FALLBACK

        mr = mechs_report.get(mid, {})
        has_pos = pos_col in rows[0]
        has_vel = vel_col in rows[0]
        has_eff = eff_col in rows[0]
        has_stop = stop_col in rows[0]

        flags: list[str] = []

        if has_pos:
            all_pos = [r[pos_col] for r in rows]
            pos_min_obs = min(all_pos)
            pos_max_obs = max(all_pos)
            pos_pre = rows[pre_stall_idx][pos_col]
            pos_onset = rows[focus_start][pos_col]
            pos_end = rows[focus_end][pos_col]
            pos_mean_focus, _ = _time_weighted_mean(rows, focus_start, focus_end, lambda r, _i, c=pos_col: r[c])
            pos_span_focus = max(rows[i][pos_col] for i in range(focus_start, focus_end + 1)) - min(
                rows[i][pos_col] for i in range(focus_start, focus_end + 1)
            )
            margin_min = None if pos_min_lim is None else (pos_end - pos_min_lim)
            margin_max = None if pos_max_lim is None else (pos_max_lim - pos_end)
            min_margin_min_run = None if pos_min_lim is None else (pos_min_obs - pos_min_lim)
            min_margin_max_run = None if pos_max_lim is None else (pos_max_lim - pos_max_obs)
            travel_span = (
                (pos_max_lim - pos_min_lim)
                if (pos_min_lim is not None and pos_max_lim is not None and pos_max_lim > pos_min_lim)
                else None
            )
            near_band = (NEAR_LIMIT_FRACTION * travel_span) if travel_span is not None else near_fallback
            near_which: str | None = None
            if min_margin_min_run is not None and min_margin_min_run <= near_band:
                near_which = "lower"
                flags.append("near_lower_limit")
            if min_margin_max_run is not None and min_margin_max_run <= near_band:
                near_which = "both" if near_which == "lower" else "upper"
                flags.append("near_upper_limit")
            if stall_detected and pos_span_focus <= (0.002 if is_prismatic else 1.0):
                flags.append("frozen_in_stall")
            pos_info = {
                "start": all_pos[0],
                "end": all_pos[-1],
                "min": pos_min_obs,
                "max": pos_max_obs,
                "min_limit": pos_min_lim,
                "max_limit": pos_max_lim,
                "pre_stall": pos_pre,
                "at_stall_onset": pos_onset,
                "stall_mean": pos_mean_focus,
                "stall_end": pos_end,
                "focus_span": pos_span_focus,
                "margin_to_min_at_end": margin_min,
                "margin_to_max_at_end": margin_max,
                "min_margin_to_lower_limit": min_margin_min_run,
                "min_margin_to_upper_limit": min_margin_max_run,
                "near_limit": near_which is not None,
                "near_which_limit": near_which,
            }
        else:
            pos_info = None

        # 速度诊断
        max_vel_run = max((abs(r[vel_col]) for r in rows), default=None) if has_vel else None
        max_vel_focus = (
            max((abs(rows[i][vel_col]) for i in range(focus_start, focus_end + 1)), default=None)
            if has_vel
            else None
        )
        vel_limit_active = not m["use_direct"]
        vel_util = (
            (max_vel_run / vel_lim)
            if (vel_limit_active and max_vel_run is not None and vel_lim is not None and vel_lim > 0.0)
            else None
        )
        speed_info = {
            "max_abs_run": max_vel_run,
            "max_abs_focus": max_vel_focus,
            "limit": vel_lim if vel_limit_active else None,
            "limit_active": vel_limit_active,
            "peak_utilization_ratio": vel_util,
        }

        # 参考跟踪误差（可选指令列）
        cmd_col = next((c for c in cmd_candidates if c in rows[0]), None)
        if cmd_col is not None and has_pos and cmd_col in (
            f"{mid}_cmdS", f"{mid}_sTarget", f"{mid}_cmdDeg", f"{mid}_phiTargetDeg", f"{mid}_cmdPhi"
        ):
            scale = (180.0 / math.pi) if cmd_col == f"{mid}_cmdPhi" else 1.0
            errs_focus = [rows[i][cmd_col] * scale - rows[i][pos_col] for i in range(focus_start, focus_end + 1)]
            max_abs_err = max(abs(e) for e in errs_focus)
            rms_err = math.sqrt(sum(e * e for e in errs_focus) / len(errs_focus))
            mean_err = sum(errs_focus) / len(errs_focus)
            err_thresh = 0.01 if is_prismatic else 5.0
            if max_abs_err > err_thresh:
                flags.append("tracking_error_high")
            tracking_info = {
                "available": True,
                "command_column": cmd_col,
                "unit": unit_pos,
                "max_abs_error": max_abs_err,
                "rms_error_focus": rms_err,
                "mean_error_focus": mean_err,
                "reason": None,
            }
        elif cmd_col is not None and has_eff:
            errs_focus = [rows[i][cmd_col] - rows[i][eff_col] for i in range(focus_start, focus_end + 1)]
            max_abs_err = max(abs(e) for e in errs_focus)
            rms_err = math.sqrt(sum(e * e for e in errs_focus) / len(errs_focus))
            mean_err = sum(errs_focus) / len(errs_focus)
            tracking_info = {
                "available": True,
                "command_column": cmd_col,
                "unit": unit_effort,
                "max_abs_error": max_abs_err,
                "rms_error_focus": rms_err,
                "mean_error_focus": mean_err,
                "reason": None,
            }
        else:
            tracking_info = {
                "available": False,
                "command_column": None,
                "unit": unit_pos,
                "max_abs_error": None,
                "rms_error_focus": None,
                "mean_error_focus": None,
                "reason": "CSV 未导出参考指令列（当前仅包含实际位置/速度/出力/限位列）",
            }

        # 出力饱和诊断
        mr_eff = mr.get("effort", {})
        if has_eff:
            peak_eff_focus = max(abs(rows[i][eff_col]) for i in range(focus_start, focus_end + 1))
            mean_eff_focus, _ = _time_weighted_mean(rows, focus_start, focus_end, lambda r, _i, c=eff_col: abs(r[c]))
            if eff_lim is not None and eff_lim > 0.0:
                mean_eff_util_f = (mean_eff_focus / eff_lim) if mean_eff_focus is not None else 0.0
                _, sat_eff_f_s = _active_duration_slice(
                    rows,
                    focus_start,
                    focus_end,
                    lambda r, _i, c=eff_col, lim=eff_lim: abs(r[c]) >= mb_traj.SATURATION_RATIO_THRESHOLD * lim,
                )
                sat_eff_f_ratio = min(1.0, sat_eff_f_s / focus_dur) if focus_dur > 0.0 else 0.0
                if sat_eff_f_ratio >= 0.20 or (mr_eff.get("saturation_ratio") or 0.0) >= 0.20:
                    flags.append("effort_saturated")
            else:
                mean_eff_util_f = None
                sat_eff_f_s = 0.0
                sat_eff_f_ratio = 0.0
        else:
            peak_eff_focus = mean_eff_focus = mean_eff_util_f = sat_eff_f_s = sat_eff_f_ratio = None

        effort_info = {
            "limit": eff_lim,
            "peak_abs_run": mr_eff.get("max_abs"),
            "peak_utilization_run": mr_eff.get("utilization_ratio"),
            "saturation_duration_run_s": mr_eff.get("saturation_duration_s"),
            "saturation_ratio_run": mr_eff.get("saturation_ratio"),
            "peak_abs_focus": peak_eff_focus,
            "mean_abs_focus": mean_eff_focus,
            "mean_utilization_focus": mean_eff_util_f,
            "saturation_duration_focus_s": sat_eff_f_s,
            "saturation_ratio_focus": sat_eff_f_ratio,
        }

        # 限位压入状态
        mr_stop = mr.get("hard_stop", {})
        stop_active_focus = (
            any(rows[i][stop_col] > mb_traj.STOP_CONTACT_EPS_M for i in range(focus_start, focus_end + 1))
            if has_stop
            else False
        )
        if (mr_stop.get("contact_count") or 0) > 0:
            flags.append("hard_stop_hit")
        if not mr_stop.get("within_buffer", True):
            flags.append("hard_stop_buffer_exceeded")

        hard_stop_info = {
            "contact_count": mr_stop.get("contact_count", 0),
            "contact_duration_s": mr_stop.get("contact_duration_s", 0.0),
            "max_penetration_mm": mr_stop.get("max_penetration_mm"),
            "buffer_limit_mm": mr_stop.get("buffer_limit_mm", mb_traj.STOP_PENETRATION_LIMIT_M * 1000.0),
            "within_buffer": mr_stop.get("within_buffer", True),
            "active_in_focus_window": stop_active_focus,
        }

        by_id[mid] = {
            "id": mid,
            "name": m["name"],
            "type": m["type"],
            "mount": m["mount"],
            "control_mode": m["control_mode"],
            "use_direct": m["use_direct"],
            "unit_pos": unit_pos,
            "unit_vel": unit_vel,
            "unit_effort": unit_effort,
            "position": pos_info,
            "speed": speed_info,
            "tracking": tracking_info,
            "effort": effort_info,
            "hard_stop": hard_stop_info,
            "diagnostic_flags": flags,
        }

    return {
        "count": len(mechanisms),
        "ids": [m["id"] for m in mechanisms],
        "by_id": by_id,
    }


def _world_point(px: float, pz: float, ptheta: float, dx: float, dz: float) -> tuple[float, float]:
    c = math.cos(ptheta)
    s = math.sin(ptheta)
    return px + dx * c - dz * s, pz + dx * s + dz * c


def _segment_min_clearance(
    ax: float,
    az: float,
    bx: float,
    bz: float,
    faces: list[float],
    levels: list[float],
    samples: int = 9,
) -> tuple[float, float, float]:
    """采样线段 A->B（含端点）相对折线地形的最小有符号净距，返回 (min_clearance_m, worst_x, worst_z)。"""
    best_c = math.inf
    best_x = ax
    best_z = az
    for k in range(samples):
        u = k / (samples - 1) if samples > 1 else 0.0
        px = ax + u * (bx - ax)
        pz = az + u * (bz - az)
        c = _point_to_polyline_signed_clearance(px, pz, faces, levels)
        if c < best_c:
            best_c = c
            best_x = px
            best_z = pz
    return best_c, best_x, best_z


def _post_hoc_geometry_clearance_check(
    rows: list[dict[str, float]],
    ordered_wheels: list[dict[str, Any]],
    mechanisms: list[dict[str, Any]],
    manifest: dict[str, Any],
    terrain: dict[str, Any],
    focus_start: int,
    focus_end: int,
) -> dict[str, Any]:
    """零仿真开销的纯几何 2D 离线后验净距检查（车架轮轴/机构根部连线 + 各活动机构连杆中心线）。"""
    params = manifest.get("parameters") or {}
    faces = terrain["faces"]
    levels = terrain["levels"]
    n = len(rows)

    # 粗采样步长 + 必含关键点，之后对最坏样本邻域做逐行精确细化
    stride = max(1, n // 1000)
    sample_indices = sorted(set(range(0, n, stride)) | {0, n - 1, focus_start, focus_end})

    # 1. 车架安装点连线（连接所有直装在 chassis 上的轮组中心和机构安装根点，按局部 dx 从后到前排序）
    chassis_nodes: list[tuple[float, float, str]] = []
    for w in ordered_wheels:
        if w["mount"] == "chassis":
            chassis_nodes.append((w["dx"], w["dz"], f"wheel:{w['id']}"))
    for m in mechanisms:
        if m["mount"] == "chassis":
            mdx = _finite_float(params.get(f"{m['id']}_dx")) or 0.0
            mdz = _finite_float(params.get(f"{m['id']}_dz")) or 0.0
            chassis_nodes.append((mdx, mdz, f"mech:{m['id']}"))
    chassis_nodes.sort(key=lambda item: item[0])

    # 去重极近节点（<1 mm）
    unique_chassis_nodes: list[tuple[float, float, str]] = []
    for node in chassis_nodes:
        if not unique_chassis_nodes or math.hypot(node[0] - unique_chassis_nodes[-1][0], node[1] - unique_chassis_nodes[-1][1]) > 1e-3:
            unique_chassis_nodes.append(node)

    chassis_segments = [
        (unique_chassis_nodes[i], unique_chassis_nodes[i + 1])
        for i in range(len(unique_chassis_nodes) - 1)
    ]

    def _eval_chassis_at(idx: int) -> tuple[float, float, float, str]:
        row = rows[idx]
        bx, bz, bp = row["xBody"], row["zBody"], row["pitch"]
        best = (math.inf, bx, bz, "")
        for n_a, n_b in chassis_segments:
            ax, az = _world_point(bx, bz, bp, n_a[0], n_a[1])
            px, pz = _world_point(bx, bz, bp, n_b[0], n_b[1])
            c, wx, wz = _segment_min_clearance(ax, az, px, pz, faces, levels, samples=9)
            if c < best[0]:
                best = (c, wx, wz, f"{n_a[2]}->{n_b[2]}")
        return best

    if chassis_segments:
        worst_c_idx = sample_indices[0]
        worst_c = _eval_chassis_at(worst_c_idx)
        for idx in sample_indices[1:]:
            cand = _eval_chassis_at(idx)
            if cand[0] < worst_c[0]:
                worst_c = cand
                worst_c_idx = idx
        # 邻域逐行精确细化
        lo = max(0, worst_c_idx - stride)
        hi = min(n - 1, worst_c_idx + stride)
        for idx in range(lo, hi + 1):
            cand = _eval_chassis_at(idx)
            if cand[0] < worst_c[0]:
                worst_c = cand
                worst_c_idx = idx
        chassis_result = {
            "applicable": True,
            "segment_count": len(chassis_segments),
            "min_clearance_m": worst_c[0],
            "intrusion_detected": worst_c[0] < -LINK_INTRUSION_TOL_M,
            "worst_time_s": rows[worst_c_idx]["time"],
            "worst_point_x_m": worst_c[1],
            "worst_point_z_m": worst_c[2],
            "segment_label": worst_c[3],
        }
    else:
        chassis_result = {
            "applicable": False,
            "segment_count": 0,
            "min_clearance_m": None,
            "intrusion_detected": False,
            "worst_time_s": None,
            "worst_point_x_m": None,
            "worst_point_z_m": None,
            "segment_label": None,
        }

    # 2. 活动机构连杆中心线（按拓扑顺序计算各级 frame_a -> frame_b）
    mech_by_id = {m["id"]: m for m in mechanisms}
    # 拓扑排序确保父机构先于子机构计算
    topo_mechs: list[dict[str, Any]] = []
    visited: set[str] = set()

    def _visit(mid: str, stack: set[str]) -> None:
        if mid in visited or mid in stack or mid not in mech_by_id:
            return
        stack.add(mid)
        parent = mech_by_id[mid]["mount"]
        if parent in mech_by_id:
            _visit(parent, stack)
        stack.remove(mid)
        visited.add(mid)
        topo_mechs.append(mech_by_id[mid])

    for m in mechanisms:
        _visit(m["id"], set())

    mech_geom_params: dict[str, dict[str, float | str]] = {}
    for m in topo_mechs:
        mid = m["id"]
        dx = _finite_float(params.get(f"{mid}_dx")) or 0.0
        dz = _finite_float(params.get(f"{mid}_dz")) or 0.0
        if m["type"] == "直线伸缩":
            ax = _finite_float(params.get(f"{mid}_axisX"))
            az = _finite_float(params.get(f"{mid}_axisZ"))
            ax = 1.0 if ax is None else ax
            az = 0.0 if az is None else az
            norm = math.hypot(ax, az)
            if norm > 1e-9:
                ax, az = ax / norm, az / norm
            mech_geom_params[mid] = {"type": "prismatic", "dx": dx, "dz": dz, "axisX": ax, "axisZ": az}
        else:
            arm_dx = _finite_float(params.get(f"{mid}_armDx")) or 0.0
            arm_dz = _finite_float(params.get(f"{mid}_armDz")) or 0.0
            mech_geom_params[mid] = {"type": "revolute", "dx": dx, "dz": dz, "armDx": arm_dx, "armDz": arm_dz}

    def _eval_mech_segments_at(idx: int) -> dict[str, tuple[tuple[float, float], tuple[float, float]]]:
        row = rows[idx]
        frames: dict[str, tuple[float, float, float]] = {
            "chassis": (row["xBody"], row["zBody"], row["pitch"])
        }
        segs: dict[str, tuple[tuple[float, float], tuple[float, float]]] = {}
        for m in topo_mechs:
            mid = m["id"]
            parent = m["mount"]
            if parent not in frames:
                continue
            px, pz, ptheta = frames[parent]
            gp = mech_geom_params[mid]
            base_x, base_z = _world_point(px, pz, ptheta, float(gp["dx"]), float(gp["dz"]))
            if gp["type"] == "prismatic":
                s_col = f"{mid}_s"
                s_val = row.get(s_col, 0.0)
                tip_x, tip_z = _world_point(
                    base_x, base_z, ptheta, s_val * float(gp["axisX"]), s_val * float(gp["axisZ"])
                )
                frames[mid] = (tip_x, tip_z, ptheta)
            else:
                phi_col = f"{mid}_phiDeg"
                phi_rad = math.radians(row.get(phi_col, 0.0))
                ctheta = ptheta + phi_rad
                tip_x, tip_z = _world_point(base_x, base_z, ctheta, float(gp["armDx"]), float(gp["armDz"]))
                frames[mid] = (tip_x, tip_z, ctheta)
            segs[mid] = ((base_x, base_z), (tip_x, tip_z))
        return segs

    mech_links_out: dict[str, Any] = {}
    for m in topo_mechs:
        mid = m["id"]
        worst_idx = sample_indices[0]
        worst_tuple = (math.inf, 0.0, 0.0, 0.0)
        for idx in sample_indices:
            segs = _eval_mech_segments_at(idx)
            if mid not in segs:
                continue
            (ax, az), (bx, bz) = segs[mid]
            c, wx, wz = _segment_min_clearance(ax, az, bx, bz, faces, levels, samples=9)
            if c < worst_tuple[0]:
                worst_tuple = (c, wx, wz, math.hypot(bx - ax, bz - az))
                worst_idx = idx
        # 邻域细化
        lo = max(0, worst_idx - stride)
        hi = min(n - 1, worst_idx + stride)
        for idx in range(lo, hi + 1):
            segs = _eval_mech_segments_at(idx)
            if mid not in segs:
                continue
            (ax, az), (bx, bz) = segs[mid]
            c, wx, wz = _segment_min_clearance(ax, az, bx, bz, faces, levels, samples=9)
            if c < worst_tuple[0]:
                worst_tuple = (c, wx, wz, math.hypot(bx - ax, bz - az))
                worst_idx = idx

        if math.isfinite(worst_tuple[0]):
            mech_links_out[mid] = {
                "segment_label": f"{m['mount']}->{mid}",
                "link_length_at_worst_m": worst_tuple[3],
                "min_clearance_m": worst_tuple[0],
                "intrusion_detected": worst_tuple[0] < -LINK_INTRUSION_TOL_M,
                "worst_time_s": rows[worst_idx]["time"],
                "worst_point_x_m": worst_tuple[1],
                "worst_point_z_m": worst_tuple[2],
            }

    all_clearances: list[float] = []
    if chassis_result["min_clearance_m"] is not None:
        all_clearances.append(chassis_result["min_clearance_m"])
    for item in mech_links_out.values():
        all_clearances.append(item["min_clearance_m"])
    any_intrusion = bool(chassis_result["intrusion_detected"]) or any(
        item["intrusion_detected"] for item in mech_links_out.values()
    )

    return {
        "method": "post_hoc_2d_centerline_clearance",
        "disclaimer": (
            "本项为基于轨迹 CSV 的零开销 2D 刚体轮轴/连杆中心线后验几何检查（不含实际外壳包络厚度）；"
            "仅作为底盘/摆臂穿阶风险预警，不替代三维碰撞检测。"
        ),
        "chassis_mount_chord": chassis_result,
        "mechanism_links": mech_links_out,
        "any_intrusion_detected": any_intrusion,
        "min_overall_clearance_m": min(all_clearances) if all_clearances else None,
    }


def _analyze_pitch_geometry(
    *,
    rows: list[dict[str, float]],
    main_wheels: list[dict[str, Any]],
    terrain: dict[str, Any],
    focus_start: int,
    focus_end: int,
    peak_pitch_focus_idx: int,
    stair_slope_deg: float | None,
) -> dict[str, Any]:
    """区分地形几何锁死仰角与真实离地过仰（翘头），并输出 PitchGuard 安全仰角下界参考。"""
    faces = terrain["faces"]
    levels = terrain["levels"]
    default_floor = min(
        PITCH_GUARD_MAX_FLOOR_DEG,
        max(PITCH_GUARD_MIN_FLOOR_DEG, (stair_slope_deg or 0.0) + PITCH_GUARD_MARGIN_DEG),
    )

    frame_mains = [w for w in main_wheels if w["mount"] == "chassis"]
    pool = frame_mains if len(frame_mains) >= 2 else list(main_wheels)
    if len(pool) >= 2:
        pool = sorted(pool, key=lambda w: (-mb_traj._body_frame_x0(w, rows[0]), w["_order"]))
    if len(pool) < 2:
        return {
            "applicable": False,
            "front_main_id": pool[0]["id"] if pool else None,
            "rear_main_id": None,
            "wheelbase_m": None,
            "terrain_locked_pitch": False,
            "lifted_side": "none",
            "lift_clearance_m": 0.0,
            "excess_over_terrain_pitch_deg": 0.0,
            "both_grounded_ratio_focus": 0.0,
            "front_grounded_ratio_focus": 0.0,
            "rear_grounded_ratio_focus": 0.0,
            "max_excess_over_terrain_pitch_deg_focus": 0.0,
            "mean_excess_over_terrain_pitch_deg_focus": 0.0,
            "observed_terrain_pitch_deg": None,
            "stair_slope_deg": stair_slope_deg,
            "pitch_guard_margin_deg": PITCH_GUARD_MARGIN_DEG,
            "recommended_pitch_guard_floor_deg": default_floor,
            "at_focus_end": None,
            "at_peak_pitch": None,
            "summary": "主轮数量不足 2 个，无法基于前后主轮接地状态判定地形锁死仰角。",
        }

    w_front = pool[0]
    w_rear = pool[-1]
    f_id, r_id = w_front["id"], w_rear["id"]
    f_rad, r_rad = w_front["radius"], w_rear["radius"]

    if w_front["mount"] == "chassis" and w_rear["mount"] == "chassis":
        wheelbase = math.hypot(w_front["dx"] - w_rear["dx"], w_front["dz"] - w_rear["dz"])
    else:
        wheelbase = 0.0
    if wheelbase <= 1e-6:
        wheelbase = math.hypot(
            rows[0][f"{f_id}_x"] - rows[0][f"{r_id}_x"],
            rows[0][f"{f_id}_z"] - rows[0][f"{r_id}_z"],
        )
    if wheelbase <= 1e-6:
        return {
            "applicable": False,
            "front_main_id": f_id,
            "rear_main_id": r_id,
            "wheelbase_m": None,
            "terrain_locked_pitch": False,
            "lifted_side": "none",
            "lift_clearance_m": 0.0,
            "excess_over_terrain_pitch_deg": 0.0,
            "both_grounded_ratio_focus": 0.0,
            "front_grounded_ratio_focus": 0.0,
            "rear_grounded_ratio_focus": 0.0,
            "max_excess_over_terrain_pitch_deg_focus": 0.0,
            "mean_excess_over_terrain_pitch_deg_focus": 0.0,
            "observed_terrain_pitch_deg": None,
            "stair_slope_deg": stair_slope_deg,
            "pitch_guard_margin_deg": PITCH_GUARD_MARGIN_DEG,
            "recommended_pitch_guard_floor_deg": default_floor,
            "at_focus_end": None,
            "at_peak_pitch": None,
            "summary": "前后最外侧主轮轴距近似为零，无法计算离地过仰角。",
        }

    fx_col, fz_col, ffn_col = f"{f_id}_x", f"{f_id}_z", f"{f_id}_contactNormal"
    rx_col, rz_col, rfn_col = f"{r_id}_x", f"{r_id}_z", f"{r_id}_contactNormal"
    has_faces = bool(faces)
    z0_flat = levels[0]

    def _rim_clr(wx: float, wz: float, rad: float) -> float:
        if not has_faces:
            return (wz - z0_flat) - rad
        return _point_to_polyline_signed_clearance(wx, wz, faces, levels) - rad

    def _eval_row(idx: int) -> dict[str, Any]:
        row = rows[idx]
        fn_f = row.get(ffn_col, 0.0)
        fn_r = row.get(rfn_col, 0.0)
        clr_f = _rim_clr(row[fx_col], row[fz_col], f_rad)
        clr_r = _rim_clr(row[rx_col], row[rz_col], r_rad)
        g_f = (fn_f > CONTACT_ACTIVE_FORCE_N) and (clr_f <= GROUNDED_CLEARANCE_TOL_M)
        g_r = (fn_r > CONTACT_ACTIVE_FORCE_N) and (clr_r <= GROUNDED_CLEARANCE_TOL_M)
        both_g = g_f and g_r
        if both_g:
            lifted_side = "none"
            lift_m = 0.0
            excess_deg = 0.0
        elif (not g_f) and g_r:
            lifted_side = "front"
            lift_m = max(0.0, clr_f)
            excess_deg = math.degrees(math.asin(min(1.0, max(0.0, lift_m / wheelbase))))
        elif g_f and (not g_r):
            lifted_side = "rear"
            lift_m = max(0.0, clr_r)
            excess_deg = math.degrees(math.asin(min(1.0, max(0.0, lift_m / wheelbase))))
        else:
            lifted_side = "both"
            lift_m = abs(max(0.0, clr_f) - max(0.0, clr_r))
            excess_deg = math.degrees(math.asin(min(1.0, max(0.0, lift_m / wheelbase))))
        return {
            "time_s": row["time"],
            "pitch_deg": math.degrees(row["pitch"]),
            "front_grounded": g_f,
            "rear_grounded": g_r,
            "both_grounded": both_g,
            "lifted_side": lifted_side,
            "front_contact_normal_N": fn_f,
            "rear_contact_normal_N": fn_r,
            "front_clearance_m": clr_f,
            "rear_clearance_m": clr_r,
            "lift_clearance_m": lift_m,
            "excess_over_terrain_pitch_deg": excess_deg,
        }

    # 扫描聚焦窗内所有样本的接地状态、过仰角及最大双轮接地俯仰角
    n_focus = focus_end - focus_start + 1
    fg_arr = [False] * n_focus
    rg_arr = [False] * n_focus
    bg_arr = [False] * n_focus
    ex_arr = [0.0] * n_focus
    best_grounded_abs_pitch = -1.0
    max_excess_focus = 0.0
    worst_ungrounded_idx: int | None = None

    for off in range(n_focus):
        idx = focus_start + off
        row = rows[idx]
        fn_f = row.get(ffn_col, 0.0)
        fn_r = row.get(rfn_col, 0.0)
        clr_f = _rim_clr(row[fx_col], row[fz_col], f_rad)
        clr_r = _rim_clr(row[rx_col], row[rz_col], r_rad)
        g_f = (fn_f > CONTACT_ACTIVE_FORCE_N) and (clr_f <= GROUNDED_CLEARANCE_TOL_M)
        g_r = (fn_r > CONTACT_ACTIVE_FORCE_N) and (clr_r <= GROUNDED_CLEARANCE_TOL_M)
        both_g = g_f and g_r
        fg_arr[off] = g_f
        rg_arr[off] = g_r
        bg_arr[off] = both_g
        if both_g:
            ap = abs(row["pitch"])
            if ap > best_grounded_abs_pitch:
                best_grounded_abs_pitch = ap
            ex_deg = 0.0
        else:
            if (not g_f) and g_r:
                lift_m = max(0.0, clr_f)
            elif g_f and (not g_r):
                lift_m = max(0.0, clr_r)
            else:
                lift_m = abs(max(0.0, clr_f) - max(0.0, clr_r))
            ex_deg = math.degrees(math.asin(min(1.0, max(0.0, lift_m / wheelbase))))
            if ex_deg > max_excess_focus or worst_ungrounded_idx is None:
                if ex_deg >= max_excess_focus:
                    max_excess_focus = ex_deg
                    worst_ungrounded_idx = idx
        ex_arr[off] = ex_deg

    # 补充扫描聚焦窗外样本以更新全程实测双轮接地最大俯仰角（仅在法向有效且可能刷新极值时精确算折线净距）
    for idx in range(len(rows)):
        if focus_start <= idx <= focus_end:
            continue
        row = rows[idx]
        ap = abs(row["pitch"])
        if ap <= best_grounded_abs_pitch:
            continue
        if row.get(ffn_col, 0.0) > CONTACT_ACTIVE_FORCE_N and row.get(rfn_col, 0.0) > CONTACT_ACTIVE_FORCE_N:
            if (
                _rim_clr(row[fx_col], row[fz_col], f_rad) <= GROUNDED_CLEARANCE_TOL_M
                and _rim_clr(row[rx_col], row[rz_col], r_rad) <= GROUNDED_CLEARANCE_TOL_M
            ):
                best_grounded_abs_pitch = ap

    focus_dur = max(0.0, rows[focus_end]["time"] - rows[focus_start]["time"])
    _, both_s = _active_duration_slice(rows, focus_start, focus_end, lambda _r, i: bg_arr[i - focus_start])
    _, front_s = _active_duration_slice(rows, focus_start, focus_end, lambda _r, i: fg_arr[i - focus_start])
    _, rear_s = _active_duration_slice(rows, focus_start, focus_end, lambda _r, i: rg_arr[i - focus_start])
    if focus_dur > 0.0:
        both_ratio = min(1.0, both_s / focus_dur)
        front_ratio = min(1.0, front_s / focus_dur)
        rear_ratio = min(1.0, rear_s / focus_dur)
    else:
        both_ratio = 1.0 if bg_arr[-1] else 0.0
        front_ratio = 1.0 if fg_arr[-1] else 0.0
        rear_ratio = 1.0 if rg_arr[-1] else 0.0

    mean_excess_focus, _ = _time_weighted_mean(
        rows, focus_start, focus_end, lambda _r, i: ex_arr[i - focus_start]
    )
    mean_excess_val = mean_excess_focus or 0.0

    at_end = _eval_row(focus_end)
    at_peak = _eval_row(peak_pitch_focus_idx)

    if (
        at_end["both_grounded"]
        and both_ratio >= 0.80
        and at_peak["excess_over_terrain_pitch_deg"] < PITCH_EXCESS_LIFT_THRESHOLD_DEG
        and max_excess_focus < PITCH_EXCESS_LIFT_THRESHOLD_DEG
    ):
        terrain_locked = True
        excess_deg = 0.0
        lifted_side = "none"
        lift_clearance_m = 0.0
    else:
        terrain_locked = False
        if (not at_peak["both_grounded"]) and (
            at_peak["excess_over_terrain_pitch_deg"] >= at_end["excess_over_terrain_pitch_deg"]
        ):
            rep = at_peak
        elif not at_end["both_grounded"]:
            rep = at_end
        elif worst_ungrounded_idx is not None:
            rep = _eval_row(worst_ungrounded_idx)
        else:
            rep = at_peak
        excess_deg = rep["excess_over_terrain_pitch_deg"]
        lifted_side = rep["lifted_side"]
        lift_clearance_m = rep["lift_clearance_m"]

    observed_terrain_pitch_deg = (
        math.degrees(best_grounded_abs_pitch) if best_grounded_abs_pitch >= 0.0 else None
    )
    base_pitch = max(observed_terrain_pitch_deg or 0.0, stair_slope_deg or 0.0)
    recommended_floor = min(
        PITCH_GUARD_MAX_FLOOR_DEG,
        max(PITCH_GUARD_MIN_FLOOR_DEG, base_pitch + PITCH_GUARD_MARGIN_DEG),
    )

    if terrain_locked:
        summary = (
            f"前后最外侧主轮（{f_id}/{r_id}，轴距 {wheelbase:.3f} m）均接地（聚焦窗双轮接地占比 {both_ratio*100:.1f}%），"
            f"当前俯仰角 {at_end['pitch_deg']:+.2f}° 属楼梯接触点几何锁死仰角（离地过仰 0.00°），并非摆臂顶翘；"
            f"建议 PitchGuard 软/硬阈值不低于 {recommended_floor:.1f}°（实测地形锁死仰角 {observed_terrain_pitch_deg or 0.0:.2f}° + {PITCH_GUARD_MARGIN_DEG:.0f}° 余量）。"
        )
    else:
        side_cn = {"front": "前主轮", "rear": "后主轮", "both": "前后主轮均"}.get(lifted_side, lifted_side)
        summary = (
            f"检出单侧/双侧主轮离地（{side_cn}悬空净距 {lift_clearance_m*1000:.1f} mm，轴距 {wheelbase:.3f} m），"
            f"量化真实控制过仰幅度 {excess_deg:.2f}°（聚焦窗峰值过仰 {max_excess_focus:.2f}°）；"
            f"建议 PitchGuard 安全仰角下界设为 >= {recommended_floor:.1f}° 以区分地形仰角与真实翘头。"
        )

    return {
        "applicable": True,
        "front_main_id": f_id,
        "rear_main_id": r_id,
        "wheelbase_m": wheelbase,
        "terrain_locked_pitch": terrain_locked,
        "lifted_side": lifted_side,
        "lift_clearance_m": lift_clearance_m,
        "excess_over_terrain_pitch_deg": excess_deg,
        "both_grounded_ratio_focus": both_ratio,
        "front_grounded_ratio_focus": front_ratio,
        "rear_grounded_ratio_focus": rear_ratio,
        "max_excess_over_terrain_pitch_deg_focus": max_excess_focus,
        "mean_excess_over_terrain_pitch_deg_focus": mean_excess_val,
        "observed_terrain_pitch_deg": observed_terrain_pitch_deg,
        "stair_slope_deg": stair_slope_deg,
        "pitch_guard_margin_deg": PITCH_GUARD_MARGIN_DEG,
        "recommended_pitch_guard_floor_deg": recommended_floor,
        "at_focus_end": at_end,
        "at_peak_pitch": at_peak,
        "summary": summary,
    }


def _analyze_aux_wheel_riser_backward_push(
    *,
    rows: list[dict[str, float]],
    aux_wheels: list[dict[str, Any]],
    terrain: dict[str, Any],
    focus_start: int,
    focus_end: int,
    weight_N: float,
    stall_loc: dict[str, Any],
) -> dict[str, Any]:
    """在上升工况下量化非主轮（辅助轮）顶在上升立面时产生的水平向后阻滞推力 F_drag = max(0, -nx * Fn)。"""
    ascent_defs = terrain["ascent_defs"]
    descent_defs = terrain["descent_defs"]

    if not ascent_defs or not aux_wheels:
        reason = "无辅助轮" if not aux_wheels else "非上升地形（纯下/平地不适用）"
        return {
            "applicable": False,
            "detected": False,
            "affected_wheel_ids": [],
            "total_mean_backward_push_N": 0.0,
            "total_peak_backward_push_N": 0.0,
            "weight_ratio": 0.0,
            "peak_weight_ratio": 0.0,
            "by_id": {},
            "summary": f"辅助轮上升立面倒推力诊断不适用（{reason}）。",
        }

    # 双向地形需确认当前处于上升段而非纯下楼段，防止下楼工况误报
    if descent_defs:
        prog = stall_loc["progress"]
        ascent_incomplete = prog["ascent_passed"] < prog["ascent_total"]
        before_descent = rows[focus_end]["xBody"] < descent_defs[0]["face_x_m"]
        any_ascent_next = any(
            ws.get("next_face_type") == "ascent_riser" for ws in stall_loc["wheels_at_stall"].values()
        )
        if not (ascent_incomplete or before_descent or any_ascent_next):
            return {
                "applicable": False,
                "detected": False,
                "affected_wheel_ids": [],
                "total_mean_backward_push_N": 0.0,
                "total_peak_backward_push_N": 0.0,
                "weight_ratio": 0.0,
                "peak_weight_ratio": 0.0,
                "by_id": {},
                "summary": "双向地形当前处于下楼段，跳过上升立面倒推力判定。",
            }

    n_focus = focus_end - focus_start + 1
    focus_dur = max(0.0, rows[focus_end]["time"] - rows[focus_start]["time"])
    total_drag_series = [0.0] * n_focus
    by_id: dict[str, Any] = {}
    affected_ids: list[str] = []

    for w in aux_wheels:
        wid = w["id"]
        fn_col = f"{wid}_contactNormal"
        has_fn = fn_col in rows[0]
        drags = [0.0] * n_focus
        active = [False] * n_focus
        if has_fn:
            for off in range(n_focus):
                idx = focus_start + off
                _mode, fn, _fup, nx, _nz, _ang = _classify_contact_at_row(rows[idx], wid)
                if fn > CONTACT_ACTIVE_FORCE_N and nx < AUX_RISER_NX_THRESHOLD:
                    d = max(0.0, -nx * fn)
                    drags[off] = d
                    active[off] = True
                    total_drag_series[off] += d

        mean_drag, _ = _time_weighted_mean(
            rows, focus_start, focus_end, lambda _r, i, arr=drags: arr[i - focus_start]
        )
        mean_when_active, _ = _time_weighted_mean(
            rows,
            focus_start,
            focus_end,
            lambda _r, i, arr=drags: arr[i - focus_start],
            predicate=lambda _r, i, act=active: act[i - focus_start],
        )
        peak_drag = max(drags) if drags else 0.0
        end_drag = drags[-1] if drags else 0.0
        _, act_dur_s = _active_duration_slice(
            rows, focus_start, focus_end, lambda _r, i, act=active: act[i - focus_start]
        )
        if focus_dur > 0.0:
            act_ratio = min(1.0, act_dur_s / focus_dur)
        else:
            act_ratio = 1.0 if (active and active[-1]) else 0.0

        mean_val = mean_drag or 0.0
        mean_act_val = mean_when_active or 0.0
        w_ratio = (mean_val / weight_N) if weight_N > 1e-6 else 0.0
        peak_w_ratio = (peak_drag / weight_N) if weight_N > 1e-6 else 0.0
        is_affected = act_ratio >= AUX_BACKWARD_PUSH_MIN_ACTIVE_RATIO and mean_val >= AUX_BACKWARD_PUSH_MIN_MEAN_N
        if is_affected:
            affected_ids.append(wid)

        by_id[wid] = {
            "id": wid,
            "name": w["name"],
            "mount": w["mount"],
            "affected": is_affected,
            "mean_backward_push_N": mean_val,
            "mean_when_active_N": mean_act_val,
            "peak_backward_push_N": peak_drag,
            "end_backward_push_N": end_drag,
            "active_duration_s": act_dur_s,
            "active_ratio": act_ratio,
            "weight_ratio": w_ratio,
            "peak_weight_ratio": peak_w_ratio,
        }

    total_mean, _ = _time_weighted_mean(
        rows, focus_start, focus_end, lambda _r, i: total_drag_series[i - focus_start]
    )
    total_mean_val = total_mean or 0.0
    total_peak_val = max(total_drag_series) if total_drag_series else 0.0
    total_w_ratio = (total_mean_val / weight_N) if weight_N > 1e-6 else 0.0
    total_peak_w_ratio = (total_peak_val / weight_N) if weight_N > 1e-6 else 0.0
    detected = bool(affected_ids)

    if detected:
        parts = [
            f"{wid} 均值 {by_id[wid]['mean_backward_push_N']:.1f} N（峰值 {by_id[wid]['peak_backward_push_N']:.1f} N，激活占比 {by_id[wid]['active_ratio']*100:.1f}%）"
            for wid in affected_ids
        ]
        summary = (
            f"检出辅助轮上升立面水平向后倒推力：合计均值 {total_mean_val:.1f} N（占车重 {total_w_ratio*100:.1f}%，峰值 {total_peak_val:.1f} N）；"
            + "；".join(parts)
            + "。优先在控制中抬起/收回辅助轮避开垂直立面。"
        )
    else:
        summary = f"聚焦窗内未检出显著辅助轮立面水平倒推力（合计均值 {total_mean_val:.1f} N，峰值 {total_peak_val:.1f} N）。"

    return {
        "applicable": True,
        "detected": detected,
        "affected_wheel_ids": affected_ids,
        "total_mean_backward_push_N": total_mean_val,
        "total_peak_backward_push_N": total_peak_val,
        "weight_ratio": total_w_ratio,
        "peak_weight_ratio": total_peak_w_ratio,
        "by_id": by_id,
        "summary": summary,
    }


def _reconstruct_multipatch_vertical_loads(
    *,
    row: dict[str, float],
    ordered_wheels: list[dict[str, Any]],
    manifest: dict[str, Any],
    terrain: dict[str, Any],
    weight_N: float,
) -> dict[str, float] | None:
    """按 V13Planar.WheelTerrain 多接触片公式静态重构各轮真实总垂向支反力（解决单接触片观测掩盖下踏面支反力问题）。"""
    params = manifest.get("parameters") or {}
    faces = terrain["faces"]
    levels = terrain["levels"]
    n_f = len(faces)

    # 仅当清单完整包含各轮 contactK 时启用精确多接触片重构，合成测试未给 contactK 时回退到垂向静力平衡
    for w in ordered_wheels:
        k_val = _finite_float(params.get(f"{w['id']}_contactK"))
        if k_val is None or k_val <= 0.0:
            return None

    fz_by_wid: dict[str, float] = {}
    for w in ordered_wheels:
        wid = w["id"]
        rad = w["radius"]
        k = float(params[f"{wid}_contactK"])
        mu_raw = _finite_float(params.get(f"{wid}_frictionMu"))
        mu = 0.8 if mu_raw is None else max(0.0, mu_raw)
        ss = _finite_float(params.get(f"{wid}_slipScale")) or 0.02
        if ss <= 0.0:
            ss = 0.02
        wx = row[f"{wid}_x"]
        wz = row[f"{wid}_z"]
        vx = row.get(f"{wid}_vx", row.get("vx", 0.0))
        vz = row.get(f"{wid}_vz", 0.0)
        omega = row.get(f"{wid}_omegaCW", 0.0)

        fz_sum = 0.0
        # 1. 全部踏面片 (kind == 1)
        for i in range(n_f + 1):
            top = levels[i]
            gap = wz - top
            if not (0.0 <= gap < rad):
                continue
            if i > 0:
                down_prev = levels[i] < levels[i - 1]
                if down_prev:
                    if not (wx > faces[i - 1]):
                        continue
                else:
                    if not (wx >= faces[i - 1]):
                        continue
            if i < n_f:
                down_next = levels[i + 1] < levels[i]
                if down_next:
                    if not (wx <= faces[i]):
                        continue
                else:
                    if not (wx < faces[i]):
                        continue
            comp = rad - gap
            fz_sum += k * comp

        # 2. 全部立面片 (kind == 2) 与角点片 (kind == 3)
        for i, fx_pos in enumerate(faces):
            if levels[i + 1] > levels[i]:
                side = -1
            elif levels[i + 1] < levels[i]:
                side = 1
            else:
                side = 0
            if side == 0:
                continue
            low = min(levels[i], levels[i + 1])
            high = max(levels[i], levels[i + 1])

            # 立面 (kind == 2)
            gap_r = side * (wx - fx_pos)
            if 0.0 <= gap_r < rad and low <= wz < high:
                comp = rad - gap_r
                fn = k * comp
                nx = float(side)
                pvz = vz - (fx_pos - wx) * omega
                slip = -nx * pvz
                ft = -mu * fn * math.tanh(slip / ss)
                fz_sum += -nx * ft

            # 凸角点 (kind == 3)
            if side * (wx - fx_pos) > 0.0 and wz >= high:
                d2 = (wx - fx_pos) ** 2 + (wz - high) ** 2
                if 1e-18 < d2 < rad * rad:
                    gap_c = math.sqrt(d2)
                    comp = rad - gap_c
                    fn = k * comp
                    nx = (wx - fx_pos) / gap_c
                    nz = (wz - high) / gap_c
                    arm_x = fx_pos - wx
                    arm_z = high - wz
                    pvx = vx + arm_z * omega
                    pvz = vz - arm_x * omega
                    slip = nz * pvx - nx * pvz
                    ft = -mu * fn * math.tanh(slip / ss)
                    fz_sum += nz * fn - nx * ft

        fz_by_wid[wid] = max(0.0, fz_sum)

    total_fz = sum(fz_by_wid.values())
    if weight_N > 1e-6 and 0.75 * weight_N <= total_fz <= 1.25 * weight_N:
        return fz_by_wid
    return None


def _eval_mechanism_tip_world_poses(
    row: dict[str, float],
    mechanisms: list[dict[str, Any]],
    manifest: dict[str, Any],
) -> dict[str, tuple[float, float]]:
    """在单行轨迹时刻按拓扑顺序计算各活动机构末端在世界 2D 坐标系中的 (x, z) 位姿。"""
    if not mechanisms:
        return {}
    params = manifest.get("parameters") or {}
    mech_by_id = {m["id"]: m for m in mechanisms}
    topo_mechs: list[dict[str, Any]] = []
    visited: set[str] = set()

    def _visit(mid: str, stack: set[str]) -> None:
        if mid in visited or mid in stack or mid not in mech_by_id:
            return
        stack.add(mid)
        parent = mech_by_id[mid]["mount"]
        if parent in mech_by_id:
            _visit(parent, stack)
        stack.remove(mid)
        visited.add(mid)
        topo_mechs.append(mech_by_id[mid])

    for m in mechanisms:
        _visit(m["id"], set())

    frames: dict[str, tuple[float, float, float]] = {
        "chassis": (row["xBody"], row["zBody"], row["pitch"])
    }
    tips: dict[str, tuple[float, float]] = {}
    for m in topo_mechs:
        mid = m["id"]
        parent = m["mount"]
        if parent not in frames:
            continue
        px, pz, ptheta = frames[parent]
        dx = _finite_float(params.get(f"{mid}_dx")) or 0.0
        dz = _finite_float(params.get(f"{mid}_dz")) or 0.0
        base_x, base_z = _world_point(px, pz, ptheta, dx, dz)
        if m["type"] == "直线伸缩":
            ax = _finite_float(params.get(f"{mid}_axisX"))
            az = _finite_float(params.get(f"{mid}_axisZ"))
            ax = 1.0 if ax is None else ax
            az = 0.0 if az is None else az
            norm = math.hypot(ax, az)
            if norm > 1e-9:
                ax, az = ax / norm, az / norm
            s_val = row.get(f"{mid}_s", 0.0)
            tip_x, tip_z = _world_point(base_x, base_z, ptheta, s_val * ax, s_val * az)
            frames[mid] = (tip_x, tip_z, ptheta)
        else:
            arm_dx = _finite_float(params.get(f"{mid}_armDx")) or 0.0
            arm_dz = _finite_float(params.get(f"{mid}_armDz")) or 0.0
            phi_rad = math.radians(row.get(f"{mid}_phiDeg", 0.0))
            ctheta = ptheta + phi_rad
            tip_x, tip_z = _world_point(base_x, base_z, ctheta, arm_dx, arm_dz)
            frames[mid] = (tip_x, tip_z, ctheta)
        tips[mid] = (tip_x, tip_z)
    return tips


def _resolve_main_support_span_x(
    rows: list[dict[str, float]],
    row_end: dict[str, float],
    main_wheels: list[dict[str, Any]],
) -> tuple[str | None, str | None, float | None, float | None, float | None]:
    """在世界水平 x 坐标系中确定前后最外侧主轮有效垂向支撑横坐标及支撑跨度。"""
    frame_mains = [w for w in main_wheels if w["mount"] == "chassis"]
    pool = frame_mains if len(frame_mains) >= 2 else list(main_wheels)
    if len(pool) < 2:
        return None, None, None, None, None
    pool = sorted(pool, key=lambda w: (-mb_traj._body_frame_x0(w, rows[0]), w["_order"]))
    w_front = pool[0]
    w_rear = pool[-1]
    f_id, r_id = w_front["id"], w_rear["id"]

    def _support_x(wid: str) -> float:
        mode, fn, _fup, _nx, _nz, _ang = _classify_contact_at_row(row_end, wid)
        cx_col = f"{wid}_contactX"
        if mode == "tread_support" and fn > CONTACT_ACTIVE_FORCE_N and cx_col in row_end:
            return float(row_end[cx_col])
        return float(row_end[f"{wid}_x"])

    x_front = _support_x(f_id)
    x_rear = _support_x(r_id)
    span_x = x_front - x_rear
    if span_x <= 1e-4:
        return f_id, r_id, x_front, x_rear, None
    return f_id, r_id, x_front, x_rear, span_x


def _analyze_aux_lever_geometry(
    *,
    rows: list[dict[str, float]],
    row_end: dict[str, float],
    main_wheels: list[dict[str, Any]],
    aux_wheels: list[dict[str, Any]],
    mechanisms: list[dict[str, Any]],
    manifest: dict[str, Any],
) -> dict[str, Any]:
    """通用静力学杠杆判据：基于世界水平坐标计算 sign(x_aux_contact - x_front_support) 与
    dFz_rear / dFn_aux = (x_aux_contact - x_front_support) / (x_front_support - x_rear_support)。"""
    empty: dict[str, Any] = {
        "applicable": False,
        "front_main_id": None,
        "rear_main_id": None,
        "x_front_support_m": None,
        "x_rear_support_m": None,
        "support_span_x_m": None,
        "x_aux_contact_m": None,
        "aux_minus_front_x_m": None,
        "lever_sign": None,
        "dFz_rear_per_dFn_aux": None,
        "aux_contact_ahead_of_front_support": None,
        "lever_effect": None,
        "source_id": None,
        "endpoints": [],
    }
    if not mechanisms and not aux_wheels:
        return empty
    f_id, r_id, x_front, x_rear, span_x = _resolve_main_support_span_x(rows, row_end, main_wheels)
    if x_front is None or x_rear is None or span_x is None:
        return empty

    mech_ids = {m["id"] for m in mechanisms}
    parent_mech_ids = {m["mount"] for m in mechanisms if m["mount"] in mech_ids}
    aux_mounted_mechs: set[str] = set()
    endpoints: list[dict[str, Any]] = []

    def _make_ep(ep_id: str, kind: str, mount: str, x_aux: float) -> dict[str, Any]:
        dx_rel = x_aux - x_front
        coeff = dx_rel / span_x
        if dx_rel > 0.005:
            sign = 1
        elif dx_rel < -0.005:
            sign = -1
        else:
            sign = 0
        return {
            "id": ep_id,
            "kind": kind,
            "mount": mount,
            "x_aux_contact_m": x_aux,
            "aux_minus_front_x_m": dx_rel,
            "dFz_rear_per_dFn_aux": coeff,
            "lever_sign": sign,
        }

    # 1. 优先采纳挂载于活动机构上的辅助轮实际世界坐标（踏面接触用 contactX，其余取轮心 x）
    for aw in aux_wheels:
        if aw["mount"] in mech_ids:
            aux_mounted_mechs.add(aw["mount"])
            wid = aw["id"]
            mode, fn, _fup, _nx, _nz, _ang = _classify_contact_at_row(row_end, wid)
            cx_col = f"{wid}_contactX"
            x_aux = (
                float(row_end[cx_col])
                if (mode == "tread_support" and fn > CONTACT_ACTIVE_FORCE_N and cx_col in row_end)
                else float(row_end[f"{wid}_x"])
            )
            endpoints.append(_make_ep(wid, "auxiliary_wheel", aw["mount"], x_aux))

    # 2. 对无子机构且无辅助轮挂载的末端活动机构（如无轮支腿/配重摆臂），按正运动学计算末端世界 x
    leaf_mechs_without_aux = [
        m for m in mechanisms if m["id"] not in parent_mech_ids and m["id"] not in aux_mounted_mechs
    ]
    if leaf_mechs_without_aux:
        tips = _eval_mechanism_tip_world_poses(row_end, mechanisms, manifest)
        for m in leaf_mechs_without_aux:
            mid = m["id"]
            if mid in tips:
                endpoints.append(_make_ep(mid, "mechanism_tip", m["mount"], float(tips[mid][0])))

    # 3. 兜底：若无机构端但存在直装辅助轮，也计算其几何杠杆符号
    if not endpoints and aux_wheels:
        for aw in aux_wheels:
            wid = aw["id"]
            mode, fn, _fup, _nx, _nz, _ang = _classify_contact_at_row(row_end, wid)
            cx_col = f"{wid}_contactX"
            x_aux = (
                float(row_end[cx_col])
                if (mode == "tread_support" and fn > CONTACT_ACTIVE_FORCE_N and cx_col in row_end)
                else float(row_end[f"{wid}_x"])
            )
            endpoints.append(_make_ep(wid, "auxiliary_wheel", aw["mount"], x_aux))

    if not endpoints:
        return empty

    ahead = [e for e in endpoints if e["lever_sign"] > 0]
    behind = [e for e in endpoints if e["lever_sign"] < 0]
    if ahead and not behind:
        rep = max(ahead, key=lambda e: e["aux_minus_front_x_m"])
        lever_sign = 1
        lever_effect = "crowbar_increases_rear_load"
        aux_ahead = True
    elif behind and not ahead:
        rep = min(behind, key=lambda e: e["aux_minus_front_x_m"])
        lever_sign = -1
        lever_effect = "direct_shares_rear_load"
        aux_ahead = False
    elif ahead and behind:
        rep = min(behind, key=lambda e: e["aux_minus_front_x_m"])
        lever_sign = -1
        lever_effect = "mixed_ahead_and_behind"
        aux_ahead = False
    else:
        rep = endpoints[0]
        lever_sign = 0
        lever_effect = "neutral_at_front_support"
        aux_ahead = False

    return {
        "applicable": True,
        "front_main_id": f_id,
        "rear_main_id": r_id,
        "x_front_support_m": x_front,
        "x_rear_support_m": x_rear,
        "support_span_x_m": span_x,
        "x_aux_contact_m": rep["x_aux_contact_m"],
        "aux_minus_front_x_m": rep["aux_minus_front_x_m"],
        "lever_sign": lever_sign,
        "dFz_rear_per_dFn_aux": rep["dFz_rear_per_dFn_aux"],
        "aux_contact_ahead_of_front_support": aux_ahead,
        "lever_effect": lever_effect,
        "source_id": rep["id"],
        "endpoints": endpoints,
    }


def _analyze_quasi_static_climbing(
    *,
    rows: list[dict[str, float]],
    ordered_wheels: list[dict[str, Any]],
    main_wheels: list[dict[str, Any]],
    aux_wheels: list[dict[str, Any]] | None = None,
    mechanisms: list[dict[str, Any]] | None = None,
    manifest: dict[str, Any],
    terrain: dict[str, Any],
    stall_loc: dict[str, Any],
    wheel_bottlenecks: dict[str, Any],
    mech_diag: dict[str, Any],
    pitch_geom: dict[str, Any],
    aux_backward_push: dict[str, Any],
    focus_end: int,
    weight_N: float,
    task_completed: bool,
    stall_detected: bool,
) -> dict[str, Any]:
    """基于实测停滞位姿与锁定参数 (r, h, mu) 的零费用准静态越阶可行性核算（含活动机构防误杀、通用几何杠杆判据与质心前移量化门槛）。"""
    has_mechs = mech_diag["count"] > 0
    f_aux_drag = aux_backward_push["total_mean_backward_push_N"]
    aux_list = list(aux_wheels) if aux_wheels is not None else [
        w for w in ordered_wheels if w["id"] not in {mw["id"] for mw in main_wheels}
    ]
    mech_list = list(mechanisms) if mechanisms is not None else []
    empty_lever: dict[str, Any] = {
        "applicable": False,
        "front_main_id": None,
        "rear_main_id": None,
        "x_front_support_m": None,
        "x_rear_support_m": None,
        "support_span_x_m": None,
        "x_aux_contact_m": None,
        "aux_minus_front_x_m": None,
        "lever_sign": None,
        "dFz_rear_per_dFn_aux": None,
        "aux_contact_ahead_of_front_support": None,
        "lever_effect": None,
        "source_id": None,
        "endpoints": [],
    }

    def _not_applicable(reason: str) -> dict[str, Any]:
        return {
            "applicable": False,
            "has_active_mechanisms": has_mechs,
            "mechanism_protection_applied": False,
            "quasi_static_infeasible": False,
            "hard_early_stop_eligible": False,
            "severity": "none",
            "wheel_load_method": "none",
            "load_basis": "none",
            "load_basis_label": "不适用",
            "aux_backward_push_N": f_aux_drag,
            "blocked_main_wheel_ids": [],
            "primary_blocked_wheel_id": None,
            "combined_required_push_N": None,
            "combined_available_traction_N": None,
            "combined_net_margin_N": None,
            "required_com_forward_shift_mm": None,
            "required_com_horizontal_shift_mm": None,
            "aux_lever_analysis": dict(empty_lever),
            "by_wheel": {},
            "load_transfer_hint": None,
            "summary": f"准静态越阶可行性核算不适用（{reason}）。",
        }

    if task_completed:
        return _not_applicable("任务已完成")
    if not terrain["ascent_defs"]:
        return _not_applicable("非上升楼梯地形")

    wheels_stall = stall_loc["wheels_at_stall"]
    wb_by_id = wheel_bottlenecks["by_id"]

    blocked_mains: list[dict[str, Any]] = []
    for w in main_wheels:
        wid = w["id"]
        ws = wheels_stall.get(wid)
        wb = wb_by_id.get(wid)
        if not ws or not wb:
            continue
        if ws.get("next_face_type") != "ascent_riser":
            continue
        rise = ws.get("next_step_delta_m")
        if rise is None or rise <= 0.0:
            continue
        cmr = wb["focus_window"]["contact_mode_ratios"]
        riser_corner_ratio = (cmr.get("corner_wedge") or 0.0) + (cmr.get("riser_push") or 0.0)
        if ws.get("contact_mode") in ("corner_wedge", "riser_push") or riser_corner_ratio >= 0.30:
            blocked_mains.append(w)

    if not blocked_mains:
        return _not_applicable("聚焦窗内无卡在上升立面/棱角的主轮")

    blocked_ids = [w["id"] for w in blocked_mains]
    blocked_id_set = set(blocked_ids)
    row_end = rows[focus_end]

    # 确定各轮真实垂向载荷 W_wheel 及其精确统计口径（避免聚焦窗均值 vs 末态快照混淆）
    mp_loads = _reconstruct_multipatch_vertical_loads(
        row=row_end,
        ordered_wheels=ordered_wheels,
        manifest=manifest,
        terrain=terrain,
        weight_N=weight_N,
    )
    if mp_loads is not None:
        wheel_loads = mp_loads
        load_method = "multipatch_reconstruction"
        load_basis = "focus_end_snapshot"
        load_basis_label = "末态快照（多接触片重构）"
    else:
        obs_fup = {
            w["id"]: max(0.0, wb_by_id[w["id"]]["focus_window"]["mean_contact_up_N"] or 0.0)
            for w in ordered_wheels
        }
        sum_obs = sum(obs_fup.values())
        if weight_N > 1e-6 and sum_obs < 0.85 * weight_N:
            non_blocked_fup = sum(obs_fup[w["id"]] for w in ordered_wheels if w["id"] not in blocked_id_set)
            residual = max(0.0, weight_N - non_blocked_fup)
            blocked_fns = {
                wid: max(0.0, wb_by_id[wid]["focus_window"]["mean_contact_normal_N"] or 0.0)
                for wid in blocked_ids
            }
            sum_bfn = sum(blocked_fns.values())
            wheel_loads = dict(obs_fup)
            for wid in blocked_ids:
                share = (blocked_fns[wid] / sum_bfn) if sum_bfn > 1e-6 else (1.0 / len(blocked_ids))
                wheel_loads[wid] = max(obs_fup[wid], residual * share)
            load_method = "vertical_equilibrium_residual"
            load_basis = "focus_window_mean"
            load_basis_label = "聚焦窗均值（垂向静力残差）"
        else:
            wheel_loads = obs_fup
            load_method = "observed_contact_up"
            load_basis = "focus_window_mean"
            load_basis_label = "聚焦窗均值（观测垂向支反力）"

    # 前后主轮有效水平支撑跨度 & 通用辅助机构几何杠杆分析
    _f_id, _r_id, _x_front, _x_rear, support_span_x = _resolve_main_support_span_x(rows, row_end, main_wheels)
    pitch_rad_end = row_end["pitch"]
    pitch_deg_end = math.degrees(pitch_rad_end)
    cos_pitch_end = abs(math.cos(pitch_rad_end))
    aux_lever = (
        _analyze_aux_lever_geometry(
            rows=rows,
            row_end=row_end,
            main_wheels=main_wheels,
            aux_wheels=aux_list,
            mechanisms=mech_list,
            manifest=manifest,
        )
        if has_mechs
        else dict(empty_lever)
    )

    # 预计算每只非立面顶死驱动轮在实测接触法向下的最大可用水平牵引
    def _wheel_horiz_traction(ow: dict[str, Any]) -> float:
        owid = ow["id"]
        if not ow["driven"]:
            return 0.0
        owb = wb_by_id[owid]
        ows = wheels_stall[owid]
        wfw = owb["focus_window"]
        if (wfw.get("airborne_ratio") or 0.0) >= 0.50:
            return 0.0
        fn_m = wfw.get("mean_contact_normal_N") or 0.0
        if fn_m <= CONTACT_ACTIVE_FORCE_N:
            return 0.0
        if ows.get("contact_mode") == "riser_push":
            return 0.0
        _m_e, fn_e, _fup_e, nx_e, nz_e, _ang_e = _classify_contact_at_row(row_end, owid)
        if fn_e > CONTACT_ACTIVE_FORCE_N:
            nx_o, nz_o = nx_e, nz_e
        elif ows.get("contact_mode") == "tread_support":
            nx_o, nz_o = 0.0, 1.0
        else:
            return 0.0
        mu_o = max(0.0, owb["friction_mu"])
        t_max = mu_o * fn_m
        tlim_o = ow["torque_limit_Nm"]
        if tlim_o is not None and tlim_o > 0.0:
            t_max = min(t_max, tlim_o / ow["radius"])
        return max(0.0, t_max * nz_o + fn_m * nx_o)

    per_wheel_avail = {w["id"]: _wheel_horiz_traction(w) for w in ordered_wheels}

    by_wheel: dict[str, Any] = {}
    for bw in blocked_mains:
        bwid = bw["id"]
        ws = wheels_stall[bwid]
        wb = wb_by_id[bwid]
        rad = bw["radius"]
        h = float(ws["next_step_delta_m"])
        mu = max(0.0, float(wb["friction_mu"]))
        h_max_self = rad * (1.0 - 1.0 / math.sqrt(1.0 + mu * mu))
        exceeds_self = h > h_max_self + 1e-9
        wall_blocked = h >= rad - 1e-9

        _m_e, fn_e, _fup_e, nx_e, nz_e, _ang_e = _classify_contact_at_row(row_end, bwid)
        if fn_e > CONTACT_ACTIVE_FORCE_N and nx_e < -1e-6:
            alpha_meas_rad: float | None = math.atan2(-nx_e, max(0.0, nz_e))
            alpha_meas_deg: float | None = math.degrees(alpha_meas_rad)
        else:
            alpha_meas_rad = None
            alpha_meas_deg = None

        if not wall_blocked:
            cos_geom = min(1.0, max(-1.0, 1.0 - h / rad))
            alpha_geom_rad = math.acos(cos_geom)
            alpha_geom_deg = math.degrees(alpha_geom_rad)
            if (
                ws.get("contact_mode") == "corner_wedge"
                and alpha_meas_rad is not None
                and 0.0 < alpha_meas_rad <= alpha_geom_rad + math.radians(2.0)
            ):
                alpha_used_rad = alpha_meas_rad
            else:
                alpha_used_rad = alpha_geom_rad
        else:
            alpha_geom_rad = math.pi / 2.0
            alpha_geom_deg = 90.0
            alpha_used_rad = math.pi / 2.0

        alpha_used_deg = math.degrees(alpha_used_rad)
        w_load = wheel_loads[bwid]
        w_share = (w_load / weight_N) if weight_N > 1e-6 else 0.0
        denom = math.cos(alpha_used_rad) + mu * math.sin(alpha_used_rad)
        if denom > 1e-9:
            k_req: float | None = (math.sin(alpha_used_rad) - mu * math.cos(alpha_used_rad)) / denom
            p_req: float | None = max(0.0, k_req) * w_load
        else:
            k_req = None
            p_req = None

        assisting: dict[str, float] = {}
        f_avail = 0.0
        for ow in ordered_wheels:
            owid = ow["id"]
            if owid == bwid:
                continue
            val = per_wheel_avail[owid]
            if val > 0.0:
                assisting[owid] = val
                f_avail += val

        if p_req is not None:
            net_margin: float | None = f_avail - p_req - f_aux_drag
            net_margin_no_aux: float | None = f_avail - p_req
            feasible = (not wall_blocked) and (net_margin >= -1e-6)
        else:
            net_margin = None
            net_margin_no_aux = None
            feasible = False

        # 理想卸载所需的临界卡阶轮载荷比上限 f_w_max
        other_driven_pool = [ow for ow in main_wheels if ow["id"] != bwid and ow["driven"]]
        if not other_driven_pool:
            other_driven_pool = [ow for ow in ordered_wheels if ow["id"] != bwid and ow["driven"]]
        mu_other_val = (
            sum(max(0.0, wb_by_id[ow["id"]]["friction_mu"]) for ow in other_driven_pool) / len(other_driven_pool)
            if other_driven_pool
            else 0.0
        )
        if k_req is None:
            f_w_max: float | None = 0.0
        elif k_req <= 0.0:
            f_w_max = 1.0
        elif other_driven_pool:
            f_w_fric = (mu_other_val / (mu_other_val + k_req)) if mu_other_val > 1e-9 else 0.0
            t_caps = [
                ow["torque_limit_Nm"] / ow["radius"]
                for ow in other_driven_pool
                if ow["torque_limit_Nm"] is not None and ow["torque_limit_Nm"] > 0.0
            ]
            if len(t_caps) == len(other_driven_pool) and weight_N > 1e-6:
                f_w_torque = sum(t_caps) / (k_req * weight_N)
                f_w_max = min(1.0, f_w_fric, f_w_torque)
            else:
                f_w_max = min(1.0, f_w_fric)
        else:
            f_w_max = 0.0

        # 后部主轮准静态超载时，按静力矩平衡定量估算整车质心前移门槛（mm）及当前载荷比下参考主轮半径
        main_order_idx_w = next((i for i, w in enumerate(main_wheels) if w["id"] == bwid), 0)
        is_rear_w = len(main_wheels) >= 2 and main_order_idx_w >= len(main_wheels) // 2
        req_horiz_shift_mm: float | None = None
        req_com_shift_mm: float | None = None
        if (
            is_rear_w
            and (not wall_blocked)
            and f_w_max is not None
            and w_share > f_w_max + 1e-6
            and support_span_x is not None
            and support_span_x > 1e-4
        ):
            excess_share = w_share - f_w_max
            req_horiz_shift_mm = excess_share * support_span_x * 1000.0
            if cos_pitch_end > 0.1:
                req_com_shift_mm = req_horiz_shift_mm / cos_pitch_end
            elif pitch_geom.get("wheelbase_m") and pitch_geom["wheelbase_m"] > 1e-4:
                req_com_shift_mm = excess_share * float(pitch_geom["wheelbase_m"]) * 1000.0

        ref_min_radius_mm: float | None = None
        if (not wall_blocked) and 0.0 < w_share < 1.0 and mu > 1e-6 and mu_other_val > 1e-6:
            k_target = mu_other_val * (1.0 - w_share) / w_share
            alpha_max_rad = math.atan(mu) + math.atan(k_target)
            if 1e-6 < alpha_max_rad < (math.pi / 2.0 - 1e-3):
                denom_r = 1.0 - math.cos(alpha_max_rad)
                if denom_r > 1e-6:
                    cand_r_mm = (h / denom_r) * 1000.0
                    if cand_r_mm > rad * 1000.0 + 0.5:
                        ref_min_radius_mm = cand_r_mm

        by_wheel[bwid] = {
            "wheel_id": bwid,
            "name": bw["name"],
            "radius_m": rad,
            "step_rise_m": h,
            "friction_mu": mu,
            "h_max_self_m": h_max_self,
            "exceeds_self_climb_limit": exceeds_self,
            "wall_blocked": wall_blocked,
            "contact_angle_geom_deg": alpha_geom_deg,
            "contact_angle_measured_deg": alpha_meas_deg,
            "contact_angle_used_deg": alpha_used_deg,
            "wheel_load_N": w_load,
            "wheel_load_share": w_share,
            "load_basis": load_basis,
            "load_basis_label": load_basis_label,
            "support_span_x_m": support_span_x,
            "pitch_deg_at_check": pitch_deg_end,
            "required_push_coeff": k_req,
            "required_push_N": p_req,
            "available_traction_N": f_avail,
            "aux_backward_push_N": f_aux_drag,
            "net_traction_margin_N": net_margin,
            "net_traction_margin_without_aux_drag_N": net_margin_no_aux,
            "critical_load_share_max": f_w_max,
            "required_com_horizontal_shift_mm": req_horiz_shift_mm,
            "required_com_forward_shift_mm": req_com_shift_mm,
            "reference_min_radius_mm": ref_min_radius_mm,
            "quasi_static_feasible": feasible,
            "assisting_wheels": assisting,
        }

    # 主卡阶轮（取净余量最差者）及多轮同时卡阶汇总
    primary_wid = min(
        blocked_ids,
        key=lambda wid: (
            -math.inf
            if by_wheel[wid]["net_traction_margin_N"] is None
            else by_wheel[wid]["net_traction_margin_N"]
        ),
    )
    if all(by_wheel[wid]["required_push_N"] is not None for wid in blocked_ids):
        combined_req: float | None = sum(float(by_wheel[wid]["required_push_N"]) for wid in blocked_ids)
        combined_avail: float | None = sum(
            per_wheel_avail[w["id"]] for w in ordered_wheels if w["id"] not in blocked_id_set
        )
        combined_margin: float | None = combined_avail - combined_req - f_aux_drag
    else:
        combined_req = None
        combined_avail = None
        combined_margin = None

    deficit_tol = max(QUASI_STATIC_MARGIN_HARD_DEFICIT_N, 0.02 * weight_N)
    any_infeasible = any(not item["quasi_static_feasible"] for item in by_wheel.values()) or (
        combined_margin is not None and combined_margin < -QUASI_STATIC_MARGIN_HARD_DEFICIT_N
    )
    hard_deficit = any(
        item["wall_blocked"]
        or item["net_traction_margin_N"] is None
        or item["net_traction_margin_N"] < -deficit_tol
        for item in by_wheel.values()
    ) or (combined_margin is not None and combined_margin < -deficit_tol)

    real_lift_overdrive = (
        (not pitch_geom["terrain_locked_pitch"])
        and (pitch_geom["excess_over_terrain_pitch_deg"] >= PITCH_EXCESS_LIFT_THRESHOLD_DEG)
    )
    # 核心红线：带活动机构（mechanisms.count > 0）绝不因准静态余量为负自动触发第 0 轮早停
    hard_early_stop_eligible = bool(
        any_infeasible and hard_deficit and (not has_mechs) and stall_detected and (not real_lift_overdrive)
    )
    mech_protection = bool(any_infeasible and has_mechs)
    if not any_infeasible:
        severity = "none"
    elif has_mechs:
        severity = "medium"
    elif hard_early_stop_eligible:
        severity = "high"
    else:
        severity = "medium"

    # 载荷转移方向提示（基于通用几何符号 sign(x_aux_contact - x_front_support) 与量化质心前移门槛）
    prim = by_wheel[primary_wid]
    load_hint: str | None = None
    if any_infeasible or (
        prim["critical_load_share_max"] is not None and prim["wheel_load_share"] > prim["critical_load_share_max"]
    ):
        main_order_idx = next((i for i, w in enumerate(main_wheels) if w["id"] == primary_wid), 0)
        is_rear_blocked = len(main_wheels) >= 2 and main_order_idx >= len(main_wheels) // 2
        fw_max_txt = (
            f"{prim['critical_load_share_max']*100:.1f}%"
            if prim["critical_load_share_max"] is not None
            else "N/A"
        )
        if is_rear_blocked:
            shift_note = ""
            if prim["required_com_forward_shift_mm"] is not None:
                shift_note = (
                    f"，有效支撑水平跨度 {prim['support_span_x_m']*1000:.0f} mm、仰角 {prim['pitch_deg_at_check']:+.1f}°，"
                    f"估算至少需将整车质心沿车体纵向向前移约 {prim['required_com_forward_shift_mm']:.1f} mm"
                    f"（对应当前仰角水平前移约 {prim['required_com_horizontal_shift_mm']:.1f} mm）"
                )
            direction_txt = (
                f"需将整车载荷向车头前移以卸载后部卡阶主轮 {primary_wid}"
                f"（按{load_basis_label}承载比 {prim['wheel_load_share']*100:.1f}% > 临界上限 {fw_max_txt}{shift_note}）"
            )
            if has_mechs:
                if aux_lever["applicable"]:
                    dx_mm = aux_lever["aux_minus_front_x_m"] * 1000.0
                    coeff = aux_lever["dFz_rear_per_dFn_aux"]
                    src_id = aux_lever["source_id"]
                    if aux_lever["lever_effect"] == "crowbar_increases_rear_load":
                        direction_txt += (
                            f"；静力学杠杆判据显示活动机构有效接触端 {src_id} 位于前主轮支点前方"
                            f"（x_aux - x_front = {dx_mm:+.1f} mm > 0，dFz_rear/dFn_aux = {coeff:+.2f} > 0）："
                            f"在前主轮前方向下压地承托会产生抬车头撬棍力矩，反而加重后主轮载荷；"
                            f"若借助活动机构（{', '.join(mech_diag['ids'])}）卸载后轮，仅可通过悬空前伸质心配重（不向下顶地）前移整车质心，"
                            f"切勿在前主轮前方向下压地承托"
                        )
                    elif aux_lever["lever_effect"] == "direct_shares_rear_load":
                        direction_txt += (
                            f"；静力学杠杆判据显示活动机构有效接触端 {src_id} 位于前主轮支点后方"
                            f"（x_aux - x_front = {dx_mm:+.1f} mm < 0，dFz_rear/dFn_aux = {coeff:+.2f} < 0）："
                            f"可借助活动机构（{', '.join(mech_diag['ids'])}）向下承托地面，真正分担并卸载后主轮载荷"
                        )
                    elif aux_lever["lever_effect"] == "mixed_ahead_and_behind":
                        ahead_ids = [e["id"] for e in aux_lever["endpoints"] if e["lever_sign"] > 0]
                        behind_ids = [e["id"] for e in aux_lever["endpoints"] if e["lever_sign"] < 0]
                        direction_txt += (
                            f"；静力学杠杆判据显示：{', '.join(behind_ids)} 位于前主轮支点后方（dFz_rear/dFn_aux < 0），向下承托可直接分担后轮载荷；"
                            f"而 {', '.join(ahead_ids)} 位于前主轮支点前方（dFz_rear/dFn_aux > 0），仅可悬空前伸质心配重（不向下顶地），"
                            f"在前主轮前方向下压地承托会产生撬棍力矩加重后轮载荷"
                        )
                    else:
                        direction_txt += (
                            f"；静力学杠杆判据显示活动机构有效接触端 {src_id} 近似位于前主轮支点上方（dFz_rear/dFn_aux ≈ 0），"
                            f"向下压地无法卸载后轮，仅可通过悬空前伸质心配重（不向下顶地）前移整车质心"
                        )
                else:
                    direction_txt += f"，可借助活动机构（{', '.join(mech_diag['ids'])}）调整质量分布以卸载后轮"
        else:
            direction_txt = (
                f"需抬升或卸载前部卡阶主轮 {primary_wid}（{load_basis_label}承载比 {prim['wheel_load_share']*100:.1f}% vs 临界上限 {fw_max_txt}）"
            )
            if has_mechs:
                direction_txt += f"，可借助活动机构（{', '.join(mech_diag['ids'])}）抬升车头或调整重心"
        if aux_backward_push["detected"]:
            direction_txt += (
                f"；同时优先消除辅助轮（{', '.join(aux_backward_push['affected_wheel_ids'])}）"
                f"约 {f_aux_drag:.1f} N 的立面水平倒推力"
            )
        load_hint = direction_txt + "。"

    margin_txt = (
        f"{prim['net_traction_margin_N']:+.1f} N"
        if prim["net_traction_margin_N"] is not None
        else "无解（几何壁面且无摩擦）"
    )
    preq_txt = f"{prim['required_push_N']:.1f} N" if prim["required_push_N"] is not None else "∞"
    if not any_infeasible:
        summary = (
            f"准静态越阶核算：卡阶主轮 {primary_wid}（h={prim['step_rise_m']*1000:.1f}mm, r={prim['radius_m']*1000:.1f}mm, "
            f"h_max_self={prim['h_max_self_m']*1000:.1f}mm）所需推力 {preq_txt}，其余轮可用牵引 {prim['available_traction_N']:.1f} N，"
            f"净余量 {margin_txt}，当前位姿准静态可行。"
        )
    elif mech_protection:
        summary = (
            f"准静态越阶核算（带活动机构仅作定量参考，不触发早停）：主轮 {primary_wid} 在当前停滞位姿下"
            f"（h={prim['step_rise_m']*1000:.1f}mm > 自爬极限 {prim['h_max_self_m']*1000:.1f}mm，{load_basis_label}承载 {prim['wheel_load_N']:.1f}N / {prim['wheel_load_share']*100:.1f}%）"
            f"需外部推力 {preq_txt}，其余轮可用牵引 {prim['available_traction_N']:.1f} N、辅助轮倒推 {f_aux_drag:.1f} N，净余量 {margin_txt}；"
            f"因整车含活动机构（{', '.join(mech_diag['ids'])}），不自动早停，建议调整控制以转移载荷并消除辅助轮倒推。"
        )
    elif prim["wall_blocked"]:
        summary = (
            f"准静态越阶核算（纯固定轮几何立面硬阻挡）：主轮 {primary_wid} 轮半径 r={prim['radius_m']*1000:.1f}mm "
            f"<= 台阶高度 h={prim['step_rise_m']*1000:.1f}mm（自爬极限 {prim['h_max_self_m']*1000:.1f}mm），"
            f"轮心低于台阶上沿形成垂直壁面硬阻挡（α=90.0°），不存在准静态翻越几何路径且无活动机构可抬升，"
            "建议第 0 轮早停并增大轮径或加装活动机构。"
        )
    else:
        summary = (
            f"准静态越阶核算（纯固定轮高置信度硬瓶颈）：主轮 {primary_wid}（h={prim['step_rise_m']*1000:.1f}mm, r={prim['radius_m']*1000:.1f}mm, "
            f"自爬极限 {prim['h_max_self_m']*1000:.1f}mm）{load_basis_label}承载 {prim['wheel_load_N']:.1f}N（{prim['wheel_load_share']*100:.1f}%，临界上限 "
            f"{(prim['critical_load_share_max'] or 0.0)*100:.1f}%），需外部推力 {preq_txt}，其余轮最大可用牵引仅 {prim['available_traction_N']:.1f} N，"
            f"净余量 {margin_txt} 且无活动机构可转移重心，建议第 0 轮早停并复核几何/质心/摩擦。"
        )

    return {
        "applicable": True,
        "has_active_mechanisms": has_mechs,
        "mechanism_protection_applied": mech_protection,
        "quasi_static_infeasible": any_infeasible,
        "hard_early_stop_eligible": hard_early_stop_eligible,
        "severity": severity,
        "wheel_load_method": load_method,
        "load_basis": load_basis,
        "load_basis_label": load_basis_label,
        "aux_backward_push_N": f_aux_drag,
        "blocked_main_wheel_ids": blocked_ids,
        "primary_blocked_wheel_id": primary_wid,
        "combined_required_push_N": combined_req,
        "combined_available_traction_N": combined_avail,
        "combined_net_margin_N": combined_margin,
        "required_com_forward_shift_mm": prim["required_com_forward_shift_mm"],
        "required_com_horizontal_shift_mm": prim["required_com_horizontal_shift_mm"],
        "aux_lever_analysis": aux_lever,
        "by_wheel": by_wheel,
        "load_transfer_hint": load_hint,
        "summary": summary,
    }


def _analyze_time_window_truncation(
    *,
    rows: list[dict[str, float]],
    ordered_wheels: list[dict[str, Any]],
    terrain: dict[str, Any],
    manifest: dict[str, Any],
    task_completed: bool,
    stall_detected: bool,
    tip_over_occurred: bool,
) -> dict[str, Any]:
    """识别“未完成且未卡死、末段仍在沿目标前进方向推进（>0.02 m/s）”的观察窗减速截断场景。"""
    t_end = rows[-1]["time"]
    t_start = rows[0]["time"]
    tail_cutoff = t_end - TIME_WINDOW_TAIL_S

    if t_end - t_start <= TIME_WINDOW_TAIL_S + 1e-9:
        tail_start_idx = 0
    else:
        tail_start_idx = len(rows) - 1
        for i in range(len(rows) - 1, -1, -1):
            if rows[i]["time"] <= tail_cutoff + 1e-9:
                tail_start_idx = i
                break

    tail_start_t = rows[tail_start_idx]["time"]
    tail_dur = max(0.0, t_end - tail_start_t)
    if tail_dur > 1e-6:
        tail_mean_speed = (rows[-1]["xBody"] - rows[tail_start_idx]["xBody"]) / tail_dur
    else:
        tail_mean_speed = rows[-1].get("vx", 0.0)

    params = manifest.get("parameters") or {}
    target_exit_x: float | None = None
    if terrain["descent_defs"]:
        target_exit_x = _finite_float(params.get("downExitX"))
        if target_exit_x is None:
            target_exit_x = terrain["descent_defs"][-1]["face_x_m"]
    elif terrain["ascent_defs"]:
        target_exit_x = _finite_float(params.get("upExitX"))
        if target_exit_x is None:
            target_exit_x = terrain["ascent_defs"][-1]["face_x_m"]
    else:
        target_exit_x = _finite_float(params.get("targetX"))

    rearmost_edge_x = min(rows[-1][f"{w['id']}_x"] - w["radius"] for w in ordered_wheels)
    remaining_dist = max(0.0, target_exit_x - rearmost_edge_x) if target_exit_x is not None else None
    est_rem_time = (
        (remaining_dist / tail_mean_speed)
        if (remaining_dist is not None and tail_mean_speed > 1e-6)
        else None
    )

    detected = bool(
        (not task_completed)
        and (not stall_detected)
        and (not tip_over_occurred)
        and (tail_mean_speed > TIME_WINDOW_MIN_SPEED_MPS)
    )
    if detected:
        dist_txt = (
            f"，剩余目标距离约 {remaining_dist:.3f} m，按末段均速预计还需 {est_rem_time:.1f} s"
            if (remaining_dist is not None and est_rem_time is not None)
            else ""
        )
        summary = (
            f"观察窗减速截断：车辆未卡死停滞，末段 {tail_dur:.1f} s 仍以 {tail_mean_speed:.3f} m/s 沿前进方向推进"
            f"{dist_txt}；属可通过控制提速或调高减速阈值（如检查 PitchGuard 阈值是否低于楼梯几何仰角）改善的场景。"
        )
    else:
        summary = f"未触发观察窗减速截断（末段 {tail_dur:.1f} s 前进均速 {tail_mean_speed:.3f} m/s）。"

    return {
        "detected": detected,
        "tail_window_start_s": tail_start_t,
        "tail_window_end_s": t_end,
        "tail_window_duration_s": tail_dur,
        "tail_mean_speed_mps": tail_mean_speed,
        "speed_threshold_mps": TIME_WINDOW_MIN_SPEED_MPS,
        "target_exit_line_x_m": target_exit_x,
        "rearmost_wheel_edge_x_m": rearmost_edge_x,
        "remaining_distance_m": remaining_dist,
        "estimated_remaining_time_s": est_rem_time,
        "summary": summary,
    }


def _assess_hard_bottleneck(
    *,
    report: dict[str, Any],
    stall_loc: dict[str, Any],
    wheel_bottlenecks: dict[str, Any],
    mech_diag: dict[str, Any],
    geom_check: dict[str, Any],
    pitch_geom: dict[str, Any],
    aux_backward_push: dict[str, Any],
    quasi_static_check: dict[str, Any],
    time_window_truncation: dict[str, Any],
    stair_slope_deg: float | None,
    ordered_wheels: list[dict[str, Any]],
    main_ids: set[str],
    chatter_bounce_check: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """区分物理硬瓶颈、混合瓶颈与控制/姿态可修瓶颈，为后续闭环提供早停与修控依据。"""
    cred_status = report.get("credibility", {}).get("status")
    analysis_status = report.get("analysis_status")
    task_completed = bool(stall_loc["task_completed"])

    cb_check = chatter_bounce_check or {}
    chatter_indicator: dict[str, Any] | None = None
    if cb_check.get("chatter_bounce_detected"):
        chatter_indicator = {
            "code": "chatter_bounce_oscillation",
            "severity": "high",
            "summary": cb_check.get("summary") or "检出稳态高频离地弹跳或失载飞车。",
            "metrics": {
                "affected_wheel_ids": list(cb_check.get("affected_wheel_ids") or []),
                "max_flip_freq_hz": cb_check.get("max_flip_freq_hz", 0.0),
                "max_flips": cb_check.get("max_flips", 0),
                "max_rim_speed_p95_mps": cb_check.get("max_rim_speed_p95_mps", 0.0),
                "mean_abs_body_vx_mps": cb_check.get("mean_abs_body_vx_mps", 0.0),
            },
        }

    if analysis_status != "PASS" or cred_status != "通过":
        invalid_indicators: list[dict[str, Any]] = [
            {
                "code": "credibility_not_pass",
                "severity": "high",
                "summary": f"仿真判读状态为 {analysis_status} / 可信度 {cred_status}，不可据此做控制收敛优化。",
                "metrics": {"analysis_status": analysis_status, "credibility_status": cred_status},
            }
        ]
        if chatter_indicator is not None:
            invalid_indicators.append(chatter_indicator)
        return {
            "suspected_hard_bottleneck": False,
            "early_stop_recommended": True,
            "classification": "credibility_invalid",
            "confidence": "high",
            "indicators": invalid_indicators,
            "control_opportunities": [],
            "summary": "轨迹数值可信度未通过，应先解决数值或模型装配问题，不进入控制闭环迭代。",
        }

    if task_completed:
        completed_indicators: list[dict[str, Any]] = []
        if chatter_indicator is not None:
            completed_indicators.append(chatter_indicator)
        return {
            "suspected_hard_bottleneck": False,
            "early_stop_recommended": False,
            "classification": "completed",
            "confidence": "none",
            "indicators": completed_indicators,
            "control_opportunities": [],
            "summary": "车辆已按可信物理判据完成既定任务，无机械或控制硬瓶颈。",
        }

    indicators: list[dict[str, Any]] = []
    control_ops: list[dict[str, str]] = []
    seen_prims: set[str] = set()

    def _add_op(primitive: str, reason: str) -> None:
        if primitive not in seen_prims:
            seen_prims.add(primitive)
            control_ops.append({"primitive": primitive, "reason": reason})

    # 1. 倾覆硬事件
    if stall_loc["progress"]["tip_over_occurred"]:
        indicators.append({
            "code": "tip_over_occurred",
            "severity": "high",
            "summary": "仿真过程中发生 >= 90° 倾覆，需严格姿态保护或重新核查质心与轴距。",
            "metrics": {"max_abs_pitch_deg": stall_loc["peak_pitch_run"]["abs_pitch_deg"]},
        })
        _add_op("PitchGuard", "发生大俯仰失稳/倾覆，需引入俯仰角保护器限制仰角与行驶速率。")

    # 2. 轮径与阶高几何比检查（仅针对卡在上升立面的主轮）
    wheels_stall = stall_loc["wheels_at_stall"]
    wb_by_id = wheel_bottlenecks["by_id"]
    hard_geom_count = 0
    for wid in main_ids:
        ws = wheels_stall.get(wid)
        if not ws or ws.get("next_face_type") != "ascent_riser":
            continue
        rise = ws.get("next_step_delta_m")
        radius = ws.get("radius_m")
        if rise is not None and radius and radius > 0.0:
            ratio = rise / radius
            if ratio >= 1.25:
                hard_geom_count += 1
                indicators.append({
                    "code": "wheel_radius_much_smaller_than_step_rise",
                    "severity": "high",
                    "summary": f"主轮 {wid} 面对阶高/轮径比 = {ratio:.2f}（阶高 {rise*1000:.1f} mm，轮半径 {radius*1000:.1f} mm），远超单轮刚体直接爬越几何极限。",
                    "metrics": {"wheel_id": wid, "rise_m": rise, "radius_m": radius, "rise_over_radius": ratio},
                })
            elif ratio >= 1.0:
                indicators.append({
                    "code": "wheel_radius_below_step_rise",
                    "severity": "medium",
                    "summary": f"主轮 {wid} 面对阶高 >= 轮半径（比值 {ratio:.2f}），必须依赖辅助抬升或重心协同才能越阶。",
                    "metrics": {"wheel_id": wid, "rise_m": rise, "radius_m": radius, "rise_over_radius": ratio},
                })

    # 3. 主轮持续满扭矩饱和顶死 / 全体驱动轮摩擦饱和
    torque_sat_mains: list[str] = []
    underdriven_mains: list[str] = []
    slip_wheels: list[str] = []
    airborne_or_riser_aux: list[str] = []

    for w in ordered_wheels:
        wid = w["id"]
        wb = wb_by_id[wid]
        tag = wb["bottleneck_tag"]
        is_main = wid in main_ids
        if tag in ("torque_saturated_stall", "torque_and_friction_saturated"):
            if is_main:
                torque_sat_mains.append(wid)
                indicators.append({
                    "code": "main_wheel_torque_saturated",
                    "severity": "high",
                    "summary": wb["bottleneck_detail"],
                    "metrics": {
                        "wheel_id": wid,
                        "mean_utilization_focus": wb["focus_window"]["mean_utilization_ratio"],
                        "saturation_ratio_focus": wb["focus_window"]["saturation_ratio"],
                        "saturation_duration_run_s": wb["full_run"]["saturation_duration_s"],
                        "peak_contact_normal_N": wb["focus_window"]["peak_contact_normal_N"],
                    },
                })
        elif tag == "traction_slip_underloaded":
            slip_wheels.append(wid)
            indicators.append({
                "code": "wheel_traction_slip_underloaded",
                "severity": "medium",
                "summary": wb["bottleneck_detail"],
                "metrics": {
                    "wheel_id": wid,
                    "sliding_ratio_in_contact": wb["focus_window"]["slip"]["sliding_ratio_in_contact"],
                    "mean_contact_normal_N": wb["focus_window"]["mean_contact_normal_N"],
                    "load_share_ratio": wb["focus_window"]["load_share_ratio"],
                },
            })
            _add_op("TractionWheelDrive", f"轮组 {wid} 出现低载荷打滑空转，应按法向接触力与摩擦圆平滑限幅驱动扭矩。")
        elif tag == "underdriven_control_output" and is_main:
            underdriven_mains.append(wid)
        elif tag in ("airborne_no_support", "riser_blocked_no_lift"):
            airborne_or_riser_aux.append(wid)
            _add_op("ContactConfirm", f"轮组 {wid} 在停滞窗内呈 {wb['bottleneck_label']}，需用接触去抖确认器建立可靠支撑后再推进下一阶段。")

    driven_mains = [w["id"] for w in ordered_wheels if w["id"] in main_ids and w["driven"]]
    all_driven_mains_torque_sat = bool(driven_mains) and len(torque_sat_mains) == len(driven_mains)
    all_driven_mains_friction_sat = bool(driven_mains) and all(
        (wb_by_id[wid]["focus_window"]["slip"]["mean_friction_util_in_contact"] or 0.0) >= SLIP_FRICTION_UTIL_THRESHOLD
        and (wb_by_id[wid]["focus_window"]["slip"]["sliding_ratio_in_contact"] or 0.0) >= 0.50
        and (wb_by_id[wid]["focus_window"]["airborne_ratio"] or 0.0) < 0.5
        for wid in driven_mains
    )
    if all_driven_mains_friction_sat:
        indicators.append({
            "code": "all_driven_mains_friction_saturated",
            "severity": "high",
            "summary": "全部驱动主轮在停滞窗接触段均达摩擦极限（>=90% 摩擦圆利用率）仍无法前进，存在抓地力/坡度物理硬约束迹象。",
            "metrics": {
                "wheel_ids": driven_mains,
                "mean_friction_utils": {
                    wid: wb_by_id[wid]["focus_window"]["slip"]["mean_friction_util_in_contact"] for wid in driven_mains
                },
            },
        })

    # 4. 姿态-机构耦合检查（以接地/离地几何因果区分“真实离地过仰/翘头”与“楼梯几何锁死仰角”）
    peak_pitch_abs = stall_loc["peak_pitch_focus"]["abs_pitch_deg"]
    mech_near_limit_with_margin: list[str] = []
    mech_effort_saturated: list[str] = []
    mech_frozen: list[str] = []
    for mid, md in mech_diag["by_id"].items():
        pos = md.get("position") or {}
        eff = md.get("effort") or {}
        if "effort_saturated" in md["diagnostic_flags"]:
            mech_effort_saturated.append(mid)
            indicators.append({
                "code": "mechanism_effort_saturated",
                "severity": "medium",
                "summary": f"活动机构 {mid} 出力持续饱和（停滞窗饱和占比 {(eff.get('saturation_ratio_focus') or 0.0)*100:.1f}%）。",
                "metrics": {"mechanism_id": mid, "peak_utilization_run": eff.get("peak_utilization_run")},
            })
        if pos.get("near_limit") and (eff.get("peak_utilization_run") or 0.0) < 0.75:
            mech_near_limit_with_margin.append(mid)
        if "frozen_in_stall" in md["diagnostic_flags"]:
            mech_frozen.append(mid)

    real_lift_overdrive = (
        bool(pitch_geom["applicable"])
        and (not pitch_geom["terrain_locked_pitch"])
        and (pitch_geom["excess_over_terrain_pitch_deg"] >= PITCH_EXCESS_LIFT_THRESHOLD_DEG)
    )
    one_side_main_fully_airborne = False
    if pitch_geom["applicable"]:
        fg_r = pitch_geom["front_grounded_ratio_focus"]
        rg_r = pitch_geom["rear_grounded_ratio_focus"]
        at_end = pitch_geom.get("at_focus_end") or {}
        front_air_unload = (fg_r <= 0.50 and rg_r > 0.50) or (
            (not at_end.get("front_grounded", True))
            and at_end.get("rear_grounded", False)
            and (at_end.get("front_contact_normal_N", 0.0) <= CONTACT_ACTIVE_FORCE_N)
            and (at_end.get("front_clearance_m", 0.0) > GROUNDED_CLEARANCE_TOL_M)
        )
        rear_air_unload = (rg_r <= 0.50 and fg_r > 0.50) or (
            (not at_end.get("rear_grounded", True))
            and at_end.get("front_grounded", False)
            and (at_end.get("rear_contact_normal_N", 0.0) <= CONTACT_ACTIVE_FORCE_N)
            and (at_end.get("rear_clearance_m", 0.0) > GROUNDED_CLEARANCE_TOL_M)
        )
        one_side_main_fully_airborne = front_air_unload or rear_air_unload

    mech_limit_airborne_unload = bool(mech_near_limit_with_margin) and one_side_main_fully_airborne
    control_pitch_coupling = real_lift_overdrive or mech_limit_airborne_unload
    pg_floor = pitch_geom["recommended_pitch_guard_floor_deg"]

    if control_pitch_coupling:
        _add_op(
            "PitchGuard",
            (
                f"检出真实主轮离地过仰 {pitch_geom['excess_over_terrain_pitch_deg']:.2f}°（{pitch_geom['lifted_side']} 侧悬空 "
                f"{pitch_geom['lift_clearance_m']*1000:.1f} mm），需引入俯仰角保护器抑制翘头；"
                f"注意将 PitchGuard 软/硬阈值设在 >= {pg_floor:.1f}° 以高于楼梯几何仰角。"
            ),
        )
        indicators.append({
            "code": "pitch_actuator_overdrive_coupling",
            "severity": "medium",
            "summary": (
                f"检出真实离地过仰/翘头耦合：离地过仰角 {pitch_geom['excess_over_terrain_pitch_deg']:.2f}°"
                f"（{pitch_geom['lifted_side']} 侧悬空 {pitch_geom['lift_clearance_m']*1000:.1f} mm，峰值俯仰 {peak_pitch_abs:.2f}°）"
                + (
                    f"，同时活动机构 {', '.join(mech_near_limit_with_margin)} 逼近行程极限且引发单侧主轮悬空卸载"
                    if mech_near_limit_with_margin
                    else ""
                )
                + f"；优先通过控制律与 PitchGuard（阈值 >= {pg_floor:.1f}°）修正。"
            ),
            "metrics": {
                "peak_abs_pitch_deg": peak_pitch_abs,
                "stair_slope_deg": stair_slope_deg,
                "terrain_locked_pitch": pitch_geom["terrain_locked_pitch"],
                "lifted_side": pitch_geom["lifted_side"],
                "lift_clearance_m": pitch_geom["lift_clearance_m"],
                "excess_over_terrain_pitch_deg": pitch_geom["excess_over_terrain_pitch_deg"],
                "recommended_pitch_guard_floor_deg": pg_floor,
                "mechanisms_near_limit": mech_near_limit_with_margin,
            },
        })
        if mech_diag["count"] > 0:
            _add_op("SequentialStageLatch", "活动机构逼近行程极限或引发主轮离地后未有序回收/切换，应以阶段锁存器协调多轮越阶时序。")
            _add_op("RateLimitedRamp", "活动机构指令切换应采用速率受限平滑斜坡，防止过冲顶翘车身或冲击限位。")

    # 4b. 辅助轮上升立面水平向后倒推力诊断
    if aux_backward_push["detected"]:
        indicators.append({
            "code": "aux_wheel_riser_backward_push",
            "severity": "high" if aux_backward_push["weight_ratio"] >= 0.05 else "medium",
            "summary": aux_backward_push["summary"],
            "metrics": {
                "affected_wheel_ids": aux_backward_push["affected_wheel_ids"],
                "total_mean_backward_push_N": aux_backward_push["total_mean_backward_push_N"],
                "total_peak_backward_push_N": aux_backward_push["total_peak_backward_push_N"],
                "weight_ratio": aux_backward_push["weight_ratio"],
            },
        })
        if mech_diag["count"] > 0:
            _add_op(
                "SequentialStageLatch",
                (
                    f"辅助轮（{', '.join(aux_backward_push['affected_wheel_ids'])}）顶在上升立面产生均值 "
                    f"{aux_backward_push['total_mean_backward_push_N']:.1f} N（占车重 {aux_backward_push['weight_ratio']*100:.1f}%）"
                    f"向后倒推力，需以阶段锁存器在接触立面前及时抬升/收回辅助轮。"
                ),
            )
            _add_op("RateLimitedRamp", "使用速率受限斜坡平滑抬升或收回辅助轮对应机构，避免水平顶死垂直立面。")
        _add_op("ContactConfirm", "辅助轮接触立面与踏面需经接触确认区分，避免水平立面反力误触发下一阶段。")

    # 4c. 实测姿态准静态越阶可行性核算（含活动机构防误杀）
    if quasi_static_check["applicable"] and quasi_static_check["quasi_static_infeasible"]:
        prim_wid = quasi_static_check["primary_blocked_wheel_id"]
        prim_qs = quasi_static_check["by_wheel"][prim_wid]
        indicators.append({
            "code": "quasi_static_infeasible",
            "severity": quasi_static_check["severity"],
            "summary": quasi_static_check["summary"],
            "metrics": {
                "primary_blocked_wheel_id": prim_wid,
                "has_active_mechanisms": quasi_static_check["has_active_mechanisms"],
                "mechanism_protection_applied": quasi_static_check["mechanism_protection_applied"],
                "hard_early_stop_eligible": quasi_static_check["hard_early_stop_eligible"],
                "step_rise_m": prim_qs["step_rise_m"],
                "radius_m": prim_qs["radius_m"],
                "h_max_self_m": prim_qs["h_max_self_m"],
                "wheel_load_N": prim_qs["wheel_load_N"],
                "wheel_load_share": prim_qs["wheel_load_share"],
                "critical_load_share_max": prim_qs["critical_load_share_max"],
                "required_push_N": prim_qs["required_push_N"],
                "available_traction_N": prim_qs["available_traction_N"],
                "aux_backward_push_N": prim_qs["aux_backward_push_N"],
                "net_traction_margin_N": prim_qs["net_traction_margin_N"],
            },
        })

    # 4d. 观察窗减速截断识别
    if time_window_truncation["detected"]:
        indicators.append({
            "code": "time_window_truncated",
            "severity": "low",
            "summary": time_window_truncation["summary"],
            "metrics": {
                "tail_mean_speed_mps": time_window_truncation["tail_mean_speed_mps"],
                "remaining_distance_m": time_window_truncation["remaining_distance_m"],
                "estimated_remaining_time_s": time_window_truncation["estimated_remaining_time_s"],
                "recommended_pitch_guard_floor_deg": pg_floor,
            },
        })
        _add_op(
            "RateLimitedRamp",
            (
                f"车辆未卡死且末段仍在以 {time_window_truncation['tail_mean_speed_mps']:.3f} m/s 前进，"
                f"可适当提高巡航/越阶速率目标并核查 PitchGuard 阈值是否不低于 {pg_floor:.1f}° 以免几何仰角误减速。"
            ),
        )

    # 4e. 稳态高频离地弹跳 / 失载飞车检测
    if chatter_indicator is not None:
        indicators.append(chatter_indicator)
        if cb_check.get("tuning_hint"):
            _add_op("TractionWheelDrive", cb_check["tuning_hint"])

    if mech_diag["count"] > 0 and (airborne_or_riser_aux or mech_frozen):
        _add_op("SequentialStageLatch", "多轮/活动机构在停滞期间未完成相位衔接，建议使用通用阶段锁存器按物理条件有序推进。")
        _add_op("RateLimitedRamp", "使用速率受限斜坡平滑过渡摆臂/伸缩参考位姿。")

    # 5. 纯几何 2D 连杆/底盘穿阶净距告警
    if geom_check["any_intrusion_detected"]:
        indicators.append({
            "code": "post_hoc_geometry_clearance_intrusion",
            "severity": "high",
            "summary": (
                f"纯几何 2D 后验净距检查发现底盘/连杆中心线最小净距 {geom_check['min_overall_clearance_m']*1000:.1f} mm (< -5 mm)，"
                f"存在结构与台阶角点干涉风险。"
            ),
            "metrics": {"min_overall_clearance_m": geom_check["min_overall_clearance_m"]},
        })

    # 6. 综合分类与早停建议
    has_unbalanced_load = bool(torque_sat_mains) and (
        bool(underdriven_mains)
        or bool(slip_wheels)
        or control_pitch_coupling
        or aux_backward_push["detected"]
    )
    has_mechs = mech_diag["count"] > 0

    if time_window_truncation["detected"] and not geom_check["any_intrusion_detected"]:
        classification = "control_fixable_likely"
        suspected_hard = False
        confidence = "low"
        early_stop = False
        summary = (
            f"观察窗减速截断（可通过控制提速/调阈值改善，非停滞卡死）：末段 {time_window_truncation['tail_window_duration_s']:.1f} s "
            f"平均前进速度 {time_window_truncation['tail_mean_speed_mps']:.3f} m/s"
            + (
                f"，剩余距离 {time_window_truncation['remaining_distance_m']:.3f} m（预计还需约 {time_window_truncation['estimated_remaining_time_s']:.1f} s）"
                if (
                    time_window_truncation["remaining_distance_m"] is not None
                    and time_window_truncation["estimated_remaining_time_s"] is not None
                )
                else ""
            )
            + f"；建议优先提高行驶速率或核查 PitchGuard 阈值（不低于 {pg_floor:.1f}°）以防地形仰角误减速。"
        )
    elif (
        (all_driven_mains_torque_sat and not control_pitch_coupling and not underdriven_mains and not aux_backward_push["detected"])
        or (hard_geom_count > 0 and bool(torque_sat_mains) and not control_pitch_coupling and not has_mechs)
        or (
            all_driven_mains_friction_sat
            and not control_pitch_coupling
            and not mech_near_limit_with_margin
            and not underdriven_mains
            and not has_mechs
        )
        or quasi_static_check["hard_early_stop_eligible"]
    ):
        classification = "likely_mechanical_bottleneck"
        suspected_hard = True
        confidence = "high"
        early_stop = True
        if quasi_static_check["hard_early_stop_eligible"]:
            summary = (
                "高置信度物理/机械硬瓶颈（纯固定轮准静态越阶无解）："
                + quasi_static_check["summary"]
            )
        else:
            summary = (
                "高置信度疑似物理/机械硬瓶颈：所有驱动主轮均已触及扭矩或摩擦极限（或轮径显著小于阶高），且未发现明显的姿态过压或未用控制裕量；"
                "建议复核轮径、驱动额定扭矩、质心位置或摩擦条件，而非仅调控制律。"
            )
    elif bool(torque_sat_mains) and has_unbalanced_load:
        classification = "mixed_control_and_mechanics"
        suspected_hard = True
        confidence = "medium"
        early_stop = False
        notes: list[str] = []
        if control_pitch_coupling:
            notes.append(f"真实离地过仰 {pitch_geom['excess_over_terrain_pitch_deg']:.2f}°（{pitch_geom['lifted_side']} 侧悬空）")
        elif pitch_geom["applicable"] and pitch_geom["terrain_locked_pitch"]:
            notes.append(f"当前俯仰角 {stall_loc['pose_at_end']['pitch_deg']:+.2f}° 为双主轮接地锁死的楼梯几何仰角（非顶翘）")
        if aux_backward_push["detected"]:
            notes.append(
                f"辅助轮（{', '.join(aux_backward_push['affected_wheel_ids'])}）存在均值 "
                f"{aux_backward_push['total_mean_backward_push_N']:.1f} N（占车重 {aux_backward_push['weight_ratio']*100:.1f}%）立面倒推力"
            )
        if quasi_static_check["mechanism_protection_applied"]:
            notes.append("当前停滞姿态准静态余量为负但整车带活动机构可转移载荷，按防误杀红线不早停")
        detail_txt = "；".join(notes) if notes else "其余轮组/机构仍具显著出力或载荷重分配裕量"
        summary = (
            f"混合瓶颈（局部满扭矩顶死 + 可控载荷/辅助轮干涉耦合）：主轮 {', '.join(torque_sat_mains)} 出现真实持续满扭矩饱和，"
            f"{detail_txt}；建议优先通过控制律修订消除辅助轮立面倒推力并优化载荷前移协同，若修正后仍停滞再判物理改型。"
        )
    elif (
        bool(torque_sat_mains)
        or geom_check["any_intrusion_detected"]
        or all_driven_mains_friction_sat
        or quasi_static_check["quasi_static_infeasible"]
    ):
        classification = "mixed_control_and_mechanics"
        suspected_hard = True
        confidence = "medium"
        early_stop = False
        if quasi_static_check["mechanism_protection_applied"]:
            summary = (
                f"混合瓶颈（带活动机构防误杀保护，不触发第 0 轮早停）：{quasi_static_check['summary']}"
            )
        else:
            summary = "检出主轮满扭矩/摩擦饱和、准静态临界或底盘/连杆净距穿阶迹象，但仍存在控制与机构协同改进空间；建议在下一轮控制修订中重点监控对应指标。"
    else:
        classification = "control_fixable_likely"
        suspected_hard = False
        confidence = "low"
        early_stop = False
        summary = (
            "未检出硬件扭矩/几何硬顶死，主要表现为驱动未满载、轮地打滑、辅助轮未建立支撑或机构相位未协同；"
            "优先通过控制律修订与通用控制原语组合解决。"
        )

    return {
        "suspected_hard_bottleneck": suspected_hard,
        "early_stop_recommended": early_stop,
        "classification": classification,
        "confidence": confidence,
        "indicators": indicators,
        "control_opportunities": control_ops,
        "summary": summary,
    }


def diagnose_multibody(
    rows: list[dict[str, float]],
    manifest: dict[str, Any],
    report: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """对 V13MultiBody 轨迹执行确定性定量力学诊断（只读，不改动原判读结构）。"""
    if not rows:
        raise ValueError("力学诊断输入轨迹为空。")
    if report is None:
        report = mb_traj.interpret_multibody(rows, manifest)

    terrain = mb_traj._extract_terrain(manifest)
    ordered_wheels, main_wheels, aux_wheels, _main_rule, mechanisms = mb_traj._extract_wheels_and_mechanisms(
        manifest, rows
    )
    main_ids = {w["id"] for w in main_wheels}
    total_mass_kg, gravity = _estimate_total_vehicle_mass(manifest, ordered_wheels, mechanisms)
    weight_N = total_mass_kg * gravity
    stair_slope_deg = _compute_stair_slope_deg(terrain)

    task_info = report.get("task", {})
    conclusion = str(task_info.get("conclusion") or "")
    task_completed = conclusion in ("完成", "平地运行完成")
    tip_over_occurred = bool(task_info.get("tip_over_occurred", False))

    # 1. 卡阶定位与聚焦窗确定（跳过已克服的过渡短停）
    term_exact = _detect_terminal_stall(rows, STALL_EXACT_RANGE_M)
    term_osc = _detect_terminal_stall(rows, STALL_OSCILLATORY_RANGE_M)
    all_stalls = _detect_all_stalls(rows)
    first_stall = dict(all_stalls[0]) if all_stalls else {"detected": False}

    stall_detected, focus_start, focus_end, focus_mode, transient_stalls_skipped = _select_stall_focus_window(
        rows,
        all_stalls,
        term_osc,
        task_completed=task_completed,
        tip_over_occurred=tip_over_occurred,
    )

    # 观察窗减速截断识别
    time_window_truncation = _analyze_time_window_truncation(
        rows=rows,
        ordered_wheels=ordered_wheels,
        terrain=terrain,
        manifest=manifest,
        task_completed=task_completed,
        stall_detected=stall_detected,
        tip_over_occurred=tip_over_occurred,
    )

    # 俯仰角峰值（全程 & 聚焦窗）
    def _pitch_peak(i0: int, i1: int) -> tuple[dict[str, Any], int]:
        best_i = i0
        best_abs = abs(rows[i0]["pitch"])
        for i in range(i0 + 1, i1 + 1):
            ap = abs(rows[i]["pitch"])
            if ap > best_abs:
                best_abs = ap
                best_i = i
        p_rad = rows[best_i]["pitch"]
        return {
            "time_s": rows[best_i]["time"],
            "pitch_rad": p_rad,
            "pitch_deg": math.degrees(p_rad),
            "abs_pitch_deg": math.degrees(best_abs),
            "direction": "nose_up" if p_rad >= 0.0 else "nose_down",
        }, best_i

    peak_pitch_run, _ = _pitch_peak(0, len(rows) - 1)
    peak_pitch_focus, peak_pitch_focus_idx = _pitch_peak(focus_start, focus_end)

    wheels_report_by_id = report.get("wheels", {}).get("by_id", {})
    wheels_at_onset = {
        w["id"]: _wheel_stall_geometry(
            rows[focus_start],
            w,
            "main" if w["id"] in main_ids else "auxiliary",
            terrain,
            wheels_report_by_id.get(w["id"], {}),
        )
        for w in ordered_wheels
    }
    wheels_at_end = {
        w["id"]: _wheel_stall_geometry(
            rows[focus_end],
            w,
            "main" if w["id"] in main_ids else "auxiliary",
            terrain,
            wheels_report_by_id.get(w["id"], {}),
        )
        for w in ordered_wheels
    }

    stall_loc = {
        "task_completed": task_completed,
        "stall_detected": stall_detected,
        "transient_stalls_skipped": transient_stalls_skipped,
        "time_window_truncated": time_window_truncation["detected"],
        "time_window_truncation": time_window_truncation,
        "first_stall": first_stall,
        "terminal_stall": {
            "detected": term_osc["detected"],
            "exact_0p005m_detected": term_exact["detected"],
            "exact_0p005m_duration_s": term_exact["duration_s"],
            "oscillatory_0p02m_duration_s": term_osc["duration_s"],
            "start_s": term_osc["start_s"],
            "end_s": term_osc["end_s"],
            "x_range_m": term_osc["x_range_m"],
        },
        "focus_window": {
            "mode": focus_mode,
            "start_s": rows[focus_start]["time"],
            "end_s": rows[focus_end]["time"],
            "duration_s": max(0.0, rows[focus_end]["time"] - rows[focus_start]["time"]),
            "start_index": focus_start,
            "end_index": focus_end,
        },
        "pose_at_onset": _pose_dict(rows[focus_start]),
        "pose_at_end": _pose_dict(rows[focus_end]),
        "peak_pitch_run": peak_pitch_run,
        "peak_pitch_focus": peak_pitch_focus,
        "progress": {
            "ascent_passed": task_info.get("ascent_passed_steps", 0),
            "ascent_total": task_info.get("ascent_total_steps", 0),
            "descent_passed": task_info.get("descent_passed_steps", 0),
            "descent_total": task_info.get("descent_total_steps", 0),
            "tip_over_occurred": tip_over_occurred,
        },
        "wheels_at_stall": wheels_at_end,
        "wheels_at_onset": wheels_at_onset,
    }

    # 1b. 接地/离地俯仰角几何因果（pitch_geometry）
    pitch_geom = _analyze_pitch_geometry(
        rows=rows,
        main_wheels=main_wheels,
        terrain=terrain,
        focus_start=focus_start,
        focus_end=focus_end,
        peak_pitch_focus_idx=peak_pitch_focus_idx,
        stair_slope_deg=stair_slope_deg,
    )

    # 2. 轮组受力瓶颈 + 稳态高频离地弹跳/失载飞车检测 + 辅助轮立面倒推力
    wheel_bottlenecks = _analyze_wheel_bottlenecks(
        rows=rows,
        ordered_wheels=ordered_wheels,
        main_ids=main_ids,
        manifest=manifest,
        report=report,
        focus_start=focus_start,
        focus_end=focus_end,
        weight_N=weight_N,
        stall_detected=stall_detected,
    )
    chatter_bounce_check = _analyze_chatter_bounce(rows, focus_start, focus_end, ordered_wheels)
    for wid, wb in wheel_bottlenecks["by_id"].items():
        pw = chatter_bounce_check["per_wheel"].get(wid) or {}
        wb["fn_zero_flips"] = int(pw.get("fn_zero_flips", 0))
        wb["fn_flip_freq_hz"] = float(pw.get("fn_flip_freq_hz", 0.0))
        wb["rim_speed_p95_mps"] = float(pw.get("rim_speed_p95_mps", 0.0))
        wb["rim_speed_peak_mps"] = float(pw.get("rim_speed_peak_mps", 0.0))
        wb["slip_p95_mps"] = float(pw.get("slip_p95_mps", 0.0))
        wb["slip_peak_mps"] = float(pw.get("slip_peak_mps", 0.0))
        wb["contact_chatter"] = bool(pw.get("contact_chatter", False))
        wb["wheel_spinaway"] = bool(pw.get("wheel_spinaway", False))
    aux_backward_push = _analyze_aux_wheel_riser_backward_push(
        rows=rows,
        aux_wheels=aux_wheels,
        terrain=terrain,
        focus_start=focus_start,
        focus_end=focus_end,
        weight_N=weight_N,
        stall_loc=stall_loc,
    )

    # 3. 活动机构诊断
    mech_diag = _analyze_mechanisms(
        rows=rows,
        mechanisms=mechanisms,
        manifest=manifest,
        report=report,
        focus_start=focus_start,
        focus_end=focus_end,
        stall_detected=stall_detected,
    )

    # 4. 纯几何离线底盘/摆臂穿阶净距后验检查
    geom_check = _post_hoc_geometry_clearance_check(
        rows=rows,
        ordered_wheels=ordered_wheels,
        mechanisms=mechanisms,
        manifest=manifest,
        terrain=terrain,
        focus_start=focus_start,
        focus_end=focus_end,
    )

    # 4b. 实测姿态准静态越阶可行性核算
    quasi_static_check = _analyze_quasi_static_climbing(
        rows=rows,
        ordered_wheels=ordered_wheels,
        main_wheels=main_wheels,
        aux_wheels=aux_wheels,
        mechanisms=mechanisms,
        manifest=manifest,
        terrain=terrain,
        stall_loc=stall_loc,
        wheel_bottlenecks=wheel_bottlenecks,
        mech_diag=mech_diag,
        pitch_geom=pitch_geom,
        aux_backward_push=aux_backward_push,
        focus_end=focus_end,
        weight_N=weight_N,
        task_completed=task_completed,
        stall_detected=stall_detected,
    )

    # 5. 机械硬瓶颈初判
    hard_assessment = _assess_hard_bottleneck(
        report=report,
        stall_loc=stall_loc,
        wheel_bottlenecks=wheel_bottlenecks,
        mech_diag=mech_diag,
        geom_check=geom_check,
        pitch_geom=pitch_geom,
        aux_backward_push=aux_backward_push,
        quasi_static_check=quasi_static_check,
        time_window_truncation=time_window_truncation,
        stair_slope_deg=stair_slope_deg,
        ordered_wheels=ordered_wheels,
        main_ids=main_ids,
        chatter_bounce_check=chatter_bounce_check,
    )

    result = {
        "schema_version": DIAGNOSTIC_SCHEMA_VERSION,
        "analysis_status": report.get("analysis_status"),
        "credibility_status": report.get("credibility", {}).get("status"),
        "terrain_type": terrain["terrain_type"],
        "task_conclusion": conclusion,
        "task_completed": task_completed,
        "time_window_truncated": time_window_truncation["detected"],
        "chatter_bounce_detected": bool(chatter_bounce_check["chatter_bounce_detected"]),
        "vehicle_summary": {
            "total_mass_kg": total_mass_kg,
            "weight_N": weight_N,
            "gravity_m_s2": gravity,
            "wheel_count": len(ordered_wheels),
            "main_wheel_ids": [w["id"] for w in main_wheels],
            "auxiliary_wheel_ids": [w["id"] for w in aux_wheels],
            "mechanism_ids": [m["id"] for m in mechanisms],
            "stair_slope_deg": stair_slope_deg,
        },
        "stall_localization": stall_loc,
        "pitch_geometry": pitch_geom,
        "wheel_force_bottlenecks": wheel_bottlenecks,
        "chatter_bounce_check": chatter_bounce_check,
        "aux_wheel_riser_backward_push": aux_backward_push,
        "mechanism_diagnostics": mech_diag,
        "geometry_clearance_check": geom_check,
        "quasi_static_climbing_check": quasi_static_check,
        "hard_bottleneck_assessment": hard_assessment,
    }
    mb_traj._assert_all_finite(result, "mechanics_diagnostics")
    return result


def diagnose_saved_run(
    csv_path: str | Path,
    manifest_path: str | Path,
    report_path: str | Path | None = None,
) -> dict[str, Any]:
    """只读加载已保存的 CSV、manifest.json 与可选 trajectory-*.json 并执行力学诊断。"""
    csv_p = Path(csv_path)
    manifest = json.loads(Path(manifest_path).read_bytes())
    report = json.loads(Path(report_path).read_bytes()) if report_path is not None else None

    rows: list[dict[str, float]] = []
    with csv_p.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        if not reader.fieldnames:
            raise ValueError(f"轨迹 CSV 表头为空：{csv_p}")
        for raw in reader:
            rec: dict[str, float] = {}
            for key, val in raw.items():
                if key is None:
                    continue
                fval = float(val)
                if not math.isfinite(fval):
                    raise ValueError(f"轨迹 CSV 含非有限值：{key}={val!r}")
                rec[key.strip().strip('"')] = fval
            rows.append(rec)
    return diagnose_multibody(rows, manifest, report=report)


def compact_feedback_payload(diag: dict[str, Any]) -> dict[str, Any]:
    """生成面向有限轮控制闭环（喂给模型）的精简高信号 JSON 摘要。"""
    sl = diag["stall_localization"]
    fw = sl["focus_window"]
    hb = diag["hard_bottleneck_assessment"]
    pg = diag["pitch_geometry"]
    abp = diag["aux_wheel_riser_backward_push"]
    qsc = diag["quasi_static_climbing_check"]
    twt = sl["time_window_truncation"]
    cb = diag.get("chatter_bounce_check") or {}

    wheels_compact: dict[str, Any] = {}
    for wid, wb in diag["wheel_force_bottlenecks"]["by_id"].items():
        ws = sl["wheels_at_stall"].get(wid, {})
        wfw = wb["focus_window"]
        wheels_compact[wid] = {
            "role": wb["role"],
            "driven": wb["driven"],
            "bottleneck": wb["bottleneck_tag"],
            "ascent_passed": ws.get("ascent_passed_steps"),
            "next_face_x_m": ws.get("next_face_x_m"),
            "center_to_face_x_m": _round_opt(ws.get("center_to_face_x_m"), 4),
            "front_edge_to_face_x_m": _round_opt(ws.get("front_edge_to_face_x_m"), 4),
            "bottom_to_upper_tread_m": _round_opt(ws.get("bottom_to_upper_tread_m"), 4),
            "polyline_clearance_m": _round_opt(ws.get("polyline_clearance_m"), 4),
            "contact_mode": ws.get("contact_mode"),
            "mean_fn_N": _round_opt(wfw.get("mean_contact_normal_N"), 1),
            "peak_fn_focus_N": _round_opt(wfw.get("peak_contact_normal_N"), 1),
            "peak_fn_run_N": _round_opt(wb["full_run"].get("peak_contact_normal_N"), 1),
            "load_share_ratio": _round_opt(wfw.get("load_share_ratio"), 3),
            "mean_torque_util": _round_opt(wfw.get("mean_utilization_ratio"), 3),
            "torque_sat_ratio_focus": _round_opt(wfw.get("saturation_ratio"), 3),
            "torque_sat_run_s": _round_opt(wb["full_run"].get("saturation_duration_s"), 2),
            "mean_abs_slip_m_s": _round_opt(wfw["slip"].get("mean_abs_tangential_slip_m_s"), 4),
            "sliding_ratio_in_contact": _round_opt(wfw["slip"].get("sliding_ratio_in_contact"), 3),
            "airborne_ratio": _round_opt(wfw.get("airborne_ratio"), 3),
            "fn_zero_flips": wb.get("fn_zero_flips"),
            "fn_flip_freq_hz": _round_opt(wb.get("fn_flip_freq_hz"), 2),
            "rim_speed_p95_mps": _round_opt(wb.get("rim_speed_p95_mps"), 3),
            "contact_chatter": wb.get("contact_chatter"),
            "wheel_spinaway": wb.get("wheel_spinaway"),
        }
    mechs_compact: dict[str, Any] = {}
    for mid, md in diag["mechanism_diagnostics"]["by_id"].items():
        pos = md.get("position") or {}
        eff = md.get("effort") or {}
        hs = md.get("hard_stop") or {}
        mechs_compact[mid] = {
            "type": md["type"],
            "unit_pos": md["unit_pos"],
            "pre_stall": _round_opt(pos.get("pre_stall"), 3),
            "stall_end": _round_opt(pos.get("stall_end"), 3),
            "limits": [pos.get("min_limit"), pos.get("max_limit")],
            "near_limit": pos.get("near_which_limit"),
            "peak_effort_util_run": _round_opt(eff.get("peak_utilization_run"), 3),
            "effort_sat_ratio_focus": _round_opt(eff.get("saturation_ratio_focus"), 3),
            "hard_stop_max_mm": _round_opt(hs.get("max_penetration_mm"), 3),
            "tracking_available": md["tracking"]["available"],
            "tracking_max_err": _round_opt(md["tracking"].get("max_abs_error"), 4),
            "flags": md["diagnostic_flags"],
        }
    aux_push_compact = {
        "applicable": abp["applicable"],
        "detected": abp["detected"],
        "affected_wheel_ids": abp["affected_wheel_ids"],
        "total_mean_backward_push_N": _round_opt(abp["total_mean_backward_push_N"], 1),
        "total_peak_backward_push_N": _round_opt(abp["total_peak_backward_push_N"], 1),
        "weight_ratio": _round_opt(abp["weight_ratio"], 3),
        "by_id": {
            wid: {
                "affected": item["affected"],
                "mean_backward_push_N": _round_opt(item["mean_backward_push_N"], 1),
                "peak_backward_push_N": _round_opt(item["peak_backward_push_N"], 1),
                "active_ratio": _round_opt(item["active_ratio"], 3),
                "weight_ratio": _round_opt(item["weight_ratio"], 3),
            }
            for wid, item in abp["by_id"].items()
        },
    }
    lever_info = qsc.get("aux_lever_analysis") or {}
    qs_compact = {
        "applicable": qsc["applicable"],
        "has_active_mechanisms": qsc["has_active_mechanisms"],
        "mechanism_protection_applied": qsc["mechanism_protection_applied"],
        "quasi_static_infeasible": qsc["quasi_static_infeasible"],
        "hard_early_stop_eligible": qsc["hard_early_stop_eligible"],
        "severity": qsc["severity"],
        "load_basis": qsc.get("load_basis"),
        "load_basis_label": qsc.get("load_basis_label"),
        "primary_blocked_wheel_id": qsc["primary_blocked_wheel_id"],
        "combined_required_push_N": _round_opt(qsc["combined_required_push_N"], 1),
        "combined_available_traction_N": _round_opt(qsc["combined_available_traction_N"], 1),
        "combined_net_margin_N": _round_opt(qsc["combined_net_margin_N"], 1),
        "required_com_forward_shift_mm": _round_opt(qsc.get("required_com_forward_shift_mm"), 1),
        "required_com_horizontal_shift_mm": _round_opt(qsc.get("required_com_horizontal_shift_mm"), 1),
        "aux_lever_analysis": {
            "applicable": bool(lever_info.get("applicable")),
            "source_id": lever_info.get("source_id"),
            "aux_minus_front_x_mm": _round_opt(
                None if lever_info.get("aux_minus_front_x_m") is None else lever_info["aux_minus_front_x_m"] * 1000.0,
                1,
            ),
            "lever_sign": lever_info.get("lever_sign"),
            "dFz_rear_per_dFn_aux": _round_opt(lever_info.get("dFz_rear_per_dFn_aux"), 3),
            "aux_contact_ahead_of_front_support": lever_info.get("aux_contact_ahead_of_front_support"),
            "lever_effect": lever_info.get("lever_effect"),
        },
        "load_transfer_hint": qsc["load_transfer_hint"],
        "by_wheel": {
            wid: {
                "radius_m": _round_opt(item["radius_m"], 4),
                "step_rise_m": _round_opt(item["step_rise_m"], 4),
                "friction_mu": _round_opt(item["friction_mu"], 3),
                "h_max_self_m": _round_opt(item["h_max_self_m"], 4),
                "wall_blocked": item["wall_blocked"],
                "contact_angle_used_deg": _round_opt(item["contact_angle_used_deg"], 2),
                "wheel_load_N": _round_opt(item["wheel_load_N"], 1),
                "wheel_load_share": _round_opt(item["wheel_load_share"], 3),
                "load_basis": item.get("load_basis"),
                "required_push_coeff": _round_opt(item["required_push_coeff"], 3),
                "required_push_N": _round_opt(item["required_push_N"], 1),
                "available_traction_N": _round_opt(item["available_traction_N"], 1),
                "aux_backward_push_N": _round_opt(item["aux_backward_push_N"], 1),
                "net_traction_margin_N": _round_opt(item["net_traction_margin_N"], 1),
                "critical_load_share_max": _round_opt(item["critical_load_share_max"], 3),
                "required_com_forward_shift_mm": _round_opt(item.get("required_com_forward_shift_mm"), 1),
                "required_com_horizontal_shift_mm": _round_opt(item.get("required_com_horizontal_shift_mm"), 1),
                "reference_min_radius_mm": _round_opt(item.get("reference_min_radius_mm"), 1),
                "quasi_static_feasible": item["quasi_static_feasible"],
            }
            for wid, item in qsc["by_wheel"].items()
        },
    }
    chatter_compact = {
        "detected": bool(cb.get("chatter_bounce_detected", diag.get("chatter_bounce_detected", False))),
        "affected_wheel_ids": list(cb.get("affected_wheel_ids") or []),
        "max_flip_freq_hz": _round_opt(cb.get("max_flip_freq_hz"), 2),
        "max_flips": int(cb.get("max_flips") or 0),
        "max_rim_speed_p95_mps": _round_opt(cb.get("max_rim_speed_p95_mps"), 3),
        "tuning_hint": cb.get("tuning_hint") or "",
        "per_wheel": {
            wid: {
                "fn_zero_flips": int(item.get("fn_zero_flips") or 0),
                "fn_flip_freq_hz": _round_opt(item.get("fn_flip_freq_hz"), 2),
                "rim_speed_p95_mps": _round_opt(item.get("rim_speed_p95_mps"), 3),
                "slip_p95_mps": _round_opt(item.get("slip_p95_mps"), 3),
                "contact_chatter": bool(item.get("contact_chatter")),
                "wheel_spinaway": bool(item.get("wheel_spinaway")),
            }
            for wid, item in (cb.get("per_wheel") or {}).items()
            if item.get("detected")
        },
    }
    return {
        "schema_version": diag["schema_version"],
        "terrain_type": diag["terrain_type"],
        "task_conclusion": diag["task_conclusion"],
        "progress": sl["progress"],
        "stall_detected": sl["stall_detected"],
        "transient_stalls_skipped": int(sl.get("transient_stalls_skipped") or 0),
        "time_window_truncated": diag["time_window_truncated"],
        "chatter_bounce_detected": chatter_compact["detected"],
        "chatter_bounce_check": chatter_compact,
        "time_window_truncation": {
            "detected": twt["detected"],
            "tail_mean_speed_mps": _round_opt(twt["tail_mean_speed_mps"], 4),
            "remaining_distance_m": _round_opt(twt["remaining_distance_m"], 3),
            "estimated_remaining_time_s": _round_opt(twt["estimated_remaining_time_s"], 1),
        },
        "focus_window_mode": fw["mode"],
        "focus_window_s": [round(fw["start_s"], 3), round(fw["end_s"], 3)],
        "pose_at_end": {
            "x_m": round(sl["pose_at_end"]["x_m"], 4),
            "z_m": round(sl["pose_at_end"]["z_m"], 4),
            "pitch_deg": round(sl["pose_at_end"]["pitch_deg"], 2),
        },
        "peak_pitch_focus_deg": round(sl["peak_pitch_focus"]["pitch_deg"], 2),
        "pitch_geometry": {
            "applicable": pg["applicable"],
            "front_main_id": pg["front_main_id"],
            "rear_main_id": pg["rear_main_id"],
            "wheelbase_m": _round_opt(pg["wheelbase_m"], 4),
            "terrain_locked_pitch": pg["terrain_locked_pitch"],
            "lifted_side": pg["lifted_side"],
            "lift_clearance_mm": _round_opt(pg["lift_clearance_m"] * 1000.0, 1),
            "excess_over_terrain_pitch_deg": _round_opt(pg["excess_over_terrain_pitch_deg"], 2),
            "max_excess_focus_deg": _round_opt(pg["max_excess_over_terrain_pitch_deg_focus"], 2),
            "both_grounded_ratio_focus": _round_opt(pg["both_grounded_ratio_focus"], 3),
            "observed_terrain_pitch_deg": _round_opt(pg["observed_terrain_pitch_deg"], 2),
            "stair_slope_deg": _round_opt(pg["stair_slope_deg"], 2),
            "recommended_pitch_guard_floor_deg": _round_opt(pg["recommended_pitch_guard_floor_deg"], 1),
        },
        "wheels": wheels_compact,
        "aux_wheel_riser_backward_push": aux_push_compact,
        "mechanisms": mechs_compact,
        "geometry_clearance": {
            "any_intrusion": diag["geometry_clearance_check"]["any_intrusion_detected"],
            "min_clearance_mm": _round_opt(
                None
                if diag["geometry_clearance_check"]["min_overall_clearance_m"] is None
                else diag["geometry_clearance_check"]["min_overall_clearance_m"] * 1000.0,
                1,
            ),
        },
        "quasi_static_climbing_check": qs_compact,
        "bottleneck_assessment": {
            "classification": hb["classification"],
            "suspected_hard_bottleneck": hb["suspected_hard_bottleneck"],
            "early_stop_recommended": hb["early_stop_recommended"],
            "confidence": hb["confidence"],
            "indicator_codes": [ind["code"] for ind in hb["indicators"]],
            "recommended_primitives": hb["control_opportunities"],
            "summary": hb["summary"],
        },
    }


def _round_opt(val: float | None, digits: int) -> float | None:
    if val is None:
        return None
    return round(val, digits)


def format_diagnostics_brief(diag: dict[str, Any]) -> str:
    """生成适合终端审阅与控制反馈提示词的人类可读力学诊断简报。"""
    sl = diag["stall_localization"]
    fw = sl["focus_window"]
    hb = diag["hard_bottleneck_assessment"]
    gc = diag["geometry_clearance_check"]
    vs = diag["vehicle_summary"]
    pg = diag["pitch_geometry"]
    abp = diag["aux_wheel_riser_backward_push"]
    qsc = diag["quasi_static_climbing_check"]
    twt = sl["time_window_truncation"]

    skipped_transient = int(sl.get("transient_stalls_skipped") or 0)
    skip_note = f"（已跳过 {skipped_transient} 段过渡短停）" if skipped_transient > 0 else ""

    lines = [
        f"【V13.2 定量轨迹力学诊断】结论={diag['task_conclusion']} | 地形={diag['terrain_type']} | "
        f"总重={vs['total_mass_kg']:.2f} kg（{vs['weight_N']:.1f} N）",
        (
            f"1. 卡阶定位：stall_detected={sl['stall_detected']} | time_window_truncated={diag['time_window_truncated']} | "
            f"聚焦窗 [{fw['start_s']:.2f}s, {fw['end_s']:.2f}s]（{fw['duration_s']:.2f}s, {fw['mode']}）{skip_note} | "
            f"上楼 {sl['progress']['ascent_passed']}/{sl['progress']['ascent_total']}，下楼 {sl['progress']['descent_passed']}/{sl['progress']['descent_total']}"
        ),
        (
            f"   位姿：末态 x={sl['pose_at_end']['x_m']:.3f}m, z={sl['pose_at_end']['z_m']:.3f}m, "
            f"pitch={sl['pose_at_end']['pitch_deg']:+.2f}° | 聚焦窗峰值俯仰 {sl['peak_pitch_focus']['pitch_deg']:+.2f}°"
            f"（t={sl['peak_pitch_focus']['time_s']:.2f}s）"
        ),
    ]
    if pg["applicable"]:
        lines.append(
            f"   俯仰几何因果：terrain_locked_pitch={pg['terrain_locked_pitch']} | "
            f"离地过仰={pg['excess_over_terrain_pitch_deg']:.2f}°（离地侧={pg['lifted_side']}，净距={pg['lift_clearance_m']*1000:.1f}mm，轴距={pg['wheelbase_m']:.3f}m） | "
            f"双主轮接地占比={pg['both_grounded_ratio_focus']*100:.1f}% | PitchGuard 推荐下界>={pg['recommended_pitch_guard_floor_deg']:.1f}°"
        )
    if twt["detected"]:
        rem_txt = (
            f"，余距={twt['remaining_distance_m']:.3f}m，预计还需={twt['estimated_remaining_time_s']:.1f}s"
            if (twt["remaining_distance_m"] is not None and twt["estimated_remaining_time_s"] is not None)
            else ""
        )
        lines.append(
            f"   观察窗减速截断：末段 {twt['tail_window_duration_s']:.1f}s 前进均速={twt['tail_mean_speed_mps']:.3f}m/s{rem_txt}（可通过控制提速改善）"
        )

    lines.append("2. 轮组受力瓶颈：")
    for wid, wb in diag["wheel_force_bottlenecks"]["by_id"].items():
        ws = sl["wheels_at_stall"][wid]
        wfw = wb["focus_window"]
        mean_u = wfw["mean_utilization_ratio"]
        u_txt = f"{mean_u*100:.1f}%" if mean_u is not None else "被动"
        sat_txt = f"{(wfw['saturation_ratio'] or 0.0)*100:.1f}%" if wb["driven"] else "0.0%"
        fn_m = wfw["mean_contact_normal_N"]
        fn_p = wb["full_run"].get("peak_contact_normal_N")
        slip_m = wfw["slip"]["mean_abs_tangential_slip_m_s"]
        dist_txt = (
            f"轮心距下立面 {ws['center_to_face_x_m']*1000:+.1f}mm"
            if ws["center_to_face_x_m"] is not None
            else "已过全部立面"
        )
        lines.append(
            f"   - {wid}({wb['role']}): [{wb['bottleneck_label']}] 接触={ws['contact_mode']} | {dist_txt} | "
            f"轮缘净距={ws['polyline_clearance_m']*1000:+.1f}mm | Fn均/全峰={fn_m or 0.0:.1f}/{fn_p or 0.0:.1f}N | "
            f"扭矩均利用={u_txt}(窗饱和{sat_txt}) | 滑移均={slip_m or 0.0:.3f}m/s"
        )
    if abp["applicable"]:
        if abp["detected"]:
            lines.append(
                f"   辅助轮立面倒推力：检出（{', '.join(abp['affected_wheel_ids'])}）合计均值={abp['total_mean_backward_push_N']:.1f}N "
                f"（占车重 {abp['weight_ratio']*100:.1f}%，峰值={abp['total_peak_backward_push_N']:.1f}N）"
            )
        else:
            lines.append(
                f"   辅助轮立面倒推力：未检出显著倒推（合计均值={abp['total_mean_backward_push_N']:.1f}N）"
            )
    cb = diag.get("chatter_bounce_check") or {}
    if cb.get("chatter_bounce_detected"):
        affected_txt = ", ".join(cb.get("affected_wheel_ids") or [])
        lines.append(
            f"   高频离地弹跳/失载飞车：检出（{affected_txt}）最高翻转={cb.get('max_flips', 0)}次/"
            f"{cb.get('max_flip_freq_hz', 0.0):.2f}Hz | 最高p95轮缘速={cb.get('max_rim_speed_p95_mps', 0.0):.3f}m/s"
        )
        if cb.get("tuning_hint"):
            lines.append(f"   弹跳/飞车调参提示：{cb['tuning_hint']}")
    else:
        lines.append(
            f"   高频离地弹跳/失载飞车：未检出（最高翻转={cb.get('max_flips', 0)}次/"
            f"{cb.get('max_flip_freq_hz', 0.0):.2f}Hz，最高p95轮缘速={cb.get('max_rim_speed_p95_mps', 0.0):.3f}m/s）"
        )

    if diag["mechanism_diagnostics"]["count"] > 0:
        lines.append("3. 活动机构诊断：")
        for mid, md in diag["mechanism_diagnostics"]["by_id"].items():
            pos = md.get("position") or {}
            eff = md.get("effort") or {}
            hs = md.get("hard_stop") or {}
            tr = md["tracking"]
            tr_txt = (
                f"跟踪最大误差={tr['max_abs_error']:.4g}{tr['unit']}"
                if tr["available"]
                else "无参考指令列"
            )
            lines.append(
                f"   - {mid}({md['type']}): 位置(卡前→末)={pos.get('pre_stall', 0.0):.2f}→{pos.get('stall_end', 0.0):.2f}{md['unit_pos']} "
                f"(限位 [{pos.get('min_limit')}, {pos.get('max_limit')}]) | "
                f"出力峰利用={(eff.get('peak_utilization_run') or 0.0)*100:.1f}% | "
                f"限位压入={hs.get('max_penetration_mm') or 0.0:.3f}mm | {tr_txt} | 标记={','.join(md['diagnostic_flags']) or '无'}"
            )
    else:
        lines.append("3. 活动机构诊断：无活动机构。")

    min_clr = gc["min_overall_clearance_m"]
    clr_txt = f"{min_clr*1000:.1f} mm" if min_clr is not None else "不适用"
    lines.append(
        f"4. 2D 中心线后验净距：最小净距={clr_txt} | 穿阶告警={'是' if gc['any_intrusion_detected'] else '否'}"
    )
    lines.append(
        f"5. 机械硬瓶颈初判：{hb['classification']}（suspected_hard={hb['suspected_hard_bottleneck']}, "
        f"early_stop={hb['early_stop_recommended']}, confidence={hb['confidence']}）"
    )
    lines.append(f"   结论：{hb['summary']}")
    if hb["control_opportunities"]:
        prims = "、".join(op["primitive"] for op in hb["control_opportunities"])
        lines.append(f"   建议控制原语：{prims}")

    if qsc["applicable"]:
        prot_txt = "（带活动机构防误杀：仅定量参考，不自动早停）" if qsc["mechanism_protection_applied"] else ""
        basis_txt = f" | 口径={qsc['load_basis_label']}" if qsc.get("load_basis_label") else ""
        lines.append(
            f"6. 准静态越阶可行性核算：infeasible={qsc['quasi_static_infeasible']} | severity={qsc['severity']}{basis_txt}{prot_txt}"
        )
        for wid, item in qsc["by_wheel"].items():
            if item.get("wall_blocked"):
                lines.append(
                    f"   - {wid}: [几何壁面硬阻挡 r<=h] h={item['step_rise_m']*1000:.1f}mm >= r={item['radius_m']*1000:.1f}mm "
                    f"(自爬极限={item['h_max_self_m']*1000:.1f}mm, mu={item['friction_mu']:.2f}, α={item['contact_angle_used_deg']:.1f}°) | "
                    f"载荷={item['wheel_load_N']:.1f}N({item['wheel_load_share']*100:.1f}%) | 无准静态翻越几何路径"
                )
            else:
                preq_txt = f"{item['required_push_N']:.1f}N" if item["required_push_N"] is not None else "∞"
                m_txt = f"{item['net_traction_margin_N']:+.1f}N" if item["net_traction_margin_N"] is not None else "无解"
                fwm_txt = f"{item['critical_load_share_max']*100:.1f}%" if item["critical_load_share_max"] is not None else "N/A"
                lines.append(
                    f"   - {wid}: h={item['step_rise_m']*1000:.1f}mm vs 自爬极限={item['h_max_self_m']*1000:.1f}mm (r={item['radius_m']*1000:.1f}mm, mu={item['friction_mu']:.2f}, α={item['contact_angle_used_deg']:.1f}°) | "
                    f"载荷={item['wheel_load_N']:.1f}N({item['wheel_load_share']*100:.1f}%, 上限{fwm_txt}) | "
                    f"P_req={preq_txt}, F_avail={item['available_traction_N']:.1f}N, F_aux={item['aux_backward_push_N']:.1f}N, 净余量={m_txt}"
                )
        if len(qsc["by_wheel"]) >= 2 and qsc["combined_required_push_N"] is not None:
            lines.append(
                f"   多主轮同步卡阶合计：P_req合计={qsc['combined_required_push_N']:.1f}N, "
                f"其余轮可用牵引={qsc['combined_available_traction_N']:.1f}N, "
                f"综合净余量={qsc['combined_net_margin_N']:+.1f}N"
            )
        if qsc["load_transfer_hint"]:
            lines.append(f"   载荷转移提示：{qsc['load_transfer_hint']}")
    else:
        lines.append("6. 准静态越阶可行性核算：不适用（无卡在上升立面的主轮）。")
    return "\n".join(lines)
