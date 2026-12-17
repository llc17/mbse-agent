"""Offline regression tests for M5.2 CLI & budget gate fixes (P1-1, P1-2, P1-3, P1-4, P1-7b)."""

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

import component_assembly as assembly
import design_followup as followup
import design_http as http_mod
import design_request as req_mod
import model_settings as settings
import source_repair
import sysml_connections as sysml_conn
import v13
import v13_project_cli as cli
from week14.tests.test_component_assembly import MANIFEST as COMP_MANIFEST, PARAMETERS as COMP_PARAMS, fixture as planar_fixture
from week14.tests.test_design_contract import _reply


def _field(name, value, unit, *, option=None, sheet="任务与整车", row=18, state="用户锁定"):
    return {
        "sheet": sheet,
        "row": row,
        "field": name,
        "value": value,
        "unit": unit,
        "option": option,
        "state": state,
    }


def _auth_args(**overrides):
    base = dict(
        model="deepseek-flash",
        requests=8,
        repairs=3,
        single_input=600000,
        max_output=None,
        timeout=1800,
        fee="1.00",
        hours=4.0,
        parse_limit=3,
        compile_limit=3,
        simulate_limit=3,
        parse_timeout=180,
        compile_timeout=600,
        simulate_timeout=900,
        proposal=None,
        reason="M5.2 单测授权",
        approval_note="批准",
        yes=True,
        force=False,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _write_json(path: Path, obj) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = req_mod.json_bytes(obj)
    path.write_bytes(raw)
    return raw


def _record_completed_slot(
    project: Path,
    slot_name: str,
    *,
    action: str,
    record_id: str,
    req_sha: str,
    first_sha: str,
    limits: dict,
    first_auth: dict,
    prompt_tokens: int = 1000,
    completion_tokens: int = 1000,
) -> Path:
    slot = project / "执行记录" / slot_name
    resp = slot / "响应"
    resp.mkdir(parents=True, exist_ok=True)
    raw = req_mod.json_bytes({
        "id": f"mock-{slot_name}",
        "model": limits["模型"],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
        "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "{}"}}],
    })
    launch = {
        "动作": action,
        "输入记录": record_id,
        "请求SHA256": req_sha,
        "共享预算编号": limits["编号"],
        "启动UTC": datetime.now(timezone.utc).isoformat(),
        "执行授权": dict(first_auth, 动作=action, 请求SHA256=req_sha),
    }
    if slot_name == http_mod.ACTION:
        launch["共享预算"] = limits
    else:
        launch["原始请求SHA256"] = first_sha
    _write_json(slot / "启动.json", launch)
    (resp / "原始回复.json").write_bytes(raw)
    _write_json(resp / "HTTP.json", {
        "请求SHA256": req_sha,
        "HTTP状态": 200,
        "原始回复SHA256": sha256(raw).hexdigest(),
    })
    return slot


class TestP1_1EmptyMassLockedConflicts(unittest.TestCase):
    def test_empty_mass_basis_does_not_false_positive_against_total_mass(self):
        # D18 = 40 kg (空车, 用户锁定) + D19 = 20 kg (用户已给) -> 整车总质量 60 kg 无冲突
        fields = [
            _field("已知车辆质量", 40, "kg · 请选择", option="kg · 空车", row=18, state="用户锁定"),
            _field("任务载荷质量", 20, "kg", row=19, state="用户已给"),
        ]
        task = (
            "空车质量 40 kg，空车重 40000 g，整备质量为 40 kg，净重=40 kg。\n"
            "任务载荷质量 20 kg，整车质量为 60 kg，车辆总质量 60 kg，总质量 60000 g，整车总质量：60 kg。\n"
        )
        self.assertEqual(req_mod.locked_conflicts(fields, task), [])

        # D19 为空或非数值时，D18 空车重也不得与「整车质量/总质量」误报冲突
        fields_no_payload = [
            _field("已知车辆质量", 40, "kg · 请选择", option="kg · 空车", row=18, state="用户锁定"),
            _field("任务载荷质量", None, "kg", row=19, state="委派 AI"),
        ]
        self.assertEqual(
            req_mod.locked_conflicts(fields_no_payload, "整车质量 60 kg，车辆总质量 65 kg，总质量为 70 kg。"),
            [],
        )

    def test_empty_mass_catches_real_empty_and_combined_total_conflicts(self):
        fields = [
            _field("已知车辆质量", 40, "kg · 请选择", option="kg · 空车", row=18, state="用户锁定"),
            _field("任务载荷质量", 20, "kg", row=19, state="用户已给"),
        ]
        for sentence in (
            "空车质量 45 kg",
            "空车重为 38 kg",
            "整备质量 = 42 kg",
            "净重：35 kg",
        ):
            with self.subTest(empty_conflict=sentence):
                conflicts = req_mod.locked_conflicts(fields, sentence)
                self.assertEqual(len(conflicts), 1, sentence)
                self.assertEqual(conflicts[0]["字段"], "已知车辆质量")
                self.assertEqual(conflicts[0]["表内锁定原值"], 40)
                self.assertIn("空车", conflicts[0]["表内单位"])

        for sentence in (
            "整车质量为 65 kg",
            "车辆总质量 55 kg",
            "总质量 = 70 kg",
            "整车总质量：62 kg",
        ):
            with self.subTest(total_conflict=sentence):
                conflicts = req_mod.locked_conflicts(fields, sentence)
                self.assertEqual(len(conflicts), 1, sentence)
                self.assertEqual(conflicts[0]["字段"], "已知车辆质量")
                self.assertIn("D18+D19", conflicts[0]["填写表位置"])
                self.assertIn("60", str(conflicts[0]["表内锁定原值"]))

    def test_loaded_mass_basis_keeps_original_behavior(self):
        fields = [
            _field("已知车辆质量", 60, "kg · 请选择", option="kg · 含本次载荷", row=18, state="用户锁定"),
            _field("任务载荷质量", 20, "kg", row=19, state="用户已给"),
        ]
        self.assertEqual(req_mod.locked_conflicts(fields, "整车质量 60 kg，空车重 40 kg。"), [])
        conflicts = req_mod.locked_conflicts(fields, "整车质量为 65 kg。")
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["字段"], "已知车辆质量")
        self.assertEqual(conflicts[0]["表内锁定原值"], 60)
        self.assertEqual(conflicts[0]["表内单位"], "kg")

    def test_end_to_end_prepare_preview_with_real_workbook_empty_mass(self):
        from openpyxl import load_workbook

        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            proj = tmp_path / "空车预览测试"
            proj.mkdir()
            wb_path = proj / v13.FORM
            wb = load_workbook(v13.TEMPLATE)
            ws = wb["任务与整车"]
            ws["C14"] = "kg · 空车"
            ws["D14"] = 40
            ws["G14"] = "用户锁定"
            ws["D15"] = 20
            ws["G15"] = "用户已给"
            wb.save(wb_path)
            wb.close()

            (proj / v13.TASK).write_text("空车质量 40 kg，整车总质量 60 kg。", encoding="utf-8")
            with redirect_stdout(StringIO()):
                rec_ok = v13.prepare_input(proj, show_next=False)
                rc_ok = req_mod.prepare_preview(rec_ok, v13.TEMPLATE, v13.FORM)
            self.assertEqual(rc_ok, 0)

            (proj / v13.TASK).write_text("空车质量 40 kg，整车质量 68 kg。", encoding="utf-8")
            out_bad = StringIO()
            with redirect_stdout(out_bad):
                rec_bad = v13.prepare_input(proj, show_next=False)
                rc_bad = req_mod.prepare_preview(rec_bad, v13.TEMPLATE, v13.FORM)
            self.assertEqual(rc_bad, 2)
            self.assertIn("D14+D15", out_bad.getvalue())


class TestP1_2V13PlanarSourceRepairProtection(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.project = Path(self._tmp.name) / "planar_repair_proj"
        self.project.mkdir()
        self.record_id = "1" * 64
        self.first_sha = "2" * 64
        self.design_id = "3" * 64
        self.candidate = {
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
        self.version = {
            "输入记录": self.record_id,
            "请求SHA256": self.first_sha,
            "整车候选": self.candidate,
        }
        self.requirements = {
            "design_sha256": self.design_id,
            "input_sha256": self.record_id,
            "mapping_schema": "confirmed_planar_v1",
            "parameters": COMP_PARAMS,
            "outputs": COMP_MANIFEST["outputs"],
            "optional_outputs": COMP_MANIFEST["optional_outputs"],
            "stop_time_s": 300.0,
            "output_interval_s": 0.01,
            "intervals": 30000,
            "tolerance": 1e-5,
            "max_step_s": 0.002,
        }
        with redirect_stdout(StringIO()):
            cli.run_authorize(_auth_args(fee="2.00"), self.project)
        self.lib_bytes = (ROOT / "modules" / assembly.LIBRARY).read_bytes()
        self.lib_sha = sha256(self.lib_bytes).hexdigest()
        self.probe_info = {
            "library_sha256": self.lib_sha,
            "probe_sha256": "p" * 64,
            "csv_sha256": "c" * 64,
            "probe_dir": str(self.project),
            "checks_passed": 38,
            "reused": True,
        }
        self.good_sysml = sysml_conn.build_sysml_skeleton(self.candidate, COMP_PARAMS).encode("utf-8")
        self.good_mo = planar_fixture().replace("Fixture", assembly.MODEL).encode("utf-8")

    def _create_planar_bundle(self, *, authority_mode="shared_budget", sysml_bytes=None, product_mo=None):
        sysml_bytes = sysml_bytes if sysml_bytes is not None else self.good_sysml
        product_mo = product_mo if product_mo is not None else self.good_mo
        eff_mo, terr_prov, terr_rep = assembly.terrain_artifacts(product_mo, COMP_PARAMS)
        comp_manifest = {
            "design_sha256": self.design_id,
            "library_sha256": self.lib_sha,
            "probe_sha256": self.probe_info["probe_sha256"],
            "probe_csv_sha256": self.probe_info["csv_sha256"],
            "probe_dir": self.probe_info["probe_dir"],
            "skeleton_sha256": sha256(self.good_sysml).hexdigest(),
            "request_action": "后续-01",
            "raw_sha256": "r" * 64,
            "auto_repairs": [],
        }
        if authority_mode is not None:
            comp_manifest["authority_mode"] = authority_mode
        manifest = dict(
            self.requirements,
            model_name=assembly.MODEL,
            modelica_sha256=sha256(eff_mo).hexdigest(),
            sysml_sha256=sha256(sysml_bytes).hexdigest(),
            component_manifest=comp_manifest,
            terrain_mapping=terr_prov,
        )
        rep = assembly.reports(manifest, eff_mo, sysml_bytes, self.candidate)
        checks_bytes = req_mod.json_bytes(rep)
        manifest["checks_sha256"] = sha256(checks_bytes).hexdigest()
        manifest_bytes = req_mod.json_bytes(manifest)
        m_sha = sha256(manifest_bytes).hexdigest()
        bundle_dir = self.project / "双源码" / f"装配-{m_sha}"
        bundle_dir.mkdir(parents=True, exist_ok=True)
        (bundle_dir / "manifest.json").write_bytes(manifest_bytes)
        (bundle_dir / "model.mo").write_bytes(eff_mo)
        (bundle_dir / "model.sysml").write_bytes(sysml_bytes)
        (bundle_dir / assembly.LIBRARY).write_bytes(self.lib_bytes)
        (bundle_dir / "SysML骨架.sysml").write_bytes(self.good_sysml)
        (bundle_dir / "装配核查.json").write_bytes(checks_bytes)
        (bundle_dir / "产品装配原文.mo").write_bytes(product_mo)
        (bundle_dir / "地形映射.json").write_bytes(terr_rep)
        return bundle_dir, m_sha

    def _seed_ledger(self, op: str, record: dict):
        db = self.project / "执行记录" / "工具账本.sqlite"
        db.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS attempts (operation TEXT, number INTEGER, source_sha256 TEXT, "
            "authority_sha256 TEXT, dependency INTEGER, started_utc TEXT, result TEXT)"
        )
        conn.execute(
            "INSERT INTO attempts VALUES (?, ?, ?, ?, ?, ?, ?)",
            (op, 1, "s" * 64, "a" * 64, None if op == "parse" else 1,
             "2026-12-04T00:00:00+00:00", json.dumps(record, ensure_ascii=False)),
        )
        conn.commit()
        conn.close()

    def test_shared_planar_modelica_and_sysml_repair_preserve_bundle_and_verify(self):
        orig_dir, orig_sha = self._create_planar_bundle(authority_mode="shared_budget")
        self._seed_ledger("compile", {
            "status": "FAIL",
            "manifest_sha256": orig_sha,
            "omc_error_lines": ["[model.mo:12:3] Error: synthetic planar compile error"],
        })

        captured = []

        def fake_request(proj, rec, first, action, body):
            captured.append((action, body))
            slot = proj / "执行记录" / f"后续-{len(captured) + 1:02d}"
            slot.mkdir(parents=True, exist_ok=True)
            content = (
                self.good_mo.decode("utf-8")
                if action == "Modelica源码纠错"
                else self.good_sysml.decode("utf-8")
            )
            raw = req_mod.json_bytes({
                "id": f"rep-{len(captured)}",
                "model": settings.MODEL,
                "choices": [{"finish_reason": "stop", "message": {"content": content}}],
            })
            return raw, slot

        with patch.object(source_repair, "load_confirmed_design", return_value={"设计版本": self.version}), \
                patch.object(source_repair, "mapping", return_value=("爬楼任务", self.requirements)), \
                patch.object(source_repair, "request", side_effect=fake_request):
            out_mo = StringIO()
            with redirect_stdout(out_mo):
                rc_mo = source_repair.correct_source(
                    self.project, self.design_id, "modelica", sources=orig_dir
                )
        self.assertEqual(rc_mo, 0, out_mo.getvalue())
        self.assertEqual(len(list((self.project / "双源码").glob("生成-*"))), 0)
        repaired_dirs = [p for p in (self.project / "双源码").glob("装配-*") if p != orig_dir]
        self.assertEqual(len(repaired_dirs), 1)
        rep_dir = repaired_dirs[0]

        # Must use V13Planar wrapper system prompt (NOT standalone MODELICA prompt)
        self.assertEqual(captured[0][0], "Modelica源码纠错")
        self.assertIn("V13Planar.Vehicle", captured[0][1]["messages"][0]["content"])
        sent_user = json.loads(captured[0][1]["messages"][-1]["content"])
        self.assertIn("上次失败Modelica", sent_user)
        self.assertTrue(any("synthetic planar compile error" in x for x in sent_user["上次失败原因"]))

        # Repaired bundle preserves component_manifest, V13Planar.mo, terrain_mapping & passes verified_bundle
        from design_tools import bound_sources
        rep_manifest, rep_sha, rep_contents = bound_sources(self.project, rep_dir)
        self.assertEqual(rep_manifest["parent_manifest_sha256"], orig_sha)
        self.assertEqual(rep_manifest["model_name"], assembly.MODEL)
        self.assertEqual(rep_manifest["component_manifest"]["authority_mode"], "shared_budget")
        self.assertEqual(len(rep_manifest["component_manifest"]["auto_repairs"]), 1)
        self.assertIn("terrain_mapping", rep_manifest)
        self.assertTrue((rep_dir / assembly.LIBRARY).is_file())
        self.assertTrue((rep_dir / "产品装配原文.mo").is_file())
        self.assertTrue((rep_dir / "地形映射.json").is_file())
        with patch("component_probe.ensure_shared_probe", return_value=self.probe_info):
            _, lib_out = assembly.verified_bundle(self.project, rep_dir, rep_manifest, rep_contents, self.candidate)
        self.assertEqual(lib_out, self.lib_bytes)

        # SysML repair on the same shared_budget V13Planar bundle also preserves everything
        with patch.object(source_repair, "load_confirmed_design", return_value={"设计版本": self.version}), \
                patch.object(source_repair, "mapping", return_value=("爬楼任务", self.requirements)), \
                patch.object(source_repair, "request", side_effect=fake_request):
            out_sy = StringIO()
            with redirect_stdout(out_sy):
                rc_sy = source_repair.correct_source(
                    self.project, self.design_id, "sysml", sources=rep_dir, issue="补充 SysML 注释"
                )
        self.assertEqual(rc_sy, 0, out_sy.getvalue())
        self.assertEqual(len(list((self.project / "双源码").glob("生成-*"))), 0)
        latest = cli.resolve_sources_dir(self.project, None)
        latest_manifest, _, latest_contents = bound_sources(self.project, latest)
        self.assertEqual(latest_manifest["parent_manifest_sha256"], rep_sha)
        self.assertEqual(len(latest_manifest["component_manifest"]["auto_repairs"]), 2)
        with patch("component_probe.ensure_shared_probe", return_value=self.probe_info):
            assembly.verified_bundle(self.project, latest, latest_manifest, latest_contents, self.candidate)

    def test_legacy_or_incomplete_planar_bundle_refused_without_standalone_fallback(self):
        # 1. Legacy non-shared_budget component bundle -> refused cleanly before calling API
        legacy_dir, _ = self._create_planar_bundle(authority_mode=None)
        with patch.object(source_repair, "load_confirmed_design", return_value={"设计版本": self.version}), \
                patch.object(source_repair, "request") as mock_req:
            with self.assertRaisesRegex(ValueError, "组件装配包.*--standalone"):
                source_repair.correct_source(
                    self.project, self.design_id, "modelica", sources=legacy_dir, issue="尝试修复"
                )
            mock_req.assert_not_called()
        self.assertEqual(len(list((self.project / "双源码").glob("生成-*"))), 0)

        # 2. Shared-budget V13Planar bundle missing V13Planar.mo or 产品装配原文.mo -> refused cleanly before calling API
        broken_dir, _ = self._create_planar_bundle(authority_mode="shared_budget")
        (broken_dir / assembly.LIBRARY).unlink()
        with patch.object(source_repair, "load_confirmed_design", return_value={"设计版本": self.version}), \
                patch.object(source_repair, "request") as mock_req:
            with self.assertRaisesRegex(ValueError, "缺少 V13Planar.mo"):
                source_repair.correct_source(
                    self.project, self.design_id, "modelica", sources=broken_dir, issue="尝试修复"
                )
            mock_req.assert_not_called()
        self.assertEqual(len(list((self.project / "双源码").glob("生成-*"))), 0)

        (broken_dir / assembly.LIBRARY).write_bytes(self.lib_bytes)
        (broken_dir / "产品装配原文.mo").unlink()
        with patch.object(source_repair, "load_confirmed_design", return_value={"设计版本": self.version}), \
                patch.object(source_repair, "request") as mock_req:
            with self.assertRaisesRegex(ValueError, "缺少 产品装配原文.mo"):
                source_repair.correct_source(
                    self.project, self.design_id, "modelica", sources=broken_dir, issue="尝试修复"
                )
            mock_req.assert_not_called()
        self.assertEqual(len(list((self.project / "双源码").glob("生成-*"))), 0)

        # 3. Clean shared-budget V13Planar bundle with no failure & no --issue -> refused cleanly
        clean_dir, _ = self._create_planar_bundle(authority_mode="shared_budget")
        with patch.object(source_repair, "load_confirmed_design", return_value={"设计版本": self.version}), \
                patch.object(source_repair, "request") as mock_req:
            with self.assertRaisesRegex(ValueError, "未检出 modelica"):
                source_repair.correct_source(self.project, self.design_id, "modelica", sources=clean_dir)
            mock_req.assert_not_called()


class TestP1_3NoDirtyArtifactsOnPreSendFailure(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.project = Path(self._tmp.name) / "无脏落盘测试"
        self.project.mkdir()
        self.snapshot = "a" * 64
        self.payload = json.dumps({
            **settings.streaming_settings(settings.MODEL, max_tokens=131072),
            "messages": [{"role": "user", "content": "测试输入"}],
        }).encode("utf-8")
        self.auth_dir = self.project / "执行授权"
        self.auth_dir.mkdir()
        now = datetime.now(timezone.utc)
        self.limits = {
            "状态": "已批准",
            "项目": self.project.name,
            "模型": settings.MODEL,
            "编号": "p13-test",
            "开始UTC": (now - timedelta(minutes=5)).isoformat(),
            "截止UTC": (now + timedelta(hours=1)).isoformat(),
            "请求次数": 4,
            "纠错轮数": 2,
            "纠错请求次数": 2,
            "输入token": 400000,
            "输出token": 4 * 131072,
            "单次输入": 100000,
            "单次输出": 131072,
            "请求超时秒": 600,
            "费用USD": "1.00",
            "输入单价USD每百万": "0.30",
            "输出单价USD每百万": "1.20",
        }
        _write_json(self.auth_dir / "共享预算.json", self.limits)

    def test_first_design_missing_api_key_expired_and_low_fee_leave_zero_dirty_files(self):
        # 1. Missing API key -> no 首次设计.json and no 执行记录/首次整车设计
        with patch.object(http_mod, "api_key", side_effect=ValueError("执行程序未取得 DeepSeek 凭据。")), \
                patch.object(http_mod.subprocess, "run") as mock_run:
            with self.assertRaisesRegex(ValueError, "凭据"):
                http_mod.real_completion(self.project, self.snapshot, self.payload)
            mock_run.assert_not_called()
        self.assertFalse((self.auth_dir / "首次设计.json").exists())
        self.assertFalse((self.project / "执行记录" / http_mod.ACTION).exists())
        self.assertEqual(followup.usage(self.project)["请求"], 0)

        # 2. Expired shared budget -> api_key not called, no dirty files
        expired = dict(self.limits, 截止UTC=(datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat())
        _write_json(self.auth_dir / "共享预算.json", expired)
        with patch.object(http_mod, "api_key") as mock_key, \
                patch.object(http_mod.subprocess, "run") as mock_run:
            with self.assertRaisesRegex(ValueError, "已到期"):
                http_mod.real_completion(self.project, self.snapshot, self.payload)
            mock_key.assert_not_called()
            mock_run.assert_not_called()
        self.assertFalse((self.auth_dir / "首次设计.json").exists())
        self.assertFalse((self.project / "执行记录" / http_mod.ACTION).exists())

        # 3. Insufficient fee -> api_key not called, no dirty files
        poor = dict(self.limits, 费用USD="0.001")
        _write_json(self.auth_dir / "共享预算.json", poor)
        with patch.object(http_mod, "api_key") as mock_key, \
                patch.object(http_mod.subprocess, "run") as mock_run:
            with self.assertRaisesRegex(ValueError, "保守费用超过分配金额"):
                http_mod.real_completion(self.project, self.snapshot, self.payload)
            mock_key.assert_not_called()
            mock_run.assert_not_called()
        self.assertFalse((self.auth_dir / "首次设计.json").exists())
        self.assertFalse((self.project / "执行记录" / http_mod.ACTION).exists())

        # 4. Clock crosses deadline right after staging & before subprocess.run -> cleans up BOTH slot and 首次设计.json
        _write_json(self.auth_dir / "共享预算.json", self.limits)
        base_now = datetime.now(timezone.utc)
        after_deadline = datetime.fromisoformat(self.limits["截止UTC"]) + timedelta(seconds=5)
        call_count = 0

        class TickClock(datetime):
            @classmethod
            def now(cls, tz=None):
                nonlocal call_count
                call_count += 1
                # First 4 checks (remaining, first_shared_budget, pre-stage remaining, 启动UTC) see valid time;
                # final pre-subprocess check sees expired time.
                return base_now if call_count <= 4 else after_deadline

        with patch.object(http_mod, "datetime", TickClock), \
                patch.object(http_mod, "api_key", return_value="dummy"), \
                patch.object(http_mod.subprocess, "run") as mock_run:
            with self.assertRaisesRegex(ValueError, "启动前预算已到期"):
                http_mod.real_completion(self.project, self.snapshot, self.payload)
            mock_run.assert_not_called()
        self.assertFalse((self.auth_dir / "首次设计.json").exists())
        self.assertFalse((self.project / "执行记录" / http_mod.ACTION).exists())

    def test_followup_missing_key_or_pre_launch_expiry_leaves_no_orphan_slot(self):
        first_sha = sha256(self.payload).hexdigest()
        first_auth = http_mod._mint_first_approval(self.project, self.snapshot, self.payload, self.limits)
        _write_json(self.auth_dir / "首次设计.json", first_auth)
        _record_completed_slot(
            self.project,
            http_mod.ACTION,
            action=http_mod.ACTION,
            record_id=self.snapshot,
            req_sha=first_sha,
            first_sha=first_sha,
            limits=self.limits,
            first_auth=first_auth,
        )
        follow_body = {
            **settings.streaming_settings(settings.MODEL, max_tokens=131072),
            "messages": [{"role": "user", "content": "后续请求测试"}],
        }

        # 1. Missing API key -> no 后续-01 left behind
        with patch.object(followup, "api_key", side_effect=ValueError("执行程序未取得 DeepSeek 凭据。")), \
                patch.object(followup.subprocess, "run") as mock_run:
            with self.assertRaisesRegex(ValueError, "凭据"):
                followup.request(self.project, self.snapshot, first_sha, "整车设计纠错", follow_body)
            mock_run.assert_not_called()
        self.assertFalse((self.project / "执行记录" / "后续-01").exists())

        # 2. Clock crosses deadline right after staging & before subprocess.run -> 后续-01 cleaned up, ledger NOT locked
        base_now = datetime.now(timezone.utc)
        after_deadline = datetime.fromisoformat(self.limits["截止UTC"]) + timedelta(seconds=5)
        call_count = 0

        class FollowupTickClock(datetime):
            @classmethod
            def now(cls, tz=None):
                nonlocal call_count
                call_count += 1
                # Calls 1..4 are inside lock (window check, stop check, post-api_key check, 启动UTC);
                # call 5 is post-commit pre-subprocess remaining check -> expired.
                return base_now if call_count <= 4 else after_deadline

        with patch.object(followup, "datetime", FollowupTickClock), \
                patch.object(followup, "api_key", return_value="dummy"), \
                patch.object(followup.subprocess, "run") as mock_run:
            with self.assertRaisesRegex(ValueError, "出站前已到期"):
                followup.request(self.project, self.snapshot, first_sha, "整车设计纠错", follow_body)
            mock_run.assert_not_called()
        self.assertFalse((self.project / "执行记录" / "后续-01").exists())
        self.assertEqual(cli._unresolved_api_slots(self.project), [])


class TestP1_4AuthorizeForceProtection(unittest.TestCase):
    def test_authorize_force_allowed_before_launch_and_blocked_after_launch(self):
        with TemporaryDirectory() as tmp:
            project = Path(tmp) / "预算覆写守门测试"
            project.mkdir()

            # 1. Initial authorize succeeds; second without --force refused; with --force BEFORE launch succeeds
            with redirect_stdout(StringIO()):
                self.assertEqual(cli.run_authorize(_auth_args(fee="1.00", force=False), project), 0)
            with self.assertRaisesRegex(ValueError, "已有执行授权"):
                cli.run_authorize(_auth_args(fee="2.00", force=False), project)
            # Stale unlaunched 首次设计.json gets cleared by --force before launch
            stale_first = project / "执行授权" / "首次设计.json"
            stale_first.write_text("{}", encoding="utf-8")
            with redirect_stdout(StringIO()):
                self.assertEqual(cli.run_authorize(_auth_args(fee="2.00", force=True), project), 0)
            self.assertFalse(stale_first.exists())
            original_shared = (project / "执行授权" / "共享预算.json").read_bytes()
            self.assertEqual(json.loads(original_shared)["费用USD"], "2.00")

            # 2. Once 首次整车设计/启动.json exists, even --force MUST fail and keep 共享预算.json intact
            first_slot = project / "执行记录" / "首次整车设计"
            first_slot.mkdir(parents=True)
            (first_slot / "启动.json").write_text('{"动作":"首次整车设计"}', encoding="utf-8")
            import re
            cmd_pat = re.escape(cli.cli_cmd())
            with self.assertRaisesRegex(ValueError, rf"已存在已启动的调用记录.*首次整车设计.*绑定不一致.*{cmd_pat} new"):
                cli.run_authorize(_auth_args(fee="5.00", force=True), project)
            self.assertEqual((project / "执行授权" / "共享预算.json").read_bytes(), original_shared)

            # 3. Non-empty 请求领取.sqlite alone also blocks --force
            (first_slot / "启动.json").unlink()
            first_slot.rmdir()
            claim_db = project / "执行记录" / "请求领取.sqlite"
            conn = sqlite3.connect(claim_db)
            conn.execute("CREATE TABLE log (id INTEGER)")
            conn.commit()
            conn.close()
            with self.assertRaisesRegex(ValueError, rf"请求领取\.sqlite.*{cmd_pat} new"):
                cli.run_authorize(_auth_args(fee="5.00", force=True), project)
            self.assertEqual((project / "执行授权" / "共享预算.json").read_bytes(), original_shared)


class TestP1_7bStatusBudgetExhaustionGuidance(unittest.TestCase):
    def _setup_project_with_budget(
        self,
        tmp_path: Path,
        name: str,
        *,
        requests_cap: int,
        repairs_cap: int,
        fee: str,
        max_output: int = 131072,
        output_total: int | None = None,
    ) -> tuple[Path, dict, dict]:
        project = tmp_path / name
        project.mkdir()
        now = datetime.now(timezone.utc)
        deadline = (now + timedelta(hours=2)).isoformat()
        limits = {
            "状态": "已批准",
            "项目": name,
            "模型": settings.MODEL,
            "编号": f"budget-{name}",
            "开始UTC": (now - timedelta(minutes=10)).isoformat(),
            "截止UTC": deadline,
            "请求次数": requests_cap,
            "纠错轮数": repairs_cap,
            "纠错请求次数": repairs_cap,
            "输入token": requests_cap * 600000,
            "输出token": output_total if output_total is not None else requests_cap * max_output,
            "单次输入": 600000,
            "单次输出": max_output,
            "请求超时秒": 600,
            "费用USD": fee,
            "输入单价USD每百万": "0.30",
            "输出单价USD每百万": "1.20",
        }
        first_auth = {
            "动作": http_mod.ACTION,
            "状态": "已批准",
            "项目": name,
            "输入记录": "1" * 64,
            "请求SHA256": "2" * 64,
            "模型": settings.MODEL,
            "分配请求数": 1,
            "共享预算编号": limits["编号"],
            "用户批准记录": "单测",
            "截止UTC": deadline,
            "输入上限": 20000,
            "输出上限": max_output,
            "输入单价USD每百万": "0.30",
            "输出单价USD每百万": "1.20",
            "分配金额USD": fee,
            "请求超时秒": 600,
        }
        _write_json(project / "执行授权" / "共享预算.json", limits)
        _write_json(project / "执行授权" / "首次设计.json", first_auth)
        return project, limits, first_auth

    def _seed_confirmed_design(self, project: Path, design_id: str):
        review_dir = project / "设计审阅"
        (review_dir / f"方案-{design_id}").mkdir(parents=True)
        (review_dir / f"确认-{design_id}").mkdir(parents=True)
        conn = sqlite3.connect(review_dir / "版本状态.sqlite3")
        conn.execute("CREATE TABLE current_version (singleton INTEGER PRIMARY KEY CHECK(singleton = 1), digest TEXT NOT NULL)")
        conn.execute("INSERT INTO current_version VALUES (1, ?)", (design_id,))
        conn.commit()
        conn.close()

    def test_status_blocks_generate_when_requests_exhausted_but_allows_when_only_repairs_zero(self):
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # Case A: requests=1, spent=1 -> confirmed design must NOT recommend v13 generate
            proj1, limits1, auth1 = self._setup_project_with_budget(
                tmp_path, "请求耗尽", requests_cap=1, repairs_cap=0, fee="1.00"
            )
            _record_completed_slot(
                proj1, http_mod.ACTION, action=http_mod.ACTION,
                record_id="1" * 64, req_sha="2" * 64, first_sha="2" * 64,
                limits=limits1, first_auth=auth1,
            )
            self._seed_confirmed_design(proj1, "d" * 64)
            out1 = StringIO()
            with redirect_stdout(out1):
                self.assertEqual(cli.run_status(proj1), 0)
            txt1 = out1.getvalue()
            cmd = cli.cli_cmd()
            self.assertIn("本项目已达 API 请求/纠错/预算上限", txt1)
            self.assertIn("API 请求次数已用尽", txt1)
            self.assertIn("请新建项目", txt1)
            self.assertNotIn(f'{cmd} generate "请求耗尽"', txt1)

            # Case B: requests=4 (spent=2), repairs=1 (spent=1) -> generate is NOT a repair, so still recommended!
            proj2, limits2, auth2 = self._setup_project_with_budget(
                tmp_path, "仅纠错耗尽可生成", requests_cap=4, repairs_cap=1, fee="1.00"
            )
            _record_completed_slot(
                proj2, http_mod.ACTION, action=http_mod.ACTION,
                record_id="1" * 64, req_sha="2" * 64, first_sha="2" * 64,
                limits=limits2, first_auth=auth2,
            )
            _record_completed_slot(
                proj2, "后续-01", action="整车设计纠错",
                record_id="1" * 64, req_sha="3" * 64, first_sha="2" * 64,
                limits=limits2, first_auth=auth2,
            )
            self._seed_confirmed_design(proj2, "e" * 64)
            out2 = StringIO()
            with redirect_stdout(out2):
                self.assertEqual(cli.run_status(proj2), 0)
            self.assertIn(f'推荐下一步：{cmd} generate "仅纠错耗尽可生成"', out2.getvalue())

    def test_status_blocks_correct_source_when_repairs_or_output_tokens_exhausted(self):
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            proj, limits, auth = self._setup_project_with_budget(
                tmp_path, "编译纠错耗尽", requests_cap=8, repairs_cap=1, fee="2.00"
            )
            _record_completed_slot(
                proj, http_mod.ACTION, action=http_mod.ACTION,
                record_id="1" * 64, req_sha="2" * 64, first_sha="2" * 64,
                limits=limits, first_auth=auth,
            )
            _record_completed_slot(
                proj, "后续-01", action="Modelica源码纠错",
                record_id="1" * 64, req_sha="3" * 64, first_sha="2" * 64,
                limits=limits, first_auth=auth,
            )
            m_bytes = req_mod.json_bytes({"model_name": "DemoCar"})
            m_sha = sha256(m_bytes).hexdigest()
            src_dir = proj / "双源码" / f"生成-{m_sha}"
            src_dir.mkdir(parents=True)
            (src_dir / "manifest.json").write_bytes(m_bytes)
            (src_dir / "model.sysml").write_text("package P {}", encoding="utf-8")
            (src_dir / "model.mo").write_text("model DemoCar end DemoCar;", encoding="utf-8")

            # Before compile FAIL, next step is local parse -> MUST NOT be blocked even if repairs==0
            cmd = cli.cli_cmd()
            out_local = StringIO()
            with redirect_stdout(out_local):
                self.assertEqual(cli.run_status(proj), 0)
            self.assertIn(f'推荐下一步：{cmd} parse "编译纠错耗尽"', out_local.getvalue())

            # After compile FAIL -> next step would be v13 correct-source -> blocked by repairs==0, shows read-only check-sources
            db = proj / "执行记录" / "工具账本.sqlite"
            conn = sqlite3.connect(db)
            conn.execute(
                "CREATE TABLE attempts (operation TEXT, number INTEGER, source_sha256 TEXT, "
                "authority_sha256 TEXT, dependency INTEGER, started_utc TEXT, result TEXT)"
            )
            conn.execute(
                "INSERT INTO attempts VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("parse", 1, "s" * 64, "a" * 64, None, "2026-12-04T00:00:00+00:00",
                 json.dumps({"status": "PASS", "manifest_sha256": m_sha})),
            )
            conn.execute(
                "INSERT INTO attempts VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("compile", 1, "s" * 64, "a" * 64, 1, "2026-12-04T00:01:00+00:00",
                 json.dumps({"status": "FAIL", "manifest_sha256": m_sha, "reason": "编译失败"})),
            )
            conn.commit()
            conn.close()

            out_fail = StringIO()
            with redirect_stdout(out_fail):
                self.assertEqual(cli.run_status(proj), 0)
            txt = out_fail.getvalue()
            self.assertIn("本项目已达 API 请求/纠错/预算上限", txt)
            self.assertIn("纠错次数已用尽", txt)
            self.assertIn(f'{cmd} check-sources "编译纠错耗尽"', txt)
            self.assertNotIn(f'{cmd} correct-source "编译纠错耗尽"', txt)

            # Output tokens below MIN_OUTPUT_TOKENS also blocks correct-source even with repairs remaining
            limits["纠错轮数"] = 5
            limits["纠错请求次数"] = 5
            limits["输出token"] = 10000  # spent=2000 -> rem=8000 < 32768
            _write_json(proj / "执行授权" / "共享预算.json", limits)
            out_tok = StringIO()
            with redirect_stdout(out_tok):
                self.assertEqual(cli.run_status(proj), 0)
            txt_tok = out_tok.getvalue()
            self.assertIn("剩余输出 token 不足安全底线", txt_tok)
            self.assertNotIn(f'{cmd} correct-source "编译纠错耗尽"', txt_tok)

    def test_status_blocks_correct_design_when_fee_below_floor_and_keeps_inspect_design(self):
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # fee = $0.10, spent = 10000 in + 75000 out = $0.003 + $0.090 = $0.093 -> rem = $0.007 < floor ~$0.0395
            proj, limits, auth = self._setup_project_with_budget(
                tmp_path, "费用不足待澄清", requests_cap=8, repairs_cap=3, fee="0.10"
            )
            rec_id = "1" * 64
            req_bytes = b'{"model":"deepseek-flash","messages":[]}'
            req_sha = sha256(req_bytes).hexdigest()
            prev_dir = proj / "读表记录" / rec_id / f"预览-{req_sha}"
            prev_dir.mkdir(parents=True)
            (prev_dir / req_mod.REQUEST_FILE).write_bytes(req_bytes)
            chk_dir = prev_dir / ("核查-" + "f" * 16)
            chk_dir.mkdir()
            _write_json(chk_dir / "读回结果.json", {
                "输入记录": rec_id,
                "请求SHA256": req_sha,
                "来源": "DeepSeek 实际调用",
                "状态": "设计待澄清",
                "缺项": ["缺少电池质量"],
            })
            _record_completed_slot(
                proj, http_mod.ACTION, action=http_mod.ACTION,
                record_id=rec_id, req_sha=req_sha, first_sha=req_sha,
                limits=limits, first_auth=auth,
                prompt_tokens=10000, completion_tokens=75000,
            )

            out = StringIO()
            with redirect_stdout(out):
                self.assertEqual(cli.run_status(proj), 0)
            txt = out.getvalue()
            cmd = cli.cli_cmd()
            self.assertIn("本项目已达 API 请求/纠错/预算上限", txt)
            self.assertIn("剩余保守费用不足安全底线", txt)
            self.assertIn(f'{cmd} inspect-design "费用不足待澄清" --summary', txt)
            self.assertNotIn(f'{cmd} correct-design "费用不足待澄清"', txt)


if __name__ == "__main__":
    unittest.main()
