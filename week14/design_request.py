"""从指定读表记录生成首次规格补全请求。这个模块没有网络或凭据依赖。"""

from decimal import Decimal, DecimalException
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory

if __package__:
    from .spec_reader import format_blank_state_notices, not_applicable_with_value, read_spec
    from .design_contract import FIELD_KEYS, REPLY_FORMAT, STEP_COUNT_UNITS
    from .model_settings import MIN_OUTPUT_TOKENS, MODEL, model_info, model_settings, streaming_settings
else:
    from spec_reader import format_blank_state_notices, not_applicable_with_value, read_spec
    from design_contract import FIELD_KEYS, REPLY_FORMAT, STEP_COUNT_UNITS
    from model_settings import MIN_OUTPUT_TOKENS, MODEL, model_info, model_settings, streaming_settings


REQUEST_FILE = "待发请求.json"

NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
QUANTITY = re.compile(rf"({NUMBER})\s*(.*?)\s*")

_SUPERSCRIPT_MAP = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻", "0123456789+-")
_SIGN_MAP = str.maketrans({"−": "-", "－": "-", "＋": "+"})
_EXP_PART = r"(?:\s*\^\s*[+-−－＋]?\d+|[⁺⁻]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+)"
_SCI_MUL_RE = re.compile(
    rf"^(?P<coeff>[+-−－＋]?(?:\d+(?:\.\d*)?|\.\d+))\s*[×xX*·⋅]\s*10(?P<exp>{_EXP_PART})"
)
_SCI_POW_RE = re.compile(rf"^(?P<sign>[+-−－＋]?)10(?P<exp>{_EXP_PART})")
_PLAIN_NUM_RE = re.compile(r"^(?P<num>[+-−－＋]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-−－＋]?\d+)?)")

# 区分大小写的特例单位（避免 MN/m 与 mN/m 混淆）。
_EXACT_UNITS = {
    "MN/m": ("刚度", "1000000"),
    "mN/m": ("刚度", "0.001"),
}

# 常见物理量等值单位换算（小写归一化键），力矩严格区分普通、每轮与每组三个维度。
UNITS = {
    # 长度（基准 mm）
    "mm": ("长度", "1"), "毫米": ("长度", "1"),
    "cm": ("长度", "10"), "厘米": ("长度", "10"),
    "m": ("长度", "1000"), "米": ("长度", "1000"),
    # 质量（基准 kg）
    "kg": ("质量", "1"), "千克": ("质量", "1"), "公斤": ("质量", "1"),
    "g": ("质量", "0.001"), "克": ("质量", "0.001"),
    # 时间（基准 s）
    "s": ("时间", "1"), "sec": ("时间", "1"), "秒": ("时间", "1"),
    "ms": ("时间", "0.001"), "毫秒": ("时间", "0.001"),
    "min": ("时间", "60"), "分钟": ("时间", "60"),
    "h": ("时间", "3600"), "hr": ("时间", "3600"), "小时": ("时间", "3600"),
    # 速度（基准 m/s）
    "m/s": ("速度", "1"), "米/秒": ("速度", "1"), "米每秒": ("速度", "1"),
    "cm/s": ("速度", "0.01"), "厘米/秒": ("速度", "0.01"),
    "mm/s": ("速度", "0.001"), "毫米/秒": ("速度", "0.001"),
    # 力矩（普通力矩、每轮力矩与每组力矩分属独立维度，严禁混算）
    "n·m": ("力矩", "1"), "nm": ("力矩", "1"),
    "kn·m": ("力矩", "1000"), "knm": ("力矩", "1000"),
    "n·m/轮": ("力矩/轮", "1"), "nm/轮": ("力矩/轮", "1"),
    "n·m每轮": ("力矩/轮", "1"), "nm每轮": ("力矩/轮", "1"),
    "n·m/组": ("力矩/组", "1"), "nm/组": ("力矩/组", "1"),
    "n·m每组": ("力矩/组", "1"), "nm每组": ("力矩/组", "1"),
    # 角度（基准 deg）
    "°": ("角度", "1"), "deg": ("角度", "1"), "度": ("角度", "1"),
    "rad": ("角度", "57.29577951308232087679815481"),
    "弧度": ("角度", "57.29577951308232087679815481"),
    # 刚度（基准 N/m）
    "n/m": ("刚度", "1"), "kn/m": ("刚度", "1000"), "mn/m": ("刚度", "1000000"),
    # 阻尼（基准 N·s/m）
    "n·s/m": ("阻尼", "1"), "ns/m": ("阻尼", "1"),
    "kn·s/m": ("阻尼", "1000"), "kns/m": ("阻尼", "1000"),
    # 惯量（基准 kg·m^2）
    "kg·m^2": ("惯量", "1"), "kgm^2": ("惯量", "1"), "kg·m2": ("惯量", "1"),
    "g·cm^2": ("惯量", "0.0000001"),
    "kg·cm^2": ("惯量", "0.0001"),
    "kg·mm^2": ("惯量", "0.000001"),
    # 级数
    **{unit: ("级数", "1") for unit in STEP_COUNT_UNITS}, "阶": ("级数", "1"),
    # 力
    "n": ("力", "1"), "牛": ("力", "1"),
    "kn": ("力", "1000"), "千牛": ("力", "1000"),
    # 无量纲（如轮地摩擦系数）
    "无量纲": ("无量纲", "1"),
}

_EMPTY_MASS_SYNONYMS = ("空车质量", "空车重量", "空车重", "整备质量", "净重")
_TOTAL_MASS_SYNONYMS = ("整车总质量", "车辆总质量", "整车质量", "总质量")

FIELD_SYNONYMS = {
    "主轮外径": ("主轮直径",),
    "辅助轮外径": ("鼻轮外径", "鼻轮直径", "辅助轮直径"),
    "台阶高度": ("级高", "单级高度"),
    "踏步深度": ("级深", "踏面深度"),
    "整车总长": ("车长", "机身总长"),
    "整车总宽": ("车宽", "机身总宽"),
    "已知车辆质量": _TOTAL_MASS_SYNONYMS,
    "连续台阶数": ("台阶数", "台阶级数"),
    "轮地摩擦系数": ("摩擦系数", "静摩擦系数", "动摩擦系数", "轮胎摩擦系数"),
}

_STEP_GEOMETRY_FIELDS = {"台阶高度", "踏步深度"}
_SPECIAL_STEP_PREFIX_RE = re.compile(
    r"(?:第\s*\d+(?:\s*[,，、至到~\-–—和及与]\s*\d+)*\s*[级阶]"
    r"|(?:首|末|最后|特殊|特例|个别|局部)\s*(?:一|两|二|\d+)?\s*(?:[级阶]|台阶))"
    r"\s*[\s：:，,、）)\]】的]*$"
)
_LEFT_BOUNDARY = r"(?:^|(?<=[\s；;，,。：:、（）()【】\[\]「」『』—–\-•·▪*●○①-⑳.]))"
_INEQUALITY_GUARD = (
    r"(?!\s*(?:不超过|不大于|不小于|不低于|不高于|大于|小于|低于|高于"
    r"|上限|下限|至多|至少|最多|最少|<=|>=|≤|≥|<|>|!=|≠|不等于))"
)
_CONNECTOR_OR_NUMBER = (
    r"(?:\s*(?:[：:=＝]|设为|改为|定为|调整为|指定为|等于|为|是|取)\s*" + _INEQUALITY_GUARD
    + r"|\s*(?=[+-−－＋]?(?:\d|\.\d)))"
)
_TRAILING_RANGE_RE = re.compile(
    r"^\s*(?:[~～±]|至|到(?!达)|以上|以下|以内|以外|及以上|及以下|或以上|或以下|或更大|或更小|或更高|或更低"
    r"|[-–—−－]\s*(?:\d|\.\d))"
)
_NON_DEFAULT_UNIT_HEAD_RE = re.compile(
    r"^[A-Za-z%‰°℃/·⋅∙•×*^²³倍成年月日天次个项条行页号型款版类组轮轴瓦伏安赫帕焦]"
)
_TEXT_ONLY_UNITS = {"", "文字", "文本", "按参数注明单位"}


def _extract_base_unit(raw_unit: str) -> str:
    """切分模板单位（兼容 `kg · 含本次载荷`、`mm 或文字`、`级 · 每方向`，同时保留 `kg·m²`、`N·m/轮`）。"""
    text = (raw_unit or "").strip()
    if not text:
        return ""
    return re.split(r"(?:\s+·\s*|\s*·\s+|·(?=[\u4e00-\u9fff])|\s*或\s*)", text)[0].strip()


def _normalize_unit_text(unit: str) -> str:
    text = (unit or "").strip()
    text = text.translate(str.maketrans({"⋅": "·", "∙": "·", "•": "·", "×": "·", "*": "·", "／": "/"}))
    text = text.replace("²", "^2").replace("³", "^3")
    text = re.sub(r"\s*([/·^])\s*", r"\1", text)
    return text


def _lookup_unit(unit: str, default_unit: str):
    norm_default = _normalize_unit_text(default_unit)
    norm = _normalize_unit_text(unit) if unit else norm_default
    if not norm:
        return None
    if norm in _EXACT_UNITS:
        return _EXACT_UNITS[norm]
    low = norm.lower()
    if low in UNITS:
        return UNITS[low]
    if norm_default and low == norm_default.lower():
        return (norm_default, "1")
    return None


def _unit_key_to_regex(key: str, *, case_sensitive: bool = False) -> str:
    parts = []
    idx = 0
    while idx < len(key):
        if key[idx:idx + 2] == "^2":
            parts.append(r"(?:²|\s*\^\s*2)")
            idx += 2
            continue
        ch = key[idx]
        if ch == "·":
            parts.append(r"\s*[·⋅∙•×*]\s*")
        elif ch == "/":
            parts.append(r"\s*[/／]\s*")
        elif ch.isascii() and ch.isalpha() and not case_sensitive:
            parts.append(f"[{ch.lower()}{ch.upper()}]")
        else:
            parts.append(re.escape(ch))
        idx += 1
    pattern = "".join(parts)
    if key[-1].isascii() and key[-1].isalnum():
        pattern += r"(?![A-Za-z0-9_/·⋅∙•×*^²³])"
    return pattern


_KNOWN_UNIT_PATTERNS = [
    (key, re.compile("^" + _unit_key_to_regex(key, case_sensitive=True)))
    for key in sorted(_EXACT_UNITS, key=len, reverse=True)
] + [
    (key, re.compile("^" + _unit_key_to_regex(key, case_sensitive=False)))
    for key in sorted(UNITS, key=len, reverse=True)
]


def _parse_number_prefix(text: str):
    match = _SCI_MUL_RE.match(text)
    if match:
        coeff_str = match.group("coeff").translate(_SIGN_MAP)
        exp_str = match.group("exp").replace("^", "").strip().translate(_SUPERSCRIPT_MAP).translate(_SIGN_MAP)
        try:
            exp_val = int(exp_str)
            if abs(exp_val) > 100:
                return None
            return Decimal(coeff_str) * (Decimal(10) ** exp_val), match.end()
        except (ValueError, DecimalException):
            return None
    match = _SCI_POW_RE.match(text)
    if match:
        sign_str = match.group("sign").translate(_SIGN_MAP)
        exp_str = match.group("exp").replace("^", "").strip().translate(_SUPERSCRIPT_MAP).translate(_SIGN_MAP)
        try:
            exp_val = int(exp_str)
            if abs(exp_val) > 100:
                return None
            val = Decimal(10) ** exp_val
            return (-val if sign_str == "-" else val), match.end()
        except (ValueError, DecimalException):
            return None
    match = _PLAIN_NUM_RE.match(text)
    if match:
        num_str = match.group("num").translate(_SIGN_MAP)
        try:
            return Decimal(num_str), match.end()
        except DecimalException:
            return None
    return None


def _match_unit_prefix(rest: str, default_unit: str):
    stripped = rest.lstrip()
    lead = len(rest) - len(stripped)
    if not stripped:
        return "", 0
    for key, regex in _KNOWN_UNIT_PATTERNS:
        m = regex.match(stripped)
        if m:
            return key, lead + m.end()
    norm_default = _normalize_unit_text(default_unit)
    if norm_default and norm_default not in _TEXT_ONLY_UNITS:
        m = re.match("^" + _unit_key_to_regex(norm_default, case_sensitive=False), stripped)
        if m:
            return norm_default, lead + m.end()
    return None, 0


def _parse_quantity_prefix(text: str, default_unit: str):
    """从文本前缀抽取标量数值与单位，返回 ((value, dimension), consumed_len) 或 None。"""
    source = str(text)
    stripped = source.lstrip()
    lead = len(source) - len(stripped)
    parsed = _parse_number_prefix(stripped)
    if parsed is None:
        return None
    number, num_end = parsed
    after_num = stripped[num_end:]
    matched_unit, unit_len = _match_unit_prefix(after_num, default_unit)
    if matched_unit is not None and matched_unit != "":
        after_unit = after_num[unit_len:]
        if _TRAILING_RANGE_RE.match(after_unit):
            return None
        info = _lookup_unit(matched_unit, default_unit)
        if info is None:
            return None
        dimension, factor = info
        try:
            return (number * Decimal(factor), dimension), lead + num_end + unit_len
        except DecimalException:
            return None
    # 未匹配到显式单位：排除范围/公差以及未知单位前缀后才回落至表内默认单位。
    if _TRAILING_RANGE_RE.match(after_num):
        return None
    after_stripped = after_num.lstrip()
    if after_stripped and _NON_DEFAULT_UNIT_HEAD_RE.match(after_stripped):
        return None
    info = _lookup_unit("", default_unit)
    if info is None:
        return None
    dimension, factor = info
    try:
        return (number * Decimal(factor), dimension), lead + num_end
    except DecimalException:
        return None


def quantity(text, default_unit, *, prefix=False):
    if prefix:
        parsed = _parse_quantity_prefix(text, default_unit)
        return None if parsed is None else parsed[0]
    source = str(text).strip()
    if not source:
        return None
    parsed = _parse_number_prefix(source)
    if parsed is None:
        return None
    number, num_end = parsed
    unit = source[num_end:].strip()
    info = _lookup_unit(unit, default_unit)
    if info is None:
        return None
    dimension, factor = info
    try:
        return number * Decimal(factor), dimension
    except DecimalException:
        return None


def _same_quantity(left, right) -> bool:
    if left[1] != right[1]:
        return False
    if left[1] == "角度":
        return math.isclose(float(left[0]), float(right[0]), rel_tol=1e-4, abs_tol=1e-9)
    return left[0] == right[0]


def _format_decimal(value: Decimal) -> str:
    text = format(value.normalize(), "f")
    return "0" if text in {"-0", ""} else text


def locked_conflicts(fields, task):
    conflicts = []
    lines = task.splitlines()
    payload_field = next((f for f in fields if f.get("field") == "任务载荷质量"), None)

    for field in fields:
        if field.get("state") != "用户锁定":
            continue
        raw_unit = str(field.get("option") or field.get("unit") or "").strip()
        unit = _extract_base_unit(raw_unit)
        locked = quantity(field["value"], unit)
        if locked is None:
            continue
        name = field["field"]
        is_empty_mass = (
            name == "已知车辆质量"
            and "空车" in raw_unit
            and "含本次载荷" not in raw_unit
        )

        # (aliases, expected_qty, default_compare_unit, location_str, locked_display, unit_display)
        checks = []
        base_loc = f"规格填写.xlsx · {field['sheet']}!D{field['row']}"
        if is_empty_mass:
            # 空车口径：空车重仅比对空车同义词，绝不用空车重直接比对整车质量/总质量。
            checks.append((
                sorted(_EMPTY_MASS_SYNONYMS, key=len, reverse=True),
                locked,
                unit,
                base_loc,
                field["value"],
                raw_unit,
            ))
            # 若 D19（任务载荷质量）亦为有效数值，则用 D18 + D19 核对整车质量/车辆总质量/总质量。
            if (
                payload_field is not None
                and payload_field.get("value") is not None
                and payload_field.get("state") not in {"不适用", "已有待核", "委派 AI"}
            ):
                p_unit = _extract_base_unit(payload_field.get("option") or payload_field.get("unit") or "")
                p_qty = quantity(payload_field["value"], p_unit)
                if p_qty is not None and p_qty[1] == locked[1]:
                    total_val = locked[0] + p_qty[0]
                    total_str = _format_decimal(total_val)
                    p_row = payload_field.get("row")
                    total_loc = (
                        f"规格填写.xlsx · {field['sheet']}!D{field['row']}+D{p_row}"
                        if p_row is not None
                        else base_loc
                    )
                    checks.append((
                        sorted(_TOTAL_MASS_SYNONYMS, key=len, reverse=True),
                        (total_val, locked[1]),
                        "kg",
                        total_loc,
                        f"{total_str}（空车 {field['value']} + 任务载荷 {payload_field['value']}）",
                        "kg · 空车+任务载荷",
                    ))
        else:
            checks.append((
                sorted((name, *FIELD_SYNONYMS.get(name, ())), key=len, reverse=True),
                locked,
                unit,
                base_loc,
                field["value"],
                unit,
            ))

        seen_spans = set()
        for aliases, target_qty, compare_unit, loc_str, locked_display, unit_display in checks:
            pattern = re.compile(
                _LEFT_BOUNDARY + "(?:" + "|".join(re.escape(alias) for alias in aliases) + ")"
                + _INEQUALITY_GUARD + _CONNECTOR_OR_NUMBER
            )
            for line_number, line in enumerate(lines, 1):
                for match in pattern.finditer(line):
                    if name in _STEP_GEOMETRY_FIELDS:
                        clause_prefix = re.split(r"[。；;]", line[:match.start()])[-1]
                        if _SPECIAL_STEP_PREFIX_RE.search(clause_prefix):
                            continue
                    tail = line[match.end():]
                    parsed = _parse_quantity_prefix(tail, compare_unit)
                    if parsed is None:
                        continue
                    other, consumed = parsed
                    if _same_quantity(other, target_qty):
                        continue
                    span = (line_number, match.start(), match.end() + consumed)
                    if any(ln == line_number and not (span[2] <= s or span[1] >= e) for ln, s, e in seen_spans):
                        continue
                    seen_spans.add(span)
                    conflicts.append({
                        "字段": name, "填写表位置": loc_str,
                        "表内锁定原值": locked_display, "表内单位": unit_display,
                        "任务位置": f"任务需求.txt 第 {line_number} 行",
                        "任务原文": line[match.start():match.end() + consumed].strip(),
                        "需澄清": "请核对两处口径，明确本次采用的值和单位。",
                    })
    return conflicts


def estimate_prompt_tokens(messages) -> int:
    """与 design_http.allocation 同口径的保守输入预估。"""
    return 512 + sum(len(m["content"].encode("utf-8")) + 128 for m in messages)


def effective_max_output(
    project_dir: Path | None,
    *,
    model: str | None = None,
    prompt_bound: int = 0,
    spent_fee: Decimal = Decimal(0),
    spent_output: int = 0,
) -> int:
    """按项目共享预算的单次输出上限、剩余输出额度与余额安全计算真实出站 max_tokens（不低于 MIN_OUTPUT_TOKENS）。"""
    model_name, info = model_info(model if model is not None else project_model(project_dir))
    model_max = int(info["max_output_tokens"])
    cap = model_max
    if project_dir is None:
        return cap
    shared = project_dir / "执行授权" / "共享预算.json"
    if not shared.is_file():
        return cap
    try:
        limits = json.loads(shared.read_bytes())
    except (OSError, ValueError):
        return cap
    if not isinstance(limits, dict) or limits.get("模型") != model_name:
        return cap

    single_out = limits.get("单次输出")
    if type(single_out) is int and single_out >= MIN_OUTPUT_TOKENS:
        cap = min(cap, single_out)

    total_out = limits.get("输出token")
    if type(total_out) is int:
        remaining_out = total_out - int(spent_output)
        if remaining_out >= MIN_OUTPUT_TOKENS:
            cap = min(cap, remaining_out)

    try:
        fee = Decimal(str(limits["费用USD"]))
        in_rate = Decimal(str(limits.get("输入单价USD每百万", info["peak_input_usd_per_m"])))
        out_rate = Decimal(str(limits.get("输出单价USD每百万", info["peak_output_usd_per_m"])))
        spent_dec = Decimal(str(spent_fee))
    except (KeyError, TypeError, DecimalException):
        return max(MIN_OUTPUT_TOKENS, min(cap, model_max))

    if fee.is_finite() and in_rate.is_finite() and out_rate.is_finite() and out_rate > 0 and spent_dec.is_finite():
        balance = fee - spent_dec
        in_cost = (in_rate * Decimal(max(0, int(prompt_bound)))) / Decimal(1_000_000)
        available = balance - in_cost
        if available > 0:
            affordable = int((available * Decimal(1_000_000)) // out_rate)
            if affordable >= MIN_OUTPUT_TOKENS:
                cap = min(cap, affordable)

    return max(MIN_OUTPUT_TOKENS, min(cap, model_max))


def project_model(project_dir: Path | None) -> str:
    if project_dir is not None:
        shared = project_dir / "执行授权" / "共享预算.json"
        if shared.is_file():
            try:
                data = json.loads(shared.read_bytes())
                model = data.get("模型")
                if isinstance(model, str) and model:
                    return model
            except (OSError, ValueError):
                pass
    return MODEL


def build_request(
    design,
    fields,
    *,
    historical=False,
    model=None,
    stream=True,
    max_tokens=None,
    include_na_hint=True,
):
    entries = []
    for field in fields:
        entry = {label: field[key] for key, label in FIELD_KEYS.items()}
        if "source_warning" in field:
            entry["来源提示"] = field["source_warning"]
        if field["field"] == "完成时限或速度要求" and field["value"] is None:
            entry["空栏口径"] = "本栏未指定。核对任务原文，控制指令和观察区间单独记录。"
        if include_na_hint and field.get("state") == "不适用" and field.get("value") is not None:
            entry["不适用口径"] = (
                "原表 G 列为「不适用」，D 列文字仅作不适用原因说明，不作为有效数值或设计参数；"
                "返回时来源类别须为「不适用」，候选值须填 null（切勿将 D 列文字或“不适用”抄入候选值），"
                "原说明文字可简记于同行依据与假设。"
            )
        entries.append(entry)
    user_content = {"任务需求.txt": design["任务原文"], "规格填写.xlsx": entries}
    if historical:
        settings = {"model": "deepseek-v4-pro", "max_tokens": 12000}
    elif stream:
        settings = streaming_settings(model, max_tokens=max_tokens)
    else:
        settings = model_settings(model, max_tokens=max_tokens)
    return {
        **settings, "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": design["规格补全规则"] + "\n" + REPLY_FORMAT.strip()},
            {"role": "user", "content": json.dumps(user_content, ensure_ascii=False, indent=2)},
        ],
    }


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def io_path(path):
    absolute = str(path.absolute())
    if os.name != "nt" or len(absolute) < 248 or absolute.startswith("\\\\?\\"):
        return path
    return Path("\\\\?\\UNC\\" + absolute[2:] if absolute.startswith("\\\\") else "\\\\?\\" + absolute)


def locate_saved(record: Path, label: str, digest: str) -> Path:
    """Find a saved directory under either full 64-char or short 16-char digest naming."""
    for tag in (digest, digest[:16]):
        candidate = record / f"{label}-{tag}"
        if candidate.is_dir():
            return candidate
    return record / f"{label}-{digest}"


def save_files(record, label, files, digest, *, short_threshold=245):
    full = record / f"{label}-{digest}"
    short = record / f"{label}-{digest[:16]}"
    max_file = max((len(name) for name in files), default=16) + 1
    if full.is_dir():
        destination = full
    elif short.is_dir():
        destination = short
    elif len(str(full.absolute())) + max_file >= short_threshold:
        destination = short
    else:
        destination = full
    with TemporaryDirectory(dir=record) as temp:
        staged = Path(temp) / "preview"
        staged.mkdir()
        for name, content in files.items():
            (staged / name).write_bytes(content)
        try:
            staged.rename(destination)
        except OSError:
            if destination.resolve().parent != record.resolve() or not destination.is_dir():
                raise
            if any((destination / name).resolve().parent != destination.resolve()
                   or io_path(destination / name).read_bytes() != data for name, data in files.items()):
                raise ValueError("已保存预览与本次内容不一致，请检查原记录。")
    return destination


def read_snapshot(record, template, form_name):
    files = [record / name for name in ("设计输入.json", form_name)]
    if any(path.resolve().parent != record.resolve() for path in files):
        raise ValueError("输入文件须位于所选读表记录。")
    design_file, snapshot = files
    raw = design_file.read_bytes()
    workbook = snapshot.read_bytes()
    digest = sha256(sha256(workbook).digest() + raw).hexdigest()
    if digest != record.name:
        raise ValueError("所选输入与原快照摘要不符，请核对记录。")
    design = json.loads(raw)
    fields = read_spec(workbook, template, with_rows=True)
    if [{k: v for k, v in f.items() if k != "row"} for f in fields] != design["三页规格"]:
        raise ValueError("表内字段与该次设计输入不一致，请核对读表记录和模板。")
    return design, fields


def prepare_preview(record, template, form_name, *, model=None):
    design, fields = read_snapshot(record, template, form_name)
    conflicts = locked_conflicts(fields, design["任务原文"])
    if conflicts:
        report = {"输入记录": record.name, "状态": "需集中澄清", "差异": conflicts}
        content = json_bytes(report)
        path = save_files(record, "待澄清", {"锁定值冲突.json": content}, sha256(content).hexdigest())
        for item in conflicts:
            print(f"{item['填写表位置']} {item['字段']} = {item['表内锁定原值']} {item['表内单位']}；"
                  f"{item['任务位置']}「{item['任务原文']}」。{item['需澄清']}")
        print(f"待澄清记录：{path / '锁定值冲突.json'}")
        return 2
    na_items = not_applicable_with_value(fields)
    if na_items:
        print(f"提示：检测到 {len(na_items)} 项状态为「不适用」但 D 列填有解释文字（非阻塞，不作为有效数值参数）：")
        for item in na_items:
            row_tag = f"!D{item['row']}" if "row" in item else ""
            print(
                f"  · {item['sheet']}{row_tag}「{item['field']}」= {item['value']!r}"
                "（已向模型注入口径说明：该项候选值须填 null，说明文字仅记入依据与假设）"
            )
    for notice in format_blank_state_notices(fields):
        print(notice)
    project_dir = record.parent.parent
    selected_model, selected_info = model_info(model if model is not None else project_model(project_dir))
    body = build_request(design, fields, model=selected_model, stream=True)
    if (project_dir / "执行授权" / "共享预算.json").is_file():
        prompt_bound = estimate_prompt_tokens(body["messages"])
        max_out = effective_max_output(project_dir, model=selected_model, prompt_bound=prompt_bound)
        if max_out != body["max_tokens"]:
            body = build_request(design, fields, model=selected_model, stream=True, max_tokens=max_out)
    payload = json_bytes(body)
    readable = "\n\n".join(m["content"] for m in body["messages"]).encode("utf-8")
    digest = sha256(payload).hexdigest()
    path = save_files(record, "预览", {REQUEST_FILE: payload, "设计正文.txt": readable}, digest)
    print(f"离线待发请求：{path / REQUEST_FILE}\n可读正文：{path / '设计正文.txt'}")
    print(f"使用模型：{selected_model}（{selected_info['version']}，流式，max_tokens={body['max_tokens']}）")
    print(f"输入记录：{record.name}\n请求SHA256：{digest}")
    return 0


def reviewed_request_bytes(path: Path, approved_sha256: str) -> bytes:
    """供后续获批调用的 HTTP 客户端直接用作请求体，无须重读工作簿或拼装消息。"""
    payload = path.read_bytes()
    if sha256(payload).hexdigest() != approved_sha256:
        raise ValueError("待发请求与审阅时的摘要不一致。")
    return payload
