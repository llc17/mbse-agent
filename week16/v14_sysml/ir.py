"""V14 Intermediate Representation (VehicleModelIR) and companion SpecAudit structures.

Strict single-source-of-truth invariants:
- ``ChassisIR`` stores ONLY direct input quantities (body_mass, pitch_inertia, initial state,
  damping, speed_target, speed_scale). It NEVER stores derived net chassis mass / cmX / cmZ /
  net pitch inertia (those are recomputed dynamically in M2 by the V13 physics validator).
- ``SpecAudit`` stores ONLY provenance, locking, modeling basis, control strategies, and
  natural-language engineering narratives. It NEVER duplicates physical parameter values.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from .parser import SourceSpan

# Frozen Library defaults aligned 1-to-1 with week14/multibody_schema.py & multibody_mapping.py.
DEFAULT_WHEEL_INERTIA_EXPR = "0.5 * wheelMass * radius ** 2"

WHEEL_DEFAULTS: dict[str, Any] = {
    "dx": 0.0,
    "dz": 0.0,
    "wheelMass": 1.0,
    "driven": True,
    "torqueLimit": 0.0,
    "bearingDamping": 0.0,
    "initialRelOmega": 0.0,
    "contactK": 60000.0,
    "contactC": 1200.0,
    "frictionMu": 0.9,
    "slipScale": 0.02,
    "role": "main",
}

SWING_ARM_DEFAULTS: dict[str, float] = {
    "dx": 0.0,
    "dz": 0.0,
    "armDz": 0.0,
    "phiInitDeg": 0.0,
    "wInit": 0.0,
    "armMass": 2.0,
    "armInertia": 0.015,
    "kp": 12.0,
    "kw": 200.0,
    "jointDamping": 0.8,
    "stopStiffness": 20000.0,
    "stopDamping": 60.0,
}

SLIDER_DEFAULTS: dict[str, float] = {
    "dx": 0.0,
    "dz": 0.0,
    "axisX": 0.0,
    "axisZ": -1.0,
    "sInit": 0.0,
    "vInit": 0.0,
    "sliderMass": 1.5,
    "sliderInertia": 0.005,
    "sliderCmX": 0.0,
    "sliderCmZ": 0.0,
    "kp": 12.0,
    "kv": 3000.0,
    "jointDamping": 15.0,
    "stopStiffness": 600000.0,
    "stopDamping": 1500.0,
}

CHASSIS_DEFAULTS: dict[str, float] = {
    "initialBodyX": 0.0,
    "initialPitch": 0.0,
    "initialVx": 0.0,
    "initialVz": 0.0,
    "initialPitchRate": 0.0,
    "bodyDamping": 0.0,
    "pitchDamping": 0.0,
}


@dataclass
class ScalarAttrSpan:
    """Span record for a single attribute declaration or redefinition."""

    attr_span: SourceSpan | None = None
    value_span: SourceSpan | None = None
    locked: bool = False
    lock_source: str | None = None


@dataclass
class ChassisIR:
    """Direct input quantities for the vehicle body (NO derived net chassis mass/cm/inertia)."""

    short_name: str = "P1"
    id: str = "chassis"
    zh_name: str = "车架总成"
    body_mass: float = 0.0
    pitch_inertia: float = 0.0
    initial_body_x: float = 0.0
    initial_body_z: float = 0.0
    initial_pitch: float = 0.0
    initial_vx: float = 0.0
    initial_vz: float = 0.0
    initial_pitch_rate: float = 0.0
    body_damping: float = 0.0
    pitch_damping: float = 0.0
    speed_target: float | None = None
    speed_scale: float | None = None
    ports: list[str] = field(default_factory=list)
    locked_attrs: dict[str, str] = field(default_factory=dict)  # attr_name -> lock source ("user")
    span: SourceSpan | None = None
    attr_spans: dict[str, ScalarAttrSpan] = field(default_factory=dict)


@dataclass
class PayloadIR:
    """Optional payload part merged into bodyMass."""

    short_name: str = "P2"
    id: str = "payload"
    zh_name: str = "任务载荷"
    equivalent_note: str = "已并入车身质量"
    equivalent_members: list[str] = field(default_factory=list)
    equivalent_count: int = 1
    span: SourceSpan | None = None


@dataclass
class WheelGroupIR:
    """One simulation equivalent wheel group (1-to-1 with V13MultiBody wheel / V13Planar wheel group)."""

    short_name: str
    id: str
    zh_name: str
    mount: str  # "chassis" or mechanism id
    dx: float
    dz: float
    radius: float
    wheel_mass: float
    wheel_inertia: float
    wheel_inertia_expr: str = DEFAULT_WHEEL_INERTIA_EXPR
    wheel_inertia_overridden: bool = False
    driven: bool = True
    torque_limit: float = 0.0
    bearing_damping: float = 0.0
    initial_rel_omega: float = 0.0
    contact_k: float = 60000.0
    contact_c: float = 1200.0
    friction_mu: float = 0.9
    slip_scale: float = 0.02
    equivalent_count: int = 2
    equivalent_members: list[str] = field(default_factory=list)
    equivalent_note: str = "左右等效 x2"
    role: str = "main"  # "main" | "auxiliary"
    locked_attrs: dict[str, str] = field(default_factory=dict)
    span: SourceSpan | None = None
    attr_spans: dict[str, ScalarAttrSpan] = field(default_factory=dict)


@dataclass
class MechanismIR:
    """Library-supported active mechanism: strictly ``SwingArm`` or ``Slider``."""

    short_name: str
    id: str
    zh_name: str
    kind: str  # "SwingArm" | "Slider"
    mount: str  # "chassis" or parent mechanism id
    dx: float = 0.0
    dz: float = 0.0
    # SwingArm fields
    arm_dx: float | None = None
    arm_dz: float | None = None
    phi_min_deg: float | None = None
    phi_max_deg: float | None = None
    phi_init_deg: float | None = None
    w_init: float | None = None
    arm_mass: float | None = None
    arm_inertia: float | None = None
    arm_cm_dx: float | None = None
    arm_cm_dz: float | None = None
    arm_cm_dx_overridden: bool = False
    arm_cm_dz_overridden: bool = False
    max_torque: float | None = None
    max_omega: float | None = None
    # Slider fields
    axis_x: float | None = None
    axis_z: float | None = None
    s_min: float | None = None
    s_max: float | None = None
    s_init: float | None = None
    v_init: float | None = None
    slider_mass: float | None = None
    slider_inertia: float | None = None
    slider_cm_x: float | None = None
    slider_cm_z: float | None = None
    max_force: float | None = None
    max_speed: float | None = None
    # Shared servo/joint/stop parameters
    kp: float | None = None
    kw: float | None = None  # SwingArm
    kv: float | None = None  # Slider
    joint_damping: float | None = None
    stop_stiffness: float | None = None
    stop_damping: float | None = None
    locked_attrs: dict[str, str] = field(default_factory=dict)
    span: SourceSpan | None = None
    attr_spans: dict[str, ScalarAttrSpan] = field(default_factory=dict)


@dataclass
class ConnectionIR:
    """Typed joint connection between ``source_part.source_port`` and ``target_part.target_port``."""

    short_name: str
    id: str
    joint_type: str  # "RevoluteJoint" | "PrismaticJoint" | "FixedJoint"
    source_part: str
    source_port: str
    target_part: str
    target_port: str
    merged_members: list[str] = field(default_factory=list)
    equivalent_note: str | None = None
    span: SourceSpan | None = None


@dataclass
class TerrainIR:
    """Environment gravity and 6-type terrain definition (including V13Planar mirror special steps)."""

    gravity: float = 9.81
    terrain_type: str = "平地"  # "纯上" | "纯下" | "双向对称" | "双向非对称" | "自定义折线" | "平地"
    step_count: int | None = None
    step_rise: float | None = None
    step_run: float | None = None
    step_drop: float | None = None
    first_riser_x: float | None = None
    first_drop_x: float | None = None
    landing_run: float | None = None
    # Variable step arrays
    rises: list[float] | None = None
    drops: list[float] | None = None
    gaps: list[float] | None = None
    up_rises: list[float] | None = None
    up_gaps: list[float] | None = None
    down_drops: list[float] | None = None
    down_gaps: list[float] | None = None
    # Custom polyline / flat ground
    faces: list[float] | None = None
    levels: list[float] | None = None
    flat_z: float | None = None
    # V13Planar bidirectional mirrored special last-two-step fields (lossless reversible)
    last_rise_19: float | None = None
    last_rise_20: float | None = None
    gap_19: float | None = None
    gap_20: float | None = None
    down_entry_x: float | None = None
    locked_attrs: dict[str, str] = field(default_factory=dict)
    span: SourceSpan | None = None
    attr_spans: dict[str, ScalarAttrSpan] = field(default_factory=dict)


@dataclass
class SolverIR:
    """ODE/DAE solver configuration."""

    solver_name: str = "DASSL"
    stop_time: float = 60.0
    output_interval: float = 0.01
    max_step: float = 0.001
    tolerance: float = 1e-6
    locked_attrs: dict[str, str] = field(default_factory=dict)
    span: SourceSpan | None = None
    attr_spans: dict[str, ScalarAttrSpan] = field(default_factory=dict)


@dataclass
class RequirementIR:
    """Verifiable or narrative requirement bound to V13 judge metrics."""

    short_name: str  # e.g. "R_INTRUSION", "R_MISSION"
    def_name: str  # e.g. "IntrusionLimit"
    usage_name: str  # e.g. "intrusionReq"
    doc: str  # strictly number-free qualitative text!
    subject_name: str = "vehicle"
    subject_type: str = "ClimbingVehicle"
    judge_metric_key: str = ""
    judge_unit_scale: float = 1.0  # factor converting judge value -> SI constraint unit (e.g. 0.001 for mm -> m)
    auto_verifiable: bool = True
    # Optional formal numeric constraint (None for procedural R_MISSION)
    metric_attr_name: str | None = None
    metric_attr_type: str = "Real"
    constraint_expr: str | None = None
    # Extra typed parameters (e.g., V13Planar R_MISSION lines upExitX / downExitX / exitBaselineX)
    extra_params: dict[str, float] = field(default_factory=dict)
    locked_attrs: dict[str, str] = field(default_factory=dict)
    span: SourceSpan | None = None
    usage_span: SourceSpan | None = None
    satisfy_span: SourceSpan | None = None
    attr_spans: dict[str, ScalarAttrSpan] = field(default_factory=dict)


@dataclass
class VerificationIR:
    """Verification case referencing verified requirement usages."""

    def_name: str = "SimulationJudge"
    subject_name: str = "vehicle"
    subject_type: str = "ClimbingVehicle"
    verified_reqs: list[str] = field(default_factory=list)
    span: SourceSpan | None = None


@dataclass
class CustomPartIR:
    """Non-library custom SysML part that stays strictly in SysML layer (not entered into physics model)."""

    short_name: str
    id: str
    part_type: str
    zh_name: str = ""
    entered_physics: bool = False
    note: str = "未进入物理模型"
    span: SourceSpan | None = None


@dataclass
class VehicleModelIR:
    """Canonical V14 IR extracted from or formatted into ``model.sysml``."""

    package_name: str
    doc: str
    mode: str = "v14_subset"  # "v14_subset" | "readonly_non_subset"
    backend_hint: str = "V13MultiBody"  # "V13Planar" | "V13MultiBody"
    non_subset_reasons: list[str] = field(default_factory=list)
    chassis: ChassisIR = field(default_factory=ChassisIR)
    payload: PayloadIR | None = None
    wheels: list[WheelGroupIR] = field(default_factory=list)
    mechanisms: list[MechanismIR] = field(default_factory=list)
    connections: list[ConnectionIR] = field(default_factory=list)
    terrain: TerrainIR = field(default_factory=TerrainIR)
    solver: SolverIR = field(default_factory=SolverIR)
    requirements: list[RequirementIR] = field(default_factory=list)
    verifications: list[VerificationIR] = field(default_factory=list)
    custom_parts: list[CustomPartIR] = field(default_factory=list)
    # Package-level spans for view/code linking
    package_spans: dict[str, SourceSpan] = field(default_factory=dict)
    # Library definition spans (Chassis, Wheel, SwingArm, Slider, Payload, Joints, MountPort)
    definition_spans: dict[str, SourceSpan] = field(default_factory=dict)
    # Additional parsed references/types discovered in raw SysML for validator checks
    raw_part_types: dict[str, str] = field(default_factory=dict)  # part_id -> type_name
    raw_defined_types: set[str] = field(default_factory=set)
    raw_type_ports: dict[str, set[str]] = field(default_factory=dict)  # type_name -> port names
    raw_missing_required: dict[str, list[str]] = field(default_factory=dict)
    raw_all_docs: list[tuple[str, str, SourceSpan | None]] = field(default_factory=list)  # (owner, text, span)
    raw_duplicate_ids: list[str] = field(default_factory=list)
    raw_duplicate_short_names: list[str] = field(default_factory=list)
    raw_expressions: dict[str, str] = field(default_factory=dict)  # attr path -> expr string
    raw_unconnected_parts: list[str] = field(default_factory=list)
    raw_satisfy_refs: list[tuple[str, str, SourceSpan | None]] = field(default_factory=list)  # (req_usage, subject, span)
    raw_req_subjects: set[str] = field(default_factory=set)

    def all_short_names(self) -> set[str]:
        names: set[str] = {self.chassis.short_name}
        if self.payload is not None:
            names.add(self.payload.short_name)
        for w in self.wheels:
            names.add(w.short_name)
        for m in self.mechanisms:
            names.add(m.short_name)
        for c in self.connections:
            names.add(c.short_name)
        for r in self.requirements:
            names.add(r.short_name)
        for cp in self.custom_parts:
            if cp.short_name:
                names.add(cp.short_name)
        return names

    def all_attr_paths(self) -> set[str]:
        """Return every valid canonical dot-path attribute key in this IR."""
        paths: set[str] = set()
        for attr in (
            "bodyMass", "pitchInertia", "initialBodyX", "initialBodyZ", "initialPitch",
            "initialVx", "initialVz", "initialPitchRate", "bodyDamping", "pitchDamping",
            "speedTarget", "speedScale",
        ):
            paths.add(f"{self.chassis.id}.{attr}")
        for w in self.wheels:
            for attr in (
                "dx", "dz", "radius", "wheelMass", "wheelInertia", "driven", "torqueLimit",
                "bearingDamping", "initialRelOmega", "contactK", "contactC", "frictionMu",
                "slipScale", "role",
            ):
                paths.add(f"{w.id}.{attr}")
        for m in self.mechanisms:
            if m.kind == "SwingArm":
                attrs = (
                    "dx", "dz", "armDx", "armDz", "phiMinDeg", "phiMaxDeg", "phiInitDeg",
                    "wInit", "armMass", "armInertia", "armCmDx", "armCmDz", "maxTorque",
                    "maxOmega", "kp", "kw", "jointDamping", "stopStiffness", "stopDamping",
                )
            else:
                attrs = (
                    "dx", "dz", "axisX", "axisZ", "sMin", "sMax", "sInit", "vInit",
                    "sliderMass", "sliderInertia", "sliderCmX", "sliderCmZ", "maxForce",
                    "maxSpeed", "kp", "kv", "jointDamping", "stopStiffness", "stopDamping",
                )
            for attr in attrs:
                paths.add(f"{m.id}.{attr}")
        for attr in (
            "gravity", "terrainType", "stepCount", "stepRise", "stepRun", "stepDrop",
            "firstRiserX", "firstDropX", "landingRun", "rises", "drops", "gaps",
            "upRises", "upGaps", "downDrops", "downGaps", "faces", "levels", "flatZ",
            "lastRise19", "lastRise20", "gap19", "gap20", "downEntryX",
        ):
            paths.add(f"environment.{attr}")
        for attr in ("solverName", "stopTime", "outputInterval", "maxStep", "tolerance"):
            paths.add(f"solver.{attr}")
        for req in self.requirements:
            for pk in req.extra_params:
                paths.add(f"{req.short_name}.{pk}")
        return paths

    def to_dict(self) -> dict[str, Any]:
        """Serialize IR to JSON-safe dictionary (omitting internal transient raw_* validator buffers)."""
        data = {
            "schema": "v14_vehicle_ir_v1",
            "package_name": self.package_name,
            "doc": self.doc,
            "mode": self.mode,
            "backend_hint": self.backend_hint,
            "non_subset_reasons": list(self.non_subset_reasons),
            "chassis": asdict(self.chassis),
            "payload": asdict(self.payload) if self.payload is not None else None,
            "wheels": [asdict(w) for w in self.wheels],
            "mechanisms": [asdict(m) for m in self.mechanisms],
            "connections": [asdict(c) for c in self.connections],
            "terrain": asdict(self.terrain),
            "solver": asdict(self.solver),
            "requirements": [asdict(r) for r in self.requirements],
            "verifications": [asdict(v) for v in self.verifications],
            "custom_parts": [asdict(cp) for cp in self.custom_parts],
            "package_spans": {k: v.to_dict() for k, v in self.package_spans.items()},
            "definition_spans": {k: v.to_dict() for k, v in self.definition_spans.items()},
        }
        return data


@dataclass
class SpecAudit:
    """Companion audit record (`spec_audit.json`) with ZERO physical numeric duplication."""

    schema: str = "v14_spec_audit_v1"
    project: str = ""
    backend_hint: str = "V13MultiBody"
    provenance: dict[str, Any] = field(default_factory=dict)
    modeling_basis: dict[str, Any] = field(default_factory=dict)  # inertia_basis, etc.
    locked_keys: dict[str, dict[str, Any]] = field(default_factory=dict)  # sysml attr path -> lock metadata
    part_audit: dict[str, dict[str, Any]] = field(default_factory=dict)  # short_name -> non-numeric metadata
    connection_audit: dict[str, dict[str, Any]] = field(default_factory=dict)  # short_name -> non-numeric metadata
    wheel_audit: dict[str, dict[str, Any]] = field(default_factory=dict)  # short_name -> per-wheel torque derivation provenance
    mechanism_audit: dict[str, dict[str, Any]] = field(default_factory=dict)  # short_name -> control_mode & action_strategy
    field_sources: list[dict[str, Any]] = field(default_factory=list)  # from 字段清单 without numeric values
    narrative: dict[str, Any] = field(default_factory=dict)  # task_summary, business_time_limit, min_speed, clarifications, applicability_and_unknowns
    mission_criteria: list[dict[str, Any]] = field(default_factory=list)  # from 完成判据
    engineering_notes: dict[str, Any] = field(default_factory=dict)  # spatial_layout, mass_and_inertia, drive_and_operation, simulation_expression, required_observations

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "SpecAudit":
        if not isinstance(data, dict):
            return cls()
        return cls(
            schema=str(data.get("schema", "v14_spec_audit_v1")),
            project=str(data.get("project", "")),
            backend_hint=str(data.get("backend_hint", "V13MultiBody")),
            provenance=dict(data.get("provenance") or {}),
            modeling_basis=dict(data.get("modeling_basis") or {}),
            locked_keys=dict(data.get("locked_keys") or {}),
            part_audit=dict(data.get("part_audit") or {}),
            connection_audit=dict(data.get("connection_audit") or {}),
            wheel_audit=dict(data.get("wheel_audit") or {}),
            mechanism_audit=dict(data.get("mechanism_audit") or {}),
            field_sources=list(data.get("field_sources") or []),
            narrative=dict(data.get("narrative") or {}),
            mission_criteria=list(data.get("mission_criteria") or []),
            engineering_notes=dict(data.get("engineering_notes") or {}),
        )
