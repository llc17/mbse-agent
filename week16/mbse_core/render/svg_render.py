"""Domain-independent SysML v2 SVG renderer for positioned V15 views.

Strictly locks the ``studio_assets/studio.js`` DOM contract:
- ``v14-clickable``, ``v14-node``, ``v14-container``, ``v14-port``, ``v14-edge``, ``v14-svg``
- ``data-sysml-id``, ``data-node-id``, ``data-view``, ``data-start-line``, ``data-end-line``
Features:
- Dynamic ``viewBox`` calculation from real bounding boxes of all nodes, ports, port labels,
  edge polylines, and edge labels so long WEST/NORTH/EAST/SOUTH port labels never clip;
- ``verify_svg_bounds()`` for automated zero-clipping verification;
- Accurate CJK/ASCII ``frame_label`` tab sizing via ``estimate_text_width``;
- Sanitized ``<marker>`` IDs with optional ``id_salt`` and full RequirementView legend.
Zero dependency on ``v14_*``.
"""

from __future__ import annotations

from html import escape
import re
from typing import Any

from .layout_engine import AbsEdge, AbsNode, AbsPort, PositionedView
from .view_types import (
    ATTR_END_LINE,
    ATTR_NODE_ID,
    ATTR_START_LINE,
    ATTR_SYSML_ID,
    ATTR_VIEW,
    CLICKABLE_CLASS,
    CONTAINER_CLASS,
    EDGE_CLASS,
    NODE_CLASS,
    PORT_CLASS,
    SVG_CLASS,
    estimate_text_width,
    load_typography,
    pack_badge_rows,
)

# Color palette per semantic style_role: (stroke, header_fill, body_fill, accent_text)
NODE_PALETTE: dict[str, tuple[str, str, str, str]] = {
    "package": ("#94a3b8", "#e2e8f0", "#f8fafc", "#334155"),
    "mission_pkg": ("#0e7490", "#cffafe", "#f8fafc", "#155e75"),
    "library_part": ("#1e40af", "#dbeafe", "#ffffff", "#1e3a8a"),
    "library_conn": ("#4338ca", "#e0e7ff", "#ffffff", "#312e81"),
    "library_item": ("#0f766e", "#ccfbf1", "#ffffff", "#115e59"),
    "library_port": ("#7c3aed", "#ede9fe", "#ffffff", "#5b21b6"),
    "library_interface": ("#4338ca", "#e0e7ff", "#ffffff", "#312e81"),
    "vehicle_def": ("#0f4c81", "#bae6fd", "#ffffff", "#0c4a6e"),
    "system_def": ("#0f4c81", "#bae6fd", "#ffffff", "#0c4a6e"),
    # Generic multi-domain unit roles
    "unit": ("#0369a1", "#e0f2fe", "#ffffff", "#0c4a6e"),
    "airframe_unit": ("#475569", "#e2e8f0", "#ffffff", "#1e293b"),
    "power_unit": ("#b91c1c", "#fee2e2", "#ffffff", "#7f1d1d"),
    "avionics_unit": ("#1d4ed8", "#dbeafe", "#ffffff", "#1e3a8a"),
    "propulsion_unit": ("#0f766e", "#ccfbf1", "#ffffff", "#134e4a"),
    # Backward-compatible vehicle roles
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
    # Multi-domain physical / electrical / signal / flow styles
    "power_bus": ("#dc2626", "2.2", ""),
    "logic_power": ("#ea580c", "1.9", ""),
    "control_signal": ("#2563eb", "1.7", "6,4"),
    "data_link": ("#7c3aed", "1.7", "5,3"),
    "mech_load": ("#475569", "2.1", ""),
    "generic": ("#64748b", "1.8", ""),
    "flow_isolated": ("#0284c7", "1.6", "4,3"),
    # Mechanical joint & requirement styles
    "revolute": ("#1d4ed8", "2.0", ""),
    "prismatic": ("#0f766e", "2.0", ""),
    "fixed": ("#475569", "2.2", ""),
    "verify": ("#0f766e", "1.6", "6,4"),
    "satisfy": ("#b45309", "1.6", "6,4"),
}

PORT_CATEGORY_COLORS: dict[str, str] = {
    "power_bus": "#dc2626",
    "logic_power": "#ea580c",
    "control_signal": "#2563eb",
    "data_link": "#7c3aed",
    "mech_load": "#475569",
    "generic": "#64748b",
}

FONT_FAMILY = '"Microsoft YaHei", "PingFang SC", "Noto Sans SC", "Segoe UI", Arial, sans-serif'
MONO_FONT = 'Consolas, "Cascadia Mono", "Courier New", monospace'

_MARKER_SANITIZE_RE = re.compile(r"[^A-Za-z0-9_-]+")


def _f(v: float) -> str:
    return f"{v:.2f}".rstrip("0").rstrip(".") if "." in f"{v:.2f}" else f"{v:.2f}"


def _sanitize_id_token(raw: str, fallback: str = "view") -> str:
    cleaned = _MARKER_SANITIZE_RE.sub("-", str(raw or "").strip().lower()).strip("-")
    if not cleaned:
        return fallback
    if not cleaned[0].isalpha():
        return f"v-{cleaned}"
    return cleaned


def _port_label_placement(pt: AbsPort, t: dict[str, float]) -> tuple[float, float, str, tuple[float, float, float, float]]:
    """Return ``(text_x, baseline_y, text_anchor, (bx1, by1, bx2, by2))`` for a port label."""
    fs = float(t["font_size_port"])
    lw = estimate_text_width(pt.name, fs, typography=t) + 4.0
    lh = fs + 3.0

    if pt.label_abs_x is not None and pt.label_abs_y is not None:
        lx = pt.label_abs_x
        ly = pt.label_abs_y + fs
        anchor = "start"
        bbox = (lx, pt.label_abs_y, lx + lw, pt.label_abs_y + lh)
    elif pt.side == "EAST":
        lx = pt.abs_x + pt.width + 4.0
        ly = pt.abs_y + pt.height + 10.5
        anchor = "start"
        bbox = (lx, ly - fs, lx + lw, ly + 3.0)
    elif pt.side == "WEST":
        lx = pt.abs_x - 4.0
        ly = pt.abs_y + pt.height + 10.5
        anchor = "end"
        bbox = (lx - lw, ly - fs, lx, ly + 3.0)
    elif pt.side == "NORTH":
        lx = pt.abs_x + pt.width / 2.0
        ly = pt.abs_y - 4.0
        anchor = "middle"
        bbox = (lx - lw / 2.0, ly - fs, lx + lw / 2.0, ly + 3.0)
    else:
        lx = pt.abs_x + pt.width / 2.0
        ly = pt.abs_y + pt.height + 11.0
        anchor = "middle"
        bbox = (lx - lw / 2.0, ly - fs, lx + lw / 2.0, ly + 3.0)
    return lx, ly, anchor, bbox


def _build_legend_text(view: PositionedView) -> str:
    edge_kinds = {e.spec.kind for e in view.edges if e.spec}
    if view.view_name == "RequirementView" or (edge_kinds & {"verify", "satisfy"}):
        return (
            "图例：橙框 = 需求 («requirement») | 青框 = 验证用例 («verification») | "
            "青虚线 = «verify» | 橙虚线 = «satisfy» | 绿/红徽章 = Judge PASS/FAIL"
        )
    if edge_kinds & {"power_bus", "logic_power", "control_signal", "data_link", "mech_load", "flow_isolated"}:
        return (
            "图例：红实线 = 动力母线 | 橙实线 = 逻辑供电 | 蓝虚线 = 控制信号 | "
            "紫虚线 = 数据链路 | 灰实线 = 机械载荷 | 青虚线 = 孤立流 | □ = 贴边端口"
        )
    return (
        "图例：直角框 = 定义 (def) | 圆角框 = 用法 (part) | □ = 贴边端口 | "
        "橙徽章 = 等效组 (@Equivalent) | 红锁徽章 = 用户锁定 (@Locked)"
    )


def compute_svg_canvas_metrics(
    view: PositionedView,
    *,
    typography: dict[str, float] | None = None,
) -> dict[str, float]:
    """Compute dynamic SVG canvas geometry ensuring zero clipping of nodes, port labels, edge labels, and legend."""
    t = typography or load_typography()

    margin_x = 28.0
    frame_top = 46.0
    legend_h = 30.0
    margin_bottom = 20.0
    frame_x = 8.0
    frame_y = 8.0
    tab_h = 26.0

    min_x = 0.0
    min_y = 0.0
    max_x = float(view.width)
    max_y = float(view.height)

    def _expand(x1: float, y1: float, x2: float, y2: float) -> None:
        nonlocal min_x, min_y, max_x, max_y
        if x1 < min_x:
            min_x = x1
        if y1 < min_y:
            min_y = y1
        if x2 > max_x:
            max_x = x2
        if y2 > max_y:
            max_y = y2

    for n in view.nodes.values():
        _expand(n.abs_x, n.abs_y, n.abs_x + n.width, n.abs_y + n.height)
        for pt in n.ports:
            _expand(pt.abs_x, pt.abs_y, pt.abs_x + pt.width, pt.abs_y + pt.height)
            _, _, _, (bx1, by1, bx2, by2) = _port_label_placement(pt, t)
            _expand(bx1, by1, bx2, by2)

    for edge in view.edges:
        for sec in edge.sections:
            for px, py in sec.points:
                _expand(px - 4.0, py - 4.0, px + 4.0, py + 4.0)
        for lbl in edge.labels:
            lw = max(24.0, lbl.width)
            lh = max(16.0, lbl.height)
            _expand(lbl.abs_x, lbl.abs_y, lbl.abs_x + lw, lbl.abs_y + lh)

    offset_x = margin_x + max(0.0, -min_x)
    offset_y = frame_top + 10.0 + max(0.0, -min_y)

    tab_req_w = estimate_text_width(view.frame_label, 11.5, bold=True, typography=t) + 34.0
    meta_str = f"ELK {view.elkjs_version} · seed={view.random_seed} · {view.direction}"
    meta_req_w = estimate_text_width(meta_str, 10.0, typography=t) + 28.0
    min_header_w = tab_req_w + meta_req_w + 40.0

    legend_text = _build_legend_text(view)
    legend_text_w = estimate_text_width(legend_text, 9.5, typography=t)
    # Legend starts at frame_x + 12.0 with 12.0 right margin inside frame (frame_w = total_w - 16.0)
    min_legend_w = legend_text_w + 40.0

    total_w = max(600.0, min_header_w, min_legend_w, offset_x + max_x + margin_x)
    total_h = max(260.0, offset_y + max_y + legend_h + margin_bottom)

    frame_w = total_w - 16.0
    frame_h = total_h - 16.0
    tab_w = min(frame_w - 20.0, max(190.0, tab_req_w))

    return {
        "min_x": min_x,
        "min_y": min_y,
        "max_x": max_x,
        "max_y": max_y,
        "offset_x": offset_x,
        "offset_y": offset_y,
        "total_w": total_w,
        "total_h": total_h,
        "frame_x": frame_x,
        "frame_y": frame_y,
        "frame_w": frame_w,
        "frame_h": frame_h,
        "tab_w": tab_w,
        "tab_h": tab_h,
        "legend_h": legend_h,
        "legend_width": legend_text_w,
    }


def verify_svg_bounds(
    view: PositionedView,
    *,
    typography: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Verify that every node, port, port label, edge point, edge label, and legend lies inside the SVG frame."""
    t = typography or load_typography()
    m = compute_svg_canvas_metrics(view, typography=t)
    ox, oy = m["offset_x"], m["offset_y"]
    fx1, fy1 = m["frame_x"], m["frame_y"]
    fx2, fy2 = m["frame_x"] + m["frame_w"], m["frame_y"] + m["frame_h"]
    tol = 1e-3
    violations: list[str] = []

    def _check_box(label: str, x1: float, y1: float, x2: float, y2: float) -> None:
        gx1, gy1, gx2, gy2 = x1 + ox, y1 + oy, x2 + ox, y2 + oy
        if gx1 < fx1 - tol or gy1 < fy1 - tol or gx2 > fx2 + tol or gy2 > fy2 + tol:
            violations.append(
                f"{label} ({gx1:.1f},{gy1:.1f})-({gx2:.1f},{gy2:.1f}) clipped outside frame "
                f"({fx1:.1f},{fy1:.1f})-({fx2:.1f},{fy2:.1f})"
            )

    for n in view.nodes.values():
        _check_box(f"node:{n.id}", n.abs_x, n.abs_y, n.abs_x + n.width, n.abs_y + n.height)
        for pt in n.ports:
            _check_box(f"port:{pt.id}", pt.abs_x, pt.abs_y, pt.abs_x + pt.width, pt.abs_y + pt.height)
            _, _, _, (bx1, by1, bx2, by2) = _port_label_placement(pt, t)
            _check_box(f"port_label:{pt.id}", bx1, by1, bx2, by2)

    for edge in view.edges:
        for sec in edge.sections:
            for idx, (px, py) in enumerate(sec.points):
                _check_box(f"edge:{edge.id}:pt{idx}", px, py, px, py)
        for lbl in edge.labels:
            lw = max(24.0, lbl.width)
            lh = max(16.0, lbl.height)
            _check_box(f"edge_label:{edge.id}", lbl.abs_x, lbl.abs_y, lbl.abs_x + lw, lbl.abs_y + lh)

    # Verify bottom Chinese legend fits inside frame without right-border overflow
    legend_x1 = m["frame_x"] + 12.0
    legend_x2 = legend_x1 + m["legend_width"]
    legend_y2 = m["frame_y"] + m["frame_h"] - 10.0
    legend_y1 = legend_y2 - 9.5
    if legend_x1 < fx1 - tol or legend_y1 < fy1 - tol or legend_x2 > fx2 + tol or legend_y2 > fy2 + tol:
        violations.append(
            f"legend ({legend_x1:.1f},{legend_y1:.1f})-({legend_x2:.1f},{legend_y2:.1f}) clipped outside frame "
            f"({fx1:.1f},{fy1:.1f})-({fx2:.1f},{fy2:.1f})"
        )

    return {
        "view_name": view.view_name,
        "all_in_bounds": len(violations) == 0,
        "violation_count": len(violations),
        "violations": violations,
        "viewbox": [0.0, 0.0, round(m["total_w"], 2), round(m["total_h"], 2)],
        "offset": [round(ox, 2), round(oy, 2)],
    }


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
    <marker id="{prefix}-power-bus" viewBox="0 0 12 12" refX="10" refY="6" markerWidth="8" markerHeight="8" orient="auto">
      <path d="M1,2 L10,6 L1,10 Z" fill="#dc2626"/>
    </marker>
    <marker id="{prefix}-logic-power" viewBox="0 0 12 12" refX="10" refY="6" markerWidth="8" markerHeight="8" orient="auto">
      <path d="M1,2 L10,6 L1,10 Z" fill="#ea580c"/>
    </marker>
    <marker id="{prefix}-control-signal" viewBox="0 0 12 12" refX="10" refY="6" markerWidth="8" markerHeight="8" orient="auto">
      <path d="M2,2 L10,6 L2,10" fill="none" stroke="#2563eb" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>
    </marker>
    <marker id="{prefix}-data-link" viewBox="0 0 12 12" refX="10" refY="6" markerWidth="8" markerHeight="8" orient="auto">
      <path d="M2,2 L10,6 L2,10" fill="none" stroke="#7c3aed" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>
    </marker>
    <marker id="{prefix}-mech-load" viewBox="0 0 12 12" refX="10" refY="6" markerWidth="8" markerHeight="8" orient="auto">
      <path d="M1,2 L10,6 L1,10 Z" fill="#475569"/>
    </marker>
    <marker id="{prefix}-flow-isolated" viewBox="0 0 12 12" refX="10" refY="6" markerWidth="8" markerHeight="8" orient="auto">
      <path d="M2,2 L10,6 L2,10" fill="none" stroke="#0284c7" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/>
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
        return (
            f'<g transform="translate({_f(x)},{_f(y)})">'
            f'<path d="M2.5,4.8 V3.3 A2.5,2.5 0 0,1 7.5,3.3 V4.8" fill="none" stroke="{color}" stroke-width="1.2"/>'
            f'<rect x="1.5" y="4.8" width="7" height="5.2" rx="1.2" fill="{color}"/>'
            f"</g>"
        )
    if icon == "equiv":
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
    stroke, header_fill, body_fill, accent = NODE_PALETTE.get(
        spec.style_role if spec else "package", NODE_PALETTE["package"]
    )
    s_line = spec.start_line if spec else 1
    e_line = spec.end_line if spec else 1
    header_h = t["container_header_height"]
    header_text = f"{spec.stereotype} {spec.title}".strip() if spec else node.id
    if spec and spec.subtitle:
        header_text = f"{header_text} · {spec.subtitle}"

    parts = [
        f'    <g class="{CLICKABLE_CLASS} {CONTAINER_CLASS}" {ATTR_NODE_ID}="{escape(node.id)}" '
        f'{ATTR_SYSML_ID}="{escape(node.sysml_id)}" {ATTR_VIEW}="{escape(view_name)}" '
        f'{ATTR_START_LINE}="{s_line}" {ATTR_END_LINE}="{e_line}">',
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
    role = spec.style_role if spec else "unit"
    stroke, header_fill, body_fill, accent = NODE_PALETTE.get(role, NODE_PALETTE["unit"])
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
        f'    <g class="{CLICKABLE_CLASS} {NODE_CLASS}"{muted_opacity} {ATTR_NODE_ID}="{escape(node.id)}" '
        f'{ATTR_SYSML_ID}="{escape(node.sysml_id)}" {ATTR_VIEW}="{escape(view_name)}" '
        f'{ATTR_START_LINE}="{s_line}" {ATTR_END_LINE}="{e_line}">',
        f"      <title>{escape(tooltip)} [L{s_line}-L{e_line}]</title>",
        f'      <rect class="v14-box" x="{_f(x)}" y="{_f(y)}" width="{_f(w)}" height="{_f(h)}" rx="{rx}" '
        f'fill="{body_fill}" stroke="{stroke}" stroke-width="1.6"/>',
    ]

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
    lx, ly, anchor, _bbox = _port_label_placement(pt, t)
    port_stroke = PORT_CATEGORY_COLORS.get(pt.category, "#0f4c81")
    conj_prefix = "~" if pt.conjugated else ""
    dir_suffix = f" [{pt.direction}]" if pt.direction else ""
    title_txt = f"port {pt.owner_id}.{pt.name} : {conj_prefix}{pt.port_type}{dir_suffix}"

    return "\n".join([
        f'    <g class="{CLICKABLE_CLASS} {PORT_CLASS}" {ATTR_SYSML_ID}="{escape(pt.sysml_id)}" '
        f'{ATTR_VIEW}="{escape(view_name)}" {ATTR_START_LINE}="{pt.start_line}" {ATTR_END_LINE}="{pt.end_line}">',
        f"      <title>{escape(title_txt)}</title>",
        f'      <rect class="v14-port-box" x="{_f(pt.abs_x)}" y="{_f(pt.abs_y)}" width="{_f(pt.width)}" '
        f'height="{_f(pt.height)}" fill="#ffffff" stroke="{port_stroke}" stroke-width="1.6"/>',
        f'      <text x="{_f(lx)}" y="{_f(ly)}" text-anchor="{anchor}" '
        f'font-family=\'{MONO_FONT}\' font-size="{_f(t["font_size_port"])}" fill="#475569">'
        f"{escape(pt.name)}</text>",
        "    </g>",
    ])


def _render_edge(edge: AbsEdge, view_name: str, prefix: str, t: dict[str, float]) -> str:
    spec = edge.spec
    kind = spec.kind if spec else "mech_load"
    stroke, sw, dash = EDGE_PALETTE.get(kind, EDGE_PALETTE["mech_load"])
    if spec and spec.dashed and not dash:
        dash = "5,4"
    s_line = spec.start_line if spec else 1
    e_line = spec.end_line if spec else 1

    dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
    marker_map = {
        "composition": f' marker-start="url(#{prefix}-comp-diamond)"',
        "defined_by": f' marker-start="url(#{prefix}-type-tri-start)"',
        "verify": f' marker-end="url(#{prefix}-open-verify)"',
        "satisfy": f' marker-start="url(#{prefix}-open-satisfy-start)"',
        "uses": f' marker-end="url(#{prefix}-open-uses)"',
        "power_bus": f' marker-end="url(#{prefix}-power-bus)"',
        "logic_power": f' marker-end="url(#{prefix}-logic-power)"',
        "control_signal": f' marker-end="url(#{prefix}-control-signal)"',
        "data_link": f' marker-end="url(#{prefix}-data-link)"',
        "mech_load": f' marker-end="url(#{prefix}-mech-load)"',
        "flow_isolated": f' marker-end="url(#{prefix}-flow-isolated)"',
        "revolute": f' marker-end="url(#{prefix}-joint-revolute)"',
        "prismatic": f' marker-end="url(#{prefix}-joint-prismatic)"',
        "fixed": f' marker-end="url(#{prefix}-joint-fixed)"',
    }
    marker_attrs = marker_map.get(kind, "")

    title_txt = spec.label if (spec and spec.label) else f"{edge.id} ({edge.source} -> {edge.target})"
    parts = [
        f'    <g class="{CLICKABLE_CLASS} {EDGE_CLASS}" {ATTR_SYSML_ID}="{escape(edge.sysml_id)}" '
        f'{ATTR_VIEW}="{escape(view_name)}" {ATTR_START_LINE}="{s_line}" {ATTR_END_LINE}="{e_line}">',
        f"      <title>{escape(title_txt)} [L{s_line}-L{e_line}]</title>",
    ]
    for sec in edge.sections:
        pts_str = " ".join(f"{_f(px)},{_f(py)}" for px, py in sec.points)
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
    id_salt: str = "",
) -> str:
    """Render a ``PositionedView`` to standards-compliant SysML v2 SVG with zero clipping."""
    t = typography or load_typography()
    safe_view = _sanitize_id_token(view.view_name, fallback="view")
    if id_salt:
        safe_salt = _sanitize_id_token(id_salt, fallback="s")
        prefix = f"v15-{safe_view}-{safe_salt}"
    else:
        prefix = f"v15-{safe_view}"

    m = compute_svg_canvas_metrics(view, typography=t)
    offset_x, offset_y = m["offset_x"], m["offset_y"]
    total_w, total_h = m["total_w"], m["total_h"]
    frame_x, frame_y, frame_w, frame_h = m["frame_x"], m["frame_y"], m["frame_w"], m["frame_h"]
    tab_w, tab_h = m["tab_w"], m["tab_h"]

    svg_open = (
        f'<svg class="{SVG_CLASS}" {ATTR_VIEW}="{escape(view.view_name)}" '
        f'viewBox="0 0 {_f(total_w)} {_f(total_h)}" width="{_f(total_w)}" height="{_f(total_h)}"'
    )
    if not inline_html:
        svg_open = '<?xml version="1.0" encoding="UTF-8"?>\n' + svg_open + ' xmlns="http://www.w3.org/2000/svg"'
    svg_open += ">"

    lines: list[str] = [
        svg_open,
        _render_defs(prefix),
        f'  <rect x="0" y="0" width="{_f(total_w)}" height="{_f(total_h)}" fill="#f8fafc"/>',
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
        f'  <g class="v14-diagram-layer" transform="translate({_f(offset_x)},{_f(offset_y)})">',
    ]

    for nid in view.node_order:
        n = view.nodes[nid]
        if n.is_container:
            lines.append(_render_container(n, view.view_name, t))

    for nid in view.node_order:
        n = view.nodes[nid]
        if not n.is_container:
            lines.append(_render_leaf_node(n, view.view_name, t))

    for edge in view.edges:
        lines.append(_render_edge(edge, view.view_name, prefix, t))

    for nid in view.node_order:
        n = view.nodes[nid]
        for pt in n.ports:
            lines.append(_render_port(pt, view.view_name, t))

    lines.append("  </g>")

    legend_text = _build_legend_text(view)
    legend_y = frame_y + frame_h - 10.0
    lines.append(
        f'  <text x="{_f(frame_x + 12.0)}" y="{_f(legend_y)}" '
        f'font-family=\'{FONT_FAMILY}\' font-size="9.5" fill="#64748b">{escape(legend_text)}</text>'
    )
    lines.append("</svg>")
    return "\n".join(lines)


__all__ = [
    "BADGE_PALETTE",
    "EDGE_PALETTE",
    "FONT_FAMILY",
    "MONO_FONT",
    "NODE_PALETTE",
    "PORT_CATEGORY_COLORS",
    "compute_svg_canvas_metrics",
    "render_view_svg",
    "verify_svg_bounds",
]
