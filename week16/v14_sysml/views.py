"""V14 four-view data model builder (GeneralView, InterconnectionView, RequirementView, BrowserView, GridView).

Features:
- Bilingual titles (English SysML identifier + Chinese engineering name), core parameter folding,
  equivalence badges (`@Equivalent`), and user-lock badges (`@Locked`).
- Exact CJK (1.0 em) / ASCII (0.6 em) + padding text width & height estimator shared with
  ``layout_engine.py`` geometric hard check #5 (text_no_overflow).
- Canonical ``sysml_id`` namespace shared across all 4 views, SVG attributes, and HTML preview
  bidirectional code-to-diagram highlighting.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import math
from pathlib import Path
from typing import Any
import unicodedata

from .ir import (
    CHASSIS_DEFAULTS,
    DEFAULT_WHEEL_INERTIA_EXPR,
    SLIDER_DEFAULTS,
    SWING_ARM_DEFAULTS,
    WHEEL_DEFAULTS,
    ChassisIR,
    ConnectionIR,
    MechanismIR,
    PayloadIR,
    RequirementIR,
    ScalarAttrSpan,
    SolverIR,
    SpecAudit,
    TerrainIR,
    VehicleModelIR,
    VerificationIR,
    WheelGroupIR,
)
from .parser import SourceSpan

WEEK15_DIR = Path(__file__).resolve().parents[1]
DEFAULT_LAYOUT_CONFIG_PATH = WEEK15_DIR / "studio_assets" / "layout_config.json"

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

# Human-readable Chinese labels and units for GridView & detail inspector
ATTR_META: dict[str, tuple[str, str]] = {
    # Chassis
    "bodyMass": ("整车/车身质量", "kg"),
    "pitchInertia": ("整车俯仰惯量", "kg·m²"),
    "initialBodyX": ("初始纵向位置 x₀", "m"),
    "initialBodyZ": ("初始质心高度 z₀", "m"),
    "initialPitch": ("初始俯仰角 θ₀", "rad"),
    "initialVx": ("初始纵速 vx₀", "m/s"),
    "initialVz": ("初始垂速 vz₀", "m/s"),
    "initialPitchRate": ("初始俯仰角速度 ω₀", "rad/s"),
    "bodyDamping": ("平动阻尼", "N·s/m"),
    "pitchDamping": ("俯仰阻尼", "N·m·s/rad"),
    "speedTarget": ("目标巡航速度", "m/s"),
    "speedScale": ("速度误差尺度", "m/s"),
    # Wheel
    "dx": ("安装纵向偏移 dx", "m"),
    "dz": ("安装垂向偏移 dz", "m"),
    "radius": ("车轮半径 r", "m"),
    "wheelMass": ("轮组平动质量", "kg"),
    "wheelInertia": ("轮组转动惯量 Iw", "kg·m²"),
    "driven": ("主动驱动标志", "bool"),
    "torqueLimit": ("轮组总扭矩上限", "N·m"),
    "bearingDamping": ("轴承阻尼", "N·m·s/rad"),
    "initialRelOmega": ("初始相对角速度", "rad/s"),
    "contactK": ("接触法向刚度 k", "N/m"),
    "contactC": ("接触法向阻尼 c", "N·s/m"),
    "frictionMu": ("轮地摩擦系数 μ", "-"),
    "slipScale": ("滑移速度尺度", "m/s"),
    "role": ("轮组角色", "-"),
    # SwingArm
    "armDx": ("摆臂有效臂长 dx", "m"),
    "armDz": ("摆臂竖向偏移 dz", "m"),
    "phiMinDeg": ("摆角下限 φ_min", "deg"),
    "phiMaxDeg": ("摆角上限 φ_max", "deg"),
    "phiInitDeg": ("初始摆角 φ₀", "deg"),
    "wInit": ("初始摆速 ω₀", "rad/s"),
    "armMass": ("摆臂等效质量", "kg"),
    "armInertia": ("摆臂转动惯量", "kg·m²"),
    "armCmDx": ("摆臂质心偏移 x", "m"),
    "armCmDz": ("摆臂质心偏移 z", "m"),
    "maxTorque": ("摆臂最大驱动扭矩", "N·m"),
    "maxOmega": ("摆臂最大角速度", "rad/s"),
    "kp": ("位置伺服比例增益 kp", "1/s"),
    "kw": ("速度阻尼增益 kw", "N·m·s/rad"),
    "kv": ("速度阻尼增益 kv", "N·s/m"),
    "jointDamping": ("关节阻尼", "SI"),
    "stopStiffness": ("硬限位刚度", "SI"),
    "stopDamping": ("硬限位阻尼", "SI"),
    # Slider
    "axisX": ("伸缩轴方向 X", "-"),
    "axisZ": ("伸缩轴方向 Z", "-"),
    "sMin": ("伸缩行程下限 s_min", "m"),
    "sMax": ("伸缩行程上限 s_max", "m"),
    "sInit": ("初始伸出量 s₀", "m"),
    "vInit": ("初始伸缩速度 v₀", "m/s"),
    "sliderMass": ("伸缩杆等效质量", "kg"),
    "sliderInertia": ("伸缩杆转动惯量", "kg·m²"),
    "sliderCmX": ("伸缩杆质心偏移 x", "m"),
    "sliderCmZ": ("伸缩杆质心偏移 z", "m"),
    "maxForce": ("最大驱动推力", "N"),
    "maxSpeed": ("最大伸缩速度", "m/s"),
    # Environment
    "gravity": ("重力加速度 g", "m/s²"),
    "terrainType": ("地形类型", "-"),
    "stepCount": ("连续台阶数", "级"),
    "stepRise": ("单级台阶高度", "m"),
    "stepRun": ("单级踏步深度", "m"),
    "stepDrop": ("单级下阶高度", "m"),
    "firstRiserX": ("首级台阶起点 x", "m"),
    "firstDropX": ("首级下阶起点 x", "m"),
    "landingRun": ("顶部平台长度", "m"),
    "rises": ("变级高序列", "m"),
    "drops": ("变下阶序列", "m"),
    "gaps": ("变踏深序列", "m"),
    "upRises": ("上行级高序列", "m"),
    "upGaps": ("上行踏深序列", "m"),
    "downDrops": ("下行级高序列", "m"),
    "downGaps": ("下行踏深序列", "m"),
    "faces": ("折线竖面 x 序列", "m"),
    "levels": ("折线高程 z 序列", "m"),
    "flatZ": ("平地高程 z", "m"),
    "lastRise19": ("第19级特殊高度", "m"),
    "lastRise20": ("第20级特殊高度", "m"),
    "gap19": ("第19级特殊踏深", "m"),
    "gap20": ("第20级特殊踏深", "m"),
    "downEntryX": ("下行入口位置 x", "m"),
    # Solver
    "solverName": ("积分求解器", "-"),
    "stopTime": ("仿真观察时长", "s"),
    "outputInterval": ("输出采样步长", "s"),
    "maxStep": ("最大积分步长", "s"),
    "tolerance": ("相对容差", "-"),
    # Mission extra params
    "upExitX": ("上楼完成判据线 x", "m"),
    "downExitX": ("下楼出口判据线 x", "m"),
    "upCompleteX": ("上行完成线 x", "m"),
    "exitCompleteX": ("完整出口线 x", "m"),
    "exitBaselineX": ("出口基准线 x", "m"),
}

# Fallback semantic lookup from SysML attribute name -> Chinese sheet field names in spec_audit.field_sources
ATTR_TO_SHEET_FIELDS: dict[str, tuple[str, ...]] = {
    "bodyMass": ("已知车辆质量", "任务载荷质量"),
    "pitchInertia": ("整车俯仰转动惯量",),
    "initialBodyX": ("起步状态",),
    "initialBodyZ": ("起步状态",),
    "initialPitch": ("起步状态",),
    "speedTarget": ("驱动与控制策略", "完成时限或速度要求"),
    "speedScale": ("驱动与控制策略",),
    "radius": ("主轮外径", "辅助轮外径"),
    "dx": ("轮轴安装位置（可填轴距和高低差）", "轮轴安装位置（轴距与高低差）", "摆臂安装位置与臂长"),
    "dz": ("轮轴安装位置（可填轴距和高低差）", "轮轴安装位置（轴距与高低差）", "摆臂安装位置与臂长"),
    "wheelMass": ("部件质量明细",),
    "wheelInertia": ("轮组转动惯量",),
    "torqueLimit": ("主驱动额定扭矩", "辅助驱动额定扭矩"),
    "frictionMu": ("轮地摩擦系数",),
    "contactK": ("接触参数与试验数据", "接触刚度、阻尼与试验数据"),
    "contactC": ("接触参数与试验数据", "接触刚度、阻尼与试验数据"),
    "slipScale": ("接触参数与试验数据", "接触刚度、阻尼与试验数据"),
    "armDx": ("摆臂安装位置与臂长",),
    "phiMinDeg": ("摆臂起始姿态与工作摆角",),
    "phiMaxDeg": ("摆臂起始姿态与工作摆角",),
    "phiInitDeg": ("摆臂起始姿态与工作摆角",),
    "maxTorque": ("摆臂驱动扭矩与速度",),
    "maxOmega": ("摆臂驱动扭矩与速度",),
    "sMin": ("伸缩长度与行程",),
    "sMax": ("伸缩长度与行程",),
    "sInit": ("伸缩长度与行程",),
    "maxForce": ("伸缩驱动推力与速度",),
    "maxSpeed": ("伸缩驱动推力与速度",),
    "stepCount": ("连续台阶数",),
    "stepRise": ("台阶高度",),
    "stepRun": ("踏步深度",),
    "firstRiserX": ("起点、平台与出口",),
    "landingRun": ("起点、平台与出口",),
    "downEntryX": ("起点、平台与出口",),
    "lastRise19": ("特殊台阶说明",),
    "lastRise20": ("特殊台阶说明",),
    "gap19": ("特殊台阶说明",),
    "gap20": ("特殊台阶说明",),
    "stopTime": ("指定的建模与仿真设置",),
    "outputInterval": ("指定的建模与仿真设置",),
    "maxStep": ("指定的建模与仿真设置",),
    "tolerance": ("指定的建模与仿真设置",),
}

LIBRARY_PART_DEF_INFO: list[tuple[str, str, list[str]]] = [
    ("Chassis", "车架总成定义", ["bodyMass, pitchInertia", "initialBodyX/Z/Pitch, speedTarget"]),
    ("Payload", "任务载荷定义", ["port base : MountPort"]),
    ("Wheel", "等效轮组定义", ["radius, wheelMass, torqueLimit", "wheelInertia = 0.5*m*r²"]),
    ("SwingArm", "转动摆臂定义", ["armDx, phiMin/MaxDeg", "maxTorque, maxOmega"]),
    ("Slider", "直线伸缩杆定义", ["axisX/Z, sMin/sMax", "maxForce, maxSpeed"]),
]

LIBRARY_CONN_DEF_INFO: list[tuple[str, str, list[str]]] = [
    ("RevoluteJoint", "转动副连接", ["end parent / child : MountPort"]),
    ("PrismaticJoint", "移动副连接", ["end parent / child : MountPort"]),
    ("FixedJoint", "固连副连接", ["end parent / child : MountPort"]),
]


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
    """Estimate rendered text width in pixels using CJK = 1.0 em, ASCII = 0.6 em."""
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
            # Prefer breaking at last ASCII space or punctuation if close enough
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
    kind: str  # "equivalent" | "locked" | "backend" | "verified" | "unverified" | "unit_scale" | "info"
    icon: str = ""  # "" | "lock" | "equiv" | "check"


@dataclass
class PortSpec:
    id: str
    sysml_id: str
    name: str
    port_type: str
    side: str  # "WEST" | "EAST" | "NORTH" | "SOUTH"
    start_line: int
    end_line: int
    width: float = 10.0
    height: float = 10.0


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
    kind: str  # "composition" | "defined_by" | "uses" | "revolute" | "prismatic" | "fixed" | "verify" | "satisfy"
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
    value_mode: str  # "公式值" | "覆写值" | "直接值" | "库默认"
    formula_expr: str
    locked: bool
    lock_source: str
    sheet_fields: list[str]
    equivalent_badge: str
    source_category: str
    basis_note: str
    start_line: int
    end_line: int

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
    """Compute required inner (width, height) in px to render *node*'s text with zero overflow.

    Used identically by ``views.py`` (node sizing) and ``layout_engine.py`` (hard check #5).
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


def size_view_node(
    node: ViewNode,
    typography: dict[str, float] | None = None,
    *,
    min_port_spacing: float = 24.0,
) -> None:
    """Populate ``node.width`` and ``node.height`` cleanly from CJK/ASCII text & port counts."""
    t = typography or DEFAULT_TYPOGRAPHY
    pad_x = t["pad_x"]
    pad_y = t["pad_y"]
    req_w, req_h = compute_node_text_metrics(node, t)

    if node.is_container:
        node.width = float(math.ceil(max(220.0, req_w + 2.0 * pad_x + 8.0)))
        node.height = float(math.ceil(max(90.0, req_h + pad_y + 24.0)))
        for ch in node.children:
            size_view_node(ch, t, min_port_spacing=min_port_spacing)
        return

    west_ports = sum(1 for p in node.ports if p.side == "WEST")
    east_ports = sum(1 for p in node.ports if p.side == "EAST")
    north_ports = sum(1 for p in node.ports if p.side == "NORTH")
    south_ports = sum(1 for p in node.ports if p.side == "SOUTH")

    port_min_h = max(west_ports, east_ports) * min_port_spacing + 30.0 if (west_ports or east_ports) else 0.0
    port_min_w = max(north_ports, south_ports) * min_port_spacing + 30.0 if (north_ports or south_ports) else 0.0

    min_w = max(148.0, req_w + 2.0 * pad_x + 6.0, port_min_w)
    min_h = max(56.0, req_h + 2.0 * pad_y + 6.0, port_min_h)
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


def _span_lines(span: SourceSpan | None, fallback: tuple[int, int] = (1, 1)) -> tuple[int, int]:
    if span is None:
        return fallback
    return (int(span.start_line), int(span.end_line))


def _fmt_num(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        if val == 0.0:
            return "0"
        if abs(val) >= 1e5 or (0 < abs(val) < 1e-3):
            return f"{val:.4g}"
        return f"{val:g}"
    if isinstance(val, list):
        if not val:
            return "[]"
        if len(val) <= 4:
            return "[" + ", ".join(_fmt_num(x) for x in val) + "]"
        return f"[{_fmt_num(val[0])}, ..., {_fmt_num(val[-1])}] ({len(val)}项)"
    return str(val)


def _index_field_sources(audit: SpecAudit | None) -> dict[str, dict[str, Any]]:
    if audit is None:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for row in audit.field_sources:
        fname = str(row.get("field_name") or "").strip()
        if fname:
            out[fname] = row
    return out


def _resolve_attr_audit(
    attr_path: str,
    attr_name: str,
    locked: bool,
    audit: SpecAudit | None,
    field_source_by_name: dict[str, dict[str, Any]],
    *,
    is_default: bool = False,
    is_formula: bool = False,
) -> tuple[str, str, list[str]]:
    """Return ``(source_category, basis_note, sheet_fields)`` for a parameter."""
    if audit is None:
        if locked:
            return ("用户锁定", "源自 model.sysml @Locked 标注（未附 spec_audit.json）", [])
        if is_formula:
            return ("派生公式", "按元件库默认公式计算", [])
        if is_default:
            return ("元件库默认", "沿用 Library 定义默认值", [])
        return ("未提供审计", "仅加载 model.sysml", [])

    lk = audit.locked_keys.get(attr_path)
    if lk:
        sfields = [str(s) for s in lk.get("sheet_fields", [])]
        notes: list[str] = []
        src_cat = str(lk.get("manifest_source_category") or "")
        for sf in sfields:
            fs = field_source_by_name.get(sf)
            if fs:
                if not src_cat and fs.get("source_category"):
                    src_cat = str(fs["source_category"])
                if fs.get("basis_note"):
                    notes.append(f"[{sf}] {fs['basis_note']}")
        return (src_cat or "用户给定", "；".join(notes) or f"用户锁定：{', '.join(sfields)}", sfields)

    # Check semantic sheet field mapping
    for cand_field in ATTR_TO_SHEET_FIELDS.get(attr_name, ()):
        fs = field_source_by_name.get(cand_field)
        if fs:
            src_cat = str(fs.get("source_category") or "AI 选值")
            note = str(fs.get("basis_note") or "")
            return (src_cat, f"[{cand_field}] {note}" if note else cand_field, [cand_field])

    if is_formula:
        return ("派生公式", "按元件库默认公式实时计算", [])
    if is_default:
        return ("元件库默认", "沿用 Library 定义默认值", [])
    return ("模型配置", "未在字段清单单独映射，取自 model.sysml", [])


def _joint_drive_summary(conn: ConnectionIR, ir: VehicleModelIR) -> str:
    """Build concise edge label for InterconnectionView: ONLY joint type, short name & drive summary."""
    short_tag = "+".join(conn.merged_members) if len(conn.merged_members) > 1 else conn.short_name
    jshort = conn.joint_type.replace("Joint", "")

    wheel_by_id = {w.id: w for w in ir.wheels}
    mech_by_id = {m.id: m for m in ir.mechanisms}

    if conn.joint_type == "FixedJoint":
        return f"{short_tag} · {jshort} (固连)"

    tgt_wheel = wheel_by_id.get(conn.target_part)
    if tgt_wheel is not None:
        if tgt_wheel.driven:
            return f"{short_tag} · {jshort} (主动 {_fmt_num(tgt_wheel.torque_limit)} N·m)"
        return f"{short_tag} · {jshort} (从动)"

    tgt_mech = mech_by_id.get(conn.target_part)
    if tgt_mech is not None:
        if tgt_mech.kind == "SwingArm":
            return f"{short_tag} · {jshort} (摆臂 {_fmt_num(tgt_mech.max_torque)} N·m)"
        return f"{short_tag} · {jshort} (推力 {_fmt_num(tgt_mech.max_force)} N)"

    return f"{short_tag} · {jshort}"


def _build_part_usage_node(
    *,
    part_id: str,
    short_name: str,
    part_type: str,
    zh_name: str,
    badges: list[BadgeSpec],
    body_lines: list[str],
    style_role: str,
    span: SourceSpan | None,
    ports: list[PortSpec] | None = None,
    typography: dict[str, float],
    min_port_spacing: float = 24.0,
) -> ViewNode:
    s_line, e_line = _span_lines(span)
    node = ViewNode(
        id=f"part:{part_id}",
        sysml_id=f"part:{part_id}",
        kind="part_usage",
        shape="round_rect",
        stereotype="«part»",
        title=f"<{short_name}> {part_id} : {part_type}",
        subtitle=zh_name,
        badges=badges,
        body_lines=body_lines,
        ports=ports or [],
        is_container=False,
        style_role=style_role,
        start_line=s_line,
        end_line=e_line,
    )
    size_view_node(node, typography, min_port_spacing=min_port_spacing)
    return node


def _chassis_core_lines(c: ChassisIR) -> list[str]:
    lines = [
        f"bodyMass = {_fmt_num(c.body_mass)} kg",
        f"pitchInertia = {_fmt_num(c.pitch_inertia)} kg·m²",
        f"init = ({_fmt_num(c.initial_body_x)}, {_fmt_num(c.initial_body_z)}) m",
    ]
    if c.speed_target is not None:
        lines.append(f"speedTarget = {_fmt_num(c.speed_target)} m/s")
    return lines


def _wheel_core_lines(w: WheelGroupIR) -> list[str]:
    drive_txt = f"主动 T≤{_fmt_num(w.torque_limit)} N·m" if w.driven else "从动 (T=0)"
    inertia_tag = "覆写" if w.wheel_inertia_overridden else "公式"
    return [
        f"r = {_fmt_num(w.radius)} m, dx={_fmt_num(w.dx)}, dz={_fmt_num(w.dz)}",
        f"{drive_txt}, μ={_fmt_num(w.friction_mu)}",
        f"Iw = {_fmt_num(w.wheel_inertia)} ({inertia_tag})",
    ]


def _mech_core_lines(m: MechanismIR) -> list[str]:
    if m.kind == "SwingArm":
        return [
            f"dx={_fmt_num(m.dx)}, dz={_fmt_num(m.dz)}, L={_fmt_num(m.arm_dx)} m",
            f"φ ∈ [{_fmt_num(m.phi_min_deg)}°, {_fmt_num(m.phi_max_deg)}°]",
            f"T≤{_fmt_num(m.max_torque)} N·m, ω≤{_fmt_num(m.max_omega)} rad/s",
        ]
    return [
        f"axis = ({_fmt_num(m.axis_x)}, {_fmt_num(m.axis_z)})",
        f"s ∈ [{_fmt_num(m.s_min)}, {_fmt_num(m.s_max)}] m",
        f"F≤{_fmt_num(m.max_force)} N, v≤{_fmt_num(m.max_speed)} m/s",
    ]


def _terrain_core_lines(t: TerrainIR) -> list[str]:
    lines = [f"类型: {t.terrain_type}  g={_fmt_num(t.gravity)} m/s²"]
    if t.step_count is not None:
        h = t.step_rise if t.step_rise is not None else t.step_drop
        lines.append(f"{t.step_count} 级 · rise={_fmt_num(h)} m, run={_fmt_num(t.step_run)} m")
    elif t.faces is not None:
        lines.append(f"折线竖面: {len(t.faces)} 处 · levels={_fmt_num(t.levels)}")
    elif t.flat_z is not None:
        lines.append(f"平地高程 z={_fmt_num(t.flat_z)} m")
    if t.landing_run is not None:
        lines.append(f"起点 x={_fmt_num(t.first_riser_x)} m · 平台 {_fmt_num(t.landing_run)} m")
    return lines


def _solver_core_lines(s: SolverIR) -> list[str]:
    return [
        f"{s.solver_name} · stopTime={_fmt_num(s.stop_time)} s",
        f"dt={_fmt_num(s.output_interval)} s, h_max={_fmt_num(s.max_step)} s",
        f"tol={_fmt_num(s.tolerance)}",
    ]


def _part_badges_for_chassis(c: ChassisIR) -> list[BadgeSpec]:
    badges: list[BadgeSpec] = []
    if c.locked_attrs:
        badges.append(BadgeSpec(text=f"用户锁定 ×{len(c.locked_attrs)}", kind="locked", icon="lock"))
    return badges


def _part_badges_for_wheel(w: WheelGroupIR) -> list[BadgeSpec]:
    badges: list[BadgeSpec] = []
    if w.equivalent_count > 1 or w.equivalent_note:
        note = w.equivalent_note.replace("x", "×") if w.equivalent_note else f"左右等效 ×{w.equivalent_count}"
        if len(w.equivalent_members) > 1:
            note = f"{note} ({'+'.join(w.equivalent_members)})"
        badges.append(BadgeSpec(text=note, kind="equivalent", icon="equiv"))
    if w.locked_attrs:
        badges.append(BadgeSpec(text=f"用户锁定 ×{len(w.locked_attrs)}", kind="locked", icon="lock"))
    return badges


def _part_badges_for_mech(m: MechanismIR) -> list[BadgeSpec]:
    badges: list[BadgeSpec] = []
    if m.locked_attrs:
        badges.append(BadgeSpec(text=f"用户锁定 ×{len(m.locked_attrs)}", kind="locked", icon="lock"))
    return badges


def _build_general_view(ir: VehicleModelIR, typography: dict[str, float]) -> ViewGraph:
    used_part_types: set[str] = {"Chassis"}
    if ir.payload is not None:
        used_part_types.add("Payload")
    if ir.wheels:
        used_part_types.add("Wheel")
    for m in ir.mechanisms:
        used_part_types.add(m.kind)

    conn_counts: dict[str, int] = {}
    for c in ir.connections:
        conn_counts[c.joint_type] = conn_counts.get(c.joint_type, 0) + 1

    # 1. Library package container
    lib_children: list[ViewNode] = []
    for def_name, zh_name, summary_lines in LIBRARY_PART_DEF_INFO:
        s_line, e_line = _span_lines(ir.definition_spans.get(def_name), _span_lines(ir.package_spans.get("Library")))
        is_used = def_name in used_part_types
        badges = [] if is_used else [BadgeSpec(text="库预留 · 本车未用", kind="info")]
        n = ViewNode(
            id=f"def:{def_name}",
            sysml_id=f"def:{def_name}",
            kind="part_def",
            shape="rect",
            stereotype="«part def»",
            title=def_name,
            subtitle=zh_name,
            badges=badges,
            body_lines=list(summary_lines),
            style_role="library_part",
            muted=not is_used,
            start_line=s_line,
            end_line=e_line,
        )
        size_view_node(n, typography)
        lib_children.append(n)

    for def_name, zh_name, summary_lines in LIBRARY_CONN_DEF_INFO:
        s_line, e_line = _span_lines(ir.definition_spans.get(def_name), _span_lines(ir.package_spans.get("Library")))
        cnt = conn_counts.get(def_name, 0)
        badges = [BadgeSpec(text=f"本车实例 ×{cnt}", kind="info")] if cnt > 0 else [BadgeSpec(text="库预留 · 本车未用", kind="info")]
        n = ViewNode(
            id=f"def:{def_name}",
            sysml_id=f"def:{def_name}",
            kind="connection_def",
            shape="rect",
            stereotype="«connection def»",
            title=def_name,
            subtitle=zh_name,
            badges=badges,
            body_lines=list(summary_lines),
            style_role="library_conn",
            muted=(cnt == 0),
            start_line=s_line,
            end_line=e_line,
        )
        size_view_node(n, typography)
        lib_children.append(n)

    lib_s, lib_e = _span_lines(ir.package_spans.get("Library"))
    pkg_library = ViewNode(
        id="pkg:Library",
        sysml_id="pkg:Library",
        kind="package",
        shape="rect",
        stereotype="«package»",
        title="Library",
        subtitle="元件库定义层",
        children=lib_children,
        is_container=True,
        style_role="package",
        start_line=lib_s,
        end_line=lib_e,
    )
    size_view_node(pkg_library, typography)

    # 2. Vehicle package container
    veh_def_s, veh_def_e = _span_lines(ir.definition_spans.get("ClimbingVehicle"), _span_lines(ir.package_spans.get("Vehicle")))
    veh_root = ViewNode(
        id="def:ClimbingVehicle",
        sysml_id="def:ClimbingVehicle",
        kind="part_def",
        shape="rect",
        stereotype="«part def»",
        title="ClimbingVehicle",
        subtitle="整车装配定义",
        badges=[BadgeSpec(text=f"@BackendHint: {ir.backend_hint}", kind="backend")],
        body_lines=[
            f"部件: {1 + (1 if ir.payload else 0) + len(ir.wheels) + len(ir.mechanisms)} · 关节: {len(ir.connections)}",
            f"轮组: {len(ir.wheels)} · 活动机构: {len(ir.mechanisms)}",
        ],
        style_role="vehicle_def",
        start_line=veh_def_s,
        end_line=veh_def_e,
    )
    size_view_node(veh_root, typography)

    veh_children: list[ViewNode] = [veh_root]
    edges: list[ViewEdge] = []

    def _add_vehicle_part(part_node: ViewNode, type_def_name: str) -> None:
        veh_children.append(part_node)
        e_comp = ViewEdge(
            id=f"gv_comp_{part_node.id}",
            sysml_id=part_node.sysml_id,
            source="def:ClimbingVehicle",
            target=part_node.id,
            kind="composition",
            label="",
            start_line=part_node.start_line,
            end_line=part_node.end_line,
        )
        size_view_edge(e_comp, typography)
        edges.append(e_comp)

        e_type = ViewEdge(
            id=f"gv_type_{part_node.id}",
            sysml_id=part_node.sysml_id,
            source=f"def:{type_def_name}",
            target=part_node.id,
            kind="defined_by",
            label="",
            visual_reverse_arrow=True,
            dashed=True,
            start_line=part_node.start_line,
            end_line=part_node.end_line,
        )
        size_view_edge(e_type, typography)
        edges.append(e_type)

    # Chassis
    chassis_node = _build_part_usage_node(
        part_id=ir.chassis.id,
        short_name=ir.chassis.short_name,
        part_type="Chassis",
        zh_name=ir.chassis.zh_name,
        badges=_part_badges_for_chassis(ir.chassis),
        body_lines=_chassis_core_lines(ir.chassis),
        style_role="chassis",
        span=ir.chassis.span,
        typography=typography,
    )
    _add_vehicle_part(chassis_node, "Chassis")

    # Optional Payload
    if ir.payload is not None:
        payload_node = _build_part_usage_node(
            part_id=ir.payload.id,
            short_name=ir.payload.short_name,
            part_type="Payload",
            zh_name=ir.payload.zh_name,
            badges=[BadgeSpec(text=ir.payload.equivalent_note or "已并入车身质量", kind="equivalent", icon="equiv")],
            body_lines=["质量并入 chassis.bodyMass"],
            style_role="payload",
            span=ir.payload.span,
            typography=typography,
        )
        _add_vehicle_part(payload_node, "Payload")

    # Wheels
    for w in ir.wheels:
        wnode = _build_part_usage_node(
            part_id=w.id,
            short_name=w.short_name,
            part_type="Wheel",
            zh_name=w.zh_name,
            badges=_part_badges_for_wheel(w),
            body_lines=_wheel_core_lines(w),
            style_role="wheel",
            span=w.span,
            typography=typography,
        )
        _add_vehicle_part(wnode, "Wheel")

    # Mechanisms
    for m in ir.mechanisms:
        mnode = _build_part_usage_node(
            part_id=m.id,
            short_name=m.short_name,
            part_type=m.kind,
            zh_name=m.zh_name,
            badges=_part_badges_for_mech(m),
            body_lines=_mech_core_lines(m),
            style_role="mechanism",
            span=m.span,
            typography=typography,
        )
        _add_vehicle_part(mnode, m.kind)

    # Non-library custom elements (explicitly tagged "未进入物理模型", stays in SysML layer only)
    for cp in ir.custom_parts:
        cpnode = _build_part_usage_node(
            part_id=cp.id,
            short_name=cp.short_name or cp.id,
            part_type=cp.part_type,
            zh_name=cp.zh_name or cp.id,
            badges=[BadgeSpec(text=cp.note or "未进入物理模型", kind="unverified")],
            body_lines=["非库自定义元素", "仅留在 SysML 架构层"],
            style_role="payload",
            span=cp.span,
            typography=typography,
        )
        veh_children.append(cpnode)
        e_comp = ViewEdge(
            id=f"gv_comp_{cpnode.id}",
            sysml_id=cpnode.sysml_id,
            source="def:ClimbingVehicle",
            target=cpnode.id,
            kind="composition",
            label="",
            start_line=cpnode.start_line,
            end_line=cpnode.end_line,
        )
        size_view_edge(e_comp, typography)
        edges.append(e_comp)

    veh_s, veh_e = _span_lines(ir.package_spans.get("Vehicle"))
    pkg_vehicle = ViewNode(
        id="pkg:Vehicle",
        sysml_id="pkg:Vehicle",
        kind="package",
        shape="rect",
        stereotype="«package»",
        title="Vehicle",
        subtitle="整车部件用法层",
        children=veh_children,
        is_container=True,
        style_role="package",
        start_line=veh_s,
        end_line=veh_e,
    )
    size_view_node(pkg_vehicle, typography)

    # 3. Context summary nodes: Environment & Solver
    env_s, env_e = _span_lines(ir.terrain.span, _span_lines(ir.package_spans.get("Environment")))
    env_badges = (
        [BadgeSpec(text=f"用户锁定 ×{len(ir.terrain.locked_attrs)}", kind="locked", icon="lock")]
        if ir.terrain.locked_attrs
        else []
    )
    env_node = ViewNode(
        id="pkg:Environment",
        sysml_id="pkg:Environment",
        kind="environment",
        shape="rect",
        stereotype="«package»",
        title="Environment",
        subtitle="地形与环境参数",
        badges=env_badges,
        body_lines=_terrain_core_lines(ir.terrain),
        style_role="environment",
        start_line=env_s,
        end_line=env_e,
    )
    size_view_node(env_node, typography)

    sol_s, sol_e = _span_lines(ir.solver.span, _span_lines(ir.package_spans.get("Solver")))
    sol_badges = (
        [BadgeSpec(text=f"用户锁定 ×{len(ir.solver.locked_attrs)}", kind="locked", icon="lock")]
        if ir.solver.locked_attrs
        else []
    )
    solver_node = ViewNode(
        id="pkg:Solver",
        sysml_id="pkg:Solver",
        kind="solver",
        shape="rect",
        stereotype="«package»",
        title="Solver",
        subtitle="数值求解器配置",
        badges=sol_badges,
        body_lines=_solver_core_lines(ir.solver),
        style_role="solver",
        start_line=sol_s,
        end_line=sol_e,
    )
    size_view_node(solver_node, typography)

    for ctx_node in (env_node, solver_node):
        e_ctx = ViewEdge(
            id=f"gv_uses_{ctx_node.id}",
            sysml_id=ctx_node.sysml_id,
            source="def:ClimbingVehicle",
            target=ctx_node.id,
            kind="uses",
            label="«uses»",
            dashed=True,
            start_line=ctx_node.start_line,
            end_line=ctx_node.end_line,
        )
        size_view_edge(e_ctx, typography)
        edges.append(e_ctx)

    return ViewGraph(
        view_name="GeneralView",
        title="GeneralView · 架构定义",
        frame_label=f"gv [package] {ir.package_name}",
        direction="DOWN",
        nodes=[pkg_library, pkg_vehicle, env_node, solver_node],
        edges=edges,
    )


def _build_interconnection_view(ir: VehicleModelIR, typography: dict[str, float]) -> ViewGraph:
    # Determine port side cleanly from connection direction: source -> EAST, target -> WEST
    port_sides: dict[tuple[str, str], str] = {}
    ordered_ports: dict[str, list[str]] = {ir.chassis.id: list(ir.chassis.ports)}
    if ir.payload is not None:
        ordered_ports[ir.payload.id] = ["base"]
    for w in ir.wheels:
        ordered_ports[w.id] = ["hub"]
    for m in ir.mechanisms:
        ordered_ports[m.id] = ["base", "tip"]

    for conn in ir.connections:
        port_sides[(conn.source_part, conn.source_port)] = "EAST"
        port_sides[(conn.target_part, conn.target_port)] = "WEST"
        if conn.source_part in ordered_ports and conn.source_port not in ordered_ports[conn.source_part]:
            ordered_ports[conn.source_part].append(conn.source_port)
        if conn.target_part in ordered_ports and conn.target_port not in ordered_ports[conn.target_part]:
            ordered_ports[conn.target_part].append(conn.target_port)

    def _make_ports(part_id: str, span: SourceSpan | None) -> list[PortSpec]:
        s_line, e_line = _span_lines(span)
        out: list[PortSpec] = []
        for pname in ordered_ports.get(part_id, []):
            default_side = "EAST" if (part_id == ir.chassis.id or pname == "tip") else "WEST"
            side = port_sides.get((part_id, pname), default_side)
            out.append(
                PortSpec(
                    id=f"port:{part_id}.{pname}",
                    sysml_id=f"port:{part_id}.{pname}",
                    name=pname,
                    port_type="MountPort",
                    side=side,
                    start_line=s_line,
                    end_line=e_line,
                    width=10.0,
                    height=10.0,
                )
            )
        return out

    nodes: list[ViewNode] = []
    # Chassis
    nodes.append(
        _build_part_usage_node(
            part_id=ir.chassis.id,
            short_name=ir.chassis.short_name,
            part_type="Chassis",
            zh_name=ir.chassis.zh_name,
            badges=_part_badges_for_chassis(ir.chassis),
            body_lines=_chassis_core_lines(ir.chassis),
            style_role="chassis",
            span=ir.chassis.span,
            ports=_make_ports(ir.chassis.id, ir.chassis.span),
            typography=typography,
            min_port_spacing=28.0,
        )
    )

    if ir.payload is not None:
        nodes.append(
            _build_part_usage_node(
                part_id=ir.payload.id,
                short_name=ir.payload.short_name,
                part_type="Payload",
                zh_name=ir.payload.zh_name,
                badges=[BadgeSpec(text=ir.payload.equivalent_note or "已并入车身质量", kind="equivalent", icon="equiv")],
                body_lines=["质量并入 chassis.bodyMass"],
                style_role="payload",
                span=ir.payload.span,
                ports=_make_ports(ir.payload.id, ir.payload.span),
                typography=typography,
                min_port_spacing=28.0,
            )
        )

    for w in ir.wheels:
        nodes.append(
            _build_part_usage_node(
                part_id=w.id,
                short_name=w.short_name,
                part_type="Wheel",
                zh_name=w.zh_name,
                badges=_part_badges_for_wheel(w),
                body_lines=_wheel_core_lines(w),
                style_role="wheel",
                span=w.span,
                ports=_make_ports(w.id, w.span),
                typography=typography,
                min_port_spacing=28.0,
            )
        )

    for m in ir.mechanisms:
        nodes.append(
            _build_part_usage_node(
                part_id=m.id,
                short_name=m.short_name,
                part_type=m.kind,
                zh_name=m.zh_name,
                badges=_part_badges_for_mech(m),
                body_lines=_mech_core_lines(m),
                style_role="mechanism",
                span=m.span,
                ports=_make_ports(m.id, m.span),
                typography=typography,
                min_port_spacing=28.0,
            )
        )

    joint_kind_map = {
        "RevoluteJoint": "revolute",
        "PrismaticJoint": "prismatic",
        "FixedJoint": "fixed",
    }
    edges: list[ViewEdge] = []
    for conn in ir.connections:
        cs, ce = _span_lines(conn.span)
        edge = ViewEdge(
            id=f"conn:{conn.short_name}",
            sysml_id=f"conn:{conn.short_name}",
            source=f"port:{conn.source_part}.{conn.source_port}",
            target=f"port:{conn.target_part}.{conn.target_port}",
            kind=joint_kind_map.get(conn.joint_type, "revolute"),
            label=_joint_drive_summary(conn, ir),
            dashed=False,
            start_line=cs,
            end_line=ce,
        )
        size_view_edge(edge, typography)
        edges.append(edge)

    return ViewGraph(
        view_name="InterconnectionView",
        title="InterconnectionView · 端口互联",
        frame_label=f"ibd [part def] {ir.package_name}::ClimbingVehicle",
        direction="RIGHT",
        nodes=nodes,
        edges=edges,
    )


def _build_requirement_view(
    ir: VehicleModelIR,
    audit: SpecAudit | None,
    typography: dict[str, float],
    judge_overlay: Any | None = None,
) -> ViewGraph:
    nodes: list[ViewNode] = []
    edges: list[ViewEdge] = []

    req_by_usage = {r.usage_name: r for r in ir.requirements}

    # 1. Verification case nodes (top layer)
    for verif in ir.verifications:
        vs, ve = _span_lines(verif.span, _span_lines(ir.package_spans.get("Requirements")))
        vnode = ViewNode(
            id=f"verif:{verif.def_name}",
            sysml_id=f"verif:{verif.def_name}",
            kind="verification",
            shape="rect",
            stereotype="«verification def»",
            title=verif.def_name,
            subtitle="仿真轨迹与可信度自动判读",
            badges=[BadgeSpec(text=f"验证需求 ×{len(verif.verified_reqs)}", kind="verified", icon="check")],
            body_lines=[
                f"subject {verif.subject_name} : {verif.subject_type}",
                "verify: " + ", ".join(verif.verified_reqs[:3]) + (" ..." if len(verif.verified_reqs) > 3 else ""),
            ],
            style_role="verification",
            start_line=vs,
            end_line=ve,
        )
        size_view_node(vnode, typography)
        nodes.append(vnode)

    # 2. Requirement nodes (middle layer)
    locked_req_keys = set(audit.locked_keys.keys()) if audit else set()
    judge_map = judge_overlay.by_short_name if judge_overlay is not None and hasattr(judge_overlay, "by_short_name") else {}
    for req in ir.requirements:
        rs, re_ = _span_lines(req.span, _span_lines(ir.package_spans.get("Requirements")))
        jres = judge_map.get(req.short_name)
        badges: list[BadgeSpec] = []
        if jres is not None:
            icon = "check" if jres.status == "PASS" else None
            badges.append(BadgeSpec(text=jres.badge_text, kind=jres.badge_kind, icon=icon))
        elif req.auto_verifiable:
            badges.append(BadgeSpec(text="自动验证", kind="verified", icon="check"))
        else:
            badges.append(BadgeSpec(text="未自动验证", kind="unverified"))
        if not math.isclose(req.judge_unit_scale, 1.0, rel_tol=1e-12):
            badges.append(BadgeSpec(text=f"unitScale ×{_fmt_num(req.judge_unit_scale)}", kind="unit_scale"))
        if req.short_name in locked_req_keys or req.locked_attrs:
            badges.append(BadgeSpec(text="用户锁定", kind="locked", icon="lock"))

        body_lines: list[str] = []
        # Qualitative doc wrapped to compact width (~240px)
        body_lines.extend(wrap_text(req.doc, 240.0, typography["font_size_body"], typography=typography))
        if req.constraint_expr:
            body_lines.append(f"约束: {req.constraint_expr}")
        else:
            body_lines.append("约束: 过程判定 (无标量阈值)")
        if req.extra_params:
            ep_str = ", ".join(f"{k}={_fmt_num(v)}" for k, v in req.extra_params.items())
            body_lines.extend(wrap_text(f"判据线: {ep_str}", 240.0, typography["font_size_body"], typography=typography))
        if req.judge_metric_key:
            body_lines.extend(
                wrap_text(f"judge: {req.judge_metric_key}", 240.0, typography["font_size_body"], typography=typography)
            )
        if jres is not None and jres.measured_display:
            body_lines.extend(
                wrap_text(f"实测: {jres.measured_display}", 240.0, typography["font_size_body"], typography=typography)
            )

        rnode = ViewNode(
            id=f"req:{req.short_name}",
            sysml_id=f"req:{req.short_name}",
            kind="requirement",
            shape="rect",
            stereotype="«requirement»",
            title=f"<{req.short_name}> {req.def_name}",
            subtitle=f"usage: {req.usage_name}",
            badges=badges,
            body_lines=body_lines,
            style_role="requirement",
            start_line=rs,
            end_line=re_,
        )
        size_view_node(rnode, typography)
        nodes.append(rnode)

    # 3. Subject system node (bottom layer)
    veh_s, veh_e = _span_lines(ir.definition_spans.get("ClimbingVehicle"), _span_lines(ir.package_spans.get("Vehicle")))
    subj_node = ViewNode(
        id="def:ClimbingVehicle",
        sysml_id="def:ClimbingVehicle",
        kind="part_usage",
        shape="round_rect",
        stereotype="«part»",
        title="vehicle : ClimbingVehicle",
        subtitle=f"被验整车系统 ({ir.package_name})",
        badges=[BadgeSpec(text=f"@BackendHint: {ir.backend_hint}", kind="backend")],
        body_lines=[
            f"轮组: {len(ir.wheels)} · 活动机构: {len(ir.mechanisms)} · 连接: {len(ir.connections)}",
            f"地形: {ir.terrain.terrain_type} · 求解器: {ir.solver.solver_name}",
        ],
        style_role="vehicle_def",
        start_line=veh_s,
        end_line=veh_e,
    )
    size_view_node(subj_node, typography)
    nodes.append(subj_node)

    # 4. Edges: verify (top -> mid) and satisfy (mid -> bottom, arrow pointing UP to requirement)
    for verif in ir.verifications:
        vs, ve = _span_lines(verif.span)
        for usage_name in verif.verified_reqs:
            req = req_by_usage.get(usage_name)
            if req is None:
                continue
            e_ver = ViewEdge(
                id=f"rv_verify_{verif.def_name}_{req.short_name}",
                sysml_id=f"verif:{verif.def_name}",
                source=f"verif:{verif.def_name}",
                target=f"req:{req.short_name}",
                kind="verify",
                label="«verify»",
                dashed=True,
                start_line=vs,
                end_line=ve,
            )
            size_view_edge(e_ver, typography)
            edges.append(e_ver)

    for req in ir.requirements:
        ss, se = _span_lines(req.satisfy_span, _span_lines(req.span))
        e_sat = ViewEdge(
            id=f"rv_satisfy_{req.short_name}",
            sysml_id=f"req:{req.short_name}",
            source=f"req:{req.short_name}",
            target="def:ClimbingVehicle",
            kind="satisfy",
            label="«satisfy»",
            visual_reverse_arrow=True,
            dashed=True,
            start_line=ss,
            end_line=se,
        )
        size_view_edge(e_sat, typography)
        edges.append(e_sat)

    return ViewGraph(
        view_name="RequirementView",
        title="RequirementView · 需求与验证",
        frame_label=f"req [package] {ir.package_name}::Requirements",
        direction="DOWN",
        nodes=nodes,
        edges=edges,
    )


def _build_browser_view(ir: VehicleModelIR) -> BrowserNode:
    root_s, root_e = _span_lines(ir.package_spans.get("root"))

    # Library subtree
    lib_s, lib_e = _span_lines(ir.package_spans.get("Library"))
    lib_children: list[BrowserNode] = []
    mp_s, mp_e = _span_lines(ir.definition_spans.get("MountPort"), (lib_s, lib_e))
    lib_children.append(BrowserNode("def:MountPort", "MountPort", "安装端口定义", "port_def", [], mp_s, mp_e))
    for mname, mzh in (
        ("Locked", "用户锁定元数据"),
        ("Equivalent", "等效合并元数据"),
        ("BackendHint", "物理后端提示"),
        ("JudgeBinding", "判读指标绑定"),
    ):
        ms, me = _span_lines(ir.definition_spans.get(mname), (lib_s, lib_e))
        lib_children.append(BrowserNode(f"def:{mname}", f"@{mname}", mzh, "metadata_def", [], ms, me))
    for pname, pzh, _ in LIBRARY_PART_DEF_INFO:
        ps, pe = _span_lines(ir.definition_spans.get(pname), (lib_s, lib_e))
        lib_children.append(BrowserNode(f"def:{pname}", pname, pzh, "part_def", [], ps, pe))
    for cname, czh, _ in LIBRARY_CONN_DEF_INFO:
        cs, ce = _span_lines(ir.definition_spans.get(cname), (lib_s, lib_e))
        lib_children.append(BrowserNode(f"def:{cname}", cname, czh, "connection_def", [], cs, ce))
    pkg_lib = BrowserNode("pkg:Library", "Library", "元件库层", "package", [], lib_s, lib_e, lib_children)

    # Environment subtree
    env_s, env_e = _span_lines(ir.terrain.span, _span_lines(ir.package_spans.get("Environment")))
    env_children: list[BrowserNode] = []
    for aname, aspan in ir.terrain.attr_spans.items():
        as_, ae_ = _span_lines(aspan.attr_span, (env_s, env_e))
        zh = ATTR_META.get(aname, (aname, ""))[0]
        badges = ["🔒"] if aspan.locked else []
        env_children.append(BrowserNode(f"attr:environment.{aname}", aname, zh, "attribute", badges, as_, ae_))
    pkg_env = BrowserNode("pkg:Environment", "Environment", f"环境与地形 ({ir.terrain.terrain_type})", "package", [], env_s, env_e, env_children)

    # Solver subtree
    sol_s, sol_e = _span_lines(ir.solver.span, _span_lines(ir.package_spans.get("Solver")))
    sol_children: list[BrowserNode] = []
    for aname, aspan in ir.solver.attr_spans.items():
        as_, ae_ = _span_lines(aspan.attr_span, (sol_s, sol_e))
        zh = ATTR_META.get(aname, (aname, ""))[0]
        badges = ["🔒"] if aspan.locked else []
        sol_children.append(BrowserNode(f"attr:solver.{aname}", aname, zh, "attribute", badges, as_, ae_))
    pkg_sol = BrowserNode("pkg:Solver", "Solver", f"求解器 ({ir.solver.solver_name})", "package", [], sol_s, sol_e, sol_children)

    # Vehicle subtree
    veh_s, veh_e = _span_lines(ir.package_spans.get("Vehicle"))
    cv_s, cv_e = _span_lines(ir.definition_spans.get("ClimbingVehicle"), (veh_s, veh_e))
    cv_children: list[BrowserNode] = []

    # Chassis node + ports
    ch_s, ch_e = _span_lines(ir.chassis.span, (cv_s, cv_e))
    ch_kids = [
        BrowserNode(f"port:{ir.chassis.id}.{pn}", f"port {pn}", "安装端口", "port", [], ch_s, ch_e)
        for pn in ir.chassis.ports
    ]
    ch_badges = [f"🔒×{len(ir.chassis.locked_attrs)}"] if ir.chassis.locked_attrs else []
    cv_children.append(
        BrowserNode(
            f"part:{ir.chassis.id}",
            f"<{ir.chassis.short_name}> {ir.chassis.id} : Chassis",
            ir.chassis.zh_name,
            "part_usage",
            ch_badges,
            ch_s,
            ch_e,
            ch_kids,
        )
    )

    if ir.payload is not None:
        pl_s, pl_e = _span_lines(ir.payload.span, (cv_s, cv_e))
        cv_children.append(
            BrowserNode(
                f"part:{ir.payload.id}",
                f"<{ir.payload.short_name}> {ir.payload.id} : Payload",
                ir.payload.zh_name,
                "part_usage",
                [ir.payload.equivalent_note or "已并入车身质量"],
                pl_s,
                pl_e,
                [BrowserNode(f"port:{ir.payload.id}.base", "port base", "安装端口", "port", [], pl_s, pl_e)],
            )
        )

    for w in ir.wheels:
        ws, we = _span_lines(w.span, (cv_s, cv_e))
        wb: list[str] = []
        if w.equivalent_count > 1:
            wb.append(f"×{w.equivalent_count}")
        if w.locked_attrs:
            wb.append(f"🔒×{len(w.locked_attrs)}")
        cv_children.append(
            BrowserNode(
                f"part:{w.id}",
                f"<{w.short_name}> {w.id} : Wheel",
                w.zh_name,
                "part_usage",
                wb,
                ws,
                we,
                [BrowserNode(f"port:{w.id}.hub", "port hub", "轮毂端口", "port", [], ws, we)],
            )
        )

    for m in ir.mechanisms:
        ms, me = _span_lines(m.span, (cv_s, cv_e))
        mb = [f"🔒×{len(m.locked_attrs)}"] if m.locked_attrs else []
        cv_children.append(
            BrowserNode(
                f"part:{m.id}",
                f"<{m.short_name}> {m.id} : {m.kind}",
                m.zh_name,
                "part_usage",
                mb,
                ms,
                me,
                [
                    BrowserNode(f"port:{m.id}.base", "port base", "基座端口", "port", [], ms, me),
                    BrowserNode(f"port:{m.id}.tip", "port tip", "末端端口", "port", [], ms, me),
                ],
            )
        )

    for cp in ir.custom_parts:
        cps, cpe = _span_lines(cp.span, (cv_s, cv_e))
        cv_children.append(
            BrowserNode(
                f"part:{cp.id}",
                f"<{cp.short_name or cp.id}> {cp.id} : {cp.part_type}",
                cp.zh_name or cp.id,
                "custom_part",
                [cp.note or "未进入物理模型"],
                cps,
                cpe,
            )
        )

    for conn in ir.connections:
        cs, ce = _span_lines(conn.span, (cv_s, cv_e))
        cb = [f"合并:{'+'.join(conn.merged_members)}"] if len(conn.merged_members) > 1 else []
        cv_children.append(
            BrowserNode(
                f"conn:{conn.short_name}",
                f"<{conn.short_name}> {conn.id} : {conn.joint_type}",
                f"{conn.source_part}.{conn.source_port} → {conn.target_part}.{conn.target_port}",
                "connection",
                cb,
                cs,
                ce,
            )
        )

    cv_node = BrowserNode(
        "def:ClimbingVehicle",
        "ClimbingVehicle",
        f"整车装配 ({ir.backend_hint})",
        "part_def",
        [ir.backend_hint],
        cv_s,
        cv_e,
        cv_children,
    )
    pkg_veh = BrowserNode("pkg:Vehicle", "Vehicle", "整车层", "package", [], veh_s, veh_e, [cv_node])

    # Requirements subtree
    req_pkg_s, req_pkg_e = _span_lines(ir.package_spans.get("Requirements"))
    req_children: list[BrowserNode] = []
    for req in ir.requirements:
        rs, re_ = _span_lines(req.span, (req_pkg_s, req_pkg_e))
        rb = ["自动验证" if req.auto_verifiable else "未自动验证"]
        if not math.isclose(req.judge_unit_scale, 1.0, rel_tol=1e-12):
            rb.append(f"×{_fmt_num(req.judge_unit_scale)}")
        req_children.append(
            BrowserNode(
                f"req:{req.short_name}",
                f"<{req.short_name}> {req.def_name}",
                req.usage_name,
                "requirement",
                rb,
                rs,
                re_,
            )
        )
    for verif in ir.verifications:
        vs, ve = _span_lines(verif.span, (req_pkg_s, req_pkg_e))
        req_children.append(
            BrowserNode(
                f"verif:{verif.def_name}",
                verif.def_name,
                "仿真判读验证用例",
                "verification",
                [f"verify ×{len(verif.verified_reqs)}"],
                vs,
                ve,
            )
        )
    pkg_req = BrowserNode("pkg:Requirements", "Requirements", "需求与验证层", "package", [], req_pkg_s, req_pkg_e, req_children)

    return BrowserNode(
        "pkg:root",
        ir.package_name,
        ir.doc or "整车系统模型",
        "package",
        [ir.backend_hint, ir.mode],
        root_s,
        root_e,
        [pkg_lib, pkg_env, pkg_sol, pkg_veh, pkg_req],
    )


def _build_grid_view(ir: VehicleModelIR, audit: SpecAudit | None, judge_overlay: Any | None = None) -> GridViewData:
    field_sources = _index_field_sources(audit)
    params: list[GridParamRow] = []

    def _add_param(
        *,
        owner_id: str,
        group: str,
        owner_short: str,
        owner_name: str,
        attr_name: str,
        attr_prefix: str,
        value: Any,
        value_mode: str,
        formula_expr: str,
        locked_map: dict[str, str],
        attr_spans: dict[str, ScalarAttrSpan],
        fallback_span: SourceSpan | None,
        equiv_badge: str = "",
        extra_value_note: str = "",
        extra_basis: str = "",
    ) -> None:
        attr_path = f"{attr_prefix}.{attr_name}"
        zh_label, unit = ATTR_META.get(attr_name, (attr_name, ""))
        aspan_rec = attr_spans.get(attr_name)
        is_locked = (attr_name in locked_map) or (bool(aspan_rec and aspan_rec.locked)) or (
            audit is not None and attr_path in audit.locked_keys
        )
        lock_src = locked_map.get(attr_name) or (aspan_rec.lock_source if aspan_rec and aspan_rec.lock_source else ("user" if is_locked else ""))
        s_line, e_line = _span_lines(aspan_rec.attr_span if aspan_rec else None, _span_lines(fallback_span))
        src_cat, basis, sfields = _resolve_attr_audit(
            attr_path,
            attr_name,
            is_locked,
            audit,
            field_sources,
            is_default=(value_mode == "库默认"),
            is_formula=(value_mode == "公式值"),
        )
        if extra_basis:
            basis = f"{basis}；{extra_basis}" if basis else extra_basis
        val_txt = _fmt_num(value)
        if extra_value_note:
            val_txt = f"{val_txt} ({extra_value_note})"
        params.append(
            GridParamRow(
                sysml_id=f"attr:{attr_path}",
                owner_id=owner_id,
                group=group,
                owner_short=owner_short,
                owner_name=owner_name,
                attr_name=attr_name,
                attr_path=attr_path,
                zh_label=zh_label,
                value_text=val_txt,
                unit=unit,
                value_mode=value_mode,
                formula_expr=formula_expr,
                locked=is_locked,
                lock_source=lock_src,
                sheet_fields=sfields,
                equivalent_badge=equiv_badge,
                source_category=src_cat,
                basis_note=basis,
                start_line=s_line,
                end_line=e_line,
            )
        )

    # 1. Chassis parameters
    c = ir.chassis
    c_owner_name = f"{c.id} · {c.zh_name}"
    c_equiv = f"含载荷 {ir.payload.short_name}" if ir.payload else ""
    chassis_fields = [
        ("bodyMass", c.body_mass),
        ("pitchInertia", c.pitch_inertia),
        ("initialBodyX", c.initial_body_x),
        ("initialBodyZ", c.initial_body_z),
        ("initialPitch", c.initial_pitch),
        ("initialVx", c.initial_vx),
        ("initialVz", c.initial_vz),
        ("initialPitchRate", c.initial_pitch_rate),
        ("bodyDamping", c.body_damping),
        ("pitchDamping", c.pitch_damping),
        ("speedTarget", c.speed_target),
        ("speedScale", c.speed_scale),
    ]
    for aname, val in chassis_fields:
        if val is None:
            continue
        in_sysml = aname in c.attr_spans
        mode = "直接值" if in_sysml else "库默认"
        _add_param(
            owner_id=f"part:{c.id}",
            group="车架 Chassis",
            owner_short=c.short_name,
            owner_name=c_owner_name,
            attr_name=aname,
            attr_prefix=c.id,
            value=val,
            value_mode=mode,
            formula_expr="",
            locked_map=c.locked_attrs,
            attr_spans=c.attr_spans,
            fallback_span=c.span,
            equiv_badge=c_equiv if aname == "bodyMass" else "",
        )

    # 2. Wheel groups
    for w in ir.wheels:
        w_owner_name = f"{w.id} · {w.zh_name}"
        w_equiv = w.equivalent_note.replace("x", "×") if w.equivalent_note else ""
        if len(w.equivalent_members) > 1:
            w_equiv = f"{w_equiv} ({'+'.join(w.equivalent_members)})".strip()
        wa = audit.wheel_audit.get(w.short_name, {}) if audit else {}
        per_wheel_deriv = wa.get("per_wheel_torque_derivation", {}) if isinstance(wa, dict) else {}

        wheel_fields = [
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
        ]
        for aname, val in wheel_fields:
            if aname == "wheelInertia":
                if w.wheel_inertia_overridden:
                    mode = "覆写值"
                    formula = f"覆写默认公式 {w.wheel_inertia_expr}"
                else:
                    mode = "公式值"
                    formula = w.wheel_inertia_expr or DEFAULT_WHEEL_INERTIA_EXPR
            else:
                mode = "直接值" if aname in w.attr_spans else "库默认"
                formula = ""
            extra_val = ""
            extra_basis = ""
            if aname == "torqueLimit" and w.equivalent_count > 1 and w.driven:
                per_w = w.torque_limit / float(w.equivalent_count)
                extra_val = f"单轮推算 {_fmt_num(per_w)} N·m/轮"
                if per_wheel_deriv:
                    extra_basis = (
                        f"单轮口径({per_wheel_deriv.get('source_category', 'AI 推算')}): "
                        f"{per_wheel_deriv.get('formula', 'torqueLimit / equivalent_count')}"
                    )
            _add_param(
                owner_id=f"part:{w.id}",
                group="轮组 Wheel",
                owner_short=w.short_name,
                owner_name=w_owner_name,
                attr_name=aname,
                attr_prefix=w.id,
                value=val,
                value_mode=mode,
                formula_expr=formula,
                locked_map=w.locked_attrs,
                attr_spans=w.attr_spans,
                fallback_span=w.span,
                equiv_badge=w_equiv,
                extra_value_note=extra_val,
                extra_basis=extra_basis,
            )

    # 3. Active mechanisms
    for m in ir.mechanisms:
        m_owner_name = f"{m.id} · {m.zh_name}"
        if m.kind == "SwingArm":
            m_fields = [
                ("dx", m.dx), ("dz", m.dz), ("armDx", m.arm_dx), ("armDz", m.arm_dz),
                ("phiMinDeg", m.phi_min_deg), ("phiMaxDeg", m.phi_max_deg), ("phiInitDeg", m.phi_init_deg),
                ("wInit", m.w_init), ("armMass", m.arm_mass), ("armInertia", m.arm_inertia),
                ("armCmDx", m.arm_cm_dx), ("armCmDz", m.arm_cm_dz),
                ("maxTorque", m.max_torque), ("maxOmega", m.max_omega),
                ("kp", m.kp), ("kw", m.kw), ("jointDamping", m.joint_damping),
                ("stopStiffness", m.stop_stiffness), ("stopDamping", m.stop_damping),
            ]
        else:
            m_fields = [
                ("dx", m.dx), ("dz", m.dz), ("axisX", m.axis_x), ("axisZ", m.axis_z),
                ("sMin", m.s_min), ("sMax", m.s_max), ("sInit", m.s_init), ("vInit", m.v_init),
                ("sliderMass", m.slider_mass), ("sliderInertia", m.slider_inertia),
                ("sliderCmX", m.slider_cm_x), ("sliderCmZ", m.slider_cm_z),
                ("maxForce", m.max_force), ("maxSpeed", m.max_speed),
                ("kp", m.kp), ("kv", m.kv), ("jointDamping", m.joint_damping),
                ("stopStiffness", m.stop_stiffness), ("stopDamping", m.stop_damping),
            ]
        for aname, val in m_fields:
            if val is None:
                continue
            formula = ""
            if m.kind == "SwingArm" and aname == "armCmDx":
                mode = "覆写值" if m.arm_cm_dx_overridden else "公式值"
                formula = "覆写 0.5 * armDx" if m.arm_cm_dx_overridden else "0.5 * armDx"
            elif m.kind == "SwingArm" and aname == "armCmDz":
                mode = "覆写值" if m.arm_cm_dz_overridden else "公式值"
                formula = "覆写 0.5 * armDz" if m.arm_cm_dz_overridden else "0.5 * armDz"
            else:
                mode = "直接值" if aname in m.attr_spans else "库默认"
            _add_param(
                owner_id=f"part:{m.id}",
                group=f"机构 {m.kind}",
                owner_short=m.short_name,
                owner_name=m_owner_name,
                attr_name=aname,
                attr_prefix=m.id,
                value=val,
                value_mode=mode,
                formula_expr=formula,
                locked_map=m.locked_attrs,
                attr_spans=m.attr_spans,
                fallback_span=m.span,
            )

    # 4. Environment parameters
    t = ir.terrain
    env_fields = [
        ("gravity", t.gravity), ("terrainType", t.terrain_type), ("stepCount", t.step_count),
        ("stepRise", t.step_rise), ("stepRun", t.step_run), ("stepDrop", t.step_drop),
        ("firstRiserX", t.first_riser_x), ("firstDropX", t.first_drop_x), ("landingRun", t.landing_run),
        ("rises", t.rises), ("drops", t.drops), ("gaps", t.gaps),
        ("upRises", t.up_rises), ("upGaps", t.up_gaps), ("downDrops", t.down_drops), ("downGaps", t.down_gaps),
        ("faces", t.faces), ("levels", t.levels), ("flatZ", t.flat_z),
        ("lastRise19", t.last_rise_19), ("lastRise20", t.last_rise_20),
        ("gap19", t.gap_19), ("gap20", t.gap_20), ("downEntryX", t.down_entry_x),
    ]
    for aname, val in env_fields:
        if val is None:
            continue
        _add_param(
            owner_id="pkg:Environment",
            group="环境 Environment",
            owner_short="Env",
            owner_name="Environment · 地形与环境",
            attr_name=aname,
            attr_prefix="environment",
            value=val,
            value_mode="直接值" if aname in t.attr_spans else "库默认",
            formula_expr="",
            locked_map=t.locked_attrs,
            attr_spans=t.attr_spans,
            fallback_span=t.span,
        )

    # 5. Solver parameters
    s = ir.solver
    for aname, val in (
        ("solverName", s.solver_name),
        ("stopTime", s.stop_time),
        ("outputInterval", s.output_interval),
        ("maxStep", s.max_step),
        ("tolerance", s.tolerance),
    ):
        _add_param(
            owner_id="pkg:Solver",
            group="求解器 Solver",
            owner_short="Solver",
            owner_name="Solver · 数值求解器",
            attr_name=aname,
            attr_prefix="solver",
            value=val,
            value_mode="直接值" if aname in s.attr_spans else "库默认",
            formula_expr="",
            locked_map=s.locked_attrs,
            attr_spans=s.attr_spans,
            fallback_span=s.span,
        )

    # 6. Extra mission requirement parameters (e.g. Asym2 upExitX / downExitX / exitBaselineX)
    for req in ir.requirements:
        for pk, pv in req.extra_params.items():
            _add_param(
                owner_id=f"req:{req.short_name}",
                group="需求判据 Requirements",
                owner_short=req.short_name,
                owner_name=f"{req.short_name} · {req.def_name}",
                attr_name=pk,
                attr_prefix=req.short_name,
                value=pv,
                value_mode="直接值",
                formula_expr="",
                locked_map=req.locked_attrs,
                attr_spans=req.attr_spans,
                fallback_span=req.span,
            )

    # Requirements verification traceability matrix
    verif_by_req_usage: dict[str, list[str]] = {}
    for v in ir.verifications:
        for u in v.verified_reqs:
            verif_by_req_usage.setdefault(u, []).append(v.def_name)

    locked_req_keys = set(audit.locked_keys.keys()) if audit else set()
    judge_map = judge_overlay.by_short_name if judge_overlay is not None and hasattr(judge_overlay, "by_short_name") else {}
    req_rows: list[GridRequirementRow] = []
    for req in ir.requirements:
        rs, re_ = _span_lines(req.span)
        jres = judge_map.get(req.short_name)
        if math.isclose(req.judge_unit_scale, 0.001, rel_tol=1e-9):
            scale_note = "×0.001 (mm → m)"
        elif math.isclose(req.judge_unit_scale, 1.0, rel_tol=1e-9):
            scale_note = "×1.0 (SI 直接)"
        else:
            scale_note = f"×{_fmt_num(req.judge_unit_scale)}"
        ep_txt = ", ".join(f"{k}={_fmt_num(v)}" for k, v in req.extra_params.items())
        if jres is not None:
            v_status = jres.status_label
            m_val = jres.measured_display
            j_detail = jres.detail
        else:
            v_status = "待仿真回显 (M2)" if req.auto_verifiable else "未自动验证"
            m_val = ""
            j_detail = ""
        req_rows.append(
            GridRequirementRow(
                sysml_id=f"req:{req.short_name}",
                short_name=req.short_name,
                def_name=req.def_name,
                usage_name=req.usage_name,
                doc=req.doc,
                constraint_expr=req.constraint_expr or "过程判定 (轨迹判读)",
                extra_params_text=ep_txt,
                judge_metric_key=req.judge_metric_key,
                judge_unit_scale=req.judge_unit_scale,
                unit_scale_note=scale_note,
                auto_verifiable=req.auto_verifiable,
                satisfied_by=f"{req.subject_name} : {req.subject_type}",
                verified_by=", ".join(verif_by_req_usage.get(req.usage_name, [])) or "未绑定",
                locked=(req.short_name in locked_req_keys),
                verify_status=v_status,
                start_line=rs,
                end_line=re_,
                measured_value=m_val,
                judge_detail=j_detail,
            )
        )

    summary = {
        "total_params": len(params),
        "locked_params": sum(1 for p in params if p.locked),
        "formula_params": sum(1 for p in params if p.value_mode == "公式值"),
        "override_params": sum(1 for p in params if p.value_mode == "覆写值"),
        "total_requirements": len(req_rows),
        "auto_verifiable_requirements": sum(1 for r in req_rows if r.auto_verifiable),
    }
    return GridViewData(parameters=params, requirements=req_rows, summary=summary)


def _build_elements_index(
    ir: VehicleModelIR,
    audit: SpecAudit | None,
    grid: GridViewData,
    gv: ViewGraph,
    iv: ViewGraph,
    rv: ViewGraph,
) -> dict[str, dict[str, Any]]:
    """Build rich element dictionary keyed by canonical ``sysml_id`` for HTML details & reverse sync."""
    views_of_id: dict[str, list[str]] = {}

    def _register_view(vg: ViewGraph) -> None:
        def _walk(nodes: list[ViewNode]) -> None:
            for n in nodes:
                views_of_id.setdefault(n.sysml_id, [])
                if vg.view_name not in views_of_id[n.sysml_id]:
                    views_of_id[n.sysml_id].append(vg.view_name)
                for p in n.ports:
                    views_of_id.setdefault(p.sysml_id, [])
                    if vg.view_name not in views_of_id[p.sysml_id]:
                        views_of_id[p.sysml_id].append(vg.view_name)
                _walk(n.children)

        _walk(vg.nodes)
        for e in vg.edges:
            views_of_id.setdefault(e.sysml_id, [])
            if vg.view_name not in views_of_id[e.sysml_id]:
                views_of_id[e.sysml_id].append(vg.view_name)

    _register_view(gv)
    _register_view(iv)
    _register_view(rv)

    params_by_owner: dict[str, list[dict[str, Any]]] = {}
    for row in grid.parameters:
        params_by_owner.setdefault(row.owner_id, []).append(row.to_dict())

    index: dict[str, dict[str, Any]] = {}

    def _put(
        sysml_id: str,
        *,
        short_name: str,
        en_name: str,
        zh_name: str,
        stereotype: str,
        kind: str,
        start_line: int,
        end_line: int,
        doc: str = "",
        badges: list[dict[str, str]] | None = None,
        attributes: list[dict[str, Any]] | None = None,
        audit_notes: list[dict[str, str]] | None = None,
    ) -> None:
        index[sysml_id] = {
            "sysml_id": sysml_id,
            "short_name": short_name,
            "en_name": en_name,
            "zh_name": zh_name,
            "stereotype": stereotype,
            "kind": kind,
            "start_line": start_line,
            "end_line": end_line,
            "views": views_of_id.get(sysml_id, []),
            "doc": doc,
            "badges": badges or [],
            "attributes": attributes or [],
            "audit_notes": audit_notes or [],
        }

    # Packages
    root_s, root_e = _span_lines(ir.package_spans.get("root"))
    root_notes: list[dict[str, str]] = []
    if audit:
        if audit.provenance.get("project"):
            root_notes.append({"label": "项目来源", "value": f"{audit.provenance.get('project')} ({audit.provenance.get('source', '')})"})
        if audit.modeling_basis.get("inertia_basis"):
            root_notes.append({"label": "惯量口径", "value": str(audit.modeling_basis["inertia_basis"])})
        if audit.narrative.get("task_summary"):
            root_notes.append({"label": "任务摘要", "value": str(audit.narrative["task_summary"])})
    _put(
        "pkg:root",
        short_name="ROOT",
        en_name=ir.package_name,
        zh_name=ir.doc or "整车系统模型",
        stereotype="«package»",
        kind="package",
        start_line=root_s,
        end_line=root_e,
        doc=ir.doc,
        badges=[{"text": ir.backend_hint, "kind": "backend"}, {"text": ir.mode, "kind": "info"}],
        audit_notes=root_notes,
    )

    for pname, pzh in (
        ("Library", "标准元件库定义层"),
        ("Environment", "地形与环境参数包"),
        ("Solver", "数值积分求解器配置包"),
        ("Vehicle", "整车装配与互联层"),
        ("Requirements", "可验证需求与验证用例层"),
    ):
        ps, pe = _span_lines(ir.package_spans.get(pname))
        _put(
            f"pkg:{pname}",
            short_name=pname,
            en_name=pname,
            zh_name=pzh,
            stereotype="«package»",
            kind="package",
            start_line=ps,
            end_line=pe,
            attributes=params_by_owner.get(f"pkg:{pname}", []),
        )

    # Library defs
    for dname, dzh, dlines in LIBRARY_PART_DEF_INFO:
        ds, de = _span_lines(ir.definition_spans.get(dname))
        _put(f"def:{dname}", short_name=dname, en_name=dname, zh_name=dzh, stereotype="«part def»", kind="part_def", start_line=ds, end_line=de, doc="；".join(dlines))
    for dname, dzh, dlines in LIBRARY_CONN_DEF_INFO:
        ds, de = _span_lines(ir.definition_spans.get(dname))
        _put(f"def:{dname}", short_name=dname, en_name=dname, zh_name=dzh, stereotype="«connection def»", kind="connection_def", start_line=ds, end_line=de, doc="；".join(dlines))
    for dname, dzh, st, dk in (
        ("MountPort", "标准安装端口", "«port def»", "port_def"),
        ("Locked", "用户锁定元数据", "«metadata def»", "metadata_def"),
        ("Equivalent", "等效合并元数据", "«metadata def»", "metadata_def"),
        ("BackendHint", "物理后端提示", "«metadata def»", "metadata_def"),
        ("JudgeBinding", "判读指标绑定", "«metadata def»", "metadata_def"),
        ("ClimbingVehicle", "整车装配定义", "«part def»", "part_def"),
    ):
        ds, de = _span_lines(ir.definition_spans.get(dname))
        _put(
            f"def:{dname}",
            short_name=dname,
            en_name=dname,
            zh_name=dzh,
            stereotype=st,
            kind=dk,
            start_line=ds,
            end_line=de,
            badges=[{"text": ir.backend_hint, "kind": "backend"}] if dname == "ClimbingVehicle" else [],
            audit_notes=root_notes if dname == "ClimbingVehicle" else [],
        )

    # Chassis
    c = ir.chassis
    cs, ce = _span_lines(c.span)
    c_notes: list[dict[str, str]] = []
    if audit and c.short_name in audit.part_audit:
        pa = audit.part_audit[c.short_name]
        if pa.get("basis"):
            c_notes.append({"label": "审计依据", "value": str(pa["basis"])})
        if pa.get("location_note"):
            c_notes.append({"label": "空间布置说明", "value": str(pa["location_note"])})
    if audit and audit.modeling_basis.get("chassis_net_policy"):
        c_notes.append({"label": "车架净量策略", "value": str(audit.modeling_basis["chassis_net_policy"])})
    _put(
        f"part:{c.id}",
        short_name=c.short_name,
        en_name=f"{c.id} : Chassis",
        zh_name=c.zh_name,
        stereotype="«part»",
        kind="part_usage",
        start_line=cs,
        end_line=ce,
        doc=c.zh_name,
        badges=[{"text": b.text, "kind": b.kind} for b in _part_badges_for_chassis(c)],
        attributes=params_by_owner.get(f"part:{c.id}", []),
        audit_notes=c_notes,
    )
    for pn in c.ports:
        _put(f"port:{c.id}.{pn}", short_name=pn, en_name=f"{c.id}.{pn} : MountPort", zh_name=f"{c.zh_name}端口", stereotype="«port»", kind="port", start_line=cs, end_line=ce)

    # Payload
    if ir.payload is not None:
        pl = ir.payload
        pls, ple = _span_lines(pl.span)
        pl_notes: list[dict[str, str]] = []
        if audit and pl.short_name in audit.part_audit:
            pa = audit.part_audit[pl.short_name]
            if pa.get("basis"):
                pl_notes.append({"label": "审计依据", "value": str(pa["basis"])})
            if pa.get("location_note"):
                pl_notes.append({"label": "安装说明", "value": str(pa["location_note"])})
        _put(
            f"part:{pl.id}",
            short_name=pl.short_name,
            en_name=f"{pl.id} : Payload",
            zh_name=pl.zh_name,
            stereotype="«part»",
            kind="part_usage",
            start_line=pls,
            end_line=ple,
            doc=pl.equivalent_note,
            badges=[{"text": pl.equivalent_note or "已并入车身质量", "kind": "equivalent"}],
            audit_notes=pl_notes,
        )
        _put(f"port:{pl.id}.base", short_name="base", en_name=f"{pl.id}.base : MountPort", zh_name="载荷安装端口", stereotype="«port»", kind="port", start_line=pls, end_line=ple)

    # Wheels
    for w in ir.wheels:
        ws, we = _span_lines(w.span)
        w_notes: list[dict[str, str]] = []
        if audit and w.short_name in audit.part_audit:
            pa = audit.part_audit[w.short_name]
            if pa.get("original_names"):
                w_notes.append({"label": "原设计部件", "value": "、".join(str(x) for x in pa["original_names"])})
            if pa.get("bases"):
                w_notes.append({"label": "审计依据", "value": "；".join(str(x) for x in pa["bases"])})
        if audit and w.short_name in audit.wheel_audit:
            wa = audit.wheel_audit[w.short_name]
            deriv = wa.get("per_wheel_torque_derivation", {})
            if isinstance(deriv, dict) and deriv.get("formula"):
                w_notes.append({"label": "单轮扭矩口径", "value": f"[{deriv.get('source_category', '')}] {deriv.get('formula')} — {deriv.get('note', '')}"})
        _put(
            f"part:{w.id}",
            short_name=w.short_name,
            en_name=f"{w.id} : Wheel",
            zh_name=w.zh_name,
            stereotype="«part»",
            kind="part_usage",
            start_line=ws,
            end_line=we,
            doc=f"挂载于 {w.mount} · 角色 {w.role}",
            badges=[{"text": b.text, "kind": b.kind} for b in _part_badges_for_wheel(w)],
            attributes=params_by_owner.get(f"part:{w.id}", []),
            audit_notes=w_notes,
        )
        _put(f"port:{w.id}.hub", short_name="hub", en_name=f"{w.id}.hub : MountPort", zh_name=f"{w.zh_name}轮毂端口", stereotype="«port»", kind="port", start_line=ws, end_line=we)

    # Mechanisms
    for m in ir.mechanisms:
        ms, me = _span_lines(m.span)
        m_notes: list[dict[str, str]] = []
        if audit and m.short_name in audit.part_audit:
            pa = audit.part_audit[m.short_name]
            if pa.get("basis"):
                m_notes.append({"label": "审计依据", "value": str(pa["basis"])})
        if audit and m.short_name in audit.mechanism_audit:
            ma = audit.mechanism_audit[m.short_name]
            if ma.get("control_mode"):
                m_notes.append({"label": "控制模式", "value": str(ma["control_mode"])})
            if ma.get("action_strategy"):
                m_notes.append({"label": "机构动作策略", "value": str(ma["action_strategy"])})
        _put(
            f"part:{m.id}",
            short_name=m.short_name,
            en_name=f"{m.id} : {m.kind}",
            zh_name=m.zh_name,
            stereotype="«part»",
            kind="part_usage",
            start_line=ms,
            end_line=me,
            doc=f"挂载于 {m.mount}",
            badges=[{"text": b.text, "kind": b.kind} for b in _part_badges_for_mech(m)],
            attributes=params_by_owner.get(f"part:{m.id}", []),
            audit_notes=m_notes,
        )
        for pn, pzh in (("base", "基座端口"), ("tip", "末端端口")):
            _put(f"port:{m.id}.{pn}", short_name=pn, en_name=f"{m.id}.{pn} : MountPort", zh_name=f"{m.zh_name}{pzh}", stereotype="«port»", kind="port", start_line=ms, end_line=me)

    # Non-library custom parts ("未进入物理模型")
    for cp in ir.custom_parts:
        cps, cpe = _span_lines(cp.span)
        _put(
            f"part:{cp.id}",
            short_name=cp.short_name or cp.id,
            en_name=f"{cp.id} : {cp.part_type}",
            zh_name=cp.zh_name or cp.id,
            stereotype="«custom part»",
            kind="custom_part",
            start_line=cps,
            end_line=cpe,
            doc=cp.note or "未进入物理模型",
            badges=[{"text": cp.note or "未进入物理模型", "kind": "unverified"}],
            audit_notes=[
                {"label": "物理模型状态", "value": "未进入物理模型（超出 V14 冻结物理元件库，仅留在 SysML 架构层，不进入 Modelica 装配）"},
            ],
        )

    # Connections
    for conn in ir.connections:
        cs, ce = _span_lines(conn.span)
        cn_notes: list[dict[str, str]] = [
            {"label": "连接端点", "value": f"{conn.source_part}.{conn.source_port} → {conn.target_part}.{conn.target_port}"},
            {"label": "驱动摘要", "value": _joint_drive_summary(conn, ir)},
        ]
        if audit and conn.short_name in audit.connection_audit:
            ca = audit.connection_audit[conn.short_name]
            if ca.get("drive_and_reaction_notes"):
                cn_notes.append({"label": "驱动与反作用说明", "value": "；".join(str(x) for x in ca["drive_and_reaction_notes"])})
            if ca.get("bases"):
                cn_notes.append({"label": "审计依据", "value": "；".join(str(x) for x in ca["bases"])})
        cbadges = [{"text": f"合并等效: {'+'.join(conn.merged_members)}", "kind": "equivalent"}] if len(conn.merged_members) > 1 else []
        _put(
            f"conn:{conn.short_name}",
            short_name=conn.short_name,
            en_name=f"{conn.id} : {conn.joint_type}",
            zh_name=f"关节连接 {conn.short_name}",
            stereotype="«connection»",
            kind="connection",
            start_line=cs,
            end_line=ce,
            badges=cbadges,
            audit_notes=cn_notes,
        )

    # Requirements
    req_row_by_id = {r.sysml_id: r for r in grid.requirements}
    for req in ir.requirements:
        rs, re_ = _span_lines(req.span)
        rrow = req_row_by_id.get(f"req:{req.short_name}")
        r_notes: list[dict[str, str]] = [
            {"label": "判读指标键", "value": req.judge_metric_key or "无"},
            {"label": "单位换算系数", "value": rrow.unit_scale_note if rrow else str(req.judge_unit_scale)},
            {"label": "约束表达式", "value": req.constraint_expr or "过程判定（无标量约束）"},
            {"label": "满足对象 (satisfy)", "value": f"{req.subject_name} : {req.subject_type}"},
            {"label": "验证用例 (verify)", "value": rrow.verified_by if rrow else "SimulationJudge"},
        ]
        if rrow and rrow.verify_status:
            r_notes.append({"label": "仿真验证状态", "value": rrow.verify_status})
        if rrow and rrow.measured_value:
            r_notes.append({"label": "实测值", "value": rrow.measured_value})
        if rrow and rrow.judge_detail:
            r_notes.append({"label": "判读详情", "value": rrow.judge_detail})
        if req.short_name == "R_MISSION" and audit and audit.mission_criteria:
            stages = [f"{mc.get('阶段', '')}: {mc.get('通过条件', '')}" for mc in audit.mission_criteria if isinstance(mc, dict)]
            if stages:
                r_notes.append({"label": "阶段完成判据", "value": " | ".join(stages)})
        if rrow and rrow.verify_status in ("PASS", "FAIL", "NOT_RUN", "未自动验证"):
            bkind = (
                "judge_pass"
                if rrow.verify_status == "PASS"
                else ("judge_fail" if rrow.verify_status == "FAIL" else ("unverified" if rrow.verify_status == "未自动验证" else "judge_not_run"))
            )
            rbadges = [{"text": f"{rrow.verify_status}" + (f" · {rrow.measured_value}" if rrow.measured_value and rrow.verify_status in ("PASS", "FAIL") else ""), "kind": bkind}]
        else:
            rbadges = [{"text": "自动验证" if req.auto_verifiable else "未自动验证", "kind": "verified" if req.auto_verifiable else "unverified"}]
        if not math.isclose(req.judge_unit_scale, 1.0, rel_tol=1e-12):
            rbadges.append({"text": f"unitScale ×{_fmt_num(req.judge_unit_scale)}", "kind": "unit_scale"})
        if rrow and rrow.locked:
            rbadges.append({"text": "用户锁定", "kind": "locked"})
        _put(
            f"req:{req.short_name}",
            short_name=req.short_name,
            en_name=f"{req.def_name} ({req.usage_name})",
            zh_name=req.doc,
            stereotype="«requirement»",
            kind="requirement",
            start_line=rs,
            end_line=re_,
            doc=req.doc,
            badges=rbadges,
            attributes=params_by_owner.get(f"req:{req.short_name}", []),
            audit_notes=r_notes,
        )

    # Verifications
    for v in ir.verifications:
        vs, ve = _span_lines(v.span)
        _put(
            f"verif:{v.def_name}",
            short_name=v.def_name,
            en_name=v.def_name,
            zh_name="仿真轨迹与可信度自动判读",
            stereotype="«verification def»",
            kind="verification",
            start_line=vs,
            end_line=ve,
            badges=[{"text": f"verify ×{len(v.verified_reqs)}", "kind": "verified"}],
            audit_notes=[
                {"label": "被验系统", "value": f"{v.subject_name} : {v.subject_type}"},
                {"label": "覆盖需求用法", "value": ", ".join(v.verified_reqs)},
            ],
        )

    # Attribute-level spans for fine-grained reverse lookup (click single `:>> radius = 0.15;` line!)
    for row in grid.parameters:
        if row.sysml_id not in index:
            owner_views = views_of_id.get(row.owner_id, [])
            index[row.sysml_id] = {
                "sysml_id": row.sysml_id,
                "parent_sysml_id": row.owner_id,
                "short_name": row.owner_short,
                "en_name": row.attr_path,
                "zh_name": row.zh_label,
                "stereotype": "«attribute»",
                "kind": "attribute",
                "start_line": row.start_line,
                "end_line": row.end_line,
                "views": owner_views,
                "doc": f"{row.zh_label} = {row.value_text} {row.unit}".strip(),
                "badges": (
                    ([{"text": "用户锁定", "kind": "locked"}] if row.locked else [])
                    + [{"text": row.value_mode, "kind": "info"}]
                ),
                "attributes": [row.to_dict()],
                "audit_notes": (
                    [{"label": "来源类别", "value": row.source_category}, {"label": "审计依据", "value": row.basis_note}]
                    if row.basis_note
                    else [{"label": "来源类别", "value": row.source_category}]
                ),
            }

    return index


def build_four_views(
    ir: VehicleModelIR,
    audit: SpecAudit | None = None,
    *,
    layout_config_path: Path | None = None,
    judge_overlay: Any | None = None,
) -> FourViewsBundle:
    """Build all four V14 views (GeneralView + RequirementView, InterconnectionView, BrowserView, GridView)."""
    typography = load_typography(layout_config_path)
    gv = _build_general_view(ir, typography)
    iv = _build_interconnection_view(ir, typography)
    rv = _build_requirement_view(ir, audit, typography, judge_overlay=judge_overlay)
    bv = _build_browser_view(ir)
    grid = _build_grid_view(ir, audit, judge_overlay=judge_overlay)
    elements_index = _build_elements_index(ir, audit, grid, gv, iv, rv)

    return FourViewsBundle(
        package_name=ir.package_name,
        doc=ir.doc,
        backend_hint=ir.backend_hint,
        mode=ir.mode,
        general_view=gv,
        interconnection_view=iv,
        requirement_view=rv,
        browser_view=bv,
        grid_view=grid,
        elements_index=elements_index,
    )
