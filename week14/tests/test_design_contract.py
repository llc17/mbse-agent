"""Checks using invented request rows and design fragments."""

from copy import deepcopy
from pathlib import Path
import unittest

from week14.design_contract import (
    FIELD_KEYS, FIELD_SOURCES, REPLY_FORMAT, assess_design, normalize_source, parse_unit_base_and_note,
)
from week14.design_feedback import TEMPLATE, wheel_feedback


def _entry(row, field, value, state):
    return {
        FIELD_KEYS["sheet"]: "填写页甲",
        FIELD_KEYS["row"]: row,
        FIELD_KEYS["field"]: field,
        FIELD_KEYS["value"]: value,
        FIELD_KEYS["state"]: state,
    }


def _field(entry, candidate, unit, source, basis, use, impact=None):
    return {
        "填写页": entry[FIELD_KEYS["sheet"]],
        "行": entry[FIELD_KEYS["row"]],
        "字段名": entry[FIELD_KEYS["field"]],
        "用户原值": entry[FIELD_KEYS["value"]],
        "候选值": candidate,
        "单位": unit,
        "来源类别": source,
        "依据与假设": basis,
        "用途": use,
        "待核影响": impact,
    }


def _reply():
    entries = [
        _entry(7, "起点位置", 0, "用户锁定"),
        _entry(8, "表面粗糙度实测值", "待测", "已有待核"),
        _entry(9, "记录坐标原点", None, "委派 AI"),
    ]
    task = "任务需求.txt 第 1 行：从给定起点沿直线前行 1 m。"
    layout = "任务需求.txt 第 2 行：底座与滚轮以轴连接，轴中心在底座基准下方 40 mm。"
    candidate = {
        "任务摘要": "从静止在平坦试验面起步并沿直线前行 1 m。",
        "业务时限": "未指定",
        "最低速度": "未指定",
        "字段清单": [
            _field(entries[0], 0, "mm", "用户给定", "填写页甲 D7", "模型初始位置"),
            _field(entries[1], None, "mm", "待核", "填写页甲 D8", "实物对照",
                   "当前轨迹仅说明平整试验面上的运动"),
            _field(entries[2], "初始位置", "文字", "AI 选值", "填写页甲 G9 委派，取起点方便直接读位移",
                   "轨迹读数参考"),
        ],
        "需澄清事项": [],
        "适用条件与未知": [
            {"事项": "表面粗糙度实测值", "影响": "未覆盖表面凹凸引起的起伏",
             "适用条件": "采用平整试验面"},
        ],
        "整车设计": {
            "部件": [
                {"编号": "底座", "名称": "承载底座", "数量": 1, "安装位置": "作为装配基准", "依据": layout},
                {"编号": "滚轮", "名称": "驱动滚轮", "数量": 1, "安装位置": "底座基准下方", "依据": layout},
            ],
            "连接": [
                {"编号": "轮轴", "端点": ["底座", "滚轮"], "端点端口": ["axleMount", "hub"],
                 "关节类型": "转动副", "转轴与自由度": "绕横向 y 轴 1 个转动自由度",
                 "驱动与反作用": "轴上主动驱动，反扭矩作用于底座",
                 "连接与运动": "绕横轴转动",
                 "安装与限位": "轴心在底座下方，连续转动", "依据": layout},
            ],
            "空间布置": [
                {"涉及部件": ["底座", "滚轮"], "基准": "底座下表面中心", "位置与范围": "轴中心低 40 mm",
                 "依据": layout},
            ],
            "质量与惯量": [
                {"涉及部件": ["底座", "滚轮"], "计重口径": "包括底座及滚轮，无附加载荷",
                 "质量与质心惯量": "总质量 1 kg，质心在底座中心，滚轮按均匀圆柱计算横轴转动惯量",
                 "依据": "任务需求.txt 第 3 行给出的质量、布置及圆柱近似"},
            ],
            "驱动与工作方式": [
                {"任务阶段": "直线前行", "作用对象": ["轮轴"], "动作与条件": "从静止起步，轴上保持正向扭矩",
                 "依据": "任务需求.txt 第 4 行的恒扭矩试验要求"},
            ],
            "仿真表达": [
                {"对象": ["底座", "滚轮"], "模型表达": "二维刚体、转动关节及平整试验面",
                 "设计或近似": "滚轮和底座按刚体，忽略面粗糙度", "依据": "任务指定平整试验面和刚体近似"},
            ],
        },
        "完成判据": [
            {"任务阶段": "直线前行", "判据": "前向位移达到 1 m", "观测编号": ["位移"], "依据": task},
        ],
        "所需观测": [
            {"编号": "位移", "变量": "底座前向位移", "对象": "底座相对起点", "单位或口径": "m"},
        ],
    }
    return candidate, entries


class DesignContractTests(unittest.TestCase):
    def test_complete_design_allows_documented_unknown(self):
        candidate, entries = _reply()
        self.assertEqual(assess_design(candidate, entries), {"状态": "可供审阅", "缺项": []})

    def test_parameter_only(self):
        candidate, entries = _reply()
        del candidate["整车设计"]
        assessment = assess_design(candidate, entries)
        self.assertEqual(assessment["状态"], "只有参数")
        self.assertIn("整车设计", assessment["缺项"][0])

    def test_numeric_units_and_ungrouped_user_input(self):
        candidate, entries = _reply()
        fields = candidate["字段清单"]
        entries[0].update({FIELD_KEYS["unit"]: "mm", FIELD_KEYS["state"]: None, FIELD_KEYS["value"]: 200})
        fields[0].update({"用户原值": 200, "候选值": 0.2, "单位": "m"})
        self.assertEqual(assess_design(candidate, entries)["状态"], "可供审阅")
        fields[0].update({"单位": "kg", "候选值": 200})
        self.assertEqual(assess_design(candidate, entries)["状态"], "设计待澄清")

    def test_missing_and_dangling_connections(self):
        candidate, entries = _reply()
        for connections, path in (
            (None, "整车设计.连接"),
            ([{"端点": ["滚轮", "不存在"]}], "整车设计.连接[1].端点"),
            ([{"端点": ["滚轮"]}], "整车设计.连接[1].端点"),
            ([{}], "整车设计.连接[1].端点"),
        ):
            with self.subTest(connections=connections):
                incomplete = deepcopy(candidate)
                incomplete["整车设计"]["连接"] = connections
                assessment = assess_design(incomplete, entries)
                self.assertEqual(assessment["状态"], "设计待澄清")
                self.assertTrue(any(issue.startswith(path) for issue in assessment["缺项"]))

    def test_requires_basis_and_linked_observations(self):
        candidate, entries = _reply()
        candidate["整车设计"]["空间布置"][0]["依据"] = "待核"
        candidate["完成判据"][0]["观测编号"] = ["未记录信号"]
        assessment = assess_design(candidate, entries)
        self.assertEqual(assessment["状态"], "设计待澄清")
        for path in ("整车设计.空间布置[1].依据", "完成判据[1].观测编号"):
            self.assertTrue(any(issue.startswith(path) for issue in assessment["缺项"]))

    def test_preserves_original_zero_and_source_state(self):
        candidate, entries = _reply()
        candidate["字段清单"][0]["用户原值"] = False
        candidate["字段清单"][0]["候选值"] = None
        candidate["字段清单"][1]["候选值"] = 0.5
        candidate["字段清单"][2]["来源类别"] = "用户给定"
        assessment = assess_design(candidate, entries)
        self.assertEqual(assessment["状态"], "设计待澄清")
        for path in ("D7「起点位置」.用户原值", "D7「起点位置」.候选值",
                     "D8「表面粗糙度实测值」.候选值", "D9「记录坐标原点」.来源类别"):
            self.assertTrue(any(path in issue for issue in assessment["缺项"]))

    def test_unspecified_required_info_blocks_and_unknowns_need_applicability(self):
        candidate, entries = _reply()
        candidate["适用条件与未知"] = []
        assessment = assess_design(candidate, entries)
        self.assertEqual(assessment["状态"], "设计待澄清")
        self.assertIn("待核字段缺少需澄清事项或适用条件说明", assessment["缺项"])

        candidate["需澄清事项"] = [
            {"事项": "请核对滚轮最大驱动扭矩", "影响": "会影响规定负载下是否能起步"},
        ]
        assessment = assess_design(candidate, entries)
        self.assertEqual(assessment["状态"], "设计待澄清")
        self.assertTrue(any("请核对滚轮最大驱动扭矩" in issue for issue in assessment["缺项"]))

    def test_d06_source_normalization_and_invalid_enum_listing(self):
        self.assertEqual(normalize_source("AI选值"), "AI 选值")
        self.assertEqual(normalize_source("AI推算"), "AI 推算")
        self.assertEqual(normalize_source("  AI  推算 "), "AI 推算")

        candidate, entries = _reply()
        candidate["字段清单"][2]["来源类别"] = "AI选值"
        self.assertEqual(assess_design(candidate, entries), {"状态": "可供审阅", "缺项": []})

        candidate["字段清单"][2]["来源类别"] = "AI推算"
        self.assertEqual(assess_design(candidate, entries), {"状态": "可供审阅", "缺项": []})

        candidate["字段清单"][2]["来源类别"] = "模型猜测"
        assessment = assess_design(candidate, entries)
        self.assertEqual(assessment["状态"], "设计待澄清")
        invalid_issues = [x for x in assessment["缺项"] if "D9「记录坐标原点」.来源类别无效" in x]
        self.assertEqual(len(invalid_issues), 1)
        self.assertIn("模型猜测", invalid_issues[0])
        for allowed in FIELD_SOURCES:
            self.assertIn(allowed, invalid_issues[0])

    def test_d05_unit_annotation_allowed_and_scope_conflicts_blocked(self):
        for exp_opt, exp_unit, orig, got_unit, ok in (
            ("kg · 含本次载荷", "kg · 请选择", 85, "kg（含本次载荷）", True),
            ("kg · 含本次载荷", "kg · 请选择", 85, "kg（含本次载荷，非空车）", True),
            (None, "N·m/轮", 20, "N·m/轮（二维前/后主组各40 N·m/组）", True),
            (None, "级", 20, "级/方向", True),
            ("kg · 含本次载荷", "kg · 请选择", 85, "kg（空车）", False),
            ("kg · 含本次载荷", "kg · 请选择", 85, "kg（不含本次载荷）", False),
            (None, "N·m/轮", 20, "N·m/组", False),
            (None, "N·m/轮", 20, "N·m/组（每轮20 N·m/轮）", False),
            (None, "mm", 200, "kg", False),
            (None, "mm", 200, "mm/s", False),
        ):
            with self.subTest(exp=exp_opt or exp_unit, got=got_unit):
                candidate, entries = _reply()
                entries[0].update({
                    FIELD_KEYS["option"]: exp_opt, FIELD_KEYS["unit"]: exp_unit,
                    FIELD_KEYS["value"]: orig, FIELD_KEYS["state"]: "用户已给",
                })
                candidate["字段清单"][0].update({"用户原值": orig, "候选值": orig, "单位": got_unit})
                assessment = assess_design(candidate, entries)
                self.assertEqual(assessment["状态"], "可供审阅" if ok else "设计待澄清", assessment["缺项"])

    def test_d05_splits_source_value_unit_errors_and_lossless_text_only(self):
        # 1. Source error only
        candidate, entries = _reply()
        entries[0].update({FIELD_KEYS["unit"]: "mm", FIELD_KEYS["value"]: 200, FIELD_KEYS["state"]: "用户锁定"})
        candidate["字段清单"][0].update({"用户原值": 200, "候选值": 200, "单位": "mm", "来源类别": "AI 选值"})
        res_src = assess_design(candidate, entries)
        self.assertEqual(res_src["状态"], "设计待澄清")
        self.assertTrue(any("D7「起点位置」.来源类别" in x for x in res_src["缺项"]))
        self.assertFalse(any("D7「起点位置」.候选值" in x for x in res_src["缺项"]))

        # 2. Numeric value mismatch only
        candidate, entries = _reply()
        entries[0].update({FIELD_KEYS["unit"]: "mm", FIELD_KEYS["value"]: 200, FIELD_KEYS["state"]: "用户锁定"})
        candidate["字段清单"][0].update({"用户原值": 200, "候选值": 180, "单位": "mm", "来源类别": "用户给定"})
        res_val = assess_design(candidate, entries)
        self.assertTrue(any("D7「起点位置」.候选值数值" in x for x in res_val["缺项"]))

        # 3. Unit mismatch only
        candidate, entries = _reply()
        entries[0].update({FIELD_KEYS["unit"]: "mm", FIELD_KEYS["value"]: 200, FIELD_KEYS["state"]: "用户锁定"})
        candidate["字段清单"][0].update({"用户原值": 200, "候选值": 200, "单位": "kg", "来源类别": "用户给定"})
        res_unit = assess_design(candidate, entries)
        self.assertTrue(any("D7「起点位置」.候选值单位" in x for x in res_unit["缺项"]))

        # 4. Text lossless punctuation/whitespace/hyphen normalization passes, semantic rewrite fails with @D hint
        candidate, entries = _reply()
        orig_text = "质心在 x = -220 mm，z = 0 mm；保持同一有符号轮速反馈。"
        entries[0].update({FIELD_KEYS["unit"]: "文字", FIELD_KEYS["value"]: orig_text, FIELD_KEYS["state"]: "用户锁定"})
        candidate["字段清单"][0].update({
            "用户原值": orig_text,
            "候选值": "质心在x=−220 mm, z=0 mm; 保持同一有符号轮速反馈。",
            "单位": "文字",
        })
        self.assertEqual(assess_design(candidate, entries)["状态"], "可供审阅")

        candidate["字段清单"][0]["候选值"] = "正向误差经限幅后驱动。"
        res_txt = assess_design(candidate, entries)
        self.assertEqual(res_txt["状态"], "设计待澄清")
        self.assertTrue(any("D7「起点位置」.候选值" in x and "@D" in x for x in res_txt["缺项"]))

    def test_optional_model_params_validation_and_cross_consistency(self):
        candidate, entries = _reply()
        entries[0].update({
            FIELD_KEYS["field"]: "已知车辆质量", FIELD_KEYS["option"]: "kg · 含本次载荷",
            FIELD_KEYS["value"]: 85, FIELD_KEYS["state"]: "用户已给",
        })
        candidate["字段清单"][0].update({
            "字段名": "已知车辆质量", "用户原值": 85, "候选值": 85, "单位": "kg · 含本次载荷",
        })
        candidate["入模数值参数"] = {
            "俯仰惯量口径": "不含轮组自转",
            "bodyMass": 85.0,
            "pitchInertia": 7.708,
            "wheelInertiaNose": 0.02205,
            "wheelInertiaMain": 0.12852225,
            "wheelInertiaRear": 0.12852225,
            "contactK": 1e6,
            "contactC": 1e3,
            "frictionMu": 0.8,
            "slipScale": 0.01,
            "bodyDamping": 0.0,
            "pitchDamping": 0.0,
            "gravity": 9.81,
            "stop_time_s": 300.0,
            "output_interval_s": 0.01,
            "max_step_s": 0.001,
            "tolerance": 1e-8,
            "求解器": "DASSL",
        }
        self.assertEqual(assess_design(candidate, entries), {"状态": "可供审阅", "缺项": []})

        # Invalid enum, non-finite/bool/negative, solver step > interval, and scalar mismatch
        bad = deepcopy(candidate)
        bad["入模数值参数"].update({
            "俯仰惯量口径": "猜测口径",
            "bodyMass": 90.0,
            "contactK": -100,
            "slipScale": True,
            "contactC": float("inf"),
            "max_step_s": 0.05,
        })
        res = assess_design(bad, entries)
        self.assertEqual(res["状态"], "设计待澄清")
        joined = "\n".join(res["缺项"])
        for needle in ("俯仰惯量口径无效", "已知车辆质量", "contactK须为正数", "slipScale须为有限数值",
                       "contactC须为有限数值", "max_step_s须不大于output_interval_s"):
            self.assertIn(needle, joined)

    def test_reply_format_and_rules_include_at_d_and_model_params(self):
        for phrase in ("逐行引用", "@D", "@U", "入模数值参数", "俯仰惯量口径", "轮组锁定", "不含轮组自转"):
            self.assertIn(phrase, REPLY_FORMAT)
        rules_path = Path(__file__).resolve().parents[1] / "prompts" / "规格补全规则.txt"
        rules_text = rules_path.read_text(encoding="utf-8")
        for phrase in ("逐行引用", "@D", "入模数值参数", "俯仰惯量口径"):
            self.assertIn(phrase, rules_text)

    def test_d04_wheel_feedback_ast_5point_and_source_d7_reversed_warning(self):
        normal_entries = [{
            "填写页": "控制与验证", "行": 7, "B 字段": "驱动与控制策略", "G 用户状态": "用户已给",
            "D 用户原值": (
                "三轮组各用绝对轮缘速度反馈，目标+0.40 m/s、误差尺度0.10 m/s。"
                "速度差除以尺度后限幅[−1,+1]，乘各组额定扭矩形成驱动/制动。全路线同一控制，无反向命令，不用峰值。"
            ),
        }]
        # All 4+ Round 3 real falsely-rejected formulas + equivalent algebraic expressions must PASS
        for valid_expr in (
            "三组独立速度反馈。取+x向轮缘速度v_rim,i为正，τ_i=T_i×clamp((0.40−v_rim,i)/0.10,−1,+1)，T_鼻=17、T_前主=T_后主=40 N·m/组。",
            "tau_n = 17 * clamp((0.40 - v_rim_n) / 0.10, -1, 1)，tau_f = 40 * clamp((0.40 - v_rim_f) / 0.10, -1, 1)，tau_r = 40 * clamp((0.40 - v_rim_r) / 0.10, -1, 1)，单位N·m。",
            "v_rim,i=ω_i r_i；τ_group,i=τ_rated_group,i×clamp((0.40−v_rim,i)/0.10,−1,+1)。",
            "τ_i=τ_rated,i×clamp((0.40−v_rim,i)/0.10,−1,+1)，i=鼻/前/后，τ_rated=[5,12,12] N·m/组。",
            "待确认的负反馈表达式：τ_i=T_i,max·clamp((0.40−v_rim,i)/0.10,−1,+1)，其中v_rim,i=ω_i r_i。",
            "τ = τ额定 * clamp(4 - 10 * v_rim, -1, +1)",
            "τ = -τ额定 * clamp((v_rim - 0.40) / 0.10, -1, +1)",
        ):
            with self.subTest(valid=valid_expr):
                res = wheel_feedback({"整车设计": {"驱动与工作方式": [{"动作与条件": valid_expr}]}}, normal_entries)
                self.assertEqual(res["问题"], [], valid_expr)
                self.assertNotIn("原表控制律反号", res)

        # 5+ arithmetic tampering / syntax errors must FAIL and include TEMPLATE
        for tampered_expr in (
            "τ=2*τ额定*clamp((0.40-v_rim)/0.10,-1,+1)",
            "τ=τ额定*clamp((0.40-v_rim)/0.10,-1,+1)*2",
            "τ=τ额定*clamp((0.40-v_rim)/0.10,-1,+1)+5",
            "τ=τ额定*clamp((0.40-v_rim)/0.10,-1,+1)/2",
            "τ=τ额定*clamp((0.40-v_rim)/0.10,-1,+1)^2",
            "τ=τ额定×clamp((0.40−v_rim)/0.10,−1,+1)乘以2",
            "τ=τ额定*clamp((0.40-v_rim)*(0.40-v_rim)/0.10,-1,+1)",
            "τ=τ额定*clamp((0.40-v_rim)/0.10,0,+1)",
        ):
            with self.subTest(tampered=tampered_expr):
                res = wheel_feedback({"整车设计": {"驱动与工作方式": [{"动作与条件": tampered_expr}]}}, normal_entries)
                self.assertTrue(res["问题"], tampered_expr)
                self.assertTrue(any(TEMPLATE in msg for msg in res["问题"]), res["问题"])

        # Reversed sign via negative gain or reversed difference
        for rev_expr in (
            "τ = -τ额定 * clamp((0.40 - v_rim) / 0.10, -1, +1)",
            "τ_i = T_i * clamp((v_rim,i - 0.40) / 0.10, -1, +1)",
        ):
            with self.subTest(reversed=rev_expr):
                res = wheel_feedback({"整车设计": {"驱动与工作方式": [{"动作与条件": rev_expr}]}}, normal_entries)
                self.assertTrue(any("方向相反" in msg for msg in res["问题"]), res["问题"])

        # Target / scale mismatch
        res_scale = wheel_feedback(
            {"整车设计": {"驱动与工作方式": [{"动作与条件": "τ = τ额定 * clamp((0.40 - v_rim) / 0.20, -1, +1)"}]}},
            normal_entries,
        )
        self.assertTrue(any("目标或误差尺度" in msg for msg in res_scale["问题"]), res_scale["问题"])

        # Original table 控制与验证!D7 itself reversed (Round 3 case 4b)
        reversed_entries = [{
            "填写页": "控制与验证", "行": 7, "B 字段": "驱动与控制策略", "G 用户状态": "用户已给",
            "D 用户原值": (
                "三轮组各用绝对轮缘速度反馈，目标+0.40 m/s、误差尺度0.10 m/s。"
                "按(实际轮缘速度 − 目标速度)除以尺度后限幅[−1,+1]，乘各组额定扭矩形成驱动力"
                "（实际速度超过+0.40 m/s时输出正扭矩继续加速）。全路线同一控制，无反向命令，不用峰值。"
            ),
        }]
        res_4b = wheel_feedback(
            {"整车设计": {"驱动与工作方式": [{"动作与条件": "τ_i=T_i,max·clamp((0.40−v_rim,i)/0.10,−1,+1)"}]}},
            reversed_entries,
        )
        self.assertTrue(res_4b.get("原表控制律反号"))
        self.assertTrue(res_4b["问题"])
        self.assertIn("方向相反", res_4b["问题"][0])

    def test_r4_1_pitch_inertia_dual_basis_cross_check(self):
        candidate, entries = _reply()
        entries[0].update({
            FIELD_KEYS["field"]: "整车俯仰转动惯量", FIELD_KEYS["unit"]: "kg·m²",
            FIELD_KEYS["value"]: 20, FIELD_KEYS["state"]: "用户已给",
        })
        candidate["字段清单"][0].update({
            "字段名": "整车俯仰转动惯量", "用户原值": 20, "候选值": 20, "单位": "kg·m²",
            "依据与假设": "轮组锁定时整车绕质心俯仰轴的等效惯量；拆分时扣除各轮组自转惯量。",
        })
        # Equivalent body-only pitchInertia (20 - 0.02205 - 2*0.12852225 = 19.7209055) passes with/without wheelInertiaRear
        candidate["入模数值参数"] = {
            "俯仰惯量口径": "不含轮组自转",
            "pitchInertia": 19.7209055,
            "wheelInertiaNose": 0.02205,
            "wheelInertiaMain": 0.12852225,
            "wheelInertiaRear": 0.12852225,
        }
        self.assertEqual(assess_design(candidate, entries), {"状态": "可供审阅", "缺项": []})

        without_rear = deepcopy(candidate)
        del without_rear["入模数值参数"]["wheelInertiaRear"]
        self.assertEqual(assess_design(without_rear, entries), {"状态": "可供审阅", "缺项": []})

        # Direct wheel-locked equality also passes
        direct = deepcopy(candidate)
        direct["入模数值参数"].update({"俯仰惯量口径": "轮组锁定", "pitchInertia": 20.0})
        self.assertEqual(assess_design(direct, entries), {"状态": "可供审阅", "缺项": []})

        # Real numeric deviation (18.0) must still be blocked
        bad_val = deepcopy(candidate)
        bad_val["入模数值参数"]["pitchInertia"] = 18.0
        res_bad = assess_design(bad_val, entries)
        self.assertEqual(res_bad["状态"], "设计待澄清")
        self.assertTrue(any("pitchInertia" in msg and "20" in msg for msg in res_bad["缺项"]), res_bad["缺项"])

        # Non-locked table row must NOT accept converted body-only value that disagrees with direct value
        non_locked = deepcopy(candidate)
        non_locked["字段清单"][0]["依据与假设"] = "口径为不含轮组自转，初设近似。"
        res_nl = assess_design(non_locked, entries)
        self.assertEqual(res_nl["状态"], "设计待澄清")
        self.assertTrue(any("pitchInertia" in msg for msg in res_nl["缺项"]), res_nl["缺项"])

    def test_r4_3_relative_axle_coords_cross_check_blocks_absolute_height(self):
        # 1. mm labeled relative coordinates (exact Round 4 wording)
        candidate, entries = _reply()
        axle_text_mm = "相对质心（向前 x、向上 z）：鼻(+540,+70.5)、前主(+220,0)、后主(−230,0) mm。前后主轴距450 mm。"
        entries[0].update({
            FIELD_KEYS["field"]: "轮轴安装位置（可填轴距和高低差）", FIELD_KEYS["unit"]: "mm 或文字",
            FIELD_KEYS["value"]: axle_text_mm, FIELD_KEYS["state"]: "用户已给",
        })
        candidate["字段清单"][0].update({
            "字段名": "轮轴安装位置（可填轴距和高低差）", "用户原值": axle_text_mm,
            "候选值": axle_text_mm, "单位": "mm 或文字",
        })
        candidate["入模数值参数"] = {
            "axleXNose": 0.54, "axleZNose": 0.0705,
            "axleXFront": 0.22, "axleZFront": 0.0,
            "axleXRear": -0.23, "axleZRear": 0.0,
            "initialBodyZ": 0.1295,
        }
        self.assertEqual(assess_design(candidate, entries), {"状态": "可供审阅", "缺项": []})

        # Absolute ground heights (0.200 / 0.1295 / 0.1295) must be blocked with clear hint
        abs_bad = deepcopy(candidate)
        abs_bad["入模数值参数"].update({"axleZNose": 0.200, "axleZFront": 0.1295, "axleZRear": 0.1295})
        res_abs = assess_design(abs_bad, entries)
        self.assertEqual(res_abs["状态"], "设计待澄清")
        for key in ("axleZNose", "axleZFront", "axleZRear"):
            self.assertTrue(
                any(key in msg and "不是离地绝对高度" in msg for msg in res_abs["缺项"]),
                res_abs["缺项"],
            )

        # 2. Meter slash-separated relative coordinates with ordered role labels
        cand_m, ent_m = _reply()
        axle_text_m = "相对质心（鼻/前主/后主）：(0.54, 0.0705)/(0.22, 0)/(-0.23, 0) m"
        ent_m[0].update({
            FIELD_KEYS["field"]: "轮轴安装位置（可填轴距和高低差）", FIELD_KEYS["unit"]: "m",
            FIELD_KEYS["value"]: axle_text_m, FIELD_KEYS["state"]: "用户已给",
        })
        cand_m["字段清单"][0].update({
            "字段名": "轮轴安装位置（可填轴距和高低差）", "用户原值": axle_text_m,
            "候选值": axle_text_m, "单位": "m",
        })
        cand_m["入模数值参数"] = {
            "axleXNose": 0.54, "axleZNose": 0.0705,
            "axleXFront": 0.22, "axleZFront": 0,
            "axleXRear": -0.23, "axleZRear": 0,
        }
        self.assertEqual(assess_design(cand_m, ent_m), {"状态": "可供审阅", "缺项": []})
        cand_m["入模数值参数"]["axleZFront"] = 0.1295
        res_m_bad = assess_design(cand_m, ent_m)
        self.assertEqual(res_m_bad["状态"], "设计待澄清")
        self.assertTrue(any("axleZFront" in msg and "不是离地绝对高度" in msg for msg in res_m_bad["缺项"]))

        # 3. Text without relative CoM coordinates does NOT trigger false positives
        cand_plain, ent_plain = _reply()
        plain_text = "前后主轴距 450 mm，鼻轴在前主轴前 320 mm。"
        ent_plain[0].update({
            FIELD_KEYS["field"]: "轮轴安装位置（可填轴距和高低差）", FIELD_KEYS["unit"]: "mm",
            FIELD_KEYS["value"]: plain_text, FIELD_KEYS["state"]: "用户已给",
        })
        cand_plain["字段清单"][0].update({
            "字段名": "轮轴安装位置（可填轴距和高低差）", "用户原值": plain_text,
            "候选值": plain_text, "单位": "mm",
        })
        cand_plain["入模数值参数"] = {"axleZFront": 0.1295}
        self.assertEqual(assess_design(cand_plain, ent_plain), {"状态": "可供审阅", "缺项": []})

    def test_r4_4_semicolon_unit_notes_and_scope_conflict_guard(self):
        for exp_opt, exp_unit, orig, got_unit, ok in (
            ("kg · 含本次载荷", "kg · 请选择", 85, "kg；口径为含本次载荷", True),
            ("kg · 含本次载荷", "kg · 请选择", 85, "kg; 口径为含本次载荷", True),
            ("kg · 含本次载荷", "kg · 请选择", 85, "kg（含本次载荷；不含额外备件）", True),
            (None, "N·m/轮", 20, "N·m/轮；前/后主组各40 N·m/组", True),
            ("kg · 含本次载荷", "kg · 请选择", 85, "kg；空车", False),
            ("kg · 含本次载荷", "kg · 请选择", 85, "kg；不含本次载荷", False),
            (None, "N·m/轮", 20, "N·m/组；每组40", False),
        ):
            with self.subTest(exp=exp_opt or exp_unit, got=got_unit):
                candidate, entries = _reply()
                entries[0].update({
                    FIELD_KEYS["option"]: exp_opt, FIELD_KEYS["unit"]: exp_unit,
                    FIELD_KEYS["value"]: orig, FIELD_KEYS["state"]: "用户已给",
                })
                candidate["字段清单"][0].update({"用户原值": orig, "候选值": orig, "单位": got_unit})
                assessment = assess_design(candidate, entries)
                self.assertEqual(assessment["状态"], "可供审阅" if ok else "设计待澄清", assessment["缺项"])

    def test_r4_5_wheel_feedback_cjk_slash_prefix_and_torque_unit_suffix(self):
        entries = [{
            "填写页": "控制与验证", "行": 7, "B 字段": "驱动与控制策略", "G 用户状态": "用户已给",
            "D 用户原值": (
                "三轮组各用绝对轮缘速度反馈，目标+0.40 m/s、误差尺度0.10 m/s。"
                "速度差除以尺度后限幅[−1,+1]，乘各组额定扭矩形成驱动/制动。全路线同一控制，无反向命令，不用峰值。"
            ),
        }]
        for valid_expr in (
            "三组均按绝对轮缘速度反馈：前/后主τ=40×clamp((0.40−v_rim)/0.10,−1,+1) N·m/组；鼻轮τ=17×clamp((0.40−v_rim)/0.10,−1,+1) N·m/组。",
            "主/鼻τ=17×clamp((0.40−v_rim)/0.10,−1,+1) N·m（每组独立）",
            "前/后主τ=40×clamp((0.40−v_rim)/0.10,−1,+1) Nm/轮组",
            "鼻轮τ=17×clamp((0.40−v_rim)/0.10,−1,+1) 牛·米/组",
        ):
            with self.subTest(valid=valid_expr):
                res = wheel_feedback({"整车设计": {"驱动与工作方式": [{"动作与条件": valid_expr}]}}, entries)
                self.assertEqual(res["问题"], [], valid_expr)

        for tampered_expr in (
            "2*τ=40*clamp((0.40-v_rim)/0.10,-1,+1)",
            "τ/2=40*clamp((0.40-v_rim)/0.10,-1,+1)",
            "2/τ=40*clamp((0.40-v_rim)/0.10,-1,+1)",
            "2*前/后主τ=40*clamp((0.40-v_rim)/0.10,-1,+1)",
            "前/后主τ=40*clamp((0.40-v_rim)/0.10,-1,+1)/2",
            "前/后主τ=40*clamp((0.40-v_rim)/0.10,-1,+1)*2",
            "前/后主τ=40*clamp((0.40-v_rim)/0.10,-1,+1) N·m/组*2",
            "前/后主τ=40*clamp((0.40-v_rim)/0.10,-1,+1) N·m/轮组*2",
        ):
            with self.subTest(tampered=tampered_expr):
                res = wheel_feedback({"整车设计": {"驱动与工作方式": [{"动作与条件": tampered_expr}]}}, entries)
                self.assertTrue(res["问题"], tampered_expr)
                self.assertTrue(any(TEMPLATE in msg for msg in res["问题"]), res["问题"])

    def test_r4_6_delegated_field_user_given_error_keeps_prefix_and_adds_guidance(self):
        candidate, entries = _reply()
        candidate["字段清单"][2]["来源类别"] = "用户给定"
        res = assess_design(candidate, entries)
        self.assertEqual(res["状态"], "设计待澄清")
        matches = [x for x in res["缺项"] if "D9「记录坐标原点」.来源类别须区分委派候选和用户给定值" in x]
        self.assertEqual(len(matches), 1, res["缺项"])
        self.assertIn("委派 AI", matches[0])
        self.assertIn("AI 选值", matches[0])
        self.assertIn("AI 推算", matches[0])

    def test_r4_prompt_reminders_present_in_reply_format_and_rules(self):
        for phrase in ("相对整车质心坐标", "绝非离地绝对高度", "wheelInertiaMain", "wheelInertiaRear"):
            self.assertIn(phrase, REPLY_FORMAT)
        rules_path = Path(__file__).resolve().parents[1] / "prompts" / "规格补全规则.txt"
        rules_text = rules_path.read_text(encoding="utf-8")
        for phrase in ("相对整车质心坐标", "initialBodyZ", "wheelInertiaMain"):
            self.assertIn(phrase, rules_text)

    def test_r5_1_unit_dot_whitespace_variants_and_compound_si_protection(self):
        # Direct parser checks: dot spacing variants split notes, compound SI units stay intact
        for raw, expected in (
            ("kg · 含本次载荷", ("kg", "含本次载荷")),
            ("kg·含本次载荷", ("kg", "含本次载荷")),
            ("kg· 含本次载荷", ("kg", "含本次载荷")),
            ("kg ·含本次载荷", ("kg", "含本次载荷")),
            ("kg•含本次载荷", ("kg", "含本次载荷")),
            ("kg・含本次载荷", ("kg", "含本次载荷")),
            ("kg⋅含本次载荷", ("kg", "含本次载荷")),
            ("kg（含本次载荷·非空车）", ("kg", "含本次载荷·非空车")),
            ("N·m/轮", ("N·m/轮", "")),
            ("N·m/组", ("N·m/组", "")),
            ("kg·m²", ("kg·m²", "")),
            ("N·s/m", ("N·s/m", "")),
            ("N·m·s/rad", ("N·m·s/rad", "")),
            ("mm·s", ("mm·s", "")),
            ("kg·m²·轮组锁定", ("kg·m²", "轮组锁定")),
            ("N·m/轮·单轮额定", ("N·m/轮", "单轮额定")),
            ("N·m/组·每组额定", ("N·m/组", "每组额定")),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(parse_unit_base_and_note(raw), expected)

        # End-to-end assess_design checks: dot spacing accepted, scope/unit conflicts still blocked
        for exp_opt, exp_unit, orig, got_unit, ok in (
            ("kg · 含本次载荷", "kg · 请选择", 85, "kg·含本次载荷", True),
            ("kg · 含本次载荷", "kg · 请选择", 85, "kg · 含本次载荷", True),
            ("kg · 含本次载荷", "kg · 请选择", 85, "kg•含本次载荷", True),
            ("kg · 含本次载荷", "kg · 请选择", 85, "kg（含本次载荷·非空车）", True),
            ("kg · 含本次载荷", "kg · 请选择", 85, "kg·空车", False),
            ("kg · 含本次载荷", "kg · 请选择", 85, "kg·不含本次载荷", False),
            ("kg · 含本次载荷", "kg · 请选择", 85, "kg·净重", False),
            (None, "N·m/轮", 20, "N·m/轮·单轮额定", True),
            (None, "N·m/轮", 20, "N·m/组·每组额定", False),
            (None, "kg·m²", 15, "kg·m²·轮组锁定", True),
            (None, "mm", 200, "mm·s", False),
            (None, "mm", 200, "kg", False),
        ):
            with self.subTest(exp=exp_opt or exp_unit, got=got_unit):
                candidate, entries = _reply()
                entries[0].update({
                    FIELD_KEYS["option"]: exp_opt, FIELD_KEYS["unit"]: exp_unit,
                    FIELD_KEYS["value"]: orig, FIELD_KEYS["state"]: "用户已给",
                })
                candidate["字段清单"][0].update({"用户原值": orig, "候选值": orig, "单位": got_unit})
                assessment = assess_design(candidate, entries)
                self.assertEqual(assessment["状态"], "可供审阅" if ok else "设计待澄清", assessment["缺项"])

    def test_r5_2_d7_control_law_prompt_and_rules_preserve_at_d(self):
        rules_path = Path(__file__).resolve().parents[1] / "prompts" / "规格补全规则.txt"
        rules_text = rules_path.read_text(encoding="utf-8")
        for text in (REPLY_FORMAT, rules_text):
            for phrase in ("控制与验证!D7", '"@D"', "依据与假设", "τ=τ额定×clamp((目标−v_rim)/尺度,−1,+1)"):
                self.assertIn(phrase, text)

    def test_r5_3_empty_candidate_guidance_and_pending_null_contract(self):
        # Round 5 Scenario 1 case: delegated row changed to "AI 推算" while leaving candidate None/empty
        for bad_val in (None, ""):
            with self.subTest(bad_val=bad_val):
                candidate, entries = _reply()
                candidate["字段清单"][2].update({
                    "来源类别": "AI 推算", "候选值": bad_val,
                    "依据与假设": "用户委派AI，但横向宽度无法唯一反推", "用途": "横向待核项",
                })
                res = assess_design(candidate, entries)
                self.assertEqual(res["状态"], "设计待澄清")
                matches = [msg for msg in res["缺项"] if "D9「记录坐标原点」.候选值缺少内容" in msg]
                self.assertEqual(len(matches), 1, res["缺项"])
                for hint in ("待核", "null", "待核影响", "@D"):
                    self.assertIn(hint, matches[0])

        # Pending contract preserved: source="待核" requires candidate=None and concrete 待核影响
        ok_cand, ok_entries = _reply()
        ok_cand["字段清单"][2].update({
            "来源类别": "待核", "候选值": None, "单位": "mm",
            "依据与假设": None, "用途": "横向待核项", "待核影响": "未验证通道余量",
        })
        self.assertEqual(assess_design(ok_cand, ok_entries), {"状态": "可供审阅", "缺项": []})

        for non_null in ("", "待核"):
            with self.subTest(pending_val=non_null):
                bad_pending = deepcopy(ok_cand)
                bad_pending["字段清单"][2]["候选值"] = non_null
                res = assess_design(bad_pending, ok_entries)
                self.assertEqual(res["状态"], "设计待澄清")
                self.assertTrue(
                    any("D9「记录坐标原点」.候选值须为 null（待核）" in msg for msg in res["缺项"]),
                    res["缺项"],
                )

    def test_r6_2_step_count_units_shared_prompt_at_u_and_torque_redline(self):
        import design_generation as generation
        import design_request as req_mod
        from design_contract import STEP_COUNT_UNITS

        for unit in ("级", "级/方向", "级/向", "级/每程", "级/单程", "级/程", "级/单向", "级/每方向", "级/段"):
            self.assertIn(unit, STEP_COUNT_UNITS)
            self.assertIn(unit, generation._GENERIC_SCALES)
            self.assertIn(unit, req_mod.UNITS)
            with self.subTest(step_unit=unit):
                candidate, entries = _reply()
                entries[0].update({
                    FIELD_KEYS["field"]: "连续台阶数", FIELD_KEYS["option"]: None,
                    FIELD_KEYS["unit"]: "级", FIELD_KEYS["value"]: 20, FIELD_KEYS["state"]: "用户已给",
                })
                candidate["字段清单"][0].update({
                    "字段名": "连续台阶数", "用户原值": 20, "候选值": 20, "单位": unit,
                })
                candidate["入模数值参数"] = {"stepCount": 20}
                self.assertEqual(assess_design(candidate, entries), {"状态": "可供审阅", "缺项": []})

        # Scope redlines & arbitrary slash units MUST remain rejected
        for exp_unit, orig, bad_unit in (
            ("N·m/轮", 20, "N·m/组"),
            ("N·m/组", 40, "N·m/轮"),
            ("mm", 200, "mm/每程"),
            ("kg", 85, "kg/组"),
        ):
            with self.subTest(exp=exp_unit, bad=bad_unit):
                candidate, entries = _reply()
                entries[0].update({
                    FIELD_KEYS["option"]: None, FIELD_KEYS["unit"]: exp_unit,
                    FIELD_KEYS["value"]: orig, FIELD_KEYS["state"]: "用户已给",
                })
                candidate["字段清单"][0].update({"用户原值": orig, "候选值": orig, "单位": bad_unit})
                self.assertEqual(assess_design(candidate, entries)["状态"], "设计待澄清")

        rules_text = (Path(__file__).resolve().parents[1] / "prompts" / "规格补全规则.txt").read_text(encoding="utf-8")
        for text in (REPLY_FORMAT, rules_text):
            self.assertIn('"@U"', text)
            self.assertIn("级/每程", text)

    def test_m5_p0_1_empty_vehicle_plus_payload_and_loaded_mass_cross_check(self):
        from week14 import multibody_mapping as mbm

        # 1. 空车 + 任务载荷质量 (kg) -> bodyMass 期望值为空车 + 载荷 = 30 kg
        cand, entries = _reply()
        payload_entry = _entry(19, "任务载荷质量", 8, "用户锁定")
        payload_entry.update({
            FIELD_KEYS["sheet"]: "任务与整车",
            FIELD_KEYS["unit"]: "kg",
            FIELD_KEYS["option"]: None,
        })
        entries.append(payload_entry)
        entries[0].update({
            FIELD_KEYS["sheet"]: "任务与整车", FIELD_KEYS["row"]: 18, FIELD_KEYS["field"]: "已知车辆质量",
            FIELD_KEYS["option"]: "kg · 空车", FIELD_KEYS["unit"]: "kg · 请选择",
            FIELD_KEYS["value"]: 22, FIELD_KEYS["state"]: "用户锁定",
        })
        cand["字段清单"][0].update({
            "填写页": "任务与整车", "行": 18, "字段名": "已知车辆质量",
            "用户原值": 22, "候选值": 22, "单位": "kg · 空车", "来源类别": "用户给定",
        })
        cand["字段清单"].append({
            "填写页": "任务与整车", "行": 19, "字段名": "任务载荷质量",
            "用户原值": 8, "候选值": 8, "单位": "kg", "来源类别": "用户给定",
            "依据与假设": "试验载荷", "用途": "计划入模", "待核影响": None,
        })
        cand["入模数值参数"] = {"bodyMass": 30.0}
        self.assertEqual(assess_design(cand, entries), {"状态": "可供审阅", "缺项": []})

        # 仅填 22 kg（遗漏载荷）须被拦住并提示空车 + 载荷总重 30 kg
        bad_empty = deepcopy(cand)
        bad_empty["入模数值参数"]["bodyMass"] = 22.0
        res_empty = assess_design(bad_empty, entries)
        self.assertEqual(res_empty["状态"], "设计待澄清")
        self.assertTrue(
            any("任务载荷质量" in msg and "30" in msg for msg in res_empty["缺项"]),
            res_empty["缺项"],
        )

        # 2. g 单位空车 + g 单位任务载荷换算一致
        cand_g = deepcopy(cand)
        entries_g = deepcopy(entries)
        entries_g[0].update({FIELD_KEYS["option"]: "g · 空车", FIELD_KEYS["value"]: 22000})
        entries_g[3].update({FIELD_KEYS["unit"]: "g", FIELD_KEYS["value"]: 8000})
        cand_g["字段清单"][0].update({"用户原值": 22000, "候选值": 22000, "单位": "g · 空车"})
        cand_g["字段清单"][3].update({"用户原值": 8000, "候选值": 8000, "单位": "g"})
        self.assertEqual(assess_design(cand_g, entries_g), {"状态": "可供审阅", "缺项": []})

        # 3. 含本次载荷口径（或无空车标记）保持等于「已知车辆质量」，严禁重复叠加任务载荷
        cand_loaded = deepcopy(cand)
        entries_loaded = deepcopy(entries)
        entries_loaded[0].update({FIELD_KEYS["option"]: "kg · 含本次载荷", FIELD_KEYS["value"]: 30})
        cand_loaded["字段清单"][0].update({"用户原值": 30, "候选值": 30, "单位": "kg · 含本次载荷"})
        cand_loaded["入模数值参数"] = {"bodyMass": 30.0}
        self.assertEqual(assess_design(cand_loaded, entries_loaded), {"状态": "可供审阅", "缺项": []})
        bad_double = deepcopy(cand_loaded)
        bad_double["入模数值参数"]["bodyMass"] = 38.0
        self.assertEqual(assess_design(bad_double, entries_loaded)["状态"], "设计待澄清")

        cand_plain = deepcopy(cand_loaded)
        entries_plain = deepcopy(entries_loaded)
        entries_plain[0].update({FIELD_KEYS["option"]: None, FIELD_KEYS["unit"]: "kg"})
        cand_plain["字段清单"][0].update({"单位": "kg"})
        self.assertEqual(assess_design(cand_plain, entries_plain), {"状态": "可供审阅", "缺项": []})

        # 4. 下游通用多体映射（multibody_mapping）可无缝消费「空车 + 载荷 -> bodyMass=30」确认设计
        mb_cand = deepcopy(cand)
        mb_cand["入模数值参数"] = {
            "俯仰惯量口径": "轮组锁定",
            "bodyMass": 30.0,
            "pitchInertia": 2.2,
            "initialBodyX": 0.0,
            "initialBodyZ": 0.12,
            "轮组": [
                {"id": "frontMain", "挂载点": "车架", "dx": 0.2, "dz": 0.0, "radius": 0.12, "wheelInertia": 0.015, "driven": True, "torqueLimit": 24.0, "wheelMass": 1.2},
                {"id": "rearMain", "挂载点": "车架", "dx": -0.2, "dz": 0.0, "radius": 0.12, "wheelInertia": 0.015, "driven": True, "torqueLimit": 24.0, "wheelMass": 1.2},
            ],
            "地形": {"类型": "纯上", "firstRiserX": 1.0, "stepCount": 3, "stepRise": 0.15, "stepRun": 0.28},
        }
        self.assertEqual(assess_design(mb_cand, entries), {"状态": "可供审阅", "缺项": []})
        spec = mbm.extract_multibody_mapping({"整车候选": mb_cand})
        self.assertAlmostEqual(spec["audit_totals"]["bodyMass"], 30.0, places=9)

    def test_m5_p0_2_passive_aux_wheel_torque_limit_zero_or_omitted_and_active_strict(self):
        from week14 import multibody_assembly as mba, multibody_mapping as mbm, planar_mapping as pm
        from week14.tests.test_planar_mapping import fixture as planar_fixture

        cand, entries = _reply()
        base_mb = {
            "俯仰惯量口径": "轮组锁定",
            "bodyMass": 30.0,
            "pitchInertia": 2.2,
            "torqueLimitMain": 24.0,
            "torqueLimitNose": 0,
            "initialBodyX": 0.0,
            "initialBodyZ": 0.72,
            "机构": [{
                "id": "swingArm", "类型": "转动摆臂", "挂载点": "车架", "dx": 0.25, "dz": 0.05,
                "armDx": 0.18, "phiMinDeg": -45.0, "phiMaxDeg": 45.0, "maxTorque": 18.0, "maxOmega": 2.0,
                "armMass": 1.5,
            }],
            "轮组": [
                {"id": "noseWheel", "挂载点": "swingArm", "radius": 0.07, "wheelInertia": 0.003, "driven": False, "torqueLimit": 0, "wheelMass": 0.6},
                {"id": "frontMain", "挂载点": "车架", "dx": 0.20, "dz": 0.0, "radius": 0.12, "wheelInertia": 0.015, "driven": True, "torqueLimit": 24.0, "wheelMass": 1.2},
                {"id": "rearMain", "挂载点": "车架", "dx": -0.20, "dz": 0.0, "radius": 0.12, "wheelInertia": 0.015, "driven": True, "torqueLimit": 24.0, "wheelMass": 1.2},
            ],
            "地形": {"类型": "纯下", "firstDropX": 0.65, "stepCount": 5, "stepDrop": 0.12, "stepRun": 0.28},
        }
        # 1. 从动辅助轮 torqueLimitNose=0 且 轮组[].driven=False -> 读回 + 映射 + 骨架装配全通
        cand["入模数值参数"] = deepcopy(base_mb)
        self.assertEqual(assess_design(cand, entries), {"状态": "可供审阅", "缺项": []})
        req0 = mbm.extract_multibody_mapping({"整车候选": cand})
        self.assertNotIn("noseWheel_torqueLimit", req0["parameters"])
        skel = mba.build_multibody_skeleton(req0, "PassiveNoseVehicle")
        self.assertIn("noseWheel.driveTorque = 0.0;", skel)

        # 2. 省略 torqueLimitNose 与 轮组[].torqueLimit -> 同样全通
        cand_omit = deepcopy(cand)
        cand_omit["入模数值参数"].pop("torqueLimitNose")
        cand_omit["入模数值参数"]["轮组"][0].pop("torqueLimit")
        self.assertEqual(assess_design(cand_omit, entries), {"状态": "可供审阅", "缺项": []})
        req_omit = mbm.extract_multibody_mapping({"整车候选": cand_omit})
        self.assertNotIn("noseWheel_torqueLimit", req_omit["parameters"])

        # 3. 负数 torqueLimitNose 仍被严格拒绝
        cand_neg = deepcopy(cand)
        cand_neg["入模数值参数"]["torqueLimitNose"] = -1.0
        res_neg = assess_design(cand_neg, entries)
        self.assertEqual(res_neg["状态"], "设计待澄清")
        self.assertTrue(any("torqueLimitNose须为非负数" in m for m in res_neg["缺项"]), res_neg["缺项"])

        # 4. 主动辅助轮（driven=True）torqueLimit=0 仍被严格拒绝
        cand_active_zero = deepcopy(cand)
        cand_active_zero["入模数值参数"]["轮组"][0]["driven"] = True
        cand_active_zero["入模数值参数"]["轮组"][0]["torqueLimit"] = 0.0
        res_az = assess_design(cand_active_zero, entries)
        self.assertEqual(res_az["状态"], "设计待澄清")
        self.assertTrue(any("noseWheel].torqueLimit须为正数" in m for m in res_az["缺项"]), res_az["缺项"])

        # 5. 旧 V13Planar 固定轴主动鼻轮映射仍要求 torqueLimitNose > 0
        p_ver, p_snap = planar_fixture()
        p_ver["整车候选"]["入模数值参数"] = {"torqueLimitNose": 0}
        with self.assertRaises(pm.PlanarMappingError):
            pm.extract_planar_mapping(p_ver, p_snap)

    def test_m5_p1_1_p1_3_p2_1_prompt_contract_guidance(self):
        for phrase in (
            "用户已给", "用户锁定", '"用户给定"', "仅有尺寸限制", '"用户约束"', "已有待核", '"待核"', "不适用", '"不适用"',
            "精简内部推理", "未转义英文双引号",
            "纯从动轮", "torqueLimitNose", "轮组[].driven",
            "禁止填写“地形”“仿真”“整车”等非编号泛称",
        ):
            self.assertIn(phrase, REPLY_FORMAT)

    def test_field_list_expands_at_d_u_i_j_placeholders(self):
        """模型直接返回 字段清单 字典列表时，同样展开 @D/@U/@I/@J 占位符（数值与文本锁定项均兼容）。"""
        import json
        from design_runtime import read_completion

        cand, entries = _reply()
        entries[0].update({
            FIELD_KEYS["sheet"]: "轮组与机构",
            FIELD_KEYS["row"]: 19,
            FIELD_KEYS["field"]: "前主轮轮距",
            FIELD_KEYS["option"]: None,
            FIELD_KEYS["unit"]: "mm",
            FIELD_KEYS["value"]: 500,
            FIELD_KEYS["state"]: "用户已给",
            "I 本次依据": "客户规格表",
            "J 用途": "横向轮距约束",
        })
        cand["字段清单"][0].update({
            "填写页": "轮组与机构",
            "行": 19,
            "字段名": "前主轮轮距",
            "用户原值": 500,
            "来源类别": "用户给定",
            "候选值": "@D",
            "单位": "@U",
            "依据与假设": "@I；补充核验",
            "用途": "@J",
        })
        raw = json.dumps({
            "id": "chatcmpl-atd",
            "model": "deepseek-flash",
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(cand, ensure_ascii=False)}}],
        }, ensure_ascii=False).encode("utf-8")
        report: dict = {}
        parsed = read_completion(raw, entries, report, normalize_layout=True)
        row0 = parsed["字段清单"][0]
        self.assertEqual(row0["候选值"], 500)
        self.assertEqual(row0["单位"], "mm")
        self.assertEqual(row0["依据与假设"], "客户规格表；补充核验")
        self.assertEqual(row0["用途"], "横向轮距约束")
        self.assertEqual(assess_design(parsed, entries), {"状态": "可供审阅", "缺项": []})


if __name__ == "__main__":
    unittest.main()
