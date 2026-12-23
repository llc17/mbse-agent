"""V14 G8 + G13 Unified Shared Budget, 3-Directory Merged Accounting & Unresolved Slot Governance.

Strict invariants:
1. Primary budget file is ``执行授权/共享预算.json`` with V14 defaults:
   - ``费用USD``: ``"2.00"``
   - ``请求次数``: ``40``
   - ``每动作纠错次数``: ``3``
   - Execution window: ``72`` hours (``4320`` minutes)
   Legacy ``执行授权/控制重写预算.json`` is accepted ONLY as a read-only fallback.
2. Usage is merged across ALL three API execution record directories so cross-directory
   spending can never exceed the shared ceiling:
   - ``执行记录/首次整车设计``
   - ``执行记录/后续-XX``
   - ``执行记录/控制重写/请求-XX``
3. Any unresolved slot (missing ``响应/HTTP.json`` or ``响应/原始回复.json``) in ANY of
   the three directories blocks subsequent outbound API calls across the project:
   - Slots proven unsent via ``design_http.is_confirmed_unsent_failure`` (``传输错误.json``
     has ``"已外发请求": false`` and no ``响应/`` dir) are automatically released and logged.
   - All remaining unresolved slots surface exact directory paths and explicit manual check steps.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import shutil
import sqlite3
from typing import Any

from .design_http import (
    ACTION as FIRST_DESIGN_ACTION,
    HISTORICAL_BUDGET_ID,
    PRE_CONNECT_EXIT_CODE,
    is_confirmed_unsent_failure,
    read_transport_error,
)
from .design_runtime import strict_json
from .model_settings import MIN_OUTPUT_TOKENS, MODEL, MODEL_VERSION, SUPPORTED_MODELS

SHARED_BUDGET_REL_PATH = Path("执行授权") / "共享预算.json"
LEGACY_CONTROL_BUDGET_REL_PATH = Path("执行授权") / "控制重写预算.json"
CONTROL_RECORDS_REL_DIR = Path("执行记录") / "控制重写"
CONTROL_LEDGER_FILENAME = "请求领取.sqlite"

DEFAULT_V14_FEE_USD = "2.00"
DEFAULT_V14_REQUESTS = 40
DEFAULT_V14_REPAIRS_PER_ACTION = 3
DEFAULT_V14_HOURS = 72.0
DEFAULT_V14_DURATION_MINUTES = 72 * 60

SOURCE_REPAIR_ACTIONS = frozenset({"SysML源码纠错", "Modelica源码纠错"})
CONTROL_LOOP_ACTION = "Modelica控制闭环纠错"


def _sha256_bytes(data: bytes) -> str:
    return sha256(data).hexdigest()


def _followup_order(name: str) -> int:
    m = re.fullmatch(r"后续-(\d{2})", name or "")
    return int(m.group(1)) if m else -1


def _control_slot_order(name: str) -> int:
    m = re.fullmatch(r"请求-(\d{2,})", name or "")
    return int(m.group(1)) if m else -1


def resolve_budget_file(project_dir: Path | str) -> tuple[Path | None, str]:
    """Return ``(budget_path, source_kind)``: ``shared`` primary, ``legacy_control_fallback`` read-only."""
    pdir = Path(project_dir)
    shared_path = pdir / SHARED_BUDGET_REL_PATH
    if shared_path.is_file():
        return shared_path, "shared"
    legacy_path = pdir / LEGACY_CONTROL_BUDGET_REL_PATH
    if legacy_path.is_file():
        return legacy_path, "legacy_control_fallback"
    return None, "missing"


def _pick_first_not_none(data: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for k in keys:
        if k in data and data[k] is not None:
            return data[k]
    return default


def normalize_budget(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize either ``共享预算.json`` or read-only legacy ``控制重写预算.json`` into unified keys."""
    if not isinstance(raw, dict):
        raise ValueError("预算授权文件须为 JSON 对象。")

    out = dict(raw)
    model_name = out.get("模型")
    info = SUPPORTED_MODELS.get(model_name) if isinstance(model_name, str) else None

    approval = _pick_first_not_none(out, "批准原文", "用户批准记录", "依据说明")
    if approval is not None:
        out["批准原文"] = approval
        out["用户批准记录"] = approval

    req_cap = _pick_first_not_none(out, "请求次数", "最大请求次数")
    if req_cap is not None:
        out["请求次数"] = int(req_cap)
        out["最大请求次数"] = int(req_cap)

    rep_candidates = [
        out.get(k)
        for k in ("每动作纠错次数", "最大纠错次数", "纠错请求次数", "纠错轮数")
        if out.get(k) is not None
    ]
    if rep_candidates:
        if out.get("每动作纠错次数") is not None:
            rep_cap = int(out["每动作纠错次数"])
        elif out.get("最大纠错次数") is not None:
            rep_cap = int(out["最大纠错次数"])
        else:
            rep_cap = min(int(v) for v in rep_candidates)
        out["每动作纠错次数"] = rep_cap
        out["最大纠错次数"] = rep_cap
        out["纠错请求次数"] = rep_cap
        out["纠错轮数"] = rep_cap

    single_in = _pick_first_not_none(out, "单次输入", "单次输入token上限")
    total_in = _pick_first_not_none(out, "输入token", "累计输入token上限")
    if single_in is not None:
        out["单次输入"] = int(single_in)
        out["单次输入token上限"] = int(single_in)
    if total_in is not None:
        out["输入token"] = int(total_in)
        out["累计输入token上限"] = int(total_in)
    elif single_in is not None and req_cap is not None:
        out["输入token"] = int(single_in) * int(req_cap)
        out["累计输入token上限"] = int(single_in) * int(req_cap)

    single_out = _pick_first_not_none(out, "单次输出", "单次输出token上限")
    total_out = _pick_first_not_none(out, "输出token", "累计输出token上限")
    if single_out is not None:
        out["单次输出"] = int(single_out)
        out["单次输出token上限"] = int(single_out)
    if total_out is not None:
        out["输出token"] = int(total_out)
        out["累计输出token上限"] = int(total_out)
    elif single_out is not None and req_cap is not None:
        out["输出token"] = int(single_out) * int(req_cap)
        out["累计输出token上限"] = int(single_out) * int(req_cap)

    fee = _pick_first_not_none(out, "费用USD", "费用上限USD")
    if fee is not None:
        out["费用USD"] = str(fee)
        out["费用上限USD"] = str(fee)

    timeout = _pick_first_not_none(out, "请求超时秒", "单次超时秒")
    if timeout is not None:
        out["请求超时秒"] = float(timeout)
        out["单次超时秒"] = float(timeout)

    if info is not None:
        out.setdefault("输入单价USD每百万", str(info["peak_input_usd_per_m"]))
        out.setdefault("输出单价USD每百万", str(info["peak_output_usd_per_m"]))

    return out


def _delete_control_claim_row(project_dir: Path, slot_name: str) -> None:
    db_path = project_dir / CONTROL_RECORDS_REL_DIR / CONTROL_LEDGER_FILENAME
    if not db_path.is_file():
        return
    try:
        conn = sqlite3.connect(db_path, timeout=15)
        try:
            conn.execute("DELETE FROM claims WHERE slot_name = ?", (slot_name,))
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error:
        pass


def _release_confirmed_unsent_slot(project_dir: Path, category: str, slot: Path) -> bool:
    """Safely remove a slot proven never to have sent a remote request."""
    try:
        shutil.rmtree(slot)
    except OSError:
        return False
    if category == "control_rewrite":
        _delete_control_claim_row(project_dir, slot.name)
    elif category == "first_design":
        shared_path = project_dir / SHARED_BUDGET_REL_PATH
        first_auth = project_dir / "执行授权" / "首次设计.json"
        if shared_path.is_file() and first_auth.is_file():
            try:
                first_auth.unlink()
            except OSError:
                pass
    return True


def _iter_all_record_slots(project_dir: Path) -> list[tuple[str, Path, str]]:
    """Enumerate all API slots across the 3 execution directories in deterministic order."""
    exec_root = project_dir / "执行记录"
    items: list[tuple[str, Path, str]] = []
    if not exec_root.is_dir():
        return items

    first_slot = exec_root / FIRST_DESIGN_ACTION
    if first_slot.is_dir():
        items.append(("first_design", first_slot, f"执行记录/{first_slot.name}"))

    followups = sorted(
        (p for p in exec_root.glob("后续-[0-9][0-9]") if p.is_dir()),
        key=lambda p: _followup_order(p.name),
    )
    for slot in followups:
        items.append(("followup", slot, f"执行记录/{slot.name}"))

    ctrl_root = project_dir / CONTROL_RECORDS_REL_DIR
    if ctrl_root.is_dir():
        ctrl_slots = sorted(
            (p for p in ctrl_root.glob("请求-*") if p.is_dir()),
            key=lambda p: _control_slot_order(p.name),
        )
        for slot in ctrl_slots:
            items.append(("control_rewrite", slot, f"执行记录/控制重写/{slot.name}"))

    return items


def _manual_steps_for_unresolved(slot: Path, started_utc: str | None) -> str:
    started_label = started_utc or "未知时间"
    return (
        f"1) 对照启动时间（{started_label}）登录 DeepSeek 控制台账单/调用日志，核实该次请求是否已实际计费；"
        f"2) 查看未明槽位目录 {slot} 中的 启动.json / 传输错误.json / 流式原文.sse；"
        "3) 若确认未扣费且未形成有效回复，可将本槽位目录备份后移出以解除出站锁定；"
        "若确认已扣费，请保留原记录留证并新建项目继续。"
    )


def collect_merged_usage(
    project_dir: Path | str,
    *,
    auto_release_unsent: bool = True,
) -> dict[str, Any]:
    """Merge API usage across all 3 record directories & enforce G13 unresolved-slot governance."""
    pdir = Path(project_dir)
    by_dir: dict[str, dict[str, Any]] = {
        "first_design": {"requests": 0, "repairs": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": Decimal("0")},
        "followup": {"requests": 0, "repairs": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": Decimal("0")},
        "control_rewrite": {"requests": 0, "repairs": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": Decimal("0")},
    }
    repairs_by_action: dict[str, int] = {}
    unresolved_slots: list[dict[str, Any]] = []
    released_unsent_slots: list[dict[str, Any]] = []

    requests_used = 0
    input_tokens = 0
    output_tokens = 0
    estimated_cost = Decimal("0")
    design_repairs = 0
    control_rewrite_repairs = 0
    source_repairs = 0
    control_loop_repairs = 0
    other_repairs = 0

    for category, slot, rel_path in _iter_all_record_slots(pdir):
        launch_path = slot / "启动.json"
        http_path = slot / "响应" / "HTTP.json"
        raw_path = slot / "响应" / "原始回复.json"
        has_receipt = http_path.is_file() and raw_path.is_file()

        meta: dict[str, Any] = {}
        meta_valid = False
        if launch_path.is_file():
            try:
                loaded = strict_json(launch_path.read_bytes())
                if isinstance(loaded, dict):
                    meta = loaded
                    meta_valid = True
            except (OSError, ValueError):
                meta = {}
                meta_valid = False

        auth = meta.get("执行授权") if isinstance(meta.get("执行授权"), dict) else {}
        action_name = str(
            meta.get("动作")
            or auth.get("动作")
            or (FIRST_DESIGN_ACTION if category == "first_design" else "未知动作")
        )

        if not has_receipt:
            unsent, err_info = is_confirmed_unsent_failure(slot, PRE_CONNECT_EXIT_CODE)
            if unsent and auto_release_unsent:
                if _release_confirmed_unsent_slot(pdir, category, slot):
                    released_unsent_slots.append({
                        "category": category,
                        "name": slot.name,
                        "rel_path": rel_path,
                        "slot": str(slot),
                        "action": action_name,
                        "error_summary": (err_info or {}).get("错误摘要"),
                        "released": True,
                        "reason": "已通过传输错误回执确认未向远端发出请求（已外发请求=false），已自动释放槽位与预算预留。",
                    })
                    continue

            if err_info is None:
                err_info = read_transport_error(slot)
            err_summary = None
            if isinstance(err_info, dict) and isinstance(err_info.get("错误摘要"), str):
                err_summary = err_info["错误摘要"].strip() or None
            if not meta_valid and err_summary is None:
                err_summary = "缺少有效 启动.json 且无完整 HTTP 回执"
            unresolved_slots.append({
                "category": category,
                "name": slot.name,
                "rel_path": rel_path,
                "slot": str(slot),
                "action": action_name,
                "started_utc": meta.get("启动UTC"),
                "reserved_usd": meta.get("费用保守预留USD"),
                "error_summary": err_summary,
                "manual_steps": _manual_steps_for_unresolved(slot, meta.get("启动UTC")),
            })
            if not meta_valid:
                continue

        in_tok = int(auth.get("输入上限", 0) or 0)
        out_tok = int(auth.get("输出上限", 0) or 0)
        if has_receipt:
            http = strict_json(http_path.read_bytes())
            raw = raw_path.read_bytes()
            if (http.get("请求SHA256"), http.get("原始回复SHA256")) != (
                meta.get("请求SHA256"),
                _sha256_bytes(raw),
            ):
                raise ValueError(f"回执摘要与请求或原始回复不符：{rel_path}")
            if type(http.get("HTTP状态")) is not int or not (100 <= http["HTTP状态"] <= 599):
                raise ValueError(f"已有请求的 HTTP 状态未明：{rel_path}")
            envelope = strict_json(raw)
            measured = envelope.get("usage") if isinstance(envelope, dict) else None
            if isinstance(measured, dict) and all(
                type(measured.get(k)) is int and measured[k] >= 0
                for k in ("prompt_tokens", "completion_tokens")
            ):
                in_tok = measured["prompt_tokens"]
                out_tok = measured["completion_tokens"]

        in_rate = Decimal(str(auth.get("输入单价USD每百万", SUPPORTED_MODELS[MODEL]["peak_input_usd_per_m"])))
        out_rate = Decimal(str(auth.get("输出单价USD每百万", SUPPORTED_MODELS[MODEL]["peak_output_usd_per_m"])))
        slot_fee = (Decimal(in_tok) * in_rate + Decimal(out_tok) * out_rate) / Decimal(1_000_000)
        if not has_receipt and "费用保守预留USD" in meta:
            try:
                res_fee = Decimal(str(meta["费用保守预留USD"]))
                if res_fee.is_finite() and res_fee >= 0:
                    slot_fee = min(slot_fee, res_fee)
            except InvalidOperation:
                pass

        is_repair = "纠错" in action_name
        requests_used += 1
        input_tokens += in_tok
        output_tokens += out_tok
        estimated_cost += slot_fee

        bucket = by_dir[category]
        bucket["requests"] += 1
        bucket["input_tokens"] += in_tok
        bucket["output_tokens"] += out_tok
        bucket["cost_usd"] += slot_fee
        if is_repair:
            bucket["repairs"] += 1
            repairs_by_action[action_name] = repairs_by_action.get(action_name, 0) + 1
            if category == "control_rewrite":
                control_rewrite_repairs += 1
            elif action_name == "整车设计纠错":
                design_repairs += 1
            elif action_name in SOURCE_REPAIR_ACTIONS:
                source_repairs += 1
            elif action_name == CONTROL_LOOP_ACTION:
                control_loop_repairs += 1
            else:
                other_repairs += 1

    total_repairs = (
        design_repairs
        + control_rewrite_repairs
        + source_repairs
        + control_loop_repairs
        + other_repairs
    )
    return {
        "requests_used": requests_used,
        "repairs_used": control_rewrite_repairs,
        "design_repairs_used": design_repairs,
        "control_rewrite_repairs_used": control_rewrite_repairs,
        "source_repairs_used": source_repairs,
        "control_loop_repairs_used": control_loop_repairs,
        "other_repairs_used": other_repairs,
        "total_repairs_used": total_repairs,
        "repairs_by_action": repairs_by_action,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "estimated_cost_usd": estimated_cost,
        "by_directory": by_dir,
        "unresolved_slots": unresolved_slots,
        "unresolved_slot_names": [item["rel_path"] for item in unresolved_slots],
        "released_unsent_slots": released_unsent_slots,
    }


def serialize_merged_usage(usage: dict[str, Any]) -> dict[str, Any]:
    """Convert Decimal fields in ``collect_merged_usage`` output to JSON-safe strings."""
    out = dict(usage)
    if isinstance(out.get("estimated_cost_usd"), Decimal):
        out["estimated_cost_usd"] = str(out["estimated_cost_usd"])
    if isinstance(out.get("by_directory"), dict):
        ser_dirs: dict[str, dict[str, Any]] = {}
        for k, v in out["by_directory"].items():
            dv = dict(v)
            if isinstance(dv.get("cost_usd"), Decimal):
                dv["cost_usd"] = str(dv["cost_usd"])
            ser_dirs[k] = dv
        out["by_directory"] = ser_dirs
    return out


def format_unresolved_slots_block(unresolved_slots: list[dict[str, Any]]) -> str:
    """Format actionable Chinese diagnostic block for unresolved API slots (G13)."""
    if not unresolved_slots:
        return ""
    lines = [
        f"未明回执锁定：检测到 {len(unresolved_slots)} 条未取得完整 HTTP 回执的 API 启动记录，已阻断后续出站调用以防重复计费："
    ]
    for item in unresolved_slots:
        parts = [f"动作={item.get('action', '未知')}"]
        if item.get("started_utc"):
            parts.append(f"启动={item['started_utc']}")
        if item.get("reserved_usd") is not None:
            parts.append(f"预留=US${item['reserved_usd']}")
        if item.get("error_summary"):
            parts.append(f"错误={item['error_summary']}")
        lines.append(f"  - {item.get('rel_path') or item.get('slot')}（{' | '.join(parts)}）")
        if item.get("manual_steps"):
            lines.append(f"    人工核对步骤：{item['manual_steps']}")
    return "\n".join(lines)


def inspect_shared_budget(
    project_dir: Path | str,
    *,
    current_sysml_sha256: str | None = None,
    auto_release_unsent: bool = True,
) -> dict[str, Any]:
    """Inspect unique ``执行授权/共享预算.json`` (with read-only legacy fallback) and 3-dir merged usage."""
    pdir = Path(project_dir).resolve()
    budget_path, budget_source = resolve_budget_file(pdir)
    merged = collect_merged_usage(pdir, auto_release_unsent=auto_release_unsent)
    ser_usage = serialize_merged_usage(merged)

    if budget_path is None:
        return {
            "status": "budget_authorization_required",
            "authorized": False,
            "budget_source": "missing",
            "budget_path": str(pdir / SHARED_BUDGET_REL_PATH),
            "usage": ser_usage,
            "unresolved_slots": merged["unresolved_slots"],
            "released_unsent_slots": merged["released_unsent_slots"],
            "message": (
                f"未找到共享预算授权文件（{SHARED_BUDGET_REL_PATH}）。"
                "请先运行 `v14 authorize` 批准本项目预算（默认 US$2.00 / 40 次请求 / 每动作纠错 3 次 / 72 小时）。"
            ),
        }

    try:
        raw_budget = strict_json(budget_path.read_bytes())
        budget = normalize_budget(raw_budget)
    except (OSError, ValueError, TypeError) as exc:
        return {
            "status": "budget_authorization_required",
            "authorized": False,
            "budget_source": budget_source,
            "budget_path": str(budget_path),
            "usage": ser_usage,
            "unresolved_slots": merged["unresolved_slots"],
            "released_unsent_slots": merged["released_unsent_slots"],
            "message": f"预算授权文件解析失败：{exc}",
        }

    if budget.get("状态") != "已批准":
        return {
            "status": "budget_authorization_required",
            "authorized": False,
            "budget_source": budget_source,
            "budget_path": str(budget_path),
            "usage": ser_usage,
            "unresolved_slots": merged["unresolved_slots"],
            "released_unsent_slots": merged["released_unsent_slots"],
            "message": f"预算状态为 {budget.get('状态')!r}（须为 '已批准'）。",
        }
    if not budget.get("编号") or budget.get("编号") == HISTORICAL_BUDGET_ID:
        return {
            "status": "budget_binding_mismatch",
            "authorized": False,
            "budget_source": budget_source,
            "budget_path": str(budget_path),
            "usage": ser_usage,
            "unresolved_slots": merged["unresolved_slots"],
            "released_unsent_slots": merged["released_unsent_slots"],
            "message": "预算编号缺失或复用历史禁用编号，须为本项目重新授权。",
        }
    if not budget.get("用户批准记录"):
        return {
            "status": "budget_authorization_required",
            "authorized": False,
            "budget_source": budget_source,
            "budget_path": str(budget_path),
            "usage": ser_usage,
            "unresolved_slots": merged["unresolved_slots"],
            "released_unsent_slots": merged["released_unsent_slots"],
            "message": "预算文件缺少用户批准记录依据。",
        }
    if budget.get("项目") != pdir.name:
        return {
            "status": "budget_binding_mismatch",
            "authorized": False,
            "budget_source": budget_source,
            "budget_path": str(budget_path),
            "usage": ser_usage,
            "unresolved_slots": merged["unresolved_slots"],
            "released_unsent_slots": merged["released_unsent_slots"],
            "message": f"预算项目名 {budget.get('项目')!r} 与当前项目目录 {pdir.name!r} 不符。",
        }
    model_name = budget.get("模型")
    if model_name not in SUPPORTED_MODELS:
        return {
            "status": "budget_binding_mismatch",
            "authorized": False,
            "budget_source": budget_source,
            "budget_path": str(budget_path),
            "usage": ser_usage,
            "unresolved_slots": merged["unresolved_slots"],
            "released_unsent_slots": merged["released_unsent_slots"],
            "message": f"预算模型 {model_name!r} 不受支持（仅支持 {MODEL} / {MODEL_VERSION}）。",
        }
    bound_sha = budget.get("绑定SysML_SHA256")
    if bound_sha and current_sysml_sha256 and str(bound_sha) != str(current_sysml_sha256):
        return {
            "status": "budget_binding_mismatch",
            "authorized": False,
            "budget_source": budget_source,
            "budget_path": str(budget_path),
            "usage": ser_usage,
            "unresolved_slots": merged["unresolved_slots"],
            "released_unsent_slots": merged["released_unsent_slots"],
            "message": (
                f"预算绑定的 model.sysml 摘要（{str(bound_sha)[:12]}）与当前模型（{str(current_sysml_sha256)[:12]}）不符，"
                "拒绝复用失配回执。"
            ),
        }

    try:
        start = datetime.fromisoformat(str(budget["开始UTC"]))
        stop = datetime.fromisoformat(str(budget["截止UTC"]))
        if start.tzinfo is None or stop.tzinfo is None or start >= stop:
            raise ValueError("执行窗口须包含合法时区且开始时间早于截止时间。")
        max_req = int(budget["最大请求次数"])
        max_rep = int(budget["每动作纠错次数"])
        max_in_req = int(budget["单次输入token上限"])
        max_in_tot = int(budget["累计输入token上限"])
        max_out_req = int(budget["单次输出token上限"])
        max_out_tot = int(budget["累计输出token上限"])
        max_cost = Decimal(str(budget["费用上限USD"]))
        in_rate = Decimal(str(budget.get("输入单价USD每百万", SUPPORTED_MODELS[model_name]["peak_input_usd_per_m"])))
        out_rate = Decimal(str(budget.get("输出单价USD每百万", SUPPORTED_MODELS[model_name]["peak_output_usd_per_m"])))
        timeout_s = float(budget["单次超时秒"])
        if (
            max_req < 1
            or max_rep < 0
            or max_in_req <= 0
            or max_in_tot <= 0
            or max_out_req < MIN_OUTPUT_TOKENS
            or max_out_tot < MIN_OUTPUT_TOKENS
            or not max_cost.is_finite()
            or max_cost <= 0
            or not in_rate.is_finite()
            or in_rate <= 0
            or not out_rate.is_finite()
            or out_rate <= 0
            or not math.isfinite(timeout_s)
            or timeout_s <= 0
        ):
            raise ValueError("预算数值上限不合法。")
    except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
        return {
            "status": "budget_binding_mismatch",
            "authorized": False,
            "budget_source": budget_source,
            "budget_path": str(budget_path),
            "usage": ser_usage,
            "unresolved_slots": merged["unresolved_slots"],
            "released_unsent_slots": merged["released_unsent_slots"],
            "message": f"预算授权字段缺失或非法：{exc}",
        }

    now = datetime.now(timezone.utc)
    if not (start <= now < stop):
        return {
            "status": "budget_exhausted",
            "authorized": False,
            "budget_source": budget_source,
            "budget_path": str(budget_path),
            "budget_id": budget["编号"],
            "model": model_name,
            "stop_utc": stop.isoformat(),
            "usage": ser_usage,
            "unresolved_slots": merged["unresolved_slots"],
            "released_unsent_slots": merged["released_unsent_slots"],
            "message": f"预算授权不在有效时间窗口内（窗口 {start.isoformat()} ~ {stop.isoformat()}）。",
        }

    remaining_requests = max(0, max_req - merged["requests_used"])
    remaining_repairs = max(0, max_rep - merged["control_rewrite_repairs_used"])
    remaining_design_repairs = max(0, max_rep - merged["design_repairs_used"])
    remaining_cost = max_cost - merged["estimated_cost_usd"]

    if merged["unresolved_slots"]:
        slot_names = "、".join(merged["unresolved_slot_names"])
        return {
            "status": "unresolved_slots_blocked",
            "authorized": False,
            "budget_source": budget_source,
            "budget_path": str(budget_path),
            "budget_id": budget["编号"],
            "model": model_name,
            "max_requests": max_req,
            "max_repairs": max_rep,
            "max_repairs_per_action": max_rep,
            "max_cost_usd": str(max_cost),
            "remaining_requests": remaining_requests,
            "remaining_repairs": remaining_repairs,
            "remaining_design_repairs": remaining_design_repairs,
            "remaining_cost_usd": str(max(Decimal("0"), remaining_cost)),
            "stop_utc": stop.isoformat(),
            "usage": ser_usage,
            "unresolved_slots": merged["unresolved_slots"],
            "released_unsent_slots": merged["released_unsent_slots"],
            "message": (
                f"存在回执未明的 API 请求槽位（{slot_names}），已阻断后续出站调用；"
                "请先按人工核对步骤核查账单与未明目录。"
            ),
        }

    if remaining_requests <= 0 or remaining_cost <= 0:
        return {
            "status": "budget_exhausted",
            "authorized": False,
            "budget_source": budget_source,
            "budget_path": str(budget_path),
            "budget_id": budget["编号"],
            "model": model_name,
            "max_requests": max_req,
            "max_repairs": max_rep,
            "max_repairs_per_action": max_rep,
            "max_cost_usd": str(max_cost),
            "remaining_requests": remaining_requests,
            "remaining_repairs": remaining_repairs,
            "remaining_design_repairs": remaining_design_repairs,
            "remaining_cost_usd": str(max(Decimal("0"), remaining_cost)),
            "stop_utc": stop.isoformat(),
            "usage": ser_usage,
            "unresolved_slots": merged["unresolved_slots"],
            "released_unsent_slots": merged["released_unsent_slots"],
            "message": (
                f"共享预算已耗尽（跨三目录累计请求 {merged['requests_used']}/{max_req}，"
                f"估算费用上界 US${merged['estimated_cost_usd']:.4f} / US${max_cost}）。"
            ),
        }

    return {
        "status": "ok",
        "authorized": True,
        "budget_source": budget_source,
        "budget_path": str(budget_path),
        "budget": budget,
        "budget_id": budget["编号"],
        "model": model_name,
        "max_requests": max_req,
        "max_repairs": max_rep,
        "max_repairs_per_action": max_rep,
        "max_cost_usd": str(max_cost),
        "remaining_requests": remaining_requests,
        "remaining_repairs": remaining_repairs,
        "remaining_design_repairs": remaining_design_repairs,
        "remaining_cost_usd": str(remaining_cost),
        "timeout_s": timeout_s,
        "start_utc": start.isoformat(),
        "stop_utc": stop.isoformat(),
        "usage": ser_usage,
        "unresolved_slots": [],
        "released_unsent_slots": merged["released_unsent_slots"],
    }


__all__ = [
    "CONTROL_LEDGER_FILENAME",
    "CONTROL_LOOP_ACTION",
    "CONTROL_RECORDS_REL_DIR",
    "DEFAULT_V14_DURATION_MINUTES",
    "DEFAULT_V14_FEE_USD",
    "DEFAULT_V14_HOURS",
    "DEFAULT_V14_REPAIRS_PER_ACTION",
    "DEFAULT_V14_REQUESTS",
    "LEGACY_CONTROL_BUDGET_REL_PATH",
    "SHARED_BUDGET_REL_PATH",
    "SOURCE_REPAIR_ACTIONS",
    "collect_merged_usage",
    "format_unresolved_slots_block",
    "inspect_shared_budget",
    "normalize_budget",
    "resolve_budget_file",
    "serialize_merged_usage",
]
