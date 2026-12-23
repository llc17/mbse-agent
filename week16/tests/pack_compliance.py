"""Strongly-typed 9-stage DomainPack compliance test suite (reusable across M1b & M2 packs).

Strictly aligned with ``packs/protocol.py`` exact method signatures and return Dataclasses:
1. ``read_spec`` -> ``SpecReadResult``
2. ``preflight`` -> ``PreflightResult``
3. ``build_design_prompt`` -> ``DesignPromptResult``
4. ``derive_parameters`` -> ``DerivationResult``
5. ``build_sysml`` -> ``SysmlBuildResult``
6. ``build_eids`` -> ``EidsResult`` (+ ``eids_view.json`` 0 ERROR + SQLite 12-table / 3-view export check)
7. ``assemble_modelica`` -> ``ModelicaAssembleResult``
8. ``judge`` -> ``JudgeResult``
9. ``diagnose`` -> ``DiagnoseResult``
"""

from __future__ import annotations

from dataclasses import dataclass, field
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
    export_eids_sqlite,
)
from mbse_core.registry import DomainRegistry
from mbse_core.runtime.project_store import (
    PROJECT_MANIFEST_FILENAME,
    read_project_manifest,
)
from packs.protocol import (
    DerivationResult,
    DesignPromptResult,
    DiagnoseResult,
    DomainPack,
    EidsResult,
    JudgeResult,
    ModelicaAssembleResult,
    PackDescriptor,
    PreflightResult,
    SpecReadResult,
    SysmlBuildResult,
)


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


def run_pack_compliance_suite(
    tc: unittest.TestCase,
    scenario: PackComplianceScenario,
) -> dict[str, Any]:
    """Execute all strongly-typed protocol, identity, 9-stage, and eIDS compliance assertions."""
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

        reg = DomainRegistry()
        reg.register(pack)
        resolved_pack, resolved_manifest = reg.resolve_for_project(pdir, allow_legacy_fallback=False)
        tc.assertIs(resolved_pack, pack)
        tc.assertEqual(resolved_manifest.domain, pack.domain_id)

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

        # Stage 6: build_eids + eids_view.json contract + SQLite 12 tables / 3 SQL views export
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
            req_rows = conn.execute("SELECT req_id, coverage_status FROM v_requirement_coverage;").fetchall()
            val_rows = conn.execute("SELECT rule_id, severity FROM v_validation_findings;").fetchall()
            tc.assertGreater(len(dict_rows), 0)
            tc.assertEqual(len(req_rows), len(eids_view.requirements))
            tc.assertEqual(sum(1 for _, sev in val_rows if sev == "ERROR"), 0)
        finally:
            conn.close()
        results["build_eids"] = er.to_dict()
        results["eids_sqlite"] = exp_rep.to_dict()

        # Stage 7: assemble_modelica
        if scenario.before_assemble_hook is not None:
            scenario.before_assemble_hook(pdir)
        ma = pack.assemble_modelica(pdir, **scenario.assemble_modelica_kwargs)
        tc.assertIsInstance(ma, ModelicaAssembleResult)
        tc.assertEqual(ma.status, "PASS", ma.issues)
        tc.assertIsNotNone(ma.modelica_path)
        assert ma.modelica_path is not None
        tc.assertTrue(ma.modelica_path.is_file())
        tc.assertTrue(bool(ma.backend))
        tc.assertTrue(ma.sysml_untouched)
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

        # Stages 8 & 9 on optional real judged project (read-only!)
        if scenario.judged_project_dir is not None and (scenario.judged_project_dir / "judge.json").is_file():
            jr1 = pack.judge(scenario.judged_project_dir, recompute=False)
            tc.assertIsInstance(jr1, JudgeResult)
            tc.assertIn(jr1.status, ("PASS", "FAIL", "WARN"))
            tc.assertGreater(len(jr1.metrics_by_key), 0)
            results["judge_real"] = jr1.to_dict()

            dg = pack.diagnose(scenario.judged_project_dir, save=False)
            tc.assertIsInstance(dg, DiagnoseResult)
            tc.assertEqual(dg.status, "ok")
            tc.assertTrue(dg.read_only_verified)
            tc.assertTrue(bool(dg.root_cause_code))
            tc.assertTrue(bool(dg.backend))
            results["diagnose_real"] = dg.to_dict()

    return results


__all__ = ["PackComplianceScenario", "run_pack_compliance_suite"]
