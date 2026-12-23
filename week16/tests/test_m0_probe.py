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
    eval_trajectory_and_power,
    evaluate_component_bench,
    evaluate_static_baseline,
    load_and_verify_bench_data,
    simulate_battery_step_python,
    simulate_dynamic_python,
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

        # Direct monotonicity test on L0 fallback across a thrust sweep
        vals = [eval_l0_momentum_power(t, 0.254, rho, fm, eta_em) for t in (0.5, 2.0, 5.0, 10.0, 15.0)]
        self.assertTrue(all(vals[i] < vals[i + 1] for i in range(len(vals) - 1)))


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
        self.assertLess(res["t_end_s"], 15.0)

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

    def test_static_vs_dynamic_same_power_model_case_b(self) -> None:
        dry_kg = float(self.bench["aircraft_benchmark"]["bom"]["dev_kit_mass_without_battery_kg"])
        bat_kg = float(self.l0["battery_4s_5000mah"]["mass_kg_nominal"])
        mc = self.l0["mission_cases"]["case_b_dynamic_trap"]
        for bound in (0, 1):
            p = dict(self.base)
            p.update({
                "mode": 1,
                "forward_power_bound": bound,
                "m_total": dry_kg + bat_kg + float(mc["payload_kg"]),
                "z_cruise": mc["z_cruise_m"],
                "v_climb": mc["v_climb_mps"],
                "v_descent": mc["v_descent_mps"],
                "range_oneway": mc["range_oneway_m"],
                "v_cruise": mc["v_cruise_mps"],
                "t_hover_target": mc["t_hover_target_s"],
                "a_z_max": mc["a_z_max_mps2"],
                "a_x_max": mc["a_x_max_mps2"],
            })
            st = evaluate_static_baseline(p)
            dy = simulate_dynamic_python(p, self.bp_s, self.bp_v, dt=0.25)
            self.assertEqual(st["verdict"], "PASS", f"Static should PASS on Case B bound={bound}")
            self.assertTrue(dy["undervoltage"], f"Dynamic should catch undervoltage on Case B bound={bound}")
            self.assertLess(dy["v_bus_min_v"], 14.0)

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
