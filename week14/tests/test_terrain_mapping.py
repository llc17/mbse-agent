"""Offline regression checks for deterministic edits to product-authored terrain."""

import json
from pathlib import Path
import unittest

from week14.terrain_mapping import map_terrain


ARCHIVE = Path(__file__).resolve().parents[1] / "results" / "s3-asym2" / "组件装配"


class TerrainMappingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = (ARCHIVE / "model.mo").read_bytes()
        cls.parameters = json.loads((ARCHIVE / "manifest.json").read_text(encoding="utf-8"))["parameters"]

    def test_real_product_wrapper_changes_only_five_terrain_declarations(self):
        effective, report = map_terrain(self.source, self.parameters)
        self.assertEqual((effective, report), map_terrain(self.source, self.parameters))
        self.assertEqual(json.loads(json.dumps(report, allow_nan=False)), report)
        self.assertEqual(report["component"], "vehicle")
        self.assertEqual(report["dimensions"], {"rises": 20, "gaps": 19, "nFaces": 40,
                                               "terrainFaces": 40, "terrainLevels": 41})
        self.assertAlmostEqual(report["endpoints_m"]["last_ascent_riser_x"], 7.06)
        self.assertAlmostEqual(report["endpoints_m"]["last_descent_riser_x"], 14.40)
        self.assertAlmostEqual(report["endpoints_m"]["platform_height"], 1.5825)
        replacements = {
            b"nFaces = 40;": b"nFaces = 2*stepCount;",
            b"Real rises[20]": b"Real rises[stepCount] = cat(1, fill(stepRise, stepCount - 2), {lastRise19, lastRise20});",
            b"Real upperGaps[19]": b"Real upperGaps[stepCount - 1] = cat(1, fill(stepRun, stepCount - 3), {gap19, gap20});",
            b"mirrorRises[40]": b"mirrorRises[2*stepCount + 1] = V13Planar.mirrorLevels(rises);",
            b"mirrorFaceXs[40]": b"mirrorFaceXs[2*stepCount] = V13Planar.mirrorFaces(firstRiserX, upperGaps, downEntryX);",
        }
        old_lines = self.source.splitlines(keepends=True)
        new_lines = effective.splitlines(keepends=True)
        self.assertEqual(len(old_lines), len(new_lines))
        changes = 0
        for old, new in zip(old_lines, new_lines):
            if old != new:
                changes += 1
                expected, = (value for target, value in replacements.items() if target in old)
                self.assertIn(expected, new)
        self.assertEqual(changes, 5)
        self.assertEqual(map_terrain(effective, self.parameters)[0], effective)
        self.assertEqual(map_terrain(effective, self.parameters)[1]["edits"], [])

    def test_new_count_and_special_values_propagate_to_report(self):
        updated = dict(self.parameters, stepCount=3, lastRise20=0.09, gap19=0.35, gap20=0.2)
        source = (self.source.replace(b"stepCount = 20;", b"stepCount = 3;")
                  .replace(b"lastRise20 = 0.065;", b"lastRise20 = 0.09;")
                  .replace(b"gap19 = 0.22;", b"gap19 = 0.35;")
                  .replace(b"gap20 = 0.08;", b"gap20 = 0.2;"))
        effective, report = map_terrain(source, updated)
        self.assertEqual(report["dimensions"], {"rises": 3, "gaps": 2, "nFaces": 6,
                                               "terrainFaces": 6, "terrainLevels": 7})
        self.assertAlmostEqual(report["endpoints_m"]["last_ascent_riser_x"], 2.55)
        self.assertAlmostEqual(report["endpoints_m"]["last_descent_riser_x"], 9.89)
        self.assertAlmostEqual(report["endpoints_m"]["platform_height"], 0.2475)
        self.assertIn(b"lastRise20 = 0.09;", effective)
        self.assertIn(b"gap19 = 0.35;", effective)

    def test_inline_helpers_and_aliases_follow_active_modifier(self):
        source = self.source.replace(b"  V13Planar.Vehicle vehicle(", b"""
  parameter Integer activeCount = 40;
  parameter Integer activeCountAlias = activeCount;
  parameter Real firstAlias = firstRiserX;
  V13Planar.Vehicle vehicle(""")
        source = (source.replace(b"V13Planar.mirrorLevels(rises);", b"fill(0, 40);")
                  .replace(b"V13Planar.mirrorFaces(firstRiserX, upperGaps, downEntryX);", b"fill(0, 40);")
                  .replace(b"nFaces = nFaces,", b"nFaces = activeCountAlias,")
                  .replace(b"terrainFaces = mirrorFaceXs,", b"terrainFaces = V13Planar.mirrorFaces(firstAlias, upperGaps, downEntryX),")
                  .replace(b"terrainLevels = mirrorRises,", b"terrainLevels = V13Planar.mirrorLevels(rises),"))
        effective, report = map_terrain(source, self.parameters)
        self.assertIn(b"parameter Integer activeCount = 2*stepCount;", effective)
        self.assertIn(b"parameter Integer nFaces = 40;", effective)
        self.assertIn(b"parameter Real mirrorRises[40] = fill(0, 40);", effective)
        self.assertIn(b"parameter Real mirrorFaceXs[40] = fill(0, 40);", effective)
        self.assertFalse(any(edit["target"].startswith("mirror") for edit in report["edits"]))

    def test_standard_inline_form_preserves_comments_and_strings(self):
        source = b"""model Inline "V13Planar.Vehicle fake(nFaces=0)"
  parameter Integer stepCount=3;
  parameter Real stepRise=0.08;
  parameter Real stepRun=0.28;
  parameter Real lastRise19=0.0775;
  parameter Real lastRise20=0.065;
  parameter Real gap19=0.22;
  parameter Real gap20=0.08;
  parameter Real firstRiserX=2.0;
  parameter Real downEntryX=9.34;
  /* V13Planar.Vehicle fake(nFaces=0, terrainLevels=unsupported()); */
  V13Planar.Vehicle v(
    nFaces = 2 /* active faces */ * stepCount,
    terrainFaces = V13Planar.mirrorFaces(firstRiserX,cat(1,fill(stepRun, stepCount-3),{gap19,gap20}),downEntryX),
    terrainLevels = V13Planar.mirrorLevels(cat(1,fill(stepRise,stepCount-2),{lastRise19,lastRise20})));
end Inline;
""".replace(b"\n", b"\r\n")
        effective, report = map_terrain(source, dict(self.parameters, stepCount=3))
        self.assertEqual(effective, source)
        self.assertEqual(report["edits"], [])

    def test_rejects_ambiguous_unsupported_and_shared_geometry(self):
        scenarios = (
            (b"terrainFaces = mirrorFaceXs,", b"terrainFaces = mirrorFaceXs, terrainFaces = mirrorFaceXs,", "重复"),
            (b"terrainFaces = mirrorFaceXs,", b"terrainFaces = rogueFaces(firstRiserX),", "mirrorFaces"),
            (b"terrainFaces = mirrorFaceXs,", b"terrainFaces = {1, 2},", "mirrorFaces"),
            (b"nFaces = 40;", b"nFaces = 42;", "立面数"),
            (b"{0.08, 0.08,", b"{0.08, 0.081,", "不支持的上行"),
            (b"V13Planar.mirrorLevels(rises)",
             b"V13Planar.mirrorLevels(cat(1, fill(stepRise, stepCount-2), [lastRise19,lastRise20]))", "不支持的上行"),
            (b"firstRiserX, upperGaps", b"firstRiserX + 1, upperGaps", "锚点"),
            (b"V13Planar.Vehicle vehicle(", b"V13Planar.Vehicle other(nFaces = 0); V13Planar.Vehicle vehicle(", "惟一"),
            (b"V13Planar.Vehicle vehicle(", b"final V13Planar.Vehicle other(nFaces = 0); V13Planar.Vehicle vehicle(", "惟一"),
            (b"import V13Planar;", b"import V13Planar = UncheckedPackage;", "导入别名"),
            (b"bodyMass = bodyMass,", b"bodyMass = nFaces,", "非地形装配"),
            (b"end V13AssembledVehicle;", b"equation\n vehicle.terrainFaces = mirrorFaceXs;\nend V13AssembledVehicle;", "方程"),
        )
        for old, new, reason in scenarios:
            with self.subTest(new=new), self.assertRaisesRegex(ValueError, reason):
                map_terrain(self.source.replace(old, new, 1), self.parameters)

    def test_rejects_indirect_shared_terrain_binding(self):
        source = (self.source.replace(b"  V13Planar.Vehicle vehicle(", b"""
  parameter Integer midCount = nFaces;
  parameter Integer finalCount = midCount;
  V13Planar.Vehicle vehicle(""")
                  .replace(b"nFaces = nFaces,", b"nFaces = finalCount,")
                  .replace(b"bodyMass = bodyMass,", b"bodyMass = finalCount,"))
        with self.assertRaisesRegex(ValueError, "非地形装配.*finalCount"):
            map_terrain(source, self.parameters)

    def test_rejects_missing_or_unconfirmed_scalar_values(self):
        for name, value in (("lastRise20", 0.1), ("stepCount", True), ("gap20", float("nan")), ("downEntryX", 1)):
            with self.subTest(name=name), self.assertRaises(ValueError):
                map_terrain(self.source, dict(self.parameters, **{name: value}))
        missing = {key: value for key, value in self.parameters.items() if key != "gap20"}
        with self.assertRaisesRegex(ValueError, "gap20"):
            map_terrain(self.source, missing)


if __name__ == "__main__":
    unittest.main()
