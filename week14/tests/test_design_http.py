"""Transport and recovery checks with a temporary project and an in-memory service."""

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from decimal import Decimal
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

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from week14 import design_http as calls
from week14.model_settings import MAX_OUTPUT_TOKENS, MIN_OUTPUT_TOKENS, MODEL, model_settings, require_current_model
from design_request import REQUEST_FILE, effective_max_output, json_bytes, prepare_preview
from design_runtime import bound_request
import design_review as review
from v13 import prepare_input


class FirstDesignCallTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name) / "软件测试"
        self.project.mkdir()
        self.payload = json.dumps({**model_settings(),
                                   "messages": [{"role": "user", "content": "虚构输入"}]}).encode()
        self.snapshot = "a" * 64
        self.approval = {
            "动作": calls.ACTION, "状态": "已批准", "项目": self.project.name,
            "输入记录": self.snapshot, "请求SHA256": sha256(self.payload).hexdigest(), "模型": MODEL,
            "分配请求数": 1, "共享预算编号": "test-only", "用户批准记录": "临时测试夹具",
            "截止UTC": (datetime.now(timezone.utc) + timedelta(minutes=3)).isoformat(),
            "输入上限": 2000, "输出上限": MAX_OUTPUT_TOKENS, "输入单价USD每百万": 1, "输出单价USD每百万": 1,
            "分配金额USD": 0.40, "请求超时秒": 5,
        }
        self.limits = {"状态": "已批准", "项目": self.project.name, "模型": MODEL, "编号": "test-only", "请求次数": 1,
                       "开始UTC": (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),
                       "截止UTC": self.approval["截止UTC"], "输入token": 2000, "单次输入": 2000,
                       "输出token": MAX_OUTPUT_TOKENS, "单次输出": MAX_OUTPUT_TOKENS,
                       "请求超时秒": 5, "费用USD": .40}

    def grant_mock(self):
        file = self.project / "执行授权" / "首次设计.json"
        file.parent.mkdir(exist_ok=True)
        file.write_text(json.dumps(self.approval), encoding="utf-8")
        (file.parent / "共享预算.json").write_text(json.dumps(self.limits), encoding="utf-8")

    def invoke(self):
        return calls.real_completion(self.project, self.snapshot, self.payload)

    def test_refuses_unfunded_before_credentials(self):
        with patch.object(calls, "api_key") as key, patch.object(calls.subprocess, "run") as send:
            with self.assertRaisesRegex(ValueError, "尚无"):
                self.invoke()
            key.assert_not_called()
            send.assert_not_called()

    def test_caps_binding_and_deadline(self):
        for field, bad in (("项目", "another"), ("输入上限", 1), ("输出上限", 1),
                           ("分配金额USD", "0.0000001"), ("截止UTC", "2000-01-01T00:00:00+00:00")):
            with self.subTest(field=field), patch.dict(self.approval, {field: bad}):
                self.grant_mock()
                with patch.object(calls, "api_key") as key, self.assertRaises(ValueError):
                    self.invoke()
                key.assert_not_called()
                self.assertFalse((self.project / "执行记录" / calls.ACTION).exists())

    def test_wrong_shared_scope_refuses_new_request_before_credentials(self):
        for field, value in (("单次输出", 16000), ("项目", "另一个项目"), ("模型", "deepseek-v4-pro"), ("编号", "other")):
            with self.subTest(field=field), patch.dict(self.limits, {field: value}), \
                    patch.object(calls, "api_key") as key, patch.object(calls.subprocess, "run") as send:
                self.grant_mock()
                with self.assertRaisesRegex(ValueError, "共享预算不符"):
                    self.invoke()
                key.assert_not_called()
                send.assert_not_called()

    def test_outbound_gate_rejects_unapproved_model_settings(self):
        self.grant_mock()
        for field, value in (("model", "deepseek-v4-pro"), ("max_tokens", 12000),
                             ("thinking", {"type": "disabled"}), ("reasoning_effort", "high")):
            with self.subTest(field=field), patch.object(calls, "api_key") as key:
                payload = json.dumps(dict(json.loads(self.payload), **{field: value})).encode()
                with self.assertRaisesRegex(ValueError, "新的产品请求"):
                    calls.allocation(self.approval, self.project, self.snapshot, payload)
                key.assert_not_called()
        # Even if a forged approval tries to allow legacy deepseek-v4-pro, outbound gate must reject it
        pro_payload = json.dumps(dict(json.loads(self.payload), model="deepseek-v4-pro")).encode()
        pro_approval = dict(self.approval, 模型="deepseek-v4-pro", 请求SHA256=sha256(pro_payload).hexdigest())
        with patch.object(calls, "api_key") as key:
            with self.assertRaisesRegex(ValueError, "新的产品请求"):
                calls.allocation(pro_approval, self.project, self.snapshot, pro_payload)
            key.assert_not_called()

    def test_saved_pro_response_reopens_without_credentials(self):
        payload = json.dumps({"model": "deepseek-v4-pro", "max_tokens": 12000}).encode()
        raw = b'{"id":"historical-receipt"}'
        digest = sha256(payload).hexdigest()
        slot = self.project / "执行记录" / calls.ACTION
        response = slot / "响应"
        response.mkdir(parents=True)
        (slot / "启动.json").write_text(json.dumps({"请求SHA256": digest, "输入记录": self.snapshot}), encoding="utf-8")
        (response / "HTTP.json").write_text(json.dumps({"请求SHA256": digest, "HTTP状态": 200,
                                                       "原始回复SHA256": sha256(raw).hexdigest()}), encoding="utf-8")
        (response / "原始回复.json").write_bytes(raw)
        with patch.object(calls, "api_key") as key, patch.object(calls.subprocess, "run") as send:
            self.assertEqual(calls.real_completion(self.project, self.snapshot, payload), raw)
            key.assert_not_called()
            send.assert_not_called()

    def test_transport_sends_reviewed_bytes_and_reuses_raw_response(self):
        self.grant_mock()
        raw = b'{"id":"offline-receipt"}'

        def local_worker(args, *, input, **kwargs):
            with patch.object(calls.sys, "stdin", SimpleNamespace(buffer=BytesIO(input))):
                calls.worker(Path(args[-1]))
            return CompletedProcess(args, 0)

        with patch.object(calls, "HTTPSConnection") as service, patch.object(calls, "api_key", return_value="dummy"), \
                patch.object(calls.subprocess, "run", side_effect=local_worker) as launch:
            connection = service.return_value
            reply = connection.getresponse.return_value
            reply.status, reply.read.return_value = 200, raw
            self.assertEqual(self.invoke(), raw)
            self.assertEqual(connection.request.call_args.args[:3], ("POST", "/chat/completions", self.payload))
            self.assertEqual(self.invoke(), raw)
            connection.request.assert_called_once()
            launch.assert_called_once()

    def test_unknown_outcome_cannot_resend(self):
        self.grant_mock()
        with patch.object(calls, "api_key", return_value="dummy"), \
                patch.object(calls.subprocess, "run", side_effect=TimeoutExpired("mock", 5)) as launch:
            with self.assertRaisesRegex(ValueError, "硬截止"):
                self.invoke()
            with self.assertRaisesRegex(ValueError, "回执尚不明确"):
                self.invoke()
            launch.assert_called_once()

    def test_d02_custom_max_tokens_bounds_and_small_budget_preview_binding(self):
        # 65536 is within [MIN_OUTPUT_TOKENS, MAX_OUTPUT_TOKENS] -> accepted by model_settings & allocation
        custom_body = {**model_settings(MODEL, max_tokens=65536), "messages": [{"role": "user", "content": "小预算测试"}]}
        require_current_model(custom_body, allowed_model=MODEL, max_output_tokens=65536)
        with self.assertRaisesRegex(ValueError, "输出上限"):
            model_settings(MODEL, max_tokens=12000)
        with self.assertRaisesRegex(ValueError, "新的产品请求"):
            require_current_model(dict(custom_body, max_tokens=12000), allowed_model=MODEL)
        with self.assertRaisesRegex(ValueError, "新的产品请求"):
            require_current_model(dict(custom_body, max_tokens=100000), allowed_model=MODEL, max_output_tokens=65536)

        # Auto-mint & allocation with tightened 单次输出=65536 and tight fee US$0.10
        tight_limits = dict(
            self.limits,
            单次输出=65536,
            输出token=65536,
            费用USD="0.10",
            输入单价USD每百万="0.30",
            输出单价USD每百万="1.20",
        )
        custom_payload = json.dumps(custom_body).encode("utf-8")
        minted = calls._mint_first_approval(self.project, self.snapshot, custom_payload, tight_limits)
        deadline, timeout, reserve = calls.allocation(minted, self.project, self.snapshot, custom_payload)
        calls.first_shared_budget(minted, tight_limits, deadline, timeout)
        self.assertLessEqual(Decimal(reserve), Decimal("0.10"))

        # End-to-end prepare_preview + bound_request under small shared budget
        workspace = TemporaryDirectory(dir=review.ROOT, prefix="b")
        self.addCleanup(workspace.cleanup)
        proj = Path(workspace.name) / "小预算预览"
        proj.mkdir()
        (proj / review.FORM).write_bytes(review.TEMPLATE.read_bytes())
        (proj / "任务需求.txt").write_text("平坦台架前行 1 m。", encoding="utf-8")
        auth = proj / "执行授权"
        auth.mkdir()
        shared = {
            "状态": "已批准", "项目": proj.name, "模型": MODEL, "编号": "small-budget-test",
            "开始UTC": (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),
            "截止UTC": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
            "请求次数": 4, "输入token": 400000, "输出token": 4 * MAX_OUTPUT_TOKENS,
            "单次输入": 100000, "单次输出": MAX_OUTPUT_TOKENS,
            "请求超时秒": 600, "费用USD": "0.15",
            "输入单价USD每百万": "0.30", "输出单价USD每百万": "1.20",
        }
        (auth / "共享预算.json").write_bytes(json_bytes(shared))
        with redirect_stdout(StringIO()):
            record = prepare_input(proj)
            rc = prepare_preview(record, review.TEMPLATE, review.FORM)
        self.assertEqual(rc, 0)
        preview = next(record.glob("预览-*"))
        req_file = preview / REQUEST_FILE
        req_obj = json.loads(req_file.read_bytes())
        self.assertGreaterEqual(req_obj["max_tokens"], MIN_OUTPUT_TOKENS)
        self.assertLess(req_obj["max_tokens"], MAX_OUTPUT_TOKENS)
        req_sha = sha256(req_file.read_bytes()).hexdigest()
        _, bound_payload, _ = bound_request(record, req_sha, review.TEMPLATE, review.FORM)
        self.assertEqual(bound_payload, req_file.read_bytes())
        # Verify full reservation fits inside US$0.15
        minted_small = calls._mint_first_approval(proj, record.name, bound_payload, shared)
        calls.allocation(minted_small, proj, record.name, bound_payload)
        # Tampering max_tokens below MIN_OUTPUT_TOKENS must be rejected by bound_request
        tampered = json_bytes(dict(req_obj, max_tokens=12000))
        tampered_sha = sha256(tampered).hexdigest()
        tampered_dir = record / f"预览-{tampered_sha}"
        tampered_dir.mkdir()
        (tampered_dir / REQUEST_FILE).write_bytes(tampered)
        with self.assertRaisesRegex(ValueError, "不符"):
            bound_request(record, tampered_sha, review.TEMPLATE, review.FORM)
        # Verify effective_max_output never drops below MIN_OUTPUT_TOKENS when fee is truly exhausted
        shared["费用USD"] = "0.01"
        (auth / "共享预算.json").write_bytes(json_bytes(shared))
        self.assertEqual(effective_max_output(proj, model=MODEL, prompt_bound=50000), MAX_OUTPUT_TOKENS)

    def test_m5_p1_2_pre_connect_failure_releases_slot_and_sanitizes_key(self):
        import socket
        from week14 import design_followup as followup

        tight_limits = dict(
            self.limits,
            费用USD="0.60",
            单次输入=600000,
            输入token=600000,
            单次输出=131072,
            输出token=131072,
            输入单价USD每百万="0.30",
            输出单价USD每百万="1.20",
        )
        auth_dir = self.project / "执行授权"
        auth_dir.mkdir(exist_ok=True)
        (auth_dir / "共享预算.json").write_text(json.dumps(tight_limits), encoding="utf-8")
        payload = json.dumps({
            **model_settings(MODEL, max_tokens=131072),
            "messages": [{"role": "user", "content": "离线无网测试"}],
        }).encode("utf-8")
        fake_key = "sk-test-super-secret-key-99999"

        def failing_connect_worker(args, *, input, **kwargs):
            try:
                with patch.object(calls.sys, "stdin", SimpleNamespace(buffer=BytesIO(input))):
                    calls.worker(Path(args[-1]))
            except calls.PreConnectError:
                return CompletedProcess(args, calls.PRE_CONNECT_EXIT_CODE)
            return CompletedProcess(args, 0)

        for err in (
            socket.gaierror(11001, f"getaddrinfo failed for Bearer {fake_key}"),
            ConnectionRefusedError(10061, f"Connection refused ({fake_key})"),
        ):
            with self.subTest(err=type(err).__name__), \
                    patch.object(calls, "HTTPSConnection") as service, \
                    patch.object(calls, "api_key", return_value=fake_key), \
                    patch.dict(calls.os.environ, {"DEEPSEEK_API_KEY": fake_key}), \
                    patch.object(calls.subprocess, "run", side_effect=failing_connect_worker):
                service.return_value.connect.side_effect = err
                with self.assertRaises(ValueError) as ctx:
                    calls.real_completion(self.project, self.snapshot, payload)
                msg = str(ctx.exception)
                self.assertIn("本地建连失败", msg)
                self.assertIn(type(err).__name__, msg)
                self.assertNotIn(fake_key, msg)
                self.assertIn("[REDACTED]", msg)
                # 未外发启动记录与自动铸造的首次设计授权须已清理，账本零占用
                self.assertFalse((self.project / "执行记录" / calls.ACTION).exists())
                self.assertFalse((auth_dir / "首次设计.json").exists())
                spent = followup.usage(self.project)
                self.assertEqual(spent["请求"], 0)
                self.assertEqual(spent["估算费用USD上界"], Decimal(0))

        # 网络恢复后，同一项目可以直接正常发送并拿到回执（未被锁死）
        raw = b'{"id":"recovered-ok"}'

        def ok_worker(args, *, input, **kwargs):
            with patch.object(calls.sys, "stdin", SimpleNamespace(buffer=BytesIO(input))):
                calls.worker(Path(args[-1]))
            return CompletedProcess(args, 0)

        with patch.object(calls, "HTTPSConnection") as service, \
                patch.object(calls, "api_key", return_value=fake_key), \
                patch.object(calls.subprocess, "run", side_effect=ok_worker):
            reply = service.return_value.getresponse.return_value
            reply.status, reply.read.return_value = 200, raw
            self.assertEqual(calls.real_completion(self.project, self.snapshot, payload), raw)

    def test_m5_p1_2_post_connect_failure_keeps_slot_locked_and_accurate_reserve(self):
        from week14 import design_followup as followup

        tight_limits = dict(
            self.limits,
            费用USD="0.60",
            单次输入=600000,
            输入token=600000,
            单次输出=131072,
            输出token=131072,
            输入单价USD每百万="0.30",
            输出单价USD每百万="1.20",
        )
        auth_dir = self.project / "执行授权"
        auth_dir.mkdir(exist_ok=True)
        (auth_dir / "共享预算.json").write_text(json.dumps(tight_limits), encoding="utf-8")
        payload = json.dumps({
            **model_settings(MODEL, max_tokens=131072),
            "messages": [{"role": "user", "content": "中途断流测试"}],
        }).encode("utf-8")

        def midstream_fail_worker(args, *, input, **kwargs):
            try:
                with patch.object(calls.sys, "stdin", SimpleNamespace(buffer=BytesIO(input))):
                    calls.worker(Path(args[-1]))
            except OSError:
                return CompletedProcess(args, 1)
            return CompletedProcess(args, 0)

        with patch.object(calls, "HTTPSConnection") as service, \
                patch.object(calls, "api_key", return_value="dummy"), \
                patch.object(calls.subprocess, "run", side_effect=midstream_fail_worker):
            service.return_value.getresponse.side_effect = ConnectionResetError(10054, "peer reset")
            with self.assertRaisesRegex(ValueError, "传输未取得完整回执.*ConnectionResetError.*已保存启动记录"):
                calls.real_completion(self.project, self.snapshot, payload)
            # 已建连后断流：必须严格保留启动记录与待核守门
            slot = self.project / "执行记录" / calls.ACTION
            self.assertTrue((slot / "启动.json").is_file())
            err_info = calls.read_transport_error(slot)
            self.assertIsNotNone(err_info)
            self.assertTrue(err_info["已外发请求"])
            # 保守费用估算须基于实际 payload prompt_bound（约 $0.158），不被 600000 单次输入虚抬至超过 $0.60
            spent = followup.usage(self.project)
            self.assertEqual(spent["请求"], 1)
            self.assertLess(spent["估算费用USD上界"], Decimal("0.20"))
            with self.assertRaisesRegex(ValueError, "回执尚不明确"):
                calls.real_completion(self.project, self.snapshot, payload)
