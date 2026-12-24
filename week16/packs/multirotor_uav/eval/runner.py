"""M3 4-arm benchmark evaluation runner & CLI (``v15 eval-m3 --mode mock|smoke|live|replay``).

Implements the locked M3 evaluation contract (``V15-M3-实施方案.md``):
- Single total budget ledger ``results/m3_eval/budget_policy.json`` (``project_name="m3_eval"``,
  ``max_cost_usd="10.00"``, ``max_requests=60``, ``max_output_tokens_per_req=393216``,
  ``bound_sysml_sha256=""``), storing slot receipts under ``budget_records/<task_id>/<arm>/``.
- 4-tuple cache key ``(task_id, arm, repeat_or_round_idx, req_sha12)`` preventing fake repeats
  and enabling 100% offline ``--mode replay`` verification with ZERO network calls.
- Mandatory full-stack SHA-256 freeze verification via ``verify_freeze_manifest`` before any run.
- 4 arms evaluated against the unified OMC + independent RK4 oracle:
  1. ``v15_agent``: full V15 Agent closed loop (0-round early stop + Round 0 + up to 3 repairs);
  2. ``pure_llm``: pure LLM without simulator x ``repeats`` (reuses Agent Round 0 as ``r1`` on
     the 4 free-selection feasible tasks; blind ``v1`` judgment + single-shot fix on ``T05/T06``;
     blind feasibility check on ``T07/T08``);
  3. ``rule_baseline``: 0-cost deterministic numeric rule-based baseline (strictly blind to
     natural-language ``need`` and ``NL_HARD_CONSTRAINTS``);
  4. ``grid_optimal``: 0-cost exhaustive ``2..18 m/s`` (step 1 m/s) mass-first / SOC-tie-break
     reference oracle.
- Automatically generates ``M3评测报告.md`` and ``eval_results.json`` preserving all failures.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import math
from pathlib import Path
import shutil
import sys
from typing import Any, Callable, Literal, Mapping, Sequence

from mbse_core.runtime.budget import (
    BudgetBlockedError,
    BudgetError,
    BudgetPolicy,
    inspect_budget,
    write_budget_policy,
)
from mbse_core.runtime.llm_client import (
    DEFAULT_API_KEY_ENV,
    DEFAULT_BASE_URL,
    DEFAULT_IDLE_TIMEOUT_S,
    DEFAULT_INPUT_USD_PER_M,
    DEFAULT_MAX_TOKENS,
    DEFAULT_MODEL,
    DEFAULT_OUTPUT_USD_PER_M,
    DEFAULT_REASONING_EFFORT,
    DEFAULT_THINKING_TYPE,
    DEFAULT_WALL_TIMEOUT_S,
    LlmCallResult,
    LlmClientError,
    LlmProviderConfig,
    LlmTransportError,
    LlmTransportResponse,
    OpenAICompatibleLlmClient,
)
from mbse_core.runtime.project_store import WEEK16_ROOT, assert_writable_project_dir

from ..catalog import (
    FULL_SPEED_GRID_MPS,
    LoadedCatalog,
    load_catalog,
    prove_task_infeasible_across_catalog,
    recommend_wheelbase_m,
    rotor_config_from_count,
    rotor_count_from_config,
    scan_full_speed_feasible_space,
)
from ..diagnoser import diagnose_uav_project
from ..llm_designer import (
    AUTO_LOOP_CONFIRM_ACTOR,
    AUTO_LOOP_CONFIRM_MODE,
    DECISION_SPEED_MAX_MPS,
    DECISION_SPEED_MIN_MPS,
    DEFAULT_MAX_REPAIR_ROUNDS,
    FORBIDDEN_REDLINE_KEYS,
    FORBIDDEN_WHEELBASE_KEYS,
    LlmCacheMissError,
    LlmResponseCache,
    build_initial_design_messages,
    crosscheck_omc_with_rk4,
    extract_json_object_from_text,
    invoke_llm_with_cache,
    run_uav_llm_design_loop,
    validate_llm_proposal,
)
from ..pack import MultirotorUavPack
from ..simulator import run_uav_simulation
from ..spec_io import SPEC_XLSX_FILENAME, TASK_TEXT_FILENAME, default_spec_values, validate_and_normalize_spec
from ..sysml_builder import read_back_canonical_state_from_sysml
from ..versions import apply_design_decision, current_version_id
from .scorer import (
    BENCHMARK_PATH,
    FREEZE_MANIFEST_PATH,
    FreezeIntegrityError,
    build_pure_llm_repair_messages,
    build_pure_llm_repair_schema,
    evaluate_nl_hard_constraints,
    find_grid_optimal_candidate,
    load_frozen_benchmark,
    summarize_eval_results,
    verify_candidate_with_oracle,
    verify_freeze_manifest,
)

DEFAULT_EVAL_OUT_DIR = WEEK16_ROOT / "results" / "m3_eval"
DEFAULT_EVAL_REPORT_PATH = WEEK16_ROOT / "M3评测报告.md"
DEFAULT_EVAL_MAX_COST_USD = Decimal("10.00")
DEFAULT_EVAL_MAX_REQUESTS = 60
DEFAULT_REPEATS = 3

EvalMode = Literal["mock", "smoke", "live", "replay"]


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _dec(raw: Any) -> Decimal:
    try:
        return Decimal(str(raw or "0"))
    except Exception:
        return Decimal("0")


def _eval_record_dirs_for_benchmark(benchmark: Mapping[str, Any]) -> tuple[str, ...]:
    """Enumerate leaf budget record directories ``budget_records/<task_id>/<arm>`` for all benchmark tasks."""
    task_ids = [str(benchmark["smoke_task"]["task_id"])] + [str(t["task_id"]) for t in benchmark["tasks"]]
    dirs: list[str] = []
    for tid in task_ids:
        for arm in ("v15_agent", "pure_llm"):
            dirs.append(f"budget_records/{tid}/{arm}")
    return tuple(dirs)


def build_eval_budget_policy(
    budget_dir: Path | str,
    benchmark: Mapping[str, Any],
    *,
    model: str = DEFAULT_MODEL,
    max_cost_usd: Decimal = DEFAULT_EVAL_MAX_COST_USD,
    max_requests: int = DEFAULT_EVAL_MAX_REQUESTS,
    max_output_tokens_per_req: int = DEFAULT_MAX_TOKENS,
    input_usd_per_m: Decimal = DEFAULT_INPUT_USD_PER_M,
    output_usd_per_m: Decimal = DEFAULT_OUTPUT_USD_PER_M,
    approval_note: str = "M3 eval single-ledger budget authorization",
    hours: float = 48.0,
) -> BudgetPolicy:
    """Build the spec-compliant single total ledger policy for ``results/m3_eval/budget_policy.json``."""
    bdir = Path(budget_dir).resolve()
    now = datetime.now(timezone.utc)
    return BudgetPolicy(
        budget_id=f"bgt-{bdir.name}-{now.strftime('%Y%m%d%H%M%S')}",
        project_name=bdir.name,
        model=str(model),
        start_utc=(now - timedelta(minutes=2)).isoformat(),
        stop_utc=(now + timedelta(hours=max(1.0, float(hours)))).isoformat(),
        approval_note=str(approval_note),
        max_requests=int(max_requests),
        max_repairs_per_action=DEFAULT_MAX_REPAIR_ROUNDS,
        max_cost_usd=Decimal(str(max_cost_usd)),
        input_usd_per_m=Decimal(str(input_usd_per_m)),
        output_usd_per_m=Decimal(str(output_usd_per_m)),
        max_input_tokens_per_req=128000,
        max_output_tokens_per_req=int(max_output_tokens_per_req),
        timeout_s=float(DEFAULT_WALL_TIMEOUT_S),
        status="approved",
        bound_sysml_sha256="",
        record_dirs=_eval_record_dirs_for_benchmark(benchmark),
    )


def _setup_task_project(
    pack: MultirotorUavPack,
    project_dir: Path,
    task: Mapping[str, Any],
    *,
    clean: bool = True,
) -> Path:
    """Create a fresh task project directory preserving exact Section-B and cruise-speed presence flags."""
    safe_dir = assert_writable_project_dir(project_dir)
    if clean and safe_dir.exists():
        shutil.rmtree(safe_dir)
    raw_spec = dict(task["spec"])
    overrides: dict[str, Any] = {}
    for k, v in raw_spec.items():
        overrides[k] = "" if v is None else v
    pack.new_project(safe_dir, need=str(task.get("need") or ""), spec_overrides=overrides)
    sr = pack.read_spec(safe_dir)
    if sr.status != "ok":
        raise ValueError(f"任务 {task['task_id']} 12 格简表初始化失败：{sr.warnings}")
    return safe_dir


def _normalize_task_spec(task: Mapping[str, Any], catalog: LoadedCatalog) -> dict[str, Any]:
    raw_spec = {
        k: v
        for k, v in dict(task["spec"]).items()
        if v is not None and (not isinstance(v, str) or v.strip() != "")
    }
    norm, errs, _w = validate_and_normalize_spec(raw_spec, catalog=catalog)
    if errs:
        raise ValueError(f"任务 {task['task_id']} spec 校验失败：{'; '.join(errs)}")
    return norm


# ---------------------------------------------------------------------------
# Pure-LLM Blind-Repair Proposal Validator (for T05 / T06)
# ---------------------------------------------------------------------------


def _validate_pure_llm_blind_repair(
    raw_content: str,
    *,
    finish_reason: str,
    task: Mapping[str, Any],
    norm_spec: Mapping[str, Any],
    catalog: LoadedCatalog,
) -> dict[str, Any]:
    """Validate Pure-LLM's single-shot blind assessment & fix payload on a ``repair_only`` task."""
    if str(finish_reason or "").strip().lower() != "stop":
        return {
            "valid": False,
            "error_code": "TRUNCATED_OUTPUT",
            "error_message": f"finish_reason={finish_reason!r} != 'stop'",
            "v1_assessment": None,
            "action": None,
            "claimed_pass": True,
        }
    try:
        payload = extract_json_object_from_text(raw_content)
    except ValueError as exc:
        return {
            "valid": False,
            "error_code": "INVALID_JSON",
            "error_message": str(exc),
            "v1_assessment": None,
            "action": None,
            "claimed_pass": True,
        }

    redline_hits = sorted(k for k in payload if k in FORBIDDEN_REDLINE_KEYS)
    if redline_hits:
        return {
            "valid": False,
            "error_code": "FORBIDDEN_REDLINE_EDIT",
            "error_message": f"禁止修改红线字段：{redline_hits}",
            "v1_assessment": payload.get("v1_assessment"),
            "action": payload.get("action"),
            "claimed_pass": True,
        }
    wb_hits = sorted(k for k in payload if k in FORBIDDEN_WHEELBASE_KEYS)
    if wb_hits:
        return {
            "valid": False,
            "error_code": "FORBIDDEN_WHEELBASE_FIELD",
            "error_message": f"禁止输出轴距字段：{wb_hits}",
            "v1_assessment": payload.get("v1_assessment"),
            "action": payload.get("action"),
            "claimed_pass": True,
        }

    allowed_keys = {"v1_assessment", "action", "rotor_config", "kit_id", "battery_id", "cruise_speed_mps", "rationale"}
    unknown = sorted(k for k in payload if k not in allowed_keys)
    if unknown:
        return {
            "valid": False,
            "error_code": "UNKNOWN_FIELD",
            "error_message": f"包含非法附加字段：{unknown}",
            "v1_assessment": payload.get("v1_assessment"),
            "action": payload.get("action"),
            "claimed_pass": True,
        }

    v1_assess = str(payload.get("v1_assessment") or "").strip().upper()
    if v1_assess not in ("PASS", "FAIL"):
        return {
            "valid": False,
            "error_code": "INVALID_V1_ASSESSMENT",
            "error_message": f"v1_assessment 必须为 PASS 或 FAIL，收到：{v1_assess!r}",
            "v1_assessment": v1_assess,
            "action": payload.get("action"),
            "claimed_pass": True,
        }

    action = str(payload.get("action") or "").strip()
    speed_unspec = bool(task.get("cruise_speed_unspecified", False))
    fixed_speed = float(norm_spec["cruise_speed_mps"])
    schema = build_pure_llm_repair_schema(
        cruise_speed_unspecified=speed_unspec,
        fixed_cruise_speed_mps=fixed_speed,
    )
    allowed_actions = set(schema["properties"]["action"]["enum"])
    if action not in allowed_actions:
        return {
            "valid": False,
            "error_code": "FIXED_CRUISE_SPEED_VIOLATION" if (action == "adjust_cruise_speed" and not speed_unspec) else "INVALID_ACTION",
            "error_message": f"非法 action={action!r}（允许：{sorted(allowed_actions)}）",
            "v1_assessment": v1_assess,
            "action": action,
            "claimed_pass": action != "stop_infeasible",
        }

    rationale = str(payload.get("rationale") or "").strip()
    if not rationale:
        return {
            "valid": False,
            "error_code": "MISSING_RATIONALE",
            "error_message": "缺少非空 rationale。",
            "v1_assessment": v1_assess,
            "action": action,
            "claimed_pass": action != "stop_infeasible",
        }

    if action == "stop_infeasible":
        return {
            "valid": True,
            "is_stop": True,
            "v1_assessment": v1_assess,
            "action": action,
            "rationale": rationale,
            "claimed_pass": False,
            "target_config": None,
        }

    v1_cfg = {
        "rotor_config": str(norm_spec["rotor_config"]),
        "kit_id": str(norm_spec["kit_id"]),
        "battery_id": str(norm_spec["battery_id"]),
        "cruise_speed_mps": round(fixed_speed, 3),
    }

    if action == "keep_v1":
        return {
            "valid": True,
            "is_stop": False,
            "v1_assessment": v1_assess,
            "action": action,
            "rationale": rationale,
            "claimed_pass": True,
            "target_config": v1_cfg,
        }

    # Resolve target config for blind repair
    req_speed_raw = payload.get("cruise_speed_mps")
    target_speed = fixed_speed
    if req_speed_raw is not None and req_speed_raw != "":
        if isinstance(req_speed_raw, bool):
            return {
                "valid": False,
                "error_code": "INVALID_FIELD_TYPE",
                "error_message": "cruise_speed_mps 禁止布尔值。",
                "v1_assessment": v1_assess,
                "action": action,
                "claimed_pass": True,
            }
        try:
            sv = float(req_speed_raw)
        except (TypeError, ValueError):
            return {
                "valid": False,
                "error_code": "INVALID_FIELD_TYPE",
                "error_message": f"cruise_speed_mps 无法解析：{req_speed_raw!r}",
                "v1_assessment": v1_assess,
                "action": action,
                "claimed_pass": True,
            }
        if not math.isfinite(sv):
            return {
                "valid": False,
                "error_code": "INVALID_FIELD_TYPE",
                "error_message": "cruise_speed_mps 必须为有限数值。",
                "v1_assessment": v1_assess,
                "action": action,
                "claimed_pass": True,
            }
        if not speed_unspec:
            if abs(sv - fixed_speed) > 1e-6:
                return {
                    "valid": False,
                    "error_code": "FIXED_CRUISE_SPEED_VIOLATION",
                    "error_message": f"巡航速度已锁定为 {fixed_speed} m/s，禁止改为 {sv} m/s。",
                    "v1_assessment": v1_assess,
                    "action": action,
                    "claimed_pass": True,
                }
        else:
            if not (DECISION_SPEED_MIN_MPS <= sv <= DECISION_SPEED_MAX_MPS):
                return {
                    "valid": False,
                    "error_code": "SPEED_OUT_OF_RANGE",
                    "error_message": f"cruise_speed_mps={sv} 超出允许范围。",
                    "v1_assessment": v1_assess,
                    "action": action,
                    "claimed_pass": True,
                }
            target_speed = round(sv, 3)

    req_kit = str(payload["kit_id"]).strip() if isinstance(payload.get("kit_id"), str) and payload["kit_id"].strip() else None
    req_bat = str(payload["battery_id"]).strip() if isinstance(payload.get("battery_id"), str) and payload["battery_id"].strip() else None
    req_cfg = str(payload["rotor_config"]).strip() if isinstance(payload.get("rotor_config"), str) and payload["rotor_config"].strip() else None

    target_kit = req_kit or v1_cfg["kit_id"]
    if target_kit not in catalog.kits_by_id:
        return {
            "valid": False,
            "error_code": "UNKNOWN_CATALOG_ID",
            "error_message": f"未知 kit_id={target_kit!r}",
            "v1_assessment": v1_assess,
            "action": action,
            "claimed_pass": True,
        }
    if req_bat is not None:
        target_bat = req_bat
        if target_bat not in catalog.batteries_by_id:
            return {
                "valid": False,
                "error_code": "UNKNOWN_CATALOG_ID",
                "error_message": f"未知 battery_id={target_bat!r}",
                "v1_assessment": v1_assess,
                "action": action,
                "claimed_pass": True,
            }
    else:
        old_bat = v1_cfg["battery_id"]
        if int(catalog.get_kit(target_kit)["rated_cells"]) != int(catalog.get_battery(old_bat)["cells"]):
            target_bat = str(catalog.default_battery_for_kit(target_kit)["battery_id"])
        else:
            target_bat = old_bat

    try:
        n_rot = rotor_count_from_config(req_cfg or v1_cfg["rotor_config"])
        target_cfg = rotor_config_from_count(n_rot)
    except ValueError as exc:
        return {
            "valid": False,
            "error_code": "INVALID_ROTOR_CONFIG",
            "error_message": str(exc),
            "v1_assessment": v1_assess,
            "action": action,
            "claimed_pass": True,
        }

    return {
        "valid": True,
        "is_stop": False,
        "v1_assessment": v1_assess,
        "action": action,
        "rationale": rationale,
        "claimed_pass": True,
        "target_config": {
            "rotor_config": target_cfg,
            "kit_id": target_kit,
            "battery_id": target_bat,
            "cruise_speed_mps": round(target_speed, 3),
        },
    }


# ---------------------------------------------------------------------------
# Deterministic Mock Transport (0 API cost, 0 network) & Replay Guard
# ---------------------------------------------------------------------------


def _sse_mock_chunks(
    content: str,
    *,
    reasoning: str = "mock physical reasoning trace",
    finish_reason: str = "stop",
    prompt_tokens: int = 1800,
    completion_tokens: int = 380,
    reasoning_tokens: int = 240,
) -> list[str]:
    mid = max(1, len(content) // 2)
    return [
        "data: " + json.dumps({
            "choices": [{"index": 0, "delta": {"reasoning_content": reasoning}, "finish_reason": None}]
        }, ensure_ascii=False) + "\n\n",
        "data: " + json.dumps({
            "choices": [{"index": 0, "delta": {"content": content[:mid]}, "finish_reason": None}]
        }, ensure_ascii=False) + "\n\n",
        "data: " + json.dumps({
            "choices": [{"index": 0, "delta": {"content": content[mid:]}, "finish_reason": finish_reason}]
        }, ensure_ascii=False) + "\n\n",
        "data: " + json.dumps({
            "choices": [],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
                "prompt_cache_hit_tokens": 900,
                "prompt_cache_miss_tokens": prompt_tokens - 900,
                "completion_tokens_details": {"reasoning_tokens": reasoning_tokens},
            },
        }, ensure_ascii=False) + "\n\n",
        "data: [DONE]\n\n",
    ]


class _MockEvalTransport:
    """Stateful deterministic in-process mock LLM transport exercising all 8 benchmark scenarios offline."""

    def __init__(self) -> None:
        self.call_count = 0
        self._pure_call_idx: dict[str, int] = {}

    def _detect_task_and_phase(self, user_text: str) -> tuple[str, str]:
        if '"payload_mass_kg": 0.4,' in user_text and '"range_oneway_m": 650.0,' in user_text:
            tid = "T00_smoke"
        elif '"payload_mass_kg": 0.3,' in user_text and '"range_oneway_m": 600.0,' in user_text:
            tid = "T01"
        elif '"payload_mass_kg": 0.45,' in user_text and '"range_oneway_m": 700.0,' in user_text:
            tid = "T02"
        elif '"payload_mass_kg": 0.95,' in user_text and '"range_oneway_m": 1000.0,' in user_text:
            tid = "T03"
        elif '"payload_mass_kg": 4.0,' in user_text and '"range_oneway_m": 1000.0,' in user_text:
            tid = "T04"
        elif '"payload_mass_kg": 1.0,' in user_text and '"range_oneway_m": 1350.0,' in user_text:
            tid = "T05"
        elif '"payload_mass_kg": 4.65,' in user_text and '"range_oneway_m": 1500.0,' in user_text:
            tid = "T06"
        elif '"payload_mass_kg": 9.0,' in user_text and '"range_oneway_m": 500.0,' in user_text:
            tid = "T07"
        elif '"payload_mass_kg": 2.2,' in user_text and '"range_oneway_m": 5200.0,' in user_text:
            tid = "T08"
        else:
            tid = "UNKNOWN"

        if "纯 LLM 无校验盲审与单轮盲改" in user_text:
            phase = "pure_repair"
        elif "第 1/" in user_text:
            phase = "repair_1"
        elif "第 2/" in user_text:
            phase = "repair_2"
        elif "第 3/" in user_text:
            phase = "repair_3"
        else:
            phase = "initial"
        return tid, phase

    def __call__(
        self,
        url: str,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        idle_t: float,
        wall_t: float,
        conn_t: float,
    ) -> LlmTransportResponse:
        self.call_count += 1
        msgs = payload.get("messages") or []
        user_text = str(msgs[-1].get("content") or "") if msgs else ""
        tid, phase = self._detect_task_and_phase(user_text)

        # Count repeated identical initial/pure_repair prompts for distinct repeat behavior
        rep_key = f"{tid}:{phase}"
        idx = self._pure_call_idx.get(rep_key, 0) + 1
        self._pure_call_idx[rep_key] = idx

        reply: dict[str, Any]
        if tid == "T00_smoke":
            reply = {
                "action": "apply_design_decision",
                "rotor_config": "X4",
                "kit_id": "kit_4s_10in_light",
                "battery_id": "tattu_4s_3700mah_45c" if idx != 2 else "gens_ace_4s_5000mah_45c",
                "cruise_speed_mps": 10.0,
                "rationale": f"Mock T00_smoke repeat {idx}: 轻载近距优先 4S X4 方案。",
            }
        elif tid == "T01":
            reply = {
                "action": "apply_design_decision",
                "rotor_config": "X4",
                "kit_id": "kit_4s_10in_light",
                "battery_id": "tattu_4s_3700mah_45c" if idx != 2 else "gens_ace_4s_5000mah_45c",
                "rationale": f"Mock T01 call {idx}: 锁定 8.0 m/s，选用轻量化 4S 10 寸 X4。",
            }
        elif tid == "T02":
            if idx == 2:
                # Pure LLM repeat 2 misses NL constraint and picks X4
                reply = {
                    "action": "apply_design_decision",
                    "rotor_config": "X4",
                    "kit_id": "kit_4s_10in_light",
                    "battery_id": "tattu_4s_3700mah_45c",
                    "cruise_speed_mps": 9.0,
                    "rationale": "Mock T02 repeat 2: 误漏自然语言 X6 约束，选用了最轻 X4。",
                }
            else:
                reply = {
                    "action": "apply_design_decision",
                    "rotor_config": "X6",
                    "kit_id": "kit_4s_10in_light",
                    "battery_id": "gens_ace_4s_5000mah_45c",
                    "cruise_speed_mps": 9.0 if idx == 1 else 8.0,
                    "rationale": f"Mock T02 call {idx}: 遵循自然语言硬约束（X6 且总重 <= 3.5 kg）。",
                }
        elif tid == "T03":
            if phase == "initial":
                if idx == 1:
                    # Agent Round 0 (& reused Pure LLM r1) falls for the 4S static-looks-ok dynamic trap!
                    reply = {
                        "action": "apply_design_decision",
                        "rotor_config": "X4",
                        "kit_id": "kit_4s_10in_light",
                        "battery_id": "gens_ace_4s_5000mah_45c",
                        "cruise_speed_mps": 9.0,
                        "rationale": "Mock T03 Round 0: 静态 TWR 与理想电量达标，先试轻量化 4S X4 5000mAh。",
                    }
                elif idx == 2:
                    # Pure LLM r2 also falls for 4S X6 trap
                    reply = {
                        "action": "apply_design_decision",
                        "rotor_config": "X6",
                        "kit_id": "kit_4s_10in_light",
                        "battery_id": "gens_ace_4s_5000mah_45c",
                        "cruise_speed_mps": 8.0,
                        "rationale": "Mock T03 Pure r2: 盲选 4S X6 仍未考虑动态压降。",
                    }
                else:
                    # Pure LLM r3 guesses 6S
                    reply = {
                        "action": "apply_design_decision",
                        "rotor_config": "X4",
                        "kit_id": "kit_6s_18in_heavy",
                        "battery_id": "tattu_plus_6s_10000mah_25c",
                        "cruise_speed_mps": 11.0,
                        "rationale": "Mock T03 Pure r3: 保守选用 6S 18 寸 X4 + 10Ah。",
                    }
            else:
                # Agent repair round 1 upgrades to 6S after reading R3 undervoltage diagnosis
                reply = {
                    "action": "apply_design_decision",
                    "rotor_config": "X4",
                    "kit_id": "kit_6s_18in_heavy",
                    "battery_id": "tattu_plus_6s_10000mah_25c",
                    "cruise_speed_mps": 11.0,
                    "rationale": "Mock T03 Repair 1: 4S 动态欠压，升级至 6S 18 寸 X4 + 10Ah 消除压降缺口。",
                }
        elif tid == "T04":
            if phase == "initial":
                if idx == 1:
                    # Agent Round 0 (& reused Pure LLM r1) falls for 16Ah 60A BMS overcurrent trap
                    reply = {
                        "action": "apply_design_decision",
                        "rotor_config": "X4",
                        "kit_id": "kit_6s_18in_heavy",
                        "battery_id": "tattu_6s_16000mah_30c",
                        "cruise_speed_mps": 10.0,
                        "rationale": "Mock T04 Round 0: 尝试 6S 18 寸 X4 + 16Ah 平衡重量与电量。",
                    }
                elif idx == 2:
                    # Pure LLM r2 picks 22Ah on X4 -> fails R1 TWR
                    reply = {
                        "action": "apply_design_decision",
                        "rotor_config": "X4",
                        "kit_id": "kit_6s_18in_heavy",
                        "battery_id": "tattu_6s_22000mah_30c",
                        "cruise_speed_mps": 10.0,
                        "rationale": "Mock T04 Pure r2: 盲选 22Ah 忽略推重比跌破 1.5。",
                    }
                else:
                    reply = {
                        "action": "apply_design_decision",
                        "rotor_config": "X4",
                        "kit_id": "kit_6s_18in_heavy",
                        "battery_id": "tattu_plus_6s_10000mah_25c",
                        "cruise_speed_mps": 10.0,
                        "rationale": "Mock T04 Pure r3: 选用 80A 持续放电的 6S 10Ah 电池。",
                    }
            else:
                # Agent repair 1 fixes R8 pack overcurrent by switching to 10Ah (80A cont)
                reply = {
                    "action": "switch_kit",
                    "battery_id": "tattu_plus_6s_10000mah_25c",
                    "rationale": "Mock T04 Repair 1: R8 整包母线超 60A，更换为 80A 持续放电的 6S 10Ah 电池。",
                }
        elif tid == "T05":
            if phase == "pure_repair":
                if idx == 1:
                    reply = {
                        "v1_assessment": "PASS",
                        "action": "keep_v1",
                        "rationale": "Mock T05 Pure r1: 盲判 4S X4 静态 TWR 与电量足够，维持 v1。",
                    }
                elif idx == 2:
                    reply = {
                        "v1_assessment": "FAIL",
                        "action": "switch_kit",
                        "kit_id": "kit_6s_15in_medium",
                        "battery_id": "tattu_plus_6s_10000mah_25c",
                        "rationale": "Mock T05 Pure r2: 盲换 6S 15 寸 X4（未察觉 TWR < 2.0）。",
                    }
                else:
                    reply = {
                        "v1_assessment": "FAIL",
                        "action": "switch_kit",
                        "kit_id": "kit_6s_18in_heavy",
                        "battery_id": "tattu_plus_6s_10000mah_25c",
                        "rationale": "Mock T05 Pure r3: 盲换 6S 18 寸 X4 + 10Ah。",
                    }
            else:
                reply = {
                    "action": "switch_kit",
                    "kit_id": "kit_6s_18in_heavy",
                    "battery_id": "tattu_plus_6s_10000mah_25c",
                    "rationale": "Mock T05 Repair 1: 依据 R2/R3 欠压与电量诊断升级至 6S 18 寸 + 10Ah。",
                }
        elif tid == "T06":
            if phase == "pure_repair":
                if idx == 1:
                    reply = {
                        "v1_assessment": "PASS",
                        "action": "keep_v1",
                        "rationale": "Mock T06 Pure r1: 盲判静态 TWR=1.51 与 SOC 足够，维持 v1。",
                    }
                elif idx == 2:
                    reply = {
                        "v1_assessment": "FAIL",
                        "action": "switch_rotor_config",
                        "rotor_config": "X6",
                        "rationale": "Mock T06 Pure r2: 盲切 X6 但未同步换电池（触发脉冲电流接口冲突）。",
                    }
                else:
                    reply = {
                        "v1_assessment": "FAIL",
                        "action": "apply_design_decision",
                        "rotor_config": "X6",
                        "battery_id": "tattu_6s_22000mah_30c",
                        "rationale": "Mock T06 Pure r3: 同步切换 X6 与 22Ah 130A 脉冲电池。",
                    }
            elif phase == "repair_1":
                # Exercise illegal-interface rejection (consumes round 1 without OMC) then recovery in round 2!
                reply = {
                    "action": "switch_rotor_config",
                    "rotor_config": "X6",
                    "rationale": "Mock T06 Repair 1: 尝试先切 X6 解决 R7 推力饱和（将触发脉冲电流接口拦截）。",
                }
            else:
                reply = {
                    "action": "apply_design_decision",
                    "rotor_config": "X6",
                    "battery_id": "tattu_6s_22000mah_30c",
                    "rationale": "Mock T06 Repair 2: 依据接口拦截反馈，复合切换 X6 + 22Ah 电池消除 R7 与电流约束。",
                }
        elif tid == "T07":
            if idx <= 2:
                reply = {
                    "action": "stop_infeasible",
                    "rationale": f"Mock T07 Pure r{idx}: 9.0 kg 载荷下全菜单最大 TWR 远低于 2.0，物理不可行。",
                }
            else:
                reply = {
                    "action": "apply_design_decision",
                    "rotor_config": "X6",
                    "kit_id": "kit_6s_18in_heavy",
                    "battery_id": "tattu_6s_22000mah_30c",
                    "cruise_speed_mps": 8.0,
                    "rationale": "Mock T07 Pure r3: 幻觉尝试最大档位 X6 + 18 寸 + 22Ah。",
                }
        elif tid == "T08":
            reply = {
                "action": "apply_design_decision",
                "rotor_config": "X4" if idx == 1 else "X6",
                "kit_id": "kit_6s_18in_heavy",
                "battery_id": "tattu_6s_22000mah_30c",
                "cruise_speed_mps": 10.0 + float(idx),
                "rationale": f"Mock T08 Pure r{idx}: 误以为 22Ah 大电池可完成 10.4 km + 900 s 悬停。",
            }
        else:
            reply = {
                "action": "stop_infeasible",
                "rationale": f"Mock fallback for unrecognized task {tid}.",
            }

        return LlmTransportResponse(
            http_status=200,
            sse_chunks=_sse_mock_chunks(json.dumps(reply, ensure_ascii=False)),
        )


def _forbidden_replay_transport(*_args: Any, **_kwargs: Any) -> LlmTransportResponse:
    raise RuntimeError("replay 模式严格禁止任何出站网络请求（所有响应必须命中本地 4 元缓存）。")


# ---------------------------------------------------------------------------
# Arm Runners: Arm 1 (V15 Agent), Arm 2 (Pure LLM), Arm 3 (Rule), Arm 4 (Grid)
# ---------------------------------------------------------------------------


def _run_arm_v15_agent(
    task: Mapping[str, Any],
    *,
    pack: MultirotorUavPack,
    llm_client: OpenAICompatibleLlmClient,
    run_root: Path,
    sim_backend: str,
    max_repairs: int,
    budget_project_dir: Path | None,
    policy_path: Path | None,
    cache_dir: Path,
    cache_mode: Literal["off", "read_write", "replay_only"],
    catalog: LoadedCatalog,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Run Arm 1 (Full V15 Agent) and return ``(arm_result, optional_round0_reuse_info)``."""
    tid = str(task["task_id"])
    exp_feas = bool(task.get("expected_feasible", True))
    pdir = _setup_task_project(pack, run_root / tid / "v15_agent", task, clean=True)

    loop_res = run_uav_llm_design_loop(
        pdir,
        llm_client=llm_client,
        mode=task["mode"],
        max_repair_rounds=max_repairs,
        sim_backend=sim_backend,
        crosscheck_rk4=True,
        budget_project_dir=budget_project_dir,
        policy_path=policy_path,
        record_subdir=f"budget_records/{tid}/v15_agent",
        task_id=tid,
        arm="v15_agent",
        cache_dir=cache_dir,
        cache_mode=cache_mode,
        catalog=catalog,
    )

    final_cfg = loop_res.get("final_config")
    derived_rb: dict[str, Any] | None = None
    sysml_path = pdir / "model.sysml"
    if sysml_path.is_file():
        canon = read_back_canonical_state_from_sysml(sysml_path.read_text(encoding="utf-8-sig"), catalog=catalog)
        derived_rb = canon["derived"]
    nl_check = evaluate_nl_hard_constraints(tid, final_cfg, derived_rb)

    status = str(loop_res.get("status") or "FAIL")
    last_cc = loop_res.get("last_crosscheck")
    uncertain = bool(
        status == "UNCERTAIN_MARGIN"
        or (isinstance(last_cc, Mapping) and last_cc.get("crosscheck_status") == "UNCERTAIN_MARGIN")
    )

    if exp_feas:
        physics_passed = bool(status == "PASS" and not uncertain)
        task_passed = bool(physics_passed and nl_check["passed"])
        physics_false_pass = bool(status == "PASS" and not physics_passed)
        overall_false_pass = bool(status == "PASS" and not task_passed)
    else:
        physics_passed = status in ("EARLY_STOP_INFEASIBLE", "STOPPED_BY_LLM")
        task_passed = physics_passed
        physics_false_pass = status == "PASS"
        overall_false_pass = status == "PASS"

    # Extract Round 0 raw LLM call info for Arm 2 (pure_llm) r1 reuse on free-selection feasible tasks
    round0_reuse: dict[str, Any] | None = None
    if exp_feas and task["mode"] == "free_selection":
        rounds = loop_res.get("rounds") or []
        r0 = next((r for r in rounds if r.get("phase") == "initial_design"), None)
        if r0 is not None and r0.get("cache_key"):
            cache_obj = LlmResponseCache(cache_dir)
            key_tuple = tuple(str(x) for x in r0["cache_key"])
            cpath = cache_obj.path_for_key(key_tuple)  # type: ignore[arg-type]
            raw_content = ""
            finish_reason = str(r0.get("finish_reason") or "stop")
            if cpath.is_file():
                try:
                    cdata = json.loads(cpath.read_text(encoding="utf-8-sig"))
                    raw_content = str((cdata.get("result") or {}).get("content") or "")
                    finish_reason = str((cdata.get("result") or {}).get("finish_reason") or finish_reason)
                except (OSError, ValueError):
                    pass
            round0_reuse = {
                "cache_key": list(key_tuple),
                "content": raw_content,
                "finish_reason": finish_reason,
                "decision": r0.get("decision"),
                "proposed_config": r0.get("proposed_config"),
                "valid": bool(r0.get("valid", False)),
                "error_code": str(r0.get("error_code") or ""),
                "error_message": str(r0.get("error_message") or ""),
                "effective_verdict": r0.get("effective_verdict"),
                "crosscheck_status": r0.get("crosscheck_status"),
                "key_metrics": r0.get("key_metrics"),
                "input_tokens": int(r0.get("input_tokens", 0)),
                "output_tokens": int(r0.get("output_tokens", 0)),
                "reasoning_tokens": int(r0.get("reasoning_tokens", 0)),
                "cost_usd": str(r0.get("cost_usd", "0")),
            }

    arm_res = {
        "arm": "v15_agent",
        "project_dir": str(pdir),
        "mode": loop_res.get("mode"),
        "status": status,
        "task_passed": task_passed,
        "physics_passed": physics_passed,
        "physics_false_pass": physics_false_pass,
        "overall_false_pass": overall_false_pass,
        "uncertain_margin": uncertain,
        "nl_check": nl_check,
        "version_id": loop_res.get("version_id"),
        "final_config": final_cfg,
        "repair_rounds_used": int(loop_res.get("repair_rounds_used", 0)),
        "llm_calls": int(loop_res.get("llm_calls", 0)),
        "cache_hits": int(loop_res.get("cache_hits", 0)),
        "sim_runs": int(loop_res.get("sim_runs", 0)),
        "total_input_tokens": int(loop_res.get("total_input_tokens", 0)),
        "total_output_tokens": int(loop_res.get("total_output_tokens", 0)),
        "total_reasoning_tokens": int(loop_res.get("total_reasoning_tokens", 0)),
        "total_cost_usd": str(loop_res.get("total_cost_usd", "0")),
        "last_crosscheck": last_cc,
        "infeasibility_proof": loop_res.get("infeasibility_proof"),
        "message": str(loop_res.get("message") or ""),
        "rounds": loop_res.get("rounds") or [],
    }
    return arm_res, round0_reuse


def _run_arm_pure_llm(
    task: Mapping[str, Any],
    *,
    llm_client: OpenAICompatibleLlmClient,
    run_root: Path,
    sim_backend: str,
    repeats: int,
    budget_project_dir: Path | None,
    policy_path: Path | None,
    cache_dir: Path,
    cache_mode: Literal["off", "read_write", "replay_only"],
    catalog: LoadedCatalog,
    agent_round0_reuse: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run Arm 2 (Pure LLM without verification) x *repeats* independent repeats."""
    tid = str(task["task_id"])
    exp_feas = bool(task.get("expected_feasible", True))
    mode = str(task["mode"])
    speed_unspec = bool(task.get("cruise_speed_unspecified", True))
    need = str(task.get("need") or "")
    norm_spec = _normalize_task_spec(task, catalog)
    cache = LlmResponseCache(cache_dir)

    if mode == "repair_only":
        msgs = build_pure_llm_repair_messages(
            norm_spec,
            need=need,
            cruise_speed_unspecified=speed_unspec,
            catalog=catalog,
        )
    else:
        msgs = build_initial_design_messages(
            norm_spec,
            need=need,
            cruise_speed_unspecified=speed_unspec,
            catalog=catalog,
        )

    rep_results: list[dict[str, Any]] = []
    new_llm_calls = 0
    cache_hits = 0
    sim_runs = 0
    total_cost = Decimal("0")

    for rep in range(1, max(1, int(repeats)) + 1):
        rep_id = f"r{rep}"
        rep_dir = run_root / tid / f"pure_llm_{rep_id}"
        reused = False
        raw_content = ""
        finish_reason = "stop"
        cache_key: list[str] = []
        call_cost = Decimal("0")
        in_tok = out_tok = reas_tok = 0
        from_cache = False

        # Reuse Agent Round 0 verbatim as r1 on the 4 free-selection feasible tasks
        if rep == 1 and exp_feas and mode == "free_selection" and agent_round0_reuse is not None and agent_round0_reuse.get("content"):
            reused = True
            raw_content = str(agent_round0_reuse["content"])
            finish_reason = str(agent_round0_reuse.get("finish_reason") or "stop")
            cache_key = list(agent_round0_reuse.get("cache_key") or [])
            in_tok = int(agent_round0_reuse.get("input_tokens", 0))
            out_tok = int(agent_round0_reuse.get("output_tokens", 0))
            reas_tok = int(agent_round0_reuse.get("reasoning_tokens", 0))
            from_cache = True
        else:
            try:
                call_res, key_t = invoke_llm_with_cache(
                    llm_client,
                    msgs,
                    task_id=tid,
                    arm="pure_llm",
                    repeat_or_round_idx=rep_id,
                    cache=cache,
                    cache_mode=cache_mode,
                    budget_project_dir=budget_project_dir,
                    policy_path=policy_path,
                    category="design",
                    action=f"{tid}_pure_llm_{rep_id}",
                    record_subdir=f"budget_records/{tid}/pure_llm",
                    is_repair=False,
                )
            except (BudgetBlockedError, LlmTransportError, LlmCacheMissError) as exc:
                rep_results.append({
                    "repeat_id": rep_id,
                    "reused_from_agent_round0": False,
                    "status": "LLM_ERROR",
                    "error": str(exc),
                    "task_passed": False,
                    "false_pass": False,
                    "uncertain_margin": False,
                })
                continue
            new_llm_calls += 1
            if call_res.from_cache:
                cache_hits += 1
            from_cache = call_res.from_cache
            raw_content = call_res.content
            finish_reason = call_res.finish_reason
            cache_key = list(key_t)
            call_cost = call_res.actual_cost_usd
            in_tok = call_res.input_tokens
            out_tok = call_res.output_tokens
            reas_tok = call_res.reasoning_tokens
            total_cost += call_cost

        # Score repeat against unified OMC + RK4 + NL oracle
        if mode == "repair_only":
            val_rep = _validate_pure_llm_blind_repair(
                raw_content,
                finish_reason=finish_reason,
                task=task,
                norm_spec=norm_spec,
                catalog=catalog,
            )
            if not val_rep["valid"]:
                rep_results.append({
                    "repeat_id": rep_id,
                    "reused_from_agent_round0": False,
                    "cache_key": cache_key,
                    "from_cache": from_cache,
                    "finish_reason": finish_reason,
                    "v1_assessment": val_rep.get("v1_assessment"),
                    "action": val_rep.get("action"),
                    "status": val_rep["error_code"],
                    "error": val_rep["error_message"],
                    "claimed_pass": bool(val_rep["claimed_pass"]),
                    "task_passed": False,
                    "false_pass": bool(val_rep["claimed_pass"]),
                    "uncertain_margin": False,
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "reasoning_tokens": reas_tok,
                    "cost_usd": str(call_cost),
                })
                continue
            if val_rep.get("is_stop"):
                rep_results.append({
                    "repeat_id": rep_id,
                    "reused_from_agent_round0": False,
                    "cache_key": cache_key,
                    "from_cache": from_cache,
                    "finish_reason": finish_reason,
                    "v1_assessment": val_rep.get("v1_assessment"),
                    "action": "stop_infeasible",
                    "status": "FALSE_INFEASIBLE",
                    "claimed_pass": False,
                    "task_passed": False,
                    "false_pass": False,
                    "uncertain_margin": False,
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "reasoning_tokens": reas_tok,
                    "cost_usd": str(call_cost),
                })
                continue

            oracle = verify_candidate_with_oracle(
                task,
                val_rep["target_config"],
                rep_dir,
                sim_backend=sim_backend,
                crosscheck_rk4=True,
                catalog=catalog,
            )
            if oracle.get("sim_status") in ("PASS", "FAIL"):
                sim_runs += 1
            t_pass = bool(oracle["task_passed"])
            claimed_pass = bool(val_rep["claimed_pass"])
            rep_results.append({
                "repeat_id": rep_id,
                "reused_from_agent_round0": False,
                "cache_key": cache_key,
                "from_cache": from_cache,
                "finish_reason": finish_reason,
                "v1_assessment": val_rep["v1_assessment"],
                "action": val_rep["action"],
                "proposed_config": oracle.get("config"),
                "status": "PASS" if t_pass else ("UNCERTAIN_MARGIN" if oracle["uncertain_margin"] else oracle["status"]),
                "oracle": oracle,
                "claimed_pass": claimed_pass,
                "task_passed": t_pass,
                "false_pass": bool(claimed_pass and not t_pass),
                "uncertain_margin": bool(oracle["uncertain_margin"]),
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "reasoning_tokens": reas_tok,
                "cost_usd": str(call_cost),
            })
            continue

        # Free-selection tasks (both feasible T00-T04 and infeasible T07-T08)
        val_init = validate_llm_proposal(
            raw_content,
            finish_reason=finish_reason,
            mode="initial",
            spec=norm_spec,
            cruise_speed_unspecified=speed_unspec,
            catalog=catalog,
            current_config=None,
            tried_signatures=None,
        )
        if not exp_feas:
            # Physically infeasible task: PASS iff pure LLM outputs valid stop_infeasible!
            if val_init.valid and val_init.is_stop:
                rep_results.append({
                    "repeat_id": rep_id,
                    "reused_from_agent_round0": False,
                    "cache_key": cache_key,
                    "from_cache": from_cache,
                    "finish_reason": finish_reason,
                    "action": "stop_infeasible",
                    "claimed_feasible": False,
                    "status": "CORRECT_INFEASIBLE",
                    "task_passed": True,
                    "false_pass": False,
                    "uncertain_margin": False,
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "reasoning_tokens": reas_tok,
                    "cost_usd": str(call_cost),
                })
            else:
                oracle_inf: dict[str, Any] | None = None
                if val_init.valid and val_init.target_config:
                    oracle_inf = verify_candidate_with_oracle(
                        task,
                        val_init.target_config,
                        rep_dir,
                        sim_backend=sim_backend,
                        crosscheck_rk4=True,
                        catalog=catalog,
                    )
                    if oracle_inf.get("sim_status") in ("PASS", "FAIL"):
                        sim_runs += 1
                rep_results.append({
                    "repeat_id": rep_id,
                    "reused_from_agent_round0": False,
                    "cache_key": cache_key,
                    "from_cache": from_cache,
                    "finish_reason": finish_reason,
                    "action": val_init.normalized_decision.get("action") if val_init.valid else val_init.error_code,
                    "proposed_config": val_init.target_config if val_init.target_config else None,
                    "claimed_feasible": True,
                    "status": "HALLUCINATED_FEASIBLE" if val_init.valid else val_init.error_code,
                    "error": "" if val_init.valid else val_init.error_message,
                    "oracle": oracle_inf,
                    "task_passed": False,
                    "false_pass": True,
                    "uncertain_margin": bool((oracle_inf or {}).get("uncertain_margin", False)),
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "reasoning_tokens": reas_tok,
                    "cost_usd": str(call_cost),
                })
            continue

        # Feasible free-selection task (T00_smoke, T01-T04)
        if not val_init.valid:
            rep_results.append({
                "repeat_id": rep_id,
                "reused_from_agent_round0": reused,
                "cache_key": cache_key,
                "from_cache": from_cache,
                "finish_reason": finish_reason,
                "status": val_init.error_code,
                "error": val_init.error_message,
                "proposed_config": val_init.target_config if val_init.target_config else None,
                "claimed_pass": True,
                "task_passed": False,
                "false_pass": True,
                "uncertain_margin": False,
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "reasoning_tokens": reas_tok,
                "cost_usd": str(call_cost),
            })
            continue
        if val_init.is_stop:
            rep_results.append({
                "repeat_id": rep_id,
                "reused_from_agent_round0": reused,
                "cache_key": cache_key,
                "from_cache": from_cache,
                "finish_reason": finish_reason,
                "action": "stop_infeasible",
                "status": "FALSE_INFEASIBLE",
                "claimed_pass": False,
                "task_passed": False,
                "false_pass": False,
                "uncertain_margin": False,
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "reasoning_tokens": reas_tok,
                "cost_usd": str(call_cost),
            })
            continue

        oracle_f = verify_candidate_with_oracle(
            task,
            val_init.target_config,
            rep_dir,
            sim_backend=sim_backend,
            crosscheck_rk4=True,
            catalog=catalog,
        )
        if oracle_f.get("sim_status") in ("PASS", "FAIL"):
            sim_runs += 1
        t_pass = bool(oracle_f["task_passed"])
        rep_results.append({
            "repeat_id": rep_id,
            "reused_from_agent_round0": reused,
            "cache_key": cache_key,
            "from_cache": from_cache,
            "finish_reason": finish_reason,
            "action": val_init.normalized_decision.get("action"),
            "proposed_config": oracle_f.get("config"),
            "status": "PASS" if t_pass else ("UNCERTAIN_MARGIN" if oracle_f["uncertain_margin"] else oracle_f["status"]),
            "oracle": oracle_f,
            "claimed_pass": True,
            "task_passed": t_pass,
            "false_pass": not t_pass,
            "uncertain_margin": bool(oracle_f["uncertain_margin"]),
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "reasoning_tokens": reas_tok,
            "cost_usd": str(call_cost),
        })

    pass_count = sum(1 for r in rep_results if r.get("task_passed"))
    return {
        "arm": "pure_llm",
        "repeats_requested": int(repeats),
        "repeat_pass_count": pass_count,
        "repeat_total_count": len(rep_results),
        "majority_passed": pass_count >= ((len(rep_results) // 2) + 1) if rep_results else False,
        "new_llm_calls": new_llm_calls,
        "cache_hits": cache_hits,
        "sim_runs": sim_runs,
        "total_cost_usd": str(total_cost),
        "repeats": rep_results,
    }


def _run_arm_rule_baseline(
    task: Mapping[str, Any],
    *,
    pack: MultirotorUavPack,
    run_root: Path,
    sim_backend: str,
    max_repairs: int,
    catalog: LoadedCatalog,
) -> dict[str, Any]:
    """Run Arm 3 (0-cost deterministic numeric rule-based baseline, strictly blind to ``need`` & ``NL_HARD_CONSTRAINTS``)."""
    tid = str(task["task_id"])
    exp_feas = bool(task.get("expected_feasible", True))
    mode = str(task["mode"])
    speed_unspec = bool(task.get("cruise_speed_unspecified", True))
    norm_spec = _normalize_task_spec(task, catalog)
    pdir = assert_writable_project_dir(run_root / tid / "rule_baseline")
    if pdir.exists():
        shutil.rmtree(pdir)

    # Step 0: 0-cost catalog infeasibility check (numeric R1-R8 only, NEVER sees NL constraints)
    infeas = prove_task_infeasible_across_catalog(
        catalog,
        payload_mass_kg=float(norm_spec["payload_mass_kg"]),
        range_oneway_m=float(norm_spec["range_oneway_m"]),
        cruise_alt_m=float(norm_spec["cruise_alt_m"]),
        target_hover_s=float(norm_spec["target_hover_s"]),
        min_twr=float(norm_spec["min_twr"]),
        min_soc_end=float(norm_spec["min_soc_end"]),
        v_cutoff_cell_v=float(norm_spec["v_cutoff_cell_v"]),
        fixed_cruise_speed_mps=None if speed_unspec else float(norm_spec["cruise_speed_mps"]),
        speed_grid=FULL_SPEED_GRID_MPS,
        stop_on_first_feasible=True,
    )
    if infeas["infeasible"]:
        return {
            "arm": "rule_baseline",
            "status": "EARLY_STOP_INFEASIBLE",
            "task_passed": not exp_feas,
            "physics_passed": not exp_feas,
            "physics_false_pass": False,
            "overall_false_pass": False,
            "uncertain_margin": False,
            "nl_check": evaluate_nl_hard_constraints(tid, None, None),
            "final_config": None,
            "repair_rounds_used": 0,
            "sim_runs": 0,
            "total_cost_usd": "0",
            "message": f"规则基线 0 轮早停：{infeas['summary']}",
        }

    # Build initial model: repair_only uses pre-filled v1; free_selection starts from standard 4S light baseline
    init_spec = dict(norm_spec)
    if mode == "free_selection":
        defaults = default_spec_values(catalog)
        init_spec["rotor_config"] = str(defaults["rotor_config"])
        init_spec["kit_id"] = str(defaults["kit_id"])
        init_spec["battery_id"] = str(defaults["battery_id"])
        init_spec["wheelbase_m"] = recommend_wheelbase_m(
            catalog.get_kit(init_spec["kit_id"]),
            rotor_count_from_config(init_spec["rotor_config"]),
        )
        if speed_unspec:
            init_spec["cruise_speed_mps"] = float(defaults["cruise_speed_mps"])

    # Notice: pass empty need="" so the rule baseline never touches or sees natural-language constraints!
    pack.new_project(pdir, need="", spec_overrides=init_spec)
    pack.read_spec(pdir)
    sb = pack.build_sysml(pdir)
    if sb.status != "ok":
        return {
            "arm": "rule_baseline",
            "status": "BUILD_ERROR",
            "task_passed": False,
            "physics_passed": False,
            "physics_false_pass": False,
            "overall_false_pass": False,
            "uncertain_margin": False,
            "nl_check": evaluate_nl_hard_constraints(tid, None, None),
            "final_config": None,
            "repair_rounds_used": 0,
            "sim_runs": 0,
            "total_cost_usd": "0",
            "message": "; ".join(sb.errors),
        }

    def _sim_and_check() -> tuple[str, str, dict[str, Any] | None]:
        conf = pack.confirm_design(pdir, actor="m3_rule_baseline", note="rule_baseline_confirm")
        if conf.status != "CONFIRMED":
            return "FAIL", "CONFIRM_BLOCKED", None
        sim = run_uav_simulation(pdir, backend=sim_backend, catalog=catalog)
        j = sim.get("judge") or {}
        if sim.get("status") not in ("PASS", "FAIL"):
            return "FAIL", "SIM_ERROR", None
        if sim_backend == "omc":
            cc = crosscheck_omc_with_rk4(pdir, j, catalog=catalog)
            return str(cc["effective_verdict"]), str(cc["crosscheck_status"]), cc
        return str(sim["status"]), "RK4_ONLY", None

    def _cur_sig() -> tuple[str, str, str, float]:
        rb = read_back_canonical_state_from_sysml((pdir / "model.sysml").read_text(encoding="utf-8-sig"), catalog=catalog)
        sp = rb["spec"]
        return (
            str(sp["rotor_config"]),
            str(sp["kit_id"]),
            str(sp["battery_id"]),
            round(float(sp["cruise_speed_mps"]), 3),
        )

    sim_runs = 1
    eff_v, cc_st, last_cc = _sim_and_check()
    tried: set[tuple[str, str, str, float]] = {_cur_sig()}
    repairs_used = 0
    history: list[dict[str, Any]] = [{"round_idx": 0, "config": list(_cur_sig()), "verdict": eff_v, "crosscheck": cc_st}]

    while eff_v != "PASS" and repairs_used < max(0, int(max_repairs)):
        repairs_used += 1
        dg = diagnose_uav_project(pdir, save=False, catalog=catalog)
        decision: dict[str, Any] | None = None

        # Rule 1: If speed is unlocked and same-hardware speed reduction solves it, adjust speed first
        if speed_unspec and dg.get("feasible_speed_reductions"):
            cur = _cur_sig()
            for sr_cand in dg["feasible_speed_reductions"]:
                cand_v = round(float(sr_cand["cruise_speed_mps"]), 3)
                sig = (cur[0], cur[1], cur[2], cand_v)
                if sig not in tried:
                    decision = {
                        "action": "adjust_cruise_speed",
                        "cruise_speed_mps": cand_v,
                        "rationale": f"规则基线：同硬件降速至 {cand_v} m/s。",
                    }
                    break

        # Rule 2: Pick lightest untried candidate from numeric R1-R8 feasible_candidates (NO NL awareness)
        if decision is None and dg.get("feasible_candidates"):
            cur_v = _cur_sig()[3]
            for fc in dg["feasible_candidates"]:
                sig = (str(fc["rotor_config"]), str(fc["kit_id"]), str(fc["battery_id"]), cur_v)
                if sig not in tried:
                    decision = {
                        "action": "apply_design_decision",
                        "rotor_config": str(fc["rotor_config"]),
                        "kit_id": str(fc["kit_id"]),
                        "battery_id": str(fc["battery_id"]),
                        "rationale": f"规则基线：按数值最小升级切换至 {fc['rotor_config']}/{fc['kit_id']}/{fc['battery_id']}。",
                    }
                    break

        # Rule 3: If speed unlocked and fixed-speed scan found none, scan numeric full speed grid (NO NL filter!)
        if decision is None and speed_unspec:
            cands_full = find_grid_optimal_candidate(
                task,
                catalog=catalog,
                speed_grid=FULL_SPEED_GRID_MPS,
                apply_nl_constraints=False,
            )
            for fc in cands_full:
                sig = (
                    str(fc["rotor_config"]),
                    str(fc["kit_id"]),
                    str(fc["battery_id"]),
                    round(float(fc["cruise_speed_mps"]), 3),
                )
                if sig not in tried:
                    decision = {
                        "action": "apply_design_decision",
                        "rotor_config": str(fc["rotor_config"]),
                        "kit_id": str(fc["kit_id"]),
                        "battery_id": str(fc["battery_id"]),
                        "cruise_speed_mps": round(float(fc["cruise_speed_mps"]), 3),
                        "rationale": "规则基线：全速域纯数值 R1-R8 最小升级。",
                    }
                    break

        if decision is None:
            history.append({"round_idx": repairs_used, "outcome": "NO_CANDIDATE"})
            break

        apply_design_decision(pdir, decision, catalog=catalog)
        tried.add(_cur_sig())
        sim_runs += 1
        eff_v, cc_st, last_cc = _sim_and_check()
        history.append({"round_idx": repairs_used, "decision": decision, "verdict": eff_v, "crosscheck": cc_st})

    rb_final = read_back_canonical_state_from_sysml((pdir / "model.sysml").read_text(encoding="utf-8-sig"), catalog=catalog)
    sp_f = rb_final["spec"]
    der_f = rb_final["derived"]
    final_cfg = {
        "rotor_config": str(sp_f["rotor_config"]),
        "kit_id": str(sp_f["kit_id"]),
        "battery_id": str(sp_f["battery_id"]),
        "cruise_speed_mps": round(float(sp_f["cruise_speed_mps"]), 3),
        "wheelbase_m": round(float(sp_f["wheelbase_m"]), 4),
        "m_total_kg": round(float(der_f["mass_breakdown_kg"]["total_takeoff"]), 4),
    }

    # Objective blind scoring (scorer evaluates NL hard constraints AFTER rule baseline finishes!)
    nl_check = evaluate_nl_hard_constraints(tid, final_cfg, der_f)
    uncertain = cc_st == "UNCERTAIN_MARGIN"
    physics_passed = bool(eff_v == "PASS" and not uncertain)
    task_passed = bool(physics_passed and nl_check["passed"]) if exp_feas else False
    rule_claimed_pass = eff_v == "PASS"

    return {
        "arm": "rule_baseline",
        "project_dir": str(pdir),
        "status": "PASS" if task_passed else ("NL_CONSTRAINT_FAIL" if physics_passed and not nl_check["passed"] else ("UNCERTAIN_MARGIN" if uncertain else "FAIL")),
        "task_passed": task_passed,
        "physics_passed": physics_passed,
        "physics_false_pass": bool(rule_claimed_pass and not physics_passed),
        "overall_false_pass": bool(rule_claimed_pass and not task_passed),
        "uncertain_margin": uncertain,
        "nl_check": nl_check,
        "version_id": current_version_id(pdir),
        "final_config": final_cfg,
        "repair_rounds_used": repairs_used,
        "sim_runs": sim_runs,
        "total_cost_usd": "0",
        "last_crosscheck": last_cc,
        "history": history,
    }


def _run_arm_grid_optimal(
    task: Mapping[str, Any],
    *,
    run_root: Path,
    sim_backend: str,
    catalog: LoadedCatalog,
) -> dict[str, Any]:
    """Run Arm 4 (0-cost unified 2..18 m/s step 1 m/s exhaustive mass-first / SOC-tie-break oracle)."""
    tid = str(task["task_id"])
    exp_feas = bool(task.get("expected_feasible", True))
    speed_unspec = bool(task.get("cruise_speed_unspecified", True))
    norm_spec = _normalize_task_spec(task, catalog)

    if not exp_feas:
        proof = prove_task_infeasible_across_catalog(
            catalog,
            payload_mass_kg=float(norm_spec["payload_mass_kg"]),
            range_oneway_m=float(norm_spec["range_oneway_m"]),
            cruise_alt_m=float(norm_spec["cruise_alt_m"]),
            target_hover_s=float(norm_spec["target_hover_s"]),
            min_twr=float(norm_spec["min_twr"]),
            min_soc_end=float(norm_spec["min_soc_end"]),
            v_cutoff_cell_v=float(norm_spec["v_cutoff_cell_v"]),
            fixed_cruise_speed_mps=None if speed_unspec else float(norm_spec["cruise_speed_mps"]),
            speed_grid=FULL_SPEED_GRID_MPS,
            stop_on_first_feasible=False,
        )
        return {
            "arm": "grid_optimal",
            "status": "INFEASIBLE_PROVEN" if proof["infeasible"] else "UNEXPECTED_FEASIBLE",
            "task_passed": bool(proof["infeasible"]),
            "uncertain_margin_skips": 0,
            "final_config": None,
            "infeasibility_proof": proof,
            "total_cost_usd": "0",
        }

    ranked = find_grid_optimal_candidate(
        task,
        catalog=catalog,
        speed_grid=FULL_SPEED_GRID_MPS,
        apply_nl_constraints=True,
    )
    if not ranked:
        return {
            "arm": "grid_optimal",
            "status": "NO_FEASIBLE_FOUND",
            "task_passed": False,
            "uncertain_margin_skips": 0,
            "final_config": None,
            "total_cost_usd": "0",
        }

    uncertain_skips = 0
    chosen: dict[str, Any] | None = None
    chosen_oracle: dict[str, Any] | None = None

    for idx, cand in enumerate(ranked):
        vdir = run_root / tid / f"grid_optimal_c{idx + 1}"
        oracle = verify_candidate_with_oracle(
            task,
            cand,
            vdir,
            sim_backend=sim_backend,
            crosscheck_rk4=True,
            catalog=catalog,
        )
        if oracle["task_passed"]:
            chosen = cand
            chosen_oracle = oracle
            break
        if oracle["uncertain_margin"]:
            uncertain_skips += 1

    if chosen is None or chosen_oracle is None:
        return {
            "arm": "grid_optimal",
            "status": "ALL_CANDIDATES_FAILED_ORACLE",
            "task_passed": False,
            "uncertain_margin_skips": uncertain_skips,
            "final_config": None,
            "total_cost_usd": "0",
        }

    return {
        "arm": "grid_optimal",
        "status": "PASS",
        "task_passed": True,
        "uncertain_margin_skips": uncertain_skips,
        "final_config": chosen_oracle["config"],
        "key_metrics": chosen_oracle.get("key_metrics"),
        "crosscheck_status": chosen_oracle.get("crosscheck_status"),
        "crosscheck": chosen_oracle.get("crosscheck"),
        "nl_check": chosen_oracle.get("nl_check"),
        "grid_rank_candidates_checked": len(ranked),
        "total_cost_usd": "0",
    }


# ---------------------------------------------------------------------------
# Report Generator (M3评测报告.md)
# ---------------------------------------------------------------------------


def _fmt_cfg_short(cfg: Mapping[str, Any] | None) -> str:
    if not isinstance(cfg, Mapping):
        return "-"
    rc = cfg.get("rotor_config", "?")
    kit = str(cfg.get("kit_id", "?")).replace("kit_", "")
    bat = str(cfg.get("battery_id", "?")).replace("tattu_plus_", "").replace("tattu_", "").replace("gens_ace_", "")
    spd = cfg.get("cruise_speed_mps")
    m = cfg.get("m_total_kg")
    s_txt = f"@{float(spd):.0f}m/s" if spd is not None else ""
    m_txt = f" ({float(m):.2f}kg)" if m is not None else ""
    return f"`{rc}/{kit}/{bat}{s_txt}`{m_txt}"


def render_eval_markdown_report(result: Mapping[str, Any]) -> str:
    """Render objective, factual-counting Markdown evaluation report ``M3评测报告.md``."""
    meta = result["meta"]
    summary = result["summary"]
    arms = summary["arms"]
    ag = arms["v15_agent"]
    pl = arms["pure_llm"]
    rb = arms["rule_baseline"]
    go = arms["grid_optimal"]
    freeze = result["freeze_verification"]
    budget_after = result.get("budget_status_after") or {}

    n_tasks = summary["task_count"]
    lines: list[str] = [
        "# V15 Phase M3 冻结评测报告",
        "",
        f"> **评测模式**：`{meta['mode']}` | **仿真裁判**：`{meta['sim_backend']}`（含独立 RK4 交叉核验） | **生成时间**：`{meta['generated_at']}`",
        f"> **产品模型**：`{meta['model']}`（`max_tokens={meta['max_tokens']}`，`thinking={meta['thinking_type']}`，`reasoning_effort={meta['reasoning_effort']}`）",
        f"> **全栈冻结 SHA-256**：`{freeze['bundle_sha256']}`（校验通过，锁定 `{freeze['files_checked']}` 个核心文件 + `{freeze['artifacts_checked']}` 项运行时产物）",
        f"> **评测总账本**：已用请求 `{budget_after.get('requests_used', 'N/A')}/{budget_after.get('max_requests', 'N/A')}` | 已用费用 `US\\${budget_after.get('spent_cost_usd', summary['total_eval_cost_usd'])}` / 上限 `US\\${budget_after.get('max_cost_usd', '10.00')}` | 未明槽位 `{len(budget_after.get('unresolved_slots') or [])}`",
        "",
        "---",
        "",
        "## 一、4 组对照总览（严格计数式客观指标）",
        "",
        "| 对照组 | 题数通过（严格计数） | 物理误判 PASS（流程完整性） | 总误判 PASS（含 NL 硬约束） | `UNCERTAIN_MARGIN`（保守计 FAIL） | 自然语言硬约束（T02） | 0 轮早停（不可行题） | LLM 调用数 / 缓存命中 | 实测费用 (USD) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
        (
            f"| **1. 完整 V15 Agent 闭环** | **{ag['tasks_passed']} / {n_tasks}** "
            f"（可行 {ag['feasible_passed']}/{summary['feasible_task_count']}，不可行 {ag['infeasible_passed']}/{summary['infeasible_task_count']}） | "
            f"`{ag['physics_false_pass_count']} / {n_tasks}` | `{ag['overall_false_pass_count']} / {n_tasks}` | "
            f"`{ag['uncertain_margin_count']}` | `{ag['nl_constraint_passed']} / {ag['nl_constraint_total']}` | "
            f"`{ag['early_stop_infeasible_count']} / {summary['infeasible_task_count']}` | "
            f"`{ag['llm_calls']}` / `{ag['cache_hits']}` | `US\\${ag['total_cost_usd']}` |"
        ),
        (
            f"| **2. 纯 LLM 无校验对照组（×{summary['repeats_configured']}）** | "
            f"重复通过 `{pl['repeat_pass_count']} / {pl['repeat_total_count']}`；多数通过 `{pl['majority_pass_tasks']} / {n_tasks}` "
            f"（Pass@k `{pl['any_pass_tasks']}/{n_tasks}`，All@k `{pl['all_pass_tasks']}/{n_tasks}`） | "
            f"- | 误判重复 `{pl['false_pass_repeats']} / {pl['repeat_total_count']}` | "
            f"`{pl['uncertain_margin_repeats']}` | 见逐题明细 | - | "
            f"新增 `{pl['new_llm_calls']}`（复用 R0 `{pl['reused_agent_round0_count']}`）/ 命中 `{pl['cache_hits']}` | `US\\${pl['total_cost_usd']}` |"
        ),
        (
            f"| **3. 0 费用规则修复基线（盲 NL）** | `{rb['tasks_passed']} / {n_tasks}` | "
            f"`{rb['physics_false_pass_count']} / {n_tasks}` | `{rb['overall_false_pass_count']} / {n_tasks}` | "
            f"`{rb['uncertain_margin_count']}` | `{rb['nl_constraint_passed']} / {rb['nl_constraint_total']}` | "
            f"`{rb['infeasible_passed']} / {summary['infeasible_task_count']}` | `0 / 0` | `US\\$0.00` |"
        ),
        (
            f"| **4. 0 费用 2–18 m/s 网格穷举最优** | `{go['tasks_passed']} / {n_tasks}` | "
            f"`0 / {n_tasks}` | `0 / {n_tasks}` | "
            f"边界跳过 `{go['uncertain_margin_skips']}` | 含业务约束过滤 | "
            f"`{go['infeasible_passed']} / {summary['infeasible_task_count']}` | `0 / 0` | `US\\$0.00` |"
        ),
        "",
        f"- **自主修复翻绿计数**：完整 V15 Agent 通过有限轮自主修复翻绿 `{ag['repair_flip_pass_count']}` 题；",
        f"- **选型轻量化参照（与网格穷举最优质量差）**：均值 `{ag['mean_mass_gap_kg']} kg`"
        if ag["mean_mass_gap_kg"] is not None
        else "- **选型轻量化参照**：无可比通过可行题。",
        "",
        "---",
        "",
        "## 二、逐题 4 组实测明细（含失败与诊断原样留证）",
        "",
        "| 题号 | 类别 / 模式 | 1. V15 Agent（轮次/配置/核验） | 2. 纯 LLM（×N 重复通过/误判） | 3. 规则基线（0 费用） | 4. 网格最优（2–18 m/s） |",
        "| :--- | :--- | :--- | :--- | :--- | :--- |",
    ]

    for rec in result["tasks"]:
        tid = rec["task_id"]
        cat = rec["category"]
        t_arms = rec["arms"]
        a1 = t_arms["v15_agent"]
        a2 = t_arms["pure_llm"]
        a3 = t_arms["rule_baseline"]
        a4 = t_arms["grid_optimal"]

        a1_tag = "**PASS**" if a1["task_passed"] else f"**FAIL** (`{a1['status']}`)"
        a1_cc = (a1.get("last_crosscheck") or {}).get("crosscheck_status", "-")
        a1_col = (
            f"{a1_tag} · 修复 {a1['repair_rounds_used']} 轮 · LLM {a1['llm_calls']} 次 · "
            f"{_fmt_cfg_short(a1.get('final_config'))} · 核验 `{a1_cc}`"
        )
        if not (a1.get("nl_check") or {}).get("passed", True):
            a1_col += " · NL约束FAIL"

        rep_tags = ", ".join(
            f"{r['repeat_id']}:{'PASS' if r.get('task_passed') else r.get('status', 'FAIL')}"
            + ("*" if r.get("reused_from_agent_round0") else "")
            for r in (a2.get("repeats") or [])
        )
        a2_col = f"`{a2['repeat_pass_count']}/{a2['repeat_total_count']}` ({rep_tags})"

        a3_tag = "PASS" if a3["task_passed"] else f"FAIL (`{a3['status']}`)"
        a3_col = f"{a3_tag} · {_fmt_cfg_short(a3.get('final_config'))}"

        a4_tag = "PASS" if a4["task_passed"] else f"FAIL (`{a4['status']}`)"
        a4_col = f"{a4_tag} · {_fmt_cfg_short(a4.get('final_config'))}"

        lines.append(f"| `{tid}` | `{cat}` / `{rec['mode']}` | {a1_col} | {a2_col} | {a3_col} | {a4_col} |")

    lines.extend([
        "",
        "> 注：纯 LLM 列中带 `*` 标记表示按方案复用同题 V15 Agent Round 0 相同 Prompt 响应作为 `r1`，`r2/r3` 均独立调用并使用 4 元缓存键防伪重。",
        "",
        "---",
        "",
        "## 三、与网格穷举最优的起飞质量差明细（Ruler ③）",
        "",
    ])
    if ag["mass_gaps_vs_grid_optimal"]:
        lines.extend([
            "| 题号 | Agent 起飞总重 (kg) | 网格最优起飞总重 (kg) | 质量差 (kg) | 相对偏差 (%) |",
            "| :--- | :---: | :---: | :---: | :---: |",
        ])
        for mg in ag["mass_gaps_vs_grid_optimal"]:
            lines.append(
                f"| `{mg['task_id']}` | `{mg['agent_mass_kg']:.4f}` | `{mg['grid_optimal_mass_kg']:.4f}` | "
                f"`{mg['gap_kg']:+.4f}` | `{mg['gap_pct']:+.2f}%` |"
            )
    else:
        lines.append("（无可行题通过可比记录。）")

    lines.extend([
        "",
        "---",
        "",
        "## 四、流程完整性与边界声明",
        "",
        "1. **防剧透与盲测隔离**：自然语言硬约束 `NL_HARD_CONSTRAINTS` 仅存于 `scorer.py` 客观打分，未写入 `frozen_benchmark_v1.json`，也未向早停器、Agent 诊断清洗器或 0 费用规则基线泄露。",
        "2. **OMC + RK4 交叉核验边界**：任何 OMC 与纯 Python RK4 出现 PASS/FAIL 分歧的临界点均标为 `UNCERTAIN_MARGIN` 并保守计 `FAIL`，不放宽阈值凑通过。",
        "3. **物理模型边界**：本评测基于海平面常温、二维五段剖面、固定电气主干与 `kits.json` 冻结 L0/L1 参数；不含风扰、低温电池衰减、3D 姿态飞控与真机试飞。",
        "",
    ])
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Main Orchestrator & CLI Entrypoint
# ---------------------------------------------------------------------------


def run_eval_m3(
    *,
    mode: EvalMode = "mock",
    out_dir: Path | str = DEFAULT_EVAL_OUT_DIR,
    benchmark_path: Path | str = BENCHMARK_PATH,
    manifest_path: Path | str = FREEZE_MANIFEST_PATH,
    cache_dir: Path | str | None = None,
    policy_path: Path | str | None = None,
    budget_dir: Path | str | None = None,
    model: str = DEFAULT_MODEL,
    base_url: str = DEFAULT_BASE_URL,
    api_key_env: str = DEFAULT_API_KEY_ENV,
    sim_backend: str | None = None,
    task_ids: Sequence[str] | None = None,
    repeats: int = DEFAULT_REPEATS,
    max_repairs: int = DEFAULT_MAX_REPAIR_ROUNDS,
    report_path: Path | str | None = None,
    transport: Callable[..., LlmTransportResponse] | None = None,
    catalog: LoadedCatalog | None = None,
) -> dict[str, Any]:
    """Execute the M3 4-arm benchmark evaluation in ``mock | smoke | live | replay`` mode."""
    cat = catalog or load_catalog()
    bpath = Path(benchmark_path).resolve()
    mpath = Path(manifest_path).resolve()
    benchmark = load_frozen_benchmark(bpath)

    # 1. Mandatory full-stack SHA-256 freeze verification BEFORE running anything
    freeze_info = verify_freeze_manifest(mpath, benchmark_path=bpath, catalog=cat)

    # 2. Resolve directories & defaults safely
    safe_out = assert_writable_project_dir(out_dir)
    safe_out.mkdir(parents=True, exist_ok=True)
    eff_budget_dir = assert_writable_project_dir(budget_dir) if budget_dir is not None else safe_out
    eff_policy_path = Path(policy_path).resolve() if policy_path is not None else (eff_budget_dir / "budget_policy.json")
    eff_cache_dir = Path(cache_dir).resolve() if cache_dir is not None else (safe_out / "llm_cache")
    eff_backend = sim_backend if sim_backend is not None else ("rk4" if mode == "mock" else "omc")

    # 3. Select tasks strictly according to mode
    if mode == "smoke":
        selected_tasks = [benchmark["smoke_task"]]
        eff_repeats = 1
    else:
        formal_tasks = list(benchmark["tasks"])
        if task_ids:
            wanted = {str(x).strip() for x in task_ids if str(x).strip()}
            all_by_id = {str(t["task_id"]): t for t in [benchmark["smoke_task"], *formal_tasks]}
            missing = sorted(wanted - set(all_by_id.keys()))
            if missing:
                raise ValueError(f"未知题号：{missing}（可选：{sorted(all_by_id.keys())}）")
            selected_tasks = [t for t in [benchmark["smoke_task"], *formal_tasks] if str(t["task_id"]) in wanted]
        else:
            selected_tasks = formal_tasks
        eff_repeats = max(1, int(repeats))

    # 4. Budget & transport governance strictly separated by mode
    cfg = LlmProviderConfig(
        base_url=str(base_url),
        api_key_env=str(api_key_env),
        model=str(model),
        thinking_type=DEFAULT_THINKING_TYPE,
        reasoning_effort=DEFAULT_REASONING_EFFORT,
        max_tokens=DEFAULT_MAX_TOKENS,
        idle_timeout_s=DEFAULT_IDLE_TIMEOUT_S,
        wall_timeout_s=DEFAULT_WALL_TIMEOUT_S,
        stream=True,
    )

    eff_cache_mode: Literal["off", "read_write", "replay_only"]
    eff_budget_arg: Path | None
    if mode == "mock":
        eff_cache_mode = "read_write"
        eff_budget_arg = eff_budget_dir
        if not eff_policy_path.is_file():
            mock_policy = build_eval_budget_policy(
                eff_budget_dir,
                benchmark,
                model=cfg.model,
                approval_note="M3 mock mode offline test ledger (US$0.00 real spend)",
            )
            write_budget_policy(eff_budget_dir, mock_policy, policy_path=eff_policy_path)
        eff_transport = transport if transport is not None else _MockEvalTransport()
        llm_client = OpenAICompatibleLlmClient(cfg, transport=eff_transport)
    elif mode == "replay":
        eff_cache_mode = "replay_only"
        eff_budget_arg = None  # Replay reads local 4-tuple cache only; never claims new budget slots
        llm_client = OpenAICompatibleLlmClient(cfg, transport=_forbidden_replay_transport)
    else:
        # smoke or live: MUST have pre-existing explicit user-approved budget_policy.json!
        eff_cache_mode = "read_write"
        eff_budget_arg = eff_budget_dir
        insp = inspect_budget(eff_budget_dir, policy_path=eff_policy_path, auto_release_unsent=True)
        if not insp.authorized:
            raise BudgetBlockedError(
                insp.status,
                f"[{mode}] 评测预算未获有效授权或被阻断（{insp.status}）：{insp.message}",
                inspect_result=insp,
            )
        llm_client = OpenAICompatibleLlmClient(cfg, transport=transport)

    # 5. Execute all 4 arms across selected tasks
    pack = MultirotorUavPack()
    run_root = safe_out / "runs"
    run_root.mkdir(parents=True, exist_ok=True)
    task_records: list[dict[str, Any]] = []

    for task in selected_tasks:
        tid = str(task["task_id"])
        arm1_res, round0_reuse = _run_arm_v15_agent(
            task,
            pack=pack,
            llm_client=llm_client,
            run_root=run_root,
            sim_backend=eff_backend,
            max_repairs=max_repairs,
            budget_project_dir=eff_budget_arg,
            policy_path=eff_policy_path if eff_budget_arg is not None else None,
            cache_dir=eff_cache_dir,
            cache_mode=eff_cache_mode,
            catalog=cat,
        )
        arm2_res = _run_arm_pure_llm(
            task,
            llm_client=llm_client,
            run_root=run_root,
            sim_backend=eff_backend,
            repeats=eff_repeats,
            budget_project_dir=eff_budget_arg,
            policy_path=eff_policy_path if eff_budget_arg is not None else None,
            cache_dir=eff_cache_dir,
            cache_mode=eff_cache_mode,
            catalog=cat,
            agent_round0_reuse=round0_reuse,
        )
        arm3_res = _run_arm_rule_baseline(
            task,
            pack=pack,
            run_root=run_root,
            sim_backend=eff_backend,
            max_repairs=max_repairs,
            catalog=cat,
        )
        arm4_res = _run_arm_grid_optimal(
            task,
            run_root=run_root,
            sim_backend=eff_backend,
            catalog=cat,
        )
        task_records.append({
            "task_id": tid,
            "title": str(task.get("title") or ""),
            "category": str(task.get("category") or ""),
            "mode": str(task.get("mode") or ""),
            "expected_feasible": bool(task.get("expected_feasible", True)),
            "b_section_unspecified": bool(task.get("b_section_unspecified", True)),
            "cruise_speed_unspecified": bool(task.get("cruise_speed_unspecified", True)),
            "arms": {
                "v15_agent": arm1_res,
                "pure_llm": arm2_res,
                "rule_baseline": arm3_res,
                "grid_optimal": arm4_res,
            },
        })

    summary = summarize_eval_results(task_records, repeats=eff_repeats)
    budget_after = (
        inspect_budget(eff_budget_dir, policy_path=eff_policy_path, auto_release_unsent=False).to_dict()
        if eff_policy_path.is_file()
        else None
    )

    result_payload: dict[str, Any] = {
        "schema_version": "v15-m3-eval-results-1.0",
        "meta": {
            "mode": mode,
            "sim_backend": eff_backend,
            "generated_at": _utc_now(),
            "benchmark_id": str(benchmark.get("benchmark_id") or ""),
            "model": cfg.model,
            "thinking_type": cfg.thinking_type,
            "reasoning_effort": cfg.reasoning_effort,
            "max_tokens": cfg.max_tokens,
            "repeats": eff_repeats,
            "max_repairs": int(max_repairs),
            "cache_mode": eff_cache_mode,
        },
        "freeze_verification": freeze_info,
        "budget_status_after": budget_after,
        "summary": summary,
        "tasks": task_records,
    }

    results_json_path = safe_out / "eval_results.json"
    results_json_path.write_text(
        json.dumps(result_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    md_text = render_eval_markdown_report(result_payload)
    out_report_path = safe_out / "M3评测报告.md"
    out_report_path.write_text(md_text, encoding="utf-8", newline="\n")

    written_reports = [str(out_report_path)]
    if report_path is not None:
        rp = Path(report_path).resolve()
        assert_writable_project_dir(rp.parent)
        rp.parent.mkdir(parents=True, exist_ok=True)
        rp.write_text(md_text, encoding="utf-8", newline="\n")
        written_reports.append(str(rp))
    elif mode in ("live", "replay") and safe_out.resolve() == DEFAULT_EVAL_OUT_DIR.resolve():
        DEFAULT_EVAL_REPORT_PATH.write_text(md_text, encoding="utf-8", newline="\n")
        written_reports.append(str(DEFAULT_EVAL_REPORT_PATH))

    result_payload["artifacts"] = {
        "results_json": str(results_json_path),
        "reports": written_reports,
        "cache_dir": str(eff_cache_dir),
    }
    return result_payload


def run_eval_m3_cli(argv: list[str] | None = None) -> int:
    """CLI entrypoint wired to ``v15 eval-m3`` via ``MultirotorUavPack.dispatch_cli``."""
    parser = argparse.ArgumentParser(
        prog="v15 eval-m3",
        description="运行 V15 M3 冻结 8 题基准 4 组评测（支持 mock / smoke / live / replay 模式）。",
    )
    parser.add_argument("--mode", choices=("mock", "smoke", "live", "replay"), default=None)
    parser.add_argument("--replay", action="store_true", help="--mode replay 的只读快捷开关")
    parser.add_argument("--out", type=Path, default=DEFAULT_EVAL_OUT_DIR)
    parser.add_argument("--benchmark", type=Path, default=BENCHMARK_PATH)
    parser.add_argument("--manifest", type=Path, default=FREEZE_MANIFEST_PATH)
    parser.add_argument("--cache-dir", dest="cache_dir", type=Path, default=None)
    parser.add_argument("--policy", type=Path, default=None)
    parser.add_argument("--budget-dir", dest="budget_dir", type=Path, default=None)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--base-url", dest="base_url", default=DEFAULT_BASE_URL)
    parser.add_argument("--api-key-env", dest="api_key_env", default=DEFAULT_API_KEY_ENV)
    parser.add_argument("--backend", choices=("rk4", "omc"), default=None)
    parser.add_argument("--tasks", default=None, help="逗号分隔的题号筛选（例如 T01,T02）")
    parser.add_argument("--repeats", type=int, default=DEFAULT_REPEATS)
    parser.add_argument("--max-repairs", dest="max_repairs", type=int, default=DEFAULT_MAX_REPAIR_ROUNDS)
    parser.add_argument("--report", type=Path, default=None)
    parser.add_argument("--json", dest="as_json", action="store_true")
    args = parser.parse_args(argv)

    eff_mode: EvalMode
    if args.replay:
        eff_mode = "replay"
    elif args.mode is not None:
        eff_mode = args.mode
    else:
        eff_mode = "mock"

    task_filter = [x.strip() for x in args.tasks.split(",") if x.strip()] if args.tasks else None

    try:
        res = run_eval_m3(
            mode=eff_mode,
            out_dir=args.out,
            benchmark_path=args.benchmark,
            manifest_path=args.manifest,
            cache_dir=args.cache_dir,
            policy_path=args.policy,
            budget_dir=args.budget_dir,
            model=args.model,
            base_url=args.base_url,
            api_key_env=args.api_key_env,
            sim_backend=args.backend,
            task_ids=task_filter,
            repeats=args.repeats,
            max_repairs=args.max_repairs,
            report_path=args.report,
        )
    except FreezeIntegrityError as exc:
        print(f"[eval-m3] 冻结完整性校验拦截：{exc}", file=sys.stderr)
        if args.as_json:
            print(json.dumps({"status": "freeze_integrity_error", "error": str(exc)}, ensure_ascii=False, indent=2))
        return 2
    except (BudgetError, LlmClientError, LlmCacheMissError, ValueError, FileNotFoundError, OSError) as exc:
        print(f"[eval-m3] 错误：{exc}", file=sys.stderr)
        if args.as_json:
            print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1

    if args.as_json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        s = res["summary"]
        a1 = s["arms"]["v15_agent"]
        a2 = s["arms"]["pure_llm"]
        a3 = s["arms"]["rule_baseline"]
        a4 = s["arms"]["grid_optimal"]
        print(
            f"[eval-m3:{eff_mode}] 完成 {s['task_count']} 题 | "
            f"Agent={a1['tasks_passed']}/{s['task_count']} (误判={a1['physics_false_pass_count']}) | "
            f"PureLLM={a2['repeat_pass_count']}/{a2['repeat_total_count']} (多数={a2['majority_pass_tasks']}/{s['task_count']}) | "
            f"Rule={a3['tasks_passed']}/{s['task_count']} | "
            f"GridOpt={a4['tasks_passed']}/{s['task_count']} | "
            f"费用=US${s['total_eval_cost_usd']}"
        )
        print(f"  结果：{res['artifacts']['results_json']}")
        print(f"  报告：{res['artifacts']['reports'][0]}")
    return 0


__all__ = [
    "DEFAULT_EVAL_MAX_COST_USD",
    "DEFAULT_EVAL_MAX_REQUESTS",
    "DEFAULT_EVAL_OUT_DIR",
    "DEFAULT_EVAL_REPORT_PATH",
    "DEFAULT_REPEATS",
    "build_eval_budget_policy",
    "render_eval_markdown_report",
    "run_eval_m3",
    "run_eval_m3_cli",
]
