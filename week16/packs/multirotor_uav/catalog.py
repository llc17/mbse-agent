"""Read-only propulsion kit & LiPo battery catalog, L0 airframe family, and 0-cost feasibility scanner.

Invariants:
- Loads ``kits.json`` read-only, verifies ``frozen_l0_sha256`` integrity;
- Strictly enforces ``chemistry == "LiPo"`` matching M0 frozen resting OCV(SOC) curve;
- Verifies every kit's NNLS propulsion curve against its primary bench points (LOOCV <= 5%);
- Computes deterministic L0 parameterized airframe ``dry_mass_kg`` and ``cd_a_m2``;
- Provides 0-cost discrete feasibility scanning across all ``(rotor_config, kit_id, battery_id)``
  combinations for preflight early-stop and read-only diagnosis.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import hashlib
import json
import math
from pathlib import Path
from typing import Any, Callable, Sequence

from .reference_solver import (
    LIPO_OCV_SOC_BP,
    LIPO_OCV_VOLT_BP,
    evaluate_propulsion_loocv,
    evaluate_static_baseline,
    simulate_mission_rk4,
)

CATALOG_PATH = Path(__file__).resolve().parent / "kits.json"
ALLOWED_ROTOR_COUNTS: tuple[int, ...] = (4, 6)
ROTOR_CONFIG_MAP: dict[str, int] = {"X4": 4, "X6": 6}
FULL_SPEED_GRID_MPS: tuple[float, ...] = tuple(float(v) for v in range(2, 19))


class CatalogValidationError(ValueError):
    """Raised when ``kits.json`` violates frozen L0 hash, chemistry, or LOOCV invariants."""


def compute_canonical_sha256(payload: dict[str, Any]) -> str:
    raw = json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def rotor_count_from_config(rotor_config: str | int) -> int:
    if isinstance(rotor_config, int) and not isinstance(rotor_config, bool):
        if rotor_config in ALLOWED_ROTOR_COUNTS:
            return rotor_config
        raise ValueError(f"仅支持对称四旋翼(4/X4)与六旋翼(6/X6)，收到：{rotor_config!r}")
    s = str(rotor_config or "").strip().upper()
    if s in ROTOR_CONFIG_MAP:
        return ROTOR_CONFIG_MAP[s]
    if s in ("4", "QUAD", "QUADROTOR"):
        return 4
    if s in ("6", "HEX", "HEXAROTOR"):
        return 6
    raise ValueError(f"不支持的构型 {rotor_config!r}（仅支持 X4 / X6）。")


def rotor_config_from_count(n_rotors: int) -> str:
    if int(n_rotors) == 4:
        return "X4"
    if int(n_rotors) == 6:
        return "X6"
    raise ValueError(f"不支持的旋翼数：{n_rotors}（仅支持 4 或 6）。")


def adjacent_rotor_chord_m(wheelbase_m: float, n_rotors: int) -> float:
    return float(wheelbase_m) * math.sin(math.pi / int(n_rotors))


def compute_tip_clearance_m(wheelbase_m: float, prop_diameter_m: float, n_rotors: int) -> float:
    return adjacent_rotor_chord_m(wheelbase_m, n_rotors) - float(prop_diameter_m)


def recommend_wheelbase_m(
    kit: dict[str, Any],
    n_rotors: int,
    *,
    min_clearance_ratio: float = 0.15,
    min_clearance_floor_m: float = 0.030,
) -> float:
    """Derive safe nominal wheelbase [m] for *kit* and *n_rotors*."""
    n = int(n_rotors)
    prop_d = float(kit["propeller"]["diameter_m"])
    req_clear = max(min_clearance_floor_m, min_clearance_ratio * prop_d)
    min_wb = (prop_d + req_clear) / math.sin(math.pi / n)
    # Round up cleanly to 0.02 m grid
    derived_wb = math.ceil(min_wb / 0.02 - 1e-9) * 0.02
    ref_map = kit.get("recommended_wheelbase_m") or {}
    ref_val = ref_map.get(rotor_config_from_count(n))
    if ref_val is not None:
        ref_f = float(ref_val)
        if compute_tip_clearance_m(ref_f, prop_d, n) >= min_clearance_floor_m:
            return round(ref_f, 4)
    return round(derived_wb, 4)


def compute_parametric_airframe_l0(
    wheelbase_m: float,
    n_rotors: int,
    l0_airframe_family: dict[str, Any],
) -> dict[str, float]:
    """Deterministic L0 parameterized airframe family (anchored exactly at Holybro S500 V2 X4 0.48 m)."""
    wb = float(wheelbase_m)
    n = int(n_rotors)
    wb_ref = float(l0_airframe_family["ref_wheelbase_m"])
    m_center_ref = float(l0_airframe_family["center_mass_ref_kg"])
    center_exp = float(l0_airframe_family["center_mass_exp"])
    arm_mass_per_m = float(l0_airframe_family["arm_mass_per_m_kg"])
    arm_exp = float(l0_airframe_family["arm_mass_scale_exp"])
    cd_a_ref = float(l0_airframe_family["cd_a_ref_m2"])
    cd_a_exp = float(l0_airframe_family["cd_a_wheelbase_exp"])
    cd_a_rotor_step = float(l0_airframe_family["cd_a_extra_rotor_factor"])

    ratio = max(wb / wb_ref, 0.25)
    m_center = m_center_ref * (ratio ** center_exp)
    m_arms = n * (wb / 2.0) * arm_mass_per_m * (ratio ** arm_exp)
    dry_mass_kg = round(m_center + m_arms, 4)
    cd_a_m2 = round(cd_a_ref * (ratio ** cd_a_exp) * (1.0 + cd_a_rotor_step * (n - 4)), 4)
    return {
        "dry_mass_kg": dry_mass_kg,
        "cd_a_m2": cd_a_m2,
    }


@dataclass(frozen=True)
class LoadedCatalog:
    raw: dict[str, Any]
    kits_by_id: dict[str, dict[str, Any]]
    batteries_by_id: dict[str, dict[str, Any]]
    kit_fits: dict[str, dict[str, Any]]
    frozen_l0: dict[str, Any]
    frozen_l0_sha256: str
    demo_cases: dict[str, Any]

    def list_kit_ids(self) -> tuple[str, ...]:
        return tuple(self.kits_by_id.keys())

    def list_battery_ids(self) -> tuple[str, ...]:
        return tuple(self.batteries_by_id.keys())

    def get_kit(self, kit_id: str) -> dict[str, Any]:
        if kit_id not in self.kits_by_id:
            raise KeyError(f"未知动力套件 ID：{kit_id!r}（可用：{list(self.kits_by_id)}）")
        return self.kits_by_id[kit_id]

    def get_battery(self, battery_id: str) -> dict[str, Any]:
        if battery_id not in self.batteries_by_id:
            raise KeyError(f"未知电池 ID：{battery_id!r}（可用：{list(self.batteries_by_id)}）")
        return self.batteries_by_id[battery_id]

    def compatible_batteries_for_kit(self, kit_id: str) -> list[dict[str, Any]]:
        kit = self.get_kit(kit_id)
        rated_cells = int(kit["rated_cells"])
        return [b for b in self.batteries_by_id.values() if int(b["cells"]) == rated_cells]

    def default_battery_for_kit(self, kit_id: str) -> dict[str, Any]:
        kit = self.get_kit(kit_id)
        pref = str(kit.get("default_battery_id") or "")
        if pref and pref in self.batteries_by_id:
            return self.batteries_by_id[pref]
        compat = self.compatible_batteries_for_kit(kit_id)
        if not compat:
            raise CatalogValidationError(f"套件 {kit_id} 缺少匹配电芯数({kit['rated_cells']}S)的 LiPo 电池。")
        return compat[0]


def validate_catalog_data(raw: dict[str, Any], *, verify_hash: bool = True) -> LoadedCatalog:
    """Validate frozen L0 hash, LiPo chemistry constraint, and NNLS LOOCV <= 5% for every kit."""
    frozen_block = raw.get("frozen_m2_l0_bundle")
    if not isinstance(frozen_block, dict):
        raise CatalogValidationError("kits.json 缺少 frozen_m2_l0_bundle 冻结块。")
    expected_sha = str(raw.get("frozen_l0_sha256") or "").strip()
    actual_sha = compute_canonical_sha256(frozen_block)
    if verify_hash and actual_sha != expected_sha:
        raise CatalogValidationError(
            f"kits.json 冻结 L0/工况表 SHA-256 校验失败：期望 {expected_sha}，实际 {actual_sha}。"
        )

    l0 = frozen_block["l0_assumptions"]
    g = float(l0["environment"]["g_mps2"])

    batteries_by_id: dict[str, dict[str, Any]] = {}
    for bat in raw.get("batteries") or []:
        bid = str(bat.get("battery_id") or "").strip()
        if not bid:
            raise CatalogValidationError("存在缺少 battery_id 的电池条目。")
        chem = str(bat.get("chemistry") or "").strip()
        if chem != "LiPo":
            raise CatalogValidationError(
                f"电池 {bid} 化学体系为 {chem!r}，本版本仅接受 LiPo 以匹配 M0 冻结 OCV 曲线。"
            )
        if int(bat.get("cells", 0)) <= 0 or float(bat.get("capacity_ah", 0)) <= 0:
            raise CatalogValidationError(f"电池 {bid} 串数或容量非法。")
        if float(bat.get("cont_c_rate", 0)) <= 0 or float(bat.get("mass_kg", 0)) <= 0:
            raise CatalogValidationError(f"电池 {bid} 放电倍率或质量非法。")
        if not bat.get("primary_urls") or not bat.get("verified_date"):
            raise CatalogValidationError(f"电池 {bid} 缺少一手出处 URL 或核对日期。")
        batteries_by_id[bid] = bat

    kits_by_id: dict[str, dict[str, Any]] = {}
    kit_fits: dict[str, dict[str, Any]] = {}
    for kit in raw.get("kits") or []:
        kid = str(kit.get("kit_id") or "").strip()
        if not kid:
            raise CatalogValidationError("存在缺少 kit_id 的套件条目。")
        if not kit.get("primary_urls") or not kit.get("verified_date"):
            raise CatalogValidationError(f"套件 {kid} 缺少一手出处 URL 或核对日期。")
        pts = kit.get("bench_points") or []
        fit = evaluate_propulsion_loocv(pts, g=g, max_interior_err_pct=5.0)
        if not fit["loocv_passed"]:
            raise CatalogValidationError(
                f"套件 {kid} NNLS LOOCV 内点最大误差 {fit['loocv_interior_max_rel_err_pct']}% 超过 5% 门禁。"
            )
        kits_by_id[kid] = kit
        kit_fits[kid] = fit

    if not kits_by_id:
        raise CatalogValidationError("kits.json 至少需要 1 档动力套件。")
    if not batteries_by_id:
        raise CatalogValidationError("kits.json 至少需要 1 款 LiPo 电池。")

    return LoadedCatalog(
        raw=raw,
        kits_by_id=kits_by_id,
        batteries_by_id=batteries_by_id,
        kit_fits=kit_fits,
        frozen_l0=l0,
        frozen_l0_sha256=actual_sha,
        demo_cases=dict(frozen_block.get("demo_cases") or {}),
    )


@lru_cache(maxsize=4)
def load_catalog(path: Path = CATALOG_PATH) -> LoadedCatalog:
    raw = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    return validate_catalog_data(raw, verify_hash=True)


def _extract_override_val(
    unit_overrides: dict[str, dict[str, Any]] | None,
    unit_name: str,
    attr_name: str,
    default: Any,
) -> Any:
    if not unit_overrides or unit_name not in unit_overrides:
        return default
    unit_map = unit_overrides[unit_name]
    if not isinstance(unit_map, dict) or attr_name not in unit_map:
        return default
    entry = unit_map[attr_name]
    if isinstance(entry, dict) and "value" in entry:
        return entry["value"]
    return entry


def build_sim_params_for_combo(
    catalog: LoadedCatalog,
    *,
    kit_id: str,
    battery_id: str,
    n_rotors: int,
    payload_mass_kg: float,
    range_oneway_m: float,
    cruise_alt_m: float,
    target_hover_s: float,
    cruise_speed_mps: float,
    min_soc_end: float,
    v_cutoff_cell_v: float,
    wheelbase_m: float | None = None,
    forward_power_bound: int = 1,
    cd_a_multiplier: float = 1.0,
    unit_overrides: dict[str, dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build complete simulation parameter dict & derived summary for a discrete combo.

    Optional *unit_overrides* passes through canonical single-unit overrides (such as
    ``fc.avionicsPowerW``, ``fc.massKg``, or unchanged unit parameters) so feasibility
    scanning matches post-switch simulation behavior.
    """
    kit = catalog.get_kit(kit_id)
    bat = catalog.get_battery(battery_id)
    fit = catalog.kit_fits[kit_id]
    l0 = catalog.frozen_l0
    env = l0["environment"]
    pr = l0["propulsion_and_redlines"]
    av = l0["avionics_default"]
    af_fam = l0["airframe_l0_family"]
    mp = l0["mission_kinematics"]

    ov_wb = _extract_override_val(unit_overrides, "airframe", "wheelbaseM", None)
    if wheelbase_m is not None:
        wb = float(wheelbase_m)
    elif ov_wb is not None:
        wb = float(ov_wb)
    else:
        wb = recommend_wheelbase_m(kit, n_rotors)
    af = compute_parametric_airframe_l0(wb, n_rotors, af_fam)
    af_dry_mass = float(_extract_override_val(unit_overrides, "airframe", "dryMassKg", af["dry_mass_kg"]))
    af_cd_a = float(_extract_override_val(unit_overrides, "airframe", "cdAreaM2", af["cd_a_m2"]))

    esc_mass = float(_extract_override_val(unit_overrides, "escGroup", "massKg", kit["esc"]["mass_kg"]))
    esc_cont = float(_extract_override_val(unit_overrides, "escGroup", "contCurrentMaxA", kit["esc"]["cont_current_max_a"]))
    mot_mass = float(_extract_override_val(unit_overrides, "motorGroup", "massKg", kit["motor"]["mass_kg"]))
    prop_mass = float(_extract_override_val(unit_overrides, "propGroup", "massKg", kit["propeller"]["mass_kg"]))
    prop_d = float(_extract_override_val(unit_overrides, "propGroup", "diameterM", kit["propeller"]["diameter_m"]))
    prop_unit_mass = esc_mass + mot_mass + prop_mass

    pdb_mass = float(_extract_override_val(unit_overrides, "pdb", "massKg", kit["pdb"]["mass_kg"]))
    pdb_cont = float(_extract_override_val(unit_overrides, "pdb", "contCurrentMaxA", kit["pdb"]["cont_current_max_a"]))
    pdb_burst = float(_extract_override_val(unit_overrides, "pdb", "burstCurrentMaxA", kit["pdb"]["burst_current_max_a"]))
    fc_mass = float(_extract_override_val(unit_overrides, "fc", "massKg", av["fc_mass_kg"]))
    p_avionics = float(_extract_override_val(unit_overrides, "fc", "avionicsPowerW", av["avionics_power_w"]))

    bat_cells = int(round(float(_extract_override_val(unit_overrides, "battery", "cells", bat["cells"]))))
    bat_cap = float(_extract_override_val(unit_overrides, "battery", "capacityAh", bat["capacity_ah"]))
    bat_crate = float(_extract_override_val(unit_overrides, "battery", "contCRate", bat["cont_c_rate"]))
    bat_mass = float(_extract_override_val(unit_overrides, "battery", "massKg", bat["mass_kg"]))
    bat_r_pack = float(_extract_override_val(unit_overrides, "battery", "rPackOhm", bat["r_pack_ohm"]))

    m_empty = af_dry_mass + pdb_mass + fc_mass + n_rotors * prop_unit_mass
    m_total = round(m_empty + bat_mass + float(payload_mass_kg), 6)

    c_eff_ah = bat_cap * float(bat.get("usable_capacity_ratio", l0["battery_defaults"]["usable_capacity_ratio"]))
    bat_c_limit = bat_cap * bat_crate
    bat_bms_cont = float(bat.get("max_cont_current_a") or 0.0)
    i_bat_max = min(pdb_cont, bat_c_limit)
    if bat_bms_cont > 0.0:
        i_bat_max = min(i_bat_max, bat_bms_cont)

    coeffs = fit["coeffs"]
    params: dict[str, Any] = {
        "mode": 1,
        "forward_power_bound": int(forward_power_bound),
        "n_rotors": int(n_rotors),
        "m_total": m_total,
        "g": float(env["g_mps2"]),
        "rho_air": float(env["rho_air_kg_m3"]),
        "cd_a": round(af_cd_a * float(cd_a_multiplier), 6),
        "p_avionics": p_avionics,
        "c0_w": float(coeffs["c0_w"]),
        "c1_w_per_n": float(coeffs["c1_w_per_n"]),
        "c2_w_per_n15": float(coeffs["c2_w_per_n15"]),
        "t_max_ref_n": float(fit["t_max_ref_n"]),
        "v_ref": float(kit["motor"]["v_ref_v"]),
        "eta_prop_em": float(pr["eta_prop_em_incremental"]),
        "descent_power_min_ratio": float(pr["descent_power_min_ratio"]),
        "n_cells": bat_cells,
        "c_eff_ah": round(c_eff_ah, 6),
        "r_pack": bat_r_pack,
        "soc_init": float(l0["battery_defaults"]["initial_soc"]),
        "soc_cutoff": float(min_soc_end),
        "v_cutoff_cell": float(v_cutoff_cell_v),
        "i_esc_max": esc_cont,
        "i_bat_max": round(i_bat_max, 4),
        "v_extrap_ratio": float(pr["v_extrap_warn_ratio"]),
        "z_cruise": float(cruise_alt_m),
        "v_climb": float(mp["v_climb_mps"]),
        "v_descent": float(mp["v_descent_mps"]),
        "range_oneway": float(range_oneway_m),
        "v_cruise": float(cruise_speed_mps),
        "t_hover_target": float(target_hover_s),
        "a_z_max": float(mp["a_z_max_mps2"]),
        "a_x_max": float(mp["a_x_max_mps2"]),
    }
    meta = {
        "kit_id": kit_id,
        "battery_id": battery_id,
        "rotor_config": rotor_config_from_count(n_rotors),
        "n_rotors": n_rotors,
        "wheelbase_m": wb,
        "dry_mass_kg": af_dry_mass,
        "cd_a_m2": af_cd_a,
        "m_empty_kg": round(m_empty, 4),
        "m_total_kg": round(m_total, 4),
        "tip_clearance_m": round(compute_tip_clearance_m(wb, prop_d, n_rotors), 4),
        "i_max_ref_a": float(fit["i_max_ref_a"]),
        "t_max_ref_n": float(fit["t_max_ref_n"]),
        "i_esc_max_a": esc_cont,
        "i_bat_max_a": round(i_bat_max, 4),
        "pdb_burst_current_a": pdb_burst,
        "bat_c_limit_a": round(bat_c_limit, 4),
    }
    return params, meta


def scan_discrete_feasible_space(
    catalog: LoadedCatalog,
    *,
    payload_mass_kg: float,
    range_oneway_m: float,
    cruise_alt_m: float,
    target_hover_s: float,
    cruise_speed_mps: float,
    min_twr: float,
    min_soc_end: float,
    v_cutoff_cell_v: float,
    use_dynamic_rk4: bool = True,
    unit_overrides: dict[str, dict[str, Any]] | None = None,
    current_kit_id: str | None = None,
    current_battery_id: str | None = None,
    current_rotor_config: str | None = None,
) -> list[dict[str, Any]]:
    """Zero-cost exhaustive scan across all voltage-compatible ``(rotor_config, kit, battery)`` combos.

    - Applies coarse dt=0.5 s screening followed by exact dt=0.05 s RK4 confirmation
      matching the formal simulator (R1..R8 including dynamic thrust margin R7 and pack
      peak current R8).
    - Passes through unchanged single-unit overrides (e.g. ``fc.avionicsPowerW``, ``fc.massKg``,
      and unchanged kit/battery overrides) consistent with ``versions.py`` preservation rules.
    """
    candidates: list[dict[str, Any]] = []
    ov_all = unit_overrides or {}

    for kit_id, kit in catalog.kits_by_id.items():
        kit_cells = int(kit["rated_cells"])
        i_max_ref = float(catalog.kit_fits[kit_id]["i_max_ref_a"])
        for bat_id, bat in catalog.batteries_by_id.items():
            if int(bat["cells"]) != kit_cells:
                continue
            bat_pulse_limit = float(bat.get("max_pulse_current_a") or 0.0)
            for n_rotors in ALLOWED_ROTOR_COUNTS:
                rcfg = rotor_config_from_count(n_rotors)

                # Mirror canonical preservation semantics: unchanged units retain their overrides
                cand_ov: dict[str, dict[str, Any]] = {}
                if "fc" in ov_all:
                    cand_ov["fc"] = ov_all["fc"]
                if current_battery_id and bat_id == current_battery_id and "battery" in ov_all:
                    cand_ov["battery"] = ov_all["battery"]
                if current_kit_id and kit_id == current_kit_id:
                    for uname in ("pdb", "escGroup", "motorGroup", "propGroup"):
                        if uname in ov_all:
                            cand_ov[uname] = ov_all[uname]
                    if current_rotor_config and rcfg == current_rotor_config and "airframe" in ov_all:
                        cand_ov["airframe"] = ov_all["airframe"]

                params_u, meta = build_sim_params_for_combo(
                    catalog,
                    kit_id=kit_id,
                    battery_id=bat_id,
                    n_rotors=n_rotors,
                    payload_mass_kg=payload_mass_kg,
                    range_oneway_m=range_oneway_m,
                    cruise_alt_m=cruise_alt_m,
                    target_hover_s=target_hover_s,
                    cruise_speed_mps=cruise_speed_mps,
                    min_soc_end=min_soc_end,
                    v_cutoff_cell_v=v_cutoff_cell_v,
                    forward_power_bound=1,
                    unit_overrides=cand_ov if cand_ov else None,
                )

                esc_cont = float(meta["i_esc_max_a"])
                i_bat_max = float(meta["i_bat_max_a"])
                pdb_burst = float(meta["pdb_burst_current_a"])
                bat_c_limit = float(meta["bat_c_limit_a"])

                # Interface peak-current & tip-clearance hard filters (unified with interface_rules.py)
                i_peak_total = n_rotors * i_max_ref
                if i_max_ref > esc_cont + 1e-9:
                    continue
                if i_peak_total > bat_c_limit + 1e-9:
                    continue
                if i_peak_total > pdb_burst + 1e-9:
                    continue
                if bat_pulse_limit > 0.0 and i_peak_total > bat_pulse_limit + 1e-9:
                    continue
                if meta["tip_clearance_m"] <= 0.0:
                    continue

                static = evaluate_static_baseline(params_u, twr_min=min_twr, dt=1.0)
                if static["twr_static"] < min_twr - 1e-9:
                    continue
                if not static["soc_feasible_ideal"]:
                    continue

                if use_dynamic_rk4:
                    # Stage 1: Coarse dt=0.5 s pre-screen (loose tolerances so sharp peaks are not mis-pruned)
                    coarse_u = simulate_mission_rk4(params_u, dt=0.5, record_trajectory=False)
                    if not coarse_u["mission_completed"]:
                        continue
                    if float(coarse_u["soc_end"]) < min_soc_end - 0.02:
                        continue
                    if float(coarse_u["v_cell_min_v"]) < v_cutoff_cell_v - 0.08:
                        continue
                    if float(coarse_u["i_esc_max_a"]) > esc_cont * 1.15:
                        continue
                    if float(coarse_u["i_pack_max_a"]) > i_bat_max * 1.15:
                        continue
                    if float(coarse_u["dynamic_thrust_ratio"]) < 0.90:
                        continue

                    # Stage 2: Exact dt=0.05 s RK4 confirmation on BOTH nominal bounds (matches formal simulator)
                    dyn_u = simulate_mission_rk4(params_u, dt=0.05, record_trajectory=False)
                    params_l = dict(params_u)
                    params_l["forward_power_bound"] = 0
                    dyn_l = simulate_mission_rk4(params_l, dt=0.05, record_trajectory=False)

                    completed = bool(dyn_u["mission_completed"] and dyn_l["mission_completed"])
                    soc_end = min(float(dyn_u["soc_end"]), float(dyn_l["soc_end"]))
                    v_cell_min = min(float(dyn_u["v_cell_min_v"]), float(dyn_l["v_cell_min_v"]))
                    i_esc_max = max(float(dyn_u["i_esc_max_a"]), float(dyn_l["i_esc_max_a"]))
                    i_pack_max = max(float(dyn_u["i_pack_max_a"]), float(dyn_l["i_pack_max_a"]))
                    dyn_thrust_ratio = min(
                        float(dyn_u["dynamic_thrust_ratio"]),
                        float(dyn_l["dynamic_thrust_ratio"]),
                    )
                    thrust_sat = bool(
                        dyn_u["flags"]["thrust_saturated"] or dyn_l["flags"]["thrust_saturated"]
                    )
                    pack_oc = bool(
                        dyn_u["flags"]["c_rate_exceeded"] or dyn_l["flags"]["c_rate_exceeded"]
                    )
                    twr_val = float(dyn_u["twr_static"])
                    feasible = (
                        completed
                        and twr_val >= min_twr
                        and soc_end >= min_soc_end
                        and v_cell_min >= v_cutoff_cell_v
                        and i_esc_max <= esc_cont
                        and meta["tip_clearance_m"] > 0.0
                        and dyn_thrust_ratio >= 1.0
                        and (not thrust_sat)
                        and i_pack_max <= i_bat_max
                        and (not pack_oc)
                    )
                    if not feasible:
                        continue
                    candidates.append({
                        **meta,
                        "twr_static": round(twr_val, 3),
                        "dynamic_thrust_ratio_worst": round(dyn_thrust_ratio, 4),
                        "soc_end_worst": round(soc_end, 4),
                        "v_cell_min_worst_v": round(v_cell_min, 4),
                        "i_esc_max_worst_a": round(i_esc_max, 3),
                        "i_pack_max_worst_a": round(i_pack_max, 3),
                        "mission_completed": completed,
                        "tier_rank": int(kit.get("tier_rank", 1)),
                    })
                else:
                    if (
                        static["soc_end"] >= min_soc_end
                        and static["i_esc_max_a"] <= esc_cont
                        and static["i_pack_max_a"] <= i_bat_max
                    ):
                        candidates.append({
                            **meta,
                            "twr_static": static["twr_static"],
                            "dynamic_thrust_ratio_worst": static["twr_static"],
                            "soc_end_worst": static["soc_end"],
                            "v_cell_min_worst_v": 3.7,
                            "i_esc_max_worst_a": static["i_esc_max_a"],
                            "i_pack_max_worst_a": static["i_pack_max_a"],
                            "mission_completed": True,
                            "tier_rank": int(kit.get("tier_rank", 1)),
                        })

    # Deterministic ranking: lightest total mass first, then lower tier_rank, then fewer rotors
    candidates.sort(key=lambda c: (c["m_total_kg"], c["tier_rank"], c["n_rotors"], c["kit_id"], c["battery_id"]))
    return candidates


def scan_full_speed_feasible_space(
    catalog: LoadedCatalog,
    *,
    payload_mass_kg: float,
    range_oneway_m: float,
    cruise_alt_m: float,
    target_hover_s: float,
    min_twr: float,
    min_soc_end: float,
    v_cutoff_cell_v: float,
    speed_grid: Sequence[float] = FULL_SPEED_GRID_MPS,
    use_dynamic_rk4: bool = True,
    unit_overrides: dict[str, dict[str, Any]] | None = None,
    current_kit_id: str | None = None,
    current_battery_id: str | None = None,
    current_rotor_config: str | None = None,
    extra_constraint_fn: Callable[[dict[str, Any]], bool] | None = None,
) -> list[dict[str, Any]]:
    """Zero-cost exhaustive scan across all voltage-compatible ``(rotor_config, kit, battery) x speed_grid``.

    - Frozen default speed grid is ``FULL_SPEED_GRID_MPS`` (2..18 m/s, step 1 m/s).
    - Ranking rule: lightest takeoff mass first, then highest worst-case landing SOC margin,
      then lower ``tier_rank``, fewer rotors, and deterministic ID order; top entry marked
      ``grid_optimal=True``.
    """
    speeds = tuple(float(v) for v in speed_grid)
    if not speeds:
        return []
    candidates: list[dict[str, Any]] = []
    ov_all = unit_overrides or {}

    for kit_id, kit in catalog.kits_by_id.items():
        kit_cells = int(kit["rated_cells"])
        i_max_ref = float(catalog.kit_fits[kit_id]["i_max_ref_a"])
        for bat_id, bat in catalog.batteries_by_id.items():
            if int(bat["cells"]) != kit_cells:
                continue
            bat_pulse_limit = float(bat.get("max_pulse_current_a") or 0.0)
            for n_rotors in ALLOWED_ROTOR_COUNTS:
                rcfg = rotor_config_from_count(n_rotors)

                cand_ov: dict[str, dict[str, Any]] = {}
                if "fc" in ov_all:
                    cand_ov["fc"] = ov_all["fc"]
                if current_battery_id and bat_id == current_battery_id and "battery" in ov_all:
                    cand_ov["battery"] = ov_all["battery"]
                if current_kit_id and kit_id == current_kit_id:
                    for uname in ("pdb", "escGroup", "motorGroup", "propGroup"):
                        if uname in ov_all:
                            cand_ov[uname] = ov_all[uname]
                    if current_rotor_config and rcfg == current_rotor_config and "airframe" in ov_all:
                        cand_ov["airframe"] = ov_all["airframe"]

                # Speed-independent hardware & static TWR screening once per hardware combo
                base_params, meta = build_sim_params_for_combo(
                    catalog,
                    kit_id=kit_id,
                    battery_id=bat_id,
                    n_rotors=n_rotors,
                    payload_mass_kg=payload_mass_kg,
                    range_oneway_m=range_oneway_m,
                    cruise_alt_m=cruise_alt_m,
                    target_hover_s=target_hover_s,
                    cruise_speed_mps=speeds[0],
                    min_soc_end=min_soc_end,
                    v_cutoff_cell_v=v_cutoff_cell_v,
                    forward_power_bound=1,
                    unit_overrides=cand_ov if cand_ov else None,
                )

                esc_cont = float(meta["i_esc_max_a"])
                i_bat_max = float(meta["i_bat_max_a"])
                pdb_burst = float(meta["pdb_burst_current_a"])
                bat_c_limit = float(meta["bat_c_limit_a"])

                i_peak_total = n_rotors * i_max_ref
                if i_max_ref > esc_cont + 1e-9:
                    continue
                if i_peak_total > bat_c_limit + 1e-9:
                    continue
                if i_peak_total > pdb_burst + 1e-9:
                    continue
                if bat_pulse_limit > 0.0 and i_peak_total > bat_pulse_limit + 1e-9:
                    continue
                if meta["tip_clearance_m"] <= 0.0:
                    continue

                twr_static_hw = (n_rotors * float(base_params["t_max_ref_n"])) / max(
                    float(base_params["m_total"]) * float(base_params["g"]),
                    1e-9,
                )
                if twr_static_hw < min_twr - 1e-9:
                    continue

                for v_speed in speeds:
                    params_u = dict(base_params)
                    params_u["v_cruise"] = float(v_speed)
                    params_u["forward_power_bound"] = 1

                    static = evaluate_static_baseline(params_u, twr_min=min_twr, dt=1.0)
                    if not static["soc_feasible_ideal"]:
                        continue

                    if use_dynamic_rk4:
                        coarse_u = simulate_mission_rk4(params_u, dt=0.5, record_trajectory=False)
                        if not coarse_u["mission_completed"]:
                            continue
                        if float(coarse_u["soc_end"]) < min_soc_end - 0.02:
                            continue
                        if float(coarse_u["v_cell_min_v"]) < v_cutoff_cell_v - 0.08:
                            continue
                        if float(coarse_u["i_esc_max_a"]) > esc_cont * 1.15:
                            continue
                        if float(coarse_u["i_pack_max_a"]) > i_bat_max * 1.15:
                            continue
                        if float(coarse_u["dynamic_thrust_ratio"]) < 0.90:
                            continue

                        dyn_u = simulate_mission_rk4(params_u, dt=0.05, record_trajectory=False)
                        params_l = dict(params_u)
                        params_l["forward_power_bound"] = 0
                        dyn_l = simulate_mission_rk4(params_l, dt=0.05, record_trajectory=False)

                        completed = bool(dyn_u["mission_completed"] and dyn_l["mission_completed"])
                        soc_end = min(float(dyn_u["soc_end"]), float(dyn_l["soc_end"]))
                        v_cell_min = min(float(dyn_u["v_cell_min_v"]), float(dyn_l["v_cell_min_v"]))
                        i_esc_max = max(float(dyn_u["i_esc_max_a"]), float(dyn_l["i_esc_max_a"]))
                        i_pack_max = max(float(dyn_u["i_pack_max_a"]), float(dyn_l["i_pack_max_a"]))
                        dyn_thrust_ratio = min(
                            float(dyn_u["dynamic_thrust_ratio"]),
                            float(dyn_l["dynamic_thrust_ratio"]),
                        )
                        thrust_sat = bool(
                            dyn_u["flags"]["thrust_saturated"] or dyn_l["flags"]["thrust_saturated"]
                        )
                        pack_oc = bool(
                            dyn_u["flags"]["c_rate_exceeded"] or dyn_l["flags"]["c_rate_exceeded"]
                        )
                        twr_val = float(dyn_u["twr_static"])
                        feasible = (
                            completed
                            and twr_val >= min_twr
                            and soc_end >= min_soc_end
                            and v_cell_min >= v_cutoff_cell_v
                            and i_esc_max <= esc_cont
                            and meta["tip_clearance_m"] > 0.0
                            and dyn_thrust_ratio >= 1.0
                            and (not thrust_sat)
                            and i_pack_max <= i_bat_max
                            and (not pack_oc)
                        )
                        if not feasible:
                            continue
                        entry = {
                            **meta,
                            "cruise_speed_mps": round(float(v_speed), 3),
                            "twr_static": round(twr_val, 3),
                            "dynamic_thrust_ratio_worst": round(dyn_thrust_ratio, 4),
                            "soc_end_worst": round(soc_end, 4),
                            "v_cell_min_worst_v": round(v_cell_min, 4),
                            "i_esc_max_worst_a": round(i_esc_max, 3),
                            "i_pack_max_worst_a": round(i_pack_max, 3),
                            "mission_completed": completed,
                            "tier_rank": int(kit.get("tier_rank", 1)),
                            "grid_optimal": False,
                        }
                    else:
                        if not (
                            static["soc_end"] >= min_soc_end
                            and static["i_esc_max_a"] <= esc_cont
                            and static["i_pack_max_a"] <= i_bat_max
                        ):
                            continue
                        entry = {
                            **meta,
                            "cruise_speed_mps": round(float(v_speed), 3),
                            "twr_static": static["twr_static"],
                            "dynamic_thrust_ratio_worst": static["twr_static"],
                            "soc_end_worst": static["soc_end"],
                            "v_cell_min_worst_v": 3.7,
                            "i_esc_max_worst_a": static["i_esc_max_a"],
                            "i_pack_max_worst_a": static["i_pack_max_a"],
                            "mission_completed": True,
                            "tier_rank": int(kit.get("tier_rank", 1)),
                            "grid_optimal": False,
                        }

                    if extra_constraint_fn is not None and not extra_constraint_fn(entry):
                        continue
                    candidates.append(entry)

    candidates.sort(
        key=lambda c: (
            c["m_total_kg"],
            -c["soc_end_worst"],
            c["tier_rank"],
            c["n_rotors"],
            c["kit_id"],
            c["battery_id"],
            c["cruise_speed_mps"],
        )
    )
    if candidates:
        candidates[0]["grid_optimal"] = True
    return candidates


def prove_task_infeasible_across_catalog(
    catalog: LoadedCatalog,
    *,
    payload_mass_kg: float,
    range_oneway_m: float,
    cruise_alt_m: float,
    target_hover_s: float,
    min_twr: float,
    min_soc_end: float,
    v_cutoff_cell_v: float,
    fixed_cruise_speed_mps: float | None = None,
    speed_grid: Sequence[float] = FULL_SPEED_GRID_MPS,
    unit_overrides: dict[str, dict[str, Any]] | None = None,
    current_kit_id: str | None = None,
    current_battery_id: str | None = None,
    current_rotor_config: str | None = None,
    stop_on_first_feasible: bool = False,
) -> dict[str, Any]:
    """Prove whether a mission has zero feasible designs across all catalog hardware x speed grid.

    When ``fixed_cruise_speed_mps`` is provided, checks only that required speed; otherwise
    exhaustively checks the frozen ``FULL_SPEED_GRID_MPS`` (2..18 m/s, step 1 m/s).
    """
    speeds = (
        (round(float(fixed_cruise_speed_mps), 3),)
        if fixed_cruise_speed_mps is not None
        else tuple(float(v) for v in speed_grid)
    )
    ov_all = unit_overrides or {}
    hw_combos = 0
    points_checked = 0
    rej = {
        "interface_or_geometry": 0,
        "static_twr": 0,
        "static_energy": 0,
        "dynamic_rk4_r1_r8": 0,
    }
    max_twr_seen = 0.0
    max_soc_seen: float | None = None
    feasible_hits: list[dict[str, Any]] = []
    early_found = False

    for kit_id, kit in catalog.kits_by_id.items():
        if early_found:
            break
        kit_cells = int(kit["rated_cells"])
        i_max_ref = float(catalog.kit_fits[kit_id]["i_max_ref_a"])
        for bat_id, bat in catalog.batteries_by_id.items():
            if early_found:
                break
            if int(bat["cells"]) != kit_cells:
                continue
            bat_pulse_limit = float(bat.get("max_pulse_current_a") or 0.0)
            for n_rotors in ALLOWED_ROTOR_COUNTS:
                hw_combos += 1
                rcfg = rotor_config_from_count(n_rotors)

                cand_ov: dict[str, dict[str, Any]] = {}
                if "fc" in ov_all:
                    cand_ov["fc"] = ov_all["fc"]
                if current_battery_id and bat_id == current_battery_id and "battery" in ov_all:
                    cand_ov["battery"] = ov_all["battery"]
                if current_kit_id and kit_id == current_kit_id:
                    for uname in ("pdb", "escGroup", "motorGroup", "propGroup"):
                        if uname in ov_all:
                            cand_ov[uname] = ov_all[uname]
                    if current_rotor_config and rcfg == current_rotor_config and "airframe" in ov_all:
                        cand_ov["airframe"] = ov_all["airframe"]

                base_params, meta = build_sim_params_for_combo(
                    catalog,
                    kit_id=kit_id,
                    battery_id=bat_id,
                    n_rotors=n_rotors,
                    payload_mass_kg=payload_mass_kg,
                    range_oneway_m=range_oneway_m,
                    cruise_alt_m=cruise_alt_m,
                    target_hover_s=target_hover_s,
                    cruise_speed_mps=speeds[0],
                    min_soc_end=min_soc_end,
                    v_cutoff_cell_v=v_cutoff_cell_v,
                    forward_power_bound=1,
                    unit_overrides=cand_ov if cand_ov else None,
                )
                esc_cont = float(meta["i_esc_max_a"])
                i_bat_max = float(meta["i_bat_max_a"])
                pdb_burst = float(meta["pdb_burst_current_a"])
                bat_c_limit = float(meta["bat_c_limit_a"])

                i_peak_total = n_rotors * i_max_ref
                iface_bad = (
                    i_max_ref > esc_cont + 1e-9
                    or i_peak_total > bat_c_limit + 1e-9
                    or i_peak_total > pdb_burst + 1e-9
                    or (bat_pulse_limit > 0.0 and i_peak_total > bat_pulse_limit + 1e-9)
                    or meta["tip_clearance_m"] <= 0.0
                )
                if iface_bad:
                    points_checked += len(speeds)
                    rej["interface_or_geometry"] += len(speeds)
                    continue

                twr_static_hw = (n_rotors * float(base_params["t_max_ref_n"])) / max(
                    float(base_params["m_total"]) * float(base_params["g"]),
                    1e-9,
                )
                max_twr_seen = max(max_twr_seen, twr_static_hw)
                if twr_static_hw < min_twr - 1e-9:
                    points_checked += len(speeds)
                    rej["static_twr"] += len(speeds)
                    continue

                for v_speed in speeds:
                    points_checked += 1
                    params_u = dict(base_params)
                    params_u["v_cruise"] = float(v_speed)
                    params_u["forward_power_bound"] = 1

                    static = evaluate_static_baseline(params_u, twr_min=min_twr, dt=1.0)
                    if not static["soc_feasible_ideal"]:
                        rej["static_energy"] += 1
                        continue

                    coarse_u = simulate_mission_rk4(params_u, dt=0.5, record_trajectory=False)
                    if (
                        not coarse_u["mission_completed"]
                        or float(coarse_u["soc_end"]) < min_soc_end - 0.02
                        or float(coarse_u["v_cell_min_v"]) < v_cutoff_cell_v - 0.08
                        or float(coarse_u["i_esc_max_a"]) > esc_cont * 1.15
                        or float(coarse_u["i_pack_max_a"]) > i_bat_max * 1.15
                        or float(coarse_u["dynamic_thrust_ratio"]) < 0.90
                    ):
                        if coarse_u["mission_completed"]:
                            csoc = float(coarse_u["soc_end"])
                            max_soc_seen = csoc if max_soc_seen is None else max(max_soc_seen, csoc)
                        rej["dynamic_rk4_r1_r8"] += 1
                        continue

                    dyn_u = simulate_mission_rk4(params_u, dt=0.05, record_trajectory=False)
                    params_l = dict(params_u)
                    params_l["forward_power_bound"] = 0
                    dyn_l = simulate_mission_rk4(params_l, dt=0.05, record_trajectory=False)

                    completed = bool(dyn_u["mission_completed"] and dyn_l["mission_completed"])
                    soc_end = min(float(dyn_u["soc_end"]), float(dyn_l["soc_end"]))
                    v_cell_min = min(float(dyn_u["v_cell_min_v"]), float(dyn_l["v_cell_min_v"]))
                    i_esc_max = max(float(dyn_u["i_esc_max_a"]), float(dyn_l["i_esc_max_a"]))
                    i_pack_max = max(float(dyn_u["i_pack_max_a"]), float(dyn_l["i_pack_max_a"]))
                    dyn_thrust_ratio = min(
                        float(dyn_u["dynamic_thrust_ratio"]),
                        float(dyn_l["dynamic_thrust_ratio"]),
                    )
                    thrust_sat = bool(
                        dyn_u["flags"]["thrust_saturated"] or dyn_l["flags"]["thrust_saturated"]
                    )
                    pack_oc = bool(
                        dyn_u["flags"]["c_rate_exceeded"] or dyn_l["flags"]["c_rate_exceeded"]
                    )
                    twr_val = float(dyn_u["twr_static"])
                    if completed:
                        max_soc_seen = soc_end if max_soc_seen is None else max(max_soc_seen, soc_end)

                    feasible = (
                        completed
                        and twr_val >= min_twr
                        and soc_end >= min_soc_end
                        and v_cell_min >= v_cutoff_cell_v
                        and i_esc_max <= esc_cont
                        and meta["tip_clearance_m"] > 0.0
                        and dyn_thrust_ratio >= 1.0
                        and (not thrust_sat)
                        and i_pack_max <= i_bat_max
                        and (not pack_oc)
                    )
                    if not feasible:
                        rej["dynamic_rk4_r1_r8"] += 1
                        continue

                    feasible_hits.append({
                        **meta,
                        "cruise_speed_mps": round(float(v_speed), 3),
                        "twr_static": round(twr_val, 3),
                        "dynamic_thrust_ratio_worst": round(dyn_thrust_ratio, 4),
                        "soc_end_worst": round(soc_end, 4),
                        "v_cell_min_worst_v": round(v_cell_min, 4),
                        "i_esc_max_worst_a": round(i_esc_max, 3),
                        "i_pack_max_worst_a": round(i_pack_max, 3),
                        "mission_completed": True,
                        "tier_rank": int(kit.get("tier_rank", 1)),
                    })
                    if stop_on_first_feasible:
                        early_found = True
                        break

    feasible_hits.sort(
        key=lambda c: (
            c["m_total_kg"],
            -c["soc_end_worst"],
            c["tier_rank"],
            c["n_rotors"],
            c["kit_id"],
            c["battery_id"],
            c["cruise_speed_mps"],
        )
    )
    infeasible = len(feasible_hits) == 0
    speed_desc = (
        f"固定巡航速 {speeds[0]:.1f} m/s"
        if fixed_cruise_speed_mps is not None
        else f"全速域 {speeds[0]:.0f}..{speeds[-1]:.0f} m/s（共 {len(speeds)} 点）"
    )
    if infeasible:
        summary = (
            f"全菜单物理不可行证明完成：穷举全部 {hw_combos} 组兼容硬件 × {speed_desc}（共 {points_checked} 点），"
            f"0 组满足 R1-R8（最高可达静态推重比 {max_twr_seen:.3f} vs 红线 {min_twr:.2f}）。"
        )
    else:
        summary = (
            f"目录存在可行设计（已核实 {hw_combos} 组硬件 / {points_checked} 个网格点，检出 {len(feasible_hits)} 组可行解）。"
        )
    return {
        "infeasible": infeasible,
        "hardware_combos_checked": hw_combos,
        "speeds_checked": list(speeds),
        "total_grid_points_checked": points_checked,
        "feasible_count": len(feasible_hits),
        "best_candidate": feasible_hits[0] if feasible_hits else None,
        "rejection_breakdown": rej,
        "best_near_miss": {
            "max_twr_static_achievable": round(max_twr_seen, 4),
            "max_soc_end_achievable": round(max_soc_seen, 4) if max_soc_seen is not None else None,
        },
        "summary": summary,
    }


__all__ = [
    "ALLOWED_ROTOR_COUNTS",
    "CATALOG_PATH",
    "CatalogValidationError",
    "FULL_SPEED_GRID_MPS",
    "LoadedCatalog",
    "ROTOR_CONFIG_MAP",
    "adjacent_rotor_chord_m",
    "build_sim_params_for_combo",
    "compute_canonical_sha256",
    "compute_parametric_airframe_l0",
    "compute_tip_clearance_m",
    "load_catalog",
    "prove_task_infeasible_across_catalog",
    "recommend_wheelbase_m",
    "rotor_config_from_count",
    "rotor_count_from_config",
    "scan_discrete_feasible_space",
    "scan_full_speed_feasible_space",
    "validate_catalog_data",
]
