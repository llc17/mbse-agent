"""S2-B Offline Unit Tests: ``diagnose``, ``follow-up``, ``reopen``, ``readback-drill``,
and bounded ``improve-control`` loop (G7 / G9 / G10) + pipeline/CLI/chat integration.

100% offline, zero DeepSeek API calls, zero OMC calls (deterministic mock runners),
zero mutation of ``D:\\mbse\\week14`` or existing production projects.
"""

from __future__ import annotations

import argparse
from hashlib import sha256
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

WEEK15_DIR = Path(__file__).resolve().parent.parent
if str(WEEK15_DIR) not in sys.path:
    sys.path.insert(0, str(WEEK15_DIR))

import v14  # noqa: E402
from v14_chat import V14ChatShell  # noqa: E402
from v14_core.v13_project_cli import run_authorize  # noqa: E402
from v14_core.v14_improve_control import (  # noqa: E402
    detect_hard_bottleneck_early_stop,
    is_better_round,
    run_v14_improve_control,
    score_simulation_outcome,
)
from v14_core.v14_pipeline import inspect_project_state  # noqa: E402
from v14_core.v14_post_sim import (  # noqa: E402
    run_v14_diagnose,
    run_v14_follow_up,
    run_v14_readback_drill,
    run_v14_reopen,
)
from v14_core.v14_workflow import (  # noqa: E402
    confirm_v14_project,
    generate_v14_modelica,
)
from v14_sysml.builder import build_from_design  # noqa: E402

GOLDEN_DIR = WEEK15_DIR / "tests" / "fixtures" / "golden_designs"
REF_MO_DIR = WEEK15_DIR / "tests" / "fixtures" / "v13_reference_mo"
ASYM2_PLANAR_PROJ = WEEK15_DIR / "projects" / "Asym2_S2A0中文回归"
FOUR_WHEEL_PROJ = WEEK15_DIR / "projects" / "四轮极简_S2A实机验收"


def _sha256_file(path: Path) -> str:
    return sha256(path.read_bytes()).hexdigest()


def _write_default_auth(pdir: Path, *, requests: int = 40, repairs: int = 3, fee: str = "2.00") -> None:
    ns = argparse.Namespace(
        model=None,
        requests=requests,
        repairs=repairs,
        single_input=600000,
        max_output=None,
        timeout=1800,
        fee=fee,
        hours=72.0,
        parse_limit=6,
        compile_limit=6,
        simulate_limit=6,
        parse_timeout=180,
        compile_timeout=600,
        simulate_timeout=900,
        proposal=None,
        reason="S2-B 离线单元测试授权",
        approval_note="批准",
        yes=True,
        force=True,
    )
    run_authorize(ns, pdir)


def _rewrite_project_paths_in_json(path: Path, old_root: Path, new_root: Path) -> None:
    if not path.is_file():
        return
    txt = path.read_text(encoding="utf-8-sig")
    old_escaped = str(old_root).replace("\\", "\\\\")
    new_escaped = str(new_root).replace("\\", "\\\\")
    if old_escaped in txt:
        path.write_text(txt.replace(old_escaped, new_escaped), encoding="utf-8")


def _clone_project_isolated(src: Path, dst: Path) -> Path:
    shutil.copytree(src, dst)
    for rel in (
        "judge.json",
        "omc_run_receipt.json",
        "versions/v1/judge.json",
        "versions/v1/omc_run_receipt.json",
        "versions/v2/judge.json",
        "versions/v2/omc_run_receipt.json",
    ):
        _rewrite_project_paths_in_json(dst / rel, src, dst)
    return dst


def _build_m5_project_with_baseline(pdir: Path, *, baseline_judge: dict, csv_text: str) -> Path:
    """Create a complete confirmed V14 M5 arm+slider project with baseline mo/judge/csv."""
    pdir.mkdir(parents=True, exist_ok=True)
    design = json.loads((GOLDEN_DIR / "m5_arm_slider" / "确认设计.json").read_text(encoding="utf-8-sig"))
    manifest_ref = json.loads((GOLDEN_DIR / "m5_arm_slider" / "manifest.json").read_text(encoding="utf-8-sig"))
    res = build_from_design(design, manifest_ref, package_name="M5S2BTest")
    assert res.status == "ok" and res.sysml_text and res.audit is not None

    (pdir / "model.sysml").write_text(res.sysml_text, encoding="utf-8")
    (pdir / "spec_audit.json").write_text(
        json.dumps(res.audit.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (pdir / "确认设计.json").write_text(json.dumps(design, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _write_default_auth(pdir)

    conf = confirm_v14_project(pdir, actor="tester")
    assert conf["status"] == "CONFIRMED"

    gen = generate_v14_modelica(
        pdir,
        control_source_mo=REF_MO_DIR / "m5_arm_slider_model.mo",
        rewrite_control=False,
    )
    assert gen["status"] == "PASS", f"M5 generate failed: {gen}"

    # Attach baseline CSV + judge + omc_run_receipt matching model.mo
    arch = pdir / "omc_runs" / "baseline-r00"
    arch.mkdir(parents=True, exist_ok=True)
    csv_path = arch / "run-01_res.csv"
    csv_path.write_text(csv_text, encoding="utf-8")
    csv_sha = _sha256_file(csv_path)

    mo_sha = _sha256_file(pdir / "model.mo")
    sysml_sha = _sha256_file(pdir / "model.sysml")
    man_sha = _sha256_file(pdir / "manifest.json")

    jdoc = json.loads(json.dumps(baseline_judge))
    jdoc["v14_binding"] = {
        "sysml_sha256": sysml_sha,
        "modelica_sha256": mo_sha,
        "manifest_sha256": man_sha,
        "csv_sha256": csv_sha,
        "csv_path": str(csv_path),
        "csv_copy_verified": True,
        "omc_archive_dir": str(arch),
    }
    rec = {
        "schema": "v14_omc_run_receipt_v1",
        "status": "PASS",
        "stage": "completed",
        "analysis_status": jdoc.get("analysis_status"),
        "task_conclusion": (jdoc.get("task") or {}).get("conclusion"),
        "archive_dir": str(arch),
        "csv_path": str(csv_path),
        "csv_sha256": csv_sha,
        "csv_copy_verified": True,
    }
    (pdir / "judge.json").write_text(json.dumps(jdoc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (pdir / "omc_run_receipt.json").write_text(json.dumps(rec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (pdir / "versions" / "v1" / "judge.json").write_text(
        json.dumps(jdoc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (pdir / "versions" / "v1" / "omc_run_receipt.json").write_text(
        json.dumps(rec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return pdir


def _make_fake_judge(
    *,
    analysis_status: str = "PASS",
    conclusion: str = "观察期内未完成",
    ascent_passed: int = 1,
    descent_passed: int = 0,
    tip_over: bool = False,
    net_x: float = 0.85,
    energy_res: float = 1e-4,
) -> dict:
    return {
        "analysis_status": analysis_status,
        "analysis_mode": "multibody",
        "mapping_schema": "confirmed_multibody_v1",
        "scope": "mock multibody judge",
        "readback_problems": [],
        "observation": {"start_s": 0.0, "stop_time_s": 10.0, "stop_s": 10.0, "sample_count": 101, "window_covered": True},
        "credibility": {
            "status": "通过" if analysis_status == "PASS" else "未通过",
            "integrated_energy_residual_ratio": {"value": energy_res},
            "problems": [] if analysis_status == "PASS" else ["压入超限"],
        },
        "events": {
            "ascent": {
                "applicable": True,
                "count": 3,
                "passed_count": ascent_passed,
                "last_confirmed_step": ascent_passed,
                "completed": conclusion == "完成",
                "steps": [],
            },
            "descent": {
                "applicable": True,
                "count": 3,
                "passed_count": descent_passed,
                "last_confirmed_step": descent_passed,
                "completed": conclusion == "完成",
                "steps": [],
            },
            "tip_over": {"occurred": tip_over, "max_abs_pitch_deg": 95.0 if tip_over else 18.0},
            "task_events_met": conclusion == "完成",
        },
        "task": {
            "conclusion": conclusion,
            "ascent_passed_steps": ascent_passed,
            "ascent_total_steps": 3,
            "descent_passed_steps": descent_passed,
            "descent_total_steps": 3,
            "tip_over_occurred": tip_over,
            "body_pose": {
                "x_start_m": 0.45,
                "x_end_m": 0.45 + net_x,
                "net_x_m": net_x,
                "z_start_m": 0.185,
                "z_end_m": 0.30,
                "max_abs_pitch_deg": 95.0 if tip_over else 18.0,
            },
        },
    }


def _make_fake_diag(*, hard_stop: bool = False, summary: str = "控制策略可改进", net_x: float = 0.85) -> dict:
    return {
        "schema_version": "v13_mechanics_diagnostics_v1",
        "analysis_mode": "multibody",
        "backend": "V13MultiBody",
        "terrain_type": "双向对称",
        "task_conclusion": "观察期内未完成",
        "task_completed": False,
        "stall_localization": {
            "stall_detected": True,
            "pose_at_end": {"x_m": 0.45 + net_x, "z_m": 0.25, "pitch_deg": 12.0},
            "progress": {"ascent_passed": 1, "ascent_total": 3, "descent_passed": 0, "descent_total": 3},
        },
        "mechanism_diagnostics": {"count": 0 if hard_stop else 2, "by_id": {}},
        "quasi_static_climbing_check": {
            "applicable": True,
            "has_active_mechanisms": not hard_stop,
            "mechanism_protection_applied": not hard_stop,
            "quasi_static_infeasible": hard_stop,
            "hard_early_stop_eligible": hard_stop,
            "summary": "纯固定轮准静态爬阶力矩不足且 stepRise >= radius" if hard_stop else "带活动机构保护，允许控制迭代",
            "load_transfer_hint": "建议增大主轮半径或提高主驱动额定扭矩" if hard_stop else "",
            "by_wheel": {
                "frontMain": {"wall_blocked": hard_stop},
            },
        },
        "hard_bottleneck_assessment": {
            "suspected_hard_bottleneck": hard_stop,
            "early_stop_recommended": hard_stop,
            "classification": "likely_mechanical_bottleneck" if hard_stop else "control_fixable_likely",
            "confidence": "high" if hard_stop else "low",
            "indicators": [{"code": "WALL_BLOCK", "detail": "台阶高度大于等于主轮半径"}] if hard_stop else [],
            "control_opportunities": [] if hard_stop else ["TractionWheelDrive", "ArmPhaseSchedule"],
            "summary": summary,
        },
        "compact_feedback": {
            "task_conclusion": "观察期内未完成",
            "bottleneck_assessment": {
                "classification": "likely_mechanical_bottleneck" if hard_stop else "control_fixable_likely",
                "summary": summary,
            },
        },
        "brief_text": f"【模拟力学诊断】{summary}",
    }


def _mock_llm_control_reply(strategy: str, *, speed_gain: float = 1.0) -> tuple[int, bytes]:
    """Return a valid ``(http_status, raw_bytes)`` payload for M5 control sections."""
    ctrl_vars = "  // M5 tuned control vars\n"
    ctrl_eqs = "\n".join([
        f"  frontMain_cmdTorque = frontMain_torqueLimit * noEvent(max(-1.0, min(1.0, ({speed_gain:.2f} * speedTarget - frontMain.omegaCW * frontMain_radius) / speedScale)));",
        f"  rearMain_cmdTorque = rearMain_torqueLimit * noEvent(max(-1.0, min(1.0, ({speed_gain:.2f} * speedTarget - rearMain.omegaCW * rearMain_radius) / speedScale)));",
        f"  noseWheels_cmdTorque = noseWheels_torqueLimit * noEvent(max(-1.0, min(1.0, ({speed_gain:.2f} * speedTarget - noseWheels.omegaCW * noseWheels_radius) / speedScale)));",
        "  arm_cmdDeg = 0.0;",
        "  extension_cmdS = 0.0;",
    ])
    content = json.dumps(
        {
            "strategy_summary": strategy,
            "control_vars": ctrl_vars,
            "control_equations": ctrl_eqs,
        },
        ensure_ascii=False,
    )
    resp = {
        "id": "mock-s2b-ctrl",
        "model": "deepseek-flash",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1800, "completion_tokens": 420, "total_tokens": 2220},
    }
    return 200, json.dumps(resp, ensure_ascii=False).encode("utf-8")


class TestS2BPostSimAndImproveControl(unittest.TestCase):
    def test_01_planar_diagnose_followup_reopen_and_readback_drill(self) -> None:
        """Verify planar diagnose, height-difference follow-up, versioned reopen, tamper catch & readback-drill."""
        if not ASYM2_PLANAR_PROJ.is_dir():
            self.skipTest("需要 S2-A0 Asym2_S2A0中文回归 基线项目")

        with tempfile.TemporaryDirectory(prefix="v14_s2b_planar_") as tmp:
            proj = _clone_project_isolated(ASYM2_PLANAR_PROJ, Path(tmp) / "Asym2_Planar_Copy")

            # 1. Planar diagnose (pure read-only)
            diag = run_v14_diagnose(proj, version="v1", save=False)
            self.assertEqual(diag["backend"], "V13Planar")
            self.assertEqual(diag["diagnosis"]["root_cause_code"], "PASS_COMPLETE")
            self.assertTrue(diag["read_only_verified"])
            self.assertIn("Asym2_Planar_Copy", diag["brief_text"])

            # 2. Height-difference follow-up (pure read-only)
            fu_hd = run_v14_follow_up(proj, topic="高度差", version="v1")
            self.assertTrue(fu_hd["read_only_verified"])
            self.assertIn("height_difference", fu_hd)
            self.assertIn("minimum", fu_hd["height_difference"])
            self.assertIn("maximum", fu_hd["height_difference"])
            self.assertIn("高度差", fu_hd["brief_text"])

            # 3. Single-step follow-up
            fu_s1 = run_v14_follow_up(proj, topic="上楼", step=1, version="v1")
            self.assertIn("ascent_step", fu_s1)
            self.assertEqual(fu_s1["ascent_step"]["step"], 1)

            # 4. Versioned reopen with full SHA-256 verification
            ro = run_v14_reopen(proj, version="v1")
            self.assertTrue(ro["read_only_verified"])
            self.assertTrue(ro["integrity"]["all_verified"])
            self.assertEqual(ro["v14_version"], "v1")
            self.assertIn("SHA-256 核验=PASS", ro["brief_text"])

            # 5. Reversible readback-drill on isolated clone
            drill = run_v14_readback_drill(proj, version="v1")
            self.assertEqual(drill["status"], "PASS", f"readback-drill failed: {drill}")
            self.assertTrue(drill["failure_detected"])
            self.assertTrue(drill["original_trajectory_sha256_unchanged"])
            self.assertTrue(drill["core_artifacts_unchanged"])
            self.assertTrue(Path(drill["evidence_path"]).is_file())

            # 6. Tamper model.mo -> reopen MUST fail immediately!
            v1_mo = proj / "versions" / "v1" / "model.mo"
            v1_mo.write_text(v1_mo.read_text(encoding="utf-8") + "\n// tampered\n", encoding="utf-8")
            with self.assertRaises(ValueError) as ctx_err:
                run_v14_reopen(proj, version="v1")
            self.assertIn("摘要漂移", str(ctx_err.exception))

            # 7. Planar project calling improve-control -> clean refusal, 0 API calls
            ic_planar = run_v14_improve_control(proj)
            self.assertEqual(ic_planar["status"], "FAIL")
            self.assertEqual(ic_planar["stage"], "backend_check")

    def test_02_multibody_diagnose_followup_reopen_v2(self) -> None:
        """Verify multibody diagnose, step/wheel follow-up, and versioned reopen on v2."""
        if not FOUR_WHEEL_PROJ.is_dir():
            self.skipTest("需要 S2-A 四轮极简_S2A实机验收 项目")

        with tempfile.TemporaryDirectory(prefix="v14_s2b_mb_") as tmp:
            proj = _clone_project_isolated(FOUR_WHEEL_PROJ, Path(tmp) / "FourWheel_Copy")

            diag = run_v14_diagnose(proj, version="v2", save=False)
            self.assertEqual(diag["backend"], "V13MultiBody")
            self.assertTrue(diag["read_only_verified"])
            self.assertTrue(diag["task_completed"])
            self.assertIn("compact_feedback", diag)

            fu_step = run_v14_follow_up(proj, topic="上楼", step=8, version="v2")
            self.assertTrue(fu_step["read_only_verified"])
            self.assertEqual(fu_step["ascent_step"]["step"], 8)
            self.assertTrue(fu_step["ascent_step"]["passed"])

            fu_wheels = run_v14_follow_up(proj, topic="轮组", version="v2")
            self.assertIn("wheels", fu_wheels)
            self.assertEqual(fu_wheels["wheels"]["count"], 2)

            ro = run_v14_reopen(proj, version="v2")
            self.assertEqual(ro["v14_version"], "v2")
            self.assertEqual(ro["versions_available"], ["v1", "v2"])
            self.assertTrue(ro["integrity"]["all_verified"])

    def test_03_g10_scoring_and_anti_regression_rules(self) -> None:
        """Verify strict G10 lexicographic ranking & uncredible-round anti-regression guard."""
        s_uncred_far = score_simulation_outcome(
            _make_fake_judge(analysis_status="FAIL", conclusion="证据不足", ascent_passed=3, net_x=9.0, energy_res=0.5)
        )
        s_base = score_simulation_outcome(
            _make_fake_judge(analysis_status="PASS", conclusion="观察期内未完成", ascent_passed=1, net_x=0.8, energy_res=1e-4)
        )
        s_more_steps = score_simulation_outcome(
            _make_fake_judge(analysis_status="PASS", conclusion="观察期内未完成", ascent_passed=2, net_x=1.5, energy_res=5e-4)
        )
        s_same_step_farther = score_simulation_outcome(
            _make_fake_judge(analysis_status="PASS", conclusion="观察期内未完成", ascent_passed=2, net_x=1.9, energy_res=5e-4)
        )
        s_same_dist_better_energy = score_simulation_outcome(
            _make_fake_judge(analysis_status="PASS", conclusion="观察期内未完成", ascent_passed=2, net_x=1.9, energy_res=1e-5)
        )
        s_tip_over = score_simulation_outcome(
            _make_fake_judge(analysis_status="PASS", conclusion="观察期内未完成", ascent_passed=2, tip_over=True, net_x=3.0)
        )
        s_completed = score_simulation_outcome(
            _make_fake_judge(analysis_status="PASS", conclusion="完成", ascent_passed=3, descent_passed=3, net_x=5.0)
        )

        # Uncredible NEVER beats baseline (nor even another uncredible baseline!)
        self.assertFalse(is_better_round(s_uncred_far, s_base))
        self.assertFalse(is_better_round(s_uncred_far, s_uncred_far))
        # Credible ALWAYS beats uncredible
        self.assertTrue(is_better_round(s_base, s_uncred_far))
        # Strict chain: completed > better_energy > farther > more_steps > tip_over_same_steps > base
        self.assertTrue(is_better_round(s_more_steps, s_base))
        self.assertTrue(is_better_round(s_more_steps, s_tip_over))
        self.assertTrue(is_better_round(s_same_step_farther, s_more_steps))
        self.assertTrue(is_better_round(s_same_dist_better_energy, s_same_step_farther))
        self.assertTrue(is_better_round(s_completed, s_same_dist_better_energy))
        self.assertFalse(is_better_round(s_base, s_more_steps))

        # Hard bottleneck detector
        hard_flag, reasons, advice = detect_hard_bottleneck_early_stop(_make_fake_diag(hard_stop=True))
        self.assertTrue(hard_flag)
        self.assertTrue(len(reasons) >= 1)
        self.assertTrue(len(advice) >= 1)

        soft_flag, _, _ = detect_hard_bottleneck_early_stop(_make_fake_diag(hard_stop=False))
        self.assertFalse(soft_flag)

    def test_04_g10_hard_bottleneck_early_stop_zero_api_calls(self) -> None:
        """Hard mechanical bottleneck MUST early-stop at round 0 with ZERO LLM calls and intact baseline."""
        with tempfile.TemporaryDirectory(prefix="v14_s2b_hardstop_") as tmp:
            pdir = _build_m5_project_with_baseline(
                Path(tmp) / "M5_HardStop",
                baseline_judge=_make_fake_judge(analysis_status="PASS", conclusion="观察期内未完成", ascent_passed=0, net_x=0.3),
                csv_text="time,xBody\n0.0,0.45\n1.0,0.75\n",
            )
            mo_before = _sha256_file(pdir / "model.mo")
            judge_before = _sha256_file(pdir / "judge.json")

            def _forbid_llm(*_args, **_kwargs) -> bytes:
                raise AssertionError("硬瓶颈第 0 轮早停绝不应触发任何 LLM API 调用！")

            with patch("v14_core.v14_improve_control.run_v14_diagnose", return_value=_make_fake_diag(hard_stop=True)):
                res = run_v14_improve_control(
                    pdir,
                    max_rounds=3,
                    llm_caller=_forbid_llm,
                )

            self.assertEqual(res["status"], "hard_bottleneck_early_stop")
            self.assertTrue(res["hard_bottleneck_early_stop"])
            self.assertEqual(res["rounds_executed"], 0)
            self.assertEqual(res["api_calls_used"], 0)
            self.assertFalse(res["improved"])
            self.assertEqual(res["best_version"], "v1")
            self.assertEqual(_sha256_file(pdir / "model.mo"), mo_before)
            self.assertEqual(_sha256_file(pdir / "judge.json"), judge_before)
            self.assertTrue((pdir / "improve_control_receipt.json").is_file())

    def test_05_g7_g9_g10_three_rounds_best_selection_version_and_view_refresh(self) -> None:
        """3-round loop: R1 uncredible(rejected), R2 improved(kept!), R3 regressed(rejected) -> v2 + view refresh."""
        with tempfile.TemporaryDirectory(prefix="v14_s2b_3r_") as tmp:
            pdir = _build_m5_project_with_baseline(
                Path(tmp) / "M5_ThreeRounds",
                baseline_judge=_make_fake_judge(analysis_status="PASS", conclusion="观察期内未完成", ascent_passed=1, net_x=0.90),
                csv_text="time,xBody\n0.0,0.45\n1.0,1.35\n",
            )
            v1_mo_before = _sha256_file(pdir / "versions" / "v1" / "model.mo")

            captured_payloads: list[dict] = []
            call_count = 0

            def _mock_llm(body: dict, *_args, **_kwargs) -> bytes:
                nonlocal call_count
                call_count += 1
                user_msg = json.loads(body["messages"][-1]["content"])
                captured_payloads.append(user_msg)
                return _mock_llm_control_reply(
                    f"第 {call_count} 轮摆臂与轮速协同调参",
                    speed_gain=1.0 + 0.1 * call_count,
                )

            round_outcomes = [
                # Round 1: uncredible FAIL (even with high net_x=4.0 -> MUST NOT beat baseline!)
                _make_fake_judge(analysis_status="FAIL", conclusion="证据不足", ascent_passed=3, net_x=4.0, energy_res=0.25),
                # Round 2: credible PASS, 2/3 steps -> strictly better than baseline (1/3) -> WINNER!
                _make_fake_judge(analysis_status="PASS", conclusion="观察期内未完成", ascent_passed=2, net_x=1.85, energy_res=2e-5),
                # Round 3: credible PASS, regressed back to 1/3 steps -> MUST NOT overwrite Round 2!
                _make_fake_judge(analysis_status="PASS", conclusion="观察期内未完成", ascent_passed=1, net_x=1.10, energy_res=8e-5),
            ]
            omc_idx = 0

            def _mock_omc(round_dir: Path, _ct: int, _st: int) -> dict:
                nonlocal omc_idx
                jdoc = json.loads(json.dumps(round_outcomes[omc_idx]))
                omc_idx += 1
                arch = round_dir / "omc_runs" / f"mock-r{omc_idx:02d}"
                arch.mkdir(parents=True, exist_ok=True)
                csv_p = arch / "run-01_res.csv"
                csv_p.write_text(f"time,xBody\n0.0,0.45\n1.0,{0.45 + omc_idx}\n", encoding="utf-8")
                csv_sha = _sha256_file(csv_p)
                jdoc["v14_binding"] = {
                    "sysml_sha256": _sha256_file(round_dir / "model.sysml"),
                    "modelica_sha256": _sha256_file(round_dir / "model.mo"),
                    "manifest_sha256": _sha256_file(round_dir / "manifest.json"),
                    "csv_sha256": csv_sha,
                    "csv_path": str(csv_p),
                    "csv_copy_verified": True,
                    "omc_archive_dir": str(arch),
                }
                rec = {
                    "schema": "v14_omc_run_receipt_v1",
                    "status": "PASS",
                    "stage": "completed",
                    "analysis_status": jdoc["analysis_status"],
                    "task_conclusion": jdoc["task"]["conclusion"],
                    "archive_dir": str(arch),
                    "csv_path": str(csv_p),
                    "csv_sha256": csv_sha,
                    "csv_copy_verified": True,
                }
                (round_dir / "judge.json").write_text(json.dumps(jdoc, ensure_ascii=False, indent=2), encoding="utf-8")
                (round_dir / "omc_run_receipt.json").write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
                return rec

            view_refresh_calls: list[dict] = []

            def _mock_refresh(target_pdir: Path, judge_rep: dict) -> dict:
                view_refresh_calls.append({"pdir": str(target_pdir), "ascent": judge_rep["task"]["ascent_passed_steps"]})
                return {"refreshed": True, "all_views_passed": True}

            with patch("v14_core.v14_improve_control.run_v14_diagnose", return_value=_make_fake_diag(hard_stop=False)):
                res = run_v14_improve_control(
                    pdir,
                    max_rounds=3,
                    llm_caller=_mock_llm,
                    omc_runner=_mock_omc,
                    view_refresher=_mock_refresh,
                )

            # G10 assertions: Round 2 wins, Round 1 (uncredible) & Round 3 (regressed) rejected!
            self.assertEqual(res["status"], "IMPROVED")
            self.assertTrue(res["improved"])
            self.assertEqual(res["rounds_executed"], 3)
            self.assertEqual(res["api_calls_used"], 3)
            self.assertEqual(res["best_round"], 2)
            self.assertEqual(res["baseline_version"], "v1")
            self.assertEqual(res["best_version"], "v2")
            self.assertEqual(res["best_metrics"]["ascent_passed"], 2)
            self.assertAlmostEqual(res["best_metrics"]["net_x_m"], 1.85, places=3)

            # Version immutability: v1 untouched, v2 derived with Round 2's control (speed_gain=1.20)
            self.assertEqual(_sha256_file(pdir / "versions" / "v1" / "model.mo"), v1_mo_before)
            self.assertTrue((pdir / "versions" / "v2" / "model.mo").is_file())
            v2_mo = (pdir / "versions" / "v2" / "model.mo").read_text(encoding="utf-8")
            self.assertIn("1.20 * speedTarget", v2_mo)
            self.assertEqual((pdir / "model.mo").read_text(encoding="utf-8"), v2_mo)

            # Studio view refresh called with Round 2 judge report
            self.assertTrue(res["views_refreshed"])
            self.assertEqual(len(view_refresh_calls), 1)
            self.assertEqual(view_refresh_calls[0]["ascent"], 2)

            # G9 assertions: diagnostics_feedback & multi-round history injected into prompts!
            self.assertEqual(len(captured_payloads), 3)
            self.assertIn("力学诊断与历轮调参反馈", captured_payloads[0])
            self.assertEqual(captured_payloads[0]["力学诊断与历轮调参反馈"]["current_round"], 1)
            self.assertEqual(len(captured_payloads[0]["力学诊断与历轮调参反馈"]["round_history"]), 0)
            self.assertEqual(len(captured_payloads[2]["力学诊断与历轮调参反馈"]["round_history"]), 2)

            # G8 shared budget accounting: 3 control_rewrite requests counted
            self.assertEqual(res["usage"]["requests_used"], 3)
            self.assertEqual(res["usage"]["by_directory"]["control_rewrite"]["requests"], 3)

            # Reopen --best resolves directly to v2 and passes SHA-256 verification!
            ro_best = run_v14_reopen(pdir, best=True)
            self.assertEqual(ro_best["v14_version"], "v2")
            self.assertTrue(ro_best["integrity"]["all_verified"])

    def test_06_early_stop_on_completion_and_no_improvement_preserves_baseline(self) -> None:
        """Round 1 completion stops immediately (1 API call); all-worse rounds leave baseline untouched."""
        with tempfile.TemporaryDirectory(prefix="v14_s2b_es_") as tmp:
            # Case A: Early stop on Round 1 task completion
            pdir_a = _build_m5_project_with_baseline(
                Path(tmp) / "M5_CompleteR1",
                baseline_judge=_make_fake_judge(analysis_status="PASS", conclusion="观察期内未完成", ascent_passed=1, net_x=0.8),
                csv_text="time,xBody\n0.0,0.45\n1.0,1.25\n",
            )

            def _omc_pass(round_dir: Path, _ct: int, _st: int) -> dict:
                jdoc = _make_fake_judge(analysis_status="PASS", conclusion="完成", ascent_passed=3, descent_passed=3, net_x=4.5, energy_res=5e-6)
                arch = round_dir / "omc_runs" / "r01"
                arch.mkdir(parents=True, exist_ok=True)
                csv_p = arch / "run-01_res.csv"
                csv_p.write_text("time,xBody\n0.0,0.45\n1.0,4.95\n", encoding="utf-8")
                csv_sha = _sha256_file(csv_p)
                jdoc["v14_binding"] = {
                    "sysml_sha256": _sha256_file(round_dir / "model.sysml"),
                    "modelica_sha256": _sha256_file(round_dir / "model.mo"),
                    "manifest_sha256": _sha256_file(round_dir / "manifest.json"),
                    "csv_sha256": csv_sha,
                    "csv_path": str(csv_p),
                    "csv_copy_verified": True,
                    "omc_archive_dir": str(arch),
                }
                rec = {"status": "PASS", "stage": "completed", "archive_dir": str(arch), "csv_path": str(csv_p), "csv_sha256": csv_sha}
                (round_dir / "judge.json").write_text(json.dumps(jdoc, ensure_ascii=False, indent=2), encoding="utf-8")
                (round_dir / "omc_run_receipt.json").write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
                return rec

            with patch("v14_core.v14_improve_control.run_v14_diagnose", return_value=_make_fake_diag(hard_stop=False)):
                res_a = run_v14_improve_control(
                    pdir_a,
                    max_rounds=3,
                    llm_caller=lambda *_a, **_k: _mock_llm_control_reply("R1 一次完成", speed_gain=1.15),
                    omc_runner=_omc_pass,
                    view_refresher=lambda _p, _j: {"refreshed": True, "all_views_passed": True},
                )
            self.assertEqual(res_a["status"], "PASS")
            self.assertEqual(res_a["stop_reason"], "task_completed")
            self.assertEqual(res_a["rounds_executed"], 1)
            self.assertEqual(res_a["api_calls_used"], 1)
            self.assertEqual(res_a["best_version"], "v2")

            # Case B: All rounds worse/uncredible -> baseline untouched!
            pdir_b = _build_m5_project_with_baseline(
                Path(tmp) / "M5_NoImprove",
                baseline_judge=_make_fake_judge(analysis_status="PASS", conclusion="观察期内未完成", ascent_passed=2, net_x=1.8),
                csv_text="time,xBody\n0.0,0.45\n1.0,2.25\n",
            )
            mo_before = _sha256_file(pdir_b / "model.mo")
            judge_before = _sha256_file(pdir_b / "judge.json")

            def _omc_worse(round_dir: Path, _ct: int, _st: int) -> dict:
                jdoc = _make_fake_judge(analysis_status="PASS", conclusion="观察期内未完成", ascent_passed=0, net_x=0.4)
                arch = round_dir / "omc_runs" / "worse"
                arch.mkdir(parents=True, exist_ok=True)
                csv_p = arch / "run-01_res.csv"
                csv_p.write_text("time,xBody\n0.0,0.45\n1.0,0.85\n", encoding="utf-8")
                csv_sha = _sha256_file(csv_p)
                jdoc["v14_binding"] = {
                    "sysml_sha256": _sha256_file(round_dir / "model.sysml"),
                    "modelica_sha256": _sha256_file(round_dir / "model.mo"),
                    "manifest_sha256": _sha256_file(round_dir / "manifest.json"),
                    "csv_sha256": csv_sha,
                    "csv_path": str(csv_p),
                    "csv_copy_verified": True,
                    "omc_archive_dir": str(arch),
                }
                rec = {"status": "PASS", "stage": "completed", "archive_dir": str(arch), "csv_path": str(csv_p), "csv_sha256": csv_sha}
                (round_dir / "judge.json").write_text(json.dumps(jdoc, ensure_ascii=False, indent=2), encoding="utf-8")
                (round_dir / "omc_run_receipt.json").write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
                return rec

            with patch("v14_core.v14_improve_control.run_v14_diagnose", return_value=_make_fake_diag(hard_stop=False)):
                res_b = run_v14_improve_control(
                    pdir_b,
                    max_rounds=2,
                    llm_caller=lambda *_a, **_k: _mock_llm_control_reply("退步尝试", speed_gain=0.5),
                    omc_runner=_omc_worse,
                    view_refresher=lambda _p, _j: {"refreshed": True, "all_views_passed": True},
                )
            self.assertEqual(res_b["status"], "NO_IMPROVEMENT")
            self.assertFalse(res_b["improved"])
            self.assertTrue(res_b["baseline_preserved"])
            self.assertEqual(res_b["best_version"], "v1")
            self.assertFalse((pdir_b / "versions" / "v2").exists())
            self.assertEqual(_sha256_file(pdir_b / "model.mo"), mo_before)
            self.assertEqual(_sha256_file(pdir_b / "judge.json"), judge_before)

    def test_07_s2_b_cli_pipeline_and_chat_menu_completeness(self) -> None:
        """Verify Section 4 S2-B CLI parser, pipeline recommendation on failure, and chat paid gate."""
        parser = v14.build_parser()
        # Check every S2-B command parses cleanly
        for argv in (
            ["diagnose", "demo", "--version", "v1", "--json"],
            ["follow-up", "demo", "--topic", "高度差", "--version", "v1", "--brief"],
            ["reopen", "demo", "--version", "v1"],
            ["reopen", "demo", "--best", "--json"],
            ["improve-control", "demo", "--max-rounds", "3", "--run-initial"],
            ["readback-drill", "demo", "--version", "v1"],
        ):
            ns = parser.parse_args(argv)
            self.assertTrue(callable(ns.func))

        with tempfile.TemporaryDirectory(prefix="v14_s2b_pipe_") as tmp:
            pdir = _build_m5_project_with_baseline(
                Path(tmp) / "M5_PipeCheck",
                baseline_judge=_make_fake_judge(analysis_status="PASS", conclusion="观察期内未完成", ascent_passed=1, net_x=0.8),
                csv_text="time,xBody\n0.0,0.45\n1.0,1.25\n",
            )
            state = inspect_project_state(pdir)
            self.assertEqual(state.stage, "verified_needs_review")
            self.assertIsNotNone(state.recommended_next)
            self.assertEqual(state.recommended_next.key, "diagnose")
            self.assertFalse(state.recommended_next.is_paid)

            menu_keys = {a.key for a in state.menu_actions}
            for req_key in ("diagnose", "follow-up", "reopen", "improve-control", "readback-drill"):
                self.assertIn(req_key, menu_keys)

            # Chat paid gate: improve-control MUST require explicit confirmation
            shell = V14ChatShell(pdir)
            keep, prompt_out = shell.handle_command("improve-control 2")
            self.assertTrue(keep)
            self.assertIn("确认", prompt_out)
            keep, cancel_out = shell.handle_command("n")
            self.assertTrue(keep)
            self.assertIn("已取消", cancel_out)
            shell.close()

    def test_08_multibody_library_order_and_crlf_sysml_hash_fidelity(self) -> None:
        """Regression: round manifests must include V13Planar.mo first, and CRLF model.sysml bytes must not drift."""
        from v14_core.v14_improve_control import _library_entries
        from v14_core.v14_workflow import check_v14_sources

        libs_no_prim = [item["filename"] for item in _library_entries(uses_primitives=False)]
        libs_with_prim = [item["filename"] for item in _library_entries(uses_primitives=True)]
        self.assertEqual(libs_no_prim, ["V13Planar.mo", "V13MultiBody.mo"])
        self.assertEqual(libs_with_prim, ["V13Planar.mo", "V13MultiBody.mo", "V13ControlPrimitives.mo"])

        with tempfile.TemporaryDirectory(prefix="v14_s2b_crlf_") as tmp:
            pdir = _build_m5_project_with_baseline(
                Path(tmp) / "M5_CRLF",
                baseline_judge=_make_fake_judge(analysis_status="PASS", conclusion="观察期内未完成", ascent_passed=0, net_x=0.5),
                csv_text="time,xBody\n0.0,0.45\n1.0,0.95\n",
            )
            # Rewrite model.sysml with Windows CRLF bytes and re-confirm so confirm_receipt binds CRLF hash
            lf_text = (pdir / "model.sysml").read_text(encoding="utf-8")
            crlf_bytes = lf_text.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8")
            (pdir / "model.sysml").write_bytes(crlf_bytes)
            (pdir / "versions" / "v1" / "model.sysml").write_bytes(crlf_bytes)
            crlf_sha = sha256(crlf_bytes).hexdigest()
            conf = confirm_v14_project(pdir, actor="tester")
            self.assertEqual(conf["status"], "CONFIRMED")
            self.assertEqual(conf["sysml_sha256"], crlf_sha)

            # Update baseline judge binding to match CRLF hash
            jdoc = json.loads((pdir / "judge.json").read_text(encoding="utf-8"))
            jdoc["v14_binding"]["sysml_sha256"] = crlf_sha
            (pdir / "judge.json").write_text(json.dumps(jdoc, ensure_ascii=False, indent=2), encoding="utf-8")
            (pdir / "versions" / "v1" / "judge.json").write_text(json.dumps(jdoc, ensure_ascii=False, indent=2), encoding="utf-8")

            seen_round_libs: list[list[str]] = []

            def _omc_check_and_pass(round_dir: Path, _ct: int, _st: int) -> dict:
                rm = json.loads((round_dir / "manifest.json").read_text(encoding="utf-8"))
                seen_round_libs.append([x["filename"] for x in rm["component_manifest"]["libraries"]])
                self.assertEqual(_sha256_file(round_dir / "model.sysml"), crlf_sha)
                out_j = _make_fake_judge(analysis_status="PASS", conclusion="完成", ascent_passed=3, descent_passed=3, net_x=4.5, energy_res=1e-5)
                arch = round_dir / "omc_runs" / "r01"
                arch.mkdir(parents=True, exist_ok=True)
                csv_p = arch / "run-01_res.csv"
                csv_p.write_text("time,xBody\n0.0,0.45\n1.0,4.95\n", encoding="utf-8")
                csv_sha = _sha256_file(csv_p)
                out_j["v14_binding"] = {
                    "sysml_sha256": _sha256_file(round_dir / "model.sysml"),
                    "modelica_sha256": _sha256_file(round_dir / "model.mo"),
                    "manifest_sha256": _sha256_file(round_dir / "manifest.json"),
                    "csv_sha256": csv_sha,
                    "csv_path": str(csv_p),
                    "csv_copy_verified": True,
                    "omc_archive_dir": str(arch),
                }
                rec = {"status": "PASS", "stage": "completed", "archive_dir": str(arch), "csv_path": str(csv_p), "csv_sha256": csv_sha}
                (round_dir / "judge.json").write_text(json.dumps(out_j, ensure_ascii=False, indent=2), encoding="utf-8")
                (round_dir / "omc_run_receipt.json").write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
                return rec

            with patch("v14_core.v14_improve_control.run_v14_diagnose", return_value=_make_fake_diag(hard_stop=False)):
                res = run_v14_improve_control(
                    pdir,
                    max_rounds=1,
                    llm_caller=lambda *_a, **_k: _mock_llm_control_reply("CRLF回归测试", speed_gain=1.1),
                    omc_runner=_omc_check_and_pass,
                    view_refresher=lambda _p, _j: {"refreshed": True, "all_views_passed": True},
                )
            self.assertEqual(res["status"], "PASS")
            self.assertEqual(seen_round_libs, [["V13Planar.mo", "V13MultiBody.mo"]])
            self.assertEqual(_sha256_file(pdir / "versions" / "v2" / "model.sysml"), crlf_sha)
            self.assertEqual(res["committed"]["hashes"]["sysml_sha256"], crlf_sha)
            # Both project root reopen and --best reopen AND check-sources must pass with zero CRLF drift!
            self.assertEqual(check_v14_sources(pdir)["status"], "PASS")
            self.assertTrue(run_v14_reopen(pdir)["integrity"]["all_verified"])
            self.assertTrue(run_v14_reopen(pdir, best=True)["integrity"]["all_verified"])

            # Regression: v14 status text formatting with improve_control_receipt.json present must not raise NameError!
            from v14_core.v14_pipeline import format_project_status_text

            status_txt = format_project_status_text(inspect_project_state(pdir))
            self.assertIn("控制闭环：状态=PASS", status_txt)
            self.assertIn("v1 -> v2", status_txt)


if __name__ == "__main__":
    unittest.main()
