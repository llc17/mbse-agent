"""V13.3「设计与审阅闭环」4 项功能改造离线单元测试（0 网络 / 0 API）。"""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
from copy import deepcopy
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT.parent), str(ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

import design_followup as followup
import design_review as review
import design_runtime as runtime
import design_tools as tools
from design_request import json_bytes, locate_saved, prepare_preview
from model_settings import MODEL, model_settings
from v13 import prepare_input
from week14.tests.test_design_contract import _field, _reply


def _rgb_tail(color_obj) -> str:
    rgb = getattr(color_obj, "rgb", None)
    if not isinstance(rgb, str):
        return ""
    return rgb[-6:].upper()


class _ProjectFixtureMixin:
    def _init_project(self, name: str = "闭环测试项目"):
        workspace = TemporaryDirectory(dir=review.ROOT, prefix="tv133_")
        self.addCleanup(workspace.cleanup)
        self.tmp_root = Path(workspace.name)
        self.project = self.tmp_root / "projects" / name
        self.project.mkdir(parents=True)
        self.form = self.project / review.FORM
        self.form.write_bytes(review.TEMPLATE.read_bytes())
        (self.project / "任务需求.txt").write_text("平坦台架上从静止前行 1 m。", encoding="utf-8")
        self.parser = argparse.ArgumentParser()
        review.add_review_commands(self.parser.add_subparsers(dest="command", required=True))
        with redirect_stdout(StringIO()):
            self.record = prepare_input(self.project)
            prepare_preview(self.record, review.TEMPLATE, review.FORM)
        self.preview = next(self.record.glob("预览-*"))
        self.request_id = self.preview.name.removeprefix("预览-")
        _, self.first_payload, self.fields = runtime.bound_request(
            self.record, self.request_id, review.TEMPLATE, review.FORM
        )
        self.candidate, _ = _reply()
        for part in self.candidate["整车设计"]["部件"]:
            if part["编号"] == "滚轮":
                part["名称"] = "前主轮组"
        self.candidate["整车设计"]["部件"].append(
            {
                "编号": "辅助轴组",
                "名称": "鼻轮组",
                "数量": 1,
                "安装位置": "底座前部",
                "依据": "合成台架的示例安装位置",
            }
        )
        self.candidate["整车设计"]["连接"].append(
            {
                "编号": "辅助轮轴",
                "端点": ["底座", "辅助轴组"],
                "端点端口": ["auxMount", "hub"],
                "关节类型": "转动副",
                "转轴与自由度": "绕横向 y 轴 1 个转动自由度",
                "驱动与反作用": "从动或独立驱动，反扭矩作用于底座",
                "连接与运动": "绕横轴转动",
                "安装与限位": "辅助轴与底座相连，连续转动",
                "依据": "合成台架的示例连接",
            }
        )
        self.candidate["字段清单"] = [
            _field(row, None, row["模板单位或口径"], "未指定", None, row["J 用途"])
            for row in self.fields
        ]
        self.review_dir = self.project / "设计审阅"

    def _run_review_cmd(self, name: str, *options: str) -> str:
        args = self.parser.parse_args([name, self.project.name, *options])
        buf = StringIO()
        with redirect_stdout(buf):
            self.assertEqual(review.run_review_command(args, self.project), 0)
        return buf.getvalue()

    def _save_service_reply(self, candidate: dict, number: int, exit_code: int = 0, issue: str | None = None):
        envelope = {
            "id": f"v133-reply-{number}",
            "model": MODEL,
            "usage": {"prompt_tokens": 2000, "completion_tokens": 1000},
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": json_bytes(candidate).decode("utf-8"),
                    },
                }
            ],
        }
        raw = json_bytes(envelope)
        existing = set(self.preview.glob("核查-*"))
        buf = StringIO()
        with redirect_stdout(buf):
            rc = runtime.save_completion(
                self.preview, raw, self.fields, fixture=False, slot_name=f"后续-{number:02d}"
            )
        self.assertEqual(rc, exit_code, buf.getvalue())
        (saved,) = set(self.preview.glob("核查-*")) - existing
        action = self.project / "执行记录" / f"后续-{number:02d}"
        response = action / "响应"
        response.mkdir(parents=True, exist_ok=True)
        req_sha = sha256(f"req-{number}".encode("utf-8")).hexdigest()
        launch = {
            "动作": "整车设计纠错",
            "输入记录": self.record.name,
            "请求SHA256": req_sha,
            "原始请求SHA256": self.request_id,
            "执行授权": {"状态": "已批准"},
        }
        if issue:
            launch["纠错说明"] = issue
        (action / "启动.json").write_bytes(json_bytes(launch))
        (response / "HTTP.json").write_bytes(
            json_bytes({"请求SHA256": req_sha, "HTTP状态": 200, "原始回复SHA256": sha256(raw).hexdigest()})
        )
        (response / "原始回复.json").write_bytes(raw)
        result_id = sha256((saved / review.READBACK).read_bytes()).hexdigest()
        binding = ["--record", self.record.name, "--request", self.request_id, "--result", result_id]
        return binding, saved, raw

    def _build_root_for_project(self) -> Path:
        proj_key = sha256(self.project.name.encode("utf-8")).hexdigest()[:24]
        return self.tmp_root / "results" / "tool-builds" / proj_key


class TestV13_3ConfirmedPostFailureLoop(_ProjectFixtureMixin, unittest.TestCase):
    """任务 1：已确认设计未失败前置拦截（0 API），绑定验证失败后原地派生 v2 且完整保留 v1 确认回执。"""

    def setUp(self):
        self._init_project("闭环验证项目")

    def _publish_and_confirm_v1(self) -> tuple[str, list[str]]:
        v1_cand = deepcopy(self.candidate)
        v1_cand["入模数值参数"] = {
            "俯仰惯量口径": "轮组锁定",
            "bodyMass": 85.0,
            "contactK": 1000000.0,
            "contactC": 1000.0,
            "求解器": "DASSL",
        }
        v1_binding, _, _ = self._save_service_reply(v1_cand, 1, 0)
        v1_text = self._run_review_cmd("review", *v1_binding)
        v1_id = v1_text.rsplit("设计SHA256：", 1)[1].strip()
        self._run_review_cmd("confirm", "--design", v1_id, "--actor", "测试用户", "--test-user", "--approve")
        return v1_id, v1_binding

    def test_confirmed_without_failure_blocks_correct_design_and_review_with_zero_api(self):
        v1_id, _ = self._publish_and_confirm_v1()
        self.assertIsNone(review.find_design_verification_failure(self.project, v1_id))

        # 仅存在 PASS 的下游记录仍视为无失败证据
        build_root = self._build_root_for_project()
        sim_pass_dir = build_root / "simulate-01-aaaaaaaaaaaaaaaa"
        sim_pass_dir.mkdir(parents=True)
        (sim_pass_dir / "tool-result.json").write_bytes(
            json_bytes({
                "operation": "simulate",
                "status": "PASS",
                "design_sha256": v1_id,
                "source_binding_sha256": "a" * 64,
            })
        )
        (sim_pass_dir / "trajectory-pass.json").write_bytes(
            json_bytes({
                "analysis_status": "PASS",
                "task": {"conclusion": "完成"},
                "binding": {"design_sha256": v1_id},
            })
        )
        # 另一设计摘要的失败证据不得误解锁 v1
        other_dir = build_root / "simulate-02-bbbbbbbbbbbbbbbb"
        other_dir.mkdir(parents=True)
        (other_dir / "tool-result.json").write_bytes(
            json_bytes({
                "operation": "simulate",
                "status": "FAIL",
                "design_sha256": "f" * 64,
                "process": {"timed_out": True, "error": "TimeoutExpired", "timeout_s": 900},
            })
        )
        self.assertIsNone(review.find_design_verification_failure(self.project, v1_id))

        # correct-design (repair_design) 前置拦截，0 API 调用
        with patch.object(followup, "request") as mock_req, \
                patch.object(runtime, "bound_request") as mock_bound:
            with self.assertRaisesRegex(ValueError, "已确认.*尚无下游验证失败证据.*未发起联网 API"):
                followup.repair_design(
                    self.project, self.record, self.request_id, review.TEMPLATE, review.FORM, "降低接触刚度"
                )
            mock_req.assert_not_called()
            mock_bound.assert_not_called()

        # review 遇到更新的后续回复同样拒绝覆盖
        v2_cand = deepcopy(self.candidate)
        v2_cand["任务摘要"] = "未失败时尝试覆盖已确认版本"
        v2_binding, _, _ = self._save_service_reply(v2_cand, 2, 0, issue="试图覆盖")
        with self.assertRaisesRegex(ValueError, "已确认.*尚无仿真或判读失败证据"):
            self._run_review_cmd("review", *v2_binding)

    def test_confirmed_with_simulate_timeout_failure_allows_repair_and_v2_full_replay(self):
        v1_id, v1_binding = self._publish_and_confirm_v1()
        v1_conf_dir = locate_saved(self.review_dir, "确认", v1_id)
        v1_plan_dir = locate_saved(self.review_dir, "方案", v1_id)
        v1_conf_before = {p.name: p.read_bytes() for p in v1_conf_dir.iterdir() if p.is_file()}
        v1_plan_before = {p.name: p.read_bytes() for p in v1_plan_dir.iterdir() if p.is_file()}

        # 写入绑定 v1_id 的仿真超时失败证据（tool-result.json + 工具账本.sqlite）
        build_root = self._build_root_for_project()
        sim_fail_dir = build_root / "simulate-01-575930e2e53093cf"
        sim_fail_dir.mkdir(parents=True)
        sim_result = {
            "status": "FAIL",
            "operation": "simulate",
            "attempt": 1,
            "evidence_dir": str(sim_fail_dir),
            "source_binding_sha256": "5" * 64,
            "design_sha256": v1_id,
            "process": {
                "status": "FAIL",
                "launched": True,
                "returncode": 1,
                "timed_out": True,
                "error": "TimeoutExpired",
                "timeout_s": 900,
            },
        }
        (sim_fail_dir / "tool-result.json").write_bytes(json_bytes(sim_result))

        failure = review.find_design_verification_failure(self.project, v1_id)
        self.assertIsNotNone(failure)
        self.assertEqual(failure["operation"], "simulate")
        self.assertEqual(failure["status"], "FAIL")
        self.assertEqual(failure["design_sha256"], v1_id)
        self.assertIn("TimeoutExpired", failure["reason"])
        self.assertEqual(Path(failure["evidence_path"]), sim_fail_dir / "tool-result.json")

        # 1. repair_design 放行（离线 mock request，不发网络），且出站 prompt 注入失败背景
        v2_cand = deepcopy(self.candidate)
        v2_cand["任务摘要"] = "降刚度至柔性胎面量级后的 v2 修订方案。"
        v2_cand["入模数值参数"] = {
            "俯仰惯量口径": "轮组锁定",
            "bodyMass": 85.0,
            "contactK": 45000.0,
            "contactC": 3000.0,
            "求解器": "DASSL",
        }
        v2_raw = json_bytes({
            "id": "v133-reply-2",
            "model": MODEL,
            "usage": {"prompt_tokens": 2500, "completion_tokens": 1200},
            "choices": [{
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": json_bytes(v2_cand).decode("utf-8")},
            }],
        })
        captured_bodies = []

        def fake_request(proj, rec_id, first_sha, action, body, *, metadata=None):
            captured_bodies.append((deepcopy(body), deepcopy(metadata)))
            slot = proj / "执行记录" / "后续-02"
            resp = slot / "响应"
            resp.mkdir(parents=True, exist_ok=True)
            req_sha = sha256(json_bytes(body)).hexdigest()
            launch = {
                "动作": action,
                "输入记录": rec_id,
                "请求SHA256": req_sha,
                "原始请求SHA256": first_sha,
                "执行授权": {"状态": "已批准"},
                "纠错说明": (metadata or {}).get("纠错说明"),
            }
            (slot / "启动.json").write_bytes(json_bytes(launch))
            (resp / "HTTP.json").write_bytes(
                json_bytes({"请求SHA256": req_sha, "HTTP状态": 200, "原始回复SHA256": sha256(v2_raw).hexdigest()})
            )
            (resp / "原始回复.json").write_bytes(v2_raw)
            return v2_raw, slot

        existing_checks = set(self.preview.glob("核查-*"))
        with patch.object(followup, "request", side_effect=fake_request):
            with redirect_stdout(StringIO()):
                rc = followup.repair_design(
                    self.project, self.record, self.request_id, review.TEMPLATE, review.FORM,
                    "将 contactK 从 1e6 调整为 45000 N/m，contactC 调整为 3000 N·s/m",
                )
        self.assertEqual(rc, 0)
        self.assertEqual(len(captured_bodies), 1)
        prompt_text = captured_bodies[0][0]["messages"][-1]["content"]
        self.assertIn("TimeoutExpired", prompt_text)
        self.assertIn("contactK", prompt_text)

        (v2_chk,) = set(self.preview.glob("核查-*")) - existing_checks
        v2_res_id = sha256((v2_chk / review.READBACK).read_bytes()).hexdigest()
        v2_binding = ["--record", self.record.name, "--request", self.request_id, "--result", v2_res_id]

        # 2. review 派生新版 v2，绝不改动 确认-<v1> 与 方案-<v1>
        v2_text = self._run_review_cmd("review", *v2_binding)
        v2_id = v2_text.rsplit("设计SHA256：", 1)[1].strip()
        self.assertNotEqual(v2_id, v1_id)
        self.assertIn(review.FOLLOWUP_CONTINUATION, v2_text)
        self.assertIn("触发验证失败", v2_text)
        self.assertIn("TimeoutExpired", v2_text)

        # 旧版确认与方案字节 100% 保持原样
        v1_conf_after = {p.name: p.read_bytes() for p in v1_conf_dir.iterdir() if p.is_file()}
        v1_plan_after = {p.name: p.read_bytes() for p in v1_plan_dir.iterdir() if p.is_file()}
        self.assertEqual(v1_conf_before, v1_conf_after)
        self.assertEqual(v1_plan_before, v1_plan_after)

        # 3. 再次 review v2 幂等通过；再次 confirm v2；load_confirmed_design(v2) 完整回放通过
        self.assertEqual(self._run_review_cmd("review", *v2_binding), v2_text)
        self._run_review_cmd("confirm", "--design", v2_id, "--actor", "测试用户", "--test-user", "--approve")
        self.assertTrue(locate_saved(self.review_dir, "确认", v2_id).is_dir())
        self.assertTrue(locate_saved(self.review_dir, "确认", v1_id).is_dir())

        loaded = review.load_confirmed_design(self.project, v2_id)
        self.assertEqual(loaded["设计版本"]["上一版"], v1_id)
        self.assertEqual(loaded["设计版本"]["修改"]["触发验证失败"], failure)
        self.assertEqual(loaded["设计版本"]["整车候选"]["任务摘要"], v2_cand["任务摘要"])

        # 后续追加针对 v1 的 judge 证据时，v2 血缘回放依然稳健通过
        (sim_fail_dir / "trajectory-late.json").write_bytes(
            json_bytes({
                "analysis_status": "EVIDENCE_INSUFFICIENT",
                "readback_problems": ["仿真进程未取得正常终态。"],
                "task": {"conclusion": "证据不足"},
                "binding": {"design_sha256": v1_id},
            })
        )
        self.assertEqual(review.load_confirmed_design(self.project, v2_id)["设计版本"]["上一版"], v1_id)

        # v1 旧版尝试 review 仍应被拒绝（不晚于当前版）
        with self.assertRaisesRegex(ValueError, "不晚于当前展示版本"):
            self._run_review_cmd("review", *v1_binding)

    def test_confirmed_with_judge_evidence_insufficient_and_readback_fail(self):
        v1_id, _ = self._publish_and_confirm_v1()
        build_root = self._build_root_for_project()
        sim_dir = build_root / "simulate-01-9999999999999999"
        sim_dir.mkdir(parents=True)
        # 仿真本身 PASS，但 trajectory-*.json 判读 EVIDENCE_INSUFFICIENT
        (sim_dir / "tool-result.json").write_bytes(
            json_bytes({
                "operation": "simulate",
                "status": "PASS",
                "design_sha256": v1_id,
                "source_binding_sha256": "9" * 64,
            })
        )
        traj_path = sim_dir / "trajectory-abc123.json"
        traj_path.write_bytes(
            json_bytes({
                "analysis_status": "EVIDENCE_INSUFFICIENT",
                "readback_problems": ["轨迹未覆盖完整数值观察窗。"],
                "task": {"conclusion": "证据不足"},
                "binding": {"design_sha256": v1_id},
            })
        )

        failure = review.find_design_verification_failure(self.project, v1_id)
        self.assertIsNotNone(failure)
        self.assertEqual(failure["operation"], "judge")
        self.assertEqual(failure["status"], "EVIDENCE_INSUFFICIENT")
        self.assertIn("轨迹未覆盖完整数值观察窗", failure["reason"])

        # 可直接基于 judge 失败证据派生并确认 v2
        v2_cand = deepcopy(self.candidate)
        v2_cand["任务摘要"] = "根据判读证据不足修订后的 v2。"
        v2_binding, _, _ = self._save_service_reply(v2_cand, 2, 0, issue="按判读失败修正")
        v2_text = self._run_review_cmd("review", *v2_binding)
        v2_id = v2_text.rsplit("设计SHA256：", 1)[1].strip()
        self._run_review_cmd("confirm", "--design", v2_id, "--actor", "测试用户", "--test-user", "--approve")
        loaded = review.load_confirmed_design(self.project, v2_id)
        self.assertEqual(loaded["设计版本"]["上一版"], v1_id)
        self.assertEqual(loaded["设计版本"]["修改"]["触发验证失败"]["operation"], "judge")

        # 验证 readback-*.json 仅靠 source_binding_sha256 绑定时也能被识别为 FAIL
        traj_path.unlink()
        rb_path = sim_dir / "readback-bad01.json"
        rb_path.write_bytes(
            json_bytes({
                "operation": "readback",
                "status": "FAIL",
                "reason": "CSV 第 100 行列数与表头不同。",
                "source_binding_sha256": "9" * 64,
            })
        )
        rb_fail = review.find_design_verification_failure(self.project, v1_id)
        self.assertIsNotNone(rb_fail)
        self.assertEqual(rb_fail["operation"], "readback")
        self.assertEqual(rb_fail["status"], "FAIL")

    def test_readonly_demo_project_real_failure_detection_and_legacy_display_compat(self):
        demo_project = ROOT / "projects" / "导师演示_自演01"
        demo_design = "3819bb48e613d7c87b33eba66dad596ac4a14f49685667fd965a3082e0ea87e4"
        if not (demo_project / "设计审阅" / f"方案-{demo_design}").is_dir():
            self.skipTest("本地缺少 导师演示_自演01 演示归档，跳过只读检测。")
        failure = review.find_design_verification_failure(demo_project, demo_design)
        self.assertIsNotNone(failure)
        self.assertEqual(failure["operation"], "simulate")
        self.assertEqual(failure["status"], "FAIL")
        self.assertEqual(failure["design_sha256"], demo_design)
        self.assertIn("TimeoutExpired", failure["reason"])
        # 验证 V13.3 对已有历史归档的 _display 验真零破坏
        review._display(demo_project / "设计审阅", demo_design)


class TestV13_3ContactStiffnessWarning(_ProjectFixtureMixin, unittest.TestCase):
    """任务 2：接触刚度与阻尼比审阅数值预警辅助函数及终端审阅集成。"""

    def test_high_stiffness_and_underdamped_trigger_warning(self):
        lines = review.contact_stiffness_warning_lines(
            {"bodyMass": 85.0, "contactK": 1_000_000.0, "contactC": 1000.0}
        )
        self.assertTrue(lines)
        joined = "\n".join(lines)
        self.assertIn("1e+06 N/m", joined)
        self.assertIn("1000 N·s/m", joined)
        self.assertIn("0.42 mm", joined)
        self.assertIn("0.077", joined)
        self.assertIn("DASSL", joined)
        self.assertIn("correct-design --feedback", joined)

        # 缺失 bodyMass 时使用默认回退质量仍可正常预警
        lines_default_mass = review.contact_stiffness_warning_lines(
            {"contactK": 1_000_000.0, "contactC": 1000.0}
        )
        self.assertTrue(lines_default_mass)
        self.assertIn("默认估算整车质量", "\n".join(lines_default_mass))

        # 刚度适中但明显欠阻尼（zeta < 0.15）应触发阻尼预警
        lines_low_zeta = review.contact_stiffness_warning_lines(
            {"bodyMass": 80.0, "contactK": 100_000.0, "contactC": 100.0}
        )
        self.assertTrue(lines_low_zeta)
        self.assertIn("欠阻尼", "\n".join(lines_low_zeta))

    def test_reasonable_rubber_tire_params_do_not_false_alarm(self):
        self.assertEqual(
            review.contact_stiffness_warning_lines(
                {"bodyMass": 85.0, "contactK": 40000.0, "contactC": 3000.0}
            ),
            [],
        )
        self.assertEqual(
            review.contact_stiffness_warning_lines({"contactK": 40000.0, "contactC": 3000.0}),
            [],
        )
        self.assertEqual(review.contact_stiffness_warning_lines({}), [])
        self.assertEqual(review.contact_stiffness_warning_lines({"bodyMass": 85.0}), [])

    def test_multibody_wheel_group_and_nested_candidate_formats(self):
        # 完整候选字典 + 轮组局部覆写超刚度
        candidate_stiff = {
            "整车候选": {
                "入模数值参数": {
                    "bodyMass": 80.0,
                    "contactK": 40000.0,
                    "contactC": 3000.0,
                    "轮组": [
                        {"id": "frontMain", "名称": "前主轮组", "radius": 0.18},
                        {"id": "rearMain", "名称": "后主轮组", "radius": 0.18, "contactK": 1.2e6, "contactC": 500.0},
                        {"id": "nosePair", "名称": "鼻轮组", "角色": "辅助轮", "radius": 0.07},
                    ],
                }
            }
        }
        lines = review.contact_stiffness_warning_lines(candidate_stiff)
        self.assertTrue(lines)
        joined = "\n".join(lines)
        self.assertIn("后主轮组(rearMain)", joined)
        self.assertIn("1.2e+06 N/m", joined)

        # 多体拓扑.轮组 格式兼容（且全部合理时不误报）
        topo_ok = {
            "bodyMass": 60.0,
            "多体拓扑": {
                "轮组": [
                    {"id": "w1", "名称": "前轮", "contactK": 50000.0, "contactC": 2500.0},
                    {"id": "w2", "名称": "后轮", "contactK": 50000.0, "contactC": 2500.0},
                ]
            },
        }
        self.assertEqual(review.contact_stiffness_warning_lines(topo_ok), [])

        topo_bad = deepcopy(topo_ok)
        topo_bad["多体拓扑"]["轮组"][0]["contactK"] = 800_000.0
        topo_bad["多体拓扑"]["轮组"][0]["contactC"] = 400.0
        bad_lines = review.contact_stiffness_warning_lines(topo_bad)
        self.assertTrue(bad_lines)
        self.assertIn("前轮(w1)", "\n".join(bad_lines))

    def test_terminal_review_includes_warning_block_without_blocking_confirm(self):
        self._init_project("刚度预警终端集成")
        cand = deepcopy(self.candidate)
        cand["入模数值参数"] = {
            "俯仰惯量口径": "轮组锁定",
            "bodyMass": 85.0,
            "contactK": 1_000_000.0,
            "contactC": 1000.0,
            "求解器": "DASSL",
        }
        binding, _, _ = self._save_service_reply(cand, 1, 0)
        text = self._run_review_cmd("review", *binding)
        design_id = text.rsplit("设计SHA256：", 1)[1].strip()
        self.assertIn("[接触刚度与阻尼核对提醒]", text)
        self.assertIn("1e+06 N/m", text)

        saved_terminal = (locate_saved(self.review_dir, "方案", design_id) / review.TERMINAL).read_text(encoding="utf-8")
        self.assertIn("[接触刚度与阻尼核对提醒]", saved_terminal)

        # 纯提示，绝不阻断 confirm
        self._run_review_cmd("confirm", "--design", design_id, "--actor", "测试用户", "--test-user", "--approve")
        self.assertEqual(review.load_confirmed_design(self.project, design_id)["确认回执"]["设计SHA256"], design_id)

    def test_brief_review_prints_stiffness_warning_and_prompt_rules_cover_rubber_tire(self):
        import v13_project_cli as project_cli

        self._init_project("精简审阅刚度预警")
        cand = deepcopy(self.candidate)
        cand["入模数值参数"] = {
            "俯仰惯量口径": "轮组锁定",
            "bodyMass": 85.0,
            "contactK": 1_000_000.0,
            "contactC": 1000.0,
            "求解器": "DASSL",
        }
        binding, _, _ = self._save_service_reply(cand, 1, 0)
        text = self._run_review_cmd("review", *binding)
        design_id = text.rsplit("设计SHA256：", 1)[1].strip()
        buf = StringIO()
        with redirect_stdout(buf):
            project_cli._print_brief_review(self.project, design_id)
        brief_out = buf.getvalue()
        self.assertIn("[接触刚度与阻尼核对提醒]", brief_out)
        self.assertIn("1e+06 N/m", brief_out)

        rules_text = (ROOT / "prompts" / "规格补全规则.txt").read_text(encoding="utf-8")
        self.assertIn("2e4–1.5e5 N/m", rules_text)
        self.assertIn("0.3–0.7", rules_text)
        self.assertIn("高频弹跳", rules_text)


class TestV13_3WorkbookAiHighlightAndSummary(_ProjectFixtureMixin, unittest.TestCase):
    """任务 3：审阅 Excel（整车设计审阅.xlsx）新增来源汇总块与 AI 补全暖黄底纹配色。"""

    def test_workbook_source_summary_and_row_color_highlighting(self):
        self._init_project("审阅高亮测试")
        # 在原表中设置用户锁定、用户已给与不适用，便于验证各类底纹配色
        wb_in = load_workbook(self.form)
        ws_task = wb_in["任务与整车"]
        ws_task["D7"], ws_task["G7"], ws_task["I7"], ws_task["J7"] = "平坦台架前行 1 m", "用户锁定", "任务书", "建模条件"
        ws_task["D9"], ws_task["G9"], ws_task["I9"], ws_task["J9"] = 0, "用户已给", "纯平地", "建模条件"
        ws_ctrl = wb_in["控制与验证"]
        ws_ctrl["G14"] = "不适用"
        wb_in.save(self.form)
        wb_in.close()

        with redirect_stdout(StringIO()):
            self.record = prepare_input(self.project)
            prepare_preview(self.record, review.TEMPLATE, review.FORM)
        self.preview = next(self.record.glob("预览-*"))
        self.request_id = self.preview.name.removeprefix("预览-")
        _, _, self.fields = runtime.bound_request(
            self.record, self.request_id, review.TEMPLATE, review.FORM
        )

        cand = deepcopy(self.candidate)
        field_list = []
        ai_inferred_name = None
        ai_selected_name = None
        for row in self.fields:
            fname = row["B 字段"]
            if row["填写页"] == "任务与整车" and row["行"] == 7:
                field_list.append(_field(row, "平坦台架前行 1 m", "文字", "用户给定", "任务书", "建模条件"))
            elif row["填写页"] == "任务与整车" and row["行"] == 9:
                field_list.append(_field(row, 0, "级", "用户给定", "纯平地", "建模条件"))
            elif row["填写页"] == "控制与验证" and row["行"] == 14:
                field_list.append(_field(row, None, row["模板单位或口径"], "不适用", "纯机械工况不建电耗", row["J 用途"]))
            elif ai_inferred_name is None and row["G 用户状态"] is None:
                ai_inferred_name = fname
                field_list.append(
                    _field(row, 42.0, row["模板单位或口径"], "AI 推算", "按整车结构估算，初设近似，待实物核实", "建模条件")
                )
            elif ai_selected_name is None and row["G 用户状态"] is None:
                ai_selected_name = fname
                field_list.append(
                    _field(row, 0.8, row["模板单位或口径"], "AI 选值", "按干混凝土工程经验选值，初设近似，待实物核实", "建模条件")
                )
            else:
                field_list.append(_field(row, None, row["模板单位或口径"], "未指定", None, row["J 用途"]))
        cand["字段清单"] = field_list
        self.assertIsNotNone(ai_inferred_name)
        self.assertIsNotNone(ai_selected_name)

        binding, _, _ = self._save_service_reply(cand, 1, 0)
        text = self._run_review_cmd("review", *binding)
        design_id = text.rsplit("设计SHA256：", 1)[1].strip()
        wb_path = locate_saved(self.review_dir, "方案", design_id) / review.WORKBOOK

        wb = load_workbook(wb_path, data_only=False)
        self.addCleanup(wb.close)
        self.assertEqual(wb.sheetnames, ["整车设计", "设计参数", "验证与修订"])
        ws = wb["设计参数"]

        rows_by_col_a = {}
        summary_sec_row = None
        spec_sec_row = None
        for r_idx in range(1, ws.max_row + 1):
            a_val = ws.cell(r_idx, 1).value
            b_val = ws.cell(r_idx, 2).value
            if a_val == "参数来源汇总（用户给定 vs AI 补全）":
                summary_sec_row = r_idx
            elif a_val == "规格填写与候选":
                spec_sec_row = r_idx
            if isinstance(a_val, str):
                rows_by_col_a[a_val] = (r_idx, b_val)

        # 1. 汇总块位于「规格填写与候选」之前，且统计数字与字段清单准确
        self.assertIsNotNone(summary_sec_row)
        self.assertIsNotNone(spec_sec_row)
        self.assertLess(summary_sec_row, spec_sec_row)

        stat_row_idx, stat_text = rows_by_col_a["参数来源统计"]
        self.assertIn("用户给定/用户锁定 2 项（含用户锁定 1 项）", stat_text)
        self.assertIn("AI 推算 1 项", stat_text)
        self.assertIn("AI 选值 1 项", stat_text)
        self.assertIn("未指定/不适用", stat_text)

        ai_list_idx, ai_list_text = rows_by_col_a["LLM 自主补全字段清单"]
        self.assertIn(f"【AI 推算】", ai_list_text)
        self.assertIn(ai_inferred_name, ai_list_text)
        self.assertIn(f"【AI 选值】", ai_list_text)
        self.assertIn(ai_selected_name, ai_list_text)
        self.assertEqual(_rgb_tail(ws.cell(ai_list_idx, 1).fill.start_color), "FFF4CC")

        # 2. 逐行验证 AI 推算 / AI 选值 / 用户锁定 / 用户已给 / 不适用 / 未指定 的底纹与首列标识
        ai_inf_key = next(k for k in rows_by_col_a if ai_inferred_name in k)
        self.assertTrue(ai_inf_key.startswith("【AI 推算】"))
        r_inf = rows_by_col_a[ai_inf_key][0]
        self.assertEqual(_rgb_tail(ws.cell(r_inf, 1).fill.start_color), "FFE8A3")
        self.assertEqual(_rgb_tail(ws.cell(r_inf, 2).fill.start_color), "FFE8A3")
        self.assertTrue(ws.cell(r_inf, 1).font.bold)
        self.assertIn("来源类别\u3000AI 推算", rows_by_col_a[ai_inf_key][1])

        ai_sel_key = next(k for k in rows_by_col_a if ai_selected_name in k)
        self.assertTrue(ai_sel_key.startswith("【AI 选值】"))
        r_sel = rows_by_col_a[ai_sel_key][0]
        self.assertEqual(_rgb_tail(ws.cell(r_sel, 1).fill.start_color), "FFF4CC")
        self.assertEqual(_rgb_tail(ws.cell(r_sel, 2).fill.start_color), "FFF4CC")
        self.assertTrue(ws.cell(r_sel, 1).font.bold)

        locked_key = next(k for k in rows_by_col_a if "任务与整车!D7\n" in k)
        r_locked = rows_by_col_a[locked_key][0]
        self.assertEqual(_rgb_tail(ws.cell(r_locked, 1).fill.start_color), "EAF3FF")
        self.assertEqual(_rgb_tail(ws.cell(r_locked, 2).fill.start_color), "EAF3FF")

        given_key = next(k for k in rows_by_col_a if "任务与整车!D9\n" in k)
        r_given = rows_by_col_a[given_key][0]
        self.assertEqual(_rgb_tail(ws.cell(r_given, 1).fill.start_color), "F5F7FA")
        self.assertEqual(_rgb_tail(ws.cell(r_given, 2).fill.start_color), "F5F7FA")

        na_key = next(k for k in rows_by_col_a if "控制与验证!D14\n" in k)
        r_na = rows_by_col_a[na_key][0]
        self.assertEqual(_rgb_tail(ws.cell(r_na, 1).fill.start_color), "F5F5F5")
        self.assertEqual(_rgb_tail(ws.cell(r_na, 1).font.color), "7A8699")

        # 3. 完整走通 confirm 与 load_confirmed_design
        self._run_review_cmd("confirm", "--design", design_id, "--actor", "测试用户", "--test-user", "--approve")
        self.assertEqual(review.load_confirmed_design(self.project, design_id)["确认回执"]["设计SHA256"], design_id)


class TestV13_3InteractiveMenuAutoExit(unittest.TestCase):
    """任务 4：design_runtime.py 交互菜单选 [2]/[3] 输出命令后自动退出，选 [1] 保留在菜单中。"""

    def setUp(self):
        self.candidate, self.entries = _reply()
        self.report = {"状态": "设计待澄清", "缺项": ["示例缺项"]}

    def test_choice_2_prints_command_and_exits_immediately(self):
        buf = StringIO()
        with patch("builtins.input", side_effect=["2"]) as mock_in, redirect_stdout(buf):
            runtime._run_clarification_menu("演示项目", self.candidate, self.report, self.entries, r".\v13.ps1")
        out = buf.getvalue()
        self.assertEqual(mock_in.call_count, 1)
        self.assertIn(r'.\v13.ps1 correct-design "演示项目" --issue "按缺项修正" --live', out)
        self.assertIn("已返回 PowerShell 终端，可直接复制上方命令粘贴执行。", out)

    def test_choice_3_prints_feedback_command_and_exits_immediately(self):
        buf = StringIO()
        with patch("builtins.input", side_effect=["3", '降低 "contactK" 至 50000 N/m']) as mock_in, redirect_stdout(buf):
            runtime._run_clarification_menu("演示项目", self.candidate, self.report, self.entries, r".\v13.ps1")
        out = buf.getvalue()
        self.assertEqual(mock_in.call_count, 2)
        self.assertIn(r'.\v13.ps1 correct-design "演示项目" --feedback "降低 `"contactK`" 至 50000 N/m" --live', out)
        self.assertIn("已返回 PowerShell 终端，可直接复制上方命令粘贴执行。", out)

    def test_choice_1_stays_in_menu_then_choice_2_exits(self):
        buf = StringIO()
        with patch("builtins.input", side_effect=["1", "2"]) as mock_in, redirect_stdout(buf):
            runtime._run_clarification_menu("演示项目", self.candidate, self.report, self.entries, r".\v13.ps1")
        out = buf.getvalue()
        self.assertEqual(mock_in.call_count, 2)
        self.assertIn("整车设计草案摘要：演示项目", out)
        self.assertIn("已返回 PowerShell 终端，可直接复制上方命令粘贴执行。", out)

    def test_choice_3_empty_feedback_returns_to_menu(self):
        buf = StringIO()
        with patch("builtins.input", side_effect=["3", "", "0"]) as mock_in, redirect_stdout(buf):
            runtime._run_clarification_menu("演示项目", self.candidate, self.report, self.entries, r".\v13.ps1")
        self.assertEqual(mock_in.call_count, 3)


class TestV13_4BlankCellPlaceholderNormalization(unittest.TestCase):
    """V13.4 留空选填格「不适用 / 未指定」纯占位文字可审计自动归一化，严守数字与待核红线。"""

    def _entry(self, row: int, name: str, value=None, status=None):
        import design_contract as contract

        fk = contract.FIELD_KEYS
        return {
            fk["sheet"]: "轮组与机构",
            fk["row"]: row,
            fk["field"]: name,
            fk["value"]: value,
            fk["state"]: status,
            fk["unit"]: "文字",
            fk["source"]: None,
            fk["usage"]: "建模条件",
        }

    def _field(self, entry: dict, cand_val, source: str, basis: str = "无该项"):
        import design_contract as contract

        fk = contract.FIELD_KEYS
        return {
            "填写页": entry[fk["sheet"]],
            "行": entry[fk["row"]],
            "字段名": entry[fk["field"]],
            "用户原值": entry[fk["value"]],
            "原状态": entry[fk["state"]],
            "来源类别": source,
            "候选值": cand_val,
            "单位": "文字",
            "依据与假设": basis,
            "用途": "建模条件",
            "待核影响": "无",
        }

    def test_blank_optional_na_and_unspecified_placeholders_normalize_to_null(self):
        import design_contract as contract

        cand, entries = _reply()
        e_na = self._entry(15, "摆臂安装位置与臂长", value=None, status=None)
        e_unspec = self._entry(14, "电机峰值、传动与制动补充", value=None, status=None)
        entries.extend([e_na, e_unspec])
        cand["字段清单"].append(self._field(e_na, "不适用", "不适用", "固定轮构型无摆臂"))
        cand["字段清单"].append(
            self._field(e_unspec, "峰值扭矩与减速比均未指定，任务不使用峰值。", "未指定", "原表留空")
        )
        res = contract.assess_design(cand, entries)
        self.assertEqual(res["状态"], "可供审阅", res)
        self.assertEqual(res["缺项"], [])
        self.assertEqual(len(res.get("自动归一化", [])), 2)
        self.assertIsNone(cand["字段清单"][-2]["候选值"])
        self.assertIsNone(cand["字段清单"][-1]["候选值"])
        self.assertIn("峰值扭矩与减速比均未指定", cand["字段清单"][-1]["依据与假设"])

    def test_blank_unspecified_still_rejects_numbers_substantive_text_and_pending(self):
        import design_contract as contract

        for bad_val in (30, 0.5, True, "30 s 内完成", "最高速度 0.6 m/s", "保持加速运行"):
            with self.subTest(bad_val=bad_val):
                cand, entries = _reply()
                e_unspec = self._entry(14, "电机峰值、传动与制动补充", value=None, status=None)
                entries.append(e_unspec)
                cand["字段清单"].append(self._field(e_unspec, bad_val, "未指定", "说明"))
                res = contract.assess_design(cand, entries)
                self.assertEqual(res["状态"], "设计待澄清", f"不应归一化 {bad_val!r}")
                self.assertTrue(any("候选值须为 null（未指定）" in m for m in res["缺项"]))

        # 待核仍严格拒绝任何非 null 候选值
        cand_p, entries_p = _reply()
        cand_p["字段清单"][1]["候选值"] = "未指定"
        res_p = contract.assess_design(cand_p, entries_p)
        self.assertEqual(res_p["状态"], "设计待澄清")
        self.assertTrue(any("候选值须为 null（待核）" in m for m in res_p["缺项"]))

        # normalize_na=False 保持历史严格回放
        cand_h, entries_h = _reply()
        e_na = self._entry(15, "摆臂安装位置与臂长", value=None, status=None)
        entries_h.append(e_na)
        cand_h["字段清单"].append(self._field(e_na, "不适用", "不适用", "说明"))
        res_h = contract.assess_design(cand_h, entries_h, normalize_na=False)
        self.assertEqual(res_h["状态"], "设计待澄清")


if __name__ == "__main__":
    unittest.main()
