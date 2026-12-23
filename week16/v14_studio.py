"""V14 M2 Resident Local Workbench Server (100% offline HTTP + SSE).

Features:
- Pre-warms ``sysmlpy`` two-stage SLL->LL parser once at startup (eliminates 2-7s cold start).
- Zero CDN links: serves offline assets directly from ``studio_assets/`` (reusing the
  exact same ``studio_assets/vendor/elk.bundled.js`` and ``layout_config.json``).
- Stage A (Live code -> diagram refresh): watches ``model.sysml`` (+ ``judge.json``) for
  external changes, re-parses, validates, lays out via offline ELK, and pushes SSE updates.
- Stage B (Controlled numeric / Chinese name / doc editing): right inspector edits scalar
  values & ``doc`` via ``v14_sysml.patcher``; editing ``@Locked`` attributes requires
  explicit secondary confirmation; drag-to-save node positions persist into ``layout.json``
  without touching ``model.sysml`` (with one-click reset "一键重排").
- Concurrency & safety: single-writer lock (thread lock + ``.studio.lock`` file lock),
  optimistic SHA-256 ``version_token`` conflict rejection (HTTP 409), Undo/Redo stack,
  and one-click Restore to last synced or confirmed version.
- Read-only protection for historical V13 (``week14``) projects: writes ZERO bytes into
  ``week14``; stores any layout override cache strictly under ``week15/results/studio-cache/``.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import sys
from tempfile import NamedTemporaryFile
import threading
import time
from typing import Any
from urllib.parse import urlparse
import webbrowser

WEEK15_DIR = Path(__file__).resolve().parent
if str(WEEK15_DIR) not in sys.path:
    sys.path.insert(0, str(WEEK15_DIR))

from v14_core.v14_control_rewrite import inspect_control_rewrite_budget  # noqa: E402
from v14_core.v14_workflow import confirm_v14_project  # noqa: E402
from v14_sysml.builder import build_from_design  # noqa: E402
from v14_sysml.drawio_export import export_drawio  # noqa: E402
from v14_sysml.extractor import extract_ir  # noqa: E402
from v14_sysml.html_preview import render_html_preview  # noqa: E402
from v14_sysml.ir import SpecAudit, VehicleModelIR  # noqa: E402
from v14_sysml.judge_overlay import evaluate_judge_overlay  # noqa: E402
from v14_sysml.layout_engine import build_layout_report, layout_views, load_layout_overrides  # noqa: E402
from v14_sysml.parser import SysMLSyntaxError, parse_sysml, warmup_parser  # noqa: E402
from v14_sysml.patcher import apply_patch_batch, compute_deviations_from_v1  # noqa: E402
from v14_sysml.struct_patcher import (  # noqa: E402
    ALLOWED_STRUCT_CONN_TYPES,
    ALLOWED_STRUCT_PART_TYPES,
    add_chassis_port,
    add_connection,
    add_part,
    add_requirement,
    delete_chassis_port,
    delete_connection,
    delete_part,
    delete_requirement,
    preview_delete_part,
)
from v14_sysml.svg_render import render_view_svg  # noqa: E402
from v14_sysml.sync_engine import detect_structural_changes, sync_project  # noqa: E402
from v14_sysml.validator import validate_ir  # noqa: E402
from v14_sysml.views import build_four_views, load_typography  # noqa: E402

STUDIO_ASSETS_DIR = WEEK15_DIR / "studio_assets"
STUDIO_CACHE_ROOT = WEEK15_DIR / "results" / "studio-cache"
STUDIO_EXPORT_ROOT = WEEK15_DIR / "results" / "studio-exports"


def _sha256_text(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", encoding="utf-8", newline="", dir=path.parent, delete=False, suffix=".tmp") as tmp:
        tmp.write(text)
        tmp_path = Path(tmp.name)
    try:
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


READONLY_LEGACY_WEEKS = frozenset({"week14", "week15"})


def _is_inside_week14(path: Path) -> bool:
    parts = [p.lower() for p in path.resolve().parts]
    return "week14" in parts


def _is_inside_readonly_legacy_week(path: Path) -> bool:
    raw_parts = [p.lower() for p in path.parts]
    if any(part in READONLY_LEGACY_WEEKS for part in raw_parts):
        return True
    parts = [p.lower() for p in path.resolve().parts]
    return any(part in READONLY_LEGACY_WEEKS for part in parts)


class SingleWriterLockError(RuntimeError):
    """Raised when another writer currently holds the project's single-writer lock."""


class ProjectWriteLock:
    """Single-writer lock combining an in-process RLock with a project ``.studio.lock`` file."""

    def __init__(self, project_dir: Path, *, readonly: bool = False) -> None:
        self.project_dir = project_dir
        self.readonly = readonly
        self.lock_path = project_dir / ".studio.lock"
        self._thread_lock = threading.RLock()
        self._fd: int | None = None

    def acquire(self, timeout_s: float = 2.0) -> None:
        if self.readonly:
            raise PermissionError("当前项目处于只读模式，禁止获取写锁。")
        if not self._thread_lock.acquire(timeout=timeout_s):
            raise SingleWriterLockError("另一写操作正在进行，请稍后重试。")
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
                payload = json.dumps({
                    "pid": os.getpid(),
                    "acquired_utc": datetime.now(timezone.utc).isoformat(),
                }).encode("utf-8")
                os.write(fd, payload)
                self._fd = fd
                return
            except FileExistsError:
                if time.monotonic() >= deadline:
                    self._thread_lock.release()
                    raise SingleWriterLockError(
                        f"项目写锁 {self.lock_path.name} 已被其他进程持有，已拦截并发写入。"
                    ) from None
                time.sleep(0.05)
            except Exception:
                self._thread_lock.release()
                raise

    def release(self) -> None:
        try:
            if self._fd is not None:
                try:
                    os.close(self._fd)
                finally:
                    self._fd = None
            if not self.readonly and self.lock_path.exists():
                try:
                    self.lock_path.unlink()
                except OSError:
                    pass
        finally:
            try:
                self._thread_lock.release()
            except RuntimeError:
                pass

    def __enter__(self) -> "ProjectWriteLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


@dataclass
class HistorySnapshot:
    sysml_text: str
    audit_text: str | None
    label: str
    timestamp_utc: str


class StudioSession:
    """In-memory + disk-backed state coordinator for a V14 Studio project."""

    def __init__(
        self,
        project_dir: Path | str,
        *,
        readonly: bool = False,
        poll_interval_s: float = 0.25,
        prewarm: bool = True,
        llm_caller: Any = None,
    ) -> None:
        self.project_dir = Path(project_dir).resolve()
        if not self.project_dir.exists():
            raise FileNotFoundError(f"未找到项目目录：{self.project_dir}")

        self._legacy_week_readonly = _is_inside_readonly_legacy_week(self.project_dir)
        self._v13_readonly_fallback = _is_inside_week14(self.project_dir) or (
            not (self.project_dir / "model.sysml").is_file()
            and self._has_v13_design_artifacts(self.project_dir)
        )
        self.readonly = bool(readonly or self._legacy_week_readonly or self._v13_readonly_fallback)
        self.poll_interval_s = poll_interval_s
        self.llm_caller = llm_caller

        # Cache path for layout.json (never writes into week14 or week15!)
        if self.readonly:
            slug = sha256(str(self.project_dir).encode("utf-8")).hexdigest()[:16]
            self.cache_dir = STUDIO_CACHE_ROOT / slug
            self.layout_path = self.cache_dir / "layout.json"
        else:
            self.cache_dir = self.project_dir
            self.layout_path = self.project_dir / "layout.json"

        self.write_lock = ProjectWriteLock(self.project_dir, readonly=self.readonly)
        self._state_lock = threading.RLock()
        self._undo_stack: list[HistorySnapshot] = []
        self._redo_stack: list[HistorySnapshot] = []
        self._subscribers: list[queue.Queue[dict[str, Any]]] = []
        self._sub_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._watcher_thread: threading.Thread | None = None

        self._last_disk_fingerprint: str = ""
        self._cached_readonly_sysml: str | None = None
        self._cached_readonly_audit: dict[str, Any] | None = None
        self._recent_changes: list[dict[str, Any]] = []
        self._state_cache: dict[str, Any] = {}
        self.parser_warmup_s: float = 0.0

        if prewarm:
            self.parser_warmup_s = round(warmup_parser(), 4)

        self.refresh(reason="startup", broadcast=False)

    @staticmethod
    def _has_v13_design_artifacts(pdir: Path) -> bool:
        if (pdir / "确认设计.json").is_file():
            return True
        review_dir = pdir / "设计审阅"
        if review_dir.is_dir() and any(review_dir.glob("确认-*/确认设计.json")):
            return True
        return False

    def _load_source_texts(self) -> tuple[str, dict[str, Any] | None, dict[str, Any] | None]:
        """Read ``(sysml_text, audit_dict, judge_dict)`` without writing anything to readonly dirs."""
        sysml_path = self.project_dir / "model.sysml"
        audit_path = self.project_dir / "spec_audit.json"
        judge_path = self.project_dir / "judge.json"

        judge_dict: dict[str, Any] | None = None
        if judge_path.is_file():
            try:
                judge_dict = json.loads(judge_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                judge_dict = None

        if sysml_path.is_file():
            sysml_text = sysml_path.read_bytes().decode("utf-8-sig")
            audit_dict = None
            if audit_path.is_file():
                try:
                    audit_dict = json.loads(audit_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    audit_dict = None
            return sysml_text, audit_dict, judge_dict

        # Read-only V13 project bridge: convert in-memory from 确认设计.json (+ manifest.json), ZERO disk writes!
        if self._cached_readonly_sysml is not None:
            return self._cached_readonly_sysml, self._cached_readonly_audit, judge_dict

        design_file = self.project_dir / "确认设计.json"
        if not design_file.is_file():
            cands = sorted((self.project_dir / "设计审阅").glob("确认-*/确认设计.json"), key=lambda p: p.stat().st_mtime, reverse=True)
            if not cands:
                raise FileNotFoundError(f"项目目录缺少 model.sysml 或确认设计.json：{self.project_dir}")
            design_file = cands[0]
        manifest_file = self.project_dir / "manifest.json"
        if not manifest_file.is_file() and (self.project_dir / "双源码").is_dir():
            mcands = sorted((self.project_dir / "双源码").glob("*/manifest.json"), key=lambda p: p.stat().st_mtime, reverse=True)
            if mcands:
                manifest_file = mcands[0]

        design_data = json.loads(design_file.read_text(encoding="utf-8"))
        manifest_data = json.loads(manifest_file.read_text(encoding="utf-8")) if manifest_file.is_file() else None
        res = build_from_design(design_data, manifest_data)
        if res.status != "ok" or res.sysml_text is None:
            raise ValueError(f"无法将历史 V13 项目转为只读 SysML 视图：{res.confirmation_reasons}")
        self._cached_readonly_sysml = res.sysml_text
        self._cached_readonly_audit = res.audit.to_dict() if res.audit is not None else None
        return self._cached_readonly_sysml, self._cached_readonly_audit, judge_dict

    def _compute_disk_fingerprint(self) -> str:
        parts: list[str] = []
        for p in (
            self.project_dir / "model.sysml",
            self.project_dir / "spec_audit.json",
            self.project_dir / "judge.json",
            self.project_dir / "active_version.json",
            self.layout_path,
        ):
            if p.is_file():
                try:
                    raw = p.read_bytes()
                    parts.append(f"{p.name}:{sha256(raw).hexdigest()}")
                except OSError:
                    parts.append(f"{p.name}:err")
            else:
                parts.append(f"{p.name}:missing")
        return "|".join(parts)

    def _load_v1_ir(self) -> VehicleModelIR | None:
        v1_sysml = self.project_dir / "versions" / "v1" / "model.sysml"
        if not v1_sysml.is_file():
            v1_sysml = self.project_dir / ".v14_confirmed" / "model.sysml"
        if not v1_sysml.is_file():
            return None
        try:
            return extract_ir(parse_sysml(v1_sysml.read_text(encoding="utf-8-sig")))
        except Exception:
            return None

    def _current_version_meta(self) -> dict[str, Any]:
        meta_path = self.project_dir / "active_version.json"
        if meta_path.is_file():
            try:
                return json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        return {"version_id": "v1", "parent_version": None}

    def _load_last_synced_ir(self) -> VehicleModelIR | None:
        cand = self.project_dir / ".studio_last_synced" / "model.sysml"
        if not cand.is_file():
            versions_dir = self.project_dir / "versions"
            if versions_dir.is_dir():
                vdirs = sorted(
                    (p for p in versions_dir.iterdir() if p.is_dir() and p.name.startswith("v") and p.name[1:].isdigit()),
                    key=lambda p: int(p.name[1:]),
                )
                if vdirs and (vdirs[-1] / "model.sysml").is_file():
                    cand = vdirs[-1] / "model.sysml"
        if not cand.is_file():
            return None
        try:
            return extract_ir(parse_sysml(cand.read_text(encoding="utf-8-sig")))
        except Exception:
            return None

    @staticmethod
    def _build_struct_catalog(ir: VehicleModelIR) -> dict[str, Any]:
        mount_targets = [{"id": ir.chassis.id, "label": f"{ir.chassis.id} ({ir.chassis.zh_name})", "kind": "Chassis"}]
        for m in ir.mechanisms:
            mount_targets.append({"id": m.id, "label": f"{m.id} ({m.zh_name} · {m.kind})", "kind": m.kind})
        parts = [{"id": ir.chassis.id, "short_name": ir.chassis.short_name, "type": "Chassis", "zh_name": ir.chassis.zh_name, "ports": list(ir.chassis.ports)}]
        deletable_parts: list[dict[str, Any]] = []
        if ir.payload is not None:
            row = {"id": ir.payload.id, "short_name": ir.payload.short_name, "type": "Payload", "zh_name": ir.payload.zh_name, "mount": ir.chassis.id, "ports": ["base"]}
            parts.append(row)
            deletable_parts.append(row)
        for w in ir.wheels:
            row = {"id": w.id, "short_name": w.short_name, "type": "Wheel", "zh_name": w.zh_name, "mount": w.mount, "role": w.role, "driven": w.driven, "ports": ["hub"]}
            parts.append(row)
            deletable_parts.append(row)
        for m in ir.mechanisms:
            row = {"id": m.id, "short_name": m.short_name, "type": m.kind, "zh_name": m.zh_name, "mount": m.mount, "ports": ["base", "tip"]}
            parts.append(row)
            deletable_parts.append(row)
        return {
            "allowed_part_types": sorted(ALLOWED_STRUCT_PART_TYPES),
            "allowed_connection_types": sorted(ALLOWED_STRUCT_CONN_TYPES),
            "mount_targets": mount_targets,
            "chassis_ports": list(ir.chassis.ports),
            "parts": parts,
            "deletable_parts": deletable_parts,
            "connections": [
                {
                    "id": c.id,
                    "short_name": c.short_name,
                    "joint_type": c.joint_type,
                    "source": f"{c.source_part}.{c.source_port}",
                    "target": f"{c.target_part}.{c.target_port}",
                }
                for c in ir.connections
            ],
            "requirements": [
                {
                    "short_name": r.short_name,
                    "def_name": r.def_name,
                    "usage_name": r.usage_name,
                    "doc": r.doc,
                    "auto_verifiable": r.auto_verifiable,
                }
                for r in ir.requirements
            ],
            "custom_parts": [
                {"id": cp.id, "short_name": cp.short_name, "part_type": cp.part_type, "note": cp.note}
                for cp in ir.custom_parts
            ],
        }

    def refresh(self, *, reason: str = "refresh", broadcast: bool = True) -> dict[str, Any]:
        """Re-parse ``model.sysml``, run validation & judge overlay, run offline ELK layout, and cache state."""
        with self._state_lock:
            disk_fp_before = self._compute_disk_fingerprint()
            sysml_text, audit_dict, judge_dict = self._load_source_texts()
            version_token = _sha256_text(sysml_text)
            overrides = load_layout_overrides(self.layout_path)
            version_meta = self._current_version_meta()
            has_last_synced = (self.project_dir / ".studio_last_synced" / "model.sysml").is_file()
            has_confirmed = (self.project_dir / ".v14_confirmed" / "model.sysml").is_file()
            has_v1 = (self.project_dir / "versions" / "v1" / "model.sysml").is_file()

            last_synced_sha = None
            if has_last_synced:
                last_synced_sha = sha256((self.project_dir / ".studio_last_synced" / "model.sysml").read_bytes()).hexdigest()
            dirty_unsynced = bool(last_synced_sha is not None and last_synced_sha != version_token) or (
                not has_last_synced and not (self.project_dir / "model.mo").is_file()
            )

            try:
                parsed = parse_sysml(sysml_text)
                ir = extract_ir(parsed)
                audit_obj = SpecAudit.from_dict(audit_dict) if isinstance(audit_dict, dict) else None
                val_report = validate_ir(ir, audit=audit_obj)
                judge_overlay = evaluate_judge_overlay(ir, judge_dict)
                bundle = build_four_views(ir, audit_obj, judge_overlay=judge_overlay)
                positioned = layout_views(bundle, overrides=overrides)
                layout_report = build_layout_report(ir.package_name, positioned)
                typography = load_typography()
                svgs = {
                    vname: render_view_svg(pv, inline_html=True, typography=typography)
                    for vname, pv in positioned.items()
                }
                v1_ir = self._load_v1_ir()
                deviations_v1 = compute_deviations_from_v1(ir, v1_ir)
                baseline_ir = self._load_last_synced_ir()
                baseline_mo = (
                    (self.project_dir / "model.mo").read_text(encoding="utf-8")
                    if (self.project_dir / "model.mo").is_file()
                    else None
                )
                baseline_manifest = None
                if (self.project_dir / "manifest.json").is_file():
                    try:
                        baseline_manifest = json.loads((self.project_dir / "manifest.json").read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        baseline_manifest = None
                backend_switch_needed = any(e.code == "planar_symmetry_violation" for e in val_report.errors)
                struct_diff = detect_structural_changes(
                    ir,
                    baseline_ir=baseline_ir,
                    baseline_mo=baseline_mo,
                    baseline_manifest=baseline_manifest,
                    audit=audit_dict,
                    backend_switched=backend_switch_needed,
                )
                b_raw = inspect_control_rewrite_budget(self.project_dir, current_sysml_sha256=version_token)
                budget_status = {k: v for k, v in b_raw.items() if k != "budget"}
                structure_changed = bool(struct_diff["structure_changed"])
                requires_control_rewrite = bool(struct_diff["requires_control_rewrite"] or backend_switch_needed)
                sync_mode = (
                    "backend_switch"
                    if backend_switch_needed
                    else (struct_diff["sync_mode"] if (dirty_unsynced or requires_control_rewrite) else "clean")
                )

                # Node coordinates map for frontend drag initialization
                node_coords: dict[str, dict[str, dict[str, float]]] = {}
                for vname, pv in positioned.items():
                    node_coords[vname] = {
                        nid: {"x": round(n.abs_x, 2), "y": round(n.abs_y, 2), "w": round(n.width, 2), "h": round(n.height, 2)}
                        for nid, n in pv.nodes.items()
                    }

                state: dict[str, Any] = {
                    "ok": True,
                    "reason": reason,
                    "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                    "project_dir": str(self.project_dir),
                    "project_name": self.project_dir.name,
                    "readonly": self.readonly,
                    "readonly_reason": (
                        "历史只读基线项目（只读查看，缓存写于 week16）"
                        if (self._legacy_week_readonly or self._v13_readonly_fallback)
                        else ("只读模式" if self.readonly else "")
                    ),
                    "version_token": version_token,
                    "active_version": version_meta.get("version_id", "v1"),
                    "version_meta": version_meta,
                    "dirty_unsynced": dirty_unsynced,
                    "structure_changed": structure_changed,
                    "requires_control_rewrite": requires_control_rewrite,
                    "backend_switch_needed": backend_switch_needed,
                    "sync_mode": sync_mode,
                    "structural_diff": struct_diff,
                    "budget_status": budget_status,
                    "struct_catalog": self._build_struct_catalog(ir),
                    "can_undo": len(self._undo_stack) > 0,
                    "can_redo": len(self._redo_stack) > 0,
                    "has_last_synced": has_last_synced,
                    "has_confirmed": has_confirmed,
                    "has_v1": has_v1,
                    "parser_warmup_s": self.parser_warmup_s,
                    "parse_mode": parsed.mode,
                    "parse_elapsed_ms": round(parsed.elapsed_s * 1000.0, 2),
                    "package_name": ir.package_name,
                    "doc": ir.doc,
                    "backend_hint": ir.backend_hint,
                    "mode": ir.mode,
                    "sysml_source": sysml_text,
                    "validation": val_report.to_dict(),
                    "judge_overlay": judge_overlay.to_dict(),
                    "layout_report": layout_report,
                    "layout_overrides": overrides,
                    "node_coords": node_coords,
                    "svgs": svgs,
                    "browser_view": bundle.browser_view.to_dict(),
                    "grid_view": bundle.grid_view.to_dict(),
                    "elements": bundle.elements_index,
                    "deviations_from_v1": deviations_v1,
                    "recent_changes": list(self._recent_changes),
                }
            except SysMLSyntaxError as exc:
                prev = self._state_cache or {}
                state = {
                    "ok": False,
                    "reason": reason,
                    "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                    "project_dir": str(self.project_dir),
                    "project_name": self.project_dir.name,
                    "readonly": self.readonly,
                    "version_token": version_token,
                    "active_version": version_meta.get("version_id", "v1"),
                    "dirty_unsynced": True,
                    "can_undo": len(self._undo_stack) > 0,
                    "can_redo": len(self._redo_stack) > 0,
                    "has_last_synced": has_last_synced,
                    "has_confirmed": has_confirmed,
                    "has_v1": has_v1,
                    "sysml_source": sysml_text,
                    "validation": {
                        "ok": False,
                        "errors": [{"severity": "error", "code": "syntax_error", "message": str(exc)}],
                        "warnings": [],
                    },
                    "svgs": prev.get("svgs", {}),
                    "browser_view": prev.get("browser_view"),
                    "grid_view": prev.get("grid_view"),
                    "elements": prev.get("elements", {}),
                    "judge_overlay": prev.get("judge_overlay"),
                    "layout_report": prev.get("layout_report"),
                    "node_coords": prev.get("node_coords", {}),
                    "deviations_from_v1": prev.get("deviations_from_v1", []),
                    "recent_changes": list(self._recent_changes),
                }

            self._state_cache = state
            self._last_disk_fingerprint = disk_fp_before

        if broadcast:
            self._broadcast({
                "event": "model_updated",
                "reason": reason,
                "version_token": state["version_token"],
                "ok": state["ok"],
                "timestamp_utc": state["timestamp_utc"],
            })
        return state

    def get_state(self) -> dict[str, Any]:
        with self._state_lock:
            fp = self._compute_disk_fingerprint()
            if fp != self._last_disk_fingerprint:
                return self.refresh(reason="disk_changed", broadcast=True)
            return dict(self._state_cache)

    def _require_writable_and_version(self, expected_version: str | None) -> tuple[str, str | None]:
        if self.readonly:
            raise PermissionError("当前项目处于只读模式（如历史 V13 项目），禁止回写修改。")
        sysml_path = self.project_dir / "model.sysml"
        audit_path = self.project_dir / "spec_audit.json"
        if not sysml_path.is_file():
            raise FileNotFoundError(f"缺少 {sysml_path}")
        cur_sysml = sysml_path.read_bytes().decode("utf-8-sig")
        cur_token = _sha256_text(cur_sysml)
        if expected_version and expected_version != cur_token:
            raise ValueError(
                f"version_conflict:{expected_version[:12]}:{cur_token[:12]}:"
                "检测到外部编辑器/chat/Agent 已修改 model.sysml，已拦截覆盖，请刷新后重试。"
            )
        cur_audit = audit_path.read_text(encoding="utf-8") if audit_path.is_file() else None
        return cur_sysml, cur_audit

    def patch(
        self,
        edits: list[dict[str, Any]],
        *,
        unlock_confirmed: bool = False,
        expected_version: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        if self.readonly:
            return HTTPStatus.FORBIDDEN, {"status": "readonly", "message": "历史 V13 项目处于只读模式，禁止回写。"}
        try:
            with self.write_lock:
                cur_sysml, cur_audit_text = self._require_writable_and_version(expected_version)
                audit_dict = json.loads(cur_audit_text) if cur_audit_text else None
                v1_path = self.project_dir / "versions" / "v1" / "model.sysml"
                if not v1_path.is_file():
                    v1_path = self.project_dir / ".v14_confirmed" / "model.sysml"
                v1_text = v1_path.read_text(encoding="utf-8") if v1_path.is_file() else None

                res = apply_patch_batch(
                    cur_sysml,
                    edits,
                    audit=audit_dict,
                    unlock_confirmed=unlock_confirmed,
                    allow_planar_symmetry_break=True,
                    v1_sysml_source=v1_text,
                )
                if res.status == "locked_confirmation_required":
                    return HTTPStatus.OK, res.to_dict()
                if res.status != "ok" or res.sysml_text is None:
                    return HTTPStatus.UNPROCESSABLE_ENTITY, res.to_dict()

                # Push undo snapshot before writing
                self._undo_stack.append(
                    HistorySnapshot(
                        sysml_text=cur_sysml,
                        audit_text=cur_audit_text,
                        label=",".join(f"{c.path}={c.new_value}" for c in res.changes),
                        timestamp_utc=datetime.now(timezone.utc).isoformat(),
                    )
                )
                self._redo_stack.clear()

                # Atomic write to disk
                if res.audit is not None and (self.project_dir / "spec_audit.json").is_file():
                    _atomic_write_text(
                        self.project_dir / "spec_audit.json",
                        json.dumps(res.audit, ensure_ascii=False, indent=2) + "\n",
                    )
                _atomic_write_text(self.project_dir / "model.sysml", res.sysml_text)

                for c in res.changes:
                    self._recent_changes.insert(0, c.to_dict() | {"timestamp_utc": datetime.now(timezone.utc).isoformat()})
                self._recent_changes = self._recent_changes[:30]

            state = self.refresh(reason="patch", broadcast=True)
            payload = res.to_dict()
            payload["state"] = state
            return HTTPStatus.OK, payload
        except SingleWriterLockError as exc:
            return HTTPStatus.LOCKED, {"status": "locked", "message": str(exc)}
        except PermissionError as exc:
            return HTTPStatus.FORBIDDEN, {"status": "readonly", "message": str(exc)}
        except ValueError as exc:
            msg = str(exc)
            if msg.startswith("version_conflict:"):
                parts = msg.split(":", 3)
                return HTTPStatus.CONFLICT, {
                    "status": "version_conflict",
                    "expected_version": parts[1] if len(parts) > 1 else "",
                    "current_version": parts[2] if len(parts) > 2 else "",
                    "message": parts[3] if len(parts) > 3 else msg,
                }
            return HTTPStatus.BAD_REQUEST, {"status": "error", "message": msg}

    def undo(self, *, expected_version: str | None = None) -> tuple[int, dict[str, Any]]:
        if self.readonly:
            return HTTPStatus.FORBIDDEN, {"status": "readonly", "message": "只读模式下禁止撤销写入。"}
        try:
            with self.write_lock:
                cur_sysml, cur_audit_text = self._require_writable_and_version(expected_version)
                if not self._undo_stack:
                    return HTTPStatus.BAD_REQUEST, {"status": "empty_undo", "message": "没有可撤销的历史记录。"}
                snap = self._undo_stack.pop()
                self._redo_stack.append(
                    HistorySnapshot(
                        sysml_text=cur_sysml,
                        audit_text=cur_audit_text,
                        label=snap.label,
                        timestamp_utc=datetime.now(timezone.utc).isoformat(),
                    )
                )
                if snap.audit_text is not None and (self.project_dir / "spec_audit.json").is_file():
                    _atomic_write_text(self.project_dir / "spec_audit.json", snap.audit_text)
                _atomic_write_text(self.project_dir / "model.sysml", snap.sysml_text)
            state = self.refresh(reason="undo", broadcast=True)
            return HTTPStatus.OK, {"status": "ok", "action": "undo", "label": snap.label, "state": state}
        except ValueError as exc:
            if str(exc).startswith("version_conflict:"):
                return HTTPStatus.CONFLICT, {"status": "version_conflict", "message": str(exc).split(":", 3)[-1]}
            return HTTPStatus.BAD_REQUEST, {"status": "error", "message": str(exc)}

    def redo(self, *, expected_version: str | None = None) -> tuple[int, dict[str, Any]]:
        if self.readonly:
            return HTTPStatus.FORBIDDEN, {"status": "readonly", "message": "只读模式下禁止重做写入。"}
        try:
            with self.write_lock:
                cur_sysml, cur_audit_text = self._require_writable_and_version(expected_version)
                if not self._redo_stack:
                    return HTTPStatus.BAD_REQUEST, {"status": "empty_redo", "message": "没有可重做的历史记录。"}
                snap = self._redo_stack.pop()
                self._undo_stack.append(
                    HistorySnapshot(
                        sysml_text=cur_sysml,
                        audit_text=cur_audit_text,
                        label=snap.label,
                        timestamp_utc=datetime.now(timezone.utc).isoformat(),
                    )
                )
                if snap.audit_text is not None and (self.project_dir / "spec_audit.json").is_file():
                    _atomic_write_text(self.project_dir / "spec_audit.json", snap.audit_text)
                _atomic_write_text(self.project_dir / "model.sysml", snap.sysml_text)
            state = self.refresh(reason="redo", broadcast=True)
            return HTTPStatus.OK, {"status": "ok", "action": "redo", "label": snap.label, "state": state}
        except ValueError as exc:
            if str(exc).startswith("version_conflict:"):
                return HTTPStatus.CONFLICT, {"status": "version_conflict", "message": str(exc).split(":", 3)[-1]}
            return HTTPStatus.BAD_REQUEST, {"status": "error", "message": str(exc)}

    def restore(self, target: str, *, expected_version: str | None = None) -> tuple[int, dict[str, Any]]:
        """One-click restore to ``last_synced``, ``confirmed``, or ``v1``."""
        if self.readonly:
            return HTTPStatus.FORBIDDEN, {"status": "readonly", "message": "只读模式下禁止还原。"}
        snap_map = {
            "last_synced": self.project_dir / ".studio_last_synced",
            "confirmed": self.project_dir / ".v14_confirmed",
            "v1": self.project_dir / "versions" / "v1",
        }
        src_dir = snap_map.get(target)
        if src_dir is None:
            return HTTPStatus.BAD_REQUEST, {"status": "error", "message": f"未知还原目标：{target!r}"}
        src_sysml = src_dir / "model.sysml"
        if not src_sysml.is_file():
            return HTTPStatus.NOT_FOUND, {"status": "not_found", "message": f"尚未找到 {target} 快照，无法还原。"}
        try:
            with self.write_lock:
                cur_sysml, cur_audit_text = self._require_writable_and_version(expected_version)
                self._undo_stack.append(
                    HistorySnapshot(
                        sysml_text=cur_sysml,
                        audit_text=cur_audit_text,
                        label=f"restore:{target}",
                        timestamp_utc=datetime.now(timezone.utc).isoformat(),
                    )
                )
                self._redo_stack.clear()
                new_sysml = src_sysml.read_bytes().decode("utf-8-sig")
                src_audit = src_dir / "spec_audit.json"
                if src_audit.is_file():
                    _atomic_write_text(self.project_dir / "spec_audit.json", src_audit.read_bytes().decode("utf-8-sig"))
                _atomic_write_text(self.project_dir / "model.sysml", new_sysml)
            state = self.refresh(reason=f"restore:{target}", broadcast=True)
            return HTTPStatus.OK, {"status": "ok", "restored_from": target, "state": state}
        except ValueError as exc:
            if str(exc).startswith("version_conflict:"):
                return HTTPStatus.CONFLICT, {"status": "version_conflict", "message": str(exc).split(":", 3)[-1]}
            return HTTPStatus.BAD_REQUEST, {"status": "error", "message": str(exc)}

    def save_layout(self, view_name: str, nodes: dict[str, dict[str, float]]) -> tuple[int, dict[str, Any]]:
        """Persist dragged node coordinates into ``layout.json`` (NEVER touches ``model.sysml``!)."""
        if view_name not in ("GeneralView", "InterconnectionView", "RequirementView"):
            return HTTPStatus.BAD_REQUEST, {"status": "error", "message": f"无效视图名：{view_name!r}"}
        with self._state_lock:
            overrides = load_layout_overrides(self.layout_path)
            views_map = overrides.setdefault("views", {})
            v_entry = views_map.setdefault(view_name, {})
            n_entry = v_entry.setdefault("nodes", {})
            for nid, coord in (nodes or {}).items():
                if isinstance(coord, dict) and "x" in coord and "y" in coord:
                    n_entry[str(nid)] = {"x": round(float(coord["x"]), 2), "y": round(float(coord["y"]), 2)}
            overrides["schema"] = "v14_layout_overrides_v1"
            overrides["updated_utc"] = datetime.now(timezone.utc).isoformat()
            _atomic_write_text(self.layout_path, json.dumps(overrides, ensure_ascii=False, indent=2) + "\n")
        state = self.refresh(reason="layout_saved", broadcast=True)
        return HTTPStatus.OK, {"status": "ok", "layout_path": str(self.layout_path), "state": state}

    def reset_layout(self, view_name: str | None = None) -> tuple[int, dict[str, Any]]:
        """One-click auto re-layout ("一键重排"): clear saved coordinates and recompute ELK layout."""
        with self._state_lock:
            if view_name is None:
                if self.layout_path.is_file():
                    self.layout_path.unlink()
            else:
                overrides = load_layout_overrides(self.layout_path)
                if "views" in overrides and view_name in overrides["views"]:
                    del overrides["views"][view_name]
                    _atomic_write_text(self.layout_path, json.dumps(overrides, ensure_ascii=False, indent=2) + "\n")
        state = self.refresh(reason="layout_reset", broadcast=True)
        return HTTPStatus.OK, {"status": "ok", "state": state}

    def _run_struct_op(
        self,
        op_name: str,
        op_fn,
        *,
        expected_version: str | None = None,
        preview_only: bool = False,
        **kwargs: Any,
    ) -> tuple[int, dict[str, Any]]:
        if self.readonly:
            return HTTPStatus.FORBIDDEN, {"status": "readonly", "message": "历史 V13 项目或只读模式下禁止结构编辑。"}
        try:
            with self.write_lock:
                cur_sysml, cur_audit_text = self._require_writable_and_version(expected_version)
                audit_dict = json.loads(cur_audit_text) if cur_audit_text else None
                res = op_fn(cur_sysml, audit=audit_dict, **kwargs)

                if preview_only:
                    code = HTTPStatus.OK if res.status == "ok" else HTTPStatus.UNPROCESSABLE_ENTITY
                    return code, res.to_dict()

                if res.status in ("cascade_confirmation_required", "locked_confirmation_required"):
                    return HTTPStatus.OK, res.to_dict()
                if res.status != "ok" or res.sysml_text is None:
                    return HTTPStatus.UNPROCESSABLE_ENTITY, res.to_dict()

                label = f"{op_name}:" + ",".join(
                    str(c.get("part_id") or c.get("id") or c.get("short_name") or c.get("port") or c.get("deleted_parts") or op_name)
                    for c in res.changes
                )
                self._undo_stack.append(
                    HistorySnapshot(
                        sysml_text=cur_sysml,
                        audit_text=cur_audit_text,
                        label=label,
                        timestamp_utc=datetime.now(timezone.utc).isoformat(),
                    )
                )
                self._redo_stack.clear()

                if res.audit is not None and (self.project_dir / "spec_audit.json").is_file():
                    _atomic_write_text(
                        self.project_dir / "spec_audit.json",
                        json.dumps(res.audit, ensure_ascii=False, indent=2) + "\n",
                    )
                _atomic_write_text(self.project_dir / "model.sysml", res.sysml_text)

                now_iso = datetime.now(timezone.utc).isoformat()
                for c in res.changes:
                    self._recent_changes.insert(0, {
                        "kind": "struct",
                        "path": str(c.get("part_id") or c.get("id") or c.get("short_name") or c.get("port") or op_name),
                        "old_value": c.get("action", op_name),
                        "new_value": c.get("part_type") or c.get("joint_type") or c.get("deleted_parts") or "done",
                        "detail": c,
                        "timestamp_utc": now_iso,
                    })
                self._recent_changes = self._recent_changes[:30]

            state = self.refresh(reason=f"struct:{op_name}", broadcast=True)
            payload = res.to_dict()
            payload["state"] = state
            return HTTPStatus.OK, payload
        except SingleWriterLockError as exc:
            return HTTPStatus.LOCKED, {"status": "locked", "message": str(exc)}
        except PermissionError as exc:
            return HTTPStatus.FORBIDDEN, {"status": "readonly", "message": str(exc)}
        except ValueError as exc:
            msg = str(exc)
            if msg.startswith("version_conflict:"):
                parts = msg.split(":", 3)
                return HTTPStatus.CONFLICT, {
                    "status": "version_conflict",
                    "expected_version": parts[1] if len(parts) > 1 else "",
                    "current_version": parts[2] if len(parts) > 2 else "",
                    "message": parts[3] if len(parts) > 3 else msg,
                }
            return HTTPStatus.BAD_REQUEST, {"status": "error", "message": msg}

    def struct_add_part(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return self._run_struct_op(
            "add_part",
            add_part,
            expected_version=body.get("expected_version"),
            part_type=str(body.get("part_type") or ""),
            part_id=str(body.get("part_id") or ""),
            mount=str(body.get("mount") or "chassis"),
            mount_port=body.get("mount_port"),
            zh_name=body.get("zh_name"),
            short_name=body.get("short_name"),
            conn_short_name=body.get("conn_short_name"),
            conn_id=body.get("conn_id"),
            params=body.get("params") or {},
            allow_planar_symmetry_break=True,
        )

    def struct_delete_part(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        target = str(body.get("target") or body.get("part_id") or "")
        if bool(body.get("preview_only", False)):
            return self._run_struct_op(
                "preview_delete_part",
                preview_delete_part,
                expected_version=body.get("expected_version"),
                preview_only=True,
                target=target,
            )
        return self._run_struct_op(
            "delete_part",
            delete_part,
            expected_version=body.get("expected_version"),
            target=target,
            cascade=bool(body.get("cascade", False)),
            unlock_confirmed=bool(body.get("unlock_confirmed", False)),
            allow_planar_symmetry_break=True,
        )

    def struct_add_port(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return self._run_struct_op(
            "add_port",
            add_chassis_port,
            expected_version=body.get("expected_version"),
            port_name=str(body.get("port_name") or ""),
            allow_planar_symmetry_break=True,
        )

    def struct_delete_port(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return self._run_struct_op(
            "delete_port",
            delete_chassis_port,
            expected_version=body.get("expected_version"),
            port_name=str(body.get("port_name") or ""),
            allow_planar_symmetry_break=True,
        )

    def struct_add_connection(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return self._run_struct_op(
            "add_connection",
            add_connection,
            expected_version=body.get("expected_version"),
            joint_type=str(body.get("joint_type") or ""),
            source_part=str(body.get("source_part") or ""),
            source_port=str(body.get("source_port") or ""),
            target_part=str(body.get("target_part") or ""),
            target_port=str(body.get("target_port") or ""),
            conn_id=body.get("conn_id"),
            short_name=body.get("short_name"),
            replace_existing=bool(body.get("replace_existing", False)),
            auto_add_chassis_port=bool(body.get("auto_add_chassis_port", True)),
            allow_planar_symmetry_break=True,
        )

    def struct_delete_connection(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return self._run_struct_op(
            "delete_connection",
            delete_connection,
            expected_version=body.get("expected_version"),
            target=str(body.get("target") or body.get("conn_id") or ""),
            cleanup_orphan_port=bool(body.get("cleanup_orphan_port", True)),
            allow_planar_symmetry_break=True,
        )

    def struct_add_requirement(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return self._run_struct_op(
            "add_requirement",
            add_requirement,
            expected_version=body.get("expected_version"),
            def_name=str(body.get("def_name") or ""),
            doc=str(body.get("doc") or ""),
            short_name=body.get("short_name"),
            usage_name=body.get("usage_name"),
            judge_metric_key=str(body.get("judge_metric_key") or ""),
            judge_unit_scale=float(body.get("judge_unit_scale", 1.0)),
            auto_verifiable=bool(body.get("auto_verifiable", False)),
            metric_attr_name=body.get("metric_attr_name"),
            constraint_expr=body.get("constraint_expr"),
            allow_planar_symmetry_break=True,
        )

    def struct_delete_requirement(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return self._run_struct_op(
            "delete_requirement",
            delete_requirement,
            expected_version=body.get("expected_version"),
            target=str(body.get("target") or body.get("short_name") or ""),
            unlock_confirmed=bool(body.get("unlock_confirmed", False)),
            allow_planar_symmetry_break=True,
        )

    def sync(
        self,
        *,
        confirm_backend_switch: bool = False,
        rewrite_control: bool = False,
        expected_version: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        if self.readonly:
            return HTTPStatus.FORBIDDEN, {"status": "readonly", "message": "只读模式下禁止执行同步。"}
        try:
            with self.write_lock:
                self._require_writable_and_version(expected_version)
                res = sync_project(
                    self.project_dir,
                    confirm_backend_switch=confirm_backend_switch,
                    rewrite_control=rewrite_control,
                    llm_caller=self.llm_caller,
                )
            if res.status in ("backend_switch_confirmation_required", "control_rewrite_confirmation_required"):
                return HTTPStatus.OK, res.to_dict()
            if res.status != "ok":
                return HTTPStatus.UNPROCESSABLE_ENTITY, res.to_dict()
            state = self.refresh(reason="sync", broadcast=True)
            payload = res.to_dict()
            payload["state"] = state
            return HTTPStatus.OK, payload
        except SingleWriterLockError as exc:
            return HTTPStatus.LOCKED, {"status": "locked", "message": str(exc)}
        except ValueError as exc:
            if str(exc).startswith("version_conflict:"):
                return HTTPStatus.CONFLICT, {"status": "version_conflict", "message": str(exc).split(":", 3)[-1]}
            return HTTPStatus.BAD_REQUEST, {"status": "error", "message": str(exc)}

    def confirm(self, *, actor: str = "user", note: str = "", expected_version: str | None = None) -> tuple[int, dict[str, Any]]:
        if self.readonly:
            return HTTPStatus.FORBIDDEN, {"status": "readonly", "message": "只读模式下禁止确认。"}
        try:
            with self.write_lock:
                self._require_writable_and_version(expected_version)
                rec = confirm_v14_project(self.project_dir, actor=actor, note=note)
            if rec.get("status") != "CONFIRMED":
                return HTTPStatus.UNPROCESSABLE_ENTITY, rec
            state = self.refresh(reason="confirm", broadcast=True)
            return HTTPStatus.OK, {"status": "ok", "receipt": rec, "state": state}
        except ValueError as exc:
            if str(exc).startswith("version_conflict:"):
                return HTTPStatus.CONFLICT, {"status": "version_conflict", "message": str(exc).split(":", 3)[-1]}
            return HTTPStatus.BAD_REQUEST, {"status": "error", "message": str(exc)}

    def export_artifacts(self) -> tuple[int, dict[str, Any]]:
        """Export offline ``diagram.drawio``, ``preview.html``, and ``views/*.svg`` with live judge overlay."""
        with self._state_lock:
            disk_fp_before = self._compute_disk_fingerprint()
            sysml_text, audit_dict, judge_dict = self._load_source_texts()
            parsed = parse_sysml(sysml_text)
            ir = extract_ir(parsed)
            audit_obj = SpecAudit.from_dict(audit_dict) if isinstance(audit_dict, dict) else None
            judge_overlay = evaluate_judge_overlay(ir, judge_dict)
            bundle = build_four_views(ir, audit_obj, judge_overlay=judge_overlay)
            overrides = load_layout_overrides(self.layout_path)
            positioned = layout_views(bundle, overrides=overrides)
            report = build_layout_report(ir.package_name, positioned)

            if self.readonly:
                slug = sha256(str(self.project_dir).encode("utf-8")).hexdigest()[:12]
                out_dir = STUDIO_EXPORT_ROOT / f"{self.project_dir.name}-{slug}"
            else:
                out_dir = self.project_dir
            views_dir = out_dir / "views"
            views_dir.mkdir(parents=True, exist_ok=True)
            typography = load_typography()
            for vname, pv in positioned.items():
                _atomic_write_text(views_dir / f"{vname}.svg", render_view_svg(pv, inline_html=False, typography=typography))
            drawio_path = out_dir / "diagram.drawio"
            preview_path = out_dir / "preview.html"
            _atomic_write_text(drawio_path, export_drawio(positioned))
            _atomic_write_text(preview_path, render_html_preview(bundle, positioned, sysml_text, layout_report=report))
            _atomic_write_text(out_dir / "layout_report.json", json.dumps(report, ensure_ascii=False, indent=2) + "\n")

            return HTTPStatus.OK, {
                "status": "ok",
                "out_dir": str(out_dir),
                "drawio_path": str(drawio_path),
                "preview_path": str(preview_path),
                "all_views_passed": report["all_views_passed"],
            }

    # --- SSE Pub/Sub & Background File Watcher ---

    def subscribe(self) -> queue.Queue[dict[str, Any]]:
        q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=32)
        with self._sub_lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[dict[str, Any]]) -> None:
        with self._sub_lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def _broadcast(self, event_obj: dict[str, Any]) -> None:
        with self._sub_lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(event_obj)
            except queue.Full:
                pass

    def start_watcher(self) -> None:
        if self._watcher_thread is not None and self._watcher_thread.is_alive():
            return
        self._stop_event.clear()

        def _loop() -> None:
            while not self._stop_event.is_set():
                try:
                    fp = self._compute_disk_fingerprint()
                    if fp != self._last_disk_fingerprint:
                        self.refresh(reason="external_file_changed", broadcast=True)
                except Exception:
                    pass
                self._stop_event.wait(self.poll_interval_s)

        self._watcher_thread = threading.Thread(target=_loop, name="v14-studio-watcher", daemon=True)
        self._watcher_thread.start()

    def stop_watcher(self) -> None:
        self._stop_event.set()
        if self._watcher_thread is not None:
            self._watcher_thread.join(timeout=1.0)


def _make_handler(session: StudioSession):
    class StudioHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Silence verbose default stderr access logs during tests / CLI usage
            return

        def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(int(status))
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, status: int, obj: dict[str, Any]) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, "application/json; charset=utf-8", body)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            if not raw:
                return {}
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/" or path == "/index.html":
                html_file = STUDIO_ASSETS_DIR / "studio.html"
                self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", html_file.read_bytes())
                return
            if path == "/assets/studio.css":
                self._send_bytes(HTTPStatus.OK, "text/css; charset=utf-8", (STUDIO_ASSETS_DIR / "studio.css").read_bytes())
                return
            if path == "/assets/studio.js":
                self._send_bytes(HTTPStatus.OK, "application/javascript; charset=utf-8", (STUDIO_ASSETS_DIR / "studio.js").read_bytes())
                return
            if path == "/assets/elk.bundled.js":
                self._send_bytes(
                    HTTPStatus.OK,
                    "application/javascript; charset=utf-8",
                    (STUDIO_ASSETS_DIR / "vendor" / "elk.bundled.js").read_bytes(),
                )
                return
            if path == "/assets/layout_config.json":
                self._send_bytes(
                    HTTPStatus.OK,
                    "application/json; charset=utf-8",
                    (STUDIO_ASSETS_DIR / "layout_config.json").read_bytes(),
                )
                return
            if path == "/api/health":
                self._send_json(HTTPStatus.OK, {
                    "status": "ok",
                    "project_dir": str(session.project_dir),
                    "readonly": session.readonly,
                    "parser_warmup_s": session.parser_warmup_s,
                })
                return
            if path == "/api/state":
                self._send_json(HTTPStatus.OK, session.get_state())
                return
            if path == "/api/events":
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                q = session.subscribe()
                try:
                    hello = json.dumps({"event": "connected", "version_token": session.get_state().get("version_token")})
                    self.wfile.write(f"event: connected\ndata: {hello}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    while not session._stop_event.is_set():
                        try:
                            ev = q.get(timeout=10.0)
                            data = json.dumps(ev, ensure_ascii=False)
                            ev_name = ev.get("event", "model_updated")
                            self.wfile.write(f"event: {ev_name}\ndata: {data}\n\n".encode("utf-8"))
                            self.wfile.flush()
                        except queue.Empty:
                            self.wfile.write(b": heartbeat\n\n")
                            self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    session.unsubscribe(q)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"status": "not_found", "path": path})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            try:
                body = self._read_json_body()
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"status": "error", "message": f"JSON 解析失败：{exc}"})
                return

            if path == "/api/patch":
                status, data = session.patch(
                    body.get("edits") or [],
                    unlock_confirmed=bool(body.get("unlock_confirmed", False)),
                    expected_version=body.get("expected_version"),
                )
                self._send_json(status, data)
                return
            if path == "/api/struct/add-part":
                status, data = session.struct_add_part(body)
                self._send_json(status, data)
                return
            if path == "/api/struct/delete-part":
                status, data = session.struct_delete_part(body)
                self._send_json(status, data)
                return
            if path == "/api/struct/add-port":
                status, data = session.struct_add_port(body)
                self._send_json(status, data)
                return
            if path == "/api/struct/delete-port":
                status, data = session.struct_delete_port(body)
                self._send_json(status, data)
                return
            if path == "/api/struct/add-connection":
                status, data = session.struct_add_connection(body)
                self._send_json(status, data)
                return
            if path == "/api/struct/delete-connection":
                status, data = session.struct_delete_connection(body)
                self._send_json(status, data)
                return
            if path == "/api/struct/add-requirement":
                status, data = session.struct_add_requirement(body)
                self._send_json(status, data)
                return
            if path == "/api/struct/delete-requirement":
                status, data = session.struct_delete_requirement(body)
                self._send_json(status, data)
                return
            if path == "/api/sync":
                status, data = session.sync(
                    confirm_backend_switch=bool(body.get("confirm_backend_switch", False)),
                    rewrite_control=bool(body.get("rewrite_control", False)),
                    expected_version=body.get("expected_version"),
                )
                self._send_json(status, data)
                return
            if path == "/api/confirm":
                status, data = session.confirm(
                    actor=str(body.get("actor") or "user"),
                    note=str(body.get("note") or ""),
                    expected_version=body.get("expected_version"),
                )
                self._send_json(status, data)
                return
            if path == "/api/layout":
                status, data = session.save_layout(str(body.get("view") or ""), body.get("nodes") or {})
                self._send_json(status, data)
                return
            if path == "/api/layout/reset":
                status, data = session.reset_layout(body.get("view"))
                self._send_json(status, data)
                return
            if path == "/api/undo":
                status, data = session.undo(expected_version=body.get("expected_version"))
                self._send_json(status, data)
                return
            if path == "/api/redo":
                status, data = session.redo(expected_version=body.get("expected_version"))
                self._send_json(status, data)
                return
            if path == "/api/restore":
                status, data = session.restore(
                    str(body.get("target") or "last_synced"),
                    expected_version=body.get("expected_version"),
                )
                self._send_json(status, data)
                return
            if path == "/api/export":
                status, data = session.export_artifacts()
                self._send_json(status, data)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"status": "not_found", "path": path})

    return StudioHandler


class StudioServer:
    """Managed resident local HTTP workbench server (supports ephemeral port ``0`` in tests)."""

    def __init__(
        self,
        project_dir: Path | str,
        *,
        host: str = "127.0.0.1",
        port: int = 8765,
        readonly: bool = False,
        poll_interval_s: float = 0.25,
        prewarm: bool = True,
        llm_caller: Any = None,
    ) -> None:
        self.session = StudioSession(
            project_dir,
            readonly=readonly,
            poll_interval_s=poll_interval_s,
            prewarm=prewarm,
            llm_caller=llm_caller,
        )
        self.httpd = ThreadingHTTPServer((host, port), _make_handler(self.session))
        self.httpd.daemon_threads = True
        self.host, self.port = self.httpd.server_address[:2]
        self._server_thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start_background(self) -> None:
        self.session.start_watcher()
        self._server_thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True)
        self._server_thread.start()

    def serve_forever(self) -> None:
        self.session.start_watcher()
        try:
            self.httpd.serve_forever(poll_interval=0.25)
        except KeyboardInterrupt:
            pass
        finally:
            self.close()

    def close(self) -> None:
        self.session.stop_watcher()
        try:
            self.httpd.shutdown()
        except Exception:
            pass
        try:
            self.httpd.server_close()
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="v14 studio",
        description="V14 常驻本地 SysML 工作台服务（零 CDN、离线 ELK、实时监听与受控数值同步）。",
    )
    parser.add_argument("project_dir", help="V14 项目目录（或历史 V13 项目目录，自动只读查看）")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765，0 表示随机空闲端口）")
    parser.add_argument("--readonly", action="store_true", help="强制只读模式")
    parser.add_argument("--open", dest="open_browser", action="store_true", help="启动后自动在默认浏览器中打开工作台")
    args = parser.parse_args(argv)

    print(f"[V14 Studio] 正在预热 sysmlpy 解析器并载入项目：{args.project_dir} ...", flush=True)
    server = StudioServer(args.project_dir, host=args.host, port=args.port, readonly=args.readonly)
    mode_tag = "只读查看模式" if server.session.readonly else "可编辑数值同步模式"
    print(
        f"[V14 Studio] 已就绪（parser 预热 {server.session.parser_warmup_s:.2f}s | {mode_tag}）\n"
        f"[V14 Studio] 请在浏览器打开：{server.url}\n"
        f"[V14 Studio] 按 Ctrl+C 停止服务。",
        flush=True,
    )
    if args.open_browser:
        webbrowser.open(server.url)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
