"""人工轨迹与回执，只验证 V13 的判读、绑定及恢复逻辑。"""

import csv
from contextlib import redirect_stdout
from dataclasses import dataclass
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from week14 import design_tools as tools
from week14 import design_trajectory as trajectory


PARAMETERS = {
    "radiusMain": 0.1, "radiusNose": 0.08, "stepCount": 3, "stepRise": 0.08, "stepRun": 1,
    "lastRise19": 0.08, "lastRise20": 0.08, "gap19": 1, "gap20": 1, "firstRiserX": 2, "lastRiserX": 4,
    "downEntryX": 7, "upExitX": 4.5, "downExitX": 11, "torqueLimitMain": 40, "torqueLimitNose": 17,
}
RAW_COLUMNS = (
    "mechanicalEnergy", "driveWork", "dissipatedEnergy",
    *(signal + wheel for signal in ("penetration", "centerIntrusion") for wheel in trajectory.WHEELS),
    *(signal + wheel for signal in ("contactX", "contactZ", "contactUp") for wheel in trajectory.MAINS),
)
MANIFEST = {
    "parameters": PARAMETERS, "stop_time_s": 30, "output_interval_s": 1, "tolerance": 1e-5, "max_step_s": 0.01,
    "intervals": 30, "outputs": list(tools.OUTPUTS), "optional_outputs": list(RAW_COLUMNS),
}


def row(t, x, height=0):
    return dict.fromkeys(tools.result_names(MANIFEST), 0.0) | {
        "time": float(t), "xBody": x, "zBody": height + 0.10,
        "xNose": x + 0.45, "xFront": x + 0.20, "xRear": x - 0.20,
        "zNose": height + 0.13, "zFront": height + 0.10, "zRear": height + 0.10,
        "noseFrontHeight": 0.03,
    }


def complete_rows():
    rows = [row(0, 0)]
    for step, (face, top) in enumerate(zip((2, 3, 4), (0.08, 0.16, 0.24)), 1):
        for wheel, offset in (("Front", 0.20), ("Rear", -0.20)):
            contact = row(len(rows), face - 0.05 - offset, top)
            contact[f"z{wheel}"] -= 0.02
            contact["noseFrontHeight"] = contact["zNose"] - contact["zFront"]
            contact.update({f"contactX{wheel}": face, f"contactZ{wheel}": top, f"contactUp{wheel}": 200,
                            f"normal{wheel}": 300, f"supportStep{wheel}": step, f"topSupport{wheel}": 200})
            rows += [contact, row(len(rows) + 1, face + 0.11 - offset, top)]
    for x, height in ((4.9, 0.24), (6.5, 0.24), (6.9, 0.24), (7.3, 0.16), (11.4, 0)):
        rows.append(row(len(rows), x, height))
    while len(rows) <= 30:
        rows.append(row(len(rows), 11.4 + (len(rows) - 17) / 10))
    return rows


class EvidenceTests(TestCase):
    def judge(self, rows, problems=()):
        return trajectory.interpret(rows, MANIFEST, list(problems))

    def test_completed_after_all_support_windows_and_last_wheel_exit(self):
        result = self.judge(complete_rows())
        self.assertEqual(result["task"]["conclusion"], "完成")
        ascent = result["events"]["ascent"]
        self.assertEqual(ascent["last_confirmed_step"], 3)
        self.assertIn("model_support_marker", ascent["steps"][0]["Front"])
        self.assertEqual(ascent["steps"][1]["Rear"]["support"]["time_s"], 7)
        self.assertEqual(ascent["exit_geometry"]["time_s"], 13)
        descent = result["events"]["descent"]
        self.assertEqual(descent["wheel_entries"]["Front"]["time_s"], 15)
        self.assertEqual(descent["wheel_entries"]["Rear"]["time_s"], 16)
        self.assertEqual(descent["whole_vehicle_exit"]["time_s"], 17)

    def test_reported_support_cannot_stand_in_for_contact_with_the_right_step(self):
        rows = complete_rows()
        rows[3]["contactXRear"] -= 0.15
        result = self.judge(rows)
        witness = result["events"]["ascent"]["steps"][0]["Rear"]
        self.assertIn("model_support_marker", witness)
        self.assertEqual(witness["status"], "通过窗口无实证竖向支撑")
        self.assertFalse(result["events"]["task_events_met"])

    def test_hold_progress_and_truncation_are_distinct(self):
        rows = complete_rows()[:7]
        held = rows + [row(t, 3.2, 0.16) for t in range(7, 31)]
        result = self.judge(held)
        self.assertEqual(result["task"]["conclusion"], "观察期内未完成")
        self.assertEqual(result["task"]["observed_terminal_stall_s"], 23)
        creeping = rows + [row(t, 3.2 + (t - 7) * 0.002, 0.16) for t in range(7, 31)]
        self.assertEqual(self.judge(creeping)["task"]["conclusion"], "仍在推进")
        truncated = self.judge(creeping[:20], ("仿真进程中断",))
        self.assertEqual(truncated["task"]["conclusion"], "证据不足")
        self.assertEqual(truncated["observation"]["stop_s"], 19)

    def test_wrong_direction_and_nose_only_are_not_departure(self):
        rows = complete_rows()
        rows[15]["pitch"] = 2.0
        result = self.judge(rows)
        self.assertFalse(result["events"]["descent"]["facing_and_in_order"])
        rows = complete_rows()[:17] + [row(t, 10.8) for t in range(17, 31)]
        result = self.judge(rows)
        self.assertIsNone(result["events"]["descent"]["whole_vehicle_exit"])
        self.assertEqual(result["task"]["conclusion"], "观察期内未完成")

    def test_numerical_failure_retains_observed_exit_without_completion(self):
        rows = complete_rows()
        rows[16].update(penetrationRear=0.025, centerIntrusionFront=2e-7, mechanicalEnergy=12,
                        driveWork=6, dissipatedEnergy=1, torqueNose=-17.00001, noseFrontHeight=0.05)
        result = self.judge(rows)
        self.assertEqual(result["task"]["conclusion"], "证据不足")
        self.assertTrue(result["events"]["task_events_met"])
        quality = result["credibility"]
        self.assertEqual(len(quality["problems"]), 5)
        self.assertAlmostEqual(quality["integrated_energy_residual_ratio"]["value"], 7 / 19)
        self.assertAlmostEqual(quality["max_height_difference_error_m"]["value"], 0.02)

    def test_core_columns_only_provide_provisional_events(self):
        rows = [{name: value for name, value in row_values.items() if name not in RAW_COLUMNS}
                for row_values in complete_rows()]
        result = self.judge(rows)
        self.assertEqual(result["task"]["conclusion"], "证据不足")
        self.assertEqual(result["events"]["ascent"]["steps"][0]["Front"]["status"], "缺独立支撑信号")
        self.assertIsNotNone(result["events"]["descent"]["whole_vehicle_exit"])

    def test_adjacent_short_treads_can_have_overlapping_support_windows(self):
        rows = [row(i, x) for i, x in enumerate((0, 1.75, 1.85, 1.92, 2.00))]
        rows[1].update(zFront=0.16, contactXFront=2, contactZFront=0.08, contactUpFront=100, normalFront=110)
        rows[2].update(zFront=0.24, contactXFront=2.08, contactZFront=0.16, contactUpFront=100, normalFront=110)
        rows[3].update(zFront=0.26)
        rows[4].update(zFront=0.26)
        geometry = {"radii_m": {"Front": 0.1, "Rear": 0.1},
                    "ascent_steps": [(1, 2, 0.08, 2.08), (2, 2.08, 0.16, 3)]}
        steps = trajectory.ascent_steps(rows, geometry)["steps"]
        self.assertEqual(steps[0]["Front"]["clearance"]["time_s"], 3)
        self.assertEqual(steps[1]["Front"]["support"]["time_s"], 2)
        self.assertEqual(steps[1]["Front"]["clearance"]["time_s"], 4)

    def test_independent_ground_geometry_detects_an_unreported_intrusion(self):
        rows = complete_rows()
        rows[-1]["zRear"] = -0.01
        decision = self.judge(rows)
        self.assertEqual(decision["task"]["conclusion"], "证据不足")
        quality = decision["credibility"]
        self.assertEqual(quality["intrusion_by_wheel"]["Rear"]["value"], 0)
        self.assertAlmostEqual(quality["terrain_geometry_by_wheel"]["Rear"]["center_intrusion_m"]["value"], 0.01)


@dataclass
class Args:
    command: str
    sources: Path
    attempt: int = 1
    readback: Path | None = None
    topic: str = "上楼"
    step: int = 2
    brief: bool = False
    as_json: bool = False


class BoundCliTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(dir=tools.ROOT)
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        root_patch = patch.object(tools, "ROOT", root)
        root_patch.start()
        self.addCleanup(root_patch.stop)
        self.project = root / "projects" / "人工轨迹"
        self.sources = self.project / "source"
        self.sources.mkdir(parents=True)
        design = "a" * 64
        self.manifest = MANIFEST | {"design_sha256": design, "model_name": "Fixture"}
        for name, extension in (("modelica", "mo"), ("sysml", "sysml")):
            body = name.encode("ascii")
            (self.sources / ("model." + extension)).write_bytes(body)
            self.manifest[name + "_sha256"] = sha256(body).hexdigest()
        manifest_sha = self.save(self.sources / "manifest.json", self.manifest)
        mapping = self.project / "生成条件" / design / "映射要求.json"
        mapping_sha = self.save(mapping, {"parameters": PARAMETERS})
        self.source_key = sha256((manifest_sha + mapping_sha).encode("ascii")).hexdigest()
        self.save(self.project / "设计审阅" / ("确认-" + design) / "确认回执.json",
                  {"设计SHA256": design, "项目": self.project.name, "输入记录": "b" * 64, "请求SHA256": "c" * 64,
                   "原始回复SHA256": "d" * 64})
        self.root = tools.build_root(self.project)
        self.csv = self.root / "simulate-01" / "result.csv"
        self.csv.parent.mkdir(parents=True)
        with self.csv.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=tools.result_names(self.manifest))
            writer.writeheader()
            writer.writerows(complete_rows())
        self.csv_sha = tools.digest_file(self.csv)
        for name, dependency in (("parse", None), ("compile", 1), ("simulate", 1)):
            directory = self.root / f"{name}-01"
            with tools.ledger(self.project, create=True) as connection:
                tools.claim(connection, name, 1, self.source_key, dict.fromkeys(tools.OPERATIONS.values(), 1),
                            "e" * 64, dependency)
            result = {"operation": name, "status": "PASS", "attempt": 1, "dependency_attempt": dependency,
                      "evidence_dir": str(directory), "source_binding_sha256": self.source_key,
                      "authority_sha256": "e" * 64, "transport": "MCP_STDIO", "design_sha256": design,
                      "manifest_sha256": manifest_sha, "mapping_sha256": mapping_sha}
            if name == "compile":
                result.update(compiled_parameter_readback={"status": "PASS"}, compiled_settings_readback={"status": "PASS"})
            if name == "simulate":
                flag = "-maxStepSize=0.01"
                result.update(csv_path=str(self.csv), csv_sha256=self.csv_sha, solver="dassl",
                              runtime_settings_pid=42, max_step_runtime_argument=flag,
                              process={"launched": True, "pid": 42, "command": ["mock", "-s=dassl", flag]})
            self.save(directory / "tool-result.json", result)
            tools.finish(self.project, name, 1, result)
        self.readback = self.csv.parent / "readback-fixture.json"
        self.save(self.readback, {"status": "PASS", "operation": "readback", "transport": "MCP_STDIO",
                                  "source_binding_sha256": self.source_key, "evidence_path": str(self.readback),
                                  "simulation_attempt": 1, "simulation_status": "PASS", "csv_path": str(self.csv),
                                  "csv_sha256": self.csv_sha, "finished_utc": "fixture",
                                  "output_grid": {"observed_points": 31}})

    def save(self, path, payload):
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        path.write_bytes(raw)
        return sha256(raw).hexdigest()

    def command(self, name, **kwargs):
        with redirect_stdout(StringIO()) as output:
            code = trajectory.run_trajectory_command(Args(name, self.sources, **kwargs), self.project)
        return code, json.loads(output.getvalue())

    def test_judge_followup_and_reopen_use_same_saved_run(self):
        self.assertEqual(self.command("judge")[0], 0)
        before = {path: tools.digest_file(path) for path in self.root.rglob("*") if path.is_file()}
        code, answer = self.command("follow-up")
        self.assertEqual(code, 0)
        self.assertEqual(answer["ascent_step"]["step"], 2)
        self.assertTrue(answer["tool_ledger_unchanged"])
        code, reopened = self.command("reopen", step=None, as_json=True)
        self.assertEqual(code, 0)
        self.assertEqual(answer["binding"], reopened["binding"])
        self.assertEqual(before, {path: tools.digest_file(path) for path in self.root.rglob("*") if path.is_file()})

    def test_fault_drill_records_failure_then_recovers_original_digest(self):
        before = trajectory.run_snapshot(self.project)
        code, drill = self.command("readback-drill")
        self.assertEqual(code, 0)
        self.assertEqual(drill["status"], "PASS")
        self.assertEqual(drill["retest"]["csv_sha256"], self.csv_sha)
        with Path(drill["failure"]).open(encoding="utf-8") as handle:
            fault = json.load(handle)
        self.assertEqual(fault["status"], "FAIL")
        self.assertNotEqual(fault["injected_csv_sha256"], self.csv_sha)
        self.assertEqual(trajectory.run_snapshot(self.project), before)
        self.assertEqual(tools.digest_file(self.csv), self.csv_sha)
        self.assertEqual(self.command("readback-drill")[1], drill)

    def test_csv_change_is_rejected_on_reopen(self):
        self.assertEqual(self.command("judge")[0], 0)
        with self.csv.open("ab") as stream:
            stream.write(b"\n")
        with self.assertRaisesRegex(ValueError, "复算不同"):
            self.command("reopen")

    def test_independent_csv_read_keeps_valid_prefix_before_incomplete_record(self):
        with self.csv.open("ab") as stream:
            stream.write(b"31,")
        rows, fault = trajectory.read_rows(self.csv, tools.digest_file(self.csv), self.manifest)
        self.assertEqual(rows[-1]["time"], 30)
        self.assertIn("第 33 行", fault)


class GenericTrajectoryTests(TestCase):
    def generic_manifest(self, outputs=None):
        return {
            "mapping_schema": "confirmed_generic_v1",
            "parameters": {"vehicleMass": 25.0, "stepCount": 4, "stepRise": 0.18},
            "stop_time_s": 10.0,
            "output_interval_s": 1.0,
            "intervals": 10,
            "tolerance": 1e-5,
            "max_step_s": 0.01,
            "outputs": list(outputs or ("xBody", "zBody", "pitch", "mechanicalEnergy",
                                        "driveWork", "dissipatedEnergy", "energyResidualRatio", "armAngle")),
            "optional_outputs": [],
        }

    def test_interpret_generic_full_core_columns_computes_pose_energy_and_stall(self):
        manifest = self.generic_manifest()
        rows = []
        for t in range(11):
            x = 0.4 * min(t, 5)
            z = 0.2 + 0.1 * min(t, 5)
            rows.append({
                "time": float(t),
                "xBody": x,
                "zBody": z,
                "pitch": 0.05 * (1 if t % 2 else -1),
                "mechanicalEnergy": 100.0 + 10.0 * t,
                "driveWork": 12.0 * t,
                "dissipatedEnergy": 2.0 * t,
                "energyResidualRatio": 1e-4,
                "armAngle": 0.1 * t,
            })
        report = trajectory.interpret(rows, manifest, [])
        self.assertEqual(report["analysis_status"], "PASS")
        self.assertEqual(report["analysis_mode"], "generic")
        self.assertEqual(report["task"]["conclusion"], trajectory.GENERIC_CONCLUSION)
        self.assertNotEqual(report["task"]["conclusion"], "完成")
        self.assertFalse(report["task"]["fixed_axle_judgement_executed"])
        self.assertTrue(report["observation"]["window_covered"])
        self.assertTrue(report["observation"]["grid"]["complete"])
        self.assertEqual(report["credibility"]["status"], "通过")
        self.assertAlmostEqual(report["credibility"]["integrated_energy_residual_ratio"]["value"], 0.0)
        pose = report["generic_summary"]["body_pose"]
        self.assertAlmostEqual(pose["x_m"]["net_displacement"], 2.0)
        self.assertAlmostEqual(pose["x_m"]["max_forward_displacement"], 2.0)
        self.assertAlmostEqual(pose["z_m"]["max_gain"], 0.5)
        self.assertTrue(pose["terminal_stalled"])
        self.assertAlmostEqual(pose["observed_terminal_stall_s"], 5.0)
        self.assertAlmostEqual(pose["speed_m_s"]["mean_vx"], 0.2)
        self.assertAlmostEqual(pose["speed_m_s"]["max_forward_vx"], 0.4)
        self.assertIn("armAngle", report["generic_summary"]["other_signals"])

    def test_interpret_generic_flags_energy_conservation_violation(self):
        manifest = self.generic_manifest()
        rows = [
            {"time": float(t), "xBody": 0.5 * t, "zBody": 0.2, "pitch": 0.0,
             "mechanicalEnergy": 50.0 + 20.0 * t, "driveWork": 5.0 * t,
             "dissipatedEnergy": 1.0 * t, "energyResidualRatio": 0.5, "armAngle": 0.0}
            for t in range(11)
        ]
        report = trajectory.interpret_generic(rows, manifest, [])
        self.assertEqual(report["analysis_status"], "EVIDENCE_INSUFFICIENT")
        self.assertEqual(report["task"]["conclusion"], "证据不足")
        self.assertEqual(report["credibility"]["status"], "证据不足")
        self.assertTrue(report["credibility"]["problems"])

    def test_interpret_generic_handles_missing_energy_and_pose_columns_honestly(self):
        manifest = self.generic_manifest(outputs=("xBody", "armAngle"))
        rows = [{"time": float(t), "xBody": 0.1 * t, "armAngle": 0.2 * t} for t in range(11)]
        report = trajectory.interpret_generic(rows, manifest, [])
        self.assertEqual(report["analysis_status"], "PASS")
        self.assertEqual(report["task"]["conclusion"], trajectory.GENERIC_CONCLUSION)
        self.assertNotEqual(report["task"]["conclusion"], "完成")
        self.assertEqual(report["generic_summary"]["energy"]["status"], "未提供")
        self.assertEqual(report["generic_summary"]["body_pose"]["present_columns"], ["xBody"])
        self.assertFalse(report["generic_summary"]["body_pose"]["terminal_stalled"])

        minimal_manifest = self.generic_manifest(outputs=("armAngle",))
        minimal_rows = [{"time": float(t), "armAngle": 0.2 * t} for t in range(11)]
        minimal = trajectory.interpret(minimal_rows, minimal_manifest, [])
        self.assertEqual(minimal["analysis_status"], "PASS")
        self.assertEqual(minimal["generic_summary"]["energy"]["status"], "未提供")
        self.assertEqual(minimal["generic_summary"]["body_pose"]["status"], "未提供")
        self.assertEqual(minimal["task"]["conclusion"], trajectory.GENERIC_CONCLUSION)

    def test_generic_cli_judge_followup_all_topics_and_reopen(self):
        temporary = TemporaryDirectory(dir=tools.ROOT)
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        root_patch = patch.object(tools, "ROOT", root)
        root_patch.start()
        self.addCleanup(root_patch.stop)
        project = root / "projects" / "通用独立轨迹"
        sources = project / "双源码" / "生成-generic"
        sources.mkdir(parents=True)
        design = "a" * 64
        manifest = self.generic_manifest(outputs=("armAngle",)) | {
            "design_sha256": design, "model_name": "GenericCrawler",
        }
        for name, ext in (("modelica", "mo"), ("sysml", "sysml")):
            body = name.encode("ascii")
            (sources / f"model.{ext}").write_bytes(body)
            manifest[f"{name}_sha256"] = sha256(body).hexdigest()

        def save(path, payload):
            path.parent.mkdir(parents=True, exist_ok=True)
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            path.write_bytes(raw)
            return sha256(raw).hexdigest()

        manifest_sha = save(sources / "manifest.json", manifest)
        mapping_sha = save(project / "生成条件" / design / "映射要求.json",
                           {"parameters": manifest["parameters"], "mapping_schema": "confirmed_generic_v1"})
        source_key = sha256((manifest_sha + mapping_sha).encode("ascii")).hexdigest()
        save(project / "设计审阅" / f"确认-{design}" / "确认回执.json",
             {"设计SHA256": design, "项目": project.name, "输入记录": "b" * 64,
              "请求SHA256": "c" * 64, "原始回复SHA256": "d" * 64})
        build_root = tools.build_root(project)
        csv_path = build_root / "simulate-01" / "run-01_res.csv"
        csv_path.parent.mkdir(parents=True)
        # Wide CSV (variableFilter=".*") includes extra physical columns beyond manifest["outputs"].
        with csv_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=["time", "armAngle", "xBody", "zBody", "pitch"])
            writer.writeheader()
            for t in range(11):
                writer.writerow({"time": float(t), "armAngle": 0.1 * t,
                                 "xBody": 0.3 * t, "zBody": 0.2 + 0.05 * t, "pitch": 0.02})
        csv_sha = tools.digest_file(csv_path)
        for name, dep in (("parse", None), ("compile", 1), ("simulate", 1)):
            directory = build_root / f"{name}-01"
            with tools.ledger(project, create=True) as conn:
                tools.claim(conn, name, 1, source_key, dict.fromkeys(tools.OPERATIONS.values(), 1), "e" * 64, dep)
            rec = {"operation": name, "status": "PASS", "attempt": 1, "dependency_attempt": dep,
                   "evidence_dir": str(directory), "source_binding_sha256": source_key,
                   "authority_sha256": "e" * 64, "transport": "MCP_STDIO", "design_sha256": design,
                   "manifest_sha256": manifest_sha, "mapping_sha256": mapping_sha}
            if name == "compile":
                rec.update(compiled_parameter_readback={"status": "PASS"}, compiled_settings_readback={"status": "PASS"})
            if name == "simulate":
                flag = "-maxStepSize=0.01"
                rec.update(csv_path=str(csv_path), csv_sha256=csv_sha, solver="dassl",
                           runtime_settings_pid=99, max_step_runtime_argument=flag,
                           process={"launched": True, "pid": 99, "command": ["mock", "-s=dassl", flag]})
            save(directory / "tool-result.json", rec)
            tools.finish(project, name, 1, rec)
        rb_path = csv_path.parent / "readback-generic.json"
        save(rb_path, {"status": "PASS", "operation": "readback", "transport": "MCP_STDIO",
                       "source_binding_sha256": source_key, "evidence_path": str(rb_path),
                       "simulation_attempt": 1, "simulation_status": "PASS", "csv_path": str(csv_path),
                       "csv_sha256": csv_sha, "finished_utc": "fixture",
                       "output_grid": {"observed_points": 11}})

        def run_cmd(cmd, **kwargs):
            with redirect_stdout(StringIO()) as out:
                code = trajectory.run_trajectory_command(Args(cmd, sources, **kwargs), project)
            return code, json.loads(out.getvalue())

        code, judged = run_cmd("judge", step=None)
        self.assertEqual(code, 0)
        self.assertEqual(judged["analysis_status"], "PASS")
        self.assertEqual(judged["analysis_mode"], "generic")
        self.assertEqual(judged["task"]["conclusion"], trajectory.GENERIC_CONCLUSION)
        self.assertAlmostEqual(judged["generic_summary"]["body_pose"]["x_m"]["net_displacement"], 3.0)
        self.assertEqual(judged["generic_summary"]["energy"]["status"], "未提供")
        for topic in trajectory.TOPICS:
            with self.subTest(topic=topic):
                f_code, f_out = run_cmd("follow-up", topic=topic, step=None)
                self.assertEqual(f_code, 0)
                self.assertEqual(f_out["task"]["conclusion"], trajectory.GENERIC_CONCLUSION)
                if topic == "高度差":
                    self.assertEqual(f_out["height_difference"]["status"], "未提供")
        r_code, reopened = run_cmd("reopen", step=None, as_json=True)
        self.assertEqual(r_code, 0)
        self.assertEqual(reopened["binding"], judged["binding"])

    def test_r6_5_generic_physical_bounds_and_source_format_terrain_hint(self):
        from week14 import design_generation as generation

        # 1. Free-fall / terrain drop-off with conserved energy MUST NOT pass credibility
        manifest = self.generic_manifest() | {"stop_time_s": 20.0, "output_interval_s": 1.0, "intervals": 20}
        fall_rows = []
        for t in range(21):
            if t <= 10:
                x, z = 2.0 * t, 0.13
            else:
                dt = t - 10
                x = 20.0 + 0.4 * dt
                z = 0.13 - 4.905 * dt * dt
            fall_rows.append({
                "time": float(t), "xBody": x, "zBody": z, "pitch": -0.5 if t > 10 else 0.0,
                "mechanicalEnergy": 100.0, "driveWork": 0.0, "dissipatedEnergy": 0.0,
                "energyResidualRatio": 0.0, "armAngle": 0.0,
            })
        fall_report = trajectory.interpret_generic(fall_rows, manifest, [])
        self.assertEqual(fall_report["analysis_status"], "EVIDENCE_INSUFFICIENT")
        self.assertEqual(fall_report["credibility"]["status"], "证据不足")
        self.assertEqual(fall_report["task"]["conclusion"], "证据不足")
        self.assertTrue(any("极端下坠/穿地" in msg for msg in fall_report["credibility"]["problems"]),
                        fall_report["credibility"]["problems"])
        self.assertTrue(any("极端非物理发散" in msg for msg in fall_report["credibility"]["problems"]),
                        fall_report["credibility"]["problems"])

        # 2. Extreme horizontal velocity divergence also rejected
        fast_rows = [
            {"time": float(t), "xBody": 80.0 * t, "zBody": 0.15, "pitch": 0.0,
             "mechanicalEnergy": 100.0, "driveWork": 0.0, "dissipatedEnergy": 0.0,
             "energyResidualRatio": 0.0, "armAngle": 0.0}
            for t in range(11)
        ]
        fast_report = trajectory.interpret_generic(fast_rows, self.generic_manifest(), [])
        self.assertEqual(fast_report["analysis_status"], "EVIDENCE_INSUFFICIENT")
        self.assertEqual(fast_report["credibility"]["status"], "证据不足")
        self.assertTrue(any("平面速度" in msg for msg in fast_report["credibility"]["problems"]),
                        fast_report["credibility"]["problems"])

        # 3. Normal 0-300 s flat-ground cruise (x = 150 m, z = 0.13 m) MUST pass without false positive
        cruise_manifest = self.generic_manifest() | {"stop_time_s": 300.0, "output_interval_s": 10.0, "intervals": 30}
        cruise_rows = [
            {"time": float(t * 10), "xBody": 0.5 * t * 10, "zBody": 0.13, "pitch": 0.0,
             "mechanicalEnergy": 100.0, "driveWork": 10.0 * t, "dissipatedEnergy": 10.0 * t,
             "energyResidualRatio": 0.0, "armAngle": 0.0}
            for t in range(31)
        ]
        cruise_report = trajectory.interpret_generic(cruise_rows, cruise_manifest, [])
        self.assertEqual(cruise_report["analysis_status"], "PASS")
        self.assertEqual(cruise_report["credibility"]["status"], "通过")
        self.assertEqual(cruise_report["credibility"]["problems"], [])
        self.assertEqual(cruise_report["task"]["conclusion"], trajectory.GENERIC_CONCLUSION)

        # 4. SOURCE_FORMAT mentions infinite +x flat terrain continuation and zBody < -5 guard
        self.assertIn("沿 +x 无限延续", generation.SOURCE_FORMAT)
        self.assertIn("zBody < -5", generation.SOURCE_FORMAT)
