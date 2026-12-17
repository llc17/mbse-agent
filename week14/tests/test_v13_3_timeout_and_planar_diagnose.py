"""V13.3 离线单元测试：仿真超时首因透传（readback/judge）与 V13Planar 只读定量诊断。"""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import csv
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from week14 import design_tool_server as server
from week14 import design_tools as tools
from week14 import design_trajectory as trajectory
from week14 import planar_diagnostics as pdiag
from week14 import v13_project_cli as cli


PLANAR_PARAMS = {
    "bodyMass": 85.0,
    "radiusMain": 0.1195,
    "radiusNose": 0.07,
    "axleXNose": 0.54,
    "axleZNose": 0.0705,
    "axleXFront": 0.22,
    "axleXRear": -0.23,
    "wheelInertiaNose": 0.0049,
    "wheelInertiaMain": 0.0357,
    "lockedPitchInertia": 6.4,
    "torqueLimitMain": 40.0,
    "torqueLimitNose": 10.0,
    "speedTarget": 0.4,
    "speedScale": 0.1,
    "contactK": 1_000_000.0,
    "contactC": 1000.0,
    "frictionMu": 0.9,
    "slipScale": 0.01,
    "stepCount": 3,
    "stepRise": 0.08,
    "stepRun": 0.28,
    "lastRise19": 0.08,
    "lastRise20": 0.08,
    "gap19": 0.28,
    "gap20": 0.28,
    "firstRiserX": 2.0,
    "lastRiserX": 2.56,
    "downEntryX": 5.0,
    "upExitX": 3.1,
    "downExitX": 6.5,
    "gravity": 9.81,
}

PLANAR_OUTPUTS = [
    "xBody", "zBody", "pitch",
    "xNose", "zNose", "xFront", "zFront", "xRear", "zRear",
    "noseFrontHeight", "normalFront", "normalRear",
    "topSupportFront", "topSupportRear", "supportStepFront", "supportStepRear",
    "maxPenetrationRatio", "maxCenterIntrusion", "energyResidualRatio",
    "torqueNose", "torqueFront", "torqueRear",
    "contactXFront", "contactXRear", "contactZFront", "contactZRear",
    "contactUpFront", "contactUpRear",
    "penetrationNose", "penetrationFront", "penetrationRear",
    "centerIntrusionNose", "centerIntrusionFront", "centerIntrusionRear",
    "mechanicalEnergy", "driveWork", "dissipatedEnergy",
]


def _save_json(path: Path, payload: dict) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    path.write_bytes(raw)
    return sha256(raw).hexdigest()


def _base_row(t: float, x: float, z: float = 0.12, pitch: float = 0.0) -> dict[str, float]:
    row = {col: 0.0 for col in PLANAR_OUTPUTS}
    row.update(
        time=t,
        xBody=x,
        zBody=z,
        pitch=pitch,
        xNose=x + 0.54,
        zNose=z + 0.0705,
        xFront=x + 0.22,
        zFront=z,
        xRear=x - 0.23,
        zRear=z,
        noseFrontHeight=0.0705,
        normalFront=416.9,
        normalRear=416.9,
        torqueFront=10.0,
        torqueRear=10.0,
        torqueNose=0.0,
    )
    return row


def _write_csv(path: Path, rows: list[dict[str, float]], *, truncated_tail: str | None = None) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = ["time", *PLANAR_OUTPUTS]
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
        if truncated_tail is not None:
            handle.write(truncated_tail)
    return tools.digest_file(path)


def _dir_snapshot(root: Path) -> dict[str, tuple[int, str]]:
    snap: dict[str, tuple[int, str]] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            snap[str(p.relative_to(root))] = (p.stat().st_size, sha256(p.read_bytes()).hexdigest())
    return snap


def _build_chattering_stall_rows(t_end: float = 25.0, dt: float = 0.05) -> list[dict[str, float]]:
    rows: list[dict[str, float]] = []
    n = int(round(t_end / dt)) + 1
    for i in range(n):
        t = round(i * dt, 6)
        if t <= 5.0:
            frac = t / 5.0
            x = 2.10 * frac
            z = 0.12 + 0.08 * frac
            pitch = 0.35 * frac
            r = _base_row(t, x, z, pitch)
            r["supportStepFront"] = 2.0 if t >= 4.0 else (1.0 if t >= 2.5 else 0.0)
            r["supportStepRear"] = 1.0 if t >= 4.5 else 0.0
            r["normalFront"] = 500.0
            r["normalRear"] = 450.0
            r["torqueFront"] = 25.0
            r["torqueRear"] = 25.0
            r["maxPenetrationRatio"] = 0.02
            r["energyResidualRatio"] = 0.0002
            rows.append(r)
        else:
            # 高刚度欠阻尼停滞期高频离地弹跳 + 冲击峰值 + 离地空转掉零
            osc = 0.004 * (1 if (i % 2 == 0) else -1)
            r = _base_row(t, 2.102 + osc, 0.20, 0.36)
            r["supportStepFront"] = 2.0 if (i % 2 == 0) else 0.0
            r["supportStepRear"] = 1.0 if (i % 3 != 0) else 0.0
            if i % 2 == 0:
                # 落地冲击 + 扭矩饱和
                r["normalFront"] = 3080.0 if (i % 20 == 0) else 1150.0
                r["torqueFront"] = 40.0
            else:
                # 离地法向归零 + 轻惯量空转扭矩掉零
                r["normalFront"] = 0.0
                r["torqueFront"] = 0.0
            if i % 3 == 0:
                r["normalRear"] = 0.0
                r["torqueRear"] = 0.0
            else:
                r["normalRear"] = 2600.0 if (i % 21 == 0) else 850.0
                r["torqueRear"] = 40.0
            r["torqueNose"] = 0.0
            r["maxPenetrationRatio"] = 0.025
            r["energyResidualRatio"] = 0.00025
            rows.append(r)
    return rows


def _build_healthy_complete_rows(stop_time_s: float = 30.0) -> list[dict[str, float]]:
    rows: list[dict[str, float]] = []
    # 平滑无弹跳完成上行 3 级 + 顶部平台 + 下行并越过 downExitX=6.5
    steps = int(stop_time_s)
    for t in range(steps + 1):
        frac = t / float(steps)
        x = 7.5 * frac
        if x < 2.0:
            z = 0.12
            sf, sr = 0.0, 0.0
        elif x < 2.84:
            z = 0.12 + 0.24 * ((x - 2.0) / 0.84)
            sf = min(3.0, max(1.0, float(int((x - 2.0) / 0.28) + 1)))
            sr = max(0.0, sf - 1.0)
        elif x < 5.0:
            z = 0.36
            sf, sr = 3.0, 3.0
        elif x < 5.84:
            z = 0.36 - 0.24 * ((x - 5.0) / 0.84)
            sf, sr = 0.0, 0.0
        else:
            z = 0.12
            sf, sr = 0.0, 0.0
        r = _base_row(float(t), x, z, 0.08 if 2.0 <= x < 2.84 else 0.0)
        r["supportStepFront"] = sf
        r["supportStepRear"] = sr
        r["normalFront"] = 430.0
        r["normalRear"] = 410.0
        r["torqueFront"] = 18.0
        r["torqueRear"] = 16.0
        r["maxPenetrationRatio"] = 0.06
        r["energyResidualRatio"] = 0.0003
        r["mechanicalEnergy"] = 100.0 + 2.0 * t
        r["driveWork"] = 3.0 * t
        r["dissipatedEnergy"] = 1.0 * t
        rows.append(r)
    return rows


class TimeoutPassthroughTests(unittest.TestCase):
    """任务 1：验证 TimeoutExpired 强杀时 readback / judge 首因透传与非超时兼容。"""

    def setUp(self):
        tmp = TemporaryDirectory(dir=tools.ROOT)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        root_patch = patch.object(tools, "ROOT", self.root)
        root_patch.start()
        self.addCleanup(root_patch.stop)

    def _setup_bound_planar_project(
        self,
        name: str,
        rows: list[dict[str, float]],
        *,
        truncated_tail: str | None,
        sim_status: str,
        process_info: dict,
        stop_time_s: float = 300.0,
        interval_s: float = 0.05,
        params_override: dict | None = None,
        mapping_schema: str = "confirmed_planar_v1",
    ) -> dict:
        project = self.root / "projects" / name
        sources = project / "双源码" / "装配-test"
        sources.mkdir(parents=True)
        design_id = "a" * 64
        params = dict(PLANAR_PARAMS)
        if params_override:
            params.update(params_override)
        mo_lines = ["model V13AssembledVehicle"]
        for k, v in params.items():
            typ = "Integer" if k == "stepCount" else "Real"
            lit = str(int(v)) if typ == "Integer" else repr(float(v))
            mo_lines.append(f"  parameter {typ} {k} = {lit};")
        mo_lines.append("end V13AssembledVehicle;")
        mo_bytes = ("\n".join(mo_lines) + "\n").encode("utf-8")
        sysml_bytes = b"package SystemPkg { part def System {} part system : System; }\n"
        (sources / "model.mo").write_bytes(mo_bytes)
        (sources / "产品装配原文.mo").write_bytes(mo_bytes)
        (sources / "model.sysml").write_bytes(sysml_bytes)
        if mapping_schema == "confirmed_planar_v1":
            (sources / "V13Planar.mo").write_text("package V13Planar end V13Planar;\n", encoding="utf-8")

        manifest = {
            "design_sha256": design_id,
            "mapping_schema": mapping_schema,
            "parameters": params,
            "outputs": list(PLANAR_OUTPUTS),
            "optional_outputs": [],
            "stop_time_s": stop_time_s,
            "output_interval_s": interval_s,
            "max_step_s": 0.002,
            "tolerance": 1e-5,
            "intervals": int(round(stop_time_s / interval_s)),
            "model_name": "V13AssembledVehicle",
            "modelica_sha256": sha256(mo_bytes).hexdigest(),
            "sysml_sha256": sha256(sysml_bytes).hexdigest(),
        }
        if mapping_schema == "confirmed_planar_v1":
            manifest["terrain_mapping"] = {"operation": "V13Planar.mirrorFaces/mirrorLevels", "status": "PASS"}
        manifest_sha = _save_json(sources / "manifest.json", manifest)
        mapping_sha = _save_json(
            project / "生成条件" / design_id / "映射要求.json",
            {
                "design_sha256": design_id,
                "mapping_schema": mapping_schema,
                "parameters": params,
                "outputs": list(PLANAR_OUTPUTS),
                "stop_time_s": stop_time_s,
                "output_interval_s": interval_s,
                "max_step_s": 0.002,
                "tolerance": 1e-5,
                "intervals": int(round(stop_time_s / interval_s)),
            },
        )
        source_key = sha256((manifest_sha + mapping_sha).encode("ascii")).hexdigest()
        _save_json(
            project / "设计审阅" / f"确认-{design_id}" / "确认回执.json",
            {
                "设计SHA256": design_id,
                "项目": project.name,
                "输入记录": "b" * 64,
                "请求SHA256": "c" * 64,
                "原始回复SHA256": "d" * 64,
            },
        )

        build_root = tools.build_root(project)
        compile_dir = build_root / f"compile-01-{source_key[:16]}"
        sim_dir = build_root / f"simulate-01-{source_key[:16]}"
        parse_dir = build_root / f"parse-01-{source_key[:16]}"
        csv_path = compile_dir / "run-01_res.csv"
        csv_sha = _write_csv(csv_path, rows, truncated_tail=truncated_tail)

        for op, dep, d in (("parse", None, parse_dir), ("compile", 1, compile_dir), ("simulate", 1, sim_dir)):
            with tools.ledger(project, create=True) as conn:
                tools.claim(conn, op, 1, source_key, dict.fromkeys(tools.OPERATIONS.values(), 2), "e" * 64, dep)
            rec = {
                "operation": op,
                "status": "PASS" if op != "simulate" else sim_status,
                "attempt": 1,
                "dependency_attempt": dep,
                "evidence_dir": str(d),
                "source_binding_sha256": source_key,
                "authority_sha256": "e" * 64,
                "transport": "MCP_STDIO",
                "design_sha256": design_id,
                "manifest_sha256": manifest_sha,
                "mapping_sha256": mapping_sha,
            }
            if op == "compile":
                rec.update(
                    compiled_parameter_readback={"status": "PASS"},
                    compiled_settings_readback={"status": "PASS"},
                )
            if op == "simulate":
                flag = "-maxStepSize=0.002"
                proc = {"launched": True, "pid": 2104, "command": ["model.exe", "-s=dassl", flag], **process_info}
                rec.update(
                    csv_path=str(csv_path),
                    csv_sha256=csv_sha,
                    solver="dassl",
                    runtime_settings_pid=2104,
                    max_step_runtime_argument=flag,
                    process=proc,
                )
            _save_json(d / "tool-result.json", rec)
            tools.finish(project, op, 1, rec)

        return {
            "project": project,
            "sources": sources,
            "sim_dir": sim_dir,
            "csv_path": csv_path,
            "csv_sha": csv_sha,
            "manifest": manifest,
            "source_key": source_key,
        }

    def test_timeout_truncated_csv_readback_and_judge_brief_lead_with_root_cause(self):
        rows = _build_chattering_stall_rows(t_end=25.0, dt=0.05)  # 501 valid rows -> truncated line is 503
        truncated_line = len(rows) + 2
        ctx = self._setup_bound_planar_project(
            "超时截断用例",
            rows,
            truncated_tail="25.05,0,0,0,0",
            sim_status="FAIL",
            process_info={
                "status": "FAIL",
                "timed_out": True,
                "error": "TimeoutExpired",
                "timeout_s": 900,
                "duration_s": 900.75,
                "returncode": 1,
            },
        )

        # 1. readback 透传超时首因与结构化超时字段
        rb = server.read_result(ctx["project"], ctx["source_key"], ctx["manifest"], 1)
        self.assertEqual(rb["status"], "FAIL")
        self.assertTrue(rb["simulation_timed_out"])
        self.assertEqual(rb["simulation_timeout_s"], 900)
        self.assertAlmostEqual(rb["simulation_duration_s"], 900.75)
        self.assertEqual(rb["simulation_error"], "TimeoutExpired")
        self.assertTrue(rb["reason"].startswith("仿真运行超时（900 s）被强制终止"), rb["reason"])
        self.assertIn(f"第 {truncated_line} 行", rb["reason"])
        self.assertIn("列数与表头不同", rb["reason"])

        saved_rb = json.loads(Path(rb["evidence_path"]).read_bytes())
        self.assertEqual(saved_rb["reason"], rb["reason"])
        self.assertTrue(saved_rb["simulation_timed_out"])

        # 2. judge & judge --brief 将明确超时根因排在第一条，不出现孤立 CSV 行列数报错
        buf_brief = StringIO()
        ns_brief = argparse.Namespace(
            command="judge",
            sources=ctx["sources"],
            attempt=1,
            readback=None,
            brief=True,
            as_json=False,
        )
        with redirect_stdout(buf_brief):
            rc = trajectory.run_trajectory_command(ns_brief, ctx["project"])
        self.assertEqual(rc, 1)
        brief_text = buf_brief.getvalue()
        self.assertIn("【读回与前置检查问题】", brief_text)
        issue_lines = [line.strip() for line in brief_text.splitlines() if line.strip().startswith("! ")]
        self.assertTrue(issue_lines, brief_text)
        self.assertTrue(
            issue_lines[0].startswith("! 仿真运行超时（900 s）被强制终止"),
            issue_lines,
        )
        self.assertIn("轨迹未覆盖完整观察窗", issue_lines[0])
        self.assertIn(f"第 {truncated_line} 行写入截断（列数与表头不同）", issue_lines[0])
        self.assertFalse(any(line == f"! CSV 第 {truncated_line} 行列数与表头不同。" for line in issue_lines))

        # 3. 兼容旧读回 JSON（无 simulation_timed_out 字段、仅写裸 CSV 报错）也能由 simulation.process 识别超时首因
        legacy_rb_path = ctx["sim_dir"] / "readback-legacy0001.json"
        _save_json(
            legacy_rb_path,
            {
                "status": "FAIL",
                "reason": f"CSV 第 {truncated_line} 行列数与表头不同。",
                "csv_path": str(ctx["csv_path"]),
                "operation": "readback",
                "simulation_attempt": 1,
                "simulation_status": "FAIL",
                "source_binding_sha256": ctx["source_key"],
                "finished_utc": "2026-12-13T00:00:00+00:00",
                "evidence_path": str(legacy_rb_path),
                "transport": "MCP_STDIO",
            },
        )
        buf_legacy = StringIO()
        ns_legacy = argparse.Namespace(
            command="judge",
            sources=ctx["sources"],
            attempt=1,
            readback=legacy_rb_path,
            brief=False,
            as_json=True,
        )
        with redirect_stdout(buf_legacy):
            rc_legacy = trajectory.run_trajectory_command(ns_legacy, ctx["project"])
        self.assertEqual(rc_legacy, 1)
        legacy_out = json.loads(buf_legacy.getvalue())
        self.assertTrue(
            legacy_out["readback_problems"][0].startswith("仿真运行超时（900 s）被强制终止"),
            legacy_out["readback_problems"],
        )
        self.assertIn(f"第 {truncated_line} 行写入截断（列数与表头不同）", legacy_out["readback_problems"][0])

    def test_timeout_without_row_truncation_and_zero_row_csv(self):
        # 完整行但提前超时终止（无尾部残缺行）
        rows = _build_chattering_stall_rows(t_end=10.0, dt=0.5)
        ctx = self._setup_bound_planar_project(
            "超时完整行用例",
            rows,
            truncated_tail=None,
            sim_status="FAIL",
            process_info={"status": "FAIL", "timed_out": True, "error": "TimeoutExpired", "timeout_s": 600, "duration_s": 600.2},
            stop_time_s=300.0,
            interval_s=0.5,
        )
        rb = server.read_result(ctx["project"], ctx["source_key"], ctx["manifest"], 1)
        self.assertEqual(rb["status"], "FAIL")
        self.assertTrue(rb["simulation_timed_out"])
        self.assertTrue(rb["reason"].startswith("仿真运行超时（600 s）被强制终止"), rb["reason"])
        self.assertIn("10 s / 300 s", rb["reason"])

        buf = StringIO()
        with redirect_stdout(buf):
            rc = trajectory.run_trajectory_command(
                argparse.Namespace(command="judge", sources=ctx["sources"], attempt=1, readback=None, brief=False, as_json=True),
                ctx["project"],
            )
        self.assertEqual(rc, 1)
        out = json.loads(buf.getvalue())
        self.assertTrue(out["readback_problems"][0].startswith("仿真运行超时（600 s）被强制终止"), out["readback_problems"])
        self.assertIn("10 s / 300 s", out["readback_problems"][0])

        # 首数据行就被截断（0 有效行）
        ctx_zero = self._setup_bound_planar_project(
            "超时零行用例",
            [],
            truncated_tail="0.0,1.0,2.0",
            sim_status="FAIL",
            process_info={"status": "FAIL", "timed_out": True, "error": "TimeoutExpired", "timeout_s": 300},
            stop_time_s=300.0,
            interval_s=0.5,
        )
        rb_zero = server.read_result(ctx_zero["project"], ctx_zero["source_key"], ctx_zero["manifest"], 1)
        self.assertTrue(rb_zero["reason"].startswith("仿真运行超时（300 s）被强制终止"), rb_zero["reason"])
        self.assertIn("第 2 行", rb_zero["reason"])
        buf_zero = StringIO()
        with redirect_stdout(buf_zero):
            rc_zero = trajectory.run_trajectory_command(
                argparse.Namespace(command="judge", sources=ctx_zero["sources"], attempt=1, readback=None, brief=False, as_json=True),
                ctx_zero["project"],
            )
        self.assertEqual(rc_zero, 1)
        out_zero = json.loads(buf_zero.getvalue())
        self.assertTrue(out_zero["readback_problems"][0].startswith("仿真运行超时（300 s）被强制终止"), out_zero["readback_problems"])
        self.assertIn("第 2 行", out_zero["readback_problems"][0])

    def test_non_timeout_csv_corruption_preserves_original_errors(self):
        rows = _build_healthy_complete_rows(stop_time_s=10.0)
        bad_line = len(rows) + 2
        ctx = self._setup_bound_planar_project(
            "非超时损坏用例",
            rows,
            truncated_tail="11.0,bad,short",
            sim_status="FAIL",
            process_info={"status": "FAIL", "timed_out": False, "returncode": 2, "duration_s": 3.4},
            stop_time_s=10.0,
            interval_s=1.0,
        )
        rb = server.read_result(ctx["project"], ctx["source_key"], ctx["manifest"], 1)
        self.assertEqual(rb["status"], "FAIL")
        self.assertFalse(rb["simulation_timed_out"])
        self.assertEqual(rb["reason"], f"CSV 第 {bad_line} 行列数与表头不同。")
        self.assertNotIn("超时", rb["reason"])

        buf = StringIO()
        with redirect_stdout(buf):
            rc = trajectory.run_trajectory_command(
                argparse.Namespace(command="judge", sources=ctx["sources"], attempt=1, readback=None, brief=False, as_json=True),
                ctx["project"],
            )
        self.assertEqual(rc, 1)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["readback_problems"][0], "仿真进程未取得正常终态。")
        self.assertIn(f"CSV 第 {bad_line} 行列数与表头不同。", out["readback_problems"])
        self.assertTrue(any(f"CSV 从第 {bad_line} 行起无法判读" in p for p in out["readback_problems"]))
        self.assertFalse(any("超时" in p for p in out["readback_problems"]))


class PlanarDiagnosticsTests(unittest.TestCase):
    """任务 2：验证 planar_diagnostics 定量引擎与 run_diagnose 平面分派及只读零写入。"""

    def setUp(self):
        tmp = TemporaryDirectory(dir=tools.ROOT)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        root_patch = patch.object(tools, "ROOT", self.root)
        root_patch.start()
        self.addCleanup(root_patch.stop)

    def _make_standalone_sim_fixture(
        self,
        name: str,
        rows: list[dict[str, float]],
        *,
        params: dict,
        sim_status: str,
        process: dict,
        truncated_tail: str | None = None,
        stop_time_s: float = 300.0,
        omit_manifest_params: bool = False,
    ) -> tuple[Path, Path, Path]:
        project = self.root / "projects" / name
        sources = project / "双源码" / "装配-planar"
        sim_dir = self.root / "results" / name / "simulate-01"
        sources.mkdir(parents=True)
        sim_dir.mkdir(parents=True)

        mo_lines = ["model V13AssembledVehicle"]
        for k, v in params.items():
            typ = "Integer" if k == "stepCount" else "Real"
            lit = str(int(v)) if typ == "Integer" else repr(float(v))
            mo_lines.append(f"  parameter {typ} {k} = {lit};")
        mo_lines.append(f"  annotation(experiment(StopTime={stop_time_s}));")
        mo_lines.append("end V13AssembledVehicle;")
        mo_text = "\n".join(mo_lines) + "\n"
        (sources / "产品装配原文.mo").write_text(mo_text, encoding="utf-8")
        (sources / "model.mo").write_text(mo_text, encoding="utf-8")

        manifest = {
            "mapping_schema": "confirmed_planar_v1",
            "model_name": "V13AssembledVehicle",
            "stop_time_s": stop_time_s,
            "parameters": {} if omit_manifest_params else dict(params),
        }
        if omit_manifest_params:
            manifest.pop("stop_time_s")
        _save_json(sources / "manifest.json", manifest)

        csv_path = sim_dir / "run-01_res.csv"
        csv_sha = _write_csv(csv_path, rows, truncated_tail=truncated_tail)
        _save_json(
            sim_dir / "tool-result.json",
            {
                "status": sim_status,
                "process": process,
                "csv_path": str(csv_path),
                "csv_sha256": csv_sha,
            },
        )
        return project, sources, sim_dir

    def test_diagnose_detects_stiff_contact_chatter_timeout_and_generates_feedback_cmd(self):
        rows = _build_chattering_stall_rows(t_end=25.0, dt=0.05)
        expected_trunc = len(rows) + 2
        project, sources, sim_dir = self._make_standalone_sim_fixture(
            "刚度弹跳超时",
            rows,
            params=PLANAR_PARAMS,
            sim_status="FAIL",
            process={"status": "FAIL", "timed_out": True, "error": "TimeoutExpired", "timeout_s": 900, "duration_s": 900.75},
            truncated_tail="25.05,0,0",
            stop_time_s=300.0,
        )

        before = _dir_snapshot(self.root)
        report = pdiag.diagnose_planar_simulation(project, sources, sim_dir)
        after = _dir_snapshot(self.root)
        self.assertEqual(before, after, "diagnose_planar_simulation 必须纯只读零写入")

        self.assertEqual(report["diagnosis"]["root_cause_code"], "STIFF_CONTACT_CHATTER_TIMEOUT")
        sp = report["solver_progress"]
        self.assertTrue(sp["timed_out"])
        self.assertEqual(sp["truncated_at_line"], expected_trunc)
        self.assertEqual(sp["valid_rows"], len(rows))
        self.assertAlmostEqual(sp["sim_time_reached_s"], 25.0, places=3)

        cs = report["climbing_and_stall"]
        self.assertTrue(cs["stall_detected"])
        self.assertGreaterEqual(cs["stall_duration_s"], 19.0)
        self.assertEqual(cs["max_support_step_front"], 2)
        self.assertEqual(cs["max_support_step_rear"], 1)

        cc = report["contact_and_chatter"]
        self.assertAlmostEqual(cc["m_eff_kg"], 42.5, places=3)
        self.assertAlmostEqual(cc["static_penetration_mm"], 0.417, places=2)
        self.assertAlmostEqual(cc["damping_ratio_zeta"], 0.0767, places=3)
        self.assertTrue(cc["stiffness_too_high"])
        self.assertTrue(cc["underdamped"])
        self.assertTrue(cc["chattering_detected"])
        self.assertTrue(cc["airborne_freespin_detected"])
        self.assertGreater(cc["max_peak_normal_weight_multiple"], 3.0)
        self.assertGreater(cc["normal_forces"]["Front"]["airborne_liftoff_count"], 50)

        cmd = report["diagnosis"]["recommended_command"]
        self.assertIsNotNone(cmd)
        self.assertIn('.\\v13.ps1 correct-design "刚度弹跳超时"', cmd)
        self.assertIn("--feedback", cmd)
        self.assertIn("--live", cmd)
        self.assertIn("3e4", cmd)
        self.assertIn("review", report["diagnosis"]["governance_note"])
        self.assertIn("confirm", report["diagnosis"]["governance_note"])

        brief = pdiag.format_planar_diagnosis_brief(report)
        self.assertIn("STIFF_CONTACT_CHATTER_TIMEOUT", brief)
        self.assertIn("第 503 行截断", brief)
        self.assertIn("correct-design", brief)
        self.assertIn("ζ=0.0767", brief)

    def test_diagnose_mo_fallback_and_non_timeout_chatter_and_stall_and_timeout_only(self):
        # 1. .mo 兜底提取参数 + 非超时高刚度弹跳 -> STIFF_CONTACT_CHATTER
        rows_chatter = _build_chattering_stall_rows(t_end=25.0, dt=0.05)
        proj1, src1, sim1 = self._make_standalone_sim_fixture(
            "非超时弹跳",
            rows_chatter,
            params=PLANAR_PARAMS,
            sim_status="PASS",
            process={"status": "PASS", "timed_out": False, "duration_s": 12.0, "returncode": 0},
            stop_time_s=25.0,
            omit_manifest_params=True,
        )
        rep1 = pdiag.diagnose_planar_simulation(proj1, src1, sim1)
        self.assertEqual(rep1["diagnosis"]["root_cause_code"], "STIFF_CONTACT_CHATTER")
        self.assertEqual(rep1["model_parameters"]["sources"]["contactK"], "产品装配原文.mo")
        self.assertAlmostEqual(rep1["solver_progress"]["stop_time_s"], 25.0)

        # 2. 柔性接触非弹跳超时 -> SIMULATION_TIMEOUT
        soft_params = {**PLANAR_PARAMS, "contactK": 50_000.0, "contactC": 1500.0}
        smooth_rows = [_base_row(t * 0.5, min(2.05, 0.2 * t), 0.14, 0.1) for t in range(41)]
        proj2, src2, sim2 = self._make_standalone_sim_fixture(
            "纯超时用例",
            smooth_rows,
            params=soft_params,
            sim_status="FAIL",
            process={"status": "FAIL", "timed_out": True, "error": "TimeoutExpired", "timeout_s": 900, "duration_s": 900.1},
            stop_time_s=300.0,
        )
        rep2 = pdiag.diagnose_planar_simulation(proj2, src2, sim2)
        self.assertEqual(rep2["diagnosis"]["root_cause_code"], "SIMULATION_TIMEOUT")
        self.assertFalse(rep2["contact_and_chatter"]["chattering_detected"])

        # 3. 柔性接触正常结束但扭矩饱和停滞 -> STAIR_CLIMB_STALL (torque_saturation)
        stall_rows = []
        for i in range(61):
            t = float(i) * 0.5
            x = min(2.05, 0.4 * t)
            r = _base_row(t, x, 0.15 if t >= 5.0 else 0.12, 0.2 if t >= 5.0 else 0.0)
            r["supportStepFront"] = 1.0 if t >= 5.0 else 0.0
            r["torqueFront"] = 40.0 if t >= 5.0 else 15.0
            r["torqueRear"] = 40.0 if t >= 5.0 else 15.0
            stall_rows.append(r)
        proj3, src3, sim3 = self._make_standalone_sim_fixture(
            "扭矩饱和停滞",
            stall_rows,
            params=soft_params,
            sim_status="PASS",
            process={"status": "PASS", "timed_out": False, "duration_s": 4.2, "returncode": 0},
            stop_time_s=30.0,
        )
        rep3 = pdiag.diagnose_planar_simulation(proj3, src3, sim3)
        self.assertEqual(rep3["diagnosis"]["root_cause_code"], "STAIR_CLIMB_STALL")
        self.assertEqual(rep3["diagnosis"]["stall_subcause"], "torque_saturation")
        self.assertIn("--feedback", rep3["diagnosis"]["recommended_command"])

    def test_diagnose_healthy_complete_planar_trajectory(self):
        soft_params = {**PLANAR_PARAMS, "contactK": 50_000.0, "contactC": 1500.0}
        rows = _build_healthy_complete_rows(stop_time_s=30.0)
        proj, src, sim = self._make_standalone_sim_fixture(
            "健康通关用例",
            rows,
            params=soft_params,
            sim_status="PASS",
            process={"status": "PASS", "timed_out": False, "duration_s": 3.5, "returncode": 0},
            stop_time_s=30.0,
        )
        rep = pdiag.diagnose_planar_simulation(proj, src, sim)
        self.assertEqual(rep["diagnosis"]["root_cause_code"], "PASS_COMPLETE")
        self.assertTrue(rep["climbing_and_stall"]["task_completed"])
        self.assertFalse(rep["climbing_and_stall"]["stall_detected"])
        self.assertIsNone(rep["diagnosis"]["recommended_command"])
        self.assertIsNone(rep["diagnosis"]["governance_note"])
        brief = pdiag.format_planar_diagnosis_brief(rep)
        self.assertIn("PASS_COMPLETE", brief)
        self.assertIn("正常完成", brief)

    def test_run_diagnose_planar_readonly_zero_writes_save_and_unknown_rejection(self):
        helper = TimeoutPassthroughTests()
        helper.root = self.root
        rows = _build_chattering_stall_rows(t_end=25.0, dt=0.05)
        ctx = helper._setup_bound_planar_project(
            "CLI平面诊断",
            rows,
            truncated_tail="25.05,0,0",
            sim_status="FAIL",
            process_info={"status": "FAIL", "timed_out": True, "error": "TimeoutExpired", "timeout_s": 900, "duration_s": 900.5},
        )
        # 生成一次 readback 回执供 load_run 绑定
        rb = server.read_result(ctx["project"], ctx["source_key"], ctx["manifest"], 1)
        rb_sha = tools.digest_file(Path(rb["evidence_path"]))

        before_proj = _dir_snapshot(ctx["project"])
        before_sim = _dir_snapshot(ctx["sim_dir"])

        # 1. 默认终端简报（纯只读零写入）
        buf_brief = StringIO()
        ns_brief = argparse.Namespace(sources=None, attempt=None, readback=None, best=False, as_json=False, save=False)
        with redirect_stdout(buf_brief):
            rc_brief = cli.run_diagnose(ns_brief, ctx["project"])
        self.assertEqual(rc_brief, 0)
        self.assertIn("STIFF_CONTACT_CHATTER_TIMEOUT", buf_brief.getvalue())
        self.assertEqual(before_proj, _dir_snapshot(ctx["project"]))
        self.assertEqual(before_sim, _dir_snapshot(ctx["sim_dir"]))

        # 2. --json（纯只读零写入）
        buf_json = StringIO()
        ns_json = argparse.Namespace(sources=None, attempt=None, readback=None, best=False, as_json=True, save=False)
        with redirect_stdout(buf_json):
            rc_json = cli.run_diagnose(ns_json, ctx["project"])
        self.assertEqual(rc_json, 0)
        parsed = json.loads(buf_json.getvalue())
        self.assertEqual(parsed["analysis_mode"], "planar")
        self.assertTrue(parsed["tool_ledger_unchanged"])
        self.assertEqual(parsed["diagnosis"]["root_cause_code"], "STIFF_CONTACT_CHATTER_TIMEOUT")
        self.assertEqual(before_proj, _dir_snapshot(ctx["project"]))
        self.assertEqual(before_sim, _dir_snapshot(ctx["sim_dir"]))
        self.assertFalse(list(ctx["sim_dir"].glob("diagnosis-planar-*.json")))

        # 3. 显式 --save 仅在 sim_dir 写入 diagnosis-planar-<readback_sha>.json
        buf_save = StringIO()
        ns_save = argparse.Namespace(sources=None, attempt=None, readback=None, best=False, as_json=True, save=True)
        with redirect_stdout(buf_save):
            rc_save = cli.run_diagnose(ns_save, ctx["project"])
        self.assertEqual(rc_save, 0)
        saved_out = json.loads(buf_save.getvalue())
        saved_path = Path(saved_out["evidence_path"])
        self.assertTrue(saved_path.is_file())
        self.assertEqual(saved_path.parent, ctx["sim_dir"])
        self.assertEqual(saved_path.name, f"diagnosis-planar-{rb_sha}.json")
        self.assertEqual(before_proj, _dir_snapshot(ctx["project"]), "--save 不得改动项目目录")

        # 4. 既非多体也非平面（未知/generic 类型）给出清晰错误
        generic_ctx = helper._setup_bound_planar_project(
            "未知类型诊断",
            _build_healthy_complete_rows(stop_time_s=5.0),
            truncated_tail=None,
            sim_status="PASS",
            process_info={"status": "PASS", "timed_out": False, "duration_s": 1.0, "returncode": 0},
            stop_time_s=5.0,
            interval_s=1.0,
            mapping_schema="confirmed_generic_v1",
        )
        ns_unknown = argparse.Namespace(sources=None, attempt=1, readback=None, best=False, as_json=False, save=False)
        with self.assertRaisesRegex(ValueError, "confirmed_multibody_v1.*V13Planar"):
            cli.run_diagnose(ns_unknown, generic_ctx["project"])


if __name__ == "__main__":
    unittest.main()
