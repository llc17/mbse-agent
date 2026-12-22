"""Version and display a reply before an explicit vehicle-design confirmation."""

from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from tempfile import TemporaryDirectory

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill

if __package__:
    from .design_contract import (
        FIELD_KEYS, MODEL_PARAM_SPEC, assess_design, explain_design_issue,
        normalize_source, summarize_passed_checks, wheel_feedback,
    )
    from .design_request import io_path, json_bytes, locate_saved, save_files
    from .design_runtime import bound_request, read_completion, strict_json
    from .multibody_schema import format_model_param_rows
    from .v13_project_cli import cli_cmd, format_brief_section
else:
    from design_contract import (
        FIELD_KEYS, MODEL_PARAM_SPEC, assess_design, explain_design_issue,
        normalize_source, summarize_passed_checks, wheel_feedback,
    )
    from design_request import io_path, json_bytes, locate_saved, save_files
    from design_runtime import bound_request, read_completion, strict_json
    from multibody_schema import format_model_param_rows
    from v13_project_cli import cli_cmd, format_brief_section


ROOT = Path(__file__).resolve().parent.parent
FORM = "规格填写.xlsx"
TEMPLATE_V2 = ROOT / "outputs" / "正式规格表" / "爬楼小车规格表-V2.xlsx"
TEMPLATE = TEMPLATE_V2
VERSION = "设计版本.json"
WORKBOOK = "整车设计审阅.xlsx"
TERMINAL = "终端审阅.txt"
CONFIRMED = "确认设计.json"
RECEIPT = "确认回执.json"
DISPLAY = "展示校验.json"
READBACK = "读回结果.json"
DRAFT = "设计草案.json"
INSPECTION_WORKBOOK = "待澄清审阅.xlsx"
INSPECTION_STATES = {"设计待澄清", "只有参数"}
DESIGN_GROUPS = ("部件", "连接", "空间布置", "质量与惯量", "驱动与工作方式", "仿真表达")
OBSERVATION_ID = "nose_height_difference"
OBSERVATION_LABEL = "鼻轮组轮心相对前主轮组轮心的竖向高度差"
REPLY_BINDINGS = ("输入记录", "请求SHA256", "读回结果SHA256")
AMENDMENT_ID = "本地修订SHA256"
USER_CORRECTION = "用户审阅订正"
FOLLOWUP_CONTINUATION = "后续纠错接续"
CORRECTION_KEYS = ("订正者", "测试用户", "依据", "恢复字段", "替换文字")
DESIGN_CORRECTION_TEXT = {"驱动与工作方式": ("动作与条件",), "仿真表达": ("模型表达", "设计或近似")}
CONTACT_K_WARN_THRESHOLD = 300_000.0
CONTACT_ZETA_WARN_THRESHOLD = 0.15
_DEFAULT_CONTACT_MASS_KG = 50.0
_DEFAULT_GRAVITY_M_S2 = 9.81
_FAILURE_OP_PRIORITY = {"simulate": 0, "compile": 1, "parse": 2, "readback": 3, "judge": 4}
_JUDGE_FAILURE_CONCLUSIONS = frozenset({"未完成（发生翻车）", "观察期内未完成", "证据不足"})


def _digest(raw):
    return sha256(raw).hexdigest()


def _id(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        raise ValueError("请输入对应记录的完整 SHA-256 摘要。")
    return value


def _local(parent, name):
    path = parent / name
    if path.is_symlink() or path.resolve().parent != parent.resolve():
        raise ValueError("审阅证据须位于所选项目的对应记录目录。")
    return path


def _read(parent, name, expected=None):
    path = _local(parent, name)
    raw = io_path(path).read_bytes()
    if expected is not None and _digest(raw) != expected:
        raise ValueError(f"{name} 的内容与绑定摘要不一致。")
    return raw


def _actual_reply_evidence(project, record_id, request_id, raw_id):
    executions = _local(project, "执行记录")
    first = "首次整车设计"
    names = [first] + sorted(path.name for path in executions.iterdir() if re.fullmatch(r"后续-\d{2}", path.name))
    matches = []
    for name in names:
        action = _local(executions, name)
        response = _local(action, "响应")
        if not response.is_dir():
            continue
        http = strict_json(_read(response, "HTTP.json"))
        if http.get("原始回复SHA256") != raw_id:
            continue
        launch = strict_json(_read(action, "启动.json"))
        launch_id = _id(launch.get("请求SHA256", ""))
        if (launch.get("输入记录") != record_id or http.get("请求SHA256") != launch_id
                or not 200 <= http.get("HTTP状态", 0) < 300):
            continue
        if name == first:
            if launch_id != request_id:
                continue
        elif (launch.get("动作") != "整车设计纠错" or launch.get("原始请求SHA256") != request_id
              or launch.get("执行授权", {}).get("状态") != "已批准"):
            continue
        _read(response, "原始回复.json", raw_id)
        matches.append({"回复登记": name, "实际回复请求SHA256": launch_id})
    if len(matches) != 1:
        raise ValueError("所选真实回复缺少唯一匹配的出站及 HTTP 回执。")
    return matches[0]


def _resolve_result_dir(preview, result_id):
    if re.fullmatch("[0-9a-f]{64}", result_id):
        path = locate_saved(preview, "核查", result_id)
        if path.resolve().parent != preview.resolve():
            raise ValueError("审阅证据须位于所选项目的对应记录目录。")
        return path, result_id
    if re.fullmatch("[0-9a-f]{8,63}", result_id):
        matches = [p for p in preview.glob("核查-*") if p.is_dir() and p.name.removeprefix("核查-").startswith(result_id)]
        if len(matches) == 1:
            raw = _read(matches[0], READBACK)
            full = _digest(raw)
            if full.startswith(result_id):
                return matches[0], full
    raise ValueError("请输入对应记录的有效 SHA-256 摘要（完整 64 位或至少 8 位唯一前缀）。")


def _bound_reply(project, record_id, request_id, result_id, *, inspection=False, allow_ready_summary=False):
    record = _local(_local(project, "读表记录"), _id(record_id))
    preview, payload, entries = bound_request(record, request_id, TEMPLATE, FORM)
    request_id = _digest(payload)
    result, result_id = _resolve_result_dir(preview, result_id)
    report_raw = _read(result, READBACK, result_id)
    report = strict_json(report_raw)
    if not isinstance(report, dict) or (report.get("输入记录"), report.get("请求SHA256")) != (
        record_id, request_id
    ):
        raise ValueError("所选读回报告与快照及请求绑定不一致。")
    state = report.get("状态")
    if inspection:
        allowed_states = (INSPECTION_STATES | {"可供审阅"}) if allow_ready_summary else INSPECTION_STATES
        if state not in allowed_states:
            raise ValueError("所选读回记录没有待澄清或只有参数的草案。")
    elif state != "可供审阅" or report.get("缺项") != []:
        raise ValueError("所选回复缺少已绑定的可供审阅结论。")

    source = report.get("来源")
    if source not in {"DeepSeek 实际调用", "离线人工样本"}:
        raise ValueError("回复来源无法识别。")
    raw_id = _id(report.get("原始回复SHA256", ""))
    raw_dir = locate_saved(preview, source, raw_id)
    if raw_dir.resolve().parent != preview.resolve():
        raise ValueError("审阅证据须位于所选项目的对应记录目录。")
    raw = _read(raw_dir, "原始回复.json", raw_id)
    provenance = (_actual_reply_evidence(project, record_id, request_id, raw_id)
                  if source == "DeepSeek 实际调用" else {})

    candidate_raw = _read(result, DRAFT)
    strict_conn = bool(report.get("结构化连接检查"))
    req_v14_wheel = report.get("V14轮组字段校验")
    for normalize_layout, normalize_na in ((True, True), (True, False), (False, False)):
        replay = {}
        try:
            candidate = read_completion(raw, entries, replay, normalize_layout=normalize_layout,
                                        normalize_na=normalize_na,
                                        verify_feedback="轮缘反馈核对" in report,
                                        strict_connections=strict_conn,
                                        require_v14_wheel_fields=req_v14_wheel)
        except ValueError:
            continue
        if ((replay["状态"], replay["缺项"]) == (state, report.get("缺项"))
                and replay.get("读回格式整理") == report.get("读回格式整理")
                and replay.get("轮缘反馈核对") == report.get("轮缘反馈核对")
                and replay.get("自动归一化") == report.get("自动归一化")
                and candidate_raw == json_bytes(candidate)):
            break
    else:
        raise ValueError("保存的设计草案与原始回复及字段校验不一致。")
    version = {
        "项目": project.name, "输入记录": record_id, "请求SHA256": request_id,
        "读回结果SHA256": result_id, "原始回复SHA256": raw_id, "来源": source,
        "原填写快照": f"读表记录/{record_id}/{FORM}",
        "原字段口径": [{key: entry[label] for key, label in FIELD_KEYS.items()
                       if key in {"sheet", "row", "state", "option", "unit", "source"}} for entry in entries],
        "上一版": None, "修改": None,
        "整车候选": candidate, **provenance,
    }
    if "轮缘反馈核对" in report:
        version["轮缘反馈核对"] = report["轮缘反馈核对"]
    if "自动归一化" in report:
        version["自动归一化"] = report["自动归一化"]
    return version, report, report_raw, candidate_raw, entries


def _reply(project, record_id, request_id, result_id):
    version, _, _, _, _ = _bound_reply(project, record_id, request_id, result_id)
    return version


def _check_amendment_path(candidate, path, entries):
    section = path[0]
    if section in {"需澄清事项", "适用条件与未知"}:
        return
    if section == "整车设计" and len(path) >= 4 and path[1] in DESIGN_GROUPS and type(path[2]) is int:
        return
    if section == "所需观测" and len(path) >= 3 and type(path[1]) is int:
        return
    if section == "完成判据" and len(path) >= 3 and type(path[1]) is int and path[2] == "观测编号":
        return
    if section == "入模数值参数" and len(path) >= 2:
        return
    if section == "字段清单" and len(path) == 3 and type(path[1]) is int and path[2] in {
        "候选值", "单位", "来源类别", "依据与假设", "待核影响",
    }:
        fields = candidate.get("字段清单")
        if isinstance(fields, list) and path[1] < len(fields):
            row = fields[path[1]]
            if isinstance(row, dict):
                row_key = (row.get("填写页"), row.get("行"), row.get("字段名"))
                for entry in entries:
                    if row_key == tuple(entry[FIELD_KEYS[key]] for key in ("sheet", "row", "field")):
                        if entry[FIELD_KEYS["state"]] in {"委派 AI", "已有待核"}:
                            return
                        break
    raise ValueError(f"本地修订超出候选订正范围，用户原值及已给、锁定的规格须保留：{_sheet_value(path)}")


def _amend_candidate(candidate, changes, entries):
    paths = []
    for change in changes:
        if not isinstance(change, dict) or set(change) != {"路径", "原值", "新值", "依据"}:
            raise ValueError("每项本地修订须给出路径、原值、新值及依据。")
        path = change["路径"]
        if (not isinstance(path, list) or not path or not isinstance(path[0], str)
                or not all(isinstance(part, str) and part
                           or type(part) is int and part >= 0 for part in path)
                or not isinstance(change["依据"], str) or not change["依据"].strip()):
            raise ValueError("本地修订须使用现有候选键和非负数组下标，并提供具体依据。")
        if any(path[:len(other)] == other or other[:len(path)] == path for other in paths):
            raise ValueError("本地修订的路径须各自独立，不得重叠。")
        _check_amendment_path(candidate, path, entries)
        target = candidate
        for part in path:
            parent = target
            if isinstance(parent, dict) and isinstance(part, str) and part in parent:
                target = parent[part]
            elif isinstance(parent, list) and type(part) is int and part < len(parent):
                target = parent[part]
            else:
                raise ValueError(f"本地修订路径不存在：{_sheet_value(path)}")
        # Canonical JSON retains type distinctions such as true, 1 and 1.0.
        if json.dumps(target, sort_keys=True) != json.dumps(change["原值"], sort_keys=True):
            raise ValueError(f"本地修订原值与原草案不一致：{_sheet_value(path)}")
        parent[path[-1]] = change["新值"]
        paths.append(path)


def _amended_reply(project, record_id, request_id, result_id, amendment_id):
    version, report, _, _, entries = _bound_reply(project, record_id, request_id, result_id, inspection=True)
    authority = _local(project, "执行授权")
    amendment = strict_json(_read(authority, "本地修订-" + _id(amendment_id) + ".json", amendment_id))
    expected = {key: version[key] for key in ("项目", *REPLY_BINDINGS, "原始回复SHA256")}
    expected["批准原文"] = "确认"
    if (not isinstance(amendment, dict) or set(amendment) != {*expected, "范围", "改动"}
            or any(amendment[key] != value for key, value in expected.items())
            or not isinstance(amendment["范围"], str) or not amendment["范围"].strip()
            or not isinstance(amendment["改动"], list) or not amendment["改动"]):
        raise ValueError("本地修订缺少与当前项目和原始草案匹配的批准、范围或改动。")
    _amend_candidate(version["整车候选"], amendment["改动"], entries)
    assessment = assess_design(
        version["整车候选"],
        entries,
        verify_feedback="轮缘反馈核对" in report,
        require_v14_wheel_fields=report.get("V14轮组字段校验"),
    )
    if assessment.get("状态") != "可供审阅" or assessment.get("缺项") != []:
        raise ValueError("本地修订仍缺少可供审阅的条件：" + "；".join(assessment["缺项"]))
    version.update({AMENDMENT_ID: amendment_id, "原读回状态": report["状态"],
                    "修改": {key: amendment[key] for key in ("批准原文", "范围", "改动")}})
    if "轮缘反馈核对" in report:
        version["轮缘反馈核对"] = wheel_feedback(version["整车候选"], entries)
    return version


def _restore_candidate_field(candidate, entries, selector, reason):
    given = []
    for entry in entries:
        sheet, row, name, value, state, source = (
            entry[FIELD_KEYS[key]] for key in ("sheet", "row", "field", "value", "state", "source")
        )
        expected_unit = entry.get(FIELD_KEYS["option"]) or entry.get(FIELD_KEYS["unit"])
        if selector in {name, f"{sheet}!D{row}"}:
            given.append((sheet, row, name, value, state, source, expected_unit))
    if len(given) != 1:
        raise ValueError("请按字段名或工作表!D行号选中唯一的原表字段。")
    sheet, row, name, value, state, source, expected_unit = given[0]
    if value is None or not (state in {"用户已给", "用户锁定"} or state is None and type(value) in (int, float)):
        raise ValueError("只能恢复原表已有或锁定的值。")
    fields = candidate.get("字段清单")
    if not isinstance(fields, list):
        raise ValueError("设计草案没有可恢复的候选字段清单。")
    matches = [(i, item) for i, item in enumerate(fields) if isinstance(item, dict)
               and (item.get("填写页"), item.get("行"), item.get("字段名")) == (sheet, row, name)]
    if len(matches) != 1 or "候选值" not in matches[0][1]:
        raise ValueError("所选原表字段在设计草案中没有唯一候选值。")
    index, item = matches[0]
    source = source if isinstance(source, str) and source.strip() else f"{sheet}!D{row} 原表给定值"
    updates = [("候选值", value)]
    if isinstance(expected_unit, str) and expected_unit.strip():
        updates.append(("单位", expected_unit))
    updates.extend([("来源类别", "用户给定"), ("依据与假设", source)])
    changes = []
    for key, after in updates:
        before = item.get(key)
        if json_bytes(before) != json_bytes(after):
            item[key] = after
            changes.append({"路径": ["字段清单", index, key], "原值": before, "新值": after, "依据": reason})
    if not changes:
        raise ValueError("所选字段已经保留原表值、单位、来源类别及依据。")
    return changes


def _replace_design_text(candidate, old, new, reason):
    # Reword a clause without rewriting the formula, a numeric setting, or a criterion.
    for phrase in (old, new):
        if (not isinstance(phrase, str)
                or not re.fullmatch(r"[A-Za-z\u3400-\u9fff，、。；：！？（）“”‘’　 .,;:!?()'\"-]+", phrase)
                or not re.search(r"[A-Za-z\u3400-\u9fff]", phrase)
                or re.search(r"[A-Za-z]\(", phrase)):
            raise ValueError("文字替换只接受不含数值或公式的设计说明。")
    design = candidate.get("整车设计")
    matches = []
    if not isinstance(design, dict):
        raise ValueError("草案中没有可供订正的整车设计说明。")
    for group, keys in DESIGN_CORRECTION_TEXT.items():
        rows = design.get(group)
        if not isinstance(rows, list):
            continue
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            for key in keys:
                value = row.get(key)
                if isinstance(value, str):
                    matches.extend([(group, index, row, key)] * value.count(old))
    if old == new or len(matches) != 1:
        raise ValueError("仅可替换在驱动或仿真说明中恰好出现一次的文字，且新旧文字须不同。")
    group, index, row, key = matches[0]
    before = row[key]
    start = before.index(old)
    end = start + len(old)
    boundary = before[max(0, start - 1):start] + before[end:end + 1]
    if re.search(r"[0-9_=+−×÷*/^<>≤≥]", boundary) or old[-1].isascii() and before[end:end + 1] == "(":
        raise ValueError("文字替换不得修改数值或公式中的片段。")
    after = before.replace(old, new)
    row[key] = after
    return {"路径": ["整车设计", group, index, key], "原值": before, "新值": after, "依据": reason}


def _followup_number(name):
    match = re.fullmatch(r"后续-(\d{2})", name or "")
    return int(match[1]) if match else 0


def _require_latest_followup(project, version):
    executions = _local(project, "执行记录")
    selected = _followup_number(version["回复登记"])
    for item in executions.iterdir():
        if _followup_number(item.name) <= selected:
            continue
        launch_path = _local(_local(executions, item.name), "启动.json")
        if not launch_path.is_file():
            continue
        launch = strict_json(_read(launch_path.parent, launch_path.name))
        if (launch.get("动作") == "整车设计纠错" and launch.get("输入记录") == version["输入记录"]
                and launch.get("原始请求SHA256") == version["请求SHA256"]
                and launch.get("执行授权", {}).get("状态") == "已批准"):
            raise ValueError("此待澄清回复已被后续纠错取代，请重新审阅最新回复。")


def _followup_review(project, binding, parent, previous, *, trigger_failure=None):
    if (parent["输入记录"], parent["请求SHA256"]) != tuple(binding[:2]) or parent["来源"] != "DeepSeek 实际调用":
        raise ValueError("已有其他输入所对应的当前设计。请在对应项目中继续已有版本。")
    version = _reply(project, *binding)
    if (version["来源"] != "DeepSeek 实际调用"
            or _followup_number(version.get("回复登记")) <= _followup_number(parent.get("回复登记"))):
        raise ValueError("所选回复不晚于当前展示版本。请审阅最新后续纠错回复或继续已有版本。")
    launch_dir = _local(_local(project, "执行记录"), version["回复登记"])
    launch = strict_json(_read(launch_dir, "启动.json"))
    change = {
        "操作": FOLLOWUP_CONTINUATION,
        "来源回复登记": version["回复登记"],
        "上一版回复登记": parent.get("回复登记"),
        "依据": f"沿同一输入快照和预览请求接续更新后的 {version['回复登记']} 整车设计回复。",
    }
    issue_note = launch.get("纠错说明")
    if isinstance(issue_note, str) and issue_note.strip():
        change["纠错说明"] = issue_note.strip()
    if isinstance(trigger_failure, dict):
        change["触发验证失败"] = deepcopy(trigger_failure)
    version["上一版"] = previous
    version["修改"] = change
    return version


def _corrected_review(project, binding, parent, previous, request):
    if (parent["输入记录"], parent["请求SHA256"]) != tuple(binding[:2]) or parent["来源"] != "DeepSeek 实际调用":
        raise ValueError("审阅订正须沿用当前真实设计的原填写快照和请求。")
    version, report, _, _, entries = _bound_reply(project, *binding, inspection=True)
    if (version["来源"] != "DeepSeek 实际调用" or report["状态"] != "设计待澄清"
            or _followup_number(version.get("回复登记")) <= _followup_number(parent.get("回复登记"))):
        raise ValueError("审阅订正须选用当前展示版之后的真实待澄清纠错回复。")
    actor, reason, fields, replacements = (request[key] for key in ("订正者", "依据", "恢复字段", "替换文字"))
    if not actor.strip() or not reason.strip() or not (fields or replacements):
        raise ValueError("请提供订正者、具体依据以及至少一项订正。")
    draft = version["整车候选"]
    changes = []
    for field in fields:
        changes.extend(_restore_candidate_field(draft, entries, field, reason))
    changes.extend(_replace_design_text(draft, old, new, reason) for old, new in replacements)
    assessment = assess_design(
        draft,
        entries,
        verify_feedback="轮缘反馈核对" in report,
        require_v14_wheel_fields=report.get("V14轮组字段校验"),
    )
    if assessment.get("状态") != "可供审阅" or assessment.get("缺项") != []:
        raise ValueError("审阅订正后仍缺少可供审阅的条件：" + "；".join(assessment["缺项"]))
    version.update({"原读回状态": report["状态"], "上一版": previous,
                    "修改": {"操作": USER_CORRECTION, **request, "改动": changes}})
    if "轮缘反馈核对" in report:
        version["轮缘反馈核对"] = wheel_feedback(draft, entries)
    return version


@contextmanager
def _transaction(project):
    if not project.is_dir():
        raise ValueError(f"没有找到项目：{project.name}")
    directory = _local(project, "设计审阅")
    directory.mkdir(exist_ok=True)
    connection = sqlite3.connect(_local(directory, "版本状态.sqlite3"), timeout=30)
    try:
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("CREATE TABLE IF NOT EXISTS current_version ("
                               "singleton INTEGER PRIMARY KEY CHECK(singleton = 1), digest TEXT NOT NULL)")
            yield directory, connection
    except sqlite3.Error as error:
        raise ValueError(f"设计审阅记录暂不可用：{error}") from error
    finally:
        connection.close()


def _current(connection):
    row = connection.execute("SELECT digest FROM current_version WHERE singleton = 1").fetchone()
    return None if row is None else row[0]


def _set_current(connection, design_id):
    connection.execute("INSERT INTO current_version VALUES (1, ?) ON CONFLICT(singleton) "
                       "DO UPDATE SET digest = excluded.digest", (design_id,))


def _sheet_value(value):
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    return "空（null）" if value is None else value


def _model_param_rows(params, *, brief=False):
    return format_model_param_rows(params, MODEL_PARAM_SPEC, hide_redundant_planar_keys=brief)


def _field_source_summary_rows(candidate, original):
    fields = candidate.get("字段清单")
    if not isinstance(fields, list):
        fields = []
    total = len(fields)
    user_given = 0
    user_locked = 0
    user_constraint = 0
    ai_inferred = 0
    ai_selected = 0
    pending_cnt = 0
    na_cnt = 0
    unspec_cnt = 0
    ai_lines = []
    for row in fields:
        if not isinstance(row, dict):
            continue
        raw_src = row.get("来源类别")
        src = normalize_source(raw_src) if isinstance(raw_src, str) else None
        orig = original.get((row.get("填写页"), row.get("行")), {})
        orig_state = orig.get("state") if isinstance(orig, dict) else None
        if src == "用户给定":
            user_given += 1
            if orig_state == "用户锁定":
                user_locked += 1
        elif src == "用户约束":
            user_constraint += 1
        elif src == "AI 推算":
            ai_inferred += 1
            val_txt = _sheet_value(row.get("候选值"))
            unit_txt = str(row.get("单位") or "").strip()
            val_part = f"{val_txt} {unit_txt}".strip() if unit_txt else str(val_txt)
            ai_lines.append(f"· 【AI 推算】{row.get('填写页')}!D{row.get('行')} {row.get('字段名')} = {val_part}")
        elif src == "AI 选值":
            ai_selected += 1
            val_txt = _sheet_value(row.get("候选值"))
            unit_txt = str(row.get("单位") or "").strip()
            val_part = f"{val_txt} {unit_txt}".strip() if unit_txt else str(val_txt)
            ai_lines.append(f"· 【AI 选值】{row.get('填写页')}!D{row.get('行')} {row.get('字段名')} = {val_part}")
        elif src == "待核":
            pending_cnt += 1
        elif src == "不适用":
            na_cnt += 1
        elif src == "未指定":
            unspec_cnt += 1
    user_total = user_given + user_constraint
    ai_total = ai_inferred + ai_selected
    unspec_na = unspec_cnt + na_cnt
    constraint_note = f"、用户约束 {user_constraint} 项" if user_constraint else ""
    stat_text = (
        f"共 {total} 项：用户给定/用户锁定 {user_total} 项（含用户锁定 {user_locked} 项{constraint_note}）｜"
        f"AI 推算 {ai_inferred} 项｜AI 选值 {ai_selected} 项｜待核 {pending_cnt} 项｜"
        f"未指定/不适用 {unspec_na} 项（未指定 {unspec_cnt} / 不适用 {na_cnt}）"
    )
    ai_total_text = (
        f"{ai_total} 项（AI 推算 {ai_inferred} 项 + AI 选值 {ai_selected} 项；"
        "下方以暖黄/琥珀底纹与【AI 推算】/【AI 选值】醒目标注）"
    )
    ai_list_text = "\n".join(ai_lines) if ai_lines else "无（本版无 LLM 自主补全的 AI 推算/AI 选值字段）"
    return [
        ("参数来源统计", stat_text),
        ("LLM 自主补全合计", ai_total_text),
        ("LLM 自主补全字段清单", ai_list_text),
    ]


def _sections(version, design_id, *, brief=False, legacy=False):
    candidate = version["整车候选"]
    summary = [("整车设计", "版本与任务", [(key, version[key] if key != "上一版" else version[key] or "初版")
                                           for key in ("项目", "来源", "输入记录", "请求SHA256", "原始回复SHA256",
                                                       "回复登记", "实际回复请求SHA256", "读回结果SHA256",
                                                       AMENDMENT_ID, "原读回状态", "原填写快照", "上一版")
                                           if key in version]
                + [("设计SHA256", design_id)]
                + [(key, candidate[key]) for key in ("任务摘要", "业务时限", "最低速度")])]
    design = [("整车设计", name, [(str(index), "\n".join(f"{label}　{_sheet_value(value)}"
                                                          for label, value in row.items()))
                                  for index, row in enumerate(items, 1)])
              for name, items in candidate["整车设计"].items() if isinstance(items, list)
              and all(isinstance(item, dict) for item in items)]
    original = {(row["sheet"], row["row"]): row for row in version["原字段口径"]}
    original_labels = {"state": "原填写状态", "option": "原所选口径", "unit": "原单位或口径", "source": "原依据"}
    field_rows = []
    for row in candidate["字段清单"]:
        src = normalize_source(row.get("来源类别")) if isinstance(row.get("来源类别"), str) else None
        if not legacy and src in {"AI 推算", "AI 选值"}:
            col_a = f"【{src}】{row['填写页']}!D{row['行']}\n{row['字段名']}"
        else:
            col_a = f"{row['填写页']}!D{row['行']}\n{row['字段名']}"
        col_b = "\n".join([f"{label}　{_sheet_value(original[(row['填写页'], row['行'])][key])}"
                           for key, label in original_labels.items()]
                          + [f"{key}　{_sheet_value(value)}" for key, value in row.items()
                             if key not in {"填写页", "行", "字段名"}])
        field_rows.append((col_a, col_b))
    fields = []
    if not legacy:
        fields.append(("设计参数", "参数来源汇总（用户给定 vs AI 补全）", _field_source_summary_rows(candidate, original)))
    fields.append(("设计参数", "规格填写与候选", field_rows))
    model_params = candidate.get("入模数值参数")
    if isinstance(model_params, dict) and model_params:
        fields.append(("设计参数", "入模数值参数", _model_param_rows(model_params, brief=brief)))
    checks = [("验证与修订", name, [(row.get("事项", row.get("编号", row.get("任务阶段", str(index)))),
                                     "\n".join(f"{key}　{_sheet_value(value)}" for key, value in row.items()))
                                    for index, row in enumerate(candidate[name], 1)] or [("无", "")])
              for name in ("需澄清事项", "适用条件与未知", "完成判据", "所需观测")]
    if "轮缘反馈核对" in version:
        checks.insert(0, ("验证与修订", "轮缘速度与扭矩核对", [
            (f"{speed} m/s", f"{ratio} × 轮组额定扭矩")
            for speed, ratio in version["轮缘反馈核对"]["轮缘速度m/s与应有额定扭矩倍数"].items()]))
    change = version["修改"]
    if change:
        rows = [(key, _sheet_value(value)) for key, value in change.items() if key != "改动"]
        for item in change.get("改动", []):
            rows.append((_sheet_value(item["路径"]), "\n".join(
                f"{key}　{_sheet_value(item[key])}" for key in ("原值", "新值", "依据")
            )))
        checks.append(("验证与修订", "本版修改", rows))
    return summary + design + fields + checks


def _render_sections(sections):
    sheets = {}
    lines = []
    for sheet, section, rows in sections:
        sheets.setdefault(sheet, []).append({"title": section, "rows": rows})
        lines.append(f"\n{section}\n" + "\n".join(f"{name}\n{value}\n" for name, value in rows))
    return sheets, ("".join(lines).lstrip() + "\n").encode("utf-8")


def _presentation(version, design_id, *, legacy=False):
    sheets, terminal = _render_sections(_sections(version, design_id, legacy=legacy))
    if not legacy:
        stiffness_lines = contact_stiffness_warning_lines(version)
        if stiffness_lines:
            block = "\n[接触刚度与阻尼核对提醒]\n" + "\n".join(f"  {line}" for line in stiffness_lines) + "\n"
            terminal = terminal + block.encode("utf-8")
    return sheets, terminal


def _inspection_rows(data, *, fields=False):
    if not isinstance(data, list):
        return [("原始内容", _sheet_value(data))]
    rows = []
    for index, item in enumerate(data, 1):
        if not isinstance(item, dict):
            rows.append((str(index), _sheet_value(item)))
            continue
        title = item.get("事项") or item.get("编号") or item.get("任务阶段") or str(index)
        if fields:
            title = f"{item.get('填写页', '页未知')}!D{item.get('行', '?')}\n{item.get('字段名', '字段未知')}"
        details = "\n".join(f"{key}　{_sheet_value(value)}" for key, value in item.items())
        rows.append((_sheet_value(title), details or "{}"))
    return rows or [("条目", "空数组")]


def _inspection_sections(version, report):
    draft = version["整车候选"]
    design = draft.get("整车设计")
    groups = design if isinstance(design, dict) else {}
    complete = all(isinstance(groups.get(key), list) and groups[key]
                   and all(isinstance(item, dict) and item for item in groups[key]) for key in DESIGN_GROUPS)
    summary = [
        ("读回状态", report["状态"]), ("确认状态", "未确认"),
        ("设计草案", "六组整车设计草案已返回" if complete else "无完整整车设计草案"),
    ]
    summary.extend((key, version[key]) for key in (
        "项目", "来源", "输入记录", "请求SHA256", "原始回复SHA256", "回复登记",
        "实际回复请求SHA256", "读回结果SHA256", "原填写快照",
    ) if key in version)
    task = ("任务摘要", "业务时限", "最低速度")
    checks = ("需澄清事项", "适用条件与未知", "完成判据", "所需观测")
    sections = [
        ("整车设计", "待澄清审阅", summary),
        ("整车设计", "任务与工况", [(key, _sheet_value(draft[key]) if key in draft else "回复缺项") for key in task]),
    ]
    if "整车设计" in draft and not isinstance(design, dict):
        sections.append(("整车设计", "整车设计原值", [("原始内容", _sheet_value(design))]))
    for key in (*DESIGN_GROUPS, *(name for name in groups if name not in DESIGN_GROUPS)):
        sections.append(("整车设计", key, _inspection_rows(groups[key]) if key in groups else [("条目", "回复缺项")]))
    fields = _inspection_rows(draft["字段清单"], fields=True) if "字段清单" in draft else [("条目", "回复缺项")]
    sections.append(("设计参数", "模型字段清单", fields))
    model_params = draft.get("入模数值参数")
    shown_model_params = isinstance(model_params, dict) and bool(model_params)
    if shown_model_params:
        sections.append(("设计参数", "入模数值参数", _model_param_rows(model_params)))
    for key in checks:
        sections.append(("验证与澄清", key,
                         _inspection_rows(draft[key]) if key in draft else [("条目", "回复缺项")]))
    excluded = {*task, *checks, "整车设计", "字段清单"}
    if shown_model_params:
        excluded.add("入模数值参数")
    remaining = [(key, _sheet_value(value)) for key, value in draft.items() if key not in excluded]
    if remaining:
        sections.append(("验证与澄清", "回复其他字段", remaining))
    sections.append(("验证与澄清", "读回报告", [(key, _sheet_value(value)) for key, value in report.items()
                                          if key != "缺项"]))
    sections.append(("验证与澄清", "读回缺项", _inspection_rows(report["缺项"])))
    return sections


def _estimate_lines(value, width_px):
    text = "" if value is None else str(value)
    lines = 0
    usable = max(60, width_px - 20)
    for line in text.split("\n"):
        px = sum(15 if ord(ch) > 127 else 8 for ch in line)
        lines += max(1, (px + usable - 1) // usable)
    return max(1, lines)


def _classify_param_row(section_title, pair):
    if section_title == "参数来源汇总（用户给定 vs AI 补全）":
        key = pair[0] if isinstance(pair[0], str) else ""
        if key in {"LLM 自主补全合计", "LLM 自主补全字段清单"}:
            return "summary_ai"
        return "summary_stat"
    if section_title not in {"规格填写与候选", "模型字段清单"}:
        return None
    col_b = pair[1] if isinstance(pair[1], str) else ""
    src = None
    orig_state = None
    for line in col_b.splitlines():
        if line.startswith("来源类别\u3000"):
            raw_src = line.split("\u3000", 1)[1].strip()
            src = normalize_source(raw_src) or raw_src
        elif line.startswith("原填写状态\u3000"):
            orig_state = line.split("\u3000", 1)[1].strip()
    if src == "AI 推算":
        return "ai_inferred"
    if src == "AI 选值":
        return "ai_selected"
    if src in {"用户给定", "用户约束"}:
        return "user_locked" if orig_state == "用户锁定" else "user_given"
    if src == "待核":
        return "pending"
    if src in {"不适用", "未指定"}:
        return "muted"
    return None


def _render_workbook(sheets, path):
    workbook = Workbook()
    default_sheet = workbook.active
    widths_px = (320, 825)
    col_widths = (42, 110)
    body_font = Font(name="Microsoft YaHei", size=10, color="1F2935")
    title_font = Font(name="Microsoft YaHei", size=15, bold=True, color="1F2935")
    col_font = Font(name="Microsoft YaHei", size=10, bold=True, color="FFFFFF")
    sec_font = Font(name="Microsoft YaHei", size=10, bold=True, color="1F2935")
    col_fill = PatternFill(fill_type="solid", start_color="233852", end_color="233852")
    sec_fill = PatternFill(fill_type="solid", start_color="E8EFF7", end_color="E8EFF7")
    summary_sec_fill = PatternFill(fill_type="solid", start_color="FFE8A3", end_color="FFE8A3")
    summary_sec_font = Font(name="Microsoft YaHei", size=10, bold=True, color="5C3A00")
    ai_inferred_fill = PatternFill(fill_type="solid", start_color="FFE8A3", end_color="FFE8A3")
    ai_selected_fill = PatternFill(fill_type="solid", start_color="FFF4CC", end_color="FFF4CC")
    ai_label_font = Font(name="Microsoft YaHei", size=10, bold=True, color="7A4B00")
    user_locked_fill = PatternFill(fill_type="solid", start_color="EAF3FF", end_color="EAF3FF")
    user_given_fill = PatternFill(fill_type="solid", start_color="F5F7FA", end_color="F5F7FA")
    user_label_font = Font(name="Microsoft YaHei", size=10, bold=True, color="1B4373")
    pending_fill = PatternFill(fill_type="solid", start_color="FFF0E6", end_color="FFF0E6")
    pending_label_font = Font(name="Microsoft YaHei", size=10, bold=True, color="8A3B12")
    muted_fill = PatternFill(fill_type="solid", start_color="F5F5F5", end_color="F5F5F5")
    muted_font = Font(name="Microsoft YaHei", size=10, color="7A8699")
    row_styles = {
        "summary_stat": (user_locked_fill, sec_font, body_font),
        "summary_ai": (ai_selected_fill, ai_label_font, body_font),
        "ai_inferred": (ai_inferred_fill, ai_label_font, body_font),
        "ai_selected": (ai_selected_fill, ai_label_font, body_font),
        "user_locked": (user_locked_fill, user_label_font, body_font),
        "user_given": (user_given_fill, user_label_font, body_font),
        "pending": (pending_fill, pending_label_font, body_font),
        "muted": (muted_fill, muted_font, muted_font),
    }
    top_wrap = Alignment(vertical="top", wrap_text=True)
    center_align = Alignment(horizontal="center", vertical="center", wrap_text=True)

    for index, (title, sections) in enumerate(sheets.items()):
        sheet = default_sheet if index == 0 else workbook.create_sheet(title=title)
        sheet.title = title
        sheet.views.sheetView[0].showGridLines = False
        sheet.column_dimensions["A"].width = col_widths[0]
        sheet.column_dimensions["B"].width = col_widths[1]
        rows = [(None, None), (title, None), ("项目", "内容")]
        headers = []
        row_kinds = {}
        for section in sections:
            header_idx = len(rows) + 1
            headers.append((header_idx, section["title"]))
            rows.append((section["title"], None))
            for row in section["rows"]:
                pair = tuple(None if value == "" else value for value in row)
                row_no = len(rows) + 1
                rows.append(pair)
                if title == "设计参数":
                    kind = _classify_param_row(section["title"], pair)
                    if kind is not None:
                        row_kinds[row_no] = kind

        for row_idx, pair in enumerate(rows, 1):
            max_lines = 1
            kind = row_kinds.get(row_idx)
            style_tuple = row_styles.get(kind) if kind is not None else None
            for col_idx, raw_val in enumerate(pair, 1):
                cell = sheet.cell(row=row_idx, column=col_idx)
                if isinstance(raw_val, str) and raw_val.startswith("="):
                    cell.value = raw_val
                    cell.data_type = "s"
                    cell.quotePrefix = True
                else:
                    cell.value = raw_val
                if style_tuple is not None:
                    fill_obj, font_a, font_b = style_tuple
                    cell.fill = fill_obj
                    cell.font = font_a if col_idx == 1 else font_b
                else:
                    cell.font = body_font
                cell.alignment = top_wrap
                if raw_val is not None:
                    max_lines = max(max_lines, _estimate_lines(raw_val, widths_px[col_idx - 1]))
            sheet.row_dimensions[row_idx].height = min(409, 10 + max_lines * 16)

        sheet["A2"].font = title_font
        for col_letter in ("A", "B"):
            c = sheet[f"{col_letter}3"]
            c.fill = col_fill
            c.font = col_font
            c.alignment = center_align
        for header_row, header_title in headers:
            is_summary_sec = title == "设计参数" and header_title == "参数来源汇总（用户给定 vs AI 补全）"
            for col_letter in ("A", "B"):
                c = sheet[f"{col_letter}{header_row}"]
                c.fill = summary_sec_fill if is_summary_sec else sec_fill
                c.font = summary_sec_font if is_summary_sec else sec_font
        sheet.freeze_panes = "A4"

    workbook.save(path)


def _verify_workbook(raw, sheets):
    workbook = load_workbook(BytesIO(raw), read_only=True)
    try:
        if workbook.sheetnames != list(sheets):
            raise ValueError("Excel 审阅副本工作表与终端内容不一致。")
        counts = {}
        for title, sections in sheets.items():
            expected = [(None, None), (title, None), ("项目", "内容")]
            for section in sections:
                expected.append((section["title"], None))
                expected.extend(tuple(None if value == "" else value for value in row) for row in section["rows"])

            cells = list(workbook[title].iter_rows(min_col=1, max_col=2))
            values = [tuple(cell.value for cell in row) for row in cells]
            if values != expected or any(cell.data_type == "f" for row in cells for cell in row):
                raise ValueError(f"Excel 审阅副本「{title}」与终端内容不一致。")
            counts[title] = len(expected) - 3
        return counts
    finally:
        workbook.close()


def _workbook_bytes(directory, sheets, filename):
    with TemporaryDirectory(dir=directory) as work:
        path = Path(work) / filename
        _render_workbook(sheets, path)
        xlsx = path.read_bytes()
    return xlsx, _verify_workbook(xlsx, sheets)


def contact_stiffness_warning_lines(design_or_params: dict) -> list[str]:
    """检查轮地接触刚度与等效阻尼比：刚度超过 3e5 N/m 或阻尼比低于 0.15 时返回中文预警行，否则返回空列表。"""
    if not isinstance(design_or_params, dict):
        return []
    cand = design_or_params.get("整车候选") if isinstance(design_or_params.get("整车候选"), dict) else design_or_params
    params = cand.get("入模数值参数") if isinstance(cand.get("入模数值参数"), dict) else cand
    if not isinstance(params, dict) or not params:
        return []

    def _pos_num(val):
        return float(val) if type(val) in (int, float) and math.isfinite(val) and float(val) > 0.0 else None

    def _nonneg_num(val):
        return float(val) if type(val) in (int, float) and math.isfinite(val) and float(val) >= 0.0 else None

    body_mass = _pos_num(params.get("bodyMass"))
    if body_mass is None:
        body_mass = _pos_num(cand.get("bodyMass"))
    mass_inferred = body_mass is None
    if body_mass is None:
        body_mass = _DEFAULT_CONTACT_MASS_KG
    gravity = _pos_num(params.get("gravity")) or _DEFAULT_GRAVITY_M_S2

    wheels = params.get("轮组")
    if not isinstance(wheels, list):
        topo = params.get("多体拓扑") if isinstance(params.get("多体拓扑"), dict) else cand.get("多体拓扑")
        wheels = topo.get("轮组") if isinstance(topo, dict) and isinstance(topo.get("轮组"), list) else None

    valid_wheels = [w for w in wheels if isinstance(w, dict)] if isinstance(wheels, list) else []
    support_groups = 2
    if valid_wheels:
        if __package__:
            from . import multibody_schema as mb_schema
        else:
            import multibody_schema as mb_schema
        main_count = 0
        for w in valid_wheels:
            raw_role = w.get("角色") if "角色" in w else w.get("role")
            if isinstance(raw_role, str) and raw_role.strip():
                mapped = (
                    mb_schema.WHEEL_ROLE_ALIASES.get(raw_role.strip().lower())
                    or mb_schema.WHEEL_ROLE_ALIASES.get(raw_role.strip())
                )
                if mapped == "auxiliary":
                    continue
            elif mb_schema.AUX_WHEEL_NAME_RE.search(str(w.get("id") or "")) or mb_schema.AUX_WHEEL_NAME_RE.search(
                str(w.get("名称") or "")
            ):
                continue
            main_count += 1
        support_groups = 1 if len(valid_wheels) == 1 else max(2, main_count)

    m_eff = body_mass / float(support_groups)
    global_k = _pos_num(params.get("contactK"))
    global_c = _nonneg_num(params.get("contactC"))

    entries: list[tuple[str | None, float, float | None]] = []
    has_wheel_override = any(
        _pos_num(w.get("contactK")) is not None or _nonneg_num(w.get("contactC")) is not None
        for w in valid_wheels
    )
    if valid_wheels and has_wheel_override:
        for idx, w in enumerate(valid_wheels, 1):
            wk = _pos_num(w.get("contactK"))
            wc = _nonneg_num(w.get("contactC"))
            eff_k = wk if wk is not None else global_k
            eff_c = wc if wc is not None else global_c
            if eff_k is None:
                continue
            wid = str(w.get("id") or "").strip()
            wname = str(w.get("名称") or "").strip()
            label = f"{wname}({wid})" if (wname and wid and wname != wid) else (wname or wid or f"轮组#{idx}")
            entries.append((label, eff_k, eff_c))
    elif global_k is not None:
        entries.append((None, global_k, global_c))

    if not entries:
        return []

    stiff_hits: list[tuple[str | None, float, float | None, float, float | None]] = []
    underdamped_hits: list[tuple[str | None, float, float | None, float, float]] = []
    for label, k_val, c_val in entries:
        delta_mm = (m_eff * gravity / k_val) * 1000.0
        zeta = (c_val / (2.0 * math.sqrt(k_val * m_eff))) if c_val is not None else None
        if k_val > CONTACT_K_WARN_THRESHOLD:
            stiff_hits.append((label, k_val, c_val, delta_mm, zeta))
        if zeta is not None and zeta < CONTACT_ZETA_WARN_THRESHOLD:
            underdamped_hits.append((label, k_val, c_val, delta_mm, zeta))

    if not stiff_hits and not underdamped_hits:
        return []

    def _fmt_k(val: float) -> str:
        return f"{val:.3g} N/m"

    def _fmt_c(val: float | None) -> str:
        return f"{val:.4g} N·s/m" if val is not None else "未提供"

    mass_note = f"默认估算整车质量 {body_mass:.4g} kg" if mass_inferred else f"整车质量 {body_mass:.4g} kg"
    lines: list[str] = []
    if stiff_hits:
        worst_k = max(stiff_hits, key=lambda item: item[1])
        label, k_val, c_val, delta_mm, zeta = worst_k
        scope_tag = f"轮组「{label}」" if label else "全局接触参数"
        zeta_part = f"，估算等效阻尼比 ζ ≈ {zeta:.3f}" if zeta is not None else ""
        lines.append(
            f"接触刚度偏高预警（{scope_tag}）：contactK = {_fmt_k(k_val)}（> 3e5 N/m），"
            f"contactC = {_fmt_c(c_val)}；按{mass_note}（单组等效支撑质量 m_eff ≈ {m_eff:.3g} kg）估算，"
            f"静载压入仅 δ ≈ {delta_mm:.2f} mm{zeta_part}。"
        )
    if underdamped_hits:
        worst_z = min(underdamped_hits, key=lambda item: item[4])
        label, k_val, c_val, delta_mm, zeta = worst_z
        scope_tag = f"轮组「{label}」" if label else "全局接触参数"
        already_same = bool(stiff_hits) and worst_z[:3] == max(stiff_hits, key=lambda item: item[1])[:3]
        if already_same:
            lines.append(
                f"等效阻尼比偏低预警（{scope_tag}）：估算阻尼比 ζ ≈ {zeta:.3f}（< 0.15，处于明显欠阻尼区）。"
            )
        else:
            lines.append(
                f"等效阻尼比偏低预警（{scope_tag}）：contactK = {_fmt_k(k_val)}，contactC = {_fmt_c(c_val)}；"
                f"按{mass_note}（m_eff ≈ {m_eff:.3g} kg）估算，静载压入 δ ≈ {delta_mm:.2f} mm，阻尼比 ζ ≈ {zeta:.3f}（< 0.15，欠阻尼）。"
            )
    lines.append(
        "风险说明：超高接触刚度或欠阻尼易在撞击台阶时引起高频剧烈弹跳离地与数值刚性激增，导致 DASSL 积分步长骤降、仿真耗时剧增甚至超时。"
    )
    lines.append(
        "调整建议：若为橡胶轮胎，建议在确认前通过 correct-design --feedback 将接触参数调整至常见柔性胎面量级"
        "（如 contactK ≈ 3e4–1e5 N/m，并匹配 contactC 使等效阻尼比 ζ ≈ 0.3–0.7）；若确为高刚度实测/金属轮可保留并留意仿真耗时。"
    )
    return lines


def _extract_tool_failure_reason(operation: str, data: dict) -> str:
    reason = data.get("reason")
    if isinstance(reason, str) and reason.strip():
        return reason.strip()
    proc = data.get("process") if isinstance(data.get("process"), dict) else {}
    if proc.get("timed_out") is True:
        err = str(proc.get("error") or "TimeoutExpired").strip()
        timeout_s = proc.get("timeout_s")
        if type(timeout_s) in (int, float) and math.isfinite(timeout_s) and timeout_s > 0:
            return f"{err}（超时 {int(round(timeout_s))}s）"
        return err
    if operation == "compile":
        err_lines = data.get("omc_error_lines")
        if isinstance(err_lines, list):
            cleaned = [str(line).strip() for line in err_lines if isinstance(line, str) and line.strip()]
            if cleaned:
                return " | ".join(cleaned[:2])[:260]
        omc_err = data.get("omc_errors")
        if isinstance(omc_err, str) and omc_err.strip():
            return omc_err.strip().splitlines()[0][:260]
    if operation == "parse":
        sysml = data.get("sysml") if isinstance(data.get("sysml"), dict) else {}
        issues = sysml.get("issues")
        if isinstance(issues, list) and issues:
            return "；".join(str(x).strip() for x in issues[:2] if str(x).strip())[:260]
        pm = data.get("parameter_mapping") if isinstance(data.get("parameter_mapping"), dict) else {}
        if isinstance(pm.get("reason"), str) and pm["reason"].strip():
            return pm["reason"].strip()
        if isinstance(pm.get("missing_or_different"), list) and pm["missing_or_different"]:
            return "参数映射不一致：" + ", ".join(str(x) for x in pm["missing_or_different"][:6])
    err = proc.get("error")
    if isinstance(err, str) and err.strip():
        return err.strip()
    rc = proc.get("returncode")
    if rc not in (None, 0):
        return f"{operation} 进程退出码 {rc}"
    return f"{operation} 阶段失败（status={data.get('status')}）"


def _extract_judge_failure_reason(data: dict, status: str, conclusion: str | None) -> str:
    parts: list[str] = []
    raw_reason = data.get("reason")
    if isinstance(raw_reason, str) and raw_reason.strip():
        parts.append(raw_reason.strip())
    rb_probs = data.get("readback_problems")
    if isinstance(rb_probs, list):
        parts.extend(str(item).strip() for item in rb_probs[:3] if isinstance(item, str) and item.strip())
    cred = data.get("credibility") if isinstance(data.get("credibility"), dict) else {}
    cred_probs = cred.get("problems")
    if isinstance(cred_probs, list):
        for item in cred_probs[:2]:
            if isinstance(item, str) and item.strip() and item.strip() not in parts:
                parts.append(item.strip())
    if isinstance(conclusion, str) and conclusion.strip():
        tag = f"任务结论：{conclusion.strip()}"
        if not any(conclusion.strip() in p for p in parts):
            parts.append(tag)
    if parts:
        return "；".join(parts)[:300]
    return f"轨迹判读未通过（{status}）"


def _find_all_design_verification_failures(project: Path, design_id: str) -> list[dict]:
    if not isinstance(design_id, str) or not re.fullmatch(r"[0-9a-f]{64}", design_id):
        return []
    project = Path(project)
    project_key = sha256(project.name.encode("utf-8")).hexdigest()[:24]

    candidate_roots: list[Path] = []
    tool_builds_parents: list[Path] = []
    try:
        if __package__:
            from . import design_tools as _dt
        else:
            import design_tools as _dt
        candidate_roots.append(Path(_dt.build_root(project)))
        tool_builds_parents.append(Path(_dt.ROOT) / "results" / "tool-builds")
    except Exception:
        pass
    candidate_roots.append(ROOT / "results" / "tool-builds" / project_key)
    tool_builds_parents.append(ROOT / "results" / "tool-builds")
    if project.parent.name == "projects":
        candidate_roots.append(project.parent.parent / "results" / "tool-builds" / project_key)
        tool_builds_parents.append(project.parent.parent / "results" / "tool-builds")

    # Also resolve project key prefix from 共享预算.json if present (e.g. v13-<key>-...)
    shared_path = project / "执行授权" / "共享预算.json"
    if shared_path.is_file():
        try:
            shared_obj = json.loads(shared_path.read_bytes())
        except (OSError, ValueError):
            shared_obj = None
        if isinstance(shared_obj, dict) and isinstance(shared_obj.get("编号"), str):
            m = re.match(r"^v1[34]-([0-9a-f]{8,24})(?:-|$)", shared_obj["编号"].strip())
            if m:
                prefix = m.group(1)
                for tb_parent in tool_builds_parents:
                    if tb_parent.is_dir():
                        for child in tb_parent.iterdir():
                            if child.is_dir() and child.name.startswith(prefix):
                                candidate_roots.append(child)

    def _norm_key(p: Path) -> str:
        try:
            return str(p.resolve())
        except OSError:
            return str(p)

    scan_dirs: list[Path] = []
    seen_dirs: set[str] = set()

    def _add_scan_dir(path: Path) -> None:
        if not path.is_dir():
            return
        k = _norm_key(path)
        if k not in seen_dirs:
            seen_dirs.add(k)
            scan_dirs.append(path)

    source_to_design: dict[str, str] = {}
    dir_to_design: dict[str, str] = {}
    found_map: dict[tuple[str, str, str], dict] = {}

    def _record_failure(op: str, status: str, reason: str, evidence_path: Path | str) -> None:
        ev_str = str(evidence_path)
        dedup_key = (op, status, ev_str)
        if dedup_key not in found_map:
            found_map[dedup_key] = {
                "operation": op,
                "status": status,
                "reason": reason,
                "evidence_path": ev_str,
                "design_sha256": design_id,
            }

    # 1. Inspect project SQLite tool ledgers (read-only)
    for db_path in (project / "执行记录" / "工具账本.sqlite", project / "项目记录.sqlite3"):
        if not db_path.is_file():
            continue
        rows = []
        conn = None
        try:
            try:
                conn = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=5)
            except sqlite3.Error:
                conn = sqlite3.connect(db_path, timeout=5)
            rows = conn.execute(
                "SELECT operation, number, source_sha256, result FROM attempts ORDER BY operation, number"
            ).fetchall()
        except (sqlite3.Error, OSError):
            rows = []
        finally:
            if conn is not None:
                conn.close()
        for op_col, _num, src_col, raw_res in rows:
            if not raw_res:
                continue
            try:
                rec = json.loads(raw_res)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            comp_meta = rec.get("component_manifest") if isinstance(rec.get("component_manifest"), dict) else {}
            rec_design = rec.get("design_sha256") or comp_meta.get("design_sha256")
            src_bind = rec.get("source_binding_sha256") or src_col
            if isinstance(rec_design, str) and isinstance(src_bind, str):
                source_to_design[src_bind] = rec_design
            ev_dir_raw = rec.get("evidence_dir")
            ev_dir = Path(ev_dir_raw) if isinstance(ev_dir_raw, str) and ev_dir_raw.strip() else None
            if ev_dir is not None and ev_dir.is_dir():
                _add_scan_dir(ev_dir)
                if isinstance(rec_design, str):
                    dir_to_design[_norm_key(ev_dir)] = rec_design
            if rec_design == design_id:
                op = str(rec.get("operation") or op_col or "").strip()
                st = rec.get("status")
                proc = rec.get("process") if isinstance(rec.get("process"), dict) else {}
                is_fail = (
                    op in {"parse", "compile", "simulate", "readback"}
                    and (st == "FAIL" or (op == "simulate" and proc.get("timed_out") is True))
                )
                if is_fail:
                    ev_file = (ev_dir / "tool-result.json") if (ev_dir is not None and (ev_dir / "tool-result.json").is_file()) else db_path
                    eff_st = "FAIL" if st != "FAIL" else st
                    _record_failure(op, eff_st, _extract_tool_failure_reason(op, rec), ev_file)

    # 2. Collect build root directories and their subdirectories
    for root_dir in candidate_roots:
        if not root_dir.is_dir():
            continue
        _add_scan_dir(root_dir)
        try:
            children = sorted(root_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            children = []
        for child in children:
            if child.is_dir():
                _add_scan_dir(child)

    scan_dirs.sort(key=_norm_key)

    # 3. Pass 1: tool-result.json (populates source_to_design & dir_to_design + detects parse/compile/simulate/readback failures)
    for subdir in scan_dirs:
        tr_path = subdir / "tool-result.json"
        if not tr_path.is_file():
            continue
        try:
            data = json.loads(tr_path.read_bytes())
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        comp_meta = data.get("component_manifest") if isinstance(data.get("component_manifest"), dict) else {}
        rec_design = data.get("design_sha256") or comp_meta.get("design_sha256")
        src_bind = data.get("source_binding_sha256")
        if isinstance(rec_design, str):
            dir_to_design[_norm_key(subdir)] = rec_design
            if isinstance(src_bind, str):
                source_to_design[src_bind] = rec_design
        if rec_design != design_id:
            continue
        op = str(data.get("operation") or "").strip()
        if not op:
            for prefix in ("parse", "compile", "simulate", "readback"):
                if subdir.name.startswith(f"{prefix}-"):
                    op = prefix
                    break
        st = data.get("status")
        proc = data.get("process") if isinstance(data.get("process"), dict) else {}
        if op in {"parse", "compile", "simulate", "readback"} and (
            st == "FAIL" or (op == "simulate" and proc.get("timed_out") is True)
        ):
            eff_st = "FAIL" if st != "FAIL" else st
            _record_failure(op, eff_st, _extract_tool_failure_reason(op, data), tr_path)

    # 4. Pass 2: readback-*.json & trajectory-*.json
    for subdir in scan_dirs:
        sub_key = _norm_key(subdir)
        try:
            rb_files = sorted(subdir.glob("readback-*.json"), key=lambda p: p.name)
            tr_files = sorted(subdir.glob("trajectory-*.json"), key=lambda p: p.name)
        except OSError:
            continue
        for rb_path in rb_files:
            if not rb_path.is_file():
                continue
            try:
                data = json.loads(rb_path.read_bytes())
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            binding_obj = data.get("binding") if isinstance(data.get("binding"), dict) else {}
            rec_design = (
                data.get("design_sha256")
                or binding_obj.get("design_sha256")
                or source_to_design.get(data.get("source_binding_sha256", ""))
                or dir_to_design.get(sub_key)
            )
            if rec_design != design_id:
                continue
            if data.get("status") == "FAIL":
                reason = data.get("reason")
                clean_reason = reason.strip() if isinstance(reason, str) and reason.strip() else "CSV 读回失败"
                _record_failure("readback", "FAIL", clean_reason, rb_path)

        for traj_path in tr_files:
            if not traj_path.is_file():
                continue
            try:
                data = json.loads(traj_path.read_bytes())
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            binding_obj = data.get("binding") if isinstance(data.get("binding"), dict) else {}
            rec_design = (
                binding_obj.get("design_sha256")
                or data.get("design_sha256")
                or source_to_design.get(binding_obj.get("source_binding_sha256", ""))
                or dir_to_design.get(sub_key)
            )
            if rec_design != design_id:
                continue
            tr_status = data.get("analysis_status") or data.get("overall_status") or data.get("status")
            task_obj = data.get("task") if isinstance(data.get("task"), dict) else {}
            conclusion = task_obj.get("conclusion") if isinstance(task_obj.get("conclusion"), str) else None
            if tr_status in {"FAIL", "EVIDENCE_INSUFFICIENT"} or conclusion in _JUDGE_FAILURE_CONCLUSIONS:
                eff_st = tr_status if tr_status in {"FAIL", "EVIDENCE_INSUFFICIENT"} else "FAIL"
                reason = _extract_judge_failure_reason(data, eff_st, conclusion)
                _record_failure("judge", eff_st, reason, traj_path)

    failures = list(found_map.values())
    failures.sort(key=lambda item: (_FAILURE_OP_PRIORITY.get(item["operation"], 9), item["evidence_path"]))
    return failures


def find_design_verification_failure(project: Path, design_id: str) -> dict | None:
    """检查指定 design_id 是否存在已绑定的下游工具或判读失败证据；无失败证据时返回 None。"""
    failures = _find_all_design_verification_failures(project, design_id)
    return failures[0] if failures else None


def geometric_wall_block_warning(model_params) -> str | None:
    """纯几何硬伤检查：若无活动机构且最大上升台阶高度 >= 最小主轮半径，返回直白提醒；否则静默返回 None。"""
    if not isinstance(model_params, dict) or not model_params:
        return None
    if __package__:
        from . import multibody_schema as mb_schema
    else:
        import multibody_schema as mb_schema

    def _num(val):
        return float(val) if type(val) in (int, float) and val == val and abs(val) != float("inf") else None

    mechs = model_params.get("机构")
    if isinstance(mechs, list) and any(isinstance(m, dict) and m.get("id") for m in mechs):
        return None

    # 提取最大上升阶高
    ascent_rises: list[float] = []
    if isinstance(model_params.get("地形"), dict):
        try:
            prof = mb_schema.evaluate_terrain_profile(model_params["地形"])
            levels = [float(z) for z in prof["levels"]]
            ascent_rises = [levels[i + 1] - levels[i] for i in range(len(levels) - 1) if levels[i + 1] - levels[i] > 1e-9]
        except Exception:
            return None
    elif (
        isinstance(model_params.get("stepCount"), int)
        and model_params["stepCount"] >= 1
        and _num(model_params.get("stepRise")) is not None
        and float(model_params["stepRise"]) > 0.0
    ):
        ascent_rises = [float(model_params["stepRise"])]

    if not ascent_rises:
        return None
    max_rise = max(ascent_rises)

    # 提取最小主轮半径
    main_radii: list[float] = []
    wheels = model_params.get("轮组")
    if isinstance(wheels, list) and wheels:
        for w in wheels:
            if not isinstance(w, dict):
                continue
            rad = _num(w.get("radius"))
            if rad is None or rad <= 0.0:
                continue
            raw_role = w.get("角色") if "角色" in w else w.get("role")
            if isinstance(raw_role, str) and raw_role.strip():
                mapped = mb_schema.WHEEL_ROLE_ALIASES.get(raw_role.strip().lower()) or mb_schema.WHEEL_ROLE_ALIASES.get(raw_role.strip())
                if mapped == "auxiliary":
                    continue
            elif mb_schema.AUX_WHEEL_NAME_RE.search(str(w.get("id") or "")) or mb_schema.AUX_WHEEL_NAME_RE.search(str(w.get("名称") or "")):
                continue
            main_radii.append(rad)
    else:
        r_main = _num(model_params.get("radiusMain"))
        if r_main is not None and r_main > 0.0:
            main_radii.append(r_main)

    if not main_radii:
        return None
    min_radius = min(main_radii)
    if max_rise >= min_radius - 1e-6:
        return (
            f"最大台阶高度 {max_rise * 1000.0:.1f} mm 已达到或超过最小主轮半径 {min_radius * 1000.0:.1f} mm，"
            "且未配置活动机构，普通圆轮在几何上必撞立面停滞，建议先改大主轮半径再签字仿真。"
        )
    return None


_FRICTION_TEXT_RE = re.compile(
    r"(?:(?:静/动|动|静)?摩擦系数\s*(?:[=:：为约]\s*)?|(?:μ|[Mm][Uu])(?:_[sd])?\s*[=:：]\s*)"
    r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:\s*/\s*[+-]?(?:\d+(?:\.\d*)?|\.\d+))?)"
)


def friction_coefficient_highlight(
    candidate: dict | None,
    *,
    version: dict | None = None,
) -> list[tuple[str, str]] | None:
    """只读提取轮地摩擦系数的最终取值、来源类别与依据/原表锁定状态（零写入、不影响已落盘哈希）。"""
    if not isinstance(candidate, dict):
        return None

    def _finite_num(val):
        return float(val) if type(val) in (int, float) and val == val and abs(val) != float("inf") else None

    def _fmt_num(val: float) -> str:
        return f"{val:.4g}"

    raw_fields = candidate.get("字段清单")
    fields = raw_fields if isinstance(raw_fields, list) else []
    v2_row = None
    v1_row = None
    for row in fields:
        if not isinstance(row, dict):
            continue
        fname = row.get("字段名")
        if fname == "轮地摩擦系数":
            v2_row = row
        elif fname == "接触参数与试验数据":
            v1_row = row

    orig_lookup: dict[tuple[str, int], dict] = {}
    if isinstance(version, dict) and isinstance(version.get("原字段口径"), list):
        for orig in version["原字段口径"]:
            if isinstance(orig, dict) and orig.get("sheet") and orig.get("row") is not None:
                orig_lookup[(str(orig["sheet"]), int(orig["row"]))] = orig

    def _orig_state_of(row: dict | None) -> str | None:
        if not isinstance(row, dict):
            return None
        page, rno = row.get("填写页"), row.get("行")
        if page is not None and type(rno) is int:
            rec = orig_lookup.get((str(page), rno))
            if isinstance(rec, dict):
                st = rec.get("state")
                return str(st) if isinstance(st, str) and st.strip() else None
        return None

    params = candidate.get("入模数值参数")
    params_dict = params if isinstance(params, dict) else {}
    top_mu = _finite_num(params_dict.get("frictionMu"))

    wheels_raw = params_dict.get("轮组")
    has_multibody_wheels = isinstance(wheels_raw, list) and any(isinstance(w, dict) and w.get("id") for w in wheels_raw)
    wheel_overrides: list[tuple[str, str, float]] = []
    if has_multibody_wheels:
        for w in wheels_raw:
            if not isinstance(w, dict):
                continue
            wmu = _finite_num(w.get("frictionMu"))
            if wmu is not None:
                wid = str(w.get("id") or "?")
                wname = str(w.get("名称") or wid)
                wheel_overrides.append((wid, wname, wmu))

    v2_src = normalize_source(v2_row.get("来源类别")) if isinstance(v2_row, dict) else None
    v2_cand = v2_row.get("候选值") if isinstance(v2_row, dict) else None
    v2_num = _finite_num(v2_cand)
    v2_orig_state = _orig_state_of(v2_row)

    v1_src = normalize_source(v1_row.get("来源类别")) if isinstance(v1_row, dict) else None
    v1_cand = v1_row.get("候选值") if isinstance(v1_row, dict) else None
    v1_orig_state = _orig_state_of(v1_row)
    v1_mu_match = None
    if isinstance(v1_cand, str) and v1_cand.strip():
        matches = list(_FRICTION_TEXT_RE.finditer(v1_cand))
        if matches:
            v1_mu_match = "；".join(m.group(0).strip() for m in matches[:2])

    has_any_signal = (
        v2_row is not None
        or top_mu is not None
        or bool(wheel_overrides)
        or has_multibody_wheels
        or v1_mu_match is not None
        or (v1_row is not None and v1_src == "待核")
    )
    if not has_any_signal:
        return None

    # 1. Resolve final displayed value & active provenance
    value_parts: list[str] = []
    source_desc = ""
    basis_text = ""
    pending_note = ""
    warning_note = ""

    active_row = v2_row if v2_row is not None else v1_row
    active_src = v2_src if v2_row is not None else v1_src
    active_orig_state = v2_orig_state if v2_row is not None else v1_orig_state

    if top_mu is not None:
        value_parts.append(f"μ = {_fmt_num(top_mu)}（无量纲，入模全局值）")
    elif v2_num is not None:
        value_parts.append(f"μ = {_fmt_num(v2_num)}（无量纲）")
    elif isinstance(v2_cand, str) and v2_cand.strip():
        value_parts.append(v2_cand.strip())
    elif v1_mu_match is not None:
        value_parts.append(f"{v1_mu_match}（源自 V1「接触参数与试验数据」）")
    elif wheel_overrides:
        if has_multibody_wheels and len(wheel_overrides) < sum(1 for w in wheels_raw if isinstance(w, dict) and w.get("id")):
            value_parts.append("未覆盖轮组沿用 M1 默认 μ = 0.90")
    elif active_src == "待核":
        value_parts.append("待核（null，尚未定值）")
    elif has_multibody_wheels:
        value_parts.append("μ = 0.90（沿用 V13MultiBody M1 默认值）")
    else:
        value_parts.append("未指定（当前未设置入模摩擦系数）")

    if wheel_overrides:
        ov_txt = "，".join(f"{wname}({wid})={_fmt_num(wmu)}" for wid, wname, wmu in wheel_overrides)
        value_parts.append(f"分轮覆盖：{ov_txt}")

    # 2. Classify source category clearly (user locked/given vs AI selected/inferred vs M1 default vs pending)
    if active_src == "用户给定" and (v2_row is not None or v1_mu_match is not None or top_mu is not None):
        if active_orig_state == "用户锁定":
            source_desc = "用户给定（原表 G 列「用户锁定」，硬约束已保留）"
        elif active_orig_state == "用户已给":
            source_desc = "用户给定（原表 G 列「用户已给」）"
        elif v2_row is not None and v2_row.get("用户原值") is not None and active_orig_state is None:
            source_desc = "用户给定（D 列原值自动保护）"
        else:
            source_desc = "用户给定"
    elif active_src in {"AI 选值", "AI 推算"} and (v2_row is not None or v1_mu_match is not None or top_mu is not None):
        orig_tag = f"；原表 G 列「{active_orig_state}」" if active_orig_state else ""
        source_desc = f"{active_src}（AI 自主估算/选值{orig_tag}，请核对是否符合实际胎面与台阶工况）"
    elif active_src == "待核":
        source_desc = "待核（实物或试验摩擦系数尚未核实）"
        if isinstance(active_row, dict) and active_row.get("待核影响"):
            pending_note = str(active_row["待核影响"]).strip()
    elif top_mu is not None or wheel_overrides:
        if v2_row is not None and v2_src in {"未指定", "不适用", None}:
            source_desc = "AI 入模参数指定（表内「轮地摩擦系数」未指定，请审阅核对来源）"
        elif v1_row is not None and v1_src in {"AI 选值", "AI 推算"}:
            source_desc = f"{v1_src}（源自入模数值参数与 V1 接触估算，请审阅核对）"
        elif v1_row is not None and v1_src == "用户给定":
            source_desc = "用户给定（源自 V1 接触参数与入模数值参数）"
        else:
            source_desc = "入模数值参数指定（非原表单独锁定，请审阅核对）"
    elif has_multibody_wheels:
        source_desc = "M1 元件库默认 0.90（非用户给定，亦未显式入模，请确认对本工况是否偏乐观）"
    else:
        source_desc = str(active_src or "未指定")

    # 3. Consistency check between V2 field scalar and structured frictionMu
    from .multibody_schema import is_sysml_authoritative_row
    if is_sysml_authoritative_row(v2_row):
        source_desc = "工作台已修改（以 model.sysml 为准）"
    elif v2_num is not None and top_mu is not None and abs(v2_num - top_mu) > 1e-6:
        warning_note = (
            f"表内「轮地摩擦系数」（{_fmt_num(v2_num)}）与入模参数 frictionMu（{_fmt_num(top_mu)}）不一致，请先核对。"
        )

    # 4. Basis / assumption text
    if isinstance(active_row, dict):
        raw_basis = active_row.get("依据与假设")
        if isinstance(raw_basis, str) and raw_basis.strip():
            basis_text = raw_basis.strip()
            if len(basis_text) > 260:
                basis_text = basis_text[:257] + "..."

    out_rows: list[tuple[str, str]] = [
        ("最终取值", "；".join(value_parts)),
        ("来源类别", source_desc),
    ]
    if basis_text:
        out_rows.append(("依据与假设", basis_text))
    if pending_note:
        out_rows.append(("待核影响", pending_note))
    if warning_note:
        out_rows.append(("口径冲突提醒", warning_note))
    return out_rows


def _fallback_design_overview_rows(draft: dict) -> list[tuple[str, str]]:
    """当草案未提供结构化入模数值参数时，从六组整车设计中安全提取拓扑/质量/驱动摘要。"""
    design = draft.get("整车设计")
    if not isinstance(design, dict):
        return [("结构化参数", "（本草案未提供结构化入模数值参数或整车设计结构）")]
    rows: list[tuple[str, str]] = []
    parts = design.get("部件")
    if isinstance(parts, list) and parts:
        part_lines = []
        for item in parts:
            if isinstance(item, dict):
                pid = item.get("编号", "?")
                pname = item.get("名称", "未命名")
                qty = item.get("数量", "?")
                pos = str(item.get("安装位置") or "").strip()
                pos_txt = f"｜{pos}" if pos else ""
                part_lines.append(f"[{pid}] {pname} ×{qty}{pos_txt}")
        if part_lines:
            rows.append((f"部件清单（{len(part_lines)} 项）", "\n".join(part_lines)))
    conns = design.get("连接")
    if isinstance(conns, list) and conns:
        conn_lines = []
        for item in conns:
            if isinstance(item, dict):
                cid = item.get("编号", "?")
                ends = item.get("端点")
                ends_txt = " <-> ".join(str(x) for x in ends) if isinstance(ends, list) else str(ends or "?")
                jtype = item.get("关节类型") or item.get("连接与运动") or ""
                conn_lines.append(f"[{cid}] {ends_txt}（{jtype}）" if jtype else f"[{cid}] {ends_txt}")
        if conn_lines:
            rows.append((f"连接关系（{len(conn_lines)} 条）", "\n".join(conn_lines)))
    masses = design.get("质量与惯量")
    if isinstance(masses, list) and masses:
        mass_lines = [
            str(item.get("质量与质心惯量") or item.get("计重口径") or "").strip()
            for item in masses
            if isinstance(item, dict) and (item.get("质量与质心惯量") or item.get("计重口径"))
        ]
        if mass_lines:
            rows.append(("质量与惯量", "\n".join(mass_lines[:4])))
    if not rows:
        rows.append(("结构化参数", "（本草案未提供结构化入模数值参数）"))
    return rows


def render_design_summary_card(
    project_name: str,
    draft: dict | None,
    report: dict | None = None,
    *,
    version: dict | None = None,
    entries: list[dict] | None = None,
) -> str:
    """将整车设计草案（兼容 设计待澄清 / 只有参数 / 可供审阅 / 局部残缺草案）渲染为 review --brief 同款分块卡片。"""
    safe_draft = draft if isinstance(draft, dict) else {}
    safe_report = report if isinstance(report, dict) else {}
    state = str(safe_report.get("状态") or "未知状态")
    issues = safe_report.get("缺项") if isinstance(safe_report.get("缺项"), list) else []
    normalizations = safe_report.get("自动归一化") if isinstance(safe_report.get("自动归一化"), list) else []
    if not normalizations and isinstance(version, dict) and isinstance(version.get("自动归一化"), list):
        normalizations = version["自动归一化"]

    design_obj = safe_draft.get("整车设计")
    is_design_dict = isinstance(design_obj, dict)
    if is_design_dict:
        group_counts = [
            f"{grp} {len(design_obj.get(grp)) if isinstance(design_obj.get(grp), list) else 0}"
            for grp in DESIGN_GROUPS
        ]
        design_status_txt = " / ".join(group_counts)
    else:
        design_status_txt = "无完整整车设计草案"

    confirmed_tag = "未确认" if not safe_report.get("已确认") else "已确认"
    blocks: list[str] = [f"=== 整车设计草案摘要：{project_name}（{state} · {confirmed_tag}） ==="]

    # 1. [版本与任务]
    ver_rows: list[tuple[str, object]] = [
        ("项目", project_name),
        ("设计状态", f"{state}（{confirmed_tag}）"),
    ]
    if safe_report.get("来源"):
        ver_rows.append(("来源", safe_report["来源"]))
    if safe_report.get("返回模型"):
        ver_rows.append(("返回模型", safe_report["返回模型"]))
    if isinstance(version, dict) and version.get("回复登记"):
        ver_rows.append(("回复登记", version["回复登记"]))
    if isinstance(version, dict) and version.get("读回结果SHA256"):
        ver_rows.append(("读回结果SHA256", version["读回结果SHA256"]))
    ver_rows.extend([
        ("任务摘要", safe_draft.get("任务摘要") or "（未填写）"),
        ("业务时限", safe_draft.get("业务时限", "（未填写）")),
        ("最低速度", safe_draft.get("最低速度", "（未填写）")),
        ("六组草案", design_status_txt),
    ])
    blocks.append(format_brief_section("版本与任务", ver_rows))

    # 2. 醒目高亮待澄清/缺项块（如有）
    raw_clarify = safe_draft.get("需澄清事项")
    clarify_items = [item for item in raw_clarify if isinstance(item, dict)] if isinstance(raw_clarify, list) else []
    if issues or clarify_items:
        issue_rows: list[tuple[str, str]] = []
        for idx, issue in enumerate(issues, 1):
            exp = explain_design_issue(str(issue))
            detail_lines = [exp["headline"]]
            if exp["raw"] != exp["headline"]:
                detail_lines.append(f"原始校验：{exp['raw']}")
            detail_lines.append(f"修正建议：{exp['hint']}")
            issue_rows.append((f"缺项 #{idx}", "\n".join(detail_lines)))
        for idx, item in enumerate(clarify_items, 1):
            matter = str(item.get("事项") or "").strip()
            if matter and not any(matter in str(iss) for iss in issues):
                impact = str(item.get("影响") or "").strip()
                issue_rows.append((f"模型待澄清 #{idx}", f"{matter}" + (f"\n影响：{impact}" if impact else "")))
        if issue_rows:
            banner = "=" * 60
            blocks.append(
                f"\n{banner}"
                + format_brief_section(f"!!! 待澄清与缺项（共 {len(issue_rows)} 条）", issue_rows)
                + f"\n{banner}"
            )

    # 3. 已通过的物理/拓扑检查（待澄清状态下帮助用户一眼看清哪些已通过）
    if state != "可供审阅":
        passed_items = summarize_passed_checks(safe_draft, entries, issues, report=safe_report)
        if passed_items:
            blocks.append(
                format_brief_section(
                    "已通过的物理与拓扑检查",
                    [(f"[PASS] #{idx}", text) for idx, text in enumerate(passed_items, 1)],
                )
            )

    # 4. 自动归一化提醒（如有）
    if normalizations:
        norm_rows = [
            (
                str(item.get("位置") or item.get("字段名") or f"项 {idx}"),
                f"{item.get('原候选值')!r} -> null\n说明：{item.get('说明', '')}",
            )
            for idx, item in enumerate(normalizations, 1)
            if isinstance(item, dict)
        ]
        if norm_rows:
            blocks.append(format_brief_section(f"自动归一化提醒（共 {len(norm_rows)} 条）", norm_rows))

    # 5. 核心物理与拓扑摘要（与 review --brief 同款卡片渲染器）
    model_params = safe_draft.get("入模数值参数")
    if isinstance(model_params, dict) and model_params:
        try:
            param_rows = _model_param_rows(model_params, brief=True)
        except Exception as exc:
            param_rows = [("入模参数渲染提示", f"部分入模参数格式异常（{exc}），请查阅原始草案 JSON")]
        blocks.append(format_brief_section("入模数值参数与拓扑摘要", param_rows))
        wall_warn = geometric_wall_block_warning(model_params)
        if wall_warn:
            blocks.append(format_brief_section("几何硬伤提醒", [("必撞立面", wall_warn)]))
    else:
        blocks.append(format_brief_section("整车结构与拓扑摘要", _fallback_design_overview_rows(safe_draft)))

    mu_rows = friction_coefficient_highlight(safe_draft, version=version)
    if mu_rows:
        blocks.append(format_brief_section("轮地摩擦系数核对", mu_rows))

    stiffness_warnings = contact_stiffness_warning_lines(safe_draft)
    if stiffness_warnings:
        blocks.append(
            format_brief_section(
                "接触刚度与阻尼核对提醒",
                [(f"提醒 #{idx}", line) for idx, line in enumerate(stiffness_warnings, 1)],
            )
        )

    # 6. 驱动与工作方式摘要
    if is_design_dict and isinstance(design_obj.get("驱动与工作方式"), list) and design_obj["驱动与工作方式"]:
        drive_rows: list[tuple[str, str]] = []
        for idx, item in enumerate(design_obj["驱动与工作方式"], 1):
            if not isinstance(item, dict):
                continue
            stage = str(item.get("任务阶段") or f"阶段 {idx}").strip()
            objs = item.get("作用对象")
            obj_txt = "、".join(str(x) for x in objs) if isinstance(objs, list) and objs else ""
            action = str(item.get("动作与条件") or "").strip()
            label = f"{stage}（{obj_txt}）" if obj_txt else stage
            drive_rows.append((label, action or "（未填写动作与条件）"))
        if drive_rows:
            blocks.append(format_brief_section("驱动与工作方式摘要", drive_rows))

    # 7. AI 选值 / 推算与待核字段（清晰缩进卡片，不再文字墙）
    raw_fields = safe_draft.get("字段清单")
    if isinstance(raw_fields, list):
        ai_rows: list[tuple[str, str]] = []
        for item in raw_fields:
            if not isinstance(item, dict):
                continue
            src = item.get("来源类别")
            if src not in {"AI 推算", "AI 选值", "待核"}:
                continue
            page = item.get("填写页")
            row_no = item.get("行")
            fname = item.get("字段名") or "未命名字段"
            loc_tag = f"{page}!D{row_no} " if page and row_no is not None else ""
            val = item.get("候选值")
            unit = item.get("单位") or ""
            val_txt = f"{_sheet_value(val)} {unit}".strip() if val is not None else "待核（null）"
            reason = str(item.get("依据与假设") or item.get("待核影响") or "").strip()
            body = f"[{src}] {val_txt}" + (f"\n依据/影响：{reason}" if reason else "")
            ai_rows.append((f"{loc_tag}{fname}", body))
        if ai_rows:
            blocks.append(format_brief_section(f"AI 选值 / 推算与待核字段（{len(ai_rows)} 项）", ai_rows))

    # 8. 适用条件与未知（简洁列表）
    raw_unknowns = safe_draft.get("适用条件与未知")
    if isinstance(raw_unknowns, list) and raw_unknowns:
        unk_rows = []
        for idx, item in enumerate(raw_unknowns, 1):
            if isinstance(item, dict) and item.get("事项"):
                impact = str(item.get("影响") or "").strip()
                unk_rows.append((f"未知 #{idx}", f"{item['事项']}" + (f"\n影响：{impact}" if impact else "")))
        if unk_rows:
            blocks.append(format_brief_section(f"适用条件与未知（{len(unk_rows)} 项）", unk_rows))

    return "\n".join(blocks)


def _inspect_design(project, record_id, request_id, result_id, *, summary=False):
    version, report, report_raw, candidate_raw, entries = _bound_reply(
        project, record_id, request_id, result_id, inspection=True, allow_ready_summary=summary,
    )
    result_id = version["读回结果SHA256"]
    draft = version["整车候选"]
    if not (draft.get("字段清单") or draft.get("整车设计")):
        raise ValueError("回复没有完整草案或可查看的候选字段。")
    cmd = cli_cmd()
    if summary and report["状态"] == "可供审阅":
        print(render_design_summary_card(project.name, draft, report, version=version, entries=entries))
        print(f'\n下一步：当前草案已满足审阅条件，运行 {cmd} review "{project.name}" --brief 生成审阅 Excel 并审阅')
        return 0
    sheets, terminal = _render_sections(_inspection_sections(version, report))
    directory = _local(project, "待澄清审阅")
    directory.mkdir(exist_ok=True)
    destination = locate_saved(directory, "候选", result_id)
    if destination.resolve().parent != directory.resolve():
        raise ValueError("审阅证据须位于所选项目的对应记录目录。")
    files = {READBACK: report_raw, DRAFT: candidate_raw, TERMINAL: terminal}
    if destination.exists():
        if any(_read(destination, name) != raw for name, raw in files.items()):
            raise ValueError("已有待澄清审阅与原始候选或报告不一致。")
        evidence = strict_json(_read(destination, DISPLAY))
        if evidence.get("读回结果SHA256") != result_id or evidence.get("终端SHA256") != _digest(terminal):
            raise ValueError("已有待澄清展示校验与原报告不一致。")
        _read(destination, INSPECTION_WORKBOOK, evidence["ExcelSHA256"])
    else:
        xlsx, counts = _workbook_bytes(directory, sheets, INSPECTION_WORKBOOK)
        evidence = {"读回结果SHA256": result_id, "状态": report["状态"], "已确认": False,
                    "终端SHA256": _digest(terminal), "ExcelSHA256": _digest(xlsx), "Excel逐工作表核对行数": counts}
        files.update({INSPECTION_WORKBOOK: xlsx, DISPLAY: json_bytes(evidence)})
        destination = save_files(directory, "候选", files, result_id)
    if summary:
        print(render_design_summary_card(project.name, draft, report, version=version, entries=entries))
    else:
        print(terminal.decode("utf-8"))
    print(f"\n待澄清 Excel：{destination / INSPECTION_WORKBOOK}\n终端摘录：{destination / TERMINAL}\n"
          f"原始读回报告：{destination / READBACK}")
    if summary:
        print(f'下一步：{cmd} correct-design "{project.name}" --issue "按缺项修正" --live')
    return 0


def _display(directory, design_id):
    destination = locate_saved(directory, "方案", design_id)
    if destination.resolve().parent != directory.resolve():
        raise ValueError("审阅证据须位于所选项目的对应记录目录。")
    version = strict_json(_read(destination, VERSION, design_id))
    evidence = strict_json(_read(destination, DISPLAY))
    if evidence["设计SHA256"] != design_id:
        raise ValueError("展示记录与设计摘要不一致。")
    saved_terminal = _read(destination, TERMINAL, evidence["终端SHA256"])
    _, terminal = _presentation(version, design_id)
    if saved_terminal != terminal:
        _, legacy_terminal = _presentation(version, design_id, legacy=True)
        if saved_terminal != legacy_terminal:
            raise ValueError("终端内容与设计记录不一致。")
    _read(destination, WORKBOOK, evidence["ExcelSHA256"])
    return destination, version


def _publish(directory, version):
    raw = json_bytes(version)
    design_id = _digest(raw)
    destination = locate_saved(directory, "方案", design_id)
    if destination.exists():
        _display(directory, design_id)
        return design_id
    sheets, terminal = _presentation(version, design_id)
    xlsx, counts = _workbook_bytes(directory, sheets, WORKBOOK)
    evidence = json_bytes({"设计SHA256": design_id, "终端SHA256": _digest(terminal),
                           "ExcelSHA256": _digest(xlsx), "Excel逐工作表核对行数": counts})
    save_files(directory, "方案", {VERSION: raw, TERMINAL: terminal, WORKBOOK: xlsx, DISPLAY: evidence}, design_id)
    return design_id


def _show(directory, design_id):
    destination, _ = _display(directory, design_id)
    print(_read(destination, TERMINAL).decode("utf-8"))
    print(f"审阅 Excel：{destination / WORKBOOK}\n终端摘录：{destination / TERMINAL}\n设计SHA256：{design_id}")


def _observation(version, request_text, nose, front):
    if not request_text.strip():
        raise ValueError("请给出修改请求的原文。")
    candidate = version["整车候选"]
    parts = candidate["整车设计"]["部件"]

    def select(explicit, keyword):
        matches = [part["编号"] for part in parts if
                   (part["编号"] == explicit if explicit else keyword in part["编号"] + part["名称"])]
        if len(matches) != 1:
            raise ValueError(f"请从该设计中明确选择唯一的「{keyword}」部件编号。")
        return matches[0]

    nose = select(nose, "鼻轮")
    front = select(front, "前主轮")
    if nose == front:
        raise ValueError("鼻轮组和前主轮组须为两个不同部件。")
    if any(row["编号"] == OBSERVATION_ID or row["变量"] == OBSERVATION_LABEL for row in candidate["所需观测"]):
        raise ValueError("该设计已列出这项观测。")
    observation = {
        "编号": OBSERVATION_ID, "变量": OBSERVATION_LABEL,
        "对象": f"{nose}轮心、{front}轮心", "单位或口径": "m",
        "涉及部件": [nose, front],
        "计算式": f"z({nose}, t) - z({front}, t)",
        "解释": "同一时刻采用同一世界坐标系向上的竖向分量；正值表示鼻轮组轮心较高。",
    }
    amended = deepcopy(version)
    amended["整车候选"]["所需观测"].append(observation)
    amended["修改"] = {
        "用户请求原文": request_text,
        "受影响项": "所需观测及对应仿真输出变量",
        "原值": None,
        "新值": observation,
        "依赖": [f"{nose}轮心的世界坐标竖向高度", f"{front}轮心的世界坐标竖向高度"],
        "依据": "按用户要求计算两个已审阅轮组的轮心高度差。",
    }
    return amended


def _require_current(connection, design_id):
    if _current(connection) != _id(design_id):
        raise ValueError("所选设计已过期或尚未展示，请从项目当前设计重新审阅。")


def _check_lineage(project, directory, design_id, version):
    binding = [version[key] for key in REPLY_BINDINGS]
    previous = version["上一版"]
    if previous is None:
        expected = (_amended_reply(project, *binding, version[AMENDMENT_ID])
                    if AMENDMENT_ID in version else _reply(project, *binding))
    else:
        _, parent = _display(directory, _id(previous))
        _check_lineage(project, directory, previous, parent)
        change = version["修改"]
        if isinstance(change, dict) and change.get("操作") == USER_CORRECTION:
            request = {key: change[key] for key in CORRECTION_KEYS}
            expected = _corrected_review(project, binding, parent, previous, request)
        elif isinstance(change, dict) and change.get("操作") == FOLLOWUP_CONTINUATION:
            trigger_failure = change.get("触发验证失败")
            if locate_saved(directory, "确认", previous).exists():
                failures = _find_all_design_verification_failures(project, previous)
                if not failures:
                    raise ValueError("已确认原版缺少绑定的下游验证失败证据，不能回放后续派生版本。")
                if trigger_failure is not None and trigger_failure not in failures:
                    raise ValueError("后续派生版本记录的触发验证失败与项目实际证据不一致。")
            elif trigger_failure is not None:
                raise ValueError("未确认原版不应包含触发验证失败记录。")
            expected = _followup_review(project, binding, parent, previous, trigger_failure=trigger_failure)
        else:
            nose, front = change["新值"]["涉及部件"]
            expected = _observation(parent, change["用户请求原文"], nose, front)
            expected["上一版"] = previous
    if _digest(json_bytes(expected)) != design_id or version != expected:
        raise ValueError("修订版与原版及修改记录不一致。")


def _confirmed(directory, design_id, version):
    folder = locate_saved(directory, "确认", design_id)
    if folder.resolve().parent != directory.resolve():
        raise ValueError("审阅证据须位于所选项目的对应记录目录。")
    receipt = strict_json(_read(folder, RECEIPT))
    expected = {key: version[key] for key in ("项目", "输入记录", "请求SHA256", "原始回复SHA256", "来源")}
    if any(receipt.get(key) != value for key, value in expected.items()) or receipt.get("设计SHA256") != design_id:
        raise ValueError("确认回执与当前设计绑定不一致。")
    if (receipt.get("确认") != "明确批准整车设计及参数" or not receipt.get("确认者")
            or type(receipt.get("测试用户")) is not bool
            or version["来源"] == "离线人工样本" and not receipt["测试用户"]):
        raise ValueError("确认回执缺少明确整车设计批准。")
    display = locate_saved(directory, "方案", design_id)
    if receipt["展示校验SHA256"] != _digest(_read(display, DISPLAY)):
        raise ValueError("确认回执与当时展示的设计不一致。")
    confirmed = strict_json(_read(folder, CONFIRMED))
    if confirmed != {"确认回执": receipt, "设计版本": version}:
        raise ValueError("供生成的设计与确认版不一致。")
    if _read(folder, "确认设计.txt") != _confirmed_text(receipt, display):
        raise ValueError("供生成的正文与确认版不一致。")
    return confirmed


def _confirmed_text(receipt, display):
    return json_bytes(receipt) + b"\n" + _read(display, TERMINAL)


def load_confirmed_design(project, design_id, *, allow_fixture=False):
    """Return the current confirmed generation input after checking its saved evidence."""
    directory_root = _local(project, "设计审阅")
    folder = locate_saved(directory_root, "确认", _id(design_id))
    if not folder.is_dir():
        raise ValueError("所选设计尚无本项目的确认回执。")
    with _transaction(project) as (directory, connection):
        _require_current(connection, design_id)
        _, version = _display(directory, design_id)
        _check_lineage(project, directory, design_id, version)
        if version["来源"] == "离线人工样本" and not allow_fixture:
            raise ValueError("离线测试确认仅供软件检查。")
        return _confirmed(directory, design_id, version)


def add_review_commands(commands):
    review = commands.add_parser("review", help="展示当前整车设计并生成 Excel 审阅副本")
    inspect = commands.add_parser("inspect-design", help="查看待澄清或只有参数的设计草案及原始读回报告")
    inspect.add_argument("--summary", action="store_true", help="在终端显示任务、AI 选值及待澄清项摘要")
    amend = commands.add_parser("amend-design", help="按绑定的本地修订批准订正待澄清草案并重新展示")
    amend.add_argument("--amendment", required=True, metavar="本地修订文件摘要")
    correction = commands.add_parser(
        "review-correction",
        help="在已有未确认展示版之后，订正最新后续待澄清回复并展示新版本（首轮待澄清请用 inspect-design 与 correct-design）",
    )
    correction.add_argument("--restore-field", metavar="字段名或工作表!D行号", action="append", default=[])
    correction.add_argument("--replace-text", nargs=2, metavar=("原说明", "新说明"), action="append", default=[],
                            help="替换驱动或仿真中唯一出现的不含数字或公式的说明")
    correction.add_argument("--actor", required=True, metavar="订正者")
    correction.add_argument("--test-user", action="store_true", help="记录订正者为测试用户")
    correction.add_argument("--reason", required=True, metavar="订正依据")
    for command in (review, inspect, amend, correction):
        command.add_argument("name", metavar="项目名")
        for option in ("--record", "--request", "--result"):
            command.add_argument(option, default=None, metavar="摘要（省略自动取最新）")

    revise = commands.add_parser("revise", help="增列获准的轮心高度差观测并展示修订版")
    revise.add_argument("name", metavar="项目名")
    revise.add_argument("--design", default=None, metavar="当前设计摘要（省略自动取最新）")
    revise.add_argument("--request-text", required=True, metavar="用户修改请求原文")
    revise.add_argument("--add-observation", choices=["nose-height-difference"], required=True)
    revise.add_argument("--nose-part", metavar="鼻轮组部件编号")
    revise.add_argument("--front-part", metavar="前主轮组部件编号")

    confirm = commands.add_parser("confirm", help="明确批准已展示的当前整车设计及参数")
    confirm.add_argument("name", metavar="项目名")
    confirm.add_argument("--design", default=None, metavar="当前设计摘要（省略自动取最新）")
    confirm.add_argument("--actor", required=True, metavar="确认者")
    confirm.add_argument("--test-user", action="store_true", help="记录确认者为测试用户")
    confirm.add_argument("--approve", action="store_true", help="明确批准所选整车设计及参数")


def _resolve_review_args(args, project):
    from .v13_project_cli import resolve_design_id, resolve_reply_binding
    if args.command in {"review", "inspect-design", "amend-design", "review-correction"}:
        want_inspection = args.command in {"inspect-design", "amend-design", "review-correction"}
        record_id, request_id, result_id = resolve_reply_binding(
            project, args.record, args.request, args.result, inspection=want_inspection
        )
        args.record, args.request, args.result = record_id, request_id, result_id
    elif args.command in {"revise", "confirm"}:
        args.design = resolve_design_id(project, args.design)


def run_review_command(args, project):
    _resolve_review_args(args, project)
    if args.command == "inspect-design":
        return _inspect_design(project, args.record, args.request, args.result, summary=getattr(args, "summary", False))
    with _transaction(project) as (directory, connection):
        if args.command == "review-correction":
            previous = _current(connection)
            if previous is None:
                cmd = cli_cmd()
                raise ValueError(
                    "须先展示当前未确认的设计版本，才能使用 review-correction 订正其后的后续待澄清回复；"
                    f"若首轮回复即为待澄清，请先运行 {cmd} inspect-design 查看缺项，再用 {cmd} correct-design 发起纠错。"
                )
            if locate_saved(directory, "确认", previous).exists():
                raise ValueError(
                    "须先展示当前设计，且当前设计仍未确认（已确认版本不能再用 review-correction 覆盖；"
                    "如需调整请新建项目或新输入快照）。"
                )
            _, parent = _display(directory, previous)
            _check_lineage(project, directory, previous, parent)
            binding = (args.record, args.request, args.result)
            request = {"订正者": args.actor.strip(), "测试用户": args.test_user, "依据": args.reason.strip(),
                       "恢复字段": args.restore_field, "替换文字": args.replace_text}
            change = parent["修改"] or {}
            if (tuple(parent[key] for key in REPLY_BINDINGS) == binding and change.get("操作") == USER_CORRECTION
                    and all(change[key] == value for key, value in request.items())):
                _show(directory, previous)
                return 0
            corrected = _corrected_review(project, binding, parent, previous, request)
            _require_latest_followup(project, corrected)
            design_id = _publish(directory, corrected)
            _set_current(connection, design_id)
            _show(directory, design_id)
            return 0

        if args.command in {"review", "amend-design"}:
            binding = (args.record, args.request, args.result)
            design_id = _current(connection)
            if design_id is None:
                if args.command == "amend-design":
                    version = _amended_reply(project, *binding, args.amendment)
                else:
                    version = _reply(project, *binding)
                design_id = _publish(directory, version)
                _set_current(connection, design_id)
            else:
                _, current = _display(directory, design_id)
                current_binding = tuple(current[key] for key in REPLY_BINDINGS)
                if args.command == "amend-design":
                    if current_binding != binding or current.get(AMENDMENT_ID) != _id(args.amendment):
                        raise ValueError("项目已有当前设计。一次本地修订只能从尚未发布的原草案开始。")
                    _check_lineage(project, directory, design_id, current)
                elif current_binding != binding:
                    candidate_version = _reply(project, *binding)
                    same_input = (current["输入记录"], current["请求SHA256"]) == tuple(binding[:2])
                    newer_followup = (
                        current.get("来源") == "DeepSeek 实际调用"
                        and candidate_version.get("来源") == "DeepSeek 实际调用"
                        and _followup_number(candidate_version.get("回复登记")) > _followup_number(current.get("回复登记"))
                    )
                    if same_input and newer_followup:
                        trigger_failure = None
                        if locate_saved(directory, "确认", design_id).exists():
                            trigger_failure = find_design_verification_failure(project, design_id)
                            if trigger_failure is None:
                                raise ValueError(
                                    "当前设计已确认，尚无仿真或判读失败证据，不能由新的后续回复覆盖。"
                                    "如需调整请新建项目或新输入快照。"
                                )
                        _check_lineage(project, directory, design_id, current)
                        continued = _followup_review(
                            project, binding, current, design_id, trigger_failure=trigger_failure,
                        )
                        design_id = _publish(directory, continued)
                        _set_current(connection, design_id)
                    elif (same_input and current.get("来源") == "DeepSeek 实际调用"
                          and candidate_version.get("来源") == "DeepSeek 实际调用"):
                        raise ValueError("所选回复不晚于当前展示版本。请审阅最新后续纠错回复或继续已有版本。")
                    else:
                        raise ValueError("已有其他输入所对应的当前设计。请在对应项目中继续已有版本。")
                else:
                    _check_lineage(project, directory, design_id, current)
            _show(directory, design_id)
            return 0

        design_id = args.design
        _require_current(connection, design_id)
        display, version = _display(directory, design_id)
        _check_lineage(project, directory, design_id, version)
        if args.command == "revise":
            amended = _observation(version, args.request_text, args.nose_part, args.front_part)
            amended["上一版"] = design_id
            new_id = _publish(directory, amended)
            _set_current(connection, new_id)
            _show(directory, new_id)
            return 0

        if not args.approve or not args.actor.strip():
            raise ValueError("请填写确认者并用 --approve 明确批准所选整车设计及参数。")
        if version["来源"] == "离线人工样本" and not args.test_user:
            raise ValueError("离线人工样本须以 --test-user 标明测试用户确认。")
        folder = locate_saved(directory, "确认", design_id)
        if folder.exists():
            receipt = _confirmed(directory, design_id, version)["确认回执"]
            if (receipt["确认者"], receipt["测试用户"]) != (args.actor.strip(), args.test_user):
                raise ValueError("该版已有另一身份的确认回执。")
            print(f"已记录同一版确认：{folder / RECEIPT}")
            return 0

        record = _local(_local(project, "读表记录"), version["输入记录"])
        _, _, entries = bound_request(record, version["请求SHA256"], TEMPLATE, FORM)
        feedback = wheel_feedback(version["整车候选"], entries)
        if feedback and feedback["问题"]:
            raise ValueError("控制方案尚未通过轮缘反馈核对。" + "；".join(feedback["问题"]))

        receipt = {key: version[key] for key in ("项目", "输入记录", "请求SHA256", "原始回复SHA256", "来源")}
        receipt.update({"设计SHA256": design_id, "确认": "明确批准整车设计及参数",
                        "确认者": args.actor.strip(), "测试用户": args.test_user,
                        "确认UTC": datetime.now(timezone.utc).isoformat(),
                        "展示校验SHA256": _digest(_read(display, DISPLAY))})
        folder = save_files(directory, "确认", {RECEIPT: json_bytes(receipt),
                            CONFIRMED: json_bytes({"确认回执": receipt, "设计版本": version}),
                            "确认设计.txt": _confirmed_text(receipt, display)}, design_id)
        print(f"整车设计已确认：{folder / RECEIPT}\n供代码生成的设计：{folder / CONFIRMED}")
        return 0
