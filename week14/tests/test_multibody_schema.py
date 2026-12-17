"""M2 离线全覆盖单测：通用多体结构化入模参数、5 项复审补漏防护、运动学/地形求解及审阅 Excel/--brief 排版。"""

from __future__ import annotations

from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
import math
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

import design_contract as contract
import design_generation as gen
import design_request as req_mod
import design_review as review
import multibody_mapping as mbm
import multibody_schema as schema
import v13
import v13_project_cli as cli
from week14 import design_tool_server as server
from week14.tests.test_design_contract import _entry, _field, _reply


def _make_telescopic_nose_params() -> dict:
    """合成「可伸缩鼻轮 10 级上下对称楼梯」结构化入模参数。"""
    return {
        "俯仰惯量口径": "轮组锁定",
        "bodyMass": 40.0,
        "pitchInertia": 2.4,
        "initialBodyX": 0.0,
        "initialBodyZ": 0.12,
        "轮组": [
            {
                "id": "nose",
                "名称": "可伸缩鼻轮组",
                "挂载点": "liftNose",
                "radius": 0.07,
                "wheelInertia": 0.004,
                "driven": True,
                "torqueLimit": 15.0,
                "wheelMass": 0.8,
            },
            {
                "id": "front",
                "名称": "前主轮组",
                "挂载点": "车架",
                "dx": 0.22,
                "dz": 0.0,
                "radius": 0.12,
                "wheelInertia": 0.015,
                "driven": True,
                "torqueLimit": 40.0,
                "wheelMass": 1.2,
            },
            {
                "id": "rear",
                "名称": "后主轮组",
                "挂载点": "车架",
                "dx": -0.23,
                "dz": 0.0,
                "radius": 0.12,
                "wheelInertia": 0.015,
                "driven": True,
                "torqueLimit": 40.0,
                "wheelMass": 1.2,
            },
        ],
        "机构": [
            {
                "id": "liftNose",
                "名称": "鼻轮直线伸缩机构",
                "类型": "直线伸缩",
                "挂载点": "车架",
                "dx": 0.48,
                "dz": 0.08,
                "axisX": 0.0,
                "axisZ": -1.0,
                "sMin": 0.0,
                "sMax": 0.14,
                "sInit": 0.01,
                "maxForce": 300.0,
                "maxSpeed": 0.15,
                "sliderMass": 1.5,
                "动作策略": "上阶伸至0.105m抬车头，登顶收至0.01m",
            },
        ],
        "地形": {
            "类型": "双向对称",
            "firstRiserX": 1.0,
            "landingRun": 1.2,
            "stepCount": 10,
            "stepRise": 0.16,
            "stepRun": 0.28,
        },
        "contactK": 8.0e4,
        "contactC": 1200.0,
        "frictionMu": 0.9,
        "slipScale": 0.02,
        "gravity": 9.81,
        "stop_time_s": 60.0,
        "output_interval_s": 0.01,
        "max_step_s": 0.002,
        "tolerance": 1e-6,
        "求解器": "DASSL",
    }


def _make_series_arm_slider_params() -> dict:
    """合成「摆臂串联伸缩（2 级串联 Revolute → Prismatic → Wheel）」结构化入模参数。"""
    return {
        "俯仰惯量口径": "轮组锁定",
        "bodyMass": 48.0,
        "pitchInertia": 3.1,
        "initialBodyX": 0.0,
        "initialBodyZ": 0.12,
        "轮组": [
            {
                "id": "frontAux",
                "名称": "前摆臂伸缩辅助轮",
                "挂载点": "frontSlider",
                "radius": 0.07,
                "wheelInertia": 0.003,
                "driven": True,
                "torqueLimit": 12.0,
                "wheelMass": 0.6,
            },
            {
                "id": "frontMain",
                "名称": "前主轮组",
                "挂载点": "chassis",
                "dx": 0.20,
                "dz": 0.0,
                "radius": 0.12,
                "wheelInertia": 0.016,
                "driven": True,
                "torqueLimit": 42.0,
                "wheelMass": 1.2,
            },
            {
                "id": "rearMain",
                "名称": "后主轮组",
                "挂载点": "chassis",
                "dx": -0.24,
                "dz": 0.0,
                "radius": 0.12,
                "wheelInertia": 0.016,
                "driven": False,
                "wheelMass": 1.2,
            },
        ],
        "机构": [
            {
                "id": "frontArm",
                "名称": "前转动摆臂",
                "类型": "转动摆臂",
                "挂载点": "车架",
                "dx": 0.22,
                "dz": 0.04,
                "armDx": 0.30,
                "armDz": 0.0,
                "phiMinDeg": -30.0,
                "phiMaxDeg": 45.0,
                "phiInitDeg": 30.0,
                "maxTorque": 45.0,
                "maxOmega": 1.5,
                "armMass": 2.0,
                "动作策略": "平地保持+30°避障，遇首阶下压支撑并抬高前主轮",
            },
            {
                "id": "frontSlider",
                "名称": "摆臂末端伸缩腿",
                "类型": "直线伸缩",
                "挂载点": "frontArm",
                "axisX": 0.0,
                "axisZ": -1.0,
                "sMin": 0.0,
                "sMax": 0.15,
                "sInit": 0.10,
                "maxForce": 250.0,
                "maxSpeed": 0.20,
                "sliderMass": 1.0,
                "动作策略": "跨阶时配合摆臂微调触地高度，回程收至0.02m",
            },
        ],
        "地形": {
            "类型": "纯上",
            "firstRiserX": 1.0,
            "rises": [0.15, 0.16, 0.14],
            "gaps": [0.28, 0.26],
        },
        "contactK": 8.0e4,
        "contactC": 1200.0,
        "frictionMu": 0.9,
        "gravity": 9.81,
        "stop_time_s": 30.0,
        "output_interval_s": 0.01,
        "max_step_s": 0.002,
        "tolerance": 1e-6,
        "求解器": "DASSL",
    }


class MultibodySchemaPositiveTests(unittest.TestCase):
    def test_terrain_profiles_match_m1_probe_exact_values(self):
        # 1. 纯上变阶（对齐 V13MultiBodyProbe aFaces / aLevels）
        p_asc = schema.evaluate_terrain_profile({
            "类型": "纯上", "firstRiserX": 1.0, "rises": [0.15, 0.12, 0.10], "gaps": [0.4, 0.2],
        })
        self.assertEqual(len(p_asc["faces"]), 3)
        for a, b in zip(p_asc["faces"], [1.0, 1.4, 1.6]):
            self.assertAlmostEqual(a, b, places=12)
        for a, b in zip(p_asc["levels"], [0.0, 0.15, 0.27, 0.37]):
            self.assertAlmostEqual(a, b, places=12)
        self.assertAlmostEqual(schema.terrain_height_at(0.5, p_asc["faces"], p_asc["levels"]), 0.0)
        self.assertAlmostEqual(schema.terrain_height_at(1.0, p_asc["faces"], p_asc["levels"]), 0.15)
        self.assertAlmostEqual(schema.terrain_height_at(1.5, p_asc["faces"], p_asc["levels"]), 0.27)
        self.assertAlmostEqual(schema.terrain_height_at(2.0, p_asc["faces"], p_asc["levels"]), 0.37)

        # 2. 纯下变阶（对齐 V13MultiBodyProbe dFaces / dLevels）
        p_desc = schema.evaluate_terrain_profile({
            "类型": "纯下", "firstDropX": 2.0, "drops": [0.10, 0.15], "gaps": [0.3],
        })
        for a, b in zip(p_desc["faces"], [2.0, 2.3]):
            self.assertAlmostEqual(a, b, places=12)
        for a, b in zip(p_desc["levels"], [0.25, 0.15, 0.0]):
            self.assertAlmostEqual(a, b, places=12)
        self.assertAlmostEqual(schema.terrain_height_at(0.0, p_desc["faces"], p_desc["levels"]), 0.25)
        self.assertAlmostEqual(schema.terrain_height_at(2.3, p_desc["faces"], p_desc["levels"]), 0.0)

        # 3. 双向非对称（对齐 V13MultiBodyProbe udFaces / udLevels）
        p_ud = schema.evaluate_terrain_profile({
            "类型": "双向非对称", "firstRiserX": 1.0, "landingRun": 1.5,
            "upRises": [0.10, 0.10, 0.10], "upGaps": [0.3, 0.2],
            "downDrops": [0.15, 0.15], "downGaps": [0.4],
        })
        for a, b in zip(p_ud["faces"], [1.0, 1.3, 1.5, 3.0, 3.4]):
            self.assertAlmostEqual(a, b, places=12)
        for a, b in zip(p_ud["levels"], [0.0, 0.10, 0.20, 0.30, 0.15, 0.0]):
            self.assertAlmostEqual(a, b, places=12)

        # 4. 双向对称变阶镜像（对齐 V13Planar.mirrorFaces / mirrorLevels）
        p_mir = schema.evaluate_terrain_profile({
            "类型": "双向对称", "firstRiserX": 1.0, "landingRun": 1.5,
            "rises": [0.15, 0.15, 0.12], "gaps": [0.28, 0.20],
        })
        for a, b in zip(p_mir["faces"], [1.0, 1.28, 1.48, 2.98, 3.18, 3.46]):
            self.assertAlmostEqual(a, b, places=12)
        for a, b in zip(p_mir["levels"], [0.0, 0.15, 0.30, 0.42, 0.30, 0.15, 0.0]):
            self.assertAlmostEqual(a, b, places=12)

        # 5. 双向对称等阶（对齐 V13MultiBodyProbe uudFaces / uudLevels）
        p_uud = schema.evaluate_terrain_profile({
            "类型": "双向对称", "firstRiserX": 1.0, "landingRun": 1.0,
            "stepCount": 2, "stepRise": 0.10, "stepRun": 0.28,
        })
        for a, b in zip(p_uud["faces"], [1.0, 1.28, 2.28, 2.56]):
            self.assertAlmostEqual(a, b, places=12)
        for a, b in zip(p_uud["levels"], [0.0, 0.10, 0.20, 0.10, 0.0]):
            self.assertAlmostEqual(a, b, places=12)

        # 6. 纯上单阶 & 自定义折线（含 0 立面平地与多立面）
        p_one = schema.evaluate_terrain_profile({
            "类型": "纯上", "firstRiserX": 1.0, "rises": [0.10], "gaps": [],
        })
        self.assertEqual(p_one["faces"], [1.0])
        self.assertEqual(p_one["levels"], [0.0, 0.10])

        p_flat = schema.evaluate_terrain_profile({"类型": "自定义折线", "faces": [], "levels": [0.5]})
        self.assertAlmostEqual(schema.terrain_height_at(-10.0, p_flat["faces"], p_flat["levels"]), 0.5)
        self.assertAlmostEqual(schema.terrain_height_at(10.0, p_flat["faces"], p_flat["levels"]), 0.5)

    def test_fixed_4wheel_ascent_and_omitted_optional_defaults(self):
        candidate, entries = _reply()
        candidate["入模数值参数"] = {
            "俯仰惯量口径": "轮组锁定",
            "bodyMass": 35.0,
            "pitchInertia": 1.8,
            "initialBodyX": 0.0,
            "initialBodyZ": 0.12,
            "轮组": [
                {"id": "front", "名称": "前主轮", "挂载点": "车架", "dx": 0.24, "dz": 0.0, "radius": 0.12, "wheelInertia": 0.015},
                {"id": "rear", "名称": "后主轮", "挂载点": "车架", "dx": -0.24, "dz": 0.0, "radius": 0.12, "wheelInertia": 0.015},
            ],
            "地形": {"类型": "纯上", "firstRiserX": 1.0, "stepCount": 5, "stepRise": 0.15, "stepRun": 0.28},
        }
        self.assertEqual(contract.assess_design(candidate, entries), {"状态": "可供审阅", "缺项": []})
        bd = schema.compute_mass_breakdown(candidate["入模数值参数"])
        # 两轮均省略 wheelMass -> 各按 M1 默认 1.0 kg 计入
        self.assertAlmostEqual(bd["wheels_mass"], 2.0)
        self.assertAlmostEqual(bd["mechanisms_mass"], 0.0)
        self.assertAlmostEqual(bd["chassis_net_mass"], 33.0)
        self.assertTrue(bd["uses_default_mass"])

    def test_legacy_flat_6wheel_unchanged(self):
        candidate, entries = _reply()
        flat_params = {
            "俯仰惯量口径": "轮组锁定",
            "bodyMass": 85.0,
            "pitchInertia": 7.987,
            "radiusMain": 0.12,
            "radiusNose": 0.07,
            "axleXNose": 0.54,
            "axleZNose": 0.07,
            "axleXFront": 0.22,
            "axleZFront": 0.0,
            "axleXRear": -0.23,
            "axleZRear": 0.0,
            "wheelInertiaNose": 0.022,
            "wheelInertiaMain": 0.128,
            "stepCount": 20,
            "stepRise": 0.15,
            "stepRun": 0.28,
            "求解器": "DASSL",
        }
        candidate["入模数值参数"] = flat_params
        self.assertEqual(contract.assess_design(candidate, entries), {"状态": "可供审阅", "缺项": []})
        expected_rows = []
        for k, v in flat_params.items():
            spec = contract.MODEL_PARAM_SPEC.get(k)
            unit = f" ({spec[1]})" if spec and spec[1] and spec[1] != "1" else ""
            expected_rows.append((f"{k}{unit}", v))
        self.assertEqual(review._model_param_rows(flat_params), expected_rows)

    def test_telescopic_nose_and_series_arm_slider_exact_kinematics(self):
        # 1. 可伸缩鼻轮 10 级上下
        cand_tel, entries_tel = _reply()
        cand_tel["入模数值参数"] = _make_telescopic_nose_params()
        self.assertEqual(contract.assess_design(cand_tel, entries_tel), {"状态": "可供审阅", "缺项": []})
        kin_tel = schema.compute_initial_wheel_kinematics(cand_tel["入模数值参数"])
        # nose: x = 0.48, z = 0.12 + 0.08 - 0.01 = 0.19, z_bottom = 0.12 -> clearance = +0.12 m (+120 mm)
        self.assertAlmostEqual(kin_tel["nose"]["x"], 0.48, places=12)
        self.assertAlmostEqual(kin_tel["nose"]["z"], 0.19, places=12)
        self.assertAlmostEqual(kin_tel["nose"]["clearance"], 0.12, places=12)
        self.assertAlmostEqual(kin_tel["front"]["clearance"], 0.0, places=12)
        self.assertAlmostEqual(kin_tel["rear"]["clearance"], 0.0, places=12)

        # 2. 摆臂串联伸缩 2 级串联正运动学（与 M1 V13MultiBodyProbe 解析式严格一致）
        cand_ser, entries_ser = _reply()
        cand_ser["入模数值参数"] = _make_series_arm_slider_params()
        self.assertEqual(contract.assess_design(cand_ser, entries_ser), {"状态": "可供审阅", "缺项": []})
        kin_ser = schema.compute_initial_wheel_kinematics(cand_ser["入模数值参数"])
        phi = math.radians(30.0)
        exp_x = 0.22 + 0.30 * math.cos(phi) + 0.10 * math.sin(phi)
        exp_z = 0.12 + 0.04 + 0.30 * math.sin(phi) - 0.10 * math.cos(phi)
        self.assertAlmostEqual(kin_ser["frontAux"]["x"], exp_x, places=12)
        self.assertAlmostEqual(kin_ser["frontAux"]["z"], exp_z, places=12)
        self.assertAlmostEqual(kin_ser["frontAux"]["clearance"], exp_z - 0.07, places=12)
        self.assertEqual(kin_ser["frontAux"]["chain"], ["frontArm", "frontSlider"])

        tree = schema.format_topology_tree(cand_ser["入模数值参数"])
        self.assertIn("frontArm(前转动摆臂·转动摆臂) → frontSlider(摆臂末端伸缩腿·直线伸缩) → frontAux(前摆臂伸缩辅助轮)", tree)

    def test_pure_descent_high_platform_start_and_direct_drive_and_minimal_optional_params(self):
        candidate, entries = _reply()
        # 8 级纯下 × 0.16 m = 高台 z = 1.28 m；车体质心 z = 1.28 + 0.12 = 1.40 m；全部底层调参省略 + 双直驱模式
        candidate["入模数值参数"] = {
            "bodyMass": 50.0,
            "initialBodyX": 0.0,
            "initialBodyZ": 1.40,
            "轮组": [
                {"id": "aux", "挂载点": "slider1", "radius": 0.08, "wheelInertia": 0.005},
                {"id": "front", "挂载点": "车架", "dx": 0.22, "dz": 0.0, "radius": 0.12, "wheelInertia": 0.015},
                {"id": "rear", "挂载点": "车架", "dx": -0.22, "dz": 0.0, "radius": 0.12, "wheelInertia": 0.015, "driven": False},
            ],
            "机构": [
                {
                    "id": "arm1", "类型": "转动摆臂", "挂载点": "车架", "dx": 0.25, "dz": 0.05,
                    "armDx": 0.20, "phiMinDeg": -20.0, "phiMaxDeg": 30.0,
                    "maxTorque": 35.0, "maxOmega": 1.2, "控制模式": "直驱",
                },
                {
                    "id": "slider1", "类型": "直线伸缩", "挂载点": "arm1",
                    "sMin": 0.0, "sMax": 0.10, "maxForce": 200.0, "maxSpeed": 0.15, "控制模式": "直驱",
                },
            ],
            "地形": {
                "类型": "纯下", "firstDropX": 1.2, "stepCount": 8, "stepDrop": 0.16, "stepRun": 0.28,
            },
        }
        self.assertEqual(contract.assess_design(candidate, entries), {"状态": "可供审阅", "缺项": []})
        kin = schema.compute_initial_wheel_kinematics(candidate["入模数值参数"])
        self.assertAlmostEqual(kin["front"]["terrain_z"], 1.28, places=12)
        self.assertAlmostEqual(kin["front"]["clearance"], 0.0, places=12)
        self.assertAlmostEqual(kin["aux"]["clearance"], 1.45 - 0.08 - 1.28, places=12)
        # 默认子体质量: 3*1.0 + 2.0 + 1.5 = 6.5 kg -> 车架净重 43.5 kg
        bd = schema.compute_mass_breakdown(candidate["入模数值参数"])
        self.assertAlmostEqual(bd["chassis_net_mass"], 43.5)

    def test_arbitrary_wheel_count_pitch_inertia_conversion(self):
        # 4 轮（2 组）与 8 轮（4 组）均通过结构化轮组列表汇总 wheelInertia 折算
        for wheel_inertias in ([0.05, 0.06], [0.02, 0.03, 0.04, 0.05]):
            with self.subTest(wheel_inertias=wheel_inertias):
                candidate, entries = _reply()
                entries[0].update({
                    contract.FIELD_KEYS["field"]: "整车俯仰转动惯量",
                    contract.FIELD_KEYS["unit"]: "kg·m²",
                    contract.FIELD_KEYS["value"]: 10.0,
                    contract.FIELD_KEYS["state"]: "用户已给",
                })
                candidate["字段清单"][0].update({
                    "字段名": "整车俯仰转动惯量", "用户原值": 10.0, "候选值": 10.0, "单位": "kg·m²",
                    "依据与假设": "轮组锁定口径下整车俯仰惯量。",
                })
                total_w = sum(wheel_inertias)
                wheels = [
                    {"id": f"w{i}", "挂载点": "车架", "dx": 0.2 * (i - 1), "dz": 0.0, "radius": 0.12, "wheelInertia": wi}
                    for i, wi in enumerate(wheel_inertias, 1)
                ]
                candidate["入模数值参数"] = {
                    "俯仰惯量口径": "不含轮组自转",
                    "bodyMass": 60.0,
                    "pitchInertia": round(10.0 - total_w, 8),
                    "lockedPitchInertia": 10.0,
                    "initialBodyZ": 0.12,
                    "轮组": wheels,
                }
                self.assertEqual(contract.assess_design(candidate, entries), {"状态": "可供审阅", "缺项": []})

                # 篡改 pitchInertia 须拦截
                bad = deepcopy(candidate)
                bad["入模数值参数"]["pitchInertia"] = 9.0
                res = contract.assess_design(bad, entries)
                self.assertEqual(res["状态"], "设计待澄清")
                self.assertTrue(any("pitchInertia" in msg for msg in res["缺项"]), res["缺项"])

    def test_initial_pitch_deg_kinematics(self):
        params = {
            "initialBodyX": 0.0,
            "initialBodyZ": 0.20,
            "initialPitchDeg": 10.0,
            "轮组": [
                {"id": "front", "挂载点": "车架", "dx": 0.30, "dz": 0.0, "radius": 0.12, "wheelInertia": 0.01},
                {"id": "rear", "挂载点": "车架", "dx": -0.30, "dz": 0.0, "radius": 0.12, "wheelInertia": 0.01},
            ],
        }
        kin = schema.compute_initial_wheel_kinematics(params)
        rad = math.radians(10.0)
        self.assertAlmostEqual(kin["front"]["z"], 0.20 + 0.30 * math.sin(rad), places=12)
        self.assertAlmostEqual(kin["rear"]["z"], 0.20 - 0.30 * math.sin(rad), places=12)

    def test_unnormalized_prismatic_axis_and_wheel_local_contact_overrides(self):
        cand, entries = _reply()
        cand["入模数值参数"] = {
            "bodyMass": 35.0,
            "initialBodyX": 0.0,
            "initialBodyZ": 0.12,
            "轮组": [
                {
                    "id": "nose", "挂载点": "diagLift", "radius": 0.07, "wheelInertia": 0.004,
                    "torqueLimit": 12.0, "contactK": 5.0e4, "contactC": 900.0,
                    "frictionMu": 0.85, "slipScale": 0.015, "bearingDamping": 0.05, "initialRelOmega": 0.0,
                },
                {"id": "front", "挂载点": "车架", "dx": 0.22, "dz": 0.0, "radius": 0.12, "wheelInertia": 0.015, "torqueLimit": 35.0},
                {"id": "rear", "挂载点": "车架", "dx": -0.22, "dz": 0.0, "radius": 0.12, "wheelInertia": 0.015, "torqueLimit": 35.0},
            ],
            "机构": [
                {
                    "id": "diagLift", "类型": "直线伸缩", "挂载点": "车架", "dx": 0.40, "dz": 0.10,
                    "axisX": 1.0, "axisZ": -1.0,  # 未归一化斜向轴，应按单位向量 (1/√2, -1/√2) 伸长
                    "sMin": 0.0, "sMax": 0.10, "sInit": 0.06, "maxForce": 250.0, "maxSpeed": 0.15,
                },
            ],
        }
        self.assertEqual(contract.assess_design(cand, entries), {"状态": "可供审阅", "缺项": []})
        kin = schema.compute_initial_wheel_kinematics(cand["入模数值参数"])
        step = 0.06 / math.sqrt(2.0)
        self.assertAlmostEqual(kin["nose"]["x"], 0.40 + step, places=12)
        self.assertAlmostEqual(kin["nose"]["z"], 0.12 + 0.10 - step, places=12)
        rows_text = "\n".join(f"{k}: {v}" for k, v in schema.format_model_param_rows(cand["入模数值参数"], contract.MODEL_PARAM_SPEC))
        self.assertIn("局部覆盖(", rows_text)
        self.assertIn("μ(摩擦系数)=0.85", rows_text)

    def test_m21_chassis_cm_compensation_and_steiner_inertia_closure(self):
        # 1. 可伸缩鼻轮（轮组锁定）：验证合成质心严格归零、合成锁轮惯量精确等于目标 2.4 kg·m²
        tel = _make_telescopic_nose_params()
        c_tel = schema.compute_chassis_mass_inertia(tel)
        self.assertAlmostEqual(c_tel["chassis_net_mass"], 35.3, places=12)
        # 校验合成质心 = (m_c*cmX + sum m_i*x_i) / M == 0
        sum_mx = 0.8 * 0.48 + 1.5 * 0.48 + 1.2 * 0.22 + 1.2 * (-0.23)
        sum_mz = 0.8 * 0.07 + 1.5 * 0.07
        self.assertAlmostEqual(c_tel["chassis_net_mass"] * c_tel["chassis_cm_x"] + sum_mx, 0.0, places=12)
        self.assertAlmostEqual(c_tel["chassis_net_mass"] * c_tel["chassis_cm_z"] + sum_mz, 0.0, places=12)
        reconstructed_locked = (
            c_tel["chassis_net_pitch_inertia"]
            + c_tel["chassis_cm_steiner_inertia"]
            + c_tel["wheel_spin_inertia"]
            + c_tel["subbody_steiner_inertia"]
            + c_tel["mechanism_self_inertia"]
        )
        self.assertAlmostEqual(reconstructed_locked, 2.4, places=12)
        self.assertGreater(c_tel["chassis_net_pitch_inertia"], 1.5)

        # 2. 不含轮组自转口径下，不重复扣减 wheel_spin_inertia
        tel_nospin = deepcopy(tel)
        tel_nospin["俯仰惯量口径"] = "不含轮组自转"
        tel_nospin["pitchInertia"] = 2.4 - 0.034
        c_ns = schema.compute_chassis_mass_inertia(tel_nospin)
        self.assertAlmostEqual(c_ns["chassis_net_pitch_inertia"], c_tel["chassis_net_pitch_inertia"], places=12)

        # 3. 摆臂串联伸缩（2 级串联 + 摆臂质心在 0.5*armDx）：同样精确闭合
        ser = _make_series_arm_slider_params()
        c_ser = schema.compute_chassis_mass_inertia(ser)
        rec_ser = (
            c_ser["chassis_net_pitch_inertia"]
            + c_ser["chassis_cm_steiner_inertia"]
            + c_ser["wheel_spin_inertia"]
            + c_ser["subbody_steiner_inertia"]
            + c_ser["mechanism_self_inertia"]
        )
        self.assertAlmostEqual(rec_ser, 3.1, places=12)
        self.assertGreater(c_ser["chassis_net_pitch_inertia"], 1.5)

    def test_m21_structured_wheel_matches_locked_excel_table(self):
        cand, entries = _reply()
        entries = [
            _entry(10, "主轮外径", 240, "用户锁定"),
            _entry(11, "辅助轮外径", 140, "用户锁定"),
            _entry(12, "主驱动额定扭矩", 20, "用户锁定"),
        ]
        entries[0][contract.FIELD_KEYS["unit"]] = "mm"
        entries[1][contract.FIELD_KEYS["unit"]] = "mm"
        entries[2][contract.FIELD_KEYS["unit"]] = "N·m/轮"
        cand["字段清单"] = [
            _field(entries[0], 240, "mm", "用户给定", "原表锁定", "主轮尺寸"),
            _field(entries[1], 140, "mm", "用户给定", "原表锁定", "辅助轮尺寸"),
            _field(entries[2], 20, "N·m/轮", "用户给定", "原表锁定", "主驱动能力"),
        ]
        cand["入模数值参数"] = _make_telescopic_nose_params()
        self.assertEqual(contract.assess_design(cand, entries), {"状态": "可供审阅", "缺项": []})

        # 忘记除以 2（radius=0.24）、错辅助轮半径、忘记单轮×2得组扭矩（torqueLimit=20）均须拦住
        bad = deepcopy(cand)
        bad["入模数值参数"]["轮组"][0]["radius"] = 0.09
        bad["入模数值参数"]["轮组"][1]["radius"] = 0.24
        bad["入模数值参数"]["轮组"][2]["radius"] = 0.24
        bad["入模数值参数"]["轮组"][1]["torqueLimit"] = 20.0
        bad["入模数值参数"]["轮组"][2]["torqueLimit"] = 20.0
        bad["入模数值参数"]["initialBodyZ"] = 0.24
        res = contract.assess_design(bad, entries)
        self.assertEqual(res["状态"], "设计待澄清")
        joined = "\n".join(res["缺项"])
        self.assertIn("主轮外径", joined)
        self.assertIn("辅助轮外径", joined)
        self.assertIn("主驱动额定扭矩", joined)


class MultibodySchemaNegativeGuardsTests(unittest.TestCase):
    def test_guard1_subbody_mass_exceeding_or_equal_body_mass_blocked(self):
        # 显式子体质量超重
        cand, entries = _reply()
        cand["入模数值参数"] = _make_telescopic_nose_params()
        cand["入模数值参数"]["bodyMass"] = 4.7  # 子体合计 0.8+1.2+1.2+1.5 = 4.7 kg -> 净重 0
        res = contract.assess_design(cand, entries)
        self.assertEqual(res["状态"], "设计待澄清")
        self.assertTrue(any("bodyMass" in msg and "子体质量之和" in msg for msg in res["缺项"]), res["缺项"])

        # 省略子体质量时按 M1 默认值估算（3*1.0 + 1.5 + 2.0 = 6.5 kg）仍拦截 bodyMass=6.0
        cand2, entries2 = _reply()
        cand2["入模数值参数"] = {
            "bodyMass": 6.0,
            "initialBodyZ": 0.12,
            "轮组": [
                {"id": "w1", "挂载点": "车架", "dx": 0.2, "dz": 0.0, "radius": 0.12, "wheelInertia": 0.01},
                {"id": "w2", "挂载点": "车架", "dx": -0.2, "dz": 0.0, "radius": 0.12, "wheelInertia": 0.01},
                {"id": "w3", "挂载点": "s1", "radius": 0.07, "wheelInertia": 0.005},
            ],
            "机构": [
                {"id": "a1", "类型": "转动摆臂", "挂载点": "车架", "dx": 0.3, "dz": 0.0, "armDx": 0.2,
                 "phiMinDeg": -10, "phiMaxDeg": 20, "maxTorque": 20, "maxOmega": 1.0},
                {"id": "s1", "类型": "直线伸缩", "挂载点": "a1", "sMin": 0.0, "sMax": 0.1,
                 "maxForce": 100, "maxSpeed": 0.1},
            ],
        }
        res2 = contract.assess_design(cand2, entries2)
        self.assertEqual(res2["状态"], "设计待澄清")
        self.assertTrue(any("6.5" in msg and "bodyMass" in msg for msg in res2["缺项"]), res2["缺项"])

    def test_guard2_buried_wheel_and_airborne_vehicle_blocked(self):
        # 1. 单轮深埋地下（radius=0.12 -> 上限 24 mm；z_bottom = 0.08 - 0.12 = -0.04 m -> 埋深 40 mm）
        cand_bury, entries = _reply()
        cand_bury["入模数值参数"] = _make_telescopic_nose_params()
        cand_bury["入模数值参数"]["initialBodyZ"] = 0.08
        res_bury = contract.assess_design(cand_bury, entries)
        self.assertEqual(res_bury["状态"], "设计待澄清")
        self.assertTrue(any("front" in msg and "深埋地下" in msg and "40.0 mm" in msg for msg in res_bury["缺项"]), res_bury["缺项"])

        # 2. 纯下楼高台起步却忘记加高台高度 -> 直接报深埋地下
        cand_drop, entries2 = _reply()
        cand_drop["入模数值参数"] = {
            "bodyMass": 40.0,
            "initialBodyX": 0.0,
            "initialBodyZ": 0.12,  # 忘了加 5*0.16=0.80 m 高台！
            "轮组": [
                {"id": "front", "挂载点": "车架", "dx": 0.2, "dz": 0.0, "radius": 0.12, "wheelInertia": 0.01},
                {"id": "rear", "挂载点": "车架", "dx": -0.2, "dz": 0.0, "radius": 0.12, "wheelInertia": 0.01},
            ],
            "地形": {"类型": "纯下", "firstDropX": 1.0, "stepCount": 5, "stepDrop": 0.16, "stepRun": 0.28},
        }
        res_drop = contract.assess_design(cand_drop, entries2)
        self.assertEqual(res_drop["状态"], "设计待澄清")
        self.assertTrue(any("深埋地下" in msg and "800.0 mm" in msg for msg in res_drop["缺项"]), res_drop["缺项"])

        # 3. 全车悬空过高（min clearance = 0.35 - 0.12 = 0.23 m = 230.0 mm > 200 mm）
        cand_air, entries3 = _reply()
        cand_air["入模数值参数"] = _make_telescopic_nose_params()
        cand_air["入模数值参数"]["initialBodyZ"] = 0.35
        res_air = contract.assess_design(cand_air, entries3)
        self.assertEqual(res_air["状态"], "设计待澄清")
        self.assertTrue(any("离地过高" in msg and "230.0 mm" in msg for msg in res_air["缺项"]), res_air["缺项"])

        # 4. 单只高置鼻轮离地 > 200 mm 但主轮着地 -> 不应误杀
        cand_high_nose, entries4 = _reply()
        cand_high_nose["入模数值参数"] = _make_telescopic_nose_params()
        cand_high_nose["入模数值参数"]["机构"][0]["dz"] = 0.25  # nose clearance = 0.12+0.25-0.01-0.07 = 0.29 m
        self.assertEqual(contract.assess_design(cand_high_nose, entries4), {"状态": "可供审阅", "缺项": []})

    def test_guard3_invalid_modelica_identifiers_reserved_words_and_duplicates(self):
        bad_ids = [
            "前轮", "车架", "front-wheel", "1front", "front wheel",
            "world", "chassis", "ledger", "time", "model", "parameter", "Real", "Integer", "Boolean",
        ]
        for bad_id in bad_ids:
            with self.subTest(bad_id=bad_id):
                cand, entries = _reply()
                cand["入模数值参数"] = {
                    "bodyMass": 30.0,
                    "轮组": [{"id": bad_id, "挂载点": "车架", "dx": 0.2, "dz": 0.0, "radius": 0.12, "wheelInertia": 0.01}],
                }
                res = contract.assess_design(cand, entries)
                self.assertEqual(res["状态"], "设计待澄清", bad_id)
                self.assertTrue(any(".id" in msg for msg in res["缺项"]), res["缺项"])

        # 轮组与机构跨表重复 id 须拦
        cand_dup, entries = _reply()
        cand_dup["入模数值参数"] = _make_telescopic_nose_params()
        cand_dup["入模数值参数"]["轮组"][1]["id"] = "liftNose"
        res_dup = contract.assess_design(cand_dup, entries)
        self.assertEqual(res_dup["状态"], "设计待澄清")
        self.assertTrue(any("重复" in msg and "liftNose" in msg for msg in res_dup["缺项"]), res_dup["缺项"])

    def test_guard4_empty_wheels_dual_write_conflict_and_table_cross_conflict(self):
        # 1. 空轮组 [] 拦截
        cand_empty, entries = _reply()
        cand_empty["入模数值参数"] = {"bodyMass": 30.0, "轮组": []}
        res_empty = contract.assess_design(cand_empty, entries)
        self.assertEqual(res_empty["状态"], "设计待澄清")
        self.assertTrue(any("至少包含 1 组轮组" in msg for msg in res_empty["缺项"]), res_empty["缺项"])

        # 2. 顶层旧标量与地形双写矛盾
        cand_dual, entries2 = _reply()
        cand_dual["入模数值参数"] = _make_telescopic_nose_params()
        cand_dual["入模数值参数"].update({"stepCount": 12, "stepRise": 0.18, "stepRun": 0.30, "topLanding": 2.0})
        res_dual = contract.assess_design(cand_dual, entries2)
        self.assertEqual(res_dual["状态"], "设计待澄清")
        joined = "\n".join(res_dual["缺项"])
        for needle in ("stepCount", "stepRise", "stepRun", "topLanding"):
            self.assertIn(needle, joined)

        # 3. 省略顶层标量时，地形仍与字段清单交叉核对
        cand_tbl, entries3 = _reply()
        entries3[0].update({
            contract.FIELD_KEYS["field"]: "连续台阶数", contract.FIELD_KEYS["unit"]: "级",
            contract.FIELD_KEYS["value"]: 8, contract.FIELD_KEYS["state"]: "用户已给",
        })
        cand_tbl["字段清单"][0].update({
            "字段名": "连续台阶数", "用户原值": 8, "候选值": 8, "单位": "级",
        })
        cand_tbl["入模数值参数"] = _make_telescopic_nose_params()  # 地形 stepCount=10 vs 表内 8
        res_tbl = contract.assess_design(cand_tbl, entries3)
        self.assertEqual(res_tbl["状态"], "设计待澄清")
        self.assertTrue(any("连续台阶数" in msg for msg in res_tbl["缺项"]), res_tbl["缺项"])

    def test_guard5_action_strategy_optional_and_type_checked(self):
        cand, entries = _reply()
        cand["入模数值参数"] = _make_telescopic_nose_params()
        del cand["入模数值参数"]["机构"][0]["动作策略"]
        self.assertEqual(contract.assess_design(cand, entries), {"状态": "可供审阅", "缺项": []})

        for bad_val in ("", "   ", 123, ["伸出"]):
            with self.subTest(bad_val=bad_val):
                bad = deepcopy(cand)
                bad["入模数值参数"]["机构"][0]["动作策略"] = bad_val
                res = contract.assess_design(bad, entries)
                self.assertEqual(res["状态"], "设计待澄清")
                self.assertTrue(any("动作策略" in msg for msg in res["缺项"]), res["缺项"])

    def test_topology_cycles_dangling_mounts_and_range_errors_blocked(self):
        # 1. 自环
        cand_self, entries = _reply()
        cand_self["入模数值参数"] = _make_series_arm_slider_params()
        cand_self["入模数值参数"]["机构"][0]["挂载点"] = "frontArm"
        res_self = contract.assess_design(cand_self, entries)
        self.assertEqual(res_self["状态"], "设计待澄清")
        self.assertTrue(any("自环" in msg for msg in res_self["缺项"]), res_self["缺项"])

        # 2. 2 节点环路 + 3 节点环路
        cand_cyc2, entries2 = _reply()
        cand_cyc2["入模数值参数"] = _make_series_arm_slider_params()
        cand_cyc2["入模数值参数"]["机构"][0]["挂载点"] = "frontSlider"  # frontArm <-> frontSlider
        res_cyc2 = contract.assess_design(cand_cyc2, entries2)
        self.assertEqual(res_cyc2["状态"], "设计待澄清")
        self.assertTrue(any("环路" in msg for msg in res_cyc2["缺项"]), res_cyc2["缺项"])

        cand_cyc3, entries3 = _reply()
        cand_cyc3["入模数值参数"] = {
            "bodyMass": 50.0,
            "机构": [
                {"id": "m1", "类型": "直线伸缩", "挂载点": "m3", "sMin": 0, "sMax": 0.1, "maxForce": 100, "maxSpeed": 0.1},
                {"id": "m2", "类型": "直线伸缩", "挂载点": "m1", "sMin": 0, "sMax": 0.1, "maxForce": 100, "maxSpeed": 0.1},
                {"id": "m3", "类型": "直线伸缩", "挂载点": "m2", "sMin": 0, "sMax": 0.1, "maxForce": 100, "maxSpeed": 0.1},
            ],
            "轮组": [{"id": "w1", "挂载点": "车架", "dx": 0.2, "dz": 0.0, "radius": 0.12, "wheelInertia": 0.01}],
        }
        res_cyc3 = contract.assess_design(cand_cyc3, entries3)
        self.assertEqual(res_cyc3["状态"], "设计待澄清")
        self.assertTrue(any("环路" in msg for msg in res_cyc3["缺项"]), res_cyc3["缺项"])

        # 3. 悬空挂载 & 挂在轮组上
        cand_dang, entries4 = _reply()
        cand_dang["入模数值参数"] = _make_telescopic_nose_params()
        cand_dang["入模数值参数"]["轮组"][0]["挂载点"] = "nonExistentMech"
        cand_dang["入模数值参数"]["轮组"][1]["挂载点"] = "rear"
        res_dang = contract.assess_design(cand_dang, entries4)
        self.assertEqual(res_dang["状态"], "设计待澄清")
        joined = "\n".join(res_dang["缺项"])
        self.assertIn("不存在的机构 id", joined)
        self.assertIn("不能指向轮组", joined)

        # 4. 零伸缩轴、倒置区间、初态越界、非递增折线、长度错配、负值
        cand_bad, entries5 = _reply()
        cand_bad["入模数值参数"] = {
            "bodyMass": 40.0,
            "轮组": [
                {"id": "w1", "挂载点": "车架", "dx": 0.2, "dz": 0.0, "radius": -0.1, "wheelInertia": 0.0,
                 "driven": True, "torqueLimit": 0.0},
            ],
            "机构": [
                {"id": "s1", "类型": "直线伸缩", "挂载点": "车架", "dx": 0.3, "dz": 0.0,
                 "axisX": 0.0, "axisZ": 0.0, "sMin": 0.2, "sMax": 0.1, "maxForce": -10.0, "maxSpeed": 0.0},
                {"id": "a1", "类型": "转动摆臂", "挂载点": "车架", "dx": 0.2, "dz": 0.0,
                 "armDx": 0.25, "phiMinDeg": 10.0, "phiMaxDeg": 30.0, "maxTorque": 10.0, "maxOmega": 1.0},  # phiInitDeg 默认 0 越界
            ],
            "地形": {"类型": "自定义折线", "faces": [1.0, 1.0, 0.8], "levels": [0.0, 0.1]},
        }
        res_bad = contract.assess_design(cand_bad, entries5)
        self.assertEqual(res_bad["状态"], "设计待澄清")
        j = "\n".join(res_bad["缺项"])
        for needle in (
            "radius须为正数", "wheelInertia须为正数", "torqueLimit须为正数",
            "axisX²+axisZ²", "sMax", "maxForce须为非负数", "maxSpeed须为正数",
            "phiInitDeg", "levels长度",
        ):
            self.assertIn(needle, j)

        # 单独测试 faces 非递增
        with self.assertRaisesRegex(ValueError, "严格递增"):
            schema.evaluate_terrain_profile({"类型": "自定义折线", "faces": [1.0, 1.0], "levels": [0.0, 0.1, 0.2]})
        with self.assertRaisesRegex(ValueError, "严格递增"):
            schema.evaluate_terrain_profile({"类型": "自定义折线", "faces": [2.0, 1.5], "levels": [0.0, 0.1, 0.2]})

    def test_chassis_mount_requires_dx_dz_and_default_sinit_out_of_range_and_broken_draft_render_safe(self):
        cand, entries = _reply()
        cand["入模数值参数"] = {
            "bodyMass": 30.0,
            "轮组": [
                {"id": "w1", "挂载点": "车架", "radius": 0.12, "wheelInertia": 0.01, "contactK": -1.0, "driven": "yes"},
            ],
            "机构": [
                {"id": "s1", "类型": "直线伸缩", "挂载点": "车架", "sMin": 0.05, "sMax": 0.15,
                 "maxForce": 100.0, "maxSpeed": 0.1, "控制模式": "未知模式"},  # 缺 dx/dz 且默认 sInit=0 < 0.05
            ],
            "地形": {"类型": "未知类型"},
        }
        res = contract.assess_design(cand, entries)
        self.assertEqual(res["状态"], "设计待澄清")
        joined = "\n".join(res["缺项"])
        for needle in ("dx缺失", "dz缺失", "contactK须为正数", "driven须为布尔值", "sInit", "控制模式无效", "地形.类型无效"):
            self.assertIn(needle, joined)
        # 即使草案多处损坏，format_model_param_rows 仍须安全渲染不抛异常（服务 inspect-design）
        rows = schema.format_model_param_rows(cand["入模数值参数"], contract.MODEL_PARAM_SPEC)
        self.assertTrue(any(k == "拓扑结构" for k, _ in rows))
        self.assertTrue(any(k == "地形摘要" and "定义待修正" in str(v) for k, v in rows))

    def test_m21_negative_steiner_inertia_unknown_keys_and_legacy_stair_bury_blocked(self):
        # 1. 子体平行轴惯量超过整车 pitchInertia -> 车架净俯仰惯量 <= 0 硬拦
        cand_in, entries = _reply()
        cand_in["入模数值参数"] = {
            "俯仰惯量口径": "轮组锁定",
            "bodyMass": 25.0,
            "pitchInertia": 0.8,  # 2 组 3kg 轮子在 ±0.5m 仅平行轴项就 1.5 kg·m² > 0.8
            "initialBodyZ": 0.12,
            "轮组": [
                {"id": "front", "挂载点": "车架", "dx": 0.5, "dz": 0.0, "radius": 0.12, "wheelInertia": 0.02, "wheelMass": 3.0},
                {"id": "rear", "挂载点": "车架", "dx": -0.5, "dz": 0.0, "radius": 0.12, "wheelInertia": 0.02, "wheelMass": 3.0},
            ],
        }
        res_in = contract.assess_design(cand_in, entries)
        self.assertEqual(res_in["状态"], "设计待澄清")
        self.assertTrue(any("车架净俯仰惯量不足" in msg for msg in res_in["缺项"]), res_in["缺项"])

        # 2. 拼错/未定义键名拦截 + 正确键名提示（杜绝静默回退 M1 默认值）
        cand_typo, entries2 = _reply()
        cand_typo["入模数值参数"] = _make_series_arm_slider_params()
        cand_typo["入模数值参数"]["轮组"][0]["wheel_mass"] = 2.5
        cand_typo["入模数值参数"]["机构"][0]["phiInit"] = 25.0
        cand_typo["入模数值参数"]["机构"][1]["slideMass"] = 1.8
        cand_typo["入模数值参数"]["地形"]["startX"] = 1.0
        cand_typo["入模数值参数"]["轮组"][1]["extraUnknown"] = 42
        res_typo = contract.assess_design(cand_typo, entries2)
        self.assertEqual(res_typo["状态"], "设计待澄清")
        joined = "\n".join(res_typo["缺项"])
        for needle in (
            "wheel_mass", "wheelMass",
            "phiInit", "phiInitDeg",
            "slideMass", "sliderMass",
            "startX", "firstRiserX",
            "extraUnknown",
        ):
            self.assertIn(needle, joined)

        # 3. 混写「结构化轮组 + 旧平铺楼梯标量（无地形块）」且前轮探入首阶实体 -> 仍须拦住深埋地下
        cand_mix, entries3 = _reply()
        cand_mix["入模数值参数"] = {
            "bodyMass": 35.0,
            "initialBodyX": 0.0,
            "initialBodyZ": 0.12,
            "firstRiserX": 0.30,
            "stepCount": 5,
            "stepRise": 0.16,
            "stepRun": 0.28,
            "轮组": [
                {"id": "front", "挂载点": "车架", "dx": 0.45, "dz": 0.0, "radius": 0.12, "wheelInertia": 0.015},
                {"id": "rear", "挂载点": "车架", "dx": -0.25, "dz": 0.0, "radius": 0.12, "wheelInertia": 0.015},
            ],
        }
        res_mix = contract.assess_design(cand_mix, entries3)
        self.assertEqual(res_mix["状态"], "设计待澄清")
        self.assertTrue(any("front" in msg and "深埋地下" in msg and "160.0 mm" in msg for msg in res_mix["缺项"]), res_mix["缺项"])


class MultibodySchemaReviewAndCLITests(unittest.TestCase):
    def test_reply_format_and_rules_include_m2_structured_guidance(self):
        for phrase in (
            "轮组", "机构", "地形", "动作策略", "整车总质量", "直线伸缩", "转动摆臂",
            "firstRiserX", "firstDropX", "stepDrop", "landingRun",
            "upRises", "upGaps", "downDrops", "downGaps", "faces", "levels",
            "cmX", "严禁使用未定义别名",
        ):
            self.assertIn(phrase, contract.REPLY_FORMAT)
        rules_text = (ROOT / "prompts" / "规格补全规则.txt").read_text(encoding="utf-8")
        for phrase in ("轮组", "机构", "地形", "动作策略", "车架净重", "质心偏置", "冻结键名"):
            self.assertIn(phrase, rules_text)

    def test_local_amendment_supports_structured_model_params(self):
        candidate, entries = _reply()
        entries[0].update({
            contract.FIELD_KEYS["field"]: "已知车辆质量", contract.FIELD_KEYS["option"]: "kg · 含本次载荷",
            contract.FIELD_KEYS["value"]: 40, contract.FIELD_KEYS["state"]: "用户锁定",
        })
        candidate["字段清单"][0].update({
            "字段名": "已知车辆质量", "用户原值": 40, "候选值": 40, "单位": "kg · 含本次载荷",
        })
        candidate["入模数值参数"] = _make_telescopic_nose_params()
        candidate["入模数值参数"]["机构"][0]["sInit"] = 0.25  # 越界 (> sMax=0.14)
        self.assertEqual(contract.assess_design(candidate, entries)["状态"], "设计待澄清")

        changes = [{
            "路径": ["入模数值参数", "机构", 0, "sInit"],
            "原值": 0.25,
            "新值": 0.02,
            "依据": "将鼻轮伸缩初值修订至合法行程 [0, 0.14] 内",
        }]
        review._amend_candidate(candidate, changes, entries)
        self.assertEqual(candidate["入模数值参数"]["机构"][0]["sInit"], 0.02)
        self.assertEqual(contract.assess_design(candidate, entries), {"状态": "可供审阅", "缺项": []})

        # 若企图用本地修订把 bodyMass 改成违背锁定原表值，assess_design 仍须拦截
        tamper = deepcopy(candidate)
        review._amend_candidate(tamper, [{
            "路径": ["入模数值参数", "bodyMass"],
            "原值": 40.0,
            "新值": 99.0,
            "依据": "试图偏离锁定质量",
        }], entries)
        res_tamper = contract.assess_design(tamper, entries)
        self.assertEqual(res_tamper["状态"], "设计待澄清")
        self.assertTrue(any("已知车辆质量" in msg for msg in res_tamper["缺项"]), res_tamper["缺项"])

    def test_real_review_brief_and_excel_rendering_for_telescopic_and_series_models(self):
        cases = (
            ("telescopic_nose", _make_telescopic_nose_params(), [
                "车架 → [liftNose(鼻轮直线伸缩机构·直线伸缩) → nose(可伸缩鼻轮组), front(前主轮组), rear(后主轮组)]",
                "整车 40 kg = 车架净重 35.3 kg + 轮组 3.2 kg + 机构 1.5 kg",
                "轮组清单（3 组）",
                "离地间隙 +120.0 mm",
                "离地间隙 0.0 mm",
                "机构清单（1 组）",
                "策略：上阶伸至0.105m抬车头，登顶收至0.01m",
                "双向对称｜上行 10 级 + 顶平台 1.2 m + 下行 10 级",
            ]),
            ("series_arm_slider", _make_series_arm_slider_params(), [
                "frontArm(前转动摆臂·转动摆臂) → frontSlider(摆臂末端伸缩腿·直线伸缩) → frontAux(前摆臂伸缩辅助轮)",
                "整车 48 kg = 车架净重 42 kg + 轮组 3 kg + 机构 3 kg",
                "轮组清单（3 组）",
                "机构清单（2 组）",
                "策略：平地保持+30°避障，遇首阶下压支撑并抬高前主轮",
                "策略：跨阶时配合摆臂微调触地高度，回程收至0.02m",
                "纯上｜3 级变阶",
            ]),
        )

        with TemporaryDirectory(dir=ROOT, prefix="tm2_") as tmp:
            tmp_path = Path(tmp)
            projects_root = tmp_path / "projects"

            def run_v13(*argv: str) -> tuple[int, str]:
                out = StringIO()
                with patch.object(v13, "PROJECTS", projects_root), \
                        patch.object(sys, "argv", ["v13", *argv]), \
                        redirect_stdout(out):
                    rc = v13.main()
                return rc, out.getvalue()

            for proj_name, model_params, expected_snippets in cases:
                with self.subTest(case=proj_name):
                    self.assertEqual(run_v13("new", proj_name, "--need", f"合成验收：{proj_name}")[0], 0)
                    self.assertEqual(run_v13("preview", proj_name)[0], 0)

                    proj_dir = projects_root / proj_name
                    record = cli.resolve_record_dir(proj_dir, None)
                    preview_dir, req_sha = cli.resolve_preview_id(record, None)
                    _, _, entries = v13.bound_request(record, req_sha, v13.TEMPLATE, v13.FORM)

                    cand, _ = _reply()
                    cand["字段清单"] = [
                        _field(row, None, row["模板单位或口径"], "未指定", None, row["J 用途"]) for row in entries
                    ]
                    cand["入模数值参数"] = model_params
                    fixture_path = tmp_path / f"{proj_name}.json"
                    fixture_path.write_bytes(req_mod.json_bytes({
                        "id": f"m2-{proj_name}",
                        "choices": [{"finish_reason": "stop", "message": {
                            "role": "assistant", "content": json.dumps(cand, ensure_ascii=False),
                        }}],
                    }))

                    rc_des, out_des = run_v13("design", proj_name, "--fixture", str(fixture_path))
                    self.assertEqual(rc_des, 0, out_des)

                    rc_brief, out_brief = run_v13("review", proj_name, "--brief")
                    self.assertEqual(rc_brief, 0, out_brief)
                    for snippet in expected_snippets:
                        self.assertIn(snippet, out_brief)
                    # 验证工程符号仅首次出现时解释一次，后续直接简写不重复
                    self.assertEqual(out_brief.count("R(半径)="), 1)
                    self.assertEqual(out_brief.count("I(单组自转惯量)="), 1)
                    self.assertEqual(out_brief.count("m(单组重)="), 1)
                    self.assertEqual(out_brief.count("相对质心 +x向前/+z向上"), 1)
                    self.assertEqual(out_brief.count("位置伺服：按目标位移/角度跟踪"), 1)
                    self.assertIn("车架净参补偿", out_brief)
                    self.assertIn("cmX=", out_brief)
                    self.assertIn("I_chassis=", out_brief)
                    self.assertIn("整车与接触参数", out_brief)
                    self.assertIn("仿真求解设置", out_brief)
                    self.assertIn("contactK (轮胎接触刚度)", out_brief)
                    self.assertIn("stop_time_s (仿真观察总时长)", out_brief)
                    # 绝无原始 JSON 串直接裸露给用户
                    self.assertNotIn('{"id":', out_brief)
                    self.assertNotIn('[{"id":', out_brief)
                    self.assertNotIn('"wheelInertia":', out_brief)

                    design_id = cli.resolve_design_id(proj_dir, None)
                    plan_dir = req_mod.locate_saved(proj_dir / "设计审阅", "方案", design_id)
                    wb_path = plan_dir / review.WORKBOOK
                    self.assertTrue(wb_path.is_file())

                    wb = load_workbook(wb_path, data_only=False, read_only=True)
                    try:
                        self.assertEqual(wb.sheetnames, ["整车设计", "设计参数", "验证与修订"])
                        param_texts = [
                            str(cell.value) for row in wb["设计参数"].iter_rows() for cell in row
                            if cell.value is not None
                        ]
                        joined_excel = "\n".join(param_texts)
                        for snippet in expected_snippets:
                            self.assertIn(snippet, joined_excel)
                        self.assertNotIn('{"id":', joined_excel)
                        self.assertNotIn('"wheelInertia":', joined_excel)
                    finally:
                        wb.close()

                    # 验证 _presentation 与完整终端摘录一致且无裸 JSON
                    version = json.loads((plan_dir / review.VERSION).read_bytes())
                    sheets, terminal = review._presentation(version, design_id)
                    self.assertIn("设计参数", sheets)
                    term_text = terminal.decode("utf-8")
                    for snippet in expected_snippets:
                        self.assertIn(snippet, term_text)
                    self.assertNotIn('{"id":', term_text)


class ServoGainPolicyTests(unittest.TestCase):
    """版本化伺服增益策略 rated_v1 / legacy_fixed 数值、透传、防覆盖与历史兼容单测。"""

    def _make_b560_like_candidate(
        self,
        *,
        explicit_kv: float | None = None,
        explicit_kw: float | None = None,
        slider_force: float = 1000.0,
        slider_speed: float = 0.007,
        arm_torque: float = 180.0,
        arm_omega: float = 0.35,
    ) -> dict:
        arm: dict = {
            "id": "arm_pivot",
            "名称": "前置摆动臂",
            "类型": "转动摆臂",
            "挂载点": "车架",
            "dx": 0.40,
            "dz": -0.0423,
            "armDx": 0.14,
            "armDz": 0.0,
            "phiMinDeg": -85.0,
            "phiMaxDeg": 70.0,
            "phiInitDeg": 5.0,
            "maxTorque": arm_torque,
            "maxOmega": arm_omega,
            "armMass": 2.0,
            "控制模式": "位置伺服",
        }
        if explicit_kw is not None:
            arm["kw"] = explicit_kw

        slider: dict = {
            "id": "nose_slider",
            "名称": "摆臂伸缩段",
            "类型": "直线伸缩",
            "挂载点": "arm_pivot",
            "dx": 0.0,
            "dz": 0.0,
            "axisX": 1.0,
            "axisZ": 0.0,
            "sMin": 0.0,
            "sMax": 0.10,
            "sInit": 0.015,
            "maxForce": slider_force,
            "maxSpeed": slider_speed,
            "sliderMass": 4.0,
            "控制模式": "位置伺服",
        }
        if explicit_kv is not None:
            slider["kv"] = explicit_kv

        params = {
            "俯仰惯量口径": "轮组锁定",
            "bodyMass": 80.9,
            "pitchInertia": 10.5,
            "initialBodyX": 0.0,
            "initialBodyZ": 0.2223,
            "initialPitch": 0.0,
            "gravity": 9.81,
            "contactK": 1.0e6,
            "contactC": 1000.0,
            "frictionMu": 0.90,
            "slipScale": 0.01,
            "轮组": [
                {"id": "front_main", "名称": "前主轮", "挂载点": "车架", "dx": 0.28, "dz": -0.0423,
                 "radius": 0.18, "wheelMass": 10.0, "wheelInertia": 0.147, "driven": True, "torqueLimit": 100.0},
                {"id": "rear_main", "名称": "后主轮", "挂载点": "车架", "dx": -0.28, "dz": -0.0423,
                 "radius": 0.18, "wheelMass": 10.0, "wheelInertia": 0.147, "driven": True, "torqueLimit": 100.0},
                {"id": "nose_wheel", "名称": "鼻轮", "挂载点": "nose_slider", "dx": 0.0, "dz": 0.0,
                 "radius": 0.07, "wheelMass": 9.0, "wheelInertia": 0.023, "driven": True, "torqueLimit": 17.0},
            ],
            "机构": [arm, slider],
            "地形": {
                "类型": "纯上",
                "firstRiserX": 5.5,
                "stepCount": 6,
                "stepRise": 0.155,
                "stepRun": 0.29,
            },
            "stop_time_s": 60.0,
            "output_interval_s": 0.01,
            "max_step_s": 0.002,
            "tolerance": 1e-5,
            "求解器": "DASSL",
        }
        return {
            "方案概述": "B560 低速大推力伺服增益测试方案",
            "字段清单": [{"字段名": "已知车辆质量", "单位": "kg", "候选值": 80.9, "说明": "确认"}],
            "整车设计": {"部件": [], "连接": []},
            "入模数值参数": params,
        }

    def test_helper_formulas_b560_floor_clamp_and_legacy(self):
        # 1. B560 低速大推力机构：rated_v1 自动解锁 100% 额定静态出力（含 1.25x 裕度）
        kv_b560 = schema.default_prismatic_kv(1000.0, 0.007)
        kw_b560 = schema.default_revolute_kw(180.0, 0.35)
        self.assertEqual(kv_b560, 178571.4286)
        self.assertEqual(kw_b560, 642.8571)
        self.assertGreaterEqual(kv_b560 * 0.007, 1000.0)
        self.assertGreaterEqual(kw_b560 * 0.35, 180.0)

        # 2. 高速小力机构不低于基础默认值 3000 / 200
        self.assertEqual(schema.default_prismatic_kv(300.0, 0.18), 3000.0)
        self.assertEqual(schema.default_revolute_kw(40.0, 1.5), 200.0)

        # 3. 极端超高比值正确钳位于 PRISMATIC_MAX_AUTO_KV / REVOLUTE_MAX_AUTO_KW
        self.assertEqual(schema.default_prismatic_kv(5000.0, 0.001), schema.PRISMATIC_MAX_AUTO_KV)
        self.assertEqual(schema.default_revolute_kw(2000.0, 0.05), schema.REVOLUTE_MAX_AUTO_KW)

        # 4. 非正数 / 非有限值安全回退基础默认值
        for bad_f, bad_v in ((0.0, 0.007), (-100.0, 0.007), (1000.0, 0.0), (1000.0, -0.01), (float("nan"), 0.007)):
            self.assertEqual(schema.default_prismatic_kv(bad_f, bad_v), 3000.0)
        for bad_t, bad_w in ((0.0, 0.35), (-50.0, 0.35), (180.0, 0.0), (180.0, -0.2), (180.0, float("inf"))):
            self.assertEqual(schema.default_revolute_kw(bad_t, bad_w), 200.0)

        # 5. legacy_fixed 始终返回基础默认值 3000 / 200
        self.assertEqual(schema.default_prismatic_kv(1000.0, 0.007, policy=schema.SERVO_GAIN_POLICY_LEGACY), 3000.0)
        self.assertEqual(schema.default_revolute_kw(180.0, 0.35, policy=schema.SERVO_GAIN_POLICY_LEGACY), 200.0)

    def test_extract_multibody_mapping_rated_vs_legacy_and_explicit_override_preserved(self):
        cand = self._make_b560_like_candidate()

        # 1. 默认走 rated_v1，写入 servo_gain_policy="rated_v1" 并解锁 B560 额定出力
        req_rated = mbm.extract_multibody_mapping({"整车候选": cand})
        self.assertEqual(req_rated["servo_gain_policy"], schema.SERVO_GAIN_POLICY_RATED)
        self.assertEqual(req_rated["parameters"]["nose_slider_kv"], 178571.4286)
        self.assertEqual(req_rated["parameters"]["arm_pivot_kw"], 642.8571)
        self.assertTrue(req_rated["source"]["nose_slider_kv"].get("defaulted"))
        self.assertTrue(req_rated["source"]["arm_pivot_kw"].get("defaulted"))

        # 2. legacy_fixed 严格保留 3000 / 200 且输出字典绝不含 servo_gain_policy 键
        req_legacy = mbm.extract_multibody_mapping(
            {"整车候选": cand}, servo_gain_policy=schema.SERVO_GAIN_POLICY_LEGACY
        )
        self.assertNotIn("servo_gain_policy", req_legacy)
        self.assertEqual(req_legacy["parameters"]["nose_slider_kv"], 3000.0)
        self.assertEqual(req_legacy["parameters"]["arm_pivot_kw"], 200.0)
        self.assertEqual(req_legacy["source"]["nose_slider_kv"]["quote"], "入模数值参数.机构[nose_slider].kv=3000.0")
        self.assertEqual(req_legacy["source"]["arm_pivot_kw"]["quote"], "入模数值参数.机构[arm_pivot].kw=200.0")

        # 3. 显式给定 kv / kw（含小于默认与 0.0）绝对不被覆盖
        for exp_kv, exp_kw in ((4200.0, 310.0), (0.0, 0.0), (250000.0, 3500.0)):
            with self.subTest(exp_kv=exp_kv, exp_kw=exp_kw):
                cand_exp = self._make_b560_like_candidate(explicit_kv=exp_kv, explicit_kw=exp_kw)
                req_exp = mbm.extract_multibody_mapping({"整车候选": cand_exp})
                self.assertEqual(req_exp["servo_gain_policy"], schema.SERVO_GAIN_POLICY_RATED)
                self.assertEqual(req_exp["parameters"]["nose_slider_kv"], exp_kv)
                self.assertEqual(req_exp["parameters"]["arm_pivot_kw"], exp_kw)
                self.assertNotIn("defaulted", req_exp["source"]["nose_slider_kv"])
                self.assertNotIn("defaulted", req_exp["source"]["arm_pivot_kw"])

        # 4. 未知策略必须报错
        with self.assertRaisesRegex(mbm.MultibodyMappingError, "不支持的伺服增益策略"):
            mbm.extract_multibody_mapping({"整车候选": cand}, servo_gain_policy="unknown_policy_v99")

    def test_confirmed_mapping_and_design_generation_mapping_legacy_new_and_tamper_guards(self):
        cand = self._make_b560_like_candidate()
        with TemporaryDirectory() as td:
            tmp = Path(td)

            def _make_proj(dirname: str) -> tuple[Path, str, dict]:
                project = tmp / dirname
                input_id = "1" * 64
                req_id = "2" * 64
                design_id = "3" * 64
                (project / "读表记录" / input_id).mkdir(parents=True)
                (project / "读表记录" / input_id / "设计输入.json").write_bytes(
                    req_mod.json_bytes({"任务原文": "B560 伺服增益兼容测试", "三页规格": []})
                )
                version = {"输入记录": input_id, "请求SHA256": req_id, "整车候选": cand}
                return project, design_id, version

            # A. 新项目：gen.mapping() 默认落盘 rated_v1，confirmed_mapping(check_current=True) 通过
            proj_new, did_new, ver_new = _make_proj("proj_rated")
            _, req_new = gen.mapping(proj_new, did_new, ver_new)
            self.assertEqual(req_new["servo_gain_policy"], schema.SERVO_GAIN_POLICY_RATED)
            self.assertEqual(req_new["parameters"]["nose_slider_kv"], 178571.4286)
            self.assertEqual(req_new["parameters"]["arm_pivot_kw"], 642.8571)
            # 再次调用 gen.mapping() 验证幂等
            _, req_new_again = gen.mapping(proj_new, did_new, ver_new)
            self.assertEqual(req_new_again, req_new)

            manifest_new = dict(req_new, model_name="RatedDemo")
            with patch.object(review, "load_confirmed_design", return_value={"设计版本": ver_new}):
                sha_new, mapped_cand = server.confirmed_mapping(proj_new, manifest_new, check_current=True)
                self.assertEqual(len(sha_new), 64)
                self.assertEqual(mapped_cand, cand)

                # 篡改新格式 manifest 缺失 servo_gain_policy -> 严格报错
                bad_man_missing = dict(manifest_new)
                bad_man_missing.pop("servo_gain_policy")
                with self.assertRaisesRegex(ValueError, "不一致"):
                    server.confirmed_mapping(proj_new, bad_man_missing, check_current=True)

                # 篡改新格式映射要求.json 中的 kv 参数 -> 严格报错
                mpath_new = proj_new / "生成条件" / did_new / "映射要求.json"
                orig_new_bytes = mpath_new.read_bytes()
                tampered_new = deepcopy(req_new)
                tampered_new["parameters"]["nose_slider_kv"] = 3000.0
                mpath_new.write_bytes(req_mod.json_bytes(tampered_new))
                bad_man_kv = deepcopy(manifest_new)
                bad_man_kv["parameters"]["nose_slider_kv"] = 3000.0
                with self.assertRaisesRegex(ValueError, "不一致"):
                    server.confirmed_mapping(proj_new, bad_man_kv, check_current=True)
                with self.assertRaisesRegex(ValueError, "不同"):
                    gen.mapping(proj_new, did_new, ver_new)

                # 篡改 servo_gain_policy 为非法值 -> 严格报错
                tampered_pol = deepcopy(req_new)
                tampered_pol["servo_gain_policy"] = "bogus_v99"
                mpath_new.write_bytes(req_mod.json_bytes(tampered_pol))
                bad_man_pol = deepcopy(manifest_new)
                bad_man_pol["servo_gain_policy"] = "bogus_v99"
                with self.assertRaises(ValueError):
                    server.confirmed_mapping(proj_new, bad_man_pol, check_current=True)
                mpath_new.write_bytes(orig_new_bytes)

            # B. 历史旧格式归档（无 servo_gain_policy 键、kv=3000/kw=200）：confirmed_mapping 与 gen.mapping 均零差异通过
            proj_old, did_old, ver_old = _make_proj("proj_legacy")
            _, req_old = gen.mapping_requirements(
                proj_old, did_old, ver_old, servo_gain_policy=schema.SERVO_GAIN_POLICY_LEGACY
            )
            self.assertNotIn("servo_gain_policy", req_old)
            self.assertEqual(req_old["parameters"]["nose_slider_kv"], 3000.0)
            self.assertEqual(req_old["parameters"]["arm_pivot_kw"], 200.0)
            mpath_old = proj_old / "生成条件" / did_old / "映射要求.json"
            mpath_old.parent.mkdir(parents=True)
            mpath_old.write_bytes(req_mod.json_bytes(req_old))

            # gen.mapping() 对已落盘旧归档原样验证通过（不破坏、不误报错）
            _, req_old_checked = gen.mapping(proj_old, did_old, ver_old)
            self.assertEqual(req_old_checked, req_old)

            manifest_old = dict(req_old, model_name="LegacyDemo")
            with patch.object(review, "load_confirmed_design", return_value={"设计版本": ver_old}):
                sha_old, _ = server.confirmed_mapping(proj_old, manifest_old, check_current=True)
                self.assertEqual(len(sha_old), 64)

                # 在旧格式 manifest 上伪造注入 servo_gain_policy -> 严格报错
                bad_old_man = dict(manifest_old, servo_gain_policy=schema.SERVO_GAIN_POLICY_RATED)
                with self.assertRaisesRegex(ValueError, "不一致"):
                    server.confirmed_mapping(proj_old, bad_old_man, check_current=True)

                # 在旧格式映射要求.json 中篡改 kw 参数 -> 严格报错
                tampered_old = deepcopy(req_old)
                tampered_old["parameters"]["arm_pivot_kw"] = 999.0
                mpath_old.write_bytes(req_mod.json_bytes(tampered_old))
                bad_old_kw = deepcopy(manifest_old)
                bad_old_kw["parameters"]["arm_pivot_kw"] = 999.0
                with self.assertRaisesRegex(ValueError, "不一致"):
                    server.confirmed_mapping(proj_old, bad_old_kw, check_current=True)

    def test_brief_review_displays_rated_v1_servo_gains_without_altering_full_presentation(self):
        cand = self._make_b560_like_candidate()
        params = cand["入模数值参数"]
        brief_rows = dict(schema.format_model_param_rows(params, contract.MODEL_PARAM_SPEC, hide_redundant_planar_keys=True))
        full_rows = dict(schema.format_model_param_rows(params, contract.MODEL_PARAM_SPEC, hide_redundant_planar_keys=False))

        brief_mech = brief_rows["机构清单（2 组）"]
        full_mech = full_rows["机构清单（2 组）"]
        self.assertIn("伺服 kv=178571.4286 N·s/m(rated_v1)", brief_mech)
        self.assertIn("伺服 kw=642.8571 N·m·s/rad(rated_v1)", brief_mech)
        # 完整审阅渲染（用于 终端审阅.txt SHA-256 验真）不含新后缀，确保历史归档零破坏
        self.assertNotIn("rated_v1", full_mech)

        cand_exp = self._make_b560_like_candidate(explicit_kv=5000.0, explicit_kw=350.0)
        brief_exp = dict(
            schema.format_model_param_rows(
                cand_exp["入模数值参数"], contract.MODEL_PARAM_SPEC, hide_redundant_planar_keys=True
            )
        )["机构清单（2 组）"]
        self.assertIn("伺服 kv=5000 N·s/m(显式)", brief_exp)
        self.assertIn("伺服 kw=350 N·m·s/rad(显式)", brief_exp)

    def test_real_b560_historical_archives_readonly_bit_exact_legacy_and_rated_v1_unlock(self):
        checked = 0
        for proj_name, slider_id, arm_id in (
            ("B560终验01", "armExtend", "armSwing"),
            ("B560闭环对照03", "nose_slider", "arm_pivot"),
        ):
            proj = ROOT / "projects" / proj_name
            if not proj.is_dir():
                continue
            mapping_files = list((proj / "生成条件").glob("*/映射要求.json"))
            if not mapping_files:
                continue
            mpath = mapping_files[0]
            design_id = mpath.parent.name
            conf_path = proj / "设计审阅" / f"确认-{design_id}" / "确认设计.json"
            if not conf_path.is_file():
                continue
            raw_saved = mpath.read_bytes()
            saved = json.loads(raw_saved)
            confirmed = json.loads(conf_path.read_bytes())
            version = confirmed["设计版本"]
            snapshot = json.loads((proj / "读表记录" / version["输入记录"] / "设计输入.json").read_bytes())

            policy = saved.get("servo_gain_policy") or schema.SERVO_GAIN_POLICY_LEGACY
            rebuilt_spec = mbm.extract_multibody_mapping(version, snapshot, servo_gain_policy=policy)
            rebuilt = {"design_sha256": design_id, "input_sha256": version["输入记录"], **rebuilt_spec}
            self.assertEqual(saved, rebuilt, f"{proj_name} legacy rebuild dict mismatch")
            self.assertEqual(raw_saved, req_mod.json_bytes(rebuilt), f"{proj_name} legacy rebuild bytes mismatch")
            self.assertNotIn("servo_gain_policy", rebuilt)

            rated_spec = mbm.extract_multibody_mapping(version, snapshot)
            self.assertEqual(rated_spec["servo_gain_policy"], schema.SERVO_GAIN_POLICY_RATED)
            self.assertEqual(rated_spec["parameters"][f"{slider_id}_kv"], 178571.4286)
            self.assertEqual(rated_spec["parameters"][f"{arm_id}_kw"], 642.8571)
            checked += 1
        if checked == 0:
            self.skipTest("本地缺少 B560 归档目录，跳过真实归档只读回归。")


if __name__ == "__main__":
    unittest.main()
