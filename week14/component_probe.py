"""在共享工具账本中编译一次通用组件小工况，并读回同一可执行文件的一次运行。"""
import csv
from datetime import datetime, timezone
from hashlib import sha256
import math
import sys
import xml.etree.ElementTree as ET

if __package__:
    from . import component_budget as budget, design_tool_server as server, design_tools as tools
else:
    import component_budget as budget
    import design_tools as tools
    if str(tools.ROOT.parent) not in sys.path:
        sys.path.insert(0, str(tools.ROOT.parent))
    from week14 import design_tool_server as server


STOP = 0.1
INTERVALS = 100


def read_measurements(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        rows = list(reader)
    if not rows or not reader.fieldnames or len(set(reader.fieldnames)) != len(reader.fieldnames):
        raise ValueError("组件 CSV 空白或表头重复。")
    times = [float(row["time"]) for row in rows]
    if (not all(math.isfinite(t) for t in times) or
            any(b < a for a, b in zip(times, times[1:])) or abs(times[0]) > 1e-9 or abs(times[-1] - STOP) > 1e-9):
        raise ValueError("组件 CSV 时间不连续有序或未覆盖完整观察窗。")
    grid = {round(t * INTERVALS / STOP) for t in times
            if abs(t - round(t * INTERVALS / STOP) * STOP / INTERVALS) <= 1e-8}
    if not set(range(INTERVALS + 1)).issubset(grid):
        raise ValueError("组件 CSV 缺少规定的输出时刻。")
    variables = {v.get("name"): v for v in ET.parse(path.parent / "model_init.xml").iter("ScalarVariable")}
    checks = {}

    def check(name, t, expected, tolerance):
        index = min(range(len(times)), key=lambda i: abs(times[i] - t))
        column, sign = name, 1
        seen = set()
        while column not in rows[index]:
            var = variables.get(column)
            if var is None or column in seen:
                raise ValueError(f"组件结果缺少 {name}。")
            seen.add(column)
            if var.get("alias") in ("alias", "negatedAlias") and var.get("aliasVariable"):
                sign *= -1 if var.get("alias") == "negatedAlias" else 1
                column = var.get("aliasVariable")
                continue
            leaf = var.find("Real")
            if var.get("variability") in ("constant", "parameter") and leaf is not None and leaf.get("start") is not None:
                actual, source = sign * float(leaf.get("start")), "同版初始化XML常量或参数"
                break
            raise ValueError(f"组件结果中无法读回 {name} 的实际取值。")
        else:
            actual, source = sign * float(rows[index][column]), "组件仿真CSV"
        checks[f"{name}@{t:g}"] = {"column": column, "source": source, "time_s": times[index],
                                  "observed": actual, "expected": expected, "absolute_tolerance": tolerance,
                                  "pass": math.isfinite(actual) and abs(times[index]-t) <= 1e-8
                                  and abs(actual-expected) <= tolerance}

    for t, h in ((0, 0), (.010, .20), (.024, .31), (.030, .36), (.073, .31), (.077, .20), (.098, 0)):
        check("sampleX", t, .95 + 22*t, 1e-7)
        check("sampleHeight", t, h, 1e-7)
    at_start = {"floorForceZ": 23, "combinedForceX": -62, "combinedForceZ": 23, "cornerNormal": 73,
                "cornerContactX": 1, "cornerContactZ": .3, "cornerSlip": -.34, "cornerNormalSpeed": -.48,
                "cornerContactTorque": -3.65*math.tanh(3.4),
                "cornerContactPower": -35.04 - .34*36.5*math.tanh(3.4), "cornerDampingPower": 23.04,
                "cornerFrictionPower": .34*36.5*math.tanh(3.4), "cornerElasticEnergy": .3125}
    for name, expected in at_start.items():
        check(name, 0, expected, 1e-5)
    at_end = {"airX": 0, "airZ": 2.955, "airVZ": -.9, "airPitch": .004, "airPitchRate": .08,
              "airOmega": .4, "airForceX": 0, "airForceZ": 0, "airDriveWork": .048}
    for name, expected in at_end.items():
        check(name, STOP, expected, 1e-7)
    check("airEnergyResidual", STOP, 0, 1e-6)
    check("cornerEnergyResidual", STOP, 0, 1e-5)
    return {"rows": len(rows), "start": times[0], "stop": times[-1], "checks": checks}


def compile_probe(work, sources, deadline, permission):
    for filename, data in sources.items():
        (work / filename).write_bytes(data)
    script = f'''print("__V13_OMC__=" + getVersion() + "\\n");
lib := loadFile("V13Planar.mo", uses=false, allowWithin=false);
probe := loadFile("V13ComponentProbe.mo", uses=false, allowWithin=false);
print("__V13_LOADED__=" + String(lib and probe) + "\\n");
checked := checkModel(V13ComponentProbe);
print("__V13_CHECK__=" + checked + "\\n");
built := buildModel(V13ComponentProbe, startTime=0, stopTime={STOP}, numberOfIntervals={INTERVALS}, tolerance=1e-8, method="dassl", outputFormat="csv", fileNamePrefix="model");
print("__V13_EXE__=" + built[1] + "\\n");
print("__V13_ERRORS__=" + getErrorString() + "\\n");
'''
    (work / "probe.mos").write_text(script, encoding="ascii", newline="\n")
    process = server.run_external([str(tools.OMC), "probe.mos"], work, work, "compile",
                                  permission["编译超时秒"], deadline)
    result = {"status": process["status"], "process": process, "build_path": str(work)}
    if process["status"] != "PASS":
        return result
    log = (work / "compile.stdout.log").read_text(encoding="utf-8", errors="replace")
    exe = server.generated_executable(work, server.omc_marker(log, "__V13_EXE__"))
    check = server.omc_marker(log, "__V13_CHECK__")
    result.update(omc_version=server.omc_marker(log, "__V13_OMC__"), check_model=check,
                  loaded=server.omc_marker(log, "__V13_LOADED__"))
    if (exe is None or not (work / "model_init.xml").is_file() or result["loaded"] != "true"
            or not ("completed successfully" in check.lower() or check.lower() == "true")):
        result.update(status="FAIL", reason="组件未取得同次载入、模型检查和真实可执行文件。")
    else:
        result.update(executable=str(exe), executable_sha256=tools.digest_file(exe),
                      init_sha256=tools.digest_file(work / "model_init.xml"))
    return result


def simulate_probe(work, compiled, deadline, permission):
    exe = tools.inside(compiled["executable"], work)
    if (tools.digest_file(exe) != compiled["executable_sha256"] or
            tools.digest_file(work / "model_init.xml") != compiled["init_sha256"]):
        raise ValueError("组件可执行文件或初始化文件与同次编译回执不一致。")
    csv_path = work / "probe_res.csv"
    if csv_path.exists():
        raise ValueError("本次组件运行的位置已有轨迹。")
    process = server.run_external([str(exe), "-s=dassl", "-maxStepSize=0.001", "-r=" + csv_path.name], work, work, "simulate",
                                  permission["仿真超时秒"], deadline)
    result = {"status": process["status"], "process": process, "csv_path": str(csv_path)}
    if csv_path.is_file():
        result["csv_sha256"] = tools.digest_file(csv_path)
    if result["status"] == "PASS":
        try:
            result.update(read_measurements(csv_path))
            if not all(item["pass"] for item in result["checks"].values()):
                result.update(status="FAIL", reason="组件实测值与手算工况不符。")
        except (ValueError, KeyError, OSError, csv.Error) as exc:
            result.update(status="FAIL", reason=f"组件轨迹读回失败：{exc}")
    return result


def run_probe(project):
    project = tools.checked_project(project)
    permission = budget.grant(project)
    existing = budget.probe_results(project)
    if "simulate" in existing:
        if existing["simulate"][1]["status"] == "PASS":
            print("组件测试已通过并复用了原实测回执：", budget.probe_pass(project)["csv_path"])
            return 0
        print("已有组件仿真失败记录：", existing["simulate"][1].get("evidence_dir"))
        return 1
    deadline = budget.live_window(permission)
    authority, _, global_end = tools.tool_authority(project)
    deadline = min(deadline, global_end)
    sources = {name: (budget.MODULES / name).read_bytes() for name in ("V13Planar.mo", "V13ComponentProbe.mo")}
    library_sha, probe_sha = [sha256(data).hexdigest() for data in sources.values()]
    binding = sha256((library_sha + probe_sha).encode("ascii")).hexdigest()
    scope = budget.scope_sha(project, "component-probe")
    work = tools.inside(tools.build_root(project) / ("component-probe-" + binding[:16]), tools.ROOT)
    if not tools.OMC.is_file():
        raise ValueError("本机缺少已配置的 OpenModelica。")
    prior = None
    for operation in ("compile", "simulate"):
        if operation in existing:
            number, result = existing[operation]
            if result["source_binding_sha256"] != binding:
                raise ValueError("已登记的组件动作绑定了其他源码。")
        else:
            budget.live_window(permission)
            dependency = prior["attempt"] if prior else None
            with tools.ledger(project, create=True) as ledger:
                number = ledger.execute("SELECT count(*)+1 FROM attempts WHERE operation=?", (operation,)).fetchone()[0]
                reused = tools.claim(ledger, operation, number, binding, authority, scope, dependency, source_repair=True)
            if reused is not None:
                result = reused
            else:
                try:
                    if operation == "compile":
                        work.mkdir(parents=True, exist_ok=False)
                        result = compile_probe(work, sources, deadline, permission)
                    else:
                        result = simulate_probe(work, prior, deadline, permission)
                except (OSError, ValueError, KeyError) as exc:
                    result = {"status": "FAIL", "reason": str(exc)}
                result.update(operation=operation, attempt=number, dependency_attempt=dependency,
                              evidence_dir=str(work), source_binding_sha256=binding, library_sha256=library_sha,
                              probe_sha256=probe_sha, authority_sha256=scope, target="component-probe",
                              finished_utc=datetime.now(timezone.utc).isoformat())
                if work.is_dir():
                    server.save_json(work / (operation + ".result.json"), result)
                tools.finish(project, operation, number, result)
        print(f"组件 {operation} {result['status']}　{work}", flush=True)
        if result["status"] != "PASS":
            print(result.get("reason", "详见进程日志。"))
            return 1
        prior = result
    budget.probe_pass(project)
    return 0


def ensure_shared_probe(project) -> dict:
    """Verify or run the machine-level V13Planar component probe once and cache its evidence."""
    sources = {name: (budget.MODULES / name).read_bytes() for name in ("V13Planar.mo", "V13ComponentProbe.mo")}
    library_sha, probe_sha = [sha256(data).hexdigest() for data in sources.values()]
    binding = sha256((library_sha + probe_sha).encode("ascii")).hexdigest()
    cache_dir = tools.ROOT / "results" / "component-probe-cache" / ("probe-" + binding[:16])
    compile_json = cache_dir / "compile.result.json"
    sim_json = cache_dir / "simulate.result.json"

    def _valid_cached():
        if not (compile_json.is_file() and sim_json.is_file()):
            return None
        try:
            compiled = __import__("json").loads(compile_json.read_bytes())
            sim = __import__("json").loads(sim_json.read_bytes())
            if compiled.get("status") != "PASS" or sim.get("status") != "PASS":
                return None
            if (compiled.get("library_sha256") != library_sha or compiled.get("probe_sha256") != probe_sha
                    or sim.get("library_sha256") != library_sha or sim.get("probe_sha256") != probe_sha):
                return None
            if not sim.get("checks") or not all(c.get("pass") for c in sim["checks"].values()):
                return None
            for path, digest in (
                (cache_dir / "V13Planar.mo", library_sha),
                (cache_dir / "V13ComponentProbe.mo", probe_sha),
                (tools.inside(compiled["executable"], cache_dir), compiled["executable_sha256"]),
                (tools.inside(sim["csv_path"], cache_dir), sim["csv_sha256"]),
            ):
                if tools.digest_file(path) != digest:
                    return None
            return {
                "library_sha256": library_sha,
                "probe_sha256": probe_sha,
                "csv_sha256": sim["csv_sha256"],
                "probe_dir": str(cache_dir),
                "checks_passed": len(sim["checks"]),
                "reused": True,
            }
        except (OSError, ValueError, KeyError):
            return None

    cached = _valid_cached()
    if cached is not None:
        return cached

    if not tools.OMC.is_file():
        raise ValueError(f"本机缺少 OpenModelica（当前探测：{tools.OMC}），无法验证 V13Planar 组件库。")
    authority, _, deadline = tools.tool_authority(project)
    timeouts = {
        "编译超时秒": int(authority.get("编译超时秒", 600)),
        "仿真超时秒": int(authority.get("仿真超时秒", 600)),
    }
    if cache_dir.exists():
        import shutil
        shutil.rmtree(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    compiled = compile_probe(cache_dir, sources, deadline, timeouts)
    compiled.update(library_sha256=library_sha, probe_sha256=probe_sha,
                    finished_utc=datetime.now(timezone.utc).isoformat())
    server.save_json(compile_json, compiled)
    if compiled["status"] != "PASS":
        raise ValueError(f"V13Planar 组件库预验证编译失败：{compiled.get('reason', '详见编译日志')}")
    sim = simulate_probe(cache_dir, compiled, deadline, timeouts)
    sim.update(library_sha256=library_sha, probe_sha256=probe_sha,
               finished_utc=datetime.now(timezone.utc).isoformat())
    server.save_json(sim_json, sim)
    if sim["status"] != "PASS":
        raise ValueError(f"V13Planar 组件库预验证仿真失败：{sim.get('reason', '详见仿真日志')}")
    verified = _valid_cached()
    if verified is None:
        raise ValueError("V13Planar 组件库预验证证据核对失败。")
    verified["reused"] = False
    return verified


MULTIBODY_PROBE_VAR_FILTER = (
    "^(time|airX|airZ|airVZ|airPitch|airPitchRate|airOmegaCW|airDriveWork|airEnergyResidual|"
    "prisS|prisFDrive|prisStopPen|prisEnergyResidual|"
    "revPhi|revTauDrive|revStopTipPen|revEnergyResidual|"
    "seriesWheelX|seriesWheelZ|seriesKinErrX|seriesKinErrZ|seriesEnergyResidual)$"
)


def read_multibody_probe_measurements(path):
    """Read and validate V13MultiBodyProbe CSV against M1 analytical truth thresholds."""
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        raw_rows = list(reader)
    if not raw_rows or not reader.fieldnames or len(set(reader.fieldnames)) != len(reader.fieldnames):
        raise ValueError("多体组件探针 CSV 空白或表头重复。")
    rows = []
    for raw in raw_rows:
        rec = {}
        for k, v in raw.items():
            if k is None:
                continue
            val = float(v)
            if not math.isfinite(val):
                raise ValueError(f"多体组件探针 CSV 含非有限数值：{k}")
            rec[k.strip().strip('"')] = val
        rows.append(rec)
    times = [row["time"] for row in rows]
    if (any(b < a for a, b in zip(times, times[1:]))
            or abs(times[0]) > 1e-9 or abs(times[-1] - STOP) > 1e-9):
        raise ValueError("多体组件探针 CSV 时间不连续有序或未覆盖完整观察窗。")
    grid = {round(t * INTERVALS / STOP) for t in times
            if abs(t - round(t * INTERVALS / STOP) * STOP / INTERVALS) <= 1e-8}
    if not set(range(INTERVALS + 1)).issubset(grid):
        raise ValueError("多体组件探针 CSV 缺少规定的输出时刻。")

    required = (
        "airX", "airZ", "airVZ", "airPitch", "airPitchRate", "airOmegaCW",
        "airDriveWork", "airEnergyResidual",
        "prisS", "prisFDrive", "prisStopPen", "prisEnergyResidual",
        "revPhi", "revTauDrive", "revStopTipPen", "revEnergyResidual",
        "seriesWheelX", "seriesWheelZ", "seriesKinErrX", "seriesKinErrZ", "seriesEnergyResidual",
    )
    missing = [col for col in required if col not in rows[0]]
    if missing:
        raise ValueError(f"多体组件探针 CSV 缺少观测列：{', '.join(missing)}")

    last = rows[-1]
    max_kin_x = max(abs(r["seriesKinErrX"]) for r in rows)
    max_kin_z = max(abs(r["seriesKinErrZ"]) for r in rows)
    max_air_res = max(abs(r["airEnergyResidual"]) for r in rows)
    max_pris_res = max(abs(r["prisEnergyResidual"]) for r in rows)
    max_pris_pen = max(r["prisStopPen"] for r in rows)
    max_rev_res = max(abs(r["revEnergyResidual"]) for r in rows)
    max_rev_pen = max(r["revStopTipPen"] for r in rows)
    max_ser_res = max(abs(r["seriesEnergyResidual"]) for r in rows)

    def _entry(observed, expected, tol, passed):
        return {"observed": observed, "expected": expected, "absolute_tolerance": tol, "pass": bool(passed)}

    checks = {
        "airZ@0.1": _entry(last["airZ"], 2.955, 1e-7, abs(last["airZ"] - 2.955) < 1e-7),
        "airPitch@0.1": _entry(last["airPitch"], 0.004, 1e-7, abs(last["airPitch"] - 0.004) < 1e-7),
        "airOmegaCW@0.1": _entry(last["airOmegaCW"], 0.4, 1e-7, abs(last["airOmegaCW"] - 0.4) < 1e-7),
        "airDriveWork@0.1": _entry(last["airDriveWork"], 0.048, 1e-7, abs(last["airDriveWork"] - 0.048) < 1e-7),
        "airEnergyResidual_max": _entry(max_air_res, 0.0, 1e-6, max_air_res < 1e-6),
        "prisFDrive@0.1": _entry(last["prisFDrive"], -50.0, 1e-8, abs(last["prisFDrive"] + 50.0) < 1e-8),
        "prisStopPen_max": _entry(max_pris_pen, 1e-4, 2e-3, 0.0 < max_pris_pen < 2e-3),
        "prisEnergyResidual_max": _entry(max_pris_res, 0.0, 1e-5, max_pris_res < 1e-5),
        "revTauDrive@0.1": _entry(last["revTauDrive"], 30.0, 1e-8, abs(last["revTauDrive"] - 30.0) < 1e-8),
        "revStopTipPen_max": _entry(max_rev_pen, 1e-4, 2e-3, 0.0 < max_rev_pen < 2e-3),
        "revEnergyResidual_max": _entry(max_rev_res, 0.0, 1e-5, max_rev_res < 1e-5),
        "seriesKinErrX_max": _entry(max_kin_x, 0.0, 1e-10, max_kin_x < 1e-10),
        "seriesKinErrZ_max": _entry(max_kin_z, 0.0, 1e-10, max_kin_z < 1e-10),
        "seriesEnergyResidual_max": _entry(max_ser_res, 0.0, 1e-5, max_ser_res < 1e-5),
    }
    return {"rows": len(rows), "start": times[0], "stop": times[-1], "checks": checks}


def compile_multibody_probe(work, sources, deadline, permission):
    for filename, data in sources.items():
        (work / filename).write_bytes(data)
    script = f'''print("__V13_OMC__=" + getVersion() + "\\n");
setCommandLineOptions("--ignoreCommandLineOptionsAnnotation=true --ignoreSimulationFlagsAnnotation=true");
msl := loadModel(Modelica);
print("__V13_MSL__=" + getVersion(Modelica) + "\\n");
planar := loadFile("V13Planar.mo", uses=false, allowWithin=false);
mb := loadFile("V13MultiBody.mo", uses=false, allowWithin=false);
probe := loadFile("V13MultiBodyProbe.mo", uses=false, allowWithin=false);
print("__V13_LOADED__=" + String(msl and planar and mb and probe) + "\\n");
checked := checkModel(V13MultiBodyProbe);
print("__V13_CHECK__=" + checked + "\\n");
built := buildModel(V13MultiBodyProbe, startTime=0, stopTime={STOP}, numberOfIntervals={INTERVALS}, tolerance=1e-8, method="dassl", outputFormat="csv", fileNamePrefix="model", variableFilter="{MULTIBODY_PROBE_VAR_FILTER}");
print("__V13_EXE__=" + built[1] + "\\n");
print("__V13_ERRORS__=" + getErrorString() + "\\n");
print("__V13_ERRORS_END__\\n");
'''
    (work / "probe.mos").write_text(script, encoding="ascii", newline="\n")
    process = server.run_external([str(tools.OMC), "probe.mos"], work, work, "compile",
                                  permission["编译超时秒"], deadline)
    result = {"status": process["status"], "process": process, "build_path": str(work)}
    stdout_path = work / "compile.stdout.log"
    stderr_path = work / "compile.stderr.log"
    log = stdout_path.read_text(encoding="utf-8", errors="replace") if stdout_path.is_file() else ""
    stderr_log = stderr_path.read_text(encoding="utf-8", errors="replace") if stderr_path.is_file() else ""
    error_lines = server.extract_omc_errors(log, stderr_log)
    result["omc_errors"] = "\n".join(error_lines)
    result["omc_error_lines"] = error_lines
    if process["status"] != "PASS":
        return result
    exe = server.generated_executable(work, server.omc_marker(log, "__V13_EXE__"))
    check = server.omc_marker(log, "__V13_CHECK__")
    result.update(omc_version=server.omc_marker(log, "__V13_OMC__"),
                  msl_version=server.omc_marker(log, "__V13_MSL__"),
                  check_model=check, loaded=server.omc_marker(log, "__V13_LOADED__"))
    if (exe is None or not (work / "model_init.xml").is_file() or result["loaded"] != "true"
            or not ("completed successfully" in check.lower() or check.lower() == "true")):
        result.update(status="FAIL", reason="V13MultiBody 探针未取得同次载入、模型检查和真实可执行文件。")
    else:
        result.update(executable=str(exe), executable_sha256=tools.digest_file(exe),
                      init_sha256=tools.digest_file(work / "model_init.xml"))
    return result


def simulate_multibody_probe(work, compiled, deadline, permission):
    exe = tools.inside(compiled["executable"], work)
    if (tools.digest_file(exe) != compiled["executable_sha256"] or
            tools.digest_file(work / "model_init.xml") != compiled["init_sha256"]):
        raise ValueError("V13MultiBody 探针可执行文件或初始化文件与同次编译回执不一致。")
    csv_path = work / "probe_res.csv"
    if csv_path.exists():
        raise ValueError("本次多体探针运行的位置已有轨迹。")
    process = server.run_external([str(exe), "-s=dassl", "-maxStepSize=0.001", "-r=" + csv_path.name], work, work,
                                  "simulate", permission["仿真超时秒"], deadline)
    result = {"status": process["status"], "process": process, "csv_path": str(csv_path)}
    if csv_path.is_file():
        result["csv_sha256"] = tools.digest_file(csv_path)
    if result["status"] == "PASS":
        try:
            result.update(read_multibody_probe_measurements(csv_path))
            if not all(item["pass"] for item in result["checks"].values()):
                result.update(status="FAIL", reason="V13MultiBody 探针实测值与解析真值不符。")
        except (ValueError, KeyError, OSError, csv.Error) as exc:
            result.update(status="FAIL", reason=f"V13MultiBody 探针轨迹读回失败：{exc}")
    return result


def ensure_multibody_probe(project) -> dict:
    """Verify or run the machine-level V13MultiBody probe once and cache its evidence."""
    names = ("V13Planar.mo", "V13MultiBody.mo", "V13MultiBodyProbe.mo")
    sources = {name: (budget.MODULES / name).read_bytes() for name in names}
    planar_sha, mb_sha, probe_sha = [sha256(sources[name]).hexdigest() for name in names]
    binding = sha256((planar_sha + mb_sha + probe_sha).encode("ascii")).hexdigest()
    cache_dir = tools.ROOT / "results" / "component-probe-cache" / ("multibody-probe-" + binding[:16])
    compile_json = cache_dir / "compile.result.json"
    sim_json = cache_dir / "simulate.result.json"

    def _valid_cached():
        if not (compile_json.is_file() and sim_json.is_file()):
            return None
        try:
            compiled = __import__("json").loads(compile_json.read_bytes())
            sim = __import__("json").loads(sim_json.read_bytes())
            if compiled.get("status") != "PASS" or sim.get("status") != "PASS":
                return None
            for rec in (compiled, sim):
                if (rec.get("planar_library_sha256") != planar_sha
                        or rec.get("library_sha256") != mb_sha
                        or rec.get("probe_sha256") != probe_sha):
                    return None
            if not sim.get("checks") or not all(c.get("pass") for c in sim["checks"].values()):
                return None
            for path, digest in (
                (cache_dir / "V13Planar.mo", planar_sha),
                (cache_dir / "V13MultiBody.mo", mb_sha),
                (cache_dir / "V13MultiBodyProbe.mo", probe_sha),
                (tools.inside(compiled["executable"], cache_dir), compiled["executable_sha256"]),
                (tools.inside(sim["csv_path"], cache_dir), sim["csv_sha256"]),
            ):
                if tools.digest_file(path) != digest:
                    return None
            return {
                "planar_library_sha256": planar_sha,
                "library_sha256": mb_sha,
                "probe_sha256": probe_sha,
                "csv_sha256": sim["csv_sha256"],
                "probe_dir": str(cache_dir),
                "checks_passed": len(sim["checks"]),
                "reused": True,
            }
        except (OSError, ValueError, KeyError):
            return None

    cached = _valid_cached()
    if cached is not None:
        return cached

    if not tools.OMC.is_file():
        raise ValueError(f"本机缺少 OpenModelica（当前探测：{tools.OMC}），无法验证 V13MultiBody 组件库。")
    authority, _, deadline = tools.tool_authority(project)
    timeouts = {
        "编译超时秒": int(authority.get("编译超时秒", 600)),
        "仿真超时秒": int(authority.get("仿真超时秒", 600)),
    }
    if cache_dir.exists():
        import shutil
        shutil.rmtree(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    compiled = compile_multibody_probe(cache_dir, sources, deadline, timeouts)
    compiled.update(planar_library_sha256=planar_sha, library_sha256=mb_sha, probe_sha256=probe_sha,
                    finished_utc=datetime.now(timezone.utc).isoformat())
    server.save_json(compile_json, compiled)
    if compiled["status"] != "PASS":
        raise ValueError(f"V13MultiBody 组件库预验证编译失败：{compiled.get('reason', '详见编译日志')}")
    sim = simulate_multibody_probe(cache_dir, compiled, deadline, timeouts)
    sim.update(planar_library_sha256=planar_sha, library_sha256=mb_sha, probe_sha256=probe_sha,
               finished_utc=datetime.now(timezone.utc).isoformat())
    server.save_json(sim_json, sim)
    if sim["status"] != "PASS":
        raise ValueError(f"V13MultiBody 组件库预验证仿真失败：{sim.get('reason', '详见仿真日志')}")
    verified = _valid_cached()
    if verified is None:
        raise ValueError("V13MultiBody 组件库预验证证据核对失败。")
    verified["reused"] = False
    return verified
