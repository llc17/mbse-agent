"""V13.1 上线前 5 项 P2 打磨离线回归与边界单测（0 API）。"""

from __future__ import annotations

import builtins
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
import math
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

import design_contract as contract
import design_request as req_mod
import design_review as review
import design_tools as tools
import multibody_mapping as mbm
import multibody_schema as schema
import v13
import v13_project_cli as cli
from week14.tests.test_design_contract import _field, _reply


def _auth_args(**overrides):
    base = dict(
        model="deepseek-flash",
        requests=8,
        repairs=2,
        single_input=600000,
        max_output=None,
        timeout=1800,
        fee="1.00",
        hours=4.0,
        parse_limit=3,
        compile_limit=3,
        simulate_limit=3,
        parse_timeout=180,
        compile_timeout=600,
        simulate_timeout=900,
        proposal=None,
        reason="P2 边界单测",
        approval_note="批准",
        yes=True,
        force=False,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _make_multibody_4wheel_with_legacy_axles() -> dict:
    """模拟例 2：纯 4 轮多体 + 平铺旧平面轴位/轮径键（口径与轮组[].dx/dz 不同）。"""
    return {
        "俯仰惯量口径": "轮组锁定",
        "bodyMass": 24.0,
        "pitchInertia": 1.6,
        "initialBodyX": 0.0,
        "initialBodyZ": 0.14,
        # 故意保留与轮组[].dx=±0.21, dz=0 不同口径的旧平面轴位/轮径/轮惯量键
        "axleXFront": 0.22,
        "axleZFront": -0.03,
        "axleXRear": -0.22,
        "axleZRear": -0.03,
        "axleXNose": 0.45,
        "axleZNose": 0.08,
        "radiusMain": 0.14,
        "radiusNose": 0.07,
        "wheelInertiaMain": 0.02,
        "wheelInertiaNose": 0.004,
        "轮组": [
            {
                "id": "front",
                "名称": "前主轮组",
                "挂载点": "车架",
                "dx": 0.21,
                "dz": 0.0,
                "radius": 0.14,
                "wheelInertia": 0.02,
                "driven": True,
                "torqueLimit": 32.0,
                "wheelMass": 1.4,
            },
            {
                "id": "rear",
                "名称": "后主轮组",
                "挂载点": "车架",
                "dx": -0.21,
                "dz": 0.0,
                "radius": 0.14,
                "wheelInertia": 0.02,
                "driven": True,
                "torqueLimit": 32.0,
                "wheelMass": 1.4,
            },
        ],
        "机构": [],
        "地形": {
            "类型": "纯上",
            "firstRiserX": 1.0,
            "rises": [0.10, 0.11, 0.10, 0.09],
            "gaps": [0.28, 0.28, 0.28],
        },
        "contactK": 8.0e4,
        "contactC": 1200.0,
        "frictionMu": 0.9,
        "gravity": 9.81,
        "stop_time_s": 20.0,
        "output_interval_s": 0.01,
        "max_step_s": 0.002,
        "tolerance": 1e-6,
        "求解器": "DASSL",
    }


def _make_classic_planar_with_terrain_only() -> dict:
    """模拟经典 V13Planar（含自定义地形、无轮组与机构）。"""
    return {
        "俯仰惯量口径": "轮组锁定",
        "bodyMass": 85.0,
        "pitchInertia": 7.987,
        "radiusMain": 0.12,
        "radiusNose": 0.07,
        "axleXNose": 0.54,
        "axleZNose": 0.07,
        "axleXFront": 0.22,
        "axleZFront": 0.0,
        "axleXRear": -0.23,
        "axleZRear": 0.0,
        "wheelInertiaNose": 0.022,
        "wheelInertiaMain": 0.128,
        "torqueLimitMain": 40.0,
        "torqueLimitNose": 17.0,
        "initialBodyX": 0.0,
        "initialBodyZ": 0.12,
        "地形": {
            "类型": "双向对称",
            "firstRiserX": 1.0,
            "landingRun": 1.5,
            "stepCount": 4,
            "stepRise": 0.15,
            "stepRun": 0.28,
        },
        "contactK": 8.0e4,
        "contactC": 1200.0,
        "frictionMu": 0.9,
        "stop_time_s": 60.0,
        "output_interval_s": 0.01,
        "max_step_s": 0.002,
        "tolerance": 1e-5,
        "求解器": "DASSL",
    }


def _make_swing_arm_params(
    *,
    arm_dx: float = 0.22,
    arm_dz: float | None = 0.0,
    include_nose_local_torque: bool = True,
    nose_driven: bool = True,
    extra_top: dict | None = None,
) -> dict:
    arm: dict = {
        "id": "swingArm",
        "名称": "前置转动摆臂",
        "类型": "转动摆臂",
        "挂载点": "车架",
        "dx": 0.26,
        "dz": 0.04,
        "armDx": arm_dx,
        "phiMinDeg": -30.0,
        "phiMaxDeg": 45.0,
        "phiInitDeg": 15.0,
        "maxTorque": 35.0,
        "maxOmega": 1.5,
        "armMass": 1.6,
    }
    if arm_dz is not None:
        arm["armDz"] = arm_dz

    nose_wheel: dict = {
        "id": "noseWheel",
        "名称": "摆臂鼻轮",
        "挂载点": "swingArm",
        "radius": 0.07,
        "wheelInertia": 0.004,
        "driven": nose_driven,
        "wheelMass": 0.7,
    }
    if include_nose_local_torque and nose_driven:
        nose_wheel["torqueLimit"] = 14.0

    params: dict = {
        "俯仰惯量口径": "轮组锁定",
        "bodyMass": 40.0,
        "pitchInertia": 2.4,
        "initialBodyX": 0.0,
        "initialBodyZ": 0.12,
        "轮组": [
            nose_wheel,
            {
                "id": "frontMain",
                "名称": "前主轮",
                "挂载点": "车架",
                "dx": 0.22,
                "dz": 0.0,
                "radius": 0.12,
                "wheelInertia": 0.015,
                "driven": True,
                "torqueLimit": 40.0,
                "wheelMass": 1.2,
            },
            {
                "id": "rearMain",
                "名称": "后主轮",
                "挂载点": "车架",
                "dx": -0.22,
                "dz": 0.0,
                "radius": 0.12,
                "wheelInertia": 0.015,
                "driven": True,
                "torqueLimit": 40.0,
                "wheelMass": 1.2,
            },
        ],
        "机构": [arm],
        "地形": {"类型": "平地", "z": 0.0},
        "contactK": 6.0e4,
        "contactC": 1200.0,
        "frictionMu": 0.9,
        "gravity": 9.81,
        "stop_time_s": 10.0,
        "output_interval_s": 0.01,
        "max_step_s": 0.002,
        "tolerance": 1e-6,
        "求解器": "DASSL",
    }
    if extra_top:
        params.update(extra_top)
    return params


class TestP2_1BriefReviewHidesRedundantPlanarKeys(unittest.TestCase):
    """P2-1：多体模式 review --brief 隐藏冗余旧平面轴位/轮径键，经典平面与完整 Excel 零回归。"""

    def test_format_model_param_rows_brief_vs_full_and_classic_planar(self):
        mb_params = _make_multibody_4wheel_with_legacy_axles()

        # 1. 多体 brief 模式：隐藏冗余旧平面轴位/轮径/轮惯量数值，输出单行清晰说明
        rows_brief = dict(
            schema.format_model_param_rows(
                mb_params, contract.MODEL_PARAM_SPEC, hide_redundant_planar_keys=True
            )
        )
        veh_brief = rows_brief["整车与接触参数"]
        for key in (
            "axleXFront", "axleZFront", "axleXRear", "axleZRear",
            "axleXNose", "axleZNose", "radiusMain", "radiusNose",
            "wheelInertiaMain", "wheelInertiaNose",
        ):
            self.assertNotIn(f"{key} (", veh_brief)
        self.assertNotIn("-0.03 m", veh_brief)
        self.assertIn("bodyMass (整车总质量) = 24 kg", veh_brief)
        self.assertIn("冗余旧平面轴位键", rows_brief)
        note = rows_brief["冗余旧平面轴位键"]
        self.assertIn("已由上方结构化「轮组」为准", note)
        self.assertIn("axleXFront", note)
        self.assertIn("radiusMain", note)

        # 2. 多体完整模式（默认 False，服务 Excel 与终端审阅.txt SHA-256 兼容）：完整保留
        rows_full = dict(schema.format_model_param_rows(mb_params, contract.MODEL_PARAM_SPEC))
        self.assertNotIn("冗余旧平面轴位键", rows_full)
        self.assertIn("axleXFront (前主轮轴相对质心 X) = 0.22 m", rows_full["整车与接触参数"])
        self.assertIn("axleZFront (前主轮轴相对质心 Z) = -0.03 m", rows_full["整车与接触参数"])

        # 3. 多体无冗余旧键时，不输出多余提示行
        clean_mb = {k: v for k, v in mb_params.items() if k not in schema.REDUNDANT_PLANAR_WHEEL_KEYS}
        rows_clean = dict(
            schema.format_model_param_rows(
                clean_mb, contract.MODEL_PARAM_SPEC, hide_redundant_planar_keys=True
            )
        )
        self.assertNotIn("冗余旧平面轴位键", rows_clean)

        # 4. 经典 V13Planar 仅含「地形」（无「轮组」）：绝不隐藏旧平面轴位/轮径键
        planar_terrain = _make_classic_planar_with_terrain_only()
        rows_planar_t = dict(
            schema.format_model_param_rows(
                planar_terrain, contract.MODEL_PARAM_SPEC, hide_redundant_planar_keys=True
            )
        )
        self.assertNotIn("冗余旧平面轴位键", rows_planar_t)
        self.assertIn("axleXFront (前主轮轴相对质心 X) = 0.22 m", rows_planar_t["整车与接触参数"])
        self.assertIn("radiusMain (主轮半径) = 0.12 m", rows_planar_t["整车与接触参数"])

        # 5. 纯平铺旧平面参数（无结构化键）：逐字保持不变
        pure_flat = {k: v for k, v in planar_terrain.items() if k != "地形"}
        self.assertEqual(
            schema.format_model_param_rows(pure_flat, contract.MODEL_PARAM_SPEC, hide_redundant_planar_keys=True),
            schema.format_model_param_rows(pure_flat, contract.MODEL_PARAM_SPEC, hide_redundant_planar_keys=False),
        )

    def test_end_to_end_cli_review_brief_multibody_vs_classic_planar(self):
        with TemporaryDirectory(dir=ROOT, prefix="tp21_") as tmp:
            tmp_path = Path(tmp)
            projects_root = tmp_path / "projects"

            def run_v13(*argv: str) -> tuple[int, str, str]:
                out, err = StringIO(), StringIO()
                with patch.object(v13, "PROJECTS", projects_root), \
                        patch.object(sys, "argv", ["v13", *argv]), \
                        redirect_stdout(out), redirect_stderr(err):
                    rc = v13.main()
                return rc, out.getvalue(), err.getvalue()

            def publish_and_review(proj_name: str, model_params: dict) -> tuple[str, Path, str]:
                rc_new, out_new, err_new = run_v13("new", proj_name, "--need", f"P2-1测试：{proj_name}")
                self.assertEqual(rc_new, 0, out_new + err_new)
                rc_prev, out_prev, err_prev = run_v13("preview", proj_name)
                self.assertEqual(rc_prev, 0, out_prev + err_prev)

                proj_dir = projects_root / proj_name
                record = cli.resolve_record_dir(proj_dir, None)
                _, req_sha = cli.resolve_preview_id(record, None)
                _, _, entries = v13.bound_request(record, req_sha, v13.TEMPLATE, v13.FORM)

                cand, _ = _reply()
                cand["字段清单"] = [
                    _field(row, None, row["模板单位或口径"], "未指定", None, row["J 用途"]) for row in entries
                ]
                cand["入模数值参数"] = model_params
                fx = tmp_path / f"{proj_name}.json"
                fx.write_bytes(req_mod.json_bytes({
                    "id": f"p21-{proj_name}",
                    "choices": [{"finish_reason": "stop", "message": {
                        "role": "assistant", "content": json.dumps(cand, ensure_ascii=False),
                    }}],
                }))
                rc_des, out_des, err_des = run_v13("design", proj_name, "--fixture", str(fx))
                self.assertEqual(rc_des, 0, out_des + err_des)
                rc_br, out_br, err_br = run_v13("review", proj_name, "--brief")
                self.assertEqual(rc_br, 0, out_br + err_br)
                did = cli.resolve_design_id(proj_dir, None)
                plan_dir = req_mod.locate_saved(proj_dir / "设计审阅", "方案", did)
                return out_br, plan_dir, did

            # Case A: 多体模式 --brief 隐藏旧平面轴位数值，但落盘 Excel 与终端摘录仍完整且哈希验真通过
            out_mb, plan_mb, did_mb = publish_and_review("p21_mb", _make_multibody_4wheel_with_legacy_axles())
            self.assertIn("已由上方结构化「轮组」为准", out_mb)
            self.assertNotIn("axleXFront (前主轮轴相对质心 X)", out_mb)
            self.assertNotIn("axleZFront (前主轮轴相对质心 Z)", out_mb)
            self.assertNotIn("radiusMain (主轮半径)", out_mb)
            self.assertIn("dx=0.21, dz=0 m", out_mb)
            # 完整落盘件保持无损且 _display() SHA-256 校验通过
            review._display(projects_root / "p21_mb" / "设计审阅", did_mb)
            full_txt = (plan_mb / review.TERMINAL).read_text(encoding="utf-8")
            self.assertIn("axleXFront (前主轮轴相对质心 X) = 0.22 m", full_txt)
            wb = load_workbook(plan_mb / review.WORKBOOK, read_only=True)
            try:
                excel_text = "\n".join(
                    str(c.value) for row in wb["设计参数"].iter_rows() for c in row if c.value is not None
                )
                self.assertIn("axleXFront (前主轮轴相对质心 X) = 0.22 m", excel_text)
            finally:
                wb.close()

            # Case B: 经典 V13Planar（仅地形）--brief 保留全部旧平面轴位与轮径键
            out_pl, _, did_pl = publish_and_review("p21_planar", _make_classic_planar_with_terrain_only())
            self.assertNotIn("冗余旧平面轴位键", out_pl)
            self.assertIn("axleXFront (前主轮轴相对质心 X) = 0.22 m", out_pl)
            self.assertIn("radiusMain (主轮半径) = 0.12 m", out_pl)
            review._display(projects_root / "p21_planar" / "设计审阅", did_pl)


class TestP2_2TopLevelFriendlyExceptions(unittest.TestCase):
    """P2-2：v13.py 顶层捕获 sqlite3.Error / KeyError / OverflowError / McpError / ExceptionGroup 且不吐 traceback。"""

    def _run_main_raising(self, exc: BaseException) -> tuple[int, str, str]:
        out, err = StringIO(), StringIO()
        with patch.object(v13, "run_doctor", side_effect=exc), \
                patch.object(sys, "argv", ["v13", "doctor"]), \
                redirect_stdout(out), redirect_stderr(err):
            rc = v13.main()
        return rc, out.getvalue(), err.getvalue()

    def test_v13_does_not_eagerly_import_mcp(self):
        # 确认模块源码顶层没有静态导入 mcp（零重型启动开销）
        src = (ROOT / "v13.py").read_text(encoding="utf-8")
        self.assertNotRegex(src, r"(?m)^\s*(?:import\s+mcp\b|from\s+mcp\b)")

    def test_sqlite_key_overflow_and_mcp_errors_return_friendly_chinese(self):
        # 1. sqlite3.Error
        rc, out, err = self._run_main_raising(sqlite3.OperationalError("database is locked"))
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn("SQLite", err)
        self.assertIn("database is locked", err)
        self.assertNotIn("Traceback", err)

        # 2. KeyError
        rc, out, err = self._run_main_raising(KeyError("模型"))
        self.assertEqual(rc, 1)
        self.assertIn("缺少必需字段", err)
        self.assertIn("模型", err)
        self.assertNotIn("Traceback", err)

        # 3. OverflowError
        rc, out, err = self._run_main_raising(OverflowError("date value out of range"))
        self.assertEqual(rc, 1)
        self.assertIn("超出允许范围", err)
        self.assertIn("date value out of range", err)
        self.assertNotIn("Traceback", err)

        # 4. Stub McpError（模拟无 mcp 依赖或未导入 mcp 模块场景）
        class McpError(Exception):
            def __init__(self, msg: str, code: int = -32001):
                super().__init__(msg)
                self.error = SimpleNamespace(code=code, message=msg)

        with patch.dict(sys.modules, {"mcp": None, "mcp.shared.exceptions": None}):
            rc, out, err = self._run_main_raising(McpError("Request timed out", code=-32001))
        self.assertEqual(rc, 1)
        self.assertIn("MCP", err)
        self.assertIn("-32001", err)
        self.assertIn("Request timed out", err)
        self.assertNotIn("Traceback", err)

        # 5. 若本地环境安装了 mcp，同步验证真实 mcp.shared.exceptions.McpError
        try:
            from mcp.shared.exceptions import McpError as RealMcpError
            from mcp.types import ErrorData
        except ImportError:
            RealMcpError = None
            ErrorData = None
        if RealMcpError is not None and ErrorData is not None:
            real_err = RealMcpError(ErrorData(code=-32603, message="real mcp server failure"))
            rc, _, err = self._run_main_raising(real_err)
            self.assertEqual(rc, 1)
            self.assertIn("MCP", err)
            self.assertIn("real mcp server failure", err)
            self.assertNotIn("Traceback", err)

    def test_exception_group_and_base_exception_group_flattening(self):
        eg_cls = getattr(builtins, "ExceptionGroup", None)
        beg_cls = getattr(builtins, "BaseExceptionGroup", None)
        if eg_cls is None or beg_cls is None:
            self.skipTest("Python < 3.11 without ExceptionGroup")

        class McpError(Exception):
            pass

        # 1. 单项嵌套 ExceptionGroup 包裹 McpError
        nested_single = eg_cls("outer", [eg_cls("inner", [McpError("stdio closed")])])
        rc, _, err = self._run_main_raising(nested_single)
        self.assertEqual(rc, 1)
        self.assertIn("MCP", err)
        self.assertIn("stdio closed", err)
        self.assertNotIn("Traceback", err)

        # 2. 多项混合 ExceptionGroup（含重复去重）
        multi = eg_cls("taskgroup failed", [
            ValueError("源码清单无效"),
            sqlite3.DatabaseError("file is not a database"),
            KeyError("截止UTC"),
            ValueError("源码清单无效"),
        ])
        rc, _, err = self._run_main_raising(multi)
        self.assertEqual(rc, 1)
        self.assertIn("3 项异常", err)
        self.assertIn("源码清单无效", err)
        self.assertIn("SQLite", err)
        self.assertIn("截止UTC", err)
        self.assertNotIn("Traceback", err)

        # 3. 纯 KeyboardInterrupt 的 BaseExceptionGroup 返回 130 且不吐 traceback
        kb_group = beg_cls("cancelled", [KeyboardInterrupt()])
        rc, _, err = self._run_main_raising(kb_group)
        self.assertEqual(rc, 130)
        self.assertIn("用户中断", err)
        self.assertNotIn("Traceback", err)

        # 4. SystemExit 不得被静默吞掉（含直接抛出与 BaseExceptionGroup 包装）
        with self.assertRaises(SystemExit) as cm_direct:
            self._run_main_raising(SystemExit(2))
        self.assertEqual(cm_direct.exception.code, 2)
        with self.assertRaises(SystemExit) as cm_group:
            self._run_main_raising(beg_cls("exit", [SystemExit(2)]))
        self.assertEqual(cm_group.exception.code, 2)


class TestP2_3ActiveAuxWheelNoSilentMainTorqueFallback(unittest.TestCase):
    """P2-3：主动辅助轮省略局部 torqueLimit 时绝不静默继承 torqueLimitMain。"""

    def test_active_main_wheels_still_inherit_torque_limit_main(self):
        # 纯 4 轮主动主轮省略局部 torqueLimit -> 正常回退 torqueLimitMain
        params = _make_multibody_4wheel_with_legacy_axles()
        params["torqueLimitMain"] = 36.0
        for w in params["轮组"]:
            w.pop("torqueLimit")
        cand, entries = _reply()
        cand["入模数值参数"] = params
        self.assertEqual(contract.assess_design(cand, entries), {"状态": "可供审阅", "缺项": []})
        req = mbm.extract_multibody_mapping({"整车候选": cand})
        self.assertAlmostEqual(req["parameters"]["front_torqueLimit"], 36.0)
        self.assertAlmostEqual(req["parameters"]["rear_torqueLimit"], 36.0)
        self.assertIn("torqueLimitMain=36.0", req["source"]["front_torqueLimit"]["quote"])

    def test_active_aux_wheel_rejects_silent_main_fallback_across_all_aux_categories(self):
        # 构造 4 类典型主动辅助轮（均省略局部 torqueLimit，仅顶层有 torqueLimitMain=40.0）：
        # (a) 机构挂载主动鼻轮；(b) 显式 role="auxiliary" 车架轮；(c) 车架命名 nose/鼻轮；(d) 车架高置无名轮 (>2组)
        base_4w = {
            "俯仰惯量口径": "轮组锁定",
            "bodyMass": 42.0,
            "pitchInertia": 2.5,
            "initialBodyX": 0.0,
            "initialBodyZ": 0.12,
            "torqueLimitMain": 40.0,
            "轮组": [
                {"id": "frontMain", "名称": "前主轮", "挂载点": "车架", "dx": 0.22, "dz": 0.0, "radius": 0.12, "wheelInertia": 0.015, "driven": True, "wheelMass": 1.2},
                {"id": "rearMain", "名称": "后主轮", "挂载点": "车架", "dx": -0.22, "dz": 0.0, "radius": 0.12, "wheelInertia": 0.015, "driven": True, "wheelMass": 1.2},
            ],
            "地形": {"类型": "平地", "z": 0.0},
        }

        cases = [
            (
                "mechanism_mounted",
                _make_swing_arm_params(include_nose_local_torque=False, extra_top={"torqueLimitMain": 40.0}),
                "noseWheel",
            ),
            (
                "explicit_role_auxiliary",
                {
                    **deepcopy(base_4w),
                    "轮组": [
                        {"id": "midSupport", "名称": "中间支承轮", "角色": "辅助轮", "挂载点": "车架", "dx": 0.0, "dz": 0.0, "radius": 0.12, "wheelInertia": 0.008, "driven": True, "wheelMass": 0.8},
                        *deepcopy(base_4w["轮组"]),
                    ],
                },
                "midSupport",
            ),
            (
                "named_chassis_nose",
                {
                    **deepcopy(base_4w),
                    "轮组": [
                        {"id": "nose", "名称": "固定鼻轮", "挂载点": "车架", "dx": 0.48, "dz": 0.07, "radius": 0.07, "wheelInertia": 0.004, "driven": True, "wheelMass": 0.7},
                        *deepcopy(base_4w["轮组"]),
                    ],
                },
                "nose",
            ),
            (
                "unnamed_elevated_chassis_wheel",
                {
                    **deepcopy(base_4w),
                    "轮组": [
                        {"id": "wHighFront", "名称": "前置高轮", "挂载点": "车架", "dx": 0.46, "dz": 0.06, "radius": 0.07, "wheelInertia": 0.004, "driven": True, "wheelMass": 0.7},
                        *deepcopy(base_4w["轮组"]),
                    ],
                },
                "wHighFront",
            ),
        ]

        for label, params, aux_id in cases:
            with self.subTest(category=label):
                cand, entries = _reply()
                cand["入模数值参数"] = deepcopy(params)
                res = contract.assess_design(cand, entries)
                self.assertEqual(res["状态"], "设计待澄清", res)
                self.assertTrue(
                    any(aux_id in msg and "torqueLimitMain" in msg and "torqueLimitNose" in msg for msg in res["缺项"]),
                    res["缺项"],
                )
                with self.assertRaisesRegex(mbm.MultibodyMappingError, rf"{aux_id}.*torqueLimitMain"):
                    mbm.extract_multibody_mapping({"整车候选": cand})

                # 若 torqueLimitNose == 0（非正值），同样拒绝静默继承 torqueLimitMain
                cand_zero = deepcopy(cand)
                cand_zero["入模数值参数"]["torqueLimitNose"] = 0
                with self.assertRaisesRegex(mbm.MultibodyMappingError, rf"{aux_id}.*torqueLimitMain"):
                    mbm.extract_multibody_mapping({"整车候选": cand_zero})

                # 若无 torqueLimitMain 也无局部/辅助全局上限，extract_multibody_mapping 同样拒绝
                cand_no_global = deepcopy(cand)
                cand_no_global["入模数值参数"].pop("torqueLimitMain", None)
                with self.assertRaisesRegex(mbm.MultibodyMappingError, rf"{aux_id}.*torqueLimit"):
                    mbm.extract_multibody_mapping({"整车候选": cand_no_global})

    def test_active_aux_wheel_uses_aux_global_or_local_and_passive_or_explicit_main_allowed(self):
        # 1. 提供顶层 torqueLimitNose=15.0（同时有 torqueLimitMain=40.0）-> 辅轮拿 15.0，主轮拿 40.0
        params_nose_global = _make_swing_arm_params(
            include_nose_local_torque=False,
            extra_top={"torqueLimitMain": 40.0, "torqueLimitNose": 15.0},
        )
        params_nose_global["轮组"][1].pop("torqueLimit")
        params_nose_global["轮组"][2].pop("torqueLimit")
        cand, entries = _reply()
        cand["入模数值参数"] = params_nose_global
        self.assertEqual(contract.assess_design(cand, entries), {"状态": "可供审阅", "缺项": []})
        req = mbm.extract_multibody_mapping({"整车候选": cand})
        self.assertAlmostEqual(req["parameters"]["noseWheel_torqueLimit"], 15.0)
        self.assertAlmostEqual(req["parameters"]["frontMain_torqueLimit"], 40.0)
        self.assertAlmostEqual(req["parameters"]["rearMain_torqueLimit"], 40.0)
        self.assertIn("torqueLimitNose=15.0", req["source"]["noseWheel_torqueLimit"]["quote"])

        # 2. 提供顶层 torqueLimitAux=11.0（且同时存在 torqueLimitNose=17.0）：非鼻轮名辅轮取 torqueLimitAux，鼻轮取 torqueLimitNose
        params_both = _make_swing_arm_params(
            include_nose_local_torque=False,
            extra_top={"torqueLimitMain": 40.0, "torqueLimitNose": 17.0, "torqueLimitAux": 11.0},
        )
        params_both["轮组"].append({
            "id": "tailRoller", "名称": "尾部辅助支轮", "角色": "辅助轮",
            "挂载点": "车架", "dx": -0.42, "dz": 0.05, "radius": 0.06, "wheelInertia": 0.003,
            "driven": True, "wheelMass": 0.5,
        })
        cand_both, entries_both = _reply()
        cand_both["入模数值参数"] = params_both
        self.assertEqual(contract.assess_design(cand_both, entries_both), {"状态": "可供审阅", "缺项": []})
        req_both = mbm.extract_multibody_mapping({"整车候选": cand_both})
        self.assertAlmostEqual(req_both["parameters"]["noseWheel_torqueLimit"], 17.0)
        self.assertAlmostEqual(req_both["parameters"]["tailRoller_torqueLimit"], 11.0)
        self.assertIn("torqueLimitAux=11.0", req_both["source"]["tailRoller_torqueLimit"]["quote"])

        # 3. 局部 torqueLimit 优先于顶层 torqueLimitNose 与 torqueLimitMain
        params_local = _make_swing_arm_params(
            include_nose_local_torque=True,
            extra_top={"torqueLimitMain": 40.0, "torqueLimitNose": 17.0},
        )
        req_local = mbm.extract_multibody_mapping({"整车候选": {"入模数值参数": params_local}})
        self.assertAlmostEqual(req_local["parameters"]["noseWheel_torqueLimit"], 14.0)

        # 4. 从动辅助轮（driven=False）省略局部 torqueLimit 不受阻断
        params_passive = _make_swing_arm_params(
            include_nose_local_torque=False,
            nose_driven=False,
            extra_top={"torqueLimitMain": 40.0},
        )
        cand_p, entries_p = _reply()
        cand_p["入模数值参数"] = params_passive
        self.assertEqual(contract.assess_design(cand_p, entries_p), {"状态": "可供审阅", "缺项": []})
        req_p = mbm.extract_multibody_mapping({"整车候选": cand_p})
        self.assertNotIn("noseWheel_torqueLimit", req_p["parameters"])

        # 5. 机构挂载轮显式标注 角色="主轮" 时，按主轮口径允许继承 torqueLimitMain
        params_mech_main = _make_swing_arm_params(
            include_nose_local_torque=False,
            extra_top={"torqueLimitMain": 40.0},
        )
        params_mech_main["轮组"][0]["角色"] = "主轮"
        cand_mm, entries_mm = _reply()
        cand_mm["入模数值参数"] = params_mech_main
        self.assertEqual(contract.assess_design(cand_mm, entries_mm), {"状态": "可供审阅", "缺项": []})
        req_mm = mbm.extract_multibody_mapping({"整车候选": cand_mm})
        self.assertAlmostEqual(req_mm["parameters"]["noseWheel_torqueLimit"], 40.0)

        # 6. 契约提示词同步包含明确指引
        self.assertIn("绝不静默继承 `torqueLimitMain`", contract.REPLY_FORMAT)


class TestP2_4RevoluteZeroArmLengthGuard(unittest.TestCase):
    """P2-4：禁止 RevoluteActuator（转动摆臂）同时设置 armDx=0 且 armDz=0。"""

    def test_zero_and_near_zero_revolute_arm_rejected(self):
        bad_cases = (
            ("explicit_zero_zero", 0.0, 0.0),
            ("zero_with_default_armdz", 0.0, None),
            ("sub_tolerance_tiny", 5e-7, -5e-7),
        )
        for label, adx, adz in bad_cases:
            with self.subTest(case=label):
                cand, entries = _reply()
                cand["入模数值参数"] = _make_swing_arm_params(arm_dx=adx, arm_dz=adz)
                res = contract.assess_design(cand, entries)
                self.assertEqual(res["状态"], "设计待澄清", res)
                self.assertTrue(
                    any("armDx" in msg and "armDz" in msg and "不能同时为 0" in msg for msg in res["缺项"]),
                    res["缺项"],
                )
                with self.assertRaisesRegex(mbm.MultibodyMappingError, "armDx.*armDz.*不能同时为 0"):
                    mbm.extract_multibody_mapping({"整车候选": cand})

    def test_nonzero_revolute_arm_orientations_allowed(self):
        good_cases = (
            ("vertical_arm_dx0_dz_pos", 0.0, 0.18),
            ("rearward_arm_dx_neg_dz0", -0.20, 0.0),
            ("diagonal_arm", 0.15, -0.08),
        )
        for label, adx, adz in good_cases:
            with self.subTest(case=label):
                cand, entries = _reply()
                cand["入模数值参数"] = _make_swing_arm_params(arm_dx=adx, arm_dz=adz)
                # 调整初态高度防止竖直/斜向摆臂末端初态埋地
                cand["入模数值参数"]["机构"][0]["phiInitDeg"] = 0.0
                cand["入模数值参数"]["机构"][0]["dz"] = 0.12
                self.assertEqual(contract.assess_design(cand, entries), {"状态": "可供审阅", "缺项": []})
                req = mbm.extract_multibody_mapping({"整车候选": cand})
                self.assertAlmostEqual(req["parameters"]["swingArm_armDx"], adx)
                self.assertAlmostEqual(req["parameters"]["swingArm_armDz"], adz)

        self.assertIn("`armDx` 与 `armDz` 不能同时为 0", contract.REPLY_FORMAT)


class TestP2_5AuthorizeValidationBoundsAndFiniteHours(unittest.TestCase):
    """P2-5：authorize 前置校验工具次数/超时 >= 1、hours 有限正数防溢出及费用/输出边界。"""

    def test_rejects_invalid_tool_limits_timeouts_hours_fee_requests_max_output_without_dirty_file(self):
        bad_cases = [
            # 工具次数 < 1 或非整型
            ("parse_limit_0", {"parse_limit": 0}, "parse-limit"),
            ("compile_limit_neg", {"compile_limit": -1}, "compile-limit"),
            ("simulate_limit_0", {"simulate_limit": 0}, "simulate-limit"),
            ("parse_limit_bool", {"parse_limit": True}, "parse-limit"),
            ("compile_limit_float", {"compile_limit": 1.5}, "compile-limit"),
            # 工具超时 < 1 或非整型或溢出
            ("parse_timeout_0", {"parse_timeout": 0}, "parse-timeout"),
            ("compile_timeout_neg", {"compile_timeout": -5}, "compile-timeout"),
            ("simulate_timeout_0", {"simulate_timeout": 0}, "simulate-timeout"),
            ("simulate_timeout_bool", {"simulate_timeout": False}, "simulate-timeout"),
            ("compile_timeout_huge", {"compile_timeout": 10**20}, "compile-timeout"),
            # hours 非有限 / <= 0 / 超出日期溢出
            ("hours_inf", {"hours": float("inf")}, "hours"),
            ("hours_neg_inf", {"hours": float("-inf")}, "hours"),
            ("hours_nan", {"hours": float("nan")}, "hours"),
            ("hours_zero", {"hours": 0.0}, "hours"),
            ("hours_neg", {"hours": -1.5}, "hours"),
            ("hours_1e20", {"hours": 1e20}, "超出有效日期范围"),
            ("hours_1e9", {"hours": 1e9}, "超出有效日期范围"),
            ("hours_bool", {"hours": True}, "hours"),
            # 请求/纠错/输入/API 超时/费用/输出上限
            ("requests_0", {"requests": 0}, "requests"),
            ("requests_bool", {"requests": True}, "requests"),
            ("repairs_neg", {"repairs": -1}, "repairs"),
            ("single_input_small", {"single_input": 9999}, "single-input"),
            ("timeout_small", {"timeout": 59}, "timeout"),
            ("timeout_huge", {"timeout": 10**20}, "timeout"),
            ("fee_inf", {"fee": "inf"}, "费用上限无效"),
            ("fee_neg_inf", {"fee": "-inf"}, "费用上限无效"),
            ("fee_nan", {"fee": "nan"}, "费用上限无效"),
            ("fee_zero", {"fee": "0"}, "费用上限无效"),
            ("fee_neg", {"fee": "-2.5"}, "费用上限无效"),
            ("fee_bool", {"fee": True}, "费用上限无效"),
            ("fee_absurd", {"fee": "1e12"}, "费用上限过大"),
            ("max_output_0", {"max_output": 0}, "单次输出上限须为"),
            ("max_output_neg", {"max_output": -100}, "单次输出上限须为"),
            ("max_output_bool", {"max_output": True}, "单次输出上限须为"),
        ]

        with TemporaryDirectory() as tmp:
            for label, overrides, pattern in bad_cases:
                with self.subTest(case=label):
                    project = Path(tmp) / f"proj_{label}"
                    project.mkdir()
                    with self.assertRaisesRegex(ValueError, pattern):
                        cli.run_authorize(_auth_args(**overrides), project)
                    self.assertFalse(
                        (project / "执行授权" / "共享预算.json").exists(),
                        f"dirty 共享预算.json written for {label}",
                    )

    def test_valid_minimum_bounds_pass_authorize_and_tool_authority(self):
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            projects_root = tmp_path / "projects"
            project = projects_root / "最小合法预算"
            project.mkdir(parents=True)
            args = _auth_args(
                requests=1,
                repairs=0,
                single_input=10000,
                timeout=60,
                fee="0.25",
                hours=0.5,
                parse_limit=1,
                compile_limit=1,
                simulate_limit=1,
                parse_timeout=1,
                compile_timeout=1,
                simulate_timeout=1,
            )
            with redirect_stdout(StringIO()):
                rc = cli.run_authorize(args, project)
            self.assertEqual(rc, 0)
            shared_path = project / "执行授权" / "共享预算.json"
            self.assertTrue(shared_path.is_file())
            shared = json.loads(shared_path.read_bytes())
            self.assertEqual(shared["解析次数"], 1)
            self.assertEqual(shared["编译次数"], 1)
            self.assertEqual(shared["仿真次数"], 1)
            self.assertEqual(shared["解析超时秒"], 1)
            self.assertEqual(shared["编译超时秒"], 1)
            self.assertEqual(shared["仿真超时秒"], 1)
            # 下游 design_tools.tool_authority 直接验收通过
            auth, _, _ = tools.tool_authority(project)
            self.assertEqual(auth["编号"], shared["编号"])

    def test_cli_authorize_inf_huge_hours_and_zero_tool_limits_no_traceback(self):
        cli_cases = [
            ("hours_inf", ["--hours", "inf"]),
            ("hours_nan", ["--hours", "nan"]),
            ("hours_1e20", ["--hours", "1e20"]),
            ("parse_limit_0", ["--parse-limit", "0"]),
            ("simulate_timeout_0", ["--simulate-timeout", "0"]),
            ("fee_inf", ["--fee", "inf"]),
        ]
        with TemporaryDirectory() as tmp:
            projects_root = Path(tmp) / "projects"
            for label, extra_flags in cli_cases:
                with self.subTest(case=label):
                    proj = projects_root / f"cli_{label}"
                    proj.mkdir(parents=True)
                    out, err = StringIO(), StringIO()
                    with patch.object(v13, "PROJECTS", projects_root), \
                            patch.object(sys, "argv", ["v13", "authorize", proj.name, "--yes", *extra_flags]), \
                            redirect_stdout(out), redirect_stderr(err):
                        rc = v13.main()
                    self.assertEqual(rc, 1, out.getvalue() + err.getvalue())
                    self.assertIn("错误：", err.getvalue())
                    self.assertNotIn("Traceback", err.getvalue())
                    self.assertFalse((proj / "执行授权" / "共享预算.json").exists())


if __name__ == "__main__":
    unittest.main()
