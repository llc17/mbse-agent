"""V15 ``project.json`` project identity store, legacy fallback, and path safety guards.

Design invariants:
- Pure standard-library implementation; ZERO imports from ``v14_*`` or any domain pack.
- Enforces hard security boundaries:
  1. Rejects path traversal (``..`` / separators / drive prefixes / reserved Windows names);
  2. Rejects symlinks on project directories, ancestors under ``projects/``, and ``project.json``;
  3. Blocks ALL writes into read-only historical baseline directories (``week14`` and ``week15``).
- Provides read-only fallback inference (``domain="stair_climber"``, ``inferred=True``) for
  historical V14/V13 stair-climber projects that do not carry a ``project.json`` file, writing
  ZERO bytes during inference.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import ntpath
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from typing import Any

WEEK16_ROOT = Path(__file__).resolve().parents[2]
PROJECTS_ROOT = WEEK16_ROOT / "projects"
PROJECT_MANIFEST_FILENAME = "project.json"
PROJECT_SCHEMA_VERSION = "v15.project.v1"
LEGACY_STAIR_CLIMBER_DOMAIN = "stair_climber"
READONLY_LEGACY_DIRS = frozenset({"week14", "week15"})

# Strong stair-climber-specific legacy markers only (generic model.sysml / manifest.json / judge.json excluded
# so multi-domain projects missing project.json are never silently misrouted to stair_climber).
_LEGACY_STAIR_CLIMBER_FILE_MARKERS = (
    "spec_audit.json",
    "规格填写.xlsx",
    "确认设计.json",
    "confirm_receipt.json",
)
_LEGACY_STAIR_CLIMBER_DIR_MARKERS = (
    "读表记录",
    "设计审阅",
    "执行授权",
)
_LEGACY_STAIR_CLIMBER_SYSML_RE = re.compile(r"\b(?:V13Planar|V13MultiBody|Chassis)\b")


class ProjectPathError(ValueError):
    """Raised when a project name or path violates path/symlink boundaries."""


class ReadonlyLegacyPathError(PermissionError):
    """Raised when a write operation targets read-only ``week14`` or ``week15``."""


class ProjectIdentityError(ValueError):
    """Raised when ``project.json`` is missing/corrupt and cannot be inferred safely."""


@dataclass(frozen=True)
class ProjectManifest:
    """Identity card stored at ``<project_dir>/project.json``."""

    schema_version: str
    domain: str
    pack_version: str
    created_at: str
    project_name: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    inferred: bool = False
    source_path: Path | None = None

    def to_disk_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "domain": self.domain,
            "pack_version": self.pack_version,
            "created_at": self.created_at,
        }
        if self.project_name:
            payload["project_name"] = self.project_name
        if self.metadata:
            payload["metadata"] = dict(self.metadata)
        return payload

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if self.source_path is not None:
            data["source_path"] = str(self.source_path)
        return data


def _is_symlink_or_junction(path: Path) -> bool:
    """Return True if *path* is a symlink or a Windows NTFS directory junction."""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    is_junc = getattr(path, "is_junction", None)
    if callable(is_junc):
        try:
            if is_junc():
                return True
        except OSError:
            return True
    return False


def _has_symlink_component(path: Path, *, stop_at: Path | None = None) -> bool:
    """Check whether *path* itself or any existing parent down to *stop_at* is a symlink or junction."""
    cur = path
    stop_resolved = stop_at.resolve() if stop_at is not None and stop_at.exists() else None
    visited: set[str] = set()
    while True:
        key = os.path.normcase(str(cur))
        if key in visited:
            break
        visited.add(key)
        if _is_symlink_or_junction(cur):
            return True
        if stop_resolved is not None:
            try:
                if cur.exists() and cur.resolve() == stop_resolved:
                    break
            except OSError:
                pass
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return False


def is_readonly_legacy_path(path: Path | str) -> bool:
    """Return True if *path* (raw or resolved) lies inside read-only ``week14`` or ``week15``."""
    raw = Path(path)
    raw_parts = [p.lower() for p in raw.parts]
    if any(part in READONLY_LEGACY_DIRS for part in raw_parts):
        return True
    try:
        resolved_parts = [p.lower() for p in raw.resolve().parts]
    except OSError:
        resolved_parts = []
    return any(part in READONLY_LEGACY_DIRS for part in resolved_parts)


def validate_project_name(name: str) -> str:
    """Validate a bare project folder name, rejecting traversal, separators, trailing dots, and reserved names."""
    if not isinstance(name, str):
        raise ProjectPathError("项目名称必须是字符串。")
    if (
        not name
        or name != name.strip()
        or name in {".", ".."}
        or name.endswith(".")
        or "/" in name
        or "\\" in name
        or ":" in name
        or any(ord(ch) < 32 for ch in name)
        or ntpath.isreserved(name)
    ):
        raise ProjectPathError(f"非法项目名称（禁止路径穿越、分隔符、尾随点号或保留名）：{name!r}")
    return name


def assert_writable_project_dir(
    project_dir: Path | str,
    *,
    allowed_root: Path | None = None,
) -> Path:
    """Ensure *project_dir* is safe to write: not symlinked/junctioned, not in ``week14``/``week15``."""
    raw = Path(project_dir)
    if is_readonly_legacy_path(raw):
        raise ReadonlyLegacyPathError(
            f"禁止向只读历史基线目录（week14/week15）写入：{raw}"
        )
    if _is_symlink_or_junction(raw) or _has_symlink_component(raw, stop_at=allowed_root):
        raise ProjectPathError(f"拒绝写入符号链接或目录联接路径：{raw}")
    resolved = raw.resolve()
    if is_readonly_legacy_path(resolved):
        raise ReadonlyLegacyPathError(
            f"解析后的目标路径位于只读历史基线目录（week14/week15），禁止写入：{resolved}"
        )
    if allowed_root is not None:
        root_resolved = allowed_root.resolve()
        if not resolved.is_relative_to(root_resolved) or resolved == root_resolved:
            raise ProjectPathError(
                f"项目路径越界，必须位于允许的目录内（{root_resolved}）：{resolved}"
            )
    return resolved


def resolve_project_path(
    name_or_path: str | Path,
    *,
    projects_root: Path | None = None,
    must_be_writable: bool = False,
    allow_explicit_path: bool = True,
) -> Path:
    """Resolve a project name (under ``week16/projects/``) or explicit path with safety checks."""
    base_projects = (projects_root or PROJECTS_ROOT).resolve()
    if isinstance(name_or_path, Path):
        raw_str = str(name_or_path)
    else:
        raw_str = str(name_or_path).strip()
    if not raw_str:
        raise ProjectPathError("项目名称或目录路径不能为空。")

    has_path_syntax = (
        "/" in raw_str
        or "\\" in raw_str
        or ":" in raw_str
        or raw_str in {".", ".."}
    )
    if has_path_syntax:
        if not allow_explicit_path:
            raise ProjectPathError(f"项目名不能包含路径分隔符或盘符：{raw_str!r}")
        candidate = Path(raw_str)
        if ".." in candidate.parts or raw_str in {".", ".."}:
            raise ProjectPathError(f"拒绝含路径穿越成分的项目路径：{raw_str!r}")
        if candidate.drive and not candidate.is_absolute():
            raise ProjectPathError(f"拒绝盘符相对路径：{raw_str!r}")
        if _is_symlink_or_junction(candidate):
            raise ProjectPathError(f"拒绝访问符号链接或目录联接项目路径：{candidate}")
        if must_be_writable:
            return assert_writable_project_dir(candidate)
        return candidate.resolve()

    clean_name = validate_project_name(raw_str)
    candidate = base_projects / clean_name
    if _is_symlink_or_junction(candidate):
        raise ProjectPathError(f"拒绝访问符号链接或目录联接项目目录：{candidate}")
    resolved = candidate.resolve()
    if resolved.parent != base_projects:
        raise ProjectPathError(f"项目路径发生目录穿越：{raw_str!r}")
    if must_be_writable:
        return assert_writable_project_dir(candidate, allowed_root=base_projects)
    return resolved


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    with NamedTemporaryFile(
        "w",
        encoding="utf-8",
        newline="\n",
        dir=path.parent,
        delete=False,
        suffix=".tmp",
    ) as tmp:
        tmp.write(text)
        tmp_path = Path(tmp.name)
    try:
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def write_project_manifest(
    project_dir: Path | str,
    *,
    domain: str,
    pack_version: str,
    schema_version: str = PROJECT_SCHEMA_VERSION,
    created_at: str | None = None,
    metadata: dict[str, Any] | None = None,
    overwrite: bool = False,
) -> ProjectManifest:
    """Atomically write ``<project_dir>/project.json`` after enforcing write & symlink guards."""
    domain_clean = str(domain).strip()
    version_clean = str(pack_version).strip()
    if not domain_clean:
        raise ProjectIdentityError("domain 不能为空。")
    if not version_clean:
        raise ProjectIdentityError("pack_version 不能为空。")

    safe_dir = assert_writable_project_dir(project_dir)
    if not safe_dir.exists():
        safe_dir.mkdir(parents=True, exist_ok=True)
    if not safe_dir.is_dir():
        raise ProjectPathError(f"目标路径不是目录：{safe_dir}")

    manifest_path = safe_dir / PROJECT_MANIFEST_FILENAME
    if _is_symlink_or_junction(manifest_path):
        raise ProjectPathError(f"拒绝覆盖符号链接文件：{manifest_path}")
    if manifest_path.exists() and not overwrite:
        raise FileExistsError(f"项目身份证已存在（若需覆写请传 overwrite=True）：{manifest_path}")

    stamp = created_at or datetime.now(timezone.utc).isoformat()
    manifest = ProjectManifest(
        schema_version=schema_version,
        domain=domain_clean,
        pack_version=version_clean,
        created_at=stamp,
        project_name=safe_dir.name,
        metadata=dict(metadata or {}),
        inferred=False,
        source_path=manifest_path,
    )
    _atomic_write_json(manifest_path, manifest.to_disk_dict())
    return manifest


def _looks_like_legacy_stair_climber(project_dir: Path) -> bool:
    for fname in _LEGACY_STAIR_CLIMBER_FILE_MARKERS:
        if (project_dir / fname).is_file():
            return True
    for dname in _LEGACY_STAIR_CLIMBER_DIR_MARKERS:
        if (project_dir / dname).is_dir():
            return True
    sysml_path = project_dir / "model.sysml"
    if sysml_path.is_file() and not _is_symlink_or_junction(sysml_path):
        try:
            text = sysml_path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            return False
        if _LEGACY_STAIR_CLIMBER_SYSML_RE.search(text):
            return True
    return False


def read_project_manifest(
    project_dir: Path | str,
    *,
    allow_legacy_fallback: bool = True,
) -> ProjectManifest:
    """Read ``project.json`` or perform read-only fallback inference for historical V14 projects.

    NEVER writes any file to *project_dir*.
    """
    raw_dir = Path(project_dir)
    if _is_symlink_or_junction(raw_dir):
        raise ProjectPathError(f"拒绝读取符号链接或目录联接项目目录：{raw_dir}")
    if not raw_dir.is_dir():
        raise FileNotFoundError(f"未找到项目目录：{raw_dir}")

    manifest_path = raw_dir / PROJECT_MANIFEST_FILENAME
    if _is_symlink_or_junction(manifest_path):
        raise ProjectPathError(f"拒绝读取符号链接身份证文件：{manifest_path}")

    if manifest_path.is_file():
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise ProjectIdentityError(f"无法解析 {manifest_path}：{exc}") from exc
        if not isinstance(data, dict):
            raise ProjectIdentityError(f"项目身份证格式无效（须为 JSON 对象）：{manifest_path}")
        missing = [
            key
            for key in ("schema_version", "domain", "pack_version", "created_at")
            if not isinstance(data.get(key), str) or not str(data.get(key)).strip()
        ]
        if missing:
            raise ProjectIdentityError(
                f"项目身份证缺少必需字段 {missing}：{manifest_path}"
            )
        meta = data.get("metadata")
        return ProjectManifest(
            schema_version=str(data["schema_version"]).strip(),
            domain=str(data["domain"]).strip(),
            pack_version=str(data["pack_version"]).strip(),
            created_at=str(data["created_at"]).strip(),
            project_name=str(data.get("project_name") or raw_dir.name),
            metadata=dict(meta) if isinstance(meta, dict) else {},
            inferred=False,
            source_path=manifest_path.resolve(),
        )

    if allow_legacy_fallback and _looks_like_legacy_stair_climber(raw_dir):
        return ProjectManifest(
            schema_version="legacy-v14-inferred",
            domain=LEGACY_STAIR_CLIMBER_DOMAIN,
            pack_version="legacy",
            created_at="",
            project_name=raw_dir.name,
            metadata={"readonly_fallback": True},
            inferred=True,
            source_path=None,
        )

    raise ProjectIdentityError(
        f"项目目录缺少 {PROJECT_MANIFEST_FILENAME} 且未识别到历史 V14 爬楼车项目标记：{raw_dir}"
    )


def list_projects_with_identity(
    projects_root: Path | None = None,
) -> list[dict[str, Any]]:
    """List projects under *projects_root* with their detected domain identity (read-only)."""
    root = (projects_root or PROJECTS_ROOT).resolve()
    if not root.is_dir():
        return []
    entries: list[dict[str, Any]] = []
    for child in sorted(root.iterdir(), key=lambda p: p.name.lower()):
        if not child.is_dir() or _is_symlink_or_junction(child):
            continue
        item: dict[str, Any] = {
            "name": child.name,
            "path": str(child),
            "has_project_json": (child / PROJECT_MANIFEST_FILENAME).is_file(),
            "domain": None,
            "pack_version": None,
            "inferred": False,
            "error": None,
        }
        try:
            manifest = read_project_manifest(child, allow_legacy_fallback=True)
            item["domain"] = manifest.domain
            item["pack_version"] = manifest.pack_version
            item["inferred"] = manifest.inferred
        except Exception as exc:
            item["error"] = str(exc)
        entries.append(item)
    return entries
