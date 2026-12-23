"""M3a unit tests for controlled library-restricted structural `.sysml` patcher (`v14_sysml.struct_patcher`)."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import tempfile
import unittest

from v14_sysml.extractor import extract_ir
from v14_sysml.ir import SpecAudit
from v14_sysml.parser import parse_sysml, warmup_parser
from v14_sysml.struct_patcher import (
    add_chassis_port,
    add_connection,
    add_part,
    add_requirement,
    apply_struct_op_to_project,
    delete_chassis_port,
    delete_connection,
    delete_part,
    delete_requirement,
    preview_delete_part,
)
from v14_sysml.validator import validate_ir
from v14_sysml.views import build_four_views

WEEK15_DIR = Path(__file__).resolve().parent.parent
GOLDEN_OUT = WEEK15_DIR / "outputs" / "m1-golden"


def setUpModule() -> None:
    warmup_parser()


class TestM3StructPatcher(unittest.TestCase):
    def _load(self, slug: str) -> tuple[str, dict]:
        src = (GOLDEN_OUT / slug / "model.sysml").read_text(encoding="utf-8")
        audit = json.loads((GOLDEN_OUT / slug / "spec_audit.json").read_text(encoding="utf-8"))
        return src, audit

    def test_add_and_delete_wheel_preserves_comments_and_zero_orphan_audit(self) -> None:
        src, audit = self._load("four_wheel")
        # Inject surrounding user comment that MUST survive both add and delete
        commented = src.replace(
            "part <P5> rearPair : Wheel {",
            "// KEEP_USER_COMMENT_NEAR_REAR_PAIR\n            part <P5> rearPair : Wheel {",
            1,
        )

        # 1. Add an auxiliary front nose wheel mounted to chassis
        r_add = add_part(
            commented,
            part_type="Wheel",
            part_id="noseAux",
            mount="chassis",
            zh_name="前置辅助鼻轮组",
            params={"dx": 0.62, "dz": 0.06, "radius": 0.08, "wheelMass": 0.8, "driven": False, "role": "auxiliary"},
            audit=audit,
        )
        self.assertEqual(r_add.status, "ok", r_add.errors)
        assert r_add.sysml_text is not None and r_add.audit is not None
        self.assertTrue(r_add.requires_control_rewrite)
        self.assertIn("// KEEP_USER_COMMENT_NEAR_REAR_PAIR", r_add.sysml_text)
        self.assertIn("port noseAuxMount : MountPort;", r_add.sysml_text)
        self.assertIn("part <P7> noseAux : Wheel {", r_add.sysml_text)
        self.assertIn("connection <J6> noseAuxAxle : RevoluteJoint connect chassis.noseAuxMount to noseAux.hub;", r_add.sysml_text)

        ir1 = extract_ir(parse_sysml(r_add.sysml_text))
        rep1 = validate_ir(ir1, audit=SpecAudit.from_dict(r_add.audit), strict_doc_no_numbers=True)
        self.assertTrue(rep1.ok, [e.to_dict() for e in rep1.errors])
        self.assertEqual(len(ir1.wheels), 3)
        self.assertIn("P7", r_add.audit["part_audit"])
        self.assertIn("P7", r_add.audit["wheel_audit"])
        self.assertIn("J6", r_add.audit["connection_audit"])

        # 2. Delete the added wheel -> must clean part, connection, orphan chassis port, and audit keys!
        r_del = delete_part(r_add.sysml_text, "noseAux", audit=r_add.audit)
        self.assertEqual(r_del.status, "ok", r_del.errors)
        assert r_del.sysml_text is not None and r_del.audit is not None
        self.assertIn("// KEEP_USER_COMMENT_NEAR_REAR_PAIR", r_del.sysml_text)
        self.assertNotIn("noseAux", r_del.sysml_text)
        self.assertNotIn("port noseAuxMount : MountPort;", r_del.sysml_text)
        self.assertNotIn("P7", r_del.audit["part_audit"])
        self.assertNotIn("P7", r_del.audit["wheel_audit"])
        self.assertNotIn("J6", r_del.audit["connection_audit"])
        self.assertEqual(r_del.impact["orphan_chassis_ports"], ["noseAuxMount"])

        ir2 = extract_ir(parse_sysml(r_del.sysml_text))
        rep2 = validate_ir(ir2, audit=SpecAudit.from_dict(r_del.audit), strict_doc_no_numbers=True)
        self.assertTrue(rep2.ok, [e.to_dict() for e in rep2.errors])
        self.assertEqual(len(ir2.wheels), 2)

    def test_add_swing_arm_and_serial_slider_and_cascade_delete_protection(self) -> None:
        src, audit = self._load("four_wheel")

        # Add SwingArm mounted on chassis
        r1 = add_part(
            src,
            part_type="SwingArm",
            part_id="frontArm",
            mount="chassis",
            zh_name="前置摆臂",
            params={"dx": 0.42, "dz": 0.05, "armDx": 0.20, "phiMinDeg": -30.0, "phiMaxDeg": 40.0, "maxTorque": 40.0, "maxOmega": 1.2},
            audit=audit,
        )
        self.assertEqual(r1.status, "ok", r1.errors)
        assert r1.sysml_text is not None and r1.audit is not None

        # Mount Slider in series on frontArm.tip
        r2 = add_part(
            r1.sysml_text,
            part_type="Slider",
            part_id="tipExt",
            mount="frontArm",
            zh_name="末端伸缩杆",
            params={"axisX": 1.0, "axisZ": 0.0, "sMin": 0.0, "sMax": 0.12, "maxForce": 280.0, "maxSpeed": 0.12},
            audit=r1.audit,
        )
        self.assertEqual(r2.status, "ok", r2.errors)
        assert r2.sysml_text is not None and r2.audit is not None
        self.assertIn("connect frontArm.tip to tipExt.base;", r2.sysml_text)

        # Mount Wheel on tipExt.tip
        r3 = add_part(
            r2.sysml_text,
            part_type="Wheel",
            part_id="tipWheel",
            mount="tipExt",
            zh_name="末端辅助轮",
            params={"dx": 0.0, "dz": 0.0, "radius": 0.07, "wheelMass": 0.6, "driven": False, "role": "auxiliary"},
            audit=r2.audit,
        )
        self.assertEqual(r3.status, "ok", r3.errors)
        assert r3.sysml_text is not None and r3.audit is not None
        self.assertIn("connect tipExt.tip to tipWheel.hub;", r3.sysml_text)

        # Preview deleting frontArm -> MUST list tipExt and tipWheel as dependent cascade parts
        prev = preview_delete_part(r3.sysml_text, "frontArm", audit=r3.audit)
        self.assertEqual(prev.status, "ok")
        dep_ids = [d["id"] for d in prev.impact["dependent_parts"]]
        self.assertEqual(dep_ids, ["tipExt", "tipWheel"])

        # Attempting delete_part WITHOUT cascade=True MUST be intercepted cleanly
        r_blocked = delete_part(r3.sysml_text, "frontArm", cascade=False, audit=r3.audit)
        self.assertEqual(r_blocked.status, "cascade_confirmation_required")
        self.assertIsNone(r_blocked.sysml_text)

        # Executing delete_part WITH cascade=True cleans entire subtree, connections, orphan port, and audit keys!
        r_casc = delete_part(r3.sysml_text, "frontArm", cascade=True, audit=r3.audit)
        self.assertEqual(r_casc.status, "ok", r_casc.errors)
        assert r_casc.sysml_text is not None and r_casc.audit is not None
        for gone in ("frontArm", "tipExt", "tipWheel", "frontArmMount"):
            self.assertNotIn(gone, r_casc.sysml_text)
        ir_final = extract_ir(parse_sysml(r_casc.sysml_text))
        rep_final = validate_ir(ir_final, audit=SpecAudit.from_dict(r_casc.audit), strict_doc_no_numbers=True)
        self.assertTrue(rep_final.ok, [e.to_dict() for e in rep_final.errors])
        self.assertEqual(len(ir_final.mechanisms), 0)
        self.assertEqual(len(ir_final.wheels), 2)

    def test_illegal_deletions_reserved_words_and_non_library_types_blocked(self) -> None:
        src, audit = self._load("four_wheel")

        # 1. Deleting Chassis MUST be rejected
        r_ch = delete_part(src, "chassis", cascade=True, audit=audit)
        self.assertEqual(r_ch.status, "illegal_configuration")

        # 2. Deleting a main wheel when only 2 main wheel groups exist MUST be rejected
        r_mw = delete_part(src, "frontPair", cascade=True, audit=audit)
        self.assertEqual(r_mw.status, "illegal_configuration")

        # 3. Non-library custom type MUST be rejected by controlled physical editor
        r_nl = add_part(src, part_type="CustomLidar", part_id="lidar", mount="chassis", zh_name="激光雷达", audit=audit)
        self.assertEqual(r_nl.status, "unsupported_library_type")

        # 4. Reserved SysML/Modelica identifier MUST be rejected
        r_res = add_part(src, part_type="Wheel", part_id="world", mount="chassis", zh_name="非法保留字轮", audit=audit)
        self.assertEqual(r_res.status, "validation_failed")
        r_res2 = add_part(src, part_type="Wheel", part_id="end", mount="chassis", zh_name="非法保留字轮", audit=audit)
        self.assertEqual(r_res2.status, "validation_failed")

        # 5. Doc with digits MUST be rejected (doc_numeric_drift guard)
        r_dig = add_part(src, part_type="Wheel", part_id="auxW", mount="chassis", zh_name="直径160mm辅助轮", audit=audit)
        self.assertEqual(r_dig.status, "validation_failed")
        self.assertTrue(any(e.get("code") == "doc_numeric_drift" for e in r_dig.errors))

    def test_locked_cascade_delete_on_m5_requires_unlock_and_cleans_locked_keys(self) -> None:
        src, audit = self._load("m5_arm_slider")
        # In m5_arm_slider, extension has locked sMin/sMax/maxForce and noseWheels is mounted on extension!
        r_casc_block = delete_part(src, "extension", cascade=False, unlock_confirmed=False, audit=audit)
        self.assertEqual(r_casc_block.status, "cascade_confirmation_required")
        self.assertEqual([d["id"] for d in r_casc_block.impact["dependent_parts"]], ["noseWheels"])

        r_lock_block = delete_part(src, "extension", cascade=True, unlock_confirmed=False, audit=audit)
        self.assertEqual(r_lock_block.status, "locked_confirmation_required")
        self.assertTrue(len(r_lock_block.locked_items) > 0)

        r_ok = delete_part(src, "extension", cascade=True, unlock_confirmed=True, audit=audit)
        self.assertEqual(r_ok.status, "ok", r_ok.errors)
        assert r_ok.sysml_text is not None and r_ok.audit is not None
        ir_after = extract_ir(parse_sysml(r_ok.sysml_text))
        rep = validate_ir(ir_after, audit=SpecAudit.from_dict(r_ok.audit), strict_doc_no_numbers=True)
        self.assertTrue(rep.ok, [e.to_dict() for e in rep.errors])
        self.assertEqual([m.id for m in ir_after.mechanisms], ["arm"])
        self.assertEqual(sorted(w.id for w in ir_after.wheels), ["frontMain", "rearMain"])

    def test_connection_rewire_cycle_rejection_and_floating_delete_rollback(self) -> None:
        src, audit = self._load("m5_arm_slider")

        # 1. Deleting a load-bearing connection leaves floating part -> atomic rollback (validation_failed)
        r_del_c = delete_connection(src, "J6", audit=audit)
        self.assertEqual(r_del_c.status, "validation_failed")
        self.assertTrue(any(e.get("code") == "missing_connection" for e in r_del_c.errors))

        # 2. Rewiring arm to mount onto extension creates cycle arm <-> extension -> atomic rollback!
        r_cyc = add_connection(
            src,
            joint_type="RevoluteJoint",
            source_part="extension",
            source_port="tip",
            target_part="arm",
            target_port="base",
            replace_existing=True,
            audit=audit,
        )
        self.assertEqual(r_cyc.status, "validation_failed")
        self.assertTrue(any(e.get("code") == "mechanism_cycle" for e in r_cyc.errors))

        # 3. Valid rewire: move noseWheels from extension.tip directly onto arm.tip
        r_rewire = add_connection(
            src,
            joint_type="RevoluteJoint",
            source_part="arm",
            source_port="tip",
            target_part="noseWheels",
            target_port="hub",
            replace_existing=True,
            audit=audit,
        )
        self.assertEqual(r_rewire.status, "ok", r_rewire.errors)
        assert r_rewire.sysml_text is not None and r_rewire.audit is not None
        ir_rw = extract_ir(parse_sysml(r_rewire.sysml_text))
        nw = next(w for w in ir_rw.wheels if w.id == "noseWheels")
        self.assertEqual(nw.mount, "arm")
        rep_rw = validate_ir(ir_rw, audit=SpecAudit.from_dict(r_rewire.audit))
        self.assertTrue(rep_rw.ok, [e.to_dict() for e in rep_rw.errors])

    def test_port_and_requirement_add_delete_and_project_atomic_rollback(self) -> None:
        src, audit = self._load("four_wheel")

        # Port add & delete (unused) + reject deleting in-use port
        r_padd = add_chassis_port(src, "spareSensorMount", audit=audit)
        self.assertEqual(r_padd.status, "ok", r_padd.errors)
        assert r_padd.sysml_text is not None
        self.assertIn("port spareSensorMount : MountPort;", r_padd.sysml_text)

        r_pdel_busy = delete_chassis_port(r_padd.sysml_text, "frontPairMount", audit=audit)
        self.assertEqual(r_pdel_busy.status, "illegal_configuration")

        r_pdel_ok = delete_chassis_port(r_padd.sysml_text, "spareSensorMount", audit=audit)
        self.assertEqual(r_pdel_ok.status, "ok", r_pdel_ok.errors)
        assert r_pdel_ok.sysml_text is not None
        self.assertNotIn("spareSensorMount", r_pdel_ok.sysml_text)

        # Requirement add (auto_verifiable=True & False) and clean delete without dangling satisfy/verify
        r_req_add = add_requirement(
            src,
            def_name="PortableWeightLimit",
            short_name="R_PORTABLE",
            doc="整车具备单人手提搬运便携性",
            auto_verifiable=False,
            audit=audit,
        )
        self.assertEqual(r_req_add.status, "ok", r_req_add.errors)
        assert r_req_add.sysml_text is not None
        ir_req = extract_ir(parse_sysml(r_req_add.sysml_text))
        self.assertTrue(any(r.short_name == "R_PORTABLE" and not r.auto_verifiable for r in ir_req.requirements))

        r_req_del = delete_requirement(r_req_add.sysml_text, "R_PORTABLE", audit=r_req_add.audit)
        self.assertEqual(r_req_del.status, "ok", r_req_del.errors)
        assert r_req_del.sysml_text is not None
        self.assertNotIn("R_PORTABLE", r_req_del.sysml_text)
        self.assertNotIn("PortableWeightLimit", r_req_del.sysml_text)
        ir_after_req = extract_ir(parse_sysml(r_req_del.sysml_text))
        self.assertTrue(validate_ir(ir_after_req, audit=SpecAudit.from_dict(r_req_del.audit)).ok)

        # Project-level atomic rollback on failure + optimistic SHA check
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)
            shutil.copy2(GOLDEN_OUT / "four_wheel" / "model.sysml", pdir / "model.sysml")
            shutil.copy2(GOLDEN_OUT / "four_wheel" / "spec_audit.json", pdir / "spec_audit.json")
            orig_bytes = (pdir / "model.sysml").read_bytes()

            r_bad = apply_struct_op_to_project(
                pdir,
                add_part,
                part_type="Wheel",
                part_id="badWheel",
                params={"radius": -0.2},
            )
            self.assertEqual(r_bad.status, "validation_failed")
            self.assertEqual((pdir / "model.sysml").read_bytes(), orig_bytes)

            r_conflict = apply_struct_op_to_project(
                pdir,
                add_chassis_port,
                port_name="auxPort",
                expected_sysml_sha256="0" * 64,
            )
            self.assertEqual(r_conflict.status, "version_conflict")
            self.assertEqual((pdir / "model.sysml").read_bytes(), orig_bytes)

    def test_custom_non_library_element_tagged_not_in_physics_model(self) -> None:
        src_custom = """package CustomSensorModel {
    doc /* 含非库自定义元素的架构模型 */
    private import ScalarValues::*;
    package Library {
        port def MountPort;
        part def Chassis {
            attribute bodyMass : Real;
            attribute pitchInertia : Real;
            attribute initialBodyZ : Real;
            port frontMount : MountPort;
        }
        part def Wheel {
            attribute radius : Real;
            attribute wheelMass : Real = 1.0;
            attribute wheelInertia : Real = 0.5 * wheelMass * radius ** 2;
            attribute driven : Boolean = true;
            attribute torqueLimit : Real = 10.0;
            port hub : MountPort;
        }
        part def CustomLidar { attribute scanRate : Real; }
        connection def RevoluteJoint { end port parent : MountPort; end port child : MountPort; }
    }
    package Vehicle {
        private import Library::*;
        part def ClimbingVehicle {
            part <P1> chassis : Chassis {
                :>> bodyMass = 20.0;
                :>> pitchInertia = 1.5;
                :>> initialBodyZ = 0.2;
            }
            part <P2> frontWheel : Wheel {
                :>> radius = 0.15;
            }
            part <P9> lidar : CustomLidar {
                doc /* 顶置激光雷达 */
                :>> scanRate = 10.0;
            }
            connection <J1> frontAxle : RevoluteJoint connect chassis.frontMount to frontWheel.hub;
        }
    }
}
"""
        ir = extract_ir(parse_sysml(src_custom))
        self.assertEqual(ir.mode, "readonly_non_subset")
        self.assertEqual(len(ir.custom_parts), 1)
        self.assertEqual(ir.custom_parts[0].id, "lidar")
        self.assertFalse(ir.custom_parts[0].entered_physics)
        self.assertEqual(ir.custom_parts[0].note, "未进入物理模型")

        bundle = build_four_views(ir)
        self.assertIn("part:lidar", bundle.elements_index)
        el = bundle.elements_index["part:lidar"]
        self.assertTrue(any("未进入物理模型" in b["text"] for b in el["badges"]))


if __name__ == "__main__":
    unittest.main()
