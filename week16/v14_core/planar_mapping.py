"""Build the numerical binding for the supported fixed-nose planar vehicle."""

from decimal import Decimal, InvalidOperation
import re

if __package__:
    from .design_contract import INERTIA_BASES, STEP_COUNT_UNITS, normalize_source, parse_unit_base_and_note
    from .design_tools import NUMBER, OUTPUTS, finite
else:
    from design_contract import INERTIA_BASES, STEP_COUNT_UNITS, normalize_source, parse_unit_base_and_note
    from design_tools import NUMBER, OUTPUTS, finite


AXLES = "轮轴安装位置（可填轴距和高低差）"
AXLES_V2 = "轮轴安装位置（轴距与高低差）"
TOPOLOGY_V2 = "整车轮组与机构拓扑"
FRICTION_V2 = "轮地摩擦系数"
INERTIA = "轮组转动惯量"
GEOMETRY = "起点、平台与出口"
SPECIAL = "特殊台阶说明"
CONTROL = "驱动与控制策略"
CONTACT = "接触参数与试验数据"
CONTACT_V2 = "接触刚度、阻尼与试验数据"
INITIAL = "起步状态"
SOLVER = "指定的建模与仿真设置"
TASK = "任务原文"
LENGTH_SCALE = {"m": "1", "cm": ".01", "mm": ".001"}
MASS_SCALE = {"kg": "1", "g": ".001"}
PUNCTUATION = str.maketrans("−–—＝（），：", "---=(),:")
RECALCULATION_OUTPUTS = (
    *(kind + wheel for kind in ("contactX", "contactZ", "contactUp") for wheel in ("Front", "Rear")),
    *(kind + wheel for kind in ("penetration", "centerIntrusion", "wheelBottom")
      for wheel in ("Nose", "Front", "Rear")),
    "mechanicalEnergy", "driveWork", "dissipatedEnergy",
)
_CONFIRMED_SOURCES = {"用户给定", "AI 推算", "AI 选值"}

_SUPERSCRIPT_TRANS = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻−－", "0123456789+---")
_SCI_WITH_MANTISSA = re.compile(
    r"(?P<m>[-+]?(?:\d+(?:\.\d*)?|\.\d+))\s*[×xX*·⋅]\s*10\s*"
    r"(?:\^\s*\{?(?P<e1>[-+−－]?\d+)\}?|(?P<e2>[⁺⁻]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+))"
)
_SCI_BARE_TEN = re.compile(
    r"(?<![\d.])10\s*(?:\^\s*\{?(?P<e1>[-+−－]?\d+)\}?|(?P<e2>[⁺⁻]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+))"
)

_INERTIA_EXCLUDING_WHEELS = re.compile(r"不含轮组自转|扣除轮组自转|轮组自转(?:惯量)?另(?:按|行|外|计|算|叠加)")
_INERTIA_LOCKED = re.compile(r"轮组锁定|锁轮|含轮组自转|整体均布刚体总惯量")


class PlanarMappingError(ValueError):
    """固定轴平面映射失败，携带结构化阻断原因清单（兼容旧 except ValueError）。"""

    def __init__(self, reasons: list[dict], message: str | None = None):
        self.reasons = list(reasons)
        if message is None:
            message = "；".join(item["detail"] for item in self.reasons) or "自动映射无法满足固定轴平面组件要求。"
        super().__init__(message)


def _normalize_sci_text(text: str) -> str:
    """将 1.0×10^6、1×10^-8、10^-8、10⁶ 等科学计数法规范化为 Decimal 可解析的 e 记法；不误伤 m/s²、kg·m²。"""
    def _mantissa_repl(match: re.Match) -> str:
        exp = (match["e1"] or match["e2"]).translate(_SUPERSCRIPT_TRANS)
        return f"{match['m']}e{exp}"

    def _bare_repl(match: re.Match) -> str:
        exp = (match["e1"] or match["e2"]).translate(_SUPERSCRIPT_TRANS)
        return f"1e{exp}"

    result = _SCI_WITH_MANTISSA.sub(_mantissa_repl, text)
    result = _SCI_BARE_TEN.sub(_bare_repl, result)
    return result


def _prep_text(text: str) -> tuple[str, bool]:
    sci = _normalize_sci_text(text)
    return sci.translate(PUNCTUATION), (sci == text)


def quantity(units):
    return rf"({NUMBER})\s*({'|'.join(map(re.escape, units))})(?![A-Za-z²·/])"


def extract_planar_mapping(version, snapshot):
    """Read approved quantities (structured `入模数值参数` first, enhanced text fallback) for V13Planar."""
    candidate = version["整车候选"]
    rows = {row["字段名"]: row for row in candidate["字段清单"]}
    original = {row["field"]: row for row in snapshot["三页规格"]}
    structured = candidate.get("入模数值参数") if isinstance(candidate.get("入模数值参数"), dict) else None
    sources = {}
    numbers = {}
    reasons: list[dict] = []

    def fail(code: str, field: str | None, parameter: str | None, detail: str):
        reasons.append({"code": code, "field": field, "parameter": parameter, "detail": detail})

    def confirmed(field, *, parameter=None, record_error=True):
        row = rows.get(field)
        if not isinstance(row, dict):
            if record_error:
                fail("missing_or_unconfirmed_field", field, parameter, f"自动映射缺少已确认的规格：{field}")
            return None, None, None
        src_cat = normalize_source(row.get("来源类别"))
        value = row.get("候选值")
        if src_cat not in _CONFIRMED_SOURCES or not (isinstance(value, str) or finite(value)):
            if record_error:
                fail("missing_or_unconfirmed_field", field, parameter, f"自动映射缺少已确认的规格：{field}")
            return None, None, None
        return row, value, src_cat

    def text_value(field, *, parameter=None):
        if field == TASK:
            value = snapshot.get(TASK)
            src_cat = None
        else:
            _, value, src_cat = confirmed(field, parameter=parameter)
            if value is None:
                return None, None
        if not isinstance(value, str):
            fail("parse_error", field, parameter, f"自动映射需要带数字含义和单位的文字：{field}")
            return None, None
        return value, src_cat

    def match(field, pattern, *, parameter=None, code="parse_error", detail=None):
        text, src_cat = text_value(field, parameter=parameter)
        if text is None:
            return None, None, None
        prepped, same_len = _prep_text(text)
        hits = tuple(re.finditer(pattern, prepped))
        if len(hits) != 1:
            fail(code, field, parameter,
                 detail or f"自动映射无法唯一识别「{field}」中的指定口径，请核对字段或说明。")
            return None, None, None
        item = hits[0]
        quote = text[item.start():item.end()] if same_len else prepped[item.start():item.end()]
        return item.groups(), quote, src_cat

    def store(name, field, literal, unit, scale, quote, *, source_category=None, extra=None):
        if name in numbers:
            fail("inconsistent_value", field, name, f"自动映射发现重复量：{name}")
            return
        try:
            numbers[name] = Decimal(literal) * Decimal(scale)
        except InvalidOperation:
            fail("parse_error", field, name, f"自动映射无法将「{field}」的 {literal!r} 转为数值。")
            return
        entry = {"field": field, "literal": literal, "unit": unit, "scale": scale, "quote": quote}
        if source_category is not None and (source_category != "用户给定" or (extra and extra.get("structured"))):
            entry["source_category"] = source_category
        if extra:
            entry.update(extra)
        sources[name] = entry

    def from_structured(name, field, si_unit):
        if structured is None or name not in structured:
            return False
        raw_val = structured[name]
        if not finite(raw_val):
            fail("out_of_range", "入模数值参数", name, f"入模数值参数.{name} 须为有限数值（收到 {raw_val!r}）。")
            return True
        row = rows.get(field) if isinstance(field, str) else None
        src_cat = None
        if isinstance(row, dict):
            src_cat = normalize_source(row.get("来源类别"))
            if src_cat not in _CONFIRMED_SOURCES:
                fail("missing_or_unconfirmed_field", field, name,
                     f"字段「{field}」当前来源类别为 {src_cat!r}，未确认不能由入模数值参数直接入模。")
                return True
        store(name, field, str(raw_val), si_unit, "1", f"入模数值参数.{name}={raw_val}",
              source_category=src_cat, extra={"structured": True})
        return True

    def scalar(name, field, scales, *, si_unit=None):
        if si_unit is not None and from_structured(name, field, si_unit):
            return
        row, value, src_cat = confirmed(field, parameter=name)
        if row is None:
            return
        raw_unit = row.get("单位")
        if not isinstance(raw_unit, str):
            fail("invalid_unit", field, name, f"自动映射不支持「{field}」的单位或口径：{raw_unit!r}")
            return
        unit, _ = parse_unit_base_and_note(raw_unit)
        if not finite(value) or unit not in scales:
            fail("invalid_unit", field, name, f"自动映射不支持「{field}」的单位或口径：{unit}")
            return
        store(name, field, str(value), unit, scales[unit], str(value), source_category=src_cat)

    def measured(name, field, prefix, scales, *, si_unit=None, optional_default=None):
        if si_unit is not None and from_structured(name, field, si_unit):
            return
        text, src_cat = text_value(field, parameter=name)
        if text is None:
            return
        prepped, same_len = _prep_text(text)
        hits = tuple(re.finditer(prefix + quantity(scales), prepped))
        if len(hits) == 0 and optional_default is not None:
            default_val, default_unit, default_quote = optional_default
            store(name, field, default_val, default_unit, "1", default_quote,
                  source_category=src_cat, extra={"defaulted": True})
            return
        if len(hits) != 1:
            fail("parse_error", field, name, f"自动映射无法唯一识别「{field}」中的指定口径，请核对字段或说明。")
            return
        item = hits[0]
        literal, unit = item.groups()
        quote = text[item.start():item.end()] if same_len else prepped[item.start():item.end()]
        store(name, field, literal, unit, scales[unit], quote, source_category=src_cat)

    def shared_unit(field, prefix, names, scales, *, si_unit=None):
        if si_unit is not None and structured is not None and all(n in structured for n in names):
            for n in names:
                from_structured(n, field, si_unit)
            return
        values, quote, src_cat = match(
            field, prefix + rf"\s*({'|'.join(map(re.escape, scales))})(?![A-Za-z²·/])",
            parameter=",".join(names),
        )
        if values is None:
            return
        *literals, unit = values
        for name, value in zip(names, literals, strict=True):
            store(name, field, value, unit, scales[unit], quote, source_category=src_cat)

    axles_field = AXLES_V2 if (AXLES_V2 in rows and AXLES not in rows) else AXLES
    contact_field = CONTACT_V2 if (CONTACT_V2 in rows and CONTACT not in rows) else CONTACT
    has_v2_topology = (
        TOPOLOGY_V2 in rows
        and "小车结构说明" not in rows
        and "轮组清单与驱动分配" not in rows
    )
    has_v2_friction = FRICTION_V2 in rows

    # 1. Topology checks (fixed-nose 6-wheel planar vehicle; supports V1 dual-field & V2 merged field)
    if has_v2_topology:
        match(TOPOLOGY_V2, r"固定(?:高[置位])?鼻轮|高[置位][^。]*固定鼻轮",
              code="unsupported_topology",
              detail="构型不属于固定高置鼻轮平面车（整车轮组与机构拓扑未匹配固定鼻轮）。")
        match(
            TOPOLOGY_V2,
            r"前后主轮各一对[^。]*鼻轮一对|前后主轴各(?:有一对|两[只个])主轮[^。]*鼻轮(?:一对|两[只个])",
            code="unsupported_topology",
            detail="轮组构型不属于前后主轮各一对加鼻轮一对的三组平面等效构型。",
        )
    else:
        match("小车结构说明", r"固定(?:高[置位])?鼻轮|高[置位][^。]*固定鼻轮",
              code="unsupported_topology",
              detail="构型不属于固定高置鼻轮平面车（小车结构说明未匹配固定鼻轮）。")
        match("轮组清单与驱动分配", r"前后主轮各一对[^。]*鼻轮一对",
              code="unsupported_topology",
              detail="轮组构型不属于前后主轮各一对加鼻轮一对的三组平面等效构型。")

    # 2. Mass basis & bodyMass (confirmed design first, legacy snapshot fallback)
    mass_row, _, _ = confirmed("已知车辆质量", parameter="bodyMass", record_error=False)
    mass_text = ""
    if mass_row is not None:
        mass_text = f"{mass_row.get('单位') or ''} {mass_row.get('依据与假设') or ''}"
    snap_mass_opt = original.get("已知车辆质量", {}).get("option") or ""
    has_loaded_mass = (bool(re.search(r"(?<!不)含(?:本次)?载荷|总(?:动态)?质量", mass_text))
                       or "含本次载荷" in snap_mass_opt)
    has_empty_mass = bool(re.search(r"(?<!非)(?<!不是)(?:空车|净重)|不含(?:本次)?载荷", mass_text))
    if not has_loaded_mass or has_empty_mass:
        fail("missing_mass_basis", "已知车辆质量", "bodyMass",
             "当前等效模型的车体质量须明确为含本次载荷的整车质量。")
    scalar("bodyMass", "已知车辆质量", MASS_SCALE, si_unit="kg")

    # 3. Wheel radii, axles & wheel spin inertias (extracted before pitch inertia conversion)
    for role, field in (("Main", "主轮外径"), ("Nose", "辅助轮外径")):
        scalar("radius" + role, field,
               {unit: str(Decimal(scale) / 2) for unit, scale in LENGTH_SCALE.items()}, si_unit="m")

    point = rf"\(\s*({NUMBER})\s*,\s*({NUMBER})\s*\)"
    shared_unit(axles_field, rf"相对质心[^:。]*:\s*鼻(?:轮)?{point}[、,]\s*前主(?:轮)?{point}[、,]\s*后主(?:轮)?{point}",
                ("axleXNose", "axleZNose", "axleXFront", "axleZFront", "axleXRear", "axleZRear"),
                LENGTH_SCALE, si_unit="m")

    wheel_inertia_names = ("wheelInertiaNose", "wheelInertiaMain", "wheelInertiaRear")
    if structured is not None and "wheelInertiaNose" in structured and "wheelInertiaMain" in structured:
        from_structured("wheelInertiaNose", INERTIA, "kg·m²")
        from_structured("wheelInertiaMain", INERTIA, "kg·m²")
        if "wheelInertiaRear" in structured:
            from_structured("wheelInertiaRear", INERTIA, "kg·m²")
        elif "wheelInertiaMain" in numbers:
            main_src = sources["wheelInertiaMain"]
            store(
                "wheelInertiaRear", INERTIA, main_src["literal"], main_src["unit"], main_src["scale"],
                f"前后主轮组惯量对称，由入模数值参数.wheelInertiaMain={main_src['literal']} 补齐",
                source_category=main_src.get("source_category"),
                extra={"structured": True, "symmetric_from": "wheelInertiaMain"},
            )
    else:
        w_param = ",".join(wheel_inertia_names)
        w_row, w_val, w_src = confirmed(INERTIA, parameter=w_param)
        if w_row is not None:
            if not isinstance(w_val, str):
                fail("parse_error", INERTIA, w_param, f"自动映射需要带数字含义和单位的文字：{INERTIA}")
            else:
                w_prepped, w_same_len = _prep_text(w_val)
                raw_w_unit = w_row.get("单位") if isinstance(w_row.get("单位"), str) else ""
                raw_w_basis = w_row.get("依据与假设") if isinstance(w_row.get("依据与假设"), str) else ""
                w_unit_base, _ = parse_unit_base_and_note(raw_w_unit) if raw_w_unit else ("", "")
                w_unit_norm = w_unit_base.replace("^2", "²")
                valid_inertia_units = {"kg·m²", "kg·m²/组"}
                w_unit_ok = w_unit_norm in valid_inertia_units

                triple_hits = tuple(re.finditer(
                    rf"鼻/前主/后主组自转惯量分别为\s*({NUMBER})[、,]\s*({NUMBER})[、,]\s*({NUMBER})\s*(kg·m²(?:/组)?)(?![A-Za-z²·/])",
                    w_prepped,
                ))
                if len(triple_hits) == 1:
                    item = triple_hits[0]
                    quote = w_val[item.start():item.end()] if w_same_len else w_prepped[item.start():item.end()]
                    u = item.group(4)
                    for name, lit in zip(wheel_inertia_names, item.groups()[:3], strict=True):
                        store(name, INERTIA, lit, u, "1", quote, source_category=w_src)
                else:
                    unit_suffix = r"(?:\s*([A-Za-z·²^]+(?:/(?:[A-Za-z·²^]+|[\u4e00-\u9fff]))?|/[\u4e00-\u9fff]))?"
                    main_hits = tuple(re.finditer(
                        rf"(?:(?:前后|前/后)|(?<![前后]))主轮(?:组)?\s*(?:自转惯量)?\s*(?:各|分别为|[=:为约])?\s*({NUMBER})(?![.\d]){unit_suffix}",
                        w_prepped,
                    ))
                    nose_hits = tuple(re.finditer(
                        rf"鼻轮(?:组)?\s*(?:自转惯量)?\s*(?:[=:为约])?\s*({NUMBER})(?![.\d]){unit_suffix}",
                        w_prepped,
                    ))

                    def _resolve_inertia_unit(hit: re.Match) -> str | None:
                        inline_u = hit.group(2)
                        if inline_u:
                            norm_u = inline_u.replace("^2", "²")
                            return norm_u if norm_u in valid_inertia_units else None
                        return w_unit_norm if w_unit_ok else None

                    if len(main_hits) == 1 and len(nose_hits) == 1:
                        main_u = _resolve_inertia_unit(main_hits[0])
                        nose_u = _resolve_inertia_unit(nose_hits[0])
                        if main_u is not None and nose_u is not None:
                            n_item, m_item = nose_hits[0], main_hits[0]
                            n_quote = w_val[n_item.start():n_item.end()] if w_same_len else w_prepped[n_item.start():n_item.end()]
                            m_quote = w_val[m_item.start():m_item.end()] if w_same_len else w_prepped[m_item.start():m_item.end()]
                            store("wheelInertiaNose", INERTIA, n_item.group(1), nose_u, "1", n_quote, source_category=w_src)
                            store("wheelInertiaMain", INERTIA, m_item.group(1), main_u, "1", m_quote, source_category=w_src)
                            store("wheelInertiaRear", INERTIA, m_item.group(1), main_u, "1", m_quote,
                                  source_category=w_src, extra={"symmetric_from": "wheelInertiaMain"})
                        else:
                            fail("parse_error", INERTIA, w_param,
                                 "自动映射无法确认「轮组转动惯量」的单位为 kg·m² 或 kg·m²/组，请核对字段单位或入模数值参数。")
                    else:
                        fail("parse_error", INERTIA, w_param,
                             "自动映射无法唯一识别「轮组转动惯量」中鼻轮与主轮组的自转惯量数值，请核对字段或入模数值参数。")

                combined_w = " ".join(part for part in (w_val, raw_w_unit, raw_w_basis) if part)
                comb_prepped, _ = _prep_text(combined_w)
                if not re.search(r"每组含左右轮|(?<!不)含左右轮|每对相加", comb_prepped):
                    fail("parse_error", INERTIA, w_param,
                         "自动映射无法确认「轮组转动惯量」为每组含左右轮（每对相加）口径，请在字段、单位或依据中明确标明。")

    # 4. Pitch inertia with explicit dual physical basis ("轮组锁定" vs "不含轮组自转")
    inertia_row, inertia_val, inertia_src = confirmed("整车俯仰转动惯量", parameter="lockedPitchInertia", record_error=False)
    inertia_text = f"{inertia_row.get('单位') or ''} {inertia_row.get('依据与假设') or ''}" if inertia_row else ""
    snap_inertia_src = original.get("整车俯仰转动惯量", {}).get("source") or ""

    inertia_basis = None
    if structured is not None and "俯仰惯量口径" in structured:
        raw_basis = structured["俯仰惯量口径"]
        if raw_basis in INERTIA_BASES:
            inertia_basis = raw_basis
        else:
            fail("missing_inertia_basis", "入模数值参数", "lockedPitchInertia",
                 f"入模数值参数.俯仰惯量口径无效（收到 {raw_basis!r}，须为「轮组锁定」或「不含轮组自转」）。")
    else:
        if _INERTIA_EXCLUDING_WHEELS.search(inertia_text):
            inertia_basis = "不含轮组自转"
        elif _INERTIA_LOCKED.search(inertia_text) or "轮组锁定" in snap_inertia_src:
            inertia_basis = "轮组锁定"
        else:
            fail("missing_inertia_basis", "整车俯仰转动惯量", "lockedPitchInertia",
                 "当前等效模型需要明确整车俯仰转动惯量物理口径（「轮组锁定」或「不含轮组自转」/「轮组自转另按D11叠加」），拒绝猜测。")

    def _store_pitch_inertia(raw_iy: Decimal, literal_str: str, src_cat: str | None, *, from_struct: bool, already_locked: bool):
        if inertia_basis == "轮组锁定" or already_locked:
            extra = {}
            if from_struct:
                extra["structured"] = True
                extra["inertia_basis"] = inertia_basis or "轮组锁定"
            elif src_cat != "用户给定":
                extra["inertia_basis"] = "轮组锁定"
            quote = f"入模数值参数.lockedPitchInertia={literal_str}" if from_struct else literal_str
            store("lockedPitchInertia", "整车俯仰转动惯量", literal_str, "kg·m²", "1", quote,
                  source_category=src_cat, extra=extra or None)
        elif inertia_basis == "不含轮组自转":
            if "wheelInertiaNose" not in numbers or "wheelInertiaMain" not in numbers:
                fail("missing_or_unconfirmed_field", INERTIA, "lockedPitchInertia",
                     "整车俯仰转动惯量口径为「不含轮组自转」，但缺少轮组自转惯量，无法换算 lockedPitchInertia。")
                return
            w_nose = numbers["wheelInertiaNose"]
            w_main = numbers["wheelInertiaMain"]
            converted = raw_iy + w_nose + Decimal(2) * w_main
            extra = {
                "inertia_basis": "不含轮组自转",
                "converted_literal": str(converted),
                "formula": "lockedPitchInertia = I_y + wheelInertiaNose + 2*wheelInertiaMain",
            }
            if from_struct:
                extra["structured"] = True
            quote = f"{raw_iy} + {w_nose} + 2*{w_main} = {converted}"
            store("lockedPitchInertia", "整车俯仰转动惯量", str(converted), "kg·m²", "1", quote,
                  source_category=src_cat, extra=extra)
            sources["lockedPitchInertia"]["literal"] = literal_str

    if inertia_basis is not None:
        if structured is not None and ("lockedPitchInertia" in structured or "pitchInertia" in structured):
            if "lockedPitchInertia" in structured:
                raw_val = structured["lockedPitchInertia"]
                if not finite(raw_val):
                    fail("out_of_range", "入模数值参数", "lockedPitchInertia",
                         f"入模数值参数.lockedPitchInertia 须为有限数值（收到 {raw_val!r}）。")
                else:
                    dec_val = Decimal(str(raw_val))
                    already_locked = (inertia_basis == "轮组锁定")
                    if inertia_basis == "不含轮组自转":
                        if "pitchInertia" in structured:
                            already_locked = True
                        elif (finite(inertia_val) and "wheelInertiaNose" in numbers and "wheelInertiaMain" in numbers):
                            expected_conv = Decimal(str(inertia_val)) + numbers["wheelInertiaNose"] + Decimal(2) * numbers["wheelInertiaMain"]
                            if abs(dec_val - expected_conv) <= Decimal("1e-9"):
                                already_locked = True
                    _store_pitch_inertia(dec_val, str(raw_val), inertia_src, from_struct=True, already_locked=already_locked)
            else:
                raw_val = structured["pitchInertia"]
                if not finite(raw_val):
                    fail("out_of_range", "入模数值参数", "lockedPitchInertia",
                         f"入模数值参数.pitchInertia 须为有限数值（收到 {raw_val!r}）。")
                else:
                    _store_pitch_inertia(Decimal(str(raw_val)), str(raw_val), inertia_src,
                                         from_struct=True, already_locked=(inertia_basis == "轮组锁定"))
        else:
            row, value, src_cat = confirmed("整车俯仰转动惯量", parameter="lockedPitchInertia")
            if row is not None:
                raw_unit = row.get("单位")
                unit, _ = parse_unit_base_and_note(raw_unit) if isinstance(raw_unit, str) else ("", "")
                if not finite(value) or unit != "kg·m²":
                    fail("invalid_unit", "整车俯仰转动惯量", "lockedPitchInertia",
                         f"自动映射不支持「整车俯仰转动惯量」的单位或口径：{unit}")
                else:
                    _store_pitch_inertia(Decimal(str(value)), str(value), src_cat,
                                         from_struct=False, already_locked=(inertia_basis == "轮组锁定"))

    # 5. Drive torques
    scalar("torqueLimitMain", "主驱动额定扭矩", {"N·m/轮": "2", "N·m/组": "1"}, si_unit="N·m/组")
    if not from_structured("torqueLimitNose", "辅助驱动额定扭矩", "N·m/组"):
        nose_row, nose_val, nose_src = confirmed("辅助驱动额定扭矩", parameter="torqueLimitNose")
        if nose_row is not None:
            if finite(nose_val):
                raw_unit = nose_row.get("单位")
                unit, _ = parse_unit_base_and_note(raw_unit) if isinstance(raw_unit, str) else ("", "")
                nose_scales = {"N·m/轮": "2", "N·m/组": "1"}
                if unit not in nose_scales:
                    fail("invalid_unit", "辅助驱动额定扭矩", "torqueLimitNose",
                         f"自动映射不支持「辅助驱动额定扭矩」的单位或口径：{unit}")
                else:
                    store("torqueLimitNose", "辅助驱动额定扭矩", str(nose_val), unit,
                          nose_scales[unit], str(nose_val), source_category=nose_src)
            else:
                measured("torqueLimitNose", "辅助驱动额定扭矩", "", {"N·m/组": "1"})
                if isinstance(nose_val, str) and "/轮" in nose_val:
                    measured("torqueNosePerWheel", "辅助驱动额定扭矩", "", {"N·m/轮": "1"})
                    if ("torqueNosePerWheel" in numbers and "torqueLimitNose" in numbers
                            and 2 * numbers["torqueNosePerWheel"] != numbers["torqueLimitNose"]):
                        fail("inconsistent_value", "辅助驱动额定扭矩", "torqueLimitNose",
                             "辅助驱动单轮与整组扭矩不一致。")

    # 6. Control targets
    measured("speedTarget", CONTROL, r"目标(?:速度)?\s*", {"m/s": "1"}, si_unit="m/s")
    measured("speedScale", CONTROL, r"误差尺度\s*", {"m/s": "1"}, si_unit="m/s")

    # 7. Contact parameters (supports V1 merged CONTACT and V2 split 轮地摩擦系数 + 接触刚度、阻尼与试验数据)
    measured("contactK", contact_field, r"法向(?:等效|接触)?刚度\s*(?:[=:为约]\s*)?",
             {"kN/m": "1000", "N/m": "1"}, si_unit="N/m")
    measured("contactC", contact_field, r"(?:法向)?(?:接触|等效)?阻尼\s*(?:[=:为约]\s*)?",
             {"N·s/m": "1", "kN·s/m": "1000"}, si_unit="N·s/m")

    def _parse_friction_text(field_name: str, f_text: str, f_src: str | None, *, allow_bare: bool = False):
        prepped, same_len = _prep_text(f_text)
        if allow_bare:
            bare = re.fullmatch(rf"\s*({NUMBER})\s*(?:无量纲)?\s*", prepped)
            if bare is not None:
                store("frictionMu", field_name, bare.group(1), "1", "1", f_text.strip(), source_category=f_src)
                return
        dual_slash = tuple(re.finditer(rf"静/动摩擦系数\s*(?:[=:为约]\s*)?({NUMBER})\s*/\s*({NUMBER})(?![.\d])", prepped))
        dyn_hits = tuple(re.finditer(rf"(?:动摩擦(?:系数)?|(?:μ|[Mm][Uu])_?d\s*=\s*)\s*(?:[=:为约]\s*)?({NUMBER})(?![.\d])", prepped))
        stat_hits = tuple(re.finditer(rf"(?:静摩擦(?:系数)?|(?:μ|[Mm][Uu])_?s\s*=\s*)\s*(?:[=:为约]\s*)?({NUMBER})(?![.\d])", prepped))
        if len(dual_slash) == 1:
            item = dual_slash[0]
            quote = f_text[item.start():item.end()] if same_len else prepped[item.start():item.end()]
            store("frictionMu", field_name, item.group(2), "1", "1", quote,
                  source_category=f_src, extra={"note": "静/动摩擦双值并存，取动摩擦系数"})
        elif len(dyn_hits) == 1 and len(stat_hits) >= 1:
            item = dyn_hits[0]
            quote = f_text[item.start():item.end()] if same_len else prepped[item.start():item.end()]
            store("frictionMu", field_name, item.group(1), "1", "1", quote,
                  source_category=f_src, extra={"note": "静/动摩擦双值并存，取动摩擦系数"})
        else:
            hits = tuple(re.finditer(
                rf"(?:(?:动|静|静/动)?摩擦系数\s*(?:[=:为约]\s*)?|(?:μ|[Mm][Uu])\s*=\s*)({NUMBER})(?![.\d])",
                prepped,
            ))
            if len(hits) != 1:
                fail("parse_error", field_name, "frictionMu",
                     f"自动映射无法唯一识别「{field_name}」中的指定口径，请核对字段或说明。")
            else:
                item = hits[0]
                quote = f_text[item.start():item.end()] if same_len else prepped[item.start():item.end()]
                store("frictionMu", field_name, item.group(1), "1", "1", quote, source_category=f_src)

    friction_field = FRICTION_V2 if has_v2_friction else contact_field
    if not from_structured("frictionMu", friction_field, "1"):
        if has_v2_friction:
            f_row, f_val, f_src = confirmed(FRICTION_V2, parameter="frictionMu")
            if f_row is not None:
                if finite(f_val):
                    raw_unit = f_row.get("单位")
                    unit, _ = parse_unit_base_and_note(raw_unit) if isinstance(raw_unit, str) else ("", "")
                    if unit not in {"无量纲", "1", ""}:
                        fail("invalid_unit", FRICTION_V2, "frictionMu",
                             f"自动映射不支持「{FRICTION_V2}」的单位或口径：{unit}")
                    else:
                        store("frictionMu", FRICTION_V2, str(f_val), unit or "1", "1", str(f_val), source_category=f_src)
                elif isinstance(f_val, str):
                    _parse_friction_text(FRICTION_V2, f_val, f_src, allow_bare=True)
                else:
                    fail("parse_error", FRICTION_V2, "frictionMu",
                         f"自动映射无法识别「{FRICTION_V2}」的取值类型：{f_val!r}")
        else:
            contact_text, contact_src = text_value(contact_field, parameter="frictionMu")
            if contact_text is not None:
                _parse_friction_text(contact_field, contact_text, contact_src, allow_bare=False)

    measured("slipScale", contact_field, r"(?:小)?滑移(?:过渡)?尺度\s*(?:[=:为约]\s*)?",
             {"m/s": "1", "mm/s": ".001"}, si_unit="m/s",
             optional_default=("0.01", "m/s", "未显式指定滑移平滑尺度，默认 0.01 m/s（V13Planar.mo:321）"))

    # 8. Initial state
    initial_location = r"质心初始\s*x\s*=\s*"
    measured("initialBodyX", INITIAL, initial_location, LENGTH_SCALE, si_unit="m")
    measured("initialBodyZ", INITIAL, initial_location + rf"{NUMBER}\s*(?:mm|cm|m)\s*[、,]\s*z\s*=\s*",
             LENGTH_SCALE, si_unit="m")
    match(INITIAL, r"俯仰角、整车水平/竖直速度、俯仰角速度和环向轮速均为\s*0(?![.\d])", parameter="initialState")

    # 9. Stair geometry & task anchors
    scalar("stepCount", "连续台阶数", dict.fromkeys(STEP_COUNT_UNITS, "1"), si_unit="级")
    scalar("stepRise", "台阶高度", LENGTH_SCALE, si_unit="m")
    scalar("stepRun", "踏步深度", LENGTH_SCALE, si_unit="m")
    count = numbers.get("stepCount")
    if count is not None:
        if count != int(count) or not 3 <= count <= 10000:
            fail("out_of_range", "连续台阶数", "stepCount", "自动映射只支持至少三级的等高常规阶加两个尾阶。")
        else:
            c_int = int(count)
            shared_unit(SPECIAL, rf"上行第{c_int-1}[、,]\s*{c_int}级高\s*({NUMBER})[、,]\s*({NUMBER})",
                        ("lastRise19", "lastRise20"), LENGTH_SCALE, si_unit="m")
            shared_unit(SPECIAL, rf"进入该级竖面的水平间距分别为\s*({NUMBER})[、,]\s*({NUMBER})",
                        ("gap19", "gap20"), LENGTH_SCALE, si_unit="m")
            match(SPECIAL, r"下行按几何镜像", parameter="stairMirror")
            match(TASK, rf"正向上\s*{c_int}级[^。]*车头朝前下\s*{c_int}级", parameter="taskDirection")

    for name, prefix in {
        "firstRiserX": r"上行首级\s*x\s*=\s*", "lastRiserX": r"上行末级\s*x\s*=\s*",
        "topLanding": r"顶部平台\s*", "downEntryX": r"下行入口\s*x\s*=\s*",
        "lastDownRiserX": r"末级竖面\s*x\s*=\s*", "downExitBaseline": r"出口基准\s*x\s*=\s*",
        "stairTop": r"总高\s*", "lastUpTread": r"末级踏面\s*",
    }.items():
        si = "m" if name in {"firstRiserX", "lastRiserX", "topLanding", "downEntryX"} else None
        measured(name, GEOMETRY, prefix, LENGTH_SCALE, si_unit=si)

    measured("upExitX", TASK, rf"上行末级竖面后\s*{NUMBER}\s*(?:mm|cm|m)\s*\(x\s*=\s*", LENGTH_SCALE, si_unit="m")
    measured("downExitX", TASK, rf"下楼出口基准后\s*{NUMBER}\s*(?:mm|cm|m)\s*\(x\s*=\s*", LENGTH_SCALE, si_unit="m")
    measured("upExitMargin", TASK, r"上行末级竖面后\s*", LENGTH_SCALE)
    measured("downExitMargin", TASK, r"下楼出口基准后\s*", LENGTH_SCALE)
    measured("taskDownEntryX", TASK, r"依序沿\+x越过\s*x\s*=\s*", LENGTH_SCALE)

    # 10. Solver, gravity, and explicit-default body/pitch damping
    measured("gravity", SOLVER, r"(?:\bg\s*=\s*|重力(?:加速度)?\s*(?:[=:为约]\s*)?(?:g\s*=\s*)?)",
             {"m/s²": "1", "m/s^2": "1", "m/s2": "1"}, si_unit="m/s²")
    measured("bodyDamping", SOLVER, r"整车水平(?:粘性)?阻尼\s*(?:[=:为约]\s*)?", {"N·s/m": "1"},
             si_unit="N·s/m",
             optional_default=("0", "N·s/m", "未指定附加车身水平粘性阻尼，默认 0.0 N·s/m（V13Planar.mo:323）"))
    measured("pitchDamping", SOLVER, r"俯仰(?:粘性)?阻尼\s*(?:[=:为约]\s*)?", {"N·m·s/rad": "1"},
             si_unit="N·m·s/rad",
             optional_default=("0", "N·m·s/rad", "未指定附加车身俯仰粘性阻尼，默认 0.0 N·m·s/rad（V13Planar.mo:324）"))
    measured("stop_time_s", SOLVER, r"观察窗\s*0\s*-\s*", {"s": "1"}, si_unit="s")
    measured("output_interval_s", SOLVER, r"(?:输出|采样)间隔\s*(?:[=:为约]\s*)?", {"s": "1", "ms": ".001"}, si_unit="s")
    measured("max_step_s", SOLVER, r"最大(?:内部|积分)?步长\s*(?:[=:为约]\s*)?", {"s": "1", "ms": ".001"}, si_unit="s")
    if not from_structured("tolerance", SOLVER, "1"):
        solver_text, solver_src = text_value(SOLVER, parameter="tolerance")
        if solver_text is not None:
            prepped, same_len = _prep_text(solver_text)
            rel_hits = tuple(re.finditer(rf"相对容差\s*(?:[=:为约]\s*)?({NUMBER})(?![.\d])", prepped))
            if len(rel_hits) == 1:
                item = rel_hits[0]
                quote = solver_text[item.start():item.end()] if same_len else prepped[item.start():item.end()]
                store("tolerance", SOLVER, item.group(1), "1", "1", quote, source_category=solver_src)
            else:
                tol_hits = tuple(re.finditer(rf"(?<!绝对)容差\s*(?:[=:为约]\s*)?({NUMBER})(?![.\d])", prepped))
                if len(tol_hits) != 1:
                    fail("parse_error", SOLVER, "tolerance",
                         f"自动映射无法唯一识别「{SOLVER}」中的指定口径，请核对字段或说明。")
                else:
                    item = tol_hits[0]
                    quote = solver_text[item.start():item.end()] if same_len else prepped[item.start():item.end()]
                    store("tolerance", SOLVER, item.group(1), "1", "1", quote, source_category=solver_src)

    solver_ok = False
    if structured is not None and isinstance(structured.get("求解器"), str):
        if re.search(r"(?:\b[Dd][Aa][Ss][Ss][Ll]\b|变步长隐式(?:求解器|积分|DAE))", structured["求解器"]):
            solver_ok = True
        else:
            fail("unsupported_solver", "入模数值参数", "solver",
                 f"入模数值参数.求解器不受支持（收到 {structured['求解器']!r}，须为 DASSL 或变步长隐式求解器）。")
            solver_ok = True
    if not solver_ok:
        match(SOLVER, r"(?:\b[Dd][Aa][Ss][Ss][Ll]\b|变步长隐式(?:求解器|积分|DAE))", parameter="solver")

    # 11. Task window & numerical trustworthiness thresholds
    measured("taskStop", TASK, r"0\s*-\s*", {"s": "1"})
    measured("taskIntrusion", TASK, r"距离容差\s*", {"m": "1"})
    vals, quote, _ = match(TASK, rf"对应轮半径不大于\s*({NUMBER})(?![.\d])", parameter="taskCompression")
    if vals is not None:
        store("taskCompression", TASK, vals[0], "1", "1", quote)
    vals, quote, _ = match(TASK, rf"累计耗散能\)\s*不大于\s*({NUMBER})(?![.\d])", parameter="taskEnergy")
    if vals is not None:
        store("taskEnergy", TASK, vals[0], "1", "1", quote)
    vals, quote, _ = match(TASK, rf"顶面减\s*({NUMBER})倍轮半径", parameter="taskSupportTolerance")
    if vals is not None:
        store("taskSupportTolerance", TASK, vals[0], "1", "1", quote)

    # Phase 2: Consistency & physical range checks (run whenever prerequisites were extracted)
    p = numbers
    positive = ("bodyMass", "lockedPitchInertia", "radiusNose", "radiusMain", "wheelInertiaNose",
                "wheelInertiaMain", "torqueLimitMain", "torqueLimitNose", "contactK", "speedTarget",
                "speedScale", "slipScale", "gravity", "stepRun", "stepRise", "lastRise19", "lastRise20",
                "gap19", "gap20", "topLanding", "upExitMargin", "downExitMargin", "stop_time_s")
    nonnegative = ("contactC", "frictionMu", "initialBodyZ", "bodyDamping", "pitchDamping")
    bad_pos = [name for name in positive if name in p and p[name] <= 0]
    bad_nonneg = [name for name in nonnegative if name in p and p[name] < 0]
    if bad_pos or bad_nonneg:
        fail("out_of_range", None, ",".join(bad_pos + bad_nonneg),
             "已确认的质量、几何、接触、驱动或观察设置超出适配范围。")

    geom_keys = ("stepCount", "stepRun", "stepRise", "lastRise19", "lastRise20", "gap19", "gap20",
                 "firstRiserX", "lastRiserX", "topLanding", "downEntryX", "lastDownRiserX",
                 "downExitBaseline", "stairTop", "lastUpTread", "upExitX", "downExitX",
                 "upExitMargin", "downExitMargin", "taskDownEntryX")
    if all(k in p for k in geom_keys):
        length = (p["stepCount"] - 3) * p["stepRun"] + p["gap19"] + p["gap20"]
        rise = (p["stepCount"] - 2) * p["stepRise"] + p["lastRise19"] + p["lastRise20"]
        if not (
            p["lastRiserX"] == p["firstRiserX"] + length and
            p["downEntryX"] == p["lastRiserX"] + p["lastUpTread"] + p["topLanding"] == p["taskDownEntryX"] and
            p["lastUpTread"] == p["stepRun"] and p["stairTop"] == rise and
            p["lastDownRiserX"] == p["downEntryX"] + length and
            p["downExitBaseline"] == p["lastDownRiserX"] + p["stepRun"] and
            p["upExitX"] == p["lastRiserX"] + p["upExitMargin"] and
            p["downExitX"] == p["downExitBaseline"] + p["downExitMargin"]
        ):
            fail("inconsistent_value", GEOMETRY, "stairGeometry",
                 "自动映射发现常规阶、尾阶、平台与任务进出线有冲突。")

    axle_keys = ("axleXNose", "axleXFront", "axleXRear", "axleZNose", "axleZFront", "axleZRear",
                 "initialBodyX", "wheelInertiaMain", "wheelInertiaRear")
    if all(k in p for k in axle_keys):
        if not (
            p["axleXNose"] > p["axleXFront"] > p["axleXRear"] and p["axleZNose"] > 0 and
            p["axleZFront"] == p["axleZRear"] == p["initialBodyX"] == 0 and
            p["wheelInertiaMain"] == p["wheelInertiaRear"]
        ):
            fail("inconsistent_value", axles_field, "axleLayout",
                 "当前固定鼻轮适配器需要等高主轮轴、同主轮组惯量和从 x=0 起步。")

    if ("lockedPitchInertia" in p and "wheelInertiaNose" in p and "wheelInertiaMain" in p
            and p["lockedPitchInertia"] <= p["wheelInertiaNose"] + Decimal(2) * p["wheelInertiaMain"]):
        fail("out_of_range", "整车俯仰转动惯量", "lockedPitchInertia",
             "锁轮整车俯仰惯量须大于三组轮组自转惯量之和（V13Planar.mo:370）。")

    trust_keys = ("taskIntrusion", "taskCompression", "taskEnergy", "taskSupportTolerance")
    if all(k in p for k in trust_keys):
        if (p["taskIntrusion"], p["taskCompression"], p["taskEnergy"], p["taskSupportTolerance"]) != tuple(
            map(Decimal, ("1e-7", ".20", ".01", ".20"))
        ):
            fail("inconsistent_value", TASK, "trustThresholds",
                 "任务可信度阈值与当前轨迹判读器的固定阈值不一致。")

    keys = ("stop_time_s", "output_interval_s", "max_step_s", "tolerance")
    intervals = None
    if all(k in p for k in (*keys, "taskStop")):
        if p["stop_time_s"] != p["taskStop"] or not 0 < p["max_step_s"] <= p["output_interval_s"] or p["tolerance"] <= 0:
            fail("inconsistent_value", SOLVER, "solverSettings",
                 "任务观察窗与指定求解设置不一致，或求解步长及容差无效。")
        elif p["output_interval_s"] > 0:
            intervals = p["stop_time_s"] / p["output_interval_s"]
            if not 2 <= intervals == int(intervals):
                fail("out_of_range", SOLVER, "intervals", "观察窗须恰含整数个输出区间。")

    if reasons:
        raise PlanarMappingError(reasons)

    supporting_keys = {
        "initialBodyX", "axleZFront", "axleZRear", "wheelInertiaRear", "lastDownRiserX", "lastUpTread", "torqueNosePerWheel",
        "downExitBaseline", "stairTop", "upExitMargin", "downExitMargin", "taskDownEntryX",
        "taskStop", "taskSupportTolerance", "taskIntrusion", "taskCompression", "taskEnergy", *keys,
    }
    parameters = {name: int(value) if name == "stepCount" else float(value)
                  for name, value in numbers.items() if name not in supporting_keys}
    if not all(finite(value) for value in parameters.values()):
        raise PlanarMappingError([{
            "code": "out_of_range", "field": None, "parameter": None,
            "detail": "自动映射需要可表示为有限 SI 数的参数。",
        }])
    return {
        "parameters": parameters, "source": sources,
        "settings": {key: float(p[key]) for key in keys} | {"intervals": int(intervals)},
        "outputs": [*OUTPUTS, *RECALCULATION_OUTPUTS], "optional_outputs": [],
        "model_notes": (
            "固定鼻轮、前主轮、后主轮组成三个左右等效驱动组；全部持续正向，控制采用指定绝对轮缘速度反馈。"
            "平地 z=0；车体 x 初值、俯仰角、车体线速度、俯仰角速度及各轮自转速度初值皆为零。"
            "轴位相对质心，主轮轴 z=0。lockedPitchInertia 为锁轮整车惯量，在含独立自转的展开式中扣除三组自转惯量以免重复。"
            "lastRise19/20、gap19/20 分别表示本次倒数第二/最后一级。"
            "x/zBody 和各 x/zNose/Front/Rear 分别为同一世界坐标中的质心和轮心。wheelBottom 为轮心 z 减对应半径。"
            "逐级支撑复算使用同一有效接触的 contactX/Z（世界坐标）、contactUp（法向力的向上分量，N）、"
            "normal（法力大小，N）。存在新踏面/外凸角正向支撑时输出对应接触，topSupport 给向上支撑力，"
            "supportStep 报该上行级号，无上行支撑时为 0。penetration 为各轮压入量，centerIntrusion 为各轮心入实体深度，均为 m。"
            "mechanicalEnergy 为包括势能、动能及接触弹性能的总机械能，driveWork 为实际驱动作用与反作用的累计净功，"
            "dissipatedEnergy 为摩擦与阻尼等实际耗散的累计能量，均为 J，供逐采样复算能量残差。"
        ),
    }
