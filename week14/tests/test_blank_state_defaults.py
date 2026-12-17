"""定向单测：G 列智能默认保护与核心必填留空提醒（零模板改动、零快照哈希变动）。"""

from __future__ import annotations

from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from openpyxl import load_workbook

from week14 import design_contract as contract
from week14 import design_request as req_mod
from week14 import spec_reader
from week14 import v13
from week14.tests.test_design_contract import _entry, _field, _reply


class TestBlankStateDefaults(unittest.TestCase):
    def test_blank_state_summary_classifies_given_required_and_optional(self) -> None:
        fields = [
            {"sheet": "任务与整车", "field": "任务说明与完成条件", "row": 7, "value": "纯上 6 级", "state": None},
            {"sheet": "任务与整车", "field": "连续台阶数", "row": 9, "value": 6, "state": None},
            {"sheet": "任务与整车", "field": "台阶高度", "row": 10, "value": None, "state": None},
            {"sheet": "轮组与机构", "field": "轮轴安装位置（可填轴距和高低差）", "row": 10, "value": None, "state": None},
            {"sheet": "任务与整车", "field": "整车质心位置", "row": 22, "value": None, "state": None},
            {"sheet": "任务与整车", "field": "整车总长", "row": 15, "value": None, "state": None},
            {"sheet": "轮组与机构", "field": "主轮外径", "row": 8, "value": None, "state": "委派 AI"},
        ]
        summary = spec_reader.blank_state_summary(fields)
        self.assertEqual([x["field"] for x in summary["implied_given"]], ["任务说明与完成条件", "连续台阶数"])
        self.assertEqual([x["field"] for x in summary["missing_required"]], ["台阶高度", "轮轴安装位置（可填轴距和高低差）"])
        self.assertEqual([x["field"] for x in summary["implied_delegated"]], ["整车质心位置", "整车总长"])

        notices = "\n".join(spec_reader.format_blank_state_notices(fields))
        self.assertIn("2 项核心必填格留空", notices)
        self.assertIn("任务与整车!D10「台阶高度」", notices)
        self.assertIn("轮组与机构!D10「轮轴安装位置（可填轴距和高低差）」", notices)
        self.assertIn("自动按「用户给定」保护", notices)
        self.assertIn("选填格全空的 2 项默认放行由 AI 补全", notices)

    def test_flat_ground_skips_step_rise_and_run_warnings(self) -> None:
        fields = [
            {"sheet": "任务与整车", "field": "连续台阶数", "row": 9, "value": 0, "state": "用户锁定"},
            {"sheet": "任务与整车", "field": "台阶高度", "row": 10, "value": None, "state": None},
            {"sheet": "任务与整车", "field": "踏步深度", "row": 11, "value": None, "state": None},
        ]
        summary = spec_reader.blank_state_summary(fields)
        self.assertEqual(summary["missing_required"], [])
        self.assertEqual(len(summary["implied_delegated"]), 2)

    def test_contract_protects_text_value_when_g_column_blank(self) -> None:
        cand, entries = _reply()
        # 将第 0 项改为：D 列填了非空文字，但 G 列留空（state=None）
        entries[0][contract.FIELD_KEYS["value"]] = "干燥混凝土与高摩擦橡胶"
        entries[0][contract.FIELD_KEYS["unit"]] = "文字"
        entries[0][contract.FIELD_KEYS["state"]] = None

        # 模型误把该项标成 AI 选值 -> 应拦截
        cand["字段清单"][0].update({
            "用户原值": "干燥混凝土与高摩擦橡胶",
            "候选值": "钢板与硬塑料",
            "单位": "文字",
            "来源类别": "AI 选值",
        })
        res_bad = contract.assess_design(cand, entries)
        self.assertTrue(any("来源类别须为「用户给定」" in m for m in res_bad["缺项"]), res_bad["缺项"])

        # 模型正确标成 用户给定 且保留原话 -> 应通过该项检查
        cand["字段清单"][0].update({
            "用户原值": "干燥混凝土与高摩擦橡胶",
            "候选值": "干燥混凝土与高摩擦橡胶",
            "单位": "文字",
            "来源类别": "用户给定",
        })
        res_ok = contract.assess_design(cand, entries)
        self.assertEqual(res_ok["状态"], "可供审阅", res_ok["缺项"])

    def test_read_and_preview_emit_notices_without_altering_snapshot_fields(self) -> None:
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            projects_root = tmp_path / "projects"
            xlsx = tmp_path / "partial.xlsx"
            wb = load_workbook(v13.TEMPLATE)
            # 在正式模板里只填 2 格且 G 列留空，其余核心必填留空
            wb["任务与整车"]["D7"] = "纯上 4 级楼梯测试"
            wb["任务与整车"]["G7"] = None
            wb["任务与整车"]["D9"] = 4
            wb["任务与整车"]["G9"] = None
            wb.save(xlsx)
            wb.close()

            def run_cli(*argv: str) -> tuple[int, str]:
                buf = StringIO()
                with patch.object(v13, "PROJECTS", projects_root), \
                        patch.object(sys, "argv", ["v13", *argv]), \
                        redirect_stdout(buf):
                    rc = v13.main()
                return rc, buf.getvalue()

            self.assertEqual(run_cli("new", "g_default_proj", "--from", str(xlsx))[0], 0)
            rc_read, out_read = run_cli("read", "g_default_proj")
            self.assertEqual(rc_read, 0, out_read)
            self.assertIn("核心必填格留空", out_read)
            self.assertIn("G 列自动默认", out_read)

            rc_prev, out_prev = run_cli("preview", "g_default_proj")
            self.assertEqual(rc_prev, 0, out_prev)
            self.assertIn("核心必填格留空", out_prev)
            self.assertIn("G 列自动默认", out_prev)

            # 原始快照中 state 仍保持 None，未篡改原表数据
            rec_dir = next((projects_root / "g_default_proj" / "读表记录").iterdir())
            _, fields = req_mod.read_snapshot(rec_dir, v13.TEMPLATE, v13.FORM)
            row_d7 = next(f for f in fields if f["sheet"] == "任务与整车" and f["field"] == "任务说明与完成条件")
            self.assertEqual(row_d7["value"], "纯上 4 级楼梯测试")
            self.assertIsNone(row_d7["state"])


if __name__ == "__main__":
    unittest.main()
