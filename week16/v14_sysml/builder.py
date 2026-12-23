"""V13 confirmed design JSON -> V14 SysML (model.sysml) + SpecAudit (spec_audit.json) builder.

Implements:
- R1: Dual-signal equivalence wheel-group cross-check (Signal 1: ``整车设计.仿真表达[].对象``,
  Signal 2: wheel ``dx`` / ``部件.安装位置`` / mount connectivity). Any conflict or non-uniqueness
  returns ``BuildResult(status="needs_confirmation")`` immediately without guessing.
- R2: Lossless bidirectional ``V13Planar`` flat parameters <-> ``VehicleModelIR`` conversion
  (``ir_to_planar_flat_params``), placing mission exit lines in ``Requirements.R_MISSION``.
- R6: Zero-numeric-duplication ``spec_audit.json`` fusing ``字段清单[].来源类别``,
  ``原字段口径[].state``, and optional ``manifest.json.source``.
- Mandatory post-build gate: ``format_sysml -> parse_sysml -> extract_ir -> validate_ir``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
import re
from typing import Any

from .extractor import extract_ir
from .field_disposition import AUDIT_FORBIDDEN_KEYS, check_design_coverage
from .formatter import format_sysml
from .ir import (
    CHASSIS_DEFAULTS,
    DEFAULT_WHEEL_INERTIA_EXPR,
    SLIDER_DEFAULTS,
    SWING_ARM_DEFAULTS,
    WHEEL_DEFAULTS,
    ChassisIR,
    ConnectionIR,
    MechanismIR,
    PayloadIR,
    RequirementIR,
    SolverIR,
    SpecAudit,
    TerrainIR,
    VehicleModelIR,
    VerificationIR,
    WheelGroupIR,
)
from .parser import ParseResult, parse_sysml
from .reserved import is_valid_identifier
from .validator import ValidationReport, validate_ir

CHASSIS_MOUNTS = frozenset({"车架", "chassis"})
AUX_WHEEL_NAME_RE = re.compile(r"(?:nose|aux|helper|caster|anti_?tip|鼻|辅助|防倾|导轮|支轮)", re.IGNORECASE)
WHEEL_ROLE_ALIASES = {
    "主轮": "main",
    "main": "main",
    "primary": "main",
    "辅助轮": "auxiliary",
    "鼻轮": "auxiliary",
    "auxiliary": "auxiliary",
    "aux": "auxiliary",
}
_MINUS_TRANS = str.maketrans("−–—－＋", "----+")
_NUMBER_RE = r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)"
_PAIR_EQUIV_TEXT_RE = re.compile(r"左右(?:两轮|各[一1]|对称合并|等效|轮对)|每组含左右轮|左右两轮合为一组")
_MERGE_EXPR_RE = re.compile(r"合并|等效|轮组|前轴|后轴|鼻轮|主轮")
_DIGIT_STRIP_RE = re.compile(r"\d+(?:\.\d+)?\s*(?:mm|cm|m|kg|s|rad/s|m/s|N·m|N|°|级|%)?")
_ANY_DIGIT_RE = re.compile(r"\d+")


@dataclass
class BuildResult:
    """Result of ``build_from_design``."""

    status: str  # "ok" | "needs_confirmation" | "validation_failed"
    ir: VehicleModelIR | None = None
    audit: SpecAudit | None = None
    sysml_text: str | None = None
    parse_result: ParseResult | None = None
    validation: ValidationReport | None = None
    confirmation_reasons: list[str] = field(default_factory=list)
    coverage_gaps: dict[str, list[str]] = field(default_factory=dict)


def _strip_digits_for_doc(text: str, fallback: str = "系统组件") -> str:
    """Ensure a SysML ``doc /* ... */`` string contains ZERO numeric values or broken fragments."""
    cleaned = re.sub(r"[（(][^（）()]*\d[^（）()]*[）)]", "", text)
    cleaned = _DIGIT_STRIP_RE.sub("", cleaned)
    cleaned = _ANY_DIGIT_RE.sub("", cleaned)
    cleaned = re.sub(r"[（）()\[\]~～\-—·:：,，、\s]+$", "", cleaned)
    cleaned = re.sub(r"^[（）()\[\]~～\-—·:：,，、\s]+", "", cleaned)
    cleaned = re.sub(r"[（）()]\s*[（）()]", "", cleaned)
    cleaned = re.sub(r"\(\s*\)|（\s*）", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or fallback


def _sanitize_package_name(raw: str) -> str:
    """Generate a valid ASCII SysML package identifier from a project/slug name."""
    tokens = re.findall(r"[A-Za-z0-9]+", raw or "")
    if tokens:
        joined = "".join(t[:1].upper() + t[1:] for t in tokens)
        if joined[0].isdigit():
            joined = "V14_" + joined
        if is_valid_identifier(joined, check_modelica=False):
            return joined
    return "V14VehicleModel"


def _clean_float(value: Any) -> float:
    fval = float(value)
    return 0.0 if fval == 0.0 else fval


def _parse_xy_from_location(text: str) -> tuple[float | None, float | None]:
    """Parse longitudinal ``x`` (and optional ``z``) in meters from Chinese ``安装位置`` text."""
    if not isinstance(text, str) or not text.strip():
        return None, None
    t = text.translate(_MINUS_TRANS)
    scale = {"m": 1.0, "cm": 0.01, "mm": 0.001}

    # Pattern 1: explicit `x=+0.415 m` / `dx=+0.415 m` / `x=+230 mm` (handle adjacent Chinese chars like `质心x=+0.415 m`)
    mx = re.search(rf"(?<![A-Za-z_])d?x\s*[=:：≈]\s*({_NUMBER_RE})\s*(mm|cm|m)(?![A-Za-z])", t, re.IGNORECASE)
    mz = re.search(rf"(?<![A-Za-z_])d?z\s*[=:：≈]\s*({_NUMBER_RE})\s*(mm|cm|m)(?![A-Za-z])", t, re.IGNORECASE)
    if mx:
        x_val = float(mx.group(1)) * scale[mx.group(2).lower()]
        z_val = float(mz.group(1)) * scale[mz.group(2).lower()] if mz else None
        return _clean_float(x_val), (_clean_float(z_val) if z_val is not None else None)

    # Pattern 2: parenthesized coordinate tuple e.g. `相对整车质心(+220,0) mm`, `(x,z)=(+220,0) mm`, `坐标(+220 mm, 0 mm)`
    mt_shared_unit = re.search(
        rf"(?:相对[^()（）,，。;；\n]{{0,12}}(?:质心|中心|车架|原点)|\(\s*d?x\s*[,，/]\s*d?z\s*\)\s*[=:：≈]?|坐标|轴心|轴位)\s*"
        rf"[（(]\s*({_NUMBER_RE})\s*[,，/]\s*({_NUMBER_RE})\s*[）)]\s*(mm|cm|m)(?![A-Za-z])",
        t,
        re.IGNORECASE,
    )
    if mt_shared_unit:
        s = scale[mt_shared_unit.group(3).lower()]
        return _clean_float(float(mt_shared_unit.group(1)) * s), _clean_float(float(mt_shared_unit.group(2)) * s)

    mt_each_unit = re.search(
        rf"(?:相对[^()（）,，。;；\n]{{0,12}}(?:质心|中心|车架|原点)|\(\s*d?x\s*[,，/]\s*d?z\s*\)\s*[=:：≈]?|坐标|轴心|轴位)\s*"
        rf"[（(]\s*({_NUMBER_RE})\s*(mm|cm|m)\s*[,，/]\s*({_NUMBER_RE})\s*(mm|cm|m)\s*[）)]",
        t,
        re.IGNORECASE,
    )
    if mt_each_unit:
        sx = scale[mt_each_unit.group(2).lower()]
        sz = scale[mt_each_unit.group(4).lower()]
        return _clean_float(float(mt_each_unit.group(1)) * sx), _clean_float(float(mt_each_unit.group(3)) * sz)

    # Pattern 3: compact slash pair `相对质心+540/+70.5 mm` or `相对整车质心-230/0 mm`
    mp = re.search(
        rf"相对[^()（）,，。;；\n]{{0,12}}(?:质心|中心|车架|原点)\s*({_NUMBER_RE})\s*/\s*({_NUMBER_RE})\s*(mm|cm|m)(?![A-Za-z])",
        t,
        re.IGNORECASE,
    )
    if mp:
        s = scale[mp.group(3).lower()]
        return _clean_float(float(mp.group(1)) * s), _clean_float(float(mp.group(2)) * s)

    return None, None


def _normalize_wheel_role(w: dict[str, Any], mount: str, all_wheels: list[dict[str, Any]]) -> str:
    explicit = w.get("角色") if w.get("角色") is not None else w.get("role")
    if isinstance(explicit, str):
        mapped = WHEEL_ROLE_ALIASES.get(explicit.strip().lower(), WHEEL_ROLE_ALIASES.get(explicit.strip()))
        if mapped:
            return mapped
    if mount != "chassis":
        return "auxiliary"
    wid = str(w.get("id") or "")
    wname = str(w.get("名称") or "")
    if AUX_WHEEL_NAME_RE.search(f"{wid} {wname}"):
        return "auxiliary"
    # Elevated auxiliary heuristic matching week14/multibody_schema.py
    chassis_wheels = [
        item for item in all_wheels
        if str(item.get("挂载点", "chassis")) in CHASSIS_MOUNTS
    ]
    if len(chassis_wheels) > 2:
        bottoms = [float(item.get("dz", 0.0)) - float(item["radius"]) for item in chassis_wheels]
        min_b = min(bottoms)
        my_b = float(w.get("dz", 0.0)) - float(w["radius"])
        if my_b - min_b > 0.02 + 1e-9:
            return "auxiliary"
    return "main"


def _detect_backend(params: dict[str, Any], manifest: dict[str, Any] | None) -> str:
    if isinstance(params.get("轮组"), list) and len(params["轮组"]) > 0:
        return "V13MultiBody"
    if isinstance(manifest, dict):
        if manifest.get("mapping_schema") == "confirmed_planar_v1":
            return "V13Planar"
        if manifest.get("mapping_schema") == "confirmed_multibody_v1" or "multibody_spec" in manifest:
            return "V13MultiBody"
    return "V13Planar"


def _synthesize_planar_wheels(params: dict[str, Any]) -> list[dict[str, Any]]:
    """Build the 3 canonical simulation wheel group specs from flat V13Planar parameters."""
    ck = _clean_float(params.get("contactK", WHEEL_DEFAULTS["contactK"]))
    cc = _clean_float(params.get("contactC", WHEEL_DEFAULTS["contactC"]))
    mu = _clean_float(params.get("frictionMu", WHEEL_DEFAULTS["frictionMu"]))
    slip = _clean_float(params.get("slipScale", WHEEL_DEFAULTS["slipScale"]))
    wi_main = _clean_float(params["wheelInertiaMain"])
    wi_rear = _clean_float(params.get("wheelInertiaRear", wi_main))
    wi_nose = _clean_float(params["wheelInertiaNose"])
    return [
        {
            "id": "noseWheel",
            "名称": "鼻轮组",
            "挂载点": "chassis",
            "dx": _clean_float(params["axleXNose"]),
            "dz": _clean_float(params.get("axleZNose", 0.0)),
            "radius": _clean_float(params["radiusNose"]),
            "wheelMass": 0.0,  # V13Planar lumps wheel translational mass into bodyMass
            "wheelInertia": wi_nose,
            "driven": True,
            "torqueLimit": _clean_float(params["torqueLimitNose"]),
            "contactK": ck,
            "contactC": cc,
            "frictionMu": mu,
            "slipScale": slip,
            "role": "auxiliary",
        },
        {
            "id": "frontMain",
            "名称": "前主轮组",
            "挂载点": "chassis",
            "dx": _clean_float(params["axleXFront"]),
            "dz": _clean_float(params.get("axleZFront", 0.0)),
            "radius": _clean_float(params["radiusMain"]),
            "wheelMass": 0.0,
            "wheelInertia": wi_main,
            "driven": True,
            "torqueLimit": _clean_float(params["torqueLimitMain"]),
            "contactK": ck,
            "contactC": cc,
            "frictionMu": mu,
            "slipScale": slip,
            "role": "main",
        },
        {
            "id": "rearMain",
            "名称": "后主轮组",
            "挂载点": "chassis",
            "dx": _clean_float(params["axleXRear"]),
            "dz": _clean_float(params.get("axleZRear", 0.0)),
            "radius": _clean_float(params["radiusMain"]),
            "wheelMass": 0.0,
            "wheelInertia": wi_rear,
            "driven": True,
            "torqueLimit": _clean_float(params["torqueLimitMain"]),
            "contactK": ck,
            "contactC": cc,
            "frictionMu": mu,
            "slipScale": slip,
            "role": "main",
        },
    ]


def _resolve_parts_and_equivalence(
    parts: list[dict[str, Any]],
    conns: list[dict[str, Any]],
    sim_exprs: list[dict[str, Any]],
    wheel_specs: list[dict[str, Any]],
    mech_specs: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[str]]:
    """Perform R1 dual-signal cross-check to map V13 design parts to IR chassis/payload/mechs/wheels.

    Returns ``(mapping_info, confirmation_reasons)``. If ``confirmation_reasons`` is non-empty,
    the caller MUST stop and return ``needs_confirmation``.
    """
    reasons: list[str] = []
    if not parts:
        return {}, ["整车设计.部件 为空，无法建立 SysML 部件拓扑映射。"]

    part_by_short: dict[str, dict[str, Any]] = {}
    for p in parts:
        sn = str(p.get("编号") or "").strip()
        if not sn:
            reasons.append("整车设计.部件 中存在缺少编号的条目。")
            continue
        if sn in part_by_short:
            reasons.append(f"整车设计.部件 存在重复编号 {sn!r}。")
            continue
        part_by_short[sn] = p

    if reasons:
        return {}, reasons

    # 1. Identify Chassis (P1 or name matching 车架)
    chassis_part = part_by_short.get("P1")
    if chassis_part is None:
        chassis_cands = [p for p in parts if "车架" in str(p.get("名称", ""))]
        if len(chassis_cands) != 1:
            return {}, ["无法唯一识别车架部件（既无 P1 也无唯一含「车架」的部件）。"]
        chassis_part = chassis_cands[0]
    chassis_short = str(chassis_part["编号"])

    # 2. Identify optional separate Payload part
    payload_cands = [
        p for p in parts
        if str(p["编号"]) != chassis_short
        and "载荷" in str(p.get("名称", ""))
        and "车架" not in str(p.get("名称", ""))
        and "轮" not in str(p.get("名称", ""))
    ]
    if len(payload_cands) > 1:
        return {}, [f"发现多个独立载荷候选部件：{[p['编号'] for p in payload_cands]}，需用户确认归属。"]
    payload_part = payload_cands[0] if payload_cands else None
    payload_short = str(payload_part["编号"]) if payload_part else None

    # Build directed parent map from `整车设计.连接` (`端点: [parent, child]`)
    parent_by_child: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for c in conns:
        ends = c.get("端点")
        if isinstance(ends, list) and len(ends) == 2:
            p_end, c_end = str(ends[0]), str(ends[1])
            parent_by_child.setdefault(c_end, []).append((p_end, c))

    # 3. Map active mechanisms (SwingArm / Slider) 1-to-1
    used_shorts: set[str] = {chassis_short}
    if payload_short:
        used_shorts.add(payload_short)

    mech_short_by_id: dict[str, str] = {}
    mech_id_by_short: dict[str, str] = {}
    remaining_mechs = list(mech_specs)
    # Resolve in topological order (chassis-mounted first, then chained mechanisms)
    for _pass in range(len(mech_specs) + 2):
        if not remaining_mechs:
            break
        progress = False
        next_remaining: list[dict[str, Any]] = []
        for m in remaining_mechs:
            mid = str(m["id"])
            mtype = str(m["类型"])
            mount_raw = str(m["挂载点"])
            mount = "chassis" if mount_raw in CHASSIS_MOUNTS else mount_raw
            if mount != "chassis" and mount not in mech_short_by_id:
                next_remaining.append(m)
                continue
            expected_parent_short = chassis_short if mount == "chassis" else mech_short_by_id[mount]
            # Candidate parts connected under expected_parent_short (or matching mechanism keyword)
            cands: list[dict[str, Any]] = []
            for p in parts:
                ps = str(p["编号"])
                if ps in used_shorts:
                    continue
                pname = str(p.get("名称", ""))
                # Exclude obvious wheels
                if "轮" in pname and ("摆臂" not in pname and "伸缩" not in pname and "滑块" not in pname):
                    continue
                parents = [par for par, _ in parent_by_child.get(ps, [])]
                if parents and expected_parent_short not in parents:
                    continue
                if mtype == "转动摆臂" and ("摆臂" in pname or "摇臂" in pname or "臂" in pname):
                    cands.append(p)
                elif mtype == "直线伸缩" and ("伸缩" in pname or "推杆" in pname or "滑块" in pname or "移动" in pname):
                    cands.append(p)
            if len(cands) > 1:
                # Narrow down by dx from 安装位置
                mdx = float(m.get("dx", 0.0))
                narrowed = []
                for p in cands:
                    px, _ = _parse_xy_from_location(str(p.get("安装位置", "")))
                    if px is not None and abs(px - mdx) <= 0.015:
                        narrowed.append(p)
                if len(narrowed) == 1:
                    cands = narrowed
            if len(cands) != 1:
                reasons.append(
                    f"活动机构 {mid!r}（{mtype}，挂载点 {mount}）在整车设计.部件 中未能唯一匹配"
                    f"（候选：{[c['编号'] for c in cands]}），需人工确认。"
                )
            else:
                chosen_short = str(cands[0]["编号"])
                mech_short_by_id[mid] = chosen_short
                mech_id_by_short[chosen_short] = mid
                used_shorts.add(chosen_short)
                progress = True
        if not progress and next_remaining:
            reasons.append(
                f"活动机构挂载链无法解析（剩余：{[m['id'] for m in next_remaining]}），可能存在环路或缺失连接。"
            )
            break
        remaining_mechs = next_remaining

    if reasons:
        return {}, reasons

    # 4. Remaining parts are wheel parts
    wheel_parts = [p for p in parts if str(p["编号"]) not in used_shorts]
    wheel_part_shorts = {str(p["编号"]) for p in wheel_parts}
    if len(wheel_parts) < len(wheel_specs):
        return {}, [
            f"整车设计.部件 中剩余轮类部件数（{len(wheel_parts)}）少于仿真轮组数（{len(wheel_specs)}），无法建立映射。"
        ]

    # 5. Signal 2: Map each wheel part to wheel_spec via mount connectivity + dx/dz in 安装位置
    specs_by_mount: dict[str, list[dict[str, Any]]] = {}
    for w in wheel_specs:
        mraw = str(w.get("挂载点", "chassis"))
        mount = "chassis" if mraw in CHASSIS_MOUNTS else mraw
        specs_by_mount.setdefault(mount, []).append(w)

    signal2_groups: dict[str, list[str]] = {str(w["id"]): [] for w in wheel_specs}
    for p in wheel_parts:
        ps = str(p["编号"])
        parents = [par for par, _ in parent_by_child.get(ps, [])]
        if not parents:
            reasons.append(f"轮部件 {ps}（{p.get('名称')}）在整车设计.连接 中缺少挂载连接，无法确认挂载点。")
            continue
        parent_short = parents[0]
        if parent_short == chassis_short:
            mount = "chassis"
        elif parent_short in mech_id_by_short:
            mount = mech_id_by_short[parent_short]
        else:
            reasons.append(f"轮部件 {ps} 挂载于未知父部件 {parent_short!r}，无法交叉核对。")
            continue

        mount_cands = specs_by_mount.get(mount, [])
        if not mount_cands:
            reasons.append(f"轮部件 {ps} 挂载于 {mount!r}，但入模数值参数.轮组 中无此挂载点的轮组。")
            continue

        if len(mount_cands) == 1:
            # Verify dx does not actively contradict if dx is stated explicitly in 安装位置
            target_w = mount_cands[0]
            px, _ = _parse_xy_from_location(str(p.get("安装位置", "")))
            wdx = float(target_w.get("dx", 0.0))
            # Note: for mechanism-mounted wheels (e.g. noseWheels on extension), 安装位置 often gives
            # initial vehicle-CG x≈+500mm while local wheel dx=0.0 relative to mechanism tip!
            # So only require exact dx match when mounted on chassis.
            if mount == "chassis" and px is not None and abs(px - wdx) > 0.015:
                reasons.append(
                    f"信号2冲突：轮部件 {ps} 安装位置 x={px} m 与轮组 {target_w['id']}.dx={wdx} m 不一致。"
                )
                continue
            signal2_groups[str(target_w["id"])].append(ps)
        else:
            # Multiple wheel specs on the same mount -> match by explicit V14 部件编号 (if uniquely bound) or dx/dz
            px, pz = _parse_xy_from_location(str(p.get("安装位置", "")))
            direct_by_part = [w for w in mount_cands if str(w.get("部件编号") or "").strip() == ps]
            if len(direct_by_part) == 1:
                target_w = direct_by_part[0]
                wdx = float(target_w.get("dx", 0.0))
                if mount == "chassis" and px is not None and abs(px - wdx) > 0.015:
                    reasons.append(
                        f"信号2冲突：轮部件 {ps} 安装位置 x={px} m 与轮组 {target_w['id']}.dx={wdx} m 不一致。"
                    )
                    continue
                signal2_groups[str(target_w["id"])].append(ps)
                continue
            if px is None:
                reasons.append(
                    f"信号2不足：挂载于 {mount!r} 的轮部件 {ps}（{p.get('名称')}）在 安装位置 中缺少可解析的 x 坐标，"
                    f"无法与 {[w['id'] for w in mount_cands]} 唯一核对。"
                )
                continue
            matched = [w for w in mount_cands if abs(px - float(w.get("dx", 0.0))) <= 0.015]
            if len(matched) > 1 and pz is not None:
                matched_z = [w for w in matched if abs(pz - float(w.get("dz", 0.0))) <= 0.015]
                if matched_z:
                    matched = matched_z
            if len(matched) != 1:
                reasons.append(
                    f"信号2不唯一：轮部件 {ps}（x={px} m）匹配到 {[w['id'] for w in matched]}（预期唯一 1 组）。"
                )
                continue
            signal2_groups[str(matched[0]["id"])].append(ps)

    if reasons:
        return {}, reasons

    for wid, members in signal2_groups.items():
        if not members:
            reasons.append(f"仿真轮组 {wid!r} 未能从整车设计.部件 中匹配到任何部件。")
    if reasons:
        return {}, reasons

    # 6. Signal 1: `整车设计.仿真表达[].对象` cross-check against Signal 2
    # Extract wheel-only subgroup expressions (strict subset of wheel_part_shorts, or single-group full set)
    signal1_wheel_subgroups: list[tuple[frozenset[str], dict[str, Any]]] = []
    mentioned_wheel_shorts: set[str] = set()
    for expr in sim_exprs:
        objs = expr.get("对象")
        if not isinstance(objs, list) or not objs:
            continue
        obj_set = frozenset(str(o) for o in objs)
        mentioned_wheel_shorts |= (obj_set & wheel_part_shorts)
        if obj_set <= wheel_part_shorts:
            expr_text = f"{expr.get('模型表达', '')} {expr.get('设计或近似', '')}"
            # Strict subgroup or explicit merge/group expression (not the all-wheels terrain entry)
            is_strict_sub = len(obj_set) < len(wheel_part_shorts)
            is_single_group_case = len(wheel_specs) == 1
            if (is_strict_sub or is_single_group_case) and _MERGE_EXPR_RE.search(expr_text):
                signal1_wheel_subgroups.append((obj_set, expr))

    has_many_to_one = any(len(m) > 1 for m in signal2_groups.values())

    if has_many_to_one:
        # STRICT R1 RED LINE: Every many-to-one merged group MUST be explicitly corroborated by Signal 1,
        # and NO Signal 1 wheel-grouping entry may disagree with Signal 2!
        s2_sets = {frozenset(m): wid for wid, m in signal2_groups.items()}
        s1_sets_found: set[frozenset[str]] = set()
        for obj_set, expr in signal1_wheel_subgroups:
            if len(obj_set) >= 2:
                if obj_set not in s2_sets:
                    reasons.append(
                        f"双信号冲突：仿真表达将 {sorted(obj_set)} 归为一组，但与轮组 dx/安装位置 核对分组 "
                        f"{ {k: v for k, v in signal2_groups.items()} } 不一致。"
                    )
                    continue
                # Also cross-check x coordinate if stated inside the 仿真表达 text
                wid = s2_sets[obj_set]
                w_spec = next(w for w in wheel_specs if str(w["id"]) == wid)
                ex_x, _ = _parse_xy_from_location(str(expr.get("设计或近似", "")))
                if ex_x is not None and abs(ex_x - float(w_spec.get("dx", 0.0))) > 0.015:
                    reasons.append(
                        f"双信号坐标冲突：仿真表达对 {sorted(obj_set)} 给出 x={ex_x} m，与轮组 {wid}.dx={w_spec.get('dx')} m 不一致。"
                    )
                s1_sets_found.add(obj_set)
        for wid, members in signal2_groups.items():
            if len(members) > 1 and frozenset(members) not in s1_sets_found:
                reasons.append(
                    f"缺少信号1佐证：轮组 {wid!r} 对应多部件 {members}，但整车设计.仿真表达[].对象 中未找到对应归并记录，拒绝猜测合并。"
                )
    else:
        # 1-to-1 mapping: verify Signal 1 mentions every wheel part AND never contradicts by merging two distinct groups
        missing_in_s1 = sorted(wheel_part_shorts - mentioned_wheel_shorts)
        if missing_in_s1:
            reasons.append(
                f"信号1缺失：轮部件 {missing_in_s1} 未出现在整车设计.仿真表达[].对象 中，无法完成双信号核对。"
            )
        for obj_set, expr in signal1_wheel_subgroups:
            expr_text = str(expr.get("模型表达", ""))
            # Only flag conflict if Signal 1 explicitly claims to merge two separate wheel parts into ONE wheel group
            if len(obj_set) >= 2 and re.search(r"合并为.{0,6}轮组", expr_text):
                reasons.append(
                    f"双信号冲突：仿真表达声称合并 {sorted(obj_set)} 为单一轮组，但入模数值参数.轮组 将其拆分为独立轮组。"
                )

    if reasons:
        return {}, reasons

    # 7. Compute equivalent counts and notes cleanly
    wheel_mapping: dict[str, dict[str, Any]] = {}
    for w in wheel_specs:
        wid = str(w["id"])
        members = signal2_groups[wid]
        primary_short = members[0]
        if len(members) > 1:
            eq_count = sum(int(part_by_short[m].get("数量", 1) or 1) for m in members)
            eq_note = f"左右等效 x{eq_count}"
        else:
            p = part_by_short[primary_short]
            qty = int(p.get("数量", 1) or 1)
            combined_txt = f"{p.get('名称', '')} {p.get('安装位置', '')}"
            if qty > 1:
                eq_count = qty
                eq_note = f"左右等效 x{eq_count}"
            elif _PAIR_EQUIV_TEXT_RE.search(combined_txt):
                eq_count = 2
                eq_note = "左右等效 x2"
            else:
                eq_count = 1
                eq_note = ""
        wheel_mapping[wid] = {
            "short_name": primary_short,
            "members": members,
            "equivalent_count": eq_count,
            "equivalent_note": eq_note,
            "part_docs": [part_by_short[m] for m in members],
        }

    return {
        "chassis_short": chassis_short,
        "chassis_part": chassis_part,
        "payload_short": payload_short,
        "payload_part": payload_part,
        "mech_short_by_id": mech_short_by_id,
        "mech_id_by_short": mech_id_by_short,
        "wheel_mapping": wheel_mapping,
        "part_by_short": part_by_short,
    }, []


def _build_locked_maps(
    ver: dict[str, Any],
    cand: dict[str, Any],
    chassis: ChassisIR,
    wheels: list[WheelGroupIR],
    mechanisms: list[MechanismIR],
    terrain: TerrainIR,
    solver: SolverIR,
    requirements: list[RequirementIR],
    manifest: dict[str, Any] | None,
) -> dict[str, dict[str, Any]]:
    """Fuse ``原字段口径[].state`` + ``字段清单`` + ``manifest.source`` into SysML @Locked & audit locked_keys."""
    field_by_pos: dict[tuple[str, int], dict[str, Any]] = {}
    for row in cand.get("字段清单", []):
        if isinstance(row, dict) and row.get("填写页") is not None and row.get("行") is not None:
            field_by_pos[(str(row["填写页"]), int(row["行"]))] = row

    locked_fields: list[tuple[str, str]] = []  # (field_name, state)
    for row in ver.get("原字段口径", []):
        if not isinstance(row, dict):
            continue
        state = row.get("state")
        if state == "用户锁定":
            sheet = str(row.get("sheet", ""))
            rnum = int(row.get("row", 0))
            frow = field_by_pos.get((sheet, rnum))
            fname = str(frow.get("字段名", "")) if frow else ""
            if fname:
                locked_fields.append((fname, str(state)))

    locked_keys: dict[str, dict[str, Any]] = {}
    manifest_source = manifest.get("source", {}) if isinstance(manifest, dict) and isinstance(manifest.get("source"), dict) else {}
    wheel_by_id = {w.id: w for w in wheels}

    def _lookup_manifest_source(prefix: str, attr: str) -> tuple[str | None, dict[str, Any] | None]:
        if not manifest_source:
            return None, None
        candidates: list[str] = []
        if prefix in ("chassis", "environment", "solver", "R_MISSION"):
            candidates.append(attr)
            if prefix == "chassis" and attr == "pitchInertia":
                candidates.append("lockedPitchInertia")
            if prefix == "environment" and attr == "landingRun":
                candidates.append("topLanding")
            if prefix == "solver":
                solver_map = {
                    "stopTime": "stop_time_s",
                    "outputInterval": "output_interval_s",
                    "maxStep": "max_step_s",
                    "tolerance": "tolerance",
                }
                if attr in solver_map:
                    candidates.append(solver_map[attr])
        else:
            candidates.append(f"{prefix}_{attr}")
            # V13Planar flat fallback keys
            w = wheel_by_id.get(prefix)
            if w is not None:
                is_aux = w.role == "auxiliary"
                if attr in ("frictionMu", "contactK", "contactC", "slipScale"):
                    candidates.append(attr)
                elif attr == "radius":
                    candidates.append("radiusNose" if is_aux else "radiusMain")
                elif attr == "torqueLimit":
                    candidates.append("torqueLimitNose" if is_aux else "torqueLimitMain")
                elif attr == "wheelInertia":
                    candidates.append("wheelInertiaNose" if is_aux else "wheelInertiaMain")
                elif attr in ("dx", "dz"):
                    axis = "X" if attr == "dx" else "Z"
                    if is_aux:
                        candidates.append(f"axle{axis}Nose")
                    elif w.dx >= 0.0:
                        candidates.append(f"axle{axis}Front")
                    else:
                        candidates.append(f"axle{axis}Rear")
        for ck in candidates:
            if ck in manifest_source and isinstance(manifest_source[ck], dict):
                return ck, manifest_source[ck]
        return None, None

    def _lock_attr(obj_locked: dict[str, str], prefix: str, attr: str, field_name: str, state: str) -> None:
        obj_locked[attr] = "user"
        full_key = f"{prefix}.{attr}"
        if full_key in locked_keys:
            existing = locked_keys[full_key]
            sfields = existing.setdefault("sheet_fields", [])
            if field_name not in sfields:
                sfields.append(field_name)
            return
        entry: dict[str, Any] = {
            "source": "user",
            "sheet_fields": [field_name],
            "state": state,
        }
        m_key, ms = _lookup_manifest_source(prefix, attr)
        if m_key is not None and ms is not None:
            entry["manifest_source_key"] = m_key
            if ms.get("source_category"):
                entry["manifest_source_category"] = str(ms["source_category"])
            elif ms.get("field"):
                entry["manifest_field"] = str(ms["field"])
        locked_keys[full_key] = entry

    for fname, state in locked_fields:
        if fname == "轮地摩擦系数":
            for w in wheels:
                _lock_attr(w.locked_attrs, w.id, "frictionMu", fname, state)
        elif fname in ("接触参数与试验数据", "接触刚度、阻尼与试验数据"):
            for w in wheels:
                _lock_attr(w.locked_attrs, w.id, "contactK", fname, state)
                _lock_attr(w.locked_attrs, w.id, "contactC", fname, state)
                _lock_attr(w.locked_attrs, w.id, "slipScale", fname, state)
        elif fname in ("已知车辆质量", "任务载荷质量"):
            _lock_attr(chassis.locked_attrs, chassis.id, "bodyMass", fname, state)
        elif fname == "整车俯仰转动惯量":
            _lock_attr(chassis.locked_attrs, chassis.id, "pitchInertia", fname, state)
        elif fname == "起步状态":
            _lock_attr(chassis.locked_attrs, chassis.id, "initialBodyX", fname, state)
            _lock_attr(chassis.locked_attrs, chassis.id, "initialBodyZ", fname, state)
            _lock_attr(chassis.locked_attrs, chassis.id, "initialPitch", fname, state)
        elif fname == "驱动与控制策略":
            if chassis.speed_target is not None:
                _lock_attr(chassis.locked_attrs, chassis.id, "speedTarget", fname, state)
            if chassis.speed_scale is not None:
                _lock_attr(chassis.locked_attrs, chassis.id, "speedScale", fname, state)
        elif fname == "主轮外径":
            for w in wheels:
                if w.role == "main":
                    _lock_attr(w.locked_attrs, w.id, "radius", fname, state)
        elif fname == "辅助轮外径":
            for w in wheels:
                if w.role == "auxiliary":
                    _lock_attr(w.locked_attrs, w.id, "radius", fname, state)
        elif fname in ("轮轴安装位置（可填轴距和高低差）", "轮轴安装位置（轴距与高低差）"):
            for w in wheels:
                if w.mount == "chassis":
                    _lock_attr(w.locked_attrs, w.id, "dx", fname, state)
                    _lock_attr(w.locked_attrs, w.id, "dz", fname, state)
        elif fname == "主驱动额定扭矩":
            for w in wheels:
                if w.role == "main" and w.driven:
                    _lock_attr(w.locked_attrs, w.id, "torqueLimit", fname, state)
        elif fname == "辅助驱动额定扭矩":
            for w in wheels:
                if w.role == "auxiliary" and w.driven:
                    _lock_attr(w.locked_attrs, w.id, "torqueLimit", fname, state)
        elif fname == "轮组转动惯量":
            for w in wheels:
                _lock_attr(w.locked_attrs, w.id, "wheelInertia", fname, state)
        elif fname == "摆臂安装位置与臂长":
            for m in mechanisms:
                if m.kind == "SwingArm":
                    _lock_attr(m.locked_attrs, m.id, "dx", fname, state)
                    _lock_attr(m.locked_attrs, m.id, "dz", fname, state)
                    _lock_attr(m.locked_attrs, m.id, "armDx", fname, state)
        elif fname == "摆臂起始姿态与工作摆角":
            for m in mechanisms:
                if m.kind == "SwingArm":
                    _lock_attr(m.locked_attrs, m.id, "phiMinDeg", fname, state)
                    _lock_attr(m.locked_attrs, m.id, "phiMaxDeg", fname, state)
                    _lock_attr(m.locked_attrs, m.id, "phiInitDeg", fname, state)
        elif fname == "摆臂驱动扭矩与速度":
            for m in mechanisms:
                if m.kind == "SwingArm":
                    _lock_attr(m.locked_attrs, m.id, "maxTorque", fname, state)
                    _lock_attr(m.locked_attrs, m.id, "maxOmega", fname, state)
        elif fname == "伸缩长度与行程":
            for m in mechanisms:
                if m.kind == "Slider":
                    _lock_attr(m.locked_attrs, m.id, "sMin", fname, state)
                    _lock_attr(m.locked_attrs, m.id, "sMax", fname, state)
                    _lock_attr(m.locked_attrs, m.id, "sInit", fname, state)
        elif fname == "伸缩驱动推力与速度":
            for m in mechanisms:
                if m.kind == "Slider":
                    _lock_attr(m.locked_attrs, m.id, "maxForce", fname, state)
                    _lock_attr(m.locked_attrs, m.id, "maxSpeed", fname, state)
        elif fname == "连续台阶数" and terrain.step_count is not None:
            _lock_attr(terrain.locked_attrs, "environment", "stepCount", fname, state)
        elif fname == "台阶高度" and terrain.step_rise is not None:
            _lock_attr(terrain.locked_attrs, "environment", "stepRise", fname, state)
        elif fname == "踏步深度" and terrain.step_run is not None:
            _lock_attr(terrain.locked_attrs, "environment", "stepRun", fname, state)
        elif fname == "起点、平台与出口":
            if terrain.first_riser_x is not None:
                _lock_attr(terrain.locked_attrs, "environment", "firstRiserX", fname, state)
            if terrain.first_drop_x is not None:
                _lock_attr(terrain.locked_attrs, "environment", "firstDropX", fname, state)
            if terrain.landing_run is not None:
                _lock_attr(terrain.locked_attrs, "environment", "landingRun", fname, state)
            if terrain.down_entry_x is not None:
                _lock_attr(terrain.locked_attrs, "environment", "downEntryX", fname, state)
        elif fname == "特殊台阶说明":
            for tattr, tval in (
                ("lastRise19", terrain.last_rise_19),
                ("lastRise20", terrain.last_rise_20),
                ("gap19", terrain.gap_19),
                ("gap20", terrain.gap_20),
            ):
                if tval is not None:
                    _lock_attr(terrain.locked_attrs, "environment", tattr, fname, state)
        elif fname == "指定的建模与仿真设置":
            _lock_attr(solver.locked_attrs, "solver", "stopTime", fname, state)
            _lock_attr(solver.locked_attrs, "solver", "outputInterval", fname, state)
            _lock_attr(solver.locked_attrs, "solver", "maxStep", fname, state)
            _lock_attr(solver.locked_attrs, "solver", "tolerance", fname, state)
        elif fname == "任务说明与完成条件":
            for req in requirements:
                if req.short_name == "R_MISSION":
                    locked_keys["R_MISSION"] = {"source": "user", "sheet_fields": [fname], "state": state}

    return locked_keys


def _extract_planar_route_anchors(
    cand: dict[str, Any],
    params: dict[str, Any],
    manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Enrich ``V13Planar`` terrain & mission exit anchors from ``字段清单`` / ``完成判据`` / ``manifest`` when absent in ``params``."""
    out = dict(params)
    scale = {"m": 1.0, "cm": 0.01, "mm": 0.001}

    flist = cand.get("字段清单") if isinstance(cand.get("字段清单"), list) else []
    field_text: dict[str, str] = {}
    for row in flist:
        if isinstance(row, dict) and row.get("字段名") and row.get("候选值") is not None:
            field_text[str(row["字段名"])] = str(row["候选值"]).translate(_MINUS_TRANS)

    def _put_scaled(key: str, num_str: str, unit_str: str) -> None:
        if key not in out:
            out[key] = _clean_float(float(num_str) * scale[unit_str.lower()])

    def _valid_exit_anchor(key: str, val: float) -> bool:
        down_entry = out.get("downEntryX")
        first_riser = out.get("firstRiserX")
        if key == "upExitX":
            if isinstance(first_riser, (int, float)) and val <= float(first_riser):
                return False
            if isinstance(down_entry, (int, float)) and val >= float(down_entry):
                return False
        elif key == "downExitX":
            if isinstance(down_entry, (int, float)) and val <= float(down_entry):
                return False
        return True

    def _put_exit_scaled(key: str, num_str: str, unit_str: str) -> None:
        if key in out:
            return
        val = _clean_float(float(num_str) * scale[unit_str.lower()])
        if _valid_exit_anchor(key, val):
            out[key] = val

    # 1. Special steps: lastRise19, lastRise20, gap19, gap20
    special = field_text.get("特殊台阶说明", "")
    if special:
        m_rise = re.search(
            rf"上行第\s*\d+\s*[、,，]\s*\d+\s*级高\s*({_NUMBER_RE})\s*[、,，]\s*({_NUMBER_RE})\s*(mm|cm|m)(?![A-Za-z])",
            special,
            re.IGNORECASE,
        )
        if m_rise:
            _put_scaled("lastRise19", m_rise.group(1), m_rise.group(3))
            _put_scaled("lastRise20", m_rise.group(2), m_rise.group(3))
        m_gap = re.search(
            rf"水平间距(?:分别为|为)?\s*({_NUMBER_RE})\s*[、,，]\s*({_NUMBER_RE})\s*(mm|cm|m)(?![A-Za-z])",
            special,
            re.IGNORECASE,
        )
        if m_gap:
            _put_scaled("gap19", m_gap.group(1), m_gap.group(3))
            _put_scaled("gap20", m_gap.group(2), m_gap.group(3))

    # 2. Route anchors: firstRiserX, topLanding, downEntryX, exitBaselineX
    geom = field_text.get("起点、平台与出口", "")
    last_riser_hint: float | None = None
    if geom:
        for key, pat in (
            ("firstRiserX", rf"上行首级\s*x\s*=\s*({_NUMBER_RE})\s*(mm|cm|m)(?![A-Za-z])"),
            ("topLanding", rf"顶部平台\s*(?:长|长度|为)?\s*({_NUMBER_RE})\s*(mm|cm|m)(?![A-Za-z])"),
            ("downEntryX", rf"下行入口\s*x\s*=\s*({_NUMBER_RE})\s*(mm|cm|m)(?![A-Za-z])"),
            ("exitBaselineX", rf"出口基准\s*x\s*=\s*({_NUMBER_RE})\s*(mm|cm|m)(?![A-Za-z])"),
        ):
            m_hit = re.search(pat, geom, re.IGNORECASE)
            if m_hit:
                _put_scaled(key, m_hit.group(1), m_hit.group(2))
        m_last_up = re.search(
            rf"上行末级\s*(?:竖面\s*)?x\s*=\s*({_NUMBER_RE})\s*(mm|cm|m)(?![A-Za-z])",
            geom,
            re.IGNORECASE,
        )
        if m_last_up:
            last_riser_hint = _clean_float(float(m_last_up.group(1)) * scale[m_last_up.group(2).lower()])

    # 3. Mission exit lines: upExitX, downExitX from 完成判据 / 任务说明与完成条件
    # Match x= / x> / x>= / x≥ / x_w-r_g> / x_trail>= etc., while strictly excluding "入口"/"逐级" stages.
    x_thresh_re = (
        rf"(?:x(?:_[A-Za-z0-9]+)?(?:\s*-\s*r(?:_[A-Za-z0-9]+)?)?)\s*(?:>=|≥|>|=)\s*({_NUMBER_RE})\s*(mm|cm|m)(?![A-Za-z])"
    )
    criteria = cand.get("完成判据") if isinstance(cand.get("完成判据"), list) else []
    for item in criteria:
        if not isinstance(item, dict):
            continue
        stage = str(item.get("任务阶段", ""))
        crit_txt = str(item.get("判据", "")).translate(_MINUS_TRANS)
        if "upExitX" not in out and re.search(r"上楼|上行|登顶", stage) and not re.search(r"逐级|入口", stage):
            m_up = re.search(
                rf"(?:达到或超过|大于或等于|严格满足|严格大于|超过|越过|大于|通过|满足)[^。\n]{{0,36}}?{x_thresh_re}",
                crit_txt,
                re.IGNORECASE,
            ) or re.search(x_thresh_re, crit_txt, re.IGNORECASE)
            if m_up:
                _put_exit_scaled("upExitX", m_up.group(1), m_up.group(2))
            elif last_riser_hint is not None:
                m_off = re.search(rf"末级竖面后\s*({_NUMBER_RE})\s*(mm|cm|m)(?![A-Za-z])", crit_txt, re.IGNORECASE)
                if m_off:
                    val = _clean_float(last_riser_hint + float(m_off.group(1)) * scale[m_off.group(2).lower()])
                    if _valid_exit_anchor("upExitX", val):
                        out["upExitX"] = val
        if (
            "downExitX" not in out
            and "入口" not in stage
            and re.search(r"整路|离场|出口|(?:下楼|下行).{0,8}(?:完成|离场|出口)", stage)
        ):
            m_dn = re.search(
                rf"(?:严格大于|严格满足|达到或超过|大于或等于|大于|超过|越过|通过|满足)[^。\n]{{0,36}}?{x_thresh_re}",
                crit_txt,
                re.IGNORECASE,
            ) or re.search(x_thresh_re, crit_txt, re.IGNORECASE)
            if m_dn:
                _put_exit_scaled("downExitX", m_dn.group(1), m_dn.group(2))
            elif isinstance(out.get("exitBaselineX"), (int, float)):
                m_off2 = re.search(rf"出口基准后\s*({_NUMBER_RE})\s*(mm|cm|m)(?![A-Za-z])", crit_txt, re.IGNORECASE)
                if m_off2:
                    val = _clean_float(float(out["exitBaselineX"]) + float(m_off2.group(1)) * scale[m_off2.group(2).lower()])
                    if _valid_exit_anchor("downExitX", val):
                        out["downExitX"] = val

    task_txt = field_text.get("任务说明与完成条件", "")
    if task_txt:
        if "upExitX" not in out:
            m_up2 = re.search(
                rf"上行末级竖面后\s*{_NUMBER_RE}\s*(?:mm|cm|m)\s*[（(]\s*{x_thresh_re}",
                task_txt,
                re.IGNORECASE,
            )
            if m_up2:
                _put_exit_scaled("upExitX", m_up2.group(1), m_up2.group(2))
        if "downExitX" not in out:
            m_dn2 = re.search(
                rf"下楼出口基准后\s*{_NUMBER_RE}\s*(?:mm|cm|m)\s*[（(]\s*{x_thresh_re}",
                task_txt,
                re.IGNORECASE,
            )
            if m_dn2:
                _put_exit_scaled("downExitX", m_dn2.group(1), m_dn2.group(2))

    # 4. Fallback to manifest parameters ONLY for keys still absent after authoritative design text,
    #    subject to geometric sanity so a stale/broken manifest cannot poison fresh build-sysml!
    if isinstance(manifest, dict) and isinstance(manifest.get("parameters"), dict):
        mp = manifest["parameters"]
        for k in (
            "firstRiserX",
            "topLanding",
            "downEntryX",
            "lastRise19",
            "lastRise20",
            "gap19",
            "gap20",
            "exitBaselineX",
            "upExitX",
            "downExitX",
        ):
            if k not in out and isinstance(mp.get(k), (int, float)) and not isinstance(mp.get(k), bool):
                val = _clean_float(mp[k])
                if k in ("upExitX", "downExitX") and not _valid_exit_anchor(k, val):
                    continue
                out[k] = val

    return out


def _build_terrain(params: dict[str, Any], backend_hint: str) -> TerrainIR:
    gravity = _clean_float(params.get("gravity", 9.81))
    if isinstance(params.get("地形"), dict):
        t = params["地形"]
        ttype = str(t["类型"])

        def _f(k: str) -> float | None:
            return _clean_float(t[k]) if k in t and t[k] is not None else None

        def _i(k: str) -> int | None:
            return int(t[k]) if k in t and t[k] is not None else None

        def _seq(k: str) -> list[float] | None:
            return [_clean_float(x) for x in t[k]] if isinstance(t.get(k), list) else None

        return TerrainIR(
            gravity=gravity,
            terrain_type=ttype,
            step_count=_i("stepCount"),
            step_rise=_f("stepRise"),
            step_run=_f("stepRun"),
            step_drop=_f("stepDrop"),
            first_riser_x=_f("firstRiserX"),
            first_drop_x=_f("firstDropX"),
            landing_run=_f("landingRun"),
            rises=_seq("rises"),
            drops=_seq("drops"),
            gaps=_seq("gaps"),
            up_rises=_seq("upRises"),
            up_gaps=_seq("upGaps"),
            down_drops=_seq("downDrops"),
            down_gaps=_seq("downGaps"),
            faces=_seq("faces"),
            levels=_seq("levels"),
            flat_z=_f("z") if ttype == "平地" and "z" in t else None,
        )

    # V13Planar flat terrain parameters (lossless reversible, mission exit lines excluded!)
    landing = params.get("topLanding", params.get("topPlatformLength", params.get("landingRun")))
    return TerrainIR(
        gravity=gravity,
        terrain_type="双向对称" if landing is not None else "纯上",
        step_count=int(params["stepCount"]) if "stepCount" in params else None,
        step_rise=_clean_float(params["stepRise"]) if "stepRise" in params else None,
        step_run=_clean_float(params["stepRun"]) if "stepRun" in params else None,
        first_riser_x=_clean_float(params["firstRiserX"]) if "firstRiserX" in params else None,
        landing_run=_clean_float(landing) if landing is not None else None,
        last_rise_19=_clean_float(params["lastRise19"]) if "lastRise19" in params else None,
        last_rise_20=_clean_float(params["lastRise20"]) if "lastRise20" in params else None,
        gap_19=_clean_float(params["gap19"]) if "gap19" in params else None,
        gap_20=_clean_float(params["gap20"]) if "gap20" in params else None,
        down_entry_x=_clean_float(params["downEntryX"]) if "downEntryX" in params else None,
    )


def _build_requirements(
    cand: dict[str, Any],
    params: dict[str, Any],
    backend_hint: str,
    has_mechanisms: bool,
) -> tuple[list[RequirementIR], list[VerificationIR]]:
    """Deterministically build Requirements & SimulationJudge Verification bound to verified V13 judge keys."""
    if backend_hint == "V13Planar":
        intrusion_key = "credibility.intrusion_by_wheel.*.value"
        compression_key = "credibility.penetration_by_wheel.*.value"
    else:
        intrusion_key = "credibility.terrain_geometry_by_wheel.*.center_intrusion_m.value"
        compression_key = "credibility.terrain_geometry_by_wheel.*.penetration_ratio.value"

    reqs: list[RequirementIR] = [
        RequirementIR(
            short_name="R_INTRUSION",
            def_name="IntrusionLimit",
            usage_name="intrusionReq",
            doc="各轮轮心穿入地形实体距离不超过可信度上限",
            judge_metric_key=intrusion_key,
            auto_verifiable=True,
            metric_attr_name="maxCenterIntrusion",
            constraint_expr="maxCenterIntrusion <= 1e-07",
        ),
        RequirementIR(
            short_name="R_COMPRESSION",
            def_name="CompressionLimit",
            usage_name="compressionReq",
            doc="各轮接触压入量相对半径之比不超过可信度上限",
            judge_metric_key=compression_key,
            auto_verifiable=True,
            metric_attr_name="maxCompressionRatio",
            constraint_expr="maxCompressionRatio <= 0.2",
        ),
        RequirementIR(
            short_name="R_ENERGY",
            def_name="EnergyResidualLimit",
            usage_name="energyReq",
            doc="系统机械能、驱动功与耗散能量平衡残差比不超过可信度上限",
            judge_metric_key="credibility.integrated_energy_residual_ratio.value",
            auto_verifiable=True,
            metric_attr_name="energyResidualRatio",
            constraint_expr="energyResidualRatio <= 0.01",
        ),
    ]

    if has_mechanisms:
        reqs.append(
            RequirementIR(
                short_name="R_STOP_PENETRATION",
                def_name="StopPenetrationLimit",
                usage_name="stopPenetrationReq",
                doc="活动机构机械硬限位最大穿入深度不超过安全上限",
                judge_metric_key="credibility.max_stop_penetration_mm",
                judge_unit_scale=0.001,  # judge reports mm -> multiply by 0.001 to compare against SI meters (<= 0.002 m)
                auto_verifiable=True,
                metric_attr_name="maxStopPenetration",
                constraint_expr="maxStopPenetration <= 0.002",
            )
        )

    if backend_hint == "V13MultiBody":
        reqs.append(
            RequirementIR(
                short_name="R_TIP_OVER",
                def_name="TipOverLimit",
                usage_name="tipOverReq",
                doc="全程车身俯仰角保持在非翻覆安全区间内",
                judge_metric_key="tip_over.occurred",
                auto_verifiable=True,
                metric_attr_name="pitchDeg",
                constraint_expr="pitchDeg > -90.0 and pitchDeg < 90.0",
            )
        )

    # Procedural R_MISSION: qualitative number-free doc from 完成判据 stages + mission criterion lines (NOT in Environment!)
    raw_criteria = cand.get("完成判据") if isinstance(cand.get("完成判据"), list) else []
    stage_names: list[str] = []
    for item in raw_criteria:
        if isinstance(item, dict) and item.get("任务阶段"):
            cleaned_stage = _strip_digits_for_doc(str(item["任务阶段"]), fallback="")
            if cleaned_stage and cleaned_stage not in stage_names:
                stage_names.append(cleaned_stage)
    if stage_names:
        mission_doc = "过程判定任务完成条件，覆盖阶段：" + "、".join(stage_names) + "；最终结论由轨迹判读产出"
    else:
        mission_doc = "过程判定任务完成条件，最终结论由轨迹判读产出"

    mission_params: dict[str, float] = {}
    if "upExitX" in params:
        mission_params["upExitX"] = _clean_float(params["upExitX"])
    elif "upCompleteX" in params:
        mission_params["upExitX"] = _clean_float(params["upCompleteX"])
    if "downExitX" in params:
        mission_params["downExitX"] = _clean_float(params["downExitX"])
    elif "exitCompleteX" in params:
        mission_params["downExitX"] = _clean_float(params["exitCompleteX"])
    if "exitBaselineX" in params:
        mission_params["exitBaselineX"] = _clean_float(params["exitBaselineX"])
    # Note: derived geometric quantities (downLastRiserX, totalRise) are intentionally excluded to avoid M2 drift.

    reqs.append(
        RequirementIR(
            short_name="R_MISSION",
            def_name="MissionCompletion",
            usage_name="missionReq",
            doc=mission_doc,
            judge_metric_key="task.conclusion",
            auto_verifiable=True,
            metric_attr_name=None,
            constraint_expr=None,
            extra_params=mission_params,
        )
    )

    verifs = [
        VerificationIR(
            def_name="SimulationJudge",
            subject_name="vehicle",
            subject_type="ClimbingVehicle",
            verified_reqs=[r.usage_name for r in reqs if r.auto_verifiable],
        )
    ]
    return reqs, verifs


def _sanitize_for_audit(obj: Any) -> Any:
    """Recursively strip forbidden physical keys and stringify non-physical numbers for zero-numeric-duplication audit."""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if k in AUDIT_FORBIDDEN_KEYS:
                continue
            out[k] = _sanitize_for_audit(v)
        return out
    if isinstance(obj, list):
        return [_sanitize_for_audit(x) for x in obj]
    if isinstance(obj, bool) or obj is None or isinstance(obj, str):
        return obj
    # Convert any residual integer metadata (like Excel row numbers or receipt counts) to string label
    return str(obj)


def _build_spec_audit(
    design_doc: dict[str, Any],
    ver: dict[str, Any],
    cand: dict[str, Any],
    ir: VehicleModelIR,
    mapping: dict[str, Any],
    locked_keys: dict[str, dict[str, Any]],
    mech_specs: list[dict[str, Any]],
    manifest: dict[str, Any] | None,
) -> SpecAudit:
    """Build zero-numeric-duplication ``spec_audit.json`` per R6."""
    vd = cand.get("整车设计", {})
    params = cand.get("入模数值参数", {})
    flist = cand.get("字段清单", [])

    # Join `原字段口径` state by (sheet, row)
    state_by_pos: dict[tuple[str, int], dict[str, Any]] = {}
    for row in ver.get("原字段口径", []):
        if isinstance(row, dict) and row.get("sheet") is not None and row.get("row") is not None:
            state_by_pos[(str(row["sheet"]), int(row["row"]))] = row

    field_sources: list[dict[str, Any]] = []
    for row in flist:
        if not isinstance(row, dict):
            continue
        sheet = str(row.get("填写页", ""))
        rnum = row.get("行")
        row_ref = f"{sheet}!R{rnum}" if sheet and rnum is not None else sheet
        orig_meta = state_by_pos.get((sheet, int(rnum)), {}) if rnum is not None else {}
        field_sources.append({
            "field_name": str(row.get("字段名", "")),
            "row_ref": row_ref,
            "source_category": str(row.get("来源类别", "")),
            "lock_state": orig_meta.get("state"),
            "unit": str(row.get("单位", "")) if row.get("单位") is not None else "",
            "purpose": str(row.get("用途", "")) if row.get("用途") is not None else "",
            "basis_note": str(row.get("依据与假设", "")) if row.get("依据与假设") is not None else "",
            "unverified_impact": row.get("待核影响"),
        })

    # Part audit keyed by SysML short names (ONLY valid IR short names!)
    part_audit: dict[str, dict[str, Any]] = {}
    ch_part = mapping["chassis_part"]
    part_audit[ir.chassis.short_name] = {
        "id": ir.chassis.id,
        "original_name": str(ch_part.get("名称", "")),
        "basis": str(ch_part.get("依据", "")),
        "location_note": str(ch_part.get("安装位置", "")),
    }
    if ir.payload is not None and mapping.get("payload_part"):
        pl_part = mapping["payload_part"]
        part_audit[ir.payload.short_name] = {
            "id": ir.payload.id,
            "original_name": str(pl_part.get("名称", "")),
            "basis": str(pl_part.get("依据", "")),
            "location_note": str(pl_part.get("安装位置", "")),
        }

    wheel_audit: dict[str, dict[str, Any]] = {}
    for w in ir.wheels:
        wm = mapping["wheel_mapping"][w.id]
        part_audit[w.short_name] = {
            "id": w.id,
            "equivalent_members": list(w.equivalent_members),
            "original_names": [str(p.get("名称", "")) for p in wm["part_docs"]],
            "bases": [str(p.get("依据", "")) for p in wm["part_docs"]],
        }
        w_entry: dict[str, Any] = {
            "id": w.id,
            "equivalent_members": list(w.equivalent_members),
            "equivalent_note": w.equivalent_note,
            "wheel_inertia_mode": "override" if w.wheel_inertia_overridden else "formula_default",
        }
        if w.driven and w.equivalent_count > 1:
            w_entry["per_wheel_torque_derivation"] = {
                "source_category": "AI 推算",
                "formula": "torqueLimit / equivalent_count",
                "unit": "N·m/轮",
                "note": "单轮额定扭矩由 model.sysml 轮组总扭矩上限除以等效轮数推算，审计文件不重复存储数值。",
            }
        wheel_audit[w.short_name] = w_entry

    mechanism_audit: dict[str, dict[str, Any]] = {}
    mech_raw_by_id = {str(m["id"]): m for m in mech_specs}
    part_by_short = mapping["part_by_short"]
    for m in ir.mechanisms:
        raw_m = mech_raw_by_id.get(m.id, {})
        mp = part_by_short.get(m.short_name, {})
        part_audit[m.short_name] = {
            "id": m.id,
            "original_name": str(mp.get("名称", "")),
            "basis": str(mp.get("依据", "")),
        }
        mechanism_audit[m.short_name] = {
            "id": m.id,
            "kind": m.kind,
            "control_mode": str(raw_m.get("控制模式", "位置伺服")),
            "action_strategy": str(raw_m.get("动作策略", "")),
        }

    conn_by_short = {str(c.get("编号")): c for c in vd.get("连接", []) if isinstance(c, dict)}
    connection_audit: dict[str, dict[str, Any]] = {}
    for conn in ir.connections:
        orig_entries = [conn_by_short[sn] for sn in conn.merged_members if sn in conn_by_short]
        connection_audit[conn.short_name] = {
            "id": conn.id,
            "joint_type": conn.joint_type,
            "merged_members": list(conn.merged_members),
            "drive_and_reaction_notes": [str(e.get("驱动与反作用", "")) for e in orig_entries],
            "bases": [str(e.get("依据", "")) for e in orig_entries],
        }

    # Provenance (strictly stripped of numeric physical data)
    provenance: dict[str, Any] = {
        "project": str(ver.get("项目", "")),
        "source": str(ver.get("来源", "")),
        "request_sha256": ver.get("请求SHA256"),
        "readback_sha256": ver.get("读回结果SHA256"),
        "raw_reply_sha256": ver.get("原始回复SHA256"),
        "actual_reply_request_sha256": ver.get("实际回复请求SHA256"),
        "previous_version": ver.get("上一版"),
        "modification": _sanitize_for_audit(ver.get("修改")),
        "input_record": _sanitize_for_audit(ver.get("输入记录")),
        "reply_registry": _sanitize_for_audit(ver.get("回复登记")),
        "confirmation_receipt": _sanitize_for_audit(design_doc.get("确认回执")),
    }
    if isinstance(manifest, dict):
        provenance["manifest_mapping_schema"] = manifest.get("mapping_schema")
        provenance["manifest_design_sha256"] = manifest.get("design_sha256")
        provenance["manifest_model_name"] = manifest.get("model_name")

    modeling_basis = {
        "inertia_basis": str(params.get("俯仰惯量口径", "未指定")),
        "backend_hint": ir.backend_hint,
        "chassis_net_policy": "车架净重/质心补偿/Steiner净惯量不写入 model.sysml 与 ir.py，由 M2 物理校验器按输入实时反算。",
    }

    narrative = {
        "task_summary": str(cand.get("任务摘要", "")),
        "business_time_limit": str(cand.get("业务时限", "")),
        "min_speed": str(cand.get("最低速度", "")),
        "clarifications": _sanitize_for_audit(cand.get("需澄清事项", [])),
        "applicability_and_unknowns": _sanitize_for_audit(cand.get("适用条件与未知", [])),
    }

    mission_criteria = _sanitize_for_audit(cand.get("完成判据", []))

    engineering_notes = {
        "spatial_layout": _sanitize_for_audit(vd.get("空间布置", [])),
        "mass_and_inertia": _sanitize_for_audit(vd.get("质量与惯量", [])),
        "drive_and_operation": _sanitize_for_audit(vd.get("驱动与工作方式", [])),
        "simulation_expression": _sanitize_for_audit(vd.get("仿真表达", [])),
        "required_observations": _sanitize_for_audit(cand.get("所需观测", [])),
    }

    return SpecAudit(
        project=str(ver.get("项目", "")),
        backend_hint=ir.backend_hint,
        provenance=provenance,
        modeling_basis=modeling_basis,
        locked_keys=locked_keys,
        part_audit=part_audit,
        connection_audit=connection_audit,
        wheel_audit=wheel_audit,
        mechanism_audit=mechanism_audit,
        field_sources=field_sources,
        narrative=narrative,
        mission_criteria=mission_criteria,
        engineering_notes=engineering_notes,
    )


def build_from_design(
    design_doc: dict[str, Any],
    manifest: dict[str, Any] | None = None,
    *,
    package_name: str | None = None,
) -> BuildResult:
    """Build ``model.sysml``, ``spec_audit.json``, and validated ``VehicleModelIR`` from V13 design JSON."""
    coverage_gaps = check_design_coverage(design_doc)
    ver = design_doc["设计版本"] if "设计版本" in design_doc else design_doc
    cand = ver["整车候选"] if "整车候选" in ver else ver
    vd = cand.get("整车设计", {})
    params = cand.get("入模数值参数", {})

    backend_hint = _detect_backend(params, manifest)
    if backend_hint == "V13Planar":
        wheel_specs = _synthesize_planar_wheels(params)
        mech_specs: list[dict[str, Any]] = []
    else:
        wheel_specs = list(params.get("轮组", []))
        mech_specs = list(params.get("机构", []) or [])

    # R1: Dual-signal equivalence cross-check
    mapping, confirm_reasons = _resolve_parts_and_equivalence(
        parts=list(vd.get("部件", [])),
        conns=list(vd.get("连接", [])),
        sim_exprs=list(vd.get("仿真表达", [])),
        wheel_specs=wheel_specs,
        mech_specs=mech_specs,
    )
    if confirm_reasons:
        return BuildResult(
            status="needs_confirmation",
            confirmation_reasons=confirm_reasons,
            coverage_gaps=coverage_gaps,
        )

    # Build ChassisIR (ONLY direct inputs — NEVER derived net chassis mass/cm/inertia!)
    ch_part = mapping["chassis_part"]
    pitch_inertia_raw = params.get("pitchInertia", params.get("lockedPitchInertia"))
    if "initialPitchDeg" in params:
        init_pitch = math.radians(float(params["initialPitchDeg"]))
    else:
        init_pitch = float(params.get("initialPitch", CHASSIS_DEFAULTS["initialPitch"]))

    chassis = ChassisIR(
        short_name=mapping["chassis_short"],
        id="chassis",
        zh_name=_strip_digits_for_doc(str(ch_part.get("名称", "车架总成")), fallback="车架总成"),
        body_mass=_clean_float(params["bodyMass"]),
        pitch_inertia=_clean_float(pitch_inertia_raw),
        initial_body_x=_clean_float(params.get("initialBodyX", CHASSIS_DEFAULTS["initialBodyX"])),
        initial_body_z=_clean_float(params["initialBodyZ"]),
        initial_pitch=_clean_float(init_pitch),
        initial_vx=_clean_float(params.get("initialVx", CHASSIS_DEFAULTS["initialVx"])),
        initial_vz=_clean_float(params.get("initialVz", CHASSIS_DEFAULTS["initialVz"])),
        initial_pitch_rate=_clean_float(params.get("initialPitchRate", CHASSIS_DEFAULTS["initialPitchRate"])),
        body_damping=_clean_float(params.get("bodyDamping", CHASSIS_DEFAULTS["bodyDamping"])),
        pitch_damping=_clean_float(params.get("pitchDamping", CHASSIS_DEFAULTS["pitchDamping"])),
        speed_target=_clean_float(params["speedTarget"]) if "speedTarget" in params else None,
        speed_scale=_clean_float(params["speedScale"]) if "speedScale" in params else None,
    )

    payload: PayloadIR | None = None
    if mapping.get("payload_part") is not None:
        pl_part = mapping["payload_part"]
        pl_short = mapping["payload_short"]
        payload = PayloadIR(
            short_name=pl_short,
            id="payload",
            zh_name=_strip_digits_for_doc(str(pl_part.get("名称", "任务载荷")), fallback="任务载荷"),
            equivalent_note="已并入车身质量",
            equivalent_members=[pl_short],
            equivalent_count=1,
        )

    # Global contact fallbacks
    top_ck = _clean_float(params.get("contactK", WHEEL_DEFAULTS["contactK"]))
    top_cc = _clean_float(params.get("contactC", WHEEL_DEFAULTS["contactC"]))
    top_mu = _clean_float(params.get("frictionMu", WHEEL_DEFAULTS["frictionMu"]))
    top_slip = _clean_float(params.get("slipScale", WHEEL_DEFAULTS["slipScale"]))

    # Build WheelGroupIR list
    wheels: list[WheelGroupIR] = []
    for w in wheel_specs:
        wid = str(w["id"])
        wm = mapping["wheel_mapping"][wid]
        mount_raw = str(w.get("挂载点", "chassis"))
        mount = "chassis" if mount_raw in CHASSIS_MOUNTS else mount_raw
        role = _normalize_wheel_role(w, mount, wheel_specs)
        radius = _clean_float(w["radius"])
        wmass = _clean_float(w["wheelMass"]) if "wheelMass" in w else WHEEL_DEFAULTS["wheelMass"]
        winertia = _clean_float(w["wheelInertia"])
        formula_val = 0.5 * wmass * (radius ** 2)
        overridden = not (wmass > 0.0 and math.isclose(winertia, formula_val, rel_tol=1e-12, abs_tol=1e-15))
        driven = bool(w.get("driven", WHEEL_DEFAULTS["driven"]))
        if not driven:
            tlim = 0.0
        elif "torqueLimit" in w:
            tlim = _clean_float(w["torqueLimit"])
        elif role == "auxiliary" and "torqueLimitNose" in params:
            tlim = _clean_float(params["torqueLimitNose"])
        else:
            tlim = _clean_float(params.get("torqueLimitMain", 0.0))

        zh_raw = str(w.get("名称") or wm["part_docs"][0].get("名称") or wid)
        wheels.append(
            WheelGroupIR(
                short_name=wm["short_name"],
                id=wid,
                zh_name=_strip_digits_for_doc(zh_raw, fallback="轮组"),
                mount=mount,
                dx=_clean_float(w.get("dx", WHEEL_DEFAULTS["dx"])),
                dz=_clean_float(w.get("dz", WHEEL_DEFAULTS["dz"])),
                radius=radius,
                wheel_mass=wmass,
                wheel_inertia=winertia,
                wheel_inertia_expr=DEFAULT_WHEEL_INERTIA_EXPR,
                wheel_inertia_overridden=overridden,
                driven=driven,
                torque_limit=tlim,
                bearing_damping=_clean_float(w.get("bearingDamping", WHEEL_DEFAULTS["bearingDamping"])),
                initial_rel_omega=_clean_float(w.get("initialRelOmega", WHEEL_DEFAULTS["initialRelOmega"])),
                contact_k=_clean_float(w.get("contactK", top_ck)),
                contact_c=_clean_float(w.get("contactC", top_cc)),
                friction_mu=_clean_float(w.get("frictionMu", top_mu)),
                slip_scale=_clean_float(w.get("slipScale", top_slip)),
                equivalent_count=wm["equivalent_count"],
                equivalent_members=list(wm["members"]),
                equivalent_note=wm["equivalent_note"],
                role=role,
            )
        )

    # Build MechanismIR list
    mechanisms: list[MechanismIR] = []
    manifest_params = manifest.get("parameters", {}) if isinstance(manifest, dict) else {}
    for m in mech_specs:
        mid = str(m["id"])
        mshort = mapping["mech_short_by_id"][mid]
        mtype = str(m["类型"])
        mount_raw = str(m.get("挂载点", "chassis"))
        mount = "chassis" if mount_raw in CHASSIS_MOUNTS else mount_raw
        zh_raw = str(m.get("名称") or mapping["part_by_short"][mshort].get("名称") or mid)

        if mtype == "转动摆臂":
            arm_dx = _clean_float(m["armDx"])
            arm_dz = _clean_float(m.get("armDz", SWING_ARM_DEFAULTS["armDz"]))
            arm_mass = _clean_float(m["armMass"]) if "armMass" in m else (
                _clean_float(m["mass"]) if "mass" in m else SWING_ARM_DEFAULTS["armMass"]
            )
            cm_dx = _clean_float(m["armCmDx"]) if "armCmDx" in m else _clean_float(0.5 * arm_dx)
            cm_dz = _clean_float(m["armCmDz"]) if "armCmDz" in m else _clean_float(0.5 * arm_dz)
            kw_default = manifest_params.get(f"{mid}_kw", SWING_ARM_DEFAULTS["kw"])
            mechanisms.append(
                MechanismIR(
                    short_name=mshort,
                    id=mid,
                    zh_name=_strip_digits_for_doc(zh_raw, fallback="转动摆臂"),
                    kind="SwingArm",
                    mount=mount,
                    dx=_clean_float(m.get("dx", SWING_ARM_DEFAULTS["dx"])),
                    dz=_clean_float(m.get("dz", SWING_ARM_DEFAULTS["dz"])),
                    arm_dx=arm_dx,
                    arm_dz=arm_dz,
                    phi_min_deg=_clean_float(m["phiMinDeg"]),
                    phi_max_deg=_clean_float(m["phiMaxDeg"]),
                    phi_init_deg=_clean_float(m.get("phiInitDeg", SWING_ARM_DEFAULTS["phiInitDeg"])),
                    w_init=_clean_float(m.get("wInit", SWING_ARM_DEFAULTS["wInit"])),
                    arm_mass=arm_mass,
                    arm_inertia=_clean_float(m.get("armInertia", SWING_ARM_DEFAULTS["armInertia"])),
                    arm_cm_dx=cm_dx,
                    arm_cm_dz=cm_dz,
                    arm_cm_dx_overridden=not math.isclose(cm_dx, 0.5 * arm_dx, rel_tol=1e-12, abs_tol=1e-15),
                    arm_cm_dz_overridden=not math.isclose(cm_dz, 0.5 * arm_dz, rel_tol=1e-12, abs_tol=1e-15),
                    max_torque=_clean_float(m["maxTorque"]),
                    max_omega=_clean_float(m["maxOmega"]),
                    kp=_clean_float(m.get("kp", SWING_ARM_DEFAULTS["kp"])),
                    kw=_clean_float(m.get("kw", kw_default)),
                    joint_damping=_clean_float(m.get("jointDamping", SWING_ARM_DEFAULTS["jointDamping"])),
                    stop_stiffness=_clean_float(m.get("stopStiffness", SWING_ARM_DEFAULTS["stopStiffness"])),
                    stop_damping=_clean_float(m.get("stopDamping", SWING_ARM_DEFAULTS["stopDamping"])),
                )
            )
        else:
            # 直线伸缩 -> Slider
            s_mass = _clean_float(m["sliderMass"]) if "sliderMass" in m else (
                _clean_float(m["mass"]) if "mass" in m else SLIDER_DEFAULTS["sliderMass"]
            )
            kv_default = manifest_params.get(f"{mid}_kv", SLIDER_DEFAULTS["kv"])
            mechanisms.append(
                MechanismIR(
                    short_name=mshort,
                    id=mid,
                    zh_name=_strip_digits_for_doc(zh_raw, fallback="直线伸缩杆"),
                    kind="Slider",
                    mount=mount,
                    dx=_clean_float(m.get("dx", SLIDER_DEFAULTS["dx"])),
                    dz=_clean_float(m.get("dz", SLIDER_DEFAULTS["dz"])),
                    axis_x=_clean_float(m.get("axisX", SLIDER_DEFAULTS["axisX"])),
                    axis_z=_clean_float(m.get("axisZ", SLIDER_DEFAULTS["axisZ"])),
                    s_min=_clean_float(m["sMin"]),
                    s_max=_clean_float(m["sMax"]),
                    s_init=_clean_float(m.get("sInit", SLIDER_DEFAULTS["sInit"])),
                    v_init=_clean_float(m.get("vInit", SLIDER_DEFAULTS["vInit"])),
                    slider_mass=s_mass,
                    slider_inertia=_clean_float(m.get("sliderInertia", SLIDER_DEFAULTS["sliderInertia"])),
                    slider_cm_x=_clean_float(m.get("sliderCmX", SLIDER_DEFAULTS["sliderCmX"])),
                    slider_cm_z=_clean_float(m.get("sliderCmZ", SLIDER_DEFAULTS["sliderCmZ"])),
                    max_force=_clean_float(m["maxForce"]),
                    max_speed=_clean_float(m["maxSpeed"]),
                    kp=_clean_float(m.get("kp", SLIDER_DEFAULTS["kp"])),
                    kv=_clean_float(m.get("kv", kv_default)),
                    joint_damping=_clean_float(m.get("jointDamping", SLIDER_DEFAULTS["jointDamping"])),
                    stop_stiffness=_clean_float(m.get("stopStiffness", SLIDER_DEFAULTS["stopStiffness"])),
                    stop_damping=_clean_float(m.get("stopDamping", SLIDER_DEFAULTS["stopDamping"])),
                )
            )

    # Build Connections (merging equivalent wheel joints cleanly, e.g. J1+J2 -> J1)
    raw_conns = list(vd.get("连接", []))
    # Map every original part short name -> (ir_part_id, ir_part_type)
    orig_short_to_ir: dict[str, tuple[str, str]] = {mapping["chassis_short"]: (chassis.id, "Chassis")}
    if payload is not None:
        orig_short_to_ir[payload.short_name] = (payload.id, "Payload")
    for w in wheels:
        for mem in w.equivalent_members:
            orig_short_to_ir[mem] = (w.id, "Wheel")
    for m in mechanisms:
        orig_short_to_ir[m.short_name] = (m.id, m.kind)

    grouped_conns: dict[tuple[str, str], list[dict[str, Any]]] = {}
    conn_order: list[tuple[str, str]] = []
    for rc in raw_conns:
        ends = rc.get("端点")
        if not isinstance(ends, list) or len(ends) != 2:
            continue
        src_info = orig_short_to_ir.get(str(ends[0]))
        tgt_info = orig_short_to_ir.get(str(ends[1]))
        if not src_info or not tgt_info:
            continue
        pair = (src_info[0], tgt_info[0])
        if pair not in grouped_conns:
            grouped_conns[pair] = []
            conn_order.append(pair)
        grouped_conns[pair].append(rc)

    connections: list[ConnectionIR] = []
    chassis_ports: list[str] = []
    used_conn_ids: set[str] = set()
    used_chassis_ports: set[str] = set()

    def _pick_chassis_port(raw_ports: list[str], child_id: str, merged: bool) -> str:
        if not merged and raw_ports:
            cand_port = raw_ports[0]
            if is_valid_identifier(cand_port, check_modelica=False) and cand_port not in used_chassis_ports:
                used_chassis_ports.add(cand_port)
                chassis_ports.append(cand_port)
                return cand_port
        cand_port = f"{child_id}Mount"
        idx = 2
        while cand_port in used_chassis_ports or not is_valid_identifier(cand_port, check_modelica=False):
            cand_port = f"{child_id}Mount{idx}"
            idx += 1
        used_chassis_ports.add(cand_port)
        chassis_ports.append(cand_port)
        return cand_port

    part_kind_by_id: dict[str, str] = {chassis.id: "Chassis"}
    if payload is not None:
        part_kind_by_id[payload.id] = "Payload"
    for w in wheels:
        part_kind_by_id[w.id] = "Wheel"
    for m in mechanisms:
        part_kind_by_id[m.id] = m.kind

    for src_id, tgt_id in conn_order:
        rc_list = grouped_conns[(src_id, tgt_id)]
        merged_members = [str(rc["编号"]) for rc in rc_list]
        primary_short = merged_members[0]
        tgt_kind = part_kind_by_id[tgt_id]
        src_kind = part_kind_by_id[src_id]

        if tgt_kind == "Wheel":
            joint_type = "RevoluteJoint"
            tgt_port = "hub"
            base_cid = f"{tgt_id}Axle"
        elif tgt_kind == "SwingArm":
            joint_type = "RevoluteJoint"
            tgt_port = "base"
            base_cid = f"{tgt_id}Pivot"
        elif tgt_kind == "Slider":
            joint_type = "PrismaticJoint"
            tgt_port = "base"
            base_cid = f"{tgt_id}Slide"
        else:
            joint_type = "FixedJoint"
            tgt_port = "base"
            base_cid = f"{tgt_id}Fix"

        raw_src_ports = [
            str(rc["端点端口"][0])
            for rc in rc_list
            if isinstance(rc.get("端点端口"), list) and len(rc["端点端口"]) == 2
        ]
        if src_kind == "Chassis":
            src_port = _pick_chassis_port(raw_src_ports, tgt_id, merged=(len(merged_members) > 1))
        else:
            src_port = "tip"

        cid = base_cid
        suffix = 2
        while cid in used_conn_ids:
            cid = f"{base_cid}{suffix}"
            suffix += 1
        used_conn_ids.add(cid)

        connections.append(
            ConnectionIR(
                short_name=primary_short,
                id=cid,
                joint_type=joint_type,
                source_part=src_id,
                source_port=src_port,
                target_part=tgt_id,
                target_port=tgt_port,
                merged_members=merged_members,
                equivalent_note="合并等效关节" if len(merged_members) > 1 else None,
            )
        )

    chassis.ports = chassis_ports

    # Build Terrain & Solver (enrich V13Planar route/exit anchors from 字段清单 / 完成判据 when omitted in 入模数值参数)
    effective_params = (
        _extract_planar_route_anchors(cand, params, manifest)
        if backend_hint == "V13Planar"
        else params
    )
    terrain = _build_terrain(effective_params, backend_hint)
    solver = SolverIR(
        solver_name=str(params.get("求解器", "DASSL")),
        stop_time=_clean_float(params.get("stop_time_s", manifest.get("stop_time_s", 60.0) if isinstance(manifest, dict) else 60.0)),
        output_interval=_clean_float(params.get("output_interval_s", manifest.get("output_interval_s", 0.01) if isinstance(manifest, dict) else 0.01)),
        max_step=_clean_float(params.get("max_step_s", manifest.get("max_step_s", 0.001) if isinstance(manifest, dict) else 0.001)),
        tolerance=_clean_float(params.get("tolerance", manifest.get("tolerance", 1e-6) if isinstance(manifest, dict) else 1e-6)),
    )

    # Build Requirements & Verifications
    requirements, verifications = _build_requirements(
        cand=cand,
        params=effective_params,
        backend_hint=backend_hint,
        has_mechanisms=bool(mechanisms),
    )

    # Fuse locking states from 原字段口径 + 字段清单 + manifest.source
    locked_keys = _build_locked_maps(
        ver=ver,
        cand=cand,
        chassis=chassis,
        wheels=wheels,
        mechanisms=mechanisms,
        terrain=terrain,
        solver=solver,
        requirements=requirements,
        manifest=manifest,
    )

    proj_name = str(ver.get("项目", ""))
    pkg_name = package_name or _sanitize_package_name(proj_name)
    # Build clean number-free root doc
    is_flat = terrain.terrain_type == "平地" or (terrain.terrain_type == "自定义折线" and terrain.faces == [])
    doc_parts = ["平地巡航小车系统架构与验证模型" if is_flat else "爬楼小车系统架构与验证模型"]
    if backend_hint == "V13Planar":
        doc_parts.append("固定高置鼻轮平面构型")
    elif mechanisms:
        mech_labels = "与".join(dict.fromkeys("转动摆臂" if m.kind == "SwingArm" else "直线伸缩" for m in mechanisms))
        doc_parts.append(f"多体活动机构构型（{mech_labels}）")
    else:
        doc_parts.append("多体固定轮组构型")
    root_doc = "：".join(doc_parts)

    ir_draft = VehicleModelIR(
        package_name=pkg_name,
        doc=root_doc,
        mode="v14_subset",
        backend_hint=backend_hint,
        chassis=chassis,
        payload=payload,
        wheels=wheels,
        mechanisms=mechanisms,
        connections=connections,
        terrain=terrain,
        solver=solver,
        requirements=requirements,
        verifications=verifications,
    )

    audit = _build_spec_audit(
        design_doc=design_doc,
        ver=ver,
        cand=cand,
        ir=ir_draft,
        mapping=mapping,
        locked_keys=locked_keys,
        mech_specs=mech_specs,
        manifest=manifest,
    )

    # Mandatory verification gate: format_sysml -> parse_sysml -> extract_ir -> validate_ir
    sysml_text = format_sysml(ir_draft)
    parsed = parse_sysml(sysml_text)
    ir_roundtrip = extract_ir(parsed)
    validation = validate_ir(ir_roundtrip, audit=audit, strict_doc_no_numbers=True)

    return BuildResult(
        status="ok" if validation.ok else "validation_failed",
        ir=ir_roundtrip,
        audit=audit,
        sysml_text=sysml_text,
        parse_result=parsed,
        validation=validation,
        coverage_gaps=coverage_gaps,
    )


def ir_to_planar_flat_params(
    ir: VehicleModelIR,
    *,
    inertia_basis: str = "轮组锁定",
) -> dict[str, float | int]:
    """Reversibly convert a ``V13Planar`` ``VehicleModelIR`` back to V13Planar flat parameters (R2)."""
    if ir.backend_hint != "V13Planar":
        raise ValueError(f"ir_to_planar_flat_params 仅适用于 V13Planar（当前 backend_hint={ir.backend_hint!r}）。")
    wheels_by_id = {w.id: w for w in ir.wheels}
    nose = wheels_by_id.get("noseWheel") or next((w for w in ir.wheels if w.role == "auxiliary"), None)
    mains = [w for w in ir.wheels if w.role == "main"]
    if nose is None or len(mains) != 2:
        raise ValueError("V13Planar IR 须包含 1 组辅助鼻轮与 2 组主轮。")
    front, rear = sorted(mains, key=lambda w: w.dx, reverse=True)

    locked_iy = ir.chassis.pitch_inertia
    if inertia_basis == "不含轮组自转":
        locked_iy = ir.chassis.pitch_inertia + nose.wheel_inertia + front.wheel_inertia + rear.wheel_inertia

    t = ir.terrain
    out: dict[str, float | int] = {
        "bodyMass": _clean_float(ir.chassis.body_mass),
        "lockedPitchInertia": _clean_float(locked_iy),
        "radiusMain": _clean_float(front.radius),
        "radiusNose": _clean_float(nose.radius),
        "axleXNose": _clean_float(nose.dx),
        "axleZNose": _clean_float(nose.dz),
        "axleXFront": _clean_float(front.dx),
        "axleZFront": _clean_float(front.dz),
        "axleXRear": _clean_float(rear.dx),
        "axleZRear": _clean_float(rear.dz),
        "wheelInertiaNose": _clean_float(nose.wheel_inertia),
        "wheelInertiaMain": _clean_float(front.wheel_inertia),
        "wheelInertiaRear": _clean_float(rear.wheel_inertia),
        "torqueLimitMain": _clean_float(front.torque_limit),
        "torqueLimitNose": _clean_float(nose.torque_limit),
        "contactK": _clean_float(front.contact_k),
        "contactC": _clean_float(front.contact_c),
        "frictionMu": _clean_float(front.friction_mu),
        "slipScale": _clean_float(front.slip_scale),
        "initialBodyX": _clean_float(ir.chassis.initial_body_x),
        "initialBodyZ": _clean_float(ir.chassis.initial_body_z),
        "initialPitch": _clean_float(ir.chassis.initial_pitch),
        "gravity": _clean_float(t.gravity),
        "bodyDamping": _clean_float(ir.chassis.body_damping),
        "pitchDamping": _clean_float(ir.chassis.pitch_damping),
    }
    if ir.chassis.speed_target is not None:
        out["speedTarget"] = _clean_float(ir.chassis.speed_target)
    if ir.chassis.speed_scale is not None:
        out["speedScale"] = _clean_float(ir.chassis.speed_scale)
    if t.step_count is not None:
        out["stepCount"] = int(t.step_count)
    if t.step_rise is not None:
        out["stepRise"] = _clean_float(t.step_rise)
    if t.step_run is not None:
        out["stepRun"] = _clean_float(t.step_run)
    if t.last_rise_19 is not None:
        out["lastRise19"] = _clean_float(t.last_rise_19)
    if t.last_rise_20 is not None:
        out["lastRise20"] = _clean_float(t.last_rise_20)
    if t.gap_19 is not None:
        out["gap19"] = _clean_float(t.gap_19)
    if t.gap_20 is not None:
        out["gap20"] = _clean_float(t.gap_20)
    if t.first_riser_x is not None:
        out["firstRiserX"] = _clean_float(t.first_riser_x)
    if (
        t.first_riser_x is not None
        and t.step_count is not None
        and t.step_run is not None
        and t.gap_19 is not None
        and t.gap_20 is not None
    ):
        out["lastRiserX"] = _clean_float(
            t.first_riser_x + (t.step_count - 3) * t.step_run + t.gap_19 + t.gap_20
        )
    if t.landing_run is not None:
        out["topLanding"] = _clean_float(t.landing_run)
    if t.down_entry_x is not None:
        out["downEntryX"] = _clean_float(t.down_entry_x)

    # Pull mission exit lines from Requirements.R_MISSION
    mission_req = next((r for r in ir.requirements if r.short_name == "R_MISSION"), None)
    if mission_req is not None:
        for pk, pv in mission_req.extra_params.items():
            out[pk] = _clean_float(pv)

    return out


def ir_to_multibody_direct_params(ir: VehicleModelIR) -> dict[str, float | int]:
    """Export direct (non-derived) flat MultiBody parameters from ``VehicleModelIR`` for manifest verification.

    Explicitly EXCLUDES derived chassis net quantities (``chassisMass``, ``chassisPitchInertia``,
    ``chassisCmX``, ``chassisCmZ``) which are computed dynamically in M2.
    """
    ch = ir.chassis
    out: dict[str, float | int] = {
        "chassisBodyDamping": _clean_float(ch.body_damping),
        "chassisPitchDamping": _clean_float(ch.pitch_damping),
        "initialBodyX": _clean_float(ch.initial_body_x),
        "initialBodyZ": _clean_float(ch.initial_body_z),
        "initialPitch": _clean_float(ch.initial_pitch),
        "initialVx": _clean_float(ch.initial_vx),
        "initialVz": _clean_float(ch.initial_vz),
        "initialPitchRate": _clean_float(ch.initial_pitch_rate),
        "gravity": _clean_float(ir.terrain.gravity),
    }
    if ch.speed_target is not None:
        out["speedTarget"] = _clean_float(ch.speed_target)
    if ch.speed_scale is not None:
        out["speedScale"] = _clean_float(ch.speed_scale)

    for w in ir.wheels:
        out[f"{w.id}_dx"] = _clean_float(w.dx)
        out[f"{w.id}_dz"] = _clean_float(w.dz)
        out[f"{w.id}_radius"] = _clean_float(w.radius)
        out[f"{w.id}_wheelMass"] = _clean_float(w.wheel_mass)
        out[f"{w.id}_wheelInertia"] = _clean_float(w.wheel_inertia)
        out[f"{w.id}_contactK"] = _clean_float(w.contact_k)
        out[f"{w.id}_contactC"] = _clean_float(w.contact_c)
        out[f"{w.id}_frictionMu"] = _clean_float(w.friction_mu)
        out[f"{w.id}_slipScale"] = _clean_float(w.slip_scale)
        out[f"{w.id}_bearingDamping"] = _clean_float(w.bearing_damping)
        out[f"{w.id}_initialRelOmega"] = _clean_float(w.initial_rel_omega)
        if w.driven:
            out[f"{w.id}_torqueLimit"] = _clean_float(w.torque_limit)

    for m in ir.mechanisms:
        out[f"{m.id}_dx"] = _clean_float(m.dx)
        out[f"{m.id}_dz"] = _clean_float(m.dz)
        if m.kind == "SwingArm":
            for k, val in (
                ("armDx", m.arm_dx),
                ("armDz", m.arm_dz),
                ("phiMinDeg", m.phi_min_deg),
                ("phiMaxDeg", m.phi_max_deg),
                ("phiInitDeg", m.phi_init_deg),
                ("wInit", m.w_init),
                ("armMass", m.arm_mass),
                ("armInertia", m.arm_inertia),
                ("armCmDx", m.arm_cm_dx),
                ("armCmDz", m.arm_cm_dz),
                ("maxTorque", m.max_torque),
                ("maxOmega", m.max_omega),
                ("kp", m.kp),
                ("kw", m.kw),
                ("jointDamping", m.joint_damping),
                ("stopStiffness", m.stop_stiffness),
                ("stopDamping", m.stop_damping),
            ):
                if val is not None:
                    out[f"{m.id}_{k}"] = _clean_float(val)
        else:
            for k, val in (
                ("axisX", m.axis_x),
                ("axisZ", m.axis_z),
                ("sMin", m.s_min),
                ("sMax", m.s_max),
                ("sInit", m.s_init),
                ("vInit", m.v_init),
                ("sliderMass", m.slider_mass),
                ("sliderInertia", m.slider_inertia),
                ("sliderCmX", m.slider_cm_x),
                ("sliderCmZ", m.slider_cm_z),
                ("maxForce", m.max_force),
                ("maxSpeed", m.max_speed),
                ("kp", m.kp),
                ("kv", m.kv),
                ("jointDamping", m.joint_damping),
                ("stopStiffness", m.stop_stiffness),
                ("stopDamping", m.stop_damping),
            ):
                if val is not None:
                    out[f"{m.id}_{k}"] = _clean_float(val)

    t = ir.terrain
    if t.step_count is not None:
        out["stepCount"] = int(t.step_count)
    if t.first_riser_x is not None:
        out["firstRiserX"] = _clean_float(t.first_riser_x)
    if t.first_drop_x is not None:
        out["firstDropX"] = _clean_float(t.first_drop_x)
    if t.landing_run is not None:
        out["landingRun"] = _clean_float(t.landing_run)
    if t.step_rise is not None:
        out["stepRise"] = _clean_float(t.step_rise)
    if t.step_run is not None:
        out["stepRun"] = _clean_float(t.step_run)
    if t.step_drop is not None:
        out["stepDrop"] = _clean_float(t.step_drop)

    return out


__all__ = [
    "BuildResult",
    "build_from_design",
    "ir_to_multibody_direct_params",
    "ir_to_planar_flat_params",
]
