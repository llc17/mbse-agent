"""Two-state (pre-model & post-model) 0-cost preflight gate sharing ``interface_rules.py``.

Blocking taxonomy (V15-M2-实施方案):
- ``BLOCKED_INTERFACE``: Any cross-unit interface rule ERROR (``EIDS-03-VOLT``, ``EIDS-03-CURR``,
  ``EIDS-03-TIP``, ``EIDS-03-CONSIST``, ``EIDS-03-REQSYNC``).
- ``BLOCKED_CONFIG_INFEASIBLE``: Current combo fails hard static physics (``TWR < 1.2`` or
  ideal zero-sag ``SOC <= 0``), while at least one other combo in ``kits.json`` IS feasible.
- ``BLOCKED_TASK_INFEASIBLE``: Current combo is infeasible AND exhaustive 0-cost scan across
  all catalog combos finds zero feasible designs (enables M3 0-round early stop).
- Marginal / dynamic traps (e.g. Case B where ``TWR >= 1.2`` and ideal ``SOC > 0``): allowed
  through (``PASS`` or ``WARN``) so real dynamic simulation exposes voltage sag / undervoltage.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from mbse_core.eids.projector import project_generic_ir_to_eids
from mbse_core.sysml.generic_extractor import extract_generic_ir
from mbse_core.sysml.generic_validator import validate_generic_ir
from mbse_core.sysml.parser import SysMLSyntaxError, ensure_parser_warmed, parse_sysml
from packs.protocol import PreflightResult

from .catalog import (
    FULL_SPEED_GRID_MPS,
    LoadedCatalog,
    load_catalog,
    prove_task_infeasible_across_catalog,
    rotor_count_from_config,
    scan_discrete_feasible_space,
    scan_full_speed_feasible_space,
)
from .derivation import derive_from_spec, derive_from_sysml_ir
from .interface_rules import (
    evaluate_eids_view_interface_rules,
    evaluate_multirotor_interface_rules,
)
from .spec_io import (
    SPEC_XLSX_FILENAME,
    load_spec_record,
    read_spec_file_detailed,
    validate_and_normalize_spec,
)
from .sysml_builder import read_back_canonical_state_from_sysml

STATIC_TWR_HARD_BLOCK = 1.20


def _classify_static_block(
    *,
    catalog: LoadedCatalog,
    mission: dict[str, Any],
    redlines: dict[str, Any],
    twr_static: float,
    ideal_soc_end: float,
    unit_overrides: dict[str, dict[str, Any]] | None = None,
    current_kit_id: str | None = None,
    current_battery_id: str | None = None,
    current_rotor_config: str | None = None,
    cruise_speed_unspecified: bool = False,
) -> tuple[str | None, list[str], list[str], list[dict[str, Any]]]:
    """Return ``(block_code_or_none, errors, warnings, feasible_candidates)``."""
    errors: list[str] = []
    warnings: list[str] = []
    hard_infeasible = (twr_static < STATIC_TWR_HARD_BLOCK) or (ideal_soc_end <= 0.0)

    if not hard_infeasible:
        # Marginal static warning (do NOT block dynamic traps like Case B)
        if twr_static < float(redlines["min_twr"]):
            warnings.append(
                f"静态推重比偏低：TWR={twr_static:.2f} < 目标红线 {redlines['min_twr']:.2f}（放行进入动态仿真核判）。"
            )
        elif ideal_soc_end < float(redlines["min_soc_end"]):
            warnings.append(
                f"理想无压降 SOC={ideal_soc_end*100:.1f}% < 落地红线 {redlines['min_soc_end']*100:.1f}%（放行进入动态仿真核判）。"
            )
        return None, errors, warnings, []

    reasons: list[str] = []
    if twr_static < STATIC_TWR_HARD_BLOCK:
        reasons.append(f"静态推重比 TWR={twr_static:.2f} < {STATIC_TWR_HARD_BLOCK:.2f}（无法安全起飞）")
    if ideal_soc_end <= 0.0:
        reasons.append(f"理想无压降落地电量 SOC={ideal_soc_end*100:.1f}% <= 0%（能量根本不足）")

    if cruise_speed_unspecified:
        cands = scan_full_speed_feasible_space(
            catalog,
            payload_mass_kg=float(mission["payload_mass_kg"]),
            range_oneway_m=float(mission["range_oneway_m"]),
            cruise_alt_m=float(mission["cruise_alt_m"]),
            target_hover_s=float(mission["target_hover_s"]),
            min_twr=float(redlines["min_twr"]),
            min_soc_end=float(redlines["min_soc_end"]),
            v_cutoff_cell_v=float(redlines["v_cutoff_cell_v"]),
            speed_grid=FULL_SPEED_GRID_MPS,
            use_dynamic_rk4=True,
            unit_overrides=unit_overrides,
            current_kit_id=current_kit_id,
            current_battery_id=current_battery_id,
            current_rotor_config=current_rotor_config,
        )
    else:
        cands = scan_discrete_feasible_space(
            catalog,
            payload_mass_kg=float(mission["payload_mass_kg"]),
            range_oneway_m=float(mission["range_oneway_m"]),
            cruise_alt_m=float(mission["cruise_alt_m"]),
            target_hover_s=float(mission["target_hover_s"]),
            cruise_speed_mps=float(mission["cruise_speed_mps"]),
            min_twr=float(redlines["min_twr"]),
            min_soc_end=float(redlines["min_soc_end"]),
            v_cutoff_cell_v=float(redlines["v_cutoff_cell_v"]),
            use_dynamic_rk4=True,
            unit_overrides=unit_overrides,
            current_kit_id=current_kit_id,
            current_battery_id=current_battery_id,
            current_rotor_config=current_rotor_config,
        )
    if not cands:
        errors.append(
            f"[BLOCKED_TASK_INFEASIBLE] 当前任务超出全菜单可行域（{'；'.join(reasons)}），"
            "已穷举全部套件/电池/X4/X6 组合均无可行解，建议减载、缩航程或扩充重载套件。"
        )
        return "BLOCKED_TASK_INFEASIBLE", errors, warnings, []

    top = cands[0]
    errors.append(
        f"[BLOCKED_CONFIG_INFEASIBLE] 当前配置物理不可行（{'；'.join(reasons)}）；"
        f"菜单存在 {len(cands)} 组可行升级方案（推荐最小升级：{top['rotor_config']} + {top['kit_id']} + {top['battery_id']}）。"
    )
    return "BLOCKED_CONFIG_INFEASIBLE", errors, warnings, cands


def run_preflight_on_spec(
    spec: dict[str, Any],
    *,
    catalog: LoadedCatalog | None = None,
    b_section_unspecified: bool = False,
    cruise_speed_unspecified: bool = False,
) -> PreflightResult:
    """Pre-model 0-cost preflight directly on 12-grid *spec*.

    When ``b_section_unspecified=True`` (user left Section B blank for LLM free-selection),
    evaluates feasibility across the full catalog (and full ``2..18 m/s`` speed grid when
    ``cruise_speed_unspecified=True``) instead of falsely blocking auto-filled 4S defaults
    as ``BLOCKED_CONFIG_INFEASIBLE``.
    """
    cat = catalog or load_catalog()
    norm, spec_errors, spec_warns = validate_and_normalize_spec(spec, catalog=cat)
    if spec_errors:
        return PreflightResult(
            status="BLOCKED",
            issues=tuple(spec_errors + spec_warns),
            blocking_count=len(spec_errors),
            warning_count=len(spec_warns),
            details={
                "mode": "pre_model_spec",
                "block_code": "BLOCKED_SPEC_INVALID",
                "b_section_unspecified": bool(b_section_unspecified),
                "cruise_speed_unspecified": bool(cruise_speed_unspecified),
                "spec": norm,
            },
        )

    if b_section_unspecified:
        proof = prove_task_infeasible_across_catalog(
            cat,
            payload_mass_kg=float(norm["payload_mass_kg"]),
            range_oneway_m=float(norm["range_oneway_m"]),
            cruise_alt_m=float(norm["cruise_alt_m"]),
            target_hover_s=float(norm["target_hover_s"]),
            min_twr=float(norm["min_twr"]),
            min_soc_end=float(norm["min_soc_end"]),
            v_cutoff_cell_v=float(norm["v_cutoff_cell_v"]),
            fixed_cruise_speed_mps=None if cruise_speed_unspecified else float(norm["cruise_speed_mps"]),
            speed_grid=FULL_SPEED_GRID_MPS,
            stop_on_first_feasible=True,
        )
        if proof["infeasible"]:
            err_msg = f"[BLOCKED_TASK_INFEASIBLE] {proof['summary']}"
            return PreflightResult(
                status="BLOCKED",
                issues=tuple([err_msg] + spec_warns),
                blocking_count=1,
                warning_count=len(spec_warns),
                details={
                    "mode": "pre_model_unspecified_b_section",
                    "block_code": "BLOCKED_TASK_INFEASIBLE",
                    "b_section_unspecified": True,
                    "cruise_speed_unspecified": bool(cruise_speed_unspecified),
                    "infeasibility_proof": {
                        k: v for k, v in proof.items() if k != "best_candidate"
                    },
                    "spec": norm,
                },
            )
        return PreflightResult(
            status="WARN" if spec_warns else "PASS",
            issues=tuple(spec_warns),
            blocking_count=0,
            warning_count=len(spec_warns),
            details={
                "mode": "pre_model_unspecified_b_section",
                "block_code": None,
                "b_section_unspecified": True,
                "cruise_speed_unspecified": bool(cruise_speed_unspecified),
                "catalog_has_feasible_design": True,
                "speeds_checked": proof["speeds_checked"],
                "spec": norm,
            },
        )

    derived = derive_from_spec(norm, catalog=cat)
    kit = cat.get_kit(norm["kit_id"])
    bat = cat.get_battery(norm["battery_id"])
    n_rotors = rotor_count_from_config(norm["rotor_config"])

    iface_findings = evaluate_multirotor_interface_rules(
        n_rotors=n_rotors,
        battery_cells=int(bat["cells"]),
        battery_capacity_ah=float(bat["capacity_ah"]),
        battery_cont_c_rate=float(bat["cont_c_rate"]),
        battery_chemistry=str(bat["chemistry"]),
        battery_r_pack_ohm=float(bat["r_pack_ohm"]),
        battery_mass_kg=float(bat["mass_kg"]),
        battery_max_cont_a=bat.get("max_cont_current_a"),
        battery_max_pulse_a=bat.get("max_pulse_current_a"),
        battery_v_cutoff_cell_v=float(norm["v_cutoff_cell_v"]),
        motor_rated_cells=int(kit["rated_cells"]),
        i_max_ref_a=float(derived["i_max_ref_a"]),
        esc_cont_current_a=float(kit["esc"]["cont_current_max_a"]),
        esc_burst_current_a=float(kit["esc"]["burst_current_max_a"]),
        esc_cells_min=int(kit["esc"]["cells_min"]),
        esc_cells_max=int(kit["esc"]["cells_max"]),
        pdb_cont_current_a=float(kit["pdb"]["cont_current_max_a"]),
        pdb_burst_current_a=float(kit["pdb"]["burst_current_max_a"]),
        pdb_cells_min=int(kit["pdb"]["cells_min"]),
        pdb_cells_max=int(kit["pdb"]["cells_max"]),
        wheelbase_m=float(derived["wheelbase_m"]),
        prop_diameter_m=float(kit["propeller"]["diameter_m"]),
        airframe_dry_mass_kg=float(derived["airframe_dry_mass_kg"]),
        airframe_cd_area_m2=float(derived["cd_a_m2"]),
        payload_mass_kg=float(norm["payload_mass_kg"]),
        range_oneway_m=float(norm["range_oneway_m"]),
        cruise_alt_m=float(norm["cruise_alt_m"]),
        target_hover_s=float(norm["target_hover_s"]),
        cruise_speed_mps=float(norm["cruise_speed_mps"]),
        hover_total_current_a=float(derived["hover_total_current_a"]),
        hover_esc_current_a=float(derived["hover_esc_current_a"]),
    )
    iface_errs = [f"[{f.rule_id}] {f.message}" for f in iface_findings if f.severity == "ERROR"]
    iface_warns = [f"[{f.rule_id}] {f.message}" for f in iface_findings if f.severity == "WARN"]

    if iface_errs:
        return PreflightResult(
            status="BLOCKED",
            issues=tuple(iface_errs + iface_warns + spec_warns),
            blocking_count=len(iface_errs),
            warning_count=len(iface_warns) + len(spec_warns),
            details={
                "mode": "pre_model_interface",
                "block_code": "BLOCKED_INTERFACE",
                "interface_findings": [f.to_dict() for f in iface_findings],
                "derived": derived,
            },
        )

    static_u = derived["static_baseline_upper"]
    block_code, stat_errs, stat_warns, feasible_cands = _classify_static_block(
        catalog=cat,
        mission=norm,
        redlines=derived["redlines"],
        twr_static=float(derived["twr_static"]),
        ideal_soc_end=float(static_u["soc_end"]),
        cruise_speed_unspecified=bool(cruise_speed_unspecified),
    )
    all_errs = stat_errs
    all_warns = iface_warns + spec_warns + stat_warns
    status = "BLOCKED" if all_errs else ("WARN" if all_warns else "PASS")
    return PreflightResult(
        status=status,
        issues=tuple(all_errs + all_warns),
        blocking_count=len(all_errs),
        warning_count=len(all_warns),
        details={
            "mode": "pre_model_full",
            "block_code": block_code,
            "interface_findings": [f.to_dict() for f in iface_findings],
            "feasible_candidates": feasible_cands,
            "derived": derived,
        },
    )


def run_preflight(
    project_dir: Path,
    *,
    catalog: LoadedCatalog | None = None,
) -> PreflightResult:
    """Two-state project preflight: checks ``model.sysml`` if present, else checks 12-grid spec."""
    cat = catalog or load_catalog()
    pdir = Path(project_dir)
    sysml_path = pdir / "model.sysml"

    if sysml_path.is_file():
        ensure_parser_warmed(announce=False)
        sysml_text = sysml_path.read_text(encoding="utf-8-sig")
        try:
            parsed = parse_sysml(sysml_text)
            ir = extract_generic_ir(parsed)
        except SysMLSyntaxError as exc:
            return PreflightResult(
                status="ERROR",
                issues=(f"SysML 语法解析失败：{exc}",),
                blocking_count=1,
                details={"mode": "post_model_parse", "block_code": "ERROR_PARSE"},
            )
        val = validate_generic_ir(ir)
        if not val.ok:
            errs = [f"[{e.code}] {e.message}" for e in val.errors]
            return PreflightResult(
                status="BLOCKED",
                issues=tuple(errs),
                blocking_count=len(errs),
                details={"mode": "post_model_sysml_validate", "block_code": "BLOCKED_SYSML_SEMANTIC"},
            )

        eids_view = project_generic_ir_to_eids(ir, domain="multirotor_uav")
        eids_findings = evaluate_eids_view_interface_rules(eids_view)
        iface_errs = [f"[{f.rule_id}] {f.message}" for f in eids_findings if f.severity == "ERROR"]
        iface_warns = [f"[{f.rule_id}] {f.message}" for f in eids_findings if f.severity == "WARN"]

        derived = derive_from_sysml_ir(ir, catalog=cat)
        if iface_errs:
            return PreflightResult(
                status="BLOCKED",
                issues=tuple(iface_errs + iface_warns),
                blocking_count=len(iface_errs),
                warning_count=len(iface_warns),
                details={
                    "mode": "post_model_interface",
                    "block_code": "BLOCKED_INTERFACE",
                    "parse_mode": parsed.mode,
                    "interface_findings": [f.__dict__ for f in eids_findings],
                    "derived": derived,
                },
            )

        canon_state = read_back_canonical_state_from_sysml(sysml_text, catalog=cat)
        rec_meta = load_spec_record(pdir) or {}
        static_u = derived["static_baseline_upper"]
        block_code, stat_errs, stat_warns, feasible_cands = _classify_static_block(
            catalog=cat,
            mission=derived["mission"],
            redlines=derived["redlines"],
            twr_static=float(derived["twr_static"]),
            ideal_soc_end=float(static_u["soc_end"]),
            unit_overrides=canon_state["unit_overrides"],
            current_kit_id=derived["kit_id"],
            current_battery_id=derived["battery_id"],
            current_rotor_config=derived["rotor_config"],
            cruise_speed_unspecified=bool(rec_meta.get("cruise_speed_unspecified", False)),
        )
        all_errs = stat_errs
        all_warns = iface_warns + stat_warns
        status = "BLOCKED" if all_errs else ("WARN" if all_warns else "PASS")
        return PreflightResult(
            status=status,
            issues=tuple(all_errs + all_warns),
            blocking_count=len(all_errs),
            warning_count=len(all_warns),
            details={
                "mode": "post_model_full",
                "block_code": block_code,
                "parse_mode": parsed.mode,
                "interface_findings": [f.__dict__ for f in eids_findings],
                "feasible_candidates": feasible_cands,
                "derived": derived,
            },
        )

    # Pre-model state: load spec_record.json or Excel form
    rec = load_spec_record(pdir)
    if rec and isinstance(rec.get("spec"), dict):
        return run_preflight_on_spec(
            rec["spec"],
            catalog=cat,
            b_section_unspecified=bool(rec.get("b_section_unspecified", False)),
            cruise_speed_unspecified=bool(rec.get("cruise_speed_unspecified", False)),
        )
    xlsx_path = pdir / SPEC_XLSX_FILENAME
    if xlsx_path.is_file():
        norm, errs, warns, _filled, presence = read_spec_file_detailed(xlsx_path, catalog=cat)
        if errs:
            return PreflightResult(
                status="BLOCKED",
                issues=tuple(errs + warns),
                blocking_count=len(errs),
                warning_count=len(warns),
                details={"mode": "pre_model_xlsx", "block_code": "BLOCKED_SPEC_INVALID"},
            )
        return run_preflight_on_spec(
            norm,
            catalog=cat,
            b_section_unspecified=bool(presence.get("b_section_unspecified", False)),
            cruise_speed_unspecified=bool(presence.get("cruise_speed_unspecified", False)),
        )

    return PreflightResult(
        status="BLOCKED",
        issues=(f"项目目录既无 model.sysml 也无 {SPEC_XLSX_FILENAME} / spec_record.json。",),
        blocking_count=1,
        details={"mode": "missing_inputs", "block_code": "BLOCKED_MISSING_INPUT"},
    )


__all__ = ["STATIC_TWR_HARD_BLOCK", "run_preflight", "run_preflight_on_spec"]
