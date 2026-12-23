"""Lightweight domain-independent eIDS view data model (``eids_view.json``).

Canonical authority remains ``model.sysml``; ``eids_view.json`` is a deterministic,
unidirectional projection with explicit ``value_origin`` (``L0|L1|L2|user|derived``),
``EXT`` field tagging, and 16-hex SHA-256 ``value_hash`` provenance.
Zero dependency on ``v14_*``.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import json
from pathlib import Path
from typing import Any

EIDS_SCHEMA_VERSION = "v15_eids_v1"
EIDS_AUTHORITY = "model.sysml"
VALID_VALUE_ORIGINS: frozenset[str] = frozenset({"L0", "L1", "L2", "user", "derived"})


def compute_value_hash(
    unit_id: str,
    field_key: str,
    value_text: str,
    value_origin: str,
) -> str:
    """Compute a deterministic 16-hex-character SHA-256 digest for one eIDS scalar record."""
    payload = json.dumps(
        {
            "unit_id": str(unit_id),
            "field_key": str(field_key),
            "value_text": str(value_text),
            "value_origin": str(value_origin),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


@dataclass
class EidsUnit:
    unit_id: str
    short_name: str = ""
    def_name: str = ""
    display_name: str = ""
    category: str = "unit"
    equivalent_count: int = 1
    equivalent_members: list[str] = field(default_factory=list)
    equivalent_note: str = ""
    doc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EidsField:
    field_key: str
    display_name: str = ""
    data_type: str = "Real"
    unit: str = ""
    is_ext: bool = False
    scope: str = "unit"
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EidsValue:
    unit_id: str
    field_key: str
    value_text: str
    raw_value: Any = None
    value_type: str = "Real"
    value_origin: str = ""  # "L0" | "L1" | "L2" | "user" | "derived"
    origin_ref: str = ""
    locked: bool = False
    lock_source: str = ""
    value_hash: str = ""
    source_line: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EidsPort:
    port_id: str
    unit_id: str
    port_name: str
    port_def: str
    direction: str = ""
    conjugated: bool = False
    category: str = "generic"
    item_types: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EidsItem:
    item_id: str
    name: str
    attributes: dict[str, str] = field(default_factory=dict)
    doc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EidsInterface:
    interface_id: str
    short_name: str
    usage_name: str
    interface_def: str
    source_unit: str
    source_port: str
    target_unit: str
    target_port: str
    category: str = "mech_load"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EidsFlow:
    flow_id: str
    short_name: str
    item_name: str
    source_unit: str
    source_port: str
    source_feature: str
    target_unit: str
    target_port: str
    target_feature: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EidsRequirement:
    req_id: str
    short_name: str
    def_name: str
    usage_name: str = ""
    doc: str = ""
    constraint_expr: str = ""
    judge_metric_key: str = ""
    judge_unit_scale: float = 1.0
    auto_verifiable: bool = True
    verify_status: str = "NOT_RUN"
    measured_value: str = ""
    margin: float | None = None
    scenario_results: dict[str, Any] = field(default_factory=dict)
    eval_detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EidsVerificationCase:
    case_id: str
    def_name: str
    subject_name: str = ""
    subject_type: str = ""
    verified_reqs: list[str] = field(default_factory=list)
    status: str = "NOT_RUN"
    scenario_count: int = 0
    pass_count: int = 0
    fail_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EidsTraceLink:
    link_id: str
    link_type: str  # "satisfy" | "verify" | "interface" | "flow"
    source_id: str
    target_id: str
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EidsValidationFinding:
    rule_id: str  # "EIDS-01" | "EIDS-02" | "EIDS-03" | custom domain hook id
    severity: str  # "ERROR" | "WARN" | "INFO"
    target: str
    message: str
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EidsView:
    domain: str
    schema_version: str = EIDS_SCHEMA_VERSION
    authority: str = EIDS_AUTHORITY
    meta: dict[str, Any] = field(default_factory=dict)
    units: list[EidsUnit] = field(default_factory=list)
    fields: list[EidsField] = field(default_factory=list)
    values: list[EidsValue] = field(default_factory=list)
    ports: list[EidsPort] = field(default_factory=list)
    items: list[EidsItem] = field(default_factory=list)
    interfaces: list[EidsInterface] = field(default_factory=list)
    flows: list[EidsFlow] = field(default_factory=list)
    requirements: list[EidsRequirement] = field(default_factory=list)
    verification_cases: list[EidsVerificationCase] = field(default_factory=list)
    trace_links: list[EidsTraceLink] = field(default_factory=list)
    validations: list[EidsValidationFinding] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "authority": self.authority,
            "domain": self.domain,
            "meta": dict(self.meta),
            "units": [u.to_dict() for u in self.units],
            "fields": [f.to_dict() for f in self.fields],
            "values": [v.to_dict() for v in self.values],
            "ports": [p.to_dict() for p in self.ports],
            "items": [it.to_dict() for it in self.items],
            "interfaces": [i.to_dict() for i in self.interfaces],
            "flows": [fl.to_dict() for fl in self.flows],
            "requirements": [r.to_dict() for r in self.requirements],
            "verification_cases": [vc.to_dict() for vc in self.verification_cases],
            "trace_links": [tl.to_dict() for tl in self.trace_links],
            "validations": [vf.to_dict() for vf in self.validations],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EidsView:
        return cls(
            schema_version=str(data.get("schema_version", EIDS_SCHEMA_VERSION)),
            authority=str(data.get("authority", EIDS_AUTHORITY)),
            domain=str(data.get("domain", "")),
            meta=dict(data.get("meta") or {}),
            units=[EidsUnit(**u) for u in (data.get("units") or [])],
            fields=[EidsField(**f) for f in (data.get("fields") or [])],
            values=[EidsValue(**v) for v in (data.get("values") or [])],
            ports=[EidsPort(**p) for p in (data.get("ports") or [])],
            items=[EidsItem(**it) for it in (data.get("items") or [])],
            interfaces=[EidsInterface(**i) for i in (data.get("interfaces") or [])],
            flows=[EidsFlow(**fl) for fl in (data.get("flows") or [])],
            requirements=[EidsRequirement(**r) for r in (data.get("requirements") or [])],
            verification_cases=[EidsVerificationCase(**vc) for vc in (data.get("verification_cases") or [])],
            trace_links=[EidsTraceLink(**tl) for tl in (data.get("trace_links") or [])],
            validations=[EidsValidationFinding(**vf) for vf in (data.get("validations") or [])],
        )

    def write_json(self, path: Path) -> Path:
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return out.resolve()

    @classmethod
    def read_json(cls, path: Path) -> EidsView:
        raw = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        return cls.from_dict(raw)


__all__ = [
    "EIDS_AUTHORITY",
    "EIDS_SCHEMA_VERSION",
    "EidsField",
    "EidsFlow",
    "EidsInterface",
    "EidsItem",
    "EidsPort",
    "EidsRequirement",
    "EidsTraceLink",
    "EidsUnit",
    "EidsValidationFinding",
    "EidsValue",
    "EidsVerificationCase",
    "EidsView",
    "VALID_VALUE_ORIGINS",
    "compute_value_hash",
]
