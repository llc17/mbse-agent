"""Stair-climber domain cartridge (Cartridge #1) implementing V15 ``DomainPack``,
``ConfirmablePack``, and ``RenderablePack``.

Design invariants:
- Thin outer adapter only: delegates all stair-climber lifecycle commands to the
  copied V14 implementation inside ``week16/`` (``v14.py``, ``v14_core/``, ``v14_sysml/``,
  ``v14_chat.py``, ``v14_diagram.py``) without duplicating or rewriting internal V14 logic.
- ``new_project()`` writes ``project.json`` (``domain="stair_climber"``) via
  ``mbse_core.runtime.project_store`` after creating the V14 project folder.
- All write-oriented methods guard entry with ``assert_writable_project_dir`` so read-only
  historical directories (``week14`` / ``week15``) can never be mutated.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

from mbse_core.runtime.project_store import (
    ProjectPathError,
    ReadonlyLegacyPathError,
    assert_writable_project_dir,
    write_project_manifest,
)
from mbse_core.sysml.parser import wait_for_warmup_if_running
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
    SpecReadResult,
    SysmlBuildResult,
)

STAIR_CLIMBER_COMMANDS: tuple[str, ...] = (
    "doctor",
    "status",
    "authorize",
    "new",
    "read",
    "preview",
    "design",
    "correct-design",
    "review",
    "inspect-design",
    "build-sysml",
    "studio",
    "diagram",
    "confirm",
    "generate",
    "assemble",
    "sync",
    "budget-status",
    "patch",
    "check-sources",
    "parse",
    "omc-run",
    "compile",
    "simulate",
    "readback",
    "judge",
    "judge-overlay",
    "diagnose",
    "follow-up",
    "reopen",
    "improve-control",
    "readback-drill",
    "eids-check",
    "export-eids-db",
    "chat",
)

STAIR_CLIMBER_COMMAND_SPECS: tuple[CommandSpec, ...] = (
    CommandSpec("status", readonly=True, description="查看项目当前状态"),
    CommandSpec(
        "authorize",
        readonly=False,
        value_flags=(
            "--model", "--fee", "--requests", "--repairs", "--single-input",
            "--max-output", "--timeout", "--hours", "--parse-limit",
            "--compile-limit", "--simulate-limit", "--parse-timeout",
            "--compile-timeout", "--simulate-timeout", "--proposal", "--approval-note",
        ),
        description="批准项目共享预算与执行窗口",
    ),
    CommandSpec("read", readonly=False, description="读取规格表并归档设计输入"),
    CommandSpec("preview", readonly=False, value_flags=("--record", "--model"), description="生成 0 API 离线预览包"),
    CommandSpec("design", readonly=False, value_flags=("--record", "--request", "--model"), description="执行设计生成"),
    CommandSpec("correct-design", readonly=False, value_flags=("--record", "--result", "--issue", "--feedback", "--model"), description="执行整车设计纠错"),
    CommandSpec("review", readonly=False, value_flags=("--record", "--result"), description="审阅设计草稿"),
    CommandSpec("inspect-design", readonly=True, value_flags=("--record", "--result", "--fixture"), description="只读检查设计草稿"),
    CommandSpec("build-sysml", readonly=False, value_flags=("--design", "--manifest", "--package-name"), description="从确认设计构建 model.sysml"),
    CommandSpec("studio", readonly=True, value_flags=("--host", "--port"), description="启动爬楼车 V14 Studio 工作台"),
    CommandSpec("diagram", readonly=False, value_flags=("--out", "--audit", "--layout", "--judge", "--manifest", "--package-name"), description="爬楼车四视图离线出图"),
    CommandSpec("confirm", readonly=False, value_flags=("--actor", "--note"), description="确认并锁存 model.sysml SHA-256"),
    CommandSpec("generate", readonly=False, value_flags=("--control-source", "--model-name", "--servo-gain-policy"), description="装配 Modelica 仿真模型"),
    CommandSpec("assemble", readonly=False, value_flags=("--control-source", "--model-name", "--servo-gain-policy"), description="generate 别名：装配 Modelica 仿真模型"),
    CommandSpec("sync", readonly=False, value_flags=("--control-source", "--model-name", "--servo-gain-policy"), description="同步更新 SysML 到 Modelica"),
    CommandSpec("budget-status", readonly=True, description="只读查看共享预算余量"),
    CommandSpec("patch", readonly=False, value_flags=("--set", "--doc", "--expected-sha256"), description="外科手术式修改 SysML 标量参数"),
    CommandSpec("check-sources", readonly=True, description="只读校验源码与哈希一致性"),
    CommandSpec("parse", readonly=False, value_flags=("--timeout",), description="执行 Modelica 语法解析"),
    CommandSpec("omc-run", readonly=False, value_flags=("--compile-timeout", "--sim-timeout"), description="执行 OMC 编译与仿真全流程"),
    CommandSpec("compile", readonly=False, value_flags=("--compile-timeout", "--timeout"), description="执行 OMC 单步编译"),
    CommandSpec("simulate", readonly=False, value_flags=("--sim-timeout", "--timeout"), description="执行 OMC 单步仿真"),
    CommandSpec("readback", readonly=False, value_flags=("--judge", "--version"), description="回写仿真判读结果"),
    CommandSpec("judge", readonly=True, value_flags=("--version",), write_trigger_flags=("--recompute",), description="查看或重算仿真轨迹判读"),
    CommandSpec("judge-overlay", readonly=True, value_flags=("--judge",), description="计算需求 @JudgeBinding 叠加状态"),
    CommandSpec("diagnose", readonly=True, value_flags=("--version",), write_trigger_flags=("--save",), description="只读定量物理根因诊断"),
    CommandSpec("follow-up", readonly=True, value_flags=("--topic", "--version"), description="只读追问仿真细节"),
    CommandSpec("reopen", readonly=True, value_flags=("--step", "--reason"), description="重开指定设计环节说明"),
    CommandSpec("improve-control", readonly=False, value_flags=("--max-rounds", "--model", "--compile-timeout", "--sim-timeout"), description="执行控制闭环迭代改进"),
    CommandSpec("readback-drill", readonly=False, value_flags=("--version",), description="执行回写演练"),
    CommandSpec("eids-check", readonly=False, readonly_trigger_flags=("--no-write",), description="轻量 eIDS 投影与体检"),
    CommandSpec("export-eids-db", readonly=False, value_flags=("--out",), description="导出 12 表 + 3 视图 SQLite"),
)


class StairClimberPack:
    """Cartridge #1: V14 stair-climbing robot thin adapter."""

    def __init__(self) -> None:
        self._descriptor = PackDescriptor(
            domain_id="stair_climber",
            display_name="爬楼小车（双路径平面/多体）",
            pack_version="1.0.0",
            description="基于 V14 成熟基线的爬楼小车 SysML v2 建模、四视图出图、Studio 工作台与 OpenModelica 仿真验证领域包。",
            supported_commands=STAIR_CLIMBER_COMMANDS,
            default_template="outputs/正式规格表/爬楼小车规格表-V2.xlsx",
            status="active",
            command_specs=STAIR_CLIMBER_COMMAND_SPECS,
            capabilities=PackCapabilities(
                studio_backend="v14_legacy",
                studio_views=("GeneralView", "InterconnectionView", "RequirementView", "GridView"),
                can_patch_scalars=True,
                can_edit_struct=True,
                can_simulate=True,
                has_grid=True,
                has_judge_overlay=True,
                has_eids=True,
            ),
        )

    @property
    def descriptor(self) -> PackDescriptor:
        return self._descriptor

    @property
    def domain_id(self) -> str:
        return self._descriptor.domain_id

    @property
    def pack_version(self) -> str:
        return self._descriptor.pack_version

    def new_project(
        self,
        project_dir: Path,
        *,
        source: Path | None = None,
        need: str = "",
        **kwargs: Any,
    ) -> Path:
        from v14_core import v14_project_base

        safe_dir = assert_writable_project_dir(project_dir)
        src_path = Path(source) if source is not None else v14_project_base.TEMPLATE_V2
        v14_project_base.new_project(safe_dir, src_path, need)
        write_project_manifest(
            safe_dir,
            domain=self.domain_id,
            pack_version=self.pack_version,
            metadata={
                "source_template": src_path.name,
                "legacy_cli": "v14",
            },
            overwrite=True,
        )
        return safe_dir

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
        if command == "diagram":
            import v14_diagram

            # Guard ALL --out <val> / --out=<val> occurrences against readonly week14/week15
            i = 0
            while i < len(argv):
                tok = argv[i]
                if tok == "--":
                    break
                candidate_out: str | None = None
                if tok in ("--out", "--ou", "-o"):
                    if i + 1 < len(argv):
                        candidate_out = argv[i + 1]
                        i += 2
                    else:
                        i += 1
                elif tok.startswith("--out=") or tok.startswith("--ou=") or tok.startswith("-o="):
                    candidate_out = tok.split("=", 1)[1]
                    i += 1
                else:
                    i += 1
                if candidate_out is not None and candidate_out.strip():
                    try:
                        assert_writable_project_dir(Path(candidate_out))
                    except (ProjectPathError, ReadonlyLegacyPathError) as exc:
                        print(f"错误：{exc}", file=sys.stderr)
                        return 1

            wait_for_warmup_if_running(announce=False)
            return int(v14_diagram.main(list(argv)))
        import v14

        return int(v14.main([command, *argv]))

    def launch_chat(
        self,
        project_dir: Path | None = None,
        argv: list[str] | None = None,
    ) -> int:
        import v14_chat

        if argv is not None:
            return int(v14_chat.main(list(argv)))
        if project_dir is not None:
            return int(v14_chat.main([str(project_dir)]))
        return int(v14_chat.main([]))

    # --- 9 strongly-typed DomainPack contract stages ---

    def read_spec(
        self,
        project_dir: Path,
        *,
        show_next: bool = False,
        show_notices: bool = False,
        **kwargs: Any,
    ) -> SpecReadResult:
        from v14_core import v14_project_base

        pdir = assert_writable_project_dir(project_dir)
        record_dir = v14_project_base.prepare_input(
            pdir,
            show_next=show_next,
            show_notices=show_notices,
        )
        input_json = record_dir / "设计输入.json"
        payload = json.loads(input_json.read_text(encoding="utf-8"))
        fields = payload.get("三页规格") or []
        filled = sum(1 for item in fields if item.get("filled"))
        warnings = tuple(
            f"{item.get('sheet', '')}·{item.get('field', '')}: {item['source_warning']}"
            for item in fields
            if item.get("source_warning")
        )
        return SpecReadResult(
            status="ok",
            project_dir=pdir.resolve(),
            record_dir=record_dir.resolve(),
            spec_path=(pdir / v14_project_base.FORM).resolve(),
            total_fields=len(fields),
            filled_fields=filled,
            warnings=warnings,
            raw={"input_json": str(input_json)},
        )

    def preflight(self, project_dir: Path, **kwargs: Any) -> PreflightResult:
        from v14_core import v14_project_base, v14_workflow
        from v14_core.spec_reader import read_spec as read_xlsx_spec
        from v14_sysml.extractor import extract_ir
        from v14_sysml.parser import SysMLSyntaxError, parse_sysml
        from v14_sysml.validator import validate_ir

        wait_for_warmup_if_running(announce=False)
        pdir = Path(project_dir)
        sysml_path = pdir / "model.sysml"
        mo_path = pdir / "model.mo"
        receipt_path = pdir / "confirm_receipt.json"

        if sysml_path.is_file() and mo_path.is_file() and receipt_path.is_file():
            chk = v14_workflow.check_v14_sources(pdir)
            issues = tuple(str(x) for x in (chk.get("issues") or []))
            ok = chk.get("status") == "PASS"
            return PreflightResult(
                status="PASS" if ok else "BLOCKED",
                issues=issues,
                blocking_count=0 if ok else max(len(issues), 1),
                warning_count=0,
                details={"mode": "check_v14_sources", "result": chk},
            )

        if sysml_path.is_file():
            try:
                parsed = parse_sysml(sysml_path.read_text(encoding="utf-8-sig"))
                ir = extract_ir(parsed)
                val = validate_ir(ir)
            except SysMLSyntaxError as exc:
                return PreflightResult(
                    status="ERROR",
                    issues=(str(exc),),
                    blocking_count=1,
                    details={"mode": "sysml_parse"},
                )
            errs = tuple(str(e) for e in val.errors)
            warns = tuple(str(w) for w in val.warnings)
            return PreflightResult(
                status="PASS" if not errs else "BLOCKED",
                issues=errs + warns,
                blocking_count=len(errs),
                warning_count=len(warns),
                details={"mode": "sysml_validate", "parse_mode": parsed.mode},
            )

        form_path = pdir / v14_project_base.FORM
        task_path = pdir / v14_project_base.TASK
        issues_list: list[str] = []
        if not form_path.is_file():
            issues_list.append(f"缺少规格表：{form_path.name}")
        if not task_path.is_file():
            issues_list.append(f"缺少任务需求：{task_path.name}")
        if issues_list:
            return PreflightResult(
                status="BLOCKED",
                issues=tuple(issues_list),
                blocking_count=len(issues_list),
                details={"mode": "spec_presence"},
            )
        fields = read_xlsx_spec(form_path, v14_project_base.TEMPLATE)
        warns_list = [
            f"{f.get('sheet', '')}·{f.get('field', '')}: {f['source_warning']}"
            for f in fields
            if f.get("source_warning")
        ]
        return PreflightResult(
            status="WARN" if warns_list else "PASS",
            issues=tuple(warns_list),
            blocking_count=0,
            warning_count=len(warns_list),
            details={"mode": "spec_check", "total_fields": len(fields)},
        )

    def build_design_prompt(
        self,
        project_dir: Path,
        *,
        record_digest: str | None = None,
        model: str | None = None,
        **kwargs: Any,
    ) -> DesignPromptResult:
        from v14_core import v13_project_cli, v14_project_base
        from v14_core.design_request import prepare_preview
        from v14_core.model_settings import MODEL

        pdir = assert_writable_project_dir(project_dir)
        if record_digest:
            record_dir = v14_project_base.saved_record(pdir, record_digest)
        else:
            record_dir = v14_project_base.prepare_input(
                pdir,
                show_next=False,
                show_notices=False,
            )
        rc = prepare_preview(
            record_dir,
            v14_project_base.TEMPLATE,
            v14_project_base.FORM,
            model=model,
        )
        if rc == 0:
            preview_dir, req_sha = v13_project_cli.resolve_preview_id(record_dir, None)
            return DesignPromptResult(
                status="ok",
                project_dir=pdir.resolve(),
                preview_dir=preview_dir.resolve(),
                request_sha256=req_sha,
                model=model or MODEL,
                message="离线预览打包完成（0 API 调用）。",
                details={"record_dir": str(record_dir)},
            )
        return DesignPromptResult(
            status="conflict" if rc == 2 else "error",
            project_dir=pdir.resolve(),
            model=model or MODEL,
            message="锁定值存在冲突或输入校验未通过。" if rc == 2 else f"预览准备失败（rc={rc}）。",
            details={"return_code": rc, "record_dir": str(record_dir)},
        )

    def derive_parameters(self, project_dir: Path, **kwargs: Any) -> DerivationResult:
        from v14_sysml.extractor import extract_ir
        from v14_sysml.parser import parse_sysml
        from v14_sysml.sync_engine import ir_to_derived_design

        wait_for_warmup_if_running(announce=False)
        pdir = Path(project_dir)
        sysml_path = pdir / "model.sysml"
        if not sysml_path.is_file():
            return DerivationResult(
                status="error",
                derived_fields={},
                warnings=(f"未找到 {sysml_path}",),
                summary="缺少 model.sysml，无法派生参数。",
            )
        parsed = parse_sysml(sysml_path.read_text(encoding="utf-8-sig"))
        ir = extract_ir(parsed)
        audit_path = pdir / "spec_audit.json"
        audit_dict = (
            json.loads(audit_path.read_text(encoding="utf-8-sig"))
            if audit_path.is_file()
            else None
        )
        derived = ir_to_derived_design(ir, audit_dict)
        in_model = derived.get("入模数值参数") or {}
        derived_fields: dict[str, Any] = {
            "package_name": ir.package_name,
            "backend_hint": ir.backend_hint,
            "attr_path_count": len(ir.all_attr_paths()),
            "入模数值参数": in_model,
        }
        return DerivationResult(
            status="ok",
            derived_fields=derived_fields,
            warnings=(),
            summary=f"由 {ir.package_name}（{ir.backend_hint}）派生入模数值参数（{len(ir.all_attr_paths())} 条属性路径）。",
        )

    def build_sysml(
        self,
        project_dir: Path,
        *,
        design_path: Path | None = None,
        manifest_path: Path | None = None,
        package_name: str | None = None,
        render: bool = False,
        **kwargs: Any,
    ) -> SysmlBuildResult:
        from v14_sysml.builder import build_from_design
        from v14_sysml.parser import parse_sysml

        wait_for_warmup_if_running(announce=False)
        pdir = assert_writable_project_dir(project_dir)
        pdir.mkdir(parents=True, exist_ok=True)
        dpath = Path(design_path) if design_path is not None else (pdir / "确认设计.json")
        if not dpath.is_file():
            return SysmlBuildResult(
                status="error",
                sysml_path=pdir / "model.sysml",
                parse_mode="NOT_PARSED",
                ir_kind="stair_climber_v14",
                errors=(f"未找到设计 JSON：{dpath}",),
            )
        mpath = Path(manifest_path) if manifest_path is not None else (pdir / "manifest.json")
        design_data = json.loads(dpath.read_text(encoding="utf-8-sig"))
        manifest_data = (
            json.loads(mpath.read_text(encoding="utf-8-sig"))
            if mpath.is_file()
            else None
        )
        res = build_from_design(design_data, manifest_data, package_name=package_name)
        if res.status != "ok" or res.ir is None or res.sysml_text is None:
            errs = tuple(
                [*(str(x) for x in res.confirmation_reasons)]
                + [str(e) for e in (res.validation.errors if res.validation else [])]
            )
            return SysmlBuildResult(
                status="error",
                sysml_path=pdir / "model.sysml",
                parse_mode="NOT_PARSED",
                ir_kind="stair_climber_v14",
                errors=errs,
            )

        sysml_out = pdir / "model.sysml"
        audit_out = pdir / "spec_audit.json" if res.audit is not None else None
        layout_report: dict[str, Any] | None = None
        if render:
            import v14_diagram

            layout_report = v14_diagram.render_diagram_artifacts(
                res.ir,
                res.sysml_text,
                pdir,
                audit=res.audit,
                write_model_files=True,
            )
        else:
            sysml_out.write_text(res.sysml_text, encoding="utf-8")
            if res.audit is not None and audit_out is not None:
                audit_out.write_text(
                    json.dumps(res.audit.to_dict(), ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )

        parsed = parse_sysml(sysml_out.read_text(encoding="utf-8-sig"))
        status = "ok"
        if layout_report is not None and not layout_report.get("all_views_passed", True):
            status = "geometry_failed"
        return SysmlBuildResult(
            status=status,
            sysml_path=sysml_out.resolve(),
            parse_mode=parsed.mode,
            ir_kind="stair_climber_v14",
            package_name=res.ir.package_name,
            audit_path=audit_out.resolve() if audit_out and audit_out.is_file() else None,
            rendered=render,
            errors=(),
            details={
                "backend_hint": res.ir.backend_hint,
                "layout_report": layout_report,
            },
        )

    def build_eids(
        self,
        project_dir: Path,
        *,
        write_json: bool = True,
        out_json: Path | None = None,
        **kwargs: Any,
    ) -> EidsResult:
        from packs.stair_climber.eids_adapter import build_stair_climber_eids

        res, _view = build_stair_climber_eids(
            project_dir,
            write_json=write_json,
            out_json=out_json,
        )
        return res

    def confirm_design(
        self,
        project_dir: Path,
        *,
        actor: str = "user",
        note: str = "",
        **kwargs: Any,
    ) -> ConfirmResult:
        """Thin adapter implementing ``ConfirmablePack`` via ``v14_workflow.confirm_v14_project``."""
        from v14_core.v14_workflow import confirm_v14_project

        wait_for_warmup_if_running(announce=False)
        pdir = assert_writable_project_dir(project_dir)
        res = confirm_v14_project(pdir, actor=actor, note=note)
        status = str(res.get("status") or "FAIL")
        receipt_path = pdir / "confirm_receipt.json"
        issues = tuple(str(x) for x in (res.get("issues") or []))
        return ConfirmResult(
            status="CONFIRMED" if status == "CONFIRMED" else "FAIL",
            project_dir=pdir.resolve(),
            receipt_path=receipt_path.resolve() if receipt_path.is_file() else None,
            sysml_sha256=str(res.get("sysml_sha256") or ""),
            actor=str(res.get("actor") or actor),
            issues=issues,
            details=res,
        )

    def render_views(
        self,
        project_dir: Path,
        *,
        out_dir: Path | None = None,
        layout_overrides_path: Path | None = None,
        judge_path: Path | None = None,
        **kwargs: Any,
    ) -> RenderViewsResult:
        """Thin adapter implementing ``RenderablePack`` via ``v14_diagram.render_diagram_artifacts``."""
        import v14_diagram
        from v14_sysml.builder import SpecAudit
        from v14_sysml.extractor import extract_ir
        from v14_sysml.parser import parse_sysml

        wait_for_warmup_if_running(announce=False)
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

        sysml_text = sysml_path.read_text(encoding="utf-8-sig")
        parsed = parse_sysml(sysml_text)
        ir = extract_ir(parsed)
        audit_path = pdir / "spec_audit.json"
        audit = (
            SpecAudit(**json.loads(audit_path.read_text(encoding="utf-8-sig")))
            if audit_path.is_file()
            else None
        )
        eff_layout = (
            Path(layout_overrides_path)
            if layout_overrides_path is not None
            else (pdir / "layout.json" if (pdir / "layout.json").is_file() else None)
        )
        eff_judge = (
            Path(judge_path)
            if judge_path is not None
            else (pdir / "judge.json" if (pdir / "judge.json").is_file() else None)
        )

        report = v14_diagram.render_diagram_artifacts(
            ir,
            sysml_text,
            target_out,
            audit=audit,
            layout_overrides_path=eff_layout,
            judge_path=eff_judge,
            write_model_files=False,
        )
        views_dir = target_out / "views"
        svg_paths = {
            vname: (views_dir / f"{vname}.svg").resolve()
            for vname in report.get("views", {})
            if (views_dir / f"{vname}.svg").is_file()
        }
        all_ok = bool(report.get("all_views_passed", False))
        return RenderViewsResult(
            status="ok" if all_ok else "geometry_failed",
            out_dir=target_out,
            views=tuple(report.get("views", {}).keys()),
            all_views_passed=all_ok,
            svg_paths=svg_paths,
            drawio_path=(target_out / "diagram.drawio").resolve() if (target_out / "diagram.drawio").is_file() else None,
            preview_html_path=(target_out / "preview.html").resolve() if (target_out / "preview.html").is_file() else None,
            layout_report_path=(target_out / "layout_report.json").resolve() if (target_out / "layout_report.json").is_file() else None,
            errors=(),
            details={"layout_report": report},
        )

    def assemble_modelica(self, project_dir: Path, **kwargs: Any) -> ModelicaAssembleResult:
        from v14_core.v14_workflow import generate_v14_modelica

        wait_for_warmup_if_running(announce=False)
        pdir = assert_writable_project_dir(project_dir)
        res = generate_v14_modelica(pdir, **kwargs)
        raw_status = str(res.get("status") or "FAIL")
        sync_status = str(res.get("sync_status") or "")
        if raw_status == "PASS":
            status = "PASS"
        elif sync_status == "control_rewrite_confirmation_required":
            status = "CONFIRMATION_REQUIRED"
        elif sync_status in (
            "budget_authorization_required",
            "budget_binding_mismatch",
            "budget_exhausted",
            "unresolved_slots_blocked",
        ):
            status = "BUDGET_BLOCKED"
        else:
            status = "FAIL"
        issues = tuple(str(x) for x in (res.get("issues") or []))
        mo_path = pdir / "model.mo"
        man_path = pdir / "manifest.json"
        return ModelicaAssembleResult(
            status=status,
            modelica_path=mo_path.resolve() if mo_path.is_file() else None,
            manifest_path=man_path.resolve() if man_path.is_file() else None,
            backend=str(res.get("backend") or ""),
            version_id=str(res.get("version_id") or ""),
            sysml_untouched=bool(res.get("sysml_untouched", True)),
            issues=issues,
            details=res,
        )

    def judge(
        self,
        project_dir: Path,
        *,
        recompute: bool = False,
        **kwargs: Any,
    ) -> JudgeResult:
        from v14_core.v14_workflow import run_v14_judge

        pdir = assert_writable_project_dir(project_dir) if recompute else Path(project_dir)
        judge_path = pdir / "judge.json"
        if not recompute and not judge_path.is_file():
            return JudgeResult(
                status="NOT_RUN",
                metrics_by_key={},
                task_conclusion="",
                judge_json_path=None,
                credibility_status="",
                details={"message": "项目尚未产生 judge.json。"},
            )
        res = run_v14_judge(pdir, recompute=recompute)
        analysis_status = str(res.get("analysis_status") or "ERROR")
        task_conclusion = str((res.get("task") or {}).get("conclusion") or "")
        cred_status = str((res.get("credibility") or {}).get("status") or "")
        events = res.get("events") or {}
        metrics: dict[str, Any] = {}
        ascent_t = ((events.get("ascent") or {}).get("exit_geometry") or {}).get("time_s")
        descent_t = ((events.get("descent") or {}).get("whole_vehicle_exit") or {}).get("time_s")
        if ascent_t is not None:
            metrics["ascent_time_s"] = ascent_t
        if descent_t is not None:
            metrics["descent_time_s"] = descent_t
        energy_res = ((res.get("credibility") or {}).get("integrated_energy_residual_ratio") or {}).get("value")
        if energy_res is not None:
            metrics["integrated_energy_residual_ratio"] = energy_res
        return JudgeResult(
            status=analysis_status,
            metrics_by_key=metrics,
            task_conclusion=task_conclusion,
            judge_json_path=judge_path.resolve() if judge_path.is_file() else None,
            credibility_status=cred_status,
            details=res,
        )

    @staticmethod
    def _extract_diagnose_root_cause(res: dict[str, Any]) -> str:
        diag_block = res.get("diagnosis")
        if isinstance(diag_block, dict) and diag_block.get("root_cause_code"):
            return str(diag_block["root_cause_code"])
        # V13MultiBody diagnostics schema
        if (
            res.get("task_completed") is True
            and str(res.get("analysis_status") or "") == "PASS"
            and str(res.get("credibility_status") or "") == "通过"
        ):
            return "PASS_COMPLETE"
        hb = res.get("hard_bottleneck_assessment")
        if isinstance(hb, dict):
            indicators = hb.get("indicators")
            if isinstance(indicators, list):
                for ind in indicators:
                    if isinstance(ind, dict) and ind.get("code"):
                        return str(ind["code"]).upper()
        if str(res.get("credibility_status") or "") not in ("", "通过"):
            return "CREDIBILITY_NOT_PASS"
        if res.get("time_window_truncated"):
            return "TIME_WINDOW_TRUNCATED"
        return "TASK_INCOMPLETE"

    def diagnose(
        self,
        project_dir: Path,
        *,
        version: str | None = None,
        best: bool = False,
        save: bool = False,
        **kwargs: Any,
    ) -> DiagnoseResult:
        from v14_core.v14_post_sim import run_v14_diagnose

        pdir = assert_writable_project_dir(project_dir) if save else Path(project_dir)
        res = run_v14_diagnose(pdir, version=version, best=best, save=save)
        ev = res.get("evidence_path")
        return DiagnoseResult(
            status="ok",
            root_cause_code=self._extract_diagnose_root_cause(res),
            backend=str(res.get("backend") or ""),
            read_only_verified=bool(res.get("read_only_verified", True)),
            brief_text=str(res.get("brief_text") or ""),
            evidence_path=Path(ev) if ev else None,
            details={k: v for k, v in res.items() if k != "brief_text"},
        )


__all__ = [
    "STAIR_CLIMBER_COMMANDS",
    "STAIR_CLIMBER_COMMAND_SPECS",
    "StairClimberPack",
]
