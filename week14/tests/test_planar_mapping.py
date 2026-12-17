"""Round-trip automatic generation requirements with independent, synthetic inputs."""

from copy import deepcopy
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import design_generation as generation
import design_review
from planar_mapping import PlanarMappingError, _normalize_sci_text, extract_planar_mapping
from week14 import design_tool_server


def fixture():
    measurements = {
        "小车结构说明": ("前后主轴与车架刚性连接，另有固定高置鼻轮。", "文字"),
        "轮组清单与驱动分配": ("前后主轮各一对，固定鼻轮一对。", "文字"),
        "已知车辆质量": (51000, "g"),
        "整车俯仰转动惯量": (16, "kg·m²"),
        "主轮外径": (32, "cm"),
        "辅助轮外径": (0.2, "m"),
        "轮轴安装位置（可填轴距和高低差）": (
            "相对质心（沿车头 x、向上 z）：鼻(+45,+9)、前主(+18,0)、后主(−21,0) cm。", "文字"),
        "轮组转动惯量": ("鼻/前主/后主组自转惯量分别为0.03、0.223、0.223 kg·m²，每组含左右轮。", "kg·m²"),
        "主驱动额定扭矩": (13.5, "N·m/轮"),
        "辅助驱动额定扭矩": ("9 N·m/组，4.5 N·m/轮。", "N·m"),
        "驱动与控制策略": ("速度目标+0.33 m/s、误差尺度0.25 m/s。", "文字"),
        "接触参数与试验数据": (
            "法向等效刚度18.5 kN/m，阻尼0.75 kN·s/m；摩擦系数0.61，小滑移过渡尺度0.007 m/s。", "文字"),
        "起步状态": (
            "质心初始 x=0 m、z=0.163 m，下层地面 z=0。俯仰角、整车水平/竖直速度、"
            "俯仰角速度和环向轮速均为0。", "文字"),
        "连续台阶数": (5, "级"),
        "台阶高度": (12, "cm"),
        "踏步深度": (0.3, "m"),
        "特殊台阶说明": (
            "上行第4、5级高14、9 cm，进入该级竖面的水平间距分别为25、15 cm。下行按几何镜像。", "文字"),
        "起点、平台与出口": (
            "上行首级 x=1.20 m，上行末级 x=2.20 m，末级踏面0.30 m，顶部平台1.50 m。"
            "下行入口 x=4.00 m，末级竖面 x=5.00 m，出口基准 x=5.30 m。总高0.59 m。", "文字"),
        "指定的建模与仿真设置": (
            "g=9.8 m/s²，整车水平粘性阻尼20 N·s/m，俯仰粘性阻尼14 N·m·s/rad。"
            "观察窗0–80 s，DASSL，容差2e-6，最大内部步长0.004 s，输出间隔0.02 s。", "文字"),
    }
    rows = [{"字段名": key, "候选值": value, "单位": unit, "来源类别": "用户给定"}
            for key, (value, unit) in measurements.items()]
    snapshot = {
        "三页规格": [
            {"field": "已知车辆质量", "option": "kg · 含本次载荷"},
            {"field": "整车俯仰转动惯量", "source": "轮组锁定时整车质心的俯仰等效惯量。"},
        ],
        "任务原文": (
            "沿+x依次正向上5级、通过顶部平台、车头朝前下5级。"
            "三组轮后缘均通过上行末级竖面后0.40 m（x=2.6 m），各轮底不低于该级顶面减0.2倍轮半径。"
            "下楼时主轮轮心依序沿+x越过x=4 m。最终越过下楼出口基准后0.4 m（x=5.7 m）。"
            "轮心进入地形实体的距离容差1e-7 m，接触压入量除以对应轮半径不大于0.20，"
            "能量平衡残差绝对值除以 max(1 J, |机械能变化| + |累计驱动功| + 累计耗散能) 不大于0.01。"
            "0–80 s 是数值观察窗。"
        ),
    }
    return {"整车候选": {"字段清单": rows}}, snapshot


def replace_field(version, field, value=None, *, unit=None):
    (row,) = [row for row in version["整车候选"]["字段清单"] if row["字段名"] == field]
    if value is not None:
        row["候选值"] = value
    if unit is not None:
        row["单位"] = unit


class PlanarMappingTest(unittest.TestCase):
    def test_dimensions_and_role_bound_parameters(self):
        version, snapshot = fixture()
        mapping = extract_planar_mapping(version, snapshot)
        parameters = mapping["parameters"]
        self.assertEqual(len(parameters), 35)
        expected = {"bodyMass": 51, "radiusNose": .1, "radiusMain": .16, "axleXRear": -.21,
                    "torqueLimitMain": 27, "torqueLimitNose": 9, "lastRise19": .14, "lastRise20": .09,
                    "gap19": .25, "gap20": .15, "contactK": 18500, "contactC": 750,
                    "upExitX": 2.6, "downExitX": 5.7}
        self.assertEqual({name: parameters[name] for name in expected}, expected)
        self.assertEqual(mapping["settings"], {
            "stop_time_s": 80, "output_interval_s": .02, "intervals": 4000, "tolerance": 2e-6, "max_step_s": .004
        })
        self.assertTrue({"mechanicalEnergy", "driveWork", "dissipatedEnergy", "penetrationRear",
                         "centerIntrusionNose", "contactXFront", "contactUpRear"} <= set(mapping["outputs"]))
        self.assertEqual(len(mapping["outputs"]), len(set(mapping["outputs"])))
        self.assertEqual(mapping["source"]["torqueLimitNose"]["quote"], "9 N·m/组")

    def test_invalid_or_conflicting_units_and_scope_are_rejected(self):
        version, snapshot = fixture()
        for field, value, issue in (
            ("辅助驱动额定扭矩", "9 N·m/组，5 N·m/轮。", "扭矩不一致"),
            ("接触参数与试验数据", "法向刚度18.5 kN，阻尼0.75 kN·s/m。", "接触参数"),
            ("驱动与控制策略", "目标+0.33 m/s、误差尺度0.25 m/s、目标+0.34 m/s。", "驱动与控制"),
            ("特殊台阶说明", "上行第3、5级高14、9 cm。下行按几何镜像。", "特殊台阶"),
        ):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, issue):
                changed = deepcopy(version)
                replace_field(changed, field, value)
                extract_planar_mapping(changed, snapshot)
        replace_field(version, "主驱动额定扭矩", unit="N·m")
        with self.assertRaisesRegex(ValueError, "主驱动额定扭矩"):
            extract_planar_mapping(version, snapshot)

    def test_task_anchors_and_frozen_settings_match_design(self):
        version, snapshot = fixture()
        for old, new, issue in (
            ("沿+x越过x=4 m", "沿+x越过x=4.2 m", "进出线"),
            ("0–80 s", "0–81 s", "观察窗"),
            ("不大于0.20", "不大于0.25", "可信度阈值"),
        ):
            with self.subTest(issue=issue), self.assertRaisesRegex(ValueError, issue):
                changed = {**snapshot, "任务原文": snapshot["任务原文"].replace(old, new)}
                extract_planar_mapping(version, changed)

    def test_generation_and_tool_verify_same_frozen_mapping(self):
        version, snapshot = fixture()
        version["输入记录"] = "a" * 64
        design = "b" * 64
        with TemporaryDirectory() as directory:
            project = Path(directory)
            record = project / "读表记录" / version["输入记录"]
            record.mkdir(parents=True)
            (record / "设计输入.json").write_bytes(generation.json_bytes(snapshot))
            need, expected = generation.mapping_requirements(project, design, version)
            conditions = project / "生成条件" / design / "映射要求.json"
            self.assertFalse(conditions.exists())
            self.assertEqual(generation.mapping(project, design, version), (need, expected))
            self.assertEqual(generation.mapping(project, design, version), (need, expected))
            self.assertEqual(expected["design_sha256"], design)
            self.assertEqual(expected["input_sha256"], version["输入记录"])
            manifest = {**expected, "model_name": "Synthetic"}
            with patch.object(design_review, "load_confirmed_design", return_value={"设计版本": version}):
                _, candidate = design_tool_server.confirmed_mapping(project, manifest, check_current=True)
                self.assertEqual(candidate, version["整车候选"])
                modified = {**manifest, "optional_outputs": ["inventedSignal"]}
                with self.assertRaisesRegex(ValueError, "自动映射"):
                    design_tool_server.confirmed_mapping(project, modified, check_current=True)
                modified = {**expected, "source": {"bodyMass": "altered"}}
                conditions.write_bytes(generation.json_bytes(modified))
                with self.assertRaisesRegex(ValueError, "自动映射"):
                    design_tool_server.confirmed_mapping(project, modified, check_current=True)

    def test_existing_mapping_keeps_legacy_shape_and_evidence(self):
        version, snapshot = fixture()
        version["输入记录"] = "c" * 64
        version["整车候选"]["所需观测"] = [{"编号": "OBS-1"}]
        spec = {
            "parameters": {"mass": ["已知车辆质量", "51000", 51000, 0.001]},
            "outputs": ["xBody"], "optional_outputs": ["observation"], "required_design_observations": ["OBS-1"],
            "settings": {"stop_time_s": 48},
        }
        with TemporaryDirectory() as directory:
            project = Path(directory)
            record = project / "读表记录" / version["输入记录"]
            record.mkdir(parents=True)
            (record / "设计输入.json").write_bytes(generation.json_bytes(snapshot))
            authority = project / "执行授权"
            authority.mkdir()
            (authority / "参数映射.json").write_bytes(generation.json_bytes(spec))
            _, requirements = generation.mapping_requirements(project, "d" * 64, version)
            self.assertNotIn("mapping_schema", requirements)
            self.assertEqual(requirements["source"], spec["parameters"])
            self.assertEqual(requirements["parameters"], {"mass": 51.0})
            self.assertEqual(requirements["optional_outputs"], ["observation"])

    def test_sci_text_normalization_preserves_units(self):
        text = "重力9.81 m/s²；刚度1.0×10^6 N/m；惯量7.7 kg·m²；容差1×10^-8、10^-10、10⁶、2.5×10⁻³"
        norm = _normalize_sci_text(text)
        self.assertIn("9.81 m/s²", norm)
        self.assertIn("7.7 kg·m²", norm)
        self.assertIn("1.0e6 N/m", norm)
        self.assertIn("1e-8", norm)
        self.assertIn("1e-10", norm)
        self.assertIn("1e6", norm)
        self.assertIn("2.5e-3", norm)

    def test_b_grade_ai_completion_empty_snapshot_sci_notation_defaults_and_dual_inertia(self):
        version, snapshot = fixture()
        # Simulate empty snapshot I23 & mass option (AI-completed B-grade fields)
        snapshot["三页规格"] = [
            {"field": "已知车辆质量", "option": None},
            {"field": "整车俯仰转动惯量", "source": None},
        ]
        rows = {row["字段名"]: row for row in version["整车候选"]["字段清单"]}
        rows["已知车辆质量"].update({"单位": "kg（含本次载荷）", "候选值": 51, "依据与假设": "含本次载荷总质量。"})
        rows["整车俯仰转动惯量"].update({
            "来源类别": "AI推算",  # also verifies no-space normalization
            "候选值": 10.0,
            "单位": "kg·m²",
            "依据与假设": "按均布长方体估算 I_y=10.0；轮组自转惯量另按D11叠加。「初设近似，待实物核实」",
        })
        rows["主驱动额定扭矩"].update({"来源类别": "AI 推算", "候选值": 25, "单位": "N·m/轮"})
        rows["接触参数与试验数据"].update({
            "来源类别": "AI选值",
            "候选值": "μ=0.80；法向接触刚度1.0×10^6 N/m；法向阻尼1.0×10^3 N·s/m；接触只受压。",
        })
        rows["指定的建模与仿真设置"].update({
            "来源类别": "AI 选值",
            "候选值": (
                "二维平面，重力9.81 m/s²；观察窗0–80 s；变步长隐式求解器，"
                "相对容差1×10^-8、绝对容差1×10^-10、最大步长1×10^-3 s、采样间隔1×10^-2 s。"
            ),
        })

        mapping = extract_planar_mapping(version, snapshot)
        p = mapping["parameters"]
        s = mapping["source"]
        self.assertEqual(len(p), 35)
        # lockedPitchInertia = 10.0 + 0.03 + 2 * 0.223 = 10.476 (aligns with V13Planar.mo:370)
        self.assertAlmostEqual(p["lockedPitchInertia"], 10.476, places=9)
        self.assertEqual(s["lockedPitchInertia"]["inertia_basis"], "不含轮组自转")
        self.assertIn("wheelInertiaNose", s["lockedPitchInertia"]["formula"])
        self.assertEqual(s["lockedPitchInertia"]["source_category"], "AI 推算")
        self.assertEqual(p["torqueLimitMain"], 50.0)
        self.assertEqual(s["torqueLimitMain"]["source_category"], "AI 推算")
        self.assertEqual(p["contactK"], 1e6)
        self.assertEqual(p["contactC"], 1e3)
        self.assertEqual(p["frictionMu"], 0.8)
        self.assertEqual(s["contactK"]["source_category"], "AI 选值")
        self.assertEqual(p["gravity"], 9.81)
        # Traceable defaults
        self.assertEqual(p["slipScale"], 0.01)
        self.assertTrue(s["slipScale"]["defaulted"])
        self.assertEqual(p["bodyDamping"], 0.0)
        self.assertTrue(s["bodyDamping"]["defaulted"])
        self.assertEqual(p["pitchDamping"], 0.0)
        self.assertTrue(s["pitchDamping"]["defaulted"])
        self.assertEqual(mapping["settings"], {
            "stop_time_s": 80.0, "output_interval_s": 0.01, "max_step_s": 0.001,
            "tolerance": 1e-8, "intervals": 8000,
        })

        # Basis 1 ("轮组锁定" / "整体均布刚体总惯量") maps directly without adding wheel spin
        locked_ver = deepcopy(version)
        locked_rows = {row["字段名"]: row for row in locked_ver["整车候选"]["字段清单"]}
        locked_rows["整车俯仰转动惯量"]["依据与假设"] = "按整体均布刚体总惯量估算（含轮组锁定）。"
        locked_map = extract_planar_mapping(locked_ver, snapshot)
        self.assertAlmostEqual(locked_map["parameters"]["lockedPitchInertia"], 10.0, places=9)

        # Static/dynamic dual friction selects dynamic friction with note
        dual_ver = deepcopy(version)
        dual_rows = {row["字段名"]: row for row in dual_ver["整车候选"]["字段清单"]}
        dual_rows["接触参数与试验数据"]["候选值"] = "静摩擦系数0.85，动摩擦系数0.72；法向接触刚度1.0×10^6 N/m；法向阻尼1.0×10^3 N·s/m。"
        dual_map = extract_planar_mapping(dual_ver, snapshot)
        self.assertAlmostEqual(dual_map["parameters"]["frictionMu"], 0.72, places=9)
        self.assertIn("动摩擦", dual_map["source"]["frictionMu"]["note"])

    def test_structured_model_params_priority_and_fallback(self):
        version, snapshot = fixture()
        snapshot["三页规格"] = []
        rows = {row["字段名"]: row for row in version["整车候选"]["字段清单"]}
        rows["已知车辆质量"].update({"单位": "kg（含本次载荷）", "候选值": 51})
        rows["整车俯仰转动惯量"].update({"来源类别": "AI 推算", "候选值": 10.0, "依据与假设": "初设。"})
        # Provide partial structured params; remaining keys fall back to text seamlessly
        version["整车候选"]["入模数值参数"] = {
            "俯仰惯量口径": "不含轮组自转",
            "pitchInertia": 10.0,
            "contactK": 2.5e5,
            "contactC": 800.0,
            "frictionMu": 0.75,
            "slipScale": 0.008,
            "bodyDamping": 0.0,
            "pitchDamping": 0.0,
            "gravity": 9.81,
            "求解器": "DASSL",
        }
        mapping = extract_planar_mapping(version, snapshot)
        p = mapping["parameters"]
        s = mapping["source"]
        self.assertAlmostEqual(p["lockedPitchInertia"], 10.476, places=9)
        self.assertTrue(s["lockedPitchInertia"]["structured"])
        self.assertEqual(p["contactK"], 250000.0)
        self.assertTrue(s["contactK"]["structured"])
        self.assertEqual(p["frictionMu"], 0.75)
        self.assertEqual(p["slipScale"], 0.008)
        self.assertNotIn("defaulted", s["slipScale"])
        # Non-structured fields still resolved seamlessly from text/scalar
        self.assertEqual(p["bodyMass"], 51.0)
        self.assertEqual(p["torqueLimitMain"], 27.0)

    def test_planar_mapping_error_collects_structured_reasons_and_refuses_ambiguous_inertia(self):
        version, snapshot = fixture()
        snapshot["三页规格"] = []
        rows = {row["字段名"]: row for row in version["整车候选"]["字段清单"]}
        rows["小车结构说明"]["候选值"] = "四轮带活动摆臂构型。"
        rows["已知车辆质量"].update({"单位": "kg", "依据与假设": "空车质量"})
        rows["整车俯仰转动惯量"].update({"来源类别": "AI 推算", "依据与假设": "未说明物理口径的估值。"})
        rows["接触参数与试验数据"].update({"来源类别": "待核", "候选值": None})
        with self.assertRaises(PlanarMappingError) as ctx:
            extract_planar_mapping(version, snapshot)
        exc = ctx.exception
        self.assertIsInstance(exc, ValueError)
        codes = {item["code"] for item in exc.reasons}
        self.assertTrue({"unsupported_topology", "missing_mass_basis", "missing_inertia_basis",
                         "missing_or_unconfirmed_field"} <= codes, exc.reasons)
        for item in exc.reasons:
            self.assertEqual(set(item), {"code", "field", "parameter", "detail"})

    def test_r6_1_symmetric_wheel_inertia_structured_text_fallback_and_dedup_errors(self):
        # 1. Structured fast path omitting wheelInertiaRear (symmetric main wheels) + 不含轮组自转
        version, snapshot = fixture()
        rows = {row["字段名"]: row for row in version["整车候选"]["字段清单"]}
        rows["整车俯仰转动惯量"].update({"来源类别": "AI 推算", "候选值": 8.0, "依据与假设": "不含轮组自转。"})
        rows["轮组转动惯量"].update({
            "来源类别": "AI 推算",
            "候选值": "主轮组0.0571；鼻轮组0.00735",
            "单位": "kg·m²/组（含左右轮，绕横向轮轴）",
            "依据与假设": "均匀圆盘估算；每对相加；初设近似，待实物核实。",
        })
        rows["连续台阶数"].update({"单位": "级/每程"})
        version["整车候选"]["入模数值参数"] = {
            "俯仰惯量口径": "不含轮组自转",
            "pitchInertia": 8.0,
            "wheelInertiaNose": 0.00735,
            "wheelInertiaMain": 0.0571,
            "contactK": 50000,
            "contactC": 3000,
            "frictionMu": 0.8,
            "torqueLimitNose": 20,
        }
        mapping = extract_planar_mapping(version, snapshot)
        p = mapping["parameters"]
        self.assertEqual(len(p), 35)
        self.assertNotIn("wheelInertiaRear", p)
        self.assertIn("wheelInertiaRear", mapping["source"])
        self.assertEqual(mapping["source"]["wheelInertiaRear"]["symmetric_from"], "wheelInertiaMain")
        self.assertAlmostEqual(p["wheelInertiaNose"], 0.00735, places=9)
        self.assertAlmostEqual(p["wheelInertiaMain"], 0.0571, places=9)
        self.assertAlmostEqual(p["lockedPitchInertia"], 8.12155, places=9)
        self.assertEqual(p["stepCount"], 5)

        # 2. Explicit asymmetric wheelInertiaRear in structured params MUST still be rejected
        asym_ver = deepcopy(version)
        asym_ver["整车候选"]["入模数值参数"]["wheelInertiaRear"] = 0.06
        with self.assertRaises(PlanarMappingError) as asym_ctx:
            extract_planar_mapping(asym_ver, snapshot)
        self.assertTrue(any(r["parameter"] == "axleLayout" for r in asym_ctx.exception.reasons))

        # 3. Omitting wheelInertiaRear must NOT bypass axle geometry check
        bad_axle = deepcopy(version)
        bad_axle["整车候选"]["入模数值参数"].update({
            "axleXNose": 0.45, "axleZNose": 0.09,
            "axleXFront": 0.18, "axleZFront": 0.05,
            "axleXRear": -0.21, "axleZRear": 0.0,
        })
        with self.assertRaises(PlanarMappingError) as axle_ctx:
            extract_planar_mapping(bad_axle, snapshot)
        self.assertTrue(any(r["parameter"] == "axleLayout" for r in axle_ctx.exception.reasons))

        # 4. Text fallback path handles symmetric 2-value phrasing + unit/basis pair confirmation
        txt_ver = deepcopy(version)
        txt_ver["整车候选"]["入模数值参数"].pop("wheelInertiaNose")
        txt_ver["整车候选"]["入模数值参数"].pop("wheelInertiaMain")
        txt_map = extract_planar_mapping(txt_ver, snapshot)
        self.assertEqual(len(txt_map["parameters"]), 35)
        self.assertAlmostEqual(txt_map["parameters"]["wheelInertiaNose"], 0.00735, places=9)
        self.assertAlmostEqual(txt_map["parameters"]["wheelInertiaMain"], 0.0571, places=9)
        self.assertAlmostEqual(txt_map["parameters"]["lockedPitchInertia"], 8.12155, places=9)

        # 5. Per-wheel unit in text fallback is rejected
        per_wheel_ver = deepcopy(txt_ver)
        pw_rows = {r["字段名"]: r for r in per_wheel_ver["整车候选"]["字段清单"]}
        pw_rows["轮组转动惯量"].update({"候选值": "主轮组0.0571 kg·m²/轮；鼻轮组0.00735 kg·m²/轮"})
        with self.assertRaises(PlanarMappingError):
            extract_planar_mapping(per_wheel_ver, snapshot)

        # 6. Unparseable wheel inertia without pair basis produces differentiated (non-duplicate) parse_error details
        bad_txt = deepcopy(txt_ver)
        bad_rows = {r["字段名"]: r for r in bad_txt["整车候选"]["字段清单"]}
        bad_rows["轮组转动惯量"].update({"候选值": "待估算", "单位": "kg·m²", "依据与假设": "未说明左右轮口径"})
        with self.assertRaises(PlanarMappingError) as bad_ctx:
            extract_planar_mapping(bad_txt, snapshot)
        w_errors = [r["detail"] for r in bad_ctx.exception.reasons if r["field"] == "轮组转动惯量" and r["code"] == "parse_error"]
        self.assertEqual(len(w_errors), 2, bad_ctx.exception.reasons)
        self.assertEqual(len(set(w_errors)), 2, w_errors)
