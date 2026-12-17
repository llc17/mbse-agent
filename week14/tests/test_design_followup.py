"""Offline checks for the split source-repair authorization and shared budget."""

from contextlib import redirect_stdout
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO, StringIO
import json
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import design_followup as followup
import design_generation as generation
import design_http
import design_review as review
import design_runtime
import source_repair
from design_request import json_bytes
from model_settings import MAX_OUTPUT_TOKENS, MIN_OUTPUT_TOKENS, MODEL, model_settings
from week14.tests.test_design_contract import _reply


class FeatureRequestSettingsTests(unittest.TestCase):
    class Captured(Exception):
        pass

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.project = Path(temporary.name)
        self.record_id, self.first_sha, self.design_id, self.manifest_id = (letter * 64 for letter in "abcd")
        self.version = {"输入记录": self.record_id, "请求SHA256": self.first_sha, "整车候选": {}}
        self.confirmed = {"设计版本": self.version}

    def assert_current(self, send, action):
        project, record, first, requested, body = send.call_args.args
        self.assertEqual((project, record, first, requested), (self.project, self.record_id, self.first_sha, action))
        self.assertEqual({key: body[key] for key in model_settings()}, model_settings())

    def test_design_correction_and_double_source(self):
        payload = json_bytes({**model_settings(), "messages": [{"role": "user", "content": "合成任务"}]})
        record = self.project / self.record_id
        with patch.object(design_runtime, "bound_request", return_value=(record, payload, [])), \
                patch.object(followup, "request", side_effect=self.Captured) as send:
            with self.assertRaises(self.Captured):
                followup.repair_design(self.project, record, self.first_sha, None, None, "发现一项输出缺口")
            self.assert_current(send, "整车设计纠错")
        with patch.object(generation, "load_confirmed_design", return_value=self.confirmed), \
                patch.object(generation, "mapping", return_value=("合成任务", {})), \
                patch.object(generation, "request", side_effect=self.Captured) as send:
            with self.assertRaises(self.Captured):
                generation.generate(self.project, self.design_id)
            self.assert_current(send, "双源码生成")

    def test_each_source_revision(self):
        manifest = {"design_sha256": self.design_id, "model_name": "Synthetic"}
        grant = {"设计SHA256": self.design_id, "失败清单SHA256": self.manifest_id}
        report = {"languages": {lang: {"status": "FAIL", "issues": ["synthetic"]} for lang in ("sysml", "modelica")}}
        with patch.object(source_repair, "load_confirmed_design", return_value=self.confirmed), \
                patch.object(source_repair, "object_at", return_value=grant), \
                patch.object(source_repair, "bound_sources", return_value=(manifest, self.manifest_id, {})), \
                patch.object(source_repair, "check_pair", return_value=(report, None)), \
                patch.object(source_repair, "save_language", return_value=(b"", {"check": {"status": "PASS"}})), \
                patch.object(source_repair, "mapping", return_value=("合成任务", {})):
            for action, language in followup.SOURCE_REPAIRS.items():
                replies = [None] if language == "sysml" else [(b"", None), None]
                with self.subTest(language=language), \
                        patch.object(source_repair, "recorded_language", side_effect=replies), \
                        patch.object(source_repair, "request", side_effect=self.Captured) as send:
                    with self.assertRaises(self.Captured):
                        source_repair.correct_source(self.project, self.design_id, language)
                    self.assert_current(send, action)

    def test_component_assembly(self):
        import component_assembly as assembly

        library = self.project / assembly.LIBRARY
        library.write_bytes(b"synthetic library")
        probe = {"library_sha256": sha256(library.read_bytes()).hexdigest()}
        permission = {"设计SHA256": self.design_id, "输入token": 20000, "失败ModelicaSHA256": "e" * 64,
                      "SysMLSHA256": "f" * 64}
        with patch.object(assembly, "MODULES", self.project), patch.object(assembly, "grant", return_value=permission), \
                patch.object(assembly, "probe_pass", return_value=probe), \
                patch.object(assembly, "load_confirmed_design", return_value=self.confirmed), \
                patch.object(assembly, "mapping", return_value=("合成任务", {})), \
                patch.object(assembly, "preserved_sysml", return_value=(b"synthetic", {})), \
                patch.object(assembly, "product_reply", return_value=None), \
                patch.object(assembly, "public_requirements", return_value={}), \
                patch.object(assembly, "check_source", return_value={"status": "PASS"}), \
                patch.object(assembly, "request", side_effect=self.Captured) as send:
            with self.assertRaises(self.Captured):
                assembly.assemble(self.project, self.design_id)
            self.assert_current(send, assembly.ACTION)


class SourceRepairBudgetTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.project = Path(temporary.name) / "offline"
        self.grants = self.project / "执行授权"
        self.grants.mkdir(parents=True)
        self.record = "a" * 64
        self.first_sha = "b" * 64
        now = datetime.now(timezone.utc)
        self.deadline = (now + timedelta(hours=1)).isoformat()
        self.limits = {
            "状态": "已批准", "项目": self.project.name, "模型": MODEL, "编号": "test-only",
            "开始UTC": (now - timedelta(hours=1)).isoformat(),
            "截止UTC": self.deadline, "请求次数": 8, "输入token": 384000, "输出token": 8 * MAX_OUTPUT_TOKENS,
            "费用USD": 16, "单次输入": 96000, "单次输出": MAX_OUTPUT_TOKENS,
            "请求超时秒": 600, "纠错轮数": 2, "纠错请求次数": 2,
        }
        self.first = {
            "动作": design_http.ACTION, "状态": "已批准", "项目": self.project.name,
            "输入记录": self.record, "请求SHA256": self.first_sha, "模型": MODEL,
            "分配请求数": 1, "共享预算编号": "test-only", "用户批准记录": "离线测试",
            "截止UTC": self.deadline, "输入上限": 96000, "输出上限": MAX_OUTPUT_TOKENS,
            "输入单价USD每百万": 1.0, "输出单价USD每百万": 4.0, "请求超时秒": 600,
        }
        self.grant = {
            "状态": "已批准", "项目": self.project.name, "用户批准记录": "离线测试", "共享预算编号": "test-only",
            "设计SHA256": "c" * 64, "失败清单SHA256": "d" * 64, "截止UTC": self.deadline,
            "轮数": 1, "请求次数": 2, "输入token": 120000, "输出token": 2 * MAX_OUTPUT_TOKENS,
            "费用USD": "3.0", "模型": MODEL, "语言顺序": ["sysml", "modelica"],
        }
        self.write(self.grants / "共享预算.json", self.limits)
        self.write(self.grants / "首次设计.json", self.first)
        self.write(self.grants / "双源码纠错.json", self.grant)
        for index, action in enumerate([design_http.ACTION, "整车设计纠错", "整车设计纠错", "双源码生成"]):
            name = f"后续-{index:02}" if index else action
            slot = self.project / "执行记录" / name
            digest = str(index) * 64 if index else self.first_sha
            self.write(slot / "启动.json", {"动作": action, "请求SHA256": digest,
                                       "启动UTC": now.isoformat(), "执行授权": dict(self.first, 动作=action),
                                       "共享预算": self.limits})
            raw = self.write(slot / "响应" / "原始回复.json", self.reply())
            self.write(slot / "响应" / "HTTP.json", {"请求SHA256": digest, "HTTP状态": 200,
                                                    "原始回复SHA256": sha256(raw).hexdigest()})

    @staticmethod
    def write(path, obj):
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = json.dumps(obj, ensure_ascii=False).encode()
        path.write_bytes(raw)
        return raw

    @staticmethod
    def reply(prompt=15000, output=8000, finish="stop"):
        return {"id": "offline-receipt", "usage": {"prompt_tokens": prompt, "completion_tokens": output},
                "choices": [{"finish_reason": finish}]}

    def request(self, action, *, size=0, design=None):
        content = {"action": action, "design_sha256": design or self.grant["设计SHA256"],
                   "failed_manifest_sha256": self.grant["失败清单SHA256"], "source": "x" * size}
        body = {**model_settings(), "messages": [{"role": "user", "content": json.dumps(content)}]}
        return followup.request(self.project, self.record, self.first_sha, action, body)

    @staticmethod
    def offline_worker(args, *, input, **kwargs):
        with patch.object(design_http.sys, "stdin", SimpleNamespace(buffer=BytesIO(input))):
            design_http.worker(Path(args[-1]))
        return CompletedProcess(args, 0)

    def test_split_repair_after_original_two_corrections(self):
        with patch.object(design_http, "HTTPSConnection") as service, patch.object(design_http, "api_key"), \
                patch.object(followup, "api_key"), patch.object(followup.subprocess, "run",
                                                               side_effect=self.offline_worker) as launch:
            reply = service.return_value.getresponse.return_value
            reply.status = 200
            reply.read.return_value = json.dumps(self.reply()).encode()
            with self.assertRaisesRegex(ValueError, "纠错或 token 预算不足"):
                self.request("整车设计纠错")
            with self.assertRaisesRegex(ValueError, "顺序"):
                self.request("Modelica源码纠错")
            first = self.request("SysML源码纠错")
            self.assertEqual(self.request("SysML源码纠错"), first)
            with self.assertRaisesRegex(ValueError, "只请求一次"):
                self.request("SysML源码纠错", size=1)
            self.request("Modelica源码纠错")
            self.assertEqual(launch.call_count, 2)
            for call in service.return_value.request.call_args_list:
                payload = json.loads(call.args[2])
                self.assertEqual({key: payload[key] for key in model_settings()}, model_settings())
        audit = followup.audit(self.project)
        self.assertEqual(audit["累计"]["请求"], 6)
        self.assertEqual(audit["累计"]["纠错轮数"], 3)
        self.assertEqual(audit["累计"]["纠错请求次数"], 4)
        self.assertEqual(audit["累计"]["源码纠错轮数"], 1)
        self.assertEqual(audit["累计"]["源码纠错请求次数"], 2)
        self.assertEqual(audit["调用"][-1]["补充授权"], self.grant)

    def test_cumulative_measured_plus_reserved_token(self):
        with patch.object(design_http, "HTTPSConnection") as service, patch.object(design_http, "api_key"), \
                patch.object(followup, "api_key"), patch.object(followup.subprocess, "run",
                                                               side_effect=self.offline_worker) as launch:
            reply = service.return_value.getresponse.return_value
            reply.status = 200
            reply.read.return_value = json.dumps(self.reply(prompt=80000, output=16000)).encode()
            self.request("SysML源码纠错", size=90000)
            with self.assertRaisesRegex(ValueError, "补充预算不足"):
                self.request("Modelica源码纠错", size=41000)
            launch.assert_called_once()

    def test_supplemental_fee_caps_measured_plus_reserved(self):
        self.first["输入单价USD每百万"] = 2.0
        self.write(self.grants / "首次设计.json", self.first)
        marker = self.project / "执行记录" / design_http.ACTION / "启动.json"
        first_launch = json.loads(marker.read_bytes())
        self.write(marker, dict(first_launch, 执行授权=self.first))
        self.grant["费用USD"] = "1.8"
        self.write(self.grants / "双源码纠错.json", self.grant)
        with patch.object(design_http, "HTTPSConnection") as service, patch.object(design_http, "api_key"), \
                patch.object(followup, "api_key"), patch.object(followup.subprocess, "run",
                                                               side_effect=self.offline_worker) as launch:
            reply = service.return_value.getresponse.return_value
            reply.status = 200
            reply.read.return_value = json.dumps(self.reply(prompt=80000, output=16000)).encode()
            self.request("SysML源码纠错", size=90000)
            with self.assertRaisesRegex(ValueError, "费用超过"):
                self.request("Modelica源码纠错", size=20000)
            launch.assert_called_once()

    def test_unknown_receipt_blocks_resend_and_second_language(self):
        with patch.object(followup, "api_key"), patch.object(followup.subprocess, "run",
                side_effect=TimeoutExpired("offline", 5)) as launch:
            with self.assertRaisesRegex(ValueError, "完整的传输回执"):
                self.request("SysML源码纠错")
            for action in ("SysML源码纠错", "Modelica源码纠错"):
                with self.subTest(action=action), self.assertRaisesRegex(ValueError, "回执未明"):
                    self.request(action)
            launch.assert_called_once()

    def test_grant_binding_and_window_block_before_credentials(self):
        with patch.object(followup, "api_key") as key:
            with self.assertRaisesRegex(ValueError, "设计或失败清单"):
                self.request("SysML源码纠错", design="e" * 64)
            self.grant["截止UTC"] = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
            self.write(self.grants / "双源码纠错.json", self.grant)
            with self.assertRaisesRegex(ValueError, "超出原执行窗口"):
                self.request("SysML源码纠错")
            key.assert_not_called()

    def test_old_shared_and_source_repair_grants_cannot_pay_for_flash(self):
        with patch.object(followup, "api_key") as key, patch.object(followup.subprocess, "run") as launch:
            self.write(self.grants / "共享预算.json", dict(self.limits, 单次输出=16000))
            with self.assertRaisesRegex(ValueError, "首次请求与当前预算授权不符"):
                self.request("双源码生成")
            marker = self.project / "执行记录" / design_http.ACTION / "启动.json"
            self.write(marker, dict(json.loads(marker.read_bytes()), 共享预算=dict(self.limits, 单次输出=16000)))
            with self.assertRaisesRegex(ValueError, "token 预算不足"):
                self.request("双源码生成")
            self.write(self.grants / "共享预算.json", self.limits)
            self.write(self.grants / "双源码纠错.json", dict(self.grant, 模型="deepseek-v4-pro", 输出token=32000))
            with self.assertRaisesRegex(ValueError, "补充授权与已批准"):
                self.request("SysML源码纠错")
            key.assert_not_called()
            launch.assert_not_called()


class StatefulWorkingMemoryTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.project = Path(temporary.name) / "记忆测试项目"
        self.project.mkdir()
        self.record_id = "1" * 64
        self.record = self.project / "读表记录" / self.record_id
        self.candidate, self.entries = _reply()
        self.base_messages = [
            {"role": "system", "content": "系统规则原文（不可变前缀）"},
            {"role": "user", "content": json.dumps({"任务需求.txt": "合成任务", "规格填写.xlsx": self.entries}, ensure_ascii=False)},
        ]
        self.first_payload = json_bytes({**model_settings(), "messages": deepcopy(self.base_messages)})
        self.first_sha = sha256(self.first_payload).hexdigest()
        self.preview = self.record / f"预览-{self.first_sha}"
        self.preview.mkdir(parents=True)
        (self.preview / "待发请求.json").write_bytes(self.first_payload)

    def _record_slot(self, slot_name, *, raw_bytes, issue=None, req_sha=None):
        slot = self.project / "执行记录" / slot_name
        resp = slot / "响应"
        resp.mkdir(parents=True, exist_ok=True)
        digest = req_sha or (self.first_sha if slot_name == design_http.ACTION else sha256(slot_name.encode()).hexdigest())
        launch = {
            "动作": design_http.ACTION if slot_name == design_http.ACTION else "整车设计纠错",
            "输入记录": self.record_id,
            "请求SHA256": digest,
            "启动UTC": datetime.now(timezone.utc).isoformat(),
            "执行授权": {"状态": "已批准"},
        }
        if slot_name != design_http.ACTION:
            launch["原始请求SHA256"] = self.first_sha
        if issue is not None:
            launch["纠错说明"] = issue
        (slot / "启动.json").write_bytes(json_bytes(launch))
        (resp / "原始回复.json").write_bytes(raw_bytes)
        (resp / "HTTP.json").write_bytes(json_bytes({
            "请求SHA256": digest,
            "HTTP状态": 200,
            "原始回复SHA256": sha256(raw_bytes).hexdigest(),
        }))
        return slot

    def _make_raw(self, content, *, finish="stop", msg_id="m1"):
        return json_bytes({
            "id": msg_id,
            "model": MODEL,
            "usage": {"prompt_tokens": 5000, "completion_tokens": 2000},
            "choices": [{"finish_reason": finish, "message": {"role": "assistant", "content": content}}],
        })

    def test_multi_round_working_memory_alternation_prefix_cache_and_history_retention(self):
        # Round 1: 首次整车设计 produces a valid draft with 1 blocking issue
        draft1 = deepcopy(self.candidate)
        draft1["需澄清事项"] = [{"事项": "请确认底座厚度", "影响": "影响质心估算"}]
        raw1 = self._make_raw(json.dumps(draft1, ensure_ascii=False), msg_id="round-1")
        with redirect_stdout(StringIO()):
            rc1 = design_runtime.save_completion(self.preview, raw1, self.entries, fixture=False, slot_name=design_http.ACTION)
        self.assertEqual(rc1, 2)
        self._record_slot(design_http.ACTION, raw_bytes=raw1)

        # Round 2: correct-design with normal --issue (NOT starting with "复核整车设计")
        draft2 = deepcopy(self.candidate)
        draft2["任务摘要"] = "已补充底座厚度 20 mm，保留其余全部参数。"
        raw2 = self._make_raw(json.dumps(draft2, ensure_ascii=False), msg_id="round-2")
        captured = []

        def fake_request(project, record_id, first_sha, action, body, *, metadata=None):
            captured.append((deepcopy(body), deepcopy(metadata)))
            slot = self._record_slot(f"后续-{len(captured):02d}", raw_bytes=raw2 if len(captured) == 1 else raw3,
                                     issue=(metadata or {}).get("纠错说明"))
            return (raw2 if len(captured) == 1 else raw3), slot

        draft3 = deepcopy(draft2)
        draft3["任务摘要"] = "已补充底座厚度 20 mm，并将观测频率调优。"
        raw3 = self._make_raw(json.dumps(draft3, ensure_ascii=False), msg_id="round-3")

        with patch.object(design_runtime, "bound_request", return_value=(self.preview, self.first_payload, self.entries)), \
                patch.object(followup, "request", side_effect=fake_request):
            with redirect_stdout(StringIO()):
                rc2 = followup.repair_design(self.project, self.record, self.first_sha, None, None, "底座厚度按 20 mm 定案")
            self.assertEqual(rc2, 0)
            with redirect_stdout(StringIO()):
                rc3 = followup.repair_design(self.project, self.record, self.first_sha, None, None, "复核整车设计并补充观测说明")
            self.assertEqual(rc3, 0)

        # Check Round 2 outgoing body
        body2, meta2 = captured[0]
        self.assertEqual([m["role"] for m in body2["messages"]], ["system", "user", "assistant", "user"])
        # Byte-for-byte identical prefix for DeepSeek cache hit
        self.assertEqual(body2["messages"][:2], self.base_messages)
        self.assertEqual(json.loads(body2["messages"][2]["content"]), draft1)
        self.assertIn("底座厚度按 20 mm 定案", body2["messages"][3]["content"])
        self.assertIn("请确认底座厚度", body2["messages"][3]["content"])
        self.assertIn("待核", body2["messages"][3]["content"])
        self.assertIn("误清空已有候选值", body2["messages"][3]["content"])
        self.assertEqual(meta2["纠错说明"], "底座厚度按 20 mm 定案")
        self.assertEqual(meta2["基准回复登记"], design_http.ACTION)
        self.assertIsNotNone(meta2["基准草案SHA256"])

        # Check Round 3 outgoing body: builds on draft2, keeps strict alternation, retains Round 2 history issue & row draft
        body3, meta3 = captured[1]
        self.assertEqual([m["role"] for m in body3["messages"]], ["system", "user", "assistant", "user"])
        self.assertEqual(body3["messages"][:2], self.base_messages)
        self.assertEqual(json.loads(body3["messages"][2]["content"]), draft2)
        self.assertIn("底座厚度按 20 mm 定案", body3["messages"][3]["content"])
        self.assertIn("行引用草案：", body3["messages"][3]["content"])
        self.assertEqual(meta3["基准回复登记"], "后续-01")

        # Verify 读回结果.json recorded 调用登记 & 基准草案SHA256
        reports = [json.loads((d / "读回结果.json").read_bytes()) for d in self.preview.glob("核查-*")]
        r3_reports = [r for r in reports if r.get("调用登记") == "后续-02"]
        self.assertEqual(len(r3_reports), 1)
        self.assertEqual(r3_reports[0]["基准草案SHA256"], meta3["基准草案SHA256"])

    def test_truncation_and_parse_failure_rollback_to_last_valid_draft(self):
        # Round 1: valid draft with 1 pending issue
        draft1 = deepcopy(self.candidate)
        draft1["需澄清事项"] = [{"事项": "缺轴位说明", "影响": "影响几何"}]
        raw1 = self._make_raw(json.dumps(draft1, ensure_ascii=False), msg_id="r1-valid")
        with redirect_stdout(StringIO()):
            self.assertEqual(design_runtime.save_completion(self.preview, raw1, self.entries, fixture=False), 2)
        self._record_slot(design_http.ACTION, raw_bytes=raw1)

        # Round 2 (后续-01): truncated response (finish_reason="length", no 设计草案.json)
        raw2_trunc = self._make_raw('{"任务摘要": "被截断的半截JSON', finish="length", msg_id="r2-trunc")
        with redirect_stdout(StringIO()):
            self.assertEqual(
                design_runtime.save_completion(self.preview, raw2_trunc, self.entries, fixture=False, slot_name="后续-01"),
                1,
            )
        self._record_slot("后续-01", raw_bytes=raw2_trunc, issue="补齐轴位说明并清空需澄清事项")

        ctx = followup.load_revision_context(self.project, self.record_id, self.first_sha, self.preview, self.entries)
        self.assertEqual(ctx["base_draft"], draft1)
        self.assertEqual(ctx["base_slot"], design_http.ACTION)
        self.assertEqual(len(ctx["failed_rounds"]), 1)
        self.assertEqual(ctx["failed_rounds"][0]["登记"], "后续-01")
        self.assertEqual(ctx["failed_rounds"][0]["结束原因"], "length")
        self.assertEqual(ctx["failed_rounds"][0]["未落地纠错说明"], "补齐轴位说明并清空需澄清事项")

        # Round 3: repair_design rolls back to draft1 and injects failure reason + unapplied issue + base issue
        captured = []
        raw3 = self._make_raw(json.dumps(self.candidate, ensure_ascii=False), msg_id="r3-ok")

        def fake_request(project, record_id, first_sha, action, body, *, metadata=None):
            captured.append((deepcopy(body), deepcopy(metadata)))
            slot = self._record_slot("后续-02", raw_bytes=raw3, issue=(metadata or {}).get("纠错说明"))
            return raw3, slot

        with patch.object(design_runtime, "bound_request", return_value=(self.preview, self.first_payload, self.entries)), \
                patch.object(followup, "request", side_effect=fake_request):
            with redirect_stdout(StringIO()):
                rc = followup.repair_design(self.project, self.record, self.first_sha, None, None, "使用紧凑格式重新输出完整JSON")
        self.assertEqual(rc, 0)
        body3, meta3 = captured[0]
        self.assertEqual([m["role"] for m in body3["messages"]], ["system", "user", "assistant", "user"])
        self.assertEqual(json.loads(body3["messages"][2]["content"]), draft1)
        prompt = body3["messages"][3]["content"]
        self.assertIn("回溯", prompt)
        self.assertIn("length", prompt)
        self.assertIn("补齐轴位说明并清空需澄清事项", prompt)
        self.assertIn("缺轴位说明", prompt)
        self.assertEqual(meta3["基准回复登记"], design_http.ACTION)

    def test_small_budget_adaptive_max_tokens_in_repair_design(self):
        # Set up tight shared budget (US$0.25) with prior spent call in 首次整车设计
        grants = self.project / "执行授权"
        grants.mkdir(parents=True)
        now = datetime.now(timezone.utc)
        deadline = (now + timedelta(hours=1)).isoformat()
        limits = {
            "状态": "已批准", "项目": self.project.name, "模型": MODEL, "编号": "small-followup",
            "开始UTC": (now - timedelta(minutes=10)).isoformat(), "截止UTC": deadline,
            "请求次数": 4, "输入token": 400000, "输出token": 4 * MAX_OUTPUT_TOKENS,
            "单次输入": 100000, "单次输出": MAX_OUTPUT_TOKENS,
            "请求超时秒": 600, "纠错轮数": 3, "纠错请求次数": 3,
            "费用USD": "0.25", "输入单价USD每百万": "0.30", "输出单价USD每百万": "1.20",
        }
        first_auth = {
            "动作": design_http.ACTION, "状态": "已批准", "项目": self.project.name,
            "输入记录": self.record_id, "请求SHA256": self.first_sha, "模型": MODEL,
            "分配请求数": 1, "共享预算编号": "small-followup", "用户批准记录": "离线测试",
            "截止UTC": deadline, "输入上限": 100000, "输出上限": MAX_OUTPUT_TOKENS,
            "输入单价USD每百万": "0.30", "输出单价USD每百万": "1.20",
            "分配金额USD": "0.25", "请求超时秒": 600,
        }
        (grants / "共享预算.json").write_bytes(json_bytes(limits))
        (grants / "首次设计.json").write_bytes(json_bytes(first_auth))

        # Record 首次整车设计 with real usage (prompt=10000, completion=50000 -> ~$0.063 spent, leaving ~$0.187)
        slot0 = self.project / "执行记录" / design_http.ACTION
        (slot0 / "响应").mkdir(parents=True)
        raw1 = json_bytes({
            "id": "first-spent", "model": MODEL,
            "usage": {"prompt_tokens": 10000, "completion_tokens": 50000},
            "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": json.dumps(self.candidate, ensure_ascii=False)}}],
        })
        (slot0 / "启动.json").write_bytes(json_bytes({
            "动作": design_http.ACTION, "输入记录": self.record_id, "请求SHA256": self.first_sha,
            "启动UTC": now.isoformat(), "执行授权": first_auth, "共享预算": limits,
        }))
        (slot0 / "响应" / "原始回复.json").write_bytes(raw1)
        (slot0 / "响应" / "HTTP.json").write_bytes(json_bytes({
            "请求SHA256": self.first_sha, "HTTP状态": 200, "原始回复SHA256": sha256(raw1).hexdigest(),
        }))

        raw2 = self._make_raw(json.dumps(self.candidate, ensure_ascii=False), msg_id="r2-small")

        def offline_worker(args, *, input, **kwargs):
            with patch.object(design_http.sys, "stdin", SimpleNamespace(buffer=BytesIO(input))):
                design_http.worker(Path(args[-1]))
            return CompletedProcess(args, 0)

        with patch.object(design_runtime, "bound_request", return_value=(self.preview, self.first_payload, self.entries)), \
                patch.object(design_http, "HTTPSConnection") as service, \
                patch.object(design_http, "api_key", return_value="dummy"), \
                patch.object(followup, "api_key", return_value="dummy"), \
                patch.object(followup.subprocess, "run", side_effect=offline_worker):
            reply = service.return_value.getresponse.return_value
            reply.status = 200
            reply.getheader.return_value = "application/json"
            reply.read.return_value = raw2
            with redirect_stdout(StringIO()):
                rc = followup.repair_design(self.project, self.record, self.first_sha, None, None, "微调描述")
        self.assertEqual(rc, 0)
        sent_body = json.loads(service.return_value.request.call_args.args[2])
        self.assertGreaterEqual(sent_body["max_tokens"], MIN_OUTPUT_TOKENS)
        self.assertLess(sent_body["max_tokens"], MAX_OUTPUT_TOKENS)
        self.assertEqual(sent_body.get("response_format"), {"type": "json_object"})
        launch1 = json.loads((self.project / "执行记录" / "后续-01" / "启动.json").read_bytes())
        self.assertEqual(launch1["纠错说明"], "微调描述")
        self.assertEqual(launch1["基准回复登记"], design_http.ACTION)

    def test_m5_p1_2_p1_3_followup_pre_connect_cleanup_and_response_format(self):
        import socket
        from subprocess import CalledProcessError

        grants = self.project / "执行授权"
        grants.mkdir(parents=True)
        now = datetime.now(timezone.utc)
        deadline = (now + timedelta(hours=1)).isoformat()
        limits = {
            "状态": "已批准", "项目": self.project.name, "模型": MODEL, "编号": "m5-followup-net",
            "开始UTC": (now - timedelta(minutes=10)).isoformat(), "截止UTC": deadline,
            "请求次数": 4, "输入token": 400000, "输出token": 4 * 131072,
            "单次输入": 100000, "单次输出": 131072,
            "请求超时秒": 600, "纠错轮数": 3, "纠错请求次数": 3,
            "费用USD": "0.60", "输入单价USD每百万": "0.30", "输出单价USD每百万": "1.20",
        }
        # 故意构造不含 response_format 的旧预览 payload，验证 repair_design 仍显式写入 response_format=json_object
        first_no_rf = json_bytes({
            **model_settings(MODEL, max_tokens=131072),
            "messages": json.loads(self.first_payload)["messages"],
        })
        first_sha = sha256(first_no_rf).hexdigest()
        first_auth = {
            "动作": design_http.ACTION, "状态": "已批准", "项目": self.project.name,
            "输入记录": self.record_id, "请求SHA256": first_sha, "模型": MODEL,
            "分配请求数": 1, "共享预算编号": "m5-followup-net", "用户批准记录": "离线测试",
            "截止UTC": deadline, "输入上限": 20000, "输出上限": 131072,
            "输入单价USD每百万": "0.30", "输出单价USD每百万": "1.20",
            "分配金额USD": "0.60", "请求超时秒": 600,
        }
        (grants / "共享预算.json").write_bytes(json_bytes(limits))
        (grants / "首次设计.json").write_bytes(json_bytes(first_auth))

        slot0 = self.project / "执行记录" / design_http.ACTION
        (slot0 / "响应").mkdir(parents=True)
        raw1 = self._make_raw(json.dumps(self.candidate, ensure_ascii=False), msg_id="m5-r1")
        (slot0 / "启动.json").write_bytes(json_bytes({
            "动作": design_http.ACTION, "输入记录": self.record_id, "请求SHA256": first_sha,
            "启动UTC": now.isoformat(), "执行授权": first_auth, "共享预算": limits,
        }))
        (slot0 / "响应" / "原始回复.json").write_bytes(raw1)
        (slot0 / "响应" / "HTTP.json").write_bytes(json_bytes({
            "请求SHA256": first_sha, "HTTP状态": 200, "原始回复SHA256": sha256(raw1).hexdigest(),
        }))

        # 1. 本地建连失败（socket.gaierror）须清理未外发 后续-01 且不锁死账本
        def pre_connect_fail_worker(args, *, input, **kwargs):
            try:
                with patch.object(design_http.sys, "stdin", SimpleNamespace(buffer=BytesIO(input))):
                    design_http.worker(Path(args[-1]))
            except design_http.PreConnectError:
                raise CalledProcessError(design_http.PRE_CONNECT_EXIT_CODE, args)
            return CompletedProcess(args, 0)

        with patch.object(design_runtime, "bound_request", return_value=(self.preview, first_no_rf, self.entries)), \
                patch.object(design_http, "HTTPSConnection") as service, \
                patch.object(design_http, "api_key", return_value="dummy"), \
                patch.object(followup, "api_key", return_value="dummy"), \
                patch.object(followup.subprocess, "run", side_effect=pre_connect_fail_worker):
            service.return_value.connect.side_effect = socket.gaierror(11001, "getaddrinfo failed")
            with self.assertRaisesRegex(ValueError, "本地建连失败.*gaierror"):
                followup.repair_design(self.project, self.record, first_sha, None, None, "修正字段映射")
        self.assertFalse((self.project / "执行记录" / "后续-01").exists())
        self.assertEqual(followup.usage(self.project)["请求"], 1)

        # 2. 建连恢复后重试：正常使用 后续-01 且出站请求体携带 response_format=json_object
        raw2 = self._make_raw(json.dumps(self.candidate, ensure_ascii=False), msg_id="m5-r2")

        def ok_worker(args, *, input, **kwargs):
            with patch.object(design_http.sys, "stdin", SimpleNamespace(buffer=BytesIO(input))):
                design_http.worker(Path(args[-1]))
            return CompletedProcess(args, 0)

        with patch.object(design_runtime, "bound_request", return_value=(self.preview, first_no_rf, self.entries)), \
                patch.object(design_http, "HTTPSConnection") as service, \
                patch.object(design_http, "api_key", return_value="dummy"), \
                patch.object(followup, "api_key", return_value="dummy"), \
                patch.object(followup.subprocess, "run", side_effect=ok_worker):
            reply = service.return_value.getresponse.return_value
            reply.status = 200
            reply.getheader.return_value = "application/json"
            reply.read.return_value = raw2
            with redirect_stdout(StringIO()):
                rc = followup.repair_design(self.project, self.record, first_sha, None, None, "修正字段映射")
        self.assertEqual(rc, 0)
        sent_body = json.loads(service.return_value.request.call_args.args[2])
        self.assertEqual(sent_body.get("response_format"), {"type": "json_object"})
        self.assertTrue((self.project / "执行记录" / "后续-01" / "响应" / "HTTP.json").is_file())

        # 3. 建连后中途断流须保留 后续-02 并锁死后续请求
        def post_connect_fail_worker(args, *, input, **kwargs):
            try:
                with patch.object(design_http.sys, "stdin", SimpleNamespace(buffer=BytesIO(input))):
                    design_http.worker(Path(args[-1]))
            except OSError:
                raise CalledProcessError(1, args)
            return CompletedProcess(args, 0)

        with patch.object(design_runtime, "bound_request", return_value=(self.preview, first_no_rf, self.entries)), \
                patch.object(design_http, "HTTPSConnection") as service, \
                patch.object(design_http, "api_key", return_value="dummy"), \
                patch.object(followup, "api_key", return_value="dummy"), \
                patch.object(followup.subprocess, "run", side_effect=post_connect_fail_worker):
            service.return_value.getresponse.side_effect = ConnectionResetError(10054, "stream reset")
            with self.assertRaisesRegex(ValueError, "未取得完整的传输回执.*ConnectionResetError"):
                followup.repair_design(self.project, self.record, first_sha, None, None, "二次修订")
        self.assertTrue((self.project / "执行记录" / "后续-02" / "启动.json").is_file())
        with patch.object(design_runtime, "bound_request", return_value=(self.preview, first_no_rf, self.entries)), \
                patch.object(followup, "api_key", return_value="dummy"):
            with self.assertRaisesRegex(ValueError, "已有请求回执未明"):
                followup.repair_design(self.project, self.record, first_sha, None, None, "三次修订")

    def test_unconfirmed_review_version_used_when_current_and_skipped_when_stale(self):
        import sqlite3

        # Round 1: 首次整车设计
        draft1 = deepcopy(self.candidate)
        raw1 = self._make_raw(json.dumps(draft1, ensure_ascii=False), msg_id="rev-r1")
        with redirect_stdout(StringIO()):
            self.assertEqual(design_runtime.save_completion(self.preview, raw1, self.entries, fixture=False), 0)
        self._record_slot(design_http.ACTION, raw_bytes=raw1)

        # Simulate an unconfirmed current_version in 设计审阅/版本状态.sqlite3 (e.g., after `v13 revise` added an observation)
        revised_cand = deepcopy(draft1)
        revised_cand["任务摘要"] = "未确认审阅版含用户增列观测"
        ver_obj = {
            "项目": self.project.name,
            "输入记录": self.record_id,
            "请求SHA256": self.first_sha,
            "回复登记": design_http.ACTION,
            "整车候选": revised_cand,
        }
        ver_bytes = json_bytes(ver_obj)
        ver_id = sha256(ver_bytes).hexdigest()
        rev_dir = self.project / "设计审阅"
        ver_folder = rev_dir / f"方案-{ver_id}"
        ver_folder.mkdir(parents=True)
        (ver_folder / "设计版本.json").write_bytes(ver_bytes)
        conn = sqlite3.connect(rev_dir / "版本状态.sqlite3")
        conn.execute("CREATE TABLE current_version (singleton INTEGER PRIMARY KEY CHECK(singleton = 1), digest TEXT NOT NULL)")
        conn.execute("INSERT INTO current_version VALUES (1, ?)", (ver_id,))
        conn.commit()
        conn.close()

        # When 首次整车设计 is latest valid slot, unconfirmed review version (order 0 >= 0) wins as base_draft
        ctx1 = followup.load_revision_context(self.project, self.record_id, self.first_sha, self.preview, self.entries)
        self.assertEqual(ctx1["base_draft"], revised_cand)
        self.assertIn("未确认审阅版", ctx1["base_source"])

        # Once a newer valid 后续-01 slot exists (order 1 > 0), stale review version must NOT shadow 后续-01
        draft2 = deepcopy(self.candidate)
        draft2["任务摘要"] = "后续-01 最新有效草案"
        raw2 = self._make_raw(json.dumps(draft2, ensure_ascii=False), msg_id="rev-r2")
        with redirect_stdout(StringIO()):
            self.assertEqual(design_runtime.save_completion(self.preview, raw2, self.entries, fixture=False, slot_name="后续-01"), 0)
        self._record_slot("后续-01", raw_bytes=raw2, issue="更新任务摘要")

        ctx2 = followup.load_revision_context(self.project, self.record_id, self.first_sha, self.preview, self.entries)
        self.assertEqual(ctx2["base_draft"], draft2)
        self.assertEqual(ctx2["base_slot"], "后续-01")


class SharedBudgetSourceRepairTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.project = Path(temporary.name) / "共享预算源码修复"
        self.project.mkdir()
        self.record_id = "1" * 64
        self.first_sha = "2" * 64
        self.design_id = "3" * 64

        self.candidate = {
            "字段清单": [
                {"字段名": "已知车辆质量", "候选值": 50.0, "单位": "kg", "来源类别": "用户给定"},
                {"字段名": "连续台阶数", "候选值": 4, "单位": "级", "来源类别": "用户给定"},
                {"字段名": "台阶高度", "候选值": 180, "单位": "mm", "来源类别": "用户给定"},
            ],
            "所需观测": [{"编号": "O1"}, {"编号": "O2"}],
            "整车设计": {
                "部件": [
                    {"编号": "P1", "名称": "车架", "数量": 1, "安装位置": "主体"},
                    {"编号": "P2", "名称": "驱动轮", "数量": 2, "安装位置": "轮轴"},
                ],
                "连接": [
                    {"编号": "J1", "端点": ["P1", "P2"], "端点端口": ["axle", "hub"],
                     "关节类型": "转动副", "转轴与自由度": "绕y轴", "驱动与反作用": "驱动至P1"},
                ],
            },
        }
        self.version = {
            "输入记录": self.record_id,
            "请求SHA256": self.first_sha,
            "整车候选": self.candidate,
        }
        self.requirements = {
            "design_sha256": self.design_id,
            "input_sha256": self.record_id,
            "mapping_schema": "confirmed_generic_v1",
            "parameters": {"vehicleMass": 50.0, "stepCount": 4, "stepRise": 0.18},
            "outputs": list(generation.GENERIC_CORE_OUTPUTS),
            "optional_outputs": [],
            "stop_time_s": 60.0,
            "output_interval_s": 0.01,
            "intervals": 6000,
            "tolerance": 1e-5,
            "max_step_s": 0.002,
            "model_notes": "通用独立模型",
        }
        from sysml_connections import build_sysml_skeleton
        self.valid_sysml = build_sysml_skeleton(self.candidate, self.requirements["parameters"]).encode("utf-8")

        self.valid_mo = (
            "model GenericClimber\n"
            "  parameter Real vehicleMass = 50.0;\n"
            "  parameter Integer stepCount = 4;\n"
            "  parameter Real stepRise = 0.18;\n"
            "  Real x(start=0.0, fixed=true);\n"
            "  Real vx(start=0.0, fixed=true);\n"
            "  Real z(start=0.1, fixed=true);\n"
            "  Real vz(start=0.0, fixed=true);\n"
            "  Real theta(start=0.0, fixed=true);\n"
            "  Real omega(start=0.0, fixed=true);\n"
            "  Real q[2](each start=0.0, each fixed=true);\n"
            "  Real xBody;\n"
            "  Real zBody;\n"
            "  Real pitch;\n"
            "  Real mechanicalEnergy;\n"
            "  Real driveWork(start=0.0, fixed=true);\n"
            "  Real dissipatedEnergy(start=0.0, fixed=true);\n"
            "  Real energyResidualRatio;\n"
            "equation\n"
            "  der(x) = vx;\n"
            "  vehicleMass * der(vx) = 10.0 - 0.5 * vx;\n"
            "  der(z) = vz;\n"
            "  vehicleMass * der(vz) = -vehicleMass * 9.81 + 500.0 * max(0.0, 0.1 + stepRise * stepCount * 0.01 - z);\n"
            "  der(theta) = omega;\n"
            "  der(omega) = -0.2 * theta - 0.1 * omega;\n"
            "  der(q[1]) = vx;\n"
            "  der(q[2]) = vz;\n"
            "  der(driveWork) = 10.0 * vx;\n"
            "  der(dissipatedEnergy) = 0.5 * vx * vx;\n"
            "  xBody = x;\n"
            "  zBody = z;\n"
            "  pitch = theta;\n"
            "  mechanicalEnergy = 0.5 * vehicleMass * (vx * vx + vz * vz) + vehicleMass * 9.81 * z;\n"
            "  energyResidualRatio = abs(mechanicalEnergy - driveWork + dissipatedEnergy) / max(1.0, abs(mechanicalEnergy) + abs(driveWork) + dissipatedEnergy);\n"
            "end GenericClimber;\n"
        ).encode("utf-8")

        # Write 共享预算.json ONLY (no 双源码纠错.json!)
        now = datetime.now(timezone.utc)
        deadline = (now + timedelta(hours=2)).isoformat()
        grants = self.project / "执行授权"
        grants.mkdir(parents=True)
        limits = {
            "状态": "已批准", "项目": self.project.name, "模型": MODEL, "编号": "shared-src-repair",
            "开始UTC": (now - timedelta(minutes=5)).isoformat(), "截止UTC": deadline,
            "请求次数": 8, "纠错轮数": 4, "纠错请求次数": 4,
            "输入token": 400000, "输出token": 8 * 150000,
            "单次输入": 100000, "单次输出": 150000,
            "请求超时秒": 600, "费用USD": "0.25",
            "输入单价USD每百万": "0.30", "输出单价USD每百万": "1.20",
        }
        (grants / "共享预算.json").write_bytes(json_bytes(limits))

        # Write initial source bundle under 双源码/生成-<old_sha>
        self.old_mo = self.valid_mo.replace(b"each start=0.0, each fixed=true", b"start={0.0, 0.0}, each fixed=true")
        old_manifest = dict(
            self.requirements,
            model_name="GenericClimber",
            request_action="后续-01",
            sysml_sha256=sha256(self.valid_sysml).hexdigest(),
            modelica_sha256=sha256(self.old_mo).hexdigest(),
        )
        old_manifest_bytes = json_bytes(old_manifest)
        self.old_sha = sha256(old_manifest_bytes).hexdigest()
        self.old_dir = self.project / "双源码" / f"生成-{self.old_sha}"
        self.old_dir.mkdir(parents=True)
        (self.old_dir / "manifest.json").write_bytes(old_manifest_bytes)
        (self.old_dir / "model.sysml").write_bytes(self.valid_sysml)
        (self.old_dir / "model.mo").write_bytes(self.old_mo)
        (self.old_dir / "SysML骨架.sysml").write_bytes(self.valid_sysml)

    def _write_ledger(self, records):
        import sqlite3
        rec_dir = self.project / "执行记录"
        rec_dir.mkdir(exist_ok=True)
        db = rec_dir / "工具账本.sqlite"
        if db.exists():
            db.unlink()
        conn = sqlite3.connect(db)
        conn.execute(
            "CREATE TABLE attempts (operation TEXT, number INTEGER, source_sha256 TEXT, "
            "authority_sha256 TEXT, dependency INTEGER, started_utc TEXT, result TEXT)"
        )
        for op, num, res in records:
            conn.execute(
                "INSERT INTO attempts VALUES (?, ?, ?, ?, ?, ?, ?)",
                (op, num, "s" * 64, "a" * 64, None if op == "parse" else 1,
                 "2026-11-30T00:00:00+00:00", json.dumps(res, ensure_ascii=False)),
            )
        conn.commit()
        conn.close()

    def test_shared_budget_modelica_repair_uses_compile_omc_errors_and_updates_status(self):
        import v13
        import v13_project_cli as cli

        omc_line = "[model.mo:11:3-11:45:writable] Error: Non-array modification 'true' for array component 'fixed', possibly due to missing 'each'."
        self._write_ledger([
            ("parse", 1, {"status": "PASS", "manifest_sha256": self.old_sha}),
            ("compile", 1, {
                "status": "FAIL",
                "manifest_sha256": self.old_sha,
                "omc_error_lines": ["[model.mo:11:3] Notification: From here:", omc_line],
                "omc_errors": omc_line,
                "reason": "缺少 loadFile/checkModel/buildModel 的同次通过证据。",
            }),
        ])

        captured = []

        def fake_request(project, record_id, first_sha, action, body):
            captured.append((action, deepcopy(body)))
            slot = project / "执行记录" / "后续-02"
            resp = slot / "响应"
            resp.mkdir(parents=True, exist_ok=True)
            payload_bytes = json_bytes(body)
            req_sha = sha256(payload_bytes).hexdigest()
            raw = json_bytes({
                "id": "fix-mo-1",
                "model": MODEL,
                "usage": {"prompt_tokens": 2000, "completion_tokens": 800},
                "choices": [{"finish_reason": "stop", "message": {"content": self.valid_mo.decode("utf-8")}}],
            })
            (slot / "出站请求.json").write_bytes(payload_bytes)
            (slot / "启动.json").write_bytes(json_bytes({
                "动作": action,
                "请求SHA256": req_sha,
                "启动UTC": datetime.now(timezone.utc).isoformat(),
                "执行授权": {
                    "动作": action,
                    "输入上限": 100000,
                    "输出上限": body["max_tokens"],
                    "输入单价USD每百万": "0.30",
                    "输出单价USD每百万": "1.20",
                },
            }))
            (resp / "原始回复.json").write_bytes(raw)
            (resp / "HTTP.json").write_bytes(json_bytes({
                "请求SHA256": req_sha,
                "HTTP状态": 200,
                "原始回复SHA256": sha256(raw).hexdigest(),
            }))
            return raw, slot

        out = StringIO()
        with patch.object(source_repair, "load_confirmed_design", return_value={"设计版本": self.version}), \
                patch.object(source_repair, "mapping", return_value=("四阶爬楼任务", self.requirements)), \
                patch.object(source_repair, "request", side_effect=fake_request):
            with redirect_stdout(out):
                rc = source_repair.correct_source(
                    self.project, self.design_id, "modelica", issue="请修复数组属性修饰并保留核心标量契约"
                )
        self.assertEqual(rc, 0, out.getvalue())
        self.assertIn(f'下一步：{cli.cli_cmd()} parse "{self.project.name}"', out.getvalue())

        # Verify standalone modelica repair sent failing model.mo + exact OMC error lines + --issue + adaptive max_tokens
        self.assertEqual(len(captured), 1)
        action, body = captured[0]
        self.assertEqual(action, "Modelica源码纠错")
        self.assertGreaterEqual(body["max_tokens"], MIN_OUTPUT_TOKENS)
        self.assertLessEqual(body["max_tokens"], 150000)
        sent_user = json.loads(body["messages"][-1]["content"])
        self.assertEqual(sent_user["当前失败源码"], self.old_mo.decode("utf-8"))
        self.assertTrue(any("Non-array modification 'true'" in item for item in sent_user["上次本语言失败"]))
        self.assertTrue(any("请修复数组属性修饰并保留核心标量契约" in item for item in sent_user["上次本语言失败"]))

        # Verify new bundle created with parent_manifest_sha256, preserved model.sysml & skeleton, and status guides to v13 parse
        latest_dir = cli.resolve_sources_dir(self.project, None)
        self.assertNotEqual(latest_dir, self.old_dir)
        new_manifest = json.loads((latest_dir / "manifest.json").read_bytes())
        self.assertEqual(new_manifest["parent_manifest_sha256"], self.old_sha)
        self.assertEqual(new_manifest["failed_manifest_sha256"], self.old_sha)
        self.assertEqual(new_manifest["repaired_language"], "modelica")
        self.assertEqual(new_manifest["request_action"], "后续-01")
        self.assertEqual(new_manifest["source_actions"]["modelica"], "后续-02")
        self.assertEqual((latest_dir / "model.sysml").read_bytes(), self.valid_sysml)
        self.assertEqual((latest_dir / "SysML骨架.sysml").read_bytes(), self.valid_sysml)
        self.assertEqual((latest_dir / "model.mo").read_bytes(), self.valid_mo)

        status_out = StringIO()
        with redirect_stdout(status_out):
            self.assertEqual(cli.run_status(self.project), 0)
        self.assertIn(f'推荐下一步：{cli.cli_cmd()} parse "{self.project.name}"', status_out.getvalue())

        # Verify v13 CLI forwards --sources and --issue for correct-source
        with patch.object(v13, "PROJECTS", self.project.parent), \
                patch.object(v13, "resolve_design_id", return_value=self.design_id), \
                patch.object(source_repair, "correct_source", return_value=0) as mocked_cs, \
                patch.object(sys, "argv", [
                    "v13", "correct-source", self.project.name, "--language", "modelica",
                    "--sources", f"双源码/{self.old_dir.name}", "--issue", "自定义修复说明",
                ]):
            self.assertEqual(v13.main(), 0)
        mocked_cs.assert_called_once_with(
            self.project, self.design_id, "modelica",
            sources=self.old_dir, issue="自定义修复说明",
        )

    def test_shared_budget_rejects_blind_repair_and_validates_sysml_syntax_on_sysml_repair(self):
        # 1. Blind repair refused when no static/ledger failure and no --issue
        self._write_ledger([
            ("parse", 1, {"status": "PASS", "manifest_sha256": self.old_sha}),
            ("compile", 1, {"status": "PASS", "manifest_sha256": self.old_sha}),
        ])
        with patch.object(source_repair, "load_confirmed_design", return_value={"设计版本": self.version}), \
                patch.object(source_repair, "mapping", return_value=("四阶爬楼任务", self.requirements)), \
                patch.object(source_repair, "request") as mocked_req:
            with self.assertRaisesRegex(ValueError, "未检出 modelica"):
                source_repair.correct_source(self.project, self.design_id, "modelica")
            mocked_req.assert_not_called()

        # 2. Standalone sysml repair driven by parse FAIL checks real sysmlpy syntax
        self._write_ledger([
            ("parse", 1, {
                "status": "FAIL",
                "manifest_sha256": self.old_sha,
                "sysml": {"status": "FAIL", "issues": ["line 2 syntax error near '}'"]},
            }),
        ])
        broken_sysml = self.valid_sysml.decode("utf-8").replace("part system : System;", "part system : System; ???")

        def reply_with(text, slot_name):
            slot = self.project / "执行记录" / slot_name
            slot.mkdir(parents=True, exist_ok=True)
            return json_bytes({
                "id": slot_name,
                "model": MODEL,
                "usage": {"prompt_tokens": 1000, "completion_tokens": 500},
                "choices": [{"finish_reason": "stop", "message": {"content": text}}],
            }), slot

        with patch.object(source_repair, "load_confirmed_design", return_value={"设计版本": self.version}), \
                patch.object(source_repair, "mapping", return_value=("四阶爬楼任务", self.requirements)), \
                patch.object(source_repair, "request", return_value=reply_with(broken_sysml, "后续-02")):
            out_bad = StringIO()
            with redirect_stdout(out_bad):
                rc_bad = source_repair.correct_source(self.project, self.design_id, "sysml")
            self.assertEqual(rc_bad, 1)
            self.assertIn("SysML", out_bad.getvalue())

        with patch.object(source_repair, "load_confirmed_design", return_value={"设计版本": self.version}), \
                patch.object(source_repair, "mapping", return_value=("四阶爬楼任务", self.requirements)), \
                patch.object(source_repair, "request", return_value=reply_with(self.valid_sysml.decode("utf-8"), "后续-03")):
            out_ok = StringIO()
            with redirect_stdout(out_ok):
                rc_ok = source_repair.correct_source(self.project, self.design_id, "sysml")
            self.assertEqual(rc_ok, 0, out_ok.getvalue())

    def test_r4_6_common_format_guidance_includes_delegated_ai_source_rule(self):
        guidance = followup._COMMON_FORMAT_GUIDANCE
        for phrase in ("委派 AI", "AI 选值", "AI 推算", "用户给定"):
            self.assertIn(phrase, guidance)

    def test_r5_3_common_format_guidance_guards_pending_and_existing_candidates(self):
        guidance = followup._COMMON_FORMAT_GUIDANCE
        for phrase in ("待核", "AI 推算", "AI 选值", "null", "误清空已有候选值"):
            self.assertIn(phrase, guidance)

    def test_r5_6_source_format_includes_noevent_and_divergence_terminate_guidance(self):
        prompt = generation.SOURCE_FORMAT
        for phrase in ("noEvent(...)", "DASSL", "abs(pitch) > 6", "when", "terminate(...)", "readback"):
            self.assertIn(phrase, prompt)

    def test_m5_p1_1_p1_3_p2_1_common_guidance_and_build_request_json_mode(self):
        from design_request import build_request
        guidance = followup._COMMON_FORMAT_GUIDANCE
        for phrase in (
            "用户已给", "用户锁定", '"用户给定"', "仅有尺寸限制", '"用户约束"', "已有待核", '"待核"', "不适用", '"不适用"',
            "精简内部推理", "未转义英文双引号",
            "驱动与工作方式[].作用对象与仿真表达[].对象", "禁止填写“地形”“仿真”“整车”等非编号泛称",
        ):
            self.assertIn(phrase, guidance)
        req_body = build_request(
            {"任务原文": "平地测试", "规格补全规则": "按规则输出 JSON"},
            [],
            model=MODEL,
            stream=True,
        )
        self.assertEqual(req_body.get("response_format"), {"type": "json_object"})
        self.assertIn("JSON", req_body["messages"][0]["content"])
