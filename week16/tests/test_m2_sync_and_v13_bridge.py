"""M2 tests for deterministic numeric sync, V13 physics/control gates, Section 8 contracts & v1->v2 lineage."""

from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
import tempfile
import unittest

from v14_core.design_contract import assess_design
from v14_core.source_gate import check_three_way_evaluated_consistency
from v14_core.v14_workflow import (
    check_v14_sources,
    confirm_v14_project,
    generate_v14_modelica,
)
from v14_sysml.patcher import PatchEdit, patch_project_files
from v14_sysml.sync_engine import sync_project

WEEK15_DIR = Path(__file__).resolve().parent.parent
GOLDEN_OUT = WEEK15_DIR / "outputs" / "m1-golden"
GOLDEN_FIX = WEEK15_DIR / "tests" / "fixtures" / "golden_designs"
REF_MO = WEEK15_DIR / "tests" / "fixtures" / "v13_reference_mo"


def _seed_project(dst: Path, slug: str, *, include_mo: bool = True, include_manifest: bool = True) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    shutil.copy2(GOLDEN_OUT / slug / "model.sysml", dst / "model.sysml")
    shutil.copy2(GOLDEN_OUT / slug / "spec_audit.json", dst / "spec_audit.json")
    shutil.copy2(GOLDEN_FIX / slug / "确认设计.json", dst / "确认设计.json")
    if include_manifest:
        shutil.copy2(GOLDEN_FIX / slug / "manifest.json", dst / "manifest.json")
    if include_mo and (REF_MO / f"{slug}_model.mo").is_file():
        shutil.copy2(REF_MO / f"{slug}_model.mo", dst / "model.mo")


class TestM2SyncAndV13Bridge(unittest.TestCase):
    def test_section8_confirm_locks_hashes_only_and_generate_never_rewrites_sysml(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)
            _seed_project(pdir, "four_wheel", include_mo=False, include_manifest=False)

            # generate before confirm MUST fail
            g_early = generate_v14_modelica(pdir, control_source_mo=REF_MO / "four_wheel_model.mo")
            self.assertEqual(g_early["status"], "FAIL")
            self.assertFalse((pdir / "model.mo").exists())

            # confirm locks ONLY model.sysml + spec_audit.json SHA-256 and creates NO model.mo
            c_rec = confirm_v14_project(pdir, actor="qa_tester", note="v1 baseline")
            self.assertEqual(c_rec["status"], "CONFIRMED")
            self.assertFalse(c_rec["code_generated"])
            self.assertFalse((pdir / "model.mo").exists())
            self.assertEqual(c_rec["sysml_sha256"], sha256((pdir / "model.sysml").read_bytes()).hexdigest())
            self.assertEqual(c_rec["spec_audit_sha256"], sha256((pdir / "spec_audit.json").read_bytes()).hexdigest())

            # generate produces model.mo from confirmed SysML and NEVER rewrites model.sysml
            sysml_before = (pdir / "model.sysml").read_bytes()
            g_rec = generate_v14_modelica(pdir, control_source_mo=REF_MO / "four_wheel_model.mo")
            self.assertEqual(g_rec["status"], "PASS", g_rec)
            self.assertTrue(g_rec["sysml_untouched"])
            self.assertEqual((pdir / "model.sysml").read_bytes(), sysml_before)
            self.assertTrue((pdir / "model.mo").is_file())

            # check-sources validates confirmed SysML + 3-way evaluated consistency + control gate
            chk = check_v14_sources(pdir)
            self.assertEqual(chk["status"], "PASS", chk["issues"])
            self.assertTrue(chk["confirm_binding"]["matched"])
            self.assertEqual(chk["three_way_consistency"]["comparison_mode"], "evaluated")

    def test_numeric_sync_recomputes_chassis_net_mass_steiner_inertia_and_derives_v2(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)
            _seed_project(pdir, "four_wheel", include_mo=True, include_manifest=True)
            confirm_v14_project(pdir, actor="qa")
            # Simulate existing v1 judge evidence so sync MUST derive v2 and NEVER touch v1
            (pdir / "judge.json").write_text('{"analysis_status": "PASS", "task": {"conclusion": "完成"}}\n', encoding="utf-8")
            v1_sysml_before = (pdir / "versions" / "v1" / "model.sysml").read_bytes()

            # Patch frontPair.wheelMass from 4.0 -> 4.5 (updates formula wheelInertia & Steiner net chassis params)
            pr = patch_project_files(pdir, [PatchEdit.attribute("frontPair.wheelMass", 4.5)])
            self.assertEqual(pr.status, "ok", pr.errors)

            sr = sync_project(pdir)
            self.assertEqual(sr.status, "ok", sr.issues)
            self.assertEqual(sr.version_id, "v2")
            self.assertEqual(sr.parent_version, "v1")
            self.assertTrue(sr.derived_new_version)

            # v1 MUST remain untouched
            self.assertEqual((pdir / "versions" / "v1" / "model.sysml").read_bytes(), v1_sysml_before)
            self.assertTrue((pdir / "versions" / "v2" / "model.mo").is_file())
            self.assertTrue((pdir / "versions" / "v2" / "version_meta.json").is_file())

            # Verify dynamic recomputation of chassisMass, chassisCmX, frontPair_wheelInertia!
            self.assertAlmostEqual(sr.derived_chassis_params["chassisMass"], 26.5, places=6)
            self.assertNotAlmostEqual(sr.derived_chassis_params["chassisCmX"], 0.0, places=5)
            self.assertIn("frontPair_wheelInertia", sr.evaluated_expressions)
            self.assertAlmostEqual(sr.evaluated_expressions["frontPair_wheelInertia"]["evaluated"], 0.09, places=9)

            # Verify all 4 post-sync gates PASS
            for gate_key in ("syntax", "semantic_and_orphan", "three_way_consistency", "control_gate"):
                self.assertEqual(sr.gates[gate_key]["status"], "PASS")

            # Tampering with model.mo parameter MUST be caught by 3-way evaluated consistency!
            tampered_mo, n_rep = re.subn(
                r"(parameter\s+Real\s+frontPair_wheelInertia\s*=\s*)[^;]+;",
                r"\g<1>0.55;",
                (pdir / "model.mo").read_text(encoding="utf-8"),
                count=1,
            )
            self.assertEqual(n_rep, 1)
            chk_bad = check_three_way_evaluated_consistency(
                (pdir / "model.sysml").read_text(encoding="utf-8"),
                json.loads((pdir / "derived_design.json").read_text(encoding="utf-8")),
                tampered_mo,
                requirements=json.loads((pdir / "manifest.json").read_text(encoding="utf-8")),
                audit=json.loads((pdir / "spec_audit.json").read_text(encoding="utf-8")),
            )
            self.assertEqual(chk_bad["status"], "FAIL")
            self.assertTrue(any(m["parameter"] == "frontPair_wheelInertia" for m in chk_bad["mismatches"]))

    def test_rated_servo_gain_recalculation_on_m5_arm_slider(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)
            _seed_project(pdir, "m5_arm_slider", include_mo=True, include_manifest=True)
            # Modify extension.maxForce (300 -> 480; locked in m5_arm_slider -> unlock_confirmed=True)
            pr_blocked = patch_project_files(pdir, [PatchEdit.attribute("extension.maxForce", 480.0)], unlock_confirmed=False)
            self.assertEqual(pr_blocked.status, "locked_confirmation_required")
            pr = patch_project_files(pdir, [PatchEdit.attribute("extension.maxForce", 480.0)], unlock_confirmed=True)
            self.assertEqual(pr.status, "ok", pr.errors)

            sr = sync_project(pdir, servo_gain_policy="rated_v1")
            self.assertEqual(sr.status, "ok", sr.issues)
            manifest = json.loads((pdir / "manifest.json").read_text(encoding="utf-8"))
            # rated_v1: kv = 1.25 * 480 / 0.12 = 5000.0
            self.assertAlmostEqual(manifest["parameters"]["extension_kv"], 5000.0, places=4)
            self.assertIn("parameter Real extension_kv = 5000.0;", (pdir / "model.mo").read_text(encoding="utf-8"))

    def test_physics_redline_blocks_invalid_mass_or_bury(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)
            _seed_project(pdir, "four_wheel", include_mo=True, include_manifest=True)
            mo_before = (pdir / "model.mo").read_bytes()

            # Set bodyMass = 5.0 kg (< 8.0 kg wheel sum -> negative chassis net mass)
            pr = patch_project_files(pdir, [PatchEdit.attribute("chassis.bodyMass", 5.0)])
            self.assertEqual(pr.status, "ok", pr.errors)
            sr = sync_project(pdir)
            self.assertEqual(sr.status, "physics_validation_failed")
            self.assertEqual((pdir / "model.mo").read_bytes(), mo_before)

    def test_planar_symmetry_break_requires_explicit_backend_switch_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)
            _seed_project(pdir, "asym2_planar", include_mo=True, include_manifest=True)
            mo_before = (pdir / "model.mo").read_bytes()

            # Break front/rear main wheel symmetry on V13Planar
            pr = patch_project_files(
                pdir,
                [PatchEdit.attribute("frontMain.radius", 0.14)],
                unlock_confirmed=True,
                allow_planar_symmetry_break=True,
            )
            self.assertEqual(pr.status, "ok", pr.errors)
            self.assertTrue(pr.backend_switch_needed)

            # Sync WITHOUT confirm_backend_switch MUST refuse silent auto-switch!
            sr = sync_project(pdir, confirm_backend_switch=False)
            self.assertEqual(sr.status, "backend_switch_confirmation_required")
            self.assertEqual(sr.current_backend, "V13Planar")
            self.assertEqual(sr.suggested_backend, "V13MultiBody")
            self.assertTrue(sr.reasons)
            # Modelica file untouched & SysML still declares V13Planar!
            self.assertEqual((pdir / "model.mo").read_bytes(), mo_before)
            self.assertIn('backend = "V13Planar"', (pdir / "model.sysml").read_text(encoding="utf-8"))

    def test_design_contract_v14_wheel_fields_and_v13_backward_compatibility(self) -> None:
        # 1. Legacy V13 golden design (no 部件编号 / 每轮额定扭矩) remains backward compatible
        raw_v13 = json.loads((GOLDEN_FIX / "four_wheel" / "确认设计.json").read_text(encoding="utf-8"))
        cand_v13 = raw_v13["设计版本"]["整车候选"]
        # Validate without requiring v14 wheel fields (auto-detected legacy V13)
        res_legacy = assess_design(deepcopy(cand_v13), entries=[], verify_feedback=False)
        wheel_v14_errs = [m for m in res_legacy["缺项"] if "部件编号" in m or "每轮额定扭矩" in m]
        self.assertEqual(wheel_v14_errs, [])

        # 2. V14 design missing 部件编号 / 每轮额定扭矩 MUST be flagged
        cand_v14_bad = deepcopy(cand_v13)
        cand_v14_bad["设计合同版本"] = "v14"
        res_bad = assess_design(cand_v14_bad, entries=[], verify_feedback=False)
        self.assertTrue(any("部件编号" in m for m in res_bad["缺项"]))
        self.assertTrue(any("每轮额定扭矩" in m for m in res_bad["缺项"]))

        # 3. V14 design providing valid 部件编号 & 每轮额定扭矩 (30 * 2 == 60) PASSES wheel checks
        cand_v14_ok = deepcopy(cand_v13)
        cand_v14_ok["设计合同版本"] = "v14"
        parts = cand_v14_ok["整车设计"]["部件"]
        wheel_part_ids = [p["编号"] for p in parts if "轮" in p.get("名称", "")]
        for idx, w in enumerate(cand_v14_ok["入模数值参数"]["轮组"]):
            pid = wheel_part_ids[min(idx, len(wheel_part_ids) - 1)]
            cnt = next(p["数量"] for p in parts if p["编号"] == pid)
            w["部件编号"] = pid
            w["每轮额定扭矩"] = w["torqueLimit"] / cnt
        res_ok = assess_design(cand_v14_ok, entries=[], verify_feedback=False)
        wheel_v14_errs_ok = [m for m in res_ok["缺项"] if "部件编号" in m or "每轮额定扭矩" in m]
        self.assertEqual(wheel_v14_errs_ok, [])


if __name__ == "__main__":
    unittest.main()
