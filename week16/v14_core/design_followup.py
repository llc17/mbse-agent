"""在同一已批准包中取得后续产品回复。每个请求的正文、启动和服务原文均可复查。"""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import inspect
import json
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

from .design_http import (
    ACTION, HISTORICAL_BUDGET_ID, allocation, api_key, is_confirmed_unsent_failure, local_dir,
    read_transport_error,
)
from .design_request import effective_max_output, estimate_prompt_tokens, io_path, json_bytes, locate_saved
from .design_runtime import read_completion, strict_json
from .model_settings import MAX_OUTPUT_TOKENS, SUPPORTED_MODELS, model_settings, require_current_model, streaming_settings
from .v14_budget import (
    collect_merged_usage,
    format_unresolved_slots_block,
    normalize_budget,
    resolve_budget_file,
)


SOURCE_REPAIRS = {"SysML源码纠错": "sysml", "Modelica源码纠错": "modelica"}
CONTROL_LOOP_ACTION = "Modelica控制闭环纠错"


def object_at(path):
    return strict_json(path.read_bytes())


def usage(project, *, auto_release_unsent: bool = True):
    """合并统计三类记录目录（首次整车设计 / 后续-XX / 控制重写/请求-XX）的共享预算用量与未明槽位（G8+G13）。"""
    merged = collect_merged_usage(Path(project), auto_release_unsent=auto_release_unsent)
    src_repairs = int(merged["source_repairs_used"])
    src_rounds = int(src_repairs > 0)
    total_repairs = int(merged["total_repairs_used"])
    return {
        "请求": int(merged["requests_used"]),
        "纠错": total_repairs,
        "纠错轮数": total_repairs - src_repairs + src_rounds,
        "纠错请求次数": total_repairs,
        "设计纠错请求次数": int(merged["design_repairs_used"]),
        "控制重写纠错次数": int(merged["control_rewrite_repairs_used"]),
        "按动作纠错": dict(merged["repairs_by_action"]),
        "源码纠错轮数": src_rounds,
        "源码纠错请求次数": src_repairs,
        "输入": int(merged["input_tokens"]),
        "输出": int(merged["output_tokens"]),
        "估算费用USD上界": merged["estimated_cost_usd"],
        "按目录统计": merged["by_directory"],
        "未明槽位": merged["unresolved_slots"],
        "已自动释放未外发槽位": merged["released_unsent_slots"],
    }


def _usage(slots):
    totals = {"请求": 0, "纠错": 0, "纠错轮数": 0, "纠错请求次数": 0,
              "源码纠错轮数": 0, "源码纠错请求次数": 0,
              "输入": 0, "输出": 0, "估算费用USD上界": Decimal(0)}
    for slot in slots:
        if not slot.is_dir():
            continue
        meta = object_at(slot / "启动.json")
        auth = meta["执行授权"]
        count_in, count_out = auth["输入上限"], auth["输出上限"]
        has_receipt = (slot / "响应" / "HTTP.json").is_file()
        if has_receipt:
            _, raw = _verified_receipt(slot, meta["请求SHA256"])
            envelope = strict_json(raw)
            measured = envelope.get("usage") if isinstance(envelope, dict) else None
            if isinstance(measured, dict) and all(type(measured.get(k)) is int and measured[k] >= 0
                                                   for k in ("prompt_tokens", "completion_tokens")):
                count_in, count_out = measured["prompt_tokens"], measured["completion_tokens"]
        totals["请求"] += 1
        totals["纠错"] += int("纠错" in auth["动作"])
        totals["源码纠错请求次数"] += int(auth["动作"] in SOURCE_REPAIRS)
        totals["输入"] += count_in
        totals["输出"] += count_out
        slot_fee = (count_in * Decimal(str(auth["输入单价USD每百万"])) +
                    count_out * Decimal(str(auth["输出单价USD每百万"]))) / 1000000
        if not has_receipt and "费用保守预留USD" in meta:
            try:
                reserved_fee = Decimal(str(meta["费用保守预留USD"]))
                if reserved_fee.is_finite() and reserved_fee >= 0:
                    slot_fee = min(slot_fee, reserved_fee)
            except InvalidOperation:
                pass
        totals["估算费用USD上界"] += slot_fee
    totals["源码纠错轮数"] = int(totals["源码纠错请求次数"] > 0)
    totals["纠错请求次数"] = totals["纠错"]
    totals["纠错轮数"] = totals["纠错"] - totals["源码纠错请求次数"] + totals["源码纠错轮数"]
    return totals


def audit(project):
    root = project / "执行记录"
    calls = []
    for slot in [root / ACTION, *sorted(root.glob("后续-[0-9][0-9]"))]:
        if not slot.is_dir():
            continue
        meta = object_at(slot / "启动.json")
        receipt = object_at(slot / "响应" / "HTTP.json")
        raw = read_response(slot, meta["请求SHA256"])
        envelope = strict_json(raw)
        calls.append({"动作": meta.get("动作", ACTION), "登记": slot.name, "请求SHA256": meta["请求SHA256"],
                      **receipt, "启动UTC": meta["启动UTC"], "请求标识": envelope["id"],
                      "返回模型": envelope.get("model"), "结束原因": envelope["choices"][0]["finish_reason"],
                      "用量": envelope["usage"]})
        if "补充授权" in meta["执行授权"]:
            calls[-1]["补充授权"] = meta["执行授权"]["补充授权"]
    totals = usage(project)
    totals["估算费用USD上界"] = str(totals["估算费用USD上界"])
    return {"项目": project.name, "调用": calls, "累计": totals,
            "金额口径": "服务回执提供 token，费用以批准的高峰未命中单价保守估算，实际账单金额未提供。"}


def _source_grant(project, limits, body):
    path = project / "执行授权" / "双源码纠错.json"
    if not path.is_file():
        return None
    grant = object_at(path)
    expected = {"状态": "已批准", "项目": project.name, "共享预算编号": limits["编号"],
                "模型": body["model"], "语言顺序": list(SOURCE_REPAIRS.values())}
    if (any(grant.get(key) != value for key, value in expected.items())
            or not grant.get("用户批准记录")
            or type(grant.get("轮数")) is not int or grant["轮数"] != 1
            or type(grant.get("请求次数")) is not int or not 2 == grant["请求次数"] <= limits["请求次数"]
            or type(grant.get("输入token")) is not int or not 0 < grant["输入token"] <= limits["输入token"]
            or type(grant.get("输出token")) is not int
            or not MAX_OUTPUT_TOKENS <= grant["输出token"] <= limits["输出token"]):
        raise ValueError("双源码纠错补充授权与已批准的范围不符。")
    try:
        fee = Decimal(str(grant.get("费用USD")))
    except InvalidOperation as exc:
        raise ValueError("双源码纠错补充授权费用字段无效。") from exc
    if not fee.is_finite() or not 0 < fee <= Decimal(str(limits["费用USD"])):
        raise ValueError("双源码纠错补充授权费用与已批准的范围不符。")
    start = datetime.fromisoformat(limits["开始UTC"])
    stop = datetime.fromisoformat(limits["截止UTC"])
    deadline = datetime.fromisoformat(grant["截止UTC"])
    if not all(point.tzinfo is not None for point in (start, stop, deadline)) or not start < deadline <= stop:
        raise ValueError("双源码纠错补充授权超出原执行窗口。")
    messages = body.get("messages")
    message = messages[-1] if messages else {}
    if not isinstance(message, dict) or message.get("role") != "user" or not isinstance(message.get("content"), str):
        raise ValueError("双源码纠错请求缺少绑定消息。")
    binding = strict_json(message["content"].encode())
    for field, key in (("design_sha256", "设计SHA256"), ("failed_manifest_sha256", "失败清单SHA256")):
        digest = grant.get(key)
        if (not isinstance(digest, str) or re.fullmatch(r"[a-f0-9]{64}", digest) is None
                or not isinstance(binding, dict) or binding.get(field) != digest):
            raise ValueError("双源码纠错请求与批准的设计或失败清单不符。")
    return grant


def _source_budget(grant, action, body, estimate, records):
    prior = [(slot, meta) for slot, meta in records if meta["动作"] in SOURCE_REPAIRS]
    previous_languages = [SOURCE_REPAIRS[meta["动作"]] for _, meta in prior]
    order = grant["语言顺序"]
    if previous_languages + [SOURCE_REPAIRS[action]] != order[:len(prior) + 1]:
        raise ValueError("双源码纠错须按批准顺序执行且每种语言只请求一次。")
    for slot, meta in prior:
        if meta["执行授权"].get("补充授权") != grant:
            raise ValueError("双源码纠错补充授权与本轮已有请求不一致。")
        response = strict_json(read_response(slot, meta["请求SHA256"]))
        choices = response.get("choices") if isinstance(response, dict) else None
        if (not isinstance(choices, list) or not choices or not isinstance(choices[0], dict)
                or choices[0].get("finish_reason") != "stop"):
            raise ValueError("首个语言请求未完整结束。")
    spent = _usage([slot for slot, _ in prior])
    if (len(prior) >= grant["请求次数"] or
            spent["输入"] + estimate > grant["输入token"] or
            spent["输出"] + body["max_tokens"] > grant["输出token"]):
        raise ValueError("双源码纠错补充预算不足。")
    return Decimal(str(grant["费用USD"])) - spent["估算费用USD上界"]


def request(project, record_id, first_sha, action, body, *, metadata=None):
    from .component_budget import ACTION as assembly_action
    source_repair = action in SOURCE_REPAIRS
    if not source_repair and action not in {
        "整车设计纠错", "双源码生成", "双源码纠错", assembly_action, CONTROL_LOOP_ACTION
    }:
        raise ValueError("动作超出本次执行范围。")
    budget_path, _ = resolve_budget_file(project)
    if budget_path is None:
        raise ValueError("未找到项目共享预算授权文件（执行授权/共享预算.json）。")
    raw_limits = object_at(budget_path)
    limits = normalize_budget(raw_limits)
    first = object_at(project / "执行授权" / "首次设计.json")
    allowed_model = limits.get("模型") if limits.get("模型") in SUPPORTED_MODELS else None
    require_current_model(body, allowed_model=allowed_model)
    if limits["编号"] == HISTORICAL_BUDGET_ID:
        raise ValueError("历史 Pro 共享预算须保留原用途。新的产品请求缺少本项目新授权。")
    if (limits["状态"], limits.get("项目"), limits.get("模型"), first["共享预算编号"], first["输入记录"],
            first["请求SHA256"], first["模型"]) != (
            "已批准", project.name, body["model"], limits["编号"], record_id, first_sha, body["model"]):
        raise ValueError("后续动作与已批准项目、模型或快照不符。")
    start = datetime.fromisoformat(limits["开始UTC"])
    stop = datetime.fromisoformat(limits["截止UTC"])
    if start.tzinfo is None or stop.tzinfo is None or start >= stop or first["截止UTC"] != limits["截止UTC"]:
        raise ValueError("共享预算和动作授权的执行窗口不一致。")
    grant = _source_grant(project, limits, body) if source_repair else None
    has_legacy_assembly_grant = (action == assembly_action
                                 and (project / "执行授权" / "组件装配.json").is_file())
    payload = json_bytes(body)
    digest = sha256(payload).hexdigest()
    root = local_dir(project, "执行记录")
    database = sqlite3.connect(root / "请求领取.sqlite", timeout=15)
    try:
        database.execute("BEGIN IMMEDIATE")
        first_launch = object_at(root / ACTION / "启动.json")
        if (first_launch["执行授权"] != first
                or (first_launch.get("共享预算") != raw_limits and normalize_budget(first_launch.get("共享预算") or {}) != limits)
                or first_launch["请求SHA256"] != first_sha):
            raise ValueError("已保存的首次请求与当前预算授权不符。")
        # G8+G13: 先扫描三类记录目录，自动释放确认未外发槽位，阻断任一目录的未明回执。
        spent = usage(project, auto_release_unsent=True)
        slots = sorted(root.glob("后续-[0-9][0-9]"))
        records = [(slot, object_at(slot / "启动.json")) for slot in slots if (slot / "启动.json").is_file()]
        for slot, meta in records:
            if meta["请求SHA256"] == digest and meta["动作"] == action:
                if has_legacy_assembly_grant:
                    from .component_budget import grant as assembly_grant
                    if meta["执行授权"].get("组件授权") != assembly_grant(project):
                        raise ValueError("装配动作已绑定不同授权。")
                if grant is not None and meta["执行授权"].get("补充授权") != grant:
                    raise ValueError("双源码纠错回执的补充授权与当前授权不一致。")
                if not (slot / "响应" / "HTTP.json").is_file():
                    raise ValueError("已有请求回执未明，先确认该请求的状态。")
                return read_response(slot, digest), slot
        if spent["未明槽位"]:
            raise ValueError(format_unresolved_slots_block(spent["未明槽位"]))
        if not start <= datetime.now(timezone.utc) < stop:
            raise ValueError("执行预算尚未开始或已截止。")
        estimate = 512 + sum(128 + len(m["content"].encode()) for m in body["messages"])
        # G8: 跨三目录合并统计总请求/token/费用，并按每动作独立控制纠错上限（默认每动作 3 次）。
        per_action_cap = int(limits.get("每动作纠错次数", min(limits["纠错轮数"], limits["纠错请求次数"])))
        action_repair_count = int(spent["按动作纠错"].get(action, 0))
        if (spent["请求"] >= limits["请求次数"] or
                (grant is None and "纠错" in action and action_repair_count >= per_action_cap) or
                estimate > min(limits["单次输入"], limits["输入token"] - spent["输入"]) or
                body["max_tokens"] > min(limits["单次输出"], limits["输出token"] - spent["输出"])):
            raise ValueError("累计次数、每动作纠错或 token 预算不足。")
        balance = Decimal(str(limits["费用USD"])) - spent["估算费用USD上界"]
        auth = dict(first, 动作=action, 请求SHA256=digest, 输入上限=estimate, 输出上限=body["max_tokens"],
                    请求超时秒=min(first["请求超时秒"], limits["请求超时秒"]))
        if has_legacy_assembly_grant:
            from .component_budget import request_grant
            permission = request_grant(project, body, estimate, records)
            balance = min(balance, Decimal(str(permission["费用USD"])))
            auth.update(截止UTC=permission["截止UTC"], 组件授权=permission,
                        请求超时秒=min(first["请求超时秒"], permission["请求超时秒"]))
        if grant is not None:
            balance = min(balance, _source_budget(grant, action, body, estimate, records))
            auth.update(截止UTC=grant["截止UTC"], 补充授权=grant,
                        请求超时秒=min(float(first["请求超时秒"]), limits["请求超时秒"]))
        auth["分配金额USD"] = str(balance)
        stop, timeout, reserve = allocation(auth, project, record_id, payload, action)
        if (stop - datetime.now(timezone.utc)).total_seconds() <= 0:
            raise ValueError("执行预算截止。")
        api_key()
        if (stop - datetime.now(timezone.utc)).total_seconds() <= 0:
            raise ValueError("出站前已到期。")
        next_num = max((_slot_order(s.name) for s in slots), default=0) + 1
        slot = local_dir(root, f"后续-{next_num:02}")
        with TemporaryDirectory(dir=root) as temp:
            staged = Path(temp) / "action"
            staged.mkdir()
            (staged / "出站请求.json").write_bytes(payload)
            launch_data = {
                "动作": action, "原始请求SHA256": first_sha, "请求SHA256": digest, "输入记录": record_id,
                "共享预算编号": limits["编号"], "启动UTC": datetime.now(timezone.utc).isoformat(),
                "费用保守预留USD": reserve, "执行授权": auth,
            }
            if isinstance(metadata, dict):
                for key, value in metadata.items():
                    if key not in launch_data and value is not None:
                        launch_data[key] = value
            (staged / "启动.json").write_bytes(json_bytes(launch_data))
            staged.rename(slot)
        database.commit()
    finally:
        database.close()
    remaining = (stop - datetime.now(timezone.utc)).total_seconds()
    if remaining <= 0:
        shutil.rmtree(slot, ignore_errors=True)
        raise ValueError("出站前已到期。")
    try:
        subprocess.run([sys.executable, "-X", "utf8", "-B", str(Path(__file__).with_name("design_http.py")), str(slot)],
                       input=payload, timeout=min(timeout, remaining), check=True)
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"未取得完整的传输回执（请求超时），请先核查 {slot}") from exc
    except subprocess.CalledProcessError as exc:
        unsent, err_info = is_confirmed_unsent_failure(slot, exc.returncode)
        if unsent:
            summary = err_info.get("错误摘要") or "本地网络连接失败"
            shutil.rmtree(slot)
            raise ValueError(
                f"本地建连失败（未向远端发出请求，已清理未外发启动记录并释放预算预留）：{summary}。"
                "请检查本机网络、DNS 或代理设置后重试。"
            ) from exc
        if err_info is None:
            err_info = read_transport_error(slot)
        detail = (
            f"（{err_info['错误摘要']}）"
            if isinstance(err_info, dict) and err_info.get("错误摘要")
            else ""
        )
        raise ValueError(f"未取得完整的传输回执{detail}，请先核查 {slot}") from exc
    return read_response(slot, digest), slot


def read_response(slot, digest):
    http, raw = _verified_receipt(slot, digest)
    if not 200 <= http["HTTP状态"] < 300:
        raise ValueError(f"HTTP {http['HTTP状态']}，见 {slot}")
    return raw


def _verified_receipt(slot, digest):
    http = object_at(slot / "响应" / "HTTP.json")
    raw = (slot / "响应" / "原始回复.json").read_bytes()
    if (http["请求SHA256"], http["原始回复SHA256"]) != (digest, sha256(raw).hexdigest()):
        raise ValueError("服务回执与请求或原始回复不符。")
    if type(http.get("HTTP状态")) is not int or not 100 <= http["HTTP状态"] <= 599:
        raise ValueError("已有请求的 HTTP 状态未明。")
    return http, raw


def _row_reference_draft(entries):
    suggestions = []
    for idx, entry in enumerate(entries, 1):
        state = entry.get("G 用户状态")
        if state in {"用户已给", "用户锁定"}:
            suggestions.append([idx, "用户给定", "@D", "@U", "@I" if entry.get("I 本次依据") else "本次表内给定",
                                "@J" if entry.get("J 用途") else "本次设计", None])
        elif state == "已有待核":
            suggestions.append([idx, "待核", None, "@U", None, "@J" if entry.get("J 用途") else "实物核对", "请填具体影响"])
        elif state == "委派 AI":
            suggestions.append([idx, "AI 推算", None, "@U", "请给出推导或适用假设", "@J" if entry.get("J 用途") else "本次设计", None])
        elif state == "仅有尺寸限制":
            suggestions.append([idx, "用户约束", "@D", "@U", "@I" if entry.get("I 本次依据") else "用户约束", "@J" if entry.get("J 用途") else "本次设计", None])
        elif state == "不适用":
            suggestions.append([idx, "不适用", None, None, None, None, None])
        else:
            suggestions.append([idx, "未指定", None, None, None, None, None])
    return suggestions


def _slot_order(name: str | None) -> int:
    if name == ACTION:
        return 0
    match = re.fullmatch(r"后续-(\d{2})", name or "")
    return int(match[1]) if match else -1


def _accepts_kwarg(fn, name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return True
    return name in sig.parameters or any(
        param.kind == inspect.Parameter.VAR_KEYWORD for param in sig.parameters.values()
    )


def load_revision_context(project, record_id, request_id, preview, entries) -> dict:
    """加载同 (record_id, request_id) 的历史设计工作记忆、未确认审阅版与失败回溯信息。"""
    context = {
        "base_draft": None,
        "base_draft_sha": None,
        "base_slot": None,
        "base_source": None,
        "base_issues": [],
        "latest_report": None,
        "latest_issues": [],
        "failed_rounds": [],
        "history_issues": [],
        "slot_count": 0,
    }
    exec_root = project / "执行记录"
    checks_by_raw: dict[str, list[tuple[Path, dict]]] = {}
    if preview is not None and Path(preview).is_dir():
        for chk_dir in sorted(Path(preview).glob("核查-*")):
            rb_path = chk_dir / "读回结果.json"
            if not chk_dir.is_dir() or not io_path(rb_path).is_file():
                continue
            try:
                report = strict_json(io_path(rb_path).read_bytes())
            except (OSError, ValueError):
                continue
            if not isinstance(report, dict):
                continue
            if (report.get("输入记录"), report.get("请求SHA256")) != (record_id, request_id):
                continue
            raw_sha = report.get("原始回复SHA256")
            if isinstance(raw_sha, str) and raw_sha:
                checks_by_raw.setdefault(raw_sha, []).append((chk_dir, report))

    latest_valid = None
    latest_report = None
    all_failed = []
    history_issues = []
    slot_count = 0

    if exec_root.is_dir():
        slots = [exec_root / ACTION, *sorted(exec_root.glob("后续-[0-9][0-9]"))]
        for slot in slots:
            if not slot.is_dir():
                continue
            launch_path = slot / "启动.json"
            http_path = slot / "响应" / "HTTP.json"
            raw_path = slot / "响应" / "原始回复.json"
            if not (launch_path.is_file() and http_path.is_file() and raw_path.is_file()):
                continue
            try:
                launch = object_at(launch_path)
                http = object_at(http_path)
            except (OSError, ValueError):
                continue
            if not isinstance(launch, dict) or not isinstance(http, dict):
                continue
            slot_action = launch.get("动作", ACTION if slot.name == ACTION else None)
            if slot_action not in {ACTION, "整车设计纠错"}:
                continue
            if launch.get("输入记录") != record_id:
                continue
            if slot.name == ACTION:
                if launch.get("请求SHA256") != request_id:
                    continue
            elif launch.get("原始请求SHA256") != request_id:
                continue
            status_code = http.get("HTTP状态")
            if type(status_code) is not int or not (200 <= status_code < 300):
                continue

            slot_count += 1
            issue_note = launch.get("纠错说明")
            clean_issue = issue_note.strip() if isinstance(issue_note, str) and issue_note.strip() else None
            if clean_issue:
                history_issues.append({"登记": slot.name, "纠错说明": clean_issue})

            raw_sha = http.get("原始回复SHA256")
            matched_checks = checks_by_raw.get(raw_sha, []) if isinstance(raw_sha, str) else []
            chosen_chk = None
            chosen_report = None
            if matched_checks:
                for chk_dir, rep in matched_checks:
                    if rep.get("调用登记") == slot.name:
                        chosen_chk, chosen_report = chk_dir, rep
                        break
                if chosen_chk is None:
                    for chk_dir, rep in matched_checks:
                        if io_path(chk_dir / "设计草案.json").is_file():
                            chosen_chk, chosen_report = chk_dir, rep
                            break
                if chosen_chk is None:
                    chosen_chk, chosen_report = matched_checks[-1]

            draft = None
            draft_sha = None
            report = chosen_report
            if chosen_chk is not None:
                draft_path = chosen_chk / "设计草案.json"
                if io_path(draft_path).is_file():
                    try:
                        draft_raw = io_path(draft_path).read_bytes()
                        parsed_draft = strict_json(draft_raw)
                        if isinstance(parsed_draft, dict):
                            draft = parsed_draft
                            draft_sha = sha256(draft_raw).hexdigest()
                    except (OSError, ValueError):
                        draft = None
                        draft_sha = None
            else:
                temp_report = {}
                try:
                    raw_bytes = raw_path.read_bytes()
                    parsed_draft = read_completion(raw_bytes, entries, temp_report)
                    if isinstance(parsed_draft, dict):
                        draft = parsed_draft
                        draft_sha = sha256(json_bytes(parsed_draft)).hexdigest()
                    report = temp_report
                except (OSError, ValueError, RecursionError) as exc:
                    draft = None
                    draft_sha = None
                    report = {**temp_report, "状态": "回复读取失败", "缺项": [str(exc)]}

            order = _slot_order(slot.name)
            latest_report = report
            if isinstance(draft, dict) and (draft.get("整车设计") or draft.get("字段清单")):
                latest_valid = {
                    "slot": slot.name,
                    "order": order,
                    "draft": draft,
                    "draft_sha": draft_sha,
                    "report": report,
                    "raw_sha": raw_sha,
                }
            else:
                all_failed.append({
                    "登记": slot.name,
                    "order": order,
                    "状态": report.get("状态") if isinstance(report, dict) else "回复读取失败",
                    "结束原因": report.get("结束原因") if isinstance(report, dict) else None,
                    "失败原因": list(report.get("缺项", [])) if isinstance(report, dict) and isinstance(report.get("缺项"), list) else [],
                    "未落地纠错说明": clean_issue,
                })

    # 若存在同 (record_id, request_id) 的未确认审阅版本且轮次不落后于最新有效 slot，以其整车候选为基准草案。
    review_candidate = None
    review_dir = project / "设计审阅"
    review_db = review_dir / "版本状态.sqlite3"
    if review_db.is_file():
        try:
            conn = sqlite3.connect(review_db)
            try:
                row = conn.execute("SELECT digest FROM current_version WHERE singleton = 1").fetchone()
            finally:
                conn.close()
            if row and isinstance(row[0], str) and re.fullmatch(r"[0-9a-f]{64}", row[0]):
                ver_id = row[0]
                if not locate_saved(review_dir, "确认", ver_id).exists():
                    ver_dir = locate_saved(review_dir, "方案", ver_id)
                    ver_file = ver_dir / "设计版本.json"
                    if io_path(ver_file).is_file():
                        ver = strict_json(io_path(ver_file).read_bytes())
                        if (isinstance(ver, dict)
                                and (ver.get("输入记录"), ver.get("请求SHA256")) == (record_id, request_id)
                                and isinstance(ver.get("整车候选"), dict)):
                            ver_slot = ver.get("回复登记")
                            ver_order = _slot_order(ver_slot)
                            latest_valid_order = latest_valid["order"] if latest_valid is not None else -1
                            if latest_valid is None or ver_order >= latest_valid_order:
                                cand = ver["整车候选"]
                                review_candidate = {
                                    "slot": ver_slot or f"审阅版-{ver_id[:16]}",
                                    "order": ver_order if ver_order >= 0 else latest_valid_order,
                                    "draft": cand,
                                    "draft_sha": sha256(json_bytes(cand)).hexdigest(),
                                    "source": f"未确认审阅版({ver_id[:16]})",
                                }
        except (sqlite3.Error, OSError, ValueError):
            pass

    if review_candidate is not None:
        base_order = review_candidate["order"]
        context["base_draft"] = review_candidate["draft"]
        context["base_draft_sha"] = review_candidate["draft_sha"]
        context["base_slot"] = review_candidate["slot"]
        context["base_source"] = review_candidate["source"]
        context["base_issues"] = []
    elif latest_valid is not None:
        base_order = latest_valid["order"]
        context["base_draft"] = latest_valid["draft"]
        context["base_draft_sha"] = latest_valid["draft_sha"]
        context["base_slot"] = latest_valid["slot"]
        context["base_source"] = f"执行记录/{latest_valid['slot']}"
        rep = latest_valid.get("report")
        context["base_issues"] = list(rep.get("缺项", [])) if isinstance(rep, dict) and isinstance(rep.get("缺项"), list) else []
    else:
        base_order = -1

    context["latest_report"] = latest_report
    context["latest_issues"] = (
        list(latest_report.get("缺项", []))
        if isinstance(latest_report, dict) and isinstance(latest_report.get("缺项"), list)
        else []
    )
    context["failed_rounds"] = [
        {key: value for key, value in item.items() if key != "order"}
        for item in all_failed
        if item["order"] > base_order
    ]
    context["history_issues"] = history_issues
    context["slot_count"] = slot_count
    return context


_COMMON_FORMAT_GUIDANCE = (
    "请完整返回紧凑 JSON 对象，不输出 Markdown 围栏或多余说明文字。"
    "请精简内部推理，完成关键核算后直接输出，避免冗长重复验算导致思考过长或截断；"
    "严格遵守 JSON 转义规范，禁止在 JSON 字符串值内出现未转义英文双引号 \"（中文引号请使用「」或“”）。"
    "顶层需并列包含：任务摘要、业务时限、最低速度、逐行引用（或字段清单）、需澄清事项、适用条件与未知、"
    "整车设计、完成判据、所需观测（可定量建模时推荐同步填写可选顶层对象 入模数值参数，确保与字段清单一致）。"
    "业务时限与最低速度分别据本次任务原文填写，未给则填字符串\"未指定\"，不得用仿真观察窗或控制目标速度替代业务要求。"
    "推荐使用顶层键 逐行引用 替代字段清单（不可同时出现）：按输入规格数组从 1 开始，每行恰为"
    "[序号,来源类别,候选值,单位,依据与假设,用途,待核影响] 七项；对用户已给/锁定行优先使用 @D 采用原值、"
    "@U 采用原口径/单位、@I 引用原依据、@J 引用原用途以防手抄偏差。"
    "来源类别严格使用带空格枚举（用户给定、用户约束、AI 选值、AI 推算、待核、不适用、未指定），"
    "严格按原表 G 列状态映射：原表状态为「用户已给」或「用户锁定」时来源类别均严格填\"用户给定\""
    "（不得将「用户锁定」填为\"用户约束\"）并保留原值；仅「仅有尺寸限制」填\"用户约束\"；"
    "「已有待核」填\"待核\"（候选为 null 并写具体待核影响）；「不适用」填\"不适用\"（候选为 null，即使原表 D 列填有不适用原因说明文字，候选值也必须写 null，勿抄入 D 列文字或“不适用”，说明文字仅记入依据与假设）；未指定行候选为 null。"
    "原表 G 列为「委派 AI」的行在审阅修改后仍须保持「AI 选值」或「AI 推算」（不得改标为「用户给定」），并在依据与假设中记明用户审阅调整意见。"
    "修订其他项时务必保留未受影响字段的原有效来源类别与候选值：不要把已有\"待核\"行的来源类别误改为\"AI 推算\"/\"AI 选值\"却留候选值为 null，也不要在修订中误清空已有候选值。"
    "整车设计六组数组须完整有效：部件数量用正整数；每条连接必须包含 编号、端点（两不同部件编号）、"
    "端点端口（两个合法 ASCII 端口名，如 [\"frontMount\",\"hub\"]）、关节类型、转轴与自由度、驱动与反作用、"
    "连接与运动、安装与限位、依据，不得省略端点或端口。"
    "驱动与工作方式[].作用对象与仿真表达[].对象均仅填写部件（如 P1）或连接（如 J1）中已定义的编号，禁止填写“地形”“仿真”“整车”等非编号泛称。"
    "若涉及轮缘速度反馈，按负反馈方向给出可复算表达式（如 τ=τ额定*clamp((目标-v_rim)/尺度,-1,+1)），"
    "静止欠速应给正扭矩、超速给负扭矩，不得把欠速一律写成满额。"
    "仅将真正阻断本次建模与仿真的缺项或冲突列入需澄清事项；非阻断的实物未知移至适用条件与未知。"
    "提交前核对 JSON 括号完整闭合、枚举准确、引用编号全部有效。"
)


def _format_failed_rounds_block(failed_rounds: list[dict], base_slot: str | None) -> str:
    if not failed_rounds:
        return ""
    header = (
        f"上轮回复失败回溯提示：最近回复未形成有效设计草案，已自动回溯至最近有效草案（{base_slot}）。"
        if base_slot
        else "上轮回复失败提示：此前回复未形成有效设计草案，请吸取下列失败原因完整输出。"
    )
    lines = [header]
    for item in failed_rounds:
        parts = [f"登记={item['登记']}", f"状态={item.get('状态')}"]
        if item.get("结束原因"):
            parts.append(f"finish_reason={item['结束原因']}")
        if item.get("失败原因"):
            parts.append("失败原因=" + "；".join(str(x) for x in item["失败原因"]))
        if item.get("未落地纠错说明"):
            parts.append(f"未落地修订要求={item['未落地纠错说明']}")
        lines.append("- " + " | ".join(parts))
    return "\n".join(lines)


def _current_review_design_id(project: Path) -> str | None:
    review_dir = project / "设计审阅"
    for db_name in ("版本状态.sqlite3", "项目状态.sqlite3"):
        review_db = review_dir / db_name
        if not review_db.is_file():
            continue
        conn = None
        try:
            try:
                conn = sqlite3.connect(review_db.as_uri() + "?mode=ro", uri=True, timeout=5)
            except sqlite3.Error:
                conn = sqlite3.connect(review_db, timeout=5)
            row = conn.execute("SELECT digest FROM current_version WHERE singleton = 1").fetchone()
            if row and isinstance(row[0], str) and re.fullmatch(r"[0-9a-f]{64}", row[0]):
                return row[0]
        except (sqlite3.Error, OSError):
            continue
        finally:
            if conn is not None:
                conn.close()
    return None


def repair_design(
    project,
    record,
    request_id,
    template,
    form,
    issue,
    *,
    request_fn=None,
    auto_build_sysml: bool = True,
    render_views: bool = True,
    interactive: bool | None = None,
):
    project = Path(project)
    verification_failure = None
    current_design_id = _current_review_design_id(project)
    if current_design_id is not None and locate_saved(project / "设计审阅", "确认", current_design_id).exists():
        if __package__:
            from .design_review import find_design_verification_failure
        else:
            from design_review import find_design_verification_failure
        verification_failure = find_design_verification_failure(project, current_design_id)
        if verification_failure is None:
            raise ValueError(
                "当前设计已确认且尚无下游验证失败证据，无法原地覆盖修订，未发起联网 API 调用。"
                "如需改参请新建项目或先完成仿真验真。"
            )

    from .design_runtime import bound_request, save_completion
    from .v14_review_sync import (
        auto_build_sysml_from_draft,
        check_locked_values_preserved,
        collect_user_locked_values,
        export_design_from_sysml,
        format_diagram_ready_notice,
    )

    preview, payload, entries = bound_request(record, request_id, template, form)
    body = json.loads(payload)
    if body["model"] == "deepseek-v4-pro" and body.get("max_tokens", 0) <= 16000:
        body["messages"].append({"role": "user", "content": "纠错依据：" + issue + "。" + _COMMON_FORMAT_GUIDANCE})
        body.update(thinking={"type": "disabled"}, max_tokens=16000)
        digest = sha256(json_bytes(body)).hexdigest()
        exec_root = project / "执行记录"
        if exec_root.is_dir():
            for slot in sorted(exec_root.glob("后续-[0-9][0-9]")):
                launch = object_at(slot / "启动.json")
                if (launch.get("动作"), launch.get("原始请求SHA256"), launch.get("请求SHA256")) == (
                        "整车设计纠错", request_id, digest):
                    print(f"实际传输记录：{slot}")
                    return save_completion(preview, read_response(slot, digest), entries, fixture=False)
        raise ValueError("当前快照使用历史低输出 Pro 请求，请先重新生成当前模型的预览及相应授权。")

    ctx = load_revision_context(project, record.name, request_id, preview, entries)

    # G12 双向不覆盖：当 model.sysml 存在时，以由当前 model.sysml 导出的设计为基准，
    # 附“工作台修改清单”（参数、旧值 -> 新值）声明以 model.sysml 为准，并收集当前 @Locked 值用于返回拦截。
    studio_mods: dict = {}
    locked_values: list[dict] = []
    if (project / "model.sysml").is_file():
        try:
            sysml_base_draft, studio_mods = export_design_from_sysml(project, base_design=ctx["base_draft"])
            ctx["base_draft"] = sysml_base_draft
            ctx["base_draft_sha"] = sha256(json_bytes(sysml_base_draft)).hexdigest()
            ctx["base_source"] = "model.sysml（唯一物理正本导出）"
            locked_values = collect_user_locked_values(project, entries)
        except Exception as exc:
            print(f"[提示] 从当前 model.sysml 导出修订基准失败（回退至历史草案）：{exc}", file=sys.stderr)

    # 严格保持原始 [system, user(原始输入)] 前缀逐字节不变，最大化 DeepSeek 前缀缓存命中。
    if ctx["base_draft"] is not None:
        body["messages"].append({
            "role": "assistant",
            "content": json.dumps(ctx["base_draft"], ensure_ascii=False, separators=(",", ":")),
        })
        parts = [f"本次修订/纠错要求：{issue}"]
        if studio_mods.get("has_changes") and studio_mods.get("summary_text"):
            parts.append(studio_mods["summary_text"])
        if verification_failure is not None:
            parts.append(
                f"下游验证失败背景：已确认设计（{current_design_id[:16]}）在 {verification_failure['operation']} "
                f"阶段失败（状态={verification_failure['status']}，原因={verification_failure['reason']}），"
                "请结合该失败原因与本次修订要求生成新版整车设计。"
            )
        if ctx["history_issues"]:
            history_lines = "\n".join(f"- {item['登记']}：{item['纠错说明']}" for item in ctx["history_issues"])
            parts.append(f"累计历史修订记录（请继续保持此前已生效的修订，勿无故回退）：\n{history_lines}")
        failed_block = _format_failed_rounds_block(ctx["failed_rounds"], ctx["base_slot"])
        if failed_block:
            parts.append(failed_block)
        pending_issues = []
        for item in (*ctx["base_issues"], *ctx["latest_issues"]):
            if item not in pending_issues:
                pending_issues.append(item)
        if pending_issues:
            issue_lines = "\n".join(f"- {item}" for item in pending_issues)
            parts.append(f"当前待修读回缺项：\n{issue_lines}")
        parts.append(
            f"最小增量保留指令：请严格基于上方 assistant 给出的上一版有效设计草案（来源：{ctx['base_source']}）进行最小必要增量修订。"
            "除本次要求与缺项直接涉及的条目外，务必保留上一版已确定的整车构型、质量、惯量、轮径、轴位、扭矩、接触、阻尼、"
            "控制与仿真设置以及未受影响字段的原来源类别与候选值（不要把已有\"待核\"行的来源类别误改为\"AI 推算\"/\"AI 选值\"却留候选值为 null，也不要误清空已有候选值），"
            "严禁改动任何用户锁定值或工作台已修改参数，严禁无故漂移或重写无关参数。\n"
            + _COMMON_FORMAT_GUIDANCE
        )
        if issue.startswith("复核整车设计"):
            suggestions = _row_reference_draft(entries)
            parts.append(
                "以下是按本次输入表生成的逐行引用草案，请逐行核对并将占位文字替换为真实决定与依据；"
                "保持所有用户锁定/已给值不变。\n行引用草案："
                + json.dumps(suggestions, ensure_ascii=False, separators=(",", ":"))
            )
        body["messages"].append({"role": "user", "content": "\n\n".join(parts)})
    else:
        if issue.startswith("复核整车设计") and ctx["slot_count"] == 0:
            raise ValueError("复核缺少上一轮实际设计回执。")
        parts = [f"纠错依据：{issue}。"]
        if studio_mods.get("has_changes") and studio_mods.get("summary_text"):
            parts.append(studio_mods["summary_text"])
        failed_block = _format_failed_rounds_block(ctx["failed_rounds"], None)
        if failed_block:
            parts.append(failed_block)
        if ctx["latest_issues"]:
            issue_lines = "\n".join(f"- {item}" for item in ctx["latest_issues"])
            parts.append(f"上一轮读回缺项：\n{issue_lines}")
        parts.append(_COMMON_FORMAT_GUIDANCE)
        if issue.startswith("复核整车设计"):
            suggestions = _row_reference_draft(entries)
            parts.append("行引用草案：" + json.dumps(suggestions, ensure_ascii=False, separators=(",", ":")))
        body["messages"].append({"role": "user", "content": "\n\n".join(parts)})

    target_model = body["model"] if body.get("model") in SUPPORTED_MODELS else None
    max_out = None
    if (project / "执行授权" / "共享预算.json").is_file():
        prompt_bound = estimate_prompt_tokens(body["messages"])
        spent_fee = Decimal(0)
        spent_output = 0
        if (project / "执行记录").is_dir():
            try:
                spent = usage(project)
                spent_fee = spent["估算费用USD上界"]
                spent_output = spent["输出"]
            except (OSError, ValueError, KeyError):
                pass
        max_out = effective_max_output(
            project,
            model=target_model,
            prompt_bound=prompt_bound,
            spent_fee=spent_fee,
            spent_output=spent_output,
        )
    body.update(streaming_settings(target_model, max_tokens=max_out))
    body["response_format"] = {"type": "json_object"}

    metadata = {
        "纠错说明": issue,
        "基准回复登记": ctx["base_slot"],
        "基准草案SHA256": ctx["base_draft_sha"],
        "工作台修改项数": len(studio_mods.get("scalar_changes") or []),
    }
    caller = request_fn if callable(request_fn) else request
    if _accepts_kwarg(caller, "metadata"):
        raw, slot = caller(project, record.name, request_id, "整车设计纠错", body, metadata=metadata)
    else:
        raw, slot = caller(project, record.name, request_id, "整车设计纠错", body)
    print(f"实际传输记录：{slot}")
    slot_name = slot.name if isinstance(slot, Path) else (str(slot) if slot else None)

    extra_validator = (
        (lambda cand: check_locked_values_preserved(cand, locked_values))
        if locked_values
        else None
    )
    holder: dict = {}
    save_kwargs = {"fixture": False}
    if _accepts_kwarg(save_completion, "slot_name"):
        save_kwargs["slot_name"] = slot_name
        save_kwargs["parent_draft_sha"] = ctx["base_draft_sha"]
    if _accepts_kwarg(save_completion, "extra_validator"):
        save_kwargs["extra_validator"] = extra_validator
    if _accepts_kwarg(save_completion, "result_holder"):
        save_kwargs["result_holder"] = holder
    if _accepts_kwarg(save_completion, "interactive") and interactive is not None:
        save_kwargs["interactive"] = interactive

    rc = save_completion(preview, raw, entries, **save_kwargs)

    # G12: 仅在修订通过全部合同检查且未改动用户锁定值（rc == 0）时，自动重新 build-sysml；
    # 若被拦截（rc != 0），严禁覆盖 model.sysml！
    if rc == 0 and auto_build_sysml and isinstance(holder.get("candidate"), dict):
        build_res = auto_build_sysml_from_draft(
            project,
            holder["candidate"],
            entries,
            render_views=render_views,
            preserve_unlocked_from_current=True,
        )
        if build_res.get("built"):
            print(
                format_diagram_ready_notice(
                    project,
                    rendered=render_views,
                    all_views_passed=build_res.get("all_views_passed"),
                    backend_hint=build_res.get("backend_hint"),
                    package_name=build_res.get("package_name"),
                )
            )
        else:
            print(
                f"[警告] 修订草案已保存，但自动 build-sysml 未通过："
                f"{build_res.get('confirmation_reasons') or build_res.get('validation_errors')}",
                file=sys.stderr,
            )
    elif rc != 0 and isinstance(holder.get("report"), dict) and holder["report"].get("用户锁定值被改拦截"):
        print("已拦截 AI 改动用户锁定值，当前 model.sysml 保持未修改。", file=sys.stderr)
    return rc
