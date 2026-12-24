"""Immutable ``versions/vN/`` snapshot manager and canonical ``model.sysml`` kit/rotor switching.

Single-source-of-truth invariant:
- ``switch_kit`` and ``switch_rotor_config`` read mission parameters, redlines, AND unchanged
  single-unit overrides EXCLUSIVELY from canonical ``model.sysml`` (never from a second runtime
  store such as ``ids_overrides.json``).
- Overrides on units whose hardware model changed are dropped explicitly and logged in
  ``versions/vN/version_meta.json``.
- ``project.json.metadata["current_version"]`` tracks the active version ID.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import shutil
from typing import Any

from mbse_core.runtime.project_store import (
    assert_writable_project_dir,
    read_project_manifest,
    write_project_manifest,
)

from .catalog import (
    LoadedCatalog,
    load_catalog,
    recommend_wheelbase_m,
    rotor_config_from_count,
    rotor_count_from_config,
)
from .sysml_builder import (
    build_and_validate_sysml,
    read_back_canonical_state_from_sysml,
)

VERSIONS_DIRNAME = "versions"
_VER_DIR_RE = re.compile(r"^v(\d+)$")


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def list_versions(project_dir: Path) -> list[str]:
    vroot = Path(project_dir) / VERSIONS_DIRNAME
    if not vroot.is_dir():
        return []
    nums: list[int] = []
    for child in vroot.iterdir():
        if child.is_dir():
            m = _VER_DIR_RE.fullmatch(child.name)
            if m:
                nums.append(int(m.group(1)))
    return [f"v{n}" for n in sorted(nums)]


def current_version_id(project_dir: Path) -> str:
    pdir = Path(project_dir)
    try:
        man = read_project_manifest(pdir, allow_legacy_fallback=False)
        cur = str((man.metadata or {}).get("current_version") or "").strip()
        if cur:
            return cur
    except Exception:
        pass
    vers = list_versions(pdir)
    return vers[-1] if vers else "v1"


def _next_version_id(project_dir: Path) -> str:
    vers = list_versions(project_dir)
    if not vers:
        return "v1"
    last_num = int(vers[-1][1:])
    return f"v{last_num + 1}"


def _update_manifest_current_version(project_dir: Path, version_id: str, extra_meta: dict[str, Any] | None = None) -> None:
    safe_dir = assert_writable_project_dir(project_dir)
    try:
        man = read_project_manifest(safe_dir, allow_legacy_fallback=False)
        meta = dict(man.metadata or {})
        meta["current_version"] = version_id
        if extra_meta:
            meta.update(extra_meta)
        write_project_manifest(
            safe_dir,
            domain=man.domain,
            pack_version=man.pack_version,
            created_at=man.created_at,
            metadata=meta,
            overwrite=True,
        )
    except Exception:
        # Project may be a minimal test folder without project.json; do not force-create one unexpectedly
        pass


def snapshot_version(
    project_dir: Path,
    *,
    reason: str,
    version_id: str | None = None,
    parent_version: str | None = None,
    preserved_overrides: dict[str, Any] | None = None,
    dropped_overrides: dict[str, Any] | None = None,
    extra_meta: dict[str, Any] | None = None,
) -> tuple[str, Path]:
    """Create an immutable snapshot under ``versions/vN/`` and update ``project.json``."""
    safe_dir = assert_writable_project_dir(project_dir)
    sysml_path = safe_dir / "model.sysml"
    if not sysml_path.is_file():
        raise FileNotFoundError(f"缺少 model.sysml，无法归档版本快照：{sysml_path}")

    vid = version_id or _next_version_id(safe_dir)
    vdir = safe_dir / VERSIONS_DIRNAME / vid
    vdir.mkdir(parents=True, exist_ok=True)

    shutil.copy2(sysml_path, vdir / "model.sysml")
    for fname in ("judge.json", "trajectory.json", "flight_profile.svg", "eids_view.json", "confirm_receipt.json"):
        src = safe_dir / fname
        if src.is_file():
            shutil.copy2(src, vdir / fname)

    meta_payload: dict[str, Any] = {
        "schema_version": "v15-uav-version-meta-1.0",
        "version_id": vid,
        "parent_version": parent_version,
        "created_at": _utc_now(),
        "reason": reason,
        "sysml_sha256": _sha256_file(sysml_path),
        "preserved_overrides": preserved_overrides or {},
        "dropped_overrides": dropped_overrides or {},
    }
    if extra_meta:
        meta_payload.update(extra_meta)
    (vdir / "version_meta.json").write_text(
        json.dumps(meta_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    _update_manifest_current_version(safe_dir, vid, extra_meta={"last_version_reason": reason})
    return vid, vdir


def sync_sim_artifacts_to_current_version(project_dir: Path) -> None:
    """Copy latest simulation artifacts (judge, trajectory, SVG) into the active version snapshot."""
    safe_dir = assert_writable_project_dir(project_dir)
    vid = current_version_id(safe_dir)
    vdir = safe_dir / VERSIONS_DIRNAME / vid
    if not vdir.is_dir():
        if (safe_dir / "model.sysml").is_file():
            snapshot_version(safe_dir, reason="initial_sim_archive", version_id=vid)
        else:
            return
    for fname in ("judge.json", "trajectory.json", "flight_profile.svg", "confirm_receipt.json", "eids_view.json"):
        src = safe_dir / fname
        if src.is_file():
            shutil.copy2(src, vdir / fname)


def _ensure_baseline_v1_archived(project_dir: Path) -> str:
    safe_dir = assert_writable_project_dir(project_dir)
    vers = list_versions(safe_dir)
    if not vers and (safe_dir / "model.sysml").is_file():
        vid, _ = snapshot_version(safe_dir, reason="baseline_before_derive", version_id="v1")
        return vid
    return current_version_id(safe_dir)


def switch_kit(
    project_dir: Path,
    *,
    kit_id: str | None = None,
    battery_id: str | None = None,
    wheelbase_m: float | None = None,
    catalog: LoadedCatalog | None = None,
) -> dict[str, Any]:
    """Switch propulsion kit and/or LiPo battery by reading ONLY canonical ``model.sysml``.

    - Preserves non-default L1/L2/user overrides on unchanged units;
    - Drops overrides on units whose hardware model changed and logs them in ``version_meta.json``;
    - Auto-syncs R4 ESC current requirement and derives a new ``versions/vN/`` snapshot.
    """
    safe_dir = assert_writable_project_dir(project_dir)
    sysml_path = safe_dir / "model.sysml"
    if not sysml_path.is_file():
        raise FileNotFoundError(f"缺少规范源模型 {sysml_path}，请先运行 build-sysml。")

    cat = catalog or load_catalog()
    parent_vid = _ensure_baseline_v1_archived(safe_dir)

    state = read_back_canonical_state_from_sysml(sysml_path.read_text(encoding="utf-8-sig"), catalog=cat)
    old_spec = dict(state["spec"])
    old_kit_id = str(old_spec["kit_id"])
    old_bat_id = str(old_spec["battery_id"])
    old_overrides: dict[str, dict[str, dict[str, Any]]] = state["unit_overrides"]

    new_kit_id = str(kit_id or old_kit_id).strip()
    if new_kit_id not in cat.kits_by_id:
        raise ValueError(f"未知目标动力套件：{new_kit_id!r}（可选：{list(cat.list_kit_ids())}）。")

    if battery_id is not None and str(battery_id).strip():
        new_bat_id = str(battery_id).strip()
        if new_bat_id not in cat.batteries_by_id:
            raise ValueError(f"未知目标电池型号：{new_bat_id!r}（可选：{list(cat.list_battery_ids())}）。")
    else:
        # If kit cell count changed and caller did not explicitly pass battery_id, auto-pick compatible default battery
        new_kit_cells = int(cat.get_kit(new_kit_id)["rated_cells"])
        old_bat_cells = int(cat.get_battery(old_bat_id)["cells"]) if old_bat_id in cat.batteries_by_id else new_kit_cells
        if new_kit_cells != old_bat_cells:
            new_bat_id = str(cat.default_battery_for_kit(new_kit_id)["battery_id"])
        else:
            new_bat_id = old_bat_id

    kit_changed = new_kit_id != old_kit_id
    bat_changed = new_bat_id != old_bat_id
    n_rotors = rotor_count_from_config(old_spec["rotor_config"])
    new_kit = cat.get_kit(new_kit_id)

    new_spec = dict(old_spec)
    new_spec["kit_id"] = new_kit_id
    new_spec["battery_id"] = new_bat_id
    if wheelbase_m is not None:
        new_spec["wheelbase_m"] = round(float(wheelbase_m), 4)
        new_spec["wheelbase_auto_derived"] = False
    elif kit_changed:
        new_spec["wheelbase_m"] = recommend_wheelbase_m(new_kit, n_rotors)
        new_spec["wheelbase_auto_derived"] = True

    changed_units: set[str] = set()
    if kit_changed:
        changed_units.update({"airframe", "pdb", "escGroup", "motorGroup", "propGroup"})
    if bat_changed:
        changed_units.add("battery")
    if wheelbase_m is not None:
        changed_units.add("airframe")

    preserved: dict[str, dict[str, dict[str, Any]]] = {}
    dropped: dict[str, dict[str, dict[str, Any]]] = {}
    for uname, attrs in old_overrides.items():
        if uname in changed_units:
            dropped[uname] = attrs
        else:
            preserved[uname] = attrs

    sysml_text, parse_mode, ir, errors = build_and_validate_sysml(
        new_spec,
        catalog=cat,
        package_name=state["package_name"],
        unit_overrides=preserved,
    )
    if errors:
        raise ValueError("换档重建 SysML 语义校验失败：" + "; ".join(errors))

    sysml_path.write_text(sysml_text, encoding="utf-8", newline="\n")
    new_vid, vdir = snapshot_version(
        safe_dir,
        reason=f"switch_kit:{old_kit_id}->{new_kit_id},battery:{old_bat_id}->{new_bat_id}",
        parent_version=parent_vid,
        preserved_overrides=preserved,
        dropped_overrides=dropped,
        extra_meta={
            "previous": {"kit_id": old_kit_id, "battery_id": old_bat_id, "rotor_config": old_spec["rotor_config"]},
            "current": {"kit_id": new_kit_id, "battery_id": new_bat_id, "rotor_config": new_spec["rotor_config"]},
            "parse_mode": parse_mode,
        },
    )
    return {
        "status": "ok",
        "action": "switch_kit",
        "version_id": new_vid,
        "parent_version": parent_vid,
        "version_dir": str(vdir),
        "kit_id": new_kit_id,
        "battery_id": new_bat_id,
        "wheelbase_m": new_spec["wheelbase_m"],
        "sysml_sha256": _sha256_file(sysml_path),
        "parse_mode": parse_mode,
        "preserved_overrides": preserved,
        "dropped_overrides": dropped,
        "message": (
            f"已派生 {new_vid}：套件 {old_kit_id} -> {new_kit_id}，电池 {old_bat_id} -> {new_bat_id}，"
            f"轴距 {new_spec['wheelbase_m']:.3f} m（需重新确认后仿真）。"
        ),
    }


def switch_rotor_config(
    project_dir: Path,
    *,
    rotor_config: str,
    wheelbase_m: float | None = None,
    catalog: LoadedCatalog | None = None,
) -> dict[str, Any]:
    """Switch between symmetric ``X4`` and ``X6`` by reading ONLY canonical ``model.sysml``."""
    safe_dir = assert_writable_project_dir(project_dir)
    sysml_path = safe_dir / "model.sysml"
    if not sysml_path.is_file():
        raise FileNotFoundError(f"缺少规范源模型 {sysml_path}，请先运行 build-sysml。")

    cat = catalog or load_catalog()
    new_n = rotor_count_from_config(rotor_config)
    new_cfg = rotor_config_from_count(new_n)
    parent_vid = _ensure_baseline_v1_archived(safe_dir)

    state = read_back_canonical_state_from_sysml(sysml_path.read_text(encoding="utf-8-sig"), catalog=cat)
    old_spec = dict(state["spec"])
    old_cfg = str(old_spec["rotor_config"])
    old_overrides: dict[str, dict[str, dict[str, Any]]] = state["unit_overrides"]

    kit = cat.get_kit(old_spec["kit_id"])
    new_spec = dict(old_spec)
    new_spec["rotor_config"] = new_cfg
    if wheelbase_m is not None:
        new_spec["wheelbase_m"] = round(float(wheelbase_m), 4)
        new_spec["wheelbase_auto_derived"] = False
    else:
        new_spec["wheelbase_m"] = recommend_wheelbase_m(kit, new_n)
        new_spec["wheelbase_auto_derived"] = True

    # Airframe geometry/mass changes when switching X4 <-> X6; preserve all other unchanged unit overrides
    preserved: dict[str, dict[str, dict[str, Any]]] = {}
    dropped: dict[str, dict[str, dict[str, Any]]] = {}
    for uname, attrs in old_overrides.items():
        if uname == "airframe":
            dropped[uname] = attrs
        else:
            preserved[uname] = attrs

    sysml_text, parse_mode, _ir, errors = build_and_validate_sysml(
        new_spec,
        catalog=cat,
        package_name=state["package_name"],
        unit_overrides=preserved,
    )
    if errors:
        raise ValueError("切换旋翼构型重建 SysML 语义校验失败：" + "; ".join(errors))

    sysml_path.write_text(sysml_text, encoding="utf-8", newline="\n")
    new_vid, vdir = snapshot_version(
        safe_dir,
        reason=f"switch_rotor_config:{old_cfg}->{new_cfg}",
        parent_version=parent_vid,
        preserved_overrides=preserved,
        dropped_overrides=dropped,
        extra_meta={
            "previous": {"rotor_config": old_cfg, "wheelbase_m": old_spec["wheelbase_m"]},
            "current": {"rotor_config": new_cfg, "wheelbase_m": new_spec["wheelbase_m"]},
            "parse_mode": parse_mode,
        },
    )
    return {
        "status": "ok",
        "action": "switch_rotor_config",
        "version_id": new_vid,
        "parent_version": parent_vid,
        "version_dir": str(vdir),
        "rotor_config": new_cfg,
        "n_rotors": new_n,
        "wheelbase_m": new_spec["wheelbase_m"],
        "sysml_sha256": _sha256_file(sysml_path),
        "parse_mode": parse_mode,
        "preserved_overrides": preserved,
        "dropped_overrides": dropped,
        "message": (
            f"已派生 {new_vid}：构型 {old_cfg} -> {new_cfg}，轴距更新为 {new_spec['wheelbase_m']:.3f} m"
            "（已从唯一正本保留未换单机覆写，需重新确认后仿真）。"
        ),
    }


__all__ = [
    "VERSIONS_DIRNAME",
    "current_version_id",
    "list_versions",
    "snapshot_version",
    "switch_kit",
    "switch_rotor_config",
    "sync_sim_artifacts_to_current_version",
]
