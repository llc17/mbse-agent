"""Offline tests for D-01 generic scalar conflict detection and D-02 budget-adaptive max_tokens."""

from decimal import Decimal
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from design_request import _extract_base_unit, effective_max_output, locked_conflicts, quantity
from model_settings import MAX_OUTPUT_TOKENS, MIN_OUTPUT_TOKENS, MODEL


def _locked_field(name, value, unit, *, option=None, sheet="轮组与机构", row=8, state="用户锁定"):
    return {
        "sheet": sheet,
        "row": row,
        "field": name,
        "value": value,
        "unit": unit,
        "option": option,
        "state": state,
    }


class LockedConflictExtractorTests(unittest.TestCase):
    def test_case_4a_colon_sentence_is_caught(self):
        fields = [_locked_field("主轮外径", 239, "mm")]
        task = (
            "任务：六轮固定高置鼻轮小车，沿+x正向上20级再正向下20级。\n"
            "0–300 s仅为数值观察窗，轮缘速度目标仅为控制输入。\n"
            "补充约束：主轮外径为 200 mm。\n"
        )
        conflicts = locked_conflicts(fields, task)
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["字段"], "主轮外径")
        self.assertEqual(conflicts[0]["表内锁定原值"], 239)
        self.assertEqual(conflicts[0]["表内单位"], "mm")
        self.assertEqual(conflicts[0]["任务位置"], "任务需求.txt 第 3 行")
        self.assertIn("200 mm", conflicts[0]["任务原文"])

    def test_boundaries_connectors_parentheses_and_trailing_modifiers(self):
        fields = [_locked_field("主轮外径", 239, "mm")]
        cases = [
            "constraint: 主轮外径: 200 mm",
            "要求一、主轮外径为 200 mm",
            "（主轮外径为 200 mm）",
            "(主轮外径 = 200 mm)",
            "主轮外径改为 200 mm 左右",
            "主轮外径为 200 mm。",
            "1.主轮外径设为 200 mm",
            "1、主轮外径定为 200 mm",
            "①主轮外径调整为 200 mm",
            "• 主轮外径指定为 200 mm",
            "- 主轮外径等于 200 mm",
            "—主轮外径是 200 mm",
            "主轮外径取 200 mm",
            "主轮外径＝200 mm",
            "主轮外径 200 mm",
        ]
        for sentence in cases:
            with self.subTest(sentence=sentence):
                conflicts = locked_conflicts(fields, sentence)
                self.assertEqual(len(conflicts), 1, sentence)
                self.assertEqual(conflicts[0]["字段"], "主轮外径")

    def test_template_unit_splitting_and_compound_unit_preservation(self):
        self.assertEqual(_extract_base_unit("mm 或文字"), "mm")
        self.assertEqual(_extract_base_unit("mm或文字"), "mm")
        self.assertEqual(_extract_base_unit("级 · 每方向"), "级")
        self.assertEqual(_extract_base_unit("kg · 含本次载荷"), "kg")
        self.assertEqual(_extract_base_unit("° 或文字"), "°")
        self.assertEqual(_extract_base_unit("s 或 m/s"), "s")
        self.assertEqual(_extract_base_unit("kg·m²"), "kg·m²")
        self.assertEqual(_extract_base_unit("N·m/轮"), "N·m/轮")
        self.assertEqual(_extract_base_unit("N·m/组"), "N·m/组")
        self.assertEqual(_extract_base_unit("N·m 或文字"), "N·m")

        fields = [
            _locked_field("车身尺寸与安装限制", 500, "mm 或文字", sheet="任务与整车", row=17),
            _locked_field("连续台阶数", 20, "级 · 每方向", sheet="任务与整车", row=9),
        ]
        self.assertEqual(locked_conflicts(fields, "车身尺寸与安装限制：0.5 m；连续台阶数为 20 级。"), [])
        conflicts = locked_conflicts(fields, "车身尺寸与安装限制：0.6 m；连续台阶数为 15 级。")
        self.assertEqual({item["字段"] for item in conflicts}, {"车身尺寸与安装限制", "连续台阶数"})

    def test_unit_conversions_scientific_notation_and_torque_dimension_separation(self):
        # Equivalent values in different units must NOT conflict
        self.assertEqual(locked_conflicts([_locked_field("主轮外径", 200, "mm")], "主轮外径为 0.2 m。"), [])
        self.assertEqual(locked_conflicts([_locked_field("已知车辆质量", 0.5, "kg")], "已知车辆质量为 500 g。"), [])
        self.assertEqual(locked_conflicts([_locked_field("完成时限或速度要求", 0.4, "m/s")], "完成时限或速度要求：400 mm/s"), [])
        self.assertEqual(locked_conflicts([_locked_field("接触刚度", 1000000, "N/m")], "接触刚度为 1.0×10^6 N/m"), [])
        self.assertEqual(locked_conflicts([_locked_field("接触刚度", 1000000, "N/m")], "接触刚度为 1 MN/m"), [])
        self.assertEqual(locked_conflicts([_locked_field("接触刚度", 1000000, "N/m")], "接触刚度为 1000 kN/m"), [])
        self.assertEqual(locked_conflicts([_locked_field("轮组转动惯量", 0.0015, "kg·m²")], "轮组转动惯量：1.5×10⁻³ kg*m^2"), [])
        self.assertEqual(locked_conflicts([_locked_field("摆臂起始姿态与工作摆角", 90, "°")], "摆臂起始姿态与工作摆角为 1.5708 rad"), [])
        self.assertEqual(locked_conflicts([_locked_field("辅助驱动额定扭矩", 17, "N·m")], "辅助驱动额定扭矩为 17 N*m；辅助驱动额定扭矩 = 17 Nm"), [])
        self.assertEqual(locked_conflicts([_locked_field("主驱动额定扭矩", 20, "N·m/轮")], "主驱动额定扭矩为 20 Nm/轮"), [])

        # Mismatched values MUST conflict
        self.assertEqual(len(locked_conflicts([_locked_field("主轮外径", 239, "mm")], "主轮外径为 0.2 m。")), 1)
        self.assertEqual(len(locked_conflicts([_locked_field("接触刚度", 1000000, "N/m")], "接触刚度为 5×10⁵ N/m")), 1)

        # N·m/轮 vs N·m/组 must NEVER be conflated into the same dimension
        q_wheel = quantity("20 N·m/轮", "N·m/轮")
        q_group = quantity("20 N·m/组", "N·m/轮")
        q_plain = quantity("20 N·m", "N·m")
        self.assertIsNotNone(q_wheel)
        self.assertIsNotNone(q_group)
        self.assertNotEqual(q_wheel, q_group)
        self.assertNotEqual(q_wheel[1], q_plain[1])
        self.assertNotEqual(q_group[1], q_plain[1])
        self.assertEqual(len(locked_conflicts([_locked_field("主驱动额定扭矩", 20, "N·m/轮")], "主驱动额定扭矩为 20 N·m/组")), 1)
        self.assertEqual(len(locked_conflicts([_locked_field("主驱动额定扭矩", 20, "N·m/轮")], "主驱动额定扭矩为 40 N·m/组")), 1)

    def test_conservative_synonyms_and_non_locked_ignored(self):
        fields = [
            _locked_field("主轮外径", 239, "mm"),
            _locked_field("辅助轮外径", 140, "mm", row=9),
            _locked_field("台阶高度", 170, "mm", sheet="任务与整车", row=10),
            _locked_field("踏步深度", 280, "mm", sheet="任务与整车", row=11),
            _locked_field("整车总长", 700, "mm", sheet="任务与整车", row=15),
            _locked_field("整车总宽", 500, "mm", sheet="任务与整车", row=16),
            _locked_field("已知车辆质量", 85, "kg · 请选择", option="kg · 含本次载荷", sheet="任务与整车", row=18),
            _locked_field("连续台阶数", 20, "级", sheet="任务与整车", row=9),
            _locked_field("前主轮轮距", 420, "mm", row=19, state="用户已给"),
        ]
        task = (
            "1.主轮直径改为 200 mm；鼻轮外径：120 mm；\n"
            "2.级高为 180 mm，级深设为 260 mm；\n"
            "3.车长 650 mm，车宽=480 mm，整车质量为 90 kg，台阶级数 12 级；\n"
            "4.前主轮轮距改为 400 mm。\n"
        )
        conflicts = locked_conflicts(fields, task)
        self.assertEqual(
            {item["字段"] for item in conflicts},
            {"主轮外径", "辅助轮外径", "台阶高度", "踏步深度", "整车总长", "整车总宽", "已知车辆质量", "连续台阶数"},
        )
        self.assertEqual(len(conflicts), 8)

    def test_inequalities_ranges_tolerances_and_special_steps_never_false_positive(self):
        fields = [
            _locked_field("主轮外径", 239, "mm"),
            _locked_field("整车总长", 700, "mm", sheet="任务与整车", row=15),
            _locked_field("台阶高度", 170, "mm", sheet="任务与整车", row=10),
            _locked_field("踏步深度", 280, "mm", sheet="任务与整车", row=11),
        ]
        non_conflict_lines = [
            "主轮外径不超过 200 mm",
            "主轮外径：不超过 200 mm",
            "主轮外径不大于 200 mm，不小于 180 mm",
            "主轮外径大于 200 mm，低于 260 mm",
            "主轮外径上限为 200 mm，下限 150 mm",
            "整车总长 <= 500 mm",
            "整车总长 ≤ 500 mm",
            "整车总长 >= 600 mm",
            "整车总长 < 800 mm",
            "台阶高度 150~200 mm",
            "台阶高度为 150～200 mm",
            "台阶高度：150 至 200 mm",
            "台阶高度设为 150 到 200 mm",
            "台阶高度 150-200 mm",
            "主轮外径 200 ± 5 mm",
            "主轮外径 200 mm ± 5 mm",
            "主轮外径 200 mm 以上",
            "主轮外径为 250 mm 以下",
            "整车总长 800 mm 以内",
            "第19、20级台阶高度为 77.5 mm",
            "第19、20级：台阶高度为 77.5 mm",
            "第 1 级 级高为 100 mm",
            "第19、20级高 77.5 mm",
            "末级踏步深度为 220 mm",
            "（仅第19、20级）踏步深度为 250 mm",
        ]
        for line in non_conflict_lines:
            with self.subTest(line=line):
                self.assertEqual(locked_conflicts(fields, line), [], line)


class EffectiveMaxOutputTests(unittest.TestCase):
    def test_defaults_and_small_budget_adaptive_cap(self):
        with TemporaryDirectory() as tmp:
            project = Path(tmp) / "预算测试"
            project.mkdir()
            # No shared budget -> model max
            self.assertEqual(effective_max_output(project, model=MODEL, prompt_bound=20000), MAX_OUTPUT_TOKENS)

            auth = project / "执行授权"
            auth.mkdir()
            shared = {
                "模型": MODEL,
                "单次输出": MAX_OUTPUT_TOKENS,
                "输出token": 16 * MAX_OUTPUT_TOKENS,
                "费用USD": "10.00",
                "输入单价USD每百万": "0.30",
                "输出单价USD每百万": "1.20",
            }
            (auth / "共享预算.json").write_text(json.dumps(shared), encoding="utf-8")
            # Default generous budget -> keeps full 393216
            self.assertEqual(effective_max_output(project, model=MODEL, prompt_bound=20000), MAX_OUTPUT_TOKENS)

            # Tight fee US$0.20 with prompt_bound=20000 -> in_cost=0.006, available=0.194 -> floor(194000/1.2)=161666
            shared["费用USD"] = "0.20"
            (auth / "共享预算.json").write_text(json.dumps(shared), encoding="utf-8")
            cap = effective_max_output(project, model=MODEL, prompt_bound=20000)
            self.assertEqual(cap, 161666)
            self.assertGreaterEqual(cap, MIN_OUTPUT_TOKENS)

            # Respect spent_fee and single_out / remaining output cap
            cap_after_spend = effective_max_output(
                project, model=MODEL, prompt_bound=20000, spent_fee=Decimal("0.10"), spent_output=10000
            )
            # balance=0.10, in_cost=0.006 -> available=0.094 -> floor(94000/1.2)=78333
            self.assertEqual(cap_after_spend, 78333)

            shared["单次输出"] = 65536
            (auth / "共享预算.json").write_text(json.dumps(shared), encoding="utf-8")
            self.assertEqual(effective_max_output(project, model=MODEL, prompt_bound=20000), 65536)

            # Truly insufficient fee (affordable < MIN_OUTPUT_TOKENS) does NOT dip below MIN_OUTPUT_TOKENS
            shared["费用USD"] = "0.02"
            (auth / "共享预算.json").write_text(json.dumps(shared), encoding="utf-8")
            cap_insufficient = effective_max_output(project, model=MODEL, prompt_bound=20000)
            self.assertEqual(cap_insufficient, 65536)
            self.assertGreaterEqual(cap_insufficient, MIN_OUTPUT_TOKENS)


if __name__ == "__main__":
    unittest.main()
