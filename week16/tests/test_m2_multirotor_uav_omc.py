"""Phase M2 Step 3 real OpenModelica (OMC) verification test suite (0 API cost).

Guarded by ``V15_RUN_OMC=1`` so default offline ``unittest discover`` skips it cleanly.
Run explicitly outside sandbox (only the OMC execution step needs unsandboxed access):

    $env:V15_RUN_OMC="1"; python -X utf8 -B -m unittest tests.test_m2_multirotor_uav_omc -v

Verifies:
1. ``MultirotorMissionProbe.mo`` single-compile template cache under ``week16/results/omc-work/``
   and second-run cache hit (zero recompilation, unchanged exe mtime);
2. ``demo_pass_4s_x4`` -> PASS (R1-R6 all PASS, 4 scenarios + SVG/trajectory/judge outputs);
3. ``demo_dynamic_trap_4s_x4`` -> FAIL (R2/R3 FAIL, R6 PASS) -> canonical ``switch_kit`` (6S 15in)
   + ``switch_rotor_config`` (X6) derived versions -> PASS (R1-R6 all PASS);
4. External ``synthetic_fixture`` IDS override (``demo_synthetic_override_pass``) -> derived ``v2``
   with SHA-256 receipt -> PASS (R1-R6 all PASS);
5. ``demo_collapse_r6_probe`` -> FAIL with ``R6=FAIL`` & ``R2=PASS`` (voltage collapse early stop
   never false-PASSes);
6. Long-range mission (``t_mission_end > 1800 s``, exceeding compiled default ``stop_time=1800``) ->
   dynamic ``stopTime`` in ``-overrideFile`` takes effect and completes mission (``R6=PASS``, PASS);
7. OMC vs pure-Python RK4 (``reference_solver.py``) key-metric agreement ``< 0.5%`` across all
   non-collapsed scenarios and 100% verdict/flag agreement, archiving evidence to
   ``week16/results/m2_omc_verification_report.json``.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from typing import Any

WEEK16_DIR = Path(__file__).resolve().parents[1]
if str(WEEK16_DIR) not in sys.path:
    sys.path.insert(0, str(WEEK16_DIR))

from mbse_core.runtime.omc_runner import OMC_WORK_ROOT  # noqa: E402
from mbse_core.runtime.project_store import read_project_manifest  # noqa: E402
from mbse_core.sysml.parser import ensure_parser_warmed  # noqa: E402
from packs.multirotor_uav.catalog import load_catalog  # noqa: E402
from packs.multirotor_uav.ids_override import apply_ids_override  # noqa: E402
from packs.multirotor_uav.modelica_gen import get_template_mo_text_and_sha256  # noqa: E402
from packs.multirotor_uav.pack import MultirotorUavPack  # noqa: E402
from packs.multirotor_uav.reference_solver import compute_dynamic_stop_time, simulate_mission_rk4  # noqa: E402
from packs.multirotor_uav.versions import (  # noqa: E402
    apply_design_decision,
    list_versions,
    switch_kit,
    switch_rotor_config,
)

EXPECTED_FROZEN_L0_SHA256 = "94bd4e68ed36a61f9eaff6032d8bbc759e2cf412c32b826ccdf15178b097aed9"
REPORT_OUT_PATH = WEEK16_DIR / "results" / "m2_omc_verification_report.json"

COMPARED_NUMERIC_KEYS: tuple[str, ...] = (
    "t_end_s",
    "soc_end",
    "v_bus_min_v",
    "v_cell_min_v",
    "i_pack_max_a",
    "i_esc_max_a",
    "p_load_max_w",
    "twr_static",
    "twr_min_dynamic",
    "dynamic_thrust_ratio",
    "e_ocv_wh",
)

COMPARED_FLAG_KEYS: tuple[str, ...] = (
    "voltage_collapsed",
    "thrust_saturated",
    "esc_overcurrent",
    "undervoltage",
    "c_rate_exceeded",
    "soc_low",
    "mission_incomplete",
)


def _rel_diff_pct(omc_val: float, rk4_val: float) -> float:
    a = float(omc_val)
    b = float(rk4_val)
    if abs(a) < 1e-12 and abs(b) < 1e-12:
        return 0.0
    denom = max(abs(b), abs(a), 1e-9)
    return abs(a - b) / denom * 100.0


def _scenario_order() -> tuple[str, ...]:
    return ("mission_lower", "mission_upper", "cda_minus20", "cda_plus20")


@unittest.skipUnless(
    os.environ.get("V15_RUN_OMC", "").strip() == "1",
    "Real OMC verification skipped by default; set V15_RUN_OMC=1 to execute.",
)
class TestM2MultirotorUavRealOmc(unittest.TestCase):
    pack: MultirotorUavPack
    cat: Any
    report_cases: list[dict[str, Any]]
    cache_evidence: dict[str, Any]

    @classmethod
    def setUpClass(cls) -> None:
        ensure_parser_warmed(announce=False)
        cls.pack = MultirotorUavPack()
        cls.cat = load_catalog()
        if cls.cat.frozen_l0_sha256 != EXPECTED_FROZEN_L0_SHA256:
            raise AssertionError(
                f"kits.json frozen_l0_sha256 drifted: {cls.cat.frozen_l0_sha256} != {EXPECTED_FROZEN_L0_SHA256}"
            )
        cls.report_cases = []
        cls.cache_evidence = {}

    @classmethod
    def tearDownClass(cls) -> None:
        if os.environ.get("V15_RUN_OMC", "").strip() != "1":
            return
        if not getattr(cls, "report_cases", None):
            return
        _, tpl_sha = get_template_mo_text_and_sha256()
        all_non_collapsed_diffs = [
            sc["max_rel_diff_pct"]
            for case in cls.report_cases
            for sc in case["scenarios"].values()
            if not sc["collapsed"]
        ]
        payload = {
            "schema_version": "v15-m2-step3-omc-report-1.0",
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "frozen_l0_sha256": cls.cat.frozen_l0_sha256,
            "template_sha256": tpl_sha,
            "omc_work_root": str(OMC_WORK_ROOT.resolve()),
            "cache_evidence": cls.cache_evidence,
            "global_max_non_collapsed_rel_diff_pct": round(max(all_non_collapsed_diffs), 6)
            if all_non_collapsed_diffs
            else None,
            "cases": cls.report_cases,
        }
        REPORT_OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
        REPORT_OUT_PATH.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    def _verify_omc_vs_rk4(
        self,
        *,
        case_id: str,
        project_dir: Path,
        omc_sim: Any,
        max_rel_diff_pct: float = 0.5,
    ) -> dict[str, Any]:
        """Cross-check OMC outputs against independent RK4 on the exact manifest & judge verdict."""
        manifest = json.loads((project_dir / "manifest.json").read_text(encoding="utf-8"))
        omc_judge = json.loads((project_dir / "judge.json").read_text(encoding="utf-8"))
        self.assertEqual(omc_judge["backend"], "omc")
        self.assertTrue((project_dir / "trajectory.json").is_file())
        self.assertTrue((project_dir / "flight_profile.svg").is_file())
        self.assertEqual(omc_sim.scenario_count, 4)
        self.assertEqual(set(omc_sim.csv_paths.keys()), set(_scenario_order()))
        for sid, cpath in omc_sim.csv_paths.items():
            self.assertTrue(Path(cpath).is_file(), f"Missing OMC CSV for {sid}")
            self.assertGreater(Path(cpath).stat().st_size, 0, f"Empty OMC CSV for {sid}")

        omc_all = omc_judge["details"]["all_scenarios"]
        scenarios_report: dict[str, Any] = {}

        for sid in _scenario_order():
            ov = manifest["scenarios"][sid]
            omc_sc = omc_all[sid]
            rk4_sc = simulate_mission_rk4(ov, dt=0.05, record_trajectory=False)

            # Integration self-check must hold on non-collapsed runs
            omc_collapsed = bool(omc_sc["flags"]["voltage_collapsed"])
            rk4_collapsed = bool(rk4_sc["flags"]["voltage_collapsed"])
            self.assertEqual(
                omc_collapsed,
                rk4_collapsed,
                f"[{case_id}/{sid}] collapse mismatch: OMC={omc_collapsed} vs RK4={rk4_collapsed}",
            )
            self.assertEqual(
                bool(omc_sc["mission_completed"]),
                bool(rk4_sc["mission_completed"]),
                f"[{case_id}/{sid}] mission_completed mismatch",
            )

            diffs: dict[str, dict[str, float]] = {}
            for k in COMPARED_NUMERIC_KEYS:
                ov_num = float(omc_sc[k])
                rv_num = float(rk4_sc[k])
                rd = _rel_diff_pct(ov_num, rv_num)
                diffs[k] = {
                    "omc": round(ov_num, 6),
                    "rk4": round(rv_num, 6),
                    "rel_diff_pct": round(rd, 6),
                }

            sc_max_diff = max(d["rel_diff_pct"] for d in diffs.values())
            flags_match = all(
                bool(omc_sc["flags"][fk]) == bool(rk4_sc["flags"][fk]) for fk in COMPARED_FLAG_KEYS
            ) and (
                bool(omc_sc["voltage_extrapolation_warn"]) == bool(rk4_sc["voltage_extrapolation_warn"])
            )

            if not omc_collapsed:
                self.assertTrue(
                    omc_sc["integration_self_check"]["ok"],
                    f"[{case_id}/{sid}] OMC integration self-check failed: {omc_sc['integration_self_check']}",
                )
                self.assertTrue(
                    flags_match,
                    f"[{case_id}/{sid}] flag mismatch: OMC={omc_sc['flags']} RK4={rk4_sc['flags']}",
                )
                for k, d in diffs.items():
                    self.assertLess(
                        d["rel_diff_pct"],
                        max_rel_diff_pct,
                        f"[{case_id}/{sid}] metric {k} exceeded {max_rel_diff_pct}%: "
                        f"OMC={d['omc']} vs RK4={d['rk4']} ({d['rel_diff_pct']:.4f}%)",
                    )

            scenarios_report[sid] = {
                "collapsed": omc_collapsed,
                "mission_completed": bool(omc_sc["mission_completed"]),
                "flags_match": flags_match,
                "omc_integration_ok": bool(omc_sc["integration_self_check"]["ok"]),
                "omc_max_int_err": max(
                    float(omc_sc["integration_self_check"]["energy_balance_rel_err"]),
                    float(omc_sc["integration_self_check"]["coulomb_rel_err"]),
                ),
                "max_rel_diff_pct": round(sc_max_diff, 6),
                "metrics": diffs,
            }

        # Re-run RK4 through pack pipeline on an isolated copy of the exact model.sysml to verify R1..R6 parity
        with tempfile.TemporaryDirectory(prefix="v15_m2_rk4_cmp_") as rtd:
            rdir = Path(rtd) / "rk4_ref"
            rdir.mkdir(parents=True, exist_ok=True)
            (rdir / "model.sysml").write_bytes((project_dir / "model.sysml").read_bytes())
            (rdir / "project.json").write_bytes((project_dir / "project.json").read_bytes())
            self.assertEqual(self.pack.confirm_design(rdir, actor="rk4_parity").status, "CONFIRMED")
            rk4_sim = self.pack.run_simulation(rdir, backend="rk4")
            rk4_judge = json.loads((rdir / "judge.json").read_text(encoding="utf-8"))

        self.assertEqual(omc_sim.status, rk4_sim.status, f"[{case_id}] overall verdict mismatch")
        req_statuses_omc = {rid: r["status"] for rid, r in omc_judge["requirements"].items()}
        req_statuses_rk4 = {rid: r["status"] for rid, r in rk4_judge["requirements"].items()}
        self.assertEqual(
            req_statuses_omc,
            req_statuses_rk4,
            f"[{case_id}] R1..R6 mismatch: OMC={req_statuses_omc} vs RK4={req_statuses_rk4}",
        )

        case_entry = {
            "case_id": case_id,
            "version_id": omc_judge["version_id"],
            "verdict_omc": omc_judge["verdict"],
            "verdict_rk4": rk4_judge["verdict"],
            "requirements_omc": req_statuses_omc,
            "requirements_rk4": req_statuses_rk4,
            "mission_duration_s": manifest["mission_duration_s"],
            "dynamic_stop_time_s": manifest["dynamic_stop_time_s"],
            "compile_info": omc_judge["details"].get("compile_info", {}),
            "elapsed_s": omc_sim.elapsed_s,
            "scenarios": scenarios_report,
        }
        self.report_cases.append(case_entry)
        return case_entry

    def test_01_template_single_compile_cache_hit_and_demo_pass_4s_x4(self) -> None:
        dc_pass = self.cat.demo_cases["demo_pass_4s_x4"]
        _, tpl_sha = get_template_mo_text_and_sha256()

        with tempfile.TemporaryDirectory(prefix="v15_m2_omc_pass_") as td:
            pdir = self.pack.new_project(Path(td) / "uav_pass", spec_overrides=dc_pass)
            self.assertEqual(self.pack.read_spec(pdir).status, "ok")
            self.assertEqual(self.pack.build_sysml(pdir).status, "ok")
            self.assertEqual(self.pack.confirm_design(pdir, actor="omc_qa").status, "CONFIRMED")

            # Run 1: force cold template compile into week16/results/omc-work/uav_tpl_<sha12>/
            sim_cold = self.pack.run_simulation(pdir, backend="omc", recompile=True)
            self.assertEqual(sim_cold.status, "PASS", sim_cold.issues)
            judge_cold = json.loads((pdir / "judge.json").read_text(encoding="utf-8"))
            cinfo_cold = judge_cold["details"]["compile_info"]
            self.assertFalse(cinfo_cold["cache_hit"])
            self.assertEqual(cinfo_cold["template_sha256"], tpl_sha)

            exe_path = Path(cinfo_cold["exe_path"]).resolve()
            cache_dir = Path(cinfo_cold["cache_dir"]).resolve()
            self.assertTrue(exe_path.is_file())
            self.assertTrue(cache_dir.is_relative_to(OMC_WORK_ROOT.resolve()))
            self.assertTrue((cache_dir / "cache_meta.json").is_file())
            mtime_cold = exe_path.stat().st_mtime_ns

            # Run 2: second run MUST hit template cache with zero recompilation
            sim_warm = self.pack.run_simulation(pdir, backend="omc", recompile=False)
            self.assertEqual(sim_warm.status, "PASS", sim_warm.issues)
            judge_warm = json.loads((pdir / "judge.json").read_text(encoding="utf-8"))
            cinfo_warm = judge_warm["details"]["compile_info"]
            self.assertTrue(cinfo_warm["cache_hit"])
            self.assertEqual(Path(cinfo_warm["exe_path"]).resolve(), exe_path)
            self.assertEqual(exe_path.stat().st_mtime_ns, mtime_cold)

            self.cache_evidence.update(
                {
                    "cache_dir": str(cache_dir),
                    "exe_name": exe_path.name,
                    "template_sha256": tpl_sha,
                    "cold_compile_elapsed_s": cinfo_cold.get("compile_elapsed_s"),
                    "cold_total_elapsed_s": sim_cold.elapsed_s,
                    "warm_total_elapsed_s": sim_warm.elapsed_s,
                    "warm_cache_hit": bool(cinfo_warm["cache_hit"]),
                    "exe_mtime_unchanged": exe_path.stat().st_mtime_ns == mtime_cold,
                }
            )

            # Verify all 8 requirements (R1..R8) PASS + OMC vs RK4 < 0.5% across all 4 scenarios
            self.assertEqual(
                {rid: r["status"] for rid, r in judge_warm["requirements"].items()},
                {f"R{i}": "PASS" for i in range(1, 9)},
            )
            self._verify_omc_vs_rk4(
                case_id="demo_pass_4s_x4",
                project_dir=pdir,
                omc_sim=sim_warm,
            )

    def test_02_demo_dynamic_trap_fail_and_upgrade_6s_15in_x6_flip_green(self) -> None:
        dc_trap = self.cat.demo_cases["demo_dynamic_trap_4s_x4"]

        with tempfile.TemporaryDirectory(prefix="v15_m2_omc_trap_") as td:
            pdir = self.pack.new_project(Path(td) / "uav_trap", spec_overrides=dc_trap)
            self.assertEqual(self.pack.read_spec(pdir).status, "ok")
            self.assertEqual(self.pack.build_sysml(pdir).status, "ok")
            self.assertEqual(self.pack.confirm_design(pdir, actor="omc_qa").status, "CONFIRMED")

            # v1 baseline (4S 10in X4): MUST FAIL dynamically under OMC (R2/R3 FAIL, R6 PASS)
            sim_v1 = self.pack.run_simulation(pdir, backend="omc")
            self.assertEqual(sim_v1.status, "FAIL", sim_v1.issues)
            judge_v1 = json.loads((pdir / "judge.json").read_text(encoding="utf-8"))
            self.assertTrue(judge_v1["details"]["compile_info"]["cache_hit"])
            self.assertEqual(judge_v1["requirements"]["R2"]["status"], "FAIL")
            self.assertEqual(judge_v1["requirements"]["R3"]["status"], "FAIL")
            self.assertEqual(judge_v1["requirements"]["R6"]["status"], "PASS")

            dg_v1 = self.pack.diagnose(pdir, save=False)
            self.assertEqual(dg_v1.details["minimal_upgrade"]["kit_id"], "kit_6s_18in_heavy")
            self.assertEqual(dg_v1.details["minimal_upgrade"]["rotor_config"], "X4")
            self.assertTrue(
                any(
                    c["kit_id"] == "kit_6s_15in_medium" and c["rotor_config"] == "X6"
                    for c in dg_v1.details["feasible_candidates"]
                )
            )

            self._verify_omc_vs_rk4(
                case_id="demo_dynamic_trap_4s_x4_v1",
                project_dir=pdir,
                omc_sim=sim_v1,
            )

            # Canonical upgrade from model.sysml: switch_kit (6S 15in -> v2) + switch_rotor_config (X6 -> v3)
            sw_kit = switch_kit(
                pdir,
                kit_id="kit_6s_15in_medium",
                battery_id="tattu_plus_6s_10000mah_25c",
            )
            self.assertEqual(sw_kit["status"], "ok")
            self.assertEqual(sw_kit["version_id"], "v2")

            sw_rot = switch_rotor_config(pdir, rotor_config="X6")
            self.assertEqual(sw_rot["status"], "ok")
            self.assertEqual(sw_rot["version_id"], "v3")
            self.assertEqual(list_versions(pdir), ["v1", "v2", "v3"])
            self.assertFalse((pdir / "ids_overrides.json").exists())

            self.assertEqual(self.pack.confirm_design(pdir, actor="omc_qa").status, "CONFIRMED")
            sim_up = self.pack.run_simulation(pdir, backend="omc")
            self.assertEqual(sim_up.status, "PASS", sim_up.issues)
            judge_up = json.loads((pdir / "judge.json").read_text(encoding="utf-8"))
            self.assertTrue(judge_up["details"]["compile_info"]["cache_hit"])
            self.assertEqual(
                {rid: r["status"] for rid, r in judge_up["requirements"].items()},
                {f"R{i}": "PASS" for i in range(1, 9)},
            )

            self._verify_omc_vs_rk4(
                case_id="demo_dynamic_trap_upgrade_6s_15in_x6",
                project_dir=pdir,
                omc_sim=sim_up,
            )

    def test_03_synthetic_fixture_override_flip_green_omc(self) -> None:
        dc_trap = self.cat.demo_cases["demo_dynamic_trap_4s_x4"]
        dc_syn = self.cat.demo_cases["demo_synthetic_override_pass"]
        bat_ov = dc_syn["battery_override"]

        with tempfile.TemporaryDirectory(prefix="v15_m2_omc_syn_") as td:
            root = Path(td)
            pdir = self.pack.new_project(root / "uav_syn", spec_overrides=dc_trap)
            self.assertEqual(self.pack.read_spec(pdir).status, "ok")
            self.assertEqual(self.pack.build_sysml(pdir).status, "ok")

            ov_file = root / "synthetic_battery_override.json"
            ov_file.write_text(
                json.dumps(
                    {
                        "fixture_kind": dc_syn["fixture_kind"],
                        "source_url": "local://synthetic_4s_low_r_high_cap_fixture",
                        "units": {
                            "battery": {
                                "rPackOhm": {
                                    "value": bat_ov["rPackOhm"],
                                    "origin_level": "L2",
                                    "origin_ref": "syn_fixture_rpack",
                                },
                                "capacityAh": {
                                    "value": bat_ov["capacityAh"],
                                    "origin_level": "L2",
                                    "origin_ref": "syn_fixture_cap",
                                },
                                "massKg": {
                                    "value": bat_ov["massKg"],
                                    "origin_level": "L2",
                                    "origin_ref": "syn_fixture_mass",
                                },
                            }
                        },
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            applied = apply_ids_override(pdir, ov_file, confirm=True, actor="omc_qa")
            self.assertEqual(applied["status"], "ok")
            self.assertEqual(applied["version_id"], "v2")
            self.assertTrue(Path(applied["receipt_path"]).is_file())
            self.assertEqual(read_project_manifest(pdir).metadata["current_version"], "v2")
            self.assertFalse((pdir / "ids_overrides.json").exists())

            self.assertEqual(self.pack.confirm_design(pdir, actor="omc_qa").status, "CONFIRMED")
            sim_v2 = self.pack.run_simulation(pdir, backend="omc")
            self.assertEqual(sim_v2.status, "PASS", sim_v2.issues)
            judge_v2 = json.loads((pdir / "judge.json").read_text(encoding="utf-8"))
            self.assertTrue(judge_v2["details"]["compile_info"]["cache_hit"])
            self.assertEqual(
                {rid: r["status"] for rid, r in judge_v2["requirements"].items()},
                {f"R{i}": "PASS" for i in range(1, 9)},
            )

            self._verify_omc_vs_rk4(
                case_id="demo_synthetic_override_pass_v2",
                project_dir=pdir,
                omc_sim=sim_v2,
            )

    def test_04_demo_collapse_r6_probe_omc(self) -> None:
        dc_col = dict(self.cat.demo_cases["demo_collapse_r6_probe"])
        r_ov = dc_col.pop("override_r_pack_ohm")

        with tempfile.TemporaryDirectory(prefix="v15_m2_omc_col_") as td:
            root = Path(td)
            pdir = self.pack.new_project(root / "uav_collapse", spec_overrides=dc_col)
            self.assertEqual(self.pack.read_spec(pdir).status, "ok")
            self.assertEqual(self.pack.build_sysml(pdir).status, "ok")

            ov_file = root / "high_r_collapse.json"
            ov_file.write_text(
                json.dumps(
                    {
                        "fixture_kind": "synthetic_fixture",
                        "units": {"battery": {"rPackOhm": r_ov}},
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(apply_ids_override(pdir, ov_file, confirm=True, actor="omc_qa")["status"], "ok")
            self.assertEqual(self.pack.confirm_design(pdir, actor="omc_qa").status, "CONFIRMED")

            sim_col = self.pack.run_simulation(pdir, backend="omc")
            self.assertEqual(sim_col.status, "FAIL", sim_col.issues)
            judge_col = json.loads((pdir / "judge.json").read_text(encoding="utf-8"))
            self.assertTrue(judge_col["details"]["compile_info"]["cache_hit"])
            self.assertEqual(judge_col["requirements"]["R6"]["status"], "FAIL")
            self.assertEqual(judge_col["requirements"]["R2"]["status"], "PASS")
            self.assertFalse(judge_col["metrics_by_key"]["mission.completed"])
            self.assertTrue(judge_col["details"]["all_scenarios"]["mission_upper"]["flags"]["voltage_collapsed"])
            self.assertGreater(judge_col["metrics_by_key"]["battery.soc_end"], 0.50)

            dg = self.pack.diagnose(pdir, save=False)
            self.assertEqual(dg.root_cause_code, "VOLTAGE_COLLAPSE")

            self._verify_omc_vs_rk4(
                case_id="demo_collapse_r6_probe",
                project_dir=pdir,
                omc_sim=sim_col,
            )

    def test_05_long_range_dynamic_stoptime_exceeds_compiled_default_omc(self) -> None:
        # Mission duration ~1887.38 s (> compiled template default stop_time=1800.0 s),
        # dynamic stopTime = max(60, 1.15 * t_mission_end + 30) ~ 2200.49 s.
        # Proves -overrideFile stopTime genuinely overrides compiled default and prevents false R6=FAIL.
        long_spec = {
            "kit_id": "kit_6s_15in_medium",
            "battery_id": "tattu_plus_6s_10000mah_25c",
            "rotor_config": "X4",
            "wheelbase_m": 0.68,
            "payload_mass_kg": 0.10,
            "range_oneway_m": 5200.0,
            "cruise_alt_m": 30.0,
            "target_hover_s": 360.0,
            "cruise_speed_mps": 7.0,
            "min_twr": 2.0,
            "min_soc_end": 0.10,
            "v_cutoff_cell_v": 3.50,
        }

        with tempfile.TemporaryDirectory(prefix="v15_m2_omc_long_") as td:
            pdir = self.pack.new_project(Path(td) / "uav_long", spec_overrides=long_spec)
            self.assertEqual(self.pack.read_spec(pdir).status, "ok")
            self.assertEqual(self.pack.build_sysml(pdir).status, "ok")
            self.assertEqual(self.pack.confirm_design(pdir, actor="omc_qa").status, "CONFIRMED")

            sim_long = self.pack.run_simulation(pdir, backend="omc")
            self.assertEqual(sim_long.status, "PASS", sim_long.issues)
            manifest = json.loads((pdir / "manifest.json").read_text(encoding="utf-8"))
            judge_long = json.loads((pdir / "judge.json").read_text(encoding="utf-8"))

            self.assertGreater(manifest["mission_duration_s"], 1800.0)
            self.assertGreater(manifest["dynamic_stop_time_s"], 2100.0)
            self.assertAlmostEqual(
                manifest["dynamic_stop_time_s"],
                compute_dynamic_stop_time(manifest["base_params"]),
                places=3,
            )
            self.assertTrue(judge_long["details"]["compile_info"]["cache_hit"])
            self.assertEqual(judge_long["requirements"]["R6"]["status"], "PASS")
            self.assertTrue(judge_long["metrics_by_key"]["mission.completed"])
            for sid in _scenario_order():
                sc = judge_long["details"]["all_scenarios"][sid]
                self.assertGreater(sc["t_end_s"], 1800.0, f"{sid} truncated at compiled default stopTime=1800s")
                self.assertGreaterEqual(sc["t_end_s"], manifest["mission_duration_s"] - 1e-2)

            self._verify_omc_vs_rk4(
                case_id="long_range_dynamic_stoptime_gt1800s",
                project_dir=pdir,
                omc_sim=sim_long,
            )

    def test_06_tier3_heavy_kit_and_new_lipo_batteries_omc(self) -> None:
        """Real OMC cross-check (< 0.5% vs RK4) for Tier-3 kit_6s_18in_heavy + new LiPo batteries (22Ah, 16Ah, 3.7Ah)."""
        with tempfile.TemporaryDirectory(prefix="v15_m21_omc_tier3_") as td:
            root = Path(td)

            # 1) Tier-3 kit_6s_18in_heavy (X6) + tattu_6s_22000mah_30c heavy-lift mission
            p_heavy = self.pack.new_project(
                root / "uav_tier3_x6_22ah",
                spec_overrides={
                    "kit_id": "kit_6s_18in_heavy",
                    "battery_id": "tattu_6s_22000mah_30c",
                    "rotor_config": "X6",
                    "wheelbase_m": 1.10,
                    "payload_mass_kg": 2.5,
                    "range_oneway_m": 2000.0,
                    "cruise_alt_m": 40.0,
                    "target_hover_s": 300.0,
                    "cruise_speed_mps": 9.0,
                },
            )
            self.assertEqual(self.pack.read_spec(p_heavy).status, "ok")
            self.assertEqual(self.pack.build_sysml(p_heavy).status, "ok")
            self.assertEqual(self.pack.confirm_design(p_heavy, actor="omc_qa").status, "CONFIRMED")
            sim_heavy = self.pack.run_simulation(p_heavy, backend="omc")
            self.assertEqual(sim_heavy.status, "PASS", sim_heavy.issues)
            j_heavy = json.loads((p_heavy / "judge.json").read_text(encoding="utf-8"))
            self.assertTrue(j_heavy["details"]["compile_info"]["cache_hit"])
            self.assertEqual(
                {rid: r["status"] for rid, r in j_heavy["requirements"].items()},
                {f"R{i}": "PASS" for i in range(1, 9)},
            )
            self._verify_omc_vs_rk4(
                case_id="tier3_kit_6s_18in_heavy_x6_22ah",
                project_dir=p_heavy,
                omc_sim=sim_heavy,
            )

            # 2) Tier-2 failing long-range -> atomic apply_design_decision to Tier-3 kit_6s_18in_heavy (X4) + tattu_6s_16000mah_30c
            p_lr = self.pack.new_project(
                root / "uav_tier3_x4_16ah",
                spec_overrides={
                    "kit_id": "kit_6s_15in_medium",
                    "battery_id": "tattu_plus_6s_10000mah_25c",
                    "rotor_config": "X4",
                    "wheelbase_m": 0.68,
                    "payload_mass_kg": 1.5,
                    "range_oneway_m": 3500.0,
                    "cruise_alt_m": 40.0,
                    "target_hover_s": 300.0,
                    "cruise_speed_mps": 9.0,
                },
            )
            self.assertEqual(self.pack.read_spec(p_lr).status, "ok")
            self.assertEqual(self.pack.build_sysml(p_lr).status, "ok")
            dec = apply_design_decision(
                p_lr,
                {
                    "action": "apply_design_decision",
                    "kit_id": "kit_6s_18in_heavy",
                    "battery_id": "tattu_6s_16000mah_30c",
                    "rotor_config": "X4",
                    "cruise_speed_mps": 9.0,
                    "rationale": "Atomic upgrade to Tier-3 heavy kit + 16Ah LiPo for 3.5 km mission",
                },
            )
            self.assertEqual(dec["version_id"], "v2")
            self.assertEqual(list_versions(p_lr), ["v1", "v2"])
            self.assertEqual(self.pack.confirm_design(p_lr, actor="omc_qa").status, "CONFIRMED")
            sim_lr = self.pack.run_simulation(p_lr, backend="omc")
            self.assertEqual(sim_lr.status, "PASS", sim_lr.issues)
            j_lr = json.loads((p_lr / "judge.json").read_text(encoding="utf-8"))
            self.assertEqual(
                {rid: r["status"] for rid, r in j_lr["requirements"].items()},
                {f"R{i}": "PASS" for i in range(1, 9)},
            )
            self._verify_omc_vs_rk4(
                case_id="tier3_kit_6s_18in_heavy_x4_16ah_atomic_v2",
                project_dir=p_lr,
                omc_sim=sim_lr,
            )

            # 3) New light 4S 3700mAh LiPo battery real OMC cross-check
            p_light = self.pack.new_project(
                root / "uav_4s_3700mah",
                spec_overrides={
                    "kit_id": "kit_4s_10in_light",
                    "battery_id": "tattu_4s_3700mah_45c",
                    "rotor_config": "X4",
                    "wheelbase_m": 0.48,
                    "payload_mass_kg": 0.15,
                    "range_oneway_m": 300.0,
                    "cruise_alt_m": 25.0,
                    "target_hover_s": 120.0,
                    "cruise_speed_mps": 7.0,
                },
            )
            self.assertEqual(self.pack.read_spec(p_light).status, "ok")
            self.assertEqual(self.pack.build_sysml(p_light).status, "ok")
            self.assertEqual(self.pack.confirm_design(p_light, actor="omc_qa").status, "CONFIRMED")
            sim_light = self.pack.run_simulation(p_light, backend="omc")
            self.assertEqual(sim_light.status, "PASS", sim_light.issues)
            j_light = json.loads((p_light / "judge.json").read_text(encoding="utf-8"))
            self.assertEqual(
                {rid: r["status"] for rid, r in j_light["requirements"].items()},
                {f"R{i}": "PASS" for i in range(1, 9)},
            )
            self._verify_omc_vs_rk4(
                case_id="new_battery_4s_3700mah_x4",
                project_dir=p_light,
                omc_sim=sim_light,
            )

    def test_07_p01_r7_thrust_saturation_and_r8_pack_overcurrent_omc(self) -> None:
        """Real OMC cross-check confirming R7 (THRUST_SATURATED) and R8 (PACK_OVERCURRENT) plug false PASS identically to RK4."""
        with tempfile.TemporaryDirectory(prefix="v15_m21_omc_p01_") as td:
            root = Path(td)

            # 1) Pure R7 dynamic thrust saturation under OMC
            p_sat = self.pack.new_project(
                root / "uav_omc_r7_sat",
                spec_overrides={
                    "kit_id": "kit_6s_18in_heavy",
                    "battery_id": "tattu_plus_6s_10000mah_25c",
                    "rotor_config": "X4",
                    "wheelbase_m": 0.80,
                    "payload_mass_kg": 4.7,
                    "range_oneway_m": 1500.0,
                    "cruise_alt_m": 30.0,
                    "target_hover_s": 120.0,
                    "cruise_speed_mps": 10.0,
                    "min_twr": 1.5,
                    "min_soc_end": 0.10,
                    "v_cutoff_cell_v": 3.20,
                },
            )
            self.assertEqual(self.pack.read_spec(p_sat).status, "ok")
            self.assertEqual(self.pack.build_sysml(p_sat).status, "ok")
            self.assertEqual(self.pack.confirm_design(p_sat, actor="omc_qa").status, "CONFIRMED")
            sim_sat = self.pack.run_simulation(p_sat, backend="omc")
            self.assertEqual(sim_sat.status, "FAIL")
            j_sat = json.loads((p_sat / "judge.json").read_text(encoding="utf-8"))
            self.assertEqual(j_sat["requirements"]["R7"]["status"], "FAIL")
            for ok_rid in ("R1", "R2", "R3", "R4", "R5", "R6", "R8"):
                self.assertEqual(j_sat["requirements"][ok_rid]["status"], "PASS")
            self.assertEqual(self.pack.diagnose(p_sat, save=False).root_cause_code, "THRUST_SATURATED")
            self._verify_omc_vs_rk4(
                case_id="p01_r7_thrust_saturated_tier3_x4",
                project_dir=p_sat,
                omc_sim=sim_sat,
            )

            # 2) Pure R8 pack continuous overcurrent under OMC
            p_oc = self.pack.new_project(
                root / "uav_omc_r8_oc",
                spec_overrides={
                    "kit_id": "kit_6s_18in_heavy",
                    "battery_id": "tattu_6s_16000mah_30c",
                    "rotor_config": "X4",
                    "wheelbase_m": 0.80,
                    "payload_mass_kg": 4.2,
                    "range_oneway_m": 600.0,
                    "cruise_alt_m": 30.0,
                    "target_hover_s": 60.0,
                    "cruise_speed_mps": 12.0,
                    "min_twr": 1.5,
                    "min_soc_end": 0.10,
                    "v_cutoff_cell_v": 3.20,
                },
            )
            self.assertEqual(self.pack.read_spec(p_oc).status, "ok")
            self.assertEqual(self.pack.build_sysml(p_oc).status, "ok")
            self.assertEqual(self.pack.confirm_design(p_oc, actor="omc_qa").status, "CONFIRMED")
            sim_oc = self.pack.run_simulation(p_oc, backend="omc")
            self.assertEqual(sim_oc.status, "FAIL")
            j_oc = json.loads((p_oc / "judge.json").read_text(encoding="utf-8"))
            self.assertEqual(j_oc["requirements"]["R8"]["status"], "FAIL")
            for ok_rid in ("R1", "R2", "R3", "R4", "R5", "R6", "R7"):
                self.assertEqual(j_oc["requirements"][ok_rid]["status"], "PASS")
            self.assertEqual(self.pack.diagnose(p_oc, save=False).root_cause_code, "PACK_OVERCURRENT")
            self._verify_omc_vs_rk4(
                case_id="p01_r8_pack_overcurrent_tier3_x4_16ah",
                project_dir=p_oc,
                omc_sim=sim_oc,
            )


if __name__ == "__main__":
    unittest.main()
