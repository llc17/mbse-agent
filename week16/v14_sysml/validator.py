"""Self-built semantic, structural, physical-range, symmetry, and audit validator for V14 SysML.

Replaces ``sysmlpy.analyze()`` (which misses dangling ports and emits false standard-library warnings).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import math
import re
from typing import Any

from .extractor import ExpressionEvalError, safe_eval_expr
from .field_disposition import AUDIT_FORBIDDEN_KEYS
from .ir import SpecAudit, VehicleModelIR
from .parser import SourceSpan
from .reserved import check_identifier, check_short_name

TERRAIN_TYPES = frozenset({"纯上", "纯下", "双向对称", "双向非对称", "自定义折线", "平地"})
DOC_DIGIT_RE = re.compile(r"\d")


@dataclass(frozen=True)
class ValidationIssue:
    code: str
    severity: str  # "error" | "warning"
    message: str
    target: str = ""
    span: SourceSpan | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "target": self.target,
            "span": self.span.to_dict() if self.span else None,
        }


@dataclass
class ValidationReport:
    ok: bool
    mode: str
    errors: list[ValidationIssue] = field(default_factory=list)
    warnings: list[ValidationIssue] = field(default_factory=list)

    def has_code(self, code: str) -> bool:
        return any(i.code == code for i in self.errors) or any(i.code == code for i in self.warnings)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "mode": self.mode,
            "errors": [e.to_dict() for e in self.errors],
            "warnings": [w.to_dict() for w in self.warnings],
        }


def _check_audit_no_numeric_duplication(audit_dict: dict[str, Any], errors: list[ValidationIssue]) -> None:
    """Recursively verify that spec_audit.json contains ZERO forbidden physical keys or numeric values."""

    def _walk(obj: Any, path: str) -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                child_path = f"{path}.{k}" if path else k
                if k in AUDIT_FORBIDDEN_KEYS:
                    errors.append(
                        ValidationIssue(
                            code="audit_numeric_duplication",
                            severity="error",
                            target=child_path,
                            message=f"spec_audit.json 禁止包含物理数值键 {k!r}（路径：{child_path}）。",
                        )
                    )
                _walk(v, child_path)
        elif isinstance(obj, list):
            for idx, item in enumerate(obj):
                _walk(item, f"{path}[{idx}]")
        elif type(obj) in (int, float):
            errors.append(
                ValidationIssue(
                    code="audit_numeric_duplication",
                    severity="error",
                    target=path,
                    message=f"spec_audit.json 禁止重复存放数值 {obj!r}（路径：{path}）。",
                )
            )

    _walk(audit_dict, "")


def validate_ir(
    ir: VehicleModelIR,
    audit: SpecAudit | None = None,
    *,
    strict_doc_no_numbers: bool = False,
) -> ValidationReport:
    """Run all semantic, port, physical range, DAG, symmetry, doc-drift, and audit orphan checks."""
    errors: list[ValidationIssue] = []
    warnings: list[ValidationIssue] = []

    def err(code: str, msg: str, target: str = "", span: SourceSpan | None = None) -> None:
        errors.append(ValidationIssue(code=code, severity="error", message=msg, target=target, span=span))

    def warn(code: str, msg: str, target: str = "", span: SourceSpan | None = None) -> None:
        warnings.append(ValidationIssue(code=code, severity="warning", message=msg, target=target, span=span))

    # 1. Duplicate IDs and short names (both raw extractor findings and IR structure)
    for dup in ir.raw_duplicate_ids:
        err("duplicate_id", f"存在重复标识符：{dup!r}。", target=dup)
    for dup in ir.raw_duplicate_short_names:
        err("duplicate_short_name", f"存在重复短名：<{dup}>。", target=dup)

    seen_ids: set[str] = set()
    seen_shorts: set[str] = set()

    def _reg_id(name: str, role: str, span: SourceSpan | None, *, allow_chassis: bool = False, check_modelica: bool = True) -> None:
        for msg in check_identifier(name, role=role, allow_chassis=allow_chassis, check_modelica=check_modelica):
            code = "reserved_word" if "保留字" in msg else "invalid_identifier"
            err(code, msg, target=name, span=span)
        if name in seen_ids and name not in ir.raw_duplicate_ids:
            err("duplicate_id", f"存在重复标识符：{name!r}。", target=name, span=span)
        seen_ids.add(name)

    def _reg_short(short_name: str, role: str, span: SourceSpan | None) -> None:
        for msg in check_short_name(short_name, role=role):
            code = "reserved_word" if "保留字" in msg else "invalid_short_name"
            err(code, msg, target=short_name, span=span)
        if short_name in seen_shorts and short_name not in ir.raw_duplicate_short_names:
            err("duplicate_short_name", f"存在重复短名：<{short_name}>。", target=short_name, span=span)
        seen_shorts.add(short_name)

    _reg_id(ir.package_name, "package", ir.package_spans.get("root"), check_modelica=False)
    _reg_id(ir.chassis.id, "Chassis", ir.chassis.span, allow_chassis=True)
    _reg_short(ir.chassis.short_name, "Chassis", ir.chassis.span)
    for port in ir.chassis.ports:
        for msg in check_identifier(port, role="Chassis.port", check_modelica=False):
            code = "reserved_word" if "保留字" in msg else "invalid_identifier"
            err(code, msg, target=f"{ir.chassis.id}.{port}", span=ir.chassis.span)

    if ir.payload is not None:
        _reg_id(ir.payload.id, "Payload", ir.payload.span)
        _reg_short(ir.payload.short_name, "Payload", ir.payload.span)

    for w in ir.wheels:
        _reg_id(w.id, "Wheel", w.span)
        _reg_short(w.short_name, "Wheel", w.span)

    for m in ir.mechanisms:
        _reg_id(m.id, m.kind, m.span)
        _reg_short(m.short_name, m.kind, m.span)

    for c in ir.connections:
        _reg_id(c.id, "Connection", c.span, check_modelica=False)
        _reg_short(c.short_name, "Connection", c.span)

    for r in ir.requirements:
        _reg_short(r.short_name, "Requirement", r.span)

    # 2. Type references & missing required attributes
    defined_types = set(ir.raw_defined_types) | {
        "MountPort", "Chassis", "Payload", "Wheel", "SwingArm", "Slider",
        "RevoluteJoint", "PrismaticJoint", "FixedJoint", "ClimbingVehicle",
    }
    if ir.raw_defined_types:
        # When extracted from parsed SysML, strictly validate against actually defined types!
        defined_types = set(ir.raw_defined_types)
    for pid, ptype in ir.raw_part_types.items():
        if not ptype or ptype not in defined_types:
            err("undefined_type", f"部件 {pid!r} 引用了未定义类型 {ptype!r}。", target=pid)

    for owner, missing_keys in ir.raw_missing_required.items():
        err(
            "missing_required_attribute",
            f"部件 {owner!r} 缺少库类型必填属性：{', '.join(missing_keys)}。",
            target=owner,
        )

    # 3. Connection endpoint existence, port existence & joint compatibility
    part_type_map: dict[str, str] = {ir.chassis.id: "Chassis"}
    if ir.payload is not None:
        part_type_map[ir.payload.id] = "Payload"
    for w in ir.wheels:
        part_type_map[w.id] = "Wheel"
    for m in ir.mechanisms:
        part_type_map[m.id] = m.kind
    for pid, ptype in ir.raw_part_types.items():
        part_type_map.setdefault(pid, ptype)

    type_ports: dict[str, set[str]] = {
        "Chassis": set(ir.chassis.ports),
        "Payload": {"base"},
        "Wheel": {"hub"},
        "SwingArm": {"base", "tip"},
        "Slider": {"base", "tip"},
    }
    if ir.raw_type_ports:
        for tname, pset in ir.raw_type_ports.items():
            type_ports[tname] = set(pset)

    valid_conn_types = {"RevoluteJoint", "PrismaticJoint", "FixedJoint"}
    if ir.raw_defined_types:
        valid_conn_types = valid_conn_types & ir.raw_defined_types

    for conn in ir.connections:
        if conn.joint_type not in valid_conn_types and conn.joint_type not in defined_types:
            err("undefined_connection_type", f"连接 {conn.id!r} 引用了未定义关节类型 {conn.joint_type!r}。", target=conn.id, span=conn.span)
        if conn.source_part == conn.target_part and conn.source_part:
            err("self_connection", f"连接 {conn.id!r} 不能自连到同一部件 {conn.source_part!r}。", target=conn.id, span=conn.span)
        for end_label, part_name, port_name in (
            ("source", conn.source_part, conn.source_port),
            ("target", conn.target_part, conn.target_port),
        ):
            if part_name not in part_type_map:
                err("missing_part", f"连接 {conn.id!r} 的 {end_label} 部件 {part_name!r} 不存在。", target=conn.id, span=conn.span)
                continue
            ptype = part_type_map[part_name]
            ports = type_ports.get(ptype, set())
            if port_name not in ports:
                err(
                    "missing_port",
                    f"连接 {conn.id!r} 引用的端口 {part_name}.{port_name} 在类型 {ptype} 中不存在（已声明端口：{sorted(ports)}）。",
                    target=f"{part_name}.{port_name}",
                    span=conn.span,
                )
        # Joint type vs target part compatibility
        tgt_type = part_type_map.get(conn.target_part)
        if tgt_type == "Wheel" and conn.joint_type != "RevoluteJoint":
            err("incompatible_joint", f"轮组 {conn.target_part!r} 须使用 RevoluteJoint，实际为 {conn.joint_type!r}。", target=conn.id, span=conn.span)
        elif tgt_type == "SwingArm" and conn.joint_type != "RevoluteJoint":
            err("incompatible_joint", f"转动摆臂 {conn.target_part!r} 须使用 RevoluteJoint，实际为 {conn.joint_type!r}。", target=conn.id, span=conn.span)
        elif tgt_type == "Slider" and conn.joint_type != "PrismaticJoint":
            err("incompatible_joint", f"直线伸缩杆 {conn.target_part!r} 须使用 PrismaticJoint，实际为 {conn.joint_type!r}。", target=conn.id, span=conn.span)
        elif tgt_type == "Payload" and conn.joint_type != "FixedJoint":
            err("incompatible_joint", f"载荷 {conn.target_part!r} 须使用 FixedJoint，实际为 {conn.joint_type!r}。", target=conn.id, span=conn.span)

    # 3b. Floating / unconnected parts & mount-vs-connection consistency
    conn_by_target: dict[str, list[str]] = {}
    for conn in ir.connections:
        if conn.target_part:
            conn_by_target.setdefault(conn.target_part, []).append(conn.source_part)

    flagged_unconnected: set[str] = set()
    for upart in ir.raw_unconnected_parts:
        if upart not in flagged_unconnected:
            flagged_unconnected.add(upart)
            err("missing_connection", f"部件 {upart!r} 缺少关节连接，处于悬空未挂载状态。", target=upart)

    if ir.payload is not None and ir.payload.id not in conn_by_target and ir.payload.id not in flagged_unconnected:
        flagged_unconnected.add(ir.payload.id)
        err("missing_connection", f"载荷部件 {ir.payload.id!r} 缺少固定连接（FixedJoint）。", target=ir.payload.id, span=ir.payload.span)

    for w in ir.wheels:
        if w.id not in conn_by_target:
            if w.id not in flagged_unconnected:
                flagged_unconnected.add(w.id)
                err("missing_connection", f"轮组 {w.id!r} 缺少转动关节连接（RevoluteJoint）。", target=w.id, span=w.span)
        elif w.mount not in conn_by_target[w.id]:
            err(
                "mount_connection_mismatch",
                f"轮组 {w.id!r} 声明挂载于 {w.mount!r}，但实际连接父部件为 {conn_by_target[w.id]}。",
                target=w.id,
                span=w.span,
            )

    for m in ir.mechanisms:
        if m.id not in conn_by_target:
            if m.id not in flagged_unconnected:
                flagged_unconnected.add(m.id)
                err("missing_connection", f"机构 {m.id!r} 缺少驱动关节连接。", target=m.id, span=m.span)
        elif m.mount not in conn_by_target[m.id]:
            err(
                "mount_connection_mismatch",
                f"机构 {m.id!r} 声明挂载于 {m.mount!r}，但实际连接父部件为 {conn_by_target[m.id]}。",
                target=m.id,
                span=m.span,
            )

    # 3c. Requirement satisfy / verify dangling reference check
    valid_req_usages = {r.usage_name for r in ir.requirements}
    for req_ref, subj_ref, sat_sp in ir.raw_satisfy_refs:
        if req_ref not in valid_req_usages:
            err(
                "missing_requirement_ref",
                f"satisfy 语句引用了未定义的需求实例 {req_ref!r}。",
                target=req_ref,
                span=sat_sp,
            )
        if ir.raw_req_subjects and subj_ref and subj_ref not in ir.raw_req_subjects:
            err(
                "missing_satisfy_subject",
                f"satisfy 语句引用的满足主体 {subj_ref!r} 在 Requirements 包中未声明。",
                target=subj_ref,
                span=sat_sp,
            )

    for verif in ir.verifications:
        for vreq in verif.verified_reqs:
            if vreq not in valid_req_usages:
                err(
                    "missing_requirement_ref",
                    f"验证用例 {verif.def_name} 中的 verify 引用了未定义的需求实例 {vreq!r}。",
                    target=vreq,
                    span=verif.span,
                )

    # 4. Physical ranges
    ch = ir.chassis
    if not math.isfinite(ch.body_mass) or ch.body_mass <= 0.0:
        err("physical_range", f"chassis.bodyMass 须为正数（收到 {ch.body_mass}）。", target=f"{ch.id}.bodyMass", span=ch.span)
    if not math.isfinite(ch.pitch_inertia) or ch.pitch_inertia <= 0.0:
        err("physical_range", f"chassis.pitchInertia 须为正数（收到 {ch.pitch_inertia}）。", target=f"{ch.id}.pitchInertia", span=ch.span)
    if ch.body_damping < 0.0:
        err("physical_range", f"chassis.bodyDamping 须为非负数（收到 {ch.body_damping}）。", target=f"{ch.id}.bodyDamping", span=ch.span)
    if ch.pitch_damping < 0.0:
        err("physical_range", f"chassis.pitchDamping 须为非负数（收到 {ch.pitch_damping}）。", target=f"{ch.id}.pitchDamping", span=ch.span)
    if ch.speed_target is not None and ch.speed_target <= 0.0:
        err("physical_range", f"chassis.speedTarget 须为正数（收到 {ch.speed_target}）。", target=f"{ch.id}.speedTarget", span=ch.span)
    if ch.speed_scale is not None and ch.speed_scale <= 0.0:
        err("physical_range", f"chassis.speedScale 须为正数（收到 {ch.speed_scale}）。", target=f"{ch.id}.speedScale", span=ch.span)

    if not ir.wheels and ir.mode == "v14_subset":
        err("missing_wheels", "整车至少须包含 1 个轮组。", target="Vehicle")

    mech_ids = {m.id for m in ir.mechanisms}
    valid_mounts = {ir.chassis.id, "chassis"} | mech_ids

    for w in ir.wheels:
        if w.mount not in valid_mounts:
            err("invalid_mount", f"轮组 {w.id!r} 的挂载点 {w.mount!r} 不存在。", target=w.id, span=w.span)
        if not math.isfinite(w.radius) or w.radius <= 0.0:
            err("physical_range", f"{w.id}.radius 须为正数（收到 {w.radius}）。", target=f"{w.id}.radius", span=w.span)
        if ir.backend_hint == "V13MultiBody":
            if w.wheel_mass <= 0.0:
                err("physical_range", f"V13MultiBody 轮组 {w.id}.wheelMass 须为正数（收到 {w.wheel_mass}）。", target=f"{w.id}.wheelMass", span=w.span)
        else:
            if w.wheel_mass < 0.0:
                err("physical_range", f"{w.id}.wheelMass 须为非负数（收到 {w.wheel_mass}）。", target=f"{w.id}.wheelMass", span=w.span)
        if not math.isfinite(w.wheel_inertia) or w.wheel_inertia <= 0.0:
            err("physical_range", f"{w.id}.wheelInertia 须为正数（收到 {w.wheel_inertia}）。", target=f"{w.id}.wheelInertia", span=w.span)
        if w.driven:
            if w.torque_limit <= 0.0:
                err("physical_range", f"主动轮组 {w.id}.torqueLimit 须为正数（收到 {w.torque_limit}）。", target=f"{w.id}.torqueLimit", span=w.span)
        else:
            if w.torque_limit != 0.0:
                err("physical_range", f"从动轮组 {w.id}（driven=false）的 torqueLimit 须为 0（收到 {w.torque_limit}）。", target=f"{w.id}.torqueLimit", span=w.span)
        if w.contact_k <= 0.0:
            err("physical_range", f"{w.id}.contactK 须为正数（收到 {w.contact_k}）。", target=f"{w.id}.contactK", span=w.span)
        if w.contact_c < 0.0:
            err("physical_range", f"{w.id}.contactC 须为非负数（收到 {w.contact_c}）。", target=f"{w.id}.contactC", span=w.span)
        if w.friction_mu <= 0.0:
            err("physical_range", f"{w.id}.frictionMu 须为正数（收到 {w.friction_mu}）。", target=f"{w.id}.frictionMu", span=w.span)
        if w.slip_scale <= 0.0:
            err("physical_range", f"{w.id}.slipScale 须为正数（收到 {w.slip_scale}）。", target=f"{w.id}.slipScale", span=w.span)
        if w.bearing_damping < 0.0:
            err("physical_range", f"{w.id}.bearingDamping 须为非负数（收到 {w.bearing_damping}）。", target=f"{w.id}.bearingDamping", span=w.span)
        if w.role not in ("main", "auxiliary"):
            err("physical_range", f"{w.id}.role 须为 'main' 或 'auxiliary'（收到 {w.role!r}）。", target=f"{w.id}.role", span=w.span)

    for m in ir.mechanisms:
        if m.mount not in valid_mounts:
            err("invalid_mount", f"机构 {m.id!r} 的挂载点 {m.mount!r} 不存在。", target=m.id, span=m.span)
        if m.kind == "SwingArm":
            adx = m.arm_dx or 0.0
            adz = m.arm_dz or 0.0
            if math.hypot(adx, adz) <= 1e-6:
                err("physical_range", f"摆臂 {m.id} 臂长 hypot(armDx, armDz) 须大于 1e-6。", target=m.id, span=m.span)
            if m.phi_min_deg is None or m.phi_max_deg is None or m.phi_min_deg >= m.phi_max_deg:
                err("physical_range", f"摆臂 {m.id} 须满足 phiMinDeg < phiMaxDeg。", target=m.id, span=m.span)
            elif m.phi_init_deg is not None and not (m.phi_min_deg <= m.phi_init_deg <= m.phi_max_deg):
                err("physical_range", f"摆臂 {m.id} phiInitDeg 超出 [phiMinDeg, phiMaxDeg]。", target=m.id, span=m.span)
            if m.arm_mass is None or m.arm_mass <= 0.0:
                err("physical_range", f"摆臂 {m.id}.armMass 须为正数。", target=f"{m.id}.armMass", span=m.span)
            if m.arm_inertia is not None and m.arm_inertia <= 0.0:
                err("physical_range", f"摆臂 {m.id}.armInertia 须为正数。", target=f"{m.id}.armInertia", span=m.span)
            if m.max_torque is None or m.max_torque <= 0.0:
                err("physical_range", f"摆臂 {m.id}.maxTorque 须为正数。", target=f"{m.id}.maxTorque", span=m.span)
            if m.max_omega is None or m.max_omega <= 0.0:
                err("physical_range", f"摆臂 {m.id}.maxOmega 须为正数。", target=f"{m.id}.maxOmega", span=m.span)
        elif m.kind == "Slider":
            ax = m.axis_x if m.axis_x is not None else 0.0
            az = m.axis_z if m.axis_z is not None else -1.0
            if math.hypot(ax, az) <= 1e-6:
                err("physical_range", f"伸缩杆 {m.id} 方向向量 hypot(axisX, axisZ) 须非零。", target=m.id, span=m.span)
            if m.s_min is None or m.s_max is None or m.s_min >= m.s_max:
                err("physical_range", f"伸缩杆 {m.id} 须满足 sMin < sMax。", target=m.id, span=m.span)
            elif m.s_init is not None and not (m.s_min <= m.s_init <= m.s_max):
                err("physical_range", f"伸缩杆 {m.id} sInit 超出 [sMin, sMax]。", target=m.id, span=m.span)
            if m.slider_mass is None or m.slider_mass <= 0.0:
                err("physical_range", f"伸缩杆 {m.id}.sliderMass 须为正数。", target=f"{m.id}.sliderMass", span=m.span)
            if m.slider_inertia is not None and m.slider_inertia <= 0.0:
                err("physical_range", f"伸缩杆 {m.id}.sliderInertia 须为正数。", target=f"{m.id}.sliderInertia", span=m.span)
            if m.max_force is None or m.max_force <= 0.0:
                err("physical_range", f"伸缩杆 {m.id}.maxForce 须为正数。", target=f"{m.id}.maxForce", span=m.span)
            if m.max_speed is None or m.max_speed <= 0.0:
                err("physical_range", f"伸缩杆 {m.id}.maxSpeed 须为正数。", target=f"{m.id}.maxSpeed", span=m.span)
        else:
            err("unsupported_mechanism_kind", f"不支持的机构类型：{m.kind!r}。", target=m.id, span=m.span)

    # 5. Serial mechanism acyclicity (DAG check)
    mech_parent = {m.id: m.mount for m in ir.mechanisms}
    for mid in mech_parent:
        visited: set[str] = {mid}
        cur = mech_parent[mid]
        while cur in mech_parent:
            if cur in visited:
                err("mechanism_cycle", f"串联机构挂载链存在环路，涉及机构 {mid!r}。", target=mid)
                break
            visited.add(cur)
            cur = mech_parent[cur]

    # 6. Terrain & Solver ranges
    t = ir.terrain
    if t.gravity <= 0.0:
        err("physical_range", f"environment.gravity 须为正数（收到 {t.gravity}）。", target="environment.gravity", span=t.span)
    if t.terrain_type not in TERRAIN_TYPES:
        err("physical_range", f"不支持的地形类型：{t.terrain_type!r}。", target="environment.terrainType", span=t.span)
    if t.terrain_type == "自定义折线":
        if t.faces is None or t.levels is None:
            err("physical_range", "自定义折线地形须提供 faces 与 levels。", target="environment", span=t.span)
        else:
            if len(t.levels) != len(t.faces) + 1:
                err("physical_range", f"地形 levels 长度（{len(t.levels)}）须等于 len(faces)+1（{len(t.faces) + 1}）。", target="environment", span=t.span)
            for idx in range(1, len(t.faces)):
                if t.faces[idx] <= t.faces[idx - 1]:
                    err("physical_range", "地形 faces 须严格递增。", target="environment.faces", span=t.span)
                    break
    elif t.terrain_type in ("纯上", "纯下", "双向对称"):
        if t.step_count is not None and t.step_count < 1:
            err("physical_range", f"阶梯地形 stepCount 须为正整数（收到 {t.step_count}）。", target="environment.stepCount", span=t.span)
        if t.step_rise is not None and t.step_rise <= 0.0:
            err("physical_range", f"stepRise 须为正数（收到 {t.step_rise}）。", target="environment.stepRise", span=t.span)
        if t.step_run is not None and t.step_run <= 0.0:
            err("physical_range", f"stepRun 须为正数（收到 {t.step_run}）。", target="environment.stepRun", span=t.span)

    s = ir.solver
    if s.stop_time <= 0.0:
        err("physical_range", f"solver.stopTime 须为正数（收到 {s.stop_time}）。", target="solver.stopTime", span=s.span)
    if s.output_interval <= 0.0:
        err("physical_range", f"solver.outputInterval 须为正数（收到 {s.output_interval}）。", target="solver.outputInterval", span=s.span)
    if s.max_step <= 0.0 or (s.output_interval > 0.0 and s.max_step > s.output_interval):
        err("physical_range", f"solver.maxStep（{s.max_step}）须满足 0 < maxStep <= outputInterval（{s.output_interval}）。", target="solver.maxStep", span=s.span)
    if s.tolerance <= 0.0:
        err("physical_range", f"solver.tolerance 须为正数（收到 {s.tolerance}）。", target="solver.tolerance", span=s.span)

    # 7. Safe restricted AST evaluation check for all derived expressions
    for expr_path, expr_str in ir.raw_expressions.items():
        dummy_env = {
            "wheelMass": 1.0,
            "radius": 0.15,
            "armDx": 0.2,
            "armDz": 0.0,
        }
        try:
            safe_eval_expr(expr_str, dummy_env)
        except ExpressionEvalError as exc:
            err("unsafe_expression", f"属性 {expr_path} 表达式未通过受限 AST 安全求值：{exc}", target=expr_path)

    # 8. V13Planar symmetry constraints
    if ir.backend_hint == "V13Planar":
        if ir.mechanisms:
            err("planar_symmetry_violation", "V13Planar 固定平面后端不支持活动机构（SwingArm/Slider）；如需切换至 V13MultiBody 须经用户确认。", target="Vehicle")
        mains = [w for w in ir.wheels if w.role == "main"]
        auxs = [w for w in ir.wheels if w.role == "auxiliary"]
        if len(mains) != 2 or len(auxs) != 1:
            err("planar_symmetry_violation", f"V13Planar 须恰含 2 组主轮与 1 组辅助鼻轮（实际主轮={len(mains)}，辅轮={len(auxs)}）。", target="Vehicle")
        else:
            f_main, r_main = mains[0], mains[1]
            if not math.isclose(f_main.radius, r_main.radius, rel_tol=1e-9, abs_tol=1e-12):
                err("planar_symmetry_violation", f"V13Planar 前后主轮半径须对称一致（{f_main.radius} != {r_main.radius}）；打破对称须确认后切换至 V13MultiBody。", target="Vehicle")
            if not math.isclose(f_main.torque_limit, r_main.torque_limit, rel_tol=1e-9, abs_tol=1e-12):
                err("planar_symmetry_violation", f"V13Planar 前后主轮扭矩上限须对称一致（{f_main.torque_limit} != {r_main.torque_limit}）。", target="Vehicle")
            if not math.isclose(f_main.wheel_inertia, r_main.wheel_inertia, rel_tol=1e-9, abs_tol=1e-12):
                err("planar_symmetry_violation", f"V13Planar 前后主轮自转惯量须对称一致（{f_main.wheel_inertia} != {r_main.wheel_inertia}）。", target="Vehicle")
            for ck_name, getter in (
                ("contactK", lambda w: w.contact_k),
                ("contactC", lambda w: w.contact_c),
                ("frictionMu", lambda w: w.friction_mu),
                ("slipScale", lambda w: w.slip_scale),
            ):
                vals_ck = [getter(w) for w in ir.wheels]
                if any(not math.isclose(v, vals_ck[0], rel_tol=1e-9, abs_tol=1e-12) for v in vals_ck[1:]):
                    err("planar_symmetry_violation", f"V13Planar 三组轮的 {ck_name} 须全局一致。", target=f"Vehicle.{ck_name}")

    # 9. doc numeric drift guard (NO numbers inside any doc /* ... */)
    checked_docs: list[tuple[str, str, SourceSpan | None]] = []
    if ir.raw_all_docs:
        checked_docs.extend(ir.raw_all_docs)
    else:
        checked_docs.append((f"package:{ir.package_name}", ir.doc, ir.package_spans.get("root")))
        checked_docs.append((f"part:{ir.chassis.id}", ir.chassis.zh_name, ir.chassis.span))
        if ir.payload is not None:
            checked_docs.append((f"part:{ir.payload.id}", ir.payload.zh_name, ir.payload.span))
        for w in ir.wheels:
            checked_docs.append((f"part:{w.id}", w.zh_name, w.span))
        for m in ir.mechanisms:
            checked_docs.append((f"part:{m.id}", m.zh_name, m.span))
        for r in ir.requirements:
            checked_docs.append((f"requirement:{r.short_name}", r.doc, r.span))

    for owner, dtext, dsp in checked_docs:
        if dtext and DOC_DIGIT_RE.search(dtext):
            issue_fn = err if strict_doc_no_numbers else warn
            issue_fn(
                "doc_numeric_drift",
                f"{owner} 的 doc 注释包含数字（{dtext!r}），违反“doc 严禁写数值防漂移”规范。",
                target=owner,
                span=dsp,
            )

    # 10. spec_audit.json orphan short-name / locked-key / zero-numeric-duplication check
    if audit is not None:
        valid_shorts = ir.all_short_names()
        valid_attr_paths = ir.all_attr_paths()
        for bucket_name, bucket in (
            ("part_audit", audit.part_audit),
            ("wheel_audit", audit.wheel_audit),
            ("mechanism_audit", audit.mechanism_audit),
            ("connection_audit", audit.connection_audit),
        ):
            for skey in bucket:
                if skey not in valid_shorts:
                    err(
                        "orphan_audit_short_name",
                        f"spec_audit.{bucket_name} 中的短名 {skey!r} 在 model.sysml 中不存在（孤儿记录）。",
                        target=f"{bucket_name}.{skey}",
                    )
        for lkey in audit.locked_keys:
            if lkey not in valid_attr_paths and lkey not in valid_shorts:
                err(
                    "orphan_locked_key",
                    f"spec_audit.locked_keys 中的锁定键 {lkey!r} 在 model.sysml 中不存在（孤儿锁定键）。",
                    target=f"locked_keys.{lkey}",
                )
        _check_audit_no_numeric_duplication(audit.to_dict(), errors)

    return ValidationReport(
        ok=len(errors) == 0,
        mode=ir.mode,
        errors=errors,
        warnings=warnings,
    )


__all__ = [
    "ValidationIssue",
    "ValidationReport",
    "validate_ir",
]
