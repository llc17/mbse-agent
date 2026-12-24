"""Multirotor UAV ``EidsProjectionPolicy`` and 5-Sheet ``.xlsx`` Single-Unit IDS Delivery Exporter."""

from __future__ import annotations

from collections import OrderedDict
import hashlib
import json
from pathlib import Path
from typing import Any, Sequence

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

from mbse_core.eids import (
    EidsCheckSummary,
    EidsProjectionPolicy,
    EidsValidationFinding,
    EidsView,
    FieldCatalogEntry,
    check_eids_view,
    load_judge_input,
    project_generic_ir_to_eids,
)
from mbse_core.runtime.project_store import (
    PROJECTS_ROOT,
    WEEK16_ROOT,
    assert_writable_project_dir,
)
from mbse_core.sysml.generic_extractor import extract_generic_ir
from mbse_core.sysml.generic_ir import UnitNode
from mbse_core.sysml.parser import ensure_parser_warmed, parse_sysml
from packs.protocol import EidsResult

from .interface_rules import evaluate_eids_view_interface_rules
from .spec_io import escape_excel_string

UAV_FIELD_CATALOG: dict[str, FieldCatalogEntry] = {
    "payloadMassKg": FieldCatalogEntry("payloadMassKg", "任务载荷质量", "kg", True),
    "rangeOnewayM": FieldCatalogEntry("rangeOnewayM", "单程巡航航程", "m", True),
    "cruiseAltM": FieldCatalogEntry("cruiseAltM", "巡航高度", "m", True),
    "targetHoverS": FieldCatalogEntry("targetHoverS", "目标悬停时长", "s", True),
    "cruiseSpeedMps": FieldCatalogEntry("cruiseSpeedMps", "巡航速度", "m/s", True),
    "kitId": FieldCatalogEntry("kitId", "动力套件标识", "-", False),
    "batteryId": FieldCatalogEntry("batteryId", "电池型号标识", "-", False),
    "chemistry": FieldCatalogEntry("chemistry", "电池化学体系", "-", False),
    "dryMassKg": FieldCatalogEntry("dryMassKg", "空机架结构质量", "kg", True),
    "wheelbaseM": FieldCatalogEntry("wheelbaseM", "对角轴距", "m", True),
    "cdAreaM2": FieldCatalogEntry("cdAreaM2", "等效阻力面积 CdA", "m^2", True),
    "cells": FieldCatalogEntry("cells", "电池串联电芯数", "S", True),
    "capacityAh": FieldCatalogEntry("capacityAh", "标称容量", "Ah", True),
    "contCRate": FieldCatalogEntry("contCRate", "持续放电倍率", "C", True),
    "maxContCurrentA": FieldCatalogEntry("maxContCurrentA", "电池BMS持续电流上限", "A", False),
    "maxPulseCurrentA": FieldCatalogEntry("maxPulseCurrentA", "电池BMS脉冲电流上限", "A", False),
    "usableCapacityRatio": FieldCatalogEntry("usableCapacityRatio", "可用容量系数", "-", False),
    "massKg": FieldCatalogEntry("massKg", "单机质量", "kg", True),
    "rPackOhm": FieldCatalogEntry("rPackOhm", "整回路等效内阻", "Ohm", True),
    "vCutoffCellV": FieldCatalogEntry("vCutoffCellV", "单节最低端压红线", "V/cell", True),
    "cellsMin": FieldCatalogEntry("cellsMin", "最低支持串数", "S", False),
    "cellsMax": FieldCatalogEntry("cellsMax", "最高支持串数", "S", False),
    "contCurrentMaxA": FieldCatalogEntry("contCurrentMaxA", "持续额定电流", "A", True),
    "burstCurrentMaxA": FieldCatalogEntry("burstCurrentMaxA", "峰值额定电流", "A", True),
    "avionicsPowerW": FieldCatalogEntry("avionicsPowerW", "航电稳态功耗", "W", True),
    "ratedCells": FieldCatalogEntry("ratedCells", "电机标定串数", "S", False),
    "vRefV": FieldCatalogEntry("vRefV", "台架标定参考电压", "V", False),
    "c0W": FieldCatalogEntry("c0W", "动力曲线常数项 c0", "W", False),
    "c1WPerN": FieldCatalogEntry("c1WPerN", "动力曲线一次项 c1", "W/N", False),
    "c2WPerN15": FieldCatalogEntry("c2WPerN15", "动力曲线1.5次项 c2", "W/N^1.5", False),
    "tMaxRefN": FieldCatalogEntry("tMaxRefN", "单轴满油参考推力", "N", True),
    "iMaxRefA": FieldCatalogEntry("iMaxRefA", "单轴满油参考电流", "A", True),
    "kv": FieldCatalogEntry("kv", "电机 KV 值", "RPM/V", False),
    "maxPowerW": FieldCatalogEntry("maxPowerW", "电机最大功率", "W", True),
    "diameterM": FieldCatalogEntry("diameterM", "螺旋桨直径", "m", True),
    "pitchM": FieldCatalogEntry("pitchM", "螺旋桨螺距", "m", False),
}

_UNIT_CATEGORY_MAP: dict[str, str] = {
    "Airframe": "structure",
    "BatteryPack": "power_source",
    "PowerDistributionBoard": "power_distribution",
    "FlightController": "avionics",
    "ElectronicSpeedController": "power_electronics",
    "BrushlessMotor": "propulsion",
    "Propeller": "aerodynamics",
}


def _categorize_uav_unit(unit: UnitNode) -> str:
    return _UNIT_CATEGORY_MAP.get(unit.def_name, "uav_unit")


_RECENT_PROJECT_DIRS_BY_SHA: OrderedDict[str, Path] = OrderedDict()
_MAX_RECENT_CONFIRM_HINTS = 64


def register_project_dir_for_confirm_lookup(project_dir: Path, sysml_sha256: str) -> None:
    """Remember a bounded mapping ``sysml_sha256 -> project_dir`` for Studio zero-change eIDS lookup."""
    sha = str(sysml_sha256 or "").strip()
    if not sha:
        return
    pdir = Path(project_dir).resolve()
    _RECENT_PROJECT_DIRS_BY_SHA[sha] = pdir
    _RECENT_PROJECT_DIRS_BY_SHA.move_to_end(sha)
    while len(_RECENT_PROJECT_DIRS_BY_SHA) > _MAX_RECENT_CONFIRM_HINTS:
        _RECENT_PROJECT_DIRS_BY_SHA.popitem(last=False)


def read_confirm_receipt_status(
    project_dir: Path,
    expected_sysml_sha256: str,
) -> dict[str, Any]:
    """Read and verify ``confirm_receipt.json`` against ``expected_sysml_sha256``."""
    rpath = Path(project_dir) / "confirm_receipt.json"
    if not rpath.is_file():
        return {"present": False, "matched": False, "confirmation_mode": "none", "actor": "", "confirmed_at": ""}
    try:
        raw = json.loads(rpath.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {"present": True, "matched": False, "confirmation_mode": "invalid", "actor": "", "confirmed_at": ""}
    if not isinstance(raw, dict):
        return {"present": True, "matched": False, "confirmation_mode": "invalid", "actor": "", "confirmed_at": ""}
    sha = str(raw.get("sysml_sha256") or "").strip()
    exp = str(expected_sysml_sha256 or "").strip()
    if not sha or (exp and sha != exp):
        return {"present": True, "matched": False, "confirmation_mode": "stale", "actor": str(raw.get("actor") or ""), "confirmed_at": str(raw.get("confirmed_at") or "")}
    actor = str(raw.get("actor") or "").strip()
    mode = str(raw.get("confirmation_mode") or "").strip()
    if not mode:
        mode = "auto_loop_pending_human" if actor == "m3_auto_loop" else "human_confirmed"
    return {
        "present": True,
        "matched": True,
        "confirmation_mode": mode,
        "actor": actor,
        "confirmed_at": str(raw.get("confirmed_at") or ""),
        "note": str(raw.get("note") or ""),
    }


def _resolve_confirm_status_for_view(view: EidsView) -> tuple[str, str, str]:
    meta = view.meta or {}
    if "confirmation_mode" in meta:
        return (
            str(meta.get("confirmation_mode") or "").strip(),
            str(meta.get("confirmation_actor") or "").strip(),
            str(meta.get("confirmed_at") or "").strip(),
        )
    src_sha = str(meta.get("source_sha256") or "").strip()
    if not src_sha:
        return "", "", ""

    candidates: list[Path] = []
    hinted = _RECENT_PROJECT_DIRS_BY_SHA.get(src_sha)
    if hinted is not None:
        candidates.append(hinted)
    pkg = str(meta.get("package_name") or "").strip()
    if pkg.startswith("MultirotorUAV_"):
        slug = pkg[len("MultirotorUAV_"):].strip()
        if slug and "/" not in slug and "\\" not in slug and ".." not in slug:
            candidates.append(PROJECTS_ROOT / slug)
            candidates.append(WEEK16_ROOT / "outputs" / "v15_demo_archive" / slug)

    seen: set[str] = set()
    for cdir in candidates:
        key = str(cdir)
        if key in seen or not cdir.is_dir():
            continue
        seen.add(key)
        st = read_confirm_receipt_status(cdir, src_sha)
        if st.get("matched"):
            return (
                str(st.get("confirmation_mode") or ""),
                str(st.get("actor") or ""),
                str(st.get("confirmed_at") or ""),
            )
    return "", "", ""


def evaluate_uav_confirm_eids_hook(view: EidsView) -> list[EidsValidationFinding]:
    """Emit ``EIDS-03-CONFIRM (WARN)`` when current model is only auto-loop confirmed pending human review."""
    mode, actor, confirmed_at = _resolve_confirm_status_for_view(view)
    if mode != "auto_loop_pending_human":
        return []
    eff_actor = actor or "m3_auto_loop"
    return [
        EidsValidationFinding(
            rule_id="EIDS-03-CONFIRM",
            severity="WARN",
            target="confirm_receipt.json",
            message=(
                f"待人工复核确认：当前 model.sysml 仅由自动修复闭环（actor={eff_actor}）暂态确认"
                "（confirmation_mode=auto_loop_pending_human），请人工复核后在 Studio 或 CLI 执行 confirm_design 升级为正式人工确认。"
            ),
            detail=f"confirmation_mode=auto_loop_pending_human, actor={eff_actor}, confirmed_at={confirmed_at}",
        )
    ]


def _collect_decision_rationales(
    project_dir: Path | None,
    *,
    view: EidsView | None = None,
    decision_records: Sequence[dict[str, Any]] | None = None,
) -> list[dict[str, str]]:
    """Collect version/LLM decision rationale entries for formula-safe Excel export."""
    items: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()

    def _add(target: str, action: str, rationale: str) -> None:
        rtxt = str(rationale or "").strip()
        if not rtxt:
            return
        tgt = str(target or "decision").strip()
        act = str(action or "apply_design_decision").strip()
        sig = (tgt, act, rtxt)
        if sig in seen:
            return
        seen.add(sig)
        items.append({"target": tgt, "action": act, "rationale": rtxt})

    if decision_records:
        for rec in decision_records:
            if isinstance(rec, dict):
                _add(
                    str(rec.get("version_id") or rec.get("round") or rec.get("target") or "decision"),
                    str(rec.get("action") or "decision"),
                    str(rec.get("rationale") or ""),
                )

    if view is not None and isinstance((view.meta or {}).get("decision_rationales"), list):
        for rec in view.meta["decision_rationales"]:
            if isinstance(rec, dict):
                _add(
                    str(rec.get("target") or rec.get("version_id") or "decision"),
                    str(rec.get("action") or "decision"),
                    str(rec.get("rationale") or ""),
                )

    if project_dir is not None:
        pdir = Path(project_dir)
        vroot = pdir / "versions"
        if vroot.is_dir():
            for vdir in sorted((p for p in vroot.iterdir() if p.is_dir()), key=lambda p: p.name):
                vm_path = vdir / "version_meta.json"
                if not vm_path.is_file():
                    continue
                try:
                    vm = json.loads(vm_path.read_text(encoding="utf-8-sig"))
                except (OSError, ValueError):
                    continue
                if isinstance(vm, dict) and vm.get("rationale"):
                    _add(
                        str(vm.get("version_id") or vdir.name),
                        str(vm.get("action") or vm.get("reason") or "version"),
                        str(vm.get("rationale") or ""),
                    )
        trace_path = pdir / "m3_design_trace.json"
        if trace_path.is_file():
            try:
                trace = json.loads(trace_path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                trace = None
            if isinstance(trace, dict) and isinstance(trace.get("rounds"), list):
                for rd in trace["rounds"]:
                    if not isinstance(rd, dict):
                        continue
                    dec = rd.get("decision") if isinstance(rd.get("decision"), dict) else {}
                    rat = dec.get("rationale") or rd.get("rationale") or ""
                    if rat:
                        _add(
                            f"round_{rd.get('round_idx', '')}",
                            str(dec.get("action") or rd.get("outcome") or "m3_round"),
                            str(rat),
                        )

    return items


def build_multirotor_eids_policy() -> EidsProjectionPolicy:
    return EidsProjectionPolicy(
        field_catalog=dict(UAV_FIELD_CATALOG),
        unit_categorizer=_categorize_uav_unit,
        domain_hooks=(evaluate_eids_view_interface_rules, evaluate_uav_confirm_eids_hook),
    )


def project_and_check_uav_eids(
    project_dir: Path,
    *,
    write_json: bool = True,
    out_json: Path | None = None,
) -> tuple[EidsResult, EidsView | None, EidsCheckSummary | None]:
    """Project canonical ``model.sysml`` -> ``EidsView``, run EIDS-01/02/03, optionally save JSON."""
    pdir = Path(project_dir)
    if write_json:
        target_json = Path(out_json) if out_json is not None else (pdir / "eids_view.json")
        assert_writable_project_dir(target_json.parent)
    else:
        target_json = None

    sysml_path = pdir / "model.sysml"
    if not sysml_path.is_file():
        return (
            EidsResult(
                status="ERROR",
                error_count=1,
                summary=f"缺少规范源模型：{sysml_path}",
            ),
            None,
            None,
        )

    ensure_parser_warmed(announce=False)
    raw_bytes = sysml_path.read_bytes()
    source_sha = hashlib.sha256(raw_bytes).hexdigest()
    parsed = parse_sysml(raw_bytes.decode("utf-8-sig"))
    ir = extract_generic_ir(parsed)

    judge_path = pdir / "judge.json"
    judge_input = None
    cda_plus20_sensitive = False
    judge_stale = False
    if judge_path.is_file():
        try:
            raw_j = json.loads(judge_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            raw_j = None
        if isinstance(raw_j, dict):
            j_sha = str(
                raw_j.get("model_sha256")
                or (raw_j.get("details") or {}).get("model_sha256")
                or ""
            ).strip()
            if j_sha and j_sha == source_sha:
                judge_input = load_judge_input(raw_j)
                cda_plus20_sensitive = bool((raw_j.get("cda_sensitivity") or {}).get("cda_plus20_sensitive", False))
            else:
                judge_stale = True
    policy = build_multirotor_eids_policy()

    view = project_generic_ir_to_eids(
        ir,
        domain="multirotor_uav",
        judge_metrics=judge_input,
        source_sha256=source_sha,
        policy=policy,
    )
    if judge_stale:
        view.meta["judge_stale"] = True
    if cda_plus20_sensitive:
        view.meta["cda_plus20_sensitive"] = True

    conf_st = read_confirm_receipt_status(pdir, source_sha)
    view.meta["confirmation_mode"] = conf_st["confirmation_mode"]
    view.meta["confirmation_actor"] = conf_st["actor"]
    view.meta["confirmed_at"] = conf_st["confirmed_at"]
    register_project_dir_for_confirm_lookup(pdir, source_sha)

    rationales = _collect_decision_rationales(pdir)
    if rationales:
        view.meta["decision_rationales"] = rationales

    summary = check_eids_view(
        view,
        domain_hooks=policy.domain_hooks,
        attach=True,
        expected_source_sha256=source_sha,
    )

    written_path: Path | None = None
    if target_json is not None:
        written_path = view.write_json(target_json)

    res = EidsResult(
        status=summary.status,
        eids_json_path=written_path,
        error_count=summary.error_count,
        warn_count=summary.warn_count,
        summary=(
            f"无人机 eIDS 体检 {summary.status}：{len(view.units)} 单机 / {len(view.values)} 参数 / "
            f"{len(view.interfaces)} 接口 / {len(view.requirements)} 需求 "
            f"（ERROR={summary.error_count}, WARN={summary.warn_count}）。"
        ),
        details={
            "project_dir": str(pdir.resolve()),
            "schema_version": view.schema_version,
            "domain": view.domain,
            "source_sha256": source_sha,
            "counts": {
                "units": len(view.units),
                "fields": len(view.fields),
                "values": len(view.values),
                "ports": len(view.ports),
                "interfaces": len(view.interfaces),
                "flows": len(view.flows),
                "requirements": len(view.requirements),
                "verification_cases": len(view.verification_cases),
                "trace_links": len(view.trace_links),
            },
            "check": summary.to_dict(),
            "eids_view": view.to_dict(),
        },
    )
    return res, view, summary


def export_eids_xlsx(
    view: EidsView,
    out_path: Path,
    *,
    project_dir: Path | None = None,
    decision_records: Sequence[dict[str, Any]] | None = None,
) -> Path:
    """Export single-unit IDS delivery workbook with 5 structured sheets (formula-injection safe)."""
    target = Path(out_path).resolve()
    assert_writable_project_dir(target.parent)
    target.parent.mkdir(parents=True, exist_ok=True)

    wb = Workbook()
    header_fill = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)

    def _style_header(ws: Any, headers: list[str]) -> None:
        ws.append(headers)
        for cidx in range(1, len(headers) + 1):
            cell = ws.cell(row=1, column=cidx)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center")

    def _safe_row(row: list[Any]) -> list[Any]:
        return [escape_excel_string(v) if isinstance(v, str) else v for v in row]

    field_meta = {f.field_key: f for f in view.fields}

    # Sheet 1: 单机总览
    ws1 = wb.active
    ws1.title = "单机总览"
    _style_header(ws1, ["单机ID", "短名", "类型定义", "分类", "等效数量", "等效成员", "说明"])
    for u in view.units:
        ws1.append(_safe_row([
            u.unit_id,
            u.short_name,
            u.def_name,
            u.category,
            u.equivalent_count,
            ",".join(u.equivalent_members),
            u.doc or u.display_name,
        ]))

    # Sheet 2: 单机参数字典
    ws2 = wb.create_sheet("单机参数字典")
    _style_header(ws2, ["单机ID", "参数键", "中文名", "数值", "单位", "类型", "来源等级", "来源引用", "锁定", "SHA16摘要", "源码行"])
    for v in view.values:
        fm = field_meta.get(v.field_key)
        ws2.append(_safe_row([
            v.unit_id,
            v.field_key,
            fm.display_name if fm else v.field_key,
            v.value_text,
            fm.unit if fm else "",
            v.value_type,
            v.value_origin,
            v.origin_ref,
            v.lock_source if v.locked else "",
            v.value_hash,
            v.source_line,
        ]))

    # Sheet 3: 端口与接口矩阵
    ws3 = wb.create_sheet("端口与接口矩阵")
    _style_header(ws3, ["类型", "编号", "定义/介质", "源端", "目标端", "类别/方向"])
    for p in view.ports:
        ws3.append(_safe_row([
            "PORT",
            p.port_id,
            p.port_def,
            p.unit_id,
            ",".join(p.item_types),
            f"{p.category}/{p.direction}",
        ]))
    for iface in view.interfaces:
        ws3.append(_safe_row([
            "INTERFACE",
            iface.interface_id,
            iface.interface_def,
            f"{iface.source_unit}.{iface.source_port}",
            f"{iface.target_unit}.{iface.target_port}",
            iface.category,
        ]))
    for fl in view.flows:
        src = f"{fl.source_unit}.{fl.source_port}" + (f".{fl.source_feature}" if fl.source_feature else "")
        tgt = f"{fl.target_unit}.{fl.target_port}" + (f".{fl.target_feature}" if fl.target_feature else "")
        ws3.append(_safe_row([
            "FLOW",
            fl.flow_id,
            fl.item_name,
            src,
            tgt,
            "flow",
        ]))

    # Sheet 4: 需求与验证追踪
    ws4 = wb.create_sheet("需求与验证追踪")
    _style_header(ws4, ["需求编号", "需求定义", "说明", "约束表达式", "指标键", "实测值", "裕度", "验证状态", "详情"])
    for r in view.requirements:
        ws4.append(_safe_row([
            r.req_id,
            r.def_name,
            r.doc,
            r.constraint_expr,
            r.judge_metric_key,
            r.measured_value,
            round(r.margin, 5) if isinstance(r.margin, (int, float)) else "",
            r.verify_status,
            r.eval_detail,
        ]))

    # Sheet 5: 体检与接口校核
    ws5 = wb.create_sheet("体检与接口校核")
    _style_header(ws5, ["规则编号", "严重级", "目标对象", "校核说明", "补充详情"])
    ws5.append(_safe_row([
        "META",
        "INFO",
        "model.sysml",
        f"包名={view.meta.get('package_name', '')} | source_sha256={view.meta.get('source_sha256', '')}",
        f"generated_at={view.meta.get('generated_at', '')}",
    ]))
    if not view.validations:
        ws5.append(_safe_row(["SUMMARY", "PASS", "ALL", "全部 EIDS-01 / EIDS-02 / EIDS-03 校核通过（0 ERROR / 0 WARN）。", ""]))
    else:
        for f in view.validations:
            ws5.append(_safe_row([f.rule_id, f.severity, f.target, f.message, f.detail]))

    for item in _collect_decision_rationales(project_dir, view=view, decision_records=decision_records):
        ws5.append(_safe_row([
            "DECISION_RATIONALE",
            "INFO",
            item["target"],
            item["rationale"],
            f"action={item['action']}",
        ]))

    for ws in wb.worksheets:
        for col in ws.columns:
            col_letter = col[0].column_letter
            max_len = max(len(str(c.value or "")) for c in col)
            ws.column_dimensions[col_letter].width = min(max(max_len + 4, 12), 54)

    wb.save(target)
    return target


__all__ = [
    "UAV_FIELD_CATALOG",
    "build_multirotor_eids_policy",
    "evaluate_uav_confirm_eids_hook",
    "export_eids_xlsx",
    "project_and_check_uav_eids",
    "read_confirm_receipt_status",
    "register_project_dir_for_confirm_lookup",
]
