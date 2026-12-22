"""V14 M2 Deterministic Numeric Sync Engine (SysML -> IR -> V13 Physics -> Modelica).

Strict invariants:
1. ``model.sysml`` is the sole physical numeric source of truth; sync NEVER rewrites
   ``model.sysml`` unless the user explicitly confirms a backend switch.
2. NEVER raw text-replaces ``model.mo``. Always rebuilds the physical skeleton
   deterministically via ``build_multibody_skeleton`` (or deterministic ``V13Planar``
   wrapper), splices vetted control sections, and re-runs the Modelica control gate.
3. Version protection: syncing after confirmation or simulation derives ``v2`` (``v3``...)
   under ``versions/`` and NEVER overwrites ``v1``.
4. Backend-switch redline: breaking ``V13Planar`` symmetry (e.g. changing front wheel radius
   on ``asym2_planar``) returns ``status="backend_switch_confirmation_required"`` and
   NEVER silently switches to ``V13MultiBody``.
5. Mandatory 4 post-sync gates:
   (1) SysML syntax, (2) SysML semantic + ``spec_audit.json`` orphan check,
   (3) 3-way evaluated consistency (SysML <-> Derived Design <-> Modelica),
   (4) Modelica control gate.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import shutil
from tempfile import NamedTemporaryFile
from typing import Any

from v14_core import V14_MODULES_DIR
from v14_core.multibody_assembly import (
    CONTROL_GATE_VERSION,
    MULTIBODY_MODEL_NAME,
    build_multibody_skeleton,
    check_multibody_modelica,
    control_interface_summary,
    extract_control_sections,
    splice_control_sections,
)
from v14_core.multibody_mapping import extract_multibody_mapping
from v14_core.multibody_schema import (
    SERVO_GAIN_POLICY_LEGACY,
    SERVO_GAIN_POLICY_RATED,
    compute_chassis_mass_inertia,
    validate_structured_model_params,
)
from v14_core.source_gate import (
    check_three_way_evaluated_consistency,
    ir_to_pseudo_model_params,
)
from v14_core.v14_control_rewrite import (
    extract_user_control_spec,
    inspect_control_rewrite_budget,
    rewrite_control_sections,
)

from .extractor import extract_ir
from .ir import SpecAudit, VehicleModelIR
from .parser import SysMLSyntaxError, parse_sysml
from .patcher import PatchEdit, apply_patch_batch, compute_deviations_from_v1, patch_sysml_attribute
from .validator import validate_ir

_V13_PLANAR_PARAM_KEYS: tuple[str, ...] = (
    "bodyMass",
    "radiusMain", "radiusNose",
    "axleXNose", "axleZNose", "axleXFront", "axleXRear",
    "wheelInertiaNose", "wheelInertiaMain",
    "lockedPitchInertia",
    "torqueLimitMain", "torqueLimitNose",
    "speedTarget", "speedScale",
    "contactK", "contactC", "frictionMu", "slipScale",
    "initialBodyZ",
    "stepCount", "stepRise", "stepRun",
    "lastRise19", "lastRise20", "gap19", "gap20",
    "firstRiserX", "lastRiserX", "topLanding",
    "downEntryX", "upExitX", "downExitX",
    "gravity", "bodyDamping", "pitchDamping",
)

_V13_PLANAR_OUTPUTS = [
    "xBody", "zBody", "pitch",
    "xNose", "zNose", "xFront", "zFront", "xRear", "zRear",
    "noseFrontHeight",
    "normalFront", "normalRear",
    "topSupportFront", "topSupportRear",
    "supportStepFront", "supportStepRear",
    "maxPenetrationRatio", "maxCenterIntrusion", "energyResidualRatio",
    "torqueNose", "torqueFront", "torqueRear",
    "contactXFront", "contactXRear", "contactZFront", "contactZRear",
    "contactUpFront", "contactUpRear",
    "penetrationNose", "penetrationFront", "penetrationRear",
    "centerIntrusionNose", "centerIntrusionFront", "centerIntrusionRear",
    "wheelBottomNose", "wheelBottomFront", "wheelBottomRear",
    "mechanicalEnergy", "driveWork", "dissipatedEnergy",
]


@dataclass
class SyncResult:
    """Structured result of ``sync_project``."""

    status: str  # "ok" | "backend_switch_confirmation_required" | "control_rewrite_confirmation_required" | "budget_authorization_required" | "budget_binding_mismatch" | "budget_exhausted" | "control_rewrite_failed" | "physics_validation_failed" | "gate_failed" | "error"
    version_id: str | None = None
    parent_version: str | None = None
    version_dir: str | None = None
    derived_new_version: bool = False
    backend: str = ""
    current_backend: str = ""
    suggested_backend: str = ""
    sync_mode: str = "numeric"  # "numeric" | "structural" | "backend_switch"
    requires_control_rewrite: bool = False
    control_rewritten: bool = False
    reasons: list[str] = field(default_factory=list)
    message: str = ""
    gates: dict[str, Any] = field(default_factory=dict)
    derived_chassis_params: dict[str, float] = field(default_factory=dict)
    evaluated_expressions: dict[str, Any] = field(default_factory=dict)
    changes_from_parent: list[dict[str, Any]] = field(default_factory=list)
    deviations_from_v1: list[dict[str, Any]] = field(default_factory=list)
    structural_diff: dict[str, Any] = field(default_factory=dict)
    backend_migration_notes: list[str] = field(default_factory=list)
    control_rewrite: dict[str, Any] = field(default_factory=dict)
    budget_status: dict[str, Any] = field(default_factory=dict)
    hashes: dict[str, str] = field(default_factory=dict)
    issues: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _sha256_bytes(data: bytes) -> str:
    return sha256(data).hexdigest()


def _sha256_text(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


def _json_dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + "\n"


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


_SYSML_AUTHORITATIVE_TAG = "以 model.sysml 为准"

_PARAM_KEY_TO_SPEC_FIELDS: dict[str, tuple[str, ...]] = {
    "bodyMass": ("已知车辆质量", "任务载荷质量"),
    "pitchInertia": ("整车俯仰转动惯量",),
    "lockedPitchInertia": ("整车俯仰转动惯量",),
    "initialBodyX": ("起步状态",),
    "initialBodyZ": ("起步状态",),
    "initialPitch": ("起步状态",),
    "initialPitchDeg": ("起步状态",),
    "speedTarget": ("驱动与控制策略", "完成时限或速度要求"),
    "speedScale": ("驱动与控制策略",),
    "radiusMain": ("主轮外径",),
    "radiusNose": ("辅助轮外径",),
    "axleXNose": ("轮轴安装位置（可填轴距和高低差）", "轮轴安装位置（轴距与高低差）"),
    "axleZNose": ("轮轴安装位置（可填轴距和高低差）", "轮轴安装位置（轴距与高低差）"),
    "axleXFront": ("轮轴安装位置（可填轴距和高低差）", "轮轴安装位置（轴距与高低差）"),
    "axleZFront": ("轮轴安装位置（可填轴距和高低差）", "轮轴安装位置（轴距与高低差）"),
    "axleXRear": ("轮轴安装位置（可填轴距和高低差）", "轮轴安装位置（轴距与高低差）"),
    "axleZRear": ("轮轴安装位置（可填轴距和高低差）", "轮轴安装位置（轴距与高低差）"),
    "wheelInertiaNose": ("轮组转动惯量",),
    "wheelInertiaMain": ("轮组转动惯量",),
    "wheelInertiaRear": ("轮组转动惯量",),
    "torqueLimitMain": ("主驱动额定扭矩",),
    "torqueLimitNose": ("辅助驱动额定扭矩",),
    "frictionMu": ("轮地摩擦系数", "接触参数与试验数据", "接触刚度、阻尼与试验数据"),
    "contactK": ("接触参数与试验数据", "接触刚度、阻尼与试验数据"),
    "contactC": ("接触参数与试验数据", "接触刚度、阻尼与试验数据"),
    "slipScale": ("接触参数与试验数据", "接触刚度、阻尼与试验数据"),
    "stepCount": ("连续台阶数",),
    "stepRise": ("台阶高度", "特殊台阶说明"),
    "stepDrop": ("台阶高度", "特殊台阶说明"),
    "stepRun": ("踏步深度", "特殊台阶说明"),
    "lastRise19": ("特殊台阶说明", "台阶高度"),
    "lastRise20": ("特殊台阶说明", "台阶高度"),
    "gap19": ("特殊台阶说明", "踏步深度"),
    "gap20": ("特殊台阶说明", "踏步深度"),
    "firstRiserX": ("起点、平台与出口",),
    "firstDropX": ("起点、平台与出口",),
    "topLanding": ("起点、平台与出口",),
    "landingRun": ("起点、平台与出口",),
    "downEntryX": ("起点、平台与出口",),
    "stop_time_s": ("指定的建模与仿真设置",),
    "output_interval_s": ("指定的建模与仿真设置",),
    "max_step_s": ("指定的建模与仿真设置",),
    "tolerance": ("指定的建模与仿真设置",),
    "求解器": ("指定的建模与仿真设置",),
    "stopTime": ("指定的建模与仿真设置",),
    "outputInterval": ("指定的建模与仿真设置",),
    "maxStep": ("指定的建模与仿真设置",),
    "solverName": ("指定的建模与仿真设置",),
}


def _nums_close(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return math.isclose(float(a), float(b), rel_tol=1e-7, abs_tol=1e-9)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_nums_close(x, y) for x, y in zip(a, b))
    return a == b


def attr_path_to_spec_fields(path: str, ir: VehicleModelIR | None = None) -> set[str]:
    """Map a canonical SysML attribute path (e.g. ``frontPair.radius``) to affected spec-table field names."""
    parts = [p for p in str(path).split(".") if p]
    if len(parts) != 2:
        return set()
    owner, attr = parts
    out: set[str] = set()
    if attr in _PARAM_KEY_TO_SPEC_FIELDS:
        out.update(_PARAM_KEY_TO_SPEC_FIELDS[attr])
    if owner in ("environment", "terrain"):
        if attr in ("rises", "drops", "upRises", "downDrops"):
            out.update(("台阶高度", "特殊台阶说明"))
        elif attr in ("gaps", "upGaps", "downGaps"):
            out.update(("踏步深度", "特殊台阶说明"))
        elif attr in ("faces", "levels", "terrainType", "flatZ"):
            out.update(("连续台阶数", "台阶高度", "踏步深度", "起点、平台与出口", "特殊台阶说明"))
        return out
    if owner in ("chassis", "solver"):
        return out
    wheel = next((w for w in (ir.wheels if ir else []) if w.id == owner), None)
    if wheel is not None:
        is_aux = wheel.role == "auxiliary"
        if attr == "radius":
            out.add("辅助轮外径" if is_aux else "主轮外径")
        elif attr == "torqueLimit":
            out.add("辅助驱动额定扭矩" if is_aux else "主驱动额定扭矩")
        elif attr in ("dx", "dz"):
            out.update(("轮轴安装位置（可填轴距和高低差）", "轮轴安装位置（轴距与高低差）"))
        elif attr in ("wheelInertia", "wheelMass"):
            out.update(("轮组转动惯量", "部件质量明细"))
        elif attr in ("driven", "role"):
            out.add("轮组清单与驱动分配")
        return out
    mech = next((m for m in (ir.mechanisms if ir else []) if m.id == owner), None)
    if mech is not None:
        if mech.kind == "SwingArm":
            if attr in ("dx", "dz", "armDx", "armDz"):
                out.add("摆臂安装位置与臂长")
            elif attr in ("phiMinDeg", "phiMaxDeg", "phiInitDeg"):
                out.add("摆臂起始姿态与工作摆角")
            elif attr in ("maxTorque", "maxOmega"):
                out.add("摆臂驱动扭矩与速度")
            elif attr in ("armMass", "armInertia"):
                out.add("部件质量明细")
        else:
            if attr in ("sMin", "sMax", "sInit", "dx", "dz", "axisX", "axisZ"):
                out.add("伸缩长度与行程")
            elif attr in ("maxForce", "maxSpeed"):
                out.add("伸缩驱动推力与速度")
            elif attr in ("sliderMass", "sliderInertia"):
                out.add("部件质量明细")
        return out
    # Fallback when IR doesn't know owner (e.g. deleted wheel/mech)
    if attr == "radius":
        out.update(("主轮外径", "辅助轮外径"))
    elif attr == "torqueLimit":
        out.update(("主驱动额定扭矩", "辅助驱动额定扭矩"))
    elif attr in ("dx", "dz"):
        out.update(("轮轴安装位置（可填轴距和高低差）", "轮轴安装位置（轴距与高低差）"))
    return out


def _detect_modified_spec_fields(
    ir: VehicleModelIR,
    new_params: dict[str, Any],
    base_params: dict[str, Any] | None,
    modified_attr_paths: list[str] | set[str] | tuple[str, ...] | None = None,
) -> set[str]:
    """Identify which ``字段清单`` field names have diverged in ``model.sysml`` vs *base_params*."""
    changed: set[str] = set()
    for p in modified_attr_paths or ():
        changed.update(attr_path_to_spec_fields(str(p), ir))

    if not isinstance(base_params, dict) or not base_params:
        return changed

    # 1. Top-level scalar keys
    for key, fnames in _PARAM_KEY_TO_SPEC_FIELDS.items():
        if key in new_params and key in base_params:
            if not _nums_close(new_params[key], base_params[key]):
                changed.update(fnames)

    # 2. Structured 轮组 comparison
    new_wheels = new_params.get("轮组")
    base_wheels = base_params.get("轮组")
    if isinstance(new_wheels, list) and isinstance(base_wheels, list):
        new_by_id = {str(w["id"]): w for w in new_wheels if isinstance(w, dict) and w.get("id")}
        base_by_id = {str(w["id"]): w for w in base_wheels if isinstance(w, dict) and w.get("id")}
        if set(new_by_id) != set(base_by_id):
            changed.update((
                "轮组清单与驱动分配", "主轮外径", "辅助轮外径",
                "轮轴安装位置（可填轴距和高低差）", "轮轴安装位置（轴距与高低差）",
                "主驱动额定扭矩", "辅助驱动额定扭矩", "轮组转动惯量", "轮地摩擦系数",
            ))
        for wid in set(new_by_id) & set(base_by_id):
            nw, bw = new_by_id[wid], base_by_id[wid]
            for wk in ("radius", "dx", "dz", "torqueLimit", "wheelMass", "wheelInertia",
                       "frictionMu", "contactK", "contactC", "slipScale", "driven", "role"):
                if wk in nw and wk in bw and not _nums_close(nw[wk], bw[wk]):
                    changed.update(attr_path_to_spec_fields(f"{wid}.{wk}", ir))
    elif isinstance(new_wheels, list) and not isinstance(base_wheels, list):
        # Backend switched from V13Planar -> V13MultiBody
        changed.update((
            "轮组清单与驱动分配", "主轮外径", "辅助轮外径",
            "轮轴安装位置（可填轴距和高低差）", "轮轴安装位置（轴距与高低差）",
            "主驱动额定扭矩", "辅助驱动额定扭矩", "轮组转动惯量", "轮地摩擦系数",
        ))

    # 3. Structured 机构 comparison
    new_mechs = new_params.get("机构") or []
    base_mechs = base_params.get("机构") or []
    if isinstance(new_mechs, list) and isinstance(base_mechs, list):
        nm_by_id = {str(m["id"]): m for m in new_mechs if isinstance(m, dict) and m.get("id")}
        bm_by_id = {str(m["id"]): m for m in base_mechs if isinstance(m, dict) and m.get("id")}
        if set(nm_by_id) != set(bm_by_id):
            changed.update((
                "摆臂安装位置与臂长", "摆臂起始姿态与工作摆角", "摆臂驱动扭矩与速度",
                "伸缩长度与行程", "伸缩驱动推力与速度",
            ))
        for mid in set(nm_by_id) & set(bm_by_id):
            nm, bm = nm_by_id[mid], bm_by_id[mid]
            for mk in set(nm) & set(bm):
                if mk in ("id", "名称", "类型", "挂载点", "控制模式", "动作策略"):
                    continue
                if not _nums_close(nm[mk], bm[mk]):
                    changed.update(attr_path_to_spec_fields(f"{mid}.{mk}", ir))

    # 4. Structured 地形 comparison
    new_t = new_params.get("地形")
    base_t = base_params.get("地形")
    if isinstance(new_t, dict) and isinstance(base_t, dict):
        if new_t.get("类型") != base_t.get("类型"):
            changed.update(("连续台阶数", "台阶高度", "踏步深度", "起点、平台与出口", "特殊台阶说明"))
        for tk in set(new_t) | set(base_t):
            if tk == "类型":
                continue
            if not _nums_close(new_t.get(tk), base_t.get(tk)):
                changed.update(attr_path_to_spec_fields(f"environment.{tk}", ir))

    return changed


def _concrete_str(val: Any) -> str | None:
    if isinstance(val, str):
        s = val.strip()
        if s and s.lower() not in {"未知", "不详", "待定", "待核", "待补", "待确认", "未给", "未提供", "未指定", "不适用", "无", "同上", "见上", "-", "—", "n/a", "null"}:
            return s
    return None


def _remap_id_list(raw_refs: Any, remap: dict[str, str], valid_ids: set[str]) -> list[str]:
    if not isinstance(raw_refs, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_refs:
        if not isinstance(item, str) or not item.strip():
            continue
        mapped = remap.get(item.strip(), item.strip())
        if mapped in valid_ids and mapped not in seen:
            seen.add(mapped)
            out.append(mapped)
    return out


def ir_to_derived_design(
    ir: VehicleModelIR,
    audit: SpecAudit | dict[str, Any] | None = None,
    base_design: dict[str, Any] | None = None,
    *,
    modified_attr_paths: list[str] | set[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Derive a V14-contract design JSON from ``VehicleModelIR`` + ``SpecAudit`` (G5).

    Guarantees:
    - Populates ``入模数值参数`` (including V14 required ``轮组[].部件编号`` and ``轮组[].每轮额定扭矩``).
    - Rebuilds ``整车设计.部件`` AND ``整车设计.连接`` strictly from IR equivalent groups (eliminating
      merged-away legacy part/connection IDs such as ``P4``/``P6``/``J2``/``J4``).
    - Remaps/prunes references in ``空间布置`` / ``质量与惯量`` / ``驱动与工作方式`` / ``仿真表达`` to
      equivalent group short names so derived designs pass ``design_contract.assess_design``.
    - Marks workbench-modified ``字段清单`` rows with ``以 model.sysml 为准`` without rewriting combined
      text values, allowing numeric cross-checks to defer cleanly to ``model.sysml``.
    """
    audit_obj = audit if isinstance(audit, SpecAudit) else SpecAudit.from_dict(audit)
    raw_base = base_design if isinstance(base_design, dict) else {}
    if "设计版本" in raw_base and isinstance(raw_base["设计版本"], dict):
        raw_base = raw_base["设计版本"].get("整车候选") or raw_base
    elif "整车候选" in raw_base and isinstance(raw_base["整车候选"], dict):
        raw_base = raw_base["整车候选"]

    base_params_before = deepcopy(raw_base.get("入模数值参数")) if isinstance(raw_base.get("入模数值参数"), dict) else None
    derived: dict[str, Any] = deepcopy(raw_base)
    derived["设计合同版本"] = "v14"

    narrative = audit_obj.narrative or {}
    if not _concrete_str(derived.get("任务摘要")):
        derived["任务摘要"] = _concrete_str(narrative.get("task_summary")) or _concrete_str(ir.doc) or ir.package_name
    if derived.get("业务时限") != "未指定" and not _concrete_str(derived.get("业务时限")):
        derived["业务时限"] = _concrete_str(narrative.get("business_time_limit")) or "未指定"
    if derived.get("最低速度") != "未指定" and not _concrete_str(derived.get("最低速度")):
        derived["最低速度"] = _concrete_str(narrative.get("min_speed")) or "未指定"
    if not isinstance(derived.get("需澄清事项"), list):
        derived["需澄清事项"] = deepcopy(narrative.get("clarifications") or [])
    if not isinstance(derived.get("适用条件与未知"), list):
        derived["适用条件与未知"] = deepcopy(narrative.get("applicability_and_unknowns") or [])

    # Build equivalent-group part map & short_name remapping
    design_block = derived.get("整车设计")
    if not isinstance(design_block, dict):
        design_block = {}
        derived["整车设计"] = design_block
    orig_conns_by_short: dict[str, dict[str, Any]] = {}
    if isinstance(design_block.get("连接"), list):
        for row in design_block["连接"]:
            if isinstance(row, dict) and isinstance(row.get("编号"), str) and row["编号"].strip():
                orig_conns_by_short[row["编号"].strip()] = row

    part_audit = audit_obj.part_audit or {}
    wheel_audit = audit_obj.wheel_audit or {}
    conn_audit = audit_obj.connection_audit or {}

    part_short_by_id: dict[str, str] = {ir.chassis.id: ir.chassis.short_name}
    part_kind_by_id: dict[str, str] = {ir.chassis.id: "Chassis"}
    part_remap: dict[str, str] = {ir.chassis.short_name: ir.chassis.short_name}

    if ir.payload is not None:
        part_short_by_id[ir.payload.id] = ir.payload.short_name
        part_kind_by_id[ir.payload.id] = "Payload"
        part_remap[ir.payload.short_name] = ir.payload.short_name
        for mem in ir.payload.equivalent_members:
            part_remap[str(mem)] = ir.payload.short_name
    for w in ir.wheels:
        part_short_by_id[w.id] = w.short_name
        part_kind_by_id[w.id] = "Wheel"
        part_remap[w.short_name] = w.short_name
        for mem in w.equivalent_members:
            part_remap[str(mem)] = w.short_name
        wa = wheel_audit.get(w.short_name, {}) if isinstance(wheel_audit, dict) else {}
        for mem in wa.get("equivalent_members") or []:
            part_remap[str(mem)] = w.short_name
        pa = part_audit.get(w.short_name, {}) if isinstance(part_audit, dict) else {}
        for mem in pa.get("equivalent_members") or []:
            part_remap[str(mem)] = w.short_name
    for m in ir.mechanisms:
        part_short_by_id[m.id] = m.short_name
        part_kind_by_id[m.id] = m.kind
        part_remap[m.short_name] = m.short_name

    # 1. Rebuild 整车设计.部件
    parts_list: list[dict[str, Any]] = []

    def _part_row(short_name: str, name: str, count: int, mount_note: str) -> dict[str, Any]:
        pa = part_audit.get(short_name, {}) if isinstance(part_audit, dict) else {}
        loc = _concrete_str(pa.get("mount_location")) or _concrete_str(pa.get("location_note")) or mount_note
        basis = _concrete_str(pa.get("basis"))
        if not basis and isinstance(pa.get("bases"), list):
            basis = "；".join(b for b in (_concrete_str(x) for x in pa["bases"]) if b) or None
        return {
            "编号": short_name,
            "名称": _concrete_str(name) or short_name,
            "数量": max(1, int(count)),
            "安装位置": loc,
            "依据": basis or "来自 model.sysml 唯一数值正本",
        }

    parts_list.append(_part_row(ir.chassis.short_name, ir.chassis.zh_name or "车架总成", 1, "整车主基准体"))
    if ir.payload is not None:
        parts_list.append(_part_row(ir.payload.short_name, ir.payload.zh_name or "任务载荷", ir.payload.equivalent_count, "固连于车架"))
    for w in ir.wheels:
        parts_list.append(_part_row(w.short_name, w.zh_name or w.id, w.equivalent_count, f"挂载于 {w.mount}"))
    for m in ir.mechanisms:
        parts_list.append(_part_row(m.short_name, m.zh_name or m.id, 1, f"挂载于 {m.mount}"))
    design_block["部件"] = parts_list

    # 2. Rebuild 整车设计.连接 strictly by IR equivalent groups (G5)
    wheel_by_id = {w.id: w for w in ir.wheels}
    mech_by_id = {m.id: m for m in ir.mechanisms}
    conns_list: list[dict[str, Any]] = []
    conn_remap: dict[str, str] = {}
    for conn in ir.connections:
        src_short = part_short_by_id.get(conn.source_part)
        tgt_short = part_short_by_id.get(conn.target_part)
        if not src_short or not tgt_short or src_short == tgt_short:
            continue
        ca = conn_audit.get(conn.short_name, {}) if isinstance(conn_audit, dict) else {}
        merged_mems: list[str] = [conn.short_name]
        for mem in (*(conn.merged_members or []), *(ca.get("merged_members") or [])):
            ms = str(mem).strip()
            if ms and ms not in merged_mems:
                merged_mems.append(ms)
        for ms in merged_mems:
            conn_remap[ms] = conn.short_name

        orig_c = None
        for ms in merged_mems:
            if ms in orig_conns_by_short:
                orig_c = orig_conns_by_short[ms]
                break
        orig_c = orig_c or {}

        tgt_kind = part_kind_by_id.get(conn.target_part, "")
        if conn.joint_type == "PrismaticJoint":
            default_jtype = "直线伸缩移动副"
            default_dof = "沿伸缩轴 1 个平动自由度"
            m_obj = mech_by_id.get(conn.target_part)
            default_limit = (
                f"安装于 {src_short}.{conn.source_port}，行程由 model.sysml 伸缩限位确定"
                if m_obj is not None
                else f"安装于 {src_short}.{conn.source_port}"
            )
            default_drive = f"直线伺服/直驱作动；反作用力传递至 {src_short}"
        elif conn.joint_type == "RevoluteJoint" and tgt_kind == "SwingArm":
            default_jtype = "摆臂转动副"
            default_dof = "绕横向 y 轴 1 个转动自由度"
            default_limit = f"铰接于 {src_short}.{conn.source_port}，摆角限位由 model.sysml 确定"
            default_drive = f"摆臂驱动作动；反作用力矩传递至 {src_short}"
        elif conn.joint_type == "RevoluteJoint":
            default_jtype = "转动副"
            default_dof = "绕横向 y 轴 1 个转动自由度"
            w_obj = wheel_by_id.get(conn.target_part)
            default_limit = f"安装于 {src_short}.{conn.source_port}，连续 360° 滚动无角度限位"
            if w_obj is not None and not w_obj.driven:
                default_drive = f"纯从动无驱动；支反力传递至 {src_short}"
            else:
                default_drive = f"轮组主动驱动；反作用力矩传递至 {src_short}"
        else:
            default_jtype = "刚性连接"
            default_dof = "0 自由度刚性固连"
            default_limit = f"固连于 {src_short}.{conn.source_port}，无相对位移"
            default_drive = f"不驱动；重力与惯性反作用传递至 {src_short}"

        ca_drives = [d for d in (_concrete_str(x) for x in (ca.get("drive_and_reaction_notes") or [])) if d]
        ca_bases = [b for b in (_concrete_str(x) for x in (ca.get("bases") or [])) if b]

        conns_list.append({
            "编号": conn.short_name,
            "端点": [src_short, tgt_short],
            "端点端口": [conn.source_port, conn.target_port],
            "关节类型": _concrete_str(orig_c.get("关节类型")) or default_jtype,
            "转轴与自由度": _concrete_str(orig_c.get("转轴与自由度")) or default_dof,
            "驱动与反作用": _concrete_str(orig_c.get("驱动与反作用")) or (ca_drives[0] if ca_drives else default_drive),
            "连接与运动": _concrete_str(orig_c.get("连接与运动")) or f"{src_short}.{conn.source_port} 连接 {tgt_short}.{conn.target_port}（{default_jtype}）",
            "安装与限位": _concrete_str(orig_c.get("安装与限位")) or default_limit,
            "依据": _concrete_str(orig_c.get("依据")) or (ca_bases[0] if ca_bases else "来自 model.sysml 等效组连接重建"),
        })
    design_block["连接"] = conns_list

    # 3. Remap & prune remaining 4 design groups so zero deleted/pre-merge IDs survive (G5)
    valid_part_ids = {p["编号"] for p in parts_list}
    valid_link_ids = {c["编号"] for c in conns_list}
    valid_all_ids = valid_part_ids | valid_link_ids
    combined_remap = {**part_remap, **conn_remap}
    eng_notes = audit_obj.engineering_notes if isinstance(audit_obj.engineering_notes, dict) else {}

    def _clean_group(
        group_key: str,
        note_key: str,
        ref_key: str,
        remap_tbl: dict[str, str],
        allowed: set[str],
        required_text_keys: tuple[str, ...],
        fallback_row: dict[str, Any],
    ) -> list[dict[str, Any]]:
        raw_rows = design_block.get(group_key)
        if not isinstance(raw_rows, list) or not raw_rows:
            raw_rows = deepcopy(eng_notes.get(note_key) or [])
        cleaned: list[dict[str, Any]] = []
        for row in raw_rows:
            if not isinstance(row, dict):
                continue
            refs = _remap_id_list(row.get(ref_key), remap_tbl, allowed)
            if not refs:
                continue
            new_row = dict(row)
            new_row[ref_key] = refs
            for tk in required_text_keys:
                if not _concrete_str(new_row.get(tk)):
                    new_row[tk] = fallback_row[tk]
            cleaned.append(new_row)
        return cleaned or [fallback_row]

    design_block["空间布置"] = _clean_group(
        "空间布置",
        "spatial_layout",
        "涉及部件",
        part_remap,
        valid_part_ids,
        ("基准", "位置与范围", "依据"),
        {
            "涉及部件": [p["编号"] for p in parts_list],
            "基准": "车架质心与地面坐标系",
            "位置与范围": "部件空间坐标以 model.sysml 属性为准",
            "依据": "来自 model.sysml 唯一数值正本",
        },
    )
    design_block["质量与惯量"] = _clean_group(
        "质量与惯量",
        "mass_and_inertia",
        "涉及部件",
        part_remap,
        valid_part_ids,
        ("计重口径", "质量与质心惯量", "依据"),
        {
            "涉及部件": [p["编号"] for p in parts_list],
            "计重口径": "整车总质量口径（子体质量与平行轴惯量由物理校验器扣减）",
            "质量与质心惯量": "整车与轮组质量惯量以 model.sysml 属性为准",
            "依据": "来自 model.sysml 唯一数值正本",
        },
    )
    design_block["驱动与工作方式"] = _clean_group(
        "驱动与工作方式",
        "drive_and_operation",
        "作用对象",
        combined_remap,
        valid_all_ids,
        ("任务阶段", "动作与条件", "依据"),
        {
            "任务阶段": "全行程通行",
            "作用对象": [w.short_name for w in ir.wheels] or [ir.chassis.short_name],
            "动作与条件": "主动轮组按既定控制策略驱动并通过地形",
            "依据": "来自 model.sysml 唯一数值正本",
        },
    )
    design_block["仿真表达"] = _clean_group(
        "仿真表达",
        "simulation_expression",
        "对象",
        combined_remap,
        valid_all_ids,
        ("模型表达", "设计或近似", "依据"),
        {
            "对象": [p["编号"] for p in parts_list],
            "模型表达": f"采用 {ir.backend_hint} 二维纵向等效刚体动力学模型",
            "设计或近似": "左右对称轮组按等效组建模，数值以 model.sysml 为准",
            "依据": "来自 model.sysml 唯一数值正本",
        },
    )

    # Hydrate 所需观测 & 完成判据 if missing (ensuring standalone SysML export passes contract)
    if not isinstance(derived.get("所需观测"), list) or not derived["所需观测"]:
        raw_obs = deepcopy(eng_notes.get("required_observations") or [])
        if isinstance(raw_obs, list) and raw_obs:
            derived["所需观测"] = raw_obs
        else:
            derived["所需观测"] = [
                {
                    "编号": "O1",
                    "变量": "车体质心纵向位移 xBody",
                    "对象": ir.chassis.short_name,
                    "单位或口径": "m",
                }
            ]
    if not isinstance(derived.get("完成判据"), list) or not derived["完成判据"]:
        raw_crit = deepcopy(audit_obj.mission_criteria or [])
        obs_ids = [r["编号"] for r in derived["所需观测"] if isinstance(r, dict) and _concrete_str(r.get("编号"))]
        valid_obs_set = set(obs_ids)
        usable_crit = [
            c for c in raw_crit
            if isinstance(c, dict)
            and _concrete_str(c.get("任务阶段"))
            and _concrete_str(c.get("判据"))
            and _concrete_str(c.get("依据"))
            and isinstance(c.get("观测编号"), list)
            and c["观测编号"]
            and set(c["观测编号"]).issubset(valid_obs_set)
        ]
        if usable_crit:
            derived["完成判据"] = usable_crit
        else:
            derived["完成判据"] = [
                {
                    "任务阶段": "全程完成",
                    "判据": "按 model.sysml 需求定义与轨迹判读结论完成任务且数值可信",
                    "观测编号": [obs_ids[0]] if obs_ids else ["O1"],
                    "依据": "来自 model.sysml 需求验证层",
                }
            ]

    # 4. Populate 入模数值参数 directly from SysML IR
    params = ir_to_pseudo_model_params(ir, audit=audit_obj)
    derived["入模数值参数"] = params

    # 5. Mark workbench-modified 字段清单 rows with "以 model.sysml 为准" WITHOUT rewriting combined text (G5)
    changed_fields = _detect_modified_spec_fields(
        ir,
        params,
        base_params_before,
        modified_attr_paths=modified_attr_paths,
    )
    if isinstance(derived.get("字段清单"), list) and changed_fields:
        for row in derived["字段清单"]:
            if not isinstance(row, dict):
                continue
            fname = row.get("字段名")
            if isinstance(fname, str) and fname in changed_fields:
                row["数值基准"] = _SYSML_AUTHORITATIVE_TAG
                row["工作台已修改"] = True
                basis_old = row.get("依据与假设")
                if isinstance(basis_old, str):
                    if _SYSML_AUTHORITATIVE_TAG not in basis_old:
                        row["依据与假设"] = (
                            f"{basis_old.rstrip('；;。 ')}（工作台已修改，{_SYSML_AUTHORITATIVE_TAG}）"
                            if basis_old.strip()
                            else f"工作台已修改，{_SYSML_AUTHORITATIVE_TAG}"
                        )
                elif basis_old is None:
                    row["依据与假设"] = f"工作台已修改，{_SYSML_AUTHORITATIVE_TAG}"
                # Strictly DO NOT rewrite row["候选值"] (preserves combined text verbatim!)

    return derived


def _render_planar_wrapper(params: dict[str, Any], model_name: str = "V13AssembledVehicle") -> str:
    """Deterministically build the frozen V13Planar.Vehicle Modelica wrapper from evaluated parameters."""
    def _r(key: str, default: float = 0.0) -> str:
        val = float(params.get(key, default))
        if val == 0.0:
            val = 0.0
        txt = repr(val)
        if "." not in txt and "e" not in txt and "E" not in txt:
            txt += ".0"
        return txt

    step_count = int(round(float(params["stepCount"])))
    lines = [
        f"model {model_name}",
        f"  parameter Real bodyMass = {_r('bodyMass')};",
        f"  parameter Real radiusMain = {_r('radiusMain')};",
        f"  parameter Real radiusNose = {_r('radiusNose')};",
        f"  parameter Real axleXNose = {_r('axleXNose')};",
        f"  parameter Real axleZNose = {_r('axleZNose')};",
        f"  parameter Real axleXFront = {_r('axleXFront')};",
        f"  parameter Real axleXRear = {_r('axleXRear')};",
        f"  parameter Real wheelInertiaNose = {_r('wheelInertiaNose')};",
        f"  parameter Real wheelInertiaMain = {_r('wheelInertiaMain')};",
        f"  parameter Real lockedPitchInertia = {_r('lockedPitchInertia')};",
        f"  parameter Real torqueLimitMain = {_r('torqueLimitMain')};",
        f"  parameter Real torqueLimitNose = {_r('torqueLimitNose')};",
        f"  parameter Real speedTarget = {_r('speedTarget')};",
        f"  parameter Real speedScale = {_r('speedScale')};",
        f"  parameter Real contactK = {_r('contactK')};",
        f"  parameter Real contactC = {_r('contactC')};",
        f"  parameter Real frictionMu = {_r('frictionMu')};",
        f"  parameter Real slipScale = {_r('slipScale')};",
        f"  parameter Real initialBodyZ = {_r('initialBodyZ')};",
        f"  parameter Integer stepCount = {step_count};",
        f"  parameter Real stepRise = {_r('stepRise')};",
        f"  parameter Real stepRun = {_r('stepRun')};",
        f"  parameter Real lastRise19 = {_r('lastRise19', float(params.get('stepRise', 0.08)))};",
        f"  parameter Real lastRise20 = {_r('lastRise20', float(params.get('stepRise', 0.08)))};",
        f"  parameter Real gap19 = {_r('gap19', float(params.get('stepRun', 0.28)))};",
        f"  parameter Real gap20 = {_r('gap20', float(params.get('stepRun', 0.28)))};",
        f"  parameter Real firstRiserX = {_r('firstRiserX')};",
        f"  parameter Real lastRiserX = {_r('lastRiserX')};",
        f"  parameter Real topLanding = {_r('topLanding')};",
        f"  parameter Real downEntryX = {_r('downEntryX')};",
        f"  parameter Real upExitX = {_r('upExitX')};",
        f"  parameter Real downExitX = {_r('downExitX')};",
        f"  parameter Real gravity = {_r('gravity', 9.81)};",
        f"  parameter Real bodyDamping = {_r('bodyDamping', 0.0)};",
        f"  parameter Real pitchDamping = {_r('pitchDamping', 0.0)};",
        "  parameter Integer nFaces = 2*stepCount;",
        "  parameter Real terrainFaces[2*stepCount] = V13Planar.mirrorFaces(firstRiserX, cat(1, fill(stepRun, stepCount - 3), {gap19, gap20}), downEntryX);",
        "  parameter Real terrainLevels[2*stepCount + 1] = V13Planar.mirrorLevels(cat(1, fill(stepRise, stepCount - 2), {lastRise19, lastRise20}));",
        "",
        "  V13Planar.Vehicle vehicle(",
        "    nWheels=3,",
        "    nFaces=nFaces,",
        "    terrainFaces=terrainFaces,",
        "    terrainLevels=terrainLevels,",
        "    bodyMass=bodyMass,",
        "    lockedPitchInertia=lockedPitchInertia,",
        "    axleX={axleXNose, axleXFront, axleXRear},",
        "    axleZ={axleZNose, 0.0, 0.0},",
        "    radius={radiusNose, radiusMain, radiusMain},",
        "    wheelInertia={wheelInertiaNose, wheelInertiaMain, wheelInertiaMain},",
        "    contactK=contactK,",
        "    contactC=contactC,",
        "    frictionMu=frictionMu,",
        "    slipScale=slipScale,",
        "    gravity=gravity,",
        "    bodyDamping=bodyDamping,",
        "    pitchDamping=pitchDamping,",
        "    initialBodyX=0.0,",
        "    initialBodyZ=initialBodyZ,",
        "    initialPitch=0.0,",
        "    initialVx=0.0,",
        "    initialVz=0.0,",
        "    initialPitchRate=0.0,",
        "    initialOmega={0.0, 0.0, 0.0});",
        "",
        "  Real xBody = vehicle.bodyX;",
        "  Real zBody = vehicle.bodyZ;",
        "  Real pitch = vehicle.pitch;",
        "  Real xNose = vehicle.x[1];",
        "  Real zNose = vehicle.z[1];",
        "  Real xFront = vehicle.x[2];",
        "  Real zFront = vehicle.z[2];",
        "  Real xRear = vehicle.x[3];",
        "  Real zRear = vehicle.z[3];",
        "  Real noseFrontHeight = vehicle.z[1] - vehicle.z[2];",
        "  Real normalFront = vehicle.contactNormal[2];",
        "  Real normalRear = vehicle.contactNormal[3];",
        "  Real topSupportFront = vehicle.topSupport[2];",
        "  Real topSupportRear = vehicle.topSupport[3];",
        "  Real supportStepFront = vehicle.supportStep[2];",
        "  Real supportStepRear = vehicle.supportStep[3];",
        "  Real maxPenetrationRatio = vehicle.maxCompressionRatio;",
        "  Real maxCenterIntrusion = vehicle.maxCenterIntrusion;",
        "  Real energyResidualRatio = vehicle.energyResidualRatio;",
        "  Real torqueNose = torqueLimitNose * min(max((speedTarget - radiusNose * vehicle.omega[1]) / speedScale, -1.0), 1.0);",
        "  Real torqueFront = torqueLimitMain * min(max((speedTarget - radiusMain * vehicle.omega[2]) / speedScale, -1.0), 1.0);",
        "  Real torqueRear = torqueLimitMain * min(max((speedTarget - radiusMain * vehicle.omega[3]) / speedScale, -1.0), 1.0);",
        "  Real contactXFront = vehicle.contactX[2];",
        "  Real contactXRear = vehicle.contactX[3];",
        "  Real contactZFront = vehicle.contactZ[2];",
        "  Real contactZRear = vehicle.contactZ[3];",
        "  Real contactUpFront = vehicle.contactUp[2];",
        "  Real contactUpRear = vehicle.contactUp[3];",
        "  Real penetrationNose = vehicle.compression[1];",
        "  Real penetrationFront = vehicle.compression[2];",
        "  Real penetrationRear = vehicle.compression[3];",
        "  Real centerIntrusionNose = vehicle.centerIntrusion[1];",
        "  Real centerIntrusionFront = vehicle.centerIntrusion[2];",
        "  Real centerIntrusionRear = vehicle.centerIntrusion[3];",
        "  Real wheelBottomNose = vehicle.z[1] - radiusNose;",
        "  Real wheelBottomFront = vehicle.z[2] - radiusMain;",
        "  Real wheelBottomRear = vehicle.z[3] - radiusMain;",
        "  Real mechanicalEnergy = vehicle.mechanicalEnergy;",
        "  Real driveWork = vehicle.driveWork;",
        "  Real dissipatedEnergy = vehicle.dissipatedEnergy;",
        "",
        "equation",
        "  vehicle.driveTorque[1] = torqueNose;",
        "  vehicle.driveTorque[2] = torqueFront;",
        "  vehicle.driveTorque[3] = torqueRear;",
        f"end {model_name};",
    ]
    return "\n".join(lines) + "\n"


def _default_wheel_only_control_sections(ir: VehicleModelIR) -> tuple[str, str]:
    """Deterministic fallback traction control sections for wheel-only V13MultiBody vehicles."""
    var_lines: list[str] = [
        "  Real vTargetRamp;",
    ]
    eq_lines: list[str] = [
        "  vTargetRamp = speedTarget * noEvent(min(1.0, max(0.0, time / 1.0)));",
    ]
    for w in ir.wheels:
        if not w.driven:
            continue
        wid = w.id
        var_lines.extend([
            f"  Real {wid}_fnFilt(start=0.0, fixed=true);",
            f"  V13ControlPrimitives.TractionWheelDrive drv_{wid}(",
            f"    radius={wid}_radius,",
            f"    torqueLimit={wid}_torqueLimit,",
            f"    frictionMu={wid}_frictionMu,",
            "    maxFrictionUtil=0.85,",
            "    kpVel=300.0,",
            "    kvSpin=40.0,",
            "    minAirborneTorque=0.5,",
            "    fnRef=50.0,",
            "    smoothWidth=1.0);",
        ])
        eq_lines.extend([
            f"  der({wid}_fnFilt) = ({wid}.contactNormal - {wid}_fnFilt) / 0.05;",
            f"  drv_{wid}.vTarget = vTargetRamp;",
            f"  drv_{wid}.vActual = {wid}.vx;",
            f"  drv_{wid}.omegaCW = {wid}.omegaCW;",
            f"  drv_{wid}.fn = {wid}_fnFilt;",
            f"  {wid}_cmdTorque = drv_{wid}.torque;",
        ])
    return "\n".join(var_lines), "\n".join(eq_lines)


def _mo_declared_cmd_vars(mo_text: str | None) -> set[str] | None:
    """Extract locked skeleton ``Real <id>_cmd...;`` command variables declared in *mo_text*."""
    if not mo_text or "V13_AI_CONTROL_VARS_BEGIN" not in mo_text:
        return None
    return set(re.findall(r"\bReal\s+([A-Za-z_][A-Za-z0-9_]*_(?:cmdTorque|cmdDeg|cmdS|cmdForce))\s*;", mo_text))


def _expected_cmd_vars(ir: VehicleModelIR, audit_dict: dict[str, Any] | None = None) -> set[str]:
    expected: set[str] = set()
    for w in ir.wheels:
        if w.driven:
            expected.add(f"{w.id}_cmdTorque")
    mech_audit = (audit_dict or {}).get("mechanism_audit", {}) if isinstance(audit_dict, dict) else {}
    for m in ir.mechanisms:
        ma = mech_audit.get(m.short_name, {}) if isinstance(mech_audit, dict) else {}
        use_direct = isinstance(ma, dict) and ma.get("control_mode") == "直驱"
        if m.kind == "Slider":
            expected.add(f"{m.id}_cmdForce" if use_direct else f"{m.id}_cmdS")
        else:
            expected.add(f"{m.id}_cmdTorque" if use_direct else f"{m.id}_cmdDeg")
    return expected


def detect_structural_changes(
    ir: VehicleModelIR,
    *,
    baseline_ir: VehicleModelIR | None = None,
    baseline_mo: str | None = None,
    baseline_manifest: dict[str, Any] | None = None,
    audit: dict[str, Any] | None = None,
    backend_switched: bool = False,
) -> dict[str, Any]:
    """Deterministically classify whether the current SysML requires numeric-only or structural/control-rewrite sync."""
    reasons: list[str] = []
    added_wheels: list[str] = []
    removed_wheels: list[str] = []
    changed_wheels: list[str] = []
    added_mechs: list[str] = []
    removed_mechs: list[str] = []
    changed_mechs: list[str] = []
    added_conns: list[str] = []
    removed_conns: list[str] = []
    backend_changed = bool(backend_switched)

    if backend_switched:
        reasons.append("已确认从 V13Planar 切换至 V13MultiBody 物理后端，须重写多体控制区段。")

    cur_w = {w.id: (w.mount, bool(w.driven), w.role) for w in ir.wheels}
    cur_m = {m.id: (m.kind, m.mount) for m in ir.mechanisms}
    cur_c = {(c.joint_type, c.source_part, c.source_port, c.target_part, c.target_port) for c in ir.connections}

    if baseline_ir is not None:
        if ir.backend_hint != baseline_ir.backend_hint:
            backend_changed = True
            reasons.append(f"物理后端由 {baseline_ir.backend_hint} 变更为 {ir.backend_hint}。")
        base_w = {w.id: (w.mount, bool(w.driven), w.role) for w in baseline_ir.wheels}
        base_m = {m.id: (m.kind, m.mount) for m in baseline_ir.mechanisms}
        base_c = {(c.joint_type, c.source_part, c.source_port, c.target_part, c.target_port) for c in baseline_ir.connections}

        added_wheels = sorted(set(cur_w) - set(base_w))
        removed_wheels = sorted(set(base_w) - set(cur_w))
        for wid in sorted(set(cur_w) & set(base_w)):
            if cur_w[wid][:2] != base_w[wid][:2]:
                changed_wheels.append(wid)

        added_mechs = sorted(set(cur_m) - set(base_m))
        removed_mechs = sorted(set(base_m) - set(cur_m))
        for mid in sorted(set(cur_m) & set(base_m)):
            if cur_m[mid] != base_m[mid]:
                changed_mechs.append(mid)

        added_conns = sorted(f"{a}:{b}.{c}->{d}.{e}" for a, b, c, d, e in (cur_c - base_c))
        removed_conns = sorted(f"{a}:{b}.{c}->{d}.{e}" for a, b, c, d, e in (base_c - cur_c))
    elif isinstance(baseline_manifest, dict):
        if baseline_manifest.get("mapping_schema") == "confirmed_planar_v1" and ir.backend_hint == "V13MultiBody":
            backend_changed = True
            reasons.append("既有 manifest 为 V13Planar 平面模型，当前已切至 V13MultiBody。")
        elif isinstance(baseline_manifest.get("multibody_spec"), dict):
            spec = baseline_manifest["multibody_spec"]
            base_w = {
                w["id"]: (str(w.get("mount", "chassis")), bool(w.get("driven", True)))
                for w in spec.get("wheels", [])
                if isinstance(w, dict) and w.get("id")
            }
            base_m = {
                m["id"]: ("Slider" if m.get("type") == "直线伸缩" else "SwingArm", str(m.get("mount", "chassis")))
                for m in spec.get("mechanisms", [])
                if isinstance(m, dict) and m.get("id")
            }
            added_wheels = sorted(set(cur_w) - set(base_w))
            removed_wheels = sorted(set(base_w) - set(cur_w))
            for wid in sorted(set(cur_w) & set(base_w)):
                if (cur_w[wid][0], cur_w[wid][1]) != base_w[wid]:
                    changed_wheels.append(wid)
            added_mechs = sorted(set(cur_m) - set(base_m))
            removed_mechs = sorted(set(base_m) - set(cur_m))
            for mid in sorted(set(cur_m) & set(base_m)):
                if cur_m[mid] != base_m[mid]:
                    changed_mechs.append(mid)

    if added_wheels:
        reasons.append(f"新增轮组：{', '.join(added_wheels)}")
    if removed_wheels:
        reasons.append(f"删除轮组：{', '.join(removed_wheels)}")
    if changed_wheels:
        reasons.append(f"轮组挂载或主/从动属性变更：{', '.join(changed_wheels)}")
    if added_mechs:
        reasons.append(f"新增活动机构：{', '.join(added_mechs)}")
    if removed_mechs:
        reasons.append(f"删除活动机构：{', '.join(removed_mechs)}")
    if changed_mechs:
        reasons.append(f"活动机构类型或挂载变更：{', '.join(changed_mechs)}")

    # Also verify control-interface signature against baseline model.mo when in V13MultiBody
    if ir.backend_hint == "V13MultiBody" and baseline_mo is not None:
        mo_cmds = _mo_declared_cmd_vars(baseline_mo)
        exp_cmds = _expected_cmd_vars(ir, audit)
        if mo_cmds is None:
            reasons.append("既有 model.mo 不含 V13MultiBody 控制区段围栏，无法复用原控制段。")
        elif mo_cmds != exp_cmds:
            missing_c = sorted(exp_cmds - mo_cmds)
            extra_c = sorted(mo_cmds - exp_cmds)
            detail_parts = []
            if missing_c:
                detail_parts.append(f"新增指令接口 {', '.join(missing_c)}")
            if extra_c:
                detail_parts.append(f"移除指令接口 {', '.join(extra_c)}")
            reasons.append("控制接口集合与既有 model.mo 不匹配：" + "；".join(detail_parts))

    structure_changed = bool(
        added_wheels
        or removed_wheels
        or changed_wheels
        or added_mechs
        or removed_mechs
        or changed_mechs
        or added_conns
        or removed_conns
    )
    requires_rewrite = bool(backend_changed or reasons)
    if backend_changed:
        sync_mode = "backend_switch"
    elif requires_rewrite:
        sync_mode = "structural"
    else:
        sync_mode = "numeric"

    return {
        "structure_changed": structure_changed,
        "backend_changed": backend_changed,
        "requires_control_rewrite": requires_rewrite,
        "sync_mode": sync_mode,
        "reasons": reasons,
        "added_wheels": added_wheels,
        "removed_wheels": removed_wheels,
        "changed_wheels": changed_wheels,
        "added_mechanisms": added_mechs,
        "removed_mechanisms": removed_mechs,
        "changed_mechanisms": changed_mechs,
        "added_connections": added_conns,
        "removed_connections": removed_conns,
    }


def _migrate_planar_to_multibody_sysml(
    sysml_text: str,
    audit_dict: dict[str, Any] | None,
) -> tuple[str, dict[str, Any] | None, list[str]]:
    """Upgrade confirmed ``V13Planar`` SysML & audit to valid ``V13MultiBody`` parameters in memory."""
    notes: list[str] = []
    updated_sysml = _rewrite_backend_hint_in_sysml(sysml_text, "V13MultiBody")
    notes.append("已将 model.sysml 中的 @BackendHint 从 V13Planar 更新为 V13MultiBody。")

    updated_audit = deepcopy(audit_dict) if isinstance(audit_dict, dict) else None
    if isinstance(updated_audit, dict):
        updated_audit["backend_hint"] = "V13MultiBody"
        if isinstance(updated_audit.get("modeling_basis"), dict):
            updated_audit["modeling_basis"]["backend_hint"] = "V13MultiBody"
        notes.append("已同步更新 spec_audit.json 的 backend_hint 为 V13MultiBody。")

    ir_tmp = extract_ir(parse_sysml(updated_sysml))
    zero_mass_wheels = [w for w in ir_tmp.wheels if w.wheel_mass <= 0.0]
    if zero_mass_wheels:
        # Allocate conservative positive wheel masses (<= 20% of total bodyMass in sum) in ONE atomic batch
        total_cap = max(0.5, 0.20 * float(ir_tmp.chassis.body_mass))
        proposals: list[tuple[str, float]] = []
        for w in zero_mass_wheels:
            est = 2.0 * float(w.wheel_inertia) / max(float(w.radius) ** 2, 1e-4)
            est = min(2.0, max(0.5, round(est, 4)))
            proposals.append((w.id, est))
        prop_sum = sum(m for _, m in proposals)
        scale = min(1.0, total_cap / prop_sum) if prop_sum > 0 else 1.0
        batch_edits: list[PatchEdit] = []
        eff_masses: list[tuple[str, float]] = []
        for wid, raw_m in proposals:
            eff_m = max(0.1, round(raw_m * scale, 4))
            batch_edits.append(PatchEdit.attribute(f"{wid}.wheelMass", eff_m))
            eff_masses.append((wid, eff_m))
        pr = apply_patch_batch(
            updated_sysml,
            batch_edits,
            audit=updated_audit,
            unlock_confirmed=True,
            allow_planar_symmetry_break=True,
        )
        if pr.status == "ok" and pr.sysml_text is not None:
            updated_sysml = pr.sysml_text
            if pr.audit is not None:
                updated_audit = pr.audit
            for wid, eff_m in eff_masses:
                notes.append(
                    f"V13Planar 轮组 {wid} 原 wheelMass=0.0（平动质量并入车架），迁至 V13MultiBody 后按等效自转惯量分配 wheelMass={eff_m} kg（总重 bodyMass 保持守恒，由物理校验器自动扣除车架净重）。"
                )
        else:
            raise ValueError(
                "V13Planar -> V13MultiBody 自动迁移轮组质量失败："
                + "；".join(e.get("message", str(e)) for e in pr.errors)
            )
    return updated_sysml, updated_audit, notes


def _library_entries(uses_primitives: bool, backend: str) -> list[dict[str, str]]:
    if backend == "V13Planar":
        names = ["V13Planar.mo"]
    else:
        names = ["V13Planar.mo", "V13MultiBody.mo"]
        if uses_primitives:
            names.append("V13ControlPrimitives.mo")
    entries: list[dict[str, str]] = []
    for fname in names:
        p = V14_MODULES_DIR / fname
        if not p.is_file():
            raise FileNotFoundError(f"缺少冻结 Modelica 元件库文件：{p}")
        entries.append({"filename": fname, "sha256": _sha256_bytes(p.read_bytes())})
    return entries


def _list_version_numbers(versions_root: Path) -> list[int]:
    if not versions_root.is_dir():
        return []
    nums: list[int] = []
    for item in versions_root.iterdir():
        if item.is_dir():
            m = re.fullmatch(r"v(\d+)", item.name)
            if m:
                nums.append(int(m.group(1)))
    return sorted(nums)


def _snapshot_v1_if_needed(project_dir: Path) -> Path:
    """Ensure immutable ``versions/v1/`` exists before deriving ``v2``. Never overwrites an existing ``v1``."""
    v1_dir = project_dir / "versions" / "v1"
    if v1_dir.is_dir() and (v1_dir / "model.sysml").is_file():
        return v1_dir
    v1_dir.mkdir(parents=True, exist_ok=True)
    # Prefer confirmed snapshot if present; else current root files
    src_root = project_dir / ".v14_confirmed"
    if not (src_root / "model.sysml").is_file():
        src_root = project_dir
    for fname in ("model.sysml", "spec_audit.json", "model.mo", "manifest.json", "derived_design.json", "judge.json", "confirm_receipt.json"):
        cand = src_root / fname
        if not cand.is_file():
            cand = project_dir / fname
        if cand.is_file():
            shutil.copy2(cand, v1_dir / fname)
    meta = {
        "version_id": "v1",
        "parent_version": None,
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "sysml_sha256": _sha256_bytes((v1_dir / "model.sysml").read_bytes()) if (v1_dir / "model.sysml").is_file() else None,
        "modelica_sha256": _sha256_bytes((v1_dir / "model.mo").read_bytes()) if (v1_dir / "model.mo").is_file() else None,
        "immutable": True,
    }
    _atomic_write_text(v1_dir / "version_meta.json", _json_dumps(meta))
    return v1_dir


def _rewrite_backend_hint_in_sysml(sysml_text: str, new_backend: str) -> str:
    """Update ``@BackendHint { backend = "..."; }`` ONLY when user explicitly confirmed backend switch."""
    updated, count = re.subn(
        r'(@BackendHint\s*\{\s*backend\s*=\s*")[^"]+("\s*;\s*\})',
        rf"\g<1>{new_backend}\g<2>",
        sysml_text,
        count=1,
    )
    if count != 1:
        raise ValueError("无法在 model.sysml 中定位 @BackendHint 标注。")
    return updated


def sync_project(
    project_dir: Path | str,
    *,
    confirm_backend_switch: bool = False,
    rewrite_control: bool = False,
    allow_wheel_only_fallback: bool = False,
    control_source_mo: Path | str | None = None,
    servo_gain_policy: str | None = None,
    model_name: str | None = None,
    force_derive_version: bool = False,
    user_control_spec: dict[str, Any] | str | None = None,
    diagnostics_feedback: Any = None,
    llm_caller: Any = None,
) -> SyncResult:
    """Run deterministic numeric sync OR controlled structural/backend-switch + LLM control-rewrite sync.

    Invariants:
    - Numeric-only changes reuse vetted control sections at ZERO LLM cost (M2 behavior preserved).
    - ``V13Planar -> V13MultiBody`` backend switches ALWAYS require explicit ``confirm_backend_switch=True``.
    - Structural changes or backend switches route to the controlled LLM control-section rewrite path
      (requires explicit ``rewrite_control=True`` + valid project budget authorization).
    - NEVER overwrites ``versions/v1/``; derives ``versions/v2/``, ``versions/v3/``, ...
    - Enforces all 4 post-sync gates before atomically committing files to disk.
    """
    pdir = Path(project_dir)
    sysml_path = pdir / "model.sysml"
    audit_path = pdir / "spec_audit.json"
    mo_path = pdir / "model.mo"
    manifest_path = pdir / "manifest.json"
    design_path = pdir / "derived_design.json"

    if not sysml_path.is_file():
        return SyncResult(status="error", issues=[f"缺少唯一物理正本：{sysml_path}"], message="未找到 model.sysml")

    sysml_text = sysml_path.read_bytes().decode("utf-8-sig")
    audit_dict = json.loads(audit_path.read_text(encoding="utf-8")) if audit_path.is_file() else None
    existing_manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else None
    base_design = json.loads(design_path.read_text(encoding="utf-8")) if design_path.is_file() else None
    if base_design is None and (pdir / "确认设计.json").is_file():
        raw_conf = json.loads((pdir / "确认设计.json").read_text(encoding="utf-8"))
        if isinstance(raw_conf, dict) and isinstance(raw_conf.get("设计版本"), dict):
            base_design = raw_conf["设计版本"].get("整车候选") or raw_conf
        else:
            base_design = raw_conf

    # Gate 1: SysML syntax
    try:
        parsed = parse_sysml(sysml_text)
        ir = extract_ir(parsed)
    except SysMLSyntaxError as exc:
        return SyncResult(
            status="gate_failed",
            gates={"syntax": {"status": "FAIL", "issues": [str(exc)]}},
            issues=[f"SysML 语法解析失败：{exc}"],
            message=str(exc),
        )

    if ir.mode != "v14_subset":
        non_phys = [f"{cp.id}:{cp.part_type}({cp.note})" for cp in ir.custom_parts]
        issues = list(ir.non_subset_reasons) or ["当前模型包含超出 V14 冻结物理库的非标准结构（未进入物理模型），禁止同步装配。"]
        if non_phys:
            issues.append("未进入物理模型的自定义元素：" + "、".join(non_phys))
        return SyncResult(
            status="gate_failed",
            backend=ir.backend_hint,
            gates={"syntax": {"status": "PASS"}, "semantic_and_orphan": {"status": "FAIL", "issues": issues}},
            issues=issues,
            message=issues[0],
        )

    audit_obj = SpecAudit.from_dict(audit_dict) if isinstance(audit_dict, dict) else None
    val_report = validate_ir(ir, audit=audit_obj)

    # Check V13Planar backend-switch redline BEFORE any silent fallback!
    planar_sym_errors = [e for e in val_report.errors if e.code == "planar_symmetry_violation"]
    other_val_errors = [e for e in val_report.errors if e.code != "planar_symmetry_violation"]
    backend_switched = False
    backend_migration_notes: list[str] = []
    if ir.backend_hint == "V13Planar" and planar_sym_errors:
        reasons = [e.message for e in planar_sym_errors]
        if not confirm_backend_switch:
            return SyncResult(
                status="backend_switch_confirmation_required",
                backend="V13Planar",
                current_backend="V13Planar",
                suggested_backend="V13MultiBody",
                sync_mode="backend_switch",
                requires_control_rewrite=True,
                reasons=reasons,
                issues=reasons,
                message=(
                    "修改已打破 V13Planar 固定平面后端的对称性或能力边界，禁止静默自动切换。"
                    "请由用户明确确认后再切换至 V13MultiBody。"
                ),
            )
        # User explicitly confirmed switching V13Planar -> V13MultiBody (in-memory until all 4 gates PASS!)
        sysml_text, audit_dict, backend_migration_notes = _migrate_planar_to_multibody_sysml(sysml_text, audit_dict)
        audit_obj = SpecAudit.from_dict(audit_dict) if isinstance(audit_dict, dict) else None
        parsed = parse_sysml(sysml_text)
        ir = extract_ir(parsed)
        val_report = validate_ir(ir, audit=audit_obj)
        other_val_errors = list(val_report.errors)
        backend_switched = True

    if other_val_errors:
        issues = [e.message for e in other_val_errors]
        return SyncResult(
            status="gate_failed",
            backend=ir.backend_hint,
            backend_migration_notes=backend_migration_notes,
            gates={
                "syntax": {"status": "PASS"},
                "semantic_and_orphan": {"status": "FAIL", "issues": issues},
            },
            issues=issues,
            message=issues[0],
        )

    # Load baseline IR & baseline model.mo for structural-change detection
    baseline_ir: VehicleModelIR | None = None
    last_synced_sysml = pdir / ".studio_last_synced" / "model.sysml"
    if last_synced_sysml.is_file():
        try:
            baseline_ir = extract_ir(parse_sysml(last_synced_sysml.read_text(encoding="utf-8-sig")))
        except Exception:
            baseline_ir = None
    else:
        v_nums = _list_version_numbers(pdir / "versions")
        if v_nums:
            cand_v_sysml = pdir / "versions" / f"v{v_nums[-1]}" / "model.sysml"
            if cand_v_sysml.is_file():
                try:
                    baseline_ir = extract_ir(parse_sysml(cand_v_sysml.read_text(encoding="utf-8-sig")))
                except Exception:
                    baseline_ir = None

    baseline_mo_text: str | None = None
    if control_source_mo is not None and Path(control_source_mo).is_file():
        baseline_mo_text = Path(control_source_mo).read_text(encoding="utf-8")
    elif mo_path.is_file():
        baseline_mo_text = mo_path.read_text(encoding="utf-8")
    elif (pdir / "versions" / "v1" / "model.mo").is_file():
        baseline_mo_text = (pdir / "versions" / "v1" / "model.mo").read_text(encoding="utf-8")

    struct_diff = detect_structural_changes(
        ir,
        baseline_ir=baseline_ir,
        baseline_mo=baseline_mo_text,
        baseline_manifest=existing_manifest,
        audit=audit_dict,
        backend_switched=backend_switched,
    )
    sync_mode = str(struct_diff["sync_mode"])
    needs_control_rewrite = bool(struct_diff["requires_control_rewrite"] or rewrite_control)

    # Step B: Derive design JSON + run V13 physics validator
    derived_design = ir_to_derived_design(ir, audit=audit_obj, base_design=base_design)
    params = derived_design["入模数值参数"]

    eff_policy = servo_gain_policy
    if eff_policy is None:
        if (
            isinstance(existing_manifest, dict)
            and existing_manifest.get("mapping_schema") == "confirmed_multibody_v1"
            and existing_manifest.get("servo_gain_policy")
        ):
            eff_policy = str(existing_manifest["servo_gain_policy"])
        else:
            eff_policy = SERVO_GAIN_POLICY_RATED

    # Run V13 physics redlines (chassis net mass, Steiner inertia, initial clearance/bury, V14 wheel contract)
    physics_issues: list[str] = []
    control_rewritten = False
    used_generic_fallback = False
    control_rewrite_summary: dict[str, Any] = {}
    if ir.backend_hint == "V13MultiBody":
        valid_nums: dict[str, Decimal] = {}
        for k, v in params.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)):
                valid_nums[k] = Decimal(str(v))
        parts_count_map = {
            row["编号"]: int(row["数量"])
            for row in derived_design.get("整车设计", {}).get("部件", [])
            if isinstance(row, dict) and row.get("编号")
        }
        validate_structured_model_params(
            params,
            {},
            valid_nums,
            physics_issues,
            require_v14_wheel_fields=True,
            design_parts=parts_count_map,
        )
        if physics_issues:
            return SyncResult(
                status="physics_validation_failed",
                backend=ir.backend_hint,
                sync_mode=sync_mode,
                requires_control_rewrite=needs_control_rewrite,
                structural_diff=struct_diff,
                backend_migration_notes=backend_migration_notes,
                issues=physics_issues,
                message=physics_issues[0],
            )
        try:
            requirements = extract_multibody_mapping(derived_design, servo_gain_policy=eff_policy)
        except ValueError as exc:
            return SyncResult(
                status="physics_validation_failed",
                backend=ir.backend_hint,
                sync_mode=sync_mode,
                requires_control_rewrite=needs_control_rewrite,
                structural_diff=struct_diff,
                backend_migration_notes=backend_migration_notes,
                issues=[str(exc)],
                message=str(exc),
            )

        if model_name:
            eff_model_name = model_name
        elif (
            not backend_switched
            and isinstance(existing_manifest, dict)
            and existing_manifest.get("mapping_schema") == "confirmed_multibody_v1"
            and existing_manifest.get("model_name")
        ):
            eff_model_name = str(existing_manifest["model_name"])
        else:
            eff_model_name = MULTIBODY_MODEL_NAME

        skeleton_mo = build_multibody_skeleton(requirements, model_name=eff_model_name)

        prev_ctrl_vars: str | None = None
        prev_ctrl_eqs: str | None = None
        if baseline_mo_text is not None and "V13_AI_CONTROL_VARS_BEGIN" in baseline_mo_text:
            try:
                prev_ctrl_vars, prev_ctrl_eqs = extract_control_sections(baseline_mo_text)
            except ValueError:
                prev_ctrl_vars, prev_ctrl_eqs = None, None

        if needs_control_rewrite:
            if not rewrite_control:
                if allow_wheel_only_fallback and not ir.mechanisms and not backend_switched:
                    control_vars, control_eqs = _default_wheel_only_control_sections(ir)
                    used_generic_fallback = True
                    assembled_mo = splice_control_sections(skeleton_mo, control_vars, control_eqs)
                    uses_primitives = "V13ControlPrimitives." in assembled_mo
                    gate_4 = check_multibody_modelica(
                        assembled_mo,
                        requirements,
                        model_name=eff_model_name,
                        allow_primitives=uses_primitives,
                        gate_version=CONTROL_GATE_VERSION,
                    )
                else:
                    b_stat = inspect_control_rewrite_budget(pdir, current_sysml_sha256=_sha256_text(sysml_text))
                    b_public = {k: v for k, v in b_stat.items() if k != "budget"}
                    reasons = list(struct_diff.get("reasons") or ["当前拓扑或后端已变化，须经 LLM 重写多体控制区段。"])
                    return SyncResult(
                        status="control_rewrite_confirmation_required",
                        backend=ir.backend_hint,
                        current_backend=ir.backend_hint,
                        sync_mode=sync_mode,
                        requires_control_rewrite=True,
                        reasons=reasons,
                        structural_diff=struct_diff,
                        backend_migration_notes=backend_migration_notes,
                        budget_status=b_public,
                        issues=reasons,
                        message=(
                            "检测到结构变更或后端切换，原有控制区段已不再匹配当前控制接口。"
                            "请确认使用受控 LLM 控制区段重写通道（--rewrite-control）并核对项目预算授权。"
                        ),
                    )
            else:
                eff_user_ctrl_spec = (
                    user_control_spec
                    if user_control_spec is not None
                    else extract_user_control_spec(audit_dict, derived_design=derived_design)
                )
                rw_res = rewrite_control_sections(
                    pdir,
                    sysml_text=sysml_text,
                    audit=audit_dict,
                    requirements=requirements,
                    skeleton_mo=skeleton_mo,
                    model_name=eff_model_name,
                    structure_diff=struct_diff,
                    previous_control_vars=prev_ctrl_vars,
                    previous_control_equations=prev_ctrl_eqs,
                    user_control_spec=eff_user_ctrl_spec,
                    diagnostics_feedback=diagnostics_feedback,
                    llm_caller=llm_caller,
                    use_primitives=True,
                )
                if rw_res.status != "ok" or rw_res.assembled_mo is None:
                    return SyncResult(
                        status=rw_res.status,
                        backend=ir.backend_hint,
                        current_backend=ir.backend_hint,
                        sync_mode=sync_mode,
                        requires_control_rewrite=True,
                        structural_diff=struct_diff,
                        backend_migration_notes=backend_migration_notes,
                        control_rewrite=rw_res.to_dict(),
                        gates={
                            "syntax": {"status": "PASS"},
                            "semantic_and_orphan": {"status": "PASS"},
                            "control_gate": rw_res.control_gate,
                        },
                        issues=list(rw_res.issues),
                        message=rw_res.message,
                    )
                assembled_mo = rw_res.assembled_mo
                uses_primitives = "V13ControlPrimitives." in assembled_mo
                gate_4 = dict(rw_res.control_gate)
                control_rewritten = True
                control_rewrite_summary = {
                    "model": rw_res.model,
                    "attempts": rw_res.attempts,
                    "repairs_used": rw_res.repairs_used,
                    "max_repairs": rw_res.max_repairs,
                    "strategy_summary": rw_res.strategy_summary,
                    "evidence_path": rw_res.evidence_path,
                    "usage": rw_res.usage,
                }
        else:
            # Numeric-only sync (M2 zero-cost path): reuse vetted control sections,
            # or use free generic traction control ONLY when explicitly requested on wheel-only multibody.
            if allow_wheel_only_fallback and not ir.mechanisms and control_source_mo is None:
                control_vars, control_eqs = _default_wheel_only_control_sections(ir)
                used_generic_fallback = True
            elif prev_ctrl_vars is not None and prev_ctrl_eqs is not None:
                control_vars, control_eqs = prev_ctrl_vars, prev_ctrl_eqs
            else:
                b_stat = inspect_control_rewrite_budget(pdir, current_sysml_sha256=_sha256_text(sysml_text))
                b_public = {k: v for k, v in b_stat.items() if k != "budget"}
                if not ir.mechanisms:
                    msg = (
                        "当前纯轮子多体构型尚无已过门禁的控制区段：默认须由 AI 按用户控制策略编写控制（--rewrite-control，收费），"
                        "或由用户显式选择免费通用控制（--free-generic-control）。"
                    )
                else:
                    msg = "当前多体构型含活动机构且无既有已过门禁的控制区段，须启用控制区段 LLM 重写（--rewrite-control）。"
                return SyncResult(
                    status="control_rewrite_confirmation_required",
                    backend=ir.backend_hint,
                    current_backend=ir.backend_hint,
                    sync_mode="structural",
                    requires_control_rewrite=True,
                    reasons=[msg],
                    structural_diff=struct_diff,
                    budget_status=b_public,
                    issues=[msg],
                    message=msg,
                )
            assembled_mo = splice_control_sections(skeleton_mo, control_vars, control_eqs)
            uses_primitives = "V13ControlPrimitives." in assembled_mo
            gate_4 = check_multibody_modelica(
                assembled_mo,
                requirements,
                model_name=eff_model_name,
                allow_primitives=uses_primitives,
            )

        if gate_4.get("status") != "PASS":
            g4_issues = list(gate_4.get("issues") or ["Modelica 控制门禁未通过。"])
            return SyncResult(
                status="gate_failed",
                backend=ir.backend_hint,
                sync_mode=sync_mode,
                requires_control_rewrite=needs_control_rewrite,
                structural_diff=struct_diff,
                backend_migration_notes=backend_migration_notes,
                gates={
                    "syntax": {"status": "PASS"},
                    "semantic_and_orphan": {"status": "PASS"},
                    "control_gate": gate_4,
                },
                issues=g4_issues,
                message=g4_issues[0],
            )
        if control_rewritten:
            authority_mode = "v14_control_rewrite_sync"
        elif used_generic_fallback:
            authority_mode = "v14_wheel_only_generic_control"
        else:
            authority_mode = "v14_numeric_sync"
        comp_manifest = {
            "library_kind": "v13_multibody",
            "authority_mode": authority_mode,
            "libraries": _library_entries(uses_primitives=uses_primitives, backend="V13MultiBody"),
            "library_sha256": _sha256_bytes((V14_MODULES_DIR / "V13MultiBody.mo").read_bytes()),
            "modelica_skeleton_sha256": _sha256_text(skeleton_mo),
            "control_gate_version": gate_4.get("gate_version", CONTROL_GATE_VERSION),
        }
        if control_rewritten and control_rewrite_summary:
            comp_manifest["control_rewrite"] = control_rewrite_summary
        new_manifest = dict(requirements)
        new_manifest["model_name"] = eff_model_name
        new_manifest["sysml_sha256"] = _sha256_text(sysml_text)
        new_manifest["modelica_sha256"] = _sha256_text(assembled_mo)
        new_manifest["design_sha256"] = _sha256_text(_json_dumps(derived_design))
        new_manifest["component_manifest"] = comp_manifest
    else:
        # V13Planar deterministic wrapper reassembly
        eff_model_name = model_name or (existing_manifest or {}).get("model_name") or "V13AssembledVehicle"
        stop_t = float(ir.solver.stop_time)
        out_dt = float(ir.solver.output_interval)
        intervals = max(1, int(round(stop_t / out_dt)))
        planar_params = {
            k: (int(round(float(params[k]))) if k == "stepCount" else float(params[k]))
            for k in _V13_PLANAR_PARAM_KEYS
            if k in params and isinstance(params[k], (int, float)) and not isinstance(params[k], bool)
        }
        # Basic V13Planar physical & route-anchor redlines (catch missing upExitX/downExitX before OMC!)
        if float(planar_params.get("bodyMass", 0)) <= 0:
            physics_issues.append("bodyMass 须为正数。")
        if float(planar_params.get("lockedPitchInertia", 0)) <= 0:
            physics_issues.append("lockedPitchInertia 须为正数。")
        if float(planar_params.get("initialBodyZ", 0)) < 0.8 * float(planar_params.get("radiusMain", 0.1)):
            physics_issues.append("V13Planar 初始质心高度过低，主轮初态深埋超限。")
        missing_route = [
            k for k in ("firstRiserX", "lastRiserX", "downEntryX", "upExitX", "downExitX")
            if k not in planar_params
        ]
        if missing_route:
            physics_issues.append(
                f"V13Planar 缺少轨迹判读必需的路线/出口锚点：{', '.join(missing_route)}。"
                "请先运行 build-sysml 重新从设计草案提取，或在 model.sysml（Environment / R_MISSION）补齐后再生成。"
            )
        else:
            lr = float(planar_params["lastRiserX"])
            ue = float(planar_params["upExitX"])
            de = float(planar_params["downEntryX"])
            dx = float(planar_params["downExitX"])
            if not (lr < ue < de < dx):
                physics_issues.append(
                    f"V13Planar 路线出口锚点顺序无效（须满足 lastRiserX={lr:.3f} < upExitX={ue:.3f} < "
                    f"downEntryX={de:.3f} < downExitX={dx:.3f}）。请运行 build-sysml 重新提取或检查 model.sysml。"
                )
        if physics_issues:
            return SyncResult(
                status="physics_validation_failed",
                backend=ir.backend_hint,
                issues=physics_issues,
                message=physics_issues[0],
            )
        assembled_mo = _render_planar_wrapper(planar_params, model_name=eff_model_name)
        from v14_core.component_assembly import check_wrapper

        new_manifest = {
            "mapping_schema": "confirmed_planar_v1",
            "parameters": planar_params,
            "outputs": list(_V13_PLANAR_OUTPUTS),
            "stop_time_s": stop_t,
            "output_interval_s": out_dt,
            "intervals": intervals,
            "tolerance": float(ir.solver.tolerance),
            "max_step_s": float(ir.solver.max_step),
            "model_name": eff_model_name,
            "sysml_sha256": _sha256_text(sysml_text),
            "modelica_sha256": _sha256_text(assembled_mo),
            "design_sha256": _sha256_text(_json_dumps(derived_design)),
            "component_manifest": {
                "library_kind": "v13_planar",
                "authority_mode": "v14_numeric_sync",
                "libraries": _library_entries(uses_primitives=False, backend="V13Planar"),
                "library_sha256": _sha256_bytes((V14_MODULES_DIR / "V13Planar.mo").read_bytes()),
            },
        }
        gate_4 = check_wrapper(assembled_mo, new_manifest)
        if gate_4.get("status") != "PASS":
            g4_issues = list(gate_4.get("issues") or ["V13Planar Wrapper 门禁未通过。"])
            return SyncResult(
                status="gate_failed",
                backend=ir.backend_hint,
                gates={
                    "syntax": {"status": "PASS"},
                    "semantic_and_orphan": {"status": "PASS"},
                    "control_gate": gate_4,
                },
                issues=g4_issues,
                message=g4_issues[0],
            )

    # Gate 3: 3-way evaluated consistency (SysML <-> Derived Design <-> Modelica)
    gate_3 = check_three_way_evaluated_consistency(
        sysml_text,
        derived_design,
        assembled_mo,
        requirements=new_manifest,
        audit=audit_dict,
        servo_gain_policy=eff_policy,
    )
    if gate_3.get("status") != "PASS":
        g3_issues = list(gate_3.get("issues") or ["SysML ↔ 派生设计 ↔ Modelica 三方求值一致性检查失败。"])
        return SyncResult(
            status="gate_failed",
            backend=ir.backend_hint,
            gates={
                "syntax": {"status": "PASS"},
                "semantic_and_orphan": {"status": "PASS"},
                "three_way_consistency": gate_3,
                "control_gate": gate_4,
            },
            issues=g3_issues,
            message=g3_issues[0],
        )

    # All 4 gates PASSED! Now handle version lineage (NEVER overwrite v1!)
    versions_root = pdir / "versions"
    existing_nums = _list_version_numbers(versions_root)
    has_prior_sim_or_confirm = (
        (pdir / "judge.json").is_file()
        or (pdir / "omc_run_receipt.json").is_file()
        or (pdir / "confirm_receipt.json").is_file()
        or bool(existing_nums)
    )

    cur_sysml_sha = _sha256_text(sysml_text)
    derived_new_version = False
    parent_version: str | None = None
    parent_sysml_text: str | None = None
    v1_sysml_text: str | None = None

    if has_prior_sim_or_confirm or force_derive_version:
        v1_dir = _snapshot_v1_if_needed(pdir)
        v1_sysml_text = (
            (v1_dir / "model.sysml").read_bytes().decode("utf-8-sig")
            if (v1_dir / "model.sysml").is_file()
            else None
        )
        existing_nums = _list_version_numbers(versions_root)
        latest_num = existing_nums[-1] if existing_nums else 1
        latest_dir = versions_root / f"v{latest_num}"
        latest_sysml_path = latest_dir / "model.sysml"
        latest_sysml_text = (
            latest_sysml_path.read_bytes().decode("utf-8-sig")
            if latest_sysml_path.is_file()
            else None
        )
        latest_sha = _sha256_text(latest_sysml_text) if latest_sysml_text is not None else None

        if latest_sha != cur_sysml_sha or force_derive_version or not (latest_dir / "model.mo").is_file():
            # Always derive v{N+1} if v{N} already has model.mo/judge/confirm or differs from current SysML
            if latest_sha == cur_sysml_sha and not force_derive_version and not (latest_dir / "model.mo").is_file():
                target_num = latest_num
                parent_version = f"v{latest_num - 1}" if latest_num > 1 else None
            else:
                target_num = latest_num + 1
                parent_version = f"v{latest_num}"
                derived_new_version = True
            parent_sysml_text = latest_sysml_text
            version_id = f"v{target_num}"
        else:
            version_id = f"v{latest_num}"
            parent_version = f"v{latest_num - 1}" if latest_num > 1 else None
            parent_sysml_text = latest_sysml_text
    else:
        version_id = "v1"

    target_vdir = versions_root / version_id
    target_vdir.mkdir(parents=True, exist_ok=True)

    # Compute structured diffs against parent and against v1
    parent_ir = extract_ir(parse_sysml(parent_sysml_text)) if parent_sysml_text else None
    v1_ir = extract_ir(parse_sysml(v1_sysml_text)) if v1_sysml_text else None
    changes_from_parent = compute_deviations_from_v1(ir, parent_ir)
    deviations_from_v1 = compute_deviations_from_v1(ir, v1_ir)

    # Commit artifacts to target_vdir (and active working directory, NEVER touching versions/v1 once created!)
    design_text = _json_dumps(derived_design)
    manifest_text = _json_dumps(new_manifest)
    audit_text = _json_dumps(audit_dict) if audit_dict is not None else None

    hashes = {
        "sysml_sha256": _sha256_text(sysml_text),
        "modelica_sha256": _sha256_text(assembled_mo),
        "derived_design_sha256": _sha256_text(design_text),
        "manifest_sha256": _sha256_text(manifest_text),
    }
    if audit_text is not None:
        hashes["spec_audit_sha256"] = _sha256_text(audit_text)

    gates_summary = {
        "syntax": {"status": "PASS"},
        "semantic_and_orphan": {
            "status": "PASS",
            "warning_count": len(val_report.warnings),
        },
        "three_way_consistency": {
            "status": "PASS",
            "comparison_mode": "evaluated",
            "checked_count": gate_3["checked_count"],
            "evaluated_expressions": gate_3["evaluated_expressions"],
            "derived_chassis_params": gate_3["derived_chassis_params"],
        },
        "control_gate": {
            "status": "PASS",
            "gate_version": gate_4.get("gate_version", "v13_wrapper"),
        },
    }

    version_meta = {
        "version_id": version_id,
        "parent_version": parent_version,
        "parent_sysml_sha256": _sha256_text(parent_sysml_text) if parent_sysml_text else None,
        "backend": ir.backend_hint,
        "sync_mode": sync_mode,
        "control_rewritten": control_rewritten,
        "backend_migration_notes": backend_migration_notes,
        "control_rewrite": control_rewrite_summary if control_rewritten else None,
        "derived_new_version": derived_new_version,
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "hashes": hashes,
        "changes_from_parent": changes_from_parent,
        "deviations_from_v1": deviations_from_v1,
        "structural_diff": struct_diff,
        "gates": gates_summary,
    }

    # Write into target version directory
    _atomic_write_text(target_vdir / "model.sysml", sysml_text)
    if audit_text is not None:
        _atomic_write_text(target_vdir / "spec_audit.json", audit_text)
    _atomic_write_text(target_vdir / "derived_design.json", design_text)
    _atomic_write_text(target_vdir / "manifest.json", manifest_text)
    _atomic_write_text(target_vdir / "model.mo", assembled_mo)
    _atomic_write_text(target_vdir / "version_meta.json", _json_dumps(version_meta))

    # Update active working directory & .studio_last_synced snapshot
    if backend_switched:
        _atomic_write_text(sysml_path, sysml_text)
        if audit_text is not None:
            _atomic_write_text(audit_path, audit_text)
    _atomic_write_text(design_path, design_text)
    _atomic_write_text(manifest_path, manifest_text)
    _atomic_write_text(mo_path, assembled_mo)
    _atomic_write_text(pdir / "active_version.json", _json_dumps(version_meta))

    last_synced_dir = pdir / ".studio_last_synced"
    last_synced_dir.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(last_synced_dir / "model.sysml", sysml_text)
    if audit_text is not None:
        _atomic_write_text(last_synced_dir / "spec_audit.json", audit_text)
    _atomic_write_text(last_synced_dir / "version_meta.json", _json_dumps(version_meta))

    mode_desc = "结构级控制区段重写同步" if control_rewritten else "确定性数值同步"
    return SyncResult(
        status="ok",
        version_id=version_id,
        parent_version=parent_version,
        version_dir=str(target_vdir),
        derived_new_version=derived_new_version,
        backend=ir.backend_hint,
        current_backend=ir.backend_hint,
        sync_mode=sync_mode,
        requires_control_rewrite=needs_control_rewrite,
        control_rewritten=control_rewritten,
        message=f"{mode_desc}成功，已生成 {version_id} 并通过全部 4 项同步门禁（三方求值检查 {gate_3['checked_count']} 项 PASS）。",
        gates=gates_summary,
        derived_chassis_params=gate_3.get("derived_chassis_params", {}),
        evaluated_expressions=gate_3.get("evaluated_expressions", {}),
        changes_from_parent=changes_from_parent,
        deviations_from_v1=deviations_from_v1,
        structural_diff=struct_diff,
        backend_migration_notes=backend_migration_notes,
        control_rewrite=control_rewrite_summary,
        hashes=hashes,
    )


__all__ = [
    "SyncResult",
    "detect_structural_changes",
    "ir_to_derived_design",
    "sync_project",
]
