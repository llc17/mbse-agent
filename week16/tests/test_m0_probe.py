"""V15 M0 offline unit tests (0 API cost, runs completely inside sandbox).

Covers:
  - bench_data.json frozen L0 SHA-256 verification & primary source completeness
  - Single-component L1 fit, locked-policy LOOCV (15pt & 5pt), and L0 momentum fallback monotonicity
  - Pure-Python independent dynamic solver: explicit voltage collapse (no silent clamping),
    calibration extrapolation warning, descent no-regen power clamp, and static/dynamic
    same-power-model consistency across lower & upper bounds
  - Zero-dependency offline SVG chart generation & XML structure
  - M0-b SysML samples: zero syntax errors, complete value_span extraction & surgical patch
    round-trip, SLL fast-path lock (no brittle wall-clock assertions), and week15 isolation
"""

from __future__ import annotations

import ast
import copy
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

_WEEK16_ROOT = Path(__file__).resolve().parent.parent
if str(_WEEK16_ROOT) not in sys.path:
    sys.path.insert(0, str(_WEEK16_ROOT))

from m0_probe._vendor_v14.parser import parse_sysml, warmup_parser
from m0_probe.run_m0a_physics_probe import (
    _base_params,
    build_flight_profiles_svg,
    compute_frozen_l0_sha256,
    eval_l0_momentum_power,
    eval_propulsion_curve,
    eval_trajectory_and_power,
    evaluate_component_bench,
    evaluate_static_baseline,
    load_and_verify_bench_data,
    simulate_battery_step_python,
    simulate_dynamic_python,
    summarize_omc_run,
)
from m0_probe.run_m0b_sysml_probe import SAMPLES, _verify_value_spans


class TestM0BenchDataAndFits(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bench = load_and_verify_bench_data()
        cls.l0 = cls.bench["frozen_l0_assumptions"]

    def test_frozen_l0_sha256_integrity_and_tamper_detection(self) -> None:
        expected = self.bench["frozen_l0_sha256"]
        self.assertEqual(len(expected), 64)
        self.assertEqual(compute_frozen_l0_sha256(self.l0), expected)

        tampered = copy.deepcopy(self.l0)
        tampered["battery_4s_5000mah"]["r_pack_ohm_nominal"] = 0.049
        self.assertNotEqual(compute_frozen_l0_sha256(tampered), expected)

    def test_primary_sources_completeness(self) -> None:
        for key in (
            "single_component_1_4s_10in",
            "single_component_2_6s_15in",
            "aircraft_benchmark",
            "battery_primary_reference",
        ):
            block = self.bench[key]
            self.assertEqual(block["verified_date"], "2026-12-23")
            self.assertTrue(block["primary_urls"], f"{key} missing primary_urls")
            for url in block["primary_urls"]:
                self.assertTrue(url.startswith("https://"))
                self.assertNotIn("vertexaisearch.cloud.google.com", url)

        self.assertIn("同规格替代", self.bench["single_component_1_4s_10in"]["source_note"])
        self.assertIn("仅验证单件层", self.bench["single_component_2_6s_15in"]["source_note"])
        self.assertEqual(len(self.bench["single_component_1_4s_10in"]["points"]), 15)
        self.assertEqual(len(self.bench["single_component_2_6s_15in"]["points"]), 5)

    def test_component_fits_loocv_and_l0_monotonicity(self) -> None:
        g = float(self.l0["environment"]["g_mps2"])
        rho = float(self.l0["environment"]["rho_air_kg_m3"])
        fm = float(self.l0["propulsion_and_redlines"]["l0_momentum_fallback_figure_of_merit"])
        eta_em = float(self.l0["propulsion_and_redlines"]["l0_momentum_fallback_eta_em"])

        c1 = evaluate_component_bench(self.bench["single_component_1_4s_10in"], g, rho, fm, eta_em)
        c2 = evaluate_component_bench(self.bench["single_component_2_6s_15in"], g, rho, fm, eta_em)

        self.assertTrue(c1["loocv_passed"])
        self.assertLessEqual(c1["loocv_interior_max_rel_err_pct"], 5.0)
        self.assertTrue(c1["l0_momentum_fallback"]["monotonic_increasing"])

        self.assertTrue(c2["loocv_passed"])
        self.assertLessEqual(c2["loocv_interior_max_rel_err_pct"], 5.0)
        self.assertTrue(c2["l0_momentum_fallback"]["monotonic_increasing"])

        # Physical NNLS constraints: c0>=0, c1>=0, c2>0 and strictly non-negative power across thrust sweep
        for label, comp_res in (("comp1", c1), ("comp2", c2)):
            co = comp_res["coeffs"]
            self.assertGreaterEqual(co["c0_w"], 0.0, f"{label} c0_w < 0")
            self.assertGreaterEqual(co["c1_w_per_n"], 0.0, f"{label} c1_w_per_n < 0")
            self.assertGreater(co["c2_w_per_n15"], 0.0, f"{label} c2_w_per_n15 <= 0")
            tuple_c = (co["c0_w"], co["c1_w_per_n"], co["c2_w_per_n15"])
            for t_n in (0.0, 0.05, 0.1, 0.5, 1.0, 5.0, 15.0):
                self.assertGreaterEqual(
                    eval_propulsion_curve(t_n, tuple_c),
                    0.0,
                    f"{label} negative extrapolated power at T={t_n} N",
                )

        # Direct monotonicity test on L0 fallback across a thrust sweep
        vals = [eval_l0_momentum_power(t, 0.254, rho, fm, eta_em) for t in (0.5, 2.0, 5.0, 10.0, 15.0)]
        self.assertTrue(all(vals[i] < vals[i + 1] for i in range(len(vals) - 1)))

    def test_mo_parameters_and_ocv_curve_match_frozen_bench_data(self) -> None:
        mo_text = (_WEEK16_ROOT / "m0_probe" / "MultirotorMissionProbe.mo").read_text(encoding="utf-8")
        self.assertIn("initial equation", mo_text)
        self.assertNotIn("initial() and", mo_text)

        param_vals: dict[str, float] = {}
        for m in re.finditer(r"^\s*parameter\s+(?:Real|Integer)\s+(\w+)\s*=\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)", mo_text, re.M):
            param_vals[m.group(1)] = float(m.group(2))

        env = self.l0["environment"]
        bat = self.l0["battery_4s_5000mah"]
        af = self.l0["airframe_and_avionics"]
        pr = self.l0["propulsion_and_redlines"]
        bom = self.bench["aircraft_benchmark"]["bom"]
        expected_params = {
            "n_rotors": float(bom["num_rotors"]),
            "m_total": float(bom["dev_kit_mass_without_battery_kg"]) + float(bat["mass_kg_nominal"]),
            "g": float(env["g_mps2"]),
            "rho_air": float(env["rho_air_kg_m3"]),
            "cd_a": float(af["cd_a_m2_nominal"]),
            "p_avionics": float(af["avionics_power_w_nominal"]),
            "v_ref": float(self.bench["single_component_1_4s_10in"]["motor_specs"]["v_ref_v"]),
            "eta_prop_em": float(pr["eta_prop_em_incremental"]),
            "descent_power_min_ratio": float(pr["descent_power_min_ratio"]),
            "n_cells": float(bat["cells"]),
            "c_eff_ah": float(bat["nominal_capacity_ah"]) * float(bat["usable_capacity_ratio_nominal"]),
            "r_pack": float(bat["r_pack_ohm_nominal"]),
            "soc_init": float(bat["initial_soc"]),
            "soc_cutoff": float(bat["soc_cutoff_a"]),
            "v_cutoff_cell": float(bat["v_cell_cutoff_b_v"]),
            "i_esc_max": float(pr["i_esc_max_a"]),
            "i_bat_max": float(pr["i_bus_cont_max_a"]),
            "v_extrap_ratio": float(pr["v_extrap_warn_ratio"]),
        }
        for k, exp_v in expected_params.items():
            self.assertIn(k, param_vals, f"Missing parameter {k} in MultirotorMissionProbe.mo")
            self.assertAlmostEqual(param_vals[k], exp_v, places=6, msg=f".mo param mismatch for {k}")

        m_bps = re.search(r"bp_s\[14\]\s*=\s*\{([^}]+)\}", mo_text)
        m_bpv = re.search(r"bp_v\[14\]\s*=\s*\{([^}]+)\}", mo_text)
        self.assertIsNotNone(m_bps)
        self.assertIsNotNone(m_bpv)
        assert m_bps is not None and m_bpv is not None
        mo_bps = [float(x.strip()) for x in m_bps.group(1).split(",")]
        mo_bpv = [float(x.strip()) for x in m_bpv.group(1).split(",")]
        self.assertEqual(mo_bps, [float(x) for x in bat["ocv_cell_soc_breakpoints"]])
        self.assertEqual(mo_bpv, [float(x) for x in bat["ocv_cell_voltage_v"]])


class TestM0APhysicsEngine(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bench = load_and_verify_bench_data()
        cls.l0 = cls.bench["frozen_l0_assumptions"]
        g = float(cls.l0["environment"]["g_mps2"])
        rho = float(cls.l0["environment"]["rho_air_kg_m3"])
        fm = float(cls.l0["propulsion_and_redlines"]["l0_momentum_fallback_figure_of_merit"])
        eta_em = float(cls.l0["propulsion_and_redlines"]["l0_momentum_fallback_eta_em"])
        cls.comp1 = evaluate_component_bench(cls.bench["single_component_1_4s_10in"], g, rho, fm, eta_em)
        cls.base = _base_params(cls.bench, cls.comp1)
        cls.bp_s = cls.l0["battery_4s_5000mah"]["ocv_cell_soc_breakpoints"]
        cls.bp_v = cls.l0["battery_4s_5000mah"]["ocv_cell_voltage_v"]

    def test_explicit_voltage_collapse_never_masked(self) -> None:
        # At SOC=0.5, V_oc = 4 * 3.84 = 15.36 V, V_oc^2 = 235.93; with R=0.20 and P=400 W -> 4*R*P=320 > 235.93
        v_oc, delta, _, _, collapsed = simulate_battery_step_python(
            0.5, 400.0, 4, 0.20, self.bp_s, self.bp_v
        )
        self.assertGreater(v_oc, 15.0)
        self.assertLessEqual(delta, 0.0)
        self.assertTrue(collapsed)

        # Full dynamic mission simulation terminates immediately on mid-climb collapse
        p = dict(self.base)
        mc = self.l0["mission_cases"]["case_c_overload"]
        p.update({
            "mode": 1,
            "forward_power_bound": 1,
            "m_total": 3.00,
            "r_pack": 0.115,
            "z_cruise": mc["z_cruise_m"],
            "v_climb": mc["v_climb_mps"],
            "v_descent": mc["v_descent_mps"],
            "range_oneway": mc["range_oneway_m"],
            "v_cruise": mc["v_cruise_mps"],
            "t_hover_target": mc["t_hover_target_s"],
            "a_z_max": mc["a_z_max_mps2"],
            "a_x_max": mc["a_x_max_mps2"],
        })
        res = simulate_dynamic_python(p, self.bp_s, self.bp_v, dt=0.05)
        self.assertTrue(res["voltage_collapsed"])
        self.assertTrue(res["undervoltage"])
        self.assertTrue(res["voltage_extrapolation_warn"])
        self.assertLess(res["t_end_s"], 15.0)

        # Independent time-series fallback in summarize_omc_run catches redlines even if discrete flags stayed 0
        sc_mock = {"id": "ts_fallback_probe", "group": "test", "params": p}
        cols_mock = {
            "time": [0.0, 0.5],
            "soc": [1.0, 0.99],
            "v_bus": [13.1, 12.8],
            "v_oc": [16.8, 16.7],
            "delta": [5.0, 0.0005],
            "i_pack": [65.0, 70.0],
            "i_esc": [21.5, 22.0],
            "p_load": [850.0, 896.0],
            "t_motor": [9.5, 9.8],
            "t_max_avail": [8.7, 8.3],
            "e_ocv_j": [0.0, 560.0],
            "e_load_j": [0.0, 440.0],
            "e_int_j": [0.0, 120.0],
            "e_pload_j": [0.0, 440.0],
            "q_discharged_as": [0.0, 171.0],
            "voltage_collapsed": [0.0, 0.0],
            "thrust_saturated": [0.0, 0.0],
            "esc_overcurrent": [0.0, 0.0],
            "undervoltage": [0.0, 0.0],
            "c_rate_exceeded": [0.0, 0.0],
            "voltage_extrapolation_warn": [0.0, 0.0],
            "t_soc_cutoff": [-1.0, -1.0],
            "t_v_cutoff": [-1.0, -1.0],
        }
        summ = summarize_omc_run(sc_mock, cols_mock)
        self.assertTrue(summ["flags"]["voltage_collapsed"])
        self.assertTrue(summ["flags"]["undervoltage"])
        self.assertTrue(summ["flags"]["c_rate_exceeded"])
        self.assertTrue(summ["flags"]["esc_overcurrent"])
        self.assertTrue(summ["flags"]["thrust_saturated"])
        self.assertTrue(summ["voltage_extrapolation_warn"])
        self.assertEqual(summ["t_v_cutoff_s"], 0.0)
        self.assertEqual(summ["t_v_cutoff_min"], 0.0)
        self.assertFalse(summ["redline_source_check"]["consistent"])

    def test_descent_power_clamp_and_extrapolation_warning(self) -> None:
        p = dict(self.base)
        mc = self.l0["mission_cases"]["case_a_normal"]
        p.update({
            "mode": 1,
            "forward_power_bound": 0,
            "m_total": 1.695,
            "z_cruise": mc["z_cruise_m"],
            "v_climb": mc["v_climb_mps"],
            "v_descent": 5.0,  # intentionally exceeds 2.0 m/s to confirm VRS clamp
            "range_oneway": mc["range_oneway_m"],
            "v_cruise": mc["v_cruise_mps"],
            "t_hover_target": mc["t_hover_target_s"],
            "a_z_max": mc["a_z_max_mps2"],
            "a_x_max": mc["a_x_max_mps2"],
        })
        # Probe during descent phase near the end of mission
        t_end = eval_trajectory_and_power(0.0, p)["t_end"]
        st_desc = eval_trajectory_and_power(t_end - 5.0, p)
        self.assertGreaterEqual(st_desc["vz_ref"], -2.0001)  # VRS descent speed cap
        self.assertGreaterEqual(
            st_desc["p_elec_motor"],
            p["descent_power_min_ratio"] * st_desc["p_hover_motor"] - 1e-9,
        )
        self.assertGreater(st_desc["p_load"], 0.0)

        # Calibration extrapolation warning fires when V_bus drops below 0.85 * V_ref (13.6 V)
        p_ext = dict(self.base)
        p_ext.update({"mode": 0, "r_pack": 0.12, "m_total": 2.40})
        res_ext = simulate_dynamic_python(p_ext, self.bp_s, self.bp_v, dt=0.5, t_max=300.0)
        self.assertTrue(res_ext["voltage_extrapolation_warn"])

    def test_static_vs_dynamic_cases_a_b_r_sweep_and_c(self) -> None:
        dry_kg = float(self.bench["aircraft_benchmark"]["bom"]["dev_kit_mass_without_battery_kg"])
        bat_kg = float(self.l0["battery_4s_5000mah"]["mass_kg_nominal"])
        r_nom = float(self.l0["battery_4s_5000mah"]["r_pack_ohm_nominal"])

        def _mission_p(case_key: str, bound: int, r_mult: float = 1.0) -> dict[str, float | int]:
            mc = self.l0["mission_cases"][case_key]
            p = dict(self.base)
            p.update({
                "mode": 1,
                "forward_power_bound": bound,
                "m_total": dry_kg + bat_kg + float(mc["payload_kg"]),
                "r_pack": round(r_nom * r_mult, 6),
                "z_cruise": mc["z_cruise_m"],
                "v_climb": mc["v_climb_mps"],
                "v_descent": mc["v_descent_mps"],
                "range_oneway": mc["range_oneway_m"],
                "v_cruise": mc["v_cruise_mps"],
                "t_hover_target": mc["t_hover_target_s"],
                "a_z_max": mc["a_z_max_mps2"],
                "a_x_max": mc["a_x_max_mps2"],
            })
            return p

        for bound in (0, 1):
            # Case A: both static & dynamic PASS
            pa = _mission_p("case_a_normal", bound, 1.0)
            self.assertEqual(evaluate_static_baseline(pa)["verdict"], "PASS")
            dya = simulate_dynamic_python(pa, self.bp_s, self.bp_v, dt=0.25)
            self.assertFalse(dya["undervoltage"])
            self.assertFalse(dya["thrust_saturated"])
            self.assertFalse(dya["c_rate_exceeded"])
            self.assertGreater(dya["soc_end"], float(pa["soc_cutoff"]))

            # Case B @ 0.5x R_pack (25 mOhm): static PASS & dynamic PASS
            pb_050 = _mission_p("case_b_dynamic_trap", bound, 0.5)
            self.assertEqual(evaluate_static_baseline(pb_050)["verdict"], "PASS")
            dyb_050 = simulate_dynamic_python(pb_050, self.bp_s, self.bp_v, dt=0.25)
            self.assertFalse(dyb_050["undervoltage"], f"Case B 0.5xR should PASS bound={bound}")
            self.assertGreater(dyb_050["v_bus_min_v"], 14.0)

            # Case B @ 0.75x R_pack (37.5 mOhm): static PASS & dynamic undervoltage FAIL
            pb_075 = _mission_p("case_b_dynamic_trap", bound, 0.75)
            self.assertEqual(evaluate_static_baseline(pb_075)["verdict"], "PASS")
            dyb_075 = simulate_dynamic_python(pb_075, self.bp_s, self.bp_v, dt=0.25)
            self.assertTrue(dyb_075["undervoltage"], f"Case B 0.75xR should FAIL undervoltage bound={bound}")
            self.assertLess(dyb_075["v_bus_min_v"], 14.0)

            # Case B @ 1.0x R_pack (50 mOhm): static PASS & dynamic undervoltage FAIL
            pb_100 = _mission_p("case_b_dynamic_trap", bound, 1.0)
            self.assertEqual(evaluate_static_baseline(pb_100)["verdict"], "PASS")
            dyb_100 = simulate_dynamic_python(pb_100, self.bp_s, self.bp_v, dt=0.25)
            self.assertTrue(dyb_100["undervoltage"], f"Case B 1.0xR should FAIL undervoltage bound={bound}")
            self.assertLess(dyb_100["v_bus_min_v"], 14.0)

            # Case C: both static & dynamic FAIL
            pc = _mission_p("case_c_overload", bound, 1.0)
            self.assertEqual(evaluate_static_baseline(pc)["verdict"], "FAIL")
            dyc = simulate_dynamic_python(pc, self.bp_s, self.bp_v, dt=0.25)
            self.assertTrue(dyc["thrust_saturated"])
            self.assertTrue(dyc["undervoltage"])
            self.assertTrue(dyc["c_rate_exceeded"])

    def test_m0a_omc_report_collapse_and_mode1_dual_solver_consistency(self) -> None:
        report_path = _WEEK16_ROOT / "m0_probe" / "out" / "m0a_report.json"
        self.assertTrue(report_path.is_file(), f"Expected refreshed M0-a report at {report_path}")
        rep = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(rep["frozen_l0_sha256"], self.bench["frozen_l0_sha256"])
        self.assertEqual(rep["gate"]["status"], "PASS", rep["gate"])
        self.assertTrue(rep["all_redlines_consistent"])
        self.assertTrue(rep["omc_return_codes"])
        self.assertTrue(all(rc == 0 for rc in rep["omc_return_codes"].values()))

        # collapse_probe must report voltage_collapsed=True, undervoltage=True, voltage_extrapolation_warn=True
        cp = rep["collapse_probe"]
        self.assertTrue(cp["flags"]["voltage_collapsed"])
        self.assertTrue(cp["flags"]["undervoltage"])
        self.assertTrue(cp["voltage_extrapolation_warn"])
        self.assertTrue(cp["redline_source_check"]["omc_discrete"]["undervoltage"])
        self.assertTrue(cp["redline_source_check"]["omc_discrete"]["voltage_extrapolation_warn"])

        # Dual-solver mode=0 and mode=1 cross-checks must both PASS with <0.5% diff
        self.assertTrue(rep["dual_solver_crosscheck"]["passed"])
        ds_m1 = rep["dual_solver_crosscheck_mode1"]
        self.assertTrue(ds_m1["passed"], ds_m1)
        self.assertTrue(ds_m1["flags_match"])
        self.assertLess(ds_m1["soc_end_rel_diff_pct"], 0.5)
        self.assertLess(ds_m1["v_bus_min_rel_diff_pct"], 0.5)
        self.assertLess(ds_m1["i_pack_max_rel_diff_pct"], 0.5)

        # Component 2 NNLS coefficients must be non-negative in refreshed report
        c2_co = rep["component_fits"]["component_2"]["coeffs"]
        self.assertGreaterEqual(c2_co["c0_w"], 0.0)
        self.assertGreaterEqual(c2_co["c1_w_per_n"], 0.0)
        self.assertGreater(c2_co["c2_w_per_n15"], 0.0)

    def test_offline_svg_generation_and_structure(self) -> None:
        dummy_series = {
            "time": [0.0, 100.0, 200.0, 300.0],
            "z_ref": [0.0, 30.0, 30.0, 0.0],
            "v_bus": [16.5, 15.2, 14.6, 13.5],
            "soc": [1.0, 0.75, 0.45, 0.22],
        }
        csv_map = {
            k: dummy_series
            for k in (
                "case_a_upper",
                "case_b_lower_r100",
                "case_b_upper_r100",
                "case_c_upper",
                "case_b_upper_r050",
                "case_b_upper_r075",
                "case_b_upper_r150",
                "case_b_upper_r200",
            )
        }
        with tempfile.TemporaryDirectory() as td:
            out_svg = Path(td) / "test_profiles.svg"
            build_flight_profiles_svg(csv_map, out_svg)
            text = out_svg.read_text(encoding="utf-8")
            root = ET.fromstring(text)
            self.assertTrue(root.tag.endswith("svg"))
            self.assertIn("Case A", text)
            self.assertIn("Case B", text)
            self.assertIn("Case C", text)
            self.assertIn("14.0 V", text)
            self.assertGreaterEqual(text.count("<polyline"), 16)


class TestM0BSysMLProbe(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        warmup_parser()

    def test_vendor_parser_has_no_week15_import(self) -> None:
        for py_path in (
            _WEEK16_ROOT / "m0_probe" / "_vendor_v14" / "parser.py",
            _WEEK16_ROOT / "m0_probe" / "run_m0b_sysml_probe.py",
        ):
            tree = ast.parse(py_path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(alias.name.startswith("week15"), f"Forbidden import in {py_path}")
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    self.assertFalse(mod.startswith("week15"), f"Forbidden from-import in {py_path}")

    def test_all_three_sysml_samples_parse_sll_and_value_spans(self) -> None:
        for key, path in SAMPLES:
            with self.subTest(sample=key):
                src = path.read_text(encoding="utf-8")
                res = parse_sysml(src)
                # Lock fast-path SLL mode (timing is reported in M0 report, not asserted hard here)
                self.assertEqual(res.mode, "SLL", f"{key} fell back from SLL!")
                vs = _verify_value_spans(res)
                self.assertGreater(vs["feature_value_total"], 0)
                self.assertEqual(vs["missing_count"], 0)
                self.assertTrue(vs["all_extracted"])
                self.assertTrue(vs["surgical_patch_roundtrip_ok"])


if __name__ == "__main__":
    unittest.main()
