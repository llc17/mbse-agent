"""Owned, confirmation-bound B560 Up/Down tools and independent MAT assessment.

Only the current request's process ledger is used. The manual case contributes
the pure MAT reader in b560_results, never its runner, receipt or old budget.
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import time
import xml.etree.ElementTree as ET

from . import case_paths as paths
from . import b560_results as evidence
from .case_progress import emit_progress
from .inherited import toolchain_original as inherited
from week9.src.modelica_tool import _terminate_process_tree

MODEL = "B560StairCar"
DIRECTIONS = ("up", "down")
READ_ERRORS = (ValueError, KeyError, OSError, IndexError, TypeError, UnicodeError, evidence.MatReadError)
COMMON = ("m", "m_body", "m_outer", "m_slider", "m_drive", "m_nose", "m_arm",
          "massResolved", "stepH", "stepD", "n_steps", "H_peak", "nReach", "nLocal",
          "nContact", "R_main", "R_nose", "a", "b", "pivot_x", "pivot_z", "core_z",
          "core_half_z", "body_com_x", "body_com_z", "I_body", "clearance", "enforceGuards")
PER_DIRECTION = ("scene", "x_start_up", "x_last_up", "x_start_down", "x_last_down",
                 "exit_line", "x0", "z0")


def sha(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def binding(path):
    path = Path(path).resolve()
    return dict(path=str(path), sha256=sha(path) if path.is_file() else None,
                bytes=path.stat().st_size if path.is_file() else None)


def save(path, value):
    return paths.save_json(path, value)


def _mismatches(expected, actual):
    return {key: dict(expected=value, actual=actual.get(key)) for key, value in expected.items()
            if key not in actual or actual[key] is None or not math.isfinite(actual[key])
            or not math.isclose(value, actual[key], rel_tol=0, abs_tol=1e-9)}


def confirmed_expectations(spec):
    """Confirm plan mass/H/D independently, then bind both fixed model entries."""
    from .case_b560_family import is_b560_source, modelica_parameters
    if not isinstance(spec, dict):
        raise ValueError("B560 requires the complete confirmed candidate")
    source = spec.get("artifact", {}).get("modelica_source", "")
    if not is_b560_source(source) or spec["artifact"].get("model_name") != MODEL:
        raise ValueError("source is outside the pinned B560 family")
    values = dict(modelica_parameters(source)[0])
    values.update(m_arm=values["m_outer"]+values["m_slider"], nReach=1., nLocal=3., nContact=12.)
    proposed = {}
    for name in ("m", "stepH", "stepD"):
        rows = [row for row in spec["design"]["parameters"] if row.get("name") == name]
        if len(rows) != 1 or type(rows[0].get("value")) not in (int, float) or not math.isfinite(rows[0]["value"]):
            raise ValueError("confirmed B560 plan parameter missing/ambiguous: " + name)
        proposed[name] = float(rows[0]["value"])
    mismatch = _mismatches(proposed, values)
    if mismatch:
        raise ValueError("confirmed plan/source mismatch: " + json.dumps(mismatch))
    expected = {name: float(values[name]) for name in COMMON}
    # m_body is the sole permitted mass edit; unchanged component masses are
    # pinned by is_b560_source, not invented from an empty-car assumption.
    target_body = proposed["m"] - sum(expected[k] for k in ("m_outer", "m_slider", "m_drive", "m_nose"))
    if target_body <= 0 or not math.isclose(expected["m_body"], target_body, abs_tol=1e-9, rel_tol=0):
        raise ValueError("confirmed total mass does not match body/component mass decomposition")
    expected.update(proposed, m_body=target_body)
    if expected["n_steps"] != 4 or any(not math.isfinite(v) for v in expected.values()):
        raise ValueError("B560 fixed four-step task or finite parameters differ")
    result = {}
    for way in DIRECTIONS:
        down = way == "down"
        last_up = 2 + 3 * expected["stepD"]
        start_down = 2 if down else last_up + 2
        result[way] = dict(expected, scene=2 if down else 1, x_start_up=2., x_last_up=last_up,
            x_start_down=start_down, x_last_down=start_down + 3 * expected["stepD"],
            exit_line=start_down + 3 * expected["stepD"] if down else last_up,
            x0=.8 if down else 0., z0=expected["R_main"] + (4 * expected["stepH"] if down else 0.))
    return result


def source_settings(source, way):
    """Each entry supplies its own experiment and solver/max-step annotation."""
    match = re.search(r"\bmodel\s+" + way.title() + r"\b(.*?)\bend\s+" + way.title() + r"\s*;", source, re.S)
    if match is None:
        raise ValueError("B560 direction model absent: " + way)
    body = match[1]
    experiments = re.findall(r"annotation\(experiment\(([^)]*)\)", body)
    flags = re.findall(r'__OpenModelica_simulationFlags\(s="([^"]+)",maxStepSize="([^"]+)",noEventEmit="\(\)"\)', body)
    if len(experiments) != 1 or len(flags) != 1:
        raise ValueError("B560 direction experiment/solver annotation ambiguous")
    experiment = dict(piece.strip().split("=", 1) for piece in experiments[0].split(","))
    settings = dict(start_time=float(experiment["StartTime"]), stop_time=float(experiment["StopTime"]),
        tolerance=float(experiment["Tolerance"]), output_interval_s=float(experiment["Interval"]),
        solver=flags[0][0], max_step_s=float(flags[0][1]), no_event_emit=True)
    fixed = dict(start_time=0., stop_time=300. if way == "up" else 100., tolerance=1e-6,
        output_interval_s=.005, solver="dassl", max_step_s=.002 if way == "up" else .0005, no_event_emit=True)
    if settings != fixed:
        raise ValueError("B560 direction observation or solver settings changed")
    settings["intervals"] = round(settings["stop_time"] / settings["output_interval_s"])
    settings["origin"] = "EXACT_DIRECTION_MODEL_EXPERIMENT_AND_SIMULATION_FLAGS"
    return settings


def _launch(command, cwd, kind, cap):
    """Same owned-process contract as the existing OMC tool, without CSV flags."""
    if paths.TASK_CONTEXT is None:
        raise PermissionError("B560 tools require a current request; historic fallback authority is forbidden")
    paths.require_time(); paths.inside_write(cwd)
    task = os.environ.get("V12_CASE_TASK_ID")
    if not task:
        raise ValueError("B560 tool launch requires the current owned task identity")
    timeout = min(float(cap), float(paths.authorization()["timeouts_s"][kind]), paths.remaining())
    if timeout <= 0:
        raise RuntimeError("shared hard deadline reached before B560 launch")
    record = dict(task_id=task, command=list(command), cwd=str(cwd), timeout_s=timeout,
        pid=None, returncode=None, timed_out=False, uncertain=False, cleanup_confirmed=True,
        launch_error=None, started_utc=paths.utc_now())
    attempt = paths.process_attempt(kind, record)
    record["attempt_id"] = attempt
    save(Path(cwd)/(kind+".command.json"), record)
    environment = dict(os.environ)
    environment["OPENMODELICAHOME"] = str(inherited._OMC.parent.parent)
    environment["PATH"] = os.pathsep.join((str(inherited._OMC.parent),
        str(inherited._OMC.parent.parent/"tools/msys/ucrt64/bin"), environment.get("PATH", "")))
    options = dict(cwd=str(cwd), env=environment, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if os.name == "nt":
        options["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        options["start_new_session"] = True
    begin = time.monotonic(); stdout = stderr = b""
    try:
        process = subprocess.Popen(command, **options)
    except OSError as exc:
        record["launch_error"] = str(exc)
    else:
        record["pid"] = process.pid
        paths.mark_process_launched(attempt, process.pid)
        save(Path(cwd)/(kind+".command.json"), record)
        emit_progress(kind, "正在真实编译B560方向模型。" if kind == "compile" else "正在真实运行B560方向仿真。", task_id=task)
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
            cleaned, error = _terminate_process_tree(process)
            try:
                stdout, stderr = process.communicate(timeout=5) if cleaned else (b"", b"")
            except subprocess.TimeoutExpired:
                cleaned = False
            record.update(timed_out=isinstance(exc, subprocess.TimeoutExpired),
                interrupted=isinstance(exc, KeyboardInterrupt), uncertain=not cleaned,
                cleanup_confirmed=cleaned, cleanup_error=error)
        record["returncode"] = process.poll()
    (Path(cwd)/(kind+".stdout.log")).write_bytes(stdout)
    (Path(cwd)/(kind+".stderr.log")).write_bytes(stderr)
    record.update(elapsed_s=time.monotonic()-begin, ended_utc=paths.utc_now(),
        stdout=binding(Path(cwd)/(kind+".stdout.log")), stderr=binding(Path(cwd)/(kind+".stderr.log")))
    save(Path(cwd)/(kind+".command.json"), record)
    paths.finish_process(attempt, record)
    return record


def _process_ok(record):
    return (record.get("returncode") == 0 and not record.get("launch_error")
        and record.get("timed_out") is False and record.get("uncertain") is False
        and record.get("cleanup_confirmed") is True)


def _compiled_readback(path, expected, settings, way):
    root = ET.parse(path).getroot(); values = {}; declared = set(); calculated = set()
    for node in root.iter("ScalarVariable"):
        name = node.get("name")
        if name in declared:
            raise ValueError("duplicate compiled variable: " + str(name))
        declared.add(name)
        if node.get("causality") == "calculatedParameter":
            calculated.add(name)
        child = next(iter(node), None)
        if child is not None and child.get("start") is not None:
            raw = child.get("start")
            try:
                numeric = float({"true": "1", "false": "0"}.get(raw, raw))
            except ValueError:
                continue
            if math.isfinite(numeric):
                values[name] = numeric
    node = root.find(".//DefaultExperiment")
    experiment = dict(node.attrib) if node is not None else {}
    settings_issues = []
    for key, target in dict(startTime=0., stopTime=settings["stop_time"],
        stepSize=settings["output_interval_s"], tolerance=settings["tolerance"]).items():
        try:
            okay = math.isclose(float(experiment[key]), target, rel_tol=0, abs_tol=1e-12)
        except (KeyError, ValueError, TypeError):
            okay = False
        if not okay:
            settings_issues.append(key)
    if (root.get("modelName") != MODEL+"."+way.title() or experiment.get("solver") != settings["solver"]
        or experiment.get("outputFormat") != "mat"):
        settings_issues.append("modelName/solver/outputFormat")
    direct = {key: value for key, value in expected.items() if key not in calculated}
    mismatch = _mismatches(direct, values)
    mismatch.update(_mismatches({key:value for key,value in expected.items() if key in values}, values))
    missing = sorted(set(expected)-declared)
    return dict(status="PASS" if not mismatch and not missing and not settings_issues else "FAIL",
        expected=expected, actual={key:values[key] for key in expected if key in values},
        mismatches=mismatch, missing=missing, settings_issues=settings_issues,
        calculated_parameters=sorted(calculated & set(expected)), compiled_default_experiment=experiment)


def _build_mos(way, settings, names):
    # Escaped array brackets are literal variable names in OMC's regex filter.
    selected = "^(" + "|".join(re.escape(name) for name in sorted(set(names))) + ")$"
    return f'''print("__V11_OMC_VERSION__=" + getVersion() + "\\n");
setCommandLineOptions("--tearingMethod=minimalTearing");
loadModel(Modelica);
print("__V11_MSL_VERSION__=" + getVersion(Modelica) + "\\n");
loadFile("model.mo");
print("__V11_CHECK_MODEL__=" + checkModel({MODEL}.{way.title()}) + "\\n");
b := buildModel({MODEL}.{way.title()}, startTime=0, stopTime={settings['stop_time']:.17g}, numberOfIntervals={settings['intervals']}, tolerance={settings['tolerance']:.17g}, method="{settings['solver']}", outputFormat="mat", fileNamePrefix="model", variableFilter={json.dumps(selected)});
print("__V11_BUILD_EXE__=" + b[1] + "\\n");
print("__V11_ERRORS__=" + getErrorString() + "\\n");
'''


def _simulation_command(exe, settings):
    return [str(exe), "-s="+settings["solver"], "-r=result.mat", "-noEventEmit", "-lv=LOG_STATS",
        "-maxStepSize="+format(settings["max_step_s"], ".17g")]


def _inspect_direction(run, expected, settings, process, way):
    text = "\n".join((run/name).read_text(encoding="utf8", errors="replace")
        for name in ("simulation.stdout.log", "simulation.stderr.log") if (run/name).is_file())
    log = evidence.identify_log(text); receipt = evidence.read_receipt(text)
    recovered = False; trajectory = None
    try:
        trajectory = evidence.Trajectory(run/"result.mat")
    except READ_ERRORS as exc:
        result = dict(read_error=str(exc), initial_runtime_receipt=receipt)
        try:
            trajectory = evidence.live_trajectory(run/"result.mat"); recovered = True
        except READ_ERRORS as partial:
            result["partial_read_error"] = str(partial)
    if trajectory is not None:
        try:
            result = evidence.inspect_result(trajectory, way, expected, receipt)
            result["recovered_complete_mat_columns_only"] = recovered
            result["first_all_exited_sample_s"] = evidence.first_time(trajectory.values("allExited") > .5, trajectory.time)
        except READ_ERRORS as exc:
            result = dict(read_error=str(exc), initial_runtime_receipt=receipt)
    meta = dict(direction=way, settings=dict(stopTime=settings["stop_time"]),
        process=dict(timeout=process.get("timed_out"), returncode=process.get("returncode")))
    status = evidence.outcome(meta, result, log)
    if status == "PASS" and recovered:
        status = "TOOL_UNCLOSED_MAT"
    if status == "PASS" and result["off_5ms_grid_samples"]:
        status = "TOOL_OUTPUT_GRID_MISMATCH"
    if trajectory is not None and way == "down" and "binding_mismatches" in result:
        wheels = result["first_main_wheel_step_completion_s"]; drops = result["first_main_wheel_center_drop_20mm_s"]
        result["front_before_rear_every_step"] = all(a is not None and b is not None and a < b
            for a,b in zip(wheels["2"], wheels["3"], strict=True))
        result["front_center_drop_precedes_rear"] = drops["2"] is not None and drops["3"] is not None and drops["2"] < drops["3"]
        fx = trajectory.values("actualFx[1]") if "actualFx[1]" in trajectory.variables else None
        result["max_abs_nose_fx_n"] = evidence.number(max(abs(fx))) if fx is not None else None
        if status == "PASS":
            if result["max_abs_nose_fx_n"] is None:
                status = "TOOL_EVIDENCE_INCOMPLETE"
            elif not result["front_before_rear_every_step"] or not result["front_center_drop_precedes_rear"] or result["max_abs_nose_fx_n"] > 1e-6:
                status = "PHYSICAL_DOWN_TASK_FAILED"
    params = result.get("parameter_readback", {})
    mismatch = _mismatches(expected, params)
    parameter = dict(status="PASS" if not mismatch else "UNKNOWN", expected=expected, actual=params,
        mismatches=mismatch, value_origins={name:("SAME_RUN_MAT" if name in result.get("parameter_readback_mat", {})
            else "SAME_RUN_INITIAL_STDOUT") for name in params},
        initial_runtime_receipt=receipt, mass_basis="CONFIRMED_PLAN_TOTAL_MINUS_PINNED_COMPONENT_MASSES")
    return dict(status=status, result=result, log=log, runtime_parameter_readback=parameter), trajectory


def _write_csv(path, trajectory, names, *, offset=0., direction=1, append=False):
    selected = sorted(set(names)-{"time", "model_time", "direction"})
    values = {name:trajectory.values(name) for name in selected if name in trajectory.variables}
    missing = sorted(set(selected)-set(values))
    if missing:
        raise ValueError("B560 requested CSV outputs absent from MAT: " + ",".join(missing))
    with path.open("a" if append else "w", encoding="utf8", newline="") as handle:
        writer = csv.writer(handle)
        if not append:
            writer.writerow(["time", "model_time", "direction", *selected])
        for i, t in enumerate(trajectory.time):
            writer.writerow([float(t)+offset, float(t), direction, *(float(values[name][i]) for name in selected)])


def _verify_csv_samples(path, trajectory, names, *, offset=0., direction=1, reader=None):
    """Compare every exported numeric sample to the bound MAT, without interpolation."""
    selected = sorted(set(names)-{"time", "model_time", "direction"})
    vectors = {name:trajectory.values(name) for name in selected}
    handle = None
    if reader is None:
        handle = Path(path).open(encoding="utf8", newline="")
        reader = csv.DictReader(handle)
    try:
        if reader.fieldnames != ["time", "model_time", "direction", *selected]:
            raise ValueError("B560 CSV columns differ from bound MAT export")
        for i, t in enumerate(trajectory.time):
            row = next(reader, None)
            target = dict(time=float(t)+offset, model_time=float(t), direction=float(direction),
                **{name:float(vectors[name][i]) for name in selected})
            if row is None or None in row or any(float(row[name]) != value for name,value in target.items()):
                raise ValueError("B560 display CSV sample differs from bound MAT")
        if handle is not None and next(reader, None) is not None:
            raise ValueError("B560 direction CSV has extra samples")
    finally:
        if handle is not None:
            handle.close()


def _finish(result, run):
    rows = list(result["directions"].values())
    result["compile"] = dict(status="PASS" if all(x["compile"]["status"] == "PASS" for x in rows) else "FAIL",
        check_model="PASS" if all(x["compile"].get("check_model") == "PASS" for x in rows) else "FAIL")
    result["simulation"] = dict(status="PASS" if all(x["simulation"]["status"] == "PASS" for x in rows) else "FAIL",
        physical_conclusion="not_made_by_process_status")
    result["runtime_parameter_readback"] = dict(status="PASS" if all(x["runtime_parameter_readback"].get("status") == "PASS" for x in rows) else "UNKNOWN",
        directions={way:row["runtime_parameter_readback"] for way,row in result["directions"].items()})
    save(run/"toolchain.json", result)
    return result


def execute_b560_model(source, model_name, out, stop, intervals=60000, simulation_timeout_s=1200, *, confirmed_spec=None):
    expected = confirmed_expectations(confirmed_spec)
    if model_name != MODEL or source != confirmed_spec["artifact"]["modelica_source"]:
        raise ValueError("executed B560 source/model differs from confirmation")
    settings = {way:source_settings(source, way) for way in DIRECTIONS}
    if stop != settings["up"]["stop_time"] or intervals != settings["up"]["intervals"]:
        raise ValueError("B560 top-level observation must match the Up entry; Down retains its independent experiment")
    if type(simulation_timeout_s) not in (float, int) or not math.isfinite(simulation_timeout_s) or simulation_timeout_s <= 0:
        raise ValueError("B560 simulation wall timeout must be positive and finite")
    run = paths.inside_write(out)
    if not str(run).isascii():
        raise ValueError("B560 compiler output path must be ASCII; Unicode linking failure is already known")
    if run.exists():
        raise FileExistsError("B560 tool output must be a new directory")
    run.mkdir()
    (run/"model.mo").write_text(source, encoding="utf8", newline="\n")
    save(run/"confirmed-spec.json", confirmed_spec)
    mass_configuration = dict(schema="v12-b560-confirmed-mass-configuration-1",
        total_mass_kg=expected["up"]["m"], body_mass_kg=expected["up"]["m_body"],
        component_masses_kg={key:expected["up"][key] for key in ("m_outer", "m_slider", "m_drive", "m_nose")},
        origin="CONFIRMED_PLAN_TOTAL_AND_EXACT_SOURCE_LOCKED_COMPONENT_DECOMPOSITION",
        plan_parameters=confirmed_spec["design"]["parameters"], selected_baseline=confirmed_spec.get("baseline_ref"),
        sources=confirmed_spec.get("sources", []), source=binding(run/"model.mo"),
        scope="MODEL_INPUT_PROVENANCE_NOT_MEASURED_EMPTY_VEHICLE_OR_HARDWARE_MASS_CERTIFICATION")
    save(run/"mass-config.json", mass_configuration)
    result = dict(run_directory=str(run), source_path=str(run/"model.mo"), model_name=model_name,
        source_sha256=sha(run/"model.mo"), source_evidence=binding(run/"model.mo"),
        actual_run_settings=dict(directions=settings), directions={}, toolchain_invocations=1,
        mass_configuration=binding(run/"mass-config.json"),
        display_csv=dict(path=str(run/"model_res.csv"), time_basis="CUMULATIVE_DISPLAY_COORDINATE",
            direction_values={"1":"up", "2":"down"}, model_time="Independent direction model time; no continuous Up/Down mission is claimed"))
    names = set(evidence.STATE) | set(COMMON) | set(PER_DIRECTION) | {"time", "actualFx[1]", "phase", "stowedReady", "stowedStarted", "stowedPhase", "bodyEntityDistance", "bodyDiagnosticGuard"}
    output_names = set(confirmed_spec["outputs"].values())
    names.update(output_names)
    unsafe_cleanup = False
    for index, way in enumerate(DIRECTIONS, 1):
        folder = run/way; folder.mkdir(); cfg = settings[way]
        row = dict(run_directory=str(folder), settings=cfg, compile=dict(status="NOT_RUN"),
            simulation=dict(status="NOT_RUN"), runtime_parameter_readback=dict(status="UNKNOWN"),
            status="NOT_RUN")
        result["directions"][way] = row
        if unsafe_cleanup:
            row["reason"] = "prior direction process cleanup is uncertain; further launch forbidden"
            continue
        (folder/"model.mo").write_bytes((run/"model.mo").read_bytes())
        (folder/"build.mos").write_text(_build_mos(way, cfg, names), encoding="utf8", newline="\n")
        process = _launch([str(inherited._OMC), "build.mos"], folder, "compile", paths.authorization()["timeouts_s"]["compile"])
        stdout = (folder/"compile.stdout.log").read_text(encoding="utf8", errors="replace")
        executable = inherited._resolve_generated(folder, inherited._marker(stdout, "__V11_BUILD_EXE__"))
        check_ok = _process_ok(process) and inherited._check_model_succeeded(inherited._marker(stdout, "__V11_CHECK_MODEL__"))
        xml = folder/"model_init.xml"
        try:
            compiled = _compiled_readback(xml, expected[way], cfg, way) if xml.is_file() else dict(status="UNKNOWN", issues=["init XML absent"])
        except (ET.ParseError, ValueError, TypeError) as exc:
            compiled = dict(status="UNKNOWN", issues=[str(exc)])
        compile_ok = check_ok and executable is not None and executable.is_file() and compiled["status"] == "PASS"
        row["compile"] = dict(status="PASS" if compile_ok else "FAIL", check_model="PASS" if check_ok else "FAIL",
            process=process, compiled_parameter_readback=compiled)
        row["status"] = "COMPILE_FAILED"
        runtime_files = {p.name:binding(p) for pattern in ("*.bin", "*_info.json", "*filter*.txt", "*.dll")
            for p in folder.glob(pattern) if p.is_file()}
        save(folder/"build.json", dict(source=binding(folder/"model.mo"), script=binding(folder/"build.mos"),
            executable=binding(executable) if executable else None, init_xml=binding(xml),
            runtime_files=runtime_files, process_receipt=binding(folder/"compile.command.json"), compiled_parameter_readback=compiled))
        unsafe_cleanup = bool(process.get("uncertain"))
        if not compile_ok:
            continue
        simulation = _launch(_simulation_command(executable, cfg), folder, "simulation", simulation_timeout_s)
        row.update(simulation=dict(status="FAIL", process=simulation))
        inspected, trajectory = _inspect_direction(folder, expected[way], cfg, simulation, way)
        row.update(inspected)
        tool_ok = (not simulation.get("uncertain") and not simulation.get("timed_out")
            and simulation.get("pid") is not None and not simulation.get("launch_error")
            and "binding_mismatches" in inspected["result"] and not inspected["result"]["binding_mismatches"]
            and not inspected["result"]["missing_key_trajectories"] and inspected["result"]["finite_key_samples"]
            and inspected["result"]["monotone_sample_time"] and not inspected["result"].get("recovered_complete_mat_columns_only")
            and not inspected["log"]["solver_error"]
            and (simulation.get("returncode") == 0 or bool(inspected["log"]["physical_assert_lines"]))
            and not inspected["status"].startswith(("TOOL_", "BINDING_", "PROCESS_", "NONFINITE")))
        row["simulation"]["status"] = "PASS" if tool_ok else "FAIL"
        manifest = dict(schema="v12-b560-owned-direction-run-1", direction=way, settings=cfg,
            confirmed_spec=binding(run/"confirmed-spec.json"), mass_configuration=binding(run/"mass-config.json"), source=binding(folder/"model.mo"),
            build=binding(folder/"build.json"), executable=binding(executable), init_xml=binding(xml),
            process_receipt=binding(folder/"simulation.command.json"), mat=binding(folder/"result.mat"),
            stdout=binding(folder/"simulation.stdout.log"), stderr=binding(folder/"simulation.stderr.log"))
        if trajectory is not None and not inspected["result"].get("read_error"):
            try:
                _write_csv(folder/"model_res.csv", trajectory, output_names | {"x", "z", "allExited", "stopReason"}, direction=index)
                # Only saved samples are copied; the display coordinate is not solver time.
                _write_csv(run/"model_res.csv", trajectory, output_names | {"x", "z", "allExited", "stopReason"},
                    offset=0. if way == "up" else settings["up"]["stop_time"]+.005, direction=index,
                    append=(run/"model_res.csv").is_file())
                manifest["csv"] = binding(folder/"model_res.csv")
            except READ_ERRORS as exc:
                row["simulation"].update(status="FAIL", csv_error=str(exc))
        save(folder/"run.json", manifest)
        row["run_manifest"] = binding(folder/"run.json")
        unsafe_cleanup = bool(simulation.get("uncertain"))
        _finish(result, run)
    return _finish(result, run)


def _verify_binding(record, root):
    if not isinstance(record, dict) or not record.get("sha256"):
        raise ValueError("B560 evidence file binding absent")
    path = Path(record["path"]).resolve()
    if not path.is_relative_to(root) or not path.is_file() or binding(path) != record:
        raise ValueError("B560 evidence file changed or escaped the current run: " + path.name)
    return path


def _verify_owned_process(record, root, kind):
    if (not record.get("attempt_id") or not record.get("task_id")
        or type(record.get("pid")) is not int or record["pid"] <= 0
        or record.get("uncertain") is not False or record.get("cleanup_confirmed") is not True
        or not 0 < record.get("timeout_s", 0) or Path(record.get("cwd", "")).resolve() != root):
        raise ValueError("B560 owned process identity/cleanup evidence is incomplete: " + kind)
    for key in ("stdout", "stderr"):
        _verify_binding(record[key], root)
    task = os.environ.get("V12_CASE_TASK_ID")
    if task and task != record["task_id"]:
        raise ValueError("B560 process belongs to another current task")


def verify_direction_evidence(spec, run, way):
    """Re-read new source/build/process/XML/MAT files without trusting PASS flags."""
    run = Path(run).resolve()
    if not run.is_relative_to(paths.ROOT.resolve()) or run.is_relative_to((paths.ROOT/"V12_old").resolve()):
        raise ValueError("B560 evidence is outside the current version")
    expected = confirmed_expectations(spec)[way]
    settings = source_settings(spec["artifact"]["modelica_source"], way)
    manifest = json.loads((run/"run.json").read_text(encoding="utf8"))
    if (manifest.get("schema") != "v12-b560-owned-direction-run-1" or manifest.get("direction") != way
        or manifest.get("settings") != settings):
        raise ValueError("B560 direction manifest contract differs")
    # The common confirmation file is one level above each independently built entry.
    spec_path = _verify_binding(manifest["confirmed_spec"], run.parent)
    if json.loads(spec_path.read_text(encoding="utf8")) != spec:
        raise ValueError("B560 run confirmation differs from assessed spec")
    mass_path = _verify_binding(manifest["mass_configuration"], run.parent)
    mass = json.loads(mass_path.read_text(encoding="utf8"))
    if (mass.get("total_mass_kg") != expected["m"] or mass.get("body_mass_kg") != expected["m_body"]
        or mass.get("sources") != spec.get("sources", []) or mass.get("plan_parameters") != spec["design"]["parameters"]):
        raise ValueError("B560 mass configuration source/confirmed values differ")
    for key in ("source", "build", "executable", "init_xml", "process_receipt", "mat", "stdout", "stderr"):
        _verify_binding(manifest[key], run)
    if Path(manifest["source"]["path"]).read_text(encoding="utf8") != spec["artifact"]["modelica_source"]:
        raise ValueError("B560 direction compiled a different source")
    build = json.loads(Path(manifest["build"]["path"]).read_text(encoding="utf8"))
    for key in ("source", "executable", "init_xml"):
        if build.get(key) != manifest[key]:
            raise ValueError("B560 compile/run binding conflict: " + key)
    for record in build.get("runtime_files", {}).values():
        _verify_binding(record, run)
    _verify_binding(build["script"], run)
    compile_path = _verify_binding(build["process_receipt"], run)
    compile_record = json.loads(compile_path.read_text(encoding="utf8"))
    simulation = json.loads(Path(manifest["process_receipt"]["path"]).read_text(encoding="utf8"))
    _verify_owned_process(compile_record, run, "compile")
    _verify_owned_process(simulation, run, "simulation")
    if compile_record["task_id"] != simulation["task_id"]:
        raise ValueError("B560 compile and simulation task identities differ")
    if compile_record["command"] != [str(inherited._OMC), "build.mos"] or not _process_ok(compile_record):
        raise ValueError("B560 compile command/process failed")
    expected_command = _simulation_command(Path(manifest["executable"]["path"]), settings)
    if simulation["command"] != expected_command:
        raise ValueError("B560 executable/solver/maxStep/result command differs")
    if (simulation["stdout"] != manifest["stdout"] or simulation["stderr"] != manifest["stderr"]):
        raise ValueError("B560 process and MAT-associated logs differ")
    stdout = Path(compile_record["stdout"]["path"]).read_text(encoding="utf8", errors="replace")
    if not inherited._check_model_succeeded(inherited._marker(stdout, "__V11_CHECK_MODEL__")):
        raise ValueError("actual B560 checkModel did not pass")
    executable = inherited._resolve_generated(run, inherited._marker(stdout, "__V11_BUILD_EXE__"))
    if executable is None or str(executable) != manifest["executable"]["path"]:
        raise ValueError("B560 build marker differs from the simulated executable")
    compiled = _compiled_readback(Path(manifest["init_xml"]["path"]), expected, settings, way)
    if compiled["status"] != "PASS":
        raise ValueError("B560 independently re-read XML parameters/settings differ")
    output_names = set(spec["outputs"].values())
    names = set(evidence.STATE) | set(COMMON) | set(PER_DIRECTION) | {"time", "actualFx[1]", "phase", "stowedReady", "stowedStarted", "stowedPhase", "bodyEntityDistance", "bodyDiagnosticGuard"} | output_names
    if Path(build["script"]["path"]).read_text(encoding="utf8") != _build_mos(way, settings, names):
        raise ValueError("B560 compiler script differs from exact confirmed tool contract")
    inspection, trajectory = _inspect_direction(run, expected, settings, simulation, way)
    if trajectory is not None and "csv" in manifest:
        csv_path = _verify_binding(manifest["csv"], run)
        _verify_csv_samples(csv_path, trajectory, output_names | {"x", "z", "allExited", "stopReason"}, direction=1 if way == "up" else 2)
    inspection["compiled_parameter_readback"] = compiled
    inspection["evidence_status"] = "PASS"
    inspection["process"] = simulation
    inspection["manifest"] = binding(run/"run.json")
    return inspection


def _direction_mission(inspection):
    status = inspection["status"]
    physical_failure = status.startswith("PHYSICAL_")
    unknown = status != "PASS" and not physical_failure
    result = inspection.get("result", {})
    return dict(task_status="UNKNOWN" if unknown else "FAIL" if physical_failure else "PASS",
        completion_status="DIRECTION_COMPLETE" if status == "PASS" else status,
        reason=status, evidence_status=inspection.get("evidence_status", "UNKNOWN"),
        validity_status="UNKNOWN" if unknown else "PASS",
        completed_step_counts=result.get("completed_step_counts"),
        allExited=result.get("final", {}).get("allExited"), stopReason=result.get("final", {}).get("stopReason"),
        first_complete_sample_s=result.get("first_complete_sample_s"),
        description="本方向独立初值和观察区间；下楼鼻轮计数0、前后主轮4/4是原任务定义。",
        independent_report=inspection)


def summarize_b560_execution(spec, tool_result, csv_path):
    """Report each physical disposition even when the other direction failed."""
    mission = dict(task_status="UNKNOWN", route_status="UNKNOWN", diagnostic_status="UNKNOWN",
        overall_summary="EVIDENCE_UNKNOWN", completion_status="UNKNOWN", validity_status="UNKNOWN",
        assessment_evidence_status="UNKNOWN", directions={}, scope="B560_SEPARATE_UP_DOWN_FOUR_STEP_DIAGNOSTIC",
        limitations=["二维有限接触/机构仿真；不代表实车认证。", "上下楼分别初始化，不是一次连续任务。",
            "只按本次真实结果判读新载荷；历史角点结果不作为本次工况通过的证据。"])
    outcome = dict(schema_version="v11-artifact-outcome-1", backend="model-artifact", tool_status="TOOL_FAIL",
        chain_status="BLOCKED_TOOL", task_status="UNKNOWN", vehicle_task_status="UNKNOWN",
        physical_acceptance_status="NOT_VERIFIED", physical_status="UNKNOWN", published_version_id=None,
        observations=[], tool_result=tool_result, mission_assessment=mission,
        runtime_parameter_readback=tool_result.get("runtime_parameter_readback", {}),
        task_scope=mission["scope"], completion_status="UNKNOWN")
    try:
        confirmed_expectations(spec)
        root = Path(tool_result["run_directory"]).resolve()
        if Path(csv_path).resolve() != root/"model_res.csv":
            raise ValueError("B560 assessed CSV differs from the worker output")
        if (root/"model.mo").read_text(encoding="utf8") != spec["artifact"]["modelica_source"]:
            raise ValueError("B560 top-level source differs from the confirmed source")
        if tool_result.get("source_sha256") != sha(root/"model.mo"):
            raise ValueError("B560 top-level source hash differs")
        for way in DIRECTIONS:
            try:
                inspection = verify_direction_evidence(spec, root/way, way)
            except READ_ERRORS + (ET.ParseError,) as exc:
                inspection = dict(status="TOOL_FAILURE", evidence_status="UNKNOWN", issues=[str(exc)])
            mission["directions"][way] = _direction_mission(inspection)
        directions = list(mission["directions"].values())
        evidence_ok = all(row["evidence_status"] == "PASS" for row in directions)
        known = all(row["task_status"] in ("PASS", "FAIL") for row in directions)
        tool_ok = evidence_ok and known and all(tool_result.get(key, {}).get("status") == "PASS" for key in ("compile", "simulation"))
        if not tool_ok:
            return outcome
        with Path(csv_path).open(encoding="utf8", newline="") as handle:
            reader = csv.DictReader(handle)
            for index, way in enumerate(DIRECTIONS, 1):
                _verify_csv_samples(csv_path, evidence.Trajectory(root/way/"result.mat"),
                    set(spec["outputs"].values()) | {"x", "z", "allExited", "stopReason"},
                    offset=0. if way == "up" else 300.005, direction=index, reader=reader)
            if next(reader, None) is not None:
                raise ValueError("B560 display CSV has extra samples")
        from .inherited.artifact_delivery import read_signals, SignalEvidenceError
        try:
            samples = read_signals(spec, csv_path)
        except SignalEvidenceError as exc:
            outcome.update(chain_status="OUTPUT_CONTRACT_MISMATCH" if exc.missing else "BLOCKED_EVIDENCE",
                evidence_issues=[str(exc)], output_mapping=exc.mapping)
            return outcome
        task = "PASS" if all(row["task_status"] == "PASS" for row in directions) else "FAIL"
        marker = "B560_BOTH_DIRECTIONS_COMPLETE" if task == "PASS" else "B560_DIRECTION_TASK_FAILED"
        mission.update(task_status=task, route_status=task, diagnostic_status="PASS", validity_status="PASS",
            assessment_evidence_status="PASS", completion_status=marker,
            overall_summary="TASK_COMPLETED" if task == "PASS" else "VALID_PHYSICAL_TASK_FAILURE")
        outcome.update(tool_status="PASS", chain_status="PASS", task_status=task, vehicle_task_status=task,
            route_status=task, diagnostic_status="PASS", completion_status=marker,
            overall_summary=mission["overall_summary"], output_mapping=samples["mapping"], output_contract_status="PASS")
        # Signal criteria apply to each independently initialized direction,
        # never solely to the final down row in the cumulative display CSV.
        signal_fail = False
        for way in DIRECTIONS:
            direction_samples = read_signals(spec, root/way/"model_res.csv")
            for criterion in spec.get("checks", []):
                value = direction_samples["series"][criterion["output"]][-1]
                passed = value >= criterion["threshold"] if criterion["kind"] == "final_ge" else value <= criterion["threshold"]
                signal_fail |= not passed
                outcome["observations"].append(dict(direction=way, output=criterion["output"], value=value,
                    criterion=criterion, status="PASS" if passed else "FAIL"))
        outcome["signal_check_status"] = "FAIL" if signal_fail else "PASS"
        if signal_fail:
            outcome.update(task_status="FAIL", vehicle_task_status="FAIL", completion_status="TASK_CHECK_FAILED")
    except READ_ERRORS + (ET.ParseError,) as exc:
        outcome["evidence_issues"] = [str(exc)]
    return outcome
