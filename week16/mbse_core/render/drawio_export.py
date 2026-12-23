"""Domain-independent multi-tab Draw.io (``.drawio`` / ``<mxfile>``) unidirectional exporter.

Supports both full 3-tab export (``GeneralView``, ``InterconnectionView``, ``RequirementView``)
and view-subset export (e.g., M1b's 2-tab ``GeneralView`` + ``InterconnectionView``).
Zero dependency on ``v14_*``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from html import escape
import math
import xml.etree.ElementTree as ET

from .layout_engine import AbsEdge, AbsNode, AbsPort, PositionedView
from .svg_render import BADGE_PALETTE, EDGE_PALETTE, NODE_PALETTE, PORT_CATEGORY_COLORS
from .view_types import estimate_text_width, load_typography

CANONICAL_DRAWIO_TABS: tuple[tuple[str, str, str], ...] = (
    ("GeneralView", "general-view", "GeneralView-架构定义"),
    ("InterconnectionView", "interconnection-view", "InterconnectionView-端口互联"),
    ("RequirementView", "requirement-view", "RequirementView-需求与验证"),
)

PAGE_OFFSET_X = 40.0
PAGE_OFFSET_Y = 48.0


def _num(v: float) -> str:
    s = f"{v:.2f}"
    return s.rstrip("0").rstrip(".") if "." in s else s


def _clamp01(v: float) -> float:
    return max(0.0, min(1.0, v))


def _cell_id(tab_prefix: str, raw_id: str) -> str:
    safe = "".join(ch if ch.isalnum() or ch in ("_", "-") else "_" for ch in raw_id)
    return f"{tab_prefix}__{safe}"


def _node_html_label(node: AbsNode) -> str:
    spec = node.spec
    if spec is None:
        return escape(node.id)
    if node.is_container:
        txt = f"{escape(spec.stereotype)} <b>{escape(spec.title)}</b>"
        if spec.subtitle:
            txt += f" · {escape(spec.subtitle)}"
        return txt

    parts: list[str] = []
    if spec.stereotype:
        parts.append(f'<div style="font-size:10px;color:#475569;">{escape(spec.stereotype)}</div>')
    if spec.title:
        parts.append(f'<div style="font-size:12.5px;font-weight:700;">{escape(spec.title)}</div>')
    if spec.subtitle:
        parts.append(f'<div style="font-size:11px;color:#334155;">{escape(spec.subtitle)}</div>')
    if spec.badges:
        badge_spans: list[str] = []
        for b in spec.badges:
            bg, bstroke, btxt = BADGE_PALETTE.get(b.kind, BADGE_PALETTE["info"])
            prefix = "🔒 " if b.icon == "lock" else ("✓ " if b.icon == "check" else "")
            badge_spans.append(
                f'<span style="background:{bg};border:1px solid {bstroke};color:{btxt};'
                f'border-radius:8px;padding:1px 5px;font-size:9.5px;margin-right:3px;">'
                f"{prefix}{escape(b.text)}</span>"
            )
        parts.append('<div style="margin-top:3px;">' + " ".join(badge_spans) + "</div>")
    if spec.body_lines:
        body_html = "<br/>".join(escape(line) for line in spec.body_lines)
        parts.append(
            '<div style="margin-top:4px;padding-top:4px;border-top:1px solid #cbd5e1;'
            'text-align:left;font-size:10.5px;color:#1e293b;">' + body_html + "</div>"
        )
    return "".join(parts)


def _node_style(node: AbsNode) -> str:
    spec = node.spec
    role = spec.style_role if spec else "unit"
    stroke, header_fill, body_fill, accent = NODE_PALETTE.get(role, NODE_PALETTE["unit"])
    if node.is_container:
        return (
            f"rounded=0;whiteSpace=wrap;html=1;verticalAlign=top;align=left;"
            f"spacingLeft=12;spacingTop=8;dashed=1;dashPattern=6 3;"
            f"fillColor={body_fill};strokeColor={stroke};strokeWidth=1.4;fontColor={accent};"
            f"fontFamily=Microsoft YaHei;"
        )

    rounded = "1;arcSize=12" if (spec and spec.shape == "round_rect") else "0"
    opacity = ";opacity=65" if (spec and spec.muted) else ""
    fill = header_fill if role in ("requirement", "verification") else body_fill
    return (
        f"rounded={rounded};whiteSpace=wrap;html=1;verticalAlign=top;align=center;"
        f"spacingLeft=10;spacingRight=10;spacingTop=6;spacingBottom=6;"
        f"fillColor={fill};strokeColor={stroke};strokeWidth=1.6;fontColor={accent};"
        f"fontFamily=Microsoft YaHei;{opacity}"
    )


def _port_style(pt: AbsPort) -> str:
    side = pt.side.upper()
    if side == "EAST":
        lbl = "labelPosition=right;align=left;verticalLabelPosition=bottom;verticalAlign=top;spacingLeft=3;spacingTop=2;"
        constraint = "east"
    elif side == "WEST":
        lbl = "labelPosition=left;align=right;verticalLabelPosition=bottom;verticalAlign=top;spacingRight=3;spacingTop=2;"
        constraint = "west"
    elif side == "NORTH":
        lbl = "labelPosition=center;align=center;verticalLabelPosition=top;verticalAlign=bottom;spacingBottom=2;"
        constraint = "north"
    else:
        lbl = "labelPosition=center;align=center;verticalLabelPosition=bottom;verticalAlign=top;spacingTop=2;"
        constraint = "south"
    stroke = PORT_CATEGORY_COLORS.get(pt.category, "#0f4c81")
    return (
        f"shape=rectangle;whiteSpace=wrap;html=1;connectable=1;resizable=0;"
        f"portConstraint={constraint};fillColor=#ffffff;strokeColor={stroke};strokeWidth=1.5;"
        f"fontSize=9;fontColor=#475569;fontFamily=Consolas;{lbl}"
    )


def _edge_anchor_params(edge: AbsEdge, view: PositionedView) -> str:
    if not edge.sections or len(edge.sections[0].points) < 2:
        return ""
    pts = edge.sections[0].points
    sx, sy = pts[0]
    tx, ty = pts[-1]

    def _box(ep_id: str) -> tuple[float, float, float, float] | None:
        if ep_id in view.ports:
            p = view.ports[ep_id]
            return (p.abs_x, p.abs_y, p.width, p.height)
        if ep_id in view.nodes:
            n = view.nodes[ep_id]
            return (n.abs_x, n.abs_y, n.width, n.height)
        return None

    parts: list[str] = []
    sbox = _box(edge.source)
    if sbox and sbox[2] > 0 and sbox[3] > 0:
        ex = _clamp01((sx - sbox[0]) / sbox[2])
        ey = _clamp01((sy - sbox[1]) / sbox[3])
        parts.append(f"exitX={_num(ex)};exitY={_num(ey)};exitDx=0;exitDy=0;")
    tbox = _box(edge.target)
    if tbox and tbox[2] > 0 and tbox[3] > 0:
        nx = _clamp01((tx - tbox[0]) / tbox[2])
        ny = _clamp01((ty - tbox[1]) / tbox[3])
        parts.append(f"entryX={_num(nx)};entryY={_num(ny)};entryDx=0;entryDy=0;")
    return "".join(parts)


def _edge_style(edge: AbsEdge, view: PositionedView) -> str:
    spec = edge.spec
    kind = spec.kind if spec else "mech_load"
    stroke, sw, dash = EDGE_PALETTE.get(kind, EDGE_PALETTE["mech_load"])
    dashed_str = "dashed=1;dashPattern=6 4;" if (dash or (spec and spec.dashed)) else ""

    if kind == "composition":
        arrows = "startArrow=diamondThin;startFill=1;endArrow=none;endFill=0;"
    elif kind == "defined_by":
        arrows = "startArrow=block;startFill=0;endArrow=none;endFill=0;"
    elif kind in ("verify", "uses", "control_signal", "data_link", "flow_isolated"):
        arrows = "startArrow=none;startFill=0;endArrow=open;endFill=0;"
    elif kind == "satisfy":
        arrows = "startArrow=open;startFill=0;endArrow=none;endFill=0;"
    else:
        arrows = "startArrow=none;startFill=0;endArrow=classic;endFill=1;"

    anchors = _edge_anchor_params(edge, view)
    return (
        f"edgeStyle=orthogonalEdgeStyle;rounded=0;orthogonalLoop=1;jettySize=auto;html=1;"
        f"strokeColor={stroke};strokeWidth={sw};{dashed_str}{arrows}{anchors}"
        f"fontSize=10;fontColor=#1e293b;labelBackgroundColor=#ffffff;fontFamily=Microsoft YaHei;"
    )


def _build_diagram_element(view: PositionedView, tab_id: str, tab_name: str) -> ET.Element:
    diag = ET.Element("diagram", {"id": tab_id, "name": tab_name})
    page_w = int(math.ceil(max(1169.0, view.width + 2.0 * PAGE_OFFSET_X + 60.0)))
    page_h = int(math.ceil(max(827.0, view.height + 2.0 * PAGE_OFFSET_Y + 60.0)))

    model = ET.SubElement(
        diag,
        "mxGraphModel",
        {
            "dx": str(page_w),
            "dy": str(page_h),
            "grid": "1",
            "gridSize": "10",
            "guides": "1",
            "tooltips": "1",
            "connect": "1",
            "arrows": "1",
            "fold": "1",
            "page": "1",
            "pageScale": "1",
            "pageWidth": str(page_w),
            "pageHeight": str(page_h),
            "math": "0",
            "shadow": "0",
        },
    )
    root = ET.SubElement(model, "root")
    ET.SubElement(root, "mxCell", {"id": "0"})
    ET.SubElement(root, "mxCell", {"id": "1", "parent": "0"})

    banner_cell = ET.SubElement(
        root,
        "mxCell",
        {
            "id": _cell_id(tab_id, "frame_banner"),
            "value": view.frame_label,
            "style": (
                "rounded=0;whiteSpace=wrap;html=1;align=left;spacingLeft=10;fontStyle=1;"
                "fontSize=11;fillColor=#e2e8f0;strokeColor=#94a3b8;fontColor=#1e293b;"
                "fontFamily=Microsoft YaHei;"
            ),
            "vertex": "1",
            "parent": "1",
        },
    )
    typography = load_typography()
    banner_w = max(260.0, estimate_text_width(view.frame_label, 11.0, bold=True, typography=typography) + 32.0)
    ET.SubElement(
        banner_cell,
        "mxGeometry",
        {
            "x": _num(PAGE_OFFSET_X),
            "y": "12",
            "width": _num(banner_w),
            "height": "26",
            "as": "geometry",
        },
    )

    node_cell_ids: dict[str, str] = {}
    port_cell_ids: dict[str, str] = {}

    def _emit_ports(node: AbsNode, owner_cid: str) -> None:
        for pt in node.ports:
            pcid = _cell_id(tab_id, pt.id)
            port_cell_ids[pt.id] = pcid
            pcell = ET.SubElement(
                root,
                "mxCell",
                {
                    "id": pcid,
                    "value": pt.name,
                    "style": _port_style(pt),
                    "vertex": "1",
                    "connectable": "1",
                    "parent": owner_cid,
                },
            )
            ET.SubElement(
                pcell,
                "mxGeometry",
                {
                    "x": _num(pt.rel_x),
                    "y": _num(pt.rel_y),
                    "width": _num(pt.width),
                    "height": _num(pt.height),
                    "as": "geometry",
                },
            )

    for nid in view.node_order:
        n = view.nodes[nid]
        if not n.is_container:
            continue
        cid = _cell_id(tab_id, n.id)
        node_cell_ids[n.id] = cid
        cell = ET.SubElement(
            root,
            "mxCell",
            {
                "id": cid,
                "value": _node_html_label(n),
                "style": _node_style(n),
                "vertex": "1",
                "parent": "1",
            },
        )
        ET.SubElement(
            cell,
            "mxGeometry",
            {
                "x": _num(n.abs_x + PAGE_OFFSET_X),
                "y": _num(n.abs_y + PAGE_OFFSET_Y),
                "width": _num(n.width),
                "height": _num(n.height),
                "as": "geometry",
            },
        )
        _emit_ports(n, cid)

    for nid in view.node_order:
        n = view.nodes[nid]
        if n.is_container:
            continue
        cid = _cell_id(tab_id, n.id)
        node_cell_ids[n.id] = cid
        cell = ET.SubElement(
            root,
            "mxCell",
            {
                "id": cid,
                "value": _node_html_label(n),
                "style": _node_style(n),
                "vertex": "1",
                "parent": "1",
            },
        )
        ET.SubElement(
            cell,
            "mxGeometry",
            {
                "x": _num(n.abs_x + PAGE_OFFSET_X),
                "y": _num(n.abs_y + PAGE_OFFSET_Y),
                "width": _num(n.width),
                "height": _num(n.height),
                "as": "geometry",
            },
        )
        _emit_ports(n, cid)

    for edge in view.edges:
        src_cid = port_cell_ids.get(edge.source) or node_cell_ids.get(edge.source)
        tgt_cid = port_cell_ids.get(edge.target) or node_cell_ids.get(edge.target)
        if not src_cid or not tgt_cid:
            continue
        ecid = _cell_id(tab_id, edge.id)
        label_txt = edge.spec.label if edge.spec else ""
        ecell = ET.SubElement(
            root,
            "mxCell",
            {
                "id": ecid,
                "value": label_txt,
                "style": _edge_style(edge, view),
                "edge": "1",
                "parent": "1",
                "source": src_cid,
                "target": tgt_cid,
            },
        )
        egeom = ET.SubElement(ecell, "mxGeometry", {"relative": "1", "as": "geometry"})
        if edge.sections and len(edge.sections[0].points) >= 2:
            bends = edge.sections[0].points[1:-1]
            if bends:
                arr = ET.SubElement(egeom, "Array", {"as": "points"})
                for bx, by in bends:
                    ET.SubElement(
                        arr,
                        "mxPoint",
                        {"x": _num(bx + PAGE_OFFSET_X), "y": _num(by + PAGE_OFFSET_Y)},
                    )

    return diag


def export_drawio(
    positioned: dict[str, PositionedView],
    *,
    require_all_three: bool = False,
) -> str:
    """Export positioned diagram views into a single validated ``<mxfile>`` Draw.io XML string."""
    if not positioned:
        raise ValueError("Cannot export empty positioned views map to Draw.io.")

    mxfile = ET.Element(
        "mxfile",
        {
            "host": "v15-mbse-core",
            "modified": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "agent": "V15-MBSE-Exporter/1.0",
            "version": "1.0",
            "type": "device",
        },
    )

    emitted: set[str] = set()
    for view_key, tab_id, tab_name in CANONICAL_DRAWIO_TABS:
        if view_key in positioned:
            mxfile.append(_build_diagram_element(positioned[view_key], tab_id, tab_name))
            emitted.add(view_key)
        elif require_all_three:
            raise KeyError(f"Missing required view {view_key!r} for Draw.io 3-tab export.")

    for view_key, pv in positioned.items():
        if view_key in emitted:
            continue
        safe_id = "".join(ch.lower() if ch.isalnum() else "-" for ch in view_key)
        mxfile.append(_build_diagram_element(pv, safe_id, pv.title or view_key))

    ET.indent(mxfile, space="  ")
    xml_body = ET.tostring(mxfile, encoding="unicode", xml_declaration=True)
    ET.fromstring(xml_body)
    return xml_body


__all__ = ["CANONICAL_DRAWIO_TABS", "export_drawio"]
