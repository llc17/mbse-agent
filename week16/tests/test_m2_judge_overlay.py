"""M2 tests for ``judge_overlay.py`` (metricKey wildcard, unitScale, PASS/FAIL/NOT_RUN/未自动验证 & view rendering)."""

from __future__ import annotations

from pathlib import Path
import unittest

from v14_sysml.extractor import extract_ir
from v14_sysml.html_preview import render_html_preview
from v14_sysml.judge_overlay import evaluate_judge_overlay
from v14_sysml.layout_engine import build_layout_report, layout_views
from v14_sysml.parser import parse_sysml
from v14_sysml.svg_render import render_view_svg
from v14_sysml.views import build_four_views

WEEK15_DIR = Path(__file__).resolve().parent.parent
GOLDEN_OUT = WEEK15_DIR / "outputs" / "m1-golden"


class TestM2JudgeOverlay(unittest.TestCase):
    def _sample_multibody_judge(self, *, stop_pen_mm: float = 1.2, conclusion: str = "完成", tip_over: bool = False) -> dict:
        return {
            "analysis_status": "PASS",
            "credibility": {
                "status": "通过",
                "integrated_energy_residual_ratio": {"value": 0.0021, "time": 12.0},
                "max_stop_penetration_mm": stop_pen_mm,
                "terrain_geometry_by_wheel": {
                    "frontMain": {
                        "center_intrusion_m": {"value": 0.0},
                        "penetration_ratio": {"value": 0.062},
                    },
                    "rearMain": {
                        "center_intrusion_m": {"value": 1.2e-9},
                        "penetration_ratio": {"value": 0.084},
                    },
                    "noseWheels": {
                        "center_intrusion_m": {"value": 0.0},
                        "penetration_ratio": {"value": 0.041},
                    },
                },
            },
            "events": {
                "tip_over": {"occurred": tip_over, "max_abs_pitch_deg": 24.5 if not tip_over else 96.2},
            },
            "task": {
                "conclusion": conclusion,
                "tip_over_occurred": tip_over,
                "body_pose": {"max_abs_pitch_deg": 24.5 if not tip_over else 96.2},
            },
        }

    def test_unit_scale_pass_and_fail_evaluation(self) -> None:
        src = (GOLDEN_OUT / "m5_arm_slider" / "model.sysml").read_text(encoding="utf-8")
        ir = extract_ir(parse_sysml(src))

        # 1. NOT_RUN when judge_report is None
        ov_none = evaluate_judge_overlay(ir, None)
        self.assertFalse(ov_none.has_judge_report)
        self.assertEqual(ov_none.not_run_count, len(ir.requirements))
        self.assertEqual(ov_none.by_short_name["R_STOP_PENETRATION"].status, "NOT_RUN")

        # 2. All PASS (max_stop_penetration_mm = 1.2 mm * 0.001 = 0.0012 m <= 0.002 m)
        ov_pass = evaluate_judge_overlay(ir, self._sample_multibody_judge(stop_pen_mm=1.2))
        self.assertEqual(ov_pass.fail_count, 0)
        self.assertEqual(ov_pass.pass_count, len(ir.requirements))
        sp = ov_pass.by_short_name["R_STOP_PENETRATION"]
        self.assertEqual(sp.status, "PASS")
        self.assertAlmostEqual(sp.raw_value, 1.2, places=9)
        self.assertAlmostEqual(sp.scaled_value, 0.0012, places=9)
        self.assertIn("0.001", sp.measured_display)
        # Wildcard max across wheels
        self.assertAlmostEqual(ov_pass.by_short_name["R_COMPRESSION"].scaled_value, 0.084, places=9)

        # 3. FAIL when stop penetration exceeds 2.0 mm (2.5 mm * 0.001 = 0.0025 m > 0.002 m) + tip-over
        ov_fail = evaluate_judge_overlay(ir, self._sample_multibody_judge(stop_pen_mm=2.5, tip_over=True, conclusion="未完成（发生翻车）"))
        self.assertEqual(ov_fail.by_short_name["R_STOP_PENETRATION"].status, "FAIL")
        self.assertEqual(ov_fail.by_short_name["R_TIP_OVER"].status, "FAIL")
        self.assertEqual(ov_fail.by_short_name["R_MISSION"].status, "FAIL")

    def test_unverified_clause_labeled_and_rendered_into_views_and_html(self) -> None:
        src = (GOLDEN_OUT / "four_wheel" / "model.sysml").read_text(encoding="utf-8")
        ir = extract_ir(parse_sysml(src))
        # Mark one requirement as non-auto-verifiable in IR to verify "未自动验证" labeling
        ir.requirements[-1].auto_verifiable = False

        judge = self._sample_multibody_judge()
        judge["credibility"]["terrain_geometry_by_wheel"] = {
            "frontPair": {"center_intrusion_m": {"value": 0.0}, "penetration_ratio": {"value": 0.05}},
            "rearPair": {"center_intrusion_m": {"value": 0.0}, "penetration_ratio": {"value": 0.06}},
        }
        ov = evaluate_judge_overlay(ir, judge)
        self.assertEqual(ov.by_short_name["R_MISSION"].status, "UNVERIFIED")
        self.assertEqual(ov.by_short_name["R_MISSION"].status_label, "未自动验证")

        bundle = build_four_views(ir, judge_overlay=ov)
        positioned = layout_views(bundle)
        report = build_layout_report(ir.package_name, positioned)
        self.assertTrue(report["all_views_passed"])

        req_svg = render_view_svg(positioned["RequirementView"], inline_html=True)
        self.assertIn("PASS", req_svg)
        self.assertIn("未自动验证", req_svg)
        self.assertIn("实测:", req_svg)

        html = render_html_preview(bundle, positioned, src, layout_report=report)
        self.assertIn("PASS", html)
        self.assertIn("未自动验证", html)


if __name__ == "__main__":
    unittest.main()
