"""Unified multirotor cross-unit interface & physical-bounds rules shared by ``preflight``, ``EIDS-03``, ``confirm``, and ``modelica_gen``.

Rules (single source of truth):
- ``EIDS-03-BOUNDS``: Physical positivity & legal domain bounds (``rPackOhm > 0`` anti-div0,
  ``capacityAh/contCRate/massKg/dryMassKg/cdAreaM2/wheelbaseM/diameterM > 0``, ``payloadMassKg >= 0``,
  ``cruiseAltM > 0``, ``rangeOnewayM > 0 or targetHoverS > 0``, ``0.5 <= cruiseSpeedMps <= 25.0``,
  ``escGroup.contCurrentMaxA <= escGroup.burstCurrentMaxA``, ``pdb.contCurrentMaxA <= pdb.burstCurrentMaxA``,
  redline hard floors).
- ``EIDS-03-VOLT``: Battery cell count vs ESC [cellsMin, cellsMax], PDB [cellsMin, cellsMax],
  and Motor ratedCells (ERROR on mismatch).
- ``EIDS-03-CURR``: Full-throttle peak current check (ERROR) on ESC continuous rating, Battery
  ``capacityAh * contCRate`` (plus optional BMS pulse limit), and PDB burst rating; hover
  continuous current checked strictly as margin WARN against PDB/BMS/ESC continuous ratings
  so overweight missions are never misclassified as ``BLOCKED_INTERFACE``.
- ``EIDS-03-TIP``: Adjacent propeller tip clearance for symmetric X4/X6 (<=0 ERROR; <20mm WARN).
- ``EIDS-03-CONSIST``: ``@Equivalent(count)`` consistency across escGroup/motorGroup/propGroup
  (must all match and be in {4, 6}), plus L0 airframe ``dryMassKg``/``cdAreaM2`` sync with ``wheelbaseM``.
- ``EIDS-03-REQSYNC``: R3 ``vCellMin`` threshold synced with ``battery.vCutoffCellV``,
  R4 ``iEscMax`` threshold synced with ``escGroup.contCurrentMaxA``, R7 ``dynThrustRatio >= 1.0``,
  and R8 ``iPackMax`` threshold synced with ``min(pdb.contCurrentMaxA, battery.capacityAh*contCRate, battery.maxContCurrentA)``.
- ``EIDS-03-SENS``: Optional CdA +20% upper-bound sensitivity boundary warning when nominal
  passes but ``cda_plus20`` trips a redline.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import ast
import math
import re
from typing import Any, Sequence

from mbse_core.eids.model import EidsValidationFinding, EidsView

from .catalog import (
    ALLOWED_ROTOR_COUNTS,
    compute_parametric_airframe_l0,
    compute_tip_clearance_m,
    load_catalog,
)

_REQ_NUM_RE = re.compile(r"([<>]=?)\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))")
_BOOL_TRUE_RE = re.compile(r"\btrue\b")
_BOOL_FALSE_RE = re.compile(r"\bfalse\b")
MIN_R_PACK_OHM = 1.0e-3
_CRUISE_SPEED_MIN_MPS = 0.5
_CRUISE_SPEED_MAX_MPS = 25.0
_HARD_FLOOR_MIN_TWR = 1.5
_HARD_FLOOR_MIN_SOC = 0.10
_HARD_FLOOR_V_CUTOFF_CELL_V = 3.20

ATOMIC_WRITE_GATE_RULES: frozenset[str] = frozenset({
    "EIDS-03-BOUNDS",
    "EIDS-03-VOLT",
    "EIDS-03-CURR",
    "EIDS-03-TIP",
    "EIDS-03-CONSIST",
})

REQUIRED_UAV_REQUIREMENTS: tuple[tuple[str, str, str], ...] = (
    ("R1", "propulsion.twr", "R1:ThrustWeightRatioReq"),
    ("R2", "battery.soc_end", "R2:LandingSocReq"),
    ("R3", "battery.v_cell_min", "R3:MinCellVoltageReq"),
    ("R4", "esc.i_max_a", "R4:MaxEscCurrentReq"),
    ("R5", "geometry.tip_clearance_m", "R5:TipClearanceReq"),
    ("R6", "mission.completed", "R6:MissionCompletionReq"),
    ("R7", "propulsion.dynamic_thrust_ratio", "R7:DynamicThrustMarginReq"),
    ("R8", "battery.i_pack_max_a", "R8:MaxPackCurrentReq"),
)

_AST_CMP_TO_STR: dict[type[ast.cmpop], str] = {
    ast.Gt: ">",
    ast.GtE: ">=",
    ast.Lt: "<",
    ast.LtE: "<=",
    ast.Eq: "==",
    ast.NotEq: "!=",
}
_FLIP_OP: dict[str, str] = {
    ">": "<",
    ">=": "<=",
    "<": ">",
    "<=": ">=",
    "==": "==",
    "!=": "!=",
}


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


def _extract_ast_const(node: ast.AST) -> float | bool | None:
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool):
            return node.value
        if isinstance(node.value, (int, float)) and math.isfinite(float(node.value)):
            return float(node.value)
        return None
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        inner = _extract_ast_const(node.operand)
        if isinstance(inner, float):
            return -inner if isinstance(node.op, ast.USub) else inner
    return None


def _is_ast_var_ref(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return node.id not in ("True", "False", "None")
    if isinstance(node, ast.Attribute):
        return _is_ast_var_ref(node.value)
    return False


def _parse_simple_req_constraint(expr: str) -> tuple[str | None, float | bool | None]:
    """Parse a single-sided ``var <op> const`` (or ``const <op> var``) constraint expression.

    Returns canonical ``(op, const_val)`` normalized to ``var <op> const`` so flipped
    inequalities, boolean inversions, and tautologies (e.g. ``twr >= twr`` or ``true``)
    are detected reliably.
    """
    text = str(expr or "").strip()
    if not text:
        return None, None
    norm = _BOOL_TRUE_RE.sub("True", text)
    norm = _BOOL_FALSE_RE.sub("False", norm)
    norm = norm.replace("&&", " and ").replace("||", " or ")
    try:
        tree = ast.parse(norm, mode="eval")
    except SyntaxError:
        return None, None
    body = tree.body
    if not isinstance(body, ast.Compare) or len(body.ops) != 1 or len(body.comparators) != 1:
        return None, None
    op_str = _AST_CMP_TO_STR.get(type(body.ops[0]))
    if op_str is None:
        return None, None
    left = body.left
    right = body.comparators[0]
    if _is_ast_var_ref(left):
        cval = _extract_ast_const(right)
        if cval is not None:
            return op_str, cval
    if _is_ast_var_ref(right):
        cval = _extract_ast_const(left)
        if cval is not None:
            return _FLIP_OP[op_str], cval
    return None, None


def _extract_threshold_from_constraint(expr: str) -> float | None:
    _op, val = _parse_simple_req_constraint(expr)
    if isinstance(val, float):
        return val
    m = _REQ_NUM_RE.search(str(expr or ""))
    if not m:
        return None
    try:
        return float(m.group(2))
    except ValueError:
        return None


def _is_finite_num(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def validate_physical_bounds(
    *,
    battery_cells: int | None = None,
    battery_r_pack_ohm: float | None = None,
    battery_capacity_ah: float | None = None,
    battery_cont_c_rate: float | None = None,
    battery_mass_kg: float | None = None,
    battery_usable_ratio: float | None = None,
    battery_max_cont_a: float | None = None,
    battery_max_pulse_a: float | None = None,
    battery_v_cutoff_cell_v: float | None = None,
    airframe_dry_mass_kg: float | None = None,
    airframe_cd_area_m2: float | None = None,
    airframe_wheelbase_m: float | None = None,
    pdb_mass_kg: float | None = None,
    pdb_cont_current_a: float | None = None,
    pdb_burst_current_a: float | None = None,
    fc_mass_kg: float | None = None,
    fc_avionics_power_w: float | None = None,
    esc_mass_kg: float | None = None,
    esc_cont_current_a: float | None = None,
    esc_burst_current_a: float | None = None,
    motor_mass_kg: float | None = None,
    motor_kv: float | None = None,
    motor_max_power_w: float | None = None,
    motor_v_ref_v: float | None = None,
    motor_t_max_ref_n: float | None = None,
    motor_i_max_ref_a: float | None = None,
    prop_mass_kg: float | None = None,
    prop_diameter_m: float | None = None,
    prop_pitch_m: float | None = None,
    payload_mass_kg: float | None = None,
    range_oneway_m: float | None = None,
    cruise_alt_m: float | None = None,
    target_hover_s: float | None = None,
    cruise_speed_mps: float | None = None,
    r1_min_twr: float | None = None,
    r2_min_soc_end: float | None = None,
    r3_v_cutoff_cell_v: float | None = None,
) -> list[InterfaceRuleFinding]:
    """Validate strict physical positivity, anti-div0 guards, and legal mission/hardware bounds."""
    findings: list[InterfaceRuleFinding] = []

    def _err(target: str, msg: str, detail: str = "") -> None:
        findings.append(
            InterfaceRuleFinding(
                rule_id="EIDS-03-BOUNDS",
                severity="ERROR",
                target=target,
                message=msg,
                detail=detail,
            )
        )

    def _check_pos(target: str, label: str, val: Any) -> None:
        if val is None:
            return
        if not _is_finite_num(val) or float(val) <= 0.0:
            _err(target, f"物理正性越界：{label}（{target}={val!r}）必须严格大于 0。", f"{target}={val!r}")

    def _check_nonneg(target: str, label: str, val: Any) -> None:
        if val is None:
            return
        if not _is_finite_num(val) or float(val) < 0.0:
            _err(target, f"物理值域越界：{label}（{target}={val!r}）不能为负数。", f"{target}={val!r}")

    if battery_cells is not None and (isinstance(battery_cells, bool) or int(battery_cells) <= 0):
        _err("battery.cells", f"电池串联电芯数 battery.cells={battery_cells!r} 必须为正整数。")
    if battery_r_pack_ohm is not None and (
        not _is_finite_num(battery_r_pack_ohm) or float(battery_r_pack_ohm) < MIN_R_PACK_OHM
    ):
        _err(
            "battery.rPackOhm",
            f"物理下限越界：整回路等效内阻（battery.rPackOhm={battery_r_pack_ohm!r}）必须 >= {MIN_R_PACK_OHM} Ohm"
            "（1 mΩ，防极小内阻除零与浮点相消伪 PASS）。",
            f"battery.rPackOhm={battery_r_pack_ohm!r}, min={MIN_R_PACK_OHM}",
        )
    _check_pos("battery.capacityAh", "电池标称容量", battery_capacity_ah)
    _check_pos("battery.contCRate", "电池持续放电倍率", battery_cont_c_rate)
    _check_pos("battery.massKg", "电池质量", battery_mass_kg)
    if battery_usable_ratio is not None and (
        not _is_finite_num(battery_usable_ratio) or not (0.0 < float(battery_usable_ratio) <= 1.0)
    ):
        _err("battery.usableCapacityRatio", f"可用容量系数 battery.usableCapacityRatio={battery_usable_ratio!r} 必须在 (0, 1] 内。")
    if battery_v_cutoff_cell_v is not None and (
        not _is_finite_num(battery_v_cutoff_cell_v)
        or not (_HARD_FLOOR_V_CUTOFF_CELL_V <= float(battery_v_cutoff_cell_v) <= 4.00)
    ):
        _err(
            "battery.vCutoffCellV",
            f"单节最低端压红线 battery.vCutoffCellV={battery_v_cutoff_cell_v!r} 超出合法区间 [{_HARD_FLOOR_V_CUTOFF_CELL_V}, 4.00] V。",
        )
    if (
        battery_max_cont_a is not None
        and battery_max_pulse_a is not None
        and _is_finite_num(battery_max_cont_a)
        and _is_finite_num(battery_max_pulse_a)
        and float(battery_max_cont_a) > 0.0
        and float(battery_max_pulse_a) > 0.0
        and float(battery_max_cont_a) > float(battery_max_pulse_a) + 1e-9
    ):
        _err(
            "battery.maxContCurrentA",
            f"电池持续上限 {float(battery_max_cont_a):.2f} A 超过脉冲上限 {float(battery_max_pulse_a):.2f} A。",
        )

    _check_pos("airframe.dryMassKg", "空机架质量", airframe_dry_mass_kg)
    _check_pos("airframe.cdAreaM2", "等效阻力面积 CdA", airframe_cd_area_m2)
    _check_pos("airframe.wheelbaseM", "对角轴距", airframe_wheelbase_m)

    _check_pos("pdb.massKg", "分电板质量", pdb_mass_kg)
    _check_pos("pdb.contCurrentMaxA", "分电板持续电流额定", pdb_cont_current_a)
    _check_pos("pdb.burstCurrentMaxA", "分电板峰值电流额定", pdb_burst_current_a)
    if (
        pdb_cont_current_a is not None
        and pdb_burst_current_a is not None
        and _is_finite_num(pdb_cont_current_a)
        and _is_finite_num(pdb_burst_current_a)
        and float(pdb_cont_current_a) > 0.0
        and float(pdb_burst_current_a) > 0.0
        and float(pdb_cont_current_a) > float(pdb_burst_current_a) + 1e-9
    ):
        _err(
            "pdb.contCurrentMaxA",
            f"分电板持续额定电流 {float(pdb_cont_current_a):.2f} A 超过峰值额定 {float(pdb_burst_current_a):.2f} A。",
        )

    _check_pos("fc.massKg", "飞控航电质量", fc_mass_kg)
    _check_nonneg("fc.avionicsPowerW", "航电稳态功耗", fc_avionics_power_w)

    _check_pos("escGroup.massKg", "单路电调质量", esc_mass_kg)
    _check_pos("escGroup.contCurrentMaxA", "单路电调持续额定电流", esc_cont_current_a)
    if esc_burst_current_a is not None:
        _check_pos("escGroup.burstCurrentMaxA", "单路电调峰值额定电流", esc_burst_current_a)
        if (
            esc_cont_current_a is not None
            and _is_finite_num(esc_cont_current_a)
            and _is_finite_num(esc_burst_current_a)
            and float(esc_cont_current_a) > 0.0
            and float(esc_burst_current_a) > 0.0
            and float(esc_cont_current_a) > float(esc_burst_current_a) + 1e-9
        ):
            _err(
                "escGroup.contCurrentMaxA",
                f"电调持续额定电流覆写越界：escGroup.contCurrentMaxA={float(esc_cont_current_a):.2f} A "
                f"超过电调峰值额定 burstCurrentMaxA={float(esc_burst_current_a):.2f} A。",
                f"esc_cont={float(esc_cont_current_a):.3f}, esc_burst={float(esc_burst_current_a):.3f}",
            )

    _check_pos("motorGroup.massKg", "单电机质量", motor_mass_kg)
    _check_pos("motorGroup.kv", "电机 KV 值", motor_kv)
    _check_pos("motorGroup.maxPowerW", "电机最大功率", motor_max_power_w)
    _check_pos("motorGroup.vRefV", "台架标定参考电压", motor_v_ref_v)
    _check_pos("motorGroup.tMaxRefN", "单轴满油参考推力", motor_t_max_ref_n)
    _check_pos("motorGroup.iMaxRefA", "单轴满油参考电流", motor_i_max_ref_a)

    _check_pos("propGroup.massKg", "单桨质量", prop_mass_kg)
    _check_pos("propGroup.diameterM", "螺旋桨直径", prop_diameter_m)
    _check_pos("propGroup.pitchM", "螺旋桨螺距", prop_pitch_m)

    _check_nonneg("Mission.payloadMassKg", "任务载荷质量", payload_mass_kg)
    _check_nonneg("Mission.rangeOnewayM", "单程航程", range_oneway_m)
    _check_pos("Mission.cruiseAltM", "巡航高度", cruise_alt_m)
    _check_nonneg("Mission.targetHoverS", "目标悬停时长", target_hover_s)
    if (
        range_oneway_m is not None
        and target_hover_s is not None
        and _is_finite_num(range_oneway_m)
        and _is_finite_num(target_hover_s)
        and float(range_oneway_m) >= 0.0
        and float(target_hover_s) >= 0.0
        and not (float(range_oneway_m) > 0.0 or float(target_hover_s) > 0.0)
    ):
        _err(
            "Mission.rangeOnewayM",
            "任务剖面非法：单程航程 rangeOnewayM 与悬停时长 targetHoverS 至少须有一项大于 0。",
        )
    if cruise_speed_mps is not None and (
        not _is_finite_num(cruise_speed_mps)
        or not (_CRUISE_SPEED_MIN_MPS <= float(cruise_speed_mps) <= _CRUISE_SPEED_MAX_MPS)
    ):
        _err(
            "Mission.cruiseSpeedMps",
            f"巡航速度 Mission.cruiseSpeedMps={cruise_speed_mps!r} 超出合法区间 [{_CRUISE_SPEED_MIN_MPS}, {_CRUISE_SPEED_MAX_MPS}] m/s。",
        )

    if r1_min_twr is not None and (not _is_finite_num(r1_min_twr) or float(r1_min_twr) < _HARD_FLOOR_MIN_TWR - 1e-9):
        _err("R1:ThrustWeightRatioReq", f"红线硬底线拦截：R1 min_twr={r1_min_twr!r} 低于不可突破下限 {_HARD_FLOOR_MIN_TWR}。")
    if r2_min_soc_end is not None and (
        not _is_finite_num(r2_min_soc_end) or not (_HARD_FLOOR_MIN_SOC - 1e-9 <= float(r2_min_soc_end) <= 0.80 + 1e-9)
    ):
        _err("R2:LandingSocReq", f"红线硬底线拦截：R2 min_soc_end={r2_min_soc_end!r} 超出 [{_HARD_FLOOR_MIN_SOC}, 0.80]。")
    if r3_v_cutoff_cell_v is not None and (
        not _is_finite_num(r3_v_cutoff_cell_v)
        or not (_HARD_FLOOR_V_CUTOFF_CELL_V - 1e-9 <= float(r3_v_cutoff_cell_v) <= 4.00 + 1e-9)
    ):
        _err(
            "R3:MinCellVoltageReq",
            f"红线硬底线拦截：R3 v_cutoff_cell_v={r3_v_cutoff_cell_v!r} 超出 [{_HARD_FLOOR_V_CUTOFF_CELL_V}, 4.00] V。",
        )

    return findings


def evaluate_multirotor_interface_rules(
    *,
    n_rotors: int,
    equiv_counts: dict[str, int] | None = None,
    battery_cells: int,
    battery_capacity_ah: float,
    battery_cont_c_rate: float,
    battery_chemistry: str = "LiPo",
    battery_r_pack_ohm: float | None = None,
    battery_mass_kg: float | None = None,
    battery_usable_ratio: float | None = None,
    battery_max_cont_a: float | None = None,
    battery_max_pulse_a: float | None = None,
    battery_v_cutoff_cell_v: float | None = None,
    motor_rated_cells: int,
    i_max_ref_a: float,
    esc_cont_current_a: float,
    esc_burst_current_a: float | None = None,
    esc_cells_min: int,
    esc_cells_max: int,
    pdb_cont_current_a: float,
    pdb_burst_current_a: float,
    pdb_cells_min: int,
    pdb_cells_max: int,
    wheelbase_m: float,
    prop_diameter_m: float,
    airframe_dry_mass_kg: float | None = None,
    airframe_cd_area_m2: float | None = None,
    airframe_dry_mass_origin: tuple[str, str] | None = None,
    airframe_cd_area_origin: tuple[str, str] | None = None,
    pdb_mass_kg: float | None = None,
    fc_mass_kg: float | None = None,
    fc_avionics_power_w: float | None = None,
    esc_mass_kg: float | None = None,
    motor_mass_kg: float | None = None,
    motor_kv: float | None = None,
    motor_max_power_w: float | None = None,
    motor_v_ref_v: float | None = None,
    motor_t_max_ref_n: float | None = None,
    prop_mass_kg: float | None = None,
    prop_pitch_m: float | None = None,
    payload_mass_kg: float | None = None,
    range_oneway_m: float | None = None,
    cruise_alt_m: float | None = None,
    target_hover_s: float | None = None,
    cruise_speed_mps: float | None = None,
    hover_total_current_a: float | None = None,
    hover_esc_current_a: float | None = None,
    r1_threshold: float | None = None,
    r2_threshold: float | None = None,
    r3_threshold_v: float | None = None,
    r4_threshold_a: float | None = None,
    r7_threshold: float | None = None,
    r8_threshold_a: float | None = None,
    requirements_spec: dict[str, dict[str, Any]] | None = None,
    cda_plus20_sensitive: bool = False,
) -> list[InterfaceRuleFinding]:
    """Run all unified UAV physical-bounds and cross-unit interface rules and return typed findings."""
    findings: list[InterfaceRuleFinding] = []

    # 0. EIDS-03-BOUNDS: Physical positivity & legal range guards (anti-div0 / anti-negative bypass)
    findings.extend(
        validate_physical_bounds(
            battery_cells=battery_cells,
            battery_r_pack_ohm=battery_r_pack_ohm,
            battery_capacity_ah=battery_capacity_ah,
            battery_cont_c_rate=battery_cont_c_rate,
            battery_mass_kg=battery_mass_kg,
            battery_usable_ratio=battery_usable_ratio,
            battery_max_cont_a=battery_max_cont_a,
            battery_max_pulse_a=battery_max_pulse_a,
            battery_v_cutoff_cell_v=battery_v_cutoff_cell_v,
            airframe_dry_mass_kg=airframe_dry_mass_kg,
            airframe_cd_area_m2=airframe_cd_area_m2,
            airframe_wheelbase_m=wheelbase_m,
            pdb_mass_kg=pdb_mass_kg,
            pdb_cont_current_a=pdb_cont_current_a,
            pdb_burst_current_a=pdb_burst_current_a,
            fc_mass_kg=fc_mass_kg,
            fc_avionics_power_w=fc_avionics_power_w,
            esc_mass_kg=esc_mass_kg,
            esc_cont_current_a=esc_cont_current_a,
            esc_burst_current_a=esc_burst_current_a,
            motor_mass_kg=motor_mass_kg,
            motor_kv=motor_kv,
            motor_max_power_w=motor_max_power_w,
            motor_v_ref_v=motor_v_ref_v,
            motor_t_max_ref_n=motor_t_max_ref_n,
            motor_i_max_ref_a=i_max_ref_a if i_max_ref_a != 0.0 else None,
            prop_mass_kg=prop_mass_kg,
            prop_diameter_m=prop_diameter_m,
            prop_pitch_m=prop_pitch_m,
            payload_mass_kg=payload_mass_kg,
            range_oneway_m=range_oneway_m,
            cruise_alt_m=cruise_alt_m,
            target_hover_s=target_hover_s,
            cruise_speed_mps=cruise_speed_mps,
            r1_min_twr=r1_threshold,
            r2_min_soc_end=r2_threshold,
            r3_v_cutoff_cell_v=r3_threshold_v,
        )
    )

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

    # 4. EIDS-03-TIP & L0 Airframe wheelbase consistency
    if int(n_rotors) in ALLOWED_ROTOR_COUNTS and wheelbase_m > 0.0 and prop_diameter_m > 0.0:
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

        # Detect wheelbaseM patched alone while L0 parametric airframe dryMassKg / cdAreaM2 stayed stale
        if (airframe_dry_mass_origin is not None or airframe_cd_area_origin is not None):
            af_fam = load_catalog().frozen_l0["airframe_l0_family"]
            expected_af = compute_parametric_airframe_l0(wheelbase_m, int(n_rotors), af_fam)
            if (
                airframe_dry_mass_kg is not None
                and airframe_dry_mass_origin is not None
                and airframe_dry_mass_origin[0] == "L0"
                and airframe_dry_mass_origin[1] == "airframe_l0_family"
                and not math.isclose(float(airframe_dry_mass_kg), expected_af["dry_mass_kg"], rel_tol=1e-3, abs_tol=1e-3)
            ):
                findings.append(
                    InterfaceRuleFinding(
                        rule_id="EIDS-03-CONSIST",
                        severity="ERROR",
                        target="airframe.dryMassKg",
                        message=(
                            f"轴距与 L0 机架质量脱节：当前 wheelbaseM={wheelbase_m:.3f} m（{n_rotors} 轴）对应 L0 "
                            f"空机架质量应为 {expected_af['dry_mass_kg']:.4f} kg，但 airframe.dryMassKg 仍为 "
                            f"{float(airframe_dry_mass_kg):.4f} kg（来源仍标 L0/airframe_l0_family）。请改用受控换档/决策联动更新，或同步录入 L1/L2 实测机架质量。"
                        ),
                        detail=f"expected_l0={expected_af['dry_mass_kg']:.4f}, actual={float(airframe_dry_mass_kg):.4f}",
                    )
                )
            if (
                airframe_cd_area_m2 is not None
                and airframe_cd_area_origin is not None
                and airframe_cd_area_origin[0] == "L0"
                and airframe_cd_area_origin[1] == "airframe_l0_family"
                and not math.isclose(float(airframe_cd_area_m2), expected_af["cd_a_m2"], rel_tol=1e-3, abs_tol=1e-3)
            ):
                findings.append(
                    InterfaceRuleFinding(
                        rule_id="EIDS-03-CONSIST",
                        severity="ERROR",
                        target="airframe.cdAreaM2",
                        message=(
                            f"轴距与 L0 等效阻力面积脱节：当前 wheelbaseM={wheelbase_m:.3f} m（{n_rotors} 轴）对应 L0 "
                            f"CdA 应为 {expected_af['cd_a_m2']:.4f} m^2，但 airframe.cdAreaM2 仍为 "
                            f"{float(airframe_cd_area_m2):.4f} m^2（来源仍标 L0/airframe_l0_family）。请联动更新或同步录入实测值。"
                        ),
                        detail=f"expected_l0={expected_af['cd_a_m2']:.4f}, actual={float(airframe_cd_area_m2):.4f}",
                    )
                )

    # 5. EIDS-03-REQSYNC: Mandatory R1..R8 presence, operator direction, and synced thresholds
    invalid_req_ops: set[str] = set()
    if requirements_spec is not None:
        for req_id, expected_metric_key, target_label in REQUIRED_UAV_REQUIREMENTS:
            spec_entry = requirements_spec.get(req_id)
            if spec_entry is None:
                invalid_req_ops.add(req_id)
                findings.append(
                    InterfaceRuleFinding(
                        rule_id="EIDS-03-REQSYNC",
                        severity="ERROR",
                        target=target_label,
                        message=f"缺少必需安全需求 {req_id}（{expected_metric_key}），禁止删除需求逃逸主裁。",
                    )
                )
                continue

            actual_mkey = str(spec_entry.get("judge_metric_key") or "").strip()
            if actual_mkey != expected_metric_key:
                invalid_req_ops.add(req_id)
                findings.append(
                    InterfaceRuleFinding(
                        rule_id="EIDS-03-REQSYNC",
                        severity="ERROR",
                        target=target_label,
                        message=(
                            f"需求 {req_id} 绑定指标键篡改：期望 {expected_metric_key!r}，实际 {actual_mkey!r}。"
                        ),
                    )
                )
                continue

            if not bool(spec_entry.get("auto_verifiable", True)):
                invalid_req_ops.add(req_id)
                findings.append(
                    InterfaceRuleFinding(
                        rule_id="EIDS-03-REQSYNC",
                        severity="ERROR",
                        target=target_label,
                        message=f"需求 {req_id} 必须保持 autoVerifiable = true，禁止关闭自动判定。",
                    )
                )
                continue

            expr = str(spec_entry.get("constraint_expr") or "").strip()
            op, rhs_val = _parse_simple_req_constraint(expr)
            if op is None or rhs_val is None:
                invalid_req_ops.add(req_id)
                findings.append(
                    InterfaceRuleFinding(
                        rule_id="EIDS-03-REQSYNC",
                        severity="ERROR",
                        target=target_label,
                        message=f"需求 {req_id} 约束表达式非法或含恒真逃逸：{expr!r}。",
                    )
                )
                continue

            if req_id in ("R1", "R2", "R3", "R7"):
                if op not in (">=", ">") or isinstance(rhs_val, bool):
                    invalid_req_ops.add(req_id)
                    findings.append(
                        InterfaceRuleFinding(
                            rule_id="EIDS-03-REQSYNC",
                            severity="ERROR",
                            target=target_label,
                            message=(
                                f"需求 {req_id} 比较运算符方向非法：期望 >= 或 >（下限约束），"
                                f"实际表达式为 {expr!r}。"
                            ),
                        )
                    )
            elif req_id in ("R4", "R8"):
                if op not in ("<=", "<") or isinstance(rhs_val, bool):
                    invalid_req_ops.add(req_id)
                    findings.append(
                        InterfaceRuleFinding(
                            rule_id="EIDS-03-REQSYNC",
                            severity="ERROR",
                            target=target_label,
                            message=(
                                f"需求 {req_id} 比较运算符方向非法：期望 <= 或 <（上限约束），"
                                f"实际表达式为 {expr!r}。"
                            ),
                        )
                    )
            elif req_id == "R5":
                r5_ok = (
                    (not isinstance(rhs_val, bool))
                    and ((op == ">" and float(rhs_val) >= 0.0) or (op == ">=" and float(rhs_val) > 0.0))
                )
                if not r5_ok:
                    invalid_req_ops.add(req_id)
                    findings.append(
                        InterfaceRuleFinding(
                            rule_id="EIDS-03-REQSYNC",
                            severity="ERROR",
                            target=target_label,
                            message=(
                                f"需求 R5 桨尖间隙约束非法：必须严格保证正间隙（如 tipClearanceM > 0.0），"
                                f"实际表达式为 {expr!r}。"
                            ),
                        )
                    )
            elif req_id == "R6":
                r6_ok = (op == "==" and rhs_val is True) or (op == "!=" and rhs_val is False)
                if not r6_ok:
                    invalid_req_ops.add(req_id)
                    findings.append(
                        InterfaceRuleFinding(
                            rule_id="EIDS-03-REQSYNC",
                            severity="ERROR",
                            target=target_label,
                            message=(
                                f"需求 R6 任务完成约束非法：必须要求 completed == true，实际表达式为 {expr!r}。"
                            ),
                        )
                    )

    if "R3" not in invalid_req_ops and r3_threshold_v is not None and battery_v_cutoff_cell_v is not None:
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
    if "R4" not in invalid_req_ops and r4_threshold_a is not None:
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
    if "R7" not in invalid_req_ops and r7_threshold is not None and float(r7_threshold) < 1.0 - 1e-6:
        findings.append(
            InterfaceRuleFinding(
                rule_id="EIDS-03-REQSYNC",
                severity="ERROR",
                target="R7:DynamicThrustMarginReq",
                message=f"动态推力红线越界：R7 动态可用推力裕度约束阈值 {r7_threshold:.3f} 不得低于 1.0。",
            )
        )
    if "R8" not in invalid_req_ops and r8_threshold_a is not None:
        expected_i_bat_max = min(float(pdb_cont_current_a), bat_c_limit)
        if battery_max_cont_a is not None and float(battery_max_cont_a) > 0.0:
            expected_i_bat_max = min(expected_i_bat_max, float(battery_max_cont_a))
        if expected_i_bat_max > 0.0 and not math.isclose(
            float(r8_threshold_a), expected_i_bat_max, rel_tol=1e-5, abs_tol=1e-2
        ):
            findings.append(
                InterfaceRuleFinding(
                    rule_id="EIDS-03-REQSYNC",
                    severity="ERROR",
                    target="R8:MaxPackCurrentReq",
                    message=(
                        f"需求与单机阈值失步：R8 整包母线峰值电流约束阈值 {r8_threshold_a:.2f} A 与 "
                        f"min(PDB持续/电池C倍率/BMS持续)={expected_i_bat_max:.2f} A 不一致。"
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
    val_obj_map = {(v.unit_id, v.field_key): v for v in view.values}
    units_by_id = {u.unit_id: u for u in view.units}

    def _f(uid: str, key: str, default: float = 0.0) -> float:
        raw = val_map.get((uid, key))
        if raw is None or isinstance(raw, bool):
            return default
        try:
            return float(raw)
        except (TypeError, ValueError):
            return default

    def _f_opt(uid: str, key: str) -> float | None:
        if (uid, key) not in val_map:
            return None
        raw = val_map[(uid, key)]
        if raw is None or isinstance(raw, bool):
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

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

    def _origin_pair(uid: str, key: str) -> tuple[str, str] | None:
        vo = val_obj_map.get((uid, key))
        if vo is None:
            return None
        return (str(vo.value_origin or "").strip(), str(vo.origin_ref or "").strip())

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
    if m_total > 0.0 and c2 > 0.0 and n_rotors > 0 and cells > 0:
        t_hov = (m_total * 9.80665) / n_rotors
        p_hov = c0 + c1 * t_hov + c2 * (t_hov ** 1.5)
        hover_total_a = (n_rotors * p_hov + p_av) / v_nom
        hover_esc_a = p_hov / v_nom

    r1_thresh: float | None = None
    r2_thresh: float | None = None
    r3_thresh: float | None = None
    r4_thresh: float | None = None
    r7_thresh: float | None = None
    r8_thresh: float | None = None
    req_spec: dict[str, dict[str, Any]] = {}
    metric_to_req_id = {mkey: rid for rid, mkey, _ in REQUIRED_UAV_REQUIREMENTS}
    for req in view.requirements:
        rid_key = req.req_id if req.req_id in {r[0] for r in REQUIRED_UAV_REQUIREMENTS} else metric_to_req_id.get(req.judge_metric_key, "")
        if rid_key and rid_key not in req_spec:
            req_spec[rid_key] = {
                "constraint_expr": req.constraint_expr,
                "judge_metric_key": req.judge_metric_key,
                "auto_verifiable": req.auto_verifiable,
            }
        if req.req_id == "R1" or req.judge_metric_key == "propulsion.twr":
            r1_thresh = _extract_threshold_from_constraint(req.constraint_expr)
        elif req.req_id == "R2" or req.judge_metric_key == "battery.soc_end":
            r2_thresh = _extract_threshold_from_constraint(req.constraint_expr)
        elif req.req_id == "R3" or req.judge_metric_key == "battery.v_cell_min":
            r3_thresh = _extract_threshold_from_constraint(req.constraint_expr)
        elif req.req_id == "R4" or req.judge_metric_key == "esc.i_max_a":
            r4_thresh = _extract_threshold_from_constraint(req.constraint_expr)
        elif req.req_id == "R7" or req.judge_metric_key == "propulsion.dynamic_thrust_ratio":
            r7_thresh = _extract_threshold_from_constraint(req.constraint_expr)
        elif req.req_id == "R8" or req.judge_metric_key == "battery.i_pack_max_a":
            r8_thresh = _extract_threshold_from_constraint(req.constraint_expr)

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
        battery_r_pack_ohm=_f_opt("battery", "rPackOhm"),
        battery_mass_kg=_f_opt("battery", "massKg"),
        battery_usable_ratio=_f_opt("battery", "usableCapacityRatio"),
        battery_max_cont_a=max_cont_raw if max_cont_raw > 0.0 else None,
        battery_max_pulse_a=max_pulse_raw if max_pulse_raw > 0.0 else None,
        battery_v_cutoff_cell_v=_f("battery", "vCutoffCellV", 3.5),
        motor_rated_cells=_i("motorGroup", "ratedCells", cells),
        i_max_ref_a=_f("motorGroup", "iMaxRefA", 0.0),
        esc_cont_current_a=_f("escGroup", "contCurrentMaxA", 20.0),
        esc_burst_current_a=_f_opt("escGroup", "burstCurrentMaxA"),
        esc_cells_min=_i("escGroup", "cellsMin", 2),
        esc_cells_max=_i("escGroup", "cellsMax", 6),
        pdb_cont_current_a=_f("pdb", "contCurrentMaxA", 60.0),
        pdb_burst_current_a=_f("pdb", "burstCurrentMaxA", 100.0),
        pdb_cells_min=_i("pdb", "cellsMin", 2),
        pdb_cells_max=_i("pdb", "cellsMax", 6),
        wheelbase_m=_f("airframe", "wheelbaseM", 0.48),
        prop_diameter_m=_f("propGroup", "diameterM", 0.254),
        airframe_dry_mass_kg=_f_opt("airframe", "dryMassKg"),
        airframe_cd_area_m2=_f_opt("airframe", "cdAreaM2"),
        airframe_dry_mass_origin=_origin_pair("airframe", "dryMassKg"),
        airframe_cd_area_origin=_origin_pair("airframe", "cdAreaM2"),
        pdb_mass_kg=_f_opt("pdb", "massKg"),
        fc_mass_kg=_f_opt("fc", "massKg"),
        fc_avionics_power_w=_f_opt("fc", "avionicsPowerW"),
        esc_mass_kg=_f_opt("escGroup", "massKg"),
        motor_mass_kg=_f_opt("motorGroup", "massKg"),
        motor_kv=_f_opt("motorGroup", "kv"),
        motor_max_power_w=_f_opt("motorGroup", "maxPowerW"),
        motor_v_ref_v=_f_opt("motorGroup", "vRefV"),
        motor_t_max_ref_n=_f_opt("motorGroup", "tMaxRefN"),
        prop_mass_kg=_f_opt("propGroup", "massKg"),
        prop_pitch_m=_f_opt("propGroup", "pitchM"),
        payload_mass_kg=_f_opt("pkg:Mission", "payloadMassKg"),
        range_oneway_m=_f_opt("pkg:Mission", "rangeOnewayM"),
        cruise_alt_m=_f_opt("pkg:Mission", "cruiseAltM"),
        target_hover_s=_f_opt("pkg:Mission", "targetHoverS"),
        cruise_speed_mps=_f_opt("pkg:Mission", "cruiseSpeedMps"),
        hover_total_current_a=hover_total_a,
        hover_esc_current_a=hover_esc_a,
        r1_threshold=r1_thresh,
        r2_threshold=r2_thresh,
        r3_threshold_v=r3_thresh,
        r4_threshold_a=r4_thresh,
        r7_threshold=r7_thresh,
        r8_threshold_a=r8_thresh,
        requirements_spec=req_spec,
        cda_plus20_sensitive=cda_sens,
    )
    return [f.to_eids_finding() for f in findings]


def validate_ir_write_gate(
    ir: Any,
    *,
    domain: str = "multirotor_uav",
    extra_rule_ids: Sequence[str] = (),
) -> list[str]:
    """Shared pre-write atomic gate across ``EIDS-03-BOUNDS / VOLT / CURR / TIP / CONSIST`` (+ optional extras).

    Called BEFORE mutating canonical ``model.sysml`` or deriving ``versions/vN/`` across all write entrypoints.
    """
    from mbse_core.eids.projector import project_generic_ir_to_eids

    allowed = ATOMIC_WRITE_GATE_RULES | frozenset(extra_rule_ids)
    cand_view = project_generic_ir_to_eids(ir, domain=domain)
    findings = evaluate_eids_view_interface_rules(cand_view)
    return [
        f"[{f.rule_id}] {f.message}"
        for f in findings
        if f.severity == "ERROR" and f.rule_id in allowed
    ]


__all__ = [
    "ATOMIC_WRITE_GATE_RULES",
    "InterfaceRuleFinding",
    "MIN_R_PACK_OHM",
    "REQUIRED_UAV_REQUIREMENTS",
    "evaluate_eids_view_interface_rules",
    "evaluate_multirotor_interface_rules",
    "validate_ir_write_gate",
    "validate_physical_bounds",
]
