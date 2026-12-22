#!/usr/bin/env node
"use strict";

/**
 * Offline batch ELK layout runner for V14 SysML diagrams.
 *
 * Reads a JSON request from stdin:
 *   { "graphs": [ { "view": "GeneralView", "graph": { ... } }, ... ] }
 * or a single ELK graph object:
 *   { "id": "...", "children": [...], "edges": [...] }
 *
 * Writes JSON response to stdout:
 *   {
 *     "ok": true,
 *     "elkjs_version": "0.12.2",
 *     "results": [ { "view": "GeneralView", "layout_ms": 42, "graph": { ... } }, ... ]
 *   }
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
  const items = Array.isArray(payload.graphs)
    ? payload.graphs
    : [{ view: payload.view || payload.id || "graph", graph: payload.graph || payload }];

  const elk = new ELK();
  const results = [];
  for (const item of items) {
    const t0 = Date.now();
    // Clone input to avoid any cross-graph mutation side effects
    const inputClone = JSON.parse(JSON.stringify(item.graph));
    const laidOut = await elk.layout(inputClone);
    const elapsedMs = Date.now() - t0;
    results.push({
      view: item.view || (laidOut && laidOut.id) || "graph",
      layout_ms: elapsedMs,
      graph: stripInternalKeys(laidOut),
    });
  }

  const response = {
    ok: true,
    elkjs_version: "0.12.2",
    results,
  };
  process.stdout.write(JSON.stringify(response));
}

main().catch((err) => {
  const message = err && err.stack ? err.stack : String(err);
  process.stderr.write(JSON.stringify({ ok: false, error: message }) + "\n");
  process.exit(1);
});
