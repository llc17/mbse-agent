"""Domain-independent BDD (``GeneralView``), IBD (``InterconnectionView``),
Requirement (``RequirementView``), Browser, and Grid (``GridViewData``) view builders.

Features:
- Deterministic IBD visual aggregation: retains all ``interface`` and ``flow`` edges in IR,
  folds matching port-pair ``flow`` medium names & directions into the interface edge's composite
  label (with multi-flow truncation protection), and renders orphan flows as dashed
  ``flow_isolated`` edges.
- Complete ``RequirementView`` (verifications -> requirements -> satisfied system/units) with
  optional ``judge_outcomes`` badge overlay.
- Complete ``GridViewData`` (parameters + requirements + summary) with optional ``field_catalog``.
- Emits complete ``elements_index`` (including ``req:*`` / ``ver:*``) and ``BrowserNode``
  matching ``studio_assets/studio.js`` contracts.
- Preserves ``build_generic_bdd_ibd_views(ir)`` for 100% M1b backward compatibility and adds
  ``build_generic_views(ir, ...)`` & ``build_generic_grid_view(ir, ...)``.
Zero dependency on ``v14_*``.
"""

from __future__ import annotations

import math
from typing import Any, Mapping

from mbse_core.render.view_types import (
    BadgeSpec,
    BrowserNode,
    GridParamRow,
    GridRequirementRow,
    GridViewData,
    PortSpec,
    ViewEdge,
    ViewGraph,
    ViewNode,
    ViewSubsetBundle,
    load_typography,
    size_view_edge,
    size_view_node,
    wrap_text,
)

from .generic_ir import FlowEdge, GenericSystemIR, PortUsageIR, UnitNode
from .parser import SourceSpan

_MAX_FOLDED_FLOWS_SHOWN = 2
_MAX_FOLDED_LABEL_CHARS = 38


def _span_lines(span: SourceSpan | None, fallback: tuple[int, int] = (1, 1)) -> tuple[int, int]:
    if span is None:
        return fallback
    return (int(span.start_line), int(span.end_line))


def _fmt_val(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        if val == 0.0:
            return "0"
        if abs(val) >= 1e5 or (0 < abs(val) < 1e-3):
            return f"{val:.4g}"
        return f"{val:.4f}".rstrip("0").rstrip(".")
    return str(val)


def _infer_unit_style_role(unit: UnitNode) -> str:
    hay = f"{unit.usage_name} {unit.def_name} {unit.doc}".lower()
    if any(k in hay for k in ("airframe", "frame", "chassis", "body", "gimbal", "payload")):
        return "airframe_unit"
    if any(k in hay for k in ("battery", "pdb", "power", "bec", "supply")):
        return "power_unit"
    if any(k in hay for k in ("flight", "fc", "gnss", "gps", "radio", "telemetry", "avionics")):
        return "avionics_unit"
    if any(k in hay for k in ("esc", "motor", "prop", "rotor", "wheel", "arm", "slider")):
        return "propulsion_unit"
    return "unit"


def _pick_port_side(port: PortUsageIR) -> str:
    """Assign port side by category and effective direction for clean orthogonal routing."""
    cat = port.category
    d = port.effective_direction
    if cat in ("power_bus", "logic_power"):
        return "WEST" if d == "in" else "EAST"
    if cat in ("control_signal", "data_link"):
        return "NORTH" if d == "in" else "SOUTH"
    if cat == "mech_load":
        return "SOUTH" if d == "in" else "NORTH"
    return "WEST" if d == "in" else "EAST"


def _unit_badges(unit: UnitNode) -> list[BadgeSpec]:
    badges: list[BadgeSpec] = []
    if unit.equivalent_count > 1:
        badges.append(BadgeSpec(text=f"x{unit.equivalent_count} 等效", kind="equivalent", icon="equiv"))
    locked_cnt = sum(1 for a in unit.attrs.values() if a.locked)
    if locked_cnt > 0:
        badges.append(BadgeSpec(text=f"锁定 {locked_cnt}", kind="locked", icon="lock"))
    return badges


def _unit_body_lines(unit: UnitNode, *, max_lines: int = 3) -> list[str]:
    ordered = sorted(unit.attrs.values(), key=lambda a: (a.is_default, a.name))
    lines: list[str] = []
    for attr in ordered[:max_lines]:
        if attr.value is not None:
            lines.append(f"{attr.name} = {_fmt_val(attr.value)}")
        elif attr.raw_expr:
            lines.append(f"{attr.name} = {attr.raw_expr}")
    if len(ordered) > max_lines:
        lines.append(f"… 共 {len(ordered)} 项参数")
    return lines


def _extract_outcome_fields(outcome: Any) -> dict[str, Any]:
    if outcome is None:
        return {}
    if isinstance(outcome, dict):
        return outcome
    return {
        "status": getattr(outcome, "status", "NOT_RUN"),
        "measured_display": getattr(outcome, "measured_display", ""),
        "margin": getattr(outcome, "margin", None),
        "detail": getattr(outcome, "detail", ""),
    }


def _lookup_catalog_entry(field_catalog: Mapping[str, Any] | None, field_key: str) -> tuple[str, str]:
    if not field_catalog or field_key not in field_catalog:
        return field_key, ""
    entry = field_catalog[field_key]
    if isinstance(entry, dict):
        return str(entry.get("display_name") or field_key), str(entry.get("unit") or "")
    if isinstance(entry, (tuple, list)) and len(entry) >= 2:
        return str(entry[0] or field_key), str(entry[1] or "")
    return str(getattr(entry, "display_name", "") or field_key), str(getattr(entry, "unit", "") or "")


def _build_bdd_general_view(ir: GenericSystemIR, typography: dict[str, float]) -> ViewGraph:
    nodes: list[ViewNode] = []
    edges: list[ViewEdge] = []

    sys_s, sys_e = _span_lines(ir.system_def_span)
    sys_badges: list[BadgeSpec] = []
    if ir.backend_hint:
        sys_badges.append(BadgeSpec(text=ir.backend_hint, kind="backend"))
    sys_node = ViewNode(
        id=f"def_{ir.system_def_name or 'System'}",
        sysml_id=f"def:{ir.system_def_name or 'System'}",
        kind="part_def",
        shape="rect",
        stereotype="«part def»",
        title=ir.system_def_name or ir.package_name,
        subtitle=ir.doc[:28] if ir.doc else "",
        badges=sys_badges,
        body_lines=[f"单机 {len(ir.units)} · 接口 {len(ir.interfaces)} · 流 {len(ir.flows)}"],
        style_role="system_def",
        start_line=sys_s,
        end_line=sys_e,
    )
    size_view_node(sys_node, typography)
    nodes.append(sys_node)

    if ir.mission_attrs:
        m_lines = [
            f"{a.name} = {_fmt_val(a.value)}"
            for a in list(ir.mission_attrs.values())[:4]
            if a.value is not None
        ]
        if len(ir.mission_attrs) > 4:
            m_lines.append(f"… 共 {len(ir.mission_attrs)} 项")
        m_span = ir.package_spans.get("Mission") or ir.package_spans.get("Environment")
        ms, me = _span_lines(m_span)
        m_node = ViewNode(
            id="pkg_Mission",
            sysml_id="pkg:Mission",
            kind="package",
            shape="rect",
            stereotype="«package»",
            title="Mission / Params",
            subtitle="任务与环境参数",
            body_lines=m_lines,
            style_role="mission_pkg",
            start_line=ms,
            end_line=me,
        )
        size_view_node(m_node, typography)
        nodes.append(m_node)
        e_mission = ViewEdge(
            id="bdd_uses_mission",
            sysml_id="pkg:Mission",
            source=sys_node.id,
            target=m_node.id,
            kind="uses",
            label="«use»",
            dashed=True,
            start_line=ms,
            end_line=me,
        )
        size_view_edge(e_mission, typography)
        edges.append(e_mission)

    for u in ir.units:
        us, ue = _span_lines(u.span)
        title = f"<{u.short_name}> {u.usage_name}" if u.short_name else u.usage_name
        subtitle = f": {u.def_name}" + (f" · {u.doc[:16]}" if u.doc else "")
        unode = ViewNode(
            id=f"unit_{u.usage_name}",
            sysml_id=f"unit:{u.usage_name}",
            kind="part_usage",
            shape="round_rect",
            stereotype="«part»",
            title=title,
            subtitle=subtitle,
            badges=_unit_badges(u),
            body_lines=_unit_body_lines(u, max_lines=3),
            style_role=_infer_unit_style_role(u),
            start_line=us,
            end_line=ue,
        )
        size_view_node(unode, typography)
        nodes.append(unode)

        edge_lbl = f"x{u.equivalent_count}" if u.equivalent_count > 1 else ""
        comp_edge = ViewEdge(
            id=f"bdd_comp_{u.usage_name}",
            sysml_id=f"unit:{u.usage_name}",
            source=sys_node.id,
            target=unode.id,
            kind="composition",
            label=edge_lbl,
            start_line=us,
            end_line=ue,
        )
        size_view_edge(comp_edge, typography)
        edges.append(comp_edge)

    lib_children: list[ViewNode] = []
    for item in ir.item_defs.values():
        ls, le = _span_lines(item.span)
        ino = ViewNode(
            id=f"lib_item_{item.name}",
            sysml_id=f"item:{item.name}",
            kind="item_def",
            shape="rect",
            stereotype="«item def»",
            title=item.name,
            body_lines=[f"{k}: {v}" for k, v in list(item.attributes.items())[:2]],
            style_role="library_item",
            start_line=ls,
            end_line=le,
        )
        size_view_node(ino, typography)
        lib_children.append(ino)

    for idef in ir.interface_defs.values():
        ls, le = _span_lines(idef.span)
        end_summary = [
            f"{e.name}: {'~' if e.conjugated else ''}{e.port_def_name}" for e in idef.ends[:2]
        ]
        ifno = ViewNode(
            id=f"lib_iface_{idef.name}",
            sysml_id=f"idef:{idef.name}",
            kind="interface_def",
            shape="rect",
            stereotype="«interface def»",
            title=idef.name,
            body_lines=end_summary,
            style_role="library_interface",
            start_line=ls,
            end_line=le,
        )
        size_view_node(ifno, typography)
        lib_children.append(ifno)

    if lib_children:
        ls, le = _span_lines(ir.package_spans.get("Library"))
        lib_container = ViewNode(
            id="pkg_Library",
            sysml_id="pkg:Library",
            kind="package",
            shape="rect",
            stereotype="«package»",
            title="Library",
            subtitle=f"{len(ir.item_defs)} items · {len(ir.port_defs)} ports · {len(ir.interface_defs)} interfaces",
            children=lib_children,
            is_container=True,
            style_role="package",
            start_line=ls,
            end_line=le,
        )
        size_view_node(lib_container, typography)
        nodes.append(lib_container)

    return ViewGraph(
        view_name="GeneralView",
        title="架构定义图 (BDD)",
        frame_label=f"bdd [package] {ir.package_name} · GeneralView",
        direction="DOWN",
        nodes=nodes,
        edges=edges,
    )


def _short_iface_name(iface_def: str) -> str:
    for suffix in ("Interface", "Joint"):
        if iface_def.endswith(suffix) and len(iface_def) > len(suffix):
            return iface_def[: -len(suffix)]
    return iface_def


def _format_folded_flow_label(base_tag: str, flow_tags: list[str]) -> str:
    """Build concise folded interface+flow label with length/count truncation guard."""
    if not flow_tags:
        return base_tag
    shown = flow_tags[:_MAX_FOLDED_FLOWS_SHOWN]
    extra = len(flow_tags) - len(shown)
    body = ", ".join(shown)
    if extra > 0:
        body = f"{body} +{extra}流"
    label = f"{base_tag} [{body}]"
    if len(label) > _MAX_FOLDED_LABEL_CHARS and len(shown) > 1:
        extra_total = len(flow_tags) - 1
        label = f"{base_tag} [{shown[0]} +{extra_total}流]"
    if len(label) > _MAX_FOLDED_LABEL_CHARS:
        label = label[: _MAX_FOLDED_LABEL_CHARS - 1] + "…"
    return label


def _build_ibd_interconnection_view(
    ir: GenericSystemIR,
    typography: dict[str, float],
) -> tuple[ViewGraph, dict[str, list[str]]]:
    """Build InterconnectionView (IBD) with deterministic interface+flow aggregation."""
    nodes: list[ViewNode] = []
    edges: list[ViewEdge] = []
    port_id_lookup: dict[tuple[str, str], str] = {}

    for u in ir.units:
        us, ue = _span_lines(u.span)
        port_specs: list[PortSpec] = []
        for p in u.ports:
            ps, pe = _span_lines(p.span, fallback=(us, ue))
            pid = f"{u.usage_name}.{p.name}"
            port_id_lookup[(u.usage_name, p.name)] = pid
            port_specs.append(
                PortSpec(
                    id=pid,
                    sysml_id=f"port:{pid}",
                    name=p.name,
                    port_type=p.port_def_name,
                    side=_pick_port_side(p),
                    start_line=ps,
                    end_line=pe,
                    width=10.0,
                    height=10.0,
                    direction=p.effective_direction,
                    category=p.category,
                    conjugated=p.conjugated,
                )
            )

        title = f"<{u.short_name}> {u.usage_name}" if u.short_name else u.usage_name
        subtitle = u.doc[:18] if u.doc else u.def_name
        unode = ViewNode(
            id=u.usage_name,
            sysml_id=f"unit:{u.usage_name}",
            kind="part_usage",
            shape="round_rect",
            stereotype=f"«{u.def_name}»" if u.def_name else "«part»",
            title=title,
            subtitle=subtitle,
            badges=_unit_badges(u),
            body_lines=_unit_body_lines(u, max_lines=2),
            ports=port_specs,
            style_role=_infer_unit_style_role(u),
            start_line=us,
            end_line=ue,
        )
        size_view_node(unode, typography, min_port_spacing=24.0)
        nodes.append(unode)

    flows_by_pair: dict[tuple[tuple[str, str], tuple[str, str]], list[FlowEdge]] = {}
    for fl in ir.flows:
        a = (fl.source_unit, fl.source_port)
        b = (fl.target_unit, fl.target_port)
        pair_key = (a, b) if a <= b else (b, a)
        flows_by_pair.setdefault(pair_key, []).append(fl)

    consumed_flow_ids: set[int] = set()
    folded_flows_by_iface: dict[str, list[str]] = {}

    for idx, iface in enumerate(ir.interfaces, start=1):
        src_ep = port_id_lookup.get((iface.source_unit, iface.source_port))
        tgt_ep = port_id_lookup.get((iface.target_unit, iface.target_port))
        if not src_ep or not tgt_ep:
            continue
        a = (iface.source_unit, iface.source_port)
        b = (iface.target_unit, iface.target_port)
        pair_key = (a, b) if a <= b else (b, a)
        matching_flows = flows_by_pair.get(pair_key, [])

        flow_tags: list[str] = []
        folded_names: list[str] = []
        for fl in matching_flows:
            consumed_flow_ids.add(id(fl))
            is_forward = (fl.source_unit == iface.source_unit and fl.source_port == iface.source_port)
            arrow = "→" if is_forward else "←"
            flow_tags.append(f"{fl.item_name} {arrow}" if is_forward else f"{arrow} {fl.item_name}")
            folded_names.append(fl.short_name or fl.usage_name or fl.item_name)

        base_tag = iface.short_name or iface.usage_name or f"IF{idx}"
        short_def = _short_iface_name(iface.interface_def_name)
        if flow_tags:
            label = _format_folded_flow_label(base_tag, flow_tags)
        elif short_def:
            label = f"{base_tag}: {short_def}"
        else:
            label = base_tag

        is_line, ie_line = _span_lines(iface.span)
        eid = f"iface_{iface.short_name or iface.usage_name or idx}"
        esysml = f"iface:{iface.usage_name or iface.short_name or idx}"
        folded_flows_by_iface[esysml] = folded_names

        ve = ViewEdge(
            id=eid,
            sysml_id=esysml,
            source=src_ep,
            target=tgt_ep,
            kind=iface.category or "generic",
            label=label,
            dashed=(iface.category in ("control_signal", "data_link")),
            start_line=is_line,
            end_line=ie_line,
        )
        size_view_edge(ve, typography)
        edges.append(ve)

    for idx, fl in enumerate(ir.flows, start=1):
        if id(fl) in consumed_flow_ids:
            continue
        src_ep = port_id_lookup.get((fl.source_unit, fl.source_port))
        tgt_ep = port_id_lookup.get((fl.target_unit, fl.target_port))
        if not src_ep or not tgt_ep:
            continue
        fs, fe = _span_lines(fl.span)
        ftag = fl.short_name or fl.usage_name or f"FL{idx}"
        ve = ViewEdge(
            id=f"flow_{ftag}",
            sysml_id=f"flow:{ftag}",
            source=src_ep,
            target=tgt_ep,
            kind="flow_isolated",
            label=f"{ftag}: {fl.item_name} →",
            dashed=True,
            start_line=fs,
            end_line=fe,
        )
        size_view_edge(ve, typography)
        edges.append(ve)

    return (
        ViewGraph(
            view_name="InterconnectionView",
            title="多端口互联图 (IBD)",
            frame_label=f"ibd [part] {ir.system_def_name or ir.package_name} · InterconnectionView",
            direction="RIGHT",
            nodes=nodes,
            edges=edges,
        ),
        folded_flows_by_iface,
    )


def _build_requirement_view(
    ir: GenericSystemIR,
    typography: dict[str, float],
    *,
    judge_outcomes: Mapping[str, Any] | None = None,
) -> ViewGraph:
    """Build RequirementView (verifications -> requirements -> satisfied system/units)."""
    nodes: list[ViewNode] = []
    edges: list[ViewEdge] = []

    req_node_by_key: dict[str, str] = {}
    ver_node_ids: dict[str, str] = {}

    for vc in ir.verifications:
        vs, ve_line = _span_lines(vc.span)
        vid = f"ver_{vc.def_name}"
        ver_node_ids[vc.def_name] = vid
        vnode = ViewNode(
            id=vid,
            sysml_id=f"ver:{vc.def_name}",
            kind="verification",
            shape="rect",
            stereotype="«verification»",
            title=vc.def_name,
            subtitle=(f"subject {vc.subject_name}: {vc.subject_type}" if vc.subject_type else vc.subject_name),
            body_lines=[f"验证覆盖 {len(vc.verified_reqs)} 项需求"],
            style_role="verification",
            start_line=vs,
            end_line=ve_line,
        )
        size_view_node(vnode, typography)
        nodes.append(vnode)

    # Collect satisfied targets referenced by requirements
    subject_nodes: dict[str, ViewNode] = {}
    unit_by_name = ir.unit_map()

    def _ensure_subject_node(subj_name: str) -> str:
        if subj_name in subject_nodes:
            return subject_nodes[subj_name].id
        if subj_name in unit_by_name:
            u = unit_by_name[subj_name]
            us, ue = _span_lines(u.span)
            sn = ViewNode(
                id=f"subj_{u.usage_name}",
                sysml_id=f"unit:{u.usage_name}",
                kind="part_usage",
                shape="round_rect",
                stereotype="«part»",
                title=f"<{u.short_name}> {u.usage_name}" if u.short_name else u.usage_name,
                subtitle=u.doc[:20] if u.doc else u.def_name,
                style_role=_infer_unit_style_role(u),
                start_line=us,
                end_line=ue,
            )
        else:
            sys_s, sys_e = _span_lines(ir.system_def_span)
            sys_type = ir.system_usages.get(subj_name, ir.system_def_name or ir.package_name)
            sn = ViewNode(
                id=f"subj_{subj_name}",
                sysml_id=f"def:{ir.system_def_name or 'System'}",
                kind="part_def",
                shape="rect",
                stereotype="«system»",
                title=f"{subj_name} : {sys_type}" if subj_name != sys_type else sys_type,
                subtitle=ir.doc[:24] if ir.doc else "",
                style_role="system_def",
                start_line=sys_s,
                end_line=sys_e,
            )
        size_view_node(sn, typography)
        subject_nodes[subj_name] = sn
        nodes.append(sn)
        return sn.id

    for idx, req in enumerate(ir.requirements, start=1):
        rs, re_line = _span_lines(req.span)
        rid = req.short_name or req.def_name or f"R{idx}"
        node_id = f"req_{rid}"
        for alias in {rid, req.short_name, req.usage_name, req.def_name} - {""}:
            req_node_by_key[alias] = node_id

        out_info = _extract_outcome_fields((judge_outcomes or {}).get(rid))
        vstatus = str(out_info.get("status") or ("UNVERIFIED" if not req.auto_verifiable else "NOT_RUN"))
        measured = str(out_info.get("measured_display") or "")
        margin = out_info.get("margin")

        badges: list[BadgeSpec] = []
        if vstatus == "PASS":
            badges.append(BadgeSpec(text=f"PASS · {measured}" if measured else "PASS", kind="judge_pass", icon="check"))
        elif vstatus == "FAIL":
            badges.append(BadgeSpec(text=f"FAIL · {measured}" if measured else "FAIL", kind="judge_fail"))
        elif vstatus == "UNVERIFIED":
            badges.append(BadgeSpec(text="未自动验证", kind="unverified"))
        else:
            badges.append(BadgeSpec(text="NOT_RUN", kind="judge_not_run"))

        if not math.isclose(float(req.judge_unit_scale), 1.0, rel_tol=1e-12):
            badges.append(BadgeSpec(text=f"×{req.judge_unit_scale:g}", kind="unit_scale"))

        body_lines: list[str] = []
        if req.doc:
            body_lines.extend(wrap_text(req.doc, 220.0, typography["font_size_body"], typography=typography)[:2])
        if req.constraint_expr:
            body_lines.append(f"约束：{req.constraint_expr}")
        if req.judge_metric_key:
            body_lines.append(f"指标：{req.judge_metric_key}")
        if isinstance(margin, (int, float)) and not isinstance(margin, bool):
            body_lines.append(f"裕度：{margin:+.4g}")

        rnode = ViewNode(
            id=node_id,
            sysml_id=f"req:{rid}",
            kind="requirement",
            shape="rect",
            stereotype="«requirement»",
            title=f"<{req.short_name}> {req.def_name}" if req.short_name else req.def_name,
            subtitle=(f"usage: {req.usage_name}" if req.usage_name else ""),
            badges=badges,
            body_lines=body_lines,
            style_role="requirement",
            start_line=rs,
            end_line=re_line,
        )
        size_view_node(rnode, typography)
        nodes.append(rnode)

        for s_idx, subj in enumerate(req.satisfied_by, start=1):
            subj_nid = _ensure_subject_node(subj)
            se = ViewEdge(
                id=f"sat_{rid}_{s_idx}",
                sysml_id=f"req:{rid}",
                source=node_id,
                target=subj_nid,
                kind="satisfy",
                label="«satisfy»",
                dashed=True,
                start_line=rs,
                end_line=re_line,
            )
            size_view_edge(se, typography)
            edges.append(se)

    for vc in ir.verifications:
        vid = ver_node_ids.get(vc.def_name)
        if not vid:
            continue
        vs, ve_line = _span_lines(vc.span)
        for v_idx, vreq in enumerate(vc.verified_reqs, start=1):
            target_rnid = req_node_by_key.get(vreq)
            if not target_rnid:
                continue
            ve = ViewEdge(
                id=f"ver_{vc.def_name}_{v_idx}",
                sysml_id=f"ver:{vc.def_name}",
                source=vid,
                target=target_rnid,
                kind="verify",
                label="«verify»",
                dashed=True,
                start_line=vs,
                end_line=ve_line,
            )
            size_view_edge(ve, typography)
            edges.append(ve)

    return ViewGraph(
        view_name="RequirementView",
        title="需求与验证图 (Req)",
        frame_label=f"req [package] {ir.package_name} · RequirementView",
        direction="DOWN",
        nodes=nodes,
        edges=edges,
    )


def build_generic_grid_view(
    ir: GenericSystemIR,
    *,
    judge_outcomes: Mapping[str, Any] | None = None,
    field_catalog: Mapping[str, Any] | None = None,
) -> GridViewData:
    """Build complete domain-independent ``GridViewData`` (parameters, requirements, summary)."""
    param_rows: list[GridParamRow] = []
    origin_counts: dict[str, int] = {}

    for attr in ir.mission_attrs.values():
        as_, ae_ = _span_lines(attr.attr_span)
        zh_lbl, phys_unit = _lookup_catalog_entry(field_catalog, attr.name)
        o_lvl = attr.origin_level or ("user" if attr.locked else "")
        o_ref = attr.origin_ref or (f"locked:{attr.lock_source}" if attr.locked and attr.lock_source else "")
        if o_lvl:
            origin_counts[o_lvl] = origin_counts.get(o_lvl, 0) + 1
        param_rows.append(
            GridParamRow(
                sysml_id=f"attr:{attr.path}",
                owner_id=f"pkg:{attr.owner_id or 'Mission'}",
                group="Mission",
                owner_short=(attr.owner_id or "MIS").upper()[:6],
                owner_name=attr.owner_id or "Mission",
                attr_name=attr.name,
                attr_path=attr.path,
                zh_label=zh_lbl,
                value_text=_fmt_val(attr.value) if attr.value is not None else attr.raw_expr,
                unit=phys_unit,
                value_mode="直接值",
                formula_expr="",
                locked=attr.locked,
                lock_source=attr.lock_source or "",
                sheet_fields=[],
                equivalent_badge="",
                source_category=o_lvl or "模型配置",
                basis_note=o_ref,
                start_line=as_,
                end_line=ae_,
                origin_level=o_lvl,
                origin_ref=o_ref,
            )
        )

    for u in ir.iter_all_units():
        us, ue = _span_lines(u.span)
        eq_badge = f"x{u.equivalent_count}" if u.equivalent_count > 1 else ""
        for attr in u.attrs.values():
            as_, ae_ = _span_lines(attr.attr_span, fallback=(us, ue))
            zh_lbl, phys_unit = _lookup_catalog_entry(field_catalog, attr.name)
            o_lvl = attr.origin_level or ("user" if attr.locked else "")
            o_ref = attr.origin_ref or (f"locked:{attr.lock_source}" if attr.locked and attr.lock_source else "")
            if o_lvl:
                origin_counts[o_lvl] = origin_counts.get(o_lvl, 0) + 1
            param_rows.append(
                GridParamRow(
                    sysml_id=f"attr:{attr.path}",
                    owner_id=f"unit:{u.usage_name}",
                    group=u.def_name or "Unit",
                    owner_short=u.short_name,
                    owner_name=u.usage_name,
                    attr_name=attr.name,
                    attr_path=attr.path,
                    zh_label=zh_lbl,
                    value_text=_fmt_val(attr.value) if attr.value is not None else attr.raw_expr,
                    unit=phys_unit,
                    value_mode="库默认" if attr.is_default else "直接值",
                    formula_expr="",
                    locked=attr.locked,
                    lock_source=attr.lock_source or "",
                    sheet_fields=[],
                    equivalent_badge=eq_badge,
                    source_category=o_lvl or ("元件库默认" if attr.is_default else "模型配置"),
                    basis_note=o_ref,
                    start_line=as_,
                    end_line=ae_,
                    origin_level=o_lvl,
                    origin_ref=o_ref,
                )
            )

    req_rows: list[GridRequirementRow] = []
    req_status_counts: dict[str, int] = {}
    for req in ir.requirements:
        rs, re_line = _span_lines(req.span)
        rid = req.short_name or req.def_name
        out_info = _extract_outcome_fields((judge_outcomes or {}).get(rid))
        vstatus = str(out_info.get("status") or ("UNVERIFIED" if not req.auto_verifiable else "NOT_RUN"))
        measured = str(out_info.get("measured_display") or "")
        detail = str(out_info.get("detail") or "")
        req_status_counts[vstatus] = req_status_counts.get(vstatus, 0) + 1
        req_rows.append(
            GridRequirementRow(
                sysml_id=f"req:{rid}",
                short_name=rid,
                def_name=req.def_name,
                usage_name=req.usage_name,
                doc=req.doc,
                constraint_expr=req.constraint_expr or "",
                extra_params_text="",
                judge_metric_key=req.judge_metric_key,
                judge_unit_scale=float(req.judge_unit_scale),
                unit_scale_note=f"×{req.judge_unit_scale:g}",
                auto_verifiable=req.auto_verifiable,
                satisfied_by=", ".join(req.satisfied_by),
                verified_by=", ".join(req.verified_by),
                locked=False,
                verify_status=vstatus,
                start_line=rs,
                end_line=re_line,
                measured_value=measured,
                judge_detail=detail,
            )
        )

    summary = {
        "total_params": len(param_rows),
        "locked_params": sum(1 for p in param_rows if p.locked),
        "origin_counts": origin_counts,
        "total_requirements": len(req_rows),
        "req_status_counts": req_status_counts,
    }
    return GridViewData(parameters=param_rows, requirements=req_rows, summary=summary)


def _build_elements_index_and_browser(
    ir: GenericSystemIR,
    folded_flows_by_iface: dict[str, list[str]],
    *,
    has_req_view: bool = False,
    judge_outcomes: Mapping[str, Any] | None = None,
    field_catalog: Mapping[str, Any] | None = None,
) -> tuple[dict[str, dict[str, Any]], BrowserNode]:
    elements: dict[str, dict[str, Any]] = {}

    rs, re_ = _span_lines(ir.package_spans.get(ir.package_name))
    root_id = f"pkg:{ir.package_name}"
    root_views = ["GeneralView", "InterconnectionView"] + (["RequirementView"] if has_req_view else [])
    elements[root_id] = {
        "sysml_id": root_id,
        "kind": "package",
        "stereotype": "«package»",
        "short_name": "",
        "en_name": ir.package_name,
        "zh_name": ir.doc,
        "doc": ir.doc,
        "start_line": rs,
        "end_line": re_,
        "views": root_views,
        "badges": [],
        "attributes": [],
    }

    sys_s, sys_e = _span_lines(ir.system_def_span)
    sys_id = f"def:{ir.system_def_name or 'System'}"
    elements[sys_id] = {
        "sysml_id": sys_id,
        "kind": "part_def",
        "stereotype": "«part def»",
        "short_name": "",
        "en_name": ir.system_def_name or ir.package_name,
        "zh_name": ir.doc,
        "doc": ir.doc,
        "start_line": sys_s,
        "end_line": sys_e,
        "views": ["GeneralView"] + (["RequirementView"] if has_req_view else []),
        "badges": ([{"text": ir.backend_hint, "kind": "backend"}] if ir.backend_hint else []),
        "attributes": [],
    }

    unit_tree_nodes: list[BrowserNode] = []
    for u in ir.units:
        us, ue = _span_lines(u.span)
        uid = f"unit:{u.usage_name}"
        attr_entries: list[dict[str, Any]] = []
        for attr in u.attrs.values():
            as_, ae_ = _span_lines(attr.attr_span, fallback=(us, ue))
            aid = f"attr:{attr.path}"
            zh_lbl, phys_unit = _lookup_catalog_entry(field_catalog, attr.name)
            entry = {
                "sysml_id": aid,
                "attr_name": attr.name,
                "attr_path": attr.path,
                "zh_label": zh_lbl,
                "value_text": _fmt_val(attr.value) if attr.value is not None else attr.raw_expr,
                "unit": phys_unit,
                "value_mode": "库默认" if attr.is_default else "直接值",
                "locked": attr.locked,
                "lock_source": attr.lock_source or "",
                "origin_level": attr.origin_level or "",
                "origin_ref": attr.origin_ref or "",
                "start_line": as_,
                "end_line": ae_,
            }
            attr_entries.append(entry)
            elements[aid] = {
                "sysml_id": aid,
                "parent_sysml_id": uid,
                "kind": "attribute",
                "stereotype": "«attribute»",
                "short_name": "",
                "en_name": attr.path,
                "zh_name": zh_lbl,
                "doc": "",
                "start_line": as_,
                "end_line": ae_,
                "views": ["GeneralView", "InterconnectionView"],
                "badges": ([{"text": "🔒 @Locked", "kind": "locked"}] if attr.locked else []),
                "attributes": [entry],
            }

        elements[uid] = {
            "sysml_id": uid,
            "kind": "part_usage",
            "stereotype": f"«{u.def_name}»" if u.def_name else "«part»",
            "short_name": u.short_name,
            "en_name": u.usage_name,
            "zh_name": u.doc,
            "doc": u.doc,
            "start_line": us,
            "end_line": ue,
            "views": ["GeneralView", "InterconnectionView"],
            "badges": [{"text": b.text, "kind": b.kind} for b in _unit_badges(u)],
            "attributes": attr_entries,
        }

        port_tree_nodes: list[BrowserNode] = []
        for p in u.ports:
            ps, pe = _span_lines(p.span, fallback=(us, ue))
            pid = f"port:{u.usage_name}.{p.name}"
            conj = "~" if p.conjugated else ""
            elements[pid] = {
                "sysml_id": pid,
                "parent_sysml_id": uid,
                "kind": "port",
                "stereotype": "«port»",
                "short_name": "",
                "en_name": f"{u.usage_name}.{p.name}",
                "zh_name": f"{conj}{p.port_def_name} ({p.effective_direction or 'undirected'})",
                "doc": "",
                "start_line": ps,
                "end_line": pe,
                "views": ["InterconnectionView"],
                "badges": [],
                "attributes": [],
            }
            port_tree_nodes.append(
                BrowserNode(
                    sysml_id=pid,
                    label=f"{p.name} : {conj}{p.port_def_name}",
                    zh_label=p.effective_direction,
                    kind="port",
                    start_line=ps,
                    end_line=pe,
                )
            )

        unit_tree_nodes.append(
            BrowserNode(
                sysml_id=uid,
                label=f"<{u.short_name}> {u.usage_name}" if u.short_name else u.usage_name,
                zh_label=u.doc,
                kind="part_usage",
                start_line=us,
                end_line=ue,
                children=port_tree_nodes,
            )
        )

    iface_tree_nodes: list[BrowserNode] = []
    for idx, iface in enumerate(ir.interfaces, start=1):
        is_, ie_ = _span_lines(iface.span)
        iid = f"iface:{iface.usage_name or iface.short_name or idx}"
        folded = folded_flows_by_iface.get(iid, [])
        elements[iid] = {
            "sysml_id": iid,
            "kind": "interface",
            "stereotype": f"«{iface.interface_def_name or 'interface'}»",
            "short_name": iface.short_name,
            "en_name": iface.usage_name or iface.short_name or f"IF{idx}",
            "zh_name": f"{iface.source_unit}.{iface.source_port} → {iface.target_unit}.{iface.target_port}",
            "doc": f"折叠流：{', '.join(folded)}" if folded else "",
            "start_line": is_,
            "end_line": ie_,
            "views": ["InterconnectionView"],
            "badges": [],
            "attributes": [],
        }
        iface_tree_nodes.append(
            BrowserNode(
                sysml_id=iid,
                label=f"<{iface.short_name}> {iface.usage_name}" if iface.short_name else iface.usage_name,
                zh_label=iface.interface_def_name,
                kind="connection",
                start_line=is_,
                end_line=ie_,
            )
        )

    for idx, fl in enumerate(ir.flows, start=1):
        fs, fe = _span_lines(fl.span)
        ftag = fl.short_name or fl.usage_name or f"FL{idx}"
        fid = f"flow:{ftag}"
        elements[fid] = {
            "sysml_id": fid,
            "kind": "flow",
            "stereotype": "«flow»",
            "short_name": fl.short_name,
            "en_name": ftag,
            "zh_name": f"{fl.item_name}: {fl.source_unit}.{fl.source_port} → {fl.target_unit}.{fl.target_port}",
            "doc": "",
            "start_line": fs,
            "end_line": fe,
            "views": ["InterconnectionView"],
            "badges": [],
            "attributes": [],
        }

    # Library items & interfaces
    for item in ir.item_defs.values():
        ls, le = _span_lines(item.span)
        iid = f"item:{item.name}"
        elements[iid] = {
            "sysml_id": iid,
            "kind": "item_def",
            "stereotype": "«item def»",
            "short_name": "",
            "en_name": item.name,
            "zh_name": item.doc,
            "doc": item.doc,
            "start_line": ls,
            "end_line": le,
            "views": ["GeneralView"],
            "badges": [],
            "attributes": [],
        }
    for idef in ir.interface_defs.values():
        ls, le = _span_lines(idef.span)
        iid = f"idef:{idef.name}"
        elements[iid] = {
            "sysml_id": iid,
            "kind": "interface_def",
            "stereotype": "«interface def»",
            "short_name": "",
            "en_name": idef.name,
            "zh_name": idef.doc,
            "doc": idef.doc,
            "start_line": ls,
            "end_line": le,
            "views": ["GeneralView"],
            "badges": [],
            "attributes": [],
        }

    param_pkg_tree_nodes: list[BrowserNode] = []
    if ir.mission_attrs:
        attrs_by_pkg: dict[str, list[Any]] = {}
        for a in ir.mission_attrs.values():
            pkg_key = (a.owner_id or "Mission").strip() or "Mission"
            attrs_by_pkg.setdefault(pkg_key, []).append(a)

        all_m_entries: list[dict[str, Any]] = []
        for pkg_name, pkg_attrs in attrs_by_pkg.items():
            pkg_sid = f"pkg:{pkg_name}"
            ps, pe = _span_lines(
                ir.package_spans.get(pkg_name)
                or ir.package_spans.get("Mission")
                or ir.package_spans.get("Environment"),
                fallback=(rs, re_),
            )
            pkg_entries: list[dict[str, Any]] = []
            attr_nodes: list[BrowserNode] = []
            for a in pkg_attrs:
                as_, ae_ = _span_lines(a.attr_span, (ps, pe))
                zh_lbl, phys_unit = _lookup_catalog_entry(field_catalog, a.name)
                val_txt = _fmt_val(a.value) if a.value is not None else a.raw_expr
                entry = {
                    "sysml_id": f"attr:{a.path}",
                    "attr_name": a.name,
                    "attr_path": a.path,
                    "zh_label": zh_lbl,
                    "value_text": val_txt,
                    "unit": phys_unit,
                    "locked": a.locked,
                    "origin_level": a.origin_level or "",
                    "start_line": as_,
                    "end_line": ae_,
                }
                pkg_entries.append(entry)
                all_m_entries.append(entry)
                elements[f"attr:{a.path}"] = {
                    "sysml_id": f"attr:{a.path}",
                    "parent_sysml_id": pkg_sid,
                    "kind": "attribute",
                    "stereotype": "«attribute»",
                    "short_name": "",
                    "en_name": a.path,
                    "zh_name": zh_lbl,
                    "doc": "",
                    "start_line": as_,
                    "end_line": ae_,
                    "views": ["GeneralView"],
                    "badges": ([{"text": "🔒 @Locked", "kind": "locked"}] if a.locked else []),
                    "attributes": [entry],
                }
                attr_nodes.append(
                    BrowserNode(
                        sysml_id=f"attr:{a.path}",
                        label=f"{a.name} = {val_txt}" + (f" {phys_unit}" if phys_unit else ""),
                        zh_label=(zh_lbl if zh_lbl != a.name else ""),
                        kind="attribute",
                        badges=(["🔒"] if a.locked else []),
                        start_line=as_,
                        end_line=ae_,
                    )
                )

            zh_pkg = "任务与环境参数" if pkg_name in ("Mission", "Environment") else f"{pkg_name} 参数"
            elements[pkg_sid] = {
                "sysml_id": pkg_sid,
                "kind": "package",
                "stereotype": "«package»",
                "short_name": "",
                "en_name": pkg_name,
                "zh_name": zh_pkg,
                "doc": "",
                "start_line": ps,
                "end_line": pe,
                "views": ["GeneralView"],
                "badges": [],
                "attributes": pkg_entries,
            }
            param_pkg_tree_nodes.append(
                BrowserNode(
                    sysml_id=pkg_sid,
                    label=pkg_name,
                    zh_label=f"{len(pkg_attrs)} 项参数",
                    kind="package",
                    start_line=ps,
                    end_line=pe,
                    children=attr_nodes,
                )
            )

        if "pkg:Mission" not in elements:
            ms, me = _span_lines(
                ir.package_spans.get("Mission") or ir.package_spans.get("Environment"),
                fallback=(rs, re_),
            )
            elements["pkg:Mission"] = {
                "sysml_id": "pkg:Mission",
                "kind": "package",
                "stereotype": "«package»",
                "short_name": "",
                "en_name": "Mission",
                "zh_name": "任务与环境参数",
                "doc": "",
                "start_line": ms,
                "end_line": me,
                "views": ["GeneralView"],
                "badges": [],
                "attributes": all_m_entries,
            }

    # Requirements & Verification cases (req:* / ver:*) in elements_index & browser_view
    req_tree_nodes: list[BrowserNode] = []
    for req in ir.requirements:
        r_s, r_e = _span_lines(req.span)
        rid = req.short_name or req.def_name
        sid = f"req:{rid}"
        out_info = _extract_outcome_fields((judge_outcomes or {}).get(rid))
        vstatus = str(out_info.get("status") or ("UNVERIFIED" if not req.auto_verifiable else "NOT_RUN"))
        measured = str(out_info.get("measured_display") or "")
        margin = out_info.get("margin")
        badge_kind = (
            "judge_pass" if vstatus == "PASS"
            else ("judge_fail" if vstatus == "FAIL" else ("unverified" if vstatus == "UNVERIFIED" else "judge_not_run"))
        )
        elements[sid] = {
            "sysml_id": sid,
            "kind": "requirement",
            "stereotype": "«requirement»",
            "short_name": rid,
            "en_name": req.def_name,
            "zh_name": req.doc,
            "doc": req.doc,
            "constraint_expr": req.constraint_expr or "",
            "judge_metric_key": req.judge_metric_key,
            "verify_status": vstatus,
            "measured_value": measured,
            "margin": margin,
            "satisfied_by": list(req.satisfied_by),
            "verified_by": list(req.verified_by),
            "start_line": r_s,
            "end_line": r_e,
            "views": ["RequirementView"] if has_req_view else [],
            "badges": [{"text": vstatus, "kind": badge_kind}],
            "attributes": [],
        }
        req_tree_nodes.append(
            BrowserNode(
                sysml_id=sid,
                label=f"<{rid}> {req.def_name}",
                zh_label=req.doc,
                kind="requirement",
                badges=[vstatus],
                start_line=r_s,
                end_line=r_e,
            )
        )

    ver_tree_nodes: list[BrowserNode] = []
    for vc in ir.verifications:
        v_s, v_e = _span_lines(vc.span)
        sid = f"ver:{vc.def_name}"
        elements[sid] = {
            "sysml_id": sid,
            "kind": "verification",
            "stereotype": "«verification»",
            "short_name": "",
            "en_name": vc.def_name,
            "zh_name": f"验证 {len(vc.verified_reqs)} 项需求",
            "doc": f"subject {vc.subject_name}: {vc.subject_type}" if vc.subject_type else vc.subject_name,
            "verified_reqs": list(vc.verified_reqs),
            "start_line": v_s,
            "end_line": v_e,
            "views": ["RequirementView"] if has_req_view else [],
            "badges": [],
            "attributes": [],
        }
        ver_tree_nodes.append(
            BrowserNode(
                sysml_id=sid,
                label=vc.def_name,
                zh_label=f"验证 {len(vc.verified_reqs)} 项",
                kind="verification",
                start_line=v_s,
                end_line=v_e,
            )
        )

    top_children: list[BrowserNode] = [
        BrowserNode(
            sysml_id=sys_id,
            label=ir.system_def_name or "System",
            zh_label=f"{len(ir.units)} 单机",
            kind="part_def",
            start_line=sys_s,
            end_line=sys_e,
            children=unit_tree_nodes + iface_tree_nodes,
        )
    ]
    top_children.extend(param_pkg_tree_nodes)
    if req_tree_nodes or ver_tree_nodes:
        req_pkg_s, req_pkg_e = _span_lines(ir.package_spans.get("Requirements"), fallback=(rs, re_))
        top_children.append(
            BrowserNode(
                sysml_id="pkg:Requirements",
                label="Requirements",
                zh_label=f"{len(req_tree_nodes)} 需求 · {len(ver_tree_nodes)} 验证",
                kind="package",
                start_line=req_pkg_s,
                end_line=req_pkg_e,
                children=req_tree_nodes + ver_tree_nodes,
            )
        )
        elements["pkg:Requirements"] = {
            "sysml_id": "pkg:Requirements",
            "kind": "package",
            "stereotype": "«package»",
            "short_name": "",
            "en_name": "Requirements",
            "zh_name": f"{len(req_tree_nodes)} 需求 · {len(ver_tree_nodes)} 验证",
            "doc": "",
            "start_line": req_pkg_s,
            "end_line": req_pkg_e,
            "views": ["RequirementView"] if has_req_view else [],
            "badges": [],
            "attributes": [],
        }

    browser = BrowserNode(
        sysml_id=root_id,
        label=ir.package_name,
        zh_label=ir.doc,
        kind="package",
        start_line=rs,
        end_line=re_,
        children=top_children,
    )
    return elements, browser


def build_generic_bdd_ibd_views(
    ir: GenericSystemIR,
    *,
    typography: dict[str, float] | None = None,
) -> ViewSubsetBundle:
    """Build M1b's backward-compatible 2-view BDD (``GeneralView``) + IBD (``InterconnectionView``) bundle."""
    t = typography or load_typography()
    bdd = _build_bdd_general_view(ir, t)
    ibd, folded_flows = _build_ibd_interconnection_view(ir, t)
    elements_index, browser_node = _build_elements_index_and_browser(ir, folded_flows, has_req_view=False)
    return ViewSubsetBundle(
        package_name=ir.package_name,
        doc=ir.doc,
        backend_hint=ir.backend_hint,
        mode=ir.mode,
        views={
            "GeneralView": bdd,
            "InterconnectionView": ibd,
        },
        elements_index=elements_index,
        browser_view=browser_node,
        grid_view=None,
    )


def build_generic_views(
    ir: GenericSystemIR,
    *,
    typography: dict[str, float] | None = None,
    include_requirements: bool = True,
    include_grid: bool = True,
    judge_outcomes: Mapping[str, Any] | None = None,
    field_catalog: Mapping[str, Any] | None = None,
) -> ViewSubsetBundle:
    """Build full domain-independent multi-view bundle (BDD + IBD + optional RequirementView + GridView)."""
    t = typography or load_typography()
    bdd = _build_bdd_general_view(ir, t)
    ibd, folded_flows = _build_ibd_interconnection_view(ir, t)

    views: dict[str, ViewGraph] = {
        "GeneralView": bdd,
        "InterconnectionView": ibd,
    }
    has_req_view = bool(include_requirements and (ir.requirements or ir.verifications))
    if has_req_view:
        views["RequirementView"] = _build_requirement_view(ir, t, judge_outcomes=judge_outcomes)

    grid = (
        build_generic_grid_view(ir, judge_outcomes=judge_outcomes, field_catalog=field_catalog)
        if include_grid
        else None
    )
    elements_index, browser_node = _build_elements_index_and_browser(
        ir,
        folded_flows,
        has_req_view=has_req_view,
        judge_outcomes=judge_outcomes,
        field_catalog=field_catalog,
    )
    return ViewSubsetBundle(
        package_name=ir.package_name,
        doc=ir.doc,
        backend_hint=ir.backend_hint,
        mode=ir.mode,
        views=views,
        elements_index=elements_index,
        browser_view=browser_node,
        grid_view=grid,
    )


__all__ = [
    "build_generic_bdd_ibd_views",
    "build_generic_grid_view",
    "build_generic_views",
]
