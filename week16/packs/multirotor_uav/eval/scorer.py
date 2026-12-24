"""M3 objective evaluation scorer, isolated NL hard-constraint evaluator, OMC+RK4 oracle,
full-stack SHA-256 freeze manifest verifier, and 4-arm counting aggregator.

Design invariants:
- ``NL_HARD_CONSTRAINTS`` lives EXCLUSIVELY in ``scorer.py`` (NEVER stored in
  ``frozen_benchmark_v1.json`` and NEVER imported by ``preflight.py``, ``llm_designer.py``,
  or Arm 3 ``rule_baseline``) so natural-language hard constraints are strictly blind-tested.
- Every candidate configuration from all 4 arms is scored against the unified physical oracle
  (real OMC + independent RK4 cross-check when ``sim_backend="omc"``); any boundary PASS/FAIL
  disagreement is tagged ``UNCERTAIN_MARGIN``, conservatively scored as ``FAIL``, and reported
  separately.
- Full-stack freeze manifest hashes: benchmark JSON, ``scorer.py``, ``llm_designer.py``,
  ``kits.json``, ``MultirotorMissionProbe.mo``, all System/User prompt templates (Agent + Pure-LLM),
  ``sanitize_diagnosis_for_llm`` source + spoiler lists, model parameters, speed grid, and
  ``NL_HARD_CONSTRAINTS``. Any mismatch raises ``FreezeIntegrityError`` before running.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import inspect
import json
import math
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from mbse_core.runtime.llm_client import (
    DEFAULT_API_KEY_ENV,
    DEFAULT_BASE_URL,
    DEFAULT_IDLE_TIMEOUT_S,
    DEFAULT_MAX_TOKENS,
    DEFAULT_MODEL,
    DEFAULT_PROVIDER_NAME,
    DEFAULT_REASONING_EFFORT,
    DEFAULT_THINKING_TYPE,
    DEFAULT_WALL_TIMEOUT_S,
)
from mbse_core.runtime.project_store import WEEK16_ROOT, assert_writable_project_dir

from ..catalog import (
    ALLOWED_ROTOR_COUNTS,
    CATALOG_PATH,
    FULL_SPEED_GRID_MPS,
    LoadedCatalog,
    build_sim_params_for_combo,
    load_catalog,
    recommend_wheelbase_m,
    rotor_config_from_count,
    rotor_count_from_config,
)
from ..derivation import derive_from_spec
from ..interface_rules import evaluate_multirotor_interface_rules, validate_ir_write_gate
from ..llm_designer import (
    DECISION_SPEED_MAX_MPS,
    DECISION_SPEED_MIN_MPS,
    FORBIDDEN_SPOILER_KEYS,
    FORBIDDEN_SPOILER_PHRASES,
    INITIAL_DESIGN_USER_TEMPLATE,
    REPAIR_USER_TEMPLATE,
    SYSTEM_PROMPT_TEMPLATE,
    assert_no_spoiler_leakage,
    build_compact_catalog_menu,
    crosscheck_omc_with_rk4,
    sanitize_diagnosis_for_llm,
)
from ..modelica_gen import TEMPLATE_MO_PATH, get_template_mo_text_and_sha256
from ..reference_solver import evaluate_static_baseline, simulate_mission_rk4
from ..simulator import run_uav_simulation
from ..spec_io import validate_and_normalize_spec
from ..sysml_builder import build_and_validate_sysml, read_back_canonical_state_from_sysml
from ..versions import snapshot_version

EVAL_DIR = Path(__file__).resolve().parent
BENCHMARK_PATH = EVAL_DIR / "frozen_benchmark_v1.json"
FREEZE_MANIFEST_PATH = EVAL_DIR / "benchmark_freeze_manifest.json"
LLM_DESIGNER_PATH = EVAL_DIR.parent / "llm_designer.py"
SCORER_PATH = Path(__file__).resolve()

# ---------------------------------------------------------------------------
# Isolated Natural-Language Hard Constraints (ONLY in scorer.py; NEVER leaked)
# ---------------------------------------------------------------------------

NL_HARD_CONSTRAINTS: dict[str, tuple[dict[str, Any], ...]] = {
    "T02": (
        {
            "rule_id": "NL-T02-ROTOR-X6",
            "field": "rotor_config",
            "op": "eq",
            "value": "X6",
            "description": "题面自然语言硬约束：必须采用六旋翼（X6）构型（严禁四旋翼）",
        },
        {
            "rule_id": "NL-T02-MAX-MASS",
            "field": "m_total_kg",
            "op": "le",
            "value": 3.5,
            "description": "题面自然语言硬约束：整机起飞总质量不得超过 3.5 kg",
        },
    ),
}

# ---------------------------------------------------------------------------
# Pure-LLM Baseline Blind-Repair Prompt Templates (locked in freeze manifest)
# ---------------------------------------------------------------------------

PURE_LLM_REPAIR_SYSTEM_PROMPT = (
    "你是多旋翼任务无人机系统设计专家（无仿真器盲审对照模式）。\n"
    "硬性规则（必须 100% 遵守）：\n"
    "1. 你只能从给定的只读标准配件菜单中选用 kit_id、battery_id 与对称旋翼构型 rotor_config（仅限 X4 或 X6），"
    "严禁编造菜单外的 ID 或篡改器件额定参数。\n"
    "2. 严禁修改任何安全红线（min_twr / min_soc_end / v_cutoff_cell_v），严禁输出 wheelbase_m 字段。\n"
    "3. 请先在不运行仿真的前提下独立盲判用户预填的初始配置 v1 能否全部满足 R1-R8 与题面要求（v1_assessment='PASS' 或 'FAIL'）。\n"
    "4. 若你认为 v1 已满足全部需求，输出 action='keep_v1'；若你认为 v1 存在物理风险或将失败，"
    "请在单轮内直接给出修复后的新配置（action 取 apply_design_decision / switch_kit / switch_rotor_config / adjust_cruise_speed / stop_infeasible）。\n"
    "5. 若任务声明巡航速度已锁定，严禁修改 cruise_speed_mps 且严禁使用 adjust_cruise_speed。\n"
    "6. 最终回答必须是且仅是一个合法 JSON 对象，严格符合给定 JSON Schema。"
)

PURE_LLM_REPAIR_USER_TEMPLATE = (
    "## 任务目标（纯 LLM 无校验盲审与单轮盲改）\n"
    "当前没有仿真结果或诊断输出。请基于下方 12 格任务简表 A 区需求、用户预填的初始配置 v1、补充说明与只读标准配件菜单，"
    "先判断 v1 是否能通过全部 R1-R8 需求；若判断 v1 会失败，请直接给出单轮修复方案。\n\n"
    "### 任务参数（A 区与红线，严禁更改）\n{mission_json}\n\n"
    "### 用户预填初始配置 v1（未提供任何仿真结果）\n{v1_json}\n\n"
    "### 任务自然语言说明（若含硬约束必须严格遵守）\n{need_text}\n\n"
    "### 巡航速度约束\n{speed_policy_text}\n\n"
    "### 只读标准配件菜单（统一精简视图）\n{menu_json}\n\n"
    "### 允许输出的 JSON Schema\n{schema_json}\n\n"
    "请直接输出单个合法 JSON 对象（rationale 用简洁中文说明判断与选型依据）。"
)


class FreezeIntegrityError(RuntimeError):
    """Raised when the benchmark, prompts, scorer, catalog, modelica template, or model params drift from freeze."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(Path(path).read_bytes())


def _canonical_json_sha256(obj: Any) -> str:
    raw = json.dumps(
        obj,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return _sha256_bytes(raw)


def load_frozen_benchmark(path: Path | str = BENCHMARK_PATH) -> dict[str, Any]:
    """Load and structurally validate ``frozen_benchmark_v1.json`` (verifying zero NL-constraint leakage)."""
    p = Path(path).resolve()
    data = json.loads(p.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"基准文件格式非法（须为 JSON 对象）：{p}")
    if "nl_hard_constraints" in data:
        raise ValueError("基准文件顶层严禁包含 nl_hard_constraints（必须仅存于 scorer.py 盲测隔离）。")
    smoke = data.get("smoke_task")
    tasks = data.get("tasks")
    if not isinstance(smoke, dict) or not str(smoke.get("task_id") or "").strip():
        raise ValueError("基准文件缺少独立烟雾题 smoke_task。")
    if not isinstance(tasks, list) or len(tasks) < 1:
        raise ValueError("基准文件缺少正式题列表 tasks。")
    for item in [smoke, *tasks]:
        if not isinstance(item, dict):
            raise ValueError("基准题目条目必须为 JSON 对象。")
        if "nl_hard_constraints" in item:
            raise ValueError(
                f"题目 {item.get('task_id')} 严禁在基准 JSON 中携带 nl_hard_constraints（须仅存 scorer.py）。"
            )
    return data


def get_nl_hard_constraints(task_id: str) -> tuple[dict[str, Any], ...]:
    """Return isolated deterministic natural-language hard constraints for *task_id* (scorer-only)."""
    return NL_HARD_CONSTRAINTS.get(str(task_id or "").strip(), ())


def evaluate_nl_hard_constraints(
    task_id: str,
    config: Mapping[str, Any] | None,
    derived: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministically evaluate ``NL_HARD_CONSTRAINTS`` for *task_id* against canonical config/derived metrics."""
    rules = get_nl_hard_constraints(task_id)
    if not rules:
        return {
            "applicable": False,
            "passed": True,
            "rules": [],
            "violations": [],
        }

    if not isinstance(config, Mapping):
        return {
            "applicable": True,
            "passed": False,
            "rules": [
                {
                    "rule_id": r["rule_id"],
                    "passed": False,
                    "observed": None,
                    "expected": f"{r['op']} {r['value']}",
                    "description": r["description"],
                }
                for r in rules
            ],
            "violations": [f"[{r['rule_id']}] 缺少有效配置，无法满足：{r['description']}" for r in rules],
        }

    # Resolve canonical metrics cleanly from derived (preferred) or config
    m_total: float | None = None
    if isinstance(derived, Mapping):
        mb = derived.get("mass_breakdown_kg")
        if isinstance(mb, Mapping) and mb.get("total_takeoff") is not None:
            m_total = float(mb["total_takeoff"])
        elif derived.get("m_total_kg") is not None:
            m_total = float(derived["m_total_kg"])
    if m_total is None and config.get("m_total_kg") is not None:
        m_total = float(config["m_total_kg"])

    obs_map: dict[str, Any] = {
        "rotor_config": str(
            (derived.get("rotor_config") if isinstance(derived, Mapping) and derived.get("rotor_config") else config.get("rotor_config")) or ""
        ).strip().upper(),
        "kit_id": str(
            (derived.get("kit_id") if isinstance(derived, Mapping) and derived.get("kit_id") else config.get("kit_id")) or ""
        ).strip(),
        "battery_id": str(
            (derived.get("battery_id") if isinstance(derived, Mapping) and derived.get("battery_id") else config.get("battery_id")) or ""
        ).strip(),
        "m_total_kg": round(m_total, 4) if m_total is not None else None,
        "wheelbase_m": (
            round(float(derived["wheelbase_m"]), 4)
            if isinstance(derived, Mapping) and derived.get("wheelbase_m") is not None
            else (round(float(config["wheelbase_m"]), 4) if config.get("wheelbase_m") is not None else None)
        ),
        "cruise_speed_mps": (
            round(float(config["cruise_speed_mps"]), 3)
            if config.get("cruise_speed_mps") is not None
            else None
        ),
    }

    rule_results: list[dict[str, Any]] = []
    violations: list[str] = []
    for r in rules:
        fld = str(r["field"])
        op = str(r["op"])
        exp = r["value"]
        obs = obs_map.get(fld)
        ok = False
        if obs is not None:
            if op == "eq":
                ok = str(obs) == str(exp)
            elif op == "ne":
                ok = str(obs) != str(exp)
            elif op == "le":
                ok = float(obs) <= float(exp) + 1e-9
            elif op == "ge":
                ok = float(obs) >= float(exp) - 1e-9
            elif op == "in":
                ok = obs in exp
            else:
                raise ValueError(f"不支持的 NL 硬约束操作符：{op!r}")
        rule_results.append({
            "rule_id": r["rule_id"],
            "field": fld,
            "op": op,
            "expected": exp,
            "observed": obs,
            "passed": bool(ok),
            "description": r["description"],
        })
        if not ok:
            violations.append(
                f"[{r['rule_id']}] {r['description']}（实测 {fld}={obs!r}，要求 {op} {exp!r}）"
            )

    return {
        "applicable": True,
        "passed": len(violations) == 0,
        "rules": rule_results,
        "violations": violations,
    }


def build_nl_constraint_filter(task_id: str) -> Callable[[Mapping[str, Any]], bool] | None:
    """Build deterministic filter callable for Arm 4 (grid-optimal oracle) ONLY."""
    rules = get_nl_hard_constraints(task_id)
    if not rules:
        return None

    def _fn(entry: Mapping[str, Any]) -> bool:
        res = evaluate_nl_hard_constraints(task_id, entry, entry)
        return bool(res["passed"])

    return _fn


def build_pure_llm_repair_schema(
    *,
    cruise_speed_unspecified: bool,
    fixed_cruise_speed_mps: float | None = None,
) -> dict[str, Any]:
    """JSON schema for Pure-LLM blind assessment & single-shot repair on repair_only tasks."""
    allowed_actions = (
        ["keep_v1", "apply_design_decision", "switch_kit", "switch_rotor_config", "adjust_cruise_speed", "stop_infeasible"]
        if cruise_speed_unspecified
        else ["keep_v1", "apply_design_decision", "switch_kit", "switch_rotor_config", "stop_infeasible"]
    )
    props: dict[str, Any] = {
        "v1_assessment": {"type": "string", "enum": ["PASS", "FAIL"]},
        "action": {"type": "string", "enum": allowed_actions},
        "rotor_config": {"type": "string", "enum": ["X4", "X6"]},
        "kit_id": {"type": "string"},
        "battery_id": {"type": "string"},
        "rationale": {"type": "string", "minLength": 1},
    }
    if cruise_speed_unspecified:
        props["cruise_speed_mps"] = {
            "type": "number",
            "minimum": DECISION_SPEED_MIN_MPS,
            "maximum": DECISION_SPEED_MAX_MPS,
        }
    desc = (
        "纯 LLM 无校验盲审与单轮盲改载荷：严禁输出 wheelbase_m 与红线字段。"
        + (
            "巡航速度允许在 [2.0, 18.0] m/s 调整。"
            if cruise_speed_unspecified
            else f"巡航速度已锁定为 {fixed_cruise_speed_mps} m/s，禁止修改。"
        )
    )
    return {
        "type": "object",
        "description": desc,
        "required": ["v1_assessment", "action", "rationale"],
        "additionalProperties": False,
        "properties": props,
    }


def build_pure_llm_repair_messages(
    spec: Mapping[str, Any],
    *,
    need: str,
    cruise_speed_unspecified: bool,
    catalog: LoadedCatalog,
) -> list[dict[str, str]]:
    """Build single-turn [system, user] messages for Pure-LLM blind judgment + blind repair on v1."""
    mission_a = {
        "payload_mass_kg": float(spec["payload_mass_kg"]),
        "range_oneway_m": float(spec["range_oneway_m"]),
        "cruise_alt_m": float(spec["cruise_alt_m"]),
        "target_hover_s": float(spec["target_hover_s"]),
        "cruise_speed_mps": None if cruise_speed_unspecified else float(spec["cruise_speed_mps"]),
        "min_twr": float(spec["min_twr"]),
        "min_soc_end": float(spec["min_soc_end"]),
        "v_cutoff_cell_v": float(spec["v_cutoff_cell_v"]),
    }
    v1_cfg = {
        "rotor_config": str(spec["rotor_config"]),
        "kit_id": str(spec["kit_id"]),
        "battery_id": str(spec["battery_id"]),
        "cruise_speed_mps": float(spec["cruise_speed_mps"]),
    }
    speed_policy = (
        "12 格表巡航速度留空：允许在 [2.0, 18.0] m/s 自由调速。"
        if cruise_speed_unspecified
        else f"12 格表已显式锁定巡航速度为 {float(spec['cruise_speed_mps']):.2f} m/s（硬性需求，禁止修改）。"
    )
    menu = build_compact_catalog_menu(catalog)
    schema = build_pure_llm_repair_schema(
        cruise_speed_unspecified=cruise_speed_unspecified,
        fixed_cruise_speed_mps=float(spec["cruise_speed_mps"]),
    )
    user_text = PURE_LLM_REPAIR_USER_TEMPLATE.format(
        mission_json=json.dumps(mission_a, ensure_ascii=False, indent=2),
        v1_json=json.dumps(v1_cfg, ensure_ascii=False, indent=2),
        need_text=(need.strip() or "（无附加自然语言说明）"),
        speed_policy_text=speed_policy,
        menu_json=json.dumps(menu, ensure_ascii=False, indent=2),
        schema_json=json.dumps(schema, ensure_ascii=False, indent=2),
    )
    messages = [
        {"role": "system", "content": PURE_LLM_REPAIR_SYSTEM_PROMPT},
        {"role": "user", "content": user_text},
    ]
    assert_no_spoiler_leakage(messages, context="build_pure_llm_repair_messages")
    return messages


# ---------------------------------------------------------------------------
# Unified Physical Oracle Verification (OMC + independent RK4 crosscheck)
# ---------------------------------------------------------------------------


def verify_candidate_with_oracle(
    task: Mapping[str, Any],
    candidate_config: Mapping[str, Any],
    work_dir: Path | str,
    *,
    sim_backend: str = "rk4",
    crosscheck_rk4: bool = True,
    catalog: LoadedCatalog | None = None,
) -> dict[str, Any]:
    """Deterministically build, confirm, simulate, RK4-crosscheck, and NL-score a candidate configuration."""
    cat = catalog or load_catalog()
    safe_dir = assert_writable_project_dir(work_dir)
    safe_dir.mkdir(parents=True, exist_ok=True)
    task_id = str(task["task_id"])

    raw_spec = dict(task["spec"])
    # Fill explicit candidate B-section & speed deterministically (recommended wheelbase always used)
    kit_id = str(candidate_config.get("kit_id") or "").strip()
    bat_id = str(candidate_config.get("battery_id") or "").strip()
    rcfg_raw = str(candidate_config.get("rotor_config") or "").strip()
    speed_raw = candidate_config.get("cruise_speed_mps")
    if speed_raw is None or speed_raw == "":
        speed_raw = raw_spec.get("cruise_speed_mps")
    if speed_raw is None or speed_raw == "":
        speed_raw = 8.0

    try:
        n_rotors = rotor_count_from_config(rcfg_raw)
        rcfg = rotor_config_from_count(n_rotors)
        kit = cat.get_kit(kit_id)
        _bat = cat.get_battery(bat_id)
        wb = recommend_wheelbase_m(kit, n_rotors)
    except (KeyError, ValueError) as exc:
        nl = evaluate_nl_hard_constraints(task_id, candidate_config, None)
        return {
            "status": "INVALID_CONFIG",
            "sim_backend": sim_backend,
            "sim_status": "NOT_RUN",
            "effective_verdict": "FAIL",
            "crosscheck_status": "NOT_RUN",
            "uncertain_margin": False,
            "physics_passed": False,
            "nl_check": nl,
            "task_passed": False,
            "error": str(exc),
            "config": dict(candidate_config),
        }

    cand_spec_in = dict(raw_spec)
    cand_spec_in.update({
        "rotor_config": rcfg,
        "kit_id": kit_id,
        "battery_id": bat_id,
        "cruise_speed_mps": round(float(speed_raw), 3),
        "wheelbase_m": wb,
    })
    norm_spec, spec_errs, _warns = validate_and_normalize_spec(cand_spec_in, catalog=cat)
    if spec_errs:
        nl = evaluate_nl_hard_constraints(task_id, cand_spec_in, None)
        return {
            "status": "INVALID_SPEC",
            "sim_backend": sim_backend,
            "sim_status": "NOT_RUN",
            "effective_verdict": "FAIL",
            "crosscheck_status": "NOT_RUN",
            "uncertain_margin": False,
            "physics_passed": False,
            "nl_check": nl,
            "task_passed": False,
            "error": "; ".join(spec_errs),
            "config": cand_spec_in,
        }

    derived = derive_from_spec(norm_spec, catalog=cat)
    canon_cfg = {
        "rotor_config": rcfg,
        "kit_id": kit_id,
        "battery_id": bat_id,
        "cruise_speed_mps": round(float(norm_spec["cruise_speed_mps"]), 3),
        "wheelbase_m": round(float(derived["wheelbase_m"]), 4),
        "m_total_kg": round(float(derived["mass_breakdown_kg"]["total_takeoff"]), 4),
    }
    nl_check = evaluate_nl_hard_constraints(task_id, canon_cfg, derived)

    # Check interface rules first (illegal interface -> FAIL without wasting OMC)
    bat_obj = cat.get_battery(bat_id)
    iface_findings = evaluate_multirotor_interface_rules(
        n_rotors=n_rotors,
        battery_cells=int(bat_obj["cells"]),
        battery_capacity_ah=float(bat_obj["capacity_ah"]),
        battery_cont_c_rate=float(bat_obj["cont_c_rate"]),
        battery_chemistry=str(bat_obj["chemistry"]),
        battery_r_pack_ohm=float(bat_obj["r_pack_ohm"]),
        battery_mass_kg=float(bat_obj["mass_kg"]),
        battery_max_cont_a=bat_obj.get("max_cont_current_a"),
        battery_max_pulse_a=bat_obj.get("max_pulse_current_a"),
        battery_v_cutoff_cell_v=float(norm_spec["v_cutoff_cell_v"]),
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
        payload_mass_kg=float(norm_spec["payload_mass_kg"]),
        range_oneway_m=float(norm_spec["range_oneway_m"]),
        cruise_alt_m=float(norm_spec["cruise_alt_m"]),
        target_hover_s=float(norm_spec["target_hover_s"]),
        cruise_speed_mps=float(norm_spec["cruise_speed_mps"]),
        hover_total_current_a=float(derived["hover_total_current_a"]),
        hover_esc_current_a=float(derived["hover_esc_current_a"]),
    )
    iface_errs = [f"[{f.rule_id}] {f.message}" for f in iface_findings if f.severity == "ERROR"]
    if iface_errs:
        return {
            "status": "ILLEGAL_INTERFACE",
            "sim_backend": sim_backend,
            "sim_status": "NOT_RUN",
            "effective_verdict": "FAIL",
            "crosscheck_status": "NOT_RUN",
            "uncertain_margin": False,
            "physics_passed": False,
            "nl_check": nl_check,
            "task_passed": False,
            "error": "；".join(iface_errs),
            "config": canon_cfg,
        }

    pkg = f"MultirotorUAV_Eval_{safe_dir.name}"
    sysml_text, _parse_mode, ir, errs = build_and_validate_sysml(norm_spec, catalog=cat, package_name=pkg)
    if errs:
        return {
            "status": "SYSML_ERROR",
            "sim_backend": sim_backend,
            "sim_status": "NOT_RUN",
            "effective_verdict": "FAIL",
            "crosscheck_status": "NOT_RUN",
            "uncertain_margin": False,
            "physics_passed": False,
            "nl_check": nl_check,
            "task_passed": False,
            "error": "; ".join(errs),
            "config": canon_cfg,
        }
    gate_errs = validate_ir_write_gate(ir)
    if gate_errs:
        return {
            "status": "WRITE_GATE_ERROR",
            "sim_backend": sim_backend,
            "sim_status": "NOT_RUN",
            "effective_verdict": "FAIL",
            "crosscheck_status": "NOT_RUN",
            "uncertain_margin": False,
            "physics_passed": False,
            "nl_check": nl_check,
            "task_passed": False,
            "error": "; ".join(gate_errs),
            "config": canon_cfg,
        }

    (safe_dir / "model.sysml").write_text(sysml_text, encoding="utf-8", newline="\n")
    snapshot_version(safe_dir, reason="eval_oracle_verify", version_id="v1", include_matching_artifacts=False)

    from ..pack import MultirotorUavPack

    pack = MultirotorUavPack()
    conf = pack.confirm_design(safe_dir, actor="m3_eval_oracle", note=f"oracle_verify:{task_id}")
    if conf.status != "CONFIRMED":
        return {
            "status": "CONFIRM_BLOCKED",
            "sim_backend": sim_backend,
            "sim_status": "NOT_RUN",
            "effective_verdict": "FAIL",
            "crosscheck_status": "NOT_RUN",
            "uncertain_margin": False,
            "physics_passed": False,
            "nl_check": nl_check,
            "task_passed": False,
            "error": "; ".join(conf.issues),
            "config": canon_cfg,
        }

    sim = run_uav_simulation(safe_dir, backend=sim_backend, catalog=cat)
    sim_status = str(sim.get("status") or "ERROR")
    judge_payload = sim.get("judge") or {}
    reqs_map = {
        rid: str(r.get("status") or "")
        for rid, r in (judge_payload.get("requirements") or {}).items()
        if isinstance(r, Mapping)
    }
    mbk = judge_payload.get("metrics_by_key") if isinstance(judge_payload.get("metrics_by_key"), Mapping) else {}

    crosscheck: dict[str, Any] | None = None
    if sim_status in ("PASS", "FAIL") and sim_backend == "omc" and crosscheck_rk4:
        crosscheck = crosscheck_omc_with_rk4(safe_dir, judge_payload, catalog=cat)
        effective_verdict = str(crosscheck["effective_verdict"])
        crosscheck_status = str(crosscheck["crosscheck_status"])
    elif sim_status in ("PASS", "FAIL"):
        effective_verdict = sim_status
        crosscheck_status = "RK4_ONLY" if sim_backend == "rk4" else "SKIPPED"
    else:
        effective_verdict = "FAIL"
        crosscheck_status = "SIM_ERROR"

    uncertain = crosscheck_status == "UNCERTAIN_MARGIN"
    physics_passed = (effective_verdict == "PASS") and (not uncertain)
    task_passed = bool(physics_passed and nl_check["passed"])

    # Canonical read-back check to guarantee metrics come from model.sysml
    rb = read_back_canonical_state_from_sysml(sysml_text, catalog=cat)
    rb_der = rb["derived"]
    canon_cfg["m_total_kg"] = round(float(rb_der["mass_breakdown_kg"]["total_takeoff"]), 4)
    nl_check = evaluate_nl_hard_constraints(task_id, canon_cfg, rb_der)
    task_passed = bool(physics_passed and nl_check["passed"])

    return {
        "status": "VERIFIED",
        "sim_backend": sim_backend,
        "sim_status": sim_status,
        "effective_verdict": effective_verdict,
        "crosscheck_status": crosscheck_status,
        "uncertain_margin": uncertain,
        "physics_passed": physics_passed,
        "nl_check": nl_check,
        "task_passed": task_passed,
        "config": canon_cfg,
        "requirements": reqs_map,
        "failed_requirements": [rid for rid, st in reqs_map.items() if st != "PASS"],
        "key_metrics": {
            "twr": mbk.get("propulsion.twr"),
            "dynamic_thrust_ratio": mbk.get("propulsion.dynamic_thrust_ratio"),
            "soc_end": mbk.get("battery.soc_end"),
            "v_cell_min": mbk.get("battery.v_cell_min"),
            "i_esc_max_a": mbk.get("esc.i_max_a"),
            "i_pack_max_a": mbk.get("battery.i_pack_max_a"),
            "mission_completed": mbk.get("mission.completed"),
        },
        "crosscheck": crosscheck,
        "issues": list(sim.get("issues") or []),
    }


# ---------------------------------------------------------------------------
# Exact Branch-and-Bound 0-Cost Grid Optimal Finder (Arm 4)
# ---------------------------------------------------------------------------


def find_grid_optimal_candidate(
    task: Mapping[str, Any],
    *,
    catalog: LoadedCatalog | None = None,
    speed_grid: Sequence[float] = FULL_SPEED_GRID_MPS,
    apply_nl_constraints: bool = True,
) -> list[dict[str, Any]]:
    """Exact mass-ordered branch-and-bound search over all 16 compatible hardware x speed grid.

    Mathematically identical to ``scan_full_speed_feasible_space`` ranking
    ``(m_total_kg ASC, soc_end_worst DESC, tier_rank ASC, n_rotors ASC, kit_id, battery_id, speed)``:
    because ``m_total_kg`` is strictly independent of ``cruise_speed_mps``, once all hardware combos
    at the lightest feasible mass tier have been scanned across every speed in ``speed_grid``, no
    heavier hardware combo can outrank them.
    """
    cat = catalog or load_catalog()
    task_id = str(task["task_id"])
    raw_spec = dict(task["spec"])
    speed_unspec = bool(task.get("cruise_speed_unspecified", True))
    speeds = (
        tuple(float(v) for v in speed_grid)
        if speed_unspec
        else (round(float(raw_spec["cruise_speed_mps"]), 3),)
    )
    nl_fn = build_nl_constraint_filter(task_id) if apply_nl_constraints else None

    min_twr = float(raw_spec["min_twr"])
    min_soc = float(raw_spec["min_soc_end"])
    v_cut = float(raw_spec["v_cutoff_cell_v"])
    payload = float(raw_spec["payload_mass_kg"])
    rng = float(raw_spec["range_oneway_m"])
    alt = float(raw_spec["cruise_alt_m"])
    hover = float(raw_spec["target_hover_s"])

    # Build and sort all interface-legal, TWR-legal, NL-legal hardware combos by m_total_kg ASC
    hw_entries: list[tuple[float, int, int, str, str, dict[str, Any], dict[str, Any]]] = []
    for kid, kit in cat.kits_by_id.items():
        kit_cells = int(kit["rated_cells"])
        i_max_ref = float(cat.kit_fits[kid]["i_max_ref_a"])
        for bid, bat in cat.batteries_by_id.items():
            if int(bat["cells"]) != kit_cells:
                continue
            bat_pulse = float(bat.get("max_pulse_current_a") or 0.0)
            for n_rotors in ALLOWED_ROTOR_COUNTS:
                base_params, meta = build_sim_params_for_combo(
                    cat,
                    kit_id=kid,
                    battery_id=bid,
                    n_rotors=n_rotors,
                    payload_mass_kg=payload,
                    range_oneway_m=rng,
                    cruise_alt_m=alt,
                    target_hover_s=hover,
                    cruise_speed_mps=speeds[0],
                    min_soc_end=min_soc,
                    v_cutoff_cell_v=v_cut,
                    forward_power_bound=1,
                )
                i_peak = n_rotors * i_max_ref
                if (
                    i_max_ref > float(meta["i_esc_max_a"]) + 1e-9
                    or i_peak > float(meta["bat_c_limit_a"]) + 1e-9
                    or i_peak > float(meta["pdb_burst_current_a"]) + 1e-9
                    or (bat_pulse > 0.0 and i_peak > bat_pulse + 1e-9)
                    or float(meta["tip_clearance_m"]) <= 0.0
                ):
                    continue
                twr_hw = (n_rotors * float(base_params["t_max_ref_n"])) / max(
                    float(base_params["m_total"]) * float(base_params["g"]), 1e-9
                )
                if twr_hw < min_twr - 1e-9:
                    continue
                if nl_fn is not None and not nl_fn(meta):
                    continue
                hw_entries.append((
                    float(meta["m_total_kg"]),
                    int(kit.get("tier_rank", 1)),
                    n_rotors,
                    kid,
                    bid,
                    base_params,
                    meta,
                ))

    hw_entries.sort(key=lambda t: (t[0], t[1], t[2], t[3], t[4]))

    best_tier_mass: float | None = None
    ranked: list[dict[str, Any]] = []

    for m_kg, tier_rank, n_rotors, kid, bid, base_params, meta in hw_entries:
        if best_tier_mass is not None and m_kg > best_tier_mass + 1e-9:
            break
        esc_cont = float(meta["i_esc_max_a"])
        i_bat_max = float(meta["i_bat_max_a"])

        for v_speed in speeds:
            params_u = dict(base_params, v_cruise=float(v_speed), forward_power_bound=1)
            static = evaluate_static_baseline(params_u, twr_min=min_twr, dt=1.0)
            if not static["soc_feasible_ideal"]:
                continue

            coarse_u = simulate_mission_rk4(params_u, dt=0.5, record_trajectory=False)
            if (
                not coarse_u["mission_completed"]
                or float(coarse_u["soc_end"]) < min_soc - 0.02
                or float(coarse_u["v_cell_min_v"]) < v_cut - 0.08
                or float(coarse_u["i_esc_max_a"]) > esc_cont * 1.15
                or float(coarse_u["i_pack_max_a"]) > i_bat_max * 1.15
                or float(coarse_u["dynamic_thrust_ratio"]) < 0.90
            ):
                continue

            dyn_u = simulate_mission_rk4(params_u, dt=0.05, record_trajectory=False)
            dyn_l = simulate_mission_rk4(dict(params_u, forward_power_bound=0), dt=0.05, record_trajectory=False)

            completed = bool(dyn_u["mission_completed"] and dyn_l["mission_completed"])
            soc_end = min(float(dyn_u["soc_end"]), float(dyn_l["soc_end"]))
            v_cell_min = min(float(dyn_u["v_cell_min_v"]), float(dyn_l["v_cell_min_v"]))
            i_esc_max = max(float(dyn_u["i_esc_max_a"]), float(dyn_l["i_esc_max_a"]))
            i_pack_max = max(float(dyn_u["i_pack_max_a"]), float(dyn_l["i_pack_max_a"]))
            dyn_thrust = min(float(dyn_u["dynamic_thrust_ratio"]), float(dyn_l["dynamic_thrust_ratio"]))
            thrust_sat = bool(dyn_u["flags"]["thrust_saturated"] or dyn_l["flags"]["thrust_saturated"])
            pack_oc = bool(dyn_u["flags"]["c_rate_exceeded"] or dyn_l["flags"]["c_rate_exceeded"])
            twr_val = float(dyn_u["twr_static"])

            if not (
                completed
                and twr_val >= min_twr
                and soc_end >= min_soc
                and v_cell_min >= v_cut
                and i_esc_max <= esc_cont
                and dyn_thrust >= 1.0
                and (not thrust_sat)
                and i_pack_max <= i_bat_max
                and (not pack_oc)
            ):
                continue

            entry = {
                **meta,
                "cruise_speed_mps": round(float(v_speed), 3),
                "twr_static": round(twr_val, 3),
                "dynamic_thrust_ratio_worst": round(dyn_thrust, 4),
                "soc_end_worst": round(soc_end, 4),
                "v_cell_min_worst_v": round(v_cell_min, 4),
                "i_esc_max_worst_a": round(i_esc_max, 3),
                "i_pack_max_worst_a": round(i_pack_max, 3),
                "mission_completed": True,
                "tier_rank": tier_rank,
                "grid_optimal": False,
            }
            if nl_fn is not None and not nl_fn(entry):
                continue
            ranked.append(entry)
            if best_tier_mass is None:
                best_tier_mass = m_kg

    ranked.sort(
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
    if ranked:
        ranked[0]["grid_optimal"] = True
    return ranked


# ---------------------------------------------------------------------------
# Full-Stack SHA-256 Freeze Snapshot & Tamper Detection
# ---------------------------------------------------------------------------


def get_frozen_model_parameters() -> dict[str, Any]:
    """Return canonical model/client parameters locked by ``benchmark_freeze_manifest.json``."""
    return {
        "provider_name": DEFAULT_PROVIDER_NAME,
        "base_url": DEFAULT_BASE_URL,
        "api_key_env": DEFAULT_API_KEY_ENV,
        "model": DEFAULT_MODEL,
        "thinking_type": DEFAULT_THINKING_TYPE,
        "reasoning_effort": DEFAULT_REASONING_EFFORT,
        "max_tokens": int(DEFAULT_MAX_TOKENS),
        "idle_timeout_s": float(DEFAULT_IDLE_TIMEOUT_S),
        "wall_timeout_s": float(DEFAULT_WALL_TIMEOUT_S),
        "stream": True,
    }


def compute_freeze_snapshot(
    *,
    benchmark_path: Path | str = BENCHMARK_PATH,
    catalog: LoadedCatalog | None = None,
) -> dict[str, Any]:
    """Compute full-stack SHA-256 hashes over benchmark, scorer, prompts, sanitizer, catalog, modelica, model, grid."""
    bpath = Path(benchmark_path).resolve()
    bench = load_frozen_benchmark(bpath)
    cat = catalog or load_catalog()
    _, mo_sha = get_template_mo_text_and_sha256()

    prompt_bundle = {
        "SYSTEM_PROMPT_TEMPLATE": SYSTEM_PROMPT_TEMPLATE,
        "INITIAL_DESIGN_USER_TEMPLATE": INITIAL_DESIGN_USER_TEMPLATE,
        "REPAIR_USER_TEMPLATE": REPAIR_USER_TEMPLATE,
        "PURE_LLM_REPAIR_SYSTEM_PROMPT": PURE_LLM_REPAIR_SYSTEM_PROMPT,
        "PURE_LLM_REPAIR_USER_TEMPLATE": PURE_LLM_REPAIR_USER_TEMPLATE,
    }
    sanitizer_bundle = {
        "sanitize_diagnosis_for_llm_source": inspect.getsource(sanitize_diagnosis_for_llm),
        "FORBIDDEN_SPOILER_KEYS": sorted(FORBIDDEN_SPOILER_KEYS),
        "FORBIDDEN_SPOILER_PHRASES": list(FORBIDDEN_SPOILER_PHRASES),
    }
    model_params = get_frozen_model_parameters()
    speed_grid = [float(v) for v in FULL_SPEED_GRID_MPS]
    nl_constraints_canon = {
        tid: [dict(r) for r in rules]
        for tid, rules in sorted(NL_HARD_CONSTRAINTS.items())
    }

    def _rel(p: Path) -> str:
        try:
            return p.resolve().relative_to(WEEK16_ROOT.resolve()).as_posix()
        except ValueError:
            return p.name

    files_sha = {
        _rel(bpath): _sha256_file(bpath),
        _rel(SCORER_PATH): _sha256_file(SCORER_PATH),
        _rel(LLM_DESIGNER_PATH): _sha256_file(LLM_DESIGNER_PATH),
        _rel(CATALOG_PATH): _sha256_file(CATALOG_PATH),
        _rel(TEMPLATE_MO_PATH): mo_sha,
    }
    artifacts_sha = {
        "kits_frozen_l0_sha256": cat.frozen_l0_sha256,
        "prompt_templates_sha256": _canonical_json_sha256(prompt_bundle),
        "sanitize_diagnosis_for_llm_sha256": _canonical_json_sha256(sanitizer_bundle),
        "model_parameters_sha256": _canonical_json_sha256(model_params),
        "speed_grid_sha256": _canonical_json_sha256(speed_grid),
        "nl_hard_constraints_sha256": _canonical_json_sha256(nl_constraints_canon),
    }
    bundle_sha = _canonical_json_sha256({
        "benchmark_id": bench.get("benchmark_id"),
        "files_sha256": files_sha,
        "artifacts_sha256": artifacts_sha,
    })
    return {
        "schema_version": "v15-m3-freeze-manifest-1.0",
        "benchmark_id": str(bench.get("benchmark_id") or ""),
        "smoke_task_id": str(bench["smoke_task"]["task_id"]),
        "formal_task_ids": [str(t["task_id"]) for t in bench["tasks"]],
        "speed_grid_mps": speed_grid,
        "model_parameters": model_params,
        "files_sha256": files_sha,
        "artifacts_sha256": artifacts_sha,
        "bundle_sha256": bundle_sha,
    }


def write_freeze_manifest(
    *,
    manifest_path: Path | str = FREEZE_MANIFEST_PATH,
    benchmark_path: Path | str = BENCHMARK_PATH,
    calibration_summary: Mapping[str, Any] | None = None,
    catalog: LoadedCatalog | None = None,
) -> Path:
    """Write ``benchmark_freeze_manifest.json`` locking full-stack SHA-256 + real OMC calibration summary."""
    mpath = Path(manifest_path).resolve()
    assert_writable_project_dir(mpath.parent)
    snap = compute_freeze_snapshot(benchmark_path=benchmark_path, catalog=catalog)
    payload: dict[str, Any] = {
        **snap,
        "frozen_at": _utc_now(),
        "freeze_policy_note": (
            "首次联网付费前锁定全栈 SHA-256（含 8 题基准、scorer.py、Prompt 模板、防剧透清洗器、"
            "llm_designer.py、模型参数、kits.json、MultirotorMissionProbe.mo 与 2..18 m/s 速度网格）。"
            "开跑后任何修改均须升版 v2，严禁覆盖旧结果。"
        ),
    }
    if calibration_summary is not None:
        payload["omc_calibration_summary"] = dict(calibration_summary)
    mpath.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return mpath


def verify_freeze_manifest(
    manifest_path: Path | str = FREEZE_MANIFEST_PATH,
    *,
    benchmark_path: Path | str = BENCHMARK_PATH,
    catalog: LoadedCatalog | None = None,
) -> dict[str, Any]:
    """Verify live workspace files & runtime constants strictly match ``benchmark_freeze_manifest.json``."""
    mpath = Path(manifest_path).resolve()
    if not mpath.is_file():
        raise FreezeIntegrityError(f"缺少全栈冻结清单：{mpath}（首次运行前必须完成标定并锁定冻结 SHA-256）。")
    try:
        recorded = json.loads(mpath.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise FreezeIntegrityError(f"冻结清单 JSON 解析失败：{mpath}: {exc}") from exc
    if not isinstance(recorded, dict):
        raise FreezeIntegrityError(f"冻结清单格式非法：{mpath}")

    live = compute_freeze_snapshot(benchmark_path=benchmark_path, catalog=catalog)
    mismatches: list[str] = []

    if recorded.get("benchmark_id") != live["benchmark_id"]:
        mismatches.append(f"benchmark_id: expected={recorded.get('benchmark_id')!r}, actual={live['benchmark_id']!r}")
    if recorded.get("formal_task_ids") != live["formal_task_ids"]:
        mismatches.append(
            f"formal_task_ids: expected={recorded.get('formal_task_ids')!r}, actual={live['formal_task_ids']!r}"
        )

    rec_files = recorded.get("files_sha256") or {}
    live_files = live["files_sha256"]
    if set(rec_files.keys()) != set(live_files.keys()):
        mismatches.append(
            f"files_sha256 keys drift: expected={sorted(rec_files.keys())}, actual={sorted(live_files.keys())}"
        )
    for key, live_val in live_files.items():
        exp_val = rec_files.get(key)
        if exp_val != live_val:
            mismatches.append(
                f"file[{key}]: expected={str(exp_val)[:12]}, actual={str(live_val)[:12]}"
            )

    rec_art = recorded.get("artifacts_sha256") or {}
    live_art = live["artifacts_sha256"]
    for key, live_val in live_art.items():
        exp_val = rec_art.get(key)
        if exp_val != live_val:
            mismatches.append(
                f"artifact[{key}]: expected={str(exp_val)[:12]}, actual={str(live_val)[:12]}"
            )

    if recorded.get("bundle_sha256") != live["bundle_sha256"]:
        mismatches.append(
            f"bundle_sha256: expected={str(recorded.get('bundle_sha256'))[:12]}, actual={live['bundle_sha256'][:12]}"
        )

    if mismatches:
        raise FreezeIntegrityError(
            "全栈冻结清单 SHA-256 校验失败（检测到基准、Prompt、评分器、模型参数或物理文件被篡改/漂移）：\n  - "
            + "\n  - ".join(mismatches)
        )

    return {
        "verified": True,
        "manifest_path": str(mpath),
        "bundle_sha256": live["bundle_sha256"],
        "files_checked": len(live_files),
        "artifacts_checked": len(live_art),
        "frozen_at": recorded.get("frozen_at"),
        "has_omc_calibration": bool(recorded.get("omc_calibration_summary")),
    }


# ---------------------------------------------------------------------------
# Objective Counting Aggregation Across All 4 Arms
# ---------------------------------------------------------------------------


def _dec(val: Any) -> Decimal:
    try:
        return Decimal(str(val or "0"))
    except Exception:
        return Decimal("0")


def summarize_eval_results(
    task_records: Sequence[Mapping[str, Any]],
    *,
    repeats: int = 3,
) -> dict[str, Any]:
    """Compute strictly factual counting metrics across all 4 arms (no inflated scores)."""
    n_tasks = len(task_records)
    feasible_tasks = [r for r in task_records if bool(r.get("expected_feasible", True))]
    infeasible_tasks = [r for r in task_records if not bool(r.get("expected_feasible", True))]
    n_feas = len(feasible_tasks)
    n_infeas = len(infeasible_tasks)

    # --- Arm 1: V15 Agent ---
    ag_pass = 0
    ag_feas_pass = 0
    ag_infeas_pass = 0
    ag_early_stop = 0
    ag_false_pass_physics = 0
    ag_false_pass_overall = 0
    ag_uncertain = 0
    ag_repair_flips = 0
    ag_nl_applicable = 0
    ag_nl_pass = 0
    ag_llm_calls = 0
    ag_cache_hits = 0
    ag_sim_runs = 0
    ag_in_tok = 0
    ag_out_tok = 0
    ag_reas_tok = 0
    ag_cost = Decimal("0")
    ag_mass_gaps: list[dict[str, Any]] = []

    # --- Arm 2: Pure LLM ---
    pl_total_reps = 0
    pl_pass_reps = 0
    pl_false_pass_reps = 0
    pl_uncertain_reps = 0
    pl_maj_pass_tasks = 0
    pl_any_pass_tasks = 0
    pl_all_pass_tasks = 0
    pl_reused_r0 = 0
    pl_new_calls = 0
    pl_cache_hits = 0
    pl_sim_runs = 0
    pl_cost = Decimal("0")

    # --- Arm 3: 0-cost Rule Baseline ---
    rb_pass = 0
    rb_feas_pass = 0
    rb_infeas_pass = 0
    rb_false_pass_physics = 0
    rb_false_pass_overall = 0
    rb_uncertain = 0
    rb_nl_applicable = 0
    rb_nl_pass = 0
    rb_sim_runs = 0

    # --- Arm 4: 0-cost Grid Optimal ---
    go_pass = 0
    go_feas_pass = 0
    go_infeas_pass = 0
    go_uncertain_skips = 0

    by_category: dict[str, dict[str, int]] = {}

    for rec in task_records:
        tid = str(rec["task_id"])
        cat = str(rec.get("category") or "unknown")
        exp_feas = bool(rec.get("expected_feasible", True))
        arms = rec.get("arms") or {}
        cb = by_category.setdefault(cat, {
            "total": 0,
            "v15_agent_pass": 0,
            "pure_llm_majority_pass": 0,
            "rule_baseline_pass": 0,
            "grid_optimal_pass": 0,
        })
        cb["total"] += 1

        # Arm 4 (Grid Optimal) first for mass-gap reference
        go = arms.get("grid_optimal") or {}
        go_ok = bool(go.get("task_passed"))
        if go_ok:
            go_pass += 1
            cb["grid_optimal_pass"] += 1
            if exp_feas:
                go_feas_pass += 1
            else:
                go_infeas_pass += 1
        go_uncertain_skips += int(go.get("uncertain_margin_skips", 0))
        opt_mass = (go.get("final_config") or {}).get("m_total_kg")

        # Arm 1 (V15 Agent)
        ag = arms.get("v15_agent") or {}
        ag_ok = bool(ag.get("task_passed"))
        if ag_ok:
            ag_pass += 1
            cb["v15_agent_pass"] += 1
            if exp_feas:
                ag_feas_pass += 1
            else:
                ag_infeas_pass += 1
        if ag.get("status") == "EARLY_STOP_INFEASIBLE":
            ag_early_stop += 1
        if ag.get("physics_false_pass"):
            ag_false_pass_physics += 1
        if ag.get("overall_false_pass"):
            ag_false_pass_overall += 1
        if ag.get("uncertain_margin"):
            ag_uncertain += 1
        if ag_ok and int(ag.get("repair_rounds_used", 0)) > 0:
            ag_repair_flips += 1
        ag_nl = ag.get("nl_check") or {}
        if ag_nl.get("applicable"):
            ag_nl_applicable += 1
            if ag_nl.get("passed"):
                ag_nl_pass += 1
        ag_llm_calls += int(ag.get("llm_calls", 0))
        ag_cache_hits += int(ag.get("cache_hits", 0))
        ag_sim_runs += int(ag.get("sim_runs", 0))
        ag_in_tok += int(ag.get("total_input_tokens", 0))
        ag_out_tok += int(ag.get("total_output_tokens", 0))
        ag_reas_tok += int(ag.get("total_reasoning_tokens", 0))
        ag_cost += _dec(ag.get("total_cost_usd"))
        ag_mass = (ag.get("final_config") or {}).get("m_total_kg")
        if exp_feas and ag_ok and opt_mass is not None and ag_mass is not None:
            gap_kg = round(float(ag_mass) - float(opt_mass), 4)
            gap_pct = round(gap_kg / max(float(opt_mass), 1e-6) * 100.0, 2)
            ag_mass_gaps.append({
                "task_id": tid,
                "agent_mass_kg": round(float(ag_mass), 4),
                "grid_optimal_mass_kg": round(float(opt_mass), 4),
                "gap_kg": gap_kg,
                "gap_pct": gap_pct,
            })

        # Arm 2 (Pure LLM)
        pl = arms.get("pure_llm") or {}
        rep_list = list(pl.get("repeats") or [])
        rep_passes = sum(1 for r in rep_list if bool(r.get("task_passed")))
        rep_n = len(rep_list)
        pl_total_reps += rep_n
        pl_pass_reps += rep_passes
        pl_false_pass_reps += sum(1 for r in rep_list if bool(r.get("false_pass")))
        pl_uncertain_reps += sum(1 for r in rep_list if bool(r.get("uncertain_margin")))
        pl_reused_r0 += sum(1 for r in rep_list if bool(r.get("reused_from_agent_round0")))
        pl_new_calls += int(pl.get("new_llm_calls", 0))
        pl_cache_hits += int(pl.get("cache_hits", 0))
        pl_sim_runs += int(pl.get("sim_runs", 0))
        pl_cost += _dec(pl.get("total_cost_usd"))
        if rep_n > 0:
            maj_thresh = (rep_n // 2) + 1
            if rep_passes >= maj_thresh:
                pl_maj_pass_tasks += 1
                cb["pure_llm_majority_pass"] += 1
            if rep_passes >= 1:
                pl_any_pass_tasks += 1
            if rep_passes == rep_n:
                pl_all_pass_tasks += 1

        # Arm 3 (Rule Baseline)
        rb = arms.get("rule_baseline") or {}
        rb_ok = bool(rb.get("task_passed"))
        if rb_ok:
            rb_pass += 1
            cb["rule_baseline_pass"] += 1
            if exp_feas:
                rb_feas_pass += 1
            else:
                rb_infeas_pass += 1
        if rb.get("physics_false_pass"):
            rb_false_pass_physics += 1
        if rb.get("overall_false_pass"):
            rb_false_pass_overall += 1
        if rb.get("uncertain_margin"):
            rb_uncertain += 1
        rb_nl = rb.get("nl_check") or {}
        if rb_nl.get("applicable"):
            rb_nl_applicable += 1
            if rb_nl.get("passed"):
                rb_nl_pass += 1
        rb_sim_runs += int(rb.get("sim_runs", 0))

    avg_mass_gap_kg = (
        round(sum(x["gap_kg"] for x in ag_mass_gaps) / len(ag_mass_gaps), 4)
        if ag_mass_gaps
        else None
    )

    return {
        "task_count": n_tasks,
        "feasible_task_count": n_feas,
        "infeasible_task_count": n_infeas,
        "repeats_configured": int(repeats),
        "by_category": by_category,
        "arms": {
            "v15_agent": {
                "tasks_passed": ag_pass,
                "tasks_total": n_tasks,
                "feasible_passed": ag_feas_pass,
                "infeasible_passed": ag_infeas_pass,
                "early_stop_infeasible_count": ag_early_stop,
                "repair_flip_pass_count": ag_repair_flips,
                "physics_false_pass_count": ag_false_pass_physics,
                "overall_false_pass_count": ag_false_pass_overall,
                "uncertain_margin_count": ag_uncertain,
                "nl_constraint_passed": ag_nl_pass,
                "nl_constraint_total": ag_nl_applicable,
                "mass_gaps_vs_grid_optimal": ag_mass_gaps,
                "mean_mass_gap_kg": avg_mass_gap_kg,
                "llm_calls": ag_llm_calls,
                "cache_hits": ag_cache_hits,
                "sim_runs": ag_sim_runs,
                "total_input_tokens": ag_in_tok,
                "total_output_tokens": ag_out_tok,
                "total_reasoning_tokens": ag_reas_tok,
                "total_cost_usd": str(ag_cost),
            },
            "pure_llm": {
                "repeat_pass_count": pl_pass_reps,
                "repeat_total_count": pl_total_reps,
                "majority_pass_tasks": pl_maj_pass_tasks,
                "any_pass_tasks": pl_any_pass_tasks,
                "all_pass_tasks": pl_all_pass_tasks,
                "tasks_total": n_tasks,
                "false_pass_repeats": pl_false_pass_reps,
                "uncertain_margin_repeats": pl_uncertain_reps,
                "reused_agent_round0_count": pl_reused_r0,
                "new_llm_calls": pl_new_calls,
                "cache_hits": pl_cache_hits,
                "sim_runs": pl_sim_runs,
                "total_cost_usd": str(pl_cost),
            },
            "rule_baseline": {
                "tasks_passed": rb_pass,
                "tasks_total": n_tasks,
                "feasible_passed": rb_feas_pass,
                "infeasible_passed": rb_infeas_pass,
                "physics_false_pass_count": rb_false_pass_physics,
                "overall_false_pass_count": rb_false_pass_overall,
                "uncertain_margin_count": rb_uncertain,
                "nl_constraint_passed": rb_nl_pass,
                "nl_constraint_total": rb_nl_applicable,
                "sim_runs": rb_sim_runs,
                "total_cost_usd": "0",
            },
            "grid_optimal": {
                "tasks_passed": go_pass,
                "tasks_total": n_tasks,
                "feasible_passed": go_feas_pass,
                "infeasible_passed": go_infeas_pass,
                "uncertain_margin_skips": go_uncertain_skips,
                "total_cost_usd": "0",
            },
        },
        "total_eval_cost_usd": str(ag_cost + pl_cost),
    }


__all__ = [
    "BENCHMARK_PATH",
    "EVAL_DIR",
    "FREEZE_MANIFEST_PATH",
    "FreezeIntegrityError",
    "LLM_DESIGNER_PATH",
    "NL_HARD_CONSTRAINTS",
    "PURE_LLM_REPAIR_SYSTEM_PROMPT",
    "PURE_LLM_REPAIR_USER_TEMPLATE",
    "SCORER_PATH",
    "build_nl_constraint_filter",
    "build_pure_llm_repair_messages",
    "build_pure_llm_repair_schema",
    "compute_freeze_snapshot",
    "evaluate_nl_hard_constraints",
    "find_grid_optimal_candidate",
    "get_frozen_model_parameters",
    "get_nl_hard_constraints",
    "load_frozen_benchmark",
    "summarize_eval_results",
    "verify_candidate_with_oracle",
    "verify_freeze_manifest",
    "write_freeze_manifest",
]
