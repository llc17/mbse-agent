"""V13.4「终端对话模式（v13 chat）」全离线单元测试（0 网络 / 0 API）。"""

from __future__ import annotations

from contextlib import redirect_stdout
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT.parent), str(ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

import design_review as review
import design_runtime as runtime
from design_request import json_bytes, locate_saved, prepare_preview
from model_settings import MODEL
import v13
import v13_chat as chat
from week14.tests.test_design_contract import _field, _reply


def _dir_snapshot(root: Path) -> dict[str, tuple[int, str]]:
    """递归计算目录内所有文件的 (字节数, sha256) 快照，用于严格验证零写入。"""
    snap: dict[str, tuple[int, str]] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_file():
            raw = path.read_bytes()
            snap[rel] = (len(raw), sha256(raw).hexdigest())
        elif path.is_dir():
            snap[rel + "/"] = (-1, "DIR")
    return snap


def _make_valid_candidate(fields: list[dict]) -> dict:
    candidate, _ = _reply()
    for part in candidate["整车设计"]["部件"]:
        if part["编号"] == "滚轮":
            part["名称"] = "前主轮组"
    candidate["整车设计"]["部件"].append(
        {
            "编号": "辅助轴组",
            "名称": "鼻轮组",
            "数量": 1,
            "安装位置": "底座前部",
            "依据": "测试合成安装位置",
        }
    )
    candidate["整车设计"]["连接"].append(
        {
            "编号": "辅助轮轴",
            "端点": ["底座", "辅助轴组"],
            "端点端口": ["auxMount", "hub"],
            "关节类型": "转动副",
            "转轴与自由度": "绕横向 y 轴 1 个转动自由度",
            "驱动与反作用": "从动或独立驱动，反扭矩作用于底座",
            "连接与运动": "绕横轴转动",
            "安装与限位": "辅助轴与底座相连，连续转动",
            "依据": "测试合成连接",
        }
    )
    candidate["字段清单"] = [
        _field(row, None, row["模板单位或口径"], "未指定", None, row["J 用途"])
        for row in fields
    ]
    return candidate


def _write_tool_ledger(project: Path, rows: list[tuple[str, int, str, dict]]) -> None:
    exec_dir = project / "执行记录"
    exec_dir.mkdir(parents=True, exist_ok=True)
    db = exec_dir / "工具账本.sqlite"
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS attempts ("
            "operation TEXT, number INTEGER, source_sha256 TEXT, authority_sha256 TEXT, "
            "dependency TEXT, started_utc TEXT, result TEXT)"
        )
        for op, num, src_sha, result_obj in rows:
            conn.execute(
                "INSERT INTO attempts VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    op,
                    num,
                    src_sha,
                    "a" * 64,
                    "",
                    "2026-12-15T00:00:00+00:00",
                    json.dumps(result_obj, ensure_ascii=False),
                ),
            )
        conn.commit()
    finally:
        conn.close()


def _create_fake_bundle(
    project: Path,
    design_id: str,
    *,
    folder_name: str = "生成-test01",
    assembly_status: str | None = None,
    assembly_langs: dict | None = None,
) -> tuple[Path, str]:
    bundle = project / "双源码" / folder_name
    bundle.mkdir(parents=True, exist_ok=True)
    manifest = {
        "design_sha256": design_id,
        "model_name": "TestClimber",
        "outputs": ["xBody", "zBody", "pitch"],
    }
    raw = json_bytes(manifest)
    (bundle / "manifest.json").write_bytes(raw)
    if assembly_status is not None:
        check_obj = {"status": assembly_status}
        if assembly_langs is not None:
            check_obj["languages"] = assembly_langs
        (bundle / "装配核查.json").write_bytes(json_bytes(check_obj))
    return bundle, sha256(raw).hexdigest()


class _ScriptedInput:
    """按队列返回用户输入（支持在元素中塞入 KeyboardInterrupt / EOFError 异常实例）。"""

    def __init__(self, script: list[str | BaseException]) -> None:
        self._items = list(script)
        self.prompts: list[str] = []

    def __call__(self, prompt: str = "") -> str:
        self.prompts.append(prompt)
        if not self._items:
            raise EOFError("end of scripted input")
        nxt = self._items.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt


class _ChatTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory(prefix="tv134_chat_")
        self.addCleanup(self._tmp.cleanup)
        self.tmp_root = Path(self._tmp.name)
        self.projects_dir = self.tmp_root / "projects"
        self.projects_dir.mkdir(parents=True, exist_ok=True)
        self.log_dir = self.tmp_root / "results" / "chat-logs"

        patcher = patch.object(v13, "PROJECTS", self.projects_dir)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _build_project(
        self,
        name: str,
        *,
        authorize: bool = True,
        read_and_preview: bool = True,
        reply_state: str | None = None,  # None | "可供审阅" | "设计待澄清" | "回复读取失败"
        publish_review: bool = False,
        confirm: bool = False,
    ) -> tuple[Path, str | None]:
        """用真实 v13/review 流程离线构造指定阶段的临时项目，返回 (project_path, design_id)。"""
        proj = self.projects_dir / name
        with redirect_stdout(StringIO()):
            v13.new_project(proj, v13.TEMPLATE, "平坦台架上从静止前行 1 m。")
            if authorize:
                rc = v13.main([
                    "authorize", name,
                    "--model", "deepseek-flash",
                    "--fee", "0.30",
                    "--requests", "8",
                    "--repairs", "3",
                    "--yes",
                ])
                self.assertEqual(rc, 0)
            if read_and_preview:
                record = v13.prepare_input(proj, show_next=False, show_notices=False)
                self.assertEqual(prepare_preview(record, v13.TEMPLATE, v13.FORM), 0)
                preview = next(record.glob("预览-*"))
                req_sha = preview.name.removeprefix("预览-")
                _, _, fields = runtime.bound_request(record, req_sha, v13.TEMPLATE, v13.FORM)

                if reply_state is not None:
                    if reply_state == "回复读取失败":
                        raw = json_bytes({
                            "id": "bad-json",
                            "model": MODEL,
                            "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "{not json"}}],
                        })
                        runtime.save_completion(preview, raw, fields, fixture=True, interactive=False)
                    else:
                        cand = _make_valid_candidate(fields)
                        if reply_state == "设计待澄清":
                            cand["需澄清事项"] = [{"事项": "缺少主轮驱动扭矩", "影响": "无法建模"}]
                        env = {
                            "id": "fixture-1",
                            "model": MODEL,
                            "usage": {"prompt_tokens": 2000, "completion_tokens": 1000},
                            "choices": [{
                                "finish_reason": "stop",
                                "message": {"role": "assistant", "content": json_bytes(cand).decode("utf-8")},
                            }],
                        }
                        runtime.save_completion(preview, json_bytes(env), fields, fixture=True, interactive=False)

                if publish_review:
                    self.assertEqual(v13.main(["review", name, "--brief"]), 0)
                if confirm:
                    self.assertEqual(
                        v13.main(["confirm", name, "--actor", "测试用户", "--test-user", "--approve"]),
                        0,
                    )

        design_id = chat._read_current_design_id_ro(proj)
        return proj, design_id

    def _run_chat(
        self,
        project_name: str | None,
        script: list[str | BaseException],
        *,
        actor: str | None = None,
        enable_log: bool = False,
        dispatch_fn=None,
    ) -> tuple[int, str, _ScriptedInput]:
        inp = _ScriptedInput(script)
        buf = StringIO()
        with redirect_stdout(buf):
            rc = chat.run_chat(
                project_name,
                actor=actor,
                enable_log=enable_log,
                log_dir=self.log_dir,
                input_fn=inp,
                dispatch_fn=dispatch_fn,
            )
        return rc, buf.getvalue(), inp


class TestV13ChatCore(_ChatTestCase):
    def test_v13_chat_active_disables_runtime_tty_menu_and_restores_env(self) -> None:
        self.assertNotEqual(os.environ.get("V13_CHAT_ACTIVE"), "1")
        seen_in_session: list[tuple[str | None, bool]] = []

        def fake_dispatch(argv: list[str]) -> int:
            seen_in_session.append((os.environ.get("V13_CHAT_ACTIVE"), runtime._is_interactive_tty()))
            return 0

        with patch.object(sys.stdin, "isatty", return_value=True), patch.object(sys.stdout, "isatty", return_value=True):
            self.assertTrue(runtime._is_interactive_tty())
            self._build_project("环境测试01", authorize=True, read_and_preview=True)
            rc, _, _ = self._run_chat("环境测试01", ["!doctor", "退出"], dispatch_fn=fake_dispatch)
            self.assertEqual(rc, 0)
            self.assertEqual(seen_in_session, [("1", False)])
            self.assertNotIn("V13_CHAT_ACTIVE", os.environ)
            self.assertTrue(runtime._is_interactive_tty())

    def test_empty_enter_never_triggers_paid_actions(self) -> None:
        # 1. 待在线设计（付费 [1] 设计）
        self._build_project("付费拦01", authorize=True, read_and_preview=True)
        # 2. 设计待澄清（付费 [1] 修正）
        self._build_project("付费拦02", reply_state="设计待澄清")
        # 3. 待人工确认（付费 [1] 确认）
        self._build_project("付费拦03", reply_state="可供审阅", publish_review=True)
        # 4. 已确认待生成（付费 [1] 续跑 generate）
        self._build_project("付费拦04", reply_state="可供审阅", publish_review=True, confirm=True)
        # 5. 编译失败（付费 [1] 修正 correct-source）
        p5, d5 = self._build_project("付费拦05", reply_state="可供审阅", publish_review=True, confirm=True)
        _, m5 = _create_fake_bundle(p5, d5)
        _write_tool_ledger(p5, [
            ("parse", 1, m5, {"status": "PASS", "manifest_sha256": m5, "design_sha256": d5}),
            ("compile", 1, m5, {"status": "FAIL", "manifest_sha256": m5, "design_sha256": d5, "reason": "omc err"}),
        ])
        # 6. 仿真失败（付费 [1] 修正 diagnose+correct-design）
        p6, d6 = self._build_project("付费拦06", reply_state="可供审阅", publish_review=True, confirm=True)
        _, m6 = _create_fake_bundle(p6, d6)
        _write_tool_ledger(p6, [
            ("parse", 1, m6, {"status": "PASS", "manifest_sha256": m6, "design_sha256": d6}),
            ("compile", 1, m6, {"status": "PASS", "manifest_sha256": m6, "design_sha256": d6}),
            ("simulate", 1, m6, {"status": "FAIL", "manifest_sha256": m6, "design_sha256": d6, "reason": "timeout"}),
        ])

        for name in ("付费拦01", "付费拦02", "付费拦03", "付费拦04", "付费拦05", "付费拦06"):
            dispatched: list[list[str]] = []
            rc, out, _ = self._run_chat(name, ["", "退出"], dispatch_fn=lambda a, d=dispatched: d.append(a) or 0)
            self.assertEqual(rc, 0, msg=name)
            self.assertEqual(dispatched, [], msg=f"{name} 直接回车不应触发任何底层调用")
            self.assertIn("直接回车不会自动执行", out, msg=name)

    def test_empty_enter_executes_free_recommended_first_item(self) -> None:
        # Case A: 已读回可供审阅但尚未生成审阅 → 回车免费执行 review --brief
        proj, _ = self._build_project("免费回车01", reply_state="可供审阅", publish_review=False)
        st_before = chat.inspect_project_state(proj)
        self.assertEqual(st_before.stage, "READY_TO_REVIEW")
        self.assertFalse(chat.build_menu(st_before)[0].paid)

        calls: list[list[str]] = []
        rc, out, _ = self._run_chat("免费回车01", ["", "退出"], dispatch_fn=lambda a: calls.append(a) or 0)
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [["review", "免费回车01", "--brief"]])
        self.assertIn("执行免费推荐项", out)

        # Case B: 已生成双源码尚未完成本地编仿 → 回车免费续跑 check-sources..judge
        proj2, d2 = self._build_project("免费回车02", reply_state="可供审阅", publish_review=True, confirm=True)
        _create_fake_bundle(proj2, d2)
        st2 = chat.inspect_project_state(proj2)
        self.assertEqual(st2.stage, "SOURCES_READY")
        self.assertFalse(chat.build_menu(st2)[0].paid)

        calls2: list[list[str]] = []
        rc2, _, _ = self._run_chat("免费回车02", ["", "退出"], dispatch_fn=lambda a: calls2.append(a) or 0)
        self.assertEqual(rc2, 0)
        self.assertEqual(
            calls2,
            [
                ["check-sources", "免费回车02"],
                ["parse", "免费回车02"],
                ["compile", "免费回车02"],
                ["simulate", "免费回车02"],
                ["readback", "免费回车02"],
                ["judge", "免费回车02", "--brief"],
            ],
        )

    def test_new_presets_blank_custom_xlsx_and_budget_override(self) -> None:
        # 1. 留空表 + 自定义预算 0.5（真实执行 new -> authorize -> read -> preview）
        rc, out, _ = self._run_chat(None, ["", "新建 演示留空01 留空表 预算 0.5", "退出"])
        self.assertEqual(rc, 0, msg=out)
        p1 = self.projects_dir / "演示留空01"
        self.assertTrue((p1 / "规格填写.xlsx").is_file())
        shared1 = json.loads((p1 / "执行授权" / "共享预算.json").read_bytes())
        self.assertEqual(shared1["模型"], "deepseek-flash")
        self.assertEqual(shared1["费用USD"], "0.50")
        self.assertEqual(shared1["请求次数"], 8)
        self.assertEqual(shared1["纠错请求次数"], 3)
        st1 = chat.inspect_project_state(p1)
        self.assertEqual(st1.stage, "READY_TO_DESIGN")
        self.assertIn("$0.00/$0.50", st1.status_bar())

        # 2. 保底表（使用默认 $0.30 预算）
        rc2, out2, _ = self._run_chat("演示留空01", ["新建 演示保底01 保底表", "退出"])
        self.assertEqual(rc2, 0, msg=out2)
        p2 = self.projects_dir / "演示保底01"
        shared2 = json.loads((p2 / "执行授权" / "共享预算.json").read_bytes())
        self.assertEqual(shared2["费用USD"], "0.30")
        self.assertEqual(chat.inspect_project_state(p2).stage, "READY_TO_DESIGN")

        # 3. 空白表（仅 v13 new，不自动 read，提示先填完 Excel）
        rc3, out3, _ = self._run_chat("演示保底01", ["新建 演示空白01 空白表", "退出"])
        self.assertEqual(rc3, 0, msg=out3)
        p3 = self.projects_dir / "演示空白01"
        self.assertTrue((p3 / "规格填写.xlsx").is_file())
        self.assertFalse((p3 / "读表记录").exists())
        self.assertFalse((p3 / "执行授权" / "共享预算.json").exists())
        self.assertIn("请先填写并保存", out3)
        self.assertEqual(chat.inspect_project_state(p3).stage, "NO_AUTH_NO_RECORD")

        # 4. 任意 .xlsx 路径 + 同目录任务需求自动询问附带
        custom_dir = self.tmp_root / "custom_forms"
        custom_dir.mkdir()
        custom_xlsx = custom_dir / "自定义车_V2.xlsx"
        custom_need = custom_dir / "自定义车_任务需求.txt"
        src_xlsx = v13.ROOT / chat.PRESET_FORMS["留空表"][0]
        custom_xlsx.write_bytes(src_xlsx.read_bytes())
        custom_need.write_text("自定义斜坡与楼梯测试任务。", encoding="utf-8")

        rc4, out4, _ = self._run_chat(
            "演示空白01",
            [f'新建 自定义项01 "{custom_xlsx}"', "", "退出"],
        )
        self.assertEqual(rc4, 0, msg=out4)
        p4 = self.projects_dir / "自定义项01"
        self.assertIn("检测到同目录任务需求文件", out4)
        self.assertIn("自定义斜坡与楼梯测试任务", (p4 / "任务需求.txt").read_text(encoding="utf-8"))
        self.assertEqual(chat.inspect_project_state(p4).stage, "READY_TO_DESIGN")

    def test_switch_startup_picker_and_numbered_selection(self) -> None:
        p_old, _ = self._build_project("项目旧01", authorize=True, read_and_preview=False)
        p_new, _ = self._build_project("项目新02", reply_state="可供审阅", publish_review=True)
        # 确保 mtime 有区分，使 项目新02 排第 1
        os.utime(p_old, (1_700_000_000, 1_700_000_000))
        os.utime(p_new, (1_800_000_000, 1_800_000_000))

        # 启动不传项目名 → 自动展示编号列表 → 敲 "1" 选 项目新02 → "列表 2" 切到 项目旧01
        rc, out, _ = self._run_chat(None, ["1", "列表 2", "退出"])
        self.assertEqual(rc, 0, msg=out)
        self.assertIn("已有项目（按最近修改排序）", out)
        self.assertIn("[1] 项目新02", out)
        self.assertIn("[2] 项目旧01", out)
        self.assertIn("已切换到项目：项目新02", out)
        self.assertIn("已切换到项目：项目旧01", out)

    def test_design_completes_missing_prereqs_and_auto_reviews(self) -> None:
        # 空白未授权项目执行「设计」：询问默认预算确认 → 自动 authorize/read/preview/design/review
        self._build_project("设计补齐01", authorize=False, read_and_preview=False)
        calls: list[list[str]] = []

        def fake_dispatch(argv: list[str]) -> int:
            calls.append(argv)
            if argv[0] in {"authorize", "read", "preview"}:
                return v13.main(argv)
            return 0

        rc, out, _ = self._run_chat("设计补齐01", ["设计", "y", "退出"], dispatch_fn=fake_dispatch)
        self.assertEqual(rc, 0, msg=out)
        self.assertEqual([c[0] for c in calls], ["authorize", "read", "preview", "design", "review"])
        self.assertEqual(calls[3], ["design", "设计补齐01", "--live"])
        self.assertEqual(calls[4], ["review", "设计补齐01", "--brief"])

        # 若 design 返回 2（设计待澄清），不自动调 review
        self._build_project("设计待澄02", authorize=True, read_and_preview=True)
        calls2: list[list[str]] = []
        rc2, out2, _ = self._run_chat("设计待澄02", ["1", "退出"], dispatch_fn=lambda a: calls2.append(a) or 2)
        self.assertEqual(rc2, 0)
        self.assertEqual(calls2, [["design", "设计待澄02", "--live"]])
        self.assertIn("[1] 修正", out2)

    def test_confirm_prompt_actor_test_user_cancel_and_7_step_pipeline(self) -> None:
        self._build_project("确认流01", reply_state="可供审阅", publish_review=True)

        # 1. 敲 1 缺姓名时追问；留空即取消，绝不触发 confirm/generate
        calls_cancel: list[list[str]] = []
        rc_c, out_c, _ = self._run_chat(
            "确认流01",
            ["1", "", "退出"],
            dispatch_fn=lambda a: calls_cancel.append(a) or 0,
        )
        self.assertEqual(rc_c, 0)
        self.assertEqual(calls_cancel, [])
        self.assertIn("已取消确认签批", out_c)

        # 2. 敲 1 追问输入「测试」→ 映射 --actor 测试用户 --test-user --approve 并连跑 7 步
        calls_ok: list[list[str]] = []
        rc_ok, out_ok, _ = self._run_chat(
            "确认流01",
            ["1", "测试", "退出"],
            dispatch_fn=lambda a: calls_ok.append(a) or 0,
        )
        self.assertEqual(rc_ok, 0)
        self.assertEqual(
            calls_ok,
            [
                ["confirm", "确认流01", "--actor", "测试用户", "--test-user", "--approve"],
                ["generate", "确认流01"],
                ["check-sources", "确认流01"],
                ["parse", "确认流01"],
                ["compile", "确认流01"],
                ["simulate", "确认流01"],
                ["readback", "确认流01"],
                ["judge", "确认流01", "--brief"],
            ],
        )
        self.assertIn("[1/7]", out_ok)
        self.assertIn("[7/7]", out_ok)

        # 3. 传入 --actor 真实姓名时不再重复追问且不带 --test-user
        calls_named: list[list[str]] = []
        rc_n, _, _ = self._run_chat(
            "确认流01",
            ["1", "退出"],
            actor="王老师",
            dispatch_fn=lambda a: calls_named.append(a) or 0,
        )
        self.assertEqual(rc_n, 0)
        self.assertEqual(calls_named[0], ["confirm", "确认流01", "--actor", "王老师", "--approve"])

    def test_confirm_pipeline_sim_fail_auto_runs_readonly_diagnose(self) -> None:
        self._build_project("仿真败01", reply_state="可供审阅", publish_review=True)
        calls: list[list[str]] = []

        def fake_dispatch(argv: list[str]) -> int:
            calls.append(argv)
            if argv[0] == "simulate":
                return 1
            return 0

        rc, out, _ = self._run_chat("仿真败01", ["确认 张三", "退出"], dispatch_fn=fake_dispatch)
        self.assertEqual(rc, 0)
        self.assertEqual(
            [c[0] for c in calls],
            ["confirm", "generate", "check-sources", "parse", "compile", "simulate", "diagnose"],
        )
        self.assertEqual(calls[-1], ["diagnose", "仿真败01"])
        self.assertNotIn("--save", calls[-1])
        self.assertIn("自动执行 0 费用只读力学诊断", out)

    def test_confirm_pipeline_judge_uncompleted_auto_runs_diagnose(self) -> None:
        proj, d_id = self._build_project("判读未完01", reply_state="可供审阅", publish_review=True, confirm=True)
        _, m_sha = _create_fake_bundle(proj, d_id)
        sim_dir = self.tmp_root / "sim_evidence_uncomp"
        sim_dir.mkdir()
        (sim_dir / "readback-1.json").write_bytes(json_bytes({"status": "PASS"}))
        (sim_dir / "trajectory-1.json").write_bytes(
            json_bytes({"analysis_status": "PASS", "task": {"conclusion": "观察期内未完成"}})
        )
        _write_tool_ledger(proj, [
            ("parse", 1, m_sha, {"status": "PASS", "manifest_sha256": m_sha, "design_sha256": d_id}),
            ("compile", 1, m_sha, {"status": "PASS", "manifest_sha256": m_sha, "design_sha256": d_id}),
            ("simulate", 1, m_sha, {"status": "PASS", "manifest_sha256": m_sha, "design_sha256": d_id, "evidence_dir": str(sim_dir)}),
        ])
        # judge 未运行前先移走 trajectory-1.json，在 mock judge 时写入它并返回 0
        traj_path = sim_dir / "trajectory-1.json"
        saved_traj = traj_path.read_bytes()
        traj_path.unlink()

        calls: list[list[str]] = []

        def fake_dispatch(argv: list[str]) -> int:
            calls.append(argv)
            if argv[0] == "judge":
                traj_path.write_bytes(saved_traj)
                return 0
            return 0

        rc, out, _ = self._run_chat("判读未完01", ["续跑", "退出"], dispatch_fn=fake_dispatch)
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [["judge", "判读未完01", "--brief"], ["diagnose", "判读未完01"]])
        self.assertIn("观察期内未完成", out)

    def test_resume_from_compile_breakpoint_without_reconfirming(self) -> None:
        proj, d_id = self._build_project("断点续01", reply_state="可供审阅", publish_review=True, confirm=True)
        _, m_sha = _create_fake_bundle(proj, d_id)
        _write_tool_ledger(proj, [
            ("parse", 1, m_sha, {"status": "PASS", "manifest_sha256": m_sha, "design_sha256": d_id}),
            ("compile", 1, m_sha, {"status": "PASS", "manifest_sha256": m_sha, "design_sha256": d_id}),
        ])
        st = chat.inspect_project_state(proj)
        self.assertEqual(st.stage, "IN_PIPELINE")
        self.assertEqual(st.resume_step, "simulate")
        self.assertFalse(st.resume_is_paid)

        calls: list[list[str]] = []
        rc, _, _ = self._run_chat("断点续01", ["1", "退出"], dispatch_fn=lambda a: calls.append(a) or 0)
        self.assertEqual(rc, 0)
        self.assertEqual(
            calls,
            [
                ["simulate", "断点续01"],
                ["readback", "断点续01"],
                ["judge", "断点续01", "--brief"],
            ],
        )

        # 已确认但未生成双源码时，续跑从 generate 起步（绝不重复 confirm）
        self._build_project("断点续02", reply_state="可供审阅", publish_review=True, confirm=True)
        calls2: list[list[str]] = []
        rc2, _, _ = self._run_chat("断点续02", ["续跑", "退出"], dispatch_fn=lambda a: calls2.append(a) or 0)
        self.assertEqual(rc2, 0)
        self.assertEqual(calls2[0], ["generate", "断点续02"])
        self.assertNotIn("confirm", [c[0] for c in calls2])

    def test_fix_five_state_routing(self) -> None:
        # 状态 ①a：回复读取失败 → 默认严格 JSON 提示 + 自动 review
        self._build_project("修态1a", reply_state="回复读取失败")
        c1a: list[list[str]] = []
        self._run_chat("修态1a", ["修正", "退出"], dispatch_fn=lambda a: c1a.append(a) or 0)
        self.assertEqual(
            c1a,
            [
                ["correct-design", "修态1a", "--issue", "请按严格合法JSON重新输出", "--live"],
                ["review", "修态1a", "--brief"],
            ],
        )

        # 状态 ①b：设计待澄清 → 默认按缺项修正 + 自动 review
        self._build_project("修态1b", reply_state="设计待澄清")
        c1b: list[list[str]] = []
        self._run_chat("修态1b", ["1", "退出"], dispatch_fn=lambda a: c1b.append(a) or 0)
        self.assertEqual(
            c1b,
            [
                ["correct-design", "修态1b", "--issue", "按缺项修正", "--live"],
                ["review", "修态1b", "--brief"],
            ],
        )

        # 状态 ②：审阅待确认 → 敲 2 缺意见时追问；留空取消；带意见执行 correct-design + review
        self._build_project("修态2", reply_state="可供审阅", publish_review=True)
        c2_cancel: list[list[str]] = []
        _, out2_c, _ = self._run_chat("修态2", ["2", "", "退出"], dispatch_fn=lambda a: c2_cancel.append(a) or 0)
        self.assertEqual(c2_cancel, [])
        self.assertIn("已取消在线改参", out2_c)

        c2_ok: list[list[str]] = []
        self._run_chat("修态2", ["2", "将摩擦系数调整为 0.85", "退出"], dispatch_fn=lambda a: c2_ok.append(a) or 0)
        self.assertEqual(
            c2_ok,
            [
                ["correct-design", "修态2", "--feedback", "将摩擦系数调整为 0.85", "--live"],
                ["review", "修态2", "--brief"],
            ],
        )

        # 状态 ③a：parse 失败（sysml）→ correct-source --language sysml + 自动续跑免费编仿
        p3a, d3a = self._build_project("修态3a", reply_state="可供审阅", publish_review=True, confirm=True)
        _, m3a = _create_fake_bundle(p3a, d3a)
        _write_tool_ledger(p3a, [
            ("parse", 1, m3a, {"status": "FAIL", "manifest_sha256": m3a, "design_sha256": d3a, "sysml": {"status": "FAIL"}}),
        ])
        c3a: list[list[str]] = []
        _, out3a, _ = self._run_chat("修态3a", ["修正", "退出"], dispatch_fn=lambda a: c3a.append(a) or 0)
        self.assertIn("不修改物理参数", out3a)
        self.assertEqual(
            c3a,
            [
                ["correct-source", "修态3a", "--language", "sysml"],
                ["check-sources", "修态3a"],
                ["parse", "修态3a"],
                ["compile", "修态3a"],
                ["simulate", "修态3a"],
                ["readback", "修态3a"],
                ["judge", "修态3a", "--brief"],
            ],
        )

        # 状态 ③b：compile 失败 → correct-source --language modelica
        p3b, d3b = self._build_project("修态3b", reply_state="可供审阅", publish_review=True, confirm=True)
        _, m3b = _create_fake_bundle(p3b, d3b)
        _write_tool_ledger(p3b, [
            ("parse", 1, m3b, {"status": "PASS", "manifest_sha256": m3b, "design_sha256": d3b}),
            ("compile", 1, m3b, {"status": "FAIL", "manifest_sha256": m3b, "design_sha256": d3b}),
        ])
        c3b: list[list[str]] = []
        self._run_chat("修态3b", ["1", "退出"], dispatch_fn=lambda a: c3b.append(a) or 0)
        self.assertEqual(c3b[0], ["correct-source", "修态3b", "--language", "modelica"])

        # 状态 ③c：装配核查.json 失败（sysml 失败、modelica 通过）→ correct-source --language sysml
        p3c, d3c = self._build_project("修态3c", reply_state="可供审阅", publish_review=True, confirm=True)
        _create_fake_bundle(
            p3c,
            d3c,
            folder_name="装配-fail01",
            assembly_status="FAIL",
            assembly_langs={"modelica": {"status": "PASS"}, "sysml": {"status": "FAIL", "issues": ["端口缺失"]}},
        )
        c3c: list[list[str]] = []
        self._run_chat("修态3c", ["修正", "退出"], dispatch_fn=lambda a: c3c.append(a) or 0)
        self.assertEqual(c3c[0], ["correct-source", "修态3c", "--language", "sysml"])

        # 状态 ④a：仿真失败（V13Planar 诊断自动提取 --feedback 并采用；取消时 0 API）
        p4a, d4a = self._build_project("修态4a", reply_state="可供审阅", publish_review=True, confirm=True)
        _, m4a = _create_fake_bundle(p4a, d4a)
        _write_tool_ledger(p4a, [
            ("parse", 1, m4a, {"status": "PASS", "manifest_sha256": m4a, "design_sha256": d4a}),
            ("compile", 1, m4a, {"status": "PASS", "manifest_sha256": m4a, "design_sha256": d4a}),
            ("simulate", 1, m4a, {"status": "FAIL", "manifest_sha256": m4a, "design_sha256": d4a, "reason": "TimeoutExpired"}),
        ])
        planar_diag_json = json.dumps({
            "analysis_mode": "planar",
            "diagnosis": {
                "root_cause_code": "STIFF_CONTACT_CHATTER_TIMEOUT",
                "summary": "接触刚度偏硬导致弹跳超时",
                "recommendations": ["将 contactK 降至 5e4"],
                "recommended_command": '.\\v13.ps1 correct-design "修态4a" --feedback "将 contactK 降至 5e4，contactC 匹配阻尼比 0.5" --live',
            },
        }, ensure_ascii=False)
        c4_cancel: list[list[str]] = []

        def dispatch_4_cancel(argv: list[str]) -> int:
            c4_cancel.append(argv)
            if argv[:1] == ["diagnose"] and "--json" in argv:
                print(planar_diag_json)
            return 0

        self._run_chat("修态4a", ["1", "取消", "退出"], dispatch_fn=dispatch_4_cancel)
        self.assertEqual(c4_cancel, [["diagnose", "修态4a", "--json"]])

        c4a: list[list[str]] = []

        def dispatch_4a(argv: list[str]) -> int:
            c4a.append(argv)
            if argv[:1] == ["diagnose"] and "--json" in argv:
                print(planar_diag_json)
            return 0

        _, out4a, _ = self._run_chat("修态4a", ["1", "", "退出"], dispatch_fn=dispatch_4a)
        self.assertIn("将 contactK 降至 5e4，contactC 匹配阻尼比 0.5", out4a)
        self.assertEqual(
            c4a,
            [
                ["diagnose", "修态4a", "--json"],
                ["correct-design", "修态4a", "--feedback", "将 contactK 降至 5e4，contactC 匹配阻尼比 0.5", "--live"],
                ["review", "修态4a", "--brief"],
            ],
        )

        # 状态 ④b：V13MultiBody 诊断提取 + 用户手动覆盖意见
        mb_payload = {
            "task_conclusion": "观察期内未完成",
            "hard_bottleneck_assessment": {
                "classification": "MECHANICAL_HARD_BOTTLENECK",
                "summary": "主轮半径小于台阶高度且前轴载荷过高",
                "control_opportunities": [{"primitive": "PitchGuard"}],
            },
            "quasi_static_climbing_check": {
                "quasi_static_infeasible": True,
                "load_transfer_hint": "建议质心前移 25 mm 并增大主轮半径",
                "by_wheel": {"front": {"wall_blocked": True}},
            },
            "chatter_bounce_check": {"chatter_bounce_detected": False},
        }
        mb_fb = chat.extract_diagnose_feedback(mb_payload)
        self.assertIn("主轮半径小于台阶高度", mb_fb)
        self.assertIn("质心前移 25 mm", mb_fb)

        c4b: list[list[str]] = []

        def dispatch_4b(argv: list[str]) -> int:
            c4b.append(argv)
            if argv[:1] == ["diagnose"] and "--json" in argv:
                print(json.dumps(mb_payload, ensure_ascii=False))
            return 0

        self._run_chat("修态4a", ["修正", "自定义覆盖：增大主轮半径至 0.22 m", "退出"], dispatch_fn=dispatch_4b)
        self.assertEqual(
            c4b[1],
            ["correct-design", "修态4a", "--feedback", "自定义覆盖：增大主轮半径至 0.22 m", "--live"],
        )

        # 状态 ⑤：已确认且无下游验证失败证据 → 0 API 本地温馨拦截
        p5, d5 = self._build_project("修态5", reply_state="可供审阅", publish_review=True, confirm=True)
        _, m5 = _create_fake_bundle(p5, d5)
        sim5 = self.tmp_root / "sim5_pass"
        sim5.mkdir()
        (sim5 / "readback-1.json").write_bytes(json_bytes({"status": "PASS"}))
        (sim5 / "trajectory-1.json").write_bytes(json_bytes({"analysis_status": "PASS", "task": {"conclusion": "完成"}}))
        _write_tool_ledger(p5, [
            ("parse", 1, m5, {"status": "PASS", "manifest_sha256": m5, "design_sha256": d5}),
            ("compile", 1, m5, {"status": "PASS", "manifest_sha256": m5, "design_sha256": d5}),
            ("simulate", 1, m5, {"status": "PASS", "manifest_sha256": m5, "design_sha256": d5, "evidence_dir": str(sim5)}),
        ])
        c5: list[list[str]] = []
        _, out5, _ = self._run_chat("修态5", ["修正 随便改", "退出"], dispatch_fn=lambda a: c5.append(a) or 0)
        self.assertEqual(c5, [])
        self.assertIn("无下游验证失败", out5)
        self.assertIn("新建", out5)

    def test_query_routes_and_zero_writes_on_project_dir(self) -> None:
        proj, d_id = self._build_project("只读查询01", reply_state="可供审阅", publish_review=True, confirm=True)
        _, m_sha = _create_fake_bundle(proj, d_id)
        sim_dir = self.tmp_root / "sim_query"
        sim_dir.mkdir()
        (sim_dir / "readback-1.json").write_bytes(json_bytes({"status": "PASS"}))
        (sim_dir / "trajectory-1.json").write_bytes(json_bytes({"analysis_status": "PASS", "task": {"conclusion": "完成"}}))
        _write_tool_ledger(proj, [
            ("parse", 1, m_sha, {"status": "PASS", "manifest_sha256": m_sha, "design_sha256": d_id}),
            ("compile", 1, m_sha, {"status": "PASS", "manifest_sha256": m_sha, "design_sha256": d_id}),
            ("simulate", 1, m_sha, {"status": "PASS", "manifest_sha256": m_sha, "design_sha256": d_id, "evidence_dir": str(sim_dir)}),
        ])

        # 1. 路由断言：全套「查」主题
        calls: list[list[str]] = []
        script = [
            "查",
            "查 状态",
            "查 费用",
            "查 审阅",
            "查 诊断",
            "查 证据",
            "查 复开",
            "查 可信度",
            "查 全程",
            "查 上楼 20",
            "查 下楼 第5级",
            "查 轮组",
            "查 高度差",
            "查 活动机构",
            "退出",
        ]
        before_snap = _dir_snapshot(proj)
        rc, out, _ = self._run_chat("只读查询01", script, enable_log=True, dispatch_fn=lambda a: calls.append(a) or 0)
        after_snap = _dir_snapshot(proj)

        self.assertEqual(rc, 0)
        self.assertEqual(before_snap, after_snap, msg="只读查询与日志写入绝不能改动项目目录内任何文件")
        self.assertIn("=== 预算与费用摘要（只读）：只读查询01 ===", out)
        self.assertIn("=== 整车设计精简审阅（--brief）：只读查询01 ===", out)
        self.assertEqual(
            calls,
            [
                ["status", "只读查询01"],
                ["status", "只读查询01"],
                ["diagnose", "只读查询01"],
                ["reopen", "只读查询01"],
                ["reopen", "只读查询01"],
                ["follow-up", "只读查询01", "--topic", "可信度", "--brief"],
                ["follow-up", "只读查询01", "--topic", "全程", "--brief"],
                ["follow-up", "只读查询01", "--topic", "上楼", "--brief", "--step", "20"],
                ["follow-up", "只读查询01", "--topic", "下楼", "--brief", "--step", "5"],
                ["follow-up", "只读查询01", "--topic", "轮组", "--brief"],
                ["follow-up", "只读查询01", "--topic", "高度差", "--brief"],
                ["follow-up", "只读查询01", "--topic", "活动机构", "--brief"],
            ],
        )

        # 2. 真实运行 status / 费用 / 审阅 也保证对项目目录 0 写入
        before_real = _dir_snapshot(proj)
        rc_r, out_r, _ = self._run_chat("只读查询01", ["查 状态", "查 费用", "查 审阅", "退出"], enable_log=True)
        after_real = _dir_snapshot(proj)
        self.assertEqual(rc_r, 0)
        self.assertEqual(before_real, after_real)
        self.assertIn("=== 项目状态：只读查询01 ===", out_r)

        # 3. 待澄清态下「查 审阅」路由到 inspect-design --summary
        self._build_project("待澄清查01", reply_state="设计待澄清")
        clar_calls: list[list[str]] = []
        self._run_chat("待澄清查01", ["查 审阅", "退出"], dispatch_fn=lambda a: clar_calls.append(a) or 0)
        self.assertEqual(clar_calls, [["inspect-design", "待澄清查01", "--summary"]])

    def test_ctrl_c_interrupts_single_step_and_keeps_session_alive(self) -> None:
        self._build_project("中断测试01", reply_state="可供审阅", publish_review=True)
        calls: list[list[str]] = []

        def fake_dispatch(argv: list[str]) -> int:
            calls.append(argv)
            if argv[0] == "compile":
                raise KeyboardInterrupt()
            return 0

        # 主循环收到一次 Ctrl+C + confirm 管道在 compile 收到 Ctrl+C + 之后仍能继续执行「查 费用」再优雅退出
        rc, out, _ = self._run_chat(
            "中断测试01",
            [KeyboardInterrupt(), "确认 张三", "查 费用", "退出"],
            dispatch_fn=fake_dispatch,
        )
        self.assertEqual(rc, 0)
        self.assertEqual([c[0] for c in calls], ["confirm", "generate", "check-sources", "parse", "compile"])
        self.assertIn("已被 Ctrl+C 中断", out)
        self.assertIn("断点已保留", out)
        self.assertIn("=== 预算与费用摘要（只读）：中断测试01 ===", out)
        self.assertIn("已退出 V13 对话模式", out)

    def test_session_log_only_in_results_chat_logs_never_in_projects(self) -> None:
        proj, _ = self._build_project("日志隔离01", authorize=True, read_and_preview=True)
        before_proj = _dir_snapshot(proj)

        rc, out, _ = self._run_chat(
            "日志隔离01",
            ["查 费用", "!doctor", "退出"],
            enable_log=True,
            dispatch_fn=lambda argv: 0,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(before_proj, _dir_snapshot(proj))
        # projects/ 下不得出现任何 .log 文件
        self.assertEqual(list(self.projects_dir.rglob("*.log")), [])
        # results/chat-logs/ 下生成唯一 chat-*.log 且记录了输入与命令
        logs = list(self.log_dir.glob("chat-*.log"))
        self.assertEqual(len(logs), 1)
        log_text = logs[0].read_text(encoding="utf-8")
        self.assertIn("SESSION_START", log_text)
        self.assertIn("!doctor", log_text)
        self.assertIn("DISPATCH_END", log_text)
        self.assertIn("SESSION_END", log_text)
        self.assertIn(str(logs[0]), out)

        # --no-log 模式下不新增日志
        rc2, _, _ = self._run_chat("日志隔离01", ["退出"], enable_log=False)
        self.assertEqual(rc2, 0)
        self.assertEqual(len(list(self.log_dir.glob("chat-*.log"))), 1)

    def test_passthrough_commands_and_v13_main_argv_entry(self) -> None:
        self._build_project("透传测试01", authorize=True, read_and_preview=True)
        calls: list[list[str]] = []

        def fake_dispatch(argv: list[str]) -> int:
            calls.append(argv)
            if argv == ["bad-exit"]:
                raise SystemExit(2)
            return 0

        rc, out, _ = self._run_chat(
            "透传测试01",
            ["!doctor", '!status "透传测试01"', "!chat", "!bad-exit", "帮助", "退出"],
            dispatch_fn=fake_dispatch,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [["doctor"], ["status", "透传测试01"], ["bad-exit"]])
        self.assertIn("不能嵌套启动 chat", out)
        self.assertIn("V13 终端对话模式速查", out)

        # 验证通过 v13.main(["chat", ...]) CLI 入口直接进入与退出
        with patch("builtins.input", side_effect=["退出"]), redirect_stdout(StringIO()) as cli_out:
            cli_rc = v13.main(["chat", "透传测试01", "--actor", "李老师", "--no-log"])
        self.assertEqual(cli_rc, 0)
        self.assertIn("透传测试01", cli_out.getvalue())
        self.assertIn("已退出 V13 对话模式", cli_out.getvalue())


if __name__ == "__main__":
    unittest.main()
