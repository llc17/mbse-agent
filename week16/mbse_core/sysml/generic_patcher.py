"""Surgical in-place scalar patcher for ``GenericSystemIR`` using ``value_span``.

Features:
- Replaces ONLY the RHS ``OwnedExpressionContext`` character span so indentation, comments,
  and trailing ``@Locked`` / ``@Origin`` / ``@Equivalent`` metadata remain byte-for-byte intact.
- Enforces ``@Locked`` secondary unlock confirmation gate (``unlock_confirmed=True`` required).
- Re-parses via ``parse_sysml()`` after patching and verifies syntax integrity and ``SLL`` mode.
Zero dependency on ``v14_*``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
import re
from typing import Any

from .generic_extractor import extract_generic_ir
from .generic_ir import GenericScalarAttr, GenericSystemIR
from .parser import SysMLSyntaxError, parse_sysml

_INT_RE = re.compile(r"^[+-]?\d+$")
_REAL_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
_FORBIDDEN_RAW_TOKENS = (";", "{", "}", "\n", "\r", "/*", "*/", "//")


@dataclass(frozen=True)
class GenericPatchEdit:
    path: str
    new_value: Any


@dataclass
class GenericPatchResult:
    status: str  # "ok" | "locked_confirmation_required" | "error"
    patched_source: str | None = None
    parse_mode: str = ""
    applied: list[dict[str, Any]] = field(default_factory=list)
    locked_items: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    ir: GenericSystemIR | None = None


def _validate_and_format_scalar(new_value: Any, existing: GenericScalarAttr) -> tuple[str | None, str | None]:
    """Strictly validate and format *new_value* as a single SysML scalar literal (anti-injection)."""
    tname = (existing.type_name or "").strip()

    if tname == "Boolean" or isinstance(existing.value, bool):
        if isinstance(new_value, bool):
            return ("true" if new_value else "false"), None
        if isinstance(new_value, str) and new_value.strip().lower() in ("true", "false"):
            return new_value.strip().lower(), None
        return None, f"属性 {existing.path} 要求 Boolean（true/false），非法输入：{new_value!r}"

    if tname == "String" or (not tname and isinstance(existing.value, str) and existing.raw_expr.startswith('"')):
        if not isinstance(new_value, str):
            return None, f"属性 {existing.path} 要求 String，非法输入：{new_value!r}"
        if "\n" in new_value or "\r" in new_value:
            return None, f"属性 {existing.path} 字符串值禁止包含换行符。"
        raw = new_value.strip()
        if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
            raw = raw[1:-1]
        escaped = raw.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"', None

    if tname == "Integer" or (not tname and type(existing.value) is int):
        if isinstance(new_value, bool):
            return None, f"属性 {existing.path} 要求 Integer，禁止传入 Boolean。"
        if isinstance(new_value, int):
            return str(new_value), None
        if isinstance(new_value, str):
            s = new_value.strip()
            if any(tok in s for tok in _FORBIDDEN_RAW_TOKENS) or not _INT_RE.fullmatch(s):
                return None, f"属性 {existing.path} 要求合法整数标量，拒绝非法/注入输入：{new_value!r}"
            return s, None
        return None, f"属性 {existing.path} 要求 Integer，非法输入：{new_value!r}"

    # Real or numeric scalar default
    if isinstance(new_value, bool):
        return None, f"属性 {existing.path} 要求数值标量，禁止传入 Boolean。"
    if isinstance(new_value, (int, float)):
        fval = float(new_value)
        if not math.isfinite(fval):
            return None, f"属性 {existing.path} 数值必须有限（禁止 NaN/Inf）。"
        if isinstance(new_value, int) and tname != "Real" and "." not in existing.raw_expr:
            return str(new_value), None
        s = f"{fval:.6f}".rstrip("0")
        if s.endswith("."):
            s += "0"
        return s, None
    if isinstance(new_value, str):
        s = new_value.strip()
        if any(tok in s for tok in _FORBIDDEN_RAW_TOKENS) or not _REAL_RE.fullmatch(s):
            return None, f"属性 {existing.path} 要求单一数值字面量，拒绝非法/注入输入：{new_value!r}"
        fval = float(s)
        if not math.isfinite(fval):
            return None, f"属性 {existing.path} 数值必须有限：{new_value!r}"
        return s, None
    return None, f"属性 {existing.path} 不支持的标量类型：{type(new_value).__name__}"


def patch_generic_scalars(
    source: str,
    edits: list[GenericPatchEdit] | dict[str, Any],
    *,
    unlock_confirmed: bool = False,
) -> GenericPatchResult:
    """Apply surgical in-place scalar edits to SysML v2 *source* and re-parse."""
    edit_list: list[GenericPatchEdit] = (
        [GenericPatchEdit(path=k, new_value=v) for k, v in edits.items()]
        if isinstance(edits, dict)
        else list(edits)
    )
    if not edit_list:
        return GenericPatchResult(status="error", errors=["未提供任何待修改的标量属性。"])

    try:
        parsed = parse_sysml(source)
    except SysMLSyntaxError as exc:
        return GenericPatchResult(status="error", errors=[f"原始 SysML 语法解析失败：{exc}"])

    clean_src = parsed.source
    ir = extract_generic_ir(parsed)
    if ir.readonly_non_subset:
        return GenericPatchResult(
            status="error",
            errors=["当前模型处于只读非子集模式，禁止原地回写。"] + list(ir.non_subset_reasons),
        )

    resolved: list[tuple[GenericPatchEdit, GenericScalarAttr, str]] = []
    locked_items: list[dict[str, Any]] = []
    errors: list[str] = []

    for ed in edit_list:
        attr = ir.find_scalar(ed.path)
        if attr is None:
            errors.append(f"未找到目标标量属性路径：{ed.path!r}")
            continue
        if attr.value_span is None:
            errors.append(f"属性 {ed.path!r} 缺少 value_span，无法执行原地改数。")
            continue
        if attr.is_default:
            errors.append(f"属性 {ed.path!r} 为 PartDef 继承默认值（未在单机内显式重定义），禁止跨定义误改。")
            continue
        formatted, fmt_err = _validate_and_format_scalar(ed.new_value, attr)
        if fmt_err is not None or formatted is None:
            errors.append(fmt_err or f"属性 {ed.path!r} 标量格式化失败。")
            continue
        if attr.locked and not unlock_confirmed:
            locked_items.append({
                "path": attr.path,
                "lock_source": attr.lock_source or "locked",
                "current_value": attr.raw_expr,
                "requested_value": formatted,
                "message": f"属性 {attr.path} 已标注 @Locked(source={attr.lock_source or 'locked'})，需二次确认解锁。",
            })
        resolved.append((ed, attr, formatted))

    if errors:
        return GenericPatchResult(status="error", errors=errors)
    if locked_items:
        return GenericPatchResult(
            status="locked_confirmation_required",
            locked_items=locked_items,
        )

    # Check overlapping spans
    ordered = sorted(resolved, key=lambda x: x[1].value_span.start_char, reverse=True)  # type: ignore[union-attr]
    for i in range(len(ordered) - 1):
        hi_sp = ordered[i][1].value_span
        lo_sp = ordered[i + 1][1].value_span
        assert hi_sp is not None and lo_sp is not None
        if lo_sp.end_char > hi_sp.start_char:
            return GenericPatchResult(
                status="error",
                errors=[f"检测到重叠的标量修改区间：{ordered[i + 1][0].path} 与 {ordered[i][0].path}"],
            )

    patched = clean_src
    applied: list[dict[str, Any]] = []
    for ed, attr, formatted in ordered:
        sp = attr.value_span
        assert sp is not None
        old_text = patched[sp.start_char : sp.end_char]
        patched = patched[: sp.start_char] + formatted + patched[sp.end_char :]
        applied.append({
            "path": attr.path,
            "old_value": old_text,
            "new_value": formatted,
            "unlocked": bool(attr.locked and unlock_confirmed),
            "line": sp.start_line,
        })

    # Re-parse and re-extract to guarantee syntax & structural invariance (no statement injection)
    try:
        reparsed = parse_sysml(patched)
        new_ir = extract_generic_ir(reparsed)
    except SysMLSyntaxError as exc:
        return GenericPatchResult(
            status="error",
            errors=[f"原地改数后复解析失败（已拒绝回写）：{exc}"],
        )

    if (
        new_ir.part_usage_count != ir.part_usage_count
        or new_ir.feature_value_total != ir.feature_value_total
        or len(new_ir.units) != len(ir.units)
    ):
        return GenericPatchResult(
            status="error",
            errors=["原地改数后检测到 AST 结构数量变化（疑似注入或跨边界损坏），已拒绝回写。"],
        )

    return GenericPatchResult(
        status="ok",
        patched_source=patched,
        parse_mode=reparsed.mode,
        applied=list(reversed(applied)),
        ir=new_ir,
    )


__all__ = ["GenericPatchEdit", "GenericPatchResult", "patch_generic_scalars"]
