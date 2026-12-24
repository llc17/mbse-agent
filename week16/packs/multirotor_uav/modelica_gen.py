"""Deterministic Modelica assembler for ``multirotor_uav`` (read-only on ``model.sysml``).

Design invariants:
- Reads parameters SOLELY from canonical ``model.sysml`` via ``derive_from_sysml_ir``;
  NEVER modifies ``model.sysml``.
- Packages ``templates/MultirotorMissionProbe.mo`` (verified M0 baseline) and produces BOTH:
  1. Static-parameterized ``<project_dir>/model.mo`` with exact numeric parameters baked in;
  2. Full-parameter ``-overrideFile`` dictionaries for the 4 standard scenarios
     (``mission_lower``, ``mission_upper``, ``cda_minus20``, ``cda_plus20``) with dynamic
     ``stopTime = max(60.0, 1.15 * t_mission_end + 30.0)``;
  3. Built-in parity checker verifying static ``model.mo`` parameter literals match the
     nominal override dictionary 100%.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any

from mbse_core.eids.projector import project_generic_ir_to_eids
from mbse_core.runtime.project_store import assert_writable_project_dir
from mbse_core.sysml.generic_extractor import extract_generic_ir
from mbse_core.sysml.parser import ensure_parser_warmed, parse_sysml

from .catalog import LoadedCatalog, load_catalog
from .derivation import derive_from_sysml_ir
from .interface_rules import MIN_R_PACK_OHM, evaluate_eids_view_interface_rules
from .reference_solver import compute_dynamic_stop_time

TEMPLATE_MO_PATH = Path(__file__).resolve().parent / "templates" / "MultirotorMissionProbe.mo"
MODELICA_CLASS_NAME = "MultirotorMissionProbe"

# Parameter names synchronized between static model.mo and OMC -overrideFile
SYNCED_PARAM_KEYS: tuple[str, ...] = (
    "mode",
    "forward_power_bound",
    "n_rotors",
    "m_total",
    "g",
    "rho_air",
    "cd_a",
    "p_avionics",
    "c0_w",
    "c1_w_per_n",
    "c2_w_per_n15",
    "t_max_ref_n",
    "v_ref",
    "eta_prop_em",
    "descent_power_min_ratio",
    "n_cells",
    "c_eff_ah",
    "r_pack",
    "soc_init",
    "soc_cutoff",
    "v_cutoff_cell",
    "i_esc_max",
    "i_bat_max",
    "v_extrap_ratio",
    "z_cruise",
    "v_climb",
    "v_descent",
    "range_oneway",
    "v_cruise",
    "t_hover_target",
    "a_z_max",
    "a_x_max",
)

_PARAM_LINE_RE = re.compile(
    r"^(\s*parameter\s+(?:Integer|Real)\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*)([^\s\"']+)(.*)$"
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _format_mo_number(val: Any) -> str:
    if isinstance(val, int) and not isinstance(val, bool):
        return str(val)
    return f"{float(val):.12g}"


def get_template_mo_text_and_sha256() -> tuple[str, str]:
    raw = TEMPLATE_MO_PATH.read_bytes()
    return raw.decode("utf-8"), _sha256_bytes(raw)


def validate_sim_params_bounds(params: dict[str, Any]) -> list[str]:
    """Validate physical positivity & legal bounds on Modelica parameter dicts (anti-div0 / anti-negative)."""
    issues: list[str] = []

    def _f(key: str) -> float | None:
        raw = params.get(key)
        if raw is None or isinstance(raw, bool):
            return None
        try:
            v = float(raw)
        except (TypeError, ValueError):
            issues.append(f"参数 {key}={raw!r} 无法解析为数值。")
            return None
        if not math.isfinite(v):
            issues.append(f"参数 {key}={raw!r} 必须为有限数值。")
            return None
        return v

    r_pack_val = _f("r_pack")
    if r_pack_val is not None and r_pack_val < MIN_R_PACK_OHM:
        issues.append(
            f"物理下限越界：整回路内阻 r_pack（r_pack={r_pack_val}）必须 >= {MIN_R_PACK_OHM} Ohm（1 mΩ，防极小内阻除零与浮点相消）。"
        )

    for key, label in (
        ("c_eff_ah", "有效电池容量 c_eff_ah"),
        ("m_total", "起飞总重 m_total"),
        ("cd_a", "等效阻力面积 cd_a"),
        ("v_ref", "台架参考电压 v_ref"),
        ("t_max_ref_n", "单轴满油推力 t_max_ref_n"),
        ("i_esc_max", "电调持续电流上限 i_esc_max"),
        ("i_bat_max", "整包母线持续电流上限 i_bat_max"),
        ("z_cruise", "巡航高度 z_cruise"),
        ("g", "重力加速度 g"),
        ("rho_air", "空气密度 rho_air"),
    ):
        v = _f(key)
        if v is not None and v <= 0.0:
            issues.append(f"物理正性越界：{label}（{key}={v}）必须严格大于 0。")

    for key, label in (
        ("n_cells", "电池串数 n_cells"),
        ("n_rotors", "旋翼数 n_rotors"),
    ):
        raw = params.get(key)
        if raw is not None and (isinstance(raw, bool) or int(raw) <= 0):
            issues.append(f"物理正性越界：{label}（{key}={raw!r}）必须为正整数。")

    rng = _f("range_oneway")
    thov = _f("t_hover_target")
    if rng is not None and rng < 0.0:
        issues.append(f"物理值域越界：单程航程 range_oneway={rng} 不能为负。")
    if thov is not None and thov < 0.0:
        issues.append(f"物理值域越界：目标悬停时长 t_hover_target={thov} 不能为负。")
    if rng is not None and thov is not None and not (rng > 0.0 or thov > 0.0):
        issues.append("任务剖面非法：range_oneway 与 t_hover_target 至少须有一项大于 0。")

    vc = _f("v_cruise")
    if vc is not None and not (0.5 <= vc <= 25.0):
        issues.append(f"物理值域越界：巡航速度 v_cruise={vc} 超出合法区间 [0.5, 25.0] m/s。")

    pav = _f("p_avionics")
    if pav is not None and pav < 0.0:
        issues.append(f"物理值域越界：航电功耗 p_avionics={pav} 不能为负。")

    return issues


def render_static_modelica_from_params(params: dict[str, Any]) -> str:
    """Bake exact canonical numeric parameters into ``MultirotorMissionProbe.mo`` while preserving ``Evaluate=false``."""
    bound_issues = validate_sim_params_bounds(params)
    if bound_issues:
        raise ValueError("Modelica 参数物理值域校验失败：" + "; ".join(bound_issues))
    tpl_text, _ = get_template_mo_text_and_sha256()
    out_lines: list[str] = []
    seen_keys: set[str] = set()
    for line in tpl_text.splitlines():
        m = _PARAM_LINE_RE.match(line)
        if m and m.group(2) in params:
            key = m.group(2)
            seen_keys.add(key)
            lit = _format_mo_number(params[key])
            out_lines.append(f"{m.group(1)}{lit}{m.group(4)}")
        else:
            out_lines.append(line)
    missing = [k for k in SYNCED_PARAM_KEYS if k in params and k not in seen_keys]
    if missing:
        raise ValueError(f"Modelica 模板缺少预期参数声明：{missing}")
    return "\n".join(out_lines) + "\n"


def extract_modelica_parameter_literals(mo_text: str) -> dict[str, float | int]:
    """Parse baked parameter defaults back out of static ``model.mo`` for 100% parity verification."""
    extracted: dict[str, float | int] = {}
    for line in mo_text.splitlines():
        m = _PARAM_LINE_RE.match(line)
        if not m:
            continue
        key = m.group(2)
        val_str = m.group(3)
        if "Integer" in m.group(1):
            extracted[key] = int(val_str)
        else:
            extracted[key] = float(val_str)
    return extracted


def verify_mo_override_parity(mo_text: str, nominal_overrides: dict[str, Any]) -> tuple[bool, list[str]]:
    """Verify 100% parameter parity between static ``model.mo`` and nominal ``override`` dictionary."""
    baked = extract_modelica_parameter_literals(mo_text)
    mismatches: list[str] = []
    for key in SYNCED_PARAM_KEYS:
        if key not in nominal_overrides:
            continue
        if key not in baked:
            mismatches.append(f"model.mo 缺少参数 {key}")
            continue
        bval = baked[key]
        oval = nominal_overrides[key]
        if isinstance(oval, int) and not isinstance(oval, bool):
            if int(bval) != int(oval):
                mismatches.append(f"{key}: model.mo={bval} != override={oval}")
        else:
            if not math.isclose(float(bval), float(oval), rel_tol=1e-9, abs_tol=1e-12):
                mismatches.append(f"{key}: model.mo={bval} != override={oval}")
    return (len(mismatches) == 0), mismatches


def build_four_scenario_overrides(base_params: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Construct full-parameter override dicts (including dynamic ``stopTime``) for all 4 standard scenarios."""
    stop_t = compute_dynamic_stop_time(base_params)
    # Keep fixed 0.05 s output sampling grid (matching M0 RK4 dt=0.05 s) so sharp trapezoidal
    # climb/cruise acceleration peaks (e.g. t_a = 1.667 s) are captured within ~0.1% on all missions.
    step_s = 0.05

    def _make(bound: int, cd_mult: float = 1.0) -> dict[str, Any]:
        p = {k: base_params[k] for k in SYNCED_PARAM_KEYS}
        p["mode"] = 1
        p["forward_power_bound"] = int(bound)
        p["cd_a"] = round(float(base_params["cd_a"]) * float(cd_mult), 6)
        p["startTime"] = 0.0
        p["stopTime"] = stop_t
        p["stepSize"] = step_s
        p["tolerance"] = 1.0e-6
        return p

    return {
        "mission_lower": _make(bound=0, cd_mult=1.0),
        "mission_upper": _make(bound=1, cd_mult=1.0),
        "cda_minus20": _make(bound=1, cd_mult=0.8),
        "cda_plus20": _make(bound=1, cd_mult=1.2),
    }


def assemble_uav_modelica(
    project_dir: Path,
    *,
    require_confirmed: bool = True,
    catalog: LoadedCatalog | None = None,
    return_parsed_state: bool = False,
) -> dict[str, Any]:
    """Assemble ``model.mo`` and ``manifest.json`` from canonical ``model.sysml`` without touching ``model.sysml``."""
    safe_dir = assert_writable_project_dir(project_dir)
    sysml_path = safe_dir / "model.sysml"
    if not sysml_path.is_file():
        return {
            "status": "FAIL",
            "issues": [f"缺少规范源模型：{sysml_path}"],
            "sysml_untouched": True,
        }

    sysml_bytes = sysml_path.read_bytes()
    sysml_sha = _sha256_bytes(sysml_bytes)

    if require_confirmed:
        receipt_path = safe_dir / "confirm_receipt.json"
        if not receipt_path.is_file():
            return {
                "status": "CONFIRMATION_REQUIRED",
                "issues": ["尚未确认当前 model.sysml（缺少 confirm_receipt.json），请先执行 confirm。"],
                "sysml_sha256": sysml_sha,
                "sysml_untouched": True,
            }
        try:
            receipt = json.loads(receipt_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            receipt = {}
        if str(receipt.get("sysml_sha256") or "") != sysml_sha:
            return {
                "status": "CONFIRMATION_REQUIRED",
                "issues": [
                    f"确认收据已过期（收据摘要={str(receipt.get('sysml_sha256') or '')[:12]}，"
                    f"当前 model.sysml={sysml_sha[:12]}），请重新确认。"
                ],
                "sysml_sha256": sysml_sha,
                "sysml_untouched": True,
            }

    ensure_parser_warmed(announce=False)
    sysml_text = sysml_bytes.decode("utf-8-sig")
    parsed = parse_sysml(sysml_text)
    ir = extract_generic_ir(parsed)

    # Enforce shared physical-bounds & L0 airframe/ESC consistency checks even if require_confirmed=False
    eids_view = project_generic_ir_to_eids(ir, domain="multirotor_uav")
    iface_findings = evaluate_eids_view_interface_rules(eids_view)
    blocking_guard_rules = frozenset({"EIDS-03-BOUNDS", "EIDS-03-CONSIST"})
    guard_errors = [
        f"[{f.rule_id}] {f.message}"
        for f in iface_findings
        if f.severity == "ERROR" and f.rule_id in blocking_guard_rules
    ]
    if guard_errors:
        return {
            "status": "FAIL",
            "issues": guard_errors,
            "sysml_sha256": sysml_sha,
            "sysml_untouched": True,
        }

    derived = derive_from_sysml_ir(ir, catalog=catalog or load_catalog())
    base_params = dict(derived["sim_params"])
    base_params["mode"] = 1
    base_params["forward_power_bound"] = 1

    param_issues = validate_sim_params_bounds(base_params)
    if param_issues:
        return {
            "status": "FAIL",
            "issues": param_issues,
            "sysml_sha256": sysml_sha,
            "sysml_untouched": True,
        }

    mo_text = render_static_modelica_from_params(base_params)
    parity_ok, parity_mismatches = verify_mo_override_parity(mo_text, base_params)
    if not parity_ok:
        return {
            "status": "FAIL",
            "issues": ["静态 model.mo 与 override 参数不一致：" + "; ".join(parity_mismatches)],
            "sysml_untouched": True,
        }

    scenarios = build_four_scenario_overrides(base_params)
    _, tpl_sha = get_template_mo_text_and_sha256()

    mo_path = safe_dir / "model.mo"
    mo_path.write_text(mo_text, encoding="utf-8", newline="\n")
    mo_sha = _sha256_bytes(mo_path.read_bytes())

    manifest_payload = {
        "schema_version": "v15-uav-modelica-manifest-1.0",
        "assembled_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "backend": "V15MultirotorOMC",
        "model_class": MODELICA_CLASS_NAME,
        "sysml_sha256": sysml_sha,
        "template_sha256": tpl_sha,
        "modelica_sha256": mo_sha,
        "dynamic_stop_time_s": derived["dynamic_stop_time_s"],
        "mission_duration_s": derived["mission_duration_s"],
        "base_params": base_params,
        "scenarios": scenarios,
        "derived_summary": {
            "kit_id": derived["kit_id"],
            "battery_id": derived["battery_id"],
            "rotor_config": derived["rotor_config"],
            "n_rotors": derived["n_rotors"],
            "wheelbase_m": derived["wheelbase_m"],
            "tip_clearance_m": derived["tip_clearance_m"],
            "m_total_kg": derived["mass_breakdown_kg"]["total_takeoff"],
            "twr_static": derived["twr_static"],
            "redlines": derived["redlines"],
        },
    }
    manifest_path = safe_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Verify canonical model.sysml untouched byte-for-byte
    untouched = _sha256_bytes(sysml_path.read_bytes()) == sysml_sha
    out_dict: dict[str, Any] = {
        "status": "PASS",
        "backend": "V15MultirotorOMC",
        "modelica_path": str(mo_path.resolve()),
        "manifest_path": str(manifest_path.resolve()),
        "sysml_sha256": sysml_sha,
        "template_sha256": tpl_sha,
        "modelica_sha256": mo_sha,
        "dynamic_stop_time_s": derived["dynamic_stop_time_s"],
        "sysml_untouched": untouched,
        "issues": [],
        "manifest": manifest_payload,
    }
    if return_parsed_state:
        out_dict["_sysml_bytes"] = sysml_bytes
        out_dict["_sysml_text"] = sysml_text
        out_dict["_ir"] = ir
    return out_dict


__all__ = [
    "MODELICA_CLASS_NAME",
    "SYNCED_PARAM_KEYS",
    "TEMPLATE_MO_PATH",
    "assemble_uav_modelica",
    "build_four_scenario_overrides",
    "extract_modelica_parameter_literals",
    "get_template_mo_text_and_sha256",
    "render_static_modelica_from_params",
    "validate_sim_params_bounds",
    "verify_mo_override_parity",
]
