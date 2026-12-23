"""V14 Unified Workflow Orchestration Layer (``v14_pipeline.py``).

Inspects the real files on disk inside ``projects/<项目名>/`` (or any project path) and
deterministically computes:
- current lifecycle stage & Chinese stage label;
- version lineage list (``versions/v1``, ``v2``, ...) & active version & unsynced dirty state;
- 3-tier first-time Modelica generation classification (G6);
- unified shared budget status, 3-directory merged usage, unresolved slots & released unsent slots (G8+G13);
- recommended next action with explicit ``is_paid`` flag and cost explanation;
- full ordered action list for both ``v14 status`` CLI and ``v14 chat`` Chinese numbered menu.

Never initiates network/API calls; strictly read-only except optional G13 auto-release of
confirmed-unsent local transport failures.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from hashlib import sha256
import json
from pathlib import Path
import re
from typing import Any

from .v13_project_cli import cli_cmd, resolve_preview_id, resolve_record_dir
from .v14_budget import (
    format_unresolved_slots_block,
    inspect_shared_budget,
)
from .v14_project_base import PROJECTS, ROOT, TEMPLATE_V2
from .v14_review_sync import GUARDRAILS_FILE_NAME
from .v14_workflow import classify_generate_tier

PRESET_TEMPLATES: tuple[dict[str, str], ...] = (
    {
        "id": "blank_v2",
        "label": "空白正式表（V2 · 34 格）",
        "xlsx": str(TEMPLATE_V2),
        "need": "",
    },
    {
        "id": "four_wheel_minimal",
        "label": "四轮巡检极简留空（V2 预设）",
        "xlsx": str(ROOT / "outputs" / "新拟参数表_四轮极简留空V2" / "四轮巡检_极简留空_V2.xlsx"),
        "need": str(ROOT / "outputs" / "新拟参数表_四轮极简留空V2" / "四轮巡检_极简留空_任务需求.txt"),
    },
    {
        "id": "asym2_exact",
        "label": "Asym2 精准对标（V2 预设）",
        "xlsx": str(ROOT / "outputs" / "导师演示_Asym2留空V2" / "Asym2_精准对标_V2（保底备用）.xlsx"),
        "need": str(ROOT / "outputs" / "导师演示_Asym2留空V2" / "Asym2_精准对标_任务需求.txt"),
    },
    {
        "id": "asym2_open",
        "label": "Asym2 留空发挥（V2 预设）",
        "xlsx": str(ROOT / "outputs" / "导师演示_Asym2留空V2" / "Asym2_留空发挥_V2.xlsx"),
        "need": str(ROOT / "outputs" / "导师演示_Asym2留空V2" / "Asym2_留空发挥_任务需求.txt"),
    },
)


@dataclass
class PipelineAction:
    """One concrete action exposed to CLI status hints and ``v14 chat`` numbered menu."""

    key: str
    title: str
    cli_command: str
    is_paid: bool = False
    cost_note: str = "免费"
    available: bool = True
    reason: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ProjectPipelineState:
    """Complete file-backed snapshot of a V14 project's workflow position."""

    project_name: str
    project_dir: str
    exists: bool
    stage: str
    stage_label: str
    has_spec_form: bool = False
    has_record: bool = False
    has_preview: bool = False
    has_design_draft: bool = False
    latest_readback_status: str | None = None
    latest_readback_issue_count: int = 0
    has_sysml: bool = False
    has_audit: bool = False
    sysml_sha256: str | None = None
    backend_hint: str | None = None
    has_mechanisms: bool = False
    generate_tier: dict[str, Any] = field(default_factory=dict)
    review_guardrails_status: str = "NOT_RUN"
    review_guardrails_blocked: bool = False
    has_confirm_receipt: bool = False
    confirm_matches_sysml: bool = False
    has_modelica: bool = False
    modelica_sha256: str | None = None
    has_judge: bool = False
    judge_matches_modelica: bool = False
    judge_summary: dict[str, Any] = field(default_factory=dict)
    versions: list[dict[str, Any]] = field(default_factory=list)
    active_version: str | None = None
    dirty_unsynced: bool = False
    dirty_requires_control_rewrite: bool = False
    dirty_backend_switch_needed: bool = False
    budget: dict[str, Any] = field(default_factory=dict)
    usage: dict[str, Any] = field(default_factory=dict)
    unresolved_slots: list[dict[str, Any]] = field(default_factory=list)
    released_unsent_slots: list[dict[str, Any]] = field(default_factory=list)
    recommended_next: PipelineAction | None = None
    menu_actions: list[PipelineAction] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        return data


def _sha256_file(path: Path) -> str:
    return sha256(path.read_bytes()).hexdigest()


def _safe_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8-sig"))
        return loaded if isinstance(loaded, dict) else None
    except (OSError, ValueError):
        return None


def list_projects(projects_root: Path | None = None) -> list[Path]:
    """List existing project directories under ``week15/projects/``."""
    root = projects_root or PROJECTS
    if not root.is_dir():
        return []
    return sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.name)


def _scan_versions(pdir: Path) -> list[dict[str, Any]]:
    versions_root = pdir / "versions"
    if not versions_root.is_dir():
        return []
    numbered: list[tuple[int, Path]] = []
    for item in versions_root.iterdir():
        if item.is_dir():
            m = re.fullmatch(r"v(\d+)", item.name)
            if m:
                numbered.append((int(m.group(1)), item))
    numbered.sort(key=lambda pair: pair[0])

    out: list[dict[str, Any]] = []
    for _, vdir in numbered:
        meta = _safe_json(vdir / "version_meta.json") or {}
        jdata = _safe_json(vdir / "judge.json") or {}
        task = jdata.get("task") if isinstance(jdata.get("task"), dict) else {}
        out.append({
            "version_id": vdir.name,
            "parent_version": meta.get("parent_version"),
            "backend": meta.get("backend"),
            "sync_mode": meta.get("sync_mode"),
            "control_rewritten": bool(meta.get("control_rewritten", False)),
            "has_sysml": (vdir / "model.sysml").is_file(),
            "has_modelica": (vdir / "model.mo").is_file(),
            "has_judge": (vdir / "judge.json").is_file(),
            "analysis_status": jdata.get("analysis_status"),
            "task_conclusion": task.get("conclusion"),
            "created_utc": meta.get("created_utc"),
        })
    return out


def _latest_readback_info(pdir: Path) -> tuple[bool, bool, bool, str | None, int]:
    """Inspect ``读表记录`` for latest record, preview, and design readback status."""
    has_record = False
    has_preview = False
    has_draft = False
    rb_status: str | None = None
    rb_issue_count = 0

    try:
        record = resolve_record_dir(pdir, None)
        has_record = True
    except ValueError:
        return False, False, False, None, 0

    try:
        preview, _ = resolve_preview_id(record, None)
        has_preview = True
    except ValueError:
        return has_record, False, False, None, 0

    chk_dirs = sorted(
        (p for p in preview.glob("核查-*") if p.is_dir() and (p / "读回结果.json").is_file()),
        key=lambda p: (p.stat().st_mtime, p.name),
    )
    if chk_dirs:
        latest = chk_dirs[-1]
        rb = _safe_json(latest / "读回结果.json") or {}
        rb_status = str(rb.get("状态")) if rb.get("状态") is not None else None
        issues = rb.get("缺项")
        rb_issue_count = len(issues) if isinstance(issues, list) else 0
        has_draft = (latest / "设计草案.json").is_file()
    return has_record, has_preview, has_draft, rb_status, rb_issue_count


def _inspect_dirty_sync_needs(pdir: Path, cur_ir: Any, audit_dict: dict[str, Any] | None) -> tuple[bool, bool, bool]:
    """Determine if ``model.sysml`` drifted from synced ``model.mo`` and whether control rewrite / backend switch is needed."""
    from v14_sysml.extractor import extract_ir
    from v14_sysml.parser import parse_sysml
    from v14_sysml.sync_engine import detect_structural_changes
    from v14_sysml.validator import validate_ir
    from v14_sysml.ir import SpecAudit

    mo_path = pdir / "model.mo"
    if not mo_path.is_file() or cur_ir is None:
        return False, False, False

    cur_sysml_sha = _sha256_file(pdir / "model.sysml")
    active_meta = _safe_json(pdir / "active_version.json") or {}
    manifest = _safe_json(pdir / "manifest.json") or {}
    synced_sha = (active_meta.get("hashes") or {}).get("sysml_sha256") or manifest.get("sysml_sha256")
    dirty = bool(synced_sha and synced_sha != cur_sysml_sha)
    if not dirty:
        return False, False, False

    audit_obj = SpecAudit.from_dict(audit_dict) if isinstance(audit_dict, dict) else None
    val_rep = validate_ir(cur_ir, audit=audit_obj)
    backend_switch = bool(
        cur_ir.backend_hint == "V13Planar"
        and any(e.code == "planar_symmetry_violation" for e in val_rep.errors)
    )
    baseline_ir = None
    last_synced = pdir / ".studio_last_synced" / "model.sysml"
    if last_synced.is_file():
        try:
            baseline_ir = extract_ir(parse_sysml(last_synced.read_bytes().decode("utf-8-sig")))
        except Exception:
            baseline_ir = None
    sdiff = detect_structural_changes(
        cur_ir,
        baseline_ir=baseline_ir,
        baseline_mo=mo_path.read_text(encoding="utf-8"),
        baseline_manifest=manifest,
        audit=audit_dict,
        backend_switched=backend_switch,
    )
    return True, bool(sdiff.get("requires_control_rewrite")), backend_switch


def inspect_project_state(
    project_dir: Path | str,
    *,
    auto_release_unsent: bool = True,
) -> ProjectPipelineState:
    """Inspect real project files and return a complete ``ProjectPipelineState``."""
    pdir = Path(project_dir)
    pname = pdir.name
    cmd = cli_cmd()

    if not pdir.is_dir():
        rec = PipelineAction(
            key="new",
            title=f"新建项目「{pname}」",
            cli_command=f'{cmd} new "{pname}"',
            is_paid=False,
            cost_note="免费（本地建项）",
            reason="项目目录尚不存在。",
        )
        return ProjectPipelineState(
            project_name=pname,
            project_dir=str(pdir),
            exists=False,
            stage="project_missing",
            stage_label="项目尚未建立",
            recommended_next=rec,
            menu_actions=[rec],
        )

    has_spec_form = (pdir / "规格填写.xlsx").is_file()
    has_record, has_preview, has_draft, rb_status, rb_issues = _latest_readback_info(pdir)
    sysml_path = pdir / "model.sysml"
    audit_path = pdir / "spec_audit.json"
    mo_path = pdir / "model.mo"
    confirm_path = pdir / "confirm_receipt.json"
    judge_path = pdir / "judge.json"

    has_sysml = sysml_path.is_file()
    has_audit = audit_path.is_file()
    sysml_sha = _sha256_file(sysml_path) if has_sysml else None
    audit_dict = _safe_json(audit_path)

    cur_ir = None
    backend_hint = None
    has_mechanisms = False
    gen_tier: dict[str, Any] = {}
    if has_sysml:
        try:
            from v14_sysml.extractor import extract_ir
            from v14_sysml.parser import parse_sysml

            cur_ir = extract_ir(parse_sysml(sysml_path.read_bytes().decode("utf-8-sig")))
            backend_hint = cur_ir.backend_hint
            has_mechanisms = bool(cur_ir.mechanisms)
            has_reusable = False
            if mo_path.is_file():
                mo_txt = mo_path.read_text(encoding="utf-8", errors="ignore")
                has_reusable = "V13_AI_CONTROL_VARS_BEGIN" in mo_txt
            gen_tier = classify_generate_tier(cur_ir, has_reusable_control=has_reusable)
        except Exception:
            cur_ir = None

    # Review guardrails freshness check
    rg_doc = _safe_json(pdir / GUARDRAILS_FILE_NAME)
    rg_status = "NOT_RUN"
    rg_blocked = False
    if rg_doc is not None:
        if has_sysml and rg_doc.get("sysml_sha256") != sysml_sha:
            rg_status = "STALE"
            rg_blocked = bool(rg_doc.get("blocked_for_confirm"))
        else:
            rg_status = str(rg_doc.get("status") or "UNKNOWN")
            rg_blocked = bool(rg_doc.get("blocked_for_confirm"))

    # Confirmation state
    confirm_doc = _safe_json(confirm_path)
    has_confirm = confirm_doc is not None and confirm_doc.get("status") == "CONFIRMED"
    confirm_matches = bool(has_confirm and sysml_sha and confirm_doc.get("sysml_sha256") == sysml_sha)

    # Modelica & versions & dirty check
    has_mo = mo_path.is_file()
    mo_sha = _sha256_file(mo_path) if has_mo else None
    versions = _scan_versions(pdir)
    active_meta = _safe_json(pdir / "active_version.json") or {}
    active_version = active_meta.get("version_id") or (versions[-1]["version_id"] if versions else None)
    dirty_unsynced, dirty_rewrite, dirty_switch = _inspect_dirty_sync_needs(pdir, cur_ir, audit_dict)

    # Judge summary
    judge_doc = _safe_json(judge_path)
    has_judge = judge_doc is not None
    judge_matches_mo = False
    judge_summary: dict[str, Any] = {}
    if judge_doc is not None:
        v14_bind = judge_doc.get("v14_binding") if isinstance(judge_doc.get("v14_binding"), dict) else {}
        judge_matches_mo = bool(mo_sha and v14_bind.get("modelica_sha256") == mo_sha)
        task_obj = judge_doc.get("task") if isinstance(judge_doc.get("task"), dict) else {}
        events_obj = judge_doc.get("events") if isinstance(judge_doc.get("events"), dict) else {}
        ev_asc = events_obj.get("ascent") if isinstance(events_obj.get("ascent"), dict) else {}
        ev_desc = events_obj.get("descent") if isinstance(events_obj.get("descent"), dict) else {}
        asc_time = (
            (ev_asc.get("exit_geometry") or {}).get("time_s")
            if isinstance(ev_asc.get("exit_geometry"), dict)
            else ((task_obj.get("ascent") or {}).get("duration_s") if isinstance(task_obj.get("ascent"), dict) else None)
        )
        desc_time = (
            (ev_desc.get("whole_vehicle_exit") or {}).get("time_s")
            if isinstance(ev_desc.get("whole_vehicle_exit"), dict)
            else ((task_obj.get("descent") or {}).get("duration_s") if isinstance(task_obj.get("descent"), dict) else None)
        )
        judge_summary = {
            "analysis_status": judge_doc.get("analysis_status"),
            "task_conclusion": task_obj.get("conclusion"),
            "ascent_s": asc_time,
            "descent_s": desc_time,
            "csv_path": v14_bind.get("csv_path"),
            "archive_dir": v14_bind.get("omc_archive_dir"),
        }

    # Unified shared budget & G8+G13 3-dir merged usage
    budget_info = inspect_shared_budget(
        pdir,
        current_sysml_sha256=sysml_sha,
        auto_release_unsent=auto_release_unsent,
    )
    budget_public = {k: v for k, v in budget_info.items() if k != "budget"}
    usage = dict(budget_info.get("usage") or {})
    unresolved_slots = list(budget_info.get("unresolved_slots") or [])
    released_unsent = list(budget_info.get("released_unsent_slots") or [])
    budget_authorized = bool(budget_info.get("authorized"))
    budget_missing = budget_info.get("budget_source") == "missing"

    # Determine lifecycle stage & primary recommended next action
    stage = "unknown"
    stage_label = "未知状态"
    recommended: PipelineAction

    if not has_sysml:
        if not has_record:
            if has_spec_form:
                stage = "needs_read"
                stage_label = "已建项，待读取本地规格表"
                recommended = PipelineAction(
                    key="read",
                    title="读取本地规格表与任务需求（read）",
                    cli_command=f'{cmd} read "{pname}"',
                    is_paid=False,
                    cost_note="免费（本地读表）",
                    reason="已有 规格填写.xlsx，需先本地读表生成输入快照。",
                )
            else:
                stage = "needs_spec_form"
                stage_label = "缺少规格表"
                recommended = PipelineAction(
                    key="status",
                    title="核对项目目录与规格表（status）",
                    cli_command=f'{cmd} status "{pname}"',
                    is_paid=False,
                    cost_note="免费（只读）",
                    reason="项目目录缺少 规格填写.xlsx 与 model.sysml。",
                )
        elif not has_preview:
            stage = "needs_preview"
            stage_label = "已读表，待发给 AI 前本地打包与冲突体检"
            recommended = PipelineAction(
                key="preview",
                title="发给 AI 前本地打包与冲突体检（preview）",
                cli_command=f'{cmd} preview "{pname}"',
                is_paid=False,
                cost_note="免费（离线检查）",
                reason="已生成读表快照，需先离线打包待发请求并检查锁定值冲突。",
            )
        elif rb_status == "可供审阅" and has_draft:
            stage = "needs_build_sysml"
            stage_label = "已有可供审阅设计草案，待本地生成系统模型与四视图"
            recommended = PipelineAction(
                key="build-sysml",
                title="由设计草案本地生成系统模型与四视图图纸（build-sysml）",
                cli_command=f'{cmd} build-sysml "{pname}"',
                is_paid=False,
                cost_note="免费（确定性出图）",
                reason="最新设计读回已可供审阅，尚未生成 model.sysml 与四视图。",
            )
        elif rb_status in {"回复读取失败", "设计待澄清", "只有参数"}:
            stage = "needs_clarification"
            stage_label = f"设计读回待处理（{rb_status}，缺项 {rb_issues} 条）"
            recommended = PipelineAction(
                key="inspect-design",
                title="只读查看设计缺项与体检结果（inspect-design）",
                cli_command=f'{cmd} inspect-design "{pname}" --summary',
                is_paid=False,
                cost_note="免费（只读检查）",
                reason=f"最新设计读回为「{rb_status}」，先只读查看缺项后再决定是否发起付费修订。",
            )
        elif budget_missing:
            stage = "needs_authorization"
            stage_label = "已体检打包，待设置项目共享预算授权"
            recommended = PipelineAction(
                key="authorize",
                title="设置项目共享预算授权（默认 US$2.00 / 40 次 / 72h）（authorize）",
                cli_command=f'{cmd} authorize "{pname}"',
                is_paid=False,
                cost_note="免费（本地写入预算授权）",
                reason="发起首次整车设计（DeepSeek）前须先批准本项目共享预算。",
            )
        else:
            stage = "needs_design"
            stage_label = "已打包且已授权，待 AI 生成首次整车设计并自动出图"
            recommended = PipelineAction(
                key="design",
                title="让 AI 首次整车设计并自动出图（design）",
                cli_command=f'{cmd} design "{pname}" --live',
                is_paid=True,
                cost_note="收费（DeepSeek API · 1 次首次设计调用）",
                reason="待发请求与共享预算均已就绪，完成后将自动生成 model.sysml 与四视图。",
            )
    else:
        # model.sysml exists
        if not has_confirm and not has_mo:
            if rg_status in ("NOT_RUN", "STALE"):
                stage = "needs_review"
                stage_label = "已出图，待审阅体检与看图确认"
                recommended = PipelineAction(
                    key="review",
                    title="审阅设计并做四项安全体检（review）",
                    cli_command=f'{cmd} review "{pname}" --brief',
                    is_paid=False,
                    cost_note="免费（本地护栏校验）",
                    reason="检查设计合同、待澄清项、摩擦系数与几何必撞；确认前建议打开工作台看图。",
                )
            elif rg_blocked:
                stage = "review_blocked"
                stage_label = "审阅体检存在阻断项（需在工作台看图改数或让 AI 修订）"
                recommended = PipelineAction(
                    key="studio",
                    title="打开工作台看图与受控改数（studio）",
                    cli_command=f'{cmd} studio "{pname}"',
                    is_paid=False,
                    cost_note="免费（本地工作台）",
                    reason="当前方案未通过全部阻断检查，需先在工作台查看改数或发起 AI 修订。",
                )
            else:
                stage = "ready_to_confirm"
                stage_label = "审阅体检已通过，看图无误后可锁定确认 v1"
                recommended = PipelineAction(
                    key="confirm",
                    title="锁定确认当前方案，生成 v1 基线（confirm）",
                    cli_command=f'{cmd} confirm "{pname}"',
                    is_paid=False,
                    cost_note="免费（本地哈希锁定）",
                    reason="审阅护栏已通过；建议先打开工作台看图核对，无误后锁定生成仿真源码。",
                )
        elif has_confirm and not has_mo:
            if not confirm_matches:
                stage = "confirm_stale"
                stage_label = "确认后又修改了模型，待重新体检并确认"
                recommended = PipelineAction(
                    key="review",
                    title="重新审阅设计并做四项安全体检（review）",
                    cli_command=f'{cmd} review "{pname}" --brief',
                    is_paid=False,
                    cost_note="免费（本地护栏校验）",
                    reason="当前 model.sysml 与 confirm_receipt.json 摘要不一致，且尚未生成 model.mo。",
                )
            else:
                stage = "needs_generate"
                tier = gen_tier.get("tier") or "multibody_wheel_only"
                default_paid = bool(gen_tier.get("default_paid", True))
                if tier == "planar_free":
                    stage_label = "已确认（平面车），待免费生成仿真代码"
                    recommended = PipelineAction(
                        key="generate",
                        title="生成平面车仿真代码（免费固定装配）（generate）",
                        cli_command=f'{cmd} generate "{pname}"',
                        is_paid=False,
                        cost_note="免费（V13Planar 确定性装配）",
                        reason="平面车由程序确定性生成 Modelica，零 API 费用。",
                        extra={"tier": tier},
                    )
                elif tier == "multibody_wheel_only":
                    stage_label = "已确认（纯轮子多体车），待生成仿真代码"
                    recommended = PipelineAction(
                        key="generate",
                        title=(
                            "让 AI 按控制策略生成多体仿真代码（默认；可选免费通用）（generate）"
                            if default_paid
                            else "生成仿真代码（复用已有已过门禁控制）（generate）"
                        ),
                        cli_command=f'{cmd} generate "{pname}"',
                        is_paid=default_paid,
                        cost_note="收费（DeepSeek API · AI 按用户策略写控制；或显式选 --free-generic-control 免费通用控制）" if default_paid else "免费（复用既有控制）",
                        reason="纯轮子多体车默认由 AI 依用户控制策略编写控制代码，也可显式选用免费通用控制。",
                        extra={"tier": tier, "allows_free_generic_control": True},
                    )
                else:
                    stage_label = "已确认（含摆臂/伸缩机构多体车），待生成控制并装配仿真代码"
                    recommended = PipelineAction(
                        key="generate",
                        title=(
                            "让 AI 按机构时序生成多体仿真代码（generate）"
                            if default_paid
                            else "生成仿真代码（复用已有已过门禁控制）（generate）"
                        ),
                        cli_command=f'{cmd} generate "{pname}"',
                        is_paid=default_paid,
                        cost_note="收费（DeepSeek API · AI 写机构协同控制）" if default_paid else "免费（复用既有控制）",
                        reason="含活动机构的多体车须由 AI 编写控制区段并过门禁。",
                        extra={"tier": tier, "allows_free_generic_control": False},
                    )
        elif dirty_unsynced:
            if dirty_switch:
                stage = "needs_backend_switch_sync"
                stage_label = "已打破平面车对称边界，待确认切换多体后端并重写控制"
                recommended = PipelineAction(
                    key="sync",
                    title="确认切换多体后端并由 AI 重写控制，派生新版本（sync）",
                    cli_command=f'{cmd} sync "{pname}" --confirm-backend-switch --rewrite-control',
                    is_paid=True,
                    cost_note="收费（DeepSeek API · 后端切换控制重写）",
                    reason="当前修改已超出 V13Planar 边界，需显式确认后端切换并重写控制。",
                )
            elif dirty_rewrite:
                stage = "needs_structural_sync"
                stage_label = "工作台存在结构变更，待同步结构改动并重写控制"
                recommended = PipelineAction(
                    key="sync",
                    title="同步结构改动并由 AI 重写控制，派生新版本（sync）",
                    cli_command=f'{cmd} sync "{pname}" --rewrite-control',
                    is_paid=True,
                    cost_note="收费（DeepSeek API · 结构级控制重写）",
                    reason="拓扑/控制接口已变化，需重写控制区段并派生 vN。",
                )
            else:
                stage = "needs_numeric_sync"
                stage_label = "工作台有数值修改，待零费用同步并派生新版本"
                recommended = PipelineAction(
                    key="sync",
                    title="同步工作台改数（免费复用控制，派生新版本）（sync）",
                    cli_command=f'{cmd} sync "{pname}"',
                    is_paid=False,
                    cost_note="免费（确定性数值同步，零 API 调用）",
                    reason="仅数值参数变化，可免费重建骨架、复用控制并派生新版本。",
                )
        elif not has_judge or not judge_matches_mo:
            stage = "needs_omc_run"
            stage_label = f"已生成 {active_version or 'model.mo'}，待运行本地 OpenModelica 仿真与判读"
            recommended = PipelineAction(
                key="omc-run",
                title="运行本地 OpenModelica 编译仿真与判读（omc-run）",
                cli_command=f'{cmd} omc-run "{pname}"',
                is_paid=False,
                cost_note="免费（本地 OpenModelica 仿真）",
                reason="当前 model.mo 尚未生成对应的最新 judge.json 仿真判读。",
            )
        else:
            a_stat = str(judge_summary.get("analysis_status") or "UNKNOWN")
            conc = str(judge_summary.get("task_conclusion") or "")
            is_task_done = (
                conc in ("完成", "平地运行完成")
                or (("完成" in conc or "通过" in conc) and "未完成" not in conc and "未通过" not in conc)
            )
            if a_stat == "PASS" and is_task_done:
                stage = "verified_pass"
                stage_label = f"仿真验证通过（{active_version or '当前版'} · {a_stat} · {conc}）"
                recommended = PipelineAction(
                    key="judge-overlay",
                    title="查看仿真结论与需求达标情况（judge-overlay）",
                    cli_command=f'{cmd} judge-overlay "{pname}"',
                    is_paid=False,
                    cost_note="免费（本地只读查看）",
                    reason="最新 model.mo 已完成仿真与判读，可查看需求验证状态或在工作台继续调参。",
                )
            else:
                stage = "verified_needs_review"
                stage_label = f"仿真已完成待诊断（{active_version or '当前版'} · {a_stat}{' · ' + conc if conc else ''}）"
                recommended = PipelineAction(
                    key="diagnose",
                    title="只读力学诊断（定位卡阶、打滑或几何硬瓶颈）（diagnose）",
                    cli_command=f'{cmd} diagnose "{pname}"',
                    is_paid=False,
                    cost_note="免费（本地只读诊断，零写入）",
                    reason="当前仿真未达可信完成，先只读诊断定位原因，再决定调参或进工作台改车。",
                )

    # G8+G13: Guard paid recommended steps when unresolved slots exist or budget is missing/exhausted
    if unresolved_slots and recommended.is_paid:
        first_slot = unresolved_slots[0].get("rel_path") or unresolved_slots[0].get("slot")
        recommended = PipelineAction(
            key="status",
            title="先核对未明回执槽位（已阻断付费调用）（status）",
            cli_command=f'{cmd} status "{pname}"',
            is_paid=False,
            cost_note="免费（只读核查）",
            reason=f"检测到未明回执槽位（{first_slot}），须先按人工核对步骤排查后再继续出站 API 调用。",
        )
    elif not budget_authorized and recommended.is_paid:
        if budget_missing:
            recommended = PipelineAction(
                key="authorize",
                title="先设置项目共享预算授权（默认 US$2.00 / 40 次 / 72h）（authorize）",
                cli_command=f'{cmd} authorize "{pname}"',
                is_paid=False,
                cost_note="免费（本地写入授权）",
                reason="下一步需要付费 API 调用，但本项目尚未设置 执行授权/共享预算.json。",
            )
        else:
            recommended = PipelineAction(
                key="status",
                title="查看预算阻塞详情（只读命令仍可用）（status）",
                cli_command=f'{cmd} status "{pname}"',
                is_paid=False,
                cost_note="免费（只读查看）",
                reason=str(budget_info.get("message") or "共享预算不可用，已阻止继续出站 API 调用。"),
            )

    has_design_source = (
        has_draft
        or (pdir / ".v14_design_baseline" / "design_draft.json").is_file()
        or (pdir / "derived_design.json").is_file()
        or (pdir / "确认设计.json").is_file()
    )

    # Build ordered Chinese menu actions (index 0 = recommended next step)
    menu_actions = _build_menu_actions(
        pname=pname,
        cmd=cmd,
        recommended=recommended,
        has_spec_form=has_spec_form,
        has_record=has_record,
        has_preview=has_preview,
        has_sysml=has_sysml,
        has_confirm=has_confirm,
        has_mo=has_mo,
        has_judge=has_judge,
        backend_hint=backend_hint,
        gen_tier=gen_tier,
        dirty_rewrite=dirty_rewrite,
        dirty_switch=dirty_switch,
        has_design_source=has_design_source,
        has_readback=rb_status is not None,
    )

    return ProjectPipelineState(
        project_name=pname,
        project_dir=str(pdir),
        exists=True,
        stage=stage,
        stage_label=stage_label,
        has_spec_form=has_spec_form,
        has_record=has_record,
        has_preview=has_preview,
        has_design_draft=has_draft,
        latest_readback_status=rb_status,
        latest_readback_issue_count=rb_issues,
        has_sysml=has_sysml,
        has_audit=has_audit,
        sysml_sha256=sysml_sha,
        backend_hint=backend_hint,
        has_mechanisms=has_mechanisms,
        generate_tier=gen_tier,
        review_guardrails_status=rg_status,
        review_guardrails_blocked=rg_blocked,
        has_confirm_receipt=has_confirm,
        confirm_matches_sysml=confirm_matches,
        has_modelica=has_mo,
        modelica_sha256=mo_sha,
        has_judge=has_judge,
        judge_matches_modelica=judge_matches_mo,
        judge_summary=judge_summary,
        versions=versions,
        active_version=active_version,
        dirty_unsynced=dirty_unsynced,
        dirty_requires_control_rewrite=dirty_rewrite,
        dirty_backend_switch_needed=dirty_switch,
        budget=budget_public,
        usage=usage,
        unresolved_slots=unresolved_slots,
        released_unsent_slots=released_unsent,
        recommended_next=recommended,
        menu_actions=menu_actions,
    )


def _build_menu_actions(
    *,
    pname: str,
    cmd: str,
    recommended: PipelineAction,
    has_spec_form: bool,
    has_record: bool,
    has_preview: bool,
    has_sysml: bool,
    has_confirm: bool,
    has_mo: bool,
    has_judge: bool,
    backend_hint: str | None,
    gen_tier: dict[str, Any],
    dirty_rewrite: bool,
    dirty_switch: bool,
    has_design_source: bool | None = None,
    has_readback: bool = False,
) -> list[PipelineAction]:
    """Assemble the complete Chinese numbered menu with recommended next step always at #1."""
    tier = gen_tier.get("tier") or "multibody_wheel_only"
    gen_default_paid = bool(gen_tier.get("default_paid", tier != "planar_free"))
    eff_design_src = has_sysml if has_design_source is None else bool(has_design_source)
    review_avail = has_sysml or eff_design_src or (has_record if has_design_source is None else False)
    correct_avail = has_preview and (
        True if has_design_source is None else (eff_design_src or has_sysml or has_readback)
    )
    studio_title = (
        "打开工作台看图与受控改数（studio · 建议确认前先看图）"
        if (has_sysml and not has_confirm)
        else "打开工作台看图与受控改数（studio）"
    )

    catalog: list[PipelineAction] = [
        PipelineAction(
            key="read",
            title="读取本地规格表与任务需求（read）",
            cli_command=f'{cmd} read "{pname}"',
            is_paid=False,
            cost_note="免费",
            available=has_spec_form,
        ),
        PipelineAction(
            key="preview",
            title="发给 AI 前本地打包与冲突体检（preview）",
            cli_command=f'{cmd} preview "{pname}"',
            is_paid=False,
            cost_note="免费",
            available=has_spec_form,
        ),
        PipelineAction(
            key="authorize",
            title="设置项目共享预算授权（默认 US$2.00 / 40 次 / 72h）（authorize）",
            cli_command=f'{cmd} authorize "{pname}"',
            is_paid=False,
            cost_note="免费",
            available=True,
        ),
        PipelineAction(
            key="design",
            title="让 AI 首次整车设计并自动出图（design）",
            cli_command=f'{cmd} design "{pname}" --live',
            is_paid=True,
            cost_note="收费（DeepSeek API）",
            available=has_preview,
        ),
        PipelineAction(
            key="build-sysml",
            title="由设计草案本地生成系统模型与四视图图纸（build-sysml）",
            cli_command=f'{cmd} build-sysml "{pname}"',
            is_paid=False,
            cost_note="免费",
            available=eff_design_src,
        ),
        PipelineAction(
            key="studio",
            title=studio_title,
            cli_command=f'{cmd} studio "{pname}"',
            is_paid=False,
            cost_note="免费",
            available=has_sysml,
        ),
        PipelineAction(
            key="review",
            title="审阅设计并做四项安全体检（review）",
            cli_command=f'{cmd} review "{pname}" --brief',
            is_paid=False,
            cost_note="免费",
            available=review_avail,
        ),
        PipelineAction(
            key="correct-design",
            title="让 AI 按意见修订设计（保留工作台修改与锁定值）（correct-design）",
            cli_command=f'{cmd} correct-design "{pname}" --issue "..."',
            is_paid=True,
            cost_note="收费（DeepSeek API）",
            available=correct_avail,
        ),
        PipelineAction(
            key="confirm",
            title="锁定确认当前方案，生成 v1 基线（confirm）",
            cli_command=f'{cmd} confirm "{pname}"',
            is_paid=False,
            cost_note="免费",
            available=has_sysml,
        ),
        PipelineAction(
            key="generate",
            title=(
                "生成平面车仿真代码（免费固定装配）（generate）"
                if tier == "planar_free"
                else (
                    "生成仿真代码（复用已有已过门禁控制）（generate）"
                    if not gen_default_paid
                    else (
                        "让 AI 按控制策略生成多体仿真代码（默认；可选免费通用）（generate）"
                        if tier == "multibody_wheel_only"
                        else "让 AI 按机构时序生成多体仿真代码（generate）"
                    )
                )
            ),
            cli_command=f'{cmd} generate "{pname}"',
            is_paid=gen_default_paid,
            cost_note="免费" if not gen_default_paid else "收费（DeepSeek API）",
            available=has_confirm,
            extra={"tier": tier},
        ),
    ]
    if tier == "multibody_wheel_only":
        catalog.append(
            PipelineAction(
                key="generate-free",
                title="使用免费通用控制生成纯轮子多体仿真代码（generate --free-generic-control）",
                cli_command=f'{cmd} generate "{pname}" --free-generic-control',
                is_paid=False,
                cost_note="免费（通用牵引控制，不调用 AI）",
                available=has_confirm,
                extra={"tier": tier, "free_generic_control": True},
            )
        )
    catalog.extend([
        PipelineAction(
            key="sync",
            title=(
                "同步结构改动并由 AI 重写控制，派生新版本（sync）"
                if (dirty_rewrite or dirty_switch)
                else "同步工作台改数（免费复用控制，派生新版本）（sync）"
            ),
            cli_command=(
                f'{cmd} sync "{pname}" --confirm-backend-switch --rewrite-control'
                if dirty_switch
                else (
                    f'{cmd} sync "{pname}" --rewrite-control'
                    if dirty_rewrite
                    else f'{cmd} sync "{pname}"'
                )
            ),
            is_paid=bool(dirty_rewrite or dirty_switch),
            cost_note="收费（DeepSeek API）" if (dirty_rewrite or dirty_switch) else "免费",
            available=bool(has_mo or dirty_rewrite or dirty_switch),
        ),
        PipelineAction(
            key="omc-run",
            title="运行本地 OpenModelica 编译仿真与判读（omc-run）",
            cli_command=f'{cmd} omc-run "{pname}"',
            is_paid=False,
            cost_note="免费（本地仿真）",
            available=has_mo,
        ),
        PipelineAction(
            key="judge-overlay",
            title="查看仿真结论与需求达标情况（judge-overlay）",
            cli_command=f'{cmd} judge-overlay "{pname}"',
            is_paid=False,
            cost_note="免费",
            available=has_sysml and has_judge,
        ),
        PipelineAction(
            key="diagnose",
            title="只读力学诊断（定位卡阶、打滑或几何硬瓶颈）（diagnose）",
            cli_command=f'{cmd} diagnose "{pname}"',
            is_paid=False,
            cost_note="免费（只读零写入）",
            available=has_judge,
        ),
        PipelineAction(
            key="follow-up",
            title="只读追问仿真轨迹细节（全程/上楼/下楼/机构等）（follow-up）",
            cli_command=f'{cmd} follow-up "{pname}" --topic 全程 --brief',
            is_paid=False,
            cost_note="免费（只读零写入）",
            available=has_judge,
        ),
        PipelineAction(
            key="reopen",
            title="只读复开历史版本并校验证据链（reopen）",
            cli_command=f'{cmd} reopen "{pname}"',
            is_paid=False,
            cost_note="免费（只读零写入）",
            available=has_judge,
        ),
        PipelineAction(
            key="improve-control",
            title="AI 有限轮控制自动调优（最多 3 轮 · 防退步）（improve-control）",
            cli_command=f'{cmd} improve-control "{pname}" --max-rounds 3',
            is_paid=True,
            cost_note="收费（DeepSeek API · 仅改控制区段，硬瓶颈 0 轮早停）",
            available=bool(has_mo and backend_hint == "V13MultiBody"),
        ),
        PipelineAction(
            key="readback-drill",
            title="本地轨迹防篡改演练（可逆）（readback-drill）",
            cli_command=f'{cmd} readback-drill "{pname}"',
            is_paid=False,
            cost_note="免费（本地可逆演练）",
            available=has_judge,
        ),
        PipelineAction(
            key="status",
            title="查看完整项目状态、版本与预算（status）",
            cli_command=f'{cmd} status "{pname}"',
            is_paid=False,
            cost_note="免费",
            available=True,
        ),
    ])

    ordered: list[PipelineAction] = [recommended]
    seen_keys = {recommended.key}
    # 审阅/确认前阶段：将「打开工作台看图」排在紧随推荐步的 #2 显眼位置，避免未看图直接跳过
    if has_sysml and not has_mo and "studio" not in seen_keys:
        studio_act = next((a for a in catalog if a.key == "studio"), None)
        if studio_act is not None:
            ordered.append(studio_act)
            seen_keys.add("studio")
    for act in catalog:
        if act.key not in seen_keys:
            ordered.append(act)
            seen_keys.add(act.key)
    return ordered


def format_project_status_text(state: ProjectPipelineState) -> str:
    """Format a clear Chinese status report for ``v14 status`` & ``v14 chat``."""
    lines: list[str] = [
        f"=== V14 项目状态：{state.project_name} ===",
        f"项目目录：{state.project_dir}",
        f"当前阶段：{state.stage_label}（{state.stage}）",
    ]
    if not state.exists:
        if state.recommended_next:
            lines.append(f"推荐下一步 [{state.recommended_next.cost_note}]：{state.recommended_next.cli_command}")
        return "\n".join(lines)

    if state.backend_hint:
        tier_label = state.generate_tier.get("label") or state.backend_hint
        lines.append(f"物理后端：{state.backend_hint} | 首次生成档位：{tier_label}")

    # Progress summary
    if state.confirm_matches_sysml:
        confirm_label = "已锁定"
    elif state.has_confirm_receipt and state.has_modelica and not state.dirty_unsynced:
        confirm_label = f"已派生({state.active_version or 'vN'})"
    elif state.has_confirm_receipt:
        confirm_label = "已变更待重审"
    else:
        confirm_label = "未确认"
    flags = [
        f"规格表={'有' if state.has_spec_form else '无'}",
        f"读表={'有' if state.has_record else '无'}",
        f"预览={'有' if state.has_preview else '无'}",
        f"SysML={'有' if state.has_sysml else '无'}",
        f"确认={confirm_label}",
        f"Modelica={'有' if state.has_modelica else '无'}",
        f"判读={'最新' if state.judge_matches_modelica else ('旧版' if state.has_judge else '无')}",
    ]
    lines.append("流程进度：" + " | ".join(flags))
    if state.latest_readback_status:
        lines.append(f"最新设计读回：{state.latest_readback_status}（缺项 {state.latest_readback_issue_count} 条）")
    if state.has_sysml:
        lines.append(f"审阅护栏：{state.review_guardrails_status}")

    # Version lineage list (Section 4 S2-A requirement)
    if state.versions:
        v_parts: list[str] = []
        for v in state.versions:
            mark = "*" if v["version_id"] == state.active_version else ""
            jtag = v["analysis_status"] or ("已生成mo" if v["has_modelica"] else "仅锁定SysML")
            v_parts.append(f"{v['version_id']}{mark}({v.get('backend') or '?'}, {jtag})")
        dirty_tag = " [工作台已改图，尚未 sync]" if state.dirty_unsynced else ""
        lines.append("版本列表：" + " -> ".join(v_parts) + dirty_tag)
    else:
        lines.append("版本列表：暂无（确认后将创建 versions/v1）")

    # Unified shared budget & 3-directory merged usage (G8 + G13)
    b = state.budget or {}
    u = state.usage or {}
    if b.get("budget_source") == "missing":
        lines.append(f"共享预算：未授权（运行 `{cli_cmd()} authorize \"{state.project_name}\"` 设置默认 US$2.00 / 40 次 / 72h 预算）")
    else:
        src_note = "（只读旧控制重写预算兜底）" if b.get("budget_source") == "legacy_control_fallback" else ""
        lines.append(
            f"共享预算{src_note}：状态={b.get('status')} | 编号={b.get('budget_id') or '-'} | "
            f"模型={b.get('model') or '-'} | 截止={b.get('stop_utc') or '-'}"
        )
        req_used = u.get("requests_used", 0)
        req_max = b.get("max_requests", "-")
        cost_used = u.get("estimated_cost_usd", "0")
        cost_max = b.get("max_cost_usd", "-")
        rep_cap = b.get("max_repairs_per_action", b.get("max_repairs", "-"))
        lines.append(
            f"合并用量（跨三目录）：请求 {req_used}/{req_max} | "
            f"设计纠错 {u.get('design_repairs_used', 0)}/{rep_cap} | "
            f"控制重写纠错 {u.get('control_rewrite_repairs_used', 0)}/{rep_cap} | "
            f"估算费用上界 US${cost_used} / US${cost_max}"
        )
        by_dir = u.get("by_directory")
        if isinstance(by_dir, dict):
            fd = by_dir.get("first_design") or {}
            fu = by_dir.get("followup") or {}
            cr = by_dir.get("control_rewrite") or {}
            lines.append(
                f"  目录明细：首次整车设计={fd.get('requests', 0)}次(US${fd.get('cost_usd', '0')}) | "
                f"后续-XX={fu.get('requests', 0)}次(US${fu.get('cost_usd', '0')}) | "
                f"控制重写/请求-XX={cr.get('requests', 0)}次(US${cr.get('cost_usd', '0')})"
            )

    if state.released_unsent_slots:
        rel_names = "、".join(s.get("rel_path") or s.get("name", "") for s in state.released_unsent_slots)
        lines.append(f"自动释放未外发槽位：已清理 {len(state.released_unsent_slots)} 条确认未外发记录（{rel_names}）。")

    if state.unresolved_slots:
        lines.append(format_unresolved_slots_block(state.unresolved_slots))

    if state.has_judge:
        js = state.judge_summary
        conc = js.get("task_conclusion") or "-"
        asc = f"{js['ascent_s']:.2f}s" if isinstance(js.get("ascent_s"), (int, float)) else "-"
        desc = f"{js['descent_s']:.2f}s" if isinstance(js.get("descent_s"), (int, float)) else "-"
        fresh = "（匹配当前 model.mo）" if state.judge_matches_modelica else "（对应旧版 model.mo，建议重跑 omc-run）"
        lines.append(f"仿真判读：{js.get('analysis_status')} · {conc} | 上楼={asc} | 下楼={desc} {fresh}")

    imp_rec_path = Path(state.project_dir) / "improve_control_receipt.json"
    if imp_rec_path.is_file():
        imp_rec = _safe_json(imp_rec_path)
        if isinstance(imp_rec, dict):
            lines.append(
                f"控制闭环：状态={imp_rec.get('status')} | 原因={imp_rec.get('stop_reason')} | "
                f"版本={imp_rec.get('baseline_version')} -> {imp_rec.get('best_version')} "
                f"(最佳轮 #{imp_rec.get('best_round', 0)}，共 {imp_rec.get('rounds_executed', 0)} 轮)"
            )

    if state.recommended_next is not None:
        rec = state.recommended_next
        tag = "收费 · 须显式确认" if rec.is_paid else "免费"
        lines.append(f"推荐下一步 [{tag}]：{rec.title}")
        lines.append(f"  命令：{rec.cli_command}")
        if rec.reason:
            lines.append(f"  说明：{rec.reason}")
    return "\n".join(lines)


__all__ = [
    "PRESET_TEMPLATES",
    "PipelineAction",
    "ProjectPipelineState",
    "format_project_status_text",
    "inspect_project_state",
    "list_projects",
]
