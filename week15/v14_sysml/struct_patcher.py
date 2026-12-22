"""Controlled library-restricted structural `.sysml` editor for V14 M3.

Strict guarantees:
1. Only V14 frozen library types are allowed for controlled structural creation/deletion:
   - Parts: ``Wheel``, ``SwingArm``, ``Slider``, ``Payload`` (``Chassis`` is immutable root).
   - Ports: ``MountPort`` on ``Library::Chassis``.
   - Connections: ``RevoluteJoint``, ``PrismaticJoint``, ``FixedJoint``.
   - Requirements: ``Requirement`` (``requirement def`` + usage + ``satisfy`` + optional ``verify``).
   Non-library custom elements are rejected from entering the physical model and remain
   annotated as ``未进入物理模型`` in the SysML layer only.
2. Surgical block insertion & ``SourceSpan`` line-range deletion:
   - Inserts canonical blocks right before enclosing closing braces using existing indentation
     and line endings, preserving all unrelated comments, blank lines, and formatting.
   - Deletes parts, connections, orphan chassis ports, and requirements using exact ANTLR
     parse-tree ``SourceSpan`` ranges in reverse offset order.
3. Safety & cascade protection:
   - Deleting a parent mechanism with mounted child mechanisms/wheels returns a structured
     cascade impact report (``status="cascade_confirmation_required"``) unless ``cascade=True``.
   - Deleting main wheels that would leave an illegal vehicle configuration (< 2 main wheel
     groups when >= 2 existed, or 0 wheels / 0 driven wheels) or deleting ``Chassis`` is
     unconditionally intercepted (``status="illegal_configuration"``).
   - Syncs ``spec_audit.json`` with ZERO numeric duplication and ZERO orphan short names /
     locked keys.
4. Atomic pre/post validation gate: ``parse_sysml -> extract_ir -> validate_ir(audit)``
   (ports, connectivity, acyclicity, doc-no-digits, orphan audit check). Rolls back cleanly
   without touching disk on any failure.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass, field
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from typing import Any

from .extractor import (
    _extract_identification,
    _find_all,
    _find_first,
    _unquote_name,
    extract_ir,
)
from .formatter import (
    _format_connection,
    _format_mechanism,
    _format_payload,
    _format_wheel,
    fmt_bool,
    fmt_doc_body,
    fmt_real,
    fmt_str,
)
from .ir import (
    DEFAULT_WHEEL_INERTIA_EXPR,
    SLIDER_DEFAULTS,
    SWING_ARM_DEFAULTS,
    WHEEL_DEFAULTS,
    ConnectionIR,
    MechanismIR,
    PayloadIR,
    RequirementIR,
    SpecAudit,
    VehicleModelIR,
    WheelGroupIR,
)
from .parser import ParseResult, SourceSpan, SysMLSyntaxError, parse_sysml, span_from_node
from .reserved import LIBRARY_RESERVED_TYPES, check_identifier, check_short_name
from .validator import validate_ir

ALLOWED_STRUCT_PART_TYPES = frozenset({"Wheel", "SwingArm", "Slider", "Payload"})
ALLOWED_STRUCT_CONN_TYPES = frozenset({"RevoluteJoint", "PrismaticJoint", "FixedJoint"})
_DOC_DIGIT_RE = re.compile(r"\d")


@dataclass
class StructPatchResult:
    """Structured outcome of any controlled structural editing operation."""

    status: str  # "ok" | "cascade_confirmation_required" | "locked_confirmation_required" | "illegal_configuration" | "unsupported_library_type" | "validation_failed" | "version_conflict" | "error"
    operation: str = ""
    sysml_text: str | None = None
    audit: dict[str, Any] | None = None
    changes: list[dict[str, Any]] = field(default_factory=list)
    impact: dict[str, Any] = field(default_factory=dict)
    locked_items: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)
    backend_switch_needed: bool = False
    requires_control_rewrite: bool = False
    sysml_sha256: str | None = None
    audit_sha256: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _newline_of(source: str) -> str:
    return "\r\n" if "\r\n" in source else "\n"


def _sha256_text(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", encoding="utf-8", newline="", dir=path.parent, delete=False, suffix=".tmp") as tmp:
        tmp.write(text)
        tmp_path = Path(tmp.name)
    try:
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _clone_audit(audit: dict[str, Any] | SpecAudit | None) -> dict[str, Any] | None:
    if isinstance(audit, SpecAudit):
        return deepcopy(audit.to_dict())
    if isinstance(audit, dict):
        return deepcopy(audit)
    return None


def _all_used_short_names(ir: VehicleModelIR) -> set[str]:
    used = set(ir.all_short_names())
    if ir.payload is not None:
        used.update(ir.payload.equivalent_members)
    for w in ir.wheels:
        used.update(w.equivalent_members)
    for c in ir.connections:
        used.update(c.merged_members)
    return used


def _all_used_ids(ir: VehicleModelIR) -> set[str]:
    used: set[str] = {ir.package_name, ir.chassis.id}
    if ir.payload is not None:
        used.add(ir.payload.id)
    for w in ir.wheels:
        used.add(w.id)
    for m in ir.mechanisms:
        used.add(m.id)
    for c in ir.connections:
        used.add(c.id)
    for r in ir.requirements:
        used.add(r.def_name)
        used.add(r.usage_name)
    for cp in ir.custom_parts:
        if cp.id:
            used.add(cp.id)
    return used


def _next_numbered_short(prefix: str, used: set[str]) -> str:
    max_num = 0
    pat = re.compile(rf"^{re.escape(prefix)}(\d+)$")
    for name in used:
        m = pat.fullmatch(name)
        if m:
            max_num = max(max_num, int(m.group(1)))
    cand = f"{prefix}{max_num + 1}"
    while cand in used:
        max_num += 1
        cand = f"{prefix}{max_num + 1}"
    return cand


def _next_req_short(used: set[str]) -> str:
    idx = 1
    while f"R_CUSTOM_{idx}" in used:
        idx += 1
    return f"R_CUSTOM_{idx}"


def _next_unique_id(base: str, used: set[str]) -> str:
    if base not in used:
        return base
    idx = 2
    while f"{base}{idx}" in used:
        idx += 1
    return f"{base}{idx}"


def _line_indent_at(source: str, char_pos: int) -> str:
    ls = source.rfind("\n", 0, char_pos)
    ls = 0 if ls < 0 else ls + 1
    m = re.match(r"^[ \t]*", source[ls:char_pos])
    return m.group(0) if m else ""


def _reindent_lines(lines: list[str], from_indent: str, to_indent: str) -> list[str]:
    out: list[str] = []
    for ln in lines:
        if not ln:
            out.append("")
        elif ln.startswith(from_indent):
            out.append(to_indent + ln[len(from_indent) :])
        else:
            out.append(to_indent + ln.lstrip(" \t"))
    return out


def _expand_span_to_full_lines(source: str, span: SourceSpan) -> tuple[int, int]:
    """Expand a node span to include leading line indentation and trailing newline if whole-line."""
    start = span.start_char
    end = span.end_char
    ls = source.rfind("\n", 0, start)
    ls = 0 if ls < 0 else ls + 1
    if not source[ls:start].strip():
        start = ls
    # Advance past optional trailing spaces and single newline
    n = len(source)
    p = end
    while p < n and source[p] in (" ", "\t"):
        p += 1
    if p < n and source[p : p + 2] == "\r\n":
        end = p + 2
    elif p < n and source[p] == "\n":
        end = p + 1
    return start, end


def _delete_spans(source: str, spans: list[SourceSpan]) -> str:
    """Delete multiple non-overlapping SourceSpan ranges cleanly in reverse offset order."""
    if not spans:
        return source
    intervals = sorted((_expand_span_to_full_lines(source, sp) for sp in spans), key=lambda x: x[0])
    merged: list[tuple[int, int]] = []
    for s, e in intervals:
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    out = source
    for s, e in reversed(merged):
        out = out[:s] + out[e:]
    # Prevent triple blank lines left behind by adjacent deletions while keeping normal formatting
    nl = _newline_of(source)
    triple = nl * 3
    while triple in out:
        out = out.replace(triple, nl * 2)
    return out


def _find_subpackages(parsed: ParseResult) -> dict[str, Any]:
    top_pkgs = _find_all(parsed.tree, "PackageContext", stop_at=frozenset({"PackageContext"}))
    if not top_pkgs:
        return {}
    root_body = _find_first(top_pkgs[0], "PackageBodyContext")
    out: dict[str, Any] = {}
    for pkg in _find_all(root_body, "PackageContext", stop_at=frozenset({"PackageContext"})):
        _, pname = _extract_identification(pkg)
        if pname:
            out[pname] = pkg
    return out


def _find_part_def_node(parsed: ParseResult, pkg_name: str, def_name: str) -> Any:
    sub = _find_subpackages(parsed)
    pkg = sub.get(pkg_name)
    if pkg is None:
        return None
    body = _find_first(pkg, "PackageBodyContext")
    for pd in _find_all(body, "PartDefinitionContext"):
        _, name = _extract_identification(pd)
        if name == def_name:
            return pd
    return None


def _find_chassis_port_spans(parsed: ParseResult) -> dict[str, SourceSpan]:
    pd = _find_part_def_node(parsed, "Library", "Chassis")
    if pd is None:
        return {}
    body = _find_first(pd, "DefinitionBodyContext")
    spans: dict[str, SourceSpan] = {}
    for pu in _find_all(body, "PortUsageContext", stop_at=frozenset({"PartUsageContext", "PartDefinitionContext"})):
        _, pname = _extract_identification(pu)
        sp = span_from_node(pu)
        if pname and sp is not None:
            spans[pname] = sp
    return spans


def _find_verify_item_spans(parsed: ParseResult) -> dict[str, list[SourceSpan]]:
    sub = _find_subpackages(parsed)
    req_pkg = sub.get("Requirements")
    if req_pkg is None:
        return {}
    rbody = _find_first(req_pkg, "PackageBodyContext")
    out: dict[str, list[SourceSpan]] = {}
    for vdef in _find_all(rbody, "VerificationCaseDefinitionContext"):
        vb = _find_first(vdef, "CaseBodyContext")
        for rvm in _find_all(vb, "RequirementVerificationMemberContext"):
            ref = _find_first(rvm, "OwnedReferenceSubsettingContext")
            sp = span_from_node(rvm)
            if ref is not None and sp is not None:
                req_usage = _unquote_name(ref.getText().split("::")[-1])
                out.setdefault(req_usage, []).append(sp)
    return out


def _insert_before_closing_brace(
    source: str,
    block_span: SourceSpan,
    lines: list[str],
    *,
    default_indent: str,
    existing_child_spans: list[SourceSpan] | None = None,
    leading_blank: bool = False,
) -> str:
    block_text = source[block_span.start_char : block_span.end_char]
    close_rel = block_text.rfind("}")
    if close_rel < 0:
        raise ValueError("无法定位目标定义体的闭合大括号 '}'。")
    close_abs = block_span.start_char + close_rel
    line_start = source.rfind("\n", 0, close_abs)
    line_start = 0 if line_start < 0 else line_start + 1
    nl = _newline_of(source)

    indent = default_indent
    if existing_child_spans:
        indent = _line_indent_at(source, existing_child_spans[-1].start_char) or default_indent
    else:
        close_indent = _line_indent_at(source, close_abs)
        indent = close_indent + "    "

    base_from = re.match(r"^[ \t]*", lines[0]).group(0) if lines else ""
    reindented = _reindent_lines(lines, base_from, indent)
    prefix = nl if leading_blank and not source[:line_start].endswith(nl * 2) else ""
    insertion = prefix + nl.join(reindented) + nl
    return source[:line_start] + insertion + source[line_start:]


def _insert_after_span(
    source: str,
    anchor_span: SourceSpan,
    lines: list[str],
    *,
    default_indent: str,
    leading_blank: bool = False,
) -> str:
    nl = _newline_of(source)
    indent = _line_indent_at(source, anchor_span.start_char) or default_indent
    _, after_end = _expand_span_to_full_lines(source, anchor_span)
    base_from = re.match(r"^[ \t]*", lines[0]).group(0) if lines else ""
    reindented = _reindent_lines(lines, base_from, indent)
    prefix = nl if leading_blank else ""
    insertion = prefix + nl.join(reindented) + nl
    return source[:after_end] + insertion + source[after_end:]


def _validate_and_finalize(
    new_sysml: str,
    new_audit: dict[str, Any] | None,
    *,
    operation: str,
    changes: list[dict[str, Any]],
    impact: dict[str, Any] | None = None,
    allow_planar_symmetry_break: bool = True,
    requires_control_rewrite: bool = True,
) -> StructPatchResult:
    try:
        parsed_new = parse_sysml(new_sysml)
        ir_new = extract_ir(parsed_new)
    except SysMLSyntaxError as exc:
        return StructPatchResult(
            status="validation_failed",
            operation=operation,
            errors=[{"code": "syntax_error", "message": f"结构回写后 SysML 语法解析失败（已原子回滚）：{exc}"}],
        )

    audit_obj = SpecAudit.from_dict(new_audit) if isinstance(new_audit, dict) else None
    val_report = validate_ir(ir_new, audit=audit_obj, strict_doc_no_numbers=True)
    all_errors = [e.to_dict() for e in val_report.errors]
    all_warnings = [w.to_dict() for w in val_report.warnings]

    planar_sym_errors = [e for e in all_errors if e.get("code") == "planar_symmetry_violation"]
    other_errors = [e for e in all_errors if e.get("code") != "planar_symmetry_violation"]
    backend_switch_needed = bool(planar_sym_errors)

    if other_errors or (planar_sym_errors and not allow_planar_symmetry_break):
        return StructPatchResult(
            status="validation_failed",
            operation=operation,
            errors=all_errors,
            warnings=all_warnings,
            impact=impact or {},
            backend_switch_needed=backend_switch_needed,
        )

    if planar_sym_errors and allow_planar_symmetry_break:
        for pe in planar_sym_errors:
            w_copy = dict(pe)
            w_copy["severity"] = "warning"
            all_warnings.append(w_copy)

    audit_bytes = (
        (json.dumps(new_audit, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if new_audit is not None
        else None
    )
    return StructPatchResult(
        status="ok",
        operation=operation,
        sysml_text=new_sysml,
        audit=new_audit,
        changes=changes,
        impact=impact or {},
        errors=[],
        warnings=all_warnings,
        backend_switch_needed=backend_switch_needed,
        requires_control_rewrite=requires_control_rewrite,
        sysml_sha256=_sha256_text(new_sysml),
        audit_sha256=sha256(audit_bytes).hexdigest() if audit_bytes is not None else None,
    )


def _check_initial_editable(sysml_source: str, operation: str) -> tuple[ParseResult | None, VehicleModelIR | None, StructPatchResult | None]:
    try:
        parsed = parse_sysml(sysml_source)
        ir = extract_ir(parsed)
    except SysMLSyntaxError as exc:
        return None, None, StructPatchResult(
            status="error",
            operation=operation,
            errors=[{"code": "source_syntax_error", "message": f"原始 model.sysml 语法错误：{exc}"}],
        )
    if ir.mode != "v14_subset":
        return None, None, StructPatchResult(
            status="error",
            operation=operation,
            errors=[{
                "code": "readonly_non_subset",
                "message": "当前模型处于只读非标准子集模式（含未进入物理模型的自定义结构），不允许受控结构回写。",
            }],
        )
    return parsed, ir, None


def _check_doc_no_digits(doc_text: str, field_label: str) -> list[dict[str, Any]]:
    cleaned = fmt_doc_body(doc_text)
    if not cleaned:
        return [{"code": "empty_doc", "message": f"{field_label}不能为空。"}]
    if _DOC_DIGIT_RE.search(cleaned):
        return [{
            "code": "doc_numeric_drift",
            "message": f"{field_label}（doc）严禁包含数字（收到 {cleaned!r}），防止与数值属性漂移。",
        }]
    return []


def _validate_new_identifier(name: str, role: str, used_ids: set[str], *, check_modelica: bool = True) -> list[dict[str, Any]]:
    errs: list[dict[str, Any]] = []
    for msg in check_identifier(name, role=role, check_modelica=check_modelica):
        errs.append({"code": "invalid_identifier", "message": msg})
    if name in LIBRARY_RESERVED_TYPES:
        errs.append({"code": "reserved_word", "message": f"{role} 标识符 {name!r} 与 V14 库类型冲突，禁止使用。"})
    if name in used_ids:
        errs.append({"code": "duplicate_id", "message": f"{role} 标识符 {name!r} 已存在，禁止重名。"})
    return errs


# ---------------------------------------------------------------------------
# 1. Ports (MountPort on Library::Chassis)
# ---------------------------------------------------------------------------
def add_chassis_port(
    sysml_source: str,
    port_name: str,
    *,
    audit: dict[str, Any] | SpecAudit | None = None,
    allow_planar_symmetry_break: bool = True,
) -> StructPatchResult:
    """Add a ``port <port_name> : MountPort;`` declaration to ``Library::Chassis``."""
    parsed, ir, err_res = _check_initial_editable(sysml_source, "add_port")
    if err_res is not None:
        return err_res
    assert parsed is not None and ir is not None

    pname = str(port_name or "").strip()
    errs: list[dict[str, Any]] = []
    for msg in check_identifier(pname, role="Chassis.port", check_modelica=False):
        errs.append({"code": "invalid_identifier", "message": msg})
    if pname in LIBRARY_RESERVED_TYPES:
        errs.append({"code": "reserved_word", "message": f"端口名 {pname!r} 与库类型冲突。"})
    if pname in ir.chassis.ports:
        errs.append({"code": "duplicate_port", "message": f"Chassis 已存在端口 {pname!r}。"})
    if errs:
        return StructPatchResult(status="validation_failed", operation="add_port", errors=errs)

    chassis_def_span = ir.definition_spans.get("Chassis")
    if chassis_def_span is None:
        return StructPatchResult(
            status="error",
            operation="add_port",
            errors=[{"code": "missing_chassis_def", "message": "无法定位 Library::Chassis 定义体。"}],
        )

    port_spans = list(_find_chassis_port_spans(parsed).values())
    new_sysml = _insert_before_closing_brace(
        sysml_source,
        chassis_def_span,
        [f"            port {pname} : MountPort;"],
        default_indent="            ",
        existing_child_spans=port_spans,
    )
    audit_dict = _clone_audit(audit)
    return _validate_and_finalize(
        new_sysml,
        audit_dict,
        operation="add_port",
        changes=[{"action": "add_port", "owner": ir.chassis.id, "port": pname}],
        allow_planar_symmetry_break=allow_planar_symmetry_break,
        requires_control_rewrite=False,
    )


def delete_chassis_port(
    sysml_source: str,
    port_name: str,
    *,
    audit: dict[str, Any] | SpecAudit | None = None,
    allow_planar_symmetry_break: bool = True,
) -> StructPatchResult:
    """Delete an unused ``MountPort`` from ``Library::Chassis`` by exact ``SourceSpan``."""
    parsed, ir, err_res = _check_initial_editable(sysml_source, "delete_port")
    if err_res is not None:
        return err_res
    assert parsed is not None and ir is not None

    pname = str(port_name or "").strip()
    port_spans = _find_chassis_port_spans(parsed)
    if pname not in port_spans:
        return StructPatchResult(
            status="error",
            operation="delete_port",
            errors=[{"code": "missing_port", "message": f"Chassis 上未找到端口 {pname!r}。"}],
        )

    using_conns = [
        {"short_name": c.short_name, "id": c.id, "target": f"{c.target_part}.{c.target_port}"}
        for c in ir.connections
        if (c.source_part == ir.chassis.id and c.source_port == pname)
        or (c.target_part == ir.chassis.id and c.target_port == pname)
    ]
    if using_conns:
        return StructPatchResult(
            status="illegal_configuration",
            operation="delete_port",
            impact={"port": pname, "referencing_connections": using_conns},
            errors=[{
                "code": "port_in_use",
                "message": f"端口 chassis.{pname} 正被 {len(using_conns)} 条连接使用（{', '.join(c['id'] for c in using_conns)}），禁止直接删除。",
            }],
        )

    new_sysml = _delete_spans(sysml_source, [port_spans[pname]])
    audit_dict = _clone_audit(audit)
    return _validate_and_finalize(
        new_sysml,
        audit_dict,
        operation="delete_port",
        changes=[{"action": "delete_port", "owner": ir.chassis.id, "port": pname}],
        allow_planar_symmetry_break=allow_planar_symmetry_break,
        requires_control_rewrite=False,
    )


# ---------------------------------------------------------------------------
# 2. Parts (Wheel / SwingArm / Slider / Payload)
# ---------------------------------------------------------------------------
def _default_contact_from_ir(ir: VehicleModelIR) -> tuple[float, float, float, float]:
    if ir.wheels:
        w0 = ir.wheels[0]
        return w0.contact_k, w0.contact_c, w0.friction_mu, w0.slip_scale
    return (
        float(WHEEL_DEFAULTS["contactK"]),
        float(WHEEL_DEFAULTS["contactC"]),
        float(WHEEL_DEFAULTS["frictionMu"]),
        float(WHEEL_DEFAULTS["slipScale"]),
    )


def add_part(
    sysml_source: str,
    *,
    part_type: str,
    part_id: str,
    mount: str = "chassis",
    mount_port: str | None = None,
    zh_name: str | None = None,
    short_name: str | None = None,
    conn_short_name: str | None = None,
    conn_id: str | None = None,
    params: dict[str, Any] | None = None,
    audit: dict[str, Any] | SpecAudit | None = None,
    allow_planar_symmetry_break: bool = True,
) -> StructPatchResult:
    """Insert a controlled V14 frozen library part + parent port + standard joint connection."""
    parsed, ir, err_res = _check_initial_editable(sysml_source, "add_part")
    if err_res is not None:
        return err_res
    assert parsed is not None and ir is not None

    ptype = str(part_type or "").strip()
    if ptype == "Chassis":
        return StructPatchResult(
            status="illegal_configuration",
            operation="add_part",
            errors=[{"code": "duplicate_chassis", "message": "整车仅允许存在唯一主车架 Chassis，禁止重复新增。"}],
        )
    if ptype not in ALLOWED_STRUCT_PART_TYPES:
        return StructPatchResult(
            status="unsupported_library_type",
            operation="add_part",
            errors=[{
                "code": "unsupported_library_type",
                "message": (
                    f"类型 {ptype!r} 不在 V14 冻结物理元件库白名单 {sorted(ALLOWED_STRUCT_PART_TYPES)} 中。"
                    "受控物理增删仅开放冻结库类型；非库自定义元素仅可留在 SysML 架构层并标注「未进入物理模型」，不进入 Modelica 装配。"
                ),
            }],
        )

    if ptype == "Payload" and ir.payload is not None:
        return StructPatchResult(
            status="illegal_configuration",
            operation="add_part",
            errors=[{"code": "duplicate_payload", "message": f"模型已存在载荷部件 {ir.payload.id!r}，禁止重复添加。"}],
        )

    pid = str(part_id or "").strip()
    used_ids = _all_used_ids(ir)
    used_shorts = _all_used_short_names(ir)

    errs = _validate_new_identifier(pid, ptype, used_ids, check_modelica=True)
    if errs:
        return StructPatchResult(status="validation_failed", operation="add_part", errors=errs)

    pshort = str(short_name).strip() if short_name else _next_numbered_short("P", used_shorts)
    short_errs = [{"code": "invalid_short_name", "message": m} for m in check_short_name(pshort, role=ptype)]
    if pshort in used_shorts:
        short_errs.append({"code": "duplicate_short_name", "message": f"部件短名 <{pshort}> 已存在。"})
    if short_errs:
        return StructPatchResult(status="validation_failed", operation="add_part", errors=short_errs)

    cshort = str(conn_short_name).strip() if conn_short_name else _next_numbered_short("J", used_shorts | {pshort})
    cshort_errs = [{"code": "invalid_short_name", "message": m} for m in check_short_name(cshort, role="Connection")]
    if cshort in used_shorts or cshort == pshort:
        cshort_errs.append({"code": "duplicate_short_name", "message": f"连接短名 <{cshort}> 已存在。"})
    if cshort_errs:
        return StructPatchResult(status="validation_failed", operation="add_part", errors=cshort_errs)

    # Resolve mount target
    mount_raw = str(mount or ir.chassis.id).strip()
    if mount_raw in ("chassis", ir.chassis.id, ir.chassis.short_name):
        mount_part = ir.chassis.id
        mount_kind = "Chassis"
    else:
        mech_match = next((m for m in ir.mechanisms if mount_raw in (m.id, m.short_name)), None)
        if mech_match is None:
            return StructPatchResult(
                status="validation_failed",
                operation="add_part",
                errors=[{
                    "code": "invalid_mount",
                    "message": f"父挂载点 {mount_raw!r} 不存在或不可作为父挂载体（仅允许挂载到 chassis 或已有 SwingArm/Slider 机构）。",
                }],
            )
        if ptype == "Payload":
            return StructPatchResult(
                status="validation_failed",
                operation="add_part",
                errors=[{"code": "invalid_mount", "message": "Payload 仅允许固连挂载于 chassis。"}],
            )
        mount_part = mech_match.id
        mount_kind = mech_match.kind

    # Determine parent port & whether we must add a MountPort to Library::Chassis
    add_new_chassis_port = False
    if mount_kind == "Chassis":
        src_port = str(mount_port).strip() if mount_port else _next_unique_id(f"{pid}Mount", set(ir.chassis.ports))
        p_errs = [{"code": "invalid_identifier", "message": m} for m in check_identifier(src_port, role="Chassis.port", check_modelica=False)]
        if src_port in LIBRARY_RESERVED_TYPES:
            p_errs.append({"code": "reserved_word", "message": f"安装端口名 {src_port!r} 与库类型冲突。"})
        if p_errs:
            return StructPatchResult(status="validation_failed", operation="add_part", errors=p_errs)
        add_new_chassis_port = src_port not in ir.chassis.ports
    else:
        src_port = "tip"

    # Standard child port, joint type, default connection id & Chinese name
    p = dict(params or {})
    if ptype == "Wheel":
        tgt_port = "hub"
        joint_type = "RevoluteJoint"
        default_cid = _next_unique_id(f"{pid}Axle", used_ids | {pid})
        role_val = str(p.get("role") or ("auxiliary" if len([w for w in ir.wheels if w.role == "main"]) >= 2 else "main")).strip()
        default_zh = "辅助轮组" if role_val == "auxiliary" else "主轮组"
    elif ptype == "SwingArm":
        tgt_port = "base"
        joint_type = "RevoluteJoint"
        default_cid = _next_unique_id(f"{pid}Pivot", used_ids | {pid})
        default_zh = "转动摆臂机构"
    elif ptype == "Slider":
        tgt_port = "base"
        joint_type = "PrismaticJoint"
        default_cid = _next_unique_id(f"{pid}Slide", used_ids | {pid})
        default_zh = "直线伸缩机构"
    else:
        tgt_port = "base"
        joint_type = "FixedJoint"
        default_cid = _next_unique_id(f"{pid}Fix", used_ids | {pid})
        default_zh = "任务载荷"

    cid = str(conn_id).strip() if conn_id else default_cid
    cid_errs = _validate_new_identifier(cid, "Connection", used_ids | {pid}, check_modelica=False)
    if cid_errs:
        return StructPatchResult(status="validation_failed", operation="add_part", errors=cid_errs)

    zh = fmt_doc_body(str(zh_name if zh_name is not None else default_zh))
    doc_errs = _check_doc_no_digits(zh, "部件中文名/说明")
    if doc_errs:
        return StructPatchResult(status="validation_failed", operation="add_part", errors=doc_errs)

    # Construct typed IR object & format canonical SysML block
    audit_dict = _clone_audit(audit)
    part_lines: list[str]
    eq_count = 1
    if ptype == "Wheel":
        ck_def, cc_def, mu_def, slip_def = _default_contact_from_ir(ir)
        driven = bool(p.get("driven", False if role_val == "auxiliary" else True))
        if isinstance(p.get("driven"), str):
            driven = p["driven"].strip().lower() == "true"
        radius = float(p.get("radius", 0.08 if role_val == "auxiliary" else 0.15))
        wheel_mass = float(p.get("wheelMass", 0.8 if role_val == "auxiliary" else 2.0))
        dx = float(p.get("dx", 0.55 if mount_kind == "Chassis" else 0.0))
        dz = float(p.get("dz", 0.05 if (mount_kind == "Chassis" and role_val == "auxiliary") else 0.0))
        default_tlim = 12.0 if (driven and role_val == "auxiliary") else (30.0 if driven else 0.0)
        torque_limit = float(p.get("torqueLimit", default_tlim))
        if not driven and "torqueLimit" not in p:
            torque_limit = 0.0
        eq_count = int(p.get("equivalentCount", 2))
        eq_note = str(p.get("equivalentNote", f"左右等效 x{eq_count}" if eq_count > 1 else ""))
        wi_overridden = "wheelInertia" in p and p["wheelInertia"] is not None
        wi_val = float(p["wheelInertia"]) if wi_overridden else (0.5 * wheel_mass * (radius ** 2))
        w_ir = WheelGroupIR(
            short_name=pshort,
            id=pid,
            zh_name=zh,
            mount=mount_part,
            dx=dx,
            dz=dz,
            radius=radius,
            wheel_mass=wheel_mass,
            wheel_inertia=wi_val,
            wheel_inertia_expr=DEFAULT_WHEEL_INERTIA_EXPR,
            wheel_inertia_overridden=wi_overridden,
            driven=driven,
            torque_limit=torque_limit,
            bearing_damping=float(p.get("bearingDamping", WHEEL_DEFAULTS["bearingDamping"])),
            initial_rel_omega=float(p.get("initialRelOmega", WHEEL_DEFAULTS["initialRelOmega"])),
            contact_k=float(p.get("contactK", ck_def)),
            contact_c=float(p.get("contactC", cc_def)),
            friction_mu=float(p.get("frictionMu", mu_def)),
            slip_scale=float(p.get("slipScale", slip_def)),
            equivalent_count=eq_count,
            equivalent_members=[pshort],
            equivalent_note=eq_note,
            role=role_val,
        )
        part_lines = _format_wheel(w_ir)
        if audit_dict is not None:
            audit_dict.setdefault("part_audit", {})[pshort] = {
                "id": pid,
                "original_names": [zh],
                "bases": ["通过 V14 受控结构编辑新增的冻结库轮组部件。"],
            }
            audit_dict.setdefault("wheel_audit", {})[pshort] = {
                "id": pid,
                "equivalent_members": [pshort],
                "equivalent_note": eq_note or "单轮",
                "wheel_inertia_mode": "override" if wi_overridden else "formula_default",
                "per_wheel_torque_derivation": {
                    "source_category": "AI 推算",
                    "formula": "torqueLimit / equivalent_count",
                    "unit": "N·m/轮",
                    "note": "单轮额定扭矩由 model.sysml 轮组总扭矩上限除以等效轮数推算，审计文件不重复存储数值。",
                },
            }
    elif ptype == "SwingArm":
        arm_dx = float(p.get("armDx", 0.18))
        arm_dz = float(p.get("armDz", 0.0))
        m_ir = MechanismIR(
            short_name=pshort,
            id=pid,
            zh_name=zh,
            kind="SwingArm",
            mount=mount_part,
            dx=float(p.get("dx", 0.30 if mount_kind == "Chassis" else 0.0)),
            dz=float(p.get("dz", 0.04 if mount_kind == "Chassis" else 0.0)),
            arm_dx=arm_dx,
            arm_dz=arm_dz,
            phi_min_deg=float(p.get("phiMinDeg", -25.0)),
            phi_max_deg=float(p.get("phiMaxDeg", 35.0)),
            phi_init_deg=float(p.get("phiInitDeg", 0.0)),
            w_init=float(p.get("wInit", SWING_ARM_DEFAULTS["wInit"])),
            arm_mass=float(p.get("armMass", 1.5)),
            arm_inertia=float(p.get("armInertia", SWING_ARM_DEFAULTS["armInertia"])),
            arm_cm_dx=float(p.get("armCmDx", 0.5 * arm_dx)),
            arm_cm_dz=float(p.get("armCmDz", 0.5 * arm_dz)),
            arm_cm_dx_overridden="armCmDx" in p and p["armCmDx"] is not None,
            arm_cm_dz_overridden="armCmDz" in p and p["armCmDz"] is not None,
            max_torque=float(p.get("maxTorque", 35.0)),
            max_omega=float(p.get("maxOmega", 1.2)),
            kp=float(p["kp"]) if "kp" in p and p["kp"] is not None else SWING_ARM_DEFAULTS["kp"],
            kw=float(p["kw"]) if "kw" in p and p["kw"] is not None else SWING_ARM_DEFAULTS["kw"],
            joint_damping=float(p.get("jointDamping", SWING_ARM_DEFAULTS["jointDamping"])),
            stop_stiffness=float(p.get("stopStiffness", SWING_ARM_DEFAULTS["stopStiffness"])),
            stop_damping=float(p.get("stopDamping", SWING_ARM_DEFAULTS["stopDamping"])),
        )
        part_lines = _format_mechanism(m_ir)
        ctrl_mode = str(p.get("controlMode") or "位置伺服")
        strategy = str(p.get("actionStrategy") or "由控制区段按接触与俯仰闭环调节摆臂角度。")
        if audit_dict is not None:
            audit_dict.setdefault("part_audit", {})[pshort] = {
                "id": pid,
                "original_name": zh,
                "basis": "通过 V14 受控结构编辑新增的冻结库转动摆臂机构。",
            }
            audit_dict.setdefault("mechanism_audit", {})[pshort] = {
                "id": pid,
                "kind": "SwingArm",
                "control_mode": ctrl_mode,
                "action_strategy": strategy,
            }
    elif ptype == "Slider":
        m_ir = MechanismIR(
            short_name=pshort,
            id=pid,
            zh_name=zh,
            kind="Slider",
            mount=mount_part,
            dx=float(p.get("dx", 0.0)),
            dz=float(p.get("dz", 0.0)),
            axis_x=float(p.get("axisX", 1.0)),
            axis_z=float(p.get("axisZ", 0.0)),
            s_min=float(p.get("sMin", 0.0)),
            s_max=float(p.get("sMax", 0.1)),
            s_init=float(p.get("sInit", 0.0)),
            v_init=float(p.get("vInit", SLIDER_DEFAULTS["vInit"])),
            slider_mass=float(p.get("sliderMass", 1.0)),
            slider_inertia=float(p.get("sliderInertia", SLIDER_DEFAULTS["sliderInertia"])),
            slider_cm_x=float(p.get("sliderCmX", SLIDER_DEFAULTS["sliderCmX"])),
            slider_cm_z=float(p.get("sliderCmZ", SLIDER_DEFAULTS["sliderCmZ"])),
            max_force=float(p.get("maxForce", 250.0)),
            max_speed=float(p.get("maxSpeed", 0.12)),
            kp=float(p["kp"]) if "kp" in p and p["kp"] is not None else SLIDER_DEFAULTS["kp"],
            kv=float(p["kv"]) if "kv" in p and p["kv"] is not None else SLIDER_DEFAULTS["kv"],
            joint_damping=float(p.get("jointDamping", SLIDER_DEFAULTS["jointDamping"])),
            stop_stiffness=float(p.get("stopStiffness", SLIDER_DEFAULTS["stopStiffness"])),
            stop_damping=float(p.get("stopDamping", SLIDER_DEFAULTS["stopDamping"])),
        )
        part_lines = _format_mechanism(m_ir)
        ctrl_mode = str(p.get("controlMode") or "位置伺服")
        strategy = str(p.get("actionStrategy") or "由控制区段按地形与姿态闭环调节伸缩位移。")
        if audit_dict is not None:
            audit_dict.setdefault("part_audit", {})[pshort] = {
                "id": pid,
                "original_name": zh,
                "basis": "通过 V14 受控结构编辑新增的冻结库直线伸缩机构。",
            }
            audit_dict.setdefault("mechanism_audit", {})[pshort] = {
                "id": pid,
                "kind": "Slider",
                "control_mode": ctrl_mode,
                "action_strategy": strategy,
            }
    else:
        # Payload
        pl_ir = PayloadIR(
            short_name=pshort,
            id=pid,
            zh_name=zh,
            equivalent_note="已并入车身质量",
            equivalent_members=[pshort],
            equivalent_count=1,
        )
        part_lines = _format_payload(pl_ir)
        if audit_dict is not None:
            audit_dict.setdefault("part_audit", {})[pshort] = {
                "id": pid,
                "original_name": zh,
                "basis": "通过 V14 受控结构编辑新增的载荷部件（质量并入车身）。",
            }

    conn_ir = ConnectionIR(
        short_name=cshort,
        id=cid,
        joint_type=joint_type,
        source_part=mount_part,
        source_port=src_port,
        target_part=pid,
        target_port=tgt_port,
        merged_members=[cshort],
    )
    conn_lines = _format_connection(conn_ir)
    if audit_dict is not None:
        audit_dict.setdefault("connection_audit", {})[cshort] = {
            "id": cid,
            "joint_type": joint_type,
            "merged_members": [cshort],
            "bases": [f"通过 V14 受控结构编辑自动补齐的标准关节连接（{mount_part}.{src_port} -> {pid}.{tgt_port}）。"],
        }

    # Perform surgical insertions in bottom-up (or re-parsed) order so spans stay exact
    cur_text = sysml_source

    # Step 1: Insert Chassis MountPort if needed
    if add_new_chassis_port:
        chassis_def_span = ir.definition_spans.get("Chassis")
        if chassis_def_span is None:
            return StructPatchResult(
                status="error",
                operation="add_part",
                errors=[{"code": "missing_chassis_def", "message": "无法定位 Library::Chassis 定义体以补齐安装端口。"}],
            )
        port_spans = list(_find_chassis_port_spans(parsed).values())
        cur_text = _insert_before_closing_brace(
            cur_text,
            chassis_def_span,
            [f"            port {src_port} : MountPort;"],
            default_indent="            ",
            existing_child_spans=port_spans,
        )
        parsed = parse_sysml(cur_text)
        ir = extract_ir(parsed)

    # Step 2: Insert part usage block after last part usage in ClimbingVehicle (before connections)
    veh_def_span = ir.definition_spans.get("ClimbingVehicle")
    if veh_def_span is None:
        return StructPatchResult(
            status="error",
            operation="add_part",
            errors=[{"code": "missing_vehicle_def", "message": "无法定位 Vehicle::ClimbingVehicle 定义体。"}],
        )
    part_spans: list[SourceSpan] = [sp for sp in [ir.chassis.span, ir.payload.span if ir.payload else None] if sp is not None]
    part_spans.extend(w.span for w in ir.wheels if w.span is not None)
    part_spans.extend(m.span for m in ir.mechanisms if m.span is not None)
    part_spans.sort(key=lambda sp: sp.end_char)

    if part_spans:
        cur_text = _insert_after_span(cur_text, part_spans[-1], part_lines, default_indent="            ")
    else:
        cur_text = _insert_before_closing_brace(cur_text, veh_def_span, part_lines, default_indent="            ")

    # Re-parse so ClimbingVehicle & connection spans reflect the inserted part
    parsed = parse_sysml(cur_text)
    ir = extract_ir(parsed)
    veh_def_span = ir.definition_spans.get("ClimbingVehicle")
    assert veh_def_span is not None
    conn_spans = [c.span for c in ir.connections if c.span is not None]
    cur_text = _insert_before_closing_brace(
        cur_text,
        veh_def_span,
        conn_lines,
        default_indent="            ",
        existing_child_spans=conn_spans,
        leading_blank=(len(conn_spans) == 0),
    )

    changes = [
        {
            "action": "add_part",
            "part_type": ptype,
            "part_id": pid,
            "short_name": pshort,
            "zh_name": zh,
            "mount": f"{mount_part}.{src_port}",
            "connection_id": cid,
            "connection_short_name": cshort,
            "joint_type": joint_type,
            "added_chassis_port": src_port if add_new_chassis_port else None,
        }
    ]
    return _validate_and_finalize(
        cur_text,
        audit_dict,
        operation="add_part",
        changes=changes,
        impact={
            "added_part": {"id": pid, "short_name": pshort, "type": ptype},
            "added_connection": {"id": cid, "short_name": cshort, "joint_type": joint_type},
            "added_chassis_port": src_port if add_new_chassis_port else None,
        },
        allow_planar_symmetry_break=allow_planar_symmetry_break,
        requires_control_rewrite=(ptype != "Payload"),
    )


def _resolve_part_target(ir: VehicleModelIR, target: str) -> tuple[str, str, str] | None:
    """Resolve *target* (id / short_name / ``part:<id>``) to ``(part_id, short_name, part_type)``."""
    t = str(target or "").strip()
    if t.startswith("part:"):
        t = t[5:]
    if t in (ir.chassis.id, ir.chassis.short_name, "chassis"):
        return ir.chassis.id, ir.chassis.short_name, "Chassis"
    if ir.payload is not None and t in (ir.payload.id, ir.payload.short_name):
        return ir.payload.id, ir.payload.short_name, "Payload"
    for w in ir.wheels:
        if t in (w.id, w.short_name):
            return w.id, w.short_name, "Wheel"
    for m in ir.mechanisms:
        if t in (m.id, m.short_name):
            return m.id, m.short_name, m.kind
    return None


def _compute_delete_part_impact(
    ir: VehicleModelIR,
    target_id: str,
    audit_dict: dict[str, Any] | None,
) -> dict[str, Any]:
    """Compute exact cascade tree, affected connections, orphan Chassis ports, and audit keys."""
    part_info: dict[str, dict[str, Any]] = {
        ir.chassis.id: {"id": ir.chassis.id, "short_name": ir.chassis.short_name, "type": "Chassis", "zh_name": ir.chassis.zh_name, "span": ir.chassis.span, "locked_attrs": ir.chassis.locked_attrs},
    }
    if ir.payload is not None:
        part_info[ir.payload.id] = {"id": ir.payload.id, "short_name": ir.payload.short_name, "type": "Payload", "zh_name": ir.payload.zh_name, "span": ir.payload.span, "locked_attrs": {}}
    for w in ir.wheels:
        part_info[w.id] = {"id": w.id, "short_name": w.short_name, "type": "Wheel", "zh_name": w.zh_name, "span": w.span, "locked_attrs": w.locked_attrs, "role": w.role, "driven": w.driven}
    for m in ir.mechanisms:
        part_info[m.id] = {"id": m.id, "short_name": m.short_name, "type": m.kind, "zh_name": m.zh_name, "span": m.span, "locked_attrs": m.locked_attrs}

    # Build parent -> children adjacency from both mount fields and connections
    children_map: dict[str, list[str]] = {}
    for w in ir.wheels:
        children_map.setdefault(w.mount, []).append(w.id)
    for m in ir.mechanisms:
        children_map.setdefault(m.mount, []).append(m.id)
    for c in ir.connections:
        if c.source_part != c.target_part and c.target_part != ir.chassis.id:
            if c.target_part not in children_map.get(c.source_part, []):
                children_map.setdefault(c.source_part, []).append(c.target_part)

    deleted_order: list[str] = [target_id]
    deleted_set: set[str] = {target_id}
    idx = 0
    while idx < len(deleted_order):
        cur = deleted_order[idx]
        idx += 1
        for child_id in children_map.get(cur, []):
            if child_id not in deleted_set and child_id != ir.chassis.id:
                deleted_set.add(child_id)
                deleted_order.append(child_id)

    dependent_parts = [
        {
            "id": pid,
            "short_name": part_info[pid]["short_name"],
            "type": part_info[pid]["type"],
            "zh_name": part_info[pid]["zh_name"],
        }
        for pid in deleted_order[1:]
        if pid in part_info
    ]

    affected_conns = [
        c for c in ir.connections
        if c.source_part in deleted_set or c.target_part in deleted_set
    ]
    surviving_conns = [
        c for c in ir.connections
        if c.source_part not in deleted_set and c.target_part not in deleted_set
    ]
    surviving_chassis_ports: set[str] = set()
    for c in surviving_conns:
        if c.source_part == ir.chassis.id:
            surviving_chassis_ports.add(c.source_port)
        if c.target_part == ir.chassis.id:
            surviving_chassis_ports.add(c.target_port)

    orphan_chassis_ports: list[str] = []
    for c in affected_conns:
        if c.source_part == ir.chassis.id and c.source_port not in surviving_chassis_ports and c.source_port not in orphan_chassis_ports:
            orphan_chassis_ports.append(c.source_port)
        if c.target_part == ir.chassis.id and c.target_port not in surviving_chassis_ports and c.target_port not in orphan_chassis_ports:
            orphan_chassis_ports.append(c.target_port)

    # Check locked attributes & audit keys to remove
    locked_items: list[dict[str, Any]] = []
    audit_locked = (audit_dict or {}).get("locked_keys", {}) if isinstance(audit_dict, dict) else {}
    for pid in deleted_order:
        info = part_info.get(pid)
        if not info:
            continue
        for attr, lsrc in (info.get("locked_attrs") or {}).items():
            path = f"{pid}.{attr}"
            locked_items.append({"path": path, "part_id": pid, "lock_source": lsrc or "user"})
        for lkey in list(audit_locked.keys()):
            if lkey.startswith(f"{pid}.") and not any(li["path"] == lkey for li in locked_items):
                locked_items.append({
                    "path": lkey,
                    "part_id": pid,
                    "lock_source": str((audit_locked.get(lkey) or {}).get("source", "user")),
                })

    deleted_shorts = [part_info[pid]["short_name"] for pid in deleted_order if pid in part_info and part_info[pid]["short_name"]]
    deleted_conn_shorts = [c.short_name for c in affected_conns if c.short_name]

    # Remaining wheels check for illegal vehicle configuration
    orig_main_count = sum(1 for w in ir.wheels if w.role == "main")
    orig_driven_count = sum(1 for w in ir.wheels if w.driven)
    rem_wheels = [w for w in ir.wheels if w.id not in deleted_set]
    rem_main_count = sum(1 for w in rem_wheels if w.role == "main")
    rem_driven_count = sum(1 for w in rem_wheels if w.driven)

    illegal_reasons: list[str] = []
    if target_id == ir.chassis.id:
        illegal_reasons.append("车架 Chassis 是整车唯一主基准体，禁止删除。")
    elif len(rem_wheels) < 1:
        illegal_reasons.append("删除后整车将无任何轮组，构型非法。")
    elif orig_main_count >= 2 and rem_main_count < 2:
        illegal_reasons.append(
            f"禁止删除主轮导致整车剩余主轮组不足 2 组（原主轮={orig_main_count}，删后仅剩 {rem_main_count} 组）。"
        )
    elif orig_driven_count >= 1 and rem_driven_count < 1:
        illegal_reasons.append("删除后整车将无任何主动驱动轮组，构型非法。")

    return {
        "target_part": {
            "id": target_id,
            "short_name": part_info[target_id]["short_name"],
            "type": part_info[target_id]["type"],
            "zh_name": part_info[target_id]["zh_name"],
        },
        "all_deleted_part_ids": deleted_order,
        "dependent_parts": dependent_parts,
        "affected_connections": [
            {
                "id": c.id,
                "short_name": c.short_name,
                "joint_type": c.joint_type,
                "endpoints": f"{c.source_part}.{c.source_port} -> {c.target_part}.{c.target_port}",
            }
            for c in affected_conns
        ],
        "orphan_chassis_ports": orphan_chassis_ports,
        "audit_short_names_to_remove": deleted_shorts + deleted_conn_shorts,
        "locked_keys_to_remove": [li["path"] for li in locked_items],
        "locked_items": locked_items,
        "illegal_reasons": illegal_reasons,
        "_spans_parts": [part_info[pid]["span"] for pid in deleted_order if pid in part_info and part_info[pid]["span"] is not None],
        "_spans_conns": [c.span for c in affected_conns if c.span is not None],
        "_deleted_part_shorts": deleted_shorts,
        "_deleted_conn_shorts": deleted_conn_shorts,
    }


def _public_impact(raw_impact: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in raw_impact.items() if not k.startswith("_")}


def preview_delete_part(
    sysml_source: str,
    target: str,
    *,
    audit: dict[str, Any] | SpecAudit | None = None,
) -> StructPatchResult:
    """Dry-run impact analysis for deleting *target* part (zero mutation)."""
    parsed, ir, err_res = _check_initial_editable(sysml_source, "preview_delete_part")
    if err_res is not None:
        return err_res
    assert parsed is not None and ir is not None

    resolved = _resolve_part_target(ir, target)
    if resolved is None:
        return StructPatchResult(
            status="error",
            operation="preview_delete_part",
            errors=[{"code": "missing_part", "message": f"未在当前模型中找到部件：{target!r}"}],
        )
    pid, _, _ = resolved
    audit_dict = _clone_audit(audit)
    raw_imp = _compute_delete_part_impact(ir, pid, audit_dict)
    pub_imp = _public_impact(raw_imp)
    if raw_imp["illegal_reasons"]:
        return StructPatchResult(
            status="illegal_configuration",
            operation="preview_delete_part",
            impact=pub_imp,
            errors=[{"code": "illegal_configuration", "message": m} for m in raw_imp["illegal_reasons"]],
        )
    return StructPatchResult(
        status="ok",
        operation="preview_delete_part",
        impact=pub_imp,
        locked_items=raw_imp["locked_items"],
    )


def delete_part(
    sysml_source: str,
    target: str,
    *,
    cascade: bool = False,
    unlock_confirmed: bool = False,
    audit: dict[str, Any] | SpecAudit | None = None,
    allow_planar_symmetry_break: bool = True,
) -> StructPatchResult:
    """Delete a library part by exact ``SourceSpan`` with cascade, orphan-port, and audit cleanup."""
    parsed, ir, err_res = _check_initial_editable(sysml_source, "delete_part")
    if err_res is not None:
        return err_res
    assert parsed is not None and ir is not None

    resolved = _resolve_part_target(ir, target)
    if resolved is None:
        return StructPatchResult(
            status="error",
            operation="delete_part",
            errors=[{"code": "missing_part", "message": f"未在当前模型中找到待删除部件：{target!r}"}],
        )
    pid, pshort, ptype = resolved
    audit_dict = _clone_audit(audit)
    raw_imp = _compute_delete_part_impact(ir, pid, audit_dict)
    pub_imp = _public_impact(raw_imp)

    if raw_imp["illegal_reasons"]:
        return StructPatchResult(
            status="illegal_configuration",
            operation="delete_part",
            impact=pub_imp,
            errors=[{"code": "illegal_configuration", "message": m} for m in raw_imp["illegal_reasons"]],
        )

    if raw_imp["dependent_parts"] and not cascade:
        dep_names = ", ".join(f"{d['id']}({d['type']})" for d in raw_imp["dependent_parts"])
        return StructPatchResult(
            status="cascade_confirmation_required",
            operation="delete_part",
            impact=pub_imp,
            locked_items=raw_imp["locked_items"],
            errors=[{
                "code": "cascade_confirmation_required",
                "message": f"删除部件 {pid!r} 会导致其下游挂载部件悬空（{dep_names}），请确认级联删除或改挂后再执行。",
            }],
        )

    if raw_imp["locked_items"] and not unlock_confirmed:
        return StructPatchResult(
            status="locked_confirmation_required",
            operation="delete_part",
            impact=pub_imp,
            locked_items=raw_imp["locked_items"],
            errors=[{
                "code": "locked_confirmation_required",
                "message": f"待删除部件包含用户锁定属性（{', '.join(li['path'] for li in raw_imp['locked_items'])}），请确认解锁后删除。",
            }],
        )

    # Collect exact SourceSpans to delete: parts + connections + orphan chassis ports
    chassis_port_spans = _find_chassis_port_spans(parsed)
    spans_to_delete: list[SourceSpan] = []
    spans_to_delete.extend(raw_imp["_spans_parts"])
    spans_to_delete.extend(raw_imp["_spans_conns"])
    for op in raw_imp["orphan_chassis_ports"]:
        if op in chassis_port_spans:
            spans_to_delete.append(chassis_port_spans[op])

    new_sysml = _delete_spans(sysml_source, spans_to_delete)

    # Clean spec_audit.json so ZERO orphan short names or locked keys remain
    if audit_dict is not None:
        for sk in raw_imp["_deleted_part_shorts"]:
            for bucket in ("part_audit", "wheel_audit", "mechanism_audit"):
                if isinstance(audit_dict.get(bucket), dict):
                    audit_dict[bucket].pop(sk, None)
        for ck in raw_imp["_deleted_conn_shorts"]:
            if isinstance(audit_dict.get("connection_audit"), dict):
                audit_dict["connection_audit"].pop(ck, None)
        if isinstance(audit_dict.get("locked_keys"), dict):
            for lk in raw_imp["locked_keys_to_remove"]:
                audit_dict["locked_keys"].pop(lk, None)

    changes = [
        {
            "action": "delete_part",
            "deleted_parts": raw_imp["all_deleted_part_ids"],
            "deleted_connections": [c["id"] for c in raw_imp["affected_connections"]],
            "removed_orphan_ports": list(raw_imp["orphan_chassis_ports"]),
            "removed_audit_keys": list(raw_imp["audit_short_names_to_remove"]),
        }
    ]
    return _validate_and_finalize(
        new_sysml,
        audit_dict,
        operation="delete_part",
        changes=changes,
        impact=pub_imp,
        allow_planar_symmetry_break=allow_planar_symmetry_break,
        requires_control_rewrite=(ptype != "Payload" or bool(raw_imp["dependent_parts"])),
    )


# ---------------------------------------------------------------------------
# 3. Connections (RevoluteJoint / PrismaticJoint / FixedJoint)
# ---------------------------------------------------------------------------
def add_connection(
    sysml_source: str,
    *,
    joint_type: str,
    source_part: str,
    source_port: str,
    target_part: str,
    target_port: str,
    conn_id: str | None = None,
    short_name: str | None = None,
    replace_existing: bool = False,
    auto_add_chassis_port: bool = True,
    audit: dict[str, Any] | SpecAudit | None = None,
    allow_planar_symmetry_break: bool = True,
) -> StructPatchResult:
    """Add (or atomically rewire via ``replace_existing=True``) a typed joint connection."""
    parsed, ir, err_res = _check_initial_editable(sysml_source, "add_connection")
    if err_res is not None:
        return err_res
    assert parsed is not None and ir is not None

    jtype = str(joint_type or "").strip()
    if jtype not in ALLOWED_STRUCT_CONN_TYPES:
        return StructPatchResult(
            status="unsupported_library_type",
            operation="add_connection",
            errors=[{"code": "unsupported_library_type", "message": f"连接类型 {jtype!r} 不在冻结库 {sorted(ALLOWED_STRUCT_CONN_TYPES)} 中。"}],
        )

    src_resolved = _resolve_part_target(ir, source_part)
    tgt_resolved = _resolve_part_target(ir, target_part)
    if src_resolved is None:
        return StructPatchResult(
            status="validation_failed",
            operation="add_connection",
            errors=[{"code": "missing_part", "message": f"源部件 {source_part!r} 不存在。"}],
        )
    if tgt_resolved is None:
        return StructPatchResult(
            status="validation_failed",
            operation="add_connection",
            errors=[{"code": "missing_part", "message": f"目标部件 {target_part!r} 不存在。"}],
        )
    src_id, _, src_type = src_resolved
    tgt_id, _, tgt_type = tgt_resolved
    sport = str(source_port or "").strip()
    tport = str(target_port or "").strip()

    if src_id == tgt_id:
        return StructPatchResult(
            status="validation_failed",
            operation="add_connection",
            errors=[{"code": "self_connection", "message": f"连接不能自连到同一部件 {src_id!r}。"}],
        )
    if tgt_type == "Chassis":
        return StructPatchResult(
            status="validation_failed",
            operation="add_connection",
            errors=[{"code": "invalid_target", "message": "Chassis 是根基准体，不能作为连接目标子部件。"}],
        )

    existing_tgt_conns = [c for c in ir.connections if c.target_part == tgt_id]
    if existing_tgt_conns and not replace_existing:
        return StructPatchResult(
            status="validation_failed",
            operation="add_connection",
            errors=[{
                "code": "duplicate_parent_connection",
                "message": f"部件 {tgt_id!r} 已由连接 {existing_tgt_conns[0].id!r} 挂载；如需改挂请启用 replace_existing=True。",
            }],
        )

    used_shorts = _all_used_short_names(ir)
    used_ids = _all_used_ids(ir)
    if replace_existing:
        for ec in existing_tgt_conns:
            used_shorts.discard(ec.short_name)
            used_ids.discard(ec.id)

    cshort = str(short_name).strip() if short_name else _next_numbered_short("J", used_shorts)
    if cshort in used_shorts:
        return StructPatchResult(
            status="validation_failed",
            operation="add_connection",
            errors=[{"code": "duplicate_short_name", "message": f"连接短名 <{cshort}> 已存在。"}],
        )
    short_errs = [{"code": "invalid_short_name", "message": m} for m in check_short_name(cshort, role="Connection")]
    if short_errs:
        return StructPatchResult(status="validation_failed", operation="add_connection", errors=short_errs)

    cid = str(conn_id).strip() if conn_id else _next_unique_id(f"{tgt_id}Joint", used_ids)
    cid_errs = _validate_new_identifier(cid, "Connection", used_ids, check_modelica=False)
    if cid_errs:
        return StructPatchResult(status="validation_failed", operation="add_connection", errors=cid_errs)

    audit_dict = _clone_audit(audit)
    cur_text = sysml_source

    # Remove replaced connections (+ any now-orphan chassis ports) first
    removed_ports: list[str] = []
    if replace_existing and existing_tgt_conns:
        spans_del: list[SourceSpan] = [c.span for c in existing_tgt_conns if c.span is not None]
        surviving = [c for c in ir.connections if c not in existing_tgt_conns]
        surviving_ports = {
            c.source_port for c in surviving if c.source_part == ir.chassis.id
        } | {
            c.target_port for c in surviving if c.target_part == ir.chassis.id
        }
        if src_id == ir.chassis.id:
            surviving_ports.add(sport)
        cport_spans = _find_chassis_port_spans(parsed)
        for ec in existing_tgt_conns:
            if ec.source_part == ir.chassis.id and ec.source_port not in surviving_ports and ec.source_port in cport_spans:
                spans_del.append(cport_spans[ec.source_port])
                removed_ports.append(ec.source_port)
            if audit_dict is not None and isinstance(audit_dict.get("connection_audit"), dict):
                audit_dict["connection_audit"].pop(ec.short_name, None)
        cur_text = _delete_spans(cur_text, spans_del)
        parsed = parse_sysml(cur_text)
        ir = extract_ir(parsed)

    # Auto-add missing Chassis MountPort if requested
    added_chassis_port = None
    if src_type == "Chassis" and sport not in ir.chassis.ports and auto_add_chassis_port:
        p_errs = [{"code": "invalid_identifier", "message": m} for m in check_identifier(sport, role="Chassis.port", check_modelica=False)]
        if p_errs:
            return StructPatchResult(status="validation_failed", operation="add_connection", errors=p_errs)
        chassis_def_span = ir.definition_spans.get("Chassis")
        if chassis_def_span is not None:
            cur_text = _insert_before_closing_brace(
                cur_text,
                chassis_def_span,
                [f"            port {sport} : MountPort;"],
                default_indent="            ",
                existing_child_spans=list(_find_chassis_port_spans(parsed).values()),
            )
            added_chassis_port = sport
            parsed = parse_sysml(cur_text)
            ir = extract_ir(parsed)

    veh_def_span = ir.definition_spans.get("ClimbingVehicle")
    if veh_def_span is None:
        return StructPatchResult(
            status="error",
            operation="add_connection",
            errors=[{"code": "missing_vehicle_def", "message": "无法定位 Vehicle::ClimbingVehicle 定义体。"}],
        )

    conn_ir = ConnectionIR(
        short_name=cshort,
        id=cid,
        joint_type=jtype,
        source_part=src_id,
        source_port=sport,
        target_part=tgt_id,
        target_port=tport,
        merged_members=[cshort],
    )
    conn_lines = _format_connection(conn_ir)
    conn_spans = [c.span for c in ir.connections if c.span is not None]
    cur_text = _insert_before_closing_brace(
        cur_text,
        veh_def_span,
        conn_lines,
        default_indent="            ",
        existing_child_spans=conn_spans,
        leading_blank=(len(conn_spans) == 0),
    )

    if audit_dict is not None:
        audit_dict.setdefault("connection_audit", {})[cshort] = {
            "id": cid,
            "joint_type": jtype,
            "merged_members": [cshort],
            "bases": [f"通过 V14 受控结构编辑建立的关节连接（{src_id}.{sport} -> {tgt_id}.{tport}）。"],
        }

    return _validate_and_finalize(
        cur_text,
        audit_dict,
        operation="add_connection",
        changes=[{
            "action": "add_connection",
            "id": cid,
            "short_name": cshort,
            "joint_type": jtype,
            "source": f"{src_id}.{sport}",
            "target": f"{tgt_id}.{tport}",
            "replaced": [c.id for c in existing_tgt_conns] if replace_existing else [],
            "added_chassis_port": added_chassis_port,
            "removed_orphan_ports": removed_ports,
        }],
        allow_planar_symmetry_break=allow_planar_symmetry_break,
        requires_control_rewrite=True,
    )


def delete_connection(
    sysml_source: str,
    target: str,
    *,
    cleanup_orphan_port: bool = True,
    audit: dict[str, Any] | SpecAudit | None = None,
    allow_planar_symmetry_break: bool = True,
) -> StructPatchResult:
    """Delete a connection by exact ``SourceSpan``. Atomically rolls back if it leaves a floating part."""
    parsed, ir, err_res = _check_initial_editable(sysml_source, "delete_connection")
    if err_res is not None:
        return err_res
    assert parsed is not None and ir is not None

    t = str(target or "").strip()
    if t.startswith("conn:"):
        t = t[5:]
    conn = next((c for c in ir.connections if t in (c.id, c.short_name)), None)
    if conn is None or conn.span is None:
        return StructPatchResult(
            status="error",
            operation="delete_connection",
            errors=[{"code": "missing_connection", "message": f"未找到连接：{target!r}"}],
        )

    spans_to_del: list[SourceSpan] = [conn.span]
    removed_ports: list[str] = []
    if cleanup_orphan_port and conn.source_part == ir.chassis.id:
        still_used = any(
            (c is not conn) and (
                (c.source_part == ir.chassis.id and c.source_port == conn.source_port)
                or (c.target_part == ir.chassis.id and c.target_port == conn.source_port)
            )
            for c in ir.connections
        )
        if not still_used:
            p_spans = _find_chassis_port_spans(parsed)
            if conn.source_port in p_spans:
                spans_to_del.append(p_spans[conn.source_port])
                removed_ports.append(conn.source_port)

    new_sysml = _delete_spans(sysml_source, spans_to_del)
    audit_dict = _clone_audit(audit)
    if audit_dict is not None and isinstance(audit_dict.get("connection_audit"), dict):
        audit_dict["connection_audit"].pop(conn.short_name, None)

    return _validate_and_finalize(
        new_sysml,
        audit_dict,
        operation="delete_connection",
        changes=[{
            "action": "delete_connection",
            "id": conn.id,
            "short_name": conn.short_name,
            "removed_orphan_ports": removed_ports,
        }],
        allow_planar_symmetry_break=allow_planar_symmetry_break,
        requires_control_rewrite=True,
    )


# ---------------------------------------------------------------------------
# 4. Requirements (Requirement def + usage + satisfy + optional verify)
# ---------------------------------------------------------------------------
def add_requirement(
    sysml_source: str,
    *,
    def_name: str,
    doc: str,
    short_name: str | None = None,
    usage_name: str | None = None,
    judge_metric_key: str = "",
    judge_unit_scale: float = 1.0,
    auto_verifiable: bool = False,
    metric_attr_name: str | None = None,
    constraint_expr: str | None = None,
    audit: dict[str, Any] | SpecAudit | None = None,
    allow_planar_symmetry_break: bool = True,
) -> StructPatchResult:
    """Insert a requirement definition, usage, ``satisfy``, and (if auto-verifiable) ``verify``."""
    parsed, ir, err_res = _check_initial_editable(sysml_source, "add_requirement")
    if err_res is not None:
        return err_res
    assert parsed is not None and ir is not None

    dname = str(def_name or "").strip()
    used_ids = _all_used_ids(ir)
    used_shorts = _all_used_short_names(ir)
    errs = _validate_new_identifier(dname, "RequirementDef", used_ids, check_modelica=False)
    rshort = str(short_name).strip() if short_name else _next_req_short(used_shorts)
    for m in check_short_name(rshort, role="Requirement"):
        errs.append({"code": "invalid_short_name", "message": m})
    if rshort in used_shorts:
        errs.append({"code": "duplicate_short_name", "message": f"需求短名 <{rshort}> 已存在。"})

    default_usage = f"{dname[0].lower()}{dname[1:]}Req" if dname else "customReq"
    uname = str(usage_name).strip() if usage_name else _next_unique_id(default_usage, used_ids | {dname})
    errs.extend(_validate_new_identifier(uname, "RequirementUsage", used_ids | {dname}, check_modelica=False))
    errs.extend(_check_doc_no_digits(str(doc or ""), "需求说明"))

    if not math.isfinite(float(judge_unit_scale)) or float(judge_unit_scale) <= 0.0:
        errs.append({"code": "physical_range", "message": "judge_unit_scale 须为正有限实数。"})

    if metric_attr_name:
        for m in check_identifier(str(metric_attr_name).strip(), role="Requirement.attribute", check_modelica=False):
            errs.append({"code": "invalid_identifier", "message": m})

    if errs:
        return StructPatchResult(status="validation_failed", operation="add_requirement", errors=errs)

    req_pkg_span = ir.package_spans.get("Requirements")
    if req_pkg_span is None:
        return StructPatchResult(
            status="error",
            operation="add_requirement",
            errors=[{"code": "missing_requirements_pkg", "message": "无法定位 Requirements 包。"}],
        )

    cleaned_doc = fmt_doc_body(str(doc))
    req_def_lines = [
        f"        requirement def <{rshort}> {dname} {{",
        f"            doc /* {cleaned_doc} */",
        (
            f"            @JudgeBinding {{ metricKey = {fmt_str(str(judge_metric_key or ''))}; "
            f"unitScale = {fmt_real(float(judge_unit_scale))}; autoVerifiable = {fmt_bool(bool(auto_verifiable))}; }}"
        ),
        "            subject vehicle : ClimbingVehicle;",
    ]
    if metric_attr_name:
        req_def_lines.append(f"            attribute {str(metric_attr_name).strip()} : Real;")
    if constraint_expr and str(constraint_expr).strip():
        req_def_lines.append(f"            require constraint {{ {str(constraint_expr).strip()} }}")
    req_def_lines.append("        }")

    cur_text = sysml_source
    # 1. Insert requirement def after last existing requirement def (or before `part vehicle` / closing brace)
    req_def_spans = [r.span for r in ir.requirements if r.span is not None]
    if req_def_spans:
        cur_text = _insert_after_span(cur_text, req_def_spans[-1], req_def_lines, default_indent="        ")
    else:
        cur_text = _insert_before_closing_brace(cur_text, req_pkg_span, req_def_lines, default_indent="        ")

    # Re-parse and insert usage + satisfy
    parsed = parse_sysml(cur_text)
    ir = extract_ir(parsed)
    req_pkg_span = ir.package_spans.get("Requirements")
    assert req_pkg_span is not None

    usage_spans = [r.usage_span for r in ir.requirements if r.usage_span is not None]
    if usage_spans:
        cur_text = _insert_after_span(
            cur_text,
            usage_spans[-1],
            [f"        requirement {uname} : {dname};"],
            default_indent="        ",
        )
    else:
        cur_text = _insert_before_closing_brace(
            cur_text,
            req_pkg_span,
            ["        part vehicle : ClimbingVehicle;", f"        requirement {uname} : {dname};"],
            default_indent="        ",
            leading_blank=True,
        )

    parsed = parse_sysml(cur_text)
    ir = extract_ir(parsed)
    req_pkg_span = ir.package_spans.get("Requirements")
    assert req_pkg_span is not None

    sat_spans = [r.satisfy_span for r in ir.requirements if r.satisfy_span is not None]
    if sat_spans:
        cur_text = _insert_after_span(
            cur_text,
            sat_spans[-1],
            [f"        satisfy {uname} by vehicle;"],
            default_indent="        ",
        )
    else:
        cur_text = _insert_before_closing_brace(
            cur_text,
            req_pkg_span,
            [f"        satisfy {uname} by vehicle;"],
            default_indent="        ",
        )

    # Optionally insert `verify <uname>;` inside SimulationJudge objective when auto_verifiable=True
    if auto_verifiable:
        parsed = parse_sysml(cur_text)
        ir = extract_ir(parsed)
        if ir.verifications and ir.verifications[0].span is not None:
            v_items = _find_verify_item_spans(parsed)
            flat_v_spans = sorted((sp for sps in v_items.values() for sp in sps), key=lambda s: s.end_char)
            if flat_v_spans:
                cur_text = _insert_after_span(
                    cur_text,
                    flat_v_spans[-1],
                    [f"                verify {uname};"],
                    default_indent="                ",
                )

    audit_dict = _clone_audit(audit)
    return _validate_and_finalize(
        cur_text,
        audit_dict,
        operation="add_requirement",
        changes=[{
            "action": "add_requirement",
            "short_name": rshort,
            "def_name": dname,
            "usage_name": uname,
            "auto_verifiable": bool(auto_verifiable),
        }],
        allow_planar_symmetry_break=allow_planar_symmetry_break,
        requires_control_rewrite=False,
    )


def delete_requirement(
    sysml_source: str,
    target: str,
    *,
    unlock_confirmed: bool = False,
    audit: dict[str, Any] | SpecAudit | None = None,
    allow_planar_symmetry_break: bool = True,
) -> StructPatchResult:
    """Delete a requirement def, its usage, ``satisfy``, and ``verify`` lines by exact ``SourceSpan``."""
    parsed, ir, err_res = _check_initial_editable(sysml_source, "delete_requirement")
    if err_res is not None:
        return err_res
    assert parsed is not None and ir is not None

    t = str(target or "").strip()
    if t.startswith("req:"):
        t = t[4:]
    elif t.startswith("requirement:"):
        t = t[12:]
    req = next((r for r in ir.requirements if t in (r.short_name, r.def_name, r.usage_name)), None)
    if req is None or req.span is None:
        return StructPatchResult(
            status="error",
            operation="delete_requirement",
            errors=[{"code": "missing_requirement", "message": f"未找到待删除需求：{target!r}"}],
        )

    audit_dict = _clone_audit(audit)
    audit_locked = (audit_dict or {}).get("locked_keys", {}) if isinstance(audit_dict, dict) else {}
    locked_items: list[dict[str, Any]] = []
    for attr, lsrc in req.locked_attrs.items():
        locked_items.append({"path": f"{req.short_name}.{attr}", "lock_source": lsrc or "user"})
    for lkey in list(audit_locked.keys()):
        if lkey == req.short_name or lkey.startswith(f"{req.short_name}."):
            if not any(li["path"] == lkey for li in locked_items):
                locked_items.append({"path": lkey, "lock_source": str((audit_locked.get(lkey) or {}).get("source", "user"))})
    if locked_items and not unlock_confirmed:
        return StructPatchResult(
            status="locked_confirmation_required",
            operation="delete_requirement",
            locked_items=locked_items,
            errors=[{"code": "locked_confirmation_required", "message": f"需求 {req.short_name} 包含用户锁定项，请确认解锁后删除。"}],
        )

    spans_to_del: list[SourceSpan] = [req.span]
    if req.usage_span is not None:
        spans_to_del.append(req.usage_span)
    if req.satisfy_span is not None:
        spans_to_del.append(req.satisfy_span)
    v_spans = _find_verify_item_spans(parsed).get(req.usage_name, [])
    spans_to_del.extend(v_spans)

    new_sysml = _delete_spans(sysml_source, spans_to_del)
    if audit_dict is not None and isinstance(audit_dict.get("locked_keys"), dict):
        for li in locked_items:
            audit_dict["locked_keys"].pop(li["path"], None)

    return _validate_and_finalize(
        new_sysml,
        audit_dict,
        operation="delete_requirement",
        changes=[{
            "action": "delete_requirement",
            "short_name": req.short_name,
            "def_name": req.def_name,
            "usage_name": req.usage_name,
            "removed_verify_count": len(v_spans),
        }],
        allow_planar_symmetry_break=allow_planar_symmetry_break,
        requires_control_rewrite=False,
    )


# ---------------------------------------------------------------------------
# 5. Project-level atomic wrapper with optimistic version concurrency check
# ---------------------------------------------------------------------------
def apply_struct_op_to_project(
    project_dir: Path | str,
    op_fn,
    *,
    expected_sysml_sha256: str | None = None,
    **kwargs: Any,
) -> StructPatchResult:
    """Atomically execute a structural patch function against ``project_dir``."""
    pdir = Path(project_dir)
    sysml_path = pdir / "model.sysml"
    audit_path = pdir / "spec_audit.json"
    if not sysml_path.is_file():
        return StructPatchResult(
            status="error",
            errors=[{"code": "missing_sysml", "message": f"未找到 {sysml_path}"}],
        )
    raw_bytes = sysml_path.read_bytes()
    cur_sha = sha256(raw_bytes).hexdigest()
    if expected_sysml_sha256 and expected_sysml_sha256 != cur_sha:
        return StructPatchResult(
            status="version_conflict",
            errors=[{
                "code": "version_conflict",
                "message": f"乐观版本冲突（期望 {expected_sysml_sha256[:12]}，磁盘当前 {cur_sha[:12]}），已拒绝写入。",
            }],
        )
    sysml_text = raw_bytes.decode("utf-8-sig")
    audit_dict = json.loads(audit_path.read_text(encoding="utf-8")) if audit_path.is_file() else None
    res: StructPatchResult = op_fn(sysml_text, audit=audit_dict, **kwargs)
    if res.status != "ok" or res.sysml_text is None:
        return res
    if res.audit is not None and audit_path.is_file():
        _atomic_write_text(audit_path, json.dumps(res.audit, ensure_ascii=False, indent=2) + "\n")
    _atomic_write_text(sysml_path, res.sysml_text)
    return res


__all__ = [
    "ALLOWED_STRUCT_CONN_TYPES",
    "ALLOWED_STRUCT_PART_TYPES",
    "StructPatchResult",
    "add_chassis_port",
    "add_connection",
    "add_part",
    "add_requirement",
    "apply_struct_op_to_project",
    "delete_chassis_port",
    "delete_connection",
    "delete_part",
    "delete_requirement",
    "preview_delete_part",
]
