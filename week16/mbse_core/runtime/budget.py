"""Domain-agnostic shared API budget ledger & atomic slot governance.

Design invariants:
- Pure standard-library implementation; ZERO imports from ``v14_*`` or any domain pack,
  ZERO hardcoded Chinese record paths, ZERO hardcoded single model names, ZERO network calls.
- Exact ``Decimal`` accounting merged across arbitrary configured record directories.
- Atomic slot claiming (``O_CREAT | O_EXCL`` cross-process lock + atomic ``mkdir``) to prevent
  concurrent overspend.
- Strict SysML SHA-256 binding verification (rejects mismatched receipts/policies).
- Hard blocking on unresolved slots (missing HTTP receipt) with automatic release ONLY when
  ``transport_error.json`` proves ``outbound_sent == False`` and no receipt exists.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
import math
import os
from pathlib import Path
import shutil
from tempfile import NamedTemporaryFile
import time
from typing import Any, Iterator, Literal, Sequence

from .project_store import assert_writable_project_dir

BudgetStatus = Literal[
    "ok",
    "budget_authorization_required",
    "budget_binding_mismatch",
    "budget_exhausted",
    "unresolved_slots_blocked",
]

SlotStatus = Literal["claimed", "finalized", "confirmed_unsent", "unresolved", "settled_conservative"]

DEFAULT_BUDGET_FILENAME = "budget_policy.json"
DEFAULT_MAX_INPUT_TOKENS_PER_REQ = 1_000_000
DEFAULT_MAX_OUTPUT_TOKENS_PER_REQ = 393216
DEFAULT_RECORD_DIRS: tuple[str, ...] = (
    "budget_records/design",
    "budget_records/followup",
    "budget_records/repair",
)
SLOT_META_FILENAME = "slot.json"
SLOT_RECEIPT_FILENAME = "receipt.json"
SLOT_TRANSPORT_ERROR_FILENAME = "transport_error.json"
_BUDGET_LOCK_FILENAME = ".budget_claim.lock"
_APPROVED_STATUSES = frozenset({"approved", "已批准"})


class BudgetError(RuntimeError):
    """Base error for shared budget governance."""


class BudgetBlockedError(BudgetError):
    """Raised when ``claim_slot`` is blocked by policy, binding, exhaustion, or unresolved slots."""

    def __init__(
        self,
        status: BudgetStatus,
        message: str,
        *,
        inspect_result: BudgetInspectResult | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.inspect_result = inspect_result


def _serialize_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _serialize_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_serialize_value(v) for v in value]
    return value


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(_serialize_value(payload), ensure_ascii=False, indent=2) + "\n"
    with NamedTemporaryFile(
        "w",
        encoding="utf-8",
        newline="\n",
        dir=path.parent,
        delete=False,
        suffix=".tmp",
    ) as tmp:
        tmp.write(text)
        tmp_path = Path(tmp.name)
    try:
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _parse_decimal(raw: Any, field_name: str) -> Decimal:
    try:
        val = Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"字段 {field_name!r} 不是合法十进制数值：{raw!r}") from exc
    if not val.is_finite():
        raise ValueError(f"字段 {field_name!r} 必须为有限十进制数值：{raw!r}")
    return val


def compute_cost_usd(
    input_tokens: int,
    output_tokens: int,
    input_usd_per_m: Decimal,
    output_usd_per_m: Decimal,
) -> Decimal:
    """Compute exact USD cost with ``Decimal`` arithmetic."""
    if input_tokens < 0 or output_tokens < 0:
        raise ValueError("Token 计数不得为负数。")
    return (
        Decimal(int(input_tokens)) * input_usd_per_m
        + Decimal(int(output_tokens)) * output_usd_per_m
    ) / Decimal(1_000_000)


@dataclass(frozen=True)
class BudgetPolicy:
    """Domain-agnostic API budget authorization policy."""

    budget_id: str
    project_name: str
    model: str
    start_utc: str
    stop_utc: str
    approval_note: str
    # Calibrated conservative fallback pricing (USD / 1M tokens, DeepSeek-V4.1-Flash-1214 peak cache-miss
    # rates verified in v14_core/model_settings.py on 2026-12-16) to avoid silent underestimation.
    max_requests: int = 40
    max_repairs_per_action: int = 3
    max_cost_usd: Decimal = Decimal("2.00")
    input_usd_per_m: Decimal = Decimal("0.30")
    output_usd_per_m: Decimal = Decimal("1.20")
    max_input_tokens_per_req: int = DEFAULT_MAX_INPUT_TOKENS_PER_REQ
    max_output_tokens_per_req: int = DEFAULT_MAX_OUTPUT_TOKENS_PER_REQ
    timeout_s: float = 180.0
    status: str = "approved"
    bound_sysml_sha256: str = ""
    allowed_models: tuple[str, ...] = ()
    record_dirs: tuple[str, ...] = DEFAULT_RECORD_DIRS
    schema_version: str = "v15_budget_policy_v1"

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(asdict(self))

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BudgetPolicy:
        if not isinstance(data, dict):
            raise ValueError("预算策略必须为 JSON 对象。")
        rec_dirs_raw = data.get("record_dirs")
        if rec_dirs_raw is None:
            rec_dirs = DEFAULT_RECORD_DIRS
        else:
            rec_dirs = tuple(str(x) for x in rec_dirs_raw if str(x).strip())
        allowed_raw = data.get("allowed_models") or ()
        allowed_models = tuple(str(x) for x in allowed_raw if str(x).strip())
        return cls(
            budget_id=str(data.get("budget_id") or "").strip(),
            project_name=str(data.get("project_name") or "").strip(),
            model=str(data.get("model") or "").strip(),
            start_utc=str(data.get("start_utc") or "").strip(),
            stop_utc=str(data.get("stop_utc") or "").strip(),
            approval_note=str(data.get("approval_note") or "").strip(),
            max_requests=int(data.get("max_requests", 40)),
            max_repairs_per_action=int(data.get("max_repairs_per_action", 3)),
            max_cost_usd=_parse_decimal(data.get("max_cost_usd", "2.00"), "max_cost_usd"),
            input_usd_per_m=_parse_decimal(data.get("input_usd_per_m", "0.30"), "input_usd_per_m"),
            output_usd_per_m=_parse_decimal(data.get("output_usd_per_m", "1.20"), "output_usd_per_m"),
            max_input_tokens_per_req=int(
                data.get("max_input_tokens_per_req", DEFAULT_MAX_INPUT_TOKENS_PER_REQ)
            ),
            max_output_tokens_per_req=int(
                data.get("max_output_tokens_per_req", DEFAULT_MAX_OUTPUT_TOKENS_PER_REQ)
            ),
            timeout_s=float(data.get("timeout_s", 180.0)),
            status=str(data.get("status") or "").strip(),
            bound_sysml_sha256=str(data.get("bound_sysml_sha256") or "").strip(),
            allowed_models=allowed_models,
            record_dirs=rec_dirs,
            schema_version=str(data.get("schema_version") or "v15_budget_policy_v1"),
        )


@dataclass
class SlotUsageRecord:
    """Single claimed or finalized API call slot record."""

    slot_id: str
    category: str
    slot_dir: Path
    action: str
    status: SlotStatus
    started_utc: str = ""
    finished_utc: str = ""
    request_sha256: str = ""
    response_sha256: str = ""
    http_status: int | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    input_usd_per_m: Decimal = Decimal("0")
    output_usd_per_m: Decimal = Decimal("0")
    reserved_cost_usd: Decimal = Decimal("0")
    actual_cost_usd: Decimal = Decimal("0")
    is_repair: bool = False
    outbound_sent: bool | None = None
    error_summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(asdict(self))


@dataclass
class BudgetInspectResult:
    """Merged multi-directory budget inspection & gating result."""

    status: BudgetStatus
    authorized: bool
    budget_path: Path | None = None
    budget_id: str = ""
    model: str = ""
    max_requests: int = 0
    max_repairs_per_action: int = 0
    max_cost_usd: Decimal = Decimal("0")
    max_input_tokens_per_req: int = 0
    max_output_tokens_per_req: int = 0
    requests_used: int = 0
    remaining_requests: int = 0
    repairs_by_action: dict[str, int] = field(default_factory=dict)
    input_tokens: int = 0
    output_tokens: int = 0
    spent_cost_usd: Decimal = Decimal("0")
    remaining_cost_usd: Decimal = Decimal("0")
    by_directory: dict[str, dict[str, Any]] = field(default_factory=dict)
    unresolved_slots: list[dict[str, Any]] = field(default_factory=list)
    released_unsent_slots: list[dict[str, Any]] = field(default_factory=list)
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(asdict(self))


def write_budget_policy(
    project_dir: Path | str,
    policy: BudgetPolicy,
    *,
    policy_path: Path | str | None = None,
) -> Path:
    """Atomically persist a ``BudgetPolicy`` JSON file inside a writable project directory."""
    safe_dir = assert_writable_project_dir(project_dir)
    target = Path(policy_path).resolve() if policy_path is not None else (safe_dir / DEFAULT_BUDGET_FILENAME)
    assert_writable_project_dir(target.parent)
    _atomic_write_json(target, policy.to_dict())
    return target


def load_budget_policy(policy_path: Path | str) -> BudgetPolicy:
    """Load and parse a ``BudgetPolicy`` JSON file."""
    p = Path(policy_path)
    raw = json.loads(p.read_text(encoding="utf-8-sig"))
    return BudgetPolicy.from_dict(raw)


def _resolve_record_dirs(
    project_dir: Path,
    policy: BudgetPolicy | None,
    record_dirs: Sequence[Path | str] | None,
) -> list[tuple[str, Path]]:
    raw_dirs: Sequence[Path | str]
    if record_dirs is not None:
        raw_dirs = record_dirs
    elif policy is not None and policy.record_dirs:
        raw_dirs = policy.record_dirs
    else:
        raw_dirs = DEFAULT_RECORD_DIRS

    out: list[tuple[str, Path]] = []
    seen: set[str] = set()
    for item in raw_dirs:
        p = Path(item)
        resolved = p.resolve() if p.is_absolute() else (project_dir / p).resolve()
        key = os.path.normcase(str(resolved))
        if key in seen:
            continue
        seen.add(key)
        try:
            label = resolved.relative_to(project_dir.resolve()).as_posix()
        except ValueError:
            label = resolved.name or str(resolved)
        out.append((label, resolved))
    return out


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        obj = json.loads(path.read_text(encoding="utf-8-sig"))
        return obj if isinstance(obj, dict) else None
    except (OSError, ValueError):
        return None


def _is_confirmed_unsent_slot(slot_dir: Path) -> tuple[bool, dict[str, Any] | None]:
    if (slot_dir / SLOT_RECEIPT_FILENAME).is_file():
        return False, None
    err = _read_json_safe(slot_dir / SLOT_TRANSPORT_ERROR_FILENAME)
    if err is None:
        return False, None
    return (err.get("outbound_sent") is False), err


def record_slot_transport_error(
    slot_dir: Path | str,
    *,
    outbound_sent: bool,
    error_summary: str,
) -> Path:
    """Persist transport-error evidence for a claimed slot so unsent failures can be safely released."""
    sdir = assert_writable_project_dir(slot_dir)
    if not sdir.is_dir():
        raise FileNotFoundError(f"槽位目录不存在：{sdir}")
    err_path = sdir / SLOT_TRANSPORT_ERROR_FILENAME
    _atomic_write_json(
        err_path,
        {
            "outbound_sent": bool(outbound_sent),
            "error_summary": str(error_summary),
            "recorded_utc": datetime.now(timezone.utc).isoformat(),
        },
    )
    return err_path


def release_confirmed_unsent_slot(slot_dir: Path | str) -> bool:
    """Delete *slot_dir* ONLY if ``transport_error.json`` proves ``outbound_sent is False`` and no receipt exists."""
    sdir = assert_writable_project_dir(slot_dir)
    if not sdir.is_dir():
        return False
    unsent, _err = _is_confirmed_unsent_slot(sdir)
    if not unsent:
        return False
    shutil.rmtree(sdir)
    return True


def _iter_slot_dirs(rdir: Path) -> list[Path]:
    """Discover slot directories directly under *rdir* and inside nested registered record subdirs."""
    found: list[Path] = []

    def _walk(cur: Path) -> None:
        children = sorted(
            (p for p in cur.iterdir() if p.is_dir() and not p.name.startswith(".")),
            key=lambda p: p.name,
        )
        for ch in children:
            has_slot_marker = (
                (ch / SLOT_META_FILENAME).is_file()
                or (ch / SLOT_RECEIPT_FILENAME).is_file()
                or (ch / SLOT_TRANSPORT_ERROR_FILENAME).is_file()
            )
            if has_slot_marker:
                found.append(ch)
                continue
            nested_has_slot = any(
                p.is_file() for p in ch.rglob(SLOT_META_FILENAME)
            )
            if nested_has_slot:
                _walk(ch)
            elif cur == rdir:
                # Preserve strict unresolved detection for stray/incomplete top-level slot dirs
                found.append(ch)

    _walk(rdir)
    return found


def _collect_merged_usage(
    project_dir: Path,
    *,
    policy: BudgetPolicy | None,
    record_dirs: Sequence[Path | str] | None,
    auto_release_unsent: bool,
) -> dict[str, Any]:
    resolved_dirs = _resolve_record_dirs(project_dir, policy, record_dirs)
    by_dir: dict[str, dict[str, Any]] = {}
    repairs_by_action: dict[str, int] = {}
    unresolved_slots: list[dict[str, Any]] = []
    released_unsent_slots: list[dict[str, Any]] = []

    requests_used = 0
    input_tokens = 0
    output_tokens = 0
    spent_cost = Decimal("0")

    for label, rdir in resolved_dirs:
        bucket = {
            "path": str(rdir),
            "requests": 0,
            "repairs": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "cost_usd": Decimal("0"),
        }
        by_dir[label] = bucket
        if not rdir.is_dir():
            continue

        slot_dirs = _iter_slot_dirs(rdir)
        for sdir in slot_dirs:
            meta = _read_json_safe(sdir / SLOT_META_FILENAME)
            receipt = _read_json_safe(sdir / SLOT_RECEIPT_FILENAME)
            action = str((meta or {}).get("action") or "unknown")
            category = str((meta or {}).get("category") or label)

            receipt_valid = False
            is_conservative = False
            if meta is not None and receipt is not None:
                http_st = receipt.get("http_status")
                req_match = (
                    str(receipt.get("request_sha256") or "") == str(meta.get("request_sha256") or "")
                    and bool(meta.get("request_sha256"))
                )
                has_resp_sha = isinstance(receipt.get("response_sha256"), str) and bool(receipt["response_sha256"].strip())
                is_conservative = (
                    receipt.get("settlement") == "conservative_reserved"
                    and req_match
                    and has_resp_sha
                    and bool(str(receipt.get("settled_by") or "").strip())
                    and bool(str(receipt.get("settlement_note") or "").strip())
                )
                if (type(http_st) is int and 100 <= http_st <= 599 and req_match and has_resp_sha) or is_conservative:
                    receipt_valid = True

            if not receipt_valid:
                unsent, err_info = _is_confirmed_unsent_slot(sdir)
                if unsent and auto_release_unsent:
                    try:
                        released = release_confirmed_unsent_slot(sdir)
                    except OSError:
                        released = False
                    if released:
                        released_unsent_slots.append({
                            "category": category,
                            "slot_id": sdir.name,
                            "slot_dir": str(sdir),
                            "action": action,
                            "error_summary": (err_info or {}).get("error_summary", ""),
                            "reason": "已通过 transport_error.json 确认未外发（outbound_sent=false），已自动释放槽位。",
                        })
                        continue

                if err_info is None:
                    err_info = _read_json_safe(sdir / SLOT_TRANSPORT_ERROR_FILENAME)
                unresolved_slots.append({
                    "category": category,
                    "slot_id": sdir.name,
                    "slot_dir": str(sdir),
                    "action": action,
                    "started_utc": (meta or {}).get("started_utc", ""),
                    "reserved_cost_usd": str((meta or {}).get("reserved_cost_usd", "0")),
                    "error_summary": (err_info or {}).get("error_summary", "")
                    or ("回执摘要校验失败" if receipt is not None else "缺少完整 HTTP 回执 receipt.json"),
                })
                if meta is None:
                    continue

            in_rate = _parse_decimal(
                (meta or {}).get("input_usd_per_m", policy.input_usd_per_m if policy else Decimal("0")),
                "input_usd_per_m",
            )
            out_rate = _parse_decimal(
                (meta or {}).get("output_usd_per_m", policy.output_usd_per_m if policy else Decimal("0")),
                "output_usd_per_m",
            )

            if receipt_valid and receipt is not None:
                in_tok = int(receipt.get("input_tokens", 0))
                out_tok = int(receipt.get("output_tokens", 0))
                slot_cost = compute_cost_usd(in_tok, out_tok, in_rate, out_rate)
                if is_conservative:
                    res_raw = (meta or {}).get("reserved_cost_usd")
                    res_cost = (
                        _parse_decimal(res_raw, "reserved_cost_usd")
                        if res_raw is not None
                        else slot_cost
                    )
                    slot_cost = max(slot_cost, res_cost)
            else:
                in_tok = int((meta or {}).get("reserved_input_tokens", 0))
                out_tok = int((meta or {}).get("reserved_output_tokens", 0))
                res_raw = (meta or {}).get("reserved_cost_usd")
                slot_cost = (
                    _parse_decimal(res_raw, "reserved_cost_usd")
                    if res_raw is not None
                    else compute_cost_usd(in_tok, out_tok, in_rate, out_rate)
                )

            is_repair = bool((meta or {}).get("is_repair", False))
            requests_used += 1
            input_tokens += in_tok
            output_tokens += out_tok
            spent_cost += slot_cost

            bucket["requests"] += 1
            bucket["input_tokens"] += in_tok
            bucket["output_tokens"] += out_tok
            bucket["cost_usd"] += slot_cost
            if is_repair:
                bucket["repairs"] += 1
                repairs_by_action[action] = repairs_by_action.get(action, 0) + 1

    return {
        "requests_used": requests_used,
        "repairs_by_action": repairs_by_action,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "spent_cost_usd": spent_cost,
        "by_directory": by_dir,
        "unresolved_slots": unresolved_slots,
        "released_unsent_slots": released_unsent_slots,
    }


def _validate_policy_fields(
    policy: BudgetPolicy,
    project_dir: Path,
    *,
    current_sysml_sha256: str | None,
) -> tuple[BudgetStatus, str] | None:
    if policy.status.lower() not in _APPROVED_STATUSES and policy.status not in _APPROVED_STATUSES:
        return "budget_authorization_required", f"预算状态为 {policy.status!r}（须为 'approved' 或 '已批准'）。"
    if not policy.approval_note:
        return "budget_authorization_required", "预算策略缺少用户批准说明 approval_note。"
    if not policy.budget_id:
        return "budget_binding_mismatch", "预算策略缺少 budget_id。"
    if policy.project_name != project_dir.name:
        return (
            "budget_binding_mismatch",
            f"预算绑定项目名 {policy.project_name!r} 与目标目录 {project_dir.name!r} 不符。",
        )
    if not policy.model:
        return "budget_binding_mismatch", "预算策略缺少模型名称 model。"
    if policy.allowed_models and policy.model not in policy.allowed_models:
        return (
            "budget_binding_mismatch",
            f"预算模型 {policy.model!r} 不在允许列表 {list(policy.allowed_models)} 中。",
        )
    if policy.bound_sysml_sha256 and current_sysml_sha256:
        if policy.bound_sysml_sha256 != str(current_sysml_sha256).strip():
            return (
                "budget_binding_mismatch",
                f"预算绑定的 SysML SHA-256（{policy.bound_sysml_sha256[:12]}）与当前模型"
                f"（{str(current_sysml_sha256)[:12]}）不符，拒绝复用失配预算。",
            )
    try:
        start = datetime.fromisoformat(policy.start_utc)
        stop = datetime.fromisoformat(policy.stop_utc)
        if start.tzinfo is None or stop.tzinfo is None or start >= stop:
            raise ValueError("开始/截止 UTC 时间必须含时区且 start_utc < stop_utc。")
    except ValueError as exc:
        return "budget_binding_mismatch", f"预算时间窗口非法：{exc}"
    if (
        policy.max_requests < 1
        or policy.max_repairs_per_action < 0
        or policy.max_input_tokens_per_req <= 0
        or policy.max_output_tokens_per_req <= 0
        or not policy.max_cost_usd.is_finite()
        or policy.max_cost_usd <= 0
        or not policy.input_usd_per_m.is_finite()
        or policy.input_usd_per_m < 0
        or not policy.output_usd_per_m.is_finite()
        or policy.output_usd_per_m < 0
        or not math.isfinite(policy.timeout_s)
        or policy.timeout_s <= 0
    ):
        return "budget_binding_mismatch", "预算策略包含非法数值上限或费率。"
    return None


def inspect_budget(
    project_dir: Path | str,
    *,
    policy_path: Path | str | None = None,
    policy: BudgetPolicy | None = None,
    record_dirs: Sequence[Path | str] | None = None,
    current_sysml_sha256: str | None = None,
    auto_release_unsent: bool = True,
    now_utc: datetime | None = None,
) -> BudgetInspectResult:
    """Inspect shared project budget, multi-directory merged usage, SysML binding, and unresolved slots."""
    pdir = Path(project_dir).resolve()
    resolved_policy_path = (
        Path(policy_path).resolve()
        if policy_path is not None
        else (pdir / DEFAULT_BUDGET_FILENAME)
    )

    loaded_policy = policy
    if loaded_policy is None:
        if not resolved_policy_path.is_file():
            merged_missing = _collect_merged_usage(
                pdir,
                policy=None,
                record_dirs=record_dirs,
                auto_release_unsent=auto_release_unsent,
            )
            return BudgetInspectResult(
                status="budget_authorization_required",
                authorized=False,
                budget_path=resolved_policy_path,
                requests_used=merged_missing["requests_used"],
                repairs_by_action=merged_missing["repairs_by_action"],
                input_tokens=merged_missing["input_tokens"],
                output_tokens=merged_missing["output_tokens"],
                spent_cost_usd=merged_missing["spent_cost_usd"],
                by_directory=merged_missing["by_directory"],
                unresolved_slots=merged_missing["unresolved_slots"],
                released_unsent_slots=merged_missing["released_unsent_slots"],
                message=f"未找到预算授权文件：{resolved_policy_path}",
            )
        try:
            loaded_policy = load_budget_policy(resolved_policy_path)
        except (OSError, ValueError, TypeError) as exc:
            return BudgetInspectResult(
                status="budget_authorization_required",
                authorized=False,
                budget_path=resolved_policy_path,
                message=f"预算授权文件解析失败：{exc}",
            )

    merged = _collect_merged_usage(
        pdir,
        policy=loaded_policy,
        record_dirs=record_dirs,
        auto_release_unsent=auto_release_unsent,
    )

    bad = _validate_policy_fields(
        loaded_policy,
        pdir,
        current_sysml_sha256=current_sysml_sha256,
    )
    if bad is not None:
        st, msg = bad
        return BudgetInspectResult(
            status=st,
            authorized=False,
            budget_path=resolved_policy_path if resolved_policy_path.is_file() else None,
            budget_id=loaded_policy.budget_id,
            model=loaded_policy.model,
            max_requests=loaded_policy.max_requests,
            max_repairs_per_action=loaded_policy.max_repairs_per_action,
            max_cost_usd=loaded_policy.max_cost_usd,
            max_input_tokens_per_req=loaded_policy.max_input_tokens_per_req,
            max_output_tokens_per_req=loaded_policy.max_output_tokens_per_req,
            requests_used=merged["requests_used"],
            remaining_requests=max(0, loaded_policy.max_requests - merged["requests_used"]),
            repairs_by_action=merged["repairs_by_action"],
            input_tokens=merged["input_tokens"],
            output_tokens=merged["output_tokens"],
            spent_cost_usd=merged["spent_cost_usd"],
            remaining_cost_usd=max(Decimal("0"), loaded_policy.max_cost_usd - merged["spent_cost_usd"]),
            by_directory=merged["by_directory"],
            unresolved_slots=merged["unresolved_slots"],
            released_unsent_slots=merged["released_unsent_slots"],
            message=msg,
        )

    now = now_utc if now_utc is not None else datetime.now(timezone.utc)
    start = datetime.fromisoformat(loaded_policy.start_utc)
    stop = datetime.fromisoformat(loaded_policy.stop_utc)
    remaining_requests = max(0, loaded_policy.max_requests - merged["requests_used"])
    remaining_cost = loaded_policy.max_cost_usd - merged["spent_cost_usd"]

    if not (start <= now < stop):
        return BudgetInspectResult(
            status="budget_exhausted",
            authorized=False,
            budget_path=resolved_policy_path if resolved_policy_path.is_file() else None,
            budget_id=loaded_policy.budget_id,
            model=loaded_policy.model,
            max_requests=loaded_policy.max_requests,
            max_repairs_per_action=loaded_policy.max_repairs_per_action,
            max_cost_usd=loaded_policy.max_cost_usd,
            max_input_tokens_per_req=loaded_policy.max_input_tokens_per_req,
            max_output_tokens_per_req=loaded_policy.max_output_tokens_per_req,
            requests_used=merged["requests_used"],
            remaining_requests=remaining_requests,
            repairs_by_action=merged["repairs_by_action"],
            input_tokens=merged["input_tokens"],
            output_tokens=merged["output_tokens"],
            spent_cost_usd=merged["spent_cost_usd"],
            remaining_cost_usd=max(Decimal("0"), remaining_cost),
            by_directory=merged["by_directory"],
            unresolved_slots=merged["unresolved_slots"],
            released_unsent_slots=merged["released_unsent_slots"],
            message=f"预算授权不在有效时间窗内（{start.isoformat()} ~ {stop.isoformat()}）。",
        )

    if merged["unresolved_slots"]:
        slot_names = ", ".join(s["slot_id"] for s in merged["unresolved_slots"])
        return BudgetInspectResult(
            status="unresolved_slots_blocked",
            authorized=False,
            budget_path=resolved_policy_path if resolved_policy_path.is_file() else None,
            budget_id=loaded_policy.budget_id,
            model=loaded_policy.model,
            max_requests=loaded_policy.max_requests,
            max_repairs_per_action=loaded_policy.max_repairs_per_action,
            max_cost_usd=loaded_policy.max_cost_usd,
            max_input_tokens_per_req=loaded_policy.max_input_tokens_per_req,
            max_output_tokens_per_req=loaded_policy.max_output_tokens_per_req,
            requests_used=merged["requests_used"],
            remaining_requests=remaining_requests,
            repairs_by_action=merged["repairs_by_action"],
            input_tokens=merged["input_tokens"],
            output_tokens=merged["output_tokens"],
            spent_cost_usd=merged["spent_cost_usd"],
            remaining_cost_usd=max(Decimal("0"), remaining_cost),
            by_directory=merged["by_directory"],
            unresolved_slots=merged["unresolved_slots"],
            released_unsent_slots=merged["released_unsent_slots"],
            message=f"检测到 {len(merged['unresolved_slots'])} 条未明回执槽位（{slot_names}），已阻断后续出站调用。",
        )

    if remaining_requests <= 0 or remaining_cost <= Decimal("0"):
        return BudgetInspectResult(
            status="budget_exhausted",
            authorized=False,
            budget_path=resolved_policy_path if resolved_policy_path.is_file() else None,
            budget_id=loaded_policy.budget_id,
            model=loaded_policy.model,
            max_requests=loaded_policy.max_requests,
            max_repairs_per_action=loaded_policy.max_repairs_per_action,
            max_cost_usd=loaded_policy.max_cost_usd,
            max_input_tokens_per_req=loaded_policy.max_input_tokens_per_req,
            max_output_tokens_per_req=loaded_policy.max_output_tokens_per_req,
            requests_used=merged["requests_used"],
            remaining_requests=remaining_requests,
            repairs_by_action=merged["repairs_by_action"],
            input_tokens=merged["input_tokens"],
            output_tokens=merged["output_tokens"],
            spent_cost_usd=merged["spent_cost_usd"],
            remaining_cost_usd=max(Decimal("0"), remaining_cost),
            by_directory=merged["by_directory"],
            unresolved_slots=[],
            released_unsent_slots=merged["released_unsent_slots"],
            message=(
                f"共享预算已耗尽（请求 {merged['requests_used']}/{loaded_policy.max_requests}，"
                f"费用 US${merged['spent_cost_usd']:.6f} / US${loaded_policy.max_cost_usd}）。"
            ),
        )

    return BudgetInspectResult(
        status="ok",
        authorized=True,
        budget_path=resolved_policy_path if resolved_policy_path.is_file() else None,
        budget_id=loaded_policy.budget_id,
        model=loaded_policy.model,
        max_requests=loaded_policy.max_requests,
        max_repairs_per_action=loaded_policy.max_repairs_per_action,
        max_cost_usd=loaded_policy.max_cost_usd,
        max_input_tokens_per_req=loaded_policy.max_input_tokens_per_req,
        max_output_tokens_per_req=loaded_policy.max_output_tokens_per_req,
        requests_used=merged["requests_used"],
        remaining_requests=remaining_requests,
        repairs_by_action=merged["repairs_by_action"],
        input_tokens=merged["input_tokens"],
        output_tokens=merged["output_tokens"],
        spent_cost_usd=merged["spent_cost_usd"],
        remaining_cost_usd=remaining_cost,
        by_directory=merged["by_directory"],
        unresolved_slots=[],
        released_unsent_slots=merged["released_unsent_slots"],
        message="ok",
    )


@contextmanager
def _exclusive_budget_lock(project_dir: Path, *, timeout_s: float = 10.0) -> Iterator[Path]:
    """Acquire an atomic cross-process lock via ``O_CREAT | O_EXCL``."""
    lock_path = project_dir / _BUDGET_LOCK_FILENAME
    deadline = time.monotonic() + timeout_s
    fd: int | None = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
            os.close(fd)
            fd = None
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise BudgetError(f"获取预算原子锁超时：{lock_path}")
            time.sleep(0.01)
        except Exception:
            if fd is not None:
                os.close(fd)
            raise
    try:
        yield lock_path
    finally:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def claim_slot(
    project_dir: Path | str,
    *,
    category: str,
    action: str,
    request_sha256: str,
    record_subdir: Path | str | None = None,
    reserved_input_tokens: int | None = None,
    reserved_output_tokens: int | None = None,
    is_repair: bool = False,
    policy_path: Path | str | None = None,
    policy: BudgetPolicy | None = None,
    record_dirs: Sequence[Path | str] | None = None,
    current_sysml_sha256: str | None = None,
    auto_release_unsent: bool = True,
    now_utc: datetime | None = None,
) -> SlotUsageRecord:
    """Atomically claim one API call slot under cross-process lock after enforcing all budget guards."""
    safe_dir = assert_writable_project_dir(project_dir)
    safe_dir.mkdir(parents=True, exist_ok=True)
    req_sha = str(request_sha256 or "").strip()
    if not req_sha:
        raise ValueError("request_sha256 不能为空。")

    with _exclusive_budget_lock(safe_dir):
        loaded_policy = policy
        if loaded_policy is None:
            pp = Path(policy_path).resolve() if policy_path is not None else (safe_dir / DEFAULT_BUDGET_FILENAME)
            if pp.is_file():
                loaded_policy = load_budget_policy(pp)

        inspection = inspect_budget(
            safe_dir,
            policy_path=policy_path,
            policy=loaded_policy,
            record_dirs=record_dirs,
            current_sysml_sha256=current_sysml_sha256,
            auto_release_unsent=auto_release_unsent,
            now_utc=now_utc,
        )
        if not inspection.authorized or loaded_policy is None:
            raise BudgetBlockedError(inspection.status, inspection.message, inspect_result=inspection)

        if is_repair:
            used_for_action = inspection.repairs_by_action.get(action, 0)
            if used_for_action >= loaded_policy.max_repairs_per_action:
                raise BudgetBlockedError(
                    "budget_exhausted",
                    f"动作 {action!r} 纠错次数已达上限（{used_for_action}/{loaded_policy.max_repairs_per_action}）。",
                    inspect_result=inspection,
                )

        res_in = int(loaded_policy.max_input_tokens_per_req if reserved_input_tokens is None else reserved_input_tokens)
        res_out = int(loaded_policy.max_output_tokens_per_req if reserved_output_tokens is None else reserved_output_tokens)
        if res_in > loaded_policy.max_input_tokens_per_req or res_out > loaded_policy.max_output_tokens_per_req:
            raise BudgetBlockedError(
                "budget_exhausted",
                f"单次预留 token 超出授权上限（in={res_in}/{loaded_policy.max_input_tokens_per_req}, "
                f"out={res_out}/{loaded_policy.max_output_tokens_per_req}）。",
                inspect_result=inspection,
            )

        reserved_cost = compute_cost_usd(
            res_in,
            res_out,
            loaded_policy.input_usd_per_m,
            loaded_policy.output_usd_per_m,
        )
        if reserved_cost > inspection.remaining_cost_usd:
            raise BudgetBlockedError(
                "budget_exhausted",
                f"单次保守预留费用 US${reserved_cost:.6f} 超出剩余预算 US${inspection.remaining_cost_usd:.6f}。",
                inspect_result=inspection,
            )

        resolved_dirs = _resolve_record_dirs(safe_dir, loaded_policy, record_dirs)
        if record_subdir is not None:
            raw_sub = Path(record_subdir)
            if ".." in raw_sub.parts:
                raise ValueError(f"record_subdir 禁止包含路径穿越成分：{record_subdir!r}")
            target_parent = (
                raw_sub.resolve()
                if raw_sub.is_absolute()
                else (safe_dir / raw_sub).resolve()
            )
            allowed_record_roots = [p.resolve() for _, p in resolved_dirs]
            if not any(
                target_parent == root_p or target_parent.is_relative_to(root_p)
                for root_p in allowed_record_roots
            ):
                raise ValueError(
                    f"record_subdir 必须位于已登记的预算记录目录内（{[str(p) for p in allowed_record_roots]}）："
                    f"{target_parent}"
                )
        else:
            # Match category suffix or first configured record directory
            matched = next(
                (p for lbl, p in resolved_dirs if p.name == category or lbl == category),
                resolved_dirs[0][1] if resolved_dirs else (safe_dir / "budget_records" / category),
            )
            target_parent = matched
        assert_writable_project_dir(target_parent)
        target_parent.mkdir(parents=True, exist_ok=True)

        # Allocate next sequential slot directory atomically with os.mkdir
        seq = 1
        while True:
            slot_id = f"slot-{seq:04d}"
            slot_dir = target_parent / slot_id
            try:
                os.mkdir(slot_dir)
                break
            except FileExistsError:
                seq += 1

        started_utc = (now_utc or datetime.now(timezone.utc)).isoformat()
        meta_payload = {
            "slot_id": slot_id,
            "budget_id": loaded_policy.budget_id,
            "model": loaded_policy.model,
            "category": category,
            "action": action,
            "status": "claimed",
            "started_utc": started_utc,
            "request_sha256": req_sha,
            "reserved_input_tokens": res_in,
            "reserved_output_tokens": res_out,
            "input_usd_per_m": str(loaded_policy.input_usd_per_m),
            "output_usd_per_m": str(loaded_policy.output_usd_per_m),
            "reserved_cost_usd": str(reserved_cost),
            "is_repair": bool(is_repair),
        }
        _atomic_write_json(slot_dir / SLOT_META_FILENAME, meta_payload)

        return SlotUsageRecord(
            slot_id=slot_id,
            category=category,
            slot_dir=slot_dir.resolve(),
            action=action,
            status="claimed",
            started_utc=started_utc,
            request_sha256=req_sha,
            input_tokens=res_in,
            output_tokens=res_out,
            input_usd_per_m=loaded_policy.input_usd_per_m,
            output_usd_per_m=loaded_policy.output_usd_per_m,
            reserved_cost_usd=reserved_cost,
            actual_cost_usd=Decimal("0"),
            is_repair=bool(is_repair),
        )


def finalize_slot(
    slot_dir: Path | str,
    *,
    http_status: int,
    response_sha256: str,
    input_tokens: int,
    output_tokens: int,
    request_sha256: str | None = None,
) -> SlotUsageRecord:
    """Finalize a claimed slot with verified HTTP receipt and exact ``Decimal`` actual cost."""
    sdir = assert_writable_project_dir(slot_dir)
    meta_path = sdir / SLOT_META_FILENAME
    meta = _read_json_safe(meta_path)
    if meta is None:
        raise FileNotFoundError(f"槽位缺少 {SLOT_META_FILENAME}：{sdir}")
    if type(http_status) is not int or not (100 <= http_status <= 599):
        raise ValueError(f"无效 HTTP 状态码：{http_status!r}")
    resp_sha = str(response_sha256 or "").strip()
    if not resp_sha:
        raise ValueError("response_sha256 不能为空。")
    if input_tokens < 0 or output_tokens < 0:
        raise ValueError("实测 token 数量不得为负数。")

    expected_req_sha = str(meta.get("request_sha256") or "")
    if request_sha256 is not None and str(request_sha256).strip() != expected_req_sha:
        raise ValueError("回执 request_sha256 与槽位启动记录不一致。")

    in_rate = _parse_decimal(meta.get("input_usd_per_m", "0"), "input_usd_per_m")
    out_rate = _parse_decimal(meta.get("output_usd_per_m", "0"), "output_usd_per_m")
    actual_cost = compute_cost_usd(int(input_tokens), int(output_tokens), in_rate, out_rate)
    finished_utc = datetime.now(timezone.utc).isoformat()

    receipt_payload = {
        "slot_id": meta.get("slot_id", sdir.name),
        "http_status": http_status,
        "request_sha256": expected_req_sha,
        "response_sha256": resp_sha,
        "input_tokens": int(input_tokens),
        "output_tokens": int(output_tokens),
        "actual_cost_usd": str(actual_cost),
        "finished_utc": finished_utc,
    }
    _atomic_write_json(sdir / SLOT_RECEIPT_FILENAME, receipt_payload)

    meta["status"] = "finalized"
    meta["finished_utc"] = finished_utc
    meta["actual_cost_usd"] = str(actual_cost)
    _atomic_write_json(meta_path, meta)

    return SlotUsageRecord(
        slot_id=str(meta.get("slot_id", sdir.name)),
        category=str(meta.get("category", "")),
        slot_dir=sdir.resolve(),
        action=str(meta.get("action", "")),
        status="finalized",
        started_utc=str(meta.get("started_utc", "")),
        finished_utc=finished_utc,
        request_sha256=expected_req_sha,
        response_sha256=resp_sha,
        http_status=http_status,
        input_tokens=int(input_tokens),
        output_tokens=int(output_tokens),
        input_usd_per_m=in_rate,
        output_usd_per_m=out_rate,
        reserved_cost_usd=_parse_decimal(meta.get("reserved_cost_usd", "0"), "reserved_cost_usd"),
        actual_cost_usd=actual_cost,
        is_repair=bool(meta.get("is_repair", False)),
        outbound_sent=True,
    )


def settle_unresolved_slot_conservatively(
    project_dir: Path | str,
    slot_dir: Path | str,
    *,
    actor: str,
    note: str,
) -> SlotUsageRecord:
    """Explicit operator-only unlock: settle an unresolved slot at full reserved cost."""
    clean_actor = str(actor or "").strip()
    clean_note = str(note or "").strip()
    if not clean_actor:
        raise ValueError("人工保守结算必须提供非空 actor。")
    if not clean_note:
        raise ValueError("人工保守结算必须提供非空 note 说明原因。")

    safe_proj = assert_writable_project_dir(project_dir)
    raw_sdir = Path(slot_dir)
    if not raw_sdir.is_absolute():
        if ".." in raw_sdir.parts:
            raise ValueError(f"slot_dir 禁止包含路径穿越成分：{slot_dir!r}")
        resolved_sdir = (safe_proj / raw_sdir).resolve()
    else:
        resolved_sdir = raw_sdir.resolve()
    if not resolved_sdir.is_relative_to(safe_proj):
        raise ValueError(f"slot_dir 必须位于项目目录 {safe_proj} 之内：{resolved_sdir}")
    sdir = assert_writable_project_dir(resolved_sdir)
    if not sdir.is_dir():
        raise FileNotFoundError(f"槽位目录不存在：{sdir}")

    with _exclusive_budget_lock(safe_proj):
        meta_path = sdir / SLOT_META_FILENAME
        meta = _read_json_safe(meta_path)
        if meta is None:
            raise FileNotFoundError(f"槽位缺少 {SLOT_META_FILENAME}：{sdir}")
        req_sha = str(meta.get("request_sha256") or "").strip()
        if not req_sha:
            raise BudgetError(f"槽位缺少 request_sha256，无法保守结算：{sdir}")

        existing_receipt = _read_json_safe(sdir / SLOT_RECEIPT_FILENAME)
        if existing_receipt is not None:
            ex_http = existing_receipt.get("http_status")
            ex_req_ok = str(existing_receipt.get("request_sha256") or "") == req_sha
            ex_resp_ok = isinstance(existing_receipt.get("response_sha256"), str) and bool(
                existing_receipt["response_sha256"].strip()
            )
            ex_cons = (
                existing_receipt.get("settlement") == "conservative_reserved"
                and ex_req_ok
                and ex_resp_ok
                and bool(str(existing_receipt.get("settled_by") or "").strip())
            )
            if (type(ex_http) is int and 100 <= ex_http <= 599 and ex_req_ok and ex_resp_ok) or ex_cons:
                raise BudgetError(f"槽位 {sdir.name} 已存在有效回执，拒绝重复覆盖结算。")

        res_in = int(meta.get("reserved_input_tokens", 0))
        res_out = int(meta.get("reserved_output_tokens", 0))
        in_rate = _parse_decimal(meta.get("input_usd_per_m", "0"), "input_usd_per_m")
        out_rate = _parse_decimal(meta.get("output_usd_per_m", "0"), "output_usd_per_m")
        calc_cost = compute_cost_usd(res_in, res_out, in_rate, out_rate)
        res_raw = meta.get("reserved_cost_usd")
        res_cost = _parse_decimal(res_raw, "reserved_cost_usd") if res_raw is not None else calc_cost
        settled_cost = max(calc_cost, res_cost)
        finished_utc = datetime.now(timezone.utc).isoformat()
        resp_sha = f"conservative_reserved:{req_sha[:16]}"

        receipt_payload = {
            "slot_id": str(meta.get("slot_id", sdir.name)),
            "settlement": "conservative_reserved",
            "http_status": None,
            "request_sha256": req_sha,
            "response_sha256": resp_sha,
            "input_tokens": res_in,
            "output_tokens": res_out,
            "reserved_cost_usd": str(settled_cost),
            "actual_cost_usd": str(settled_cost),
            "settled_by": clean_actor,
            "settlement_note": clean_note,
            "finished_utc": finished_utc,
        }
        _atomic_write_json(sdir / SLOT_RECEIPT_FILENAME, receipt_payload)

        meta["status"] = "settled_conservative"
        meta["settlement"] = "conservative_reserved"
        meta["settled_by"] = clean_actor
        meta["settlement_note"] = clean_note
        meta["finished_utc"] = finished_utc
        meta["actual_cost_usd"] = str(settled_cost)
        _atomic_write_json(meta_path, meta)

        return SlotUsageRecord(
            slot_id=str(meta.get("slot_id", sdir.name)),
            category=str(meta.get("category", "")),
            slot_dir=sdir.resolve(),
            action=str(meta.get("action", "")),
            status="settled_conservative",
            started_utc=str(meta.get("started_utc", "")),
            finished_utc=finished_utc,
            request_sha256=req_sha,
            response_sha256=resp_sha,
            http_status=None,
            input_tokens=res_in,
            output_tokens=res_out,
            input_usd_per_m=in_rate,
            output_usd_per_m=out_rate,
            reserved_cost_usd=settled_cost,
            actual_cost_usd=settled_cost,
            is_repair=bool(meta.get("is_repair", False)),
            outbound_sent=True,
            error_summary=f"conservative_reserved by {clean_actor}: {clean_note}",
        )


__all__ = [
    "BudgetBlockedError",
    "BudgetError",
    "BudgetInspectResult",
    "BudgetPolicy",
    "BudgetStatus",
    "DEFAULT_BUDGET_FILENAME",
    "DEFAULT_MAX_INPUT_TOKENS_PER_REQ",
    "DEFAULT_MAX_OUTPUT_TOKENS_PER_REQ",
    "DEFAULT_RECORD_DIRS",
    "SLOT_META_FILENAME",
    "SLOT_RECEIPT_FILENAME",
    "SLOT_TRANSPORT_ERROR_FILENAME",
    "SlotStatus",
    "SlotUsageRecord",
    "claim_slot",
    "compute_cost_usd",
    "finalize_slot",
    "inspect_budget",
    "load_budget_policy",
    "record_slot_transport_error",
    "release_confirmed_unsent_slot",
    "settle_unresolved_slot_conservatively",
    "write_budget_policy",
]
