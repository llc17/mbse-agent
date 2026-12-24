"""Canonical SysML v2 builder and single-source-of-truth read-back for ``multirotor_uav``.

Key design invariants (V15-M2-实施方案):
- ``model.sysml`` is the ONLY authoritative truth store (zero secondary ``ids_overrides.json``).
- ``rotorCount`` is carried SOLELY by ``@Equivalent(count)`` on ``escGroup``/``motorGroup``/``propGroup``.
- Read-only library/kit metadata (``kitId``, ``batteryId``, ``chemistry``, ``c0W..vRefV``,
  ``iMaxRefA``, ``ratedCells``, ``cellsMin/Max``, ``vCutoffCellV``, ``usableCapacityRatio``,
  ``maxContCurrentA``, ``maxPulseCurrentA``) live as ``part def`` defaults with explicit ``@Origin``,
  automatically reusing ``mbse_core``'s ``is_default=True`` read-only protection in Studio.
- Every instance/mission scalar carries explicit ``@Origin`` (plus ``@Locked`` where appropriate)
  so ``generic_patcher`` replaces existing ``@Origin`` spans cleanly with zero insertion conflicts.
- Requirements R1..R8 include R3 per-cell voltage ``vCellMin >= v_cutoff_cell_v``, R4 auto-synced
  ``iEscMax <= esc_cont_a``, R5 explicitly documented as analytical geometry verification,
  R6 ``completed == true`` blocking false PASS on early voltage collapse, R7 ``dynThrustRatio >= 1.0``
  blocking dynamic thrust saturation / voltage-sag TWR drop, and R8 auto-synced
  ``iPackMax <= i_bat_max`` blocking pack/PDB continuous overcurrent.
- Guaranteed SLL fast-path parsing and ``validate_generic_ir`` 0 ERROR.
"""

from __future__ import annotations

import math
import re
from typing import Any

from mbse_core.sysml.generic_extractor import extract_generic_ir
from mbse_core.sysml.generic_ir import GenericSystemIR
from mbse_core.sysml.generic_validator import validate_generic_ir
from mbse_core.sysml.parser import ensure_parser_warmed, parse_sysml

from .catalog import (
    LoadedCatalog,
    compute_parametric_airframe_l0,
    load_catalog,
    recommend_wheelbase_m,
    rotor_config_from_count,
    rotor_count_from_config,
)
from .derivation import derive_from_sysml_ir

_IDENT_SANITIZE_RE = re.compile(r"[^A-Za-z0-9_]+")
_USER_OVERRIDE_ORIGINS = frozenset({"L1", "L2", "user"})

# Per-unit editable instance scalar keys that may carry real-component or user overrides
UNIT_INSTANCE_SCALARS: dict[str, tuple[str, ...]] = {
    "airframe": ("dryMassKg", "wheelbaseM", "cdAreaM2"),
    "battery": ("cells", "capacityAh", "contCRate", "massKg", "rPackOhm"),
    "pdb": ("contCurrentMaxA", "burstCurrentMaxA", "massKg"),
    "fc": ("avionicsPowerW", "massKg"),
    "escGroup": ("contCurrentMaxA", "massKg"),
    "motorGroup": ("kv", "maxPowerW", "massKg"),
    "propGroup": ("diameterM", "pitchM", "massKg"),
}


def _fmt_real(val: float) -> str:
    f = float(val)
    if abs(f) < 1e-15:
        return "0.0"
    s = f"{f:.10g}"
    if "." not in s and "e" not in s.lower():
        s += ".0"
    return s


def _esc_str(val: str) -> str:
    return str(val).replace("\\", "\\\\").replace('"', '\\"')


def _clean_package_name(raw: str | None) -> str:
    if not raw or not str(raw).strip():
        return "MultirotorUAV_V15"
    cleaned = _IDENT_SANITIZE_RE.sub("_", str(raw).strip()).strip("_")
    if not cleaned or not (cleaned[0].isalpha() or cleaned[0] == "_"):
        cleaned = "UAV_" + cleaned
    return cleaned


def _catalog_default_unit_values(
    spec: dict[str, Any],
    catalog: LoadedCatalog,
) -> dict[str, dict[str, tuple[Any, str, str]]]:
    """Compute canonical catalog values ``unit -> attr -> (value, origin_level, origin_ref)``."""
    kit_id = str(spec["kit_id"])
    bat_id = str(spec["battery_id"])
    n_rotors = rotor_count_from_config(spec["rotor_config"])
    kit = catalog.get_kit(kit_id)
    bat = catalog.get_battery(bat_id)
    l0 = catalog.frozen_l0

    wb = float(spec["wheelbase_m"]) if spec.get("wheelbase_m") else recommend_wheelbase_m(kit, n_rotors)
    af = compute_parametric_airframe_l0(wb, n_rotors, l0["airframe_l0_family"])
    wb_origin = ("derived", "auto_safe_wheelbase") if spec.get("wheelbase_auto_derived") else ("user", "spec_12grid")

    mot = kit["motor"]
    prop = kit["propeller"]
    esc = kit["esc"]
    pdb = kit["pdb"]
    av = l0["avionics_default"]

    return {
        "airframe": {
            "dryMassKg": (af["dry_mass_kg"], "L0", "airframe_l0_family"),
            "wheelbaseM": (round(wb, 4), wb_origin[0], wb_origin[1]),
            "cdAreaM2": (af["cd_a_m2"], "L0", "airframe_l0_family"),
        },
        "battery": {
            "cells": (int(bat["cells"]), bat["origin_level"], bat["origin_ref"]),
            "capacityAh": (float(bat["capacity_ah"]), bat["origin_level"], bat["origin_ref"]),
            "contCRate": (float(bat["cont_c_rate"]), bat["origin_level"], bat["origin_ref"]),
            "massKg": (float(bat["mass_kg"]), bat["origin_level"], bat["origin_ref"]),
            "rPackOhm": (float(bat["r_pack_ohm"]), bat["r_pack_origin_level"], bat["r_pack_origin_ref"]),
        },
        "pdb": {
            "contCurrentMaxA": (float(pdb["cont_current_max_a"]), pdb["origin_level"], pdb["origin_ref"]),
            "burstCurrentMaxA": (float(pdb["burst_current_max_a"]), pdb["origin_level"], pdb["origin_ref"]),
            "massKg": (
                float(pdb["mass_kg"]),
                pdb.get("mass_origin_level", pdb["origin_level"]),
                pdb.get("mass_origin_ref", pdb["origin_ref"]),
            ),
        },
        "fc": {
            "avionicsPowerW": (float(av["avionics_power_w"]), "L0", av["origin"]),
            "massKg": (float(av["fc_mass_kg"]), "L0", av["origin"]),
        },
        "escGroup": {
            "contCurrentMaxA": (float(esc["cont_current_max_a"]), esc["origin_level"], esc["origin_ref"]),
            "massKg": (float(esc["mass_kg"]), esc["origin_level"], esc["origin_ref"]),
        },
        "motorGroup": {
            "kv": (float(mot["kv"]), mot["origin_level"], mot["origin_ref"]),
            "maxPowerW": (float(mot["max_power_w"]), mot["origin_level"], mot["origin_ref"]),
            "massKg": (float(mot["mass_kg"]), mot["origin_level"], mot["origin_ref"]),
        },
        "propGroup": {
            "diameterM": (float(prop["diameter_m"]), prop["origin_level"], prop["origin_ref"]),
            "pitchM": (float(prop["pitch_m"]), prop["origin_level"], prop["origin_ref"]),
            "massKg": (
                float(prop["mass_kg"]),
                prop.get("mass_origin_level", prop["origin_level"]),
                prop.get("mass_origin_ref", prop["origin_ref"]),
            ),
        },
    }


def render_uav_sysml(
    spec: dict[str, Any],
    *,
    catalog: LoadedCatalog | None = None,
    package_name: str | None = None,
    unit_overrides: dict[str, dict[str, dict[str, Any]]] | None = None,
) -> str:
    """Render deterministic self-contained SysML v2 text for a multirotor UAV configuration.

    *unit_overrides* optionally maps ``unit_name -> attr_name -> {"value": ..., "origin_level": ..., "origin_ref": ...}``
    (populated strictly via canonical ``model.sysml`` read-back or confirmed real-component IDS override).
    """
    cat = catalog or load_catalog()
    pkg = _clean_package_name(package_name)
    kit_id = str(spec["kit_id"])
    bat_id = str(spec["battery_id"])
    n_rotors = rotor_count_from_config(spec["rotor_config"])
    rotor_cfg = rotor_config_from_count(n_rotors)
    sys_def_name = "QuadrotorUAV" if n_rotors == 4 else "HexarotorUAV"

    kit = cat.get_kit(kit_id)
    bat = cat.get_battery(bat_id)
    fit = cat.kit_fits[kit_id]
    l0 = cat.frozen_l0
    coeffs = fit["coeffs"]

    ov_map = unit_overrides or {}
    eff_spec = dict(spec)
    if "airframe" in ov_map and "wheelbaseM" in ov_map["airframe"]:
        eff_spec["wheelbase_m"] = float(ov_map["airframe"]["wheelbaseM"]["value"])
        eff_spec["wheelbase_auto_derived"] = False
    defaults_map = _catalog_default_unit_values(eff_spec, cat)

    def _get_val(unit: str, attr: str) -> tuple[Any, str, str]:
        if unit in ov_map and attr in ov_map[unit]:
            entry = ov_map[unit][attr]
            return (
                entry["value"],
                str(entry.get("origin_level") or "L1"),
                str(entry.get("origin_ref") or "ids_override"),
            )
        return defaults_map[unit][attr]

    # Resolve key values needed for Library defaults & Requirements R1-R8
    af_dry, af_dry_lvl, af_dry_ref = _get_val("airframe", "dryMassKg")
    af_wb, af_wb_lvl, af_wb_ref = _get_val("airframe", "wheelbaseM")
    af_cda, af_cda_lvl, af_cda_ref = _get_val("airframe", "cdAreaM2")

    bat_cells, bat_cells_lvl, bat_cells_ref = _get_val("battery", "cells")
    bat_cap, bat_cap_lvl, bat_cap_ref = _get_val("battery", "capacityAh")
    bat_crate, bat_crate_lvl, bat_crate_ref = _get_val("battery", "contCRate")
    bat_mass, bat_mass_lvl, bat_mass_ref = _get_val("battery", "massKg")
    bat_r, bat_r_lvl, bat_r_ref = _get_val("battery", "rPackOhm")

    pdb_cont, pdb_cont_lvl, pdb_cont_ref = _get_val("pdb", "contCurrentMaxA")
    pdb_burst, pdb_burst_lvl, pdb_burst_ref = _get_val("pdb", "burstCurrentMaxA")
    pdb_mass, pdb_mass_lvl, pdb_mass_ref = _get_val("pdb", "massKg")

    fc_pwr, fc_pwr_lvl, fc_pwr_ref = _get_val("fc", "avionicsPowerW")
    fc_mass, fc_mass_lvl, fc_mass_ref = _get_val("fc", "massKg")

    esc_cont, esc_cont_lvl, esc_cont_ref = _get_val("escGroup", "contCurrentMaxA")
    esc_mass, esc_mass_lvl, esc_mass_ref = _get_val("escGroup", "massKg")

    mot_kv, mot_kv_lvl, mot_kv_ref = _get_val("motorGroup", "kv")
    mot_pwr, mot_pwr_lvl, mot_pwr_ref = _get_val("motorGroup", "maxPowerW")
    mot_mass, mot_mass_lvl, mot_mass_ref = _get_val("motorGroup", "massKg")

    prop_d, prop_d_lvl, prop_d_ref = _get_val("propGroup", "diameterM")
    prop_p, prop_p_lvl, prop_p_ref = _get_val("propGroup", "pitchM")
    prop_mass, prop_mass_lvl, prop_mass_ref = _get_val("propGroup", "massKg")

    min_twr = float(spec["min_twr"])
    min_soc_end = float(spec["min_soc_end"])
    v_cut_cell = float(spec["v_cutoff_cell_v"])
    usable_ratio = float(bat.get("usable_capacity_ratio", l0["battery_defaults"]["usable_capacity_ratio"]))
    bat_max_cont = float(bat.get("max_cont_current_a") or 0.0)
    bat_max_pulse = float(bat.get("max_pulse_current_a") or 0.0)
    bat_c_limit = float(bat_cap) * float(bat_crate)
    i_bat_max = min(float(pdb_cont), bat_c_limit)
    if bat_max_cont > 0.0:
        i_bat_max = min(i_bat_max, bat_max_cont)
    i_bat_max = round(i_bat_max, 4)

    eq_note = f"{'四旋翼' if n_rotors == 4 else '六旋翼'}对称等效 ({rotor_cfg})"
    esc_members = f"ESC1..{n_rotors}"
    mot_members = f"M1..{n_rotors}"
    prop_members = f"P1..{n_rotors}"

    def _meta_origin(lvl: str, ref: str) -> str:
        return f'@Origin {{ level = "{_esc_str(lvl)}"; refId = "{_esc_str(ref)}"; }}'

    def _meta_locked_origin(lock_src: str, lvl: str, ref: str) -> str:
        return f'@Locked {{ source = "{_esc_str(lock_src)}"; }} {_meta_origin(lvl, ref)}'

    kit_ref = f"kit:{kit_id}"
    bat_ref = f"battery:{bat_id}"

    lines = [
        f"package {pkg} {{",
        f"    doc /* V15 多旋翼任务无人机规范模型正本（{rotor_cfg} / {kit_id} / {bat_id}） */",
        "    private import ScalarValues::*;",
        "",
        "    package Library {",
        "        metadata def Locked {",
        "            attribute source : String;",
        "        }",
        "        metadata def Origin {",
        "            attribute level : String;",
        "            attribute refId : String;",
        "        }",
        "        metadata def Equivalent {",
        "            attribute members : String;",
        "            attribute count : Integer;",
        "            attribute note : String;",
        "        }",
        "        metadata def BackendHint {",
        "            attribute backend : String;",
        "        }",
        "        metadata def JudgeBinding {",
        "            attribute metricKey : String;",
        "            attribute unitScale : Real;",
        "            attribute autoVerifiable : Boolean;",
        "        }",
        "",
        "        item def DCBusPower {",
        "            attribute voltageV : Real;",
        "            attribute currentA : Real;",
        "        }",
        "        item def Regulated5V {",
        "            attribute voltageV : Real;",
        "            attribute currentA : Real;",
        "        }",
        "        item def PwmSignal {",
        "            attribute rateHz : Real;",
        "        }",
        "        item def RotorForce {",
        "            attribute thrustN : Real;",
        "            attribute torqueNm : Real;",
        "        }",
        "",
        "        port def PowerOutPort {",
        "            out item pwr : DCBusPower;",
        "        }",
        "        port def PowerInPort {",
        "            in item pwr : DCBusPower;",
        "        }",
        "        port def LogicPowerOutPort {",
        "            out item v5 : Regulated5V;",
        "        }",
        "        port def LogicPowerInPort {",
        "            in item v5 : Regulated5V;",
        "        }",
        "        port def SignalOutPort {",
        "            out item cmd : PwmSignal;",
        "        }",
        "        port def SignalInPort {",
        "            in item cmd : PwmSignal;",
        "        }",
        "        port def MechPort {",
        "            out item force : RotorForce;",
        "        }",
        "        port def MechMountPort {",
        "            in item force : RotorForce;",
        "        }",
        "",
        "        interface def PowerBusInterface {",
        "            end supplier : PowerOutPort;",
        "            end consumer : PowerInPort;",
        "        }",
        "        interface def LogicSupplyInterface {",
        "            end supplier : LogicPowerOutPort;",
        "            end consumer : LogicPowerInPort;",
        "        }",
        "        interface def ControlSignalInterface {",
        "            end sender : SignalOutPort;",
        "            end receiver : SignalInPort;",
        "        }",
        "        interface def MechMountInterface {",
        "            end rotor : MechPort;",
        "            end mount : MechMountPort;",
        "        }",
        "",
        "        part def Airframe {",
        f'            attribute kitId : String = "{_esc_str(kit_id)}" {{ {_meta_origin("L1", kit_ref)} }}',
        f"            attribute dryMassKg : Real = {_fmt_real(af_dry)} {{ {_meta_origin(af_dry_lvl, af_dry_ref)} }}",
        f"            attribute wheelbaseM : Real = {_fmt_real(af_wb)} {{ {_meta_origin(af_wb_lvl, af_wb_ref)} }}",
        f"            attribute cdAreaM2 : Real = {_fmt_real(af_cda)} {{ {_meta_origin(af_cda_lvl, af_cda_ref)} }}",
        "            port armMount : MechMountPort;",
        "        }",
        "        part def BatteryPack {",
        f'            attribute batteryId : String = "{_esc_str(bat_id)}" {{ {_meta_origin("L1", bat_ref)} }}',
        f'            attribute chemistry : String = "{_esc_str(bat["chemistry"])}" {{ {_meta_origin("L1", bat_ref)} }}',
        f"            attribute cells : Integer = {int(bat_cells)} {{ {_meta_origin(bat_cells_lvl, bat_cells_ref)} }}",
        f"            attribute capacityAh : Real = {_fmt_real(bat_cap)} {{ {_meta_origin(bat_cap_lvl, bat_cap_ref)} }}",
        f"            attribute contCRate : Real = {_fmt_real(bat_crate)} {{ {_meta_origin(bat_crate_lvl, bat_crate_ref)} }}",
        f"            attribute maxContCurrentA : Real = {_fmt_real(bat_max_cont)} {{ {_meta_origin(bat['origin_level'], bat_ref)} }}",
        f"            attribute maxPulseCurrentA : Real = {_fmt_real(bat_max_pulse)} {{ {_meta_origin(bat['origin_level'], bat_ref)} }}",
        f"            attribute usableCapacityRatio : Real = {_fmt_real(usable_ratio)} {{ {_meta_origin('L0', 'frozen_m2_l0')} }}",
        f"            attribute massKg : Real = {_fmt_real(bat_mass)} {{ {_meta_origin(bat_mass_lvl, bat_mass_ref)} }}",
        f"            attribute rPackOhm : Real = {_fmt_real(bat_r)} {{ {_meta_origin(bat_r_lvl, bat_r_ref)} }}",
        f"            attribute vCutoffCellV : Real = {_fmt_real(v_cut_cell)} {{ {_meta_origin('user', 'spec_12grid_redline')} }}",
        "            port pwrOut : PowerOutPort;",
        "        }",
        "        part def PowerDistributionBoard {",
        f"            attribute cellsMin : Integer = {int(kit['pdb']['cells_min'])} {{ {_meta_origin(kit['pdb']['origin_level'], kit['pdb']['origin_ref'])} }}",
        f"            attribute cellsMax : Integer = {int(kit['pdb']['cells_max'])} {{ {_meta_origin(kit['pdb']['origin_level'], kit['pdb']['origin_ref'])} }}",
        f"            attribute contCurrentMaxA : Real = {_fmt_real(pdb_cont)} {{ {_meta_origin(pdb_cont_lvl, pdb_cont_ref)} }}",
        f"            attribute burstCurrentMaxA : Real = {_fmt_real(pdb_burst)} {{ {_meta_origin(pdb_burst_lvl, pdb_burst_ref)} }}",
        f"            attribute massKg : Real = {_fmt_real(pdb_mass)} {{ {_meta_origin(pdb_mass_lvl, pdb_mass_ref)} }}",
        "            port batIn : PowerInPort;",
        "            port escOut : PowerOutPort;",
        "            port bec5vOut : LogicPowerOutPort;",
        "        }",
        "        part def FlightController {",
        f"            attribute avionicsPowerW : Real = {_fmt_real(fc_pwr)} {{ {_meta_origin(fc_pwr_lvl, fc_pwr_ref)} }}",
        f"            attribute massKg : Real = {_fmt_real(fc_mass)} {{ {_meta_origin(fc_mass_lvl, fc_mass_ref)} }}",
        "            port v5In : LogicPowerInPort;",
        "            port pwmOut : SignalOutPort;",
        "        }",
        "        part def ElectronicSpeedController {",
        f"            attribute cellsMin : Integer = {int(kit['esc']['cells_min'])} {{ {_meta_origin(kit['esc']['origin_level'], kit['esc']['origin_ref'])} }}",
        f"            attribute cellsMax : Integer = {int(kit['esc']['cells_max'])} {{ {_meta_origin(kit['esc']['origin_level'], kit['esc']['origin_ref'])} }}",
        f"            attribute contCurrentMaxA : Real = {_fmt_real(esc_cont)} {{ {_meta_origin(esc_cont_lvl, esc_cont_ref)} }}",
        f"            attribute burstCurrentMaxA : Real = {_fmt_real(kit['esc']['burst_current_max_a'])} {{ {_meta_origin(kit['esc']['origin_level'], kit['esc']['origin_ref'])} }}",
        f"            attribute massKg : Real = {_fmt_real(esc_mass)} {{ {_meta_origin(esc_mass_lvl, esc_mass_ref)} }}",
        "            port pwrIn : PowerInPort;",
        "            port pwmIn : SignalInPort;",
        "            port phaseOut : PowerOutPort;",
        "        }",
        "        part def BrushlessMotor {",
        f'            attribute kitId : String = "{_esc_str(kit_id)}" {{ {_meta_origin("L1", kit_ref)} }}',
        f"            attribute ratedCells : Integer = {int(kit['rated_cells'])} {{ {_meta_origin(kit['motor']['origin_level'], kit['motor']['origin_ref'])} }}",
        f"            attribute vRefV : Real = {_fmt_real(kit['motor']['v_ref_v'])} {{ {_meta_origin(kit['motor']['origin_level'], kit['motor']['origin_ref'])} }}",
        f"            attribute c0W : Real = {_fmt_real(coeffs['c0_w'])} {{ {_meta_origin('derived', f'nnls:{kit_id}')} }}",
        f"            attribute c1WPerN : Real = {_fmt_real(coeffs['c1_w_per_n'])} {{ {_meta_origin('derived', f'nnls:{kit_id}')} }}",
        f"            attribute c2WPerN15 : Real = {_fmt_real(coeffs['c2_w_per_n15'])} {{ {_meta_origin('derived', f'nnls:{kit_id}')} }}",
        f"            attribute tMaxRefN : Real = {_fmt_real(fit['t_max_ref_n'])} {{ {_meta_origin('L1', kit['motor']['origin_ref'])} }}",
        f"            attribute iMaxRefA : Real = {_fmt_real(fit['i_max_ref_a'])} {{ {_meta_origin('L1', kit['motor']['origin_ref'])} }}",
        f"            attribute kv : Real = {_fmt_real(mot_kv)} {{ {_meta_origin(mot_kv_lvl, mot_kv_ref)} }}",
        f"            attribute maxPowerW : Real = {_fmt_real(mot_pwr)} {{ {_meta_origin(mot_pwr_lvl, mot_pwr_ref)} }}",
        f"            attribute massKg : Real = {_fmt_real(mot_mass)} {{ {_meta_origin(mot_mass_lvl, mot_mass_ref)} }}",
        "            port phaseIn : PowerInPort;",
        "            port shaftOut : MechPort;",
        "        }",
        "        part def Propeller {",
        f"            attribute diameterM : Real = {_fmt_real(prop_d)} {{ {_meta_origin(prop_d_lvl, prop_d_ref)} }}",
        f"            attribute pitchM : Real = {_fmt_real(prop_p)} {{ {_meta_origin(prop_p_lvl, prop_p_ref)} }}",
        f"            attribute massKg : Real = {_fmt_real(prop_mass)} {{ {_meta_origin(prop_mass_lvl, prop_mass_ref)} }}",
        "            port hubIn : MechMountPort;",
        "            port thrustOut : MechPort;",
        "        }",
        "    }",
        "",
        "    package Mission {",
        "        private import Library::*;",
        f"        attribute payloadMassKg : Real = {_fmt_real(spec['payload_mass_kg'])} {{ {_meta_locked_origin('user', 'user', 'spec_12grid')} }}",
        f"        attribute rangeOnewayM : Real = {_fmt_real(spec['range_oneway_m'])} {{ {_meta_locked_origin('user', 'user', 'spec_12grid')} }}",
        f"        attribute cruiseAltM : Real = {_fmt_real(spec['cruise_alt_m'])} {{ {_meta_locked_origin('user', 'user', 'spec_12grid')} }}",
        f"        attribute targetHoverS : Real = {_fmt_real(spec['target_hover_s'])} {{ {_meta_locked_origin('user', 'user', 'spec_12grid')} }}",
        f"        attribute cruiseSpeedMps : Real = {_fmt_real(spec['cruise_speed_mps'])} {{ {_meta_locked_origin('user', 'user', 'spec_12grid')} }}",
        "    }",
        "",
        "    package Vehicle {",
        "        private import Library::*;",
        f"        part def {sys_def_name} {{",
        '            @BackendHint { backend = "V15MultirotorOMC"; }',
        "",
        "            part <U1> airframe : Airframe {",
        f"                doc /* 参数化 L0 机架结构（{rotor_cfg}，轴距 {_fmt_real(af_wb)} m） */",
        f"                :>> dryMassKg = {_fmt_real(af_dry)} {{ {_meta_origin(af_dry_lvl, af_dry_ref)} }}",
        f"                :>> wheelbaseM = {_fmt_real(af_wb)} {{ {_meta_locked_origin('kit', af_wb_lvl, af_wb_ref)} }}",
        f"                :>> cdAreaM2 = {_fmt_real(af_cda)} {{ {_meta_origin(af_cda_lvl, af_cda_ref)} }}",
        "            }",
        "            part <U2> battery : BatteryPack {",
        f"                doc /* {bat['label']} */",
        f"                :>> cells = {int(bat_cells)} {{ {_meta_locked_origin('kit', bat_cells_lvl, bat_cells_ref)} }}",
        f"                :>> capacityAh = {_fmt_real(bat_cap)} {{ {_meta_origin(bat_cap_lvl, bat_cap_ref)} }}",
        f"                :>> contCRate = {_fmt_real(bat_crate)} {{ {_meta_origin(bat_crate_lvl, bat_crate_ref)} }}",
        f"                :>> massKg = {_fmt_real(bat_mass)} {{ {_meta_origin(bat_mass_lvl, bat_mass_ref)} }}",
        f"                :>> rPackOhm = {_fmt_real(bat_r)} {{ {_meta_origin(bat_r_lvl, bat_r_ref)} }}",
        "            }",
        "            part <U3> pdb : PowerDistributionBoard {",
        f"                doc /* {kit['pdb']['model']} */",
        f"                :>> contCurrentMaxA = {_fmt_real(pdb_cont)} {{ {_meta_origin(pdb_cont_lvl, pdb_cont_ref)} }}",
        f"                :>> burstCurrentMaxA = {_fmt_real(pdb_burst)} {{ {_meta_origin(pdb_burst_lvl, pdb_burst_ref)} }}",
        f"                :>> massKg = {_fmt_real(pdb_mass)} {{ {_meta_origin(pdb_mass_lvl, pdb_mass_ref)} }}",
        "            }",
        "            part <U4> fc : FlightController {",
        f"                doc /* {l0['avionics_default']['fc_model']} */",
        f"                :>> avionicsPowerW = {_fmt_real(fc_pwr)} {{ {_meta_origin(fc_pwr_lvl, fc_pwr_ref)} }}",
        f"                :>> massKg = {_fmt_real(fc_mass)} {{ {_meta_origin(fc_mass_lvl, fc_mass_ref)} }}",
        "            }",
        "            part <U5> escGroup : ElectronicSpeedController {",
        f"                doc /* {kit['esc']['model']}（{n_rotors} 路等效） */",
        f'                @Equivalent {{ members = "{esc_members}"; count = {n_rotors}; note = "{eq_note}"; }}',
        f"                :>> contCurrentMaxA = {_fmt_real(esc_cont)} {{ {_meta_origin(esc_cont_lvl, esc_cont_ref)} }}",
        f"                :>> massKg = {_fmt_real(esc_mass)} {{ {_meta_origin(esc_mass_lvl, esc_mass_ref)} }}",
        "            }",
        "            part <U6> motorGroup : BrushlessMotor {",
        f"                doc /* {kit['motor']['model']}（{n_rotors} 路等效） */",
        f'                @Equivalent {{ members = "{mot_members}"; count = {n_rotors}; note = "{eq_note}"; }}',
        f"                :>> kv = {_fmt_real(mot_kv)} {{ {_meta_origin(mot_kv_lvl, mot_kv_ref)} }}",
        f"                :>> maxPowerW = {_fmt_real(mot_pwr)} {{ {_meta_origin(mot_pwr_lvl, mot_pwr_ref)} }}",
        f"                :>> massKg = {_fmt_real(mot_mass)} {{ {_meta_origin(mot_mass_lvl, mot_mass_ref)} }}",
        "            }",
        "            part <U7> propGroup : Propeller {",
        f"                doc /* {kit['propeller']['model']}（{n_rotors} 桨等效） */",
        f'                @Equivalent {{ members = "{prop_members}"; count = {n_rotors}; note = "{eq_note}"; }}',
        f"                :>> diameterM = {_fmt_real(prop_d)} {{ {_meta_origin(prop_d_lvl, prop_d_ref)} }}",
        f"                :>> pitchM = {_fmt_real(prop_p)} {{ {_meta_origin(prop_p_lvl, prop_p_ref)} }}",
        f"                :>> massKg = {_fmt_real(prop_mass)} {{ {_meta_origin(prop_mass_lvl, prop_mass_ref)} }}",
        "            }",
        "",
        "            interface <IF1> batToPdb : PowerBusInterface connect battery.pwrOut to pdb.batIn;",
        "            interface <IF2> pdbToEsc : PowerBusInterface connect pdb.escOut to escGroup.pwrIn;",
        "            interface <IF3> pdbToFc : LogicSupplyInterface connect pdb.bec5vOut to fc.v5In;",
        "            interface <IF4> fcToEsc : ControlSignalInterface connect fc.pwmOut to escGroup.pwmIn;",
        "            interface <IF5> escToMotor : PowerBusInterface connect escGroup.phaseOut to motorGroup.phaseIn;",
        "            interface <IF6> motorToProp : MechMountInterface connect motorGroup.shaftOut to propGroup.hubIn;",
        "            interface <IF7> propToFrame : MechMountInterface connect propGroup.thrustOut to airframe.armMount;",
        "",
        "            flow <FL1> of DCBusPower from battery.pwrOut.pwr to pdb.batIn.pwr;",
        "            flow <FL2> of DCBusPower from pdb.escOut.pwr to escGroup.pwrIn.pwr;",
        "            flow <FL3> of Regulated5V from pdb.bec5vOut.v5 to fc.v5In.v5;",
        "            flow <FL4> of PwmSignal from fc.pwmOut.cmd to escGroup.pwmIn.cmd;",
        "            flow <FL5> of DCBusPower from escGroup.phaseOut.pwr to motorGroup.phaseIn.pwr;",
        "            flow <FL6> of RotorForce from propGroup.thrustOut.force to airframe.armMount.force;",
        "        }",
        "    }",
        "",
        "    package Requirements {",
        "        private import Library::*;",
        "        private import Vehicle::*;",
        "",
        "        requirement def <R1> ThrustWeightRatioReq {",
        f"            doc /* 满电静态推重比不低于 {_fmt_real(min_twr)} */",
        '            @JudgeBinding { metricKey = "propulsion.twr"; unitScale = 1.0; autoVerifiable = true; }',
        f"            subject uav : {sys_def_name};",
        "            attribute twr : Real;",
        f"            require constraint {{ twr >= {_fmt_real(min_twr)} }}",
        "        }",
        "        requirement def <R2> LandingSocReq {",
        f"            doc /* 任务落地剩余电量 SOC 不低于 {min_soc_end * 100:.1f}% */",
        '            @JudgeBinding { metricKey = "battery.soc_end"; unitScale = 1.0; autoVerifiable = true; }',
        f"            subject uav : {sys_def_name};",
        "            attribute socEnd : Real;",
        f"            require constraint {{ socEnd >= {_fmt_real(min_soc_end)} }}",
        "        }",
        "        requirement def <R3> MinCellVoltageReq {",
        f"            doc /* 全程单节电池最低动态端压不低于 {_fmt_real(v_cut_cell)} V/cell（4S/6S 自动无关化） */",
        '            @JudgeBinding { metricKey = "battery.v_cell_min"; unitScale = 1.0; autoVerifiable = true; }',
        f"            subject uav : {sys_def_name};",
        "            attribute vCellMin : Real;",
        f"            require constraint {{ vCellMin >= {_fmt_real(v_cut_cell)} }}",
        "        }",
        "        requirement def <R4> MaxEscCurrentReq {",
        f"            doc /* 全程单路电调近似峰值电流不超过 {_fmt_real(esc_cont)} A（随换档自动联动） */",
        '            @JudgeBinding { metricKey = "esc.i_max_a"; unitScale = 1.0; autoVerifiable = true; }',
        f"            subject uav : {sys_def_name};",
        "            attribute iEscMax : Real;",
        f"            require constraint {{ iEscMax <= {_fmt_real(esc_cont)} }}",
        "        }",
        "        requirement def <R5> TipClearanceReq {",
        "            doc /* 相邻桨叶桨尖安全间隙大于 0 m（分析验证：几何解析计算） */",
        '            @JudgeBinding { metricKey = "geometry.tip_clearance_m"; unitScale = 1.0; autoVerifiable = true; }',
        f"            subject uav : {sys_def_name};",
        "            attribute tipClearanceM : Real;",
        "            require constraint { tipClearanceM > 0.0 }",
        "        }",
        "        requirement def <R6> MissionCompletionReq {",
        "            doc /* 任务全程顺利完成（到达任务终点且未发生电池电压崩溃提前终止） */",
        '            @JudgeBinding { metricKey = "mission.completed"; unitScale = 1.0; autoVerifiable = true; }',
        f"            subject uav : {sys_def_name};",
        "            attribute completed : Boolean;",
        "            require constraint { completed == true }",
        "        }",
        "        requirement def <R7> DynamicThrustMarginReq {",
        "            doc /* 全程动态可用推重比及瞬时可用/需求推力裕度不低于 1.0（堵死动态推力饱和伪 PASS） */",
        '            @JudgeBinding { metricKey = "propulsion.dynamic_thrust_ratio"; unitScale = 1.0; autoVerifiable = true; }',
        f"            subject uav : {sys_def_name};",
        "            attribute dynThrustRatio : Real;",
        "            require constraint { dynThrustRatio >= 1.0 }",
        "        }",
        "        requirement def <R8> MaxPackCurrentReq {",
        f"            doc /* 全程整包/分电板母线峰值电流不超过 {_fmt_real(i_bat_max)} A（PDB/电池C倍率/BMS持续上限最小值，自动联动） */",
        '            @JudgeBinding { metricKey = "battery.i_pack_max_a"; unitScale = 1.0; autoVerifiable = true; }',
        f"            subject uav : {sys_def_name};",
        "            attribute iPackMax : Real;",
        f"            require constraint {{ iPackMax <= {_fmt_real(i_bat_max)} }}",
        "        }",
        "",
        f"        part uav : {sys_def_name};",
        "        requirement r1 : ThrustWeightRatioReq;",
        "        requirement r2 : LandingSocReq;",
        "        requirement r3 : MinCellVoltageReq;",
        "        requirement r4 : MaxEscCurrentReq;",
        "        requirement r5 : TipClearanceReq;",
        "        requirement r6 : MissionCompletionReq;",
        "        requirement r7 : DynamicThrustMarginReq;",
        "        requirement r8 : MaxPackCurrentReq;",
        "        satisfy r1 by uav;",
        "        satisfy r2 by uav;",
        "        satisfy r3 by uav;",
        "        satisfy r4 by uav;",
        "        satisfy r5 by uav;",
        "        satisfy r6 by uav;",
        "        satisfy r7 by uav;",
        "        satisfy r8 by uav;",
        "",
        "        verification def SimulationJudge {",
        f"            subject uav : {sys_def_name};",
        "            objective {",
        "                verify r1;",
        "                verify r2;",
        "                verify r3;",
        "                verify r4;",
        "                verify r5;",
        "                verify r6;",
        "                verify r7;",
        "                verify r8;",
        "            }",
        "        }",
        "    }",
        "}",
    ]
    return "\n".join(lines) + "\n"


def build_and_validate_sysml(
    spec: dict[str, Any],
    *,
    catalog: LoadedCatalog | None = None,
    package_name: str | None = None,
    unit_overrides: dict[str, dict[str, dict[str, Any]]] | None = None,
) -> tuple[str, str, GenericSystemIR, list[str]]:
    """Render, parse via ANTLR SLL/LL, extract ``GenericSystemIR``, and validate 0 ERROR."""
    sysml_text = render_uav_sysml(
        spec,
        catalog=catalog,
        package_name=package_name,
        unit_overrides=unit_overrides,
    )
    ensure_parser_warmed(announce=False)
    parsed = parse_sysml(sysml_text)
    ir = extract_generic_ir(parsed)
    val = validate_generic_ir(ir)
    errors = [f"{e.code}: {e.message}" for e in val.errors]
    return sysml_text, parsed.mode, ir, errors


def _values_equal(a: Any, b: Any) -> bool:
    if isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool) and not isinstance(b, bool):
        return math.isclose(float(a), float(b), rel_tol=1e-6, abs_tol=1e-7)
    return a == b


def read_back_canonical_state_from_sysml(
    sysml_text: str,
    *,
    catalog: LoadedCatalog | None = None,
) -> dict[str, Any]:
    """Read mission params, redlines, discrete IDs, AND non-default unit overrides ONLY from ``model.sysml``.

    Guarantees ``model.sysml`` remains the single source of truth when switching kit or rotor config.
    """
    cat = catalog or load_catalog()
    ensure_parser_warmed(announce=False)
    parsed = parse_sysml(sysml_text)
    ir = extract_generic_ir(parsed)
    derived = derive_from_sysml_ir(ir, catalog=cat)

    kit_id = derived["kit_id"]
    bat_id = derived["battery_id"]
    n_rotors = int(derived["n_rotors"])
    spec: dict[str, Any] = {
        "payload_mass_kg": derived["mission"]["payload_mass_kg"],
        "range_oneway_m": derived["mission"]["range_oneway_m"],
        "cruise_alt_m": derived["mission"]["cruise_alt_m"],
        "target_hover_s": derived["mission"]["target_hover_s"],
        "cruise_speed_mps": derived["mission"]["cruise_speed_mps"],
        "min_twr": derived["redlines"]["min_twr"],
        "min_soc_end": derived["redlines"]["min_soc_end"],
        "v_cutoff_cell_v": derived["redlines"]["v_cutoff_cell_v"],
        "rotor_config": rotor_config_from_count(n_rotors) if n_rotors in (4, 6) else "X4",
        "kit_id": kit_id,
        "battery_id": bat_id,
        "wheelbase_m": derived["wheelbase_m"],
        "wheelbase_auto_derived": False,
    }

    # Compare every unit scalar in model.sysml against current catalog baseline to detect overrides
    base_defaults: dict[str, dict[str, tuple[Any, str, str]]] = {}
    if kit_id in cat.kits_by_id and bat_id in cat.batteries_by_id:
        base_defaults = _catalog_default_unit_values(spec, cat)

    detected_overrides: dict[str, dict[str, dict[str, Any]]] = {}
    umap = ir.unit_map()
    for uname, attr_keys in UNIT_INSTANCE_SCALARS.items():
        unode = umap.get(uname)
        if unode is None:
            continue
        for akey in attr_keys:
            sa = unode.attrs.get(akey)
            if sa is None or sa.is_default:
                continue
            lvl = (sa.origin_level or "").strip()
            ref = (sa.origin_ref or "").strip()
            base_entry = base_defaults.get(uname, {}).get(akey)
            is_different = True
            if base_entry is not None:
                bval, blvl, bref = base_entry
                if _values_equal(sa.value, bval) and lvl == blvl and ref == bref:
                    is_different = False
            if is_different and lvl in _USER_OVERRIDE_ORIGINS:
                detected_overrides.setdefault(uname, {})[akey] = {
                    "value": sa.value,
                    "origin_level": lvl,
                    "origin_ref": ref or "sysml_readback",
                }

    return {
        "package_name": ir.package_name,
        "parse_mode": parsed.mode,
        "spec": spec,
        "unit_overrides": detected_overrides,
        "derived": derived,
        "ir": ir,
    }


__all__ = [
    "UNIT_INSTANCE_SCALARS",
    "build_and_validate_sysml",
    "read_back_canonical_state_from_sysml",
    "render_uav_sysml",
]
