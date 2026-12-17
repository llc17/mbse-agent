"""Offline OMC compilation, DASSL simulation, and analytical verification probe for V13ControlPrimitives."""
from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import math
from pathlib import Path
import shutil
import sys

if __package__:
    from . import component_budget as budget, design_tool_server as server, design_tools as tools
else:
    import component_budget as budget
    import design_tools as tools
    if str(tools.ROOT.parent) not in sys.path:
        sys.path.insert(0, str(tools.ROOT.parent))
    from week14 import design_tool_server as server


PRIMITIVES_STOP = 2.0
PRIMITIVES_INTERVALS = 400
PRIMITIVES_MAX_STEP = 0.002
PRIMITIVES_LIBRARY_NAME = "V13ControlPrimitives.mo"
PRIMITIVES_PROBE_NAME = "V13ControlPrimitivesProbe.mo"
PRIMITIVES_BLOCK_NAMES = (
    "ContactConfirm",
    "TractionWheelDrive",
    "RateLimitedRamp",
    "SequentialStageLatch",
    "PitchGuard",
)

PRIMITIVES_PROBE_REQUIRED_COLUMNS = (
    "ccConfirmed",
    "ccLevel",
    "twdTorque",
    "twdEnvelope",
    "twdSlip",
    "twdSymErr",
    "twdZeroTorque",
    "rampY",
    "rampDydt",
    "latchCasStage",
    "latchCasDwell",
    "latchResStage",
    "latchResDwell",
    "latchFbStage",
    "latchFbY",
    "pgSpeedScale",
    "pgGuardBias",
    "pgSeverity",
    "pgActive",
    "intConfirmed",
    "intStage",
    "intRampY",
    "intSpeedScale",
    "intGuardActive",
    "intTorque",
    "intEnvelope",
    "intVel",
    "intOmega",
)

PRIMITIVES_PROBE_VAR_FILTER = (
    "^(time|" + "|".join(PRIMITIVES_PROBE_REQUIRED_COLUMNS) + ")$"
)


def _analytical_ramp_step(t: float, *, y0: float = 0.0, target: float = 0.30,
                          max_rate: float = 0.8, smooth_corner: float = 0.02) -> float:
    """Exact closed-form solution of dy/dt = max_rate * tanh((target - y) / smooth_corner)."""
    z0 = (target - y0) / smooth_corner
    return target - smooth_corner * math.asinh(math.sinh(z0) * math.exp(-max_rate * t / smooth_corner))


def _entry(observed: float, expected: float, tol: float, passed: bool) -> dict:
    return {
        "observed": float(observed),
        "expected": float(expected),
        "absolute_tolerance": float(tol),
        "pass": bool(passed),
    }


def read_primitives_probe_measurements(path) -> dict:
    """Read and validate V13ControlPrimitivesProbe CSV against analytical and closed-loop truth checks."""
    csv_path = Path(path)
    with csv_path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        raw_rows = list(reader)
    if not raw_rows or not reader.fieldnames or len(set(reader.fieldnames)) != len(reader.fieldnames):
        raise ValueError("控制原语探针 CSV 空白或表头重复。")

    rows: list[dict[str, float]] = []
    for raw in raw_rows:
        rec: dict[str, float] = {}
        for k, v in raw.items():
            if k is None:
                raise ValueError("控制原语探针 CSV 存在多余列。")
            key = k.strip().strip('"')
            if v is None:
                raise ValueError(f"控制原语探针 CSV 缺少列值：{key}")
            val = float(v)
            if not math.isfinite(val):
                raise ValueError(f"控制原语探针 CSV 含非有限数值：{key}")
            rec[key] = val
        rows.append(rec)

    if "time" not in rows[0]:
        raise ValueError("控制原语探针 CSV 缺少 time 列。")
    times = [row["time"] for row in rows]
    if (any(b < a for a, b in zip(times, times[1:]))
            or abs(times[0]) > 1e-9
            or abs(times[-1] - PRIMITIVES_STOP) > 1e-9):
        raise ValueError("控制原语探针 CSV 时间不连续有序或未覆盖完整观察窗 [0, 2.0]。")

    grid = {
        round(t * PRIMITIVES_INTERVALS / PRIMITIVES_STOP)
        for t in times
        if abs(t - round(t * PRIMITIVES_INTERVALS / PRIMITIVES_STOP) * PRIMITIVES_STOP / PRIMITIVES_INTERVALS) <= 1e-8
    }
    if not set(range(PRIMITIVES_INTERVALS + 1)).issubset(grid):
        raise ValueError("控制原语探针 CSV 缺少规定的 401 个输出时刻。")

    missing = [col for col in PRIMITIVES_PROBE_REQUIRED_COLUMNS if col not in rows[0]]
    if missing:
        raise ValueError(f"控制原语探针 CSV 缺少观测列：{', '.join(missing)}")

    def at(t_target: float) -> dict[str, float]:
        best_idx = None
        best_err = float("inf")
        for idx, t_val in enumerate(times):
            err = abs(t_val - t_target)
            if err <= best_err + 1e-12:
                best_err = err
                best_idx = idx
        if best_idx is None or best_err > 1e-6:
            raise ValueError(f"控制原语探针 CSV 缺少时刻 {t_target}。")
        return rows[best_idx]

    def slice_rows(t0: float, t1: float) -> list[dict[str, float]]:
        selected = [r for r in rows if t0 - 1e-9 <= r["time"] <= t1 + 1e-9]
        if not selected:
            raise ValueError(f"控制原语探针 CSV 在 [{t0}, {t1}] 内无数据。")
        return selected

    checks: dict[str, dict] = {}

    # --- 1. ContactConfirm checks ---
    r_cc_idle = at(0.05)
    checks["cc_idle@0.05"] = _entry(
        r_cc_idle["ccConfirmed"], 0.0, 1e-9,
        abs(r_cc_idle["ccConfirmed"]) < 1e-9 and abs(r_cc_idle["ccLevel"]) < 1e-6,
    )
    r_cc_bounce_mid = at(0.125)
    checks["cc_bounce_mid@0.125"] = _entry(
        r_cc_bounce_mid["ccLevel"], 0.5, 5e-3,
        abs(r_cc_bounce_mid["ccConfirmed"]) < 1e-9 and abs(r_cc_bounce_mid["ccLevel"] - 0.5) < 5e-3,
    )
    pre_confirm_max = max(r["ccConfirmed"] for r in slice_rows(0.0, 0.245))
    r_cc_post_bounce = at(0.16)
    checks["cc_bounce_rejected@0.0..0.245"] = _entry(
        pre_confirm_max, 0.0, 1e-9,
        pre_confirm_max < 1e-9 and abs(r_cc_post_bounce["ccLevel"]) < 1e-6,
    )
    r_cc_pre = at(0.225)
    checks["cc_hold_progress@0.225"] = _entry(
        r_cc_pre["ccLevel"], 0.5, 5e-3,
        abs(r_cc_pre["ccConfirmed"]) < 1e-9 and abs(r_cc_pre["ccLevel"] - 0.5) < 5e-3,
    )
    r_cc_conf = at(0.27)
    checks["cc_confirmed@0.27"] = _entry(
        r_cc_conf["ccConfirmed"], 1.0, 1e-9,
        abs(r_cc_conf["ccConfirmed"] - 1.0) < 1e-9 and abs(r_cc_conf["ccLevel"] - 1.0) < 1e-6,
    )
    hyst_min_conf = min(r["ccConfirmed"] for r in slice_rows(0.405, 0.595))
    hyst_min_lvl = min(r["ccLevel"] for r in slice_rows(0.405, 0.595))
    checks["cc_hysteresis_hold@0.405..0.595"] = _entry(
        hyst_min_conf, 1.0, 1e-9,
        abs(hyst_min_conf - 1.0) < 1e-9 and hyst_min_lvl > 1.0 - 1e-6,
    )
    r_cc_drop_mid = at(0.605)
    r_cc_recovered = at(0.70)
    dropout_min_conf = min(r["ccConfirmed"] for r in slice_rows(0.60, 0.795))
    checks["cc_brief_dropout_immune@0.60..0.795"] = _entry(
        dropout_min_conf, 1.0, 1e-9,
        abs(dropout_min_conf - 1.0) < 1e-9
        and abs(r_cc_drop_mid["ccLevel"] - 0.75) < 1e-2
        and abs(r_cc_recovered["ccLevel"] - 1.0) < 1e-6,
    )
    rel_max_conf = max(r["ccConfirmed"] for r in slice_rows(0.83, 0.995))
    rel_max_lvl = max(r["ccLevel"] for r in slice_rows(0.83, 0.995))
    checks["cc_sustained_release@0.83..0.995"] = _entry(
        rel_max_conf, 0.0, 1e-9,
        rel_max_conf < 1e-9 and rel_max_lvl < 1e-6,
    )
    preconf_drop_max = max(r["ccConfirmed"] for r in slice_rows(1.00, 1.14))
    r_cc_108 = at(1.08)
    checks["cc_preconfirm_hysteresis_drop_rejected@1.00..1.14"] = _entry(
        preconf_drop_max, 0.0, 1e-9,
        preconf_drop_max < 1e-9 and abs(r_cc_108["ccLevel"]) < 1e-6,
    )
    r_cc_end = at(2.0)
    checks["cc_reconfirmed@2.0"] = _entry(
        r_cc_end["ccConfirmed"], 1.0, 1e-9,
        abs(r_cc_end["ccConfirmed"] - 1.0) < 1e-9 and abs(r_cc_end["ccLevel"] - 1.0) < 1e-6,
    )

    # --- 2. TractionWheelDrive checks ---
    r_air_cap = at(0.10)
    exp_air_cap = 0.5 * math.tanh(60.0)
    checks["twd_airborne_capped@0.10"] = _entry(
        r_air_cap["twdTorque"], exp_air_cap, 1e-6,
        abs(r_air_cap["twdEnvelope"] - 0.5) < 1e-9
        and abs(r_air_cap["twdTorque"] - exp_air_cap) < 1e-6
        and abs(r_air_cap["twdTorque"]) <= 0.5 + 1e-9,
    )
    r_air_track = at(0.30)
    checks["twd_airborne_omega_track@0.30"] = _entry(
        r_air_track["twdTorque"], 0.0, 1e-9,
        abs(r_air_track["twdEnvelope"] - 0.5) < 1e-9
        and abs(r_air_track["twdTorque"]) < 1e-9
        and abs(r_air_track["twdSlip"] - 0.6) < 1e-9,
    )
    r_light_sat = at(0.50)
    exp_light_sat = 5.4 * math.tanh(135.0 / 5.4)
    checks["twd_light_load_traction_limit@0.50"] = _entry(
        r_light_sat["twdTorque"], exp_light_sat, 1e-6,
        abs(r_light_sat["twdEnvelope"] - 5.4) < 1e-9
        and abs(r_light_sat["twdTorque"] - exp_light_sat) < 1e-6,
    )
    r_light_smooth = at(0.70)
    exp_light_smooth = 5.4 * math.tanh(4.0 / 5.4)
    checks["twd_light_load_smooth@0.70"] = _entry(
        r_light_smooth["twdTorque"], exp_light_smooth, 1e-6,
        abs(r_light_smooth["twdEnvelope"] - 5.4) < 1e-9
        and abs(r_light_smooth["twdTorque"] - exp_light_smooth) < 1e-6
        and abs(r_light_smooth["twdSlip"] - 0.005) < 1e-9,
    )
    r_heavy = at(1.00)
    exp_heavy_raw = 250.0 * (2000.0 / 2050.0) + 15.0 * (1.0 / 0.15)
    exp_heavy = 100.0 * math.tanh(exp_heavy_raw / 100.0)
    checks["twd_heavy_load_rated_clamp@1.00"] = _entry(
        r_heavy["twdTorque"], exp_heavy, 1e-6,
        abs(r_heavy["twdEnvelope"] - 100.0) < 1e-9
        and abs(r_heavy["twdTorque"] - exp_heavy) < 1e-6,
    )
    r_slip = at(1.40)
    exp_slip_tau = 10.8 * math.tanh(-230.0 / 10.8)
    checks["twd_overspeed_slip_suppression@1.40"] = _entry(
        r_slip["twdTorque"], exp_slip_tau, 1e-6,
        abs(r_slip["twdEnvelope"] - 10.8) < 1e-9
        and abs(r_slip["twdSlip"] - 2.70) < 1e-9
        and abs(r_slip["twdTorque"] - exp_slip_tau) < 1e-6
        and r_slip["twdTorque"] < -10.0,
    )
    r_rev = at(1.80)
    exp_rev_raw = 250.0 * (-0.10) * (100.0 / 150.0) + 15.0 * (-2.0 - (-1.5))
    exp_rev = 10.8 * math.tanh(exp_rev_raw / 10.8)
    checks["twd_reverse_braking@1.80"] = _entry(
        r_rev["twdTorque"], exp_rev, 1e-6,
        abs(r_rev["twdEnvelope"] - 10.8) < 1e-9
        and abs(r_rev["twdSlip"] + 0.025) < 1e-9
        and abs(r_rev["twdTorque"] - exp_rev) < 1e-6,
    )
    max_sym_err = max(abs(r["twdSymErr"]) for r in rows)
    checks["twd_reverse_symmetry_max_err"] = _entry(max_sym_err, 0.0, 1e-11, max_sym_err < 1e-11)
    max_zero_tau = max(abs(r["twdZeroTorque"]) for r in rows)
    checks["twd_zero_torque_limit_max"] = _entry(max_zero_tau, 0.0, 1e-12, max_zero_tau < 1e-12)

    # --- 3. RateLimitedRamp checks (analytical step + upper/lower clamps) ---
    ramp_step_rows = slice_rows(0.0, 0.745)
    max_ramp_err = max(
        abs(r["rampY"] - _analytical_ramp_step(r["time"]))
        for r in ramp_step_rows
    )
    checks["ramp_analytical_step_max_err"] = _entry(max_ramp_err, 0.0, 1e-5, max_ramp_err < 1e-5)
    max_ramp_rate = max(abs(r["rampDydt"]) for r in rows)
    checks["ramp_slew_rate_bound_max"] = _entry(max_ramp_rate, 0.8, 1e-9, max_ramp_rate <= 0.8 + 1e-9)
    r_ramp_hi = at(1.10)
    max_ramp_y = max(r["rampY"] for r in rows)
    checks["ramp_upper_clamp@1.10"] = _entry(
        r_ramp_hi["rampY"], 0.40, 1e-4,
        abs(r_ramp_hi["rampY"] - 0.40) < 1e-4 and max_ramp_y <= 0.40 + 1e-9,
    )
    r_ramp_lo = at(2.0)
    min_ramp_y = min(r["rampY"] for r in rows)
    checks["ramp_lower_clamp@2.0"] = _entry(
        r_ramp_lo["rampY"], -0.15, 1e-3,
        abs(r_ramp_lo["rampY"] + 0.15) < 1e-3 and min_ramp_y >= -0.15 - 1e-9,
    )

    # --- 4. SequentialStageLatch checks ---
    cas_stages = [round(r["latchCasStage"]) for r in rows]
    cas_monotonic = all(0 <= (b - a) <= 1 for a, b in zip(cas_stages, cas_stages[1:]))
    checks["latch_anti_cascade_sequence"] = _entry(
        at(0.35)["latchCasStage"], 4.0, 1e-9,
        cas_monotonic
        and round(at(0.05)["latchCasStage"]) == 1
        and round(at(0.15)["latchCasStage"]) == 2
        and round(at(0.25)["latchCasStage"]) == 3
        and round(at(0.35)["latchCasStage"]) == 4,
    )
    post_drop_min = min(round(r["latchCasStage"]) for r in slice_rows(0.35, 2.0))
    post_drop_max = max(round(r["latchCasStage"]) for r in slice_rows(0.35, 2.0))
    checks["latch_anti_rollback@0.35..2.0"] = _entry(
        float(post_drop_min), 4.0, 1e-9,
        post_drop_min == 4 and post_drop_max == 4,
    )
    checks["latch_reset_and_readvance"] = _entry(
        at(0.70)["latchResStage"], 1.0, 1e-9,
        round(at(0.10)["latchResStage"]) == 1
        and round(at(0.30)["latchResStage"]) == 2
        and round(at(0.50)["latchResStage"]) == 3
        and round(at(0.70)["latchResStage"]) == 1
        and round(at(0.90)["latchResStage"]) == 2
        and round(at(2.0)["latchResStage"]) == 2,
    )
    fb_stages = [round(r["latchFbStage"]) for r in rows]
    fb_monotonic = all(0 <= (b - a) <= 1 for a, b in zip(fb_stages, fb_stages[1:]))
    r_fb_end = at(2.0)
    checks["latch_closed_loop_feedback"] = _entry(
        r_fb_end["latchFbY"], 0.85, 1e-3,
        fb_monotonic
        and round(at(0.05)["latchFbStage"]) == 1
        and round(at(0.35)["latchFbStage"]) == 2
        and round(r_fb_end["latchFbStage"]) == 3
        and abs(r_fb_end["latchFbY"] - 0.85) < 1e-3,
    )

    # --- 5. PitchGuard checks ---
    r_pg_dead = at(0.20)
    checks["pg_deadband@0.20"] = _entry(
        r_pg_dead["pgSeverity"], 0.0, 1e-12,
        abs(r_pg_dead["pgSeverity"]) < 1e-12
        and abs(r_pg_dead["pgSpeedScale"] - 1.0) < 1e-12
        and abs(r_pg_dead["pgGuardBias"]) < 1e-12
        and abs(r_pg_dead["pgActive"]) < 1e-9,
    )
    r_pg_up_mid = at(0.60)
    exp_bias_up_mid = math.tanh(-0.25)
    checks["pg_nose_up_mid@0.60"] = _entry(
        r_pg_up_mid["pgGuardBias"], exp_bias_up_mid, 1e-9,
        abs(r_pg_up_mid["pgSeverity"] - 0.5) < 1e-9
        and abs(r_pg_up_mid["pgSpeedScale"] - 0.6) < 1e-9
        and abs(r_pg_up_mid["pgGuardBias"] - exp_bias_up_mid) < 1e-9
        and abs(r_pg_up_mid["pgActive"] - 1.0) < 1e-9,
    )
    r_pg_up_hard = at(1.00)
    exp_bias_up_hard = math.tanh(-0.95)
    checks["pg_nose_up_hard@1.00"] = _entry(
        r_pg_up_hard["pgGuardBias"], exp_bias_up_hard, 1e-9,
        abs(r_pg_up_hard["pgSeverity"] - 1.0) < 1e-9
        and abs(r_pg_up_hard["pgSpeedScale"] - 0.20) < 1e-9
        and abs(r_pg_up_hard["pgGuardBias"] - exp_bias_up_hard) < 1e-9
        and abs(r_pg_up_hard["pgActive"] - 1.0) < 1e-9,
    )
    r_pg_dn_mid = at(1.40)
    exp_bias_dn_mid = math.tanh(0.25)
    checks["pg_nose_down_mid@1.40"] = _entry(
        r_pg_dn_mid["pgGuardBias"], exp_bias_dn_mid, 1e-9,
        abs(r_pg_dn_mid["pgSeverity"] - 0.5) < 1e-9
        and abs(r_pg_dn_mid["pgSpeedScale"] - 0.6) < 1e-9
        and abs(r_pg_dn_mid["pgGuardBias"] - exp_bias_dn_mid) < 1e-9
        and abs(r_pg_dn_mid["pgActive"] - 1.0) < 1e-9,
    )
    r_pg_dn_hard = at(1.80)
    exp_bias_dn_hard = math.tanh(0.95)
    checks["pg_nose_down_hard@1.80"] = _entry(
        r_pg_dn_hard["pgGuardBias"], exp_bias_dn_hard, 1e-9,
        abs(r_pg_dn_hard["pgSeverity"] - 1.0) < 1e-9
        and abs(r_pg_dn_hard["pgSpeedScale"] - 0.20) < 1e-9
        and abs(r_pg_dn_hard["pgGuardBias"] - exp_bias_dn_hard) < 1e-9
        and abs(r_pg_dn_hard["pgActive"] - 1.0) < 1e-9,
    )

    # --- 6. Integrated 5-primitive closed-loop coupling checks ---
    r_int_air = at(0.05)
    checks["int_initial_airborne@0.05"] = _entry(
        r_int_air["intStage"], 1.0, 1e-9,
        abs(r_int_air["intConfirmed"]) < 1e-9
        and round(r_int_air["intStage"]) == 1
        and abs(r_int_air["intRampY"]) < 1e-9
        and abs(r_int_air["intTorque"]) < 1e-9
        and abs(r_int_air["intVel"]) < 1e-9,
    )
    r_int_s2 = at(0.25)
    checks["int_contact_confirmed_stage2@0.25"] = _entry(
        r_int_s2["intStage"], 2.0, 1e-9,
        abs(r_int_s2["intConfirmed"] - 1.0) < 1e-9
        and round(r_int_s2["intStage"]) == 2
        and r_int_s2["intTorque"] > 0.0
        and r_int_s2["intVel"] > 0.0,
    )
    int_stages = [round(r["intStage"]) for r in rows]
    int_monotonic = all(0 <= (b - a) <= 1 for a, b in zip(int_stages, int_stages[1:]))
    r_int_pre_dist = at(1.05)
    checks["int_stage_monotonic_reaches_3@1.05"] = _entry(
        r_int_pre_dist["intStage"], 3.0, 1e-9,
        int_monotonic and round(r_int_pre_dist["intStage"]) == 3 and r_int_pre_dist["intVel"] > 0.45,
    )
    r_int_dist = at(1.30)
    checks["int_pitch_guard_derates@1.30"] = _entry(
        r_int_dist["intSpeedScale"], 0.37, 0.25,
        abs(r_int_dist["intGuardActive"] - 1.0) < 1e-9 and r_int_dist["intSpeedScale"] < 0.45,
    )
    r_int_end = at(1.95)
    checks["int_pitch_guard_recovers@1.95"] = _entry(
        r_int_end["intSpeedScale"], 1.0, 1e-3,
        abs(r_int_end["intGuardActive"]) < 1e-9
        and r_int_end["intSpeedScale"] > 0.999
        and round(r_int_end["intStage"]) == 3
        and r_int_end["intVel"] > 0.45,
    )
    max_env_excess = max(abs(r["intTorque"]) - r["intEnvelope"] for r in rows)
    checks["int_torque_within_envelope"] = _entry(max_env_excess, 0.0, 1e-8, max_env_excess <= 1e-8)

    return {
        "rows": len(rows),
        "start": times[0],
        "stop": times[-1],
        "checks": checks,
    }


def compile_primitives_probe(work, sources, deadline, permission) -> dict:
    """Compile V13ControlPrimitives.mo + V13ControlPrimitivesProbe.mo via OMC."""
    work = Path(work)
    for filename, data in sources.items():
        (work / filename).write_bytes(data)
    script = f'''print("__V13_OMC__=" + getVersion() + "\\n");
setCommandLineOptions("--ignoreCommandLineOptionsAnnotation=true --ignoreSimulationFlagsAnnotation=true");
msl := loadModel(Modelica);
print("__V13_MSL__=" + getVersion(Modelica) + "\\n");
lib := loadFile("{PRIMITIVES_LIBRARY_NAME}", uses=false, allowWithin=false);
probe := loadFile("{PRIMITIVES_PROBE_NAME}", uses=false, allowWithin=false);
loadErr := getErrorString();
print("__V13_LOADED__=" + String(msl and lib and probe) + "\\n");
checked := checkModel(V13ControlPrimitivesProbe);
print("__V13_CHECK__=" + checked + "\\n");
built := buildModel(V13ControlPrimitivesProbe, startTime=0, stopTime={PRIMITIVES_STOP}, numberOfIntervals={PRIMITIVES_INTERVALS}, tolerance=1e-8, method="dassl", outputFormat="csv", fileNamePrefix="model", variableFilter="{PRIMITIVES_PROBE_VAR_FILTER}");
print("__V13_EXE__=" + built[1] + "\\n");
print("__V13_ERRORS__=" + loadErr + getErrorString() + "\\n");
print("__V13_ERRORS_END__\\n");
'''
    (work / "probe.mos").write_text(script, encoding="ascii", newline="\n")
    process = server.run_external(
        [str(tools.OMC), "probe.mos"],
        work,
        work,
        "compile",
        permission["编译超时秒"],
        deadline,
    )
    result = {"status": process["status"], "process": process, "build_path": str(work)}
    stdout_path = work / "compile.stdout.log"
    stderr_path = work / "compile.stderr.log"
    log = stdout_path.read_text(encoding="utf-8", errors="replace") if stdout_path.is_file() else ""
    stderr_log = stderr_path.read_text(encoding="utf-8", errors="replace") if stderr_path.is_file() else ""
    error_lines = server.extract_omc_errors(log, stderr_log)
    result["omc_errors"] = "\n".join(error_lines)
    result["omc_error_lines"] = error_lines
    if process["status"] != "PASS":
        return result
    exe = server.generated_executable(work, server.omc_marker(log, "__V13_EXE__"))
    check = server.omc_marker(log, "__V13_CHECK__")
    result.update(
        omc_version=server.omc_marker(log, "__V13_OMC__"),
        msl_version=server.omc_marker(log, "__V13_MSL__"),
        check_model=check,
        loaded=server.omc_marker(log, "__V13_LOADED__"),
    )
    if (exe is None
            or not (work / "model_init.xml").is_file()
            or result["loaded"] != "true"
            or not ("completed successfully" in check.lower() or check.lower() == "true")):
        result.update(status="FAIL", reason="V13ControlPrimitives 探针未取得同次载入、模型检查和真实可执行文件。")
    else:
        result.update(
            executable=str(exe),
            executable_sha256=tools.digest_file(exe),
            init_sha256=tools.digest_file(work / "model_init.xml"),
        )
    return result


def simulate_primitives_probe(work, compiled, deadline, permission) -> dict:
    """Run the compiled V13ControlPrimitivesProbe executable under DASSL and verify CSV outputs."""
    work = Path(work)
    exe = tools.inside(compiled["executable"], work)
    if (tools.digest_file(exe) != compiled["executable_sha256"]
            or tools.digest_file(work / "model_init.xml") != compiled["init_sha256"]):
        raise ValueError("V13ControlPrimitives 探针可执行文件或初始化文件与同次编译回执不一致。")
    csv_path = work / "probe_res.csv"
    if csv_path.exists():
        raise ValueError("本次控制原语探针运行的位置已有轨迹。")
    process = server.run_external(
        [str(exe), "-s=dassl", f"-maxStepSize={PRIMITIVES_MAX_STEP}", "-r=" + csv_path.name],
        work,
        work,
        "simulate",
        permission["仿真超时秒"],
        deadline,
    )
    result = {"status": process["status"], "process": process, "csv_path": str(csv_path)}
    if csv_path.is_file():
        result["csv_sha256"] = tools.digest_file(csv_path)
    if result["status"] == "PASS":
        try:
            result.update(read_primitives_probe_measurements(csv_path))
            if not all(item["pass"] for item in result["checks"].values()):
                failed = [k for k, v in result["checks"].items() if not v["pass"]]
                result.update(status="FAIL", reason=f"V13ControlPrimitives 探针实测值与真值不符：{', '.join(failed)}")
        except (ValueError, KeyError, OSError, csv.Error) as exc:
            result.update(status="FAIL", reason=f"V13ControlPrimitives 探针轨迹读回失败：{exc}")
    return result


def ensure_primitives_probe(project=None, *, timeout_s=300, work_dir=None) -> dict:
    """Verify or run the offline V13ControlPrimitives probe and cache verified evidence."""
    names = (PRIMITIVES_LIBRARY_NAME, PRIMITIVES_PROBE_NAME)
    sources = {name: (budget.MODULES / name).read_bytes() for name in names}
    lib_sha, probe_sha = [sha256(sources[name]).hexdigest() for name in names]
    binding = sha256((lib_sha + probe_sha).encode("ascii")).hexdigest()

    use_cache = work_dir is None
    if use_cache:
        target_dir = tools.ROOT / "results" / "component-probe-cache" / ("control-primitives-probe-" + binding[:16])
    else:
        target_dir = Path(work_dir).resolve()

    compile_json = target_dir / "compile.result.json"
    sim_json = target_dir / "simulate.result.json"

    def _valid_cached():
        if not (compile_json.is_file() and sim_json.is_file()):
            return None
        try:
            compiled = json.loads(compile_json.read_bytes())
            sim = json.loads(sim_json.read_bytes())
            if compiled.get("status") != "PASS" or sim.get("status") != "PASS":
                return None
            for rec in (compiled, sim):
                if rec.get("library_sha256") != lib_sha or rec.get("probe_sha256") != probe_sha:
                    return None
            if not sim.get("checks") or not all(c.get("pass") for c in sim["checks"].values()):
                return None
            for path, digest in (
                (target_dir / PRIMITIVES_LIBRARY_NAME, lib_sha),
                (target_dir / PRIMITIVES_PROBE_NAME, probe_sha),
                (tools.inside(compiled["executable"], target_dir), compiled["executable_sha256"]),
                (tools.inside(sim["csv_path"], target_dir), sim["csv_sha256"]),
            ):
                if tools.digest_file(path) != digest:
                    return None
            return {
                "library_sha256": lib_sha,
                "probe_sha256": probe_sha,
                "binding_sha256": binding,
                "csv_sha256": sim["csv_sha256"],
                "probe_dir": str(target_dir),
                "omc_version": compiled.get("omc_version", ""),
                "msl_version": compiled.get("msl_version", ""),
                "omc_error_lines": compiled.get("omc_error_lines", []),
                "compile_duration_s": compiled.get("process", {}).get("duration_s"),
                "simulate_duration_s": sim.get("process", {}).get("duration_s"),
                "checks_passed": len(sim["checks"]),
                "reused": True,
            }
        except (OSError, ValueError, KeyError):
            return None

    if use_cache:
        cached = _valid_cached()
        if cached is not None:
            return cached

    if not tools.OMC.is_file():
        raise ValueError(f"本机缺少 OpenModelica（当前探测：{tools.OMC}），无法验证 V13ControlPrimitives 控制原语库。")

    if project is not None:
        authority, _, deadline = tools.tool_authority(project)
        timeouts = {
            "编译超时秒": int(authority.get("编译超时秒", timeout_s)),
            "仿真超时秒": int(authority.get("仿真超时秒", timeout_s)),
        }
    else:
        cap = max(1, int(timeout_s))
        deadline = datetime.now(timezone.utc) + timedelta(seconds=cap * 2)
        timeouts = {"编译超时秒": cap, "仿真超时秒": cap}

    if use_cache and target_dir.exists():
        shutil.rmtree(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    compiled = compile_primitives_probe(target_dir, sources, deadline, timeouts)
    compiled.update(
        library_sha256=lib_sha,
        probe_sha256=probe_sha,
        finished_utc=datetime.now(timezone.utc).isoformat(),
    )
    server.save_json(compile_json, compiled)
    if compiled["status"] != "PASS":
        raise ValueError(f"V13ControlPrimitives 预验证编译失败：{compiled.get('reason', '详见编译日志')}")

    sim = simulate_primitives_probe(target_dir, compiled, deadline, timeouts)
    sim.update(
        library_sha256=lib_sha,
        probe_sha256=probe_sha,
        finished_utc=datetime.now(timezone.utc).isoformat(),
    )
    server.save_json(sim_json, sim)
    if sim["status"] != "PASS":
        raise ValueError(f"V13ControlPrimitives 预验证仿真失败：{sim.get('reason', '详见仿真日志')}")

    verified = _valid_cached()
    if verified is None:
        raise ValueError("V13ControlPrimitives 预验证证据核对失败。")
    verified["reused"] = False
    return verified
