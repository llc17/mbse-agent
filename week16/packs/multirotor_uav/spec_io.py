"""12-grid semi-expert task & configuration spec I/O (``.xlsx`` + ``.json``) for ``multirotor_uav``.

Fields (12 total):
- Section A (8 task & redline fields):
  ``payload_mass_kg``, ``range_oneway_m``, ``cruise_alt_m``, ``target_hover_s``,
  ``cruise_speed_mps``, ``min_twr``, ``min_soc_end``, ``v_cutoff_cell_v``
- Section B (4 discrete configuration & sizing fields):
  ``rotor_config``, ``kit_id``, ``battery_id``, ``wheelbase_m``

Safety & hard-floor invariants:
- Excel read always uses ``openpyxl.load_workbook(..., data_only=True)``;
- Excel write escapes strings starting with ``=``, ``+``, ``-``, ``@`` (anti formula injection);
- Enforces non-negotiable redline hard floors:
  ``min_twr >= 1.5``, ``min_soc_end >= 0.10``, ``v_cutoff_cell_v >= 3.20 V``;
- Enforces physical mission positivity: ``cruise_alt_m > 0`` and ``(range_oneway_m > 0 or target_hover_s > 0)``;
- Default template matches frozen ``demo_pass_4s_x4`` and guarantees post-assembly ``preflight == PASS (0 WARN)``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
from typing import Any, Mapping, Sequence

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill

from mbse_core.runtime.project_store import assert_writable_project_dir

from .catalog import (
    LoadedCatalog,
    load_catalog,
    recommend_wheelbase_m,
    rotor_config_from_count,
    rotor_count_from_config,
)

SPEC_XLSX_FILENAME = "无人机任务简表.xlsx"
SPEC_JSON_FILENAME = "spec_record.json"
TASK_TEXT_FILENAME = "任务需求.txt"

HARD_FLOOR_MIN_TWR = 1.5
HARD_FLOOR_MIN_SOC_END = 0.10
HARD_FLOOR_V_CUTOFF_CELL_V = 3.20

A_SECTION_ALL_KEYS: tuple[str, ...] = (
    "payload_mass_kg",
    "range_oneway_m",
    "cruise_alt_m",
    "target_hover_s",
    "cruise_speed_mps",
    "min_twr",
    "min_soc_end",
    "v_cutoff_cell_v",
)
A_SECTION_REQUIRED_KEYS: tuple[str, ...] = (
    "payload_mass_kg",
    "range_oneway_m",
    "cruise_alt_m",
    "target_hover_s",
    "min_twr",
    "min_soc_end",
    "v_cutoff_cell_v",
)

B_SECTION_CHOICE_KEYS: tuple[str, ...] = ("rotor_config", "kit_id", "battery_id")
B_SECTION_ALL_KEYS: tuple[str, ...] = ("rotor_config", "kit_id", "battery_id", "wheelbase_m")

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


@dataclass(frozen=True)
class SpecFieldDef:
    key: str
    section: str  # "A_任务与红线" | "B_构型与配件"
    zh_label: str
    unit: str
    value_type: str  # "float" | "str" | "optional_float"
    default_value: Any
    note: str


SPEC_12_FIELDS: tuple[SpecFieldDef, ...] = (
    SpecFieldDef("payload_mass_kg", "A_任务与红线", "任务载荷质量", "kg", "float", 0.30, "除机架/动力/电池外的有效载荷质量（>=0，单位 kg；示例参考：0.30）"),
    SpecFieldDef("range_oneway_m", "A_任务与红线", "单程巡航航程", "m", "float", 600.0, "单程水平航程，往返总航程为其 2 倍（与悬停时长至少一项 >0，单位 m；示例参考：600）"),
    SpecFieldDef("cruise_alt_m", "A_任务与红线", "巡航作业高度", "m", "float", 30.0, "垂直爬升至目标巡航高度（严格 >0，单位 m；示例参考：30）"),
    SpecFieldDef("target_hover_s", "A_任务与红线", "目标点悬停时长", "s", "float", 180.0, "到达目标点后的悬停作业时长（>=0，单位 s；示例参考：180）"),
    SpecFieldDef("cruise_speed_mps", "A_任务与红线", "巡航飞行速度", "m/s", "float", 8.0, "水平前飞巡航速度（>0 且 <=25，单位 m/s；允许留空由 LLM 在 2–18 m/s 内自主调速，填值则视为锁定速度；示例参考：8.0）"),
    SpecFieldDef("min_twr", "A_任务与红线", "最小推重比红线 (R1)", "-", "float", 2.0, "满电静态推重比下限，安全硬底线 >= 1.5（示例参考：2.0；Studio 不可改）"),
    SpecFieldDef("min_soc_end", "A_任务与红线", "落地剩余电量红线 (R2)", "-", "float", 0.20, "落地剩余 SOC 下限（0~1），安全硬底线 >= 0.10（示例参考：0.20；Studio 不可改）"),
    SpecFieldDef("v_cutoff_cell_v", "A_任务与红线", "单节最低端压红线 (R3)", "V/cell", "float", 3.50, "全程单节最低负载端压下限，单位 V/cell，安全硬底线 >= 3.20 V（示例参考：3.50；Studio 不可改）"),
    SpecFieldDef("rotor_config", "B_构型与配件", "对称旋翼构型", "-", "str", "X4", "仅支持 X4（四旋翼）或 X6（六旋翼，示例参考：X4）；B 区全部留空 = 交由 LLM 从零自由选型配机，填满 = 按你的初始草图先做离线验证"),
    SpecFieldDef("kit_id", "B_构型与配件", "标准动力套件档位", "-", "str", "kit_4s_10in_light", "从只读 kits.json 菜单选取（见 Sheet2，示例参考：kit_4s_10in_light）；B 区全部留空 = 交由 LLM 从零自由选型配机，填满 = 按你的初始草图先做离线验证"),
    SpecFieldDef("battery_id", "B_构型与配件", "标准 LiPo 电池型号", "-", "str", "gens_ace_4s_5000mah_45c", "从只读 kits.json 菜单选取（仅 LiPo，见 Sheet2，示例参考：gens_ace_4s_5000mah_45c）；B 区全部留空 = 交由 LLM 从零自由选型配机，填满 = 按你的初始草图先做离线验证"),
    SpecFieldDef("wheelbase_m", "B_构型与配件", "对角轴距（留空自动推导）", "m", "optional_float", 0.48, "电机对角轴距，单位 m（示例参考：0.48）；B 区全部留空交由 LLM 配机或单留本格均自动推导安全轴距"),
)

SPEC_FIELD_MAP: dict[str, SpecFieldDef] = {f.key: f for f in SPEC_12_FIELDS}
SPEC_ZH_TO_KEY: dict[str, str] = {f.zh_label: f.key for f in SPEC_12_FIELDS}


def escape_excel_string(val: Any) -> Any:
    """Prevent Excel formula injection by prefixing leading ``= + - @`` strings with ``'``."""
    if isinstance(val, str) and val and val[0] in _FORMULA_PREFIXES:
        return "'" + val
    return val


def unescape_excel_string(val: Any) -> Any:
    if isinstance(val, str) and len(val) >= 2 and val[0] == "'" and val[1] in _FORMULA_PREFIXES:
        return val[1:]
    return val


def default_spec_values(catalog: LoadedCatalog | None = None) -> dict[str, Any]:
    cat = catalog or load_catalog()
    demo = cat.demo_cases.get("demo_pass_4s_x4")
    if isinstance(demo, dict):
        return {f.key: demo.get(f.key, f.default_value) for f in SPEC_12_FIELDS}
    return {f.key: f.default_value for f in SPEC_12_FIELDS}


def blank_b_section_spec_values(catalog: LoadedCatalog | None = None) -> dict[str, Any]:
    """Return 12-grid spec values with Section A defaults and Section B completely blank (LLM free selection)."""
    vals = dict(default_spec_values(catalog))
    for k in B_SECTION_ALL_KEYS:
        vals[k] = ""
    return vals


def blank_all_spec_values() -> dict[str, Any]:
    """Return 12-grid spec values with ALL Section A (8) and Section B (4) value cells blank."""
    return {f.key: "" for f in SPEC_12_FIELDS}


def _is_blank_cell(val: Any) -> bool:
    return val is None or (isinstance(val, str) and not val.strip())


def validate_and_normalize_spec(
    raw_values: dict[str, Any],
    *,
    catalog: LoadedCatalog | None = None,
    require_a_section: bool = False,
) -> tuple[dict[str, Any], list[str], list[str]]:
    """Validate 12-grid spec values and enforce redline hard floors.

    When ``require_a_section=True`` (used when reading ``.xlsx`` / ``.json`` spec files),
    all required Section-A mission & redline fields (everything in Section A except optional
    ``cruise_speed_mps``) MUST be explicitly provided — NEVER silently backfilled with defaults.

    Returns ``(normalized_spec, errors, warnings)``.
    """
    cat = catalog or load_catalog()
    defaults = default_spec_values(cat)
    errors: list[str] = []
    warnings: list[str] = []
    norm: dict[str, Any] = {}

    missing_a_defs: list[SpecFieldDef] = []
    if require_a_section:
        for req_key in A_SECTION_REQUIRED_KEYS:
            if req_key not in raw_values or _is_blank_cell(raw_values.get(req_key)):
                missing_a_defs.append(SPEC_FIELD_MAP[req_key])
        if missing_a_defs:
            missing_desc = "、".join(
                f"{fd.zh_label}({fd.key}, 单位 {fd.unit}, 示例 {fd.default_value})"
                for fd in missing_a_defs
            )
            errors.append(
                f"A 区必填任务字段尚未填写（共缺 {len(missing_a_defs)} 项，严禁静默补默认值）：{missing_desc}。"
                "提示：巡航飞行速度(cruise_speed_mps)允许留空；请在工作台输 o 4 打开「无人机任务简表.xlsx」填好保存后再执行 [2] 读表。"
            )
    missing_a_keys = {fd.key for fd in missing_a_defs}

    def _parse_float(key: str, val: Any, *, optional: bool = False) -> float | None:
        if _is_blank_cell(val):
            if optional or key in missing_a_keys:
                return None
            return float(defaults[key])
        if isinstance(val, bool):
            errors.append(f"字段 {key} 必须为数值，禁止布尔值。")
            return None
        try:
            f = float(val)
        except (TypeError, ValueError):
            errors.append(f"字段 {key} 无法解析为数值：{val!r}")
            return None
        if not math.isfinite(f):
            errors.append(f"字段 {key} 必须为有限数值：{val!r}")
            return None
        return f

    payload = _parse_float("payload_mass_kg", raw_values.get("payload_mass_kg"))
    rng = _parse_float("range_oneway_m", raw_values.get("range_oneway_m"))
    alt = _parse_float("cruise_alt_m", raw_values.get("cruise_alt_m"))
    hover = _parse_float("target_hover_s", raw_values.get("target_hover_s"))
    v_cruise = _parse_float("cruise_speed_mps", raw_values.get("cruise_speed_mps"))
    min_twr = _parse_float("min_twr", raw_values.get("min_twr"))
    min_soc = _parse_float("min_soc_end", raw_values.get("min_soc_end"))
    v_cut = _parse_float("v_cutoff_cell_v", raw_values.get("v_cutoff_cell_v"))
    wb_raw = _parse_float("wheelbase_m", raw_values.get("wheelbase_m"), optional=True)

    # Allow user typing 20 (percent) vs 0.20? No: be strict so redline contract stays unambiguous
    if payload is not None and payload < 0.0:
        errors.append(f"任务载荷质量 payload_mass_kg 不能为负：{payload}")
    if rng is not None and rng < 0.0:
        errors.append(f"单程航程 range_oneway_m 不能为负：{rng}")
    if alt is not None and alt <= 0.0:
        errors.append(f"巡航高度 cruise_alt_m 必须严格大于 0：{alt}")
    if hover is not None and hover < 0.0:
        errors.append(f"目标悬停时长 target_hover_s 不能为负：{hover}")
    if rng is not None and hover is not None and not (rng > 0.0 or hover > 0.0):
        errors.append("单程航程 range_oneway_m 与目标悬停时长 target_hover_s 至少须有一项大于 0。")
    if v_cruise is not None and not (0.5 <= v_cruise <= 25.0):
        errors.append(f"巡航速度 cruise_speed_mps 超出合理范围 [0.5, 25.0] m/s：{v_cruise}")

    # Non-negotiable redline hard floors
    if min_twr is not None and min_twr < HARD_FLOOR_MIN_TWR:
        errors.append(f"红线硬底线拦截：min_twr={min_twr} 低于不可突破下限 {HARD_FLOOR_MIN_TWR}。")
    if min_soc is not None and not (HARD_FLOOR_MIN_SOC_END <= min_soc <= 0.80):
        errors.append(
            f"红线硬底线拦截：min_soc_end={min_soc} 必须在 [{HARD_FLOOR_MIN_SOC_END}, 0.80] 区间内。"
        )
    if v_cut is not None and not (HARD_FLOOR_V_CUTOFF_CELL_V <= v_cut <= 4.00):
        errors.append(
            f"红线硬底线拦截：v_cutoff_cell_v={v_cut} V/cell 必须在 [{HARD_FLOOR_V_CUTOFF_CELL_V}, 4.00] V 区间内。"
        )

    raw_cfg = raw_values.get("rotor_config", defaults["rotor_config"])
    try:
        n_rotors = rotor_count_from_config(raw_cfg)
        rotor_cfg = rotor_config_from_count(n_rotors)
    except ValueError as exc:
        errors.append(str(exc))
        n_rotors = 4
        rotor_cfg = "X4"

    kit_id = str(raw_values.get("kit_id") or defaults["kit_id"]).strip()
    if kit_id not in cat.kits_by_id:
        errors.append(f"未知动力套件 kit_id={kit_id!r}（可选：{list(cat.list_kit_ids())}）。")

    bat_id = str(raw_values.get("battery_id") or defaults["battery_id"]).strip()
    if bat_id not in cat.batteries_by_id:
        errors.append(f"未知电池型号 battery_id={bat_id!r}（可选：{list(cat.list_battery_ids())}）。")

    wb_derived = False
    if wb_raw is not None:
        if wb_raw <= 0.0:
            errors.append(f"对角轴距 wheelbase_m 必须大于 0：{wb_raw}")
        wb_val = round(wb_raw, 4)
    elif kit_id in cat.kits_by_id:
        wb_val = recommend_wheelbase_m(cat.get_kit(kit_id), n_rotors)
        wb_derived = True
    else:
        wb_val = float(defaults["wheelbase_m"])
        wb_derived = True

    norm.update({
        "payload_mass_kg": round(payload if payload is not None else float(defaults["payload_mass_kg"]), 4),
        "range_oneway_m": round(rng if rng is not None else float(defaults["range_oneway_m"]), 3),
        "cruise_alt_m": round(alt if alt is not None else float(defaults["cruise_alt_m"]), 3),
        "target_hover_s": round(hover if hover is not None else float(defaults["target_hover_s"]), 3),
        "cruise_speed_mps": round(v_cruise if v_cruise is not None else float(defaults["cruise_speed_mps"]), 3),
        "min_twr": round(min_twr if min_twr is not None else float(defaults["min_twr"]), 4),
        "min_soc_end": round(min_soc if min_soc is not None else float(defaults["min_soc_end"]), 4),
        "v_cutoff_cell_v": round(v_cut if v_cut is not None else float(defaults["v_cutoff_cell_v"]), 4),
        "rotor_config": rotor_cfg,
        "kit_id": kit_id,
        "battery_id": bat_id,
        "wheelbase_m": wb_val,
        "wheelbase_auto_derived": wb_derived,
    })
    return norm, errors, warnings


def write_spec_xlsx(
    out_path: Path,
    values: dict[str, Any] | None = None,
    *,
    catalog: LoadedCatalog | None = None,
    need: str = "",
) -> Path:
    """Write the 12-grid semi-expert task & config Excel workbook safely (anti-formula-injection)."""
    target = Path(out_path).resolve()
    assert_writable_project_dir(target.parent)
    target.parent.mkdir(parents=True, exist_ok=True)
    cat = catalog or load_catalog()
    vals = dict(default_spec_values(cat))
    if values:
        vals.update(values)

    wb = Workbook()
    ws = wb.active
    ws.title = "12格任务简表"

    headers = ["分区", "字段键 (field_key)", "中文项名", "填写值", "单位", "说明与约束"]
    ws.append(headers)
    header_fill = PatternFill(start_color="1E3A8A", end_color="1E3A8A", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")

    banner_rows: set[int] = set()

    def _append_banner(text: str, *, fill_hex: str, font_hex: str, height: float) -> None:
        ws.append([text, None, None, None, None, None])
        r_idx = ws.max_row
        banner_rows.add(r_idx)
        ws.merge_cells(start_row=r_idx, start_column=1, end_row=r_idx, end_column=len(headers))
        c = ws.cell(row=r_idx, column=1)
        c.fill = PatternFill(start_color=fill_hex, end_color=fill_hex, fill_type="solid")
        c.font = Font(color=font_hex, bold=True)
        c.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
        ws.row_dimensions[r_idx].height = height

    _append_banner(
        "【填写说明】A 区（任务与红线）除「巡航飞行速度」外其余 7 项必填（留空会被拦截，不会静默补默认值）；"
        "B 区（构型/套件/电池/轴距）全部留空 = 交由 LLM 从零自由选型配机；填满 = 按你的初始草图先做离线验证。",
        fill_hex="E0F2FE",
        font_hex="0C4A6E",
        height=32,
    )

    b_banner_inserted = False
    for fdef in SPEC_12_FIELDS:
        if fdef.section == "B_构型与配件" and not b_banner_inserted:
            b_banner_inserted = True
            _append_banner(
                "【B 区：构型 / 套件 / 电池 / 轴距】全部留空 = 交由 LLM 从零自由选型配机；"
                "填满 = 按你的初始草图先做离线验证（可选型号见 Sheet2「可选菜单参考」）。",
                fill_hex="FEF3C7",
                font_hex="78350F",
                height=28,
            )
        raw_v = vals.get(fdef.key, fdef.default_value)
        if raw_v is None or (isinstance(raw_v, str) and raw_v == ""):
            safe_v: Any = None
        else:
            safe_v = escape_excel_string(raw_v) if isinstance(raw_v, str) else raw_v
        ws.append([
            fdef.section,
            fdef.key,
            fdef.zh_label,
            safe_v,
            fdef.unit,
            fdef.note,
        ])

    if need.strip():
        ws.append([])
        ws.append(["备注", "task_need", "任务文字补充", escape_excel_string(need.strip()), "-", "可选自由文本描述"])

    # Sheet 2: Read-only reference menu of available kits & LiPo batteries
    ws_ref = wb.create_sheet("可选菜单参考")
    ws_ref.append(["类别", "ID", "名称", "电芯串数 / 参数摘要", "核对日期", "一手出处"])
    for kit in cat.kits_by_id.values():
        fit = cat.kit_fits[kit["kit_id"]]
        ws_ref.append([
            "动力套件 (kit_id)",
            kit["kit_id"],
            escape_excel_string(kit["label"]),
            f"{kit['rated_cells']}S · 单轴满油 {fit['t_max_ref_n']:.2f}N / {fit['i_max_ref_a']:.1f}A · 桨径 {kit['propeller']['diameter_m']}m",
            kit["verified_date"],
            kit["primary_urls"][0],
        ])
    for bat in cat.batteries_by_id.values():
        ws_ref.append([
            "LiPo 电池 (battery_id)",
            bat["battery_id"],
            escape_excel_string(bat["label"]),
            f"{bat['cells']}S {bat['capacity_ah']:.1f}Ah {bat['cont_c_rate']:.0f}C · {bat['mass_kg']*1000:.0f}g · R={bat['r_pack_ohm']*1000:.0f}mOhm",
            bat["verified_date"],
            bat["primary_urls"][0],
        ])

    for sheet in (ws, ws_ref):
        skip_rows = banner_rows if sheet is ws else set()
        for col in sheet.columns:
            col_letter = col[0].column_letter
            lengths = [len(str(c.value or "")) for c in col if c.row not in skip_rows]
            max_len = max(lengths) if lengths else 12
            sheet.column_dimensions[col_letter].width = min(max(max_len + 4, 14), 56)

    wb.save(target)
    return target


def compute_spec_field_presence(raw_values: Mapping[str, Any]) -> dict[str, Any]:
    """Track explicitly filled 12-grid fields, A-section completeness, B-section omission, and cruise-speed omission."""
    specified: list[str] = []
    for fdef in SPEC_12_FIELDS:
        if fdef.key not in raw_values:
            continue
        val = raw_values[fdef.key]
        if val is None:
            continue
        if isinstance(val, str) and not val.strip():
            continue
        specified.append(fdef.key)
    specified_set = set(specified)
    missing_a = [k for k in A_SECTION_REQUIRED_KEYS if k not in specified_set]
    return {
        "user_specified_fields": specified,
        "missing_a_required_fields": missing_a,
        "a_section_incomplete": bool(missing_a),
        "b_section_unspecified": not any(k in specified_set for k in B_SECTION_CHOICE_KEYS),
        "cruise_speed_unspecified": "cruise_speed_mps" not in specified_set,
    }


def read_spec_file_detailed(
    spec_path: Path,
    *,
    catalog: LoadedCatalog | None = None,
    require_a_section: bool = True,
) -> tuple[dict[str, Any], list[str], list[str], int, dict[str, Any]]:
    """Read a 12-grid ``.xlsx`` or ``.json`` spec file and also return field-presence metadata."""
    p = Path(spec_path).resolve()
    if not p.is_file():
        raise FileNotFoundError(f"找不到任务简表文件：{p}")

    raw_values: dict[str, Any] = {}
    filled = 0
    suf = p.suffix.lower()
    if suf == ".json":
        payload = json.loads(p.read_text(encoding="utf-8-sig"))
        if not isinstance(payload, dict):
            raise ValueError(f"JSON 任务简表顶层必须为对象：{p}")
        src_map = payload.get("spec") if isinstance(payload.get("spec"), dict) else payload
        for fdef in SPEC_12_FIELDS:
            if fdef.key in src_map and src_map[fdef.key] is not None and str(src_map[fdef.key]).strip() != "":
                raw_values[fdef.key] = unescape_excel_string(src_map[fdef.key])
                filled += 1
    elif suf in (".xlsx", ".xlsm"):
        wb = load_workbook(p, data_only=True, read_only=True)
        try:
            ws = wb["12格任务简表"] if "12格任务简表" in wb.sheetnames else wb.active
            for row in ws.iter_rows(min_row=2, values_only=True):
                if not row or len(row) < 4:
                    continue
                key_cell = str(row[1] or "").strip()
                zh_cell = str(row[2] or "").strip()
                val_cell = row[3]
                key = key_cell if key_cell in SPEC_FIELD_MAP else SPEC_ZH_TO_KEY.get(zh_cell, "")
                if not key:
                    continue
                if val_cell is not None and str(val_cell).strip() != "":
                    raw_values[key] = unescape_excel_string(val_cell)
                    filled += 1
        finally:
            wb.close()
    else:
        raise ValueError(f"不支持的任务简表格式 {suf!r}（仅支持 .xlsx 与 .json）。")

    presence = compute_spec_field_presence(raw_values)
    norm, errors, warnings = validate_and_normalize_spec(
        raw_values,
        catalog=catalog,
        require_a_section=require_a_section,
    )
    return norm, errors, warnings, filled, presence


def read_spec_file(
    spec_path: Path,
    *,
    catalog: LoadedCatalog | None = None,
    require_a_section: bool = True,
) -> tuple[dict[str, Any], list[str], list[str], int]:
    """Read a 12-grid ``.xlsx`` (``data_only=True``) or ``.json`` spec file.

    Returns ``(normalized_spec, errors, warnings, filled_count)``.
    """
    norm, errors, warnings, filled, _presence = read_spec_file_detailed(
        spec_path,
        catalog=catalog,
        require_a_section=require_a_section,
    )
    return norm, errors, warnings, filled


def save_spec_record(
    project_dir: Path,
    spec_values: dict[str, Any],
    *,
    source_path: Path | None = None,
    filled_fields: int = 12,
    warnings: list[str] | tuple[str, ...] = (),
    need: str = "",
    user_specified_fields: Sequence[str] | None = None,
    b_section_unspecified: bool | None = None,
    cruise_speed_unspecified: bool | None = None,
) -> Path:
    safe_dir = assert_writable_project_dir(project_dir)
    safe_dir.mkdir(parents=True, exist_ok=True)
    record_path = safe_dir / SPEC_JSON_FILENAME
    source_sha = hashlib.sha256(source_path.read_bytes()).hexdigest() if (source_path and source_path.is_file()) else ""
    if user_specified_fields is not None:
        specified_list = [str(k) for k in user_specified_fields if str(k) in SPEC_FIELD_MAP]
    else:
        specified_list = [
            fdef.key
            for fdef in SPEC_12_FIELDS
            if spec_values.get(fdef.key) is not None and str(spec_values.get(fdef.key)).strip() != ""
        ]
    specified_set = set(specified_list)
    eff_b_unspec = (
        bool(b_section_unspecified)
        if b_section_unspecified is not None
        else (not any(k in specified_set for k in B_SECTION_CHOICE_KEYS))
    )
    eff_speed_unspec = (
        bool(cruise_speed_unspecified)
        if cruise_speed_unspecified is not None
        else ("cruise_speed_mps" not in specified_set)
    )
    payload = {
        "schema_version": "v15-uav-spec-record-1.0",
        "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source_file": source_path.name if source_path else "",
        "source_sha256": source_sha,
        "total_fields": len(SPEC_12_FIELDS),
        "filled_fields": int(filled_fields),
        "user_specified_fields": specified_list,
        "b_section_unspecified": eff_b_unspec,
        "cruise_speed_unspecified": eff_speed_unspec,
        "warnings": list(warnings),
        "need": str(need or ""),
        "spec": dict(spec_values),
    }
    record_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return record_path


def load_spec_record(project_dir: Path) -> dict[str, Any] | None:
    p = Path(project_dir) / SPEC_JSON_FILENAME
    if not p.is_file():
        return None
    data = json.loads(p.read_text(encoding="utf-8-sig"))
    return data if isinstance(data, dict) else None


__all__ = [
    "A_SECTION_ALL_KEYS",
    "A_SECTION_REQUIRED_KEYS",
    "B_SECTION_ALL_KEYS",
    "B_SECTION_CHOICE_KEYS",
    "HARD_FLOOR_MIN_SOC_END",
    "HARD_FLOOR_MIN_TWR",
    "HARD_FLOOR_V_CUTOFF_CELL_V",
    "SPEC_12_FIELDS",
    "SPEC_FIELD_MAP",
    "SPEC_JSON_FILENAME",
    "SPEC_XLSX_FILENAME",
    "SPEC_ZH_TO_KEY",
    "SpecFieldDef",
    "TASK_TEXT_FILENAME",
    "blank_all_spec_values",
    "blank_b_section_spec_values",
    "compute_spec_field_presence",
    "default_spec_values",
    "escape_excel_string",
    "load_spec_record",
    "read_spec_file",
    "read_spec_file_detailed",
    "save_spec_record",
    "unescape_excel_string",
    "validate_and_normalize_spec",
    "write_spec_xlsx",
]
