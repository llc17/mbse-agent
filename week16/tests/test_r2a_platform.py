"""R2a Offline Unit Tests: Domain-agnostic OMC runner, shared budget governance,
protocol sub-contracts, generic Judge evaluator, eIDS policies & strict SQLite FKs,
ELK container ports & 7 hard checks + advisories, SVG zero-clipping, Draw.io/HTML fixes,
complete generic views (BDD/IBD/Req/Grid), and ``v15 diagram`` end-to-end routing.

100% offline, 0 API cost, all outputs isolated inside ``tempfile.TemporaryDirectory``.
"""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
import xml.etree.ElementTree as ET

WEEK16_DIR = Path(__file__).resolve().parent.parent
if str(WEEK16_DIR) not in sys.path:
    sys.path.insert(0, str(WEEK16_DIR))

import v15  # noqa: E402
from mbse_core.eids import (  # noqa: E402
    EidsFlow,
    EidsInterface,
    EidsItem,
    EidsPort,
    EidsProjectionPolicy,
    EidsUnit,
    EidsValidationFinding,
    EidsValue,
    EidsView,
    FieldCatalogEntry,
    ScenarioJudgeInput,
    check_eids_view,
    compute_constraint_margin,
    compute_value_hash,
    evaluate_requirements,
    export_eids_sqlite,
    extract_metric_path,
    load_judge_input,
    project_generic_ir_to_eids,
    safe_eval_constraint,
)
from mbse_core.registry import DomainRegistry  # noqa: E402
from mbse_core.runtime.project_store import write_project_manifest  # noqa: E402
from mbse_core.render import (  # noqa: E402
    AbsEdge,
    AbsEdgeLabel,
    AbsEdgeSection,
    AbsNode,
    AbsPort,
    LayoutEngineError,
    PortSpec,
    PositionedView,
    ViewEdge,
    ViewGraph,
    ViewNode,
    build_layout_report,
    check_view_geometry,
    export_drawio,
    find_node_executable,
    layout_view_graphs,
    layout_views,
    load_layout_config,
    load_typography,
    render_html_preview,
    render_view_svg,
    run_elk_batch,
    size_view_edge,
    size_view_node,
    verify_svg_bounds,
)
from mbse_core.runtime import (  # noqa: E402
    BudgetBlockedError,
    BudgetPolicy,
    OMC_WORK_ROOT,
    OmcPathError,
    OmcRunnerError,
    OmcScenarioSpec,
    ReadonlyLegacyPathError,
    assert_ascii_work_dir,
    claim_slot,
    compile_modelica_once,
    compute_cost_usd,
    finalize_slot,
    find_omc_executable,
    inspect_budget,
    load_budget_policy,
    record_slot_transport_error,
    release_confirmed_unsent_slot,
    run_override_batch,
    write_budget_policy,
)
from mbse_core.sysml import (  # noqa: E402
    RequirementNode,
    build_generic_grid_view,
    build_generic_views,
    extract_generic_ir,
    warmup_parser,
)
from packs.bootstrap import create_default_registry  # noqa: E402
from packs.protocol import (  # noqa: E402
    ConfirmResult,
    ConfirmablePack,
    DerivationResult,
    DesignPromptResult,
    DiagnoseResult,
    EidsPolicyAwarePack,
    EidsResult,
    JudgeResult,
    ModelicaAssembleResult,
    PackCapabilities,
    PackDescriptor,
    PreflightResult,
    RenderViewsResult,
    RenderablePack,
    SimulatablePack,
    SpecReadResult,
    SysmlBuildResult,
)
from packs.stair_climber.pack import StairClimberPack  # noqa: E402
from tests.pack_compliance import PackComplianceScenario, run_pack_compliance_suite  # noqa: E402

SAMPLE_UAV_FULL = WEEK16_DIR / "m0_probe" / "sample_uav_full.sysml"
SAMPLE_UAV_3X = WEEK16_DIR / "m0_probe" / "sample_uav_full_3x_stress.sysml"
GOLDEN_ASYM2 = WEEK16_DIR / "tests" / "fixtures" / "golden_designs" / "asym2_planar"
TEMPLATE_XLSX = WEEK16_DIR / "outputs" / "正式规格表" / "爬楼小车规格表-V2.xlsx"


class TestR2aOmcRunner(unittest.TestCase):
    def test_01_find_omc_priority_and_ascii_work_dir_guards(self) -> None:
        with tempfile.TemporaryDirectory(prefix="r2a_omc_find_") as td:
            root = Path(td)
            fake_explicit = root / "explicit_omc.exe"
            fake_env = root / "env_omc.exe"
            fake_path = root / "path_omc.exe"
            for p in (fake_explicit, fake_env, fake_path):
                p.write_bytes(b"stub")

            # Priority: explicit > OMC_PATH > PATH
            with mock.patch.dict(os.environ, {"OMC_PATH": str(fake_env)}, clear=False):
                with mock.patch("shutil.which", return_value=str(fake_path)):
                    self.assertEqual(find_omc_executable(explicit=fake_explicit), fake_explicit.resolve())
                    self.assertEqual(find_omc_executable(), fake_env.resolve())

            with mock.patch.dict(os.environ, {"OMC_PATH": ""}, clear=False):
                with mock.patch("shutil.which", return_value=str(fake_path)):
                    self.assertEqual(find_omc_executable(), fake_path.resolve())

            # Missing explicit path raises OmcRunnerError
            with self.assertRaises(OmcRunnerError):
                find_omc_executable(explicit=root / "missing_omc.exe")

            # ASCII work dir enforcement + week14/week15 readonly rejection
            ok_dir = assert_ascii_work_dir(root / "ascii_work")
            self.assertTrue(str(ok_dir).isascii())
            with self.assertRaises(OmcPathError):
                assert_ascii_work_dir(root / "中文工作目录")
            with self.assertRaises(ReadonlyLegacyPathError):
                assert_ascii_work_dir(WEEK16_DIR.parent / "week15" / "omc_work")
            self.assertTrue(str(OMC_WORK_ROOT.resolve()).isascii())
            self.assertEqual(OMC_WORK_ROOT.resolve(), (WEEK16_DIR / "results" / "omc-work").resolve())

    def test_02_compile_once_and_override_batch_offline_contracts(self) -> None:
        with tempfile.TemporaryDirectory(prefix="r2a_omc_run_") as td:
            root = Path(td)
            work = root / "work"
            work.mkdir()
            fake_omc = root / "fake_omc.exe"
            fake_omc.write_bytes(b"stub")
            mo_src = root / "TestModel.mo"
            mo_src.write_text("model TestModel Real x; equation der(x)=-x; end TestModel;\n", encoding="utf-8")

            # Seed stale exe to prove clean_stale removes it before compiling
            stale_exe = work / "TestModel.exe"
            stale_exe.write_bytes(b"stale")

            def _mock_compile_ok(cmd, cwd, **kwargs):
                self.assertEqual(kwargs.get("encoding"), "utf-8")
                self.assertEqual(kwargs.get("errors"), "replace")
                # Stale exe must already be deleted before omc runs
                self.assertFalse((Path(cwd) / "TestModel.exe").exists())
                (Path(cwd) / "TestModel.exe").write_bytes(b"fresh_exe")
                return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

            with mock.patch("subprocess.run", side_effect=_mock_compile_ok):
                cres = compile_modelica_once(mo_src, "TestModel", work, omc_exe=fake_omc)
            self.assertTrue(cres.ok)
            self.assertEqual(cres.status, "ok")
            self.assertIsNotNone(cres.exe_path)
            self.assertTrue((work / "build_TestModel.mos").is_file())
            mos_text = (work / "build_TestModel.mos").read_text(encoding="ascii")
            self.assertIn('buildModel(TestModel, outputFormat="csv")', mos_text)

            # TimeoutExpired & OSError encapsulation in compile_modelica_once
            with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="omc", timeout=5)):
                ct = compile_modelica_once(mo_src, "TestModel", work, omc_exe=fake_omc, timeout_s=5)
            self.assertEqual(ct.status, "timeout")
            with mock.patch("subprocess.run", side_effect=OSError("access denied")):
                ce = compile_modelica_once(mo_src, "TestModel", work, omc_exe=fake_omc)
            self.assertEqual(ce.status, "error")

            # run_override_batch: <=12 uses -override, >12 uses -overrideFile, cleans stale CSV, rejects rc!=0 & empty CSV
            exe = work / "TestModel.exe"
            exe.write_bytes(b"fresh_exe")
            (work / "fail_case_res.csv").write_text("time,x\n0,1\n", encoding="utf-8")

            seen_cmds: list[list[str]] = []

            def _mock_sim(cmd, cwd, **kwargs):
                seen_cmds.append(list(cmd))
                self.assertEqual(kwargs.get("errors"), "replace")
                r_arg = next(tok for tok in cmd if tok.startswith("-r="))
                csv_file = Path(cwd) / r_arg.split("=", 1)[1]
                if "fail_case" in csv_file.name:
                    # Stale CSV MUST have been removed prior to execution
                    self.assertFalse(csv_file.exists())
                    return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="solver diverged")
                if "empty_csv" in csv_file.name:
                    csv_file.write_bytes(b"")
                    return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")
                csv_file.write_text("time,x\n0,1.0\n1,0.3679\n", encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

            many_params = {f"p{i}": float(i) for i in range(1, 16)}  # 15 > 12 -> -overrideFile
            scenarios = [
                OmcScenarioSpec("small_case", overrides={"a": 1.0, "b": True}),
                OmcScenarioSpec("large_case", overrides=many_params),
                OmcScenarioSpec("fail_case", overrides={"a": 2.0}),
                OmcScenarioSpec("empty_csv", overrides={"a": 3.0}),
            ]
            with mock.patch("subprocess.run", side_effect=_mock_sim):
                batch = run_override_batch(exe, scenarios, work, use_override_file_threshold=12)

            self.assertEqual(batch.status, "partial_failed")
            self.assertEqual(batch.total_count, 4)
            self.assertEqual(batch.passed_count, 2)
            self.assertEqual(batch.failed_count, 2)

            by_id = {r.scenario_id: r for r in batch.results}
            self.assertTrue(by_id["small_case"].ok)
            self.assertFalse(by_id["small_case"].used_override_file)
            self.assertTrue(any(tok.startswith("-override=") for tok in seen_cmds[0]))

            self.assertTrue(by_id["large_case"].ok)
            self.assertTrue(by_id["large_case"].used_override_file)
            self.assertIsNotNone(by_id["large_case"].override_file_path)
            self.assertTrue(any(tok.startswith("-overrideFile=") for tok in seen_cmds[1]))
            ov_lines = by_id["large_case"].override_file_path.read_text(encoding="ascii").splitlines()
            self.assertEqual(len(ov_lines), 15)

            self.assertEqual(by_id["fail_case"].status, "failed")
            self.assertEqual(by_id["fail_case"].returncode, 2)
            self.assertEqual(by_id["empty_csv"].status, "failed")
            self.assertEqual(by_id["empty_csv"].csv_size_bytes, 0)

            # TimeoutExpired & OSError in run_override_batch
            with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="exe", timeout=3)):
                bt = run_override_batch(exe, [OmcScenarioSpec("to_case")], work, timeout_per_case_s=3)
            self.assertEqual(bt.results[0].status, "timeout")
            with mock.patch("subprocess.run", side_effect=OSError("bad binary")):
                be = run_override_batch(exe, [OmcScenarioSpec("os_case")], work)
            self.assertEqual(be.results[0].status, "error")

            # Real subprocess non-UTF8 GBK bytes safety verification
            gbk_script = root / "emit_gbk.py"
            gbk_script.write_text(
                "import sys; sys.stdout.buffer.write(b'GBK:\\xc4\\xe3\\xba\\xc3\\n')\n",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(gbk_script)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertIn("\ufffd", proc.stdout)

    def test_cross_dir_init_xml_and_runtime_dll_path_injection(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v15_omc_crossdir_") as td:
            root = Path(td)
            cache_dir = root / "tpl_cache"
            run_dir = root / "isolated_run"
            fake_omc_bin = root / "fake_omc" / "bin"
            cache_dir.mkdir(parents=True)
            run_dir.mkdir(parents=True)
            fake_omc_bin.mkdir(parents=True)

            exe = cache_dir / "ProbeModel.exe"
            exe.write_bytes(b"exe")
            init_xml = cache_dir / "ProbeModel_init.xml"
            init_xml.write_text("<fmiModelDescription/>\n", encoding="utf-8")
            (cache_dir / "ProbeModel.bat").write_text(
                f"@echo off\nSET PATH=;{fake_omc_bin.as_posix()}/;%PATH%;\n",
                encoding="utf-8",
            )

            captured: dict[str, Any] = {}

            def _mock_sim(cmd, cwd, env=None, **kwargs):
                captured["cmd"] = list(cmd)
                captured["cwd"] = cwd
                captured["env"] = dict(env or {})
                r_arg = next(tok for tok in cmd if tok.startswith("-r="))
                (Path(cwd) / r_arg.split("=", 1)[1]).write_text("time,x\n0,1\n", encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

            with mock.patch("subprocess.run", side_effect=_mock_sim):
                batch = run_override_batch(
                    exe,
                    [OmcScenarioSpec("s1", overrides={"a": 1.0})],
                    run_dir,
                )

            self.assertTrue(batch.ok)
            self.assertEqual(Path(captured["cwd"]).resolve(), run_dir.resolve())
            self.assertIn(f"-inputPath={cache_dir.resolve().as_posix()}", captured["cmd"])
            self.assertIn(f"-outputPath={run_dir.resolve().as_posix()}", captured["cmd"])
            path_key = next((k for k in captured["env"] if k.upper() == "PATH"), "PATH")
            path_entries = [
                os.path.normcase(os.path.normpath(p))
                for p in captured["env"].get(path_key, "").split(os.pathsep)
                if p
            ]
            self.assertIn(os.path.normcase(os.path.normpath(str(fake_omc_bin.resolve()))), path_entries)


class TestR2aSharedBudget(unittest.TestCase):
    def _make_policy(self, project_name: str, **overrides) -> BudgetPolicy:
        now = datetime.now(timezone.utc)
        base = dict(
            budget_id="bgt-r2a-001",
            project_name=project_name,
            model="test-model-v1",
            start_utc=(now - timedelta(hours=1)).isoformat(),
            stop_utc=(now + timedelta(hours=24)).isoformat(),
            approval_note="用户确认 R2a 离线测试预算",
            max_requests=5,
            max_repairs_per_action=2,
            max_cost_usd=Decimal("1.00"),
            input_usd_per_m=Decimal("1.00"),
            output_usd_per_m=Decimal("2.00"),
            max_input_tokens_per_req=100000,
            max_output_tokens_per_req=50000,
            bound_sysml_sha256="a" * 64,
            allowed_models=("test-model-v1", "test-model-v2"),
        )
        base.update(overrides)
        return BudgetPolicy(**base)

    def test_01_budget_lifecycle_decimal_merge_binding_and_unresolved_release(self) -> None:
        with tempfile.TemporaryDirectory(prefix="r2a_budget_") as td:
            pdir = Path(td) / "uav_budget_proj"
            pdir.mkdir()

            # 1) Missing policy -> budget_authorization_required
            res0 = inspect_budget(pdir)
            self.assertEqual(res0.status, "budget_authorization_required")
            self.assertFalse(res0.authorized)

            # 2) Write & load policy + SysML SHA-256 binding check
            pol = self._make_policy(pdir.name)
            pp = write_budget_policy(pdir, pol)
            loaded = load_budget_policy(pp)
            self.assertEqual(loaded.max_cost_usd, Decimal("1.00"))

            mismatch = inspect_budget(pdir, current_sysml_sha256="b" * 64)
            self.assertEqual(mismatch.status, "budget_binding_mismatch")
            self.assertFalse(mismatch.authorized)

            ok0 = inspect_budget(pdir, current_sysml_sha256="a" * 64)
            self.assertEqual(ok0.status, "ok")
            self.assertTrue(ok0.authorized)

            # 3) Claim slot in dir 1 (design) -> leaves slot unresolved -> blocks 2nd claim!
            s1 = claim_slot(
                pdir,
                category="design",
                action="initial_design",
                request_sha256="1" * 64,
                reserved_input_tokens=10000,
                reserved_output_tokens=5000,
                current_sysml_sha256="a" * 64,
            )
            self.assertTrue(s1.slot_dir.is_dir())
            # Cannot delete an unresolved slot without confirmed outbound_sent=False
            self.assertFalse(release_confirmed_unsent_slot(s1.slot_dir))
            with self.assertRaises(BudgetBlockedError) as ctx_unres:
                claim_slot(
                    pdir,
                    category="followup",
                    action="followup_1",
                    request_sha256="2" * 64,
                    current_sysml_sha256="a" * 64,
                )
            self.assertEqual(ctx_unres.exception.status, "unresolved_slots_blocked")

            # 4) Finalize slot 1 with exact Decimal cost: 10000*1/1e6 + 5000*2/1e6 = 0.02 USD
            f1 = finalize_slot(
                s1.slot_dir,
                http_status=200,
                response_sha256="9" * 64,
                input_tokens=10000,
                output_tokens=5000,
            )
            self.assertEqual(f1.actual_cost_usd, compute_cost_usd(10000, 5000, Decimal("1.00"), Decimal("2.00")))
            self.assertEqual(f1.actual_cost_usd, Decimal("0.02"))

            # 5) Claim slot 2 in dir 2 (repair), mark confirmed unsent -> auto-released on inspect!
            s2 = claim_slot(
                pdir,
                category="repair",
                action="sysml_repair",
                request_sha256="2" * 64,
                reserved_input_tokens=10000,
                reserved_output_tokens=5000,
                is_repair=True,
                current_sysml_sha256="a" * 64,
            )
            record_slot_transport_error(s2.slot_dir, outbound_sent=False, error_summary="DNS failed pre-connect")
            insp_rel = inspect_budget(pdir, current_sysml_sha256="a" * 64, auto_release_unsent=True)
            self.assertEqual(insp_rel.status, "ok")
            self.assertEqual(len(insp_rel.released_unsent_slots), 1)
            self.assertFalse(s2.slot_dir.exists())
            self.assertEqual(insp_rel.requests_used, 1)

            # 6) Claim & finalize 2 repair slots in dir 3 -> 3rd repair blocked by max_repairs_per_action=2
            for idx in range(2):
                sr = claim_slot(
                    pdir,
                    category="repair",
                    action="sysml_repair",
                    request_sha256=f"{idx+3}" * 64,
                    reserved_input_tokens=20000,
                    reserved_output_tokens=10000,
                    is_repair=True,
                    current_sysml_sha256="a" * 64,
                )
                finalize_slot(
                    sr.slot_dir,
                    http_status=200,
                    response_sha256="8" * 64,
                    input_tokens=20000,
                    output_tokens=10000,
                )

            with self.assertRaises(BudgetBlockedError) as ctx_rep:
                claim_slot(
                    pdir,
                    category="repair",
                    action="sysml_repair",
                    request_sha256="5" * 64,
                    reserved_input_tokens=10000,
                    reserved_output_tokens=5000,
                    is_repair=True,
                    current_sysml_sha256="a" * 64,
                )
            self.assertEqual(ctx_rep.exception.status, "budget_exhausted")

            # Verify multi-directory merged Decimal totals: 1 design (0.02) + 2 repair (2 * 0.04 = 0.08) = 0.10 USD
            merged = inspect_budget(pdir, current_sysml_sha256="a" * 64)
            self.assertEqual(merged.status, "ok")
            self.assertEqual(merged.requests_used, 3)
            self.assertEqual(merged.remaining_requests, 2)
            self.assertEqual(merged.spent_cost_usd, Decimal("0.10"))
            self.assertEqual(merged.remaining_cost_usd, Decimal("0.90"))
            self.assertEqual(merged.by_directory["budget_records/design"]["requests"], 1)
            self.assertEqual(merged.by_directory["budget_records/repair"]["requests"], 2)

            # 7) Concurrent claim_slot race under O_CREAT|O_EXCL lock: strictly 1 succeeds, others blocked cleanly
            outcomes: list[str] = []
            lock = threading.Lock()

            def _worker(i: int) -> None:
                try:
                    claim_slot(
                        pdir,
                        category="followup",
                        action="concurrent_test",
                        request_sha256=f"{i+6}" * 64,
                        reserved_input_tokens=1000,
                        reserved_output_tokens=1000,
                        current_sysml_sha256="a" * 64,
                    )
                    with lock:
                        outcomes.append("claimed")
                except BudgetBlockedError as exc:
                    with lock:
                        outcomes.append(exc.status)

            threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)
            self.assertEqual(outcomes.count("claimed"), 1, outcomes)
            self.assertEqual(outcomes.count("unresolved_slots_blocked"), 3, outcomes)

    def test_02_budget_record_subdir_guard_and_calibrated_default_rates(self) -> None:
        # P1-4: Default pricing calibrated to verified 2026-12-16 model_settings rates (0.30 / 1.20)
        now = datetime.now(timezone.utc)
        default_pol = BudgetPolicy(
            budget_id="bgt-default-rate",
            project_name="rate_proj",
            model="deepseek-flash",
            start_utc=(now - timedelta(hours=1)).isoformat(),
            stop_utc=(now + timedelta(hours=1)).isoformat(),
            approval_note="default rate test",
        )
        self.assertEqual(default_pol.input_usd_per_m, Decimal("0.30"))
        self.assertEqual(default_pol.output_usd_per_m, Decimal("1.20"))

        with tempfile.TemporaryDirectory(prefix="r2a_budget_subdir_") as td:
            pdir = Path(td) / "rate_proj"
            pdir.mkdir()
            pol = self._make_policy(pdir.name)
            write_budget_policy(pdir, pol)

            # Unregistered record_subdir MUST be rejected to prevent untracked spend escape
            with self.assertRaises(ValueError):
                claim_slot(
                    pdir,
                    category="design",
                    action="escape_attempt",
                    request_sha256="c" * 64,
                    record_subdir="unregistered_shadow_dir",
                    current_sysml_sha256="a" * 64,
                )
            with self.assertRaises(ValueError):
                claim_slot(
                    pdir,
                    category="design",
                    action="escape_outside",
                    request_sha256="d" * 64,
                    record_subdir=Path(td) / "outside_dir",
                    current_sysml_sha256="a" * 64,
                )

            # Subdirectory inside a registered record_dir IS allowed and accurately scanned by inspect_budget
            sub_slot = claim_slot(
                pdir,
                category="design",
                action="nested_ok",
                request_sha256="e" * 64,
                record_subdir="budget_records/design/batch_1",
                reserved_input_tokens=10000,
                reserved_output_tokens=5000,
                current_sysml_sha256="a" * 64,
            )
            finalize_slot(
                sub_slot.slot_dir,
                http_status=200,
                response_sha256="f" * 64,
                input_tokens=10000,
                output_tokens=5000,
            )
            insp = inspect_budget(pdir, current_sysml_sha256="a" * 64)
            self.assertEqual(insp.status, "ok")
            self.assertEqual(insp.requests_used, 1)
            self.assertEqual(insp.spent_cost_usd, Decimal("0.02"))


class TestR2aJudgeEvalAndEids(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        warmup_parser()

    def test_01_judge_eval_ast_margin_wildcards_and_multiscenario_bucket(self) -> None:
        # 1) safe_eval_constraint: bool, chained inequality, &&/||, not, abs
        self.assertTrue(safe_eval_constraint("0.20 <= soc <= 1.0 && not fault", {"soc": 0.35, "fault": False}))
        self.assertFalse(safe_eval_constraint("0.20 <= soc <= 1.0", {"soc": 0.15}))
        self.assertTrue(safe_eval_constraint("ok == true || abs(err) <= 0.05", {"ok": False, "err": -0.04}))
        with self.assertRaises(ValueError):
            safe_eval_constraint("__import__('os').system('echo x')", {})

        # 2) extract_metric_path: nested, wildcard, aliases
        metrics = {
            "esc": {"temps": {"m1": 52.0, "m2": 68.5, "m3": 61.0}},
            "alt": {"bus_min_v": 14.4},
        }
        max_t, brk = extract_metric_path(metrics, "esc.temps.*")
        self.assertAlmostEqual(max_t, 68.5)
        self.assertEqual(brk["m2"], 68.5)
        v_alias, _ = extract_metric_path(metrics, "battery.v_bus_min", aliases={"battery.v_bus_min": "alt.bus_min_v"})
        self.assertAlmostEqual(v_alias, 14.4)

        # 3) compute_constraint_margin: single-sided numeric vs bool/chained/compound (strictly None!)
        self.assertAlmostEqual(compute_constraint_margin("twr >= 2.0", "twr", 2.45), 0.45, places=6)
        self.assertAlmostEqual(compute_constraint_margin("iMax <= 20.0", "iMax", 22.5), -2.5, places=6)
        self.assertAlmostEqual(compute_constraint_margin("14.0 <= vMin", "vMin", 14.3), 0.3, places=6)
        self.assertAlmostEqual(compute_constraint_margin("abs(pitch) <= 30.0", "pitch", -25.0), 5.0, places=6)
        self.assertIsNone(compute_constraint_margin("collapsed == false", "collapsed", False))
        self.assertIsNone(compute_constraint_margin("ok >= 1", "ok", True))  # NEVER float(bool)!
        self.assertIsNone(compute_constraint_margin("0.20 <= soc <= 1.0", "soc", 0.5))
        self.assertIsNone(compute_constraint_margin("x >= 1.0 and x <= 5.0", "x", 2.0))

        # 4) Multi-scenario worst-case bucket aggregation
        reqs = [
            RequirementNode("R1", "MinVolt", "r1", metric_attr_name="vMin", constraint_expr="vMin >= 14.0", judge_metric_key="battery.v_bus_min"),
            RequirementNode("R2", "MaxCurr", "r2", metric_attr_name="iMax", constraint_expr="iMax <= 20.0", judge_metric_key="esc.i_max_a"),
            RequirementNode("R3", "NoCollapse", "r3", metric_attr_name="collapsed", constraint_expr="collapsed == false", judge_metric_key="battery.collapsed"),
            RequirementNode("R4", "ManualDoc", "r4", auto_verifiable=False),
        ]
        scenarios = [
            ScenarioJudgeInput("case_a", "轻载巡航", {"battery": {"v_bus_min": 14.8, "collapsed": False}, "esc": {"i_max_a": 12.0}}),
            ScenarioJudgeInput("case_b", "重载爬升", {"battery": {"v_bus_min": 14.2, "collapsed": False}, "esc": {"i_max_a": 23.5}}),
        ]
        outcomes = evaluate_requirements(reqs, scenarios)
        self.assertEqual(outcomes["R1"].status, "PASS")
        self.assertAlmostEqual(outcomes["R1"].margin, 0.2, places=6)  # weakest-link passing margin from case_b
        self.assertEqual(outcomes["R2"].status, "FAIL")
        self.assertAlmostEqual(outcomes["R2"].margin, -3.5, places=6)  # failing margin from case_b
        self.assertEqual(outcomes["R3"].status, "PASS")
        self.assertIsNone(outcomes["R3"].margin)
        self.assertEqual(outcomes["R4"].status, "UNVERIFIED")

    def test_02_eids_policy_checker_strict_sqlite_fk_and_stair_climber_custom_part(self) -> None:
        src = SAMPLE_UAV_FULL.read_text(encoding="utf-8")
        src_sha = hashlib.sha256(src.encode("utf-8")).hexdigest()
        ir = extract_generic_ir(src)

        policy = EidsProjectionPolicy(
            field_catalog={
                "dryMassKg": FieldCatalogEntry("dryMassKg", "机架干重", "kg", is_core=True),
                "kv": FieldCatalogEntry("kv", "电机 KV 值", "RPM/V", is_core=False),
            },
            default_origin="L0",
            unit_categorizer=lambda u: "propulsion" if "motor" in u.usage_name.lower() else "unit",
            metric_aliases={"esc.i_max_a": "sim.esc_peak_a"},
        )
        scenarios = [
            ScenarioJudgeInput(
                "nominal",
                "标称任务",
                {
                    "propulsion": {"twr": 2.42},
                    "battery": {"soc_end": 0.42, "v_bus_min": 14.5},
                    "sim": {"esc_peak_a": 15.2},
                    "geometry": {"tip_clearance_m": 0.085},
                },
            ),
            ScenarioJudgeInput(
                "heavy",
                "重载任务",
                {
                    "propulsion": {"twr": 2.10},
                    "battery": {"soc_end": 0.15, "v_bus_min": 14.1},  # R2 FAIL (-0.05)
                    "sim": {"esc_peak_a": 18.8},
                    "geometry": {"tip_clearance_m": 0.085},
                },
            ),
        ]

        view = project_generic_ir_to_eids(
            ir,
            domain="multirotor_uav",
            judge_metrics=scenarios,
            source_sha256=src_sha,
            policy=policy,
        )
        fmap = {f.field_key: f for f in view.fields}
        self.assertEqual(fmap["dryMassKg"].display_name, "机架干重")
        self.assertEqual(fmap["dryMassKg"].unit, "kg")
        self.assertFalse(fmap["dryMassKg"].is_ext)
        self.assertTrue(fmap["kv"].is_ext)
        self.assertEqual({u.unit_id: u.category for u in view.units}["motorGroup"], "propulsion")

        rmap = {r.req_id: r for r in view.requirements}
        self.assertEqual(rmap["R1"].verify_status, "PASS")
        self.assertAlmostEqual(rmap["R1"].margin, 0.10, places=6)
        self.assertEqual(rmap["R2"].verify_status, "FAIL")
        self.assertAlmostEqual(rmap["R2"].margin, -0.05, places=6)
        self.assertEqual(rmap["R4"].verify_status, "PASS")  # resolved via metric_aliases!
        self.assertEqual(view.verification_cases[0].status, "FAIL")
        self.assertEqual(view.verification_cases[0].scenario_count, 2)
        self.assertEqual(view.verification_cases[0].pass_count, 4)
        self.assertEqual(view.verification_cases[0].fail_count, 1)

        # Checker: source_sha256 match -> PASS; drift -> EIDS-01 ERROR
        chk_ok = check_eids_view(view, expected_source_sha256=src_sha)
        self.assertEqual(chk_ok.status, "PASS", chk_ok.findings)
        chk_drift = check_eids_view(view, attach=False, expected_source_sha256="0" * 64)
        self.assertEqual(chk_drift.status, "FAIL")
        self.assertTrue(any(f.rule_id == "EIDS-01" and f.target == "meta.source_sha256" for f in chk_drift.findings))

        # Checker: dangling port ERROR, orphan port WARN, multi-source in-port WARN
        bad_view = EidsView.from_dict(view.to_dict())
        bad_view.ports.append(EidsPort("battery.spareOut", "battery", "spareOut", "PowerOutPort", direction="out"))
        bad_view.interfaces.append(
            EidsInterface("IF_FANIN", "IF_FANIN", "fanIn", "PowerBusInterface", "battery", "pwrOut", "escGroup", "pwrIn")
        )
        bad_view.interfaces.append(
            EidsInterface("IF_DANGLE", "IF_DANGLE", "dangle", "PowerBusInterface", "battery", "missingPort", "pdb", "batIn")
        )
        chk_bad = check_eids_view(bad_view, attach=False)
        self.assertEqual(chk_bad.status, "FAIL")
        self.assertTrue(any(f.severity == "ERROR" and "missingPort" in f.message for f in chk_bad.findings))
        self.assertTrue(any(f.severity == "WARN" and "spareOut" in f.message for f in chk_bad.findings))
        self.assertTrue(any(f.severity == "WARN" and "多源并接" in f.message and f.target == "escGroup.pwrIn" for f in chk_bad.findings))

        # Strict SQLite export checks
        with tempfile.TemporaryDirectory(prefix="r2a_sqlite_") as td:
            db_ok = Path(td) / "uav_strict.sqlite"
            rep = export_eids_sqlite(view, db_ok)
            self.assertTrue(rep.foreign_keys_ok)
            conn = sqlite3.connect(str(db_ok))
            try:
                rows = dict(conn.execute("SELECT req_id, margin FROM v_requirement_coverage;").fetchall())
                self.assertAlmostEqual(rows["R1"], 0.10, places=6)
                self.assertAlmostEqual(rows["R2"], -0.05, places=6)
                # Verify empty item_name in flow maps to NULL cleanly
            finally:
                conn.close()

            # Empty item_name -> NULL succeeds cleanly under PRAGMA foreign_keys = ON
            null_item_view = EidsView.from_dict(view.to_dict())
            null_item_view.flows.append(
                EidsFlow("FL_NULL_ITEM", "FL_NULL", "", "battery", "pwrOut", "", "pdb", "batIn", "")
            )
            db_null = Path(td) / "null_item.sqlite"
            export_eids_sqlite(null_item_view, db_null)
            conn_n = sqlite3.connect(str(db_null))
            try:
                item_ref_val = conn_n.execute(
                    "SELECT item_ref FROM flows WHERE flow_id='FL_NULL_ITEM';"
                ).fetchone()[0]
                self.assertIsNone(item_ref_val)
            finally:
                conn_n.close()

            # Duplicate unit_values -> strict INSERT raises sqlite3.IntegrityError
            dup_val_view = EidsView.from_dict(view.to_dict())
            dup_val_view.values.append(EidsValue(**dup_val_view.values[0].to_dict()))
            with self.assertRaises(sqlite3.IntegrityError):
                export_eids_sqlite(dup_val_view, Path(td) / "dup_val.sqlite")

            # Dangling port FK on interface -> raises sqlite3.IntegrityError
            dangling_port_view = EidsView.from_dict(view.to_dict())
            dangling_port_view.interfaces.append(
                EidsInterface("IF_BAD", "IF_BAD", "bad", "PowerBusInterface", "battery", "ghostPort", "pdb", "batIn")
            )
            with self.assertRaises(sqlite3.IntegrityError):
                export_eids_sqlite(dangling_port_view, Path(td) / "bad_port.sqlite")

            # Dangling item_ref FK on flow -> raises sqlite3.IntegrityError
            dangling_item_view = EidsView.from_dict(view.to_dict())
            dangling_item_view.flows.append(
                EidsFlow("FL_BAD_ITEM", "FL_BAD", "NoSuchItem", "battery", "pwrOut", "", "pdb", "batIn", "")
            )
            with self.assertRaises(sqlite3.IntegrityError):
                export_eids_sqlite(dangling_item_view, Path(td) / "bad_item.sqlite")

            # StairClimberPack: custom_parts + connection endpoints export EidsPort cleanly for strict SQLite FK
            pack = StairClimberPack()
            car_dir = Path(td) / "car_custom_part"
            pack.new_project(car_dir, source=TEMPLATE_XLSX, need="测试 custom_part 端口导出")
            sb = pack.build_sysml(
                car_dir,
                design_path=GOLDEN_ASYM2 / "确认设计.json",
                manifest_path=GOLDEN_ASYM2 / "manifest.json",
                package_name="CarCustomPartTest",
                render=False,
            )
            self.assertEqual(sb.status, "ok")
            # Inject a valid V14 custom part + connection into model.sysml
            s_txt = (car_dir / "model.sysml").read_text(encoding="utf-8")
            s_txt = s_txt.replace(
                "part def Payload {",
                "part def LidarSensor {\n            port mount : MountPort;\n        }\n        part def Payload {",
            ).replace(
                "part <P1> chassis : Chassis {",
                "part <C1> lidar : LidarSensor {\n                doc /* 激光雷达 */\n            }\n            part <P1> chassis : Chassis {",
            )
            (car_dir / "model.sysml").write_text(s_txt, encoding="utf-8")
            er_car = pack.build_eids(car_dir)
            self.assertEqual(er_car.error_count, 0, er_car.details)
            car_view = EidsView.from_dict(er_car.details["eids_view"])
            self.assertTrue(any(p.unit_id == "lidar" for p in car_view.ports))
            export_eids_sqlite(car_view, Path(td) / "car_custom.sqlite")


class TestR2aRenderViewsAndDiagramCli(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        warmup_parser()

    def test_01_run_elk_compat_mbse_node_exe_and_container_ports(self) -> None:
        # 1) MBSE_NODE_EXE priority & missing error
        with tempfile.TemporaryDirectory(prefix="r2a_node_") as td:
            fake_node = Path(td) / "custom_node.exe"
            fake_node.write_bytes(b"stub")
            with mock.patch.dict(os.environ, {"MBSE_NODE_EXE": str(fake_node)}, clear=False):
                self.assertEqual(find_node_executable(), str(fake_node))
            with mock.patch.dict(os.environ, {"MBSE_NODE_EXE": str(Path(td) / "missing_node.exe")}, clear=False):
                with self.assertRaises(LayoutEngineError):
                    find_node_executable()

        # 2) run_elk_batch wraps TimeoutExpired / OSError into LayoutEngineError
        with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="node", timeout=1)):
            with self.assertRaises(LayoutEngineError):
                run_elk_batch([("V1", {"id": "V1", "children": []})])
        with mock.patch("subprocess.run", side_effect=OSError("spawn fail")):
            with self.assertRaises(LayoutEngineError):
                run_elk_batch([("V1", {"id": "V1", "children": []})])

        # 3) run_elk.js: default mode returns ok=false when any graph fails (V14 compat); partial_ok=true isolates failure
        good_graph = {"id": "GoodView", "children": [{"id": "n1", "width": 100, "height": 50}], "edges": []}
        bad_graph = {"id": "BadView", "children": [{"id": "n1"}], "edges": [{"id": "e1", "sources": ["missing"], "targets": ["n1"]}]}
        with self.assertRaises(LayoutEngineError):
            run_elk_batch([("GoodView", good_graph), ("BadView", bad_graph)], partial_ok=False)
        ver, partial_res = run_elk_batch([("GoodView", good_graph), ("BadView", bad_graph)], partial_ok=True)
        self.assertEqual(ver, "0.12.2")
        self.assertIn("GoodView", partial_res)
        self.assertNotIn("_elk_error", partial_res["GoodView"][1])
        self.assertIn("_elk_error", partial_res["BadView"][1])

        # 4) Container with ports + key-indexed layout_view_graphs + default_view config fallback
        cfg = load_layout_config()
        self.assertIn("default_view", cfg)
        t = load_typography()

        child = ViewNode(id="sub_leaf", sysml_id="unit:sub_leaf", kind="part_usage", shape="round_rect", stereotype="«part»", title="SubLeaf")
        container = ViewNode(
            id="sub_box",
            sysml_id="unit:sub_box",
            kind="part_usage",
            shape="rect",
            stereotype="«SubSystem & Core»",
            title="SubBox",
            children=[child],
            ports=[
                PortSpec("sub_box.extremelyLongWestPowerInputPortName", "port:sub_box.in", "extremelyLongWestPowerInputPortName", "PowerInPort", "WEST"),
                PortSpec("sub_box.outP", "port:sub_box.outP", "outP", "PowerOutPort", "EAST"),
            ],
            is_container=True,
        )
        sink = ViewNode(
            id="sink_unit",
            sysml_id="unit:sink",
            kind="part_usage",
            shape="round_rect",
            stereotype="«part»",
            title="Sink",
            ports=[PortSpec("sink_unit.inP", "port:sink.inP", "inP", "PowerInPort", "WEST")],
        )
        size_view_node(container, t)
        size_view_node(sink, t)
        edge = ViewEdge("e1", "iface:e1", "sub_box.outP", "sink_unit.inP", "power_bus", "IF1")
        size_view_edge(edge, t)
        vg1 = ViewGraph("CustomView", "自定义视图", "ibd [中文系统架构框图标题] CustomView", "RIGHT", [container, sink], [edge])
        vg2 = ViewGraph("CustomView", "自定义视图2", "ibd CustomView2", "RIGHT", [sink], [])

        # Same view_name under two distinct dict keys must NOT collide!
        positioned = layout_view_graphs({"ViewKeyA": vg1, "ViewKeyB": vg2})
        self.assertEqual(set(positioned.keys()), {"ViewKeyA", "ViewKeyB"})
        pv = positioned["ViewKeyA"]
        self.assertIsNotNone(pv.geometry_report)
        assert pv.geometry_report is not None
        self.assertTrue(pv.geometry_report.all_passed, pv.geometry_report.to_dict())
        self.assertIn("sub_box.outP", pv.ports)
        self.assertIn("sub_box.extremelyLongWestPowerInputPortName", pv.ports)

        # SVG zero-clipping verification with extremely long WEST port name & Chinese frame_label
        bounds = verify_svg_bounds(pv, typography=t)
        self.assertTrue(bounds["all_in_bounds"], bounds)
        svg = render_view_svg(pv, typography=t, id_salt="demo!")
        ET.fromstring(svg)

        # Draw.io escaping of stereotype `<&>` + container port export
        xml_str = export_drawio({"ViewKeyA": pv})
        mx_root = ET.fromstring(xml_str)
        box_cell = mx_root.find(".//mxCell[@id='viewkeya__sub_box']")
        self.assertIsNotNone(box_cell)
        assert box_cell is not None
        self.assertIn("SubSystem &amp; Core", box_cell.attrib["value"])

    def test_02_geometry_hard_checks_and_advisories_synthetic_violations(self) -> None:
        n1 = AbsNode("n1", "unit:n1", None, 100, 100, 100, 100, 150, 80, False, 0)
        p_out = AbsPort("n1.p", "port:n1.p", "n1", "p", "P", "EAST", 150, 35, 250, 135, 10, 10)
        n1.ports = [p_out]
        n2 = AbsNode("n2", "unit:n2", None, 400, 100, 400, 100, 150, 80, False, 0)
        p_in = AbsPort("n2.p", "port:n2.p", "n2", "p", "P", "WEST", -10, 35, 390, 135, 10, 10)
        n2.ports = [p_in]

        # Edge leaving EAST port going LEFT (inward!) + edge label overlapping n2
        bad_edge = AbsEdge(
            id="e_bad",
            sysml_id="iface:e_bad",
            container_id="root",
            source="n1.p",
            target="n2.p",
            sections=[AbsEdgeSection("s0", [(255, 140), (220, 140), (220, 220), (370, 220), (370, 140), (395, 140)])],
            labels=[AbsEdgeLabel("OVERLAP_NODE", 420, 120, 80, 18)],
        )
        pv = PositionedView(
            "InterconnectionView", "IBD", "ibd", "RIGHT", 600, 300, 1, "0.12.2", "1",
            nodes={"n1": n1, "n2": n2}, node_order=["n1", "n2"],
            ports={"n1.p": p_out, "n2.p": p_in}, edges=[bad_edge],
        )
        rep = check_view_geometry(pv)
        self.assertFalse(rep.all_passed)
        self.assertFalse(rep.checks["port_exit_direction"].passed)
        self.assertFalse(rep.checks["no_edge_label_node_overlap"].passed)

        # Unrelated collinear edges + overlapping edge labels trigger advisories (NOT hard check failures!)
        e_a = AbsEdge("ea", "iface:ea", "root", "srcA", "tgtA", [AbsEdgeSection("s0", [(10, 250), (300, 250)])], [AbsEdgeLabel("L1", 50, 255, 60, 18)])
        e_b = AbsEdge("eb", "iface:eb", "root", "srcB", "tgtB", [AbsEdgeSection("s0", [(100, 250), (350, 250)])], [AbsEdgeLabel("L2", 70, 255, 60, 18)])
        # Shared-source bus trunk (overlapping ONLY ea on [10, 80], disjoint from eb on [100, 350]) must NOT be flagged
        e_c = AbsEdge("ec", "iface:ec", "root", "srcA", "tgtC", [AbsEdgeSection("s0", [(10, 250), (80, 250)])], [])
        pv_adv = PositionedView(
            "InterconnectionView", "IBD", "ibd", "RIGHT", 600, 300, 1, "0.12.2", "1",
            nodes={"n1": n1, "n2": n2}, node_order=["n1", "n2"],
            ports={"n1.p": p_out, "n2.p": p_in}, edges=[e_a, e_b, e_c],
        )
        rep_adv = check_view_geometry(pv_adv)
        self.assertTrue(rep_adv.all_passed, rep_adv.to_dict())
        self.assertFalse(rep_adv.advisories["label_label_overlap"].passed)
        self.assertFalse(rep_adv.advisories["collinear_edge_overlap"].passed)
        self.assertEqual(len(rep_adv.advisories["collinear_edge_overlap"].violations), 1)  # only ea vs eb, NOT ea vs ec!

    def test_03_complete_generic_views_html_search_and_v15_diagram_e2e(self) -> None:
        # 1) Full 4-view generic bundle on sample_uav_full.sysml
        src_full = SAMPLE_UAV_FULL.read_text(encoding="utf-8")
        ir_full = extract_generic_ir(src_full)
        outcomes = evaluate_requirements(
            ir_full.requirements,
            {"propulsion.twr": 2.45, "battery.soc_end": 0.40, "battery.v_bus_min": 14.6, "esc.i_max_a": 14.0, "geometry.tip_clearance_m": 0.08},
        )
        bundle = build_generic_views(ir_full, judge_outcomes=outcomes)
        self.assertEqual(set(bundle.views.keys()), {"GeneralView", "InterconnectionView", "RequirementView"})
        self.assertIsNotNone(bundle.grid_view)
        self.assertIn("req:R1", bundle.elements_index)
        self.assertIn("ver:SimulationJudge", bundle.elements_index)
        self.assertEqual(bundle.elements_index["req:R1"]["verify_status"], "PASS")

        grid = build_generic_grid_view(ir_full, judge_outcomes=outcomes)
        self.assertGreater(len(grid.parameters), 15)
        self.assertEqual(len(grid.requirements), 5)

        pos = layout_views(bundle)
        rep = build_layout_report(ir_full.package_name, pos)
        self.assertTrue(rep["all_views_passed"], json.dumps(rep, ensure_ascii=False, indent=2))
        for vn, pv in pos.items():
            self.assertTrue(verify_svg_bounds(pv)["all_in_bounds"], vn)
            self.assertEqual(len(pv.geometry_report.checks), 7)  # type: ignore[union-attr]

        # HTML preview: dynamic tab numbering 1..4, pure JS search (zero CSS selector injection), zero http(s)://
        html_4 = render_html_preview(bundle, pos, src_full, layout_report=rep)
        self.assertIn("1. 架构定义 (BDD)", html_4)
        self.assertIn("2. 端口互联 (IBD)", html_4)
        self.assertIn("3. 需求验证 (Req)", html_4)
        self.assertIn("4. 参数表 (Grid)", html_4)
        self.assertNotIn('[data-search-text*="', html_4)
        self.assertIn("function filterTreeItems(query)", html_4)
        self.assertNotIn("http://", html_4)
        self.assertNotIn("https://", html_4)

        # Dynamic numbering when RequirementView is omitted + GridView present -> 1, 2, 3 (NO gap "4"!)
        bundle_no_req = build_generic_views(ir_full, include_requirements=False, include_grid=True)
        pos_no_req = layout_views(bundle_no_req)
        html_3 = render_html_preview(bundle_no_req, pos_no_req, src_full)
        self.assertIn("3. 参数表 (Grid)", html_3)
        self.assertNotIn("4. 参数表 (Grid)", html_3)

        # 2) sample_uav_full_3x_stress.sysml passes all 7/7 hard checks without false failures
        src_3x = SAMPLE_UAV_3X.read_text(encoding="utf-8")
        ir_3x = extract_generic_ir(src_3x)
        bundle_3x = build_generic_views(ir_3x)
        pos_3x = layout_views(bundle_3x)
        rep_3x = build_layout_report(ir_3x.package_name, pos_3x)
        self.assertTrue(rep_3x["all_views_passed"], json.dumps(rep_3x, ensure_ascii=False, indent=2))

        # 3) End-to-end `v15 diagram render m0_probe/sample_uav_full.sysml --out <tmp> --json`
        reg = create_default_registry()
        with tempfile.TemporaryDirectory(prefix="r2a_diag_cli_") as td:
            out_dir = Path(td) / "uav_out"
            buf = StringIO()
            with redirect_stdout(buf):
                rc = v15.main(
                    ["diagram", "render", str(SAMPLE_UAV_FULL), "--out", str(out_dir), "--json"],
                    registry=reg,
                )
            self.assertEqual(rc, 0, buf.getvalue())
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["status"], "ok")
            self.assertEqual(payload["renderer"], "mbse_core")
            self.assertEqual(payload["views"], ["GeneralView", "InterconnectionView", "RequirementView"])
            self.assertTrue(payload["has_grid"])
            self.assertTrue(payload["layout_report"]["all_views_passed"])
            self.assertTrue(payload["layout_report"]["all_svg_in_bounds"])
            self.assertTrue((out_dir / "views" / "GeneralView.svg").is_file())
            self.assertTrue((out_dir / "views" / "InterconnectionView.svg").is_file())
            self.assertTrue((out_dir / "views" / "RequirementView.svg").is_file())
            self.assertTrue((out_dir / "diagram.drawio").is_file())
            self.assertTrue((out_dir / "preview.html").is_file())
            self.assertTrue((out_dir / "layout_report.json").is_file())

            # Draw.io has all 3 tabs
            mx = ET.fromstring((out_dir / "diagram.drawio").read_text(encoding="utf-8"))
            self.assertEqual(len(mx.findall("diagram")), 3)

            # Guard: v15 diagram render targeting week15 output dir MUST be rejected
            err_buf = StringIO()
            with redirect_stderr(err_buf):
                rc_w15 = v15.main(
                    [
                        "diagram",
                        "render",
                        str(SAMPLE_UAV_FULL),
                        "--out",
                        str(WEEK16_DIR.parent / "week15" / "results" / "forbidden_out"),
                    ],
                    registry=reg,
                )
            self.assertNotEqual(rc_w15, 0)
            self.assertIn("week14/week15", err_buf.getvalue())

        # 4) StairClimberPack.confirm_design & render_views thin adapters
        pack = StairClimberPack()
        self.assertIsInstance(pack, ConfirmablePack)
        self.assertIsInstance(pack, RenderablePack)
        self.assertNotIsInstance(pack, SimulatablePack)
        with tempfile.TemporaryDirectory(prefix="r2a_car_adapters_") as td:
            cdir = Path(td) / "car_proj"
            pack.new_project(cdir, source=TEMPLATE_XLSX, need="R2a 能力子协议测试")
            sb = pack.build_sysml(
                cdir,
                design_path=GOLDEN_ASYM2 / "确认设计.json",
                manifest_path=GOLDEN_ASYM2 / "manifest.json",
                package_name="CarSubProtocolTest",
                render=False,
            )
            self.assertEqual(sb.status, "ok")
            conf = pack.confirm_design(cdir, actor="r2a_test", note="ok")
            self.assertIsInstance(conf, ConfirmResult)
            self.assertEqual(conf.status, "CONFIRMED")
            self.assertEqual(len(conf.sysml_sha256), 64)

            rv = pack.render_views(cdir, out_dir=Path(td) / "car_render")
            self.assertIsInstance(rv, RenderViewsResult)
            self.assertEqual(rv.status, "ok")
            self.assertTrue(rv.all_views_passed)
            self.assertEqual(len(rv.svg_paths), 3)

        # 5) Multi-flow label truncation guard (>3 flows folded onto one interface edge)
        multi_flow_src = """package MultiFlowTruncDemo {
            private import ScalarValues::*;
            package Library {
                item def ItemAlpha { attribute a : Real; }
                item def ItemBeta { attribute b : Real; }
                item def ItemGamma { attribute c : Real; }
                item def ItemDelta { attribute d : Real; }
                port def MultiOut {
                    out item fa : ItemAlpha;
                    out item fb : ItemBeta;
                    out item fc : ItemGamma;
                    out item fd : ItemDelta;
                }
                port def MultiIn {
                    in item fa : ItemAlpha;
                    in item fb : ItemBeta;
                    in item fc : ItemGamma;
                    in item fd : ItemDelta;
                }
                interface def BusIf { end s : MultiOut; end t : MultiIn; }
                part def Src { port p : MultiOut; }
                part def Dst { port p : MultiIn; }
            }
            package Vehicle {
                private import Library::*;
                part def Sys {
                    part <U1> a : Src;
                    part <U2> b : Dst;
                    interface <IF1> link : BusIf connect a.p to b.p;
                    flow <FL1> of ItemAlpha from a.p.fa to b.p.fa;
                    flow <FL2> of ItemBeta from a.p.fb to b.p.fb;
                    flow <FL3> of ItemGamma from a.p.fc to b.p.fc;
                    flow <FL4> of ItemDelta from a.p.fd to b.p.fd;
                }
            }
        }"""
        b_mf = build_generic_views(extract_generic_ir(multi_flow_src), include_requirements=False, include_grid=False)
        ibd_edges = b_mf.views["InterconnectionView"].edges
        self.assertEqual(len(ibd_edges), 1)
        self.assertIn("流]", ibd_edges[0].label)
        self.assertLessEqual(len(ibd_edges[0].label), 38)

        # 6) Hardened pack_compliance auto-confirm (no before_assemble_hook!) + optional check_render=True
        comp_summary = run_pack_compliance_suite(
            self,
            PackComplianceScenario(
                pack=pack,
                project_name="R2a自动确认与渲染合规",
                new_project_kwargs={"source": TEMPLATE_XLSX, "need": "R2a 合规套件全路径"},
                build_sysml_kwargs={
                    "design_path": GOLDEN_ASYM2 / "确认设计.json",
                    "manifest_path": GOLDEN_ASYM2 / "manifest.json",
                    "package_name": "Asym2R2aCompliance",
                    "render": False,
                },
                before_assemble_hook=None,
                check_render=True,
            ),
        )
        self.assertEqual(comp_summary["confirm_design"]["status"], "CONFIRMED")
        self.assertTrue(comp_summary["render_views"]["all_views_passed"])


class TestR2FixRegressions(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        warmup_parser()

    def test_01_p0_6_judge_eval_wildcard_per_item_nonfinite_and_list_keys(self) -> None:
        # 1) cells.*.v_min >= 3.5: single violating cell MUST fail (no false PASS from max!)
        req_cell = RequirementNode(
            "RC", "CellMinVolt", "rc",
            metric_attr_name="vMin",
            constraint_expr="vMin >= 3.5",
            judge_metric_key="cells.*.v_min",
        )
        out_fail = evaluate_requirements(
            [req_cell],
            {"cells": {"c1": {"v_min": 3.9}, "c2": {"v_min": 3.1}, "c3": {"v_min": 3.8}}},
        )["RC"]
        self.assertEqual(out_fail.status, "FAIL")
        self.assertAlmostEqual(out_fail.raw_value, 3.1, places=6)
        self.assertAlmostEqual(out_fail.margin, -0.4, places=6)
        self.assertEqual(out_fail.breakdown, {"c1": 3.9, "c2": 3.1, "c3": 3.8})

        out_pass = evaluate_requirements(
            [req_cell],
            {"cells": {"c1": {"v_min": 3.9}, "c2": {"v_min": 3.6}}},
        )["RC"]
        self.assertEqual(out_pass.status, "PASS")
        self.assertAlmostEqual(out_pass.raw_value, 3.6, places=6)
        self.assertAlmostEqual(out_pass.margin, 0.1, places=6)

        # 2) motors.*.healthy == true: single False motor MUST fail!
        req_motor = RequirementNode(
            "RM", "MotorsHealthy", "rm",
            metric_attr_name="healthy",
            constraint_expr="healthy == true",
            judge_metric_key="motors.*.healthy",
        )
        m_fail = evaluate_requirements(
            [req_motor],
            {"motors": {"m1": {"healthy": True}, "m2": {"healthy": False}}},
        )["RM"]
        self.assertEqual(m_fail.status, "FAIL")
        self.assertIs(m_fail.raw_value, False)
        self.assertIsNone(m_fail.margin)

        m_pass = evaluate_requirements(
            [req_motor],
            {"motors": {"m1": {"healthy": True}, "m2": {"healthy": True}}},
        )["RM"]
        self.assertEqual(m_pass.status, "PASS")

        # 3) Chained inequality wildcard: 0.20 <= packs.*.soc <= 1.0
        req_soc = RequirementNode(
            "RS", "PackSocRange", "rs",
            metric_attr_name="soc",
            constraint_expr="0.20 <= soc <= 1.0",
            judge_metric_key="packs.*.soc",
        )
        s_fail = evaluate_requirements([req_soc], {"packs": {"p1": {"soc": 0.65}, "p2": {"soc": 0.12}}})["RS"]
        self.assertEqual(s_fail.status, "FAIL")
        self.assertAlmostEqual(s_fail.raw_value, 0.12, places=6)

        # 4) Non-finite floats (Inf / -Inf / NaN) MUST fail directly with non-finite diagnostic (NEVER false PASS!)
        req_twr = RequirementNode(
            "RT", "MinTwr", "rt",
            metric_attr_name="twr",
            constraint_expr="twr >= 2.0",
            judge_metric_key="propulsion.twr",
        )
        for bad_val in (float("inf"), float("-inf"), float("nan")):
            res = evaluate_requirements([req_twr], {"propulsion": {"twr": bad_val}})["RT"]
            self.assertEqual(res.status, "FAIL", f"Non-finite {bad_val} must FAIL")
            self.assertIsNone(res.margin)
            self.assertIn("非有限", res.detail)

        # Non-finite inside wildcard MUST also fail (not silently skipped!)
        wf_nan = evaluate_requirements(
            [req_cell],
            {"cells": {"c1": {"v_min": 3.9}, "c2": {"v_min": float("nan")}}},
        )["RC"]
        self.assertEqual(wf_nan.status, "FAIL")
        self.assertIn("非有限", wf_nan.detail)

        # 5) List wildcard breakdown preserves ALL elements without key collision (rotors.*.temp)
        req_temp = RequirementNode(
            "RTMP", "RotorTemp", "rtmp",
            metric_attr_name="temp",
            constraint_expr="temp <= 80.0",
            judge_metric_key="rotors.*.temp",
        )
        list_metrics = {"rotors": [{"temp": 88.5}, {"temp": 62.0}, {"temp": 74.0}]}
        t_res = evaluate_requirements([req_temp], list_metrics)["RTMP"]
        self.assertEqual(t_res.status, "FAIL")
        self.assertEqual(len(t_res.breakdown), 3)
        self.assertEqual(t_res.breakdown, {"0": 88.5, "1": 62.0, "2": 74.0})
        self.assertAlmostEqual(t_res.margin, -8.5, places=6)

    def test_02_p0_7_and_p0_5_load_judge_input_diagram_render_and_out_guards(self) -> None:
        # 1) load_judge_input handles all formats and does NOT fall back when metrics == {}
        self.assertEqual(load_judge_input({"metrics": {}}), {})
        self.assertEqual(load_judge_input({"metrics_by_key": {}}), {})
        sc_empty = load_judge_input({"scenarios": [{"scenario_id": "s1", "metrics": {}}]})
        self.assertIsInstance(sc_empty, list)
        self.assertEqual(len(sc_empty), 1)
        self.assertEqual(sc_empty[0].metrics, {})

        jr_wrapped = {
            "status": "PASS",
            "metrics_by_key": {
                "propulsion.twr": 2.45,
                "battery.soc_end": 0.41,
                "battery.v_bus_min": 14.7,
                "esc.i_max_a": 15.0,
                "geometry.tip_clearance_m": 0.045,
            },
        }
        self.assertEqual(load_judge_input(jr_wrapped)["propulsion.twr"], 2.45)

        details_scenarios_payload = {
            "status": "FAIL",
            "metrics_by_key": {},
            "details": {
                "scenarios": [
                    {
                        "scenario_id": "hover",
                        "metrics": {
                            "propulsion": {"twr": 2.40},
                            "battery": {"soc_end": 0.40, "v_bus_min": 14.5},
                            "esc": {"i_max_a": 14.0},
                            "geometry": {"tip_clearance_m": 0.04},
                        },
                    },
                    {
                        "scenario_id": "climb",
                        "metrics": {
                            "propulsion": {"twr": 2.10},
                            "battery": {"soc_end": 0.12, "v_bus_min": 14.1},  # R2 FAIL
                            "esc": {"i_max_a": 18.0},
                            "geometry": {"tip_clearance_m": 0.04},
                        },
                    },
                ],
            },
        }
        unpacked_sc = load_judge_input(details_scenarios_payload)
        self.assertIsInstance(unpacked_sc, list)
        self.assertEqual(len(unpacked_sc), 2)

        reg = create_default_registry()
        with tempfile.TemporaryDirectory(prefix="r2fix_diag_") as td:
            base = Path(td)
            j_res_path = base / "judge_result.json"
            j_res_path.write_text(json.dumps(jr_wrapped, ensure_ascii=False), encoding="utf-8")
            j_sc_path = base / "judge_scenarios.json"
            j_sc_path.write_text(json.dumps(details_scenarios_payload, ensure_ascii=False), encoding="utf-8")

            # v15 diagram render --judge with JudgeResult wrapper produces real PASS (not NOT_RUN)
            out1 = base / "out_jr"
            buf1 = StringIO()
            with redirect_stdout(buf1):
                rc1 = v15.main(
                    ["diagram", "render", str(SAMPLE_UAV_FULL), "--judge", str(j_res_path), "--out", str(out1), "--json"],
                    registry=reg,
                )
            self.assertEqual(rc1, 0, buf1.getvalue())
            p1 = json.loads(buf1.getvalue())
            self.assertEqual(p1["judge_outcomes"]["R1"]["status"], "PASS")
            self.assertEqual(p1["judge_outcomes"]["R2"]["status"], "PASS")
            req_svg1 = (out1 / "views" / "RequirementView.svg").read_text(encoding="utf-8")
            self.assertIn("PASS", req_svg1)

            # v15 diagram render --judge with details.scenarios produces real FAIL on R2
            out2 = base / "out_sc"
            buf2 = StringIO()
            with redirect_stdout(buf2):
                rc2 = v15.main(
                    ["diagram", "render", str(SAMPLE_UAV_FULL), "--judge", str(j_sc_path), "--out", str(out2), "--json"],
                    registry=reg,
                )
            self.assertEqual(rc2, 0, buf2.getvalue())
            p2 = json.loads(buf2.getvalue())
            self.assertEqual(p2["judge_outcomes"]["R1"]["status"], "PASS")
            self.assertEqual(p2["judge_outcomes"]["R2"]["status"], "FAIL")

            # P0-5: --out=D:\mbse\week15\... AND repeated --out MUST both be blocked on v15 diagram & pack.dispatch_cli
            w15_out = str(WEEK16_DIR.parent / "week15" / "results" / "forbidden_golden")
            w14_out = str(WEEK16_DIR.parent / "week14" / "results" / "forbidden_build")

            for argv_bad in (
                ["diagram", "golden", f"--out={w15_out}"],
                ["diagram", "golden", "--out", str(base / "safe_first"), "--out", w15_out],
                ["diagram", "build-from-design", "dummy.json", f"--out={w14_out}"],
            ):
                ebuf = StringIO()
                with redirect_stderr(ebuf):
                    rc_bad = v15.main(argv_bad, registry=reg)
                self.assertNotEqual(rc_bad, 0, f"Must reject {argv_bad}")
                self.assertIn("week14/week15", ebuf.getvalue())

            # Direct StairClimberPack.dispatch_cli("diagram", ...) also blocks --out=... & repeated --out
            pack = StairClimberPack()
            ebuf_pack = StringIO()
            with redirect_stderr(ebuf_pack):
                rc_pack = pack.dispatch_cli("diagram", ["golden", f"--out={w15_out}"])
            self.assertNotEqual(rc_pack, 0)
            self.assertIn("week14/week15", ebuf_pack.getvalue())

            ebuf_pack2 = StringIO()
            with redirect_stderr(ebuf_pack2):
                rc_pack2 = pack.dispatch_cli("diagram", ["golden", "--out", str(base / "safe"), "--out", w15_out])
            self.assertNotEqual(rc_pack2, 0)
            self.assertIn("week14/week15", ebuf_pack2.getvalue())

    def test_03_p1_2_eids_policy_aware_pack_and_diagram_cli_autodiscovery(self) -> None:
        hook_called: list[str] = []

        def _custom_hook(view: EidsView) -> list[EidsValidationFinding]:
            hook_called.append(view.domain)
            return [
                EidsValidationFinding(
                    rule_id="EIDS-03",
                    severity="WARN",
                    target="uav.custom",
                    message="自定义 M2 物理钩子已执行",
                )
            ]

        policy = EidsProjectionPolicy(
            field_catalog={
                "dryMassKg": FieldCatalogEntry("dryMassKg", "机架干重M2", "kg", is_core=True),
            },
            metric_aliases={"esc.i_max_a": "sim.esc_peak_current"},
            domain_hooks=(_custom_hook,),
        )

        class _PolicyUavPack:
            def __init__(self) -> None:
                self._desc = PackDescriptor(
                    domain_id="uav_m2_stub",
                    display_name="M2 策略测试包",
                    pack_version="0.1.0",
                    description="验证 EidsPolicyAwarePack 与 diagram_cli 自动发现",
                    supported_commands=("status",),
                    capabilities=PackCapabilities(studio_backend="mbse_core"),
                )

            @property
            def descriptor(self) -> PackDescriptor:
                return self._desc

            @property
            def domain_id(self) -> str:
                return self._desc.domain_id

            @property
            def pack_version(self) -> str:
                return self._desc.pack_version

            def get_eids_policy(self) -> EidsProjectionPolicy:
                return policy

            def new_project(self, project_dir: Path, *, source: Path | None = None, need: str = "", **kwargs) -> Path:
                return project_dir

            def dispatch_cli(self, command: str, argv: list[str], *, project_dir: Path | None = None) -> int:
                return 0

            def launch_chat(self, project_dir: Path | None = None, argv: list[str] | None = None) -> int:
                return 0

            def read_spec(self, project_dir: Path, **kwargs) -> SpecReadResult:
                return SpecReadResult(status="ok", project_dir=project_dir)

            def preflight(self, project_dir: Path, **kwargs) -> PreflightResult:
                return PreflightResult(status="PASS")

            def build_design_prompt(self, project_dir: Path, **kwargs) -> DesignPromptResult:
                return DesignPromptResult(status="ok", project_dir=project_dir)

            def derive_parameters(self, project_dir: Path, **kwargs) -> DerivationResult:
                return DerivationResult(status="ok")

            def build_sysml(self, project_dir: Path, **kwargs) -> SysmlBuildResult:
                return SysmlBuildResult(status="ok", sysml_path=project_dir / "model.sysml", parse_mode="SLL", ir_kind="generic")

            def build_eids(self, project_dir: Path, **kwargs) -> EidsResult:
                return EidsResult(status="PASS")

            def assemble_modelica(self, project_dir: Path, **kwargs) -> ModelicaAssembleResult:
                return ModelicaAssembleResult(status="PASS")

            def judge(self, project_dir: Path, **kwargs) -> JudgeResult:
                return JudgeResult(status="NOT_RUN")

            def diagnose(self, project_dir: Path, **kwargs) -> DiagnoseResult:
                return DiagnoseResult(status="ok")

        stub_pack = _PolicyUavPack()
        self.assertIsInstance(stub_pack, EidsPolicyAwarePack)

        reg = DomainRegistry()
        reg.register(StairClimberPack())
        reg.register(stub_pack)

        with tempfile.TemporaryDirectory(prefix="r2fix_m2_seam_") as td:
            base = Path(td)
            pdir = base / "uav_proj"
            pdir.mkdir()
            write_project_manifest(pdir, domain="uav_m2_stub", pack_version="0.1.0", overwrite=True)
            (pdir / "model.sysml").write_text(SAMPLE_UAV_FULL.read_text(encoding="utf-8"), encoding="utf-8")
            # Place judge.json (using alias key sim.esc_peak_current) & layout.json inside project dir
            (pdir / "judge.json").write_text(
                json.dumps(
                    {
                        "metrics_by_key": {
                            "propulsion.twr": 2.5,
                            "battery.soc_end": 0.42,
                            "battery.v_bus_min": 14.8,
                            "sim.esc_peak_current": 16.5,
                            "geometry.tip_clearance_m": 0.05,
                        }
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (pdir / "layout.json").write_text(
                json.dumps({"views": {"GeneralView": {"nodes": {"pkg_Mission": {"x": 2850, "y": 40}}}}}),
                encoding="utf-8",
            )

            out_dir = base / "rendered"
            buf = StringIO()
            with redirect_stdout(buf):
                rc = v15.main(["diagram", "render", str(pdir), "--out", str(out_dir), "--json"], registry=reg)
            self.assertEqual(rc, 0, buf.getvalue())
            res = json.loads(buf.getvalue())
            # Auto-discovered layout.json override applied cleanly in GeneralView.svg
            gen_svg = (out_dir / "views" / "GeneralView.svg").read_text(encoding="utf-8")
            self.assertIn('x="2850"', gen_svg)
            # Auto-discovered judge.json + metric_aliases resolved R4 -> PASS
            self.assertEqual(res["judge_outcomes"]["R4"]["status"], "PASS")
            # Auto-applied field_catalog zh label present in preview HTML GridView
            html = (out_dir / "preview.html").read_text(encoding="utf-8")
            self.assertIn("机架干重M2", html)
            # Domain hook ran via EidsPolicyAwarePack
            self.assertEqual(hook_called, ["uav_m2_stub"])
            self.assertTrue(
                any(f["rule_id"] == "EIDS-03" for f in res["eids_summary"]["findings"])
            )

    def test_04_p1_1_p1_5_p1_6_crlf_sha_symmetric_fanin_narrow_legend_and_mission_tree(self) -> None:
        # 1) P1-1: Windows CRLF model.sysml produces identical source_sha256 to raw disk read_bytes()
        pack = StairClimberPack()
        with tempfile.TemporaryDirectory(prefix="r2fix_crlf_") as td:
            cdir = Path(td) / "car_crlf"
            pack.new_project(cdir, source=TEMPLATE_XLSX, need="CRLF 哈希一致性测试")
            sb = pack.build_sysml(
                cdir,
                design_path=GOLDEN_ASYM2 / "确认设计.json",
                manifest_path=GOLDEN_ASYM2 / "manifest.json",
                package_name="CarCrlfHashTest",
                render=False,
            )
            self.assertEqual(sb.status, "ok")
            sysml_p = cdir / "model.sysml"
            lf_text = sysml_p.read_text(encoding="utf-8").replace("\r\n", "\n")
            crlf_bytes = lf_text.replace("\n", "\r\n").encode("utf-8")
            sysml_p.write_bytes(crlf_bytes)
            disk_sha = hashlib.sha256(sysml_p.read_bytes()).hexdigest()

            er = pack.build_eids(cdir)
            self.assertEqual(er.error_count, 0, er.details)
            view = EidsView.from_dict(er.details["eids_view"])
            self.assertEqual(view.meta["source_sha256"], disk_sha)
            chk = check_eids_view(view, attach=False, expected_source_sha256=disk_sha)
            self.assertEqual(chk.error_count, 0, chk.findings)

        # 2) P1-5a: checker.py detects multi-source fan-in even for reversed `connect in to out` interfaces
        sym_view = EidsView(
            domain="test_sym",
            units=[
                EidsUnit("src1", "S1", "Src", "源1"),
                EidsUnit("src2", "S2", "Src", "源2"),
                EidsUnit("sink", "D1", "Sink", "汇1"),
            ],
            ports=[
                EidsPort("src1.outP", "src1", "outP", "PwrOut", direction="out"),
                EidsPort("src2.outP", "src2", "outP", "PwrOut", direction="out"),
                EidsPort("sink.inP", "sink", "inP", "PwrIn", direction="in"),
            ],
            interfaces=[
                # Reversed order: `connect sink.inP to src1.outP` & `connect sink.inP to src2.outP`
                EidsInterface("IF1", "IF1", "if1", "PwrIf", "sink", "inP", "src1", "outP"),
                EidsInterface("IF2", "IF2", "if2", "PwrIf", "sink", "inP", "src2", "outP"),
            ],
        )
        chk_sym = check_eids_view(sym_view, attach=False)
        self.assertEqual(chk_sym.error_count, 0)
        self.assertTrue(
            any(
                f.rule_id == "EIDS-02"
                and f.severity == "WARN"
                and f.target == "sink.inP"
                and "多源并接" in f.message
                for f in chk_sym.findings
            ),
            chk_sym.findings,
        )

        # 3) P1-5b: narrow canvas SVG expands width to fit Chinese legend with zero right-border overflow
        n_narrow = AbsNode("n1", "unit:n1", None, 10, 10, 10, 10, 120, 60, False, 0)
        e_spec = ViewEdge("e1", "iface:e1", "n1", "n1", "power_bus", "IF1")
        e_narrow = AbsEdge(
            "e1", "iface:e1", "root", "n1", "n1",
            sections=[AbsEdgeSection("s0", [(130, 40), (180, 40)])],
            labels=[],
            spec=e_spec,
        )
        pv_narrow = PositionedView(
            "InterconnectionView", "IBD", "ibd Narrow", "RIGHT",
            200.0, 120.0, 1, "0.12.2", "1",
            nodes={"n1": n_narrow}, node_order=["n1"], ports={}, edges=[e_narrow],
        )
        b_narrow = verify_svg_bounds(pv_narrow)
        self.assertTrue(b_narrow["all_in_bounds"], b_narrow)
        # IBD Chinese legend requires > 600px width, so total_w must expand beyond default 600.0
        self.assertGreater(b_narrow["viewbox"][2], 600.0)
        svg_narrow = render_view_svg(pv_narrow)
        ET.fromstring(svg_narrow)

        # 4) P1-6: browser_view includes pkg:Mission (and any other parameter packages)
        ir_full = extract_generic_ir(SAMPLE_UAV_FULL.read_text(encoding="utf-8"))
        bundle = build_generic_views(ir_full)
        assert bundle.browser_view is not None
        child_ids = [c.sysml_id for c in bundle.browser_view.children]
        self.assertIn("pkg:Mission", child_ids)
        mission_node = next(c for c in bundle.browser_view.children if c.sysml_id == "pkg:Mission")
        mission_attr_ids = [ch.sysml_id for ch in mission_node.children]
        self.assertIn("attr:Mission.payloadMassKg", mission_attr_ids)

        # Multi-package parameter tree check (Mission + Environment)
        dual_pkg_src = """package DualParamPkg {
            private import ScalarValues::*;
            package Mission {
                attribute payloadMassKg : Real = 0.5;
            }
            package Environment {
                attribute airDensity : Real = 1.225;
            }
            package Vehicle {
                part def Unit { attribute massKg : Real = 1.0; }
                part def Sys { part <U1> u1 : Unit; }
            }
        }"""
        b_dual = build_generic_views(extract_generic_ir(dual_pkg_src), include_requirements=False, include_grid=False)
        assert b_dual.browser_view is not None
        dual_ids = [c.sysml_id for c in b_dual.browser_view.children]
        self.assertIn("pkg:Mission", dual_ids)
        self.assertIn("pkg:Environment", dual_ids)


if __name__ == "__main__":
    unittest.main()
