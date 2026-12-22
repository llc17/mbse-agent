"""100% offline self-contained single-page HTML preview (`preview.html`) generator.

Zero external JS/CSS/font links, zero CDN URLs, zero ``http://`` / ``https://`` references.
Layout:
- Left pane: ``BrowserView`` collapsible model tree with search & click selection.
- Center pane: 4-view switcher (``GeneralView`` / ``InterconnectionView`` / ``RequirementView`` / ``GridView``),
  with smooth mouse-wheel zoom, drag-to-pan, fit-to-view, and 1:1 reset for SVG views.
- Right pane: Selected element detail inspector (bilingual names, full attributes, formula vs override,
  user-lock & equivalence provenance, audit basis notes).
- Bottom pane: Read-only line-numbered ``model.sysml`` source viewer with bidirectional highlighting:
  click diagram / tree / grid -> highlight & scroll source lines;
  click source line -> reverse-highlight matching diagram element, tree node, and detail inspector.
"""

from __future__ import annotations

from html import escape
import json
import re
from typing import Any

from .layout_engine import PositionedView, build_layout_report
from .svg_render import render_view_svg
from .views import FourViewsBundle, load_typography

_SYSML_KEYWORDS = (
    "package", "private", "import", "part", "port", "def", "attribute", "connection",
    "connect", "to", "end", "metadata", "requirement", "verification", "subject",
    "objective", "require", "constraint", "satisfy", "verify", "by", "doc", "and", "or",
    "true", "false", "Real", "Integer", "Boolean", "String",
)
_TOKEN_RE = re.compile(
    r"(?P<comment>/\*.*?\*/)"
    r"|(?P<string>\"(?:\\.|[^\"\\])*\")"
    r"|(?P<meta>@[A-Za-z_][A-Za-z0-9_]*)"
    r"|(?P<redef>:>>)"
    r"|(?P<short><[A-Za-z0-9_]+>)"
    r"|(?P<kw>\b(?:" + "|".join(_SYSML_KEYWORDS) + r")\b)"
    r"|(?P<num>(?<![A-Za-z0-9_])-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)"
)


def _highlight_sysml_line(line: str) -> str:
    """Apply lightweight offline syntax highlighting to one line of SysML v2 code."""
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
    """Serialize JSON safely for embedding inside HTML ``<script>`` tags."""
    raw = json.dumps(obj, ensure_ascii=False)
    return raw.replace("</", "<\\/").replace("<!--", "<\\!--")


def render_html_preview(
    bundle: FourViewsBundle,
    positioned: dict[str, PositionedView],
    sysml_text: str,
    *,
    layout_report: dict[str, Any] | None = None,
) -> str:
    """Render a 100% offline self-contained interactive ``preview.html`` string."""
    typography = load_typography()
    report = layout_report or build_layout_report(bundle.package_name, positioned)

    svg_general = render_view_svg(positioned["GeneralView"], inline_html=True, typography=typography)
    svg_interconn = render_view_svg(positioned["InterconnectionView"], inline_html=True, typography=typography)
    svg_req = render_view_svg(positioned["RequirementView"], inline_html=True, typography=typography)
    source_html = _render_source_lines_html(sysml_text)

    embedded_data = {
        "package_name": bundle.package_name,
        "doc": bundle.doc,
        "backend_hint": bundle.backend_hint,
        "mode": bundle.mode,
        "browser_tree": bundle.browser_view.to_dict(),
        "grid_view": bundle.grid_view.to_dict(),
        "elements_index": bundle.elements_index,
        "layout_report": report,
    }
    data_json = _safe_json_for_script(embedded_data)

    all_ok = bool(report.get("all_views_passed", False))
    warn_pill_html = "" if all_ok else '<span class="pill pill-fail">几何硬检告警</span>'
    brand_tooltip = f"{bundle.package_name} · {bundle.backend_hint} · {'5/5 几何硬检 PASS' if all_ok else '几何硬检告警'}（点击返回模型总览）"

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{escape(bundle.package_name)} · V14 SysML 四视图离线审阅台</title>
<style>
:root {{
  --bg: #f1f5f9;
  --panel: #ffffff;
  --border: #cbd5e1;
  --border-soft: #e2e8f0;
  --text: #0f172a;
  --muted: #475569;
  --accent: #1d4ed8;
  --accent-bg: #eff6ff;
  --sel-ring: #2563eb;
  --sel-glow: rgba(37, 99, 235, 0.28);
  --lock-bg: #ffe4e6;
  --lock-fg: #9f1239;
  --eq-bg: #fef3c7;
  --eq-fg: #92400e;
  --ok-bg: #dcfce7;
  --ok-fg: #166534;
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
.app {{
  display: flex; flex-direction: column; height: 100vh; width: 100vw;
}}
/* Top Toolbar */
.topbar {{
  height: 48px; flex: 0 0 48px; background: #0f172a; color: #f8fafc;
  display: flex; align-items: center; justify-content: space-between;
  padding: 0 14px; gap: 12px; border-bottom: 1px solid #1e293b;
}}
.brand {{ display: flex; align-items: center; gap: 8px; min-width: 0; flex-shrink: 0; }}
.brand-title {{
  font-weight: 700; font-size: 14px; white-space: nowrap; color: #f8fafc;
  cursor: pointer; padding: 3px 6px; border-radius: 5px;
}}
.brand-title:hover {{ background: #1e293b; }}
.pill {{
  font-size: 11px; padding: 2px 8px; border-radius: 10px; font-weight: 600; white-space: nowrap; flex-shrink: 0;
}}
.pill-fail {{ background: #7f1d1d; color: #fecaca; }}

.tabs {{ display: flex; align-items: center; gap: 4px; }}
.tab-btn {{
  background: transparent; color: #cbd5e1; border: 1px solid transparent;
  padding: 6px 11px; border-radius: 6px; cursor: pointer; font-family: inherit;
  font-size: 12px; font-weight: 600; transition: all 0.12s;
}}
.tab-btn:hover {{ background: #1e293b; color: #fff; }}
.tab-btn.active {{ background: #1d4ed8; color: #fff; border-color: #3b82f6; }}

.zoom-bar {{ display: flex; align-items: center; gap: 4px; }}
.tool-btn {{
  background: #1e293b; color: #e2e8f0; border: 1px solid #334155;
  padding: 4px 8px; border-radius: 5px; cursor: pointer; font-size: 12px; font-family: inherit;
}}
.tool-btn:hover {{ background: #334155; }}
.zoom-val {{
  min-width: 44px; text-align: center; font-family: var(--font-mono); font-size: 11.5px; color: #94a3b8;
}}

/* Middle 3-column workspace */
.workspace {{
  flex: 1 1 auto; display: flex; min-height: 0; overflow: hidden;
}}
/* Left BrowserView */
.pane-left {{
  width: 280px; flex: 0 0 280px; background: var(--panel);
  border-right: 1px solid var(--border); display: flex; flex-direction: column; min-height: 0;
}}
.pane-head {{
  padding: 8px 12px; font-weight: 700; font-size: 12px; color: #1e293b;
  background: #f8fafc; border-bottom: 1px solid var(--border-soft);
  display: flex; align-items: center; justify-content: space-between;
}}
.search-box {{
  padding: 6px 8px; border-bottom: 1px solid var(--border-soft); background: #fff;
}}
.search-box input {{
  width: 100%; padding: 5px 8px; border: 1px solid var(--border); border-radius: 5px;
  font-size: 12px; font-family: inherit; outline: none;
}}
.search-box input:focus {{ border-color: var(--accent); }}
.tree-scroll {{
  flex: 1; overflow: auto; padding: 6px 4px;
}}
.tree-row {{
  display: flex; align-items: center; gap: 4px; padding: 3px 6px; border-radius: 4px;
  cursor: pointer; user-select: none; white-space: nowrap; font-size: 12px;
}}
.tree-row:hover {{ background: #f1f5f9; }}
.tree-row.selected {{ background: #dbeafe; color: #1e3a8a; font-weight: 600; }}
.tree-toggle {{
  width: 14px; text-align: center; color: #64748b; font-size: 10px; flex-shrink: 0;
}}
.tree-kind {{
  font-size: 9.5px; font-weight: 700; padding: 1px 4px; border-radius: 3px; flex-shrink: 0;
  font-family: var(--font-mono);
}}
.tk-package {{ background: #e2e8f0; color: #334155; }}
.tk-part_def {{ background: #dbeafe; color: #1e40af; }}
.tk-connection_def {{ background: #e0e7ff; color: #4338ca; }}
.tk-part_usage {{ background: #e0f2fe; color: #0369a1; }}
.tk-port {{ background: #f1f5f9; color: #0f4c81; border: 1px solid #94a3b8; }}
.tk-connection {{ background: #ccfbf1; color: #0f766e; }}
.tk-requirement {{ background: #fef3c7; color: #92400e; }}
.tk-verification {{ background: #dcfce7; color: #166534; }}
.tk-attribute {{ background: #f8fafc; color: #64748b; }}
.tk-port_def, .tk-metadata_def {{ background: #f3e8ff; color: #6d28d9; }}
.tree-zh {{ color: #64748b; font-size: 11px; margin-left: 3px; }}
.tree-line {{ margin-left: auto; font-size: 10px; color: #94a3b8; font-family: var(--font-mono); padding-left: 6px; }}
.tree-children {{ margin-left: 14px; border-left: 1px dashed #e2e8f0; padding-left: 3px; }}
.tree-children.collapsed {{ display: none; }}

/* Center View Container */
.pane-center {{
  flex: 1 1 auto; position: relative; min-width: 0; min-height: 0;
  background: #f8fafc; overflow: hidden; display: flex; flex-direction: column;
}}
.view-panel {{
  display: none; flex: 1; min-height: 0; position: relative; overflow: hidden;
}}
.view-panel.active {{ display: flex; flex-direction: column; }}
.svg-viewport {{
  flex: 1; width: 100%; height: 100%; overflow: hidden; cursor: grab; position: relative;
  background-image: radial-gradient(#cbd5e1 0.7px, transparent 0.7px);
  background-size: 18px 18px;
}}
.svg-viewport.dragging {{ cursor: grabbing; }}
.svg-stage {{
  position: absolute; top: 0; left: 0; transform-origin: 0 0; will-change: transform;
}}
.v14-clickable {{ cursor: pointer; }}
.v14-clickable:hover .v14-box-outline,
.v14-clickable:hover .v14-port-box {{
  stroke: #2563eb; stroke-width: 2.4;
}}
.v14-clickable:hover .v14-edge-line {{ stroke-width: 3.0; }}
.v14-selected .v14-box-outline,
.v14-selected .v14-box {{
  stroke: #2563eb !important; stroke-width: 3.2 !important;
  filter: drop-shadow(0 0 6px rgba(37, 99, 235, 0.55));
}}
.v14-selected .v14-port-box {{
  fill: #dbeafe !important; stroke: #2563eb !important; stroke-width: 2.6 !important;
}}
.v14-selected .v14-edge-line {{
  stroke: #2563eb !important; stroke-width: 3.4 !important;
}}

/* GridView */
.grid-scroll {{
  flex: 1; overflow: auto; padding: 14px 16px; background: #f8fafc;
}}
.grid-summary {{
  display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 12px;
}}
.stat-card {{
  background: #fff; border: 1px solid var(--border); border-radius: 8px;
  padding: 8px 14px; min-width: 112px;
}}
.stat-num {{ font-size: 18px; font-weight: 700; color: #0f172a; }}
.stat-lbl {{ font-size: 11px; color: #64748b; }}
.grid-filters {{
  display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-bottom: 10px;
}}
.grid-filters input {{
  padding: 5px 10px; border: 1px solid var(--border); border-radius: 6px; width: 240px;
  font-size: 12px; font-family: inherit;
}}
.chip {{
  padding: 4px 10px; border-radius: 14px; border: 1px solid var(--border); background: #fff;
  cursor: pointer; font-size: 11.5px; font-family: inherit; color: #334155;
}}
.chip.active {{ background: #1d4ed8; color: #fff; border-color: #1d4ed8; }}
.grid-section-title {{
  font-size: 13.5px; font-weight: 700; color: #0f172a; margin: 14px 0 8px 0;
  display: flex; align-items: center; gap: 8px;
}}
table.v14-table {{
  width: 100%; border-collapse: collapse; background: #fff; border: 1px solid var(--border);
  border-radius: 6px; overflow: hidden; font-size: 12px; margin-bottom: 16px;
}}
table.v14-table th {{
  background: #f1f5f9; color: #334155; text-align: left; padding: 7px 9px;
  border-bottom: 1px solid var(--border); font-weight: 700; position: sticky; top: 0;
}}
table.v14-table td {{
  padding: 6px 9px; border-bottom: 1px solid var(--border-soft); vertical-align: top;
}}
table.v14-table tr:hover td {{ background: #f8fafc; cursor: pointer; }}
table.v14-table tr.selected td {{ background: #dbeafe; }}
.tag {{
  display: inline-block; padding: 1px 6px; border-radius: 9px; font-size: 10.5px; font-weight: 600;
  margin: 1px 2px 1px 0; white-space: nowrap;
}}
.tag-lock {{ background: var(--lock-bg); color: var(--lock-fg); }}
.tag-eq {{ background: var(--eq-bg); color: var(--eq-fg); }}
.tag-formula {{ background: #e0f2fe; color: #075985; }}
.tag-override {{ background: #f3e8ff; color: #6d28d9; }}
.tag-direct {{ background: #f1f5f9; color: #334155; }}
.tag-default {{ background: #f8fafc; color: #64748b; border: 1px solid #e2e8f0; }}
.tag-ok {{ background: var(--ok-bg); color: var(--ok-fg); }}
.tag-src-user {{ background: #dcfce7; color: #166534; border: 1px solid #86efac; }}
.tag-src-ai {{ background: #f3e8ff; color: #6b21a8; border: 1px solid #d8b4fe; }}
.tag-src-pending {{ background: #fef3c7; color: #92400e; border: 1px solid #fcd34d; }}
.tag-src-default {{ background: #f1f5f9; color: #475569; border: 1px solid #cbd5e1; }}
.kv-basis {{ font-size: 11px; color: #475569; margin-top: 3px; line-height: 1.45; background: #fff; padding: 3px 6px; border-radius: 4px; border-left: 2px solid #cbd5e1; }}
.mono {{ font-family: var(--font-mono); font-size: 11.5px; }}

/* Right Detail Inspector */
.pane-right {{
  width: 340px; flex: 0 0 340px; background: var(--panel);
  border-left: 1px solid var(--border); display: flex; flex-direction: column; min-height: 0;
}}
.detail-scroll {{ flex: 1; overflow: auto; padding: 12px; }}
.detail-card {{ margin-bottom: 12px; }}
.detail-stereo {{ font-size: 11px; color: #64748b; }}
.detail-title {{ font-size: 15px; font-weight: 700; color: #0f172a; margin: 2px 0; word-break: break-word; }}
.detail-zh {{ font-size: 12.5px; color: #334155; margin-bottom: 6px; }}
.detail-meta {{ display: flex; flex-wrap: wrap; gap: 5px; margin-bottom: 8px; align-items: center; }}
.jump-btn {{
  padding: 2px 8px; border-radius: 4px; border: 1px solid #93c5fd; background: #eff6ff;
  color: #1d4ed8; font-size: 11px; cursor: pointer; font-family: inherit;
}}
.jump-btn:hover {{ background: #dbeafe; }}
.detail-sec-h {{
  font-size: 11.5px; font-weight: 700; color: #334155; text-transform: uppercase;
  letter-spacing: 0.3px; margin: 12px 0 6px 0; padding-bottom: 3px;
  border-bottom: 1px solid var(--border-soft);
}}
.kv-row {{
  padding: 5px 6px; border-radius: 4px; border: 1px solid var(--border-soft);
  margin-bottom: 5px; background: #f8fafc;
}}
.kv-row.clickable:hover {{ background: #eff6ff; border-color: #93c5fd; cursor: pointer; }}
.kv-top {{ display: flex; justify-content: space-between; gap: 6px; align-items: baseline; }}
.kv-name {{ font-weight: 600; color: #0f172a; font-size: 12px; }}
.kv-val {{ font-family: var(--font-mono); color: #1e40af; font-size: 11.5px; font-weight: 600; }}
.kv-sub {{ font-size: 11px; color: #475569; margin-top: 2px; line-height: 1.4; }}

/* Bottom SysML Source Drawer */
.pane-bottom {{
  height: 225px; flex: 0 0 225px; background: var(--code-bg); color: var(--code-fg);
  border-top: 2px solid #334155; display: flex; flex-direction: column; min-height: 0;
}}
.pane-bottom.collapsed {{ height: 32px; flex: 0 0 32px; }}
.source-head {{
  height: 32px; flex: 0 0 32px; background: #1e293b; padding: 0 12px;
  display: flex; align-items: center; justify-content: space-between; font-size: 12px;
  border-bottom: 1px solid #334155;
}}
.source-hint {{ color: #94a3b8; font-size: 11px; }}
.source-scroll {{
  flex: 1; overflow: auto; font-family: var(--font-mono); font-size: 12px; line-height: 1.52;
  padding: 6px 0;
}}
.code-line {{
  display: flex; padding: 0 12px 0 0; cursor: pointer; white-space: pre;
}}
.code-line:hover {{ background: rgba(148, 163, 184, 0.12); }}
.code-line.line-active {{ background: rgba(37, 99, 235, 0.34); border-left: 3px solid #60a5fa; }}
.code-line .ln {{
  width: 46px; flex: 0 0 46px; text-align: right; padding-right: 12px;
  color: #64748b; user-select: none;
}}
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
      <span class="brand-title" id="btn-overview" title="{escape(brand_tooltip)}">{escape(bundle.package_name)}</span>
      {warn_pill_html}
    </div>
    <nav class="tabs" role="tablist">
      <button class="tab-btn active" data-tab="GeneralView" title="GeneralView · 架构定义">1. 架构定义</button>
      <button class="tab-btn" data-tab="InterconnectionView" title="InterconnectionView · 端口互联">2. 端口互联</button>
      <button class="tab-btn" data-tab="RequirementView" title="RequirementView · 需求与验证">3. 需求验证</button>
      <button class="tab-btn" data-tab="GridView" title="GridView · 参数表与追踪矩阵">4. 参数表</button>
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
        <span>BrowserView · 模型目录树</span>
        <button class="jump-btn" id="btn-expand-all">全部展开</button>
      </div>
      <div class="search-box">
        <input type="text" id="tree-search" placeholder="搜索包 / 部件 / 端口 / 需求..." />
      </div>
      <div class="tree-scroll" id="browser-tree"></div>
    </aside>

    <section class="pane-center">
      <div class="view-panel active" id="panel-GeneralView">
        <div class="svg-viewport" data-view="GeneralView">
          <div class="svg-stage" id="stage-GeneralView">{svg_general}</div>
        </div>
      </div>
      <div class="view-panel" id="panel-InterconnectionView">
        <div class="svg-viewport" data-view="InterconnectionView">
          <div class="svg-stage" id="stage-InterconnectionView">{svg_interconn}</div>
        </div>
      </div>
      <div class="view-panel" id="panel-RequirementView">
        <div class="svg-viewport" data-view="RequirementView">
          <div class="svg-stage" id="stage-RequirementView">{svg_req}</div>
        </div>
      </div>
      <div class="view-panel" id="panel-GridView">
        <div class="grid-scroll" id="grid-container"></div>
      </div>
    </section>

    <aside class="pane-right">
      <div class="pane-head">
        <span>元素详情与审计依据</span>
        <span id="sel-badge" class="mono" style="font-size:10.5px;color:#64748b;">总览</span>
      </div>
      <div class="detail-scroll" id="detail-panel"></div>
    </aside>
  </main>

  <section class="pane-bottom" id="source-pane">
    <div class="source-head">
      <div>
        <strong>model.sysml</strong>
        <span class="source-hint" id="source-status">（只读 · 点图/树高亮源码，点源码行反向定位图元与详情）</span>
      </div>
      <button class="tool-btn" id="btn-toggle-source">折叠源码</button>
    </div>
    <div class="source-scroll" id="source-scroll">
{source_html}
    </div>
  </section>
</div>

<script id="v14-data" type="application/json">{data_json}</script>
<script>
(function() {{
  "use strict";
  const DATA = JSON.parse(document.getElementById("v14-data").textContent);
  const ELEMENTS = DATA.elements_index || {{}};
  const SVG_VIEWS = ["GeneralView", "InterconnectionView", "RequirementView"];

  let activeTab = "GeneralView";
  let selectedId = null;
  let gridFilterMode = "all";
  let gridQuery = "";

  // Per-view zoom/pan state
  const viewState = {{}};
  for (const v of SVG_VIEWS) {{
    viewState[v] = {{ scale: 1, tx: 16, ty: 16, initialized: false }};
  }}

  function esc(s) {{
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }}

  // ---- 1. Zoom & Pan Engine ----
  function applyTransform(viewName) {{
    const st = viewState[viewName];
    const stage = document.getElementById("stage-" + viewName);
    if (!stage || !st) return;
    stage.style.transform = "translate(" + st.tx + "px," + st.ty + "px) scale(" + st.scale + ")";
    if (viewName === activeTab) {{
      document.getElementById("zoom-val").textContent = Math.round(st.scale * 100) + "%";
    }}
  }}

  function fitView(viewName) {{
    const vp = document.querySelector('.svg-viewport[data-view="' + viewName + '"]');
    const stage = document.getElementById("stage-" + viewName);
    const svg = stage ? stage.querySelector("svg") : null;
    if (!vp || !svg) return;
    const vw = vp.clientWidth || 800;
    const vh = vp.clientHeight || 500;
    const sw = parseFloat(svg.getAttribute("width")) || 800;
    const sh = parseFloat(svg.getAttribute("height")) || 500;
    const pad = 24;
    const scale = Math.min(1.15, Math.max(0.25, Math.min((vw - pad) / sw, (vh - pad) / sh)));
    const tx = Math.max(12, (vw - sw * scale) / 2);
    const ty = Math.max(12, (vh - sh * scale) / 2);
    viewState[viewName] = {{ scale, tx, ty, initialized: true }};
    applyTransform(viewName);
  }}

  function resetView(viewName) {{
    viewState[viewName] = {{ scale: 1, tx: 16, ty: 16, initialized: true }};
    applyTransform(viewName);
  }}

  function zoomBy(viewName, factor, cx, cy) {{
    const st = viewState[viewName];
    if (!st) return;
    const newScale = Math.min(4.0, Math.max(0.2, st.scale * factor));
    const ratio = newScale / st.scale;
    st.tx = cx - (cx - st.tx) * ratio;
    st.ty = cy - (cy - st.ty) * ratio;
    st.scale = newScale;
    applyTransform(viewName);
  }}

  for (const v of SVG_VIEWS) {{
    const vp = document.querySelector('.svg-viewport[data-view="' + v + '"]');
    if (!vp) continue;
    vp.addEventListener("wheel", (e) => {{
      e.preventDefault();
      const rect = vp.getBoundingClientRect();
      const cx = e.clientX - rect.left;
      const cy = e.clientY - rect.top;
      const factor = e.deltaY < 0 ? 1.12 : 0.89;
      zoomBy(v, factor, cx, cy);
    }}, {{ passive: false }});

    let dragging = false, moved = false, sx = 0, sy = 0, stx = 0, sty = 0;
    vp.addEventListener("mousedown", (e) => {{
      if (e.button !== 0) return;
      dragging = true; moved = false;
      sx = e.clientX; sy = e.clientY;
      stx = viewState[v].tx; sty = viewState[v].ty;
      vp.classList.add("dragging");
    }});
    window.addEventListener("mousemove", (e) => {{
      if (!dragging) return;
      const dx = e.clientX - sx, dy = e.clientY - sy;
      if (Math.abs(dx) > 4 || Math.abs(dy) > 4) moved = true;
      if (moved) {{
        viewState[v].tx = stx + dx;
        viewState[v].ty = sty + dy;
        applyTransform(v);
      }}
    }});
    window.addEventListener("mouseup", () => {{
      if (dragging) {{
        dragging = false;
        vp.classList.remove("dragging");
      }}
    }});
    vp.addEventListener("click", (e) => {{
      if (moved) return;
      const target = e.target.closest(".v14-clickable");
      if (target) {{
        const sid = target.getAttribute("data-sysml-id");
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

  // ---- 2. Tab Switching ----
  function switchTab(tabName) {{
    activeTab = tabName;
    document.querySelectorAll(".tab-btn").forEach((b) => {{
      b.classList.toggle("active", b.getAttribute("data-tab") === tabName);
    }});
    document.querySelectorAll(".view-panel").forEach((p) => {{
      p.classList.toggle("active", p.id === "panel-" + tabName);
    }});
    const isSvg = SVG_VIEWS.includes(tabName);
    document.getElementById("zoom-bar").style.visibility = isSvg ? "visible" : "hidden";
    if (isSvg) {{
      if (!viewState[tabName].initialized) fitView(tabName);
      else applyTransform(tabName);
    }}
  }}
  document.querySelectorAll(".tab-btn").forEach((b) => {{
    b.addEventListener("click", () => switchTab(b.getAttribute("data-tab")));
  }});

  // ---- 3. BrowserView Tree ----
  const KIND_BADGE = {{
    package: "PKG", part_def: "DEF", connection_def: "CDEF", port_def: "PDEF",
    metadata_def: "META", part_usage: "PART", port: "PORT", connection: "CONN",
    requirement: "REQ", verification: "VER", attribute: "ATTR"
  }};
  const treeRootEl = document.getElementById("browser-tree");
  function renderTreeNode(node, depth) {{
    const wrap = document.createElement("div");
    wrap.className = "tree-item";
    wrap.dataset.sysmlId = node.sysml_id;
    wrap.dataset.searchText = (node.label + " " + node.zh_label + " " + node.sysml_id).toLowerCase();

    const row = document.createElement("div");
    row.className = "tree-row";
    row.dataset.sysmlId = node.sysml_id;
    const hasKids = Array.isArray(node.children) && node.children.length > 0;

    const tog = document.createElement("span");
    tog.className = "tree-toggle";
    tog.textContent = hasKids ? "▾" : "•";
    row.appendChild(tog);

    const kbadge = document.createElement("span");
    kbadge.className = "tree-kind tk-" + node.kind;
    kbadge.textContent = KIND_BADGE[node.kind] || node.kind;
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

    let kidsDiv = null;
    if (hasKids) {{
      kidsDiv = document.createElement("div");
      kidsDiv.className = "tree-children" + (depth >= 2 ? " collapsed" : "");
      if (depth >= 2) tog.textContent = "▸";
      for (const ch of node.children) {{
        kidsDiv.appendChild(renderTreeNode(ch, depth + 1));
      }}
      wrap.appendChild(kidsDiv);
      tog.addEventListener("click", (e) => {{
        e.stopPropagation();
        const isCol = kidsDiv.classList.toggle("collapsed");
        tog.textContent = isCol ? "▸" : "▾";
      }});
    }}

    row.addEventListener("click", () => selectElement(node.sysml_id, {{ from: "tree" }}));
    return wrap;
  }}

  treeRootEl.appendChild(renderTreeNode(DATA.browser_tree, 0));

  document.getElementById("btn-expand-all").addEventListener("click", () => {{
    treeRootEl.querySelectorAll(".tree-children").forEach((c) => c.classList.remove("collapsed"));
    treeRootEl.querySelectorAll(".tree-toggle").forEach((t) => {{ if (t.textContent === "▸") t.textContent = "▾"; }});
  }});

  document.getElementById("tree-search").addEventListener("input", (e) => {{
    const q = e.target.value.trim().toLowerCase();
    const items = treeRootEl.querySelectorAll(".tree-item");
    if (!q) {{
      items.forEach((it) => {{ it.style.display = ""; }});
      return;
    }}
    items.forEach((it) => {{
      const hit = it.dataset.searchText.includes(q) || !!it.querySelector('[data-search-text*="' + q.replace(/"/g, "") + '"]');
      it.style.display = hit ? "" : "none";
      if (hit) {{
        const kids = it.querySelector(":scope > .tree-children");
        if (kids) kids.classList.remove("collapsed");
      }}
    }});
  }});

  // ---- 4. GridView (Full Parameter Table + Requirement Verification Traceability Matrix) ----
  function renderGridView() {{
    const gv = DATA.grid_view;
    const sm = gv.summary || {{}};
    const container = document.getElementById("grid-container");

    const filteredParams = (gv.parameters || []).filter((p) => {{
      if (gridFilterMode === "locked" && !p.locked) return false;
      if (gridFilterMode === "formula" && p.value_mode !== "公式值" && p.value_mode !== "覆写值") return false;
      if (gridFilterMode === "mech" && !p.group.includes("轮组") && !p.group.includes("机构")) return false;
      if (gridQuery) {{
        const hay = (p.group + " " + p.owner_short + " " + p.owner_name + " " + p.attr_path + " " + p.zh_label + " " + p.source_category + " " + p.basis_note).toLowerCase();
        if (!hay.includes(gridQuery)) return false;
      }}
      return true;
    }});

    const modeCls = (m) => m === "公式值" ? "tag-formula" : (m === "覆写值" ? "tag-override" : (m === "直接值" ? "tag-direct" : "tag-default"));
    const srcCls = (s) => {{
      const t = String(s || "");
      if (t.includes("用户")) return "tag-src-user";
      if (t.includes("AI") || t.includes("ai")) return "tag-src-ai";
      if (t.includes("待核")) return "tag-src-pending";
      return "tag-src-default";
    }};

    let html = '<div class="grid-summary">' +
      '<div class="stat-card"><div class="stat-num">' + (sm.total_params || 0) + '</div><div class="stat-lbl">模型参数总数</div></div>' +
      '<div class="stat-card"><div class="stat-num" style="color:#9f1239;">' + (sm.locked_params || 0) + '</div><div class="stat-lbl">用户锁定 (@Locked)</div></div>' +
      '<div class="stat-card"><div class="stat-num" style="color:#075985;">' + (sm.formula_params || 0) + '</div><div class="stat-lbl">派生公式值</div></div>' +
      '<div class="stat-card"><div class="stat-num" style="color:#6d28d9;">' + (sm.override_params || 0) + '</div><div class="stat-lbl">显式覆写值</div></div>' +
      '<div class="stat-card"><div class="stat-num" style="color:#166534;">' + (sm.auto_verifiable_requirements || 0) + '/' + (sm.total_requirements || 0) + '</div><div class="stat-lbl">自动验证需求</div></div>' +
      '</div>';

    html += '<div class="grid-filters">' +
      '<input type="text" id="grid-search" placeholder="筛选参数名 / 中文名 / 部件 / 审计来源..." value="' + esc(gridQuery) + '" />' +
      '<button class="chip ' + (gridFilterMode === "all" ? "active" : "") + '" data-gf="all">全部参数</button>' +
      '<button class="chip ' + (gridFilterMode === "locked" ? "active" : "") + '" data-gf="locked">仅用户锁定</button>' +
      '<button class="chip ' + (gridFilterMode === "formula" ? "active" : "") + '" data-gf="formula">仅公式 / 覆写</button>' +
      '<button class="chip ' + (gridFilterMode === "mech" ? "active" : "") + '" data-gf="mech">仅轮组与机构</button>' +
      '</div>';

    html += '<div class="grid-section-title">一、完整参数表（共 ' + filteredParams.length + ' 项 · 点击行高亮源码）</div>';
    html += '<table class="v14-table"><thead><tr>' +
      '<th>分组</th><th>部件</th><th>参数 / 中文名</th><th>数值与单位</th><th>口径与公式</th><th>锁定 / 等效</th><th>审计来源与依据</th><th>行号</th>' +
      '</tr></thead><tbody>';

    for (const p of filteredParams) {{
      const isSel = selectedId === p.sysml_id || selectedId === p.owner_id;
      const modeTag = '<span class="tag ' + modeCls(p.value_mode) + '">' + esc(p.value_mode) + '</span>' +
        (p.formula_expr ? '<div class="mono" style="color:#475569;margin-top:2px;">' + esc(p.formula_expr) + '</div>' : '');
      const lockEq = (p.locked ? '<span class="tag tag-lock">🔒 @Locked</span>' : '') +
        (p.equivalent_badge ? '<span class="tag tag-eq">' + esc(p.equivalent_badge) + '</span>' : '');
      html += '<tr class="' + (isSel ? "selected" : "") + '" data-sysml-id="' + esc(p.sysml_id) + '">' +
        '<td>' + esc(p.group) + '</td>' +
        '<td><strong>' + esc(p.owner_short) + '</strong><div style="color:#64748b;font-size:11px;">' + esc(p.owner_name) + '</div></td>' +
        '<td><div class="mono">' + esc(p.attr_path) + '</div><div style="color:#334155;">' + esc(p.zh_label) + '</div></td>' +
        '<td class="mono"><strong>' + esc(p.value_text) + '</strong> ' + esc(p.unit) + '</td>' +
        '<td>' + modeTag + '</td>' +
        '<td>' + (lockEq || '<span style="color:#94a3b8;">—</span>') + '</td>' +
        '<td><span class="tag ' + srcCls(p.source_category) + '">' + esc(p.source_category || "未标注") + '</span><div style="color:#475569;font-size:11px;margin-top:2px;">' + esc(p.basis_note) + '</div></td>' +
        '<td class="mono">L' + p.start_line + '</td>' +
        '</tr>';
    }}
    html += '</tbody></table>';

    html += '<div class="grid-section-title">二、需求与验证追踪矩阵（共 ' + (gv.requirements || []).length + ' 项）</div>';
    html += '<table class="v14-table"><thead><tr>' +
      '<th>需求 ID</th><th>定义 / 用法</th><th>需求说明</th><th>约束与判据线</th><th>Judge 指标键与 unitScale</th><th>验证追踪</th><th>状态</th><th>行号</th>' +
      '</tr></thead><tbody>';
    for (const r of (gv.requirements || [])) {{
      const isSel = selectedId === r.sysml_id;
      const autoTag = r.auto_verifiable ? '<span class="tag tag-ok">自动验证</span>' : '<span class="tag tag-default">未自动验证</span>';
      const lockTag = r.locked ? '<span class="tag tag-lock">🔒 锁定</span>' : '';
      const scaleCls = r.judge_unit_scale !== 1 ? "tag-formula" : "tag-default";
      const statusCls = r.verify_status === "PASS" ? "tag-ok" : (r.verify_status === "FAIL" ? "tag-lock" : "tag-default");
      html += '<tr class="' + (isSel ? "selected" : "") + '" data-sysml-id="' + esc(r.sysml_id) + '">' +
        '<td class="mono"><strong>' + esc(r.short_name) + '</strong><div>' + lockTag + '</div></td>' +
        '<td><strong>' + esc(r.def_name) + '</strong><div class="mono" style="color:#64748b;">' + esc(r.usage_name) + '</div></td>' +
        '<td>' + esc(r.doc) + '</td>' +
        '<td class="mono">' + esc(r.constraint_expr) + (r.extra_params_text ? '<div style="color:#075985;">' + esc(r.extra_params_text) + '</div>' : '') + '</td>' +
        '<td><div class="mono">' + esc(r.judge_metric_key) + '</div><span class="tag ' + scaleCls + '">' + esc(r.unit_scale_note) + '</span> ' + autoTag + '</td>' +
        '<td><div>satisfy: <span class="mono">' + esc(r.satisfied_by) + '</span></div><div>verify: <span class="mono">' + esc(r.verified_by) + '</span></div></td>' +
        '<td><span class="tag ' + statusCls + '">' + esc(r.verify_status) + '</span>' + (r.measured_value ? '<div class="mono" style="font-size:11px;color:#334155;margin-top:2px;">' + esc(r.measured_value) + '</div>' : '') + '</td>' +
        '<td class="mono">L' + r.start_line + '</td>' +
        '</tr>';
    }}
    html += '</tbody></table>';
    container.innerHTML = html;

    const searchInp = document.getElementById("grid-search");
    if (searchInp) {{
      searchInp.addEventListener("input", (e) => {{
        gridQuery = e.target.value.trim().toLowerCase();
        renderGridView();
      }});
      if (document.activeElement && document.activeElement.id === "grid-search") searchInp.focus();
    }}
    container.querySelectorAll(".chip[data-gf]").forEach((btn) => {{
      btn.addEventListener("click", () => {{
        gridFilterMode = btn.getAttribute("data-gf");
        renderGridView();
      }});
    }});
    container.querySelectorAll("tr[data-sysml-id]").forEach((tr) => {{
      tr.addEventListener("click", () => selectElement(tr.getAttribute("data-sysml-id"), {{ from: "grid" }}));
    }});
  }}

  // ---- 5. Right Detail Inspector ----
  function renderOverviewDetail() {{
    const panel = document.getElementById("detail-panel");
    document.getElementById("sel-badge").textContent = "模型总览";
    const rep = DATA.layout_report || {{}};
    let html = '<div class="detail-card">' +
      '<div class="detail-stereo">«package» V14 SysML 模型总览</div>' +
      '<div class="detail-title">' + esc(DATA.package_name) + '</div>' +
      '<div class="detail-zh">' + esc(DATA.doc) + '</div>' +
      '<div class="detail-meta">' +
      '<span class="tag tag-formula">' + esc(DATA.backend_hint) + '</span>' +
      '<span class="tag tag-direct">' + esc(DATA.mode) + '</span>' +
      '<span class="tag tag-ok">ELK ' + esc(rep.elkjs_version || "0.12.2") + ' · seed=' + esc(rep.random_seed || "1") + '</span>' +
      '</div></div>';

    html += '<div class="detail-sec-h">5 项几何硬检实测结果</div>';
    for (const [vname, vr] of Object.entries(rep.views || {{}})) {{
      html += '<div class="kv-row">' +
        '<div class="kv-top"><span class="kv-name">' + esc(vname) + '</span>' +
        '<span class="tag ' + (vr.all_passed ? "tag-ok" : "tag-lock") + '">' + (vr.all_passed ? "5/5 PASS" : "FAIL") + '</span></div>' +
        '<div class="kv-sub">节点 ' + vr.node_count + ' · 端口 ' + vr.port_count + ' · 连线 ' + vr.edge_count +
        ' · ' + vr.canvas_width + '×' + vr.canvas_height + ' · ' + vr.layout_ms + ' ms</div></div>';
    }}
    html += '<div class="detail-sec-h">交互说明</div>' +
      '<div class="kv-row"><div class="kv-sub">' +
      '1. 点击画布节点 / 端口 / 连线或左侧目录树，自动高亮右侧详情与底部源码行。<br/>' +
      '2. 点击底部任意 model.sysml 源码行，自动反向定位对应图元、展开目录树并显示属性详情。<br/>' +
      '3. SVG 画布支持鼠标滚轮缩放、左键拖拽平移与“适应/1:1”重置。' +
      '</div></div>';
    panel.innerHTML = html;
  }}

  function renderElementDetail(sysmlId) {{
    const el = ELEMENTS[sysmlId];
    if (!el) {{ renderOverviewDetail(); return; }}
    const panel = document.getElementById("detail-panel");
    document.getElementById("sel-badge").textContent = el.short_name || el.kind;

    let badgesHtml = "";
    for (const b of (el.badges || [])) {{
      const cls = (b.kind === "locked" || b.kind === "judge_fail") ? "tag-lock" : (b.kind === "equivalent" ? "tag-eq" : ((b.kind === "verified" || b.kind === "judge_pass") ? "tag-ok" : "tag-formula"));
      badgesHtml += '<span class="tag ' + cls + '">' + esc(b.text) + '</span>';
    }}
    let viewBtns = "";
    for (const vn of (el.views || [])) {{
      viewBtns += '<button class="jump-btn" data-jump-view="' + esc(vn) + '">在 ' + esc(vn) + ' 查看</button>';
    }}

    let html = '<div class="detail-card">' +
      '<div class="detail-stereo">' + esc(el.stereotype) + ' · <span class="mono">' + esc(el.sysml_id) + '</span></div>' +
      '<div class="detail-title">' + (el.short_name ? "&lt;" + esc(el.short_name) + "&gt; " : "") + esc(el.en_name) + '</div>' +
      (el.zh_name ? '<div class="detail-zh">' + esc(el.zh_name) + '</div>' : '') +
      '<div class="detail-meta">' + badgesHtml +
      '<span class="tag tag-default mono">L' + el.start_line + '–L' + el.end_line + '</span></div>' +
      (viewBtns ? '<div class="detail-meta">' + viewBtns + '</div>' : '') +
      (el.doc && el.doc !== el.zh_name ? '<div class="kv-sub" style="margin-top:4px;">' + esc(el.doc) + '</div>' : '') +
      '</div>';

    if (el.attributes && el.attributes.length > 0) {{
      const srcCls = (s) => {{
        const t = String(s || "");
        if (t.includes("用户")) return "tag-src-user";
        if (t.includes("AI") || t.includes("ai")) return "tag-src-ai";
        if (t.includes("待核")) return "tag-src-pending";
        return "tag-src-default";
      }};
      html += '<div class="detail-sec-h">参数属性（' + el.attributes.length + ' 项 · 点击跳源码行）</div>';
      for (const a of el.attributes) {{
        const mcls = a.value_mode === "公式值" ? "tag-formula" : (a.value_mode === "覆写值" ? "tag-override" : "tag-default");
        const sc = a.source_category || "未标注";
        html += '<div class="kv-row clickable" data-attr-id="' + esc(a.sysml_id) + '" data-sline="' + a.start_line + '" data-eline="' + a.end_line + '">' +
          '<div class="kv-top"><span class="kv-name">' + esc(a.attr_name) + ' · ' + esc(a.zh_label) + '</span>' +
          '<span class="kv-val">' + esc(a.value_text) + ' ' + esc(a.unit) + '</span></div>' +
          '<div class="kv-sub">' +
          '<span class="tag ' + mcls + '">' + esc(a.value_mode) + '</span>' +
          '<span class="tag ' + srcCls(sc) + '">来源: ' + esc(sc) + '</span>' +
          (a.locked ? '<span class="tag tag-lock">🔒 用户锁定</span>' : '') +
          (a.equivalent_badge ? '<span class="tag tag-eq">' + esc(a.equivalent_badge) + '</span>' : '') +
          (a.formula_expr ? '<div class="mono" style="margin-top:2px;">公式: ' + esc(a.formula_expr) + '</div>' : '') +
          (a.basis_note ? '<div class="kv-basis">依据: ' + esc(a.basis_note) + '</div>' : '') +
          '</div></div>';
      }}
    }}

    if (el.audit_notes && el.audit_notes.length > 0) {{
      html += '<div class="detail-sec-h">审计与工程说明</div>';
      for (const note of el.audit_notes) {{
        html += '<div class="kv-row">' +
          '<div class="kv-name">' + esc(note.label) + '</div>' +
          '<div class="kv-sub">' + esc(note.value) + '</div></div>';
      }}
    }}
    panel.innerHTML = html;

    panel.querySelectorAll("[data-jump-view]").forEach((btn) => {{
      btn.addEventListener("click", () => {{
        const vn = btn.getAttribute("data-jump-view");
        switchTab(vn);
        highlightSvg(el.parent_sysml_id || el.sysml_id);
      }});
    }});
    panel.querySelectorAll("[data-attr-id]").forEach((row) => {{
      row.addEventListener("click", () => {{
        const sl = parseInt(row.getAttribute("data-sline"), 10);
        const eline = parseInt(row.getAttribute("data-eline"), 10);
        highlightSourceLines(sl, eline, true);
      }});
    }});
  }}

  // ---- 6. Bidirectional Synchronization ----
  function highlightSvg(sysmlId) {{
    document.querySelectorAll(".v14-clickable.v14-selected").forEach((n) => n.classList.remove("v14-selected"));
    if (!sysmlId) return;
    const elInfo = ELEMENTS[sysmlId];
    const targetIds = [sysmlId];
    if (elInfo && elInfo.parent_sysml_id) targetIds.push(elInfo.parent_sysml_id);
    for (const tid of targetIds) {{
      document.querySelectorAll('.v14-clickable[data-sysml-id="' + CSS.escape(tid) + '"]').forEach((n) => {{
        n.classList.add("v14-selected");
      }});
    }}
  }}

  function highlightTree(sysmlId) {{
    treeRootEl.querySelectorAll(".tree-row.selected").forEach((r) => r.classList.remove("selected"));
    if (!sysmlId) return;
    let row = treeRootEl.querySelector('.tree-row[data-sysml-id="' + CSS.escape(sysmlId) + '"]');
    if (!row && ELEMENTS[sysmlId] && ELEMENTS[sysmlId].parent_sysml_id) {{
      row = treeRootEl.querySelector('.tree-row[data-sysml-id="' + CSS.escape(ELEMENTS[sysmlId].parent_sysml_id) + '"]');
    }}
    if (row) {{
      row.classList.add("selected");
      // Expand ancestors so highlighted node is visible
      let cur = row.parentElement;
      while (cur && cur !== treeRootEl) {{
        if (cur.classList && cur.classList.contains("tree-children")) {{
          cur.classList.remove("collapsed");
          const prev = cur.previousElementSibling;
          if (prev) {{
            const tg = prev.querySelector(".tree-toggle");
            if (tg && tg.textContent === "▸") tg.textContent = "▾";
          }}
        }}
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
    let firstLineEl = null;
    for (let ln = s; ln <= e; ln++) {{
      const lineEl = srcEl.querySelector('.code-line[data-line="' + ln + '"]');
      if (lineEl) {{
        lineEl.classList.add("line-active");
        if (!firstLineEl) firstLineEl = lineEl;
      }}
    }}
    document.getElementById("source-status").textContent = " · 已定位 L" + s + (e > s ? "–L" + e : "");
    if (doScroll && firstLineEl) {{
      const pane = document.getElementById("source-pane");
      if (pane.classList.contains("collapsed")) {{
        pane.classList.remove("collapsed");
        document.getElementById("btn-toggle-source").textContent = "折叠源码";
      }}
      firstLineEl.scrollIntoView({{ behavior: "smooth", block: "center" }});
    }}
  }}

  function selectElement(sysmlId, opts) {{
    opts = opts || {{}};
    selectedId = sysmlId;
    const el = ELEMENTS[sysmlId];
    const diagramId = (el && el.parent_sysml_id && !document.querySelector('.v14-clickable[data-sysml-id="' + CSS.escape(sysmlId) + '"]'))
      ? el.parent_sysml_id
      : sysmlId;

    highlightSvg(diagramId);
    highlightTree(sysmlId);
    renderElementDetail(sysmlId);
    if (el) {{
      highlightSourceLines(el.start_line, el.end_line, opts.from !== "source");
    }}
    if (activeTab === "GridView") renderGridView();
  }}

  // Reverse lookup: click any source line -> find most specific SysML element containing that line
  function findElementByLine(lineNum) {{
    let best = null;
    let bestSpan = Infinity;
    for (const el of Object.values(ELEMENTS)) {{
      if (lineNum >= el.start_line && lineNum <= el.end_line) {{
        const spanLen = (el.end_line - el.start_line) + (el.kind === "attribute" ? 0.1 : 0.0);
        // Prefer diagram-visible parts/connections/requirements/defs over broad packages; prefer exact attribute if clicked
        if (spanLen < bestSpan) {{
          bestSpan = spanLen;
          best = el;
        }}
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
      // If active SVG view doesn't contain this element, check if another diagram view does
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
    const isCol = pane.classList.toggle("collapsed");
    document.getElementById("btn-toggle-source").textContent = isCol ? "展开源码" : "折叠源码";
  }});

  // Keyboard shortcuts 1/2/3/4
  window.addEventListener("keydown", (e) => {{
    if (document.activeElement && document.activeElement.tagName === "INPUT") return;
    if (e.key === "1") switchTab("GeneralView");
    else if (e.key === "2") switchTab("InterconnectionView");
    else if (e.key === "3") switchTab("RequirementView");
    else if (e.key === "4") switchTab("GridView");
  }});

  document.getElementById("btn-overview").addEventListener("click", () => {{
    selectedId = null;
    highlightSvg(null);
    highlightTree(null);
    highlightSourceLines(0, 0, false);
    document.getElementById("source-status").textContent = "（只读 · 点图/树高亮源码，点源码行反向定位图元与详情）";
    renderOverviewDetail();
    if (activeTab === "GridView") renderGridView();
  }});

  // Initial render
  renderGridView();
  renderOverviewDetail();
  requestAnimationFrame(() => fitView("GeneralView"));
}})();
</script>
</body>
</html>
"""
