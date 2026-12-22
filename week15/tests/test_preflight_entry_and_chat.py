"""Offline regression tests for V14 pre-flight fixes (v14.ps1, CLI help forwarding, v14_chat, pipeline labels, studio.js).

Zero DeepSeek API calls, zero network, zero writes to existing projects under ``week15/projects/``.
"""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

WEEK15_DIR = Path(__file__).resolve().parent.parent
if str(WEEK15_DIR) not in sys.path:
    sys.path.insert(0, str(WEEK15_DIR))

import v14  # noqa: E402
import v14_chat  # noqa: E402
from v14_core.v14_pipeline import (  # noqa: E402
    PipelineAction,
    ProjectPipelineState,
    _build_menu_actions,
    format_project_status_text,
)

GOLDEN_OUT = WEEK15_DIR / "outputs" / "m1-golden"


class TestPreflightEntryAndChat(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "PowerShell v14.ps1 wrapper test is Windows-only")
    def test_v14_ps1_utf8_under_gbk_and_arg_forwarding(self) -> None:
        ps_script = (
            "$orig = [Console]::OutputEncoding\n"
            "[Console]::OutputEncoding = [System.Text.Encoding]::GetEncoding(936)\n"
            "$helpOut = (& '.\\v14.ps1' --help | Out-String)\n"
            "$rcHelp = $LASTEXITCODE\n"
            "$afterCp = [Console]::OutputEncoding.CodePage\n"
            "[Console]::OutputEncoding = $orig\n"
            "$chatHelp = (& '.\\v14.ps1' chat --help | Out-String)\n"
            "$rcChat = $LASTEXITCODE\n"
            "$diagHelp = (& '.\\v14.ps1' diagram --help | Out-String)\n"
            "$rcDiag = $LASTEXITCODE\n"
            "$dashA = (& '.\\v14.ps1' -a 2>&1 | Out-String)\n"
            "$rcDashA = $LASTEXITCODE\n"
            "$spOut = (& '.\\v14.ps1' status '测试 空格 中文项目' | Out-String)\n"
            "$rcSp = $LASTEXITCODE\n"
            "Write-Output \"RC_HELP=$rcHelp AFTER_CP=$afterCp RC_CHAT=$rcChat RC_DIAG=$rcDiag RC_DASHA=$rcDashA RC_SP=$rcSp\"\n"
            "Write-Output \"HAS_ZH_HELP=$($helpOut.Contains('唯一正本建模'))\"\n"
            "Write-Output \"HAS_CHAT_REAL_HELP=$($chatHelp.Contains('可选初始项目名或目录路径'))\"\n"
            "Write-Output \"HAS_DIAG_REAL_HELP=$($diagHelp.Contains('build-from-design'))\"\n"
            "Write-Output \"NO_PS_PARAM_ERR=$(-not $dashA.Contains('ParameterBindingException'))\"\n"
            "Write-Output \"HAS_SPACE_PROJ=$($spOut.Contains('测试 空格 中文项目'))\"\n"
        )
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
            cwd=str(WEEK15_DIR),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
        )
        out = proc.stdout.decode("utf-8", errors="replace")
        err = proc.stderr.decode("utf-8", errors="replace")
        self.assertEqual(proc.returncode, 0, f"STDERR={err}\nSTDOUT={out}")
        self.assertIn("RC_HELP=0", out)
        self.assertIn("AFTER_CP=936", out)
        self.assertIn("RC_CHAT=0", out)
        self.assertIn("RC_DIAG=0", out)
        self.assertIn("RC_DASHA=2", out)
        self.assertIn("RC_SP=1", out)
        self.assertIn("HAS_ZH_HELP=True", out)
        self.assertIn("HAS_CHAT_REAL_HELP=True", out)
        self.assertIn("HAS_DIAG_REAL_HELP=True", out)
        self.assertIn("NO_PS_PARAM_ERR=True", out)
        self.assertIn("HAS_SPACE_PROJ=True", out)

    def test_chat_split_tokens_preserves_windows_paths_and_quotes(self) -> None:
        toks1 = v14_chat._split_chat_tokens(r"use D:\mbse\week15\projects\四轮极简_S2A实机验收")
        self.assertEqual(toks1, ["use", r"D:\mbse\week15\projects\四轮极简_S2A实机验收"])

        toks2 = v14_chat._split_chat_tokens(r'use "D:\mbse\week15\projects\带 空格 项目"')
        self.assertEqual(toks2, ["use", r"D:\mbse\week15\projects\带 空格 项目"])

        toks3 = v14_chat._split_chat_tokens("follow-up --topic 高度差 --step 2")
        self.assertEqual(toks3, ["follow-up", "--topic", "高度差", "--step", "2"])

    def test_chat_shell_handles_windows_use_unavailable_actions_and_busy_port_gracefully(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v14_preflight_chat_") as td:
            pdir = Path(td) / "仅SysML项目"
            pdir.mkdir()
            shutil.copy2(GOLDEN_OUT / "four_wheel" / "model.sysml", pdir / "model.sysml")
            shutil.copy2(GOLDEN_OUT / "four_wheel" / "spec_audit.json", pdir / "spec_audit.json")

            shell = v14_chat.V14ChatShell(None, projects_root=Path(td))
            try:
                # Windows backslash path switch must succeed
                keep, out_use = shell.handle_command(f"use {pdir}")
                self.assertTrue(keep)
                self.assertIn("已切换当前项目为", out_use)
                self.assertEqual(shell.project_dir, pdir.resolve())

                # Unavailable free actions (no 规格填写.xlsx / no judge.json) MUST return Chinese error, NOT crash!
                keep, out_read = shell.handle_command("read")
                self.assertTrue(keep)
                self.assertIn("操作未能执行", out_read)

                keep, out_prev = shell.handle_command("preview")
                self.assertTrue(keep)
                self.assertIn("操作未能执行", out_prev)

                keep, out_judge = shell.handle_command("judge")
                self.assertTrue(keep)
                self.assertIn("FAIL", out_judge)

                # Occupied port when starting studio MUST return friendly error, NOT crash!
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as blocker:
                    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                    blocker.bind(("127.0.0.1", 0))
                    blocker.listen(1)
                    busy_port = blocker.getsockname()[1]
                    keep, out_st = shell.handle_command(f"studio {busy_port}")
                    self.assertTrue(keep)
                    self.assertIn("启动常驻本地工作台失败", out_st)
                    self.assertIn(str(busy_port), out_st)
                    self.assertIsNone(shell.studio_server)
            finally:
                shell.close()

    def test_chat_main_does_not_print_duplicate_menu_on_project_pick(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v14_preflight_dup_") as td:
            pdir = Path(td) / "空项目A"
            pdir.mkdir()
            inputs = iter(["1", "q"])
            buf = StringIO()
            with patch.object(v14_chat, "PROJECTS", Path(td)), patch("builtins.input", side_effect=lambda _p="": next(inputs)):
                with redirect_stdout(buf):
                    rc = v14_chat.main([])
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            # Initial project-list menu (1) + post-pick project menu (1) = 2 total (NOT 3!)
            self.assertEqual(out.count(v14_chat._MENU_HEADER), 2, out)

    def test_pipeline_reusable_control_title_and_derived_version_status(self) -> None:
        rec = PipelineAction(key="diagnose", title="诊断", cli_command="diagnose", is_paid=False)
        actions = _build_menu_actions(
            pname="M5测试",
            cmd=r".\v14.ps1",
            recommended=rec,
            has_spec_form=False,
            has_record=False,
            has_preview=False,
            has_sysml=True,
            has_confirm=True,
            has_mo=True,
            has_judge=True,
            backend_hint="V13MultiBody",
            gen_tier={"tier": "multibody_with_mechanisms", "default_paid": False},
            dirty_rewrite=False,
            dirty_switch=False,
        )
        gen_act = next(a for a in actions if a.key == "generate")
        self.assertFalse(gen_act.is_paid)
        self.assertIn("复用已有已过门禁控制", gen_act.title)
        self.assertNotIn("AI 写控制", gen_act.title)

        state = ProjectPipelineState(
            project_name="四轮派生测试",
            project_dir=str(WEEK15_DIR / "projects" / "四轮派生测试"),
            exists=True,
            stage="verified_pass",
            stage_label="仿真验证通过（v2 · PASS · 完成）",
            has_spec_form=True,
            has_record=True,
            has_preview=True,
            has_sysml=True,
            has_audit=True,
            has_confirm_receipt=True,
            confirm_matches_sysml=False,
            has_modelica=True,
            has_judge=True,
            judge_matches_modelica=True,
            active_version="v2",
            dirty_unsynced=False,
        )
        txt = format_project_status_text(state)
        self.assertIn("确认=已派生(v2)", txt)
        self.assertNotIn("确认=已变更待重审", txt)

    def test_studio_assets_zero_cdn_and_shared_budget_hint(self) -> None:
        assets_dir = WEEK15_DIR / "studio_assets"
        for fname in ("studio.html", "studio.css", "studio.js"):
            content = (assets_dir / fname).read_text(encoding="utf-8")
            self.assertNotIn("http://", content, f"{fname} contains http://")
            self.assertNotIn("https://", content, f"{fname} contains https://")
        js = (assets_dir / "studio.js").read_text(encoding="utf-8")
        self.assertIn("共享预算.json", js)
        self.assertNotIn("控制重写预算.json", js)

    def test_builder_location_tuple_parsing_and_arabic_pair_equiv(self) -> None:
        from v14_sysml.builder import _PAIR_EQUIV_TEXT_RE, _parse_xy_from_location

        cases = [
            ("轮轴中心相对整车质心(+220,0) mm，外半径119.5 mm。", (0.22, 0.0)),
            ("轮轴中心相对整车质心(−230,0) mm，外半径119.5 mm。", (-0.23, 0.0)),
            ("轮轴中心相对整车质心(+540,+70.5) mm，外半径70 mm。", (0.54, 0.0705)),
            ("车架相对质心（-33.8，-4.6）mm", (-0.0338, -0.0046)),
            ("轴位 (x, z) = (+0.22, 0.0) m", (0.22, 0.0)),
            ("轴心 (+220 mm, +70.5 mm)", (0.22, 0.0705)),
            ("相对整车质心+540/+70.5 mm", (0.54, 0.0705)),
            ("dx=+0.395 m, dz=0.0 m", (0.395, 0.0)),
            ("限位范围 (-25, 35) deg，无长度坐标", (None, None)),
        ]
        for text, expected in cases:
            got = _parse_xy_from_location(text)
            if expected[0] is None:
                self.assertEqual(got, (None, None), text)
            else:
                self.assertIsNotNone(got[0], text)
                self.assertAlmostEqual(got[0], expected[0], places=6, msg=text)
                if expected[1] is not None:
                    self.assertIsNotNone(got[1], text)
                    self.assertAlmostEqual(got[1], expected[1], places=6, msg=text)

        self.assertIsNotNone(_PAIR_EQUIV_TEXT_RE.search("前主轮组（左右各1个驱动轮，二维合并为1组）"))
        self.assertIsNotNone(_PAIR_EQUIV_TEXT_RE.search("用户给定前轴位、主轮外径及左右轮对等效。"))

    def test_builder_extracts_planar_route_and_exit_anchors_from_fields_and_criteria(self) -> None:
        from v14_sysml.builder import _extract_planar_route_anchors

        cand = {
            "字段清单": [
                {
                    "字段名": "特殊台阶说明",
                    "候选值": "上行第19、20级高77.5、65 mm，进入该级竖面的水平间距分别为220、80 mm。下行按几何镜像，顶部两级先下。",
                },
                {
                    "字段名": "起点、平台与出口",
                    "候选值": "沿 +x 前进。上行首级 x=2.00 m，上行末级 x=7.06 m，末级踏面0.28 m，随后顶部平台2.00 m。下行入口 x=9.34 m，末级竖面 x=14.40 m，出口基准 x=14.68 m。总高1.5825 m。",
                },
            ],
            "完成判据": [
                {"任务阶段": "上楼完成", "判据": "三组轮后缘均达到或超过x=7.56 m，即末级竖面7.06 m加0.50 m。"},
                {"任务阶段": "整路完成与离场", "判据": "三组轮后缘均严格大于x=15.18 m，即下行出口基准14.68 m加0.50 m。"},
            ],
        }
        enriched = _extract_planar_route_anchors(cand, {"stepCount": 20, "stepRise": 0.08, "stepRun": 0.28})
        self.assertAlmostEqual(enriched["firstRiserX"], 2.0, places=6)
        self.assertAlmostEqual(enriched["topLanding"], 2.0, places=6)
        self.assertAlmostEqual(enriched["downEntryX"], 9.34, places=6)
        self.assertAlmostEqual(enriched["lastRise19"], 0.0775, places=6)
        self.assertAlmostEqual(enriched["lastRise20"], 0.065, places=6)
        self.assertAlmostEqual(enriched["gap19"], 0.22, places=6)
        self.assertAlmostEqual(enriched["gap20"], 0.08, places=6)
        self.assertAlmostEqual(enriched["upExitX"], 7.56, places=6)
        self.assertAlmostEqual(enriched["downExitX"], 15.18, places=6)

        # Real-world AI phrasing regression (test-12-22): `x>7.56 m`, `下楼入口确认` x=9.34 m MUST NOT
        # poison downExitX, `x_w−r_g>15.18 m` MUST extract downExitX=15.18, and stale manifest downExitX=9.34
        # MUST NOT override valid design text!
        cand_ineq = {
            "字段清单": cand["字段清单"],
            "完成判据": [
                {"任务阶段": "上行逐级通过（20级，含第19、20级特例）", "判据": "前主轮对与后主轮对沿+x依次通过。"},
                {"任务阶段": "上楼完成", "判据": "三组轮后缘均超过上行末级竖面后0.50 m即x>7.56 m，且各轮底不低于平台顶面1.5825 m。"},
                {"任务阶段": "下楼入口确认", "判据": "前主轮心先沿+x越过x=9.34 m，随后后主轮心沿+x越过x=9.34 m。"},
                {"任务阶段": "整路离场完成", "判据": "同一采样时刻三组轮后缘均严格满足x_w−r_g>15.18 m。"},
            ],
        }
        stale_manifest = {"parameters": {"downEntryX": 9.34, "downExitX": 9.34}}
        enriched2 = _extract_planar_route_anchors(
            cand_ineq,
            {"stepCount": 20, "stepRise": 0.08, "stepRun": 0.28},
            manifest=stale_manifest,
        )
        self.assertAlmostEqual(enriched2["downEntryX"], 9.34, places=6)
        self.assertAlmostEqual(enriched2["upExitX"], 7.56, places=6)
        self.assertAlmostEqual(enriched2["downExitX"], 15.18, places=6)

        # Action error recovery hint check in chat (both exceptions and structured FAIL JSON!)
        err_msg = v14_chat._format_action_error_with_recovery(
            "omc-run", "omc-run", ValueError("当前轨迹判读所需映射缺少 upExitX")
        )
        self.assertIn("建议修复入口", err_msg)
        self.assertIn("build-sysml", err_msg)
        self.assertIn("studio --open", err_msg)
        self.assertIn("all", err_msg)

        fail_json_msg = v14_chat._append_recovery_if_failed(
            "generate", '{"status": "FAIL"}', "FAIL", ok_statuses=("PASS",)
        )
        self.assertIn("建议修复入口", fail_json_msg)
        pass_json_msg = v14_chat._append_recovery_if_failed(
            "generate", '{"status": "PASS"}', "PASS", ok_statuses=("PASS",)
        )
        self.assertNotIn("建议修复入口", pass_json_msg)

    def test_chat_compact_menu_all_toggle_plain_titles_and_dynamic_prompt(self) -> None:
        from v14_core import v14_project_base
        from v14_core.v14_pipeline import inspect_project_state

        four_wheel_xlsx = WEEK15_DIR / "outputs" / "新拟参数表_四轮极简留空V2" / "四轮巡检_极简留空_V2.xlsx"
        four_wheel_need = WEEK15_DIR / "outputs" / "新拟参数表_四轮极简留空V2" / "四轮巡检_极简留空_任务需求.txt"

        with tempfile.TemporaryDirectory(prefix="v14_ux_menu_") as td:
            pdir = Path(td) / "菜单体验测试"
            v14_project_base.new_project(pdir, four_wheel_xlsx, four_wheel_need.read_text(encoding="utf-8-sig"))
            shell = v14_chat.V14ChatShell(pdir, projects_root=Path(td))
            try:
                # 1. Default compact mode hides unavailable steps and folds non-stage items
                compact_menu = shell.render_menu()
                self.assertFalse(shell.show_all_menu)
                self.assertNotIn("（当前未就绪）", compact_menu)
                self.assertIn("已折叠", compact_menu)
                self.assertIn("all / a", compact_menu)
                self.assertIn("发给 AI 前本地打包与冲突体检（preview）", compact_menu)

                # Free dynamic prompt explicitly shows Enter action
                p_free = shell.render_prompt()
                self.assertIn("直接按 [回车] 执行「读取本地规格表与任务需求（read）（免费）」", p_free)

                # 2. `all` expands full menu (including unavailable steps), `a` folds back cleanly
                keep, full_menu = shell.handle_command("all")
                self.assertTrue(keep)
                self.assertTrue(shell.show_all_menu)
                self.assertIn("（当前未就绪）", full_menu)
                self.assertIn("当前已展开完整菜单", full_menu)

                keep, back_compact = shell.handle_command("a")
                self.assertTrue(keep)
                self.assertFalse(shell.show_all_menu)
                self.assertNotIn("（当前未就绪）", back_compact)

                # 3. Advance free steps (read -> preview -> authorize) to reach paid stage `needs_design`
                for _ in range(3):
                    keep, _ = shell.handle_command("")
                    self.assertTrue(keep)
                st_des = inspect_project_state(pdir)
                self.assertEqual(st_des.stage, "needs_design")
                self.assertTrue(st_des.recommended_next.is_paid)

                # Paid dynamic prompt explicitly tells user to input 1 + yes, and Enter still refuses!
                p_paid = shell.render_prompt()
                self.assertIn("输入 1 并输入 yes 确认执行「让 AI 首次整车设计并自动出图（design）（收费）」", p_paid)
                keep, refuse_msg = shell.handle_command("")
                self.assertTrue(keep)
                self.assertIn("直接回车不会自动执行", refuse_msg)

                # Out-of-range number in compact mode hints to use `all`
                keep, oob_msg = shell.handle_command("15")
                self.assertTrue(keep)
                self.assertIn("当前精简菜单范围", oob_msg)
                self.assertIn("all", oob_msg)
            finally:
                shell.close()

            # 4. Pre-confirm review stages place `studio` prominently at #2 with viewing hint
            p_rev = Path(td) / "看图置顶测试"
            p_rev.mkdir()
            shutil.copy2(GOLDEN_OUT / "four_wheel" / "model.sysml", p_rev / "model.sysml")
            shutil.copy2(GOLDEN_OUT / "four_wheel" / "spec_audit.json", p_rev / "spec_audit.json")
            shell_rev = v14_chat.V14ChatShell(p_rev, projects_root=Path(td))
            try:
                st_rev = inspect_project_state(p_rev)
                self.assertEqual(st_rev.stage, "needs_review")
                visible_rev, _ = shell_rev._visible_menu_actions(st_rev)
                self.assertEqual(visible_rev[0].key, "review")
                self.assertEqual(visible_rev[1].key, "studio")
                rev_menu = shell_rev.render_menu()
                self.assertIn("看图提示：确认前建议输入 2 或 studio --open", rev_menu)
                self.assertNotIn("（当前未就绪）", rev_menu)

                # Blocked guardrails -> `review_blocked` places `studio` at #1 and hint must say "输入 1"
                (p_rev / "review_guardrails.json").write_text(
                    json.dumps(
                        {
                            "status": "BLOCKED",
                            "blocked_for_confirm": True,
                            "sysml_sha256": st_rev.sysml_sha256,
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                blocked_menu = shell_rev.render_menu()
                self.assertIn("看图提示：确认前建议输入 1 或 studio --open", blocked_menu)

                # Mark review guardrails passed -> ready_to_confirm still keeps `studio` at #2!
                (p_rev / "review_guardrails.json").write_text(
                    json.dumps(
                        {
                            "status": "PASS",
                            "blocked_for_confirm": False,
                            "sysml_sha256": st_rev.sysml_sha256,
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                st_conf = inspect_project_state(p_rev)
                self.assertEqual(st_conf.stage, "ready_to_confirm")
                visible_conf, _ = shell_rev._visible_menu_actions(st_conf)
                self.assertEqual(visible_conf[0].key, "confirm")
                self.assertEqual(visible_conf[1].key, "studio")
            finally:
                shell_rev.close()

            # 5. In v14_chat.main(), toggling `all` must not double-print the menu header
            inputs = iter(["all", "q"])
            buf = StringIO()
            with patch("builtins.input", side_effect=lambda _p="": next(inputs)):
                with redirect_stdout(buf):
                    rc = v14_chat.main([str(p_rev)])
            self.assertEqual(rc, 0)
            self.assertEqual(buf.getvalue().count(v14_chat._MENU_HEADER), 2)

    def test_diagram_ready_notice_across_chat_cli_and_design_auto_build(self) -> None:
        from v14_core import v14_project_base
        from v14_core.design_request import prepare_preview
        from v14_core.v14_review_sync import format_diagram_ready_notice, load_project_entries
        from tests.test_s2_a_full_pipeline import _build_valid_v14_four_wheel_candidate, _make_chat_envelope

        four_wheel_xlsx = WEEK15_DIR / "outputs" / "新拟参数表_四轮极简留空V2" / "四轮巡检_极简留空_V2.xlsx"
        four_wheel_need = WEEK15_DIR / "outputs" / "新拟参数表_四轮极简留空V2" / "四轮巡检_极简留空_任务需求.txt"
        golden_design = WEEK15_DIR / "tests" / "fixtures" / "golden_designs" / "four_wheel" / "确认设计.json"

        def _assert_notice(text: str, project_name: str) -> None:
            self.assertIn("出图已完成（四视图几何检查通过）", text)
            self.assertIn("studio", text)
            self.assertIn("http://127.0.0.1:8765", text)
            self.assertIn("studio --open", text)
            self.assertIn(f'studio "{project_name}" --open', text)
            self.assertIn("preview.html", text)
            self.assertIn("diagram.drawio", text)
            self.assertIn("views/*.svg", text)

        with tempfile.TemporaryDirectory(prefix="v14_ux_diag_") as td:
            # 1. Direct formatter check
            sample = format_diagram_ready_notice(Path(td) / "示例车", rendered=True, all_views_passed=True, backend_hint="V13Planar")
            _assert_notice(sample, "示例车")

            # 2. v14.py cmd_build_sysml default output shows prominent Chinese notice (mocked fast render)
            p_cli = Path(td) / "CLI出图提示测试"
            p_cli.mkdir()
            shutil.copy2(golden_design, p_cli / "确认设计.json")
            fake_report = {"all_views_passed": True, "views": {}}
            cli_args = argparse.Namespace(
                project_dir=str(p_cli),
                design=None,
                manifest=None,
                package_name=None,
                no_render=False,
                as_json=False,
            )
            buf_cli = StringIO()
            with patch("v14_diagram.render_diagram_artifacts", return_value=fake_report):
                with redirect_stdout(buf_cli):
                    rc_cli = v14.cmd_build_sysml(cli_args)
            self.assertEqual(rc_cli, 0)
            _assert_notice(buf_cli.getvalue(), p_cli.name)

            # 3. v14_chat `build-sysml` returns prominent Chinese notice (not raw layout_report JSON!)
            shell_b = v14_chat.V14ChatShell(p_cli, projects_root=Path(td))
            try:
                with patch("v14_diagram.render_diagram_artifacts", return_value=fake_report):
                    keep, out_chat_bs = shell_b.handle_command("build-sysml")
                self.assertTrue(keep)
                _assert_notice(out_chat_bs, p_cli.name)
                self.assertNotIn('"layout_report"', out_chat_bs)
            finally:
                shell_b.close()

            # 4. v14_project_base.run_design_cli AND v14_chat `design` auto-build output show prominent Chinese notice
            p_des = Path(td) / "设计自动出图测试"
            v14_project_base.new_project(p_des, four_wheel_xlsx, four_wheel_need.read_text(encoding="utf-8-sig"))
            rec = v14_project_base.prepare_input(p_des, show_next=False, show_notices=False)
            self.assertEqual(prepare_preview(rec, v14_project_base.TEMPLATE, v14_project_base.FORM), 0)
            entries = load_project_entries(p_des)
            cand = _build_valid_v14_four_wheel_candidate(entries)
            fix_path = Path(td) / "mock_design_ok.json"
            fix_path.write_bytes(_make_chat_envelope(cand))

            des_ns = argparse.Namespace(
                name=str(p_des),
                record=None,
                request=None,
                fixture=fix_path,
                live=False,
                no_build_sysml=False,
                no_render=False,
            )
            buf_des = StringIO()
            with patch("v14_diagram.render_diagram_artifacts", return_value=fake_report):
                with redirect_stdout(buf_des):
                    rc_des = v14_project_base.run_design_cli(des_ns)
            self.assertEqual(rc_des, 0)
            _assert_notice(buf_des.getvalue(), p_des.name)

            # Verify v14_chat `_execute_action` for `design` carries through the prominent notice
            shell_d = v14_chat.V14ChatShell(p_des, projects_root=Path(td))
            try:
                with patch("v14_diagram.render_diagram_artifacts", return_value=fake_report):
                    out_chat_des = shell_d._execute_action(
                        PipelineAction(key="design", title="design", cli_command="design", is_paid=False),
                        skip_confirm=True,
                        extra_args={"fixture": str(fix_path)},
                    )
                _assert_notice(out_chat_des, p_des.name)
            finally:
                shell_d.close()

    def test_chat_studio_open_argument_parsing_and_browser_launch(self) -> None:
        self.assertEqual(v14_chat._parse_studio_chat_args([]), (8765, False))
        self.assertEqual(v14_chat._parse_studio_chat_args(["--open"]), (8765, True))
        self.assertEqual(v14_chat._parse_studio_chat_args(["-o"]), (8765, True))
        self.assertEqual(v14_chat._parse_studio_chat_args(["8766", "--open"]), (8766, True))
        self.assertEqual(v14_chat._parse_studio_chat_args(["--open", "8766"]), (8766, True))
        self.assertEqual(v14_chat._parse_studio_chat_args(["--port", "8770", "--open"]), (8770, True))
        self.assertEqual(v14_chat._parse_studio_chat_args(["--port=8771", "-o"]), (8771, True))
        self.assertEqual(v14_chat._parse_studio_chat_args(["0"]), (0, False))

        with tempfile.TemporaryDirectory(prefix="v14_ux_studio_open_") as td:
            pdir = Path(td) / "工作台弹浏览器测试"
            pdir.mkdir()
            shutil.copy2(GOLDEN_OUT / "four_wheel" / "model.sysml", pdir / "model.sysml")
            shutil.copy2(GOLDEN_OUT / "four_wheel" / "spec_audit.json", pdir / "spec_audit.json")

            shell = v14_chat.V14ChatShell(pdir, projects_root=Path(td))
            try:
                with patch("v14_chat.webbrowser.open") as mock_open:
                    keep, out = shell.handle_command("studio 0 --open")
                self.assertTrue(keep)
                assert shell.studio_server is not None
                mock_open.assert_called_once_with(shell.studio_server.url)
                self.assertIn("已尝试在系统默认浏览器打开", out)
                self.assertIn(shell.studio_server.url, out)
            finally:
                shell.close()

    def test_chat_lifecycle_progress_and_completion_banners(self) -> None:
        from v14_core import v14_project_base

        four_wheel_xlsx = WEEK15_DIR / "outputs" / "新拟参数表_四轮极简留空V2" / "四轮巡检_极简留空_V2.xlsx"
        four_wheel_need = WEEK15_DIR / "outputs" / "新拟参数表_四轮极简留空V2" / "四轮巡检_极简留空_任务需求.txt"

        with tempfile.TemporaryDirectory(prefix="v14_ux_banners_") as td:
            pdir = Path(td) / "阶段横幅测试"
            v14_project_base.new_project(pdir, four_wheel_xlsx, four_wheel_need.read_text(encoding="utf-8-sig"))

            buf = StringIO()
            shell = v14_chat.V14ChatShell(pdir, projects_root=Path(td), input_fn=lambda _p="": "")
            try:
                with redirect_stdout(buf):
                    _, out_read = shell.handle_command("")
                    _, out_prev = shell.handle_command("")
                    _, out_auth = shell.handle_command("")
                running_out = buf.getvalue()
                self.assertIn(">>> 正在执行：读取本地规格表与任务需求（read）...", running_out)
                self.assertIn(">>> 正在执行：发给 AI 前本地打包与锁定值冲突体检（preview）...", running_out)
                self.assertIn(">>> 正在执行：写入本项目共享预算授权（authorize）...", running_out)
                self.assertIn("本地读表已完成", out_read)
                self.assertIn("本地打包与冲突体检已完成", out_prev)
                self.assertIn("项目共享预算授权已完成", out_auth)
            finally:
                shell.close()

            # Confirm + generate banners on golden planar model
            p_pl = Path(td) / "平面完成横幅测试"
            p_pl.mkdir()
            shutil.copy2(GOLDEN_OUT / "asym2_planar" / "model.sysml", p_pl / "model.sysml")
            shutil.copy2(GOLDEN_OUT / "asym2_planar" / "spec_audit.json", p_pl / "spec_audit.json")
            shell2 = v14_chat.V14ChatShell(p_pl, projects_root=Path(td))
            try:
                _, out_conf = shell2.handle_command("confirm")
                self.assertIn("★ 【方案锁定确认已完成】已生成 v1 基线", out_conf)
                self.assertIn("★ 【方案锁定确认已完成】v1 基线已就绪", shell2.render_menu())

                _, out_gen = shell2.handle_command("")
                self.assertIn("★ 【仿真代码生成已完成】v1 · V13Planar", out_gen)
                self.assertIn("★ 【仿真代码已生成】v1 / model.mo 已就绪", shell2.render_menu())
            finally:
                shell2.close()

            # Terminal `verified_pass` menu & prompt clearly state ALL verification completed (no "stuck" confusion!)
            pass_state = ProjectPipelineState(
                project_name="全通演示",
                project_dir=str(p_pl),
                exists=True,
                stage="verified_pass",
                stage_label="仿真验证通过（v2 · PASS · 完成）",
                has_sysml=True,
                has_confirm_receipt=True,
                has_modelica=True,
                has_judge=True,
                judge_matches_modelica=True,
                active_version="v2",
                judge_summary={"analysis_status": "PASS", "task_conclusion": "完成", "ascent_s": 44.79, "descent_s": 66.28},
                recommended_next=PipelineAction(key="judge-overlay", title="查看仿真结论与需求达标情况（judge-overlay）", cli_command="judge-overlay", is_paid=False),
                menu_actions=[
                    PipelineAction(key="judge-overlay", title="查看仿真结论与需求达标情况（judge-overlay）", cli_command="judge-overlay", is_paid=False),
                    PipelineAction(key="studio", title="打开工作台看图与受控改数（studio）", cli_command="studio", is_paid=False),
                ],
            )
            shell3 = v14_chat.V14ChatShell(p_pl, projects_root=Path(td))
            try:
                with patch("v14_chat.inspect_project_state", return_value=pass_state):
                    m_pass = shell3.render_menu()
                    p_pass = shell3.render_prompt()
                self.assertIn("★ 【全部验证已完成】全通演示", m_pass)
                self.assertIn("44.79s", m_pass)
                self.assertIn("★ 【主流程已全部通过】当前项目已完成全部验证", p_pass)
                self.assertIn("无须继续推进", p_pass)
                self.assertIn("已全部通过", p_pass)
            finally:
                shell3.close()


if __name__ == "__main__":
    unittest.main()
