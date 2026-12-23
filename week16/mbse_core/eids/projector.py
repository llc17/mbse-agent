"""Deterministic unidirectional projector from ``GenericSystemIR`` to ``EidsView``.

Zero dependency on ``v14_*``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from mbse_core.sysml.generic_ir import GenericScalarAttr, GenericSystemIR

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

# Core cross-domain physical dictionary keys; domain-specific extra attributes are tagged is_ext=True (EXT)
DEFAULT_CORE_FIELD_KEYS: frozenset[str] = frozenset({
    "massKg",
    "dryMassKg",
    "bodyMass",
    "pitchInertia",
    "cells",
    "capacityAh",
    "rPackOhm",
    "vCutoffCellV",
    "contCurrentMaxA",
    "burstCurrentMaxA",
    "avionicsPowerW",
    "powerW",
    "kv",
    "maxPowerW",
    "maxCurrentA",
    "diameterM",
    "pitchM",
    "wheelbaseM",
    "cdAreaM2",
    "radius",
    "wheelMass",
    "wheelInertia",
    "torqueLimit",
    "payloadMassKg",
    "gravity",
})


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


def _resolve_origin(attr: GenericScalarAttr, default_origin: str | None) -> tuple[str, str]:
    """Resolve ``(value_origin, origin_ref)`` from SysML metadata without fabricating provenance."""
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


def project_generic_ir_to_eids(
    ir: GenericSystemIR,
    *,
    domain: str,
    judge_metrics: dict[str, Any] | None = None,
    source_sha256: str = "",
    default_origin: str | None = None,
    core_field_keys: frozenset[str] | None = None,
) -> EidsView:
    """Project a ``GenericSystemIR`` unidirectionally into an ``EidsView``."""
    core_keys = core_field_keys if core_field_keys is not None else DEFAULT_CORE_FIELD_KEYS
    jmetrics = judge_metrics or {}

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
        fields_by_key[field_key] = EidsField(
            field_key=field_key,
            display_name=field_key,
            data_type=data_type,
            unit="",
            is_ext=(field_key not in core_keys),
            scope=scope,
            description="",
        )

    # 1. Mission / parameter package attributes (grouped under synthetic parameter unit(s) for FK cleanliness)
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
            origin, oref = _resolve_origin(attr, default_origin)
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

    # 2. Units, unit scalar values, and unit ports
    for u in ir.units:
        units.append(
            EidsUnit(
                unit_id=u.usage_name,
                short_name=u.short_name,
                def_name=u.def_name,
                display_name=u.doc or u.usage_name,
                category="unit",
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
            origin, oref = _resolve_origin(attr, default_origin)
            vhash = compute_value_hash(u.usage_name, attr.name, vtxt, origin)
            values.append(
                EidsValue(
                    unit_id=u.usage_name,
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
                    port_id=f"{u.usage_name}.{p.name}",
                    unit_id=u.usage_name,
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

    # 5. Requirements, verification cases & satisfy/verify trace links
    tl_seq = 0
    for r in ir.requirements:
        rid = r.short_name or r.def_name
        measured = ""
        vstatus = "NOT_RUN"
        if r.judge_metric_key and r.judge_metric_key in jmetrics:
            raw_m = jmetrics[r.judge_metric_key]
            measured = str(raw_m)
            vstatus = "MEASURED"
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
        verification_cases.append(
            EidsVerificationCase(
                case_id=v.def_name,
                def_name=v.def_name,
                subject_name=v.subject_name,
                subject_type=v.subject_type,
                verified_reqs=list(v.verified_reqs),
                status="MEASURED" if jmetrics else "NOT_RUN",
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


__all__ = ["DEFAULT_CORE_FIELD_KEYS", "project_generic_ir_to_eids"]
