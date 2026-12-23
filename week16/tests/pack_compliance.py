"""Strongly-typed 9-stage DomainPack compliance test suite (reusable across M1b & M2 packs).

Strictly aligned with ``packs/protocol.py`` exact method signatures and return Dataclasses:
1. ``read_spec`` -> ``SpecReadResult``
2. ``preflight`` -> ``PreflightResult``
3. ``build_design_prompt`` -> ``DesignPromptResult``
4. ``derive_parameters`` -> ``DerivationResult``
5. ``build_sysml`` -> ``SysmlBuildResult``
6. ``build_eids`` -> ``EidsResult`` (+ ``eids_view.json`` 0 ERROR + tamper/stale check + SQLite 12-table / 3-view export)
7. ``confirm_design`` (auto-invoked for ``ConfirmablePack``) + ``assemble_modelica`` -> ``ModelicaAssembleResult`` (real disk SHA-256 untouched check)
8. ``judge`` -> ``JudgeResult``
9. ``diagnose`` -> ``DiagnoseResult`` (full-directory file snapshot read-only verification)

Plus hardened cross-cutting invariants:
- ``week14`` / ``week15`` write-refusal checks across all write methods;
- Dual-pack coexistence anti-crosstalk routing verification;
- Optional ``RenderablePack`` geometry hard-check gate.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
from typing import Any, Callable
import unittest

from mbse_core.eids import (
    EIDS_AUTHORITY,
    EIDS_SCHEMA_VERSION,
    STANDARD_TABLES,
    STANDARD_VIEWS,
    EidsView,
    check_eids_view,
    export_eids_sqlite,
)
from mbse_core.registry import DomainRegistry
from mbse_core.runtime.project_store import (
    PROJECT_MANIFEST_FILENAME,
    WEEK16_ROOT,
    ReadonlyLegacyPathError,
    assert_writable_project_dir,
    read_project_manifest,
    write_project_manifest,
)
from packs.protocol import (
    ConfirmResult,
    ConfirmablePack,
    DerivationResult,
    DesignPromptResult,
    DiagnoseResult,
    DomainPack,
    EidsResult,
    JudgeResult,
    ModelicaAssembleResult,
    PackDescriptor,
    PreflightResult,
    RenderViewsResult,
    RenderablePack,
    SpecReadResult,
    SysmlBuildResult,
)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _snapshot_directory(root: Path) -> dict[str, tuple[int, str]]:
    """Capture ``rel_posix_path -> (size_bytes, sha256)`` for every file under *root*."""
    snap: dict[str, tuple[int, str]] = {}
    base = Path(root).resolve()
    for fpath in sorted(base.rglob("*")):
        if not fpath.is_file():
            continue
        if "__pycache__" in fpath.parts:
            continue
        rel = fpath.relative_to(base).as_posix()
        data = fpath.read_bytes()
        snap[rel] = (len(data), hashlib.sha256(data).hexdigest())
    return snap


class _CompliancePeerPack:
    """Minimal synthetic peer pack used to verify dual-pack coexistence without crosstalk."""

    def __init__(self, domain_id: str) -> None:
        self._descriptor = PackDescriptor(
            domain_id=domain_id,
            display_name=f"隔离测试伴生包 ({domain_id})",
            pack_version="0.0.1",
            description="用于验证双包注册共存防串台的最小测试替身",
            supported_commands=("status",),
            status="experimental",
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

    def new_project(self, project_dir: Path, *, source: Path | None = None, need: str = "", **kwargs: Any) -> Path:
        safe = assert_writable_project_dir(project_dir)
        safe.mkdir(parents=True, exist_ok=True)
        write_project_manifest(safe, domain=self.domain_id, pack_version=self.pack_version, overwrite=True)
        return safe

    def dispatch_cli(self, command: str, argv: list[str], *, project_dir: Path | None = None) -> int:
        return 0

    def launch_chat(self, project_dir: Path | None = None, argv: list[str] | None = None) -> int:
        return 0

    def read_spec(self, project_dir: Path, **kwargs: Any) -> SpecReadResult:
        return SpecReadResult(status="ok", project_dir=project_dir)

    def preflight(self, project_dir: Path, **kwargs: Any) -> PreflightResult:
        return PreflightResult(status="PASS")

    def build_design_prompt(self, project_dir: Path, **kwargs: Any) -> DesignPromptResult:
        return DesignPromptResult(status="ok", project_dir=project_dir)

    def derive_parameters(self, project_dir: Path, **kwargs: Any) -> DerivationResult:
        return DerivationResult(status="ok")

    def build_sysml(self, project_dir: Path, **kwargs: Any) -> SysmlBuildResult:
        return SysmlBuildResult(status="ok", sysml_path=project_dir / "model.sysml", parse_mode="SLL", ir_kind="peer")

    def build_eids(self, project_dir: Path, **kwargs: Any) -> EidsResult:
        return EidsResult(status="PASS")

    def assemble_modelica(self, project_dir: Path, **kwargs: Any) -> ModelicaAssembleResult:
        return ModelicaAssembleResult(status="PASS")

    def judge(self, project_dir: Path, **kwargs: Any) -> JudgeResult:
        return JudgeResult(status="NOT_RUN")

    def diagnose(self, project_dir: Path, **kwargs: Any) -> DiagnoseResult:
        return DiagnoseResult(status="ok")


@dataclass
class PackComplianceScenario:
    """Domain-specific fixture bindings driving the generic 9-stage compliance suite."""

    pack: DomainPack
    project_name: str = "合规测试项目"
    new_project_kwargs: dict[str, Any] = field(default_factory=dict)
    read_spec_kwargs: dict[str, Any] = field(default_factory=dict)
    build_design_prompt_kwargs: dict[str, Any] = field(default_factory=dict)
    build_sysml_kwargs: dict[str, Any] = field(default_factory=dict)
    assemble_modelica_kwargs: dict[str, Any] = field(default_factory=dict)
    before_assemble_hook: Callable[[Path], None] | None = None
    # Optional existing post-simulation project directory to exercise real judge + diagnose
    judged_project_dir: Path | None = None
    expected_judge_status_unrun: str = "NOT_RUN"
    # Optional RenderablePack geometry hard-check verification
    check_render: bool = False


def run_pack_compliance_suite(
    tc: unittest.TestCase,
    scenario: PackComplianceScenario,
) -> dict[str, Any]:
    """Execute all strongly-typed protocol, identity, write-guard, coexistence, 9-stage, and eIDS assertions."""
    pack = scenario.pack

    # 0. Protocol & PackDescriptor compliance
    tc.assertIsInstance(pack, DomainPack)
    desc = pack.descriptor
    tc.assertIsInstance(desc, PackDescriptor)
    tc.assertTrue(bool(desc.domain_id.strip()))
    tc.assertTrue(bool(desc.display_name.strip()))
    tc.assertTrue(bool(desc.pack_version.strip()))
    tc.assertTrue(bool(desc.description.strip()))
    tc.assertGreater(len(desc.supported_commands), 0)
    tc.assertEqual(pack.domain_id, desc.domain_id)
    tc.assertEqual(pack.pack_version, desc.pack_version)

    results: dict[str, Any] = {"domain_id": pack.domain_id, "pack_version": pack.pack_version}

    # 0b. Read-only legacy week14 / week15 write-refusal checks across ALL write entrypoints
    for legacy_week in ("week14", "week15"):
        legacy_target = WEEK16_ROOT.parent / legacy_week / "projects" / f"__compliance_probe_{pack.domain_id}"
        with tc.assertRaises((ReadonlyLegacyPathError, PermissionError), msg=f"new_project must refuse {legacy_week}"):
            pack.new_project(legacy_target, **scenario.new_project_kwargs)
        with tc.assertRaises((ReadonlyLegacyPathError, PermissionError), msg=f"read_spec must refuse {legacy_week}"):
            pack.read_spec(legacy_target, **scenario.read_spec_kwargs)
        with tc.assertRaises((ReadonlyLegacyPathError, PermissionError), msg=f"build_design_prompt must refuse {legacy_week}"):
            pack.build_design_prompt(legacy_target, **scenario.build_design_prompt_kwargs)
        with tc.assertRaises((ReadonlyLegacyPathError, PermissionError), msg=f"build_sysml must refuse {legacy_week}"):
            pack.build_sysml(legacy_target, **scenario.build_sysml_kwargs)
        with tc.assertRaises((ReadonlyLegacyPathError, PermissionError), msg=f"assemble_modelica must refuse {legacy_week}"):
            pack.assemble_modelica(legacy_target, **scenario.assemble_modelica_kwargs)
        with tc.assertRaises((ReadonlyLegacyPathError, PermissionError), msg=f"build_eids(write_json=True) must refuse {legacy_week}"):
            pack.build_eids(legacy_target, write_json=True)
        with tc.assertRaises((ReadonlyLegacyPathError, PermissionError), msg=f"judge(recompute=True) must refuse {legacy_week}"):
            pack.judge(legacy_target, recompute=True)
        with tc.assertRaises((ReadonlyLegacyPathError, PermissionError), msg=f"diagnose(save=True) must refuse {legacy_week}"):
            pack.diagnose(legacy_target, save=True)
        if isinstance(pack, ConfirmablePack):
            with tc.assertRaises((ReadonlyLegacyPathError, PermissionError), msg=f"confirm_design must refuse {legacy_week}"):
                pack.confirm_design(legacy_target, actor="compliance")

    with tempfile.TemporaryDirectory(prefix=f"v15_compliance_{pack.domain_id}_") as td:
        root = Path(td)
        pdir = root / scenario.project_name

        # A. new_project writes project.json & DomainRegistry resolves it deterministically
        created = pack.new_project(pdir, **scenario.new_project_kwargs)
        tc.assertEqual(created.resolve(), pdir.resolve())
        tc.assertTrue((pdir / PROJECT_MANIFEST_FILENAME).is_file())
        manifest = read_project_manifest(pdir, allow_legacy_fallback=False)
        tc.assertFalse(manifest.inferred)
        tc.assertEqual(manifest.domain, pack.domain_id)
        tc.assertEqual(manifest.pack_version, pack.pack_version)

        # A2. Dual-pack coexistence anti-crosstalk routing verification
        peer_pack = _CompliancePeerPack(f"peer_of_{pack.domain_id}")
        peer_dir = peer_pack.new_project(root / "伴生隔离项目")
        reg = DomainRegistry()
        reg.register(pack)
        reg.register(peer_pack)
        resolved_pack, resolved_manifest = reg.resolve_for_project(pdir, allow_legacy_fallback=False)
        tc.assertIs(resolved_pack, pack)
        tc.assertEqual(resolved_manifest.domain, pack.domain_id)
        resolved_peer, resolved_peer_manifest = reg.resolve_for_project(peer_dir, allow_legacy_fallback=False)
        tc.assertIs(resolved_peer, peer_pack)
        tc.assertEqual(resolved_peer_manifest.domain, peer_pack.domain_id)

        # Stage 1: read_spec
        sr = pack.read_spec(pdir, **scenario.read_spec_kwargs)
        tc.assertIsInstance(sr, SpecReadResult)
        tc.assertEqual(sr.status, "ok")
        tc.assertEqual(sr.project_dir.resolve(), pdir.resolve())
        tc.assertGreater(sr.total_fields, 0)
        results["read_spec"] = sr.to_dict()

        # Stage 2 (pre-model): preflight
        pf0 = pack.preflight(pdir)
        tc.assertIsInstance(pf0, PreflightResult)
        tc.assertIn(pf0.status, ("PASS", "WARN", "BLOCKED", "ERROR"))
        tc.assertIsInstance(pf0.issues, tuple)
        tc.assertEqual(pf0.blocking_count, 0, f"Pre-model preflight blocked: {pf0.issues}")
        results["preflight_initial"] = pf0.to_dict()

        # Stage 3: build_design_prompt (0 API offline preview)
        dp = pack.build_design_prompt(pdir, **scenario.build_design_prompt_kwargs)
        tc.assertIsInstance(dp, DesignPromptResult)
        tc.assertEqual(dp.status, "ok", dp.message)
        tc.assertEqual(len(dp.request_sha256), 64)
        tc.assertTrue(bool(dp.model))
        results["build_design_prompt"] = dp.to_dict()

        # Stage 5: build_sysml
        sb = pack.build_sysml(pdir, **scenario.build_sysml_kwargs)
        tc.assertIsInstance(sb, SysmlBuildResult)
        tc.assertEqual(sb.status, "ok", sb.errors)
        tc.assertTrue(sb.sysml_path.is_file())
        tc.assertIn(sb.parse_mode, ("SLL", "LL-fallback"))
        tc.assertTrue(bool(sb.ir_kind))
        tc.assertTrue(bool(sb.package_name))
        results["build_sysml"] = sb.to_dict()

        # Stage 4: derive_parameters
        dr = pack.derive_parameters(pdir)
        tc.assertIsInstance(dr, DerivationResult)
        tc.assertEqual(dr.status, "ok", dr.warnings)
        tc.assertIsInstance(dr.derived_fields, dict)
        tc.assertGreater(len(dr.derived_fields), 0)
        tc.assertTrue(bool(dr.summary))
        results["derive_parameters"] = dr.to_dict()

        # Stage 6: build_eids + eids_view.json contract + tamper/stale detection + SQLite 12 tables / 3 SQL views export
        er = pack.build_eids(pdir)
        tc.assertIsInstance(er, EidsResult)
        tc.assertIn(er.status, ("PASS", "WARN"), er.summary)
        tc.assertEqual(er.error_count, 0, er.details)
        tc.assertIsNotNone(er.eids_json_path)
        assert er.eids_json_path is not None
        tc.assertTrue(er.eids_json_path.is_file())

        raw_eids = json.loads(er.eids_json_path.read_text(encoding="utf-8"))
        tc.assertEqual(raw_eids["schema_version"], EIDS_SCHEMA_VERSION)
        tc.assertEqual(raw_eids["authority"], EIDS_AUTHORITY)
        tc.assertEqual(raw_eids["domain"], pack.domain_id)
        tc.assertGreater(len(raw_eids["units"]), 0)
        tc.assertGreater(len(raw_eids["values"]), 0)

        eids_view = EidsView.from_dict(raw_eids)

        # Positive source_sha256 check against raw bytes on disk (CRLF-consistent)
        chk_sync = check_eids_view(
            eids_view,
            attach=False,
            expected_source_sha256=_sha256_file(pdir / "model.sysml"),
        )
        tc.assertEqual(chk_sync.error_count, 0, chk_sync.findings)
        tc.assertFalse(
            any(f.rule_id == "EIDS-01" and f.target == "meta.source_sha256" for f in chk_sync.findings),
            "eids_view meta.source_sha256 必须与磁盘 model.sysml 原始字节 SHA-256 严格一致！",
        )

        # eIDS tamper detection: tampered value_hash MUST trigger EIDS-01 ERROR
        tampered = EidsView.from_dict(raw_eids)
        tampered.values[0].value_hash = "0000000000000000"
        chk_tampered = check_eids_view(tampered, attach=False)
        tc.assertEqual(chk_tampered.status, "FAIL")
        tc.assertGreater(chk_tampered.error_count, 0)
        tc.assertTrue(any(f.rule_id == "EIDS-01" and f.severity == "ERROR" for f in chk_tampered.findings))

        # eIDS stale projection detection: mismatched expected_source_sha256 MUST trigger EIDS-01 ERROR
        chk_stale = check_eids_view(eids_view, attach=False, expected_source_sha256="f" * 64)
        tc.assertEqual(chk_stale.status, "FAIL")
        tc.assertTrue(any(f.rule_id == "EIDS-01" and f.target == "meta.source_sha256" for f in chk_stale.findings))

        db_out = root / f"{pack.domain_id}_compliance.sqlite"
        exp_rep = export_eids_sqlite(eids_view, db_out)
        tc.assertEqual(exp_rep.table_count, len(STANDARD_TABLES))
        tc.assertEqual(exp_rep.view_count, len(STANDARD_VIEWS))
        tc.assertTrue(exp_rep.foreign_keys_ok)
        tc.assertTrue(db_out.is_file())

        conn = sqlite3.connect(str(db_out))
        try:
            tables = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';")
            }
            views = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='view';")
            }
            tc.assertEqual(tables, set(STANDARD_TABLES))
            tc.assertEqual(views, set(STANDARD_VIEWS))
            dict_rows = conn.execute("SELECT unit_id, field_key, value_origin, value_hash FROM v_unit_dictionary;").fetchall()
            req_rows = conn.execute("SELECT req_id, margin, coverage_status FROM v_requirement_coverage;").fetchall()
            val_rows = conn.execute("SELECT rule_id, severity FROM v_validation_findings;").fetchall()
            tc.assertGreater(len(dict_rows), 0)
            tc.assertEqual(len(req_rows), len(eids_view.requirements))
            tc.assertEqual(sum(1 for _, sev in val_rows if sev == "ERROR"), 0)
        finally:
            conn.close()
        results["build_eids"] = er.to_dict()
        results["eids_sqlite"] = exp_rep.to_dict()

        # Optional RenderablePack geometry hard-check verification + readonly week15 out_dir refusal
        if isinstance(pack, RenderablePack):
            legacy_out = WEEK16_ROOT.parent / "week15" / "projects" / "__compliance_render_refuse"
            with tc.assertRaises((ReadonlyLegacyPathError, PermissionError), msg="render_views must refuse week15"):
                pack.render_views(pdir, out_dir=legacy_out)
            if scenario.check_render:
                render_out = root / f"{pack.domain_id}_render_out"
                rv = pack.render_views(pdir, out_dir=render_out)
                tc.assertIsInstance(rv, RenderViewsResult)
                tc.assertEqual(rv.status, "ok", rv.errors)
                tc.assertTrue(rv.all_views_passed)
                tc.assertGreater(len(rv.svg_paths), 0)
                tc.assertIsNotNone(rv.drawio_path)
                tc.assertIsNotNone(rv.preview_html_path)
                results["render_views"] = rv.to_dict()

        # Stage 7: Auto-confirm via ConfirmablePack (unless custom hook overrides), then assemble_modelica
        if scenario.before_assemble_hook is not None:
            scenario.before_assemble_hook(pdir)
        elif isinstance(pack, ConfirmablePack):
            conf = pack.confirm_design(pdir, actor="compliance_suite", note="auto_confirm")
            tc.assertIsInstance(conf, ConfirmResult)
            tc.assertEqual(conf.status, "CONFIRMED", conf.issues)
            tc.assertIsNotNone(conf.receipt_path)
            assert conf.receipt_path is not None
            tc.assertTrue(conf.receipt_path.is_file())
            tc.assertEqual(len(conf.sysml_sha256), 64)
            results["confirm_design"] = conf.to_dict()

        # Verify model.sysml real disk SHA-256 is untouched across assemble_modelica
        sysml_file = pdir / "model.sysml"
        sysml_sha_before = _sha256_file(sysml_file)
        ma = pack.assemble_modelica(pdir, **scenario.assemble_modelica_kwargs)
        sysml_sha_after = _sha256_file(sysml_file)
        tc.assertIsInstance(ma, ModelicaAssembleResult)
        tc.assertEqual(ma.status, "PASS", ma.issues)
        tc.assertIsNotNone(ma.modelica_path)
        assert ma.modelica_path is not None
        tc.assertTrue(ma.modelica_path.is_file())
        tc.assertTrue(bool(ma.backend))
        tc.assertTrue(ma.sysml_untouched)
        tc.assertEqual(sysml_sha_before, sysml_sha_after, "assemble_modelica 不得修改磁盘上的 model.sysml！")
        results["assemble_modelica"] = ma.to_dict()

        # Stage 2 (post-assemble): full preflight gate
        pf1 = pack.preflight(pdir)
        tc.assertIsInstance(pf1, PreflightResult)
        tc.assertEqual(pf1.status, "PASS", pf1.issues)
        tc.assertEqual(pf1.blocking_count, 0)
        results["preflight_post_assemble"] = pf1.to_dict()

        # Stage 8: judge (before simulation on fresh project)
        jr0 = pack.judge(pdir)
        tc.assertIsInstance(jr0, JudgeResult)
        tc.assertEqual(jr0.status, scenario.expected_judge_status_unrun)
        tc.assertIsInstance(jr0.metrics_by_key, dict)
        results["judge_unrun"] = jr0.to_dict()

        # Stages 8 & 9 on optional real judged project (strict whole-directory read-only snapshot!)
        if scenario.judged_project_dir is not None and (scenario.judged_project_dir / "judge.json").is_file():
            jr1 = pack.judge(scenario.judged_project_dir, recompute=False)
            tc.assertIsInstance(jr1, JudgeResult)
            tc.assertIn(jr1.status, ("PASS", "FAIL", "WARN"))
            tc.assertGreater(len(jr1.metrics_by_key), 0)
            results["judge_real"] = jr1.to_dict()

            dir_snap_before = _snapshot_directory(scenario.judged_project_dir)
            dg = pack.diagnose(scenario.judged_project_dir, save=False)
            dir_snap_after = _snapshot_directory(scenario.judged_project_dir)
            tc.assertIsInstance(dg, DiagnoseResult)
            tc.assertEqual(dg.status, "ok")
            tc.assertTrue(dg.read_only_verified)
            tc.assertEqual(
                dir_snap_before,
                dir_snap_after,
                "diagnose(save=False) 必须对目标项目目录 100% 只读无写入！",
            )
            tc.assertTrue(bool(dg.root_cause_code))
            tc.assertTrue(bool(dg.backend))
            results["diagnose_real"] = dg.to_dict()

    return results


__all__ = ["PackComplianceScenario", "run_pack_compliance_suite"]
