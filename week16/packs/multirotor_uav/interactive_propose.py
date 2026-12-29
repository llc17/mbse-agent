"""Stage-1 Human-in-the-Loop Interactive LLM Proposal for ``multirotor_uav``.

Design invariants:
- Strictly READ-ONLY reuse of frozen ``llm_designer.py`` prompt construction, JSON parsing,
  anti-spoiler assertions, and catalog/interface validation (ZERO edits to ``llm_designer.py``).
- Executes ONLY Stage 1 when Section B is blank and ``model.sysml`` does not yet exist:
  1) 0-cost full-catalog infeasibility early stop (prevents futile API spend);
  2) Single-turn LLM free-selection proposal (official ``max_tokens=393216``, budget-governed);
  3) Deterministic build & interface-gate validation of canonical ``model.sysml`` (``v1``);
  4) Backup original blank-B ``无人机任务简表.xlsx`` and write completed 12-grid spec back
     (keeping Excel form, ``spec_record.json``, and ``model.sysml`` 100% consistent).
- NEVER auto-signs ``confirm_receipt.json``, NEVER assembles ``model.mo`` / ``manifest.json``,
  and NEVER runs simulation (``judge.json`` / ``flight_profile.svg``) so the user can review
  and tweak the proposal directly in V15 Studio before confirming and simulating.
- Zero imports from ``v14_*``, ``week14``, or ``week15``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import shutil
from typing import Any, Literal, Mapping

from mbse_core.runtime.budget import BudgetBlockedError
from mbse_core.runtime.llm_client import (
    LlmTransportError,
    OpenAICompatibleLlmClient,
)
from mbse_core.runtime.project_store import (
    assert_writable_project_dir,
    read_project_manifest,
    write_project_manifest,
)

from .catalog import (
    FULL_SPEED_GRID_MPS,
    LoadedCatalog,
    load_catalog,
    prove_task_infeasible_across_catalog,
)
from .derivation import derive_from_spec
from .interface_rules import validate_ir_write_gate
from .llm_designer import (
    LlmResponseCache,
    build_initial_design_messages,
    invoke_llm_with_cache,
    validate_llm_proposal,
)
from .spec_io import (
    SPEC_12_FIELDS,
    SPEC_XLSX_FILENAME,
    load_spec_record,
    save_spec_record,
    validate_and_normalize_spec,
    write_spec_xlsx,
)
from .sysml_builder import build_and_validate_sysml
from .versions import snapshot_version

PROPOSE_TRACE_FILENAME = "llm_propose_trace.json"
SPEC_BACKUP_FILENAME = "无人机任务简表_原表备份.xlsx"


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def run_uav_llm_interactive_propose(
    project_dir: Path | str,
    *,
    llm_client: OpenAICompatibleLlmClient,
    budget_project_dir: Path | str | None = None,
    policy_path: Path | str | None = None,
    record_subdir: Path | str | None = None,
    task_id: str | None = None,
    arm: str = "v15_interactive_propose",
    cache_dir: Path | str | None = None,
    cache_mode: Literal["off", "read_write", "replay_only"] = "read_write",
    catalog: LoadedCatalog | None = None,
    spec_override: Mapping[str, Any] | None = None,
    need_override: str | None = None,
    cruise_speed_unspecified_override: bool | None = None,
) -> dict[str, Any]:
    """Run Stage-1 LLM free-selection proposal, update 12-grid Excel, and build ``model.sysml`` (v1).

    Strictly stops BEFORE confirmation, Modelica assembly, and simulation so the user can inspect
    and edit the generated model in V15 Studio.
    """
    safe_dir = assert_writable_project_dir(project_dir)
    cat = catalog or load_catalog()
    eff_task_id = str(task_id or safe_dir.name)
    cache = LlmResponseCache(cache_dir) if cache_dir is not None else None
    eff_budget_dir = Path(budget_project_dir).resolve() if budget_project_dir is not None else None

    if (safe_dir / "model.sysml").is_file():
        raise ValueError(
            "当前项目已存在规范正本 model.sysml；阶段 1 交互提案仅用于 B 区留空且尚未生成正本的初始阶段。"
        )

    rec = load_spec_record(safe_dir)
    if spec_override is not None:
        norm_spec, errs, _w = validate_and_normalize_spec(dict(spec_override), catalog=cat)
        if errs:
            raise ValueError("任务简表校验失败：" + "; ".join(errs))
        spec = norm_spec
        need = str(need_override if need_override is not None else (rec.get("need", "") if rec else ""))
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
        speed_unspec = (
            bool(cruise_speed_unspecified_override)
            if cruise_speed_unspecified_override is not None
            else bool(rec.get("cruise_speed_unspecified", False))
        )

    def _persist(payload: dict[str, Any]) -> dict[str, Any]:
        full = {
            "schema_version": "v15-uav-interactive-propose-1.0",
            "generated_at": _utc_now(),
            "task_id": eff_task_id,
            "arm": arm,
            "mode": "interactive_propose",
            "cruise_speed_unspecified": speed_unspec,
            **payload,
        }
        (safe_dir / PROPOSE_TRACE_FILENAME).write_text(
            json.dumps(full, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return full

    # Step 0: 0-cost catalog infeasibility proof -> 0-API early stop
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
        return _persist({
            "status": "EARLY_STOP_INFEASIBLE",
            "llm_calls": 0,
            "cache_hits": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "reasoning_tokens": 0,
            "total_cost_usd": "0",
            "version_id": None,
            "proposed_config": None,
            "rationale": "",
            "infeasibility_proof": safe_proof,
            "message": f"0 轮早停（0 API 费用）：{safe_proof['summary']}",
        })

    # Step 1: Single-turn LLM free-selection call (read-only reuse of llm_designer.py)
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
            repeat_or_round_idx="propose_0",
            cache=cache,
            cache_mode=cache_mode,
            budget_project_dir=eff_budget_dir,
            policy_path=policy_path,
            category="design",
            action=f"{eff_task_id}_propose",
            record_subdir=record_subdir,
            is_repair=False,
        )
    except BudgetBlockedError as exc:
        return _persist({
            "status": "BUDGET_BLOCKED",
            "budget_status": exc.status,
            "llm_calls": 0,
            "cache_hits": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "reasoning_tokens": 0,
            "total_cost_usd": "0",
            "version_id": None,
            "proposed_config": None,
            "rationale": "",
            "message": f"选型提案预算受阻（{exc.status}）：{exc}",
        })
    except LlmTransportError as exc:
        return _persist({
            "status": "LLM_TRANSPORT_ERROR",
            "outbound_sent": exc.outbound_sent,
            "error_code": exc.error_code,
            "llm_calls": 0,
            "cache_hits": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "reasoning_tokens": 0,
            "total_cost_usd": "0",
            "version_id": None,
            "proposed_config": None,
            "rationale": "",
            "message": f"选型提案传输失败（outbound_sent={exc.outbound_sent}）：{exc}",
        })

    usage_meta = {
        "cache_key": list(cache_key),
        "from_cache": bool(call_res.from_cache),
        "finish_reason": str(call_res.finish_reason),
        "llm_calls": 1,
        "cache_hits": 1 if call_res.from_cache else 0,
        "input_tokens": int(call_res.input_tokens),
        "output_tokens": int(call_res.output_tokens),
        "reasoning_tokens": int(call_res.reasoning_tokens),
        "total_cost_usd": str(Decimal(call_res.actual_cost_usd)),
    }

    val = validate_llm_proposal(
        call_res.content,
        finish_reason=call_res.finish_reason,
        mode="initial",
        spec=spec,
        cruise_speed_unspecified=speed_unspec,
        catalog=cat,
        current_config=None,
        tried_signatures=set(),
    )
    if not val.valid:
        return _persist({
            **usage_meta,
            "status": "INVALID_PROPOSAL",
            "error_code": val.error_code,
            "error_message": val.error_message,
            "version_id": None,
            "proposed_config": val.target_config or None,
            "rationale": "",
            "message": f"LLM 提案未通过严格校验（{val.error_code}）：{val.error_message}",
        })

    if val.is_stop:
        rationale = str(val.normalized_decision.get("rationale") or "")
        return _persist({
            **usage_meta,
            "status": "STOPPED_BY_LLM",
            "decision": val.normalized_decision,
            "version_id": None,
            "proposed_config": None,
            "rationale": rationale,
            "message": f"LLM 判断任务物理不可行（stop_infeasible）：{rationale}",
        })

    # Step 2: Deterministic SysML canonical model build & write-gate validation (NO confirm / NO .mo / NO sim!)
    target_cfg = dict(val.target_config)
    rationale = str(val.normalized_decision.get("rationale") or "")
    action = str(val.normalized_decision.get("action") or "apply_design_decision")

    completed_spec = dict(spec)
    completed_spec.update({
        "rotor_config": str(target_cfg["rotor_config"]),
        "kit_id": str(target_cfg["kit_id"]),
        "battery_id": str(target_cfg["battery_id"]),
        "cruise_speed_mps": round(float(target_cfg["cruise_speed_mps"]), 3),
        "wheelbase_m": float(target_cfg["wheelbase_m"]),
        "wheelbase_auto_derived": True,
    })

    derived = derive_from_spec(completed_spec, catalog=cat)
    pkg = f"MultirotorUAV_{safe_dir.name}"
    sysml_text, parse_mode, ir, errors = build_and_validate_sysml(
        completed_spec,
        catalog=cat,
        package_name=pkg,
    )
    if errors:
        return _persist({
            **usage_meta,
            "status": "SYSML_BUILD_FAILED",
            "errors": list(errors),
            "decision": val.normalized_decision,
            "version_id": None,
            "proposed_config": target_cfg,
            "rationale": rationale,
            "message": "生成规范正本 model.sysml 失败：" + "; ".join(errors),
        })

    gate_errs = validate_ir_write_gate(ir)
    if gate_errs:
        return _persist({
            **usage_meta,
            "status": "INTERFACE_GATE_FAILED",
            "errors": list(gate_errs),
            "decision": val.normalized_decision,
            "version_id": None,
            "proposed_config": target_cfg,
            "rationale": rationale,
            "message": "跨单机物理/接口门禁拦截：" + "; ".join(gate_errs),
        })

    # Write canonical model.sysml
    sysml_path = safe_dir / "model.sysml"
    sysml_path.write_text(sysml_text, encoding="utf-8", newline="\n")
    sysml_sha = hashlib.sha256(sysml_path.read_bytes()).hexdigest()

    # Record last_built_sysml_sha256 in project.json if present
    try:
        man = read_project_manifest(safe_dir, allow_legacy_fallback=False)
        meta = dict(man.metadata or {})
        meta["last_built_sysml_sha256"] = sysml_sha
        write_project_manifest(
            safe_dir,
            domain=man.domain,
            pack_version=man.pack_version,
            created_at=man.created_at,
            metadata=meta,
            overwrite=True,
        )
    except Exception:
        pass

    kit_obj = cat.get_kit(completed_spec["kit_id"])
    bat_obj = cat.get_battery(completed_spec["battery_id"])
    enriched_cfg = {
        "rotor_config": str(completed_spec["rotor_config"]),
        "kit_id": str(completed_spec["kit_id"]),
        "kit_label": str(kit_obj.get("label") or completed_spec["kit_id"]),
        "battery_id": str(completed_spec["battery_id"]),
        "battery_label": str(bat_obj.get("label") or completed_spec["battery_id"]),
        "wheelbase_m": round(float(completed_spec["wheelbase_m"]), 4),
        "cruise_speed_mps": round(float(completed_spec["cruise_speed_mps"]), 3),
        "m_total_kg": round(float(derived["mass_breakdown_kg"]["total_takeoff"]), 4),
        "twr_static": round(float(derived["twr_static"]), 4),
        "tip_clearance_m": round(float(derived["tip_clearance_m"]), 4),
    }

    vid, _vdir = snapshot_version(
        safe_dir,
        reason=f"interactive_llm_propose:{enriched_cfg['rotor_config']}/{enriched_cfg['kit_id']}/{enriched_cfg['battery_id']}",
        version_id="v1",
        include_matching_artifacts=False,
        extra_meta={
            "action": action,
            "rationale": rationale,
            "current": enriched_cfg,
            "parse_mode": parse_mode,
        },
    )

    # Step 3: Backup original blank-B Excel (once) and write completed 12-grid spec back for table/SysML parity
    spec_xlsx = safe_dir / SPEC_XLSX_FILENAME
    backup_xlsx = safe_dir / SPEC_BACKUP_FILENAME
    backup_rel = ""
    if spec_xlsx.is_file() and not backup_xlsx.exists():
        shutil.copy2(spec_xlsx, backup_xlsx)
        backup_rel = backup_xlsx.name
    elif backup_xlsx.is_file():
        backup_rel = backup_xlsx.name

    write_spec_xlsx(spec_xlsx, completed_spec, catalog=cat, need=need)
    save_spec_record(
        safe_dir,
        completed_spec,
        source_path=spec_xlsx,
        filled_fields=len(SPEC_12_FIELDS),
        warnings=(),
        need=need,
        user_specified_fields=[f.key for f in SPEC_12_FIELDS],
        b_section_unspecified=False,
        cruise_speed_unspecified=speed_unspec,
    )

    return _persist({
        **usage_meta,
        "status": "PROPOSED",
        "version_id": vid,
        "sysml_sha256": sysml_sha,
        "parse_mode": parse_mode,
        "decision": val.normalized_decision,
        "proposed_config": enriched_cfg,
        "rationale": rationale,
        "spec_xlsx_file": spec_xlsx.name,
        "spec_backup_file": backup_rel,
        "confirmed": False,
        "assembled": False,
        "simulated": False,
        "message": (
            f"LLM 已完成自由选型提案并生成规范正本 model.sysml（{vid}：{enriched_cfg['rotor_config']} / "
            f"{enriched_cfg['kit_id']} / {enriched_cfg['battery_id']} / 轴距 {enriched_cfg['wheelbase_m']:.2f} m / "
            f"巡航 {enriched_cfg['cruise_speed_mps']:.1f} m/s，预估总重 {enriched_cfg['m_total_kg']:.3f} kg，"
            f"静态推重比 {enriched_cfg['twr_static']:.2f}）；已同步写回 12 格简表，未自动确认/装配/仿真。"
        ),
    })


__all__ = [
    "PROPOSE_TRACE_FILENAME",
    "SPEC_BACKUP_FILENAME",
    "run_uav_llm_interactive_propose",
]
