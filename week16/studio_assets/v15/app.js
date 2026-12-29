/* V15 Capability-Driven Multi-Domain Offline Studio Frontend (100% offline, zero CDN) */
(function () {
  "use strict";

  const VIEW_LABELS = {
    GeneralView: "架构定义 (BDD)",
    InterconnectionView: "端口互联 (IBD)",
    RequirementView: "需求验证 (Req)",
    GridView: "参数表 (Grid)",
  };

  const state = {
    model: null,
    activeTab: null,
    selectedSysmlId: null,
    treeFilter: "",
    scalarFilter: "",
    gridFilter: "",
    dragNodeMode: false,
    viewTransforms: {},
    pendingLockedPatch: null,
    pendingSimConfirm: null,
    eventSource: null,
    stageCleanup: null,
  };

  const dom = {
    projectTitle: document.getElementById("project-title"),
    domainPill: document.getElementById("domain-pill"),
    elkPill: document.getElementById("elk-pill"),
    ssePill: document.getElementById("sse-pill"),
    viewTabs: document.getElementById("view-tabs"),
    readonlyBanner: document.getElementById("readonly-banner"),
    readonlyReasonText: document.getElementById("readonly-reason-text"),
    btnUndo: document.getElementById("btn-undo"),
    btnRedo: document.getElementById("btn-redo"),
    btnLayoutReset: document.getElementById("btn-layout-reset"),
    btnEidsCheck: document.getElementById("btn-eids-check"),
    btnSimulate: document.getElementById("btn-simulate"),
    btnExport: document.getElementById("btn-export"),
    btnReload: document.getElementById("btn-reload"),
    treeCount: document.getElementById("tree-count"),
    treeSearch: document.getElementById("tree-search"),
    treeContainer: document.getElementById("tree-container"),
    canvasToolbar: document.getElementById("canvas-toolbar"),
    canvasStatus: document.getElementById("canvas-status"),
    btnZoomOut: document.getElementById("btn-zoom-out"),
    btnZoomIn: document.getElementById("btn-zoom-in"),
    btnZoomFit: document.getElementById("btn-zoom-fit"),
    btnDragMode: document.getElementById("btn-drag-mode"),
    zoomLabel: document.getElementById("zoom-label"),
    stageHost: document.getElementById("stage-host"),
    rightTabs: document.getElementById("right-tabs"),
    studioActionsCard: document.getElementById("studio-actions-card"),
    studioActionsCount: document.getElementById("studio-actions-count"),
    studioActionsList: document.getElementById("studio-actions-list"),
    selectedElementCard: document.getElementById("selected-element-card"),
    scalarScopeLabel: document.getElementById("scalar-scope-label"),
    scalarSearch: document.getElementById("scalar-search"),
    scalarList: document.getElementById("scalar-list"),
    judgeCard: document.getElementById("judge-card"),
    judgeOverallPill: document.getElementById("judge-overall-pill"),
    judgeStaleBanner: document.getElementById("judge-stale-banner"),
    judgeContent: document.getElementById("judge-content"),
    artifactsCard: document.getElementById("artifacts-card"),
    artifactsCount: document.getElementById("artifacts-count"),
    artifactsContent: document.getElementById("artifacts-content"),
    eidsCard: document.getElementById("eids-card"),
    eidsStatusPill: document.getElementById("eids-status-pill"),
    eidsContent: document.getElementById("eids-content"),
    elkReportContent: document.getElementById("elk-report-content"),
    sourcePane: document.getElementById("source-pane"),
    sourceDrawerHeader: document.getElementById("source-drawer-header"),
    sourceStatus: document.getElementById("source-status"),
    btnToggleSource: document.getElementById("btn-toggle-source"),
    shaLabel: document.getElementById("sha-label"),
    sourceContainer: document.getElementById("source-container"),
    toastHost: document.getElementById("toast-host"),
    lockModal: document.getElementById("lock-modal"),
    lockedItemsList: document.getElementById("locked-items-list"),
    btnLockCancel: document.getElementById("btn-lock-cancel"),
    btnLockConfirm: document.getElementById("btn-lock-confirm"),
    exportModal: document.getElementById("export-modal"),
    exportResult: document.getElementById("export-result"),
    btnExportClose: document.getElementById("btn-export-close"),
    btnExportRun: document.getElementById("btn-export-run"),
    simConfirmModal: document.getElementById("sim-confirm-modal"),
    simConfirmMessage: document.getElementById("sim-confirm-message"),
    simConfirmMeta: document.getElementById("sim-confirm-meta"),
    btnSimConfirmCancel: document.getElementById("btn-sim-confirm-cancel"),
    btnSimConfirmOk: document.getElementById("btn-sim-confirm-ok"),
    artifactModal: document.getElementById("artifact-modal"),
    artifactModalTitle: document.getElementById("artifact-modal-title"),
    artifactModalImg: document.getElementById("artifact-modal-img"),
    btnArtifactClose: document.getElementById("btn-artifact-close"),
  };

  function escapeHtml(text) {
    return String(text == null ? "" : text)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function showToast(message, kind) {
    const el = document.createElement("div");
    el.className = "toast " + (kind ? "toast-" + kind : "");
    el.textContent = String(message || "");
    dom.toastHost.appendChild(el);
    window.setTimeout(function () {
      if (el.parentNode) {
        el.parentNode.removeChild(el);
      }
    }, 4200);
  }

  function statusPillClass(status) {
    const s = String(status || "").toUpperCase();
    if (s === "PASS" || s === "OK") return "pill pill-ok";
    if (s === "FAIL" || s === "ERROR") return "pill pill-fail";
    if (s === "WARN" || s === "PARTIAL") return "pill pill-warn";
    return "pill pill-muted";
  }

  async function apiRequest(url, options) {
    const opts = Object.assign({ headers: {} }, options || {});
    if (opts.body && typeof opts.body !== "string") {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(opts.body);
    } else if (opts.body && typeof opts.body === "string" && !opts.headers["Content-Type"]) {
      opts.headers["Content-Type"] = "application/json";
    }
    const resp = await fetch(url, opts);
    let data = {};
    try {
      data = await resp.json();
    } catch (_err) {
      data = { status: "error", error: "响应非有效 JSON" };
    }
    return { status: resp.status, ok: resp.ok, data: data };
  }

  async function loadState(reloadFromDisk) {
    const url = reloadFromDisk ? "/api/state?reload=1" : "/api/state";
    const res = await apiRequest(url);
    if (!res.ok) {
      showToast("加载模型状态失败：" + (res.data.error || res.status), "error");
      return;
    }
    applyState(res.data);
  }

  function applyState(model) {
    state.model = model;
    const caps = model.capabilities || {};
    const views = Array.isArray(caps.studio_views) && caps.studio_views.length > 0
      ? caps.studio_views
      : (model.views || []);

    if (!state.activeTab || views.indexOf(state.activeTab) === -1) {
      state.activeTab = views.length > 0 ? views[0] : null;
    }

    renderHeaderAndCapabilities(model, caps, views);
    renderStudioActions();
    renderTree();
    renderActiveStage();
    renderInspector();
    renderQualityPanel();
    renderSourceViewer();
    if (state.selectedSysmlId) {
      highlightSelectedEverywhere(state.selectedSysmlId, false);
    }
  }

  function renderHeaderAndCapabilities(model, caps, views) {
    dom.projectTitle.textContent = (model.package_name || model.project_name || "未命名模型");
    dom.domainPill.textContent = (model.domain || "generic") + " · v" + (model.pack_version || "1");

    const rep = model.layout_report || {};
    const elkOk = Boolean(rep.all_views_passed) && rep.all_svg_in_bounds !== false;
    const firstViewKey = Object.keys(rep.views || {})[0];
    const checkCount = firstViewKey && rep.views[firstViewKey] && rep.views[firstViewKey].checks
      ? Object.keys(rep.views[firstViewKey].checks).length
      : 7;
    dom.elkPill.className = elkOk ? "pill pill-ok" : "pill pill-fail";
    dom.elkPill.textContent = elkOk ? ("ELK " + checkCount + "/" + checkCount + " PASS") : "ELK 告警";

    const isReadonly = Boolean(model.readonly || model.readonly_non_subset);
    if (isReadonly) {
      dom.readonlyBanner.hidden = false;
      dom.readonlyReasonText.textContent = model.readonly_reason
        || (model.non_subset_reasons || []).join("；")
        || "只读模式";
    } else {
      dom.readonlyBanner.hidden = true;
    }

    // Dynamic capability-driven tabs (sequential 1..N)
    dom.viewTabs.innerHTML = "";
    views.forEach(function (vname, idx) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "tab-btn" + (vname === state.activeTab ? " active" : "");
      btn.dataset.tab = vname;
      btn.textContent = (idx + 1) + ". " + (VIEW_LABELS[vname] || vname);
      btn.addEventListener("click", function () {
        state.activeTab = vname;
        renderHeaderAndCapabilities(state.model, state.model.capabilities || {}, views);
        renderActiveStage();
        if (state.selectedSysmlId) {
          highlightSelectedEverywhere(state.selectedSysmlId, false);
        }
      });
      dom.viewTabs.appendChild(btn);
    });

    // Capability-gated toolbar buttons
    const hist = model.history || {};
    dom.btnUndo.hidden = Boolean(model.readonly) || !caps.can_patch_scalars;
    dom.btnRedo.hidden = Boolean(model.readonly) || !caps.can_patch_scalars;
    dom.btnUndo.disabled = !hist.can_undo;
    dom.btnRedo.disabled = !hist.can_redo;

    dom.btnEidsCheck.hidden = !caps.has_eids;
    dom.btnSimulate.hidden = !caps.can_simulate || Boolean(model.readonly);
    dom.btnExport.hidden = caps.can_export === false;

    dom.judgeCard.hidden = !caps.has_judge_overlay;
    dom.eidsCard.hidden = !caps.has_eids;
    dom.shaLabel.textContent = model.source_sha256 ? ("SHA " + model.source_sha256.slice(0, 12)) : "-";
  }

  function flattenTreeMatches(node, q) {
    if (!node) return null;
    const text = [
      node.label || "",
      node.zh_label || "",
      node.sysml_id || "",
      node.kind || "",
    ].join(" ").toLowerCase();
    const selfMatch = !q || text.indexOf(q) !== -1;
    const keptChildren = [];
    (node.children || []).forEach(function (ch) {
      const m = flattenTreeMatches(ch, q);
      if (m) keptChildren.push(m);
    });
    if (selfMatch || keptChildren.length > 0) {
      return Object.assign({}, node, { children: keptChildren });
    }
    return null;
  }

  function countTreeNodes(node) {
    if (!node) return 0;
    let total = 1;
    (node.children || []).forEach(function (ch) {
      total += countTreeNodes(ch);
    });
    return total;
  }

  function renderTree() {
    dom.treeContainer.innerHTML = "";
    const root = state.model && state.model.browser_tree;
    if (!root) {
      dom.treeCount.textContent = "0 项";
      return;
    }
    // Safe substring matching without ever constructing CSS selectors from user input
    const q = String(state.treeFilter || "").trim().toLowerCase();
    const filtered = flattenTreeMatches(root, q);
    if (!filtered) {
      dom.treeCount.textContent = "0 项";
      dom.treeContainer.innerHTML = '<div class="muted" style="padding:10px;">未找到匹配元素。</div>';
      return;
    }
    dom.treeCount.textContent = countTreeNodes(filtered) + " 项";

    const frag = document.createDocumentFragment();
    function appendNode(node, depth) {
      const row = document.createElement("div");
      row.className = "tree-row" + (node.sysml_id === state.selectedSysmlId ? " selected" : "");
      row.style.paddingLeft = (6 + depth * 14) + "px";
      row.dataset.sysmlId = node.sysml_id || "";

      const kindSpan = document.createElement("span");
      kindSpan.className = "tree-kind";
      kindSpan.textContent = node.kind || "item";
      row.appendChild(kindSpan);

      const labelSpan = document.createElement("span");
      labelSpan.className = "tree-label";
      labelSpan.textContent = node.label || node.sysml_id || "";
      row.appendChild(labelSpan);

      if (node.zh_label) {
        const zhSpan = document.createElement("span");
        zhSpan.className = "tree-zh";
        zhSpan.textContent = node.zh_label;
        row.appendChild(zhSpan);
      }

      row.addEventListener("click", function () {
        selectElement(node.sysml_id, { allowTabSwitch: true, from: "tree" });
      });
      frag.appendChild(row);

      (node.children || []).forEach(function (ch) {
        appendNode(ch, depth + 1);
      });
    }
    appendNode(filtered, 0);
    dom.treeContainer.appendChild(frag);
  }

  function getTransform(vname) {
    if (!state.viewTransforms[vname]) {
      state.viewTransforms[vname] = { scale: 1.0, tx: 16, ty: 16 };
    }
    return state.viewTransforms[vname];
  }

  function applyStageTransform(vname) {
    const stage = dom.stageHost.querySelector(".svg-stage");
    if (!stage) return;
    const tf = getTransform(vname);
    stage.style.transform = "translate(" + tf.tx + "px, " + tf.ty + "px) scale(" + tf.scale + ")";
    dom.zoomLabel.textContent = Math.round(tf.scale * 100) + "%";
  }

  function fitSvgToViewport(vname) {
    const vp = dom.stageHost.querySelector(".svg-viewport");
    const svg = dom.stageHost.querySelector("svg");
    if (!vp || !svg) return;
    const vb = svg.viewBox && svg.viewBox.baseVal;
    const svgW = (vb && vb.width) ? vb.width : (svg.getBoundingClientRect().width || 800);
    const svgH = (vb && vb.height) ? vb.height : (svg.getBoundingClientRect().height || 500);
    const pad = 32;
    const scaleX = (vp.clientWidth - pad) / Math.max(1, svgW);
    const scaleY = (vp.clientHeight - pad) / Math.max(1, svgH);
    const scale = Math.max(0.25, Math.min(1.2, Math.min(scaleX, scaleY)));
    const tx = Math.max(12, (vp.clientWidth - svgW * scale) / 2);
    const ty = Math.max(12, (vp.clientHeight - svgH * scale) / 2);
    state.viewTransforms[vname] = { scale: scale, tx: tx, ty: ty };
    applyStageTransform(vname);
  }

  function renderActiveStage() {
    if (typeof state.stageCleanup === "function") {
      state.stageCleanup();
      state.stageCleanup = null;
    }
    dom.stageHost.innerHTML = "";
    const model = state.model;
    const tab = state.activeTab;
    if (!model || !tab) {
      dom.stageHost.innerHTML = '<div class="empty-placeholder">无可显示的视图。</div>';
      return;
    }

    if (tab === "GridView") {
      dom.canvasToolbar.style.display = "none";
      renderGridView(model.grid_view);
      return;
    }

    dom.canvasToolbar.style.display = "flex";
    const svgMarkup = (model.svg_by_view || {})[tab];
    if (!svgMarkup) {
      dom.stageHost.innerHTML = '<div class="empty-placeholder">该视图暂无 SVG 输出。</div>';
      return;
    }

    const vp = document.createElement("div");
    vp.className = "svg-viewport";
    vp.dataset.view = tab;

    const stage = document.createElement("div");
    stage.className = "svg-stage";
    stage.innerHTML = svgMarkup;
    vp.appendChild(stage);
    dom.stageHost.appendChild(vp);

    bindSvgInteractions(vp, stage, tab);
    if (!state.viewTransforms[tab]) {
      window.requestAnimationFrame(function () {
        fitSvgToViewport(tab);
      });
    } else {
      applyStageTransform(tab);
    }
  }

  function bindSvgInteractions(vp, stage, vname) {
    // Wheel zoom
    vp.addEventListener("wheel", function (ev) {
      ev.preventDefault();
      const tf = getTransform(vname);
      const factor = ev.deltaY < 0 ? 1.12 : 0.89;
      const nextScale = Math.max(0.2, Math.min(3.0, tf.scale * factor));
      const rect = vp.getBoundingClientRect();
      const mx = ev.clientX - rect.left;
      const my = ev.clientY - rect.top;
      tf.tx = mx - (mx - tf.tx) * (nextScale / tf.scale);
      tf.ty = my - (my - tf.ty) * (nextScale / tf.scale);
      tf.scale = nextScale;
      applyStageTransform(vname);
    }, { passive: false });

    let panActive = false;
    let panStartX = 0;
    let panStartY = 0;
    let panOrigTx = 0;
    let panOrigTy = 0;

    let dragNodeEl = null;
    let dragNodeId = null;
    let dragStartClientX = 0;
    let dragStartClientY = 0;
    let dragDx = 0;
    let dragDy = 0;

    vp.addEventListener("mousedown", function (ev) {
      if (ev.button !== 0) return;
      if (state.dragNodeMode) {
        const nodeGroup = ev.target.closest(".v14-node[data-node-id]");
        if (nodeGroup) {
          dragNodeEl = nodeGroup;
          dragNodeId = nodeGroup.getAttribute("data-node-id");
          dragStartClientX = ev.clientX;
          dragStartClientY = ev.clientY;
          dragDx = 0;
          dragDy = 0;
          ev.preventDefault();
          return;
        }
      }
      panActive = true;
      vp.classList.add("panning");
      const tf = getTransform(vname);
      panStartX = ev.clientX;
      panStartY = ev.clientY;
      panOrigTx = tf.tx;
      panOrigTy = tf.ty;
    });

    function onMouseMove(ev) {
      if (dragNodeEl) {
        const tf = getTransform(vname);
        dragDx = (ev.clientX - dragStartClientX) / tf.scale;
        dragDy = (ev.clientY - dragStartClientY) / tf.scale;
        dragNodeEl.setAttribute("transform", "translate(" + dragDx.toFixed(1) + "," + dragDy.toFixed(1) + ")");
        return;
      }
      if (!panActive) return;
      const tf = getTransform(vname);
      tf.tx = panOrigTx + (ev.clientX - panStartX);
      tf.ty = panOrigTy + (ev.clientY - panStartY);
      applyStageTransform(vname);
    }

    async function onMouseUp() {
      if (dragNodeEl && dragNodeId) {
        const moved = Math.hypot(dragDx, dragDy) > 3;
        const rectEl = dragNodeEl.querySelector("rect");
        const rawX = rectEl ? parseFloat(rectEl.getAttribute("x") || "0") : 0;
        const rawY = rectEl ? parseFloat(rectEl.getAttribute("y") || "0") : 0;
        const baseX = Number.isFinite(rawX) ? rawX : 0;
        const baseY = Number.isFinite(rawY) ? rawY : 0;
        const nid = dragNodeId;
        const dx = dragDx;
        const dy = dragDy;
        dragNodeEl = null;
        dragNodeId = null;
        if (moved) {
          const payload = { view: vname, nodes: {} };
          payload.nodes[nid] = { x: Math.round(baseX + dx), y: Math.round(baseY + dy) };
          const res = await apiRequest("/api/layout", { method: "POST", body: payload });
          if (res.ok && res.data.state) {
            applyState(res.data.state);
            showToast("已保存节点布局坐标（layout.json）", "ok");
          } else {
            showToast("布局保存失败：" + (res.data.error || res.status), "error");
            renderActiveStage();
          }
        }
        return;
      }
      if (panActive) {
        panActive = false;
        vp.classList.remove("panning");
      }
    }

    window.addEventListener("mousemove", onMouseMove);
    window.addEventListener("mouseup", onMouseUp);
    state.stageCleanup = function () {
      window.removeEventListener("mousemove", onMouseMove);
      window.removeEventListener("mouseup", onMouseUp);
    };

    // Clickable SVG elements -> bidirectional selection
    stage.addEventListener("click", function (ev) {
      const hit = ev.target.closest(".v14-clickable");
      if (!hit) return;
      const sid = hit.getAttribute("data-sysml-id");
      if (sid) {
        selectElement(sid, { allowTabSwitch: false, from: "svg" });
      }
    });
  }

  function renderGridView(grid) {
    dom.stageHost.innerHTML = "";
    const panel = document.createElement("div");
    panel.className = "grid-panel";
    if (!grid) {
      panel.innerHTML = '<div class="empty-placeholder">当前视图集未启用 GridView。</div>';
      dom.stageHost.appendChild(panel);
      return;
    }

    const params = grid.parameters || [];
    const reqs = grid.requirements || [];

    const pSection = document.createElement("div");
    pSection.className = "grid-section";
    pSection.innerHTML =
      '<div class="grid-section-header">' +
      '<h3 class="grid-param-title"></h3>' +
      '<input type="search" id="grid-filter-input" placeholder="过滤参数名 / 分组 / 来源等级…" value="' + escapeHtml(state.gridFilter) + '" style="padding:4px 8px;border:1px solid #cbd5e1;border-radius:4px;width:240px;">' +
      "</div>";

    const pTitleEl = pSection.querySelector(".grid-param-title");
    const filterInput = pSection.querySelector("#grid-filter-input");

    const pTable = document.createElement("table");
    pTable.className = "grid-table";
    pTable.innerHTML =
      "<thead><tr>" +
      "<th>所属</th><th>参数路径</th><th>名称</th><th>数值</th><th>单位</th><th>来源等级</th><th>锁定</th><th>行号</th>" +
      "</tr></thead><tbody></tbody>";
    const pTbody = pTable.querySelector("tbody");

    function renderParamRows() {
      const filterVal = String(state.gridFilter || "").trim().toLowerCase();
      const filteredParams = params.filter(function (p) {
        if (!filterVal) return true;
        const hay = [p.group, p.attr_path, p.zh_label, p.value_text, p.origin_level, p.lock_source]
          .join(" ").toLowerCase();
        return hay.indexOf(filterVal) !== -1;
      });
      if (pTitleEl) {
        pTitleEl.textContent = "标量参数表（共 " + filteredParams.length + " / " + params.length + " 项）";
      }
      pTbody.innerHTML = "";
      const frag = document.createDocumentFragment();
      filteredParams.forEach(function (row) {
        const tr = document.createElement("tr");
        tr.dataset.sysmlId = row.sysml_id || "";
        if (row.sysml_id === state.selectedSysmlId) tr.classList.add("selected");
        tr.innerHTML =
          "<td>" + escapeHtml(row.group || row.owner_name) + "</td>" +
          '<td class="mono">' + escapeHtml(row.attr_path) + "</td>" +
          "<td>" + escapeHtml(row.zh_label || row.attr_name) + "</td>" +
          '<td class="mono">' + escapeHtml(row.value_text) + "</td>" +
          "<td>" + escapeHtml(row.unit || "-") + "</td>" +
          "<td>" + escapeHtml(row.origin_level || "-") + "</td>" +
          "<td>" + (row.locked ? ('<span class="badge badge-lock">🔒 ' + escapeHtml(row.lock_source || "locked") + "</span>") : "-") + "</td>" +
          '<td class="mono">L' + escapeHtml(row.start_line) + "</td>";
        tr.addEventListener("click", function () {
          selectElement(row.sysml_id, { allowTabSwitch: false, from: "grid" });
        });
        frag.appendChild(tr);
      });
      pTbody.appendChild(frag);
    }

    renderParamRows();
    pSection.appendChild(pTable);
    panel.appendChild(pSection);

    if (reqs.length > 0) {
      const rSection = document.createElement("div");
      rSection.className = "grid-section";
      rSection.innerHTML = '<div class="grid-section-header"><h3>需求与验证表（共 ' + reqs.length + " 项）</h3></div>";
      const rTable = document.createElement("table");
      rTable.className = "grid-table";
      rTable.innerHTML =
        "<thead><tr>" +
        "<th>编号</th><th>需求定义</th><th>说明</th><th>约束</th><th>指标键</th><th>实测</th><th>状态</th>" +
        "</tr></thead><tbody></tbody>";
      const rTbody = rTable.querySelector("tbody");
      reqs.forEach(function (r) {
        const tr = document.createElement("tr");
        tr.dataset.sysmlId = r.sysml_id || "";
        if (r.sysml_id === state.selectedSysmlId) tr.classList.add("selected");
        tr.innerHTML =
          '<td class="mono">' + escapeHtml(r.short_name) + "</td>" +
          "<td>" + escapeHtml(r.def_name) + "</td>" +
          "<td>" + escapeHtml(r.doc) + "</td>" +
          '<td class="mono">' + escapeHtml(r.constraint_expr) + "</td>" +
          '<td class="mono">' + escapeHtml(r.judge_metric_key || "-") + "</td>" +
          '<td class="mono">' + escapeHtml(r.measured_value || "-") + "</td>" +
          '<td><span class="' + statusPillClass(r.verify_status) + '">' + escapeHtml(r.verify_status) + "</span></td>";
        tr.addEventListener("click", function () {
          selectElement(r.sysml_id, { allowTabSwitch: false, from: "grid" });
        });
        rTbody.appendChild(tr);
      });
      rSection.appendChild(rTable);
      panel.appendChild(rSection);
    }

    dom.stageHost.appendChild(panel);
    if (filterInput) {
      filterInput.addEventListener("input", function () {
        state.gridFilter = filterInput.value;
        renderParamRows();
      });
    }
  }

  function setActiveRightTab(target) {
    if (!dom.rightTabs) return;
    dom.rightTabs.querySelectorAll(".rtab").forEach(function (b) {
      b.classList.toggle("active", b.dataset.rtab === target);
    });
    document.querySelectorAll(".rpanel").forEach(function (p) {
      p.classList.toggle("active", p.id === "rpanel-" + target);
    });
  }

  function setSourceDrawerExpanded(expanded) {
    if (!dom.sourcePane) return;
    const isCollapsed = !expanded;
    dom.sourcePane.classList.toggle("collapsed", isCollapsed);
    if (dom.btnToggleSource) {
      dom.btnToggleSource.textContent = isCollapsed ? "展开源码" : "折叠源码";
      dom.btnToggleSource.setAttribute("aria-expanded", isCollapsed ? "false" : "true");
    }
  }

  function highlightSourceRange(startLine, endLine, autoExpandAndScroll) {
    const s = Number(startLine || 0);
    const e = Math.max(s, Number(endLine || s));
    const lines = dom.sourceContainer.querySelectorAll(".code-line");
    let firstHl = null;
    lines.forEach(function (lineEl) {
      const ln = Number(lineEl.dataset.line || 0);
      const active = s > 0 && ln >= s && ln <= e;
      lineEl.classList.toggle("hl", active);
      if (active && !firstHl) firstHl = lineEl;
    });
    if (dom.sourceStatus) {
      dom.sourceStatus.textContent = s > 0
        ? ("· 已定位 L" + s + (e > s ? ("–L" + e) : ""))
        : "";
    }
    if (autoExpandAndScroll && firstHl) {
      setSourceDrawerExpanded(true);
      window.requestAnimationFrame(function () {
        firstHl.scrollIntoView({ block: "center", behavior: "smooth" });
      });
    }
  }

  function findBestElementForLine(lineNo) {
    const idx = state.model && state.model.elements_index;
    if (!idx || !Number.isFinite(lineNo) || lineNo < 1) return null;
    let best = null;
    let bestSpan = Infinity;
    Object.values(idx).forEach(function (el) {
      if (!el) return;
      const s = Number(el.start_line || 0);
      const e = Number(el.end_line || s);
      if (s > 0 && e >= s && lineNo >= s && lineNo <= e) {
        const span = (e - s) + (el.kind === "attribute" ? 0.1 : 0);
        if (span < bestSpan) {
          bestSpan = span;
          best = el;
        }
      }
    });
    return best;
  }

  function selectElement(sysmlId, options) {
    const opts = (typeof options === "object" && options !== null)
      ? options
      : { allowTabSwitch: Boolean(options), from: "tree" };
    const allowTabSwitch = Boolean(opts.allowTabSwitch);
    const fromSource = opts.from === "source";

    state.selectedSysmlId = sysmlId;
    const model = state.model;
    if (!model) return;
    const el = (model.elements_index || {})[sysmlId];

    if (allowTabSwitch && el && Array.isArray(el.views) && el.views.length > 0) {
      if (el.views.indexOf(state.activeTab) === -1 && state.activeTab !== "GridView") {
        const targetView = el.views[0];
        const capsViews = (model.capabilities && model.capabilities.studio_views) || model.views || [];
        if (capsViews.indexOf(targetView) !== -1) {
          state.activeTab = targetView;
          renderHeaderAndCapabilities(model, model.capabilities || {}, capsViews);
          renderActiveStage();
        }
      }
    }

    setActiveRightTab("inspector");
    highlightSelectedEverywhere(sysmlId, !fromSource, fromSource);
    renderInspector();
  }

  function highlightSelectedEverywhere(sysmlId, scrollSource, scrollTree) {
    const el = state.model && state.model.elements_index ? state.model.elements_index[sysmlId] : null;
    const canvasIds = [sysmlId];
    if (el && el.parent_sysml_id) {
      canvasIds.push(el.parent_sysml_id);
    }

    // 1. Tree highlight without selector interpolation (fallback to parent unit if attribute clicked)
    const treeRows = dom.treeContainer.querySelectorAll(".tree-row");
    let matchedTreeRow = null;
    let hasExactTreeRow = false;
    treeRows.forEach(function (r) {
      if (r.dataset.sysmlId === sysmlId) hasExactTreeRow = true;
    });
    const treeTargetId = hasExactTreeRow ? sysmlId : (el && el.parent_sysml_id ? el.parent_sysml_id : sysmlId);
    treeRows.forEach(function (r) {
      const match = r.dataset.sysmlId === treeTargetId;
      r.classList.toggle("selected", match);
      if (match && !matchedTreeRow) matchedTreeRow = r;
    });
    if (scrollTree && matchedTreeRow) {
      matchedTreeRow.scrollIntoView({ block: "nearest", behavior: "smooth" });
    }

    // 2. SVG highlight without selector interpolation (also highlights parent unit for attribute/port selections)
    const svgNodes = dom.stageHost.querySelectorAll(".v14-clickable");
    svgNodes.forEach(function (node) {
      const nid = node.getAttribute("data-sysml-id");
      const match = canvasIds.indexOf(nid) !== -1;
      node.classList.toggle("v14-selected", match);
    });

    // 3. Grid row highlight
    const gridRows = dom.stageHost.querySelectorAll(".grid-table tbody tr");
    gridRows.forEach(function (tr) {
      tr.classList.toggle("selected", tr.dataset.sysmlId === sysmlId);
    });

    // 4. Bottom source drawer line highlight (auto-expands & scrolls when triggered from tree/canvas/grid)
    const startLine = el ? Number(el.start_line || 0) : 0;
    const endLine = el ? Number(el.end_line || startLine) : 0;
    highlightSourceRange(startLine, endLine, Boolean(scrollSource));
  }

  function renderStudioActions() {
    const model = state.model;
    const actions = (model && !model.readonly && Array.isArray(model.studio_actions))
      ? model.studio_actions.filter(function (a) { return a && !a.hidden; })
      : [];
    if (!dom.studioActionsCard || !dom.studioActionsList) return;
    if (actions.length === 0) {
      dom.studioActionsCard.hidden = true;
      dom.studioActionsList.innerHTML = "";
      return;
    }
    dom.studioActionsCard.hidden = false;
    if (dom.studioActionsCount) {
      dom.studioActionsCount.textContent = actions.length + " 项";
    }
    dom.studioActionsList.innerHTML = "";
    actions.forEach(function (act) {
      const box = document.createElement("div");
      box.className = "action-item";

      const head = document.createElement("div");
      head.className = "action-head";
      const title = document.createElement("strong");
      title.textContent = act.label || act.id;
      head.appendChild(title);
      box.appendChild(head);

      if (act.description) {
        const desc = document.createElement("div");
        desc.className = "muted";
        desc.textContent = act.description;
        box.appendChild(desc);
      }

      const inputs = {};
      const paramsList = Array.isArray(act.params) ? act.params : [];
      paramsList.forEach(function (p) {
        const row = document.createElement("div");
        row.className = "action-param-row";
        const lbl = document.createElement("label");
        lbl.className = "action-param-label";
        lbl.textContent = p.label || p.name;
        row.appendChild(lbl);

        let ctrl;
        if (p.type === "select" && Array.isArray(p.options)) {
          ctrl = document.createElement("select");
          ctrl.className = "action-input";
          p.options.forEach(function (opt) {
            const o = document.createElement("option");
            o.value = String(opt.value == null ? "" : opt.value);
            o.textContent = String(opt.label || opt.value || "");
            if (p.current_value != null && String(p.current_value) === o.value) {
              o.selected = true;
            }
            ctrl.appendChild(o);
          });
        } else {
          ctrl = document.createElement("input");
          ctrl.type = p.type === "number" ? "number" : "text";
          ctrl.className = "action-input";
          if (p.current_value != null) ctrl.value = String(p.current_value);
          else if (p.default != null) ctrl.value = String(p.default);
        }
        if (act.disabled) ctrl.disabled = true;
        inputs[p.name] = { el: ctrl, spec: p };
        row.appendChild(ctrl);
        box.appendChild(row);
      });

      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn btn-sm btn-accent";
      btn.textContent = act.button_label || "执行";
      btn.disabled = Boolean(act.disabled);
      if (act.disabled && act.disabled_reason) {
        btn.title = act.disabled_reason;
      }
      btn.addEventListener("click", async function () {
        const payloadParams = {};
        Object.keys(inputs).forEach(function (k) {
          const entry = inputs[k];
          const rawVal = entry.el.value;
          payloadParams[k] = entry.spec.type === "number" ? Number(rawVal) : rawVal;
        });
        btn.disabled = true;
        try {
          await submitStudioAction(act.id, payloadParams);
        } finally {
          btn.disabled = Boolean(act.disabled);
        }
      });
      box.appendChild(btn);
      dom.studioActionsList.appendChild(box);
    });
  }

  async function submitStudioAction(actionId, params) {
    if (!state.model) return null;
    const res = await apiRequest("/api/action", {
      method: "POST",
      body: {
        action_id: actionId,
        params: params || {},
        expected_sha256: state.model.source_sha256,
      },
    });
    if (res.status === 409) {
      showToast("操作冲突 (409)：" + (res.data.error || "请刷新后重试。"), "warn");
      await loadState(true);
      return res;
    }
    if (!res.ok) {
      showToast("操作失败：" + (res.data.error || res.status), "error");
      return res;
    }
    if (res.data.state) {
      applyState(res.data.state);
    } else {
      await loadState(false);
    }
    const msg = (res.data.result && res.data.result.message) || ("已完成操作：" + actionId);
    showToast(msg, res.data.status === "ok" || res.data.status === "CONFIRMED" || res.data.status === "PASS" ? "ok" : "warn");
    return res;
  }

  function renderInspector() {
    const model = state.model;
    if (!model) return;
    const el = state.selectedSysmlId && model.elements_index ? model.elements_index[state.selectedSysmlId] : null;

    if (!el) {
      dom.selectedElementCard.innerHTML =
        '<div class="card-title">选中元素</div>' +
        '<div class="muted">点击左侧模型树或画布元素查看详情与精准源码定位。</div>';
    } else {
      const badgesHtml = (el.badges || []).map(function (b) {
        return '<span class="badge">' + escapeHtml(b.text || b) + "</span>";
      }).join(" ");
      dom.selectedElementCard.innerHTML =
        '<div class="card-title">' + escapeHtml(el.stereotype || el.kind || "元素") + " " + escapeHtml(el.en_name || el.sysml_id) + "</div>" +
        '<div class="detail-kv">' +
        '<span class="detail-k">SysML ID</span><span class="mono">' + escapeHtml(el.sysml_id) + "</span>" +
        '<span class="detail-k">中文说明</span><span>' + escapeHtml(el.zh_name || el.doc || "-") + "</span>" +
        '<span class="detail-k">源码行号</span><span><button type="button" class="btn-inline-link mono" id="btn-jump-source-line" title="展开并定位到底部源码对应行">L' + escapeHtml(el.start_line) + " - L" + escapeHtml(el.end_line) + " ↗</button></span>" +
        (el.constraint_expr ? ('<span class="detail-k">约束</span><span class="mono">' + escapeHtml(el.constraint_expr) + "</span>") : "") +
        (el.verify_status ? ('<span class="detail-k">验证状态</span><span><span class="' + statusPillClass(el.verify_status) + '">' + escapeHtml(el.verify_status) + "</span> " + escapeHtml(el.measured_value || "") + "</span>") : "") +
        (badgesHtml ? ('<span class="detail-k">标签</span><span>' + badgesHtml + "</span>") : "") +
        "</div>";
      const jumpBtn = dom.selectedElementCard.querySelector("#btn-jump-source-line");
      if (jumpBtn) {
        jumpBtn.addEventListener("click", function () {
          highlightSourceRange(el.start_line, el.end_line, true);
        });
      }
    }

    renderScalarEditor(el);
  }

  function renderScalarEditor(selectedEl) {
    const model = state.model;
    const caps = (model && model.capabilities) || {};
    const canPatch = Boolean(caps.can_patch_scalars && !model.readonly);
    const allScalars = (model && model.editable_scalars) || [];
    const filterQ = String(state.scalarFilter || "").trim().toLowerCase();

    let scopeScalars = allScalars;
    let scopeLabel = "全部 (" + allScalars.length + ")";
    if (selectedEl) {
      if (selectedEl.kind === "part_usage" && selectedEl.en_name) {
        scopeScalars = allScalars.filter(function (s) { return s.owner_id === selectedEl.en_name; });
        scopeLabel = selectedEl.en_name + " (" + scopeScalars.length + ")";
      } else if (selectedEl.kind === "attribute" && selectedEl.en_name) {
        scopeScalars = allScalars.filter(function (s) { return s.path === selectedEl.en_name; });
        scopeLabel = selectedEl.en_name;
      } else if (selectedEl.kind === "package" && selectedEl.en_name && selectedEl.sysml_id && selectedEl.sysml_id.indexOf("pkg:") === 0) {
        const pkgScalars = allScalars.filter(function (s) {
          return s.owner_id === selectedEl.en_name || s.group === selectedEl.en_name;
        });
        if (pkgScalars.length > 0) {
          scopeScalars = pkgScalars;
          scopeLabel = selectedEl.en_name + " (" + scopeScalars.length + ")";
        }
      }
    }

    if (filterQ) {
      scopeScalars = scopeScalars.filter(function (s) {
        return (s.path + " " + s.zh_label + " " + s.group).toLowerCase().indexOf(filterQ) !== -1;
      });
    }

    dom.scalarScopeLabel.textContent = scopeLabel;
    dom.scalarList.innerHTML = "";
    if (scopeScalars.length === 0) {
      dom.scalarList.innerHTML = '<div class="muted">当前范围无匹配的标量参数。</div>';
      return;
    }

    scopeScalars.forEach(function (item) {
      const row = document.createElement("div");
      row.className = "scalar-row";

      const head = document.createElement("div");
      head.className = "scalar-row-head";
      const pathEl = document.createElement("span");
      pathEl.className = "scalar-path";
      pathEl.textContent = item.path + (item.unit ? " [" + item.unit + "]" : "");
      head.appendChild(pathEl);

      const badges = document.createElement("span");
      badges.className = "scalar-badges";
      if (item.locked) {
        const b = document.createElement("span");
        b.className = "badge badge-lock";
        b.textContent = "🔒 " + (item.lock_source || "locked");
        badges.appendChild(b);
      }
      if (item.origin_level) {
        const b = document.createElement("span");
        b.className = "badge badge-origin";
        b.textContent = item.origin_level;
        badges.appendChild(b);
      }
      if (item.is_default) {
        const b = document.createElement("span");
        b.className = "badge badge-default";
        b.textContent = "库默认";
        badges.appendChild(b);
      }
      head.appendChild(badges);
      row.appendChild(head);

      const controls = document.createElement("div");
      controls.className = "scalar-edit-controls";
      const input = document.createElement("input");
      input.type = "text";
      input.className = "scalar-input";
      input.value = item.raw_expr || String(item.value == null ? "" : item.value);
      const editable = canPatch && Boolean(item.editable);
      input.disabled = !editable;
      if (!editable && item.readonly_reason) {
        input.title = item.readonly_reason;
      }
      controls.appendChild(input);

      if (editable) {
        const saveBtn = document.createElement("button");
        saveBtn.type = "button";
        saveBtn.className = "btn btn-sm";
        saveBtn.textContent = "修改";
        saveBtn.addEventListener("click", function () {
          submitScalarPatch(item.path, input.value, false);
        });
        input.addEventListener("keydown", function (ev) {
          if (ev.key === "Enter") {
            submitScalarPatch(item.path, input.value, false);
          }
        });
        controls.appendChild(saveBtn);
      }

      row.appendChild(controls);
      dom.scalarList.appendChild(row);
    });
  }

  async function submitScalarPatch(path, newValue, unlockConfirmed) {
    if (!state.model) return;
    const body = {
      edits: [{ path: path, new_value: newValue }],
      expected_sha256: state.model.source_sha256,
      unlock_confirmed: Boolean(unlockConfirmed),
    };
    const res = await apiRequest("/api/patch", { method: "POST", body: body });

    if (res.status === 409) {
      showToast("乐观锁冲突 (409)：模型已被外部修改，正在刷新最新状态。", "warn");
      await loadState(true);
      return;
    }
    if (!res.ok) {
      showToast("改数失败：" + (res.data.error || res.status), "error");
      return;
    }

    if (res.data.status === "locked_confirmation_required") {
      state.pendingLockedPatch = { path: path, newValue: newValue };
      openLockModal(res.data.locked_items || []);
      return;
    }

    if (res.data.state) {
      applyState(res.data.state);
    } else {
      await loadState(false);
    }
    const provChanges = res.data.provenance_changes || [];
    if (provChanges.length > 0) {
      showToast("已修改 " + path + "，并自动降级来源等级为 user/patched。", "ok");
    } else {
      showToast("已成功修改 " + path + "。", "ok");
    }
  }

  function openLockModal(lockedItems) {
    dom.lockedItemsList.innerHTML = "";
    lockedItems.forEach(function (item) {
      const box = document.createElement("div");
      box.className = "locked-item-box";
      box.innerHTML =
        '<div class="mono"><strong>' + escapeHtml(item.path) + "</strong> (source=" + escapeHtml(item.lock_source || "locked") + ")</div>" +
        "<div>当前值：<code class=\"mono\">" + escapeHtml(item.current_value) + "</code> → 目标值：<code class=\"mono\">" + escapeHtml(item.requested_value) + "</code></div>";
      dom.lockedItemsList.appendChild(box);
    });
    dom.lockModal.hidden = false;
  }

  function closeLockModal() {
    dom.lockModal.hidden = true;
    state.pendingLockedPatch = null;
  }

  function renderQualityPanel() {
    const model = state.model;
    if (!model) return;

    // 1. Judge Overlay
    const judge = model.judge_overlay || {};
    dom.judgeOverallPill.className = statusPillClass(judge.overall_status || "NOT_RUN");
    dom.judgeOverallPill.textContent = judge.overall_status || "NOT_RUN";
    if (dom.judgeStaleBanner) {
      dom.judgeStaleBanner.hidden = !Boolean(model.judge_stale || judge.stale);
    }

    const jCounts = judge.counts || {};
    const reqEntries = Object.values(judge.requirements || {});
    let judgeHtml =
      '<div class="muted">PASS: ' + (jCounts.PASS || 0) +
      " · FAIL: " + (jCounts.FAIL || 0) +
      " · NOT_RUN: " + (jCounts.NOT_RUN || 0) +
      " · UNVERIFIED: " + (jCounts.UNVERIFIED || 0) + "</div>";
    if (reqEntries.length === 0) {
      judgeHtml += '<div class="muted">模型未声明需求约束。</div>';
    } else {
      reqEntries.forEach(function (r) {
        const sev = r.status === "PASS" ? "PASS" : (r.status === "FAIL" ? "ERROR" : "WARN");
        const marginTxt = (typeof r.margin === "number") ? (" · 裕度 " + r.margin.toFixed(3)) : "";
        judgeHtml +=
          '<div class="finding-row sev-' + sev + '">' +
          '<div><strong>' + escapeHtml(r.req_id) + "</strong> · " + escapeHtml(r.status) + "</div>" +
          '<div class="mono">' + escapeHtml(r.constraint_expr || "-") +
          (r.measured_display ? (" (实测=" + escapeHtml(r.measured_display) + marginTxt + ")") : "") +
          "</div></div>";
      });
    }
    dom.judgeContent.innerHTML = judgeHtml;

    // 1b. Generic Whitelisted Offline Artifacts (img src -> /api/artifact/<id>?sha=...)
    const arts = (Array.isArray(model.studio_artifacts) ? model.studio_artifacts : [])
      .filter(function (a) { return a && a.id && a.available !== false; });
    if (dom.artifactsCard && dom.artifactsContent) {
      if (arts.length === 0) {
        dom.artifactsCard.hidden = true;
        dom.artifactsContent.innerHTML = "";
      } else {
        dom.artifactsCard.hidden = false;
        if (dom.artifactsCount) dom.artifactsCount.textContent = arts.length + " 项";
        dom.artifactsContent.innerHTML = "";
        arts.forEach(function (art) {
          const card = document.createElement("div");
          card.className = "artifact-card";
          const lbl = document.createElement("div");
          lbl.className = "artifact-label";
          lbl.textContent = art.label || art.id;
          card.appendChild(lbl);
          const shaQ = art.sha256 ? ("?sha=" + encodeURIComponent(String(art.sha256).slice(0, 12))) : "";
          const artUrl = "/api/artifact/" + encodeURIComponent(art.id) + shaQ;
          const img = document.createElement("img");
          img.src = artUrl;
          img.alt = art.label || art.id;
          img.className = "artifact-preview-img";
          img.title = "点击放大查看";
          img.addEventListener("click", function () {
            if (dom.artifactModal && dom.artifactModalImg) {
              dom.artifactModalTitle.textContent = art.label || art.id;
              dom.artifactModalImg.src = artUrl;
              dom.artifactModal.hidden = false;
            }
          });
          card.appendChild(img);
          dom.artifactsContent.appendChild(card);
        });
      }
    }

    // 2. eIDS summary
    const eids = model.eids_summary || {};
    dom.eidsStatusPill.className = statusPillClass(eids.status || "SKIPPED");
    dom.eidsStatusPill.textContent = eids.status || "SKIPPED";
    const ec = eids.counts || {};
    let eidsHtml =
      '<div class="muted">ERROR: ' + (eids.error_count || 0) +
      " · WARN: " + (eids.warn_count || 0) +
      " · 单机 " + (ec.units || 0) +
      " · 参数值 " + (ec.values || 0) +
      " · 端口 " + (ec.ports || 0) + "</div>";
    const findings = eids.findings || [];
    if (findings.length === 0) {
      eidsHtml += '<div class="finding-row sev-PASS">全部 eIDS 来源等级、哈希与端口引用检查通过。</div>';
    } else {
      findings.slice(0, 20).forEach(function (f) {
        const sev = String(f.severity || "WARN").toUpperCase();
        eidsHtml +=
          '<div class="finding-row sev-' + escapeHtml(sev) + '">' +
          '<div><strong>[' + escapeHtml(sev) + "] " + escapeHtml(f.rule_id) + "</strong> " + escapeHtml(f.target) + "</div>" +
          "<div>" + escapeHtml(f.message) + "</div></div>";
      });
    }
    dom.eidsContent.innerHTML = eidsHtml;

    // 3. ELK Layout Report
    const rep = model.layout_report || {};
    const viewsRep = rep.views || {};
    let elkHtml = "";
    Object.keys(viewsRep).forEach(function (vn) {
      const vr = viewsRep[vn];
      const checks = vr.checks || {};
      const passedCnt = Object.values(checks).filter(function (c) { return c.passed; }).length;
      const totalCnt = Object.keys(checks).length;
      const advs = vr.advisories || {};
      const advViol = Object.values(advs).reduce(function (acc, a) { return acc + (a.violation_count || 0); }, 0);
      elkHtml +=
        '<div class="finding-row sev-' + (vr.all_passed ? "PASS" : "ERROR") + '">' +
        "<div><strong>" + escapeHtml(vn) + "</strong> · 硬检 " + passedCnt + "/" + totalCnt +
        " · 可读性提示 " + advViol + " 条</div>" +
        '<div class="muted">节点 ' + vr.node_count + " · 端口 " + vr.port_count + " · 边 " + vr.edge_count + "</div>" +
        "</div>";
    });
    dom.elkReportContent.innerHTML = elkHtml || '<div class="muted">暂无布局报告。</div>';
  }

  function renderSourceViewer() {
    const src = (state.model && state.model.source_text) || "";
    const lines = src.split(/\r?\n/);
    const frag = document.createDocumentFragment();
    lines.forEach(function (line, idx) {
      const div = document.createElement("div");
      div.className = "code-line";
      div.dataset.line = String(idx + 1);
      const ln = document.createElement("span");
      ln.className = "code-ln";
      ln.textContent = String(idx + 1);
      const txt = document.createElement("span");
      txt.textContent = line || " ";
      div.appendChild(ln);
      div.appendChild(txt);
      frag.appendChild(div);
    });
    dom.sourceContainer.innerHTML = "";
    dom.sourceContainer.appendChild(frag);
  }

  function connectSse() {
    if (typeof EventSource === "undefined") {
      dom.ssePill.textContent = "轮询";
      return;
    }
    if (state.eventSource) {
      state.eventSource.close();
    }
    const es = new EventSource("/api/events");
    state.eventSource = es;

    es.addEventListener("connected", function () {
      dom.ssePill.className = "pill pill-ok";
      dom.ssePill.textContent = "实时同步";
    });
    es.addEventListener("state_changed", function () {
      loadState(false);
    });
    es.addEventListener("layout_changed", function () {
      loadState(false);
    });
    es.addEventListener("layout_reset", function () {
      loadState(false);
    });
    es.addEventListener("simulation_started", function () {
      showToast("仿真已开始运行…", "");
    });
    es.addEventListener("simulation_finished", function () {
      loadState(false);
    });
    es.onerror = function () {
      dom.ssePill.className = "pill pill-warn";
      dom.ssePill.textContent = "重连中";
    };
  }

  function bindGlobalControls() {
    dom.treeSearch.addEventListener("input", function () {
      state.treeFilter = dom.treeSearch.value;
      renderTree();
    });

    dom.scalarSearch.addEventListener("input", function () {
      state.scalarFilter = dom.scalarSearch.value;
      const el = state.selectedSysmlId && state.model && state.model.elements_index
        ? state.model.elements_index[state.selectedSysmlId]
        : null;
      renderScalarEditor(el);
    });

    dom.rightTabs.addEventListener("click", function (ev) {
      const btn = ev.target.closest(".rtab");
      if (!btn) return;
      setActiveRightTab(btn.dataset.rtab);
    });

    // Bottom collapsible source drawer toggle & reverse click-to-select linkage
    if (dom.btnToggleSource && dom.sourcePane) {
      dom.btnToggleSource.addEventListener("click", function (ev) {
        ev.stopPropagation();
        setSourceDrawerExpanded(dom.sourcePane.classList.contains("collapsed"));
      });
    }
    if (dom.sourceDrawerHeader && dom.sourcePane) {
      dom.sourceDrawerHeader.addEventListener("click", function () {
        setSourceDrawerExpanded(dom.sourcePane.classList.contains("collapsed"));
      });
    }
    if (dom.sourceContainer) {
      dom.sourceContainer.addEventListener("click", function (ev) {
        const lineEl = ev.target.closest(".code-line");
        if (!lineEl || !state.model) return;
        const ln = parseInt(lineEl.dataset.line || "0", 10);
        if (!Number.isFinite(ln) || ln < 1) return;
        const best = findBestElementForLine(ln);
        if (best && best.sysml_id) {
          selectElement(best.sysml_id, { allowTabSwitch: true, from: "source" });
        } else {
          highlightSourceRange(ln, ln, false);
        }
      });
    }

    dom.btnZoomIn.addEventListener("click", function () {
      if (!state.activeTab || state.activeTab === "GridView") return;
      const tf = getTransform(state.activeTab);
      tf.scale = Math.min(3.0, tf.scale * 1.18);
      applyStageTransform(state.activeTab);
    });
    dom.btnZoomOut.addEventListener("click", function () {
      if (!state.activeTab || state.activeTab === "GridView") return;
      const tf = getTransform(state.activeTab);
      tf.scale = Math.max(0.2, tf.scale * 0.85);
      applyStageTransform(state.activeTab);
    });
    dom.btnZoomFit.addEventListener("click", function () {
      if (!state.activeTab || state.activeTab === "GridView") return;
      fitSvgToViewport(state.activeTab);
    });
    dom.btnDragMode.addEventListener("click", function () {
      state.dragNodeMode = !state.dragNodeMode;
      dom.btnDragMode.textContent = state.dragNodeMode ? "节点拖拽：开" : "节点拖拽：关";
      dom.canvasStatus.textContent = state.dragNodeMode
        ? "已开启节点拖拽：拖动任意方框松手即写入 layout.json"
        : "滚轮缩放 · 拖动画布平移 · 点击元素双向定位";
    });

    dom.btnUndo.addEventListener("click", async function () {
      const res = await apiRequest("/api/undo", {
        method: "POST",
        body: { expected_sha256: state.model ? state.model.source_sha256 : null },
      });
      if (res.ok && res.data.state) {
        applyState(res.data.state);
        showToast("已撤销上一步修改。", "ok");
      } else {
        showToast("撤销失败：" + (res.data.error || res.status), "error");
      }
    });

    dom.btnRedo.addEventListener("click", async function () {
      const res = await apiRequest("/api/redo", {
        method: "POST",
        body: { expected_sha256: state.model ? state.model.source_sha256 : null },
      });
      if (res.ok && res.data.state) {
        applyState(res.data.state);
        showToast("已重做修改。", "ok");
      } else {
        showToast("重做失败：" + (res.data.error || res.status), "error");
      }
    });

    dom.btnLayoutReset.addEventListener("click", async function () {
      const res = await apiRequest("/api/layout/reset", { method: "POST", body: {} });
      if (res.ok && res.data.state) {
        state.viewTransforms = {};
        applyState(res.data.state);
        showToast("已重置全部手工布局覆盖。", "ok");
      } else {
        showToast("重置布局失败：" + (res.data.error || res.status), "error");
      }
    });

    dom.btnEidsCheck.addEventListener("click", async function () {
      const res = await apiRequest("/api/eids/check", { method: "POST", body: { write_json: false } });
      if (res.ok) {
        if (state.model) {
          state.model.eids_summary = res.data;
          renderQualityPanel();
        }
        showToast("eIDS 体检完成：" + res.data.status + "（ERROR " + (res.data.error_count || 0) + " / WARN " + (res.data.warn_count || 0) + "）", res.data.error_count > 0 ? "warn" : "ok");
      } else {
        showToast("eIDS 体检失败：" + (res.data.error || res.status), "error");
      }
    });

    async function triggerSimulation() {
      dom.btnSimulate.disabled = true;
      showToast("正在触发领域仿真…", "");
      try {
        const res = await apiRequest("/api/simulate", { method: "POST", body: {} });
        if (res.ok && res.data.status === "CONFIRMATION_REQUIRED") {
          openSimConfirmModal(res.data.confirmation || res.data.simulation || {});
          return;
        }
        if (res.ok && res.data.state) {
          applyState(res.data.state);
          showToast("仿真完成，状态：" + (res.data.status || "ok"), res.data.status === "PASS" ? "ok" : "warn");
        } else {
          showToast("仿真未执行：" + (res.data.message || res.data.error || res.status), "warn");
        }
      } finally {
        dom.btnSimulate.disabled = false;
      }
    }

    function openSimConfirmModal(conf) {
      state.pendingSimConfirm = conf || {};
      if (dom.simConfirmMessage) {
        dom.simConfirmMessage.textContent =
          conf.message || "当前 model.sysml 尚未人工确认。点击确认将锁存当前正本 SHA-256 并运行仿真。";
      }
      if (dom.simConfirmMeta) {
        const sha = conf.sysml_sha256 || (state.model ? state.model.source_sha256 : "");
        dom.simConfirmMeta.innerHTML =
          '<span class="detail-k">正本摘要</span><span class="mono">' + escapeHtml(sha ? sha.slice(0, 16) : "-") + "</span>" +
          (conf.reason ? ('<span class="detail-k">原因</span><span>' + escapeHtml(conf.reason) + "</span>") : "");
      }
      if (dom.simConfirmModal) dom.simConfirmModal.hidden = false;
    }

    dom.btnSimulate.addEventListener("click", function () {
      triggerSimulation();
    });

    if (dom.btnSimConfirmCancel) {
      dom.btnSimConfirmCancel.addEventListener("click", function () {
        if (dom.simConfirmModal) dom.simConfirmModal.hidden = true;
        state.pendingSimConfirm = null;
      });
    }
    if (dom.btnSimConfirmOk) {
      dom.btnSimConfirmOk.addEventListener("click", async function () {
        const conf = state.pendingSimConfirm || {};
        if (dom.simConfirmModal) dom.simConfirmModal.hidden = true;
        state.pendingSimConfirm = null;
        const actionId = conf.confirm_action_id || "confirm_design";
        const res = await submitStudioAction(actionId, { actor: "studio_user" });
        if (res && res.ok) {
          await triggerSimulation();
        }
      });
    }
    if (dom.btnArtifactClose) {
      dom.btnArtifactClose.addEventListener("click", function () {
        if (dom.artifactModal) dom.artifactModal.hidden = true;
      });
    }

    dom.btnReload.addEventListener("click", function () {
      loadState(true).then(function () {
        showToast("已从磁盘重新加载最新模型。", "ok");
      });
    });

    // @Locked modal controls
    dom.btnLockCancel.addEventListener("click", closeLockModal);
    dom.btnLockConfirm.addEventListener("click", async function () {
      const pending = state.pendingLockedPatch;
      closeLockModal();
      if (pending) {
        await submitScalarPatch(pending.path, pending.newValue, true);
      }
    });

    // Offline Export modal controls
    dom.btnExport.addEventListener("click", function () {
      dom.exportResult.hidden = true;
      dom.exportResult.textContent = "";
      dom.exportModal.hidden = false;
    });
    dom.btnExportClose.addEventListener("click", function () {
      dom.exportModal.hidden = true;
    });
    dom.btnExportRun.addEventListener("click", async function () {
      const checked = Array.from(document.querySelectorAll('input[name="export-fmt"]:checked'))
        .map(function (el) { return el.value; });
      if (checked.length === 0) {
        showToast("请至少勾选一种导出格式。", "warn");
        return;
      }
      dom.btnExportRun.disabled = true;
      try {
        const res = await apiRequest("/api/export", { method: "POST", body: { formats: checked } });
        if (res.ok) {
          dom.exportResult.hidden = false;
          dom.exportResult.textContent =
            "导出成功 (" + (res.data.formats || []).join(", ") + ")\n" +
            "目录：" + (res.data.out_dir || "") +
            (res.data.cached_in_studio_cache ? "\n（只读项目已自动重定向至 studio-cache）" : "");
          showToast("离线导出完成。", "ok");
        } else {
          showToast("导出失败：" + (res.data.error || res.data.message || res.status), "error");
        }
      } finally {
        dom.btnExportRun.disabled = false;
      }
    });
  }

  bindGlobalControls();
  loadState(false).then(connectSse);
})();
