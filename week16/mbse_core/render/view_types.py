"""Domain-independent V15 diagram view types, typography metrics, and Studio DOM contract.

Zero dependency on ``v14_*`` or any concrete domain pack.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import math
from pathlib import Path
from typing import Any
import unicodedata

WEEK16_DIR = Path(__file__).resolve().parents[2]
DEFAULT_LAYOUT_CONFIG_PATH = WEEK16_DIR / "studio_assets" / "layout_config.json"

# Locked contract shared with ``week16/studio_assets/studio.js``
CLICKABLE_CLASS = "v14-clickable"
NODE_CLASS = "v14-node"
CONTAINER_CLASS = "v14-container"
PORT_CLASS = "v14-port"
EDGE_CLASS = "v14-edge"
SVG_CLASS = "v14-svg"
ATTR_SYSML_ID = "data-sysml-id"
ATTR_NODE_ID = "data-node-id"
ATTR_VIEW = "data-view"
ATTR_START_LINE = "data-start-line"
ATTR_END_LINE = "data-end-line"

STUDIO_DOM_CONTRACT: dict[str, str] = {
    "clickable_class": CLICKABLE_CLASS,
    "node_class": NODE_CLASS,
    "container_class": CONTAINER_CLASS,
    "port_class": PORT_CLASS,
    "edge_class": EDGE_CLASS,
    "svg_class": SVG_CLASS,
    "attr_sysml_id": ATTR_SYSML_ID,
    "attr_node_id": ATTR_NODE_ID,
    "attr_view": ATTR_VIEW,
    "attr_start_line": ATTR_START_LINE,
    "attr_end_line": ATTR_END_LINE,
}

DEFAULT_TYPOGRAPHY: dict[str, float] = {
    "cjk_em": 1.0,
    "ascii_em": 0.6,
    "symbol_em": 0.75,
    "bold_factor": 1.06,
    "font_size_stereotype": 10.5,
    "font_size_title": 13.0,
    "font_size_subtitle": 11.5,
    "font_size_body": 11.0,
    "font_size_badge": 10.0,
    "font_size_edge": 10.5,
    "font_size_port": 9.5,
    "line_height_stereotype": 15.0,
    "line_height_title": 19.0,
    "line_height_subtitle": 17.0,
    "line_height_body": 16.5,
    "badge_height": 18.0,
    "badge_pad_x": 12.0,
    "badge_gap": 6.0,
    "pad_x": 16.0,
    "pad_y": 10.0,
    "section_gap": 8.0,
    "container_header_height": 34.0,
}


def load_typography(config_path: Path | None = None) -> dict[str, float]:
    """Load typography constants from ``studio_assets/layout_config.json``."""
    cfg_file = config_path or DEFAULT_LAYOUT_CONFIG_PATH
    if cfg_file.is_file():
        data = json.loads(cfg_file.read_text(encoding="utf-8"))
        typo = dict(DEFAULT_TYPOGRAPHY)
        typo.update({k: float(v) for k, v in data.get("typography", {}).items()})
        return typo
    return dict(DEFAULT_TYPOGRAPHY)


def estimate_text_width(
    text: str,
    font_size: float,
    *,
    bold: bool = False,
    typography: dict[str, float] | None = None,
) -> float:
    """Estimate rendered text width in px using CJK = 1.0 em, ASCII = 0.6 em."""
    if not text:
        return 0.0
    t = typography or DEFAULT_TYPOGRAPHY
    cjk_em = t.get("cjk_em", 1.0)
    ascii_em = t.get("ascii_em", 0.6)
    symbol_em = t.get("symbol_em", 0.75)
    bold_factor = t.get("bold_factor", 1.06) if bold else 1.0

    total = 0.0
    for ch in text:
        code = ord(ch)
        if code < 128:
            total += ascii_em * font_size
        elif unicodedata.east_asian_width(ch) in ("W", "F"):
            total += cjk_em * font_size
        elif code >= 0x2600:
            total += cjk_em * font_size
        else:
            total += symbol_em * font_size
    return total * bold_factor


def wrap_text(
    text: str,
    max_width: float,
    font_size: float,
    *,
    typography: dict[str, float] | None = None,
) -> list[str]:
    """Wrap CJK/ASCII mixed text so every line fits strictly within *max_width*."""
    cleaned = " ".join(str(text or "").split())
    if not cleaned:
        return []
    if estimate_text_width(cleaned, font_size, typography=typography) <= max_width:
        return [cleaned]

    lines: list[str] = []
    cur = ""
    for ch in cleaned:
        candidate = cur + ch
        if cur and estimate_text_width(candidate, font_size, typography=typography) > max_width:
            split_idx = max(cur.rfind(" "), cur.rfind("、"), cur.rfind("，"), cur.rfind("；"), cur.rfind("."))
            if split_idx > len(cur) // 2 and cur[split_idx] in (" ", "、", "，", "；", "."):
                if cur[split_idx] == " ":
                    lines.append(cur[:split_idx].rstrip())
                    cur = cur[split_idx + 1 :] + ch
                else:
                    lines.append(cur[: split_idx + 1].rstrip())
                    cur = cur[split_idx + 1 :].lstrip() + ch
            else:
                lines.append(cur.rstrip())
                cur = ch.lstrip()
        else:
            cur = candidate
    if cur.strip():
        lines.append(cur.strip())
    return lines


@dataclass
class BadgeSpec:
    text: str
    kind: str  # "equivalent" | "locked" | "backend" | "verified" | "judge_pass" | "judge_fail" | "unverified" | "unit_scale" | "info"
    icon: str = ""  # "" | "lock" | "equiv" | "check"


@dataclass
class PortSpec:
    id: str
    sysml_id: str
    name: str
    port_type: str
    side: str  # "WEST" | "EAST" | "NORTH" | "SOUTH"
    start_line: int = 1
    end_line: int = 1
    width: float = 10.0
    height: float = 10.0
    direction: str = ""  # "in" | "out" | "inout" | ""
    category: str = ""  # "power_bus" | "logic_power" | "control_signal" | "data_link" | "mech_load" | ""
    conjugated: bool = False


@dataclass
class ViewNode:
    id: str
    sysml_id: str
    kind: str
    shape: str  # "rect" | "round_rect"
    stereotype: str
    title: str
    subtitle: str = ""
    badges: list[BadgeSpec] = field(default_factory=list)
    body_lines: list[str] = field(default_factory=list)
    ports: list[PortSpec] = field(default_factory=list)
    children: list[ViewNode] = field(default_factory=list)
    is_container: bool = False
    width: float = 0.0
    height: float = 0.0
    style_role: str = ""
    muted: bool = False
    start_line: int = 1
    end_line: int = 1


@dataclass
class ViewEdge:
    id: str
    sysml_id: str
    source: str
    target: str
    kind: str  # "composition" | "defined_by" | "uses" | "power_bus" | "logic_power" | "control_signal" | "data_link" | "mech_load" | "flow_isolated" | "revolute" | "prismatic" | "fixed" | "verify" | "satisfy"
    label: str = ""
    label_width: float = 0.0
    label_height: float = 0.0
    visual_reverse_arrow: bool = False
    dashed: bool = False
    start_line: int = 1
    end_line: int = 1


@dataclass
class ViewGraph:
    view_name: str
    title: str
    frame_label: str
    direction: str  # "DOWN" | "RIGHT"
    nodes: list[ViewNode] = field(default_factory=list)
    edges: list[ViewEdge] = field(default_factory=list)


@dataclass
class BrowserNode:
    sysml_id: str
    label: str
    zh_label: str
    kind: str
    badges: list[str] = field(default_factory=list)
    start_line: int = 1
    end_line: int = 1
    children: list[BrowserNode] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class GridParamRow:
    sysml_id: str
    owner_id: str
    group: str
    owner_short: str
    owner_name: str
    attr_name: str
    attr_path: str
    zh_label: str
    value_text: str
    unit: str
    value_mode: str
    formula_expr: str
    locked: bool
    lock_source: str
    sheet_fields: list[str]
    equivalent_badge: str
    source_category: str
    basis_note: str
    start_line: int
    end_line: int
    origin_level: str = ""
    origin_ref: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class GridRequirementRow:
    sysml_id: str
    short_name: str
    def_name: str
    usage_name: str
    doc: str
    constraint_expr: str
    extra_params_text: str
    judge_metric_key: str
    judge_unit_scale: float
    unit_scale_note: str
    auto_verifiable: bool
    satisfied_by: str
    verified_by: str
    locked: bool
    verify_status: str
    start_line: int
    end_line: int
    measured_value: str = ""
    judge_detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class GridViewData:
    parameters: list[GridParamRow]
    requirements: list[GridRequirementRow]
    summary: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "parameters": [p.to_dict() for p in self.parameters],
            "requirements": [r.to_dict() for r in self.requirements],
            "summary": dict(self.summary),
        }


@dataclass
class FourViewsBundle:
    package_name: str
    doc: str
    backend_hint: str
    mode: str
    general_view: ViewGraph
    interconnection_view: ViewGraph
    requirement_view: ViewGraph
    browser_view: BrowserNode
    grid_view: GridViewData
    elements_index: dict[str, dict[str, Any]]


@dataclass
class ViewSubsetBundle:
    """Domain-agnostic view bundle supporting arbitrary view subsets (e.g., BDD + IBD in M1b)."""

    package_name: str
    doc: str
    backend_hint: str
    mode: str
    views: dict[str, ViewGraph]
    elements_index: dict[str, dict[str, Any]]
    browser_view: BrowserNode | None = None
    grid_view: GridViewData | None = None


def badge_pixel_width(badge: BadgeSpec, typography: dict[str, float] | None = None) -> float:
    t = typography or DEFAULT_TYPOGRAPHY
    icon_w = 13.0 if badge.icon else 0.0
    return estimate_text_width(badge.text, t["font_size_badge"], typography=t) + t["badge_pad_x"] + icon_w


def pack_badge_rows(
    badges: list[BadgeSpec],
    max_row_width: float,
    typography: dict[str, float] | None = None,
) -> list[list[tuple[BadgeSpec, float]]]:
    """Pack badges horizontally into rows that fit inside *max_row_width*."""
    if not badges:
        return []
    t = typography or DEFAULT_TYPOGRAPHY
    gap = t["badge_gap"]
    rows: list[list[tuple[BadgeSpec, float]]] = []
    cur_row: list[tuple[BadgeSpec, float]] = []
    cur_w = 0.0
    for b in badges:
        bw = badge_pixel_width(b, t)
        add_w = bw if not cur_row else (gap + bw)
        if cur_row and cur_w + add_w > max_row_width:
            rows.append(cur_row)
            cur_row = [(b, bw)]
            cur_w = bw
        else:
            cur_row.append((b, bw))
            cur_w += add_w
    if cur_row:
        rows.append(cur_row)
    return rows


def compute_node_text_metrics(
    node: ViewNode,
    typography: dict[str, float] | None = None,
) -> tuple[float, float]:
    """Compute required inner ``(width, height)`` in px to render *node*'s text with zero overflow.

    Used identically by node sizing and geometric hard check #5 (``text_no_overflow``).
    """
    t = typography or DEFAULT_TYPOGRAPHY
    if node.is_container:
        header_text = f"{node.stereotype} {node.title}".strip()
        if node.subtitle:
            header_text = f"{header_text} · {node.subtitle}"
        req_w = estimate_text_width(header_text, t["font_size_title"], bold=True, typography=t)
        req_h = t["container_header_height"]
        return req_w, req_h

    widths: list[float] = []
    height = 0.0

    if node.stereotype:
        widths.append(estimate_text_width(node.stereotype, t["font_size_stereotype"], typography=t))
        height += t["line_height_stereotype"]

    if node.title:
        widths.append(estimate_text_width(node.title, t["font_size_title"], bold=True, typography=t))
        height += t["line_height_title"]

    if node.subtitle:
        widths.append(estimate_text_width(node.subtitle, t["font_size_subtitle"], typography=t))
        height += t["line_height_subtitle"]

    for line in node.body_lines:
        widths.append(estimate_text_width(line, t["font_size_body"], typography=t))

    base_text_w = max(widths) if widths else 80.0
    badge_wrap_limit = max(base_text_w, 210.0)
    badge_rows = pack_badge_rows(node.badges, badge_wrap_limit, t)
    if badge_rows:
        height += 4.0
        for row in badge_rows:
            row_w = sum(bw for _, bw in row) + t["badge_gap"] * max(0, len(row) - 1)
            widths.append(row_w)
            height += t["badge_height"] + 4.0

    if node.body_lines:
        height += t["section_gap"] + len(node.body_lines) * t["line_height_body"]

    req_w = max(widths) if widths else 80.0
    return req_w, height


def _compute_port_min_spans(
    ports: list[PortSpec],
    t: dict[str, float],
    min_port_spacing: float,
) -> tuple[float, float]:
    """Return ``(port_min_w, port_min_h)`` required by 4-side ports & their external labels."""
    if not ports:
        return 0.0, 0.0
    west_ports = [p for p in ports if p.side.upper() == "WEST"]
    east_ports = [p for p in ports if p.side.upper() == "EAST"]
    north_ports = [p for p in ports if p.side.upper() == "NORTH"]
    south_ports = [p for p in ports if p.side.upper() == "SOUTH"]

    def _side_span_vertical(side_ports: list[PortSpec]) -> float:
        if not side_ports:
            return 0.0
        total_p = sum(p.height for p in side_ports)
        return total_p + max(0, len(side_ports) - 1) * min_port_spacing + 36.0

    def _side_span_horizontal(side_ports: list[PortSpec]) -> float:
        if not side_ports:
            return 0.0
        slots = [
            max(p.width + min_port_spacing, estimate_text_width(p.name, t["font_size_port"], typography=t) + 16.0)
            for p in side_ports
        ]
        return sum(slots) + 32.0

    port_min_h = max(_side_span_vertical(west_ports), _side_span_vertical(east_ports))
    port_min_w = max(_side_span_horizontal(north_ports), _side_span_horizontal(south_ports))
    return port_min_w, port_min_h


def size_view_node(
    node: ViewNode,
    typography: dict[str, float] | None = None,
    *,
    min_port_spacing: float = 24.0,
) -> None:
    """Populate ``node.width`` and ``node.height`` from CJK/ASCII text & 4-side port counts."""
    t = typography or DEFAULT_TYPOGRAPHY
    pad_x = t["pad_x"]
    pad_y = t["pad_y"]
    req_w, req_h = compute_node_text_metrics(node, t)
    port_min_w, port_min_h = _compute_port_min_spans(node.ports, t, min_port_spacing)

    if node.is_container:
        node.width = float(math.ceil(max(220.0, req_w + 2.0 * pad_x + 8.0, port_min_w)))
        node.height = float(math.ceil(max(90.0, req_h + pad_y + 24.0, port_min_h + req_h)))
        for ch in node.children:
            size_view_node(ch, t, min_port_spacing=min_port_spacing)
        return

    min_w = max(148.0, req_w + 2.0 * pad_x + 8.0, port_min_w)
    min_h = max(56.0, req_h + 2.0 * pad_y + 8.0, port_min_h)
    node.width = float(math.ceil(min_w))
    node.height = float(math.ceil(min_h))


def size_view_edge(edge: ViewEdge, typography: dict[str, float] | None = None) -> None:
    """Compute ELK edge label bounding box from CJK/ASCII width."""
    t = typography or DEFAULT_TYPOGRAPHY
    if edge.label:
        edge.label_width = float(math.ceil(estimate_text_width(edge.label, t["font_size_edge"], typography=t) + 12.0))
        edge.label_height = 18.0
    else:
        edge.label_width = 0.0
        edge.label_height = 0.0


__all__ = [
    "ATTR_END_LINE",
    "ATTR_NODE_ID",
    "ATTR_START_LINE",
    "ATTR_SYSML_ID",
    "ATTR_VIEW",
    "BadgeSpec",
    "BrowserNode",
    "CLICKABLE_CLASS",
    "CONTAINER_CLASS",
    "DEFAULT_LAYOUT_CONFIG_PATH",
    "DEFAULT_TYPOGRAPHY",
    "EDGE_CLASS",
    "FourViewsBundle",
    "GridParamRow",
    "GridRequirementRow",
    "GridViewData",
    "NODE_CLASS",
    "PORT_CLASS",
    "PortSpec",
    "STUDIO_DOM_CONTRACT",
    "SVG_CLASS",
    "ViewEdge",
    "ViewGraph",
    "ViewNode",
    "ViewSubsetBundle",
    "WEEK16_DIR",
    "badge_pixel_width",
    "compute_node_text_metrics",
    "estimate_text_width",
    "load_typography",
    "pack_badge_rows",
    "size_view_edge",
    "size_view_node",
    "wrap_text",
]
