"""M3 通用多体映射、锁定物理骨架、控制区段门禁、三轨分流、多体纠错与探针校验离线单测（0 API）。"""

from __future__ import annotations

import csv
from hashlib import sha256
import json
import math
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from week14 import (
    component_probe,
    design_generation as gen,
    design_tool_server as server,
    design_tools as tools,
    design_trajectory as traj,
    multibody_assembly as mba,
    multibody_mapping as mbm,
    source_repair,
    sysml_connections,
)
from week14.component_budget import MODULES
from week14.design_request import json_bytes


def _make_probe_info() -> dict:
    return {
        "planar_library_sha256": sha256((MODULES / "V13Planar.mo").read_bytes()).hexdigest(),
        "library_sha256": sha256((MODULES / "V13MultiBody.mo").read_bytes()).hexdigest(),
        "probe_sha256": sha256((MODULES / "V13MultiBodyProbe.mo").read_bytes()).hexdigest(),
        "csv_sha256": "a" * 64,
        "probe_dir": "",
        "checks_passed": 14,
        "reused": True,
    }


def _make_candidate(model_params: dict, *, parts: list[dict] | None = None, connections: list[dict] | None = None) -> dict:
    if parts is None:
        parts = [
            {"编号": "P1", "名称": "车架", "数量": 1, "安装位置": "主车体"},
            {"编号": "P2", "名称": "后主轮组", "数量": 2, "安装位置": "车架后轴"},
            {"编号": "P3", "名称": "前主轮组", "数量": 2, "安装位置": "车架前轴"},
        ]
    if connections is None:
        connections = [
            {"编号": "J1", "端点": ["P1", "P2"], "端点端口": ["rearMount", "hub"], "说明": "刚性安装"},
            {"编号": "J2", "端点": ["P1", "P3"], "端点端口": ["frontMount", "hub"], "说明": "刚性安装"},
        ]
    return {
        "方案概述": "测试通用多体方案",
        "字段清单": [
            {"字段名": "已知车辆质量", "单位": "kg", "候选值": model_params.get("bodyMass", 40.0), "说明": "确认"},
        ],
        "整车设计": {
            "部件": parts,
            "连接": connections,
        },
        "入模数值参数": model_params,
    }


def _telescopic_params() -> dict:
    return {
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
                "控制模式": "位置伺服", "动作策略": "接近首阶时伸出辅助抬头，平地收回",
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
    }


def _pure_descent_params() -> dict:
    return {
        "bodyMass": 36.0,
        "pitchInertia": 2.0,
        "initialBodyX": 0.35,
        "initialBodyZ": 0.91,  # 4*0.18 = 0.72 高台 + 0.19 车体高度
        "initialPitch": 0.0,
        "contactK": 6.0e4,
        "contactC": 1200.0,
        "frictionMu": 0.90,
        "轮组": [
            {"id": "rear", "名称": "后轮", "挂载点": "车架", "dx": -0.24, "dz": -0.07, "radius": 0.12, "wheelInertia": 0.012, "wheelMass": 1.1, "driven": True, "torqueLimit": 40.0},
            {"id": "front", "名称": "前轮", "挂载点": "车架", "dx": 0.24, "dz": -0.07, "radius": 0.12, "wheelInertia": 0.012, "wheelMass": 1.1, "driven": True, "torqueLimit": 40.0},
            {"id": "nose", "名称": "前置辅助轮", "挂载点": "车架", "dx": 0.42, "dz": 0.03, "radius": 0.08, "wheelInertia": 0.004, "wheelMass": 0.6, "driven": False},
        ],
        "机构": [],
        "地形": {
            "类型": "纯下",
            "firstDropX": 1.0,
            "stepCount": 4,
            "stepDrop": 0.18,
            "stepRun": 0.28,
        },
    }


def _swing_series_params() -> dict:
    return {
        "bodyMass": 42.0,
        "pitchInertia": 2.6,
        "initialBodyX": 0.40,
        "initialBodyZ": 0.19,
        "initialPitch": 0.0,
        "contactK": 6.0e4,
        "contactC": 1200.0,
        "frictionMu": 0.90,
        "轮组": [
            {"id": "rear", "挂载点": "车架", "dx": -0.24, "dz": -0.07, "radius": 0.12, "wheelInertia": 0.012, "wheelMass": 1.2, "driven": True, "torqueLimit": 45.0},
            {"id": "front", "挂载点": "车架", "dx": 0.24, "dz": -0.07, "radius": 0.12, "wheelInertia": 0.012, "wheelMass": 1.2, "driven": True, "torqueLimit": 45.0},
            {"id": "tipWheel", "挂载点": "tipSlider", "dx": 0.0, "dz": 0.0, "radius": 0.07, "wheelInertia": 0.004, "wheelMass": 0.7, "driven": True, "torqueLimit": 15.0},
        ],
        "机构": [
            {
                "id": "swingArm", "类型": "转动摆臂", "挂载点": "车架",
                "dx": 0.26, "dz": 0.02, "armDx": 0.22, "armDz": 0.0,
                "phiMinDeg": -30.0, "phiMaxDeg": 45.0, "phiInitDeg": 15.0,
                "maxTorque": 40.0, "maxOmega": 1.5, "armMass": 1.8,
                "控制模式": "位置伺服",
            },
            {
                "id": "tipSlider", "类型": "直线伸缩", "挂载点": "swingArm",
                "dx": 0.0, "dz": 0.0, "axisX": 0.0, "axisZ": -1.0,
                "sMin": 0.0, "sMax": 0.10, "sInit": 0.0,
                "maxForce": 250.0, "maxSpeed": 0.15, "sliderMass": 1.2,
                "控制模式": "直驱",
            },
        ],
        "地形": {
            "类型": "纯上",
            "firstRiserX": 1.0,
            "rises": [0.15, 0.18, 0.16],
            "gaps": [0.26, 0.30],
        },
    }


def _setup_confirmed_project(tmp: Path, candidate: dict, *, snapshot_extra: dict | None = None) -> tuple[Path, str, dict]:
    project = tmp / "proj"
    input_id = "1" * 64
    req_id = "2" * 64
    design_id = "3" * 64
    (project / "读表记录" / input_id).mkdir(parents=True)
    snapshot = {"任务原文": "请验证通用多体爬楼小车", "三页规格": [], **(snapshot_extra or {})}
    (project / "读表记录" / input_id / "设计输入.json").write_bytes(json_bytes(snapshot))

    version = {
        "输入记录": input_id,
        "请求SHA256": req_id,
        "整车候选": candidate,
    }
    (project / "设计确认").mkdir(parents=True)
    confirmed = {"设计版本": version, "设计SHA256": design_id, "输入记录": input_id, "请求SHA256": req_id}
    (project / "设计确认" / f"确认-{design_id}.json").write_bytes(json_bytes(confirmed))
    (project / "设计确认" / "当前确认.json").write_bytes(json_bytes({"设计SHA256": design_id}))
    (project / "执行授权").mkdir(parents=True)
    (project / "执行授权" / "共享预算.json").write_bytes(json_bytes({
        "产品模型": "deepseek-flash",
        "最大请求次数": 10,
        "纠错轮数": 3,
        "解析次数": 5,
        "编译次数": 5,
        "仿真次数": 5,
        "解析超时秒": 120,
        "编译超时秒": 600,
        "仿真超时秒": 600,
        "截止UTC": "2099-01-01T00:00:00+00:00",
    }))
    return project, design_id, version


class MultibodyMappingAndRoutingTests(unittest.TestCase):
    def test_three_track_routing_and_partial_structured_block(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)

            # Track 1a: structured telescopic -> confirmed_multibody_v1
            proj1, did1, ver1 = _setup_confirmed_project(tmp / "t1a", _make_candidate(_telescopic_params()))
            _, req1 = gen.mapping_requirements(proj1, did1, ver1)
            self.assertEqual(req1["mapping_schema"], mbm.MULTIBODY_SCHEMA)
            self.assertTrue(gen.supports_multibody_component(req1))

            # Track 1b: fixed 3-wheel written with structured 轮组 -> STILL confirmed_multibody_v1 (Decision 1)
            fixed3 = _pure_descent_params()
            fixed3["地形"] = {"类型": "纯上", "firstRiserX": 1.0, "stepCount": 3, "stepRise": 0.16, "stepRun": 0.28}
            fixed3["initialBodyZ"] = 0.19
            proj1b, did1b, ver1b = _setup_confirmed_project(tmp / "t1b", _make_candidate(fixed3))
            _, req1b = gen.mapping_requirements(proj1b, did1b, ver1b)
            self.assertEqual(req1b["mapping_schema"], mbm.MULTIBODY_SCHEMA)

            # Partial structured (地形 without 轮组) MUST raise MultibodyMappingError
            partial_params = {
                "bodyMass": 40.0,
                "地形": {"类型": "纯上", "firstRiserX": 1.0, "stepCount": 3, "stepRise": 0.16, "stepRun": 0.28},
            }
            proj_bad, did_bad, ver_bad = _setup_confirmed_project(tmp / "tbad", _make_candidate(partial_params))
            with self.assertRaises(mbm.MultibodyMappingError):
                gen.mapping_requirements(proj_bad, did_bad, ver_bad)

            # Track 3: non-structured non-planar -> confirmed_generic_v1
            generic_cand = _make_candidate({"bodyMass": 50.0})
            proj3, did3, ver3 = _setup_confirmed_project(tmp / "t3", generic_cand)
            _, req3 = gen.mapping_requirements(proj3, did3, ver3)
            self.assertEqual(req3["mapping_schema"], "confirmed_generic_v1")

            # P0-3: --standalone (allow_component=False) MUST raise clear ValueError for confirmed_multibody_v1
            with patch.object(gen, "load_confirmed_design", return_value={"设计版本": ver1}), \
                    patch.object(mba, "generate_multibody_assembled", side_effect=AssertionError("should not route to multibody")), \
                    patch.object(gen, "request", side_effect=AssertionError("should not reach standalone request")):
                with self.assertRaisesRegex(ValueError, "V13MultiBody.*--standalone|--standalone.*V13MultiBody"):
                    gen.generate(proj1, did1, allow_component=False)

            # Non-structured confirmed_generic_v1 with allow_component=False still reaches standalone generation
            with patch.object(gen, "load_confirmed_design", return_value={"设计版本": ver3}), \
                    patch.object(gen, "request", side_effect=RuntimeError("reached_standalone")):
                with self.assertRaisesRegex(RuntimeError, "reached_standalone"):
                    gen.generate(proj3, did3, allow_component=False)

    def test_generate_multibody_assembled_auto_repair_loop_offline(self):
        with tempfile.TemporaryDirectory() as td:
            cand = _make_candidate(
                _telescopic_params(),
                parts=[
                    {"编号": "P1", "名称": "车架", "数量": 1, "安装位置": "主车体"},
                    {"编号": "P2", "名称": "后主轮", "数量": 2, "安装位置": "车架后轴"},
                    {"编号": "P3", "名称": "前主轮", "数量": 2, "安装位置": "车架前轴"},
                    {"编号": "P4", "名称": "前伸缩杆", "数量": 1, "安装位置": "车架前端"},
                    {"编号": "P5", "名称": "伸缩鼻轮", "数量": 2, "安装位置": "伸缩杆末端"},
                ],
                connections=[
                    {"编号": "J1", "端点": ["P1", "P2"], "端点端口": ["rearMount", "hub"], "说明": "刚性"},
                    {"编号": "J2", "端点": ["P1", "P3"], "端点端口": ["frontMount", "hub"], "说明": "刚性"},
                    {"编号": "J3", "端点": ["P1", "P4"], "端点端口": ["sliderMount", "base"], "说明": "直线副"},
                    {"编号": "J4", "端点": ["P4", "P5"], "端点端口": ["tip", "hub"], "说明": "轮轴"},
                ],
            )
            proj, did, ver = _setup_confirmed_project(Path(td), cand)
            need, req = gen.mapping_requirements(proj, did, ver)
            sysml_ok = sysml_connections.build_sysml_skeleton(cand, req["parameters"])

            # First reply omits noseSlider_cmdS -> triggers 1 automatic Modelica control repair
            first_reply = json.dumps({
                "choices": [{
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps({
                            "model_name": "AutoFixDemo",
                            "sysml": sysml_ok,
                            "control_vars": "  Real vRef = 0.25;",
                            "control_equations": (
                                "  rear_cmdTorque = 15.0;\n"
                                "  front_cmdTorque = 15.0;\n"
                                "  nose_cmdTorque = 5.0;"
                            ),
                        }, ensure_ascii=False),
                    },
                }],
            }, ensure_ascii=False).encode("utf-8")
            repair_reply = json.dumps({
                "choices": [{
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps({
                            "control_vars": "  Real vRef = 0.25;",
                            "control_equations": (
                                "  rear_cmdTorque = noEvent(max(-rear_torqueLimit, min(rear_torqueLimit, 20.0 * (vRef - rear.relOmega * rear_radius))));\n"
                                "  front_cmdTorque = noEvent(max(-front_torqueLimit, min(front_torqueLimit, 20.0 * (vRef - front.relOmega * front_radius))));\n"
                                "  nose_cmdTorque = noEvent(max(-nose_torqueLimit, min(nose_torqueLimit, 10.0 * (vRef - nose.relOmega * nose_radius))));\n"
                                "  noseSlider_cmdS = noEvent(if chassis.x >= firstRiserX - 0.3 then 0.08 else 0.0);"
                            ),
                        }, ensure_ascii=False),
                    },
                }],
            }, ensure_ascii=False).encode("utf-8")

            slots = [proj / "执行记录" / "后续-01", proj / "执行记录" / "后续-02"]
            responses = iter([(first_reply, slots[0]), (repair_reply, slots[1])])

            def _fake_req(*_a, **_kw):
                raw_resp, slot_dir = next(responses)
                slot_dir.mkdir(parents=True, exist_ok=True)
                return raw_resp, slot_dir

            with patch.object(mba, "request", side_effect=_fake_req), \
                    patch.object(mba, "_can_auto_repair", return_value=True):
                rc = mba.generate_multibody_assembled(proj, did, ver, req, need=need, probe_info=_make_probe_info())
            self.assertEqual(rc, 0)
            bundles = list((proj / "双源码").glob("装配-*"))
            self.assertEqual(len(bundles), 1)
            man, _, contents = tools.bound_sources(proj, bundles[0])
            self.assertEqual(len(man["component_manifest"]["auto_repairs"]), 1)
            mba.verified_multibody_bundle(proj, bundles[0], man, cand, contents=contents)

    def test_pure_descent_and_swing_series_and_flat_ground_skeletons(self):
        # 1. Pure descent elevated platform + undriven wheel
        ver_desc = {"整车候选": _make_candidate(_pure_descent_params())}
        req_desc = mbm.extract_multibody_mapping(ver_desc)
        self.assertEqual(req_desc["terrain_arrays"]["terrain_type"], "纯下")
        self.assertAlmostEqual(req_desc["terrain_arrays"]["levels"][0], 0.72, places=9)
        self.assertAlmostEqual(req_desc["terrain_arrays"]["levels"][-1], 0.0, places=9)
        self.assertIn("firstDropX", req_desc["parameters"])
        self.assertNotIn("nose_torqueLimit", req_desc["parameters"])
        mbm.verify_audit_totals(req_desc["audit_totals"], req_desc["parameters"])
        skel_desc = mba.build_multibody_skeleton(req_desc, "PureDescentCar")
        self.assertIn("nose.driveTorque = 0.0;", skel_desc)
        self.assertNotIn("Real nose_cmdTorque;", skel_desc)
        self.assertIn("maxStopPenetration = 0.0;", skel_desc)
        self.assertIn("parameter Real faces[nFaces] = {1.0, 1.28, 1.56, 1.84};", skel_desc)
        self.assertIn("parameter Real levels[nFaces + 1] = {0.72, 0.54, 0.36, 0.18, 0.0};", skel_desc)

        # 2. Swing arm series-connected direct-drive telescopic (degree->radian + series connect)
        ver_sw = {"整车候选": _make_candidate(_swing_series_params())}
        req_sw = mbm.extract_multibody_mapping(ver_sw)
        mbm.verify_audit_totals(req_sw["audit_totals"], req_sw["parameters"])
        skel_sw = mba.build_multibody_skeleton(req_sw, "SwingSeriesCar")
        self.assertIn("connect(chassis.frame_b, mount_swingArm.frame_a);", skel_sw)
        self.assertIn("connect(swingArm.frame_b, mount_tipSlider.frame_a);", skel_sw)
        self.assertIn("connect(tipSlider.frame_b, mount_tipWheel.frame_a);", skel_sw)
        self.assertIn("swingArm_cmdDeg * Modelica.Constants.pi / 180.0", skel_sw)
        self.assertIn("phiMin=swingArm_phiMinDeg * Modelica.Constants.pi / 180.0", skel_sw)
        self.assertIn("useDirectForce=true", skel_sw)
        self.assertIn("connect(tipSlider_cmdExpr.y, tipSlider.fCmd);", skel_sw)
        self.assertIn("tipWheel_topSupport = tipWheel.topSupport;", skel_sw)

        # 3. Flat ground fallback (nFaces == 0)
        flat_params = _pure_descent_params()
        del flat_params["地形"]
        flat_params["initialBodyZ"] = 0.19
        req_flat = mbm.extract_multibody_mapping({"整车候选": _make_candidate(flat_params)})
        self.assertEqual(req_flat["terrain_arrays"]["nFaces"], 0)
        skel_flat = mba.build_multibody_skeleton(req_flat, "FlatCar")
        self.assertIn("parameter Real faces[0] = fill(0.0, 0);", skel_flat)
        self.assertIn("parameter Real levels[1] = {0.0};", skel_flat)

        # No parameter named 'quantity'
        self.assertNotIn("quantity", req_sw["parameters"])
        self.assertNotIn("quantity", req_desc["parameters"])


class MultibodyGateAndBundleTests(unittest.TestCase):
    def setUp(self):
        self.cand = _make_candidate(
            _telescopic_params(),
            parts=[
                {"编号": "P1", "名称": "车架", "数量": 1, "安装位置": "主车体"},
                {"编号": "P2", "名称": "后主轮", "数量": 2, "安装位置": "车架后轴"},
                {"编号": "P3", "名称": "前主轮", "数量": 2, "安装位置": "车架前轴"},
                {"编号": "P4", "名称": "前伸缩杆", "数量": 1, "安装位置": "车架前端"},
                {"编号": "P5", "名称": "伸缩鼻轮", "数量": 2, "安装位置": "伸缩杆末端"},
            ],
            connections=[
                {"编号": "J1", "端点": ["P1", "P2"], "端点端口": ["rearMount", "hub"], "说明": "刚性"},
                {"编号": "J2", "端点": ["P1", "P3"], "端点端口": ["frontMount", "hub"], "说明": "刚性"},
                {"编号": "J3", "端点": ["P1", "P4"], "端点端口": ["sliderMount", "base"], "说明": "直线副"},
                {"编号": "J4", "端点": ["P4", "P5"], "端点端口": ["tip", "hub"], "说明": "轮轴"},
            ],
        )
        self.req = mbm.extract_multibody_mapping({"整车候选": self.cand})
        self.model_name = "TelescopicDemo"
        self.skeleton = mba.build_multibody_skeleton(self.req, self.model_name)
        self.good_vars = "  Real vRef(start=0.25);\n  Real uFilt(start=0.0);"
        self.good_eqs = (
            "  vRef = 0.25;\n"
            "  der(uFilt) = (vRef - uFilt) / 0.1;\n"
            "  rear_cmdTorque = noEvent(max(-rear_torqueLimit, min(rear_torqueLimit, 25.0 * (uFilt - rear.relOmega * rear_radius))));\n"
            "  front_cmdTorque = noEvent(max(-front_torqueLimit, min(front_torqueLimit, 25.0 * (uFilt - front.relOmega * front_radius))));\n"
            "  nose_cmdTorque = noEvent(max(-nose_torqueLimit, min(nose_torqueLimit, 10.0 * (uFilt - nose.relOmega * nose_radius))));\n"
            "  noseSlider_cmdS = noEvent(if chassis.x >= firstRiserX - 0.3 then 0.08 else 0.0);"
        )

    def test_valid_control_with_ai_filter_state_passes_and_negatives_fail(self):
        good_mo = mba.splice_control_sections(self.skeleton, self.good_vars, self.good_eqs)
        rep = mba.check_multibody_modelica(good_mo, self.req, self.model_name)
        self.assertEqual(rep["status"], "PASS", rep["issues"])

        # 1. Tampering locked chassisMass
        tampered = good_mo.replace("chassisMass =", "chassisMass = 999.0 + 0.0 *")
        rep_t = mba.check_multibody_modelica(tampered, self.req, self.model_name)
        self.assertEqual(rep_t["status"], "FAIL")
        self.assertTrue(any("篡改" in msg for msg in rep_t["issues"]))

        # 2. Tampering faces literal array
        tampered_face = good_mo.replace("1.0, 1.28", "1.0, 1.99")
        rep_f = mba.check_multibody_modelica(tampered_face, self.req, self.model_name)
        self.assertEqual(rep_f["status"], "FAIL")

        # 3. Forbidden connect / V13MultiBody / external / der(chassis.x) / locked field assignment
        bad_cases = [
            ("connect", "", self.good_eqs + "\n  connect(chassis.frame_b, rear.frame_a);"),
            ("lib_ref", "", self.good_eqs + "\n  // V13MultiBody.Mount2D\n  V13MultiBody.Mount2D hack;"),
            ("external", "", self.good_eqs + '\n  external "C";'),
            ("der_phys", "", self.good_eqs.replace("der(uFilt)", "der(chassis.x)")),
            ("write_locked", "", self.good_eqs + "\n  chassis.x = 5.0;"),
            ("missing_cmd", self.good_vars, "\n".join(self.good_eqs.splitlines()[:-1])),
            ("all_zero_drive", "", "  rear_cmdTorque = 0.0;\n  front_cmdTorque = 0.0;\n  nose_cmdTorque = 0.0;\n  noseSlider_cmdS = 0.05;"),
            ("unbalanced_if", "", "  rear_cmdTorque = 10.0;\n  front_cmdTorque = 10.0;\n  nose_cmdTorque = 5.0;\n  if chassis.x > 0.5 then\n    noseSlider_cmdS = 0.08;\n  end if;"),
        ]
        for label, cv, ce in bad_cases:
            with self.subTest(case=label):
                mo = mba.splice_control_sections(self.skeleton, cv, ce)
                r = mba.check_multibody_modelica(mo, self.req, self.model_name)
                self.assertEqual(r["status"], "FAIL", f"expected FAIL for {label}")

    def test_save_verify_bundle_and_source_repair_closed_loop(self):
        with tempfile.TemporaryDirectory() as td:
            project, design_id, version = _setup_confirmed_project(Path(td), self.cand)
            _, req = gen.mapping_requirements(project, design_id, version)
            sysml_src = sysml_connections.build_sysml_skeleton(self.cand, req["parameters"])
            probe = _make_probe_info()

            bundle_dir, manifest, report = mba.save_multibody_bundle(
                project,
                design_id,
                req,
                model_name=self.model_name,
                sysml_source=sysml_src,
                control_vars=self.good_vars,
                control_equations=self.good_eqs,
                probe=probe,
                candidate=self.cand,
                request_action="双源码生成",
            )
            self.assertEqual(report["status"], "PASS", report)
            loaded_manifest, manifest_sha, contents = tools.bound_sources(project, bundle_dir)
            self.assertEqual(loaded_manifest["component_manifest"]["library_kind"], mba.MULTIBODY_LIBRARY_KIND)
            _, libs = mba.verified_multibody_bundle(project, bundle_dir, loaded_manifest, self.cand, contents=contents)
            self.assertEqual(list(libs.keys()), ["V13Planar.mo", "V13MultiBody.mo"])

            # SysML parameter mismatch caught by server.parameter_mapping
            bad_sysml = sysml_src.replace(f"chassisMass : Real = {req['parameters']['chassisMass']}", "chassisMass : Real = 999.0")
            _, bad_struct = server.inspect_sysml(bad_sysml)
            pm = server.parameter_mapping(contents["modelica"].decode("utf-8"), bad_struct, loaded_manifest)
            self.assertEqual(pm["status"], "FAIL")

            # Tampering V13MultiBody.mo in bundle MUST raise ValueError
            orig_mb = (bundle_dir / "V13MultiBody.mo").read_bytes()
            (bundle_dir / "V13MultiBody.mo").write_bytes(b"corrupted")
            with self.assertRaisesRegex(ValueError, "V13MultiBody.mo"):
                mba.verified_multibody_bundle(project, bundle_dir, loaded_manifest, self.cand, contents=contents)
            (bundle_dir / "V13MultiBody.mo").write_bytes(orig_mb)

            # Seed SQLite ledger with a compile FAIL for this manifest_sha -> test offline source_repair.correct_source
            with tools.ledger(project, create=True) as conn:
                fail_rec = {
                    "status": "FAIL",
                    "manifest_sha256": manifest_sha,
                    "reason": "OpenModelica 编译进程失败：Error: Undeclared variable typoVar",
                    "omc_error_lines": ["[model.mo:220:5] Error: Undeclared variable typoVar"],
                }
                conn.execute(
                    "INSERT INTO attempts(operation, number, source_sha256, authority_sha256, dependency, started_utc, result) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    ("compile", 1, "b" * 64, "c" * 64, 1, "2026-12-02T00:00:00+00:00", json.dumps(fail_rec, ensure_ascii=False)),
                )
                conn.commit()

            fake_reply = json.dumps({
                "choices": [{
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps({
                            "control_vars": "  Real vRef = 0.28;",
                            "control_equations": (
                                "  rear_cmdTorque = noEvent(max(-rear_torqueLimit, min(rear_torqueLimit, 28.0 * (vRef - rear.relOmega * rear_radius))));\n"
                                "  front_cmdTorque = noEvent(max(-front_torqueLimit, min(front_torqueLimit, 28.0 * (vRef - front.relOmega * front_radius))));\n"
                                "  nose_cmdTorque = noEvent(max(-nose_torqueLimit, min(nose_torqueLimit, 12.0 * (vRef - nose.relOmega * nose_radius))));\n"
                                "  noseSlider_cmdS = noEvent(if chassis.x >= firstRiserX - 0.25 then 0.09 else 0.0);"
                            ),
                        }, ensure_ascii=False),
                    },
                }],
            }, ensure_ascii=False).encode("utf-8")
            fake_slot = project / "执行记录" / "后续-01"
            fake_slot.mkdir(parents=True, exist_ok=True)

            with patch.object(source_repair, "load_confirmed_design", return_value={"设计版本": version}), \
                    patch.object(source_repair, "request", return_value=(fake_reply, fake_slot)):
                rc = source_repair.correct_source(project, design_id, "modelica", sources=bundle_dir)
            self.assertEqual(rc, 0)

            # Verify newly saved multibody bundle preserves dual libs, skeleton, lineage, and passes verification
            repaired_dirs = [p for p in (project / "双源码").glob("装配-*") if p != bundle_dir]
            self.assertEqual(len(repaired_dirs), 1)
            rep_dir = repaired_dirs[0]
            rep_manifest, _, rep_contents = tools.bound_sources(project, rep_dir)
            self.assertEqual(rep_manifest["parent_manifest_sha256"], manifest_sha)
            self.assertEqual(rep_manifest["component_manifest"]["library_kind"], mba.MULTIBODY_LIBRARY_KIND)
            self.assertEqual(len(rep_manifest["component_manifest"]["auto_repairs"]), 1)
            self.assertTrue((rep_dir / "V13Planar.mo").is_file())
            self.assertTrue((rep_dir / "V13MultiBody.mo").is_file())
            self.assertTrue((rep_dir / "物理骨架.mo").is_file())
            _, rep_libs = mba.verified_multibody_bundle(project, rep_dir, rep_manifest, self.cand, contents=rep_contents)
            self.assertEqual(list(rep_libs.keys()), ["V13Planar.mo", "V13MultiBody.mo"])

            # Also verify sysml repair preserves multibody bundle cleanly
            fake_sysml_reply = json.dumps({
                "choices": [{
                    "finish_reason": "stop",
                    "message": {"content": f"```sysml\n{sysml_src}\n```"},
                }],
            }, ensure_ascii=False).encode("utf-8")
            fake_slot2 = project / "执行记录" / "后续-02"
            fake_slot2.mkdir(parents=True, exist_ok=True)
            with patch.object(source_repair, "load_confirmed_design", return_value={"设计版本": version}), \
                    patch.object(source_repair, "request", return_value=(fake_sysml_reply, fake_slot2)):
                rc_sysml = source_repair.correct_source(
                    project, design_id, "sysml", sources=rep_dir, issue="补充注释说明"
                )
            self.assertEqual(rc_sysml, 0)


class MultibodyIsolationAndProbeCsvTests(unittest.TestCase):
    def test_trajectory_should_use_generic_isolates_multibody_only(self):
        mb_manifest = {
            "mapping_schema": "confirmed_multibody_v1",
            "component_manifest": {"library_kind": "v13_multibody"},
        }
        legacy_planar_manifest = {
            "mapping_schema": "confirmed_planar_v1",
            "component_manifest": {"library_sha256": "0" * 64},
        }
        self.assertTrue(traj._should_use_generic([], mb_manifest))
        self.assertFalse(traj._should_use_generic([], legacy_planar_manifest))

    def test_multibody_probe_csv_measurement_verifier(self):
        cols = [
            "time", "airX", "airZ", "airVZ", "airPitch", "airPitchRate", "airOmegaCW",
            "airDriveWork", "airEnergyResidual",
            "prisS", "prisFDrive", "prisStopPen", "prisEnergyResidual",
            "revPhi", "revTauDrive", "revStopTipPen", "revEnergyResidual",
            "seriesWheelX", "seriesWheelZ", "seriesKinErrX", "seriesKinErrZ", "seriesEnergyResidual",
        ]
        with tempfile.TemporaryDirectory() as td:
            csv_path = Path(td) / "probe_res.csv"
            with csv_path.open("w", encoding="utf-8", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=cols)
                writer.writeheader()
                for i in range(component_probe.INTERVALS + 1):
                    t = i * component_probe.STOP / component_probe.INTERVALS
                    row = {c: 0.0 for c in cols}
                    row["time"] = t
                    row["airZ"] = 3.0 - 0.5 * 9.0 * t * t
                    row["airPitch"] = 0.4 * t * t
                    row["airOmegaCW"] = 4.0 * t
                    row["airDriveWork"] = 4.8 * t * t
                    row["prisFDrive"] = -50.0
                    row["prisStopPen"] = 1e-4 if i > 0 else 0.0
                    row["revTauDrive"] = 30.0
                    row["revStopTipPen"] = 2e-4 if i > 0 else 0.0
                    writer.writerow(row)
            res = component_probe.read_multibody_probe_measurements(csv_path)
            self.assertEqual(len(res["checks"]), 14)
            self.assertTrue(all(item["pass"] for item in res["checks"].values()), res["checks"])

            # Perturb seriesKinErrX above 1e-10 -> fails check
            text = csv_path.read_text(encoding="utf-8")
            lines = text.splitlines()
            parts = lines[-1].split(",")
            parts[cols.index("seriesKinErrX")] = "1e-6"
            lines[-1] = ",".join(parts)
            csv_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            bad = component_probe.read_multibody_probe_measurements(csv_path)
            self.assertFalse(bad["checks"]["seriesKinErrX_max"]["pass"])


class MultibodyM31AuditFixesTests(unittest.TestCase):
    """M3.1 专家审稿 3 P0 + 7 P1 + 4 P2 补漏回归单测（0 API）。"""

    def setUp(self):
        self.cand = _make_candidate(
            _telescopic_params(),
            parts=[
                {"编号": "P1", "名称": "车架", "数量": 1, "安装位置": "主车体"},
                {"编号": "P2", "名称": "后主轮", "数量": 2, "安装位置": "车架后轴"},
                {"编号": "P3", "名称": "前主轮", "数量": 2, "安装位置": "车架前轴"},
                {"编号": "P4", "名称": "前伸缩杆", "数量": 1, "安装位置": "车架前端"},
                {"编号": "P5", "名称": "伸缩鼻轮", "数量": 2, "安装位置": "伸缩杆末端"},
            ],
            connections=[
                {"编号": "J1", "端点": ["P1", "P2"], "端点端口": ["rearMount", "hub"], "说明": "刚性"},
                {"编号": "J2", "端点": ["P1", "P3"], "端点端口": ["frontMount", "hub"], "说明": "刚性"},
                {"编号": "J3", "端点": ["P1", "P4"], "端点端口": ["sliderMount", "base"], "说明": "直线副"},
                {"编号": "J4", "端点": ["P4", "P5"], "端点端口": ["tip", "hub"], "说明": "轮轴"},
            ],
        )
        self.req = mbm.extract_multibody_mapping({"整车候选": self.cand})
        self.model_name = "AuditFixDemo"
        self.skeleton = mba.build_multibody_skeleton(self.req, self.model_name)
        self.base_eqs = (
            "  rear_cmdTorque = 20.0;\n"
            "  front_cmdTorque = 20.0;\n"
            "  nose_cmdTorque = 10.0;\n"
            "  noseSlider_cmdS = 0.05;"
        )

    def _check(self, ctrl_vars: str, ctrl_eqs: str) -> dict:
        mo = mba.splice_control_sections(self.skeleton, ctrl_vars, ctrl_eqs)
        return mba.check_multibody_modelica(mo, self.req, self.model_name)

    def test_p0_1_equality_operator_in_control_equations_and_multi_equals_block(self):
        eq_ok = (
            "  rear_cmdTorque = noEvent(if rear.supportStep == 0 then 20.0 else 35.0);\n"
            "  front_cmdTorque = noEvent(if front.supportStep == 0 then 20.0 else 35.0);\n"
            "  nose_cmdTorque = 10.0;\n"
            "  noseSlider_cmdS = noEvent(if nose.supportStep == 1 then 0.08 else 0.0);"
        )
        rep_ok = self._check("", eq_ok)
        self.assertEqual(rep_ok["status"], "PASS", rep_ok["issues"])

        eq_multi = (
            "  rear_cmdTorque = front_cmdTorque = 20.0;\n"
            "  nose_cmdTorque = 10.0;\n"
            "  noseSlider_cmdS = 0.05;"
        )
        rep_bad = self._check("", eq_multi)
        self.assertEqual(rep_bad["status"], "FAIL")
        self.assertTrue(any("多个顶层 '='" in msg for msg in rep_bad["issues"]), rep_bad["issues"])

    def test_p0_2_unclosed_comment_or_string_cannot_swallow_locked_fence(self):
        bad_cases = [
            ("vars_unclosed_block_comment", "  Real a = 1.0; /* swallow topology", self.base_eqs),
            ("vars_stray_close_comment", "  Real a = 1.0; */", self.base_eqs),
            ("vars_unclosed_string", '  Real a = 1.0; "unterminated', self.base_eqs),
            ("eqs_unclosed_block_comment", "", self.base_eqs + "\n  /* swallow footer"),
            ("eqs_unclosed_string", "", self.base_eqs + '\n  // ok\n  "unterminated'),
        ]
        for label, cv, ce in bad_cases:
            with self.subTest(case=label):
                rep = self._check(cv, ce)
                self.assertEqual(rep["status"], "FAIL", f"expected FAIL for {label}")
                self.assertTrue(any("未闭合" in msg for msg in rep["issues"]), rep["issues"])

        # Closed comments and strings stay valid
        rep_ok = self._check('  Real a = 1.0 "gain /* ok */"; /* valid block comment */', self.base_eqs)
        self.assertEqual(rep_ok["status"], "PASS", rep_ok["issues"])

    def test_p1_1_legacy_stair_scalars_without_terrain_block_never_degrade_to_flat(self):
        base = _pure_descent_params()
        del base["地形"]
        base["initialBodyZ"] = 0.19

        # Invalid / lossy legacy stair scalar sets MUST raise MultibodyMappingError
        reject_extras = [
            ("missing_firstRiserX", {"stepCount": 4, "stepRise": 0.16, "stepRun": 0.28}),
            ("variable_lastRise19", {"firstRiserX": 1.0, "stepCount": 20, "stepRise": 0.16, "stepRun": 0.28, "lastRise19": 0.12}),
            ("variable_gap19", {"firstRiserX": 1.0, "stepCount": 20, "stepRise": 0.16, "stepRun": 0.28, "gap19": 0.25}),
            ("custom_downEntryX", {"firstRiserX": 1.0, "stepCount": 4, "stepRise": 0.16, "stepRun": 0.28, "topLanding": 1.2, "downEntryX": 5.0}),
            ("descent_scalars", {"firstDropX": 1.0, "stepCount": 4, "stepDrop": 0.18, "stepRun": 0.28}),
            ("nonpositive_topLanding", {"firstRiserX": 1.0, "stepCount": 4, "stepRise": 0.16, "stepRun": 0.28, "topLanding": 0.0}),
        ]
        for label, extra in reject_extras:
            with self.subTest(case=label):
                params = {**base, **extra}
                pattern = "topLanding|地形" if label == "nonpositive_topLanding" else "地形"
                with self.assertRaisesRegex(mbm.MultibodyMappingError, pattern):
                    mbm.extract_multibody_mapping({"整车候选": _make_candidate(params)})
                if label == "nonpositive_topLanding":
                    with self.assertRaisesRegex(mbm.MultibodyMappingError, "地形"):
                        mbm._resolve_terrain(params)

        # Conflict-free standard uniform legacy stair scalars MUST still construct losslessly
        up_std = {**base, "firstRiserX": 1.0, "stepCount": 4, "stepRise": 0.16, "stepRun": 0.28}
        req_up = mbm.extract_multibody_mapping({"整车候选": _make_candidate(up_std)})
        self.assertEqual(req_up["terrain_arrays"]["terrain_type"], "纯上")
        self.assertEqual(req_up["terrain_arrays"]["nFaces"], 4)

        sym_std = {**up_std, "topLanding": 1.2}
        req_sym = mbm.extract_multibody_mapping({"整车候选": _make_candidate(sym_std)})
        self.assertEqual(req_sym["terrain_arrays"]["terrain_type"], "双向对称")
        self.assertEqual(req_sym["terrain_arrays"]["nFaces"], 8)

    def test_p1_2_and_p1_3_reinit_array_protected_and_prompt_accuracy(self):
        # Array element reinit(buf[1], expr) passes
        cv_arr = "  Real buf[2](each start=0.0, each fixed=true);"
        ce_arr = (
            "  der(buf[1]) = -buf[1];\n"
            "  der(buf[2]) = -buf[2];\n"
            "  when chassis.x > 1.0 then\n"
            "    reinit(buf[1], max(0.0, 0.5));\n"
            "  end when;\n"
            + self.base_eqs
        )
        rep_arr = self._check(cv_arr, ce_arr)
        self.assertEqual(rep_arr["status"], "PASS", rep_arr["issues"])

        # Bad reinit argument counts & non-AI targets MUST fail
        for bad_stmt in ("reinit(buf[1]);", "reinit(buf[1], 0.5, 1.0);", "reinit(chassis.x, 0.0);", "reinit(rear_cmdTorque, 0.0);"):
            with self.subTest(stmt=bad_stmt):
                rep = self._check(cv_arr, f"  when chassis.x > 1.0 then\n    {bad_stmt}\n  end when;\n" + self.base_eqs)
                self.assertEqual(rep["status"], "FAIL", bad_stmt)

        # protected / public section keywords in control_vars MUST fail
        for kw in ("protected", "public"):
            with self.subTest(kw=kw):
                rep = self._check(f"  {kw}\n  Real helper = 1.0;", self.base_eqs)
                self.assertEqual(rep["status"], "FAIL")

        # Prompt texts document P1-2 (protected/public) & P1-3 (torque_limit_param & terrain arrays)
        for prompt_text in (mba.MULTIBODY_DUAL_SYSTEM, mba.MULTIBODY_MODELICA_REPAIR_SYSTEM):
            self.assertIn("protected", prompt_text)
            self.assertIn("public", prompt_text)
            self.assertIn("torque_limit_param", prompt_text)
            self.assertIn("nFaces", prompt_text)
            self.assertIn("faces[1..nFaces]", prompt_text)
            self.assertIn("levels[1..nFaces+1]", prompt_text)

    def test_p1_4_annotation_zero_folding_and_ai_var_assignment_guards(self):
        # 1. annotation forbidden in both control_vars and control_equations
        self.assertEqual(self._check("  Real a = 1.0 annotation(HideResult=true);", self.base_eqs)["status"], "FAIL")
        self.assertEqual(self._check("", self.base_eqs + "\n  annotation(experiment(StopTime=1));")["status"], "FAIL")

        # 2. _is_literal_zero catches elseif chain, constant add/sub folding, and multiply-by-zero
        zero_exprs = [
            "noEvent(if chassis.x < 1.0 then 0.0 elseif chassis.x < 2.0 then 0.0 else 0.0)",
            "1.0 - 1.0",
            "2.5 + 1.5 - 4.0",
            "1.0e-5 - 1.0e-5",
            "0.0 * chassis.vx",
            "chassis.vx * 0.0",
            "(1.0 - 1.0) * rear.omegaCW",
            "if chassis.x < 1.0 then 1.0 - 1.0 elseif chassis.x < 2.0 then 0.0 * rear.x else -0.0",
        ]
        for z_expr in zero_exprs:
            with self.subTest(zero_expr=z_expr):
                eqs = (
                    f"  rear_cmdTorque = {z_expr};\n"
                    f"  front_cmdTorque = {z_expr};\n"
                    f"  nose_cmdTorque = {z_expr};\n"
                    "  noseSlider_cmdS = 0.05;"
                )
                rep = self._check("", eqs)
                self.assertEqual(rep["status"], "FAIL", f"expected all-zero FAIL for {z_expr}")
                self.assertTrue(any("字面量 0" in msg for msg in rep["issues"]), rep["issues"])

        # Non-zero expressions MUST NOT be misflagged as zero
        nonzero_exprs = [
            "noEvent(if chassis.x < 1.0 then 0.0 elseif chassis.x < 2.0 then 20.0 else 0.0)",
            "15.0 - 0.0",
            "20.0 * (0.25 - rear.relOmega * rear_radius)",
        ]
        for nz_expr in nonzero_exprs:
            with self.subTest(nonzero_expr=nz_expr):
                eqs = (
                    f"  rear_cmdTorque = {nz_expr};\n"
                    "  front_cmdTorque = 0.0;\n"
                    "  nose_cmdTorque = 0.0;\n"
                    "  noseSlider_cmdS = 0.05;"
                )
                rep = self._check("", eqs)
                self.assertEqual(rep["status"], "PASS", rep["issues"])

        # 3. Inline-bound ai_var reassigned inside when MUST FAIL
        rep_inline_when = self._check(
            "  Real stage = 0.0;",
            "  when chassis.x > 1.0 then\n    stage = 1.0;\n  end when;\n" + self.base_eqs,
        )
        self.assertEqual(rep_inline_when["status"], "FAIL")
        self.assertTrue(any("已在变量区绑定" in msg for msg in rep_inline_when["issues"]), rep_inline_when["issues"])

        # Un-inlined discrete ai_var updated in when/elsewhen MUST PASS
        rep_disc_when = self._check(
            "  discrete Integer stage(start=0);",
            "  when chassis.x > 1.0 then\n    stage = 1;\n  elsewhen chassis.x > 2.5 then\n    stage = 2;\n  end when;\n"
            + self.base_eqs,
        )
        self.assertEqual(rep_disc_when["status"], "PASS", rep_disc_when["issues"])

        # 4. Duplicate scalar ai_var assignment in same non-branch block MUST FAIL
        rep_dup_top = self._check("  Real u;", "  u = 1.0;\n  u = 2.0;\n" + self.base_eqs)
        self.assertEqual(rep_dup_top["status"], "FAIL")
        self.assertTrue(any("重复赋值" in msg for msg in rep_dup_top["issues"]), rep_dup_top["issues"])

        rep_dup_branch = self._check(
            "  Real u;",
            "  if chassis.x > 1.0 then\n    u = 1.0;\n    u = 2.0;\n  else\n    u = 0.0;\n  end if;\n" + self.base_eqs,
        )
        self.assertEqual(rep_dup_branch["status"], "FAIL")

        rep_dup_if_outer = self._check(
            "  Real u;",
            "  if chassis.x > 1.0 then\n    u = 1.0;\n  else\n    u = 0.0;\n  end if;\n  u = 2.0;\n" + self.base_eqs,
        )
        self.assertEqual(rep_dup_if_outer["status"], "FAIL")

        # Legitimate if/elseif/else assigning scalar ai_var once per branch MUST PASS
        rep_valid_if = self._check(
            "  Real u;",
            "  if chassis.x < 1.0 then\n    u = 1.0;\n  elseif chassis.x < 2.0 then\n    u = 2.0;\n  else\n    u = 0.5;\n  end if;\n"
            + self.base_eqs,
        )
        self.assertEqual(rep_valid_if["status"], "PASS", rep_valid_if["issues"])

        # Legitimate array element assignments in same block MUST PASS
        rep_arr_assign = self._check("  Real buf[2];", "  buf[1] = 1.0;\n  buf[2] = 2.0;\n" + self.base_eqs)
        self.assertEqual(rep_arr_assign["status"], "PASS", rep_arr_assign["issues"])

    def test_p1_5_p2_1_p2_2_source_repair_simulate_failure_extra_and_prompt_key(self):
        with tempfile.TemporaryDirectory() as td:
            project, design_id, version = _setup_confirmed_project(Path(td), self.cand)
            _, req = gen.mapping_requirements(project, design_id, version)
            sysml_src = sysml_connections.build_sysml_skeleton(self.cand, req["parameters"])
            bundle_dir, _, report = mba.save_multibody_bundle(
                project,
                design_id,
                req,
                model_name=self.model_name,
                sysml_source=sysml_src,
                control_vars="  Real vRef = 0.25;",
                control_equations=self.base_eqs,
                probe=_make_probe_info(),
                candidate=self.cand,
                request_action="双源码生成",
            )
            self.assertEqual(report["status"], "PASS")
            _, manifest_sha, _ = tools.bound_sources(project, bundle_dir)

            sim_ev = project / "sim_ev"
            sim_ev.mkdir()
            (sim_ev / "simulation.stdout.log").write_text(
                "stdout | warning | Chattering detected around time 3.10..3.11\n", encoding="utf-8"
            )
            with tools.ledger(project, create=True) as conn:
                conn.execute(
                    "INSERT INTO attempts(operation, number, source_sha256, authority_sha256, dependency, started_utc, result) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        "compile", 1, "b" * 64, "c" * 64, 1, "2026-12-02T00:00:00+00:00",
                        json.dumps({
                            "status": "FAIL",
                            "manifest_sha256": manifest_sha,
                            "compiled_terrain_readback": {"status": "FAIL", "extra": ["faces[9]"]},
                        }, ensure_ascii=False),
                    ),
                )
                conn.execute(
                    "INSERT INTO attempts(operation, number, source_sha256, authority_sha256, dependency, started_utc, result) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        "simulate", 1, "b" * 64, "c" * 64, 1, "2026-12-02T00:01:00+00:00",
                        json.dumps({
                            "status": "FAIL",
                            "manifest_sha256": manifest_sha,
                            "evidence_dir": str(sim_ev),
                            "reason": "仿真超时",
                            "process": {"status": "FAIL", "timed_out": True, "error": "TimeoutExpired", "timeout_s": 600.0},
                        }, ensure_ascii=False),
                    ),
                )
                conn.commit()

            failures = source_repair._collect_ledger_failures(project, manifest_sha, "modelica")
            self.assertTrue(any("多余=faces[9]" in f for f in failures), failures)
            self.assertTrue(any("Chattering detected" in f for f in failures), failures)
            self.assertTrue(any("仿真超时" in f for f in failures), failures)

            # Verify _correct_multibody_source uses "上次失败原因" (P2-1) and works on simulate-only failure
            with tools.ledger(project) as conn:
                conn.execute("DELETE FROM attempts WHERE operation='compile'")
                conn.commit()

            captured_bodies: list[dict] = []
            fake_reply = json.dumps({
                "choices": [{
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps({
                            "control_vars": "  Real vRef = 0.25;",
                            "control_equations": self.base_eqs,
                        }, ensure_ascii=False),
                    },
                }],
            }, ensure_ascii=False).encode("utf-8")
            fake_slot = project / "执行记录" / "后续-01"
            fake_slot.mkdir(parents=True, exist_ok=True)

            def _capture_req(_proj, _inp, _req_sha, _action, body):
                captured_bodies.append(body)
                return fake_reply, fake_slot

            with patch.object(source_repair, "load_confirmed_design", return_value={"设计版本": version}), \
                    patch.object(source_repair, "request", side_effect=_capture_req):
                rc = source_repair.correct_source(project, design_id, "modelica", sources=bundle_dir)
            self.assertEqual(rc, 0)
            sent_user = json.loads(captured_bodies[0]["messages"][-1]["content"])
            self.assertIn("上次失败原因", sent_user)
            self.assertNotIn("上次本语言失败", sent_user)
            self.assertTrue(any("Chattering detected" in item for item in sent_user["上次失败原因"]))

    def test_p1_6_check_sources_confirmed_mapping_and_probe_cache_resilience(self):
        import io
        import sys
        from contextlib import redirect_stdout
        from week14 import v13

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            projects_root = tmp / "projects"
            project, design_id, version = _setup_confirmed_project(projects_root, self.cand)
            need, req = gen.mapping(project, design_id, version)
            sysml_src = sysml_connections.build_sysml_skeleton(self.cand, req["parameters"])

            # Create a valid synthetic probe cache dir with 14 passing checks
            planar_bytes = (MODULES / "V13Planar.mo").read_bytes()
            mb_bytes = (MODULES / "V13MultiBody.mo").read_bytes()
            probe_bytes = (MODULES / "V13MultiBodyProbe.mo").read_bytes()
            planar_sha = sha256(planar_bytes).hexdigest()
            mb_sha = sha256(mb_bytes).hexdigest()
            probe_sha = sha256(probe_bytes).hexdigest()
            binding = sha256((planar_sha + mb_sha + probe_sha).encode("ascii")).hexdigest()

            def _populate_cache(cache_dir: Path, csv_bytes: bytes) -> None:
                cache_dir.mkdir(parents=True, exist_ok=True)
                (cache_dir / "V13Planar.mo").write_bytes(planar_bytes)
                (cache_dir / "V13MultiBody.mo").write_bytes(mb_bytes)
                (cache_dir / "V13MultiBodyProbe.mo").write_bytes(probe_bytes)
                exe_path = cache_dir / "model.exe"
                exe_path.write_bytes(b"fake-exe")
                csv_path = cache_dir / "probe_res.csv"
                csv_path.write_bytes(csv_bytes)
                (cache_dir / "compile.result.json").write_bytes(json_bytes({
                    "status": "PASS",
                    "planar_library_sha256": planar_sha,
                    "library_sha256": mb_sha,
                    "probe_sha256": probe_sha,
                    "executable": str(exe_path),
                    "executable_sha256": sha256(b"fake-exe").hexdigest(),
                }))
                (cache_dir / "simulate.result.json").write_bytes(json_bytes({
                    "status": "PASS",
                    "planar_library_sha256": planar_sha,
                    "library_sha256": mb_sha,
                    "probe_sha256": probe_sha,
                    "csv_path": str(csv_path),
                    "csv_sha256": sha256(csv_bytes).hexdigest(),
                    "checks": {f"c{i}": {"pass": True} for i in range(14)},
                }))

            cache_a = tmp / "probe_a"
            _populate_cache(cache_a, b"time,airZ\n0,3.0\n")

            # (a) Manifest has a DIFFERENT probe_csv_sha256 (cross-machine 1-ULP diff) -> PASS
            probe_info = {
                "planar_library_sha256": planar_sha,
                "library_sha256": mb_sha,
                "probe_sha256": probe_sha,
                "csv_sha256": "f" * 64,
                "probe_dir": str(cache_a),
            }
            bundle_dir, _, report = mba.save_multibody_bundle(
                project, design_id, req,
                model_name=self.model_name, sysml_source=sysml_src,
                control_vars="", control_equations=self.base_eqs,
                probe=probe_info, candidate=self.cand,
            )
            self.assertEqual(report["status"], "PASS")
            man, _, contents = tools.bound_sources(project, bundle_dir)
            mba.verified_multibody_bundle(project, bundle_dir, man, self.cand, contents=contents)

            # (b) Tampered CSV file inside probe_dir (does not match sim["csv_sha256"]) -> FAIL
            (cache_a / "probe_res.csv").write_bytes(b"corrupted")
            with self.assertRaisesRegex(ValueError, "CSV"):
                mba.verified_multibody_bundle(project, bundle_dir, man, self.cand, contents=contents)

            # (c) Missing probe_dir falls back to standard cache root
            std_root = tmp / "std_cache_root"
            std_dir = std_root / ("multibody-probe-" + binding[:16])
            _populate_cache(std_dir, b"time,airZ\n0,3.0\n")
            man_missing_dir = json.loads(json.dumps(man))
            man_missing_dir["component_manifest"]["probe_dir"] = str(tmp / "nonexistent_dir")
            with patch.object(mba, "_STANDARD_PROBE_CACHE_ROOT", std_root):
                mba.verified_multibody_bundle(project, bundle_dir, man_missing_dir, self.cand, contents=contents)
                # Corrupted standard cache MUST fail
                (std_dir / "probe_res.csv").write_bytes(b"bad")
                with self.assertRaisesRegex(ValueError, "CSV"):
                    mba.verified_multibody_bundle(project, bundle_dir, man_missing_dir, self.cand, contents=contents)

            # (d) Neither probe_dir nor standard cache exists -> still checks probe_sha256
            empty_root = tmp / "empty_cache_root"
            with patch.object(mba, "_STANDARD_PROBE_CACHE_ROOT", empty_root):
                mba.verified_multibody_bundle(project, bundle_dir, man_missing_dir, self.cand, contents=contents)
                man_bad_probe = json.loads(json.dumps(man_missing_dir))
                man_bad_probe["component_manifest"]["probe_sha256"] = "0" * 64
                with self.assertRaisesRegex(ValueError, "probe_sha256"):
                    mba.verified_multibody_bundle(project, bundle_dir, man_bad_probe, self.cand, contents=contents)

            # (e) v13 check-sources invokes design_tool_server.confirmed_mapping(project, manifest, check_current=True)
            _populate_cache(cache_a, b"time,airZ\n0,3.0\n")
            with patch.object(v13, "PROJECTS", projects_root), \
                    patch.object(v13, "resolve_design_id", return_value=design_id), \
                    patch("design_review.load_confirmed_design", return_value={"设计版本": version}), \
                    patch.object(sys, "argv", ["v13", "check-sources", project.name, "--sources", str(bundle_dir)]):
                out = io.StringIO()
                with redirect_stdout(out):
                    rc_ok = v13.main()
                self.assertEqual(rc_ok, 0, out.getvalue())
                self.assertIn("通用多体装配源码 PASS", out.getvalue())

                # Removing 映射要求.json MUST fail v13 check-sources via confirmed_mapping
                mapping_file = project / "生成条件" / design_id / "映射要求.json"
                mapping_file.unlink()
                rc_fail = v13.main()
                self.assertEqual(rc_fail, 1)

    def test_p2_3_reserved_names_inertia_basis_and_undriven_torque_limit(self):
        # 1. Reserved package/import names rejected in wheel id and control_vars
        for bad_name in ("MB", "Modelica", "V13MultiBody", "V13Planar"):
            with self.subTest(bad_name=bad_name):
                p = _pure_descent_params()
                p["轮组"][0]["id"] = bad_name
                with self.assertRaises(mbm.MultibodyMappingError):
                    mbm.extract_multibody_mapping({"整车候选": _make_candidate(p)})
                rep = self._check(f"  Real {bad_name} = 1.0;", self.base_eqs)
                self.assertEqual(rep["status"], "FAIL")

        # 2. Invalid 俯仰惯量口径 rejected; both legal values pass
        p_bad_basis = _pure_descent_params()
        p_bad_basis["俯仰惯量口径"] = "非法口径"
        with self.assertRaisesRegex(mbm.MultibodyMappingError, "俯仰惯量口径"):
            mbm.extract_multibody_mapping({"整车候选": _make_candidate(p_bad_basis)})
        for good_basis in ("轮组锁定", "不含轮组自转"):
            p_ok = _pure_descent_params()
            p_ok["俯仰惯量口径"] = good_basis
            req_ok = mbm.extract_multibody_mapping({"整车候选": _make_candidate(p_ok)})
            self.assertEqual(req_ok["audit_totals"]["inertiaBasis"], good_basis)

        # 3. Undriven wheel with explicit positive torqueLimit rejected; 0.0 allowed
        p_undriven_bad = _pure_descent_params()
        p_undriven_bad["轮组"][2]["torqueLimit"] = 12.0  # nose has driven=False
        with self.assertRaisesRegex(mbm.MultibodyMappingError, "从动轮"):
            mbm.extract_multibody_mapping({"整车候选": _make_candidate(p_undriven_bad)})

        p_undriven_zero = _pure_descent_params()
        p_undriven_zero["轮组"][2]["torqueLimit"] = 0.0
        req_zero = mbm.extract_multibody_mapping({"整车候选": _make_candidate(p_undriven_zero)})
        self.assertNotIn("nose_torqueLimit", req_zero["parameters"])

    def test_p2_4_generate_multibody_strips_json_fence_and_checks_planar_sha_on_reuse(self):
        with tempfile.TemporaryDirectory() as td:
            proj, did, ver = _setup_confirmed_project(Path(td), self.cand)
            need, req = gen.mapping_requirements(proj, did, ver)
            sysml_ok = sysml_connections.build_sysml_skeleton(self.cand, req["parameters"])
            probe = _make_probe_info()

            # Seed an older 后续-01 slot with matching library_sha256 but STALE planar_library_sha256
            stale_slot = proj / "执行记录" / "后续-01"
            stale_slot.mkdir(parents=True)
            stale_user = {
                "数值与观测": {"design_sha256": did},
                "library_sha256": probe["library_sha256"],
                "planar_library_sha256": "0" * 64,
            }
            stale_payload = json_bytes({
                "messages": [{"role": "user", "content": json.dumps(stale_user, ensure_ascii=False)}],
            })
            (stale_slot / "出站请求.json").write_bytes(stale_payload)
            (stale_slot / "启动.json").write_bytes(json_bytes({
                "动作": "双源码生成",
                "请求SHA256": sha256(stale_payload).hexdigest(),
            }))

            # Fresh reply wrapped in ```json ... ``` fence MUST be accepted cleanly (not reusing stale_slot)
            fenced_payload = json.dumps({
                "model_name": "FencedDemo",
                "sysml": sysml_ok,
                "control_vars": "",
                "control_equations": self.base_eqs,
            }, ensure_ascii=False)
            fenced_reply = json.dumps({
                "choices": [{
                    "finish_reason": "stop",
                    "message": {"content": f"```json\n{fenced_payload}\n```"},
                }],
            }, ensure_ascii=False).encode("utf-8")
            fresh_slot = proj / "执行记录" / "后续-02"
            req_calls = []

            def _fake_req(*args, **kwargs):
                req_calls.append(args)
                fresh_slot.mkdir(parents=True, exist_ok=True)
                return fenced_reply, fresh_slot

            with patch.object(mba, "request", side_effect=_fake_req):
                rc = mba.generate_multibody_assembled(proj, did, ver, req, need=need, probe_info=probe)
            self.assertEqual(rc, 0)
            self.assertEqual(len(req_calls), 1, "stale planar_library_sha256 slot must NOT be reused")

            # Now seed a matching slot with both library_sha256 & planar_library_sha256 -> MUST reuse without calling request
            good_user = {
                "数值与观测": {"design_sha256": did},
                "library_sha256": probe["library_sha256"],
                "planar_library_sha256": probe["planar_library_sha256"],
            }
            good_payload = json_bytes({
                "messages": [{"role": "user", "content": json.dumps(good_user, ensure_ascii=False)}],
            })
            good_req_sha = sha256(good_payload).hexdigest()
            (fresh_slot / "出站请求.json").write_bytes(good_payload)
            (fresh_slot / "启动.json").write_bytes(json_bytes({
                "动作": "双源码生成",
                "请求SHA256": good_req_sha,
            }))
            with patch.object(mba, "read_response", return_value=fenced_reply), \
                    patch.object(mba, "request", side_effect=AssertionError("matching slot should be reused")):
                rc2 = mba.generate_multibody_assembled(proj, did, ver, req, need=need, probe_info=probe)
            self.assertEqual(rc2, 0)

    def test_m5_p1_4_multibody_control_prompts_include_rim_speed_and_full_torque(self):
        for prompt_name, prompt_text in (
            ("MULTIBODY_DUAL_SYSTEM", mba.MULTIBODY_DUAL_SYSTEM),
            ("MULTIBODY_MODELICA_REPAIR_SYSTEM", mba.MULTIBODY_MODELICA_REPAIR_SYSTEM),
        ):
            with self.subTest(prompt=prompt_name):
                for phrase in (
                    "<wid>.omegaCW * <wid>_radius",
                    "独立反馈与限速",
                    "悬空轮",
                    "<wid>_torqueLimit",
                    "完整额定扭矩上限",
                    "无故打折",
                ):
                    self.assertIn(phrase, prompt_text)


if __name__ == "__main__":
    unittest.main()
