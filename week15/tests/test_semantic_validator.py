"""M1a tests: semantic validator rules, R1 needs_confirmation conflicts, and non-subset readonly degradation."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import sys
import unittest

WEEK15_DIR = Path(__file__).resolve().parents[1]
if str(WEEK15_DIR) not in sys.path:
    sys.path.insert(0, str(WEEK15_DIR))

from v14_sysml import (  # noqa: E402
    ExpressionEvalError,
    build_from_design,
    extract_ir,
    parse_sysml,
    safe_eval_expr,
    validate_ir,
    warmup_parser,
)

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "golden_designs"


def setUpModule() -> None:
    warmup_parser()


class TestSemanticValidator(unittest.TestCase):
    def _load(self, slug: str) -> tuple[dict, dict]:
        d = json.loads((FIXTURES_DIR / slug / "确认设计.json").read_text(encoding="utf-8-sig"))
        m = json.loads((FIXTURES_DIR / slug / "manifest.json").read_text(encoding="utf-8-sig"))
        return d, m

    def _base_m5(self):
        d, m = self._load("m5_arm_slider")
        res = build_from_design(d, m, package_name="M5ValBase")
        self.assertEqual(res.status, "ok")
        assert res.sysml_text is not None and res.ir is not None and res.audit is not None
        return res

    def test_undefined_type_rejected(self) -> None:
        base = self._base_m5()
        assert base.sysml_text is not None
        bad_src = base.sysml_text.replace("part <P2> payload : Payload {", "part <P2> payload : NoSuchType {", 1)
        ir = extract_ir(parse_sysml(bad_src))
        rep = validate_ir(ir)
        self.assertFalse(rep.ok)
        self.assertTrue(rep.has_code("undefined_type"))

    def test_missing_port_rejected(self) -> None:
        base = self._base_m5()
        assert base.sysml_text is not None
        bad_src = base.sysml_text.replace("to frontMain.hub;", "to frontMain.noSuchPort;", 1)
        ir = extract_ir(parse_sysml(bad_src))
        rep = validate_ir(ir)
        self.assertFalse(rep.ok)
        self.assertTrue(rep.has_code("missing_port"))

    def test_disconnected_floating_part_rejected(self) -> None:
        base = self._base_m5()
        assert base.sysml_text is not None
        # Remove the connection attaching frontMain -> frontMain becomes floating/unconnected
        bad_src = base.sysml_text.replace(
            "            connection <J3> frontMainAxle : RevoluteJoint connect chassis.frontAxleMount to frontMain.hub;\n",
            "",
            1,
        )
        ir = extract_ir(parse_sysml(bad_src))
        rep = validate_ir(ir)
        self.assertFalse(rep.ok)
        self.assertTrue(rep.has_code("missing_connection"))

    def test_dangling_satisfy_and_verify_rejected(self) -> None:
        base = self._base_m5()
        assert base.sysml_text is not None
        bad_sat = base.sysml_text.replace("satisfy intrusionReq by vehicle;", "satisfy ghostReq by vehicle;", 1)
        rep1 = validate_ir(extract_ir(parse_sysml(bad_sat)))
        self.assertFalse(rep1.ok)
        self.assertTrue(rep1.has_code("missing_requirement_ref"))

        bad_ver = base.sysml_text.replace("verify energyReq;", "verify ghostVerifyReq;", 1)
        rep2 = validate_ir(extract_ir(parse_sysml(bad_ver)))
        self.assertFalse(rep2.ok)
        self.assertTrue(rep2.has_code("missing_requirement_ref"))

    def test_reserved_word_in_model_rejected(self) -> None:
        base = self._base_m5()
        ir = copy.deepcopy(base.ir)
        assert ir is not None
        ir.wheels[0].id = "world"  # Modelica reserved word
        rep = validate_ir(ir)
        self.assertFalse(rep.ok)
        self.assertTrue(rep.has_code("reserved_word"))

        ir2 = copy.deepcopy(base.ir)
        assert ir2 is not None
        ir2.chassis.ports.append("end")  # SysML reserved word
        rep2 = validate_ir(ir2)
        self.assertFalse(rep2.ok)
        self.assertTrue(rep2.has_code("reserved_word"))

    def test_missing_required_attribute_rejected(self) -> None:
        base = self._base_m5()
        assert base.sysml_text is not None
        bad_src = base.sysml_text.replace(":>> radius = 0.15 { @Locked { source = \"user\"; } }\n", "", 1)
        ir = extract_ir(parse_sysml(bad_src))
        rep = validate_ir(ir)
        self.assertFalse(rep.ok)
        self.assertTrue(rep.has_code("missing_required_attribute"))

    def test_physical_range_violations_rejected(self) -> None:
        base = self._base_m5()
        assert base.ir is not None

        # Negative radius
        ir1 = copy.deepcopy(base.ir)
        ir1.wheels[0].radius = -0.1
        self.assertTrue(validate_ir(ir1).has_code("physical_range"))

        # Passive wheel with positive torqueLimit
        ir2 = copy.deepcopy(base.ir)
        ir2.wheels[0].driven = False
        ir2.wheels[0].torque_limit = 10.0
        self.assertTrue(validate_ir(ir2).has_code("physical_range"))

        # Inverted SwingArm angle limits
        ir3 = copy.deepcopy(base.ir)
        arm = next(m for m in ir3.mechanisms if m.kind == "SwingArm")
        arm.phi_min_deg = 40.0
        arm.phi_max_deg = 20.0
        self.assertTrue(validate_ir(ir3).has_code("physical_range"))

        # Inverted Slider stroke limits
        ir4 = copy.deepcopy(base.ir)
        sl = next(m for m in ir4.mechanisms if m.kind == "Slider")
        sl.s_min = 0.2
        sl.s_max = 0.1
        self.assertTrue(validate_ir(ir4).has_code("physical_range"))

        # Solver maxStep > outputInterval
        ir5 = copy.deepcopy(base.ir)
        ir5.solver.max_step = 0.05
        ir5.solver.output_interval = 0.01
        self.assertTrue(validate_ir(ir5).has_code("physical_range"))

    def test_serial_mechanism_cycle_rejected(self) -> None:
        base = self._base_m5()
        ir = copy.deepcopy(base.ir)
        assert ir is not None
        # arm -> extension and extension -> arm creates a 2-cycle
        arm = next(m for m in ir.mechanisms if m.id == "arm")
        arm.mount = "extension"
        rep = validate_ir(ir)
        self.assertFalse(rep.ok)
        self.assertTrue(rep.has_code("mechanism_cycle"))

    def test_planar_symmetry_violation_detected(self) -> None:
        d, m = self._load("asym2_planar")
        res = build_from_design(d, m, package_name="Asym2SymCheck")
        self.assertEqual(res.status, "ok")
        ir = copy.deepcopy(res.ir)
        assert ir is not None
        front = next(w for w in ir.wheels if w.id == "frontMain")
        front.radius = 0.15  # breaks front/rear main radius symmetry!
        rep = validate_ir(ir)
        self.assertFalse(rep.ok)
        self.assertTrue(rep.has_code("planar_symmetry_violation"))

    def test_doc_numeric_drift_warning_and_strict_error(self) -> None:
        base = self._base_m5()
        assert base.sysml_text is not None
        drifted = base.sysml_text.replace("doc /* 前主轮组 */", "doc /* 前主轮组 外径300mm */", 1)
        ir = extract_ir(parse_sysml(drifted))
        rep_warn = validate_ir(ir, strict_doc_no_numbers=False)
        self.assertTrue(rep_warn.ok)
        self.assertTrue(rep_warn.has_code("doc_numeric_drift"))

        rep_strict = validate_ir(ir, strict_doc_no_numbers=True)
        self.assertFalse(rep_strict.ok)
        self.assertTrue(rep_strict.has_code("doc_numeric_drift"))

    def test_orphan_audit_short_name_and_locked_key_rejected(self) -> None:
        base = self._base_m5()
        assert base.ir is not None and base.audit is not None
        audit = copy.deepcopy(base.audit)
        audit.part_audit["P99"] = {"id": "ghost"}
        audit.locked_keys["ghostWheel.radius"] = {"source": "user", "state": "用户锁定"}
        rep = validate_ir(base.ir, audit=audit)
        self.assertFalse(rep.ok)
        self.assertTrue(rep.has_code("orphan_audit_short_name"))
        self.assertTrue(rep.has_code("orphan_locked_key"))

    def test_audit_numeric_duplication_rejected(self) -> None:
        base = self._base_m5()
        assert base.ir is not None and base.audit is not None
        audit = copy.deepcopy(base.audit)
        audit.part_audit["P1"]["leaked_mass"] = 28.0
        rep = validate_ir(base.ir, audit=audit)
        self.assertFalse(rep.ok)
        self.assertTrue(rep.has_code("audit_numeric_duplication"))

    def test_r1_equivalence_conflicts_trigger_needs_confirmation(self) -> None:
        d, m = self._load("four_wheel")

        # Conflict A: Signal 1 groups [P3, P5] and [P4, P6] contradicting dx Signal 2 ([P3, P4] and [P5, P6])
        d_conflict = copy.deepcopy(d)
        for expr in d_conflict["设计版本"]["整车候选"]["整车设计"]["仿真表达"]:
            if expr.get("对象") == ["P3", "P4"]:
                expr["对象"] = ["P3", "P5"]
            elif expr.get("对象") == ["P5", "P6"]:
                expr["对象"] = ["P4", "P6"]
        res_a = build_from_design(d_conflict, m)
        self.assertEqual(res_a.status, "needs_confirmation")
        self.assertTrue(any("双信号冲突" in r for r in res_a.confirmation_reasons))

        # Conflict B: Remove Signal 1 grouping entries entirely (missing corroboration for many-to-one merge)
        d_missing_s1 = copy.deepcopy(d)
        d_missing_s1["设计版本"]["整车候选"]["整车设计"]["仿真表达"] = [
            expr for expr in d_missing_s1["设计版本"]["整车候选"]["整车设计"]["仿真表达"]
            if expr.get("对象") not in (["P3", "P4"], ["P5", "P6"])
        ]
        res_b = build_from_design(d_missing_s1, m)
        self.assertEqual(res_b.status, "needs_confirmation")
        self.assertTrue(any("缺少信号1佐证" in r for r in res_b.confirmation_reasons))

        # Conflict C: Remove parseable x coordinate from P3 安装位置 (non-unique Signal 2)
        d_ambig_s2 = copy.deepcopy(d)
        for p in d_ambig_s2["设计版本"]["整车候选"]["整车设计"]["部件"]:
            if p["编号"] == "P3":
                p["安装位置"] = "前轴左侧（未标坐标）"
        res_c = build_from_design(d_ambig_s2, m)
        self.assertEqual(res_c.status, "needs_confirmation")
        self.assertTrue(any("信号2不足" in r for r in res_c.confirmation_reasons))

    def test_non_subset_degrades_to_readonly_non_subset(self) -> None:
        # Case 1: state machine construct
        src_state = """package NonSubsetState {
    doc /* 非子集状态机测试 */
    private import ScalarValues::*;
    package Library {
        part def Chassis { attribute bodyMass : Real; attribute pitchInertia : Real; attribute initialBodyZ : Real; }
    }
    package Vehicle {
        private import Library::*;
        part def ClimbingVehicle {
            part <P1> chassis : Chassis {
                :>> bodyMass = 20.0;
                :>> pitchInertia = 1.0;
                :>> initialBodyZ = 0.2;
            }
            state def DriveMode {
                state idle;
                state climbing;
            }
        }
    }
}
"""
        ir1 = extract_ir(parse_sysml(src_state))
        self.assertEqual(ir1.mode, "readonly_non_subset")
        self.assertTrue(any("StateDefinitionContext" in r for r in ir1.non_subset_reasons))

        # Case 2: defined custom non-library part type
        src_custom = """package NonSubsetCustomPart {
    doc /* 非标准库自定义部件测试 */
    private import ScalarValues::*;
    package Library {
        part def Chassis { attribute bodyMass : Real; attribute pitchInertia : Real; attribute initialBodyZ : Real; }
        part def CustomLidar { attribute scanRate : Real; }
    }
    package Vehicle {
        private import Library::*;
        part def ClimbingVehicle {
            part <P1> chassis : Chassis {
                :>> bodyMass = 20.0;
                :>> pitchInertia = 1.0;
                :>> initialBodyZ = 0.2;
            }
            part <P9> lidar : CustomLidar {
                :>> scanRate = 10.0;
            }
        }
    }
}
"""
        ir2 = extract_ir(parse_sysml(src_custom))
        self.assertEqual(ir2.mode, "readonly_non_subset")
        self.assertTrue(any("CustomLidar" in r for r in ir2.non_subset_reasons))

    def test_safe_eval_expr_blocks_unsafe_and_divzero(self) -> None:
        self.assertAlmostEqual(safe_eval_expr("0.5 * wheelMass * radius ** 2", {"wheelMass": 2.0, "radius": 0.15}), 0.0225)
        self.assertAlmostEqual(safe_eval_expr("0.5 * wheelMass * radius ^ 2", {"wheelMass": 2.0, "radius": 0.15}), 0.0225)
        with self.assertRaises(ExpressionEvalError):
            safe_eval_expr("__import__('os').system('dir')", {})
        with self.assertRaises(ExpressionEvalError):
            safe_eval_expr("1.0 / 0.0", {})
        with self.assertRaises(ExpressionEvalError):
            safe_eval_expr("unknownVar + 1.0", {})


if __name__ == "__main__":
    unittest.main()
