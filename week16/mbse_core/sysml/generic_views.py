"""Domain-independent BDD (``GeneralView``) + IBD (``InterconnectionView``) view builder.

Features:
- Deterministic IBD visual aggregation: retains all ``interface`` and ``flow`` edges in IR,
  folds matching port-pair ``flow`` medium names & directions into the interface edge's composite
  label (preventing parallel duplicate edges), and renders only orphan flows as dashed
  ``flow_isolated`` edges.
- Category-driven multi-port side placement (power WEST/EAST, signal/data NORTH/SOUTH,
  mechanical WEST/EAST or SOUTH/NORTH) sized with generous spacing for ELK 0.12.2 5/5 checks.
- Emits ``elements_index`` and ``BrowserNode`` matching ``studio_assets/studio.js`` contracts.
Zero dependency on ``v14_*``.
"""

from __future__ import annotations

from typing import Any

from mbse_core.render.view_types import (
    BadgeSpec,
    BrowserNode,
    PortSpec,
    ViewEdge,
    ViewGraph,
    ViewNode,
    ViewSubsetBundle,
    load_typography,
    size_view_edge,
    size_view_node,
)

from .generic_ir import FlowEdge, GenericSystemIR, PortUsageIR, UnitNode
from .parser import SourceSpan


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
        # Mechanical load ports on bottom/top borders (in -> SOUTH, out -> NORTH)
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
    # Prefer explicitly redefined attrs first, then defaults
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

    # Optional Mission / Environment summary card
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

    # Unit part usages under system_def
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

    # Compact Library container (items & interfaces)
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


def _build_ibd_interconnection_view(
    ir: GenericSystemIR,
    typography: dict[str, float],
) -> tuple[ViewGraph, dict[str, list[str]]]:
    """Build InterconnectionView (IBD) with deterministic interface+flow aggregation.

    Returns ``(ViewGraph, folded_flows_by_iface_id)``.
    """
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

    # Index flows by unordered port-pair so we fold matching flows into the interface label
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
            label = f"{base_tag} [{', '.join(flow_tags)}]"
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
            kind=iface.category or "mech_load",
            label=label,
            dashed=(iface.category in ("control_signal", "data_link")),
            start_line=is_line,
            end_line=ie_line,
        )
        size_view_edge(ve, typography)
        edges.append(ve)

    # Render isolated flows (flows with no matching interface edge) as dashed flow_isolated edges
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


def _build_elements_index_and_browser(
    ir: GenericSystemIR,
    folded_flows_by_iface: dict[str, list[str]],
) -> tuple[dict[str, dict[str, Any]], BrowserNode]:
    elements: dict[str, dict[str, Any]] = {}

    rs, re_ = _span_lines(ir.package_spans.get(ir.package_name))
    root_id = f"pkg:{ir.package_name}"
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
        "views": ["GeneralView", "InterconnectionView"],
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
        "views": ["GeneralView"],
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
            entry = {
                "sysml_id": aid,
                "attr_name": attr.name,
                "attr_path": attr.path,
                "zh_label": attr.name,
                "value_text": _fmt_val(attr.value) if attr.value is not None else attr.raw_expr,
                "unit": "",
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
                "zh_name": attr.name,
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

    # Library items & interfaces in elements_index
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

    if ir.mission_attrs:
        ms, me = _span_lines(ir.package_spans.get("Mission") or ir.package_spans.get("Environment"))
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
            "attributes": [
                {
                    "sysml_id": f"attr:{a.path}",
                    "attr_name": a.name,
                    "attr_path": a.path,
                    "zh_label": a.name,
                    "value_text": _fmt_val(a.value) if a.value is not None else a.raw_expr,
                    "locked": a.locked,
                    "origin_level": a.origin_level or "",
                    "start_line": _span_lines(a.attr_span, (ms, me))[0],
                    "end_line": _span_lines(a.attr_span, (ms, me))[1],
                }
                for a in ir.mission_attrs.values()
            ],
        }

    browser = BrowserNode(
        sysml_id=root_id,
        label=ir.package_name,
        zh_label=ir.doc,
        kind="package",
        start_line=rs,
        end_line=re_,
        children=[
            BrowserNode(
                sysml_id=sys_id,
                label=ir.system_def_name or "System",
                zh_label=f"{len(ir.units)} 单机",
                kind="part_def",
                start_line=sys_s,
                end_line=sys_e,
                children=unit_tree_nodes + iface_tree_nodes,
            )
        ],
    )
    return elements, browser


def build_generic_bdd_ibd_views(
    ir: GenericSystemIR,
    *,
    typography: dict[str, float] | None = None,
) -> ViewSubsetBundle:
    """Build M1b's domain-independent BDD (``GeneralView``) + IBD (``InterconnectionView``) bundle."""
    t = typography or load_typography()
    bdd = _build_bdd_general_view(ir, t)
    ibd, folded_flows = _build_ibd_interconnection_view(ir, t)
    elements_index, browser_node = _build_elements_index_and_browser(ir, folded_flows)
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


__all__ = ["build_generic_bdd_ibd_views"]
