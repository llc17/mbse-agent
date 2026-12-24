"""M3 anti-spoiler LLM design & bounded autonomous repair engine for ``multirotor_uav``.

Design invariants:
- Uses a single unified compact catalog menu (physical specs + L0/L1 provenance tags only)
  shared verbatim by both the full V15 Agent and the pure-LLM baseline.
- Enforces strict whitelist sanitization (``sanitize_diagnosis_for_llm``) with recursive
  anti-spoiler assertions: NEVER leaks ``feasible_candidates``, ``minimal_upgrade``,
  ``feasible_speed_reductions``, ``cruise_speed_hint``, raw ``brief_text``, or ``preflight``
  upgrade recommendation text to the LLM.
- Independent single-turn requests per round (never feeds ``reasoning_content`` back).
- Dynamic field & action whitelist:
  - Strictly forbids editing redlines (``min_twr``, ``min_soc_end``, ``v_cutoff_cell_v``).
  - Strictly forbids outputting ``wheelbase_m`` (deterministically derived from kit & rotor_config).
  - If 12-grid ``cruise_speed_mps`` was explicitly filled by the user, locks cruise speed as a
    hard requirement and removes ``adjust_cruise_speed`` from allowed actions.
- Invalid, truncated (``finish_reason != "stop"``), duplicate, or cross-unit-illegal proposals
  do NOT invoke OMC/simulation, yet still consume 1 repair round and inject explicit error feedback.
- Supports both ``free_selection`` (0-round catalog infeasibility early stop -> Round 0 -> up to
  3 repair rounds) and ``repair_only`` (pre-filled ``v1`` -> up to 3 repair rounds) loops.
- Performs OMC + independent RK4 cross-verification; boundary PASS/FAIL disagreement is marked
  ``UNCERTAIN_MARGIN`` and conservatively treated as ``FAIL``.
- Request cache key strictly uses ``(task_id, arm, repeat_or_round_idx, req_sha12)``.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any, Literal, Mapping, Sequence

from mbse_core.eids.judge_eval import ScenarioJudgeInput, evaluate_requirements
from mbse_core.runtime.budget import BudgetBlockedError
from mbse_core.runtime.llm_client import (
    LlmCallResult,
    LlmTransportError,
    OpenAICompatibleLlmClient,
    redact_secrets,
)
from mbse_core.runtime.project_store import assert_writable_project_dir
from mbse_core.sysml.generic_extractor import extract_generic_ir
from mbse_core.sysml.parser import ensure_parser_warmed, parse_sysml

from .catalog import (
    FULL_SPEED_GRID_MPS,
    LoadedCatalog,
    load_catalog,
    prove_task_infeasible_across_catalog,
    recommend_wheelbase_m,
    rotor_config_from_count,
    rotor_count_from_config,
)
from .derivation import derive_from_spec
from .diagnoser import diagnose_uav_project
from .interface_rules import evaluate_multirotor_interface_rules, validate_ir_write_gate
from .reference_solver import simulate_mission_rk4
from .simulator import run_uav_simulation
from .spec_io import load_spec_record, validate_and_normalize_spec
from .sysml_builder import build_and_validate_sysml, read_back_canonical_state_from_sysml
from .versions import apply_design_decision, current_version_id, snapshot_version

AUTO_LOOP_CONFIRM_ACTOR = "m3_auto_loop"
AUTO_LOOP_CONFIRM_MODE = "auto_loop_pending_human"
DEFAULT_MAX_REPAIR_ROUNDS = 3
DECISION_SPEED_MIN_MPS = 2.0
DECISION_SPEED_MAX_MPS = 18.0
TRACE_FILENAME = "m3_design_trace.json"

FORBIDDEN_SPOILER_KEYS: frozenset[str] = frozenset({
    "feasible_candidates",
    "minimal_upgrade",
    "feasible_speed_reductions",
    "cruise_speed_hint",
    "brief_text",
    "best_candidate",
})

FORBIDDEN_SPOILER_PHRASES: tuple[str, ...] = (
    "推荐最小升级",
    "可行升级方案",
    "最小升级基线",
    "无需换件，将巡航速度由",
    "同硬件降巡航速度提示",
    "feasible_candidates",
    "minimal_upgrade",
    "feasible_speed_reductions",
    "cruise_speed_hint",
)

FORBIDDEN_REDLINE_KEYS: frozenset[str] = frozenset({
    "min_twr",
    "min_soc_end",
    "v_cutoff_cell_v",
    "minTwr",
    "minSocEnd",
    "vCutoffCellV",
})

FORBIDDEN_WHEELBASE_KEYS: frozenset[str] = frozenset({
    "wheelbase_m",
    "wheelbaseM",
})

ALLOWED_LLM_DECISION_KEYS: frozenset[str] = frozenset({
    "action",
    "kit_id",
    "battery_id",
    "rotor_config",
    "cruise_speed_mps",
    "rationale",
})

_SAFE_KEY_PART_RE = re.compile(r"[^A-Za-z0-9_.\-]+")
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)

SYSTEM_PROMPT_TEMPLATE = (
    "你是 V15 多旋翼任务无人机 MBSE 系统工程选型与物理闭环修复专家。\n"
    "硬性规则（必须 100% 遵守）：\n"
    "1. 你只能从给定的只读标准配件菜单中选用 kit_id、battery_id 与对称旋翼构型 rotor_config（仅限 X4 或 X6），"
    "严禁编造菜单外的 ID 或篡改器件额定参数。\n"
    "2. 严禁修改任何安全红线（min_twr / min_soc_end / v_cutoff_cell_v）。\n"
    "3. 严禁输出 wheelbase_m 字段（对角轴距由系统根据所选套件与旋翼构型确定性推导，避免几何干涉与 L0 机架失步）。\n"
    "4. 电池电芯串数（cells）必须与动力套件 rated_cells、电调与分电板电压窗匹配；"
    "多轴满油峰值电流与悬停电流必须满足电调、电池 C 倍率及分电板接口要求。\n"
    "5. 巡航速度治理：若任务声明巡航速度为“用户已显式锁定”，则严禁修改 cruise_speed_mps 也严禁使用 adjust_cruise_speed；"
    "若声明为“留空可自由设计”，则可在 [2.0, 18.0] m/s 内合理选型或降速修复。\n"
    "6. 若任务在当前全菜单下物理上确实无法满足 R1-R8 需求，可输出 action='stop_infeasible'。\n"
    "7. 最终回答必须是且仅是一个合法 JSON 对象（不要输出额外散文或多余字段），严格符合给定 JSON Schema。"
)

INITIAL_DESIGN_USER_TEMPLATE = (
    "## 任务目标（自由选型 Round 0）\n"
    "请根据以下 12 格任务简表 A 区需求、补充任务说明与只读标准配件菜单，给出满足 R1-R8 动态仿真需求且"
    "尽量轻量化（在可行前提下起飞总质量更轻、留足 SOC 与压降裕度）的初始配置方案。\n\n"
    "### 任务参数（A 区与红线）\n{mission_json}\n\n"
    "### 任务自然语言说明（若含硬约束必须严格遵守）\n{need_text}\n\n"
    "### 巡航速度约束\n{speed_policy_text}\n\n"
    "### 只读标准配件菜单（统一精简视图）\n{menu_json}\n\n"
    "### 允许输出的 JSON Schema\n{schema_json}\n\n"
    "请直接输出单个合法 JSON 对象（rationale 用简洁中文说明选型与物理裕度依据）。"
)

REPAIR_USER_TEMPLATE = (
    "## 任务目标（有限轮自主修复 · 第 {repair_round}/{max_repairs} 轮）\n"
    "当前方案未通过动态仿真或前置校验。请根据下方定量物理诊断指标与历史尝试摘要，提出一个新的非重复修复方案。\n\n"
    "### 任务参数（A 区与红线，严禁更改）\n{mission_json}\n\n"
    "### 任务自然语言说明（若含硬约束必须严格遵守）\n{need_text}\n\n"
    "### 巡航速度约束\n{speed_policy_text}\n\n"
    "### 当前方案定量诊断（脱剧透白名单视图）\n{diagnosis_json}\n\n"
    "### 只读标准配件菜单（统一精简视图）\n{menu_json}\n\n"
    "### 允许输出的 JSON Schema\n{schema_json}\n\n"
    "请直接输出单个合法 JSON 对象（严禁重复历史已试配置，严禁输出 wheelbase_m 或红线字段）。"
)


class SpoilerLeakageError(AssertionError):
    """Raised if any precomputed answer or upgrade hint leaks into an LLM prompt or sanitized diagnosis."""


class LlmCacheMissError(RuntimeError):
    """Raised in ``replay_only`` cache mode when an expected 4-tuple cache record is absent."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sanitize_cache_segment(raw: str) -> str:
    cleaned = _SAFE_KEY_PART_RE.sub("_", str(raw or "").strip()).strip("_")
    return cleaned or "default"


def make_cache_key(
    task_id: str,
    arm: str,
    repeat_or_round_idx: str | int,
    request_sha256: str,
) -> tuple[str, str, str, str]:
    """Construct the mandatory 4-tuple cache key ``(task_id, arm, repeat_or_round_idx, req_sha12)``."""
    sha12 = str(request_sha256 or "").strip()[:12]
    if len(sha12) < 12:
        raise ValueError(f"request_sha256 长度不足 12 位：{request_sha256!r}")
    return (
        _sanitize_cache_segment(task_id),
        _sanitize_cache_segment(arm),
        _sanitize_cache_segment(str(repeat_or_round_idx)),
        sha12.lower(),
    )


class LlmResponseCache:
    """Deterministic on-disk LLM response cache keyed strictly by ``(task_id, arm, repeat_or_round_idx, req_sha12)``."""

    def __init__(self, cache_dir: Path | str) -> None:
        self.cache_dir = Path(cache_dir).resolve()

    def path_for_key(self, key: tuple[str, str, str, str]) -> Path:
        task_id, arm, idx, sha12 = key
        return self.cache_dir / f"{task_id}__{arm}__{idx}__{sha12}.json"

    def get(
        self,
        task_id: str,
        arm: str,
        repeat_or_round_idx: str | int,
        request_sha256: str,
    ) -> LlmCallResult | None:
        key = make_cache_key(task_id, arm, repeat_or_round_idx, request_sha256)
        p = self.path_for_key(key)
        if not p.is_file():
            return None
        try:
            raw = json.loads(p.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict):
            return None
        if raw.get("cache_key") != list(key):
            return None
        res = raw.get("result")
        if not isinstance(res, dict):
            return None
        return LlmCallResult(
            provider_name=str(res.get("provider_name") or "deepseek"),
            model=str(res.get("model") or ""),
            content=str(res.get("content") or ""),
            reasoning_content=str(res.get("reasoning_content") or ""),
            finish_reason=str(res.get("finish_reason") or ""),
            http_status=int(res.get("http_status", 200)),
            input_tokens=int(res.get("input_tokens", 0)),
            output_tokens=int(res.get("output_tokens", 0)),
            total_tokens=int(res.get("total_tokens", 0)),
            reasoning_tokens=int(res.get("reasoning_tokens", 0)),
            prompt_cache_hit_tokens=int(res.get("prompt_cache_hit_tokens", 0)),
            prompt_cache_miss_tokens=int(res.get("prompt_cache_miss_tokens", 0)),
            actual_cost_usd=Decimal(str(res.get("actual_cost_usd", "0"))),
            elapsed_s=float(res.get("elapsed_s", 0.0)),
            request_sha256=str(res.get("request_sha256") or request_sha256),
            response_sha256=str(res.get("response_sha256") or ""),
            slot_id=str(res.get("slot_id") or ""),
            slot_dir=Path(res["slot_dir"]) if res.get("slot_dir") else None,
            usage_raw=dict(res.get("usage_raw") or {}),
            from_cache=True,
        )

    def put(
        self,
        task_id: str,
        arm: str,
        repeat_or_round_idx: str | int,
        request_sha256: str,
        result: LlmCallResult,
        *,
        request_meta: Mapping[str, Any] | None = None,
    ) -> Path:
        assert_writable_project_dir(self.cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        key = make_cache_key(task_id, arm, repeat_or_round_idx, request_sha256)
        p = self.path_for_key(key)
        res_dict = result.to_dict()
        # Redact any accidental token patterns before writing cache file
        res_dict["content"] = redact_secrets(res_dict.get("content", ""))
        res_dict["reasoning_content"] = redact_secrets(res_dict.get("reasoning_content", ""))
        payload = {
            "schema_version": "v15-m3-llm-cache-1.0",
            "cached_at": _utc_now(),
            "cache_key": list(key),
            "request_meta": dict(request_meta or {}),
            "result": res_dict,
        }
        p.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return p


def build_compact_catalog_menu(catalog: LoadedCatalog | None = None) -> dict[str, Any]:
    """Build the unified compact read-only catalog menu (physical specs + L0/L1 tags only).

    Shared verbatim by both the full V15 Agent and the pure-LLM baseline so both arms observe
    identical physical hardware facts with zero precomputed answers.
    """
    cat = catalog or load_catalog()
    l0 = cat.frozen_l0
    af_fam = l0["airframe_l0_family"]
    av = l0["avionics_default"]
    kits_out: list[dict[str, Any]] = []
    for kid, kit in cat.kits_by_id.items():
        fit = cat.kit_fits[kid]
        kits_out.append({
            "kit_id": kid,
            "tier_rank": int(kit.get("tier_rank", 1)),
            "label": str(kit["label"]),
            "rated_cells": int(kit["rated_cells"]),
            "l1_coverage": str(kit.get("l1_coverage") or ""),
            "motor": {
                "model": str(kit["motor"]["model"]),
                "v_ref_v": float(kit["motor"]["v_ref_v"]),
                "t_max_ref_n": round(float(fit["t_max_ref_n"]), 3),
                "i_max_ref_a": round(float(fit["i_max_ref_a"]), 3),
                "mass_kg": float(kit["motor"]["mass_kg"]),
                "origin_level": str(kit["motor"].get("origin_level") or "L1"),
            },
            "propeller": {
                "model": str(kit["propeller"]["model"]),
                "diameter_m": float(kit["propeller"]["diameter_m"]),
                "mass_kg": float(kit["propeller"]["mass_kg"]),
                "origin_level": str(kit["propeller"].get("origin_level") or "L1"),
            },
            "esc": {
                "cont_current_max_a": float(kit["esc"]["cont_current_max_a"]),
                "burst_current_max_a": float(kit["esc"]["burst_current_max_a"]),
                "cells_min": int(kit["esc"]["cells_min"]),
                "cells_max": int(kit["esc"]["cells_max"]),
                "mass_kg": float(kit["esc"]["mass_kg"]),
                "origin_level": str(kit["esc"].get("origin_level") or "L0"),
            },
            "pdb": {
                "cont_current_max_a": float(kit["pdb"]["cont_current_max_a"]),
                "burst_current_max_a": float(kit["pdb"]["burst_current_max_a"]),
                "cells_min": int(kit["pdb"]["cells_min"]),
                "cells_max": int(kit["pdb"]["cells_max"]),
                "mass_kg": float(kit["pdb"]["mass_kg"]),
                "origin_level": str(kit["pdb"].get("origin_level") or "L0"),
            },
            "recommended_wheelbase_m": {
                "X4": recommend_wheelbase_m(kit, 4),
                "X6": recommend_wheelbase_m(kit, 6),
            },
        })

    bats_out: list[dict[str, Any]] = []
    for bid, bat in cat.batteries_by_id.items():
        bats_out.append({
            "battery_id": bid,
            "label": str(bat["label"]),
            "chemistry": str(bat["chemistry"]),
            "cells": int(bat["cells"]),
            "nominal_voltage_v": float(bat["nominal_voltage_v"]),
            "capacity_ah": float(bat["capacity_ah"]),
            "energy_wh": float(bat["energy_wh"]),
            "cont_c_rate": float(bat["cont_c_rate"]),
            "max_cont_current_a": bat.get("max_cont_current_a"),
            "max_pulse_current_a": bat.get("max_pulse_current_a"),
            "mass_kg": float(bat["mass_kg"]),
            "r_pack_ohm": float(bat["r_pack_ohm"]),
            "r_pack_origin_level": str(bat.get("r_pack_origin_level") or "L0"),
            "origin_level": str(bat.get("origin_level") or "L1"),
        })

    return {
        "schema_version": "v15-uav-compact-menu-1.0",
        "frozen_l0_sha256": cat.frozen_l0_sha256,
        "allowed_rotor_configs": ["X4", "X6"],
        "kits": kits_out,
        "batteries": bats_out,
        "l0_airframe_and_avionics": {
            "airframe_origin": str(af_fam.get("origin") or "L0"),
            "ref_wheelbase_m": float(af_fam["ref_wheelbase_m"]),
            "center_mass_ref_kg": float(af_fam["center_mass_ref_kg"]),
            "arm_mass_per_m_kg": float(af_fam["arm_mass_per_m_kg"]),
            "cd_a_ref_m2": float(af_fam["cd_a_ref_m2"]),
            "fc_mass_kg": float(av["fc_mass_kg"]),
            "avionics_power_w": float(av["avionics_power_w"]),
            "wheelbase_rule": "由系统按 kit_id + rotor_config 自动推导推荐安全轴距，LLM 禁止输出 wheelbase_m。",
        },
        "requirements_r1_to_r8": {
            "R1": "满电静态推重比 >= min_twr",
            "R2": "标称上下界最严落地剩余电量 SOC >= min_soc_end",
            "R3": "全程单节最低负载端压 V_cell_min >= v_cutoff_cell_v（含内阻压降）",
            "R4": "单路电调峰值电流 <= esc.cont_current_max_a",
            "R5": "相邻桨尖安全间隙 > 0 m",
            "R6": "全程完成任务且无电压崩溃（mission.completed == true）",
            "R7": "动态推力裕度 >= 1.0（满压降下不发生推力饱和）",
            "R8": "整包母线峰值电流 <= min(pdb.cont_current_max_a, battery.capacity_ah*cont_c_rate, battery.max_cont_current_a)",
        },
    }


def assert_no_spoiler_leakage(obj: Any, *, context: str = "llm_input") -> None:
    """Recursively verify that ZERO spoiler keys or upgrade-recommendation phrases exist in *obj*."""

    def _walk(node: Any, path: str) -> None:
        if isinstance(node, Mapping):
            for k, v in node.items():
                ks = str(k)
                if ks in FORBIDDEN_SPOILER_KEYS:
                    raise SpoilerLeakageError(
                        f"防剧透断言失败（{context}）：路径 {path}.{ks} 包含禁止泄露字段 {ks!r}。"
                    )
                _walk(v, f"{path}.{ks}")
        elif isinstance(node, (list, tuple)):
            for idx, item in enumerate(node):
                _walk(item, f"{path}[{idx}]")
        elif isinstance(node, str):
            for phrase in FORBIDDEN_SPOILER_PHRASES:
                if phrase in node:
                    raise SpoilerLeakageError(
                        f"防剧透断言失败（{context}）：路径 {path} 包含禁止剧透短语 {phrase!r}。"
                    )

    _walk(obj, "$")


def sanitize_diagnosis_for_llm(
    diagnosis: Mapping[str, Any],
    *,
    current_config: Mapping[str, Any] | None = None,
    judge_payload: Mapping[str, Any] | None = None,
    preflight_result: Any | None = None,
    attempt_history: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Strict whitelist sanitizer stripping all precomputed upgrade/speed hints before feeding the LLM."""
    raw_deficits = diagnosis.get("deficits") if isinstance(diagnosis.get("deficits"), Mapping) else {}
    whitelisted_deficits = {
        k: raw_deficits[k]
        for k in (
            "twr_gap",
            "dynamic_thrust_ratio_gap",
            "thrust_saturated",
            "soc_gap_pct",
            "v_cell_gap_v",
            "esc_current_excess_a",
            "pack_current_excess_a",
            "c_rate_exceeded",
            "tip_clearance_m",
            "mission_completed",
            "voltage_collapsed",
        )
        if k in raw_deficits
    }

    safe_current: dict[str, Any] = {}
    if isinstance(current_config, Mapping):
        for k in ("rotor_config", "kit_id", "battery_id", "cruise_speed_mps", "m_total_kg", "wheelbase_m"):
            if k in current_config:
                safe_current[k] = current_config[k]

    req_metrics: dict[str, dict[str, Any]] = {}
    metrics_summary: dict[str, Any] = {}
    if isinstance(judge_payload, Mapping):
        raw_reqs = judge_payload.get("requirements")
        if isinstance(raw_reqs, Mapping):
            for rid, rinfo in raw_reqs.items():
                if not isinstance(rinfo, Mapping):
                    continue
                req_metrics[str(rid)] = {
                    "status": str(rinfo.get("status") or ""),
                    "measured_value": rinfo.get("measured_value"),
                    "margin": rinfo.get("margin"),
                    "constraint_expr": str(rinfo.get("constraint_expr") or ""),
                }
        raw_mbk = judge_payload.get("metrics_by_key")
        if isinstance(raw_mbk, Mapping):
            for mk in (
                "propulsion.twr",
                "propulsion.dynamic_thrust_ratio",
                "battery.soc_end",
                "battery.v_cell_min",
                "battery.v_bus_min",
                "battery.i_pack_max_a",
                "esc.i_max_a",
                "geometry.tip_clearance_m",
                "mission.completed",
            ):
                if mk in raw_mbk:
                    metrics_summary[mk] = raw_mbk[mk]

    # Only retain safe preflight block_code + interface rule IDs (NEVER upgrade suggestion prose)
    safe_preflight: dict[str, Any] | None = None
    if preflight_result is not None:
        pf_details = (
            preflight_result.details
            if hasattr(preflight_result, "details") and isinstance(preflight_result.details, Mapping)
            else (preflight_result.get("details") if isinstance(preflight_result, Mapping) else {})
        )
        pf_status = (
            getattr(preflight_result, "status", None)
            if not isinstance(preflight_result, Mapping)
            else preflight_result.get("status")
        )
        iface_ids: list[str] = []
        raw_if = (pf_details or {}).get("interface_findings") or []
        if isinstance(raw_if, list):
            for f in raw_if:
                if isinstance(f, Mapping) and str(f.get("severity") or "").upper() == "ERROR":
                    rid = str(f.get("rule_id") or "")
                    tgt = str(f.get("target") or "")
                    if rid:
                        iface_ids.append(f"{rid}:{tgt}" if tgt else rid)
        safe_preflight = {
            "status": str(pf_status or ""),
            "block_code": (pf_details or {}).get("block_code"),
            "interface_error_rules": iface_ids,
        }

    safe_history: list[dict[str, Any]] = []
    for item in attempt_history:
        if not isinstance(item, Mapping):
            continue
        hist_entry: dict[str, Any] = {
            "round_idx": item.get("round_idx"),
            "outcome": str(item.get("outcome") or ""),
            "root_cause_code": str(item.get("root_cause_code") or ""),
            "error_code": str(item.get("error_code") or ""),
            "error_message": str(item.get("error_message") or ""),
        }
        if isinstance(item.get("proposed_config"), Mapping):
            pc = item["proposed_config"]
            hist_entry["proposed_config"] = {
                k: pc[k]
                for k in ("rotor_config", "kit_id", "battery_id", "cruise_speed_mps")
                if k in pc
            }
        if isinstance(item.get("key_metrics"), Mapping):
            km = item["key_metrics"]
            hist_entry["key_metrics"] = {
                k: km[k]
                for k in (
                    "twr",
                    "dynamic_thrust_ratio",
                    "soc_end",
                    "v_cell_min",
                    "i_esc_max_a",
                    "i_pack_max_a",
                    "mission_completed",
                )
                if k in km
            }
        safe_history.append(hist_entry)

    cda_raw = diagnosis.get("cda_sensitivity")
    cda_sens = bool(cda_raw.get("cda_plus20_sensitive", False)) if isinstance(cda_raw, Mapping) else False

    sanitized: dict[str, Any] = {
        "root_cause_code": str(diagnosis.get("root_cause_code") or "UNKNOWN"),
        "verdict": str(diagnosis.get("verdict") or "FAIL"),
        "failed_requirements": [str(x) for x in (diagnosis.get("failed_requirements") or [])],
        "current_config": safe_current,
        "deficits": whitelisted_deficits,
        "metrics_summary": metrics_summary,
        "requirements_r1_to_r8": req_metrics,
        "cda_plus20_sensitive": cda_sens,
        "attempt_history": safe_history,
    }
    if safe_preflight is not None:
        sanitized["preflight"] = safe_preflight

    assert_no_spoiler_leakage(sanitized, context="sanitize_diagnosis_for_llm")
    return sanitized


def build_m3_llm_decision_schema(
    *,
    mode: Literal["initial", "repair"],
    cruise_speed_unspecified: bool,
    fixed_cruise_speed_mps: float | None = None,
) -> dict[str, Any]:
    """Build dynamic M3 LLM decision schema (forbids redlines, ``wheelbase_m``, and locked speed edits)."""
    if mode == "initial":
        allowed_actions = ["apply_design_decision", "stop_infeasible"]
    elif cruise_speed_unspecified:
        allowed_actions = [
            "apply_design_decision",
            "switch_kit",
            "switch_rotor_config",
            "adjust_cruise_speed",
            "stop_infeasible",
        ]
    else:
        allowed_actions = [
            "apply_design_decision",
            "switch_kit",
            "switch_rotor_config",
            "stop_infeasible",
        ]

    props: dict[str, Any] = {
        "action": {
            "type": "string",
            "enum": allowed_actions,
        },
        "rotor_config": {
            "type": "string",
            "enum": ["X4", "X6"],
        },
        "kit_id": {
            "type": "string",
        },
        "battery_id": {
            "type": "string",
        },
        "rationale": {
            "type": "string",
            "minLength": 1,
        },
    }
    if cruise_speed_unspecified:
        props["cruise_speed_mps"] = {
            "type": "number",
            "minimum": DECISION_SPEED_MIN_MPS,
            "maximum": DECISION_SPEED_MAX_MPS,
        }

    desc = (
        "M3 LLM 受控选型/修复决策载荷：严禁输出 wheelbase_m 与红线字段（min_twr/min_soc_end/v_cutoff_cell_v）。"
        + (
            "巡航速度允许在 [2.0, 18.0] m/s 自由设计与调速。"
            if cruise_speed_unspecified
            else f"巡航速度已由用户锁定为 {fixed_cruise_speed_mps} m/s，禁止修改。"
        )
    )
    return {
        "type": "object",
        "description": desc,
        "required": ["action", "rationale"],
        "additionalProperties": False,
        "properties": props,
    }


def extract_json_object_from_text(text: str) -> dict[str, Any]:
    """Parse a single JSON object from raw text or a single Markdown ```json fenced block."""
    raw = str(text or "").strip()
    if not raw:
        raise ValueError("LLM 返回正文为空，未包含 JSON 决策对象。")

    # 1. Direct JSON object
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass

    # 2. Markdown fenced JSON block
    fenced = _FENCED_JSON_RE.findall(raw)
    if fenced:
        for cand in reversed(fenced):
            try:
                obj = json.loads(cand.strip())
                if isinstance(obj, dict):
                    return obj
            except ValueError:
                continue

    # 3. Fallback: locate first balanced JSON object via raw_decode
    decoder = json.JSONDecoder()
    idx = raw.find("{")
    while idx != -1:
        try:
            obj, _end = decoder.raw_decode(raw, idx)
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
        idx = raw.find("{", idx + 1)

    raise ValueError("无法从 LLM 响应中提取合法 JSON 对象。")


@dataclass(frozen=True)
class ValidatedProposal:
    valid: bool
    is_stop: bool = False
    error_code: str = ""
    error_message: str = ""
    normalized_decision: dict[str, Any] = field(default_factory=dict)
    target_config: dict[str, Any] = field(default_factory=dict)
    signature: tuple[str, str, str, float] | None = None


def _config_signature(
    rotor_config: str,
    kit_id: str,
    battery_id: str,
    cruise_speed_mps: float,
) -> tuple[str, str, str, float]:
    return (
        str(rotor_config).strip().upper(),
        str(kit_id).strip(),
        str(battery_id).strip(),
        round(float(cruise_speed_mps), 3),
    )


def validate_llm_proposal(
    raw_content: str,
    *,
    finish_reason: str,
    mode: Literal["initial", "repair"],
    spec: Mapping[str, Any],
    cruise_speed_unspecified: bool,
    catalog: LoadedCatalog,
    current_config: Mapping[str, Any] | None = None,
    tried_signatures: set[tuple[str, str, str, float]] | None = None,
) -> ValidatedProposal:
    """Validate an LLM response against truncation, JSON, M3 whitelist, interface, and duplicate guards."""
    if str(finish_reason or "").strip().lower() != "stop":
        return ValidatedProposal(
            valid=False,
            error_code="TRUNCATED_OUTPUT",
            error_message=f"LLM 输出被截断或非正常结束（finish_reason={finish_reason!r} != 'stop'），不运行仿真并消耗 1 轮额度。",
        )

    try:
        payload = extract_json_object_from_text(raw_content)
    except ValueError as exc:
        return ValidatedProposal(
            valid=False,
            error_code="INVALID_JSON",
            error_message=f"JSON 解析失败：{exc}",
        )

    # Hard forbidden checks: redlines, wheelbase_m, unknown keys
    redline_hits = sorted(k for k in payload if k in FORBIDDEN_REDLINE_KEYS)
    if redline_hits:
        return ValidatedProposal(
            valid=False,
            error_code="FORBIDDEN_REDLINE_EDIT",
            error_message=f"安全红线拦截：严禁 LLM 输出或修改红线字段 {redline_hits}。",
        )

    wb_hits = sorted(k for k in payload if k in FORBIDDEN_WHEELBASE_KEYS)
    if wb_hits:
        return ValidatedProposal(
            valid=False,
            error_code="FORBIDDEN_WHEELBASE_FIELD",
            error_message=f"轴距治理拦截：M3 严禁 LLM 输出 {wb_hits}（由系统按套件与构型确定性推导推荐轴距）。",
        )

    unknown = sorted(k for k in payload if k not in ALLOWED_LLM_DECISION_KEYS)
    if unknown:
        return ValidatedProposal(
            valid=False,
            error_code="UNKNOWN_FIELD",
            error_message=f"决策包含非法附加字段 {unknown}。",
        )

    action = payload.get("action")
    if not isinstance(action, str) or not action.strip():
        return ValidatedProposal(
            valid=False,
            error_code="INVALID_ACTION",
            error_message="缺少非空字符串字段 action。",
        )
    action = action.strip()

    rationale = payload.get("rationale")
    if not isinstance(rationale, str) or not rationale.strip():
        return ValidatedProposal(
            valid=False,
            error_code="MISSING_RATIONALE",
            error_message="缺少非空字符串字段 rationale。",
        )
    rationale = rationale.strip()

    fixed_speed = float(spec["cruise_speed_mps"])
    allowed_actions = set(
        build_m3_llm_decision_schema(
            mode=mode,
            cruise_speed_unspecified=cruise_speed_unspecified,
            fixed_cruise_speed_mps=fixed_speed,
        )["properties"]["action"]["enum"]
    )
    if action not in allowed_actions:
        if action == "adjust_cruise_speed" and not cruise_speed_unspecified:
            return ValidatedProposal(
                valid=False,
                error_code="FIXED_CRUISE_SPEED_VIOLATION",
                error_message=(
                    f"用户已显式锁定巡航速度为 {fixed_speed:.2f} m/s，禁止使用 adjust_cruise_speed。"
                ),
            )
        return ValidatedProposal(
            valid=False,
            error_code="INVALID_ACTION",
            error_message=f"当前阶段不允许 action={action!r}（允许：{sorted(allowed_actions)}）。",
        )

    for str_field in ("kit_id", "battery_id", "rotor_config"):
        if str_field in payload and payload[str_field] is not None and not isinstance(payload[str_field], str):
            return ValidatedProposal(
                valid=False,
                error_code="INVALID_FIELD_TYPE",
                error_message=f"字段 {str_field} 必须为字符串。",
            )

    req_kit = payload["kit_id"].strip() if isinstance(payload.get("kit_id"), str) and payload["kit_id"].strip() else None
    req_bat = payload["battery_id"].strip() if isinstance(payload.get("battery_id"), str) and payload["battery_id"].strip() else None
    req_cfg = payload["rotor_config"].strip() if isinstance(payload.get("rotor_config"), str) and payload["rotor_config"].strip() else None
    req_speed_raw = payload.get("cruise_speed_mps")

    # Handle fixed cruise speed rule strictly
    req_speed: float | None = None
    if req_speed_raw is not None and req_speed_raw != "":
        if isinstance(req_speed_raw, bool):
            return ValidatedProposal(
                valid=False,
                error_code="INVALID_FIELD_TYPE",
                error_message="cruise_speed_mps 必须为有限数值，禁止布尔值。",
            )
        try:
            speed_val = float(req_speed_raw)
        except (TypeError, ValueError):
            return ValidatedProposal(
                valid=False,
                error_code="INVALID_FIELD_TYPE",
                error_message=f"cruise_speed_mps 无法解析为数值：{req_speed_raw!r}",
            )
        if not math.isfinite(speed_val):
            return ValidatedProposal(
                valid=False,
                error_code="INVALID_FIELD_TYPE",
                error_message=f"cruise_speed_mps 必须为有限数值：{req_speed_raw!r}",
            )
        if not cruise_speed_unspecified:
            if abs(speed_val - fixed_speed) > 1e-6:
                return ValidatedProposal(
                    valid=False,
                    error_code="FIXED_CRUISE_SPEED_VIOLATION",
                    error_message=(
                        f"用户已显式填写巡航速度 {fixed_speed:.2f} m/s 为硬性需求，禁止将其改为 {speed_val:.2f} m/s。"
                    ),
                )
            req_speed = None  # Exact echo of locked speed -> keep locked without mutating
        else:
            if not (DECISION_SPEED_MIN_MPS <= speed_val <= DECISION_SPEED_MAX_MPS):
                return ValidatedProposal(
                    valid=False,
                    error_code="SPEED_OUT_OF_RANGE",
                    error_message=(
                        f"cruise_speed_mps={speed_val} 超出 M3 允许范围 [{DECISION_SPEED_MIN_MPS}, {DECISION_SPEED_MAX_MPS}] m/s。"
                    ),
                )
            req_speed = round(speed_val, 3)

    present_mut = [
        name
        for name, val in (
            ("kit_id", req_kit),
            ("battery_id", req_bat),
            ("rotor_config", req_cfg),
            ("cruise_speed_mps", req_speed),
        )
        if val is not None
    ]

    if action == "stop_infeasible":
        if present_mut:
            return ValidatedProposal(
                valid=False,
                error_code="INVALID_STOP_PAYLOAD",
                error_message=f"action='stop_infeasible' 不得携带修改字段 {present_mut}。",
            )
        return ValidatedProposal(
            valid=True,
            is_stop=True,
            normalized_decision={"action": "stop_infeasible", "rationale": rationale},
        )

    if mode == "initial":
        missing_init = [k for k, v in (("rotor_config", req_cfg), ("kit_id", req_kit), ("battery_id", req_bat)) if v is None]
        if cruise_speed_unspecified and req_speed is None:
            missing_init.append("cruise_speed_mps")
        if missing_init:
            return ValidatedProposal(
                valid=False,
                error_code="INCOMPLETE_INITIAL_DESIGN",
                error_message=f"自由选型 Round 0 必须显式提供完整字段，当前缺少：{missing_init}。",
            )
    else:
        if action == "adjust_cruise_speed":
            if req_speed is None or any(k != "cruise_speed_mps" for k in present_mut):
                return ValidatedProposal(
                    valid=False,
                    error_code="ACTION_FIELD_MISMATCH",
                    error_message="action='adjust_cruise_speed' 仅允许且必须提供 cruise_speed_mps。",
                )
        elif action == "switch_rotor_config":
            if req_cfg is None or any(k != "rotor_config" for k in present_mut):
                return ValidatedProposal(
                    valid=False,
                    error_code="ACTION_FIELD_MISMATCH",
                    error_message="action='switch_rotor_config' 仅允许且必须提供 rotor_config。",
                )
        elif action == "switch_kit":
            if (req_kit is None and req_bat is None) or any(k not in ("kit_id", "battery_id") for k in present_mut):
                return ValidatedProposal(
                    valid=False,
                    error_code="ACTION_FIELD_MISMATCH",
                    error_message="action='switch_kit' 仅允许且至少须提供 kit_id 或 battery_id。",
                )
        elif not present_mut:
            return ValidatedProposal(
                valid=False,
                error_code="EMPTY_MUTATION",
                error_message="决策未包含任何可修改字段（kit_id / battery_id / rotor_config / cruise_speed_mps）。",
            )

    base_cfg = dict(current_config or spec)
    target_kit = req_kit or str(base_cfg["kit_id"])
    if target_kit not in catalog.kits_by_id:
        return ValidatedProposal(
            valid=False,
            error_code="UNKNOWN_CATALOG_ID",
            error_message=f"未知套件 kit_id={target_kit!r}（仅允许：{list(catalog.list_kit_ids())}）。",
        )

    if req_bat is not None:
        target_bat = req_bat
        if target_bat not in catalog.batteries_by_id:
            return ValidatedProposal(
                valid=False,
                error_code="UNKNOWN_CATALOG_ID",
                error_message=f"未知电池 battery_id={target_bat!r}（仅允许：{list(catalog.list_battery_ids())}）。",
            )
    else:
        old_bat = str(base_cfg["battery_id"])
        new_kit_cells = int(catalog.get_kit(target_kit)["rated_cells"])
        old_bat_cells = int(catalog.get_battery(old_bat)["cells"]) if old_bat in catalog.batteries_by_id else new_kit_cells
        if new_kit_cells != old_bat_cells:
            target_bat = str(catalog.default_battery_for_kit(target_kit)["battery_id"])
        else:
            target_bat = old_bat

    raw_target_cfg = req_cfg if req_cfg is not None else str(base_cfg["rotor_config"])
    try:
        target_n = rotor_count_from_config(raw_target_cfg)
        target_cfg = rotor_config_from_count(target_n)
    except ValueError as exc:
        return ValidatedProposal(
            valid=False,
            error_code="INVALID_ROTOR_CONFIG",
            error_message=str(exc),
        )

    target_speed = (
        float(req_speed)
        if req_speed is not None
        else (float(base_cfg["cruise_speed_mps"]) if cruise_speed_unspecified else fixed_speed)
    )
    sig = _config_signature(target_cfg, target_kit, target_bat, target_speed)
    if tried_signatures and sig in tried_signatures:
        return ValidatedProposal(
            valid=False,
            error_code="DUPLICATE_PROPOSAL",
            error_message=(
                f"重复提案拦截：配置 ({target_cfg}, {target_kit}, {target_bat}, {target_speed:.2f} m/s) "
                "已在历史轮次中尝试过，必须实质更改方案。"
            ),
            target_config={
                "rotor_config": target_cfg,
                "kit_id": target_kit,
                "battery_id": target_bat,
                "cruise_speed_mps": round(target_speed, 3),
            },
            signature=sig,
        )

    # Cross-unit interface legality check BEFORE touching model.sysml or running OMC
    kit_obj = catalog.get_kit(target_kit)
    bat_obj = catalog.get_battery(target_bat)
    rec_wb = recommend_wheelbase_m(kit_obj, target_n)
    cand_spec = dict(spec)
    cand_spec.update({
        "rotor_config": target_cfg,
        "kit_id": target_kit,
        "battery_id": target_bat,
        "cruise_speed_mps": round(target_speed, 3),
        "wheelbase_m": rec_wb,
        "wheelbase_auto_derived": True,
    })
    derived = derive_from_spec(cand_spec, catalog=catalog)
    iface_findings = evaluate_multirotor_interface_rules(
        n_rotors=target_n,
        battery_cells=int(bat_obj["cells"]),
        battery_capacity_ah=float(bat_obj["capacity_ah"]),
        battery_cont_c_rate=float(bat_obj["cont_c_rate"]),
        battery_chemistry=str(bat_obj["chemistry"]),
        battery_r_pack_ohm=float(bat_obj["r_pack_ohm"]),
        battery_mass_kg=float(bat_obj["mass_kg"]),
        battery_max_cont_a=bat_obj.get("max_cont_current_a"),
        battery_max_pulse_a=bat_obj.get("max_pulse_current_a"),
        battery_v_cutoff_cell_v=float(spec["v_cutoff_cell_v"]),
        motor_rated_cells=int(kit_obj["rated_cells"]),
        i_max_ref_a=float(derived["i_max_ref_a"]),
        esc_cont_current_a=float(kit_obj["esc"]["cont_current_max_a"]),
        esc_burst_current_a=float(kit_obj["esc"]["burst_current_max_a"]),
        esc_cells_min=int(kit_obj["esc"]["cells_min"]),
        esc_cells_max=int(kit_obj["esc"]["cells_max"]),
        pdb_cont_current_a=float(kit_obj["pdb"]["cont_current_max_a"]),
        pdb_burst_current_a=float(kit_obj["pdb"]["burst_current_max_a"]),
        pdb_cells_min=int(kit_obj["pdb"]["cells_min"]),
        pdb_cells_max=int(kit_obj["pdb"]["cells_max"]),
        wheelbase_m=rec_wb,
        prop_diameter_m=float(kit_obj["propeller"]["diameter_m"]),
        airframe_dry_mass_kg=float(derived["airframe_dry_mass_kg"]),
        airframe_cd_area_m2=float(derived["cd_a_m2"]),
        payload_mass_kg=float(spec["payload_mass_kg"]),
        range_oneway_m=float(spec["range_oneway_m"]),
        cruise_alt_m=float(spec["cruise_alt_m"]),
        target_hover_s=float(spec["target_hover_s"]),
        cruise_speed_mps=round(target_speed, 3),
        hover_total_current_a=float(derived["hover_total_current_a"]),
        hover_esc_current_a=float(derived["hover_esc_current_a"]),
    )
    iface_errs = [f"[{f.rule_id}] {f.message}" for f in iface_findings if f.severity == "ERROR"]
    if iface_errs:
        return ValidatedProposal(
            valid=False,
            error_code="ILLEGAL_INTERFACE",
            error_message="跨单机接口非法组合拦截（未运行 OMC）：" + "；".join(iface_errs),
            target_config={
                "rotor_config": target_cfg,
                "kit_id": target_kit,
                "battery_id": target_bat,
                "cruise_speed_mps": round(target_speed, 3),
                "wheelbase_m": rec_wb,
            },
            signature=sig,
        )

    clean_decision: dict[str, Any] = {
        "action": action,
        "rationale": rationale,
    }
    if req_kit is not None:
        clean_decision["kit_id"] = target_kit
    if req_bat is not None:
        clean_decision["battery_id"] = target_bat
    if req_cfg is not None:
        clean_decision["rotor_config"] = target_cfg
    if req_speed is not None:
        clean_decision["cruise_speed_mps"] = round(target_speed, 3)

    return ValidatedProposal(
        valid=True,
        is_stop=False,
        normalized_decision=clean_decision,
        target_config={
            "rotor_config": target_cfg,
            "kit_id": target_kit,
            "battery_id": target_bat,
            "cruise_speed_mps": round(target_speed, 3),
            "wheelbase_m": rec_wb,
            "m_total_kg": round(float(derived["mass_breakdown_kg"]["total_takeoff"]), 4),
        },
        signature=sig,
    )


def crosscheck_omc_with_rk4(
    project_dir: Path,
    omc_judge_payload: Mapping[str, Any],
    *,
    catalog: LoadedCatalog | None = None,
) -> dict[str, Any]:
    """Independently verify an OMC verdict against pure-Python RK4 (``dt=0.05 s``) on nominal bounds.

    If OMC and RK4 disagree on PASS vs FAIL at a critical margin, returns
    ``crosscheck_status="UNCERTAIN_MARGIN"`` and ``effective_verdict="FAIL"``.
    """
    pdir = Path(project_dir)
    sysml_path = pdir / "model.sysml"
    if not sysml_path.is_file():
        return {
            "crosscheck_status": "ERROR",
            "effective_verdict": "FAIL",
            "omc_verdict": str(omc_judge_payload.get("verdict") or "UNKNOWN"),
            "rk4_verdict": "ERROR",
            "error": f"缺少 {sysml_path}",
        }

    cat = catalog or load_catalog()
    ensure_parser_warmed(announce=False)
    sysml_text = sysml_path.read_text(encoding="utf-8-sig")
    parsed = parse_sysml(sysml_text)
    ir = extract_generic_ir(parsed)
    canon = read_back_canonical_state_from_sysml(sysml_text, catalog=cat)
    derived = canon["derived"]
    tip_clear = float(derived["tip_clearance_m"])
    base_params = dict(derived["sim_params"])

    p_low = dict(base_params, forward_power_bound=0)
    p_up = dict(base_params, forward_power_bound=1)
    rk_low = simulate_mission_rk4(p_low, dt=0.05, record_trajectory=False)
    rk_up = simulate_mission_rk4(p_up, dt=0.05, record_trajectory=False)

    def _to_m(r: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "propulsion.twr": float(r["twr_static"]),
            "propulsion.twr_min_dynamic": float(r["twr_min_dynamic"]),
            "propulsion.dynamic_thrust_ratio": float(r.get("dynamic_thrust_ratio", r["twr_min_dynamic"])),
            "battery.soc_end": float(r["soc_end"]),
            "battery.v_cell_min": float(r["v_cell_min_v"]),
            "battery.v_bus_min": float(r["v_bus_min_v"]),
            "battery.i_pack_max_a": float(r["i_pack_max_a"]),
            "esc.i_max_a": float(r["i_esc_max_a"]),
            "geometry.tip_clearance_m": float(tip_clear),
            "mission.completed": bool(r["mission_completed"]),
        }

    rk_inputs = [
        ScenarioJudgeInput("mission_lower", "RK4 标称下界", _to_m(rk_low)),
        ScenarioJudgeInput("mission_upper", "RK4 标称上界", _to_m(rk_up)),
    ]
    rk_outcomes = evaluate_requirements(ir.requirements, rk_inputs)
    rk4_verdict = "PASS" if all(o.status == "PASS" for o in rk_outcomes.values()) else "FAIL"
    omc_verdict = str(omc_judge_payload.get("verdict") or "FAIL").upper()

    rk_metrics = {
        "propulsion.twr": round(min(float(rk_low["twr_static"]), float(rk_up["twr_static"])), 4),
        "propulsion.dynamic_thrust_ratio": round(
            min(float(rk_low["dynamic_thrust_ratio"]), float(rk_up["dynamic_thrust_ratio"])), 4
        ),
        "battery.soc_end": round(min(float(rk_low["soc_end"]), float(rk_up["soc_end"])), 5),
        "battery.v_cell_min": round(min(float(rk_low["v_cell_min_v"]), float(rk_up["v_cell_min_v"])), 5),
        "battery.i_pack_max_a": round(max(float(rk_low["i_pack_max_a"]), float(rk_up["i_pack_max_a"])), 4),
        "esc.i_max_a": round(max(float(rk_low["i_esc_max_a"]), float(rk_up["i_esc_max_a"])), 4),
        "mission.completed": bool(rk_low["mission_completed"] and rk_up["mission_completed"]),
    }

    omc_mbk = omc_judge_payload.get("metrics_by_key") if isinstance(omc_judge_payload.get("metrics_by_key"), Mapping) else {}
    metric_diffs: dict[str, dict[str, Any]] = {}
    max_rel_pct = 0.0
    for k, rk_val in rk_metrics.items():
        if k not in omc_mbk:
            continue
        omc_val = omc_mbk[k]
        if isinstance(rk_val, bool) or isinstance(omc_val, bool):
            metric_diffs[k] = {"omc": omc_val, "rk4": rk_val, "match": bool(omc_val) == bool(rk_val)}
        else:
            f_omc = float(omc_val)
            f_rk = float(rk_val)
            rel_pct = abs(f_omc - f_rk) / max(abs(f_omc), abs(f_rk), 1e-6) * 100.0
            max_rel_pct = max(max_rel_pct, rel_pct)
            metric_diffs[k] = {
                "omc": round(f_omc, 5),
                "rk4": round(f_rk, 5),
                "abs_diff": round(abs(f_omc - f_rk), 6),
                "rel_diff_pct": round(rel_pct, 4),
            }

    omc_reqs = omc_judge_payload.get("requirements") if isinstance(omc_judge_payload.get("requirements"), Mapping) else {}
    req_disagreements: list[dict[str, Any]] = []
    for rid, rk_out in rk_outcomes.items():
        omc_st = str((omc_reqs.get(rid) or {}).get("status") or "") if isinstance(omc_reqs.get(rid), Mapping) else ""
        if omc_st and omc_st != rk_out.status:
            req_disagreements.append({"req_id": rid, "omc_status": omc_st, "rk4_status": rk_out.status})

    if omc_verdict != rk4_verdict:
        return {
            "crosscheck_status": "UNCERTAIN_MARGIN",
            "effective_verdict": "FAIL",
            "omc_verdict": omc_verdict,
            "rk4_verdict": rk4_verdict,
            "max_rel_diff_pct": round(max_rel_pct, 4),
            "requirement_disagreements": req_disagreements,
            "metric_diffs": metric_diffs,
            "note": (
                f"临界边缘分歧（OMC={omc_verdict}, RK4={rk4_verdict}），按 M3 规则标为 UNCERTAIN_MARGIN 并保守计 FAIL。"
            ),
        }

    return {
        "crosscheck_status": "AGREED",
        "effective_verdict": omc_verdict,
        "omc_verdict": omc_verdict,
        "rk4_verdict": rk4_verdict,
        "max_rel_diff_pct": round(max_rel_pct, 4),
        "requirement_disagreements": req_disagreements,
        "metric_diffs": metric_diffs,
        "note": f"OMC 与独立 RK4 结论一致（{omc_verdict}，最大相对偏差 {max_rel_pct:.4f}%）。",
    }


def build_initial_design_messages(
    spec: Mapping[str, Any],
    *,
    need: str,
    cruise_speed_unspecified: bool,
    catalog: LoadedCatalog,
) -> list[dict[str, str]]:
    """Build single-turn [system, user] messages for Round 0 free selection (spoiler-checked)."""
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
    speed_policy = (
        "12 格表巡航速度留空：允许在 [2.0, 18.0] m/s 自由设计并输出 cruise_speed_mps。"
        if cruise_speed_unspecified
        else f"12 格表已显式填写巡航速度为 {float(spec['cruise_speed_mps']):.2f} m/s（硬性需求，禁止改动）。"
    )
    menu = build_compact_catalog_menu(catalog)
    schema = build_m3_llm_decision_schema(
        mode="initial",
        cruise_speed_unspecified=cruise_speed_unspecified,
        fixed_cruise_speed_mps=float(spec["cruise_speed_mps"]),
    )
    user_text = INITIAL_DESIGN_USER_TEMPLATE.format(
        mission_json=json.dumps(mission_a, ensure_ascii=False, indent=2),
        need_text=(need.strip() or "（无附加自然语言说明）"),
        speed_policy_text=speed_policy,
        menu_json=json.dumps(menu, ensure_ascii=False, indent=2),
        schema_json=json.dumps(schema, ensure_ascii=False, indent=2),
    )
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT_TEMPLATE},
        {"role": "user", "content": user_text},
    ]
    assert_no_spoiler_leakage(messages, context="build_initial_design_messages")
    return messages


def build_repair_messages(
    spec: Mapping[str, Any],
    *,
    need: str,
    cruise_speed_unspecified: bool,
    sanitized_diagnosis: Mapping[str, Any],
    repair_round: int,
    max_repairs: int,
    catalog: LoadedCatalog,
) -> list[dict[str, str]]:
    """Build single-turn [system, user] messages for repair round *repair_round* (spoiler-checked)."""
    assert_no_spoiler_leakage(sanitized_diagnosis, context="build_repair_messages:diagnosis")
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
    speed_policy = (
        "12 格表巡航速度留空：允许自由调整 cruise_speed_mps（[2.0, 18.0] m/s）或使用 adjust_cruise_speed。"
        if cruise_speed_unspecified
        else f"12 格表已显式锁定巡航速度为 {float(spec['cruise_speed_mps']):.2f} m/s，严禁更改巡航速度且禁止使用 adjust_cruise_speed。"
    )
    menu = build_compact_catalog_menu(catalog)
    schema = build_m3_llm_decision_schema(
        mode="repair",
        cruise_speed_unspecified=cruise_speed_unspecified,
        fixed_cruise_speed_mps=float(spec["cruise_speed_mps"]),
    )
    user_text = REPAIR_USER_TEMPLATE.format(
        repair_round=repair_round,
        max_repairs=max_repairs,
        mission_json=json.dumps(mission_a, ensure_ascii=False, indent=2),
        need_text=(need.strip() or "（无附加自然语言说明）"),
        speed_policy_text=speed_policy,
        diagnosis_json=json.dumps(sanitized_diagnosis, ensure_ascii=False, indent=2),
        menu_json=json.dumps(menu, ensure_ascii=False, indent=2),
        schema_json=json.dumps(schema, ensure_ascii=False, indent=2),
    )
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT_TEMPLATE},
        {"role": "user", "content": user_text},
    ]
    assert_no_spoiler_leakage(messages, context="build_repair_messages")
    return messages


def invoke_llm_with_cache(
    llm_client: OpenAICompatibleLlmClient,
    messages: Sequence[Mapping[str, Any]],
    *,
    task_id: str,
    arm: str,
    repeat_or_round_idx: str | int,
    cache: LlmResponseCache | None = None,
    cache_mode: Literal["off", "read_write", "replay_only"] = "read_write",
    budget_project_dir: Path | str | None = None,
    policy_path: Path | str | None = None,
    category: str = "design",
    action: str = "uav_design",
    record_subdir: Path | str | None = None,
    is_repair: bool = False,
    current_sysml_sha256: str | None = None,
) -> tuple[LlmCallResult, tuple[str, str, str, str]]:
    """Invoke ``llm_client`` through the mandatory 4-tuple cache ``(task_id, arm, repeat_or_round_idx, req_sha12)``."""
    payload = llm_client.build_request_payload(messages)
    req_sha = llm_client.compute_request_sha256(payload)
    key = make_cache_key(task_id, arm, repeat_or_round_idx, req_sha)

    if cache is not None and cache_mode in ("read_write", "replay_only"):
        hit = cache.get(task_id, arm, repeat_or_round_idx, req_sha)
        if hit is not None:
            return hit, key
        if cache_mode == "replay_only":
            raise LlmCacheMissError(
                f"replay_only 模式未命中缓存键 {key}（缓存目录：{cache.cache_dir}，严格禁止发起联网调用）。"
            )

    res = llm_client.chat_completion(
        messages,
        budget_project_dir=budget_project_dir,
        policy_path=policy_path,
        category=category,
        action=action,
        record_subdir=record_subdir,
        is_repair=is_repair,
        current_sysml_sha256=current_sysml_sha256,
    )
    if cache is not None and cache_mode == "read_write":
        cache.put(
            task_id,
            arm,
            repeat_or_round_idx,
            req_sha,
            res,
            request_meta={
                "model": llm_client.config.model,
                "task_id": task_id,
                "arm": arm,
                "repeat_or_round_idx": str(repeat_or_round_idx),
                "request_sha256": req_sha,
            },
        )
    return res, key


def _write_initial_sysml_from_proposal(
    safe_dir: Path,
    spec: Mapping[str, Any],
    target_cfg: Mapping[str, Any],
    *,
    action: str,
    rationale: str,
    catalog: LoadedCatalog,
) -> dict[str, Any]:
    """Deterministically build ``model.sysml`` and snapshot ``v1`` from an initial LLM proposal."""
    cand_spec = dict(spec)
    cand_spec.update({
        "rotor_config": str(target_cfg["rotor_config"]),
        "kit_id": str(target_cfg["kit_id"]),
        "battery_id": str(target_cfg["battery_id"]),
        "cruise_speed_mps": round(float(target_cfg["cruise_speed_mps"]), 3),
        "wheelbase_m": float(target_cfg["wheelbase_m"]),
        "wheelbase_auto_derived": True,
    })
    pkg = f"MultirotorUAV_{safe_dir.name}"
    sysml_text, parse_mode, ir, errors = build_and_validate_sysml(
        cand_spec,
        catalog=catalog,
        package_name=pkg,
    )
    if errors:
        raise ValueError("初始方案生成 SysML 校验失败：" + "; ".join(errors))
    gate_errs = validate_ir_write_gate(ir)
    if gate_errs:
        raise ValueError("初始方案物理/接口门禁失败：" + "; ".join(gate_errs))

    sysml_path = safe_dir / "model.sysml"
    sysml_path.write_text(sysml_text, encoding="utf-8", newline="\n")
    vid, _vdir = snapshot_version(
        safe_dir,
        reason=f"m3_initial_design:{target_cfg['rotor_config']}/{target_cfg['kit_id']}/{target_cfg['battery_id']}",
        version_id="v1",
        include_matching_artifacts=False,
        extra_meta={
            "action": action,
            "rationale": rationale,
            "current": dict(target_cfg),
            "parse_mode": parse_mode,
        },
    )
    return {
        "version_id": vid,
        "sysml_sha256": hashlib.sha256(sysml_path.read_bytes()).hexdigest(),
        "parse_mode": parse_mode,
    }


def _auto_confirm_for_loop(safe_dir: Path, *, note: str) -> dict[str, Any]:
    """Auto-confirm current ``model.sysml`` with transparent ``auto_loop_pending_human`` tag."""
    from .pack import MultirotorUavPack

    pack = MultirotorUavPack()
    conf = pack.confirm_design(
        safe_dir,
        actor=AUTO_LOOP_CONFIRM_ACTOR,
        note=note,
        confirmation_mode=AUTO_LOOP_CONFIRM_MODE,
    )
    return {
        "status": conf.status,
        "sysml_sha256": conf.sysml_sha256,
        "actor": conf.actor,
        "confirmation_mode": AUTO_LOOP_CONFIRM_MODE,
        "issues": list(conf.issues),
    }


def _extract_key_metrics_from_judge(judge_payload: Mapping[str, Any]) -> dict[str, Any]:
    mbk = judge_payload.get("metrics_by_key") if isinstance(judge_payload.get("metrics_by_key"), Mapping) else {}
    return {
        "twr": mbk.get("propulsion.twr"),
        "dynamic_thrust_ratio": mbk.get("propulsion.dynamic_thrust_ratio"),
        "soc_end": mbk.get("battery.soc_end"),
        "v_cell_min": mbk.get("battery.v_cell_min"),
        "i_esc_max_a": mbk.get("esc.i_max_a"),
        "i_pack_max_a": mbk.get("battery.i_pack_max_a"),
        "mission_completed": mbk.get("mission.completed"),
    }


def _run_verified_sim(
    safe_dir: Path,
    *,
    sim_backend: str,
    crosscheck_rk4: bool,
    catalog: LoadedCatalog,
) -> dict[str, Any]:
    sim = run_uav_simulation(safe_dir, backend=sim_backend, catalog=catalog)
    if sim.get("status") not in ("PASS", "FAIL"):
        return {
            "sim_status": str(sim.get("status") or "ERROR"),
            "effective_verdict": "FAIL",
            "crosscheck_status": "SIM_ERROR",
            "judge": sim.get("judge") or {},
            "issues": list(sim.get("issues") or []),
            "crosscheck": None,
        }
    judge_payload = sim.get("judge") or {}
    if sim_backend == "omc" and crosscheck_rk4:
        cc = crosscheck_omc_with_rk4(safe_dir, judge_payload, catalog=catalog)
        return {
            "sim_status": str(sim["status"]),
            "effective_verdict": str(cc["effective_verdict"]),
            "crosscheck_status": str(cc["crosscheck_status"]),
            "judge": judge_payload,
            "issues": list(sim.get("issues") or []),
            "crosscheck": cc,
        }
    return {
        "sim_status": str(sim["status"]),
        "effective_verdict": str(sim["status"]),
        "crosscheck_status": "RK4_ONLY" if sim_backend == "rk4" else "SKIPPED",
        "judge": judge_payload,
        "issues": list(sim.get("issues") or []),
        "crosscheck": None,
    }


def _read_current_config_from_project(safe_dir: Path, catalog: LoadedCatalog) -> dict[str, Any] | None:
    sysml_path = safe_dir / "model.sysml"
    if not sysml_path.is_file():
        return None
    canon = read_back_canonical_state_from_sysml(sysml_path.read_text(encoding="utf-8-sig"), catalog=catalog)
    sp = canon["spec"]
    der = canon["derived"]
    return {
        "rotor_config": str(sp["rotor_config"]),
        "kit_id": str(sp["kit_id"]),
        "battery_id": str(sp["battery_id"]),
        "cruise_speed_mps": round(float(sp["cruise_speed_mps"]), 3),
        "wheelbase_m": round(float(sp["wheelbase_m"]), 4),
        "m_total_kg": round(float(der["mass_breakdown_kg"]["total_takeoff"]), 4),
    }


def run_uav_llm_design_loop(
    project_dir: Path | str,
    *,
    llm_client: OpenAICompatibleLlmClient,
    mode: Literal["auto", "free_selection", "repair_only"] = "auto",
    max_repair_rounds: int = DEFAULT_MAX_REPAIR_ROUNDS,
    sim_backend: str = "rk4",
    crosscheck_rk4: bool = True,
    budget_project_dir: Path | str | None = None,
    policy_path: Path | str | None = None,
    record_subdir: Path | str | None = None,
    task_id: str | None = None,
    arm: str = "v15_agent",
    cache_dir: Path | str | None = None,
    cache_mode: Literal["off", "read_write", "replay_only"] = "read_write",
    catalog: LoadedCatalog | None = None,
    spec_override: Mapping[str, Any] | None = None,
    need_override: str | None = None,
    b_section_unspecified_override: bool | None = None,
    cruise_speed_unspecified_override: bool | None = None,
) -> dict[str, Any]:
    """Run the full M3 UAV LLM design & bounded autonomous repair loop (free-selection or repair-only)."""
    safe_dir = assert_writable_project_dir(project_dir)
    cat = catalog or load_catalog()
    eff_task_id = str(task_id or safe_dir.name)
    cache = LlmResponseCache(cache_dir) if cache_dir is not None else None
    eff_budget_dir = Path(budget_project_dir).resolve() if budget_project_dir is not None else None

    rec = load_spec_record(safe_dir)
    if spec_override is not None:
        norm_spec, errs, _w = validate_and_normalize_spec(dict(spec_override), catalog=cat)
        if errs:
            raise ValueError("任务简表校验失败：" + "; ".join(errs))
        spec = norm_spec
        need = str(need_override if need_override is not None else (rec.get("need", "") if rec else ""))
        b_unspec = (
            bool(b_section_unspecified_override)
            if b_section_unspecified_override is not None
            else bool(rec.get("b_section_unspecified", False) if rec else False)
        )
        speed_unspec = (
            bool(cruise_speed_unspecified_override)
            if cruise_speed_unspecified_override is not None
            else bool(rec.get("cruise_speed_unspecified", False) if rec else False)
        )
    else:
        if rec is None:
            from .pack import MultirotorUavPack

            sr = MultirotorUavPack().read_spec(safe_dir)
            if sr.status != "ok":
                raise ValueError("读取 12 格任务简表失败：" + "; ".join(sr.warnings))
            rec = load_spec_record(safe_dir)
        assert rec is not None
        spec = dict(rec["spec"])
        need = str(need_override if need_override is not None else rec.get("need", ""))
        b_unspec = (
            bool(b_section_unspecified_override)
            if b_section_unspecified_override is not None
            else bool(rec.get("b_section_unspecified", False))
        )
        speed_unspec = (
            bool(cruise_speed_unspecified_override)
            if cruise_speed_unspecified_override is not None
            else bool(rec.get("cruise_speed_unspecified", False))
        )

    sysml_exists = (safe_dir / "model.sysml").is_file()
    if mode == "auto":
        eff_mode: Literal["free_selection", "repair_only"] = (
            "free_selection" if (b_unspec and not sysml_exists) else "repair_only"
        )
    else:
        eff_mode = mode

    trace_rounds: list[dict[str, Any]] = []
    attempt_history: list[dict[str, Any]] = []
    tried_signatures: set[tuple[str, str, str, float]] = set()
    llm_calls = 0
    cache_hits = 0
    sim_runs = 0
    total_input_tokens = 0
    total_output_tokens = 0
    total_reasoning_tokens = 0
    total_cost_usd = Decimal("0")
    last_judge: dict[str, Any] = {}
    last_crosscheck: dict[str, Any] | None = None

    def _persist_and_return(status: str, message: str, *, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        final_cfg = _read_current_config_from_project(safe_dir, cat)
        summary: dict[str, Any] = {
            "schema_version": "v15-m3-design-trace-1.0",
            "generated_at": _utc_now(),
            "task_id": eff_task_id,
            "arm": arm,
            "mode": eff_mode,
            "status": status,
            "verdict": "PASS" if status == "PASS" else ("INFEASIBLE" if status == "EARLY_STOP_INFEASIBLE" else "FAIL"),
            "b_section_unspecified": b_unspec,
            "cruise_speed_unspecified": speed_unspec,
            "max_repair_rounds": int(max_repair_rounds),
            "repair_rounds_used": sum(1 for r in trace_rounds if r.get("phase") == "repair"),
            "llm_calls": llm_calls,
            "cache_hits": cache_hits,
            "sim_runs": sim_runs,
            "total_input_tokens": total_input_tokens,
            "total_output_tokens": total_output_tokens,
            "total_reasoning_tokens": total_reasoning_tokens,
            "total_cost_usd": str(total_cost_usd),
            "version_id": current_version_id(safe_dir) if (safe_dir / "model.sysml").is_file() else None,
            "final_config": final_cfg,
            "last_crosscheck": last_crosscheck,
            "message": message,
            "rounds": trace_rounds,
        }
        if extra:
            summary.update(extra)
        (safe_dir / TRACE_FILENAME).write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return summary

    # Step 0: 0-cost catalog infeasibility proof -> 0-round, 0-API early stop
    infeas_proof = prove_task_infeasible_across_catalog(
        cat,
        payload_mass_kg=float(spec["payload_mass_kg"]),
        range_oneway_m=float(spec["range_oneway_m"]),
        cruise_alt_m=float(spec["cruise_alt_m"]),
        target_hover_s=float(spec["target_hover_s"]),
        min_twr=float(spec["min_twr"]),
        min_soc_end=float(spec["min_soc_end"]),
        v_cutoff_cell_v=float(spec["v_cutoff_cell_v"]),
        fixed_cruise_speed_mps=None if speed_unspec else float(spec["cruise_speed_mps"]),
        speed_grid=FULL_SPEED_GRID_MPS,
        stop_on_first_feasible=True,
    )
    if infeas_proof["infeasible"]:
        safe_proof = {k: v for k, v in infeas_proof.items() if k != "best_candidate"}
        return _persist_and_return(
            "EARLY_STOP_INFEASIBLE",
            f"0 轮早停（0 API 费用）：{safe_proof['summary']}",
            extra={"infeasibility_proof": safe_proof},
        )

    # Phase 1: Initial state establishment (free_selection Round 0 vs repair_only v1 baseline)
    last_round_error: dict[str, Any] | None = None
    if eff_mode == "repair_only":
        if not (safe_dir / "model.sysml").is_file():
            from .pack import MultirotorUavPack

            sb = MultirotorUavPack().build_sysml(safe_dir)
            if sb.status != "ok":
                return _persist_and_return(
                    "INITIAL_BUILD_FAILED",
                    "纯修复模式初始化 v1 model.sysml 失败：" + "; ".join(sb.errors),
                )
        cur_cfg = _read_current_config_from_project(safe_dir, cat)
        assert cur_cfg is not None
        v1_sig = _config_signature(
            cur_cfg["rotor_config"],
            cur_cfg["kit_id"],
            cur_cfg["battery_id"],
            cur_cfg["cruise_speed_mps"],
        )
        tried_signatures.add(v1_sig)

        conf = _auto_confirm_for_loop(safe_dir, note="m3_auto_loop_repair_baseline_v1")
        if conf["status"] != "CONFIRMED":
            return _persist_and_return(
                "CONFIRM_BLOCKED",
                "初始 v1 无法通过 eIDS 确认：" + "; ".join(conf["issues"]),
                extra={"confirm": conf},
            )
        sim_runs += 1
        sim_res = _run_verified_sim(safe_dir, sim_backend=sim_backend, crosscheck_rk4=crosscheck_rk4, catalog=cat)
        last_judge = sim_res["judge"]
        last_crosscheck = sim_res["crosscheck"]
        dg0 = diagnose_uav_project(safe_dir, save=False, catalog=cat)

        trace_rounds.append({
            "round_idx": 0,
            "phase": "baseline_v1",
            "version_id": current_version_id(safe_dir),
            "proposed_config": cur_cfg,
            "sim_ran": True,
            "sim_status": sim_res["sim_status"],
            "effective_verdict": sim_res["effective_verdict"],
            "crosscheck_status": sim_res["crosscheck_status"],
            "root_cause_code": str(dg0.get("root_cause_code") or ""),
            "key_metrics": _extract_key_metrics_from_judge(last_judge),
        })
        attempt_history.append({
            "round_idx": 0,
            "outcome": sim_res["effective_verdict"],
            "proposed_config": cur_cfg,
            "root_cause_code": str(dg0.get("root_cause_code") or ""),
            "error_code": "UNCERTAIN_MARGIN" if sim_res["crosscheck_status"] == "UNCERTAIN_MARGIN" else "",
            "error_message": (sim_res["crosscheck"] or {}).get("note", "") if sim_res["crosscheck_status"] == "UNCERTAIN_MARGIN" else "",
            "key_metrics": _extract_key_metrics_from_judge(last_judge),
        })
        if sim_res["effective_verdict"] == "PASS":
            return _persist_and_return("PASS", "初始配置 v1 已直接通过动态仿真验证（0 轮修复）。")
    else:
        # Free-selection Round 0: ask LLM for initial configuration
        init_msgs = build_initial_design_messages(
            spec,
            need=need,
            cruise_speed_unspecified=speed_unspec,
            catalog=cat,
        )
        try:
            call_res, cache_key = invoke_llm_with_cache(
                llm_client,
                init_msgs,
                task_id=eff_task_id,
                arm=arm,
                repeat_or_round_idx="round_0",
                cache=cache,
                cache_mode=cache_mode,
                budget_project_dir=eff_budget_dir,
                policy_path=policy_path,
                category="design",
                action=f"{eff_task_id}_round_0",
                record_subdir=record_subdir,
                is_repair=False,
            )
        except BudgetBlockedError as exc:
            return _persist_and_return(
                "BUDGET_BLOCKED",
                f"Round 0 预算受阻（{exc.status}）：{exc}",
                extra={"budget_status": exc.status},
            )
        except LlmTransportError as exc:
            return _persist_and_return(
                "LLM_TRANSPORT_ERROR",
                f"Round 0 传输失败（outbound_sent={exc.outbound_sent}）：{exc}",
                extra={"outbound_sent": exc.outbound_sent, "error_code": exc.error_code},
            )

        llm_calls += 1
        if call_res.from_cache:
            cache_hits += 1
        total_input_tokens += call_res.input_tokens
        total_output_tokens += call_res.output_tokens
        total_reasoning_tokens += call_res.reasoning_tokens
        total_cost_usd += call_res.actual_cost_usd

        val0 = validate_llm_proposal(
            call_res.content,
            finish_reason=call_res.finish_reason,
            mode="initial",
            spec=spec,
            cruise_speed_unspecified=speed_unspec,
            catalog=cat,
            current_config=None,
            tried_signatures=tried_signatures,
        )
        if not val0.valid:
            last_round_error = {
                "root_cause_code": val0.error_code,
                "verdict": "FAIL",
                "failed_requirements": [],
                "deficits": {},
                "error_code": val0.error_code,
                "error_message": val0.error_message,
            }
            trace_rounds.append({
                "round_idx": 0,
                "phase": "initial_design",
                "cache_key": list(cache_key),
                "from_cache": call_res.from_cache,
                "finish_reason": call_res.finish_reason,
                "valid": False,
                "error_code": val0.error_code,
                "error_message": val0.error_message,
                "sim_ran": False,
                "outcome": "INVALID_PROPOSAL",
                "input_tokens": call_res.input_tokens,
                "output_tokens": call_res.output_tokens,
                "reasoning_tokens": call_res.reasoning_tokens,
                "cost_usd": str(call_res.actual_cost_usd),
            })
            attempt_history.append({
                "round_idx": 0,
                "outcome": "INVALID_PROPOSAL",
                "proposed_config": val0.target_config,
                "root_cause_code": val0.error_code,
                "error_code": val0.error_code,
                "error_message": val0.error_message,
            })
        elif val0.is_stop:
            trace_rounds.append({
                "round_idx": 0,
                "phase": "initial_design",
                "cache_key": list(cache_key),
                "from_cache": call_res.from_cache,
                "finish_reason": call_res.finish_reason,
                "valid": True,
                "decision": val0.normalized_decision,
                "sim_ran": False,
                "outcome": "STOPPED_BY_LLM",
                "input_tokens": call_res.input_tokens,
                "output_tokens": call_res.output_tokens,
                "reasoning_tokens": call_res.reasoning_tokens,
                "cost_usd": str(call_res.actual_cost_usd),
            })
            return _persist_and_return(
                "STOPPED_BY_LLM",
                f"LLM 在 Round 0 输出 stop_infeasible：{val0.normalized_decision.get('rationale', '')}",
            )
        else:
            assert val0.signature is not None
            tried_signatures.add(val0.signature)
            built0 = _write_initial_sysml_from_proposal(
                safe_dir,
                spec,
                val0.target_config,
                action=val0.normalized_decision["action"],
                rationale=val0.normalized_decision["rationale"],
                catalog=cat,
            )
            conf0 = _auto_confirm_for_loop(safe_dir, note="m3_auto_loop_round_0")
            if conf0["status"] != "CONFIRMED":
                return _persist_and_return(
                    "CONFIRM_BLOCKED",
                    "Round 0 方案无法通过 eIDS 确认：" + "; ".join(conf0["issues"]),
                    extra={"confirm": conf0},
                )
            sim_runs += 1
            sim_res0 = _run_verified_sim(safe_dir, sim_backend=sim_backend, crosscheck_rk4=crosscheck_rk4, catalog=cat)
            last_judge = sim_res0["judge"]
            last_crosscheck = sim_res0["crosscheck"]
            dg0 = diagnose_uav_project(safe_dir, save=False, catalog=cat)
            trace_rounds.append({
                "round_idx": 0,
                "phase": "initial_design",
                "cache_key": list(cache_key),
                "from_cache": call_res.from_cache,
                "finish_reason": call_res.finish_reason,
                "valid": True,
                "version_id": built0["version_id"],
                "decision": val0.normalized_decision,
                "proposed_config": val0.target_config,
                "sim_ran": True,
                "sim_status": sim_res0["sim_status"],
                "effective_verdict": sim_res0["effective_verdict"],
                "crosscheck_status": sim_res0["crosscheck_status"],
                "root_cause_code": str(dg0.get("root_cause_code") or ""),
                "key_metrics": _extract_key_metrics_from_judge(last_judge),
                "input_tokens": call_res.input_tokens,
                "output_tokens": call_res.output_tokens,
                "reasoning_tokens": call_res.reasoning_tokens,
                "cost_usd": str(call_res.actual_cost_usd),
            })
            attempt_history.append({
                "round_idx": 0,
                "outcome": sim_res0["effective_verdict"],
                "proposed_config": val0.target_config,
                "root_cause_code": str(dg0.get("root_cause_code") or ""),
                "error_code": "UNCERTAIN_MARGIN" if sim_res0["crosscheck_status"] == "UNCERTAIN_MARGIN" else "",
                "error_message": (sim_res0["crosscheck"] or {}).get("note", "") if sim_res0["crosscheck_status"] == "UNCERTAIN_MARGIN" else "",
                "key_metrics": _extract_key_metrics_from_judge(last_judge),
            })
            if sim_res0["effective_verdict"] == "PASS":
                return _persist_and_return(
                    "PASS",
                    f"Round 0 自由选型首轮即 PASS（{built0['version_id']}：{val0.target_config['rotor_config']} / "
                    f"{val0.target_config['kit_id']} / {val0.target_config['battery_id']}）。",
                )

    # Phase 2: Bounded autonomous repair loop (1 .. max_repair_rounds)
    for repair_idx in range(1, max(0, int(max_repair_rounds)) + 1):
        cur_cfg = _read_current_config_from_project(safe_dir, cat)
        if cur_cfg is not None and (safe_dir / "judge.json").is_file():
            raw_diag = diagnose_uav_project(safe_dir, save=False, catalog=cat)
        else:
            raw_diag = dict(last_round_error or {
                "root_cause_code": "INITIAL_PROPOSAL_INVALID",
                "verdict": "FAIL",
                "failed_requirements": [],
                "deficits": {},
            })

        sanitized_diag = sanitize_diagnosis_for_llm(
            raw_diag,
            current_config=cur_cfg,
            judge_payload=last_judge if cur_cfg is not None else None,
            attempt_history=attempt_history,
        )
        # If no model exists yet, request full initial design schema inside repair round
        req_mode: Literal["initial", "repair"] = "initial" if cur_cfg is None else "repair"
        repair_msgs = build_repair_messages(
            spec,
            need=need,
            cruise_speed_unspecified=speed_unspec,
            sanitized_diagnosis=sanitized_diag,
            repair_round=repair_idx,
            max_repairs=max_repair_rounds,
            catalog=cat,
        )
        try:
            call_res, cache_key = invoke_llm_with_cache(
                llm_client,
                repair_msgs,
                task_id=eff_task_id,
                arm=arm,
                repeat_or_round_idx=f"repair_{repair_idx}",
                cache=cache,
                cache_mode=cache_mode,
                budget_project_dir=eff_budget_dir,
                policy_path=policy_path,
                category="repair",
                action=f"{eff_task_id}_repair",
                record_subdir=record_subdir,
                is_repair=True,
            )
        except BudgetBlockedError as exc:
            return _persist_and_return(
                "BUDGET_BLOCKED",
                f"修复第 {repair_idx} 轮预算受阻（{exc.status}）：{exc}",
                extra={"budget_status": exc.status},
            )
        except LlmTransportError as exc:
            return _persist_and_return(
                "LLM_TRANSPORT_ERROR",
                f"修复第 {repair_idx} 轮传输失败（outbound_sent={exc.outbound_sent}）：{exc}",
                extra={"outbound_sent": exc.outbound_sent, "error_code": exc.error_code},
            )

        llm_calls += 1
        if call_res.from_cache:
            cache_hits += 1
        total_input_tokens += call_res.input_tokens
        total_output_tokens += call_res.output_tokens
        total_reasoning_tokens += call_res.reasoning_tokens
        total_cost_usd += call_res.actual_cost_usd

        val_r = validate_llm_proposal(
            call_res.content,
            finish_reason=call_res.finish_reason,
            mode=req_mode,
            spec=spec,
            cruise_speed_unspecified=speed_unspec,
            catalog=cat,
            current_config=cur_cfg,
            tried_signatures=tried_signatures,
        )
        if not val_r.valid:
            # Invalid / truncated / duplicate / illegal proposal: do NOT run OMC, DO consume 1 repair round
            last_round_error = {
                "root_cause_code": val_r.error_code,
                "verdict": "FAIL",
                "failed_requirements": [],
                "deficits": {},
                "error_code": val_r.error_code,
                "error_message": val_r.error_message,
            }
            trace_rounds.append({
                "round_idx": repair_idx,
                "phase": "repair",
                "cache_key": list(cache_key),
                "from_cache": call_res.from_cache,
                "finish_reason": call_res.finish_reason,
                "valid": False,
                "error_code": val_r.error_code,
                "error_message": val_r.error_message,
                "proposed_config": val_r.target_config,
                "sim_ran": False,
                "outcome": "INVALID_PROPOSAL",
                "input_tokens": call_res.input_tokens,
                "output_tokens": call_res.output_tokens,
                "reasoning_tokens": call_res.reasoning_tokens,
                "cost_usd": str(call_res.actual_cost_usd),
            })
            attempt_history.append({
                "round_idx": repair_idx,
                "outcome": "INVALID_PROPOSAL",
                "proposed_config": val_r.target_config,
                "root_cause_code": val_r.error_code,
                "error_code": val_r.error_code,
                "error_message": val_r.error_message,
            })
            continue

        if val_r.is_stop:
            trace_rounds.append({
                "round_idx": repair_idx,
                "phase": "repair",
                "cache_key": list(cache_key),
                "from_cache": call_res.from_cache,
                "finish_reason": call_res.finish_reason,
                "valid": True,
                "decision": val_r.normalized_decision,
                "sim_ran": False,
                "outcome": "STOPPED_BY_LLM",
                "input_tokens": call_res.input_tokens,
                "output_tokens": call_res.output_tokens,
                "reasoning_tokens": call_res.reasoning_tokens,
                "cost_usd": str(call_res.actual_cost_usd),
            })
            return _persist_and_return(
                "STOPPED_BY_LLM",
                f"LLM 在修复第 {repair_idx} 轮选择早停（stop_infeasible）：{val_r.normalized_decision.get('rationale', '')}",
            )

        assert val_r.signature is not None
        tried_signatures.add(val_r.signature)

        try:
            if cur_cfg is None:
                applied = _write_initial_sysml_from_proposal(
                    safe_dir,
                    spec,
                    val_r.target_config,
                    action=val_r.normalized_decision["action"],
                    rationale=val_r.normalized_decision["rationale"],
                    catalog=cat,
                )
                new_vid = applied["version_id"]
            else:
                applied = apply_design_decision(safe_dir, val_r.normalized_decision, catalog=cat)
                new_vid = str(applied["version_id"])
        except (ValueError, KeyError, FileNotFoundError) as exc:
            # Atomic write gate caught an error -> do NOT run OMC, consume 1 round
            trace_rounds.append({
                "round_idx": repair_idx,
                "phase": "repair",
                "cache_key": list(cache_key),
                "from_cache": call_res.from_cache,
                "finish_reason": call_res.finish_reason,
                "valid": False,
                "error_code": "APPLY_GATE_REJECTED",
                "error_message": str(exc),
                "decision": val_r.normalized_decision,
                "proposed_config": val_r.target_config,
                "sim_ran": False,
                "outcome": "INVALID_PROPOSAL",
                "input_tokens": call_res.input_tokens,
                "output_tokens": call_res.output_tokens,
                "reasoning_tokens": call_res.reasoning_tokens,
                "cost_usd": str(call_res.actual_cost_usd),
            })
            attempt_history.append({
                "round_idx": repair_idx,
                "outcome": "INVALID_PROPOSAL",
                "proposed_config": val_r.target_config,
                "root_cause_code": "APPLY_GATE_REJECTED",
                "error_code": "APPLY_GATE_REJECTED",
                "error_message": str(exc),
            })
            continue

        conf_r = _auto_confirm_for_loop(safe_dir, note=f"m3_auto_loop_repair_{repair_idx}")
        if conf_r["status"] != "CONFIRMED":
            trace_rounds.append({
                "round_idx": repair_idx,
                "phase": "repair",
                "cache_key": list(cache_key),
                "version_id": new_vid,
                "valid": False,
                "error_code": "CONFIRM_BLOCKED",
                "error_message": "; ".join(conf_r["issues"]),
                "sim_ran": False,
                "outcome": "CONFIRM_BLOCKED",
            })
            attempt_history.append({
                "round_idx": repair_idx,
                "outcome": "CONFIRM_BLOCKED",
                "proposed_config": val_r.target_config,
                "root_cause_code": "CONFIRM_BLOCKED",
                "error_code": "CONFIRM_BLOCKED",
                "error_message": "; ".join(conf_r["issues"]),
            })
            continue

        sim_runs += 1
        sim_res_r = _run_verified_sim(safe_dir, sim_backend=sim_backend, crosscheck_rk4=crosscheck_rk4, catalog=cat)
        last_judge = sim_res_r["judge"]
        last_crosscheck = sim_res_r["crosscheck"]
        dg_r = diagnose_uav_project(safe_dir, save=False, catalog=cat)

        trace_rounds.append({
            "round_idx": repair_idx,
            "phase": "repair",
            "cache_key": list(cache_key),
            "from_cache": call_res.from_cache,
            "finish_reason": call_res.finish_reason,
            "valid": True,
            "version_id": new_vid,
            "decision": val_r.normalized_decision,
            "proposed_config": val_r.target_config,
            "sim_ran": True,
            "sim_status": sim_res_r["sim_status"],
            "effective_verdict": sim_res_r["effective_verdict"],
            "crosscheck_status": sim_res_r["crosscheck_status"],
            "root_cause_code": str(dg_r.get("root_cause_code") or ""),
            "key_metrics": _extract_key_metrics_from_judge(last_judge),
            "input_tokens": call_res.input_tokens,
            "output_tokens": call_res.output_tokens,
            "reasoning_tokens": call_res.reasoning_tokens,
            "cost_usd": str(call_res.actual_cost_usd),
        })
        attempt_history.append({
            "round_idx": repair_idx,
            "outcome": sim_res_r["effective_verdict"],
            "proposed_config": val_r.target_config,
            "root_cause_code": str(dg_r.get("root_cause_code") or ""),
            "error_code": "UNCERTAIN_MARGIN" if sim_res_r["crosscheck_status"] == "UNCERTAIN_MARGIN" else "",
            "error_message": (sim_res_r["crosscheck"] or {}).get("note", "") if sim_res_r["crosscheck_status"] == "UNCERTAIN_MARGIN" else "",
            "key_metrics": _extract_key_metrics_from_judge(last_judge),
        })
        if sim_res_r["effective_verdict"] == "PASS":
            return _persist_and_return(
                "PASS",
                f"修复第 {repair_idx} 轮翻绿 PASS（{new_vid}：{val_r.target_config['rotor_config']} / "
                f"{val_r.target_config['kit_id']} / {val_r.target_config['battery_id']} / "
                f"v={val_r.target_config['cruise_speed_mps']:.2f} m/s）。",
            )

    final_status = (
        "UNCERTAIN_MARGIN"
        if (last_crosscheck is not None and last_crosscheck.get("crosscheck_status") == "UNCERTAIN_MARGIN")
        else "FAIL_MAX_REPAIRS"
    )
    return _persist_and_return(
        final_status,
        f"已耗尽最多 {max_repair_rounds} 轮修复仍未通过动态仿真（状态={final_status}，现场与证据已完整留存）。",
    )


def run_uav_llm_single_design(
    project_dir: Path | str,
    *,
    llm_client: OpenAICompatibleLlmClient,
    sim_backend: str = "rk4",
    crosscheck_rk4: bool = True,
    budget_project_dir: Path | str | None = None,
    policy_path: Path | str | None = None,
    record_subdir: Path | str | None = None,
    task_id: str | None = None,
    arm: str = "v15_single_design",
    cache_dir: Path | str | None = None,
    cache_mode: Literal["off", "read_write", "replay_only"] = "read_write",
    catalog: LoadedCatalog | None = None,
) -> dict[str, Any]:
    """Single-shot LLM design (Round 0 only, ``max_repair_rounds=0``)."""
    return run_uav_llm_design_loop(
        project_dir,
        llm_client=llm_client,
        mode="free_selection",
        max_repair_rounds=0,
        sim_backend=sim_backend,
        crosscheck_rk4=crosscheck_rk4,
        budget_project_dir=budget_project_dir,
        policy_path=policy_path,
        record_subdir=record_subdir,
        task_id=task_id,
        arm=arm,
        cache_dir=cache_dir,
        cache_mode=cache_mode,
        catalog=catalog,
    )


__all__ = [
    "ALLOWED_LLM_DECISION_KEYS",
    "AUTO_LOOP_CONFIRM_ACTOR",
    "AUTO_LOOP_CONFIRM_MODE",
    "DECISION_SPEED_MAX_MPS",
    "DECISION_SPEED_MIN_MPS",
    "DEFAULT_MAX_REPAIR_ROUNDS",
    "FORBIDDEN_REDLINE_KEYS",
    "FORBIDDEN_SPOILER_KEYS",
    "FORBIDDEN_SPOILER_PHRASES",
    "FORBIDDEN_WHEELBASE_KEYS",
    "INITIAL_DESIGN_USER_TEMPLATE",
    "LlmCacheMissError",
    "LlmResponseCache",
    "REPAIR_USER_TEMPLATE",
    "SYSTEM_PROMPT_TEMPLATE",
    "SpoilerLeakageError",
    "TRACE_FILENAME",
    "ValidatedProposal",
    "assert_no_spoiler_leakage",
    "build_compact_catalog_menu",
    "build_initial_design_messages",
    "build_m3_llm_decision_schema",
    "build_repair_messages",
    "crosscheck_omc_with_rk4",
    "extract_json_object_from_text",
    "invoke_llm_with_cache",
    "make_cache_key",
    "run_uav_llm_design_loop",
    "run_uav_llm_single_design",
    "sanitize_diagnosis_for_llm",
    "validate_llm_proposal",
]
