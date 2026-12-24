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
import json
from pathlib import Path
from typing import Any

from mbse_core.runtime.project_store import assert_writable_project_dir
from mbse_core.sysml.parser import ensure_parser_warmed

from .catalog import LoadedCatalog, load_catalog, scan_discrete_feasible_space
from .sysml_builder import read_back_canonical_state_from_sysml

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
    canon = read_back_canonical_state_from_sysml(sysml_path.read_text(encoding="utf-8-sig"), catalog=cat)
    derived = canon["derived"]
    unit_overrides = canon["unit_overrides"]

    judge_path = pdir / "judge.json"
    judge_data = json.loads(judge_path.read_text(encoding="utf-8-sig")) if judge_path.is_file() else None

    if not isinstance(judge_data, dict):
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
            "m3_decision_schema": M3_DESIGN_DECISION_SCHEMA,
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
        "failed_requirements": failed_reqs,
        "deficits": deficits,
        "cda_sensitivity": cda_sens,
        "feasible_candidates": feasible,
        "minimal_upgrade": minimal_upgrade,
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
