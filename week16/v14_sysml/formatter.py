"""Deterministic five-package SysML v2 formatter (VehicleModelIR -> model.sysml).

Invariants:
- Deterministic output: ``format_sysml(extract_ir(parse_sysml(format_sysml(ir)))) == format_sysml(ir)``.
- Floats formatted with shortest exact round-trip ``repr(float(v))`` (normalizing ``-0.0`` -> ``0.0``).
- Integers emitted as ``Integer`` literals.
- ``doc /* ... */`` comments NEVER carry numeric values.
- ``Chassis`` contains ONLY direct input quantities (NO derived net mass/cm/inertia).
"""

from __future__ import annotations

import math
from typing import Iterable

from .ir import (
    CHASSIS_DEFAULTS,
    DEFAULT_WHEEL_INERTIA_EXPR,
    SLIDER_DEFAULTS,
    SWING_ARM_DEFAULTS,
    WHEEL_DEFAULTS,
    ChassisIR,
    ConnectionIR,
    MechanismIR,
    PayloadIR,
    RequirementIR,
    SolverIR,
    TerrainIR,
    VehicleModelIR,
    VerificationIR,
    WheelGroupIR,
)


def fmt_real(value: float | int) -> str:
    """Format a finite real number with Python's shortest exact round-trip representation."""
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"Non-finite real value cannot be formatted into SysML: {value!r}")
    if fval == 0.0:
        fval = 0.0
    text = repr(fval)
    # SysMLv2 LiteralReal requires a decimal point or exponent; repr(float) always has '.' or 'e'.
    if "." not in text and "e" not in text and "E" not in text:
        text += ".0"
    return text


def fmt_int(value: int) -> str:
    return str(int(value))


def fmt_bool(value: bool) -> str:
    return "true" if value else "false"


def fmt_str(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r\n", " ")
        .replace("\n", " ")
        .replace("\r", " ")
    )
    return f'"{escaped}"'


def fmt_doc_body(text: str) -> str:
    cleaned = " ".join(text.replace("*/", "* /").split())
    return cleaned


def fmt_real_seq(values: Iterable[float]) -> str:
    items = [fmt_real(v) for v in values]
    if not items:
        return "()"
    return "(" + ", ".join(items) + ")"


def _is_close(a: float, b: float) -> bool:
    return math.isclose(float(a), float(b), rel_tol=1e-12, abs_tol=1e-15)


def _attr_suffix(attr_name: str, locked_attrs: dict[str, str]) -> str:
    if attr_name in locked_attrs:
        src = locked_attrs[attr_name] or "user"
        return f" {{ @Locked {{ source = {fmt_str(src)}; }} }}"
    return ";"


def _collect_chassis_ports(ir: VehicleModelIR) -> list[str]:
    ports: list[str] = []
    seen: set[str] = set()
    for p in ir.chassis.ports:
        if p and p not in seen:
            ports.append(p)
            seen.add(p)
    for conn in ir.connections:
        if conn.source_part == ir.chassis.id and conn.source_port not in seen:
            ports.append(conn.source_port)
            seen.add(conn.source_port)
        if conn.target_part == ir.chassis.id and conn.target_port not in seen:
            ports.append(conn.target_port)
            seen.add(conn.target_port)
    return ports


def _format_library(ir: VehicleModelIR) -> list[str]:
    chassis_ports = _collect_chassis_ports(ir)
    lines: list[str] = [
        "    package Library {",
        "        port def MountPort;",
        "",
        "        metadata def Locked {",
        "            attribute source : String;",
        "        }",
        "        metadata def Equivalent {",
        "            attribute members : String;",
        "            attribute count : Integer;",
        "            attribute note : String;",
        "        }",
        "        metadata def BackendHint {",
        "            attribute backend : String;",
        "        }",
        "        metadata def JudgeBinding {",
        "            attribute metricKey : String;",
        "            attribute unitScale : Real;",
        "            attribute autoVerifiable : Boolean;",
        "        }",
        "",
        "        part def Chassis {",
        "            attribute bodyMass : Real;",
        "            attribute pitchInertia : Real;",
        f"            attribute initialBodyX : Real = {fmt_real(CHASSIS_DEFAULTS['initialBodyX'])};",
        "            attribute initialBodyZ : Real;",
        f"            attribute initialPitch : Real = {fmt_real(CHASSIS_DEFAULTS['initialPitch'])};",
        f"            attribute initialVx : Real = {fmt_real(CHASSIS_DEFAULTS['initialVx'])};",
        f"            attribute initialVz : Real = {fmt_real(CHASSIS_DEFAULTS['initialVz'])};",
        f"            attribute initialPitchRate : Real = {fmt_real(CHASSIS_DEFAULTS['initialPitchRate'])};",
        f"            attribute bodyDamping : Real = {fmt_real(CHASSIS_DEFAULTS['bodyDamping'])};",
        f"            attribute pitchDamping : Real = {fmt_real(CHASSIS_DEFAULTS['pitchDamping'])};",
        "            attribute speedTarget : Real;",
        "            attribute speedScale : Real;",
    ]
    for port_name in chassis_ports:
        lines.append(f"            port {port_name} : MountPort;")
    lines.extend([
        "        }",
        "        part def Payload {",
        "            port base : MountPort;",
        "        }",
        "        part def Wheel {",
        f"            attribute dx : Real = {fmt_real(WHEEL_DEFAULTS['dx'])};",
        f"            attribute dz : Real = {fmt_real(WHEEL_DEFAULTS['dz'])};",
        "            attribute radius : Real;",
        f"            attribute wheelMass : Real = {fmt_real(WHEEL_DEFAULTS['wheelMass'])};",
        f"            attribute wheelInertia : Real = {DEFAULT_WHEEL_INERTIA_EXPR};",
        f"            attribute driven : Boolean = {fmt_bool(WHEEL_DEFAULTS['driven'])};",
        f"            attribute torqueLimit : Real = {fmt_real(WHEEL_DEFAULTS['torqueLimit'])};",
        f"            attribute bearingDamping : Real = {fmt_real(WHEEL_DEFAULTS['bearingDamping'])};",
        f"            attribute initialRelOmega : Real = {fmt_real(WHEEL_DEFAULTS['initialRelOmega'])};",
        f"            attribute contactK : Real = {fmt_real(WHEEL_DEFAULTS['contactK'])};",
        f"            attribute contactC : Real = {fmt_real(WHEEL_DEFAULTS['contactC'])};",
        f"            attribute frictionMu : Real = {fmt_real(WHEEL_DEFAULTS['frictionMu'])};",
        f"            attribute slipScale : Real = {fmt_real(WHEEL_DEFAULTS['slipScale'])};",
        f"            attribute role : String = {fmt_str(WHEEL_DEFAULTS['role'])};",
        "            port hub : MountPort;",
        "        }",
        "        part def SwingArm {",
        f"            attribute dx : Real = {fmt_real(SWING_ARM_DEFAULTS['dx'])};",
        f"            attribute dz : Real = {fmt_real(SWING_ARM_DEFAULTS['dz'])};",
        "            attribute armDx : Real;",
        f"            attribute armDz : Real = {fmt_real(SWING_ARM_DEFAULTS['armDz'])};",
        "            attribute phiMinDeg : Real;",
        "            attribute phiMaxDeg : Real;",
        f"            attribute phiInitDeg : Real = {fmt_real(SWING_ARM_DEFAULTS['phiInitDeg'])};",
        f"            attribute wInit : Real = {fmt_real(SWING_ARM_DEFAULTS['wInit'])};",
        f"            attribute armMass : Real = {fmt_real(SWING_ARM_DEFAULTS['armMass'])};",
        f"            attribute armInertia : Real = {fmt_real(SWING_ARM_DEFAULTS['armInertia'])};",
        "            attribute armCmDx : Real = 0.5 * armDx;",
        "            attribute armCmDz : Real = 0.5 * armDz;",
        "            attribute maxTorque : Real;",
        "            attribute maxOmega : Real;",
        f"            attribute kp : Real = {fmt_real(SWING_ARM_DEFAULTS['kp'])};",
        f"            attribute kw : Real = {fmt_real(SWING_ARM_DEFAULTS['kw'])};",
        f"            attribute jointDamping : Real = {fmt_real(SWING_ARM_DEFAULTS['jointDamping'])};",
        f"            attribute stopStiffness : Real = {fmt_real(SWING_ARM_DEFAULTS['stopStiffness'])};",
        f"            attribute stopDamping : Real = {fmt_real(SWING_ARM_DEFAULTS['stopDamping'])};",
        "            port base : MountPort;",
        "            port tip : MountPort;",
        "        }",
        "        part def Slider {",
        f"            attribute dx : Real = {fmt_real(SLIDER_DEFAULTS['dx'])};",
        f"            attribute dz : Real = {fmt_real(SLIDER_DEFAULTS['dz'])};",
        f"            attribute axisX : Real = {fmt_real(SLIDER_DEFAULTS['axisX'])};",
        f"            attribute axisZ : Real = {fmt_real(SLIDER_DEFAULTS['axisZ'])};",
        "            attribute sMin : Real;",
        "            attribute sMax : Real;",
        f"            attribute sInit : Real = {fmt_real(SLIDER_DEFAULTS['sInit'])};",
        f"            attribute vInit : Real = {fmt_real(SLIDER_DEFAULTS['vInit'])};",
        f"            attribute sliderMass : Real = {fmt_real(SLIDER_DEFAULTS['sliderMass'])};",
        f"            attribute sliderInertia : Real = {fmt_real(SLIDER_DEFAULTS['sliderInertia'])};",
        f"            attribute sliderCmX : Real = {fmt_real(SLIDER_DEFAULTS['sliderCmX'])};",
        f"            attribute sliderCmZ : Real = {fmt_real(SLIDER_DEFAULTS['sliderCmZ'])};",
        "            attribute maxForce : Real;",
        "            attribute maxSpeed : Real;",
        f"            attribute kp : Real = {fmt_real(SLIDER_DEFAULTS['kp'])};",
        f"            attribute kv : Real = {fmt_real(SLIDER_DEFAULTS['kv'])};",
        f"            attribute jointDamping : Real = {fmt_real(SLIDER_DEFAULTS['jointDamping'])};",
        f"            attribute stopStiffness : Real = {fmt_real(SLIDER_DEFAULTS['stopStiffness'])};",
        f"            attribute stopDamping : Real = {fmt_real(SLIDER_DEFAULTS['stopDamping'])};",
        "            port base : MountPort;",
        "            port tip : MountPort;",
        "        }",
        "",
        "        connection def RevoluteJoint {",
        "            end port parent : MountPort;",
        "            end port child : MountPort;",
        "        }",
        "        connection def PrismaticJoint {",
        "            end port parent : MountPort;",
        "            end port child : MountPort;",
        "        }",
        "        connection def FixedJoint {",
        "            end port parent : MountPort;",
        "            end port child : MountPort;",
        "        }",
        "    }",
    ])
    return lines


def _format_environment(terrain: TerrainIR) -> list[str]:
    lines: list[str] = [
        "    package Environment {",
        "        private import Library::*;",
        f"        attribute gravity : Real = {fmt_real(terrain.gravity)}{_attr_suffix('gravity', terrain.locked_attrs)}",
        f"        attribute terrainType : String = {fmt_str(terrain.terrain_type)}{_attr_suffix('terrainType', terrain.locked_attrs)}",
    ]

    def emit_real(name: str, val: float | None) -> None:
        if val is not None:
            lines.append(f"        attribute {name} : Real = {fmt_real(val)}{_attr_suffix(name, terrain.locked_attrs)}")

    def emit_int(name: str, val: int | None) -> None:
        if val is not None:
            lines.append(f"        attribute {name} : Integer = {fmt_int(val)}{_attr_suffix(name, terrain.locked_attrs)}")

    def emit_seq(name: str, val: list[float] | None) -> None:
        if val is not None:
            lines.append(f"        attribute {name} : Real[*] = {fmt_real_seq(val)}{_attr_suffix(name, terrain.locked_attrs)}")

    emit_real("firstRiserX", terrain.first_riser_x)
    emit_real("firstDropX", terrain.first_drop_x)
    emit_real("landingRun", terrain.landing_run)
    emit_int("stepCount", terrain.step_count)
    emit_real("stepRise", terrain.step_rise)
    emit_real("stepRun", terrain.step_run)
    emit_real("stepDrop", terrain.step_drop)
    emit_real("lastRise19", terrain.last_rise_19)
    emit_real("lastRise20", terrain.last_rise_20)
    emit_real("gap19", terrain.gap_19)
    emit_real("gap20", terrain.gap_20)
    emit_real("downEntryX", terrain.down_entry_x)
    emit_seq("rises", terrain.rises)
    emit_seq("drops", terrain.drops)
    emit_seq("gaps", terrain.gaps)
    emit_seq("upRises", terrain.up_rises)
    emit_seq("upGaps", terrain.up_gaps)
    emit_seq("downDrops", terrain.down_drops)
    emit_seq("downGaps", terrain.down_gaps)
    emit_seq("faces", terrain.faces)
    emit_seq("levels", terrain.levels)
    emit_real("flatZ", terrain.flat_z)
    lines.append("    }")
    return lines


def _format_solver(solver: SolverIR) -> list[str]:
    return [
        "    package Solver {",
        "        private import Library::*;",
        f"        attribute solverName : String = {fmt_str(solver.solver_name)}{_attr_suffix('solverName', solver.locked_attrs)}",
        f"        attribute stopTime : Real = {fmt_real(solver.stop_time)}{_attr_suffix('stopTime', solver.locked_attrs)}",
        f"        attribute outputInterval : Real = {fmt_real(solver.output_interval)}{_attr_suffix('outputInterval', solver.locked_attrs)}",
        f"        attribute maxStep : Real = {fmt_real(solver.max_step)}{_attr_suffix('maxStep', solver.locked_attrs)}",
        f"        attribute tolerance : Real = {fmt_real(solver.tolerance)}{_attr_suffix('tolerance', solver.locked_attrs)}",
        "    }",
    ]


def _format_chassis(ch: ChassisIR) -> list[str]:
    lines: list[str] = [
        f"            part <{ch.short_name}> {ch.id} : Chassis {{",
        f"                doc /* {fmt_doc_body(ch.zh_name)} */",
        f"                :>> bodyMass = {fmt_real(ch.body_mass)}{_attr_suffix('bodyMass', ch.locked_attrs)}",
        f"                :>> pitchInertia = {fmt_real(ch.pitch_inertia)}{_attr_suffix('pitchInertia', ch.locked_attrs)}",
        f"                :>> initialBodyX = {fmt_real(ch.initial_body_x)}{_attr_suffix('initialBodyX', ch.locked_attrs)}",
        f"                :>> initialBodyZ = {fmt_real(ch.initial_body_z)}{_attr_suffix('initialBodyZ', ch.locked_attrs)}",
        f"                :>> initialPitch = {fmt_real(ch.initial_pitch)}{_attr_suffix('initialPitch', ch.locked_attrs)}",
    ]
    for attr_name, val in (
        ("initialVx", ch.initial_vx),
        ("initialVz", ch.initial_vz),
        ("initialPitchRate", ch.initial_pitch_rate),
    ):
        if not _is_close(val, CHASSIS_DEFAULTS[attr_name]) or attr_name in ch.locked_attrs:
            lines.append(f"                :>> {attr_name} = {fmt_real(val)}{_attr_suffix(attr_name, ch.locked_attrs)}")
    lines.append(f"                :>> bodyDamping = {fmt_real(ch.body_damping)}{_attr_suffix('bodyDamping', ch.locked_attrs)}")
    lines.append(f"                :>> pitchDamping = {fmt_real(ch.pitch_damping)}{_attr_suffix('pitchDamping', ch.locked_attrs)}")
    if ch.speed_target is not None:
        lines.append(f"                :>> speedTarget = {fmt_real(ch.speed_target)}{_attr_suffix('speedTarget', ch.locked_attrs)}")
    if ch.speed_scale is not None:
        lines.append(f"                :>> speedScale = {fmt_real(ch.speed_scale)}{_attr_suffix('speedScale', ch.locked_attrs)}")
    lines.append("            }")
    return lines


def _format_payload(pl: PayloadIR) -> list[str]:
    members_str = ", ".join(pl.equivalent_members) if pl.equivalent_members else pl.short_name
    return [
        f"            part <{pl.short_name}> {pl.id} : Payload {{",
        f"                doc /* {fmt_doc_body(pl.zh_name)} */",
        f"                @Equivalent {{ members = {fmt_str(members_str)}; count = {fmt_int(pl.equivalent_count)}; note = {fmt_str(pl.equivalent_note)}; }}",
        "            }",
    ]


def _format_wheel(w: WheelGroupIR) -> list[str]:
    lines: list[str] = [
        f"            part <{w.short_name}> {w.id} : Wheel {{",
        f"                doc /* {fmt_doc_body(w.zh_name)} */",
    ]
    if w.equivalent_count > 1 or len(w.equivalent_members) > 1 or w.equivalent_note:
        members_str = ", ".join(w.equivalent_members) if w.equivalent_members else w.short_name
        note = w.equivalent_note or f"等效 x{w.equivalent_count}"
        lines.append(
            f"                @Equivalent {{ members = {fmt_str(members_str)}; count = {fmt_int(w.equivalent_count)}; note = {fmt_str(note)}; }}"
        )
    lines.append(f"                :>> dx = {fmt_real(w.dx)}{_attr_suffix('dx', w.locked_attrs)}")
    lines.append(f"                :>> dz = {fmt_real(w.dz)}{_attr_suffix('dz', w.locked_attrs)}")
    lines.append(f"                :>> radius = {fmt_real(w.radius)}{_attr_suffix('radius', w.locked_attrs)}")
    lines.append(f"                :>> wheelMass = {fmt_real(w.wheel_mass)}{_attr_suffix('wheelMass', w.locked_attrs)}")
    if w.wheel_inertia_overridden or "wheelInertia" in w.locked_attrs:
        lines.append(
            f"                :>> wheelInertia = {fmt_real(w.wheel_inertia)}{_attr_suffix('wheelInertia', w.locked_attrs)}"
        )
    lines.append(f"                :>> driven = {fmt_bool(w.driven)}{_attr_suffix('driven', w.locked_attrs)}")
    lines.append(f"                :>> torqueLimit = {fmt_real(w.torque_limit)}{_attr_suffix('torqueLimit', w.locked_attrs)}")
    if not _is_close(w.bearing_damping, WHEEL_DEFAULTS["bearingDamping"]) or "bearingDamping" in w.locked_attrs:
        lines.append(
            f"                :>> bearingDamping = {fmt_real(w.bearing_damping)}{_attr_suffix('bearingDamping', w.locked_attrs)}"
        )
    if not _is_close(w.initial_rel_omega, WHEEL_DEFAULTS["initialRelOmega"]) or "initialRelOmega" in w.locked_attrs:
        lines.append(
            f"                :>> initialRelOmega = {fmt_real(w.initial_rel_omega)}{_attr_suffix('initialRelOmega', w.locked_attrs)}"
        )
    lines.append(f"                :>> contactK = {fmt_real(w.contact_k)}{_attr_suffix('contactK', w.locked_attrs)}")
    lines.append(f"                :>> contactC = {fmt_real(w.contact_c)}{_attr_suffix('contactC', w.locked_attrs)}")
    lines.append(f"                :>> frictionMu = {fmt_real(w.friction_mu)}{_attr_suffix('frictionMu', w.locked_attrs)}")
    lines.append(f"                :>> slipScale = {fmt_real(w.slip_scale)}{_attr_suffix('slipScale', w.locked_attrs)}")
    lines.append(f"                :>> role = {fmt_str(w.role)}{_attr_suffix('role', w.locked_attrs)}")
    lines.append("            }")
    return lines


def _format_mechanism(m: MechanismIR) -> list[str]:
    lines: list[str] = [
        f"            part <{m.short_name}> {m.id} : {m.kind} {{",
        f"                doc /* {fmt_doc_body(m.zh_name)} */",
    ]
    if m.kind == "SwingArm":
        lines.append(f"                :>> dx = {fmt_real(m.dx)}{_attr_suffix('dx', m.locked_attrs)}")
        lines.append(f"                :>> dz = {fmt_real(m.dz)}{_attr_suffix('dz', m.locked_attrs)}")
        if m.arm_dx is not None:
            lines.append(f"                :>> armDx = {fmt_real(m.arm_dx)}{_attr_suffix('armDx', m.locked_attrs)}")
        if m.arm_dz is not None and (not _is_close(m.arm_dz, SWING_ARM_DEFAULTS["armDz"]) or "armDz" in m.locked_attrs):
            lines.append(f"                :>> armDz = {fmt_real(m.arm_dz)}{_attr_suffix('armDz', m.locked_attrs)}")
        if m.phi_min_deg is not None:
            lines.append(f"                :>> phiMinDeg = {fmt_real(m.phi_min_deg)}{_attr_suffix('phiMinDeg', m.locked_attrs)}")
        if m.phi_max_deg is not None:
            lines.append(f"                :>> phiMaxDeg = {fmt_real(m.phi_max_deg)}{_attr_suffix('phiMaxDeg', m.locked_attrs)}")
        if m.phi_init_deg is not None:
            lines.append(f"                :>> phiInitDeg = {fmt_real(m.phi_init_deg)}{_attr_suffix('phiInitDeg', m.locked_attrs)}")
        if m.w_init is not None and (not _is_close(m.w_init, SWING_ARM_DEFAULTS["wInit"]) or "wInit" in m.locked_attrs):
            lines.append(f"                :>> wInit = {fmt_real(m.w_init)}{_attr_suffix('wInit', m.locked_attrs)}")
        if m.arm_mass is not None:
            lines.append(f"                :>> armMass = {fmt_real(m.arm_mass)}{_attr_suffix('armMass', m.locked_attrs)}")
        if m.arm_inertia is not None and (not _is_close(m.arm_inertia, SWING_ARM_DEFAULTS["armInertia"]) or "armInertia" in m.locked_attrs):
            lines.append(f"                :>> armInertia = {fmt_real(m.arm_inertia)}{_attr_suffix('armInertia', m.locked_attrs)}")
        if m.arm_cm_dx is not None and (m.arm_cm_dx_overridden or "armCmDx" in m.locked_attrs):
            lines.append(f"                :>> armCmDx = {fmt_real(m.arm_cm_dx)}{_attr_suffix('armCmDx', m.locked_attrs)}")
        if m.arm_cm_dz is not None and (m.arm_cm_dz_overridden or "armCmDz" in m.locked_attrs):
            lines.append(f"                :>> armCmDz = {fmt_real(m.arm_cm_dz)}{_attr_suffix('armCmDz', m.locked_attrs)}")
        if m.max_torque is not None:
            lines.append(f"                :>> maxTorque = {fmt_real(m.max_torque)}{_attr_suffix('maxTorque', m.locked_attrs)}")
        if m.max_omega is not None:
            lines.append(f"                :>> maxOmega = {fmt_real(m.max_omega)}{_attr_suffix('maxOmega', m.locked_attrs)}")
        for attr_name, val in (
            ("kp", m.kp),
            ("kw", m.kw),
            ("jointDamping", m.joint_damping),
            ("stopStiffness", m.stop_stiffness),
            ("stopDamping", m.stop_damping),
        ):
            if val is not None and (not _is_close(val, SWING_ARM_DEFAULTS[attr_name]) or attr_name in m.locked_attrs):
                lines.append(f"                :>> {attr_name} = {fmt_real(val)}{_attr_suffix(attr_name, m.locked_attrs)}")
    else:
        # Slider
        if not _is_close(m.dx, SLIDER_DEFAULTS["dx"]) or "dx" in m.locked_attrs:
            lines.append(f"                :>> dx = {fmt_real(m.dx)}{_attr_suffix('dx', m.locked_attrs)}")
        if not _is_close(m.dz, SLIDER_DEFAULTS["dz"]) or "dz" in m.locked_attrs:
            lines.append(f"                :>> dz = {fmt_real(m.dz)}{_attr_suffix('dz', m.locked_attrs)}")
        if m.axis_x is not None:
            lines.append(f"                :>> axisX = {fmt_real(m.axis_x)}{_attr_suffix('axisX', m.locked_attrs)}")
        if m.axis_z is not None:
            lines.append(f"                :>> axisZ = {fmt_real(m.axis_z)}{_attr_suffix('axisZ', m.locked_attrs)}")
        if m.s_min is not None:
            lines.append(f"                :>> sMin = {fmt_real(m.s_min)}{_attr_suffix('sMin', m.locked_attrs)}")
        if m.s_max is not None:
            lines.append(f"                :>> sMax = {fmt_real(m.s_max)}{_attr_suffix('sMax', m.locked_attrs)}")
        if m.s_init is not None:
            lines.append(f"                :>> sInit = {fmt_real(m.s_init)}{_attr_suffix('sInit', m.locked_attrs)}")
        if m.v_init is not None and (not _is_close(m.v_init, SLIDER_DEFAULTS["vInit"]) or "vInit" in m.locked_attrs):
            lines.append(f"                :>> vInit = {fmt_real(m.v_init)}{_attr_suffix('vInit', m.locked_attrs)}")
        if m.slider_mass is not None:
            lines.append(f"                :>> sliderMass = {fmt_real(m.slider_mass)}{_attr_suffix('sliderMass', m.locked_attrs)}")
        for attr_name, val in (
            ("sliderInertia", m.slider_inertia),
            ("sliderCmX", m.slider_cm_x),
            ("sliderCmZ", m.slider_cm_z),
        ):
            if val is not None and (not _is_close(val, SLIDER_DEFAULTS[attr_name]) or attr_name in m.locked_attrs):
                lines.append(f"                :>> {attr_name} = {fmt_real(val)}{_attr_suffix(attr_name, m.locked_attrs)}")
        if m.max_force is not None:
            lines.append(f"                :>> maxForce = {fmt_real(m.max_force)}{_attr_suffix('maxForce', m.locked_attrs)}")
        if m.max_speed is not None:
            lines.append(f"                :>> maxSpeed = {fmt_real(m.max_speed)}{_attr_suffix('maxSpeed', m.locked_attrs)}")
        for attr_name, val in (
            ("kp", m.kp),
            ("kv", m.kv),
            ("jointDamping", m.joint_damping),
            ("stopStiffness", m.stop_stiffness),
            ("stopDamping", m.stop_damping),
        ):
            if val is not None and (not _is_close(val, SLIDER_DEFAULTS[attr_name]) or attr_name in m.locked_attrs):
                lines.append(f"                :>> {attr_name} = {fmt_real(val)}{_attr_suffix(attr_name, m.locked_attrs)}")
    lines.append("            }")
    return lines


def _format_connection(conn: ConnectionIR) -> list[str]:
    header = (
        f"            connection <{conn.short_name}> {conn.id} : {conn.joint_type} "
        f"connect {conn.source_part}.{conn.source_port} to {conn.target_part}.{conn.target_port}"
    )
    if len(conn.merged_members) > 1:
        members_str = ", ".join(conn.merged_members)
        note = conn.equivalent_note or "合并等效关节"
        return [
            f"{header} {{",
            f"                @Equivalent {{ members = {fmt_str(members_str)}; count = {fmt_int(len(conn.merged_members))}; note = {fmt_str(note)}; }}",
            "            }",
        ]
    return [f"{header};"]


def _format_vehicle(ir: VehicleModelIR) -> list[str]:
    lines: list[str] = [
        "    package Vehicle {",
        "        private import Library::*;",
        "",
        "        part def ClimbingVehicle {",
        f"            @BackendHint {{ backend = {fmt_str(ir.backend_hint)}; }}",
    ]
    lines.extend(_format_chassis(ir.chassis))
    if ir.payload is not None:
        lines.extend(_format_payload(ir.payload))
    for w in ir.wheels:
        lines.extend(_format_wheel(w))
    for m in ir.mechanisms:
        lines.extend(_format_mechanism(m))
    if ir.connections:
        lines.append("")
        for conn in ir.connections:
            lines.extend(_format_connection(conn))
    lines.extend([
        "        }",
        "    }",
    ])
    return lines


def _format_requirements(reqs: list[RequirementIR], verifs: list[VerificationIR]) -> list[str]:
    lines: list[str] = [
        "    package Requirements {",
        "        private import Library::*;",
        "        private import Vehicle::*;",
        "",
    ]
    for req in reqs:
        lines.append(f"        requirement def <{req.short_name}> {req.def_name} {{")
        if req.doc:
            lines.append(f"            doc /* {fmt_doc_body(req.doc)} */")
        lines.append(
            f"            @JudgeBinding {{ metricKey = {fmt_str(req.judge_metric_key)}; "
            f"unitScale = {fmt_real(req.judge_unit_scale)}; autoVerifiable = {fmt_bool(req.auto_verifiable)}; }}"
        )
        lines.append(f"            subject {req.subject_name} : {req.subject_type};")
        if req.metric_attr_name:
            lines.append(f"            attribute {req.metric_attr_name} : {req.metric_attr_type};")
        for pk, pv in req.extra_params.items():
            lines.append(f"            attribute {pk} : Real = {fmt_real(pv)}{_attr_suffix(pk, req.locked_attrs)}")
        if req.constraint_expr:
            lines.append(f"            require constraint {{ {req.constraint_expr} }}")
        lines.append("        }")
    if reqs:
        lines.append("")
        lines.append("        part vehicle : ClimbingVehicle;")
        for req in reqs:
            lines.append(f"        requirement {req.usage_name} : {req.def_name};")
        for req in reqs:
            lines.append(f"        satisfy {req.usage_name} by vehicle;")
    if verifs:
        lines.append("")
        for verif in verifs:
            lines.append(f"        verification def {verif.def_name} {{")
            lines.append(f"            subject {verif.subject_name} : {verif.subject_type};")
            lines.append("            objective {")
            for req_usage in verif.verified_reqs:
                lines.append(f"                verify {req_usage};")
            lines.append("            }")
            lines.append("        }")
    lines.append("    }")
    return lines


def format_sysml(ir: VehicleModelIR) -> str:
    """Format a ``VehicleModelIR`` deterministically into five-package SysML v2 source."""
    lines: list[str] = [
        f"package {ir.package_name} {{",
        f"    doc /* {fmt_doc_body(ir.doc)} */",
        "    private import ScalarValues::*;",
        "",
    ]
    lines.extend(_format_library(ir))
    lines.append("")
    lines.extend(_format_environment(ir.terrain))
    lines.append("")
    lines.extend(_format_solver(ir.solver))
    lines.append("")
    lines.extend(_format_vehicle(ir))
    lines.append("")
    lines.extend(_format_requirements(ir.requirements, ir.verifications))
    lines.append("}")
    return "\n".join(lines) + "\n"
