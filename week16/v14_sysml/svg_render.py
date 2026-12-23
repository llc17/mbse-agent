"""Standard SysML v2 SVG renderer for positioned V14 views.

Conventions:
- Sharp corners (``rx="0"``) for definitions (``part def``, ``connection def``, ``verification def``)
  and requirements; rounded corners (``rx="10"``) for part usages (``part``).
- Border-attached ``10x10`` square ports with external non-overlapping port labels.
- Orthogonal routed polylines with semantic SysML v2 markers (composition diamond, hollow typing
  triangle, open verify/satisfy arrowheads, typed joint arrows).
- Every clickable element injects ``data-sysml-id``, ``data-view``, ``data-start-line``,
  and ``data-end-line`` for bidirectional HTML preview highlighting.
"""

from __future__ import annotations

from html import escape
from typing import Any

from .layout_engine import AbsEdge, AbsNode, AbsPort, PositionedView
from .views import DEFAULT_TYPOGRAPHY, BadgeSpec, load_typography, pack_badge_rows

# Color palette per semantic style_role: (stroke, header_fill, body_fill, accent_text)
NODE_PALETTE: dict[str, tuple[str, str, str, str]] = {
    "package": ("#94a3b8", "#e2e8f0", "#f8fafc", "#334155"),
    "library_part": ("#1e40af", "#dbeafe", "#ffffff", "#1e3a8a"),
    "library_conn": ("#4338ca", "#e0e7ff", "#ffffff", "#312e81"),
    "vehicle_def": ("#0f4c81", "#bae6fd", "#ffffff", "#0c4a6e"),
    "chassis": ("#0369a1", "#e0f2fe", "#ffffff", "#0c4a6e"),
    "wheel": ("#1d4ed8", "#eff6ff", "#ffffff", "#1e3a8a"),
    "mechanism": ("#6d28d9", "#f3e8ff", "#ffffff", "#4c1d95"),
    "payload": ("#475569", "#f1f5f9", "#ffffff", "#334155"),
    "environment": ("#0e7490", "#ecfeff", "#ffffff", "#155e75"),
    "solver": ("#334155", "#f1f5f9", "#ffffff", "#1e293b"),
    "requirement": ("#b45309", "#fef3c7", "#fffdf5", "#78350f"),
    "verification": ("#0f766e", "#ccfbf1", "#f6fffe", "#134e4a"),
}

# Badge styles: (bg, stroke, text)
BADGE_PALETTE: dict[str, tuple[str, str, str]] = {
    "equivalent": ("#fef3c7", "#d97706", "#92400e"),
    "locked": ("#ffe4e6", "#e11d48", "#9f1239"),
    "backend": ("#e0e7ff", "#4f46e5", "#3730a3"),
    "verified": ("#dcfce7", "#16a34a", "#166534"),
    "judge_pass": ("#dcfce7", "#16a34a", "#166534"),
    "judge_fail": ("#fee2e2", "#dc2626", "#991b1b"),
    "judge_not_run": ("#f1f5f9", "#94a3b8", "#475569"),
    "unverified": ("#f1f5f9", "#64748b", "#475569"),
    "unit_scale": ("#e0f2fe", "#0284c7", "#075985"),
    "info": ("#f1f5f9", "#94a3b8", "#475569"),
}

# Edge styles: (stroke, width, dasharray)
EDGE_PALETTE: dict[str, tuple[str, str, str]] = {
    "composition": ("#1e3a8a", "1.7", ""),
    "defined_by": ("#64748b", "1.3", "5,4"),
    "uses": ("#0e7490", "1.4", "5,4"),
    "revolute": ("#1d4ed8", "2.0", ""),
    "prismatic": ("#0f766e", "2.0", ""),
    "fixed": ("#475569", "2.2", ""),
    "verify": ("#0f766e", "1.6", "6,4"),
    "satisfy": ("#b45309", "1.6", "6,4"),
}

FONT_FAMILY = '"Microsoft YaHei", "PingFang SC", "Noto Sans SC", "Segoe UI", Arial, sans-serif'
MONO_FONT = 'Consolas, "Cascadia Mono", "Courier New", monospace'


def _f(v: float) -> str:
    return f"{v:.2f}".rstrip("0").rstrip(".") if "." in f"{v:.2f}" else f"{v:.2f}"


def _render_defs(prefix: str) -> str:
    return f"""  <defs>
    <marker id="{prefix}-comp-diamond" viewBox="0 0 12 12" refX="1" refY="6" markerWidth="10" markerHeight="10" orient="auto">
      <path d="M1,6 L6,2.5 L11,6 L6,9.5 Z" fill="#1e3a8a" stroke="#1e3a8a" stroke-width="1"/>
    </marker>
    <marker id="{prefix}-type-tri-start" viewBox="0 0 12 12" refX="2" refY="6" markerWidth="10" markerHeight="10" orient="auto">
      <path d="M11,1.5 L2,6 L11,10.5 Z" fill="#ffffff" stroke="#64748b" stroke-width="1.4"/>
    </marker>
    <marker id="{prefix}-open-verify" viewBox="0 0 12 12" refX="10" refY="6" markerWidth="9" markerHeight="9" orient="auto">
      <path d="M2,2 L10,6 L2,10" fill="none" stroke="#0f766e" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/>
    </marker>
    <marker id="{prefix}-open-satisfy-start" viewBox="0 0 12 12" refX="2" refY="6" markerWidth="9" markerHeight="9" orient="auto">
      <path d="M10,2 L2,6 L10,10" fill="none" stroke="#b45309" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/>
    </marker>
    <marker id="{prefix}-open-uses" viewBox="0 0 12 12" refX="10" refY="6" markerWidth="9" markerHeight="9" orient="auto">
      <path d="M2,2 L10,6 L2,10" fill="none" stroke="#0e7490" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>
    </marker>
    <marker id="{prefix}-joint-revolute" viewBox="0 0 12 12" refX="10" refY="6" markerWidth="8" markerHeight="8" orient="auto">
      <path d="M1,2 L10,6 L1,10 Z" fill="#1d4ed8"/>
    </marker>
    <marker id="{prefix}-joint-prismatic" viewBox="0 0 12 12" refX="10" refY="6" markerWidth="8" markerHeight="8" orient="auto">
      <path d="M1,2 L10,6 L1,10 Z" fill="#0f766e"/>
    </marker>
    <marker id="{prefix}-joint-fixed" viewBox="0 0 12 12" refX="10" refY="6" markerWidth="8" markerHeight="8" orient="auto">
      <path d="M2,2 L10,6 L2,10 Z" fill="#475569"/>
    </marker>
  </defs>"""


def _render_badge_icon(icon: str, x: float, y: float, color: str) -> str:
    if icon == "lock":
        # Crisp tiny padlock glyph (10x11)
        return (
            f'<g transform="translate({_f(x)},{_f(y)})">'
            f'<path d="M2.5,4.8 V3.3 A2.5,2.5 0 0,1 7.5,3.3 V4.8" fill="none" stroke="{color}" stroke-width="1.2"/>'
            f'<rect x="1.5" y="4.8" width="7" height="5.2" rx="1.2" fill="{color}"/>'
            f"</g>"
        )
    if icon == "equiv":
        # Crisp equivalence symbol (two linked dots)
        return (
            f'<g transform="translate({_f(x)},{_f(y)})">'
            f'<circle cx="3.2" cy="5.5" r="2.2" fill="none" stroke="{color}" stroke-width="1.2"/>'
            f'<circle cx="7.0" cy="5.5" r="2.2" fill="none" stroke="{color}" stroke-width="1.2"/>'
            f"</g>"
        )
    if icon == "check":
        return (
            f'<g transform="translate({_f(x)},{_f(y)})">'
            f'<path d="M1.5,5.8 L4.2,8.5 L8.8,2.6" fill="none" stroke="{color}" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/>'
            f"</g>"
        )
    return ""


def _render_container(node: AbsNode, view_name: str, t: dict[str, float]) -> str:
    spec = node.spec
    stroke, header_fill, body_fill, accent = NODE_PALETTE.get(spec.style_role if spec else "package", NODE_PALETTE["package"])
    s_line = spec.start_line if spec else 1
    e_line = spec.end_line if spec else 1
    header_h = t["container_header_height"]
    header_text = f"{spec.stereotype} {spec.title}".strip() if spec else node.id
    if spec and spec.subtitle:
        header_text = f"{header_text} · {spec.subtitle}"

    parts = [
        f'    <g class="v14-clickable v14-container" data-node-id="{escape(node.id)}" data-sysml-id="{escape(node.sysml_id)}" '
        f'data-view="{escape(view_name)}" data-start-line="{s_line}" data-end-line="{e_line}">',
        f"      <title>{escape(header_text)} (L{s_line}-L{e_line})</title>",
        f'      <rect class="v14-box" x="{_f(node.abs_x)}" y="{_f(node.abs_y)}" width="{_f(node.width)}" '
        f'height="{_f(node.height)}" rx="4" fill="{body_fill}" stroke="{stroke}" stroke-width="1.4" stroke-dasharray="6,3"/>',
        f'      <rect x="{_f(node.abs_x)}" y="{_f(node.abs_y)}" width="{_f(node.width)}" height="{_f(header_h)}" '
        f'rx="4" fill="{header_fill}" stroke="{stroke}" stroke-width="1.2"/>',
        f'      <text x="{_f(node.abs_x + t["pad_x"])}" y="{_f(node.abs_y + 22.0)}" '
        f'font-family=\'{FONT_FAMILY}\' font-size="{_f(t["font_size_title"])}" font-weight="700" fill="{accent}">'
        f"{escape(header_text)}</text>",
        "    </g>",
    ]
    return "\n".join(parts)


def _render_leaf_node(node: AbsNode, view_name: str, t: dict[str, float]) -> str:
    spec = node.spec
    role = spec.style_role if spec else "chassis"
    stroke, header_fill, body_fill, accent = NODE_PALETTE.get(role, NODE_PALETTE["chassis"])
    muted_opacity = ' opacity="0.62"' if (spec and spec.muted) else ""
    rx = "10" if (spec and spec.shape == "round_rect") else "0"
    s_line = spec.start_line if spec else 1
    e_line = spec.end_line if spec else 1

    pad_x = t["pad_x"]
    pad_y = t["pad_y"]
    x = node.abs_x
    y = node.abs_y
    w = node.width
    h = node.height

    # Compute header band height (stereotype + title + subtitle)
    cur_y = y + pad_y
    header_bottom = cur_y
    if spec:
        if spec.stereotype:
            header_bottom += t["line_height_stereotype"]
        if spec.title:
            header_bottom += t["line_height_title"]
        if spec.subtitle:
            header_bottom += t["line_height_subtitle"]
    header_band_h = min(h, (header_bottom - y) + 4.0)

    tooltip = f"{spec.title} ({spec.subtitle})" if spec and spec.subtitle else (spec.title if spec else node.id)
    lines: list[str] = [
        f'    <g class="v14-clickable v14-node"{muted_opacity} data-node-id="{escape(node.id)}" data-sysml-id="{escape(node.sysml_id)}" '
        f'data-view="{escape(view_name)}" data-start-line="{s_line}" data-end-line="{e_line}">',
        f"      <title>{escape(tooltip)} [L{s_line}-L{e_line}]</title>",
        # Main card body
        f'      <rect class="v14-box" x="{_f(x)}" y="{_f(y)}" width="{_f(w)}" height="{_f(h)}" rx="{rx}" '
        f'fill="{body_fill}" stroke="{stroke}" stroke-width="1.6"/>',
    ]

    # Header band clipped cleanly for rounded vs sharp cards
    if rx == "0":
        lines.append(
            f'      <rect x="{_f(x + 0.8)}" y="{_f(y + 0.8)}" width="{_f(w - 1.6)}" '
            f'height="{_f(max(0.0, header_band_h - 0.8))}" fill="{header_fill}"/>'
        )
    else:
        r_val = float(rx)
        hx1 = x + 0.8
        hy1 = y + 0.8
        hx2 = x + w - 0.8
        hy2 = y + header_band_h
        r_eff = min(r_val, max(0.0, header_band_h - 1.0))
        d_path = (
            f"M{_f(hx1 + r_eff)},{_f(hy1)} H{_f(hx2 - r_eff)} "
            f"A{_f(r_eff)},{_f(r_eff)} 0 0,1 {_f(hx2)},{_f(hy1 + r_eff)} "
            f"V{_f(hy2)} H{_f(hx1)} V{_f(hy1 + r_eff)} "
            f"A{_f(r_eff)},{_f(r_eff)} 0 0,1 {_f(hx1 + r_eff)},{_f(hy1)} Z"
        )
        lines.append(f'      <path d="{d_path}" fill="{header_fill}"/>')

    # Re-stroke border lightly on top of header fill & draw header divider if body/badges exist
    has_lower = bool(spec and (spec.badges or spec.body_lines))
    if has_lower and header_band_h < h - 4.0:
        lines.append(
            f'      <line x1="{_f(x)}" y1="{_f(y + header_band_h)}" x2="{_f(x + w)}" y2="{_f(y + header_band_h)}" '
            f'stroke="{stroke}" stroke-width="0.9" stroke-opacity="0.45"/>'
        )
    lines.append(
        f'      <rect class="v14-box-outline" x="{_f(x)}" y="{_f(y)}" width="{_f(w)}" height="{_f(h)}" rx="{rx}" '
        f'fill="none" stroke="{stroke}" stroke-width="1.6"/>'
    )

    # Render text lines inside header
    if spec:
        cx = x + w / 2.0
        if spec.stereotype:
            cur_y += t["font_size_stereotype"]
            lines.append(
                f'      <text x="{_f(cx)}" y="{_f(cur_y)}" text-anchor="middle" '
                f'font-family=\'{FONT_FAMILY}\' font-size="{_f(t["font_size_stereotype"])}" fill="#475569">'
                f"{escape(spec.stereotype)}</text>"
            )
            cur_y += t["line_height_stereotype"] - t["font_size_stereotype"]
        if spec.title:
            cur_y += t["font_size_title"]
            lines.append(
                f'      <text x="{_f(cx)}" y="{_f(cur_y)}" text-anchor="middle" '
                f'font-family=\'{FONT_FAMILY}\' font-size="{_f(t["font_size_title"])}" font-weight="700" fill="{accent}">'
                f"{escape(spec.title)}</text>"
            )
            cur_y += t["line_height_title"] - t["font_size_title"]
        if spec.subtitle:
            cur_y += t["font_size_subtitle"]
            lines.append(
                f'      <text x="{_f(cx)}" y="{_f(cur_y)}" text-anchor="middle" '
                f'font-family=\'{FONT_FAMILY}\' font-size="{_f(t["font_size_subtitle"])}" fill="#334155">'
                f"{escape(spec.subtitle)}</text>"
            )
            cur_y += t["line_height_subtitle"] - t["font_size_subtitle"]

        # Badges
        if spec.badges:
            cur_y = max(cur_y + 4.0, y + header_band_h + 4.0)
            avail_w = max(80.0, w - 2.0 * pad_x)
            rows = pack_badge_rows(spec.badges, avail_w, t)
            for row in rows:
                bx = x + pad_x
                for b, bw in row:
                    bg, bstroke, btxt = BADGE_PALETTE.get(b.kind, BADGE_PALETTE["info"])
                    bh = t["badge_height"]
                    lines.append(
                        f'      <rect x="{_f(bx)}" y="{_f(cur_y)}" width="{_f(bw)}" height="{_f(bh)}" rx="9" '
                        f'fill="{bg}" stroke="{bstroke}" stroke-width="0.9"/>'
                    )
                    text_x = bx + t["badge_pad_x"] / 2.0
                    if b.icon:
                        lines.append(_render_badge_icon(b.icon, bx + 5.0, cur_y + 3.5, btxt))
                        text_x = bx + 17.5
                    lines.append(
                        f'      <text x="{_f(text_x)}" y="{_f(cur_y + 12.6)}" '
                        f'font-family=\'{FONT_FAMILY}\' font-size="{_f(t["font_size_badge"])}" font-weight="600" fill="{btxt}">'
                        f"{escape(b.text)}</text>"
                    )
                    bx += bw + t["badge_gap"]
                cur_y += t["badge_height"] + 4.0

        # Body parameter lines
        if spec.body_lines:
            cur_y = max(cur_y + 4.0, y + header_band_h + 6.0)
            for bl in spec.body_lines:
                cur_y += t["font_size_body"]
                lines.append(
                    f'      <text x="{_f(x + pad_x)}" y="{_f(cur_y)}" '
                    f'font-family=\'{FONT_FAMILY}\' font-size="{_f(t["font_size_body"])}" fill="#1e293b">'
                    f"{escape(bl)}</text>"
                )
                cur_y += t["line_height_body"] - t["font_size_body"]

    lines.append("    </g>")
    return "\n".join(lines)


def _render_port(pt: AbsPort, view_name: str, t: dict[str, float]) -> str:
    if pt.label_abs_x is not None and pt.label_abs_y is not None:
        lx = pt.label_abs_x
        ly = pt.label_abs_y + t["font_size_port"]
        anchor = "start"
    elif pt.side == "EAST":
        lx = pt.abs_x + pt.width + 4.0
        ly = pt.abs_y + pt.height + 10.5
        anchor = "start"
    elif pt.side == "WEST":
        lx = pt.abs_x - 4.0
        ly = pt.abs_y + pt.height + 10.5
        anchor = "end"
    elif pt.side == "NORTH":
        lx = pt.abs_x + pt.width / 2.0
        ly = pt.abs_y - 4.0
        anchor = "middle"
    else:
        lx = pt.abs_x + pt.width / 2.0
        ly = pt.abs_y + pt.height + 11.0
        anchor = "middle"

    return "\n".join([
        f'    <g class="v14-clickable v14-port" data-sysml-id="{escape(pt.sysml_id)}" '
        f'data-view="{escape(view_name)}" data-start-line="{pt.start_line}" data-end-line="{pt.end_line}">',
        f"      <title>port {escape(pt.owner_id)}.{escape(pt.name)} : {escape(pt.port_type)}</title>",
        f'      <rect class="v14-port-box" x="{_f(pt.abs_x)}" y="{_f(pt.abs_y)}" width="{_f(pt.width)}" '
        f'height="{_f(pt.height)}" fill="#ffffff" stroke="#0f4c81" stroke-width="1.6"/>',
        f'      <text x="{_f(lx)}" y="{_f(ly)}" text-anchor="{anchor}" '
        f'font-family=\'{MONO_FONT}\' font-size="{_f(t["font_size_port"])}" fill="#475569">'
        f"{escape(pt.name)}</text>",
        "    </g>",
    ])


def _render_edge(edge: AbsEdge, view_name: str, prefix: str, t: dict[str, float]) -> str:
    spec = edge.spec
    kind = spec.kind if spec else "revolute"
    stroke, sw, dash = EDGE_PALETTE.get(kind, EDGE_PALETTE["revolute"])
    s_line = spec.start_line if spec else 1
    e_line = spec.end_line if spec else 1

    dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
    marker_attrs = ""
    if kind == "composition":
        marker_attrs = f' marker-start="url(#{prefix}-comp-diamond)"'
    elif kind == "defined_by":
        marker_attrs = f' marker-start="url(#{prefix}-type-tri-start)"'
    elif kind == "verify":
        marker_attrs = f' marker-end="url(#{prefix}-open-verify)"'
    elif kind == "satisfy":
        marker_attrs = f' marker-start="url(#{prefix}-open-satisfy-start)"'
    elif kind == "uses":
        marker_attrs = f' marker-end="url(#{prefix}-open-uses)"'
    elif kind == "revolute":
        marker_attrs = f' marker-end="url(#{prefix}-joint-revolute)"'
    elif kind == "prismatic":
        marker_attrs = f' marker-end="url(#{prefix}-joint-prismatic)"'
    elif kind == "fixed":
        marker_attrs = f' marker-end="url(#{prefix}-joint-fixed)"'

    title_txt = spec.label if (spec and spec.label) else f"{edge.id} ({edge.source} -> {edge.target})"
    parts = [
        f'    <g class="v14-clickable v14-edge" data-sysml-id="{escape(edge.sysml_id)}" '
        f'data-view="{escape(view_name)}" data-start-line="{s_line}" data-end-line="{e_line}">',
        f"      <title>{escape(title_txt)} [L{s_line}-L{e_line}]</title>",
    ]
    for sec in edge.sections:
        pts_str = " ".join(f"{_f(px)},{_f(py)}" for px, py in sec.points)
        # Wide invisible hit area for comfortable clicking
        parts.append(f'      <polyline points="{pts_str}" fill="none" stroke="transparent" stroke-width="10"/>')
        parts.append(
            f'      <polyline class="v14-edge-line" points="{pts_str}" fill="none" '
            f'stroke="{stroke}" stroke-width="{sw}"{dash_attr}{marker_attrs} stroke-linejoin="miter"/>'
        )

    for lbl in edge.labels:
        lw = max(24.0, lbl.width)
        lh = max(16.0, lbl.height)
        parts.append(
            f'      <rect x="{_f(lbl.abs_x)}" y="{_f(lbl.abs_y)}" width="{_f(lw)}" height="{_f(lh)}" rx="4" '
            f'fill="#ffffff" fill-opacity="0.93" stroke="#cbd5e1" stroke-width="0.8"/>'
        )
        parts.append(
            f'      <text x="{_f(lbl.abs_x + lw / 2.0)}" y="{_f(lbl.abs_y + lh - 4.5)}" text-anchor="middle" '
            f'font-family=\'{FONT_FAMILY}\' font-size="{_f(t["font_size_edge"])}" fill="#1e293b">'
            f"{escape(lbl.text)}</text>"
        )

    parts.append("    </g>")
    return "\n".join(parts)


def render_view_svg(
    view: PositionedView,
    *,
    inline_html: bool = False,
    typography: dict[str, float] | None = None,
) -> str:
    """Render a ``PositionedView`` to standards-compliant SysML v2 SVG."""
    t = typography or load_typography()
    prefix = f"v14-{view.view_name.lower()}"

    margin_x = 20.0
    frame_top = 42.0
    legend_h = 30.0
    margin_bottom = 16.0

    # Ensure extra right/left room for external port labels in InterconnectionView
    port_pad_x = 46.0 if view.ports else 0.0
    offset_x = margin_x + port_pad_x / 2.0
    offset_y = frame_top + 8.0

    total_w = max(560.0, view.width + 2.0 * margin_x + port_pad_x)
    total_h = max(260.0, offset_y + view.height + legend_h + margin_bottom)

    frame_x = 8.0
    frame_y = 8.0
    frame_w = total_w - 16.0
    frame_h = total_h - 16.0
    tab_w = min(frame_w - 20.0, max(210.0, len(view.frame_label) * 7.8 + 28.0))
    tab_h = 26.0

    svg_open = (
        f'<svg class="v14-svg" data-view="{escape(view.view_name)}" '
        f'viewBox="0 0 {_f(total_w)} {_f(total_h)}" width="{_f(total_w)}" height="{_f(total_h)}"'
    )
    if not inline_html:
        svg_open = '<?xml version="1.0" encoding="UTF-8"?>\n' + svg_open + ' xmlns="http://www.w3.org/2000/svg"'
    svg_open += ">"

    lines: list[str] = [
        svg_open,
        _render_defs(prefix),
        f'  <rect x="0" y="0" width="{_f(total_w)}" height="{_f(total_h)}" fill="#f8fafc"/>',
        # SysML v2 diagram frame + corner pentagon header
        f'  <rect x="{_f(frame_x)}" y="{_f(frame_y)}" width="{_f(frame_w)}" height="{_f(frame_h)}" '
        f'rx="3" fill="#ffffff" stroke="#cbd5e1" stroke-width="1.2"/>',
        f'  <path d="M{_f(frame_x)},{_f(frame_y)} H{_f(frame_x + tab_w)} L{_f(frame_x + tab_w - 10.0)},{_f(frame_y + tab_h)} '
        f'H{_f(frame_x)} Z" fill="#e2e8f0" stroke="#94a3b8" stroke-width="1.1"/>',
        f'  <text x="{_f(frame_x + 10.0)}" y="{_f(frame_y + 17.5)}" '
        f'font-family=\'{FONT_FAMILY}\' font-size="11.5" font-weight="700" fill="#1e293b">'
        f"{escape(view.frame_label)}</text>",
        f'  <text x="{_f(frame_x + frame_w - 12.0)}" y="{_f(frame_y + 17.5)}" text-anchor="end" '
        f'font-family=\'{FONT_FAMILY}\' font-size="10" fill="#64748b">'
        f"ELK {escape(view.elkjs_version)} · seed={escape(view.random_seed)} · {escape(view.direction)}</text>",
        # Main diagram coordinate layer (1-to-1 with ELK global absolute coords)
        f'  <g class="v14-diagram-layer" transform="translate({_f(offset_x)},{_f(offset_y)})">',
    ]

    # Layer 1: Containers
    for nid in view.node_order:
        n = view.nodes[nid]
        if n.is_container:
            lines.append(_render_container(n, view.view_name, t))

    # Layer 2: Leaf nodes
    for nid in view.node_order:
        n = view.nodes[nid]
        if not n.is_container:
            lines.append(_render_leaf_node(n, view.view_name, t))

    # Layer 3: Edges (guaranteed non-crossing by Hard Check #4)
    for edge in view.edges:
        lines.append(_render_edge(edge, view.view_name, prefix, t))

    # Layer 4: Ports on top of node border + edge anchor points
    for nid in view.node_order:
        n = view.nodes[nid]
        for pt in n.ports:
            lines.append(_render_port(pt, view.view_name, t))

    lines.append("  </g>")

    # Compact footer legend inside bottom of frame
    legend_y = frame_y + frame_h - 10.0
    legend_text = (
        "图例：直角框 = 定义 (def)  |  圆角框 = 用法 (part)  |  □ = 贴边端口 (MountPort)  |  "
        "橙徽章 = 等效组 (@Equivalent)  |  红锁徽章 = 用户锁定 (@Locked)"
    )
    lines.append(
        f'  <text x="{_f(frame_x + 12.0)}" y="{_f(legend_y)}" '
        f'font-family=\'{FONT_FAMILY}\' font-size="9.5" fill="#64748b">{escape(legend_text)}</text>'
    )
    lines.append("</svg>")
    return "\n".join(lines)
