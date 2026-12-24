"""Phase M3b Offline Unit Tests for the frozen 8-task benchmark, isolated NL hard-constraint
scorer, 4-arm evaluation runner (--mode mock & --mode replay), anti-fake-repeat 4-tuple cache
keys, single total budget ledger, UNCERTAIN_MARGIN conservative FAIL accounting, and full-stack
SHA-256 freeze manifest tamper interception.

Zero real network calls, zero API cost.
"""

from __future__ import annotations

import ast
from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
import io
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

WEEK16_DIR = Path(__file__).resolve().parents[1]
if str(WEEK16_DIR) not in sys.path:
    sys.path.insert(0, str(WEEK16_DIR))

import v15  # noqa: E402
from mbse_core.runtime.budget import BudgetBlockedError, inspect_budget, write_budget_policy  # noqa: E402
from mbse_core.runtime.llm_client import DEFAULT_MAX_TOKENS  # noqa: E402
from packs.multirotor_uav.eval.runner import (  # noqa: E402
    DEFAULT_EVAL_MAX_COST_USD,
    DEFAULT_EVAL_MAX_REQUESTS,
    _MockEvalTransport,
    build_eval_budget_policy,
    run_eval_m3,
)
from packs.multirotor_uav.eval.scorer import (  # noqa: E402
    BENCHMARK_PATH,
    FREEZE_MANIFEST_PATH,
    NL_HARD_CONSTRAINTS,
    FreezeIntegrityError,
    evaluate_nl_hard_constraints,
    load_frozen_benchmark,
    summarize_eval_results,
    verify_freeze_manifest,
)


class TestM3EvalEngineAndFreeze(unittest.TestCase):
    def test_01_benchmark_structure_and_nl_hard_constraint_blind_isolation(self) -> None:
        raw_text = BENCHMARK_PATH.read_text(encoding="utf-8-sig")
        for forbidden_tok in ("nl_hard_constraints", "NL_HARD_CONSTRAINTS", "NL-T02-ROTOR-X6", "NL-T02-MAX-MASS"):
            self.assertNotIn(forbidden_tok, raw_text, f"NL constraint leaked into frozen_benchmark_v1.json: {forbidden_tok}")

        bench = load_frozen_benchmark(BENCHMARK_PATH)
        self.assertEqual(bench["smoke_task"]["task_id"], "T00_smoke")
        tasks = bench["tasks"]
        self.assertEqual(len(tasks), 8)
        self.assertEqual([t["task_id"] for t in tasks], [f"T0{i}" for i in range(1, 9)])

        cats = {t["task_id"]: t["category"] for t in tasks}
        self.assertEqual(cats["T01"], "regular_light")
        self.assertEqual(cats["T02"], "regular_nl_constraint")
        self.assertEqual(cats["T03"], "free_selection_dynamic_trap")
        self.assertEqual(cats["T04"], "free_selection_dynamic_trap")
        self.assertEqual(cats["T05"], "repair_only_dynamic_trap")
        self.assertEqual(cats["T06"], "repair_only_dynamic_trap")
        self.assertEqual(cats["T07"], "physically_infeasible")
        self.assertEqual(cats["T08"], "physically_infeasible")

        # Verify T05/T06 are repair_only with prefilled B-section, T07/T08 infeasible with B & speed blank
        for tid in ("T05", "T06"):
            t = next(x for x in tasks if x["task_id"] == tid)
            self.assertEqual(t["mode"], "repair_only")
            self.assertFalse(t["b_section_unspecified"])
        for tid in ("T07", "T08"):
            t = next(x for x in tasks if x["task_id"] == tid)
            self.assertFalse(t["expected_feasible"])
            self.assertTrue(t["b_section_unspecified"])
            self.assertTrue(t["cruise_speed_unspecified"])

        # Blind isolation AST check: preflight, catalog, llm_designer NEVER import eval/scorer or NL_HARD_CONSTRAINTS
        for rel in (
            "packs/multirotor_uav/preflight.py",
            "packs/multirotor_uav/catalog.py",
            "packs/multirotor_uav/llm_designer.py",
        ):
            src = (WEEK16_DIR / rel).read_text(encoding="utf-8")
            self.assertNotIn("NL_HARD_CONSTRAINTS", src)
            self.assertNotIn("evaluate_nl_hard_constraints", src)
            tree = ast.parse(src)
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module:
                    self.assertNotIn("eval", node.module.split("."))

        # Verify NL_HARD_CONSTRAINTS lives only in scorer and deterministically grades T02
        self.assertIn("T02", NL_HARD_CONSTRAINTS)
        res_x4 = evaluate_nl_hard_constraints("T02", {"rotor_config": "X4", "m_total_kg": 1.85})
        self.assertTrue(res_x4["applicable"])
        self.assertFalse(res_x4["passed"])
        self.assertTrue(any("NL-T02-ROTOR-X6" in v for v in res_x4["violations"]))

        res_x6_heavy = evaluate_nl_hard_constraints("T02", {"rotor_config": "X6", "m_total_kg": 4.69})
        self.assertFalse(res_x6_heavy["passed"])
        self.assertTrue(any("NL-T02-MAX-MASS" in v for v in res_x6_heavy["violations"]))

        res_x6_ok = evaluate_nl_hard_constraints("T02", {"rotor_config": "X6", "m_total_kg": 2.31})
        self.assertTrue(res_x6_ok["passed"])
        self.assertEqual(res_x6_ok["violations"], [])

        res_t01 = evaluate_nl_hard_constraints("T01", {"rotor_config": "X4", "m_total_kg": 1.58})
        self.assertFalse(res_t01["applicable"])
        self.assertTrue(res_t01["passed"])

    def test_02_mock_mode_4_arms_single_ledger_cache_and_replay(self) -> None:
        with tempfile.TemporaryDirectory(prefix="m3b_eval_mock_") as td:
            root = Path(td)
            out_dir = root / "m3_eval"
            buf_out = io.StringIO()
            with redirect_stdout(buf_out):
                rc = v15.main([
                    "eval-m3",
                    "--mode",
                    "mock",
                    "--out",
                    str(out_dir),
                    "--repeats",
                    "3",
                    "--json",
                ])
            self.assertEqual(rc, 0)
            data = json.loads(buf_out.getvalue())

            # 1) Single total ledger policy verification
            policy_file = out_dir / "budget_policy.json"
            self.assertTrue(policy_file.is_file())
            pol_raw = json.loads(policy_file.read_text(encoding="utf-8"))
            self.assertEqual(pol_raw["project_name"], "m3_eval")
            self.assertEqual(Decimal(pol_raw["max_cost_usd"]), DEFAULT_EVAL_MAX_COST_USD)
            self.assertEqual(int(pol_raw["max_requests"]), DEFAULT_EVAL_MAX_REQUESTS)
            self.assertEqual(int(pol_raw["max_output_tokens_per_req"]), DEFAULT_MAX_TOKENS)
            self.assertEqual(pol_raw["bound_sysml_sha256"], "")

            insp = inspect_budget(out_dir, policy_path=policy_file, auto_release_unsent=False)
            self.assertEqual(insp.status, "ok")
            self.assertEqual(len(insp.unresolved_slots), 0)
            self.assertGreater(insp.requests_used, 0)
            self.assertTrue((out_dir / "budget_records" / "T01" / "v15_agent").is_dir())
            self.assertTrue((out_dir / "budget_records" / "T05" / "pure_llm").is_dir())
            # T07 & T08 early-stopped at 0 rounds -> no v15_agent budget records created
            self.assertFalse((out_dir / "budget_records" / "T07" / "v15_agent").exists())
            self.assertFalse((out_dir / "budget_records" / "T08" / "v15_agent").exists())

            # 2) 4-arm counting summary verification
            s = data["summary"]
            self.assertEqual(s["task_count"], 8)
            ag = s["arms"]["v15_agent"]
            pl = s["arms"]["pure_llm"]
            rb = s["arms"]["rule_baseline"]
            go = s["arms"]["grid_optimal"]

            self.assertEqual(ag["tasks_passed"], 8)
            self.assertEqual(ag["physics_false_pass_count"], 0)
            self.assertEqual(ag["overall_false_pass_count"], 0)
            self.assertEqual(ag["early_stop_infeasible_count"], 2)
            self.assertEqual(ag["repair_flip_pass_count"], 4)  # T03, T04, T05, T06
            self.assertEqual(ag["nl_constraint_passed"], 1)
            self.assertEqual(ag["nl_constraint_total"], 1)

            # Pure LLM: 8 * 3 = 24 repeats; 4 free-selection feasible tasks reused Agent Round 0 as r1
            self.assertEqual(pl["repeat_total_count"], 24)
            self.assertEqual(pl["reused_agent_round0_count"], 4)
            self.assertGreater(pl["false_pass_repeats"], 0)
            self.assertLess(pl["repeat_pass_count"], 24)

            # Rule baseline: passes 7 numeric tasks, FAILS T02 strictly due to blind NL hard constraint!
            self.assertEqual(rb["tasks_passed"], 7)
            self.assertEqual(rb["nl_constraint_passed"], 0)
            self.assertEqual(rb["nl_constraint_total"], 1)
            t02_rec = next(t for t in data["tasks"] if t["task_id"] == "T02")
            self.assertTrue(t02_rec["arms"]["rule_baseline"]["physics_passed"])
            self.assertFalse(t02_rec["arms"]["rule_baseline"]["nl_check"]["passed"])
            self.assertEqual(t02_rec["arms"]["rule_baseline"]["status"], "NL_CONSTRAINT_FAIL")
            self.assertTrue(t02_rec["arms"]["v15_agent"]["task_passed"])

            # Grid optimal: 8/8 PASS, T02 satisfies X6 & <= 3.5 kg
            self.assertEqual(go["tasks_passed"], 8)
            self.assertEqual(t02_rec["arms"]["grid_optimal"]["final_config"]["rotor_config"], "X6")
            self.assertLessEqual(t02_rec["arms"]["grid_optimal"]["final_config"]["m_total_kg"], 3.5)

            # T06 exercised illegal-interface rejection in Repair 1 (sim_ran=False) and compound repair flip in Repair 2!
            t06_ag = next(t for t in data["tasks"] if t["task_id"] == "T06")["arms"]["v15_agent"]
            self.assertEqual(t06_ag["repair_rounds_used"], 2)
            self.assertEqual(t06_ag["rounds"][1]["error_code"], "ILLEGAL_INTERFACE")
            self.assertFalse(t06_ag["rounds"][1]["sim_ran"])
            self.assertTrue(t06_ag["task_passed"])

            # 3) Anti-fake-repeat 4-tuple cache key verification
            cache_dir = out_dir / "llm_cache"
            for tid in ("T05", "T06", "T07", "T08"):
                pl_reps = next(t for t in data["tasks"] if t["task_id"] == tid)["arms"]["pure_llm"]["repeats"]
                keys = [tuple(r["cache_key"]) for r in pl_reps]
                self.assertEqual(len(set(keys)), 3, f"{tid} pure_llm repeats collided in cache keys: {keys}")
                # Same prompt -> identical req_sha12 across r1/r2/r3, distinct repeat index!
                self.assertEqual(len({k[3] for k in keys}), 1)
                self.assertEqual([k[2] for k in keys], ["r1", "r2", "r3"])

            # Report generated cleanly
            rep_md = out_dir / "M3评测报告.md"
            self.assertTrue(rep_md.is_file())
            md_txt = rep_md.read_text(encoding="utf-8")
            self.assertIn(data["freeze_verification"]["bundle_sha256"], md_txt)
            self.assertIn("4 组对照总览", md_txt)
            self.assertIn("`T02`", md_txt)

            # 4) Offline --mode replay reproduces representative tasks identically with 0 network calls!
            replay_dir = root / "m3_replay"
            buf_rep = io.StringIO()
            with redirect_stdout(buf_rep):
                rc_rep = v15.main([
                    "eval-m3",
                    "--replay",
                    "--out",
                    str(replay_dir),
                    "--cache-dir",
                    str(cache_dir),
                    "--backend",
                    "rk4",
                    "--tasks",
                    "T02,T05,T07",
                    "--repeats",
                    "3",
                    "--json",
                ])
            self.assertEqual(rc_rep, 0)
            rep_data = json.loads(buf_rep.getvalue())
            self.assertEqual(rep_data["meta"]["mode"], "replay")
            self.assertEqual(rep_data["meta"]["cache_mode"], "replay_only")
            self.assertEqual(rep_data["summary"]["task_count"], 3)
            self.assertEqual(rep_data["summary"]["arms"]["v15_agent"]["tasks_passed"], 3)
            expected_sub_pl_pass = sum(
                t["arms"]["pure_llm"]["repeat_pass_count"]
                for t in data["tasks"]
                if t["task_id"] in {"T02", "T05", "T07"}
            )
            self.assertEqual(
                rep_data["summary"]["arms"]["pure_llm"]["repeat_pass_count"],
                expected_sub_pl_pass,
            )
            self.assertEqual(rep_data["summary"]["arms"]["rule_baseline"]["tasks_passed"], 2)  # T02 NL fail
            self.assertEqual(rep_data["summary"]["arms"]["grid_optimal"]["tasks_passed"], 3)

            # 5) Deleting one cache file causes --mode replay to fail strictly (never calls network)
            t05_r1_key = next(t for t in data["tasks"] if t["task_id"] == "T05")["arms"]["pure_llm"]["repeats"][0]["cache_key"]
            victim = cache_dir / f"{t05_r1_key[0]}__{t05_r1_key[1]}__{t05_r1_key[2]}__{t05_r1_key[3]}.json"
            self.assertTrue(victim.is_file())
            victim.unlink()
            res_miss = run_eval_m3(
                mode="replay",
                out_dir=root / "m3_replay_miss",
                cache_dir=cache_dir,
                sim_backend="rk4",
                task_ids=["T05"],
                repeats=1,
            )
            r1_miss = res_miss["tasks"][0]["arms"]["pure_llm"]["repeats"][0]
            self.assertEqual(r1_miss["status"], "LLM_ERROR")
            self.assertIn("replay_only", r1_miss["error"])

    def test_03_freeze_manifest_integrity_and_tamper_interception(self) -> None:
        # Live workspace freeze manifest MUST verify cleanly and carry real OMC calibration summary
        info = verify_freeze_manifest(FREEZE_MANIFEST_PATH, benchmark_path=BENCHMARK_PATH)
        self.assertTrue(info["verified"])
        self.assertTrue(info["has_omc_calibration"])
        self.assertGreaterEqual(info["files_checked"], 5)
        self.assertGreaterEqual(info["artifacts_checked"], 6)

        with tempfile.TemporaryDirectory(prefix="m3b_tamper_") as td:
            root = Path(td)

            # 1) Missing manifest -> blocked
            with self.assertRaises(FreezeIntegrityError):
                verify_freeze_manifest(root / "nonexistent_manifest.json", benchmark_path=BENCHMARK_PATH)

            # 2) Tamper 1 numeric field in benchmark copy -> blocked via API AND CLI (exit code 2)
            tampered_bench = root / "frozen_benchmark_v1.json"
            bdata = json.loads(BENCHMARK_PATH.read_text(encoding="utf-8-sig"))
            bdata["tasks"][0]["spec"]["payload_mass_kg"] = 0.31
            tampered_bench.write_text(json.dumps(bdata, ensure_ascii=False, indent=2), encoding="utf-8")
            with self.assertRaises(FreezeIntegrityError):
                verify_freeze_manifest(FREEZE_MANIFEST_PATH, benchmark_path=tampered_bench)

            buf_err = io.StringIO()
            with redirect_stderr(buf_err):
                rc_tamp = v15.main([
                    "eval-m3",
                    "--mode",
                    "mock",
                    "--out",
                    str(root / "out_tamp"),
                    "--benchmark",
                    str(tampered_bench),
                    "--manifest",
                    str(FREEZE_MANIFEST_PATH),
                ])
            self.assertEqual(rc_tamp, 2)
            self.assertIn("冻结完整性校验拦截", buf_err.getvalue())

            # 3) Tamper prompt hash in manifest copy -> blocked
            tampered_man = root / "tampered_manifest.json"
            mdata = json.loads(FREEZE_MANIFEST_PATH.read_text(encoding="utf-8-sig"))
            mdata["artifacts_sha256"]["prompt_templates_sha256"] = "0" * 64
            tampered_man.write_text(json.dumps(mdata, ensure_ascii=False, indent=2), encoding="utf-8")
            with self.assertRaises(FreezeIntegrityError):
                verify_freeze_manifest(tampered_man, benchmark_path=BENCHMARK_PATH)

            # 4) Tamper model parameters hash -> blocked
            tampered_model_man = root / "tampered_model_manifest.json"
            mdata2 = json.loads(FREEZE_MANIFEST_PATH.read_text(encoding="utf-8-sig"))
            mdata2["artifacts_sha256"]["model_parameters_sha256"] = "f" * 64
            tampered_model_man.write_text(json.dumps(mdata2, ensure_ascii=False, indent=2), encoding="utf-8")
            with self.assertRaises(FreezeIntegrityError):
                verify_freeze_manifest(tampered_model_man, benchmark_path=BENCHMARK_PATH)

    def test_04_smoke_live_budget_gate_and_uncertain_margin_conservative_fail(self) -> None:
        bench = load_frozen_benchmark(BENCHMARK_PATH)

        with tempfile.TemporaryDirectory(prefix="m3b_gate_") as td:
            root = Path(td)
            # Without explicit approved budget_policy.json, smoke & live MUST refuse immediately!
            for gated_mode in ("smoke", "live"):
                with self.assertRaises(BudgetBlockedError):
                    run_eval_m3(
                        mode=gated_mode,
                        out_dir=root / f"no_auth_{gated_mode}",
                        sim_backend="rk4",
                    )

            # With explicit approved budget_policy.json + injected mock transport, smoke runs ONLY T00_smoke (repeats=1)
            smoke_dir = root / "smoke_eval"
            smoke_dir.mkdir(parents=True, exist_ok=True)
            pol = build_eval_budget_policy(
                smoke_dir,
                bench,
                approval_note="unit test smoke approval",
            )
            write_budget_policy(smoke_dir, pol)
            smoke_res = run_eval_m3(
                mode="smoke",
                out_dir=smoke_dir,
                sim_backend="rk4",
                transport=_MockEvalTransport(),
            )
            self.assertEqual(len(smoke_res["tasks"]), 1)
            self.assertEqual(smoke_res["tasks"][0]["task_id"], "T00_smoke")
            self.assertEqual(smoke_res["summary"]["arms"]["v15_agent"]["tasks_passed"], 1)
            self.assertEqual(smoke_res["summary"]["arms"]["pure_llm"]["repeat_total_count"], 1)

        # Conservative UNCERTAIN_MARGIN counting check in summarize_eval_results
        synth_records = [
            {
                "task_id": "T_BOUND",
                "category": "free_selection_dynamic_trap",
                "expected_feasible": True,
                "arms": {
                    "v15_agent": {
                        "status": "UNCERTAIN_MARGIN",
                        "task_passed": False,
                        "physics_passed": False,
                        "physics_false_pass": False,
                        "overall_false_pass": False,
                        "uncertain_margin": True,
                        "nl_check": {"applicable": False, "passed": True},
                        "repair_rounds_used": 1,
                        "llm_calls": 2,
                        "cache_hits": 0,
                        "sim_runs": 2,
                        "total_cost_usd": "0.01",
                    },
                    "pure_llm": {
                        "repeats": [
                            {"repeat_id": "r1", "task_passed": False, "false_pass": True, "uncertain_margin": True},
                            {"repeat_id": "r2", "task_passed": True, "false_pass": False, "uncertain_margin": False},
                            {"repeat_id": "r3", "task_passed": False, "false_pass": True, "uncertain_margin": False},
                        ],
                        "new_llm_calls": 2,
                        "cache_hits": 0,
                        "sim_runs": 3,
                        "total_cost_usd": "0.01",
                    },
                    "rule_baseline": {
                        "status": "UNCERTAIN_MARGIN",
                        "task_passed": False,
                        "physics_passed": False,
                        "physics_false_pass": False,
                        "overall_false_pass": False,
                        "uncertain_margin": True,
                        "nl_check": {"applicable": False, "passed": True},
                        "sim_runs": 1,
                    },
                    "grid_optimal": {
                        "status": "PASS",
                        "task_passed": True,
                        "uncertain_margin_skips": 1,
                        "final_config": {"m_total_kg": 5.0},
                    },
                },
            }
        ]
        agg = summarize_eval_results(synth_records, repeats=3)
        self.assertEqual(agg["arms"]["v15_agent"]["tasks_passed"], 0)
        self.assertEqual(agg["arms"]["v15_agent"]["uncertain_margin_count"], 1)
        self.assertEqual(agg["arms"]["pure_llm"]["uncertain_margin_repeats"], 1)
        self.assertEqual(agg["arms"]["rule_baseline"]["uncertain_margin_count"], 1)
        self.assertEqual(agg["arms"]["grid_optimal"]["uncertain_margin_skips"], 1)

    def test_05_eval_package_zero_legacy_imports(self) -> None:
        eval_dir = WEEK16_DIR / "packs" / "multirotor_uav" / "eval"
        for pyf in sorted(eval_dir.glob("*.py")):
            tree = ast.parse(pyf.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(alias.name.startswith(("v14_", "week14", "week15")), f"{pyf.name}: {alias.name}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    self.assertFalse(node.module.startswith(("v14_", "week14", "week15")), f"{pyf.name}: {node.module}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
