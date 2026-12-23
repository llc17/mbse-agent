#!/usr/bin/env node
"use strict";

/**
 * Offline batch ELK layout runner for V14/V15 SysML diagrams.
 *
 * Reads a JSON request from stdin:
 *   { "partial_ok": false, "graphs": [ { "view": "GeneralView", "graph": { ... } }, ... ] }
 * or a single ELK graph object:
 *   { "id": "...", "children": [...], "edges": [...] }
 *
 * Compatibility contract with frozen ``v14_sysml/layout_engine.py``:
 * - By default (``partial_ok`` omitted or false), if ANY graph fails, top-level ``ok`` is
 *   ``false`` and ``error`` holds the first error message so V14 raises ``LayoutEngineError``.
 * - When ``partial_ok: true`` is explicitly passed, per-graph failures are isolated in each
 *   result entry (``{ view, ok: false, error, layout_ms }``) while top-level ``ok`` stays ``true``
 *   with ``all_ok: false``.
 *
 * Zero network access; loads vendored ./vendor/elk.bundled.js directly.
 */

const path = require("path");
const ELK = require(path.join(__dirname, "vendor", "elk.bundled.js"));

function stripInternalKeys(obj) {
  if (Array.isArray(obj)) {
    return obj.map(stripInternalKeys);
  }
  if (obj && typeof obj === "object") {
    const out = {};
    for (const key of Object.keys(obj)) {
      if (key === "$H") continue;
      out[key] = stripInternalKeys(obj[key]);
    }
    return out;
  }
  return obj;
}

async function readStdin() {
  return new Promise((resolve, reject) => {
    const chunks = [];
    process.stdin.setEncoding("utf8");
    process.stdin.on("data", (chunk) => chunks.push(chunk));
    process.stdin.on("end", () => resolve(chunks.join("")));
    process.stdin.on("error", reject);
  });
}

async function main() {
  const raw = await readStdin();
  if (!raw || !raw.trim()) {
    throw new Error("Empty stdin: expected ELK batch JSON payload.");
  }
  const payload = JSON.parse(raw);
  const partialOk = Boolean(payload && payload.partial_ok === true);
  const items = Array.isArray(payload.graphs)
    ? payload.graphs
    : [{ view: payload.view || payload.id || "graph", graph: payload.graph || payload }];

  const elk = new ELK();
  const results = [];
  let firstError = null;

  for (const item of items) {
    const viewName = (item && item.view) || (item && item.graph && item.graph.id) || "graph";
    const t0 = Date.now();
    try {
      if (!item || !item.graph || typeof item.graph !== "object") {
        throw new Error(`Invalid ELK graph payload for view '${viewName}'.`);
      }
      const laidOut = await elk.layout(item.graph);
      const elapsedMs = Date.now() - t0;
      results.push({
        view: viewName,
        ok: true,
        layout_ms: elapsedMs,
        graph: stripInternalKeys(laidOut),
      });
    } catch (err) {
      const elapsedMs = Date.now() - t0;
      const msg = err && err.message ? err.message : String(err);
      if (firstError === null) {
        firstError = `[${viewName}] ${msg}`;
      }
      results.push({
        view: viewName,
        ok: false,
        layout_ms: elapsedMs,
        error: msg,
      });
    }
  }

  const allOk = firstError === null;
  const response = {
    ok: allOk || partialOk,
    all_ok: allOk,
    elkjs_version: "0.12.2",
    results,
  };
  if (!allOk) {
    response.error = firstError;
  }
  process.stdout.write(JSON.stringify(response));
}

main().catch((err) => {
  const message = err && err.stack ? err.stack : String(err);
  process.stderr.write(JSON.stringify({ ok: false, error: message }) + "\n");
  process.exit(1);
});
