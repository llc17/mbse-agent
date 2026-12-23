"""M1a tests: fixture SHA-256 verification, 4 golden roundtrip idempotence, coverage, doc/audit invariants, manifest alignment."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import re
import sys
import unittest

WEEK15_DIR = Path(__file__).resolve().parents[1]
if str(WEEK15_DIR) not in sys.path:
    sys.path.insert(0, str(WEEK15_DIR))

from v14_sysml import (  # noqa: E402
    AUDIT_FORBIDDEN_KEYS,
    DERIVED_EXCLUDED_KEYS,
    TerrainIR,
    build_from_design,
    check_design_coverage,
    extract_ir,
    format_sysml,
    has_full_coverage,
    ir_to_multibody_direct_params,
    ir_to_planar_flat_params,
    parse_sysml,
    validate_ir,
    warmup_parser,
)

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "golden_designs"

GOLDEN_CASES = (
    ("asym2_planar", "Asym2PlanarVehicle", "V13Planar"),
    ("m5_arm_slider", "M5ArmSliderVehicle", "V13MultiBody"),
    ("flat_cruise", "FlatCruiseVehicle", "V13MultiBody"),
    ("four_wheel", "FourWheelVehicle", "V13MultiBody"),
)

# Derived chassis net parameters & terrain summary anchors not stored directly as scalar inputs in IR
MULTIBODY_DERIVED_MANIFEST_KEYS = frozenset({
    "chassisMass",
    "chassisPitchInertia",
    "chassisCmX",
    "chassisCmZ",
    "nFaces",
    "terrainStartZ",
    "terrainEndZ",
    "terrainPeakZ",
    "firstDropX",  # derived down_entry_x anchor for 双向对称
})


def setUpModule() -> None:
    warmup_parser()


class TestIRRoundtrip(unittest.TestCase):
    def _load(self, slug: str) -> tuple[dict, dict]:
        d = json.loads((FIXTURES_DIR / slug / "确认设计.json").read_text(encoding="utf-8-sig"))
        m = json.loads((FIXTURES_DIR / slug / "manifest.json").read_text(encoding="utf-8-sig"))
        return d, m

    def test_fixtures_sha256_integrity(self) -> None:
        manifest_path = FIXTURES_DIR / "fixtures_sha256.json"
        self.assertTrue(manifest_path.is_file(), "fixtures_sha256.json missing")
        record = json.loads(manifest_path.read_text(encoding="utf-8"))
        files = record.get("files", {})
        self.assertEqual(len(files), 8, "Expected 4 golden fixtures x 2 files = 8 entries")
        for rel, meta in files.items():
            fpath = FIXTURES_DIR / rel
            self.assertTrue(fpath.is_file(), f"Fixture file missing: {rel}")
            raw = fpath.read_bytes()
            self.assertEqual(len(raw), meta["bytes"], f"Byte length mismatch for {rel}")
            self.assertEqual(hashlib.sha256(raw).hexdigest(), meta["sha256"], f"SHA-256 mismatch for {rel}")

    def test_field_disposition_full_coverage_all_four_golden(self) -> None:
        for slug, _, _ in GOLDEN_CASES:
            with self.subTest(slug=slug):
                d, _ = self._load(slug)
                gaps = check_design_coverage(d)
                self.assertTrue(has_full_coverage(d), f"{slug} has uncovered keys: {gaps}")

    def test_four_golden_roundtrip_idempotent_and_valid(self) -> None:
        for slug, pkg_name, expected_backend in GOLDEN_CASES:
            with self.subTest(slug=slug):
                d, m = self._load(slug)
                res = build_from_design(d, m, package_name=pkg_name)
                self.assertEqual(res.status, "ok", f"{slug} build failed: {res.confirmation_reasons} / {res.validation}")
                assert res.sysml_text is not None and res.ir is not None and res.audit is not None
                self.assertEqual(res.ir.backend_hint, expected_backend)
                self.assertEqual(res.ir.mode, "v14_subset")
                assert res.validation is not None
                self.assertTrue(res.validation.ok)
                self.assertEqual(len(res.validation.warnings), 0, f"{slug} unexpected warnings: {res.validation.warnings}")

                # Roundtrip 2: IR -> SysML must match byte-for-byte
                sysml_2 = format_sysml(res.ir)
                self.assertEqual(sysml_2, res.sysml_text, f"{slug} second format differs from first")

                # Roundtrip 3: Parse -> Extract -> Format must remain byte-for-byte identical
                parsed_2 = parse_sysml(sysml_2)
                self.assertEqual(parsed_2.mode, "SLL")
                ir_2 = extract_ir(parsed_2)
                sysml_3 = format_sysml(ir_2)
                self.assertEqual(sysml_3, res.sysml_text, f"{slug} third format differs from first")

                # Validate with strict doc check + audit check
                v2 = validate_ir(ir_2, audit=res.audit, strict_doc_no_numbers=True)
                self.assertTrue(v2.ok, f"{slug} post-roundtrip validation failed: {v2.errors}")

    def test_doc_zero_numeric_drift_all_four_golden(self) -> None:
        doc_re = re.compile(r"doc\s*/\*(.*?)\*/", re.S)
        for slug, pkg_name, _ in GOLDEN_CASES:
            with self.subTest(slug=slug):
                d, m = self._load(slug)
                res = build_from_design(d, m, package_name=pkg_name)
                assert res.sysml_text is not None
                docs = doc_re.findall(res.sysml_text)
                self.assertGreater(len(docs), 0)
                for body in docs:
                    self.assertNotRegex(body, r"\d", f"{slug} doc comment contains digits: {body!r}")

    def test_spec_audit_zero_numeric_duplication_and_no_derived_chassis_in_ir(self) -> None:
        for slug, pkg_name, _ in GOLDEN_CASES:
            with self.subTest(slug=slug):
                d, m = self._load(slug)
                res = build_from_design(d, m, package_name=pkg_name)
                assert res.ir is not None and res.audit is not None

                # ChassisIR must NOT store derived net mass / cmX / cmZ / net pitch inertia
                chassis_dict = res.ir.to_dict()["chassis"]
                for forbidden in DERIVED_EXCLUDED_KEYS | {"cmX", "cmZ", "cm_x", "cm_z", "net_mass"}:
                    self.assertNotIn(forbidden, chassis_dict)

                # spec_audit.json must contain ZERO forbidden keys and ZERO int/float values
                def _assert_clean(obj, path=""):
                    if isinstance(obj, dict):
                        for k, v in obj.items():
                            self.assertNotIn(k, AUDIT_FORBIDDEN_KEYS, f"{slug} forbidden audit key at {path}.{k}")
                            _assert_clean(v, f"{path}.{k}")
                    elif isinstance(obj, list):
                        for idx, item in enumerate(obj):
                            _assert_clean(item, f"{path}[{idx}]")
                    else:
                        self.assertNotIn(type(obj), (int, float), f"{slug} numeric value {obj!r} leaked at {path}")

                _assert_clean(res.audit.to_dict())

    def test_four_wheel_equivalence_merging_and_audit(self) -> None:
        d, m = self._load("four_wheel")
        res = build_from_design(d, m, package_name="FourWheelVehicle")
        self.assertEqual(res.status, "ok")
        assert res.ir is not None and res.audit is not None

        self.assertEqual(len(res.ir.wheels), 2)
        by_id = {w.id: w for w in res.ir.wheels}
        self.assertEqual(by_id["frontPair"].short_name, "P3")
        self.assertEqual(by_id["frontPair"].equivalent_members, ["P3", "P4"])
        self.assertEqual(by_id["frontPair"].equivalent_count, 2)
        self.assertFalse(by_id["frontPair"].wheel_inertia_overridden)

        self.assertEqual(by_id["rearPair"].short_name, "P5")
        self.assertEqual(by_id["rearPair"].equivalent_members, ["P5", "P6"])
        self.assertEqual(by_id["rearPair"].equivalent_count, 2)

        # Merged connections: J1+J2 and J3+J4, plus J5 payloadFix
        conn_by_short = {c.short_name: c for c in res.ir.connections}
        self.assertEqual(conn_by_short["J1"].merged_members, ["J1", "J2"])
        self.assertEqual(conn_by_short["J3"].merged_members, ["J3", "J4"])
        self.assertEqual(conn_by_short["J5"].merged_members, ["J5"])

        # Per-wheel torque derivation recorded as "AI 推算" in audit without repeating numbers
        self.assertEqual(res.audit.wheel_audit["P3"]["per_wheel_torque_derivation"]["source_category"], "AI 推算")
        self.assertEqual(res.audit.wheel_audit["P5"]["per_wheel_torque_derivation"]["source_category"], "AI 推算")
        # No active mechanisms -> no R_STOP_PENETRATION requirement
        req_shorts = {r.short_name for r in res.ir.requirements}
        self.assertNotIn("R_STOP_PENETRATION", req_shorts)
        self.assertIn("R_TIP_OVER", req_shorts)

    def test_flat_cruise_passive_nose_wheel_and_inertia_override(self) -> None:
        d, m = self._load("flat_cruise")
        res = build_from_design(d, m, package_name="FlatCruiseVehicle")
        self.assertEqual(res.status, "ok")
        assert res.ir is not None

        self.assertIsNone(res.ir.payload)
        nose = next(w for w in res.ir.wheels if w.id == "noseWheel")
        self.assertFalse(nose.driven)
        self.assertEqual(nose.torque_limit, 0.0)
        self.assertTrue(nose.wheel_inertia_overridden)
        self.assertAlmostEqual(nose.wheel_inertia, 0.0012, places=12)
        self.assertEqual(res.ir.terrain.faces, [])
        self.assertEqual(res.ir.terrain.levels, [0.0])
        req_shorts = {r.short_name for r in res.ir.requirements}
        self.assertIn("R_STOP_PENETRATION", req_shorts)

    def test_direct_parameters_match_manifest_within_1e_12(self) -> None:
        for slug, pkg_name, backend in GOLDEN_CASES:
            if backend != "V13MultiBody":
                continue
            with self.subTest(slug=slug):
                d, m = self._load(slug)
                res = build_from_design(d, m, package_name=pkg_name)
                self.assertEqual(res.status, "ok")
                assert res.ir is not None
                direct = ir_to_multibody_direct_params(res.ir)
                for k, mv in m["parameters"].items():
                    if k in MULTIBODY_DERIVED_MANIFEST_KEYS:
                        continue
                    self.assertIn(k, direct, f"{slug} missing direct param {k}")
                    self.assertTrue(
                        math.isclose(float(direct[k]), float(mv), rel_tol=1e-12, abs_tol=1e-15),
                        f"{slug}.{k}: got {direct[k]} != manifest {mv}",
                    )
                # Solver settings match manifest
                self.assertTrue(math.isclose(res.ir.solver.stop_time, m["stop_time_s"], rel_tol=1e-12))
                self.assertTrue(math.isclose(res.ir.solver.output_interval, m["output_interval_s"], rel_tol=1e-12))
                self.assertTrue(math.isclose(res.ir.solver.max_step, m["max_step_s"], rel_tol=1e-12))
                self.assertTrue(math.isclose(res.ir.solver.tolerance, m["tolerance"], rel_tol=1e-12))

    def test_asym2_planar_bidirectional_reversibility_and_locks(self) -> None:
        d, m = self._load("asym2_planar")
        res = build_from_design(d, m, package_name="Asym2PlanarVehicle")
        self.assertEqual(res.status, "ok")
        assert res.ir is not None and res.audit is not None

        # Friction locked across all 3 wheel groups with manifest.source provenance attached
        for wid in ("noseWheel", "frontMain", "rearMain"):
            lk = res.audit.locked_keys[f"{wid}.frictionMu"]
            self.assertEqual(lk["sheet_fields"], ["轮地摩擦系数"])
            self.assertEqual(lk["manifest_source_key"], "frictionMu")
            self.assertEqual(lk["manifest_source_category"], "用户给定")
        self.assertEqual(len(res.audit.locked_keys), 3)

        # Mission exit lines live in Requirements.R_MISSION (derived downLastRiserX/totalRise excluded!)
        mission_req = next(r for r in res.ir.requirements if r.short_name == "R_MISSION")
        self.assertAlmostEqual(mission_req.extra_params["upExitX"], 7.56, places=12)
        self.assertAlmostEqual(mission_req.extra_params["downExitX"], 15.18, places=12)
        self.assertAlmostEqual(mission_req.extra_params["exitBaselineX"], 14.68, places=12)
        self.assertNotIn("downLastRiserX", mission_req.extra_params)
        self.assertNotIn("totalRise", mission_req.extra_params)
        self.assertNotIn("upExitX", res.ir.terrain.attr_spans)
        self.assertNotIn("downExitX", res.ir.terrain.attr_spans)

        # Full reversible flat parameter match against manifest.json["parameters"]
        flat = ir_to_planar_flat_params(res.ir, inertia_basis=res.audit.modeling_basis["inertia_basis"])
        for k, mv in m["parameters"].items():
            self.assertIn(k, flat, f"asym2_planar missing flat key {k}")
            self.assertTrue(
                math.isclose(float(flat[k]), float(mv), rel_tol=1e-12, abs_tol=1e-15),
                f"asym2_planar.{k}: got {flat[k]} != manifest {mv}",
            )

    def test_multi_source_locked_keys_and_stop_penetration_unit_scale(self) -> None:
        d, m = self._load("m5_arm_slider")
        res = build_from_design(d, m, package_name="M5LockAndUnitCheck")
        self.assertEqual(res.status, "ok")
        assert res.ir is not None and res.audit is not None

        # Multi-source lock preserved (both 已知车辆质量 and 任务载荷质量 retained without overwrite)
        bm_lock = res.audit.locked_keys["chassis.bodyMass"]
        self.assertEqual(bm_lock["sheet_fields"], ["已知车辆质量", "任务载荷质量"])
        # MultiBody manifest source key attached
        r_lock = res.audit.locked_keys["frontMain.radius"]
        self.assertEqual(r_lock["manifest_source_key"], "frontMain_radius")

        # R_STOP_PENETRATION carries explicit mm->m unitScale=0.001 through roundtrip
        stop_req = next(r for r in res.ir.requirements if r.short_name == "R_STOP_PENETRATION")
        self.assertEqual(stop_req.judge_metric_key, "credibility.max_stop_penetration_mm")
        self.assertAlmostEqual(stop_req.judge_unit_scale, 0.001, places=12)
        intr_req = next(r for r in res.ir.requirements if r.short_name == "R_INTRUSION")
        self.assertAlmostEqual(intr_req.judge_unit_scale, 1.0, places=12)

    def test_remaining_three_terrain_types_and_variable_steps_roundtrip(self) -> None:
        import copy

        d, m = self._load("four_wheel")
        base_res = build_from_design(d, m, package_name="TerrainRoundtripBase")
        self.assertEqual(base_res.status, "ok")
        assert base_res.ir is not None

        terrains = {
            "pure_down_uniform": TerrainIR(
                gravity=9.81, terrain_type="纯下", first_drop_x=1.2, step_count=4, step_drop=0.08, step_run=0.30
            ),
            "pure_down_variable": TerrainIR(
                gravity=9.81, terrain_type="纯下", first_drop_x=1.0, drops=[0.08, 0.07, 0.06], gaps=[0.28, 0.25]
            ),
            "bidir_asymmetric": TerrainIR(
                gravity=9.81,
                terrain_type="双向非对称",
                first_riser_x=1.0,
                landing_run=1.5,
                up_rises=[0.09, 0.08],
                up_gaps=[0.30],
                down_drops=[0.07, 0.06, 0.04],
                down_gaps=[0.28, 0.26],
            ),
            "flat_explicit": TerrainIR(gravity=9.81, terrain_type="平地", flat_z=0.0),
            "pure_up_variable": TerrainIR(
                gravity=9.81, terrain_type="纯上", first_riser_x=0.5, rises=[0.08, 0.09, 0.07], gaps=[0.30, 0.28]
            ),
        }
        for label, terr in terrains.items():
            with self.subTest(terrain=label):
                ir = copy.deepcopy(base_res.ir)
                ir.terrain = terr
                txt1 = format_sysml(ir)
                parsed = parse_sysml(txt1)
                self.assertEqual(parsed.mode, "SLL")
                ir2 = extract_ir(parsed)
                txt2 = format_sysml(ir2)
                self.assertEqual(txt2, txt1, f"{label} terrain roundtrip not idempotent")
                rep = validate_ir(ir2, strict_doc_no_numbers=True)
                self.assertTrue(rep.ok, f"{label} terrain validation errors: {rep.errors}")
                self.assertEqual(ir2.terrain.terrain_type, terr.terrain_type)


if __name__ == "__main__":
    unittest.main()
