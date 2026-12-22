"""Complete field disposition table for V13 confirmed design JSON -> V14 SysML / spec_audit.json.

Every top-level key of ``整车候选`` (all 10), every sub-array of ``整车设计`` (all 6),
every version-level key of ``设计版本``, and every parameter key in ``入模数值参数``
has a unique, explicit disposition target so zero fields are silently dropped and zero
physical numbers are duplicated into ``spec_audit.json``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class FieldRule:
    key: str
    target: str  # "model.sysml" | "spec_audit.json" | "model.sysml+spec_audit.json" | "superseded_in_multibody" | "derived_excluded"
    section: str
    note: str


# 1. Top-level keys of `整车候选` (all 10 keys).
CANDIDATE_TOP_DISPOSITION: dict[str, FieldRule] = {
    "任务摘要": FieldRule(
        "任务摘要", "spec_audit.json", "narrative.task_summary",
        "任务自然语言摘要归档至审计伴随记录",
    ),
    "业务时限": FieldRule(
        "业务时限", "spec_audit.json", "narrative.business_time_limit",
        "业务时限说明归档至审计伴随记录",
    ),
    "最低速度": FieldRule(
        "最低速度", "spec_audit.json", "narrative.min_speed",
        "最低速度要求归档至审计伴随记录",
    ),
    "需澄清事项": FieldRule(
        "需澄清事项", "spec_audit.json", "narrative.clarifications",
        "待澄清与风险条目归档至审计伴随记录",
    ),
    "适用条件与未知": FieldRule(
        "适用条件与未知", "spec_audit.json", "narrative.applicability_and_unknowns",
        "适用条件与未知风险归档至审计伴随记录",
    ),
    "整车设计": FieldRule(
        "整车设计", "model.sysml+spec_audit.json", "vehicle_design",
        "按 6 个子数组分流：部件/连接进入 model.sysml，其余工程叙述归档至 spec_audit.json",
    ),
    "完成判据": FieldRule(
        "完成判据", "model.sysml+spec_audit.json", "requirements.R_MISSION+mission_criteria",
        "无数值过程说明进入 model.sysml R_MISSION，原始中文判据归档至 spec_audit.json",
    ),
    "所需观测": FieldRule(
        "所需观测", "spec_audit.json", "engineering_notes.required_observations",
        "观测清单归档至审计伴随记录",
    ),
    "入模数值参数": FieldRule(
        "入模数值参数", "model.sysml+spec_audit.json", "numeric_params+modeling_basis",
        "物理/轮组/机构/地形/求解数值唯一落入 model.sysml；俯仰惯量口径与机构控制模式/动作策略落入 spec_audit.json",
    ),
    "字段清单": FieldRule(
        "字段清单", "spec_audit.json", "field_sources",
        "提取来源类别、依据与待核影响至 spec_audit.json（剔除候选值/用户原值，零数值重复）",
    ),
}

# 2. Sub-arrays of `整车设计` (all 6 keys).
VEHICLE_DESIGN_DISPOSITION: dict[str, FieldRule] = {
    "部件": FieldRule(
        "部件", "model.sysml+spec_audit.json", "Vehicle.ClimbingVehicle.parts+part_audit",
        "等效轮组/车架/载荷/机构拓扑与短名落入 model.sysml，非数值依据归档至 spec_audit.json",
    ),
    "连接": FieldRule(
        "连接", "model.sysml+spec_audit.json", "Vehicle.ClimbingVehicle.connections+connection_audit",
        "带类型关节与端口连接落入 model.sysml，非数值关节说明归档至 spec_audit.json",
    ),
    "空间布置": FieldRule(
        "空间布置", "spec_audit.json", "engineering_notes.spatial_layout",
        "工程空间布置叙述归档至 spec_audit.json",
    ),
    "质量与惯量": FieldRule(
        "质量与惯量", "spec_audit.json", "engineering_notes.mass_and_inertia",
        "质量与惯量分配叙述归档至 spec_audit.json（不含派生净量双存）",
    ),
    "驱动与工作方式": FieldRule(
        "驱动与工作方式", "spec_audit.json", "engineering_notes.drive_and_operation",
        "驱动与动作叙述归档至 spec_audit.json",
    ),
    "仿真表达": FieldRule(
        "仿真表达", "spec_audit.json", "engineering_notes.simulation_expression",
        "用于 R1 等效归并双信号交叉核对，并作为工程叙述归档至 spec_audit.json",
    ),
}

# 3. Version-level keys of `设计版本` and root keys of `确认设计.json`.
DESIGN_ROOT_DISPOSITION: dict[str, FieldRule] = {
    "确认回执": FieldRule("确认回执", "spec_audit.json", "provenance.confirmation_receipt", "确认回执追溯元数据"),
    "设计版本": FieldRule("设计版本", "model.sysml+spec_audit.json", "version_wrapper", "设计版本外层容器"),
}

VERSION_TOP_DISPOSITION: dict[str, FieldRule] = {
    "项目": FieldRule("项目", "spec_audit.json", "provenance.project", "项目名称"),
    "输入记录": FieldRule("输入记录", "spec_audit.json", "provenance.input_record", "输入记录元数据"),
    "请求SHA256": FieldRule("请求SHA256", "spec_audit.json", "provenance.request_sha256", "请求哈希"),
    "读回结果SHA256": FieldRule("读回结果SHA256", "spec_audit.json", "provenance.readback_sha256", "读回哈希"),
    "原始回复SHA256": FieldRule("原始回复SHA256", "spec_audit.json", "provenance.raw_reply_sha256", "回复哈希"),
    "来源": FieldRule("来源", "spec_audit.json", "provenance.source", "设计来源标签"),
    "原填写快照": FieldRule("原填写快照", "spec_audit.json", "provenance.snapshot_ref", "仅记录元数据摘要，不重复存数值"),
    "原字段口径": FieldRule("原字段口径", "model.sysml+spec_audit.json", "locked_keys+@Locked", "G 列用户锁定状态融合入 @Locked 与 locked_keys"),
    "上一版": FieldRule("上一版", "spec_audit.json", "provenance.previous_version", "版本链引用"),
    "修改": FieldRule("修改", "spec_audit.json", "provenance.modification", "修订说明"),
    "整车候选": FieldRule("整车候选", "model.sysml+spec_audit.json", "candidate", "整车候选主体"),
    "回复登记": FieldRule("回复登记", "spec_audit.json", "provenance.reply_registry", "回复登记元数据"),
    "实际回复请求SHA256": FieldRule("实际回复请求SHA256", "spec_audit.json", "provenance.actual_reply_request_sha256", "实际请求哈希"),
}

# 4. Keys inside `入模数值参数`.
MODEL_PARAM_DISPOSITION: dict[str, FieldRule] = {
    # Modeling basis -> spec_audit.json
    "俯仰惯量口径": FieldRule("俯仰惯量口径", "spec_audit.json", "modeling_basis.inertia_basis", "轮组锁定 / 不含轮组自转口径"),
    # Direct chassis inputs -> model.sysml (Vehicle.ClimbingVehicle.chassis)
    "bodyMass": FieldRule("bodyMass", "model.sysml", "Vehicle.chassis.bodyMass", "整车含载总质量"),
    "pitchInertia": FieldRule("pitchInertia", "model.sysml", "Vehicle.chassis.pitchInertia", "整车俯仰惯量输入值"),
    "lockedPitchInertia": FieldRule("lockedPitchInertia", "model.sysml", "Vehicle.chassis.pitchInertia", "轮组锁定俯仰惯量输入值"),
    "initialBodyX": FieldRule("initialBodyX", "model.sysml", "Vehicle.chassis.initialBodyX", "初始质心 x"),
    "initialBodyZ": FieldRule("initialBodyZ", "model.sysml", "Vehicle.chassis.initialBodyZ", "初始质心 z"),
    "initialPitch": FieldRule("initialPitch", "model.sysml", "Vehicle.chassis.initialPitch", "初始俯仰角 (rad)"),
    "initialPitchDeg": FieldRule("initialPitchDeg", "model.sysml", "Vehicle.chassis.initialPitch", "初始俯仰角 (deg -> rad)"),
    "initialVx": FieldRule("initialVx", "model.sysml", "Vehicle.chassis.initialVx", "初始水平速度"),
    "initialVz": FieldRule("initialVz", "model.sysml", "Vehicle.chassis.initialVz", "初始竖直速度"),
    "initialPitchRate": FieldRule("initialPitchRate", "model.sysml", "Vehicle.chassis.initialPitchRate", "初始俯仰角速度"),
    "bodyDamping": FieldRule("bodyDamping", "model.sysml", "Vehicle.chassis.bodyDamping", "水平阻尼"),
    "pitchDamping": FieldRule("pitchDamping", "model.sysml", "Vehicle.chassis.pitchDamping", "俯仰阻尼"),
    "speedTarget": FieldRule("speedTarget", "model.sysml", "Vehicle.chassis.speedTarget", "目标速度"),
    "speedScale": FieldRule("speedScale", "model.sysml", "Vehicle.chassis.speedScale", "速度误差尺度"),
    # Flat wheel/contact params -> model.sysml (V13Planar wheel groups; global contact fallback in MultiBody)
    "radiusMain": FieldRule("radiusMain", "model.sysml", "Vehicle.wheels.*.radius", "主轮半径（MultiBody 由轮组[]优先）"),
    "radiusNose": FieldRule("radiusNose", "model.sysml", "Vehicle.wheels.*.radius", "鼻轮半径（MultiBody 由轮组[]优先）"),
    "axleXNose": FieldRule("axleXNose", "model.sysml", "Vehicle.wheels.noseWheel.dx", "鼻轮轴 x（MultiBody 由轮组[]优先）"),
    "axleZNose": FieldRule("axleZNose", "model.sysml", "Vehicle.wheels.noseWheel.dz", "鼻轮轴 z（MultiBody 由轮组[]优先）"),
    "axleXFront": FieldRule("axleXFront", "model.sysml", "Vehicle.wheels.frontMain.dx", "前主轮轴 x（MultiBody 由轮组[]优先）"),
    "axleZFront": FieldRule("axleZFront", "model.sysml", "Vehicle.wheels.frontMain.dz", "前主轮轴 z（MultiBody 由轮组[]优先）"),
    "axleXRear": FieldRule("axleXRear", "model.sysml", "Vehicle.wheels.rearMain.dx", "后主轮轴 x（MultiBody 由轮组[]优先）"),
    "axleZRear": FieldRule("axleZRear", "model.sysml", "Vehicle.wheels.rearMain.dz", "后主轮轴 z（MultiBody 由轮组[]优先）"),
    "wheelInertiaNose": FieldRule("wheelInertiaNose", "model.sysml", "Vehicle.wheels.noseWheel.wheelInertia", "鼻轮组惯量（MultiBody 由轮组[]优先）"),
    "wheelInertiaMain": FieldRule("wheelInertiaMain", "model.sysml", "Vehicle.wheels.frontMain.wheelInertia", "主轮组惯量（MultiBody 由轮组[]优先）"),
    "wheelInertiaRear": FieldRule("wheelInertiaRear", "model.sysml", "Vehicle.wheels.rearMain.wheelInertia", "后主轮组惯量（MultiBody 由轮组[]优先）"),
    "torqueLimitMain": FieldRule("torqueLimitMain", "model.sysml", "Vehicle.wheels.*.torqueLimit", "主轮组扭矩上限（MultiBody 兜底）"),
    "torqueLimitNose": FieldRule("torqueLimitNose", "model.sysml", "Vehicle.wheels.*.torqueLimit", "鼻轮组扭矩上限（MultiBody 兜底）"),
    "torqueLimitAux": FieldRule("torqueLimitAux", "model.sysml", "Vehicle.wheels.*.torqueLimit", "辅助轮扭矩上限（MultiBody 兜底）"),
    "contactK": FieldRule("contactK", "model.sysml", "Vehicle.wheels.*.contactK", "轮地法向接触刚度"),
    "contactC": FieldRule("contactC", "model.sysml", "Vehicle.wheels.*.contactC", "轮地法向接触阻尼"),
    "frictionMu": FieldRule("frictionMu", "model.sysml", "Vehicle.wheels.*.frictionMu", "轮地摩擦系数"),
    "slipScale": FieldRule("slipScale", "model.sysml", "Vehicle.wheels.*.slipScale", "滑移过渡尺度"),
    # Environment / terrain -> model.sysml (Environment)
    "gravity": FieldRule("gravity", "model.sysml", "Environment.gravity", "重力加速度"),
    "stepCount": FieldRule("stepCount", "model.sysml", "Environment.stepCount", "台阶数（MultiBody 由地形优先）"),
    "stepRise": FieldRule("stepRise", "model.sysml", "Environment.stepRise", "阶高（MultiBody 由地形优先）"),
    "stepRun": FieldRule("stepRun", "model.sysml", "Environment.stepRun", "踏深（MultiBody 由地形优先）"),
    "stepDrop": FieldRule("stepDrop", "model.sysml", "Environment.stepDrop", "纯下阶落差"),
    "lastRise19": FieldRule("lastRise19", "model.sysml", "Environment.lastRise19", "V13Planar 倒数第 2 级阶高"),
    "lastRise20": FieldRule("lastRise20", "model.sysml", "Environment.lastRise20", "V13Planar 末级阶高"),
    "gap19": FieldRule("gap19", "model.sysml", "Environment.gap19", "V13Planar 倒数第 2 级入级间距"),
    "gap20": FieldRule("gap20", "model.sysml", "Environment.gap20", "V13Planar 末级入级间距"),
    "firstRiserX": FieldRule("firstRiserX", "model.sysml", "Environment.firstRiserX", "首级竖面 x"),
    "firstDropX": FieldRule("firstDropX", "model.sysml", "Environment.firstDropX", "纯下首级 x"),
    "lastRiserX": FieldRule("lastRiserX", "model.sysml", "Environment.lastRiserX", "上行末级竖面 x"),
    "topPlatformLength": FieldRule("topPlatformLength", "model.sysml", "Environment.landingRun", "顶部平台长度"),
    "topLanding": FieldRule("topLanding", "model.sysml", "Environment.landingRun", "顶部平台长度"),
    "landingRun": FieldRule("landingRun", "model.sysml", "Environment.landingRun", "顶部平台长度"),
    "downEntryX": FieldRule("downEntryX", "model.sysml", "Environment.downEntryX", "下行入口 x"),
    "downLastRiserX": FieldRule("downLastRiserX", "derived_excluded", "derived.terrain", "由下行镜像几何派生，不双存于 model.sysml 以防 M2 漂移"),
    "totalRise": FieldRule("totalRise", "derived_excluded", "derived.terrain", "由台阶阶高累加派生，不双存于 model.sysml 以防 M2 漂移"),
    # Mission criteria lines -> model.sysml (Requirements.R_MISSION, NOT Environment!)
    "upExitX": FieldRule("upExitX", "model.sysml", "Requirements.R_MISSION.upExitX", "上行退出判据线"),
    "downExitX": FieldRule("downExitX", "model.sysml", "Requirements.R_MISSION.downExitX", "整路退出判据线"),
    "upCompleteX": FieldRule("upCompleteX", "model.sysml", "Requirements.R_MISSION.upExitX", "上行完成判据线（映射至 upExitX）"),
    "exitCompleteX": FieldRule("exitCompleteX", "model.sysml", "Requirements.R_MISSION.downExitX", "整路完成判据线（映射至 downExitX）"),
    "exitBaselineX": FieldRule("exitBaselineX", "model.sysml", "Requirements.R_MISSION.exitBaselineX", "出口基准线"),
    # Solver -> model.sysml (Solver)
    "求解器": FieldRule("求解器", "model.sysml", "Solver.solverName", "积分求解器名称"),
    "stop_time_s": FieldRule("stop_time_s", "model.sysml", "Solver.stopTime", "仿真终止时间"),
    "output_interval_s": FieldRule("output_interval_s", "model.sysml", "Solver.outputInterval", "输出采样间隔"),
    "max_step_s": FieldRule("max_step_s", "model.sysml", "Solver.maxStep", "最大积分步长"),
    "tolerance": FieldRule("tolerance", "model.sysml", "Solver.tolerance", "相对容差"),
    # Structured MultiBody arrays
    "轮组": FieldRule("轮组", "model.sysml", "Vehicle.ClimbingVehicle.wheels", "仿真等效轮组参数落入 model.sysml"),
    "机构": FieldRule("机构", "model.sysml+spec_audit.json", "Vehicle.ClimbingVehicle.mechanisms+mechanism_audit", "几何/力限参数落入 model.sysml；控制模式与动作策略落入 spec_audit.json"),
    "地形": FieldRule("地形", "model.sysml", "Environment", "结构化地形参数落入 model.sysml Environment"),
}

# Derived fields strictly forbidden in IR / model.sysml (recomputed by M2 physics validator)
DERIVED_EXCLUDED_KEYS: frozenset[str] = frozenset({
    "chassisMass", "chassisNetMass", "chassisCmX", "chassisCmZ",
    "chassisPitchInertia", "chassisNetPitchInertia",
    "wheelsMass", "mechanismsMass", "wheelSpinInertia",
    "subbodySteinerInertia", "mechanismSelfInertia", "chassisCmSteinerInertia",
})

# Keys that MUST NEVER appear as structured fields in spec_audit.json (zero numeric duplication).
AUDIT_FORBIDDEN_KEYS: frozenset[str] = frozenset({
    "候选值", "用户原值", "literal", "parameters", "audit_totals",
    "bodyMass", "pitchInertia", "lockedPitchInertia",
    "chassisMass", "chassisPitchInertia", "chassisCmX", "chassisCmZ",
    "radius", "radiusMain", "radiusNose",
    "dx", "dz", "axleXNose", "axleZNose", "axleXFront", "axleZFront", "axleXRear", "axleZRear",
    "wheelMass", "wheelInertia", "wheelInertiaNose", "wheelInertiaMain", "wheelInertiaRear",
    "torqueLimit", "torqueLimitMain", "torqueLimitNose", "torqueLimitAux",
    "contactK", "contactC", "frictionMu", "slipScale",
    "speedTarget", "speedScale", "bodyDamping", "pitchDamping",
    "initialBodyX", "initialBodyZ", "initialPitch", "initialVx", "initialVz", "initialPitchRate",
    "armDx", "armDz", "phiMinDeg", "phiMaxDeg", "phiInitDeg", "maxTorque", "maxOmega",
    "armMass", "armInertia", "armCmDx", "armCmDz",
    "axisX", "axisZ", "sMin", "sMax", "sInit", "maxForce", "maxSpeed",
    "sliderMass", "sliderInertia", "sliderCmX", "sliderCmZ",
    "stepCount", "stepRise", "stepRun", "stepDrop", "firstRiserX", "firstDropX", "landingRun",
    "lastRise19", "lastRise20", "gap19", "gap20", "downEntryX", "upExitX", "downExitX",
    "stop_time_s", "output_interval_s", "max_step_s", "tolerance", "stopTime", "outputInterval", "maxStep",
})


def check_design_coverage(design_doc: dict[str, Any]) -> dict[str, list[str]]:
    """Verify 100% disposition coverage of a V13 confirmed design JSON.

    Returns a dict mapping section -> list of uncovered keys. Empty lists mean 100% coverage.
    """
    uncovered: dict[str, list[str]] = {
        "root": [],
        "version": [],
        "candidate": [],
        "vehicle_design": [],
        "model_params": [],
    }
    if "设计版本" in design_doc:
        for k in design_doc:
            if k not in DESIGN_ROOT_DISPOSITION:
                uncovered["root"].append(k)
        ver = design_doc["设计版本"]
    else:
        ver = design_doc

    if isinstance(ver, dict):
        if "整车候选" in ver:
            for k in ver:
                if k not in VERSION_TOP_DISPOSITION:
                    uncovered["version"].append(k)
            cand = ver["整车候选"]
        else:
            cand = ver
    else:
        return uncovered

    if isinstance(cand, dict):
        for k in cand:
            if k not in CANDIDATE_TOP_DISPOSITION:
                uncovered["candidate"].append(k)
        vd = cand.get("整车设计")
        if isinstance(vd, dict):
            for k in vd:
                if k not in VEHICLE_DESIGN_DISPOSITION:
                    uncovered["vehicle_design"].append(k)
        params = cand.get("入模数值参数")
        if isinstance(params, dict):
            for k in params:
                if k not in MODEL_PARAM_DISPOSITION:
                    uncovered["model_params"].append(k)
    return uncovered


def has_full_coverage(design_doc: dict[str, Any]) -> bool:
    """Return True iff every key in *design_doc* is accounted for in the disposition tables."""
    cov = check_design_coverage(design_doc)
    return all(len(v) == 0 for v in cov.values())
