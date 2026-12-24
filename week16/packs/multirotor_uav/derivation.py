"""Deterministic mass-closure, geometry, and simulation-parameter derivation for ``multirotor_uav``.

Supports both:
- Pre-model derivation from a validated 12-grid spec dict + read-only ``kits.json``;
- Canonical derivation directly from ``GenericSystemIR`` (``model.sysml``唯一正本) so every
  Studio scalar edit and real-component IDS override propagates without a second truth store.
"""

from __future__ import annotations

import math
import re
from typing import Any

from mbse_core.sysml.generic_ir import GenericSystemIR

from .catalog import (
    LoadedCatalog,
    compute_parametric_airframe_l0,
    compute_tip_clearance_m,
    load_catalog,
    recommend_wheelbase_m,
    rotor_config_from_count,
    rotor_count_from_config,
)
from .reference_solver import (
    compute_dynamic_stop_time,
    evaluate_static_baseline,
    mission_duration,
)

_REQ_NUM_RE = re.compile(r"([<>]=?)\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))")


def _extract_req_threshold(ir: GenericSystemIR, req_id: str, metric_key: str, default: float) -> float:
    for r in ir.requirements:
        if r.short_name == req_id or r.judge_metric_key == metric_key:
            m = _REQ_NUM_RE.search(str(r.constraint_expr or ""))
            if m:
                try:
                    return float(m.group(2))
                except ValueError:
                    pass
    return default


def _unit_attr_float(ir: GenericSystemIR, unit_name: str, attr_name: str, default: float = 0.0) -> float:
    a = ir.find_scalar(f"{unit_name}.{attr_name}")
    if a is None or a.value is None or isinstance(a.value, bool):
        return default
    try:
        return float(a.value)
    except (TypeError, ValueError):
        return default


def _unit_attr_int(ir: GenericSystemIR, unit_name: str, attr_name: str, default: int = 0) -> int:
    return int(round(_unit_attr_float(ir, unit_name, attr_name, float(default))))


def _unit_attr_str(ir: GenericSystemIR, unit_name: str, attr_name: str, default: str = "") -> str:
    a = ir.find_scalar(f"{unit_name}.{attr_name}")
    if a is None or a.value is None:
        return default
    return str(a.value).strip()


def derive_from_spec(
    spec: dict[str, Any],
    *,
    catalog: LoadedCatalog | None = None,
) -> dict[str, Any]:
    """Deterministically derive full mass closure, geometry, and sim params from 12-grid *spec*."""
    cat = catalog or load_catalog()
    kit_id = str(spec["kit_id"])
    bat_id = str(spec["battery_id"])
    n_rotors = rotor_count_from_config(spec["rotor_config"])
    kit = cat.get_kit(kit_id)
    bat = cat.get_battery(bat_id)
    fit = cat.kit_fits[kit_id]
    l0 = cat.frozen_l0

    wb = float(spec["wheelbase_m"]) if spec.get("wheelbase_m") else recommend_wheelbase_m(kit, n_rotors)
    af = compute_parametric_airframe_l0(wb, n_rotors, l0["airframe_l0_family"])
    prop_d = float(kit["propeller"]["diameter_m"])
    tip_clear = compute_tip_clearance_m(wb, prop_d, n_rotors)

    m_frame = af["dry_mass_kg"]
    m_pdb = float(kit["pdb"]["mass_kg"])
    m_fc = float(l0["avionics_default"]["fc_mass_kg"])
    m_esc = float(kit["esc"]["mass_kg"])
    m_mot = float(kit["motor"]["mass_kg"])
    m_prop = float(kit["propeller"]["mass_kg"])
    m_bat = float(bat["mass_kg"])
    m_payload = float(spec["payload_mass_kg"])

    m_prop_group = n_rotors * (m_esc + m_mot + m_prop)
    m_empty = round(m_frame + m_pdb + m_fc + m_prop_group, 5)
    m_total = round(m_empty + m_bat + m_payload, 5)

    g = float(l0["environment"]["g_mps2"])
    t_max_ref = float(fit["t_max_ref_n"])
    twr_static = (n_rotors * t_max_ref) / max(m_total * g, 1e-9)

    coeffs = fit["coeffs"]
    t_hov = (m_total * g) / n_rotors
    p_hov_motor = coeffs["c0_w"] + coeffs["c1_w_per_n"] * t_hov + coeffs["c2_w_per_n15"] * (t_hov ** 1.5)
    p_av = float(l0["avionics_default"]["avionics_power_w"])
    p_hov_total = n_rotors * p_hov_motor + p_av
    v_nom = int(bat["cells"]) * 3.7
    i_hov_total = p_hov_total / max(v_nom, 1.0)
    i_hov_esc = p_hov_motor / max(v_nom, 1.0)

    c_eff_ah = float(bat["capacity_ah"]) * float(
        bat.get("usable_capacity_ratio", l0["battery_defaults"]["usable_capacity_ratio"])
    )
    bat_c_limit = float(bat["capacity_ah"]) * float(bat["cont_c_rate"])
    bat_bms_cont = float(bat.get("max_cont_current_a") or 0.0)
    pdb_cont = float(kit["pdb"]["cont_current_max_a"])
    i_bat_max = min(pdb_cont, bat_c_limit)
    if bat_bms_cont > 0.0:
        i_bat_max = min(i_bat_max, bat_bms_cont)

    mp = l0["mission_kinematics"]
    pr = l0["propulsion_and_redlines"]
    sim_params = {
        "mode": 1,
        "forward_power_bound": 1,
        "n_rotors": n_rotors,
        "m_total": m_total,
        "g": g,
        "rho_air": float(l0["environment"]["rho_air_kg_m3"]),
        "cd_a": af["cd_a_m2"],
        "p_avionics": p_av,
        "c0_w": float(coeffs["c0_w"]),
        "c1_w_per_n": float(coeffs["c1_w_per_n"]),
        "c2_w_per_n15": float(coeffs["c2_w_per_n15"]),
        "t_max_ref_n": t_max_ref,
        "v_ref": float(kit["motor"]["v_ref_v"]),
        "eta_prop_em": float(pr["eta_prop_em_incremental"]),
        "descent_power_min_ratio": float(pr["descent_power_min_ratio"]),
        "n_cells": int(bat["cells"]),
        "c_eff_ah": round(c_eff_ah, 6),
        "r_pack": float(bat["r_pack_ohm"]),
        "soc_init": float(l0["battery_defaults"]["initial_soc"]),
        "soc_cutoff": float(spec["min_soc_end"]),
        "v_cutoff_cell": float(spec["v_cutoff_cell_v"]),
        "i_esc_max": float(kit["esc"]["cont_current_max_a"]),
        "i_bat_max": round(i_bat_max, 4),
        "v_extrap_ratio": float(pr["v_extrap_warn_ratio"]),
        "z_cruise": float(spec["cruise_alt_m"]),
        "v_climb": float(mp["v_climb_mps"]),
        "v_descent": float(mp["v_descent_mps"]),
        "range_oneway": float(spec["range_oneway_m"]),
        "v_cruise": float(spec["cruise_speed_mps"]),
        "t_hover_target": float(spec["target_hover_s"]),
        "a_z_max": float(mp["a_z_max_mps2"]),
        "a_x_max": float(mp["a_x_max_mps2"]),
    }
    static_upper = evaluate_static_baseline(sim_params, twr_min=float(spec["min_twr"]))

    return {
        "source": "spec_record",
        "kit_id": kit_id,
        "battery_id": bat_id,
        "rotor_config": rotor_config_from_count(n_rotors),
        "n_rotors": n_rotors,
        "wheelbase_m": wb,
        "tip_clearance_m": round(tip_clear, 5),
        "airframe_dry_mass_kg": m_frame,
        "cd_a_m2": af["cd_a_m2"],
        "mass_breakdown_kg": {
            "airframe": m_frame,
            "pdb": m_pdb,
            "fc": m_fc,
            "propulsion_group": round(m_prop_group, 5),
            "empty_without_battery": m_empty,
            "battery": m_bat,
            "payload": m_payload,
            "total_takeoff": m_total,
        },
        "twr_static": round(twr_static, 4),
        "hover_power_total_w": round(p_hov_total, 2),
        "hover_total_current_a": round(i_hov_total, 3),
        "hover_esc_current_a": round(i_hov_esc, 3),
        "i_max_ref_a": float(fit["i_max_ref_a"]),
        "mission_duration_s": round(mission_duration(sim_params), 3),
        "dynamic_stop_time_s": compute_dynamic_stop_time(sim_params),
        "redlines": {
            "min_twr": float(spec["min_twr"]),
            "min_soc_end": float(spec["min_soc_end"]),
            "v_cutoff_cell_v": float(spec["v_cutoff_cell_v"]),
            "i_esc_max_a": float(kit["esc"]["cont_current_max_a"]),
            "i_bat_max_a": round(i_bat_max, 4),
            "min_dynamic_thrust_ratio": 1.0,
        },
        "static_baseline_upper": static_upper,
        "sim_params": sim_params,
    }


def derive_from_sysml_ir(
    ir: GenericSystemIR,
    *,
    catalog: LoadedCatalog | None = None,
) -> dict[str, Any]:
    """Derive complete mass closure and Modelica/RK4 simulation params SOLELY from canonical ``model.sysml``."""
    cat = catalog or load_catalog()
    l0 = cat.frozen_l0
    umap = ir.unit_map()

    eq_counts: dict[str, int] = {}
    for uname in ("escGroup", "motorGroup", "propGroup"):
        if uname in umap:
            eq_counts[uname] = int(umap[uname].equivalent_count)
    n_rotors = eq_counts.get("motorGroup", 4)

    m_payload = _unit_attr_float(ir, "Mission", "payloadMassKg", 0.30)
    rng = _unit_attr_float(ir, "Mission", "rangeOnewayM", 600.0)
    alt = _unit_attr_float(ir, "Mission", "cruiseAltM", 30.0)
    t_hov = _unit_attr_float(ir, "Mission", "targetHoverS", 180.0)
    v_cr = _unit_attr_float(ir, "Mission", "cruiseSpeedMps", 8.0)

    m_frame = _unit_attr_float(ir, "airframe", "dryMassKg", 0.390)
    wb = _unit_attr_float(ir, "airframe", "wheelbaseM", 0.480)
    cd_a = _unit_attr_float(ir, "airframe", "cdAreaM2", 0.060)
    kit_id = _unit_attr_str(ir, "motorGroup", "kitId") or _unit_attr_str(ir, "airframe", "kitId")

    bat_id = _unit_attr_str(ir, "battery", "batteryId")
    chemistry = _unit_attr_str(ir, "battery", "chemistry", "LiPo")
    n_cells = _unit_attr_int(ir, "battery", "cells", 4)
    cap_ah = _unit_attr_float(ir, "battery", "capacityAh", 5.0)
    cont_c = _unit_attr_float(ir, "battery", "contCRate", 45.0)
    bat_max_cont = _unit_attr_float(ir, "battery", "maxContCurrentA", 0.0)
    bat_max_pulse = _unit_attr_float(ir, "battery", "maxPulseCurrentA", 0.0)
    m_bat = _unit_attr_float(ir, "battery", "massKg", 0.480)
    r_pack = _unit_attr_float(ir, "battery", "rPackOhm", 0.050)
    usable_ratio = _unit_attr_float(ir, "battery", "usableCapacityRatio", 0.95)
    v_cut_cell = _unit_attr_float(ir, "battery", "vCutoffCellV", 3.50)

    m_pdb = _unit_attr_float(ir, "pdb", "massKg", 0.045)
    pdb_cont = _unit_attr_float(ir, "pdb", "contCurrentMaxA", 60.0)
    pdb_burst = _unit_attr_float(ir, "pdb", "burstCurrentMaxA", 100.0)
    pdb_cmin = _unit_attr_int(ir, "pdb", "cellsMin", 2)
    pdb_cmax = _unit_attr_int(ir, "pdb", "cellsMax", 6)

    m_fc = _unit_attr_float(ir, "fc", "massKg", 0.088)
    p_av = _unit_attr_float(ir, "fc", "avionicsPowerW", 8.0)

    m_esc = _unit_attr_float(ir, "escGroup", "massKg", 0.021)
    esc_cont = _unit_attr_float(ir, "escGroup", "contCurrentMaxA", 20.0)
    esc_burst = _unit_attr_float(ir, "escGroup", "burstCurrentMaxA", 30.0)
    esc_cmin = _unit_attr_int(ir, "escGroup", "cellsMin", 2)
    esc_cmax = _unit_attr_int(ir, "escGroup", "cellsMax", 4)

    m_mot = _unit_attr_float(ir, "motorGroup", "massKg", 0.064)
    mot_cells = _unit_attr_int(ir, "motorGroup", "ratedCells", n_cells)
    c0_w = _unit_attr_float(ir, "motorGroup", "c0W", 7.968869)
    c1_w = _unit_attr_float(ir, "motorGroup", "c1WPerN", 0.0)
    c2_w = _unit_attr_float(ir, "motorGroup", "c2WPerN15", 5.315903)
    t_max_ref = _unit_attr_float(ir, "motorGroup", "tMaxRefN", 13.062458)
    v_ref = _unit_attr_float(ir, "motorGroup", "vRefV", 16.0)
    i_max_ref = _unit_attr_float(ir, "motorGroup", "iMaxRefA", 16.37)

    m_prop = _unit_attr_float(ir, "propGroup", "massKg", 0.013)
    prop_d = _unit_attr_float(ir, "propGroup", "diameterM", 0.254)
    prop_p = _unit_attr_float(ir, "propGroup", "pitchM", 0.1143)

    min_twr = _extract_req_threshold(ir, "R1", "propulsion.twr", 2.0)
    min_soc_end = _extract_req_threshold(ir, "R2", "battery.soc_end", 0.20)
    r3_v_cell = _extract_req_threshold(ir, "R3", "battery.v_cell_min", v_cut_cell)
    r4_i_esc = _extract_req_threshold(ir, "R4", "esc.i_max_a", esc_cont)
    r7_dyn_ratio = _extract_req_threshold(ir, "R7", "propulsion.dynamic_thrust_ratio", 1.0)

    m_prop_group = n_rotors * (m_esc + m_mot + m_prop)
    m_empty = round(m_frame + m_pdb + m_fc + m_prop_group, 5)
    m_total = round(m_empty + m_bat + m_payload, 5)
    tip_clear = compute_tip_clearance_m(wb, prop_d, n_rotors) if n_rotors > 0 else -1.0

    g = float(l0["environment"]["g_mps2"])
    twr_static = (n_rotors * t_max_ref) / max(m_total * g, 1e-9) if m_total > 0.0 else 0.0
    t_hov_m = max((m_total * g) / max(n_rotors, 1), 0.0)
    p_hov_m = c0_w + c1_w * t_hov_m + c2_w * (t_hov_m ** 1.5)
    p_hov_tot = n_rotors * p_hov_m + p_av
    v_nom = max(n_cells * 3.7, 1.0)
    i_hov_tot = p_hov_tot / v_nom
    i_hov_esc = p_hov_m / v_nom

    c_eff_ah = cap_ah * usable_ratio
    bat_c_limit = cap_ah * cont_c
    i_bat_max = min(pdb_cont, bat_c_limit)
    if bat_max_cont > 0.0:
        i_bat_max = min(i_bat_max, bat_max_cont)
    r8_i_pack = _extract_req_threshold(ir, "R8", "battery.i_pack_max_a", i_bat_max)

    mp = l0["mission_kinematics"]
    pr = l0["propulsion_and_redlines"]
    sim_params = {
        "mode": 1,
        "forward_power_bound": 1,
        "n_rotors": n_rotors,
        "m_total": m_total,
        "g": g,
        "rho_air": float(l0["environment"]["rho_air_kg_m3"]),
        "cd_a": cd_a,
        "p_avionics": p_av,
        "c0_w": c0_w,
        "c1_w_per_n": c1_w,
        "c2_w_per_n15": c2_w,
        "t_max_ref_n": t_max_ref,
        "v_ref": v_ref,
        "eta_prop_em": float(pr["eta_prop_em_incremental"]),
        "descent_power_min_ratio": float(pr["descent_power_min_ratio"]),
        "n_cells": n_cells,
        "c_eff_ah": round(c_eff_ah, 6),
        "r_pack": r_pack,
        "soc_init": float(l0["battery_defaults"]["initial_soc"]),
        "soc_cutoff": min_soc_end,
        "v_cutoff_cell": v_cut_cell,
        "i_esc_max": esc_cont,
        "i_bat_max": round(i_bat_max, 4),
        "v_extrap_ratio": float(pr["v_extrap_warn_ratio"]),
        "z_cruise": alt,
        "v_climb": float(mp["v_climb_mps"]),
        "v_descent": float(mp["v_descent_mps"]),
        "range_oneway": rng,
        "v_cruise": v_cr,
        "t_hover_target": t_hov,
        "a_z_max": float(mp["a_z_max_mps2"]),
        "a_x_max": float(mp["a_x_max_mps2"]),
    }
    static_upper = evaluate_static_baseline(sim_params, twr_min=min_twr)

    return {
        "source": "model.sysml",
        "package_name": ir.package_name,
        "system_def_name": ir.system_def_name,
        "backend_hint": ir.backend_hint,
        "kit_id": kit_id,
        "battery_id": bat_id,
        "battery_chemistry": chemistry,
        "rotor_config": rotor_config_from_count(n_rotors) if n_rotors in (4, 6) else f"X{n_rotors}",
        "n_rotors": n_rotors,
        "equiv_counts": eq_counts,
        "wheelbase_m": wb,
        "prop_diameter_m": prop_d,
        "prop_pitch_m": prop_p,
        "tip_clearance_m": round(tip_clear, 5),
        "airframe_dry_mass_kg": m_frame,
        "cd_a_m2": cd_a,
        "mass_breakdown_kg": {
            "airframe": m_frame,
            "pdb": m_pdb,
            "fc": m_fc,
            "propulsion_group": round(m_prop_group, 5),
            "empty_without_battery": m_empty,
            "battery": m_bat,
            "payload": m_payload,
            "total_takeoff": m_total,
        },
        "electrical": {
            "battery_cells": n_cells,
            "battery_capacity_ah": cap_ah,
            "battery_cont_c_rate": cont_c,
            "battery_max_cont_a": bat_max_cont if bat_max_cont > 0.0 else None,
            "battery_max_pulse_a": bat_max_pulse if bat_max_pulse > 0.0 else None,
            "battery_v_cutoff_cell_v": v_cut_cell,
            "motor_rated_cells": mot_cells,
            "i_max_ref_a": i_max_ref,
            "esc_cont_current_a": esc_cont,
            "esc_burst_current_a": esc_burst,
            "esc_cells_min": esc_cmin,
            "esc_cells_max": esc_cmax,
            "pdb_cont_current_a": pdb_cont,
            "pdb_burst_current_a": pdb_burst,
            "pdb_cells_min": pdb_cmin,
            "pdb_cells_max": pdb_cmax,
        },
        "twr_static": round(twr_static, 4),
        "hover_power_total_w": round(p_hov_tot, 2),
        "hover_total_current_a": round(i_hov_tot, 3),
        "hover_esc_current_a": round(i_hov_esc, 3),
        "mission_duration_s": round(mission_duration(sim_params), 3),
        "dynamic_stop_time_s": compute_dynamic_stop_time(sim_params),
        "redlines": {
            "min_twr": min_twr,
            "min_soc_end": min_soc_end,
            "v_cutoff_cell_v": v_cut_cell,
            "r3_threshold_v": r3_v_cell,
            "r4_threshold_a": r4_i_esc,
            "i_esc_max_a": esc_cont,
            "i_bat_max_a": round(i_bat_max, 4),
            "r7_threshold": r7_dyn_ratio,
            "r8_threshold_a": r8_i_pack,
            "min_dynamic_thrust_ratio": r7_dyn_ratio,
        },
        "mission": {
            "payload_mass_kg": m_payload,
            "range_oneway_m": rng,
            "cruise_alt_m": alt,
            "target_hover_s": t_hov,
            "cruise_speed_mps": v_cr,
        },
        "static_baseline_upper": static_upper,
        "sim_params": sim_params,
    }


__all__ = ["derive_from_spec", "derive_from_sysml_ir"]
