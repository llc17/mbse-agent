"""Pure-Python RK4 multirotor dynamic mission solver, NNLS curve fitter, and static baseline.

Ported cleanly from ``week16/m0_probe/run_m0a_physics_probe.py`` (M0 verified baseline
commit ``8b33779``) with explicit M2 extensions:
- Exact ``mission.completed`` flag (``t_end >= t_mission_end - 1e-3`` and not ``voltage_collapsed``)
  for R6 anti-false-PASS verification;
- Per-cell minimum terminal voltage ``v_cell_min = v_bus_min / n_cells`` for R3;
- Explicit ``t=0`` voltage collapse detection (never masking ``delta <= 1e-3``);
- Downsampled trajectory output for offline playback and pure-Python SVG plotting.

Zero dependency on ``v14_*``, ``week14``, ``week15``, or external packages.
"""

from __future__ import annotations

import math
from typing import Any, Sequence

# Frozen L0 1S LiPo resting OCV(SOC) breakpoints from M0 (commit 8b33779)
LIPO_OCV_SOC_BP: tuple[float, ...] = (
    0.00, 0.05, 0.10, 0.15, 0.20, 0.30, 0.40, 0.50, 0.60, 0.70, 0.80, 0.90, 0.95, 1.00,
)
LIPO_OCV_VOLT_BP: tuple[float, ...] = (
    3.00, 3.45, 3.61, 3.69, 3.73, 3.77, 3.80, 3.84, 3.87, 3.95, 4.02, 4.11, 4.15, 4.20,
)


def _solve_linear(a: list[list[float]], b: list[float]) -> list[float] | None:
    """Solve an n x n linear system Ax = b via Gaussian elimination with partial pivoting."""
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(m[r][col]))
        if abs(m[pivot][col]) < 1e-15:
            return None
        m[col], m[pivot] = m[pivot], m[col]
        div = m[col][col]
        for j in range(col, n + 1):
            m[col][j] /= div
        for r in range(n):
            if r != col:
                factor = m[r][col]
                for j in range(col, n + 1):
                    m[r][j] -= factor * m[col][j]
    return [m[i][n] for i in range(n)]


def fit_propulsion_curve_nnls(
    thrust_n: Sequence[float],
    power_w: Sequence[float],
) -> tuple[float, float, float]:
    """Fit P(T) = c0 + c1*T + c2*T^1.5 via physically constrained NNLS (c0>=0, c1>=0, c2>0)."""
    if len(thrust_n) < 3 or len(thrust_n) != len(power_w):
        raise ValueError("需要至少 3 组匹配的 (thrust_n, power_w) 实测点。")

    basis = [(1.0, float(t), float(t) ** 1.5) for t in thrust_n]
    best_coeffs: tuple[float, float, float] | None = None
    best_sse = float("inf")

    for active in ((0, 1, 2), (0, 2), (1, 2), (2,)):
        k = len(active)
        ata = [[0.0] * k for _ in range(k)]
        aty = [0.0] * k
        for phi, p in zip(basis, power_w):
            sub = [phi[idx] for idx in active]
            for r in range(k):
                aty[r] += sub[r] * float(p)
                for c in range(k):
                    ata[r][c] += sub[r] * sub[c]
        sol = _solve_linear(ata, aty)
        if sol is None:
            continue
        coeffs = [0.0, 0.0, 0.0]
        for pos, orig in enumerate(active):
            coeffs[orig] = sol[pos]
        c0, c1, c2 = coeffs[0], coeffs[1], coeffs[2]
        if c0 < -1e-12 or c1 < -1e-12 or c2 <= 0.0:
            continue
        c0 = max(c0, 0.0)
        c1 = max(c1, 0.0)
        sse = sum((c0 + c1 * phi[1] + c2 * phi[2] - float(p)) ** 2 for phi, p in zip(basis, power_w))
        if sse < best_sse:
            best_sse = sse
            best_coeffs = (c0, c1, c2)

    if best_coeffs is None:
        raise ValueError("未能找到满足物理非负约束 (c0>=0, c1>=0, c2>0) 的动力拟合曲线。")
    return best_coeffs


def eval_propulsion_curve(t_n: float, coeffs: tuple[float, float, float]) -> float:
    t = max(float(t_n), 0.0)
    return coeffs[0] + coeffs[1] * t + coeffs[2] * (t ** 1.5)


def evaluate_propulsion_loocv(
    points: Sequence[dict[str, Any]],
    *,
    g: float = 9.80665,
    max_interior_err_pct: float = 5.0,
) -> dict[str, Any]:
    """Fit NNLS curve and run leave-one-out cross-validation (interior gate <= 5%)."""
    if len(points) < 4:
        raise ValueError(f"动力实测表至少需要 4 个数据点用于 LOOCV（当前 {len(points)} 点）。")
    thrust_n = [float(pt["thrust_g"]) / 1000.0 * g for pt in points]
    power_w = [float(pt["power_w"]) for pt in points]
    n = len(points)

    coeffs = fit_propulsion_curve_nnls(thrust_n, power_w)
    full_preds = [eval_propulsion_curve(t, coeffs) for t in thrust_n]
    full_rel_errs = [abs(pred - obs) / max(obs, 1e-9) * 100.0 for pred, obs in zip(full_preds, power_w)]
    full_rmse = math.sqrt(sum((pred - obs) ** 2 for pred, obs in zip(full_preds, power_w)) / n)

    loocv_rows: list[dict[str, Any]] = []
    for i in range(n):
        tr_t = thrust_n[:i] + thrust_n[i + 1 :]
        tr_p = power_w[:i] + power_w[i + 1 :]
        c_loo = fit_propulsion_curve_nnls(tr_t, tr_p)
        pred_i = eval_propulsion_curve(thrust_n[i], c_loo)
        rel_err_pct = abs(pred_i - power_w[i]) / max(power_w[i], 1e-9) * 100.0
        loocv_rows.append({
            "index": i,
            "is_interior": 0 < i < n - 1,
            "throttle_pct": points[i].get("throttle_pct"),
            "thrust_g": points[i]["thrust_g"],
            "obs_power_w": power_w[i],
            "loocv_pred_w": round(pred_i, 3),
            "rel_err_pct": round(rel_err_pct, 3),
        })

    interior_errs = [r["rel_err_pct"] for r in loocv_rows if r["is_interior"]]
    all_errs = [r["rel_err_pct"] for r in loocv_rows]
    interior_max = max(interior_errs) if interior_errs else max(all_errs)
    return {
        "point_count": n,
        "coeffs": {
            "c0_w": round(coeffs[0], 6),
            "c1_w_per_n": round(coeffs[1], 6),
            "c2_w_per_n15": round(coeffs[2], 6),
        },
        "t_max_ref_n": round(max(thrust_n), 6),
        "i_max_ref_a": round(max(float(pt["current_a"]) for pt in points), 4),
        "full_fit_rmse_w": round(full_rmse, 4),
        "full_fit_max_rel_err_pct": round(max(full_rel_errs), 3),
        "loocv_interior_max_rel_err_pct": round(interior_max, 3),
        "loocv_all_max_rel_err_pct": round(max(all_errs), 3),
        "loocv_passed": interior_max <= max_interior_err_pct,
        "loocv_rows": loocv_rows,
    }


def ocv_cell_lipo(
    soc: float,
    bp_s: Sequence[float] = LIPO_OCV_SOC_BP,
    bp_v: Sequence[float] = LIPO_OCV_VOLT_BP,
) -> float:
    """Piecewise-linear resting LiPo 1S OCV(SOC) curve matching ``MultirotorMissionProbe.ocvCell``."""
    s = min(max(float(soc), 0.0), 1.0)
    if s <= bp_s[0]:
        return float(bp_v[0])
    if s >= bp_s[-1]:
        return float(bp_v[-1])
    for i in range(len(bp_s) - 1):
        if bp_s[i] <= s <= bp_s[i + 1]:
            frac = (s - bp_s[i]) / (bp_s[i + 1] - bp_s[i])
            return float(bp_v[i] + frac * (bp_v[i + 1] - bp_v[i]))
    return float(bp_v[-1])


def trap_duration(dist: float, v_lim: float, a_lim: float) -> float:
    d = max(float(dist), 0.0)
    vm = max(float(v_lim), 1e-6)
    am = max(float(a_lim), 1e-6)
    if d <= 0.0:
        return 0.0
    if d >= (vm * vm) / am:
        ta = vm / am
        return 2.0 * ta + (d - vm * ta) / vm
    return 2.0 * math.sqrt(d / am)


def trap_eval(tau: float, dist: float, v_lim: float, a_lim: float) -> tuple[float, float, float]:
    d = max(float(dist), 0.0)
    vm = max(float(v_lim), 1e-6)
    am = max(float(a_lim), 1e-6)
    if d <= 0.0:
        return (0.0, 0.0, 0.0)
    if d >= (vm * vm) / am:
        ta = vm / am
        tc = (d - vm * ta) / vm
    else:
        ta = math.sqrt(d / am)
        tc = 0.0
    dur = 2.0 * ta + tc
    if tau <= 0.0:
        return (0.0, 0.0, 0.0)
    if tau < ta:
        return (0.5 * am * tau * tau, am * tau, am)
    if tau < ta + tc:
        v_top = am * ta
        return (0.5 * am * ta * ta + v_top * (tau - ta), v_top, 0.0)
    if tau < dur:
        td = dur - tau
        return (d - 0.5 * am * td * td, am * td, -am)
    return (d, 0.0, 0.0)


def mission_duration(params: dict[str, Any]) -> float:
    """Exact total duration of the 5-segment mission profile (mode=1) or hover cap (mode=0)."""
    if int(params.get("mode", 1)) == 0:
        return 1800.0
    vd_safe = min(max(float(params["v_descent"]), 0.1), 2.0)
    d1 = trap_duration(float(params["z_cruise"]), float(params["v_climb"]), float(params["a_z_max"]))
    d2 = trap_duration(float(params["range_oneway"]), float(params["v_cruise"]), float(params["a_x_max"]))
    d3 = max(float(params["t_hover_target"]), 0.0)
    d4 = d2
    d5 = trap_duration(float(params["z_cruise"]), vd_safe, float(params["a_z_max"]))
    return d1 + d2 + d3 + d4 + d5


def compute_dynamic_stop_time(params: dict[str, Any]) -> float:
    """Dynamic OMC stopTime = max(60.0, 1.15 * t_mission_end + 30.0) preventing long-range R6 truncation."""
    t_end = mission_duration(params)
    return round(max(60.0, 1.15 * t_end + 30.0), 3)


def eval_trajectory_and_power(t: float, params: dict[str, Any]) -> dict[str, float]:
    """Exact Step-1 acyclic inverse dynamics shared identically with ``MultirotorMissionProbe.mo``."""
    mode = int(params.get("mode", 1))
    if mode == 0:
        z_ref, vz_ref, az_ref = trap_eval(t, 2.0, 1.0, 0.5)
        x_ref = vx_ref = ax_ref = 0.0
        t_end = 1.0e9
        phase = 1 if t < 4.0 else 3
    else:
        zc = float(params["z_cruise"])
        vc = float(params["v_climb"])
        vd = min(max(float(params["v_descent"]), 0.1), 2.0)
        rng = float(params["range_oneway"])
        vx_lim = float(params["v_cruise"])
        thov = max(float(params["t_hover_target"]), 0.0)
        az_lim = float(params["a_z_max"])
        ax_lim = float(params["a_x_max"])

        d1 = trap_duration(zc, vc, az_lim)
        d2 = trap_duration(rng, vx_lim, ax_lim)
        d3 = thov
        d4 = d2
        d5 = trap_duration(zc, vd, az_lim)
        t1 = d1
        t2 = t1 + d2
        t3 = t2 + d3
        t4 = t3 + d4
        t5 = t4 + d5
        t_end = t5

        if t < t1:
            z_ref, vz_ref, az_ref = trap_eval(t, zc, vc, az_lim)
            x_ref = vx_ref = ax_ref = 0.0
            phase = 1
        elif t < t2:
            x_ref, vx_ref, ax_ref = trap_eval(t - t1, rng, vx_lim, ax_lim)
            z_ref, vz_ref, az_ref = zc, 0.0, 0.0
            phase = 2
        elif t < t3:
            x_ref, vx_ref, ax_ref = rng, 0.0, 0.0
            z_ref, vz_ref, az_ref = zc, 0.0, 0.0
            phase = 3
        elif t < t4:
            p_tmp, v_tmp, a_tmp = trap_eval(t - t3, rng, vx_lim, ax_lim)
            x_ref, vx_ref, ax_ref = rng - p_tmp, -v_tmp, -a_tmp
            z_ref, vz_ref, az_ref = zc, 0.0, 0.0
            phase = 4
        elif t < t5:
            p_tmp, v_tmp, a_tmp = trap_eval(t - t4, zc, vd, az_lim)
            x_ref, vx_ref, ax_ref = 0.0, 0.0, 0.0
            z_ref, vz_ref, az_ref = zc - p_tmp, -v_tmp, -a_tmp
            phase = 5
        else:
            x_ref = vx_ref = ax_ref = z_ref = vz_ref = az_ref = 0.0
            phase = 6

    m = float(params["m_total"])
    g = float(params["g"])
    rho = float(params["rho_air"])
    cd_a = float(params["cd_a"])
    n_rot = int(params["n_rotors"])
    c0 = float(params["c0_w"])
    c1 = float(params["c1_w_per_n"])
    c2 = float(params["c2_w_per_n15"])
    eta_pe = float(params["eta_prop_em"])
    d_min_ratio = float(params["descent_power_min_ratio"])
    bound = int(params["forward_power_bound"])
    p_av = float(params["p_avionics"])

    fz_req = max(m * (g + az_ref), 0.0)
    f_drag = 0.5 * rho * cd_a * vx_ref * abs(vx_ref)
    fx_req = f_drag + m * ax_ref
    t_req = math.hypot(fx_req, fz_req)
    t_motor = t_req / n_rot

    t_hover_motor = (m * g) / n_rot
    p_hover_motor = c0 + c1 * t_hover_motor + c2 * (t_hover_motor ** 1.5)
    p_motor_static = c0 + c1 * t_motor + c2 * (t_motor ** 1.5)

    p_drag = abs(f_drag * vx_ref)
    p_climb = max(m * g * vz_ref, 0.0)
    p_kin = max(m * (vx_ref * ax_ref + vz_ref * az_ref), 0.0)
    p_upper_extra = (p_drag + p_climb + p_kin) / (n_rot * eta_pe)

    p_raw = (p_motor_static + p_upper_extra) if bound == 1 else p_motor_static
    p_elec_motor = max(p_raw, d_min_ratio * p_hover_motor)
    p_load = n_rot * p_elec_motor + p_av

    return {
        "x_ref": x_ref,
        "z_ref": z_ref,
        "vx_ref": vx_ref,
        "vz_ref": vz_ref,
        "t_motor": t_motor,
        "p_hover_motor": p_hover_motor,
        "p_elec_motor": p_elec_motor,
        "p_load": p_load,
        "t_end": t_end,
        "phase": float(phase),
    }


def simulate_battery_step(
    soc: float,
    p_load: float,
    n_cells: int,
    r_pack: float,
    bp_s: Sequence[float] = LIPO_OCV_SOC_BP,
    bp_v: Sequence[float] = LIPO_OCV_VOLT_BP,
) -> tuple[float, float, float, float, bool]:
    """Closed-form Step-2 battery equivalent circuit. Matches OMC ``delta <= 1e-3`` collapse threshold."""
    if int(n_cells) <= 0:
        raise ValueError(f"电池串数 n_cells 必须为正整数：{n_cells!r}")
    if not math.isfinite(float(r_pack)) or float(r_pack) <= 0.0:
        raise ValueError(f"整回路等效内阻 r_pack 必须严格大于 0（防除零）：{r_pack!r}")
    v_oc = n_cells * ocv_cell_lipo(soc, bp_s, bp_v)
    delta = v_oc * v_oc - 4.0 * r_pack * p_load
    if delta <= 1.0e-3:
        i_sc = (2.0 * p_load) / (v_oc + math.sqrt(delta)) if delta > 1.0e-6 else v_oc / (2.0 * r_pack)
        v_bus = v_oc - i_sc * r_pack
        return (v_oc, delta, i_sc, v_bus, True)
    # Rationalized quadratic root eliminates catastrophic cancellation when r_pack is very small
    i_pack = (2.0 * p_load) / (v_oc + math.sqrt(delta))
    v_bus = v_oc - i_pack * r_pack
    return (v_oc, delta, i_pack, v_bus, False)


def downsample_series(rows: list[dict[str, float]], max_points: int = 240) -> list[dict[str, float]]:
    n = len(rows)
    if n <= max_points:
        return list(rows)
    step = (n - 1) / (max_points - 1)
    idxs = sorted({int(round(i * step)) for i in range(max_points)} | {0, n - 1})
    return [rows[i] for i in idxs]


def simulate_mission_rk4(
    params: dict[str, Any],
    *,
    dt: float = 0.2,
    t_max: float | None = None,
    record_trajectory: bool = True,
    max_traj_points: int = 240,
    bp_s: Sequence[float] = LIPO_OCV_SOC_BP,
    bp_v: Sequence[float] = LIPO_OCV_VOLT_BP,
) -> dict[str, Any]:
    """Pure-Python RK4 integrator matching ``MultirotorMissionProbe.mo`` (<0.5% delta vs OMC).

    Explicitly detects ``t=0`` voltage collapse (``delta <= 1e-3``) and reports
    ``mission_completed = (t_end >= t_mission_end - 1e-3) and (not voltage_collapsed)``.
    """
    mode = int(params.get("mode", 1))
    n_cells = int(params["n_cells"])
    n_rotors = int(params["n_rotors"])
    c_eff = float(params["c_eff_ah"])
    r_pack = float(params["r_pack"])
    soc = float(params.get("soc_init", 1.0))
    soc_cut = float(params["soc_cutoff"])
    v_cut_cell = float(params["v_cutoff_cell"])
    v_cut = n_cells * v_cut_cell
    v_ref = float(params["v_ref"])
    t_max_ref = float(params["t_max_ref_n"])
    i_esc_max = float(params["i_esc_max"])
    i_bat_max = float(params["i_bat_max"])
    v_extrap_lim = float(params.get("v_extrap_ratio", 0.85)) * v_ref
    m_total = float(params["m_total"])
    g = float(params["g"])

    if n_cells <= 0 or n_rotors <= 0:
        raise ValueError(f"非法离散参数：n_cells={n_cells}, n_rotors={n_rotors}")
    if not (math.isfinite(r_pack) and r_pack > 0.0):
        raise ValueError(f"整回路内阻 r_pack 必须严格大于 0：{r_pack!r}")
    if not (math.isfinite(c_eff) and c_eff > 0.0):
        raise ValueError(f"有效电池容量 c_eff_ah 必须严格大于 0：{c_eff!r}")
    if not (math.isfinite(m_total) and m_total > 0.0):
        raise ValueError(f"起飞总重 m_total 必须严格大于 0：{m_total!r}")
    if not (math.isfinite(v_ref) and v_ref > 0.0):
        raise ValueError(f"参考标定电压 v_ref 必须严格大于 0：{v_ref!r}")

    t_mission_end = mission_duration(params)
    t_end_target = float(t_max) if t_max is not None else (1800.0 if mode == 0 else t_mission_end)

    t = 0.0
    t_soc_cut = -1.0
    t_v_cut = -1.0
    v_bus_min = 1e9
    v_oc_min = 1e9
    i_pack_max = 0.0
    i_esc_max_obs = 0.0
    p_load_max = 0.0
    t_motor_max = 0.0
    t_avail_min = 1e9
    thrust_margin_min = 1e9
    voltage_collapsed = False
    thrust_saturated = False
    esc_overcurrent = False
    undervoltage = False
    c_rate_exceeded = False
    extrap_warn = False

    e_ocv = e_load = e_int = e_pload = q_as = 0.0
    traj_raw: list[dict[str, float]] = []

    def dsoc_dt(t_cur: float, s_cur: float) -> tuple[float, bool]:
        p1 = eval_trajectory_and_power(t_cur, params)
        _, _, i_p, _, collapsed = simulate_battery_step(s_cur, p1["p_load"], n_cells, r_pack, bp_s, bp_v)
        return (-i_p / (3600.0 * c_eff), collapsed)

    while t <= t_end_target + 1e-9:
        step = eval_trajectory_and_power(t, params)
        v_oc, delta, i_pack, v_bus, collapsed = simulate_battery_step(
            soc, step["p_load"], n_cells, r_pack, bp_s, bp_v
        )
        t_avail = t_max_ref * ((v_bus / v_ref) ** 2)
        i_esc = step["p_elec_motor"] / max(v_bus, 0.1)

        if v_bus < v_bus_min:
            v_bus_min = v_bus
        if v_oc < v_oc_min:
            v_oc_min = v_oc
        if i_pack > i_pack_max:
            i_pack_max = i_pack
        if i_esc > i_esc_max_obs:
            i_esc_max_obs = i_esc
        if step["p_load"] > p_load_max:
            p_load_max = step["p_load"]
        if step["t_motor"] > t_motor_max:
            t_motor_max = step["t_motor"]
        if t_avail < t_avail_min:
            t_avail_min = t_avail
        t_margin = t_avail / max(step["t_motor"], 1e-9)
        if t_margin < thrust_margin_min:
            thrust_margin_min = t_margin

        if step["t_motor"] > t_avail:
            thrust_saturated = True
        if i_esc > i_esc_max:
            esc_overcurrent = True
        if v_bus < v_cut:
            undervoltage = True
        if i_pack > i_bat_max:
            c_rate_exceeded = True
        if v_bus < v_extrap_lim:
            extrap_warn = True
        if t_soc_cut < 0.0 and soc <= soc_cut:
            t_soc_cut = t
        if t_v_cut < 0.0 and v_bus <= v_cut:
            t_v_cut = t

        if record_trajectory:
            traj_raw.append({
                "t": round(t, 3),
                "x": round(step["x_ref"], 3),
                "z": round(step["z_ref"], 3),
                "soc": round(soc, 5),
                "v_bus": round(v_bus, 4),
                "v_cell": round(v_bus / n_cells, 4),
                "i_pack": round(i_pack, 4),
                "i_esc": round(i_esc, 4),
                "p_load": round(step["p_load"], 3),
            })

        if collapsed:
            voltage_collapsed = True
            break
        if mode == 0 and soc <= 0.04:
            break
        if soc <= 0.0:
            break
        if t >= t_end_target - 1e-9:
            break

        h = min(dt, t_end_target - t) if mode == 1 else dt
        k1, c1_col = dsoc_dt(t, soc)
        k2, c2_col = dsoc_dt(t + 0.5 * h, soc + 0.5 * h * k1)
        k3, c3_col = dsoc_dt(t + 0.5 * h, soc + 0.5 * h * k2)
        k4, c4_col = dsoc_dt(t + h, soc + h * k3)
        if c1_col or c2_col or c3_col or c4_col:
            voltage_collapsed = True
            break

        soc_next = soc + (h / 6.0) * (k1 + 2.0 * k2 + 2.0 * k3 + k4)
        t_next = t + h
        step_next = eval_trajectory_and_power(t_next, params)
        v_oc_n, _, i_pack_n, v_bus_n, collapsed_n = simulate_battery_step(
            soc_next, step_next["p_load"], n_cells, r_pack, bp_s, bp_v
        )

        if t_soc_cut < 0.0 and soc > soc_cut >= soc_next:
            frac = (soc - soc_cut) / max(soc - soc_next, 1e-12)
            t_soc_cut = t + frac * h
        if t_v_cut < 0.0 and v_bus > v_cut >= v_bus_n:
            frac = (v_bus - v_cut) / max(v_bus - v_bus_n, 1e-12)
            t_v_cut = t + frac * h

        e_ocv += 0.5 * (v_oc * i_pack + v_oc_n * i_pack_n) * h
        e_load += 0.5 * (v_bus * i_pack + v_bus_n * i_pack_n) * h
        e_int += 0.5 * (i_pack * i_pack + i_pack_n * i_pack_n) * r_pack * h
        e_pload += 0.5 * (step["p_load"] + step_next["p_load"]) * h
        q_as += 0.5 * (i_pack + i_pack_n) * h

        soc = soc_next
        t = t_next
        if collapsed_n:
            voltage_collapsed = True
            if record_trajectory:
                traj_raw.append({
                    "t": round(t, 3),
                    "x": round(step_next["x_ref"], 3),
                    "z": round(step_next["z_ref"], 3),
                    "soc": round(soc, 5),
                    "v_bus": round(v_bus_n, 4),
                    "v_cell": round(v_bus_n / n_cells, 4),
                    "i_pack": round(i_pack_n, 4),
                    "i_esc": round(step_next["p_elec_motor"] / max(v_bus_n, 0.1), 4),
                    "p_load": round(step_next["p_load"], 3),
                })
            if v_bus_n < v_bus_min:
                v_bus_min = v_bus_n
            t_avail_n = t_max_ref * ((v_bus_n / v_ref) ** 2)
            if t_avail_n < t_avail_min:
                t_avail_min = t_avail_n
            t_margin_n = t_avail_n / max(step_next["t_motor"], 1e-9)
            if t_margin_n < thrust_margin_min:
                thrust_margin_min = t_margin_n
            if step_next["t_motor"] > t_avail_n:
                thrust_saturated = True
            if i_pack_n > i_pack_max:
                i_pack_max = i_pack_n
            if i_pack_n > i_bat_max:
                c_rate_exceeded = True
            if v_bus_n < v_cut:
                undervoltage = True
            if v_bus_n < v_extrap_lim:
                extrap_warn = True
            break

    twr_static = (n_rotors * t_max_ref) / max(m_total * g, 1e-9)
    twr_min_dyn = (n_rotors * t_avail_min) / max(m_total * g, 1e-9)
    dyn_thrust_ratio = min(twr_min_dyn, thrust_margin_min)
    if thrust_saturated and dyn_thrust_ratio >= 1.0:
        dyn_thrust_ratio = 0.9999
    v_cell_min = v_bus_min / n_cells
    mission_completed = bool((t >= t_mission_end - 1e-3) and (not voltage_collapsed)) if mode == 1 else (not voltage_collapsed)
    soc_low = bool(soc < soc_cut) if mode == 1 else False

    e_bal_rel = abs(e_ocv - (e_load + e_int)) / max(abs(e_ocv), 1.0)
    e_pl_rel = abs(e_load - e_pload) / max(abs(e_load), 1.0)
    q_rel = abs((float(params.get("soc_init", 1.0)) - soc) * 3600.0 * c_eff - q_as) / max(abs(q_as), 1.0)

    return {
        "solver": "python_rk4",
        "mode": mode,
        "forward_power_bound": int(params.get("forward_power_bound", 0)),
        "t_mission_end_s": round(t_mission_end, 4),
        "t_end_s": round(t, 4),
        "mission_completed": mission_completed,
        "soc_end": round(soc, 6),
        "v_bus_min_v": round(v_bus_min, 5),
        "v_cell_min_v": round(v_cell_min, 5),
        "v_oc_min_v": round(v_oc_min, 5),
        "i_pack_max_a": round(i_pack_max, 5),
        "i_esc_max_a": round(i_esc_max_obs, 5),
        "p_load_max_w": round(p_load_max, 3),
        "t_motor_max_n": round(t_motor_max, 4),
        "t_max_avail_min_n": round(t_avail_min, 4),
        "twr_static": round(twr_static, 4),
        "twr_min_dynamic": round(twr_min_dyn, 4),
        "thrust_margin_min": round(thrust_margin_min, 4),
        "dynamic_thrust_ratio": round(dyn_thrust_ratio, 4),
        "t_soc_cutoff_s": round(t_soc_cut, 4),
        "t_v_cutoff_s": round(t_v_cut, 4),
        "e_ocv_wh": round(e_ocv / 3600.0, 4),
        "e_load_wh": round(e_load / 3600.0, 4),
        "e_int_wh": round(e_int / 3600.0, 4),
        "flags": {
            "voltage_collapsed": voltage_collapsed,
            "thrust_saturated": thrust_saturated,
            "esc_overcurrent": esc_overcurrent,
            "undervoltage": undervoltage,
            "c_rate_exceeded": c_rate_exceeded,
            "soc_low": soc_low,
            "mission_incomplete": not mission_completed,
        },
        "voltage_extrapolation_warn": extrap_warn,
        "integration_self_check": {
            "energy_balance_rel_err": e_bal_rel,
            "pload_energy_rel_err": e_pl_rel,
            "coulomb_rel_err": q_rel,
            "ok": max(e_bal_rel, e_pl_rel, q_rel) < 1e-4,
        },
        "trajectory": downsample_series(traj_raw, max_points=max_traj_points) if record_trajectory else [],
    }


def evaluate_static_baseline(
    params: dict[str, Any],
    *,
    twr_min: float = 2.0,
    dt: float = 0.5,
) -> dict[str, Any]:
    """Ideal zero-sag static estimate (constant 3.7 V/cell, zero R_pack) sharing Step-1 power."""
    n_cells = max(int(params["n_cells"]), 1)
    v_nom = n_cells * 3.7
    c_eff = float(params["c_eff_ah"])
    n_rot = max(int(params["n_rotors"]), 1)
    m = max(float(params["m_total"]), 1e-9)
    g = float(params["g"])
    t_max_ref = float(params["t_max_ref_n"])
    i_esc_max = float(params["i_esc_max"])
    i_bat_max = float(params["i_bat_max"])
    soc_cut = float(params["soc_cutoff"])

    safe_params = dict(params)
    safe_params["m_total"] = m
    safe_params["n_rotors"] = n_rot

    dur = mission_duration(safe_params)
    steps = max(int(math.ceil(dur / dt)), 1)
    h = dur / steps

    e_total_j = 0.0
    i_pack_max = 0.0
    i_esc_max_obs = 0.0
    t_motor_max = 0.0

    for k in range(steps + 1):
        t = k * h
        st = eval_trajectory_and_power(t, safe_params)
        weight = 0.5 if (k == 0 or k == steps) else 1.0
        e_total_j += weight * st["p_load"] * h
        i_pack = st["p_load"] / v_nom
        i_esc = st["p_elec_motor"] / v_nom
        if i_pack > i_pack_max:
            i_pack_max = i_pack
        if i_esc > i_esc_max_obs:
            i_esc_max_obs = i_esc
        if st["t_motor"] > t_motor_max:
            t_motor_max = st["t_motor"]

    ah_used = (e_total_j / v_nom) / 3600.0
    soc_end = float(params.get("soc_init", 1.0)) - ah_used / max(c_eff, 1e-9) if c_eff > 0.0 else -1.0
    twr_static = (n_rot * t_max_ref) / max(m * g, 1e-9)

    return {
        "v_bus_assumed_v": round(v_nom, 3),
        "mission_duration_s": round(dur, 2),
        "energy_wh": round(e_total_j / 3600.0, 3),
        "ah_used": round(ah_used, 4),
        "soc_end": round(soc_end, 5),
        "twr_static": round(twr_static, 4),
        "i_pack_max_a": round(i_pack_max, 3),
        "i_esc_max_a": round(i_esc_max_obs, 3),
        "t_motor_max_n": round(t_motor_max, 3),
        "soc_feasible_ideal": soc_end > 0.0,
        "twr_below_min": twr_static < twr_min,
        "soc_below_cutoff": soc_end < soc_cut,
        "esc_overcurrent": i_esc_max_obs > i_esc_max,
        "bat_overcurrent": i_pack_max > i_bat_max,
    }


__all__ = [
    "LIPO_OCV_SOC_BP",
    "LIPO_OCV_VOLT_BP",
    "compute_dynamic_stop_time",
    "downsample_series",
    "eval_propulsion_curve",
    "eval_trajectory_and_power",
    "evaluate_propulsion_loocv",
    "evaluate_static_baseline",
    "fit_propulsion_curve_nnls",
    "mission_duration",
    "ocv_cell_lipo",
    "simulate_battery_step",
    "simulate_mission_rk4",
    "trap_duration",
    "trap_eval",
]
