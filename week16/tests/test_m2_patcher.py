"""M2 tests for surgical ``value_span`` in-place SysML patcher (``v14_sysml.patcher``)."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import tempfile
import unittest

from v14_sysml.extractor import extract_ir
from v14_sysml.ir import SpecAudit
from v14_sysml.parser import parse_sysml
from v14_sysml.patcher import (
    PatchEdit,
    apply_patch_batch,
    patch_project_files,
    patch_sysml_attribute,
    patch_sysml_doc,
)
from v14_sysml.validator import validate_ir

WEEK15_DIR = Path(__file__).resolve().parent.parent
GOLDEN_OUT = WEEK15_DIR / "outputs" / "m1-golden"


class TestM2Patcher(unittest.TestCase):
    def test_value_span_inplace_preserves_comments_blank_lines_and_indentation(self) -> None:
        src = (GOLDEN_OUT / "four_wheel" / "model.sysml").read_text(encoding="utf-8")
        # Inject custom comment, trailing inline comment, and extra blank line around target attribute
        injected = src.replace(
            ":>> wheelMass = 4.0;",
            "// CUSTOM_HEADER_COMMENT\n\n            :>> wheelMass = 4.0;  // keep inline comment",
            1,
        )
        res = patch_sysml_attribute(injected, "frontPair.wheelMass", 4.5, v1_sysml_source=src)
        self.assertEqual(res.status, "ok", res.errors)
        assert res.sysml_text is not None
        self.assertIn("// CUSTOM_HEADER_COMMENT\n\n            :>> wheelMass = 4.5;  // keep inline comment", res.sysml_text)

        # Verify ONLY the exact value_span changed (line count & all other lines identical)
        orig_lines = injected.splitlines()
        new_lines = res.sysml_text.splitlines()
        self.assertEqual(len(orig_lines), len(new_lines))
        diff_lines = [(i, a, b) for i, (a, b) in enumerate(zip(orig_lines, new_lines)) if a != b]
        self.assertEqual(len(diff_lines), 1)
        self.assertIn("4.0", diff_lines[0][1])
        self.assertIn("4.5", diff_lines[0][2])

        # Verify derived formula wheelInertia = 0.5 * wheelMass * radius ** 2 dynamically updated!
        ir = extract_ir(parse_sysml(res.sysml_text))
        fp = next(w for w in ir.wheels if w.id == "frontPair")
        self.assertAlmostEqual(fp.wheel_mass, 4.5, places=9)
        self.assertAlmostEqual(fp.wheel_inertia, 0.5 * 4.5 * 0.2 ** 2, places=9)

        # Verify deviates_from_v1 flag
        self.assertEqual(len(res.changes), 1)
        self.assertTrue(res.changes[0].deviates_from_v1)
        self.assertEqual(res.changes[0].v1_value, 4.0)

    def test_insert_library_default_override_preserves_formatting(self) -> None:
        src = (GOLDEN_OUT / "four_wheel" / "model.sysml").read_text(encoding="utf-8")
        res = patch_sysml_attribute(src, "frontPair.bearingDamping", 0.05)
        self.assertEqual(res.status, "ok", res.errors)
        assert res.sysml_text is not None
        self.assertTrue(res.changes[0].inserted)
        self.assertIn(":>> bearingDamping = 0.05;", res.sysml_text)
        ir = extract_ir(parse_sysml(res.sysml_text))
        fp = next(w for w in ir.wheels if w.id == "frontPair")
        self.assertAlmostEqual(fp.bearing_damping, 0.05, places=9)

    def test_locked_attribute_requires_confirmation_and_unlock_syncs_audit(self) -> None:
        src = (GOLDEN_OUT / "asym2_planar" / "model.sysml").read_text(encoding="utf-8")
        audit = json.loads((GOLDEN_OUT / "asym2_planar" / "spec_audit.json").read_text(encoding="utf-8"))
        # Find an actual locked attribute in asym2_planar
        ir0 = extract_ir(parse_sysml(src))
        locked_target = None
        for attr in ir0.chassis.locked_attrs:
            locked_target = f"chassis.{attr}"
            break
        if locked_target is None:
            for w in ir0.wheels:
                if w.locked_attrs:
                    locked_target = f"{w.id}.{next(iter(w.locked_attrs))}"
                    break
        self.assertIsNotNone(locked_target, "asym2_planar golden fixture should contain at least one @Locked attribute")
        assert locked_target is not None

        # 1. Without unlock_confirmed -> blocked cleanly
        res_blocked = patch_sysml_attribute(src, locked_target, 86.0 if "bodyMass" in locked_target else 0.88, audit=audit, unlock_confirmed=False)
        self.assertEqual(res_blocked.status, "locked_confirmation_required")
        self.assertEqual(len(res_blocked.locked_items), 1)
        self.assertIsNone(res_blocked.sysml_text)

        # 2. With unlock_confirmed=True -> removes @Locked, updates spec_audit.json, passes validate_ir orphan check
        new_val = 86.0 if "bodyMass" in locked_target else 0.88
        res_ok = patch_sysml_attribute(src, locked_target, new_val, audit=audit, unlock_confirmed=True)
        self.assertEqual(res_ok.status, "ok", res_ok.errors)
        assert res_ok.sysml_text is not None and res_ok.audit is not None
        self.assertTrue(res_ok.changes[0].was_locked)
        self.assertTrue(res_ok.changes[0].unlocked)
        self.assertNotIn(locked_target, res_ok.audit.get("locked_keys", {}))

        # Re-validate patched SysML + updated audit
        ir1 = extract_ir(parse_sysml(res_ok.sysml_text))
        rep = validate_ir(ir1, audit=SpecAudit.from_dict(res_ok.audit))
        non_sym_errs = [e for e in rep.errors if e.code != "planar_symmetry_violation"]
        self.assertEqual(non_sym_errs, [])

    def test_atomic_rollback_on_validation_failure_and_doc_numeric_drift(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)
            shutil.copy2(GOLDEN_OUT / "four_wheel" / "model.sysml", pdir / "model.sysml")
            shutil.copy2(GOLDEN_OUT / "four_wheel" / "spec_audit.json", pdir / "spec_audit.json")
            orig_bytes = (pdir / "model.sysml").read_bytes()

            # Negative radius -> must fail validation and NOT write to disk
            r1 = patch_project_files(pdir, [PatchEdit.attribute("frontPair.radius", -0.5)])
            self.assertEqual(r1.status, "validation_failed")
            self.assertEqual((pdir / "model.sysml").read_bytes(), orig_bytes)

            # Doc containing digits -> violates doc_numeric_drift -> must rollback atomically
            r2 = patch_project_files(pdir, [PatchEdit.doc("part:frontPair", "前主轮直径400mm")])
            self.assertEqual(r2.status, "validation_failed")
            self.assertTrue(any(e.get("code") == "doc_numeric_drift" for e in r2.errors))
            self.assertEqual((pdir / "model.sysml").read_bytes(), orig_bytes)

            # Valid Chinese doc edit (no digits) -> succeeds cleanly
            r3 = patch_project_files(pdir, [PatchEdit.doc("part:frontPair", "前主轴高附着驱动轮组")])
            self.assertEqual(r3.status, "ok", r3.errors)
            ir3 = extract_ir(parse_sysml((pdir / "model.sysml").read_text(encoding="utf-8")))
            fp = next(w for w in ir3.wheels if w.id == "frontPair")
            self.assertEqual(fp.zh_name, "前主轴高附着驱动轮组")

    def test_batch_edit_with_views_sysml_id_prefix(self) -> None:
        src = (GOLDEN_OUT / "four_wheel" / "model.sysml").read_text(encoding="utf-8")
        res = apply_patch_batch(
            src,
            [
                PatchEdit.attribute("attr:chassis.speedTarget", 0.14),
                PatchEdit.attribute("attr:frontPair.wheelMass", 4.2),
            ],
        )
        self.assertEqual(res.status, "ok", res.errors)
        assert res.sysml_text is not None
        ir = extract_ir(parse_sysml(res.sysml_text))
        self.assertAlmostEqual(ir.chassis.speed_target or 0.0, 0.14, places=9)
        fp = next(w for w in ir.wheels if w.id == "frontPair")
        self.assertAlmostEqual(fp.wheel_mass, 4.2, places=9)


if __name__ == "__main__":
    unittest.main()
