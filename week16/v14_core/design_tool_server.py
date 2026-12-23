"""Project-bound MCP tools for SysML syntax, OMC build/run and CSV readback."""

from datetime import datetime, timezone
import csv
from hashlib import sha256
from importlib import import_module
from importlib.metadata import version
from io import TextIOWrapper
import json
import math
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from uuid import uuid4
import xml.etree.ElementTree as ET

from . import design_tools as tools


def save_json(path, value):
    with path.open("x", encoding="utf-8", newline="\n") as handle:
        json.dump(value, handle, ensure_ascii=False, allow_nan=False, indent=2)
        handle.write("\n")


def modelica_values(source, names, *, integer_only=False):
    code = re.sub(r'"(?:\\.|[^"\\])*"|/\*[\s\S]*?\*/|//[^\r\n]*',
                  lambda match: " " * len(match[0]), source)
    if re.search(r"\bexternal\b|\bExternalObject\b|\bModelica\s*\.\s*Utilities\b", code):
        raise ValueError("当前模型范围只允许本地 Modelica 方程与标准数值模型。")
    values = {}
    for name in names:
        name_token = re.escape(name)
        declarations = re.findall(r"\bparameter\b[^;]*\b" + name_token + r"\b\s*(?:\([^;]*?\)\s*)?=\s*[^;]+;", code)
        pattern = rf"parameter\s+((?:Modelica\.Units\.SI\.)?\w+)\s+{name_token}\s*(?:\([^;]*?\)\s*)?=\s*({tools.NUMBER})\s*;"
        matches = [value for declaration in declarations if (value := re.fullmatch(pattern, declaration))]
        if len(declarations) == len(matches) == 1:
            kind, raw = matches[0].groups()
            if kind == "Integer" or not integer_only and (kind == "Real" or kind.startswith("Modelica.Units.SI.")):
                value = float(raw)
                if math.isfinite(value) and (kind != "Integer" or value.is_integer()):
                    values[name] = value
    return values


def parameter_mapping(modelica, sysml_structure, manifest, *, sysml_source=None):
    if sysml_source is not None:
        from .source_gate import check_three_way_evaluated_consistency, is_v14_sysml_source
        if is_v14_sysml_source(sysml_source):
            res = check_three_way_evaluated_consistency(
                sysml_source,
                derived_design=None,
                modelica_source=modelica,
                requirements=manifest,
            )
            return {
                "status": res["status"],
                "comparison_mode": "evaluated",
                "expected": manifest.get("parameters", {}),
                "modelica_literals": res.get("modelica_values", {}),
                "sysml_evaluated": res.get("sysml_values", {}),
                "evaluated_expressions": res.get("evaluated_expressions", {}),
                "derived_chassis_params": res.get("derived_chassis_params", {}),
                "missing_or_different": [m["parameter"] for m in res.get("mismatches", [])],
                "mismatches": res.get("mismatches", []),
                "issues": res.get("issues", []),
            }
    expected = manifest["parameters"]
    observed_modelica = modelica_values(modelica, expected)
    definitions = sysml_structure.part_definitions.get("System", ())
    if len(definitions) != 1 or sysml_structure.part_usages.count("system") != 1:
        raise ValueError("SysML 须声明唯一的 System 部件定义及 system 部件实例。")
    global_attributes = sysml_structure.attribute_values
    system_attributes = definitions[0].attribute_values
    mismatches = []
    observed_sysml = {}
    for name, expected_value in expected.items():
        occurrences = system_attributes.get(name, ())
        if len(occurrences) == 1 and len(global_attributes.get(name, ())) == 1 and math.isfinite(occurrences[0]):
            observed_sysml[name] = occurrences[0]
        if not (tools.same_number(observed_sysml.get(name), expected_value)
                and tools.same_number(observed_modelica.get(name), expected_value)):
            mismatches.append(name)
    return {"status": "FAIL" if mismatches else "PASS", "expected": expected,
            "modelica_literals": observed_modelica, "sysml_system_literals": observed_sysml,
            "missing_or_different": mismatches}


def inspect_sysml(source):
    started = time.monotonic()
    evidence = {"check_type": "sysml_syntax", "required": True, "issues": [], "status": "ERROR",
                "failure_kind": "infrastructure", "tool_name": "sysmlpy ANTLR parser",
                "started_at": datetime.now(timezone.utc).isoformat(),
                "evidence": {"parser_api": "sysmlpy.antlr_parser.parse"}}
    try:
        from sysmlpy.antlr_parser import SysMLSyntaxError, parse
        evidence["tool_version"] = version("sysmlpy")
    except ImportError as exc:
        evidence.update(issues=[str(exc)], failure_category="sysml_parser_unavailable",
                        duration_s=time.monotonic() - started)
        return evidence, None
    try:
        structure = source_structure(parse(source))
    except SysMLSyntaxError as exc:
        evidence.update(status="FAIL", failure_kind="content", failure_category="sysml_syntax_error", issues=[str(exc)])
        structure = None
    except (AttributeError, RuntimeError, TypeError, ValueError) as exc:
        evidence.update(failure_category="sysml_parser_or_tree_error", issues=[str(exc)])
        structure = None
    else:
        if structure.context_counts.get("PackageContext", 0) and (
            structure.context_counts.get("PartDefinitionContext", 0) or structure.context_counts.get("PartUsageContext", 0)
        ):
            evidence.update(status="PASS", failure_kind="none", failure_category="")
            evidence["evidence"]["context_counts"] = structure.context_counts
        else:
            evidence.update(status="FAIL", failure_kind="content", failure_category="sysml_minimum_structure_missing",
                            issues=["SysML 缺少包或部件。"])
    evidence["duration_s"] = time.monotonic() - started
    return evidence, structure


def source_structure(tree):
    """Read only the finite System literal mapping from the public parse tree."""
    pending = [(tree, None)]
    counts, definitions, global_attributes = {}, {}, {}
    usages = []
    while pending:
        node, attributes = pending.pop()
        kind = type(node).__name__
        counts[kind] = counts.get(kind, 0) + 1
        if kind == "PartDefinitionContext":
            name = re.match(r"partdef([A-Za-z_][A-Za-z0-9_]*)", node.getText())
            attributes = {} if name else None
            if name:
                definitions.setdefault(name[1], []).append(SimpleNamespace(attribute_values=attributes))
        elif kind == "PartUsageContext" and node.getText() == "partsystem:System;":
            usages.append("system")
        elif kind == "AttributeUsageContext":
            literal = re.fullmatch(rf"attribute([A-Za-z_][A-Za-z0-9_]*):(Real|Integer)=({tools.NUMBER});", node.getText())
            if literal:
                name, datatype, raw = literal.groups()
                value = float(raw)
                if datatype != "Integer" or value.is_integer():
                    global_attributes.setdefault(name, []).append(value)
                    if attributes is not None:
                        attributes.setdefault(name, []).append(value)
        pending.extend((node.getChild(index), attributes) for index in range(node.getChildCount()))
    return SimpleNamespace(context_counts=counts, part_definitions=definitions, part_usages=usages,
                           attribute_values=global_attributes)


def parse_worker(work):
    manifest = json.loads((work / "manifest.json").read_bytes())
    sysml = (work / "model.sysml").read_bytes()
    modelica = (work / "model.mo").read_bytes()
    if sha256(sysml).hexdigest() != manifest["sysml_sha256"] or sha256(modelica).hexdigest() != manifest["modelica_sha256"]:
        raise ValueError("解析工作副本摘要与生成源码不同。")
    sysml_text = sysml.decode("utf-8-sig")
    evidence, structure = inspect_sysml(sysml_text)
    result = {"status": evidence["status"], "sysml": evidence}
    if evidence["status"] == "PASS":
        try:
            mapping = parameter_mapping(
                modelica.decode("utf-8-sig"), structure, manifest, sysml_source=sysml_text
            )
        except ValueError as exc:
            mapping = {"status": "FAIL", "reason": str(exc)}
        result.update(status=mapping["status"], parameter_mapping=mapping)
    save_json(work / "parser-result.json", result)


def terminate_owned_process(process):
    if process.poll() is not None:
        return False, "根进程已退出，无法确认子进程树已清理。"
    try:
        if os.name == "nt":
            taskkill = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
            result = subprocess.run([str(taskkill), "/PID", str(process.pid), "/T", "/F"],
                                    stdin=subprocess.DEVNULL, capture_output=True, timeout=5,
                                    creationflags=subprocess.CREATE_NO_WINDOW)
            if result.returncode:
                raise OSError(f"taskkill 返回 {result.returncode}")
        else:
            os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=5)
    except (OSError, subprocess.TimeoutExpired) as exc:
        try:
            process.kill()
            process.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired) as root_exc:
            return False, f"{exc}；根进程清理也未得到确认：{root_exc}"
        return False, f"根进程已清理，子进程树清理未确认：{exc}"
    return True, ""


def run_external(command, cwd, logs, label, cap, deadline):
    started = time.monotonic()
    remaining = (deadline - datetime.now(timezone.utc)).total_seconds()
    if remaining <= 0:
        return {"status": "FAIL", "error": "启动前预算已到期。", "launched": False}
    env = dict(os.environ)
    env["PATH"] = str(tools.OMC.parent) + os.pathsep + env.get("PATH", "")
    # Keep native compiler scratch files in the owned ASCII working directory.
    env.update(TMP=str(logs), TEMP=str(logs))
    options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
    stdout_path, stderr_path = (logs / f"{label}.{stream}.log" for stream in ("stdout", "stderr"))
    result = {"status": "FAIL", "launched": False, "command": command, "cwd": str(cwd),
              "stdout": str(stdout_path), "stderr": str(stderr_path), "timeout_s": min(cap, remaining)}
    with stdout_path.open("xb") as stdout, stderr_path.open("xb") as stderr:
        if datetime.now(timezone.utc) >= deadline:
            result.update(error="启动前预算已到期。", duration_s=time.monotonic() - started)
            return result
        try:
            process = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                       stdout=stdout, stderr=stderr, **options)
        except OSError as exc:
            result.update(error=str(exc), duration_s=time.monotonic() - started)
            return result
        result.update(launched=True, pid=process.pid, launched_utc=datetime.now(timezone.utc).isoformat())
        try:
            save_json(logs / f"{label}.pid.json", result)
            remaining = (deadline - datetime.now(timezone.utc)).total_seconds()
            timeout = min(cap - (time.monotonic() - started), remaining)
            returncode = process.wait(timeout=max(0, timeout))
            result.update(status="PASS" if returncode == 0 else "FAIL", returncode=returncode, timed_out=False)
        except (subprocess.TimeoutExpired, KeyboardInterrupt, OSError) as exc:
            cleaned, cleanup_error = terminate_owned_process(process)
            result.update(status="FAIL" if cleaned else "UNKNOWN", returncode=process.poll(),
                          timed_out=isinstance(exc, subprocess.TimeoutExpired), error=type(exc).__name__,
                          cleanup_succeeded=cleaned, cleanup_error=cleanup_error)
        result["duration_s"] = time.monotonic() - started
    return result


def _is_multibody_component(manifest):
    comp = manifest.get("component_manifest") if isinstance(manifest, dict) else None
    return isinstance(comp, dict) and comp.get("library_kind") == "v13_multibody"


def _component_libraries(component):
    libraries = component.get("libraries")
    if isinstance(libraries, list) and libraries:
        result = []
        for entry in libraries:
            if not isinstance(entry, dict) or not isinstance(entry.get("filename"), str) or not isinstance(entry.get("sha256"), str):
                raise ValueError("component_manifest.libraries 条目格式无效。")
            filename = entry["filename"]
            if "/" in filename or "\\" in filename or not filename.endswith(".mo"):
                raise ValueError(f"component_manifest.libraries 文件名无效：{filename}")
            result.append((filename, entry["sha256"]))
        return result
    return [("V13Planar.mo", component["library_sha256"])]


def build_script(manifest):
    name = manifest["model_name"]
    variable_filter = output_filter(manifest)
    library = ""
    if "component_manifest" in manifest:
        comp = manifest["component_manifest"]
        if isinstance(comp.get("libraries"), list) and comp["libraries"]:
            lib_specs = _component_libraries(comp)
            lib_lines = []
            flags = []
            for idx, (filename, _) in enumerate(lib_specs):
                var = f"libraryLoaded_{idx}"
                flags.append(var)
                lib_lines.append(f'{var} := loadFile("{filename}", uses=false, allowWithin=false);')
                lib_lines.append(f'print("__V13_LIB_{idx}__=" + String({var}) + "\\n");')
            lib_lines.append(f'libraryLoaded := {" and ".join(flags)};')
            lib_lines.append('print("__V13_LIBRARY__=" + String(libraryLoaded) + "\\n");')
            library = "\n".join(lib_lines) + "\n"
        else:
            library = (
                'libraryLoaded := loadFile("V13Planar.mo", uses=false, allowWithin=false);\n'
                'print("__V13_LIBRARY__=" + String(libraryLoaded) + "\\n");\n'
            )
    return f'''print("__V13_OMC__=" + getVersion() + "\\n");
setCommandLineOptions("--ignoreCommandLineOptionsAnnotation=true --ignoreSimulationFlagsAnnotation=true");
standardLoaded := loadModel(Modelica);
print("__V13_MSL__=" + getVersion(Modelica) + "\\n");
{library}loadedFile := loadFile("model.mo", uses=false, allowWithin=false);
print("__V13_LOADED__=" + String(loadedFile) + "\\n");
check := checkModel({name});
print("__V13_CHECK__=" + check + "\\n");
build := buildModel({name}, startTime=0, stopTime={manifest['stop_time_s']:.17g}, numberOfIntervals={manifest['intervals']}, tolerance={manifest['tolerance']:.16g}, method="dassl", outputFormat="csv", fileNamePrefix="model", variableFilter="{variable_filter}");
print("__V13_EXE__=" + build[1] + "\\n");
print("__V13_ERRORS__=" + getErrorString() + "\\n");
print("__V13_ERRORS_END__\\n");
'''


def output_filter(manifest):
    if "component_manifest" in manifest:
        # Manifest validation admits only scalar identifiers, with no regex metacharacters.
        return "^(" + "|".join(tools.result_names(manifest)) + ")$"
    # Standalone generated models retain all self-defined physical columns without mutating manifest["outputs"].
    return ".*"


def omc_marker(log, name):
    matches = re.findall(rf"^{re.escape(name)}=([^\r\n]*)", log, flags=re.MULTILINE)
    return matches[0].strip() if len(matches) == 1 else ""


def extract_omc_errors(stdout_log: str, stderr_log: str = "") -> list[str]:
    """Extract full multi-line OMC diagnostics between __V13_ERRORS__= and __V13_ERRORS_END__."""
    stdout_text = (stdout_log or "").replace("\r\n", "\n").replace("\r", "\n")
    stderr_text = (stderr_log or "").replace("\r\n", "\n").replace("\r", "\n")
    lines: list[str] = []
    marker = re.search(r"(?m)^__V13_ERRORS__=", stdout_text)
    if marker is not None:
        tail = stdout_text[marker.end():]
        end_marker = re.search(r"(?m)^__V13_ERRORS_END__[ \t]*$", tail)
        if end_marker is None:
            end_marker = re.search(r"(?m)^__V13_[A-Z0-9_]+__=", tail)
        block = tail[:end_marker.start()] if end_marker is not None else tail
        for raw_line in block.splitlines():
            stripped = raw_line.strip()
            if stripped and stripped != "__V13_ERRORS_END__":
                lines.append(stripped)
    else:
        for raw_line in stdout_text.splitlines():
            stripped = raw_line.strip()
            if stripped and re.search(r"\b(?:Error|Warning|Notification):", stripped):
                lines.append(stripped)
    seen = set(lines)
    for raw_line in stderr_text.splitlines():
        stripped = raw_line.strip()
        if stripped and stripped not in seen:
            lines.append(stripped)
            seen.add(stripped)
    return lines


def _summarize_omc_errors(error_lines: list[str], *, max_lines: int = 5, max_chars: int = 1200) -> str:
    core = [line for line in error_lines if re.search(r"\berror:", line, re.I)]
    selected = (core or error_lines)[:max_lines]
    summary = " | ".join(selected)
    if len(summary) > max_chars:
        return summary[:max_chars - 3] + "..."
    return summary


def generated_executable(work, reported):
    if not reported:
        return None
    path = Path(reported.strip('"'))
    path = path if path.is_absolute() else work / path
    expected = work / ("model.exe" if os.name == "nt" else "model")
    if os.name == "nt" and not path.suffix:
        path = path.with_suffix(".exe")
    try:
        resolved = tools.inside(path, work)
    except (OSError, ValueError):
        return None
    return resolved if resolved == expected.resolve() and resolved.is_file() else None


def compiled_values(init, expected):
    return compiled_tree_values(ET.parse(init), expected)


def compiled_tree_values(xml, expected, *, structural_count=None, calculated_integers=None):
    actual = {}
    for variable in xml.iter("ScalarVariable"):
        name = variable.get("name")
        if name not in expected or variable.get("causality") == "calculatedParameter":
            continue
        element = next((child for child in variable if child.tag in {"Real", "Integer"}), None)
        if element is not None and element.get("start") is not None:
            actual[name] = float(element.attrib["start"])
    if structural_count is not None:
        actual["stepCount"] = structural_count
    if calculated_integers:
        for name, detail in calculated_integers.items():
            actual[name] = detail["value"]
    different = [name for name, value in actual.items() if not tools.same_number(value, expected[name])]
    missing = sorted(set(expected) - set(actual))
    report = {"status": "FAIL" if different else "UNKNOWN" if missing else "PASS",
              "expected": expected, "xml_start": {name: value for name, value in actual.items() if math.isfinite(value)},
              "different": different, "missing": missing}
    if calculated_integers:
        report["calculated_parameters"] = calculated_integers
    return report


def compiled_settings(init, manifest):
    return compiled_tree_settings(ET.parse(init), manifest)


def compiled_tree_settings(xml, manifest):
    experiment = xml.find(".//DefaultExperiment")
    attributes = {} if experiment is None else dict(experiment.attrib)
    expected = {"startTime": 0, "stopTime": manifest["stop_time_s"],
                "stepSize": manifest["output_interval_s"], "tolerance": manifest["tolerance"]}
    different = [key for key, value in expected.items()
                 if key in attributes and not tools.same_number(float(attributes[key]), value)]
    missing = sorted(expected.keys() - attributes.keys())
    return {"status": "FAIL" if different else "UNKNOWN" if missing else "PASS",
            "expected": expected, "xml_default_experiment": attributes, "different": different, "missing": missing}


def _component_structural_step_count(xml, source, expected):
    """Verify compiled structural stepCount for any valid V13Planar wrapper."""
    try:
        return structural_step_count(xml, source, expected)
    except ValueError:
        pass
    value = expected.get("stepCount")
    if not tools.finite(value) or value < 2 or value != int(value):
        return None
    steps = int(value)
    if modelica_values(source, {"stepCount"}, integer_only=True) != {"stepCount": steps}:
        return None
    fixed = {"variability": "parameter", "causality": "calculatedParameter", "isValueChangeable": "false",
             "alias": "noAlias", "classType": "iPar"}
    matches = [v for v in xml.iter("ScalarVariable") if v.get("name") == "stepCount"]
    if len(matches) != 1 or any(matches[0].get(k) != want for k, want in fixed.items()):
        return None
    children = list(matches[0])
    if len(children) != 1 or children[0].tag != "Integer" or children[0].get("fixed") != "true" or children[0].get("start") != str(steps):
        return None
    faces = 2 * steps
    face_idx = [int(m.group(1)) for v in xml.iter("ScalarVariable")
                if (m := re.search(r"\.terrainFaces\[([1-9][0-9]*)\]$", v.get("name", "")))]
    level_idx = [int(m.group(1)) for v in xml.iter("ScalarVariable")
                 if (m := re.search(r"\.terrainLevels\[([1-9][0-9]*)\]$", v.get("name", "")))]
    if sorted(face_idx) != list(range(1, faces + 1)) or sorted(level_idx) != list(range(1, faces + 2)):
        return None
    return {"stepCount": steps, "nFaces": faces, "integer_parameter_attributes": fixed,
            "compiled_dimensions": {"terrainFaces": faces, "terrainLevels": faces + 1}}


_STANDALONE_CALC_VARIABILITIES = frozenset({"parameter", "calculatedParameter", "fixed"})


def _standalone_structural_integer_parameters(xml, source, expected, missing):
    """Resolve missing standalone structural integer parameters from unique immutable calculatedParameter Integer nodes."""
    if not missing:
        return None
    for name in missing:
        exp_val = expected.get(name)
        if not tools.finite(exp_val) or not float(exp_val).is_integer():
            return None
    source_ints = modelica_values(source, missing, integer_only=True)
    if set(source_ints) != set(missing):
        return None
    resolved = {}
    source_mismatches = []
    for name in missing:
        matches = [v for v in xml.iter("ScalarVariable") if v.get("name") == name]
        if len(matches) != 1:
            return None
        variable = matches[0]
        if (variable.get("causality") != "calculatedParameter"
                or variable.get("variability") not in _STANDALONE_CALC_VARIABILITIES
                or variable.get("isValueChangeable") not in (None, "false")
                or variable.get("alias") not in (None, "noAlias")):
            return None
        children = list(variable)
        if len(children) != 1 or children[0].tag != "Integer":
            return None
        if children[0].get("fixed") not in (None, "true"):
            return None
        raw_start = children[0].get("start")
        if raw_start is None or not re.fullmatch(r"[+-]?\d+", raw_start.strip()):
            return None
        xml_int = int(raw_start.strip())
        if not tools.same_number(source_ints[name], expected[name]):
            source_mismatches.append(name)
        resolved[name] = {
            "value": xml_int,
            "source": "calculatedParameter",
            "variability": variable.get("variability"),
            "causality": variable.get("causality"),
            "isValueChangeable": variable.get("isValueChangeable"),
            "alias": variable.get("alias"),
            "fixed": children[0].get("fixed"),
            "modelica_literal": int(source_ints[name]),
        }
    return resolved, source_mismatches


def _multibody_evaluated_parameters(xml, source, manifest, missing):
    """Resolve immutable evaluated parameters for v13_multibody: structural Integers and Prismatic axisX/axisZ Reals."""
    if not missing:
        return None
    expected = manifest["parameters"]
    spec = manifest.get("multibody_spec") if isinstance(manifest, dict) else None
    prismatic_axis_keys = set()
    if isinstance(spec, dict):
        for m in spec.get("mechanisms", ()):
            if isinstance(m, dict) and m.get("type") == "直线伸缩" and isinstance(m.get("id"), str):
                prismatic_axis_keys.add(f"{m['id']}_axisX")
                prismatic_axis_keys.add(f"{m['id']}_axisZ")

    int_names = []
    axis_names = []
    for name in missing:
        exp_val = expected.get(name)
        if not tools.finite(exp_val):
            return None
        if name in prismatic_axis_keys:
            axis_names.append(name)
        elif float(exp_val).is_integer():
            int_names.append(name)
        else:
            return None

    resolved = {}
    source_mismatches = []

    if int_names:
        int_res = _standalone_structural_integer_parameters(xml, source, expected, int_names)
        if int_res is None:
            return None
        int_map, int_bad = int_res
        resolved.update(int_map)
        source_mismatches.extend(int_bad)

    if axis_names:
        source_reals = modelica_values(source, axis_names)
        if set(source_reals) != set(axis_names):
            return None
        for name in axis_names:
            matches = [v for v in xml.iter("ScalarVariable") if v.get("name") == name]
            if len(matches) != 1:
                return None
            variable = matches[0]
            if (variable.get("causality") != "calculatedParameter"
                    or variable.get("variability") not in _STANDALONE_CALC_VARIABILITIES
                    or variable.get("isValueChangeable") not in (None, "false")
                    or variable.get("alias") not in (None, "noAlias")):
                return None
            children = list(variable)
            if len(children) != 1 or children[0].tag != "Real":
                return None
            if children[0].get("fixed") not in (None, "true"):
                return None
            raw_start = children[0].get("start")
            if raw_start is None:
                return None
            try:
                xml_real = float(raw_start.strip())
            except ValueError:
                return None
            if not math.isfinite(xml_real):
                return None
            if not tools.same_number(source_reals[name], expected[name]):
                source_mismatches.append(name)
            resolved[name] = {
                "value": xml_real,
                "source": "calculatedParameter_prismatic_axis",
                "variability": variable.get("variability"),
                "causality": variable.get("causality"),
                "isValueChangeable": variable.get("isValueChangeable"),
                "alias": variable.get("alias"),
                "fixed": children[0].get("fixed"),
                "modelica_literal": float(source_reals[name]),
            }

    return resolved, source_mismatches


def _multibody_terrain_array_readback(xml, terrain_arrays):
    """Verify every compiled faces[1..nFaces] and levels[1..nFaces+1] literal start value in model_init.xml."""
    if not isinstance(terrain_arrays, dict):
        return {"status": "FAIL", "reason": "清单缺少 terrain_arrays 折线定义。", "different": [], "missing": [], "extra": []}
    n_faces = terrain_arrays.get("nFaces")
    expected_faces = terrain_arrays.get("faces")
    expected_levels = terrain_arrays.get("levels")
    if (type(n_faces) is not int or n_faces < 0
            or not isinstance(expected_faces, list) or not isinstance(expected_levels, list)
            or len(expected_faces) != n_faces or len(expected_levels) != n_faces + 1):
        return {"status": "FAIL", "reason": "terrain_arrays 维度无效。", "different": [], "missing": [], "extra": []}

    found_faces = {}
    found_levels = {}
    for variable in xml.iter("ScalarVariable"):
        name = variable.get("name", "")
        fm = re.fullmatch(r"faces\[([1-9][0-9]*)\]", name)
        if fm:
            found_faces.setdefault(int(fm.group(1)), []).append(variable)
            continue
        lm = re.fullmatch(r"levels\[([1-9][0-9]*)\]", name)
        if lm:
            found_levels.setdefault(int(lm.group(1)), []).append(variable)

    missing = []
    different = []
    extra = []
    xml_faces = {}
    xml_levels = {}

    for idx in sorted(found_faces):
        if idx > n_faces:
            extra.append(f"faces[{idx}]")
    for idx in sorted(found_levels):
        if idx > n_faces + 1:
            extra.append(f"levels[{idx}]")

    def _check_series(prefix, expected_list, found_map, target_map):
        for idx, exp_val in enumerate(expected_list, start=1):
            label = f"{prefix}[{idx}]"
            matches = found_map.get(idx, [])
            if len(matches) != 1:
                missing.append(label)
                continue
            var = matches[0]
            if var.get("causality") == "calculatedParameter":
                missing.append(label)
                continue
            leaf = next((child for child in var if child.tag in {"Real", "Integer"}), None)
            if leaf is None or leaf.get("start") is None:
                missing.append(label)
                continue
            try:
                actual = float(leaf.attrib["start"])
            except ValueError:
                different.append(label)
                continue
            if not math.isfinite(actual) or not math.isclose(actual, float(exp_val), rel_tol=1e-9, abs_tol=1e-9):
                different.append(label)
                continue
            target_map[label] = actual

    _check_series("faces", expected_faces, found_faces, xml_faces)
    _check_series("levels", expected_levels, found_levels, xml_levels)
    status = "FAIL" if (different or extra) else ("UNKNOWN" if missing else "PASS")
    return {
        "status": status,
        "nFaces": n_faces,
        "faces_checked": len(xml_faces),
        "levels_checked": len(xml_levels),
        "different": different,
        "missing": missing,
        "extra": extra,
    }


def compile_model(work, contents, manifest, cap, deadline):
    (work / "model.mo").write_bytes(contents["modelica"])
    component = manifest.get("component_manifest")
    is_multibody = _is_multibody_component(manifest)
    lib_specs = _component_libraries(component) if component is not None else []
    if component is not None:
        lib_contents = contents.get("libraries")
        for filename, expected_sha in lib_specs:
            if isinstance(lib_contents, dict) and filename in lib_contents:
                library = lib_contents[filename]
            elif filename == "V13Planar.mo" and "library" in contents:
                library = contents["library"]
            else:
                raise ValueError(f"编译工作副本缺少组件库字节：{filename}")
            if sha256(library).hexdigest() != expected_sha:
                raise ValueError(f"编译工作副本的组件库摘要不符：{filename}")
            (work / filename).write_bytes(library)
    (work / "build.mos").write_text(build_script(manifest), encoding="ascii", newline="\n")
    process = run_external([str(tools.OMC), "build.mos"], work, work, "compile", cap, deadline)
    result = {"status": process["status"], "process": process, "build_path": str(work),
              "build_settings": {key: manifest[key] for key in tools.SETTINGS}, "variable_filter": output_filter(manifest)}
    stdout_path = work / "compile.stdout.log"
    stderr_path = work / "compile.stderr.log"
    log = stdout_path.read_text(encoding="utf-8", errors="replace") if stdout_path.is_file() else ""
    stderr_log = stderr_path.read_text(encoding="utf-8", errors="replace") if stderr_path.is_file() else ""
    error_lines = extract_omc_errors(log, stderr_log)
    result["omc_errors"] = "\n".join(error_lines)
    result["omc_error_lines"] = error_lines
    if process["status"] != "PASS":
        if error_lines:
            result["reason"] = f"OpenModelica 编译进程失败：{_summarize_omc_errors(error_lines)}"
        return result
    check_text = omc_marker(log, "__V13_CHECK__")
    check_ok = check_text.lower() == "true" or "completed successfully" in check_text.lower()
    result.update(omc_version=omc_marker(log, "__V13_OMC__"), msl_version=omc_marker(log, "__V13_MSL__"),
                  model_loaded=omc_marker(log, "__V13_LOADED__"), check_model=check_text)
    all_libs_loaded = True
    if component is not None:
        result.update(library_loaded=omc_marker(log, "__V13_LIBRARY__"),
                      library_sha256=component["library_sha256"],
                      build_script_sha256=tools.digest_file(work / "build.mos"))
        if isinstance(component.get("libraries"), list) and component["libraries"]:
            libs_loaded = {
                filename: omc_marker(log, f"__V13_LIB_{idx}__")
                for idx, (filename, _) in enumerate(lib_specs)
            }
            result["libraries"] = component["libraries"]
            result["libraries_loaded"] = libs_loaded
            all_libs_loaded = all(val.lower() == "true" for val in libs_loaded.values())
    executable = generated_executable(work, omc_marker(log, "__V13_EXE__"))
    init = work / "model_init.xml"
    if (result["model_loaded"].lower() != "true"
            or (component is not None and (result["library_loaded"].lower() != "true" or not all_libs_loaded))
            or not check_ok or executable is None
            or init.is_symlink() or not init.is_file()):
        reason = "缺少 loadFile/checkModel/buildModel 的同次通过证据。"
        if error_lines:
            reason = f"{reason} OMC 报错：{_summarize_omc_errors(error_lines)}"
        result.update(status="FAIL", build="FAIL", reason=reason)
        return result
    result.update(build="PASS", executable=str(executable), executable_sha256=tools.digest_file(executable),
                  init_sha256=tools.digest_file(init), source_sha256=manifest["modelica_sha256"])
    for key, validator, value in (("compiled_parameter_readback", compiled_values, manifest["parameters"]),
                                  ("compiled_settings_readback", compiled_settings, manifest)):
        try:
            result[key] = validator(init, value)
        except (OSError, ValueError, ET.ParseError) as exc:
            result[key] = {"status": "UNKNOWN", "reason": str(exc)}
        if result[key]["status"] == "FAIL":
            result["status"] = "FAIL"
    param_rb = result.get("compiled_parameter_readback", {})
    if is_multibody:
        try:
            xml_tree = ET.parse(init)
            if (param_rb.get("status") == "UNKNOWN"
                    and param_rb.get("missing") and not param_rb.get("different")):
                mb_eval = _multibody_evaluated_parameters(
                    xml_tree, contents["modelica"].decode("utf-8-sig"), manifest, param_rb["missing"]
                )
                if mb_eval is not None:
                    resolved, source_mismatches = mb_eval
                    updated = compiled_tree_values(
                        xml_tree, manifest["parameters"], calculated_integers=resolved
                    )
                    if source_mismatches:
                        updated["status"] = "FAIL"
                        updated["different"] = sorted(set(updated["different"]) | set(source_mismatches))
                    result["compiled_parameter_readback"] = updated
                    if updated["status"] == "PASS":
                        result["structural_parameter"] = resolved
                    elif updated["status"] == "FAIL":
                        result["status"] = "FAIL"
            terrain_rb = _multibody_terrain_array_readback(xml_tree, manifest.get("terrain_arrays"))
            result["compiled_terrain_readback"] = terrain_rb
        except (OSError, ValueError, ET.ParseError) as exc:
            result["compiled_terrain_readback"] = {"status": "FAIL", "reason": str(exc), "different": [], "missing": [], "extra": []}
        if compiled_readback_status(result) != "PASS":
            failed_parts = [
                k for k in ("compiled_parameter_readback", "compiled_settings_readback", "compiled_terrain_readback")
                if result.get(k, {}).get("status") != "PASS"
            ]
            result["status"] = "FAIL"
            result["reason"] = f"多体编译后反查未全部通过：{', '.join(failed_parts)}。"
    elif (component is not None and param_rb.get("status") == "UNKNOWN"
            and param_rb.get("missing") == ["stepCount"] and not param_rb.get("different")):
        try:
            xml_tree = ET.parse(init)
            structural = _component_structural_step_count(
                xml_tree, contents["modelica"].decode("utf-8-sig"), manifest["parameters"]
            )
            if structural is not None:
                result["compiled_parameter_readback"] = compiled_tree_values(
                    xml_tree, manifest["parameters"], structural_count=structural["stepCount"]
                )
                result["structural_parameter"] = structural
        except (OSError, ValueError, ET.ParseError):
            pass
    elif (component is None and param_rb.get("status") == "UNKNOWN"
          and param_rb.get("missing") and not param_rb.get("different")):
        try:
            xml_tree = ET.parse(init)
            standalone = _standalone_structural_integer_parameters(
                xml_tree, contents["modelica"].decode("utf-8-sig"), manifest["parameters"], param_rb["missing"]
            )
            if standalone is not None:
                resolved, source_mismatches = standalone
                updated = compiled_tree_values(
                    xml_tree, manifest["parameters"], calculated_integers=resolved
                )
                if source_mismatches:
                    updated["status"] = "FAIL"
                    updated["different"] = sorted(set(updated["different"]) | set(source_mismatches))
                result["compiled_parameter_readback"] = updated
                if updated["status"] == "PASS":
                    result["structural_parameter"] = resolved
                elif updated["status"] == "FAIL":
                    result["status"] = "FAIL"
        except (OSError, ValueError, ET.ParseError):
            pass
    return result


def check_build(project, compiled, manifest):
    build = tools.inside(compiled["build_path"], tools.build_root(project))
    exe = tools.inside(compiled["executable"], build)
    expected = [(exe, compiled["executable_sha256"]), (build / "model_init.xml", compiled["init_sha256"]),
                (build / "model.mo", manifest["modelica_sha256"])]
    if "component_manifest" in manifest:
        comp = manifest["component_manifest"]
        library_sha = comp["library_sha256"]
        lib_specs = _component_libraries(comp)
        if (compiled.get("library_sha256") != library_sha or compiled.get("library_loaded", "").lower() != "true"
                or compiled.get("build_settings") != {key: manifest[key] for key in tools.SETTINGS}
                or compiled.get("variable_filter") != output_filter(manifest)):
            raise ValueError("编译回执未绑定成功加载的组件库、仿真设置或观测。")
        if isinstance(comp.get("libraries"), list) and comp["libraries"]:
            libs_loaded = compiled.get("libraries_loaded")
            if (compiled.get("libraries") != comp["libraries"]
                    or not isinstance(libs_loaded, dict)
                    or len(libs_loaded) != len(lib_specs)
                    or any(str(libs_loaded.get(fname, "")).lower() != "true" for fname, _ in lib_specs)):
                raise ValueError("编译回执未绑定全部多体组件库加载状态。")
        for filename, digest in lib_specs:
            expected.append((build / filename, digest))
        expected.append((build / "build.mos", compiled["build_script_sha256"]))
    for path, digest in expected:
        if tools.digest_file(tools.inside(path, build)) != digest:
            raise ValueError(f"同版编译产物摘要发生变化：{path.name}")
    return build, exe


def compiled_readback_status(compiled):
    keys = ["compiled_parameter_readback", "compiled_settings_readback"]
    if "compiled_terrain_readback" in compiled:
        keys.append("compiled_terrain_readback")
    statuses = {compiled.get(key, {}).get("status") for key in keys}
    if "FAIL" in statuses:
        return "FAIL"
    return "PASS" if statuses == {"PASS"} else "UNKNOWN"


def structural_step_count(xml, source, expected):
    value = expected.get("stepCount")
    if not tools.finite(value) or value < 2 or value != int(value):
        raise ValueError("确认规格缺少有效的整数阶数。")
    steps = int(value)
    faces = 2 * steps
    matches = {name: [] for name in ("stepCount", "nFaces")}
    sizes = {"rises": steps, "upperGaps": steps - 1, "mirrorRises": faces + 1, "mirrorFaceXs": faces}
    indices = {name: [] for name in sizes}
    for variable in xml.iter("ScalarVariable"):
        name = variable.get("name", "")
        if name in matches:
            matches[name].append(variable)
        base, bracket, suffix = name.partition("[")
        if bracket and base in indices:
            if not re.fullmatch(r"[1-9][0-9]*\]", suffix):
                raise ValueError(f"编译初始化 XML 的 {base} 下标格式不符。")
            indices[base].append(int(suffix[:-1]))
    if modelica_values(source, {"stepCount"}, integer_only=True) != {"stepCount": steps}:
        raise ValueError("同版 Modelica 中缺少与确认规格一致的 stepCount 整数参数声明。")
    fixed = {"variability": "parameter", "causality": "calculatedParameter", "isValueChangeable": "false",
             "alias": "noAlias", "classType": "iPar"}
    for name, value in (("stepCount", steps), ("nFaces", faces)):
        variables = matches[name]
        if len(variables) != 1 or any(variables[0].get(key) != want for key, want in fixed.items()):
            raise ValueError(f"编译初始化 XML 缺少唯一的固定非别名整数参数 {name}。")
        children = list(variables[0])
        if len(children) != 1 or children[0].tag != "Integer" or children[0].get("fixed") != "true" or children[0].get("start") != str(value):
            raise ValueError(f"编译初始化 XML 的 {name} 缺少固定值 {value}。")
    if any(sorted(indices[name]) != list(range(1, count + 1)) for name, count in sizes.items()):
        raise ValueError("编译初始化 XML 的四组地形数组缺少完整连续下标。")
    return {"stepCount": steps, "nFaces": faces, "integer_parameter_attributes": fixed, "compiled_dimensions": sizes}


def simulate_model(work, build, executable, attempt, manifest, cap, deadline):
    csv_path = build / f"run-{attempt:02d}_res.csv"
    if csv_path.exists() or csv_path.is_symlink():
        raise ValueError("该次仿真的 CSV 路径已存在。")
    flag = f"-maxStepSize={manifest['max_step_s']:.16g}"
    command = [str(executable), "-s=dassl", flag, "-r=" + csv_path.name]
    process = run_external(command, build, work, "simulation", cap, deadline)
    result = {"status": process["status"], "process": process, "csv_path": str(csv_path), "solver": "dassl",
              "max_step_s": manifest["max_step_s"], "max_step_runtime_argument": flag,
              "runtime_settings_pid": process.get("pid")}
    if process["status"] != "UNKNOWN" and process["launched"] and csv_path.is_file() and csv_path.stat().st_size:
        result["csv_sha256"] = tools.digest_file(tools.inside(csv_path, build))
    elif process["status"] == "PASS":
        result.update(status="FAIL", reason="仿真进程退出后未取得同次 CSV。")
    return result


def read_csv(path, expected_digest, manifest, *, asym2=False):
    required = tools.result_names(manifest)
    row_count, event_rows = 0, 0
    first, last = {}, {}
    grid = set()
    interval = manifest.get("output_interval_s")
    with path.open("rb") as raw:
        if tools.sha256_file(raw) != expected_digest:
            raise ValueError("CSV 摘要与同次运行回执不同。")
        raw.seek(0)
        data = csv.reader(TextIOWrapper(raw, encoding="utf-8-sig", newline=""), strict=True)
        names = [name.strip() for name in next(data, [])]
        if len(names) != len(set(names)) or not set(required).issubset(names):
            raise ValueError("CSV 表头重复或缺少必需列：" + ", ".join(sorted(set(required) - set(names))))
        indices = {name: names.index(name) for name in required}
        for line, row in enumerate(data, start=2):
            if len(row) != len(names):
                raise ValueError(f"CSV 第 {line} 行列数与表头不同。")
            values = {}
            for name, index in indices.items():
                raw_value = row[index].strip()
                try:
                    value = tools.observed_value(name, raw_value)
                except ValueError as exc:
                    raise ValueError(f"CSV 第 {line} 行的 {name} 无效。{exc}") from exc
                if asym2 and name in {"supportStepFront", "supportStepRear"} and (not value.is_integer() or not 0 <= value <= 20):
                    raise ValueError(f"CSV 第 {line} 行的 {name} 不在 0..20 的级号范围。")
                values[name] = value
            if {"noseFrontHeight", "zNose", "zFront"}.issubset(values) and not tools.same_number(
                values["noseFrontHeight"], values["zNose"] - values["zFront"]
            ):
                raise ValueError(f"CSV 第 {line} 行高度差与轮心坐标不一致。")
            if not row_count:
                first = values
            elif values["time"] < last["time"]:
                raise ValueError(f"CSV 第 {line} 行时间倒退。")
            elif values["time"] == last["time"]:
                event_rows += 1
            last = values
            row_count += 1
            if interval:
                index = round(values["time"] / interval)
                if 0 <= index <= manifest["intervals"] and abs(values["time"] - index * interval) <= interval * 1e-6:
                    grid.add(index)
    covered = row_count >= 2 and abs(first["time"]) <= 1e-9 and abs(last["time"] - manifest["stop_time_s"]) <= 1e-7
    result = {"status": "PASS" if covered else "FAIL", "rows": row_count, "additional_same_time_rows": event_rows,
              "validated_columns": list(required), "start": first.get("time"), "stop": last.get("time"),
              "first": first, "last": last, "csv_sha256": expected_digest, "csv_path": str(path)}
    if not covered:
        result["reason"] = "CSV 缺少覆盖整个观察窗的数据。"
    if interval:
        result["output_grid"] = {"interval_s": interval, "observed_points": len(grid),
                                 "expected_points": manifest["intervals"] + 1}
    return result


def confirmed_mapping(project, manifest, *, check_current):
    design_id = manifest["design_sha256"]
    mapping = tools.inside(project / "生成条件" / design_id / "映射要求.json", project)
    raw = mapping.read_bytes()
    requirements = json.loads(raw)
    expected = manifest["parameters"]
    parameters = requirements.get("parameters")
    if (requirements.get("design_sha256") != design_id or requirements.get("outputs") != manifest["outputs"]
            or not isinstance(parameters, dict) or set(parameters) != set(expected)
            or any(not tools.same_number(parameters[name], value) for name, value in expected.items())
            or any(not tools.same_number(requirements.get(key), manifest[key]) for key in tools.SETTINGS)):
        raise ValueError("清单参数、关键观测信号或仿真设置与已确认设计的映射要求不一致。")
    candidate = None
    if check_current:
        # V13 CLI siblings use script imports. The MCP server itself uses module imports.
        if str(tools.ROOT) not in sys.path:
            sys.path.insert(0, str(tools.ROOT))
        from .design_review import load_confirmed_design
        confirmed = load_confirmed_design(project, design_id)
        candidate = confirmed["设计版本"]["整车候选"]
        if "mapping_schema" in requirements or "mapping_schema" in manifest:
            from .design_generation import mapping_requirements
            from .multibody_schema import SERVO_GAIN_POLICY_LEGACY
            policy = (
                requirements.get("servo_gain_policy") or SERVO_GAIN_POLICY_LEGACY
                if requirements.get("mapping_schema") == "confirmed_multibody_v1"
                else None
            )
            _, rebuilt = mapping_requirements(
                project, design_id, confirmed["设计版本"], servo_gain_policy=policy
            )
            if (
                requirements != rebuilt
                or any(manifest.get(key) != value for key, value in rebuilt.items())
                or ("servo_gain_policy" in manifest) != ("servo_gain_policy" in rebuilt)
            ):
                raise ValueError("源码清单的自动映射与已确认的规格、原始任务或求解设置不一致。")
    return sha256(raw).hexdigest(), candidate


def check_source_repair(project, manifest, contents, candidate, grant):
    design = manifest["design_sha256"]
    failed = manifest.get("failed_manifest_sha256")
    if (design, failed) != (grant["设计SHA256"], grant["失败清单SHA256"]):
        raise ValueError("源码清单与补充授权的确认设计或失败清单不符。")
    languages = {"sysml": "SysML源码纠错", "modelica": "Modelica源码纠错"}
    actions = manifest.get("source_actions")
    if (not isinstance(actions, dict) or set(actions) != set(languages)
            or any(not isinstance(slot, str) or not re.fullmatch(r"后续-[0-9]{2}", slot)
                   for slot in actions.values())
            or actions["sysml"] >= actions["modelica"]):
        raise ValueError("双源码清单须绑定按序完成的两次产品纠错动作。")
    from .design_followup import read_response
    from .design_runtime import strict_json
    from .source_gate import check_source
    from .source_repair import extract_source

    receipts = {}
    for language, action in languages.items():
        slot = tools.inside(project / "执行记录" / actions[language], project)
        meta = strict_json(tools.inside(slot / "启动.json", slot).read_bytes())
        allocation = meta.get("执行授权") if isinstance(meta, dict) else None
        if (not isinstance(allocation, dict) or meta.get("动作") != action or allocation.get("动作") != action
                or meta.get("共享预算编号") != grant["共享预算编号"]
                or allocation.get("补充授权") != grant):
            raise ValueError(f"{language} 启动回执与补充授权不符。")
        payload = tools.inside(slot / "出站请求.json", slot).read_bytes()
        request_sha = sha256(payload).hexdigest()
        request = strict_json(payload)
        messages = request.get("messages") if isinstance(request, dict) else None
        if (meta.get("请求SHA256") != request_sha or allocation.get("请求SHA256") != request_sha
                or not isinstance(messages, list) or not messages or request.get("model") != grant["模型"]):
            raise ValueError(f"{language} 产品请求正文或摘要与启动回执不符。")
        message = messages[-1]
        if not isinstance(message, dict) or message.get("role") != "user" or not isinstance(message.get("content"), str):
            raise ValueError(f"{language} 产品请求缺少绑定消息。")
        binding = strict_json(message["content"])
        if (not isinstance(binding, dict) or binding.get("design_sha256") != design
                or binding.get("failed_manifest_sha256") != failed):
            raise ValueError(f"{language} 产品请求与确认设计或失败清单不符。")
        for receipt in ("HTTP.json", "原始回复.json"):
            tools.inside(slot / "响应" / receipt, slot)
        raw = read_response(slot, request_sha)
        if extract_source(raw, language) != contents[language]:
            raise ValueError(f"{language} 文件与产品原始回执中的源码不一致。")
        report = check_source(language, contents[language].decode("utf-8"), manifest, candidate)
        if report["status"] != "PASS":
            raise ValueError(f"{language} 修订源码未通过内容检查。{' '.join(report.get('issues', [])[:4])}")
        receipts[language] = {"slot": slot.name, "request_sha256": request_sha,
                              "response_sha256": sha256(raw).hexdigest(), "source_sha256": manifest[f"{language}_sha256"],
                              "static_status": report["status"]}
    return receipts


def action_path(project, operation, attempt, source_key):
    root = tools.inside(tools.build_root(project), tools.ROOT)
    return tools.inside(root / f"{operation}-{attempt:02d}-{source_key[:16]}", root)


def run_parser(work, project, attempt, source_key, contents, manifest, deadline, *, cap, manifest_raw=None):
    for key, path in (("modelica", "model.mo"), ("sysml", "model.sysml")):
        (work / path).write_bytes(contents[key])
    if manifest_raw is None:
        save_json(work / "manifest.json", manifest)
    else:
        (work / "manifest.json").write_bytes(manifest_raw)
    command = [sys.executable, "-X", "utf8", "-B", "-m", "v14_core.design_tool_server", str(project),
               "--parse-worker", str(attempt), source_key]
    # Native temp files stay in the work directory. PYTHONPATH is not required for the server.
    process = run_external(command, tools.ROOT.parent, work, "parse", cap, deadline)
    result = {"status": process["status"], "process": process}
    if process["status"] == "PASS":
        parser_result = work / "parser-result.json"
        result.update(json.loads(parser_result.read_bytes()), parser_result_path=str(parser_result),
                      parser_result_sha256=tools.digest_file(parser_result))
    return result


def owned_parse(project, attempt, source_key):
    vehicle = tools.vehicle_authority(project)
    authority, authority_sha, deadline = vehicle or tools.tool_authority(project)
    valid_slot = (attempt in vehicle_attempts(authority_sha, "parse") if vehicle is not None
                  else 1 <= attempt <= authority["解析次数"])
    if not tools.DIGEST.fullmatch(source_key) or not valid_slot:
        raise ValueError("无效的解析动作绑定。")
    if vehicle is not None:
        tools.check_vehicle_source(authority, authority_sha, source_key)
    work = action_path(project, "parse", attempt, source_key)
    raw = tools.inside(work / "manifest.json", work).read_bytes()
    manifest = json.loads(raw)
    if vehicle is not None:
        manifest_sha = sha256(raw).hexdigest()
        tools.check_vehicle_binding(authority, manifest, manifest_sha)
        mapping_sha, _ = confirmed_mapping(project, manifest, check_current=True)
        if sha256((manifest_sha + mapping_sha).encode("ascii")).hexdigest() != source_key:
            raise ValueError("解析工作副本的清单或参数映射与领取记录不符。")
    elif "component_manifest" in manifest and manifest["component_manifest"].get("authority_mode") != "shared_budget":
        from .component_budget import grant, live_window, scope_sha
        live_window(grant(project))
        authority_sha = scope_sha(project, "component-vehicle")
    else:
        repair = tools.source_repair_authority(project, authority, deadline)
        if repair is not None:
            _, authority_sha, _, _ = repair
    with tools.ledger(project) as connection:
        record = connection.execute("""SELECT result FROM attempts WHERE operation='parse' AND number=?
            AND source_sha256=? AND authority_sha256=?""", (attempt, source_key, authority_sha)).fetchone()
    if record != (None,):
        raise ValueError("解析工作进程须由同源有效工具动作启动。")
    if vehicle is not None and datetime.now(timezone.utc) >= deadline:
        raise ValueError("解析工作进程启动前同版整车工具窗口已关闭。")
    (work / "worker-claimed").touch(exist_ok=False)
    parse_worker(work)


def vehicle_attempts(authority_sha, operation):
    first = tools.vehicle_slots(authority_sha)[operation]
    return (first, first + 1) if authority_sha == tools.VEHICLE_IMPORT_SHA else (first,)


def require_current_receipt(result, operation, attempt, source_key, authority_sha, manifest_sha, dependency):
    if (not tools.vehicle_result_matches(result, operation, attempt, source_key, authority_sha, dependency)
            or result.get("manifest_sha256") != manifest_sha):
        raise ValueError("工具证据的清单、授权或依赖序号与本轮绑定不符。")


def vehicle_compile_result(project, connection, source_key, manifest, manifest_sha, compile_attempt, *, save=False):
    """Read a compile receipt and verify any supplemental readback without editing the receipt."""
    vehicle = tools.vehicle_authority(project, readback=True)
    if vehicle is None or vehicle[1] != tools.VEHICLE_IMPORT_SHA:
        raise ValueError("编译读回只适用于已批准的 Asym2 导入语法复验。")
    authority, authority_sha, _ = vehicle
    tools.check_vehicle_binding(authority, manifest, manifest_sha)
    tools.check_vehicle_source(authority, authority_sha, source_key)
    row = connection.execute("SELECT dependency, result FROM attempts WHERE operation='compile' AND number=? "
                             "AND source_sha256=? AND authority_sha256=?",
                             (compile_attempt, source_key, authority_sha)).fetchone()
    if row is None or row[1] is None:
        raise ValueError("所选源码缺少本轮已结束的 compile 证据。")
    parse_attempt, ledger_raw = row
    compiled = json.loads(ledger_raw)
    if parse_attempt not in vehicle_attempts(authority_sha, "parse"):
        raise ValueError("编译回执缺少本轮解析依赖。")
    require_current_receipt(compiled, "compile", compile_attempt, source_key, authority_sha, manifest_sha, parse_attempt)
    if compiled["status"] == "PASS" and compiled_readback_status(compiled) == "PASS":
        return compiled, None
    process = compiled.get("process", {})
    parameters = compiled.get("compiled_parameter_readback", {})
    expected = manifest["parameters"]
    if (compile_attempt != tools.VEHICLE_IMPORT_SLOTS["compile"] or parse_attempt != tools.VEHICLE_IMPORT_SLOTS["parse"]
            or compiled["status"] != "UNKNOWN" or compiled.get("build") != "PASS"
            or compiled.get("model_loaded") != "true" or not compiled.get("finished_utc")
            or process.get("status") != "PASS" or process.get("launched") is not True
            or process.get("returncode") != 0 or process.get("timed_out") is not False
            or parameters.get("status") != "UNKNOWN" or parameters.get("missing") != ["stepCount"]
            or parameters.get("different") != [] or parameters.get("expected") != expected or len(expected) != 35
            or compiled.get("compiled_settings_readback", {}).get("status") != "PASS"):
        raise ValueError("编译参数及仿真设置读回须全部通过，只有已成功编译的 stepCount 单项缺读允许复核。")
    parsed = tools.prior_result(connection, "parse", source_key, parse_attempt, authority_sha=authority_sha)
    require_current_receipt(parsed, "parse", parse_attempt, source_key, authority_sha, manifest_sha, None)
    if parsed.get("sysml", {}).get("status") != "PASS" or parsed.get("parameter_mapping", {}).get("status") != "PASS":
        raise ValueError("编译读回须绑定已通过语法和参数映射的同版解析。")
    build = action_path(project, "compile", compile_attempt, source_key)
    raw_receipt = tools.inside(build / "tool-result.json", build).read_bytes()
    if (json.loads(raw_receipt) != compiled or compiled.get("evidence_dir") != str(build)
            or compiled.get("component_manifest") != manifest["component_manifest"]
            or compiled.get("source_sha256") != manifest["modelica_sha256"]):
        raise ValueError("原编译文件、账本回执或同版源码证据不一致。")
    if check_build(project, compiled, manifest)[0] != build:
        raise ValueError("原编译产物目录与绑定回执不一致。")
    init, source = (tools.inside(build / name, build).read_bytes() for name in ("model_init.xml", "model.mo"))
    if sha256(init).hexdigest() != compiled["init_sha256"] or sha256(source).hexdigest() != compiled["source_sha256"]:
        raise ValueError("编译初始化 XML 或同版 Modelica 的读取摘要发生变化。")
    xml = ET.fromstring(init)
    structural = structural_step_count(xml, source.decode("utf-8-sig"), expected)
    reread_parameters = compiled_tree_values(xml, expected, structural_count=structural["stepCount"])
    reread_settings = compiled_tree_settings(xml, manifest)
    reread = {"compiled_parameter_readback": reread_parameters, "compiled_settings_readback": reread_settings}
    other_parameters = dict(reread_parameters["xml_start"])
    other_parameters.pop("stepCount")
    if (compiled_readback_status(reread) != "PASS" or other_parameters != parameters.get("xml_start")
            or reread_settings != compiled["compiled_settings_readback"]):
        raise ValueError("同次编译的 35 项参数和仿真设置未在补充读回中全部通过。")
    path = tools.inside(build / "compile-readback-step-count.json", build)
    evidence = {"operation": "compile_readback", "status": "PASS", "original_status": "UNKNOWN",
                "compile_attempt": compile_attempt, "parse_attempt": parse_attempt, "authority_sha256": authority_sha,
                "source_binding_sha256": source_key, "manifest_sha256": manifest_sha, "evidence_path": str(path),
                "original_receipt_sha256": sha256(raw_receipt).hexdigest(),
                "ledger_result_sha256": sha256(ledger_raw.encode("utf-8")).hexdigest(),
                "init_sha256": compiled["init_sha256"], "executable_sha256": compiled["executable_sha256"],
                "modelica_sha256": compiled["source_sha256"], "structural_parameter": structural, **reread}
    if save and not path.exists():
        with TemporaryDirectory(dir=build) as temporary:
            staged = Path(temporary) / path.name
            save_json(staged, evidence)
            try:
                path.hardlink_to(staged)
            except FileExistsError:
                pass
    if not path.is_file():
        raise ValueError("缺少已经保存的同次编译补充读回文件。")
    saved = path.read_bytes()
    if saved != (json.dumps(evidence, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode("utf-8"):
        raise ValueError("已保存的编译补充读回与当前复核证据不符。")
    return {**compiled, **reread, "status": "PASS", "raw_status": "UNKNOWN"}, {
        **evidence, "evidence_sha256": sha256(saved).hexdigest(),
    }


def dispatch(project, operation, sources, attempt, compile_attempt=1):
    if attempt < 1 or compile_attempt < 1:
        raise ValueError("工具阶段序号须为正整数。")
    manifest, manifest_sha, contents = tools.bound_sources(project, Path(sources))
    readback = operation in {"readback", "compile_readback"}
    vehicle = (tools.vehicle_authority(project, readback=readback)
               if not readback or operation == "compile_readback" or "sysml_import_mapping" in manifest else None)
    import_revision = vehicle is not None and vehicle[1] == tools.VEHICLE_IMPORT_SHA
    if operation == "compile_readback" and not import_revision:
        raise ValueError("编译读回只适用于已批准的 Asym2 导入语法复验。")
    if readback and project == tools.PROJECT and "sysml_import_mapping" in manifest and not import_revision:
        raise ValueError("导入语法复验的读回缺少对应授权回执。")
    if vehicle is not None:
        authority, authority_sha, deadline = vehicle
        tools.check_vehicle_binding(authority, manifest, manifest_sha)
        stage = {"readback": "simulate", "compile_readback": "compile"}.get(operation, operation)
        if (attempt not in vehicle_attempts(authority_sha, stage)
                or (operation == "simulate" and compile_attempt not in vehicle_attempts(authority_sha, "compile"))):
            raise ValueError("同版整车工具的阶段序号或编译依赖序号与批准范围不符。")
    mapping_sha, candidate = confirmed_mapping(project, manifest, check_current=operation != "readback")
    source_key = sha256((manifest_sha + mapping_sha).encode("ascii")).hexdigest()
    if vehicle is not None:
        tools.check_vehicle_source(authority, authority_sha, source_key)
    component = "component_manifest" in manifest
    is_multibody = _is_multibody_component(manifest)
    shared_component = component and manifest["component_manifest"].get("authority_mode") == "shared_budget"
    if component:
        if str(tools.ROOT) not in sys.path:
            sys.path.insert(0, str(tools.ROOT))
        if is_multibody:
            if __package__:
                from .multibody_assembly import verified_multibody_bundle
            else:
                from multibody_assembly import verified_multibody_bundle
            component_permission, contents["libraries"] = verified_multibody_bundle(
                project, tools.inside(sources, project), manifest, candidate, contents=contents)
        else:
            from component_assembly import verified_bundle
            component_permission, contents["library"] = verified_bundle(
                project, tools.inside(sources, project), manifest, contents, candidate)
    if operation == "compile_readback":
        with tools.ledger(project) as connection:
            compiled, supplement = vehicle_compile_result(project, connection, source_key, manifest, manifest_sha,
                                                         attempt, save=True)
        if supplement is not None:
            return supplement
        return {"operation": "compile_readback", "status": "PASS", "original_status": "PASS",
                "compile_attempt": attempt, "source_binding_sha256": source_key,
                "manifest_sha256": manifest_sha, "authority_sha256": authority_sha}
    if operation == "readback":
        return read_result(project, source_key, manifest, attempt, vehicle=vehicle, manifest_sha=manifest_sha)

    if vehicle is None:
        authority, authority_sha, deadline = tools.tool_authority(project)
    repair = tools.source_repair_authority(project, authority, deadline) if not component else None
    provenance = {}
    parser_options = {}
    if vehicle is not None:
        provenance = {"vehicle_authority_sha256": authority_sha, "vehicle_authority_id": authority["编号"],
                      "component_manifest": manifest["component_manifest"]}
        if operation == "parse":
            manifest_path = tools.inside(Path(sources) / "manifest.json", Path(sources))
            manifest_raw = manifest_path.read_bytes()
            if sha256(manifest_raw).hexdigest() != manifest_sha:
                raise ValueError("解析工作副本的清单字节发生变化。")
            parser_options["manifest_raw"] = manifest_raw
    elif component and not shared_component:
        from .component_budget import live_window, scope_sha
        deadline = min(deadline, live_window(component_permission))
        provenance = {"shared_authority_sha256": authority_sha, "component_manifest": manifest["component_manifest"]}
        authority_sha = scope_sha(project, "component-vehicle")
        authority = {**authority, **{key: min(authority[key], component_permission[key])
                                    for key in ("编译超时秒", "仿真超时秒")}}
    elif shared_component:
        provenance = {"shared_authority_sha256": authority_sha, "component_manifest": manifest["component_manifest"]}
    elif repair is not None:
        shared_authority_sha = authority_sha
        grant, authority_sha, deadline, grant_sha = repair
        receipts = check_source_repair(project, manifest, contents, candidate, grant)
        provenance = {"shared_authority_sha256": shared_authority_sha, "source_repair_grant_sha256": grant_sha,
                      "failed_manifest_sha256": manifest["failed_manifest_sha256"], "source_repair_receipts": receipts}
    elif operation == "simulate" and project != tools.PROJECT and "request_action" in manifest:
        from .source_gate import check_source

        issues = []
        for language in ("sysml", "modelica"):
            report = check_source(language, contents[language].decode("utf-8"), manifest, candidate)
            issues.extend(report["issues"])
        if issues:
            return {"status": "FAIL", "operation": operation, "attempt": attempt,
                    "reason": "双源码内容检查未通过。" + " ".join(issues), "process": {"launched": False},
                    "source_binding_sha256": source_key, "manifest_sha256": manifest_sha, "transport": "MCP_STDIO"}
    if operation == "compile" and not tools.OMC.is_file():
        raise ValueError("本机 OpenModelica 编译器未找到。")
    dependency = None
    supplement = None
    dependency_authority = authority_sha if vehicle is not None else None
    recovery = vehicle is not None and authority_sha in (tools.VEHICLE_RECOVERY_SHA, tools.VEHICLE_IMPORT_SHA)
    with tools.ledger(project, create=True) as connection:
        if operation == "compile":
            parse_attempts = vehicle_attempts(authority_sha, "parse") if vehicle is not None else ()
            parse_attempt = parse_attempts[0] if len(parse_attempts) == 1 else None
            parsed = tools.prior_result(connection, "parse", source_key, parse_attempt, authority_sha=dependency_authority)
            dependency = parsed["attempt"]
            if vehicle is not None and dependency not in parse_attempts:
                raise ValueError("解析回执序号与同版整车批准范围不符。")
            if import_revision:
                require_current_receipt(parsed, "parse", dependency, source_key, authority_sha, manifest_sha, None)
                if (parsed.get("sysml", {}).get("status") != "PASS"
                        or parsed.get("parameter_mapping", {}).get("status") != "PASS"):
                    raise ValueError("SysML 语法及跨源码参数映射均须通过。")
        elif operation == "simulate":
            if import_revision:
                compiled, supplement = vehicle_compile_result(project, connection, source_key, manifest, manifest_sha,
                                                             compile_attempt, save=True)
                if supplement is not None:
                    provenance["compile_readback_sha256"] = supplement["evidence_sha256"]
            else:
                compiled = tools.prior_result(connection, "compile", source_key, compile_attempt,
                                              authority_sha=dependency_authority)
            if (recovery or is_multibody) and (
                compiled_readback_status(compiled) != "PASS"
                or (is_multibody and "compiled_terrain_readback" not in compiled)
            ):
                raise ValueError("编译参数、地形折线数组及仿真设置读回须全部通过。")
            build, executable = check_build(project, compiled, manifest)
            dependency = compile_attempt
        previous = tools.claim(connection, operation, attempt, source_key, authority, authority_sha, dependency,
                               source_repair=(component and not shared_component) or repair is not None,
                               vehicle_deadline=deadline if vehicle is not None else None, project=project,
                               compile_readback=supplement)
    if previous is not None:
        if import_revision and operation == "simulate" and previous.get("compile_readback_sha256") != (
            supplement and supplement["evidence_sha256"]
        ):
            raise ValueError("已记录的仿真回执与本轮编译补充读回摘要不符。")
        return {**previous, "reused": True}

    work = action_path(project, operation, attempt, source_key)
    try:
        work.mkdir(parents=True, exist_ok=False)
        if operation == "parse":
            cap = authority.get(tools.TOOL_TIMEOUTS["parse"], math.inf)
            result = run_parser(work, project, attempt, source_key, contents, manifest, deadline, cap=cap, **parser_options)
        elif operation == "compile":
            result = compile_model(work, contents, manifest, authority["编译超时秒"], deadline)
            if recovery and result["status"] == "PASS":
                result["status"] = compiled_readback_status(result)
                if result["status"] != "PASS":
                    result["reason"] = "编译参数及仿真设置读回须全部通过。"
        else:
            result = simulate_model(work, build, executable, attempt, manifest, authority["仿真超时秒"], deadline)
    except (ValueError, OSError, KeyError) as exc:
        result = {"status": "FAIL", "reason": str(exc)}
    result.update(operation=operation, attempt=attempt, dependency_attempt=dependency, evidence_dir=str(work),
                  source_binding_sha256=source_key, manifest_sha256=manifest_sha, mapping_sha256=mapping_sha,
                  design_sha256=manifest["design_sha256"], authority_sha256=authority_sha,
                  transport="MCP_STDIO", finished_utc=datetime.now(timezone.utc).isoformat())
    result.update(provenance)
    if work.is_dir():
        save_json(work / "tool-result.json", result)
    tools.finish(project, operation, attempt, result)
    return result


def _format_timeout_seconds(value):
    if value is None or not tools.finite(value):
        return ""
    rounded = round(float(value), 2)
    if abs(rounded - round(rounded)) <= 1e-6:
        return str(int(round(rounded)))
    return f"{rounded:g}"


def _extract_simulation_timeout_info(simulation, work=None):
    process = simulation.get("process") if isinstance(simulation, dict) else None
    if not isinstance(process, dict) or not process:
        if work is not None:
            tr_path = work / "tool-result.json"
            if tr_path.is_file():
                try:
                    loaded = json.loads(tr_path.read_bytes())
                    if isinstance(loaded, dict) and isinstance(loaded.get("process"), dict):
                        process = loaded["process"]
                except (OSError, ValueError):
                    process = {}
        if not isinstance(process, dict):
            process = {}
    err = process.get("error")
    err_text = str(err).strip() if isinstance(err, str) and err.strip() else None
    timed_out = (process.get("timed_out") is True) or (err_text == "TimeoutExpired")
    timeout_s = process.get("timeout_s")
    if not tools.finite(timeout_s):
        timeout_s = None
    duration_s = process.get("duration_s")
    if not tools.finite(duration_s):
        duration_s = None
    return {
        "timed_out": timed_out,
        "timeout_s": timeout_s,
        "duration_s": duration_s,
        "error": err_text,
    }


def _timeout_readback_reason(sim_timeout, raw_reason, *, result=None, manifest=None):
    timeout_label = _format_timeout_seconds(sim_timeout.get("timeout_s"))
    prefix = (
        f"仿真运行超时（{timeout_label} s）被强制终止"
        if timeout_label
        else "仿真运行超时被强制终止"
    )
    reason_text = str(raw_reason or "").strip()
    if reason_text:
        if "摘要" in reason_text:
            return f"{prefix}；且 {reason_text}"
        match_cols = re.search(r"CSV\s*第\s*(\d+)\s*行列数与表头不同", reason_text)
        if match_cols:
            return f"{prefix}，导致 CSV 在第 {match_cols.group(1)} 行写入截断（列数与表头不同）。"
        match_line = re.search(r"CSV\s*第\s*(\d+)\s*行", reason_text)
        if match_line:
            return f"{prefix}，导致 CSV 在第 {match_line.group(1)} 行写入截断或异常（{reason_text}）。"
        if "缺少覆盖整个观察窗" in reason_text:
            stop_t = result.get("stop") if isinstance(result, dict) else None
            cfg_stop = manifest.get("stop_time_s") if isinstance(manifest, dict) else None
            if tools.finite(stop_t) and tools.finite(cfg_stop):
                return f"{prefix}，导致轨迹仅推进至 {float(stop_t):g} s / {float(cfg_stop):g} s（CSV 缺少覆盖整个观察窗的数据）。"
            return f"{prefix}，导致 CSV 缺少覆盖整个观察窗的数据。"
        return f"{prefix}，导致 CSV 写入不完整或截断（{reason_text}）。"
    return f"{prefix}，仿真进程回执未通过。"


def read_result(project, source_key, manifest, attempt, *, vehicle=None, manifest_sha=None):
    authority_sha = vehicle[1] if vehicle is not None else None
    with tools.ledger(project) as connection:
        record = connection.execute("SELECT result, authority_sha256, dependency FROM attempts WHERE operation='simulate' AND number=? AND source_sha256=?",
                                    (attempt, source_key)).fetchone()
        if record is not None and record[0] is not None and "component_manifest" in manifest:
            simulation = json.loads(record[0])
            if simulation.get("component_manifest") != manifest["component_manifest"]:
                raise ValueError("仿真回执与同版组件清单不符。")
            compile_attempt = simulation["dependency_attempt"]
            if vehicle is not None:
                if record[1:] != (authority_sha, compile_attempt) or compile_attempt not in vehicle_attempts(authority_sha, "compile"):
                    raise ValueError("仿真回执缺少本轮编译依赖。")
                require_current_receipt(simulation, "simulate", attempt, source_key, authority_sha, manifest_sha, compile_attempt)
            if vehicle is not None:
                compiled, supplement = vehicle_compile_result(project, connection, source_key, manifest, manifest_sha,
                                                             compile_attempt)
                if simulation.get("compile_readback_sha256") != (supplement and supplement["evidence_sha256"]):
                    raise ValueError("仿真回执与本轮编译补充读回摘要不符。")
            else:
                compiled = tools.prior_result(connection, "compile", source_key, compile_attempt)
            check_build(project, compiled, manifest)
    if record is None or record[0] is None:
        raise ValueError("所选源码与序号缺少已记录的仿真回执。")
    simulation = json.loads(record[0])
    if "csv_sha256" not in simulation:
        raise ValueError("该次回执没有可绑定的 CSV。")
    root = tools.build_root(project)
    csv_path = tools.inside(simulation["csv_path"], root)
    work = tools.inside(simulation["evidence_dir"], root)
    sim_timeout = _extract_simulation_timeout_info(simulation, work=work)
    csv_exc = None
    try:
        result = read_csv(csv_path, simulation["csv_sha256"], manifest, asym2=project == tools.PROJECT)
    except (ValueError, OSError, csv.Error) as exc:
        csv_exc = exc
        result = {"status": "FAIL", "reason": str(exc), "csv_path": str(csv_path)}
    evidence = work / f"readback-{uuid4().hex}.json"
    if sim_timeout["timed_out"]:
        if csv_exc is not None:
            result["reason"] = _timeout_readback_reason(sim_timeout, str(csv_exc), result=result, manifest=manifest)
        elif result["status"] != "PASS":
            result["reason"] = _timeout_readback_reason(sim_timeout, result.get("reason"), result=result, manifest=manifest)
        elif simulation["status"] != "PASS":
            result.update(status="FAIL", reason=_timeout_readback_reason(sim_timeout, None, result=result, manifest=manifest))
    elif result["status"] == "PASS" and simulation["status"] != "PASS":
        result.update(status="FAIL", reason="CSV 可读，仿真进程回执未通过。")
    result.update(operation="readback", simulation_attempt=attempt, simulation_status=simulation["status"],
                  simulation_timed_out=bool(sim_timeout["timed_out"]),
                  max_step_runtime_argument=simulation.get("max_step_runtime_argument"),
                  runtime_settings_pid=simulation.get("runtime_settings_pid"),
                  source_binding_sha256=source_key,
                  finished_utc=datetime.now(timezone.utc).isoformat(), evidence_path=str(evidence), transport="MCP_STDIO")
    if sim_timeout["timeout_s"] is not None:
        result["simulation_timeout_s"] = sim_timeout["timeout_s"]
    if sim_timeout["duration_s"] is not None:
        result["simulation_duration_s"] = sim_timeout["duration_s"]
    if sim_timeout["error"] is not None:
        result["simulation_error"] = sim_timeout["error"]
    if vehicle is not None:
        result.update(vehicle_authority_sha256=authority_sha, manifest_sha256=manifest_sha)
        if simulation.get("compile_readback_sha256") is not None:
            result["compile_readback_sha256"] = simulation["compile_readback_sha256"]
    save_json(evidence, result)
    return result


def create_server(project):
    from mcp.server.fastmcp import FastMCP

    server = FastMCP("V13 Asym2 acceptance tools")

    def run(operation, sources, attempt, compile_attempt=1):
        try:
            return dispatch(project, operation, sources, attempt, compile_attempt)
        except (ValueError, OSError, KeyError, sqlite3.Error) as exc:
            return {"status": "ERROR", "operation": operation, "reason": str(exc), "transport": "MCP_STDIO"}

    @server.tool()
    def parse(sources: str, attempt: int) -> dict:
        return run("parse", sources, attempt)

    @server.tool()
    def compile(sources: str, attempt: int) -> dict:
        return run("compile", sources, attempt)

    @server.tool()
    def compile_readback(sources: str, attempt: int) -> dict:
        return run("compile_readback", sources, attempt)

    @server.tool()
    def simulate(sources: str, attempt: int, compile_attempt: int = 1) -> dict:
        return run("simulate", sources, attempt, compile_attempt)

    @server.tool()
    def readback(sources: str, attempt: int) -> dict:
        return run("readback", sources, attempt)

    return server


def serve_stdio(project):
    if os.name == "nt":
        # Initialize Excel's native dependencies before MCP starts its background stdin reader.
        import_module("openpyxl")
    create_server(project).run(transport="stdio")


if __name__ == "__main__":
    project = tools.checked_project(Path(sys.argv[1]))
    if len(sys.argv) == 5 and sys.argv[2] == "--parse-worker":
        owned_parse(project, int(sys.argv[3]), sys.argv[4])
    elif len(sys.argv) == 2:
        serve_stdio(project)
    else:
        raise SystemExit("Unsupported server arguments")
