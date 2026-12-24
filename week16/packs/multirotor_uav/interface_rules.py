"""Unified multirotor cross-unit interface rules shared by BOTH ``preflight`` AND ``EIDS-03``.

Rules (single source of truth):
- ``EIDS-03-VOLT``: Battery cell count vs ESC [cellsMin, cellsMax], PDB [cellsMin, cellsMax],
  and Motor ratedCells (ERROR on mismatch).
- ``EIDS-03-CURR``: Full-throttle peak current check (ERROR) on ESC continuous rating, Battery
  ``capacityAh * contCRate`` (plus optional BMS pulse limit), and PDB burst rating; hover
  continuous current checked strictly as margin WARN against PDB/BMS/ESC continuous ratings
  so overweight missions are never misclassified as ``BLOCKED_INTERFACE``.
- ``EIDS-03-TIP``: Adjacent propeller tip clearance for symmetric X4/X6 (<=0 ERROR; <20mm WARN).
- ``EIDS-03-CONSIST``: ``@Equivalent(count)`` consistency across escGroup/motorGroup/propGroup
  (must all match and be in {4, 6}).
- ``EIDS-03-REQSYNC``: R3 ``vCellMin`` constraint threshold synced with ``battery.vCutoffCellV``,
  and R4 ``iEscMax`` constraint threshold synced with ``escGroup.contCurrentMaxA``.
- ``EIDS-03-SENS``: Optional CdA +20% upper-bound sensitivity boundary warning when nominal
  passes but ``cda_plus20`` trips a redline.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import math
import re
from typing import Any

from mbse_core.eids.model import EidsValidationFinding, EidsView

from .catalog import ALLOWED_ROTOR_COUNTS, compute_tip_clearance_m

_REQ_NUM_RE = re.compile(r"([<>]=?)\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))")


@dataclass(frozen=True)
class InterfaceRuleFinding:
    rule_id: str
    severity: str  # "ERROR" | "WARN"
    target: str
    message: str
    detail: str = ""

    def to_eids_finding(self) -> EidsValidationFinding:
        return EidsValidationFinding(
            rule_id=self.rule_id,
            severity=self.severity,
            target=self.target,
            message=self.message,
            detail=self.detail,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _extract_threshold_from_constraint(expr: str) -> float | None:
    m = _REQ_NUM_RE.search(str(expr or ""))
    if not m:
        return None
    try:
        return float(m.group(2))
    except ValueError:
        return None


def evaluate_multirotor_interface_rules(
    *,
    n_rotors: int,
    equiv_counts: dict[str, int] | None = None,
    battery_cells: int,
    battery_capacity_ah: float,
    battery_cont_c_rate: float,
    battery_chemistry: str = "LiPo",
    battery_max_cont_a: float | None = None,
    battery_max_pulse_a: float | None = None,
    battery_v_cutoff_cell_v: float | None = None,
    motor_rated_cells: int,
    i_max_ref_a: float,
    esc_cont_current_a: float,
    esc_cells_min: int,
    esc_cells_max: int,
    pdb_cont_current_a: float,
    pdb_burst_current_a: float,
    pdb_cells_min: int,
    pdb_cells_max: int,
    wheelbase_m: float,
    prop_diameter_m: float,
    hover_total_current_a: float | None = None,
    hover_esc_current_a: float | None = None,
    r3_threshold_v: float | None = None,
    r4_threshold_a: float | None = None,
    cda_plus20_sensitive: bool = False,
) -> list[InterfaceRuleFinding]:
    """Run all unified UAV interface rules and return typed findings."""
    findings: list[InterfaceRuleFinding] = []

    # 1. EIDS-03-CONSIST: Equivalent rotor count consistency
    if equiv_counts:
        counts = set(equiv_counts.values())
        if len(counts) > 1 or any(c not in ALLOWED_ROTOR_COUNTS for c in counts):
            findings.append(
                InterfaceRuleFinding(
                    rule_id="EIDS-03-CONSIST",
                    severity="ERROR",
                    target="Vehicle.equivalent_groups",
                    message=(
                        f"对称动力组 @Equivalent(count) 不一致或非法：{equiv_counts} "
                        f"（要求 escGroup/motorGroup/propGroup 同为 4 或 6）。"
                    ),
                    detail=str(equiv_counts),
                )
            )
    if int(n_rotors) not in ALLOWED_ROTOR_COUNTS:
        findings.append(
            InterfaceRuleFinding(
                rule_id="EIDS-03-CONSIST",
                severity="ERROR",
                target="Vehicle.n_rotors",
                message=f"旋翼数量 n_rotors={n_rotors} 不在受控范围 {ALLOWED_ROTOR_COUNTS} 内。",
            )
        )

    # 2. EIDS-03-VOLT: Chemistry & voltage window matching
    if str(battery_chemistry or "").strip() != "LiPo":
        findings.append(
            InterfaceRuleFinding(
                rule_id="EIDS-03-VOLT",
                severity="ERROR",
                target="battery.chemistry",
                message=f"电池化学体系 {battery_chemistry!r} 不受支持，仅接受 LiPo 以匹配冻结 OCV 曲线。",
            )
        )
    if int(battery_cells) != int(motor_rated_cells):
        findings.append(
            InterfaceRuleFinding(
                rule_id="EIDS-03-VOLT",
                severity="ERROR",
                target="IF5:battery->motorGroup",
                message=(
                    f"电压窗口冲突：电池为 {battery_cells}S，与电机/动力曲线额定电压 {motor_rated_cells}S 不匹配。"
                ),
                detail=f"battery_cells={battery_cells}, motor_rated_cells={motor_rated_cells}",
            )
        )
    if not (int(esc_cells_min) <= int(battery_cells) <= int(esc_cells_max)):
        findings.append(
            InterfaceRuleFinding(
                rule_id="EIDS-03-VOLT",
                severity="ERROR",
                target="IF2:pdb->escGroup",
                message=(
                    f"电压窗口冲突：电池为 {battery_cells}S，超出电调允许范围 [{esc_cells_min}S, {esc_cells_max}S]。"
                ),
                detail=f"battery_cells={battery_cells}, esc_range=[{esc_cells_min},{esc_cells_max}]",
            )
        )
    if not (int(pdb_cells_min) <= int(battery_cells) <= int(pdb_cells_max)):
        findings.append(
            InterfaceRuleFinding(
                rule_id="EIDS-03-VOLT",
                severity="ERROR",
                target="IF1:battery->pdb",
                message=(
                    f"电压窗口冲突：电池为 {battery_cells}S，超出分电板 PDB 允许范围 [{pdb_cells_min}S, {pdb_cells_max}S]。"
                ),
                detail=f"battery_cells={battery_cells}, pdb_range=[{pdb_cells_min},{pdb_cells_max}]",
            )
        )

    # 3. EIDS-03-CURR: Full-throttle peak current & continuous hover current margin
    n = max(int(n_rotors), 1)
    i_peak_motor = float(i_max_ref_a)
    i_peak_total = n * i_peak_motor
    bat_c_limit = float(battery_capacity_ah) * float(battery_cont_c_rate)

    if i_peak_motor > float(esc_cont_current_a) + 1e-9:
        findings.append(
            InterfaceRuleFinding(
                rule_id="EIDS-03-CURR",
                severity="ERROR",
                target="IF5:escGroup->motorGroup",
                message=(
                    f"单路电调电流不足：电机满油参考电流 {i_peak_motor:.2f} A 超过电调持续额定 "
                    f"{esc_cont_current_a:.2f} A。"
                ),
                detail=f"i_max_ref_a={i_peak_motor:.3f}, esc_cont_a={esc_cont_current_a:.3f}",
            )
        )
    if i_peak_total > bat_c_limit + 1e-9:
        findings.append(
            InterfaceRuleFinding(
                rule_id="EIDS-03-CURR",
                severity="ERROR",
                target="IF1:battery->pdb",
                message=(
                    f"电池持续放电能力不足：{n} 轴满油峰值总电流 {i_peak_total:.2f} A 超过电池额定 "
                    f"capacityAh*contCRate = {bat_c_limit:.2f} A。"
                ),
                detail=f"i_peak_total={i_peak_total:.3f}, bat_c_limit={bat_c_limit:.3f}",
            )
        )
    if battery_max_pulse_a is not None and battery_max_pulse_a > 0.0 and i_peak_total > float(battery_max_pulse_a) + 1e-9:
        findings.append(
            InterfaceRuleFinding(
                rule_id="EIDS-03-CURR",
                severity="ERROR",
                target="IF1:battery->pdb",
                message=(
                    f"电池接插件/BMS 脉冲电流超限：{n} 轴满油峰值 {i_peak_total:.2f} A 超过 "
                    f"{battery_max_pulse_a:.2f} A。"
                ),
            )
        )
    if i_peak_total > float(pdb_burst_current_a) + 1e-9:
        findings.append(
            InterfaceRuleFinding(
                rule_id="EIDS-03-CURR",
                severity="ERROR",
                target="IF2:pdb->escGroup",
                message=(
                    f"分电板峰值通流不足：{n} 轴满油峰值总电流 {i_peak_total:.2f} A 超过 PDB 峰值额定 "
                    f"{pdb_burst_current_a:.2f} A。"
                ),
                detail=f"i_peak_total={i_peak_total:.3f}, pdb_burst_a={pdb_burst_current_a:.3f}",
            )
        )

    if hover_total_current_a is not None:
        if hover_total_current_a > float(pdb_cont_current_a) + 1e-9:
            findings.append(
                InterfaceRuleFinding(
                    rule_id="EIDS-03-CURR",
                    severity="WARN",
                    target="pdb.contCurrentMaxA",
                    message=(
                        f"分电板持续电流余量超限：悬停母线电流 {hover_total_current_a:.2f} A 超过 PDB 持续额定 "
                        f"{pdb_cont_current_a:.2f} A（持续过载风险，请核对载荷与动态仿真）。"
                    ),
                )
            )
        elif hover_total_current_a > 0.80 * float(pdb_cont_current_a):
            findings.append(
                InterfaceRuleFinding(
                    rule_id="EIDS-03-CURR",
                    severity="WARN",
                    target="pdb.contCurrentMaxA",
                    message=(
                        f"分电板持续余量偏紧：悬停电流 {hover_total_current_a:.2f} A 超过 PDB 持续额定 "
                        f"{pdb_cont_current_a:.2f} A 的 80%。"
                    ),
                )
            )
        if battery_max_cont_a is not None and battery_max_cont_a > 0.0:
            if hover_total_current_a > float(battery_max_cont_a) + 1e-9:
                findings.append(
                    InterfaceRuleFinding(
                        rule_id="EIDS-03-CURR",
                        severity="WARN",
                        target="battery.maxContCurrentA",
                        message=(
                            f"电池 BMS/接插件持续电流余量超限：悬停母线电流 {hover_total_current_a:.2f} A 超过 "
                            f"{battery_max_cont_a:.2f} A（持续过载风险，请核对载荷与动态仿真）。"
                        ),
                    )
                )
            elif hover_total_current_a > 0.80 * float(battery_max_cont_a):
                findings.append(
                    InterfaceRuleFinding(
                        rule_id="EIDS-03-CURR",
                        severity="WARN",
                        target="battery.maxContCurrentA",
                        message=(
                            f"电池持续电流余量偏紧：悬停电流 {hover_total_current_a:.2f} A 超过电池持续额定 "
                            f"{battery_max_cont_a:.2f} A 的 80%。"
                        ),
                    )
                )
        if hover_total_current_a > 0.80 * bat_c_limit:
            findings.append(
                InterfaceRuleFinding(
                    rule_id="EIDS-03-CURR",
                    severity="WARN",
                    target="battery.contCRate",
                    message=(
                        f"电池倍率余量偏紧：悬停电流 {hover_total_current_a:.2f} A 超过额定放电能力的 80%。"
                    ),
                )
            )

    if hover_esc_current_a is not None and hover_esc_current_a > 0.80 * float(esc_cont_current_a):
        findings.append(
            InterfaceRuleFinding(
                rule_id="EIDS-03-CURR",
                severity="WARN",
                target="escGroup.contCurrentMaxA",
                message=(
                    f"单路电调悬停电流余量偏紧：{hover_esc_current_a:.2f} A 超过电调持续额定 "
                    f"{esc_cont_current_a:.2f} A 的 80%。"
                ),
            )
        )

    # 4. EIDS-03-TIP: Adjacent propeller tip clearance
    if int(n_rotors) in ALLOWED_ROTOR_COUNTS:
        tip_clear = compute_tip_clearance_m(wheelbase_m, prop_diameter_m, int(n_rotors))
        if tip_clear <= 0.0:
            findings.append(
                InterfaceRuleFinding(
                    rule_id="EIDS-03-TIP",
                    severity="ERROR",
                    target="IF7:propGroup->airframe",
                    message=(
                        f"桨叶几何干涉：{n_rotors} 旋翼轴距 {wheelbase_m:.3f} m 配桨径 {prop_diameter_m:.3f} m，"
                        f"相邻桨尖间隙 {tip_clear*1000:.1f} mm <= 0 mm。"
                    ),
                    detail=f"tip_clearance_m={tip_clear:.5f}",
                )
            )
        elif tip_clear < 0.020:
            findings.append(
                InterfaceRuleFinding(
                    rule_id="EIDS-03-TIP",
                    severity="WARN",
                    target="IF7:propGroup->airframe",
                    message=(
                        f"桨尖安全间隙偏小：{tip_clear*1000:.1f} mm < 20 mm 工程推荐值（存在气动干扰风险）。"
                    ),
                    detail=f"tip_clearance_m={tip_clear:.5f}",
                )
            )

    # 5. EIDS-03-REQSYNC: R3 & R4 requirement thresholds synced with unit attributes
    if r3_threshold_v is not None and battery_v_cutoff_cell_v is not None:
        if not math.isclose(float(r3_threshold_v), float(battery_v_cutoff_cell_v), rel_tol=1e-6, abs_tol=1e-4):
            findings.append(
                InterfaceRuleFinding(
                    rule_id="EIDS-03-REQSYNC",
                    severity="ERROR",
                    target="R3:MinCellVoltageReq",
                    message=(
                        f"需求与单机阈值失步：R3 约束阈值 {r3_threshold_v:.3f} V/cell 与 "
                        f"battery.vCutoffCellV={battery_v_cutoff_cell_v:.3f} V/cell 不一致。"
                    ),
                )
            )
    if r4_threshold_a is not None:
        if not math.isclose(float(r4_threshold_a), float(esc_cont_current_a), rel_tol=1e-6, abs_tol=1e-3):
            findings.append(
                InterfaceRuleFinding(
                    rule_id="EIDS-03-REQSYNC",
                    severity="ERROR",
                    target="R4:MaxEscCurrentReq",
                    message=(
                        f"需求与单机阈值失步：R4 约束阈值 {r4_threshold_a:.2f} A 与 "
                        f"escGroup.contCurrentMaxA={esc_cont_current_a:.2f} A 不一致。"
                    ),
                )
            )

    # 6. EIDS-03-SENS: CdA +20% sensitivity boundary warning
    if cda_plus20_sensitive:
        findings.append(
            InterfaceRuleFinding(
                rule_id="EIDS-03-SENS",
                severity="WARN",
                target="airframe.cdAreaM2",
                message="阻力敏感性踩线：标称工况 PASS，但 CdA +20% 扰动工况触发红线 FAIL，建议留足续航/压降裕度。",
            )
        )

    return findings


def evaluate_eids_view_interface_rules(view: EidsView) -> list[EidsValidationFinding]:
    """Adapter executing the shared ``evaluate_multirotor_interface_rules`` directly on ``EidsView``."""
    val_map: dict[tuple[str, str], Any] = {(v.unit_id, v.field_key): v.raw_value for v in view.values}
    units_by_id = {u.unit_id: u for u in view.units}

    def _f(uid: str, key: str, default: float = 0.0) -> float:
        raw = val_map.get((uid, key))
        if raw is None or isinstance(raw, bool):
            return default
        try:
            return float(raw)
        except (TypeError, ValueError):
            return default

    def _i(uid: str, key: str, default: int = 0) -> int:
        raw = val_map.get((uid, key))
        if raw is None or isinstance(raw, bool):
            return default
        try:
            return int(round(float(raw)))
        except (TypeError, ValueError):
            return default

    def _s(uid: str, key: str, default: str = "") -> str:
        raw = val_map.get((uid, key))
        return str(raw) if raw is not None else default

    equiv_counts: dict[str, int] = {}
    for uname in ("escGroup", "motorGroup", "propGroup"):
        if uname in units_by_id:
            equiv_counts[uname] = int(units_by_id[uname].equivalent_count)
    n_rotors = equiv_counts.get("motorGroup", 4)

    # Estimate hover continuous current directly from EidsView canonical scalars
    m_payload = _f("pkg:Mission", "payloadMassKg", 0.0)
    m_frame = _f("airframe", "dryMassKg", 0.0)
    m_bat = _f("battery", "massKg", 0.0)
    m_pdb = _f("pdb", "massKg", 0.0)
    m_fc = _f("fc", "massKg", 0.0)
    m_esc = _f("escGroup", "massKg", 0.0)
    m_mot = _f("motorGroup", "massKg", 0.0)
    m_prop = _f("propGroup", "massKg", 0.0)
    m_total = m_payload + m_frame + m_bat + m_pdb + m_fc + n_rotors * (m_esc + m_mot + m_prop)

    c0 = _f("motorGroup", "c0W", 0.0)
    c1 = _f("motorGroup", "c1WPerN", 0.0)
    c2 = _f("motorGroup", "c2WPerN15", 0.0)
    p_av = _f("fc", "avionicsPowerW", 8.0)
    cells = _i("battery", "cells", 4)
    v_nom = max(cells * 3.7, 1.0)
    hover_total_a: float | None = None
    hover_esc_a: float | None = None
    if m_total > 0.0 and c2 > 0.0 and n_rotors > 0:
        t_hov = (m_total * 9.80665) / n_rotors
        p_hov = c0 + c1 * t_hov + c2 * (t_hov ** 1.5)
        hover_total_a = (n_rotors * p_hov + p_av) / v_nom
        hover_esc_a = p_hov / v_nom

    r3_thresh: float | None = None
    r4_thresh: float | None = None
    for req in view.requirements:
        if req.req_id == "R3" or req.judge_metric_key == "battery.v_cell_min":
            r3_thresh = _extract_threshold_from_constraint(req.constraint_expr)
        elif req.req_id == "R4" or req.judge_metric_key == "esc.i_max_a":
            r4_thresh = _extract_threshold_from_constraint(req.constraint_expr)

    # Check if multi-scenario judge or view.meta attached a CdA +20% sensitivity signal
    cda_sens = bool((view.meta or {}).get("cda_plus20_sensitive", False))
    if not cda_sens:
        for req in view.requirements:
            sc = req.scenario_results or {}
            if "cda_plus20" in sc and sc["cda_plus20"].get("status") == "FAIL":
                if sc.get("mission_upper", {}).get("status") == "PASS" and sc.get("mission_lower", {}).get("status") == "PASS":
                    cda_sens = True
                    break

    max_cont_raw = _f("battery", "maxContCurrentA", 0.0)
    max_pulse_raw = _f("battery", "maxPulseCurrentA", 0.0)

    findings = evaluate_multirotor_interface_rules(
        n_rotors=n_rotors,
        equiv_counts=equiv_counts,
        battery_cells=cells,
        battery_capacity_ah=_f("battery", "capacityAh", 5.0),
        battery_cont_c_rate=_f("battery", "contCRate", 45.0),
        battery_chemistry=_s("battery", "chemistry", "LiPo"),
        battery_max_cont_a=max_cont_raw if max_cont_raw > 0.0 else None,
        battery_max_pulse_a=max_pulse_raw if max_pulse_raw > 0.0 else None,
        battery_v_cutoff_cell_v=_f("battery", "vCutoffCellV", 3.5),
        motor_rated_cells=_i("motorGroup", "ratedCells", cells),
        i_max_ref_a=_f("motorGroup", "iMaxRefA", 0.0),
        esc_cont_current_a=_f("escGroup", "contCurrentMaxA", 20.0),
        esc_cells_min=_i("escGroup", "cellsMin", 2),
        esc_cells_max=_i("escGroup", "cellsMax", 6),
        pdb_cont_current_a=_f("pdb", "contCurrentMaxA", 60.0),
        pdb_burst_current_a=_f("pdb", "burstCurrentMaxA", 100.0),
        pdb_cells_min=_i("pdb", "cellsMin", 2),
        pdb_cells_max=_i("pdb", "cellsMax", 6),
        wheelbase_m=_f("airframe", "wheelbaseM", 0.48),
        prop_diameter_m=_f("propGroup", "diameterM", 0.254),
        hover_total_current_a=hover_total_a,
        hover_esc_current_a=hover_esc_a,
        r3_threshold_v=r3_thresh,
        r4_threshold_a=r4_thresh,
        cda_plus20_sensitive=cda_sens,
    )
    return [f.to_eids_finding() for f in findings]


__all__ = [
    "InterfaceRuleFinding",
    "evaluate_eids_view_interface_rules",
    "evaluate_multirotor_interface_rules",
]
