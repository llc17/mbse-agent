"""V13.1.2 B560 独立人工终验暴露的 7 项 CLI 与交互体验修复离线回归单测（0 API）。"""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import csv
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

import design_contract as contract
import design_request as req_mod
import design_review as review
import design_runtime as runtime
import design_tools as tools
import design_trajectory as trajectory
import spec_reader
import v13
import v13_project_cli as cli
from week14.tests.test_design_contract import _entry, _field, _reply
from week14.tests.test_multibody_trajectory import build_multibody_fixture


def _auth_args(**overrides):
    base = dict(
        model=None,
        requests=16,
        repairs=6,
        single_input=600000,
        max_output=None,
        timeout=1800,
        fee=None,
        hours=4.0,
        parse_limit=3,
        compile_limit=3,
        simulate_limit=3,
        parse_timeout=180,
        compile_timeout=600,
        simulate_timeout=900,
        proposal=None,
        reason="",
        approval_note="批准",
        yes=False,
        force=False,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _sample_multibody_params() -> dict:
    return {
        "俯仰惯量口径": "轮组锁定",
        "bodyMass": 80.9,
        "pitchInertia": 9.75,
        "radiusMain": 0.18,
        "radiusNose": 0.07,
        "axleXNose": 0.4626,
        "axleZNose": -0.0904,
        "axleXFront": 0.1882,
        "axleZFront": -0.1039,
        "axleXRear": -0.3718,
        "axleZRear": -0.1039,
        "wheelInertiaNose": 0.0221,
        "wheelInertiaMain": 0.162,
        "torqueLimitMain": 100.0,
        "torqueLimitNose": 17.0,
        "speedTarget": 0.08,
        "speedScale": 0.03,
        "contactK": 2.0e6,
        "contactC": 5000.0,
        "frictionMu": 0.8,
        "slipScale": 0.01,
        "gravity": 9.81,
        "initialBodyX": 0.0,
        "initialBodyZ": 0.2839,
        "initialPitchDeg": 0.0,
        "stepCount": 6,
        "stepRise": 0.155,
        "stepRun": 0.29,
        "stop_time_s": 300.0,
        "output_interval_s": 0.01,
        "max_step_s": 0.002,
        "tolerance": 1e-5,
        "求解器": "DASSL",
        "轮组": [
            {
                "id": "frontMain",
                "名称": "前主轮对",
                "挂载点": "chassis",
                "dx": 0.1882,
                "dz": -0.1039,
                "radius": 0.18,
                "wheelInertia": 0.162,
                "driven": True,
                "torqueLimit": 100.0,
                "wheelMass": 10.0,
            },
            {
                "id": "rearMain",
                "名称": "后主轮对",
                "挂载点": "chassis",
                "dx": -0.3718,
                "dz": -0.1039,
                "radius": 0.18,
                "wheelInertia": 0.162,
                "driven": True,
                "torqueLimit": 100.0,
                "wheelMass": 10.0,
            },
            {
                "id": "nosePair",
                "名称": "鼻轮对",
                "挂载点": "armExtend",
                "radius": 0.07,
                "wheelInertia": 0.0221,
                "driven": True,
                "torqueLimit": 17.0,
                "wheelMass": 9.0,
            },
        ],
        "机构": [
            {
                "id": "armSwing",
                "名称": "前置摆臂",
                "类型": "转动摆臂",
                "挂载点": "chassis",
                "dx": 0.3082,
                "dz": -0.1039,
                "armDx": 0.14,
                "armDz": 0.0,
                "phiInitDeg": 5.0,
                "phiMinDeg": -85.0,
                "phiMaxDeg": 70.0,
                "maxTorque": 180.0,
                "maxOmega": 0.35,
                "armMass": 2.0,
                "控制模式": "位置伺服",
                "动作策略": "平地保持+5°，爬楼主动前探下压",
            },
            {
                "id": "armExtend",
                "名称": "摆臂伸缩段",
                "类型": "直线伸缩",
                "挂载点": "armSwing",
                "axisX": 1.0,
                "axisZ": 0.0,
                "sMin": 0.0,
                "sMax": 0.1,
                "sInit": 0.015,
                "maxForce": 1000.0,
                "maxSpeed": 0.007,
                "sliderMass": 4.0,
                "控制模式": "位置伺服",
                "动作策略": "随摆臂联动伸缩",
            },
        ],
        "地形": {
            "类型": "纯上",
            "firstRiserX": 5.0,
            "stepCount": 6,
            "stepRise": 0.155,
            "stepRun": 0.29,
        },
    }


def _make_workbook_with_na_d14(dest: Path) -> None:
    """复制正式空白模板（V2）并在 控制与验证!D13 填入解释文字同时将 G13 标为「不适用」。"""
    wb = load_workbook(v13.TEMPLATE)
    try:
        ws = wb["控制与验证"]
        ws["D13"].value = "仅考虑机械驱动，不考虑电池电气能耗"
        ws["G13"].value = "不适用"
        wb.save(dest)
    finally:
        wb.close()


class TestUx1PowerShellCliCmdAndNewHint(unittest.TestCase):
    """① 统一 CLI 命令前缀自适应 PowerShell / CMD / 非 Windows，并在 new 明确提示交互向导。"""

    def test_cli_cmd_respects_env_and_platform_defaults(self):
        with patch.dict(os.environ, {"V13_CLI_CMD": r".\v13.cmd"}, clear=False):
            self.assertEqual(cli.cli_cmd(), r".\v13.cmd")
        with patch.dict(os.environ, {"V13_CLI_CMD": "custom-v13"}, clear=False):
            self.assertEqual(cli.cli_cmd(), "custom-v13")
        env_without = {k: v for k, v in os.environ.items() if k != "V13_CLI_CMD"}
        with patch.dict(os.environ, env_without, clear=True):
            with patch.object(cli.os, "name", "nt"):
                self.assertEqual(cli.cli_cmd(), r".\v13.ps1")
            with patch.object(cli.os, "name", "posix"):
                self.assertEqual(cli.cli_cmd(), "v13")

    def test_launchers_set_v13_cli_cmd_and_new_mentions_interactive_authorize(self):
        ps1_text = (ROOT / "v13.ps1").read_text(encoding="utf-8")
        cmd_text = (ROOT / "v13.cmd").read_text(encoding="utf-8")
        self.assertIn("V13_CLI_CMD", ps1_text)
        self.assertIn(r".\v13.ps1", ps1_text)
        self.assertIn(r'set "V13_CLI_CMD=.\v13.cmd"', cmd_text)

        with TemporaryDirectory() as tmp:
            projects_root = Path(tmp) / "projects"
            out = StringIO()
            with patch.object(v13, "PROJECTS", projects_root), \
                    patch.dict(os.environ, {"V13_CLI_CMD": r".\v13.ps1"}, clear=False), \
                    patch.object(sys, "argv", ["v13", "new", "向导提示测试", "--need", "纯上 6 级"]), \
                    redirect_stdout(out):
                rc = v13.main()
            self.assertEqual(rc, 0)
            txt = out.getvalue()
            self.assertIn(r'.\v13.ps1 authorize "向导提示测试"', txt)
            self.assertIn("不带参数", txt)
            self.assertIn("交互式", txt)
            self.assertIn(r'.\v13.ps1 read "向导提示测试"', txt)

    def test_ps1_launcher_emits_powershell_command_hints_in_status(self):
        ps1 = ROOT / "v13.ps1"
        res = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1), "status", "B560终验01"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn(r".\v13.ps1", res.stdout)
        self.assertNotIn("推荐下一步：v13 ", res.stdout)


class TestUx2And3AuthorizeInteractiveWizard(unittest.TestCase):
    """②③ authorize 默认值直白提示、字面“默认”兜底、原地循环校验重问与优雅取消。"""

    def test_empty_enter_and_literal_default_adopt_defaults_cleanly(self):
        with TemporaryDirectory() as tmp:
            project = Path(tmp) / "默认兜底测试"
            project.mkdir()
            # 交替使用空回车、字面“默认”/“default”/“缺省”及带空白写法
            answers = iter([
                "默认",        # 模型 -> deepseek-flash
                "",            # 请求次数 -> 16
                "default",     # 纠错次数 -> 6
                "  缺省 ",     # 单次输入 -> 600000
                "DEFAULT",     # 超时 -> 1800
                "默认",        # 费用 -> 10.00
                "",            # 窗口 -> 4
                "default",     # parse_limit -> 3
                "缺省",        # compile_limit -> 3
                "",            # simulate_limit -> 3
                "默认",        # simulate_timeout -> 900
                "yes",         # 确认写入
            ])
            prompts_seen: list[str] = []

            def fake_input(prompt: str = "") -> str:
                prompts_seen.append(prompt)
                return next(answers)

            out = StringIO()
            with patch("builtins.input", side_effect=fake_input), redirect_stdout(out):
                rc = cli.run_authorize(_auth_args(), project)
            self.assertEqual(rc, 0, out.getvalue())
            txt = out.getvalue()
            self.assertIn("直接按回车（留空）即采用", txt)
            self.assertIn("输入 q 或按 Ctrl+C 可随时取消", txt)
            self.assertIn("提示：已采用默认值 deepseek-flash（下次直接留空按回车即可）。", txt)
            self.assertIn("提示：已采用默认值 10.00（下次直接留空按回车即可）。", txt)
            for p in prompts_seen[:-1]:
                self.assertIn("留空回车采用", p)
            shared = json.loads((project / "执行授权" / "共享预算.json").read_bytes())
            self.assertEqual(shared["模型"], "deepseek-flash")
            self.assertEqual(shared["请求次数"], 16)
            self.assertEqual(shared["费用USD"], "10.00")

    def test_invalid_inputs_retry_in_place_without_exiting(self):
        with TemporaryDirectory() as tmp:
            project = Path(tmp) / "原地重问测试"
            project.mkdir()
            answers = iter([
                "gpt-4o", "deepseek-v4-pro", "deepseek-flash",  # 非法与旧 Pro 均拦截，仅接受最新 deepseek-flash
                "abc", "0", "12",                # 请求次数先非数字、再超界、再合法
                "-1", "4",                       # 纠错次数先负数、再合法
                "500", "200000",                 # 单次输入先过小、再合法
                "10", "900",                     # 超时先过小、再合法
                "xyz", "-5", "0.001", "20.00",   # 费用先乱写、再负、再低于最低预留、再合法
                "0", "inf", "1e20", "6",         # 窗口先 0、再 inf、再溢出、再合法
                "0", "2",                        # parse_limit
                "-2", "2",                       # compile_limit
                "abc", "2",                      # simulate_limit
                "0", "600",                      # simulate_timeout
                "", "maybe", "批准",             # 确认提示先留空、再无效词、再批准
            ])
            out = StringIO()
            with patch("builtins.input", side_effect=answers), redirect_stdout(out):
                rc = cli.run_authorize(_auth_args(), project)
            self.assertEqual(rc, 0, out.getvalue())
            txt = out.getvalue()
            self.assertIn("输入无效：", txt)
            self.assertIn("不支持的模型：gpt-4o", txt)
            self.assertIn("不支持的模型：deepseek-v4-pro", txt)
            self.assertIn("小于最低安全单次预留", txt)
            shared = json.loads((project / "执行授权" / "共享预算.json").read_bytes())
            self.assertEqual(shared["模型"], "deepseek-flash")
            self.assertEqual(shared["请求次数"], 12)
            self.assertEqual(shared["纠错请求次数"], 4)
            self.assertEqual(shared["费用USD"], "20.00")
            self.assertEqual(shared["仿真超时秒"], 600)

    def test_cancel_tokens_ctrl_c_and_eof_exit_cleanly_without_writing_files(self):
        cases = [
            ("q_first_field", ["q"], 1),
            ("Q_upper", ["", "Q"], 1),
            ("quit_midway", ["", "", "quit"], 1),
            ("chinese_cancel", ["", "取消"], 1),
            ("confirm_no", [""] * 11 + ["n"], 1),
            ("eof_midway", ["", EOFError()], 1),
            ("ctrl_c_midway", ["", KeyboardInterrupt()], 130),
            ("ctrl_c_confirm", [""] * 11 + [KeyboardInterrupt()], 130),
        ]
        with TemporaryDirectory() as tmp:
            for label, seq, expected_rc in cases:
                with self.subTest(case=label):
                    project = Path(tmp) / f"cancel_{label}"
                    project.mkdir()

                    def make_feeder(items):
                        it = iter(items)

                        def _feed(_prompt=""):
                            val = next(it)
                            if isinstance(val, BaseException):
                                raise val
                            return val
                        return _feed

                    out = StringIO()
                    with patch("builtins.input", side_effect=make_feeder(seq)), redirect_stdout(out):
                        rc = cli.run_authorize(_auth_args(), project)
                    self.assertEqual(rc, expected_rc, out.getvalue())
                    self.assertIn("已取消", out.getvalue())
                    self.assertFalse((project / "执行授权" / "共享预算.json").exists())

    def test_noninteractive_yes_fails_fast_without_calling_input(self):
        with TemporaryDirectory() as tmp:
            project = Path(tmp) / "非交互快速失败"
            project.mkdir()
            with patch("builtins.input", side_effect=AssertionError("非交互模式不得调用 input")):
                with self.assertRaisesRegex(ValueError, "requests"):
                    cli.run_authorize(_auth_args(yes=True, requests=0), project)
                self.assertFalse((project / "执行授权" / "共享预算.json").exists())

    def test_interactive_invalid_cli_max_output_fails_fast_instead_of_looping_fee(self):
        with TemporaryDirectory() as tmp:
            project = Path(tmp) / "非法max_output快速失败"
            project.mkdir()
            answers = iter([""])  # 选择默认模型后立即校验 --max-output，不得进入无解费用死循环
            with patch("builtins.input", side_effect=answers), redirect_stdout(StringIO()):
                with self.assertRaisesRegex(ValueError, "--max-output"):
                    cli.run_authorize(_auth_args(yes=False, max_output=10), project)
            self.assertFalse((project / "执行授权" / "共享预算.json").exists())


class TestUx4NotApplicableWithTextDualDefense(unittest.TestCase):
    """④ G=不适用 且 D 列有解释文字的双重防线（前置提醒 + 契约安全归一化 + 历史哈希零回归）。"""

    def test_read_and_preview_warn_once_inject_na_hint_and_preserve_snapshot_hash(self):
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            projects_root = tmp_path / "projects"
            custom_xlsx = tmp_path / "b560_na_d14.xlsx"
            _make_workbook_with_na_d14(custom_xlsx)

            def run_v13(*argv: str) -> tuple[int, str]:
                out = StringIO()
                with patch.object(v13, "PROJECTS", projects_root), \
                        patch.object(sys, "argv", ["v13", *argv]), \
                        redirect_stdout(out):
                    rc = v13.main()
                return rc, out.getvalue()

            self.assertEqual(run_v13("new", "na_test", "--from", str(custom_xlsx), "--need", "纯上6级")[0], 0)

            # 1. read 输出清晰非阻塞提醒，且不改变 read_spec 输出结构与输入记录 SHA-256 口径
            rc_r, out_r = run_v13("read", "na_test")
            self.assertEqual(rc_r, 0, out_r)
            self.assertIn("控制与验证!D13「停车、能耗与附加验收要求」", out_r)
            self.assertIn("仅考虑机械驱动，不考虑电池电气能耗", out_r)
            self.assertIn("不适用", out_r)

            proj = projects_root / "na_test"
            rec = cli.resolve_record_dir(proj, None)
            design_bytes = (rec / "设计输入.json").read_bytes()
            xlsx_bytes = (rec / "规格填写.xlsx").read_bytes()
            self.assertEqual(sha256(sha256(xlsx_bytes).digest() + design_bytes).hexdigest(), rec.name)
            parsed_design = json.loads(design_bytes)
            d13 = next(f for f in parsed_design["三页规格"] if f["sheet"] == "控制与验证" and f["field"] == "停车、能耗与附加验收要求")
            self.assertEqual(set(d13.keys()), {"sheet", "field", "unit", "requirement", "value", "state", "option", "source", "usage", "filled"})
            self.assertEqual(d13["state"], "不适用")
            self.assertEqual(d13["value"], "仅考虑机械驱动，不考虑电池电气能耗")

            # 2. preview 提醒恰好出现一次（不重复），且待发请求在 D13 行注入 不适用口径
            rc_p, out_p = run_v13("preview", "na_test")
            self.assertEqual(rc_p, 0, out_p)
            self.assertEqual(out_p.count("控制与验证!D13「停车、能耗与附加验收要求」"), 1)
            prev_dir, req_sha = cli.resolve_preview_id(rec, None)
            req_obj = json.loads((prev_dir / req_mod.REQUEST_FILE).read_bytes())
            user_rows = json.loads(req_obj["messages"][1]["content"])["规格填写.xlsx"]
            d13_req = next(r for r in user_rows if r["填写页"] == "控制与验证" and r["行"] == 13)
            self.assertIn("不适用口径", d13_req)
            self.assertIn("候选值须填 null", d13_req["不适用口径"])

            # 3. 历史待发请求（include_na_hint=False）仍能通过 bound_request 验真
            design_snap, fields_snap = req_mod.read_snapshot(rec, v13.TEMPLATE, v13.FORM)
            legacy_payload = req_mod.json_bytes(
                req_mod.build_request(design_snap, fields_snap, model=req_obj["model"], stream=True, include_na_hint=False)
            )
            legacy_sha = sha256(legacy_payload).hexdigest()
            req_mod.save_files(rec, "预览", {req_mod.REQUEST_FILE: legacy_payload}, legacy_sha)
            _, bound_bytes, _ = runtime.bound_request(rec, legacy_sha, v13.TEMPLATE, v13.FORM)
            self.assertEqual(bound_bytes, legacy_payload)

    def test_contract_na_normalization_safe_cases_and_strict_rejections(self):
        # 1. B560 原场景：G=不适用，D="仅考虑机械驱动，不考虑电池电气能耗"，模型抄入 "不适用" / D原话 / "N/A" -> 归一化为 null
        for cand_val, basis_in, expect_basis_append in (
            ("不适用", "保留原意：仅考虑机械驱动，不考虑电池电气能耗。", False),
            ("仅考虑机械驱动，不考虑电池电气能耗", "本工况不建电耗模型。", True),
            ("N/A", "无电耗要求。", False),
            ("仅考虑机械驱动，不建电耗模型", "无", True),
        ):
            with self.subTest(cand_val=cand_val):
                cand, entries = _reply()
                entries.append(_entry(14, "能耗、供电与热限制", "仅考虑机械驱动，不考虑电池电气能耗", "不适用"))
                cand["字段清单"].append(
                    _field(entries[-1], cand_val, "文字", "不适用", basis_in, "排除能耗模型")
                )
                res = contract.assess_design(cand, entries)
                self.assertEqual(res["状态"], "可供审阅", res)
                self.assertEqual(res["缺项"], [])
                self.assertIn("自动归一化", res)
                self.assertEqual(len(res["自动归一化"]), 1)
                self.assertEqual(res["自动归一化"][0]["原候选值"], cand_val)
                self.assertIsNone(cand["字段清单"][-1]["候选值"])
                if expect_basis_append:
                    self.assertIn(cand_val, cand["字段清单"][-1]["依据与假设"])

        # 2. 严格拒绝真实物理数值、布尔、容器或含数字的矛盾限制，绝不胡乱吞掉
        for bad_val in (48, 12.5, True, ["48V"], {"limit": 500}, "最大功率不超过 500 W", "48 V 锂电"):
            with self.subTest(bad_val=bad_val):
                cand, entries = _reply()
                entries.append(_entry(14, "能耗、供电与热限制", "仅考虑机械驱动，不考虑电池电气能耗", "不适用"))
                cand["字段清单"].append(
                    _field(entries[-1], bad_val, "文字", "不适用", "说明", "用途")
                )
                res = contract.assess_design(cand, entries)
                self.assertEqual(res["状态"], "设计待澄清", f"不应归一化危险值 {bad_val!r}")
                self.assertTrue(any("候选值须为 null（不适用）" in m for m in res["缺项"]), res["缺项"])
                self.assertNotIn("自动归一化", res)

        # 2b. 原表 D 列含数字说明时：精确照抄原文可归一化，但仅截取其中的数字片段（如 "24V"）须严格拦截
        cand_exact, entries_exact = _reply()
        entries_exact.append(_entry(14, "能耗、供电与热限制", "纯上楼不考虑，详见24V说明", "不适用"))
        cand_exact["字段清单"].append(_field(entries_exact[-1], "纯上楼不考虑，详见24V说明", "文字", "不适用", "说明", "用途"))
        res_exact = contract.assess_design(cand_exact, entries_exact)
        self.assertEqual(res_exact["状态"], "可供审阅", res_exact)
        self.assertIsNone(cand_exact["字段清单"][-1]["候选值"])

        cand_frag, entries_frag = _reply()
        entries_frag.append(_entry(14, "能耗、供电与热限制", "纯上楼不考虑，详见24V说明", "不适用"))
        cand_frag["字段清单"].append(_field(entries_frag[-1], "24V", "文字", "不适用", "说明", "用途"))
        res_frag = contract.assess_design(cand_frag, entries_frag)
        self.assertEqual(res_frag["状态"], "设计待澄清", res_frag)
        self.assertTrue(any("候选值须为 null（不适用）" in m for m in res_frag["缺项"]))

        # 3. 非不适用（待核 / 未指定）仍严格拒绝任何非 null 候选值
        cand_pending, entries_pending = _reply()
        cand_pending["字段清单"][1]["候选值"] = "不适用"
        res_p = contract.assess_design(cand_pending, entries_pending)
        self.assertEqual(res_p["状态"], "设计待澄清")
        self.assertTrue(any("候选值须为 null（待核）" in m for m in res_p["缺项"]))

        # 4. normalize_na=False 保持历史严格行为（支持历史 B560 记录无损回放）
        cand_hist, entries_hist = _reply()
        entries_hist.append(_entry(14, "能耗、供电与热限制", "仅考虑机械驱动，不考虑电池电气能耗", "不适用"))
        cand_hist["字段清单"].append(_field(entries_hist[-1], "不适用", "文字", "不适用", "说明", "用途"))
        res_hist = contract.assess_design(cand_hist, entries_hist, normalize_na=False)
        self.assertEqual(res_hist["状态"], "设计待澄清")
        self.assertEqual(cand_hist["字段清单"][-1]["候选值"], "不适用")

    def test_end_to_end_na_normalized_design_passes_review_brief_and_shows_audit_note(self):
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            projects_root = tmp_path / "projects"
            custom_xlsx = tmp_path / "na_e2e.xlsx"
            _make_workbook_with_na_d14(custom_xlsx)

            def run_v13(*argv: str) -> tuple[int, str]:
                out = StringIO()
                with patch.object(v13, "PROJECTS", projects_root), \
                        patch.object(sys, "argv", ["v13", *argv]), \
                        redirect_stdout(out):
                    rc = v13.main()
                return rc, out.getvalue()

            self.assertEqual(run_v13("new", "na_e2e", "--from", str(custom_xlsx), "--need", "纯上6级")[0], 0)
            self.assertEqual(run_v13("preview", "na_e2e")[0], 0)
            proj = projects_root / "na_e2e"
            rec = cli.resolve_record_dir(proj, None)
            _, req_sha = cli.resolve_preview_id(rec, None)
            _, _, entries = runtime.bound_request(rec, req_sha, v13.TEMPLATE, v13.FORM)

            cand, _ = _reply()
            cand["字段清单"] = [
                _field(
                    row,
                    "不适用" if (row["填写页"] == "控制与验证" and row["行"] == 13) else None,
                    "文字" if (row["填写页"] == "控制与验证" and row["行"] == 13) else row["模板单位或口径"],
                    "不适用" if (row["填写页"] == "控制与验证" and row["行"] == 13) else "未指定",
                    "仅考虑机械驱动" if (row["填写页"] == "控制与验证" and row["行"] == 13) else None,
                    row["J 用途"],
                )
                for row in entries
            ]
            fx = tmp_path / "na_reply.json"
            fx.write_bytes(req_mod.json_bytes({
                "id": "na-e2e-1",
                "choices": [{"finish_reason": "stop", "message": {
                    "role": "assistant", "content": json.dumps(cand, ensure_ascii=False),
                }}],
            }))

            rc_des, out_des = run_v13("design", "na_e2e", "--fixture", str(fx))
            self.assertEqual(rc_des, 0, out_des)
            self.assertIn("设计状态：可供审阅", out_des)
            self.assertIn("自动归一化提醒", out_des)
            self.assertIn(f'{cli.cli_cmd()} review "na_e2e" --brief', out_des)

            rc_rev, out_rev = run_v13("review", "na_e2e", "--brief")
            self.assertEqual(rc_rev, 0, out_rev)
            self.assertIn("自动归一化提醒", out_rev)
            self.assertIn("控制与验证!D13「停车、能耗与附加验收要求」", out_rev)


class TestUx5And6ClarificationMenuAndInspectCard(unittest.TestCase):
    """⑤⑥ 设计待澄清人话汇报与交互菜单、inspect-design --summary 升级卡片与 review --brief 推荐。"""

    def _build_project_with_draft(self, tmp_path: Path, name: str, draft: dict) -> tuple[Path, Path, list, Path]:
        projects_root = tmp_path / "projects"
        with patch.object(v13, "PROJECTS", projects_root), \
                patch.object(sys, "argv", ["v13", "new", name, "--need", "纯上6级"]), \
                redirect_stdout(StringIO()):
            self.assertEqual(v13.main(), 0)
        with patch.object(v13, "PROJECTS", projects_root), \
                patch.object(sys, "argv", ["v13", "preview", name]), \
                redirect_stdout(StringIO()):
            self.assertEqual(v13.main(), 0)
        proj = projects_root / name
        rec = cli.resolve_record_dir(proj, None)
        prev_dir, req_sha = cli.resolve_preview_id(rec, None)
        _, _, entries = runtime.bound_request(rec, req_sha, v13.TEMPLATE, v13.FORM)
        if "字段清单" in draft and draft["字段清单"] == "__AUTO__":
            draft["字段清单"] = [
                _field(row, None, row["模板单位或口径"], "未指定", None, row["J 用途"]) for row in entries
            ]
        fx = tmp_path / f"{name}.json"
        fx.write_bytes(req_mod.json_bytes({
            "id": f"fx-{name}",
            "choices": [{"finish_reason": "stop", "message": {
                "role": "assistant", "content": json.dumps(draft, ensure_ascii=False),
            }}],
        }))
        return projects_root, prev_dir, entries, fx

    def test_clarification_honest_passed_summary_human_reason_and_interactive_menu(self):
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cand, _ = _reply()
            cand["字段清单"] = "__AUTO__"
            cand["入模数值参数"] = _sample_multibody_params()
            projects_root, prev_dir, entries, fx = self._build_project_with_draft(tmp_path, "ux5_proj", cand)

            # 制造 1 条真实物理字段缺项（非不适用安全文本）：将某行标为 待核 却填数值 0.5
            raw_obj = json.loads(fx.read_bytes())
            parsed_cand = json.loads(raw_obj["choices"][0]["message"]["content"])
            parsed_cand["字段清单"][0]["来源类别"] = "待核"
            parsed_cand["字段清单"][0]["候选值"] = 0.5
            parsed_cand["字段清单"][0]["待核影响"] = "影响任务判定"
            raw_obj["choices"][0]["message"]["content"] = json.dumps(parsed_cand, ensure_ascii=False)
            raw_bytes = req_mod.json_bytes(raw_obj)

            # 1. 非 TTY 模式绝不调用 input，汇报已通过物理检查 + 人话原因 + 可复制命令
            out_non_tty = StringIO()
            with patch("builtins.input", side_effect=AssertionError("非 TTY 绝不得阻塞 input")), \
                    redirect_stdout(out_non_tty):
                rc = runtime.save_completion(prev_dir, raw_bytes, entries, fixture=True)
            self.assertEqual(rc, 2)
            txt = out_non_tty.getvalue()
            self.assertIn("[已通过的物理与拓扑检查]", txt)
            self.assertIn("轮组拓扑与初态几何校验（3 组轮组", txt)
            self.assertIn("活动机构连杆与无环路拓扑校验（2 组机构", txt)
            self.assertIn("质量与俯仰惯量闭合校验", txt)
            self.assertIn("地形几何设置校验（纯上 6 级）", txt)
            self.assertIn("[待修正 / 待澄清原因（共 1 条）]", txt)
            self.assertIn("候选值必须留空（null）", txt)
            self.assertIn("修正建议：", txt)
            cmd = cli.cli_cmd()
            self.assertIn(f'{cmd} inspect-design "ux5_proj" --summary', txt)
            self.assertIn(f'{cmd} correct-design "ux5_proj" --issue "按缺项修正" --live', txt)
            self.assertIn(f'{cmd} correct-design "ux5_proj" --feedback', txt)

            # 2. 真实交互终端菜单：分 3 次独立调用验证（选 2 / 3 输出命令后自动退出，选 1 保留在菜单中）
            # 2a. 选 1（原地卡片）留在菜单 -> 选 2（缺项修正命令）后自动退出
            out_tty_12 = StringIO()
            with patch("builtins.input", side_effect=["1", "2"]) as mock_in_12, redirect_stdout(out_tty_12):
                rc_tty_12 = runtime.save_completion(prev_dir, raw_bytes, entries, fixture=True, interactive=True)
            self.assertEqual(rc_tty_12, 2)
            self.assertEqual(mock_in_12.call_count, 2)
            tty_txt_12 = out_tty_12.getvalue()
            self.assertIn("交互式下一步选择（以下选项均不自动触发付费 API）", tty_txt_12)
            self.assertIn("拓扑结构：", tty_txt_12)
            self.assertIn("!!! 待澄清与缺项", tty_txt_12)
            self.assertIn(f'{cmd} correct-design "ux5_proj" --issue "按缺项修正" --live', tty_txt_12)
            self.assertIn("已返回 PowerShell 终端", tty_txt_12)

            # 2b. 选 3（自定义意见含双引号转义）输出命令后自动退出
            out_tty_3 = StringIO()
            with patch("builtins.input", side_effect=["3", '请把"鼻轮"限位调宽']) as mock_in_3, redirect_stdout(out_tty_3):
                rc_tty_3 = runtime.save_completion(prev_dir, raw_bytes, entries, fixture=True, interactive=True)
            self.assertEqual(rc_tty_3, 2)
            self.assertEqual(mock_in_3.call_count, 2)
            tty_txt_3 = out_tty_3.getvalue()
            self.assertIn(f'{cmd} correct-design "ux5_proj" --feedback "请把`"鼻轮`"限位调宽" --live', tty_txt_3)
            self.assertIn("已返回 PowerShell 终端", tty_txt_3)

            # 2c. 无效输入提示后留空回车退出
            out_tty_invalid = StringIO()
            with patch("builtins.input", side_effect=["9", ""]) as mock_in_inv, redirect_stdout(out_tty_invalid):
                rc_tty_inv = runtime.save_completion(prev_dir, raw_bytes, entries, fixture=True, interactive=True)
            self.assertEqual(rc_tty_inv, 2)
            self.assertEqual(mock_in_inv.call_count, 2)
            self.assertIn("输入无效：请输入 1、2、3 或 0", out_tty_invalid.getvalue())

            # 3. 验证 --feedback 与 --live 在 v13 correct-design CLI 中实际可解析执行
            with patch.object(v13, "PROJECTS", projects_root), \
                    patch("design_followup.repair_design", return_value=0) as mocked_repair, \
                    patch.object(sys, "argv", ["v13", "correct-design", "ux5_proj", "--feedback", "改宽限位", "--live"]), \
                    redirect_stdout(StringIO()):
                rc_fb = v13.main()
            self.assertEqual(rc_fb, 0)
            self.assertEqual(mocked_repair.call_args[0][5], "改宽限位")

    def test_passed_checks_never_fabricate_when_model_params_absent(self):
        cand, entries = _reply()
        cand["需澄清事项"] = [{"事项": "缺少质量", "影响": "无法建模"}]
        # 注意 cand 中没有 入模数值参数
        passed = contract.summarize_passed_checks(cand, entries, ["需澄清事项[1]待澄清：缺少质量"])
        joined = "\n".join(passed)
        self.assertIn("六组整车设计结构与连接拓扑", joined)
        self.assertNotIn("轮组拓扑与初态几何", joined)
        self.assertNotIn("质量与俯仰惯量闭合", joined)
        self.assertNotIn("地形几何设置", joined)

    def test_inspect_design_summary_card_supports_clarify_params_only_and_ready_states(self):
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # Case A: 设计待澄清（含完整多体入模数值参数与冗余旧平面键）
            cand_mb, _ = _reply()
            cand_mb["字段清单"] = "__AUTO__"
            cand_mb["入模数值参数"] = _sample_multibody_params()
            cand_mb["需澄清事项"] = [{"事项": "请确认鼻轮额定扭矩口径", "影响": "影响鼻轮助推能力"}]
            projects_root, _, _, fx_mb = self._build_project_with_draft(tmp_path, "card_mb", cand_mb)

            def run_v13(*argv: str) -> tuple[int, str, str]:
                out, err = StringIO(), StringIO()
                with patch.object(v13, "PROJECTS", projects_root), \
                        patch.object(sys, "argv", ["v13", *argv]), \
                        redirect_stdout(out), redirect_stderr(err):
                    rc = v13.main()
                return rc, out.getvalue(), err.getvalue()

            self.assertEqual(run_v13("design", "card_mb", "--fixture", str(fx_mb))[0], 2)
            rc_s, out_s, err_s = run_v13("inspect-design", "card_mb", "--summary")
            self.assertEqual(rc_s, 0, err_s)
            self.assertIn("[版本与任务]", out_s)
            self.assertIn("!!! 待澄清与缺项", out_s)
            self.assertIn("请确认鼻轮额定扭矩口径", out_s)
            self.assertIn("[入模数值参数与拓扑摘要]", out_s)
            self.assertIn("拓扑结构：", out_s)
            self.assertIn("质量拆分：", out_s)
            self.assertIn("轮组清单（3 组）：", out_s)
            self.assertIn("机构清单（2 组）：", out_s)
            self.assertIn("地形摘要：", out_s)
            self.assertIn("已由上方结构化「轮组」为准", out_s)
            self.assertIn("[驱动与工作方式摘要]", out_s)

            # Case B: 只有参数（缺整车设计与入模参数）不崩溃
            cand_po = {"任务摘要": "仅参数草案", "字段清单": "__AUTO__"}
            _, _, _, fx_po = self._build_project_with_draft(tmp_path, "card_po", cand_po)
            self.assertEqual(run_v13("design", "card_po", "--fixture", str(fx_po))[0], 2)
            rc_po, out_po, err_po = run_v13("inspect-design", "card_po", "--summary")
            self.assertEqual(rc_po, 0, err_po)
            self.assertIn("只有参数", out_po)
            self.assertIn("无完整整车设计草案", out_po)

            # Case C: 可供审阅状态下 inspect-design --summary 正常输出卡片且不创建待澄清审阅目录
            cand_ok, _ = _reply()
            cand_ok["字段清单"] = "__AUTO__"
            cand_ok["入模数值参数"] = _sample_multibody_params()
            _, _, _, fx_ok = self._build_project_with_draft(tmp_path, "card_ok", cand_ok)
            self.assertEqual(run_v13("design", "card_ok", "--fixture", str(fx_ok))[0], 0)
            rc_ok, out_ok, err_ok = run_v13("inspect-design", "card_ok", "--summary")
            self.assertEqual(rc_ok, 0, err_ok)
            self.assertIn("可供审阅", out_ok)
            self.assertIn("拓扑结构：", out_ok)
            self.assertIn(f'{cli.cli_cmd()} review "card_ok" --brief', out_ok)
            self.assertFalse((projects_root / "card_ok" / "待澄清审阅").exists())

            # 但不带 --summary 的 inspect-design 在 可供审阅 上仍保持原严格报错
            rc_strict, _, err_strict = run_v13("inspect-design", "card_ok")
            self.assertEqual(rc_strict, 1)
            self.assertIn("没有待澄清", err_strict)

            # Case D: 残缺/异常入模数值参数不崩溃
            broken_card = review.render_design_summary_card(
                "broken_proj",
                {"任务摘要": "残缺草案", "入模数值参数": {"轮组": "not-a-list", "地形": {"类型": "未知"}}},
                {"状态": "设计待澄清", "缺项": ["入模数值参数.轮组须为数组"]},
            )
            self.assertIn("残缺草案", broken_card)
            self.assertIn("!!! 待澄清与缺项", broken_card)


class TestUx7ReopenBriefDefaultAndJsonFlag(unittest.TestCase):
    """⑦ reopen 默认输出人类可读精简摘要，--brief / --json 均正常且保持只读验真。"""

    def _setup_cli_multibody_project(self, tmp_path: Path, name: str = "reopen_ux7"):
        root_patch = patch.object(tools, "ROOT", tmp_path)
        root_patch.start()
        self.addCleanup(root_patch.stop)
        proj_patch = patch.object(v13, "PROJECTS", tmp_path / "projects")
        proj_patch.start()
        self.addCleanup(proj_patch.stop)

        wheels = [
            {"id": "rear", "name": "后主轮", "mount": "chassis", "driven": True, "dx": -0.25, "radius": 0.12, "torque_limit": 35.0},
            {"id": "front", "name": "前主轮", "mount": "chassis", "driven": True, "dx": 0.18, "radius": 0.12, "torque_limit": 35.0},
            {"id": "nose", "name": "伸缩鼻轮", "mount": "noseSlider", "driven": True, "dx": 0.0, "world_dx": 0.40, "radius": 0.07, "torque_limit": 12.0},
        ]
        mechs = [
            {"id": "noseSlider", "name": "鼻轮伸缩杆", "type": "直线伸缩", "mount": "chassis",
             "control_mode": "位置伺服", "dx": 0.40, "sMin": 0.0, "sMax": 0.12, "maxForce": 300.0, "maxSpeed": 0.15},
        ]
        manifest, rows = build_multibody_fixture(
            terrain_type="纯上", faces=[1.0, 1.32], levels=[0.0, 0.10, 0.20],
            wheels=wheels, mechanisms=mechs, stop_time_s=10.0, dt=0.1, x_start=0.2, x_end=2.2,
        )
        project = tmp_path / "projects" / name
        sources = project / "双源码" / "装配-mb"
        sources.mkdir(parents=True)
        design = "c" * 64
        full_manifest = dict(manifest) | {"design_sha256": design, "model_name": "ReopenUx7Vehicle"}
        for key, ext in (("modelica", "mo"), ("sysml", "sysml")):
            body = f"// {key}".encode("utf-8")
            (sources / f"model.{ext}").write_bytes(body)
            full_manifest[f"{key}_sha256"] = sha256(body).hexdigest()

        def save(path: Path, payload: dict) -> str:
            path.parent.mkdir(parents=True, exist_ok=True)
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            path.write_bytes(raw)
            return sha256(raw).hexdigest()

        m_sha = save(sources / "manifest.json", full_manifest)
        map_sha = save(
            project / "生成条件" / design / "映射要求.json",
            {"parameters": full_manifest["parameters"], "mapping_schema": "confirmed_multibody_v1"},
        )
        source_key = sha256((m_sha + map_sha).encode("ascii")).hexdigest()
        save(
            project / "设计审阅" / f"确认-{design}" / "确认回执.json",
            {"设计SHA256": design, "项目": project.name, "输入记录": "1" * 64, "请求SHA256": "2" * 64, "原始回复SHA256": "3" * 64},
        )
        build_root = tools.build_root(project)
        csv_path = build_root / "simulate-01" / "run-01_res.csv"
        csv_path.parent.mkdir(parents=True)
        with csv_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(tools.result_names(full_manifest)))
            writer.writeheader()
            writer.writerows(rows)
        csv_sha = tools.digest_file(csv_path)

        for op, dep in (("parse", None), ("compile", 1), ("simulate", 1)):
            ev_dir = build_root / f"{op}-01"
            with tools.ledger(project, create=True) as conn:
                tools.claim(conn, op, 1, source_key, dict.fromkeys(tools.OPERATIONS.values(), 1), "e" * 64, dep)
            rec = {
                "operation": op, "status": "PASS", "attempt": 1, "dependency_attempt": dep,
                "evidence_dir": str(ev_dir), "source_binding_sha256": source_key,
                "authority_sha256": "e" * 64, "transport": "MCP_STDIO", "design_sha256": design,
                "manifest_sha256": m_sha, "mapping_sha256": map_sha,
            }
            if op == "compile":
                rec.update(
                    compiled_parameter_readback={"status": "PASS"},
                    compiled_settings_readback={"status": "PASS"},
                    compiled_terrain_readback={"status": "PASS"},
                )
            if op == "simulate":
                flag = f"-maxStepSize={full_manifest['max_step_s']:.16g}"
                rec.update(
                    csv_path=str(csv_path), csv_sha256=csv_sha, solver="dassl",
                    runtime_settings_pid=88, max_step_runtime_argument=flag,
                    process={"launched": True, "pid": 88, "command": ["mock", "-s=dassl", flag]},
                )
            save(ev_dir / "tool-result.json", rec)
            tools.finish(project, op, 1, rec)

        rb_path = csv_path.parent / "readback-ux7.json"
        save(rb_path, {
            "status": "PASS", "operation": "readback", "transport": "MCP_STDIO",
            "source_binding_sha256": source_key, "evidence_path": str(rb_path),
            "simulation_attempt": 1, "simulation_status": "PASS",
            "csv_path": str(csv_path), "csv_sha256": csv_sha,
            "finished_utc": "fixture", "output_grid": {"observed_points": full_manifest["intervals"] + 1},
        })
        return project, build_root, csv_path

    def test_reopen_default_brief_explicit_brief_json_and_mutual_exclusion(self):
        with TemporaryDirectory(dir=ROOT, prefix="tux7_") as tmp:
            tmp_path = Path(tmp)
            project, build_root, csv_path = self._setup_cli_multibody_project(tmp_path)

            def run_cli(*argv: str) -> tuple[int, str, str]:
                out, err = StringIO(), StringIO()
                with patch.object(sys, "argv", ["v13", *argv]), redirect_stdout(out), redirect_stderr(err):
                    rc = v13.main()
                return rc, out.getvalue(), err.getvalue()

            rc_j, out_j, err_j = run_cli("judge", project.name)
            self.assertEqual(rc_j, 0, err_j)
            before = {p: tools.digest_file(p) for p in tmp_path.rglob("*") if p.is_file()}

            # 1. 默认 reopen 输出人类可读精简摘要（绝非裸 JSON）
            rc_def, out_def, err_def = run_cli("reopen", project.name)
            self.assertEqual(rc_def, 0, err_def)
            self.assertIn("V13 项目复开与证据链验真摘要", out_def)
            self.assertIn("[项目与运行状态]", out_def)
            self.assertIn("[关键哈希与证据链]", out_def)
            self.assertIn("[仿真与判读核心指标]", out_def)
            self.assertIn("tool_ledger_unchanged: true", out_def)
            self.assertIn("parse: 1 / compile: 1 / simulate: 1", out_def)
            self.assertIn("--json", out_def)
            with self.assertRaises(json.JSONDecodeError):
                json.loads(out_def)

            # 2. --brief 与默认输出一致
            rc_br, out_br, err_br = run_cli("reopen", project.name, "--brief")
            self.assertEqual(rc_br, 0, err_br)
            self.assertEqual(out_br, out_def)

            # 3. --json 输出完整合法 JSON，且精简摘要明显短于完整 JSON
            rc_js, out_js, err_js = run_cli("reopen", project.name, "--json")
            self.assertEqual(rc_js, 0, err_js)
            parsed = json.loads(out_js)
            self.assertTrue(parsed["tool_ledger_unchanged"])
            self.assertEqual(parsed["binding"]["project"], project.name)
            self.assertEqual(parsed["tool_attempt_counts"], {"parse": 1, "compile": 1, "simulate": 1})
            self.assertLess(len(out_def), len(out_js))

            # 4. 只读零改动
            after = {p: tools.digest_file(p) for p in tmp_path.rglob("*") if p.is_file()}
            self.assertEqual(before, after)

            # 5. --brief 与 --json 互斥
            with self.assertRaises(SystemExit) as cm:
                run_cli("reopen", project.name, "--brief", "--json")
            self.assertNotEqual(cm.exception.code, 0)

            # 6. 篡改 CSV 在默认 brief 模式下仍严格报错拦截
            with csv_path.open("ab") as handle:
                handle.write(b"\n")
            rc_tamper, _, err_tamper = run_cli("reopen", project.name)
            self.assertEqual(rc_tamper, 1)
            self.assertIn("复算不同", err_tamper)


if __name__ == "__main__":
    unittest.main()
