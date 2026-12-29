"""Multirotor Task UAV domain cartridge (Cartridge #2) implementing all 6 V15 protocols:

1. ``DomainPack`` (9 strongly-typed stages + ``new_project`` / ``dispatch_cli`` / ``launch_chat``)
2. ``ConfirmablePack`` (``confirm_design`` locking canonical ``model.sysml`` SHA-256)
3. ``RenderablePack`` (``render_views`` via ``mbse_core.render`` + ELK geometry hard-checks)
4. ``SimulatablePack`` (``run_simulation`` with explicit args, NO ``overrides``)
5. ``EidsPolicyAwarePack`` (``get_eids_policy``)
6. ``StudioExtensionPack`` (declarative controlled actions + whitelisted read-only SVG artifact)

Zero dependency on ``v14_*``, ``week14``, or ``week15``.
Declares full ``CommandSpec`` metadata so ``v15.py`` requires ZERO lines of modification.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import sys
from typing import Any

from mbse_core.render.diagram_cli import render_generic_sysml_artifacts
from mbse_core.runtime.budget import (
    BudgetError,
    BudgetPolicy,
    DEFAULT_MAX_INPUT_TOKENS_PER_REQ,
    inspect_budget,
    settle_unresolved_slot_conservatively,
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
    LlmClientError,
    LlmProviderConfig,
    OpenAICompatibleLlmClient,
)
from mbse_core.runtime.project_store import (
    assert_writable_project_dir,
    read_project_manifest,
    write_project_manifest,
)
from mbse_core.sysml.generic_extractor import extract_generic_ir
from mbse_core.sysml.generic_patcher import GenericPatchEdit, patch_generic_scalars
from mbse_core.sysml.generic_validator import validate_generic_ir
from mbse_core.sysml.parser import SysMLSyntaxError, ensure_parser_warmed, parse_sysml
from packs.protocol import (
    CommandSpec,
    ConfirmResult,
    DerivationResult,
    DesignPromptResult,
    DiagnoseResult,
    EidsResult,
    JudgeResult,
    ModelicaAssembleResult,
    PackCapabilities,
    PackDescriptor,
    PreflightResult,
    RenderViewsResult,
    SimulationResult,
    SpecReadResult,
    SysmlBuildResult,
)

from .catalog import load_catalog, rotor_config_from_count
from .chat_shell import MultirotorChatShell
from .derivation import derive_from_spec, derive_from_sysml_ir
from .diagnoser import M3_DESIGN_DECISION_SCHEMA, diagnose_uav_project
from .eids_rules import (
    build_multirotor_eids_policy,
    export_eids_xlsx,
    project_and_check_uav_eids,
    read_confirm_receipt_status,
    register_project_dir_for_confirm_lookup,
)
from .ids_override import apply_ids_override
from .interactive_propose import run_uav_llm_interactive_propose
from .interface_rules import validate_ir_write_gate
from .llm_designer import (
    AUTO_LOOP_CONFIRM_ACTOR,
    AUTO_LOOP_CONFIRM_MODE,
    DEFAULT_MAX_REPAIR_ROUNDS,
    run_uav_llm_design_loop,
    run_uav_llm_single_design,
)
from .modelica_gen import assemble_uav_modelica
from .preflight import run_preflight
from .simulator import (
    FLIGHT_SVG_FILENAME,
    JUDGE_JSON_FILENAME,
    run_uav_simulation,
)
from .spec_io import (
    B_SECTION_ALL_KEYS,
    SPEC_12_FIELDS,
    SPEC_XLSX_FILENAME,
    TASK_TEXT_FILENAME,
    default_spec_values,
    load_spec_record,
    read_spec_file_detailed,
    save_spec_record,
    write_spec_xlsx,
)
from .sysml_builder import build_and_validate_sysml, read_back_canonical_state_from_sysml
from .versions import (
    apply_design_decision,
    current_version_id,
    ensure_current_version_matches_sysml,
    list_versions,
    snapshot_version,
    switch_kit,
    switch_rotor_config,
)

MULTIROTOR_UAV_COMMANDS: tuple[str, ...] = (
    "status",
    "read",
    "preflight",
    "preview",
    "authorize",
    "budget-status",
    "settle-budget-slot",
    "propose",
    "design",
    "auto-design",
    "eval-m3",
    "build-sysml",
    "derive",
    "confirm",
    "assemble",
    "generate",
    "simulate",
    "omc-run",
    "judge",
    "diagnose",
    "patch",
    "switch-kit",
    "switch-rotor",
    "apply-decision",
    "import-ids",
    "eids-check",
    "export-eids-db",
    "eids-xlsx",
    "diagram",
    "studio",
    "chat",
)

MULTIROTOR_UAV_COMMAND_SPECS: tuple[CommandSpec, ...] = (
    CommandSpec("status", readonly=True, description="只读查看多旋翼无人机项目当前状态与版本"),
    CommandSpec("read", readonly=False, value_flags=("--spec",), description="读取 12 格任务简表 (.xlsx/.json)"),
    CommandSpec("preflight", readonly=True, description="0 费用前置快筛与跨单机接口校核"),
    CommandSpec("preview", readonly=False, value_flags=("--model",), description="生成 0 API 离线选型设计预览包"),
    CommandSpec(
        "authorize",
        readonly=False,
        value_flags=(
            "--max-cost",
            "--max-requests",
            "--max-repairs",
            "--max-input-tokens",
            "--max-output-tokens",
            "--model",
            "--input-price",
            "--output-price",
            "--hours",
            "--approval-note",
            "--budget-id",
            "--policy-out",
            "--record-dir",
        ),
        description="写入项目/评测 API 预算授权策略 budget_policy.json（默认 max_output_tokens=393216）",
    ),
    CommandSpec(
        "budget-status",
        readonly=True,
        value_flags=("--policy", "--record-dir"),
        description="只读查看共享预算余额、目录聚合用量与未明槽位状态",
    ),
    CommandSpec(
        "settle-budget-slot",
        readonly=False,
        value_flags=("--slot", "--actor", "--note", "--policy"),
        description="人工显式保守结算未明回执预算槽位（按预留额全额计账解锁）",
    ),
    CommandSpec(
        "propose",
        readonly=False,
        value_flags=(
            "--model",
            "--base-url",
            "--api-key-env",
            "--cache-dir",
            "--cache-mode",
            "--policy",
            "--budget-dir",
            "--task-id",
            "--arm",
            "--idle-timeout",
            "--wall-timeout",
        ),
        description="阶段 1 交互式 LLM 自由选型提案（仅完善简表并建 model.sysml v1，不自动确认/装配/仿真）",
    ),
    CommandSpec(
        "design",
        readonly=False,
        value_flags=(
            "--model",
            "--base-url",
            "--api-key-env",
            "--backend",
            "--cache-dir",
            "--cache-mode",
            "--policy",
            "--budget-dir",
            "--task-id",
            "--arm",
            "--idle-timeout",
            "--wall-timeout",
        ),
        description="执行单轮（Round 0）无人机 LLM 选型设计与动态仿真",
    ),
    CommandSpec(
        "auto-design",
        readonly=False,
        value_flags=(
            "--mode",
            "--max-repairs",
            "--model",
            "--base-url",
            "--api-key-env",
            "--backend",
            "--cache-dir",
            "--cache-mode",
            "--policy",
            "--budget-dir",
            "--task-id",
            "--arm",
            "--idle-timeout",
            "--wall-timeout",
        ),
        description="执行无人机 M3 LLM 自由选型/纯修复有限轮自主闭环",
    ),
    CommandSpec(
        "eval-m3",
        readonly=False,
        readonly_trigger_flags=("--replay",),
        value_flags=(
            "--mode",
            "--out",
            "--benchmark",
            "--manifest",
            "--cache-dir",
            "--policy",
            "--budget-dir",
            "--model",
            "--base-url",
            "--api-key-env",
            "--backend",
            "--tasks",
            "--repeats",
            "--max-repairs",
            "--report",
        ),
        description="运行 M3 冻结 8 题基准评测（mock/smoke/live/replay）",
    ),
    CommandSpec("build-sysml", readonly=False, value_flags=("--package-name",), description="确定性生成规范 model.sysml 正本（含防静默覆盖守卫，--force 强制覆盖）"),
    CommandSpec("derive", readonly=True, description="从规范正本推导质量闭环与几何参数"),
    CommandSpec("confirm", readonly=False, value_flags=("--actor", "--note", "--mode"), description="人工确认或记录自动暂态确认并锁存 model.sysml SHA-256"),
    CommandSpec("assemble", readonly=False, description="只读 model.sysml 装配静态 model.mo 与 4 工况 manifest"),
    CommandSpec("generate", readonly=False, description="assemble 别名"),
    CommandSpec("simulate", readonly=False, value_flags=("--backend", "--compile-timeout", "--sim-timeout"), description="运行 4 工况动态仿真（默认 RK4，支持 --backend omc）"),
    CommandSpec("omc-run", readonly=False, value_flags=("--compile-timeout", "--sim-timeout"), description="使用真实 OpenModelica 执行 4 工况仿真"),
    CommandSpec("judge", readonly=True, write_trigger_flags=("--recompute",), description="查看或重算 R1-R8 判读结论"),
    CommandSpec("diagnose", readonly=True, write_trigger_flags=("--save",), description="100% 只读定量物理根因诊断与候选升级扫描"),
    CommandSpec("patch", readonly=False, value_flags=("--set", "--expected-sha256"), description="受控外科手术式修改 SysML 标量参数（含物理值域守卫）"),
    CommandSpec("switch-kit", readonly=False, value_flags=("--kit", "--battery", "--wheelbase"), description="从唯一正本读回并换档/换电池派生新版本"),
    CommandSpec("switch-rotor", readonly=False, value_flags=("--config", "--wheelbase"), description="从唯一正本读回并切换 X4/X6 构型派生新版本"),
    CommandSpec("apply-decision", readonly=False, value_flags=("--file", "--action", "--kit", "--battery", "--config", "--speed", "--wheelbase", "--rationale"), description="原子执行复合设计决策（支持套件/电池/构型/巡航速度一步派生 1 个新版本）"),
    CommandSpec("import-ids", readonly=False, value_flags=("--file", "--actor", "--note"), readonly_trigger_flags=("--preview",), description="导入外部单机 IDS 真件覆写 (.json/.xlsx)"),
    CommandSpec("eids-check", readonly=False, readonly_trigger_flags=("--no-write",), description="轻量 eIDS 投影与 EIDS-01/02/03 接口体检"),
    CommandSpec("export-eids-db", readonly=False, value_flags=("--out",), description="单向导出通用 12 表 + 3 视图 SQLite"),
    CommandSpec("eids-xlsx", readonly=False, value_flags=("--out",), description="一键导出 5-Sheet 单机 IDS Excel 交付表"),
    CommandSpec("diagram", readonly=False, value_flags=("--out", "--layout", "--judge"), description="离线渲染多视图与 ELK 几何硬检"),
    CommandSpec("studio", readonly=True, value_flags=("--host", "--port"), description="启动 V15 能力驱动型离线 Studio 工作台"),
)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class MultirotorUavPack:
    """Cartridge #2: Multirotor Task UAV domain pack."""

    def __init__(self) -> None:
        self._descriptor = PackDescriptor(
            domain_id="multirotor_uav",
            display_name="多旋翼任务无人机（机电气能耦合）",
            pack_version="1.0.0",
            description=(
                "对称四/六旋翼任务无人机 MBSE 领域包：12 格任务简表、只读 L1 标准动力套件菜单、"
                "统一跨单机接口体检、动态电气能源耦合仿真与单机 IDS 真件覆写。"
            ),
            supported_commands=MULTIROTOR_UAV_COMMANDS,
            default_template=SPEC_XLSX_FILENAME,
            status="active",
            command_specs=MULTIROTOR_UAV_COMMAND_SPECS,
            capabilities=PackCapabilities(
                studio_backend="mbse_core",
                studio_views=("GeneralView", "InterconnectionView", "RequirementView", "GridView"),
                can_patch_scalars=True,
                can_edit_struct=False,
                can_simulate=True,
                has_grid=True,
                has_judge_overlay=True,
                has_eids=True,
            ),
        )
        self._eids_policy = build_multirotor_eids_policy()

    @property
    def descriptor(self) -> PackDescriptor:
        return self._descriptor

    @property
    def domain_id(self) -> str:
        return self._descriptor.domain_id

    @property
    def pack_version(self) -> str:
        return self._descriptor.pack_version

    def get_eids_policy(self) -> Any:
        return self._eids_policy

    # --- Entrypoint 1: new_project ---

    def new_project(
        self,
        project_dir: Path,
        *,
        source: Path | None = None,
        need: str = "",
        spec_overrides: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> Path:
        safe_dir = assert_writable_project_dir(project_dir)
        safe_dir.mkdir(parents=True, exist_ok=True)
        cat = load_catalog()

        spec_vals = default_spec_values(cat)
        if source is not None:
            norm, errs, _warns, _filled, presence = read_spec_file_detailed(Path(source), catalog=cat)
            if errs:
                raise ValueError("初始化任务简表校验失败：" + "; ".join(errs))
            spec_vals.update(norm)
            if presence.get("b_section_unspecified"):
                for bk in B_SECTION_ALL_KEYS:
                    spec_vals[bk] = ""
            if presence.get("cruise_speed_unspecified"):
                spec_vals["cruise_speed_mps"] = ""
        if spec_overrides:
            spec_vals.update(spec_overrides)

        effective_need_for_xlsx = "\n".join(
            ln for ln in need.splitlines() if not ln.lstrip().startswith("#")
        ).strip()
        xlsx_path = write_spec_xlsx(
            safe_dir / SPEC_XLSX_FILENAME,
            spec_vals,
            catalog=cat,
            need=effective_need_for_xlsx,
        )
        (safe_dir / TASK_TEXT_FILENAME).write_text(
            (need.strip() or "多旋翼任务无人机常规巡检任务（默认 4S 10 寸 X4 基准）。") + "\n",
            encoding="utf-8",
        )
        write_project_manifest(
            safe_dir,
            domain=self.domain_id,
            pack_version=self.pack_version,
            metadata={
                "source_template": xlsx_path.name,
                "current_version": "v1",
                "frozen_l0_sha256": cat.frozen_l0_sha256,
            },
            overwrite=True,
        )
        return safe_dir

    # --- Stage 1: read_spec ---

    def read_spec(
        self,
        project_dir: Path,
        *,
        spec_path: Path | None = None,
        **kwargs: Any,
    ) -> SpecReadResult:
        safe_dir = assert_writable_project_dir(project_dir)
        cat = load_catalog()
        target_spec = Path(spec_path) if spec_path is not None else (safe_dir / SPEC_XLSX_FILENAME)
        if not target_spec.is_file():
            json_alt = safe_dir / "spec.json"
            if json_alt.is_file():
                target_spec = json_alt
            else:
                return SpecReadResult(
                    status="error",
                    project_dir=safe_dir,
                    spec_path=target_spec,
                    total_fields=len(SPEC_12_FIELDS),
                    filled_fields=0,
                    warnings=(f"未找到 12 格任务简表：{target_spec}",),
                )

        norm, errors, warnings, filled, presence = read_spec_file_detailed(target_spec, catalog=cat)
        if errors:
            return SpecReadResult(
                status="error",
                project_dir=safe_dir,
                spec_path=target_spec.resolve(),
                total_fields=len(SPEC_12_FIELDS),
                filled_fields=filled,
                warnings=tuple(errors + warnings),
                raw={"errors": errors, "spec": norm, **presence},
            )

        need_path = safe_dir / TASK_TEXT_FILENAME
        raw_need_lines = need_path.read_text(encoding="utf-8-sig").splitlines() if need_path.is_file() else []
        need_txt = "\n".join(ln for ln in raw_need_lines if not ln.lstrip().startswith("#")).strip()
        rec_path = save_spec_record(
            safe_dir,
            norm,
            source_path=target_spec,
            filled_fields=filled,
            warnings=warnings,
            need=need_txt,
            user_specified_fields=presence["user_specified_fields"],
            b_section_unspecified=presence["b_section_unspecified"],
            cruise_speed_unspecified=presence["cruise_speed_unspecified"],
        )
        return SpecReadResult(
            status="ok",
            project_dir=safe_dir,
            record_dir=safe_dir,
            spec_path=target_spec.resolve(),
            total_fields=len(SPEC_12_FIELDS),
            filled_fields=filled,
            warnings=tuple(warnings),
            raw={"spec_record_path": str(rec_path), "spec": norm, **presence},
        )

    # --- Stage 2: preflight ---

    def preflight(self, project_dir: Path, **kwargs: Any) -> PreflightResult:
        return run_preflight(Path(project_dir))

    # --- Stage 3: build_design_prompt (0 API offline preview package) ---

    def build_design_prompt(
        self,
        project_dir: Path,
        *,
        model: str = "offline-m2-preview",
        **kwargs: Any,
    ) -> DesignPromptResult:
        safe_dir = assert_writable_project_dir(project_dir)
        cat = load_catalog()
        rec = load_spec_record(safe_dir)
        if rec is None:
            sr = self.read_spec(safe_dir)
            if sr.status != "ok":
                return DesignPromptResult(
                    status="error",
                    project_dir=safe_dir,
                    model=model,
                    message="读取 12 格任务简表失败：" + "; ".join(sr.warnings),
                )
            rec = load_spec_record(safe_dir)
        assert rec is not None
        spec = rec["spec"]
        pf = run_preflight(safe_dir, catalog=cat)

        preview_dir = safe_dir / "design_preview"
        preview_dir.mkdir(parents=True, exist_ok=True)
        request_payload = {
            "schema_version": "v15-uav-design-prompt-1.0",
            "domain": self.domain_id,
            "model": model,
            "frozen_l0_sha256": cat.frozen_l0_sha256,
            "spec_12grid": spec,
            "preflight_status": pf.status,
            "preflight_issues": list(pf.issues),
            "available_kits": [
                {
                    "kit_id": kid,
                    "label": k["label"],
                    "rated_cells": k["rated_cells"],
                    "t_max_ref_n": cat.kit_fits[kid]["t_max_ref_n"],
                    "i_max_ref_a": cat.kit_fits[kid]["i_max_ref_a"],
                    "prop_diameter_m": k["propeller"]["diameter_m"],
                    "l1_coverage": k["l1_coverage"],
                }
                for kid, k in cat.kits_by_id.items()
            ],
            "available_batteries": [
                {
                    "battery_id": bid,
                    "label": b["label"],
                    "chemistry": b["chemistry"],
                    "cells": b["cells"],
                    "capacity_ah": b["capacity_ah"],
                    "cont_c_rate": b["cont_c_rate"],
                    "mass_kg": b["mass_kg"],
                }
                for bid, b in cat.batteries_by_id.items()
            ],
            "decision_schema": M3_DESIGN_DECISION_SCHEMA,
        }
        raw_bytes = (json.dumps(request_payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        req_sha = hashlib.sha256(raw_bytes).hexdigest()
        req_path = preview_dir / "request_preview.json"
        req_path.write_bytes(raw_bytes)

        return DesignPromptResult(
            status="ok",
            project_dir=safe_dir,
            preview_dir=preview_dir.resolve(),
            request_sha256=req_sha,
            model=model,
            message="无人机离线选型设计预览包已生成（0 API 费用，红线排除出 LLM 可改白名单）。",
            details={"request_path": str(req_path.resolve()), "preflight_status": pf.status},
        )

    # --- Stage 4: derive_parameters ---

    def derive_parameters(self, project_dir: Path, **kwargs: Any) -> DerivationResult:
        pdir = Path(project_dir)
        cat = load_catalog()
        sysml_path = pdir / "model.sysml"
        if sysml_path.is_file():
            ensure_parser_warmed(announce=False)
            ir = extract_generic_ir(parse_sysml(sysml_path.read_text(encoding="utf-8-sig")))
            derived = derive_from_sysml_ir(ir, catalog=cat)
            return DerivationResult(
                status="ok",
                derived_fields=derived,
                summary=(
                    f"由唯一正本 {ir.package_name} 推导：{derived['rotor_config']} / {derived['kit_id']} / "
                    f"{derived['battery_id']}，总重 {derived['mass_breakdown_kg']['total_takeoff']:.3f} kg，"
                    f"静态推重比 {derived['twr_static']:.2f}，桨尖间隙 {derived['tip_clearance_m']*1000:.1f} mm。"
                ),
            )
        rec = load_spec_record(pdir)
        if rec and isinstance(rec.get("spec"), dict):
            derived = derive_from_spec(rec["spec"], catalog=cat)
            return DerivationResult(
                status="ok",
                derived_fields=derived,
                summary=(
                    f"由任务简表推导：{derived['rotor_config']} / {derived['kit_id']} / {derived['battery_id']}，"
                    f"总重 {derived['mass_breakdown_kg']['total_takeoff']:.3f} kg，静态推重比 {derived['twr_static']:.2f}。"
                ),
            )
        return DerivationResult(
            status="error",
            derived_fields={},
            warnings=("缺少 model.sysml 与 spec_record.json，无法推导参数。",),
            summary="缺少输入文件，参数推导失败。",
        )

    # --- Stage 5: build_sysml ---

    def build_sysml(
        self,
        project_dir: Path,
        *,
        package_name: str | None = None,
        render: bool = False,
        force: bool = False,
        **kwargs: Any,
    ) -> SysmlBuildResult:
        safe_dir = assert_writable_project_dir(project_dir)
        cat = load_catalog()
        rec = load_spec_record(safe_dir)
        if rec is None:
            sr = self.read_spec(safe_dir)
            if sr.status != "ok":
                return SysmlBuildResult(
                    status="error",
                    sysml_path=safe_dir / "model.sysml",
                    parse_mode="NOT_PARSED",
                    ir_kind="generic_v15",
                    errors=sr.warnings or ("无法读取任务简表。",),
                )
            rec = load_spec_record(safe_dir)
        assert rec is not None
        spec = rec["spec"]

        pkg = package_name or f"MultirotorUAV_{safe_dir.name}"
        sysml_text, parse_mode, ir, errors = build_and_validate_sysml(
            spec,
            catalog=cat,
            package_name=pkg,
        )
        sysml_out = safe_dir / "model.sysml"
        if errors:
            return SysmlBuildResult(
                status="error",
                sysml_path=sysml_out,
                parse_mode=parse_mode,
                ir_kind="generic_v15",
                package_name=ir.package_name,
                errors=tuple(errors),
            )

        gate_errs = validate_ir_write_gate(ir)
        if gate_errs:
            return SysmlBuildResult(
                status="error",
                sysml_path=sysml_out,
                parse_mode=parse_mode,
                ir_kind="generic_v15",
                package_name=ir.package_name,
                errors=tuple(gate_errs),
            )

        new_sha = hashlib.sha256(sysml_text.encode("utf-8")).hexdigest()
        last_built_sha = ""
        try:
            man = read_project_manifest(safe_dir, allow_legacy_fallback=False)
            last_built_sha = str((man.metadata or {}).get("last_built_sysml_sha256") or "").strip()
        except Exception:
            man = None

        if sysml_out.is_file() and not force:
            existing_sha = _sha256_file(sysml_out)
            # Detect manual patches / studio edits / version derivations relative to spec_record
            if existing_sha != new_sha and (not last_built_sha or existing_sha != last_built_sha):
                return SysmlBuildResult(
                    status="overwrite_blocked",
                    sysml_path=sysml_out.resolve(),
                    parse_mode="SKIPPED",
                    ir_kind="generic_v15",
                    package_name=ir.package_name,
                    errors=(
                        "检测到现有 model.sysml 相对 spec_record 存在手工修改、Studio 改数或版本派生变更，"
                        "已拦截静默覆盖（如确认按 12 格简表重盖请显式传 --force / force=True）。",
                    ),
                    details={
                        "existing_sysml_sha256": existing_sha,
                        "expected_spec_sysml_sha256": new_sha,
                        "last_built_sysml_sha256": last_built_sha,
                    },
                )

        sysml_out.write_text(sysml_text, encoding="utf-8", newline="\n")
        written_sha = _sha256_file(sysml_out)
        if man is not None:
            try:
                meta = dict(man.metadata or {})
                meta["last_built_sysml_sha256"] = written_sha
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
        if not list_versions(safe_dir):
            vid, _ = snapshot_version(
                safe_dir,
                reason="initial_build_sysml",
                version_id="v1",
                include_matching_artifacts=False,
            )
        else:
            vid, _ = ensure_current_version_matches_sysml(
                safe_dir,
                reason="build_sysml_force_overwrite" if force else "build_sysml_rebuild",
            )

        rendered_ok = False
        layout_report: dict[str, Any] | None = None
        if render:
            rv = self.render_views(safe_dir)
            rendered_ok = rv.all_views_passed
            layout_report = (rv.details or {}).get("layout_report")
            if not rv.all_views_passed:
                return SysmlBuildResult(
                    status="geometry_failed",
                    sysml_path=sysml_out.resolve(),
                    parse_mode=parse_mode,
                    ir_kind="generic_v15",
                    package_name=ir.package_name,
                    rendered=True,
                    errors=rv.errors,
                    details={"layout_report": layout_report},
                )

        return SysmlBuildResult(
            status="ok",
            sysml_path=sysml_out.resolve(),
            parse_mode=parse_mode,
            ir_kind="generic_v15",
            package_name=ir.package_name,
            rendered=rendered_ok,
            errors=(),
            details={
                "backend_hint": ir.backend_hint,
                "version_id": vid,
                "sysml_sha256": _sha256_file(sysml_out),
                "layout_report": layout_report,
            },
        )

    # --- Stage 6: build_eids ---

    def build_eids(
        self,
        project_dir: Path,
        *,
        write_json: bool = True,
        out_json: Path | None = None,
        **kwargs: Any,
    ) -> EidsResult:
        res, _view, _summary = project_and_check_uav_eids(
            project_dir,
            write_json=write_json,
            out_json=out_json,
        )
        return res

    # --- Optional Protocol: ConfirmablePack ---

    def confirm_design(
        self,
        project_dir: Path,
        *,
        actor: str = "user",
        note: str = "",
        confirmation_mode: str | None = None,
        **kwargs: Any,
    ) -> ConfirmResult:
        safe_dir = assert_writable_project_dir(project_dir)
        sysml_path = safe_dir / "model.sysml"
        if not sysml_path.is_file():
            return ConfirmResult(
                status="FAIL",
                project_dir=safe_dir,
                actor=actor,
                issues=(f"缺少规范源模型：{sysml_path}",),
            )

        clean_actor = str(actor or "user").strip() or "user"
        if confirmation_mode is not None:
            eff_mode = str(confirmation_mode).strip()
            if eff_mode not in ("human_confirmed", AUTO_LOOP_CONFIRM_MODE):
                raise ValueError(
                    f"非法 confirmation_mode={eff_mode!r}（仅允许 'human_confirmed' 或 '{AUTO_LOOP_CONFIRM_MODE}'）。"
                )
        else:
            eff_mode = AUTO_LOOP_CONFIRM_MODE if clean_actor == AUTO_LOOP_CONFIRM_ACTOR else "human_confirmed"

        ensure_parser_warmed(announce=False)
        raw_bytes = sysml_path.read_bytes()
        sysml_sha = hashlib.sha256(raw_bytes).hexdigest()
        parsed = parse_sysml(raw_bytes.decode("utf-8-sig"))
        ir = extract_generic_ir(parsed)
        val = validate_generic_ir(ir)
        if not val.ok:
            return ConfirmResult(
                status="FAIL",
                project_dir=safe_dir,
                sysml_sha256=sysml_sha,
                actor=clean_actor,
                issues=tuple(f"{e.code}: {e.message}" for e in val.errors),
            )

        eids_res, _view, _chk = project_and_check_uav_eids(safe_dir, write_json=True)
        if eids_res.error_count > 0:
            findings = ((eids_res.details or {}).get("check") or {}).get("findings") or []
            err_msgs = tuple(
                f"[{f['rule_id']}] {f['message']}"
                for f in findings
                if str(f.get("severity", "")).upper() == "ERROR"
            )
            return ConfirmResult(
                status="BLOCKED",
                project_dir=safe_dir,
                sysml_sha256=sysml_sha,
                actor=clean_actor,
                issues=err_msgs or (eids_res.summary,),
                details={"eids": eids_res.to_dict()},
            )

        vid, _ = ensure_current_version_matches_sysml(
            safe_dir,
            reason="confirm_modified_sysml",
            sysml_bytes=raw_bytes,
        )
        receipt = {
            "schema_version": "v15-uav-confirm-receipt-1.0",
            "domain": self.domain_id,
            "version_id": vid,
            "confirmed_at": _utc_now(),
            "actor": clean_actor,
            "confirmation_mode": eff_mode,
            "note": note,
            "sysml_sha256": sysml_sha,
            "parse_mode": parsed.mode,
            "eids_status": eids_res.status,
        }
        receipt_path = safe_dir / "confirm_receipt.json"
        receipt_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        register_project_dir_for_confirm_lookup(safe_dir, sysml_sha)
        return ConfirmResult(
            status="CONFIRMED",
            project_dir=safe_dir,
            receipt_path=receipt_path.resolve(),
            sysml_sha256=sysml_sha,
            actor=clean_actor,
            details=receipt,
        )

    # --- Optional Protocol: RenderablePack ---

    def render_views(
        self,
        project_dir: Path,
        *,
        out_dir: Path | None = None,
        layout_overrides_path: Path | None = None,
        judge_path: Path | None = None,
        **kwargs: Any,
    ) -> RenderViewsResult:
        pdir = Path(project_dir).resolve()
        target_out = assert_writable_project_dir(out_dir if out_dir is not None else pdir)
        sysml_path = pdir / "model.sysml"
        if not sysml_path.is_file():
            return RenderViewsResult(
                status="error",
                out_dir=target_out,
                all_views_passed=False,
                errors=(f"缺少规范源模型：{sysml_path}",),
            )
        eff_layout = (
            Path(layout_overrides_path)
            if layout_overrides_path is not None
            else (pdir / "layout.json" if (pdir / "layout.json").is_file() else None)
        )
        cand_judge = (
            Path(judge_path)
            if judge_path is not None
            else (pdir / JUDGE_JSON_FILENAME if (pdir / JUDGE_JSON_FILENAME).is_file() else None)
        )
        eff_judge = cand_judge
        judge_stale = False
        ignored_stale_judge: str | None = None
        if cand_judge is not None and cand_judge.is_file():
            sysml_sha = _sha256_file(sysml_path)
            try:
                raw_j = json.loads(cand_judge.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                raw_j = None
            j_sha = (
                str(raw_j.get("model_sha256") or (raw_j.get("details") or {}).get("model_sha256") or "").strip()
                if isinstance(raw_j, dict)
                else ""
            )
            if not isinstance(raw_j, dict) or not j_sha or j_sha != sysml_sha:
                eff_judge = None
                judge_stale = True
                ignored_stale_judge = str(cand_judge)

        rep = render_generic_sysml_artifacts(
            sysml_path,
            target_out,
            layout_overrides_path=eff_layout,
            judge_path=eff_judge,
            include_requirements=True,
            include_grid=True,
            eids_policy=self._eids_policy,
            domain=self.domain_id,
        )
        rep["judge_stale"] = judge_stale
        if ignored_stale_judge is not None:
            rep["ignored_stale_judge"] = ignored_stale_judge
        if rep["status"] == "validation_failed":
            return RenderViewsResult(
                status="error",
                out_dir=target_out,
                all_views_passed=False,
                errors=tuple(rep.get("errors") or ()),
                details=rep,
            )
        files = rep.get("files") or {}
        svg_paths = {k: Path(v) for k, v in (files.get("views") or {}).items()}
        lr = rep.get("layout_report") or {}
        all_ok = bool(rep["status"] == "ok" and lr.get("all_views_passed", False))
        return RenderViewsResult(
            status="ok" if all_ok else "geometry_failed",
            out_dir=target_out,
            views=tuple(rep.get("views") or ()),
            all_views_passed=all_ok,
            svg_paths=svg_paths,
            drawio_path=Path(files["drawio"]) if files.get("drawio") else None,
            preview_html_path=Path(files["preview_html"]) if files.get("preview_html") else None,
            layout_report_path=Path(files["layout_report"]) if files.get("layout_report") else None,
            errors=(),
            details=rep,
        )

    # --- Stage 7: assemble_modelica ---

    def assemble_modelica(
        self,
        project_dir: Path,
        *,
        require_confirmed: bool = True,
        **kwargs: Any,
    ) -> ModelicaAssembleResult:
        res = assemble_uav_modelica(project_dir, require_confirmed=require_confirmed)
        return ModelicaAssembleResult(
            status=str(res["status"]),
            modelica_path=Path(res["modelica_path"]) if res.get("modelica_path") else None,
            manifest_path=Path(res["manifest_path"]) if res.get("manifest_path") else None,
            backend=str(res.get("backend") or "V15MultirotorOMC"),
            version_id=current_version_id(Path(project_dir)),
            sysml_untouched=bool(res.get("sysml_untouched", True)),
            issues=tuple(str(x) for x in (res.get("issues") or ())),
            details=res,
        )

    # --- Optional Protocol: SimulatablePack (explicit args, NO overrides!) ---

    def run_simulation(
        self,
        project_dir: Path,
        *,
        backend: str | None = None,
        recompile: bool = False,
        compile_timeout_s: float = 180.0,
        sim_timeout_s: float = 120.0,
    ) -> SimulationResult:
        res = run_uav_simulation(
            project_dir,
            backend=backend,
            recompile=recompile,
            compile_timeout_s=compile_timeout_s,
            sim_timeout_s=sim_timeout_s,
        )
        return SimulationResult(
            status=str(res.get("status") or "ERROR"),
            project_dir=Path(project_dir).resolve(),
            work_dir=res.get("work_dir"),
            csv_paths=dict(res.get("csv_paths") or {}),
            scenario_count=int(res.get("scenario_count", 0)),
            passed_count=int(res.get("passed_count", 0)),
            elapsed_s=float(res.get("elapsed_s", 0.0)),
            issues=tuple(str(x) for x in (res.get("issues") or ())),
            details=dict(res.get("details") or res),
        )

    # --- Stage 8: judge ---

    def judge(
        self,
        project_dir: Path,
        *,
        recompute: bool = False,
        backend: str | None = None,
        **kwargs: Any,
    ) -> JudgeResult:
        pdir = assert_writable_project_dir(project_dir) if recompute else Path(project_dir)
        judge_path = pdir / JUDGE_JSON_FILENAME
        if recompute:
            sim = self.run_simulation(pdir, backend=backend)
            if sim.status not in ("PASS", "FAIL"):
                return JudgeResult(
                    status="ERROR" if sim.status != "CONFIRMATION_REQUIRED" else "NOT_RUN",
                    task_conclusion="; ".join(sim.issues),
                    details=sim.to_dict(),
                )
        if not judge_path.is_file():
            return JudgeResult(
                status="NOT_RUN",
                metrics_by_key={},
                task_conclusion="项目尚未执行动态仿真（缺少 judge.json）。",
            )
        try:
            data = json.loads(judge_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            return JudgeResult(
                status="ERROR",
                metrics_by_key={},
                task_conclusion=f"judge.json 读取或解析失败：{exc}",
                judge_json_path=judge_path.resolve(),
                credibility_status="ERROR",
            )
        if not isinstance(data, dict):
            return JudgeResult(
                status="ERROR",
                metrics_by_key={},
                task_conclusion="judge.json 格式非法（顶层须为 JSON 对象）。",
                judge_json_path=judge_path.resolve(),
                credibility_status="ERROR",
            )

        sysml_path = pdir / "model.sysml"
        if sysml_path.is_file():
            sysml_sha = _sha256_file(sysml_path)
            j_sha = str(
                data.get("model_sha256")
                or (data.get("details") or {}).get("model_sha256")
                or ""
            ).strip()
            if not j_sha or j_sha != sysml_sha:
                return JudgeResult(
                    status="NOT_RUN",
                    metrics_by_key={},
                    task_conclusion=(
                        f"当前 judge.json 已过期（judge={j_sha[:12] or '缺失'} != "
                        f"model.sysml={sysml_sha[:12]}），请重新确认并仿真。"
                    ),
                    judge_json_path=judge_path.resolve(),
                    credibility_status="STALE",
                    details={
                        "stale": True,
                        "judge_stale": True,
                        "model_sha256": sysml_sha,
                        "judge_model_sha256": j_sha or None,
                        "stale_verdict": data.get("verdict"),
                        "stale_version_id": data.get("version_id"),
                    },
                )

        return JudgeResult(
            status=str(data.get("verdict") or "ERROR"),
            metrics_by_key=dict(data.get("metrics_by_key") or {}),
            task_conclusion=str(data.get("task_conclusion") or ""),
            judge_json_path=judge_path.resolve(),
            credibility_status=str((data.get("credibility") or {}).get("status") or ""),
            details=data,
        )

    # --- Stage 9: diagnose (100% read-only when save=False) ---

    def diagnose(
        self,
        project_dir: Path,
        *,
        save: bool = False,
        **kwargs: Any,
    ) -> DiagnoseResult:
        res = diagnose_uav_project(project_dir, save=save)
        ev = res.get("evidence_path")
        return DiagnoseResult(
            status=str(res.get("status") or "ok"),
            root_cause_code=str(res.get("root_cause_code") or ""),
            backend=str(res.get("backend") or "V15MultirotorOMC"),
            read_only_verified=bool(res.get("read_only_verified", not save)),
            brief_text=str(res.get("brief_text") or ""),
            evidence_path=Path(ev) if ev else None,
            details={k: v for k, v in res.items() if k not in ("brief_text", "evidence_path")},
        )

    # --- M3 Stage-1 Human-in-the-Loop Interactive Proposal ---

    def propose_design(
        self,
        project_dir: Path,
        *,
        llm_client: OpenAICompatibleLlmClient | None = None,
        budget_project_dir: Path | str | None = None,
        policy_path: Path | str | None = None,
        task_id: str | None = None,
        arm: str = "v15_interactive_propose",
        cache_dir: Path | str | None = None,
        cache_mode: str = "read_write",
    ) -> dict[str, Any]:
        target = assert_writable_project_dir(project_dir)
        client = llm_client
        if client is None:
            cfg = LlmProviderConfig(
                base_url=DEFAULT_BASE_URL,
                api_key_env=DEFAULT_API_KEY_ENV,
                model=DEFAULT_MODEL,
                thinking_type=DEFAULT_THINKING_TYPE,
                reasoning_effort=DEFAULT_REASONING_EFFORT,
                max_tokens=DEFAULT_MAX_TOKENS,
                idle_timeout_s=float(DEFAULT_IDLE_TIMEOUT_S),
                wall_timeout_s=float(DEFAULT_WALL_TIMEOUT_S),
            )
            client = OpenAICompatibleLlmClient(cfg)
        eff_budget_dir = budget_project_dir if budget_project_dir is not None else target
        return run_uav_llm_interactive_propose(
            target,
            llm_client=client,
            budget_project_dir=eff_budget_dir,
            policy_path=policy_path,
            task_id=task_id,
            arm=arm,
            cache_dir=cache_dir,
            cache_mode=cache_mode,  # type: ignore[arg-type]
        )

    # --- M3 Precursor Atomic Composite Decision Executor ---

    def apply_design_decision(
        self,
        project_dir: Path,
        decision: dict[str, Any] | None = None,
        *,
        action: str | None = None,
        kit_id: str | None = None,
        battery_id: str | None = None,
        rotor_config: str | None = None,
        cruise_speed_mps: float | None = None,
        wheelbase_m: float | None = None,
        rationale: str | None = None,
    ) -> dict[str, Any]:
        return apply_design_decision(
            project_dir,
            decision,
            action=action,
            kit_id=kit_id,
            battery_id=battery_id,
            rotor_config=rotor_config,
            cruise_speed_mps=cruise_speed_mps,
            wheelbase_m=wheelbase_m,
            rationale=rationale,
        )

    # --- Optional Protocol: StudioExtensionPack (0 UAV logic in mbse_core/Studio!) ---

    def list_studio_actions(self, project_dir: Path) -> list[dict[str, Any]]:
        pdir = Path(project_dir)
        sysml_path = pdir / "model.sysml"
        cat = load_catalog()
        cur_kit = ""
        cur_bat = ""
        cur_cfg = "X4"
        cur_speed = 8.0
        pending_human_confirm = False
        if sysml_path.is_file():
            try:
                raw_sysml = sysml_path.read_bytes()
                cur_sha = hashlib.sha256(raw_sysml).hexdigest()
                register_project_dir_for_confirm_lookup(pdir, cur_sha)
                cst = read_confirm_receipt_status(pdir, cur_sha)
                pending_human_confirm = bool(
                    cst.get("matched") and cst.get("confirmation_mode") == AUTO_LOOP_CONFIRM_MODE
                )
                st = read_back_canonical_state_from_sysml(raw_sysml.decode("utf-8-sig"), catalog=cat)
                cur_kit = str(st["spec"]["kit_id"])
                cur_bat = str(st["spec"]["battery_id"])
                cur_cfg = str(st["spec"]["rotor_config"])
                cur_speed = float(st["spec"]["cruise_speed_mps"])
            except Exception:
                pass

        kit_options = [{"value": kid, "label": k["label"]} for kid, k in cat.kits_by_id.items()]
        bat_options = [{"value": bid, "label": b["label"]} for bid, b in cat.batteries_by_id.items()]

        return [
            {
                "id": "switch_kit",
                "label": "切换动力套件 / 电池",
                "description": "从 model.sysml 唯一正本读回并派生新版本（自动联动 R4 电调红线并保留未换单机覆写）",
                "button_label": "应用换档",
                "params": [
                    {
                        "name": "kit_id",
                        "label": "动力套件",
                        "type": "select",
                        "options": kit_options,
                        "current_value": cur_kit,
                    },
                    {
                        "name": "battery_id",
                        "label": "LiPo 电池",
                        "type": "select",
                        "options": [{"value": "", "label": "（随套件自动匹配）"}] + bat_options,
                        "current_value": cur_bat,
                    },
                ],
            },
            {
                "id": "switch_rotor_config",
                "label": "切换四旋翼 / 六旋翼",
                "description": "修改 @Equivalent(count) 并按 L0 机架族重算安全轴距与机架质量，派生新版本",
                "button_label": "切换构型",
                "params": [
                    {
                        "name": "rotor_config",
                        "label": "旋翼构型",
                        "type": "select",
                        "options": [
                            {"value": "X4", "label": "X4 四旋翼"},
                            {"value": "X6", "label": "X6 六旋翼"},
                        ],
                        "current_value": cur_cfg,
                    },
                ],
            },
            {
                "id": "apply_design_decision",
                "label": "原子复合设计决策（套件 / 电池 / 构型 / 巡航速度）",
                "description": "一步原子调整动力套件、电池、旋翼构型与巡航速度并仅派生 1 个新版本（自动联动 R4/R8 与 L0 机架）",
                "button_label": "原子应用决策",
                "params": [
                    {
                        "name": "kit_id",
                        "label": "动力套件",
                        "type": "select",
                        "options": kit_options,
                        "current_value": cur_kit,
                    },
                    {
                        "name": "battery_id",
                        "label": "LiPo 电池",
                        "type": "select",
                        "options": [{"value": "", "label": "（随套件自动匹配）"}] + bat_options,
                        "current_value": cur_bat,
                    },
                    {
                        "name": "rotor_config",
                        "label": "旋翼构型",
                        "type": "select",
                        "options": [
                            {"value": "X4", "label": "X4 四旋翼"},
                            {"value": "X6", "label": "X6 六旋翼"},
                        ],
                        "current_value": cur_cfg,
                    },
                    {
                        "name": "cruise_speed_mps",
                        "label": "巡航速度 [m/s]（调速范围 2~18，未改则保留原值）",
                        "type": "number",
                        "current_value": cur_speed,
                    },
                ],
            },
            {
                "id": "confirm_design",
                "label": (
                    "人工复核并升级确认（当前为自动修复暂态确认）"
                    if pending_human_confirm
                    else "人工确认当前正本"
                ),
                "description": (
                    "[EIDS-03-CONFIRM WARN] 当前 model.sysml 仅由自动修复闭环暂态确认（auto_loop_pending_human），"
                    "点击一键人工复核并升级为正式人工确认（human_confirmed）。"
                    if pending_human_confirm
                    else "执行 eIDS 体检并锁存当前 model.sysml SHA-256 确认收据"
                ),
                "button_label": "升级为人工确认" if pending_human_confirm else "确认正本",
                "hidden": False,
                "params": [],
            },
        ]

    def run_studio_action(
        self,
        project_dir: Path,
        action_id: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        safe_dir = assert_writable_project_dir(project_dir)
        p = dict(params or {})
        if action_id == "switch_kit":
            kid = str(p.get("kit_id") or "").strip() or None
            bid = str(p.get("battery_id") or "").strip() or None
            wb_raw = p.get("wheelbase_m")
            wb = float(wb_raw) if wb_raw not in (None, "") else None
            return switch_kit(safe_dir, kit_id=kid, battery_id=bid, wheelbase_m=wb)
        if action_id == "switch_rotor_config":
            rcfg = str(p.get("rotor_config") or "").strip()
            wb_raw = p.get("wheelbase_m")
            wb = float(wb_raw) if wb_raw not in (None, "") else None
            return switch_rotor_config(safe_dir, rotor_config=rcfg, wheelbase_m=wb)
        if action_id == "apply_design_decision":
            if "action" not in p or p.get("action") in (None, ""):
                p["action"] = "apply_design_decision"
            if "rationale" not in p or p.get("rationale") in (None, ""):
                p["rationale"] = "studio_manual_apply_design_decision"
            return apply_design_decision(safe_dir, p)
        if action_id == "confirm_design":
            actor = str(p.get("actor") or "studio_user").strip() or "studio_user"
            note = str(p.get("note") or "confirmed_in_studio").strip()
            conf = self.confirm_design(safe_dir, actor=actor, note=note)
            if conf.status != "CONFIRMED":
                raise ValueError("设计确认未通过：" + "; ".join(conf.issues))
            return {
                "status": "CONFIRMED",
                "sysml_sha256": conf.sysml_sha256,
                "actor": conf.actor,
                "receipt_path": str(conf.receipt_path) if conf.receipt_path else None,
                "message": f"已由 {conf.actor} 确认当前 model.sysml（SHA {conf.sysml_sha256[:12]}）。",
            }
        raise ValueError(f"不支持的受控操作 ID：{action_id!r}")

    def list_studio_artifacts(self, project_dir: Path) -> list[dict[str, Any]]:
        svg_path = Path(project_dir) / FLIGHT_SVG_FILENAME
        if not svg_path.is_file():
            return []
        return [
            {
                "id": "flight_profile",
                "label": "离线飞行动态曲线（高度 / 单节端压 / SOC / 电调电流）",
                "kind": "image",
                "mime_type": "image/svg+xml; charset=utf-8",
                "sha256": _sha256_file(svg_path),
                "available": True,
            }
        ]

    def read_studio_artifact(
        self,
        project_dir: Path,
        artifact_id: str,
    ) -> tuple[bytes, str] | None:
        if artifact_id != "flight_profile":
            return None
        svg_path = Path(project_dir) / FLIGHT_SVG_FILENAME
        if not svg_path.is_file():
            return None
        return svg_path.read_bytes(), "image/svg+xml; charset=utf-8"

    # --- Entrypoint 2: dispatch_cli ---

    def dispatch_cli(
        self,
        command: str,
        argv: list[str],
        *,
        project_dir: Path | None = None,
    ) -> int:
        if command == "eids-check":
            from mbse_core.eids.cli import run_eids_check_cli

            return int(run_eids_check_cli(argv, pack=self))
        if command == "export-eids-db":
            from mbse_core.eids.cli import run_export_eids_db_cli

            return int(run_export_eids_db_cli(argv, pack=self))

        pdir = project_dir
        if pdir is None and argv:
            first_pos = next((a for a in argv if not a.startswith("-")), None)
            if first_pos:
                pdir = Path(first_pos).resolve()

        if command == "status":
            parser = argparse.ArgumentParser(prog="v15 status")
            parser.add_argument("project", nargs="?")
            parser.add_argument("--json", dest="as_json", action="store_true")
            args = parser.parse_args(argv)
            target = pdir or (Path(args.project).resolve() if args.project else None)
            if target is None or not target.is_dir():
                print("错误：缺少有效项目目录。", file=sys.stderr)
                return 1
            info: dict[str, Any] = {
                "domain": self.domain_id,
                "pack_version": self.pack_version,
                "project_dir": str(target),
                "current_version": current_version_id(target),
                "versions": list_versions(target),
                "has_spec_xlsx": (target / SPEC_XLSX_FILENAME).is_file(),
                "has_sysml": (target / "model.sysml").is_file(),
                "has_confirm_receipt": (target / "confirm_receipt.json").is_file(),
                "has_modelica": (target / "model.mo").is_file(),
                "has_judge": (target / JUDGE_JSON_FILENAME).is_file(),
                "has_flight_svg": (target / FLIGHT_SVG_FILENAME).is_file(),
            }
            if info["has_sysml"]:
                dr = self.derive_parameters(target)
                if dr.status == "ok":
                    info["summary"] = dr.summary
            if args.as_json:
                print(json.dumps(info, ensure_ascii=False, indent=2))
            else:
                print(f"[UAV状态] {target.name} | 版本={info['current_version']} | SysML={info['has_sysml']} | Judge={info['has_judge']}")
                if info.get("summary"):
                    print(f"  {info['summary']}")
            return 0

        if command == "read":
            parser = argparse.ArgumentParser(prog="v15 read")
            parser.add_argument("project")
            parser.add_argument("--spec", type=Path, default=None)
            parser.add_argument("--json", dest="as_json", action="store_true")
            args = parser.parse_args(argv)
            sr = self.read_spec(pdir or Path(args.project), spec_path=args.spec)
            if args.as_json:
                print(json.dumps(sr.to_dict(), ensure_ascii=False, indent=2))
            else:
                print(f"[read] {sr.status} ({sr.filled_fields}/{sr.total_fields})")
                if sr.status != "ok":
                    for warn in sr.warnings:
                        print(f"  - {warn}", file=sys.stderr)
            return 0 if sr.status == "ok" else 1

        if command == "preflight":
            parser = argparse.ArgumentParser(prog="v15 preflight")
            parser.add_argument("project")
            parser.add_argument("--json", dest="as_json", action="store_true")
            args = parser.parse_args(argv)
            pf = self.preflight(pdir or Path(args.project))
            if args.as_json:
                print(json.dumps(pf.to_dict(), ensure_ascii=False, indent=2))
            else:
                print(f"[preflight] {pf.status} (blocking={pf.blocking_count}, warning={pf.warning_count})")
                for iss in pf.issues:
                    print(f"  - {iss}")
            return 0 if pf.status in ("PASS", "WARN") else 1

        if command == "preview":
            parser = argparse.ArgumentParser(prog="v15 preview")
            parser.add_argument("project")
            parser.add_argument("--model", default="offline-m2-preview")
            parser.add_argument("--json", dest="as_json", action="store_true")
            args = parser.parse_args(argv)
            dp = self.build_design_prompt(pdir or Path(args.project), model=args.model)
            if args.as_json:
                print(json.dumps(dp.to_dict(), ensure_ascii=False, indent=2))
            else:
                print(f"[preview] {dp.status} sha={dp.request_sha256[:12]} {dp.message}")
            return 0 if dp.status == "ok" else 1

        if command == "build-sysml":
            parser = argparse.ArgumentParser(prog="v15 build-sysml")
            parser.add_argument("project")
            parser.add_argument("--package-name", dest="package_name", default=None)
            parser.add_argument("--render", action="store_true")
            parser.add_argument("--force", action="store_true")
            parser.add_argument("--json", dest="as_json", action="store_true")
            args = parser.parse_args(argv)
            sb = self.build_sysml(
                pdir or Path(args.project),
                package_name=args.package_name,
                render=args.render,
                force=args.force,
            )
            if args.as_json:
                print(json.dumps(sb.to_dict(), ensure_ascii=False, indent=2))
            else:
                print(f"[build-sysml] {sb.status} pkg={sb.package_name} mode={sb.parse_mode}")
            return 0 if sb.status == "ok" else 1

        if command == "derive":
            parser = argparse.ArgumentParser(prog="v15 derive")
            parser.add_argument("project")
            parser.add_argument("--json", dest="as_json", action="store_true")
            args = parser.parse_args(argv)
            dr = self.derive_parameters(pdir or Path(args.project))
            if args.as_json:
                print(json.dumps(dr.to_dict(), ensure_ascii=False, indent=2))
            else:
                print(dr.summary)
            return 0 if dr.status == "ok" else 1

        if command == "authorize":
            parser = argparse.ArgumentParser(prog="v15 authorize")
            parser.add_argument("project")
            parser.add_argument("--max-cost", dest="max_cost", default="2.00")
            parser.add_argument("--max-requests", dest="max_requests", type=int, default=40)
            parser.add_argument("--max-repairs", dest="max_repairs", type=int, default=DEFAULT_MAX_REPAIR_ROUNDS)
            parser.add_argument("--max-input-tokens", dest="max_input_tokens", type=int, default=DEFAULT_MAX_INPUT_TOKENS_PER_REQ)
            parser.add_argument("--max-output-tokens", dest="max_output_tokens", type=int, default=DEFAULT_MAX_TOKENS)
            parser.add_argument("--model", default=DEFAULT_MODEL)
            parser.add_argument("--input-price", dest="input_price", default=str(DEFAULT_INPUT_USD_PER_M))
            parser.add_argument("--output-price", dest="output_price", default=str(DEFAULT_OUTPUT_USD_PER_M))
            parser.add_argument("--hours", type=float, default=24.0)
            parser.add_argument("--approval-note", dest="approval_note", default="CLI explicit user budget authorization")
            parser.add_argument("--budget-id", dest="budget_id", default=None)
            parser.add_argument("--policy-out", dest="policy_out", type=Path, default=None)
            parser.add_argument("--record-dir", dest="record_dirs", action="append", default=None)
            parser.add_argument("--bind-sysml", dest="bind_sysml", action="store_true")
            parser.add_argument("--json", dest="as_json", action="store_true")
            args = parser.parse_args(argv)
            try:
                target = assert_writable_project_dir(pdir or Path(args.project))
                target.mkdir(parents=True, exist_ok=True)
                now = datetime.now(timezone.utc)
                stop = now + timedelta(hours=max(0.1, float(args.hours)))
                bound_sha = ""
                if args.bind_sysml and (target / "model.sysml").is_file():
                    bound_sha = _sha256_file(target / "model.sysml")
                bgt_id = args.budget_id or f"bgt-{target.name}-{now.strftime('%Y%m%d%H%M%S')}"
                rec_dirs = tuple(args.record_dirs) if args.record_dirs else (
                    "budget_records/design",
                    "budget_records/followup",
                    "budget_records/repair",
                )
                policy = BudgetPolicy(
                    budget_id=bgt_id,
                    project_name=target.name,
                    model=str(args.model),
                    start_utc=now.isoformat(),
                    stop_utc=stop.isoformat(),
                    approval_note=str(args.approval_note),
                    max_requests=int(args.max_requests),
                    max_repairs_per_action=int(args.max_repairs),
                    max_cost_usd=Decimal(str(args.max_cost)),
                    input_usd_per_m=Decimal(str(args.input_price)),
                    output_usd_per_m=Decimal(str(args.output_price)),
                    max_input_tokens_per_req=int(args.max_input_tokens),
                    max_output_tokens_per_req=int(args.max_output_tokens),
                    timeout_s=float(DEFAULT_WALL_TIMEOUT_S),
                    status="approved",
                    bound_sysml_sha256=bound_sha,
                    record_dirs=rec_dirs,
                )
                out_path = write_budget_policy(target, policy, policy_path=args.policy_out)
            except (ValueError, OSError, BudgetError) as exc:
                print(f"错误：{exc}", file=sys.stderr)
                if args.as_json:
                    print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False, indent=2))
                return 1
            if args.as_json:
                print(json.dumps({"status": "ok", "policy_path": str(out_path), "policy": policy.to_dict()}, ensure_ascii=False, indent=2))
            else:
                print(
                    f"[authorize] 已授权预算：{out_path}（model={policy.model}, "
                    f"max_cost=US${policy.max_cost_usd}, max_requests={policy.max_requests}, "
                    f"输出 Token 按官方最大 {policy.max_output_tokens_per_req} 放开，仅以金额与次数为护栏）"
                )
            return 0

        if command == "budget-status":
            parser = argparse.ArgumentParser(prog="v15 budget-status")
            parser.add_argument("project")
            parser.add_argument("--policy", type=Path, default=None)
            parser.add_argument("--record-dir", dest="record_dirs", action="append", default=None)
            parser.add_argument("--json", dest="as_json", action="store_true")
            args = parser.parse_args(argv)
            target = Path(pdir or args.project).resolve()
            cur_sha = _sha256_file(target / "model.sysml") if (target / "model.sysml").is_file() else None
            insp = inspect_budget(
                target,
                policy_path=args.policy,
                record_dirs=args.record_dirs or None,
                current_sysml_sha256=cur_sha,
                auto_release_unsent=False,
            )
            if args.as_json:
                print(json.dumps(insp.to_dict(), ensure_ascii=False, indent=2))
            else:
                print(
                    f"[budget-status] {insp.status} | 已用请求 {insp.requests_used}/{insp.max_requests} | "
                    f"已用 US${insp.spent_cost_usd:.6f} / US${insp.max_cost_usd} | "
                    f"输出 Token 上限 {insp.max_output_tokens_per_req or DEFAULT_MAX_TOKENS}（官方最大 {DEFAULT_MAX_TOKENS}） | "
                    f"未明槽位 {len(insp.unresolved_slots)}"
                )
                if insp.message and insp.message != "ok":
                    print(f"  {insp.message}")
            return 0 if insp.status == "ok" else 1

        if command == "settle-budget-slot":
            parser = argparse.ArgumentParser(prog="v15 settle-budget-slot")
            parser.add_argument("project")
            parser.add_argument("--slot", required=True)
            parser.add_argument("--actor", required=True)
            parser.add_argument("--note", required=True)
            parser.add_argument("--policy", type=Path, default=None)
            parser.add_argument("--json", dest="as_json", action="store_true")
            args = parser.parse_args(argv)
            try:
                target = assert_writable_project_dir(pdir or Path(args.project))
                settled = settle_unresolved_slot_conservatively(
                    target,
                    args.slot,
                    actor=args.actor,
                    note=args.note,
                )
                after = inspect_budget(target, policy_path=args.policy, auto_release_unsent=False)
            except (FileNotFoundError, ValueError, OSError, BudgetError) as exc:
                print(f"错误：{exc}", file=sys.stderr)
                if args.as_json:
                    print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False, indent=2))
                return 1
            if args.as_json:
                print(json.dumps({"status": "ok", "settled_slot": settled.to_dict(), "budget_after": after.to_dict()}, ensure_ascii=False, indent=2))
            else:
                print(
                    f"[settle-budget-slot] 已按预留额保守结算 {settled.slot_id}（US${settled.actual_cost_usd:.6f}），"
                    f"当前预算状态={after.status}，剩余未明槽位={len(after.unresolved_slots)}"
                )
            return 0

        if command == "propose":
            parser = argparse.ArgumentParser(prog="v15 propose")
            parser.add_argument("project")
            parser.add_argument("--model", default=DEFAULT_MODEL)
            parser.add_argument("--base-url", dest="base_url", default=DEFAULT_BASE_URL)
            parser.add_argument("--api-key-env", dest="api_key_env", default=DEFAULT_API_KEY_ENV)
            parser.add_argument("--cache-dir", dest="cache_dir", type=Path, default=None)
            parser.add_argument("--cache-mode", dest="cache_mode", choices=("off", "read_write", "replay_only"), default="read_write")
            parser.add_argument("--policy", type=Path, default=None)
            parser.add_argument("--budget-dir", dest="budget_dir", type=Path, default=None)
            parser.add_argument("--task-id", dest="task_id", default=None)
            parser.add_argument("--arm", default="v15_interactive_propose")
            parser.add_argument("--idle-timeout", dest="idle_timeout", type=float, default=DEFAULT_IDLE_TIMEOUT_S)
            parser.add_argument("--wall-timeout", dest="wall_timeout", type=float, default=DEFAULT_WALL_TIMEOUT_S)
            parser.add_argument("--json", dest="as_json", action="store_true")
            args = parser.parse_args(argv)
            try:
                target = assert_writable_project_dir(pdir or Path(args.project))
                cfg = LlmProviderConfig(
                    base_url=str(args.base_url),
                    api_key_env=str(args.api_key_env),
                    model=str(args.model),
                    thinking_type=DEFAULT_THINKING_TYPE,
                    reasoning_effort=DEFAULT_REASONING_EFFORT,
                    max_tokens=DEFAULT_MAX_TOKENS,
                    idle_timeout_s=float(args.idle_timeout),
                    wall_timeout_s=float(args.wall_timeout),
                )
                client = OpenAICompatibleLlmClient(cfg)
                eff_budget_dir = args.budget_dir if args.budget_dir is not None else target
                res = self.propose_design(
                    target,
                    llm_client=client,
                    budget_project_dir=eff_budget_dir,
                    policy_path=args.policy,
                    task_id=args.task_id,
                    arm=args.arm,
                    cache_dir=args.cache_dir,
                    cache_mode=args.cache_mode,
                )
            except (FileNotFoundError, ValueError, OSError, BudgetError, LlmClientError) as exc:
                print(f"错误：{exc}", file=sys.stderr)
                if args.as_json:
                    print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False, indent=2))
                return 1
            if args.as_json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(
                    f"[propose] {res['status']} | llm_calls={res['llm_calls']} | "
                    f"cost=US${res['total_cost_usd']}\n  {res['message']}"
                )
            return 0 if res["status"] in ("PROPOSED", "EARLY_STOP_INFEASIBLE") else 1

        if command in ("design", "auto-design"):
            parser = argparse.ArgumentParser(prog=f"v15 {command}")
            parser.add_argument("project")
            if command == "auto-design":
                parser.add_argument("--mode", choices=("auto", "free_selection", "repair_only"), default="auto")
                parser.add_argument("--max-repairs", dest="max_repairs", type=int, default=DEFAULT_MAX_REPAIR_ROUNDS)
            parser.add_argument("--model", default=DEFAULT_MODEL)
            parser.add_argument("--base-url", dest="base_url", default=DEFAULT_BASE_URL)
            parser.add_argument("--api-key-env", dest="api_key_env", default=DEFAULT_API_KEY_ENV)
            parser.add_argument("--backend", choices=("rk4", "omc"), default="rk4")
            parser.add_argument("--cache-dir", dest="cache_dir", type=Path, default=None)
            parser.add_argument("--cache-mode", dest="cache_mode", choices=("off", "read_write", "replay_only"), default="read_write")
            parser.add_argument("--policy", type=Path, default=None)
            parser.add_argument("--budget-dir", dest="budget_dir", type=Path, default=None)
            parser.add_argument("--task-id", dest="task_id", default=None)
            parser.add_argument("--arm", default=("v15_agent" if command == "auto-design" else "v15_single_design"))
            parser.add_argument("--idle-timeout", dest="idle_timeout", type=float, default=DEFAULT_IDLE_TIMEOUT_S)
            parser.add_argument("--wall-timeout", dest="wall_timeout", type=float, default=DEFAULT_WALL_TIMEOUT_S)
            parser.add_argument("--json", dest="as_json", action="store_true")
            args = parser.parse_args(argv)
            try:
                target = assert_writable_project_dir(pdir or Path(args.project))
                cfg = LlmProviderConfig(
                    base_url=str(args.base_url),
                    api_key_env=str(args.api_key_env),
                    model=str(args.model),
                    thinking_type=DEFAULT_THINKING_TYPE,
                    reasoning_effort=DEFAULT_REASONING_EFFORT,
                    max_tokens=DEFAULT_MAX_TOKENS,
                    idle_timeout_s=float(args.idle_timeout),
                    wall_timeout_s=float(args.wall_timeout),
                )
                client = OpenAICompatibleLlmClient(cfg)
                eff_budget_dir = args.budget_dir if args.budget_dir is not None else target
                if command == "design":
                    res = run_uav_llm_single_design(
                        target,
                        llm_client=client,
                        sim_backend=args.backend,
                        budget_project_dir=eff_budget_dir,
                        policy_path=args.policy,
                        task_id=args.task_id,
                        arm=args.arm,
                        cache_dir=args.cache_dir,
                        cache_mode=args.cache_mode,
                    )
                else:
                    res = run_uav_llm_design_loop(
                        target,
                        llm_client=client,
                        mode=args.mode,
                        max_repair_rounds=int(args.max_repairs),
                        sim_backend=args.backend,
                        budget_project_dir=eff_budget_dir,
                        policy_path=args.policy,
                        task_id=args.task_id,
                        arm=args.arm,
                        cache_dir=args.cache_dir,
                        cache_mode=args.cache_mode,
                    )
            except (FileNotFoundError, ValueError, OSError, BudgetError, LlmClientError) as exc:
                print(f"错误：{exc}", file=sys.stderr)
                if args.as_json:
                    print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False, indent=2))
                return 1
            if args.as_json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(
                    f"[{command}] {res['status']} | llm_calls={res['llm_calls']} | "
                    f"repairs={res['repair_rounds_used']} | cost=US${res['total_cost_usd']}\n  {res['message']}"
                )
            return 0 if res["status"] in ("PASS", "EARLY_STOP_INFEASIBLE") else 1

        if command == "eval-m3":
            try:
                from .eval.runner import run_eval_m3_cli
            except ImportError:
                print(
                    "错误：M3b 冻结评测引擎（packs/multirotor_uav/eval/runner.py）尚未安装，将在窗口 2（M3b）落地。",
                    file=sys.stderr,
                )
                return 2
            return int(run_eval_m3_cli(argv))

        if command == "confirm":
            parser = argparse.ArgumentParser(prog="v15 confirm")
            parser.add_argument("project")
            parser.add_argument("--actor", default="cli_user")
            parser.add_argument("--note", default="")
            parser.add_argument("--mode", dest="confirmation_mode", choices=("human_confirmed", AUTO_LOOP_CONFIRM_MODE), default=None)
            parser.add_argument("--json", dest="as_json", action="store_true")
            args = parser.parse_args(argv)
            cf = self.confirm_design(
                pdir or Path(args.project),
                actor=args.actor,
                note=args.note,
                confirmation_mode=args.confirmation_mode,
            )
            if args.as_json:
                print(json.dumps(cf.to_dict(), ensure_ascii=False, indent=2))
            else:
                print(f"[confirm] {cf.status} sha={cf.sysml_sha256[:12]} mode={(cf.details or {}).get('confirmation_mode', '')}")
            return 0 if cf.status == "CONFIRMED" else 1

        if command in ("assemble", "generate"):
            parser = argparse.ArgumentParser(prog=f"v15 {command}")
            parser.add_argument("project")
            parser.add_argument("--json", dest="as_json", action="store_true")
            args = parser.parse_args(argv)
            ma = self.assemble_modelica(pdir or Path(args.project))
            if args.as_json:
                print(json.dumps(ma.to_dict(), ensure_ascii=False, indent=2))
            else:
                print(f"[{command}] {ma.status} backend={ma.backend}")
            return 0 if ma.status == "PASS" else 1

        if command in ("simulate", "omc-run"):
            parser = argparse.ArgumentParser(prog=f"v15 {command}")
            parser.add_argument("project")
            parser.add_argument("--backend", default=("omc" if command == "omc-run" else None))
            parser.add_argument("--recompile", action="store_true")
            parser.add_argument("--compile-timeout", dest="compile_timeout", type=float, default=180.0)
            parser.add_argument("--sim-timeout", dest="sim_timeout", type=float, default=120.0)
            parser.add_argument("--json", dest="as_json", action="store_true")
            args = parser.parse_args(argv)
            sim = self.run_simulation(
                pdir or Path(args.project),
                backend=args.backend,
                recompile=args.recompile,
                compile_timeout_s=args.compile_timeout,
                sim_timeout_s=args.sim_timeout,
            )
            if args.as_json:
                print(json.dumps(sim.to_dict(), ensure_ascii=False, indent=2))
            else:
                print(f"[{command}] {sim.status} ({sim.passed_count}/{sim.scenario_count} scenarios PASS, {sim.elapsed_s:.2f}s)")
            return 0 if sim.status in ("PASS", "FAIL") else 1

        if command == "judge":
            parser = argparse.ArgumentParser(prog="v15 judge")
            parser.add_argument("project")
            parser.add_argument("--recompute", action="store_true")
            parser.add_argument("--json", dest="as_json", action="store_true")
            args = parser.parse_args(argv)
            jr = self.judge(pdir or Path(args.project), recompute=args.recompute)
            if args.as_json:
                print(json.dumps(jr.to_dict(), ensure_ascii=False, indent=2))
            else:
                print(f"[judge] {jr.status}: {jr.task_conclusion}")
            return 0 if jr.status in ("PASS", "FAIL", "NOT_RUN") else 1

        if command == "diagnose":
            parser = argparse.ArgumentParser(prog="v15 diagnose")
            parser.add_argument("project")
            parser.add_argument("--save", action="store_true")
            parser.add_argument("--json", dest="as_json", action="store_true")
            args = parser.parse_args(argv)
            dg = self.diagnose(pdir or Path(args.project), save=args.save)
            if args.as_json:
                print(json.dumps(dg.to_dict(), ensure_ascii=False, indent=2))
            else:
                print(dg.brief_text)
            return 0 if dg.status == "ok" else 1

        if command == "patch":
            parser = argparse.ArgumentParser(prog="v15 patch")
            parser.add_argument("project")
            parser.add_argument("--set", dest="sets", action="append", required=True)
            parser.add_argument("--unlock", action="store_true")
            parser.add_argument("--expected-sha256", dest="expected_sha", default=None)
            parser.add_argument("--json", dest="as_json", action="store_true")
            args = parser.parse_args(argv)
            try:
                target = assert_writable_project_dir(pdir or Path(args.project))
                sysml_path = target / "model.sysml"
                if not sysml_path.is_file():
                    raise FileNotFoundError(f"缺少规范源模型：{sysml_path}")
                raw_bytes = sysml_path.read_bytes()
            except (FileNotFoundError, OSError, ValueError) as exc:
                print(f"错误：{exc}", file=sys.stderr)
                if args.as_json:
                    print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False, indent=2))
                return 1
            cur_sha = hashlib.sha256(raw_bytes).hexdigest()
            if args.expected_sha and args.expected_sha != cur_sha:
                print(f"错误：SHA-256 冲突（期望 {args.expected_sha[:12]}，当前 {cur_sha[:12]}）。", file=sys.stderr)
                return 2
            edits: list[GenericPatchEdit] = []
            for item in args.sets:
                if "=" not in item:
                    print(f"错误：--set 参数必须为 path=value 格式：{item!r}", file=sys.stderr)
                    return 2
                k, v = item.split("=", 1)
                edits.append(GenericPatchEdit(path=k.strip(), new_value=v.strip()))
            ensure_parser_warmed(announce=False)
            try:
                res = patch_generic_scalars(
                    raw_bytes.decode("utf-8-sig"),
                    edits,
                    unlock_confirmed=args.unlock,
                    validate=True,
                )
            except (SysMLSyntaxError, UnicodeDecodeError, ValueError) as exc:
                print(f"错误：{exc}", file=sys.stderr)
                if args.as_json:
                    print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False, indent=2))
                return 1
            guard_errors: list[str] = []
            if res.status == "ok" and res.patched_source is not None and res.ir is not None:
                guard_errors = validate_ir_write_gate(res.ir, extra_rule_ids=("EIDS-03-REQSYNC",))
            new_vid: str | None = None
            if res.status == "ok" and not guard_errors and res.patched_source is not None:
                sysml_path.write_text(res.patched_source, encoding="utf-8", newline="\n")
                new_vid, _ = ensure_current_version_matches_sysml(
                    target,
                    reason="cli_patch:" + ",".join(item["path"] for item in res.applied),
                )
            eff_status = "bounds_blocked" if guard_errors else res.status
            eff_errors = list(res.errors) + guard_errors
            if args.as_json:
                print(
                    json.dumps(
                        {
                            "status": eff_status,
                            "version_id": new_vid,
                            "applied": res.applied if not guard_errors else [],
                            "errors": eff_errors,
                            "locked_items": res.locked_items,
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                print(f"[patch] {eff_status}" + (f" ({new_vid})" if new_vid else ""))
                for gerr in eff_errors:
                    print(f"  - {gerr}", file=sys.stderr)
            return 0 if eff_status == "ok" else 1

        if command == "apply-decision":
            parser = argparse.ArgumentParser(prog="v15 apply-decision")
            parser.add_argument("project")
            parser.add_argument("--file", dest="decision_file", type=Path, default=None)
            parser.add_argument("--action", default=None)
            parser.add_argument("--kit", default=None)
            parser.add_argument("--battery", default=None)
            parser.add_argument("--config", default=None)
            parser.add_argument("--speed", type=float, default=None)
            parser.add_argument("--wheelbase", type=float, default=None)
            parser.add_argument("--rationale", default=None)
            parser.add_argument("--json", dest="as_json", action="store_true")
            args = parser.parse_args(argv)
            try:
                dec_payload: dict[str, Any] | None = None
                if args.decision_file is not None:
                    dpath = Path(args.decision_file)
                    if not dpath.is_file():
                        raise FileNotFoundError(f"找不到决策 JSON 文件：{dpath}")
                    dec_payload = json.loads(dpath.read_text(encoding="utf-8-sig"))
                res = apply_design_decision(
                    pdir or Path(args.project),
                    dec_payload,
                    action=args.action,
                    kit_id=args.kit,
                    battery_id=args.battery,
                    rotor_config=args.config,
                    cruise_speed_mps=args.speed,
                    wheelbase_m=args.wheelbase,
                    rationale=args.rationale,
                )
            except (FileNotFoundError, OSError, UnicodeDecodeError, ValueError, KeyError) as exc:
                print(f"错误：{exc}", file=sys.stderr)
                if args.as_json:
                    print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False, indent=2))
                return 1
            if args.as_json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(res["message"])
            return 0

        if command == "switch-kit":
            parser = argparse.ArgumentParser(prog="v15 switch-kit")
            parser.add_argument("project")
            parser.add_argument("--kit", default=None)
            parser.add_argument("--battery", default=None)
            parser.add_argument("--wheelbase", type=float, default=None)
            parser.add_argument("--json", dest="as_json", action="store_true")
            args = parser.parse_args(argv)
            try:
                res = switch_kit(
                    pdir or Path(args.project),
                    kit_id=args.kit,
                    battery_id=args.battery,
                    wheelbase_m=args.wheelbase,
                )
            except (FileNotFoundError, OSError, UnicodeDecodeError, ValueError, KeyError) as exc:
                print(f"错误：{exc}", file=sys.stderr)
                if args.as_json:
                    print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False, indent=2))
                return 1
            if args.as_json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(res["message"])
            return 0

        if command == "switch-rotor":
            parser = argparse.ArgumentParser(prog="v15 switch-rotor")
            parser.add_argument("project")
            parser.add_argument("--config", required=True)
            parser.add_argument("--wheelbase", type=float, default=None)
            parser.add_argument("--json", dest="as_json", action="store_true")
            args = parser.parse_args(argv)
            try:
                res = switch_rotor_config(
                    pdir or Path(args.project),
                    rotor_config=args.config,
                    wheelbase_m=args.wheelbase,
                )
            except (FileNotFoundError, OSError, UnicodeDecodeError, ValueError, KeyError) as exc:
                print(f"错误：{exc}", file=sys.stderr)
                if args.as_json:
                    print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False, indent=2))
                return 1
            if args.as_json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(res["message"])
            return 0

        if command == "import-ids":
            parser = argparse.ArgumentParser(prog="v15 import-ids")
            parser.add_argument("project")
            parser.add_argument("--file", dest="override_file", type=Path, required=True)
            parser.add_argument("--confirm", action="store_true")
            parser.add_argument("--preview", action="store_true")
            parser.add_argument("--actor", default="cli_user")
            parser.add_argument("--note", default="")
            parser.add_argument("--json", dest="as_json", action="store_true")
            args = parser.parse_args(argv)
            try:
                res = apply_ids_override(
                    pdir or Path(args.project),
                    args.override_file,
                    confirm=bool(args.confirm and not args.preview),
                    actor=args.actor,
                    note=args.note,
                )
            except (FileNotFoundError, OSError, UnicodeDecodeError, ValueError, KeyError) as exc:
                print(f"错误：{exc}", file=sys.stderr)
                if args.as_json:
                    print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False, indent=2))
                return 1
            if args.as_json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(f"[import-ids] {res['status']}: {res.get('message') or res.get('errors')}")
            return 0 if res["status"] in ("ok", "CONFIRMATION_REQUIRED") else 1

        if command == "eids-xlsx":
            parser = argparse.ArgumentParser(prog="v15 eids-xlsx")
            parser.add_argument("project")
            parser.add_argument("--out", type=Path, default=None)
            parser.add_argument("--json", dest="as_json", action="store_true")
            args = parser.parse_args(argv)
            target = Path(pdir or args.project).resolve()
            out_xlsx = args.out if args.out is not None else (target / "单机IDS交付表.xlsx")
            assert_writable_project_dir(out_xlsx.parent)
            res, view, _chk = project_and_check_uav_eids(target, write_json=False)
            if view is None:
                print(f"错误：{res.summary}", file=sys.stderr)
                return 1
            written = export_eids_xlsx(view, out_xlsx, project_dir=target)
            if args.as_json:
                print(json.dumps({"status": "ok", "xlsx_path": str(written), "eids_status": res.status}, ensure_ascii=False, indent=2))
            else:
                print(f"[eids-xlsx] 已导出 5-Sheet 单机 IDS 交付表：{written}")
            return 0

        print(f"错误：multirotor_uav 不支持的子命令：{command!r}", file=sys.stderr)
        return 2

    # --- Entrypoint 3: launch_chat ---

    def launch_chat(
        self,
        project_dir: Path | None = None,
        argv: list[str] | None = None,
    ) -> int:
        target = project_dir
        if target is None and argv:
            target = Path(argv[0])
        if target is None:
            print("错误：请指定多旋翼无人机项目目录。", file=sys.stderr)
            return 1
        shell = MultirotorChatShell(self, target)
        return shell.run()


__all__ = [
    "MULTIROTOR_UAV_COMMANDS",
    "MULTIROTOR_UAV_COMMAND_SPECS",
    "MultirotorUavPack",
]
