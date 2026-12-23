"""Deterministic unidirectional projector from ``GenericSystemIR`` to ``EidsView``.

Supports declarative ``EidsProjectionPolicy`` (Chinese display names, physical units,
core vs EXT classification, origin resolution, unit categorization, metric aliases,
domain physics hooks) and real ``@JudgeBinding`` evaluation via ``judge_eval``.
Zero dependency on ``v14_*``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Sequence

from mbse_core.sysml.generic_ir import GenericScalarAttr, GenericSystemIR, UnitNode

from .checker import DomainPhysicsHook
from .judge_eval import RequirementEvalOutcome, ScenarioJudgeInput, evaluate_requirements
from .model import (
    EIDS_AUTHORITY,
    EIDS_SCHEMA_VERSION,
    EidsField,
    EidsFlow,
    EidsInterface,
    EidsItem,
    EidsPort,
    EidsRequirement,
    EidsTraceLink,
    EidsUnit,
    EidsValue,
    EidsVerificationCase,
    EidsView,
    compute_value_hash,
)

# Converged cross-domain physical core dictionary keys; domain-specific extras default to is_ext=True (EXT)
# unless promoted via EidsProjectionPolicy.field_catalog.
DEFAULT_CORE_FIELD_KEYS: frozenset[str] = frozenset({
    "massKg",
    "dryMassKg",
    "bodyMass",
    "pitchInertia",
    "payloadMassKg",
    "gravity",
    "powerW",
    "maxPowerW",
    "maxCurrentA",
    "contCurrentMaxA",
    "burstCurrentMaxA",
    "capacityAh",
    "rPackOhm",
    "vCutoffCellV",
    "diameterM",
    "radius",
    "torqueLimit",
})


@dataclass(frozen=True)
class FieldCatalogEntry:
    """Declarative metadata for one physical parameter key in an eIDS dictionary."""

    field_key: str
    display_name: str = ""
    unit: str = ""
    is_core: bool = True
    description: str = ""


@dataclass(frozen=True)
class EidsProjectionPolicy:
    """Domain-pack extension hooks injected into ``project_generic_ir_to_eids``."""

    field_catalog: dict[str, FieldCatalogEntry] = field(default_factory=dict)
    core_field_keys: frozenset[str] | None = None
    default_origin: str | None = None
    origin_policy: Callable[[GenericScalarAttr], tuple[str, str]] | None = None
    unit_categorizer: Callable[[UnitNode], str] | None = None
    metric_aliases: dict[str, str | Sequence[str]] = field(default_factory=dict)
    domain_hooks: tuple[DomainPhysicsHook, ...] = ()


def _value_to_text(attr: GenericScalarAttr) -> str:
    if attr.raw_expr:
        return attr.raw_expr
    if attr.value is None:
        return ""
    if isinstance(attr.value, bool):
        return "true" if attr.value else "false"
    return str(attr.value)


def _infer_value_type(attr: GenericScalarAttr) -> str:
    if attr.type_name:
        return attr.type_name
    v = attr.value
    if isinstance(v, bool):
        return "Boolean"
    if isinstance(v, int):
        return "Integer"
    if isinstance(v, float):
        return "Real"
    if isinstance(v, str):
        return "String"
    return "Real"


def _resolve_origin(
    attr: GenericScalarAttr,
    default_origin: str | None,
    origin_policy: Callable[[GenericScalarAttr], tuple[str, str]] | None = None,
) -> tuple[str, str]:
    """Resolve ``(value_origin, origin_ref)`` from SysML metadata or policy without fabricating provenance."""
    if origin_policy is not None:
        pol_origin, pol_ref = origin_policy(attr)
        if pol_origin:
            return pol_origin.strip(), str(pol_ref or "")
    if attr.origin_level:
        return attr.origin_level.strip(), (attr.origin_ref or "")
    if attr.locked:
        lsrc = (attr.lock_source or "user").strip()
        if lsrc.lower() in ("kit", "datasheet", "manufacturer", "vendor", "l1"):
            return "L1", f"locked:{lsrc}"
        return "user", f"locked:{lsrc}"
    if default_origin is not None:
        return default_origin, "default_policy"
    return "", ""


def _collect_unit_records(units: list[UnitNode], prefix: str = "") -> list[tuple[str, UnitNode]]:
    out: list[tuple[str, UnitNode]] = []
    for u in units:
        uid = f"{prefix}.{u.usage_name}" if prefix else u.usage_name
        out.append((uid, u))
        if u.children:
            out.extend(_collect_unit_records(u.children, uid))
    return out


def project_generic_ir_to_eids(
    ir: GenericSystemIR,
    *,
    domain: str,
    judge_metrics: dict[str, Any] | Sequence[ScenarioJudgeInput] | None = None,
    source_sha256: str = "",
    default_origin: str | None = None,
    core_field_keys: frozenset[str] | None = None,
    policy: EidsProjectionPolicy | None = None,
) -> EidsView:
    """Project a ``GenericSystemIR`` unidirectionally into an ``EidsView``."""
    eff_policy = policy or EidsProjectionPolicy()
    if core_field_keys is not None:
        core_keys = core_field_keys
    elif eff_policy.core_field_keys is not None:
        core_keys = eff_policy.core_field_keys
    else:
        core_keys = DEFAULT_CORE_FIELD_KEYS

    eff_default_origin = default_origin if default_origin is not None else eff_policy.default_origin
    field_catalog = eff_policy.field_catalog

    units: list[EidsUnit] = []
    fields_by_key: dict[str, EidsField] = {}
    values: list[EidsValue] = []
    ports: list[EidsPort] = []
    items: list[EidsItem] = []
    interfaces: list[EidsInterface] = []
    flows: list[EidsFlow] = []
    requirements: list[EidsRequirement] = []
    verification_cases: list[EidsVerificationCase] = []
    trace_links: list[EidsTraceLink] = []

    def _register_field(field_key: str, data_type: str, scope: str) -> None:
        if field_key in fields_by_key:
            return
        cat = field_catalog.get(field_key)
        if cat is not None:
            display_name = cat.display_name or field_key
            phys_unit = cat.unit
            is_ext = not cat.is_core
            desc = cat.description
        else:
            display_name = field_key
            phys_unit = ""
            is_ext = field_key not in core_keys
            desc = ""
        fields_by_key[field_key] = EidsField(
            field_key=field_key,
            display_name=display_name,
            data_type=data_type,
            unit=phys_unit,
            is_ext=is_ext,
            scope=scope,
            description=desc,
        )

    # 1. Mission / parameter package attributes
    pkg_groups: dict[str, list[GenericScalarAttr]] = {}
    for attr in ir.mission_attrs.values():
        pkg_groups.setdefault(attr.owner_id or "Mission", []).append(attr)
    for pkg_id, attrs in pkg_groups.items():
        uid = f"pkg:{pkg_id}"
        units.append(
            EidsUnit(
                unit_id=uid,
                short_name=pkg_id.upper()[:8],
                def_name="PackageParams",
                display_name=pkg_id,
                category="package_params",
                doc=f"参数包 {pkg_id}",
            )
        )
        for attr in attrs:
            vtype = _infer_value_type(attr)
            _register_field(attr.name, vtype, scope="mission")
            vtxt = _value_to_text(attr)
            origin, oref = _resolve_origin(attr, eff_default_origin, eff_policy.origin_policy)
            vhash = compute_value_hash(uid, attr.name, vtxt, origin)
            values.append(
                EidsValue(
                    unit_id=uid,
                    field_key=attr.name,
                    value_text=vtxt,
                    raw_value=attr.value,
                    value_type=vtype,
                    value_origin=origin,
                    origin_ref=oref,
                    locked=attr.locked,
                    lock_source=attr.lock_source or "",
                    value_hash=vhash,
                    source_line=attr.attr_span.start_line if attr.attr_span else 0,
                )
            )

    # 2. Units (including nested sub-units), unit scalar values, and unit ports
    for uid, u in _collect_unit_records(ir.units):
        category = (
            eff_policy.unit_categorizer(u)
            if eff_policy.unit_categorizer is not None
            else "unit"
        )
        units.append(
            EidsUnit(
                unit_id=uid,
                short_name=u.short_name,
                def_name=u.def_name,
                display_name=u.doc or u.usage_name,
                category=category,
                equivalent_count=u.equivalent_count,
                equivalent_members=list(u.equivalent_members),
                equivalent_note=u.equivalent_note,
                doc=u.doc,
            )
        )
        for attr in u.attrs.values():
            vtype = _infer_value_type(attr)
            _register_field(attr.name, vtype, scope="unit")
            vtxt = _value_to_text(attr)
            origin, oref = _resolve_origin(attr, eff_default_origin, eff_policy.origin_policy)
            vhash = compute_value_hash(uid, attr.name, vtxt, origin)
            values.append(
                EidsValue(
                    unit_id=uid,
                    field_key=attr.name,
                    value_text=vtxt,
                    raw_value=attr.value,
                    value_type=vtype,
                    value_origin=origin,
                    origin_ref=oref,
                    locked=attr.locked,
                    lock_source=attr.lock_source or "",
                    value_hash=vhash,
                    source_line=attr.attr_span.start_line if attr.attr_span else 0,
                )
            )
        for p in u.ports:
            ports.append(
                EidsPort(
                    port_id=f"{uid}.{p.name}",
                    unit_id=uid,
                    port_name=p.name,
                    port_def=p.port_def_name,
                    direction=p.effective_direction,
                    conjugated=p.conjugated,
                    category=p.category,
                    item_types=[f.item_type for f in p.effective_features if f.item_type],
                )
            )

    # 3. Item definitions
    for item in ir.item_defs.values():
        items.append(
            EidsItem(
                item_id=f"item:{item.name}",
                name=item.name,
                attributes=dict(item.attributes),
                doc=item.doc,
            )
        )

    # 4. Interfaces & Flows
    for idx, iface in enumerate(ir.interfaces, start=1):
        iid = iface.short_name or iface.usage_name or f"IF{idx}"
        interfaces.append(
            EidsInterface(
                interface_id=iid,
                short_name=iface.short_name,
                usage_name=iface.usage_name,
                interface_def=iface.interface_def_name,
                source_unit=iface.source_unit,
                source_port=iface.source_port,
                target_unit=iface.target_unit,
                target_port=iface.target_port,
                category=iface.category,
            )
        )
        trace_links.append(
            EidsTraceLink(
                link_id=f"tl_if_{idx}",
                link_type="interface",
                source_id=f"{iface.source_unit}.{iface.source_port}",
                target_id=f"{iface.target_unit}.{iface.target_port}",
                note=iface.interface_def_name,
            )
        )

    for idx, fl in enumerate(ir.flows, start=1):
        fid = fl.short_name or fl.usage_name or f"FL{idx}"
        flows.append(
            EidsFlow(
                flow_id=fid,
                short_name=fl.short_name,
                item_name=fl.item_name,
                source_unit=fl.source_unit,
                source_port=fl.source_port,
                source_feature=fl.source_feature,
                target_unit=fl.target_unit,
                target_port=fl.target_port,
                target_feature=fl.target_feature,
            )
        )
        trace_links.append(
            EidsTraceLink(
                link_id=f"tl_fl_{idx}",
                link_type="flow",
                source_id=f"{fl.source_unit}.{fl.source_port}",
                target_id=f"{fl.target_unit}.{fl.target_port}",
                note=fl.item_name,
            )
        )

    # 5. Requirements evaluated via judge_eval, VerificationCases real status aggregation, trace_links
    eval_outcomes: dict[str, RequirementEvalOutcome] = evaluate_requirements(
        ir.requirements,
        judge_metrics,
        metric_aliases=eff_policy.metric_aliases or None,
    )

    req_status_lookup: dict[str, str] = {}
    scenario_count = 0
    if isinstance(judge_metrics, dict):
        scenario_count = 1 if judge_metrics else 0
    elif judge_metrics is not None:
        scenario_count = len(judge_metrics)

    tl_seq = 0
    for r in ir.requirements:
        rid = r.short_name or r.def_name
        outcome = eval_outcomes.get(rid)
        if outcome is not None:
            vstatus = outcome.status
            measured = outcome.measured_display
            margin = outcome.margin
            sc_results = dict(outcome.scenario_results)
            eval_detail = outcome.detail
        else:
            vstatus = "UNVERIFIED" if not r.auto_verifiable else "NOT_RUN"
            measured = ""
            margin = None
            sc_results = {}
            eval_detail = ""

        for alias_key in {rid, r.short_name, r.usage_name, r.def_name} - {""}:
            req_status_lookup[alias_key] = vstatus

        requirements.append(
            EidsRequirement(
                req_id=rid,
                short_name=r.short_name,
                def_name=r.def_name,
                usage_name=r.usage_name,
                doc=r.doc,
                constraint_expr=r.constraint_expr or "",
                judge_metric_key=r.judge_metric_key,
                judge_unit_scale=r.judge_unit_scale,
                auto_verifiable=r.auto_verifiable,
                verify_status=vstatus,
                measured_value=measured,
                margin=margin,
                scenario_results=sc_results,
                eval_detail=eval_detail,
            )
        )
        for subj in r.satisfied_by:
            tl_seq += 1
            trace_links.append(
                EidsTraceLink(
                    link_id=f"tl_sat_{tl_seq}",
                    link_type="satisfy",
                    source_id=rid,
                    target_id=subj,
                    note="satisfy",
                )
            )
        for ver in r.verified_by:
            tl_seq += 1
            trace_links.append(
                EidsTraceLink(
                    link_id=f"tl_ver_{tl_seq}",
                    link_type="verify",
                    source_id=rid,
                    target_id=ver,
                    note="verify",
                )
            )

    for v in ir.verifications:
        statuses = [req_status_lookup.get(vr, "NOT_RUN") for vr in v.verified_reqs]
        pass_cnt = sum(1 for st in statuses if st == "PASS")
        fail_cnt = sum(1 for st in statuses if st == "FAIL")
        if fail_cnt > 0:
            vc_status = "FAIL"
        elif statuses and pass_cnt == len(statuses):
            vc_status = "PASS"
        elif pass_cnt > 0:
            vc_status = "PARTIAL"
        else:
            vc_status = "NOT_RUN"
        verification_cases.append(
            EidsVerificationCase(
                case_id=v.def_name,
                def_name=v.def_name,
                subject_name=v.subject_name,
                subject_type=v.subject_type,
                verified_reqs=list(v.verified_reqs),
                status=vc_status,
                scenario_count=scenario_count,
                pass_count=pass_cnt,
                fail_count=fail_cnt,
            )
        )

    return EidsView(
        schema_version=EIDS_SCHEMA_VERSION,
        authority=EIDS_AUTHORITY,
        domain=domain,
        meta={
            "package_name": ir.package_name,
            "system_def_name": ir.system_def_name,
            "backend_hint": ir.backend_hint,
            "model_mode": ir.mode,
            "source_sha256": source_sha256,
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
        units=units,
        fields=list(fields_by_key.values()),
        values=values,
        ports=ports,
        items=items,
        interfaces=interfaces,
        flows=flows,
        requirements=requirements,
        verification_cases=verification_cases,
        trace_links=trace_links,
        validations=[],
    )


__all__ = [
    "DEFAULT_CORE_FIELD_KEYS",
    "EidsProjectionPolicy",
    "FieldCatalogEntry",
    "project_generic_ir_to_eids",
]
