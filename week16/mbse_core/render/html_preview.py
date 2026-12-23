"""100% offline self-contained single-page HTML preview generator for V15 views.

Zero external JS/CSS/font links, zero CDN URLs, zero ``http://`` / ``https://`` references.
Supports both ``ViewSubsetBundle`` (2-view or full 4-view generic bundles) and
``FourViewsBundle`` while keeping exact ``v14-clickable`` / ``data-sysml-id`` /
``elements_index`` compatibility with ``studio_assets/studio.js``.
Zero dependency on ``v14_*``.
"""

from __future__ import annotations

from html import escape
import json
import re
from typing import Any

from .layout_engine import PositionedView, build_layout_report
from .svg_render import render_view_svg
from .view_types import (
    ATTR_SYSML_ID,
    CLICKABLE_CLASS,
    FourViewsBundle,
    ViewSubsetBundle,
    load_typography,
)

_SYSML_KEYWORDS = (
    "package", "private", "import", "part", "port", "item", "interface", "flow",
    "of", "from", "in", "out", "inout", "def", "attribute", "connection",
    "connect", "to", "end", "metadata", "requirement", "verification", "subject",
    "objective", "require", "constraint", "satisfy", "verify", "by", "doc",
    "and", "or", "true", "false", "Real", "Integer", "Boolean", "String",
)
_TOKEN_RE = re.compile(
    r"(?P<comment>/\*.*?\*/)"
    r"|(?P<string>\"(?:\\.|[^\"\\])*\")"
    r"|(?P<meta>@[A-Za-z_][A-Za-z0-9_]*)"
    r"|(?P<redef>:>>|~)"
    r"|(?P<short><[A-Za-z0-9_]+>)"
    r"|(?P<kw>\b(?:" + "|".join(_SYSML_KEYWORDS) + r")\b)"
    r"|(?P<num>(?<![A-Za-z0-9_])-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)"
)

_TAB_BASE_TITLES: dict[str, str] = {
    "GeneralView": "架构定义 (BDD)",
    "InterconnectionView": "端口互联 (IBD)",
    "RequirementView": "需求验证 (Req)",
    "GridView": "参数表 (Grid)",
}


def _highlight_sysml_line(line: str) -> str:
    out: list[str] = []
    pos = 0
    for m in _TOKEN_RE.finditer(line):
        if m.start() > pos:
            out.append(escape(line[pos : m.start()]))
        tok = escape(m.group(0))
        kind = m.lastgroup
        if kind == "comment":
            out.append(f'<span class="tok-com">{tok}</span>')
        elif kind == "string":
            out.append(f'<span class="tok-str">{tok}</span>')
        elif kind == "meta":
            out.append(f'<span class="tok-meta">{tok}</span>')
        elif kind == "redef":
            out.append(f'<span class="tok-op">{tok}</span>')
        elif kind == "short":
            out.append(f'<span class="tok-short">{tok}</span>')
        elif kind == "kw":
            out.append(f'<span class="tok-kw">{tok}</span>')
        elif kind == "num":
            out.append(f'<span class="tok-num">{tok}</span>')
        else:
            out.append(tok)
        pos = m.end()
    if pos < len(line):
        out.append(escape(line[pos:]))
    return "".join(out) or "&nbsp;"


def _render_source_lines_html(sysml_text: str) -> str:
    rows: list[str] = []
    for idx, raw_line in enumerate(sysml_text.splitlines(), start=1):
        hl = _highlight_sysml_line(raw_line)
        rows.append(
            f'<div class="code-line" data-line="{idx}">'
            f'<span class="ln">{idx}</span>'
            f'<span class="code-text">{hl}</span>'
            f"</div>"
        )
    return "\n".join(rows)


def _safe_json_for_script(obj: Any) -> str:
    raw = json.dumps(obj, ensure_ascii=False)
    return raw.replace("</", "<\\/").replace("<!--", "<\\!--")


def _fallback_browser_tree(
    package_name: str,
    doc: str,
    elements_index: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    children: list[dict[str, Any]] = []
    for sid, el in elements_index.items():
        if el.get("parent_sysml_id"):
            continue
        if el.get("kind") == "package" and sid == f"pkg:{package_name}":
            continue
        children.append({
            "sysml_id": sid,
            "label": (f"<{el['short_name']}> {el['en_name']}" if el.get("short_name") else el.get("en_name") or sid),
            "zh_label": el.get("zh_name", ""),
            "kind": el.get("kind", "unit"),
            "badges": [],
            "start_line": int(el.get("start_line", 1)),
            "end_line": int(el.get("end_line", 1)),
            "children": [],
        })
    return {
        "sysml_id": f"pkg:{package_name}",
        "label": package_name,
        "zh_label": doc,
        "kind": "package",
        "badges": [],
        "start_line": 1,
        "end_line": 1,
        "children": children,
    }


def render_html_preview(
    bundle: FourViewsBundle | ViewSubsetBundle,
    positioned: dict[str, PositionedView],
    sysml_text: str,
    *,
    layout_report: dict[str, Any] | None = None,
) -> str:
    """Render a 100% offline self-contained interactive ``preview.html`` string."""
    typography = load_typography()
    report = layout_report or build_layout_report(bundle.package_name, positioned)

    ordered_svg_views = [
        vn for vn in ("GeneralView", "InterconnectionView", "RequirementView") if vn in positioned
    ]
    for vn in positioned:
        if vn not in ordered_svg_views:
            ordered_svg_views.append(vn)
    if not ordered_svg_views:
        raise ValueError("positioned views must contain at least one diagram view.")

    svg_html_map: dict[str, str] = {
        vn: render_view_svg(positioned[vn], inline_html=True, typography=typography, id_salt=f"t{idx}")
        for idx, vn in enumerate(ordered_svg_views, start=1)
    }
    has_grid = bundle.grid_view is not None
    source_html = _render_source_lines_html(sysml_text)

    browser_tree_dict = (
        bundle.browser_view.to_dict()
        if bundle.browser_view is not None
        else _fallback_browser_tree(bundle.package_name, bundle.doc, bundle.elements_index)
    )
    embedded_data = {
        "package_name": bundle.package_name,
        "doc": bundle.doc,
        "backend_hint": bundle.backend_hint,
        "mode": bundle.mode,
        "svg_views": ordered_svg_views,
        "has_grid": has_grid,
        "browser_tree": browser_tree_dict,
        "grid_view": bundle.grid_view.to_dict() if bundle.grid_view is not None else None,
        "elements_index": bundle.elements_index,
        "layout_report": report,
    }
    data_json = _safe_json_for_script(embedded_data)

    all_ok = bool(report.get("all_views_passed", False))
    first_view_checks = next(iter((report.get("views") or {}).values()), {}).get("checks", {})
    total_chk_cnt = len(first_view_checks) or 7
    status_pill = (
        f'<span class="pill pill-ok">ELK {total_chk_cnt}/{total_chk_cnt} PASS</span>'
        if all_ok
        else '<span class="pill pill-fail">几何硬检告警</span>'
    )
    first_tab = ordered_svg_views[0]

    # Dynamic sequential tab numbering 1..N (never leaves gaps like 1, 2, 4)
    tab_buttons: list[str] = []
    tab_seq = 0
    for vn in ordered_svg_views:
        tab_seq += 1
        active_cls = " active" if tab_seq == 1 else ""
        base_title = _TAB_BASE_TITLES.get(vn, positioned[vn].title or vn)
        label = f"{tab_seq}. {base_title}"
        tab_buttons.append(
            f'      <button class="tab-btn{active_cls}" data-tab="{escape(vn)}" title="{escape(vn)}">{escape(label)}</button>'
        )
    if has_grid:
        tab_seq += 1
        tab_buttons.append(
            f'      <button class="tab-btn" data-tab="GridView" title="GridView">{tab_seq}. {_TAB_BASE_TITLES["GridView"]}</button>'
        )

    view_panels: list[str] = []
    for idx, vn in enumerate(ordered_svg_views):
        active_cls = " active" if idx == 0 else ""
        view_panels.append(
            f'      <div class="view-panel{active_cls}" id="panel-{escape(vn)}">\n'
            f'        <div class="svg-viewport" data-view="{escape(vn)}">\n'
            f'          <div class="svg-stage" id="stage-{escape(vn)}">{svg_html_map[vn]}</div>\n'
            f"        </div>\n"
            f"      </div>"
        )
    if has_grid:
        view_panels.append(
            '      <div class="view-panel" id="panel-GridView">\n'
            '        <div class="grid-scroll" id="grid-container"></div>\n'
            "      </div>"
        )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{escape(bundle.package_name)} · V15 SysML 离线审阅台</title>
<style>
:root {{
  --bg: #f1f5f9;
  --panel: #ffffff;
  --border: #cbd5e1;
  --border-soft: #e2e8f0;
  --text: #0f172a;
  --muted: #475569;
  --accent: #1d4ed8;
  --code-bg: #0f172a;
  --code-fg: #e2e8f0;
  --font-sans: "Microsoft YaHei", "PingFang SC", "Noto Sans SC", "Segoe UI", Arial, sans-serif;
  --font-mono: Consolas, "Cascadia Mono", "Courier New", monospace;
}}
* {{ box-sizing: border-box; margin: 0; padding: 0; }}
html, body {{
  height: 100%; width: 100%; overflow: hidden;
  font-family: var(--font-sans); color: var(--text); background: var(--bg);
  font-size: 13px;
}}
.app {{ display: flex; flex-direction: column; height: 100vh; width: 100vw; }}
.topbar {{
  height: 48px; flex: 0 0 48px; background: #0f172a; color: #f8fafc;
  display: flex; align-items: center; justify-content: space-between;
  padding: 0 14px; gap: 12px; border-bottom: 1px solid #1e293b;
}}
.brand {{ display: flex; align-items: center; gap: 8px; min-width: 0; flex-shrink: 0; }}
.brand-title {{ font-weight: 700; font-size: 14px; color: #f8fafc; cursor: pointer; padding: 3px 6px; border-radius: 5px; }}
.brand-title:hover {{ background: #1e293b; }}
.pill {{ font-size: 11px; padding: 2px 8px; border-radius: 10px; font-weight: 600; white-space: nowrap; }}
.pill-ok {{ background: #14532d; color: #bbf7d0; }}
.pill-fail {{ background: #7f1d1d; color: #fecaca; }}
.tabs {{ display: flex; align-items: center; gap: 4px; }}
.tab-btn {{
  background: transparent; color: #cbd5e1; border: 1px solid transparent;
  padding: 6px 11px; border-radius: 6px; cursor: pointer; font-family: inherit;
  font-size: 12px; font-weight: 600;
}}
.tab-btn:hover {{ background: #1e293b; color: #fff; }}
.tab-btn.active {{ background: #1d4ed8; color: #fff; border-color: #3b82f6; }}
.zoom-bar {{ display: flex; align-items: center; gap: 4px; }}
.tool-btn {{
  background: #1e293b; color: #e2e8f0; border: 1px solid #334155;
  padding: 4px 8px; border-radius: 5px; cursor: pointer; font-size: 12px; font-family: inherit;
}}
.tool-btn:hover {{ background: #334155; }}
.zoom-val {{ min-width: 44px; text-align: center; font-family: var(--font-mono); font-size: 11.5px; color: #94a3b8; }}
.workspace {{ flex: 1 1 auto; display: flex; min-height: 0; overflow: hidden; }}
.pane-left {{
  width: 265px; flex: 0 0 265px; background: var(--panel);
  border-right: 1px solid var(--border); display: flex; flex-direction: column; min-height: 0;
}}
.pane-head {{
  padding: 8px 12px; font-weight: 700; font-size: 12px; color: #1e293b;
  background: #f8fafc; border-bottom: 1px solid var(--border-soft);
  display: flex; align-items: center; justify-content: space-between;
}}
.search-box {{ padding: 6px 8px; border-bottom: 1px solid var(--border-soft); }}
.search-box input {{ width: 100%; padding: 5px 8px; border: 1px solid var(--border); border-radius: 5px; font-size: 12px; }}
.tree-scroll {{ flex: 1; overflow: auto; padding: 6px 4px; }}
.tree-row {{
  display: flex; align-items: center; gap: 4px; padding: 3px 6px; border-radius: 4px;
  cursor: pointer; white-space: nowrap; font-size: 12px;
}}
.tree-row:hover {{ background: #f1f5f9; }}
.tree-row.selected {{ background: #dbeafe; color: #1e3a8a; font-weight: 600; }}
.tree-toggle {{ width: 14px; text-align: center; color: #64748b; font-size: 10px; }}
.tree-kind {{ font-size: 9.5px; font-weight: 700; padding: 1px 4px; border-radius: 3px; font-family: var(--font-mono); background: #e2e8f0; color: #334155; }}
.tree-zh {{ color: #64748b; font-size: 11px; margin-left: 3px; }}
.tree-line {{ margin-left: auto; font-size: 10px; color: #94a3b8; font-family: var(--font-mono); padding-left: 6px; }}
.tree-children {{ margin-left: 14px; border-left: 1px dashed #e2e8f0; padding-left: 3px; }}
.tree-children.collapsed {{ display: none; }}
.pane-center {{ flex: 1 1 auto; position: relative; min-width: 0; min-height: 0; background: #f8fafc; overflow: hidden; display: flex; flex-direction: column; }}
.view-panel {{ display: none; flex: 1; min-height: 0; position: relative; overflow: hidden; }}
.view-panel.active {{ display: flex; flex-direction: column; }}
.svg-viewport {{
  flex: 1; width: 100%; height: 100%; overflow: hidden; cursor: grab; position: relative;
  background-image: radial-gradient(#cbd5e1 0.7px, transparent 0.7px);
  background-size: 18px 18px;
}}
.svg-viewport.dragging {{ cursor: grabbing; }}
.svg-stage {{ position: absolute; top: 0; left: 0; transform-origin: 0 0; }}
.{CLICKABLE_CLASS} {{ cursor: pointer; }}
.{CLICKABLE_CLASS}:hover .v14-box-outline, .{CLICKABLE_CLASS}:hover .v14-port-box {{ stroke: #2563eb; stroke-width: 2.4; }}
.{CLICKABLE_CLASS}:hover .v14-edge-line {{ stroke-width: 3.0; }}
.v14-selected .v14-box-outline, .v14-selected .v14-box {{ stroke: #2563eb !important; stroke-width: 3.2 !important; filter: drop-shadow(0 0 6px rgba(37,99,235,0.55)); }}
.v14-selected .v14-port-box {{ fill: #dbeafe !important; stroke: #2563eb !important; stroke-width: 2.6 !important; }}
.v14-selected .v14-edge-line {{ stroke: #2563eb !important; stroke-width: 3.4 !important; }}
.grid-scroll {{ flex: 1; overflow: auto; padding: 14px 16px; background: #f8fafc; }}
.grid-summary-bar {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 10px; padding: 8px 10px; background: #fff; border: 1px solid var(--border); border-radius: 6px; }}
.grid-filter-bar {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 10px; }}
.grid-filter-bar input, .grid-filter-bar select {{ padding: 4px 8px; border: 1px solid var(--border); border-radius: 5px; font-size: 12px; background: #fff; }}
.grid-section-title {{ font-size: 13px; font-weight: 700; color: #0f172a; margin: 12px 0 8px 0; }}
table.v14-table {{ width: 100%; border-collapse: collapse; background: #fff; border: 1px solid var(--border); font-size: 12px; margin-bottom: 14px; }}
table.v14-table th {{ background: #f1f5f9; color: #334155; text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--border); font-weight: 700; }}
table.v14-table td {{ padding: 5px 8px; border-bottom: 1px solid var(--border-soft); vertical-align: top; }}
table.v14-table tr:hover td {{ background: #f8fafc; cursor: pointer; }}
table.v14-table tr.selected td {{ background: #dbeafe; }}
.pane-right {{
  width: 330px; flex: 0 0 330px; background: var(--panel);
  border-left: 1px solid var(--border); display: flex; flex-direction: column; min-height: 0;
}}
.detail-scroll {{ flex: 1; overflow: auto; padding: 12px; }}
.detail-card {{ margin-bottom: 12px; }}
.detail-stereo {{ font-size: 11px; color: #64748b; }}
.detail-title {{ font-size: 15px; font-weight: 700; color: #0f172a; margin: 2px 0; }}
.detail-zh {{ font-size: 12.5px; color: #334155; margin-bottom: 6px; }}
.detail-meta {{ display: flex; flex-wrap: wrap; gap: 5px; margin-bottom: 8px; }}
.detail-sec-h {{ font-size: 11.5px; font-weight: 700; color: #334155; margin: 12px 0 6px 0; padding-bottom: 3px; border-bottom: 1px solid var(--border-soft); }}
.kv-row {{ padding: 5px 6px; border-radius: 4px; border: 1px solid var(--border-soft); margin-bottom: 5px; background: #f8fafc; }}
.kv-row.clickable:hover {{ background: #eff6ff; border-color: #93c5fd; cursor: pointer; }}
.kv-top {{ display: flex; justify-content: space-between; gap: 6px; }}
.kv-name {{ font-weight: 600; color: #0f172a; font-size: 12px; }}
.kv-val {{ font-family: var(--font-mono); color: #1e40af; font-size: 11.5px; font-weight: 600; }}
.kv-sub {{ font-size: 11px; color: #475569; margin-top: 2px; line-height: 1.4; }}
.tag {{ display: inline-block; padding: 1px 6px; border-radius: 9px; font-size: 10.5px; font-weight: 600; margin: 1px 2px 1px 0; }}
.tag-ok {{ background: #dcfce7; color: #166534; }}
.tag-lock {{ background: #ffe4e6; color: #9f1239; }}
.tag-eq {{ background: #fef3c7; color: #92400e; }}
.tag-formula {{ background: #e0f2fe; color: #075985; }}
.tag-default {{ background: #f1f5f9; color: #475569; }}
.jump-btn {{ padding: 2px 8px; border-radius: 4px; border: 1px solid #93c5fd; background: #eff6ff; color: #1d4ed8; font-size: 11px; cursor: pointer; }}
.mono {{ font-family: var(--font-mono); font-size: 11.5px; }}
.pane-bottom {{
  height: 220px; flex: 0 0 220px; background: var(--code-bg); color: var(--code-fg);
  border-top: 2px solid #334155; display: flex; flex-direction: column; min-height: 0;
}}
.pane-bottom.collapsed {{ height: 32px; flex: 0 0 32px; }}
.source-head {{
  height: 32px; flex: 0 0 32px; background: #1e293b; padding: 0 12px;
  display: flex; align-items: center; justify-content: space-between; font-size: 12px;
  border-bottom: 1px solid #334155;
}}
.source-hint {{ color: #94a3b8; font-size: 11px; }}
.source-scroll {{ flex: 1; overflow: auto; font-family: var(--font-mono); font-size: 12px; line-height: 1.52; padding: 6px 0; }}
.code-line {{ display: flex; padding: 0 12px 0 0; cursor: pointer; white-space: pre; }}
.code-line:hover {{ background: rgba(148,163,184,0.12); }}
.code-line.line-active {{ background: rgba(37,99,235,0.34); border-left: 3px solid #60a5fa; }}
.code-line .ln {{ width: 46px; flex: 0 0 46px; text-align: right; padding-right: 12px; color: #64748b; user-select: none; }}
.code-line.line-active .ln {{ color: #93c5fd; font-weight: 700; }}
.tok-kw {{ color: #93c5fd; font-weight: 600; }}
.tok-str {{ color: #86efac; }}
.tok-com {{ color: #94a3b8; font-style: italic; }}
.tok-meta {{ color: #fbbf24; font-weight: 600; }}
.tok-short {{ color: #f472b6; font-weight: 600; }}
.tok-op {{ color: #38bdf8; font-weight: 700; }}
.tok-num {{ color: #fda4af; }}
</style>
</head>
<body>
<div class="app">
  <header class="topbar">
    <div class="brand">
      <span class="brand-title" id="btn-overview">{escape(bundle.package_name)}</span>
      {status_pill}
    </div>
    <nav class="tabs" role="tablist">
{chr(10).join(tab_buttons)}
    </nav>
    <div class="zoom-bar" id="zoom-bar">
      <button class="tool-btn" id="btn-zoom-out" title="缩小">−</button>
      <span class="zoom-val" id="zoom-val">100%</span>
      <button class="tool-btn" id="btn-zoom-in" title="放大">+</button>
      <button class="tool-btn" id="btn-zoom-fit" title="适应窗口">适应</button>
      <button class="tool-btn" id="btn-zoom-reset" title="重置 1:1">1:1</button>
    </div>
  </header>

  <main class="workspace">
    <aside class="pane-left">
      <div class="pane-head">
        <span>模型元素目录</span>
        <button class="jump-btn" id="btn-expand-all">全部展开</button>
      </div>
      <div class="search-box">
        <input type="text" id="tree-search" placeholder="搜索部件 / 端口 / 接口 / 需求..." />
      </div>
      <div class="tree-scroll" id="browser-tree"></div>
    </aside>

    <section class="pane-center">
{chr(10).join(view_panels)}
    </section>

    <aside class="pane-right">
      <div class="pane-head">
        <span>元素详情与几何报告</span>
        <span id="sel-badge" class="mono" style="font-size:10.5px;color:#64748b;">总览</span>
      </div>
      <div class="detail-scroll" id="detail-panel"></div>
    </aside>
  </main>

  <section class="pane-bottom" id="source-pane">
    <div class="source-head">
      <div>
        <strong>model.sysml</strong>
        <span class="source-hint" id="source-status">（只读 · 点图/树高亮源码，点源码行反向定位图元）</span>
      </div>
      <button class="tool-btn" id="btn-toggle-source">折叠源码</button>
    </div>
    <div class="source-scroll" id="source-scroll">
{source_html}
    </div>
  </section>
</div>

<script id="v15-data" type="application/json">{data_json}</script>
<script>
(function() {{
  "use strict";
  const DATA = JSON.parse(document.getElementById("v15-data").textContent);
  const ELEMENTS = DATA.elements_index || {{}};
  const SVG_VIEWS = DATA.svg_views || [];
  let activeTab = {json.dumps(first_tab)};
  let selectedId = null;
  let gridKeyword = "";
  let gridLockedOnly = false;
  let gridReqFilter = "ALL";

  const viewState = {{}};
  for (const v of SVG_VIEWS) {{
    viewState[v] = {{ scale: 1, tx: 16, ty: 16, initialized: false }};
  }}

  function esc(s) {{
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }}

  function applyTransform(vn) {{
    const st = viewState[vn];
    const stage = document.getElementById("stage-" + vn);
    if (!stage || !st) return;
    stage.style.transform = "translate(" + st.tx + "px," + st.ty + "px) scale(" + st.scale + ")";
    if (vn === activeTab) document.getElementById("zoom-val").textContent = Math.round(st.scale * 100) + "%";
  }}

  function fitView(vn) {{
    const vp = document.querySelector('.svg-viewport[data-view="' + vn + '"]');
    const stage = document.getElementById("stage-" + vn);
    const svg = stage ? stage.querySelector("svg") : null;
    if (!vp || !svg) return;
    const vw = vp.clientWidth || 800;
    const vh = vp.clientHeight || 500;
    const sw = parseFloat(svg.getAttribute("width")) || 800;
    const sh = parseFloat(svg.getAttribute("height")) || 500;
    const scale = Math.min(1.15, Math.max(0.2, Math.min((vw - 24) / sw, (vh - 24) / sh)));
    viewState[vn] = {{ scale, tx: Math.max(12, (vw - sw * scale) / 2), ty: Math.max(12, (vh - sh * scale) / 2), initialized: true }};
    applyTransform(vn);
  }}

  function resetView(vn) {{
    viewState[vn] = {{ scale: 1, tx: 16, ty: 16, initialized: true }};
    applyTransform(vn);
  }}

  function zoomBy(vn, factor, cx, cy) {{
    const st = viewState[vn];
    if (!st) return;
    const ns = Math.min(4.0, Math.max(0.15, st.scale * factor));
    const ratio = ns / st.scale;
    st.tx = cx - (cx - st.tx) * ratio;
    st.ty = cy - (cy - st.ty) * ratio;
    st.scale = ns;
    applyTransform(vn);
  }}

  for (const v of SVG_VIEWS) {{
    const vp = document.querySelector('.svg-viewport[data-view="' + v + '"]');
    if (!vp) continue;
    vp.addEventListener("wheel", (e) => {{
      e.preventDefault();
      const rect = vp.getBoundingClientRect();
      zoomBy(v, e.deltaY < 0 ? 1.12 : 0.89, e.clientX - rect.left, e.clientY - rect.top);
    }}, {{ passive: false }});

    let dragging = false, moved = false, sx = 0, sy = 0, stx = 0, sty = 0;
    vp.addEventListener("mousedown", (e) => {{
      if (e.button !== 0) return;
      dragging = true; moved = false; sx = e.clientX; sy = e.clientY;
      stx = viewState[v].tx; sty = viewState[v].ty;
      vp.classList.add("dragging");
    }});
    window.addEventListener("mousemove", (e) => {{
      if (!dragging) return;
      const dx = e.clientX - sx, dy = e.clientY - sy;
      if (Math.abs(dx) > 4 || Math.abs(dy) > 4) moved = true;
      if (moved) {{ viewState[v].tx = stx + dx; viewState[v].ty = sty + dy; applyTransform(v); }}
    }});
    window.addEventListener("mouseup", () => {{
      if (dragging) {{ dragging = false; vp.classList.remove("dragging"); }}
    }});
    vp.addEventListener("click", (e) => {{
      if (moved) return;
      const target = e.target.closest(".{CLICKABLE_CLASS}");
      if (target) {{
        const sid = target.getAttribute("{ATTR_SYSML_ID}");
        if (sid) selectElement(sid, {{ from: "svg" }});
      }}
    }});
  }}

  document.getElementById("btn-zoom-in").addEventListener("click", () => {{
    if (!SVG_VIEWS.includes(activeTab)) return;
    const vp = document.querySelector('.svg-viewport[data-view="' + activeTab + '"]');
    zoomBy(activeTab, 1.2, vp.clientWidth / 2, vp.clientHeight / 2);
  }});
  document.getElementById("btn-zoom-out").addEventListener("click", () => {{
    if (!SVG_VIEWS.includes(activeTab)) return;
    const vp = document.querySelector('.svg-viewport[data-view="' + activeTab + '"]');
    zoomBy(activeTab, 0.82, vp.clientWidth / 2, vp.clientHeight / 2);
  }});
  document.getElementById("btn-zoom-fit").addEventListener("click", () => {{
    if (SVG_VIEWS.includes(activeTab)) fitView(activeTab);
  }});
  document.getElementById("btn-zoom-reset").addEventListener("click", () => {{
    if (SVG_VIEWS.includes(activeTab)) resetView(activeTab);
  }});

  function switchTab(tabName) {{
    activeTab = tabName;
    document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b.getAttribute("data-tab") === tabName));
    document.querySelectorAll(".view-panel").forEach((p) => p.classList.toggle("active", p.id === "panel-" + tabName));
    const isSvg = SVG_VIEWS.includes(tabName);
    document.getElementById("zoom-bar").style.visibility = isSvg ? "visible" : "hidden";
    if (isSvg) {{
      if (!viewState[tabName].initialized) fitView(tabName);
      else applyTransform(tabName);
    }} else if (tabName === "GridView") {{
      renderGridView();
    }}
  }}
  document.querySelectorAll(".tab-btn").forEach((b) => b.addEventListener("click", () => switchTab(b.getAttribute("data-tab"))));

  const treeRootEl = document.getElementById("browser-tree");
  function renderTreeNode(node, depth) {{
    const wrap = document.createElement("div");
    wrap.className = "tree-item";
    wrap.dataset.sysmlId = node.sysml_id;
    wrap.dataset.searchText = (node.label + " " + (node.zh_label || "") + " " + node.sysml_id).toLowerCase();

    const row = document.createElement("div");
    row.className = "tree-row";
    row.setAttribute("{ATTR_SYSML_ID}", node.sysml_id);
    const hasKids = Array.isArray(node.children) && node.children.length > 0;

    const tog = document.createElement("span");
    tog.className = "tree-toggle";
    tog.textContent = hasKids ? "▾" : "•";
    row.appendChild(tog);

    const kbadge = document.createElement("span");
    kbadge.className = "tree-kind";
    kbadge.textContent = (node.kind || "EL").slice(0, 4).toUpperCase();
    row.appendChild(kbadge);

    const lbl = document.createElement("span");
    lbl.textContent = node.label;
    row.appendChild(lbl);

    if (node.zh_label && node.zh_label !== node.label) {{
      const zh = document.createElement("span");
      zh.className = "tree-zh";
      zh.textContent = node.zh_label.length > 14 ? node.zh_label.slice(0, 14) + "…" : node.zh_label;
      row.appendChild(zh);
    }}
    const ln = document.createElement("span");
    ln.className = "tree-line";
    ln.textContent = "L" + node.start_line;
    row.appendChild(ln);

    wrap.appendChild(row);
    if (hasKids) {{
      const kidsDiv = document.createElement("div");
      kidsDiv.className = "tree-children" + (depth >= 2 ? " collapsed" : "");
      if (depth >= 2) tog.textContent = "▸";
      for (const ch of node.children) kidsDiv.appendChild(renderTreeNode(ch, depth + 1));
      wrap.appendChild(kidsDiv);
      tog.addEventListener("click", (e) => {{
        e.stopPropagation();
        const col = kidsDiv.classList.toggle("collapsed");
        tog.textContent = col ? "▸" : "▾";
      }});
    }}
    row.addEventListener("click", () => selectElement(node.sysml_id, {{ from: "tree" }}));
    return wrap;
  }}
  if (DATA.browser_tree) treeRootEl.appendChild(renderTreeNode(DATA.browser_tree, 0));

  document.getElementById("btn-expand-all").addEventListener("click", () => {{
    treeRootEl.querySelectorAll(".tree-children").forEach((c) => c.classList.remove("collapsed"));
    treeRootEl.querySelectorAll(".tree-toggle").forEach((t) => {{ if (t.textContent === "▸") t.textContent = "▾"; }});
  }});

  // Pure JS substring matching (immune to CSS selector injection from ], [, \\, quotes)
  function filterTreeItems(query) {{
    const q = String(query || "").trim().toLowerCase();
    const items = treeRootEl.querySelectorAll(".tree-item");
    items.forEach((it) => {{
      if (!q) {{
        it.style.display = "";
        return;
      }}
      const selfText = String(it.dataset.searchText || "");
      let hit = selfText.includes(q);
      if (!hit) {{
        const descendants = it.querySelectorAll(".tree-item");
        for (let idx = 0; idx < descendants.length; idx++) {{
          if (String(descendants[idx].dataset.searchText || "").includes(q)) {{
            hit = true;
            break;
          }}
        }}
      }}
      it.style.display = hit ? "" : "none";
      if (hit) {{
        const kids = it.querySelector(":scope > .tree-children");
        if (kids) kids.classList.remove("collapsed");
      }}
    }});
  }}
  document.getElementById("tree-search").addEventListener("input", (e) => filterTreeItems(e.target.value));

  function renderOverviewDetail() {{
    const panel = document.getElementById("detail-panel");
    document.getElementById("sel-badge").textContent = "模型总览";
    const rep = DATA.layout_report || {{}};
    let html = '<div class="detail-card">' +
      '<div class="detail-stereo">«package» V15 SysML 模型总览</div>' +
      '<div class="detail-title">' + esc(DATA.package_name) + '</div>' +
      '<div class="detail-zh">' + esc(DATA.doc) + '</div>' +
      '<div class="detail-meta">' +
      '<span class="tag tag-formula">' + esc(DATA.backend_hint || "Generic") + '</span>' +
      '<span class="tag tag-default">' + esc(DATA.mode) + '</span>' +
      '<span class="tag tag-ok">ELK ' + esc(rep.elkjs_version || "0.12.2") + ' · seed=' + esc(rep.random_seed || "1") + '</span>' +
      '</div></div>';

    html += '<div class="detail-sec-h">几何硬检与可读性报告</div>';
    for (const [vname, vr] of Object.entries(rep.views || {{}})) {{
      const chkEntries = Object.entries(vr.checks || {{}});
      const passCnt = chkEntries.filter(([, c]) => c && c.passed).length;
      const totCnt = chkEntries.length || 7;
      const advEntries = Object.entries(vr.advisories || {{}});
      const advWarnCnt = advEntries.reduce((acc, [, a]) => acc + ((a && a.violation_count) || 0), 0);
      html += '<div class="kv-row">' +
        '<div class="kv-top"><span class="kv-name">' + esc(vname) + '</span>' +
        '<span class="tag ' + (vr.all_passed ? "tag-ok" : "tag-lock") + '">' +
        (vr.all_passed ? (passCnt + "/" + totCnt + " PASS") : "FAIL") + '</span></div>' +
        '<div class="kv-sub">节点 ' + vr.node_count + ' · 端口 ' + vr.port_count + ' · 连线 ' + vr.edge_count +
        ' · ' + vr.canvas_width + '×' + vr.canvas_height + ' · ' + vr.layout_ms + ' ms' +
        (advWarnCnt > 0 ? ' · 可读性提示 ' + advWarnCnt + ' 项' : '') + '</div></div>';
    }}
    panel.innerHTML = html;
  }}

  function renderElementDetail(sysmlId) {{
    const el = ELEMENTS[sysmlId];
    if (!el) {{ renderOverviewDetail(); return; }}
    const panel = document.getElementById("detail-panel");
    document.getElementById("sel-badge").textContent = el.short_name || el.kind;

    let badgesHtml = "";
    for (const b of (el.badges || [])) {{
      const cls = b.kind === "locked" || b.kind === "judge_fail" ? "tag-lock" :
        (b.kind === "equivalent" ? "tag-eq" : (b.kind === "judge_pass" ? "tag-ok" : "tag-formula"));
      badgesHtml += '<span class="tag ' + cls + '">' + esc(b.text) + '</span>';
    }}
    let viewBtns = "";
    for (const vn of (el.views || [])) {{
      if (SVG_VIEWS.includes(vn)) viewBtns += '<button class="jump-btn" data-jump-view="' + esc(vn) + '">在 ' + esc(vn) + ' 查看</button>';
    }}

    let html = '<div class="detail-card">' +
      '<div class="detail-stereo">' + esc(el.stereotype || "") + ' · <span class="mono">' + esc(el.sysml_id) + '</span></div>' +
      '<div class="detail-title">' + (el.short_name ? "&lt;" + esc(el.short_name) + "&gt; " : "") + esc(el.en_name || "") + '</div>' +
      (el.zh_name ? '<div class="detail-zh">' + esc(el.zh_name) + '</div>' : '') +
      (el.doc && el.doc !== el.zh_name ? '<div class="kv-sub" style="margin-bottom:6px;">' + esc(el.doc) + '</div>' : '') +
      '<div class="detail-meta">' + badgesHtml +
      '<span class="tag tag-default mono">L' + el.start_line + '–L' + el.end_line + '</span></div>' +
      (viewBtns ? '<div class="detail-meta">' + viewBtns + '</div>' : '') +
      '</div>';

    if (el.kind === "requirement" || el.kind === "verification") {{
      html += '<div class="detail-sec-h">需求 / 验证追踪详情</div>';
      const detailRows = [
        ["约束表达式", el.constraint_expr],
        ["Judge 指标键", el.judge_metric_key],
        ["验证状态", el.verify_status],
        ["实测值", el.measured_value],
        ["裕度 Margin", el.margin != null ? String(el.margin) : ""],
        ["满足对象", Array.isArray(el.satisfied_by) ? el.satisfied_by.join(", ") : (el.satisfied_by || "")],
        ["验证用例", Array.isArray(el.verified_by) ? el.verified_by.join(", ") : (el.verified_by || "")],
        ["覆盖需求", Array.isArray(el.verified_reqs) ? el.verified_reqs.join(", ") : ""],
      ];
      for (const [k, v] of detailRows) {{
        if (!v) continue;
        html += '<div class="kv-row"><div class="kv-top"><span class="kv-name">' + esc(k) +
          '</span><span class="kv-val">' + esc(v) + '</span></div></div>';
      }}
    }}

    if (el.attributes && el.attributes.length > 0) {{
      html += '<div class="detail-sec-h">参数属性（' + el.attributes.length + ' 项）</div>';
      for (const a of el.attributes) {{
        html += '<div class="kv-row clickable" data-sline="' + a.start_line + '" data-eline="' + a.end_line + '">' +
          '<div class="kv-top"><span class="kv-name">' + esc(a.attr_name) + '</span>' +
          '<span class="kv-val">' + esc(a.value_text) + (a.unit ? ' ' + esc(a.unit) : '') + '</span></div>' +
          '<div class="kv-sub">' +
          (a.origin_level ? '<span class="tag tag-formula">来源 ' + esc(a.origin_level) + '</span>' : '') +
          (a.locked ? '<span class="tag tag-lock">🔒 @Locked</span>' : '') +
          '</div></div>';
      }}
    }}
    panel.innerHTML = html;

    panel.querySelectorAll("[data-jump-view]").forEach((btn) => {{
      btn.addEventListener("click", () => {{
        switchTab(btn.getAttribute("data-jump-view"));
        highlightSvg(el.parent_sysml_id || el.sysml_id);
      }});
    }});
    panel.querySelectorAll("[data-sline]").forEach((row) => {{
      row.addEventListener("click", () => {{
        highlightSourceLines(parseInt(row.getAttribute("data-sline"), 10), parseInt(row.getAttribute("data-eline"), 10), true);
      }});
    }});
  }}

  function highlightSvg(sysmlId) {{
    document.querySelectorAll(".{CLICKABLE_CLASS}.v14-selected").forEach((n) => n.classList.remove("v14-selected"));
    if (!sysmlId) return;
    const elInfo = ELEMENTS[sysmlId];
    const targetIds = [sysmlId];
    if (elInfo && elInfo.parent_sysml_id) targetIds.push(elInfo.parent_sysml_id);
    for (const tid of targetIds) {{
      document.querySelectorAll(".{CLICKABLE_CLASS}").forEach((n) => {{
        if (n.getAttribute("{ATTR_SYSML_ID}") === tid) n.classList.add("v14-selected");
      }});
    }}
  }}

  function highlightTree(sysmlId) {{
    treeRootEl.querySelectorAll(".tree-row.selected").forEach((r) => r.classList.remove("selected"));
    if (!sysmlId) return;
    let row = null;
    treeRootEl.querySelectorAll(".tree-row").forEach((r) => {{
      if (r.getAttribute("{ATTR_SYSML_ID}") === sysmlId) row = r;
    }});
    if (row) {{
      row.classList.add("selected");
      let cur = row.parentElement;
      while (cur && cur !== treeRootEl) {{
        if (cur.classList && cur.classList.contains("tree-children")) cur.classList.remove("collapsed");
        cur = cur.parentElement;
      }}
      row.scrollIntoView({{ behavior: "smooth", block: "nearest" }});
    }}
  }}

  function highlightSourceLines(startLine, endLine, doScroll) {{
    const srcEl = document.getElementById("source-scroll");
    srcEl.querySelectorAll(".code-line.line-active").forEach((l) => l.classList.remove("line-active"));
    if (!startLine || startLine < 1) return;
    const s = startLine, e = Math.max(startLine, endLine || startLine);
    let firstEl = null;
    for (let ln = s; ln <= e; ln++) {{
      const el = srcEl.querySelector('.code-line[data-line="' + ln + '"]');
      if (el) {{ el.classList.add("line-active"); if (!firstEl) firstEl = el; }}
    }}
    document.getElementById("source-status").textContent = " · 已定位 L" + s + (e > s ? "–L" + e : "");
    if (doScroll && firstEl) {{
      document.getElementById("source-pane").classList.remove("collapsed");
      document.getElementById("btn-toggle-source").textContent = "折叠源码";
      firstEl.scrollIntoView({{ behavior: "smooth", block: "center" }});
    }}
  }}

  function renderGridView() {{
    const container = document.getElementById("grid-container");
    const gv = DATA.grid_view;
    if (!container || !gv) return;
    const allParams = gv.parameters || [];
    const allReqs = gv.requirements || [];
    const lockedCnt = allParams.filter((p) => p.locked).length;
    const passReqCnt = allReqs.filter((r) => r.verify_status === "PASS").length;
    const failReqCnt = allReqs.filter((r) => r.verify_status === "FAIL").length;

    const kw = gridKeyword.trim().toLowerCase();
    const params = allParams.filter((p) => {{
      if (gridLockedOnly && !p.locked) return false;
      if (!kw) return true;
      const hay = (p.owner_short + " " + p.owner_name + " " + p.attr_path + " " + p.zh_label + " " + p.source_category + " " + (p.origin_level || "")).toLowerCase();
      return hay.includes(kw);
    }});
    const reqs = allReqs.filter((r) => {{
      if (gridReqFilter !== "ALL" && (r.verify_status || "NOT_RUN") !== gridReqFilter) return false;
      if (!kw) return true;
      const hay = (r.short_name + " " + r.def_name + " " + r.doc + " " + r.constraint_expr + " " + r.judge_metric_key).toLowerCase();
      return hay.includes(kw);
    }});

    let html = '<div class="grid-summary-bar">' +
      '<span class="tag tag-formula">参数总数 ' + allParams.length + '</span>' +
      '<span class="tag tag-lock">🔒 锁定 ' + lockedCnt + '</span>' +
      '<span class="tag tag-default">需求总数 ' + allReqs.length + '</span>' +
      '<span class="tag tag-ok">PASS ' + passReqCnt + '</span>' +
      (failReqCnt > 0 ? '<span class="tag tag-lock">FAIL ' + failReqCnt + '</span>' : '') +
      '</div>';

    html += '<div class="grid-filter-bar">' +
      '<input type="text" id="grid-kw" placeholder="按关键字筛选参数 / 需求..." value="' + esc(gridKeyword) + '" />' +
      '<label style="font-size:12px;"><input type="checkbox" id="grid-locked-only" ' + (gridLockedOnly ? "checked" : "") + ' /> 仅看 @Locked</label>' +
      '<select id="grid-req-status">' +
      '<option value="ALL"' + (gridReqFilter === "ALL" ? " selected" : "") + '>全部需求状态</option>' +
      '<option value="PASS"' + (gridReqFilter === "PASS" ? " selected" : "") + '>PASS</option>' +
      '<option value="FAIL"' + (gridReqFilter === "FAIL" ? " selected" : "") + '>FAIL</option>' +
      '<option value="NOT_RUN"' + (gridReqFilter === "NOT_RUN" ? " selected" : "") + '>NOT_RUN</option>' +
      '<option value="UNVERIFIED"' + (gridReqFilter === "UNVERIFIED" ? " selected" : "") + '>UNVERIFIED</option>' +
      '</select></div>';

    html += '<div class="grid-section-title">一、参数明细（显示 ' + params.length + ' / ' + allParams.length + ' 项）</div>';
    html += '<table class="v14-table"><thead><tr><th>部件</th><th>属性路径</th><th>中文名</th><th>当前值</th><th>模式</th><th>标记</th><th>来源</th><th>行号</th></tr></thead><tbody>';
    for (const p of params) {{
      const isSel = selectedId === p.sysml_id;
      const srcTxt = p.origin_level ? (p.origin_level + (p.origin_ref ? " · " + p.origin_ref : "")) : (p.source_category || "");
      html += '<tr class="' + (isSel ? "selected" : "") + '" {ATTR_SYSML_ID}="' + esc(p.sysml_id) + '">' +
        '<td><strong>' + esc(p.owner_short || "") + '</strong> ' + esc(p.owner_name || "") + '</td>' +
        '<td class="mono">' + esc(p.attr_path || "") + '</td>' +
        '<td>' + esc(p.zh_label || "") + '</td>' +
        '<td class="mono"><strong>' + esc(p.value_text || "") + '</strong> ' + esc(p.unit || "") + '</td>' +
        '<td><span class="tag tag-formula">' + esc(p.value_mode || "") + '</span></td>' +
        '<td>' + (p.locked ? '<span class="tag tag-lock">🔒 锁定</span>' : '') + (p.equivalent_badge ? '<span class="tag tag-eq">' + esc(p.equivalent_badge) + '</span>' : '') + '</td>' +
        '<td>' + esc(srcTxt) + '</td>' +
        '<td class="mono">L' + (p.start_line || 1) + '</td></tr>';
    }}
    html += '</tbody></table>';

    html += '<div class="grid-section-title">二、需求与验证追踪（显示 ' + reqs.length + ' / ' + allReqs.length + ' 项）</div>';
    html += '<table class="v14-table"><thead><tr><th>ID</th><th>定义</th><th>说明</th><th>约束</th><th>指标键</th><th>状态 / 实测</th><th>行号</th></tr></thead><tbody>';
    for (const r of reqs) {{
      const isSel = selectedId === r.sysml_id;
      const stCls = r.verify_status === "PASS" ? "tag-ok" : (r.verify_status === "FAIL" ? "tag-lock" : "tag-default");
      html += '<tr class="' + (isSel ? "selected" : "") + '" {ATTR_SYSML_ID}="' + esc(r.sysml_id) + '">' +
        '<td class="mono"><strong>' + esc(r.short_name || "") + '</strong></td>' +
        '<td>' + esc(r.def_name || "") + '</td>' +
        '<td>' + esc(r.doc || "") + '</td>' +
        '<td class="mono">' + esc(r.constraint_expr || "") + '</td>' +
        '<td class="mono">' + esc(r.judge_metric_key || "") + '</td>' +
        '<td><span class="tag ' + stCls + '">' + esc(r.verify_status || "NOT_RUN") + '</span> ' + esc(r.measured_value || "") + '</td>' +
        '<td class="mono">L' + (r.start_line || 1) + '</td></tr>';
    }}
    html += '</tbody></table>';
    container.innerHTML = html;

    const kwEl = document.getElementById("grid-kw");
    if (kwEl) {{
      kwEl.addEventListener("input", (e) => {{
        gridKeyword = e.target.value;
        const pos = e.target.selectionStart;
        renderGridView();
        const kwAgain = document.getElementById("grid-kw");
        if (kwAgain) {{ kwAgain.focus(); try {{ kwAgain.setSelectionRange(pos, pos); }} catch (_err) {{}} }}
      }});
    }}
    const lkEl = document.getElementById("grid-locked-only");
    if (lkEl) lkEl.addEventListener("change", (e) => {{ gridLockedOnly = !!e.target.checked; renderGridView(); }});
    const stEl = document.getElementById("grid-req-status");
    if (stEl) stEl.addEventListener("change", (e) => {{ gridReqFilter = e.target.value; renderGridView(); }});

    container.querySelectorAll('tr[{ATTR_SYSML_ID}]').forEach((tr) => {{
      tr.addEventListener("click", () => selectElement(tr.getAttribute("{ATTR_SYSML_ID}"), {{ from: "grid" }}));
    }});
  }}

  function selectElement(sysmlId, opts) {{
    opts = opts || {{}};
    selectedId = sysmlId;
    const el = ELEMENTS[sysmlId];
    highlightSvg(sysmlId);
    highlightTree(sysmlId);
    renderElementDetail(sysmlId);
    if (el) highlightSourceLines(el.start_line, el.end_line, opts.from !== "source");
    if (DATA.has_grid && activeTab === "GridView") renderGridView();
  }}

  function findElementByLine(lineNum) {{
    let best = null, bestSpan = Infinity;
    for (const el of Object.values(ELEMENTS)) {{
      if (lineNum >= el.start_line && lineNum <= el.end_line) {{
        const spanLen = (el.end_line - el.start_line) + (el.kind === "attribute" ? 0.1 : 0.0);
        if (spanLen < bestSpan) {{ bestSpan = spanLen; best = el; }}
      }}
    }}
    return best;
  }}

  document.getElementById("source-scroll").addEventListener("click", (e) => {{
    const lineEl = e.target.closest(".code-line");
    if (!lineEl) return;
    const ln = parseInt(lineEl.getAttribute("data-line"), 10);
    const hit = findElementByLine(ln);
    if (hit) {{
      const views = hit.views || [];
      if (SVG_VIEWS.includes(activeTab) && views.length > 0 && !views.includes(activeTab)) {{
        switchTab(views[0]);
      }}
      selectElement(hit.sysml_id, {{ from: "source" }});
      highlightSourceLines(hit.start_line, hit.end_line, false);
    }} else {{
      highlightSourceLines(ln, ln, false);
    }}
  }});

  document.getElementById("btn-toggle-source").addEventListener("click", () => {{
    const pane = document.getElementById("source-pane");
    const col = pane.classList.toggle("collapsed");
    document.getElementById("btn-toggle-source").textContent = col ? "展开源码" : "折叠源码";
  }});

  document.getElementById("btn-overview").addEventListener("click", () => {{
    selectedId = null;
    highlightSvg(null);
    highlightTree(null);
    highlightSourceLines(0, 0, false);
    renderOverviewDetail();
  }});

  if (DATA.has_grid) renderGridView();
  renderOverviewDetail();
  requestAnimationFrame(() => fitView(activeTab));
}})();
</script>
</body>
</html>
"""


__all__ = ["render_html_preview"]
