"""绑定一次预览，保存原始服务回复，再检查整车方案是否具备审阅材料。"""

from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import sys

if __package__:
    from .design_contract import (
        assess_design, explain_design_issue, normalize_source,
        summarize_passed_checks, wheel_feedback,
    )
    from .design_request import (
        REQUEST_FILE, build_request, io_path, json_bytes, locate_saved, locked_conflicts,
        read_snapshot, reviewed_request_bytes, save_files,
    )
    from .model_settings import MIN_OUTPUT_TOKENS, SUPPORTED_MODELS
    from .v13_project_cli import cli_cmd, ps_quote_arg
else:
    from design_contract import (
        assess_design, explain_design_issue, normalize_source,
        summarize_passed_checks, wheel_feedback,
    )
    from design_request import (
        REQUEST_FILE, build_request, io_path, json_bytes, locate_saved, locked_conflicts,
        read_snapshot, reviewed_request_bytes, save_files,
    )
    from model_settings import MIN_OUTPUT_TOKENS, SUPPORTED_MODELS
    from v13_project_cli import cli_cmd, ps_quote_arg


def _resolve_preview_dir(record: Path, request_id: str) -> tuple[Path, str]:
    if re.fullmatch("[a-f0-9]{64}", request_id):
        return locate_saved(record, "预览", request_id), request_id
    if re.fullmatch("[a-f0-9]{8,63}", request_id):
        matches = [p for p in record.glob("预览-*") if p.is_dir() and p.name.removeprefix("预览-").startswith(request_id)]
        if len(matches) == 1:
            req_file = matches[0] / REQUEST_FILE
            if req_file.is_file():
                full = sha256(io_path(req_file).read_bytes()).hexdigest()
                if full.startswith(request_id):
                    return matches[0], full
    raise ValueError("请指定本次预览的有效请求摘要（完整 64 位或至少 8 位唯一前缀）。")


def bound_request(record, request_id, template, form_name):
    preview, request_id = _resolve_preview_dir(record, request_id)
    request_file = preview / REQUEST_FILE
    if preview.resolve().parent != record.resolve() or request_file.resolve().parent != preview.resolve():
        raise ValueError("请求须属于当前项目所选快照。")
    design, fields = read_snapshot(record, template, form_name)
    if locked_conflicts(fields, design["任务原文"]):
        raise ValueError("输入有未澄清的锁定值冲突。")
    payload = reviewed_request_bytes(io_path(request_file), request_id)
    req_obj = json.loads(payload)
    req_model = req_obj.get("model")
    req_max = req_obj.get("max_tokens")
    valid_payloads = [
        json_bytes(build_request(design, fields, historical=True, include_na_hint=False)),
        json_bytes(build_request(design, fields, historical=True, include_na_hint=True)),
    ]
    if req_model in SUPPORTED_MODELS:
        for include_na_hint in (True, False):
            valid_payloads.append(json_bytes(build_request(
                design, fields, model=req_model, stream=True, include_na_hint=include_na_hint,
            )))
            valid_payloads.append(json_bytes(build_request(
                design, fields, model=req_model, stream=False, include_na_hint=include_na_hint,
            )))
            model_max = SUPPORTED_MODELS[req_model]["max_output_tokens"]
            if type(req_max) is int and MIN_OUTPUT_TOKENS <= req_max <= model_max and req_max != model_max:
                valid_payloads.append(json_bytes(build_request(
                    design, fields, model=req_model, stream=True, max_tokens=req_max,
                    include_na_hint=include_na_hint,
                )))
                valid_payloads.append(json_bytes(build_request(
                    design, fields, model=req_model, stream=False, max_tokens=req_max,
                    include_na_hint=include_na_hint,
                )))
    if payload not in valid_payloads:
        raise ValueError("该正文与当前快照或整车设计要求不符，请重新预览。")
    entries = json.loads(req_obj["messages"][1]["content"])["规格填写.xlsx"]
    return preview, payload, entries


def strict_json(raw):
    def unique(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError(f"JSON 含重复字段 {key!r}")
            obj[key] = value
        return obj

    def invalid(number):
        raise ValueError(f"JSON 含非有限数值 {number}")

    def finite(number):
        value = float(number)
        if not math.isfinite(value):
            invalid(number)
        return value

    return json.loads(raw, object_pairs_hook=unique, parse_constant=invalid, parse_float=finite)


_JSON_FENCE = re.compile(r"^\s*```(?:json|JSON)?[ \t]*(?:\r?\n)?(.*?)(?:\r?\n)?[ \t]*```\s*$", re.DOTALL)


def _strip_markdown_fence(content: str) -> tuple[str, bool]:
    """容错剥离外层成对 Markdown JSON 围栏；不处理未闭合的截断围栏。"""
    match = _JSON_FENCE.match(content)
    if match is None:
        return content, False
    return match.group(1), True


def _strip_trailing_commas(text: str) -> tuple[str, int]:
    """仅移除 JSON 字符串字面量外部、位于有效元素后且后方仅跟空白与 ']' 或 '}' 的无害尾逗号。"""
    out = []
    in_string = False
    escape = False
    last_sig = None
    removed = 0
    n = len(text)
    for idx, ch in enumerate(text):
        if in_string:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
                last_sig = '"'
            continue
        if ch == '"':
            in_string = True
            escape = False
            out.append(ch)
            last_sig = '"'
            continue
        if ch == "," and last_sig not in (None, "[", "{", ","):
            look = idx + 1
            while look < n and text[look] in " \t\r\n":
                look += 1
            if look < n and text[look] in "]}":
                removed += 1
                continue
        out.append(ch)
        if ch not in " \t\r\n":
            last_sig = ch
    return ("".join(out), removed) if removed else (text, 0)


def _completed_design(content, report):
    """容错清理字符串字面量外的无害尾逗号，并在需要时仅恢复整车设计与顶层判据间遗漏的一个右括号。"""
    try:
        return strict_json(content)
    except json.JSONDecodeError as first_error:
        cleaned, trailing_removed = _strip_trailing_commas(content)
        if trailing_removed:
            try:
                candidate = strict_json(cleaned)
            except json.JSONDecodeError as second_error:
                working = cleaned
                error = second_error
            else:
                report["读回格式整理"] = {
                    "清理尾逗号数": trailing_removed,
                    "说明": f"已清理 {trailing_removed} 处字符串字面量外的无害 JSON 尾逗号。原始回复已保留。",
                }
                return candidate
        else:
            working = content
            error = first_error

    if error.pos < len(working.rstrip()) or error.msg != "Expecting ',' delimiter":
        raise error
    boundary = re.compile(r',\s*"(?:入模数值参数|完成判据|所需观测)"\s*:')
    marks = list(boundary.finditer(working))
    if len(marks) < 2:
        raise error
    matches = []
    for mark in marks:
        try:
            recovered = strict_json(working[:mark.start()] + "}" + working[mark.start():])
        except ValueError:
            continue
        if (isinstance(recovered, dict) and isinstance(recovered.get("整车设计"), dict)
                and isinstance(recovered.get("完成判据"), list) and isinstance(recovered.get("所需观测"), list)
                and isinstance(recovered["整车设计"].get("仿真表达"), list)
                and "入模数值参数" not in recovered["整车设计"]):
            matches.append((mark.start(), recovered))
    if len(matches) != 1:
        raise error
    offset, candidate = matches[0]
    info = {"位置": offset, "补入字符": "}", "说明": "整车设计对象在顶层入模数值参数、判据或观测前缺一个闭合符。原始回复已保留。"}
    if trailing_removed:
        info["清理尾逗号数"] = trailing_removed
        info["说明"] = f"已清理 {trailing_removed} 处字符串字面量外 JSON 尾逗号，并在整车设计对象闭合处补入一个右括号。原始回复已保留。"
    report["读回格式整理"] = info
    return candidate


def read_completion(
    raw,
    entries,
    report,
    *,
    normalize_layout=True,
    normalize_na=None,
    verify_feedback=True,
    strict_connections=False,
    require_v14_wheel_fields=None,
):
    envelope = strict_json(raw)
    if not isinstance(envelope, dict):
        raise ValueError("服务回复须为 JSON 对象。")
    report["请求标识"] = envelope.get("id")
    report["用量"] = envelope.get("usage")
    report["返回模型"] = envelope.get("model")
    if "error" in envelope:
        raise ValueError("服务返回错误，详见已保存的原始回复。")
    choices = envelope.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        raise ValueError("服务回复缺少唯一的 choices 项。")
    choice = choices[0]
    report["结束原因"] = choice.get("finish_reason")
    if report["结束原因"] != "stop":
        raise ValueError(f"回复未完整结束（{report['结束原因']}）。")
    message = choice.get("message")
    if not isinstance(message, dict) or not isinstance(message.get("content"), str):
        raise ValueError("服务回复缺少 message.content。")
    if message.get("role", "assistant") != "assistant":
        raise ValueError("回复消息角色无效。")
    raw_content = message["content"]
    if normalize_layout:
        inner_content, stripped_fence = _strip_markdown_fence(raw_content)
        candidate = _completed_design(inner_content, report)
        if stripped_fence:
            if isinstance(report.get("读回格式整理"), dict):
                report["读回格式整理"]["去除围栏"] = True
            else:
                report["读回格式整理"] = {
                    "去除围栏": True,
                    "说明": "已去除外层 Markdown JSON 围栏。原始回复已保留。",
                }
    else:
        candidate = strict_json(raw_content)
    if not isinstance(candidate, dict):
        raise ValueError("整车设计回复须为 JSON 对象。")
    if normalize_layout:
        if "字段引用" in candidate:
            if "字段清单" in candidate or "逐行引用" in candidate:
                raise ValueError("字段引用的来源不唯一。")
            candidate["逐行引用"] = candidate.pop("字段引用")
        if "仿真表达" in candidate and isinstance(candidate.get("整车设计"), dict):
            expressions = candidate.pop("仿真表达")
            design = candidate["整车设计"]
            if "仿真表达" in design and design["仿真表达"] != expressions:
                raise ValueError("两处仿真表达的内容不一致。")
            design["仿真表达"] = expressions
        if isinstance(candidate.get("整车设计"), dict) and "入模数值参数" in candidate["整车设计"]:
            nested_params = candidate["整车设计"].pop("入模数值参数")
            if "入模数值参数" in candidate and candidate["入模数值参数"] != nested_params:
                raise ValueError("两处入模数值参数的内容不一致。")
            candidate["入模数值参数"] = nested_params
            if isinstance(report.get("读回格式整理"), dict):
                report["读回格式整理"]["提升入模数值参数"] = True
            else:
                report["读回格式整理"] = {
                    "提升入模数值参数": True,
                    "说明": "已将误嵌套在整车设计内的入模数值参数提升至顶层。原始回复已保留。",
                }
    rows_key = candidate.get("字段清单")
    if isinstance(rows_key, list) and rows_key and all(isinstance(row, list) for row in rows_key) and "逐行引用" not in candidate:
        candidate["逐行引用"] = candidate.pop("字段清单")
    if "逐行引用" in candidate:
        if "字段清单" in candidate or not isinstance(candidate["逐行引用"], list):
            raise ValueError("逐行引用的结构或来源不唯一。")
        rows = []
        for item in candidate.pop("逐行引用"):
            if not isinstance(item, list) or len(item) != 7:
                raise ValueError("逐行引用须包含行序及六项决定。")
            idx, source, value, unit, reason, usage, impact = item
            if type(idx) is not int or not 1 <= idx <= len(entries):
                raise ValueError("字段引用序号越界。")
            ref = entries[idx - 1]
            if normalize_layout and isinstance(reason, str) and reason.startswith("@I；"):
                reason = "；".join(str(part) for part in (ref["I 本次依据"], reason[3:]) if part)
            rows.append({"填写页": ref["填写页"], "行": ref["行"], "字段名": ref["B 字段"],
                         "用户原值": ref["D 用户原值"], "来源类别": source,
                         "候选值": ref["D 用户原值"] if value == "@D" else value,
                         "单位": (ref["C 所选口径"] or ref["模板单位或口径"]) if unit == "@U" else unit,
                         "依据与假设": ref["I 本次依据"] if reason == "@I" else reason,
                         "用途": ref["J 用途"] if usage == "@J" else usage, "待核影响": impact})
        candidate["字段清单"] = rows
    if "沿用原表给定值" in candidate:
        if candidate.pop("沿用原表给定值") is not True:
            raise ValueError("沿用原表给定值须显式为 true。")
        fields = candidate.setdefault("字段清单", [])
        if not isinstance(fields, list) or any(not isinstance(row, dict) for row in fields):
            raise ValueError("字段清单须为逐项记录。")
        # 明确返回的记录（含冲突）照常校验。只补原表已经给出的项。
        provided = [(r.get("填写页"), r.get("行"), r.get("字段名")) for r in fields]
        for ref in entries:
            page, number, name = ref["填写页"], ref["行"], ref["B 字段"]
            if ((page, number, name) in provided or ref["D 用户原值"] is None
                    or ref["G 用户状态"] not in {"用户已给", "用户锁定"}):
                continue
            fields.append({"填写页": page, "行": number, "字段名": name, "用户原值": ref["D 用户原值"],
                           "来源类别": "用户给定", "候选值": ref["D 用户原值"],
                           "单位": ref["C 所选口径"] or ref["模板单位或口径"],
                           "依据与假设": ref["I 本次依据"] or f"{page}!D{number}",
                           "用途": ref["J 用途"] or name, "待核影响": None})
        order = {(ref["填写页"], ref["行"], ref["B 字段"]): idx for idx, ref in enumerate(entries)}
        fields.sort(key=lambda r: order.get((r.get("填写页"), r.get("行"), r.get("字段名")), len(entries))
                    if isinstance(r.get("填写页"), str) and type(r.get("行")) is int and isinstance(r.get("字段名"), str) else len(entries))
    if normalize_layout and isinstance(candidate.get("字段清单"), list):
        entry_by_key = {
            (ref["填写页"], ref["行"], ref["B 字段"]): ref
            for ref in entries
        }
        for row in candidate["字段清单"]:
            if not isinstance(row, dict):
                continue
            ref = entry_by_key.get((row.get("填写页"), row.get("行"), row.get("字段名")))
            if ref is not None:
                if row.get("候选值") == "@D":
                    row["候选值"] = ref["D 用户原值"]
                if row.get("单位") == "@U":
                    row["单位"] = ref["C 所选口径"] or ref["模板单位或口径"]
                if row.get("依据与假设") == "@I":
                    row["依据与假设"] = ref["I 本次依据"]
                elif isinstance(row.get("依据与假设"), str) and row["依据与假设"].startswith("@I；"):
                    row["依据与假设"] = "；".join(
                        str(part) for part in (ref["I 本次依据"], row["依据与假设"][3:]) if part
                    )
                if row.get("用途") == "@J":
                    row["用途"] = ref["J 用途"]
            if isinstance(row.get("来源类别"), str):
                row["来源类别"] = normalize_source(row["来源类别"])
    effective_normalize_na = normalize_layout if normalize_na is None else normalize_na
    feedback = wheel_feedback(candidate, entries) if verify_feedback else None
    if feedback:
        report["轮缘反馈核对"] = feedback
    report.update(assess_design(
        candidate,
        entries,
        verify_feedback=False,
        strict_connections=strict_connections,
        normalize_na=effective_normalize_na,
        require_v14_wheel_fields=require_v14_wheel_fields,
    ))
    if feedback and feedback["问题"]:
        report["缺项"].extend(feedback["问题"])
        report["状态"] = "设计待澄清"
    return candidate


def _is_interactive_tty() -> bool:
    if os.environ.get("V13_CHAT_ACTIVE") == "1":
        return False
    try:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except Exception:
        return False


def _print_clarification_summary(
    project_name: str | None,
    candidate: dict | None,
    entries: list,
    report: dict,
    cmd: str,
) -> None:
    passed = summarize_passed_checks(candidate, entries, report.get("缺项"), report=report)
    if passed:
        print("\n[已通过的物理与拓扑检查]")
        for item in passed:
            print(f"  [PASS] {item}")

    issues = report.get("缺项") or []
    print(f"\n[待修正 / 待澄清原因（共 {len(issues)} 条）]")
    for idx, issue in enumerate(issues, 1):
        exp = explain_design_issue(str(issue))
        print(f"  {idx}. {exp['headline']}")
        if exp["raw"] != exp["headline"]:
            print(f"     原始校验：{exp['raw']}")
        print(f"     修正建议：{exp['hint']}")

    if project_name:
        print("\n[下一步可执行命令]")
        print(f'  1) 查看卡片式设计草案摘要（0 费用只读）：{cmd} inspect-design "{project_name}" --summary')
        print(f'  2) 按缺项发起修正（消耗 1 次纠错 API）：{cmd} correct-design "{project_name}" --issue "按缺项修正" --live')
        print(f'  3) 附带自定义意见修正（消耗 1 次纠错 API）：{cmd} correct-design "{project_name}" --feedback "<你的修改意见>" --live')


def _run_clarification_menu(
    project_name: str,
    candidate: dict,
    report: dict,
    entries: list,
    cmd: str,
) -> None:
    if __package__:
        from .design_review import render_design_summary_card
    else:
        from design_review import render_design_summary_card

    print("\n--- 交互式下一步选择（以下选项均不自动触发付费 API） ---")
    print("  [1] 原地查看升级版卡片式设计草案摘要（0 费用只读）")
    print("  [2] 输出“按缺项修正”的完整 PowerShell 命令与说明")
    print("  [3] 输入自定义修改意见，拼出可直接复制的修正命令")
    print("  [0 / 回车 / q] 退出返回终端")
    while True:
        try:
            choice = input("请选择 [1/2/3/0，留空回车退出]：").strip()
        except (KeyboardInterrupt, EOFError):
            print("\n已退出交互引导。")
            return
        low = choice.lower()
        if low in {"", "0", "q", "quit", "exit", "退出"}:
            return
        if choice == "1":
            print()
            print(render_design_summary_card(project_name, candidate, report, entries=entries))
            print()
            continue
        if choice == "2":
            print("\n按缺项发起修正（复制下方命令在终端执行；执行将消耗 1 次项目预算内纠错 API）：")
            print(f'  {cmd} correct-design "{project_name}" --issue "按缺项修正" --live\n')
            print("已返回 PowerShell 终端，可直接复制上方命令粘贴执行。")
            break
        if choice == "3":
            try:
                feedback_text = input("请输入你的自定义修改意见（留空回车返回菜单，输入 q 退出）：").strip()
            except (KeyboardInterrupt, EOFError):
                print("\n已退出交互引导。")
                return
            if not feedback_text:
                continue
            if feedback_text.lower() in {"q", "quit", "exit"}:
                return
            escaped = ps_quote_arg(feedback_text)
            print("\n附带自定义意见的修正命令（复制下方命令在终端执行；执行将消耗 1 次项目预算内纠错 API）：")
            print(f'  {cmd} correct-design "{project_name}" --feedback "{escaped}" --live\n')
            print("已返回 PowerShell 终端，可直接复制上方命令粘贴执行。")
            break
        print("输入无效：请输入 1、2、3 或 0（直接按回车 / 输入 q 退出）。")


def save_completion(
    preview: Path,
    raw: bytes,
    entries: list,
    *,
    fixture: bool,
    slot_name: str | None = None,
    parent_draft_sha: str | None = None,
    interactive: bool | None = None,
    extra_validator=None,
    result_holder: dict | None = None,
):
    raw_digest = sha256(raw).hexdigest()
    source = "离线人工样本" if fixture else "DeepSeek 实际调用"
    response = save_files(preview, source, {"原始回复.json": raw}, raw_digest)
    request_file = preview / REQUEST_FILE
    request_sha = (sha256(io_path(request_file).read_bytes()).hexdigest()
                   if io_path(request_file).is_file() else preview.name.removeprefix("预览-"))
    strict_conn = False
    require_v14_wheel = True
    if io_path(request_file).is_file():
        try:
            sys_prompt = json.loads(io_path(request_file).read_bytes())["messages"][0]["content"]
            strict_conn = "端点端口" in sys_prompt
            # G4: V14 新项目一律强制校验轮组[].部件编号与每轮额定扭矩；仅历史 V13 旧提示词保持兼容
            require_v14_wheel = ("部件编号" in sys_prompt) or ("每轮额定扭矩" in sys_prompt) or strict_conn
        except (OSError, ValueError, KeyError, IndexError):
            strict_conn = False
            require_v14_wheel = True
    report = {
        "来源": source, "输入记录": preview.parent.name, "请求SHA256": request_sha,
        "原始回复SHA256": raw_digest, "请求标识": None, "用量": None, "已确认": False,
        "结构化连接检查": strict_conn,
        "V14轮组字段校验": require_v14_wheel,
    }
    if slot_name:
        report["调用登记"] = slot_name
    if parent_draft_sha:
        report["基准草案SHA256"] = parent_draft_sha
    files = {}
    candidate = None
    try:
        candidate = read_completion(
            raw,
            entries,
            report,
            strict_connections=strict_conn,
            require_v14_wheel_fields=require_v14_wheel,
        )
    except (ValueError, RecursionError) as error:
        report.update({"状态": "回复读取失败", "缺项": [str(error)]})
        exit_code = 1
    else:
        if callable(extra_validator):
            extra_issues = list(extra_validator(candidate) or [])
            if extra_issues:
                report.setdefault("缺项", [])
                report["缺项"].extend(extra_issues)
                report["用户锁定值被改拦截"] = extra_issues
                report["状态"] = "设计待澄清"
        files["设计草案.json"] = json_bytes(candidate)
        exit_code = 0 if report["状态"] == "可供审阅" else 2
    files["读回结果.json"] = json_bytes(report)
    result_digest = sha256(files["读回结果.json"]).hexdigest()
    # 原文和核查同属一个预览；报告中的摘要关联原文，避免 Windows 路径多嵌套一层。
    result = save_files(preview, "核查", files, result_digest)
    if isinstance(result_holder, dict):
        result_holder.update({
            "exit_code": exit_code,
            "candidate": candidate,
            "report": report,
            "result_dir": result,
            "result_digest": result_digest,
        })
    cmd = cli_cmd()
    print(f"来源：{source}\n原始回复：{response / '原始回复.json'}\n读回结果：{result / '读回结果.json'}")
    print(f"读回结果SHA256：{result_digest}")
    print(f"设计状态：{report['状态']}")
    normalizations = report.get("自动归一化")
    if isinstance(normalizations, list) and normalizations:
        print(f"自动归一化提醒（共 {len(normalizations)} 项，原说明已保留）：")
        for item in normalizations:
            if isinstance(item, dict):
                print(f"  · {item.get('位置')}：{item.get('原候选值')!r} -> null（{item.get('说明', '')}）")
    project_name = preview.parent.parent.parent.name if preview.parent.parent.name == "读表记录" else None
    if exit_code == 2:
        _print_clarification_summary(project_name, candidate, entries, report, cmd)
        use_interactive = _is_interactive_tty() if interactive is None else bool(interactive)
        if use_interactive and project_name and isinstance(candidate, dict):
            _run_clarification_menu(project_name, candidate, report, entries, cmd)
    else:
        for issue in report["缺项"]:
            print(f"  · {issue}")
        if project_name and exit_code == 0:
            print(f'下一步：{cmd} review "{project_name}" --brief')
    return exit_code
