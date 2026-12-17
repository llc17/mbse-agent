"""Exercise review and confirmation with a new local project and an invented reply."""

import argparse
from contextlib import redirect_stdout
from copy import deepcopy
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

from openpyxl import load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import design_review as review
from design_request import REQUEST_FILE, build_request, json_bytes, prepare_preview, read_snapshot, save_files
from design_runtime import bound_request, read_completion, save_completion
from v13 import prepare_input
from week14.tests.test_design_contract import _field, _reply


class ReviewTests(unittest.TestCase):
    def setUp(self):
        # Keep temporary directories inside week14 (sandbox-writable) with short prefix.
        workspace = TemporaryDirectory(dir=review.ROOT, prefix="t")
        self.addCleanup(workspace.cleanup)
        self.project = Path(workspace.name) / "审阅项目"
        self.project.mkdir()
        self.form = self.project / review.FORM
        self.form.write_bytes(review.TEMPLATE.read_bytes())
        (self.project / "任务需求.txt").write_text("平坦台架上从静止前行 1 m。", encoding="utf-8")
        self.parser = argparse.ArgumentParser()
        review.add_review_commands(self.parser.add_subparsers(dest="command", required=True))
        with redirect_stdout(StringIO()):
            record = prepare_input(self.project)
            prepare_preview(record, review.TEMPLATE, review.FORM)
        self.preview = next(record.glob("预览-*"))
        self.request_id = self.preview.name.removeprefix("预览-")
        _, _, self.fields = bound_request(record, self.request_id, review.TEMPLATE, review.FORM)
        self.candidate, _ = _reply()
        for part in self.candidate["整车设计"]["部件"]:
            if part["编号"] == "滚轮":
                part["名称"] = "前主轮组"
        self.candidate["整车设计"]["部件"].append(
            {"编号": "辅助轴组", "名称": "鼻轮组", "数量": 1, "安装位置": "底座前部",
             "依据": "合成台架的示例安装位置"}
        )
        self.candidate["整车设计"]["连接"].append(
            {"编号": "辅助轮轴", "端点": ["底座", "辅助轴组"], "端点端口": ["auxMount", "hub"],
             "关节类型": "转动副", "转轴与自由度": "绕横向 y 轴 1 个转动自由度",
             "驱动与反作用": "从动或独立驱动，反扭矩作用于底座",
             "连接与运动": "绕横轴转动",
             "安装与限位": "辅助轴与底座相连，连续转动", "依据": "合成台架的示例连接"}
        )
        self.candidate["字段清单"] = [
            _field(row, None, row["模板单位或口径"], "未指定", None, row["J 用途"]) for row in self.fields
        ]
        self.raw = json_bytes({"id": "合成测试", "choices": [{"finish_reason": "stop", "message": {
            "role": "assistant", "content": json_bytes(self.candidate).decode("utf-8"),
        }}]})
        with redirect_stdout(StringIO()):
            self.assertEqual(save_completion(self.preview, self.raw, self.fields, fixture=True), 0)
        result = next(self.preview.glob("核查-*"))
        result_id = sha256((result / review.READBACK).read_bytes()).hexdigest()
        self.binding = ["--record", record.name, "--request", self.request_id, "--result", result_id]
        self.review_dir = self.project / "设计审阅"

    def command(self, name, *options):
        args = self.parser.parse_args([name, self.project.name, *options])
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(review.run_review_command(args, self.project), 0)
        return output.getvalue()

    def show(self):
        text = self.command("review", *self.binding)
        return text.rsplit("设计SHA256：", 1)[1].strip()

    def test_compact_layout_and_evidence_references(self):
        draft = deepcopy(self.candidate)
        draft.pop("字段清单")
        draft["字段引用"] = [[1, "用户给定", "@D", "@U", "@I；本轮补充", "@J", None]]
        expressions = draft["整车设计"].pop("仿真表达")
        draft["仿真表达"] = expressions
        entries = deepcopy(self.fields)
        entries[0]["I 本次依据"] = "原表依据"
        envelope = json.loads(self.raw)

        def decode():
            envelope["choices"][0]["message"]["content"] = json.dumps(draft)
            return read_completion(json_bytes(envelope), entries, {})

        normalized = decode()
        self.assertEqual(normalized["字段清单"][0]["依据与假设"], "原表依据；本轮补充")
        self.assertEqual(normalized["整车设计"]["仿真表达"], expressions)
        draft["整车设计"]["仿真表达"] = []
        with self.assertRaisesRegex(ValueError, "两处仿真表达"):
            decode()
        draft["逐行引用"] = []
        with self.assertRaisesRegex(ValueError, "来源不唯一"):
            decode()

    def test_only_recovers_one_missing_group_delimiter(self):
        envelope = json.loads(self.raw)
        base = json.dumps(self.candidate, ensure_ascii=False, separators=(",", ":"))
        pattern = '},"完成判据":'
        self.assertIn(pattern, base)
        content = base.replace(pattern, ',"完成判据":', 1)
        envelope["choices"][0]["message"]["content"] = content
        report = {}
        self.assertEqual(read_completion(json_bytes(envelope), self.fields, report), self.candidate)
        self.assertEqual(report["读回格式整理"]["位置"], base.index(pattern))
        envelope["choices"][0]["message"]["content"] = content[:-10]
        with self.assertRaises(ValueError):
            read_completion(json_bytes(envelope), self.fields, {})

    def test_recovers_missing_brace_before_structured_params_and_hoists_nested_params(self):
        # 复现 B560闭环对照02 实测缺陷：整车设计对象在 "入模数值参数" 前漏写闭合 '}' 时，
        # 必须把 '}' 补在 "入模数值参数" 前，绝不能将 "入模数值参数" 误吞入 "整车设计"。
        sample_params = {
            "俯仰惯量口径": "轮组锁定",
            "bodyMass": 80.9,
            "pitchInertia": 7.88,
            "轮组": [
                {"id": "mainFront", "名称": "前主轮", "挂载点": "chassis", "dx": 0.28, "dz": 0.0,
                 "radius": 0.18, "wheelInertia": 0.16, "driven": True, "torqueLimit": 100.0},
            ],
            "地形": {"类型": "纯上", "firstRiserX": 5.0, "stepCount": 6, "stepRise": 0.155, "stepRun": 0.29},
        }
        cand_with_params = {}
        for k, v in self.candidate.items():
            cand_with_params[k] = deepcopy(v)
            if k == "整车设计":
                cand_with_params["入模数值参数"] = deepcopy(sample_params)
        base = json.dumps(cand_with_params, ensure_ascii=False, separators=(",", ":"))
        pattern = '},"入模数值参数":'
        self.assertIn(pattern, base)
        broken = base.replace(pattern, ',"入模数值参数":', 1)
        envelope = json.loads(self.raw)
        envelope["choices"][0]["message"]["content"] = broken
        report = {}
        recovered = read_completion(json_bytes(envelope), self.fields, report)
        self.assertEqual(recovered.get("入模数值参数"), sample_params)
        self.assertNotIn("入模数值参数", recovered["整车设计"])
        self.assertEqual(report["读回格式整理"]["位置"], base.index(pattern))
        self.assertEqual(report["读回格式整理"]["补入字符"], "}")

        # 语法合法但模型误把 "入模数值参数" 嵌套进 "整车设计" 时，normalize_layout 应自动提升至顶层
        nested = deepcopy(self.candidate)
        nested["整车设计"]["入模数值参数"] = deepcopy(sample_params)
        envelope["choices"][0]["message"]["content"] = json.dumps(nested, ensure_ascii=False, separators=(",", ":"))
        hoist_report = {}
        hoisted = read_completion(json_bytes(envelope), self.fields, hoist_report)
        self.assertEqual(hoisted.get("入模数值参数"), sample_params)
        self.assertNotIn("入模数值参数", hoisted["整车设计"])
        self.assertTrue(hoist_report["读回格式整理"]["提升入模数值参数"])

        # 若顶层与整车设计内两处 "入模数值参数" 内容冲突，必须拒绝
        conflict = deepcopy(nested)
        conflict["入模数值参数"] = {**deepcopy(sample_params), "bodyMass": 99.0}
        envelope["choices"][0]["message"]["content"] = json.dumps(conflict, ensure_ascii=False, separators=(",", ":"))
        with self.assertRaisesRegex(ValueError, "两处入模数值参数"):
            read_completion(json_bytes(envelope), self.fields, {})

    def test_current_preview_and_legacy_review(self):
        current = json.loads((self.preview / REQUEST_FILE).read_bytes())
        self.assertEqual((current["model"], current["thinking"], current["reasoning_effort"], current["max_tokens"]),
                         ("deepseek-flash", {"type": "enabled"}, "max", 393216))
        record = self.preview.parent
        design, fields = read_snapshot(record, review.TEMPLATE, review.FORM)
        old_payload = json_bytes(build_request(design, fields, historical=True))
        old_id = sha256(old_payload).hexdigest()
        old_preview = save_files(record, "预览", {REQUEST_FILE: old_payload}, old_id)
        _, payload, entries = bound_request(record, old_id, review.TEMPLATE, review.FORM)
        self.assertEqual(payload, old_payload)
        self.assertEqual(entries, self.fields)
        with redirect_stdout(StringIO()):
            self.assertEqual(save_completion(old_preview, self.raw, entries, fixture=True), 0)
        result_dir = next(old_preview.glob("核查-*"))
        result = sha256((result_dir / review.READBACK).read_bytes()).hexdigest()
        self.assertIn("设计SHA256：", self.command("review", "--record", record.name, "--request", old_id,
                                                "--result", result))

    def saved_inspection(self, draft):
        envelope = json.loads(self.raw)
        envelope["choices"][0]["message"]["content"] = json_bytes(draft).decode("utf-8")
        old_reports = set(self.preview.glob("核查-*"))
        with redirect_stdout(StringIO()):
            self.assertEqual(save_completion(self.preview, json_bytes(envelope), self.fields, fixture=True), 2)
        source, = set(self.preview.glob("核查-*")) - old_reports
        result_id = sha256((source / review.READBACK).read_bytes()).hexdigest()
        destination = self.project / "待澄清审阅" / f"候选-{result_id}"
        return source, destination, [*self.binding[:-1], result_id]

    def save_amendment(self, source, changes, **overrides):
        readback_raw = (source / review.READBACK).read_bytes()
        readback = json.loads(readback_raw)
        approval = {
            "项目": self.project.name, "输入记录": readback["输入记录"],
            "请求SHA256": readback["请求SHA256"], "读回结果SHA256": sha256(readback_raw).hexdigest(),
            "原始回复SHA256": readback["原始回复SHA256"], "批准原文": "确认",
            "范围": "订正合成试验观测的引用", "改动": changes,
        }
        raw = json_bytes(dict(approval, **overrides))
        digest = sha256(raw).hexdigest()
        authorization = self.project / "执行授权"
        authorization.mkdir(exist_ok=True)
        path = authorization / f"本地修订-{digest}.json"
        path.write_bytes(raw)
        return digest, path

    def test_amendment_replays_through_review_observation_and_confirm(self):
        draft = deepcopy(self.candidate)
        draft["完成判据"][0]["观测编号"] = ["不存在的编号"]
        source, _, binding = self.saved_inspection(draft)
        originals = {name: (source / name).read_bytes() for name in (review.READBACK, review.DRAFT)}
        changes = [{"路径": ["完成判据", 0, "观测编号"], "原值": ["不存在的编号"],
                    "新值": ["位移"], "依据": "判据使用被测装配件的前向位移"}]
        digest, authorization = self.save_amendment(source, changes)
        options = [*binding, "--amendment", digest]
        text = self.command("amend-design", *options)
        base_id = text.rsplit("设计SHA256：", 1)[1].strip()
        self.assertIn("原读回状态\n设计待澄清", text)
        self.assertIn(digest, text)
        self.assertIn(changes[0]["依据"], text)
        self.assertEqual(self.command("amend-design", *options), text)
        self.assertEqual(self.command("review", *binding), text)
        self.assertFalse(any(self.review_dir.glob("确认-*")))
        for name, raw in originals.items():
            self.assertEqual((source / name).read_bytes(), raw)
        base = json.loads((self.review_dir / f"方案-{base_id}" / review.VERSION).read_bytes())
        self.assertEqual(base["整车候选"], self.candidate)
        self.assertEqual(base["修改"]["改动"], changes)
        alternate, _ = self.save_amendment(source, changes, 范围="替换既有批准")
        with self.assertRaisesRegex(ValueError, "一次本地修订"):
            self.command("amend-design", *binding, "--amendment", alternate)

        revised = self.command("revise", "--design", base_id, "--request-text", "增列轮心高度差",
                               "--add-observation", "nose-height-difference")
        current = revised.rsplit("设计SHA256：", 1)[1].strip()
        self.assertEqual(self.command("amend-design", *options), revised)
        self.command("confirm", "--design", current, "--actor", "测试用户", "--test-user", "--approve")
        saved = review.load_confirmed_design(self.project, current, allow_fixture=True)["设计版本"]
        self.assertEqual(saved["上一版"], base_id)
        self.assertEqual(saved[review.AMENDMENT_ID], digest)
        self.assertEqual(saved["整车候选"]["所需观测"][-1]["编号"], review.OBSERVATION_ID)
        authorization.write_bytes(authorization.read_bytes() + b" ")
        with self.assertRaisesRegex(ValueError, "摘要不一致"):
            review.load_confirmed_design(self.project, current, allow_fixture=True)

    def test_amendment_requires_bound_approval_and_resolves_all_missing_items(self):
        draft = deepcopy(self.candidate)
        draft["需澄清事项"] = [{"事项": "前轴尺寸冲突", "影响": "接触位置"}]
        source, _, binding = self.saved_inspection(draft)
        changes = [{"路径": ["需澄清事项"], "原值": draft["需澄清事项"], "新值": [], "依据": "与输入核对"}]
        cases = [
            (changes, {"批准原文": "待审阅"}, "匹配的批准"),
            (changes, {"原始回复SHA256": "a" * 64}, "匹配的批准"),
            ([dict(changes[0], 原值=[])], {}, "原值与原草案不一致"),
            ([dict(changes[0], 路径=["需澄清事项", 0, "影响"], 原值="接触位置", 新值="运动范围")],
             {}, "仍缺少可供审阅"),
        ]
        for edits, overrides, error in cases:
            with self.subTest(error=error):
                approval, _ = self.save_amendment(source, edits, **overrides)
                with self.assertRaisesRegex(ValueError, error):
                    self.command("amend-design", *binding, "--amendment", approval)
        self.assertFalse(any(self.review_dir.glob("方案-*")))

    def test_amendment_preserves_user_fields_and_task_thresholds(self):
        candidate, entries = _reply()
        def change(path, old, new):
            return {"路径": path, "原值": old, "新值": new, "依据": "合成例的核对依据"}
        allowed = [
            change(["字段清单", 1, "待核影响"], "当前轨迹仅说明平整试验面上的运动", "仅适用平整试验面"),
            change(["字段清单", 2, "候选值"], "初始位置", "底座起点"),
        ]
        review._amend_candidate(candidate, allowed, entries)
        self.assertEqual(candidate["字段清单"][2]["候选值"], "底座起点")
        for forbidden in (
            change(["字段清单", 0, "候选值"], 0, 1),
            change(["字段清单", 2, "用户原值"], None, "底座起点"),
            change(["完成判据", 0, "判据"], "前向位移达到 1 m", "前向位移达到 0.5 m"),
            change(["最低速度"], "未指定", "0.5 m/s"),
        ):
            with self.subTest(path=forbidden["路径"]), self.assertRaisesRegex(ValueError, "超出候选订正范围"):
                review._amend_candidate(candidate, [forbidden], entries)
        with self.assertRaisesRegex(ValueError, "原值与原草案不一致"):
            review._amend_candidate(candidate, [change(["整车设计", "部件", 0, "数量"], True, 2)], entries)

    def test_inspection_preserves_blocked_design_and_binding_without_confirmation(self):
        original = self.form.read_bytes()
        ready_id = self.show()
        draft = deepcopy(self.candidate)
        issue = "轮组尺寸存在冲突，原方案标出 120 mm 和 140 mm。"
        draft["需澄清事项"] = [{"事项": issue, "影响": "轮胎接触几何需要澄清。"}]
        draft["整车设计"]["空间布置"][0]["位置与范围"] = "前轴距 120 mm / 140 mm"
        draft["字段清单"][1]["候选值"] = {"模型原文": "120 mm / 140 mm"}
        source, destination, binding = self.saved_inspection(draft)
        text = self.command("inspect-design", *binding)
        self.assertIn("设计待澄清", text)
        self.assertIn("未确认", text)
        self.assertIn(issue, text)
        self.assertIn("前轴距 120 mm / 140 mm", text)
        self.assertEqual(self.form.read_bytes(), original)
        self.assertEqual(self.show(), ready_id)
        for name in (review.READBACK, review.DRAFT):
            self.assertEqual((destination / name).read_bytes(), (source / name).read_bytes())
        self.assertEqual(self.command("inspect-design", *binding), text)
        with self.assertRaisesRegex(ValueError, "缺少已绑定的可供审阅"):
            self.command("review", *binding)
        with self.assertRaisesRegex(ValueError, "过期"):
            self.command("confirm", "--design", binding[-1], "--actor", "测试用户", "--test-user", "--approve")
        self.assertFalse(any(self.review_dir.glob("确认-*")))
        self.assertFalse((self.project / "执行授权").exists())

        workbook = load_workbook(destination / review.INSPECTION_WORKBOOK, read_only=True)
        try:
            cells = [cell.value for row in workbook["整车设计"].iter_rows() for cell in row]
            self.assertIn("未确认", cells)
            self.assertIn("六组整车设计草案已返回", cells)
            cells = [cell.value for row in workbook["验证与澄清"].iter_rows() for cell in row]
            self.assertIn(issue, cells)
        finally:
            workbook.close()

    def test_inspection_reports_parameter_only_rejects_ready_and_preserves_state(self):
        source, destination, binding = self.saved_inspection({"字段清单": self.candidate["字段清单"]})
        text = self.command("inspect-design", *binding)
        self.assertIn("只有参数", text)
        self.assertIn("无完整整车设计草案", text)
        self.assertEqual((destination / review.READBACK).read_bytes(), (source / review.READBACK).read_bytes())
        self.assertFalse(self.review_dir.exists())
        with self.assertRaisesRegex(ValueError, "没有待澄清"):
            self.command("inspect-design", *self.binding)
        _, empty_destination, empty_binding = self.saved_inspection({"需澄清事项": [
            {"事项": "缺少候选字段", "影响": "待补资料"},
        ]})
        with self.assertRaisesRegex(ValueError, "没有完整草案"):
            self.command("inspect-design", *empty_binding)
        self.assertFalse(empty_destination.exists())

    def test_revision_is_displayed_and_only_current_version_can_be_confirmed(self):
        original_workbook = self.form.read_bytes()
        first_id = self.show()
        request_text = "请增列鼻轮组轮心相对前主轮组轮心的竖向高度差，单位 m。"
        text = self.command("revise", "--design", first_id, "--request-text", request_text,
                            "--add-observation", "nose-height-difference")
        second_id = text.rsplit("设计SHA256：", 1)[1].strip()
        self.assertNotEqual(first_id, second_id)
        self.assertEqual(self.show(), second_id)
        self.assertEqual(self.form.read_bytes(), original_workbook)
        formula = "z(辅助轴组, t) - z(滚轮, t)"
        self.assertIn(formula, text)
        self.assertIn(request_text, text)

        workbook_path = self.review_dir / f"方案-{second_id}" / review.WORKBOOK
        wb = load_workbook(workbook_path, data_only=False, read_only=True)
        self.addCleanup(wb.close)
        self.assertEqual(wb.sheetnames, ["整车设计", "设计参数", "验证与修订"])
        summary = [cell.value for row in wb["整车设计"].iter_rows() for cell in row]
        self.assertIn(second_id, summary)
        changes = [cell.value for row in wb["验证与修订"].iter_rows() for cell in row]
        self.assertTrue(any(isinstance(value, str) and formula in value for value in changes))
        self.assertIn(request_text, changes)

        approval = ["--actor", "测试用户", "--test-user", "--approve"]
        with self.assertRaisesRegex(ValueError, "过期"):
            self.command("confirm", "--design", first_id, *approval)
        with self.assertRaisesRegex(ValueError, "--approve"):
            self.command("confirm", "--design", second_id, *approval[:-1])
        self.command("confirm", "--design", second_id, *approval)
        folder = self.review_dir / f"确认-{second_id}"
        initial = (folder / review.RECEIPT).read_bytes()
        self.command("confirm", "--design", second_id, *approval)
        self.assertEqual((folder / review.RECEIPT).read_bytes(), initial)
        with self.assertRaisesRegex(ValueError, "仅供软件检查"):
            review.load_confirmed_design(self.project, second_id)
        record = review.load_confirmed_design(self.project, second_id, allow_fixture=True)
        self.assertEqual(record["确认回执"]["请求SHA256"], self.request_id)
        self.assertTrue(record["确认回执"]["测试用户"])
        design = record["设计版本"]
        self.assertEqual(design["上一版"], first_id)
        self.assertEqual(design["修改"]["用户请求原文"], request_text)
        self.assertIsNone(design["修改"]["原值"])
        revised = design["整车候选"]
        self.assertEqual(revised["所需观测"].pop()["计算式"], formula)
        self.assertEqual(revised, self.candidate)

    def test_changed_workbook_and_modified_readback_cannot_be_confirmed(self):
        design_id = self.show()
        workbook = self.review_dir / f"方案-{design_id}" / review.WORKBOOK
        previous = workbook.read_bytes()
        workbook.write_bytes(previous + b"tampered")
        with self.assertRaisesRegex(ValueError, "摘要不一致"):
            self.command("confirm", "--design", design_id, "--actor", "测试用户", "--test-user", "--approve")
        workbook.write_bytes(previous)
        result = review.locate_saved(self.preview, "核查", self.binding[-1]) / "设计草案.json"
        edited = json.loads(result.read_bytes())
        edited["最低速度"] = "2 m/s"
        result.write_bytes(json_bytes(edited))
        with self.assertRaisesRegex(ValueError, "保存的设计草案"):
            self.command("confirm", "--design", design_id, "--actor", "测试用户", "--test-user", "--approve")

    def test_correction_must_match_original_request_and_approved_execution(self):
        root = self.project / "执行记录"
        action = root / "后续-01"
        response = action / "响应"
        response.mkdir(parents=True)
        revised_request = "c" * 64
        raw_id = sha256(self.raw).hexdigest()
        launch = {"动作": "整车设计纠错", "输入记录": self.binding[1], "请求SHA256": revised_request,
                  "原始请求SHA256": self.request_id, "执行授权": {"状态": "已批准"}}
        (action / "启动.json").write_bytes(json_bytes(launch))
        (response / "HTTP.json").write_bytes(json_bytes({"请求SHA256": revised_request, "HTTP状态": 200,
                                                        "原始回复SHA256": raw_id}))
        (response / "原始回复.json").write_bytes(self.raw)
        args = self.project, self.binding[1], self.request_id, raw_id
        self.assertEqual(review._actual_reply_evidence(*args),
                         {"回复登记": "后续-01", "实际回复请求SHA256": revised_request})
        for change in ({"原始请求SHA256": "a" * 64}, {"动作": "双源码生成"}, {"执行授权": {"状态": "待批准"}}):
            with self.subTest(change=change):
                (action / "启动.json").write_bytes(json_bytes(dict(launch, **change)))
                with self.assertRaisesRegex(ValueError, "缺少唯一匹配"):
                    review._actual_reply_evidence(*args)

    def saved_service_reply(self, candidate, number, exit_code):
        envelope = json.loads(self.raw)
        envelope["choices"][0]["message"]["content"] = json_bytes(candidate).decode("utf-8")
        envelope["id"] = f"合成服务回复-{number}"
        raw = json_bytes(envelope)
        existing = set(self.preview.glob("核查-*"))
        output = StringIO()
        with redirect_stdout(output):
            code = save_completion(self.preview, raw, self.fields, fixture=False)
        self.assertEqual(code, exit_code, output.getvalue())
        saved, = set(self.preview.glob("核查-*")) - existing
        action = self.project / "执行记录" / f"后续-{number:02d}"
        response = action / "响应"
        response.mkdir(parents=True)
        request_id = sha256(str(number).encode()).hexdigest()
        (action / "启动.json").write_bytes(json_bytes({
            "动作": "整车设计纠错", "输入记录": self.preview.parent.name, "请求SHA256": request_id,
            "原始请求SHA256": self.request_id, "执行授权": {"状态": "已批准"},
        }))
        (response / "HTTP.json").write_bytes(json_bytes({
            "请求SHA256": request_id, "HTTP状态": 200, "原始回复SHA256": sha256(raw).hexdigest(),
        }))
        (response / "原始回复.json").write_bytes(raw)
        binding = ["--record", self.preview.parent.name, "--request", self.request_id,
                   "--result", sha256((saved / review.READBACK).read_bytes()).hexdigest()]
        return binding, saved

    def test_user_review_correction_keeps_original_field_and_replays_published_lineage(self):
        workbook = load_workbook(self.form)
        sheet = workbook["控制与验证"]
        locked = "保持同一有符号轮速反馈。"
        sheet["D7"], sheet["G7"] = locked, "用户锁定"
        sheet["I7"], sheet["J7"] = "原表策略", "建模条件"
        workbook.save(self.form)
        workbook.close()
        before_workbook = self.form.read_bytes()
        with redirect_stdout(StringIO()):
            record = prepare_input(self.project)
            prepare_preview(record, review.TEMPLATE, review.FORM)
        self.preview, = record.glob("预览-*")
        self.request_id = self.preview.name.removeprefix("预览-")
        _, _, self.fields = bound_request(record, self.request_id, review.TEMPLATE, review.FORM)
        original = deepcopy(self.candidate)
        original["字段清单"] = [
            _field(row, locked, "文字", "用户给定", "原表策略", row["J 用途"])
            if row["D 用户原值"] == locked else
            _field(row, None, row["模板单位或口径"], "未指定", None, row["J 用途"])
            for row in self.fields
        ]
        old_binding, _ = self.saved_service_reply(original, 1, 0)
        draft = deepcopy(original)
        row, = [item for item in draft["字段清单"] if item["用户原值"] == locked]
        wrong = "正向误差经限幅后驱动。"
        row["候选值"] = wrong
        row["依据与假设"] = "服务误称改动原表反馈方向"
        old_text = "静止或欠速给正向额定"
        new_text = "静止时给正向额定，欠速按误差驱动并受额定限幅"
        action = draft["整车设计"]["驱动与工作方式"][0]
        action["动作与条件"] = "τ=clamp((0.40−v)/0.10,−1,+1)；" + old_text + "。 Feedback limited."
        earlier, _ = self.saved_service_reply(draft, 2, 2)
        binding, source = self.saved_service_reply(draft, 3, 2)
        report_draft = (source / review.DRAFT).read_bytes()
        options = ["--restore-field", "控制与验证!D7", "--replace-text", old_text, new_text,
                   "--replace-text", "Feedback limited.", "Feedback is torque-limited.",
                   "--actor", "测试用户", "--test-user", "--reason", "保留原表并澄清限幅文字"]
        with self.assertRaisesRegex(ValueError, "须先展示"):
            self.command("review-correction", *binding, *options)
        previous = self.command("review", *old_binding).rsplit("设计SHA256：", 1)[1].strip()
        parent = self.review_dir / f"方案-{previous}"
        previous_raw = (parent / review.VERSION).read_bytes()
        with self.assertRaisesRegex(ValueError, "最新回复"):
            self.command("review-correction", *earlier, *options)
        with self.assertRaisesRegex(ValueError, "仍缺少可供审阅"):
            self.command("review-correction", *binding, *options[2:])
        with self.assertRaisesRegex(ValueError, "恰好出现一次"):
            self.command("review-correction", *binding, *options, "--replace-text", "前向位移达到", "距起点前行")
        with self.assertRaisesRegex(ValueError, "不得修改数值或公式"):
            self.command("review-correction", *binding, *options, "--replace-text", "clamp", "scale")
        self.assertEqual(self.command("review", *old_binding).rsplit("设计SHA256：", 1)[1].strip(), previous)
        text = self.command("review-correction", *binding, *options)
        current = text.rsplit("设计SHA256：", 1)[1].strip()
        self.assertNotEqual(current, previous)
        self.assertEqual(self.command("review-correction", *binding, *options), text)
        self.assertEqual(self.command("review", *binding), text)
        self.assertFalse(any(self.review_dir.glob("确认-*")))
        self.assertEqual(self.form.read_bytes(), before_workbook)
        self.assertEqual((source / review.DRAFT).read_bytes(), report_draft)
        self.assertEqual((parent / review.VERSION).read_bytes(), previous_raw)
        self.assertFalse((self.project / "执行授权").exists())
        revised = json.loads((self.review_dir / f"方案-{current}" / review.VERSION).read_bytes())
        change = revised["修改"]
        self.assertEqual(revised["上一版"], previous)
        self.assertEqual(change["订正者"], "测试用户")
        self.assertTrue(change["测试用户"])
        self.assertEqual([change["改动"][0][key] for key in ("原值", "新值")], [wrong, locked])
        self.assertEqual([change["改动"][1][key] for key in ("原值", "新值")],
                         ["服务误称改动原表反馈方向", "原表策略"])
        self.assertEqual(revised["整车候选"]["字段清单"], original["字段清单"])
        self.assertEqual(revised["整车候选"]["完成判据"], original["完成判据"])
        self.assertIn("τ=clamp((0.40−v)/0.10,−1,+1)；" + new_text, text)
        self.assertIn("Feedback is torque-limited.", text)

        text = self.command("revise", "--design", current, "--request-text", "增列鼻轮高度差",
                            "--add-observation", "nose-height-difference")
        observed = text.rsplit("设计SHA256：", 1)[1].strip()
        self.assertEqual(self.command("review", *binding), text)
        self.command("confirm", "--design", observed, "--actor", "测试用户", "--test-user", "--approve")
        saved = review.load_confirmed_design(self.project, observed)
        self.assertEqual(saved["设计版本"]["上一版"], current)
        with self.assertRaisesRegex(ValueError, "当前设计仍未确认"):
            self.command("review-correction", *binding, *options)
        (source / review.DRAFT).write_bytes(report_draft + b" ")
        with self.assertRaisesRegex(ValueError, "保存的设计草案"):
            review.load_confirmed_design(self.project, observed)

    def test_d03_markdown_fence_stripping_and_truncation_guard(self):
        envelope = json.loads(self.raw)
        raw_json = json.dumps(self.candidate, ensure_ascii=False, separators=(",", ":"))
        envelope["choices"][0]["message"]["content"] = f"```json\n{raw_json}\n```"
        fenced_raw = json_bytes(envelope)
        report = {}
        parsed = read_completion(fenced_raw, self.fields, report)
        self.assertEqual(parsed, self.candidate)
        self.assertTrue(report["读回格式整理"]["去除围栏"])

        # Fenced AND missing one closing brace -> recovers both and records both
        pattern = '},"完成判据":'
        self.assertIn(pattern, raw_json)
        envelope["choices"][0]["message"]["content"] = "```json\n" + raw_json.replace(pattern, ',"完成判据":', 1) + "\n```"
        combo_report = {}
        self.assertEqual(read_completion(json_bytes(envelope), self.fields, combo_report), self.candidate)
        self.assertTrue(combo_report["读回格式整理"]["去除围栏"])
        self.assertEqual(combo_report["读回格式整理"]["补入字符"], "}")

        # Truncated fence without closing delimiter MUST still fail
        envelope["choices"][0]["message"]["content"] = "```json\n" + raw_json[:-10]
        with self.assertRaises(ValueError):
            read_completion(json_bytes(envelope), self.fields, {})

        # End-to-end save_completion -> review -> confirm works cleanly on fenced reply
        existing = set(self.preview.glob("核查-*"))
        with redirect_stdout(StringIO()):
            self.assertEqual(save_completion(self.preview, fenced_raw, self.fields, fixture=True), 0)
        saved, = set(self.preview.glob("核查-*")) - existing
        result_id = sha256((saved / review.READBACK).read_bytes()).hexdigest()
        # Use a clean review_dir to publish the fenced reply directly
        binding = ["--record", self.preview.parent.name, "--request", self.request_id, "--result", result_id]
        text = self.command("review", *binding)
        design_id = text.rsplit("设计SHA256：", 1)[1].strip()
        self.command("confirm", "--design", design_id, "--actor", "测试用户", "--test-user", "--approve")
        confirmed = review.load_confirmed_design(self.project, design_id, allow_fixture=True)
        self.assertEqual(confirmed["设计版本"]["整车候选"], self.candidate)

    def test_d03_source_category_whitespace_normalization_in_read_completion(self):
        # 1. 字段清单 form: "AI选值" and "AI推算" normalized in-place
        draft = deepcopy(self.candidate)
        draft["字段清单"][0].update({"来源类别": "AI选值", "候选值": "平地前行", "单位": "文字",
                                    "依据与假设": "初设近似，待实物核实", "用途": "本次任务"})
        draft["字段清单"][1].update({"来源类别": "AI推算", "候选值": 10, "单位": "s",
                                    "依据与假设": "初设近似，待实物核实", "用途": "本次任务"})
        envelope = json.loads(self.raw)
        envelope["choices"][0]["message"]["content"] = json_bytes(draft).decode("utf-8")
        report = {}
        normalized = read_completion(json_bytes(envelope), self.fields, report)
        self.assertEqual(report["状态"], "可供审阅", report["缺项"])
        self.assertEqual(normalized["字段清单"][0]["来源类别"], "AI 选值")
        self.assertEqual(normalized["字段清单"][1]["来源类别"], "AI 推算")

        # 2. 逐行引用 form: "AI选值" / "AI推算" also normalized in-place
        row_ref_draft = deepcopy(self.candidate)
        row_ref_draft.pop("字段清单")
        row_ref_draft["逐行引用"] = [
            [1, "AI选值", "平地前行", "文字", "初设近似，待实物核实", "本次任务", None],
            [2, "AI推算", 10, "s", "初设近似，待实物核实", "本次任务", None],
            *([idx, "未指定", None, "@U", None, "@J", None] for idx in range(3, len(self.fields) + 1)),
        ]
        envelope["choices"][0]["message"]["content"] = json_bytes(row_ref_draft).decode("utf-8")
        report2 = {}
        normalized2 = read_completion(json_bytes(envelope), self.fields, report2)
        self.assertEqual(report2["状态"], "可供审阅", report2["缺项"])
        self.assertEqual(normalized2["字段清单"][0]["来源类别"], "AI 选值")
        self.assertEqual(normalized2["字段清单"][1]["来源类别"], "AI 推算")

    def test_d03_review_continuation_after_post_review_correct_design(self):
        v1_cand = deepcopy(self.candidate)
        v1_binding, _ = self.saved_service_reply(v1_cand, 1, 0)
        v1_text = self.command("review", *v1_binding)
        v1_id = v1_text.rsplit("设计SHA256：", 1)[1].strip()
        # Idempotent re-display of v1
        self.assertEqual(self.command("review", *v1_binding), v1_text)

        # User runs correct-design after v1 review -> 后续-02 produces updated 可供审阅 candidate
        v2_cand = deepcopy(self.candidate)
        v2_cand["任务摘要"] = "修订后：从静止在平坦试验面平稳前行 1 m。"
        v2_binding, _ = self.saved_service_reply(v2_cand, 2, 0)
        launch_path = self.project / "执行记录" / "后续-02" / "启动.json"
        launch_obj = json.loads(launch_path.read_bytes())
        launch_obj["纠错说明"] = "优化任务摘要表述"
        launch_path.write_bytes(json_bytes(launch_obj))

        v2_text = self.command("review", *v2_binding)
        v2_id = v2_text.rsplit("设计SHA256：", 1)[1].strip()
        self.assertNotEqual(v2_id, v1_id)
        self.assertIn(review.FOLLOWUP_CONTINUATION, v2_text)
        self.assertIn("优化任务摘要表述", v2_text)
        # Idempotent re-display of v2
        self.assertEqual(self.command("review", *v2_binding), v2_text)

        # Attempting to review older v1 binding after v2 must be rejected
        with self.assertRaisesRegex(ValueError, "不晚于当前展示版本"):
            self.command("review", *v1_binding)

        # Confirm v2 and verify full lineage replay
        self.command("confirm", "--design", v2_id, "--actor", "测试用户", "--test-user", "--approve")
        confirmed = review.load_confirmed_design(self.project, v2_id)
        self.assertEqual(confirmed["设计版本"]["上一版"], v1_id)
        self.assertEqual(confirmed["设计版本"]["修改"]["操作"], review.FOLLOWUP_CONTINUATION)
        self.assertEqual(confirmed["设计版本"]["整车候选"]["任务摘要"], v2_cand["任务摘要"])

        # After v2 is confirmed, a newer 后续-03 cannot overwrite confirmed design
        v3_cand = deepcopy(v2_cand)
        v3_cand["任务摘要"] = "第三版尝试覆盖已确认版"
        v3_binding, _ = self.saved_service_reply(v3_cand, 3, 0)
        with self.assertRaisesRegex(ValueError, "已确认"):
            self.command("review", *v3_binding)

    def test_d03_model_params_section_in_terminal_and_workbook(self):
        cand = deepcopy(self.candidate)
        cand["入模数值参数"] = {
            "俯仰惯量口径": "轮组锁定",
            "bodyMass": 85.0,
            "contactK": 1000000.0,
            "slipScale": 0.01,
            "求解器": "DASSL",
        }
        binding, _ = self.saved_service_reply(cand, 1, 0)
        text = self.command("review", *binding)
        design_id = text.rsplit("设计SHA256：", 1)[1].strip()
        self.assertIn("入模数值参数", text)
        self.assertIn("bodyMass (kg)", text)
        self.assertIn("轮组锁定", text)
        workbook_path = self.review_dir / f"方案-{design_id}" / review.WORKBOOK
        wb = load_workbook(workbook_path, data_only=False, read_only=True)
        self.addCleanup(wb.close)
        self.assertEqual(wb.sheetnames, ["整车设计", "设计参数", "验证与修订"])
        param_cells = [cell.value for row in wb["设计参数"].iter_rows() for cell in row]
        self.assertIn("入模数值参数", param_cells)
        self.assertIn("bodyMass (kg)", param_cells)
        self.assertIn(85.0, param_cells)

    def test_r5_4_trailing_comma_tolerant_parser_preserves_strings_and_rejects_broken_json(self):
        # 1. Trailing comma in 逐行引用 array (],\n  ]) + nested object/array + tricky strings with ", ]", "\", ]", "\\"
        draft = deepcopy(self.candidate)
        draft.pop("字段清单")
        tricky_summary = '从静止起步，含字面量 , ] 与 , } 以及转义引号 \\", ] 和反斜杠结尾 \\'
        tricky_note = '含三重反斜杠 \\\\\\", } 与普通逗号, 不可被改写\\'
        draft["任务摘要"] = tricky_summary
        draft["整车设计"]["仿真表达"][0]["依据"] = tricky_note
        draft["逐行引用"] = [
            [idx, "未指定", None, "@U", None, "@J", None]
            for idx in range(1, len(self.fields) + 1)
        ]
        clean_json = json.dumps(draft, ensure_ascii=False, indent=2)
        # Inject trailing commas outside strings: end of 逐行引用 array (],\n  ]) AND end of root object (],\n})
        # plus trailing comma immediately after an escaped-backslash-terminated string value
        self.assertIn("    ]\n  ]\n}", clean_json)
        broken_trailing = clean_json.replace("    ]\n  ]\n}", "    ],\n  ],\n}", 1)
        escaped_bs_tail = json.dumps(tricky_note, ensure_ascii=False)
        self.assertIn(f'"依据": {escaped_bs_tail}\n', broken_trailing)
        broken_trailing = broken_trailing.replace(
            f'"依据": {escaped_bs_tail}\n',
            f'"依据": {escaped_bs_tail},\n',
            1,
        )

        envelope = json.loads(self.raw)
        envelope["choices"][0]["message"]["content"] = broken_trailing
        trailing_raw = json_bytes(envelope)
        report = {}
        parsed = read_completion(trailing_raw, self.fields, report)
        self.assertEqual(report["状态"], "可供审阅", report["缺项"])
        self.assertEqual(report["读回格式整理"]["清理尾逗号数"], 3)
        # String literal contents must remain byte-for-byte identical
        self.assertEqual(parsed["任务摘要"], tricky_summary)
        self.assertEqual(parsed["整车设计"]["仿真表达"][0]["依据"], tricky_note)

        # 2. Markdown fence + trailing comma combined, end-to-end save_completion -> review -> confirm
        envelope["choices"][0]["message"]["content"] = f"```json\n{broken_trailing}\n```"
        fenced_trailing_raw = json_bytes(envelope)
        combo_report = {}
        combo_parsed = read_completion(fenced_trailing_raw, self.fields, combo_report)
        self.assertEqual(combo_parsed, parsed)
        self.assertTrue(combo_report["读回格式整理"]["去除围栏"])
        self.assertEqual(combo_report["读回格式整理"]["清理尾逗号数"], 3)

        existing = set(self.preview.glob("核查-*"))
        with redirect_stdout(StringIO()):
            self.assertEqual(save_completion(self.preview, fenced_trailing_raw, self.fields, fixture=True), 0)
        saved, = set(self.preview.glob("核查-*")) - existing
        result_id = sha256((saved / review.READBACK).read_bytes()).hexdigest()
        binding = ["--record", self.preview.parent.name, "--request", self.request_id, "--result", result_id]
        text = self.command("review", *binding)
        design_id = text.rsplit("设计SHA256：", 1)[1].strip()
        self.command("confirm", "--design", design_id, "--actor", "测试用户", "--test-user", "--approve")
        confirmed = review.load_confirmed_design(self.project, design_id, allow_fixture=True)
        self.assertEqual(confirmed["设计版本"]["整车候选"]["任务摘要"], tricky_summary)

        # 3. Genuine syntax errors, empty/double commas, truncation, duplicate keys, NaN must STILL fail
        for label, bad_content in (
            ("truncated", clean_json[:-12]),
            ("unterminated_string", '{"任务摘要": "未闭合, ]'),
            ("lonely_comma_array", '{"需澄清事项": [,]}'),
            ("double_trailing_comma", '{"需澄清事项": [1,,]}'),
            ("missing_brace", '{"任务摘要": "x", "需澄清事项": [],'),
            ("duplicate_key_with_trailing_comma", '{"a": 1, "a": 2,}'),
            ("nan_with_trailing_comma", '{"a": NaN,}'),
        ):
            with self.subTest(bad=label):
                envelope["choices"][0]["message"]["content"] = bad_content
                with self.assertRaises(ValueError):
                    read_completion(json_bytes(envelope), self.fields, {})
                with redirect_stdout(StringIO()):
                    rc = save_completion(self.preview, json_bytes(envelope), self.fields, fixture=True)
                self.assertEqual(rc, 1)

    def test_r6_3_restore_field_recovers_unit_and_source_category_and_prereq_guidance(self):
        workbook = load_workbook(self.form)
        sheet = workbook["任务与整车"]
        sheet["D9"], sheet["G9"] = 20, "用户已给"
        sheet["I9"], sheet["J9"] = "上行下行各20级", "建模条件"
        workbook.save(self.form)
        workbook.close()
        with redirect_stdout(StringIO()):
            record = prepare_input(self.project)
            prepare_preview(record, review.TEMPLATE, review.FORM)
        self.preview, = record.glob("预览-*")
        self.request_id = self.preview.name.removeprefix("预览-")
        _, _, self.fields = bound_request(record, self.request_id, review.TEMPLATE, review.FORM)

        valid = deepcopy(self.candidate)
        valid["字段清单"] = [
            _field(row, 20, "级", "用户给定", "上行下行各20级", row["J 用途"])
            if row["B 字段"] == "连续台阶数" else
            _field(row, None, row["模板单位或口径"], "未指定", None, row["J 用途"])
            for row in self.fields
        ]
        v1_binding, _ = self.saved_service_reply(valid, 1, 0)

        # Follow-up reply where ONLY unit and source category drifted (value and basis still intact)
        drifted = deepcopy(valid)
        step_row, = [item for item in drifted["字段清单"] if item["字段名"] == "连续台阶数"]
        step_row["单位"] = "级/错误单位"
        step_row["来源类别"] = "AI 选值"
        v2_binding, _ = self.saved_service_reply(drifted, 2, 2)

        options = [
            "--restore-field", "连续台阶数",
            "--actor", "测试用户", "--test-user", "--reason", "恢复原表单位与来源类别",
        ]
        # Before first review, review-correction gives clear prerequisite + inspect-design/correct-design guidance
        with self.assertRaises(ValueError) as ctx:
            self.command("review-correction", *v2_binding, *options)
        err_msg = str(ctx.exception)
        self.assertIn("须先展示", err_msg)
        self.assertIn("inspect-design", err_msg)
        self.assertIn("correct-design", err_msg)

        # Publish v1, then run review-correction to restore unit + source category
        v1_id = self.command("review", *v1_binding).rsplit("设计SHA256：", 1)[1].strip()
        text = self.command("review-correction", *v2_binding, *options)
        v2_id = text.rsplit("设计SHA256：", 1)[1].strip()
        self.assertNotEqual(v2_id, v1_id)

        revised = json.loads((self.review_dir / f"方案-{v2_id}" / review.VERSION).read_bytes())
        changed_fields = {item["路径"][-1]: (item["原值"], item["新值"]) for item in revised["修改"]["改动"]}
        self.assertEqual(changed_fields, {"单位": ("级/错误单位", "级"), "来源类别": ("AI 选值", "用户给定")})
        self.assertEqual(revised["整车候选"]["字段清单"], valid["字段清单"])

        # Replay lineage through confirm & load_confirmed_design
        self.command("confirm", "--design", v2_id, "--actor", "测试用户", "--test-user", "--approve")
        loaded = review.load_confirmed_design(self.project, v2_id)
        self.assertEqual(loaded["设计版本"]["上一版"], v1_id)

        # Calling _restore_candidate_field when already completely preserved still raises
        with self.assertRaisesRegex(ValueError, "已经保留原表"):
            review._restore_candidate_field(deepcopy(valid), self.fields, "连续台阶数", "无变化")

        # Parser help explicitly clarifies prerequisite and first-round alternative
        help_text = self.parser.format_help()
        self.assertIn("首轮待澄清", help_text)


if __name__ == "__main__":
    unittest.main()
