"""100% read-only quantitative physical diagnoser for ``multirotor_uav`` (plus M3 decision schema).

Invariants:
- When ``save=False`` (default), writes ZERO bytes anywhere inside ``project_dir``;
- Computes exact quantitative deficits across R1..R8 (including dynamic thrust saturation R7
  and pack/PDB continuous overcurrent R8) and voltage collapse flags;
- Runs 0-cost ``scan_discrete_feasible_space`` passing through unchanged single-unit overrides
  (such as ``fc.avionicsPowerW``) to output ALL feasible candidate upgrades and the minimal baseline;
- Provides the frozen M3 ``design_decision.schema.json`` contract (excluding redlines from LLM edits).
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from typing import Any

from mbse_core.eids.projector import project_generic_ir_to_eids
from mbse_core.runtime.project_store import assert_writable_project_dir
from mbse_core.sysml.generic_extractor import extract_generic_ir
from mbse_core.sysml.generic_validator import validate_generic_ir
from mbse_core.sysml.parser import SysMLSyntaxError, ensure_parser_warmed, parse_sysml

from .catalog import LoadedCatalog, load_catalog, scan_discrete_feasible_space
from .interface_rules import evaluate_eids_view_interface_rules
from .reference_solver import mission_duration, simulate_mission_rk4
from .sysml_builder import read_back_canonical_state_from_sysml

_SPEED_REDUCTION_GRID_MPS: tuple[float, ...] = (16.0, 14.0, 12.0, 10.0, 8.0, 7.0, 6.0, 5.0, 4.0, 3.0, 2.0)

M3_DESIGN_DECISION_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "V15_M3_MultirotorDesignDecision",
    "description": "Controlled M3 LLM design & repair decision payload (redlines strictly excluded).",
    "type": "object",
    "required": ["action", "rationale"],
    "additionalProperties": False,
    "properties": {
        "action": {
            "type": "string",
            "enum": [
                "apply_design_decision",
                "switch_kit",
                "switch_rotor_config",
                "adjust_cruise_speed",
                "stop_infeasible",
            ],
        },
        "kit_id": {"type": "string"},
        "battery_id": {"type": "string"},
        "rotor_config": {"type": "string", "enum": ["X4", "X6"]},
        "cruise_speed_mps": {"type": "number", "minimum": 2.0, "maximum": 18.0},
        "wheelbase_m": {"type": "number", "exclusiveMinimum": 0.0},
        "rationale": {"type": "string", "minLength": 1},
    },
}


def _scan_same_hardware_cruise_speed_reductions(
    derived: dict[str, Any],
    *,
    max_results: int = 3,
) -> list[dict[str, Any]]:
    """Lightweight 0-cost scan of lower cruise speeds on the SAME hardware (bridging to M3 ``adjust_cruise_speed``)."""
    mission = derived.get("mission") or {}
    redlines = derived.get("redlines") or {}
    sim_base = derived.get("sim_params") or {}
    rng = float(mission.get("range_oneway_m", 0.0))
    cur_speed = float(mission.get("cruise_speed_mps", 0.0))
    if rng <= 0.0 or cur_speed <= 2.0:
        return []
    if float(derived.get("twr_static", 0.0)) < float(redlines.get("min_twr", 1.5)) - 1e-9:
        return []
    if float(derived.get("tip_clearance_m", 0.0)) <= 0.0:
        return []

    min_twr = float(redlines["min_twr"])
    min_soc = float(redlines["min_soc_end"])
    v_cut = float(redlines["v_cutoff_cell_v"])
    i_esc_lim = float(redlines["i_esc_max_a"])
    i_bat_lim = float(redlines.get("i_bat_max_a", sim_base.get("i_bat_max", 0.0)))

    candidates = [v for v in _SPEED_REDUCTION_GRID_MPS if 2.0 <= v < cur_speed - 0.25]
    hits: list[dict[str, Any]] = []
    for v_cand in candidates:
        p_u = dict(sim_base)
        p_u["v_cruise"] = float(v_cand)
        p_u["forward_power_bound"] = 1
        try:
            coarse = simulate_mission_rk4(p_u, dt=0.5, record_trajectory=False)
        except (ValueError, ZeroDivisionError):
            continue
        if (
            not coarse["mission_completed"]
            or float(coarse["soc_end"]) < min_soc - 0.015
            or float(coarse["v_cell_min_v"]) < v_cut - 0.06
            or float(coarse["i_esc_max_a"]) > i_esc_lim * 1.12
            or float(coarse["i_pack_max_a"]) > i_bat_lim * 1.12
            or float(coarse["dynamic_thrust_ratio"]) < 0.92
        ):
            continue

        dyn_u = simulate_mission_rk4(p_u, dt=0.05, record_trajectory=False)
        p_l = dict(p_u)
        p_l["forward_power_bound"] = 0
        dyn_l = simulate_mission_rk4(p_l, dt=0.05, record_trajectory=False)

        completed = bool(dyn_u["mission_completed"] and dyn_l["mission_completed"])
        soc_end = min(float(dyn_u["soc_end"]), float(dyn_l["soc_end"]))
        v_cell_min = min(float(dyn_u["v_cell_min_v"]), float(dyn_l["v_cell_min_v"]))
        i_esc_max = max(float(dyn_u["i_esc_max_a"]), float(dyn_l["i_esc_max_a"]))
        i_pack_max = max(float(dyn_u["i_pack_max_a"]), float(dyn_l["i_pack_max_a"]))
        dyn_thrust = min(float(dyn_u["dynamic_thrust_ratio"]), float(dyn_l["dynamic_thrust_ratio"]))
        thrust_sat = bool(dyn_u["flags"]["thrust_saturated"] or dyn_l["flags"]["thrust_saturated"])
        pack_oc = bool(dyn_u["flags"]["c_rate_exceeded"] or dyn_l["flags"]["c_rate_exceeded"])
        twr_val = float(dyn_u["twr_static"])

        if (
            completed
            and twr_val >= min_twr
            and soc_end >= min_soc
            and v_cell_min >= v_cut
            and i_esc_max <= i_esc_lim
            and dyn_thrust >= 1.0
            and (not thrust_sat)
            and i_pack_max <= i_bat_lim
            and (not pack_oc)
        ):
            hits.append({
                "action": "adjust_cruise_speed",
                "cruise_speed_mps": float(v_cand),
                "current_cruise_speed_mps": round(cur_speed, 3),
                "soc_end_worst": round(soc_end, 4),
                "v_cell_min_worst_v": round(v_cell_min, 4),
                "i_esc_max_worst_a": round(i_esc_max, 3),
                "i_pack_max_worst_a": round(i_pack_max, 3),
                "dynamic_thrust_ratio_worst": round(dyn_thrust, 4),
                "mission_duration_s": round(mission_duration(p_u), 2),
            })
            if len(hits) >= max_results:
                break
    return hits


def diagnose_uav_project(
    project_dir: Path,
    *,
    save: bool = False,
    catalog: LoadedCatalog | None = None,
) -> dict[str, Any]:
    """Perform quantitative physical diagnosis on a UAV project (100% read-only when ``save=False``)."""
    pdir = assert_writable_project_dir(project_dir) if save else Path(project_dir)
    sysml_path = pdir / "model.sysml"
    if not sysml_path.is_file():
        return {
            "status": "error",
            "root_cause_code": "MISSING_MODEL",
            "backend": "V15MultirotorOMC",
            "read_only_verified": not save,
            "brief_text": f"项目缺少规范源模型：{sysml_path}",
            "evidence_path": None,
        }

    cat = catalog or load_catalog()
    ensure_parser_warmed(announce=False)
    sysml_bytes = sysml_path.read_bytes()
    sysml_sha = hashlib.sha256(sysml_bytes).hexdigest()
    sysml_text = sysml_bytes.decode("utf-8-sig")

    try:
        parsed = parse_sysml(sysml_text)
        ir = extract_generic_ir(parsed)
    except (SysMLSyntaxError, ValueError, KeyError) as exc:
        return {
            "status": "error",
            "root_cause_code": "INVALID_MODEL",
            "backend": "V15MultirotorOMC",
            "read_only_verified": not save,
            "errors": [str(exc)],
            "brief_text": f"规范源模型解析失败（已安全拦截，未崩溃）：{exc}",
            "evidence_path": None,
            "deficits": {},
            "feasible_candidates": [],
            "minimal_upgrade": None,
            "cruise_speed_hint": None,
            "feasible_speed_reductions": [],
            "m3_decision_schema": M3_DESIGN_DECISION_SCHEMA,
        }

    val = validate_generic_ir(ir)
    if not val.ok:
        val_errs = [f"{e.code}: {e.message}" for e in val.errors]
        return {
            "status": "error",
            "root_cause_code": "INVALID_MODEL",
            "backend": "V15MultirotorOMC",
            "read_only_verified": not save,
            "errors": val_errs,
            "brief_text": "规范源模型语义校验未通过，无法执行诊断：" + "；".join(val_errs),
            "evidence_path": None,
            "deficits": {},
            "feasible_candidates": [],
            "minimal_upgrade": None,
            "cruise_speed_hint": None,
            "feasible_speed_reductions": [],
            "m3_decision_schema": M3_DESIGN_DECISION_SCHEMA,
        }

    eids_view = project_generic_ir_to_eids(ir, domain="multirotor_uav")
    iface_findings = evaluate_eids_view_interface_rules(eids_view)
    bounds_errs = [
        f"[{f.rule_id}] {f.message}"
        for f in iface_findings
        if f.severity == "ERROR"
        and (
            f.rule_id == "EIDS-03-BOUNDS"
            or (f.rule_id == "EIDS-03-CONSIST" and f.target in ("Vehicle.n_rotors", "Vehicle.equivalent_groups"))
        )
    ]
    if bounds_errs:
        return {
            "status": "error",
            "root_cause_code": "INVALID_MODEL_BOUNDS",
            "backend": "V15MultirotorOMC",
            "read_only_verified": not save,
            "errors": bounds_errs,
            "brief_text": "规范源模型存在非法物理参数，诊断前置拦截（未崩溃）：" + "；".join(bounds_errs),
            "evidence_path": None,
            "deficits": {},
            "feasible_candidates": [],
            "minimal_upgrade": None,
            "cruise_speed_hint": None,
            "feasible_speed_reductions": [],
            "m3_decision_schema": M3_DESIGN_DECISION_SCHEMA,
        }

    try:
        canon = read_back_canonical_state_from_sysml(sysml_text, catalog=cat)
    except (SysMLSyntaxError, ValueError, KeyError) as exc:
        return {
            "status": "error",
            "root_cause_code": "INVALID_MODEL",
            "backend": "V15MultirotorOMC",
            "read_only_verified": not save,
            "errors": [str(exc)],
            "brief_text": f"规范源模型参数回读失败：{exc}",
            "evidence_path": None,
            "deficits": {},
            "feasible_candidates": [],
            "minimal_upgrade": None,
            "cruise_speed_hint": None,
            "feasible_speed_reductions": [],
            "m3_decision_schema": M3_DESIGN_DECISION_SCHEMA,
        }

    derived = canon["derived"]
    unit_overrides = canon["unit_overrides"]

    judge_path = pdir / "judge.json"
    if not judge_path.is_file():
        brief = (
            f"当前项目尚未运行仿真（无 judge.json）。当前配置：{derived['rotor_config']} / "
            f"{derived['kit_id']} / {derived['battery_id']}，静态推重比 {derived['twr_static']:.2f}。"
        )
        return {
            "status": "ok",
            "root_cause_code": "NOT_RUN",
            "backend": "V15MultirotorOMC",
            "read_only_verified": not save,
            "brief_text": brief,
            "evidence_path": None,
            "deficits": {},
            "feasible_candidates": [],
            "minimal_upgrade": None,
            "cruise_speed_hint": None,
            "feasible_speed_reductions": [],
            "m3_decision_schema": M3_DESIGN_DECISION_SCHEMA,
        }

    try:
        judge_data = json.loads(judge_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        judge_data = None

    judge_sha = ""
    if isinstance(judge_data, dict):
        judge_sha = str(
            judge_data.get("model_sha256")
            or (judge_data.get("details") or {}).get("model_sha256")
            or ""
        ).strip()

    if not isinstance(judge_data, dict) or not judge_sha or judge_sha != sysml_sha:
        stale_brief = (
            f"当前 judge.json 已过期或摘要缺失（judge={judge_sha[:12] or '缺失'} != "
            f"model.sysml={sysml_sha[:12]}），拒绝混用旧版仿真指标与当前模型红线。"
            f"当前配置：{derived['rotor_config']} / {derived['kit_id']} / {derived['battery_id']}，"
            "请重新确认并运行仿真后再诊断。"
        )
        stale_payload: dict[str, Any] = {
            "schema_version": "v15-uav-diagnosis-1.0",
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "status": "ok",
            "root_cause_code": "STALE_JUDGE",
            "backend": str(judge_data.get("backend") or "V15MultirotorOMC") if isinstance(judge_data, dict) else "V15MultirotorOMC",
            "verdict": "STALE",
            "stale": True,
            "judge_stale": True,
            "model_sha256": sysml_sha,
            "judge_model_sha256": judge_sha or None,
            "failed_requirements": [],
            "deficits": {},
            "feasible_candidates": [],
            "minimal_upgrade": None,
            "cruise_speed_hint": None,
            "feasible_speed_reductions": [],
            "m3_decision_schema": M3_DESIGN_DECISION_SCHEMA,
            "brief_text": stale_brief,
        }
        stale_ev: Path | None = None
        if save:
            stale_ev = (pdir / "diagnosis.json").resolve()
            stale_ev.write_text(json.dumps(stale_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return {
            **stale_payload,
            "read_only_verified": not save,
            "evidence_path": stale_ev,
        }

    verdict = str(judge_data.get("verdict") or "UNKNOWN")
    metrics = judge_data.get("metrics_by_key") or {}
    reqs = judge_data.get("requirements") or {}
    redlines = derived["redlines"]
    all_sc = (judge_data.get("details") or {}).get("all_scenarios") or {}

    nominal_sc = [
        all_sc[k] for k in ("mission_lower", "mission_upper") if isinstance(all_sc.get(k), dict)
    ] or [sc for sc in all_sc.values() if isinstance(sc, dict)]

    collapsed = any(
        bool((sc.get("flags") or {}).get("voltage_collapsed"))
        for sc in nominal_sc
    ) or (metrics.get("mission.completed") is False)
    thrust_saturated = any(
        bool((sc.get("flags") or {}).get("thrust_saturated"))
        for sc in nominal_sc
    )
    c_rate_exceeded = any(
        bool((sc.get("flags") or {}).get("c_rate_exceeded"))
        for sc in nominal_sc
    )

    dyn_thrust_vals = [
        float(sc.get("dynamic_thrust_ratio", sc.get("twr_min_dynamic", 1.0)))
        for sc in nominal_sc
    ]
    dyn_thrust_ratio = float(
        metrics.get("propulsion.dynamic_thrust_ratio", min(dyn_thrust_vals) if dyn_thrust_vals else 1.0)
    )
    i_pack_vals = [float(sc.get("i_pack_max_a", 0.0)) for sc in nominal_sc]
    i_pack_max_a = float(
        metrics.get("battery.i_pack_max_a", max(i_pack_vals) if i_pack_vals else 0.0)
    )
    i_bat_max_a = float(redlines.get("i_bat_max_a", derived["sim_params"]["i_bat_max"]))

    deficits: dict[str, Any] = {
        "twr_gap": round(float(redlines["min_twr"]) - float(metrics.get("propulsion.twr", 0.0)), 4),
        "dynamic_thrust_ratio_gap": round(1.0 - dyn_thrust_ratio, 4),
        "thrust_saturated": thrust_saturated,
        "soc_gap_pct": round((float(redlines["min_soc_end"]) - float(metrics.get("battery.soc_end", 0.0))) * 100.0, 2),
        "v_cell_gap_v": round(float(redlines["v_cutoff_cell_v"]) - float(metrics.get("battery.v_cell_min", 0.0)), 4),
        "esc_current_excess_a": round(float(metrics.get("esc.i_max_a", 0.0)) - float(redlines["i_esc_max_a"]), 3),
        "pack_current_excess_a": round(i_pack_max_a - i_bat_max_a, 3),
        "c_rate_exceeded": c_rate_exceeded,
        "tip_clearance_m": float(metrics.get("geometry.tip_clearance_m", derived["tip_clearance_m"])),
        "mission_completed": bool(metrics.get("mission.completed", False)),
        "voltage_collapsed": collapsed,
    }
    failed_reqs = [rid for rid, r in reqs.items() if isinstance(r, dict) and r.get("status") == "FAIL"]

    if verdict == "PASS" and not failed_reqs and not thrust_saturated and not c_rate_exceeded and dyn_thrust_ratio >= 1.0:
        root_cause = "PASS_COMPLETE"
    elif collapsed or "R6" in failed_reqs:
        root_cause = "VOLTAGE_COLLAPSE"
    elif "R5" in failed_reqs or deficits["tip_clearance_m"] <= 0.0:
        root_cause = "TIP_CLEARANCE_VIOLATION"
    elif "R1" in failed_reqs or deficits["twr_gap"] > 0.0:
        root_cause = "TWR_INSUFFICIENT"
    elif "R7" in failed_reqs or thrust_saturated or deficits["dynamic_thrust_ratio_gap"] > 0.0:
        root_cause = "THRUST_SATURATED"
    elif "R4" in failed_reqs or deficits["esc_current_excess_a"] > 0.0:
        root_cause = "ESC_OVERCURRENT"
    elif "R8" in failed_reqs or c_rate_exceeded or deficits["pack_current_excess_a"] > 0.0:
        root_cause = "PACK_OVERCURRENT"
    elif "R3" in failed_reqs or deficits["v_cell_gap_v"] > 0.0:
        root_cause = "UNDERVOLTAGE_DYNAMIC"
    elif "R2" in failed_reqs or deficits["soc_gap_pct"] > 0.0:
        root_cause = "SOC_INSUFFICIENT"
    else:
        root_cause = "SIMULATION_FAIL"

    # Zero-cost full catalog discrete feasible space scan (passing through unchanged single-unit overrides)
    feasible = scan_discrete_feasible_space(
        cat,
        payload_mass_kg=float(derived["mission"]["payload_mass_kg"]),
        range_oneway_m=float(derived["mission"]["range_oneway_m"]),
        cruise_alt_m=float(derived["mission"]["cruise_alt_m"]),
        target_hover_s=float(derived["mission"]["target_hover_s"]),
        cruise_speed_mps=float(derived["mission"]["cruise_speed_mps"]),
        min_twr=float(redlines["min_twr"]),
        min_soc_end=float(redlines["min_soc_end"]),
        v_cutoff_cell_v=float(redlines["v_cutoff_cell_v"]),
        use_dynamic_rk4=True,
        unit_overrides=unit_overrides,
        current_kit_id=derived["kit_id"],
        current_battery_id=derived["battery_id"],
        current_rotor_config=derived["rotor_config"],
    )
    minimal_upgrade = feasible[0] if feasible else None

    speed_reductions: list[dict[str, Any]] = []
    if root_cause != "PASS_COMPLETE":
        speed_reductions = _scan_same_hardware_cruise_speed_reductions(derived)
    cruise_speed_hint = speed_reductions[0] if speed_reductions else None

    lines = [
        f"=== 无人机定量物理诊断（主因：{root_cause}）===",
        f"当前配置：{derived['rotor_config']} / {derived['kit_id']} / {derived['battery_id']} | 起飞总重 {derived['mass_breakdown_kg']['total_takeoff']:.3f} kg",
        f"标称判定：{verdict}（求解器={judge_data.get('backend', '')}，未通过需求={failed_reqs or '无'}）",
        (
            f"关键量化指标：TWR={metrics.get('propulsion.twr', 0):.3f}（红线>={redlines['min_twr']:.2f}），"
            f"动态推力裕度={dyn_thrust_ratio:.3f}（红线>=1.00），"
            f"落地SOC={float(metrics.get('battery.soc_end', 0))*100:.2f}%（红线>={redlines['min_soc_end']*100:.1f}%），"
            f"最低单节端压={metrics.get('battery.v_cell_min', 0):.3f} V（红线>={redlines['v_cutoff_cell_v']:.2f} V），"
            f"峰值电调电流={metrics.get('esc.i_max_a', 0):.2f} A（红线<={redlines['i_esc_max_a']:.1f} A），"
            f"整包峰值电流={i_pack_max_a:.2f} A（红线<={i_bat_max_a:.1f} A），"
            f"任务完成={metrics.get('mission.completed')}"
        ),
    ]
    if root_cause != "PASS_COMPLETE":
        if cruise_speed_hint is not None:
            lines.append(
                f"同硬件降巡航速度提示（衔接 M3 adjust_cruise_speed）：无需换件，将巡航速度由 "
                f"{cruise_speed_hint['current_cruise_speed_mps']:.1f} m/s 降至 "
                f"{cruise_speed_hint['cruise_speed_mps']:.1f} m/s 即可满足 R1-R8"
                f"（预测 SOC={cruise_speed_hint['soc_end_worst']*100:.1f}%, "
                f"V_cell_min={cruise_speed_hint['v_cell_min_worst_v']:.3f} V, "
                f"整包峰值电流={cruise_speed_hint['i_pack_max_worst_a']:.2f} A）。"
            )
        if minimal_upgrade is not None:
            lines.append(
                f"0 费用穷举可行候选共 {len(feasible)} 组，最小升级基线："
                f"{minimal_upgrade['rotor_config']} + {minimal_upgrade['kit_id']} + {minimal_upgrade['battery_id']} "
                f"（预测 TWR={minimal_upgrade['twr_static']:.2f}, SOC={minimal_upgrade['soc_end_worst']*100:.1f}%, "
                f"V_cell_min={minimal_upgrade['v_cell_min_worst_v']:.3f} V）"
            )
        else:
            lines.append("0 费用穷举全菜单无可行组合，任务本身超出当前标准菜单能力，建议减载、缩航程或导入更高规格单机。")
    cda_sens = judge_data.get("cda_sensitivity") or {}
    if cda_sens.get("cda_plus20_sensitive"):
        lines.append("提示：标称 PASS 但 CdA +20% 扰动工况 FAIL，气动阻力敏感性踩线。")

    brief_text = "\n".join(lines)
    evidence_path: Path | None = None
    payload: dict[str, Any] = {
        "schema_version": "v15-uav-diagnosis-1.0",
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "status": "ok",
        "root_cause_code": root_cause,
        "backend": str(judge_data.get("backend") or "V15MultirotorOMC"),
        "verdict": verdict,
        "stale": False,
        "judge_stale": False,
        "model_sha256": sysml_sha,
        "judge_model_sha256": judge_sha,
        "failed_requirements": failed_reqs,
        "deficits": deficits,
        "cda_sensitivity": cda_sens,
        "feasible_candidates": feasible,
        "minimal_upgrade": minimal_upgrade,
        "cruise_speed_hint": cruise_speed_hint,
        "feasible_speed_reductions": speed_reductions,
        "m3_decision_schema": M3_DESIGN_DECISION_SCHEMA,
        "brief_text": brief_text,
    }
    if save:
        evidence_path = (pdir / "diagnosis.json").resolve()
        evidence_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return {
        **payload,
        "read_only_verified": not save,
        "evidence_path": evidence_path,
    }


__all__ = ["M3_DESIGN_DECISION_SCHEMA", "diagnose_uav_project"]
