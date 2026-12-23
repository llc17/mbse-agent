"""S2-A Offline Full-Pipeline Unit Tests (ZERO API calls, ZERO network).

Covers every S2-A requirement in ``V14-第二阶段实现计划.md``:
1. G4: Mandatory V14 wheel contract fields (``部件编号`` & ``每轮额定扭矩``) with V13 fixture compat.
2. G5: Equivalent-group connection rebuild & studio-modified ``字段清单`` tagging without rewriting
   combined text, passing ``assess_design`` on exported design.
3. G6: 3-tier first-time Modelica generation routing (planar free / wheel-only multibody AI default
   with opt-in free generic control / mechanism multibody AI-only).
4. G8 + G13: Unique ``共享预算.json`` defaults (US$2.00 / 40 reqs / 3 repairs per action / 72h),
   read-only legacy ``控制重写预算.json`` fallback, 3-directory merged accounting, cross-directory
   unresolved-slot blocking & manual check steps, and ``is_confirmed_unsent_failure`` auto-release.
5. G9: ``rewrite_control_sections`` forwards ``user_control_spec`` (from ``spec_audit.json``
   ``field_sources``) and ``diagnostics_feedback`` into initial & repair prompts.
6. G12: Auto ``build-sysml`` after ``design``, all 4 review guardrails re-run on SysML-exported
   design, bidirectional ``correct-design`` with "工作台修改清单" + user locked-value interception
   + auto re-build on pass, and confirmation blocking on concrete clarifications.
7. ``v14_pipeline.py`` state machine, ``v14_chat.py`` Chinese numbered menu (Enter runs free only,
   paid requires explicit confirmation), and Section 4 S2-A CLI command table alignment.
"""

from __future__ import annotations

import argparse
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest

import v14
from v14_chat import V14ChatShell
from v14_core import (
    design_followup,
    design_http,
    v13_project_cli,
    v14_project_base,
)
from v14_core.design_contract import assess_design
from v14_core.design_request import json_bytes, prepare_preview
from v14_core.multibody_assembly import build_multibody_skeleton
from v14_core.multibody_mapping import extract_multibody_mapping
from v14_core.multibody_schema import SYSML_AUTHORITATIVE_TAG, is_sysml_authoritative_row
from v14_core.v14_budget import (
    LEGACY_CONTROL_BUDGET_REL_PATH,
    SHARED_BUDGET_REL_PATH,
    collect_merged_usage,
    inspect_shared_budget,
)
from v14_core.v14_control_rewrite import (
    RECORDS_REL_DIR,
    extract_user_control_spec,
    get_control_rewrite_usage,
    rewrite_control_sections,
    write_control_rewrite_budget,
)
from v14_core.v14_pipeline import (
    format_project_status_text,
    inspect_project_state,
)
from v14_core.v14_review_sync import (
    BASELINE_DIR_NAME,
    auto_build_sysml_from_draft,
    check_locked_values_preserved,
    collect_user_locked_values,
    compute_studio_modifications,
    export_design_from_sysml,
    load_project_entries,
    run_v14_review_guardrails,
)
from v14_core.v14_workflow import (
    check_v14_sources,
    confirm_v14_project,
    generate_v14_modelica,
)
from v14_sysml.extractor import extract_ir
from v14_sysml.parser import parse_sysml, warmup_parser
from v14_sysml.patcher import PatchEdit, patch_project_files

WEEK15_DIR = Path(__file__).resolve().parent.parent
GOLDEN_OUT = WEEK15_DIR / "outputs" / "m1-golden"
GOLDEN_FIX = WEEK15_DIR / "tests" / "fixtures" / "golden_designs"
REF_MO = WEEK15_DIR / "tests" / "fixtures" / "v13_reference_mo"
FOUR_WHEEL_XLSX = WEEK15_DIR / "outputs" / "新拟参数表_四轮极简留空V2" / "四轮巡检_极简留空_V2.xlsx"
FOUR_WHEEL_NEED = WEEK15_DIR / "outputs" / "新拟参数表_四轮极简留空V2" / "四轮巡检_极简留空_任务需求.txt"


def setUpModule() -> None:
    warmup_parser()


def _make_chat_envelope(payload_obj: dict, *, prompt_tokens: int = 1000, completion_tokens: int = 400) -> bytes:
    env = {
        "id": "mock-s2a-001",
        "object": "chat.completion",
        "model": "deepseek-flash",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": json.dumps(payload_obj, ensure_ascii=False),
                },
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }
    return json.dumps(env, ensure_ascii=False).encode("utf-8")


def _valid_wheel_control(wheel_ids: list[str], extra_vars: str = "", extra_eqs: str = "") -> tuple[str, str]:
    vlines = ["  Real vTargetRamp;"]
    elines = ["  vTargetRamp = speedTarget * noEvent(min(1.0, max(0.0, time / 1.0)));"]
    for wid in wheel_ids:
        vlines.extend([
            f"  Real {wid}_fnFilt(start=0.0, fixed=true);",
            f"  V13ControlPrimitives.TractionWheelDrive drv_{wid}(",
            f"    radius={wid}_radius,",
            f"    torqueLimit={wid}_torqueLimit,",
            f"    frictionMu={wid}_frictionMu,",
            "    maxFrictionUtil=0.85,",
            "    kpVel=300.0,",
            "    kvSpin=40.0,",
            "    minAirborneTorque=0.5,",
            "    fnRef=50.0,",
            "    smoothWidth=1.0);",
        ])
        elines.extend([
            f"  der({wid}_fnFilt) = ({wid}.contactNormal - {wid}_fnFilt) / 0.05;",
            f"  drv_{wid}.vTarget = vTargetRamp;",
            f"  drv_{wid}.vActual = {wid}.vx;",
            f"  drv_{wid}.omegaCW = {wid}.omegaCW;",
            f"  drv_{wid}.fn = {wid}_fnFilt;",
            f"  {wid}_cmdTorque = drv_{wid}.torque;",
        ])
    if extra_vars:
        vlines.append(extra_vars)
    if extra_eqs:
        elines.append(extra_eqs)
    return "\n".join(vlines), "\n".join(elines)


def _write_completed_slot(
    slot: Path,
    *,
    action: str,
    budget_id: str,
    prompt_tokens: int,
    completion_tokens: int,
    in_rate: str = "0.30",
    out_rate: str = "1.20",
) -> None:
    slot.mkdir(parents=True, exist_ok=True)
    req_bytes = b'{"model":"deepseek-flash","messages":[]}'
    req_sha = sha256(req_bytes).hexdigest()
    raw_bytes = _make_chat_envelope(
        {"ok": True},
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
    )
    raw_sha = sha256(raw_bytes).hexdigest()
    launch = {
        "动作": action,
        "预算编号": budget_id,
        "共享预算编号": budget_id,
        "请求SHA256": req_sha,
        "启动UTC": datetime.now(timezone.utc).isoformat(),
        "费用保守预留USD": "0.10",
        "执行授权": {
            "动作": action,
            "模型": "deepseek-flash",
            "输入上限": prompt_tokens,
            "输出上限": completion_tokens,
            "输入单价USD每百万": in_rate,
            "输出单价USD每百万": out_rate,
        },
    }
    (slot / "出站请求.json").write_bytes(req_bytes)
    (slot / "启动.json").write_bytes(json_bytes(launch))
    resp = slot / "响应"
    resp.mkdir(exist_ok=True)
    (resp / "原始回复.json").write_bytes(raw_bytes)
    (resp / "HTTP.json").write_bytes(
        json_bytes({
            "HTTP状态": 200,
            "请求SHA256": req_sha,
            "原始回复SHA256": raw_sha,
            "响应UTC": datetime.now(timezone.utc).isoformat(),
        })
    )


def _build_valid_v14_four_wheel_candidate(entries: list[dict]) -> dict:
    """Build a strictly contract-compliant V14 four-wheel candidate matching ``四轮巡检_极简留空_V2.xlsx``."""
    ai_defaults: dict[str, tuple[str, object, str, str]] = {
        "完成时限或速度要求": ("未指定", None, "s 或 m/s", "表内与任务原文均未给业务时限或最低速度。"),
        "特殊台阶说明": ("不适用", None, "文字", "8 级等阶楼梯，无特殊台阶。"),
        "起点、平台与出口": ("AI 选值", "首级立面 x=0 m，下层平地起步 x=-0.80 m，顶部平台长 2.0 m（高度 0.80 m）。", "文字", "满足起步与顶台续行 1.5 m。"),
        "部件质量明细": ("AI 推算", "车架含电池 18 kg，单轮总成 3.0 kg×4（每轴双轮 6.0 kg），载荷 20 kg，合计 50 kg。", "kg 或文字", "满足总重 50 kg 守恒。"),
        "整车质心位置（前后位置与高度，可附载荷安放位置）": ("AI 选值", "相对主轴中点 x=0 mm、z=0 mm（离地 210 mm），20 kg 载荷低置中央。", "mm · 均布草案", "与用户给定主轴中心同高一致。"),
        "整车俯仰转动惯量": ("AI 推算", 4.8, "kg·m²", "按 50 kg 整车（L=1.22 m、H=0.42 m）锁定口径初算。"),
        "车身包络、轮距与空间限制": ("AI 选值", "长 1220 mm × 宽 580 mm × 高 440 mm，前后轮距 500 mm，车架底面离地 80 mm。", "mm 或文字", "包覆 790 mm 轴距与 420 mm 主轮。"),
        "辅助轮外径": ("不适用", None, "mm", "极简四轮构型无辅助轮。"),
        "轮组转动惯量": ("AI 推算", "每轴双轮 0.132 kg·m²（单轮 3.0 kg、R=0.21 m，按均布圆盘 I=0.5*m*r²）。", "kg·m²", "初设近似，待实物核实。"),
        "辅助驱动额定扭矩": ("不适用", None, "N·m", "无辅助轮。"),
        "电机峰值、传动与制动补充": ("AI 选值", "轮毂直驱，峰值按 1.5 倍额定（52.5 N·m/轮）作选型目标，电机制动限幅 ±35 N·m/轮。", "N·m / 比值 / 文字", "仅以额定扭矩入模。"),
        "摆臂安装位置与臂长": ("不适用", None, "mm 或文字", "无摆臂机构。"),
        "摆臂起始姿态与工作摆角": ("不适用", None, "° 或文字", "无摆臂机构。"),
        "摆臂驱动扭矩与速度": ("不适用", None, "N·m / rad/s", "无摆臂机构。"),
        "伸缩长度与行程": ("不适用", None, "mm", "无伸缩机构。"),
        "伸缩驱动推力与速度": ("不适用", None, "N / mm/s / W", "无伸缩机构。"),
        "机构动作时序与切换": ("不适用", None, "文字", "纯轮构型无活动机构。"),
        "轮地摩擦系数": ("AI 选值", 0.90, "无量纲", "高附着橡胶胎与干燥混凝土楼梯初设摩擦系数。"),
        "接触刚度、阻尼与试验数据": ("AI 选值", "k=2.0e5 N/m，c=500 N·s/m，slipScale=0.01 m/s。", "按参数注明单位", "标准刚性惩罚接触初设。"),
        "起步状态": ("AI 选值", "下层平地 x=-0.80 m、z=0.21 m、pitch=0 rad 静止起步，四轮着地。", "文字", "贴地静止起步。"),
        "停车、能耗与附加验收要求": ("AI 选值", "不要求末端急停；记录机械能、驱动功、耗散能与能量相对残差 <= 1e-3。", "文字", "按工程可信红线记录。"),
        "指定的建模与仿真设置": ("AI 选值", "DASSL 求解器，stop_time_s=60 s，output_interval_s=0.01 s，max_step_s=0.001 s，tolerance=1e-6。", "文字", "覆盖 8 级爬升与顶台续行 1.5 m。"),
    }

    field_list = []
    for e in entries:
        fname = e["B 字段"]
        state = e.get("G 用户状态")
        raw_val = e.get("D 用户原值")
        raw_unit = e.get("C 所选口径") or e.get("模板单位或口径") or ""
        # V2 default when G is None: filled D -> 用户给定, blank D -> AI 补全 / 不适用
        is_user_given = (state in ("用户锁定", "用户已给")) or (state is None and raw_val is not None)
        if is_user_given:
            extra_basis = e.get("I 本次依据") or "本次表内给定"
            if fname == "驱动与控制策略":
                extra_basis = "保留 D 原策略；控制律 tau=35*clamp((0.15-v_rim)/0.05,-1,+1) N·m/轮（欠速正扭矩、超速负扭矩）。"
            field_list.append({
                "填写页": e["填写页"],
                "行": e["行"],
                "字段名": fname,
                "用户原值": raw_val,
                "来源类别": "用户给定",
                "候选值": raw_val,
                "单位": raw_unit,
                "依据与假设": extra_basis,
                "用途": e.get("J 用途") or "本次设计",
                "待核影响": None,
            })
        elif fname in ai_defaults:
            src_cat, cand_v, u_str, basis = ai_defaults[fname]
            field_list.append({
                "填写页": e["填写页"],
                "行": e["行"],
                "字段名": fname,
                "用户原值": raw_val,
                "来源类别": src_cat,
                "候选值": cand_v,
                "单位": raw_unit if src_cat != "不适用" else None,
                "依据与假设": basis if src_cat != "未指定" else None,
                "用途": (e.get("J 用途") or "本次设计") if src_cat not in ("不适用", "未指定") else None,
                "待核影响": None,
            })
        elif state == "不适用":
            field_list.append({
                "填写页": e["填写页"],
                "行": e["行"],
                "字段名": fname,
                "用户原值": raw_val,
                "来源类别": "不适用",
                "候选值": None,
                "单位": None,
                "依据与假设": "本方案不适用",
                "用途": None,
                "待核影响": None,
            })
        else:
            field_list.append({
                "填写页": e["填写页"],
                "行": e["行"],
                "字段名": fname,
                "用户原值": raw_val,
                "来源类别": "未指定",
                "候选值": None,
                "单位": None,
                "依据与假设": None,
                "用途": None,
                "待核影响": None,
            })

    return {
        "任务摘要": "四轮全驱刚性车架巡检小车（空车 30 kg + 载荷 20 kg = 总重 50 kg）从下层平地静止起步，沿 +x 连续正向上 8 级等阶楼梯（高 100 mm、深 300 mm）并在顶部平台继续前行 1.5 m。",
        "业务时限": "未指定",
        "最低速度": "未指定",
        "字段清单": field_list,
        "需澄清事项": [],
        "适用条件与未知": [
            {
                "事项": "二维平面动力学近似",
                "影响": "仅验证二维纵向越障动力学，不代表三维转弯与实车认证。",
                "适用条件": "直线上下楼工况。",
            }
        ],
        "整车设计": {
            "部件": [
                {
                    "编号": "P1",
                    "名称": "刚性车架与载荷总成",
                    "数量": 1,
                    "安装位置": "整车质心位于前后主轴中点 x=0 m、z=0 m（起步离地 0.21 m），中央承载 20 kg 载荷。",
                    "依据": "用户给定空车 30 kg 与载荷 20 kg。",
                },
                {
                    "编号": "P2",
                    "名称": "前主驱动轮组",
                    "数量": 2,
                    "安装位置": "前轴左右双主轮，轮心相对质心 x=+0.395 m、z=0 m，外径 420 mm（R=0.21 m）。",
                    "依据": "用户给定主轴距 790 mm 与主轮外径 420 mm。",
                },
                {
                    "编号": "P3",
                    "名称": "后主驱动轮组",
                    "数量": 2,
                    "安装位置": "后轴左右双主轮，轮心相对质心 x=-0.395 m、z=0 m，外径 420 mm（R=0.21 m）。",
                    "依据": "用户给定主轴距 790 mm 与主轮外径 420 mm。",
                },
            ],
            "连接": [
                {
                    "编号": "J1",
                    "端点": ["P1", "P2"],
                    "端点端口": ["frontMount", "hub"],
                    "关节类型": "转动副",
                    "转轴与自由度": "绕横向 y 轴，1 个连续转动自由度。",
                    "驱动与反作用": "主动驱动，每轮额定 35 N·m（前轴双轮合计 70 N·m），反作用力矩作用于 P1。",
                    "连接与运动": "P2 绕 P1 前轴自由滚动，无悬架与转向自由度。",
                    "安装与限位": "轴心相对质心 x=+0.395 m、z=0 m，无机械角限位。",
                    "依据": "用户给定四轮独立全驱与刚性车架。",
                },
                {
                    "编号": "J2",
                    "端点": ["P1", "P3"],
                    "端点端口": ["rearMount", "hub"],
                    "关节类型": "转动副",
                    "转轴与自由度": "绕横向 y 轴，1 个连续转动自由度。",
                    "驱动与反作用": "主动驱动，每轮额定 35 N·m（后轴双轮合计 70 N·m），反作用力矩作用于 P1。",
                    "连接与运动": "P3 绕 P1 后轴自由滚动，无悬架与转向自由度。",
                    "安装与限位": "轴心相对质心 x=-0.395 m、z=0 m，无机械角限位。",
                    "依据": "用户给定四轮独立全驱与刚性车架。",
                },
            ],
            "空间布置": [
                {
                    "涉及部件": ["P1", "P2", "P3"],
                    "基准": "以地面为 z=0、首级立面为 x=0、整车前后轴中点为车体局部原点。",
                    "位置与范围": "初始质心 x=-0.80 m、z=0.21 m；前轮心 x=+0.395 m、后轮心 x=-0.395 m（相对质心），半径 0.21 m；8 级楼梯每级高 0.10 m、深 0.30 m，顶台高 0.80 m。",
                    "依据": "用户给定轴距 790 mm、主轮外径 420 mm 与 8 级楼梯几何。",
                },
            ],
            "质量与惯量": [
                {
                    "涉及部件": ["P1", "P2", "P3"],
                    "计重口径": "含载总质量 50 kg（空车 30 kg + 载荷 20 kg）；前/后轮组各 6.0 kg 用于多体子体扣除。",
                    "质量与质心惯量": "整车总质量 50 kg，质心相对主轴中心 x=0、z=0，轮组锁定俯仰惯量 4.8 kg·m²；前后轮组各 6.0 kg、自转惯量 0.132 kg·m²。",
                    "依据": "总重由表内给定，轮组质量与惯量为 AI 工程初算。",
                },
            ],
            "驱动与工作方式": [
                {
                    "任务阶段": "平地起步与连续上 8 级楼梯及顶台续行 1.5 m",
                    "作用对象": ["P2", "P3"],
                    "动作与条件": "四轮按轮缘线速度负反馈闭环驱动，目标 0.15 m/s，每轮 tau=35*clamp((0.15-v_rim)/0.05,-1,+1) N·m（欠速正扭矩、超速负扭矩），每轴双轮限幅 ±70 N·m。",
                    "依据": "用户给定温和正向轮速闭环与每轮 35 N·m 额定扭矩。",
                },
            ],
            "仿真表达": [
                {
                    "对象": ["P1"],
                    "模型表达": "V13MultiBody.Chassis2D 纵垂俯仰平面刚体。",
                    "设计或近似": "总质量 50 kg、锁定俯仰惯量 4.8 kg·m²，自动扣除子体质量与 Steiner 惯量。",
                    "依据": "通用多体后端。",
                },
                {
                    "对象": ["P2", "P3"],
                    "模型表达": "V13MultiBody.WheelContact2D 轮组接触滚动元件。",
                    "设计或近似": "左右对称合并为 frontPair 与 rearPair，半径 0.21 m、每组 6.0 kg、0.132 kg·m²、上限 70 N·m、k=2e5、c=500、mu=0.90。",
                    "依据": "通用多体后端。",
                },
                {
                    "对象": ["J1", "J2"],
                    "模型表达": "转动副驱动力矩接口与 V13ControlPrimitives 附着限幅闭环控制。",
                    "设计或近似": "DASSL 求解器，tol=1e-6，max_step=0.001 s，stop_time=60 s。",
                    "依据": "刚性接触稳定步长初设。",
                },
            ],
        },
        "入模数值参数": {
            "俯仰惯量口径": "轮组锁定",
            "bodyMass": 50.0,
            "pitchInertia": 4.8,
            "initialBodyX": -0.80,
            "initialBodyZ": 0.21,
            "initialPitch": 0.0,
            "speedTarget": 0.15,
            "speedScale": 0.05,
            "contactK": 200000.0,
            "contactC": 500.0,
            "frictionMu": 0.90,
            "slipScale": 0.01,
            "stop_time_s": 60.0,
            "output_interval_s": 0.01,
            "max_step_s": 0.001,
            "tolerance": 1e-6,
            "求解器": "DASSL",
            "地形": {
                "类型": "纯上",
                "firstRiserX": 0.0,
                "stepRise": 0.10,
                "stepRun": 0.30,
                "stepCount": 8,
            },
            "轮组": [
                {
                    "id": "frontPair",
                    "名称": "前主驱动轮组",
                    "部件编号": "P2",
                    "挂载点": "chassis",
                    "角色": "main",
                    "dx": 0.395,
                    "dz": 0.0,
                    "radius": 0.21,
                    "wheelMass": 6.0,
                    "wheelInertia": 0.132,
                    "driven": True,
                    "每轮额定扭矩": 35.0,
                    "torqueLimit": 70.0,
                    "frictionMu": 0.90,
                    "contactK": 200000.0,
                    "contactC": 500.0,
                    "slipScale": 0.01,
                },
                {
                    "id": "rearPair",
                    "名称": "后主驱动轮组",
                    "部件编号": "P3",
                    "挂载点": "chassis",
                    "角色": "main",
                    "dx": -0.395,
                    "dz": 0.0,
                    "radius": 0.21,
                    "wheelMass": 6.0,
                    "wheelInertia": 0.132,
                    "driven": True,
                    "每轮额定扭矩": 35.0,
                    "torqueLimit": 70.0,
                    "frictionMu": 0.90,
                    "contactK": 200000.0,
                    "contactC": 500.0,
                    "slipScale": 0.01,
                },
            ],
            "机构": [],
        },
        "完成判据": [
            {
                "任务阶段": "全部车轮登上 8 级顶部平台并续行 1.5 m",
                "判据": "前后轮组轮心高度均达到 0.80 m 顶部平台并在平台继续沿 +x 前行不小于 1.5 m，且能量相对残差 <= 1e-3。",
                "观测编号": ["O1", "O2", "O3", "O4"],
                "依据": "用户任务需求与能量可信红线。",
            },
        ],
        "所需观测": [
            {"编号": "O1", "变量": "chassis.x（质心纵向位置）", "对象": "P1", "单位或口径": "m"},
            {"编号": "O2", "变量": "chassis.z（质心竖向高度）", "对象": "P1", "单位或口径": "m"},
            {"编号": "O3", "变量": "chassis.pitch（车架俯仰角）", "对象": "P1", "单位或口径": "rad"},
            {"编号": "O4", "变量": "energy.relativeResidual（能量相对残差）", "对象": "P1", "单位或口径": "无量纲"},
        ],
    }


class TestS2AFullPipeline(unittest.TestCase):
    def test_g4_v14_mandatory_wheel_fields_and_v13_compat(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v14_g4_") as td:
            pdir = Path(td) / "四轮G4校验"
            v14_project_base.new_project(pdir, FOUR_WHEEL_XLSX, FOUR_WHEEL_NEED.read_text(encoding="utf-8-sig"))
            rec = v14_project_base.prepare_input(pdir, show_next=False, show_notices=False)
            self.assertEqual(prepare_preview(rec, v14_project_base.TEMPLATE, v14_project_base.FORM), 0)
            entries = load_project_entries(pdir)

            good = _build_valid_v14_four_wheel_candidate(entries)
            # Even WITHOUT "设计合同版本": "v14", valid V14 wheel fields MUST pass
            res_good = assess_design(good, entries, strict_connections=True)
            self.assertEqual(res_good["状态"], "可供审阅", res_good)
            self.assertEqual(res_good["缺项"], [])

            # Removing 部件编号 on a V14 project (entries non-empty, no 设计合同版本 key!) MUST be rejected!
            bad_no_part = deepcopy(good)
            del bad_no_part["入模数值参数"]["轮组"][0]["部件编号"]
            issues1 = assess_design(bad_no_part, entries, strict_connections=True)["缺项"]
            self.assertTrue(any("部件编号" in m for m in issues1), issues1)

            # Removing 每轮额定扭矩 MUST be rejected!
            bad_no_tq = deepcopy(good)
            del bad_no_tq["入模数值参数"]["轮组"][0]["每轮额定扭矩"]
            issues2 = assess_design(bad_no_tq, entries, strict_connections=True)["缺项"]
            self.assertTrue(any("每轮额定扭矩" in m for m in issues2), issues2)

            # Legacy V13 golden fixture (entries=[], no 设计合同版本) must NOT trigger V14 wheel-field errors
            v13_raw = json.loads((GOLDEN_FIX / "four_wheel" / "确认设计.json").read_text(encoding="utf-8"))
            v13_cand = v13_raw["设计版本"]["整车候选"]
            for w in v13_cand["入模数值参数"]["轮组"]:
                w.pop("部件编号", None)
                w.pop("每轮额定扭矩", None)
            res_v13 = assess_design(v13_cand, entries=[], verify_feedback=False)
            self.assertFalse(
                any("部件编号" in m or "每轮额定扭矩" in m for m in res_v13["缺项"]),
                res_v13["缺项"],
            )

    def test_g5_export_connection_rebuild_and_contract_pass_after_studio_edit(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v14_g5_") as td:
            pdir = Path(td) / "四轮G5导出"
            v14_project_base.new_project(pdir, FOUR_WHEEL_XLSX, FOUR_WHEEL_NEED.read_text(encoding="utf-8-sig"))
            rec = v14_project_base.prepare_input(pdir, show_next=False, show_notices=False)
            self.assertEqual(prepare_preview(rec, v14_project_base.TEMPLATE, v14_project_base.FORM), 0)
            entries = load_project_entries(pdir)
            cand = _build_valid_v14_four_wheel_candidate(entries)

            # Inject pre-merge legacy IDs (P4, P6, J3, J4) into baseline draft to confirm G5 rebuild eliminates them
            cand_with_legacy = deepcopy(cand)
            cand_with_legacy["整车设计"]["连接"].append({
                "编号": "J4",
                "端点": ["P1", "P6"],
                "端点端口": ["rearRight", "hub"],
                "关节类型": "转动副",
                "转轴与自由度": "y 轴",
                "驱动与反作用": "主动",
                "连接与运动": "转动",
                "安装与限位": "无限位",
                "依据": "合并前旧编号",
            })
            build_res = auto_build_sysml_from_draft(pdir, cand_with_legacy, entries, render_views=False)
            self.assertTrue(build_res["built"], build_res)

            # Patch BOTH scalar fields AND a combined-text field (frontPair.dx -> 轮轴安装位置（轴距与高低差）)
            orig_axle_text = next(
                r["候选值"] for r in cand["字段清单"] if r["字段名"] == "轮轴安装位置（轴距与高低差）"
            )
            pr = patch_project_files(
                pdir,
                [
                    PatchEdit.attribute("frontPair.radius", 0.22),
                    PatchEdit.attribute("rearPair.radius", 0.22),
                    PatchEdit.attribute("chassis.initialBodyZ", 0.22),
                    PatchEdit.attribute("frontPair.dx", 0.42),
                    PatchEdit.attribute("frontPair.frictionMu", 0.92),
                    PatchEdit.attribute("rearPair.frictionMu", 0.92),
                    PatchEdit.attribute("chassis.bodyMass", 52.0),
                ],
                unlock_confirmed=True,
            )
            self.assertEqual(pr.status, "ok", pr.errors)

            derived, mods = export_design_from_sysml(pdir)
            self.assertTrue(mods["has_changes"])
            self.assertIn("frontPair.dx", mods["modified_attr_paths"])

            # 1. Connections rebuilt strictly by equivalent groups (NO P4/P6/J4 ghosts!)
            part_ids = {p["编号"] for p in derived["整车设计"]["部件"]}
            for conn in derived["整车设计"]["连接"]:
                self.assertEqual(len(conn["端点"]), 2)
                self.assertTrue(all(ep in part_ids for ep in conn["端点"]), conn)
                self.assertNotIn("P6", conn["端点"])
                self.assertEqual(len(conn["端点端口"]), 2)

            # 2. Modified combined-text 字段清单 row is tagged "以 model.sysml 为准" WITHOUT rewriting 候选值!
            axle_row = next(r for r in derived["字段清单"] if r["字段名"] == "轮轴安装位置（轴距与高低差）")
            self.assertTrue(is_sysml_authoritative_row(axle_row))
            self.assertEqual(axle_row.get("数值基准"), SYSML_AUTHORITATIVE_TAG)
            self.assertEqual(axle_row["候选值"], orig_axle_text)

            # 3. Exported design passes full V14 contract check with 0 issues!
            assess_res = assess_design(derived, entries, strict_connections=True, require_v14_wheel_fields=True)
            self.assertEqual(assess_res["状态"], "可供审阅", assess_res)
            self.assertEqual(assess_res["缺项"], [], f"导出设计合同检查不应报错：{assess_res}")

    def test_g6_three_tier_generate_routing(self) -> None:
        def _forbid_llm(*_args, **_kwargs):
            raise AssertionError("免费档位绝不允许调用 LLM！")

        with tempfile.TemporaryDirectory(prefix="v14_g6_") as td:
            base = Path(td)

            # Tier 1: V13Planar -> ALWAYS free deterministic wrapper
            p1 = base / "planar_tier1"
            p1.mkdir()
            shutil.copy2(GOLDEN_OUT / "asym2_planar" / "model.sysml", p1 / "model.sysml")
            shutil.copy2(GOLDEN_OUT / "asym2_planar" / "spec_audit.json", p1 / "spec_audit.json")
            self.assertEqual(confirm_v14_project(p1)["status"], "CONFIRMED")
            g1 = generate_v14_modelica(p1, llm_caller=_forbid_llm)
            self.assertEqual(g1["status"], "PASS", g1)
            self.assertEqual(g1["generate_tier"], "planar_free")
            self.assertEqual(g1["control_generation_mode"], "planar_deterministic")
            self.assertFalse(g1["control_rewritten"])

            # Tier 2: Pure wheel-only V13MultiBody (brand new, NO model.mo)
            p2 = base / "wheel_only_tier2"
            p2.mkdir()
            shutil.copy2(GOLDEN_OUT / "four_wheel" / "model.sysml", p2 / "model.sysml")
            shutil.copy2(GOLDEN_OUT / "four_wheel" / "spec_audit.json", p2 / "spec_audit.json")
            self.assertEqual(confirm_v14_project(p2)["status"], "CONFIRMED")

            # 2a. Explicit --no-rewrite-control blocks cleanly (never silently falls back!)
            g2_no = generate_v14_modelica(p2, rewrite_control=False, llm_caller=_forbid_llm)
            self.assertEqual(g2_no["status"], "FAIL")
            self.assertEqual(g2_no["sync_status"], "control_rewrite_confirmation_required")

            # 2b. Default on wheel-only multibody -> AI control rewrite (paid)
            write_control_rewrite_budget(p2, budget_id="g6-t2-01", approval_record="test-t2")
            t2_calls = 0

            def _mock_wheel_llm(body: dict, slot: Path, timeout_s: float) -> tuple[int, bytes]:
                nonlocal t2_calls
                t2_calls += 1
                cv, ce = _valid_wheel_control(["frontPair", "rearPair"])
                return 200, _make_chat_envelope({
                    "control_vars": cv,
                    "control_equations": ce,
                    "strategy_summary": "纯轮子默认 AI 按策略写控制",
                })

            g2_ai = generate_v14_modelica(p2, llm_caller=_mock_wheel_llm)
            self.assertEqual(g2_ai["status"], "PASS", g2_ai)
            self.assertEqual(g2_ai["generate_tier"], "multibody_wheel_only")
            self.assertEqual(g2_ai["control_generation_mode"], "ai_control_rewrite")
            self.assertTrue(g2_ai["control_rewritten"])
            self.assertEqual(t2_calls, 1)

            # 2c. Explicit --free-generic-control on wheel-only multibody -> FREE, 0 LLM calls!
            p2_free = base / "wheel_only_tier2_free"
            p2_free.mkdir()
            shutil.copy2(GOLDEN_OUT / "four_wheel" / "model.sysml", p2_free / "model.sysml")
            shutil.copy2(GOLDEN_OUT / "four_wheel" / "spec_audit.json", p2_free / "spec_audit.json")
            self.assertEqual(confirm_v14_project(p2_free)["status"], "CONFIRMED")
            g2_free = generate_v14_modelica(p2_free, allow_wheel_only_fallback=True, llm_caller=_forbid_llm)
            self.assertEqual(g2_free["status"], "PASS", g2_free)
            self.assertEqual(g2_free["generate_tier"], "multibody_wheel_only")
            self.assertEqual(g2_free["control_generation_mode"], "wheel_only_free_generic")
            self.assertFalse(g2_free["control_rewritten"])
            self.assertEqual(check_v14_sources(p2_free)["status"], "PASS")

            # Tier 3: Mechanism V13MultiBody (m5_arm_slider, NO model.mo)
            p3 = base / "mech_tier3"
            p3.mkdir()
            shutil.copy2(GOLDEN_OUT / "m5_arm_slider" / "model.sysml", p3 / "model.sysml")
            shutil.copy2(GOLDEN_OUT / "m5_arm_slider" / "spec_audit.json", p3 / "spec_audit.json")
            self.assertEqual(confirm_v14_project(p3)["status"], "CONFIRMED")

            # 3a. --free-generic-control MUST be rejected on mechanism multibody!
            g3_bad = generate_v14_modelica(p3, allow_wheel_only_fallback=True, llm_caller=_forbid_llm)
            self.assertEqual(g3_bad["status"], "FAIL")
            self.assertEqual(g3_bad["generate_tier"], "multibody_with_mechanisms")

            # 3b. Default routes to AI control rewrite
            write_control_rewrite_budget(p3, budget_id="g6-t3-01", approval_record="test-t3")
            t3_calls = 0

            def _mock_mech_llm(body: dict, slot: Path, timeout_s: float) -> tuple[int, bytes]:
                nonlocal t3_calls
                t3_calls += 1
                cv, ce = _valid_wheel_control(
                    ["frontMain", "rearMain", "noseWheels"],
                    extra_vars=(
                        "  V13ControlPrimitives.RateLimitedRamp armRamp(yInit=0.0, maxRate=12.0, yMin=-25.0, yMax=35.0, smoothCorner=0.5);\n"
                        "  V13ControlPrimitives.RateLimitedRamp extRamp(yInit=0.0, maxRate=0.08, yMin=0.0, yMax=0.10, smoothCorner=0.005);"
                    ),
                    extra_eqs=(
                        "  armRamp.u = noEvent(if chassis.x > 1.0 then 12.0 else 0.0);\n"
                        "  arm_cmdDeg = armRamp.y;\n"
                        "  extRamp.u = noEvent(if chassis.x > 1.0 then 0.05 else 0.0);\n"
                        "  extension_cmdS = extRamp.y;"
                    ),
                )
                return 200, _make_chat_envelope({
                    "control_vars": cv,
                    "control_equations": ce,
                    "strategy_summary": "含摆臂伸缩机构 AI 协同控制",
                })

            g3_ai = generate_v14_modelica(p3, llm_caller=_mock_mech_llm)
            self.assertEqual(g3_ai["status"], "PASS", g3_ai)
            self.assertEqual(g3_ai["generate_tier"], "multibody_with_mechanisms")
            self.assertEqual(g3_ai["control_generation_mode"], "ai_control_rewrite")
            self.assertTrue(g3_ai["control_rewritten"])
            self.assertEqual(t3_calls, 1)
            self.assertEqual(check_v14_sources(p3)["status"], "PASS")

    def test_g8_g13_unified_budget_merged_accounting_and_slot_governance(self) -> None:
        # 1. Verify V14 CLI authorize defaults: US$2.00 / 40 reqs / 3 repairs / 72h
        parser = v14.build_parser()
        auth_parsed = parser.parse_args(["authorize", "demo", "--yes"])
        self.assertEqual(auth_parsed.requests, 40)
        self.assertEqual(auth_parsed.repairs, 3)
        self.assertEqual(auth_parsed.hours, 72.0)

        with tempfile.TemporaryDirectory(prefix="v14_g8_") as td:
            pdir = Path(td) / "预算合并测试"
            v14_project_base.new_project(pdir, FOUR_WHEEL_XLSX, FOUR_WHEEL_NEED.read_text(encoding="utf-8-sig"))
            self.assertEqual(v13_project_cli.run_authorize(auth_parsed, pdir), 0)
            shared_doc = json.loads((pdir / SHARED_BUDGET_REL_PATH).read_text(encoding="utf-8"))
            self.assertEqual(shared_doc["费用USD"], "2.00")
            self.assertEqual(shared_doc["请求次数"], 40)
            self.assertEqual(shared_doc["每动作纠错次数"], 3)
            t0 = datetime.fromisoformat(shared_doc["开始UTC"])
            t1 = datetime.fromisoformat(shared_doc["截止UTC"])
            self.assertAlmostEqual((t1 - t0).total_seconds(), 72 * 3600, delta=60.0)
            bid = shared_doc["编号"]

            # 2. Populate ALL 3 execution directories and verify merged accounting!
            _write_completed_slot(
                pdir / "执行记录" / "首次整车设计",
                action="首次整车设计",
                budget_id=bid,
                prompt_tokens=100_000,
                completion_tokens=100_000,
            )  # 0.03 + 0.12 = $0.15
            _write_completed_slot(
                pdir / "执行记录" / "后续-01",
                action="整车设计纠错",
                budget_id=bid,
                prompt_tokens=100_000,
                completion_tokens=100_000,
            )  # $0.15
            _write_completed_slot(
                pdir / RECORDS_REL_DIR / "请求-01",
                action="V14控制区段重写",
                budget_id=bid,
                prompt_tokens=100_000,
                completion_tokens=100_000,
            )  # $0.15
            _write_completed_slot(
                pdir / RECORDS_REL_DIR / "请求-02",
                action="V14控制区段纠错",
                budget_id=bid,
                prompt_tokens=100_000,
                completion_tokens=100_000,
            )  # $0.15 -> Total = 4 reqs, $0.60

            u_ctrl = get_control_rewrite_usage(pdir)
            u_foll = design_followup.usage(pdir)
            self.assertEqual(u_ctrl["requests_used"], 4)
            self.assertEqual(u_foll["请求"], 4)
            self.assertEqual(u_ctrl["estimated_cost_usd"], Decimal("0.60"))
            self.assertEqual(u_foll["估算费用USD上界"], Decimal("0.60"))
            self.assertEqual(u_ctrl["design_repairs_used"], 1)
            self.assertEqual(u_ctrl["control_rewrite_repairs_used"], 1)

            # 3. Unresolved slot in 控制重写/请求-03 (sent=True, no 响应/) MUST block ALL directories & show manual steps!
            unres = pdir / RECORDS_REL_DIR / "请求-03"
            unres.mkdir(parents=True)
            (unres / "启动.json").write_bytes(json_bytes({
                "动作": "V14控制区段重写",
                "预算编号": bid,
                "请求SHA256": "a" * 64,
                "启动UTC": datetime.now(timezone.utc).isoformat(),
                "费用保守预留USD": "0.08",
                "执行授权": {"动作": "V14控制区段重写", "输入上限": 5000, "输出上限": 10000},
            }))
            (unres / "传输错误.json").write_bytes(json_bytes({
                "阶段": "接收响应中",
                "已外发请求": True,
                "错误类型": "TimeoutError",
                "错误摘要": "read timed out",
            }))

            b_blocked = inspect_shared_budget(pdir)
            self.assertFalse(b_blocked["authorized"])
            self.assertEqual(b_blocked["status"], "unresolved_slots_blocked")
            self.assertEqual(len(b_blocked["unresolved_slots"]), 1)
            self.assertIn("人工核对", format_project_status_text(inspect_project_state(pdir)))
            self.assertIn("执行记录/控制重写/请求-03", format_project_status_text(inspect_project_state(pdir)))

            # Verify design_http.real_completion is ALSO blocked by unresolved slot in 控制重写/!
            with self.assertRaises(ValueError) as ctx_err:
                design_http.real_completion(pdir, "r" * 64, b"{}")
            self.assertIn("未明回执锁定", str(ctx_err.exception))

            # 4. Confirmed-unsent slot (已外发请求=false, no 响应/) is AUTO-RELEASED via is_confirmed_unsent_failure!
            db_path = pdir / RECORDS_REL_DIR / "请求领取.sqlite"
            conn = sqlite3.connect(db_path)
            try:
                conn.execute("CREATE TABLE IF NOT EXISTS claims (slot_name TEXT PRIMARY KEY, budget_id TEXT, action TEXT, request_sha256 TEXT, claimed_utc TEXT)")
                conn.execute("INSERT INTO claims VALUES (?, ?, ?, ?, ?)", ("请求-03", bid, "V14控制区段重写", "a" * 64, "2026-12-18T00:00:00+00:00"))
                conn.commit()
            finally:
                conn.close()
            (unres / "传输错误.json").write_bytes(json_bytes({
                "阶段": "本地建连",
                "已外发请求": False,
                "错误类型": "gaierror",
                "错误摘要": "DNS offline",
            }))

            b_after = inspect_shared_budget(pdir, auto_release_unsent=True)
            self.assertTrue(b_after["authorized"], b_after)
            self.assertFalse(unres.exists())
            self.assertEqual(len(b_after["released_unsent_slots"]), 1)
            conn2 = sqlite3.connect(db_path)
            try:
                rows = conn2.execute("SELECT slot_name FROM claims WHERE slot_name = '请求-03'").fetchall()
                self.assertEqual(rows, [])
            finally:
                conn2.close()

            # 5. Cross-directory ceiling enforcement: push total >= $2.00 via 后续-02 -> blocks control rewrite too!
            _write_completed_slot(
                pdir / "执行记录" / "后续-02",
                action="整车设计纠错",
                budget_id=bid,
                prompt_tokens=1_000_000,
                completion_tokens=1_000_000,
            )  # $1.50 -> merged total = $2.10 > $2.00!
            b_exhausted = inspect_shared_budget(pdir)
            self.assertFalse(b_exhausted["authorized"])
            self.assertEqual(b_exhausted["status"], "budget_exhausted")

            # 6. Legacy 控制重写预算.json read-only fallback works when 共享预算.json absent
            p_leg = Path(td) / "旧预算兜底测试"
            p_leg.mkdir()
            now = datetime.now(timezone.utc)
            (p_leg / LEGACY_CONTROL_BUDGET_REL_PATH).parent.mkdir(parents=True, exist_ok=True)
            (p_leg / LEGACY_CONTROL_BUDGET_REL_PATH).write_bytes(json_bytes({
                "状态": "已批准",
                "编号": "legacy-ctrl-01",
                "项目": p_leg.name,
                "模型": "deepseek-flash",
                "用户批准记录": "legacy",
                "开始UTC": (now - timedelta(minutes=5)).isoformat(),
                "截止UTC": (now + timedelta(hours=2)).isoformat(),
                "最大请求次数": 5,
                "最大纠错次数": 2,
                "单次输入token上限": 120000,
                "累计输入token上限": 360000,
                "单次输出token上限": 65536,
                "累计输出token上限": 196608,
                "费用上限USD": "0.50",
                "单次超时秒": 240,
            }))
            b_leg = inspect_shared_budget(p_leg)
            self.assertTrue(b_leg["authorized"], b_leg)
            self.assertEqual(b_leg["budget_source"], "legacy_control_fallback")

    def test_g9_control_rewrite_forwards_user_strategy_and_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v14_g9_") as td:
            pdir = Path(td) / "m5_g9_test"
            pdir.mkdir()
            sysml_text = (GOLDEN_OUT / "m5_arm_slider" / "model.sysml").read_text(encoding="utf-8")
            audit_dict = json.loads((GOLDEN_OUT / "m5_arm_slider" / "spec_audit.json").read_text(encoding="utf-8"))
            (pdir / "model.sysml").write_text(sysml_text, encoding="utf-8")
            (pdir / "spec_audit.json").write_text(json.dumps(audit_dict, ensure_ascii=False, indent=2), encoding="utf-8")

            extracted = extract_user_control_spec(audit_dict)
            self.assertIn("驱动与控制策略", extracted)
            self.assertIn("机构动作时序与切换", extracted)
            self.assertIn("0.22 m/s", extracted["驱动与控制策略"]["basis_note"])

            conf_design = json.loads((GOLDEN_FIX / "m5_arm_slider" / "确认设计.json").read_text(encoding="utf-8"))
            cand = conf_design["设计版本"]["整车候选"]
            reqs = extract_multibody_mapping(cand)
            skel = build_multibody_skeleton(reqs)
            write_control_rewrite_budget(pdir, budget_id="g9-test-01", approval_record="test-g9")

            diag_fb = {
                "bottleneck": "front_wheel_stall_step_3",
                "history": [{"round": 1, "passed_steps": 2, "note": "摆臂上抬偏晚"}],
            }
            seen_payloads: list[dict] = []

            def _mock_g9_llm(body: dict, slot: Path, timeout_s: float) -> tuple[int, bytes]:
                user_obj = json.loads(body["messages"][-1]["content"])
                seen_payloads.append(user_obj)
                if len(seen_payloads) == 1:
                    # Force 1 repair round so we verify both initial & repair payloads carry G9 fields
                    return 200, _make_chat_envelope({"control_vars": "", "control_equations": "  // incomplete"})
                cv, ce = _valid_wheel_control(
                    ["frontMain", "rearMain", "noseWheels"],
                    extra_vars=(
                        "  V13ControlPrimitives.RateLimitedRamp armRamp(yInit=0.0, maxRate=12.0, yMin=-25.0, yMax=35.0, smoothCorner=0.5);\n"
                        "  V13ControlPrimitives.RateLimitedRamp extRamp(yInit=0.0, maxRate=0.08, yMin=0.0, yMax=0.10, smoothCorner=0.005);"
                    ),
                    extra_eqs=(
                        "  armRamp.u = noEvent(if chassis.x > 0.8 then 15.0 else 0.0);\n"
                        "  arm_cmdDeg = armRamp.y;\n"
                        "  extRamp.u = noEvent(if chassis.x > 0.8 then 0.06 else 0.0);\n"
                        "  extension_cmdS = extRamp.y;"
                    ),
                )
                return 200, _make_chat_envelope({"control_vars": cv, "control_equations": ce, "strategy_summary": "按策略与诊断修正"})

            res = rewrite_control_sections(
                pdir,
                sysml_text=sysml_text,
                audit=audit_dict,
                requirements=reqs,
                skeleton_mo=skel,
                diagnostics_feedback=diag_fb,
                llm_caller=_mock_g9_llm,
            )
            self.assertEqual(res.status, "ok", res.issues)
            self.assertEqual(len(seen_payloads), 2)
            for payload in seen_payloads:
                self.assertIn("用户控制策略与机构时序", payload)
                self.assertIn("驱动与控制策略", payload["用户控制策略与机构时序"])
                self.assertIn("机构动作时序与切换", payload["用户控制策略与机构时序"])
                self.assertEqual(payload.get("力学诊断与历轮调参反馈"), diag_fb)
            ev = json.loads(Path(res.evidence_path).read_text(encoding="utf-8"))
            self.assertTrue(ev["has_user_control_spec"])
            self.assertTrue(ev["has_diagnostics_feedback"])

    def test_g12_auto_build_review_guardrails_and_bidirectional_correct_design(self) -> None:
        from openpyxl import load_workbook

        with tempfile.TemporaryDirectory(prefix="v14_g12_") as td:
            pdir = Path(td) / "四轮G12闭环"
            v14_project_base.new_project(pdir, FOUR_WHEEL_XLSX, FOUR_WHEEL_NEED.read_text(encoding="utf-8-sig"))
            # Mark 台阶高度 (row 10) as explicit 用户锁定 in temp copy to verify end-to-end @Locked interception!
            wb = load_workbook(pdir / "规格填写.xlsx")
            wb["任务与整车"]["G10"] = "用户锁定"
            wb.save(pdir / "规格填写.xlsx")
            wb.close()

            rec = v14_project_base.prepare_input(pdir, show_next=False, show_notices=False)
            self.assertEqual(prepare_preview(rec, v14_project_base.TEMPLATE, v14_project_base.FORM), 0)
            _, req_sha = v13_project_cli.resolve_preview_id(rec, None)
            entries = load_project_entries(pdir)
            cand = _build_valid_v14_four_wheel_candidate(entries)

            # 1. design --fixture automatically builds model.sysml + spec_audit.json + baseline!
            fix_path = Path(td) / "mock_design_reply.json"
            fix_path.write_bytes(_make_chat_envelope(cand))
            des_args = argparse.Namespace(
                name=str(pdir),
                record=None,
                request=None,
                fixture=fix_path,
                live=False,
                no_build_sysml=False,
                no_render=True,
            )
            self.assertEqual(v14_project_base.run_design_cli(des_args), 0)
            self.assertTrue((pdir / "model.sysml").is_file())
            self.assertTrue((pdir / "spec_audit.json").is_file())
            self.assertTrue((pdir / BASELINE_DIR_NAME / "model.sysml").is_file())

            # 2. Studio/patch edit unlocked parameters (radius=0.09 < stepRise=0.10 -> wall-block warning, frictionMu=0.93)
            pr = patch_project_files(
                pdir,
                [
                    PatchEdit.attribute("frontPair.radius", 0.09),
                    PatchEdit.attribute("rearPair.radius", 0.09),
                    PatchEdit.attribute("chassis.initialBodyZ", 0.09),
                    PatchEdit.attribute("frontPair.frictionMu", 0.93),
                    PatchEdit.attribute("rearPair.frictionMu", 0.93),
                ],
            )
            self.assertEqual(pr.status, "ok", pr.errors)

            rg = run_v14_review_guardrails(pdir, write_outputs=True)
            self.assertEqual(rg["design_source"], "model.sysml")
            self.assertEqual(rg["contract_check"]["status"], "PASS", rg["contract_check"])
            self.assertEqual(rg["clarification_check"]["status"], "PASS")
            self.assertEqual(rg["geometry_wall_block"]["status"], "WARN")
            self.assertTrue(rg["studio_modifications"]["has_changes"])
            self.assertIn("工作台修改清单", rg["studio_modifications"]["summary_text"])

            # Restore safe radius 0.22 m (and initialBodyZ=0.22 m) before testing correct-design
            pr2 = patch_project_files(
                pdir,
                [
                    PatchEdit.attribute("frontPair.radius", 0.22),
                    PatchEdit.attribute("rearPair.radius", 0.22),
                    PatchEdit.attribute("chassis.initialBodyZ", 0.22),
                ],
            )
            self.assertEqual(pr2.status, "ok", pr2.errors)
            sysml_before = (pdir / "model.sysml").read_bytes()

            # Verify environment.stepRise is @Locked in model.sysml
            locked_vals = collect_user_locked_values(pdir, entries)
            self.assertTrue(any(item["path"] == "environment.stepRise" for item in locked_vals), locked_vals)

            # 3A. correct-design Case A: AI alters locked environment.stepRise -> INTERCEPTED & model.sysml untouched!
            captured_prompts: list[list[dict]] = []

            def _mock_bad_repair_req(project, record_id, first_sha, action, body, metadata=None):
                captured_prompts.append(body["messages"])
                bad_cand = deepcopy(cand)
                for w in bad_cand["入模数值参数"]["轮组"]:
                    w["radius"] = 0.22
                    w["frictionMu"] = 0.93
                bad_cand["入模数值参数"]["initialBodyZ"] = 0.22
                bad_cand["入模数值参数"]["地形"]["stepRise"] = 0.08  # secretly alters locked 0.10!
                return _make_chat_envelope(bad_cand), pdir / "执行记录" / "后续-01"

            rc_bad = design_followup.repair_design(
                pdir,
                rec,
                req_sha,
                v14_project_base.TEMPLATE,
                v14_project_base.FORM,
                "优化轮组惯量配置",
                request_fn=_mock_bad_repair_req,
                auto_build_sysml=True,
                render_views=False,
                interactive=False,
            )
            self.assertEqual(rc_bad, 2)
            # Prompt MUST include "工作台修改清单" with exact studio delta (0.21 -> 0.22)!
            self.assertIn("工作台修改清单", captured_prompts[0][-1]["content"])
            self.assertIn("0.21 -> 0.22", captured_prompts[0][-1]["content"])
            # model.sysml MUST remain 100% untouched!
            self.assertEqual((pdir / "model.sysml").read_bytes(), sysml_before)

            # 3B. correct-design Case B: AI preserves locked stepRise & updates unlocked wheelInertia -> auto rebuilds SysML!
            def _mock_good_repair_req(project, record_id, first_sha, action, body, metadata=None):
                good_cand = deepcopy(cand)
                good_cand["入模数值参数"]["frictionMu"] = 0.93
                for w in good_cand["入模数值参数"]["轮组"]:
                    w["wheelInertia"] = 0.15
                    w["frictionMu"] = 0.93
                for row in good_cand["字段清单"]:
                    if row["字段名"] == "轮地摩擦系数":
                        row["候选值"] = 0.93
                    elif row["字段名"] == "轮组转动惯量":
                        row["候选值"] = "每轴双轮 0.15 kg·m²"
                return _make_chat_envelope(good_cand), pdir / "执行记录" / "后续-02"

            rc_ok = design_followup.repair_design(
                pdir,
                rec,
                req_sha,
                v14_project_base.TEMPLATE,
                v14_project_base.FORM,
                "提升轮组转动惯量至 0.15 kg·m²",
                request_fn=_mock_good_repair_req,
                auto_build_sysml=True,
                render_views=False,
                interactive=False,
            )
            self.assertEqual(rc_ok, 0)
            ir_after = extract_ir(parse_sysml((pdir / "model.sysml").read_text(encoding="utf-8")))
            self.assertAlmostEqual(ir_after.wheels[0].wheel_inertia, 0.15, places=4)
            self.assertAlmostEqual(ir_after.wheels[0].friction_mu, 0.93, places=4)

            # 4. confirm blocks if concrete clarifications exist in spec_audit.json; passes once cleared and creates versions/v1
            audit_p = pdir / "spec_audit.json"
            aud = json.loads(audit_p.read_text(encoding="utf-8"))
            aud.setdefault("narrative", {})["clarifications"] = ["尚缺电机热保护持续时长确认"]
            audit_p.write_text(json.dumps(aud, ensure_ascii=False, indent=2), encoding="utf-8")
            c_blk = confirm_v14_project(pdir)
            self.assertEqual(c_blk["status"], "FAIL")

            aud["narrative"]["clarifications"] = []
            audit_p.write_text(json.dumps(aud, ensure_ascii=False, indent=2), encoding="utf-8")
            c_ok = confirm_v14_project(pdir)
            self.assertEqual(c_ok["status"], "CONFIRMED")
            self.assertTrue((pdir / "versions" / "v1" / "model.sysml").is_file())
            self.assertFalse((pdir / "model.mo").is_file())

    def test_pipeline_state_machine_chat_menu_and_cli_commands(self) -> None:
        # 1. Verify Section 4 S2-A CLI command table completeness
        parser = v14.build_parser()
        choices = set(parser._subparsers._group_actions[0].choices.keys())  # type: ignore[union-attr]
        expected_cmds = {
            "doctor", "status", "new", "authorize", "read", "preview",
            "design", "review", "inspect-design", "correct-design",
            "confirm", "generate", "assemble", "check-sources", "parse",
            "omc-run", "compile", "simulate", "readback", "judge",
            "build-sysml", "studio", "diagram", "patch", "sync",
            "judge-overlay", "budget-status", "chat",
        }
        missing = expected_cmds - choices
        self.assertEqual(missing, set(), f"CLI 缺少命令：{missing}")

        with tempfile.TemporaryDirectory(prefix="v14_pipe_") as td:
            pdir = Path(td) / "编排菜单测试"

            # Stage: project_missing
            st0 = inspect_project_state(pdir)
            self.assertEqual(st0.stage, "project_missing")
            self.assertFalse(st0.recommended_next.is_paid)

            # Stage: needs_read -> chat Enter runs FREE read!
            v14_project_base.new_project(pdir, FOUR_WHEEL_XLSX, FOUR_WHEEL_NEED.read_text(encoding="utf-8-sig"))
            st1 = inspect_project_state(pdir)
            self.assertEqual(st1.stage, "needs_read")
            self.assertFalse(st1.recommended_next.is_paid)

            shell = V14ChatShell(pdir)
            try:
                menu_txt = shell.render_menu()
                self.assertIn("V14 MBSE 中文编号菜单", menu_txt)
                self.assertIn("直接回车执行", menu_txt)

                # Pressing Enter runs FREE `read`
                keep, out_read = shell.handle_command("")
                self.assertTrue(keep)
                self.assertIn("本地读表完成", out_read)
                self.assertEqual(inspect_project_state(pdir).stage, "needs_preview")

                # Pressing Enter runs FREE `preview`
                keep, out_prev = shell.handle_command("")
                self.assertTrue(keep)
                self.assertIn("离线待发请求", out_prev)
                self.assertEqual(inspect_project_state(pdir).stage, "needs_authorization")

                # Pressing Enter runs FREE `authorize` (default $2.00 / 40 / 3 / 72h)
                keep, out_auth = shell.handle_command("")
                self.assertTrue(keep)
                self.assertIn("已写入项目执行授权", out_auth)

                # Now stage == needs_design (PAID!) -> pressing Enter MUST REFUSE!
                st_des = inspect_project_state(pdir)
                self.assertEqual(st_des.stage, "needs_design")
                self.assertTrue(st_des.recommended_next.is_paid)

                keep, out_refuse = shell.handle_command("")
                self.assertTrue(keep)
                self.assertIn("直接回车不会自动执行", out_refuse)

                # Selecting [1] triggers explicit confirmation prompt; "n" cancels with 0 API calls!
                keep, out_ask = shell.handle_command("1")
                self.assertTrue(keep)
                self.assertIn("付费操作确认", out_ask)
                keep, out_cancel = shell.handle_command("n")
                self.assertTrue(keep)
                self.assertIn("已取消", out_cancel)
            finally:
                shell.close()

            # Test paid confirmation -> "yes" executes with mock llm_caller on wheel-only multibody generate!
            p_gen = Path(td) / "菜单付费生成测试"
            p_gen.mkdir()
            shutil.copy2(GOLDEN_OUT / "four_wheel" / "model.sysml", p_gen / "model.sysml")
            shutil.copy2(GOLDEN_OUT / "four_wheel" / "spec_audit.json", p_gen / "spec_audit.json")
            self.assertEqual(confirm_v14_project(p_gen)["status"], "CONFIRMED")
            write_control_rewrite_budget(p_gen, budget_id="chat-gen-01", approval_record="chat-test")

            called = 0

            def _mock_chat_llm(body: dict, slot: Path, timeout_s: float) -> tuple[int, bytes]:
                nonlocal called
                called += 1
                cv, ce = _valid_wheel_control(["frontPair", "rearPair"])
                return 200, _make_chat_envelope({"control_vars": cv, "control_equations": ce, "strategy_summary": "chat确认通过"})

            shell2 = V14ChatShell(p_gen, llm_caller=_mock_chat_llm)
            try:
                st_g = inspect_project_state(p_gen)
                self.assertEqual(st_g.stage, "needs_generate")
                self.assertTrue(st_g.recommended_next.is_paid)

                # Enter refuses paid generate
                _, ref = shell2.handle_command("")
                self.assertIn("直接回车不会自动执行", ref)
                self.assertEqual(called, 0)

                # Selecting [1] + "yes" executes generate with mock LLM
                _, ask = shell2.handle_command("1")
                self.assertIn("付费操作确认", ask)
                self.assertEqual(called, 0)
                _, done_out = shell2.handle_command("yes")
                self.assertEqual(called, 1)
                self.assertIn('"status": "PASS"', done_out)

                # Now stage == needs_omc_run (versions list shows v1)
                st_after = inspect_project_state(p_gen)
                self.assertEqual(st_after.stage, "needs_omc_run")
                self.assertEqual([v["version_id"] for v in st_after.versions], ["v1"])
                status_text = format_project_status_text(st_after)
                self.assertIn("版本列表：v1", status_text)
                self.assertIn("跨三目录", status_text)
            finally:
                shell2.close()


if __name__ == "__main__":
    unittest.main()
