"""S2-A0 unit tests covering G1 (front-half CLI base), G2 (templates), G11 (ASCII OMC path),
and G3 (Asym2 V13Planar 35-param generation, guardrails, and Chinese-project evidence).
"""

from __future__ import annotations

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

import v14
from v14_core import v13_chat, v13_project_cli, v14_project_base, v14_workflow
from v14_core.design_request import prepare_preview
from v14_core.v14_workflow import (
    check_v14_sources,
    confirm_v14_project,
    generate_v14_modelica,
    parse_v14_project,
    run_v14_omc_pipeline,
)
from v14_sysml.builder import build_from_design
from v14_sysml.extractor import extract_ir
from v14_sysml.judge_overlay import evaluate_judge_overlay
from v14_sysml.parser import parse_sysml
from v14_sysml.patcher import PatchEdit, patch_project_files
from v14_sysml.sync_engine import _V13_PLANAR_PARAM_KEYS, sync_project

WEEK15_DIR = Path(__file__).resolve().parent.parent
GOLDEN_ASYM2 = WEEK15_DIR / "tests" / "fixtures" / "golden_designs" / "asym2_planar"
ASYM2_LIVE_PROJECT = WEEK15_DIR / "projects" / "Asym2_S2A0中文回归"


def _build_asym2_in_dir(pdir: Path) -> None:
    pdir.mkdir(parents=True, exist_ok=True)
    design_data = json.loads((GOLDEN_ASYM2 / "确认设计.json").read_text(encoding="utf-8-sig"))
    manifest_data = json.loads((GOLDEN_ASYM2 / "manifest.json").read_text(encoding="utf-8-sig"))
    res = build_from_design(design_data, manifest_data, package_name="Asym2PlanarVehicle")
    assert res.status == "ok" and res.sysml_text is not None and res.audit is not None
    (pdir / "确认设计.json").write_text(
        json.dumps(design_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (pdir / "model.sysml").write_text(res.sysml_text, encoding="utf-8")
    (pdir / "spec_audit.json").write_text(
        json.dumps(res.audit.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


class TestS2A0FoundationAndPlanar(unittest.TestCase):
    def test_g1_cli_cmd_env_and_week15_paths(self) -> None:
        # 1. cli_cmd defaults to .\v14.ps1 (Windows) / v14, respects V14_CLI_CMD, ignores V13_CLI_CMD
        with mock.patch.dict(os.environ, {"V13_CLI_CMD": r".\v13.ps1"}, clear=False):
            os.environ.pop("V14_CLI_CMD", None)
            expected_default = r".\v14.ps1" if os.name == "nt" else "v14"
            self.assertEqual(v13_project_cli.cli_cmd(), expected_default)

        with mock.patch.dict(os.environ, {"V14_CLI_CMD": "custom-v14"}, clear=False):
            self.assertEqual(v13_project_cli.cli_cmd(), "custom-v14")

        # 2. All base paths point strictly inside week15 (never week14)
        self.assertEqual(v14_project_base.ROOT.resolve(), WEEK15_DIR.resolve())
        self.assertEqual(v14_project_base.PROJECTS.resolve(), (WEEK15_DIR / "projects").resolve())
        self.assertEqual(v13_project_cli.ROOT.resolve(), WEEK15_DIR.resolve())
        self.assertTrue(v14_project_base.TEMPLATE_V2.is_file())
        self.assertTrue(v14_project_base.RULES.is_file())

        # 3. v13_chat no longer fails on missing `v13` module
        self.assertIs(v13_chat._v13_module(), v14_project_base)

        # 4. project_path rejects traversal & reserved names; resolve_project_dir handles names & paths
        for bad in ("", " ", ".", "..", "a/b", r"a\b", "CON", "C:proj"):
            with self.assertRaises(ValueError):
                v14_project_base.project_path(bad)

        resolved_name = v14_project_base.resolve_project_dir("示例中文项目")
        self.assertEqual(resolved_name, v14_project_base.PROJECTS / "示例中文项目")
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(v14_project_base.resolve_project_dir(td), Path(td))

        # 5. v14.py parser exposes all G1 front-half commands + build-sysml
        parser = v14.build_parser()
        sub_choices = parser._subparsers._group_actions[0].choices  # type: ignore[union-attr]
        for cmd in ("doctor", "status", "authorize", "new", "read", "preview", "design", "correct-design", "build-sysml"):
            self.assertIn(cmd, sub_choices)

    def test_g2_templates_and_projects_dir_present(self) -> None:
        self.assertTrue((WEEK15_DIR / "projects").is_dir())
        required_files = [
            WEEK15_DIR / "outputs" / "正式规格表" / "爬楼小车规格表-V2.xlsx",
            WEEK15_DIR / "outputs" / "导师演示_Asym2留空V2" / "Asym2_精准对标_V2（保底备用）.xlsx",
            WEEK15_DIR / "outputs" / "导师演示_Asym2留空V2" / "Asym2_精准对标_任务需求.txt",
            WEEK15_DIR / "outputs" / "导师演示_Asym2留空V2" / "Asym2_留空发挥_V2.xlsx",
            WEEK15_DIR / "outputs" / "导师演示_Asym2留空V2" / "Asym2_留空发挥_任务需求.txt",
            WEEK15_DIR / "outputs" / "新拟参数表_四轮极简留空V2" / "四轮巡检_极简留空_V2.xlsx",
            WEEK15_DIR / "outputs" / "新拟参数表_四轮极简留空V2" / "四轮巡检_极简留空_任务需求.txt",
        ]
        for fpath in required_files:
            self.assertTrue(fpath.is_file(), f"缺少 G2 复制文件：{fpath}")

    def test_g1_front_half_new_read_preview_authorize_offline(self) -> None:
        src_xlsx = WEEK15_DIR / "outputs" / "导师演示_Asym2留空V2" / "Asym2_精准对标_V2（保底备用）.xlsx"
        src_need = (WEEK15_DIR / "outputs" / "导师演示_Asym2留空V2" / "Asym2_精准对标_任务需求.txt").read_text(encoding="utf-8-sig")

        with tempfile.TemporaryDirectory(prefix="v14_g1_front_") as td:
            proj = Path(td) / "中文建项测试"
            v14_project_base.new_project(proj, src_xlsx, src_need)
            self.assertTrue((proj / "规格填写.xlsx").is_file())
            self.assertTrue((proj / "任务需求.txt").is_file())

            record_dir = v14_project_base.prepare_input(proj, show_next=False, show_notices=False)
            self.assertTrue((record_dir / "设计输入.json").is_file())

            rc_prev = prepare_preview(record_dir, v14_project_base.TEMPLATE, v14_project_base.FORM)
            self.assertEqual(rc_prev, 0)
            preview_dir, req_sha = v13_project_cli.resolve_preview_id(record_dir, None)
            self.assertTrue((preview_dir / "待发请求.json").is_file())
            self.assertEqual(len(req_sha), 64)

            auth_args = argparse.Namespace(
                model=None,
                requests=40,
                repairs=3,
                single_input=600000,
                max_output=None,
                timeout=1800,
                fee="2.00",
                hours=72.0,
                parse_limit=6,
                compile_limit=6,
                simulate_limit=6,
                parse_timeout=180,
                compile_timeout=600,
                simulate_timeout=900,
                proposal=None,
                reason="",
                approval_note="批准",
                yes=True,
                force=False,
            )
            rc_auth = v13_project_cli.run_authorize(auth_args, proj)
            self.assertEqual(rc_auth, 0)
            shared = json.loads((proj / "执行授权" / "共享预算.json").read_text(encoding="utf-8"))
            self.assertTrue(shared["编号"].startswith("v14-"))
            self.assertEqual(shared["状态"], "已批准")
            self.assertIn("v14 authorize", shared["依据说明"])

    def test_g11_ascii_omc_work_dir_and_verified_copyback_for_chinese_project(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v14_g11_root_") as td:
            td_path = Path(td)
            proj = td_path / "中文项目_G11回归"
            fake_work_root = td_path / "omc_work_ascii"
            _build_asym2_in_dir(proj)

            c_rec = confirm_v14_project(proj, actor="qa_g11")
            self.assertEqual(c_rec["status"], "CONFIRMED")
            g_rec = generate_v14_modelica(proj)
            self.assertEqual(g_rec["status"], "PASS", g_rec)

            observed_compile_dirs: list[Path] = []
            observed_sim_dirs: list[Path] = []
            csv_payload = b"time,xBody,zBody\n0.0,0.0,0.1295\n300.0,16.0,0.1295\n"
            csv_digest = sha256(csv_payload).hexdigest()

            def _fake_compile(build_dir: Path, contents, manifest, cap, deadline):
                observed_compile_dirs.append(build_dir)
                self.assertTrue(str(build_dir.resolve()).isascii(), f"compile dir must be ASCII: {build_dir}")
                (build_dir / "compile.stdout.log").write_text("__V13_OMC__=OpenModelica v1.25.7\n", encoding="utf-8")
                (build_dir / "compile.stderr.log").write_text("", encoding="utf-8")
                (build_dir / "build.mos").write_text("// fake build\n", encoding="ascii")
                (build_dir / "model_init.xml").write_text("<fmiModelDescription/>\n", encoding="utf-8")
                exe = build_dir / "model.exe"
                exe.write_bytes(b"fake-exe")
                return {
                    "status": "PASS",
                    "executable": str(exe),
                    "omc_version": "OpenModelica v1.25.7 (mock)",
                    "msl_version": "4.0.0",
                    "compiled_parameter_readback": {"status": "PASS"},
                    "compiled_settings_readback": {"status": "PASS"},
                    "omc_error_lines": [],
                    "process": {"returncode": 0},
                }

            def _fake_sim(work: Path, build: Path, exe: Path, attempt, manifest, cap, deadline):
                observed_sim_dirs.append(build)
                self.assertTrue(str(build.resolve()).isascii(), f"sim dir must be ASCII: {build}")
                csv_file = build / "run-01_res.csv"
                csv_file.write_bytes(csv_payload)
                (build / "simulation.stdout.log").write_text("LOG_SUCCESS | Simulation finished.\n", encoding="utf-8")
                (build / "simulation.stderr.log").write_text("", encoding="utf-8")
                return {
                    "status": "PASS",
                    "csv_path": str(csv_file),
                    "csv_sha256": csv_digest,
                    "process": {"returncode": 0},
                }

            readback_paths: list[Path] = []

            def _fake_read_csv(path: Path, expected_digest: str, manifest, *, asym2: bool = False):
                readback_paths.append(Path(path))
                self.assertEqual(expected_digest, csv_digest)
                return {"status": "PASS", "csv_path": str(path), "csv_sha256": expected_digest}

            def _fake_read_rows(path: Path, expected_digest: str, manifest):
                self.assertEqual(Path(path), readback_paths[-1])
                return [{"time": 0.0}], None

            def _fake_interpret(rows, manifest, run_problems):
                return {
                    "analysis_status": "PASS",
                    "task": {"conclusion": "完成"},
                    "credibility": {"status": "通过", "problems": []},
                }

            fake_omc = td_path / "fake_omc.exe"
            fake_omc.write_bytes(b"")

            # Even if caller passes a non-ASCII work_dir, G11 MUST redirect it to pure ASCII!
            non_ascii_hint = proj / "omc_runs" / "中文临时目录"
            with (
                mock.patch.object(v14_workflow, "V14_OMC_WORK_ROOT", fake_work_root),
                mock.patch.object(v14_workflow.tools, "find_omc", return_value=fake_omc),
                mock.patch.object(v14_workflow.server, "compile_model", side_effect=_fake_compile),
                mock.patch.object(v14_workflow.server, "simulate_model", side_effect=_fake_sim),
                mock.patch.object(v14_workflow.server, "read_csv", side_effect=_fake_read_csv),
                mock.patch.object(v14_workflow.traj, "read_rows", side_effect=_fake_read_rows),
                mock.patch.object(v14_workflow.traj, "collect_run_problems", return_value=[]),
                mock.patch.object(v14_workflow.traj, "interpret", side_effect=_fake_interpret),
            ):
                receipt = run_v14_omc_pipeline(proj, work_dir=non_ascii_hint)

            self.assertEqual(receipt["status"], "PASS", receipt)
            self.assertTrue(receipt["omc_work_dir_is_ascii"])
            self.assertTrue(receipt["work_dir_ascii_redirected"])
            self.assertTrue(receipt["csv_copy_verified"])
            self.assertEqual(len(observed_compile_dirs), 1)
            self.assertEqual(len(observed_sim_dirs), 1)

            # CSV path in BOTH omc_run_receipt.json and judge.json MUST point inside proj/omc_runs/
            local_csv = Path(receipt["csv_path"])
            self.assertTrue(local_csv.is_file())
            self.assertTrue(local_csv.resolve().is_relative_to((proj / "omc_runs").resolve()))
            self.assertEqual(sha256(local_csv.read_bytes()).hexdigest(), csv_digest)
            self.assertEqual(readback_paths[0].resolve(), local_csv.resolve())

            judge_saved = json.loads((proj / "judge.json").read_text(encoding="utf-8"))
            self.assertEqual(Path(judge_saved["v14_binding"]["csv_path"]).resolve(), local_csv.resolve())
            self.assertEqual(judge_saved["v14_binding"]["csv_sha256"], csv_digest)

            logs_summary = Path(receipt["logs_summary_path"])
            self.assertTrue(logs_summary.is_file())
            summary_obj = json.loads(logs_summary.read_text(encoding="utf-8"))
            self.assertTrue(summary_obj["omc_work_dir_is_ascii"])
            self.assertTrue(summary_obj["copied_artifacts"]["run-01_res.csv"]["verified"])

            # Delete ASCII work dir completely -> project-local CSV copy MUST remain intact & self-contained!
            shutil.rmtree(fake_work_root)
            self.assertTrue(local_csv.is_file())
            self.assertEqual(sha256(local_csv.read_bytes()).hexdigest(), csv_digest)

    def test_g3_asym2_planar_35_params_and_both_safety_guardrails(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v14_g3_asym2_") as td:
            proj = Path(td) / "Asym2_单测中文目录"
            _build_asym2_in_dir(proj)

            c_rec = confirm_v14_project(proj, actor="qa_g3")
            self.assertEqual(c_rec["status"], "CONFIRMED")
            self.assertFalse((proj / "model.mo").exists())

            sysml_before = (proj / "model.sysml").read_bytes()
            g_rec = generate_v14_modelica(proj)
            self.assertEqual(g_rec["status"], "PASS", g_rec)
            self.assertTrue(g_rec["sysml_untouched"])
            self.assertEqual((proj / "model.sysml").read_bytes(), sysml_before)
            self.assertEqual(g_rec["version_id"], "v1")
            self.assertEqual(g_rec["backend"], "V13Planar")

            # Manifest must contain the EXACT 35 V13Planar parameters (no leaked pitchInertia/axleZFront/etc.)
            manifest = json.loads((proj / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(set(manifest["parameters"].keys()), set(_V13_PLANAR_PARAM_KEYS))
            self.assertEqual(len(manifest["parameters"]), 35)
            self.assertIsInstance(manifest["parameters"]["stepCount"], int)

            chk = check_v14_sources(proj)
            self.assertEqual(chk["status"], "PASS", chk["issues"])
            self.assertEqual(chk["control_gate"]["status"], "PASS")
            self.assertEqual(chk["three_way_consistency"]["status"], "PASS")
            parsed = parse_v14_project(proj)
            self.assertEqual(parsed["status"], "PASS")

            # Guardrail 1: @Locked frictionMu=0.85 blocked without unlock, allowed with unlock
            pr_block = patch_project_files(
                proj,
                [PatchEdit.attribute("frontMain.frictionMu", 0.75)],
                unlock_confirmed=False,
            )
            self.assertEqual(pr_block.status, "locked_confirmation_required")
            self.assertEqual((proj / "model.sysml").read_bytes(), sysml_before)

            pr_unlock = patch_project_files(
                proj,
                [PatchEdit.attribute("frontMain.frictionMu", 0.75)],
                unlock_confirmed=True,
            )
            self.assertEqual(pr_unlock.status, "ok", pr_unlock.errors)
            self.assertIn("frictionMu = 0.75", (proj / "model.sysml").read_text(encoding="utf-8"))

            # Guardrail 2: Breaking front/rear main wheel radius symmetry MUST NOT silently switch backend
            mo_before = (proj / "model.mo").read_bytes()
            pr_asym = patch_project_files(
                proj,
                [PatchEdit.attribute("frontMain.radius", 0.14)],
                unlock_confirmed=True,
                allow_planar_symmetry_break=True,
            )
            self.assertEqual(pr_asym.status, "ok", pr_asym.errors)
            self.assertTrue(pr_asym.backend_switch_needed)

            sr = sync_project(proj, confirm_backend_switch=False)
            self.assertEqual(sr.status, "backend_switch_confirmation_required")
            self.assertEqual(sr.current_backend, "V13Planar")
            self.assertEqual(sr.suggested_backend, "V13MultiBody")
            self.assertEqual((proj / "model.mo").read_bytes(), mo_before)
            self.assertIn('backend = "V13Planar"', (proj / "model.sysml").read_text(encoding="utf-8"))

    def test_g3_real_asym2_chinese_project_evidence_and_overlay(self) -> None:
        if not (ASYM2_LIVE_PROJECT / "judge.json").is_file():
            self.skipTest("尚未运行真实 Asym2_S2A0中文回归 仿真证据")

        receipt = json.loads((ASYM2_LIVE_PROJECT / "omc_run_receipt.json").read_text(encoding="utf-8"))
        judge = json.loads((ASYM2_LIVE_PROJECT / "judge.json").read_text(encoding="utf-8"))

        self.assertEqual(receipt["status"], "PASS")
        self.assertEqual(receipt["analysis_status"], "PASS")
        self.assertEqual(receipt["task_conclusion"], "完成")
        self.assertTrue(receipt["omc_work_dir_is_ascii"])
        self.assertTrue(receipt["csv_copy_verified"])
        self.assertEqual(receipt["compiled_parameter_readback"], "PASS")
        self.assertEqual(receipt["compiled_settings_readback"], "PASS")
        self.assertEqual(receipt["readback_status"], "PASS")

        csv_p = Path(receipt["csv_path"])
        self.assertTrue(csv_p.is_file())
        self.assertTrue(csv_p.resolve().is_relative_to((ASYM2_LIVE_PROJECT / "omc_runs").resolve()))
        self.assertEqual(Path(judge["v14_binding"]["csv_path"]).resolve(), csv_p.resolve())

        up_t = judge["events"]["ascent"]["exit_geometry"]["time_s"]
        down_t = judge["events"]["descent"]["whole_vehicle_exit"]["time_s"]
        self.assertAlmostEqual(up_t, 44.04, delta=0.05)
        self.assertAlmostEqual(down_t, 66.27, delta=0.05)

        cred = judge["credibility"]
        self.assertEqual(cred["status"], "通过")
        self.assertEqual(cred["problems"], [])
        self.assertLessEqual(max(v["value"] for v in cred["intrusion_by_wheel"].values()), 1e-7)
        self.assertLessEqual(max(v["value"] for v in cred["penetration_by_wheel"].values()), 0.20)
        self.assertLessEqual(cred["integrated_energy_residual_ratio"]["value"], 0.01)

        ir = extract_ir(parse_sysml((ASYM2_LIVE_PROJECT / "model.sysml").read_text(encoding="utf-8-sig")))
        overlay = evaluate_judge_overlay(ir, judge)
        self.assertEqual(overlay.fail_count, 0)
        self.assertEqual(overlay.not_run_count, 0)
        self.assertEqual(overlay.pass_count, 4)


if __name__ == "__main__":
    unittest.main()
