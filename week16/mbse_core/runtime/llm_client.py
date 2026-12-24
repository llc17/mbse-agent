"""Provider-configurable, stdlib-only OpenAI-compatible SSE LLM client with shared budget governance.

Design invariants:
- Pure standard-library implementation; ZERO domain-pack logic and ZERO ``import v14_*``.
- Default provider profile targets DeepSeek ``deepseek-flash`` (DeepSeek-V4.1-Flash-1214) with
  ``thinking={"type": "enabled"}``, ``reasoning_effort="max"``, official ``max_tokens=393216``,
  streaming idle timeout ``120 s``, and relaxed wall-clock cap ``1800 s``.
- ``DEEPSEEK_API_KEY`` (or configured ``api_key_env``) is loaded strictly on demand from the
  environment or repository-root ``.env`` and triple-redacted across all logs, audit files,
  transport-error receipts, and exceptions.
- Strict slot accounting via ``mbse_core.runtime.budget``:
  - Pre-connect unsent errors (``outbound_sent=False``) record ``transport_error.json`` and
    auto-release the slot so the ledger stays unblocked.
  - Post-connect errors (``outbound_sent=True``, mid-stream drop, idle/wall timeout, HTTP error,
    or HTTP 200 missing valid ``usage``) NEVER silently finalize as ``$0``; they record
    ``outbound_sent=True`` and leave the slot unresolved until operator inspection or explicit
    ``settle_unresolved_slot_conservatively()``.
- Injectable ``transport`` callback supports 100% offline unit testing of SSE streaming, idle
  timeouts, usage validation, budget blocking, and secret redaction.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from decimal import Decimal
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import re
import socket
import ssl
import time
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import urlsplit

from .budget import (
    SlotUsageRecord,
    _atomic_write_json,
    claim_slot,
    finalize_slot,
    record_slot_transport_error,
    release_confirmed_unsent_slot,
)
from .project_store import WEEK16_ROOT

DEFAULT_PROVIDER_NAME = "deepseek"
DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_CHAT_COMPLETIONS_PATH = "/chat/completions"
DEFAULT_API_KEY_ENV = "DEEPSEEK_API_KEY"
DEFAULT_MODEL = "deepseek-flash"  # DeepSeek-V4.1-Flash-1214
DEFAULT_THINKING_TYPE = "enabled"
DEFAULT_REASONING_EFFORT = "max"
DEFAULT_MAX_TOKENS = 393216  # Official max output tokens; never artificially lowered
DEFAULT_IDLE_TIMEOUT_S = 120.0
DEFAULT_WALL_TIMEOUT_S = 1800.0
DEFAULT_CONNECT_TIMEOUT_S = 30.0
DEFAULT_INPUT_USD_PER_M = Decimal("0.30")
DEFAULT_OUTPUT_USD_PER_M = Decimal("1.20")

_REDACTED = "[REDACTED_API_KEY]"
_AUTH_HEADER_RE = re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)(\S+)")
_BEARER_TOKEN_RE = re.compile(r"(?i)\b(bearer\s+)([A-Za-z0-9._\-]{8,})")
_SK_TOKEN_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b")
_ENV_ASSIGN_SECRET_RE = re.compile(
    r"(?i)\b([A-Z0-9_]*(?:API_KEY|SECRET_KEY|ACCESS_TOKEN)\s*=\s*)([^\s'\"`]+|\"[^\"]*\"|'[^']*')"
)
_SENSITIVE_HEADER_KEYS = frozenset({"authorization", "x-api-key", "api-key", "proxy-authorization"})


class LlmClientError(RuntimeError):
    """Base error for generic LLM client failures."""


class LlmConfigError(LlmClientError):
    """Raised on invalid provider configuration or missing API key before claiming a budget slot."""


class LlmTransportError(LlmClientError):
    """Raised when an HTTP/SSE transport error occurs, preserving strict ``outbound_sent`` state."""

    def __init__(
        self,
        message: str,
        *,
        outbound_sent: bool,
        http_status: int | None = None,
        error_code: str = "transport_error",
    ) -> None:
        super().__init__(message)
        self.outbound_sent = bool(outbound_sent)
        self.http_status = http_status
        self.error_code = str(error_code or "transport_error")


class LlmUsageMissingError(LlmTransportError):
    """Raised when HTTP 200 completes without valid billing ``usage`` tokens (anti-$0 guard)."""

    def __init__(self, message: str, *, http_status: int = 200) -> None:
        super().__init__(
            message,
            outbound_sent=True,
            http_status=http_status,
            error_code="missing_usage",
        )


def redact_secrets(
    text: Any,
    *,
    secret_values: Sequence[str] = (),
) -> str:
    """Apply triple-layer redaction: exact secrets -> auth/bearer headers -> key token patterns."""
    out = str(text or "")
    # Layer 1: exact secret strings
    for secret in secret_values:
        s = str(secret or "")
        if len(s) >= 4:
            out = out.replace(s, _REDACTED)
    # Layer 2: Authorization / Bearer header formats
    out = _AUTH_HEADER_RE.sub(r"\1" + _REDACTED, out)
    out = _BEARER_TOKEN_RE.sub(r"\1" + _REDACTED, out)
    # Layer 3: sk-... token and *_API_KEY=... patterns
    out = _SK_TOKEN_RE.sub(_REDACTED, out)
    out = _ENV_ASSIGN_SECRET_RE.sub(r"\1" + _REDACTED, out)
    return out


def sanitize_headers_for_audit(
    headers: Mapping[str, str],
    *,
    secret_values: Sequence[str] = (),
) -> dict[str, str]:
    """Return a copy of HTTP headers with all auth/key headers redacted."""
    clean: dict[str, str] = {}
    for k, v in headers.items():
        if str(k).strip().lower() in _SENSITIVE_HEADER_KEYS:
            clean[str(k)] = f"Bearer {_REDACTED}" if str(k).strip().lower() == "authorization" else _REDACTED
        else:
            clean[str(k)] = redact_secrets(v, secret_values=secret_values)
    return clean


def _sanitize_obj_for_audit(value: Any, *, secret_values: Sequence[str] = ()) -> Any:
    if isinstance(value, str):
        return redact_secrets(value, secret_values=secret_values)
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            ks = str(k)
            if ks.strip().lower() in _SENSITIVE_HEADER_KEYS or ks.strip().lower().endswith("api_key"):
                out[ks] = _REDACTED
            else:
                out[ks] = _sanitize_obj_for_audit(v, secret_values=secret_values)
        return out
    if isinstance(value, (list, tuple)):
        return [_sanitize_obj_for_audit(item, secret_values=secret_values) for item in value]
    return value


def load_api_key_on_demand(
    env_var: str = DEFAULT_API_KEY_ENV,
    *,
    dotenv_paths: Sequence[Path | str] | None = None,
) -> str:
    """Load an API key on demand from ``os.environ`` or repo-root ``.env`` without mutating globals."""
    key_name = str(env_var or "").strip()
    if not key_name:
        raise LlmConfigError("api_key_env 不能为空。")
    direct = os.environ.get(key_name, "").strip()
    if direct:
        return direct

    candidates: Sequence[Path | str]
    if dotenv_paths is not None:
        candidates = dotenv_paths
    else:
        candidates = (
            WEEK16_ROOT.parent / ".env",
            WEEK16_ROOT / ".env",
        )

    for item in candidates:
        p = Path(item)
        if not p.is_file():
            continue
        try:
            text = p.read_text(encoding="utf-8-sig")
        except OSError:
            continue
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):].strip()
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() != key_name:
                continue
            val = v.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            if val.strip():
                return val.strip()

    raise LlmConfigError(
        f"未找到 API 密钥环境变量 {key_name}（已按需检查环境变量与仓库根目录 .env，未外发任何请求）。"
    )


def estimate_input_tokens(messages: Sequence[Mapping[str, Any]]) -> int:
    """Conservative UTF-8 byte-based prompt token estimator (safe for mixed Chinese + JSON)."""
    total_bytes = 0
    for msg in messages:
        content = msg.get("content", "")
        if isinstance(content, str):
            total_bytes += len(content.encode("utf-8"))
        else:
            total_bytes += len(json.dumps(content, ensure_ascii=False).encode("utf-8"))
        total_bytes += len(str(msg.get("role", "")).encode("utf-8"))
    return max(1, int(math.ceil(total_bytes / 2.2)) + 48 * max(1, len(messages)))


@dataclass(frozen=True)
class LlmProviderConfig:
    """Provider-agnostic OpenAI-compatible chat-completions configuration."""

    provider_name: str = DEFAULT_PROVIDER_NAME
    base_url: str = DEFAULT_BASE_URL
    chat_completions_path: str = DEFAULT_CHAT_COMPLETIONS_PATH
    api_key_env: str = DEFAULT_API_KEY_ENV
    model: str = DEFAULT_MODEL
    thinking_type: str | None = DEFAULT_THINKING_TYPE
    reasoning_effort: str | None = DEFAULT_REASONING_EFFORT
    max_tokens: int = DEFAULT_MAX_TOKENS
    idle_timeout_s: float = DEFAULT_IDLE_TIMEOUT_S
    wall_timeout_s: float = DEFAULT_WALL_TIMEOUT_S
    connect_timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S
    temperature: float | None = None
    stream: bool = True
    extra_headers: dict[str, str] = field(default_factory=dict)
    extra_body: dict[str, Any] = field(default_factory=dict)

    def endpoint_url(self) -> str:
        base = self.base_url.rstrip("/")
        path = self.chat_completions_path
        if not path.startswith("/"):
            path = "/" + path
        return base + path

    def to_audit_dict(self) -> dict[str, Any]:
        return {
            "provider_name": self.provider_name,
            "base_url": self.base_url,
            "endpoint_url": self.endpoint_url(),
            "api_key_env": self.api_key_env,
            "model": self.model,
            "thinking_type": self.thinking_type,
            "reasoning_effort": self.reasoning_effort,
            "max_tokens": self.max_tokens,
            "idle_timeout_s": self.idle_timeout_s,
            "wall_timeout_s": self.wall_timeout_s,
            "connect_timeout_s": self.connect_timeout_s,
            "temperature": self.temperature,
            "stream": self.stream,
        }


@dataclass(frozen=True)
class LlmTransportResponse:
    """Structured response returned by an injectable or built-in HTTP/SSE transport."""

    http_status: int
    headers: dict[str, str] = field(default_factory=dict)
    sse_chunks: Iterable[str | bytes] | None = None
    json_body: dict[str, Any] | None = None
    raw_text: str = ""


LlmTransportCallable = Callable[
    [str, dict[str, str], dict[str, Any], float, float, float],
    LlmTransportResponse | Iterable[str | bytes] | dict[str, Any],
]


@dataclass
class LlmCallResult:
    """Structured result of one completed and usage-verified LLM chat-completion call."""

    provider_name: str
    model: str
    content: str
    reasoning_content: str
    finish_reason: str
    http_status: int
    input_tokens: int
    output_tokens: int
    total_tokens: int
    reasoning_tokens: int
    prompt_cache_hit_tokens: int
    prompt_cache_miss_tokens: int
    actual_cost_usd: Decimal
    elapsed_s: float
    request_sha256: str
    response_sha256: str
    slot_id: str = ""
    slot_dir: Path | None = None
    usage_raw: dict[str, Any] = field(default_factory=dict)
    from_cache: bool = False

    def to_dict(self) -> dict[str, Any]:
        raw = asdict(self)
        raw["actual_cost_usd"] = str(self.actual_cost_usd)
        raw["slot_dir"] = str(self.slot_dir) if self.slot_dir is not None else None
        return raw


def _extract_nonneg_int(val: Any) -> int | None:
    if type(val) is int and val >= 0:
        return val
    return None


def _parse_verified_usage(usage_raw: Any) -> tuple[int, int, int, int, int, int]:
    """Validate billing ``usage`` object strictly; refuse missing/negative/non-integer tokens."""
    if not isinstance(usage_raw, Mapping):
        raise LlmUsageMissingError("HTTP 200 响应缺少 usage 计费字段，拒绝静默计 $0。")
    in_tok = _extract_nonneg_int(usage_raw.get("prompt_tokens"))
    out_tok = _extract_nonneg_int(usage_raw.get("completion_tokens"))
    if in_tok is None or out_tok is None:
        raise LlmUsageMissingError(
            "HTTP 200 响应的 usage 缺少合法非负整数 prompt_tokens 或 completion_tokens，拒绝静默计 $0。"
        )
    tot_raw = _extract_nonneg_int(usage_raw.get("total_tokens"))
    total_tok = tot_raw if tot_raw is not None else (in_tok + out_tok)

    # Extract reasoning_tokens from completion_tokens_details or top-level
    comp_details = usage_raw.get("completion_tokens_details")
    reas_tok = 0
    if isinstance(comp_details, Mapping):
        cand = _extract_nonneg_int(comp_details.get("reasoning_tokens"))
        if cand is not None:
            reas_tok = cand
    if reas_tok == 0:
        cand_top = _extract_nonneg_int(usage_raw.get("reasoning_tokens"))
        if cand_top is not None:
            reas_tok = cand_top

    # Extract prompt cache hit/miss tokens
    hit_tok = _extract_nonneg_int(usage_raw.get("prompt_cache_hit_tokens"))
    if hit_tok is None:
        prompt_details = usage_raw.get("prompt_tokens_details")
        if isinstance(prompt_details, Mapping):
            hit_tok = _extract_nonneg_int(prompt_details.get("cached_tokens"))
    miss_tok = _extract_nonneg_int(usage_raw.get("prompt_cache_miss_tokens"))
    return (
        in_tok,
        out_tok,
        total_tok,
        reas_tok,
        hit_tok if hit_tok is not None else 0,
        miss_tok if miss_tok is not None else 0,
    )


def parse_sse_stream_chunks(
    chunks: Iterable[str | bytes],
    *,
    idle_timeout_s: float = DEFAULT_IDLE_TIMEOUT_S,
    wall_timeout_s: float = DEFAULT_WALL_TIMEOUT_S,
    clock_fn: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Parse an OpenAI-compatible SSE stream while enforcing idle and wall-clock timeouts."""
    start_ts = clock_fn()
    last_data_ts = start_ts
    buffer = ""
    raw_hasher = hashlib.sha256()

    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    finish_reason = ""
    usage_raw: dict[str, Any] | None = None
    saw_done = False
    chunk_count = 0

    def _process_line(raw_line: str) -> None:
        nonlocal finish_reason, usage_raw, saw_done
        line = raw_line.strip()
        if not line or line.startswith(":"):
            return
        if not line.startswith("data:"):
            return
        data_str = line[5:].strip()
        if not data_str:
            return
        if data_str == "[DONE]":
            saw_done = True
            return
        try:
            obj = json.loads(data_str)
        except ValueError as exc:
            raise LlmTransportError(
                f"SSE 数据帧 JSON 解析失败：{exc}",
                outbound_sent=True,
                http_status=200,
                error_code="sse_malformed_json",
            ) from exc
        if not isinstance(obj, dict):
            return
        if isinstance(obj.get("usage"), dict):
            usage_raw = dict(obj["usage"])
        choices = obj.get("choices")
        if isinstance(choices, list) and choices:
            ch0 = choices[0] if isinstance(choices[0], dict) else {}
            fr = ch0.get("finish_reason")
            if isinstance(fr, str) and fr.strip():
                finish_reason = fr.strip()
            delta = ch0.get("delta")
            if isinstance(delta, dict):
                c_piece = delta.get("content")
                if isinstance(c_piece, str) and c_piece:
                    content_parts.append(c_piece)
                r_piece = delta.get("reasoning_content")
                if isinstance(r_piece, str) and r_piece:
                    reasoning_parts.append(r_piece)
            elif isinstance(ch0.get("message"), dict):
                msg_obj = ch0["message"]
                if isinstance(msg_obj.get("content"), str):
                    content_parts.append(msg_obj["content"])
                if isinstance(msg_obj.get("reasoning_content"), str):
                    reasoning_parts.append(msg_obj["reasoning_content"])

    try:
        for item in chunks:
            now = clock_fn()
            if (now - last_data_ts) > idle_timeout_s:
                raise LlmTransportError(
                    f"流式空闲超时：连续 {now - last_data_ts:.1f}s 无数据到达（阈值 {idle_timeout_s:.1f}s）。",
                    outbound_sent=True,
                    http_status=200,
                    error_code="stream_idle_timeout",
                )
            if (now - start_ts) > wall_timeout_s:
                raise LlmTransportError(
                    f"请求总时长超限：已耗时 {now - start_ts:.1f}s（上限 {wall_timeout_s:.1f}s）。",
                    outbound_sent=True,
                    http_status=200,
                    error_code="wall_timeout",
                )
            if isinstance(item, bytes):
                raw_hasher.update(item)
                piece = item.decode("utf-8", errors="replace")
            else:
                piece = str(item)
                raw_hasher.update(piece.encode("utf-8"))
            if piece:
                last_data_ts = now
                chunk_count += 1
            buffer += piece
            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                _process_line(line)
    except (socket.timeout, TimeoutError) as exc:
        raise LlmTransportError(
            f"流式读取空闲超时（idle_timeout_s={idle_timeout_s:.1f}s）：{exc}",
            outbound_sent=True,
            http_status=200,
            error_code="stream_idle_timeout",
        ) from exc
    except LlmTransportError:
        raise
    except OSError as exc:
        raise LlmTransportError(
            f"流式读取中断（outbound_sent=True）：{exc}",
            outbound_sent=True,
            http_status=200,
            error_code="stream_disconnected",
        ) from exc

    if buffer.strip():
        _process_line(buffer)

    return {
        "content": "".join(content_parts),
        "reasoning_content": "".join(reasoning_parts),
        "finish_reason": finish_reason or ("stop" if saw_done else ""),
        "usage": usage_raw,
        "saw_done": saw_done,
        "chunk_count": chunk_count,
        "response_sha256": raw_hasher.hexdigest(),
    }


def _parse_non_stream_json_body(body: Mapping[str, Any]) -> dict[str, Any]:
    raw_bytes = json.dumps(body, sort_keys=True, ensure_ascii=False).encode("utf-8")
    content = ""
    reasoning_content = ""
    finish_reason = ""
    choices = body.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], Mapping):
        ch0 = choices[0]
        fr = ch0.get("finish_reason")
        if isinstance(fr, str):
            finish_reason = fr.strip()
        msg = ch0.get("message")
        if isinstance(msg, Mapping):
            if isinstance(msg.get("content"), str):
                content = msg["content"]
            if isinstance(msg.get("reasoning_content"), str):
                reasoning_content = msg["reasoning_content"]
    usage_raw = dict(body["usage"]) if isinstance(body.get("usage"), Mapping) else None
    return {
        "content": content,
        "reasoning_content": reasoning_content,
        "finish_reason": finish_reason,
        "usage": usage_raw,
        "saw_done": True,
        "chunk_count": 1,
        "response_sha256": hashlib.sha256(raw_bytes).hexdigest(),
    }


def _http_client_sse_transport(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    idle_timeout_s: float,
    wall_timeout_s: float,
    connect_timeout_s: float,
) -> LlmTransportResponse:
    """Stdlib ``http.client`` transport separating pre-connect unsent vs post-connect errors."""
    parsed = urlsplit(url)
    scheme = (parsed.scheme or "https").lower()
    host = parsed.hostname
    if not host:
        raise LlmTransportError(
            f"无效的 LLM 接口 URL（缺少主机名）：{url!r}",
            outbound_sent=False,
            error_code="invalid_url",
        )
    port = parsed.port or (443 if scheme == "https" else 80)
    target_path = parsed.path or "/"
    if parsed.query:
        target_path = f"{target_path}?{parsed.query}"

    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req_headers = dict(headers)
    req_headers.setdefault("Content-Type", "application/json")
    req_headers.setdefault("Accept", "text/event-stream")
    req_headers["Content-Length"] = str(len(body_bytes))

    conn: http.client.HTTPConnection
    if scheme == "https":
        conn = http.client.HTTPSConnection(
            host,
            port,
            timeout=connect_timeout_s,
            context=ssl.create_default_context(),
        )
    elif scheme == "http":
        conn = http.client.HTTPConnection(host, port, timeout=connect_timeout_s)
    else:
        raise LlmTransportError(
            f"不支持的 URL 协议 {scheme!r}（仅支持 http/https）。",
            outbound_sent=False,
            error_code="unsupported_scheme",
        )

    # Phase 1: Establish TCP/TLS connection BEFORE any request bytes leave the host
    try:
        conn.connect()
    except (OSError, socket.timeout, ssl.SSLError, http.client.HTTPException) as exc:
        try:
            conn.close()
        except Exception:
            pass
        raise LlmTransportError(
            f"预建连失败（未外发请求，outbound_sent=False）：{exc}",
            outbound_sent=False,
            error_code="pre_connect_failed",
        ) from exc

    # Phase 2: Send request bytes -> conservatively outbound_sent=True from here on
    try:
        if conn.sock is not None:
            conn.sock.settimeout(idle_timeout_s)
        conn.putrequest("POST", target_path)
        for hk, hv in req_headers.items():
            conn.putheader(hk, hv)
        conn.endheaders(body_bytes)
        resp = conn.getresponse()
    except (OSError, socket.timeout, ssl.SSLError, http.client.HTTPException) as exc:
        try:
            conn.close()
        except Exception:
            pass
        raise LlmTransportError(
            f"出站发送或响应头读取失败（outbound_sent=True）：{exc}",
            outbound_sent=True,
            error_code="post_send_failed",
        ) from exc

    status = int(resp.status)
    resp_headers = {k.lower(): v for k, v in resp.getheaders()}
    ctype = resp_headers.get("content-type", "").lower()

    if status != 200 or "text/event-stream" not in ctype:
        try:
            raw_bytes = resp.read()
        except (OSError, socket.timeout, http.client.HTTPException) as exc:
            raise LlmTransportError(
                f"响应体读取中断（HTTP {status}，outbound_sent=True）：{exc}",
                outbound_sent=True,
                http_status=status,
                error_code="response_read_failed",
            ) from exc
        finally:
            try:
                conn.close()
            except Exception:
                pass
        raw_text = raw_bytes.decode("utf-8", errors="replace")
        parsed_json: dict[str, Any] | None = None
        if raw_text.strip().startswith("{"):
            try:
                obj = json.loads(raw_text)
                if isinstance(obj, dict):
                    parsed_json = obj
            except ValueError:
                parsed_json = None
        return LlmTransportResponse(
            http_status=status,
            headers=resp_headers,
            json_body=parsed_json,
            raw_text=raw_text,
        )

    def _stream_lines() -> Iterable[bytes]:
        try:
            while True:
                if conn.sock is not None:
                    conn.sock.settimeout(idle_timeout_s)
                line = resp.readline()
                if not line:
                    break
                yield line
        finally:
            try:
                conn.close()
            except Exception:
                pass

    return LlmTransportResponse(
        http_status=status,
        headers=resp_headers,
        sse_chunks=_stream_lines(),
    )


class OpenAICompatibleLlmClient:
    """Provider-configurable OpenAI-compatible SSE client integrated with ``budget.py``."""

    def __init__(
        self,
        config: LlmProviderConfig | None = None,
        *,
        transport: LlmTransportCallable | None = None,
        api_key: str | None = None,
        dotenv_paths: Sequence[Path | str] | None = None,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config or LlmProviderConfig()
        self._transport = transport
        self._explicit_api_key = api_key
        self._dotenv_paths = dotenv_paths
        self._clock_fn = clock_fn

    def build_request_payload(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
        response_format: dict[str, Any] | None = None,
        extra_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        eff_max_tokens = int(self.config.max_tokens if max_tokens is None else max_tokens)
        if eff_max_tokens <= 0:
            raise LlmConfigError(f"max_tokens 必须为正整数：{eff_max_tokens}")
        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": [dict(m) for m in messages],
            "max_tokens": eff_max_tokens,
            "stream": bool(self.config.stream),
        }
        if self.config.stream:
            payload["stream_options"] = {"include_usage": True}
        if self.config.thinking_type:
            payload["thinking"] = {"type": self.config.thinking_type}
        if self.config.reasoning_effort:
            payload["reasoning_effort"] = self.config.reasoning_effort
        eff_temp = self.config.temperature if temperature is None else temperature
        if eff_temp is not None:
            payload["temperature"] = float(eff_temp)
        if response_format is not None:
            payload["response_format"] = dict(response_format)
        if self.config.extra_body:
            payload.update(self.config.extra_body)
        if extra_body:
            payload.update(extra_body)
        return payload

    @staticmethod
    def compute_request_sha256(payload: Mapping[str, Any]) -> str:
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def _resolve_api_key(self) -> str:
        if self._explicit_api_key is not None and self._explicit_api_key.strip():
            return self._explicit_api_key.strip()
        if self._transport is not None:
            # Offline mock transport does not require a real external credential
            return os.environ.get(self.config.api_key_env, "").strip() or "mock-offline-key"
        return load_api_key_on_demand(
            self.config.api_key_env,
            dotenv_paths=self._dotenv_paths,
        )

    def chat_completion(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        budget_project_dir: Path | str | None = None,
        policy_path: Path | str | None = None,
        category: str = "design",
        action: str = "llm_chat",
        record_subdir: Path | str | None = None,
        is_repair: bool = False,
        current_sysml_sha256: str | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        response_format: dict[str, Any] | None = None,
        extra_body: dict[str, Any] | None = None,
        write_audit_files: bool = True,
    ) -> LlmCallResult:
        """Execute one budget-governed, usage-verified, secret-redacted LLM call."""
        secret_key = self._resolve_api_key()
        secrets_to_redact = [secret_key] if secret_key and secret_key != "mock-offline-key" else []
        env_key = os.environ.get(self.config.api_key_env, "").strip()
        if env_key:
            secrets_to_redact.append(env_key)

        payload = self.build_request_payload(
            messages,
            max_tokens=max_tokens,
            temperature=temperature,
            response_format=response_format,
            extra_body=extra_body,
        )
        req_sha = self.compute_request_sha256(payload)
        est_in = estimate_input_tokens(messages)
        res_out = int(payload["max_tokens"])

        slot: SlotUsageRecord | None = None
        if budget_project_dir is not None:
            slot = claim_slot(
                budget_project_dir,
                category=category,
                action=action,
                request_sha256=req_sha,
                record_subdir=record_subdir,
                reserved_input_tokens=est_in,
                reserved_output_tokens=res_out,
                is_repair=is_repair,
                policy_path=policy_path,
                current_sysml_sha256=current_sysml_sha256,
            )

        url = self.config.endpoint_url()
        headers = {
            "Authorization": f"Bearer {secret_key}",
            "Content-Type": "application/json",
            **dict(self.config.extra_headers),
        }

        if slot is not None and write_audit_files:
            _atomic_write_json(
                slot.slot_dir / "request_audit.json",
                {
                    "provider": self.config.to_audit_dict(),
                    "url": redact_secrets(url, secret_values=secrets_to_redact),
                    "headers": sanitize_headers_for_audit(headers, secret_values=secrets_to_redact),
                    "request_sha256": req_sha,
                    "estimated_input_tokens": est_in,
                    "reserved_output_tokens": res_out,
                    "payload": _sanitize_obj_for_audit(payload, secret_values=secrets_to_redact),
                },
            )

        transport_fn = self._transport or _http_client_sse_transport
        t0 = self._clock_fn()

        try:
            raw_resp = transport_fn(
                url,
                headers,
                payload,
                float(self.config.idle_timeout_s),
                float(self.config.wall_timeout_s),
                float(self.config.connect_timeout_s),
            )
            if isinstance(raw_resp, LlmTransportResponse):
                tresp = raw_resp
            elif isinstance(raw_resp, Mapping):
                tresp = LlmTransportResponse(http_status=200, json_body=dict(raw_resp))
            else:
                tresp = LlmTransportResponse(http_status=200, sse_chunks=raw_resp)

            if tresp.http_status != 200:
                snippet = redact_secrets(
                    tresp.raw_text[:500] if tresp.raw_text else json.dumps(tresp.json_body or {}, ensure_ascii=False)[:500],
                    secret_values=secrets_to_redact,
                )
                raise LlmTransportError(
                    f"LLM 服务返回非 200 HTTP 状态码 {tresp.http_status}：{snippet}",
                    outbound_sent=True,
                    http_status=tresp.http_status,
                    error_code=f"http_{tresp.http_status}",
                )

            if tresp.sse_chunks is not None:
                parsed = parse_sse_stream_chunks(
                    tresp.sse_chunks,
                    idle_timeout_s=float(self.config.idle_timeout_s),
                    wall_timeout_s=float(self.config.wall_timeout_s),
                    clock_fn=self._clock_fn,
                )
            elif tresp.json_body is not None:
                parsed = _parse_non_stream_json_body(tresp.json_body)
            else:
                raise LlmUsageMissingError("HTTP 200 响应体为空且无 SSE 数据流，拒绝静默计 $0。")

            in_tok, out_tok, tot_tok, reas_tok, cache_hit, cache_miss = _parse_verified_usage(parsed.get("usage"))
            elapsed_s = round(max(0.0, self._clock_fn() - t0), 4)

            if slot is not None:
                fin = finalize_slot(
                    slot.slot_dir,
                    http_status=tresp.http_status,
                    response_sha256=str(parsed["response_sha256"]),
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    request_sha256=req_sha,
                )
                actual_cost = fin.actual_cost_usd
                slot_id = fin.slot_id
                slot_dir_out: Path | None = fin.slot_dir
                if write_audit_files:
                    _atomic_write_json(
                        slot.slot_dir / "response_audit.json",
                        _sanitize_obj_for_audit(
                            {
                                "http_status": tresp.http_status,
                                "model": self.config.model,
                                "finish_reason": parsed["finish_reason"],
                                "content": parsed["content"],
                                "reasoning_content_chars": len(parsed["reasoning_content"]),
                                "usage": parsed["usage"],
                                "input_tokens": in_tok,
                                "output_tokens": out_tok,
                                "reasoning_tokens": reas_tok,
                                "prompt_cache_hit_tokens": cache_hit,
                                "prompt_cache_miss_tokens": cache_miss,
                                "actual_cost_usd": str(actual_cost),
                                "elapsed_s": elapsed_s,
                                "response_sha256": parsed["response_sha256"],
                            },
                            secret_values=secrets_to_redact,
                        ),
                    )
            else:
                actual_cost = (
                    Decimal(in_tok) * DEFAULT_INPUT_USD_PER_M + Decimal(out_tok) * DEFAULT_OUTPUT_USD_PER_M
                ) / Decimal(1_000_000)
                slot_id = ""
                slot_dir_out = None

            return LlmCallResult(
                provider_name=self.config.provider_name,
                model=self.config.model,
                content=str(parsed["content"]),
                reasoning_content=str(parsed["reasoning_content"]),
                finish_reason=str(parsed["finish_reason"]),
                http_status=tresp.http_status,
                input_tokens=in_tok,
                output_tokens=out_tok,
                total_tokens=tot_tok,
                reasoning_tokens=reas_tok,
                prompt_cache_hit_tokens=cache_hit,
                prompt_cache_miss_tokens=cache_miss,
                actual_cost_usd=actual_cost,
                elapsed_s=elapsed_s,
                request_sha256=req_sha,
                response_sha256=str(parsed["response_sha256"]),
                slot_id=slot_id,
                slot_dir=slot_dir_out,
                usage_raw=dict(parsed["usage"] or {}),
                from_cache=False,
            )

        except LlmTransportError as exc:
            safe_msg = redact_secrets(str(exc), secret_values=secrets_to_redact)
            if slot is not None:
                record_slot_transport_error(
                    slot.slot_dir,
                    outbound_sent=exc.outbound_sent,
                    error_summary=safe_msg,
                )
                if not exc.outbound_sent:
                    release_confirmed_unsent_slot(slot.slot_dir)
            if isinstance(exc, LlmUsageMissingError):
                raise LlmUsageMissingError(safe_msg, http_status=exc.http_status or 200) from None
            raise LlmTransportError(
                safe_msg,
                outbound_sent=exc.outbound_sent,
                http_status=exc.http_status,
                error_code=exc.error_code,
            ) from None
        except Exception as exc:
            safe_msg = redact_secrets(f"LLM 调用异常（保守记 outbound_sent=True）：{exc}", secret_values=secrets_to_redact)
            if slot is not None:
                record_slot_transport_error(
                    slot.slot_dir,
                    outbound_sent=True,
                    error_summary=safe_msg,
                )
            raise LlmTransportError(
                safe_msg,
                outbound_sent=True,
                error_code="unexpected_transport_error",
            ) from None


__all__ = [
    "DEFAULT_API_KEY_ENV",
    "DEFAULT_BASE_URL",
    "DEFAULT_CHAT_COMPLETIONS_PATH",
    "DEFAULT_CONNECT_TIMEOUT_S",
    "DEFAULT_IDLE_TIMEOUT_S",
    "DEFAULT_INPUT_USD_PER_M",
    "DEFAULT_MAX_TOKENS",
    "DEFAULT_MODEL",
    "DEFAULT_OUTPUT_USD_PER_M",
    "DEFAULT_PROVIDER_NAME",
    "DEFAULT_REASONING_EFFORT",
    "DEFAULT_THINKING_TYPE",
    "DEFAULT_WALL_TIMEOUT_S",
    "LlmCallResult",
    "LlmClientError",
    "LlmConfigError",
    "LlmProviderConfig",
    "LlmTransportCallable",
    "LlmTransportError",
    "LlmTransportResponse",
    "LlmUsageMissingError",
    "OpenAICompatibleLlmClient",
    "estimate_input_tokens",
    "load_api_key_on_demand",
    "parse_sse_stream_chunks",
    "redact_secrets",
    "sanitize_headers_for_audit",
]
