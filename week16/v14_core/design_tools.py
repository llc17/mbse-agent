"""Asym2 source binding, acceptance-tool ledger and MCP client."""

import argparse
import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys


def find_omc() -> Path:
    env_omc = os.environ.get("OMC_PATH")
    if env_omc:
        p = Path(env_omc)
        if p.is_file():
            return p
    found = shutil.which("omc")
    if found:
        return Path(found)
    candidates = [
        Path(r"D:\openmodelica\bin\omc.exe"),
        Path(r"C:\Program Files\OpenModelica1.25.7-64bit\bin\omc.exe"),
        Path(r"C:\Program Files\OpenModelica\bin\omc.exe"),
        Path(r"C:\OpenModelica\bin\omc.exe"),
        Path("/usr/bin/omc"),
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return Path(r"D:\openmodelica\bin\omc.exe")


ROOT = Path(__file__).resolve().parent.parent
PROJECT = ROOT / "projects" / "Asym2开发回归"
PROPOSAL = ROOT / "results" / "s3-asym2" / "首次真实执行提案.md"
BUILD_ROOT = PROPOSAL.parent / "tool-builds"
OMC = find_omc()
PACKAGE_ID = "v13-asym2-t16-20261125-01"
PACKAGE_DEADLINE = datetime(2026, 11, 25, 20, 3, tzinfo=timezone.utc)
OPERATIONS = {"parse": "解析次数", "compile": "编译次数", "simulate": "仿真次数"}
TOOL_TIMEOUTS = {"parse": "解析超时秒", "compile": "编译超时秒", "simulate": "仿真超时秒"}
VEHICLE_AUTHORITY_SHA = "e962c7022b0253b26fdcebf9ba6c1a837d8a7518e1a40ee6f4c27d4933cce4b3"
VEHICLE_RECOVERY_SHA = "2845be0fac40a41f6cf1c4867514290c263275a7bfef019d65363f44eee353c0"
VEHICLE_RECOVERY_ID = "v13-asym2-vehicle-local-20261126-02"
VEHICLE_IMPORT_SHA = "12a843d3cbb354f550b71386bdc07e3a80bf902a273e808925ed52f57a302871"
VEHICLE_IMPORT_ID = "v13-asym2-vehicle-local-20261126-03"
VEHICLE_SLOTS = {"parse": 1, "compile": 2, "simulate": 2}
VEHICLE_RECOVERY_SLOTS = dict.fromkeys(OPERATIONS, 2)
VEHICLE_IMPORT_SLOTS = {"parse": 3, "compile": 2, "simulate": 2}
SETTINGS = {"stop_time_s": 300, "output_interval_s": 0.01, "intervals": 30000,
            "tolerance": 1e-5, "max_step_s": 0.002}
OUTPUTS = (
    "xBody", "zBody", "pitch", "xNose", "zNose", "xFront", "zFront", "xRear", "zRear",
    "noseFrontHeight", "normalFront", "normalRear", "topSupportFront", "topSupportRear",
    "supportStepFront", "supportStepRear",
    "maxPenetrationRatio", "maxCenterIntrusion", "energyResidualRatio", "torqueNose",
    "torqueFront", "torqueRear",
)
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
DIGEST = re.compile(r"[0-9a-f]{64}")
NUMBER = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"


def inside(path, root):
    path = Path(path)
    resolved = path.resolve()
    if path.is_symlink() or resolved == root.resolve() or not resolved.is_relative_to(root.resolve()):
        raise ValueError(f"路径必须位于 {root.name} 内：{path}")
    return resolved


def checked_project(project):
    projects = ROOT / "projects"
    resolved = inside(project, projects)
    if resolved.parent != projects.resolve() or not resolved.is_dir():
        raise ValueError("工具入口须选择本版本一个有效项目。")
    return resolved


def build_root(project):
    if project == PROJECT:
        return BUILD_ROOT
    project_key = sha256(project.name.encode("utf-8")).hexdigest()[:24]
    return ROOT / "results" / "tool-builds" / project_key


def digest_file(path):
    with path.open("rb") as handle:
        return sha256_file(handle)


def sha256_file(handle):
    value = sha256()
    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
        value.update(chunk)
    return value.hexdigest()


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def same_number(actual, expected):
    return finite(actual) and math.isclose(actual, expected, rel_tol=1e-12, abs_tol=1e-12)


def result_names(manifest):
    return ("time", *manifest["outputs"], *manifest.get("optional_outputs", ()))


def observed_value(name, cell):
    support = name in ("topSupportFront", "topSupportRear")
    if support and cell.lower() in ("true", "false"):
        return float(cell.lower() == "true")
    value = float(cell)
    if not math.isfinite(value) or (support and value < 0):
        raise ValueError(f"{name} 的数值无效：{cell}")
    return value


def bound_sources(project, sources):
    root = inside(sources, project)
    manifest_path = inside(root / "manifest.json", root)
    raw = manifest_path.read_bytes()
    manifest = json.loads(raw)
    if not isinstance(manifest, dict):
        raise ValueError("源码清单须为 JSON 对象。")
    design = manifest.get("design_sha256", "")
    model = manifest.get("model_name", "")
    if not isinstance(design, str) or not DIGEST.fullmatch(design):
        raise ValueError("源码清单缺少已确认设计摘要。")
    if not isinstance(model, str) or not IDENTIFIER.fullmatch(model):
        raise ValueError("Modelica 顶层类名须为简单 ASCII 标识符。")
    required = manifest.get("outputs")
    optional = manifest.get("optional_outputs", [])
    if not isinstance(required, list) or not required or not isinstance(optional, list):
        raise ValueError("源码清单缺少观测信号列表。")
    names = result_names(manifest)
    if (any(not isinstance(name, str) or not IDENTIFIER.fullmatch(name) for name in names)
            or len(set(names)) != len(names)):
        raise ValueError("观测信号须使用互不重复的简单 ASCII 标识符，time 为保留名。")
    if project == PROJECT and required != list(OUTPUTS):
        raise ValueError("源码清单的关键观测信号须符合本次验收约定。")
    expected = manifest.get("parameters")
    if not isinstance(expected, dict) or not expected or any(
        not IDENTIFIER.fullmatch(name) or not finite(value) for name, value in expected.items()
    ):
        raise ValueError("关键参数映射须由有限数值与简单标识符构成。")
    if any(not finite(manifest.get(key)) or manifest[key] <= 0 for key in SETTINGS):
        raise ValueError("观察窗、输出间隔、区间数、容差和最大内步长须为有效正数。")
    intervals = manifest["intervals"]
    if type(intervals) is not int or intervals < 2 or not same_number(
        manifest["output_interval_s"], manifest["stop_time_s"] / intervals
    ):
        raise ValueError("观察窗、输出间隔与区间数必须一致。")
    if project == PROJECT and any(not same_number(manifest[key], value) for key, value in SETTINGS.items()):
        raise ValueError("源码清单的仿真设置须符合本次已批准工况。")
    contents = {}
    for name, extension in (("modelica", "mo"), ("sysml", "sysml")):
        source = inside(root / f"model.{extension}", root).read_bytes()
        if not source or sha256(source).hexdigest() != manifest.get(f"{name}_sha256"):
            raise ValueError(f"{name} 文件缺失或字节摘要与清单不一致。")
        contents[name] = source
    return manifest, sha256(raw).hexdigest(), contents


def tool_authority(project):
    path = inside(project / "执行授权" / "共享预算.json", project)
    if not path.is_file():
        raise ValueError("该项目缺少独立批准的工具执行预算。")
    raw = path.read_bytes()
    authority = json.loads(raw)
    if project == PROJECT:
        if authority.get("编号") != PACKAGE_ID or authority.get("批准原文") != "批准":
            raise ValueError("Asym2 工具执行的共享预算编号或批准原文不符。")
        proposal = PROPOSAL
    else:
        if (authority.get("编号") in (None, "", PACKAGE_ID) or authority.get("项目") != project.name
                or not str(authority.get("批准原文", "")).strip() or not authority.get("提案相对路径")):
            raise ValueError("该项目需要自身的工具执行批准及项目内提案。")
        proposal = inside(project / authority["提案相对路径"], project)
    if authority.get("状态") != "已批准" or authority.get("提案SHA256") != digest_file(proposal):
        raise ValueError("工具执行的共享预算或提案绑定不符。")
    starts = datetime.fromisoformat(authority["开始UTC"])
    deadline = datetime.fromisoformat(authority["截止UTC"])
    if starts.tzinfo is None or deadline.tzinfo is None or project == PROJECT and deadline > PACKAGE_DEADLINE:
        raise ValueError("共享预算时间字段超出已批准的时间范围。")
    if not starts <= datetime.now(timezone.utc) < deadline:
        raise ValueError("共享执行窗口已关闭。")
    limits = dict.fromkeys(OPERATIONS.values(), 3) | {"编译超时秒": 600, "仿真超时秒": 600}
    for key, cap in limits.items():
        if type(authority.get(key)) is not int or authority[key] < 1 or project == PROJECT and authority[key] > cap:
            raise ValueError(f"执行额度超出已批准范围：{key}")
    parse_timeout = TOOL_TIMEOUTS["parse"]
    if project != PROJECT or parse_timeout in authority:
        if type(authority.get(parse_timeout)) is not int or authority[parse_timeout] < 1:
            raise ValueError(f"执行额度超出已批准范围：{parse_timeout}")
    return authority, sha256(raw).hexdigest(), deadline


def source_repair_authority(project, authority, deadline):
    path = inside(project / "执行授权" / "双源码纠错.json", project)
    if not path.exists():
        return None
    raw = path.read_bytes()
    grant = json.loads(raw)
    if (not isinstance(grant, dict) or grant.get("项目") != project.name
            or grant.get("状态") != "已批准" or grant.get("批准原文") != "确认"
            or grant.get("共享预算编号") != authority["编号"]
            or grant.get("语言顺序") != ["sysml", "modelica"]
            or any(type(grant.get(field)) is not int or grant[field] != 1
                   for field in (*OPERATIONS.values(), "轮数"))
            or any(not isinstance(grant.get(field), str) or not DIGEST.fullmatch(grant[field])
                   for field in ("设计SHA256", "失败清单SHA256"))):
        raise ValueError("双源码纠错补充授权与工具执行范围不符。")
    repair_deadline = datetime.fromisoformat(grant["截止UTC"])
    if repair_deadline.tzinfo is None or not datetime.now(timezone.utc) < repair_deadline <= deadline:
        raise ValueError("双源码纠错工具执行窗口已关闭或超出共享预算。")
    # Keep the attempt identity stable across formatting or a stricter deadline.
    scope = ["v13-source-repair", project.name, authority["编号"], grant["设计SHA256"], grant["失败清单SHA256"]]
    scope_sha = sha256(json.dumps(scope, ensure_ascii=False).encode("utf-8")).hexdigest()
    return grant, scope_sha, repair_deadline, sha256(raw).hexdigest()


def vehicle_authority(project, *, readback=False):
    if project != PROJECT:
        return None
    grants = (("导入语法复验.json", VEHICLE_IMPORT_SHA), ("同版整车接续.json", VEHICLE_RECOVERY_SHA),
              ("同版整车工具.json", VEHICLE_AUTHORITY_SHA))
    for filename, expected_sha in grants:
        path = inside(project / "执行授权" / filename, project)
        if path.is_file():
            break
    else:
        return None
    if readback and expected_sha != VEHICLE_IMPORT_SHA:
        return None
    raw = path.read_bytes()
    authority_sha = sha256(raw).hexdigest()
    if authority_sha != expected_sha:
        raise ValueError("同版整车工具授权的字节与批准回执不符。")
    authority = json.loads(raw)
    starts = datetime.fromisoformat(authority["开始UTC"])
    deadline = datetime.fromisoformat(authority["截止UTC"])
    if starts.tzinfo is None or deadline.tzinfo is None:
        raise ValueError("同版整车工具授权缺少时区。")
    if not readback and not starts <= datetime.now(timezone.utc) < deadline:
        raise ValueError("同版整车工具窗口尚未开启或已经关闭。")
    if authority_sha in (VEHICLE_RECOVERY_SHA, VEHICLE_IMPORT_SHA):
        import_revision = authority_sha == VEHICLE_IMPORT_SHA
        expected_id = VEHICLE_IMPORT_ID if import_revision else VEHICLE_RECOVERY_ID
        if (authority["编号"] != expected_id or authority["项目"] != project.name
                or authority["状态"] != "已批准" or authority["批准原文"] != "确认"
                or not timedelta(0) < deadline - starts <= timedelta(hours=1)
                or authority["阶段序号"] != vehicle_slots(authority_sha)
                or any(type(authority.get(key)) is not int or authority[key] != (2 if import_revision else 1)
                       for key in OPERATIONS.values())
                or any(type(authority.get(key)) is not int or not 1 <= authority[key] <= cap
                       for key, cap in (("解析超时秒", 180), ("编译超时秒", 600), ("仿真超时秒", 600)))
                or any(authority[key] != 0 for key in ("模型请求次数", "费用USD"))
                or type(authority["源码修订次数"]) is not int or authority["源码修订次数"] != int(import_revision)):
            raise ValueError("同版整车接续超出批准范围。")
        check_vehicle_recovery(project, authority, import_revision=import_revision)
    return authority, authority_sha, deadline


def check_vehicle_recovery(project, authority, *, import_revision=False):
    previous = inside(project / "执行授权" / "同版整车工具.json", project)
    report_path = inside(PROPOSAL.parent / "整车工具验收" / "运行核对.json", ROOT)
    report_raw = report_path.read_bytes()
    if (authority["旧授权SHA256"] != VEHICLE_AUTHORITY_SHA
            or digest_file(previous) != VEHICLE_AUTHORITY_SHA
            or sha256(report_raw).hexdigest() != authority["旧核对SHA256"]):
        raise ValueError("同版整车接续的旧授权或运行核对摘要不符。")
    report = json.loads(report_raw)
    old_source = authority["原源码绑定SHA256" if import_revision else "源码绑定SHA256"]
    old_manifest = authority["原清单SHA256" if import_revision else "清单SHA256"]
    old_parse = {"操作": "parse", "序号": 1, "绑定": old_source,
                 "授权SHA256": VEHICLE_AUTHORITY_SHA, "领取UTC": authority["旧解析领取UTC"], "结果": None}
    if (type(authority["旧解析序号"]) is not int or authority["旧解析序号"] != 1
            or report["终态"] != "UNKNOWN" or report["本轮授权SHA256"] != VEHICLE_AUTHORITY_SHA
            or any(report[key] != authority[key] for key in ("项目", "设计SHA256")) or report["清单SHA256"] != old_manifest
            or report["工具账本"].count(old_parse) != 1):
        raise ValueError("同版整车接续与旧解析核对证据不符。")
    if import_revision:
        if (type(authority["总次数"]) is not int or authority["总次数"] != 4
                or type(authority["额外软件复验次数"]) is not int or authority["额外软件复验次数"] != 1
                or any(not DIGEST.fullmatch(authority[key]) for key in ("源码绑定SHA256", "清单SHA256", "原解析2回执SHA256"))
                or authority["清单SHA256"] == old_manifest or authority["源码绑定SHA256"] == old_source):
            raise ValueError("导入语法复验的清单绑定或工具额度不符。")
        old_receipt = inside(build_root(project) / f"parse-02-{old_source[:16]}" / "tool-result.json", ROOT)
        raw = old_receipt.read_bytes()
        old_authority = inside(project / "执行授权" / "同版整车接续.json", project)
        if sha256(raw).hexdigest() != authority["原解析2回执SHA256"] or digest_file(old_authority) != VEHICLE_RECOVERY_SHA:
            raise ValueError("原解析2回执或其授权摘要不符。")
        old_result = json.loads(raw)
        if (not vehicle_result_matches(old_result, "parse", 2, old_source, VEHICLE_RECOVERY_SHA, None)
                or old_result.get("manifest_sha256") != old_manifest or old_result.get("status") != "FAIL"
                or old_result.get("sysml", {}).get("failure_category") != "sysml_syntax_error"):
            raise ValueError("导入语法复验须绑定原解析2的语法失败回执。")


def vehicle_slots(authority_sha):
    if authority_sha == VEHICLE_IMPORT_SHA:
        return VEHICLE_IMPORT_SLOTS
    return VEHICLE_RECOVERY_SLOTS if authority_sha == VEHICLE_RECOVERY_SHA else VEHICLE_SLOTS


def check_vehicle_source(authority, authority_sha, source_key):
    if authority_sha in (VEHICLE_RECOVERY_SHA, VEHICLE_IMPORT_SHA) and source_key != authority["源码绑定SHA256"]:
        raise ValueError("整车接续的源码绑定与批准记录不符。")


def check_vehicle_binding(authority, manifest, manifest_sha):
    if ("component_manifest" not in manifest or "terrain_mapping" not in manifest
            or authority["编号"] == VEHICLE_IMPORT_ID and "sysml_import_mapping" not in manifest
            or manifest["design_sha256"] != authority["设计SHA256"] or manifest_sha != authority["清单SHA256"]):
        raise ValueError("整车装配清单或设计与同版整车工具授权不符。")


def vehicle_result_matches(result, operation, number, source_key, authority_sha, dependency):
    return (result.get("operation"), result.get("attempt"), result.get("source_binding_sha256"),
            result.get("authority_sha256"), result.get("vehicle_authority_sha256"), result.get("dependency_attempt")) == (
                operation, number, source_key, authority_sha, authority_sha, dependency)


def vehicle_retry_allowed(project, authority_sha, operation, number, source_key, first_number, raw):
    repair_path = inside(project / "执行授权" / "导入语法工具软件修复.json", project)
    if not repair_path.is_file():
        raise ValueError("额外工具复验需要已核对的单一软件修复记录。")
    repair = json.loads(repair_path.read_bytes())
    failure = json.loads(raw)
    process = failure.get("process", {})
    if (failure.get("status") not in {"FAIL", "ERROR"}
            or process.get("status") == "UNKNOWN" or process.get("timed_out") is True
            or failure.get("sysml", {}).get("failure_kind") == "content"
            or failure.get("parameter_mapping", {}).get("status") == "FAIL"
            or any(failure.get(key, {}).get("status") in {"FAIL", "UNKNOWN"}
                   for key in ("compiled_parameter_readback", "compiled_settings_readback"))
            or operation != "parse" and process.get("launched") and process.get("returncode") != 0
            or operation == "compile" and failure.get("build") == "FAIL"
               and (failure.get("model_loaded", "").lower() != "true"
                    or failure.get("library_loaded", "").lower() != "true")):
        raise ValueError("先前动作的终态不属于可复验的软件错误。")
    if (repair["授权SHA256"] != authority_sha or repair["源码绑定SHA256"] != source_key
            or repair["操作"] != operation or repair["失败序号"] != first_number or repair["复验序号"] != number
            or repair["类型"] != "V13接口或读回" or not isinstance(repair["原因"], str) or not repair["原因"].strip()):
        raise ValueError("软件修复记录未绑定本窗口失败动作和唯一复验。")
    work = build_root(project) / f"{operation}-{first_number:02d}-{source_key[:16]}"
    receipt = inside(work / "tool-result.json", build_root(project))
    failure_raw = receipt.read_bytes()
    if (repair["失败回执SHA256"] != sha256(failure_raw).hexdigest() or json.loads(failure_raw) != failure
            or not vehicle_result_matches(failure, operation, first_number, source_key, authority_sha,
                                          failure.get("dependency_attempt"))):
        raise ValueError("软件修复记录与工具失败回执不符。")
    before, after = (repair[key] for key in ("修复前证据", "修复后证据"))
    for evidence in (before, after):
        relative = Path(evidence["路径"])
        if relative.is_absolute() or digest_file(inside(project / relative, project)) != evidence["SHA256"]:
            raise ValueError("软件修复前后证据摘要不符。")
    if before["SHA256"] == after["SHA256"]:
        raise ValueError("软件修复须有可区分的前后复核证据。")


@contextmanager
def ledger(project, *, create=False):
    records = inside(project / "执行记录", project)
    path = inside(records / "工具账本.sqlite", records)
    if create:
        records.mkdir(exist_ok=True)
    elif not path.is_file():
        raise ValueError("本项目尚无工具执行记录。")
    connection = sqlite3.connect(path, timeout=5)
    try:
        with connection:
            if create:
                connection.execute("""CREATE TABLE IF NOT EXISTS attempts (
                    operation TEXT, number INTEGER, source_sha256 TEXT, authority_sha256 TEXT,
                    dependency INTEGER, started_utc TEXT, result TEXT,
                    PRIMARY KEY (operation, number))""")
            yield connection
    finally:
        connection.close()


def prior_result(connection, operation, source_key, number=None, *, authority_sha=None):
    slots = connection.execute(
        "SELECT number, result, authority_sha256 FROM attempts WHERE operation=? AND source_sha256=? ORDER BY number",
        (operation, source_key),
    )
    for slot, raw, recorded_authority in slots:
        if (number is not None and slot != number) or (authority_sha is not None and recorded_authority != authority_sha):
            continue
        if raw:
            result = json.loads(raw)
            if result.get("status") == "PASS":
                return result
    raise ValueError(f"所选源码缺少通过的 {operation} 证据。")


def claim(connection, operation, number, source_key, authority, authority_sha, dependency, *,
          source_repair=False, vehicle_deadline=None, project=None, compile_readback=None):
    connection.execute("BEGIN IMMEDIATE")
    if vehicle_deadline is not None and datetime.now(timezone.utc) >= vehicle_deadline:
        raise ValueError("领取时同版整车工具窗口已经关闭。")
    import_revision = vehicle_deadline is not None and authority_sha == VEHICLE_IMPORT_SHA
    permitted_unknown = None
    resolved_compile = None
    if import_revision and operation == "simulate" and compile_readback is not None:
        row = connection.execute("SELECT * FROM attempts WHERE operation='compile' AND number=?", (dependency,)).fetchone()
        if (row is None or row[2:4] != (source_key, authority_sha) or row[-1] is None
                or compile_readback.get("status") != "PASS" or compile_readback.get("compile_attempt") != dependency
                or compile_readback.get("source_binding_sha256") != source_key
                or compile_readback.get("authority_sha256") != authority_sha
                or sha256(row[-1].encode("utf-8")).hexdigest() != compile_readback.get("ledger_result_sha256")
                or json.loads(row[-1]).get("status") != "UNKNOWN"):
            raise ValueError("已有补充读回与所选未改动编译账本回执不符。")
        resolved_compile = row
    if vehicle_deadline is not None and authority_sha in (VEHICLE_RECOVERY_SHA, VEHICLE_IMPORT_SHA):
        check_vehicle_source(authority, authority_sha, source_key)
        old_source = authority["原源码绑定SHA256"] if import_revision else source_key
        permitted_unknown = ("parse", 1, old_source, VEHICLE_AUTHORITY_SHA, None, authority["旧解析领取UTC"], None)
        if connection.execute("SELECT * FROM attempts WHERE operation='parse' AND number=1").fetchone() != permitted_unknown:
            raise ValueError("接续要求原解析领取记录保持原样且结果仍为空。")
    if import_revision:
        old_row = connection.execute("SELECT source_sha256, authority_sha256, dependency, result FROM attempts "
                                     "WHERE operation='parse' AND number=2").fetchone()
        receipt = inside(build_root(project) / f"parse-02-{old_source[:16]}" / "tool-result.json", ROOT)
        raw = receipt.read_bytes()
        if (old_row is None or old_row[:3] != (old_source, VEHICLE_RECOVERY_SHA, None) or old_row[3] is None
                or sha256(raw).hexdigest() != authority["原解析2回执SHA256"]
                or json.loads(old_row[3]) != json.loads(raw)):
            raise ValueError("接续要求原解析2的账本与已绑定失败回执一致。")
    existing = connection.execute(
        "SELECT source_sha256, authority_sha256, dependency, result FROM attempts WHERE operation=? AND number=?",
        (operation, number),
    ).fetchone()
    if existing is not None:
        if existing[:3] != (source_key, authority_sha, dependency):
            raise ValueError("该次尝试已绑定其他源码、审批或前置动作。")
        if existing[3] is None:
            raise ValueError("该次尝试回执未落盘，请检查已有进程与日志。")
        return json.loads(existing[3])
    for row in connection.execute("SELECT * FROM attempts"):
        raw = row[-1]
        if row not in (permitted_unknown, resolved_compile) and (raw is None or json.loads(raw).get("status") == "UNKNOWN"):
            raise ValueError("已有工具动作回执不明确，请先检查已有进程和证据。")
    total = connection.execute("SELECT COUNT(*) FROM attempts WHERE operation=?", (operation,)).fetchone()[0]
    if vehicle_deadline is not None:
        first_number = vehicle_slots(authority_sha)[operation]
        allowed_numbers = (first_number, first_number + 1) if import_revision else (first_number,)
        if number != total + 1 or number not in allowed_numbers:
            raise ValueError(f"{operation} 须使用同版整车窗口的唯一顺序尝试。")
    elif number != total + 1 or number > authority[OPERATIONS[operation]]:
        raise ValueError(f"{operation} 须使用下一顺序尝试，且不能超出共享额度。")
    if import_revision:
        scoped = connection.execute("SELECT operation, number, result FROM attempts WHERE authority_sha256=?",
                                    (authority_sha,)).fetchall()
        statuses = {(op, n): json.loads(raw).get("status") for op, n, raw in scoped}
        operation_rows = [(prior_number, raw) for prior_operation, prior_number, raw in scoped
                          if prior_operation == operation]
        if (len(scoped) >= authority["总次数"] or len(operation_rows) >= authority[OPERATIONS[operation]]
                or any(prior_number != vehicle_slots(authority_sha)[prior_operation]
                       for prior_operation, prior_number, _ in scoped) and number != first_number):
            raise ValueError("导入语法复验的工具预算已用完。")
        if number != first_number:
            if len(operation_rows) != 1 or operation_rows[0][0] != first_number:
                raise ValueError("额外复验缺少同操作的首次失败。")
            vehicle_retry_allowed(project, authority_sha, operation, number, source_key,
                                  first_number, operation_rows[0][1])
        for (prior_operation, prior_number), status in statuses.items():
            if status == "PASS" or (prior_operation, prior_number) == (operation, first_number):
                continue
            if resolved_compile is not None and (prior_operation, prior_number) == resolved_compile[:2]:
                continue
            if statuses.get((prior_operation, prior_number + 1)) != "PASS":
                raise ValueError("导入语法复验已有未恢复的工具失败，已停止新增动作。")
    elif source_repair or vehicle_deadline is not None:
        scoped = connection.execute("SELECT operation, result FROM attempts WHERE authority_sha256=?", (authority_sha,))
        for prior_operation, raw in scoped:
            if prior_operation == operation:
                raise ValueError(f"补充授权的 {operation} 仅允许实际执行一次。")
            if json.loads(raw).get("status") != "PASS":
                raise ValueError("补充授权已有工具动作失败，已停止新增动作。")
    connection.execute("INSERT INTO attempts VALUES (?, ?, ?, ?, ?, ?, NULL)", (
        operation, number, source_key, authority_sha, dependency, datetime.now(timezone.utc).isoformat(),
    ))
    return None


def finish(project, operation, number, result):
    body = json.dumps(result, ensure_ascii=False, allow_nan=False)
    with ledger(project) as connection:
        updated = connection.execute(
            "UPDATE attempts SET result=? WHERE operation=? AND number=? AND result IS NULL", (body, operation, number),
        )
        if updated.rowcount != 1:
            raise ValueError("工具终态与已领取动作不一致。")


def add_tool_commands(commands):
    messages = {"parse": "解析 SysML 并核对双源码参数", "compile": "以 OpenModelica 编译已核对的模型",
                "simulate": "运行已有同版编译产物", "readback": "核对已有仿真 CSV"}
    for operation, description in messages.items():
        parser = commands.add_parser(operation, help=description)
        parser.add_argument("name", metavar="项目名")
        parser.add_argument("--sources", default=None, type=Path, metavar="源码目录（省略自动取最新）")
        parser.add_argument("--attempt", type=int, default=None,
                            help="阶段尝试序号（省略自动续号/取最新）。readback 使用已有仿真序号。")
        if operation == "simulate":
            parser.add_argument("--compile-attempt", type=int, default=None)
        if operation == "compile":
            parser.add_argument("--readback-only", action="store_true", help="复核本次 Asym2 已有编译产物。")


async def call_tool(operation, project, sources, attempt, compile_attempt=1):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    env_names = ("COMSPEC", "TEMP", "TMP", "LOCALAPPDATA", "APPDATA", "SYSTEMROOT", "USERPROFILE",
                 "HOMEDRIVE", "HOMEPATH", "ProgramFiles", "ProgramFiles(x86)", "OMC_PATH", "PATH")
    parameters = StdioServerParameters(
        command=sys.executable, args=["-X", "utf8", "-B", "-m", "v14_core.design_tool_server", str(project)],
        cwd=ROOT.parent, env={key: os.environ[key] for key in env_names if key in os.environ},
    )
    arguments = {"sources": str(sources), "attempt": attempt}
    if operation == "simulate":
        arguments["compile_attempt"] = compile_attempt
    timeout = timedelta(seconds=660)
    if operation in OPERATIONS:
        vehicle = vehicle_authority(project)
        if vehicle is not None:
            authority, _, deadline = vehicle
            remaining = (deadline - datetime.now(timezone.utc)).total_seconds()
            timeout = timedelta(seconds=min(authority[TOOL_TIMEOUTS[operation]], remaining) + 60)
        else:
            authority, _, deadline = tool_authority(project)
            if operation == "parse":
                remaining = (deadline - datetime.now(timezone.utc)).total_seconds()
                timeout = timedelta(seconds=min(authority.get(TOOL_TIMEOUTS[operation], math.inf), remaining) + 60)
            else:
                timeout = timedelta(seconds=authority[TOOL_TIMEOUTS[operation]] + 60)
    async with stdio_client(parameters) as (reader, writer):
        async with ClientSession(reader, writer, read_timeout_seconds=timeout) as session:
            await session.initialize()
            reply = await session.call_tool(operation, arguments=arguments)
    if not reply.isError and reply.structuredContent is not None:
        return reply.structuredContent
    content = [item.text for item in reply.content if item.type == "text"]
    if not reply.isError and len(content) == 1:
        value = json.loads(content[0])
        if isinstance(value, dict):
            return value
    raise ValueError(f"MCP 工具调用回执异常：{' '.join(content)[:1000]}")


def run_tool_command(args: argparse.Namespace, project: Path) -> int:
    from .v13_project_cli import resolve_sources_dir, resolve_tool_attempts
    project = checked_project(project)
    resolved_sources = resolve_sources_dir(project, args.sources)
    sources = inside(resolved_sources, project)
    operation = "compile_readback" if args.command == "compile" and getattr(args, "readback_only", False) else args.command
    attempt, compile_attempt = resolve_tool_attempts(
        project, operation, sources, args.attempt, getattr(args, "compile_attempt", None)
    )
    result = asyncio.run(call_tool(operation, project, sources, attempt, compile_attempt))
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    return 0 if result.get("status") == "PASS" else 1
