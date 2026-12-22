"""M3a offline tests (ZERO API cost) for LLM control-section rewrite channel & V13Planar->V13MultiBody closure."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from v14_core.v14_control_rewrite import (
    BUDGET_REL_PATH,
    RECORDS_REL_DIR,
    get_control_rewrite_usage,
    inspect_control_rewrite_budget,
    write_control_rewrite_budget,
)
from v14_core.v14_workflow import check_v14_sources, confirm_v14_project
from v14_sysml.extractor import extract_ir
from v14_sysml.parser import parse_sysml, warmup_parser
from v14_sysml.patcher import PatchEdit, patch_project_files
from v14_sysml.struct_patcher import add_part, apply_struct_op_to_project
from v14_sysml.sync_engine import sync_project

WEEK15_DIR = Path(__file__).resolve().parent.parent
GOLDEN_OUT = WEEK15_DIR / "outputs" / "m1-golden"
GOLDEN_FIX = WEEK15_DIR / "tests" / "fixtures" / "golden_designs"
REF_MO = WEEK15_DIR / "tests" / "fixtures" / "v13_reference_mo"


def setUpModule() -> None:
    warmup_parser()


def _seed_project(dst: Path, slug: str) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    shutil.copy2(GOLDEN_OUT / slug / "model.sysml", dst / "model.sysml")
    shutil.copy2(GOLDEN_OUT / slug / "spec_audit.json", dst / "spec_audit.json")
    shutil.copy2(GOLDEN_FIX / slug / "确认设计.json", dst / "确认设计.json")
    shutil.copy2(GOLDEN_FIX / slug / "manifest.json", dst / "manifest.json")
    shutil.copy2(REF_MO / f"{slug}_model.mo", dst / "model.mo")


def _make_mock_response_bytes(control_vars: str, control_equations: str, strategy: str = "测试策略") -> bytes:
    content = json.dumps(
        {
            "control_vars": control_vars,
            "control_equations": control_equations,
            "strategy_summary": strategy,
        },
        ensure_ascii=False,
    )
    envelope = {
        "id": "mock-chatcmpl-001",
        "object": "chat.completion",
        "model": "deepseek-flash",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 1200, "completion_tokens": 450, "total_tokens": 1650},
    }
    return json.dumps(envelope, ensure_ascii=False).encode("utf-8")


def _valid_wheel_control(wheel_ids: list[str], extra_vars: str = "", extra_eqs: str = "") -> tuple[str, str]:
    vlines = ["  Real vTargetRamp;"]
    elines = ["  vTargetRamp = speedTarget * noEvent(min(1.0, max(0.0, time / 1.0)));"]
    for wid in wheel_ids:
        vlines.extend([
            f"  Real {wid}_fnFilt(start=0.0, fixed=true);",
            f"  V13ControlPrimitives.TractionWheelDrive drv_{wid}(",
            f"    radius={wid}_radius,",
            f"    torqueLimit={wid}_torqueLimit,",
            f"    frictionMu={wid}_frictionMu,",
            "    maxFrictionUtil=0.85,",
            "    kpVel=300.0,",
            "    kvSpin=40.0,",
            "    minAirborneTorque=0.5,",
            "    fnRef=50.0,",
            "    smoothWidth=1.0);",
        ])
        elines.extend([
            f"  der({wid}_fnFilt) = ({wid}.contactNormal - {wid}_fnFilt) / 0.05;",
            f"  drv_{wid}.vTarget = vTargetRamp;",
            f"  drv_{wid}.vActual = {wid}.vx;",
            f"  drv_{wid}.omegaCW = {wid}.omegaCW;",
            f"  drv_{wid}.fn = {wid}_fnFilt;",
            f"  {wid}_cmdTorque = drv_{wid}.torque;",
        ])
    if extra_vars:
        vlines.append(extra_vars)
    if extra_eqs:
        elines.append(extra_eqs)
    return "\n".join(vlines), "\n".join(elines)


class TestM3ControlRewriteAndBackendSwitch(unittest.TestCase):
    def test_numeric_sync_stays_zero_llm_cost_without_budget(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "four_wheel"
            _seed_project(pdir, "four_wheel")
            confirm_v14_project(pdir, actor="qa")

            pr = patch_project_files(pdir, [PatchEdit.attribute("frontPair.wheelMass", 4.3)])
            self.assertEqual(pr.status, "ok", pr.errors)

            def _forbid_llm(*_args, **_kwargs):
                raise AssertionError("Numeric-only sync MUST NOT invoke LLM!")

            sr = sync_project(pdir, llm_caller=_forbid_llm)
            self.assertEqual(sr.status, "ok", sr.issues)
            self.assertEqual(sr.sync_mode, "numeric")
            self.assertFalse(sr.control_rewritten)
            self.assertEqual(sr.version_id, "v2")

    def test_structural_sync_budget_guards_and_mock_llm_repair_closure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "four_wheel_add_nose"
            _seed_project(pdir, "four_wheel")
            confirm_v14_project(pdir, actor="qa")
            (pdir / "judge.json").write_text('{"analysis_status": "PASS", "task": {"conclusion": "完成"}}\n', encoding="utf-8")
            v1_sysml_before = (pdir / "versions" / "v1" / "model.sysml").read_bytes()

            # Structurally add a driven auxiliary nose wheel mounted on chassis
            r_add = apply_struct_op_to_project(
                pdir,
                add_part,
                part_type="Wheel",
                part_id="noseAux",
                mount="chassis",
                zh_name="前置主动鼻轮组",
                params={"dx": 0.62, "dz": 0.06, "radius": 0.08, "wheelMass": 0.8, "driven": True, "torqueLimit": 16.0, "role": "auxiliary"},
            )
            self.assertEqual(r_add.status, "ok", r_add.errors)
            cur_sysml_sha = sha256((pdir / "model.sysml").read_bytes()).hexdigest()

            calls: list[dict] = []

            def _forbid_llm(*_args, **_kwargs):
                raise AssertionError("LLM MUST NOT be called without explicit authorization & budget!")

            # 1. Without rewrite_control=True -> MUST ask confirmation cleanly (zero LLM call)
            sr0 = sync_project(pdir, rewrite_control=False, llm_caller=_forbid_llm)
            self.assertEqual(sr0.status, "control_rewrite_confirmation_required")
            self.assertEqual(sr0.sync_mode, "structural")
            self.assertTrue(sr0.requires_control_rewrite)
            self.assertFalse(sr0.budget_status.get("authorized"))

            # 2. With rewrite_control=True but NO budget file -> MUST block (budget_authorization_required)
            sr_nobud = sync_project(pdir, rewrite_control=True, llm_caller=_forbid_llm)
            self.assertEqual(sr_nobud.status, "budget_authorization_required")

            # 3. With mismatched SysML SHA binding -> MUST block (budget_binding_mismatch)
            write_control_rewrite_budget(
                pdir,
                budget_id="m3-test-bad-bind",
                approval_record="unit-test-mismatch",
                bound_sysml_sha256="f" * 64,
            )
            sr_mis = sync_project(pdir, rewrite_control=True, llm_caller=_forbid_llm)
            self.assertEqual(sr_mis.status, "budget_binding_mismatch")

            # 4. With expired budget window -> MUST block (budget_exhausted)
            write_control_rewrite_budget(
                pdir,
                budget_id="m3-test-expired",
                approval_record="unit-test-expired",
                start_utc=datetime.now(timezone.utc) - timedelta(hours=2),
                duration_minutes=30,
            )
            sr_exp = sync_project(pdir, rewrite_control=True, llm_caller=_forbid_llm)
            self.assertEqual(sr_exp.status, "budget_exhausted")

            # 5. With valid budget: mock LLM fails gate on attempt 1 (omits noseAux_cmdTorque), succeeds on repair 1!
            write_control_rewrite_budget(
                pdir,
                budget_id="m3-test-ok-01",
                approval_record="unit-test-approved",
                max_requests=3,
                max_repairs=2,
                max_cost_usd="0.50",
                bound_sysml_sha256=cur_sysml_sha,
            )
            b_info = inspect_control_rewrite_budget(pdir, current_sysml_sha256=cur_sysml_sha)
            self.assertTrue(b_info["authorized"])

            def _mock_llm(body: dict, slot: Path, timeout_s: float) -> tuple[int, bytes]:
                calls.append({"slot": slot.name, "model": body["model"], "messages": body["messages"]})
                if len(calls) == 1:
                    # Deliberate gate failure: omit noseAux_cmdTorque!
                    bad_v, bad_e = _valid_wheel_control(["frontPair", "rearPair"])
                    return 200, _make_mock_response_bytes(bad_v, bad_e, "初版遗漏新增鼻轮指令")
                # Repair round 1: verify failure feedback was delivered to LLM, return full valid 3-wheel control!
                user_msg = body["messages"][-1]["content"]
                self.assertIn("noseAux_cmdTorque", user_msg)
                ok_v, ok_e = _valid_wheel_control(["frontPair", "rearPair", "noseAux"])
                return 200, _make_mock_response_bytes(ok_v, ok_e, "补齐三轮独立附着包络闭环控制")

            sr_ok = sync_project(pdir, rewrite_control=True, llm_caller=_mock_llm)
            self.assertEqual(sr_ok.status, "ok", sr_ok.issues)
            self.assertTrue(sr_ok.control_rewritten)
            self.assertEqual(sr_ok.version_id, "v2")
            self.assertEqual(sr_ok.parent_version, "v1")
            self.assertEqual(len(calls), 2)
            self.assertEqual(sr_ok.control_rewrite["attempts"], 2)
            self.assertEqual(sr_ok.control_rewrite["repairs_used"], 1)

            # Verify all 4 gates PASS, v1 untouched, evidence files & SQLite ledger persisted
            for gk in ("syntax", "semantic_and_orphan", "three_way_consistency", "control_gate"):
                self.assertEqual(sr_ok.gates[gk]["status"], "PASS")
            self.assertEqual((pdir / "versions" / "v1" / "model.sysml").read_bytes(), v1_sysml_before)
            self.assertTrue((pdir / "versions" / "v2" / "model.mo").is_file())
            self.assertTrue((pdir / RECORDS_REL_DIR / "请求领取.sqlite").is_file())
            self.assertTrue((pdir / RECORDS_REL_DIR / "请求-01" / "响应" / "HTTP.json").is_file())
            self.assertTrue((pdir / RECORDS_REL_DIR / "请求-02" / "响应" / "HTTP.json").is_file())

            # Full Section 8 check-sources MUST PASS on the derived model.mo!
            chk = check_v14_sources(pdir)
            self.assertEqual(chk["status"], "PASS", chk["issues"])

            usage = get_control_rewrite_usage(pdir)
            self.assertEqual(usage["requests_used"], 2)
            self.assertEqual(usage["repairs_used"], 1)

    def test_finite_repair_cap_stops_without_infinite_retry_or_corrupting_mo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "four_wheel_cap"
            _seed_project(pdir, "four_wheel")
            mo_before = (pdir / "model.mo").read_bytes()

            r_add = apply_struct_op_to_project(
                pdir,
                add_part,
                part_type="Wheel",
                part_id="noseAux",
                mount="chassis",
                zh_name="前置主动鼻轮",
                params={"dx": 0.60, "dz": 0.05, "radius": 0.08, "wheelMass": 0.8, "driven": True, "torqueLimit": 12.0, "role": "auxiliary"},
            )
            self.assertEqual(r_add.status, "ok", r_add.errors)

            write_control_rewrite_budget(
                pdir,
                budget_id="m3-test-cap-01",
                approval_record="unit-test-cap",
                max_requests=2,
                max_repairs=1,
                max_cost_usd="0.50",
            )
            call_count = 0

            def _always_bad_llm(body: dict, slot: Path, timeout_s: float) -> tuple[int, bytes]:
                nonlocal call_count
                call_count += 1
                # Forbidden `connect(` statement -> guaranteed gate failure
                return 200, _make_mock_response_bytes("", "  connect(chassis.frame_b, frontPair.frame_a);")

            sr = sync_project(pdir, rewrite_control=True, llm_caller=_always_bad_llm)
            self.assertEqual(sr.status, "control_rewrite_failed")
            self.assertEqual(call_count, 2)  # 1 initial + 1 repair, then HARD STOP!
            self.assertEqual((pdir / "model.mo").read_bytes(), mo_before)

    def test_planar_to_multibody_backend_switch_full_closure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "asym2_switch"
            _seed_project(pdir, "asym2_planar")
            confirm_v14_project(pdir, actor="qa")
            (pdir / "judge.json").write_text('{"analysis_status": "PASS", "task": {"conclusion": "完成"}}\n', encoding="utf-8")
            v1_sysml_before = (pdir / "versions" / "v1" / "model.sysml").read_bytes()
            mo_before = (pdir / "model.mo").read_bytes()

            # Break V13Planar symmetry by adding an active SwingArm mechanism!
            r_arm = apply_struct_op_to_project(
                pdir,
                add_part,
                part_type="SwingArm",
                part_id="frontArm",
                mount="chassis",
                zh_name="新增前置摆臂",
                params={"dx": 0.35, "dz": 0.05, "armDx": 0.18, "phiMinDeg": -25.0, "phiMaxDeg": 35.0, "maxTorque": 35.0, "maxOmega": 1.2},
            )
            self.assertEqual(r_arm.status, "ok", r_arm.errors)
            self.assertTrue(r_arm.backend_switch_needed)
            sysml_before_sync = (pdir / "model.sysml").read_bytes()

            # 1. Without confirm_backend_switch -> MUST refuse silent switch!
            sr1 = sync_project(pdir, confirm_backend_switch=False, rewrite_control=True)
            self.assertEqual(sr1.status, "backend_switch_confirmation_required")
            self.assertEqual(sr1.current_backend, "V13Planar")
            self.assertEqual(sr1.suggested_backend, "V13MultiBody")
            self.assertIn('backend = "V13Planar"', (pdir / "model.sysml").read_text(encoding="utf-8"))
            self.assertEqual((pdir / "model.mo").read_bytes(), mo_before)

            # 2. Confirmed switch WITHOUT rewrite_control -> prompts control rewrite and leaves disk untouched!
            sr2 = sync_project(pdir, confirm_backend_switch=True, rewrite_control=False)
            self.assertEqual(sr2.status, "control_rewrite_confirmation_required")
            self.assertEqual(sr2.sync_mode, "backend_switch")
            self.assertEqual((pdir / "model.sysml").read_bytes(), sysml_before_sync)
            self.assertEqual((pdir / "model.mo").read_bytes(), mo_before)

            # 3. Confirmed switch WITH valid budget & rewrite_control=True -> migrates wheelMass, builds V13MultiBody skeleton, rewrites control, passes 4 gates, derives v2!
            write_control_rewrite_budget(
                pdir,
                budget_id="m3-test-switch-01",
                approval_record="unit-test-backend-switch",
                max_requests=2,
                max_repairs=1,
                max_cost_usd="0.50",
            )

            def _mock_switch_llm(body: dict, slot: Path, timeout_s: float) -> tuple[int, bytes]:
                cv, ce = _valid_wheel_control(
                    ["noseWheel", "frontMain", "rearMain"],
                    extra_vars="  V13ControlPrimitives.RateLimitedRamp armRamp(yInit=0.0, maxRate=15.0, yMin=-25.0, yMax=35.0, smoothCorner=0.5);",
                    extra_eqs="  armRamp.u = noEvent(if chassis.pitch > 0.1 then 10.0 else 0.0);\n  frontArm_cmdDeg = armRamp.y;",
                )
                return 200, _make_mock_response_bytes(cv, ce, "V13MultiBody 三轮主动+前置摆臂闭环控制")

            sr3 = sync_project(
                pdir,
                confirm_backend_switch=True,
                rewrite_control=True,
                llm_caller=_mock_switch_llm,
            )
            self.assertEqual(sr3.status, "ok", sr3.issues)
            self.assertEqual(sr3.backend, "V13MultiBody")
            self.assertEqual(sr3.sync_mode, "backend_switch")
            self.assertTrue(sr3.control_rewritten)
            self.assertEqual(sr3.version_id, "v2")
            self.assertTrue(len(sr3.backend_migration_notes) >= 3)

            # Verify SysML & spec_audit.json migrated cleanly, v1 stays immutable V13Planar, and all 4 gates PASS!
            ir_new = extract_ir(parse_sysml((pdir / "model.sysml").read_text(encoding="utf-8")))
            self.assertEqual(ir_new.backend_hint, "V13MultiBody")
            self.assertTrue(all(w.wheel_mass > 0.0 for w in ir_new.wheels))
            audit_new = json.loads((pdir / "spec_audit.json").read_text(encoding="utf-8"))
            self.assertEqual(audit_new["backend_hint"], "V13MultiBody")

            # Verify mirrored 20-step special terrain preserved exactly (40 faces, 41 levels)!
            manifest_new = json.loads((pdir / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest_new["terrain_arrays"]["nFaces"], 40)
            self.assertEqual(len(manifest_new["terrain_arrays"]["levels"]), 41)

            # v1 immutable
            self.assertEqual((pdir / "versions" / "v1" / "model.sysml").read_bytes(), v1_sysml_before)
            self.assertIn('backend = "V13Planar"', (pdir / "versions" / "v1" / "model.sysml").read_text(encoding="utf-8"))

            chk = check_v14_sources(pdir)
            self.assertEqual(chk["status"], "PASS", chk["issues"])


if __name__ == "__main__":
    unittest.main()
