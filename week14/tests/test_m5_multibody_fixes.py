"""M5.2 多体路由与物理修补（P0-0 / P0-1 / P0-2 / P1-5 / P1-6 / P1-7a）正负例回归单测（0 API）。"""

from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
import json
import math
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from week14 import (
    component_assembly as ca,
    design_contract as contract,
    design_generation as gen,
    design_tools as tools,
    design_trajectory as traj,
    multibody_assembly as mba,
    multibody_mapping as mbm,
    multibody_schema as schema,
    multibody_trajectory as mb_traj,
    sysml_connections,
    terrain_mapping,
)
from week14.component_budget import MODULES
from week14.design_request import json_bytes
from week14.tests.test_design_contract import _entry, _field, _reply
from week14.tests.test_multibody_assembly import (
    _make_candidate,
    _make_probe_info,
    _setup_confirmed_project,
    _telescopic_params,
)
from week14.tests.test_multibody_trajectory import build_multibody_fixture
from week14.tests.test_planar_mapping import fixture as planar_fixture


def _build_planar_version_with_custom_terrain(
    *,
    terrain_override: dict | None = None,
    extra_structured: dict | None = None,
) -> tuple[dict, dict, list[float], list[float]]:
    """构造经典 V13Planar 6 轮固定鼻轮确认设计，并在入模数值参数中附加等价自定义折线地形。"""
    version, snapshot = planar_fixture()
    # 先用经典平面映射算出准确 10 立面 / 11 高程镜像折线
    base_spec = gen.mapping_requirements
    del base_spec
    from week14.planar_mapping import extract_planar_mapping

    pm = extract_planar_mapping(version, snapshot)
    geom = traj.geometry_from(pm["parameters"])
    faces = list(geom["terrain_faces_m"])
    levels = list(geom["terrain_levels_m"])

    structured = {
        "俯仰惯量口径": "轮组锁定",
        "bodyMass": 51.0,
        "pitchInertia": 16.0,
        "radiusMain": 0.16,
        "radiusNose": 0.10,
        "axleXNose": 0.45,
        "axleZNose": 0.09,
        "axleXFront": 0.18,
        "axleZFront": 0.0,
        "axleXRear": -0.21,
        "axleZRear": 0.0,
        "wheelInertiaNose": 0.03,
        "wheelInertiaMain": 0.223,
        "torqueLimitMain": 27.0,
        "torqueLimitNose": 9.0,
        "speedTarget": 0.33,
        "speedScale": 0.25,
        "contactK": 18500.0,
        "contactC": 750.0,
        "frictionMu": 0.61,
        "slipScale": 0.007,
        "gravity": 9.8,
        "bodyDamping": 20.0,
        "pitchDamping": 14.0,
        "initialBodyX": 0.0,
        "initialBodyZ": 0.163,
        "stop_time_s": 80.0,
        "output_interval_s": 0.02,
        "max_step_s": 0.004,
        "tolerance": 2e-6,
        "求解器": "DASSL",
        "地形": terrain_override if terrain_override is not None else {
            "类型": "自定义折线",
            "faces": faces,
            "levels": levels,
        },
    }
    if extra_structured:
        structured.update(extra_structured)
    version["整车候选"]["入模数值参数"] = structured
    return version, snapshot, faces, levels


def _make_flat_multibody_params(*, terrain: dict | None = None, step_count: int | None = None) -> dict:
    params: dict = {
        "俯仰惯量口径": "轮组锁定",
        "bodyMass": 32.0,
        "pitchInertia": 1.9,
        "initialBodyX": 0.0,
        "initialBodyZ": 0.12,
        "轮组": [
            {
                "id": "front",
                "名称": "前主轮",
                "挂载点": "车架",
                "dx": 0.22,
                "dz": 0.0,
                "radius": 0.12,
                "wheelInertia": 0.015,
                "driven": True,
                "torqueLimit": 30.0,
                "wheelMass": 1.2,
            },
            {
                "id": "rear",
                "名称": "后主轮",
                "挂载点": "车架",
                "dx": -0.22,
                "dz": 0.0,
                "radius": 0.12,
                "wheelInertia": 0.015,
                "driven": True,
                "torqueLimit": 30.0,
                "wheelMass": 1.2,
            },
        ],
        "contactK": 6.0e4,
        "contactC": 1200.0,
        "frictionMu": 0.85,
        "gravity": 9.81,
        "stop_time_s": 10.0,
        "output_interval_s": 0.01,
        "max_step_s": 0.002,
        "tolerance": 1e-6,
        "求解器": "DASSL",
    }
    if terrain is not None:
        params["地形"] = terrain
    if step_count is not None:
        params["stepCount"] = step_count
    return params


class P00PlanarCustomTerrainRoutingTests(unittest.TestCase):
    """P0-0：经典 6 轮固定鼻轮 + 仅含结构化「地形」路由回归与防静默降级/丢地形测试。"""

    def _run_mapping(self, tmp: Path, version: dict, snapshot: dict) -> tuple[str, dict]:
        proj = tmp / "proj"
        input_id = "a" * 64
        design_id = "b" * 64
        version = deepcopy(version)
        version["输入记录"] = input_id
        rec_dir = proj / "读表记录" / input_id
        rec_dir.mkdir(parents=True)
        (rec_dir / "设计输入.json").write_bytes(json_bytes(snapshot))
        return gen.mapping_requirements(proj, design_id, version)

    def test_classic_planar_with_equivalent_custom_terrain_routes_to_v13planar_losslessly(self):
        version, snapshot, expected_faces, expected_levels = _build_planar_version_with_custom_terrain()
        with tempfile.TemporaryDirectory() as td:
            _, req = self._run_mapping(Path(td), version, snapshot)
        self.assertEqual(req["mapping_schema"], "confirmed_planar_v1")
        self.assertTrue(gen.supports_planar_component(req))
        self.assertFalse(gen.supports_multibody_component(req))

        # 核查 downstream geometry_from & terrain_mapping 完整保留该折线，零误差丢失
        geom = traj.geometry_from(req["parameters"])
        self.assertEqual(len(geom["terrain_faces_m"]), len(expected_faces))
        self.assertEqual(len(geom["terrain_levels_m"]), len(expected_levels))
        for got, exp in zip(geom["terrain_faces_m"], expected_faces):
            self.assertAlmostEqual(got, exp, places=12)
        for got, exp in zip(geom["terrain_levels_m"], expected_levels):
            self.assertAlmostEqual(got, exp, places=12)

        # 验证 terrain_mapping.map_terrain 同样可无损映射该参数集
        p = req["parameters"]
        wrapper = "\n".join([
            "within;",
            "model V13AssembledVehicle",
            f"  parameter Integer stepCount = {p['stepCount']};",
            f"  parameter Real stepRise = {p['stepRise']};",
            f"  parameter Real stepRun = {p['stepRun']};",
            f"  parameter Real lastRise19 = {p['lastRise19']};",
            f"  parameter Real lastRise20 = {p['lastRise20']};",
            f"  parameter Real gap19 = {p['gap19']};",
            f"  parameter Real gap20 = {p['gap20']};",
            f"  parameter Real firstRiserX = {p['firstRiserX']};",
            f"  parameter Real downEntryX = {p['downEntryX']};",
            "  V13Planar.Vehicle v(",
            "    nFaces = 2*stepCount,",
            "    terrainFaces = V13Planar.mirrorFaces(firstRiserX, cat(1, fill(stepRun, stepCount - 3), {gap19, gap20}), downEntryX),",
            "    terrainLevels = V13Planar.mirrorLevels(cat(1, fill(stepRise, stepCount - 2), {lastRise19, lastRise20}))",
            "  );",
            "end V13AssembledVehicle;",
        ]).encode("utf-8")
        _, changes = terrain_mapping.map_terrain(wrapper, p)
        self.assertEqual(changes["dimensions"]["nFaces"], len(expected_faces))
        self.assertAlmostEqual(changes["endpoints_m"]["first_riser_x"], expected_faces[0], places=12)
        self.assertAlmostEqual(changes["endpoints_m"]["last_descent_riser_x"], expected_faces[-1], places=12)

    def test_mismatched_custom_terrain_on_planar_design_refuses_silent_loss(self):
        version, snapshot, faces, levels = _build_planar_version_with_custom_terrain()
        bad_levels = list(levels)
        bad_levels[3] += 0.05  # 篡改第 3 级台阶高度，偏离 V13Planar 镜像折线
        version["整车候选"]["入模数值参数"]["地形"] = {
            "类型": "自定义折线",
            "faces": faces,
            "levels": bad_levels,
        }
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaisesRegex(mbm.MultibodyMappingError, "不一致"):
                self._run_mapping(Path(td), version, snapshot)

    def test_mechanism_or_empty_wheels_or_nonplanar_terrain_still_raises_multibody_error(self):
        # 1. 即使满足平面字段，只要存在「机构」却缺非空「轮组」，必须拒绝静默降级
        ver_mech, snap_mech, _, _ = _build_planar_version_with_custom_terrain(
            extra_structured={"机构": [{
                "id": "lift1", "类型": "直线伸缩", "挂载点": "车架",
                "dx": 0.4, "dz": 0.05, "sMin": 0.0, "sMax": 0.1, "maxForce": 200.0, "maxSpeed": 0.15,
            }]}
        )
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaisesRegex(mbm.MultibodyMappingError, "轮组"):
                self._run_mapping(Path(td), ver_mech, snap_mech)

        # 2. 空「轮组」[] + 地形 -> 拒绝降级
        ver_empty_w, snap_empty_w, _, _ = _build_planar_version_with_custom_terrain(
            extra_structured={"轮组": []}
        )
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaisesRegex(mbm.MultibodyMappingError, "轮组"):
                self._run_mapping(Path(td), ver_empty_w, snap_empty_w)

        # 3. 非平面构型仅含「地形」无「轮组」-> 拒绝静默降级至 confirmed_generic_v1
        non_planar = _make_candidate({
            "bodyMass": 40.0,
            "地形": {"类型": "纯上", "firstRiserX": 1.0, "stepCount": 3, "stepRise": 0.16, "stepRun": 0.28},
        })
        with tempfile.TemporaryDirectory() as td:
            proj, did, ver = _setup_confirmed_project(Path(td), non_planar)
            with self.assertRaises(mbm.MultibodyMappingError):
                gen.mapping_requirements(proj, did, ver)


class P01ZeroStepFlatGroundTests(unittest.TestCase):
    """P0-1：零台阶纯平地 nFaces=0 契约、映射、提示词与爬楼防静默退化测试。"""

    def _reply_with_step_count(self, step_count_val: int) -> tuple[dict, list[dict]]:
        cand, entries = _reply()
        entries[0].update({
            contract.FIELD_KEYS["field"]: "连续台阶数",
            contract.FIELD_KEYS["unit"]: "级",
            contract.FIELD_KEYS["option"]: None,
            contract.FIELD_KEYS["value"]: step_count_val,
            contract.FIELD_KEYS["state"]: "用户锁定",
        })
        cand["字段清单"][0].update({
            "字段名": "连续台阶数",
            "用户原值": step_count_val,
            "候选值": step_count_val,
            "单位": "级",
            "来源类别": "用户给定",
        })
        return cand, entries

    def test_flat_terrain_variants_normalize_to_nfaces_0_and_allow_stepcount_omitted_or_zero(self):
        variants = (
            ("type_flat_default_z", {"类型": "平地"}, 0.0, None),
            ("type_flat_custom_z", {"类型": "平地", "z": 0.15}, 0.15, 0),
            ("custom_polyline_empty", {"类型": "自定义折线", "faces": [], "levels": [0.0]}, 0.0, None),
            ("custom_polyline_empty_sc0", {"类型": "自定义折线", "faces": [], "levels": [0.0]}, 0.0, 0),
        )
        for label, terrain, exp_z, sc in variants:
            with self.subTest(case=label):
                prof = schema.evaluate_terrain_profile(terrain)
                self.assertEqual(prof["faces"], [])
                self.assertEqual(prof["levels"], [exp_z])
                self.assertEqual(prof["step_count"], 0)

                cand, entries = self._reply_with_step_count(0)
                params = _make_flat_multibody_params(terrain=terrain, step_count=sc)
                params["initialBodyZ"] = exp_z + 0.12
                cand["入模数值参数"] = params
                self.assertEqual(contract.assess_design(cand, entries), {"状态": "可供审阅", "缺项": []})

                req = mbm.extract_multibody_mapping({"整车候选": cand})
                self.assertEqual(req["terrain_arrays"]["nFaces"], 0)
                self.assertEqual(req["terrain_arrays"]["faces"], [])
                self.assertEqual(req["terrain_arrays"]["levels"], [exp_z])
                self.assertEqual(req["terrain_arrays"]["terrain_type"], "平地")
                self.assertEqual(req["parameters"]["nFaces"], 0)
                self.assertAlmostEqual(req["parameters"]["terrainStartZ"], exp_z)

                skel = mba.build_multibody_skeleton(req, "FlatTestCar")
                self.assertIn("parameter Real faces[0] = fill(0.0, 0);", skel)
                self.assertIn(f"parameter Real levels[1] = {{{repr(float(exp_z))}}};", skel)

        # 审阅摘要安全渲染平地类型
        rows = schema.format_model_param_rows(
            _make_flat_multibody_params(terrain={"类型": "平地", "z": 0.0}),
            contract.MODEL_PARAM_SPEC,
        )
        self.assertTrue(any(k == "地形摘要" and "平地" in str(v) and "0 个立面" in str(v) for k, v in rows))

    def test_climbing_table_strictly_rejects_stepcount_zero_and_flat_degradation(self):
        # 1. 原表连续台阶数 = 5 + stepCount=0 -> 拒绝
        cand_sc0, entries_sc0 = self._reply_with_step_count(5)
        cand_sc0["入模数值参数"] = _make_flat_multibody_params(terrain={"类型": "平地"}, step_count=0)
        res_sc0 = contract.assess_design(cand_sc0, entries_sc0)
        self.assertEqual(res_sc0["状态"], "设计待澄清")
        self.assertTrue(any("stepCount" in m or "连续台阶数" in m for m in res_sc0["缺项"]), res_sc0["缺项"])
        with self.assertRaises(mbm.MultibodyMappingError):
            mbm.extract_multibody_mapping({"整车候选": cand_sc0})

        # 2. 原表连续台阶数 = 5 + 显式平地地形（即使省略 stepCount）-> 拒绝
        for flat_t in ({"类型": "平地"}, {"类型": "自定义折线", "faces": [], "levels": [0.0]}):
            with self.subTest(flat_terrain=flat_t):
                cand_f, entries_f = self._reply_with_step_count(5)
                cand_f["入模数值参数"] = _make_flat_multibody_params(terrain=flat_t)
                res_f = contract.assess_design(cand_f, entries_f)
                self.assertEqual(res_f["状态"], "设计待澄清")
                self.assertTrue(any("连续台阶数" in m for m in res_f["缺项"]), res_f["缺项"])
                with self.assertRaises(mbm.MultibodyMappingError):
                    mbm.extract_multibody_mapping({"整车候选": cand_f})

        # 3. 原表连续台阶数 = 5 + 省略「地形」且无完整楼梯标量 -> 禁止静默退化为平地
        cand_omit, entries_omit = self._reply_with_step_count(5)
        cand_omit["入模数值参数"] = _make_flat_multibody_params(terrain=None)
        res_omit = contract.assess_design(cand_omit, entries_omit)
        self.assertEqual(res_omit["状态"], "设计待澄清")
        self.assertTrue(any("静默退化为平地" in m for m in res_omit["缺项"]), res_omit["缺项"])
        with self.assertRaisesRegex(mbm.MultibodyMappingError, "静默退化为平地"):
            mbm.extract_multibody_mapping({"整车候选": cand_omit})

        # 4. stepCount=0 但未显式提供平地「地形」（或提供楼梯地形）-> 拒绝
        cand_no_t, entries_no_t = self._reply_with_step_count(0)
        cand_no_t["入模数值参数"] = _make_flat_multibody_params(terrain=None, step_count=0)
        res_no_t = contract.assess_design(cand_no_t, entries_no_t)
        self.assertEqual(res_no_t["状态"], "设计待澄清")
        self.assertTrue(any("stepCount" in m for m in res_no_t["缺项"]), res_no_t["缺项"])
        with self.assertRaises(mbm.MultibodyMappingError):
            mbm.extract_multibody_mapping({"整车候选": cand_no_t})

        # 5. stepCount 为负数或小数 -> 拒绝
        for bad_sc in (-1, 0.5):
            with self.subTest(bad_sc=bad_sc):
                cand_bad_sc, entries_bad_sc = self._reply_with_step_count(0)
                cand_bad_sc["入模数值参数"] = _make_flat_multibody_params(terrain={"类型": "平地"}, step_count=bad_sc)
                res_bad_sc = contract.assess_design(cand_bad_sc, entries_bad_sc)
                self.assertEqual(res_bad_sc["状态"], "设计待澄清")
                self.assertTrue(any("stepCount" in m for m in res_bad_sc["缺项"]), res_bad_sc["缺项"])

    def test_prompts_document_flat_ground_clarification_exemption_and_terrain_format(self):
        rules_text = (ROOT / "prompts" / "规格补全规则.txt").read_text(encoding="utf-8")
        for text in (rules_text, contract.REPLY_FORMAT):
            self.assertIn("连续台阶数=0", text)
            self.assertIn("豁免", text)
            self.assertIn('"类型": "平地"', text)
            self.assertIn('"faces": [], "levels": [0.0]', text)
            self.assertIn("stepCount", text)


class P02ElevatedActiveNoseWheelRoleTests(unittest.TestCase):
    """P0-2：高置固定主动鼻轮划归 aux_wheels、显式角色尊重、4 轮/全着地不误伤与高度差联动测试。"""

    def test_elevated_fixed_active_nose_wheel_classified_as_aux_and_completes_when_suspended(self):
        # Asym2 风格 6 轮车：三组均挂接 chassis 且 driven=True，但 nose 轮底高于主轮底 0.12 m (> 0.02 m)
        wheels = [
            {"id": "nose", "name": "高置固定主动鼻轮", "mount": "chassis", "driven": True,
             "dx": 0.54, "dz": 0.07, "radius": 0.07, "torque_limit": 17.0},
            {"id": "front", "name": "前主轮组", "mount": "chassis", "driven": True,
             "dx": 0.22, "dz": 0.0, "radius": 0.12, "torque_limit": 40.0},
            {"id": "rear", "name": "后主轮组", "mount": "chassis", "driven": True,
             "dx": -0.23, "dz": 0.0, "radius": 0.12, "torque_limit": 40.0},
        ]
        faces = [1.0, 1.32, 1.64]
        levels = [0.0, 0.12, 0.24, 0.36]
        manifest, rows = build_multibody_fixture(
            terrain_type="纯上", faces=faces, levels=levels, wheels=wheels,
            stop_time_s=15.0, dt=0.1, x_start=0.2, x_end=2.8,
            extra_params={"initialBodyZ": 0.12},
        )
        # 模拟平地/末级自然悬空：令 nose 全程无竖向接触支撑且轮心高于前主轮 0.07 m
        for r in rows:
            r["nose_z"] = r["front_z"] + 0.07
            r["nose_contactUp"] = 0.0
            r["nose_contactNormal"] = 0.0
            r["nose_supportStep"] = 0.0
            r["nose_topSupport"] = 0.0
            r["nose_compression"] = 0.0
            r["nose_compressionRatio"] = 0.0

        report = traj.interpret(rows, manifest, [])
        self.assertEqual(report["analysis_status"], "PASS")
        self.assertEqual(report["wheels"]["main_wheel_ids"], ["front", "rear"])
        self.assertEqual(report["wheels"]["auxiliary_wheel_ids"], ["nose"])
        self.assertEqual(report["wheels"]["main_selection_rule"], "chassis_driven_grounded")
        self.assertTrue(report["events"]["ascent"]["completed"])
        self.assertEqual(report["task"]["conclusion"], "完成")

        # --topic 高度差自动选 nose - front（aux - frontMain）
        hd_ans = traj.follow_up(report, "高度差", None)
        self.assertEqual(hd_ans["height_difference"]["status"], "已汇总")
        self.assertEqual(hd_ans["height_difference"]["pair"], "nose - front")
        self.assertAlmostEqual(hd_ans["height_difference"]["minimum"]["value"], 0.07, places=6)

    def test_elevated_active_wheel_without_nose_name_and_rear_elevated_aux_height_diff(self):
        # 即使不叫 nose/aux，只要高出最低着地轮底面 > 0.02 m 仍准确划归 aux_wheels
        wheels = [
            {"id": "wRearAux", "name": "后置防倾高轮", "mount": "chassis", "driven": True,
             "dx": -0.48, "dz": 0.06, "radius": 0.08, "torque_limit": 12.0},
            {"id": "wFront", "name": "前主轮", "mount": "chassis", "driven": True,
             "dx": 0.20, "dz": 0.0, "radius": 0.12, "torque_limit": 35.0},
            {"id": "wRear", "name": "后主轮", "mount": "chassis", "driven": True,
             "dx": -0.20, "dz": 0.0, "radius": 0.12, "torque_limit": 35.0},
        ]
        manifest, rows = build_multibody_fixture(
            terrain_type="平地", faces=[], levels=[0.0], wheels=wheels,
            stop_time_s=6.0, dt=0.1, x_start=0.0, x_end=1.5,
            extra_params={"initialBodyZ": 0.12},
        )
        for r in rows:
            r["wRearAux_z"] = r["wFront_z"] + 0.06
        report = traj.interpret(rows, manifest, [])
        self.assertEqual(report["wheels"]["main_wheel_ids"], ["wFront", "wRear"])
        self.assertEqual(report["wheels"]["auxiliary_wheel_ids"], ["wRearAux"])
        # 后置高置辅助轮：高度差自动选 aux - frontMain
        self.assertEqual(report["credibility"]["height_difference_m"]["pair"], "wRearAux - wFront")

    def test_two_driven_wheels_and_all_grounded_multiaxle_remain_all_main(self):
        # 1. 纯 4 轮（仅 2 组 chassis 主动轮）：即使轮径/dz 不同也不误拆
        wheels_4 = [
            {"id": "front", "name": "前轮", "mount": "chassis", "driven": True,
             "dx": 0.22, "dz": 0.03, "radius": 0.10, "torque_limit": 30.0},
            {"id": "rear", "name": "后轮", "mount": "chassis", "driven": True,
             "dx": -0.22, "dz": 0.0, "radius": 0.12, "torque_limit": 30.0},
        ]
        m4, r4 = build_multibody_fixture(
            terrain_type="平地", faces=[], levels=[0.0], wheels=wheels_4,
            stop_time_s=5.0, dt=0.1, x_start=0.0, x_end=1.0,
            extra_params={"initialBodyZ": 0.12},
        )
        rep4 = traj.interpret(r4, m4, [])
        self.assertEqual(rep4["wheels"]["main_wheel_ids"], ["front", "rear"])
        self.assertEqual(rep4["wheels"]["auxiliary_wheel_ids"], [])
        self.assertEqual(rep4["wheels"]["main_selection_rule"], "chassis_driven")

        # 2. 全着地 6 轮车（3 组均着地，底面等高）：全部保持为 main_wheels
        wheels_6_flat = [
            {"id": "w1", "name": "前主轮", "mount": "chassis", "driven": True,
             "dx": 0.30, "dz": 0.0, "radius": 0.12, "torque_limit": 30.0},
            {"id": "w2", "name": "中主轮", "mount": "chassis", "driven": True,
             "dx": 0.0, "dz": 0.0, "radius": 0.12, "torque_limit": 30.0},
            {"id": "w3", "name": "后主轮", "mount": "chassis", "driven": True,
             "dx": -0.30, "dz": 0.0, "radius": 0.12, "torque_limit": 30.0},
        ]
        m6, r6 = build_multibody_fixture(
            terrain_type="平地", faces=[], levels=[0.0], wheels=wheels_6_flat,
            stop_time_s=5.0, dt=0.1, x_start=0.0, x_end=1.0,
            extra_params={"initialBodyZ": 0.12},
        )
        rep6 = traj.interpret(r6, m6, [])
        self.assertEqual(rep6["wheels"]["main_wheel_ids"], ["w1", "w2", "w3"])
        self.assertEqual(rep6["wheels"]["auxiliary_wheel_ids"], [])
        self.assertEqual(rep6["wheels"]["main_selection_rule"], "chassis_driven")

    def test_explicit_wheel_role_forwarded_by_mapping_and_respected_by_trajectory(self):
        params = _make_flat_multibody_params(terrain={"类型": "平地"})
        params["轮组"].insert(0, {
            "id": "midAux",
            "名称": "低置辅助支轮",
            "角色": "辅助轮",
            "挂载点": "车架",
            "dx": 0.40,
            "dz": 0.0,
            "radius": 0.12,
            "wheelInertia": 0.008,
            "driven": True,
            "torqueLimit": 15.0,
            "wheelMass": 0.8,
        })
        cand, entries = _reply()
        cand["入模数值参数"] = params
        self.assertEqual(contract.assess_design(cand, entries), {"状态": "可供审阅", "缺项": []})
        req = mbm.extract_multibody_mapping({"整车候选": cand})
        role_by_id = {w["id"]: w.get("role") for w in req["multibody_spec"]["wheels"]}
        self.assertEqual(role_by_id["midAux"], "auxiliary")

        # 即使轮底与主轮等高，显式 role="auxiliary" 仍被尊重
        manifest, rows = build_multibody_fixture(
            terrain_type="平地", faces=[], levels=[0.0],
            wheels=[
                {"id": "midAux", "name": "低置辅助支轮", "mount": "chassis", "driven": True,
                 "dx": 0.40, "dz": 0.0, "radius": 0.12, "torque_limit": 15.0},
                {"id": "front", "name": "前主轮", "mount": "chassis", "driven": True,
                 "dx": 0.22, "dz": 0.0, "radius": 0.12, "torque_limit": 30.0},
                {"id": "rear", "name": "后主轮", "mount": "chassis", "driven": True,
                 "dx": -0.22, "dz": 0.0, "radius": 0.12, "torque_limit": 30.0},
            ],
            stop_time_s=4.0, dt=0.1, x_start=0.0, x_end=1.0,
            extra_params={"initialBodyZ": 0.12},
        )
        manifest["multibody_spec"]["wheels"][0]["role"] = "auxiliary"
        rep = traj.interpret(rows, manifest, [])
        self.assertEqual(rep["wheels"]["main_wheel_ids"], ["front", "rear"])
        self.assertEqual(rep["wheels"]["auxiliary_wheel_ids"], ["midAux"])
        self.assertEqual(rep["wheels"]["main_selection_rule"], "chassis_driven_explicit_aux")


class P15VariableStepNominalBoundsTests(unittest.TestCase):
    """P1-5：不等阶楼梯顶层标称 stepRise/stepRun 与表内标称值不再矛盾死锁。"""

    def _variable_step_candidate(
        self,
        *,
        terrain: dict,
        table_rise_mm: float = 150.0,
        table_run_mm: float = 280.0,
        top_rise: float | None = None,
        top_run: float | None = None,
    ) -> tuple[dict, list[dict]]:
        cand, entries = _reply()
        entries = [
            _entry(8, "台阶高度", table_rise_mm, "用户已给"),
            _entry(9, "踏步深度", table_run_mm, "用户已给"),
        ]
        entries[0][contract.FIELD_KEYS["unit"]] = "mm"
        entries[1][contract.FIELD_KEYS["unit"]] = "mm"
        cand["字段清单"] = [
            _field(entries[0], table_rise_mm, "mm", "用户给定", "标称级高", "地形参考"),
            _field(entries[1], table_run_mm, "mm", "用户给定", "标称踏深", "地形参考"),
        ]
        cand["适用条件与未知"] = []
        params = _make_flat_multibody_params(terrain=terrain)
        if top_rise is not None:
            params["stepRise"] = top_rise
        if top_run is not None:
            params["stepRun"] = top_run
        cand["入模数值参数"] = params
        return cand, entries

    def test_variable_step_omitted_or_in_range_or_table_nominal_passes(self):
        var_terrain = {
            "类型": "纯上",
            "firstRiserX": 1.0,
            "rises": [0.12, 0.16, 0.18],
            "gaps": [0.24, 0.30],
        }
        # 1. 省略顶层 stepRise/stepRun
        c1, e1 = self._variable_step_candidate(terrain=var_terrain)
        self.assertEqual(contract.assess_design(c1, e1), {"状态": "可供审阅", "缺项": []})
        mbm.extract_multibody_mapping({"整车候选": c1})

        # 2. 顶层给出表内标称值 0.15 / 0.28（虽非数组元素但落在 [min, max] 且等于表内值）
        c2, e2 = self._variable_step_candidate(terrain=var_terrain, top_rise=0.15, top_run=0.28)
        self.assertEqual(contract.assess_design(c2, e2), {"状态": "可供审阅", "缺项": []})
        mbm.extract_multibody_mapping({"整车候选": c2})

        # 3. 顶层给出变阶数组内的极值 0.12 / 0.24（与表内标称 0.15 / 0.28 不同但在 [min, max] 内）-> 不制造死锁
        c3, e3 = self._variable_step_candidate(terrain=var_terrain, top_rise=0.12, top_run=0.24)
        self.assertEqual(contract.assess_design(c3, e3), {"状态": "可供审阅", "缺项": []})
        mbm.extract_multibody_mapping({"整车候选": c3})

        # 4. 顶层给出与表内标称一致的值（即使变阶数组整体偏高 [0.16, 0.20]）-> 放行
        high_var = {"类型": "纯上", "firstRiserX": 1.0, "rises": [0.16, 0.18, 0.20], "gaps": [0.29, 0.32]}
        c4, e4 = self._variable_step_candidate(terrain=high_var, table_rise_mm=150.0, table_run_mm=280.0, top_rise=0.15, top_run=0.28)
        self.assertEqual(contract.assess_design(c4, e4), {"状态": "可供审阅", "缺项": []})

        # 5. 双向非对称变阶同样放行区间内顶层标称值
        asym_t = {
            "类型": "双向非对称", "firstRiserX": 1.0, "landingRun": 1.2,
            "upRises": [0.12, 0.18], "upGaps": [0.25],
            "downDrops": [0.14, 0.16], "downGaps": [0.30],
        }
        c5, e5 = self._variable_step_candidate(terrain=asym_t, top_rise=0.15, top_run=0.28)
        self.assertEqual(contract.assess_design(c5, e5), {"状态": "可供审阅", "缺项": []})

    def test_out_of_range_variable_step_and_mismatched_uniform_step_still_blocked(self):
        var_terrain = {"类型": "纯上", "firstRiserX": 1.0, "rises": [0.12, 0.16, 0.18], "gaps": [0.24, 0.30]}
        c_bad, e_bad = self._variable_step_candidate(terrain=var_terrain, top_rise=0.35, top_run=0.50)
        res_bad = contract.assess_design(c_bad, e_bad)
        self.assertEqual(res_bad["状态"], "设计待澄清")
        joined = "\n".join(res_bad["缺项"])
        self.assertIn("stepRise", joined)
        self.assertIn("stepRun", joined)

        # 等阶楼梯仍严格拦截不一致
        uni_terrain = {"类型": "纯上", "firstRiserX": 1.0, "stepCount": 3, "stepRise": 0.15, "stepRun": 0.28}
        c_uni, e_uni = self._variable_step_candidate(terrain=uni_terrain, top_rise=0.16, top_run=0.28)
        res_uni = contract.assess_design(c_uni, e_uni)
        self.assertEqual(res_uni["状态"], "设计待澄清")
        self.assertTrue(any("stepRise" in m for m in res_uni["缺项"]), res_uni["缺项"])

        # 提示词明确不等阶可省略顶层 stepRise/stepRun
        self.assertIn("不等阶", contract.REPLY_FORMAT)
        self.assertIn("省略顶层 `stepRise`/`stepRun`", contract.REPLY_FORMAT)


class P16CompositeDissipationToleranceTests(unittest.TestCase):
    """P1-6：耗散能单调性采用绝对+比例复合容差，避免刚性接触 DASSL 密输出抖动误杀。"""

    def _flat_fixture(self) -> tuple[dict, list[dict[str, float]]]:
        wheels = [
            {"id": "front", "name": "前轮", "mount": "chassis", "driven": True, "dx": 0.2, "radius": 0.1, "torque_limit": 30.0},
            {"id": "rear", "name": "后轮", "mount": "chassis", "driven": True, "dx": -0.2, "radius": 0.1, "torque_limit": 30.0},
        ]
        return build_multibody_fixture(
            terrain_type="平地", faces=[], levels=[0.0], wheels=wheels,
            stop_time_s=10.0, dt=0.1, x_start=0.0, x_end=2.0,
        )

    def test_stiff_contact_dense_output_jitter_within_composite_tolerance_passes(self):
        manifest, rows = self._flat_fixture()
        # 复现刚性接触实况：累计耗散升至 478.84 J，局部出现 1.12e-4 J（相对 2.34e-7）插值抖动
        n = len(rows)
        for i, r in enumerate(rows):
            d_val = 478.84 * (i / (n - 1))
            if i == n - 2:
                d_val = 478.84
            elif i == n - 1:
                d_val = 478.84 - 1.12e-4
            r["dissipatedEnergy"] = d_val
            r["driveWork"] = (r["mechanicalEnergy"] - rows[0]["mechanicalEnergy"]) + d_val

        report = traj.interpret(rows, manifest, [])
        self.assertEqual(report["analysis_status"], "PASS", report["credibility"]["problems"])
        self.assertEqual(report["credibility"]["status"], "通过")
        energy = report["credibility"]["energy"]
        self.assertTrue(energy["dissipation_non_decreasing"])
        self.assertTrue(energy["dissipation_non_negative"])
        self.assertAlmostEqual(energy["max_dissipation_drop_from_peak_J"], 1.12e-4, places=9)
        self.assertAlmostEqual(energy["peak_dissipated_energy_J"], 478.84, places=6)
        self.assertAlmostEqual(energy["dissipation_drop_tolerance_J"], 478.84 * 1e-5, places=9)
        self.assertEqual(report["criteria"]["dissipation_drop_relative_tolerance"], 1e-5)

    def test_true_dissipation_drop_and_negative_dissipation_still_fail_credibility(self):
        # 1. 超过复合容差（峰值 478.84 J -> 容差 4.7884e-3 J，实降 0.01 J）-> 判证据不足并报告实际容差
        manifest, rows = self._flat_fixture()
        n = len(rows)
        for i, r in enumerate(rows):
            d_val = 478.84 * (i / (n - 1))
            if i == n - 2:
                d_val = 478.84
            elif i == n - 1:
                d_val = 478.84 - 0.01
            r["dissipatedEnergy"] = d_val
            r["driveWork"] = (r["mechanicalEnergy"] - rows[0]["mechanicalEnergy"]) + d_val

        rep_drop = traj.interpret(rows, manifest, [])
        self.assertEqual(rep_drop["analysis_status"], "EVIDENCE_INSUFFICIENT")
        self.assertFalse(rep_drop["credibility"]["energy"]["dissipation_non_decreasing"])
        self.assertTrue(
            any("容差" in p and "峰值" in p for p in rep_drop["credibility"]["problems"]),
            rep_drop["credibility"]["problems"],
        )

        # 2. 低于初值超过 1e-7 J（负耗散能）仍严格拦截，不受高尾值峰值影响
        manifest2, rows2 = self._flat_fixture()
        rows2[1]["dissipatedEnergy"] = -2.0e-7
        rows2[1]["driveWork"] = (rows2[1]["mechanicalEnergy"] - rows2[0]["mechanicalEnergy"]) - 2.0e-7
        for i in range(2, len(rows2)):
            d_val = 500.0 * (i / (len(rows2) - 1))
            rows2[i]["dissipatedEnergy"] = d_val
            rows2[i]["driveWork"] = (rows2[i]["mechanicalEnergy"] - rows2[0]["mechanicalEnergy"]) + d_val

        rep_neg = traj.interpret(rows2, manifest2, [])
        self.assertEqual(rep_neg["analysis_status"], "EVIDENCE_INSUFFICIENT")
        self.assertFalse(rep_neg["credibility"]["energy"]["dissipation_non_negative"])
        self.assertTrue(
            any("低于初值超过" in p and ("1e-7" in p or "1e-07" in p) for p in rep_neg["credibility"]["problems"]),
            rep_neg["credibility"]["problems"],
        )

        # 3. 低耗散工况（峰值 0.5 J -> 容差 max(1e-6, 1e-5 * 1.0) = 1e-5 J），实降 2e-5 J 仍拦截
        manifest3, rows3 = self._flat_fixture()
        for i, r in enumerate(rows3):
            if i < len(rows3) - 1:
                d_val = 0.5 * (i / (len(rows3) - 2))
            else:
                d_val = 0.5 - 2.0e-5
            r["dissipatedEnergy"] = d_val
            r["driveWork"] = (r["mechanicalEnergy"] - rows3[0]["mechanicalEnergy"]) + d_val
        rep_small = traj.interpret(rows3, manifest3, [])
        self.assertEqual(rep_small["analysis_status"], "EVIDENCE_INSUFFICIENT")
        self.assertAlmostEqual(rep_small["credibility"]["energy"]["dissipation_drop_tolerance_J"], 1e-5, places=12)
        self.assertAlmostEqual(rep_small["credibility"]["energy"]["max_dissipation_drop_from_peak_J"], 2e-5, places=12)


class P17aUndeclaredTimeVariableGuardTests(unittest.TestCase):
    """P1-7a：多体控制律提示词强调 time 与静态门禁拦截未声明变量 t。"""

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
        self.model_name = "TimeGuardDemo"
        self.skeleton = mba.build_multibody_skeleton(self.req, self.model_name)

    def _check(self, ctrl_vars: str, ctrl_eqs: str) -> dict:
        mo = mba.splice_control_sections(self.skeleton, ctrl_vars, ctrl_eqs)
        return mba.check_multibody_modelica(mo, self.req, self.model_name)

    def test_prompts_explicitly_mandate_time_and_forbid_undeclared_t(self):
        for prompt_name, text in (
            ("MULTIBODY_DUAL_SYSTEM", mba.MULTIBODY_DUAL_SYSTEM),
            ("MULTIBODY_MODELICA_REPAIR_SYSTEM", mba.MULTIBODY_MODELICA_REPAIR_SYSTEM),
        ):
            with self.subTest(prompt=prompt_name):
                self.assertIn("Modelica 内置仿真时间变量是 `time`", text)
                self.assertIn("严禁使用未声明变量 `t`", text)

    def test_undeclared_t_blocked_while_comments_strings_time_and_declared_t_pass(self):
        # 1. 控制方程误用未声明变量 t -> FAIL 并给出明确提示
        bad_eqs = (
            "  rear_cmdTorque = noEvent(min(1.0, t / 0.5) * 20.0);\n"
            "  front_cmdTorque = 20.0;\n"
            "  nose_cmdTorque = 10.0;\n"
            "  noseSlider_cmdS = 0.05;"
        )
        rep_bad = self._check("", bad_eqs)
        self.assertEqual(rep_bad["status"], "FAIL")
        self.assertTrue(
            any("未声明变量 `t`" in msg and "`time`" in msg for msg in rep_bad["issues"]),
            rep_bad["issues"],
        )

        # 2. 控制变量区行内绑定误用未声明变量 t -> FAIL
        bad_vars = "  Real ramp = noEvent(min(1.0, t / 0.5));"
        eqs_with_ramp = (
            "  rear_cmdTorque = ramp * 20.0;\n"
            "  front_cmdTorque = ramp * 20.0;\n"
            "  nose_cmdTorque = ramp * 10.0;\n"
            "  noseSlider_cmdS = 0.05;"
        )
        rep_bad_vars = self._check(bad_vars, eqs_with_ramp)
        self.assertEqual(rep_bad_vars["status"], "FAIL")
        self.assertTrue(
            any("未声明变量 `t`" in msg and "`time`" in msg for msg in rep_bad_vars["issues"]),
            rep_bad_vars["issues"],
        )

        # 3. 正确使用 time、注释/字符串中的 t、以及含 t 的标识符（t_ramp / target）-> PASS
        ok_vars = '  Real t_ramp = noEvent(min(1.0, time / 0.5)) "ramp time t"; // t = 0.5 s'
        ok_eqs = (
            "  /* block comment mentioning t > 0 */\n"
            "  rear_cmdTorque = t_ramp * 20.0; // t ramp\n"
            "  front_cmdTorque = t_ramp * 20.0;\n"
            "  nose_cmdTorque = t_ramp * 10.0;\n"
            "  noseSlider_cmdS = noEvent(if time > 1.0 then 0.08 else 0.0);"
        )
        rep_ok = self._check(ok_vars, ok_eqs)
        self.assertEqual(rep_ok["status"], "PASS", rep_ok["issues"])

        # 4. 在控制变量区显式声明局部变量 t -> 允许 PASS（不误杀）
        decl_t_vars = "  Real t = time;"
        rep_decl = self._check(decl_t_vars, bad_eqs)
        self.assertEqual(rep_decl["status"], "PASS", rep_decl["issues"])

    def test_generate_auto_repair_catches_undeclared_t_before_compile(self):
        with tempfile.TemporaryDirectory() as td:
            proj, did, ver = _setup_confirmed_project(Path(td), self.cand)
            need, req = gen.mapping_requirements(proj, did, ver)
            sysml_ok = sysml_connections.build_sysml_skeleton(self.cand, req["parameters"])

            first_reply = json.dumps({
                "choices": [{
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps({
                            "model_name": "AutoFixTimeVar",
                            "sysml": sysml_ok,
                            "control_vars": "",
                            "control_equations": (
                                "  rear_cmdTorque = noEvent(min(1.0, t / 0.5) * 20.0);\n"
                                "  front_cmdTorque = 20.0;\n"
                                "  nose_cmdTorque = 10.0;\n"
                                "  noseSlider_cmdS = 0.05;"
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
                            "control_vars": "",
                            "control_equations": (
                                "  rear_cmdTorque = noEvent(min(1.0, time / 0.5) * 20.0);\n"
                                "  front_cmdTorque = 20.0;\n"
                                "  nose_cmdTorque = 10.0;\n"
                                "  noseSlider_cmdS = 0.05;"
                            ),
                        }, ensure_ascii=False),
                    },
                }],
            }, ensure_ascii=False).encode("utf-8")

            slots = [proj / "执行记录" / "后续-01", proj / "执行记录" / "后续-02"]
            responses = iter([(first_reply, slots[0]), (repair_reply, slots[1])])
            captured_bodies: list[dict] = []

            def _fake_req(_proj, _inp, _req_sha, _action, body):
                captured_bodies.append(body)
                raw_resp, slot_dir = next(responses)
                slot_dir.mkdir(parents=True, exist_ok=True)
                return raw_resp, slot_dir

            with patch.object(mba, "request", side_effect=_fake_req), \
                    patch.object(mba, "_can_auto_repair", return_value=True):
                rc = mba.generate_multibody_assembled(proj, did, ver, req, need=need, probe_info=_make_probe_info())

            self.assertEqual(rc, 0)
            self.assertEqual(len(captured_bodies), 2)
            repair_user = json.loads(captured_bodies[1]["messages"][-1]["content"])
            self.assertTrue(
                any("未声明变量 `t`" in item and "`time`" in item for item in repair_user["上次失败原因"]),
                repair_user["上次失败原因"],
            )


if __name__ == "__main__":
    unittest.main()
