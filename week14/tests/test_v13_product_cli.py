"""Offline tests for V13 standalone CLI, SSE streaming, 4-layer connection guard, and default component assembly."""

from contextlib import redirect_stdout
from copy import deepcopy
from hashlib import sha256
from io import BytesIO, StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import component_assembly as assembly
import design_contract as contract
import design_feedback as feedback
import design_generation as generation
import design_http as http_mod
import design_request as req_mod
import model_settings as settings
import source_gate as gate
import sysml_connections as sysml_conn
import v13
import v13_project_cli as cli
from week14.tests.test_design_contract import _reply


class FakeSSEResponse:
    def __init__(self, lines, status=200, content_type="text/event-stream; charset=utf-8"):
        self.status = status
        self._buf = BytesIO(b"".join(lines))
        self._ct = content_type

    def getheader(self, name, default=None):
        return self._ct if name.lower() == "content-type" else default

    def readline(self):
        return self._buf.readline()

    def read(self):
        return self._buf.read()


class ProductCLITests(unittest.TestCase):
    def test_sse_stream_reassembly_and_usage(self):
        chunks = [
            b'data: {"id":"chatcmpl-1","model":"deepseek-flash","created":1700000000,"choices":[{"index":0,"delta":{"role":"assistant","reasoning_content":"step1 "},"finish_reason":null}]}\n\n',
            b'data: {"id":"chatcmpl-1","model":"deepseek-flash","created":1700000000,"choices":[{"index":0,"delta":{"reasoning_content":"step2","content":"{\\"ok\\":"},"finish_reason":null}]}\n\n',
            b'data: {"id":"chatcmpl-1","model":"deepseek-flash","created":1700000000,"choices":[{"index":0,"delta":{"content":"true}"},"finish_reason":"stop"}]}\n\n',
            b'data: {"id":"chatcmpl-1","model":"deepseek-flash","created":1700000000,"choices":[],"usage":{"prompt_tokens":123,"completion_tokens":456,"total_tokens":579}}\n\n',
            b"data: [DONE]\n\n",
        ]
        with TemporaryDirectory() as tmp:
            sse_file = Path(tmp) / "流式原文.sse"
            raw = http_mod._assemble_sse(FakeSSEResponse(chunks), sse_file)
            parsed = json.loads(raw)
            self.assertEqual(parsed["id"], "chatcmpl-1")
            self.assertEqual(parsed["model"], "deepseek-flash")
            self.assertEqual(parsed["choices"][0]["finish_reason"], "stop")
            self.assertEqual(parsed["choices"][0]["message"]["content"], '{"ok":true}')
            self.assertEqual(parsed["choices"][0]["message"]["reasoning_content"], "step1 step2")
            self.assertEqual(parsed["usage"]["completion_tokens"], 456)
            self.assertIn(b"[DONE]", sse_file.read_bytes())

    def test_authorize_defaults_latest_flash_only_and_auto_mint_first_design(self):
        self.assertEqual(settings.MODEL, "deepseek-flash")
        self.assertEqual(settings.MODEL_VERSION, "DeepSeek-V4.1-Flash-1214")
        self.assertEqual(list(settings.SUPPORTED_MODELS), ["deepseek-flash"])
        self.assertEqual(settings.SUPPORTED_MODELS["deepseek-flash"]["version"], "DeepSeek-V4.1-Flash-1214")

        with TemporaryDirectory() as tmp:
            project = Path(tmp) / "独立CLI项目"
            project.mkdir()
            args = SimpleNamespace(
                model=None, requests=16, repairs=6, single_input=600000, timeout=1800, fee=None,
                hours=4.0, parse_limit=3, compile_limit=3, simulate_limit=3,
                parse_timeout=180, compile_timeout=600, simulate_timeout=900,
                proposal=None, reason="单测授权", approval_note="批准", yes=True, force=False,
            )
            with redirect_stdout(StringIO()):
                self.assertEqual(cli.run_authorize(args, project), 0)
            shared = json.loads((project / "执行授权" / "共享预算.json").read_bytes())
            self.assertEqual(shared["模型"], "deepseek-flash")
            self.assertEqual(shared["单次输出"], 393216)
            self.assertEqual(shared["单次输入"], 600000)
            self.assertEqual(shared["输出token"], 16 * 393216)
            self.assertEqual(shared["请求超时秒"], 1800)
            self.assertEqual(shared["费用USD"], "10.00")
            proposal_txt = (project / "执行授权" / "执行提案.md").read_text(encoding="utf-8")
            self.assertIn("DeepSeek-V4.1-Flash-1214", proposal_txt)
            self.assertNotIn("DeepSeek-V4.1-Flash-1017", proposal_txt)

            # Verify auto-mint of 首次设计.json from 共享预算.json
            payload = json.dumps({**settings.streaming_settings("deepseek-flash"),
                                  "messages": [{"role": "user", "content": "测试"}]}).encode()
            minted = http_mod._mint_first_approval(project, "a" * 64, payload, shared)
            deadline, timeout, _ = http_mod.allocation(minted, project, "a" * 64, payload)
            http_mod.first_shared_budget(minted, shared, deadline, timeout)

            # Verify legacy deepseek-v4-pro and non-latest models are strictly rejected everywhere
            args_pro = SimpleNamespace(**vars(args))
            args_pro.model = "deepseek-v4-pro"
            args_pro.force = True
            with self.assertRaisesRegex(ValueError, "不支持的模型：deepseek-v4-pro"):
                cli.run_authorize(args_pro, project)
            with self.assertRaisesRegex(ValueError, "不支持的模型：deepseek-v4-pro"):
                settings.streaming_settings("deepseek-v4-pro")
            with self.assertRaisesRegex(ValueError, "不支持的模型：DeepSeek-V4.1-Flash-1214"):
                settings.model_info("DeepSeek-V4.1-Flash-1214")
            shared_pro = dict(shared, 模型="deepseek-v4-pro")
            with self.assertRaisesRegex(ValueError, "共享预算中的模型不受支持"):
                http_mod._mint_first_approval(project, "b" * 64, payload, shared_pro)

    def test_structured_connection_layer1_blocks_missing_ports_and_joint_fields(self):
        candidate, entries = _reply()
        self.assertEqual(contract.assess_design(candidate, entries, strict_connections=True)["状态"], "可供审阅")

        bad = deepcopy(candidate)
        del bad["整车设计"]["连接"][0]["端点端口"]
        res = contract.assess_design(bad, entries, strict_connections=True)
        self.assertEqual(res["状态"], "设计待澄清")
        self.assertTrue(any("端点端口" in msg for msg in res["缺项"]))

        bad_port = deepcopy(candidate)
        bad_port["整车设计"]["连接"][0]["端点端口"] = ["中文端口", "hub"]
        res2 = contract.assess_design(bad_port, entries, strict_connections=True)
        self.assertEqual(res2["状态"], "设计待澄清")
        self.assertTrue(any("端点端口" in msg for msg in res2["缺项"]))

    def test_programmatic_sysml_skeleton_parses_with_real_sysmlpy_and_passes_gate(self):
        from sysmlpy.antlr_parser import parse
        candidate = {
            "整车设计": {
                "部件": [
                    {"编号": "P1", "名称": "车架", "数量": 1, "安装位置": "主体"},
                    {"编号": "P2", "名称": "鼻轮组", "数量": 2, "安装位置": "前伸"},
                    {"编号": "P3", "名称": "前主轮组", "数量": 2, "安装位置": "前轴"},
                    {"编号": "P4", "名称": "后主轮组", "数量": 2, "安装位置": "后轴"},
                ],
                "连接": [
                    {"编号": "J1", "端点": ["P1", "P2"], "端点端口": ["noseMount", "hub"],
                     "关节类型": "转动副", "转轴与自由度": "绕横向y轴转动", "驱动与反作用": "独立驱动反作用至P1"},
                    {"编号": "J2", "端点": ["P1", "P3"], "端点端口": ["frontMount", "hub"],
                     "关节类型": "转动副", "转轴与自由度": "绕横向y轴转动", "驱动与反作用": "独立驱动反作用至P1"},
                    {"编号": "J3", "端点": ["P1", "P4"], "端点端口": ["rearMount", "hub"],
                     "关节类型": "转动副", "转轴与自由度": "绕横向y轴转动", "驱动与反作用": "独立驱动反作用至P1"},
                ],
            }
        }
        params = {"bodyMass": 85.0, "stepCount": 20, "radiusMain": 0.1195}
        skeleton = sysml_conn.build_sysml_skeleton(candidate, params)
        tree = parse(skeleton)
        self.assertIsNotNone(tree)
        report = gate.check_source("sysml", skeleton, {"parameters": params}, candidate)
        self.assertEqual(report["status"], "PASS", report["issues"])

        # Drop a port connection -> gate must catch missing port
        broken = skeleton.replace("P1.noseMount to P2.hub", "P1 to P2")
        bad_report = gate.check_source("sysml", broken, {"parameters": params}, candidate)
        self.assertEqual(bad_report["status"], "FAIL")
        self.assertTrue(any("J1" in issue and "noseMount" in issue for issue in bad_report["issues"]))

    def test_wheel_feedback_checker_catches_reversed_sign_and_flat_full_torque(self):
        entries = [{
            "填写页": "控制与验证", "行": 7, "B 字段": "驱动与控制策略", "G 用户状态": "用户锁定",
            "D 用户原值": "绝对轮缘速度反馈，目标 0.40 m/s，误差尺度 0.10 m/s，限幅 [-1, +1] 乘各组额定扭矩，无反向命令。",
        }]
        good = {"整车设计": {"驱动与工作方式": [{"动作与条件": "τ=τ额定*clamp((0.40-v_rim)/0.10,-1,+1)"}]}}
        self.assertEqual(feedback.wheel_feedback(good, entries)["问题"], [])

        reversed_sign = {"整车设计": {"驱动与工作方式": [{"动作与条件": "τ=τ额定*clamp((v_rim-0.40)/0.10,-1,+1)"}]}}
        issues = feedback.wheel_feedback(reversed_sign, entries)["问题"]
        self.assertTrue(any("方向相反" in x for x in issues))

    def test_short_path_save_and_locate(self):
        with TemporaryDirectory() as tmp:
            deep = Path(tmp) / ("a" * 64) / ("预览-" + "b" * 64)
            deep.mkdir(parents=True)
            digest = "c" * 64
            saved = req_mod.save_files(deep, "核查", {"读回结果.json": b"{}"}, digest, short_threshold=100)
            self.assertEqual(saved.name, "核查-" + "c" * 16)
            self.assertEqual(req_mod.locate_saved(deep, "核查", digest), saved)

    def test_doctor_smoke(self):
        out = StringIO()
        with redirect_stdout(out):
            code = cli.run_doctor()
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn("SysML v2 解析器自检通过", out.getvalue())

    def test_generic_mapping_fallback_for_moving_arm_vehicle(self):
        version = {
            "输入记录": "a" * 64,
            "整车候选": {
                "字段清单": [
                    {"字段名": "已知车辆质量", "候选值": 80.9, "单位": "kg"},
                    {"字段名": "连续台阶数", "候选值": 4, "单位": "级"},
                    {"字段名": "台阶高度", "候选值": 170, "单位": "mm"},
                    {"字段名": "踏步深度", "候选值": 280, "单位": "mm"},
                ],
                "所需观测": [{"编号": "xBody"}, {"编号": "zBody"}, {"编号": "armAngle"}],
            },
        }
        spec = generation._extract_generic_mapping(version, {"任务原文": "四阶摆臂爬楼"}, "含活动摆臂")
        self.assertEqual(spec["parameters"]["stepCount"], 4)
        self.assertAlmostEqual(spec["parameters"]["stepRise"], 0.17)
        self.assertEqual(spec["outputs"], ["xBody", "zBody", "armAngle"])
        self.assertFalse(generation.supports_planar_component({"mapping_schema": "confirmed_generic_v1", **spec}))

    def test_layer3_auto_repair_recovers_missing_sysml_connection_and_layer4_reports_failure(self):
        from week14.tests.test_component_assembly import MANIFEST as COMP_MANIFEST, PARAMETERS as COMP_PARAMS, fixture
        with TemporaryDirectory() as tmp:
            project = Path(tmp) / "自动打回单测"
            project.mkdir()
            args = SimpleNamespace(
                model="deepseek-flash", requests=6, repairs=2, single_input=600000, timeout=1800, fee="10.00",
                hours=4.0, parse_limit=3, compile_limit=3, simulate_limit=3,
                parse_timeout=180, compile_timeout=600, simulate_timeout=900,
                proposal=None, reason="单测", approval_note="批准", yes=True, force=False,
            )
            with redirect_stdout(StringIO()):
                cli.run_authorize(args, project)
            candidate = {
                "整车设计": {
                    "部件": [
                        {"编号": "P1", "名称": "车架", "数量": 1, "安装位置": "主体"},
                        {"编号": "P2", "名称": "鼻轮组", "数量": 2, "安装位置": "前伸"},
                        {"编号": "P3", "名称": "前主轮组", "数量": 2, "安装位置": "前轴"},
                        {"编号": "P4", "名称": "后主轮组", "数量": 2, "安装位置": "后轴"},
                    ],
                    "连接": [
                        {"编号": "J1", "端点": ["P1", "P2"], "端点端口": ["noseMount", "hub"],
                         "关节类型": "转动副", "转轴与自由度": "绕y轴", "驱动与反作用": "驱动至P1"},
                        {"编号": "J2", "端点": ["P1", "P3"], "端点端口": ["frontMount", "hub"],
                         "关节类型": "转动副", "转轴与自由度": "绕y轴", "驱动与反作用": "驱动至P1"},
                        {"编号": "J3", "端点": ["P1", "P4"], "端点端口": ["rearMount", "hub"],
                         "关节类型": "转动副", "转轴与自由度": "绕y轴", "驱动与反作用": "驱动至P1"},
                    ],
                }
            }
            good_sysml = sysml_conn.build_sysml_skeleton(candidate, COMP_PARAMS)
            broken_sysml = good_sysml.replace("connection J1 connect P1.noseMount to P2.hub", "// dropped J1\n        attribute J1_rigid : Boolean = true;")
            good_mo = fixture().replace("Fixture", assembly.MODEL)
            lib_bytes = (ROOT / "modules" / assembly.LIBRARY).read_bytes()
            fake_probe = {
                "library_sha256": sha256(lib_bytes).hexdigest(),
                "probe_sha256": "p" * 64, "csv_sha256": "c" * 64, "probe_dir": str(project),
                "checks_passed": 38, "reused": True,
            }
            req = {
                "design_sha256": "d" * 64, "input_sha256": "a" * 64, "mapping_schema": "confirmed_planar_v1",
                "parameters": COMP_PARAMS, "outputs": COMP_MANIFEST["outputs"],
                "optional_outputs": COMP_MANIFEST["optional_outputs"],
                "stop_time_s": 300.0, "output_interval_s": 0.01, "intervals": 30000,
                "tolerance": 1e-5, "max_step_s": 0.002,
            }
            version = {"输入记录": "a" * 64, "请求SHA256": "b" * 64, "整车候选": candidate}
            first_reply = json.dumps({"choices": [{"finish_reason": "stop", "message": {
                "content": json.dumps({"model_name": assembly.MODEL, "sysml": broken_sysml, "modelica": good_mo})
            }}]}).encode()
            repair_reply = json.dumps({"choices": [{"finish_reason": "stop", "message": {
                "content": good_sysml
            }}]}).encode()
            calls_seen = []

            def fake_request(proj, rec, first, action, body):
                calls_seen.append(action)
                slot = proj / "执行记录" / f"后续-{len(calls_seen):02d}"
                slot.mkdir(parents=True, exist_ok=True)
                return (first_reply if action == "双源码生成" else repair_reply), slot

            with patch("component_probe.ensure_shared_probe", return_value=fake_probe), \
                    patch.object(assembly, "request", side_effect=fake_request), \
                    patch.object(assembly, "_can_auto_repair", side_effect=[True, True, False]):
                out = StringIO()
                with redirect_stdout(out):
                    rc = assembly.generate_assembled(project, "d" * 64, version, "四阶测试", req)
            self.assertEqual(rc, 0, out.getvalue())
            self.assertEqual(calls_seen, ["双源码生成", "SysML源码纠错"])
            self.assertIn("组件整车装配 PASS", out.getvalue())

            # Layer 4: when auto-repair is unavailable and SysML stays broken, return 1 and report J1 clearly
            project2 = Path(tmp) / "自动打回耗尽单测"
            project2.mkdir()
            with redirect_stdout(StringIO()):
                cli.run_authorize(args, project2)
            calls_seen.clear()
            with patch("component_probe.ensure_shared_probe", return_value=fake_probe), \
                    patch.object(assembly, "request", side_effect=fake_request), \
                    patch.object(assembly, "_can_auto_repair", return_value=False):
                out2 = StringIO()
                with redirect_stdout(out2):
                    rc2 = assembly.generate_assembled(project2, "d" * 64, version, "四阶测试", req)
            self.assertEqual(rc2, 1)
            self.assertIn("J1", out2.getvalue())
            self.assertNotIn("authorize", out2.getvalue())
            self.assertIn("本预算纠错额度已用尽", out2.getvalue())

    def test_status_guides_readback_before_judge_and_followup_after_judge(self):
        import sqlite3
        with TemporaryDirectory() as tmp:
            project = Path(tmp) / "状态流转测试"
            (project / "执行记录").mkdir(parents=True)
            sim_dir = project / "sim_evidence"
            sim_dir.mkdir()
            db = project / "执行记录" / "工具账本.sqlite"
            conn = sqlite3.connect(db)
            conn.execute(
                "CREATE TABLE attempts (operation TEXT, number INTEGER, source_binding_sha256 TEXT, "
                "authority_sha256 TEXT, dependency_attempt INTEGER, started_utc TEXT, result TEXT)"
            )
            conn.execute(
                "INSERT INTO attempts VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("simulate", 1, "s" * 64, "a" * 64, 1, "2026-11-30T00:00:00+00:00",
                 json.dumps({"status": "PASS", "evidence_dir": str(sim_dir)})),
            )
            conn.commit()
            conn.close()

            cmd = cli.cli_cmd()
            out1 = StringIO()
            with redirect_stdout(out1):
                self.assertEqual(cli.run_status(project), 0)
            self.assertIn(f'{cmd} readback "状态流转测试"', out1.getvalue())

            (sim_dir / "readback-1.json").write_text(json.dumps({"status": "PASS"}), encoding="utf-8")
            out2 = StringIO()
            with redirect_stdout(out2):
                self.assertEqual(cli.run_status(project), 0)
            self.assertIn(f'{cmd} judge "状态流转测试"', out2.getvalue())

            (sim_dir / "trajectory-1.json").write_text(json.dumps({"analysis_status": "PASS"}), encoding="utf-8")
            out3 = StringIO()
            with redirect_stdout(out3):
                self.assertEqual(cli.run_status(project), 0)
            self.assertIn(f'{cmd} follow-up "状态流转测试"', out3.getvalue())

    def test_wheel_feedback_allows_chinese_suffix_and_rejects_arithmetic_tampering(self):
        entries = [{
            "填写页": "控制与验证", "行": 7, "B 字段": "驱动与控制策略", "G 用户状态": "用户已给",
            "D 用户原值": "绝对轮缘速度反馈，目标 0.40 m/s，误差尺度 0.10 m/s，限幅 [-1, +1] 乘各组额定扭矩，无反向命令。",
        }]
        for valid_expr in (
            "τ=τ额定×clamp((0.40−v_rim)/0.10,−1,+1)逐组计算",
            "τ=τ额定×clamp((0.40−v_rim)/0.10,−1,+1)（每组独立）",
            "（采用τ=τ额定×clamp((0.40−v_rim)/0.10,−1,+1)）",
        ):
            with self.subTest(valid=valid_expr):
                cand = {"整车设计": {"驱动与工作方式": [{"动作与条件": valid_expr}]}}
                self.assertEqual(feedback.wheel_feedback(cand, entries)["问题"], [])

        for tampered_expr in (
            "τ=τ额定*clamp((0.40-v_rim)/0.10,-1,+1)*2",
            "τ=τ额定*clamp((0.40-v_rim)/0.10,-1,+1)+5",
            "τ=τ额定*clamp((0.40-v_rim)/0.10,-1,+1)/2",
            "τ=τ额定*clamp((0.40-v_rim)/0.10,-1,+1)^2",
            "τ=τ额定×clamp((0.40−v_rim)/0.10,−1,+1)乘以2",
        ):
            with self.subTest(tampered=tampered_expr):
                cand = {"整车设计": {"驱动与工作方式": [{"动作与条件": tampered_expr}]}}
                self.assertTrue(feedback.wheel_feedback(cand, entries)["问题"])

    def test_reply_format_and_terrain_and_wrapper_error_hints(self):
        for phrase in ("业务时限：独立的顶层字符串键", "最低速度：独立的顶层字符串键",
                       "正整数 JSON 数值", "非空字符串，不是数组", "无阻断项时必须写 []",
                       "τ=τ额定×clamp", "初设近似，待实物核实"):
            self.assertIn(phrase, contract.REPLY_FORMAT)
        rules_text = (ROOT / "prompts" / "规格补全规则.txt").read_text(encoding="utf-8")
        for phrase in ("四类硬红线", "初设近似，待实物核实", "I_y = m(L²+H²)/12", "0.5·m_w·r²"):
            self.assertIn(phrase, rules_text)
        from terrain_mapping import map_terrain
        from week14.tests.test_component_assembly import MANIFEST as COMP_MANIFEST, PARAMETERS as COMP_PARAMS, fixture
        bad_mo = fixture().replace("cat(1,fill(stepRun,stepCount-3),{gap19,gap20})",
                                   "cat(1,fill(stepRun,1),{gap19,gap20})").encode("utf-8")
        with self.assertRaisesRegex(ValueError, r"cat\(1, fill\(stepRun, stepCount - 3\), \{gap19, gap20\}\)"):
            map_terrain(bad_mo, COMP_PARAMS)
        scaled_obs = fixture().replace("output Integer supportStepFront = vehicle.supportStep[front];",
                                       "output Real supportStepFront = 1.0 * vehicle.supportStep[front];")
        rep = assembly.check_wrapper(scaled_obs, COMP_MANIFEST)
        self.assertEqual(rep["status"], "FAIL")
        self.assertTrue(any("vehicle.supportStep" in issue and "1.0*" in issue for issue in rep["issues"]))

    def test_new_command_need_file_and_save_completion_next_hint(self):
        from design_runtime import save_completion
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            need_file = tmp_path / "多行任务.txt"
            need_text = "第一行：正向上楼\n第二行：正向下楼"
            need_file.write_text(need_text, encoding="utf-8")
            with patch.object(v13, "PROJECTS", tmp_path / "projects"), \
                    patch.object(sys, "argv", ["v13", "new", "文件任务测试", "--need-file", str(need_file)]):
                out = StringIO()
                with redirect_stdout(out):
                    rc = v13.main()
            self.assertEqual(rc, 0, out.getvalue())
            proj = tmp_path / "projects" / "文件任务测试"
            self.assertEqual((proj / "任务需求.txt").read_text(encoding="utf-8"), need_text)

            # Verify save_completion next-step hint on 设计待澄清
            preview = proj / "读表记录" / ("a" * 64) / ("预览-" + "b" * 64)
            preview.mkdir(parents=True)
            cand, entries = _reply()
            cand["需澄清事项"] = [{"事项": "缺少质量", "影响": "无法计算"}]
            raw = json.dumps({"choices": [{"finish_reason": "stop", "message": {
                "role": "assistant", "content": json.dumps(cand, ensure_ascii=False),
            }}]}).encode("utf-8")
            out2 = StringIO()
            with redirect_stdout(out2):
                code = save_completion(preview, raw, entries, fixture=True)
            cmd = cli.cli_cmd()
            self.assertEqual(code, 2)
            self.assertIn(f'{cmd} inspect-design "文件任务测试" --summary', out2.getvalue())
            self.assertIn(f'{cmd} correct-design "文件任务测试"', out2.getvalue())

    def test_d02_authorize_small_fee_max_output_and_adaptive_preview(self):
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            project = tmp_path / "小预算授权测试"
            project.mkdir()

            def make_args(**overrides):
                base = dict(
                    model="deepseek-flash", requests=8, repairs=3, single_input=600000, max_output=None,
                    timeout=1800, fee="0.50", hours=4.0, parse_limit=3, compile_limit=3, simulate_limit=3,
                    parse_timeout=180, compile_timeout=600, simulate_timeout=900,
                    proposal=None, reason="小预算单测", approval_note="批准", yes=True, force=True,
                )
                base.update(overrides)
                return SimpleNamespace(**base)

            # Generous --fee 2.00 keeps full 393216 output
            out_200 = StringIO()
            with redirect_stdout(out_200):
                self.assertEqual(cli.run_authorize(make_args(fee="2.00"), project), 0)
            shared_200 = json.loads((project / "执行授权" / "共享预算.json").read_bytes())
            self.assertEqual(shared_200["费用USD"], "2.00")
            self.assertEqual(shared_200["单次输出"], settings.MAX_OUTPUT_TOKENS)
            self.assertEqual(shared_200["单次输入"], 600000)

            # Small budget --fee 0.60 / 0.50 auto-lowers 单次输出 to preferred 131072 tier (reserve ~$0.169 <= 50% of fee)
            for fee_val in ("0.60", "0.50"):
                out_small = StringIO()
                with redirect_stdout(out_small):
                    self.assertEqual(cli.run_authorize(make_args(fee=fee_val), project), 0)
                shared_small_tier = json.loads((project / "执行授权" / "共享预算.json").read_bytes())
                self.assertEqual(shared_small_tier["费用USD"], fee_val)
                self.assertEqual(shared_small_tier["单次输出"], cli.PREFERRED_SMALL_BUDGET_OUTPUT)
                self.assertEqual(shared_small_tier["输出token"], 8 * cli.PREFERRED_SMALL_BUDGET_OUTPUT)
                self.assertIn("自动将单次输出上限安全下调", out_small.getvalue())

            # Tighter --fee 0.20 scales down below 131072 while staying >= MIN_OUTPUT_TOKENS (32768)
            out_20 = StringIO()
            with redirect_stdout(out_20):
                self.assertEqual(cli.run_authorize(make_args(fee="0.20"), project), 0)
            shared_20 = json.loads((project / "执行授权" / "共享预算.json").read_bytes())
            self.assertGreaterEqual(shared_20["单次输出"], settings.MIN_OUTPUT_TOKENS)
            self.assertLess(shared_20["单次输出"], cli.PREFERRED_SMALL_BUDGET_OUTPUT)
            self.assertEqual(shared_20["输出token"], 8 * shared_20["单次输出"])
            self.assertIn("自动将单次输出上限安全下调", out_20.getvalue())

            # Very tight --fee 0.10 clamps safely at MIN_OUTPUT_TOKENS (32768)
            out_10 = StringIO()
            with redirect_stdout(out_10):
                self.assertEqual(cli.run_authorize(make_args(fee="0.10"), project), 0)
            shared_10 = json.loads((project / "执行授权" / "共享预算.json").read_bytes())
            self.assertEqual(shared_10["单次输出"], settings.MIN_OUTPUT_TOKENS)

            # Explicit --max-output 65536 works and rejects below-minimum or unaffordable fee
            with redirect_stdout(StringIO()):
                self.assertEqual(cli.run_authorize(make_args(fee="0.50", max_output=65536), project), 0)
            shared_64k = json.loads((project / "执行授权" / "共享预算.json").read_bytes())
            self.assertEqual(shared_64k["单次输出"], 65536)
            with self.assertRaisesRegex(ValueError, "单次输出上限须为"):
                cli.run_authorize(make_args(fee="0.50", max_output=12000), project)
            with self.assertRaisesRegex(ValueError, "小于指定输出上限"):
                cli.run_authorize(make_args(fee="0.05", max_output=65536), project)

            # --fee 0.01 rejected (below typical_in + MIN_OUTPUT_TOKENS floor)
            with self.assertRaisesRegex(ValueError, "最低安全单次预留"):
                cli.run_authorize(make_args(fee="0.01"), project)

            # Verify preview under small budget (--fee 0.20) emits adaptive max_tokens that passes allocation()
            with redirect_stdout(StringIO()):
                self.assertEqual(cli.run_authorize(make_args(fee="0.20"), project), 0)
            shared_small = json.loads((project / "执行授权" / "共享预算.json").read_bytes())
            with patch.object(v13, "PROJECTS", tmp_path):
                with redirect_stdout(StringIO()):
                    v13.new_project(tmp_path / "小预算预览项目", v13.TEMPLATE, "测试正向上4级")
                proj2 = tmp_path / "小预算预览项目"
                with redirect_stdout(StringIO()):
                    self.assertEqual(cli.run_authorize(make_args(fee="0.20"), proj2), 0)
                    rec_dir = v13.prepare_input(proj2)
                    rc_prev = req_mod.prepare_preview(rec_dir, v13.TEMPLATE, v13.FORM)
                self.assertEqual(rc_prev, 0)
                preview_dir, req_sha = cli.resolve_preview_id(rec_dir, None)
                payload_bytes = (preview_dir / req_mod.REQUEST_FILE).read_bytes()
                payload_obj = json.loads(payload_bytes)
                self.assertGreaterEqual(payload_obj["max_tokens"], settings.MIN_OUTPUT_TOKENS)
                self.assertLessEqual(payload_obj["max_tokens"], shared_small["单次输出"])
                shared2 = json.loads((proj2 / "执行授权" / "共享预算.json").read_bytes())
                minted = http_mod._mint_first_approval(proj2, rec_dir.name, payload_bytes, shared2)
                deadline, timeout, _ = http_mod.allocation(minted, proj2, rec_dir.name, payload_bytes)
                http_mod.first_shared_budget(minted, shared2, deadline, timeout)

    def test_d07_d08_fallback_reasons_persisted_notices_core_outputs_and_settings(self):
        from week14.tests.test_planar_mapping import fixture as planar_fixture

        # 1. D-08: filter O1..O16 doc IDs, keep GENERIC_CORE_OUTPUTS + explicit non-O\d+ physical vars, parse solver settings
        version_doc_ids = {
            "输入记录": "a" * 64,
            "整车候选": {
                "字段清单": [
                    {"字段名": "已知车辆质量", "候选值": 80.9, "单位": "kg（含本次载荷）"},
                    {"字段名": "连续台阶数", "候选值": 20, "单位": "级/方向"},
                    {"字段名": "台阶高度", "候选值": 170, "单位": "mm"},
                    {"字段名": "踏步深度", "候选值": 280, "单位": "mm"},
                    {"字段名": "指定的建模与仿真设置", "单位": "文字",
                     "候选值": "观察窗 0–80 s；相对容差 1×10^-8、绝对容差 1×10^-10、最大步长 1×10^-3 s、采样间隔 20 ms。"},
                ],
                "所需观测": [
                    {"编号": "O1"}, {"编号": "O2"}, {"编号": "o16"},
                    {"编号": "armAngle"}, {"编号": "xBody"},
                ],
            },
        }
        spec_mixed = generation._extract_generic_mapping(version_doc_ids, {"任务原文": "爬楼"}, "测试")
        self.assertEqual(spec_mixed["outputs"], [*generation.GENERIC_CORE_OUTPUTS, "armAngle"])
        self.assertNotIn("O1", spec_mixed["outputs"])
        self.assertNotIn("o16", spec_mixed["outputs"])
        self.assertEqual(spec_mixed["settings"], {
            "stop_time_s": 80.0, "output_interval_s": 0.02, "intervals": 4000,
            "tolerance": 1e-8, "max_step_s": 0.001,
        })

        # Structured 入模数值参数 takes precedence over text solver settings
        version_struct = deepcopy(version_doc_ids)
        version_struct["整车候选"]["所需观测"] = [{"编号": "O1"}, {"编号": "O2"}]
        version_struct["整车候选"]["入模数值参数"] = {
            "stop_time_s": 120.0, "output_interval_s": 0.05, "max_step_s": 0.005, "tolerance": 1e-6,
        }
        spec_struct = generation._extract_generic_mapping(version_struct, {"任务原文": "爬楼"}, "测试")
        self.assertEqual(spec_struct["outputs"], generation.GENERIC_CORE_OUTPUTS)
        self.assertEqual(spec_struct["settings"], {
            "stop_time_s": 120.0, "output_interval_s": 0.05, "intervals": 2400,
            "tolerance": 1e-6, "max_step_s": 0.005,
        })

        for core_sig in generation.GENERIC_CORE_OUTPUTS:
            self.assertIn(core_sig, generation.SOURCE_FORMAT)
        self.assertIn("each", generation.SOURCE_FORMAT)

        # 2. D-07: PlanarMappingError.reasons persisted to 映射要求.json & distinct notices in generate()
        with TemporaryDirectory() as tmp:
            project = Path(tmp) / "回退诊断测试"
            rec_id = "1" * 64
            (project / "读表记录" / rec_id).mkdir(parents=True)

            # Case A: fixed-nose topology with missing inertia basis (NOT unsupported_topology)
            ver_missing, snap = planar_fixture()
            ver_missing["输入记录"] = rec_id
            ver_missing["请求SHA256"] = "2" * 64
            snap["三页规格"] = []
            rows_a = {r["字段名"]: r for r in ver_missing["整车候选"]["字段清单"]}
            rows_a["已知车辆质量"].update({"单位": "kg（含本次载荷）", "候选值": 51})
            rows_a["整车俯仰转动惯量"].update({"依据与假设": "未说明物理口径"})
            (project / "读表记录" / rec_id / "设计输入.json").write_bytes(req_mod.json_bytes(snap))

            design_a = "a" * 64
            _, req_a = generation.mapping(project, design_a, ver_missing)
            saved_a = json.loads((project / "生成条件" / design_a / "映射要求.json").read_bytes())
            self.assertEqual(saved_a["mapping_schema"], "confirmed_generic_v1")
            self.assertTrue(saved_a["planar_fallback_reasons"])
            self.assertFalse(any(r["code"] == "unsupported_topology" for r in saved_a["planar_fallback_reasons"]))
            self.assertTrue(any(r["code"] == "missing_inertia_basis" for r in saved_a["planar_fallback_reasons"]))

            class StopEarly(Exception):
                pass

            out_a = StringIO()
            with patch.object(generation, "load_confirmed_design", return_value={"设计版本": ver_missing}), \
                    patch.object(generation, "request", side_effect=StopEarly):
                with redirect_stdout(out_a), self.assertRaises(StopEarly):
                    generation.generate(project, design_a, allow_component=True)
            self.assertIn("固定轴平面映射存在具体参数或口径缺项", out_a.getvalue())
            self.assertIn("lockedPitchInertia", out_a.getvalue())

            # Case B: unsupported_topology (moving arm)
            ver_topo = deepcopy(ver_missing)
            rows_b = {r["字段名"]: r for r in ver_topo["整车候选"]["字段清单"]}
            rows_b["小车结构说明"]["候选值"] = "四轮带活动摆臂构型。"
            design_b = "b" * 64
            out_b = StringIO()
            with patch.object(generation, "load_confirmed_design", return_value={"设计版本": ver_topo}), \
                    patch.object(generation, "request", side_effect=StopEarly):
                with redirect_stdout(out_b), self.assertRaises(StopEarly):
                    generation.generate(project, design_b, allow_component=True)
            self.assertIn("当前车辆构型超出 V13Planar 固定轴平面组件范围", out_b.getvalue())
            self.assertIn("unsupported_topology", out_b.getvalue())

    def test_d10_d10b_resolve_sources_lineage_and_status_guidance_and_conclusion(self):
        import os
        import sqlite3

        with TemporaryDirectory() as tmp:
            project = Path(tmp) / "状态与源码解析测试"
            (project / "执行记录").mkdir(parents=True)
            src_root = project / "双源码"
            src_root.mkdir()

            def write_bundle(prefix: str, manifest_obj: dict, *, check_status: str | None = None, mtime: float | None = None) -> tuple[Path, str]:
                raw = req_mod.json_bytes(manifest_obj)
                m_sha = sha256(raw).hexdigest()
                folder = src_root / f"{prefix}-{m_sha}"
                folder.mkdir()
                (folder / "manifest.json").write_bytes(raw)
                (folder / "model.sysml").write_text("package P {}", encoding="utf-8")
                (folder / "model.mo").write_text("model M end M;", encoding="utf-8")
                if check_status is not None:
                    (folder / "装配核查.json").write_bytes(req_mod.json_bytes({"status": check_status}))
                if mtime is not None:
                    os.utime(folder, (mtime, mtime))
                return folder, m_sha

            # 1. Newer 生成-* must NOT be shadowed by older 装配-* with 装配核查.json PASS
            asm_dir, asm_sha = write_bundle("装配", {"model_name": "OldAsm", "component_manifest": {}},
                                            check_status="PASS", mtime=1_700_000_000.0)
            gen_dir, gen_sha = write_bundle("生成", {"model_name": "NewGen"}, mtime=1_700_000_100.0)
            self.assertEqual(cli.resolve_sources_dir(project, None), gen_dir)

            # Failed 装配-* (even newer mtime) is excluded
            write_bundle("装配", {"model_name": "BadAsm", "component_manifest": {}},
                         check_status="FAIL", mtime=1_700_000_200.0)
            self.assertEqual(cli.resolve_sources_dir(project, None), gen_dir)

            # 2. Same-millisecond lineage: child referencing parent_manifest_sha256 beats parent
            repaired_dir, repaired_sha = write_bundle(
                "生成",
                {"model_name": "NewGen", "parent_manifest_sha256": gen_sha, "failed_manifest_sha256": gen_sha},
                mtime=1_700_000_100.0,
            )
            self.assertEqual(cli.resolve_sources_dir(project, None), repaired_dir)

            # 3. Status on compile FAIL (for current manifest): shows OMC error summary & recommends correct-source modelica
            db = project / "执行记录" / "工具账本.sqlite"
            conn = sqlite3.connect(db)
            conn.execute(
                "CREATE TABLE attempts (operation TEXT, number INTEGER, source_sha256 TEXT, "
                "authority_sha256 TEXT, dependency INTEGER, started_utc TEXT, result TEXT)"
            )
            conn.execute(
                "INSERT INTO attempts VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("parse", 1, "s" * 64, "a" * 64, None, "2026-11-30T00:00:00+00:00",
                 json.dumps({"status": "PASS", "manifest_sha256": repaired_sha})),
            )
            conn.execute(
                "INSERT INTO attempts VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("compile", 1, "s" * 64, "a" * 64, 1, "2026-11-30T00:01:00+00:00",
                 json.dumps({
                     "status": "FAIL",
                     "manifest_sha256": repaired_sha,
                     "omc_error_lines": [
                         "[model.mo:10:1] Notification: From here:",
                         "[model.mo:10:3] Error: Non-array modification 'true' for array component 'fixed', possibly due to missing 'each'.",
                     ],
                     "omc_errors": "[model.mo:10:3] Error: Non-array modification 'true'",
                     "reason": "缺少 loadFile/checkModel/buildModel 的同次通过证据。",
                 })),
            )
            conn.commit()
            conn.close()

            cmd = cli.cli_cmd()
            out_comp_fail = StringIO()
            with redirect_stdout(out_comp_fail):
                self.assertEqual(cli.run_status(project), 0)
            txt_comp = out_comp_fail.getvalue()
            self.assertIn("Non-array modification 'true'", txt_comp)
            self.assertIn(f'{cmd} correct-source "状态与源码解析测试" --language modelica', txt_comp)

            # 4. After creating an even newer repaired source with no ledger runs yet -> recommends parse
            gen3_dir, gen3_sha = write_bundle(
                "生成",
                {"model_name": "NewGen", "parent_manifest_sha256": repaired_sha},
                mtime=1_700_000_300.0,
            )
            self.assertEqual(cli.resolve_sources_dir(project, None), gen3_dir)
            out_unparsed = StringIO()
            with redirect_stdout(out_unparsed):
                self.assertEqual(cli.run_status(project), 0)
            self.assertIn("工具记录：compile(#1:FAIL) | parse(#1:PASS)", out_unparsed.getvalue())
            self.assertIn(f'推荐下一步：{cmd} parse "状态与源码解析测试"', out_unparsed.getvalue())

            # 5. Status on parse FAIL -> recommends correct-source sysml (or modelica when only modelica fails)
            conn = sqlite3.connect(db)
            conn.execute(
                "INSERT INTO attempts VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("parse", 2, "s2" * 32, "a" * 64, None, "2026-11-30T00:02:00+00:00",
                 json.dumps({
                     "status": "FAIL",
                     "manifest_sha256": gen3_sha,
                     "sysml": {"status": "FAIL", "issues": ["line 3 extraneous input"]},
                 })),
            )
            conn.commit()
            conn.close()
            out_parse_sysml = StringIO()
            with redirect_stdout(out_parse_sysml):
                self.assertEqual(cli.run_status(project), 0)
            self.assertIn(f'{cmd} correct-source "状态与源码解析测试" --language sysml', out_parse_sysml.getvalue())

            # Modelica-only parse FAIL
            conn = sqlite3.connect(db)
            conn.execute(
                "INSERT INTO attempts VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("parse", 3, "s2" * 32, "a" * 64, None, "2026-11-30T00:03:00+00:00",
                 json.dumps({
                     "status": "FAIL",
                     "manifest_sha256": gen3_sha,
                     "sysml": {"status": "PASS"},
                     "parameter_mapping": {
                         "status": "FAIL",
                         "expected": {"vehicleMass": 50.0},
                         "sysml_system_literals": {"vehicleMass": 50.0},
                         "modelica_literals": {},
                         "missing_or_different": ["vehicleMass"],
                     },
                 })),
            )
            conn.commit()
            conn.close()
            out_parse_mo = StringIO()
            with redirect_stdout(out_parse_mo):
                self.assertEqual(cli.run_status(project), 0)
            self.assertIn(f'{cmd} correct-source "状态与源码解析测试" --language modelica', out_parse_mo.getvalue())

            # 6. D-10b: simulate PASS + trajectory with task.conclusion -> prints judge(PASS · 观察期内未完成)
            sim_dir = project / "sim_evidence"
            sim_dir.mkdir()
            (sim_dir / "readback-1.json").write_text(json.dumps({"status": "PASS"}), encoding="utf-8")
            (sim_dir / "trajectory-1.json").write_text(
                json.dumps({"analysis_status": "PASS", "task": {"conclusion": "观察期内未完成"}}, ensure_ascii=False),
                encoding="utf-8",
            )
            conn = sqlite3.connect(db)
            conn.execute(
                "INSERT INTO attempts VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("simulate", 1, "s2" * 32, "a" * 64, 1, "2026-11-30T00:04:00+00:00",
                 json.dumps({"status": "PASS", "manifest_sha256": gen3_sha, "evidence_dir": str(sim_dir)})),
            )
            conn.commit()
            conn.close()
            out_sim = StringIO()
            with redirect_stdout(out_sim):
                self.assertEqual(cli.run_status(project), 0)
            self.assertIn("读回与判读：readback(PASS) | judge(PASS · 观察期内未完成)", out_sim.getvalue())

            # Without task.conclusion -> keeps judge(PASS)
            (sim_dir / "trajectory-1.json").write_text(json.dumps({"analysis_status": "PASS"}), encoding="utf-8")
            out_sim_plain = StringIO()
            with redirect_stdout(out_sim_plain):
                self.assertEqual(cli.run_status(project), 0)
            self.assertIn("读回与判读：readback(PASS) | judge(PASS)\n", out_sim_plain.getvalue())

    def test_r4_7_status_reports_assembly_fail_and_readback_fail_and_source_hints(self):
        import sqlite3

        # 1. Design generation SOURCE_FORMAT clarifies noseFrontHeight definition
        self.assertIn("noseFrontHeight = zNose - zFront", generation.SOURCE_FORMAT)

        with TemporaryDirectory() as tmp:
            # 2. Project with only a failed 装配-* bundle -> status shows 装配核查：FAIL and does NOT suggest v13 parse
            proj_asm = Path(tmp) / "装配失败状态测试"
            asm_dir = proj_asm / "双源码" / ("装配-" + "a" * 64)
            asm_dir.mkdir(parents=True)
            manifest = {"model_name": "V13AssembledVehicle", "component_manifest": {"authority_mode": "shared_budget"}}
            (asm_dir / "manifest.json").write_bytes(req_mod.json_bytes(manifest))
            (asm_dir / "装配核查.json").write_bytes(req_mod.json_bytes({
                "status": "FAIL",
                "languages": {
                    "modelica": {
                        "status": "FAIL",
                        "issues": ["三轮按实际轮位核对数组失败：wheelInertia（预期按鼻/前/后轮位绑定 {wheelInertiaNose,wheelInertiaMain,wheelInertiaMain}）"],
                    },
                    "sysml": {"status": "PASS", "issues": []},
                },
            }))
            out_asm = StringIO()
            with redirect_stdout(out_asm):
                self.assertEqual(cli.run_status(proj_asm), 0)
            txt_asm = out_asm.getvalue()
            cmd = cli.cli_cmd()
            self.assertIn("装配核查：FAIL", txt_asm)
            self.assertIn("wheelInertia", txt_asm)
            self.assertNotIn(f'推荐下一步：{cmd} parse', txt_asm)

            # 3. Project with simulate PASS + readback FAIL (with and without trajectory) -> never says readback(未运行)
            proj_rb = Path(tmp) / "读回失败状态测试"
            (proj_rb / "执行记录").mkdir(parents=True)
            sim_dir = proj_rb / "sim_evidence"
            sim_dir.mkdir()
            (sim_dir / "readback-1.json").write_text(
                json.dumps({"status": "FAIL", "reason": "CSV 第 2 行高度差与轮心坐标不一致。"}, ensure_ascii=False),
                encoding="utf-8",
            )
            db = proj_rb / "执行记录" / "工具账本.sqlite"
            conn = sqlite3.connect(db)
            conn.execute(
                "CREATE TABLE attempts (operation TEXT, number INTEGER, source_sha256 TEXT, "
                "authority_sha256 TEXT, dependency INTEGER, started_utc TEXT, result TEXT)"
            )
            conn.execute(
                "INSERT INTO attempts VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("simulate", 1, "s" * 64, "a" * 64, 1, "2026-12-01T00:00:00+00:00",
                 json.dumps({"status": "PASS", "evidence_dir": str(sim_dir)})),
            )
            conn.commit()
            conn.close()

            out_rb_only = StringIO()
            with redirect_stdout(out_rb_only):
                self.assertEqual(cli.run_status(proj_rb), 0)
            txt_rb_only = out_rb_only.getvalue()
            self.assertIn("读回与判读：readback(FAIL · CSV 第 2 行高度差与轮心坐标不一致。)", txt_rb_only)
            self.assertNotIn("readback(未运行)", txt_rb_only)
            self.assertNotIn(f'推荐下一步：{cmd} readback', txt_rb_only)

            (sim_dir / "trajectory-1.json").write_text(
                json.dumps({"analysis_status": "EVIDENCE_INSUFFICIENT", "task": {"conclusion": "证据不足"}}, ensure_ascii=False),
                encoding="utf-8",
            )
            out_rb_judge = StringIO()
            with redirect_stdout(out_rb_judge):
                self.assertEqual(cli.run_status(proj_rb), 0)
            txt_rb_judge = out_rb_judge.getvalue()
            self.assertIn(
                "读回与判读：readback(FAIL · CSV 第 2 行高度差与轮心坐标不一致。) | judge(EVIDENCE_INSUFFICIENT · 证据不足)",
                txt_rb_judge,
            )
            self.assertNotIn("readback(未运行)", txt_rb_judge)

    def test_r5_5_readback_failure_guidance_in_design_correct_design_and_status(self):
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            projects_root = tmp_path / "projects"

            def run_v13(*argv: str) -> tuple[int, str]:
                out = StringIO()
                with patch.object(v13, "PROJECTS", projects_root), \
                        patch.object(sys, "argv", ["v13", *argv]), \
                        redirect_stdout(out):
                    rc = v13.main()
                return rc, out.getvalue()

            rc_new, _ = run_v13("new", "r55_proj", "--need", "平坦台架前行 1 m。")
            self.assertEqual(rc_new, 0)
            rc_prev, _ = run_v13("preview", "r55_proj")
            self.assertEqual(rc_prev, 0)

            bad_fixture = tmp_path / "bad_reply.json"
            bad_fixture.write_bytes(req_mod.json_bytes({
                "id": "bad-json-test",
                "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": '{"整车设计": [truncated'}}],
            }))

            cmd = cli.cli_cmd()
            # 1. design on 回复读取失败 prints correct-design next step
            rc_des, out_des = run_v13("design", "r55_proj", "--fixture", str(bad_fixture))
            self.assertEqual(rc_des, 1)
            self.assertIn("设计状态：回复读取失败", out_des)
            self.assertIn(f'下一步：{cmd} correct-design "r55_proj" --issue "请按严格合法JSON重新输出"', out_des)

            # 2. status on 回复读取失败 recommends correct-design (NOT inspect-design)
            rc_st, out_st = run_v13("status", "r55_proj")
            self.assertEqual(rc_st, 0)
            self.assertIn("最新设计读回：回复读取失败", out_st)
            self.assertIn(f'推荐下一步：{cmd} correct-design "r55_proj" --issue "请按严格合法JSON重新输出"', out_st)
            self.assertNotIn("inspect-design", out_st)

            # 3. correct-design returning 1 (回复读取失败) also prints correct-design next step
            with patch("design_followup.repair_design", return_value=1):
                rc_cor, out_cor = run_v13("correct-design", "r55_proj", "--issue", "重出JSON")
            self.assertEqual(rc_cor, 1)
            self.assertIn(f'下一步：{cmd} correct-design "r55_proj" --issue "请按严格合法JSON重新输出"', out_cor)

            # 4. When latest readback is 设计待澄清, status still recommends inspect-design --summary
            import os
            proj_dir = projects_root / "r55_proj"
            record = cli.resolve_record_dir(proj_dir, None)
            preview_dir, req_sha = cli.resolve_preview_id(record, None)
            _, _, entries = v13.bound_request(record, req_sha, v13.TEMPLATE, v13.FORM)
            clarify_cand, _ = _reply()
            clarify_cand["需澄清事项"] = [{"事项": "缺少质量", "影响": "无法建模"}]
            clarify_fixture = tmp_path / "clarify_reply.json"
            clarify_fixture.write_bytes(req_mod.json_bytes({
                "id": "clarify-test",
                "choices": [{"finish_reason": "stop", "message": {
                    "role": "assistant", "content": json.dumps(clarify_cand, ensure_ascii=False),
                }}],
            }))
            before_chks = set(preview_dir.glob("核查-*"))
            rc_des2, _ = run_v13("design", "r55_proj", "--fixture", str(clarify_fixture))
            self.assertEqual(rc_des2, 2)
            new_chk, = set(preview_dir.glob("核查-*")) - before_chks
            os.utime(new_chk, (1_800_000_000.0, 1_800_000_000.0))

            rc_st2, out_st2 = run_v13("status", "r55_proj")
            self.assertEqual(rc_st2, 0)
            self.assertIn("最新设计读回：设计待澄清", out_st2)
            self.assertIn(f'{cmd} inspect-design "r55_proj" --summary', out_st2)

    def test_r5_7_status_reports_simulate_fail_summary_and_guidance(self):
        import sqlite3

        with TemporaryDirectory() as tmp:
            # 1. Standalone generated source: simulate FAIL with TimeoutExpired + Chattering detected
            proj = Path(tmp) / "r57_standalone"
            (proj / "执行记录").mkdir(parents=True)
            manifest = {"model_name": "StandaloneClimb"}
            m_raw = req_mod.json_bytes(manifest)
            m_sha = sha256(m_raw).hexdigest()
            src_dir = proj / "双源码" / f"生成-{m_sha}"
            src_dir.mkdir(parents=True)
            (src_dir / "manifest.json").write_bytes(m_raw)
            (src_dir / "model.sysml").write_text("package P {}", encoding="utf-8")
            (src_dir / "model.mo").write_text("model StandaloneClimb end StandaloneClimb;", encoding="utf-8")

            sim_ev = proj / "sim_fail_ev"
            sim_ev.mkdir()
            (sim_ev / "tool-result.json").write_bytes(req_mod.json_bytes({
                "status": "FAIL",
                "manifest_sha256": m_sha,
                "evidence_dir": str(sim_ev),
                "process": {
                    "status": "FAIL",
                    "launched": True,
                    "timed_out": True,
                    "error": "TimeoutExpired",
                    "timeout_s": 900.0,
                },
            }))
            (sim_ev / "simulation.stdout.log").write_text(
                "stdout | info | Start solving\n"
                "stdout | warning | Chattering detected around time 1.200..1.201 (100 state events in a row)\n"
                "stdout | warning | Chattering detected around time 4.567..4.568 (100 state events in a row)\n",
                encoding="utf-8",
            )
            (sim_ev / "simulation.stderr.log").write_text("", encoding="utf-8")

            db = proj / "执行记录" / "工具账本.sqlite"
            conn = sqlite3.connect(db)
            conn.execute(
                "CREATE TABLE attempts (operation TEXT, number INTEGER, source_sha256 TEXT, "
                "authority_sha256 TEXT, dependency INTEGER, started_utc TEXT, result TEXT)"
            )
            conn.execute(
                "INSERT INTO attempts VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("parse", 1, "s" * 64, "a" * 64, None, "2026-12-01T00:00:00+00:00",
                 json.dumps({"status": "PASS", "manifest_sha256": m_sha})),
            )
            conn.execute(
                "INSERT INTO attempts VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("compile", 1, "s" * 64, "a" * 64, 1, "2026-12-01T00:01:00+00:00",
                 json.dumps({"status": "PASS", "manifest_sha256": m_sha})),
            )
            conn.execute(
                "INSERT INTO attempts VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("simulate", 1, "s" * 64, "a" * 64, 1, "2026-12-01T00:02:00+00:00",
                 json.dumps({"status": "FAIL", "manifest_sha256": m_sha, "evidence_dir": str(sim_ev)})),
            )
            conn.commit()
            conn.close()

            out_sa = StringIO()
            with redirect_stdout(out_sa):
                self.assertEqual(cli.run_status(proj), 0)
            txt_sa = out_sa.getvalue()
            cmd = cli.cli_cmd()
            self.assertIn("仿真失败摘要：", txt_sa)
            self.assertIn("TimeoutExpired", txt_sa)
            self.assertIn("Chattering detected around time 4.567", txt_sa)
            self.assertIn(f'推荐下一步：{cmd} correct-source "r57_standalone" --language modelica', txt_sa)
            self.assertNotIn(f'推荐下一步：{cmd} simulate', txt_sa)

            # 2. Component assembly source: simulate FAIL advises inspecting logs/parameters, NOT blindly rerunning simulate or correct-source
            proj_comp = Path(tmp) / "r57_component"
            (proj_comp / "执行记录").mkdir(parents=True)
            comp_manifest = {"model_name": "V13AssembledVehicle", "component_manifest": {"authority_mode": "shared_budget"}}
            cm_raw = req_mod.json_bytes(comp_manifest)
            cm_sha = sha256(cm_raw).hexdigest()
            comp_src = proj_comp / "双源码" / f"装配-{cm_sha}"
            comp_src.mkdir(parents=True)
            (comp_src / "manifest.json").write_bytes(cm_raw)
            (comp_src / "model.sysml").write_text("package P {}", encoding="utf-8")
            (comp_src / "model.mo").write_text("model V13AssembledVehicle end V13AssembledVehicle;", encoding="utf-8")
            comp_ev = proj_comp / "sim_comp_ev"
            comp_ev.mkdir()
            (comp_ev / "simulation.stderr.log").write_text(
                "LOG_ASSERT | error | Division by zero at time 2.5\n", encoding="utf-8"
            )
            db2 = proj_comp / "执行记录" / "工具账本.sqlite"
            conn2 = sqlite3.connect(db2)
            conn2.execute(
                "CREATE TABLE attempts (operation TEXT, number INTEGER, source_sha256 TEXT, "
                "authority_sha256 TEXT, dependency INTEGER, started_utc TEXT, result TEXT)"
            )
            conn2.execute(
                "INSERT INTO attempts VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("compile", 1, "s" * 64, "a" * 64, 1, "2026-12-01T00:01:00+00:00",
                 json.dumps({"status": "PASS", "manifest_sha256": cm_sha})),
            )
            conn2.execute(
                "INSERT INTO attempts VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("simulate", 1, "s" * 64, "a" * 64, 1, "2026-12-01T00:02:00+00:00",
                 json.dumps({
                     "status": "FAIL",
                     "manifest_sha256": cm_sha,
                     "evidence_dir": str(comp_ev),
                     "process": {"status": "FAIL", "returncode": 1, "timed_out": False},
                 })),
            )
            conn2.commit()
            conn2.close()

            out_comp = StringIO()
            with redirect_stdout(out_comp):
                self.assertEqual(cli.run_status(proj_comp), 0)
            txt_comp = out_comp.getvalue()
            self.assertIn("仿真失败摘要：", txt_comp)
            self.assertIn("Division by zero", txt_comp)
            self.assertNotIn(f"{cmd} simulate", txt_comp)
            self.assertNotIn(f"{cmd} correct-source", txt_comp)
            self.assertIn("失败日志", txt_comp)

    def test_ux1_preview_review_brief_and_confirm_next_steps(self):
        from openpyxl import load_workbook
        import design_review as review_mod
        from week14.tests.test_design_contract import _field

        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            projects_root = tmp_path / "projects"

            def run_v13(*argv: str) -> tuple[int, str]:
                out = StringIO()
                with patch.object(v13, "PROJECTS", projects_root), \
                        patch.object(sys, "argv", ["v13", *argv]), \
                        redirect_stdout(out):
                    rc = v13.main()
                return rc, out.getvalue()

            self.assertEqual(run_v13("new", "ux1_proj", "--need", "平坦台架前行 1 m。")[0], 0)

            cmd = cli.cli_cmd()
            # 1. read still prints 下一步：{cmd} preview
            rc_read, out_read = run_v13("read", "ux1_proj")
            self.assertEqual(rc_read, 0)
            self.assertIn(f'下一步：{cmd} preview "ux1_proj"', out_read)

            # 2. preview has NO misleading 下一步：{cmd} preview and ends with 下一步：{cmd} design
            rc_prev, out_prev = run_v13("preview", "ux1_proj")
            self.assertEqual(rc_prev, 0, out_prev)
            self.assertNotIn(f"下一步：{cmd} preview", out_prev)
            self.assertTrue(
                out_prev.strip().splitlines()[-1].startswith(f'下一步：{cmd} design "ux1_proj"'),
                out_prev,
            )

            # Prepare a valid 可供审阅 candidate with 入模数值参数
            proj_dir = projects_root / "ux1_proj"
            record = cli.resolve_record_dir(proj_dir, None)
            preview_dir, req_sha = cli.resolve_preview_id(record, None)
            _, _, entries = v13.bound_request(record, req_sha, v13.TEMPLATE, v13.FORM)

            cand, _ = _reply()
            cand["字段清单"] = [
                _field(row, None, row["模板单位或口径"], "未指定", None, row["J 用途"]) for row in entries
            ]
            cand["入模数值参数"] = {
                "俯仰惯量口径": "轮组锁定",
                "bodyMass": 65.0,
                "contactK": 1000000.0,
                "slipScale": 0.01,
                "求解器": "DASSL",
            }
            good_fixture = tmp_path / "good_reply.json"
            good_fixture.write_bytes(req_mod.json_bytes({
                "id": "ux1-good-reply",
                "choices": [{"finish_reason": "stop", "message": {
                    "role": "assistant", "content": json.dumps(cand, ensure_ascii=False),
                }}],
            }))
            rc_des, out_des = run_v13("design", "ux1_proj", "--fixture", str(good_fixture))
            self.assertEqual(rc_des, 0, out_des)

            # 3. v13 review --brief writes complete Excel & 终端审阅.txt, prints concise stdout
            rc_brief, out_brief = run_v13("review", "ux1_proj", "--brief")
            self.assertEqual(rc_brief, 0, out_brief)
            self.assertIn("入模数值参数", out_brief)
            self.assertIn("bodyMass (kg)：65.0", out_brief)
            self.assertIn("需澄清事项", out_brief)
            self.assertIn("审阅 Excel：", out_brief)
            self.assertIn("终端摘录：", out_brief)
            self.assertIn("设计SHA256：", out_brief)
            last_brief_line = out_brief.strip().splitlines()[-1]
            self.assertIn("下一步：", last_brief_line)
            self.assertIn(f'{cmd} confirm "ux1_proj"', last_brief_line)
            self.assertNotIn("规格填写与候选", out_brief)

            # Verify full disk artifacts exist and are complete (zero omission)
            design_id = cli.resolve_design_id(proj_dir, None)
            plan_dir = req_mod.locate_saved(proj_dir / "设计审阅", "方案", design_id)
            full_terminal = (plan_dir / review_mod.TERMINAL).read_text(encoding="utf-8")
            self.assertIn("规格填写与候选", full_terminal)
            self.assertIn("入模数值参数", full_terminal)
            self.assertLess(len(out_brief), len(full_terminal))
            wb = load_workbook(plan_dir / review_mod.WORKBOOK, data_only=False, read_only=True)
            try:
                self.assertEqual(wb.sheetnames, ["整车设计", "设计参数", "验证与修订"])
                param_cells = [cell.value for row in wb["设计参数"].iter_rows() for cell in row]
                self.assertIn("规格填写与候选", param_cells)
                self.assertIn("入模数值参数", param_cells)
                self.assertIn(65.0, param_cells)
            finally:
                wb.close()

            # 4. Default review (without --brief) prints full review and ends with 下一步：...confirm...
            rc_full, out_full = run_v13("review", "ux1_proj")
            self.assertEqual(rc_full, 0, out_full)
            self.assertIn("规格填写与候选", out_full)
            self.assertIn(f'{cmd} confirm "ux1_proj"', out_full.strip().splitlines()[-1])

            # 5. confirm prints 下一步：{cmd} generate
            rc_conf, out_conf = run_v13("confirm", "ux1_proj", "--actor", "测试用户", "--test-user", "--approve")
            self.assertEqual(rc_conf, 0, out_conf)
            self.assertTrue(
                out_conf.strip().splitlines()[-1] == f'下一步：{cmd} generate "ux1_proj"',
                out_conf,
            )

    def test_r6_4_review_next_step_status_newer_readback_and_revise_brief(self):
        import design_review as review_mod
        from design_runtime import save_completion
        from openpyxl import load_workbook
        from week14.tests.test_design_contract import _field

        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            projects_root = tmp_path / "projects"

            def run_v13(*argv: str) -> tuple[int, str]:
                out = StringIO()
                with patch.object(v13, "PROJECTS", projects_root), \
                        patch.object(sys, "argv", ["v13", *argv]), \
                        redirect_stdout(out):
                    rc = v13.main()
                return rc, out.getvalue()

            self.assertEqual(run_v13("new", "r64_proj", "--need", "平坦台架前行 1 m。")[0], 0)
            self.assertEqual(run_v13("preview", "r64_proj")[0], 0)

            proj_dir = projects_root / "r64_proj"
            record = cli.resolve_record_dir(proj_dir, None)
            preview_dir, req_sha = cli.resolve_preview_id(record, None)
            _, _, entries = v13.bound_request(record, req_sha, v13.TEMPLATE, v13.FORM)

            cand, _ = _reply()
            for part in cand["整车设计"]["部件"]:
                if part["编号"] == "滚轮":
                    part["名称"] = "前主轮组"
            cand["整车设计"]["部件"].append({
                "编号": "辅助轴组", "名称": "鼻轮组", "数量": 1, "安装位置": "底座前部", "依据": "示例",
            })
            cand["整车设计"]["连接"].append({
                "编号": "辅助轮轴", "端点": ["底座", "辅助轴组"], "端点端口": ["auxMount", "hub"],
                "关节类型": "转动副", "转轴与自由度": "绕横向 y 轴 1 个转动自由度",
                "驱动与反作用": "从动，反扭矩作用于底座",
                "连接与运动": "绕横轴转动", "安装与限位": "连续转动", "依据": "示例",
            })
            cand["字段清单"] = [
                _field(row, None, row["模板单位或口径"], "未指定", None, row["J 用途"]) for row in entries
            ]

            def save_service(payload_content: str, round_num: int, expected_rc: int):
                raw = req_mod.json_bytes({
                    "id": f"r64-round-{round_num}",
                    "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": payload_content}}],
                })
                with redirect_stdout(StringIO()):
                    rc = save_completion(preview_dir, raw, entries, fixture=False)
                self.assertEqual(rc, expected_rc)
                if round_num == 0:
                    action = proj_dir / "执行记录" / "首次整车设计"
                    launch = {"输入记录": record.name, "请求SHA256": req_sha}
                    req_used = req_sha
                else:
                    action = proj_dir / "执行记录" / f"后续-{round_num:02d}"
                    req_used = sha256(f"r64-{round_num}".encode()).hexdigest()
                    launch = {
                        "动作": "整车设计纠错", "输入记录": record.name,
                        "请求SHA256": req_used, "原始请求SHA256": req_sha,
                        "执行授权": {"状态": "已批准"},
                    }
                (action / "响应").mkdir(parents=True, exist_ok=True)
                (action / "启动.json").write_bytes(req_mod.json_bytes(launch))
                (action / "响应" / "HTTP.json").write_bytes(req_mod.json_bytes({
                    "请求SHA256": req_used, "HTTP状态": 200, "原始回复SHA256": sha256(raw).hexdigest(),
                }))
                (action / "响应" / "原始回复.json").write_bytes(raw)

            # Round 0: publish v1 review
            cmd = cli.cli_cmd()
            save_service(json.dumps(cand, ensure_ascii=False), 0, 0)
            rc_rev, out_rev = run_v13("review", "r64_proj", "--brief")
            self.assertEqual(rc_rev, 0, out_rev)
            # (a) _review_next_step distinguishes AI revision vs locked Excel edit
            last_line = out_rev.strip().splitlines()[-1]
            self.assertIn(f'{cmd} correct-design "r64_proj"', last_line)
            self.assertIn(f"{cmd} new <新项目> --from", last_line)
            v1_id = cli.resolve_design_id(proj_dir, None)

            # (c) v13 revise --brief outputs [本版修改], concise summary, trailing 下一步, AND writes complete disk files
            rc_rv, out_rv = run_v13(
                "revise", "r64_proj", "--brief",
                "--request-text", "增列鼻轮与前主轮高度差",
                "--add-observation", "nose-height-difference",
            )
            self.assertEqual(rc_rv, 0, out_rv)
            self.assertIn("[本版修改]", out_rv)
            self.assertIn("增列鼻轮与前主轮高度差", out_rv)
            self.assertNotIn("规格填写与候选", out_rv)
            self.assertIn("下一步：", out_rv.strip().splitlines()[-1])
            v2_id = cli.resolve_design_id(proj_dir, None)
            self.assertNotEqual(v2_id, v1_id)
            plan_dir = req_mod.locate_saved(proj_dir / "设计审阅", "方案", v2_id)
            self.assertIn("规格填写与候选", (plan_dir / review_mod.TERMINAL).read_text(encoding="utf-8"))
            wb = load_workbook(plan_dir / review_mod.WORKBOOK, data_only=False, read_only=True)
            try:
                self.assertEqual(wb.sheetnames, ["整车设计", "设计参数", "验证与修订"])
            finally:
                wb.close()

            # (b-1) Newer 后续-01 is 设计待澄清 -> status warns & does NOT recommend confirm
            clarify = deepcopy(cand)
            clarify["需澄清事项"] = [{"事项": "质量冲突", "影响": "无法建模"}]
            save_service(json.dumps(clarify, ensure_ascii=False), 1, 2)
            rc_s1, out_s1 = run_v13("status", "r64_proj")
            self.assertEqual(rc_s1, 0)
            self.assertIn("告警：最新修订（后续-01", out_s1)
            self.assertIn("设计待澄清", out_s1)
            self.assertIn(f"旧版 {v2_id[:16]}...", out_s1)
            self.assertIn(f'推荐下一步：{cmd} inspect-design "r64_proj" --summary', out_s1)
            self.assertNotIn(f'推荐下一步：{cmd} confirm', out_s1)

            # (b-2) Newer 后续-02 is 回复读取失败 -> status warns & recommends correct-design (NOT confirm)
            save_service('{"整车设计": [truncated', 2, 1)
            rc_s2, out_s2 = run_v13("status", "r64_proj")
            self.assertEqual(rc_s2, 0)
            self.assertIn("告警：最新修订（后续-02", out_s2)
            self.assertIn("回复读取失败", out_s2)
            self.assertIn(f'推荐下一步：{cmd} correct-design "r64_proj"', out_s2)
            self.assertNotIn(f'推荐下一步：{cmd} confirm', out_s2)

            # (b-3) Newer 后续-03 is 可供审阅 -> status notes newer reply & recommends review --brief (NOT confirm)
            updated = deepcopy(cand)
            updated["任务摘要"] = "修订后平稳前行 1 m。"
            save_service(json.dumps(updated, ensure_ascii=False), 3, 0)
            rc_s3, out_s3 = run_v13("status", "r64_proj")
            self.assertEqual(rc_s3, 0)
            self.assertIn("提示：存在更新一轮可供审阅回复（后续-03", out_s3)
            self.assertIn(f'推荐下一步：{cmd} review "r64_proj" --brief', out_s3)
            self.assertNotIn(f'推荐下一步：{cmd} confirm', out_s3)

            # After running review to advance current design to 后续-03 -> status recommends confirm
            self.assertEqual(run_v13("review", "r64_proj", "--brief")[0], 0)
            rc_s4, out_s4 = run_v13("status", "r64_proj")
            self.assertEqual(rc_s4, 0)
            self.assertIn(f'推荐下一步：{cmd} confirm "r64_proj"', out_s4)

    def test_r6_6_ps1_launcher_runs_help_and_preserves_less_than_arg(self):
        import subprocess

        ps1 = v13.ROOT / "v13.ps1"
        self.assertTrue(ps1.is_file(), f"missing {ps1}")
        body = ps1.read_text(encoding="utf-8")
        self.assertIn("v13.py", body)
        self.assertIn("$LASTEXITCODE", body)

        res_help = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1), "--help"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
        self.assertEqual(res_help.returncode, 0, res_help.stderr)
        self.assertIn("usage: v13", res_help.stdout)

        res_lt = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1), "status", "bad<name>"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
        self.assertEqual(res_lt.returncode, 1)
        self.assertIn("项目名称", res_lt.stderr)

    def test_m31_status_multibody_label_and_correct_source_guidance(self):
        import sqlite3

        with TemporaryDirectory() as tmp:
            # 1. Multibody assembly simulate FAIL -> displays 通用多体装配 and recommends correct-source --language modelica
            proj_sim = Path(tmp) / "m31_mb_sim_fail"
            (proj_sim / "执行记录").mkdir(parents=True)
            mb_manifest = {
                "model_name": "V13MultiBodyVehicle",
                "component_manifest": {"library_kind": "v13_multibody", "authority_mode": "shared_budget"},
            }
            m_raw = req_mod.json_bytes(mb_manifest)
            m_sha = sha256(m_raw).hexdigest()
            src_dir = proj_sim / "双源码" / f"装配-{m_sha}"
            src_dir.mkdir(parents=True)
            (src_dir / "manifest.json").write_bytes(m_raw)
            (src_dir / "model.sysml").write_text("package P {}", encoding="utf-8")
            (src_dir / "model.mo").write_text("model V13MultiBodyVehicle end V13MultiBodyVehicle;", encoding="utf-8")
            sim_ev = proj_sim / "sim_ev"
            sim_ev.mkdir()
            (sim_ev / "simulation.stdout.log").write_text(
                "stdout | warning | Chattering detected around time 1.50..1.51\n", encoding="utf-8"
            )

            db = proj_sim / "执行记录" / "工具账本.sqlite"
            conn = sqlite3.connect(db)
            conn.execute(
                "CREATE TABLE attempts (operation TEXT, number INTEGER, source_sha256 TEXT, "
                "authority_sha256 TEXT, dependency INTEGER, started_utc TEXT, result TEXT)"
            )
            conn.execute(
                "INSERT INTO attempts VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("compile", 1, "s" * 64, "a" * 64, 1, "2026-12-02T00:01:00+00:00",
                 json.dumps({"status": "PASS", "manifest_sha256": m_sha})),
            )
            conn.execute(
                "INSERT INTO attempts VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("simulate", 1, "s" * 64, "a" * 64, 1, "2026-12-02T00:02:00+00:00",
                 json.dumps({
                     "status": "FAIL",
                     "manifest_sha256": m_sha,
                     "evidence_dir": str(sim_ev),
                     "component_manifest": mb_manifest["component_manifest"],
                     "process": {"status": "FAIL", "returncode": 1, "timed_out": False},
                 })),
            )
            conn.commit()
            conn.close()

            out_sim = StringIO()
            with redirect_stdout(out_sim):
                self.assertEqual(cli.run_status(proj_sim), 0)
            txt_sim = out_sim.getvalue()
            cmd = cli.cli_cmd()
            self.assertIn("通用多体装配", txt_sim)
            self.assertIn("仿真失败摘要：", txt_sim)
            self.assertIn("Chattering detected", txt_sim)
            self.assertIn(f'推荐下一步：{cmd} correct-source "m31_mb_sim_fail" --language modelica', txt_sim)

            # 2. Multibody 装配核查.json FAIL (modelica) -> recommends correct-source --language modelica
            proj_chk = Path(tmp) / "m31_mb_check_fail"
            chk_dir = proj_chk / "双源码" / f"装配-{m_sha}"
            chk_dir.mkdir(parents=True)
            (chk_dir / "manifest.json").write_bytes(m_raw)
            (chk_dir / "装配核查.json").write_bytes(req_mod.json_bytes({
                "status": "FAIL",
                "languages": {
                    "modelica": {"status": "FAIL", "issues": ["缺少必需的轮组/机构指令赋值：noseSlider_cmdS"]},
                    "sysml": {"status": "PASS", "issues": []},
                },
            }))
            out_chk = StringIO()
            with redirect_stdout(out_chk):
                self.assertEqual(cli.run_status(proj_chk), 0)
            txt_chk = out_chk.getvalue()
            self.assertIn("通用多体装配", txt_chk)
            self.assertIn("装配核查：FAIL", txt_chk)
            self.assertIn(f'推荐下一步：{cmd} correct-source "m31_mb_check_fail" --language modelica', txt_chk)

            # 3. Multibody 装配核查.json FAIL (sysml-only) -> recommends correct-source --language sysml
            (chk_dir / "装配核查.json").write_bytes(req_mod.json_bytes({
                "status": "FAIL",
                "languages": {
                    "modelica": {"status": "PASS", "issues": []},
                    "sysml": {"status": "FAIL", "issues": ["SysML 缺少连接用法"]},
                },
            }))
            out_sys = StringIO()
            with redirect_stdout(out_sys):
                self.assertEqual(cli.run_status(proj_chk), 0)
            self.assertIn(f'推荐下一步：{cmd} correct-source "m31_mb_check_fail" --language sysml', out_sys.getvalue())

    def test_m5_p1_2_status_reports_pending_receipt_lock_without_contradiction(self):
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with patch.object(v13, "PROJECTS", tmp_path):
                with redirect_stdout(StringIO()):
                    v13.new_project(tmp_path / "未明回执状态测试", v13.TEMPLATE, "平地前行 1 m")
                proj = tmp_path / "未明回执状态测试"
                auth_args = SimpleNamespace(
                    model="deepseek-flash", requests=8, repairs=3, single_input=600000, max_output=None,
                    timeout=1800, fee="0.60", hours=4.0, parse_limit=3, compile_limit=3, simulate_limit=3,
                    parse_timeout=180, compile_timeout=600, simulate_timeout=900,
                    proposal=None, reason="小预算状态测试", approval_note="批准", yes=True, force=True,
                )
                with redirect_stdout(StringIO()):
                    self.assertEqual(cli.run_authorize(auth_args, proj), 0)
                    rec = v13.prepare_input(proj)
                    self.assertEqual(req_mod.prepare_preview(rec, v13.TEMPLATE, v13.FORM), 0)
                shared = json.loads((proj / "执行授权" / "共享预算.json").read_bytes())
                self.assertEqual(shared["单次输出"], 131072)

                # 构造一条已建连后未取得 HTTP 回执的锁定记录（含旧口径高输入上限 + 实际费用保守预留USD）
                slot = proj / "执行记录" / "首次整车设计"
                slot.mkdir(parents=True)
                (slot / "启动.json").write_bytes(req_mod.json_bytes({
                    "请求SHA256": "1" * 64,
                    "输入记录": rec.name,
                    "共享预算编号": shared["编号"],
                    "启动UTC": "2026-12-03T04:00:00+00:00",
                    "费用保守预留USD": "0.1750",
                    "执行授权": {
                        "动作": "首次整车设计",
                        "输入上限": 600000,
                        "输出上限": 131072,
                        "输入单价USD每百万": "0.30",
                        "输出单价USD每百万": "1.20",
                    },
                }))
                (slot / "传输错误.json").write_bytes(req_mod.json_bytes({
                    "阶段": "接收响应中",
                    "已外发请求": True,
                    "错误类型": "ConnectionResetError",
                    "错误摘要": "ConnectionResetError: peer reset",
                    "时间UTC": "2026-12-03T04:01:00+00:00",
                }))

                out = StringIO()
                with redirect_stdout(out):
                    self.assertEqual(cli.run_status(proj), 0)
                txt = out.getvalue()
                self.assertIn("单次输出=131072", txt)
                self.assertIn("估算费用上界 US$0.1750 / US$0.60", txt)
                self.assertIn("未明回执锁定", txt)
                self.assertIn("ConnectionResetError: peer reset", txt)
                cmd = cli.cli_cmd()
                self.assertNotIn(f'推荐下一步：{cmd} design "未明回执状态测试" --live', txt)
                self.assertIn("核对 DeepSeek 控制台账单", txt)


if __name__ == "__main__":
    unittest.main()
