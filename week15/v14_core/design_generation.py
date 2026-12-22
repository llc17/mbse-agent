"""从已确认的整车方案请求产品模型生成一对源码：支持构型默认走预验证组件装配，其余走通用生成，均配 SysML 骨架与自动打回。"""
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import math
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from .design_contract import STEP_COUNT_UNITS, parse_unit_base_and_note
from .design_followup import object_at, read_response, request, usage
from .design_request import effective_max_output, estimate_prompt_tokens, json_bytes, project_model, save_files
from .design_review import load_confirmed_design
from .design_runtime import strict_json
from .design_tools import IDENTIFIER, NUMBER, finite, inside
from .model_settings import model_settings, streaming_settings
from .sysml_connections import build_sysml_skeleton


GENERIC_CORE_OUTPUTS = [
    "xBody", "zBody", "pitch",
    "mechanicalEnergy", "driveWork", "dissipatedEnergy", "energyResidualRatio",
]
_DOC_OBS_ID = re.compile(r"^O\d+$", re.IGNORECASE)

SOURCE_FORMAT = """你根据本项目已确认的本次车辆设计和任务编写实际可解析的 SysML v2 及可在
OpenModelica 1.25 系列编译运行的独立 Modelica 文件。只返回 JSON 对象，以 model_name、sysml、
modelica 三个字符串给出顶层类名和两个完整源码，不用代码围栏。映射中的数值均使用 SI；
若用户消息中提供了「SysML结构骨架」，必须原样保留骨架中的 package、private import ScalarValues::*;、
所有 part def、port、映射 attribute（原名与十进制字面量）、所有 part 用法以及所有
connection <编号> connect <端点A.端口A> to <端点B.端口B> 声明，禁止删改连接或将连接写成布尔属性；
仅可在骨架内补充有依据的注释、需求或非冲突属性。
Modelica 只使用一个独立顶层 model，辅助纯数值 function 放在 model 内。
每个映射量用单独的 parameter Real 或 Integer 原名 = 数字;
声明，其余量由这些参数计算。严格遵守 Modelica 语法，区分 equation 的 = 和 algorithm 的 :=，
每个变量只被独立赋值一次，闭合状态、方程和初始条件。使用输出清单提供普通顶层标量别名。
独立生成 Modelica 须在顶层声明标准核心物理标量契约（xBody、zBody、pitch、mechanicalEnergy、
driveWork、dissipatedEnergy、energyResidualRatio）以及输出清单中要求的其余顶层标量别名。
若输出清单包含 noseFrontHeight，其定义为鼻轮心与前主轮心的高度差（noseFrontHeight = zNose - zFront），不是鼻轮离地间隙。
对数组组件设置标量属性修饰时，必须使用 each 修饰符（如 Real q[3](each start=0.0, each fixed=true)）
或等长数组字面量（如 start={0.0,0.0,0.0}, fixed={true,true,true}），严禁对数组直接写标量 fixed=true。
保留确认所需的全部观测。不要使用外部代码、外部文件或外部系统命令。
Modelica 函数需要用到的参数从 input 显式传入。辅助数组与临时量在 model 或 function 的声明区预先
定义。选用可确定的数组维数，为函数输出与分支赋全值，防止空区间越界，避免把同一未知量同时当
状态和代数输入。保证每一项诊断从实际接触及实际功率导出。将几何与接触重复逻辑收进短小的纯函数。
所有分段接触判断、阶梯遍历与诊断状态判断（如 if ... then ... else ... 与关系比较）须使用 noEvent(...) 包裹，避免 DASSL 求解器事件抖振。
独立 Modelica 地形的出口平地段须在出口基准之后沿 +x 无限延续（严禁在如 x=20 m 处截断地形导致车辆驶离后失控坠落）；
允许在明显数值发散或极端下落（如 zBody < -5、abs(pitch) > 6 或穿透比 > 5）时使用 when ... then terminate(...); end when; 等合适保护提前终止，避免无意义空跑至超时；同时严禁掩盖发散，须照常输出真实状态与诊断量供独立 readback 核查。
提交前逐一核对映射名、闭合的 if/for、数组下标、each 属性修饰、声明与赋值数量、正负号和零速起步初值。

以确认方案为准建立车辆运动方程。只输出模型实际计算的状态、作用量及其观测。不得预先指定车体轨迹、
写死通过时刻或用常数替代可信度计算。按本次任务保存规定的运动方向、工况、积分设置和采样条件。
两个相邻地形面共享的凸角只代表一个物理接触点。按实际接触点标识合并重复候选后再累计力、功与弹性能；
保留不同实际接触点的贡献。轮心侵入量按实体边界定义，逐级支撑与有向过线事件须能从轨迹复算。
"""

_GENERIC_SCALES = {
    "mm": ("0.001", "m"), "cm": ("0.01", "m"), "m": ("1", "m"),
    "g": ("0.001", "kg"), "kg": ("1", "kg"),
    "kg·m²": ("1", "kg·m²"), "N·m": ("1", "N·m"), "N·m/轮": ("1", "N·m"), "N·m/组": ("1", "N·m"),
    **{unit: ("1", "1") for unit in STEP_COUNT_UNITS},
    "s": ("1", "s"), "m/s": ("1", "m/s"),
    "无量纲": ("1", "1"), "1": ("1", "1"),
}

_GENERIC_FIELD_NAMES = {
    "已知车辆质量": "vehicleMass",
    "整车俯仰转动惯量": "pitchInertia",
    "主轮外径": "mainWheelDiameter",
    "辅助轮外径": "auxWheelDiameter",
    "连续台阶数": "stepCount",
    "台阶高度": "stepRise",
    "踏步深度": "stepRun",
    "主驱动额定扭矩": "mainTorqueRated",
    "轮地摩擦系数": "frictionMu",
    "整车总长": "vehicleLength",
    "整车总宽": "vehicleWidth",
}

_ENVELOPE_FIELD_V2 = "车身包络、轮距与空间限制"
_ENVELOPE_LEN_SCALES = {"mm": "0.001", "cm": "0.01", "m": "1"}
_ENVELOPE_PUNCT = str.maketrans("−–—＝（），：；", "---=(),:;")
_ENVELOPE_INEQUALITY_GUARD = (
    r"(?!\s*(?:不超过|不大于|不小于|不低于|不高于|大于|小于|低于|高于|"
    r"上限|下限|至多|至少|最多|最少|<=|>=|≤|≥|<|>))"
)
_ENVELOPE_TRAILING_RANGE_RE = re.compile(
    r"^\s*(?:[~～±]|至|到(?!达)|以上|以下|以内|以外|上限|下限|[-–—−－]\s*(?:\d|\.\d))"
)
_ENVELOPE_PATTERNS = (
    (
        "vehicleLength",
        re.compile(
            rf"(?:整车总长|机身总长|车长)\s*(?:[=:为约]\s*)?{_ENVELOPE_INEQUALITY_GUARD}"
            rf"({NUMBER})\s*(mm|cm|m)(?![A-Za-z²·/])"
        ),
    ),
    (
        "vehicleWidth",
        re.compile(
            rf"(?:整车总宽|机身总宽|车宽)\s*(?:[=:为约]\s*)?{_ENVELOPE_INEQUALITY_GUARD}"
            rf"({NUMBER})\s*(mm|cm|m)(?![A-Za-z²·/])"
        ),
    ),
)


def _extract_generic_settings(candidate: dict) -> dict:
    """从入模数值参数优先读取求解器设置，缺失时从字段清单增强解析，仍缺则安全回退默认值。"""
    defaults = {
        "stop_time_s": 300.0,
        "output_interval_s": 0.01,
        "max_step_s": 0.002,
        "tolerance": 1e-5,
    }
    parsed: dict[str, float] = {}
    structured = candidate.get("入模数值参数")
    if isinstance(structured, dict):
        for key in defaults:
            raw_val = structured.get(key)
            if finite(raw_val) and raw_val > 0:
                parsed[key] = float(raw_val)

    if len(parsed) < len(defaults):
        from .planar_mapping import PUNCTUATION, SOLVER, _normalize_sci_text, quantity

        solver_text = None
        for row in candidate.get("字段清单", []):
            if isinstance(row, dict) and row.get("字段名") == SOLVER and isinstance(row.get("候选值"), str):
                solver_text = row["候选值"]
                break
        if solver_text:
            prepped = _normalize_sci_text(solver_text).translate(PUNCTUATION)

            def _parse_measured(prefix: str, scales: dict[str, str]) -> float | None:
                hits = tuple(re.finditer(prefix + quantity(scales), prepped))
                if len(hits) != 1:
                    return None
                literal, unit = hits[0].groups()
                try:
                    val = float(Decimal(literal) * Decimal(scales[unit]))
                except (InvalidOperation, ValueError):
                    return None
                return val if math.isfinite(val) and val > 0 else None

            if "stop_time_s" not in parsed:
                val = _parse_measured(r"观察窗\s*(?:[=:为约]\s*)?0\s*-\s*", {"s": "1"})
                if val is not None:
                    parsed["stop_time_s"] = val
            if "output_interval_s" not in parsed:
                val = _parse_measured(r"(?:输出|采样)间隔\s*(?:[=:为约]\s*)?", {"s": "1", "ms": ".001"})
                if val is not None:
                    parsed["output_interval_s"] = val
            if "max_step_s" not in parsed:
                val = _parse_measured(r"最大(?:内部|积分)?步长\s*(?:[=:为约]\s*)?", {"s": "1", "ms": ".001"})
                if val is not None:
                    parsed["max_step_s"] = val
            if "tolerance" not in parsed:
                rel_hits = tuple(re.finditer(rf"相对容差\s*(?:[=:为约]\s*)?({NUMBER})(?![.\d])", prepped))
                hits = rel_hits if len(rel_hits) == 1 else tuple(
                    re.finditer(rf"(?<!绝对)容差\s*(?:[=:为约]\s*)?({NUMBER})(?![.\d])", prepped)
                )
                if len(hits) == 1:
                    try:
                        val = float(Decimal(hits[0].group(1)))
                    except (InvalidOperation, ValueError):
                        val = None
                    if val is not None and math.isfinite(val) and val > 0:
                        parsed["tolerance"] = val

    stop_time_s = parsed.get("stop_time_s", defaults["stop_time_s"])
    output_interval_s = parsed.get("output_interval_s", defaults["output_interval_s"])
    max_step_s = parsed.get("max_step_s", defaults["max_step_s"])
    tolerance = parsed.get("tolerance", defaults["tolerance"])
    intervals = max(1, int(round(stop_time_s / output_interval_s)))
    return {
        "stop_time_s": stop_time_s,
        "output_interval_s": output_interval_s,
        "intervals": intervals,
        "tolerance": tolerance,
        "max_step_s": max_step_s,
    }


def _extract_generic_mapping(version, snapshot, reason, *, fallback_reasons=None):
    """Fallback SI parameter extraction for non-V13Planar vehicle configurations (e.g. moving-arm designs)."""
    candidate = version["整车候选"]
    parameters = {}
    sources = {}
    envelope_row = None
    for row in candidate.get("字段清单", []):
        if not isinstance(row, dict):
            continue
        field = row.get("字段名")
        if field == _ENVELOPE_FIELD_V2:
            envelope_row = row
        name = _GENERIC_FIELD_NAMES.get(field)
        val = row.get("候选值")
        if not name or not finite(val):
            continue
        unit, _ = parse_unit_base_and_note(str(row.get("单位") or ""))
        scale, si_unit = _GENERIC_SCALES.get(unit, ("1", unit or "1"))
        si_val = Decimal(str(val)) * Decimal(scale)
        parameters[name] = int(si_val) if name == "stepCount" and si_val == int(si_val) else float(si_val)
        sources[name] = {"field": field, "literal": str(val), "unit": unit, "scale": scale, "si_unit": si_unit}

    if (
        envelope_row is not None
        and isinstance(envelope_row.get("候选值"), str)
        and envelope_row.get("来源类别") not in {"待核", "不适用", "未指定", "用户约束"}
    ):
        env_raw = envelope_row["候选值"]
        env_norm = env_raw.translate(_ENVELOPE_PUNCT)
        for param_name, pat in _ENVELOPE_PATTERNS:
            if param_name in parameters:
                continue
            hits = tuple(pat.finditer(env_norm))
            if len(hits) != 1:
                continue
            hit = hits[0]
            if _ENVELOPE_TRAILING_RANGE_RE.match(env_norm[hit.end():]):
                continue
            literal, unit = hit.group(1), hit.group(2)
            scale = _ENVELOPE_LEN_SCALES[unit]
            try:
                si_val = Decimal(literal) * Decimal(scale)
            except InvalidOperation:
                continue
            if si_val > 0 and math.isfinite(float(si_val)):
                parameters[param_name] = float(si_val)
                sources[param_name] = {
                    "field": _ENVELOPE_FIELD_V2,
                    "literal": literal,
                    "unit": unit,
                    "scale": scale,
                    "si_unit": "m",
                    "quote": env_raw[hit.start():hit.end()],
                }

    if not parameters:
        raise ValueError(f"当前构型无法自动提取 SI 数值参数（{reason}）。请在确认设计中补齐关键数值或提供参数映射。")

    explicit_obs = []
    had_doc_obs_id = False
    for row in candidate.get("所需观测", []):
        if not isinstance(row, dict):
            continue
        oid = str(row.get("编号") or "").strip()
        if not oid:
            continue
        if _DOC_OBS_ID.fullmatch(oid):
            had_doc_obs_id = True
            continue
        if IDENTIFIER.fullmatch(oid) and oid != "time" and oid not in explicit_obs:
            explicit_obs.append(oid)
    if not explicit_obs or had_doc_obs_id:
        obs_names = list(GENERIC_CORE_OUTPUTS)
        for oid in explicit_obs:
            if oid not in obs_names:
                obs_names.append(oid)
    else:
        obs_names = explicit_obs

    result = {
        "parameters": parameters,
        "source": sources,
        "outputs": obs_names,
        "optional_outputs": [],
        "settings": _extract_generic_settings(candidate),
        "model_notes": f"非固定轴平面组件构型（自动退回通用独立建模：{reason}）。严格按确认设计的部件、连接与控制策略建立 Modelica 方程。",
    }
    if fallback_reasons is not None:
        result["planar_fallback_reasons"] = list(fallback_reasons)
    return result


def supports_multibody_component(requirements: dict) -> bool:
    return isinstance(requirements, dict) and requirements.get("mapping_schema") == "confirmed_multibody_v1"


def supports_planar_component(requirements: dict) -> bool:
    params = requirements.get("parameters") if isinstance(requirements, dict) else None
    return (isinstance(requirements, dict)
            and requirements.get("mapping_schema") == "confirmed_planar_v1"
            and isinstance(params, dict)
            and {"stepCount", "axleXNose", "axleXFront", "axleXRear", "radiusMain", "radiusNose"}.issubset(params))


def mapping_requirements(project, design_id, version, *, servo_gain_policy: str | None = None):
    snapshot_path = inside(project / "读表记录" / version["输入记录"] / "设计输入.json", project)
    snapshot = strict_json(snapshot_path.read_bytes())
    spec_path = inside(project / "执行授权" / "参数映射.json", project)
    if not spec_path.exists():
        candidate = version.get("整车候选") if isinstance(version, dict) else None
        structured = candidate.get("入模数值参数") if isinstance(candidate, dict) else None
        if __package__:
            from .multibody_mapping import (
                MultibodyMappingError,
                extract_multibody_mapping,
                has_any_structured_key,
                has_structured_multibody,
                has_terrain_only_structured_key,
                verify_planar_terrain_equivalence,
            )
            from .multibody_schema import SERVO_GAIN_POLICY_RATED
            from .planar_mapping import PlanarMappingError, extract_planar_mapping
        else:
            from multibody_mapping import (
                MultibodyMappingError,
                extract_multibody_mapping,
                has_any_structured_key,
                has_structured_multibody,
                has_terrain_only_structured_key,
                verify_planar_terrain_equivalence,
            )
            from multibody_schema import SERVO_GAIN_POLICY_RATED
            from planar_mapping import PlanarMappingError, extract_planar_mapping
        if has_structured_multibody(structured):
            effective_policy = SERVO_GAIN_POLICY_RATED if servo_gain_policy is None else servo_gain_policy
            spec = extract_multibody_mapping(version, snapshot, servo_gain_policy=effective_policy)
            requirements = {
                "design_sha256": design_id,
                "input_sha256": version["输入记录"],
                **spec,
            }
            return snapshot["任务原文"], requirements
        if has_any_structured_key(structured):
            if has_terrain_only_structured_key(structured):
                try:
                    spec = extract_planar_mapping(version, snapshot)
                except (PlanarMappingError, ValueError) as exc:
                    raise MultibodyMappingError(
                        f"入模数值参数包含结构化「地形」但缺少有效非空「轮组」数组，且不满足 V13Planar 经典平面映射条件（{exc}），拒绝静默降级。"
                    ) from exc
                verify_planar_terrain_equivalence(structured["地形"], spec["parameters"])
                requirements = {
                    "design_sha256": design_id,
                    "input_sha256": version["输入记录"],
                    "mapping_schema": "confirmed_planar_v1",
                    **{key: value for key, value in spec.items() if key != "settings"},
                    **spec["settings"],
                }
                return snapshot["任务原文"], requirements
            raise MultibodyMappingError(
                "入模数值参数包含「机构」或空/无效「轮组」，但缺少有效非空「轮组」数组，拒绝静默降级。"
            )
        try:
            spec = extract_planar_mapping(version, snapshot)
            schema = "confirmed_planar_v1"
        except PlanarMappingError as exc:
            spec = _extract_generic_mapping(version, snapshot, str(exc), fallback_reasons=exc.reasons)
            schema = "confirmed_generic_v1"
        except ValueError as exc:
            fallback = [{"code": "mapping_error", "field": None, "parameter": None, "detail": str(exc)}]
            spec = _extract_generic_mapping(version, snapshot, str(exc), fallback_reasons=fallback)
            schema = "confirmed_generic_v1"
        requirements = {"design_sha256": design_id, "input_sha256": version["输入记录"],
                        "mapping_schema": schema,
                        **{key: value for key, value in spec.items() if key != "settings"}, **spec["settings"]}
        return snapshot["任务原文"], requirements
    spec = strict_json(spec_path.read_bytes())
    rows = {row["字段名"]: row["候选值"] for row in version["整车候选"]["字段清单"]}
    rows["任务原文"] = snapshot["任务原文"]
    parameters = {}
    for name, (field, quote, original, scale) in spec["parameters"].items():
        if not IDENTIFIER.fullmatch(name) or not finite(original) or not finite(scale):
            raise ValueError(f"参数映射定义无效：{name}")
        numbers = re.findall(NUMBER, quote.replace("−", "-"))
        if quote not in str(rows.get(field)) or not any(Decimal(n) == Decimal(str(original)) for n in numbers):
            raise ValueError(f"已确认的 {field} 无法支持参数 {name} 的引用及换算。")
        parameters[name] = float(Decimal(str(original)) * Decimal(str(scale)))
    outputs, optional = spec["outputs"], spec.get("optional_outputs", [])
    if not all(isinstance(items, list) and all(isinstance(x, str) and IDENTIFIER.fullmatch(x) for x in items)
               for items in (outputs, optional)):
        raise ValueError("观测名称无效。")
    observed = {r["编号"] for r in version["整车候选"]["所需观测"]}
    if set(spec.get("required_design_observations", [])) - observed:
        raise ValueError("已批准的新增观测尚未进入确认版。")
    requirements = {"design_sha256": design_id, "parameters": parameters, "outputs": outputs,
                    "optional_outputs": optional, "source": spec["parameters"],
                    "model_notes": spec.get("model_notes", ""), **spec["settings"]}
    return snapshot["任务原文"], requirements


def mapping(project, design_id, version):
    root = project / "生成条件"
    root.mkdir(exist_ok=True)
    folder = inside(root / design_id, root)
    existing_path = folder / "映射要求.json"
    existing_policy = None
    if existing_path.is_file():
        try:
            existing_req = strict_json(existing_path.read_bytes())
        except ValueError:
            existing_req = None
        if isinstance(existing_req, dict) and existing_req.get("mapping_schema") == "confirmed_multibody_v1":
            if __package__:
                from .multibody_schema import SERVO_GAIN_POLICY_LEGACY
            else:
                from multibody_schema import SERVO_GAIN_POLICY_LEGACY
            existing_policy = existing_req.get("servo_gain_policy") or SERVO_GAIN_POLICY_LEGACY
    need, requirements = mapping_requirements(project, design_id, version, servo_gain_policy=existing_policy)
    data = json_bytes(requirements)
    if not folder.exists():
        with TemporaryDirectory(dir=root) as temp:
            staged = Path(temp) / "mapping"
            staged.mkdir()
            (staged / "映射要求.json").write_bytes(data)
            try:
                staged.rename(folder)
            except OSError:
                if not folder.is_dir():
                    raise
    if (folder / "映射要求.json").read_bytes() != data:
        raise ValueError("同一设计已有不同的生成条件。")
    return need, requirements


def _local_sysml_syntax_issues(sysml_text: str) -> list[str]:
    try:
        from sysmlpy.antlr_parser import SysMLSyntaxError, parse
    except ImportError:
        return []
    try:
        parse(sysml_text)
        return []
    except SysMLSyntaxError as exc:
        return [f"SysML 真实语法解析错误：{exc}"]
    except Exception as exc:
        return [f"SysML 解析异常：{exc}"]


def _can_auto_repair(project: Path) -> bool:
    shared_path = project / "执行授权" / "共享预算.json"
    if not shared_path.is_file():
        return False
    limits = object_at(shared_path)
    spent = usage(project)
    repair_cap = min(int(limits.get("纠错轮数", 0)), int(limits.get("纠错请求次数", 0)))
    return spent["请求"] < int(limits.get("请求次数", 0)) and spent["纠错请求次数"] < repair_cap


def _adaptive_max_output(project: Path, model: str, messages: list[dict]) -> int | None:
    if not (project / "执行授权" / "共享预算.json").is_file():
        return None
    prompt_bound = estimate_prompt_tokens(messages)
    spent_fee = Decimal(0)
    spent_output = 0
    if (project / "执行记录").is_dir():
        try:
            spent = usage(project)
            spent_fee = spent["估算费用USD上界"]
            spent_output = spent["输出"]
        except (OSError, ValueError, KeyError):
            pass
    return effective_max_output(
        project,
        model=model,
        prompt_bound=prompt_bound,
        spent_fee=spent_fee,
        spent_output=spent_output,
    )


def _print_fallback_notice(requirements: dict) -> None:
    reasons = requirements.get("planar_fallback_reasons")
    if not isinstance(reasons, list):
        reasons = []
    has_unsupported_topology = any(
        isinstance(item, dict) and item.get("code") == "unsupported_topology"
        for item in reasons
    )
    if has_unsupported_topology or not reasons:
        print("提示：当前车辆构型超出 V13Planar 固定轴平面组件范围，自动转入通用独立双源码生成。", flush=True)
    else:
        print("提示：固定轴平面映射存在具体参数或口径缺项，自动转入通用独立双源码生成（补齐下述项后可命中 V13Planar 组件装配）：", flush=True)
    for idx, item in enumerate(reasons, 1):
        if not isinstance(item, dict):
            print(f"  {idx}. {item}", flush=True)
            continue
        tags = []
        if item.get("field"):
            tags.append(f"字段={item['field']}")
        if item.get("parameter"):
            tags.append(f"参数={item['parameter']}")
        if item.get("code"):
            tags.append(f"类型={item['code']}")
        prefix = f"[{' | '.join(tags)}] " if tags else ""
        detail = item.get("detail") or ""
        print(f"  {idx}. {prefix}{detail}", flush=True)


def generate(project, design_id, *, allow_component=True, use_control_primitives: bool | None = None):
    confirmed = load_confirmed_design(project, design_id)
    version = confirmed["设计版本"]
    need, requirements = mapping(project, design_id, version)
    candidate = version["整车候选"]

    # 默认路由 1：含结构化「轮组」的新通用多体构型统一走 V13MultiBody 锁定物理骨架 + AI 控制区段
    if not allow_component and requirements.get("mapping_schema") == "confirmed_multibody_v1":
        raise ValueError(
            "当前确认设计含结构化「轮组」（confirmed_multibody_v1），须走默认 V13MultiBody 锁定物理骨架装配，"
            "不支持 --standalone 从零手写；若是履带等非轮式超纲构型，请勿填写结构化「轮组」块。"
        )
    if (allow_component and requirements.get("mapping_schema") == "confirmed_multibody_v1"
            and (project / "执行授权" / "共享预算.json").is_file()):
        if __package__:
            from .multibody_assembly import generate_multibody_assembled
        else:
            from multibody_assembly import generate_multibody_assembled
        return generate_multibody_assembled(
            project,
            design_id,
            version,
            requirements,
            use_control_primitives=use_control_primitives,
        )

    # 默认路由 2：既有无结构化键的固定轴平面构型自动走已实测的 V13Planar 组件装配 + SysML 骨架 + 自动打回
    if (allow_component and supports_planar_component(requirements)
            and (project / "执行授权" / "共享预算.json").is_file()):
        from .component_assembly import generate_assembled
        return generate_assembled(project, design_id, version, need, requirements)

    if allow_component and requirements.get("mapping_schema") == "confirmed_generic_v1":
        _print_fallback_notice(requirements)

    skeleton = None
    if isinstance(candidate, dict) and isinstance(candidate.get("整车设计"), dict) and requirements.get("parameters"):
        skeleton = build_sysml_skeleton(candidate, requirements["parameters"])

    user = {"任务原文": need, "确认整车设计": candidate, "数值映射及输出要求": requirements}
    if skeleton is not None:
        user["SysML结构骨架"] = skeleton
    selected_model = project_model(project)
    messages = [{"role": "system", "content": SOURCE_FORMAT},
                {"role": "user", "content": json.dumps(user, ensure_ascii=False, separators=(",", ":"))}]
    max_out = _adaptive_max_output(project, selected_model, messages)
    body = {**streaming_settings(selected_model, max_tokens=max_out),
            "response_format": {"type": "json_object"},
            "messages": messages}
    # 同一已确认设计的首次生成动作即使在提示升级后也只发送一次。
    matches = []
    for slot in sorted((project / "执行记录").glob("后续-[0-9][0-9]")):
        launch = object_at(slot / "启动.json")
        if launch.get("动作") != "双源码生成":
            continue
        original = (slot / "出站请求.json").read_bytes()
        if sha256(original).hexdigest() != launch["请求SHA256"]:
            raise ValueError("首次源码生成的请求原文与登记摘要不一致。")
        sent = strict_json(strict_json(original)["messages"][-1]["content"])
        sent_mapping = sent.get("数值映射及输出要求", {})
        if sent_mapping.get("design_sha256") == design_id:
            if "mapping_schema" in requirements and sent_mapping != requirements:
                raise ValueError("已有生成请求的参数来源、观测或求解要求与当前确认版不一致。")
            matches.append((slot, launch))
    if len(matches) > 1:
        raise ValueError("该设计有多份初次源码生成登记，须先核对记录。")
    if matches:
        action, launch = matches[0]
        raw = read_response(action, launch["请求SHA256"])
    else:
        raw, action = request(project, version["输入记录"], version["请求SHA256"], "双源码生成", body)
    choice = strict_json(raw)["choices"][0]
    if choice["finish_reason"] != "stop":
        raise ValueError(f"双源码回复未完整结束，原文见 {action}")
    sources = strict_json(choice["message"]["content"])
    if (not isinstance(sources, dict) or not isinstance(sources.get("model_name"), str)
            or not IDENTIFIER.fullmatch(sources["model_name"])):
        raise ValueError(f"实际回复的 model_name 无效，原文见 {action}")

    files = {}
    manifest = dict(requirements, model_name=sources["model_name"], request_action=action.name,
                    raw_sha256=sha256(raw).hexdigest())
    for key, filename in [("sysml", "model.sysml"), ("modelica", "model.mo")]:
        value = sources.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"实际回复缺少 {key} 源码，见 {action}")
        files[filename] = value.encode()
        manifest[key + "_sha256"] = sha256(files[filename]).hexdigest()
    if skeleton is not None:
        files["SysML骨架.sysml"] = skeleton.encode("utf-8")
    files["manifest.json"] = json_bytes(manifest)
    root = project / "双源码"
    root.mkdir(exist_ok=True)
    cur_manifest_sha = sha256(files["manifest.json"]).hexdigest()
    product = save_files(root, "生成", files, cur_manifest_sha)
    print(f"已保存产品模型原始双源码：{product}\n确认设计：{design_id}")

    from .source_repair import MODELICA, SYSML, check_pair, extract_source
    report, path = check_pair(project, product, candidate)
    syntax_issues = _local_sysml_syntax_issues(files["model.sysml"].decode("utf-8"))
    if syntax_issues:
        report["languages"]["sysml"]["issues"].extend(syntax_issues)
        report["languages"]["sysml"]["status"] = "FAIL"
        report["status"] = "FAIL"

    # 第 3 层防护：若通用双源码内容或语法不通过，在共享预算纠错额度内自动定向打回
    round_idx = 0
    cur_sysml, cur_mo = files["model.sysml"], files["model.mo"]
    auto_repairs = []
    while report["status"] != "PASS" and _can_auto_repair(project):
        round_idx += 1
        repaired_any = False
        for lang, action_name, sys_prompt in (
            ("sysml", "SysML源码纠错", SYSML),
            ("modelica", "Modelica源码纠错", MODELICA),
        ):
            if report["languages"][lang]["status"] == "PASS" or not _can_auto_repair(project):
                continue
            issues = report["languages"][lang]["issues"]
            print(f"[自动打回 #{round_idx}] {lang} 未通过检查（{len(issues)} 项），正在定向修正...", flush=True)
            fix_user = {
                "design_sha256": design_id, "round": round_idx, "任务原文": need,
                "确认整车设计": candidate, "模型名": manifest["model_name"],
                "数值与观测": {k: v for k, v in requirements.items() if k != "source"},
                "当前失败源码": (cur_sysml if lang == "sysml" else cur_mo).decode("utf-8-sig", errors="replace"),
                "上次失败原因": issues,
            }
            if lang == "sysml" and skeleton is not None:
                fix_user["SysML结构骨架"] = skeleton
            fix_messages = [{"role": "system", "content": sys_prompt},
                            {"role": "user", "content": json.dumps(fix_user, ensure_ascii=False, separators=(",", ":"))}]
            fix_max_out = _adaptive_max_output(project, selected_model, fix_messages)
            fix_body = {
                **streaming_settings(selected_model, max_tokens=fix_max_out),
                "messages": fix_messages,
            }
            fix_raw, fix_slot = request(project, version["输入记录"], version["请求SHA256"], action_name, fix_body)
            fixed_bytes = extract_source(fix_raw, lang)
            if lang == "sysml":
                cur_sysml = fixed_bytes
            else:
                cur_mo = fixed_bytes
            auto_repairs.append({"round": round_idx, "language": lang, "slot": fix_slot.name,
                                 "raw_sha256": sha256(fix_raw).hexdigest()})
            repaired_any = True
        if not repaired_any:
            break
        repaired_manifest = dict(
            requirements, model_name=manifest["model_name"], request_action=action.name,
            raw_sha256=manifest["raw_sha256"], parent_manifest_sha256=cur_manifest_sha,
            auto_repairs=auto_repairs,
            sysml_sha256=sha256(cur_sysml).hexdigest(), modelica_sha256=sha256(cur_mo).hexdigest(),
        )
        repaired_files = {"model.sysml": cur_sysml, "model.mo": cur_mo, "manifest.json": json_bytes(repaired_manifest)}
        if skeleton is not None:
            repaired_files["SysML骨架.sysml"] = skeleton.encode("utf-8")
        cur_manifest_sha = sha256(repaired_files["manifest.json"]).hexdigest()
        product = save_files(root, "生成", repaired_files, cur_manifest_sha)
        report, path = check_pair(project, product, candidate)
        syntax_issues = _local_sysml_syntax_issues(cur_sysml.decode("utf-8"))
        if syntax_issues:
            report["languages"]["sysml"]["issues"].extend(syntax_issues)
            report["languages"]["sysml"]["status"] = "FAIL"
            report["status"] = "FAIL"

    print(f"内容检查：{report['status']}，见 {path}（自动纠错 {len(auto_repairs)} 次）")
    for language, result in report["languages"].items():
        for issue in result["issues"]:
            print(f"  {language}: {issue}")
    if report["status"] == "PASS":
        if __package__:
            from .v13_project_cli import cli_cmd
        else:
            from v13_project_cli import cli_cmd
        print(f'下一步：{cli_cmd()} parse "{project.name}"')
    return 0 if report["status"] == "PASS" else 1
