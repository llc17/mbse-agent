"""Domain-independent V15 Generic SysML v2 Intermediate Representation (IR).

Supports multi-port systems with ``item def``, ``port def`` (``in``/``out``/``inout``),
conjugated port usages (``~PortDef``), ``interface def`` / ``interface ... connect``,
3-segment ``flow ... of ... from unit.port.feature to unit.port.feature``,
requirements with ``@JudgeBinding``, verifications, and full ``SourceSpan`` / ``value_span``.
Zero dependency on ``v14_*`` or any concrete domain pack.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import re
from typing import Any, Iterator

from .parser import SourceSpan

_RE_DATA_LINK = re.compile(
    r"\b(?:data|datalink|telemetry|nav|gps|gnss|radio|uplink|downlink|uart|can|canbus|i2c|spi|eth|ethernet|mavlink|sbus|ibus|rs232|rs485)\b"
)
_RE_CONTROL_SIGNAL = re.compile(r"\b(?:signal|pwm|control|ctrl|dshot|oneshot|ppm|cmd)\b")
_RE_LOGIC_POWER = re.compile(r"\b(?:logic|aux|bec|3v3|3\.3v|5v|12v)\b")
_RE_POWER_BUS = re.compile(r"\b(?:power|dcbus|pwr|phase|battery|bat|vbat|bus)\b")
_RE_MECH_LOAD = re.compile(
    r"\b(?:mech|mount|rotor|force|torque|shaft|thrust|hub|joint|revolute|prismatic|fixed)\b"
)


def _tokenize_domain_text(text: str) -> str:
    """Split CamelCase / snake_case identifiers into lowercase word-boundary tokens.

    Preserves voltage tokens such as ``5v``, ``12v``, ``25v`` and protocol tokens like ``i2c`` / ``rs485``.
    """
    s = re.sub(r"[_/\-]+", " ", text)
    s = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", s)
    s = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", s)
    s = re.sub(r"(?<=[a-zA-Z])(?=\d+(?:\.\d+)?[vV](?:\b|(?=[A-Z_])))", " ", s)
    s = re.sub(r"(?<=\d[vV])(?=[A-Z][a-z])", " ", s)
    return s.lower()


def _normalize_explicit_domain(raw: str) -> str:
    cleaned = raw.strip().lower()
    if not cleaned:
        return ""
    return cleaned


def flip_direction(direction: str) -> str:
    """Invert SysML v2 port feature direction for conjugated (``~``) ports."""
    d = direction.strip().lower()
    if d == "in":
        return "out"
    if d == "out":
        return "in"
    if d == "inout":
        return "inout"
    return ""


def infer_port_category(
    port_def_name: str,
    item_types: list[str] | tuple[str, ...] = (),
    *,
    explicit_domain: str = "",
) -> str:
    """Classify a port into a canonical visual/engineering category.

    Priority: explicit ``@PortDomain`` metadata > word-boundary heuristics
    (``data_link`` before ``power_bus`` so ``CanBusPort`` / ``I2cBusPort`` are data links,
    and ``\\b5v\\b`` so ``PowerBus25VPort`` is ``power_bus`` instead of ``logic_power``).
    """
    exp = _normalize_explicit_domain(explicit_domain)
    if exp:
        return exp
    hay = _tokenize_domain_text(" ".join([port_def_name, *item_types]))
    if _RE_DATA_LINK.search(hay):
        return "data_link"
    if _RE_CONTROL_SIGNAL.search(hay):
        return "control_signal"
    if _RE_LOGIC_POWER.search(hay):
        return "logic_power"
    if _RE_POWER_BUS.search(hay):
        return "power_bus"
    if _RE_MECH_LOAD.search(hay):
        return "mech_load"
    return "generic"


def infer_interface_category(
    interface_def_name: str,
    src_port_category: str = "",
    tgt_port_category: str = "",
    *,
    explicit_domain: str = "",
) -> str:
    """Classify an interface edge into a visual/semantic category.

    Unknown interfaces fall back to ``"generic"`` rather than forcing ``"mech_load"``.
    """
    exp = _normalize_explicit_domain(explicit_domain)
    if exp:
        return exp
    hay = _tokenize_domain_text(interface_def_name)
    if _RE_DATA_LINK.search(hay):
        return "data_link"
    if _RE_CONTROL_SIGNAL.search(hay):
        return "control_signal"
    if _RE_LOGIC_POWER.search(hay):
        return "logic_power"
    if _RE_POWER_BUS.search(hay):
        return "power_bus"
    if _RE_MECH_LOAD.search(hay):
        return "mech_load"
    if src_port_category and src_port_category != "generic":
        return src_port_category
    if tgt_port_category and tgt_port_category != "generic":
        return tgt_port_category
    return "generic"


@dataclass
class ItemDefIR:
    name: str
    attributes: dict[str, str] = field(default_factory=dict)  # attr_name -> type_name
    doc: str = ""
    span: SourceSpan | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PortFeatureIR:
    name: str
    direction: str = ""  # "in" | "out" | "inout" | ""
    item_type: str = ""
    span: SourceSpan | None = None

    def conjugated_copy(self) -> PortFeatureIR:
        return PortFeatureIR(
            name=self.name,
            direction=flip_direction(self.direction),
            item_type=self.item_type,
            span=self.span,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PortDefIR:
    name: str
    features: list[PortFeatureIR] = field(default_factory=list)
    doc: str = ""
    explicit_domain: str = ""
    span: SourceSpan | None = None

    def primary_direction(self, *, conjugated: bool = False) -> str:
        dirs = {
            (flip_direction(f.direction) if conjugated else f.direction)
            for f in self.features
            if f.direction
        }
        if not dirs:
            return ""
        if len(dirs) == 1:
            return next(iter(dirs))
        return "inout"

    def feature_map(self, *, conjugated: bool = False) -> dict[str, PortFeatureIR]:
        if conjugated:
            return {f.name: f.conjugated_copy() for f in self.features}
        return {f.name: f for f in self.features}

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PortUsageIR:
    name: str
    port_def_name: str
    conjugated: bool = False
    effective_direction: str = ""  # "in" | "out" | "inout" | ""
    effective_features: list[PortFeatureIR] = field(default_factory=list)
    category: str = "generic"
    explicit_domain: str = ""
    span: SourceSpan | None = None

    def feature_by_name(self, feature_name: str) -> PortFeatureIR | None:
        for f in self.effective_features:
            if f.name == feature_name:
                return f
        return None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class GenericScalarAttr:
    name: str
    path: str  # e.g. "airframe.dryMassKg" or "Mission.payloadMassKg"
    owner_id: str
    type_name: str = ""
    value: Any = None
    raw_expr: str = ""
    is_redef: bool = False
    is_default: bool = False
    locked: bool = False
    lock_source: str | None = None
    origin_level: str | None = None  # "L0" | "L1" | "L2" | "user" | "derived" | None
    origin_ref: str | None = None
    attr_span: SourceSpan | None = None
    value_span: SourceSpan | None = None
    origin_meta_span: SourceSpan | None = None
    origin_has_ref_id: bool = False
    locked_meta_span: SourceSpan | None = None
    body_span: SourceSpan | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PartDefIR:
    name: str
    doc: str = ""
    default_attrs: dict[str, GenericScalarAttr] = field(default_factory=dict)
    ports: list[PortUsageIR] = field(default_factory=list)
    is_composite: bool = False
    span: SourceSpan | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class UnitNode:
    short_name: str
    usage_name: str
    def_name: str
    doc: str = ""
    attrs: dict[str, GenericScalarAttr] = field(default_factory=dict)
    ports: list[PortUsageIR] = field(default_factory=list)
    equivalent_count: int = 1
    equivalent_members: list[str] = field(default_factory=list)
    equivalent_note: str = ""
    parent_unit: str | None = None
    children: list[UnitNode] = field(default_factory=list)
    span: SourceSpan | None = None

    def port_by_name(self, port_name: str) -> PortUsageIR | None:
        for p in self.ports:
            if p.name == port_name:
                return p
        return None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class InterfaceEndDefIR:
    name: str
    port_def_name: str
    conjugated: bool = False
    span: SourceSpan | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class InterfaceDefIR:
    name: str
    ends: list[InterfaceEndDefIR] = field(default_factory=list)
    doc: str = ""
    explicit_domain: str = ""
    span: SourceSpan | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class InterfaceEdge:
    short_name: str
    usage_name: str
    interface_def_name: str
    source_unit: str
    source_port: str
    target_unit: str
    target_port: str
    kind: str = "interface"  # "interface" | "connection"
    category: str = "generic"
    span: SourceSpan | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FlowEdge:
    short_name: str
    usage_name: str
    item_name: str
    source_unit: str
    source_port: str
    source_feature: str
    target_unit: str
    target_port: str
    target_feature: str
    span: SourceSpan | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RequirementNode:
    short_name: str
    def_name: str
    usage_name: str = ""
    doc: str = ""
    subject_name: str = ""
    subject_type: str = ""
    metric_attr_name: str | None = None
    metric_attr_type: str = "Real"
    constraint_expr: str | None = None
    judge_metric_key: str = ""
    judge_unit_scale: float = 1.0
    auto_verifiable: bool = True
    satisfied_by: list[str] = field(default_factory=list)
    verified_by: list[str] = field(default_factory=list)
    span: SourceSpan | None = None
    usage_span: SourceSpan | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class VerificationNode:
    def_name: str
    subject_name: str = ""
    subject_type: str = ""
    verified_reqs: list[str] = field(default_factory=list)
    span: SourceSpan | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class GenericSystemIR:
    package_name: str
    doc: str = ""
    system_def_name: str = ""
    backend_hint: str = ""
    mode: str = "v15_generic_subset"  # "v15_generic_subset" | "readonly_non_subset"
    readonly_non_subset: bool = False
    non_subset_reasons: list[str] = field(default_factory=list)
    item_defs: dict[str, ItemDefIR] = field(default_factory=dict)
    port_defs: dict[str, PortDefIR] = field(default_factory=dict)
    interface_defs: dict[str, InterfaceDefIR] = field(default_factory=dict)
    part_defs: dict[str, PartDefIR] = field(default_factory=dict)
    mission_attrs: dict[str, GenericScalarAttr] = field(default_factory=dict)
    units: list[UnitNode] = field(default_factory=list)
    system_usages: dict[str, str] = field(default_factory=dict)  # e.g. {"uav": "QuadrotorS500"}
    interfaces: list[InterfaceEdge] = field(default_factory=list)
    flows: list[FlowEdge] = field(default_factory=list)
    requirements: list[RequirementNode] = field(default_factory=list)
    verifications: list[VerificationNode] = field(default_factory=list)
    package_spans: dict[str, SourceSpan] = field(default_factory=dict)
    system_def_span: SourceSpan | None = None
    # Exact AST telemetry counters for lossless extraction verification
    part_usage_count: int = 0
    port_decl_count: int = 0
    feature_value_total: int = 0
    feature_value_extracted: int = 0
    # Validation helper metadata captured during AST traversal
    raw_identifiers: list[tuple[str, str, SourceSpan | None]] = field(default_factory=list)
    raw_short_names: list[tuple[str, str, SourceSpan | None]] = field(default_factory=list)
    raw_duplicate_ports: list[tuple[str, str, SourceSpan | None]] = field(default_factory=list)
    raw_satisfy_refs: list[tuple[str, str, SourceSpan | None]] = field(default_factory=list)
    raw_verify_refs: list[tuple[str, str, SourceSpan | None]] = field(default_factory=list)

    def iter_all_units(self) -> Iterator[UnitNode]:
        """Yield top-level units and all nested descendant units in pre-order."""
        def _walk(nodes: list[UnitNode]) -> Iterator[UnitNode]:
            for node in nodes:
                yield node
                if node.children:
                    yield from _walk(node.children)
        yield from _walk(self.units)

    def unit_map(self) -> dict[str, UnitNode]:
        """Map unit names (and full dotted paths for nested units) to ``UnitNode``."""
        mapping: dict[str, UnitNode] = {}

        def _visit(nodes: list[UnitNode], prefix: str) -> None:
            for u in nodes:
                full = f"{prefix}.{u.usage_name}" if prefix else u.usage_name
                mapping[full] = u
                if u.usage_name not in mapping:
                    mapping[u.usage_name] = u
                if u.children:
                    _visit(u.children, full)

        _visit(self.units, "")
        return mapping

    def find_scalar(self, path: str) -> GenericScalarAttr | None:
        """Locate a scalar attribute by canonical path (``unit.attr``, ``parent.child.attr``, ``Mission.attr``, ``PartDef.attr``)."""
        if path in self.mission_attrs:
            return self.mission_attrs[path]
        if "." in path:
            owner_path, attr_name = path.rsplit(".", 1)
            umap = self.unit_map()
            if owner_path in umap and attr_name in umap[owner_path].attrs:
                return umap[owner_path].attrs[attr_name]
            for u in self.iter_all_units():
                if u.usage_name == owner_path or u.short_name == owner_path:
                    if attr_name in u.attrs:
                        return u.attrs[attr_name]
            if owner_path in self.part_defs and attr_name in self.part_defs[owner_path].default_attrs:
                return self.part_defs[owner_path].default_attrs[attr_name]
            for mk, mv in self.mission_attrs.items():
                if mk.lower() == path.lower() or (mv.owner_id == owner_path and mv.name == attr_name):
                    return mv
        return None

    def all_attr_paths(self) -> list[str]:
        paths: list[str] = list(self.mission_attrs.keys())
        for u in self.iter_all_units():
            for a in u.attrs.values():
                paths.append(a.path)
        return paths

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "v15_generic_ir_v1",
            "package_name": self.package_name,
            "doc": self.doc,
            "system_def_name": self.system_def_name,
            "backend_hint": self.backend_hint,
            "mode": self.mode,
            "readonly_non_subset": self.readonly_non_subset,
            "non_subset_reasons": list(self.non_subset_reasons),
            "counts": {
                "units": len(self.units),
                "part_usages": self.part_usage_count,
                "port_defs": len(self.port_defs),
                "port_decls": self.port_decl_count,
                "item_defs": len(self.item_defs),
                "interface_defs": len(self.interface_defs),
                "interfaces": len(self.interfaces),
                "flows": len(self.flows),
                "requirements": len(self.requirements),
                "verifications": len(self.verifications),
                "feature_value_total": self.feature_value_total,
                "feature_value_extracted": self.feature_value_extracted,
            },
            "item_defs": {k: v.to_dict() for k, v in self.item_defs.items()},
            "port_defs": {k: v.to_dict() for k, v in self.port_defs.items()},
            "interface_defs": {k: v.to_dict() for k, v in self.interface_defs.items()},
            "part_defs": {k: v.to_dict() for k, v in self.part_defs.items()},
            "mission_attrs": {k: v.to_dict() for k, v in self.mission_attrs.items()},
            "units": [u.to_dict() for u in self.units],
            "interfaces": [i.to_dict() for i in self.interfaces],
            "flows": [f.to_dict() for f in self.flows],
            "requirements": [r.to_dict() for r in self.requirements],
            "verifications": [v.to_dict() for v in self.verifications],
        }


__all__ = [
    "FlowEdge",
    "GenericScalarAttr",
    "GenericSystemIR",
    "InterfaceDefIR",
    "InterfaceEdge",
    "InterfaceEndDefIR",
    "ItemDefIR",
    "PartDefIR",
    "PortDefIR",
    "PortFeatureIR",
    "PortUsageIR",
    "RequirementNode",
    "UnitNode",
    "VerificationNode",
    "flip_direction",
    "infer_interface_category",
    "infer_port_category",
]
