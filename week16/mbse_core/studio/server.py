"""Domain-agnostic V15 Studio session manager and local HTTP/SSE server.

Design invariants:
- ZERO imports from ``v14_*`` or any concrete domain pack.
- Defaults to ``127.0.0.1`` loopback binding; supports ``port=0`` ephemeral test mode.
- Strict request body size cap (HTTP 413) and strict JSON schema/type validation (HTTP 400).
- Single-writer ``.studio.lock`` using atomic ``O_CREAT | O_EXCL`` (never written in read-only mode).
- SHA-256 optimistic concurrency lock returning HTTP 409 Conflict on stale edits or disk drift.
- In-memory Undo / Redo stack restoring exact previous bytes & SHA-256 atomically.
- ``layout.json`` persistence + reset; ``week14``/``week15`` projects automatically enter forced
  read-only mode with cache/layout/exports redirected to ``week16/results/studio-cache/`` (zero bytes
  written inside historical baseline directories).
"""

from __future__ import annotations

import argparse
import ctypes
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import queue
import re
import select
import socket
import sys
from tempfile import NamedTemporaryFile
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlparse
import uuid
import webbrowser

from mbse_core.runtime.project_store import (
    ProjectPathError,
    ReadonlyLegacyPathError,
    WEEK16_ROOT,
    assert_writable_project_dir,
    is_readonly_legacy_path,
)
from mbse_core.sysml.generic_patcher import GenericPatchEdit
from mbse_core.sysml.parser import SysMLSyntaxError
from packs.protocol import DomainPack

from .adapter import (
    GenericSysmlStudioAdapter,
    SUPPORTED_EXPORT_FORMATS,
    StudioDomainAdapter,
    StudioModelSnapshot,
)

STUDIO_ASSETS_V15_DIR = WEEK16_ROOT / "studio_assets" / "v15"
STUDIO_VENDOR_DIR = WEEK16_ROOT / "studio_assets" / "vendor"
STUDIO_CACHE_ROOT = WEEK16_ROOT / "results" / "studio-cache"
LOCK_FILENAME = ".studio.lock"
LAYOUT_FILENAME = "layout.json"
DEFAULT_MAX_BODY_BYTES = 1 * 1024 * 1024  # 1 MiB
DEFAULT_MAX_HISTORY = 50
DEFAULT_SSE_KEEPALIVE_INTERVAL_S = 15.0
_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9_-]+")
_SAFE_ARTIFACT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_ARTIFACT_CSP = "default-src 'none'; style-src 'unsafe-inline'"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class StudioError(RuntimeError):
    """Base Studio server/session error."""


class StudioLockError(StudioError):
    """Raised when another active writer holds ``.studio.lock``."""


class StudioReadonlyError(StudioError):
    """Raised when a mutating operation is attempted on a read-only session."""


class StudioForbiddenOriginError(StudioError):
    """Raised when a POST request carries a non-loopback ``Origin`` header (HTTP 403)."""


class StudioUnsupportedMediaTypeError(StudioError):
    """Raised when a JSON POST request does not send ``Content-Type: application/json`` (HTTP 415)."""


class StudioBadRequestError(StudioError):
    """Raised on invalid client request parameters or payloads."""


class StudioPayloadTooLargeError(StudioError):
    """Raised when an HTTP request body exceeds ``max_body_bytes``."""


class StudioConflictError(StudioError):
    """Raised on SHA-256 optimistic concurrency conflict (HTTP 409)."""

    def __init__(self, message: str, *, expected_sha256: str, current_sha256: str) -> None:
        super().__init__(message)
        self.expected_sha256 = expected_sha256
        self.current_sha256 = current_sha256


@dataclass(frozen=True)
class _HistoryEntry:
    source_bytes: bytes
    source_sha256: str
    after_sha256: str
    description: str
    timestamp: str


def _is_loopback_origin(origin: str) -> bool:
    raw = str(origin or "").strip()
    if not raw:
        return True
    parsed = urlparse(raw)
    if parsed.scheme != "http":
        return False
    if parsed.hostname not in _LOOPBACK_HOSTS:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if parsed.path not in ("", "/") or parsed.params or parsed.query or parsed.fragment:
        return False
    try:
        _ = parsed.port
    except ValueError:
        return False
    return True


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_pid_alive(pid: int) -> bool:
    """Return True if process *pid* is currently alive (including the current process)."""
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_ACCESS_DENIED = 5
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        open_process = kernel32.OpenProcess
        open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        open_process.restype = ctypes.c_void_p
        get_exit_code = kernel32.GetExitCodeProcess
        get_exit_code.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)]
        get_exit_code.restype = wintypes.BOOL
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [ctypes.c_void_p]
        close_handle.restype = wintypes.BOOL

        handle = open_process(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            err = ctypes.get_last_error()
            return err == ERROR_ACCESS_DENIED
        try:
            exit_code = wintypes.DWORD()
            if get_exit_code(handle, ctypes.byref(exit_code)):
                return int(exit_code.value) == STILL_ACTIVE
            return True
        finally:
            close_handle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    safe_parent = assert_writable_project_dir(path.parent)
    safe_parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(
        mode="wb",
        dir=safe_parent,
        delete=False,
        suffix=".tmp",
    ) as tmp:
        tmp.write(data)
        tmp_path = Path(tmp.name)
    try:
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _atomic_write_bytes(path, raw)


def _compute_cache_dir(project_dir: Path, cache_root: Path) -> Path:
    resolved = str(project_dir.resolve())
    digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:12]
    slug = _SAFE_SLUG_RE.sub("_", project_dir.name).strip("_")[:32] or "project"
    return (cache_root / f"{slug}_{digest}").resolve()


def _validate_layout_nodes_map(raw_nodes: Any) -> dict[str, dict[str, float]]:
    if not isinstance(raw_nodes, dict):
        raise StudioBadRequestError("layout.nodes 必须为 JSON 对象（node_id -> {x, y}）。")
    cleaned: dict[str, dict[str, float]] = {}
    for nid, coord in raw_nodes.items():
        if not isinstance(nid, str) or not nid.strip():
            raise StudioBadRequestError(f"非法的节点 ID：{nid!r}")
        if not isinstance(coord, dict) or "x" not in coord or "y" not in coord:
            raise StudioBadRequestError(f"节点 {nid} 坐标必须包含 x 与 y 数值字段。")
        x_val = coord["x"]
        y_val = coord["y"]
        if isinstance(x_val, bool) or isinstance(y_val, bool):
            raise StudioBadRequestError(f"节点 {nid} 坐标禁止使用布尔值。")
        try:
            fx = float(x_val)
            fy = float(y_val)
        except (TypeError, ValueError) as exc:
            raise StudioBadRequestError(f"节点 {nid} 坐标必须为有限数值。") from exc
        if not (math.isfinite(fx) and math.isfinite(fy)):
            raise StudioBadRequestError(f"节点 {nid} 坐标必须为有限数值（禁止 NaN/Inf）。")
        cleaned[nid] = {"x": round(fx, 2), "y": round(fy, 2)}
    return cleaned


class _SingleWriterLock:
    """Atomic ``O_CREAT | O_EXCL`` single-writer ``.studio.lock`` guard."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self.token = uuid.uuid4().hex
        self._acquired = False

    def acquire(self) -> None:
        assert_writable_project_dir(self.lock_path.parent)
        payload = json.dumps(
            {
                "pid": os.getpid(),
                "token": self.token,
                "created_at": _utc_now(),
            },
            ensure_ascii=False,
            indent=2,
        ).encode("utf-8")

        for attempt in range(2):
            try:
                fd = os.open(
                    str(self.lock_path),
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                )
                try:
                    os.write(fd, payload)
                finally:
                    os.close(fd)
                self._acquired = True
                return
            except FileExistsError:
                existing_pid: int | None = None
                existing_created = ""
                try:
                    info = json.loads(self.lock_path.read_text(encoding="utf-8"))
                    if isinstance(info, dict):
                        raw_pid = info.get("pid")
                        if isinstance(raw_pid, int):
                            existing_pid = raw_pid
                        existing_created = str(info.get("created_at") or "")
                except (OSError, ValueError):
                    existing_pid = None

                if existing_pid is not None and not _is_pid_alive(existing_pid) and attempt == 0:
                    # Stale lock left behind by a dead external process: clean up once and retry
                    try:
                        self.lock_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    continue

                pid_hint = f"PID={existing_pid}" if existing_pid is not None else "未知进程"
                ts_hint = f"，创建于 {existing_created}" if existing_created else ""
                raise StudioLockError(
                    f"项目已被另一 Studio 写者锁定（{self.lock_path.name}，{pid_hint}{ts_hint}）。"
                    "请先关闭已有实例或改用 --readonly 只读打开。"
                )

    def release(self) -> None:
        if not self._acquired:
            return
        self._acquired = False
        try:
            if self.lock_path.is_file():
                info = json.loads(self.lock_path.read_text(encoding="utf-8"))
                if isinstance(info, dict) and info.get("token") == self.token:
                    self.lock_path.unlink(missing_ok=True)
        except (OSError, ValueError):
            pass


class GenericStudioSession:
    """Thread-safe Studio session holding snapshot, locks, Undo/Redo, layout overrides, and SSE subscribers."""

    def __init__(
        self,
        project_dir: Path | str,
        adapter: StudioDomainAdapter | None = None,
        *,
        readonly: bool = False,
        cache_root: Path | None = None,
        max_history: int = DEFAULT_MAX_HISTORY,
    ) -> None:
        self.project_dir = Path(project_dir).resolve()
        if not self.project_dir.is_dir():
            raise FileNotFoundError(f"未找到项目目录：{self.project_dir}")

        self.adapter: StudioDomainAdapter = adapter or GenericSysmlStudioAdapter()
        self._lock = threading.RLock()
        self._sim_lock = threading.Lock()
        self._closed = False
        self._max_history = max(1, int(max_history))

        self.is_legacy_readonly = is_readonly_legacy_path(self.project_dir)
        self.readonly = bool(readonly or self.is_legacy_readonly)
        if self.is_legacy_readonly:
            self.readonly_reason = (
                "检测到历史只读基线目录（week14/week15），已自动强制只读模式；"
                "布局与导出将自动缓存至 week16/results/studio-cache/，原目录零字节写入。"
            )
        elif self.readonly:
            self.readonly_reason = "当前会话以只读模式启动，禁止修改模型或触发仿真。"
        else:
            self.readonly_reason = ""

        self._cache_root = (cache_root or STUDIO_CACHE_ROOT).resolve()
        self._writer_lock: _SingleWriterLock | None = None

        if self.readonly:
            self.cache_dir: Path | None = _compute_cache_dir(self.project_dir, self._cache_root)
            self.layout_path = self.cache_dir / LAYOUT_FILENAME
        else:
            assert_writable_project_dir(self.project_dir)
            self.cache_dir = None
            self.layout_path = self.project_dir / LAYOUT_FILENAME
            self._writer_lock = _SingleWriterLock(self.project_dir / LOCK_FILENAME)
            self._writer_lock.acquire()

        self._undo_stack: list[_HistoryEntry] = []
        self._redo_stack: list[_HistoryEntry] = []
        self._subscribers: list[queue.Queue[dict[str, Any] | None]] = []
        self._layout_overrides: dict[str, Any] = self._read_layout_overrides_from_disk()
        self._snapshot: StudioModelSnapshot

        try:
            self._snapshot = self.adapter.load_snapshot(
                self.project_dir,
                layout_overrides=self._layout_overrides,
                include_eids=True,
            )
        except Exception:
            if self._writer_lock is not None:
                self._writer_lock.release()
            raise

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for q in list(self._subscribers):
                try:
                    q.put_nowait(None)
                except queue.Full:
                    pass
            self._subscribers.clear()
            if self._writer_lock is not None:
                self._writer_lock.release()

    def _read_layout_overrides_from_disk(self) -> dict[str, Any]:
        if not self.layout_path.is_file():
            return {}
        try:
            data = json.loads(self.layout_path.read_text(encoding="utf-8-sig"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _current_disk_sha256(self) -> str:
        return _sha256_bytes(self._snapshot.sysml_path.read_bytes())

    def _check_optimistic_lock(self, expected_sha256: str | None) -> str:
        disk_sha = self._current_disk_sha256()
        if expected_sha256 is not None:
            exp = str(expected_sha256).strip()
            if not exp:
                raise StudioBadRequestError("expected_sha256 若提供则不能为空字符串。")
            if exp != disk_sha:
                raise StudioConflictError(
                    f"模型已发生变化（期望 SHA-256={exp[:12]}，当前磁盘={disk_sha[:12]}），请刷新后重试。",
                    expected_sha256=exp,
                    current_sha256=disk_sha,
                )
        elif disk_sha != self._snapshot.source_sha256:
            raise StudioConflictError(
                f"检测到磁盘 model.sysml 已被外部修改（会话={self._snapshot.source_sha256[:12]}，磁盘={disk_sha[:12]}），请先刷新状态。",
                expected_sha256=self._snapshot.source_sha256,
                current_sha256=disk_sha,
            )
        return disk_sha

    def subscribe(self) -> queue.Queue[dict[str, Any] | None]:
        q: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=64)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[dict[str, Any] | None]) -> None:
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def _broadcast(self, event_name: str, data: dict[str, Any]) -> None:
        frame = {"event": event_name, "data": data}
        dead: list[queue.Queue[dict[str, Any] | None]] = []
        for q in list(self._subscribers):
            try:
                q.put_nowait(frame)
            except queue.Full:
                dead.append(q)
        for q in dead:
            if q in self._subscribers:
                self._subscribers.remove(q)

    @property
    def snapshot(self) -> StudioModelSnapshot:
        with self._lock:
            return self._snapshot

    def reload(self) -> StudioModelSnapshot:
        with self._lock:
            self._layout_overrides = self._read_layout_overrides_from_disk()
            self._snapshot = self.adapter.load_snapshot(
                self.project_dir,
                layout_overrides=self._layout_overrides,
                include_eids=True,
            )
            return self._snapshot

    def get_state_dict(self, *, reload_if_changed: bool = False) -> dict[str, Any]:
        with self._lock:
            if reload_if_changed:
                try:
                    if self._current_disk_sha256() != self._snapshot.source_sha256:
                        self._undo_stack.clear()
                        self._redo_stack.clear()
                        self.reload()
                except OSError:
                    pass

            snap = self._snapshot
            can_undo = bool(not self.readonly and len(self._undo_stack) > 0)
            can_redo = bool(not self.readonly and len(self._redo_stack) > 0)

            caps = dict(snap.capabilities)
            if self.readonly:
                caps["can_patch_scalars"] = False
                caps["can_edit_struct"] = False
                caps["can_simulate"] = False
                caps["has_actions"] = False
            caps["readonly"] = self.readonly
            caps["readonly_reason"] = self.readonly_reason
            caps["can_undo"] = can_undo
            caps["can_redo"] = can_redo

            return {
                "schema": "v15_studio_state_v1",
                "domain": snap.domain,
                "pack_version": snap.pack_version,
                "project_name": self.project_dir.name,
                "package_name": snap.package_name,
                "doc": snap.doc,
                "backend_hint": snap.backend_hint,
                "mode": snap.mode,
                "readonly": self.readonly,
                "is_legacy_readonly": self.is_legacy_readonly,
                "readonly_reason": self.readonly_reason,
                "readonly_non_subset": snap.readonly_non_subset,
                "non_subset_reasons": list(snap.non_subset_reasons),
                "source_sha256": snap.source_sha256,
                "parse_mode": snap.parse_mode,
                "capabilities": caps,
                "history": {
                    "can_undo": can_undo,
                    "can_redo": can_redo,
                    "undo_count": len(self._undo_stack),
                    "redo_count": len(self._redo_stack),
                },
                "validation": {
                    "ok": snap.validation_ok,
                    "errors": snap.validation_errors,
                    "warnings": snap.validation_warnings,
                },
                "views": list(snap.svg_by_view.keys()),
                "svg_by_view": snap.svg_by_view,
                "browser_tree": snap.bundle.browser_view.to_dict() if snap.bundle.browser_view is not None else None,
                "grid_view": snap.bundle.grid_view.to_dict() if snap.bundle.grid_view is not None else None,
                "elements_index": snap.bundle.elements_index,
                "editable_scalars": snap.editable_scalars,
                "source_text": snap.source_text,
                "layout_report": snap.layout_report,
                "layout_overrides": self._layout_overrides,
                "judge_overlay": snap.judge_overlay,
                "judge_stale": bool(snap.judge_stale),
                "eids_summary": snap.eids_summary,
                "studio_actions": [] if self.readonly else list(snap.studio_actions),
                "studio_artifacts": list(snap.studio_artifacts),
            }

    def _run_while_not_simulating(
        self,
        expected_sha256: str | None,
        op_label: str,
        fn: Any,
    ) -> dict[str, Any]:
        with self._lock:
            if self.readonly:
                raise StudioReadonlyError(self.readonly_reason or f"只读模式下禁止{op_label}。")
            pre_sha = self._check_optimistic_lock(expected_sha256)
        if not self._sim_lock.acquire(blocking=False):
            raise StudioConflictError(
                f"仿真正在运行期间禁止{op_label}，请等待仿真完成后重试。",
                expected_sha256=pre_sha,
                current_sha256=pre_sha,
            )
        try:
            with self._lock:
                return fn()
        finally:
            self._sim_lock.release()

    def apply_patch(
        self,
        *,
        edits: list[GenericPatchEdit] | dict[str, Any],
        expected_sha256: str | None = None,
        unlock_confirmed: bool = False,
    ) -> dict[str, Any]:
        return self._run_while_not_simulating(
            expected_sha256,
            "修改标量参数",
            lambda: self._apply_patch_locked(
                edits=edits,
                expected_sha256=expected_sha256,
                unlock_confirmed=unlock_confirmed,
            ),
        )

    def _apply_patch_locked(
        self,
        *,
        edits: list[GenericPatchEdit] | dict[str, Any],
        expected_sha256: str | None = None,
        unlock_confirmed: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            if self.readonly:
                raise StudioReadonlyError(self.readonly_reason or "只读模式下禁止修改标量参数。")

            self._check_optimistic_lock(expected_sha256)
            snap = self._snapshot
            if not snap.capabilities.get("can_patch_scalars", False):
                raise StudioReadonlyError("当前领域或模型模式不支持标量原地编辑（can_patch_scalars=false）。")

            res = self.adapter.patch_scalars(
                snap.source_text,
                edits,
                unlock_confirmed=unlock_confirmed,
            )
            if res.status == "locked_confirmation_required":
                return {
                    "status": "locked_confirmation_required",
                    "written": False,
                    "source_sha256": snap.source_sha256,
                    "locked_items": list(res.locked_items),
                    "message": "包含已标注 @Locked 的受保护参数，需二次确认解锁后方可写回。",
                }
            if res.status != "ok" or res.patched_source is None:
                raise StudioBadRequestError("; ".join(res.errors) or "标量修改失败。")

            new_bytes = res.patched_source.encode("utf-8")
            new_sha = _sha256_bytes(new_bytes)
            old_entry = _HistoryEntry(
                source_bytes=snap.source_bytes,
                source_sha256=snap.source_sha256,
                after_sha256=new_sha,
                description=f"patch {', '.join(item['path'] for item in res.applied)}",
                timestamp=_utc_now(),
            )
            _atomic_write_bytes(snap.sysml_path, new_bytes)

            self._undo_stack.append(old_entry)
            if len(self._undo_stack) > self._max_history:
                self._undo_stack.pop(0)
            self._redo_stack.clear()

            new_snap = self.reload()
            self._broadcast(
                "state_changed",
                {
                    "reason": "patch",
                    "source_sha256": new_snap.source_sha256,
                    "applied_paths": [item["path"] for item in res.applied],
                },
            )
            return {
                "status": "ok",
                "written": True,
                "source_sha256": new_snap.source_sha256,
                "parse_mode": res.parse_mode,
                "applied": list(res.applied),
                "provenance_changes": list(res.provenance_changes),
                "state": self.get_state_dict(),
            }

    def undo(self, *, expected_sha256: str | None = None) -> dict[str, Any]:
        return self._run_while_not_simulating(
            expected_sha256,
            "Undo",
            lambda: self._undo_locked(expected_sha256=expected_sha256),
        )

    def _undo_locked(self, *, expected_sha256: str | None = None) -> dict[str, Any]:
        with self._lock:
            if self.readonly:
                raise StudioReadonlyError(self.readonly_reason or "只读模式下禁止 Undo。")
            disk_sha = self._check_optimistic_lock(expected_sha256)
            if not self._undo_stack:
                raise StudioBadRequestError("当前没有可撤销的历史记录（Undo 栈为空）。")

            top = self._undo_stack[-1]
            if top.after_sha256 and disk_sha != top.after_sha256:
                raise StudioConflictError(
                    f"磁盘 model.sysml 摘要（{disk_sha[:12]}）与撤销栈顶预期状态（{top.after_sha256[:12]}）不一致，"
                    "已阻止撤销以防覆写外部改动。",
                    expected_sha256=top.after_sha256,
                    current_sha256=disk_sha,
                )

            snap = self._snapshot
            prev = self._undo_stack.pop()
            self._redo_stack.append(
                _HistoryEntry(
                    source_bytes=snap.source_bytes,
                    source_sha256=snap.source_sha256,
                    after_sha256=prev.source_sha256,
                    description=prev.description,
                    timestamp=_utc_now(),
                )
            )
            _atomic_write_bytes(snap.sysml_path, prev.source_bytes)
            new_snap = self.reload()
            self._broadcast(
                "state_changed",
                {"reason": "undo", "source_sha256": new_snap.source_sha256},
            )
            return {
                "status": "ok",
                "action": "undo",
                "source_sha256": new_snap.source_sha256,
                "restored_description": prev.description,
                "state": self.get_state_dict(),
            }

    def redo(self, *, expected_sha256: str | None = None) -> dict[str, Any]:
        return self._run_while_not_simulating(
            expected_sha256,
            "Redo",
            lambda: self._redo_locked(expected_sha256=expected_sha256),
        )

    def _redo_locked(self, *, expected_sha256: str | None = None) -> dict[str, Any]:
        with self._lock:
            if self.readonly:
                raise StudioReadonlyError(self.readonly_reason or "只读模式下禁止 Redo。")
            disk_sha = self._check_optimistic_lock(expected_sha256)
            if not self._redo_stack:
                raise StudioBadRequestError("当前没有可重做的历史记录（Redo 栈为空）。")

            top = self._redo_stack[-1]
            if top.after_sha256 and disk_sha != top.after_sha256:
                raise StudioConflictError(
                    f"磁盘 model.sysml 摘要（{disk_sha[:12]}）与重做栈顶预期状态（{top.after_sha256[:12]}）不一致，"
                    "已阻止重做以防覆写外部改动。",
                    expected_sha256=top.after_sha256,
                    current_sha256=disk_sha,
                )

            snap = self._snapshot
            nxt = self._redo_stack.pop()
            self._undo_stack.append(
                _HistoryEntry(
                    source_bytes=snap.source_bytes,
                    source_sha256=snap.source_sha256,
                    after_sha256=nxt.source_sha256,
                    description=nxt.description,
                    timestamp=_utc_now(),
                )
            )
            _atomic_write_bytes(snap.sysml_path, nxt.source_bytes)
            new_snap = self.reload()
            self._broadcast(
                "state_changed",
                {"reason": "redo", "source_sha256": new_snap.source_sha256},
            )
            return {
                "status": "ok",
                "action": "redo",
                "source_sha256": new_snap.source_sha256,
                "restored_description": nxt.description,
                "state": self.get_state_dict(),
            }

    def update_layout(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            merged = dict(self._layout_overrides)
            views_map = dict(merged.get("views") or {}) if isinstance(merged.get("views"), dict) else {}

            if "view" in payload and "nodes" in payload:
                view_name = str(payload["view"] or "").strip()
                if not view_name:
                    raise StudioBadRequestError("layout.view 不能为空。")
                cleaned_nodes = _validate_layout_nodes_map(payload["nodes"])
                cur_view = dict(views_map.get(view_name) or {})
                cur_nodes = dict(cur_view.get("nodes") or {})
                cur_nodes.update(cleaned_nodes)
                cur_view["nodes"] = cur_nodes
                views_map[view_name] = cur_view
            elif "views" in payload and isinstance(payload["views"], dict):
                for view_name, vdata in payload["views"].items():
                    if not isinstance(view_name, str) or not view_name.strip():
                        raise StudioBadRequestError(f"非法的视图名称：{view_name!r}")
                    if not isinstance(vdata, dict):
                        raise StudioBadRequestError(f"views.{view_name} 必须为 JSON 对象。")
                    cleaned_nodes = _validate_layout_nodes_map(vdata.get("nodes", {}))
                    cur_view = dict(views_map.get(view_name) or {})
                    cur_nodes = dict(cur_view.get("nodes") or {})
                    cur_nodes.update(cleaned_nodes)
                    cur_view["nodes"] = cur_nodes
                    views_map[view_name] = cur_view
            else:
                raise StudioBadRequestError("POST /api/layout 须提供 {view, nodes} 或 {views}。")

            new_layout = {
                "schema": "v15_studio_layout_v1",
                "updated_at": _utc_now(),
                "views": views_map,
            }
            _atomic_write_json(self.layout_path, new_layout)
            self._layout_overrides = new_layout
            self._snapshot = self.adapter.load_snapshot(
                self.project_dir,
                layout_overrides=self._layout_overrides,
                include_eids=True,
            )
            self._broadcast(
                "layout_changed",
                {"views": sorted(views_map.keys()), "source_sha256": self._snapshot.source_sha256},
            )
            return {
                "status": "ok",
                "layout_path": str(self.layout_path),
                "cached_in_studio_cache": self.readonly,
                "layout_overrides": self._layout_overrides,
                "state": self.get_state_dict(),
            }

    def reset_layout(self, *, view_name: str | None = None) -> dict[str, Any]:
        with self._lock:
            if view_name:
                views_map = dict(self._layout_overrides.get("views") or {})
                views_map.pop(view_name, None)
                if views_map:
                    new_layout = {
                        "schema": "v15_studio_layout_v1",
                        "updated_at": _utc_now(),
                        "views": views_map,
                    }
                    _atomic_write_json(self.layout_path, new_layout)
                    self._layout_overrides = new_layout
                else:
                    self._layout_overrides = {}
                    if self.layout_path.is_file():
                        assert_writable_project_dir(self.layout_path.parent)
                        self.layout_path.unlink(missing_ok=True)
            else:
                self._layout_overrides = {}
                if self.layout_path.is_file():
                    assert_writable_project_dir(self.layout_path.parent)
                    self.layout_path.unlink(missing_ok=True)

            self._snapshot = self.adapter.load_snapshot(
                self.project_dir,
                layout_overrides=self._layout_overrides,
                include_eids=True,
            )
            self._broadcast(
                "layout_reset",
                {"view": view_name, "source_sha256": self._snapshot.source_sha256},
            )
            return {
                "status": "ok",
                "reset_view": view_name or "ALL",
                "state": self.get_state_dict(),
            }

    def run_eids_check(self, *, write_json: bool = False) -> dict[str, Any]:
        with self._lock:
            snap = self._snapshot
            eids_view, summary = self.adapter.run_eids_check(
                self.project_dir,
                source_text=snap.source_text,
                source_sha256=snap.source_sha256,
            )
            snap.eids_view = eids_view
            snap.eids_summary = summary

            written_path: str | None = None
            if write_json:
                if self.readonly:
                    raise StudioReadonlyError("只读模式下禁止写回 eids_view.json。")
                target = self.project_dir / "eids_view.json"
                _atomic_write_json(target, eids_view.to_dict())
                written_path = str(target)

            self._broadcast(
                "eids_checked",
                {
                    "status": summary.get("status"),
                    "error_count": summary.get("error_count", 0),
                    "warn_count": summary.get("warn_count", 0),
                },
            )
            out = dict(summary)
            out["written_path"] = written_path
            return out

    def execute_action(
        self,
        *,
        action_id: str,
        params: dict[str, Any] | None = None,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        clean_id = str(action_id or "").strip()
        if not clean_id:
            raise StudioBadRequestError("action_id 必须为非空字符串。")
        with self._lock:
            if self.readonly:
                raise StudioReadonlyError(self.readonly_reason or "只读模式下禁止执行受控操作。")
            pre_sha = self._check_optimistic_lock(expected_sha256)

        if not self._sim_lock.acquire(blocking=False):
            raise StudioConflictError(
                "仿真正在运行期间禁止执行受控操作，请等待仿真完成后重试。",
                expected_sha256=pre_sha,
                current_sha256=pre_sha,
            )
        try:
            with self._lock:
                self._check_optimistic_lock(expected_sha256)
                res = self.adapter.execute_action(
                    self.project_dir,
                    clean_id,
                    params=dict(params or {}),
                )
                if res.get("status") == "unsupported":
                    return res
                try:
                    post_sha = self._current_disk_sha256()
                except OSError:
                    post_sha = pre_sha
                if post_sha != pre_sha:
                    self._undo_stack.clear()
                    self._redo_stack.clear()
                new_snap = self.reload()
                self._broadcast(
                    "state_changed",
                    {
                        "reason": "action",
                        "action_id": clean_id,
                        "source_sha256": new_snap.source_sha256,
                    },
                )
                return {
                    "status": res.get("status", "ok"),
                    "action_id": clean_id,
                    "result": res,
                    "source_sha256": new_snap.source_sha256,
                    "state": self.get_state_dict(),
                }
        finally:
            self._sim_lock.release()

    def read_artifact(self, artifact_id: str) -> tuple[bytes, str] | None:
        clean_id = str(artifact_id or "").strip()
        if not clean_id or not _SAFE_ARTIFACT_ID_RE.fullmatch(clean_id):
            raise StudioBadRequestError(f"非法的产物 ID（仅限单段安全标识符）：{artifact_id!r}")
        return self.adapter.read_artifact(self.project_dir, clean_id)

    def run_simulation(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        req_payload = dict(payload or {})
        if "overrides" in req_payload:
            raise StudioBadRequestError("POST /api/simulate 禁止传入 overrides 参数，仿真参数必须源自唯一正本 model.sysml。")
        with self._lock:
            if self.readonly:
                raise StudioReadonlyError(self.readonly_reason or "只读模式下禁止触发仿真。")
            snap = self._snapshot
            if not snap.capabilities.get("can_simulate", False):
                return {
                    "status": "unsupported",
                    "message": f"当前领域（{snap.domain}）未启用在线仿真能力（can_simulate=false）。",
                }
            pre_sha = snap.source_sha256

        if not self._sim_lock.acquire(blocking=False):
            raise StudioConflictError(
                "已有仿真任务正在运行，请等待当前仿真完成后再触发。",
                expected_sha256=pre_sha,
                current_sha256=pre_sha,
            )
        self._broadcast("simulation_started", {"source_sha256": pre_sha})
        try:
            sim_result = self.adapter.run_simulation(self.project_dir, payload=req_payload)
        finally:
            self._sim_lock.release()

        with self._lock:
            if self._closed:
                return {
                    "status": sim_result.get("status", "ok"),
                    "simulation": sim_result,
                }
            if sim_result.get("status") == "CONFIRMATION_REQUIRED":
                self._broadcast(
                    "simulation_confirmation_required",
                    {"source_sha256": self._snapshot.source_sha256},
                )
                return {
                    "status": "CONFIRMATION_REQUIRED",
                    "simulation": sim_result,
                    "confirmation": sim_result.get("details") or sim_result,
                    "state": self.get_state_dict(),
                }
            try:
                if self._current_disk_sha256() != self._snapshot.source_sha256:
                    self._undo_stack.clear()
                    self._redo_stack.clear()
            except OSError:
                pass
            new_snap = self.reload()
            self._broadcast(
                "simulation_finished",
                {
                    "status": sim_result.get("status", "unknown"),
                    "source_sha256": new_snap.source_sha256,
                    "judge_overall": new_snap.judge_overlay.get("overall_status"),
                },
            )
            return {
                "status": sim_result.get("status", "ok"),
                "simulation": sim_result,
                "state": self.get_state_dict(),
            }

    def export_artifacts(
        self,
        *,
        formats: list[str] | tuple[str, ...] | None = None,
        out_dir: str | Path | None = None,
        strict_eids: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            req_formats = list(formats) if formats is not None else ["svg", "drawio", "html", "sqlite"]
            if not isinstance(req_formats, list) or not all(isinstance(f, str) for f in req_formats):
                raise StudioBadRequestError("formats 必须为字符串数组。")
            invalid = [f for f in req_formats if f.strip().lower() not in SUPPORTED_EXPORT_FORMATS]
            if invalid:
                raise StudioBadRequestError(
                    f"不支持的导出格式：{invalid}（仅支持 {sorted(SUPPORTED_EXPORT_FORMATS)}）。"
                )

            allowed_root = self._cache_root if self.readonly else self.project_dir
            if out_dir is not None and str(out_dir).strip():
                raw_out = Path(str(out_dir).strip())
                if ".." in raw_out.parts:
                    raise StudioBadRequestError(f"导出路径禁止包含路径穿越成分：{out_dir!r}")
                if raw_out.is_absolute():
                    target_out = raw_out.resolve()
                else:
                    base_dir = self.cache_dir if (self.readonly and self.cache_dir is not None) else self.project_dir
                    target_out = (base_dir / raw_out).resolve()
                try:
                    target_out = assert_writable_project_dir(target_out, allowed_root=allowed_root)
                except ReadonlyLegacyPathError as exc:
                    raise StudioReadonlyError(str(exc)) from exc
                except ProjectPathError as exc:
                    raise StudioBadRequestError(str(exc)) from exc
            elif self.readonly:
                assert self.cache_dir is not None
                target_out = assert_writable_project_dir(
                    (self.cache_dir / "exports").resolve(),
                    allowed_root=self._cache_root,
                )
            else:
                target_out = assert_writable_project_dir(
                    (self.project_dir / "exports").resolve(),
                    allowed_root=self.project_dir,
                )

            result = self.adapter.export_artifacts(
                self.project_dir,
                self._snapshot,
                target_out,
                formats=req_formats,
                strict_eids=strict_eids,
            )
            result["cached_in_studio_cache"] = bool(
                self.readonly and target_out.is_relative_to(self._cache_root)
            )
            self._broadcast(
                "exported",
                {
                    "status": result.get("status"),
                    "formats": result.get("formats", []),
                },
            )
            return result


class _StudioThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        *,
        session: GenericStudioSession,
        max_body_bytes: int,
        stop_event: threading.Event,
        sse_keepalive_interval_s: float = DEFAULT_SSE_KEEPALIVE_INTERVAL_S,
    ) -> None:
        self.studio_session = session
        self.max_body_bytes = max_body_bytes
        self.stop_event = stop_event
        self.sse_keepalive_interval_s = max(0.05, float(sse_keepalive_interval_s))
        super().__init__(server_address, handler_cls)


def _make_handler() -> type[BaseHTTPRequestHandler]:
    class StudioRequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Silence noisy stderr access logs during interactive and test runs
            return

        @property
        def studio_server(self) -> _StudioThreadingHTTPServer:
            return self.server  # type: ignore[return-value]

        @property
        def session(self) -> GenericStudioSession:
            return self.studio_server.studio_session

        def _send_bytes(
            self,
            status: int,
            data: bytes,
            content_type: str,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, raw, "application/json; charset=utf-8")

        def _check_post_origin(self) -> None:
            origin = (self.headers.get("Origin") or "").strip()
            if origin and not _is_loopback_origin(origin):
                raise StudioForbiddenOriginError(
                    f"拒绝非本地回环 Origin 的 POST 请求：{origin!r}"
                )

        def _read_json_body(self, *, allow_empty: bool = False) -> dict[str, Any]:
            raw_ctype = (self.headers.get("Content-Type") or "").strip()
            media_type = raw_ctype.split(";", 1)[0].strip().lower() if raw_ctype else ""

            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                if raw_ctype and media_type != "application/json":
                    raise StudioUnsupportedMediaTypeError(
                        f"POST JSON 接口要求 Content-Type: application/json（收到：{raw_ctype!r}）。"
                    )
                if allow_empty:
                    return {}
                raise StudioBadRequestError("缺少必需的 Content-Length 请求头。")
            try:
                content_len = int(raw_len.strip())
            except ValueError as exc:
                raise StudioBadRequestError(f"非法的 Content-Length：{raw_len!r}") from exc
            if content_len < 0:
                raise StudioBadRequestError(f"Content-Length 不能为负数：{content_len}")
            if content_len > 0 or raw_ctype:
                if media_type != "application/json":
                    raise StudioUnsupportedMediaTypeError(
                        f"带请求体的 POST 必须携带 Content-Type: application/json（收到：{raw_ctype or '缺失'!r}）。"
                    )
            max_bytes = self.studio_server.max_body_bytes
            if content_len > max_bytes:
                raise StudioPayloadTooLargeError(
                    f"请求体大小 {content_len} 字节超过上限 {max_bytes} 字节。"
                )
            if content_len == 0:
                if allow_empty:
                    return {}
                raise StudioBadRequestError("请求体不能为空，需要 JSON 对象。")

            body = self.rfile.read(content_len)
            if len(body) > max_bytes:
                raise StudioPayloadTooLargeError(
                    f"实际请求体大小超过上限 {max_bytes} 字节。"
                )
            try:
                text = body.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise StudioBadRequestError(f"请求体必须为有效 UTF-8 编码：{exc}") from exc
            try:
                parsed = json.loads(text)
            except ValueError as exc:
                raise StudioBadRequestError(f"请求体 JSON 解析失败：{exc}") from exc
            if not isinstance(parsed, dict):
                raise StudioBadRequestError("请求体顶层必须为 JSON 对象（{...}）。")
            return parsed

        def _serve_static(self, rel_path: str) -> None:
            static_routes: dict[str, tuple[Path, str]] = {
                "/": (STUDIO_ASSETS_V15_DIR / "index.html", "text/html; charset=utf-8"),
                "/index.html": (STUDIO_ASSETS_V15_DIR / "index.html", "text/html; charset=utf-8"),
                "/app.js": (STUDIO_ASSETS_V15_DIR / "app.js", "application/javascript; charset=utf-8"),
                "/style.css": (STUDIO_ASSETS_V15_DIR / "style.css", "text/css; charset=utf-8"),
                "/vendor/elk.bundled.js": (
                    STUDIO_VENDOR_DIR / "elk.bundled.js",
                    "application/javascript; charset=utf-8",
                ),
            }
            entry = static_routes.get(rel_path)
            if entry is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"status": "error", "error": f"未找到资源：{rel_path}"})
                return
            file_path, ctype = entry
            if not file_path.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"status": "error", "error": f"静态资源缺失：{file_path.name}"})
                return
            self._send_bytes(HTTPStatus.OK, file_path.read_bytes(), ctype)

        def _handle_sse(self) -> None:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()

            sub_q = self.session.subscribe()
            keepalive_interval = self.studio_server.sse_keepalive_interval_s
            try:
                snap = self.session.snapshot
                init_payload = json.dumps(
                    {
                        "domain": snap.domain,
                        "package_name": snap.package_name,
                        "source_sha256": snap.source_sha256,
                        "readonly": self.session.readonly,
                    },
                    ensure_ascii=False,
                )
                self.wfile.write(f"event: connected\ndata: {init_payload}\n\n".encode("utf-8"))
                self.wfile.flush()
                last_write = time.monotonic()

                while not self.studio_server.stop_event.is_set():
                    try:
                        msg = sub_q.get(timeout=min(0.25, keepalive_interval))
                    except queue.Empty:
                        # Fast EOF check: if the peer already sent TCP FIN, exit cleanly without waiting
                        try:
                            readable, _, _ = select.select([self.connection], [], [], 0.0)
                            if readable:
                                peek = self.connection.recv(1, socket.MSG_PEEK)
                                if not peek:
                                    break
                        except OSError:
                            break
                        if time.monotonic() - last_write >= keepalive_interval:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                            last_write = time.monotonic()
                        continue
                    if msg is None:
                        break
                    ev = str(msg.get("event") or "message")
                    data_str = json.dumps(msg.get("data") or {}, ensure_ascii=False)
                    self.wfile.write(f"event: {ev}\ndata: {data_str}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    last_write = time.monotonic()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                self.close_connection = True
                self.session.unsubscribe(sub_q)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)

            try:
                if path == "/api/health":
                    snap = self.session.snapshot
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "status": "ok",
                            "domain": snap.domain,
                            "readonly": self.session.readonly,
                            "source_sha256": snap.source_sha256,
                        },
                    )
                    return
                if path == "/api/state":
                    reload_flag = query.get("reload", ["0"])[0] in ("1", "true", "yes")
                    self._send_json(
                        HTTPStatus.OK,
                        self.session.get_state_dict(reload_if_changed=reload_flag),
                    )
                    return
                if path == "/api/events":
                    self._handle_sse()
                    return
                if path == "/api/eids/check":
                    self._send_json(HTTPStatus.OK, self.session.run_eids_check(write_json=False))
                    return
                if path.startswith("/api/artifact/"):
                    raw_id = path[len("/api/artifact/"):]
                    if not raw_id or "/" in raw_id or "\\" in raw_id or ".." in raw_id or not _SAFE_ARTIFACT_ID_RE.fullmatch(raw_id):
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"status": "error", "code": "bad_request", "error": f"非法的产物 ID：{raw_id!r}"},
                        )
                        return
                    art = self.session.read_artifact(raw_id)
                    if art is None:
                        self._send_json(
                            HTTPStatus.NOT_FOUND,
                            {"status": "error", "code": "not_found", "error": f"未找到白名单产物：{raw_id}"},
                        )
                        return
                    data_bytes, mime_type = art
                    self._send_bytes(
                        HTTPStatus.OK,
                        data_bytes,
                        mime_type,
                        extra_headers={"Content-Security-Policy": _ARTIFACT_CSP},
                    )
                    return
                self._serve_static(path)
            except Exception as exc:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"status": "error", "error": str(exc)},
                )

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            try:
                self._check_post_origin()
                if path == "/api/patch":
                    body = self._read_json_body(allow_empty=False)
                    raw_edits = body.get("edits")
                    if isinstance(raw_edits, list):
                        edits: list[GenericPatchEdit] | dict[str, Any] = []
                        for idx, item in enumerate(raw_edits):
                            if not isinstance(item, dict) or "path" not in item or "new_value" not in item:
                                raise StudioBadRequestError(
                                    f"edits[{idx}] 必须为包含 path 与 new_value 的对象。"
                                )
                            if not isinstance(item["path"], str) or not item["path"].strip():
                                raise StudioBadRequestError(f"edits[{idx}].path 必须为非空字符串。")
                            edits.append(
                                GenericPatchEdit(path=item["path"].strip(), new_value=item["new_value"])
                            )
                    elif isinstance(raw_edits, dict):
                        edits = dict(raw_edits)
                    else:
                        raise StudioBadRequestError("POST /api/patch 必须提供 edits（数组或键值对象）。")

                    exp_sha = body.get("expected_sha256")
                    if exp_sha is not None and not isinstance(exp_sha, str):
                        raise StudioBadRequestError("expected_sha256 必须为字符串。")
                    unlock_raw = body.get("unlock_confirmed", False)
                    if not isinstance(unlock_raw, bool):
                        raise StudioBadRequestError("unlock_confirmed 必须为布尔值。")

                    result = self.session.apply_patch(
                        edits=edits,
                        expected_sha256=exp_sha,
                        unlock_confirmed=unlock_raw,
                    )
                    self._send_json(HTTPStatus.OK, result)
                    return

                if path == "/api/action":
                    body = self._read_json_body(allow_empty=False)
                    raw_aid = body.get("action_id")
                    if not isinstance(raw_aid, str) or not raw_aid.strip():
                        raise StudioBadRequestError("POST /api/action 必须提供非空字符串 action_id。")
                    raw_params = body.get("params")
                    if raw_params is not None and not isinstance(raw_params, dict):
                        raise StudioBadRequestError("params 必须为 JSON 对象或 null。")
                    exp_sha = body.get("expected_sha256")
                    if exp_sha is not None and not isinstance(exp_sha, str):
                        raise StudioBadRequestError("expected_sha256 必须为字符串或 null。")
                    result = self.session.execute_action(
                        action_id=raw_aid.strip(),
                        params=raw_params,
                        expected_sha256=exp_sha,
                    )
                    code = HTTPStatus.NOT_IMPLEMENTED if result.get("status") == "unsupported" else HTTPStatus.OK
                    self._send_json(code, result)
                    return

                if path == "/api/simulate":
                    body = self._read_json_body(allow_empty=True)
                    result = self.session.run_simulation(body)
                    code = HTTPStatus.NOT_IMPLEMENTED if result.get("status") == "unsupported" else HTTPStatus.OK
                    self._send_json(code, result)
                    return

                if path == "/api/eids/check":
                    body = self._read_json_body(allow_empty=True)
                    write_json = body.get("write_json", False)
                    if not isinstance(write_json, bool):
                        raise StudioBadRequestError("write_json 必须为布尔值。")
                    self._send_json(HTTPStatus.OK, self.session.run_eids_check(write_json=write_json))
                    return

                if path == "/api/export":
                    body = self._read_json_body(allow_empty=True)
                    formats = body.get("formats")
                    out_dir = body.get("out_dir")
                    strict_eids = body.get("strict_eids", False)
                    if not isinstance(strict_eids, bool):
                        raise StudioBadRequestError("strict_eids 必须为布尔值。")
                    if out_dir is not None and not isinstance(out_dir, str):
                        raise StudioBadRequestError("out_dir 必须为字符串路径或 null。")
                    result = self.session.export_artifacts(
                        formats=formats,
                        out_dir=out_dir,
                        strict_eids=strict_eids,
                    )
                    code = HTTPStatus.UNPROCESSABLE_ENTITY if result.get("status") == "eids_blocked" else HTTPStatus.OK
                    self._send_json(code, result)
                    return

                if path == "/api/layout":
                    body = self._read_json_body(allow_empty=False)
                    self._send_json(HTTPStatus.OK, self.session.update_layout(body))
                    return

                if path == "/api/layout/reset":
                    body = self._read_json_body(allow_empty=True)
                    vname = body.get("view")
                    if vname is not None and not isinstance(vname, str):
                        raise StudioBadRequestError("view 必须为字符串或 null。")
                    self._send_json(HTTPStatus.OK, self.session.reset_layout(view_name=vname))
                    return

                if path == "/api/undo":
                    body = self._read_json_body(allow_empty=True)
                    exp_sha = body.get("expected_sha256")
                    if exp_sha is not None and not isinstance(exp_sha, str):
                        raise StudioBadRequestError("expected_sha256 必须为字符串。")
                    self._send_json(HTTPStatus.OK, self.session.undo(expected_sha256=exp_sha))
                    return

                if path == "/api/redo":
                    body = self._read_json_body(allow_empty=True)
                    exp_sha = body.get("expected_sha256")
                    if exp_sha is not None and not isinstance(exp_sha, str):
                        raise StudioBadRequestError("expected_sha256 必须为字符串。")
                    self._send_json(HTTPStatus.OK, self.session.redo(expected_sha256=exp_sha))
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"status": "error", "error": f"未知接口：{path}"})

            except StudioForbiddenOriginError as exc:
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"status": "error", "code": "forbidden_origin", "error": str(exc)},
                )
            except StudioUnsupportedMediaTypeError as exc:
                self._send_json(
                    HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                    {"status": "error", "code": "unsupported_media_type", "error": str(exc)},
                )
            except StudioPayloadTooLargeError as exc:
                self._send_json(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    {
                        "status": "error",
                        "code": "payload_too_large",
                        "max_body_bytes": self.studio_server.max_body_bytes,
                        "error": str(exc),
                    },
                )
            except StudioBadRequestError as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"status": "error", "code": "bad_request", "error": str(exc)},
                )
            except StudioConflictError as exc:
                self._send_json(
                    HTTPStatus.CONFLICT,
                    {
                        "status": "conflict",
                        "code": "sha256_conflict",
                        "expected_sha256": exc.expected_sha256,
                        "current_sha256": exc.current_sha256,
                        "error": str(exc),
                    },
                )
            except StudioReadonlyError as exc:
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"status": "readonly", "code": "readonly", "error": str(exc)},
                )
            except (SysMLSyntaxError, ValueError) as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"status": "error", "code": "validation_error", "error": str(exc)},
                )
            except Exception as exc:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"status": "error", "code": "internal_error", "error": str(exc)},
                )

    return StudioRequestHandler


class GenericStudioServer:
    """Managed local HTTP/SSE server wrapping a ``GenericStudioSession``."""

    def __init__(
        self,
        project_dir: Path | str,
        adapter: StudioDomainAdapter | None = None,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        readonly: bool = False,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
        cache_root: Path | None = None,
        sse_keepalive_interval_s: float = DEFAULT_SSE_KEEPALIVE_INTERVAL_S,
    ) -> None:
        self._host = str(host or "127.0.0.1").strip()
        self._requested_port = int(port)
        self._max_body_bytes = int(max_body_bytes)
        self._stop_event = threading.Event()
        self.session = GenericStudioSession(
            project_dir,
            adapter=adapter,
            readonly=readonly,
            cache_root=cache_root,
        )
        try:
            self._httpd = _StudioThreadingHTTPServer(
                (self._host, self._requested_port),
                _make_handler(),
                session=self.session,
                max_body_bytes=self._max_body_bytes,
                stop_event=self._stop_event,
                sse_keepalive_interval_s=sse_keepalive_interval_s,
            )
        except Exception:
            self.session.close()
            raise
        self._thread: threading.Thread | None = None

    @property
    def host(self) -> str:
        return str(self._httpd.server_address[0])

    @property
    def port(self) -> int:
        return int(self._httpd.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self, *, background: bool = True) -> GenericStudioServer:
        if background:
            if self._thread is not None and self._thread.is_alive():
                return self
            self._thread = threading.Thread(
                target=self._httpd.serve_forever,
                kwargs={"poll_interval": 0.1},
                name=f"v15-studio-{self.port}",
                daemon=True,
            )
            self._thread.start()
        else:
            self._httpd.serve_forever(poll_interval=0.2)
        return self

    def serve_forever(self) -> None:
        self.start(background=False)

    def stop(self) -> None:
        self._stop_event.set()
        # Wake any active SSE streams before calling httpd.shutdown()
        self.session.close()
        try:
            self._httpd.shutdown()
        except Exception:
            pass
        try:
            self._httpd.server_close()
        except Exception:
            pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)

    def close(self) -> None:
        self.stop()

    def __enter__(self) -> GenericStudioServer:
        return self.start(background=True)

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()


def run_generic_studio_cli(
    argv: list[str],
    *,
    project_dir: Path,
    pack: DomainPack | None = None,
    adapter: StudioDomainAdapter | None = None,
    force_readonly: bool = False,
) -> int:
    """CLI entrypoint invoked by ``v15 studio`` for ``studio_backend='mbse_core'`` domains."""
    parser = argparse.ArgumentParser(
        prog="v15 studio",
        description="启动 V15 能力驱动型多领域离线 Studio 工作台。",
    )
    parser.add_argument("project", nargs="?", help="项目名或项目目录")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8766, help="监听端口（默认 8766，传 0 自动分配）")
    parser.add_argument("--readonly", action="store_true", help="以只读模式打开")
    parser.add_argument("--open", dest="open_browser", action="store_true", help="启动后自动打开浏览器")
    parser.add_argument("--no-browser", dest="no_browser", action="store_true", help="启动后不自动打开浏览器")
    args = parser.parse_args(argv)

    eff_readonly = bool(args.readonly or force_readonly or is_readonly_legacy_path(project_dir))
    eff_adapter = adapter or GenericSysmlStudioAdapter(pack=pack)

    try:
        server = GenericStudioServer(
            project_dir,
            adapter=eff_adapter,
            host=args.host,
            port=args.port,
            readonly=eff_readonly,
        )
    except (FileNotFoundError, StudioLockError, ProjectPathError, ReadonlyLegacyPathError, SysMLSyntaxError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1

    if server.session.is_legacy_readonly:
        print(f"[只读保护] {server.session.readonly_reason}")
    elif server.session.readonly:
        print("[只读模式] 已启用只读浏览，禁止写回模型与仿真。")

    snap = server.session.snapshot
    print(
        f"[V15 Studio] 领域={snap.domain} · 包={snap.package_name} · "
        f"视图={', '.join(snap.capabilities.get('studio_views', []))}"
    )
    print(f"[V15 Studio] 服务已就绪：{server.base_url} （按 Ctrl+C 停止）")

    if args.open_browser and not args.no_browser:
        try:
            webbrowser.open(server.base_url)
        except Exception:
            pass

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[V15 Studio] 正在停止服务并释放会话锁...")
    finally:
        server.stop()
    return 0


__all__ = [
    "DEFAULT_MAX_BODY_BYTES",
    "DEFAULT_MAX_HISTORY",
    "GenericStudioServer",
    "GenericStudioSession",
    "LAYOUT_FILENAME",
    "LOCK_FILENAME",
    "STUDIO_ASSETS_V15_DIR",
    "STUDIO_CACHE_ROOT",
    "StudioBadRequestError",
    "StudioConflictError",
    "StudioError",
    "StudioLockError",
    "StudioPayloadTooLargeError",
    "StudioReadonlyError",
    "run_generic_studio_cli",
]
