"""首次整车设计调用。支持 SSE 流式接收，使用已批准共享预算自动绑定或既有单次授权。"""

from datetime import datetime, timezone
from decimal import Decimal
import errno
from hashlib import sha256
from http.client import HTTPException, HTTPSConnection
import json
import math
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

if __package__:
    from .model_settings import MIN_OUTPUT_TOKENS, MODEL, MODEL_VERSION, SUPPORTED_MODELS, require_current_model
else:
    from model_settings import MIN_OUTPUT_TOKENS, MODEL, MODEL_VERSION, SUPPORTED_MODELS, require_current_model


ROOT = Path(__file__).resolve().parent.parent
ACTION = "首次整车设计"
HISTORICAL_BUDGET_ID = "v13-asym2-t16-20261125-01"
PRE_CONNECT_EXIT_CODE = 2
TRANSPORT_ERROR_FILE = "传输错误.json"

_PRE_CONNECT_ERRNOS = frozenset(
    code for code in (
        getattr(errno, "ENETUNREACH", None),
        getattr(errno, "EHOSTUNREACH", None),
        getattr(errno, "ENETDOWN", None),
        getattr(errno, "EHOSTDOWN", None),
        getattr(errno, "EACCES", None),
        getattr(errno, "EADDRNOTAVAIL", None),
        getattr(errno, "ECONNREFUSED", None),
        # Windows Winsock 错误码（本地权限拦截/无路由/主机不可达/DNS 解析失败/拒绝连接）
        10013, 10049, 10050, 10051, 10061, 10064, 10065, 11001, 11002, 11004,
    )
    if code is not None
)


class PreConnectError(OSError):
    """明确发生于与远端建连/DNS 解析之前、尚未向远端发出任何 HTTP 请求的本地网络异常。"""


def _sanitize_error_message(exc: BaseException) -> str:
    """生成安全、简洁的底层异常摘要，绝不泄露任何 API Key 或 Authorization 凭据。"""
    text = f"{type(exc).__name__}: {exc}".strip()
    secrets = []
    env_val = os.environ.get("DEEPSEEK_API_KEY")
    if env_val:
        secrets.append(env_val)
    try:
        from dotenv import dotenv_values
        dotenv_val = dotenv_values(ROOT.parent / ".env", interpolate=False).get("DEEPSEEK_API_KEY")
        if dotenv_val:
            secrets.append(dotenv_val)
    except Exception:
        pass
    for secret in secrets:
        if secret and secret in text:
            text = text.replace(secret, "[REDACTED]")
    text = re.sub(r"(?i)(Bearer\s+)[A-Za-z0-9._\-]+", r"\1[REDACTED]", text)
    text = re.sub(r"\bsk-[A-Za-z0-9_\-]{8,}\b", "[REDACTED]", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > 300:
        text = text[:297] + "..."
    return text


def _is_pre_connect_error(exc: BaseException, *, connected: bool) -> bool:
    """严格区分本地建连/DNS 失败（未外发请求）与建连后断流/超时（回执未明）。"""
    if isinstance(exc, (TimeoutError, ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
        return False
    if isinstance(exc, (socket.gaierror, ConnectionRefusedError)):
        return True
    if not connected:
        if isinstance(exc, (PermissionError, ssl.SSLCertVerificationError)):
            return True
        if isinstance(exc, OSError):
            err_no = getattr(exc, "errno", None)
            win_err = getattr(exc, "winerror", None)
            if err_no in _PRE_CONNECT_ERRNOS or win_err in _PRE_CONNECT_ERRNOS:
                return True
    return False


def _write_transport_error(slot: Path, exc: BaseException, *, stage: str, request_sent: bool) -> dict:
    info = {
        "阶段": stage,
        "已外发请求": bool(request_sent),
        "错误类型": type(exc).__name__,
        "错误摘要": _sanitize_error_message(exc),
        "时间UTC": datetime.now(timezone.utc).isoformat(),
    }
    try:
        (slot / TRANSPORT_ERROR_FILE).write_text(
            json.dumps(info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    except OSError:
        pass
    return info


def read_transport_error(slot: Path) -> dict | None:
    err_path = slot / TRANSPORT_ERROR_FILE
    if not err_path.is_file():
        return None
    try:
        data = json.loads(err_path.read_bytes())
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def is_confirmed_unsent_failure(slot: Path, returncode: int) -> tuple[bool, dict | None]:
    err_info = read_transport_error(slot)
    unsent = (
        returncode == PRE_CONNECT_EXIT_CODE
        and isinstance(err_info, dict)
        and err_info.get("已外发请求") is False
        and not (slot / "响应").exists()
    )
    return unsent, err_info


def api_key():
    key = os.environ.get("DEEPSEEK_API_KEY")
    if not key:
        from dotenv import dotenv_values
        key = dotenv_values(ROOT.parent / ".env", interpolate=False).get("DEEPSEEK_API_KEY")
    if not key:
        raise ValueError("执行程序未取得 DeepSeek 凭据。")
    return key


def allocation(receipt, project, record_id, payload, action=ACTION):
    body = json.loads(payload)
    receipt_model = receipt.get("模型") if isinstance(receipt, dict) else None
    allowed_model = receipt_model if receipt_model in SUPPORTED_MODELS else MODEL
    receipt_out = receipt.get("输出上限") if isinstance(receipt, dict) else None
    max_out = receipt_out if type(receipt_out) is int and receipt_out >= MIN_OUTPUT_TOKENS else None
    require_current_model(body, allowed_model=allowed_model, max_output_tokens=max_out)
    binding = {"动作": action, "状态": "已批准", "项目": project.name, "输入记录": record_id,
               "请求SHA256": sha256(payload).hexdigest(), "模型": body["model"], "分配请求数": 1}
    if not isinstance(receipt, dict) or any(receipt.get(k) != v for k, v in binding.items()):
        raise ValueError("首次设计请求与执行授权绑定不一致。")
    if not receipt.get("共享预算编号") or not receipt.get("用户批准记录"):
        raise ValueError("缺少共享预算编号或用户批准依据。")
    try:
        deadline = datetime.fromisoformat(receipt["截止UTC"])
        if deadline.tzinfo is None:
            raise ValueError("截止时间须注明时区。")
        # 仅文本消息；以 UTF-8 字节数及消息头余量保守预留，按供应商回执记实际 token。
        prompt_bound = sum(len(m["content"].encode("utf-8")) + 128 for m in body["messages"]) + 512
        output_bound = body["max_tokens"]
        if prompt_bound > int(receipt["输入上限"]) or output_bound > int(receipt["输出上限"]):
            raise ValueError("本次请求超过已分配的 token 上限。")
        rates = [Decimal(str(receipt[k])) for k in ("输入单价USD每百万", "输出单价USD每百万", "分配金额USD")]
        if not all(x.is_finite() and x > 0 for x in rates):
            raise ValueError("执行授权须给出已核实的正数单价及金额。")
        reserve = (rates[0] * prompt_bound + rates[1] * output_bound) / 1_000_000
        if reserve > rates[2]:
            raise ValueError("本次请求的保守费用超过分配金额。")
        timeout = float(receipt["请求超时秒"])
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("请求超时无效。")
    except (KeyError, TypeError, ArithmeticError) as exc:
        raise ValueError("首次调用的预算字段缺失或无效。") from exc
    return deadline, timeout, str(reserve)


def first_shared_budget(approval, limits, deadline, timeout):
    try:
        start = datetime.fromisoformat(limits["开始UTC"])
        end = datetime.fromisoformat(limits["截止UTC"])
        fee = Decimal(str(limits["费用USD"]))
        valid = (limits["状态"] == "已批准" and limits["编号"] == approval["共享预算编号"]
                 and (limits["项目"], limits["模型"]) == (approval["项目"], approval["模型"])
                 and limits["编号"] != HISTORICAL_BUDGET_ID
                 and start.tzinfo is not None and end == deadline
                 and start <= datetime.now(timezone.utc) < end
                 and all(type(limits[k]) is int for k in ("请求次数", "输入token", "输出token", "单次输入", "单次输出"))
                 and limits["请求次数"] >= 1 and timeout <= limits["请求超时秒"]
                 and int(approval["输入上限"]) <= min(limits["输入token"], limits["单次输入"])
                 and int(approval["输出上限"]) <= min(limits["输出token"], limits["单次输出"])
                 and fee.is_finite() and fee >= Decimal(str(approval["分配金额USD"])))
    except (KeyError, TypeError, ArithmeticError, ValueError):
        valid = False
    if not valid:
        raise ValueError("首次调用的分配与有效共享预算不符。")


def local_dir(parent, name):
    path = parent / name
    if path.resolve().parent != parent.resolve() or path.is_symlink():
        raise ValueError("执行记录须保存在当前项目内。")
    return path


def _mint_first_approval(project, record_id, payload, limits):
    body = json.loads(payload)
    model_name = limits.get("模型")
    if model_name not in SUPPORTED_MODELS:
        raise ValueError(f"共享预算中的模型不受支持，V13 全程仅支持最新模型 {MODEL}（{MODEL_VERSION}）。")
    max_out = min(int(limits["输出token"]), int(limits["单次输出"]))
    require_current_model(body, allowed_model=model_name, max_output_tokens=max_out)
    info = SUPPORTED_MODELS[model_name]
    prompt_bound = sum(len(m["content"].encode("utf-8")) + 128 for m in body["messages"]) + 512
    output_bound = int(body["max_tokens"])
    return {
        "动作": ACTION,
        "状态": "已批准",
        "项目": project.name,
        "输入记录": record_id,
        "请求SHA256": sha256(payload).hexdigest(),
        "模型": model_name,
        "分配请求数": 1,
        "共享预算编号": limits["编号"],
        "用户批准记录": limits.get("依据说明") or limits.get("批准原文") or "项目共享预算自动绑定",
        "截止UTC": limits["截止UTC"],
        "输入上限": prompt_bound,
        "输出上限": output_bound,
        "输入单价USD每百万": str(limits.get("输入单价USD每百万", info["peak_input_usd_per_m"])),
        "输出单价USD每百万": str(limits.get("输出单价USD每百万", info["peak_output_usd_per_m"])),
        "分配金额USD": str(limits["费用USD"]),
        "请求超时秒": int(limits["请求超时秒"]),
    }


def real_completion(project, record_id, payload):
    if __package__:
        from .v14_budget import collect_merged_usage, format_unresolved_slots_block, normalize_budget
    else:
        from v14_budget import collect_merged_usage, format_unresolved_slots_block, normalize_budget

    # G8+G13: 先扫描三类记录目录，自动释放确认未外发槽位，任一目录存在未明回执则阻断出站。
    merged = collect_merged_usage(project, auto_release_unsent=True)
    if merged["unresolved_slots"]:
        raise ValueError(format_unresolved_slots_block(merged["unresolved_slots"]))

    root = local_dir(project, "执行记录")
    slot = local_dir(root, ACTION)
    digest = sha256(payload).hexdigest()
    marker = local_dir(slot, "启动.json")
    received = local_dir(slot, "响应")
    if slot.exists():
        log = json.loads(marker.read_bytes()) if marker.is_file() else {}
        if log.get("请求SHA256") != digest or log.get("输入记录") != record_id:
            raise ValueError("已有首次请求记录，请核对旧动作及其绑定。")
        if not received.is_dir():
            raise ValueError("首次请求已登记，回执尚不明确；请核对已有进程和服务记录。")
    else:
        authority = local_dir(project, "执行授权")
        path = local_dir(authority, "首次设计.json")
        shared = local_dir(authority, "共享预算.json")
        if not path.is_file() and not shared.is_file():
            if __package__:
                from .v13_project_cli import cli_cmd
            else:
                from v13_project_cli import cli_cmd
            raise ValueError(f"尚无本项目的首次调用预算。请先运行 `{cli_cmd()} authorize`；已在联网及加载凭据之前停止。")
        if not shared.is_file():
            raise ValueError("尚无本项目的共享预算。")
        limits = json.loads(shared.read_bytes())
        norm_limits = normalize_budget(limits)
        minted_now = not path.is_file()
        if minted_now:
            approval = _mint_first_approval(project, record_id, payload, norm_limits)
        else:
            approval = json.loads(path.read_bytes())
        deadline, timeout, reserve = allocation(approval, project, record_id, payload)
        remaining = (deadline - datetime.now(timezone.utc)).total_seconds()
        if remaining <= 0:
            raise ValueError("执行授权已到期。")
        first_shared_budget(approval, norm_limits, deadline, timeout)
        if merged["requests_used"] >= int(norm_limits["请求次数"]):
            raise ValueError(
                f"跨目录累计请求次数已达共享预算上限（{merged['requests_used']}/{norm_limits['请求次数']}）。"
            )
        if merged["estimated_cost_usd"] + Decimal(reserve) > Decimal(str(norm_limits["费用USD"])):
            raise ValueError(
                f"跨目录累计费用（US${merged['estimated_cost_usd']:.4f}）叠加本次保守预留（US${reserve}）"
                f"超过共享预算上限 US${norm_limits['费用USD']}。"
            )
        if (
            merged["input_tokens"] + int(approval["输入上限"]) > int(norm_limits["输入token"])
            or merged["output_tokens"] + int(approval["输出上限"]) > int(norm_limits["输出token"])
        ):
            raise ValueError("跨目录累计 token 用量超出共享预算上限。")
        api_key()  # 先核对凭据可用性；子进程按需加载，不传入口令参数。
        remaining = (deadline - datetime.now(timezone.utc)).total_seconds()
        if remaining <= 0:
            raise ValueError("启动前预算已到期。")
        root.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=root) as temp:
            staged = Path(temp) / "action"
            staged.mkdir()
            log = {"请求SHA256": digest, "输入记录": record_id, "共享预算编号": approval["共享预算编号"],
                   "启动UTC": datetime.now(timezone.utc).isoformat(), "费用保守预留USD": reserve,
                   "执行授权": approval, "共享预算": limits}
            (staged / marker.name).write_text(json.dumps(log, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                staged.rename(slot)
            except OSError:
                if slot.exists():
                    raise ValueError("同一首次请求已被领取。请复查该动作。") from None
                raise
        if minted_now:
            try:
                path.write_text(json.dumps(approval, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            except OSError:
                shutil.rmtree(slot, ignore_errors=True)
                raise
        remaining = (deadline - datetime.now(timezone.utc)).total_seconds()
        if remaining <= 0:
            shutil.rmtree(slot, ignore_errors=True)
            if minted_now and path.is_file():
                path.unlink()
            raise ValueError("启动前预算已到期。")
        try:
            result = subprocess.run([sys.executable, "-X", "utf8", "-B", __file__, str(slot)],
                                    input=payload, capture_output=False, timeout=min(remaining, timeout))
        except subprocess.TimeoutExpired:
            raise ValueError("请求超过硬截止，已停止子进程。先核对服务回执。") from None
        if result.returncode and not received.is_dir():
            unsent, err_info = is_confirmed_unsent_failure(slot, result.returncode)
            if unsent:
                summary = err_info.get("错误摘要") or "本地网络连接失败"
                shutil.rmtree(slot)
                if minted_now and path.is_file():
                    path.unlink()
                raise ValueError(
                    f"本地建连失败（未向远端发出请求，已清理未外发启动记录并释放预算预留）：{summary}。"
                    "请检查本机网络、DNS 或代理设置后重试。"
                )
            detail = (
                f"（{err_info['错误摘要']}）"
                if isinstance(err_info, dict) and err_info.get("错误摘要")
                else ""
            )
            raise ValueError(f"传输未取得完整回执{detail}；已保存启动记录，须核对后接续。")
    meta = json.loads(local_dir(received, "HTTP.json").read_bytes())
    raw = local_dir(received, "原始回复.json").read_bytes()
    if meta.get("请求SHA256") != digest or sha256(raw).hexdigest() != meta.get("原始回复SHA256"):
        raise ValueError("原始回复与传输回执摘要不符。")
    if not 200 <= meta["HTTP状态"] < 300:
        raise ValueError(f"DeepSeek 返回 HTTP {meta['HTTP状态']}。原始回复保存在 {received}")
    return raw


def _assemble_sse(response, sse_file):
    """Consume an OpenAI-compatible SSE stream, save raw bytes, and rebuild standard JSON."""
    reply_id = None
    reply_model = None
    created = None
    system_fingerprint = None
    role = "assistant"
    content_parts = []
    reasoning_parts = []
    finish_reason = None
    usage = None
    started = time.monotonic()
    last_report = started
    chunk_count = 0

    with sse_file.open("wb") as sink:
        while True:
            line = response.readline()
            if not line:
                break
            sink.write(line)
            text = line.decode("utf-8", errors="replace").strip()
            if not text or text.startswith(":"):
                continue
            if not text.startswith("data:"):
                continue
            data_str = text[5:].strip()
            if data_str == "[DONE]":
                break
            chunk = json.loads(data_str)
            chunk_count += 1
            if "error" in chunk:
                return json.dumps(chunk, ensure_ascii=False).encode("utf-8")
            if chunk.get("id") and reply_id is None:
                reply_id = chunk["id"]
            if chunk.get("model") and reply_model is None:
                reply_model = chunk["model"]
            if chunk.get("created") is not None and created is None:
                created = chunk["created"]
            if chunk.get("system_fingerprint") and system_fingerprint is None:
                system_fingerprint = chunk["system_fingerprint"]
            if chunk.get("usage") is not None:
                usage = chunk["usage"]
            choices = chunk.get("choices") or []
            if choices and isinstance(choices[0], dict):
                c0 = choices[0]
                delta = c0.get("delta") or {}
                if delta.get("role"):
                    role = delta["role"]
                if isinstance(delta.get("reasoning_content"), str):
                    reasoning_parts.append(delta["reasoning_content"])
                if isinstance(delta.get("content"), str):
                    content_parts.append(delta["content"])
                if c0.get("finish_reason") is not None:
                    finish_reason = c0["finish_reason"]
            now = time.monotonic()
            if now - last_report >= 5.0:
                r_len = sum(len(p) for p in reasoning_parts)
                c_len = sum(len(p) for p in content_parts)
                print(f"[DeepSeek 流式] 已用 {now - started:.0f}s | 思考 {r_len} 字 | 正文 {c_len} 字",
                      file=sys.stderr, flush=True)
                last_report = now

    r_len = sum(len(p) for p in reasoning_parts)
    c_len = sum(len(p) for p in content_parts)
    print(f"[DeepSeek 完成] 共 {time.monotonic() - started:.1f}s | {chunk_count} 块 | "
          f"思考 {r_len} 字 | 正文 {c_len} 字 | finish={finish_reason}",
          file=sys.stderr, flush=True)

    message = {"role": role, "content": "".join(content_parts)}
    if reasoning_parts:
        message["reasoning_content"] = "".join(reasoning_parts)
    assembled = {
        "id": reply_id,
        "object": "chat.completion",
        "created": created,
        "model": reply_model,
        "choices": [{
            "index": 0,
            "message": message,
            "finish_reason": finish_reason,
        }],
        "usage": usage,
    }
    if system_fingerprint is not None:
        assembled["system_fingerprint"] = system_fingerprint
    return json.dumps(assembled, ensure_ascii=False).encode("utf-8")


def worker(slot):
    payload = sys.stdin.buffer.read()
    meta = json.loads((slot / "启动.json").read_bytes())
    if sha256(payload).hexdigest() != meta["请求SHA256"]:
        raise ValueError("出站请求摘要不一致。")
    action = meta.get("动作", ACTION)
    deadline, timeout, _ = allocation(meta["执行授权"], slot.parents[1], meta["输入记录"], payload, action)
    if action == ACTION:
        first_shared_budget(meta["执行授权"], meta["共享预算"], deadline, timeout)
    remaining = (deadline - datetime.now(timezone.utc)).total_seconds()
    if remaining <= 0:
        raise ValueError("出站前执行授权已到期。")
    body_obj = json.loads(payload)
    want_stream = bool(body_obj.get("stream"))
    connection = HTTPSConnection("api.deepseek.com", timeout=min(remaining, timeout))
    connected = False
    try:
        headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer " + api_key(),
        }
        if want_stream:
            headers["Accept"] = "text/event-stream"
        try:
            connection.connect()
            connected = True
        except OSError as exc:
            if _is_pre_connect_error(exc, connected=False):
                _write_transport_error(slot, exc, stage="本地建连", request_sent=False)
                raise PreConnectError(_sanitize_error_message(exc)) from exc
            _write_transport_error(slot, exc, stage="建连异常", request_sent=True)
            raise
        try:
            connection.request("POST", "/chat/completions", payload, headers)
        except OSError as exc:
            if _is_pre_connect_error(exc, connected=connected):
                _write_transport_error(slot, exc, stage="本地建连", request_sent=False)
                raise PreConnectError(_sanitize_error_message(exc)) from exc
            _write_transport_error(slot, exc, stage="发送请求中", request_sent=True)
            raise
        try:
            response = connection.getresponse()
            content_type = ""
            getheader = getattr(response, "getheader", None)
            if callable(getheader):
                ct = getheader("Content-Type")
                if isinstance(ct, str):
                    content_type = ct.lower()
            is_sse = (200 <= response.status < 300) and (
                "text/event-stream" in content_type or (want_stream and hasattr(response, "readline") and "application/json" not in content_type)
            )
            with TemporaryDirectory(dir=slot) as temp:
                staged = Path(temp) / "response"
                staged.mkdir()
                if is_sse:
                    raw = _assemble_sse(response, staged / "流式原文.sse")
                else:
                    raw = response.read()
                receipt = {
                    "HTTP状态": response.status,
                    "请求SHA256": meta["请求SHA256"],
                    "原始回复SHA256": sha256(raw).hexdigest(),
                    "流式接收": is_sse,
                    "响应UTC": datetime.now(timezone.utc).isoformat(),
                }
                (staged / "原始回复.json").write_bytes(raw)
                (staged / "HTTP.json").write_text(json.dumps(receipt, ensure_ascii=False), encoding="utf-8")
                staged.rename(slot / "响应")
        except (OSError, HTTPException, ValueError) as exc:
            _write_transport_error(slot, exc, stage="接收响应中", request_sent=True)
            raise
    finally:
        connection.close()


if __name__ == "__main__":
    # 内部子进程，发送时独占动作记录；即使被重复启动也不重复发送。
    action = None
    try:
        action = Path(sys.argv[1]).resolve()
        if ((action.name != ACTION and not re.fullmatch(r"后续-\d{2}", action.name)) or action.parent.name != "执行记录"
                or action.parents[2] != ROOT / "projects"):
            raise ValueError("无效的动作记录。")
        (action / "出站领取").touch(exist_ok=False)
        worker(action)
    except PreConnectError as exc:
        print(f"[DeepSeek 本地建连失败] {exc}", file=sys.stderr, flush=True)
        sys.exit(PRE_CONNECT_EXIT_CODE)
    except (OSError, HTTPException, ValueError, KeyError, IndexError) as exc:
        safe_msg = _sanitize_error_message(exc)
        if action is not None and action.is_dir() and not (action / TRANSPORT_ERROR_FILE).is_file():
            _write_transport_error(action, exc, stage="传输中", request_sent=True)
        print(f"[DeepSeek 传输异常] {safe_msg}", file=sys.stderr, flush=True)
        sys.exit(1)
