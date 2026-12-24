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

from mbse_core.eids.projector import project_generic_ir_to_eids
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
from .interface_rules import evaluate_eids_view_interface_rules
from .sysml_builder import (
    build_and_validate_sysml,
    read_back_canonical_state_from_sysml,
)

VERSIONS_DIRNAME = "versions"
_VER_DIR_RE = re.compile(r"^v(\d+)$")
_DECISION_ALLOWED_KEYS = frozenset({
    "action",
    "kit_id",
    "battery_id",
    "rotor_config",
    "cruise_speed_mps",
    "wheelbase_m",
    "rationale",
})
_DECISION_FORBIDDEN_REDLINE_KEYS = frozenset({
    "min_twr",
    "min_soc_end",
    "v_cutoff_cell_v",
    "minTwr",
    "minSocEnd",
    "vCutoffCellV",
})
_DECISION_ALLOWED_ACTIONS = frozenset({
    "apply_design_decision",
    "switch_kit",
    "switch_rotor_config",
    "adjust_cruise_speed",
    "stop_infeasible",
})
_DECISION_SPEED_MIN_MPS = 2.0
_DECISION_SPEED_MAX_MPS = 18.0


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


def _artifact_matches_sysml_sha(project_dir: Path, fname: str, expected_sha: str) -> bool:
    """Return True iff *fname* in *project_dir* exists and is cryptographically bound to *expected_sha*."""
    src = project_dir / fname
    if not src.is_file():
        return False
    if fname == "flight_profile.svg":
        # SVG is generated atomically alongside judge.json during simulation
        return _artifact_matches_sysml_sha(project_dir, "judge.json", expected_sha)
    try:
        data = json.loads(src.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    if fname in ("judge.json", "trajectory.json"):
        bound = str(data.get("model_sha256") or (data.get("details") or {}).get("model_sha256") or "").strip()
        return bool(bound and bound == expected_sha)
    if fname == "confirm_receipt.json":
        bound = str(data.get("sysml_sha256") or "").strip()
        return bool(bound and bound == expected_sha)
    if fname == "eids_view.json":
        bound = str((data.get("meta") or {}).get("source_sha256") or "").strip()
        return bool(bound and bound == expected_sha)
    return False


def snapshot_version(
    project_dir: Path,
    *,
    reason: str,
    version_id: str | None = None,
    parent_version: str | None = None,
    preserved_overrides: dict[str, Any] | None = None,
    dropped_overrides: dict[str, Any] | None = None,
    extra_meta: dict[str, Any] | None = None,
    include_matching_artifacts: bool = True,
) -> tuple[str, Path]:
    """Create an immutable snapshot under ``versions/vN/`` and update ``project.json``.

    Never copies stale ``judge.json`` / ``trajectory.json`` / ``flight_profile.svg`` /
    ``confirm_receipt.json`` / ``eids_view.json`` whose bound SHA-256 does not match the
    snapshot's ``model.sysml``. When deriving a new version, callers pass
    ``include_matching_artifacts=False`` so only ``model.sysml`` and ``version_meta.json``
    are stored until the new version is confirmed and simulated.
    """
    safe_dir = assert_writable_project_dir(project_dir)
    sysml_path = safe_dir / "model.sysml"
    if not sysml_path.is_file():
        raise FileNotFoundError(f"缺少 model.sysml，无法归档版本快照：{sysml_path}")

    vid = version_id or _next_version_id(safe_dir)
    vdir = safe_dir / VERSIONS_DIRNAME / vid
    vdir.mkdir(parents=True, exist_ok=True)

    sysml_sha = _sha256_file(sysml_path)
    shutil.copy2(sysml_path, vdir / "model.sysml")
    if include_matching_artifacts:
        for fname in ("judge.json", "trajectory.json", "flight_profile.svg", "eids_view.json", "confirm_receipt.json"):
            if _artifact_matches_sysml_sha(safe_dir, fname, sysml_sha):
                shutil.copy2(safe_dir / fname, vdir / fname)

    meta_payload: dict[str, Any] = {
        "schema_version": "v15-uav-version-meta-1.0",
        "version_id": vid,
        "parent_version": parent_version,
        "created_at": _utc_now(),
        "reason": reason,
        "sysml_sha256": sysml_sha,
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
    """Copy latest simulation artifacts (judge, trajectory, SVG) into the active version snapshot ONLY when SHA matches."""
    safe_dir = assert_writable_project_dir(project_dir)
    sysml_path = safe_dir / "model.sysml"
    if not sysml_path.is_file():
        return
    cur_sha = _sha256_file(sysml_path)
    vid = current_version_id(safe_dir)
    vdir = safe_dir / VERSIONS_DIRNAME / vid
    if not vdir.is_dir():
        snapshot_version(safe_dir, reason="initial_sim_archive", version_id=vid, include_matching_artifacts=True)
        return
    v_sysml = vdir / "model.sysml"
    if not v_sysml.is_file() or _sha256_file(v_sysml) != cur_sha:
        # Never pollute an immutable parent snapshot whose model.sysml differs from current workspace
        return
    for fname in ("judge.json", "trajectory.json", "flight_profile.svg", "confirm_receipt.json", "eids_view.json"):
        if _artifact_matches_sysml_sha(safe_dir, fname, cur_sha):
            shutil.copy2(safe_dir / fname, vdir / fname)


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
        include_matching_artifacts=False,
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
        include_matching_artifacts=False,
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


def apply_design_decision(
    project_dir: Path,
    decision: dict[str, Any] | None = None,
    *,
    action: str | None = None,
    kit_id: str | None = None,
    battery_id: str | None = None,
    rotor_config: str | None = None,
    cruise_speed_mps: float | None = None,
    wheelbase_m: float | None = None,
    rationale: str | None = None,
    catalog: LoadedCatalog | None = None,
) -> dict[str, Any]:
    """Atomic composite design-decision executor aligned with ``M3_DESIGN_DECISION_SCHEMA``.

    - Supports updating any combination of ``kit_id``, ``battery_id``, ``rotor_config``,
      ``cruise_speed_mps``, and ``wheelbase_m`` in ONE atomic step deriving EXACTLY ONE new
      ``versions/vN/`` snapshot (with zero stale artifacts copied);
    - Supports ``action="adjust_cruise_speed"`` and ``action="stop_infeasible"`` (no model edits);
    - Strictly excludes redlines (``min_twr``, ``min_soc_end``, ``v_cutoff_cell_v``) and unknown keys;
    - Validates canonical SysML IR + ``EIDS-03-BOUNDS`` / ``EIDS-03-VOLT`` / ``EIDS-03-TIP`` before writing.
    """
    payload: dict[str, Any] = {}
    if decision is not None:
        if not isinstance(decision, dict):
            raise ValueError("decision 必须为 JSON 对象 (dict)。")
        payload.update(decision)

    for k, v in (
        ("action", action),
        ("kit_id", kit_id),
        ("battery_id", battery_id),
        ("rotor_config", rotor_config),
        ("cruise_speed_mps", cruise_speed_mps),
        ("wheelbase_m", wheelbase_m),
        ("rationale", rationale),
    ):
        if v is not None:
            payload[k] = v

    redline_attempts = sorted(k for k in payload if k in _DECISION_FORBIDDEN_REDLINE_KEYS)
    if redline_attempts:
        raise ValueError(f"安全红线拦截：apply_design_decision 严禁修改红线字段 {redline_attempts}。")
    unknown_keys = sorted(k for k in payload if k not in _DECISION_ALLOWED_KEYS)
    if unknown_keys:
        raise ValueError(f"决策载荷包含非法附加字段（违反 M3_DESIGN_DECISION_SCHEMA）：{unknown_keys}")

    eff_action = str(payload.get("action") or "apply_design_decision").strip()
    if eff_action not in _DECISION_ALLOWED_ACTIONS:
        raise ValueError(
            f"不支持的决策 action={eff_action!r}（可选：{sorted(_DECISION_ALLOWED_ACTIONS)}）。"
        )
    eff_rationale = str(payload.get("rationale") or "").strip()

    if eff_action == "stop_infeasible":
        pdir = Path(project_dir)
        return {
            "status": "stopped_infeasible",
            "action": "stop_infeasible",
            "version_id": current_version_id(pdir),
            "model_modified": False,
            "rationale": eff_rationale or "task_infeasible",
            "message": f"已执行早停（stop_infeasible），未改动模型：{eff_rationale or '全菜单无可行解'}。",
        }

    safe_dir = assert_writable_project_dir(project_dir)
    sysml_path = safe_dir / "model.sysml"
    if not sysml_path.is_file():
        raise FileNotFoundError(f"缺少规范源模型 {sysml_path}，请先运行 build-sysml。")

    cat = catalog or load_catalog()
    state = read_back_canonical_state_from_sysml(sysml_path.read_text(encoding="utf-8-sig"), catalog=cat)
    old_spec = dict(state["spec"])
    old_kit_id = str(old_spec["kit_id"])
    old_bat_id = str(old_spec["battery_id"])
    old_cfg = str(old_spec["rotor_config"])
    old_speed = float(old_spec["cruise_speed_mps"])
    old_wb = float(old_spec["wheelbase_m"])
    old_overrides: dict[str, dict[str, dict[str, Any]]] = state["unit_overrides"]

    req_kit = str(payload["kit_id"]).strip() if payload.get("kit_id") not in (None, "") else None
    req_bat = str(payload["battery_id"]).strip() if payload.get("battery_id") not in (None, "") else None
    req_cfg = str(payload["rotor_config"]).strip() if payload.get("rotor_config") not in (None, "") else None
    req_speed_raw = payload.get("cruise_speed_mps")
    req_wb_raw = payload.get("wheelbase_m")

    if eff_action == "adjust_cruise_speed" and req_speed_raw in (None, ""):
        raise ValueError("action='adjust_cruise_speed' 必须提供 cruise_speed_mps。")
    if eff_action == "switch_rotor_config" and req_cfg is None:
        raise ValueError("action='switch_rotor_config' 必须提供 rotor_config（X4 或 X6）。")
    if all(x in (None, "") for x in (req_kit, req_bat, req_cfg, req_speed_raw, req_wb_raw)):
        raise ValueError("apply_design_decision 至少需指定 kit_id / battery_id / rotor_config / cruise_speed_mps / wheelbase_m 之一。")

    new_kit_id = req_kit or old_kit_id
    if new_kit_id not in cat.kits_by_id:
        raise ValueError(f"未知目标动力套件：{new_kit_id!r}（可选：{list(cat.list_kit_ids())}）。")

    if req_bat is not None:
        new_bat_id = req_bat
        if new_bat_id not in cat.batteries_by_id:
            raise ValueError(f"未知目标电池型号：{new_bat_id!r}（可选：{list(cat.list_battery_ids())}）。")
    else:
        new_kit_cells = int(cat.get_kit(new_kit_id)["rated_cells"])
        old_bat_cells = int(cat.get_battery(old_bat_id)["cells"]) if old_bat_id in cat.batteries_by_id else new_kit_cells
        if new_kit_cells != old_bat_cells:
            new_bat_id = str(cat.default_battery_for_kit(new_kit_id)["battery_id"])
        else:
            new_bat_id = old_bat_id

    new_n = rotor_count_from_config(req_cfg) if req_cfg is not None else rotor_count_from_config(old_cfg)
    new_cfg = rotor_config_from_count(new_n)

    if req_speed_raw not in (None, ""):
        if isinstance(req_speed_raw, bool):
            raise ValueError("cruise_speed_mps 必须为数值，禁止布尔值。")
        try:
            new_speed = float(req_speed_raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"cruise_speed_mps 无法解析为数值：{req_speed_raw!r}") from exc
        if not (new_speed == new_speed) or not (_DECISION_SPEED_MIN_MPS <= new_speed <= _DECISION_SPEED_MAX_MPS):
            raise ValueError(
                f"cruise_speed_mps={new_speed} 超出 M3 决策允许区间 [{_DECISION_SPEED_MIN_MPS}, {_DECISION_SPEED_MAX_MPS}] m/s。"
            )
    else:
        new_speed = old_speed

    explicit_wb: float | None = None
    if req_wb_raw not in (None, ""):
        if isinstance(req_wb_raw, bool):
            raise ValueError("wheelbase_m 必须为正数值，禁止布尔值。")
        try:
            explicit_wb = float(req_wb_raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"wheelbase_m 无法解析为数值：{req_wb_raw!r}") from exc
        if not (explicit_wb == explicit_wb) or explicit_wb <= 0.0:
            raise ValueError(f"wheelbase_m 必须大于 0：{req_wb_raw!r}")

    kit_changed = new_kit_id != old_kit_id
    bat_changed = new_bat_id != old_bat_id
    rotor_changed = new_cfg != old_cfg
    speed_changed = abs(new_speed - old_speed) > 1e-6

    new_kit = cat.get_kit(new_kit_id)
    new_spec = dict(old_spec)
    new_spec["kit_id"] = new_kit_id
    new_spec["battery_id"] = new_bat_id
    new_spec["rotor_config"] = new_cfg
    new_spec["cruise_speed_mps"] = round(new_speed, 3)

    if explicit_wb is not None:
        new_spec["wheelbase_m"] = round(explicit_wb, 4)
        new_spec["wheelbase_auto_derived"] = False
    elif kit_changed or rotor_changed:
        new_spec["wheelbase_m"] = recommend_wheelbase_m(new_kit, new_n)
        new_spec["wheelbase_auto_derived"] = True
    wb_changed = abs(float(new_spec["wheelbase_m"]) - old_wb) > 1e-6

    changed_units: set[str] = set()
    if kit_changed:
        changed_units.update({"airframe", "pdb", "escGroup", "motorGroup", "propGroup"})
    if bat_changed:
        changed_units.add("battery")
    if rotor_changed or wb_changed:
        changed_units.add("airframe")

    preserved: dict[str, dict[str, dict[str, Any]]] = {}
    dropped: dict[str, dict[str, dict[str, Any]]] = {}
    for uname, attrs in old_overrides.items():
        if uname in changed_units:
            dropped[uname] = attrs
        else:
            preserved[uname] = attrs

    sysml_text, parse_mode, cand_ir, sem_errors = build_and_validate_sysml(
        new_spec,
        catalog=cat,
        package_name=state["package_name"],
        unit_overrides=preserved,
    )
    if sem_errors:
        raise ValueError("复合决策重建 SysML 语义校验失败：" + "; ".join(sem_errors))

    # Atomically reject illegal voltage/geometry/bounds combinations BEFORE modifying model.sysml or versions/
    cand_view = project_generic_ir_to_eids(cand_ir, domain="multirotor_uav")
    cand_findings = evaluate_eids_view_interface_rules(cand_view)
    blocking_errs = [
        f"[{f.rule_id}] {f.message}"
        for f in cand_findings
        if f.severity == "ERROR" and f.rule_id in ("EIDS-03-BOUNDS", "EIDS-03-VOLT", "EIDS-03-TIP", "EIDS-03-CONSIST")
    ]
    if blocking_errs:
        raise ValueError("复合决策物理/接口校验未通过，已原子中止：" + "; ".join(blocking_errs))

    parent_vid = _ensure_baseline_v1_archived(safe_dir)
    sysml_path.write_text(sysml_text, encoding="utf-8", newline="\n")

    changed_fields: list[str] = []
    if kit_changed:
        changed_fields.append(f"kit:{old_kit_id}->{new_kit_id}")
    if bat_changed:
        changed_fields.append(f"battery:{old_bat_id}->{new_bat_id}")
    if rotor_changed:
        changed_fields.append(f"rotor:{old_cfg}->{new_cfg}")
    if speed_changed:
        changed_fields.append(f"cruise_speed:{old_speed:.2f}->{new_speed:.2f}")
    if wb_changed:
        changed_fields.append(f"wheelbase:{old_wb:.3f}->{new_spec['wheelbase_m']:.3f}")

    reason_str = f"{eff_action}:" + (",".join(changed_fields) if changed_fields else "no_op_rebuild")
    new_vid, vdir = snapshot_version(
        safe_dir,
        reason=reason_str,
        parent_version=parent_vid,
        preserved_overrides=preserved,
        dropped_overrides=dropped,
        include_matching_artifacts=False,
        extra_meta={
            "action": eff_action,
            "rationale": eff_rationale,
            "changed_fields": changed_fields,
            "previous": {
                "kit_id": old_kit_id,
                "battery_id": old_bat_id,
                "rotor_config": old_cfg,
                "cruise_speed_mps": old_speed,
                "wheelbase_m": old_wb,
            },
            "current": {
                "kit_id": new_kit_id,
                "battery_id": new_bat_id,
                "rotor_config": new_cfg,
                "cruise_speed_mps": new_spec["cruise_speed_mps"],
                "wheelbase_m": new_spec["wheelbase_m"],
            },
            "parse_mode": parse_mode,
        },
    )
    return {
        "status": "ok",
        "action": eff_action,
        "version_id": new_vid,
        "parent_version": parent_vid,
        "version_dir": str(vdir),
        "kit_id": new_kit_id,
        "battery_id": new_bat_id,
        "rotor_config": new_cfg,
        "n_rotors": new_n,
        "cruise_speed_mps": new_spec["cruise_speed_mps"],
        "wheelbase_m": new_spec["wheelbase_m"],
        "changed_fields": changed_fields,
        "rationale": eff_rationale,
        "model_modified": True,
        "sysml_sha256": _sha256_file(sysml_path),
        "parse_mode": parse_mode,
        "preserved_overrides": preserved,
        "dropped_overrides": dropped,
        "message": (
            f"已原子派生 {new_vid}（{', '.join(changed_fields) or '参数刷新'}）："
            f"{new_cfg} / {new_kit_id} / {new_bat_id} / v_cruise={new_spec['cruise_speed_mps']:.2f} m/s"
            "（需重新确认后仿真）。"
        ),
    }


__all__ = [
    "VERSIONS_DIRNAME",
    "apply_design_decision",
    "current_version_id",
    "list_versions",
    "snapshot_version",
    "switch_kit",
    "switch_rotor_config",
    "sync_sim_artifacts_to_current_version",
]
