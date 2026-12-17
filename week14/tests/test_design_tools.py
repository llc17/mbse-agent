"""Offline checks for tool binding and readback. No parser or compiler is launched."""

import csv
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

from week14 import design_tool_server as server
from week14 import design_tools as tools


class ToolTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(dir=tools.ROOT)
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)

    def test_ledger_prevents_repeat_launch_and_enforces_next_slot(self):
        approval = {"解析次数": 2}
        with tools.ledger(self.work, create=True) as connection:
            self.assertIsNone(tools.claim(connection, "parse", 1, "hash", approval, "auth", None))
        with self.assertRaisesRegex(ValueError, "回执未落盘"), tools.ledger(self.work) as connection:
            tools.claim(connection, "parse", 1, "hash", approval, "auth", None)
        with self.assertRaisesRegex(ValueError, "回执不明确"), tools.ledger(self.work) as connection:
            tools.claim(connection, "parse", 2, "hash", approval, "auth", None)
        tools.finish(self.work, "parse", 1, {"status": "FAIL"})
        with tools.ledger(self.work) as connection:
            self.assertEqual(tools.claim(connection, "parse", 1, "hash", approval, "auth", None), {"status": "FAIL"})
        with self.assertRaisesRegex(ValueError, "共享额度"), tools.ledger(self.work) as connection:
            tools.claim(connection, "parse", 3, "hash", approval, "auth", None)
        with self.assertRaisesRegex(ValueError, "其他源码"), tools.ledger(self.work) as connection:
            tools.claim(connection, "parse", 1, "changed", approval, "auth", None)
        with tools.ledger(self.work) as connection:
            self.assertIsNone(tools.claim(connection, "parse", 2, "changed", approval, "auth", None))

    def test_shared_parse_timeout_reaches_owned_worker(self):
        grants = self.work / "执行授权"
        grants.mkdir()
        proposal = grants / "proposal.md"
        proposal.write_bytes(b"Offline fixture")
        now = datetime.now(timezone.utc)
        deadline = now + timedelta(hours=1)
        authority = {"编号": "offline", "状态": "已批准", "项目": self.work.name, "批准原文": "批准",
                     "提案相对路径": str(proposal.relative_to(self.work)), "提案SHA256": tools.digest_file(proposal),
                     "开始UTC": now.isoformat(), "截止UTC": deadline.isoformat(),
                     **dict.fromkeys(tools.OPERATIONS.values(), 2), "编译超时秒": 600, "仿真超时秒": 600}
        receipt = grants / "共享预算.json"
        server.save_json(receipt, authority)
        with self.assertRaisesRegex(ValueError, "解析超时秒"):
            tools.tool_authority(self.work)
        receipt.write_text(json.dumps({**authority, "解析超时秒": 180}), encoding="utf-8")

        manifest = {"design_sha256": "a" * 64}
        contents = {"sysml": b"fixture", "modelica": b"fixture"}
        with patch.object(tools, "bound_sources", return_value=(manifest, "b" * 64, contents)), \
                patch.object(server, "confirmed_mapping", return_value=("c" * 64, {})), \
                patch.object(tools, "build_root", return_value=self.work / "build"), \
                patch.object(server, "run_external", return_value={"status": "FAIL"}) as worker:
            server.dispatch(self.work, "parse", self.work / "sources", 1)
        worker.assert_called_once()
        self.assertEqual(worker.call_args.args[-2:], (180, deadline))

    def test_generated_source_missing_connections_allows_diagnostics_but_blocks_simulation(self):
        sources = self.work / "sources"
        sources.mkdir()
        sysml = b"""package Fixture {
    part def System {
        attribute gain : Real = 1;
        part P1;
        part P2;
        part P3;
        part P4;
    }
    part system : System;
}
"""
        modelica = b"model Fixture\n  parameter Real gain = 1;\n  Real signal = gain;\nend Fixture;\n"
        (sources / "model.sysml").write_bytes(sysml)
        (sources / "model.mo").write_bytes(modelica)
        manifest = {**tools.SETTINGS, "design_sha256": "a" * 64, "model_name": "Fixture", "outputs": ["signal"],
                    "parameters": {"gain": 1}, "request_action": "后续-01", "raw_sha256": "b" * 64,
                    "sysml_sha256": sha256(sysml).hexdigest(), "modelica_sha256": sha256(modelica).hexdigest()}
        server.save_json(sources / "manifest.json", manifest)
        candidate = {"整车设计": {"部件": [{"编号": part} for part in ("P1", "P2", "P3", "P4")],
                                  "连接": [{"编号": f"J{index}", "端点": ["P1", part]}
                                           for index, part in enumerate(("P2", "P3", "P4"), 1)]}}
        authority = {**dict.fromkeys(tools.OPERATIONS.values(), 2),
                     "解析超时秒": 180, "编译超时秒": 600, "仿真超时秒": 600}
        deadline = datetime.now(timezone.utc) + timedelta(minutes=5)
        omc = self.work / "omc.exe"
        omc.touch()
        with patch.object(tools, "tool_authority", return_value=(authority, "d" * 64, deadline)), \
                patch.object(server, "confirmed_mapping", return_value=("c" * 64, candidate)), \
                patch.object(tools, "OMC", omc), patch.object(tools, "build_root", return_value=self.work / "build"), \
                patch.object(server, "run_parser", return_value={"status": "PASS"}) as parser, \
                patch.object(server, "compile_model", return_value={"status": "PASS"}) as compiler, \
                patch.object(server, "check_build", return_value=(self.work, self.work / "model.exe")), \
                patch.object(server, "simulate_model", return_value={"status": "PASS"}) as simulator:
            self.assertEqual(server.dispatch(self.work, "parse", sources, 1)["status"], "PASS")
            self.assertEqual(server.dispatch(self.work, "compile", sources, 1)["status"], "PASS")
            blocked = server.dispatch(self.work, "simulate", sources, 1)

        self.assertEqual(blocked["status"], "FAIL")
        self.assertIn("SysML 缺少连接用法或端点与确认版不符：J1、J2、J3", blocked["reason"])
        self.assertFalse(blocked["process"]["launched"])
        parser.assert_called_once()
        compiler.assert_called_once()
        simulator.assert_not_called()
        with tools.ledger(self.work) as connection:
            self.assertEqual(connection.execute(
                "SELECT operation, number FROM attempts ORDER BY operation"
            ).fetchall(), [("compile", 1), ("parse", 1)])

    def test_supplemental_mcp_pair_gate_and_ledger(self):
        def write(path, content):
            path.parent.mkdir(parents=True, exist_ok=True)
            raw = json.dumps(content, ensure_ascii=False).encode()
            path.write_bytes(raw)
            return sha256(raw).hexdigest()

        first, failed = "a" * 64, "b" * 64
        deadline = datetime.now(timezone.utc) + timedelta(minutes=5)
        authority = {"编号": "offline", **dict.fromkeys(tools.OPERATIONS.values(), 3)}
        grant = {"项目": self.work.name, "状态": "已批准", "批准原文": "确认", "共享预算编号": "offline",
                 "设计SHA256": first, "失败清单SHA256": failed, "截止UTC": deadline.isoformat(),
                 "语言顺序": ["sysml", "modelica"], "模型": "offline", "轮数": 1,
                 **dict.fromkeys(tools.OPERATIONS.values(), 1)}
        grant_path = self.work / "执行授权" / "双源码纠错.json"
        grant_sha = write(grant_path, grant)
        sources, alternate = self.work / "sources", self.work / "alternate"
        languages = {"sysml": ("sysml", b"source-S", "SysML源码纠错"),
                     "modelica": ("mo", b"source-M", "Modelica源码纠错")}
        source_actions = {"sysml": "后续-04", "modelica": "后续-05"}
        manifest = {**tools.SETTINGS, "design_sha256": first, "failed_manifest_sha256": failed,
                    "model_name": "Fixture", "outputs": ["xBody"], "parameters": {"mass": 85},
                    "source_actions": source_actions}
        for language, (extension, source, action) in languages.items():
            slot = self.work / "执行记录" / source_actions[language]
            content = json.dumps({"design_sha256": first, "failed_manifest_sha256": failed, "language": language})
            payload_sha = write(slot / "出站请求.json", {"model": "offline", "messages": [{"role": "user", "content": content}]})
            write(slot / "启动.json", {"动作": action, "共享预算编号": "offline", "请求SHA256": payload_sha,
                  "执行授权": {"动作": action, "请求SHA256": payload_sha, "补充授权": grant}})
            response_sha = write(slot / "响应" / "原始回复.json",
                                 {"choices": [{"finish_reason": "stop", "message": {"content": source.decode()}}]})
            write(slot / "响应" / "HTTP.json", {"请求SHA256": payload_sha, "原始回复SHA256": response_sha, "HTTP状态": 200})
            for folder in (sources, alternate):
                folder.mkdir(exist_ok=True)
                (folder / f"model.{extension}").write_bytes(source)
            manifest[f"{language}_sha256"] = sha256(source).hexdigest()
        write(sources / "manifest.json", manifest)
        write(alternate / "manifest.json", {**manifest, "note": "alternate copy"})
        common = {key: manifest[key] for key in (*tools.SETTINGS, "design_sha256", "outputs", "parameters")}
        write(self.work / "生成条件" / first / "映射要求.json", common)
        candidate = {"整车设计": {}}
        load = lambda *args: {"设计版本": {"整车候选": candidate}}
        fake_modules = {"design_review": SimpleNamespace(load_confirmed_design=load)}
        with patch.dict(sys.modules, fake_modules), patch.object(tools, "tool_authority",
                       return_value=(authority, "c" * 64, deadline)), patch.object(tools, "build_root",
                       return_value=self.work / "build"), patch("week14.source_gate.check_source") as gate, \
                patch.object(server, "run_parser", return_value={"status": "PASS"}) as parser:
            gate.side_effect = [{"status": "PASS"}, {"status": "FAIL"}]
            with self.assertRaisesRegex(ValueError, "modelica 修订源码未通过"):
                server.dispatch(self.work, "parse", sources, 1)
            parser.assert_not_called()
            original = sources / "model.mo"
            original.write_bytes(b"tampered")
            write(sources / "manifest.json", {**manifest, "modelica_sha256": sha256(b"tampered").hexdigest()})
            gate.side_effect = None
            gate.return_value = {"status": "PASS"}
            with self.assertRaisesRegex(ValueError, "产品原始回执"):
                server.dispatch(self.work, "parse", sources, 1)
            parser.assert_not_called()
            original.write_bytes(languages["modelica"][1])
            write(sources / "manifest.json", manifest)
            with self.assertRaisesRegex(ValueError, "失败清单不符"):
                write(alternate / "manifest.json", {**manifest, "failed_manifest_sha256": "0" * 64})
                server.dispatch(self.work, "parse", alternate, 1)
            write(alternate / "manifest.json", {**manifest, "note": "alternate copy"})
            result = server.dispatch(self.work, "parse", sources, 1)
            self.assertEqual(result["source_repair_grant_sha256"], grant_sha)
            self.assertEqual(result["source_repair_receipts"]["modelica"]["slot"], "后续-05")
            self.assertTrue(server.dispatch(self.work, "parse", sources, 1)["reused"])
            with self.assertRaisesRegex(ValueError, "仅允许实际执行一次"):
                server.dispatch(self.work, "parse", alternate, 2)
            parser.assert_called_once()
            write(grant_path, {"状态": "已过期"})
            with patch.object(server, "read_result", return_value={"status": "PASS"}) as read:
                self.assertEqual(server.dispatch(self.work, "readback", sources, 1), {"status": "PASS"})
                read.assert_called_once()

    def test_same_version_vehicle_window_binds_worker_and_counts_only_vehicle_attempts(self):
        self.check_same_version_vehicle_window()

    def test_recovery_window_allows_only_bound_null_and_uses_new_dependencies(self):
        self.check_same_version_vehicle_window(recovery=True)

    def test_import_revision_runs_current_dependency_chain_and_readback(self):
        self.check_same_version_vehicle_window(recovery=True, revision=True)

    def test_import_revision_allows_one_evidence_bound_software_retry(self):
        self.check_same_version_vehicle_window(recovery=True, revision=True, retry=True)

    def test_import_revision_reads_back_existing_compile_without_spending_an_attempt(self):
        self.check_same_version_vehicle_window(recovery=True, revision=True, structural_missing=True)

    def check_same_version_vehicle_window(self, *, recovery=False, revision=False, retry=False, structural_missing=False):
        project = self.work
        sources = project / "sources"
        sources.mkdir()
        manifest = {**tools.SETTINGS, "design_sha256": "d" * 64,
                    "model_name": "Car", "outputs": list(tools.OUTPUTS), "parameters": {"mass": 85},
                    "component_manifest": {"library_sha256": sha256(b"library").hexdigest()}, "terrain_mapping": {"status": "PASS"}}
        if structural_missing:
            manifest["parameters"] = {"stepCount": 3, **{f"p{index}": index for index in range(34)}}
        for language, extension in (("sysml", "sysml"), ("modelica", "mo")):
            body = b"parameter Integer stepCount = 3;" if structural_missing and language == "modelica" else language.encode()
            (sources / f"model.{extension}").write_bytes(body)
            manifest[f"{language}_sha256"] = sha256(body).hexdigest()
        raw = json.dumps(manifest).encode()
        (sources / "manifest.json").write_bytes(raw)
        manifest_sha = sha256(raw).hexdigest()
        now = datetime.now(timezone.utc)
        deadline = now + timedelta(minutes=5)
        authority = {"编号": "vehicle-window-fixture", "设计SHA256": manifest["design_sha256"],
                     "清单SHA256": manifest_sha, "开始UTC": (now - timedelta(minutes=1)).isoformat(),
                     "截止UTC": deadline.isoformat(), **dict.fromkeys(tools.OPERATIONS.values(), 1),
                     "解析超时秒": 180, "编译超时秒": 600, "仿真超时秒": 600}
        authority_raw = json.dumps(authority).encode()
        authority_sha = sha256(authority_raw).hexdigest()
        receipt = project / "执行授权" / "同版整车工具.json"
        receipt.parent.mkdir()
        receipt.write_bytes(authority_raw)
        old_sha = authority_sha
        recovery_sha = tools.VEHICLE_RECOVERY_SHA
        binding_key = sha256((manifest_sha + "m").encode("ascii")).hexdigest()
        parse_slot = 2 if recovery else 1
        artifacts = project / "build"
        compiler = project / "dummy_omc"
        compiler.touch()
        with tools.ledger(project, create=True) as connection:
            for op in ("compile", "simulate"):
                tools.claim(connection, op, 1, "probe", authority, "historical-probe", None)
                connection.commit()
                tools.finish(project, op, 1, {"status": "PASS", "attempt": 1})
        if recovery:
            bound = {"项目": project.name, "设计SHA256": authority["设计SHA256"], "清单SHA256": manifest_sha}
            claimed = (now - timedelta(hours=2)).isoformat()
            old_parse = ("parse", 1, binding_key, old_sha, None, claimed, None)
            with tools.ledger(project) as connection:
                connection.execute("INSERT INTO attempts VALUES (?,?,?,?,?,?,?)", old_parse)
            evidence = project / "整车工具验收" / "运行核对.json"
            evidence.parent.mkdir()
            evidence_raw = json.dumps({**bound, "本轮授权SHA256": old_sha, "终态": "UNKNOWN", "工具账本": [
                {"操作": "parse", "序号": 1, "绑定": binding_key, "授权SHA256": old_sha,
                 "领取UTC": claimed, "结果": None}]}).encode()
            evidence.write_bytes(evidence_raw)
            authority.update(bound, 编号=tools.VEHICLE_RECOVERY_ID, 状态="已批准", 批准原文="确认",
                             模型请求次数=0, 费用USD=0, 源码修订次数=0, 旧授权SHA256=old_sha,
                             旧核对SHA256=sha256(evidence_raw).hexdigest(), 旧解析序号=1,
                             旧解析领取UTC=claimed, 源码绑定SHA256=binding_key,
                             阶段序号={"parse": 2, "compile": 2, "simulate": 2})
            authority_raw = json.dumps(authority).encode()
            authority_sha = sha256(authority_raw).hexdigest()
            receipt = receipt.with_name("同版整车接续.json")
            receipt.write_bytes(authority_raw)
            recovery_sha = authority_sha

        if revision:
            old_result = {"status": "FAIL", "operation": "parse", "attempt": 2,
                          "source_binding_sha256": binding_key, "manifest_sha256": manifest_sha,
                          "authority_sha256": recovery_sha, "vehicle_authority_sha256": recovery_sha,
                          "dependency_attempt": None, "sysml": {"failure_category": "sysml_syntax_error"}}
            original_parse = artifacts / f"parse-02-{binding_key[:16]}" / "tool-result.json"
            original_parse.parent.mkdir(parents=True)
            original_raw = json.dumps(old_result).encode()
            original_parse.write_bytes(original_raw)
            with tools.ledger(project) as connection:
                connection.execute("INSERT INTO attempts VALUES (?,?,?,?,?,?,?)",
                                   ("parse", 2, binding_key, recovery_sha, None, claimed, original_raw.decode()))
            manifest["sysml_import_mapping"] = {"status": "PASS"}
            new_body = b"private import ScalarValues::*;"
            (sources / "model.sysml").write_bytes(new_body)
            manifest["sysml_sha256"] = sha256(new_body).hexdigest()
            raw = json.dumps(manifest).encode()
            (sources / "manifest.json").write_bytes(raw)
            manifest_sha = sha256(raw).hexdigest()
            new_binding = sha256((manifest_sha + "m").encode()).hexdigest()
            authority.update({**dict.fromkeys(tools.OPERATIONS.values(), 2), "编号": tools.VEHICLE_IMPORT_ID,
                              "清单SHA256": manifest_sha, "源码绑定SHA256": new_binding,
                              "原清单SHA256": bound["清单SHA256"], "原源码绑定SHA256": binding_key,
                              "原解析2回执SHA256": sha256(original_raw).hexdigest(), "源码修订次数": 1,
                              "总次数": 4, "额外软件复验次数": 1, "阶段序号": tools.VEHICLE_IMPORT_SLOTS})
            authority_raw = json.dumps(authority).encode()
            authority_sha = sha256(authority_raw).hexdigest()
            receipt = receipt.with_name("导入语法复验.json")
            receipt.write_bytes(authority_raw)
            parse_slot = 3

        def own_stub(command, _cwd, work, label, cap, hard_deadline):
            self.assertEqual((label, cap, hard_deadline), ("parse", 180, deadline))
            self.assertEqual((work / "manifest.json").read_bytes(), raw)
            self.assertIn(int(command[-2]), (parse_slot, parse_slot + 1) if retry else (parse_slot,))
            server.owned_parse(project, int(command[-2]), command[-1])
            return {"status": "PASS", "returncode": 0}

        def fake_parser_worker(work):
            report = {"status": "PASS", "sysml": {"status": "PASS"}, "parameter_mapping": {"status": "PASS"}}
            if retry and work.name.startswith("parse-03-"):
                report = {"status": "ERROR", "sysml": {"status": "ERROR", "failure_kind": "infrastructure"}}
            server.save_json(work / "parser-result.json", report)

        modules = {"component_assembly": SimpleNamespace(verified_bundle=lambda *_: ({}, b"library"))}
        compiled_pass = {"status": "PASS", "compiled_parameter_readback": {"status": "PASS"},
                         "compiled_settings_readback": {"status": "PASS"}}
        build_check = server.check_build

        def compile_stub(build, contents, manifest, _cap, _deadline):
            if not structural_missing:
                return compiled_pass.copy()
            executable = build / "model.exe"
            executable.write_bytes(b"synthetic executable")
            (build / "model.mo").write_bytes(contents["modelica"])
            (build / "V13Planar.mo").write_bytes(contents["library"])
            script = build / "build.mos"
            script.write_text("// fixture", encoding="utf8")
            init = build / "model_init.xml"
            tree = self.structural_xml()
            for name, value in manifest["parameters"].items():
                if name != "stepCount":
                    var = ET.SubElement(tree, "ScalarVariable", name=name)
                    ET.SubElement(var, "Real", start=str(value))
            ET.SubElement(tree, "DefaultExperiment", startTime="0", stopTime="300", stepSize="0.01", tolerance="1e-5")
            ET.ElementTree(tree).write(init)
            return {"status": "PASS", "build": "PASS", "model_loaded": "true", "library_loaded": "true",
                    "process": {"status": "PASS", "launched": True, "returncode": 0, "timed_out": False},
                    "build_settings": {key: manifest[key] for key in tools.SETTINGS},
                    "variable_filter": server.output_filter(manifest), "build_path": str(build),
                    "executable": str(executable), "executable_sha256": tools.digest_file(executable),
                    "init_sha256": tools.digest_file(init), "source_sha256": manifest["modelica_sha256"],
                    "library_sha256": manifest["component_manifest"]["library_sha256"],
                    "build_script_sha256": tools.digest_file(script),
                    "compiled_parameter_readback": server.compiled_values(init, manifest["parameters"]),
                    "compiled_settings_readback": server.compiled_settings(init, manifest)}

        def selected_build(project, compiled, manifest):
            return build_check(project, compiled, manifest) if structural_missing else (artifacts, compiler)

        with patch.dict(sys.modules, modules), patch.object(tools, "PROJECT", project), \
                patch.object(tools, "VEHICLE_AUTHORITY_SHA", old_sha), \
                patch.object(tools, "VEHICLE_RECOVERY_SHA", recovery_sha), \
                patch.object(tools, "VEHICLE_IMPORT_SHA", authority_sha if revision else tools.VEHICLE_IMPORT_SHA), \
                patch.object(tools, "PROPOSAL", project / "proposal.md"), \
                patch.object(tools, "BUILD_ROOT", artifacts), patch.object(tools, "OMC", compiler), \
                patch.object(tools, "tool_authority", side_effect=AssertionError("old grant invoked")), \
                patch.object(server, "confirmed_mapping", return_value=("m", {})), \
                patch.object(server, "run_external", side_effect=own_stub), \
                patch.object(server, "parse_worker", side_effect=fake_parser_worker) as parse, \
                patch.object(server, "compile_model", side_effect=compile_stub) as compile_model, \
                patch.object(server, "check_build", side_effect=selected_build), \
                patch.object(server, "simulate_model", return_value={"status": "PASS", "csv_sha256": "f" * 64,
                             "csv_path": str(artifacts / "test.csv")}) as simulate:
            receipt.write_bytes(authority_raw + b" ")
            with self.assertRaisesRegex(ValueError, "字节与批准回执"):
                server.dispatch(project, "parse", sources, parse_slot)
            receipt.write_bytes(authority_raw)
            (sources / "manifest.json").write_bytes(raw + b" ")
            with self.assertRaisesRegex(ValueError, "清单或设计"):
                server.dispatch(project, "parse", sources, parse_slot)
            (sources / "manifest.json").write_bytes(raw)
            with self.assertRaisesRegex(ValueError, "缺少通过的 parse"):
                server.dispatch(project, "compile", sources, 2)
            with self.assertRaisesRegex(ValueError, "依赖序号"):
                server.dispatch(project, "simulate", sources, 2, 1)
            if recovery:
                evidence.write_bytes(evidence_raw + b" ")
                with self.assertRaisesRegex(ValueError, "运行核对摘要"):
                    server.dispatch(project, "parse", sources, parse_slot)
                evidence.write_bytes(evidence_raw)
                with self.assertRaisesRegex(ValueError, "阶段序号"):
                    server.dispatch(project, "parse", sources, 1)
                with tools.ledger(project) as connection:
                    connection.execute("UPDATE attempts SET started_utc='drift' WHERE operation='parse' AND number=1")
                with self.assertRaisesRegex(ValueError, "原解析领取记录"):
                    server.dispatch(project, "parse", sources, parse_slot)
                with tools.ledger(project) as connection:
                    connection.execute("UPDATE attempts SET started_utc=? WHERE operation='parse' AND number=1", (claimed,))
                    historical, = connection.execute("SELECT result FROM attempts WHERE operation='compile'").fetchone()
                    connection.execute("UPDATE attempts SET result=NULL WHERE operation='compile'")
                with self.assertRaisesRegex(ValueError, "回执不明确"):
                    server.dispatch(project, "parse", sources, parse_slot)
                with tools.ledger(project) as connection:
                    connection.execute("UPDATE attempts SET result=? WHERE operation='compile'", (historical,))
                parse.assert_not_called()
            if revision:
                original_parse.write_bytes(original_raw + b" ")
                with self.assertRaisesRegex(ValueError, "原解析2回执"):
                    server.dispatch(project, "parse", sources, parse_slot)
                original_parse.write_bytes(original_raw)
                with tools.ledger(project) as connection:
                    connection.execute("UPDATE attempts SET result='{}' WHERE operation='parse' AND number=2")
                with self.assertRaisesRegex(ValueError, "原解析2的账本"):
                    server.dispatch(project, "parse", sources, parse_slot)
                with tools.ledger(project) as connection:
                    connection.execute("UPDATE attempts SET result=? WHERE operation='parse' AND number=2", (original_raw.decode(),))
            parsed = server.dispatch(project, "parse", sources, parse_slot)
            with self.assertRaisesRegex(ValueError, "有效工具动作"):
                server.owned_parse(project, parse_slot, parsed["source_binding_sha256"])
            self.assertEqual(parsed["vehicle_authority_sha256"], authority_sha)
            successful_parse = parse_slot
            if retry:
                with self.assertRaisesRegex(ValueError, "单一软件修复记录"):
                    server.dispatch(project, "parse", sources, parse_slot + 1)
                failed = Path(parsed["evidence_dir"]) / "tool-result.json"
                pre, post = (project / f"{label}.txt" for label in ("before", "after"))
                pre.write_bytes(b"pre-fix reproduction")
                post.write_bytes(b"post-fix verification")
                repair = {"授权SHA256": authority_sha, "源码绑定SHA256": new_binding, "操作": "parse",
                          "失败序号": parse_slot, "复验序号": parse_slot + 1, "类型": "V13接口或读回",
                          "原因": "fixture software fault", "失败回执SHA256": tools.digest_file(failed),
                          "修复前证据": {"路径": pre.name, "SHA256": tools.digest_file(pre)},
                          "修复后证据": {"路径": post.name, "SHA256": tools.digest_file(post)}}
                receipt.with_name("导入语法工具软件修复.json").write_text(json.dumps(repair), encoding="utf8")
                post.write_bytes(b"tampered")
                with self.assertRaisesRegex(ValueError, "修复前后证据摘要"):
                    server.dispatch(project, "parse", sources, parse_slot + 1)
                post.write_bytes(b"post-fix verification")
                successful_parse = parse_slot + 1
                self.assertEqual(server.dispatch(project, "parse", sources, successful_parse)["status"], "PASS")
            compiled_result = server.dispatch(project, "compile", sources, 2)
            self.assertEqual(compiled_result["dependency_attempt"], successful_parse)
            if recovery:
                with tools.ledger(project) as connection:
                    query = "SELECT result FROM attempts WHERE operation='compile' AND number=2"
                    compiled, = connection.execute(query).fetchone()
                    unverified = {**json.loads(compiled), "compiled_settings_readback": {"status": "UNKNOWN"}}
                    update = "UPDATE attempts SET result=? WHERE operation='compile' AND number=2"
                    connection.execute(update, (json.dumps(unverified),))
                with self.assertRaisesRegex(ValueError, "读回须全部通过"):
                    server.dispatch(project, "simulate", sources, 2, 2)
                simulate.assert_not_called()
                with tools.ledger(project) as connection:
                    connection.execute(update, (compiled,))
            if structural_missing:
                self.assertEqual(compiled_result["status"], "UNKNOWN")
                original = Path(compiled_result["evidence_dir"]) / "tool-result.json"
                original_digest = tools.digest_file(original)
                arguments = project, new_binding, manifest, manifest_sha, 2
                with tools.ledger(project) as connection:
                    with self.assertRaisesRegex(ValueError, "缺少已经保存"):
                        server.vehicle_compile_result(arguments[0], connection, *arguments[1:])
                sidecar = server.dispatch(project, "compile_readback", sources, 2)
                self.assertEqual(sidecar["original_receipt_sha256"], original_digest)
                self.assertEqual(sidecar["compiled_parameter_readback"]["status"], "PASS")
                self.assertEqual(len(sidecar["compiled_parameter_readback"]["xml_start"]), 35)
                self.assertEqual(server.dispatch(project, "compile_readback", sources, 2), sidecar)
                with tools.ledger(project) as connection:
                    self.assertEqual(connection.execute("SELECT result FROM attempts WHERE operation='compile' AND number=2").fetchone()[0], compiled)
            simulation = server.dispatch(project, "simulate", sources, 2, 2)
            self.assertEqual(simulation["dependency_attempt"], 2)
            if structural_missing:
                self.assertEqual(simulation["compile_readback_sha256"], sidecar["evidence_sha256"])
                self.assertEqual(tools.digest_file(original), original_digest)
            self.assertTrue(server.dispatch(project, "simulate", sources, 2, 2)["reused"])
            with self.assertRaisesRegex(ValueError, "阶段序号|工具预算|单一软件修复记录|回执不明确"):
                server.dispatch(project, "compile", sources, 3)
            if revision:
                with patch.object(server, "read_csv", return_value={"status": "PASS"}):
                    read = server.dispatch(project, "readback", sources, 2)
                    self.assertEqual((read["manifest_sha256"], read["vehicle_authority_sha256"]), (manifest_sha, authority_sha))
                if structural_missing:
                    path = Path(sidecar["evidence_path"])
                    path.write_bytes(path.read_bytes() + b" ")
                    with self.assertRaisesRegex(ValueError, "补充读回与当前复核证据不符"):
                        server.dispatch(project, "readback", sources, 2)
            self.assertEqual(compile_model.call_args.args[-2:], (600, deadline))
            self.assertEqual(simulate.call_args.args[-2:], (600, deadline))
            self.assertEqual((parse.call_count, compile_model.call_count, simulate.call_count), (1 + retry, 1, 1))
        with tools.ledger(project) as connection:
            rows = connection.execute("SELECT operation, number, authority_sha256 FROM attempts").fetchall()
            if recovery:
                self.assertEqual(connection.execute("SELECT * FROM attempts WHERE operation='parse' AND number=1").fetchone(),
                                 old_parse)
        expected = [("compile", 1, "historical-probe"), ("simulate", 1, "historical-probe"),
                    ("parse", parse_slot, authority_sha), ("compile", 2, authority_sha), ("simulate", 2, authority_sha)]
        if recovery:
            expected.append(("parse", 1, old_sha))
        if revision:
            expected.append(("parse", 2, recovery_sha))
        if retry:
            expected.append(("parse", parse_slot + 1, authority_sha))
        self.assertCountEqual(rows, expected)

    def structural_xml(self):
        xml = ET.Element("fmiModelDescription")
        attributes = {"variability": "parameter", "causality": "calculatedParameter",
                      "isValueChangeable": "false", "alias": "noAlias", "classType": "iPar"}
        for name, value in (("stepCount", "3"), ("nFaces", "6")):
            variable = ET.SubElement(xml, "ScalarVariable", name=name, **attributes)
            ET.SubElement(variable, "Integer", start=value, fixed="true")
        for name, size in (("rises", 3), ("upperGaps", 2), ("mirrorRises", 7), ("mirrorFaceXs", 6)):
            for index in range(1, size + 1):
                ET.SubElement(xml, "ScalarVariable", name=f"{name}[{index}]")
        return xml

    def test_structural_step_count_requires_modelica_integer_fixed_xml_and_complete_indices(self):
        xml = self.structural_xml()
        source = "parameter Integer stepCount = 3;"
        expected = {"stepCount": 3}
        self.assertEqual(server.structural_step_count(xml, source, expected)["nFaces"], 6)
        with self.assertRaisesRegex(ValueError, "整数参数声明"):
            server.structural_step_count(xml, "parameter Real stepCount = 3;", expected)
        count = xml.find("./ScalarVariable[@name='stepCount']")
        count.set("alias", "alias")
        with self.assertRaisesRegex(ValueError, "固定非别名"):
            server.structural_step_count(xml, source, expected)
        count.set("alias", "noAlias")
        xml.remove(xml.find("./ScalarVariable[@name='mirrorFaceXs[4]']"))
        with self.assertRaisesRegex(ValueError, "完整连续下标"):
            server.structural_step_count(xml, source, expected)

    def test_parameter_mapping_uses_agreed_values_and_rejects_comment(self):
        values = {"mass": (85.0,), "steps": (20.0,)}
        structure = SimpleNamespace(part_definitions={"System": [SimpleNamespace(attribute_values=values)]},
                                    part_usages=["system"], attribute_values=values)
        manifest = {"parameters": {"mass": 85, "steps": 20}}
        model = 'parameter Real mass(unit="kg") = 85 "Mass"; parameter Integer steps = 20;'
        self.assertEqual(server.parameter_mapping(model, structure, manifest)["status"], "PASS")
        self.assertEqual(server.parameter_mapping("// " + model, structure, manifest)["missing_or_different"], ["mass", "steps"])
        self.assertEqual(server.parameter_mapping(model + " parameter Real mass = 85;", structure, manifest)["missing_or_different"], ["mass"])

    def test_public_parser_tree_maps_only_literal_system_attributes(self):
        def node(kind, text, *children):
            kind = type(kind, (), {"getText": lambda _: text, "getChildCount": lambda _: len(children),
                                   "getChild": lambda _, index: children[index]})
            return kind()

        mass = node("AttributeUsageContext", "attributemass:Real=85;")
        system = node("PartDefinitionContext", "partdefSystem{attributemass:Real=85;}", mass)
        usage = node("PartUsageContext", "partsystem:System;")
        result = node("PackageContext", "packageFixture{...}", system, usage)
        with patch("sysmlpy.antlr_parser.parse", return_value=result) as parse:
            evidence, structure = server.inspect_sysml("fixture")
        parse.assert_called_once_with("fixture")
        self.assertEqual(evidence["status"], "PASS")
        self.assertEqual(structure.part_definitions["System"][0].attribute_values, {"mass": [85.0]})
        self.assertEqual(structure.part_usages, ["system"])

    def test_compile_requires_real_marker_and_compiled_files(self):
        manifest = {**tools.SETTINGS, "model_name": "Car", "modelica_sha256": "fixture",
                    "outputs": list(tools.OUTPUTS), "optional_outputs": ["driveWork"], "parameters": {"mass": 85}}
        (self.work / "model.exe").write_bytes(b"test")
        (self.work / "model_init.xml").write_text(
            '<model><DefaultExperiment startTime="0" stopTime="300" stepSize="0.01" tolerance="1e-5"/>'
            '<ScalarVariable name="mass"><Real start="85"/></ScalarVariable></model>', encoding="utf8")
        (self.work / "compile.stdout.log").write_text(
            "__V13_LOADED__=true\n__V13_CHECK__=true\n__V13_EXE__=model.exe\n", encoding="utf8")
        with patch.object(server, "run_external", return_value={"status": "PASS"}):
            result = server.compile_model(self.work, {"modelica": b"model Car end Car;"}, manifest, 600, None)
            self.assertEqual(result["build"], "PASS")
            self.assertEqual(result["compiled_parameter_readback"]["status"], "PASS")
            self.assertEqual(result["compiled_settings_readback"]["status"], "PASS")
            self.assertEqual(result["variable_filter"], ".*")
            (self.work / "model.exe").unlink()
            self.assertEqual(server.compile_model(self.work, {"modelica": b""}, manifest, 600, None)["status"], "FAIL")

    def test_compiler_markers_reject_duplicate_and_outside_executable(self):
        self.assertEqual(server.omc_marker("prefix__TAG__=true\n__TAG__=false", "__TAG__"), "false")
        self.assertEqual(server.omc_marker("__TAG__=true\n__TAG__=false", "__TAG__"), "")
        child = self.work / "build"
        child.mkdir()
        outside = self.work / "model.exe"
        outside.touch()
        self.assertIsNone(server.generated_executable(child, str(outside)))

    def test_simulation_command_applies_maximum_step(self):
        with patch.object(server, "run_external", return_value={"status": "FAIL", "launched": True, "pid": 5}) as runner:
            result = server.simulate_model(self.work, self.work, self.work / "model.exe", 1, tools.SETTINGS, 600, None)
        self.assertIn("-maxStepSize=0.002", runner.call_args.args[0])
        self.assertEqual(result["runtime_settings_pid"], 5)
        self.assertEqual(result["max_step_runtime_argument"], "-maxStepSize=0.002")

    def test_readback_failure_and_recovery_use_existing_simulation(self):
        columns = ("time", *tools.OUTPUTS)
        observed = dict.fromkeys(columns, 0.0)
        observed.update(zNose=0.15, zFront=0.08, noseFrontHeight=0.07, topSupportFront="true")
        build = self.work / "build"
        work = self.work / "simulation"
        build.mkdir()
        work.mkdir()
        path = build / "run.csv"
        with path.open("w", encoding="utf8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=columns)
            writer.writeheader()
            writer.writerow(observed)
            writer.writerow({**observed, "time": 1, "supportStepFront": 1})
            writer.writerow({**observed, "time": 1, "supportStepFront": 2})
            writer.writerow({**observed, "time": 300, "topSupportFront": 137.5})
        manifest = {"stop_time_s": 300, "outputs": tools.OUTPUTS}
        result = {"status": "PASS", "csv_path": str(path), "csv_sha256": tools.digest_file(path), "evidence_dir": str(work)}
        with tools.ledger(self.work, create=True) as connection:
            tools.claim(connection, "simulate", 1, "source", {"仿真次数": 3}, "auth", 1)
        tools.finish(self.work, "simulate", 1, result)
        saved = path.rename(build / "held.csv")
        with patch.object(tools, "build_root", return_value=self.work):
            failure = server.read_result(self.work, "source", manifest, 1)
            self.assertEqual(failure["status"], "FAIL")
            saved.rename(path)
            recovered = server.read_result(self.work, "source", manifest, 1)
            self.assertEqual(recovered["status"], "PASS")
        self.assertEqual(recovered["additional_same_time_rows"], 1)
        self.assertEqual(recovered["last"]["topSupportFront"], 137.5)
        with tools.ledger(self.work) as connection:
            self.assertEqual(connection.execute("SELECT result FROM attempts").fetchall(), [(json.dumps(result, ensure_ascii=False),)])


class StandaloneToolChainOfflineTests(unittest.TestCase):
    """Pure offline tests (no OMC, no hardlinks) for D-08/D-09 and standalone structural readback."""

    def setUp(self):
        temp = TemporaryDirectory(dir=tools.ROOT)
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)

    def test_output_filter_uses_whitelist_for_component_and_wildcard_for_standalone(self):
        base = {
            **tools.SETTINGS,
            "design_sha256": "a" * 64,
            "model_name": "VehicleModel",
            "outputs": ["xBody", "zBody", "pitch"],
            "optional_outputs": ["driveWork"],
            "parameters": {"bodyMass": 85.0},
        }
        standalone = dict(base)
        component = {**base, "component_manifest": {"library_sha256": "b" * 64}}

        self.assertEqual(server.output_filter(standalone), ".*")
        self.assertEqual(standalone["outputs"], ["xBody", "zBody", "pitch"])
        self.assertEqual(server.output_filter(component), "^(time|xBody|zBody|pitch|driveWork)$")
        self.assertIn('variableFilter=".*"', server.build_script(standalone))
        self.assertIn('variableFilter="^(time|xBody|zBody|pitch|driveWork)$"', server.build_script(component))
        self.assertIn('print("__V13_ERRORS_END__\\n");', server.build_script(standalone))

        # Verify confirmed_mapping stays completely unaffected by wildcard variableFilter.
        mapping_dir = self.work / "生成条件" / ("a" * 64)
        mapping_dir.mkdir(parents=True)
        server.save_json(mapping_dir / "映射要求.json", {
            "design_sha256": "a" * 64,
            "outputs": ["xBody", "zBody", "pitch"],
            "parameters": {"bodyMass": 85.0},
            **tools.SETTINGS,
        })
        digest, candidate = server.confirmed_mapping(self.work, standalone, check_current=False)
        self.assertTrue(tools.DIGEST.fullmatch(digest))
        self.assertIsNone(candidate)

    def test_extract_omc_errors_handles_multiline_bounded_legacy_and_stderr(self):
        bounded = (
            "__V13_OMC__=OpenModelica v1.25.7\r\n"
            "__V13_LOADED__=true\r\n"
            "__V13_ERRORS__=[model.mo:597:38-597:48:writable] Notification: From here:\r\n"
            "[model.mo:597:3-597:49:writable] Error: Non-array modification 'true' for array component 'fixed', possibly due to missing 'each'.\r\n"
            "\r\n"
            "__V13_ERRORS_END__\r\n"
            "trailing noise\r\n"
        )
        lines = server.extract_omc_errors(bounded)
        self.assertEqual(len(lines), 2)
        self.assertIn("Notification: From here:", lines[0])
        self.assertIn("possibly due to missing 'each'", lines[1])

        # Legacy log without __V13_ERRORS_END__ (stops at next marker or EOF) + stderr merge.
        legacy = (
            "__V13_EXE__=\n\n"
            "__V13_ERRORS__=[model.mo:12:1] Warning: Unused var.\n"
            "[model.mo:40:3] Error: Variable foo not found.\n"
            "__V13_AFTER__=ignored\n"
        )
        merged = server.extract_omc_errors(legacy, "stderr: extra linker diagnostic\n[model.mo:40:3] Error: Variable foo not found.\n")
        self.assertEqual(merged, [
            "[model.mo:12:1] Warning: Unused var.",
            "[model.mo:40:3] Error: Variable foo not found.",
            "stderr: extra linker diagnostic",
        ])

        empty_log = "__V13_ERRORS__=\n\n__V13_ERRORS_END__\n"
        self.assertEqual(server.extract_omc_errors(empty_log), [])

    def test_compile_model_populates_omc_errors_and_reason_on_failure(self):
        manifest = {
            **tools.SETTINGS,
            "model_name": "BrokenCar",
            "modelica_sha256": "fixture",
            "outputs": ["xBody"],
            "parameters": {"bodyMass": 85.0},
        }
        (self.work / "compile.stdout.log").write_text(
            "__V13_OMC__=OpenModelica v1.25.7\n"
            "__V13_MSL__=4.0.0\n"
            "__V13_LOADED__=true\n"
            "__V13_CHECK__=\n"
            "__V13_EXE__=\n"
            "__V13_ERRORS__=[model.mo:597:38] Notification: From here:\n"
            "[model.mo:597:3] Error: Non-array modification 'true' for array component 'fixed', possibly due to missing 'each'.\n"
            "__V13_ERRORS_END__\n",
            encoding="utf-8",
        )
        with patch.object(server, "run_external", return_value={"status": "PASS"}):
            result = server.compile_model(self.work, {"modelica": b"model BrokenCar end BrokenCar;"}, manifest, 600, None)
        self.assertEqual(result["status"], "FAIL")
        self.assertEqual(result["build"], "FAIL")
        self.assertEqual(len(result["omc_error_lines"]), 2)
        self.assertIn("Notification: From here:", result["omc_errors"])
        self.assertIn("possibly due to missing 'each'", result["omc_errors"])
        self.assertIn("possibly due to missing 'each'", result["reason"])

        # Process FAIL with stderr error also surfaces omc_errors and reason.
        (self.work / "compile.stderr.log").write_text("Error: compiler aborted unexpectedly\n", encoding="utf-8")
        with patch.object(server, "run_external", return_value={"status": "FAIL", "returncode": 1}):
            proc_fail = server.compile_model(self.work, {"modelica": b"model BrokenCar end BrokenCar;"}, manifest, 600, None)
        self.assertEqual(proc_fail["status"], "FAIL")
        self.assertIn("compiler aborted unexpectedly", proc_fail["omc_errors"])
        self.assertIn("compiler aborted unexpectedly", proc_fail["reason"])

    def _run_standalone_compile_with_xml(self, xml_body: str, modelica_code: bytes, parameters: dict) -> dict:
        manifest = {
            **tools.SETTINGS,
            "model_name": "StandaloneCar",
            "modelica_sha256": sha256(modelica_code).hexdigest(),
            "outputs": ["xBody"],
            "parameters": parameters,
        }
        (self.work / "model.exe").write_bytes(b"synthetic-exe")
        (self.work / "model_init.xml").write_text(xml_body, encoding="utf-8")
        (self.work / "compile.stdout.log").write_text(
            "__V13_LOADED__=true\n__V13_CHECK__=true\n__V13_EXE__=model.exe\n"
            "__V13_ERRORS__=\n__V13_ERRORS_END__\n",
            encoding="utf-8",
        )
        with patch.object(server, "run_external", return_value={"status": "PASS"}):
            return server.compile_model(self.work, {"modelica": modelica_code}, manifest, 600, None)

    def test_standalone_structural_integer_calculated_parameter_readback_pass_and_guards(self):
        model_src = b"model StandaloneCar\n  parameter Real bodyMass = 85;\n  parameter Integer stepCount = 20;\nend StandaloneCar;\n"
        params = {"bodyMass": 85.0, "stepCount": 20}

        for variability in ("parameter", "calculatedParameter", "fixed"):
            with self.subTest(variability=variability):
                xml = (
                    '<model>'
                    '<DefaultExperiment startTime="0" stopTime="300" stepSize="0.01" tolerance="1e-5"/>'
                    '<ScalarVariable name="bodyMass" variability="parameter" causality="parameter">'
                    '<Real start="85.0"/></ScalarVariable>'
                    f'<ScalarVariable name="stepCount" variability="{variability}" '
                    'causality="calculatedParameter" isValueChangeable="false" alias="noAlias">'
                    '<Integer start="20" fixed="true"/></ScalarVariable>'
                    '</model>'
                )
                result = self._run_standalone_compile_with_xml(xml, model_src, params)
                self.assertEqual(result["status"], "PASS")
                rb = result["compiled_parameter_readback"]
                self.assertEqual(rb["status"], "PASS")
                self.assertEqual(rb["missing"], [])
                self.assertEqual(rb["different"], [])
                self.assertEqual(rb["xml_start"]["stepCount"], 20)
                self.assertEqual(rb["calculated_parameters"]["stepCount"]["source"], "calculatedParameter")
                self.assertEqual(rb["calculated_parameters"]["stepCount"]["variability"], variability)

        # Value mismatch on calculatedParameter Integer MUST FAIL.
        wrong_val_xml = (
            '<model>'
            '<DefaultExperiment startTime="0" stopTime="300" stepSize="0.01" tolerance="1e-5"/>'
            '<ScalarVariable name="bodyMass"><Real start="85.0"/></ScalarVariable>'
            '<ScalarVariable name="stepCount" variability="parameter" causality="calculatedParameter" '
            'isValueChangeable="false" alias="noAlias"><Integer start="19" fixed="true"/></ScalarVariable>'
            '</model>'
        )
        bad_val = self._run_standalone_compile_with_xml(wrong_val_xml, model_src, params)
        self.assertEqual(bad_val["status"], "FAIL")
        self.assertEqual(bad_val["compiled_parameter_readback"]["status"], "FAIL")
        self.assertEqual(bad_val["compiled_parameter_readback"]["different"], ["stepCount"])

        # Non-integer Real parameter declared as calculatedParameter MUST NOT pass.
        real_calc_xml = (
            '<model>'
            '<DefaultExperiment startTime="0" stopTime="300" stepSize="0.01" tolerance="1e-5"/>'
            '<ScalarVariable name="bodyMass" variability="parameter" causality="calculatedParameter" '
            'isValueChangeable="false" alias="noAlias"><Real start="85.0" fixed="true"/></ScalarVariable>'
            '<ScalarVariable name="stepCount" variability="parameter" causality="parameter">'
            '<Integer start="20" fixed="true"/></ScalarVariable>'
            '</model>'
        )
        real_calc = self._run_standalone_compile_with_xml(real_calc_xml, model_src, params)
        self.assertEqual(real_calc["compiled_parameter_readback"]["status"], "UNKNOWN")
        self.assertEqual(real_calc["compiled_parameter_readback"]["missing"], ["bodyMass"])

        # Mutable or aliased calculatedParameter MUST NOT pass.
        mutable_xml = (
            '<model>'
            '<DefaultExperiment startTime="0" stopTime="300" stepSize="0.01" tolerance="1e-5"/>'
            '<ScalarVariable name="bodyMass"><Real start="85.0"/></ScalarVariable>'
            '<ScalarVariable name="stepCount" variability="parameter" causality="calculatedParameter" '
            'isValueChangeable="true" alias="noAlias"><Integer start="20" fixed="true"/></ScalarVariable>'
            '</model>'
        )
        mutable = self._run_standalone_compile_with_xml(mutable_xml, model_src, params)
        self.assertEqual(mutable["compiled_parameter_readback"]["status"], "UNKNOWN")
        self.assertEqual(mutable["compiled_parameter_readback"]["missing"], ["stepCount"])

    def test_multibody_multi_library_build_script_compile_readback_and_check_build(self):
        planar_bytes = b"package V13Planar end V13Planar;\n"
        mb_bytes = b"package V13MultiBody end V13MultiBody;\n"
        planar_sha = sha256(planar_bytes).hexdigest()
        mb_sha = sha256(mb_bytes).hexdigest()
        model_src = (
            b"model DemoMB\n"
            b"  parameter Real chassisMass = 35.5;\n"
            b"  parameter Real chassisCmX = 0.01;\n"
            b"  parameter Real chassisCmZ = -0.02;\n"
            b"  parameter Real chassisPitchInertia = 1.8;\n"
            b"  parameter Integer nFaces = 2;\n"
            b"  parameter Integer stepCount = 2;\n"
            b"  parameter Real faces[nFaces] = {1.0, 1.28};\n"
            b"  parameter Real levels[nFaces + 1] = {0.36, 0.18, 0.0};\n"
            b"end DemoMB;\n"
        )
        manifest = {
            **tools.SETTINGS,
            "mapping_schema": "confirmed_multibody_v1",
            "model_name": "DemoMB",
            "modelica_sha256": sha256(model_src).hexdigest(),
            "outputs": ["xBody", "zBody", "energyResidualRatio"],
            "parameters": {
                "chassisMass": 35.5,
                "chassisCmX": 0.01,
                "chassisCmZ": -0.02,
                "chassisPitchInertia": 1.8,
                "nFaces": 2,
                "stepCount": 2,
            },
            "terrain_arrays": {
                "terrain_type": "纯下",
                "nFaces": 2,
                "faces": [1.0, 1.28],
                "levels": [0.36, 0.18, 0.0],
            },
            "component_manifest": {
                "library_kind": "v13_multibody",
                "authority_mode": "shared_budget",
                "libraries": [
                    {"filename": "V13Planar.mo", "sha256": planar_sha},
                    {"filename": "V13MultiBody.mo", "sha256": mb_sha},
                ],
                "library_sha256": mb_sha,
            },
        }
        script = server.build_script(manifest)
        self.assertIn('loadFile("V13Planar.mo"', script)
        self.assertIn('loadFile("V13MultiBody.mo"', script)
        self.assertLess(script.index("V13Planar.mo"), script.index("V13MultiBody.mo"))
        self.assertIn("__V13_LIB_0__", script)
        self.assertIn("__V13_LIB_1__", script)
        self.assertIn("variableFilter=\"^(time|xBody|zBody|energyResidualRatio)$\"", script)

        good_xml = (
            '<model>'
            '<DefaultExperiment startTime="0" stopTime="300" stepSize="0.01" tolerance="1e-5"/>'
            '<ScalarVariable name="chassisMass" causality="parameter"><Real start="35.5"/></ScalarVariable>'
            '<ScalarVariable name="chassisCmX" causality="parameter"><Real start="0.01"/></ScalarVariable>'
            '<ScalarVariable name="chassisCmZ" causality="parameter"><Real start="-0.02"/></ScalarVariable>'
            '<ScalarVariable name="chassisPitchInertia" causality="parameter"><Real start="1.8"/></ScalarVariable>'
            '<ScalarVariable name="nFaces" variability="parameter" causality="calculatedParameter" '
            'isValueChangeable="false" alias="noAlias"><Integer start="2" fixed="true"/></ScalarVariable>'
            '<ScalarVariable name="stepCount" variability="parameter" causality="calculatedParameter" '
            'isValueChangeable="false" alias="noAlias"><Integer start="2" fixed="true"/></ScalarVariable>'
            '<ScalarVariable name="faces[1]" causality="parameter"><Real start="1.0" fixed="true"/></ScalarVariable>'
            '<ScalarVariable name="faces[2]" causality="parameter"><Real start="1.28" fixed="true"/></ScalarVariable>'
            '<ScalarVariable name="levels[1]" causality="parameter"><Real start="0.36" fixed="true"/></ScalarVariable>'
            '<ScalarVariable name="levels[2]" causality="parameter"><Real start="0.18" fixed="true"/></ScalarVariable>'
            '<ScalarVariable name="levels[3]" causality="parameter"><Real start="0.0" fixed="true"/></ScalarVariable>'
            '</model>'
        )
        (self.work / "model.exe").write_bytes(b"mb-exe")
        (self.work / "model_init.xml").write_text(good_xml, encoding="utf-8")
        (self.work / "compile.stdout.log").write_text(
            "__V13_OMC__=OpenModelica v1.25.7\n"
            "__V13_MSL__=4.0.0\n"
            "__V13_LIB_0__=true\n"
            "__V13_LIB_1__=true\n"
            "__V13_LIBRARY__=true\n"
            "__V13_LOADED__=true\n"
            "__V13_CHECK__=Check of DemoMB completed successfully.\n"
            "__V13_EXE__=model.exe\n"
            "__V13_ERRORS__=\n__V13_ERRORS_END__\n",
            encoding="utf-8",
        )
        contents = {
            "modelica": model_src,
            "libraries": {"V13Planar.mo": planar_bytes, "V13MultiBody.mo": mb_bytes},
        }
        with patch.object(server, "run_external", return_value={"status": "PASS"}):
            compiled = server.compile_model(self.work, contents, manifest, 600, None)
        self.assertEqual(compiled["status"], "PASS")
        self.assertEqual(compiled["compiled_parameter_readback"]["status"], "PASS")
        self.assertEqual(compiled["compiled_terrain_readback"]["status"], "PASS")
        self.assertEqual(compiled["compiled_terrain_readback"]["faces_checked"], 2)
        self.assertEqual(compiled["compiled_terrain_readback"]["levels_checked"], 3)
        self.assertEqual(server.compiled_readback_status(compiled), "PASS")
        self.assertEqual((self.work / "V13Planar.mo").read_bytes(), planar_bytes)
        self.assertEqual((self.work / "V13MultiBody.mo").read_bytes(), mb_bytes)

        # check_build verifies both libraries and rejects tampering on V13MultiBody.mo
        with patch.object(tools, "build_root", return_value=self.work.parent):
            server.check_build(Path("demo"), compiled, manifest)
            (self.work / "V13MultiBody.mo").write_bytes(b"tampered")
            with self.assertRaisesRegex(ValueError, "V13MultiBody.mo"):
                server.check_build(Path("demo"), compiled, manifest)
            (self.work / "V13MultiBody.mo").write_bytes(mb_bytes)

        # Tampered terrain array element MUST FAIL compile_model
        bad_face_xml = good_xml.replace('name="faces[2]" causality="parameter"><Real start="1.28"',
                                        'name="faces[2]" causality="parameter"><Real start="1.35"')
        (self.work / "model_init.xml").write_text(bad_face_xml, encoding="utf-8")
        with patch.object(server, "run_external", return_value={"status": "PASS"}):
            bad_compiled = server.compile_model(self.work, contents, manifest, 600, None)
        self.assertEqual(bad_compiled["status"], "FAIL")
        self.assertEqual(bad_compiled["compiled_terrain_readback"]["status"], "FAIL")
        self.assertEqual(bad_compiled["compiled_terrain_readback"]["different"], ["faces[2]"])
        self.assertEqual(server.compiled_readback_status(bad_compiled), "FAIL")

        # Collapsed calculatedParameter terrain array (start=None) MUST NOT pass
        collapsed_xml = good_xml.replace('name="levels[2]" causality="parameter"><Real start="0.18" fixed="true"/>',
                                         'name="levels[2]" causality="calculatedParameter"><Real fixed="true"/>')
        (self.work / "model_init.xml").write_text(collapsed_xml, encoding="utf-8")
        with patch.object(server, "run_external", return_value={"status": "PASS"}):
            collapsed = server.compile_model(self.work, contents, manifest, 600, None)
        self.assertEqual(collapsed["status"], "FAIL")
        self.assertEqual(collapsed["compiled_terrain_readback"]["status"], "UNKNOWN")
        self.assertEqual(collapsed["compiled_terrain_readback"]["missing"], ["levels[2]"])

        # Prismatic actuator Evaluate=true axisX/axisZ (immutable calculatedParameter Real with exact start) MUST PASS,
        # while tampered axisZ MUST FAIL and non-axis Real (chassisMass) as calculatedParameter MUST STILL FAIL.
        axis_src = (
            b"model DemoMB\n"
            b"  parameter Real chassisMass = 35.5;\n"
            b"  parameter Real noseSlider_axisX = 0.0;\n"
            b"  parameter Real noseSlider_axisZ = -1.0;\n"
            b"  parameter Integer nFaces = 2;\n"
            b"  parameter Real faces[nFaces] = {1.0, 1.28};\n"
            b"  parameter Real levels[nFaces + 1] = {0.36, 0.18, 0.0};\n"
            b"end DemoMB;\n"
        )
        axis_manifest = {
            **manifest,
            "modelica_sha256": sha256(axis_src).hexdigest(),
            "parameters": {
                "chassisMass": 35.5,
                "noseSlider_axisX": 0.0,
                "noseSlider_axisZ": -1.0,
                "nFaces": 2,
            },
            "multibody_spec": {"mechanisms": [{"id": "noseSlider", "type": "直线伸缩"}]},
        }
        axis_xml = (
            '<model>'
            '<DefaultExperiment startTime="0" stopTime="300" stepSize="0.01" tolerance="1e-5"/>'
            '<ScalarVariable name="chassisMass" causality="parameter"><Real start="35.5"/></ScalarVariable>'
            '<ScalarVariable name="noseSlider_axisX" variability="parameter" causality="calculatedParameter" '
            'isValueChangeable="false" alias="noAlias"><Real start="0.0" fixed="true"/></ScalarVariable>'
            '<ScalarVariable name="noseSlider_axisZ" variability="parameter" causality="calculatedParameter" '
            'isValueChangeable="false" alias="noAlias"><Real start="-1.0" fixed="true"/></ScalarVariable>'
            '<ScalarVariable name="nFaces" variability="parameter" causality="calculatedParameter" '
            'isValueChangeable="false" alias="noAlias"><Integer start="2" fixed="true"/></ScalarVariable>'
            '<ScalarVariable name="faces[1]" causality="parameter"><Real start="1.0" fixed="true"/></ScalarVariable>'
            '<ScalarVariable name="faces[2]" causality="parameter"><Real start="1.28" fixed="true"/></ScalarVariable>'
            '<ScalarVariable name="levels[1]" causality="parameter"><Real start="0.36" fixed="true"/></ScalarVariable>'
            '<ScalarVariable name="levels[2]" causality="parameter"><Real start="0.18" fixed="true"/></ScalarVariable>'
            '<ScalarVariable name="levels[3]" causality="parameter"><Real start="0.0" fixed="true"/></ScalarVariable>'
            '</model>'
        )
        axis_contents = {**contents, "modelica": axis_src}
        (self.work / "model_init.xml").write_text(axis_xml, encoding="utf-8")
        with patch.object(server, "run_external", return_value={"status": "PASS"}):
            axis_ok = server.compile_model(self.work, axis_contents, axis_manifest, 600, None)
        self.assertEqual(axis_ok["status"], "PASS")
        self.assertEqual(axis_ok["compiled_parameter_readback"]["status"], "PASS")
        self.assertEqual(axis_ok["compiled_parameter_readback"]["xml_start"]["noseSlider_axisZ"], -1.0)

        # Tampered axisZ start value -> FAIL
        (self.work / "model_init.xml").write_text(axis_xml.replace('start="-1.0"', 'start="1.0"'), encoding="utf-8")
        with patch.object(server, "run_external", return_value={"status": "PASS"}):
            axis_bad = server.compile_model(self.work, axis_contents, axis_manifest, 600, None)
        self.assertEqual(axis_bad["status"], "FAIL")
        self.assertEqual(axis_bad["compiled_parameter_readback"]["different"], ["noseSlider_axisZ"])

        # Non-axis Real (chassisMass) marked calculatedParameter MUST STILL FAIL
        non_axis_xml = axis_xml.replace(
            '<ScalarVariable name="chassisMass" causality="parameter"><Real start="35.5"/></ScalarVariable>',
            '<ScalarVariable name="chassisMass" variability="parameter" causality="calculatedParameter" '
            'isValueChangeable="false" alias="noAlias"><Real start="35.5" fixed="true"/></ScalarVariable>',
        )
        (self.work / "model_init.xml").write_text(non_axis_xml, encoding="utf-8")
        with patch.object(server, "run_external", return_value={"status": "PASS"}):
            non_axis_bad = server.compile_model(self.work, axis_contents, axis_manifest, 600, None)
        self.assertEqual(non_axis_bad["status"], "FAIL")
        self.assertIn("chassisMass", non_axis_bad["compiled_parameter_readback"]["missing"])

    def test_multibody_simulate_dispatch_requires_compiled_terrain_readback(self):
        # P1-7: simulate dispatch for v13_multibody must reject compile receipts missing compiled_terrain_readback
        project = self.work / "mb_sim_guard"
        project.mkdir()
        sources = project / "双源码" / "装配-test"
        sources.mkdir(parents=True)
        model_src = b"model DemoMB end DemoMB;\n"
        sysml_src = b"package P {}\n"
        manifest = {
            **tools.SETTINGS,
            "design_sha256": "a" * 64,
            "mapping_schema": "confirmed_multibody_v1",
            "model_name": "DemoMB",
            "modelica_sha256": sha256(model_src).hexdigest(),
            "sysml_sha256": sha256(sysml_src).hexdigest(),
            "outputs": ["xBody"],
            "parameters": {"chassisMass": 35.5},
            "component_manifest": {
                "library_kind": "v13_multibody",
                "authority_mode": "shared_budget",
                "library_sha256": "b" * 64,
            },
        }
        manifest_sha = sha256(json.dumps(manifest, sort_keys=True).encode("utf-8")).hexdigest()
        mapping_sha = "c" * 64
        source_key = sha256((manifest_sha + mapping_sha).encode("ascii")).hexdigest()
        contents = {"modelica": model_src, "sysml": sysml_src}
        authority = {"编译超时秒": 600, "仿真超时秒": 600, "仿真次数": 3}

        compile_without_terrain = {
            "status": "PASS",
            "attempt": 1,
            "compiled_parameter_readback": {"status": "PASS"},
            "compiled_settings_readback": {"status": "PASS"},
        }
        compile_with_terrain = {
            **compile_without_terrain,
            "compiled_terrain_readback": {"status": "PASS"},
        }

        with tools.ledger(project, create=True) as conn:
            conn.execute(
                "INSERT INTO attempts(operation, number, source_sha256, authority_sha256, dependency, started_utc, result) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("compile", 1, source_key, "auth-sha", 1, "2026-12-02T00:00:00+00:00", json.dumps(compile_without_terrain)),
            )
            conn.commit()

        from week14 import multibody_assembly as mba

        with patch.object(tools, "bound_sources", return_value=(manifest, manifest_sha, dict(contents))), \
                patch.object(tools, "vehicle_authority", return_value=None), \
                patch.object(server, "confirmed_mapping", return_value=(mapping_sha, {})), \
                patch.object(mba, "verified_multibody_bundle", return_value=(None, {})), \
                patch.object(tools, "tool_authority", return_value=(authority, "auth-sha", None)):
            with self.assertRaisesRegex(ValueError, "地形折线数组"):
                server.dispatch(project, "simulate", sources, 1, compile_attempt=1)

        # Once compiled_terrain_readback is present and PASS, dispatch advances past the readback gate to check_build
        with tools.ledger(project) as conn:
            conn.execute(
                "UPDATE attempts SET result=? WHERE operation='compile' AND number=1",
                (json.dumps(compile_with_terrain),),
            )
            conn.commit()

        with patch.object(tools, "bound_sources", return_value=(manifest, manifest_sha, dict(contents))), \
                patch.object(tools, "vehicle_authority", return_value=None), \
                patch.object(server, "confirmed_mapping", return_value=(mapping_sha, {})), \
                patch.object(mba, "verified_multibody_bundle", return_value=(None, {})), \
                patch.object(tools, "tool_authority", return_value=(authority, "auth-sha", None)), \
                patch.object(server, "check_build", side_effect=RuntimeError("passed_readback_gate")):
            with self.assertRaisesRegex(RuntimeError, "passed_readback_gate"):
                server.dispatch(project, "simulate", sources, 1, compile_attempt=1)


if __name__ == "__main__":
    unittest.main()
