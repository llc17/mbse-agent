"""V14 M3 Controlled LLM Control-Section Rewrite Channel with Budget Auth, Claim Ledger & Evidence Trail.

Strict invariants:
1. Input is strictly validated ``model.sysml`` + ``spec_audit.json`` + deterministic
   ``build_multibody_skeleton`` physical skeleton + ``control_interface_summary``.
2. The LLM is ONLY permitted to output ``V13_AI_CONTROL_VARS`` and ``V13_AI_CONTROL_EQUATIONS``
   (plus an optional concise Chinese ``strategy_summary``). It NEVER modifies ``model.sysml``
   or any locked physical skeleton fence.
3. Reuses V14/V13 budget authorization, SQLite ``BEGIN IMMEDIATE`` request claim ledger,
   raw request/response SHA-256 receipts, conservative USD cost ceiling, and strict finite
   repair caps. Stops immediately on missing auth, expired window, binding mismatch, or
   exhausted request/repair/token/USD budgets — NEVER retries infinitely.
4. Supports injectable ``llm_caller`` for 100% offline zero-cost unit testing (M3a), while
   defaulting to real streaming DeepSeek API (``deepseek-flash``) only when explicitly
   authorized (M3b).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from http.client import HTTPException, HTTPSConnection
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
import time
from typing import Any, Callable

from .design_http import (
    HISTORICAL_BUDGET_ID,
    PreConnectError,
    _assemble_sse,
    _is_pre_connect_error,
    _sanitize_error_message,
    _write_transport_error,
    api_key,
)
from .design_runtime import strict_json
from .v14_budget import (
    CONTROL_LEDGER_FILENAME,
    CONTROL_RECORDS_REL_DIR,
    DEFAULT_V14_DURATION_MINUTES,
    DEFAULT_V14_FEE_USD,
    DEFAULT_V14_REPAIRS_PER_ACTION,
    DEFAULT_V14_REQUESTS,
    LEGACY_CONTROL_BUDGET_REL_PATH,
    SHARED_BUDGET_REL_PATH,
    collect_merged_usage,
    format_unresolved_slots_block,
    inspect_shared_budget,
    normalize_budget,
    serialize_merged_usage,
)
from .model_settings import (
    MIN_OUTPUT_TOKENS,
    MODEL,
    MODEL_VERSION,
    SUPPORTED_MODELS,
    model_info,
    require_current_model,
    streaming_settings,
)
from .multibody_assembly import (
    CONTROL_GATE_VERSION,
    MULTIBODY_MODEL_NAME,
    MULTIBODY_MODELICA_REPAIR_SYSTEM,
    check_multibody_modelica,
    control_interface_summary,
    extract_control_reply,
    multibody_system_prompt,
    splice_control_sections,
)

BUDGET_REL_PATH = SHARED_BUDGET_REL_PATH
LEGACY_BUDGET_REL_PATH = LEGACY_CONTROL_BUDGET_REL_PATH
RECORDS_REL_DIR = CONTROL_RECORDS_REL_DIR
LEDGER_FILENAME = CONTROL_LEDGER_FILENAME

ACTION_INITIAL_REWRITE = "V14控制区段重写"
ACTION_CONTROL_REPAIR = "V14控制区段纠错"

V14_CONTROL_ONLY_BASE_SYSTEM = """你正在为 V14 通用多体爬楼小车（V13MultiBody）重写 Modelica 控制区段。
`model.sysml` 唯一物理正本以及确定性物理骨架（参数、车架、轮组、活动机构、地形折线、连接、EnergyLedger 能量台账与观测输出）全部已由程序永久锁定，你绝不能输出或修改 SysML，也绝不能改写锁定物理骨架，只需输出控制变量声明与控制方程，程序会自动确定性拼入锁定骨架并通过静态门禁。

只返回严格 JSON 对象（禁止 Markdown 代码围栏或额外说明），包含以下字段：
- "control_vars"：填入 `V13_AI_CONTROL_VARS` 的局部控制辅助变量及控制原语声明（若无需辅助变量写 ""；严禁出现 `protected`/`public` 分节关键字）；
- "control_equations"：填入 `V13_AI_CONTROL_EQUATIONS` 的控制方程（非空）；
- "strategy_summary"（可选）：1–3 句简洁中文，说明针对当前拓扑结构的控制思路。

【核心规则】
1. 仔细核对用户消息中的「允许控制接口」与「物理骨架」：
   - 每个主动轮 `<wid>` 必须在 `control_equations` 中对 `<wid>_cmdTorque`（N·m）精确赋值 1 次，且禁止所有主动轮恒赋 0；从动轮（`driven=false`）已在锁定拓扑区硬连 `driveTorque = 0.0`，严禁赋值。
   - 每个直线伸缩机构 `<mid>` 位置伺服须对 `<mid>_cmdS`（m）赋值 1 次，直驱须对 `<mid>_cmdForce`（N）赋值 1 次。
   - 每个转动摆臂机构 `<mid>` 位置伺服须对 `<mid>_cmdDeg`（度 °）赋值 1 次，直驱须对 `<mid>_cmdTorque`（N·m）赋值 1 次。
   - 严禁给已经从模型中删除的旧轮组或旧机构变量赋值，严禁引用骨架中未声明的参数或组件。
2. Modelica 内置仿真时间变量是 `time`（严禁使用未声明变量 `t`）；条件切换与限幅强烈建议使用 `noEvent(...)` 避免事件抖振。
3. 严禁出现：`connect(`、`V13MultiBody.`、`V13Planar.`、`Modelica.Mechanics`、`external`、`Modelica.Utilities`、`initial equation`、`algorithm`、`parameter`、`annotation`、`protected`/`public`、修改锁定组件或对非自建状态使用 `der(...)`。
4. 推荐优先使用 `V13ControlPrimitives.TractionWheelDrive` 等预验证控制原语；使用 `TractionWheelDrive` 时，`fn` 必须经一阶低通状态变量（如 `Real wFnFilt(start=0.0, fixed=true);` + `der(wFnFilt) = (w.contactNormal - wFnFilt) / 0.05;`）滤波后接入，`vActual` 必须接平动速度（`w.vx` 或 `chassis.vx`），严禁直接接 `contactNormal` 或 `omegaCW*radius`。
5. 若用户消息包含「用户控制策略与机构时序」（来自规格表的「驱动与控制策略」和「机构动作时序与切换」），须严格遵循用户指定的驱动分配、目标速度、制动方式与机构动作时机，不可忽略；若包含「力学诊断与历轮调参反馈」，须针对其中指出的失速、打滑、抬头、撞阶或机构干预不足等问题作针对性改进，同时保留历史有效策略。"""

USER_CONTROL_FIELD_NAMES = ("驱动与控制策略", "机构动作时序与切换")


@dataclass
class ControlRewriteResult:
    """Structured result of controlled LLM control-section rewriting."""

    status: str  # "ok" | "budget_authorization_required" | "budget_binding_mismatch" | "budget_exhausted" | "control_rewrite_failed" | "error"
    control_vars: str | None = None
    control_equations: str | None = None
    assembled_mo: str | None = None
    strategy_summary: str = ""
    model: str = ""
    attempts: int = 0
    repairs_used: int = 0
    max_repairs: int = 0
    control_gate: dict[str, Any] = field(default_factory=dict)
    attempts_log: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    evidence_path: str | None = None
    issues: list[str] = field(default_factory=list)
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _sha256_bytes(data: bytes) -> str:
    return sha256(data).hexdigest()


def _sha256_text(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


def _json_bytes(obj: Any) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("wb", dir=path.parent, delete=False, suffix=".tmp") as tmp:
        tmp.write(data)
        tmp_path = Path(tmp.name)
    try:
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _estimate_prompt_tokens(messages: list[dict[str, str]]) -> int:
    return 512 + sum(128 + len(str(m.get("content", "")).encode("utf-8")) for m in messages)


def write_control_rewrite_budget(
    project_dir: Path | str,
    *,
    budget_id: str,
    approval_record: str,
    max_requests: int = DEFAULT_V14_REQUESTS,
    max_repairs: int = DEFAULT_V14_REPAIRS_PER_ACTION,
    max_cost_usd: str | float | Decimal = DEFAULT_V14_FEE_USD,
    model: str = MODEL,
    duration_minutes: int = DEFAULT_V14_DURATION_MINUTES,
    timeout_s: int = 1800,
    max_input_tokens_per_req: int = 600_000,
    max_total_input_tokens: int | None = None,
    max_output_tokens_per_req: int | None = None,
    max_total_output_tokens: int | None = None,
    bound_sysml_sha256: str | None = None,
    start_utc: datetime | None = None,
) -> Path:
    """Write a canonical V14 shared budget authorization file under ``执行授权/共享预算.json`` (G8)."""
    pdir = Path(project_dir).resolve()
    mname, minfo = model_info(model)
    start = start_utc or datetime.now(timezone.utc)
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    stop = start + timedelta(minutes=int(duration_minutes))
    req_cap = int(max_requests)
    rep_cap = int(max_repairs)
    in_per_req = int(max_input_tokens_per_req)
    in_tot = int(max_total_input_tokens) if max_total_input_tokens is not None else req_cap * in_per_req
    out_per_req = int(max_output_tokens_per_req) if max_output_tokens_per_req is not None else int(minfo["max_output_tokens"])
    out_tot = int(max_total_output_tokens) if max_total_output_tokens is not None else req_cap * out_per_req
    fee_str = str(Decimal(str(max_cost_usd)))
    payload: dict[str, Any] = {
        "schema": "v14_shared_budget_v1",
        "状态": "已批准",
        "编号": str(budget_id),
        "项目": pdir.name,
        "模型": mname,
        "模型版本": minfo["version"],
        "批准原文": str(approval_record),
        "用户批准记录": str(approval_record),
        "依据说明": str(approval_record),
        "开始UTC": start.isoformat(),
        "截止UTC": stop.isoformat(),
        "请求次数": req_cap,
        "最大请求次数": req_cap,
        "每动作纠错次数": rep_cap,
        "最大纠错次数": rep_cap,
        "纠错轮数": rep_cap,
        "纠错请求次数": rep_cap,
        "单次输入": in_per_req,
        "单次输入token上限": in_per_req,
        "输入token": in_tot,
        "累计输入token上限": in_tot,
        "单次输出": out_per_req,
        "单次输出token上限": out_per_req,
        "输出token": out_tot,
        "累计输出token上限": out_tot,
        "输入单价USD每百万": str(minfo["peak_input_usd_per_m"]),
        "输出单价USD每百万": str(minfo["peak_output_usd_per_m"]),
        "费用USD": fee_str,
        "费用上限USD": fee_str,
        "请求超时秒": int(timeout_s),
        "单次超时秒": int(timeout_s),
    }
    if bound_sysml_sha256:
        payload["绑定SysML_SHA256"] = str(bound_sysml_sha256)
    target = pdir / BUDGET_REL_PATH
    _atomic_write_bytes(target, _json_bytes(payload))
    return target


def _slot_order(name: str) -> int:
    m = re.fullmatch(r"请求-(\d{2,})", name or "")
    return int(m.group(1)) if m else -1


def get_control_rewrite_usage(project_dir: Path | str, *, auto_release_unsent: bool = True) -> dict[str, Any]:
    """Compute merged 3-directory requests, per-action control repairs, tokens, conservative USD & unresolved slots (G8+G13)."""
    return collect_merged_usage(project_dir, auto_release_unsent=auto_release_unsent)


def inspect_control_rewrite_budget(
    project_dir: Path | str,
    *,
    current_sysml_sha256: str | None = None,
    auto_release_unsent: bool = True,
) -> dict[str, Any]:
    """Inspect unified ``执行授权/共享预算.json`` (legacy ``控制重写预算.json`` read-only fallback) & 3-dir merged usage (G8+G13)."""
    return inspect_shared_budget(
        project_dir,
        current_sysml_sha256=current_sysml_sha256,
        auto_release_unsent=auto_release_unsent,
    )


def _serialize_usage(usage: dict[str, Any]) -> dict[str, Any]:
    return serialize_merged_usage(usage)


def _choose_effective_max_tokens(
    budget: dict[str, Any],
    usage: dict[str, Any],
    prompt_bound: int,
) -> int:
    budget = normalize_budget(budget)
    model_name = budget["模型"]
    _, info = model_info(model_name)
    in_rate = Decimal(str(budget.get("输入单价USD每百万", info["peak_input_usd_per_m"])))
    out_rate = Decimal(str(budget.get("输出单价USD每百万", info["peak_output_usd_per_m"])))
    rem_out = min(
        int(budget["单次输出token上限"]),
        int(budget["累计输出token上限"]) - int(usage["output_tokens"]),
        int(info["max_output_tokens"]),
    )
    rem_fee = Decimal(str(budget["费用上限USD"])) - Decimal(str(usage["estimated_cost_usd"]))
    in_fee = (Decimal(prompt_bound) * in_rate) / Decimal(1_000_000)
    avail_out_fee = rem_fee - in_fee
    if avail_out_fee <= 0:
        return 0
    fee_cap_tokens = int((avail_out_fee * Decimal(1_000_000)) // out_rate)
    eff = min(rem_out, fee_cap_tokens)
    return max(0, eff)


def _real_deepseek_transport(body: dict[str, Any], slot: Path, timeout_s: float) -> tuple[int, bytes]:
    """Send streaming HTTPS request to ``api.deepseek.com/chat/completions`` with receipt integrity."""
    payload = _json_bytes(body)
    key = api_key()
    want_stream = bool(body.get("stream"))
    conn = HTTPSConnection("api.deepseek.com", timeout=float(timeout_s))
    connected = False
    try:
        headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer " + key,
        }
        if want_stream:
            headers["Accept"] = "text/event-stream"
        try:
            conn.connect()
            connected = True
        except OSError as exc:
            if _is_pre_connect_error(exc, connected=False):
                _write_transport_error(slot, exc, stage="本地建连", request_sent=False)
                raise PreConnectError(_sanitize_error_message(exc)) from exc
            _write_transport_error(slot, exc, stage="建连异常", request_sent=True)
            raise RuntimeError(_sanitize_error_message(exc)) from exc
        try:
            conn.request("POST", "/chat/completions", payload, headers)
        except OSError as exc:
            if _is_pre_connect_error(exc, connected=connected):
                _write_transport_error(slot, exc, stage="本地建连", request_sent=False)
                raise PreConnectError(_sanitize_error_message(exc)) from exc
            _write_transport_error(slot, exc, stage="发送请求中", request_sent=True)
            raise RuntimeError(_sanitize_error_message(exc)) from exc

        try:
            resp = conn.getresponse()
            content_type = (resp.getheader("Content-Type") or "").lower()
            is_sse = (200 <= resp.status < 300) and (
                "text/event-stream" in content_type or (want_stream and "application/json" not in content_type)
            )
            if is_sse:
                sse_path = slot / "流式原文.sse"
                raw = _assemble_sse(resp, sse_path)
            else:
                raw = resp.read()
            return int(resp.status), raw
        except (OSError, HTTPException, ValueError) as exc:
            _write_transport_error(slot, exc, stage="接收响应中", request_sent=True)
            raise
    finally:
        conn.close()


def _claim_and_execute(
    project_dir: Path,
    *,
    action: str,
    body: dict[str, Any],
    budget: dict[str, Any],
    metadata: dict[str, Any],
    llm_caller: Callable[[dict[str, Any], Path, float], tuple[int, bytes]] | None = None,
) -> tuple[bytes, Path, bool]:
    """Claim a budget slot atomically under SQLite ``BEGIN IMMEDIATE`` and execute transport.

    Returns ``(raw_response_bytes, slot_path, reused_cached)``.
    """
    budget = normalize_budget(budget)
    model_name = budget["模型"]
    _, info = model_info(model_name)
    require_current_model(body, allowed_model=model_name, max_output_tokens=int(budget["单次输出token上限"]))

    payload = _json_bytes(body)
    req_sha = _sha256_bytes(payload)
    records_root = project_dir / RECORDS_REL_DIR
    records_root.mkdir(parents=True, exist_ok=True)
    db_path = records_root / LEDGER_FILENAME

    conn = sqlite3.connect(db_path, timeout=15)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS claims (
                slot_name TEXT PRIMARY KEY,
                budget_id TEXT NOT NULL,
                action TEXT NOT NULL,
                request_sha256 TEXT NOT NULL,
                claimed_utc TEXT NOT NULL
            )"""
        )
        # Check idempotent reuse of identical completed request under same budget
        existing_slots = sorted(
            (s for s in records_root.glob("请求-*") if s.is_dir()),
            key=lambda p: _slot_order(p.name),
        )
        for slot in existing_slots:
            lpath = slot / "启动.json"
            if not lpath.is_file():
                continue
            meta = strict_json(lpath.read_bytes())
            if (
                meta.get("请求SHA256") == req_sha
                and meta.get("动作") == action
                and meta.get("预算编号") == budget["编号"]
            ):
                http_p = slot / "响应" / "HTTP.json"
                raw_p = slot / "响应" / "原始回复.json"
                if not (http_p.is_file() and raw_p.is_file()):
                    raise ValueError(f"已有相同请求槽位 {slot.name} 回执未明，拒绝重复外发。")
                http = strict_json(http_p.read_bytes())
                raw = raw_p.read_bytes()
                if (http.get("请求SHA256"), http.get("原始回复SHA256")) != (req_sha, _sha256_bytes(raw)):
                    raise ValueError(f"槽位 {slot.name} 回执摘要与原文不符。")
                if not (200 <= int(http.get("HTTP状态", 0)) < 300):
                    raise ValueError(f"已有槽位 {slot.name} 返回非 2xx 状态 HTTP {http.get('HTTP状态')}。")
                conn.commit()
                return raw, slot, True

        # Re-check unresolved slots (across all 3 dirs, auto-releasing confirmed unsent) & time window & quotas atomically inside lock
        usage = get_control_rewrite_usage(project_dir, auto_release_unsent=True)
        if usage["unresolved_slots"]:
            raise ValueError(format_unresolved_slots_block(usage["unresolved_slots"]))

        start = datetime.fromisoformat(str(budget["开始UTC"]))
        stop = datetime.fromisoformat(str(budget["截止UTC"]))
        now = datetime.now(timezone.utc)
        if not (start <= now < stop):
            raise ValueError("控制重写预算窗口已到期。")

        prompt_bound = _estimate_prompt_tokens(body["messages"])
        output_bound = int(body["max_tokens"])
        is_repair = "纠错" in action
        if usage["requests_used"] >= int(budget["最大请求次数"]):
            raise ValueError(f"累计请求次数已达预算上限（{usage['requests_used']}/{budget['最大请求次数']}）。")
        if is_repair and usage["repairs_used"] >= int(budget["最大纠错次数"]):
            raise ValueError(f"累计纠错次数已达预算上限（{usage['repairs_used']}/{budget['最大纠错次数']}）。")
        if prompt_bound > min(int(budget["单次输入token上限"]), int(budget["累计输入token上限"]) - int(usage["input_tokens"])):
            raise ValueError("本次请求的输入 token 保守估算超过预算上限。")
        if output_bound > min(int(budget["单次输出token上限"]), int(budget["累计输出token上限"]) - int(usage["output_tokens"])):
            raise ValueError("本次请求的输出 token 上限超过预算剩余额度。")

        in_rate = Decimal(str(budget.get("输入单价USD每百万", info["peak_input_usd_per_m"])))
        out_rate = Decimal(str(budget.get("输出单价USD每百万", info["peak_output_usd_per_m"])))
        reserve_fee = (Decimal(prompt_bound) * in_rate + Decimal(output_bound) * out_rate) / Decimal(1_000_000)
        if usage["estimated_cost_usd"] + reserve_fee > Decimal(str(budget["费用上限USD"])):
            raise ValueError(
                f"本次保守费用预留（${reserve_fee}）叠加已用费用（${usage['estimated_cost_usd']}）"
                f"超出预算上限 ${budget['费用上限USD']}。"
            )

        # Verify credentials BEFORE claiming slot when using real DeepSeek transport
        if llm_caller is None:
            api_key()

        next_num = max((_slot_order(s.name) for s in existing_slots), default=0) + 1
        slot_name = f"请求-{next_num:02d}"
        slot = records_root / slot_name
        auth_snap = {
            "动作": action,
            "模型": model_name,
            "预算编号": budget["编号"],
            "输入上限": prompt_bound,
            "输出上限": output_bound,
            "输入单价USD每百万": str(in_rate),
            "输出单价USD每百万": str(out_rate),
            "请求超时秒": float(budget["单次超时秒"]),
        }
        launch_doc = {
            "动作": action,
            "预算编号": budget["编号"],
            "请求SHA256": req_sha,
            "启动UTC": now.isoformat(),
            "费用保守预留USD": str(reserve_fee),
            "执行授权": auth_snap,
            **{k: v for k, v in metadata.items() if v is not None},
        }
        with TemporaryDirectory(dir=records_root) as temp:
            staged = Path(temp) / "slot"
            staged.mkdir()
            (staged / "出站请求.json").write_bytes(payload)
            (staged / "启动.json").write_bytes(_json_bytes(launch_doc))
            staged.rename(slot)

        conn.execute(
            "INSERT INTO claims (slot_name, budget_id, action, request_sha256, claimed_utc) VALUES (?, ?, ?, ?, ?)",
            (slot_name, str(budget["编号"]), action, req_sha, now.isoformat()),
        )
        conn.commit()
    finally:
        conn.close()

    remaining_s = (datetime.fromisoformat(str(budget["截止UTC"])) - datetime.now(timezone.utc)).total_seconds()
    eff_timeout = min(float(budget["单次超时秒"]), max(1.0, remaining_s))
    transport = llm_caller if llm_caller is not None else _real_deepseek_transport
    try:
        http_status, raw = transport(body, slot, eff_timeout)
    except PreConnectError:
        # Confirmed unsent local network failure: release claim cleanly
        shutil.rmtree(slot, ignore_errors=True)
        c2 = sqlite3.connect(db_path, timeout=15)
        try:
            c2.execute("DELETE FROM claims WHERE slot_name = ?", (slot.name,))
            c2.commit()
        finally:
            c2.close()
        raise

    resp_dir = slot / "响应"
    with TemporaryDirectory(dir=slot) as temp:
        staged_r = Path(temp) / "resp"
        staged_r.mkdir()
        (staged_r / "原始回复.json").write_bytes(raw)
        sse_src = slot / "流式原文.sse"
        if sse_src.is_file():
            shutil.move(str(sse_src), str(staged_r / "流式原文.sse"))
        receipt = {
            "HTTP状态": int(http_status),
            "请求SHA256": req_sha,
            "原始回复SHA256": _sha256_bytes(raw),
            "响应UTC": datetime.now(timezone.utc).isoformat(),
        }
        (staged_r / "HTTP.json").write_bytes(_json_bytes(receipt))
        staged_r.rename(resp_dir)

    if not (200 <= int(http_status) < 300):
        raise ValueError(f"LLM 接口返回 HTTP {http_status}，原始回复已留证于 {resp_dir}")
    return raw, slot, False


def _extract_strategy_summary(raw: bytes) -> str:
    try:
        payload = strict_json(raw)
        content = payload["choices"][0]["message"]["content"]
        stripped = content.strip()
        fence = re.fullmatch(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```", stripped, re.S | re.I)
        if fence and "```" not in fence[1]:
            stripped = fence[1].strip()
        if stripped.startswith("{"):
            parsed = strict_json(stripped)
            s = parsed.get("strategy_summary")
            if isinstance(s, str) and s.strip():
                return s.strip()
    except Exception:
        pass
    return ""


def extract_user_control_spec(
    audit: dict[str, Any] | None,
    *,
    derived_design: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """从 ``spec_audit.json`` 的 ``field_sources``（及可选派生设计）提取用户控制策略与机构动作时序（G9）。"""
    spec: dict[str, Any] = {}
    if isinstance(audit, dict):
        field_sources = audit.get("field_sources")
        if isinstance(field_sources, list):
            for entry in field_sources:
                if not isinstance(entry, dict):
                    continue
                fname = str(entry.get("field_name") or "").strip()
                if fname not in USER_CONTROL_FIELD_NAMES:
                    continue
                item = {
                    "field_name": fname,
                    "row_ref": entry.get("row_ref"),
                    "source_category": entry.get("source_category"),
                    "lock_state": entry.get("lock_state"),
                    "purpose": entry.get("purpose"),
                    "basis_note": entry.get("basis_note"),
                    "unverified_impact": entry.get("unverified_impact"),
                }
                spec[fname] = {k: v for k, v in item.items() if v is not None and v != ""}
        eng_notes = audit.get("engineering_notes")
        if isinstance(eng_notes, dict):
            drive_ops = eng_notes.get("drive_and_operation")
            if isinstance(drive_ops, list) and drive_ops:
                spec["drive_and_operation"] = drive_ops

    if isinstance(derived_design, dict):
        field_list = derived_design.get("字段清单")
        if isinstance(field_list, list):
            for row in field_list:
                if not isinstance(row, dict):
                    continue
                fname = str(row.get("字段名") or row.get("字段") or "").strip()
                if fname not in USER_CONTROL_FIELD_NAMES:
                    continue
                target = dict(spec.get(fname) or {"field_name": fname})
                for src_k, dst_k in (
                    ("用户原值", "user_value"),
                    ("候选值", "candidate_value"),
                    ("来源类别", "source_category"),
                    ("依据与假设", "design_basis"),
                ):
                    val = row.get(src_k)
                    if val is not None and val != "" and dst_k not in target:
                        target[dst_k] = val
                spec[fname] = target

    return spec


def _compact_audit_for_prompt(audit: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(audit, dict):
        return {}
    return {
        "project": audit.get("project"),
        "backend_hint": audit.get("backend_hint"),
        "modeling_basis": audit.get("modeling_basis"),
        "mechanism_audit": audit.get("mechanism_audit"),
        "narrative": audit.get("narrative"),
        "mission_criteria": audit.get("mission_criteria"),
    }


def rewrite_control_sections(
    project_dir: Path | str,
    *,
    sysml_text: str,
    audit: dict[str, Any] | None,
    requirements: dict[str, Any],
    skeleton_mo: str,
    model_name: str = MULTIBODY_MODEL_NAME,
    structure_diff: dict[str, Any] | None = None,
    previous_control_vars: str | None = None,
    previous_control_equations: str | None = None,
    user_control_spec: dict[str, Any] | str | None = None,
    diagnostics_feedback: dict[str, Any] | list[Any] | str | None = None,
    llm_caller: Callable[[dict[str, Any], Path, float], tuple[int, bytes]] | None = None,
    use_primitives: bool = True,
) -> ControlRewriteResult:
    """Execute controlled LLM control-section rewrite + finite gate-repair loop.

    Strictly outputs ``control_vars`` & ``control_equations`` spliced into ``skeleton_mo``,
    enforces ``check_multibody_modelica(..., gate_version=CONTROL_GATE_VERSION)``, and
    writes complete raw evidence + summary under ``执行记录/控制重写/``.
    """
    pdir = Path(project_dir).resolve()
    sysml_sha = _sha256_text(sysml_text)
    skeleton_sha = _sha256_text(skeleton_mo)

    # 1. Inspect budget authorization BEFORE building prompts or touching credentials
    b_check = inspect_control_rewrite_budget(pdir, current_sysml_sha256=sysml_sha)
    if not b_check.get("authorized"):
        return ControlRewriteResult(
            status=str(b_check.get("status") or "budget_authorization_required"),
            usage=b_check.get("usage") or {},
            issues=[str(b_check.get("message") or "缺少有效预算授权。")],
            message=str(b_check.get("message") or "缺少有效预算授权。"),
        )

    budget = b_check["budget"]
    selected_model = str(budget["模型"])
    max_repairs = int(budget["最大纠错次数"])
    iface = control_interface_summary(requirements)

    sys_prompt = multibody_system_prompt(
        V14_CONTROL_ONLY_BASE_SYSTEM,
        include_primitives=use_primitives,
        gate_version=CONTROL_GATE_VERSION,
    )
    repair_sys_prompt = multibody_system_prompt(
        MULTIBODY_MODELICA_REPAIR_SYSTEM,
        include_primitives=use_primitives,
        gate_version=CONTROL_GATE_VERSION,
    )

    eff_user_control_spec = (
        user_control_spec
        if user_control_spec is not None
        else extract_user_control_spec(audit)
    )
    user_payload: dict[str, Any] = {
        "sysml_sha256": sysml_sha,
        "skeleton_sha256": skeleton_sha,
        "模型名": model_name,
        "model_sysml": sysml_text,
        "审计工程说明": _compact_audit_for_prompt(audit),
        "结构变更摘要": structure_diff or {},
        "允许控制接口": iface,
        "物理骨架": skeleton_mo,
    }
    if eff_user_control_spec:
        user_payload["用户控制策略与机构时序"] = eff_user_control_spec
    if diagnostics_feedback:
        user_payload["力学诊断与历轮调参反馈"] = diagnostics_feedback
    if previous_control_vars is not None or previous_control_equations is not None:
        user_payload["变更前控制区段参考"] = {
            "control_vars": previous_control_vars or "",
            "control_equations": previous_control_equations or "",
        }

    init_messages = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False, separators=(",", ":"))},
    ]

    attempts_log: list[dict[str, Any]] = []
    cur_vars = ""
    cur_eqs = ""
    strategy_summary = ""
    last_gate: dict[str, Any] = {}
    last_issues: list[str] = []
    assembled_mo: str | None = None
    repairs_used_this_run = 0
    attempts_this_run = 0

    def _evaluate_candidate(cvars: str, ceqs: str) -> tuple[str | None, dict[str, Any], list[str]]:
        try:
            spliced = splice_control_sections(skeleton_mo, cvars, ceqs)
        except ValueError as exc:
            return None, {"status": "FAIL", "gate_version": CONTROL_GATE_VERSION, "issues": [f"控制区段拼接失败：{exc}"]}, [f"控制区段拼接失败：{exc}"]
        uses_prim = "V13ControlPrimitives." in spliced
        gate = check_multibody_modelica(
            spliced,
            requirements,
            model_name=model_name,
            allow_primitives=(uses_prim and use_primitives),
            gate_version=CONTROL_GATE_VERSION,
        )
        if gate.get("status") == "PASS":
            return spliced, gate, []
        return spliced, gate, list(gate.get("issues") or ["Modelica 控制门禁未通过。"])

    def _run_one_call(action_name: str, messages: list[dict[str, str]], round_idx: int) -> tuple[bytes | None, Path | None, str | None]:
        nonlocal attempts_this_run
        cur_usage = get_control_rewrite_usage(pdir)
        p_bound = _estimate_prompt_tokens(messages)
        eff_max_out = _choose_effective_max_tokens(budget, cur_usage, p_bound)
        if eff_max_out < MIN_OUTPUT_TOKENS:
            return None, None, (
                f"剩余预算不足以支持最低安全输出（需 >= {MIN_OUTPUT_TOKENS} token，当前可分配 {eff_max_out}）。"
            )
        body = {
            **streaming_settings(selected_model, max_tokens=eff_max_out),
            "response_format": {"type": "json_object"},
            "messages": messages,
        }
        try:
            raw, slot, reused = _claim_and_execute(
                pdir,
                action=action_name,
                body=body,
                budget=budget,
                metadata={
                    "轮次": round_idx,
                    "sysml_sha256": sysml_sha,
                    "skeleton_sha256": skeleton_sha,
                    "模型名": model_name,
                },
                llm_caller=llm_caller,
            )
            attempts_this_run += 1
            attempts_log.append({
                "round": round_idx,
                "action": action_name,
                "slot": slot.name,
                "reused": reused,
                "raw_sha256": _sha256_bytes(raw),
            })
            return raw, slot, None
        except Exception as exc:
            return None, None, str(exc)

    # Attempt 0: Initial rewrite
    raw0, slot0, call_err = _run_one_call(ACTION_INITIAL_REWRITE, init_messages, 0)
    if call_err is not None or raw0 is None:
        final_usage = _serialize_usage(get_control_rewrite_usage(pdir))
        status_code = "budget_exhausted" if ("预算" in str(call_err) or "上限" in str(call_err) or "到期" in str(call_err)) else "control_rewrite_failed"
        return ControlRewriteResult(
            status=status_code,
            model=selected_model,
            attempts=attempts_this_run,
            repairs_used=repairs_used_this_run,
            max_repairs=max_repairs,
            attempts_log=attempts_log,
            usage=final_usage,
            issues=[str(call_err)],
            message=str(call_err),
        )

    try:
        cur_vars, cur_eqs = extract_control_reply(raw0)
        strategy_summary = _extract_strategy_summary(raw0)
        assembled_mo, last_gate, last_issues = _evaluate_candidate(cur_vars, cur_eqs)
        attempts_log[-1]["gate_status"] = last_gate.get("status", "FAIL")
        attempts_log[-1]["issues"] = list(last_issues)
    except ValueError as exc:
        last_issues = [f"控制重写回复解析失败：{exc}"]
        last_gate = {"status": "FAIL", "gate_version": CONTROL_GATE_VERSION, "issues": list(last_issues)}
        attempts_log[-1]["gate_status"] = "FAIL"
        attempts_log[-1]["issues"] = list(last_issues)

    # Finite repair loop (strictly capped by max_repairs and shared project budget!)
    while last_gate.get("status") != "PASS":
        cur_usage = get_control_rewrite_usage(pdir)
        if repairs_used_this_run >= max_repairs or cur_usage["repairs_used"] >= max_repairs:
            break
        if cur_usage["requests_used"] >= int(budget["最大请求次数"]):
            break

        repairs_used_this_run += 1
        repair_payload: dict[str, Any] = {
            "sysml_sha256": sysml_sha,
            "skeleton_sha256": skeleton_sha,
            "round": repairs_used_this_run,
            "模型名": model_name,
            "允许控制接口": iface,
            "物理骨架": skeleton_mo,
            "上次失败control_vars": cur_vars,
            "上次失败control_equations": cur_eqs,
            "上次失败原因": last_issues,
        }
        if eff_user_control_spec:
            repair_payload["用户控制策略与机构时序"] = eff_user_control_spec
        if diagnostics_feedback:
            repair_payload["力学诊断与历轮调参反馈"] = diagnostics_feedback
        repair_messages = [
            {"role": "system", "content": repair_sys_prompt},
            {"role": "user", "content": json.dumps(repair_payload, ensure_ascii=False, separators=(",", ":"))},
        ]
        raw_r, _slot_r, rep_err = _run_one_call(ACTION_CONTROL_REPAIR, repair_messages, repairs_used_this_run)
        if rep_err is not None or raw_r is None:
            last_issues.append(f"纠错 #{repairs_used_this_run} 中止：{rep_err}")
            break
        try:
            cur_vars, cur_eqs = extract_control_reply(raw_r)
            s_new = _extract_strategy_summary(raw_r)
            if s_new:
                strategy_summary = s_new
            assembled_mo, last_gate, last_issues = _evaluate_candidate(cur_vars, cur_eqs)
            attempts_log[-1]["gate_status"] = last_gate.get("status", "FAIL")
            attempts_log[-1]["issues"] = list(last_issues)
        except ValueError as exc:
            last_issues = [f"纠错 #{repairs_used_this_run} 回复解析失败：{exc}"]
            last_gate = {"status": "FAIL", "gate_version": CONTROL_GATE_VERSION, "issues": list(last_issues)}
            attempts_log[-1]["gate_status"] = "FAIL"
            attempts_log[-1]["issues"] = list(last_issues)

    final_usage = _serialize_usage(get_control_rewrite_usage(pdir))
    passed = last_gate.get("status") == "PASS" and assembled_mo is not None

    # Persist immutable evidence summary
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    ev_path = pdir / RECORDS_REL_DIR / f"重写汇总-{run_id}.json"
    ev_doc = {
        "schema": "v14_control_rewrite_summary_v1",
        "status": "PASS" if passed else "FAIL",
        "budget_id": budget["编号"],
        "model": selected_model,
        "model_name": model_name,
        "sysml_sha256": sysml_sha,
        "skeleton_sha256": skeleton_sha,
        "assembled_mo_sha256": _sha256_text(assembled_mo) if (passed and assembled_mo) else None,
        "attempts": attempts_this_run,
        "repairs_used": repairs_used_this_run,
        "max_repairs": max_repairs,
        "strategy_summary": strategy_summary,
        "has_user_control_spec": bool(eff_user_control_spec),
        "has_diagnostics_feedback": bool(diagnostics_feedback),
        "control_gate": last_gate,
        "attempts_log": attempts_log,
        "usage": final_usage,
        "created_utc": datetime.now(timezone.utc).isoformat(),
    }
    _atomic_write_bytes(ev_path, _json_bytes(ev_doc))

    if passed and assembled_mo is not None:
        return ControlRewriteResult(
            status="ok",
            control_vars=cur_vars,
            control_equations=cur_eqs,
            assembled_mo=assembled_mo,
            strategy_summary=strategy_summary,
            model=selected_model,
            attempts=attempts_this_run,
            repairs_used=repairs_used_this_run,
            max_repairs=max_repairs,
            control_gate=last_gate,
            attempts_log=attempts_log,
            usage=final_usage,
            evidence_path=str(ev_path),
            message=f"控制区段 LLM 重写并通过多体门禁（共 {attempts_this_run} 次请求，纠错 {repairs_used_this_run}/{max_repairs} 次）。",
        )

    exhausted = (
        repairs_used_this_run >= max_repairs
        or int(final_usage.get("requests_used", 0)) >= int(budget["最大请求次数"])
    )
    return ControlRewriteResult(
        status="control_rewrite_failed",
        model=selected_model,
        attempts=attempts_this_run,
        repairs_used=repairs_used_this_run,
        max_repairs=max_repairs,
        control_gate=last_gate,
        attempts_log=attempts_log,
        usage=final_usage,
        evidence_path=str(ev_path),
        issues=last_issues or ["控制区段重写未通过多体控制门禁。"],
        message=(
            f"控制区段重写未通过多体门禁，已达纠错/预算上限（纠错 {repairs_used_this_run}/{max_repairs}）并立即停止。"
            if exhausted
            else (last_issues[0] if last_issues else "控制区段重写失败。")
        ),
    )


__all__ = [
    "ACTION_CONTROL_REPAIR",
    "ACTION_INITIAL_REWRITE",
    "BUDGET_REL_PATH",
    "ControlRewriteResult",
    "LEGACY_BUDGET_REL_PATH",
    "RECORDS_REL_DIR",
    "USER_CONTROL_FIELD_NAMES",
    "V14_CONTROL_ONLY_BASE_SYSTEM",
    "extract_user_control_spec",
    "get_control_rewrite_usage",
    "inspect_control_rewrite_budget",
    "rewrite_control_sections",
    "write_control_rewrite_budget",
]
