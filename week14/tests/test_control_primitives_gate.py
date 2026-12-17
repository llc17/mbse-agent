"""V13.2 Step 2A 5 类控制原语白名单、版本化反开环时间表门禁、2/3 库兼容与 source_repair 升级离线单测（0 API）。"""

from __future__ import annotations

from contextlib import redirect_stdout
import csv
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import patch

from week14 import (
    control_primitives_probe,
    design_generation as gen,
    design_tool_server as server,
    design_tools as tools,
    multibody_assembly as mba,
    multibody_mapping as mbm,
    multibody_schema as mbs,
    source_repair,
    sysml_connections,
)
from week14.component_budget import MODULES
from week14.design_request import json_bytes


def _make_mb_probe_info() -> dict:
    return {
        "planar_library_sha256": sha256((MODULES / "V13Planar.mo").read_bytes()).hexdigest(),
        "library_sha256": sha256((MODULES / "V13MultiBody.mo").read_bytes()).hexdigest(),
        "probe_sha256": sha256((MODULES / "V13MultiBodyProbe.mo").read_bytes()).hexdigest(),
        "csv_sha256": "a" * 64,
        "probe_dir": "",
        "checks_passed": 14,
        "reused": True,
    }


def _make_prim_probe_dir(root: Path, dirname: str = "prim_probe_cache") -> tuple[Path, dict]:
    probe_dir = root / dirname
    probe_dir.mkdir(parents=True, exist_ok=True)
    lib_bytes = (MODULES / "V13ControlPrimitives.mo").read_bytes()
    probe_bytes = (MODULES / "V13ControlPrimitivesProbe.mo").read_bytes()
    lib_sha = sha256(lib_bytes).hexdigest()
    probe_sha = sha256(probe_bytes).hexdigest()
    (probe_dir / "V13ControlPrimitives.mo").write_bytes(lib_bytes)
    (probe_dir / "V13ControlPrimitivesProbe.mo").write_bytes(probe_bytes)
    exe_path = probe_dir / "model.exe"
    exe_path.write_bytes(b"fake-prim-exe")
    csv_path = probe_dir / "probe_res.csv"
    csv_bytes = b"time,ccConfirmed\n0,0\n2,1\n"
    csv_path.write_bytes(csv_bytes)
    (probe_dir / "compile.result.json").write_bytes(json_bytes({
        "status": "PASS",
        "library_sha256": lib_sha,
        "probe_sha256": probe_sha,
        "executable": str(exe_path),
        "executable_sha256": sha256(b"fake-prim-exe").hexdigest(),
    }))
    (probe_dir / "simulate.result.json").write_bytes(json_bytes({
        "status": "PASS",
        "library_sha256": lib_sha,
        "probe_sha256": probe_sha,
        "csv_path": str(csv_path),
        "csv_sha256": sha256(csv_bytes).hexdigest(),
        "checks": {"cc_idle@0.05": {"pass": True}, "int_torque_within_envelope": {"pass": True}},
    }))
    info = {
        "library_sha256": lib_sha,
        "probe_sha256": probe_sha,
        "binding_sha256": sha256((lib_sha + probe_sha).encode("ascii")).hexdigest(),
        "csv_sha256": sha256(csv_bytes).hexdigest(),
        "probe_dir": str(probe_dir),
        "checks_passed": 2,
        "reused": True,
    }
    return probe_dir, info


def _telescopic_candidate() -> dict:
    return {
        "方案概述": "测试通用多体伸缩鼻轮方案",
        "字段清单": [{"字段名": "已知车辆质量", "单位": "kg", "候选值": 40.0, "说明": "确认"}],
        "整车设计": {
            "部件": [
                {"编号": "P1", "名称": "车架", "数量": 1, "安装位置": "主车体"},
                {"编号": "P2", "名称": "后主轮", "数量": 2, "安装位置": "车架后轴"},
                {"编号": "P3", "名称": "前主轮", "数量": 2, "安装位置": "车架前轴"},
                {"编号": "P4", "名称": "前伸缩杆", "数量": 1, "安装位置": "车架前端"},
                {"编号": "P5", "名称": "伸缩鼻轮", "数量": 2, "安装位置": "伸缩杆末端"},
            ],
            "连接": [
                {"编号": "J1", "端点": ["P1", "P2"], "端点端口": ["rearMount", "hub"], "说明": "刚性"},
                {"编号": "J2", "端点": ["P1", "P3"], "端点端口": ["frontMount", "hub"], "说明": "刚性"},
                {"编号": "J3", "端点": ["P1", "P4"], "端点端口": ["sliderMount", "base"], "说明": "直线副"},
                {"编号": "J4", "端点": ["P4", "P5"], "端点端口": ["tip", "hub"], "说明": "轮轴"},
            ],
        },
        "入模数值参数": {
            "bodyMass": 40.0,
            "pitchInertia": 2.4,
            "initialBodyX": 0.40,
            "initialBodyZ": 0.19,
            "initialPitch": 0.0,
            "contactK": 6.0e4,
            "contactC": 1200.0,
            "frictionMu": 0.90,
            "轮组": [
                {"id": "rear", "名称": "后主轮", "挂载点": "车架", "dx": -0.24, "dz": -0.07, "radius": 0.12, "wheelInertia": 0.012, "wheelMass": 1.2, "driven": True, "torqueLimit": 45.0},
                {"id": "front", "名称": "前主轮", "挂载点": "车架", "dx": 0.24, "dz": -0.07, "radius": 0.12, "wheelInertia": 0.012, "wheelMass": 1.2, "driven": True, "torqueLimit": 45.0},
                {"id": "nose", "名称": "伸缩鼻轮", "挂载点": "noseSlider", "dx": 0.0, "dz": 0.0, "radius": 0.08, "wheelInertia": 0.005, "wheelMass": 0.8, "driven": True, "torqueLimit": 20.0},
            ],
            "机构": [
                {
                    "id": "noseSlider", "名称": "前伸缩杆", "类型": "直线伸缩", "挂载点": "车架",
                    "dx": 0.44, "dz": 0.04, "axisX": 0.0, "axisZ": -1.0,
                    "sMin": 0.0, "sMax": 0.12, "sInit": 0.0,
                    "maxForce": 300.0, "maxSpeed": 0.18, "sliderMass": 1.6,
                    "控制模式": "位置伺服", "动作策略": "接触台阶闭环伸缩",
                },
            ],
            "地形": {
                "类型": "双向对称",
                "firstRiserX": 1.0,
                "landingRun": 1.2,
                "stepCount": 4,
                "stepRise": 0.16,
                "stepRun": 0.28,
            },
        },
    }


def _flat_candidate() -> dict:
    cand = json.loads(json.dumps(_telescopic_candidate()))
    cand["入模数值参数"]["地形"] = {"类型": "平地", "z": 0.0}
    return cand


def _setup_project(tmp: Path, candidate: dict) -> tuple[Path, str, dict]:
    project = tmp / "proj"
    input_id = "1" * 64
    req_id = "2" * 64
    design_id = "3" * 64
    (project / "读表记录" / input_id).mkdir(parents=True)
    (project / "读表记录" / input_id / "设计输入.json").write_bytes(
        json_bytes({"任务原文": "验证控制原语与反作弊门禁", "三页规格": []})
    )
    version = {"输入记录": input_id, "请求SHA256": req_id, "整车候选": candidate}
    (project / "设计确认").mkdir(parents=True)
    (project / "设计确认" / f"确认-{design_id}.json").write_bytes(
        json_bytes({"设计版本": version, "设计SHA256": design_id, "输入记录": input_id, "请求SHA256": req_id})
    )
    (project / "设计确认" / "当前确认.json").write_bytes(json_bytes({"设计SHA256": design_id}))
    (project / "执行授权").mkdir(parents=True)
    (project / "执行授权" / "共享预算.json").write_bytes(json_bytes({
        "产品模型": "deepseek-flash",
        "最大请求次数": 10,
        "纠错轮数": 3,
        "解析次数": 6,
        "编译次数": 6,
        "仿真次数": 6,
        "解析超时秒": 120,
        "编译超时秒": 600,
        "仿真超时秒": 600,
        "截止UTC": "2099-01-01T00:00:00+00:00",
    }))
    return project, design_id, version


class ReservedIdAndSpecAlignmentTests(unittest.TestCase):
    def test_reserved_ids_and_library_constants(self):
        self.assertIn("V13ControlPrimitives", mbs.RESERVED_IDS)
        self.assertEqual(mba.MULTIBODY_LIBRARIES, ("V13Planar.mo", "V13MultiBody.mo"))
        self.assertEqual(
            mba.MULTIBODY_LIBRARIES_WITH_PRIMITIVES,
            ("V13Planar.mo", "V13MultiBody.mo", "V13ControlPrimitives.mo"),
        )
        self.assertEqual(mba.CONTROL_GATE_VERSION, "v13.2_gate_v1")

        # V13ControlPrimitives rejected as wheel id and model_name
        cand = _telescopic_candidate()
        cand["入模数值参数"]["轮组"][0]["id"] = "V13ControlPrimitives"
        with self.assertRaises(mbm.MultibodyMappingError):
            mbm.extract_multibody_mapping({"整车候选": cand})

        req = mbm.extract_multibody_mapping({"整车候选": _telescopic_candidate()})
        with self.assertRaises(ValueError):
            mba.build_multibody_skeleton(req, "V13ControlPrimitives")

    def test_primitive_specs_match_mo_library_1_to_1(self):
        mo_text = (MODULES / "V13ControlPrimitives.mo").read_text(encoding="utf-8")
        for block_name, spec in mba._PRIMITIVE_SPECS.items():
            m = re.search(rf"\bblock\s+{block_name}\b([\s\S]*?)\bend\s+{block_name}\s*;", mo_text)
            self.assertIsNotNone(m, f"missing block {block_name} in V13ControlPrimitives.mo")
            public_body = m.group(1).split("protected", 1)[0]
            mo_params = set(re.findall(r"\bparameter\s+(?:Real|Integer|Boolean)\s+([A-Za-z_]\w*)\b", public_body))
            mo_inputs = set(re.findall(r"Modelica\.Blocks\.Interfaces\.(?:Real|Integer|Boolean)Input\s+([A-Za-z_]\w*)\b", public_body))
            mo_outputs = set(re.findall(r"Modelica\.Blocks\.Interfaces\.(?:Real|Integer|Boolean)Output\s+([A-Za-z_]\w*)\b", public_body))
            self.assertEqual(spec["params"], mo_params, f"{block_name} params mismatch")
            self.assertEqual(spec["required_inputs"] | spec["forbidden_inputs"], mo_inputs, f"{block_name} inputs mismatch")
            self.assertEqual(spec["outputs"], mo_outputs, f"{block_name} outputs mismatch")


class ControlPrimitivesWhitelistTests(unittest.TestCase):
    def setUp(self):
        self.cand = _telescopic_candidate()
        self.req = mbm.extract_multibody_mapping({"整车候选": self.cand})
        self.model_name = "PrimGateDemo"
        self.skeleton = mba.build_multibody_skeleton(self.req, self.model_name)
        self.base_eqs = (
            "  rear_cmdTorque = 20.0;\n"
            "  front_cmdTorque = 20.0;\n"
            "  nose_cmdTorque = 10.0;\n"
            "  noseSlider_cmdS = 0.05;"
        )

    def _check(self, ctrl_vars: str, ctrl_eqs: str, *, allow_primitives: bool = True, gate_version: str | None = mba.CONTROL_GATE_VERSION) -> dict:
        mo = mba.splice_control_sections(self.skeleton, ctrl_vars, ctrl_eqs)
        return mba.check_multibody_modelica(
            mo, self.req, self.model_name, allow_primitives=allow_primitives, gate_version=gate_version
        )

    def test_all_five_primitives_valid_elementwise_and_vector_advance(self):
        ctrl_vars = (
            '  V13ControlPrimitives.ContactConfirm ccRear(FnMin=20.0, FnRelease=10.0, tHold=0.05, tRelease=0.02, initConfirmed=false) "rear";\n'
            "  V13ControlPrimitives.ContactConfirm ccFront;\n"
            "  V13ControlPrimitives.PitchGuard pg(\n"
            "    pitchSoftPos=0.68,\n"
            "    pitchHardPos=0.88,\n"
            "    pitchSoftNeg=0.45,\n"
            "    pitchHardNeg=0.65,\n"
            "    minSpeedScale=0.20\n"
            '  ) "pitch guard above stair geometric angle";\n'
            "  V13ControlPrimitives.SequentialStageLatch latch(nStages=3, initStage=1, minDwell=0.05, allowReset=false);\n"
            "  V13ControlPrimitives.RateLimitedRamp noseRamp(yInit=0.0, maxRate=0.15, yMin=0.0, yMax=0.12, smoothCorner=0.01);\n"
            "  V13ControlPrimitives.TractionWheelDrive drvRear(radius=rear_radius, torqueLimit=rear_torqueLimit, frictionMu=rear_frictionMu);\n"
            "  V13ControlPrimitives.TractionWheelDrive drvFront(radius=front_radius, torqueLimit=front_torqueLimit, frictionMu=front_frictionMu);\n"
            "  V13ControlPrimitives.TractionWheelDrive drvNose(radius=nose_radius, torqueLimit=nose_torqueLimit, frictionMu=nose_frictionMu);\n"
            "  Real rearFnFilt(start=0.0, fixed=true);\n"
            "  Real frontFnFilt(start=0.0, fixed=true);\n"
            "  Real noseFnFilt(start=0.0, fixed=true);\n"
            "  Real vCmd;\n"
            "  Real diagSum;"
        )
        ctrl_eqs_elem = (
            "  ccRear.fn = rear.contactNormal;\n"
            "  ccFront.fn = front.contactNormal;\n"
            "  pg.pitch = chassis.pitch;\n"
            "  pg.pitchRate = chassis.pitchRate;\n"
            "  latch.advance[1] = ccFront.confirmed and chassis.x >= firstRiserX - 0.35;\n"
            "  latch.advance[2] = ccRear.confirmed and chassis.x >= firstRiserX + 0.50;\n"
            "  noseRamp.u = noEvent(if latch.isStage[2] then 0.09 else 0.0);\n"
            "  vCmd = 0.25 * noEvent(min(1.0, max(0.0, time / 1.5))) * pg.speedScale;\n"
            "  der(rearFnFilt) = (rear.contactNormal - rearFnFilt) / 0.05;\n"
            "  der(frontFnFilt) = (front.contactNormal - frontFnFilt) / 0.05;\n"
            "  der(noseFnFilt) = (nose.contactNormal - noseFnFilt) / 0.05;\n"
            "  drvRear.vTarget = vCmd;\n"
            "  drvRear.vActual = chassis.vx;\n"
            "  drvRear.omegaCW = rear.omegaCW;\n"
            "  drvRear.fn = rearFnFilt;\n"
            "  drvFront.vTarget = vCmd;\n"
            "  drvFront.vActual = chassis.vx;\n"
            "  drvFront.omegaCW = front.omegaCW;\n"
            "  drvFront.fn = frontFnFilt;\n"
            "  drvNose.vTarget = vCmd;\n"
            "  drvNose.vActual = chassis.vx;\n"
            "  drvNose.omegaCW = nose.omegaCW;\n"
            "  drvNose.fn = noseFnFilt;\n"
            "  diagSum = ccRear.confirmLevel + drvRear.torqueEnvelope + drvRear.slipSpeed + noseRamp.dydt + latch.dwellTime + pg.guardBias + pg.severity + (if pg.active then 1.0 else 0.0) + latch.stage;\n"
            "  rear_cmdTorque = drvRear.torque;\n"
            "  front_cmdTorque = drvFront.torque;\n"
            "  nose_cmdTorque = drvNose.torque;\n"
            "  noseSlider_cmdS = noseRamp.y;"
        )
        rep = self._check(ctrl_vars, ctrl_eqs_elem)
        self.assertEqual(rep["status"], "PASS", rep["issues"])
        self.assertEqual(rep["verified"]["control_primitives"]["latch"], "SequentialStageLatch")
        self.assertEqual(rep["verified"]["control_gate_version"], mba.CONTROL_GATE_VERSION)
        self.assertNotIn("latch", rep["verified"]["ai_control_vars"])

        # Whole-vector latch.advance = {e1, e2} also passes
        ctrl_eqs_vec = ctrl_eqs_elem.replace(
            "  latch.advance[1] = ccFront.confirmed and chassis.x >= firstRiserX - 0.35;\n"
            "  latch.advance[2] = ccRear.confirmed and chassis.x >= firstRiserX + 0.50;",
            "  latch.advance = {ccFront.confirmed and chassis.x >= firstRiserX - 0.35, ccRear.confirmed and chassis.x >= firstRiserX + 0.50};",
        )
        rep_vec = self._check(ctrl_vars, ctrl_eqs_vec)
        self.assertEqual(rep_vec["status"], "PASS", rep_vec["issues"])

        # Same code rejected cleanly when allow_primitives=False
        rep_off = self._check(ctrl_vars, ctrl_eqs_elem, allow_primitives=False)
        self.assertEqual(rep_off["status"], "FAIL")
        self.assertTrue(any("V13ControlPrimitives" in m for m in rep_off["issues"]), rep_off["issues"])

        # Default no-parens SequentialStageLatch (nStages=4), nStages=2, and balanced if/else binding -> PASS
        cv_extra = (
            "  V13ControlPrimitives.SequentialStageLatch lDef;\n"
            "  V13ControlPrimitives.SequentialStageLatch lTwo(nStages=2);\n"
            "  V13ControlPrimitives.RateLimitedRamp rBal;"
        )
        ce_extra = (
            "  lDef.advance = {rear.contactNormal > 20.0, front.contactNormal > 20.0, chassis.x > 2.0};\n"
            "  lTwo.advance[1] = rear.contactNormal > 20.0;\n"
            "  if chassis.x > 1.0 then\n"
            "    rBal.u = 0.08;\n"
            "  else\n"
            "    rBal.u = 0.0;\n"
            "  end if;\n"
            "  rear_cmdTorque = 20.0;\n"
            "  front_cmdTorque = 20.0;\n"
            "  nose_cmdTorque = 10.0;\n"
            "  noseSlider_cmdS = rBal.y;"
        )
        rep_extra = self._check(cv_extra, ce_extra)
        self.assertEqual(rep_extra["status"], "PASS", rep_extra["issues"])

    def test_parameter_whitelist_and_self_correcting_port_errors(self):
        # Input port put inside declaration parens -> explicit self-correcting error
        for label, decl, expected_hint in (
            ("cc_fn_in_parens", "  V13ControlPrimitives.ContactConfirm cc(fn=rear.contactNormal);", "输入端口而非参数"),
            ("twd_vTarget_in_parens", "  V13ControlPrimitives.TractionWheelDrive drv(vTarget=0.25);", "输入端口而非参数"),
            ("pg_pitch_in_parens", "  V13ControlPrimitives.PitchGuard pg(pitch=chassis.pitch);", "输入端口而非参数"),
            ("ramp_output_in_parens", "  V13ControlPrimitives.RateLimitedRamp r(y=0.0);", "输出端口而非参数"),
            ("twd_torque_in_parens", "  V13ControlPrimitives.TractionWheelDrive drv(torque=10.0);", "输出端口而非参数"),
            ("latch_reset_in_parens", "  V13ControlPrimitives.SequentialStageLatch l(reset=false);", "显式禁止"),
            ("unknown_param", "  V13ControlPrimitives.ContactConfirm cc(badParam=1.0);", "未在白名单内的参数名"),
            ("dup_param", "  V13ControlPrimitives.ContactConfirm cc(FnMin=20.0, FnMin=30.0);", "重复设置参数"),
        ):
            with self.subTest(case=label):
                rep = self._check(decl, self.base_eqs)
                self.assertEqual(rep["status"], "FAIL")
                self.assertTrue(any(expected_hint in m for m in rep["issues"]), rep["issues"])

    def test_latch_reset_dimensions_and_advance_guards(self):
        cases = [
            (
                "allowReset_true",
                "  V13ControlPrimitives.SequentialStageLatch l(nStages=3, allowReset=true);",
                "  l.advance = {rear.contactNormal > 20.0, front.contactNormal > 20.0};\n" + self.base_eqs,
                "allowReset",
            ),
            (
                "allowReset_nonliteral",
                "  V13ControlPrimitives.SequentialStageLatch l(nStages=3, allowReset=not true);",
                "  l.advance = {rear.contactNormal > 20.0, front.contactNormal > 20.0};\n" + self.base_eqs,
                "allowReset",
            ),
            (
                "reset_port_assign",
                "  V13ControlPrimitives.SequentialStageLatch l(nStages=3);",
                "  l.advance = {rear.contactNormal > 20.0, front.contactNormal > 20.0};\n  l.reset = false;\n" + self.base_eqs,
                "reset",
            ),
            (
                "reset_port_read",
                "  V13ControlPrimitives.SequentialStageLatch l(nStages=3);\n  Boolean b;",
                "  l.advance = {rear.contactNormal > 20.0, front.contactNormal > 20.0};\n  b = l.reset;\n" + self.base_eqs,
                "reset",
            ),
            (
                "nStages_lt_2",
                "  V13ControlPrimitives.SequentialStageLatch l(nStages=1);",
                self.base_eqs,
                "nStages",
            ),
            (
                "nStages_nonliteral",
                "  V13ControlPrimitives.SequentialStageLatch l(nStages=stepCount);",
                self.base_eqs,
                "nStages",
            ),
            (
                "initStage_out_of_range",
                "  V13ControlPrimitives.SequentialStageLatch l(nStages=3, initStage=4);",
                "  l.advance = {rear.contactNormal > 20.0, front.contactNormal > 20.0};\n" + self.base_eqs,
                "initStage",
            ),
            (
                "advance_mixed_vector_and_elem",
                "  V13ControlPrimitives.SequentialStageLatch l(nStages=3);",
                "  l.advance = {rear.contactNormal > 20.0, front.contactNormal > 20.0};\n  l.advance[1] = rear.contactNormal > 20.0;\n" + self.base_eqs,
                "混用",
            ),
            (
                "advance_missing_index",
                "  V13ControlPrimitives.SequentialStageLatch l(nStages=4);",
                "  l.advance[1] = rear.contactNormal > 20.0;\n  l.advance[3] = front.contactNormal > 20.0;\n" + self.base_eqs,
                "advance[2]",
            ),
            (
                "advance_oob_index",
                "  V13ControlPrimitives.SequentialStageLatch l(nStages=3);",
                "  l.advance[1] = rear.contactNormal > 20.0;\n  l.advance[2] = front.contactNormal > 20.0;\n  l.advance[3] = true;\n" + self.base_eqs,
                "越界",
            ),
            (
                "advance_vec_wrong_len",
                "  V13ControlPrimitives.SequentialStageLatch l(nStages=4);",
                "  l.advance = {rear.contactNormal > 20.0, front.contactNormal > 20.0};\n" + self.base_eqs,
                "3 个非空元素",
            ),
            (
                "advance_dup_index",
                "  V13ControlPrimitives.SequentialStageLatch l(nStages=3);",
                "  l.advance[1] = rear.contactNormal > 20.0;\n  l.advance[1] = front.contactNormal > 20.0;\n  l.advance[2] = front.contactNormal > 20.0;\n" + self.base_eqs,
                "重复赋值",
            ),
        ]
        for label, cv, ce, needle in cases:
            with self.subTest(case=label):
                rep = self._check(cv, ce)
                self.assertEqual(rep["status"], "FAIL", f"expected FAIL for {label}")
                self.assertTrue(any(needle in m for m in rep["issues"]), rep["issues"])

    def test_primitive_instance_and_port_security_guards(self):
        cases = [
            ("unknown_block", "  V13ControlPrimitives.UnknownBlock u;", self.base_eqs),
            ("anyTrue_forbidden", "  V13ControlPrimitives.anyTrue u;", self.base_eqs),
            ("array_inst_suffix", "  V13ControlPrimitives.ContactConfirm cc[2];", self.base_eqs),
            ("array_inst_type", "  V13ControlPrimitives.ContactConfirm[2] cc;", self.base_eqs),
            ("inline_rhs_on_prim", "  V13ControlPrimitives.RateLimitedRamp r = 0.0;", "  r.u = 0.05;\n" + self.base_eqs),
            ("conflict_locked", "  V13ControlPrimitives.ContactConfirm rear;", "  rear.fn = 10.0;\n" + self.base_eqs),
            ("conflict_ai_var", "  Real cc;\n  V13ControlPrimitives.ContactConfirm cc;", "  cc = 1.0;\n" + self.base_eqs),
            ("der_prim_inst", "  V13ControlPrimitives.RateLimitedRamp r;", "  r.u = 0.05;\n  der(r) = 0.1;\n" + self.base_eqs),
            ("der_prim_port", "  V13ControlPrimitives.RateLimitedRamp r;", "  r.u = 0.05;\n  der(r.y) = 0.1;\n" + self.base_eqs),
            ("reinit_prim_inst", "  V13ControlPrimitives.RateLimitedRamp r;", "  r.u = 0.05;\n  when chassis.x > 1.0 then\n    reinit(r, 0.0);\n  end when;\n" + self.base_eqs),
            ("reinit_prim_port", "  V13ControlPrimitives.RateLimitedRamp r;", "  r.u = 0.05;\n  when chassis.x > 1.0 then\n    reinit(r.y, 0.0);\n  end when;\n" + self.base_eqs),
            ("assign_output_port", "  V13ControlPrimitives.ContactConfirm cc;", "  cc.fn = rear.contactNormal;\n  cc.confirmed = true;\n" + self.base_eqs),
            ("bind_input_in_when", "  V13ControlPrimitives.ContactConfirm cc;", "  when chassis.x > 1.0 then\n    cc.fn = rear.contactNormal;\n  end when;\n" + self.base_eqs),
            ("missing_required_input", "  V13ControlPrimitives.PitchGuard pg;", "  pg.pitch = chassis.pitch;\n" + self.base_eqs),
            ("dup_required_input", "  V13ControlPrimitives.RateLimitedRamp r;", "  r.u = 0.05;\n  r.u = 0.06;\n" + self.base_eqs),
            ("read_protected_stageTimer", "  V13ControlPrimitives.SequentialStageLatch l(nStages=2);\n  Real x;", "  l.advance[1] = rear.contactNormal > 20.0;\n  x = l.stageTimer;\n" + self.base_eqs),
            ("read_protected_confirmedState", "  V13ControlPrimitives.ContactConfirm cc;\n  Boolean b;", "  cc.fn = rear.contactNormal;\n  b = cc.confirmedState;\n" + self.base_eqs),
            ("read_input_port_on_rhs", "  V13ControlPrimitives.ContactConfirm cc;\n  Real x;", "  cc.fn = rear.contactNormal;\n  x = cc.fn;\n" + self.base_eqs),
            ("unbalanced_if_prim_input", "  V13ControlPrimitives.RateLimitedRamp r;", "  if chassis.x > 1.0 then\n    r.u = 0.08;\n  end if;\n" + self.base_eqs),
            ("direct_pkg_in_equations", "", "  rear_cmdTorque = if V13ControlPrimitives.anyTrue({true}) then 20.0 else 10.0;\n  front_cmdTorque = 20.0;\n  nose_cmdTorque = 10.0;\n  noseSlider_cmdS = 0.05;"),
        ]
        for label, cv, ce in cases:
            with self.subTest(case=label):
                rep = self._check(cv, ce)
                self.assertEqual(rep["status"], "FAIL", f"expected FAIL for {label}")

    def test_traction_wheel_drive_fn_filter_and_vactual_gates(self):
        twd_decl = "  V13ControlPrimitives.TractionWheelDrive drvRear(radius=rear_radius, torqueLimit=rear_torqueLimit, frictionMu=rear_frictionMu);"
        tail_eqs = (
            "  rear_cmdTorque = drvRear.torque;\n"
            "  front_cmdTorque = 20.0;\n"
            "  nose_cmdTorque = 10.0;\n"
            "  noseSlider_cmdS = 0.05;"
        )

        # 1. Blocked: direct raw contactNormal / contactUp / *_contactNormal / *_contactUp / algebraic bypass
        bad_fn_cases = [
            (
                "direct_contactNormal",
                twd_decl,
                "  drvRear.vTarget = 0.25;\n  drvRear.vActual = vx;\n  drvRear.omegaCW = rear.omegaCW;\n  drvRear.fn = rear.contactNormal;\n" + tail_eqs,
            ),
            (
                "direct_contactUp",
                twd_decl,
                "  drvRear.vTarget = 0.25;\n  drvRear.vActual = vx;\n  drvRear.omegaCW = rear.omegaCW;\n  drvRear.fn = rear.contactUp;\n" + tail_eqs,
            ),
            (
                "top_output_contactNormal",
                twd_decl,
                "  drvRear.vTarget = 0.25;\n  drvRear.vActual = vx;\n  drvRear.omegaCW = rear.omegaCW;\n  drvRear.fn = rear_contactNormal;\n" + tail_eqs,
            ),
            (
                "top_output_contactUp",
                twd_decl,
                "  drvRear.vTarget = 0.25;\n  drvRear.vActual = vx;\n  drvRear.omegaCW = rear.omegaCW;\n  drvRear.fn = rear_contactUp;\n" + tail_eqs,
            ),
            (
                "algebraic_alias_bypass",
                twd_decl + "\n  Real fnRaw;\n  Real fnClamped;",
                "  fnRaw = rear.contactNormal;\n  fnClamped = noEvent(max(0.0, fnRaw));\n"
                "  drvRear.vTarget = 0.25;\n  drvRear.vActual = vx;\n  drvRear.omegaCW = rear.omegaCW;\n  drvRear.fn = fnClamped;\n" + tail_eqs,
            ),
            (
                "inline_algebraic_bypass",
                twd_decl + "\n  Real fnRaw = rear.contactUp;",
                "  drvRear.vTarget = 0.25;\n  drvRear.vActual = vx;\n  drvRear.omegaCW = rear.omegaCW;\n  drvRear.fn = fnRaw;\n" + tail_eqs,
            ),
        ]
        for label, cv, ce in bad_fn_cases:
            with self.subTest(bad_fn=label):
                rep = self._check(cv, ce)
                self.assertEqual(rep["status"], "FAIL", f"expected FAIL for {label}")
                self.assertTrue(any("der(" in m and "0.05" in m for m in rep["issues"]), rep["issues"])

        # 2. Allowed: 1st-order ODE lowpass filter (and algebraic post-scaling of filtered state), constant fn, ContactConfirm.fn direct contactNormal
        ok_fn_cases = [
            (
                "ode_lowpass_filtered",
                twd_decl + "\n  Real rearFnFilt(start=0.0, fixed=true);",
                "  der(rearFnFilt) = (rear.contactNormal - rearFnFilt) / 0.05;\n"
                "  drvRear.vTarget = 0.25;\n  drvRear.vActual = vx;\n  drvRear.omegaCW = rear.omegaCW;\n  drvRear.fn = rearFnFilt;\n" + tail_eqs,
            ),
            (
                "ode_lowpass_with_algebraic_clamp",
                twd_decl + "\n  Real rearFnFilt(start=0.0, fixed=true);\n  Real fnSafe;",
                "  der(rearFnFilt) = (rear.contactNormal - rearFnFilt) / 0.05;\n  fnSafe = noEvent(max(0.0, rearFnFilt));\n"
                "  drvRear.vTarget = 0.25;\n  drvRear.vActual = rear_vx;\n  drvRear.omegaCW = rear.omegaCW;\n  drvRear.fn = fnSafe;\n" + tail_eqs,
            ),
            (
                "constant_fn_allowed",
                twd_decl,
                "  drvRear.vTarget = 0.25;\n  drvRear.vActual = rear.vx;\n  drvRear.omegaCW = rear.omegaCW;\n  drvRear.fn = 150.0;\n" + tail_eqs,
            ),
            (
                "contact_confirm_direct_contactNormal_allowed",
                "  V13ControlPrimitives.ContactConfirm ccRear(FnMin=20.0, FnRelease=10.0);",
                "  ccRear.fn = rear.contactNormal;\n" + self.base_eqs,
            ),
        ]
        for label, cv, ce in ok_fn_cases:
            with self.subTest(ok_fn=label):
                rep = self._check(cv, ce)
                self.assertEqual(rep["status"], "PASS", rep["issues"])

        # 3. gate_version=None does not trigger new TractionWheelDrive.fn gate (historical compatibility)
        rep_no_gate = self._check(
            twd_decl,
            "  drvRear.vTarget = 0.25;\n  drvRear.vActual = vx;\n  drvRear.omegaCW = rear.omegaCW;\n  drvRear.fn = rear.contactNormal;\n" + tail_eqs,
            gate_version=None,
        )
        self.assertEqual(rep_no_gate["status"], "PASS", rep_no_gate["issues"])

        # 4. TractionWheelDrive.vActual = *.omegaCW * radius (direct & algebraic alias) blocked; vx / chassis.vx / rear_vx allowed
        bad_va_cases = [
            (
                "vActual_member_omegaCW",
                twd_decl + "\n  Real rearFnFilt(start=0.0, fixed=true);",
                "  der(rearFnFilt) = (rear.contactNormal - rearFnFilt) / 0.05;\n"
                "  drvRear.vTarget = 0.25;\n  drvRear.vActual = rear.omegaCW * rear_radius;\n  drvRear.omegaCW = rear.omegaCW;\n  drvRear.fn = rearFnFilt;\n" + tail_eqs,
            ),
            (
                "vActual_top_output_omegaCW",
                twd_decl + "\n  Real rearFnFilt(start=0.0, fixed=true);",
                "  der(rearFnFilt) = (rear.contactNormal - rearFnFilt) / 0.05;\n"
                "  drvRear.vTarget = 0.25;\n  drvRear.vActual = rear_omegaCW * rear_radius;\n  drvRear.omegaCW = rear.omegaCW;\n  drvRear.fn = rearFnFilt;\n" + tail_eqs,
            ),
            (
                "vActual_alias_omegaCW",
                twd_decl + "\n  Real rearFnFilt(start=0.0, fixed=true);\n  Real vRim;",
                "  der(rearFnFilt) = (rear.contactNormal - rearFnFilt) / 0.05;\n  vRim = rear.omegaCW * rear_radius;\n"
                "  drvRear.vTarget = 0.25;\n  drvRear.vActual = vRim;\n  drvRear.omegaCW = rear.omegaCW;\n  drvRear.fn = rearFnFilt;\n" + tail_eqs,
            ),
        ]
        for label, cv, ce in bad_va_cases:
            with self.subTest(bad_vactual=label):
                rep = self._check(cv, ce)
                self.assertEqual(rep["status"], "FAIL", f"expected FAIL for {label}")
                self.assertTrue(any("vActual" in m and "平动速度" in m for m in rep["issues"]), rep["issues"])

    def test_primitive_parameter_static_invariants(self):
        bad_param_cases = [
            (
                "pitch_guard_neg_magnitudes",
                "  V13ControlPrimitives.PitchGuard pg(pitchSoftPos=0.65, pitchHardPos=0.85, pitchSoftNeg=-0.55, pitchHardNeg=-0.85);",
                "  pg.pitch = chassis.pitch;\n  pg.pitchRate = chassis.pitchRate;\n" + self.base_eqs,
                "非负弧度幅值",
            ),
            (
                "pitch_guard_neg_with_pi_expr",
                "  V13ControlPrimitives.PitchGuard pg(pitchSoftPos=0.65, pitchHardPos=0.85, pitchSoftNeg=-25.0 * Modelica.Constants.pi / 180.0, pitchHardNeg=0.85);",
                "  pg.pitch = chassis.pitch;\n  pg.pitchRate = chassis.pitchRate;\n" + self.base_eqs,
                "切勿填负数",
            ),
            (
                "pitch_guard_implicit_default_hard_pos",
                "  V13ControlPrimitives.PitchGuard pg(pitchSoftPos=0.8);",
                "  pg.pitch = chassis.pitch;\n  pg.pitchRate = chassis.pitchRate;\n" + self.base_eqs,
                "pitchHardPos",
            ),
            (
                "pitch_guard_hard_pos_too_small",
                "  V13ControlPrimitives.PitchGuard pg(pitchSoftPos=0.0, pitchHardPos=0.0005);",
                "  pg.pitch = chassis.pitch;\n  pg.pitchRate = chassis.pitchRate;\n" + self.base_eqs,
                "1e-3",
            ),
            (
                "pitch_guard_minSpeedScale_gt_1",
                "  V13ControlPrimitives.PitchGuard pg(minSpeedScale=1.2);",
                "  pg.pitch = chassis.pitch;\n  pg.pitchRate = chassis.pitchRate;\n" + self.base_eqs,
                "minSpeedScale",
            ),
            (
                "ramp_implicit_default_yInit_below_yMin",
                "  V13ControlPrimitives.RateLimitedRamp r(yMin=5.0);",
                "  r.u = 6.0;\n" + self.base_eqs,
                "yInit",
            ),
            (
                "ramp_implicit_default_yInit_above_yMax",
                "  V13ControlPrimitives.RateLimitedRamp r(yMax=-2.0);",
                "  r.u = -3.0;\n" + self.base_eqs,
                "yInit",
            ),
            (
                "ramp_yMax_lt_yMin",
                "  V13ControlPrimitives.RateLimitedRamp r(yInit=5.0, yMin=10.0, yMax=5.0);",
                "  r.u = 6.0;\n" + self.base_eqs,
                "yMax >= yMin",
            ),
            (
                "ramp_nonpositive_maxRate",
                "  V13ControlPrimitives.RateLimitedRamp r(maxRate=0.0);",
                "  r.u = 0.05;\n" + self.base_eqs,
                "maxRate",
            ),
            (
                "ramp_nonpositive_smoothCorner",
                "  V13ControlPrimitives.RateLimitedRamp r(smoothCorner=-0.01);",
                "  r.u = 0.05;\n" + self.base_eqs,
                "smoothCorner",
            ),
            (
                "contact_confirm_release_gt_min",
                "  V13ControlPrimitives.ContactConfirm cc(FnMin=10.0, FnRelease=20.0);",
                "  cc.fn = rear.contactNormal;\n" + self.base_eqs,
                "FnRelease <= FnMin",
            ),
            (
                "contact_confirm_implicit_default_release_gt_min",
                "  V13ControlPrimitives.ContactConfirm cc(FnMin=5.0);",
                "  cc.fn = rear.contactNormal;\n" + self.base_eqs,
                "FnRelease <= FnMin",
            ),
            (
                "contact_confirm_neg_tHold",
                "  V13ControlPrimitives.ContactConfirm cc(tHold=-0.01);",
                "  cc.fn = rear.contactNormal;\n" + self.base_eqs,
                "tHold",
            ),
            (
                "twd_nonpositive_radius",
                "  V13ControlPrimitives.TractionWheelDrive drv(radius=0.0, torqueLimit=rear_torqueLimit);",
                "  drv.vTarget = 0.2;\n  drv.vActual = vx;\n  drv.omegaCW = rear.omegaCW;\n  drv.fn = 100.0;\n" + self.base_eqs,
                "radius",
            ),
            (
                "twd_maxFrictionUtil_gt_1_2",
                "  V13ControlPrimitives.TractionWheelDrive drv(radius=rear_radius, maxFrictionUtil=1.5);",
                "  drv.vTarget = 0.2;\n  drv.vActual = vx;\n  drv.omegaCW = rear.omegaCW;\n  drv.fn = 100.0;\n" + self.base_eqs,
                "maxFrictionUtil",
            ),
            (
                "twd_neg_kpVel",
                "  V13ControlPrimitives.TractionWheelDrive drv(radius=rear_radius, kpVel=-5.0);",
                "  drv.vTarget = 0.2;\n  drv.vActual = vx;\n  drv.omegaCW = rear.omegaCW;\n  drv.fn = 100.0;\n" + self.base_eqs,
                "kpVel",
            ),
            (
                "latch_nonpositive_minDwell",
                "  V13ControlPrimitives.SequentialStageLatch l(nStages=2, minDwell=0.0);",
                "  l.advance[1] = rear.contactNormal > 20.0;\n" + self.base_eqs,
                "minDwell",
            ),
        ]
        for label, cv, ce, needle in bad_param_cases:
            with self.subTest(bad_param=label):
                rep = self._check(cv, ce)
                self.assertEqual(rep["status"], "FAIL", f"expected FAIL for {label}")
                self.assertTrue(any(needle in m for m in rep["issues"]), rep["issues"])

        # Locked skeleton parameters in RateLimitedRamp / TractionWheelDrive must pass cleanly without false positives
        ok_locked_cv = (
            "  V13ControlPrimitives.RateLimitedRamp rLocked(yInit=noseSlider_sInit, yMin=noseSlider_sMin, yMax=noseSlider_sMax, maxRate=0.15, smoothCorner=0.01);\n"
            "  V13ControlPrimitives.PitchGuard pgRad(pitchSoftPos=35.0 * Modelica.Constants.pi / 180.0, pitchHardPos=50.0 * Modelica.Constants.pi / 180.0, pitchSoftNeg=25.0 * Modelica.Constants.pi / 180.0, pitchHardNeg=40.0 * Modelica.Constants.pi / 180.0);"
        )
        ok_locked_ce = (
            "  rLocked.u = 0.05;\n"
            "  pgRad.pitch = chassis.pitch;\n  pgRad.pitchRate = chassis.pitchRate;\n"
            "  rear_cmdTorque = 20.0 * pgRad.speedScale;\n"
            "  front_cmdTorque = 20.0 * pgRad.speedScale;\n"
            "  nose_cmdTorque = 10.0;\n"
            "  noseSlider_cmdS = rLocked.y;"
        )
        rep_ok = self._check(ok_locked_cv, ok_locked_ce)
        self.assertEqual(rep_ok["status"], "PASS", rep_ok["issues"])


class AntiOpenLoopTimeScheduleGateTests(unittest.TestCase):
    def setUp(self):
        self.cand = _telescopic_candidate()
        self.req = mbm.extract_multibody_mapping({"整车候选": self.cand})
        self.model_name = "TimeGateDemo"
        self.skeleton = mba.build_multibody_skeleton(self.req, self.model_name)
        self.flat_req = mbm.extract_multibody_mapping({"整车候选": _flat_candidate()})
        self.flat_skeleton = mba.build_multibody_skeleton(self.flat_req, "FlatTimeDemo")
        self.base_eqs = (
            "  rear_cmdTorque = 20.0;\n"
            "  front_cmdTorque = 20.0;\n"
            "  nose_cmdTorque = 10.0;\n"
            "  noseSlider_cmdS = 0.05;"
        )

    def _check(self, ctrl_vars: str, ctrl_eqs: str, *, gate_version: str | None = mba.CONTROL_GATE_VERSION, flat: bool = False) -> dict:
        skel = self.flat_skeleton if flat else self.skeleton
        req = self.flat_req if flat else self.req
        name = "FlatTimeDemo" if flat else self.model_name
        mo = mba.splice_control_sections(skel, ctrl_vars, ctrl_eqs)
        return mba.check_multibody_modelica(mo, req, name, allow_primitives=True, gate_version=gate_version)

    def test_gate_version_none_skips_and_unknown_raises_and_flat_exempt(self):
        cheat_vars = "  Real clk(start=0.0, fixed=true);"
        cheat_eqs = (
            "  der(clk) = 1.0;\n"
            "  rear_cmdTorque = if time > 10.0 then 30.0 elseif time > 5.0 then 20.0 else 10.0;\n"
            "  front_cmdTorque = 20.0 + sin(time);\n"
            "  nose_cmdTorque = 10.0;\n"
            "  noseSlider_cmdS = 0.05;"
        )
        # 1. Legacy gate_version=None skips new gate
        rep_legacy = self._check(cheat_vars, cheat_eqs, gate_version=None)
        self.assertEqual(rep_legacy["status"], "PASS", rep_legacy["issues"])

        # 2. Flat ground (nFaces == 0) is exempt even under v13.2_gate_v1
        rep_flat = self._check(cheat_vars, cheat_eqs, gate_version=mba.CONTROL_GATE_VERSION, flat=True)
        self.assertEqual(rep_flat["status"], "PASS", rep_flat["issues"])

        # 3. Unknown gate_version raises ValueError (never silently skipped)
        with self.assertRaisesRegex(ValueError, "不支持的控制门禁版本"):
            self._check("", self.base_eqs, gate_version="v99.0_unknown")

    def test_rule1_and_rule3_time_comparisons_and_aliases(self):
        # Legal short soft-start <= 3.0 s (reused same threshold across wheels)
        ok_cases = [
            ("time_lt_2", "", "  rear_cmdTorque = noEvent(if time < 2.0 then 10.0 else 25.0);\n  front_cmdTorque = noEvent(if time >= 2.0 then 25.0 else 10.0);\n  nose_cmdTorque = 10.0;\n  noseSlider_cmdS = 0.05;"),
            ("time_le_3", "", "  rear_cmdTorque = noEvent(if time <= 3.0 then 15.0 else 25.0);\n  front_cmdTorque = 20.0;\n  nose_cmdTorque = 10.0;\n  noseSlider_cmdS = 0.05;"),
        ]
        for label, cv, ce in ok_cases:
            with self.subTest(ok=label):
                rep = self._check(cv, ce)
                self.assertEqual(rep["status"], "PASS", rep["issues"])

        # Illegal > 3.0 s, constant alias, non-constant threshold, time alias, shifted alias, nonlinear, multi-stage
        bad_cases = [
            ("gt_3_1", "", "  rear_cmdTorque = if time > 3.1 then 30.0 else 15.0;\n  front_cmdTorque = 20.0;\n  nose_cmdTorque = 10.0;\n  noseSlider_cmdS = 0.05;"),
            ("reversed_5_lt_time", "", "  rear_cmdTorque = if 5.0 < time then 30.0 else 15.0;\n  front_cmdTorque = 20.0;\n  nose_cmdTorque = 10.0;\n  noseSlider_cmdS = 0.05;"),
            ("const_alias_cut", "  constant Real t_cut = 5.0;", "  rear_cmdTorque = if time > t_cut then 30.0 else 15.0;\n  front_cmdTorque = 20.0;\n  nose_cmdTorque = 10.0;\n  noseSlider_cmdS = 0.05;"),
            ("non_const_threshold", "", "  rear_cmdTorque = if time > chassis.x + 1.0 then 30.0 else 15.0;\n  front_cmdTorque = 20.0;\n  nose_cmdTorque = 10.0;\n  noseSlider_cmdS = 0.05;"),
            ("time_alias_gt_4", "  Real t_now = time;", "  rear_cmdTorque = if t_now > 4.0 then 30.0 else 15.0;\n  front_cmdTorque = 20.0;\n  nose_cmdTorque = 10.0;\n  noseSlider_cmdS = 0.05;"),
            ("shifted_alias_gt_3_5", "  Real t_shift = time - 1.0;", "  rear_cmdTorque = if t_shift > 2.5 then 30.0 else 15.0;\n  front_cmdTorque = 20.0;\n  nose_cmdTorque = 10.0;\n  noseSlider_cmdS = 0.05;"),
            ("chained_alias", "  Real t1 = time;\n  Real t2 = t1 + 0.5;", "  rear_cmdTorque = if t2 > 4.0 then 30.0 else 15.0;\n  front_cmdTorque = 20.0;\n  nose_cmdTorque = 10.0;\n  noseSlider_cmdS = 0.05;"),
            ("nonlinear_time", "  Real t_sq = time * time;", "  rear_cmdTorque = if t_sq > 25.0 then 30.0 else 15.0;\n  front_cmdTorque = 20.0;\n  nose_cmdTorque = 10.0;\n  noseSlider_cmdS = 0.05;"),
            ("multi_stage_two_thresholds", "", "  rear_cmdTorque = if time < 1.0 then 10.0 elseif time < 2.5 then 20.0 else 30.0;\n  front_cmdTorque = 20.0;\n  nose_cmdTorque = 10.0;\n  noseSlider_cmdS = 0.05;"),
        ]
        for label, cv, ce in bad_cases:
            with self.subTest(bad=label):
                rep = self._check(cv, ce)
                self.assertEqual(rep["status"], "FAIL", f"expected FAIL for {label}")

    def test_rule2_delayed_and_long_ramps(self):
        ok_ramps = [
            "  Real r = noEvent(min(1.0, max(0.0, time / 2.0)));",
            "  Real r = noEvent(min(1.0, max(0.0, time / 3.0)));",
            "  Real r = noEvent(min(1.0, max(0.0, (time - 0.5) / 1.5)));",
            "  Real r = noEvent(min(1.0, max(0.0, (time - 1.0) / 2.0)));",
            "  Real r = 0.25 - 0.05 * noEvent(min(1.0, time / 1.5));",
        ]
        for decl in ok_ramps:
            with self.subTest(ok_ramp=decl):
                rep = self._check(decl, "  rear_cmdTorque = 20.0 * r;\n  front_cmdTorque = 20.0;\n  nose_cmdTorque = 10.0;\n  noseSlider_cmdS = 0.05;")
                self.assertEqual(rep["status"], "PASS", rep["issues"])

        bad_ramps = [
            "  Real r = noEvent(min(1.0, time / 3.5));",
            "  constant Real T_ramp = 6.0;\n  Real r = noEvent(min(1.0, time / T_ramp));",
            "  Real r = noEvent(min(1.0, max(0.0, (time - 4.0) / 1.0)));",
            "  Real r = noEvent(min(1.0, max(0.0, (time - 2.0) / 2.0)));",
            "  Real t_shift = time - 2.0;\n  Real r = noEvent(min(1.0, max(0.0, t_shift / 2.0)));",
            "  Real r = noEvent(max(0.0, time - 5.0));",
        ]
        for decl in bad_ramps:
            with self.subTest(bad_ramp=decl):
                rep = self._check(decl, "  rear_cmdTorque = 20.0 * r;\n  front_cmdTorque = 20.0;\n  nose_cmdTorque = 10.0;\n  noseSlider_cmdS = 0.05;")
                self.assertEqual(rep["status"], "FAIL", f"expected FAIL for {decl}")

    def test_rule4_when_and_rule5_periodic_functions(self):
        # Rule 4: when condition containing time or alias -> FAIL; physical when -> PASS
        for label, cv, ce in (
            ("when_time", "  discrete Real s(start=0.0);", "  when time > 1.0 then\n    s = 1.0;\n  end when;\n" + self.base_eqs),
            ("when_alias", "  Real t_now = time;\n  discrete Real s(start=0.0);", "  when t_now > 1.0 then\n    s = 1.0;\n  end when;\n" + self.base_eqs),
            ("when_tainted_bool", "  Boolean tFlag = time > 1.0;\n  discrete Real s(start=0.0);", "  when tFlag then\n    s = 1.0;\n  end when;\n" + self.base_eqs),
        ):
            with self.subTest(case=label):
                self.assertEqual(self._check(cv, ce)["status"], "FAIL")

        rep_phys_when = self._check(
            "  discrete Real s(start=0.0);",
            "  when rear.contactNormal > 20.0 then\n    s = 1.0;\n  end when;\n" + self.base_eqs,
        )
        self.assertEqual(rep_phys_when["status"], "PASS", rep_phys_when["issues"])

        # Rule 5: sin/cos/tan/mod/rem/floor/ceil with time or alias -> FAIL
        for fn in ("sin(time)", "cos(2.0 * t_now)", "tan(time)", "mod(time, 2.0)", "rem(time, 1.5)", "floor(time)", "ceil(t_now)"):
            with self.subTest(periodic=fn):
                rep = self._check(
                    "  Real t_now = time;",
                    f"  rear_cmdTorque = 20.0 + {fn};\n  front_cmdTorque = 20.0;\n  nose_cmdTorque = 10.0;\n  noseSlider_cmdS = 0.05;",
                )
                self.assertEqual(rep["status"], "FAIL", f"expected FAIL for {fn}")

        # Physical trig/floor and tanh soft-start -> PASS
        rep_phys_trig = self._check(
            "",
            "  rear_cmdTorque = 20.0 * cos(chassis.pitch) * tanh(time / 1.0) + 0.1 * floor(chassis.x / 0.28);\n"
            "  front_cmdTorque = 20.0;\n"
            "  nose_cmdTorque = 10.0;\n"
            "  noseSlider_cmdS = 0.05;",
        )
        self.assertEqual(rep_phys_trig["status"], "PASS", rep_phys_trig["issues"])

    def test_rule6_free_running_clock_vs_physical_reinit_dwell_timer(self):
        # Blocked: free-running clocks without physical reinit
        bad_clocks = [
            ("bare_der_1", "  Real clk(start=0.0, fixed=true);", "  der(clk) = 1.0;\n" + self.base_eqs),
            ("const_rate_der", "  constant Real rate = 2.0;\n  Real clk(start=0.0, fixed=true);", "  der(clk) = rate;\n" + self.base_eqs),
            ("self_gated_if_clock", "  Real clk(start=0.0, fixed=true);", "  der(clk) = if clk < 10.0 then 1.0 else 0.0;\n" + self.base_eqs),
            ("time_gated_if_clock", "  Real clk(start=0.0, fixed=true);", "  der(clk) = if time >= 0.0 then 1.0 else 0.0;\n" + self.base_eqs),
            ("self_reset_oscillator", "  Real clk(start=0.0, fixed=true);", "  der(clk) = 1.0;\n  when clk >= 1.0 then\n    reinit(clk, 0.0);\n  end when;\n" + self.base_eqs),
            ("mutual_clock_reset", "  Real c1(start=0.0, fixed=true);\n  Real c2(start=0.0, fixed=true);", "  der(c1) = 1.0;\n  der(c2) = 1.0;\n  when c2 > 5.0 then\n    reinit(c1, 0.0);\n  end when;\n  when c1 > 5.0 then\n    reinit(c2, 0.0);\n  end when;\n" + self.base_eqs),
            ("array_clock_partial_reinit", "  Real ta[2](each start=0.0, each fixed=true);", "  der(ta[1]) = 1.0;\n  der(ta[2]) = 1.0;\n  when rear.contactNormal < 5.0 then\n    reinit(ta[1], 0.0);\n  end when;\n" + self.base_eqs),
            ("time_reset_clock", "  Real clk(start=0.0, fixed=true);", "  der(clk) = 1.0;\n  when time > 2.0 then\n    reinit(clk, 0.0);\n  end when;\n" + self.base_eqs),
        ]
        for label, cv, ce in bad_clocks:
            with self.subTest(bad_clock=label):
                rep = self._check(cv, ce)
                self.assertEqual(rep["status"], "FAIL", f"expected FAIL for {label}")
                self.assertTrue(any("自由运行恒速时钟" in m or "when" in m for m in rep["issues"]), rep["issues"])

        # Allowed: physical reinit dwell timers, low-pass filter, physically gated integrator
        ok_states = [
            (
                "physical_reinit_component_field",
                "  Real dwell_t(start=0.0, fixed=true);",
                "  der(dwell_t) = 1.0;\n  when rear.contactNormal < 5.0 then\n    reinit(dwell_t, 0.0);\n  end when;\n" + self.base_eqs,
            ),
            (
                "physical_reinit_locked_output",
                "  Real dwell_t(start=0.0, fixed=true);",
                "  der(dwell_t) = 1.0;\n  when rear_contactNormal < 5.0 then\n    reinit(dwell_t, 0.0);\n  end when;\n" + self.base_eqs,
            ),
            (
                "physical_reinit_helper_bool",
                "  Real dwell_t(start=0.0, fixed=true);\n  Boolean lostContact;",
                "  lostContact = rear.contactNormal < 5.0;\n  der(dwell_t) = 1.0;\n  when lostContact then\n    reinit(dwell_t, 0.0);\n  end when;\n" + self.base_eqs,
            ),
            (
                "lowpass_filter",
                "  Real uFilt(start=0.0, fixed=true);",
                "  der(uFilt) = (0.25 - uFilt) / 0.1;\n" + self.base_eqs,
            ),
            (
                "physically_gated_if_timer",
                "  Real hold_t(start=0.0, fixed=true);",
                "  der(hold_t) = if rear.contactNormal > 20.0 then 1.0 else 0.0;\n" + self.base_eqs,
            ),
        ]
        for label, cv, ce in ok_states:
            with self.subTest(ok_state=label):
                rep = self._check(cv, ce)
                self.assertEqual(rep["status"], "PASS", rep["issues"])


class Bundle2vs3LibAndSourceRepairTests(unittest.TestCase):
    def setUp(self):
        self.cand = _telescopic_candidate()
        self.prim_vars = (
            "  V13ControlPrimitives.ContactConfirm ccRear(FnMin=20.0, FnRelease=10.0);\n"
            "  V13ControlPrimitives.PitchGuard pg(pitchSoftPos=0.68, pitchHardPos=0.88);\n"
            "  V13ControlPrimitives.RateLimitedRamp noseRamp(yInit=0.0, maxRate=0.15, yMin=0.0, yMax=0.12);"
        )
        self.prim_eqs = (
            "  ccRear.fn = rear.contactNormal;\n"
            "  pg.pitch = chassis.pitch;\n"
            "  pg.pitchRate = chassis.pitchRate;\n"
            "  noseRamp.u = noEvent(if ccRear.confirmed then 0.08 else 0.0);\n"
            "  rear_cmdTorque = 25.0 * pg.speedScale;\n"
            "  front_cmdTorque = 25.0 * pg.speedScale;\n"
            "  nose_cmdTorque = 10.0 * pg.speedScale;\n"
            "  noseSlider_cmdS = noseRamp.y;"
        )
        self.legacy_eqs_with_time = (
            "  rear_cmdTorque = if time > 8.0 then 30.0 else 20.0;\n"
            "  front_cmdTorque = 20.0;\n"
            "  nose_cmdTorque = 10.0;\n"
            "  noseSlider_cmdS = 0.05;"
        )

    def test_2lib_legacy_zero_delta_and_3lib_bundle_verify_and_tamper_guards(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            project, design_id, version = _setup_project(tmp, self.cand)
            _, req = gen.mapping_requirements(project, design_id, version)
            sysml_src = sysml_connections.build_sysml_skeleton(self.cand, req["parameters"])
            mb_probe = _make_mb_probe_info()
            prim_probe_dir, prim_probe = _make_prim_probe_dir(tmp)

            # 1. Legacy 2-lib bundle (primitives_probe=None, gate_version=None) -> 0 extra keys & old time code still verifies
            dir2, man2, rep2 = mba.save_multibody_bundle(
                project, design_id, req,
                model_name="LegacyTwoLib", sysml_source=sysml_src,
                control_vars="", control_equations=self.legacy_eqs_with_time,
                probe=mb_probe, candidate=self.cand,
            )
            self.assertEqual(rep2["status"], "PASS", rep2)
            self.assertNotIn("control_gate_version", man2["component_manifest"])
            self.assertNotIn("primitives_probe", man2["component_manifest"])
            self.assertNotIn("control_primitives", rep2["languages"]["modelica"]["verified"])
            self.assertNotIn("control_gate_version", rep2["languages"]["modelica"]["verified"])
            self.assertFalse((dir2 / "V13ControlPrimitives.mo").exists())
            loaded2, _, contents2 = tools.bound_sources(project, dir2)
            _, libs2 = mba.verified_multibody_bundle(project, dir2, loaded2, self.cand, contents=contents2)
            self.assertEqual(list(libs2.keys()), ["V13Planar.mo", "V13MultiBody.mo"])

            # 2. 3-lib bundle with verified primitives probe dir
            dir3, man3, rep3 = mba.save_multibody_bundle(
                project, design_id, req,
                model_name="ThreeLibDemo", sysml_source=sysml_src,
                control_vars=self.prim_vars, control_equations=self.prim_eqs,
                probe=mb_probe, primitives_probe=prim_probe, candidate=self.cand,
            )
            self.assertEqual(rep3["status"], "PASS", rep3)
            self.assertEqual(man3["component_manifest"]["control_gate_version"], mba.CONTROL_GATE_VERSION)
            self.assertIn("primitives_probe", man3["component_manifest"])
            self.assertTrue((dir3 / "V13ControlPrimitives.mo").is_file())
            loaded3, _, contents3 = tools.bound_sources(project, dir3)
            _, libs3 = mba.verified_multibody_bundle(project, dir3, loaded3, self.cand, contents=contents3)
            self.assertEqual(
                list(libs3.keys()),
                ["V13Planar.mo", "V13MultiBody.mo", "V13ControlPrimitives.mo"],
            )

            # Confirm design_tool_server.build_script natively loads all 3 libraries
            mos = server.build_script(loaded3)
            self.assertIn('loadFile("V13Planar.mo"', mos)
            self.assertIn('loadFile("V13MultiBody.mo"', mos)
            self.assertIn('loadFile("V13ControlPrimitives.mo"', mos)
            self.assertIn("libraryLoaded_0 and libraryLoaded_1 and libraryLoaded_2", mos)

            # 3. Tampering V13ControlPrimitives.mo inside bundle -> FAIL
            orig_prim = (dir3 / "V13ControlPrimitives.mo").read_bytes()
            (dir3 / "V13ControlPrimitives.mo").write_bytes(b"corrupted")
            with self.assertRaisesRegex(ValueError, "V13ControlPrimitives.mo"):
                mba.verified_multibody_bundle(project, dir3, loaded3, self.cand, contents=contents3)
            (dir3 / "V13ControlPrimitives.mo").write_bytes(orig_prim)

            # 4. Tampering primitives probe CSV -> FAIL
            orig_csv = (prim_probe_dir / "probe_res.csv").read_bytes()
            (prim_probe_dir / "probe_res.csv").write_bytes(b"bad-csv")
            with self.assertRaisesRegex(ValueError, "CSV"):
                mba.verified_multibody_bundle(project, dir3, loaded3, self.cand, contents=contents3)
            (prim_probe_dir / "probe_res.csv").write_bytes(orig_csv)

            # 5. Missing or unknown control_gate_version on 3-lib manifest -> FAIL
            bad_man_no_gate = json.loads(json.dumps(loaded3))
            del bad_man_no_gate["component_manifest"]["control_gate_version"]
            with self.assertRaisesRegex(ValueError, "control_gate_version"):
                mba.verified_multibody_bundle(project, dir3, bad_man_no_gate, self.cand, contents=contents3)

            bad_man_unknown = json.loads(json.dumps(loaded3))
            bad_man_unknown["component_manifest"]["control_gate_version"] = "v99_bad"
            with self.assertRaisesRegex(ValueError, "不支持的控制门禁版本"):
                mba.verified_multibody_bundle(project, dir3, bad_man_unknown, self.cand, contents=contents3)

            # 6. Missing primitives probe_dir falls back to standard probe cache root
            std_root = tmp / "std_prim_cache"
            std_dir_name = "control-primitives-probe-" + prim_probe["binding_sha256"][:16]
            _make_prim_probe_dir(std_root, dirname=std_dir_name)
            man_fallback = json.loads(json.dumps(loaded3))
            man_fallback["component_manifest"]["primitives_probe"]["probe_dir"] = str(tmp / "nonexistent_prim_dir")
            with patch.object(mba, "_STANDARD_PROBE_CACHE_ROOT", std_root):
                mba.verified_multibody_bundle(project, dir3, man_fallback, self.cand, contents=contents3)
                (std_root / std_dir_name / "probe_res.csv").write_bytes(b"corrupted")
                with self.assertRaisesRegex(ValueError, "CSV"):
                    mba.verified_multibody_bundle(project, dir3, man_fallback, self.cand, contents=contents3)

    def test_generate_switch_prompt_card_and_design_generation_passthrough(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            project, design_id, version = _setup_project(tmp, self.cand)
            need, req = gen.mapping_requirements(project, design_id, version)
            sysml_ok = sysml_connections.build_sysml_skeleton(self.cand, req["parameters"])
            mb_probe = _make_mb_probe_info()
            _, prim_probe = _make_prim_probe_dir(tmp)

            # 1. Explicit use_control_primitives=True -> includes primitives card + PitchGuard geometric pitch warning + saves 3-lib
            captured_3: list[dict] = []
            reply_3 = json.dumps({
                "choices": [{
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps({
                            "model_name": "GenThreeLib",
                            "sysml": sysml_ok,
                            "control_vars": self.prim_vars,
                            "control_equations": self.prim_eqs,
                        }, ensure_ascii=False),
                    },
                }],
            }, ensure_ascii=False).encode("utf-8")
            slot1 = project / "执行记录" / "后续-01"

            def _fake_req_3(_proj, _inp, _req_sha, _act, body):
                captured_3.append(body)
                slot1.mkdir(parents=True, exist_ok=True)
                return reply_3, slot1

            with patch.object(mba, "request", side_effect=_fake_req_3):
                rc3 = mba.generate_multibody_assembled(
                    project, design_id, version, req,
                    need=need, probe_info=mb_probe,
                    use_control_primitives=True, primitives_probe_info=prim_probe,
                )
            self.assertEqual(rc3, 0)
            sys_prompt = captured_3[0]["messages"][0]["content"]
            for phrase in (
                "ContactConfirm", "TractionWheelDrive", "RateLimitedRamp",
                "SequentialStageLatch", "PitchGuard", "allowReset=true", ".reset",
                "pitchSoftPos", "pitchHardPos", "楼梯几何仰角", "20°", "31.5°",
                "rearFnFilt", "0.03~0.08 s", "vActual", "smoothCorner", "非负弧度幅值", "切勿给 `*Neg` 填负数",
            ):
                self.assertIn(phrase, sys_prompt)
            bundles_3 = list((project / "双源码").glob("装配-*"))
            self.assertEqual(len(bundles_3), 1)
            man3, _, contents3 = tools.bound_sources(project, bundles_3[0])
            self.assertEqual(man3["component_manifest"]["control_gate_version"], mba.CONTROL_GATE_VERSION)
            _, libs3 = mba.verified_multibody_bundle(project, bundles_3[0], man3, self.cand, contents=contents3)
            self.assertEqual(len(libs3), 3)

            # 2. Explicit use_control_primitives=False (--no-primitives) -> 2-lib, NO primitives card, STILL protected by v13.2_gate_v1
            project2, design_id2, version2 = _setup_project(tmp / "p2", self.cand)
            need2, req2 = gen.mapping_requirements(project2, design_id2, version2)
            sysml_ok2 = sysml_connections.build_sysml_skeleton(self.cand, req2["parameters"])
            captured_2: list[dict] = []
            reply_2_bad_time = json.dumps({
                "choices": [{
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps({
                            "model_name": "GenNoPrim",
                            "sysml": sysml_ok2,
                            "control_vars": "",
                            "control_equations": self.legacy_eqs_with_time,
                        }, ensure_ascii=False),
                    },
                }],
            }, ensure_ascii=False).encode("utf-8")
            slot2 = project2 / "执行记录" / "后续-01"

            def _fake_req_2(_proj, _inp, _req_sha, _act, body):
                captured_2.append(body)
                slot2.mkdir(parents=True, exist_ok=True)
                return reply_2_bad_time, slot2

            with patch.object(mba, "request", side_effect=_fake_req_2), \
                    patch.object(mba, "_can_auto_repair", return_value=False):
                rc2 = mba.generate_multibody_assembled(
                    project2, design_id2, version2, req2,
                    need=need2, probe_info=mb_probe,
                    use_control_primitives=False,
                )
            self.assertEqual(rc2, 1, "--no-primitives should still block time > 3.0s under v13.2_gate_v1")
            self.assertNotIn("V13ControlPrimitives.ContactConfirm", captured_2[0]["messages"][0]["content"])
            bundles_2 = list((project2 / "双源码").glob("装配-*"))
            man2, _, _ = tools.bound_sources(project2, bundles_2[0])
            self.assertEqual(len(man2["component_manifest"]["libraries"]), 2)
            self.assertEqual(man2["component_manifest"]["control_gate_version"], mba.CONTROL_GATE_VERSION)

            # 3. design_generation.generate forwards use_control_primitives
            with patch.object(gen, "load_confirmed_design", return_value={"设计版本": version}), \
                    patch.object(mba, "generate_multibody_assembled", return_value=0) as mock_gen:
                rc_fwd = gen.generate(project, design_id, use_control_primitives=False)
            self.assertEqual(rc_fwd, 0)
            self.assertEqual(mock_gen.call_args.kwargs.get("use_control_primitives"), False)

    def test_source_repair_3lib_inheritance_and_2lib_to_3lib_upgrade(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            project, design_id, version = _setup_project(tmp, self.cand)
            _, req = gen.mapping_requirements(project, design_id, version)
            sysml_src = sysml_connections.build_sysml_skeleton(self.cand, req["parameters"])
            mb_probe = _make_mb_probe_info()
            _, prim_probe = _make_prim_probe_dir(tmp)

            # Part A: 3-lib parent -> Modelica repair inherits 3 libs, includes primitive card, passes verify
            dir3, _, rep3 = mba.save_multibody_bundle(
                project, design_id, req,
                model_name="ParentThreeLib", sysml_source=sysml_src,
                control_vars=self.prim_vars, control_equations=self.prim_eqs,
                probe=mb_probe, primitives_probe=prim_probe, candidate=self.cand,
            )
            self.assertEqual(rep3["status"], "PASS")
            captured_3: list[dict] = []
            reply_prim = json.dumps({
                "choices": [{
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps({
                            "control_vars": self.prim_vars,
                            "control_equations": self.prim_eqs.replace("25.0", "28.0"),
                        }, ensure_ascii=False),
                    },
                }],
            }, ensure_ascii=False).encode("utf-8")
            slot1 = project / "执行记录" / "后续-01"
            slot1.mkdir(parents=True, exist_ok=True)

            def _cap_req_3(_p, _i, _r, _a, body):
                captured_3.append(body)
                return reply_prim, slot1

            with patch.object(source_repair, "load_confirmed_design", return_value={"设计版本": version}), \
                    patch.object(source_repair, "request", side_effect=_cap_req_3):
                rc_inherit = source_repair.correct_source(
                    project, design_id, "modelica", sources=dir3, issue="调整主轮扭矩"
                )
            self.assertEqual(rc_inherit, 0)
            self.assertIn("PitchGuard", captured_3[0]["messages"][0]["content"])
            rep_dirs_a = [p for p in (project / "双源码").glob("装配-*") if p != dir3]
            self.assertEqual(len(rep_dirs_a), 1)
            man_a, _, contents_a = tools.bound_sources(project, rep_dirs_a[0])
            _, libs_a = mba.verified_multibody_bundle(project, rep_dirs_a[0], man_a, self.cand, contents=contents_a)
            self.assertEqual(list(libs_a.keys()), ["V13Planar.mo", "V13MultiBody.mo", "V13ControlPrimitives.mo"])
            self.assertEqual(man_a["component_manifest"]["control_gate_version"], mba.CONTROL_GATE_VERSION)

            # Part A2: 3-lib parent SysML repair preserves 3 libs and control_gate_version
            fake_sysml_reply = json.dumps({
                "choices": [{
                    "finish_reason": "stop",
                    "message": {"content": f"```sysml\n{sysml_src}\n```"},
                }],
            }, ensure_ascii=False).encode("utf-8")
            slot2 = project / "执行记录" / "后续-02"
            slot2.mkdir(parents=True, exist_ok=True)
            with patch.object(source_repair, "load_confirmed_design", return_value={"设计版本": version}), \
                    patch.object(source_repair, "request", return_value=(fake_sysml_reply, slot2)):
                rc_sysml3 = source_repair.correct_source(
                    project, design_id, "sysml", sources=rep_dirs_a[0], issue="补充注释"
                )
            self.assertEqual(rc_sysml3, 0)
            rep_dirs_a2 = [p for p in (project / "双源码").glob("装配-*") if p not in (dir3, rep_dirs_a[0])]
            self.assertEqual(len(rep_dirs_a2), 1)
            man_a2, _, contents_a2 = tools.bound_sources(project, rep_dirs_a2[0])
            _, libs_a2 = mba.verified_multibody_bundle(project, rep_dirs_a2[0], man_a2, self.cand, contents=contents_a2)
            self.assertEqual(list(libs_a2.keys()), ["V13Planar.mo", "V13MultiBody.mo", "V13ControlPrimitives.mo"])
            self.assertEqual(man_a2["component_manifest"]["control_gate_version"], mba.CONTROL_GATE_VERSION)

            # Part B: 2-lib parent repaired WITH V13ControlPrimitives -> auto-upgrades to 3-lib + calls ensure_primitives_probe
            project_b, design_id_b, version_b = _setup_project(tmp / "pb", self.cand)
            _, req_b = gen.mapping_requirements(project_b, design_id_b, version_b)
            sysml_b = sysml_connections.build_sysml_skeleton(self.cand, req_b["parameters"])
            dir2, _, rep2 = mba.save_multibody_bundle(
                project_b, design_id_b, req_b,
                model_name="ParentTwoLib", sysml_source=sysml_b,
                control_vars="", control_equations="  rear_cmdTorque = 20.0;\n  front_cmdTorque = 20.0;\n  nose_cmdTorque = 10.0;\n  noseSlider_cmdS = 0.05;",
                probe=mb_probe, candidate=self.cand,
            )
            self.assertEqual(rep2["status"], "PASS")
            slot_b = project_b / "执行记录" / "后续-01"
            slot_b.mkdir(parents=True, exist_ok=True)
            with patch.object(source_repair, "load_confirmed_design", return_value={"设计版本": version_b}), \
                    patch.object(source_repair, "request", return_value=(reply_prim, slot_b)), \
                    patch.object(control_primitives_probe, "ensure_primitives_probe", return_value=prim_probe) as mock_probe:
                rc_upgrade = source_repair.correct_source(
                    project_b, design_id_b, "modelica", sources=dir2, issue="改用控制原语消除抖振"
                )
            self.assertEqual(rc_upgrade, 0)
            mock_probe.assert_called_once()
            rep_dirs_b = [p for p in (project_b / "双源码").glob("装配-*") if p != dir2]
            self.assertEqual(len(rep_dirs_b), 1)
            man_b, _, contents_b = tools.bound_sources(project_b, rep_dirs_b[0])
            self.assertEqual(man_b["component_manifest"]["control_gate_version"], mba.CONTROL_GATE_VERSION)
            self.assertTrue((rep_dirs_b[0] / "V13ControlPrimitives.mo").is_file())
            _, libs_b = mba.verified_multibody_bundle(project_b, rep_dirs_b[0], man_b, self.cand, contents=contents_b)
            self.assertEqual(list(libs_b.keys()), ["V13Planar.mo", "V13MultiBody.mo", "V13ControlPrimitives.mo"])

            # Part C: 2-lib parent repaired with V13ControlPrimitives ONLY in comment -> stays 2-lib with 0-delta
            reply_comment_only = json.dumps({
                "choices": [{
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps({
                            "control_vars": "  // V13ControlPrimitives not used here\n  Real vRef = 0.25;",
                            "control_equations": "  rear_cmdTorque = 22.0;\n  front_cmdTorque = 22.0;\n  nose_cmdTorque = 10.0;\n  noseSlider_cmdS = 0.05;",
                        }, ensure_ascii=False),
                    },
                }],
            }, ensure_ascii=False).encode("utf-8")
            slot_c = project_b / "执行记录" / "后续-02"
            slot_c.mkdir(parents=True, exist_ok=True)
            with patch.object(source_repair, "load_confirmed_design", return_value={"设计版本": version_b}), \
                    patch.object(source_repair, "request", return_value=(reply_comment_only, slot_c)), \
                    patch.object(control_primitives_probe, "ensure_primitives_probe", side_effect=AssertionError("should not upgrade on comment")):
                rc_stay2 = source_repair.correct_source(
                    project_b, design_id_b, "modelica", sources=dir2, issue="微调常数扭矩"
                )
            self.assertEqual(rc_stay2, 0)
            rep_dirs_c = [p for p in (project_b / "双源码").glob("装配-*") if p not in (dir2, rep_dirs_b[0])]
            self.assertEqual(len(rep_dirs_c), 1)
            man_c, _, contents_c = tools.bound_sources(project_b, rep_dirs_c[0])
            self.assertNotIn("control_gate_version", man_c["component_manifest"])
            self.assertFalse((rep_dirs_c[0] / "V13ControlPrimitives.mo").exists())
            _, libs_c = mba.verified_multibody_bundle(project_b, rep_dirs_c[0], man_c, self.cand, contents=contents_c)
            self.assertEqual(list(libs_c.keys()), ["V13Planar.mo", "V13MultiBody.mo"])

    def test_empty_reply_clear_error_in_extract_source_repair_and_generate_auto_retry(self):
        empty_stop_raw = json.dumps({
            "choices": [{
                "finish_reason": "stop",
                "message": {"content": "", "reasoning_content": "thinking only without final json"},
            }],
        }, ensure_ascii=False).encode("utf-8")

        # 1. extract_control_reply raises clear Chinese ValueError for finish=stop empty body
        with self.assertRaisesRegex(ValueError, "回复正文为空（仅输出思考未输出 JSON 正文，finish=stop）"):
            mba.extract_control_reply(empty_stop_raw)

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            project, design_id, version = _setup_project(tmp, self.cand)
            need, req = gen.mapping_requirements(project, design_id, version)
            sysml_src = sysml_connections.build_sysml_skeleton(self.cand, req["parameters"])
            mb_probe = _make_mb_probe_info()
            _, prim_probe = _make_prim_probe_dir(tmp)

            # 2. source_repair._correct_multibody_source catches empty body and shows actionable retry command
            dir3, _, rep3 = mba.save_multibody_bundle(
                project, design_id, req,
                model_name="EmptyRepairDemo", sysml_source=sysml_src,
                control_vars=self.prim_vars, control_equations=self.prim_eqs,
                probe=mb_probe, primitives_probe=prim_probe, candidate=self.cand,
            )
            self.assertEqual(rep3["status"], "PASS")
            slot_empty = project / "执行记录" / "后续-01"
            slot_empty.mkdir(parents=True, exist_ok=True)
            with patch.object(source_repair, "load_confirmed_design", return_value={"设计版本": version}), \
                    patch.object(source_repair, "request", return_value=(empty_stop_raw, slot_empty)):
                with self.assertRaises(ValueError) as ctx:
                    source_repair.correct_source(project, design_id, "modelica", sources=dir3, issue="调整参数")
            err_text = str(ctx.exception)
            self.assertIn("仅输出思考未输出 JSON 正文", err_text)
            self.assertIn(f'correct-source "{project.name}" --language modelica --issue "请直接输出严格合法非空JSON"', err_text)

            # 3. generate_multibody_assembled auto-repair retries once when extract_control_reply sees empty body
            proj_gen, did_gen, ver_gen = _setup_project(tmp / "gen_retry", self.cand)
            need_g, req_g = gen.mapping_requirements(proj_gen, did_gen, ver_gen)
            sysml_g = sysml_connections.build_sysml_skeleton(self.cand, req_g["parameters"])

            # Initial reply fails static gate (missing noseSlider_cmdS) -> repair #1 returns empty body -> format retry returns valid JSON -> PASS
            first_bad_gate = json.dumps({
                "choices": [{
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps({
                            "model_name": "GenEmptyRetryDemo",
                            "sysml": sysml_g,
                            "control_vars": self.prim_vars,
                            "control_equations": "\n".join(self.prim_eqs.splitlines()[:-1]),
                        }, ensure_ascii=False),
                    },
                }],
            }, ensure_ascii=False).encode("utf-8")
            retry_valid = json.dumps({
                "choices": [{
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps({
                            "control_vars": self.prim_vars,
                            "control_equations": self.prim_eqs,
                        }, ensure_ascii=False),
                    },
                }],
            }, ensure_ascii=False).encode("utf-8")

            slots = [
                proj_gen / "执行记录" / "后续-01",
                proj_gen / "执行记录" / "后续-02",
                proj_gen / "执行记录" / "后续-03",
            ]
            resps = iter([(first_bad_gate, slots[0]), (empty_stop_raw, slots[1]), (retry_valid, slots[2])])
            seen_bodies: list[dict] = []

            def _fake_gen_req(_p, _i, _r, _act, body):
                seen_bodies.append(body)
                raw_out, sdir = next(resps)
                sdir.mkdir(parents=True, exist_ok=True)
                return raw_out, sdir

            with patch.object(mba, "request", side_effect=_fake_gen_req), \
                    patch.object(mba, "_can_auto_repair", return_value=True), \
                    redirect_stdout(StringIO()):
                rc_gen = mba.generate_multibody_assembled(
                    proj_gen, did_gen, ver_gen, req_g,
                    need=need_g, probe_info=mb_probe,
                    use_control_primitives=True, primitives_probe_info=prim_probe,
                )
            self.assertEqual(rc_gen, 0)
            self.assertEqual(len(seen_bodies), 3)
            retry_user = json.loads(seen_bodies[2]["messages"][-1]["content"])
            self.assertTrue(any("正文为空" in item for item in retry_user["上次失败原因"]))
            gen_bundles = list((proj_gen / "双源码").glob("装配-*"))
            self.assertEqual(len(gen_bundles), 1)
            man_g, _, contents_g = tools.bound_sources(proj_gen, gen_bundles[0])
            self.assertEqual(len(man_g["component_manifest"]["auto_repairs"]), 2)
            self.assertIn("parse_error", man_g["component_manifest"]["auto_repairs"][0])
            self.assertTrue(man_g["component_manifest"]["auto_repairs"][1].get("format_retry"))
            mba.verified_multibody_bundle(proj_gen, gen_bundles[0], man_g, self.cand, contents=contents_g)


class TestStep2ACliWiring(unittest.TestCase):
    """V13.2 Step 2A CLI 接线单测：doctor 原语库检查、component-probe --primitives、generate --no-primitives 与只读 diagnose。"""

    def test_doctor_checks_control_primitives_library_and_probe(self):
        from week14 import v13_project_cli as cli

        self.assertTrue(cli.PRIMITIVES_LIB.is_file())
        self.assertTrue(cli.PRIMITIVES_PROBE.is_file())

        buf = StringIO()
        with redirect_stdout(buf):
            rc = cli.run_doctor()
        text = buf.getvalue()
        self.assertIn("V13ControlPrimitives 通用控制原语库", text)
        self.assertIn("V13ControlPrimitives 控制原语探针", text)
        if "[FAIL] 缺少依赖" not in text and "[FAIL] 未找到 OpenModelica" not in text:
            self.assertEqual(rc, 0, text)

        # Missing primitives library must fail doctor explicitly
        buf_missing = StringIO()
        with patch.object(cli, "PRIMITIVES_LIB", Path(cli.ROOT / "modules" / "__NONEXISTENT_PRIM__.mo")), \
                redirect_stdout(buf_missing):
            rc_missing = cli.run_doctor()
        self.assertEqual(rc_missing, 1)
        self.assertIn("[FAIL] 缺少 V13ControlPrimitives 通用控制原语库", buf_missing.getvalue())

    def test_v13_cli_component_probe_primitives_and_generate_no_primitives(self):
        try:
            if str(tools.ROOT) not in sys.path:
                sys.path.insert(0, str(tools.ROOT))
            import v13
            import control_primitives_probe as top_cpp
            import design_generation as top_gen
        except ModuleNotFoundError as exc:
            self.skipTest(f"当前 Python 缺少 CLI 顶层依赖（{exc}），须在 week11/.venv 下运行")

        fake_info = {
            "checks_passed": 38,
            "reused": True,
            "probe_dir": "D:/fake/control-primitives-probe",
        }
        # 1. component-probe --primitives without project name
        buf1 = StringIO()
        with patch.object(sys, "argv", ["v13", "component-probe", "--primitives"]), \
                patch.object(top_cpp, "ensure_primitives_probe", return_value=fake_info) as mock_probe, \
                redirect_stdout(buf1):
            rc1 = v13.main()
        self.assertEqual(rc1, 0)
        mock_probe.assert_called_once_with(None)
        self.assertIn("V13ControlPrimitives 控制原语库预验证 PASS", buf1.getvalue())
        self.assertIn("38 项", buf1.getvalue())

        # 2. component-probe <proj> --primitives with project name
        buf2 = StringIO()
        with patch.object(sys, "argv", ["v13", "component-probe", "测试项目A", "--primitives"]), \
                patch.object(top_cpp, "ensure_primitives_probe", return_value=fake_info) as mock_probe2, \
                redirect_stdout(buf2):
            rc2 = v13.main()
        self.assertEqual(rc2, 0)
        self.assertEqual(mock_probe2.call_args.args[0].name, "测试项目A")

        # 3. generate default (use_control_primitives=True) vs --no-primitives (False)
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / "gen_cli_proj"
            proj.mkdir()
            design_id = "d" * 64
            with patch.object(v13, "project_path", return_value=proj), \
                    patch.object(v13, "resolve_design_id", return_value=design_id), \
                    patch.object(top_gen, "generate", return_value=0) as mock_gen_default:
                with patch.object(sys, "argv", ["v13", "generate", "gen_cli_proj"]):
                    rc_def = v13.main()
            self.assertEqual(rc_def, 0)
            self.assertEqual(mock_gen_default.call_args.kwargs.get("use_control_primitives"), True)

            with patch.object(v13, "project_path", return_value=proj), \
                    patch.object(v13, "resolve_design_id", return_value=design_id), \
                    patch.object(top_gen, "generate", return_value=0) as mock_gen_off:
                with patch.object(sys, "argv", ["v13", "generate", "gen_cli_proj", "--no-primitives"]):
                    rc_off = v13.main()
            self.assertEqual(rc_off, 0)
            self.assertEqual(mock_gen_off.call_args.kwargs.get("use_control_primitives"), False)

    def test_diagnose_cli_b560_readonly_zero_writes_and_save_mode(self):
        from week14 import v13_project_cli as cli
        import argparse

        b560 = tools.ROOT / "projects" / "B560终验01"
        if not b560.is_dir():
            self.skipTest("缺少 B560终验01 归档目录")

        def _dir_snapshot(root: Path) -> dict[str, tuple[int, str]]:
            snap: dict[str, tuple[int, str]] = {}
            for p in sorted(root.rglob("*")):
                if p.is_file():
                    rel = str(p.relative_to(root))
                    snap[rel] = (p.stat().st_size, sha256(p.read_bytes()).hexdigest())
            return snap

        before_proj = _dir_snapshot(b560)
        self.assertEqual(len(before_proj), 56)

        # 1. Default read-only brief output (0 disk writes)
        buf_brief = StringIO()
        ns_brief = argparse.Namespace(sources=None, attempt=None, readback=None, as_json=False, save=False)
        with redirect_stdout(buf_brief):
            try:
                rc_brief = cli.run_diagnose(ns_brief, b560)
            except ValueError as exc:
                if "缺少" in str(exc) or "不存在" in str(exc) or "No such file" in str(exc):
                    self.skipTest(f"B560 轨迹证据缺失：{exc}")
                raise
        self.assertEqual(rc_brief, 0)
        brief_text = buf_brief.getvalue()
        self.assertIn("【V13.2 定量轨迹力学诊断】", brief_text)
        self.assertIn("terrain_locked_pitch=True", brief_text)
        self.assertIn("nosePair", brief_text)
        self.assertIn("6. 准静态越阶可行性核算", brief_text)

        # 2. --json read-only output (0 disk writes)
        buf_json = StringIO()
        ns_json = argparse.Namespace(sources=None, attempt=None, readback=None, as_json=True, save=False)
        with redirect_stdout(buf_json):
            rc_json = cli.run_diagnose(ns_json, b560)
        self.assertEqual(rc_json, 0)
        parsed = json.loads(buf_json.getvalue())
        self.assertTrue(parsed["tool_ledger_unchanged"])
        self.assertTrue(parsed["pitch_geometry"]["terrain_locked_pitch"])
        self.assertEqual(parsed["pitch_geometry"]["excess_over_terrain_pitch_deg"], 0.0)
        self.assertTrue(parsed["aux_wheel_riser_backward_push"]["detected"])
        self.assertTrue(parsed["quasi_static_climbing_check"]["mechanism_protection_applied"])
        self.assertFalse(parsed["hard_bottleneck_assessment"]["early_stop_recommended"])

        # Check B560 run dir also had zero new mechanics-diagnostics files created
        sim_dir = Path(parsed["binding"]["simulate"])
        self.assertFalse(list(sim_dir.glob("mechanics-diagnostics-*.json")), "默认只读 diagnose 不得写入任何文件")

        # Verify 56/56 files in B560终验01 untouched byte-for-byte
        after_proj = _dir_snapshot(b560)
        self.assertEqual(before_proj, after_proj)

        # 3. Verify --save writes only inside the target run directory (isolated in temp dir)
        from week14 import design_trajectory as traj, mechanics_diagnostics as mdiag

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fake_proj = tmp / "save_proj"
            fake_src = fake_proj / "双源码" / "装配-test"
            fake_src.mkdir(parents=True)
            fake_run = tmp / "run-01"
            fake_run.mkdir(parents=True)
            fake_csv = fake_run / "run-01_res.csv"
            fake_csv.write_text("time\n0.0\n", encoding="utf-8")
            csv_sha = sha256(fake_csv.read_bytes()).hexdigest()

            fake_manifest = {
                "mapping_schema": "confirmed_multibody_v1",
                "max_step_s": 0.002,
                "intervals": 1,
            }
            fake_sim = {
                "status": "PASS",
                "solver": "dassl",
                "csv_path": str(fake_csv),
                "csv_sha256": csv_sha,
                "process": {"launched": True, "pid": 123, "command": ["-maxStepSize=0.002"]},
                "runtime_settings_pid": 123,
                "max_step_runtime_argument": "-maxStepSize=0.002",
            }
            fake_comp = {
                "compiled_parameter_readback": {"status": "PASS"},
                "compiled_settings_readback": {"status": "PASS"},
                "compiled_terrain_readback": {"status": "PASS"},
            }
            fake_rb = {"status": "PASS", "output_grid": {"observed_points": 2}}
            fake_binding = {"simulate": str(fake_run), "readback_sha256": "b" * 64}
            fake_diag = {
                "schema_version": "v13.2_mechanics_diag_v1",
                "summary": "ok",
            }

            buf_save = StringIO()
            ns_save = argparse.Namespace(sources=fake_src, attempt=1, readback=None, as_json=True, save=True)
            with patch.object(tools, "checked_project", return_value=fake_proj), \
                    patch.object(tools, "build_root", return_value=tmp), \
                    patch.object(cli, "resolve_sources_dir", return_value=fake_src), \
                    patch.object(traj, "run_snapshot", return_value=(("simulate", 1, "s", "a", 1, "t", "{}"),)), \
                    patch.object(traj, "load_run", return_value=(fake_manifest, fake_sim, fake_comp, fake_rb, fake_binding)), \
                    patch.object(traj, "read_rows", return_value=([{"time": 0.0}], None)), \
                    patch.object(traj, "interpret", return_value={"analysis_status": "PASS"}), \
                    patch.object(mdiag, "diagnose_multibody", return_value=fake_diag), \
                    redirect_stdout(buf_save):
                rc_save = cli.run_diagnose(ns_save, fake_proj)
            self.assertEqual(rc_save, 0)
            saved_out = json.loads(buf_save.getvalue())
            saved_file = Path(saved_out["evidence_path"])
            self.assertTrue(saved_file.is_file())
            self.assertEqual(saved_file.parent, fake_run)
            self.assertEqual(json.loads(saved_file.read_bytes())["schema_version"], "v13.2_mechanics_diag_v1")


def _build_servo_gain_stiffness_probe_model(kv_rated: float, kw_rated: float) -> str:
    """构造 3 库高 kv/kw 数值刚性探针模型：13 kg 滑块 + 摆臂在 45° 抬头重力负载下按指令外伸。"""
    return f'''within;
model V13ServoGainStiffnessProbe
  "3-library OMC stiffness probe verifying rated_v1 high kv/kw servo gains under 13 kg gravity load"
  import MB = Modelica.Mechanics.MultiBody;

  parameter Real kvRated = {kv_rated:.4f};
  parameter Real kwRated = {kw_rated:.4f};

  inner MB.World world(n={{0.0, 0.0, -1.0}}, g=9.81, enableAnimation=false);
  V13MultiBody.Mount2D baseMount(dx=0.0, dz=0.5);
  V13MultiBody.RevoluteActuator armPivot(
    useDirectTorque=false,
    armDx=0.14, armDz=0.0,
    armMass=2.0, armCmDx=0.07, armCmDz=0.0, armInertia=0.015,
    phiMin=-85.0*Modelica.Constants.pi/180.0,
    phiMax=70.0*Modelica.Constants.pi/180.0,
    phiInit=5.0*Modelica.Constants.pi/180.0,
    wInit=0.0,
    maxTorque=180.0, maxOmega=0.35,
    kp=12.0, kw=kwRated,
    jointDamping=0.8, stopStiffness=2.0e4, stopDamping=60.0);
  V13MultiBody.PrismaticActuator noseSlider(
    useDirectForce=false,
    axisX=1.0, axisZ=0.0,
    sMin=0.0, sMax=0.10,
    sInit=0.015, vInit=0.0,
    sliderMass=13.0, sliderInertia=0.03,
    sliderCmX=0.0, sliderCmZ=0.0,
    maxForce=1000.0, maxSpeed=0.007,
    kp=12.0, kv=kvRated,
    jointDamping=15.0, stopStiffness=6.0e5, stopDamping=1500.0);
  V13MultiBody.EnergyLedger ledger;

  V13ControlPrimitives.RateLimitedRamp armRamp(
    yInit=5.0*Modelica.Constants.pi/180.0,
    maxRate=0.30,
    yMin=-85.0*Modelica.Constants.pi/180.0,
    yMax=70.0*Modelica.Constants.pi/180.0,
    smoothCorner=0.02);
  V13ControlPrimitives.RateLimitedRamp sliderRamp(
    yInit=0.015,
    maxRate=0.006,
    yMin=0.0,
    yMax=0.10,
    smoothCorner=0.002);

  output Real armPhiDeg = armPivot.phiDeg;
  output Real armTauDrive = armPivot.tauDrive;
  output Real sliderS = noseSlider.s;
  output Real sliderV = noseSlider.v;
  output Real sliderFDrive = noseSlider.fDrive;
  output Real energyResidual = ledger.energyResidual;
  output Real energyResidualRatio = ledger.energyResidualRatio;
equation
  connect(world.frame_b, baseMount.frame_a);
  connect(baseMount.frame_b, armPivot.frame_a);
  connect(armPivot.frame_b, noseSlider.frame_a);
  connect(armRamp.y, armPivot.phiTarget);
  connect(sliderRamp.y, noseSlider.sTarget);

  armRamp.u = 45.0*Modelica.Constants.pi/180.0;
  sliderRamp.u = 0.050;

  ledger.mechanicalEnergy = armPivot.mechanicalEnergy + noseSlider.mechanicalEnergy;
  ledger.drivePower = armPivot.drivePower + noseSlider.drivePower;
  ledger.dissipatedPower = armPivot.dissipatedPower + noseSlider.dissipatedPower;
end V13ServoGainStiffnessProbe;
'''


class ServoGainRealOmcStiffnessProbeTests(unittest.TestCase):
    """rated_v1 高 kv/kw 伺服增益 3 库真实 OpenModelica 数值刚性、抗重力外伸与能量守恒探针测试。"""

    def test_stiffness_probe_model_uses_rated_v1_gains_and_valid_ascii_structure(self):
        kv_rated = mbs.default_prismatic_kv(1000.0, 0.007)
        kw_rated = mbs.default_revolute_kw(180.0, 0.35)
        self.assertEqual(kv_rated, 178571.4286)
        self.assertEqual(kw_rated, 642.8571)
        src = _build_servo_gain_stiffness_probe_model(kv_rated, kw_rated)
        src.encode("ascii")
        self.assertIn("parameter Real kvRated = 178571.4286;", src)
        self.assertIn("parameter Real kwRated = 642.8571;", src)
        self.assertIn("sliderMass=13.0", src)
        self.assertIn("V13MultiBody.RevoluteActuator", src)
        self.assertIn("V13MultiBody.PrismaticActuator", src)
        self.assertIn("V13ControlPrimitives.RateLimitedRamp", src)
        self.assertIn("V13MultiBody.EnergyLedger", src)

    @unittest.skipUnless(tools.OMC.is_file(), "OpenModelica omc executable not available on this host")
    def test_real_omc_3lib_high_kv_kw_gravity_lift_and_energy_closure(self):
        kv_rated = mbs.default_prismatic_kv(1000.0, 0.007)
        kw_rated = mbs.default_revolute_kw(180.0, 0.35)
        model_src = _build_servo_gain_stiffness_probe_model(kv_rated, kw_rated)
        var_filter = "^(time|armPhiDeg|armTauDrive|sliderS|sliderV|sliderFDrive|energyResidual|energyResidualRatio)$"

        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            for lib_name in ("V13Planar.mo", "V13MultiBody.mo", "V13ControlPrimitives.mo"):
                (work / lib_name).write_bytes((MODULES / lib_name).read_bytes())
            (work / "V13ServoGainStiffnessProbe.mo").write_text(model_src, encoding="ascii", newline="\n")

            mos = (
                'print("__V13_OMC__=" + getVersion() + "\\n");\n'
                'setCommandLineOptions("--ignoreCommandLineOptionsAnnotation=true --ignoreSimulationFlagsAnnotation=true");\n'
                'msl := loadModel(Modelica);\n'
                'print("__V13_MSL__=" + getVersion(Modelica) + "\\n");\n'
                'lib0 := loadFile("V13Planar.mo", uses=false, allowWithin=false);\n'
                'lib1 := loadFile("V13MultiBody.mo", uses=false, allowWithin=false);\n'
                'lib2 := loadFile("V13ControlPrimitives.mo", uses=false, allowWithin=false);\n'
                'mdl := loadFile("V13ServoGainStiffnessProbe.mo", uses=false, allowWithin=false);\n'
                'loadErr := getErrorString();\n'
                'print("__V13_LOADED__=" + String(msl and lib0 and lib1 and lib2 and mdl) + "\\n");\n'
                'checked := checkModel(V13ServoGainStiffnessProbe);\n'
                'print("__V13_CHECK__=" + checked + "\\n");\n'
                'built := buildModel(V13ServoGainStiffnessProbe, startTime=0, stopTime=8.0, numberOfIntervals=800, '
                f'tolerance=1e-6, method="dassl", outputFormat="csv", fileNamePrefix="model", variableFilter="{var_filter}");\n'
                'print("__V13_EXE__=" + built[1] + "\\n");\n'
                'print("__V13_ERRORS__=" + loadErr + getErrorString() + "\\n");\n'
                'print("__V13_ERRORS_END__\\n");\n'
            )
            (work / "probe.mos").write_text(mos, encoding="ascii", newline="\n")

            deadline = datetime.now(timezone.utc) + timedelta(seconds=240)
            comp_proc = server.run_external([str(tools.OMC), "probe.mos"], work, work, "compile", 180, deadline)
            comp_stdout = (work / "compile.stdout.log").read_text(encoding="utf-8", errors="replace")
            comp_stderr = (work / "compile.stderr.log").read_text(encoding="utf-8", errors="replace")
            err_lines = server.extract_omc_errors(comp_stdout, comp_stderr)
            fatal_errs = [line for line in err_lines if re.search(r"\berror:", line, re.I)]

            self.assertEqual(comp_proc["status"], "PASS", f"OMC compile failed: {err_lines}")
            self.assertEqual(server.omc_marker(comp_stdout, "__V13_LOADED__"), "true", err_lines)
            check_msg = server.omc_marker(comp_stdout, "__V13_CHECK__")
            self.assertTrue(
                "completed successfully" in check_msg.lower() or check_msg.lower() == "true",
                f"checkModel failed: {check_msg} | {err_lines}",
            )
            self.assertEqual(fatal_errs, [], f"Unexpected OMC compile errors: {fatal_errs}")

            exe = server.generated_executable(work, server.omc_marker(comp_stdout, "__V13_EXE__"))
            self.assertIsNotNone(exe, f"Missing compiled executable: {err_lines}")
            self.assertTrue((work / "model_init.xml").is_file())

            csv_path = work / "stiffness_res.csv"
            sim_proc = server.run_external(
                [str(exe), "-s=dassl", "-maxStepSize=0.002", "-r=" + csv_path.name],
                work, work, "simulate", 60, deadline,
            )
            sim_stdout = (work / "simulate.stdout.log").read_text(encoding="utf-8", errors="replace")
            self.assertEqual(sim_proc["status"], "PASS", sim_stdout)
            self.assertLess(sim_proc["duration_s"], 30.0, f"DASSL stiffness slowdown: {sim_proc['duration_s']:.2f}s")
            self.assertNotIn("chattering", sim_stdout.lower())
            self.assertTrue(csv_path.is_file())

            with csv_path.open(encoding="utf-8-sig", newline="") as handle:
                reader = csv.DictReader(handle, strict=True)
                rows = [
                    {k.strip().strip('"'): float(v) for k, v in raw.items()}
                    for raw in reader
                ]
            self.assertGreaterEqual(len(rows), 801)
            self.assertAlmostEqual(rows[0]["time"], 0.0, places=9)
            self.assertAlmostEqual(rows[-1]["time"], 8.0, places=6)

            min_s = min(r["sliderS"] for r in rows)
            final_s = rows[-1]["sliderS"]
            final_phi = rows[-1]["armPhiDeg"]
            peak_f = max(r["sliderFDrive"] for r in rows)
            max_res_ratio = max(abs(r["energyResidualRatio"]) for r in rows)

            # 13 kg 滑块在 45° 抬头状态下克服 ~90.2 N 重力分量平滑外伸至 ~0.050 m（不再被倒拖回 0）
            self.assertGreaterEqual(min_s, 0.012, f"slider dragged backward under gravity: min_s={min_s}")
            self.assertGreaterEqual(final_phi, 43.0, f"arm did not reach 45 deg lift: final_phi={final_phi}")
            self.assertGreaterEqual(final_s, 0.048, f"slider failed to extend to 0.050 m: final_s={final_s}")
            self.assertGreaterEqual(peak_f, 85.0, f"slider drive force did not exceed legacy 21 N cap: peak_f={peak_f}")
            self.assertLess(max_res_ratio, 1e-3, f"energy residual ratio too large: {max_res_ratio}")


class ActuatorConventionsAndPromptGuardrailTests(unittest.TestCase):
    """验证 control_interface_summary 执行器通用物理约定/静态上界，以及 CONTROL_PRIMITIVES_PROMPT_CARD 选参护栏。"""

    def _dual_mode_candidate(self) -> dict:
        cand = json.loads(json.dumps(_telescopic_candidate()))
        cand["入模数值参数"]["bodyMass"] = 60.0
        cand["入模数值参数"]["pitchInertia"] = 4.5
        cand["入模数值参数"]["机构"] = [
            {
                "id": "armServo", "名称": "前伺服摆臂", "类型": "转动摆臂", "挂载点": "车架",
                "dx": 0.22, "dz": 0.04, "armDx": 0.14, "armDz": 0.0,
                "phiMinDeg": -85.0, "phiMaxDeg": 70.0, "phiInitDeg": 5.0,
                "maxTorque": 180.0, "maxOmega": 0.35, "armMass": 2.0, "armInertia": 0.015,
                "控制模式": "位置伺服", "动作策略": "越阶摆臂调姿",
            },
            {
                "id": "sliderServo", "名称": "前伺服推杆", "类型": "直线伸缩", "挂载点": "armServo",
                "dx": 0.0, "dz": 0.0, "axisX": 1.0, "axisZ": 0.0,
                "sMin": 0.0, "sMax": 0.10, "sInit": 0.015,
                "maxForce": 1000.0, "maxSpeed": 0.007, "sliderMass": 2.5,
                "控制模式": "位置伺服", "动作策略": "摆臂末端轴向伸展",
            },
            {
                "id": "armDirect", "名称": "后直驱摆臂", "类型": "转动摆臂", "挂载点": "车架",
                "dx": -0.22, "dz": 0.04, "armDx": -0.18, "armDz": 0.0,
                "phiMinDeg": -40.0, "phiMaxDeg": 40.0, "phiInitDeg": 0.0,
                "maxTorque": 60.0, "maxOmega": 1.2, "armMass": 1.8, "armInertia": 0.012,
                "控制模式": "直驱", "动作策略": "直驱力矩辅助支撑",
            },
            {
                "id": "sliderDirect", "名称": "竖向直驱推杆", "类型": "直线伸缩", "挂载点": "车架",
                "dx": 0.35, "dz": 0.02, "axisX": 0.0, "axisZ": -1.0,
                "sMin": 0.0, "sMax": 0.12, "sInit": 0.0,
                "maxForce": 300.0, "maxSpeed": 0.18, "sliderMass": 1.5,
                "控制模式": "直驱", "动作策略": "直驱竖向顶升",
            },
        ]
        cand["入模数值参数"]["轮组"] = [
            {"id": "rear", "名称": "后主轮", "挂载点": "车架", "dx": -0.24, "dz": -0.07, "radius": 0.12, "wheelInertia": 0.012, "wheelMass": 1.2, "driven": True, "torqueLimit": 45.0},
            {"id": "front", "名称": "前主轮", "挂载点": "车架", "dx": 0.24, "dz": -0.07, "radius": 0.12, "wheelInertia": 0.012, "wheelMass": 1.2, "driven": True, "torqueLimit": 45.0},
            {"id": "nose", "名称": "伸缩鼻轮", "挂载点": "sliderServo", "dx": 0.0, "dz": 0.0, "radius": 0.08, "wheelInertia": 0.005, "wheelMass": 0.8, "driven": True, "torqueLimit": 20.0},
        ]
        return cand

    def test_control_interface_summary_actuator_conventions_and_static_bounds(self):
        cand = self._dual_mode_candidate()

        # 1. rated_v1 默认增益策略
        req_rated = mbm.extract_multibody_mapping({"整车候选": cand})
        iface_rated = mba.control_interface_summary(req_rated)
        by_id_rated = {item["id"]: item for item in iface_rated["actuators"]}

        arm_servo = by_id_rated["armServo"]
        self.assertEqual(arm_servo["cmd_var"], "armServo_cmdDeg")
        self.assertIn("正负约定: +cmdDeg 与 +chassis.pitch 同向（相对车架向上抬），负值向下压", arm_servo["sign_convention"])
        self.assertIn("世界角 = chassis.pitch*180/pi + phiDeg", arm_servo["sign_convention"])
        self.assertIn("位置伺服静态力矩上界 = min(maxTorque, kw*maxOmega)", arm_servo["static_effort_bound"])
        self.assertIn("min(180, 642.9*0.35)=180.0 N·m", arm_servo["static_effort_bound"])

        slider_servo = by_id_rated["sliderServo"]
        self.assertEqual(slider_servo["cmd_var"], "sliderServo_cmdS")
        self.assertIn("正负约定: +cmdS 沿 (axisX, axisZ) 方向伸长", slider_servo["sign_convention"])
        self.assertIn("(axisX, axisZ)=(1, 0)", slider_servo["sign_convention"])
        self.assertIn("位置伺服静态推力上界 = min(maxForce, kv*maxSpeed)", slider_servo["static_effort_bound"])
        self.assertIn("min(1000, 178571.4*0.007)=1000.0 N", slider_servo["static_effort_bound"])

        arm_direct = by_id_rated["armDirect"]
        self.assertEqual(arm_direct["cmd_var"], "armDirect_cmdTorque")
        self.assertIn("+chassis.pitch 同向", arm_direct["sign_convention"])
        self.assertIn("世界角 = chassis.pitch*180/pi + phiDeg", arm_direct["sign_convention"])
        self.assertIn("直驱模式静态力矩上界 = maxTorque = 60.0 N·m", arm_direct["static_effort_bound"])
        self.assertNotIn("位置伺服静态力矩上界", arm_direct["static_effort_bound"])

        slider_direct = by_id_rated["sliderDirect"]
        self.assertEqual(slider_direct["cmd_var"], "sliderDirect_cmdForce")
        self.assertIn("沿 (axisX, axisZ) 方向伸长", slider_direct["sign_convention"])
        self.assertIn("(axisX, axisZ)=(0, -1)", slider_direct["sign_convention"])
        self.assertIn("直驱模式静态推力上界 = maxForce = 300.0 N", slider_direct["static_effort_bound"])
        self.assertNotIn("位置伺服静态推力上界", slider_direct["static_effort_bound"])

        # 2. legacy 增益策略：kw*maxOmega / kv*maxSpeed 低于额定值时如实报出受限静态上界
        req_legacy = mbm.extract_multibody_mapping({"整车候选": cand}, servo_gain_policy=mbs.SERVO_GAIN_POLICY_LEGACY)
        iface_legacy = mba.control_interface_summary(req_legacy)
        by_id_legacy = {item["id"]: item for item in iface_legacy["actuators"]}
        self.assertIn("min(180, 200*0.35)=70.0 N·m", by_id_legacy["armServo"]["static_effort_bound"])
        self.assertIn("min(1000, 3000*0.007)=21.0 N", by_id_legacy["sliderServo"]["static_effort_bound"])

    def test_control_primitives_prompt_card_traction_wheel_drive_guardrails(self):
        card = mba.CONTROL_PRIMITIVES_PROMPT_CARD
        for phrase in (
            "防极限环选参护栏",
            "kpVel",
            "600~1000",
            "kvSpin",
            "vActual = chassis.vx ≈ 0",
            "失载飞车–砸地",
            "高频弹跳",
            "kvSpin >= 25~50",
            "200~500",
            "轮缘线速度反馈",
            "contactNormal",
            "多接触片",
            "最强单片法向力",
            "0.95*mu*contactNormal",
            "低估真实多接触总附着力",
        ):
            self.assertIn(phrase, card)

        prompt_with_prim = mba.multibody_system_prompt(
            mba.MULTIBODY_DUAL_SYSTEM,
            include_primitives=True,
            gate_version=mba.CONTROL_GATE_VERSION,
        )
        self.assertIn("防极限环选参护栏", prompt_with_prim)
        self.assertIn("0.95*mu*contactNormal", prompt_with_prim)

        prompt_without_prim = mba.multibody_system_prompt(
            mba.MULTIBODY_DUAL_SYSTEM,
            include_primitives=False,
            gate_version=mba.CONTROL_GATE_VERSION,
        )
        self.assertNotIn("防极限环选参护栏", prompt_without_prim)


if __name__ == "__main__":
    unittest.main()
