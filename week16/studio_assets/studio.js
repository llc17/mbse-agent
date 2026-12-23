/* V14 M2 Resident Studio Frontend (100% offline, zero CDN) */
(function () {
  "use strict";

  const SVG_VIEWS = ["GeneralView", "InterconnectionView", "RequirementView"];
  let STATE = null;
  let activeTab = "GeneralView";
  let selectedId = null;
  let dragNodesMode = false;
  let pendingLockedEdit = null;
  let pendingSyncConfirmBackend = false;

  // Per-view zoom/pan transform state
  const viewTf = {
    GeneralView: { scale: 1, tx: 16, ty: 16, fitted: false },
    InterconnectionView: { scale: 1, tx: 16, ty: 16, fitted: false },
    RequirementView: { scale: 1, tx: 16, ty: 16, fitted: false },
  };

  function esc(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  let toastTimer = null;
  function showToast(msg) {
    const el = document.getElementById("toast");
    el.textContent = msg;
    el.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add("hidden"), 3200);
  }

  function showAlert(kind, htmlMsg) {
    const el = document.getElementById("alert-banner");
    if (!htmlMsg) {
      el.classList.add("hidden");
      el.innerHTML = "";
      return;
    }
    el.className = "alert-banner alert-" + kind;
    el.innerHTML = "<div>" + htmlMsg + '</div><button class="btn-xs" id="btn-alert-refresh">立即刷新</button>';
    const btn = document.getElementById("btn-alert-refresh");
    if (btn) btn.addEventListener("click", () => loadState());
  }

  async function apiGet(url) {
    const res = await fetch(url, { cache: "no-store" });
    return { status: res.status, data: await res.json() };
  }

  async function apiPost(url, payload) {
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload || {}),
    });
    return { status: res.status, data: await res.json() };
  }

  // ---- Render Top Bar & Alerts ----
  function renderTopBar() {
    if (!STATE) return;
    document.getElementById("pkg-title").textContent = (STATE.package_name || STATE.project_name) + " · V14 Studio";
    document.getElementById("badge-version").textContent = STATE.active_version || "v1";
    document.getElementById("badge-backend").textContent = STATE.backend_hint || "V13MultiBody";

    const roEl = document.getElementById("badge-readonly");
    if (STATE.readonly) {
      roEl.textContent = STATE.readonly_reason || "只读模式";
      roEl.classList.remove("hidden");
    } else {
      roEl.classList.add("hidden");
    }

    const dirtyEl = document.getElementById("badge-dirty");
    const structDirtyEl = document.getElementById("badge-struct-dirty");
    const needStructSync = !!(STATE.structure_changed || STATE.requires_control_rewrite);
    if (needStructSync && !STATE.readonly) {
      structDirtyEl.classList.remove("hidden");
      dirtyEl.classList.add("hidden");
    } else {
      structDirtyEl.classList.add("hidden");
      if (STATE.dirty_unsynced && !STATE.readonly) dirtyEl.classList.remove("hidden");
      else dirtyEl.classList.add("hidden");
    }

    const disStruct = STATE.readonly || STATE.mode !== "v14_subset";
    document.getElementById("btn-struct-add-part").disabled = disStruct;
    document.getElementById("btn-struct-del-part").disabled = disStruct;
    document.getElementById("btn-struct-conn").disabled = disStruct;
    document.getElementById("btn-struct-req").disabled = disStruct;

    document.getElementById("btn-undo").disabled = STATE.readonly || !STATE.can_undo;
    document.getElementById("btn-redo").disabled = STATE.readonly || !STATE.can_redo;
    document.getElementById("btn-restore-synced").disabled = STATE.readonly || !STATE.has_last_synced;
    document.getElementById("btn-restore-confirmed").disabled = STATE.readonly || !STATE.has_confirmed;
    document.getElementById("btn-confirm").disabled = STATE.readonly;
    document.getElementById("btn-sync").disabled = STATE.readonly;

    // Validation banner
    const val = STATE.validation || { ok: true, errors: [], warnings: [] };
    if (val.errors && val.errors.length > 0) {
      const msgs = val.errors.map((e) => esc(e.message || e.code)).join("；");
      showAlert("error", "<strong>校验失败（" + val.errors.length + " 项）：</strong>" + msgs);
    } else if (val.warnings && val.warnings.length > 0) {
      const msgs = val.warnings.map((w) => esc(w.message || w.code)).join("；");
      showAlert("warn", "<strong>告警（" + val.warnings.length + " 项）：</strong>" + msgs);
    } else {
      showAlert(null, "");
    }
  }

  // ---- Judge Summary ----
  function renderJudgeSummary() {
    const el = document.getElementById("judge-summary");
    const jo = STATE && STATE.judge_overlay;
    if (!jo) {
      el.classList.add("hidden");
      return;
    }
    el.classList.remove("hidden");
    if (!jo.has_judge_report) {
      el.innerHTML = '<span class="tag tag-default">仿真判读: NOT_RUN</span><span>未载入 judge.json</span>';
      return;
    }
    el.innerHTML =
      '<span class="tag ' + (jo.fail_count === 0 ? "tag-ok" : "tag-fail") + '">' + esc(jo.task_conclusion || jo.analysis_status) + "</span>" +
      '<span class="tag tag-ok">PASS ' + jo.pass_count + "</span>" +
      (jo.fail_count ? '<span class="tag tag-fail">FAIL ' + jo.fail_count + "</span>" : "") +
      (jo.unverified_count ? '<span class="tag tag-default">未自动验证 ' + jo.unverified_count + "</span>" : "");
  }

  // ---- BrowserView Tree ----
  function buildTreeNode(node) {
    const wrap = document.createElement("div");
    const hasKids = node.children && node.children.length > 0;
    const row = document.createElement("div");
    row.className = "tree-row" + (selectedId === node.sysml_id ? " selected" : "");
    row.setAttribute("data-sysml-id", node.sysml_id);
    const tg = document.createElement("span");
    tg.className = "tree-toggle";
    tg.textContent = hasKids ? "▾" : "·";
    const lbl = document.createElement("span");
    lbl.textContent = node.label;
    row.appendChild(tg);
    row.appendChild(lbl);
    if (node.zh_label) {
      const zh = document.createElement("span");
      zh.className = "tree-zh";
      zh.textContent = node.zh_label;
      row.appendChild(zh);
    }
    wrap.appendChild(row);

    let kidsEl = null;
    if (hasKids) {
      kidsEl = document.createElement("div");
      kidsEl.className = "tree-children";
      for (const ch of node.children) kidsEl.appendChild(buildTreeNode(ch));
      wrap.appendChild(kidsEl);
      tg.addEventListener("click", (e) => {
        e.stopPropagation();
        const col = kidsEl.classList.toggle("collapsed");
        tg.textContent = col ? "▸" : "▾";
      });
    }
    row.addEventListener("click", () => selectElement(node.sysml_id, { from: "tree" }));
    return wrap;
  }

  function renderTree() {
    const root = document.getElementById("tree-root");
    root.innerHTML = "";
    if (STATE && STATE.browser_view) root.appendChild(buildTreeNode(STATE.browser_view));
  }

  // ---- SVG Views + Pan/Zoom + Manual Drag-to-Save Layout ----
  function applySvgTransform(vname) {
    const vp = document.getElementById("vp-" + vname);
    if (!vp) return;
    const svg = vp.querySelector("svg");
    if (!svg) return;
    const tf = viewTf[vname];
    svg.style.transform = "translate(" + tf.tx + "px," + tf.ty + "px) scale(" + tf.scale + ")";
  }

  function fitView(vname) {
    const vp = document.getElementById("vp-" + vname);
    if (!vp) return;
    const svg = vp.querySelector("svg");
    if (!svg) return;
    const w = parseFloat(svg.getAttribute("width")) || 800;
    const h = parseFloat(svg.getAttribute("height")) || 600;
    const vw = vp.clientWidth || 800;
    const vh = vp.clientHeight || 600;
    const scale = Math.min(1.1, Math.max(0.25, Math.min((vw - 32) / w, (vh - 32) / h)));
    viewTf[vname] = { scale, tx: Math.max(12, (vw - w * scale) / 2), ty: Math.max(12, (vh - h * scale) / 2), fitted: true };
    applySvgTransform(vname);
  }

  function bindSvgInteractions(vname) {
    const vp = document.getElementById("vp-" + vname);
    if (!vp) return;
    vp.classList.toggle("drag-nodes-mode", dragNodesMode);

    // Click to select
    vp.querySelectorAll(".v14-clickable").forEach((el) => {
      el.addEventListener("click", (e) => {
        if (dragNodesMode) return;
        e.stopPropagation();
        selectElement(el.getAttribute("data-sysml-id"), { from: "svg" });
      });
    });

    // Drag individual SVG nodes when dragNodesMode is ON (persists to layout.json)
    vp.querySelectorAll(".v14-node").forEach((nodeEl) => {
      nodeEl.addEventListener("mousedown", (e) => {
        if (!dragNodesMode || e.button !== 0) return;
        e.stopPropagation();
        e.preventDefault();
        const nodeId = nodeEl.getAttribute("data-node-id") || nodeEl.getAttribute("data-sysml-id");
        const coords = (STATE.node_coords && STATE.node_coords[vname] && STATE.node_coords[vname][nodeId]) || null;
        if (!coords) return;
        const tf = viewTf[vname];
        const startX = e.clientX;
        const startY = e.clientY;
        let dxSvg = 0;
        let dySvg = 0;

        function onMove(me) {
          dxSvg = (me.clientX - startX) / tf.scale;
          dySvg = (me.clientY - startY) / tf.scale;
          nodeEl.setAttribute("transform", "translate(" + dxSvg.toFixed(1) + "," + dySvg.toFixed(1) + ")");
        }
        async function onUp() {
          window.removeEventListener("mousemove", onMove);
          window.removeEventListener("mouseup", onUp);
          if (Math.abs(dxSvg) < 2 && Math.abs(dySvg) < 2) {
            nodeEl.removeAttribute("transform");
            return;
          }
          const newX = Math.max(8, coords.x + dxSvg);
          const newY = Math.max(8, coords.y + dySvg);
          const res = await apiPost("/api/layout", { view: vname, nodes: { [nodeId]: { x: newX, y: newY } } });
          if (res.status === 200 && res.data.state) {
            applyNewState(res.data.state, false);
            showToast("已保存节点位置到 layout.json（未修改 model.sysml）");
          }
        }
        window.addEventListener("mousemove", onMove);
        window.addEventListener("mouseup", onUp);
      });
    });
  }

  // Bind pan & zoom once per viewport
  for (const vname of SVG_VIEWS) {
    const vp = document.getElementById("vp-" + vname);
    vp.addEventListener("wheel", (e) => {
      e.preventDefault();
      const tf = viewTf[vname];
      const factor = e.deltaY < 0 ? 1.12 : 1 / 1.12;
      const newScale = Math.min(3.0, Math.max(0.2, tf.scale * factor));
      const rect = vp.getBoundingClientRect();
      const mx = e.clientX - rect.left;
      const my = e.clientY - rect.top;
      tf.tx = mx - (mx - tf.tx) * (newScale / tf.scale);
      tf.ty = my - (my - tf.ty) * (newScale / tf.scale);
      tf.scale = newScale;
      applySvgTransform(vname);
    }, { passive: false });

    vp.addEventListener("mousedown", (e) => {
      if (e.button !== 0 || (dragNodesMode && e.target.closest(".v14-node"))) return;
      const tf = viewTf[vname];
      const sx = e.clientX - tf.tx;
      const sy = e.clientY - tf.ty;
      vp.classList.add("dragging-pan");
      function onMove(me) { tf.tx = me.clientX - sx; tf.ty = me.clientY - sy; applySvgTransform(vname); }
      function onUp() {
        vp.classList.remove("dragging-pan");
        window.removeEventListener("mousemove", onMove);
        window.removeEventListener("mouseup", onUp);
      }
      window.addEventListener("mousemove", onMove);
      window.addEventListener("mouseup", onUp);
    });
  }

  function renderSvgs(refit) {
    if (!STATE || !STATE.svgs) return;
    for (const vname of SVG_VIEWS) {
      const vp = document.getElementById("vp-" + vname);
      vp.innerHTML = STATE.svgs[vname] || "";
      bindSvgInteractions(vname);
      if (refit || !viewTf[vname].fitted) fitView(vname);
      else applySvgTransform(vname);
    }
    if (selectedId) highlightSvg(selectedId);
  }

  // ---- GridView ----
  function renderGridView() {
    const container = document.getElementById("vp-GridView");
    const gv = STATE && STATE.grid_view;
    if (!gv) { container.innerHTML = ""; return; }
    const devMap = {};
    for (const d of (STATE.deviations_from_v1 || [])) devMap[d.path] = d;

    const srcCls = (s) => {
      const t = String(s || "");
      if (t.includes("用户")) return "tag-src-user";
      if (t.includes("AI") || t.includes("ai")) return "tag-src-ai";
      if (t.includes("待核")) return "tag-src-pending";
      return "tag-src-default";
    };
    const modeCls = (m) => m === "公式值" ? "tag-formula" : (m === "覆写值" ? "tag-override" : "tag-default");

    let html = '<div class="grid-section-title">一、入模参数明细（共 ' + (gv.parameters || []).length + ' 项 · 点击行编辑或跳转源码）</div>';
    html += '<table class="v14-table"><thead><tr><th>部件</th><th>属性</th><th>当前值</th><th>求值模式</th><th>标记</th><th>来源与依据</th><th>行号</th></tr></thead><tbody>';
    for (const p of (gv.parameters || [])) {
      const isSel = selectedId === p.sysml_id;
      const dev = devMap[p.attr_path];
      const sc = p.source_category || "未标注";
      html += '<tr class="' + (isSel ? "selected" : "") + '" data-sysml-id="' + esc(p.sysml_id) + '">' +
        '<td><strong>' + esc(p.owner_short) + '</strong> ' + esc(p.owner_name) + '</td>' +
        '<td><span class="mono">' + esc(p.attr_path) + '</span> · ' + esc(p.zh_label) + '</td>' +
        '<td class="mono"><strong>' + esc(p.value_text) + '</strong> ' + esc(p.unit) + '</td>' +
        '<td><span class="tag ' + modeCls(p.value_mode) + '">' + esc(p.value_mode) + '</span></td>' +
        '<td>' +
          (p.locked ? '<span class="tag tag-lock">🔒 锁定</span>' : '') +
          (p.equivalent_badge ? '<span class="tag tag-eq">' + esc(p.equivalent_badge) + '</span>' : '') +
          (dev ? '<span class="tag tag-dev" title="v1 原值: ' + esc(dev.v1_value) + '">偏离 v1</span>' : '') +
        '</td>' +
        '<td><span class="tag ' + srcCls(sc) + '">' + esc(sc) + '</span>' +
          (p.basis_note ? '<div style="font-size:11px;color:#475569;margin-top:2px;">' + esc(p.basis_note) + '</div>' : '') +
        '</td>' +
        '<td class="mono">L' + p.start_line + '</td></tr>';
    }
    html += '</tbody></table>';

    html += '<div class="grid-section-title">二、需求与验证追踪矩阵（共 ' + (gv.requirements || []).length + ' 项）</div>';
    html += '<table class="v14-table"><thead><tr><th>ID</th><th>定义</th><th>说明</th><th>约束</th><th>Judge 键 & unitScale</th><th>验证状态 & 实测值</th><th>行号</th></tr></thead><tbody>';
    for (const r of (gv.requirements || [])) {
      const isSel = selectedId === r.sysml_id;
      const stCls = r.verify_status === "PASS" ? "tag-ok" : (r.verify_status === "FAIL" ? "tag-fail" : "tag-default");
      html += '<tr class="' + (isSel ? "selected" : "") + '" data-sysml-id="' + esc(r.sysml_id) + '">' +
        '<td class="mono"><strong>' + esc(r.short_name) + '</strong></td>' +
        '<td><strong>' + esc(r.def_name) + '</strong></td>' +
        '<td>' + esc(r.doc) + '</td>' +
        '<td class="mono">' + esc(r.constraint_expr) + '</td>' +
        '<td><div class="mono">' + esc(r.judge_metric_key) + '</div><span class="tag tag-formula">' + esc(r.unit_scale_note) + '</span>' +
          (r.auto_verifiable ? '' : '<span class="tag tag-default">未自动验证</span>') + '</td>' +
        '<td><span class="tag ' + stCls + '">' + esc(r.verify_status) + '</span>' +
          (r.measured_value ? '<div class="mono" style="margin-top:3px;">' + esc(r.measured_value) + '</div>' : '') + '</td>' +
        '<td class="mono">L' + r.start_line + '</td></tr>';
    }
    html += '</tbody></table>';
    container.innerHTML = html;
    container.querySelectorAll("tr[data-sysml-id]").forEach((tr) => {
      tr.addEventListener("click", () => selectElement(tr.getAttribute("data-sysml-id"), { from: "grid" }));
    });
  }

  // ---- Source Viewer ----
  function renderSource() {
    const srcEl = document.getElementById("source-scroll");
    const lines = ((STATE && STATE.sysml_source) || "").split(/\r?\n/);
    let html = "";
    for (let i = 0; i < lines.length; i++) {
      html += '<div class="code-line" data-line="' + (i + 1) + '"><span class="line-no">' + (i + 1) + '</span><span>' + esc(lines[i]) + '</span></div>';
    }
    srcEl.innerHTML = html;
  }

  function highlightSourceLines(s, e, doScroll) {
    const srcEl = document.getElementById("source-scroll");
    srcEl.querySelectorAll(".code-line.line-active").forEach((l) => l.classList.remove("line-active"));
    if (!s || s < 1) return;
    const end = Math.max(s, e || s);
    let first = null;
    for (let ln = s; ln <= end; ln++) {
      const el = srcEl.querySelector('.code-line[data-line="' + ln + '"]');
      if (el) { el.classList.add("line-active"); if (!first) first = el; }
    }
    document.getElementById("source-status").textContent = " · 已定位 L" + s + (end > s ? "–L" + end : "");
    if (doScroll && first) {
      document.getElementById("source-pane").classList.remove("collapsed");
      document.getElementById("btn-toggle-source").textContent = "折叠源码";
      first.scrollIntoView({ behavior: "smooth", block: "center" });
    }
  }

  // ---- Right Inspector (with Controlled Numeric & Doc Editing) ----
  function renderOverviewDetail() {
    const panel = document.getElementById("detail-panel");
    document.getElementById("sel-badge").textContent = "模型总览";
    if (!STATE) return;
    let html = '<div class="detail-card">' +
      '<div class="detail-stereo">«package» V14 常驻工作台</div>' +
      '<div class="detail-title">' + esc(STATE.package_name) + '</div>' +
      '<div class="detail-zh">' + esc(STATE.doc) + '</div>' +
      '<div class="kv-sub">版本: <strong>' + esc(STATE.active_version) + '</strong> · 解析: ' + esc(STATE.parse_mode) + ' (' + esc(STATE.parse_elapsed_ms) + ' ms)</div>' +
      '</div>';

    // Deviations from v1
    const devs = STATE.deviations_from_v1 || [];
    html += '<div class="detail-sec-h">偏离 v1 基线清单（' + devs.length + ' 项）</div>';
    if (devs.length === 0) {
      html += '<div class="kv-row"><div class="kv-sub">当前参数与 v1 基线完全一致。</div></div>';
    } else {
      for (const d of devs) {
        html += '<div class="kv-row"><div class="kv-top"><span class="kv-name mono">' + esc(d.path) + '</span><span class="tag tag-dev">偏离 v1</span></div>' +
          '<div class="kv-sub mono">v1: ' + esc(d.v1_value) + ' → 当前: <strong>' + esc(d.current_value) + '</strong></div></div>';
      }
    }

    // Recent changes
    const chs = STATE.recent_changes || [];
    if (chs.length > 0) {
      html += '<div class="detail-sec-h">本次会话修改记录（最近 ' + chs.length + ' 条）</div>';
      for (const c of chs.slice(0, 10)) {
        html += '<div class="kv-row"><div class="kv-top"><span class="kv-name mono">' + esc(c.path) + '</span>' +
          (c.unlocked ? '<span class="tag tag-lock">已解锁</span>' : '') +
          (c.deviates_from_v1 ? '<span class="tag tag-dev">偏离 v1</span>' : '') + '</div>' +
          '<div class="kv-sub mono">' + esc(c.old_value) + ' → <strong>' + esc(c.new_value) + '</strong></div></div>';
      }
    }
    panel.innerHTML = html;
  }

  function renderElementDetail(sysmlId) {
    const el = STATE && STATE.elements && STATE.elements[sysmlId];
    if (!el) { renderOverviewDetail(); return; }
    const panel = document.getElementById("detail-panel");
    document.getElementById("sel-badge").textContent = el.short_name || el.kind;

    const devMap = {};
    for (const d of (STATE.deviations_from_v1 || [])) devMap[d.path] = d;

    let badgesHtml = "";
    for (const b of (el.badges || [])) {
      const cls = (b.kind === "locked" || b.kind === "judge_fail") ? "tag-fail" : (b.kind === "equivalent" ? "tag-eq" : ((b.kind === "verified" || b.kind === "judge_pass") ? "tag-ok" : "tag-formula"));
      badgesHtml += '<span class="tag ' + cls + '">' + esc(b.text) + "</span>";
    }

    let html = '<div class="detail-card">' +
      '<div class="detail-stereo">' + esc(el.stereotype) + ' · <span class="mono">' + esc(el.sysml_id) + '</span></div>' +
      '<div class="detail-title">' + (el.short_name ? "&lt;" + esc(el.short_name) + "&gt; " : "") + esc(el.en_name) + '</div>' +
      '<div class="detail-zh">' + esc(el.zh_name) + '</div>' +
      '<div>' + badgesHtml + '<span class="tag tag-default mono">L' + el.start_line + '–L' + el.end_line + '</span></div>' +
      '</div>';

    // Editable Chinese Name / Doc (Stage B) for parts, requirements, root package
    if (!STATE.readonly && ["part_usage", "requirement", "package"].includes(el.kind) && el.sysml_id !== "pkg:Library") {
      const docVal = el.kind === "requirement" ? (el.doc || "") : (el.zh_name || "");
      html += '<div class="kv-row">' +
        '<div class="kv-name">中文名 / 说明（doc 注释 · 严禁含数值防漂移）</div>' +
        '<div class="edit-row">' +
        '<input type="text" id="doc-edit-input" class="edit-input edit-input-text" value="' + esc(docVal) + '" />' +
        '<button id="btn-save-doc" class="edit-save-btn">保存说明</button>' +
        '</div></div>';
    }

    // Editable Attributes (Stage B)
    if (el.attributes && el.attributes.length > 0) {
      const srcCls = (s) => {
        const t = String(s || "");
        if (t.includes("用户")) return "tag-src-user";
        if (t.includes("AI") || t.includes("ai")) return "tag-src-ai";
        if (t.includes("待核")) return "tag-src-pending";
        return "tag-src-default";
      };
      const modeCls = (m) => m === "公式值" ? "tag-formula" : (m === "覆写值" ? "tag-override" : "tag-default");
      html += '<div class="detail-sec-h">参数属性（' + el.attributes.length + ' 项 · 原地 value_span 回写）</div>';
      for (const a of el.attributes) {
        const dev = devMap[a.attr_path];
        const sc = a.source_category || "未标注";
        html += '<div class="kv-row">' +
          '<div class="kv-top"><span class="kv-name">' + esc(a.attr_name) + ' · ' + esc(a.zh_label) + '</span>' +
          '<span class="kv-val">' + esc(a.value_text) + ' ' + esc(a.unit) + '</span></div>' +
          '<div class="kv-sub">' +
          '<span class="tag ' + modeCls(a.value_mode) + '">' + esc(a.value_mode) + '</span>' +
          '<span class="tag ' + srcCls(sc) + '">来源: ' + esc(sc) + '</span>' +
          (a.locked ? '<span class="tag tag-lock">🔒 用户锁定 (@Locked)</span>' : '') +
          (a.equivalent_badge ? '<span class="tag tag-eq">' + esc(a.equivalent_badge) + '</span>' : '') +
          (dev ? '<span class="tag tag-dev">偏离 v1 (' + esc(dev.v1_value) + ')</span>' : '') +
          (a.formula_expr ? '<div class="mono" style="margin-top:3px;">公式: ' + esc(a.formula_expr) + '</div>' : '') +
          (a.basis_note ? '<div class="kv-basis">依据: ' + esc(a.basis_note) + '</div>' : '') +
          '</div>';
        if (!STATE.readonly) {
          html += '<div class="edit-row">' +
            '<input type="text" class="edit-input attr-edit-input" data-attr-path="' + esc(a.attr_path) + '" value="' + esc(a.value_text) + '" />' +
            '<button class="edit-save-btn attr-save-btn" data-attr-path="' + esc(a.attr_path) + '">修改</button>' +
            '</div>';
        }
        html += '</div>';
      }
    }

    if (el.audit_notes && el.audit_notes.length > 0) {
      html += '<div class="detail-sec-h">验证与工程审计信息</div>';
      for (const n of el.audit_notes) {
        html += '<div class="kv-row"><div class="kv-name">' + esc(n.label) + '</div><div class="kv-sub">' + esc(n.value) + '</div></div>';
      }
    }
    if (!STATE.readonly && STATE.mode === "v14_subset") {
      if (el.kind === "part_usage" && el.sysml_id !== "part:chassis" && el.sysml_id !== "def:ClimbingVehicle") {
        html += '<div style="margin-top:10px;"><button id="btn-detail-del-part" class="btn btn-danger" style="width:100%;">－ 删除此部件（预览级联影响）</button></div>';
      } else if (el.kind === "requirement") {
        html += '<div style="margin-top:10px;"><button id="btn-detail-del-req" class="btn btn-danger" style="width:100%;">－ 删除此需求条款</button></div>';
      }
    }
    panel.innerHTML = html;

    const btnDetailDelPart = document.getElementById("btn-detail-del-part");
    if (btnDetailDelPart) {
      btnDetailDelPart.addEventListener("click", () => openDeletePartModal(el.sysml_id.replace(/^part:/, "")));
    }
    const btnDetailDelReq = document.getElementById("btn-detail-del-req");
    if (btnDetailDelReq) {
      btnDetailDelReq.addEventListener("click", async () => {
        const res = await apiPost("/api/struct/delete-requirement", {
          target: el.short_name,
          unlock_confirmed: true,
          expected_version: STATE && STATE.version_token,
        });
        handleStructApiResponse(res, "已精确删除需求 " + el.short_name);
      });
    }

    const btnDoc = document.getElementById("btn-save-doc");
    if (btnDoc) {
      btnDoc.addEventListener("click", async () => {
        const val = document.getElementById("doc-edit-input").value;
        await submitPatch([{ kind: "doc", target: el.sysml_id, value: val }], false);
      });
    }
    panel.querySelectorAll(".attr-save-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const path = btn.getAttribute("data-attr-path");
        const inp = panel.querySelector('.attr-edit-input[data-attr-path="' + CSS.escape(path) + '"]');
        if (!inp) return;
        await submitPatch([{ kind: "attribute", target: path, value: inp.value }], false);
      });
    });
  }

  // ---- Write Operations with Optimistic Lock & @Locked Modal ----
  async function submitPatch(edits, unlockConfirmed) {
    const res = await apiPost("/api/patch", {
      edits,
      unlock_confirmed: !!unlockConfirmed,
      expected_version: STATE ? STATE.version_token : null,
    });
    if (res.status === 409) {
      showAlert("error", "<strong>并发冲突（409）：</strong>" + esc(res.data.message));
      return;
    }
    if (res.data.status === "locked_confirmation_required") {
      pendingLockedEdit = { edits };
      const item = (res.data.locked_items || [])[0] || {};
      document.getElementById("modal-locked-msg").textContent = item.message || "该项为用户锁定项 (@Locked)，确认解锁？";
      document.getElementById("modal-locked-detail").textContent =
        "属性: " + (item.path || "") + " | 当前值: " + item.current_value + " → 目标值: " + item.requested_value;
      document.getElementById("modal-locked").classList.remove("hidden");
      return;
    }
    if (res.status !== 200 || res.data.status !== "ok") {
      const errs = (res.data.errors || []).map((e) => e.message || e.code).join("；") || res.data.message || "回写失败";
      showAlert("error", "<strong>回写被拒绝（已自动回滚）：</strong>" + esc(errs));
      return;
    }
    if (res.data.state) applyNewState(res.data.state, false);
    showToast("已精准回写 model.sysml（注释与格式完整保留）");
  }

  async function triggerSync(confirmBackendSwitch, rewriteControl) {
    const res = await apiPost("/api/sync", {
      confirm_backend_switch: !!confirmBackendSwitch,
      rewrite_control: !!rewriteControl,
      expected_version: STATE ? STATE.version_token : null,
    });
    if (res.status === 409) {
      showAlert("error", "<strong>并发冲突（409）：</strong>" + esc(res.data.message));
      return;
    }
    if (res.data.status === "backend_switch_confirmation_required") {
      document.getElementById("modal-backend-msg").textContent = res.data.message || "检测到后端切换需求。";
      const ul = document.getElementById("modal-backend-reasons");
      ul.innerHTML = (res.data.reasons || []).map((r) => "<li>" + esc(r) + "</li>").join("");
      document.getElementById("modal-backend").classList.remove("hidden");
      return;
    }
    if (res.data.status === "control_rewrite_confirmation_required") {
      pendingSyncConfirmBackend = !!confirmBackendSwitch;
      document.getElementById("modal-ctrl-msg").textContent = res.data.message || "结构已变更，需重写多体控制区段。";
      const ul = document.getElementById("modal-ctrl-reasons");
      ul.innerHTML = (res.data.reasons || []).map((r) => "<li>" + esc(r) + "</li>").join("");
      const bs = res.data.budget_status || {};
      document.getElementById("modal-ctrl-budget").textContent = bs.authorized
        ? ("预算授权有效 | 模型: " + bs.model + " | 剩余请求: " + bs.remaining_requests + "/" + bs.max_requests + " | 剩余额度: $" + bs.remaining_cost_usd)
        : ("预算状态: " + (bs.message || "未授权（请先运行 .\\v14.ps1 authorize 配置 执行授权/共享预算.json）"));
      document.getElementById("btn-ctrl-confirm").disabled = !bs.authorized;
      document.getElementById("modal-ctrl-rewrite").classList.remove("hidden");
      return;
    }
    if (res.status !== 200 || res.data.status !== "ok") {
      const errs = (res.data.issues || []).join("；") || res.data.message || "同步失败";
      showAlert("error", "<strong>同步门禁未通过：</strong>" + esc(errs));
      return;
    }
    if (res.data.state) applyNewState(res.data.state, false);
    showToast(res.data.message || ("同步完成：" + res.data.version_id));
  }

  // ---- M3 Controlled Structural Editing Modals ----
  function handleStructApiResponse(res, okMsg) {
    if (res.status === 409) {
      showAlert("error", "<strong>并发冲突（409）：</strong>" + esc(res.data.message));
      return false;
    }
    if (res.status !== 200 || res.data.status !== "ok") {
      const errs = (res.data.errors || []).map((e) => e.message || e.code).join("；") || res.data.message || "结构编辑被拒绝（已原子回滚）";
      showAlert("error", "<strong>结构编辑被拦截（已原子回滚）：</strong>" + esc(errs));
      return false;
    }
    if (res.data.state) applyNewState(res.data.state, true);
    showToast(okMsg || "已完成受控结构更新（已刷新全部视图）");
    return true;
  }

  function renderAddPartParamFields() {
    const ptype = document.getElementById("ap-type").value;
    const box = document.getElementById("ap-params-box");
    if (ptype === "Wheel") {
      box.innerHTML =
        '<label>轮组角色<select id="ap-p-role"><option value="auxiliary">auxiliary · 辅助轮</option><option value="main">main · 主轮</option></select></label>' +
        '<label>主动驱动<select id="ap-p-driven"><option value="true">true · 主动轮</option><option value="false">false · 从动轮</option></select></label>' +
        '<label>dx (m)<input type="number" step="0.01" id="ap-p-dx" value="0.58" /></label>' +
        '<label>dz (m)<input type="number" step="0.01" id="ap-p-dz" value="0.06" /></label>' +
        '<label>半径 radius (m)<input type="number" step="0.005" id="ap-p-radius" value="0.08" /></label>' +
        '<label>轮组质量 wheelMass (kg)<input type="number" step="0.1" id="ap-p-wmass" value="0.8" /></label>' +
        '<label>总扭矩上限 torqueLimit (N·m)<input type="number" step="1" id="ap-p-tlim" value="14" /></label>' +
        '<label>等效轮数<input type="number" step="1" id="ap-p-eq" value="2" /></label>';
    } else if (ptype === "SwingArm") {
      box.innerHTML =
        '<label>dx (m)<input type="number" step="0.01" id="ap-p-dx" value="0.32" /></label>' +
        '<label>dz (m)<input type="number" step="0.01" id="ap-p-dz" value="0.04" /></label>' +
        '<label>臂长 armDx (m)<input type="number" step="0.01" id="ap-p-armdx" value="0.18" /></label>' +
        '<label>摆臂质量 armMass (kg)<input type="number" step="0.1" id="ap-p-amass" value="1.5" /></label>' +
        '<label>最小摆角 phiMinDeg (°)<input type="number" step="1" id="ap-p-pmin" value="-25" /></label>' +
        '<label>最大摆角 phiMaxDeg (°)<input type="number" step="1" id="ap-p-pmax" value="35" /></label>' +
        '<label>最大扭矩 maxTorque (N·m)<input type="number" step="1" id="ap-p-mt" value="40" /></label>' +
        '<label>最大角速 maxOmega (rad/s)<input type="number" step="0.1" id="ap-p-mo" value="1.2" /></label>';
    } else if (ptype === "Slider") {
      box.innerHTML =
        '<label>轴向 axisX<input type="number" step="0.1" id="ap-p-ax" value="1.0" /></label>' +
        '<label>轴向 axisZ<input type="number" step="0.1" id="ap-p-az" value="0.0" /></label>' +
        '<label>行程下限 sMin (m)<input type="number" step="0.01" id="ap-p-smin" value="0.0" /></label>' +
        '<label>行程上限 sMax (m)<input type="number" step="0.01" id="ap-p-smax" value="0.1" /></label>' +
        '<label>质量 sliderMass (kg)<input type="number" step="0.1" id="ap-p-smass" value="1.0" /></label>' +
        '<label>最大推力 maxForce (N)<input type="number" step="10" id="ap-p-mf" value="250" /></label>' +
        '<label>最大速度 maxSpeed (m/s)<input type="number" step="0.01" id="ap-p-ms" value="0.12" /></label>';
    } else {
      box.innerHTML = '<div class="kv-sub" style="grid-column:1/-1;">载荷质量默认并入 chassis.bodyMass，仅添加固定连接 FixedJoint。</div>';
    }
  }

  function openAddPartModal() {
    const cat = (STATE && STATE.struct_catalog) || {};
    const mountSel = document.getElementById("ap-mount");
    mountSel.innerHTML = (cat.mount_targets || []).map((m) => '<option value="' + esc(m.id) + '">' + esc(m.label) + "</option>").join("");
    document.getElementById("ap-id").value = "";
    document.getElementById("ap-zh").value = "";
    renderAddPartParamFields();
    document.getElementById("modal-add-part").classList.remove("hidden");
  }

  async function refreshDeletePreview() {
    const target = document.getElementById("dp-target").value;
    const box = document.getElementById("dp-preview-box");
    const submitBtn = document.getElementById("btn-dp-submit");
    if (!target) {
      box.textContent = "当前无可删除部件。";
      submitBtn.disabled = true;
      return;
    }
    const res = await apiPost("/api/struct/delete-part", {
      target,
      preview_only: true,
      expected_version: STATE && STATE.version_token,
    });
    const imp = res.data.impact || {};
    if (res.data.status === "illegal_configuration") {
      box.innerHTML = '<div style="color:#b91c1c;"><strong>禁止删除（构型非法）：</strong>' + esc((res.data.errors || []).map((e) => e.message).join("；")) + "</div>";
      submitBtn.disabled = true;
      return;
    }
    submitBtn.disabled = false;
    const deps = (imp.dependent_parts || []).map((d) => d.id + "(" + d.type + ")").join(", ") || "无";
    const conns = (imp.affected_connections || []).map((c) => c.short_name + " " + c.id).join(", ") || "无";
    const ports = (imp.orphan_chassis_ports || []).join(", ") || "无";
    const locks = (imp.locked_keys_to_remove || []).join(", ") || "无";
    box.innerHTML =
      "<div><strong>待删主部件：</strong>" + esc(target) + "</div>" +
      "<div><strong>级联删除下游子部件：</strong>" + esc(deps) + "</div>" +
      "<div><strong>自动清理关联连接：</strong>" + esc(conns) + "</div>" +
      "<div><strong>自动清理孤儿 Chassis 端口：</strong>" + esc(ports) + "</div>" +
      "<div><strong>同步清理 @Locked 锁键：</strong>" + esc(locks) + "</div>";
  }

  function openDeletePartModal(preselectId) {
    const cat = (STATE && STATE.struct_catalog) || {};
    const sel = document.getElementById("dp-target");
    const items = cat.deletable_parts || [];
    sel.innerHTML = items.map((p) => '<option value="' + esc(p.id) + '">' + esc("<" + p.short_name + "> " + p.id + " : " + p.type + " (" + p.zh_name + ")") + "</option>").join("");
    if (preselectId && items.some((p) => p.id === preselectId)) sel.value = preselectId;
    document.getElementById("modal-del-part").classList.remove("hidden");
    refreshDeletePreview();
  }

  function openConnModal() {
    const cat = (STATE && STATE.struct_catalog) || {};
    const box = document.getElementById("cn-list-box");
    let html = "";
    for (const c of (cat.connections || [])) {
      html += '<div class="mini-list-row"><span><strong>&lt;' + esc(c.short_name) + '&gt;</strong> ' + esc(c.id) + ' : ' + esc(c.joint_type) + ' (' + esc(c.source) + ' → ' + esc(c.target) + ')</span>' +
        '<button class="btn-xs cn-del-btn" data-conn-id="' + esc(c.short_name) + '">删连接</button></div>';
    }
    html += '<div style="margin-top:6px;font-weight:600;">Chassis 端口：</div>';
    for (const p of (cat.chassis_ports || [])) {
      html += '<div class="mini-list-row"><span>chassis.' + esc(p) + ' : MountPort</span>' +
        '<button class="btn-xs pt-del-btn" data-port-name="' + esc(p) + '">删空闲端口</button></div>';
    }
    box.innerHTML = html;
    box.querySelectorAll(".cn-del-btn").forEach((b) => {
      b.addEventListener("click", async () => {
        const res = await apiPost("/api/struct/delete-connection", {
          target: b.getAttribute("data-conn-id"),
          expected_version: STATE && STATE.version_token,
        });
        if (handleStructApiResponse(res, "已删除连接")) openConnModal();
      });
    });
    box.querySelectorAll(".pt-del-btn").forEach((b) => {
      b.addEventListener("click", async () => {
        const res = await apiPost("/api/struct/delete-port", {
          port_name: b.getAttribute("data-port-name"),
          expected_version: STATE && STATE.version_token,
        });
        if (handleStructApiResponse(res, "已删除空闲端口")) openConnModal();
      });
    });
    document.getElementById("modal-conn").classList.remove("hidden");
  }

  function openReqModal() {
    const cat = (STATE && STATE.struct_catalog) || {};
    const box = document.getElementById("rq-list-box");
    let html = "";
    for (const r of (cat.requirements || [])) {
      html += '<div class="mini-list-row"><span><strong>&lt;' + esc(r.short_name) + '&gt;</strong> ' + esc(r.def_name) + ' · ' + esc(r.doc) + '</span>' +
        '<button class="btn-xs rq-del-btn" data-req-short="' + esc(r.short_name) + '">删除</button></div>';
    }
    box.innerHTML = html || "暂无需求";
    box.querySelectorAll(".rq-del-btn").forEach((b) => {
      b.addEventListener("click", async () => {
        const res = await apiPost("/api/struct/delete-requirement", {
          target: b.getAttribute("data-req-short"),
          unlock_confirmed: true,
          expected_version: STATE && STATE.version_token,
        });
        if (handleStructApiResponse(res, "已删除需求")) openReqModal();
      });
    });
    document.getElementById("modal-req").classList.remove("hidden");
  }

  // ---- Selection & Tab Sync ----
  function highlightSvg(sysmlId) {
    document.querySelectorAll(".v14-clickable.v14-selected").forEach((n) => n.classList.remove("v14-selected"));
    if (!sysmlId) return;
    const el = STATE && STATE.elements && STATE.elements[sysmlId];
    const ids = [sysmlId];
    if (el && el.parent_sysml_id) ids.push(el.parent_sysml_id);
    for (const tid of ids) {
      document.querySelectorAll('.v14-clickable[data-sysml-id="' + CSS.escape(tid) + '"]').forEach((n) => n.classList.add("v14-selected"));
    }
  }

  function selectElement(sysmlId, opts) {
    opts = opts || {};
    selectedId = sysmlId;
    highlightSvg(sysmlId);
    renderTree();
    renderElementDetail(sysmlId);
    const el = STATE && STATE.elements && STATE.elements[sysmlId];
    if (el) highlightSourceLines(el.start_line, el.end_line, opts.from !== "source");
    if (activeTab === "GridView") renderGridView();
  }

  function switchTab(tabName) {
    activeTab = tabName;
    document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b.getAttribute("data-tab") === tabName));
    for (const vn of SVG_VIEWS) document.getElementById("vp-" + vn).classList.toggle("active", vn === tabName);
    document.getElementById("vp-GridView").classList.toggle("active", tabName === "GridView");
    document.getElementById("canvas-controls").classList.toggle("hidden", tabName === "GridView");
    if (SVG_VIEWS.includes(tabName) && !viewTf[tabName].fitted) requestAnimationFrame(() => fitView(tabName));
  }

  function applyNewState(newState, refit) {
    STATE = newState;
    renderTopBar();
    renderJudgeSummary();
    renderTree();
    renderSvgs(refit);
    renderGridView();
    renderSource();
    if (selectedId && STATE.elements && STATE.elements[selectedId]) renderElementDetail(selectedId);
    else renderOverviewDetail();
  }

  async function loadState(refit) {
    const res = await apiGet("/api/state");
    if (res.status === 200) applyNewState(res.data, !!refit);
  }

  // ---- Wire Toolbar, Modals, Source Reverse Lookup & SSE ----
  document.querySelectorAll(".tab-btn").forEach((b) => b.addEventListener("click", () => switchTab(b.getAttribute("data-tab"))));
  document.getElementById("btn-overview").addEventListener("click", () => { selectedId = null; highlightSvg(null); renderOverviewDetail(); });
  document.getElementById("btn-zoom-in").addEventListener("click", () => { if (viewTf[activeTab]) { viewTf[activeTab].scale = Math.min(3, viewTf[activeTab].scale * 1.2); applySvgTransform(activeTab); } });
  document.getElementById("btn-zoom-out").addEventListener("click", () => { if (viewTf[activeTab]) { viewTf[activeTab].scale = Math.max(0.2, viewTf[activeTab].scale / 1.2); applySvgTransform(activeTab); } });
  document.getElementById("btn-fit").addEventListener("click", () => { if (viewTf[activeTab]) fitView(activeTab); });
  document.getElementById("btn-reset-zoom").addEventListener("click", () => { if (viewTf[activeTab]) { viewTf[activeTab] = { scale: 1, tx: 16, ty: 16, fitted: true }; applySvgTransform(activeTab); } });

  document.getElementById("btn-drag-mode").addEventListener("click", (e) => {
    dragNodesMode = !dragNodesMode;
    e.target.textContent = dragNodesMode ? "✥ 节点拖拽: 开" : "✥ 节点拖拽: 关";
    e.target.classList.toggle("btn-active", dragNodesMode);
    for (const vn of SVG_VIEWS) document.getElementById("vp-" + vn).classList.toggle("drag-nodes-mode", dragNodesMode);
  });

  document.getElementById("btn-reset-layout").addEventListener("click", async () => {
    const res = await apiPost("/api/layout/reset", {});
    if (res.status === 200 && res.data.state) { applyNewState(res.data.state, true); showToast("已完成一键重排"); }
  });

  document.getElementById("btn-undo").addEventListener("click", async () => {
    const res = await apiPost("/api/undo", { expected_version: STATE && STATE.version_token });
    if (res.status === 200 && res.data.state) { applyNewState(res.data.state, false); showToast("已撤销修改"); }
  });

  document.getElementById("btn-redo").addEventListener("click", async () => {
    const res = await apiPost("/api/redo", { expected_version: STATE && STATE.version_token });
    if (res.status === 200 && res.data.state) { applyNewState(res.data.state, false); showToast("已重做修改"); }
  });

  document.getElementById("btn-restore-synced").addEventListener("click", async () => {
    const res = await apiPost("/api/restore", { target: "last_synced", expected_version: STATE && STATE.version_token });
    if (res.status === 200 && res.data.state) { applyNewState(res.data.state, false); showToast("已还原到上次同步版"); }
  });

  document.getElementById("btn-restore-confirmed").addEventListener("click", async () => {
    const res = await apiPost("/api/restore", { target: "confirmed", expected_version: STATE && STATE.version_token });
    if (res.status === 200 && res.data.state) { applyNewState(res.data.state, false); showToast("已还原到确认版"); }
  });

  document.getElementById("btn-confirm").addEventListener("click", async () => {
    const res = await apiPost("/api/confirm", { actor: "studio_user", expected_version: STATE && STATE.version_token });
    if (res.status === 200 && res.data.state) { applyNewState(res.data.state, false); showToast("已锁定 model.sysml 与 spec_audit.json 确认哈希"); }
    else showAlert("error", esc((res.data.issues || [res.data.message]).join("；")));
  });

  document.getElementById("btn-sync").addEventListener("click", () => triggerSync(false, false));

  document.getElementById("btn-struct-add-part").addEventListener("click", openAddPartModal);
  document.getElementById("btn-struct-del-part").addEventListener("click", () => openDeletePartModal(null));
  document.getElementById("btn-struct-conn").addEventListener("click", openConnModal);
  document.getElementById("btn-struct-req").addEventListener("click", openReqModal);

  document.getElementById("ap-type").addEventListener("change", renderAddPartParamFields);
  document.getElementById("btn-ap-cancel").addEventListener("click", () => document.getElementById("modal-add-part").classList.add("hidden"));
  document.getElementById("btn-ap-submit").addEventListener("click", async () => {
    const ptype = document.getElementById("ap-type").value;
    const pid = document.getElementById("ap-id").value.trim();
    const mount = document.getElementById("ap-mount").value;
    const zh = document.getElementById("ap-zh").value.trim();
    const params = {};
    if (ptype === "Wheel") {
      params.role = document.getElementById("ap-p-role").value;
      params.driven = document.getElementById("ap-p-driven").value === "true";
      params.dx = parseFloat(document.getElementById("ap-p-dx").value);
      params.dz = parseFloat(document.getElementById("ap-p-dz").value);
      params.radius = parseFloat(document.getElementById("ap-p-radius").value);
      params.wheelMass = parseFloat(document.getElementById("ap-p-wmass").value);
      params.torqueLimit = params.driven ? parseFloat(document.getElementById("ap-p-tlim").value) : 0.0;
      params.equivalentCount = parseInt(document.getElementById("ap-p-eq").value, 10) || 2;
    } else if (ptype === "SwingArm") {
      params.dx = parseFloat(document.getElementById("ap-p-dx").value);
      params.dz = parseFloat(document.getElementById("ap-p-dz").value);
      params.armDx = parseFloat(document.getElementById("ap-p-armdx").value);
      params.armMass = parseFloat(document.getElementById("ap-p-amass").value);
      params.phiMinDeg = parseFloat(document.getElementById("ap-p-pmin").value);
      params.phiMaxDeg = parseFloat(document.getElementById("ap-p-pmax").value);
      params.maxTorque = parseFloat(document.getElementById("ap-p-mt").value);
      params.maxOmega = parseFloat(document.getElementById("ap-p-mo").value);
    } else if (ptype === "Slider") {
      params.axisX = parseFloat(document.getElementById("ap-p-ax").value);
      params.axisZ = parseFloat(document.getElementById("ap-p-az").value);
      params.sMin = parseFloat(document.getElementById("ap-p-smin").value);
      params.sMax = parseFloat(document.getElementById("ap-p-smax").value);
      params.sliderMass = parseFloat(document.getElementById("ap-p-smass").value);
      params.maxForce = parseFloat(document.getElementById("ap-p-mf").value);
      params.maxSpeed = parseFloat(document.getElementById("ap-p-ms").value);
    }
    const res = await apiPost("/api/struct/add-part", {
      part_type: ptype,
      part_id: pid,
      mount,
      zh_name: zh || null,
      params,
      expected_version: STATE && STATE.version_token,
    });
    if (handleStructApiResponse(res, "已新增冻结库部件 " + pid + "（结构已变更）")) {
      document.getElementById("modal-add-part").classList.add("hidden");
    }
  });

  document.getElementById("dp-target").addEventListener("change", refreshDeletePreview);
  document.getElementById("btn-dp-cancel").addEventListener("click", () => document.getElementById("modal-del-part").classList.add("hidden"));
  document.getElementById("btn-dp-submit").addEventListener("click", async () => {
    const target = document.getElementById("dp-target").value;
    const res = await apiPost("/api/struct/delete-part", {
      target,
      cascade: true,
      unlock_confirmed: true,
      expected_version: STATE && STATE.version_token,
    });
    if (handleStructApiResponse(res, "已精确删除部件 " + target + " 及关联记录")) {
      document.getElementById("modal-del-part").classList.add("hidden");
    }
  });

  document.getElementById("btn-cn-close").addEventListener("click", () => document.getElementById("modal-conn").classList.add("hidden"));
  document.getElementById("btn-cn-add").addEventListener("click", async () => {
    const srcRaw = document.getElementById("cn-src").value.trim().split(".");
    const tgtRaw = document.getElementById("cn-tgt").value.trim().split(".");
    const res = await apiPost("/api/struct/add-connection", {
      joint_type: document.getElementById("cn-type").value,
      source_part: srcRaw[0] || "",
      source_port: srcRaw[1] || "",
      target_part: tgtRaw[0] || "",
      target_port: tgtRaw[1] || "",
      replace_existing: document.getElementById("cn-replace").checked,
      expected_version: STATE && STATE.version_token,
    });
    if (handleStructApiResponse(res, "已更新关节连接")) openConnModal();
  });
  document.getElementById("btn-pt-add").addEventListener("click", async () => {
    const pname = document.getElementById("pt-new-name").value.trim();
    const res = await apiPost("/api/struct/add-port", {
      port_name: pname,
      expected_version: STATE && STATE.version_token,
    });
    if (handleStructApiResponse(res, "已新增 Chassis 端口 " + pname)) {
      document.getElementById("pt-new-name").value = "";
      openConnModal();
    }
  });

  document.getElementById("btn-rq-close").addEventListener("click", () => document.getElementById("modal-req").classList.add("hidden"));
  document.getElementById("btn-rq-add").addEventListener("click", async () => {
    const key = document.getElementById("rq-key").value.trim();
    const res = await apiPost("/api/struct/add-requirement", {
      short_name: document.getElementById("rq-short").value.trim() || null,
      def_name: document.getElementById("rq-def").value.trim(),
      doc: document.getElementById("rq-doc").value.trim(),
      judge_metric_key: key,
      auto_verifiable: !!key,
      expected_version: STATE && STATE.version_token,
    });
    if (handleStructApiResponse(res, "已新增需求条款")) {
      document.getElementById("rq-short").value = "";
      document.getElementById("rq-def").value = "";
      document.getElementById("rq-doc").value = "";
      document.getElementById("rq-key").value = "";
      openReqModal();
    }
  });

  document.getElementById("btn-ctrl-cancel").addEventListener("click", () => {
    document.getElementById("modal-ctrl-rewrite").classList.add("hidden");
  });
  document.getElementById("btn-ctrl-confirm").addEventListener("click", async () => {
    document.getElementById("modal-ctrl-rewrite").classList.add("hidden");
    await triggerSync(pendingSyncConfirmBackend, true);
  });

  document.getElementById("btn-export").addEventListener("click", async () => {
    const res = await apiPost("/api/export", {});
    if (res.status === 200) showToast("已导出 diagram.drawio 与 preview.html 到：" + res.data.out_dir);
  });

  // Modals
  document.getElementById("btn-locked-cancel").addEventListener("click", () => {
    pendingLockedEdit = null;
    document.getElementById("modal-locked").classList.add("hidden");
  });
  document.getElementById("btn-locked-confirm").addEventListener("click", async () => {
    const req = pendingLockedEdit;
    pendingLockedEdit = null;
    document.getElementById("modal-locked").classList.add("hidden");
    if (req) await submitPatch(req.edits, true);
  });

  document.getElementById("btn-backend-cancel").addEventListener("click", () => {
    document.getElementById("modal-backend").classList.add("hidden");
  });
  document.getElementById("btn-backend-confirm").addEventListener("click", async () => {
    document.getElementById("modal-backend").classList.add("hidden");
    await triggerSync(true, false);
  });

  // Source click -> reverse locate element
  document.getElementById("source-scroll").addEventListener("click", (e) => {
    const lineEl = e.target.closest(".code-line");
    if (!lineEl || !STATE || !STATE.elements) return;
    const ln = parseInt(lineEl.getAttribute("data-line"), 10);
    let best = null;
    let bestSpan = Infinity;
    for (const el of Object.values(STATE.elements)) {
      if (ln >= el.start_line && ln <= el.end_line) {
        const len = (el.end_line - el.start_line) + (el.kind === "attribute" ? 0.1 : 0);
        if (len < bestSpan) { bestSpan = len; best = el; }
      }
    }
    if (best) selectElement(best.sysml_id, { from: "source" });
    else highlightSourceLines(ln, ln, false);
  });

  document.getElementById("btn-toggle-source").addEventListener("click", () => {
    const pane = document.getElementById("source-pane");
    const col = pane.classList.toggle("collapsed");
    document.getElementById("btn-toggle-source").textContent = col ? "展开源码" : "折叠源码";
  });

  // Stage A SSE Live Watcher
  const es = new EventSource("/api/events");
  es.addEventListener("model_updated", () => {
    loadState(false);
  });
  es.onerror = () => {
    const badge = document.getElementById("badge-sse");
    badge.textContent = "重连中...";
    badge.className = "pill pill-warn";
  };
  es.onopen = () => {
    const badge = document.getElementById("badge-sse");
    badge.textContent = "实时监听中";
    badge.className = "pill pill-ok";
  };

  loadState(true);
})();
