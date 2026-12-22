"""M1a tests: two-stage SLL->LL parser speed, metadata, negative controls, SourceSpan/value_span, reserved words."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import unittest

WEEK15_DIR = Path(__file__).resolve().parents[1]
if str(WEEK15_DIR) not in sys.path:
    sys.path.insert(0, str(WEEK15_DIR))

from v14_sysml import (  # noqa: E402
    SysMLSyntaxError,
    build_from_design,
    check_identifier,
    extract_ir,
    is_modelica_reserved,
    is_sysml_reserved,
    is_valid_identifier,
    parse_sysml,
    warmup_parser,
)

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "golden_designs"

HEAD = "package T {\n    private import ScalarValues::*;\n"
TAIL = "\n}\n"

NEGATIVE_CASES = {
    "N1_missing_semicolon": "    part def Wheel { attribute radius : Real }\n    part w : Wheel",
    "N2_unbalanced_brace": "    part def Wheel { attribute radius : Real;",
    "N3_garbage_keyword": "    partt def Wheel;",
    "N4_connect_missing_to": "    part def A { port p; }\n    part a : A;\n    part b : A;\n    connection c connect a.p b.p;",
    "N5_bad_number": "    attribute r : Real = 0.1.5;",
}


def setUpModule() -> None:
    warmup_parser()


class TestParserAndSpans(unittest.TestCase):
    def _load_fixture(self, slug: str) -> tuple[dict, dict]:
        d = json.loads((FIXTURES_DIR / slug / "确认设计.json").read_text(encoding="utf-8-sig"))
        m = json.loads((FIXTURES_DIR / slug / "manifest.json").read_text(encoding="utf-8-sig"))
        return d, m

    def test_two_stage_parse_warm_under_2s_and_sll_mode(self) -> None:
        for slug, pkg in (
            ("asym2_planar", "Asym2SpeedCheck"),
            ("m5_arm_slider", "M5SpeedCheck"),
            ("flat_cruise", "FlatSpeedCheck"),
            ("four_wheel", "FourWheelSpeedCheck"),
        ):
            with self.subTest(slug=slug):
                d, m = self._load_fixture(slug)
                res = build_from_design(d, m, package_name=pkg)
                self.assertEqual(res.status, "ok")
                assert res.sysml_text is not None
                parsed = parse_sysml(res.sysml_text)
                self.assertEqual(parsed.mode, "SLL")
                self.assertLess(parsed.elapsed_s, 1.0, f"{slug} warm parse took {parsed.elapsed_s:.3f}s >= 1.0s")

    def test_multi_attribute_equivalent_metadata_parse_and_extract(self) -> None:
        src = """package EquivTest {
    doc /* 等效组多属性元数据测试 */
    private import ScalarValues::*;
    package Library {
        port def MountPort;
        metadata def Locked { attribute source : String; }
        metadata def Equivalent {
            attribute members : String;
            attribute count : Integer;
            attribute note : String;
        }
        metadata def BackendHint { attribute backend : String; }
        part def Chassis {
            attribute bodyMass : Real;
            attribute pitchInertia : Real;
            attribute initialBodyZ : Real;
            port frontPairMount : MountPort;
        }
        part def Wheel {
            attribute dx : Real = 0.0;
            attribute dz : Real = 0.0;
            attribute radius : Real;
            attribute wheelMass : Real = 1.0;
            attribute wheelInertia : Real = 0.5 * wheelMass * radius ** 2;
            attribute driven : Boolean = true;
            attribute torqueLimit : Real = 0.0;
            attribute contactK : Real = 60000.0;
            attribute contactC : Real = 1200.0;
            attribute frictionMu : Real = 0.9;
            attribute slipScale : Real = 0.02;
            attribute role : String = "main";
            port hub : MountPort;
        }
        connection def RevoluteJoint {
            end port parent : MountPort;
            end port child : MountPort;
        }
    }
    package Vehicle {
        private import Library::*;
        part def ClimbingVehicle {
            @BackendHint { backend = "V13MultiBody"; }
            part <P1> chassis : Chassis {
                doc /* 车架 */
                :>> bodyMass = 35.0;
                :>> pitchInertia = 5.91;
                :>> initialBodyZ = 0.2;
            }
            part <P3> frontPair : Wheel {
                doc /* 前主轴左右轮组 */
                @Equivalent { members = "P3, P4"; count = 2; note = "左右等效 x2"; }
                :>> dx = 0.415;
                :>> dz = 0.0;
                :>> radius = 0.2;
                :>> wheelMass = 4.0;
                :>> driven = true;
                :>> torqueLimit = 60.0;
            }
            connection <J1> frontPairAxle : RevoluteJoint connect chassis.frontPairMount to frontPair.hub {
                @Equivalent { members = "J1, J2"; count = 2; note = "合并等效关节"; }
            }
        }
    }
}
"""
        parsed = parse_sysml(src)
        self.assertEqual(parsed.mode, "SLL")
        ir = extract_ir(parsed)
        self.assertEqual(len(ir.wheels), 1)
        w = ir.wheels[0]
        self.assertEqual(w.short_name, "P3")
        self.assertEqual(w.id, "frontPair")
        self.assertEqual(w.equivalent_members, ["P3", "P4"])
        self.assertEqual(w.equivalent_count, 2)
        self.assertEqual(w.equivalent_note, "左右等效 x2")
        self.assertAlmostEqual(w.wheel_inertia, 0.08, places=12)
        self.assertFalse(w.wheel_inertia_overridden)
        self.assertEqual(len(ir.connections), 1)
        self.assertEqual(ir.connections[0].merged_members, ["J1", "J2"])

    def test_five_negative_syntax_cases_rejected_with_line_col(self) -> None:
        for name, snippet in NEGATIVE_CASES.items():
            with self.subTest(case=name):
                with self.assertRaises(SysMLSyntaxError) as ctx:
                    parse_sysml(HEAD + snippet + TAIL)
                msg = str(ctx.exception)
                # Error message includes line:col format
                self.assertRegex(msg, r"\d+:\d+", f"{name} missing line:col in error: {msg}")

    def test_full_source_spans_and_value_spans_slice_accurately(self) -> None:
        d, m = self._load_fixture("m5_arm_slider")
        res = build_from_design(d, m, package_name="M5SpanCheck")
        self.assertEqual(res.status, "ok")
        assert res.sysml_text is not None and res.ir is not None
        src = res.sysml_text
        ir = res.ir

        # Package spans
        for pkg_key in ("root", "Library", "Environment", "Solver", "Vehicle", "Requirements"):
            sp = ir.package_spans.get(pkg_key)
            self.assertIsNotNone(sp, f"Missing package span for {pkg_key}")
            assert sp is not None
            self.assertTrue(sp.slice_text(src).startswith("package "))

        # Chassis & scalar value_span exact check
        self.assertIsNotNone(ir.chassis.span)
        assert ir.chassis.span is not None
        self.assertIn("chassis : Chassis", ir.chassis.span.slice_text(src))
        bm_span = ir.chassis.attr_spans["bodyMass"]
        self.assertIsNotNone(bm_span.value_span)
        assert bm_span.value_span is not None
        self.assertEqual(bm_span.value_span.slice_text(src), "28.0")
        self.assertTrue(bm_span.locked)

        # In-place surgical replacement at value_span (M2 readiness check)
        vs = bm_span.value_span
        mutated_src = src[: vs.start_char] + "30.5" + src[vs.end_char :]
        ir_mut = extract_ir(parse_sysml(mutated_src))
        self.assertAlmostEqual(ir_mut.chassis.body_mass, 30.5, places=12)

        # Wheels, mechanisms, connections, terrain, solver, requirements spans
        for w in ir.wheels:
            self.assertIsNotNone(w.span)
            assert w.span is not None
            self.assertIn(f"part <{w.short_name}> {w.id}", w.span.slice_text(src))
            r_sp = w.attr_spans["radius"].value_span
            self.assertIsNotNone(r_sp)
            assert r_sp is not None
            self.assertAlmostEqual(float(r_sp.slice_text(src)), w.radius, places=12)

        for mech in ir.mechanisms:
            self.assertIsNotNone(mech.span)
            assert mech.span is not None
            self.assertIn(f"part <{mech.short_name}> {mech.id}", mech.span.slice_text(src))

        for conn in ir.connections:
            self.assertIsNotNone(conn.span)
            assert conn.span is not None
            self.assertTrue(conn.span.slice_text(src).startswith(f"connection <{conn.short_name}>"))

        for req in ir.requirements:
            self.assertIsNotNone(req.span)
            self.assertIsNotNone(req.usage_span)
            self.assertIsNotNone(req.satisfy_span)

        # Solver value_span check
        tol_sp = ir.solver.attr_spans["tolerance"].value_span
        self.assertIsNotNone(tol_sp)
        assert tol_sp is not None
        self.assertAlmostEqual(float(tol_sp.slice_text(src)), ir.solver.tolerance, places=15)

    def test_reserved_words_intercepted(self) -> None:
        for kw in ("end", "in", "out", "inout", "port", "part", "connect", "requirement", "true", "false"):
            self.assertTrue(is_sysml_reserved(kw), f"{kw} should be SysML reserved")
            self.assertFalse(is_valid_identifier(kw))
            self.assertTrue(check_identifier(kw))

        for kw in ("world", "ledger", "time", "quantity", "faces", "levels", "model"):
            self.assertTrue(is_modelica_reserved(kw), f"{kw} should be Modelica reserved")
            self.assertFalse(is_valid_identifier(kw))

        # 'chassis' is reserved for wheel/mechanism components, allowed only with allow_chassis=True
        self.assertFalse(is_valid_identifier("chassis", allow_chassis=False))
        self.assertTrue(is_valid_identifier("chassis", allow_chassis=True))
        self.assertTrue(is_valid_identifier("frontMain"))


if __name__ == "__main__":
    unittest.main()
