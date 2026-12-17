import json
from pathlib import Path
import unittest

from week14.source_gate import _find_top_level_equals, check_source, scalar_import_revision


DESIGN = {"整车设计": {
    "部件": [{"编号": name} for name in ("P1", "P2", "P3", "P4")],
    "连接": [{"编号": name, "端点": ["P1", wheel]}
             for name, wheel in (("C1", "P2"), ("C2", "P3"), ("C3", "P4"))],
}}
OLD_DRAFTS = Path(__file__).resolve().parents[1] / "results" / "s3-asym2" / "产品双源码"

SYSML = """\
package VehicleDesign {
    part def System {
        attribute bodyMass : Real = 8.5e1;
        part P1;
        part <P2> nose;
        part P3;
        part P4;
        connection C1 connect P1.axle to nose.center;
        connect P3 to P1;
        connection rearPivot connect P1 to P4;
    }
    part system : System;
}
"""

MANIFEST = {
    "model_name": "ScreeningFixture",
    "parameters": {"bodyMass": 85, "wheelInertiaMain": 0.1, "wheelInertiaNose": 0.2,
                   "lastRiserX": 7, "upExitX": 8},
    "outputs": ["xBody", "zBody", "pitch", "zNose", "zFront", "noseFrontHeight", "normalFront",
                "torqueNose", "torqueFront", "torqueRear"],
}
MODELICA = """\
model ScreeningFixture
  parameter Real bodyMass = 85;
  parameter Real wheelInertiaMain = 0.1;
  parameter Real wheelInertiaNose = 0.2;
  parameter Real lastRiserX = 7;
  parameter Real upExitX = 8;
  Real xBody, zBody, pitch, vx, vz, vp;
  Real zNose = zBody + sin(pitch);
  Real zFront = zBody - sin(pitch);
  Real noseFrontHeight;
  Real normalFront;
  Real omega[3];
  Real torqueNose, torqueFront, torqueRear;
equation
  der(xBody) = vx;
  der(zBody) = vz;
  der(pitch) = vp;
  bodyMass*der(vx) = normalFront;
  der(vz) = normalFront/bodyMass;
  der(vp) = -torqueFront;
  normalFront = max(-zFront, 0);
  torqueNose = -omega[1];
  torqueFront = -omega[2];
  torqueRear = -omega[3];
  der(omega[1]) = torqueNose/wheelInertiaNose;
  der(omega[2]) = torqueFront/wheelInertiaMain;
  der(omega[3]) = torqueRear/wheelInertiaMain;
  noseFrontHeight = zNose - zFront;
end ScreeningFixture;
"""


class SourceGateTests(unittest.TestCase):
    def test_function_reference_and_genuinely_unused_geometry_are_distinct(self):
        manifest = json.loads((OLD_DRAFTS / "manifest.json").read_bytes())
        source = (OLD_DRAFTS.parent / "源码纠错" / "model.mo").read_text(encoding="utf-8")
        result = check_source("modelica", source, manifest, DESIGN)
        self.assertEqual(result["status"], "FAIL")
        self.assertEqual(result["details"]["unused_parameters"], ["lastRise20", "stepCount"])
        self.assertIn("stepRun", result["details"]["function_only_parameters"])
        self.assertEqual(result["details"]["missing_outputs"], ["topSupportFront", "topSupportRear"])

    def test_previous_sysml_has_parameter_mapping_but_lacks_vehicle(self):
        manifest = json.loads((OLD_DRAFTS / "manifest.json").read_bytes())
        source = (OLD_DRAFTS / "model.sysml").read_text(encoding="utf-8-sig")
        result = check_source("sysml", source, manifest, DESIGN)
        self.assertEqual(result["status"], "FAIL")
        self.assertEqual(result["details"]["missing_parts"], ["P1", "P2", "P3", "P4"])
        self.assertEqual(result["details"]["missing_connections"], ["C1", "C2", "C3"])
        self.assertEqual(result["details"]["parameter_mismatches"], [])
        self.assertTrue(any("identifier" in issue for issue in result["issues"]))

    def test_previous_modelica_is_truncated_and_missing_dynamics(self):
        manifest = json.loads((OLD_DRAFTS / "manifest.json").read_bytes())
        source = (OLD_DRAFTS / "model.mo").read_text(encoding="utf-8-sig")
        result = check_source("modelica", source, manifest, DESIGN)
        self.assertEqual(result["status"], "FAIL")
        self.assertTrue(any("占位符" in issue for issue in result["issues"]))
        self.assertTrue(any("截断" in issue for issue in result["issues"]))
        self.assertIn("normalFront", result["details"]["missing_outputs"])
        self.assertIn("bodyMass", result["details"]["unused_parameters"])
        self.assertEqual(result["details"]["missing_body_motion"], ["xBody", "zBody", "pitch"])
        self.assertEqual(result["details"]["wheel_rate_variables"], [])
        self.assertEqual(result["details"]["height_difference_expression"], "zNose - zFront")
        self.assertEqual(result["details"]["parameter_mismatches"], [])

    def test_sysml_accepts_named_and_unnamed_connector_notation(self):
        result = check_source("sysml", SYSML, {"parameters": {"bodyMass": 85}}, DESIGN)
        self.assertEqual(result["issues"], [])
        self.assertEqual(result["status"], "PASS")

    def test_sysml_import_visibility_and_exact_scalar_revision(self):
        header = "package VehicleDesign {\r\n"
        directive = "\timport ScalarValues::*;  \r\n"
        source = header + directive + SYSML.split("\n", 1)[1].replace("\n", "\r\n")
        effective = source.replace("\timport", "\tprivate import", 1)
        manifest = {"parameters": {"bodyMass": 85}}
        result = check_source("sysml", source, manifest, DESIGN)
        self.assertEqual(result["status"], "FAIL")
        self.assertEqual(result["details"]["missing_import_visibility"], [2])
        self.assertEqual(scalar_import_revision(source), (2, effective))
        for visibility in ("private", "public\r\n    /* import */", "protected"):
            with self.subTest(visibility=visibility):
                explicit = effective.replace("private", visibility, 1)
                self.assertEqual(check_source("sysml", explicit, manifest, DESIGN)["status"], "PASS")
                self.assertIsNone(scalar_import_revision(explicit))

    def test_sysml_rejects_other_bare_imports_without_rewriting_them(self):
        line = "    import ScalarValues::*;\n"
        insertion = "    part def System {\n"
        for source in (
            SYSML.replace(insertion, line * 2 + insertion),
            SYSML.replace(insertion, insertion + line),
            SYSML.replace(insertion, line.replace("ScalarValues", "Other") + insertion),
            SYSML.replace(insertion, line.strip() + " " + insertion),
        ):
            with self.subTest(source=source):
                result = check_source("sysml", source, {"parameters": {"bodyMass": 85}}, DESIGN)
                self.assertIn("missing_import_visibility", result["details"])
                self.assertIsNone(scalar_import_revision(source))
        comments = "    /*\n" + line + "    */\n    part 'import';\n"
        source = SYSML.replace(insertion, comments + insertion)
        result = check_source("sysml", source, {"parameters": {"bodyMass": 85}}, DESIGN)
        self.assertEqual(result["status"], "PASS")
        self.assertIsNone(scalar_import_revision(source))

    def test_sysml_comments_and_wrong_endpoints_do_not_satisfy_design(self):
        source = SYSML.replace("part P3;", "/* part P3; */").replace("P1.axle to nose.center", "P1.axle to P4.center")
        result = check_source("sysml", source, {"parameters": {"bodyMass": 86}}, DESIGN)
        self.assertEqual(result["status"], "FAIL")
        self.assertEqual(result["details"]["missing_parts"], ["P3"])
        self.assertIn("C1", result["details"]["missing_connections"])
        self.assertEqual(result["details"]["parameter_mismatches"], ["bodyMass"])

    def test_modelica_accepts_derivatives_with_coefficients_and_indexed_states(self):
        result = check_source("modelica", MODELICA, MANIFEST, DESIGN)
        self.assertEqual(result["issues"], [])
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["details"]["postprocessing_parameters"], ["upExitX"])
        self.assertEqual(result["details"]["unreferenced_geometry_anchors"], ["lastRiserX"])

    def test_modelica_detects_prescribed_motion_and_placeholder_diagnostics(self):
        source = MODELICA.replace("der(xBody) = vx;", "der(xBody) = bodyMass;").replace(
            "normalFront = max(-zFront, 0);", "normalFront = 0;").replace("zNose - zFront;", "zFront - zNose;")
        result = check_source("modelica", source, MANIFEST, DESIGN)
        self.assertEqual(result["status"], "FAIL")
        self.assertEqual(result["details"]["missing_body_motion"], ["xBody"])
        self.assertEqual(result["details"]["constant_outputs"], ["normalFront"])
        self.assertTrue(any("高度差" in issue for issue in result["issues"]))

    def test_modelica_rejects_parameter_mentioned_only_in_dead_binding(self):
        source = MODELICA.replace("  Real xBody", "  Real unusedMass = bodyMass;\n  Real xBody").replace(
            "bodyMass*der(vx) = normalFront;", "der(vx) = normalFront;").replace("normalFront/bodyMass", "normalFront")
        result = check_source("modelica", source, MANIFEST, DESIGN)
        self.assertEqual(result["status"], "FAIL")
        self.assertEqual(result["details"]["unconnected_parameters"], ["bodyMass"])

    def test_modelica_rejects_array_modifiers_missing_each(self):
        cases = (
            ("Real omega[3];", "Real omega[3](start={0.0, 0.0, 0.0}, fixed=true);", "omega", "fixed", "each fixed=true"),
            ("Real omega[3];", "parameter Integer n = 3;\n  Real omega[n](fixed=true);", "omega", "fixed", "each fixed=true"),
            ("Real omega[3];", "Real omega[3](start=0);", "omega", "start", "start={...}"),
            ("Real omega[3];", "Real[3] omega(start=-1.5, each fixed=true);", "omega", "start", "each start=-1.5"),
            ("Real omega[3];", "parameter Real w0 = 0.0;\n  Real omega[3](start=w0, each fixed=true);", "omega", "start", "each start=w0"),
            ("Real omega[3];", 'Real omega[3](unit="rad/s");', "omega", "unit", 'each unit="rad/s"'),
        )
        for old, new, var_name, attr_name, hint in cases:
            with self.subTest(decl=new):
                source = MODELICA.replace(old, new)
                result = check_source("modelica", source, MANIFEST, DESIGN)
                self.assertEqual(result["status"], "FAIL")
                mods = result["details"]["missing_each_modifiers"]
                self.assertEqual(len(mods), 1, mods)
                self.assertEqual((mods[0]["variable"], mods[0]["attribute"]), (var_name, attr_name))
                self.assertTrue(any(var_name in issue and attr_name in issue and hint in issue
                                    for issue in result["issues"]), result["issues"])

    def test_modelica_accepts_valid_array_and_scalar_modifiers(self):
        valid_declarations = (
            "Real omega[3](each fixed=true);",
            "Real omega[3](start={0.0, 0.0, 0.0}, each fixed=true);",
            "Real omega[3](start=zeros(3), each fixed=true);",
            "Real omega[3](start=fill(0, 3), each fixed=true);",
            "Real omega[3](each start=0.0, each fixed=true);",
            'Real omega[3](each unit="rad/s", start={0, 0, 0}, each fixed=true);',
            "parameter Real initOmega[3] = zeros(3);\n  Real omega[3](start=initOmega, each fixed=true);",
            'Real omega[3];\n  Real scalarHint(start=0, fixed=true) "Real fake[3](fixed=true);";\n  // Real commentArr[3](fixed=true);',
        )
        for decl in valid_declarations:
            with self.subTest(decl=decl):
                source = MODELICA.replace("Real omega[3];", decl)
                result = check_source("modelica", source, MANIFEST, DESIGN)
                self.assertEqual(result["details"]["missing_each_modifiers"], [])
                self.assertEqual(result["issues"], [])
                self.assertEqual(result["status"], "PASS")

    def test_find_top_level_equals_skips_equality_and_keeps_multiple_assignment_detection(self):
        # P0-1: '==' must NOT be misclassified as a top-level assignment '='
        eq_stmt = "rear_cmdTorque = if rear.supportStep == 0 then 20.0 else 35.0"
        first_eq = _find_top_level_equals(eq_stmt, 0)
        self.assertEqual(first_eq, eq_stmt.index(" = ") + 1)
        rhs = eq_stmt[first_eq + 1 :]
        self.assertIsNone(_find_top_level_equals(rhs, 0))

        # Relational and algorithm operators must also be skipped
        for non_assign in ("a == b", "a <= b", "a >= b", "a <> b", "a != b", "a := b", "f(x = 1) == 0"):
            with self.subTest(expr=non_assign):
                self.assertIsNone(_find_top_level_equals(non_assign, 0))

        # Multiple top-level '=' in a single equation must still be caught
        multi = "a = b = 1.0"
        pos1 = _find_top_level_equals(multi, 0)
        self.assertIsNotNone(pos1)
        pos2 = _find_top_level_equals(multi[pos1 + 1 :], 0)
        self.assertIsNotNone(pos2)
