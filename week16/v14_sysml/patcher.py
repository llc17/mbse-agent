"""Surgical numeric & documentation in-place patcher for V14 ``model.sysml``.

Guarantees:
1. Uses exact ``value_span`` character offsets from ``parser.py`` / ``extractor.py`` to
   replace scalar RHS literals in-place, preserving 100% of comments, blank lines,
   indentation, and surrounding formatting.
2. Enforces ``@Locked`` protection: modifying any locked attribute without
   ``unlock_confirmed=True`` returns ``status="locked_confirmation_required"`` and leaves
   files untouched. When unlocked, strips ``@Locked { ... }`` cleanly and removes the
   corresponding entry from ``spec_audit.json``.
3. Atomic pre/post validation gate: ``parse_sysml -> extract_ir -> validate_ir(audit)``
   (including ``doc`` no-numeric-drift and orphan audit key checks). Never writes dirty
   files to disk on failure.
4. Produces structured change diffs with ``deviates_from_v1`` flags when a ``v1``
   baseline is supplied.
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

from .extractor import extract_ir
from .formatter import fmt_bool, fmt_doc_body, fmt_int, fmt_real, fmt_str
from .ir import (
    CHASSIS_DEFAULTS,
    SLIDER_DEFAULTS,
    SWING_ARM_DEFAULTS,
    WHEEL_DEFAULTS,
    ScalarAttrSpan,
    SpecAudit,
    VehicleModelIR,
)
from .parser import SourceSpan, SysMLSyntaxError, parse_sysml
from .validator import validate_ir

# Attribute type registry so literals are formatted with exact SysML v2 types
_INT_ATTRS = frozenset({"stepCount"})
_BOOL_ATTRS = frozenset({"driven"})
_STR_ATTRS = frozenset({"role", "terrainType", "solverName"})

# Known writable scalar attributes per entity kind
_CHASSIS_ATTRS: dict[str, str] = {
    "bodyMass": "body_mass",
    "pitchInertia": "pitch_inertia",
    "initialBodyX": "initial_body_x",
    "initialBodyZ": "initial_body_z",
    "initialPitch": "initial_pitch",
    "initialVx": "initial_vx",
    "initialVz": "initial_vz",
    "initialPitchRate": "initial_pitch_rate",
    "bodyDamping": "body_damping",
    "pitchDamping": "pitch_damping",
    "speedTarget": "speed_target",
    "speedScale": "speed_scale",
}

_WHEEL_ATTRS: dict[str, str] = {
    "dx": "dx",
    "dz": "dz",
    "radius": "radius",
    "wheelMass": "wheel_mass",
    "wheelInertia": "wheel_inertia",
    "driven": "driven",
    "torqueLimit": "torque_limit",
    "bearingDamping": "bearing_damping",
    "initialRelOmega": "initial_rel_omega",
    "contactK": "contact_k",
    "contactC": "contact_c",
    "frictionMu": "friction_mu",
    "slipScale": "slip_scale",
    "role": "role",
}

_SWING_ARM_ATTRS: dict[str, str] = {
    "dx": "dx",
    "dz": "dz",
    "armDx": "arm_dx",
    "armDz": "arm_dz",
    "phiMinDeg": "phi_min_deg",
    "phiMaxDeg": "phi_max_deg",
    "phiInitDeg": "phi_init_deg",
    "wInit": "w_init",
    "armMass": "arm_mass",
    "armInertia": "arm_inertia",
    "armCmDx": "arm_cm_dx",
    "armCmDz": "arm_cm_dz",
    "maxTorque": "max_torque",
    "maxOmega": "max_omega",
    "kp": "kp",
    "kw": "kw",
    "jointDamping": "joint_damping",
    "stopStiffness": "stop_stiffness",
    "stopDamping": "stop_damping",
}

_SLIDER_ATTRS: dict[str, str] = {
    "dx": "dx",
    "dz": "dz",
    "axisX": "axis_x",
    "axisZ": "axis_z",
    "sMin": "s_min",
    "sMax": "s_max",
    "sInit": "s_init",
    "vInit": "v_init",
    "sliderMass": "slider_mass",
    "sliderInertia": "slider_inertia",
    "sliderCmX": "slider_cm_x",
    "sliderCmZ": "slider_cm_z",
    "maxForce": "max_force",
    "maxSpeed": "max_speed",
    "kp": "kp",
    "kv": "kv",
    "jointDamping": "joint_damping",
    "stopStiffness": "stop_stiffness",
    "stopDamping": "stop_damping",
}

_TERRAIN_ATTRS: dict[str, str] = {
    "gravity": "gravity",
    "terrainType": "terrain_type",
    "stepCount": "step_count",
    "stepRise": "step_rise",
    "stepRun": "step_run",
    "stepDrop": "step_drop",
    "firstRiserX": "first_riser_x",
    "firstDropX": "first_drop_x",
    "landingRun": "landing_run",
    "flatZ": "flat_z",
    "lastRise19": "last_rise_19",
    "lastRise20": "last_rise_20",
    "gap19": "gap_19",
    "gap20": "gap_20",
    "downEntryX": "down_entry_x",
}

_SOLVER_ATTRS: dict[str, str] = {
    "solverName": "solver_name",
    "stopTime": "stop_time",
    "outputInterval": "output_interval",
    "maxStep": "max_step",
    "tolerance": "tolerance",
}


class LockedAttributeError(ValueError):
    """Raised when attempting to modify a ``@Locked`` attribute without confirmation."""

    def __init__(self, path: str, lock_source: str = "user") -> None:
        super().__init__(f"属性 {path} 已被用户锁定（@Locked source={lock_source!r}），须经二次确认解锁后方可修改。")
        self.path = path
        self.lock_source = lock_source


@dataclass
class PatchEdit:
    """One requested edit to a scalar attribute or ``doc`` comment."""

    kind: str  # "attribute" | "doc"
    target: str  # e.g. "frontPair.wheelMass", "chassis.speedTarget", "frontPair" (for doc), or full sysml_id
    value: Any

    @classmethod
    def attribute(cls, target: str, value: Any) -> "PatchEdit":
        return cls(kind="attribute", target=target, value=value)

    @classmethod
    def doc(cls, target: str, value: str) -> "PatchEdit":
        return cls(kind="doc", target=target, value=value)


@dataclass
class PatchChange:
    """Structured record of one applied edit."""

    kind: str  # "attribute" | "doc"
    path: str  # canonical path, e.g. "frontPair.wheelMass" or "part:frontPair"
    old_value: Any
    new_value: Any
    was_locked: bool = False
    unlocked: bool = False
    inserted: bool = False
    deviates_from_v1: bool = False
    v1_value: Any = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PatchResult:
    """Outcome of a single or batch patch operation."""

    status: str  # "ok" | "locked_confirmation_required" | "validation_failed" | "error"
    sysml_text: str | None = None
    audit: dict[str, Any] | None = None
    changes: list[PatchChange] = field(default_factory=list)
    locked_items: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)
    backend_switch_needed: bool = False
    deviations_from_v1: list[dict[str, Any]] = field(default_factory=list)
    sysml_sha256: str | None = None
    audit_sha256: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "changes": [c.to_dict() for c in self.changes],
            "locked_items": list(self.locked_items),
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "backend_switch_needed": self.backend_switch_needed,
            "deviations_from_v1": list(self.deviations_from_v1),
            "sysml_sha256": self.sysml_sha256,
            "audit_sha256": self.audit_sha256,
        }


def _normalize_attr_target(raw_target: str) -> tuple[str, str]:
    """Normalize a canonical path or full ``sysml_id`` into ``(owner_id, attr_name)``."""
    t = raw_target.strip()
    if t.startswith("attr:"):
        t = t[5:]
    if "::" in t:
        t = t.split("::")[-1]
    parts = [p for p in t.split(".") if p]
    if len(parts) == 3 and parts[0] in ("wheel", "mechanism", "requirement", "part"):
        owner, attr = parts[1], parts[2]
    elif len(parts) == 2:
        owner, attr = parts[0], parts[1]
    else:
        raise ValueError(f"无法解析属性路径：{raw_target!r}（期望如 'frontPair.wheelMass' 或完整 sysml_id）")
    if owner == "terrain":
        owner = "environment"
    return owner, attr


def _normalize_doc_target(raw_target: str, ir: VehicleModelIR) -> tuple[str, SourceSpan | None, str]:
    """Resolve a doc target to ``(raw_all_docs_owner, container_span, current_doc)``."""
    t = raw_target.strip()
    if "::" in t:
        tail = t.split("::")[-1]
    else:
        tail = t
    if tail in ("package", "root", ir.package_name):
        return f"package:{ir.package_name}", ir.package_spans.get("root"), ir.doc
    if tail.startswith("part:"):
        tail = tail[5:]
    elif tail.startswith("requirement:"):
        tail = tail[12:]
    elif tail.startswith("req:"):
        tail = tail[4:]
    elif tail.startswith("pkg:"):
        tail = tail[4:]
    if tail in (ir.chassis.id, ir.chassis.short_name, "chassis"):
        return f"part:{ir.chassis.id}", ir.chassis.span, ir.chassis.zh_name
    if ir.payload is not None and tail in (ir.payload.id, ir.payload.short_name, "payload"):
        return f"part:{ir.payload.id}", ir.payload.span, ir.payload.zh_name
    for w in ir.wheels:
        if tail in (w.id, w.short_name):
            return f"part:{w.id}", w.span, w.zh_name
    for m in ir.mechanisms:
        if tail in (m.id, m.short_name):
            return f"part:{m.id}", m.span, m.zh_name
    for r in ir.requirements:
        if tail in (r.short_name, r.def_name, r.usage_name):
            return f"requirement:{r.short_name or r.def_name}", r.span, r.doc
    raise ValueError(f"未找到可编辑中文名/说明的目标对象：{raw_target!r}")


def _resolve_owner(ir: VehicleModelIR, owner: str) -> tuple[str, Any, dict[str, str]]:
    """Return ``(canonical_owner_id, entity_obj, attr_to_field_map)``."""
    if owner in (ir.chassis.id, ir.chassis.short_name, "chassis"):
        return ir.chassis.id, ir.chassis, _CHASSIS_ATTRS
    for w in ir.wheels:
        if owner in (w.id, w.short_name):
            return w.id, w, _WHEEL_ATTRS
    for m in ir.mechanisms:
        if owner in (m.id, m.short_name):
            amap = _SWING_ARM_ATTRS if m.kind == "SwingArm" else _SLIDER_ATTRS
            return m.id, m, amap
    if owner in ("environment", "terrain"):
        return "environment", ir.terrain, _TERRAIN_ATTRS
    if owner == "solver":
        return "solver", ir.solver, _SOLVER_ATTRS
    for r in ir.requirements:
        if owner in (r.short_name, r.def_name, r.usage_name):
            return r.short_name or r.def_name, r, {}
    raise ValueError(f"未在当前 SysML 模型中找到部件或环境对象：{owner!r}")


def _read_ir_attr_value(ir: VehicleModelIR, canonical_path: str) -> Any:
    """Read current evaluated value of *canonical_path* from *ir*."""
    owner, attr = _normalize_attr_target(canonical_path)
    _, entity, amap = _resolve_owner(ir, owner)
    if amap:
        field_name = amap.get(attr)
        if field_name is None:
            raise ValueError(f"不支持修改属性 {canonical_path!r}")
        return getattr(entity, field_name)
    # Requirement extra_params
    if hasattr(entity, "extra_params") and attr in entity.extra_params:
        return entity.extra_params[attr]
    raise ValueError(f"未找到需求参数 {canonical_path!r}")


def _coerce_and_format_literal(attr_name: str, new_value: Any) -> tuple[Any, str]:
    """Validate/coerce *new_value* for *attr_name* and return ``(typed_value, sysml_literal)``."""
    if attr_name in _BOOL_ATTRS:
        if isinstance(new_value, bool):
            return new_value, fmt_bool(new_value)
        if isinstance(new_value, str) and new_value.strip().lower() in ("true", "false"):
            bval = new_value.strip().lower() == "true"
            return bval, fmt_bool(bval)
        raise ValueError(f"属性 {attr_name} 须为布尔值 true/false（收到 {new_value!r}）。")

    if attr_name in _INT_ATTRS:
        if isinstance(new_value, bool):
            raise ValueError(f"属性 {attr_name} 须为整数（收到布尔值 {new_value!r}）。")
        try:
            fval = float(new_value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"属性 {attr_name} 须为整数（收到 {new_value!r}）。") from exc
        if not math.isfinite(fval) or not fval.is_integer():
            raise ValueError(f"属性 {attr_name} 须为有限整数（收到 {new_value!r}）。")
        ival = int(round(fval))
        return ival, fmt_int(ival)

    if attr_name in _STR_ATTRS:
        if not isinstance(new_value, str) or not new_value.strip():
            raise ValueError(f"属性 {attr_name} 须为非空字符串（收到 {new_value!r}）。")
        sval = new_value.strip()
        return sval, fmt_str(sval)

    # Numeric Real attribute
    if isinstance(new_value, bool):
        raise ValueError(f"属性 {attr_name} 须为有限实数（收到布尔值 {new_value!r}）。")
    try:
        fval = float(new_value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"属性 {attr_name} 须为有限实数（收到 {new_value!r}）。") from exc
    if not math.isfinite(fval):
        raise ValueError(f"属性 {attr_name} 不能为 NaN/Inf（收到 {new_value!r}）。")
    return fval, fmt_real(fval)


def _strip_locked_annotation(tail: str) -> str:
    """Remove ``@Locked { ... }`` from attribute suffix *tail*; collapse empty ``{ }`` to ``;``."""
    stripped = re.sub(
        r"@Locked\s*(?:\{[^{}]*\})?\s*;?",
        "",
        tail,
        count=1,
        flags=re.DOTALL,
    )
    # Check if outer `{ ... }` block now has only whitespace
    m = re.match(r"^\s*\{(\s*)\}\s*$", stripped, flags=re.DOTALL)
    if m:
        return ";"
    return stripped


def _insert_redef_in_block(source: str, block_span: SourceSpan, attr_name: str, literal: str) -> str:
    """Insert ``:>> <attr_name> = <literal>;`` cleanly before the closing ``}`` of *block_span*."""
    block_text = source[block_span.start_char : block_span.end_char]
    close_rel = block_text.rfind("}")
    if close_rel < 0:
        raise ValueError("无法定位部件定义闭合大括号 '}' 以插入覆写属性。")
    close_abs = block_span.start_char + close_rel

    # Find start of the line containing the closing `}`
    line_start = source.rfind("\n", 0, close_abs)
    line_start = 0 if line_start < 0 else line_start + 1
    close_indent = source[line_start:close_abs]
    if close_indent.strip():
        # Inline block like `part x : Wheel { ... }` — insert before `}` with single space
        return source[:close_abs] + f" :>> {attr_name} = {literal}; " + source[close_abs:]

    # Infer attribute indentation from existing `:>>` lines inside block_text
    indent = close_indent + "    "
    for bline in block_text.splitlines():
        m = re.match(r"^([ \t]+):>>\s+", bline)
        if m:
            indent = m.group(1)
            break
    newline = "\r\n" if "\r\n" in source else "\n"
    insertion = f"{indent}:>> {attr_name} = {literal};{newline}"
    return source[:line_start] + insertion + source[line_start:]


def _patch_doc_in_text(source: str, ir: VehicleModelIR, target: str, new_doc: str) -> tuple[str, str, str]:
    """Surgically replace ``doc /* ... */`` text inside *source*, preserving comments & formatting."""
    if not isinstance(new_doc, str) or not new_doc.strip():
        raise ValueError("中文名称/说明不能为空。")
    owner_key, container_span, old_doc = _normalize_doc_target(target, ir)
    cleaned_doc = fmt_doc_body(new_doc)

    # Locate exact DocumentationContext span in raw_all_docs
    doc_span: SourceSpan | None = None
    for own, _txt, sp in ir.raw_all_docs:
        if own == owner_key and sp is not None:
            doc_span = sp
            break

    if doc_span is not None:
        raw_doc = source[doc_span.start_char : doc_span.end_char]
        m = re.match(r"^(\s*doc\s*/\*)([\s\S]*?)(\*/\s*)$", raw_doc)
        if m:
            replacement = f"{m.group(1)} {cleaned_doc} {m.group(3)}"
        else:
            replacement = f"doc /* {cleaned_doc} */"
        new_source = source[: doc_span.start_char] + replacement + source[doc_span.end_char :]
        return new_source, owner_key, old_doc

    # No existing doc comment: insert right after opening `{` of container_span
    if container_span is None:
        raise ValueError(f"无法定位 {owner_key} 的源码范围以插入 doc 注释。")
    block_text = source[container_span.start_char : container_span.end_char]
    open_rel = block_text.find("{")
    if open_rel < 0:
        raise ValueError(f"无法定位 {owner_key} 的起始大括号 '{{'。")
    open_abs = container_span.start_char + open_rel + 1
    line_start = source.rfind("\n", 0, container_span.start_char)
    line_start = 0 if line_start < 0 else line_start + 1
    base_indent = re.match(r"^[ \t]*", source[line_start : container_span.start_char]).group(0)
    newline = "\r\n" if "\r\n" in source else "\n"
    insertion = f"{newline}{base_indent}    doc /* {cleaned_doc} */"
    new_source = source[:open_abs] + insertion + source[open_abs:]
    return new_source, owner_key, old_doc


def compute_deviations_from_v1(
    current_ir: VehicleModelIR,
    v1_ir: VehicleModelIR | None,
) -> list[dict[str, Any]]:
    """Compare all numeric/scalar attributes of *current_ir* against *v1_ir* and return differences."""
    if v1_ir is None:
        return []
    diffs: list[dict[str, Any]] = []

    def _cmp(path: str, cur_val: Any, base_val: Any) -> None:
        if cur_val is None and base_val is None:
            return
        if isinstance(cur_val, (int, float)) and isinstance(base_val, (int, float)) and not isinstance(cur_val, bool) and not isinstance(base_val, bool):
            if math.isclose(float(cur_val), float(base_val), rel_tol=1e-9, abs_tol=1e-12):
                return
        elif cur_val == base_val:
            return
        diffs.append({"path": path, "v1_value": base_val, "current_value": cur_val})

    for attr, fld in _CHASSIS_ATTRS.items():
        _cmp(f"{current_ir.chassis.id}.{attr}", getattr(current_ir.chassis, fld), getattr(v1_ir.chassis, fld))

    v1_wheels = {w.id: w for w in v1_ir.wheels}
    for w in current_ir.wheels:
        bw = v1_wheels.get(w.id)
        if bw is None:
            continue
        for attr, fld in _WHEEL_ATTRS.items():
            _cmp(f"{w.id}.{attr}", getattr(w, fld), getattr(bw, fld))

    v1_mechs = {m.id: m for m in v1_ir.mechanisms}
    for m in current_ir.mechanisms:
        bm = v1_mechs.get(m.id)
        if bm is None or bm.kind != m.kind:
            continue
        amap = _SWING_ARM_ATTRS if m.kind == "SwingArm" else _SLIDER_ATTRS
        for attr, fld in amap.items():
            _cmp(f"{m.id}.{attr}", getattr(m, fld), getattr(bm, fld))

    for attr, fld in _TERRAIN_ATTRS.items():
        _cmp(f"environment.{attr}", getattr(current_ir.terrain, fld), getattr(v1_ir.terrain, fld))

    for attr, fld in _SOLVER_ATTRS.items():
        _cmp(f"solver.{attr}", getattr(current_ir.solver, fld), getattr(v1_ir.solver, fld))

    return diffs


def apply_patch_batch(
    sysml_source: str,
    edits: list[PatchEdit | dict[str, Any]],
    *,
    audit: dict[str, Any] | SpecAudit | None = None,
    unlock_confirmed: bool = False,
    allow_planar_symmetry_break: bool = True,
    v1_sysml_source: str | None = None,
) -> PatchResult:
    """Apply one or more surgical in-place edits to *sysml_source* and validate atomically.

    Never mutates caller-supplied *audit* in place.
    """
    if not edits:
        return PatchResult(status="error", errors=[{"code": "empty_edits", "message": "未提供任何修改项。"}])

    norm_edits: list[PatchEdit] = []
    for e in edits:
        if isinstance(e, PatchEdit):
            norm_edits.append(e)
        elif isinstance(e, dict):
            norm_edits.append(PatchEdit(kind=str(e.get("kind", "attribute")), target=str(e["target"]), value=e.get("value")))
        else:
            return PatchResult(status="error", errors=[{"code": "invalid_edit", "message": f"非法修改项：{e!r}"}])

    try:
        initial_parsed = parse_sysml(sysml_source)
        initial_ir = extract_ir(initial_parsed)
    except SysMLSyntaxError as exc:
        return PatchResult(status="error", errors=[{"code": "source_syntax_error", "message": f"原始 model.sysml 语法错误：{exc}"}])

    if initial_ir.mode != "v14_subset":
        return PatchResult(
            status="error",
            errors=[{"code": "readonly_non_subset", "message": "当前模型处于只读非标准子集模式，不允许回写。"}],
        )

    v1_ir: VehicleModelIR | None = None
    if v1_sysml_source:
        try:
            v1_ir = extract_ir(parse_sysml(v1_sysml_source))
        except Exception:
            v1_ir = None

    audit_dict: dict[str, Any] | None = None
    if isinstance(audit, SpecAudit):
        audit_dict = deepcopy(audit.to_dict())
    elif isinstance(audit, dict):
        audit_dict = deepcopy(audit)

    # First pass: detect any @Locked attributes before mutating anything
    locked_hits: list[dict[str, Any]] = []
    audit_locked_keys = (audit_dict or {}).get("locked_keys", {}) if isinstance(audit_dict, dict) else {}
    for edit in norm_edits:
        if edit.kind != "attribute":
            continue
        try:
            owner_raw, attr_name = _normalize_attr_target(edit.target)
            canon_owner, entity, amap = _resolve_owner(initial_ir, owner_raw)
        except ValueError as exc:
            return PatchResult(status="error", errors=[{"code": "unknown_target", "message": str(exc)}])
        canon_path = f"{canon_owner}.{attr_name}"
        span_rec: ScalarAttrSpan | None = getattr(entity, "attr_spans", {}).get(attr_name)
        is_locked = bool(span_rec and span_rec.locked) or (canon_path in audit_locked_keys)
        if is_locked and not unlock_confirmed:
            lock_src = (
                span_rec.lock_source
                if (span_rec and span_rec.lock_source)
                else str((audit_locked_keys.get(canon_path) or {}).get("source", "user"))
            )
            locked_hits.append({
                "path": canon_path,
                "target": edit.target,
                "lock_source": lock_src,
                "current_value": _read_ir_attr_value(initial_ir, canon_path),
                "requested_value": edit.value,
                "message": f"属性 {canon_path} 为用户锁定项（@Locked），确认解锁后再修改。",
            })

    if locked_hits:
        return PatchResult(
            status="locked_confirmation_required",
            locked_items=locked_hits,
            errors=[{"code": "locked_confirmation_required", "message": locked_hits[0]["message"]}],
        )

    # Sequential surgical patching (re-parsing after each edit guarantees exact char offsets)
    cur_text = sysml_source
    cur_ir = initial_ir
    changes: list[PatchChange] = []

    for edit in norm_edits:
        if edit.kind == "doc":
            cleaned_doc_val = fmt_doc_body(str(edit.value))
            if re.search(r"\d", cleaned_doc_val):
                return PatchResult(
                    status="validation_failed",
                    errors=[{
                        "code": "doc_numeric_drift",
                        "message": f"中文名称/说明（doc）禁止包含数字（收到 {cleaned_doc_val!r}），防止与数值参数漂移。",
                    }],
                )
            try:
                new_text, owner_key, old_doc = _patch_doc_in_text(cur_text, cur_ir, edit.target, cleaned_doc_val)
            except ValueError as exc:
                return PatchResult(status="error", errors=[{"code": "doc_patch_error", "message": str(exc)}])
            cur_text = new_text
            changes.append(
                PatchChange(
                    kind="doc",
                    path=owner_key,
                    old_value=old_doc,
                    new_value=cleaned_doc_val,
                )
            )
        elif edit.kind == "attribute":
            try:
                owner_raw, attr_name = _normalize_attr_target(edit.target)
                canon_owner, entity, amap = _resolve_owner(cur_ir, owner_raw)
                canon_path = f"{canon_owner}.{attr_name}"
                old_val = _read_ir_attr_value(cur_ir, canon_path)
                typed_val, literal = _coerce_and_format_literal(attr_name, edit.value)
            except ValueError as exc:
                return PatchResult(status="error", errors=[{"code": "invalid_value", "message": str(exc)}])

            span_rec = getattr(entity, "attr_spans", {}).get(attr_name)
            was_locked = bool(span_rec and span_rec.locked) or (
                isinstance(audit_dict, dict) and canon_path in (audit_dict.get("locked_keys") or {})
            )
            inserted = False

            if span_rec is not None and span_rec.value_span is not None:
                vsp = span_rec.value_span
                if was_locked and span_rec.locked and span_rec.attr_span is not None:
                    tail = cur_text[vsp.end_char : span_rec.attr_span.end_char]
                    clean_tail = _strip_locked_annotation(tail)
                    cur_text = cur_text[: vsp.start_char] + literal + clean_tail + cur_text[span_rec.attr_span.end_char :]
                else:
                    cur_text = cur_text[: vsp.start_char] + literal + cur_text[vsp.end_char :]
            else:
                block_span = getattr(entity, "span", None)
                if block_span is None:
                    return PatchResult(
                        status="error",
                        errors=[{"code": "missing_span", "message": f"无法定位 {canon_path} 所属部件的源码位置。"}],
                    )
                cur_text = _insert_redef_in_block(cur_text, block_span, attr_name, literal)
                inserted = True

            # Sync spec_audit.json locked_keys when unlocked
            if was_locked and unlock_confirmed and isinstance(audit_dict, dict):
                lkeys = audit_dict.get("locked_keys")
                if isinstance(lkeys, dict) and canon_path in lkeys:
                    del lkeys[canon_path]

            v1_val = None
            dev_v1 = False
            if v1_ir is not None:
                try:
                    v1_val = _read_ir_attr_value(v1_ir, canon_path)
                    if isinstance(typed_val, (int, float)) and isinstance(v1_val, (int, float)) and not isinstance(typed_val, bool):
                        dev_v1 = not math.isclose(float(typed_val), float(v1_val), rel_tol=1e-9, abs_tol=1e-12)
                    else:
                        dev_v1 = typed_val != v1_val
                except ValueError:
                    dev_v1 = True

            changes.append(
                PatchChange(
                    kind="attribute",
                    path=canon_path,
                    old_value=old_val,
                    new_value=typed_val,
                    was_locked=was_locked,
                    unlocked=bool(was_locked and unlock_confirmed),
                    inserted=inserted,
                    deviates_from_v1=dev_v1,
                    v1_value=v1_val,
                )
            )
        else:
            return PatchResult(status="error", errors=[{"code": "unknown_edit_kind", "message": f"不支持的修改类型：{edit.kind!r}"}])

        # Re-parse intermediate text so subsequent edits in the batch see exact offsets
        try:
            cur_ir = extract_ir(parse_sysml(cur_text))
        except SysMLSyntaxError as exc:
            return PatchResult(
                status="validation_failed",
                errors=[{"code": "syntax_error", "message": f"回写后 SysML 语法解析失败（已回滚）：{exc}"}],
            )

    # Full atomic post-patch validation gate: parse_sysml -> extract_ir -> validate_ir(audit)
    audit_obj = SpecAudit.from_dict(audit_dict) if isinstance(audit_dict, dict) else None
    val_report = validate_ir(cur_ir, audit=audit_obj)
    all_errors = [e.to_dict() for e in val_report.errors]
    all_warnings = [w.to_dict() for w in val_report.warnings]

    planar_sym_errors = [e for e in all_errors if e.get("code") == "planar_symmetry_violation"]
    other_errors = [e for e in all_errors if e.get("code") != "planar_symmetry_violation"]
    backend_switch_needed = bool(planar_sym_errors)

    if other_errors or (planar_sym_errors and not allow_planar_symmetry_break):
        return PatchResult(
            status="validation_failed",
            errors=all_errors,
            warnings=all_warnings,
            backend_switch_needed=backend_switch_needed,
        )

    if planar_sym_errors and allow_planar_symmetry_break:
        # Promote planar symmetry notice to warning for editor feedback; sync_engine will still require explicit confirmation!
        for pe in planar_sym_errors:
            w_copy = dict(pe)
            w_copy["severity"] = "warning"
            all_warnings.append(w_copy)

    deviations = compute_deviations_from_v1(cur_ir, v1_ir)
    sysml_bytes = cur_text.encode("utf-8")
    audit_bytes = (
        (json.dumps(audit_dict, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if audit_dict is not None
        else None
    )

    return PatchResult(
        status="ok",
        sysml_text=cur_text,
        audit=audit_dict,
        changes=changes,
        errors=[],
        warnings=all_warnings,
        backend_switch_needed=backend_switch_needed,
        deviations_from_v1=deviations,
        sysml_sha256=sha256(sysml_bytes).hexdigest(),
        audit_sha256=sha256(audit_bytes).hexdigest() if audit_bytes is not None else None,
    )


def patch_sysml_attribute(
    sysml_source: str,
    target: str,
    new_value: Any,
    *,
    audit: dict[str, Any] | SpecAudit | None = None,
    unlock_confirmed: bool = False,
    allow_planar_symmetry_break: bool = True,
    v1_sysml_source: str | None = None,
) -> PatchResult:
    """Convenience single-attribute surgical patch wrapper around :func:`apply_patch_batch`."""
    return apply_patch_batch(
        sysml_source,
        [PatchEdit.attribute(target, new_value)],
        audit=audit,
        unlock_confirmed=unlock_confirmed,
        allow_planar_symmetry_break=allow_planar_symmetry_break,
        v1_sysml_source=v1_sysml_source,
    )


def patch_sysml_doc(
    sysml_source: str,
    target: str,
    new_doc: str,
    *,
    audit: dict[str, Any] | SpecAudit | None = None,
    v1_sysml_source: str | None = None,
) -> PatchResult:
    """Convenience single-doc surgical patch wrapper around :func:`apply_patch_batch`."""
    return apply_patch_batch(
        sysml_source,
        [PatchEdit.doc(target, new_doc)],
        audit=audit,
        unlock_confirmed=True,
        v1_sysml_source=v1_sysml_source,
    )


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


def patch_project_files(
    project_dir: Path | str,
    edits: list[PatchEdit | dict[str, Any]],
    *,
    unlock_confirmed: bool = False,
    allow_planar_symmetry_break: bool = True,
    expected_sysml_sha256: str | None = None,
    v1_sysml_path: Path | str | None = None,
) -> PatchResult:
    """Atomically patch ``model.sysml`` (and ``spec_audit.json`` if unlocked) inside *project_dir*.

    Verifies optional optimistic concurrency token ``expected_sysml_sha256`` before writing
    and performs atomic rollback (writes zero bytes) if any check fails.
    """
    pdir = Path(project_dir)
    sysml_path = pdir / "model.sysml"
    audit_path = pdir / "spec_audit.json"
    if not sysml_path.is_file():
        return PatchResult(status="error", errors=[{"code": "missing_sysml", "message": f"未找到 {sysml_path}"}])

    raw_bytes = sysml_path.read_bytes()
    cur_sha = sha256(raw_bytes).hexdigest()
    if expected_sysml_sha256 and expected_sysml_sha256 != cur_sha:
        return PatchResult(
            status="error",
            errors=[{
                "code": "version_conflict",
                "message": f"并发版本冲突：外部已修改 model.sysml（期望 {expected_sysml_sha256[:12]}，当前 {cur_sha[:12]}）。",
            }],
        )

    sysml_source = raw_bytes.decode("utf-8")
    audit_dict = json.loads(audit_path.read_text(encoding="utf-8")) if audit_path.is_file() else None
    v1_text: str | None = None
    if v1_sysml_path is not None and Path(v1_sysml_path).is_file():
        v1_text = Path(v1_sysml_path).read_text(encoding="utf-8")

    res = apply_patch_batch(
        sysml_source,
        edits,
        audit=audit_dict,
        unlock_confirmed=unlock_confirmed,
        allow_planar_symmetry_break=allow_planar_symmetry_break,
        v1_sysml_source=v1_text,
    )
    if res.status != "ok" or res.sysml_text is None:
        return res

    # Atomic write: write spec_audit.json (if changed/present) and model.sysml
    if res.audit is not None and audit_path.is_file():
        audit_text = json.dumps(res.audit, ensure_ascii=False, indent=2) + "\n"
        _atomic_write_text(audit_path, audit_text)
    _atomic_write_text(sysml_path, res.sysml_text)
    return res


__all__ = [
    "LockedAttributeError",
    "PatchChange",
    "PatchEdit",
    "PatchResult",
    "apply_patch_batch",
    "compute_deviations_from_v1",
    "patch_project_files",
    "patch_sysml_attribute",
    "patch_sysml_doc",
]
