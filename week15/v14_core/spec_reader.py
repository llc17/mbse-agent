"""Read the three input sheets of the Week14 specification workbook."""

from contextlib import contextmanager
from io import BytesIO
from math import isfinite
from pathlib import Path
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException


_ROOT = Path(__file__).resolve().parent.parent
TEMPLATE_V1 = _ROOT / "outputs" / "正式规格表" / "爬楼小车规格表.xlsx"
TEMPLATE_V2 = _ROOT / "outputs" / "正式规格表" / "爬楼小车规格表-V2.xlsx"
TEMPLATE = TEMPLATE_V2

# 历史 V1（46 格）冻结字段口径：仅用于只读兼容已存档的历史 V1 项目，不再提供 V1 空白建项模板。
_BUILTIN_V1_SPEC: dict[str, dict[str, dict[str, str]]] = {
    "任务与整车": {
        "任务说明与完成条件": {"unit": "文字", "requirement": "必填 · 任务"},
        "完成时限或速度要求": {"unit": "s 或 m/s", "requirement": "选填 · 任务"},
        "连续台阶数": {"unit": "级", "requirement": "必填 · 楼梯"},
        "台阶高度": {"unit": "mm", "requirement": "必填 · 楼梯"},
        "踏步深度": {"unit": "mm", "requirement": "必填 · 楼梯"},
        "特殊台阶说明": {"unit": "文字", "requirement": "适用时必填 · 楼梯 · 有例外"},
        "起点、平台与出口": {"unit": "文字", "requirement": "选填 · 楼梯 · 按路线"},
        "小车结构说明": {"unit": "文字", "requirement": "必填 · 结构"},
        "整车总长": {"unit": "mm", "requirement": "必填 · 关键尺寸"},
        "整车总宽": {"unit": "mm", "requirement": "必填 · 关键尺寸"},
        "车身尺寸与安装限制": {"unit": "mm 或文字", "requirement": "选填 · 默认由 AI 拟定"},
        "已知车辆质量": {"unit": "kg · 请选择", "requirement": "必填 · 质量 · 已知或估算"},
        "任务载荷质量": {"unit": "kg", "requirement": "必填 · 质量 · 有载或空载"},
        "部件质量明细": {"unit": "kg 或文字", "requirement": "适用时必填 · 质量 · 按需"},
        "载荷安装位置": {"unit": "mm 或文字", "requirement": "选填 · 质量 · 可覆盖默认"},
        "整车质心位置": {"unit": "mm · 均布草案", "requirement": "选填 · 质量 · 可用均布草案"},
        "整车俯仰转动惯量": {"unit": "kg·m²", "requirement": "选填 · 质量 · 有数据时填"},
    },
    "轮组与机构": {
        "轮组清单与驱动分配": {"unit": "文字 · 轮距估算可选", "requirement": "必填 · 有车轮"},
        "主轮外径": {"unit": "mm", "requirement": "必填 · 有主轮"},
        "辅助轮外径": {"unit": "mm", "requirement": "适用时必填 · 有辅助轮"},
        "轮轴安装位置（可填轴距和高低差）": {"unit": "mm 或文字", "requirement": "选填 · 默认由 AI 拟定"},
        "轮组转动惯量": {"unit": "kg·m²", "requirement": "选填 · 默认由 AI 估算"},
        "车轮差异或额外车轮": {"unit": "文本", "requirement": "适用时必填 · 有差异或漏列车轮时填"},
        "主驱动额定扭矩": {"unit": "N·m/轮", "requirement": "必填 · 每个主驱动轮"},
        "辅助驱动额定扭矩": {"unit": "N·m", "requirement": "适用时必填 · 辅助驱动"},
        "峰值扭矩与允许时长": {"unit": "N·m / s", "requirement": "选填 · 需短时过载时由 AI 拟定"},
        "减速比与传动效率": {"unit": "比值 / %", "requirement": "选填 · 需折算时由 AI 补全"},
        "轮端转速与扭矩曲线": {"unit": "rpm / N·m", "requirement": "选填 · 用户资料优先"},
        "制动与驻车保持能力": {"unit": "N·m 或文字", "requirement": "选填 · 有制动任务时由 AI 估算"},
        "前主轮轮距": {"unit": "mm", "requirement": "选填 · 默认由 AI 拟定"},
        "后主轮轮距": {"unit": "mm", "requirement": "选填 · 默认由 AI 拟定"},
        "安装空间与间隙": {"unit": "mm 或文字", "requirement": "选填 · 要求优先 · 其余由 AI 拟定"},
        "摆臂安装位置与臂长": {"unit": "mm 或文字", "requirement": "适用时必填 · 有摆臂，由用户填"},
        "摆臂起始姿态与工作摆角": {"unit": "° 或文字", "requirement": "选填 · 有摆臂，角度可待定"},
        "摆臂驱动扭矩与速度": {"unit": "N·m / rad/s", "requirement": "适用时必填 · 摆臂有独立驱动时填"},
        "伸缩长度与行程": {"unit": "mm", "requirement": "适用时必填 · 有伸缩机构时填"},
        "伸缩驱动推力与速度": {"unit": "N / mm/s / W", "requirement": "适用时必填 · 伸缩有独立驱动时填"},
    },
    "控制与验证": {
        "驱动与控制策略": {"unit": "文字", "requirement": "必填 · 行驶控制"},
        "机构动作时序与切换": {"unit": "文字", "requirement": "适用时必填 · 有主动机构时填"},
        "轮胎与楼梯接触表面": {"unit": "文字", "requirement": "必填 · 接触条件"},
        "接触参数与试验数据": {"unit": "按参数注明单位", "requirement": "选填 · 默认由 AI 估算"},
        "起步状态": {"unit": "文字", "requirement": "必填 · 由用户指明"},
        "车辆遇到什么情况必须停车": {"unit": "文字", "requirement": "选填 · 有明确要求时填"},
        "附加验收或记录要求": {"unit": "文字", "requirement": "选填 · 有额外要求时填"},
        "能耗、供电与热限制": {"unit": "文字", "requirement": "适用时必填 · 任务涉及能耗、供电或温升时填"},
        "指定的建模与仿真设置": {"unit": "文字", "requirement": "选填 · 有指定值或已有配置时填"},
    },
}

_SHEETS = {
    "任务与整车": (17, "分组与适用条件", "单位 / 填写选项"),
    "轮组与机构": (20, "适用条件", "单位 / 填写选项"),
    "控制与验证": (9, "适用条件", "填写单位"),
}
_SCHEMA_COUNTS = {
    "v1": {"任务与整车": 17, "轮组与机构": 20, "控制与验证": 9},
    "v2": {"任务与整车": 13, "轮组与机构": 13, "控制与验证": 8},
}
_EXPECTED_SHEETS = {*_SHEETS, "方案核对"}
_WORKBOOK_NS = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
_HEADER_ROW = 6
_HEADERS = {
    2: "规格字段",
    4: "用户原值 / 原话",
    7: "数据状态",
    9: "来源、假设或选值依据",
    10: "本次用途",
}
_OPTIONS = {
    ("任务与整车", "已知车辆质量"): ("kg · 空车", "kg · 含本次载荷"),
    ("任务与整车", "整车质心位置"): ("mm · 按实际分布", "mm · 已核对整体均布"),
    ("任务与整车", "整车质心位置（前后位置与高度，可附载荷安放位置）"): (
        "mm · 按实际分布",
        "mm · 已核对整体均布",
    ),
    ("轮组与机构", "轮组清单与驱动分配"): (
        "前后主轴各有一对左右主轮",
        "其他或未确定",
    ),
    ("轮组与机构", "整车轮组与机构拓扑"): (
        "前后主轴各有一对左右主轮",
        "其他或未确定",
    ),
}
_USER_STATES = {
    "用户已给", "用户锁定", "委派 AI", "已有待核", "仅有尺寸限制", "不适用",
}
_STATES = _USER_STATES | {"待审假设"}
_USES = {"待映射", "计划入模", "任务判据", "建模条件", "仅设计建议", "不适用"}
_TEMPLATE_CACHE: dict[tuple[Path, int, int], dict[str, dict[str, dict]]] = {}

_V1_ONLY_FIELDS = frozenset({
    "小车结构说明",
    "整车总长",
    "整车总宽",
    "车身尺寸与安装限制",
    "载荷安装位置",
    "整车质心位置",
    "轮组清单与驱动分配",
    "轮轴安装位置（可填轴距和高低差）",
    "车轮差异或额外车轮",
    "峰值扭矩与允许时长",
    "减速比与传动效率",
    "轮端转速与扭矩曲线",
    "制动与驻车保持能力",
    "前主轮轮距",
    "后主轮轮距",
    "安装空间与间隙",
    "接触参数与试验数据",
    "车辆遇到什么情况必须停车",
    "附加验收或记录要求",
    "能耗、供电与热限制",
})
_V2_ONLY_FIELDS = frozenset({
    "整车质心位置（前后位置与高度，可附载荷安放位置）",
    "车身包络、轮距与空间限制",
    "整车轮组与机构拓扑",
    "轮轴安装位置（轴距与高低差）",
    "电机峰值、传动与制动补充",
    "轮地摩擦系数",
    "接触刚度、阻尼与试验数据",
    "停车、能耗与附加验收要求",
})


def _check_package(stream):
    with ZipFile(stream) as package:
        workbook = ElementTree.fromstring(package.read("xl/workbook.xml"))
        sheets = workbook.findall("x:sheets/x:sheet", _WORKBOOK_NS)
        if len(sheets) != len(_EXPECTED_SHEETS) or {
            sheet.get("name") for sheet in sheets
        } != _EXPECTED_SHEETS:
            raise ValueError("规格表须包含三张填写页及「方案核对」页，共四页。")
        if any(sheet.get("state", "visible") != "visible" for sheet in sheets):
            raise ValueError("规格表四张工作表均须可见。")

        relations = ElementTree.fromstring(package.read("xl/_rels/workbook.xml.rels"))
        if (
            workbook.find("x:externalReferences", _WORKBOOK_NS) is not None
            or any(name.lower().startswith("xl/externallinks/") for name in package.namelist())
            or any(
                relation.get("TargetMode") == "External"
                or relation.get("Type", "").endswith("/externalLink")
                for relation in relations
            )
        ):
            raise ValueError("规格表含外部工作簿链接，请使用仅包含本次资料的副本。")


@contextmanager
def _workbook(path: Path | bytes):
    with (BytesIO(path) if isinstance(path, bytes) else path.open("rb")) as stream:
        try:
            _check_package(stream)
            stream.seek(0)
            book = load_workbook(stream, read_only=True, data_only=False, keep_links=False)
        except (BadZipFile, InvalidFileException, KeyError, ElementTree.ParseError) as exc:
            raise ValueError("无法读取有效的 Excel 工作簿。") from exc
        try:
            yield book
        finally:
            book.close()


def _present(value):
    return value is not None and (not isinstance(value, str) or bool(value.strip()))


def _literal(cell, location: str):
    if cell.data_type in {"f", "e"}:
        raise ValueError(f"{location} 含公式或 Excel 错误，请填写实际值或原话。")
    value = cell.value
    if not _present(value):
        return None
    if type(value) not in {str, bool, int, float}:
        raise ValueError(f"{location} 请使用文字、数字或布尔值。")
    if isinstance(value, float) and not isfinite(value):
        raise ValueError(f"{location} 必须是有限数值。")
    return value


def _sheets(book):
    for name, (_, requirement_header, unit_header) in _SHEETS.items():
        if name not in book.sheetnames:
            raise ValueError(f"规格表缺少「{name}」页。")
        sheet = book[name]
        header = next(
            sheet.iter_rows(min_row=_HEADER_ROW, max_row=_HEADER_ROW, min_col=1, max_col=10),
            None,
        )
        if header is None:
            raise ValueError(f"「{name}」缺少规格表头，请使用正式规格表。")
        for col, expected in {**_HEADERS, 1: requirement_header, 3: unit_header}.items():
            if header[col - 1].value != expected:
                raise ValueError(f"「{name}」表头应包含「{expected}」，请使用正式规格表。")
        yield sheet


def _rows(sheet, columns):
    # Excel's declared used range can lag behind inserted rows.
    sheet.reset_dimensions()
    max_col = max(col for col, _, _ in columns)
    rows = sheet.iter_rows(min_row=_HEADER_ROW + 1, min_col=1, max_col=max_col)
    for row_number, row in enumerate(rows, _HEADER_ROW + 1):
        values = {
            label: _literal(row[col - 1], f"「{sheet.title}」{letter}{row_number}")
            for col, letter, label in columns
        }
        field = values.pop("field")
        if field is None and all(value is None for value in values.values()):
            continue
        if not isinstance(field, str):
            raise ValueError(f"「{sheet.title}」B{row_number} 缺少有效规格字段。")
        if "source" in values:
            values["has_suggestion"] = _present(row[7].value)
            values["row_number"] = row_number
        yield field, values


_FIELD = (2, "B", "field")
_COLUMN_C = (3, "C", "unit")
_TEMPLATE_COLUMNS = (_FIELD, _COLUMN_C, (1, "A", "requirement"))
_INPUT_COLUMNS = (
    _FIELD, _COLUMN_C, (4, "D", "value"), (7, "G", "state"),
    (9, "I", "source"), (10, "J", "usage"),
)


def _read_fields(sheet, columns):
    fields = {}
    for field, values in _rows(sheet, columns):
        if field in fields:
            raise ValueError(f"「{sheet.title}」含重复字段「{field}」。")
        fields[field] = values
    return fields


def _is_official_template(path: Path) -> bool:
    try:
        resolved = path.resolve()
        official = {candidate.resolve() for candidate in (TEMPLATE_V1, TEMPLATE_V2)}
    except OSError:
        return False
    return resolved in official


def _official_specs() -> list[dict[str, dict[str, dict]]]:
    specs: list[dict[str, dict[str, dict]]] = []
    if TEMPLATE_V2.is_file():
        specs.append(_load_template_spec(TEMPLATE_V2))
    else:
        raise ValueError("未找到正式规格表模板（V2：爬楼小车规格表-V2.xlsx）。")
    if TEMPLATE_V1.is_file():
        specs.append(_load_template_spec(TEMPLATE_V1))
    else:
        specs.append(_BUILTIN_V1_SPEC)
    return specs


def _resolve_template_specs(
    template: Path | tuple[Path, ...] | None,
) -> list[dict[str, dict[str, dict]]]:
    if template is None:
        return _official_specs()
    if isinstance(template, tuple):
        if not template:
            raise ValueError("未提供有效的规格表模板路径。")
        specs = []
        for item in template:
            item_path = Path(item)
            if _is_official_template(item_path) and not item_path.is_file() and item_path.resolve() == TEMPLATE_V1.resolve():
                specs.append(_BUILTIN_V1_SPEC)
            else:
                specs.append(_load_template_spec(item_path))
        return specs
    selected = Path(template)
    if _is_official_template(selected):
        return _official_specs()
    return [_load_template_spec(selected)]


def _load_template_spec(template_path: Path) -> dict[str, dict[str, dict]]:
    resolved = template_path.resolve()
    stat = resolved.stat()
    cache_key = (resolved, stat.st_mtime_ns, stat.st_size)
    cached = _TEMPLATE_CACHE.get(cache_key)
    if cached is not None:
        return cached
    with _workbook(template_path) as book:
        specification: dict[str, dict[str, dict]] = {}
        for sheet in _sheets(book):
            specification[sheet.title] = _read_fields(sheet, _TEMPLATE_COLUMNS)
    actual_counts = {name: len(fields) for name, fields in specification.items()}
    if actual_counts not in _SCHEMA_COUNTS.values():
        summary = "/".join(str(actual_counts[name]) for name in _SHEETS)
        raise ValueError(
            f"正式规格表三页字段数应为 V1（17/20/9）或 V2（13/13/8），当前为 {summary}。"
        )
    _TEMPLATE_CACHE[cache_key] = specification
    return specification


def _select_matching_spec(
    specs: list[dict[str, dict[str, dict]]],
    input_by_sheet: dict[str, dict[str, dict]],
) -> dict[str, dict[str, dict]]:
    for spec in specs:
        if all(spec[name].keys() == input_by_sheet[name].keys() for name in _SHEETS):
            return spec

    def _score(spec: dict[str, dict[str, dict]]) -> tuple[int, int, int]:
        overlap = sum(len(spec[name].keys() & input_by_sheet[name].keys()) for name in _SHEETS)
        sym_diff = sum(len(spec[name].keys() ^ input_by_sheet[name].keys()) for name in _SHEETS)
        count_diff = sum(abs(len(spec[name]) - len(input_by_sheet[name])) for name in _SHEETS)
        return (overlap, -sym_diff, -count_diff)

    return max(specs, key=_score)


def detect_spec_version(fields: list[dict]) -> str:
    """根据字段清单识别规格表版本，返回 'v1' 或 'v2'。"""
    if not isinstance(fields, list) or not fields:
        raise ValueError("无法识别空的规格字段列表版本。")
    names = set()
    for item in fields:
        if not isinstance(item, dict):
            continue
        name = item.get("field") or item.get("字段名") or item.get("B 字段")
        if isinstance(name, str) and name.strip():
            names.add(name.strip())
    v1_hits = len(names & _V1_ONLY_FIELDS)
    v2_hits = len(names & _V2_ONLY_FIELDS)
    if v1_hits and v2_hits:
        raise ValueError("规格字段同时混含 V1 与 V2 专属字段，无法确定唯一版本。")
    if v2_hits:
        return "v2"
    if v1_hits:
        return "v1"
    if len(fields) == sum(_SCHEMA_COUNTS["v2"].values()):
        return "v2"
    if len(fields) == sum(_SCHEMA_COUNTS["v1"].values()):
        return "v1"
    raise ValueError(f"无法识别规格表版本（字段数 {len(fields)}，且不含 V1/V2 特征字段）。")


def read_spec(
    path: Path | bytes,
    template: Path | tuple[Path, ...] | None = None,
    *,
    with_rows=False,
) -> list[dict]:
    """Return 46 (historical V1) or 34 (V2) records in template order, preserving the selected workbook's inputs."""
    specs = _resolve_template_specs(template)

    input_by_sheet: dict[str, dict[str, dict]] = {}
    with _workbook(path) as book:
        for sheet in _sheets(book):
            input_by_sheet[sheet.title] = _read_fields(sheet, _INPUT_COLUMNS)

    specification = _select_matching_spec(specs, input_by_sheet)
    result = []
    for sheet_name in _SHEETS:
        fields = input_by_sheet[sheet_name]
        expected = specification[sheet_name]
        missing = expected.keys() - fields.keys()
        extra = fields.keys() - expected.keys()
        if missing or extra:
            parts = []
            if missing:
                parts.append("缺少 " + "、".join(sorted(missing)))
            if extra:
                parts.append("多出 " + "、".join(sorted(extra)))
            raise ValueError(f"「{sheet_name}」字段与正式规格表不一致（{'；'.join(parts)}）。")
        for field, metadata in expected.items():
            raw = fields[field]
            selected = raw["unit"]
            option = None
            if selected is not None and selected != metadata["unit"]:
                if selected not in _OPTIONS.get((sheet_name, field), ()):
                    raise ValueError(f"「{sheet_name}」的「{field}」单位或填写选项无效。")
                option = selected
            value, state, usage = raw["value"], raw["state"], raw["usage"]
            if state is not None and state not in _STATES:
                raise ValueError(f"「{sheet_name}」的「{field}」数据状态无效。")
            if usage is not None and usage not in _USES:
                raise ValueError(f"「{sheet_name}」的「{field}」本次用途无效。")
            source = raw["source"]
            record = {
                "sheet": sheet_name,
                "field": field,
                **metadata,
                "value": value,
                "state": state,
                "option": option,
                "source": source,
                "usage": usage,
                "filled": value is not None,
            }
            if with_rows:
                record["row"] = raw["row_number"]
            if source is not None and (raw["has_suggestion"] or state == "待审假设"):
                record["source"] = None
                record["source_warning"] = (
                    "I 列可能含建议依据。请核对并单独提供其中的用户来源或已知条件。"
                )
            result.append(record)
    return result


def not_applicable_with_value(fields: list[dict]) -> list[dict]:
    """只读检测所有 G 列为「不适用」但 D 列填有非空说明文字的条目（绝不改写原字段记录）。"""
    return [
        field for field in fields
        if isinstance(field, dict)
        and field.get("state") == "不适用"
        and field.get("value") is not None
    ]


CORE_REQUIRED_FIELDS = frozenset({
    ("任务与整车", "任务说明与完成条件"),
    ("任务与整车", "连续台阶数"),
    ("任务与整车", "台阶高度"),
    ("任务与整车", "踏步深度"),
    ("任务与整车", "小车结构说明"),
    ("任务与整车", "已知车辆质量"),
    ("任务与整车", "任务载荷质量"),
    ("轮组与机构", "轮组清单与驱动分配"),
    ("轮组与机构", "整车轮组与机构拓扑"),
    ("轮组与机构", "主轮外径"),
    ("轮组与机构", "轮轴安装位置（可填轴距和高低差）"),
    ("轮组与机构", "轮轴安装位置（轴距与高低差）"),
    ("轮组与机构", "主驱动额定扭矩"),
    ("控制与验证", "驱动与控制策略"),
    ("控制与验证", "轮胎与楼梯接触表面"),
})

_STAIR_ONLY_REQUIRED_FIELDS = frozenset({
    ("任务与整车", "台阶高度"),
    ("任务与整车", "踏步深度"),
})


def _is_zero_steps(fields: list[dict]) -> bool:
    for item in fields:
        if isinstance(item, dict) and item.get("sheet") == "任务与整车" and item.get("field") == "连续台阶数":
            val = item.get("value")
            if type(val) in (int, float) and float(val) == 0.0:
                return True
            if isinstance(val, str) and val.strip() in {"0", "0级", "0 级"}:
                return True
    return False


def blank_state_summary(fields: list[dict]) -> dict[str, list[dict]]:
    """只读汇总 G 列留空条目的默认归类（绝不改写原始快照记录）。

    规则：
    - D 列已填值、G 列留空 -> implied_given（校验层按「用户给定」保护）；
    - 核心必填格 D/G 全空 -> missing_required（读表/预览直接提醒补填，不静默委派 AI）；
    - 其余选填格 D/G 全空 -> implied_delegated（放行由 AI 补全，免逐格手点 G 列）。
    """
    flat_ground = _is_zero_steps(fields)
    effective_required = (
        CORE_REQUIRED_FIELDS - _STAIR_ONLY_REQUIRED_FIELDS
        if flat_ground
        else CORE_REQUIRED_FIELDS
    )
    implied_given: list[dict] = []
    implied_delegated: list[dict] = []
    missing_required: list[dict] = []
    for item in fields:
        if not isinstance(item, dict) or item.get("state") is not None:
            continue
        if item.get("value") is not None:
            implied_given.append(item)
        elif (item.get("sheet"), item.get("field")) in effective_required:
            missing_required.append(item)
        else:
            implied_delegated.append(item)
    return {
        "implied_given": implied_given,
        "implied_delegated": implied_delegated,
        "missing_required": missing_required,
    }


def format_blank_state_notices(fields: list[dict]) -> list[str]:
    """生成用于 read / preview 的人话终端提醒行（零写入、不影响请求哈希）。"""
    summary = blank_state_summary(fields)
    lines: list[str] = []
    missing = summary["missing_required"]
    if missing:
        lines.append(
            f"提醒：有 {len(missing)} 项核心必填格留空且未标明状态，建议补填后再运行 design --live（避免交给 AI 盲猜）："
        )
        for item in missing:
            row_tag = f"!D{item['row']}" if "row" in item else ""
            lines.append(f"  · {item['sheet']}{row_tag}「{item['field']}」")
    n_given = len(summary["implied_given"])
    n_deleg = len(summary["implied_delegated"])
    if n_given or n_deleg:
        parts = []
        if n_given:
            parts.append(f"D 列已填值但未选 G 列的 {n_given} 项将自动按「用户给定」保护")
        if n_deleg:
            parts.append(f"选填格全空的 {n_deleg} 项默认放行由 AI 补全")
        lines.append("G 列自动默认：" + "；".join(parts) + "（仅绝对不能动的硬约束需手选「用户锁定」）。")
    return lines
