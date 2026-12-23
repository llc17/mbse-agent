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
from .generic_validator import ValidationReport, validate_generic_ir
from .parser import SysMLSyntaxError, parse_sysml

_INT_RE = re.compile(r"^[+-]?\d+$")
_REAL_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
_FORBIDDEN_RAW_TOKENS = (";", "{", "}", "\n", "\r", "/*", "*/", "//")
_PATCHED_ORIGIN_BLOCK = '@Origin { level = "user"; refId = "patched"; }'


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
    provenance_changes: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    ir: GenericSystemIR | None = None
    validation: ValidationReport | None = None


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
        if (
            isinstance(new_value, int)
            and tname != "Real"
            and "." not in existing.raw_expr
            and "e" not in existing.raw_expr.lower()
        ):
            return str(new_value), None
        if fval == 0.0:
            return "0.0", None
        s = f"{fval:.12g}"
        if "." not in s and "e" not in s.lower():
            s += ".0"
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


def _plan_provenance_downgrade(
    clean_src: str,
    attr: GenericScalarAttr,
    *,
    unlocked: bool,
) -> tuple[tuple[int, int, str] | None, int, dict[str, Any] | None]:
    """Downgrade non-user ``@Origin`` or unlocked ``@Locked`` attributes to ``user/patched``.

    Returns ``(optional_span_replacement, expected_feature_value_delta, change_record)``.
    """
    orig_lvl = (attr.origin_level or "").strip()
    orig_ref = (attr.origin_ref or "").strip()
    needs_downgrade = (bool(orig_lvl) and orig_lvl.lower() != "user") or unlocked
    if not needs_downgrade:
        return None, 0, None

    reason = "unlocked_locked_attr" if unlocked and not orig_lvl else "downgraded_from_origin"
    record = {
        "path": attr.path,
        "previous_origin_level": orig_lvl or (f"locked:{attr.lock_source or 'locked'}" if attr.locked else ""),
        "previous_origin_ref": orig_ref,
        "new_origin_level": "user",
        "new_origin_ref": "patched",
        "reason": reason,
    }

    if attr.origin_meta_span is not None:
        orig_fv = 2 if attr.origin_has_ref_id else 1
        return (
            (attr.origin_meta_span.start_char, attr.origin_meta_span.end_char, _PATCHED_ORIGIN_BLOCK),
            2 - orig_fv,
            record,
        )

    if attr.body_span is not None:
        body_text = clean_src[attr.body_span.start_char : attr.body_span.end_char]
        close_idx = body_text.rfind("}")
        if close_idx != -1:
            insert_pos = attr.body_span.start_char + close_idx
            prefix = "" if (insert_pos > 0 and clean_src[insert_pos - 1].isspace()) else " "
            return ((insert_pos, insert_pos, f"{prefix}{_PATCHED_ORIGIN_BLOCK} "), 2, record)

    if attr.attr_span is not None and attr.attr_span.end_char > 0:
        end_pos = attr.attr_span.end_char
        if clean_src[end_pos - 1] == ";":
            return ((end_pos - 1, end_pos, f" {{ {_PATCHED_ORIGIN_BLOCK} }}"), 2, record)

    return None, 0, record


def patch_generic_scalars(
    source: str,
    edits: list[GenericPatchEdit] | dict[str, Any],
    *,
    unlock_confirmed: bool = False,
    validate: bool = True,
) -> GenericPatchResult:
    """Apply surgical in-place scalar edits to SysML v2 *source*, downgrade provenance, and re-parse."""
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

    # Build unified non-overlapping text replacements (scalar value + provenance anti-pollution)
    replacements: list[tuple[int, int, str, str]] = []  # (start, end, new_text, label)
    provenance_changes: list[dict[str, Any]] = []
    applied_by_path: dict[str, dict[str, Any]] = {}
    expected_fv_delta = 0

    for ed, attr, formatted in resolved:
        sp = attr.value_span
        assert sp is not None
        unlocked = bool(attr.locked and unlock_confirmed)
        prov_edit, fv_delta, prov_rec = _plan_provenance_downgrade(clean_src, attr, unlocked=unlocked)
        expected_fv_delta += fv_delta
        if prov_rec is not None:
            provenance_changes.append(prov_rec)
        if prov_edit is not None:
            replacements.append((prov_edit[0], prov_edit[1], prov_edit[2], f"{attr.path}:origin"))
        replacements.append((sp.start_char, sp.end_char, formatted, attr.path))
        applied_by_path[attr.path] = {
            "path": attr.path,
            "old_value": clean_src[sp.start_char : sp.end_char],
            "new_value": formatted,
            "unlocked": unlocked,
            "line": sp.start_line,
            "provenance_change": prov_rec,
        }

    replacements.sort(key=lambda r: (r[0], r[1]), reverse=True)
    for i in range(len(replacements) - 1):
        hi_s, _hi_e, _hi_t, hi_lbl = replacements[i]
        lo_s, lo_e, _lo_t, lo_lbl = replacements[i + 1]
        if lo_e > hi_s or (lo_s == hi_s and lo_e == hi_s):
            return GenericPatchResult(
                status="error",
                errors=[f"检测到重叠的标量修改区间：{lo_lbl} 与 {hi_lbl}"],
            )

    patched = clean_src
    for start_c, end_c, new_txt, _lbl in replacements:
        patched = patched[:start_c] + new_txt + patched[end_c:]

    # Re-parse and re-extract to guarantee syntax, SLL mode, and structural invariance
    try:
        reparsed = parse_sysml(patched)
        new_ir = extract_generic_ir(reparsed)
    except SysMLSyntaxError as exc:
        return GenericPatchResult(
            status="error",
            errors=[f"原地改数后复解析失败（已拒绝回写）：{exc}"],
        )

    if reparsed.mode != "SLL":
        return GenericPatchResult(
            status="error",
            parse_mode=reparsed.mode,
            errors=[f"原地改数后复解析退化为 {reparsed.mode}（要求 SLL 快路径），已拒绝回写。"],
        )

    if (
        new_ir.part_usage_count != ir.part_usage_count
        or new_ir.feature_value_total != ir.feature_value_total + expected_fv_delta
        or len(new_ir.units) != len(ir.units)
        or len(list(new_ir.iter_all_units())) != len(list(ir.iter_all_units()))
    ):
        return GenericPatchResult(
            status="error",
            parse_mode=reparsed.mode,
            errors=["原地改数后检测到 AST 结构数量变化（疑似注入或跨边界损坏），已拒绝回写。"],
        )

    val_report: ValidationReport | None = None
    if validate:
        val_report = validate_generic_ir(new_ir)
        if not val_report.ok:
            return GenericPatchResult(
                status="error",
                parse_mode=reparsed.mode,
                errors=[f"原地改数后语义校验失败：{e.code} {e.message}" for e in val_report.errors],
                ir=new_ir,
                validation=val_report,
            )

    ordered_applied = [applied_by_path[attr.path] for _ed, attr, _fmt in resolved]
    return GenericPatchResult(
        status="ok",
        patched_source=patched,
        parse_mode=reparsed.mode,
        applied=ordered_applied,
        provenance_changes=provenance_changes,
        ir=new_ir,
        validation=val_report,
    )


__all__ = ["GenericPatchEdit", "GenericPatchResult", "patch_generic_scalars"]
