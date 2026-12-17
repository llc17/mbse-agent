"""V13.2 Phase 2: 34-field V2 specification template & full V1/V2 dual-version compatibility tests."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from openpyxl import Workbook, load_workbook

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT.parent), str(ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from week14 import design_contract as contract
from week14 import design_generation as gen
from week14 import design_request as req_mod
from week14 import design_review as review
from week14 import design_runtime as runtime
from week14 import planar_mapping as pm
from week14 import spec_reader as sr
from week14 import v13
from week14 import v13_project_cli as cli
from week14.tests.test_design_contract import _field, _reply
from week14.tests.test_planar_mapping import fixture as _v1_planar_version


V1_REDLINE_SHA256 = "89615D391F4C0CB2D9F80259190A4FB3C464FB0441ECB3902E3221921C4E7E56"

EXPECTED_V2_FIELDS = {
    "任务与整车": [
        "任务说明与完成条件",
        "完成时限或速度要求",
        "连续台阶数",
        "台阶高度",
        "踏步深度",
        "特殊台阶说明",
        "起点、平台与出口",
        "已知车辆质量",
        "任务载荷质量",
        "部件质量明细",
        "整车质心位置（前后位置与高度，可附载荷安放位置）",
        "整车俯仰转动惯量",
        "车身包络、轮距与空间限制",
    ],
    "轮组与机构": [
        "整车轮组与机构拓扑",
        "主轮外径",
        "辅助轮外径",
        "轮轴安装位置（轴距与高低差）",
        "轮组转动惯量",
        "主驱动额定扭矩",
        "辅助驱动额定扭矩",
        "电机峰值、传动与制动补充",
        "摆臂安装位置与臂长",
        "摆臂起始姿态与工作摆角",
        "摆臂驱动扭矩与速度",
        "伸缩长度与行程",
        "伸缩驱动推力与速度",
    ],
    "控制与验证": [
        "驱动与控制策略",
        "机构动作时序与切换",
        "轮胎与楼梯接触表面",
        "轮地摩擦系数",
        "接触刚度、阻尼与试验数据",
        "起步状态",
        "停车、能耗与附加验收要求",
        "指定的建模与仿真设置",
    ],
}


def _v2_planar_version():
    """Convert V1 planar fixture into a full V2 fixed high-nose vehicle candidate + snapshot."""
    version, snapshot = _v1_planar_version()
    v1_rows = {row["字段名"]: row for row in version["整车候选"]["字段清单"]}
    v2_rows = []
    for name, row in v1_rows.items():
        if name in {"小车结构说明", "轮组清单与驱动分配"}:
            continue
        if name == "轮轴安装位置（可填轴距和高低差）":
            new_row = deepcopy(row)
            new_row["字段名"] = "轮轴安装位置（轴距与高低差）"
            v2_rows.append(new_row)
        elif name == "接触参数与试验数据":
            v2_rows.append({
                "字段名": "轮地摩擦系数",
                "候选值": 0.85,
                "单位": "无量纲",
                "来源类别": "用户给定",
                "依据与假设": "干混凝土与橡胶胎摩擦系数实测 0.85",
            })
            v2_rows.append({
                "字段名": "接触刚度、阻尼与试验数据",
                "候选值": "法向等效刚度18.5 kN/m，阻尼0.75 kN·s/m，小滑移过渡尺度0.007 m/s。",
                "单位": "按参数注明单位",
                "来源类别": "用户给定",
                "依据与假设": "给定接触刚度阻尼",
            })
        else:
            v2_rows.append(deepcopy(row))
    v2_rows.insert(0, {
        "字段名": "整车轮组与机构拓扑",
        "候选值": "六轮：前后主轮各一对刚性连接，车头固定高置鼻轮一对。",
        "单位": "文字",
        "来源类别": "用户给定",
        "依据与假设": "给定固定高置鼻轮平面车构型",
    })
    version["整车候选"]["字段清单"] = v2_rows
    return version, snapshot


def _build_minimal_v1_workbook(dest: Path) -> Path:
    """用内置历史 V1 口径构造合法的 46 格 V1 工作簿，仅用于验证历史 V1 只读兼容。"""
    wb = Workbook()
    first_sheet = True
    for sheet_name, (_, col1_header, col3_header) in sr._SHEETS.items():
        ws = wb.active if first_sheet else wb.create_sheet(sheet_name)
        ws.title = sheet_name
        first_sheet = False
        ws.cell(6, 1, col1_header)
        ws.cell(6, 2, "规格字段")
        ws.cell(6, 3, col3_header)
        ws.cell(6, 4, "用户原值 / 原话")
        ws.cell(6, 7, "数据状态")
        ws.cell(6, 9, "来源、假设或选值依据")
        ws.cell(6, 10, "本次用途")
        for row_idx, (field_name, meta) in enumerate(sr._BUILTIN_V1_SPEC[sheet_name].items(), start=7):
            ws.cell(row_idx, 1, meta["requirement"])
            ws.cell(row_idx, 2, field_name)
            ws.cell(row_idx, 3, meta["unit"])
    wb.create_sheet("方案核对")
    wb.save(dest)
    wb.close()
    return dest


class TestV2TemplateAndRedline(unittest.TestCase):
    """V2 34-field template structure, formulas, validations, and V2-only blank template enforcement."""

    def test_v2_is_sole_official_blank_template(self) -> None:
        self.assertTrue(sr.TEMPLATE_V2.is_file())
        self.assertFalse(sr.TEMPLATE_V1.exists())
        self.assertEqual(sr.TEMPLATE.resolve(), sr.TEMPLATE_V2.resolve())
        self.assertEqual(v13.TEMPLATE.resolve(), sr.TEMPLATE_V2.resolve())
        self.assertEqual(review.TEMPLATE.resolve(), sr.TEMPLATE_V2.resolve())
        self.assertEqual(cli.TEMPLATE.resolve(), sr.TEMPLATE_V2.resolve())
        self.assertEqual(v13.TEMPLATE_V2.resolve(), sr.TEMPLATE_V2.resolve())
        self.assertEqual(review.TEMPLATE_V2.resolve(), sr.TEMPLATE_V2.resolve())
        self.assertEqual(cli.TEMPLATE_V2.resolve(), sr.TEMPLATE_V2.resolve())

    def test_v2_template_structure_headers_validations_and_summary_formulas(self) -> None:
        self.assertTrue(sr.TEMPLATE_V2.is_file())
        with ZipFile(sr.TEMPLATE_V2) as zf:
            names = [n.lower() for n in zf.namelist()]
            self.assertFalse(any(n.startswith("xl/externallinks/") for n in names))

        wb = load_workbook(sr.TEMPLATE_V2, data_only=False)
        try:
            self.assertEqual(wb.sheetnames, ["任务与整车", "轮组与机构", "控制与验证", "方案核对"])
            for sname in wb.sheetnames:
                self.assertEqual(wb[sname].sheet_state, "visible")

            # Verify 3 input sheets
            for sname, expected_fields in EXPECTED_V2_FIELDS.items():
                ws = wb[sname]
                self.assertEqual(ws.freeze_panes, "A7")
                self.assertIn("用户给定", str(ws["A4"].value))
                self.assertIn("用户锁定", str(ws["A4"].value))
                actual_fields = [ws.cell(r, 2).value for r in range(7, ws.max_row + 1)]
                self.assertEqual(actual_fields, expected_fields)
                # Zero formulas in input sheets
                for row in ws.iter_rows():
                    for cell in row:
                        self.assertNotEqual(cell.data_type, "f", f"formula found at {sname}!{cell.coordinate}")

            # Verify key C-column options & dropdowns
            ws1 = wb["任务与整车"]
            self.assertEqual(ws1["C14"].value, "kg · 请选择")
            self.assertEqual(ws1["C17"].value, "mm · 均布草案")
            dvs1 = {str(dv.sqref): dv.formula1 for dv in ws1.data_validations.dataValidation}
            self.assertIn("kg · 空车,kg · 含本次载荷", dvs1.get("C14", ""))
            self.assertIn("mm · 按实际分布,mm · 已核对整体均布", dvs1.get("C17", ""))
            self.assertEqual(wb["控制与验证"]["C10"].value, "无量纲")

            # Verify 方案核对 formulas have balanced parens, exact V2 refs, and zero stale refs
            ws_sum = wb["方案核对"]
            sheet_max = {"任务与整车": 19, "轮组与机构": 19, "控制与验证": 14}
            ext_ref_re = re.compile(r"'([^']+)'![A-Z]+(\d+)")
            loc_ref_re = re.compile(r"(?<![A-Za-z0-9_!'])\$?([A-Z]+)\$?(\d+)")
            formula_count = 0
            for row in ws_sum.iter_rows():
                for cell in row:
                    if isinstance(cell.value, str) and cell.value.startswith("="):
                        formula_count += 1
                        val = cell.value
                        self.assertEqual(val.count("("), val.count(")"), f"unbalanced parens at {cell.coordinate}")
                        self.assertEqual(val.count('"') % 2, 0, f"unbalanced quotes at {cell.coordinate}")
                        for s_ref, r_str in ext_ref_re.findall(val):
                            self.assertIn(s_ref, sheet_max)
                            self.assertTrue(7 <= int(r_str) <= sheet_max[s_ref], f"bad ref {s_ref}!{r_str}")
                        cleaned = ext_ref_re.sub("", val)
                        for _, r_str in loc_ref_re.findall(cleaned):
                            self.assertTrue(1 <= int(r_str) <= ws_sum.max_row, f"bad local ref {r_str}")
            self.assertGreater(formula_count, 250)
            # Check all 34 fields appear in 方案核对 rows 17..50
            sum_fields = [ws_sum.cell(r, 2).value for r in range(17, 51)]
            expected_all = [f for fs in EXPECTED_V2_FIELDS.values() for f in fs]
            self.assertEqual(sum_fields, expected_all)
        finally:
            wb.close()


class TestSpecReaderDualVersion(unittest.TestCase):
    """spec_reader dual-version auto-detection, dict key parity, options, errors, and blank-state summary."""

    def test_read_spec_auto_detects_v1_and_v2_with_exact_keys(self) -> None:
        with TemporaryDirectory() as tmp:
            v1_wb = _build_minimal_v1_workbook(Path(tmp) / "historical_v1.xlsx")
            v1 = sr.read_spec(v1_wb)
            v2 = sr.read_spec(sr.TEMPLATE_V2)
            self.assertEqual(len(v1), 46)
            self.assertEqual(len(v2), 34)
            self.assertEqual(sr.detect_spec_version(v1), "v1")
            self.assertEqual(sr.detect_spec_version(v2), "v2")

            expected_keys = {
                "sheet", "field", "unit", "requirement",
                "value", "state", "option", "source", "usage", "filled",
            }
            self.assertTrue(all(set(rec.keys()) == expected_keys for rec in v1))
            self.assertTrue(all(set(rec.keys()) == expected_keys for rec in v2))

            # Official template argument cross-detects cleanly via V2 file + built-in V1 schema
            self.assertEqual(sr.read_spec(sr.TEMPLATE_V2, sr.TEMPLATE_V1), v2)
            self.assertEqual(sr.read_spec(v1_wb, sr.TEMPLATE_V2), v1)
            self.assertEqual(sr.read_spec(sr.TEMPLATE_V2, (sr.TEMPLATE_V1, sr.TEMPLATE_V2)), v2)

            v2_rows = sr.read_spec(sr.TEMPLATE_V2, with_rows=True)
            self.assertTrue(all(set(rec.keys()) == (expected_keys | {"row"}) for rec in v2_rows))

    def test_v2_options_custom_template_strictness_and_mismatch_errors(self) -> None:
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # Valid V2 options
            v2_copy = tmp_path / "v2_filled.xlsx"
            wb = load_workbook(sr.TEMPLATE_V2)
            wb["任务与整车"]["C14"] = "kg · 含本次载荷"
            wb["任务与整车"]["D14"] = 60
            wb["任务与整车"]["C17"] = "mm · 按实际分布"
            wb["控制与验证"]["D10"] = 0.85
            wb["控制与验证"]["G10"] = "用户锁定"
            wb.save(v2_copy)
            wb.close()

            records = sr.read_spec(v2_copy, sr.TEMPLATE_V2)
            by_field = {r["field"]: r for r in records}
            self.assertEqual(by_field["已知车辆质量"]["option"], "kg · 含本次载荷")
            self.assertEqual(by_field["整车质心位置（前后位置与高度，可附载荷安放位置）"]["option"], "mm · 按实际分布")
            self.assertEqual(by_field["轮地摩擦系数"]["value"], 0.85)
            self.assertEqual(by_field["轮地摩擦系数"]["state"], "用户锁定")

            # Tampered V2 field reports clear V2 mismatch (missing/extra)
            v2_bad = tmp_path / "v2_bad.xlsx"
            wb2 = load_workbook(sr.TEMPLATE_V2)
            wb2["控制与验证"]["B10"] = "自定义非法字段"
            wb2.save(v2_bad)
            wb2.close()
            with self.assertRaises(ValueError) as ctx:
                sr.read_spec(v2_bad, sr.TEMPLATE_V2)
            self.assertIn("轮地摩擦系数", str(ctx.exception))
            self.assertIn("自定义非法字段", str(ctx.exception))

            # Non-official custom template validates strictly against that template only
            custom_v1_tpl = _build_minimal_v1_workbook(tmp_path / "custom_v1_tpl.xlsx")
            self.assertEqual(len(sr.read_spec(custom_v1_tpl, custom_v1_tpl)), 46)
            with self.assertRaises(ValueError):
                sr.read_spec(sr.TEMPLATE_V2, custom_v1_tpl)

            # detect_spec_version rejects empty or mixed V1+V2
            with self.assertRaises(ValueError):
                sr.detect_spec_version([])
            with self.assertRaises(ValueError):
                sr.detect_spec_version([
                    {"field": "小车结构说明"},
                    {"field": "整车轮组与机构拓扑"},
                ])

    def test_blank_state_summary_for_v1_and_v2_stair_and_flat(self) -> None:
        with TemporaryDirectory() as tmp:
            v1_wb = _build_minimal_v1_workbook(Path(tmp) / "v1_blank.xlsx")
            v1 = sr.read_spec(v1_wb, with_rows=True)
            v2 = sr.read_spec(sr.TEMPLATE_V2, with_rows=True)

        self.assertEqual(len(sr.blank_state_summary(v1)["missing_required"]), 13)
        self.assertEqual(len(sr.blank_state_summary(v2)["missing_required"]), 12)

        # Flat ground (连续台阶数 = 0) exempts 台阶高度 & 踏步深度
        v1_flat = deepcopy(v1)
        v2_flat = deepcopy(v2)
        for item in v1_flat:
            if item["field"] == "连续台阶数":
                item["value"] = 0
        for item in v2_flat:
            if item["field"] == "连续台阶数":
                item["value"] = 0
        self.assertEqual(len(sr.blank_state_summary(v1_flat)["missing_required"]), 10)  # 11 minus 连续台阶数 itself
        self.assertEqual(len(sr.blank_state_summary(v2_flat)["missing_required"]), 9)   # 10 minus 连续台阶数 itself

        # Explicit state on 连续台阶数 = 0 (already counted as filled, check remaining required count)
        for item in v1_flat:
            if item["field"] == "连续台阶数":
                item["state"] = "用户已给"
        for item in v2_flat:
            if item["field"] == "连续台阶数":
                item["state"] = "用户已给"
        # Plus check pure effective required size: 13 - 2 = 11 for V1, 12 - 2 = 10 for V2 (excluding 连续台阶数 -> 10 & 9)
        self.assertEqual(len(sr.blank_state_summary(v1_flat)["missing_required"]), 10)
        self.assertEqual(len(sr.blank_state_summary(v2_flat)["missing_required"]), 9)

        # Check notices mention V2 core fields
        notices = "\n".join(sr.format_blank_state_notices(v2))
        self.assertIn("轮组与机构!D7「整车轮组与机构拓扑」", notices)
        self.assertIn("轮组与机构!D10「轮轴安装位置（轴距与高低差）」", notices)


class TestV2MappingContractRequestGeneration(unittest.TestCase):
    """planar_mapping, design_contract, design_request, and design_generation V2 compatibility."""

    def test_planar_mapping_v2_fixed_nose_and_friction_modes(self) -> None:
        # 1. V2 scalar 轮地摩擦系数 = 0.85 (无量纲)
        ver, snap = _v2_planar_version()
        mapped = pm.extract_planar_mapping(ver, snap)
        self.assertAlmostEqual(mapped["parameters"]["frictionMu"], 0.85, places=9)
        self.assertEqual(mapped["source"]["frictionMu"]["field"], "轮地摩擦系数")
        self.assertEqual(mapped["source"]["axleXNose"]["field"], "轮轴安装位置（轴距与高低差）")
        self.assertEqual(mapped["source"]["contactK"]["field"], "接触刚度、阻尼与试验数据")

        # 2. V2 text fallback ("静/动摩擦系数 0.85 / 0.72" -> dynamic 0.72)
        ver_txt, snap_txt = _v2_planar_version()
        for row in ver_txt["整车候选"]["字段清单"]:
            if row["字段名"] == "轮地摩擦系数":
                row["候选值"] = "静/动摩擦系数 0.85 / 0.72"
                row["单位"] = "文字"
        mapped_txt = pm.extract_planar_mapping(ver_txt, snap_txt)
        self.assertAlmostEqual(mapped_txt["parameters"]["frictionMu"], 0.72, places=9)
        self.assertIn("动摩擦", mapped_txt["source"]["frictionMu"]["note"])

        # 3. V2 structured 入模数值参数.frictionMu respects confirmation state
        ver_st, snap_st = _v2_planar_version()
        ver_st["整车候选"]["入模数值参数"] = {"frictionMu": 0.78}
        mapped_st = pm.extract_planar_mapping(ver_st, snap_st)
        self.assertAlmostEqual(mapped_st["parameters"]["frictionMu"], 0.78, places=9)
        self.assertTrue(mapped_st["source"]["frictionMu"]["structured"])

        ver_unconf, snap_unconf = _v2_planar_version()
        ver_unconf["整车候选"]["入模数值参数"] = {"frictionMu": 0.78}
        for row in ver_unconf["整车候选"]["字段清单"]:
            if row["字段名"] == "轮地摩擦系数":
                row["来源类别"] = "待核"
                row["候选值"] = None
        with self.assertRaises(pm.PlanarMappingError) as ctx_unconf:
            pm.extract_planar_mapping(ver_unconf, snap_unconf)
        self.assertTrue(any(r["code"] == "missing_or_unconfirmed_field" and r["parameter"] == "frictionMu"
                            for r in ctx_unconf.exception.reasons))

        # 4. Negative topology in V2 fails with unsupported_topology
        ver_neg, snap_neg = _v2_planar_version()
        for row in ver_neg["整车候选"]["字段清单"]:
            if row["字段名"] == "整车轮组与机构拓扑":
                row["候选值"] = "四轮带主动伸缩摆臂构型。"
        with self.assertRaises(pm.PlanarMappingError) as ctx_neg:
            pm.extract_planar_mapping(ver_neg, snap_neg)
        self.assertTrue(any(r["code"] == "unsupported_topology" for r in ctx_neg.exception.reasons))

    def test_design_contract_v2_axle_and_friction_cross_checks(self) -> None:
        cand, entries = _reply()
        # Add V2 axle & friction fields into entries & 字段清单
        v2_axle_entry = {
            contract.FIELD_KEYS["sheet"]: "轮组与机构",
            contract.FIELD_KEYS["row"]: 10,
            contract.FIELD_KEYS["field"]: "轮轴安装位置（轴距与高低差）",
            contract.FIELD_KEYS["requirement"]: "必填 · 几何核心",
            contract.FIELD_KEYS["unit"]: "mm 或文字",
            contract.FIELD_KEYS["option"]: None,
            contract.FIELD_KEYS["value"]: "相对质心坐标：鼻轮(520, 60)、前主轮(220, 0)、后主轮(-260, 0) mm",
            contract.FIELD_KEYS["state"]: "用户锁定",
            contract.FIELD_KEYS["source"]: "CAD",
            contract.FIELD_KEYS["usage"]: "计划入模",
        }
        v2_mu_entry = {
            contract.FIELD_KEYS["sheet"]: "控制与验证",
            contract.FIELD_KEYS["row"]: 10,
            contract.FIELD_KEYS["field"]: "轮地摩擦系数",
            contract.FIELD_KEYS["requirement"]: "选填 · 可委派 AI",
            contract.FIELD_KEYS["unit"]: "无量纲",
            contract.FIELD_KEYS["option"]: None,
            contract.FIELD_KEYS["value"]: 0.85,
            contract.FIELD_KEYS["state"]: "用户锁定",
            contract.FIELD_KEYS["source"]: "实测",
            contract.FIELD_KEYS["usage"]: "计划入模",
        }
        entries.extend([v2_axle_entry, v2_mu_entry])
        cand["字段清单"].extend([
            _field(v2_axle_entry, v2_axle_entry["D 用户原值"], "mm 或文字", "用户给定", "CAD", "计划入模"),
            # Unit "1" must be accepted as compatible with template unit "无量纲"
            _field(v2_mu_entry, 0.85, "1", "用户给定", "实测", "计划入模"),
        ])
        cand["入模数值参数"] = {
            "axleXNose": 0.52, "axleZNose": 0.06,
            "axleXFront": 0.22, "axleZFront": 0.0,
            "axleXRear": -0.26, "axleZRear": 0.0,
            "frictionMu": 0.85,
        }
        res_ok = contract.assess_design(cand, entries)
        self.assertEqual(res_ok["状态"], "可供审阅", res_ok)

        # Mismatched frictionMu & axleZFront must be caught
        cand_bad = deepcopy(cand)
        cand_bad["入模数值参数"]["frictionMu"] = 0.60
        cand_bad["入模数值参数"]["axleZFront"] = 0.18
        res_bad = contract.assess_design(cand_bad, entries)
        self.assertEqual(res_bad["状态"], "设计待澄清")
        joined = "\n".join(res_bad["缺项"])
        self.assertIn("入模数值参数.frictionMu", joined)
        self.assertIn("轮地摩擦系数", joined)
        self.assertIn("入模数值参数.axleZFront", joined)
        self.assertIn("轮轴安装位置（轴距与高低差）", joined)

    def test_design_request_v2_friction_conflicts_and_envelope_no_false_positive(self) -> None:
        fields = [
            {
                "sheet": "控制与验证", "row": 10, "field": "轮地摩擦系数",
                "value": 0.85, "unit": "无量纲", "option": None, "state": "用户锁定",
            },
            {
                "sheet": "任务与整车", "row": 19, "field": "车身包络、轮距与空间限制",
                "value": "整车总长 900 mm，整车总宽 620 mm", "unit": "mm 或文字",
                "option": None, "state": "用户锁定",
            },
        ]
        # Consistent task -> zero conflicts
        self.assertEqual(
            req_mod.locked_conflicts(fields, "轮胎摩擦系数 = 0.85，整车总长 800 mm，摩擦系数 <= 0.70"),
            [],
        )
        # Conflicting frictionMu in task -> detected across synonyms & explicit/implicit unit
        conflicts = req_mod.locked_conflicts(fields, "本次任务：轮胎摩擦系数为 0.60，其余按表。")
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["字段"], "轮地摩擦系数")
        self.assertEqual(conflicts[0]["表内锁定原值"], 0.85)
        self.assertEqual(conflicts[0]["表内单位"], "无量纲")
        self.assertEqual(len(req_mod.locked_conflicts(fields, "静摩擦系数 = 0.70；动摩擦系数 0.65 无量纲")), 2)

    def test_design_generation_v2_generic_friction_and_envelope_extraction(self) -> None:
        ver = {
            "整车候选": {
                "字段清单": [
                    {"字段名": "已知车辆质量", "候选值": 50, "单位": "kg", "来源类别": "用户给定"},
                    {"字段名": "轮地摩擦系数", "候选值": 0.82, "单位": "无量纲", "来源类别": "AI 选值"},
                    {
                        "字段名": "车身包络、轮距与空间限制",
                        "候选值": "整车总长 900 mm，整车总宽 620 mm，前/后轮距 500 mm。",
                        "单位": "mm 或文字",
                        "来源类别": "用户给定",
                    },
                ],
                "所需观测": [],
            }
        }
        res = gen._extract_generic_mapping(ver, {"任务原文": "测试"}, "非固定轴")
        self.assertAlmostEqual(res["parameters"]["frictionMu"], 0.82, places=9)
        self.assertAlmostEqual(res["parameters"]["vehicleLength"], 0.9, places=9)
        self.assertAlmostEqual(res["parameters"]["vehicleWidth"], 0.62, places=9)
        self.assertEqual(res["source"]["vehicleLength"]["field"], "车身包络、轮距与空间限制")

        # Ambiguous / range / upper-bound envelope safely skipped
        for text in (
            "整车总长不超过 900 mm，整车总宽 600~650 mm",
            "整车总长 800 mm（收回），整车总长 950 mm（伸出）；通道净宽 650 mm",
        ):
            ver_amb = deepcopy(ver)
            ver_amb["整车候选"]["字段清单"][2]["候选值"] = text
            res_amb = gen._extract_generic_mapping(ver_amb, {"任务原文": "测试"}, "非固定轴")
            self.assertNotIn("vehicleLength", res_amb["parameters"])
            self.assertNotIn("vehicleWidth", res_amb["parameters"])


class TestV2CliReviewFrictionAndPrompts(unittest.TestCase):
    """v13 new V2 default & --v1, doctor, friction highlight in review --brief & summary card, and prompt rules."""

    def test_v13_new_default_v2_and_v1_flag_and_doctor(self) -> None:
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            projects_root = tmp_path / "projects"

            def run_cli(*argv: str) -> tuple[int, str, str]:
                out, err = StringIO(), StringIO()
                with patch.object(v13, "PROJECTS", projects_root), \
                        patch.object(sys, "argv", ["v13", *argv]), \
                        redirect_stdout(out), redirect_stderr(err):
                    rc = v13.main()
                return rc, out.getvalue(), err.getvalue()

            # Default new -> V2 (34 fields)
            rc, out, err = run_cli("new", "proj_v2", "--need", "正向上 4 级")
            self.assertEqual(rc, 0, out + err)
            v2_fields = sr.read_spec(projects_root / "proj_v2" / v13.FORM)
            self.assertEqual(len(v2_fields), 34)
            self.assertEqual(sr.detect_spec_version(v2_fields), "v2")

            rc_r, out_r, err_r = run_cli("read", "proj_v2")
            self.assertEqual(rc_r, 0, out_r + err_r)
            self.assertIn("本地读表完成：34 项", out_r)
            self.assertIn("有 12 项核心必填格留空", out_r)

            rc_p, out_p, err_p = run_cli("preview", "proj_v2")
            self.assertEqual(rc_p, 0, out_p + err_p)

            rec = cli.resolve_record_dir(projects_root / "proj_v2", None)
            _, req_sha = cli.resolve_preview_id(rec, None)
            _, _, entries = runtime.bound_request(rec, req_sha, v13.TEMPLATE, v13.FORM)
            self.assertEqual(len(entries), 34)

            # --from historical V1 workbook still imports cleanly via built-in V1 schema
            v1_src = _build_minimal_v1_workbook(tmp_path / "legacy_v1.xlsx")
            rc1, out1, err1 = run_cli("new", "proj_v1", "--from", str(v1_src), "--need", "正向上 4 级")
            self.assertEqual(rc1, 0, out1 + err1)
            v1_fields = sr.read_spec(projects_root / "proj_v1" / v13.FORM)
            self.assertEqual(len(v1_fields), 46)
            self.assertEqual(sr.detect_spec_version(v1_fields), "v1")
            rc_r1, out_r1, _ = run_cli("read", "proj_v1")
            self.assertEqual(rc_r1, 0)
            self.assertIn("本地读表完成：46 项", out_r1)

            # Removed --v1 flag is rejected cleanly
            with self.assertRaises(SystemExit) as sys_exit:
                with patch.object(v13, "PROJECTS", projects_root), \
                        patch.object(sys, "argv", ["v13", "new", "bad", "--v1"]), \
                        redirect_stderr(StringIO()):
                    v13.main()
            self.assertNotEqual(sys_exit.exception.code, 0)

        # doctor checks sole official V2 template (no obsolete V1 blank template)
        buf = StringIO()
        with redirect_stdout(buf):
            cli.run_doctor()
        doc_out = buf.getvalue()
        self.assertNotIn("正式空白规格表模板（V1 · 46格）", doc_out)
        self.assertIn("正式空白规格表模板（V2 · 34格）", doc_out)

        buf_miss = StringIO()
        with patch.object(cli, "TEMPLATE_V2", Path(cli.ROOT / "outputs" / "__MISSING_V2__.xlsx")), \
                redirect_stdout(buf_miss):
            rc_miss = cli.run_doctor()
        self.assertEqual(rc_miss, 1)
        self.assertIn("[FAIL] 缺少 正式空白规格表模板（V2 · 34格）", buf_miss.getvalue())

    def test_friction_coefficient_highlight_all_cases_and_zero_hash_mutation(self) -> None:
        # Case 1: V2 user-locked
        c_locked = {
            "字段清单": [{
                "填写页": "控制与验证", "行": 10, "字段名": "轮地摩擦系数",
                "用户原值": 0.85, "候选值": 0.85, "单位": "无量纲",
                "来源类别": "用户给定", "依据与假设": "试验室实测干混凝土",
            }],
            "入模数值参数": {"frictionMu": 0.85},
        }
        v_locked = {"原字段口径": [{"sheet": "控制与验证", "row": 10, "state": "用户锁定"}]}
        h1 = dict(review.friction_coefficient_highlight(c_locked, version=v_locked))
        self.assertIn("0.85", h1["最终取值"])
        self.assertIn("用户锁定", h1["来源类别"])

        # Case 2: V2 AI-selected
        c_ai = {
            "字段清单": [{
                "填写页": "控制与验证", "行": 10, "字段名": "轮地摩擦系数",
                "用户原值": None, "候选值": 0.80, "单位": "无量纲",
                "来源类别": "AI 选值", "依据与假设": "橡胶胎对干混凝土工程经验值 0.80",
            }],
            "入模数值参数": {"frictionMu": 0.80},
        }
        h2 = dict(review.friction_coefficient_highlight(c_ai))
        self.assertIn("0.8", h2["最终取值"])
        self.assertIn("AI 选值", h2["来源类别"])
        self.assertIn("工程经验值", h2["依据与假设"])

        # Case 3: Multibody M1 default 0.90 when omitted
        c_m1 = {
            "字段清单": [],
            "入模数值参数": {
                "轮组": [{"id": "frontMain", "名称": "前主轮组", "挂载点": "车架", "dx": 0.2, "dz": 0.0, "radius": 0.12, "wheelInertia": 0.02}],
            },
        }
        h3 = dict(review.friction_coefficient_highlight(c_m1))
        self.assertIn("0.90", h3["最终取值"])
        self.assertIn("M1", h3["来源类别"])

        # Case 4: Per-wheel override
        c_ov = {
            "字段清单": [],
            "入模数值参数": {
                "frictionMu": 0.85,
                "轮组": [
                    {"id": "frontMain", "名称": "前主轮", "frictionMu": 0.75},
                    {"id": "rearMain", "名称": "后主轮"},
                ],
            },
        }
        h4 = dict(review.friction_coefficient_highlight(c_ov))
        self.assertIn("0.85", h4["最终取值"])
        self.assertIn("前主轮(frontMain)=0.75", h4["最终取值"])

        # Case 5: Pending (待核)
        c_pend = {
            "字段清单": [{
                "填写页": "控制与验证", "行": 10, "字段名": "轮地摩擦系数",
                "用户原值": None, "候选值": None, "单位": "无量纲",
                "来源类别": "待核", "待核影响": "湿滑瓷砖摩擦系数需实测",
            }],
        }
        h5 = dict(review.friction_coefficient_highlight(c_pend))
        self.assertIn("待核", h5["来源类别"])
        self.assertIn("湿滑瓷砖", h5["待核影响"])

        # Case 6: V1 fallback
        c_v1 = {
            "字段清单": [{
                "填写页": "控制与验证", "行": 10, "字段名": "接触参数与试验数据",
                "用户原值": None, "候选值": "法向刚度 60 kN/m，阻尼 1200 N·s/m，摩擦系数 0.78",
                "单位": "按参数注明单位", "来源类别": "AI 推算", "依据与假设": "按干混凝土橡胶胎取值",
            }],
        }
        h6 = dict(review.friction_coefficient_highlight(c_v1))
        self.assertIn("0.78", h6["最终取值"])
        self.assertIn("AI 推算", h6["来源类别"])

        # Case 7: Summary card renders [轮地摩擦系数核对]
        card = review.render_design_summary_card("test_v2", c_ai, {"状态": "可供审阅", "缺项": []})
        self.assertIn("[轮地摩擦系数核对]", card)
        self.assertIn("0.8", card)

        # Case 8: End-to-end V2 CLI review --brief displays highlight AND keeps saved display hashes 100% intact
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            projects_root = tmp_path / "projects"

            def run_cli(*argv: str) -> tuple[int, str, str]:
                out, err = StringIO(), StringIO()
                with patch.object(v13, "PROJECTS", projects_root), \
                        patch.object(sys, "argv", ["v13", *argv]), \
                        redirect_stdout(out), redirect_stderr(err):
                    rc = v13.main()
                return rc, out.getvalue(), err.getvalue()

            v2_xlsx = tmp_path / "v2_mu.xlsx"
            wb = load_workbook(sr.TEMPLATE_V2)
            wb["控制与验证"]["D10"] = 0.84
            wb["控制与验证"]["G10"] = "用户锁定"
            wb.save(v2_xlsx)
            wb.close()

            self.assertEqual(run_cli("new", "v2_rev", "--from", str(v2_xlsx), "--need", "平地测试")[0], 0)
            self.assertEqual(run_cli("preview", "v2_rev")[0], 0)
            proj_dir = projects_root / "v2_rev"
            rec = cli.resolve_record_dir(proj_dir, None)
            _, req_sha = cli.resolve_preview_id(rec, None)
            _, _, entries = runtime.bound_request(rec, req_sha, v13.TEMPLATE, v13.FORM)

            cand, _ = _reply()
            cand["字段清单"] = [
                _field(
                    row,
                    row["D 用户原值"] if row["B 字段"] == "轮地摩擦系数" else None,
                    row["模板单位或口径"],
                    "用户给定" if row["B 字段"] == "轮地摩擦系数" else "未指定",
                    "原表锁定实测值" if row["B 字段"] == "轮地摩擦系数" else None,
                    row["J 用途"] or ("计划入模" if row["B 字段"] == "轮地摩擦系数" else None),
                )
                for row in entries
            ]
            cand["入模数值参数"] = {"frictionMu": 0.84, "bodyMass": 55.0, "求解器": "DASSL"}
            fx = tmp_path / "v2_reply.json"
            fx.write_bytes(req_mod.json_bytes({
                "id": "v2-review-test",
                "choices": [{"finish_reason": "stop", "message": {
                    "role": "assistant", "content": json.dumps(cand, ensure_ascii=False),
                }}],
            }))
            rc_d, out_d, err_d = run_cli("design", "v2_rev", "--fixture", str(fx))
            self.assertEqual(rc_d, 0, out_d + err_d)

            rc_b, out_b, err_b = run_cli("review", "v2_rev", "--brief")
            self.assertEqual(rc_b, 0, out_b + err_b)
            self.assertIn("[轮地摩擦系数核对]", out_b)
            self.assertIn("0.84", out_b)
            self.assertIn("用户锁定", out_b)

            # Verify zero mutation to display files & SHA-256 verification passes
            did = cli.resolve_design_id(proj_dir, None)
            plan_dir = req_mod.locate_saved(proj_dir / "设计审阅", "方案", did)
            before_hashes = {
                p.name: sha256(p.read_bytes()).hexdigest()
                for p in plan_dir.iterdir() if p.is_file()
            }
            review._display(proj_dir / "设计审阅", did)
            rc_b2, out_b2, _ = run_cli("review", "v2_rev", "--brief")
            self.assertEqual(rc_b2, 0)
            self.assertIn("[轮地摩擦系数核对]", out_b2)
            after_hashes = {
                p.name: sha256(p.read_bytes()).hexdigest()
                for p in plan_dir.iterdir() if p.is_file()
            }
            self.assertEqual(before_hashes, after_hashes)

    def test_completion_rules_prompt_covers_v2_and_v1_compat(self) -> None:
        text = v13.RULES.read_text(encoding="utf-8-sig")
        for token in (
            "爬楼小车规格表-V2.xlsx",
            "爬楼小车规格表.xlsx",
            "整车轮组与机构拓扑",
            "车身包络、轮距与空间限制",
            "整车质心位置（前后位置与高度，可附载荷安放位置）",
            "轮轴安装位置（轴距与高低差）",
            "电机峰值、传动与制动补充",
            "轮地摩擦系数",
            "接触刚度、阻尼与试验数据",
            "停车、能耗与附加验收要求",
            "frictionMu",
            "自然语言",
            "唯一归口",
        ):
            self.assertIn(token, text, f"missing V2 rule token: {token}")


if __name__ == "__main__":
    unittest.main()
