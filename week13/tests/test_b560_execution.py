"""Offline B560 process/evidence tests; no OMC, simulator, HTTP or real launch."""
import csv
import json
from pathlib import Path
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import numpy as np
import math
import tempfile
import unittest
from unittest.mock import patch

from week13.src import b560_execution as execution
from week13.src.case_b560_family import effective_source, apply_parameters


def candidate(mass=80.9):
    source = apply_parameters(effective_source(), dict(m=mass, stepH=.17, stepD=.28))
    return dict(artifact=dict(modelica_source=source, model_name=execution.MODEL),
        design=dict(parameters=[dict(name=k, value=v) for k,v in dict(m=mass, stepH=.17, stepD=.28).items()]),
        sources=[dict(id="user_mass", text="TEST_ONLY confirmed total mass")],
        outputs=dict(allExited="allExited", stopReason="stopReason"),
        checks=[dict(kind="final_ge", output="allExited", threshold=1)])


def write_xml(path, expected, settings, way):
    root = ET.Element("fmiModelDescription", modelName=execution.MODEL+"."+way.title())
    ET.SubElement(root, "DefaultExperiment", startTime="0", stopTime=str(settings["stop_time"]),
        stepSize="0.005", tolerance="1e-6", solver="dassl", outputFormat="mat")
    variables = ET.SubElement(root, "ModelVariables")
    for name,value in expected.items():
        node = ET.SubElement(variables, "ScalarVariable", name=name, causality="parameter")
        ET.SubElement(node, "Real", start=str(value))
    ET.ElementTree(root).write(path, encoding="utf8")


class SyntheticTrajectory:
    def __init__(self, expected, way):
        self.time = np.array([0., 1., 2., 3., 4., 5., 6., 7., 8., 9., 300. if way == "up" else 100.])
        t = self.time
        self.data = {name:np.zeros(t.size) for name in execution.evidence.STATE}
        self.data.update({key:np.full(t.size, value) for key,value in expected.items()})
        for name in ("phase", "stowedReady", "stowedStarted", "stowedPhase", "bodyEntityDistance", "bodyDiagnosticGuard", "actualFx[1]"):
            self.data[name] = np.zeros(t.size)
        for name in execution.evidence.GUARDS:
            self.data[name] = np.full(t.size, .05)
        distance = .18 + expected["core_z"] - .04
        self.data["bodyEntityDistance"][:] = distance
        self.data["bodyTerrainGuard"][:] = distance - expected["clearance"]
        self.data["bodyDiagnosticGuard"][:] = distance - expected["clearance"]
        self.data["x"] = expected["x0"] + t*.03
        self.data["z"][:] = expected["z0"]
        self.data["allExited"] = (t >= 9).astype(float)
        for i, events in ((1, (1,3,5,7)), (2,(2,4,6,8)), (3,(3,5,7,9))):
            self.data[f"completedStep[{i}]"] = np.zeros(t.size) if way == "down" and i == 1 else sum((t >= event).astype(float) for event in events)
            self.data[f"cx[{i}]"] = expected["x0"] + (1-i)*.56 + .28 + t*.06
            self.data[f"cz[{i}]"] = np.full(t.size, expected["z0"])
        self.data["cx[2]"] += .56
        self.data["cx[3]"] += .56
        if way == "down":
            self.data["stowedReady"] = (t >= 1).astype(float)
            self.data["stowedStarted"] = (t >= 1).astype(float)
            self.data["desiredSpeed[2]"] = (t >= 2).astype(float)*.04
            self.data["desiredSpeed[3]"] = (t >= 2).astype(float)*.04
            self.data["cz[2]"] -= (t >= 2)*.03
            self.data["cz[3]"] -= (t >= 3)*.03
        self.variables = dict.fromkeys(["time", *self.data])

    def values(self, name):
        return self.time if name == "time" else self.data[name]


def owned_run(tmp_path, monkeypatch):
    spec = candidate(90.9)
    expected = execution.confirmed_expectations(spec)
    launches = []
    trajectories = {way:SyntheticTrajectory(expected[way], way) for way in execution.DIRECTIONS}
    monkeypatch.setattr(execution.paths, "ROOT", tmp_path)
    monkeypatch.setattr(execution.paths, "authorization", lambda:dict(timeouts_s=dict(compile=180, simulation=1200)))
    monkeypatch.setattr(execution.evidence, "Trajectory", lambda path:trajectories[Path(path).parent.name])

    def launch(command, cwd, kind, cap):
        way = cwd.name; cfg = execution.source_settings(spec["artifact"]["modelica_source"], way)
        launches.append((way, kind, command))
        if kind == "compile":
            executable = cwd/"model.exe"
            executable.write_bytes(b"TEST_ONLY_NEVER_EXECUTED")
            write_xml(cwd/"model_init.xml", expected[way], cfg, way)
            stdout = "__V11_CHECK_MODEL__=Check of B560StairCar."+way.title()+" completed successfully.\n__V11_BUILD_EXE__="+str(executable)+"\n"
        else:
            (cwd/"result.mat").write_bytes(b"TEST_ONLY_SYNTHETIC_TRAJECTORY_INJECTED")
            stdout = execution.evidence.INITIAL_MARKER+",".join(k+"="+str(v) for k,v in expected[way].items())+"\n"
        (cwd/(kind+".stdout.log")).write_text(stdout, encoding="utf8")
        (cwd/(kind+".stderr.log")).write_bytes(b"")
        process = dict(task_id="test_task", attempt_id=way+kind, pid=12345, command=command, cwd=str(cwd),
            timeout_s=cap, returncode=0, timed_out=False, uncertain=False, cleanup_confirmed=True, launch_error=None,
            stdout=execution.binding(cwd/(kind+".stdout.log")), stderr=execution.binding(cwd/(kind+".stderr.log")))
        execution.save(cwd/(kind+".command.json"), process)
        return process

    monkeypatch.setattr(execution, "_launch", launch)
    monkeypatch.delenv("V12_CASE_TASK_ID", raising=False)
    out = tmp_path/"fresh"
    result = execution.execute_b560_model(spec["artifact"]["modelica_source"], execution.MODEL,
        out, 300, 60000, confirmed_spec=spec)
    return SimpleNamespace(spec=spec, path=out, tool=result, launches=launches, trajectories=trajectories)


def test_confirmation_mass_is_independent_and_body_decomposition_is_exact():
    spec = candidate(90.9)
    values = execution.confirmed_expectations(spec)
    assert math.isclose(values["up"]["m_body"], 75.9)
    assert values["down"]["m"] == 90.9
    spec["design"]["parameters"][0]["value"] = 80.9
    with unittest.TestCase().assertRaisesRegex(ValueError, "plan/source mismatch"):
        execution.confirmed_expectations(spec)


def test_no_confirmed_spec_or_edited_equations_are_rejected():
    with unittest.TestCase().assertRaisesRegex(ValueError, "complete confirmed"):
        execution.confirmed_expectations(None)
    spec = candidate()
    spec["artifact"]["modelica_source"] = spec["artifact"]["modelica_source"].replace("T_main_max=100", "T_main_max=101")
    with unittest.TestCase().assertRaisesRegex(ValueError, "pinned B560 family"):
        execution.confirmed_expectations(spec)


def test_two_entry_settings_are_separate_and_model_annotations_are_unchanged():
    source = effective_source()
    up = execution.source_settings(source, "up"); down = execution.source_settings(source, "down")
    assert (up["stop_time"], up["max_step_s"], up["intervals"]) == (300, .002, 60000)
    assert (down["stop_time"], down["max_step_s"], down["intervals"]) == (100, .0005, 20000)
    assert '-maxStepSize=0.00050000000000000001' in execution._simulation_command(Path("model.exe"), down)


def test_both_entries_own_fresh_compile_and_simulation_and_correct_mass(owned_run):
    assert [(way, kind) for way,kind,_ in owned_run.launches] == [("up","compile"),("up","simulation"),("down","compile"),("down","simulation")]
    assert owned_run.tool["compile"]["status"] == "PASS"
    assert owned_run.tool["simulation"]["status"] == "PASS"
    for way in execution.DIRECTIONS:
        readback = owned_run.tool["runtime_parameter_readback"]["directions"][way]
        assert readback["status"] == "PASS"
        assert readback["actual"]["m"] == 90.9
        assert math.isclose(readback["actual"]["m_body"],75.9)
    mass = json.loads((owned_run.path/"mass-config.json").read_text(encoding="utf8"))
    assert mass["sources"] == owned_run.spec["sources"]


def test_down_zero_nose_count_is_correct_and_both_directions_complete(owned_run):
    outcome = execution.summarize_b560_execution(owned_run.spec, owned_run.tool, owned_run.path/"model_res.csv")
    assert outcome["chain_status"] == "PASS", outcome
    assert outcome["task_status"] == "PASS"
    assert outcome["completion_status"] == "B560_BOTH_DIRECTIONS_COMPLETE"
    assert outcome["mission_assessment"]["directions"]["down"]["completed_step_counts"] == [0.,4.,4.]
    assert outcome["physical_acceptance_status"] == "NOT_VERIFIED"


def test_display_csv_uses_cumulative_coordinate_and_preserves_real_model_time(owned_run):
    with (owned_run.path/"model_res.csv").open(newline="", encoding="utf8") as handle:
        rows = list(csv.DictReader(handle))
    assert all(float(b["time"]) > float(a["time"]) for a,b in zip(rows, rows[1:]))
    first_down = next(row for row in rows if row["direction"] == "2")
    assert float(first_down["time"]) == 300.005 and float(first_down["model_time"]) == 0


def test_changed_new_evidence_never_retains_chain_pass(owned_run, filename):
    path = owned_run.path/filename
    path.write_bytes(path.read_bytes()+b"\nTAMPERED")
    outcome = execution.summarize_b560_execution(owned_run.spec, owned_run.tool, owned_run.path/"model_res.csv")
    assert outcome["chain_status"] != "PASS", outcome


def test_down_physical_stop_is_preserved_separately_from_up_completion(owned_run):
    down = owned_run.trajectories["down"]
    down.data["stopReason"][-1] = 2
    # Refresh the freshly exported CSVs as a producer would; this fixture does
    # not pretend the injected trajectory is a real physical simulation.
    selected = {"allExited", "stopReason", "x", "z"}
    execution._write_csv(owned_run.path/"down/model_res.csv", down, selected, direction=2)
    execution._write_csv(owned_run.path/"model_res.csv", owned_run.trajectories["up"], selected)
    execution._write_csv(owned_run.path/"model_res.csv", down, selected, offset=300.005, direction=2, append=True)
    manifest_path = owned_run.path/"down/run.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf8"))
    manifest["csv"] = execution.binding(owned_run.path/"down/model_res.csv")
    execution.save(manifest_path, manifest)
    outcome = execution.summarize_b560_execution(owned_run.spec, owned_run.tool, owned_run.path/"model_res.csv")
    assert outcome["chain_status"] == "PASS", outcome
    assert outcome["task_status"] == "FAIL"
    assert outcome["mission_assessment"]["directions"]["up"]["task_status"] == "PASS"
    assert outcome["mission_assessment"]["directions"]["down"]["completion_status"] == "PHYSICAL_PROTECTION_STOP"


def test_xml_cannot_substitute_the_old_mass_for_new_confirmed_mass(tmp_path):
    spec = candidate(90.9); expected = execution.confirmed_expectations(spec)["down"]
    cfg = execution.source_settings(spec["artifact"]["modelica_source"], "down")
    xml = tmp_path/"init.xml"
    write_xml(xml, dict(expected, m=80.9, m_body=65.9), cfg, "down")
    result = execution._compiled_readback(xml, expected, cfg, "down")
    assert result["status"] == "FAIL"
    assert set(result["mismatches"]) == {"m", "m_body"}


def test_current_request_is_required_instead_of_historic_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(execution.paths, "TASK_CONTEXT", None)
    with unittest.TestCase().assertRaisesRegex(PermissionError, "historic fallback"):
        execution._launch(["not-an-executable"], tmp_path, "compile", 180)


class PatchGroup:
    def __init__(self, test):
        self.test = test
    def setattr(self, obj, key, value):
        change = patch.object(obj, key, value)
        change.start()
        self.test.addCleanup(change.stop)
    def delenv(self, key, raising=False):
        change = patch.dict(execution.os.environ)
        change.start()
        execution.os.environ.pop(key, None)
        self.test.addCleanup(change.stop)


class B560ExecutionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name)
        self.monkeypatch = PatchGroup(self)
    def run_fixture(self):
        return owned_run(self.path, self.monkeypatch)
    def test_confirmed_mass(self):
        test_confirmation_mass_is_independent_and_body_decomposition_is_exact()
    def test_source_scope(self):
        test_no_confirmed_spec_or_edited_equations_are_rejected()
    def test_direction_settings(self):
        test_two_entry_settings_are_separate_and_model_annotations_are_unchanged()
    def test_process_and_mass_binding(self):
        test_both_entries_own_fresh_compile_and_simulation_and_correct_mass(self.run_fixture())
    def test_both_complete(self):
        test_down_zero_nose_count_is_correct_and_both_directions_complete(self.run_fixture())
    def test_display_coordinate(self):
        test_display_csv_uses_cumulative_coordinate_and_preserves_real_model_time(self.run_fixture())
    def test_mat_tamper(self):
        test_changed_new_evidence_never_retains_chain_pass(self.run_fixture(), 'up/result.mat')
    def test_log_tamper(self):
        test_changed_new_evidence_never_retains_chain_pass(self.run_fixture(), 'down/simulation.stdout.log')
    def test_xml_tamper(self):
        test_changed_new_evidence_never_retains_chain_pass(self.run_fixture(), 'up/model_init.xml')
    def test_mass_config_tamper(self):
        test_changed_new_evidence_never_retains_chain_pass(self.run_fixture(), 'mass-config.json')
    def test_display_csv_tamper(self):
        test_changed_new_evidence_never_retains_chain_pass(self.run_fixture(), 'model_res.csv')
    def test_direction_csv_tamper(self):
        test_changed_new_evidence_never_retains_chain_pass(self.run_fixture(), 'up/model_res.csv')
    def test_physical_stop(self):
        test_down_physical_stop_is_preserved_separately_from_up_completion(self.run_fixture())
    def test_old_mass_rejected(self):
        test_xml_cannot_substitute_the_old_mass_for_new_confirmed_mass(self.path)
    def test_current_authority_required(self):
        test_current_request_is_required_instead_of_historic_fallback(self.path, self.monkeypatch)
    def test_owned_launch_accounting_and_shared_deadline(self):
        events = []
        process = SimpleNamespace(pid=12345, communicate=lambda **kw:(b"done",b""), poll=lambda:0)
        self.monkeypatch.setattr(execution.paths, "ROOT", self.path)
        self.monkeypatch.setattr(execution.paths, "TASK_CONTEXT", dict(request_id="test_request"))
        self.monkeypatch.setattr(execution.paths, "require_time", lambda:None)
        self.monkeypatch.setattr(execution.paths, "remaining", lambda:12.)
        self.monkeypatch.setattr(execution.paths, "authorization", lambda:dict(timeouts_s=dict(simulation=30)))
        self.monkeypatch.setattr(execution.paths, "process_attempt", lambda kind, detail:events.append("reserve") or "attempt")
        self.monkeypatch.setattr(execution.paths, "mark_process_launched", lambda *a:events.append("launched"))
        self.monkeypatch.setattr(execution.paths, "finish_process", lambda *a:events.append("finished"))
        self.monkeypatch.setattr(execution, "emit_progress", lambda *a,**k:None)
        self.monkeypatch.setattr(execution.subprocess, "Popen", lambda *a,**k:process)
        with patch.dict(execution.os.environ, dict(V12_CASE_TASK_ID="test_task")):
            result = execution._launch(["TEST_ONLY"], self.path, "simulation", 100)
        self.assertEqual(events, ["reserve", "launched", "finished"])
        self.assertEqual(result["timeout_s"], 12.)
        self.assertTrue(execution._process_ok(result))
    def test_corrupt_mat_is_unknown_tool_evidence(self):
        spec = candidate()
        (self.path/"result.mat").write_bytes(b"")
        expected = execution.confirmed_expectations(spec)["up"]
        cfg = execution.source_settings(spec["artifact"]["modelica_source"], "up")
        result, trajectory = execution._inspect_direction(self.path, expected, cfg,
            dict(timed_out=False, returncode=1), "up")
        self.assertIsNone(trajectory)
        self.assertEqual(result["status"], "TOOL_RESULT_UNAVAILABLE")


class DirectionReadbackTests(unittest.TestCase):
    def test_partial_tool_failure_preserves_verified_direction_only(self):
        from week13.src import case_contact_review as review
        from week13.src.case_b560_plan import RULE_VERSION
        identity=dict(project_id='p',version_id='v000001',task_id='t',source_sha256='1'*64,
                      manifest_sha256='2'*64,spec_digest='3'*64)
        directions=dict(up=dict(task_status='PASS',evidence_status='PASS'),
                        down=dict(task_status='UNKNOWN',evidence_status='UNKNOWN'))
        bound=dict(schema=review.SCHEMA,rule_version=RULE_VERSION,
                   status='UNKNOWN',validity_status='UNKNOWN',task_status='UNKNOWN',
                   execution_evidence_status='UNKNOWN',completion_status='TOOL_EXECUTION_INCOMPLETE',
                   current_assessment=dict(directions=directions),
                   binding=dict(identity,csv_sha256='4'*64,rule_version=RULE_VERSION))
        record=dict(identity,state='failed',tool_status='TOOL_FAIL',task_status='UNKNOWN',
                    chain_status='BLOCKED_TOOL',current_contact_review=bound)
        result=review.current_summary(record)
        self.assertEqual(result['task_status'],'UNKNOWN')
        words,passed=review.task_conclusion(result)
        self.assertFalse(passed)
        self.assertIn('上楼通过，正向下楼未确定',words)
        altered=review.current_summary(dict(record,source_sha256='0'*64))
        self.assertNotIn('上楼通过',review.task_conclusion(altered)[0])


if __name__ == '__main__':
    unittest.main()
