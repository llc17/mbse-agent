"""Independent offline ELK 0.12.2 layout engine, absolute coordinate resolver, 7 geometric hard checks,
and readability advisories.

Uses the shared vendored ``week16/studio_assets/vendor/elk.bundled.js`` (0.12.2),
``week16/studio_assets/run_elk.js``, and ``week16/studio_assets/layout_config.json``.
Zero dependency on ``v14_*`` modules.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any

from .view_types import (
    DEFAULT_LAYOUT_CONFIG_PATH,
    DEFAULT_TYPOGRAPHY,
    FourViewsBundle,
    PortSpec,
    ViewEdge,
    ViewGraph,
    ViewNode,
    ViewSubsetBundle,
    WEEK16_DIR,
    compute_node_text_metrics,
    estimate_text_width,
    load_typography,
)

DEFAULT_RUN_ELK_PATH = WEEK16_DIR / "studio_assets" / "run_elk.js"
FALLBACK_NODE_EXE = Path(r"D:\node.js\node.exe")


class LayoutEngineError(RuntimeError):
    """Raised when offline ELK layout execution fails."""


@dataclass
class AbsPort:
    id: str
    sysml_id: str
    owner_id: str
    name: str
    port_type: str
    side: str
    rel_x: float
    rel_y: float
    abs_x: float
    abs_y: float
    width: float
    height: float
    start_line: int = 1
    end_line: int = 1
    label_abs_x: float | None = None
    label_abs_y: float | None = None
    direction: str = ""
    category: str = ""
    conjugated: bool = False


@dataclass
class AbsNode:
    id: str
    sysml_id: str
    parent_id: str | None
    rel_x: float
    rel_y: float
    abs_x: float
    abs_y: float
    width: float
    height: float
    is_container: bool
    depth: int
    children_ids: list[str] = field(default_factory=list)
    ports: list[AbsPort] = field(default_factory=list)
    spec: ViewNode | None = None


@dataclass
class AbsEdgeLabel:
    text: str
    abs_x: float
    abs_y: float
    width: float
    height: float


@dataclass
class AbsEdgeSection:
    id: str
    points: list[tuple[float, float]]


@dataclass
class AbsEdge:
    id: str
    sysml_id: str
    container_id: str
    source: str
    target: str
    sections: list[AbsEdgeSection] = field(default_factory=list)
    labels: list[AbsEdgeLabel] = field(default_factory=list)
    spec: ViewEdge | None = None


@dataclass
class CheckResult:
    name: str
    passed: bool
    violations: list[str] = field(default_factory=list)


@dataclass
class GeometryReport:
    view_name: str
    all_passed: bool
    node_count: int
    port_count: int
    edge_count: int
    canvas_width: float
    canvas_height: float
    layout_ms: int
    checks: dict[str, CheckResult] = field(default_factory=dict)
    advisories: dict[str, CheckResult] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "view_name": self.view_name,
            "all_passed": self.all_passed,
            "node_count": self.node_count,
            "port_count": self.port_count,
            "edge_count": self.edge_count,
            "canvas_width": round(self.canvas_width, 2),
            "canvas_height": round(self.canvas_height, 2),
            "layout_ms": self.layout_ms,
            "checks": {
                k: {
                    "passed": v.passed,
                    "violation_count": len(v.violations),
                    "violations": list(v.violations),
                }
                for k, v in self.checks.items()
            },
            "advisories": {
                k: {
                    "passed": v.passed,
                    "violation_count": len(v.violations),
                    "violations": list(v.violations),
                }
                for k, v in self.advisories.items()
            },
        }


@dataclass
class PositionedView:
    view_name: str
    title: str
    frame_label: str
    direction: str
    width: float
    height: float
    layout_ms: int
    elkjs_version: str
    random_seed: str
    nodes: dict[str, AbsNode]
    node_order: list[str]
    ports: dict[str, AbsPort]
    edges: list[AbsEdge]
    manual_overrides_applied: list[str] = field(default_factory=list)
    geometry_report: GeometryReport | None = None


def load_layout_config(config_path: Path | None = None) -> dict[str, Any]:
    cfg_file = config_path or DEFAULT_LAYOUT_CONFIG_PATH
    if not cfg_file.is_file():
        raise LayoutEngineError(f"Layout config not found: {cfg_file}")
    return json.loads(cfg_file.read_text(encoding="utf-8"))


def find_node_executable(node_exe: Path | str | None = None) -> str:
    """Locate Node.js: explicit ``node_exe`` > ``MBSE_NODE_EXE`` > ``PATH`` > ``D:\\node.js\\node.exe``."""
    if node_exe is not None:
        p = Path(node_exe)
        if p.is_file():
            return str(p)
        raise LayoutEngineError(f"Specified node executable not found: {p}")
    env_node = os.environ.get("MBSE_NODE_EXE", "").strip()
    if env_node:
        p = Path(env_node)
        if p.is_file():
            return str(p)
        raise LayoutEngineError(f"MBSE_NODE_EXE points to missing file: {p}")
    which_node = shutil.which("node")
    if which_node:
        return which_node
    if FALLBACK_NODE_EXE.is_file():
        return str(FALLBACK_NODE_EXE)
    raise LayoutEngineError(
        "Node.js executable not found (checked MBSE_NODE_EXE, PATH, and D:\\node.js\\node.exe)."
    )


def _serialize_elk_ports(
    ports: list[PortSpec],
    typography: dict[str, float],
) -> list[dict[str, Any]]:
    port_fs = float(typography.get("font_size_port", DEFAULT_TYPOGRAPHY["font_size_port"]))
    return [
        {
            "id": p.id,
            "width": float(p.width),
            "height": float(p.height),
            "layoutOptions": {"elk.port.side": p.side.upper()},
            "labels": [
                {
                    "text": p.name,
                    "width": float(math.ceil(estimate_text_width(p.name, port_fs, typography=typography) + 6.0)),
                    "height": 12.0,
                }
            ],
        }
        for p in ports
    ]


def _view_node_to_elk(
    node: ViewNode,
    container_padding: str,
    port_spacing: float = 22.0,
    typography: dict[str, float] | None = None,
) -> dict[str, Any]:
    t = typography or DEFAULT_TYPOGRAPHY
    out: dict[str, Any] = {"id": node.id}
    if node.is_container:
        layout_opts: dict[str, str] = {
            "elk.padding": container_padding,
            "elk.nodeSize.constraints": "MINIMUM_SIZE PORTS" if node.ports else "MINIMUM_SIZE",
            "elk.nodeSize.minimum": f"({int(math.ceil(node.width))}, {int(math.ceil(node.height))})",
        }
        if node.ports:
            layout_opts.update({
                "elk.portConstraints": "FIXED_SIDE",
                "elk.spacing.portPort": str(int(round(port_spacing))),
                "elk.portLabels.placement": "OUTSIDE",
                "elk.portLabels.nextToPortIfPossible": "true",
            })
            out["ports"] = _serialize_elk_ports(node.ports, t)
        out["layoutOptions"] = layout_opts
        out["children"] = [_view_node_to_elk(ch, container_padding, port_spacing, t) for ch in node.children]
    else:
        out["width"] = float(node.width)
        out["height"] = float(node.height)
        if node.ports:
            out["layoutOptions"] = {
                "elk.portConstraints": "FIXED_SIDE",
                "elk.spacing.portPort": str(int(round(port_spacing))),
                "elk.portLabels.placement": "OUTSIDE",
                "elk.portLabels.nextToPortIfPossible": "true",
                "elk.nodeSize.constraints": "MINIMUM_SIZE PORTS",
                "elk.nodeSize.minimum": f"({int(math.ceil(node.width))}, {int(math.ceil(node.height))})",
            }
            out["ports"] = _serialize_elk_ports(node.ports, t)
    return out


def view_graph_to_elk(
    view: ViewGraph,
    config: dict[str, Any],
    *,
    typography: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Convert a ``ViewGraph`` into an ELK JSON input graph using ``layout_config.json``."""
    t = dict(DEFAULT_TYPOGRAPHY)
    if isinstance(config.get("typography"), dict):
        t.update({k: float(v) for k, v in config["typography"].items()})
    if typography is not None:
        t.update(typography)

    opts: dict[str, str] = {}
    opts.update({k: str(v) for k, v in config.get("common", {}).items()})
    opts.update({k: str(v) for k, v in config.get("default_view", {}).items()})
    view_specific = config.get("views", {}).get(view.view_name, {})
    opts.update({k: str(v) for k, v in view_specific.items()})
    if "elk.direction" not in view_specific and view.direction:
        opts["elk.direction"] = view.direction
    elif "elk.direction" not in opts:
        opts["elk.direction"] = view.direction or "DOWN"
    if "elk.randomSeed" not in opts:
        opts["elk.randomSeed"] = "1"

    container_padding = str(config.get("container_padding", "[top=44,left=22,bottom=22,right=22]"))
    port_spacing = float(opts.get("elk.spacing.portPort", config.get("port_defaults", {}).get("min_spacing", 22)))

    elk_edges: list[dict[str, Any]] = []
    for e in view.edges:
        ee: dict[str, Any] = {
            "id": e.id,
            "sources": [e.source],
            "targets": [e.target],
        }
        if e.label and e.label_width > 0:
            ee["labels"] = [
                {
                    "text": e.label,
                    "width": float(e.label_width),
                    "height": float(e.label_height or 18.0),
                }
            ]
        elk_edges.append(ee)

    return {
        "id": view.view_name,
        "layoutOptions": opts,
        "children": [_view_node_to_elk(n, container_padding, port_spacing, t) for n in view.nodes],
        "edges": elk_edges,
    }


def run_elk_batch(
    graphs: list[tuple[str, dict[str, Any]]],
    *,
    node_exe: Path | str | None = None,
    run_elk_js: Path | None = None,
    partial_ok: bool = False,
    timeout_s: float = 60.0,
) -> tuple[str, dict[str, tuple[int, dict[str, Any]]]]:
    """Run offline Node ``run_elk.js`` once for a batch of ELK graphs."""
    node_path = find_node_executable(node_exe)
    script_path = run_elk_js or DEFAULT_RUN_ELK_PATH
    if not script_path.is_file():
        raise LayoutEngineError(f"Offline ELK runner script not found: {script_path}")

    payload: dict[str, Any] = {
        "partial_ok": bool(partial_ok),
        "graphs": [{"view": name, "graph": g} for name, g in graphs],
    }
    try:
        proc = subprocess.run(
            [node_path, str(script_path)],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired as exc:
        raise LayoutEngineError(f"run_elk.js timed out after {timeout_s}s.") from exc
    except OSError as exc:
        raise LayoutEngineError(f"Failed to launch Node.js ({node_path}): {exc}") from exc

    if proc.returncode != 0:
        raise LayoutEngineError(f"run_elk.js failed (rc={proc.returncode}): {proc.stderr.strip()}")
    try:
        resp = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise LayoutEngineError(f"Invalid JSON from run_elk.js: {exc}\nstdout={proc.stdout[:400]}") from exc
    if not resp.get("ok"):
        raise LayoutEngineError(f"ELK runner returned error: {resp.get('error')}")

    version = str(resp.get("elkjs_version", "unknown"))
    out: dict[str, tuple[int, dict[str, Any]]] = {}
    for item in resp.get("results", []):
        vname = str(item["view"])
        if item.get("ok") is False:
            if not partial_ok:
                raise LayoutEngineError(f"ELK layout failed for {vname}: {item.get('error')}")
            out[vname] = (int(item.get("layout_ms", 0)), {"_elk_error": str(item.get("error") or "unknown error")})
        else:
            out[vname] = (int(item.get("layout_ms", 0)), item["graph"])
    return version, out


def _infer_port_side(rx: float, ry: float, pw: float, ph: float, nw: float, nh: float) -> str:
    dists = {
        "WEST": abs((rx + pw / 2.0) - 0.0),
        "EAST": abs((rx + pw / 2.0) - nw),
        "NORTH": abs((ry + ph / 2.0) - 0.0),
        "SOUTH": abs((ry + ph / 2.0) - nh),
    }
    return min(dists, key=dists.get)  # type: ignore[arg-type]


def _longest_segment_midpoint(points: list[tuple[float, float]]) -> tuple[float, float]:
    if len(points) < 2:
        return points[0] if points else (0.0, 0.0)
    best_len = -1.0
    best_mid = points[0]
    for i in range(1, len(points)):
        x1, y1 = points[i - 1]
        x2, y2 = points[i]
        seg_len = math.hypot(x2 - x1, y2 - y1)
        if seg_len > best_len:
            best_len = seg_len
            best_mid = ((x1 + x2) / 2.0, (y1 + y2) / 2.0)
    return best_mid


def resolve_absolute_coordinates(
    elk_graph: dict[str, Any],
    *,
    node_specs: dict[str, ViewNode] | None = None,
    port_specs: dict[str, PortSpec] | None = None,
    edge_specs: dict[str, ViewEdge] | None = None,
) -> tuple[float, float, dict[str, AbsNode], list[str], dict[str, AbsPort], list[AbsEdge]]:
    """Recursively convert ELK nested relative coordinates into global absolute coordinates."""
    node_specs = node_specs or {}
    port_specs = port_specs or {}
    edge_specs = edge_specs or {}

    root_id = str(elk_graph.get("id", "root"))
    root_x = float(elk_graph.get("x", 0.0))
    root_y = float(elk_graph.get("y", 0.0))
    root_w = float(elk_graph.get("width", 0.0))
    root_h = float(elk_graph.get("height", 0.0))

    origins: dict[str, tuple[float, float]] = {root_id: (root_x, root_y)}
    nodes: dict[str, AbsNode] = {}
    node_order: list[str] = []
    ports: dict[str, AbsPort] = {}
    raw_edges: list[tuple[str, dict[str, Any]]] = []

    def _walk_nodes(container: dict[str, Any], parent_id: str | None, parent_abs_x: float, parent_abs_y: float, depth: int) -> None:
        container_id = str(container.get("id", root_id))
        for raw_e in container.get("edges", []) or []:
            raw_edges.append((container_id, raw_e))

        for ch in container.get("children", []) or []:
            nid = str(ch["id"])
            rel_x = float(ch.get("x", 0.0))
            rel_y = float(ch.get("y", 0.0))
            abs_x = parent_abs_x + rel_x
            abs_y = parent_abs_y + rel_y
            w = float(ch.get("width", 0.0))
            h = float(ch.get("height", 0.0))
            ch_children = ch.get("children", []) or []
            nspec = node_specs.get(nid)
            is_cont = bool(ch_children) or bool(nspec and nspec.is_container)

            origins[nid] = (abs_x, abs_y)
            node_ports: list[AbsPort] = []
            for rp in ch.get("ports", []) or []:
                pid = str(rp["id"])
                prel_x = float(rp.get("x", 0.0))
                prel_y = float(rp.get("y", 0.0))
                pw = float(rp.get("width", 10.0))
                ph = float(rp.get("height", 10.0))
                pspec = port_specs.get(pid)
                side = (
                    (rp.get("layoutOptions") or {}).get("elk.port.side")
                    or (pspec.side if pspec else "")
                    or _infer_port_side(prel_x, prel_y, pw, ph, w, h)
                )
                p_abs_x = abs_x + prel_x
                p_abs_y = abs_y + prel_y
                plbls = rp.get("labels") or []
                lbl_abs_x: float | None = None
                lbl_abs_y: float | None = None
                if plbls and isinstance(plbls[0], dict) and "x" in plbls[0] and "y" in plbls[0]:
                    lbl_abs_x = p_abs_x + float(plbls[0]["x"])
                    lbl_abs_y = p_abs_y + float(plbls[0]["y"])
                ap = AbsPort(
                    id=pid,
                    sysml_id=pspec.sysml_id if pspec else pid,
                    owner_id=nid,
                    name=pspec.name if pspec else pid.split(".")[-1],
                    port_type=pspec.port_type if pspec else "Port",
                    side=str(side).upper(),
                    rel_x=prel_x,
                    rel_y=prel_y,
                    abs_x=p_abs_x,
                    abs_y=p_abs_y,
                    width=pw,
                    height=ph,
                    start_line=pspec.start_line if pspec else 1,
                    end_line=pspec.end_line if pspec else 1,
                    label_abs_x=lbl_abs_x,
                    label_abs_y=lbl_abs_y,
                    direction=pspec.direction if pspec else "",
                    category=pspec.category if pspec else "",
                    conjugated=pspec.conjugated if pspec else False,
                )
                node_ports.append(ap)
                ports[pid] = ap

            anode = AbsNode(
                id=nid,
                sysml_id=nspec.sysml_id if nspec else nid,
                parent_id=parent_id if parent_id != root_id else None,
                rel_x=rel_x,
                rel_y=rel_y,
                abs_x=abs_x,
                abs_y=abs_y,
                width=w,
                height=h,
                is_container=is_cont,
                depth=depth,
                children_ids=[str(gc["id"]) for gc in ch_children],
                ports=node_ports,
                spec=nspec,
            )
            nodes[nid] = anode
            node_order.append(nid)
            _walk_nodes(ch, nid, abs_x, abs_y, depth + 1)

    _walk_nodes(elk_graph, root_id, root_x, root_y, 0)

    abs_edges: list[AbsEdge] = []
    for enclosing_id, raw_e in raw_edges:
        eid = str(raw_e["id"])
        cid = str(raw_e.get("container") or enclosing_id)
        ox, oy = origins.get(cid, (0.0, 0.0))
        espec = edge_specs.get(eid)
        sources = raw_e.get("sources") or []
        targets = raw_e.get("targets") or []
        src = str(sources[0]) if sources else (espec.source if espec else "")
        tgt = str(targets[0]) if targets else (espec.target if espec else "")

        sections: list[AbsEdgeSection] = []
        for idx, sec in enumerate(raw_e.get("sections", []) or []):
            pts: list[tuple[float, float]] = []
            sp = sec.get("startPoint")
            if sp is not None:
                pts.append((ox + float(sp["x"]), oy + float(sp["y"])))
            for bp in sec.get("bendPoints", []) or []:
                pts.append((ox + float(bp["x"]), oy + float(bp["y"])))
            ep = sec.get("endPoint")
            if ep is not None:
                pts.append((ox + float(ep["x"]), oy + float(ep["y"])))
            sections.append(AbsEdgeSection(id=str(sec.get("id", f"{eid}_s{idx}")), points=pts))

        labels: list[AbsEdgeLabel] = []
        for rl in raw_e.get("labels", []) or []:
            txt = str(rl.get("text", ""))
            if not txt:
                continue
            lw = float(rl.get("width", espec.label_width if espec else 0.0))
            lh = float(rl.get("height", espec.label_height if espec else 18.0))
            if "x" in rl and "y" in rl:
                lx = ox + float(rl["x"])
                ly = oy + float(rl["y"])
            elif sections and sections[0].points:
                mx, my = _longest_segment_midpoint(sections[0].points)
                lx, ly = mx - lw / 2.0, my - lh / 2.0
            else:
                lx, ly = ox, oy
            labels.append(AbsEdgeLabel(text=txt, abs_x=lx, abs_y=ly, width=lw, height=lh))

        abs_edges.append(
            AbsEdge(
                id=eid,
                sysml_id=espec.sysml_id if espec else eid,
                container_id=cid,
                source=src,
                target=tgt,
                sections=sections,
                labels=labels,
                spec=espec,
            )
        )

    return root_w, root_h, nodes, node_order, ports, abs_edges


def load_layout_overrides(path: Path | str | None) -> dict[str, Any]:
    if path is None:
        return {}
    p = Path(path)
    if not p.is_file():
        return {}
    return json.loads(p.read_text(encoding="utf-8"))


def apply_layout_overrides(view: PositionedView, overrides: dict[str, Any] | None) -> list[str]:
    if not overrides:
        return []
    view_ov = overrides.get("views", {}).get(view.view_name, {})
    node_ovs = view_ov.get("nodes", {}) if isinstance(view_ov, dict) else {}
    if not node_ovs:
        return []

    applied: list[str] = []
    endpoint_shifts: dict[str, tuple[float, float]] = {}

    def _shift_subtree(nid: str, dx: float, dy: float, is_root_shifted: bool) -> None:
        node = view.nodes.get(nid)
        if node is None:
            return
        node.abs_x += dx
        node.abs_y += dy
        prev_dx, prev_dy = endpoint_shifts.get(nid, (0.0, 0.0))
        endpoint_shifts[nid] = (prev_dx + dx, prev_dy + dy)
        if is_root_shifted:
            node.rel_x += dx
            node.rel_y += dy
        for pt in node.ports:
            pt.abs_x += dx
            pt.abs_y += dy
            p_dx, p_dy = endpoint_shifts.get(pt.id, (0.0, 0.0))
            endpoint_shifts[pt.id] = (p_dx + dx, p_dy + dy)
            if pt.label_abs_x is not None:
                pt.label_abs_x += dx
            if pt.label_abs_y is not None:
                pt.label_abs_y += dy
        for cid in node.children_ids:
            _shift_subtree(cid, dx, dy, is_root_shifted=False)

    for nid, coord in node_ovs.items():
        if nid not in view.nodes or not isinstance(coord, dict):
            continue
        if "x" not in coord or "y" not in coord:
            continue
        node = view.nodes[nid]
        dx = float(coord["x"]) - node.abs_x
        dy = float(coord["y"]) - node.abs_y
        if abs(dx) > 1e-6 or abs(dy) > 1e-6:
            _shift_subtree(nid, dx, dy, is_root_shifted=True)
            applied.append(nid)

    if applied:
        for edge in view.edges:
            sdx, sdy = endpoint_shifts.get(edge.source, (0.0, 0.0))
            tdx, tdy = endpoint_shifts.get(edge.target, (0.0, 0.0))
            if abs(sdx) <= 1e-6 and abs(sdy) <= 1e-6 and abs(tdx) <= 1e-6 and abs(tdy) <= 1e-6:
                continue
            for sec in edge.sections:
                if len(sec.points) < 2:
                    continue
                sx, sy = sec.points[0][0] + sdx, sec.points[0][1] + sdy
                tx, ty = sec.points[-1][0] + tdx, sec.points[-1][1] + tdy
                if abs(sdx - tdx) <= 1e-6 and abs(sdy - tdy) <= 1e-6:
                    sec.points = [(x + sdx, y + sdy) for x, y in sec.points]
                else:
                    if view.direction == "RIGHT":
                        mx = (sx + tx) / 2.0
                        sec.points = [(sx, sy), (mx, sy), (mx, ty), (tx, ty)]
                    else:
                        my = (sy + ty) / 2.0
                        sec.points = [(sx, sy), (sx, my), (tx, my), (tx, ty)]
            if edge.sections and edge.labels:
                lx, ly = _longest_segment_midpoint(edge.sections[0].points)
                for lbl in edge.labels:
                    lbl.abs_x = lx - lbl.width / 2.0
                    lbl.abs_y = ly - lbl.height / 2.0

        max_x = view.width
        max_y = view.height
        for n in view.nodes.values():
            max_x = max(max_x, n.abs_x + n.width + 24.0)
            max_y = max(max_y, n.abs_y + n.height + 24.0)
        view.width = max_x
        view.height = max_y
        view.manual_overrides_applied = applied
    return applied


def _ancestors(nid: str, nodes: dict[str, AbsNode]) -> set[str]:
    out: set[str] = set()
    cur = nodes.get(nid)
    while cur is not None and cur.parent_id is not None:
        out.add(cur.parent_id)
        cur = nodes.get(cur.parent_id)
    return out


def _segment_intersects_open_rect(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    rx1: float,
    ry1: float,
    rx2: float,
    ry2: float,
    eps: float = 1e-3,
) -> bool:
    ix1, iy1, ix2, iy2 = rx1 + eps, ry1 + eps, rx2 - eps, ry2 - eps
    if ix1 >= ix2 or iy1 >= iy2:
        return False

    if abs(y1 - y2) <= eps:
        if iy1 < y1 < iy2:
            lo, hi = (x1, x2) if x1 <= x2 else (x2, x1)
            return max(lo, ix1) < min(hi, ix2)
        return False
    if abs(x1 - x2) <= eps:
        if ix1 < x1 < ix2:
            lo, hi = (y1, y2) if y1 <= y2 else (y2, y1)
            return max(lo, iy1) < min(hi, iy2)
        return False

    dx = x2 - x1
    dy = y2 - y1
    t0, t1 = 0.0, 1.0
    for p, q in (
        (-dx, x1 - ix1),
        (dx, ix2 - x1),
        (-dy, y1 - iy1),
        (dy, iy2 - y1),
    ):
        if abs(p) <= 1e-12:
            if q <= 0.0:
                return False
        else:
            t = q / p
            if p < 0.0:
                if t > t1:
                    return False
                if t > t0:
                    t0 = t
            else:
                if t < t0:
                    return False
                if t < t1:
                    t1 = t
    return t0 < t1 - 1e-9


def _rects_overlap(
    ax1: float,
    ay1: float,
    ax2: float,
    ay2: float,
    bx1: float,
    by1: float,
    bx2: float,
    by2: float,
    tol: float = 1e-3,
) -> bool:
    return (
        ax1 < bx2 - tol
        and bx1 < ax2 - tol
        and ay1 < by2 - tol
        and by1 < ay2 - tol
    )


def _first_nonzero_segment(points: list[tuple[float, float]], tol: float = 1e-3) -> tuple[tuple[float, float], tuple[float, float]] | None:
    for i in range(1, len(points)):
        x1, y1 = points[i - 1]
        x2, y2 = points[i]
        if math.hypot(x2 - x1, y2 - y1) > tol:
            return (x1, y1), (x2, y2)
    return None


def _last_nonzero_segment(points: list[tuple[float, float]], tol: float = 1e-3) -> tuple[tuple[float, float], tuple[float, float]] | None:
    for i in range(len(points) - 1, 0, -1):
        x1, y1 = points[i - 1]
        x2, y2 = points[i]
        if math.hypot(x2 - x1, y2 - y1) > tol:
            return (x1, y1), (x2, y2)
    return None


def _is_inward_direction(side: str, dx: float, dy: float, *, is_leaving: bool, tol: float = 1e-3) -> bool:
    """Return True if a port edge segment points back INTO its own node interior."""
    s = side.upper()
    # For leaving source: vector is outward normal. For arriving target: reversed vector points away from target.
    vx, vy = (dx, dy) if is_leaving else (-dx, -dy)
    if s == "WEST":
        return vx > tol
    if s == "EAST":
        return vx < -tol
    if s == "NORTH":
        return vy > tol
    if s == "SOUTH":
        return vy < -tol
    return False


def check_view_geometry(
    view: PositionedView,
    *,
    typography: dict[str, float] | None = None,
) -> GeometryReport:
    """Run all 7 geometric hard checks (5 legacy + 2 new) plus readability advisories."""
    t = typography or DEFAULT_TYPOGRAPHY
    tol = 1e-3
    pad_x = t["pad_x"]
    pad_y = t["pad_y"]

    anc_map = {nid: _ancestors(nid, view.nodes) for nid in view.nodes}
    node_list = [view.nodes[nid] for nid in view.node_order]
    port_owner = {pid: pt.owner_id for pid, pt in view.ports.items()}

    # 1. no_node_overlap (+ parent containment)
    overlap_violations: list[str] = []
    for i in range(len(node_list)):
        a = node_list[i]
        if a.parent_id is not None and a.parent_id in view.nodes:
            par = view.nodes[a.parent_id]
            if (
                a.abs_x < par.abs_x - tol
                or a.abs_y < par.abs_y - tol
                or a.abs_x + a.width > par.abs_x + par.width + tol
                or a.abs_y + a.height > par.abs_y + par.height + tol
            ):
                overlap_violations.append(
                    f"Child {a.id} ({a.abs_x:.1f},{a.abs_y:.1f},{a.width:.1f}x{a.height:.1f}) "
                    f"exceeds parent {par.id} ({par.abs_x:.1f},{par.abs_y:.1f},{par.width:.1f}x{par.height:.1f})"
                )
        for j in range(i + 1, len(node_list)):
            b = node_list[j]
            if a.id in anc_map[b.id] or b.id in anc_map[a.id]:
                continue
            if _rects_overlap(
                a.abs_x, a.abs_y, a.abs_x + a.width, a.abs_y + a.height,
                b.abs_x, b.abs_y, b.abs_x + b.width, b.abs_y + b.height,
                tol=tol,
            ):
                overlap_violations.append(f"Overlap between {a.id} and {b.id}")

    # 2. ports_on_border (+ no port-port overlap)
    port_violations: list[str] = []
    for n in node_list:
        for idx, pt in enumerate(n.ports):
            on_west = (
                pt.abs_x <= n.abs_x + tol
                and pt.abs_x + pt.width >= n.abs_x - tol
                and pt.abs_y >= n.abs_y - tol
                and pt.abs_y + pt.height <= n.abs_y + n.height + tol
            )
            on_east = (
                pt.abs_x <= n.abs_x + n.width + tol
                and pt.abs_x + pt.width >= n.abs_x + n.width - tol
                and pt.abs_y >= n.abs_y - tol
                and pt.abs_y + pt.height <= n.abs_y + n.height + tol
            )
            on_north = (
                pt.abs_y <= n.abs_y + tol
                and pt.abs_y + pt.height >= n.abs_y - tol
                and pt.abs_x >= n.abs_x - tol
                and pt.abs_x + pt.width <= n.abs_x + n.width + tol
            )
            on_south = (
                pt.abs_y <= n.abs_y + n.height + tol
                and pt.abs_y + pt.height >= n.abs_y + n.height - tol
                and pt.abs_x >= n.abs_x - tol
                and pt.abs_x + pt.width <= n.abs_x + n.width + tol
            )
            if not (on_west or on_east or on_north or on_south):
                port_violations.append(
                    f"Port {pt.id} at ({pt.abs_x:.1f},{pt.abs_y:.1f},{pt.width:.1f}x{pt.height:.1f}) "
                    f"is not flush on any border of {n.id} ({n.abs_x:.1f},{n.abs_y:.1f},{n.width:.1f}x{n.height:.1f})"
                )
            for jdx in range(idx + 1, len(n.ports)):
                pt2 = n.ports[jdx]
                if _rects_overlap(
                    pt.abs_x, pt.abs_y, pt.abs_x + pt.width, pt.abs_y + pt.height,
                    pt2.abs_x, pt2.abs_y, pt2.abs_x + pt2.width, pt2.abs_y + pt2.height,
                    tol=tol,
                ):
                    port_violations.append(f"Ports {pt.id} and {pt2.id} overlap on {n.id}")

    # 3. edges_orthogonal
    ortho_violations: list[str] = []
    for e in view.edges:
        if not e.sections:
            ortho_violations.append(f"Edge {e.id} has no routed sections")
            continue
        for sec in e.sections:
            if len(sec.points) < 2:
                ortho_violations.append(f"Edge {e.id} section {sec.id} has < 2 points")
                continue
            for i in range(1, len(sec.points)):
                x1, y1 = sec.points[i - 1]
                x2, y2 = sec.points[i]
                if not (math.isfinite(x1) and math.isfinite(y1) and math.isfinite(x2) and math.isfinite(y2)):
                    ortho_violations.append(f"Edge {e.id} has non-finite coordinate")
                    continue
                if abs(x2 - x1) > tol and abs(y2 - y1) > tol:
                    ortho_violations.append(
                        f"Edge {e.id} segment ({x1:.2f},{y1:.2f})->({x2:.2f},{y2:.2f}) is not orthogonal"
                    )

    # 4. edges_no_node_crossing
    crossing_violations: list[str] = []
    for e in view.edges:
        src_node = port_owner.get(e.source, e.source)
        tgt_node = port_owner.get(e.target, e.target)
        exempt = {src_node, tgt_node} | anc_map.get(src_node, set()) | anc_map.get(tgt_node, set())
        for sec in e.sections:
            for i in range(1, len(sec.points)):
                x1, y1 = sec.points[i - 1]
                x2, y2 = sec.points[i]
                for n in node_list:
                    if n.id in exempt:
                        continue
                    if _segment_intersects_open_rect(
                        x1, y1, x2, y2,
                        n.abs_x, n.abs_y, n.abs_x + n.width, n.abs_y + n.height,
                        eps=tol,
                    ):
                        crossing_violations.append(
                            f"Edge {e.id} segment ({x1:.1f},{y1:.1f})->({x2:.1f},{y2:.1f}) crosses node {n.id}"
                        )

    # 5. text_no_overflow
    text_violations: list[str] = []
    for n in node_list:
        if n.spec is None:
            continue
        req_w, req_h = compute_node_text_metrics(n.spec, t)
        avail_w = n.width - 2.0 * pad_x
        if req_w > avail_w + tol:
            text_violations.append(
                f"Node {n.id} text width {req_w:.1f}px exceeds inner width {avail_w:.1f}px (box {n.width:.1f}px)"
            )
        if n.is_container:
            if n.height < req_h + pad_y - tol:
                text_violations.append(f"Container {n.id} height {n.height:.1f}px < header {req_h:.1f}px")
            for cid in n.children_ids:
                ch = view.nodes.get(cid)
                if ch is not None and ch.abs_y < n.abs_y + req_h - tol:
                    text_violations.append(
                        f"Container {n.id} child {cid} (y={ch.abs_y:.1f}) overlaps header (bottom={n.abs_y + req_h:.1f})"
                    )
        else:
            avail_h = n.height - 2.0 * pad_y
            if req_h > avail_h + tol:
                text_violations.append(
                    f"Node {n.id} text height {req_h:.1f}px exceeds inner height {avail_h:.1f}px (box {n.height:.1f}px)"
                )

    # 6. port_exit_direction (hard check: edge segment at a port must not penetrate backward into own node)
    port_exit_violations: list[str] = []
    for e in view.edges:
        if not e.sections:
            continue
        src_node_id = port_owner.get(e.source, e.source)
        tgt_node_id = port_owner.get(e.target, e.target)

        if e.source in view.ports:
            sp = view.ports[e.source]
            owner = view.nodes.get(sp.owner_id)
            internal_to_child = owner is not None and owner.is_container and (owner.id in anc_map.get(tgt_node_id, set()))
            if owner is not None and not internal_to_child:
                seg = _first_nonzero_segment(e.sections[0].points, tol=tol)
                if seg is not None:
                    (x1, y1), (x2, y2) = seg
                    if _is_inward_direction(sp.side, x2 - x1, y2 - y1, is_leaving=True, tol=tol):
                        port_exit_violations.append(
                            f"Edge {e.id} leaves {sp.side} port {sp.id} inward into node {owner.id} "
                            f"({x1:.1f},{y1:.1f})->({x2:.1f},{y2:.1f})"
                        )

        if e.target in view.ports:
            tp = view.ports[e.target]
            owner = view.nodes.get(tp.owner_id)
            internal_from_child = owner is not None and owner.is_container and (owner.id in anc_map.get(src_node_id, set()))
            if owner is not None and not internal_from_child:
                seg = _last_nonzero_segment(e.sections[-1].points, tol=tol)
                if seg is not None:
                    (x1, y1), (x2, y2) = seg
                    if _is_inward_direction(tp.side, x2 - x1, y2 - y1, is_leaving=False, tol=tol):
                        port_exit_violations.append(
                            f"Edge {e.id} enters {tp.side} port {tp.id} from inside node {owner.id} "
                            f"({x1:.1f},{y1:.1f})->({x2:.1f},{y2:.1f})"
                        )

    # 7. no_edge_label_node_overlap (hard check: edge labels must not overlap non-container nodes)
    edge_label_node_violations: list[str] = []
    non_containers = [n for n in node_list if not n.is_container]
    for e in view.edges:
        for lbl in e.labels:
            lw = max(1.0, lbl.width)
            lh = max(1.0, lbl.height)
            for n in non_containers:
                if _rects_overlap(
                    lbl.abs_x, lbl.abs_y, lbl.abs_x + lw, lbl.abs_y + lh,
                    n.abs_x, n.abs_y, n.abs_x + n.width, n.abs_y + n.height,
                    tol=0.5,
                ):
                    edge_label_node_violations.append(
                        f"Edge {e.id} label {lbl.text!r} overlaps node {n.id}"
                    )

    # Advisory 1: label_label_overlap (edge label vs edge label)
    label_overlap_advisories: list[str] = []
    all_edge_labels: list[tuple[str, AbsEdgeLabel]] = [
        (e.id, lbl) for e in view.edges for lbl in e.labels
    ]
    for i in range(len(all_edge_labels)):
        e1_id, l1 = all_edge_labels[i]
        for j in range(i + 1, len(all_edge_labels)):
            e2_id, l2 = all_edge_labels[j]
            if e1_id == e2_id:
                continue
            if _rects_overlap(
                l1.abs_x, l1.abs_y, l1.abs_x + max(1.0, l1.width), l1.abs_y + max(1.0, l1.height),
                l2.abs_x, l2.abs_y, l2.abs_x + max(1.0, l2.width), l2.abs_y + max(1.0, l2.height),
                tol=0.5,
            ):
                label_overlap_advisories.append(f"Edge labels overlap: {e1_id} ({l1.text!r}) and {e2_id} ({l2.text!r})")

    # Advisory 2: collinear_edge_overlap (different-source & different-target edges sharing a collinear segment)
    collinear_advisories: list[str] = []
    edge_segs: list[tuple[AbsEdge, str, float, float, float]] = []
    for e in view.edges:
        for sec in e.sections:
            for k in range(1, len(sec.points)):
                x1, y1 = sec.points[k - 1]
                x2, y2 = sec.points[k]
                if abs(y1 - y2) <= tol and abs(x2 - x1) > 2.0:
                    edge_segs.append((e, "H", y1, min(x1, x2), max(x1, x2)))
                elif abs(x1 - x2) <= tol and abs(y2 - y1) > 2.0:
                    edge_segs.append((e, "V", x1, min(y1, y2), max(y1, y2)))

    reported_pairs: set[tuple[str, str]] = set()
    for i in range(len(edge_segs)):
        e1, o1, c1, lo1, hi1 = edge_segs[i]
        for j in range(i + 1, len(edge_segs)):
            e2, o2, c2, lo2, hi2 = edge_segs[j]
            if e1.id == e2.id or o1 != o2:
                continue
            # Exclude legal shared-source / shared-target bus trunks
            if e1.source == e2.source or e1.target == e2.target:
                continue
            if abs(c1 - c2) <= 0.5:
                ov = min(hi1, hi2) - max(lo1, lo2)
                if ov > 2.0:
                    pair = (e1.id, e2.id) if e1.id < e2.id else (e2.id, e1.id)
                    if pair not in reported_pairs:
                        reported_pairs.add(pair)
                        collinear_advisories.append(
                            f"Collinear overlap ({ov:.1f}px) between unrelated edges {e1.id} and {e2.id}"
                        )

    checks = {
        "no_node_overlap": CheckResult("no_node_overlap", len(overlap_violations) == 0, overlap_violations),
        "ports_on_border": CheckResult("ports_on_border", len(port_violations) == 0, port_violations),
        "edges_orthogonal": CheckResult("edges_orthogonal", len(ortho_violations) == 0, ortho_violations),
        "edges_no_node_crossing": CheckResult("edges_no_node_crossing", len(crossing_violations) == 0, crossing_violations),
        "text_no_overflow": CheckResult("text_no_overflow", len(text_violations) == 0, text_violations),
        "port_exit_direction": CheckResult("port_exit_direction", len(port_exit_violations) == 0, port_exit_violations),
        "no_edge_label_node_overlap": CheckResult(
            "no_edge_label_node_overlap", len(edge_label_node_violations) == 0, edge_label_node_violations
        ),
    }
    advisories = {
        "label_label_overlap": CheckResult(
            "label_label_overlap", len(label_overlap_advisories) == 0, label_overlap_advisories
        ),
        "collinear_edge_overlap": CheckResult(
            "collinear_edge_overlap", len(collinear_advisories) == 0, collinear_advisories
        ),
    }
    all_ok = all(c.passed for c in checks.values())
    return GeometryReport(
        view_name=view.view_name,
        all_passed=all_ok,
        node_count=len(view.nodes),
        port_count=len(view.ports),
        edge_count=len(view.edges),
        canvas_width=view.width,
        canvas_height=view.height,
        layout_ms=view.layout_ms,
        checks=checks,
        advisories=advisories,
    )


def _index_view_specs(view: ViewGraph) -> tuple[dict[str, ViewNode], dict[str, PortSpec], dict[str, ViewEdge]]:
    ns: dict[str, ViewNode] = {}
    ps: dict[str, PortSpec] = {}
    es: dict[str, ViewEdge] = {e.id: e for e in view.edges}

    def _walk(nodes: list[ViewNode]) -> None:
        for n in nodes:
            ns[n.id] = n
            for p in n.ports:
                ps[p.id] = p
            _walk(n.children)

    _walk(view.nodes)
    return ns, ps, es


def layout_view_graphs(
    views: dict[str, ViewGraph],
    *,
    layout_config_path: Path | None = None,
    overrides_path: Path | str | None = None,
    overrides: dict[str, Any] | None = None,
    node_exe: Path | str | None = None,
    run_elk_js: Path | None = None,
) -> dict[str, PositionedView]:
    """Lay out an arbitrary subset of ``ViewGraph`` objects in one offline batch ELK call (indexed by key)."""
    if not views:
        return {}
    config = load_layout_config(layout_config_path)
    typography = load_typography(layout_config_path)
    merged_overrides = overrides if overrides is not None else load_layout_overrides(overrides_path)
    random_seed = str(config.get("common", {}).get("elk.randomSeed", "1"))

    elk_inputs = [(key, view_graph_to_elk(v, config, typography=typography)) for key, v in views.items()]
    elk_version, batch_results = run_elk_batch(elk_inputs, node_exe=node_exe, run_elk_js=run_elk_js)

    positioned: dict[str, PositionedView] = {}
    for key, v in views.items():
        layout_ms, laid_out = batch_results[key]
        ns, ps, es = _index_view_specs(v)
        rw, rh, abs_nodes, node_order, abs_ports, abs_edges = resolve_absolute_coordinates(
            laid_out,
            node_specs=ns,
            port_specs=ps,
            edge_specs=es,
        )
        pv = PositionedView(
            view_name=v.view_name,
            title=v.title,
            frame_label=v.frame_label,
            direction=v.direction,
            width=rw,
            height=rh,
            layout_ms=layout_ms,
            elkjs_version=elk_version,
            random_seed=random_seed,
            nodes=abs_nodes,
            node_order=node_order,
            ports=abs_ports,
            edges=abs_edges,
        )
        apply_layout_overrides(pv, merged_overrides)
        pv.geometry_report = check_view_geometry(pv, typography=typography)
        positioned[key] = pv

    return positioned


def layout_views(
    bundle: FourViewsBundle | ViewSubsetBundle,
    *,
    layout_config_path: Path | None = None,
    overrides_path: Path | str | None = None,
    overrides: dict[str, Any] | None = None,
    node_exe: Path | str | None = None,
    run_elk_js: Path | None = None,
) -> dict[str, PositionedView]:
    """Lay out a ``FourViewsBundle`` or ``ViewSubsetBundle`` in one offline batch ELK call."""
    if isinstance(bundle, ViewSubsetBundle):
        target_views = dict(bundle.views)
    else:
        target_views = {
            "GeneralView": bundle.general_view,
            "InterconnectionView": bundle.interconnection_view,
            "RequirementView": bundle.requirement_view,
        }
    return layout_view_graphs(
        target_views,
        layout_config_path=layout_config_path,
        overrides_path=overrides_path,
        overrides=overrides,
        node_exe=node_exe,
        run_elk_js=run_elk_js,
    )


def build_layout_report(
    package_name: str,
    positioned: dict[str, PositionedView],
) -> dict[str, Any]:
    """Build JSON-serializable ``layout_report.json`` summarizing all diagram views, 7 hard checks & advisories."""
    views_report: dict[str, Any] = {}
    all_passed = True
    elk_ver = "0.12.2"
    seed = "1"
    for vname, pv in positioned.items():
        elk_ver = pv.elkjs_version
        seed = pv.random_seed
        rep = pv.geometry_report or check_view_geometry(pv)
        views_report[vname] = rep.to_dict()
        if not rep.all_passed:
            all_passed = False

    return {
        "schema": "v15_layout_report_v1",
        "package_name": package_name,
        "elkjs_version": elk_ver,
        "random_seed": seed,
        "all_views_passed": all_passed,
        "views": views_report,
    }


def layout_fingerprint(positioned: dict[str, PositionedView]) -> str:
    """Deterministic JSON digest of all node/port/edge absolute coordinates."""
    snap: dict[str, Any] = {}
    for vname in sorted(positioned):
        pv = positioned[vname]
        snap[vname] = {
            "size": [round(pv.width, 6), round(pv.height, 6)],
            "nodes": [
                [
                    nid,
                    round(pv.nodes[nid].abs_x, 6),
                    round(pv.nodes[nid].abs_y, 6),
                    round(pv.nodes[nid].width, 6),
                    round(pv.nodes[nid].height, 6),
                ]
                for nid in pv.node_order
            ],
            "ports": [
                [pid, round(pv.ports[pid].abs_x, 6), round(pv.ports[pid].abs_y, 6)]
                for pid in sorted(pv.ports)
            ],
            "edges": [
                [
                    e.id,
                    [[[round(x, 6), round(y, 6)] for x, y in sec.points] for sec in e.sections],
                ]
                for e in pv.edges
            ],
        }
    return json.dumps(snap, sort_keys=True)


__all__ = [
    "AbsEdge",
    "AbsEdgeLabel",
    "AbsEdgeSection",
    "AbsNode",
    "AbsPort",
    "CheckResult",
    "DEFAULT_RUN_ELK_PATH",
    "FALLBACK_NODE_EXE",
    "GeometryReport",
    "LayoutEngineError",
    "PositionedView",
    "apply_layout_overrides",
    "build_layout_report",
    "check_view_geometry",
    "find_node_executable",
    "layout_fingerprint",
    "layout_view_graphs",
    "layout_views",
    "load_layout_config",
    "load_layout_overrides",
    "resolve_absolute_coordinates",
    "run_elk_batch",
    "view_graph_to_elk",
]
