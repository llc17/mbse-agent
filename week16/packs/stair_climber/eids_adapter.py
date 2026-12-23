"""Read-only thin eIDS projection adapter for Cartridge #1 (``stair_climber``).

Projects ``model.sysml`` (via ``v14_sysml`` ``VehicleModelIR``) + optional ``spec_audit.json`` +
optional ``judge.json`` into ``mbse_core.eids.EidsView``, then validates it with
``mbse_core.eids.checker.check_eids_view``.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from typing import Any

from mbse_core.eids import (
    DEFAULT_CORE_FIELD_KEYS,
    EIDS_AUTHORITY,
    EIDS_SCHEMA_VERSION,
    EidsCheckSummary,
    EidsField,
    EidsInterface,
    EidsPort,
    EidsRequirement,
    EidsTraceLink,
    EidsUnit,
    EidsValue,
    EidsVerificationCase,
    EidsView,
    check_eids_view,
    compute_value_hash,
)
from mbse_core.runtime.project_store import assert_writable_project_dir
from mbse_core.sysml.parser import wait_for_warmup_if_running
from packs.protocol import EidsResult


def _fmt_value(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (list, tuple)):
        return json.dumps(list(val), ensure_ascii=False)
    return str(val)


def _infer_type(val: Any) -> str:
    if isinstance(val, bool):
        return "Boolean"
    if isinstance(val, int):
        return "Integer"
    if isinstance(val, float):
        return "Real"
    if isinstance(val, (list, tuple)):
        return "Real[*]"
    return "String"


def _build_audit_source_lookup(spec_audit: dict[str, Any] | None) -> dict[str, str]:
    """Map Chinese sheet field name -> source category string from ``spec_audit.json``."""
    out: dict[str, str] = {}
    if not isinstance(spec_audit, dict):
        return out
    for item in spec_audit.get("field_sources") or []:
        if not isinstance(item, dict):
            continue
        fname = str(
            item.get("field_name") or item.get("field") or item.get("字段") or ""
        ).strip()
        src = str(
            item.get("source_category") or item.get("source") or item.get("来源") or ""
        ).strip()
        if fname and src:
            out[fname] = src
    return out


def _resolve_stair_origin(
    attr_name: str,
    *,
    locked_attrs: dict[str, str],
    audit_sources: dict[str, str],
    attr_to_sheet: dict[str, tuple[str, ...]],
    is_formula: bool = False,
    formula_expr: str = "",
) -> tuple[str, str, bool, str]:
    if attr_name in locked_attrs:
        lsrc = str(locked_attrs[attr_name] or "user")
        return "user", f"locked:{lsrc}", True, lsrc
    if is_formula:
        return "derived", f"formula:{formula_expr}", False, ""
    for sheet_field in attr_to_sheet.get(attr_name, ()):
        src = audit_sources.get(sheet_field, "")
        if src:
            if "用户" in src or "user" in src.lower():
                return "user", f"spec_audit:{sheet_field}", False, ""
            return "L0", f"spec_audit:{sheet_field}({src})", False, ""
    return "L0", "v14_sysml_default_or_baseline", False, ""


def _extract_judge_overlay_map(ir: Any, judge_data: dict[str, Any] | None) -> dict[str, tuple[str, str]]:
    """Return ``req_short_name -> (verify_status, measured_value)`` from optional ``judge.json``."""
    if not isinstance(judge_data, dict):
        return {}
    from v14_sysml.judge_overlay import evaluate_judge_overlay

    ov = evaluate_judge_overlay(ir, judge_data)
    out: dict[str, tuple[str, str]] = {}
    for rshort, item in (ov.by_short_name or {}).items():
        out[str(rshort)] = (str(item.status or "NOT_RUN"), str(item.measured_display or ""))
    return out


def project_stair_climber_to_eids(
    project_dir: Path,
) -> tuple[EidsView, EidsCheckSummary]:
    """Read-only projection from a stair-climber project folder into a checked ``EidsView``."""
    from v14_sysml.extractor import extract_ir
    from v14_sysml.parser import parse_sysml
    from v14_sysml.views import ATTR_META, ATTR_TO_SHEET_FIELDS

    pdir = Path(project_dir)
    sysml_path = pdir / "model.sysml"
    if not sysml_path.is_file():
        raise FileNotFoundError(f"未找到规范源模型：{sysml_path}")

    raw_bytes = sysml_path.read_bytes()
    source_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    sysml_text = raw_bytes.decode("utf-8-sig")
    wait_for_warmup_if_running(announce=False)
    parsed = parse_sysml(sysml_text)
    ir = extract_ir(parsed)

    audit_path = pdir / "spec_audit.json"
    audit_dict = (
        json.loads(audit_path.read_text(encoding="utf-8-sig"))
        if audit_path.is_file()
        else None
    )
    audit_sources = _build_audit_source_lookup(audit_dict)

    judge_path = pdir / "judge.json"
    judge_dict = (
        json.loads(judge_path.read_text(encoding="utf-8-sig"))
        if judge_path.is_file()
        else None
    )
    judge_map = _extract_judge_overlay_map(ir, judge_dict)

    units: list[EidsUnit] = []
    fields_by_key: dict[str, EidsField] = {}
    values: list[EidsValue] = []
    ports: list[EidsPort] = []
    interfaces: list[EidsInterface] = []
    requirements: list[EidsRequirement] = []
    verification_cases: list[EidsVerificationCase] = []
    trace_links: list[EidsTraceLink] = []

    def _register_field(key: str, val: Any, scope: str) -> None:
        if key in fields_by_key:
            return
        zh, phys_unit = ATTR_META.get(key, (key, ""))
        fields_by_key[key] = EidsField(
            field_key=key,
            display_name=zh,
            data_type=_infer_type(val),
            unit=phys_unit if phys_unit != "-" else "",
            is_ext=(key not in DEFAULT_CORE_FIELD_KEYS),
            scope=scope,
            description="",
        )

    def _add_scalar(
        unit_id: str,
        field_key: str,
        val: Any,
        *,
        scope: str,
        locked_attrs: dict[str, str],
        attr_spans: dict[str, Any],
        is_formula: bool = False,
        formula_expr: str = "",
    ) -> None:
        if val is None:
            return
        _register_field(field_key, val, scope)
        vtxt = _fmt_value(val)
        origin, oref, is_locked, lsrc = _resolve_stair_origin(
            field_key,
            locked_attrs=locked_attrs,
            audit_sources=audit_sources,
            attr_to_sheet=ATTR_TO_SHEET_FIELDS,
            is_formula=is_formula,
            formula_expr=formula_expr,
        )
        span_rec = attr_spans.get(field_key)
        sline = span_rec.attr_span.start_line if (span_rec and span_rec.attr_span) else 0
        values.append(
            EidsValue(
                unit_id=unit_id,
                field_key=field_key,
                value_text=vtxt,
                raw_value=val,
                value_type=_infer_type(val),
                value_origin=origin,
                origin_ref=oref,
                locked=is_locked,
                lock_source=lsrc,
                value_hash=compute_value_hash(unit_id, field_key, vtxt, origin),
                source_line=sline,
            )
        )

    # 1. Chassis
    ch = ir.chassis
    units.append(
        EidsUnit(
            unit_id=ch.id,
            short_name=ch.short_name,
            def_name="Chassis",
            display_name=ch.zh_name,
            category="chassis",
            doc=ch.zh_name,
        )
    )
    for attr_name, val in (
        ("bodyMass", ch.body_mass),
        ("pitchInertia", ch.pitch_inertia),
        ("initialBodyX", ch.initial_body_x),
        ("initialBodyZ", ch.initial_body_z),
        ("initialPitch", ch.initial_pitch),
        ("initialVx", ch.initial_vx),
        ("initialVz", ch.initial_vz),
        ("initialPitchRate", ch.initial_pitch_rate),
        ("bodyDamping", ch.body_damping),
        ("pitchDamping", ch.pitch_damping),
        ("speedTarget", ch.speed_target),
        ("speedScale", ch.speed_scale),
    ):
        _add_scalar(ch.id, attr_name, val, scope="unit", locked_attrs=ch.locked_attrs, attr_spans=ch.attr_spans)
    for pname in ch.ports:
        ports.append(
            EidsPort(
                port_id=f"{ch.id}.{pname}",
                unit_id=ch.id,
                port_name=pname,
                port_def="MountPort",
                direction="",
                conjugated=False,
                category="mech_load",
            )
        )

    # 2. Payload (optional)
    if ir.payload is not None:
        pl = ir.payload
        units.append(
            EidsUnit(
                unit_id=pl.id,
                short_name=pl.short_name,
                def_name="Payload",
                display_name=pl.zh_name,
                category="payload",
                equivalent_count=pl.equivalent_count,
                equivalent_members=list(pl.equivalent_members),
                equivalent_note=pl.equivalent_note,
                doc=pl.zh_name,
            )
        )
        ports.append(
            EidsPort(
                port_id=f"{pl.id}.base",
                unit_id=pl.id,
                port_name="base",
                port_def="MountPort",
                category="mech_load",
            )
        )

    # 3. Wheel groups
    for w in ir.wheels:
        units.append(
            EidsUnit(
                unit_id=w.id,
                short_name=w.short_name,
                def_name="Wheel",
                display_name=w.zh_name,
                category="wheel",
                equivalent_count=w.equivalent_count,
                equivalent_members=list(w.equivalent_members),
                equivalent_note=w.equivalent_note,
                doc=w.zh_name,
            )
        )
        for attr_name, val in (
            ("dx", w.dx),
            ("dz", w.dz),
            ("radius", w.radius),
            ("wheelMass", w.wheel_mass),
            ("wheelInertia", w.wheel_inertia),
            ("driven", w.driven),
            ("torqueLimit", w.torque_limit),
            ("bearingDamping", w.bearing_damping),
            ("initialRelOmega", w.initial_rel_omega),
            ("contactK", w.contact_k),
            ("contactC", w.contact_c),
            ("frictionMu", w.friction_mu),
            ("slipScale", w.slip_scale),
            ("role", w.role),
        ):
            _add_scalar(
                w.id,
                attr_name,
                val,
                scope="unit",
                locked_attrs=w.locked_attrs,
                attr_spans=w.attr_spans,
                is_formula=(attr_name == "wheelInertia" and not w.wheel_inertia_overridden),
                formula_expr=w.wheel_inertia_expr,
            )
        ports.append(
            EidsPort(
                port_id=f"{w.id}.hub",
                unit_id=w.id,
                port_name="hub",
                port_def="MountPort",
                category="mech_load",
            )
        )

    # 4. Mechanisms (SwingArm / Slider)
    for m in ir.mechanisms:
        units.append(
            EidsUnit(
                unit_id=m.id,
                short_name=m.short_name,
                def_name=m.kind,
                display_name=m.zh_name,
                category="mechanism",
                doc=m.zh_name,
            )
        )
        mech_pairs: list[tuple[str, Any]] = [("dx", m.dx), ("dz", m.dz)]
        if m.kind == "SwingArm":
            mech_pairs.extend([
                ("armDx", m.arm_dx),
                ("armDz", m.arm_dz),
                ("phiMinDeg", m.phi_min_deg),
                ("phiMaxDeg", m.phi_max_deg),
                ("phiInitDeg", m.phi_init_deg),
                ("wInit", m.w_init),
                ("armMass", m.arm_mass),
                ("armInertia", m.arm_inertia),
                ("armCmDx", m.arm_cm_dx),
                ("armCmDz", m.arm_cm_dz),
                ("maxTorque", m.max_torque),
                ("maxOmega", m.max_omega),
                ("kp", m.kp),
                ("kw", m.kw),
                ("jointDamping", m.joint_damping),
                ("stopStiffness", m.stop_stiffness),
                ("stopDamping", m.stop_damping),
            ])
        else:
            mech_pairs.extend([
                ("axisX", m.axis_x),
                ("axisZ", m.axis_z),
                ("sMin", m.s_min),
                ("sMax", m.s_max),
                ("sInit", m.s_init),
                ("vInit", m.v_init),
                ("sliderMass", m.slider_mass),
                ("sliderInertia", m.slider_inertia),
                ("sliderCmX", m.slider_cm_x),
                ("sliderCmZ", m.slider_cm_z),
                ("maxForce", m.max_force),
                ("maxSpeed", m.max_speed),
                ("kp", m.kp),
                ("kv", m.kv),
                ("jointDamping", m.joint_damping),
                ("stopStiffness", m.stop_stiffness),
                ("stopDamping", m.stop_damping),
            ])
        for attr_name, val in mech_pairs:
            _add_scalar(m.id, attr_name, val, scope="unit", locked_attrs=m.locked_attrs, attr_spans=m.attr_spans)
        for mp in ("base", "tip"):
            ports.append(
                EidsPort(
                    port_id=f"{m.id}.{mp}",
                    unit_id=m.id,
                    port_name=mp,
                    port_def="MountPort",
                    category="mech_load",
                )
            )

    # 5. Environment & Solver parameter units
    units.append(
        EidsUnit(
            unit_id="environment",
            short_name="ENV",
            def_name="Environment",
            display_name="环境与地形参数",
            category="environment",
        )
    )
    t = ir.terrain
    for attr_name, val in (
        ("gravity", t.gravity),
        ("terrainType", t.terrain_type),
        ("stepCount", t.step_count),
        ("stepRise", t.step_rise),
        ("stepRun", t.step_run),
        ("stepDrop", t.step_drop),
        ("firstRiserX", t.first_riser_x),
        ("firstDropX", t.first_drop_x),
        ("landingRun", t.landing_run),
        ("flatZ", t.flat_z),
        ("lastRise19", t.last_rise_19),
        ("lastRise20", t.last_rise_20),
        ("gap19", t.gap_19),
        ("gap20", t.gap_20),
        ("downEntryX", t.down_entry_x),
        ("rises", t.rises),
        ("drops", t.drops),
        ("gaps", t.gaps),
        ("upRises", t.up_rises),
        ("upGaps", t.up_gaps),
        ("downDrops", t.down_drops),
        ("downGaps", t.down_gaps),
        ("faces", t.faces),
        ("levels", t.levels),
    ):
        _add_scalar("environment", attr_name, val, scope="environment", locked_attrs=t.locked_attrs, attr_spans=t.attr_spans)

    # 5b. Non-library custom SysML parts (kept strictly in SysML layer)
    custom_part_ids: set[str] = set()
    for cp in ir.custom_parts:
        custom_part_ids.add(cp.id)
        units.append(
            EidsUnit(
                unit_id=cp.id,
                short_name=cp.short_name,
                def_name=cp.part_type,
                display_name=cp.zh_name or cp.id,
                category="custom_part",
                doc=cp.note or cp.zh_name,
            )
        )
        cp_ports = getattr(cp, "ports", None) or ()
        for cp_pname in cp_ports:
            ports.append(
                EidsPort(
                    port_id=f"{cp.id}.{cp_pname}",
                    unit_id=cp.id,
                    port_name=str(cp_pname),
                    port_def="MountPort",
                    category="mech_load",
                )
            )

    units.append(
        EidsUnit(
            unit_id="solver",
            short_name="SOLVER",
            def_name="Solver",
            display_name="求解器配置",
            category="solver",
        )
    )
    s = ir.solver
    for attr_name, val in (
        ("solverName", s.solver_name),
        ("stopTime", s.stop_time),
        ("outputInterval", s.output_interval),
        ("maxStep", s.max_step),
        ("tolerance", s.tolerance),
    ):
        _add_scalar("solver", attr_name, val, scope="solver", locked_attrs=s.locked_attrs, attr_spans=s.attr_spans)

    # 6. Connections -> Interfaces (and ensure all connection-referenced endpoints & custom_parts have EidsPort)
    known_unit_ids = {u.unit_id for u in units}
    seen_port_ids: set[str] = set()
    dedup_ports: list[EidsPort] = []
    for pt in ports:
        if pt.port_id not in seen_port_ids:
            seen_port_ids.add(pt.port_id)
            dedup_ports.append(pt)
    ports = dedup_ports

    def _ensure_port(unit_id: str, port_name: str) -> None:
        if not unit_id or not port_name:
            return
        if unit_id not in known_unit_ids:
            known_unit_ids.add(unit_id)
            units.append(
                EidsUnit(
                    unit_id=unit_id,
                    short_name="",
                    def_name="CustomPart",
                    display_name=unit_id,
                    category="custom_part",
                )
            )
        pid = f"{unit_id}.{port_name}"
        if pid not in seen_port_ids:
            seen_port_ids.add(pid)
            ports.append(
                EidsPort(
                    port_id=pid,
                    unit_id=unit_id,
                    port_name=port_name,
                    port_def="MountPort",
                    category="mech_load",
                )
            )

    for idx, conn in enumerate(ir.connections, start=1):
        _ensure_port(conn.source_part, conn.source_port)
        _ensure_port(conn.target_part, conn.target_port)
        iid = conn.short_name or conn.id or f"J{idx}"
        interfaces.append(
            EidsInterface(
                interface_id=iid,
                short_name=conn.short_name,
                usage_name=conn.id,
                interface_def=conn.joint_type,
                source_unit=conn.source_part,
                source_port=conn.source_port,
                target_unit=conn.target_part,
                target_port=conn.target_port,
                category="mech_load",
            )
        )
        trace_links.append(
            EidsTraceLink(
                link_id=f"tl_if_{idx}",
                link_type="interface",
                source_id=f"{conn.source_part}.{conn.source_port}",
                target_id=f"{conn.target_part}.{conn.target_port}",
                note=conn.joint_type,
            )
        )

    # Ensure every custom_part has at least one declared EidsPort even if not yet connected
    for cp_id in sorted(custom_part_ids):
        if not any(pt.unit_id == cp_id for pt in ports):
            _ensure_port(cp_id, "mount")

    # 7. Requirements, VerificationCases & TraceLinks
    sat_by_usage: dict[str, list[str]] = {}
    for req_ref, subj_ref, _sp in ir.raw_satisfy_refs:
        sat_by_usage.setdefault(req_ref, []).append(subj_ref)

    ver_by_usage: dict[str, list[str]] = {}
    for vc in ir.verifications:
        verification_cases.append(
            EidsVerificationCase(
                case_id=vc.def_name,
                def_name=vc.def_name,
                subject_name=vc.subject_name,
                subject_type=vc.subject_type,
                verified_reqs=list(vc.verified_reqs),
                status="PASS" if (judge_dict and judge_dict.get("analysis_status") == "PASS") else ("MEASURED" if judge_dict else "NOT_RUN"),
            )
        )
        for vreq in vc.verified_reqs:
            ver_by_usage.setdefault(vreq, []).append(vc.def_name)

    tl_seq = 0
    for req in ir.requirements:
        rid = req.short_name or req.def_name
        vstatus, measured = judge_map.get(req.short_name, ("NOT_RUN", ""))
        requirements.append(
            EidsRequirement(
                req_id=rid,
                short_name=req.short_name,
                def_name=req.def_name,
                usage_name=req.usage_name,
                doc=req.doc,
                constraint_expr=req.constraint_expr or "",
                judge_metric_key=req.judge_metric_key,
                judge_unit_scale=req.judge_unit_scale,
                auto_verifiable=req.auto_verifiable,
                verify_status=vstatus,
                measured_value=measured,
            )
        )
        sats = sat_by_usage.get(req.usage_name) or sat_by_usage.get(req.short_name) or []
        for subj in sats:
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
        vers = ver_by_usage.get(req.usage_name) or ver_by_usage.get(req.short_name) or []
        for vdef in vers:
            tl_seq += 1
            trace_links.append(
                EidsTraceLink(
                    link_id=f"tl_ver_{tl_seq}",
                    link_type="verify",
                    source_id=rid,
                    target_id=vdef,
                    note="verify",
                )
            )

    view = EidsView(
        schema_version=EIDS_SCHEMA_VERSION,
        authority=EIDS_AUTHORITY,
        domain="stair_climber",
        meta={
            "package_name": ir.package_name,
            "system_def_name": "ClimbingVehicle",
            "backend_hint": ir.backend_hint,
            "model_mode": ir.mode,
            "parse_mode": parsed.mode,
            "source_sha256": source_sha256,
            "has_spec_audit": audit_dict is not None,
            "has_judge": judge_dict is not None,
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
        units=units,
        fields=list(fields_by_key.values()),
        values=values,
        ports=ports,
        items=[],
        interfaces=interfaces,
        flows=[],
        requirements=requirements,
        verification_cases=verification_cases,
        trace_links=trace_links,
        validations=[],
    )
    summary = check_eids_view(view, attach=True)
    return view, summary


def build_stair_climber_eids(
    project_dir: Path,
    *,
    write_json: bool = True,
    out_json: Path | None = None,
) -> tuple[EidsResult, EidsView | None]:
    """Run stair-climber eIDS projection + check and optionally persist ``eids_view.json``."""
    pdir = Path(project_dir)
    if write_json:
        target_json = Path(out_json) if out_json is not None else (pdir / "eids_view.json")
        assert_writable_project_dir(target_json.parent)
    else:
        target_json = None

    try:
        view, summary = project_stair_climber_to_eids(pdir)
    except Exception as exc:
        return (
            EidsResult(
                status="ERROR",
                eids_json_path=None,
                error_count=1,
                warn_count=0,
                summary=f"爬楼车 eIDS 投影失败：{exc}",
                details={"project_dir": str(pdir.resolve()), "error": str(exc)},
            ),
            None,
        )

    written_path: Path | None = None
    if target_json is not None:
        written_path = view.write_json(target_json)

    res = EidsResult(
        status=summary.status,
        eids_json_path=written_path,
        error_count=summary.error_count,
        warn_count=summary.warn_count,
        summary=(
            f"eIDS 投影完成（{view.meta.get('package_name', pdir.name)}）："
            f"{len(view.units)} 部件 / {len(view.values)} 标量 / {len(view.interfaces)} 接口 / "
            f"{len(view.requirements)} 需求，ERROR={summary.error_count}，WARN={summary.warn_count}。"
        ),
        details={
            "project_dir": str(pdir.resolve()),
            "schema_version": view.schema_version,
            "domain": view.domain,
            "counts": {
                "units": len(view.units),
                "fields": len(view.fields),
                "values": len(view.values),
                "ports": len(view.ports),
                "interfaces": len(view.interfaces),
                "requirements": len(view.requirements),
                "verification_cases": len(view.verification_cases),
                "trace_links": len(view.trace_links),
            },
            "check": summary.to_dict(),
            "eids_view": view.to_dict(),
        },
    )
    return res, view


__all__ = ["build_stair_climber_eids", "project_stair_climber_to_eids"]
