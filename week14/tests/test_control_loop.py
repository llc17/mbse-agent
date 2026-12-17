"""V13.2 Step 2B 自主控制闭环引擎、CLI 联调、中断/未完槽位保护与真实 OpenModelica 3 库闭环集成测试（US$0.00 API）。"""

from __future__ import annotations

import argparse
from bisect import bisect_right
from contextlib import ExitStack, closing, redirect_stderr, redirect_stdout
import csv
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from io import StringIO
import json
import math
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WEEK14_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
if str(_WEEK14_ROOT) not in sys.path:
    sys.path.insert(0, str(_WEEK14_ROOT))

from week14 import (
    control_loop as cl,
    design_followup as followup,
    design_generation as gen,
    design_http,
    design_tool_server as server,
    design_tools as tools,
    design_trajectory as traj,
    multibody_assembly as mba,
    multibody_mapping as mbm,
    sysml_connections,
    v13,
    v13_project_cli as cli,
)
from week14.component_budget import MODULES
from week14.design_request import json_bytes
from week14.model_settings import MAX_OUTPUT_TOKENS, MODEL, model_info, streaming_settings


# ---------------------------------------------------------------------------
# Shared test fixtures & helpers (strictly offline / US$0.00 API)
# ---------------------------------------------------------------------------
def _patch_dual_attr(stack: ExitStack, mod_name: str, attr: str, value) -> None:
    """同步 patch `week14.<mod>` 与顶层 `<mod>`（若已加载），防止脚本双导入模式分叉。"""
    pkg_mod = sys.modules.get(f"week14.{mod_name}")
    if pkg_mod is not None:
        stack.enter_context(patch.object(pkg_mod, attr, value))
    top_mod = sys.modules.get(mod_name)
    if top_mod is not None and top_mod is not pkg_mod:
        stack.enter_context(patch.object(top_mod, attr, value))


def _make_mb_probe_dir(root: Path, dirname: str = "mb_probe_cache") -> tuple[Path, dict]:
    probe_dir = root / dirname
    probe_dir.mkdir(parents=True, exist_ok=True)
    planar_bytes = (MODULES / "V13Planar.mo").read_bytes()
    mb_bytes = (MODULES / "V13MultiBody.mo").read_bytes()
    probe_bytes = (MODULES / "V13MultiBodyProbe.mo").read_bytes()
    planar_sha = sha256(planar_bytes).hexdigest()
    mb_sha = sha256(mb_bytes).hexdigest()
    probe_sha = sha256(probe_bytes).hexdigest()
    (probe_dir / "V13Planar.mo").write_bytes(planar_bytes)
    (probe_dir / "V13MultiBody.mo").write_bytes(mb_bytes)
    (probe_dir / "V13MultiBodyProbe.mo").write_bytes(probe_bytes)
    exe_path = probe_dir / "model.exe"
    exe_path.write_bytes(b"fake-mb-probe-exe")
    csv_path = probe_dir / "probe_res.csv"
    csv_bytes = b"time,airZ\n0,3.0\n"
    csv_path.write_bytes(csv_bytes)
    (probe_dir / "compile.result.json").write_bytes(json_bytes({
        "status": "PASS",
        "planar_library_sha256": planar_sha,
        "library_sha256": mb_sha,
        "probe_sha256": probe_sha,
        "executable": str(exe_path),
        "executable_sha256": sha256(b"fake-mb-probe-exe").hexdigest(),
    }))
    (probe_dir / "simulate.result.json").write_bytes(json_bytes({
        "status": "PASS",
        "planar_library_sha256": planar_sha,
        "library_sha256": mb_sha,
        "probe_sha256": probe_sha,
        "csv_path": str(csv_path),
        "csv_sha256": sha256(csv_bytes).hexdigest(),
        "checks": {f"c{i}": {"pass": True} for i in range(14)},
    }))
    info = {
        "planar_library_sha256": planar_sha,
        "library_sha256": mb_sha,
        "probe_sha256": probe_sha,
        "csv_sha256": sha256(csv_bytes).hexdigest(),
        "probe_dir": str(probe_dir),
        "checks_passed": 14,
        "reused": True,
    }
    return probe_dir, info


def _make_prim_probe_dir(root: Path, dirname: str = "prim_probe_cache") -> tuple[Path, dict]:
    probe_dir = root / dirname
    probe_dir.mkdir(parents=True, exist_ok=True)
    lib_bytes = (MODULES / "V13ControlPrimitives.mo").read_bytes()
    probe_bytes = (MODULES / "V13ControlPrimitivesProbe.mo").read_bytes()
    lib_sha = sha256(lib_bytes).hexdigest()
    probe_sha = sha256(probe_bytes).hexdigest()
    (probe_dir / "V13ControlPrimitives.mo").write_bytes(lib_bytes)
    (probe_dir / "V13ControlPrimitivesProbe.mo").write_bytes(probe_bytes)
    exe_path = probe_dir / "model.exe"
    exe_path.write_bytes(b"fake-prim-exe")
    csv_path = probe_dir / "probe_res.csv"
    csv_bytes = b"time,ccConfirmed\n0,0\n2,1\n"
    csv_path.write_bytes(csv_bytes)
    (probe_dir / "compile.result.json").write_bytes(json_bytes({
        "status": "PASS",
        "library_sha256": lib_sha,
        "probe_sha256": probe_sha,
        "executable": str(exe_path),
        "executable_sha256": sha256(b"fake-prim-exe").hexdigest(),
    }))
    (probe_dir / "simulate.result.json").write_bytes(json_bytes({
        "status": "PASS",
        "library_sha256": lib_sha,
        "probe_sha256": probe_sha,
        "csv_path": str(csv_path),
        "csv_sha256": sha256(csv_bytes).hexdigest(),
        "checks": {"cc_idle@0.05": {"pass": True}, "int_torque_within_envelope": {"pass": True}},
    }))
    info = {
        "library_sha256": lib_sha,
        "probe_sha256": probe_sha,
        "binding_sha256": sha256((lib_sha + probe_sha).encode("ascii")).hexdigest(),
        "csv_sha256": sha256(csv_bytes).hexdigest(),
        "probe_dir": str(probe_dir),
        "checks_passed": 2,
        "reused": True,
    }
    return probe_dir, info


def _telescopic_ascent_candidate(
    *,
    step_count: int = 2,
    step_rise: float = 0.12,
    step_run: float = 0.35,
    first_riser_x: float = 1.0,
    wheel_radius: float = 0.14,
    friction_mu: float = 0.90,
    stop_time_s: float = 10.0,
    output_interval_s: float = 0.1,
    max_step_s: float = 0.002,
) -> dict:
    return {
        "方案概述": "带前伸缩鼻轮通用多体测试方案",
        "字段清单": [
            {"字段名": "已知车辆质量", "单位": "kg", "候选值": 40.0, "说明": "确认"},
        ],
        "整车设计": {
            "部件": [
                {"编号": "P1", "名称": "车架", "数量": 1, "安装位置": "主车体"},
                {"编号": "P2", "名称": "后主轮", "数量": 2, "安装位置": "车架后轴"},
                {"编号": "P3", "名称": "前主轮", "数量": 2, "安装位置": "车架前轴"},
                {"编号": "P4", "名称": "前伸缩杆", "数量": 1, "安装位置": "车架前端"},
                {"编号": "P5", "名称": "伸缩鼻轮", "数量": 2, "安装位置": "伸缩杆末端"},
            ],
            "连接": [
                {"编号": "J1", "端点": ["P1", "P2"], "端点端口": ["rearMount", "hub"], "说明": "刚性"},
                {"编号": "J2", "端点": ["P1", "P3"], "端点端口": ["frontMount", "hub"], "说明": "刚性"},
                {"编号": "J3", "端点": ["P1", "P4"], "端点端口": ["sliderMount", "base"], "说明": "直线副"},
                {"编号": "J4", "端点": ["P4", "P5"], "端点端口": ["tip", "hub"], "说明": "轮轴"},
            ],
        },
        "入模数值参数": {
            "bodyMass": 40.0,
            "pitchInertia": 2.4,
            "initialBodyX": 0.30,
            "initialBodyZ": round(wheel_radius + 0.07, 6),
            "initialPitch": 0.0,
            "contactK": 6.0e4,
            "contactC": 1200.0,
            "frictionMu": friction_mu,
            "stop_time_s": stop_time_s,
            "output_interval_s": output_interval_s,
            "max_step_s": max_step_s,
            "tolerance": 1e-5,
            "轮组": [
                {
                    "id": "rear", "名称": "后主轮", "挂载点": "车架",
                    "dx": -0.24, "dz": -0.07, "radius": wheel_radius,
                    "wheelInertia": 0.015, "wheelMass": 1.2, "driven": True, "torqueLimit": 45.0,
                },
                {
                    "id": "front", "名称": "前主轮", "挂载点": "车架",
                    "dx": 0.24, "dz": -0.07, "radius": wheel_radius,
                    "wheelInertia": 0.015, "wheelMass": 1.2, "driven": True, "torqueLimit": 45.0,
                },
                {
                    "id": "nose", "名称": "伸缩鼻轮", "挂载点": "noseSlider",
                    "dx": 0.0, "dz": 0.0, "radius": 0.07,
                    "wheelInertia": 0.005, "wheelMass": 0.8, "driven": True, "torqueLimit": 20.0,
                },
            ],
            "机构": [
                {
                    "id": "noseSlider", "名称": "前伸缩杆", "类型": "直线伸缩", "挂载点": "车架",
                    "dx": 0.44, "dz": 0.04, "axisX": 0.0, "axisZ": -1.0,
                    "sMin": 0.0, "sMax": 0.12, "sInit": 0.0,
                    "maxForce": 300.0, "maxSpeed": 0.18, "sliderMass": 1.6,
                    "控制模式": "位置伺服", "动作策略": "接触台阶闭环伸缩",
                },
            ],
            "地形": {
                "类型": "纯上",
                "firstRiserX": first_riser_x,
                "stepCount": step_count,
                "stepRise": step_rise,
                "stepRun": step_run,
            },
        },
    }


def _fixed_four_wheel_candidate(
    *,
    step_count: int = 2,
    step_rise: float = 0.06,
    step_run: float = 0.35,
    first_riser_x: float = 0.80,
    wheel_radius: float = 0.15,
    friction_mu: float = 0.90,
    body_mass: float = 30.0,
    pitch_inertia: float = 1.8,
    torque_limit: float = 35.0,
    dx_half: float = 0.22,
    dz_wheel: float = -0.05,
    initial_body_x: float = 0.30,
    stop_time_s: float = 10.0,
    output_interval_s: float = 0.02,
    max_step_s: float = 0.002,
) -> dict:
    return {
        "方案概述": "轻量化纯四轮通用多体测试方案",
        "字段清单": [
            {"字段名": "已知车辆质量", "单位": "kg", "候选值": body_mass, "说明": "确认"},
        ],
        "整车设计": {
            "部件": [
                {"编号": "P1", "名称": "车架", "数量": 1, "安装位置": "主车体"},
                {"编号": "P2", "名称": "后主轮", "数量": 2, "安装位置": "车架后轴"},
                {"编号": "P3", "名称": "前主轮", "数量": 2, "安装位置": "车架前轴"},
            ],
            "连接": [
                {"编号": "J1", "端点": ["P1", "P2"], "端点端口": ["rearMount", "hub"], "说明": "刚性"},
                {"编号": "J2", "端点": ["P1", "P3"], "端点端口": ["frontMount", "hub"], "说明": "刚性"},
            ],
        },
        "入模数值参数": {
            "bodyMass": body_mass,
            "pitchInertia": pitch_inertia,
            "initialBodyX": initial_body_x,
            "initialBodyZ": round(wheel_radius - dz_wheel, 6),
            "initialPitch": 0.0,
            "contactK": 5.0e4,
            "contactC": 1200.0,
            "frictionMu": friction_mu,
            "stop_time_s": stop_time_s,
            "output_interval_s": output_interval_s,
            "max_step_s": max_step_s,
            "tolerance": 1e-5,
            "轮组": [
                {
                    "id": "rear", "名称": "后主轮", "挂载点": "车架",
                    "dx": -dx_half, "dz": dz_wheel, "radius": wheel_radius,
                    "wheelInertia": 0.015, "wheelMass": 1.0, "driven": True, "torqueLimit": torque_limit,
                },
                {
                    "id": "front", "名称": "前主轮", "挂载点": "车架",
                    "dx": dx_half, "dz": dz_wheel, "radius": wheel_radius,
                    "wheelInertia": 0.015, "wheelMass": 1.0, "driven": True, "torqueLimit": torque_limit,
                },
            ],
            "机构": [],
            "地形": {
                "类型": "纯上",
                "firstRiserX": first_riser_x,
                "stepCount": step_count,
                "stepRise": step_rise,
                "stepRun": step_run,
            },
        },
    }


def _write_shared_budget(
    project: Path,
    *,
    fee_usd: str = "10.00",
    requests_cap: int = 16,
    repairs_cap: int = 8,
    parse_limit: int = 6,
    compile_limit: int = 6,
    simulate_limit: int = 6,
    single_output: int = MAX_OUTPUT_TOKENS,
    total_output: int | None = None,
    model_name: str = MODEL,
) -> tuple[dict, str]:
    auth_dir = project / "执行授权"
    auth_dir.mkdir(parents=True, exist_ok=True)
    proposal_rel = "执行授权/执行提案.md"
    proposal_path = project / proposal_rel
    proposal_bytes = f"# {project.name} 离线单测执行提案\n".encode("utf-8")
    proposal_path.write_bytes(proposal_bytes)

    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    _, info = model_info(model_name)
    out_total = requests_cap * single_output if total_output is None else total_output
    shared = {
        "编号": f"v13-test-{sha256(project.name.encode('utf-8')).hexdigest()[:8]}",
        "状态": "已批准",
        "项目": project.name,
        "模型": model_name,
        "批准原文": "批准",
        "依据说明": "离线单元测试授权",
        "开始UTC": (now - timedelta(hours=1)).isoformat(),
        "截止UTC": (now + timedelta(hours=4)).isoformat(),
        "提案相对路径": proposal_rel,
        "提案SHA256": sha256(proposal_bytes).hexdigest(),
        "请求次数": requests_cap,
        "纠错轮数": repairs_cap,
        "纠错请求次数": repairs_cap,
        "输入token": requests_cap * 600000,
        "输出token": out_total,
        "单次输入": 600000,
        "单次输出": single_output,
        "请求超时秒": 600,
        "费用USD": str(fee_usd),
        "解析次数": parse_limit,
        "编译次数": compile_limit,
        "仿真次数": simulate_limit,
        "解析超时秒": 120,
        "编译超时秒": 300,
        "仿真超时秒": 300,
        "输入单价USD每百万": str(info["peak_input_usd_per_m"]),
        "输出单价USD每百万": str(info["peak_output_usd_per_m"]),
    }
    raw = json_bytes(shared)
    (auth_dir / "共享预算.json").write_bytes(raw)
    return shared, sha256(raw).hexdigest()


def _setup_loop_project(
    tmp_root: Path,
    candidate: dict,
    *,
    name: str = "CtrlLoopDemo",
    need_text: str = "验证自主控制闭环迭代与物理诊断",
    r0_vars: str = "",
    r0_eqs: str | None = None,
    r0_with_primitives: bool = False,
    budget_kwargs: dict | None = None,
) -> dict:
    """在 tmp_root/projects/<name> 中构造完整已确认多体项目、映射要求、探针与 Round 0 装配。"""
    project = tmp_root / "projects" / name
    project.mkdir(parents=True, exist_ok=True)
    input_id = "1" * 64
    req_id = "2" * 64
    reply_id = "3" * 64
    design_id = "4" * 64

    (project / "读表记录" / input_id).mkdir(parents=True, exist_ok=True)
    (project / "读表记录" / input_id / "设计输入.json").write_bytes(
        json_bytes({"任务原文": need_text, "三页规格": []})
    )
    (project / "任务需求.txt").write_text(need_text, encoding="utf-8")

    version = {
        "项目": project.name,
        "输入记录": input_id,
        "请求SHA256": req_id,
        "原始回复SHA256": reply_id,
        "来源": "离线人工样本",
        "整车候选": candidate,
    }
    receipt = {
        "项目": project.name,
        "输入记录": input_id,
        "请求SHA256": req_id,
        "原始回复SHA256": reply_id,
        "来源": "离线人工样本",
        "设计SHA256": design_id,
        "确认": "明确批准整车设计及参数",
        "确认者": "test-user",
        "测试用户": True,
    }
    conf_dir = project / "设计审阅" / f"确认-{design_id}"
    conf_dir.mkdir(parents=True, exist_ok=True)
    (conf_dir / "确认回执.json").write_bytes(json_bytes(receipt))
    (conf_dir / "确认设计.json").write_bytes(json_bytes({"确认回执": receipt, "设计版本": version}))

    shared, auth_sha = _write_shared_budget(project, **(budget_kwargs or {}))
    need, requirements = gen.mapping(project, design_id, version)
    mapping_sha = tools.digest_file(project / "生成条件" / design_id / "映射要求.json")

    mb_probe_dir, mb_probe = _make_mb_probe_dir(tmp_root)
    prim_probe_dir, prim_probe = _make_prim_probe_dir(tmp_root)

    if r0_eqs is None:
        has_slider = any(m["id"] == "noseSlider" for m in requirements["multibody_spec"]["mechanisms"])
        has_nose = any(w["id"] == "nose" for w in requirements["multibody_spec"]["wheels"])
        eq_lines = [
            "  rear_cmdTorque = 8.0;",
            "  front_cmdTorque = 8.0;",
        ]
        if has_nose:
            eq_lines.append("  nose_cmdTorque = 2.0;")
        if has_slider:
            eq_lines.append("  noseSlider_cmdS = 0.02;")
        r0_eqs = "\n".join(eq_lines)

    sysml_src = sysml_connections.build_sysml_skeleton(candidate, requirements["parameters"])
    r0_dir, r0_manifest, r0_report = mba.save_multibody_bundle(
        project,
        design_id,
        requirements,
        model_name="LoopTestVehicle",
        sysml_source=sysml_src,
        control_vars=r0_vars,
        control_equations=r0_eqs,
        probe=mb_probe,
        primitives_probe=prim_probe if r0_with_primitives else None,
        gate_version=mba.CONTROL_GATE_VERSION if r0_with_primitives else None,
        candidate=candidate,
        request_action="双源码生成",
    )
    assert r0_report["status"] == "PASS", r0_report
    r0_manifest_sha = tools.digest_file(r0_dir / "manifest.json")

    return {
        "project": project,
        "design_id": design_id,
        "input_id": input_id,
        "req_id": req_id,
        "version": version,
        "receipt": receipt,
        "candidate": candidate,
        "need": need,
        "requirements": requirements,
        "mapping_sha": mapping_sha,
        "shared": shared,
        "auth_sha": auth_sha,
        "mb_probe_dir": mb_probe_dir,
        "mb_probe": mb_probe,
        "prim_probe_dir": prim_probe_dir,
        "prim_probe": prim_probe,
        "r0_dir": r0_dir,
        "r0_manifest": r0_manifest,
        "r0_manifest_sha": r0_manifest_sha,
    }


def _openai_envelope_bytes(
    control_vars: str,
    control_equations: str,
    *,
    strategy_summary: str | None = None,
    prompt_tokens: int = 8000,
    completion_tokens: int = 4000,
) -> bytes:
    inner: dict[str, str] = {
        "control_vars": control_vars,
        "control_equations": control_equations,
    }
    if strategy_summary is not None:
        inner["strategy_summary"] = strategy_summary
    return json.dumps({
        "id": "chatcmpl-offline-test",
        "model": MODEL,
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
        "choices": [{
            "finish_reason": "stop",
            "message": {
                "content": json.dumps(inner, ensure_ascii=False),
            },
        }],
    }, ensure_ascii=False).encode("utf-8")


def _wheel_on_polyline(
    x: float,
    radius: float,
    faces: list[float],
    levels: list[float],
) -> tuple[float, float, float, int, float]:
    """给定轮心横坐标 x，计算无穿入、紧贴折线地形的 (z, contactX, contactZ, supportStep, contactUpRatio)。"""
    idx = bisect_right(faces, x)
    base_z = levels[idx]
    best_z = base_z + radius
    cx, cz = x, base_z
    sup_step = idx if (idx > 0 and levels[idx] > levels[idx - 1]) else 0
    up_ratio = 1.0

    for i, fx in enumerate(faces):
        z_low, z_high = levels[i], levels[i + 1]
        if z_high <= z_low:
            continue
        if fx - radius < x < fx:
            dx = fx - x
            h_sq = max(0.0, radius * radius - dx * dx)
            cand_z = z_high + math.sqrt(h_sq)
            if cand_z > best_z:
                best_z = cand_z
                cx, cz = fx, z_high
                sup_step = i + 1
                up_ratio = max(0.15, (best_z - z_high) / radius)
    return best_z, cx, cz, sup_step, up_ratio


def _build_multibody_rows(
    manifest: dict,
    *,
    x_end: float,
    stall_x: float | None = None,
    stall_time_s: float = 2.0,
    energy_jump_J: float = 0.0,
    wheel_drive_torque: float = 12.0,
    custom_stall_builder=None,
) -> list[dict[str, float]]:
    """按 manifest 生成物理自洽、可完整通过 interpret_multibody 与 diagnose_multibody 的合成轨迹行。"""
    stop_time = float(manifest["stop_time_s"])
    dt = float(manifest["output_interval_s"])
    intervals = int(manifest["intervals"])
    params = manifest["parameters"]
    faces = list(manifest["terrain_arrays"]["faces"])
    levels = list(manifest["terrain_arrays"]["levels"])
    wheels = list(manifest["multibody_spec"]["wheels"])
    mechs = list(manifest["multibody_spec"]["mechanisms"])

    x0 = float(params.get("initialBodyX", 0.30))
    target_x = stall_x if stall_x is not None else x_end
    move_duration = stall_time_s if stall_x is not None else max(dt, stop_time - 1.0)
    vx_move = (target_x - x0) / max(1e-6, move_duration)

    rows: list[dict[str, float]] = []
    for k in range(intervals + 1):
        t = round(k * dt, 9)
        if k == intervals:
            t = stop_time

        if custom_stall_builder is not None:
            rows.append(custom_stall_builder(t, k, manifest))
            continue

        if t <= move_duration:
            xb = x0 + vx_move * t
            vx = vx_move
        else:
            xb = target_x
            vx = 0.0

        main_ws = [w for w in wheels if w.get("mount") == "chassis"]
        if len(main_ws) >= 2:
            w_rear = min(main_ws, key=lambda w: float(w["dx"]))
            w_front = max(main_ws, key=lambda w: float(w["dx"]))
            xr = xb + float(w_rear["dx"])
            xf = xb + float(w_front["dx"])
            zr, *_ = _wheel_on_polyline(xr, float(w_rear["radius"]), faces, levels)
            zf, *_ = _wheel_on_polyline(xf, float(w_front["radius"]), faces, levels)
            span = max(0.1, float(w_front["dx"]) - float(w_rear["dx"]))
            pitch = math.atan2(zf - zr, span)
            dz_avg = 0.5 * (float(w_rear["dz"]) + float(w_front["dz"]))
            zb = 0.5 * (zr + zf) - dz_avg
        else:
            pitch = 0.0
            zb = float(params.get("initialBodyZ", 0.20))

        mech_e = 100.0 + (energy_jump_J if t >= 0.5 * stop_time else 0.0)
        row: dict[str, float] = {
            "time": t,
            "xBody": xb,
            "zBody": zb,
            "pitch": pitch,
            "vx": vx,
            "vz": 0.0,
            "pitchRate": 0.0,
            "mechanicalEnergy": mech_e,
            "driveWork": 0.0,
            "dissipatedEnergy": 0.0,
            "energyResidual": mech_e - 100.0,
            "energyResidualRatio": abs(mech_e - 100.0) / max(1.0, abs(mech_e - 100.0)),
            "maxCenterIntrusion": 0.0,
            "maxCompressionRatio": 0.01,
            "maxStopPenetration": 0.0,
        }

        for w in wheels:
            wid = w["id"]
            rad = float(w["radius"])
            if w.get("mount") == "chassis":
                wx = xb + float(w["dx"])
                wz, cx, cz, sup_step, up_ratio = _wheel_on_polyline(wx, rad, faces, levels)
                cn = 200.0
                cup = cn * up_ratio
                comp = 0.001
            else:
                # 挂在伸缩杆上的辅助轮（悬空在前方安全高度）
                wx = xb + 0.44
                wz_ground, *_ = _wheel_on_polyline(wx, rad, faces, levels)
                wz = wz_ground + 0.05
                cx, cz = wx, wz - rad
                sup_step = 0
                cn = 0.0
                cup = 0.0
                comp = 0.0

            tlim = float(params.get(f"{wid}_torqueLimit", 20.0))
            tau = min(wheel_drive_torque, tlim) if w.get("driven", True) else 0.0
            omega = vx / rad if rad > 0 else 0.0
            row.update({
                f"{wid}_x": wx,
                f"{wid}_z": wz,
                f"{wid}_vx": vx,
                f"{wid}_omegaCW": omega,
                f"{wid}_relOmega": omega,
                f"{wid}_supportStep": float(sup_step),
                f"{wid}_topSupport": cup if sup_step > 0 else 0.0,
                f"{wid}_contactX": cx,
                f"{wid}_contactZ": cz,
                f"{wid}_contactUp": cup,
                f"{wid}_contactNormal": cn,
                f"{wid}_compression": comp,
                f"{wid}_compressionRatio": comp / rad,
                f"{wid}_centerIntrusion": 0.0,
                f"{wid}_driveTorque": tau,
            })

        for m in mechs:
            mid = m["id"]
            if m["type"] == "直线伸缩":
                row.update({
                    f"{mid}_s": 0.02,
                    f"{mid}_v": 0.0,
                    f"{mid}_fDrive": 20.0,
                    f"{mid}_stopPenetration": 0.0,
                })
            else:
                row.update({
                    f"{mid}_phiDeg": 0.0,
                    f"{mid}_w": 0.0,
                    f"{mid}_tauDrive": 10.0,
                    f"{mid}_stopTipPenetration": 0.0,
                })

        rows.append(row)
    return rows


def _make_quasi_static_stall_builder(
    *,
    step_rise: float = 0.13,
    wheel_radius: float = 0.14,
    first_riser_x: float = 1.0,
    rear_fn: float = 300.0,
    front_fn: float = 150.0,
):
    """构造准静态越阶无解卡阶轨迹（前主轮已上阶、后主轮卡于立面、全程无地形穿入、扭矩未饱和以单独检验准静态判据）。"""
    def _builder(t: float, _k: int, manifest: dict) -> dict[str, float]:
        faces = list(manifest["terrain_arrays"]["faces"])
        levels = list(manifest["terrain_arrays"]["levels"])
        stalled = t >= 2.0
        xb_stall = first_riser_x - wheel_radius - 0.001 + 0.24  # rear at first_riser_x - r - 1 mm
        x0 = float(manifest["parameters"].get("initialBodyX", 0.30))
        xb = xb_stall if stalled else x0 + (xb_stall - x0) * (t / 2.0)
        vx = 0.0 if stalled else (xb_stall - x0) / 2.0

        x_rear = first_riser_x - wheel_radius - 0.001 if stalled else xb - 0.24
        x_front = xb + 0.24
        z_rear = wheel_radius
        z_front, f_cx, f_cz, f_sup, f_up_ratio = _wheel_on_polyline(x_front, wheel_radius, faces, levels)
        if stalled:
            z_front = step_rise + wheel_radius
            f_cx, f_cz, f_sup, f_up_ratio = x_front, step_rise, 1, 1.0
        pitch = math.atan2(z_front - z_rear, max(0.1, x_front - x_rear))

        row: dict[str, float] = {
            "time": t,
            "xBody": xb,
            "zBody": 0.5 * (z_front + z_rear) + 0.07,
            "pitch": pitch,
            "vx": vx,
            "vz": 0.0,
            "pitchRate": 0.0,
            "mechanicalEnergy": 100.0,
            "driveWork": 0.0,
            "dissipatedEnergy": 0.0,
            "energyResidual": 0.0,
            "energyResidualRatio": 0.0,
            "maxCenterIntrusion": 0.0,
            "maxCompressionRatio": 0.01,
            "maxStopPenetration": 0.0,
        }
        rear_cz = min(step_rise, z_rear)
        rear_cup = rear_fn * max(0.0, (z_rear - rear_cz) / wheel_radius) if stalled else rear_fn
        row.update({
            "rear_x": x_rear,
            "rear_z": z_rear,
            "rear_vx": vx,
            "rear_omegaCW": 0.0,
            "rear_relOmega": 0.0,
            "rear_supportStep": 0.0,
            "rear_topSupport": 0.0,
            "rear_contactX": first_riser_x if stalled else x_rear,
            "rear_contactZ": rear_cz if stalled else 0.0,
            "rear_contactUp": rear_cup,
            "rear_contactNormal": rear_fn,
            "rear_compression": 0.001,
            "rear_compressionRatio": 0.001 / wheel_radius,
            "rear_centerIntrusion": 0.0,
            "rear_driveTorque": 15.0,
            "front_x": x_front,
            "front_z": z_front,
            "front_vx": vx,
            "front_omegaCW": 0.0,
            "front_relOmega": 0.0,
            "front_supportStep": float(f_sup),
            "front_topSupport": front_fn * f_up_ratio if f_sup > 0 else 0.0,
            "front_contactX": f_cx,
            "front_contactZ": f_cz,
            "front_contactUp": front_fn * f_up_ratio,
            "front_contactNormal": front_fn,
            "front_compression": 0.001,
            "front_compressionRatio": 0.001 / wheel_radius,
            "front_centerIntrusion": 0.0,
            "front_driveTorque": 10.0,
        })
        for w in manifest["multibody_spec"]["wheels"]:
            wid = w["id"]
            if wid in ("rear", "front"):
                continue
            rad = float(w["radius"])
            wx = xb + 0.44
            wz_g, *_ = _wheel_on_polyline(wx, rad, faces, levels)
            wz = wz_g + 0.06
            row.update({
                f"{wid}_x": wx,
                f"{wid}_z": wz,
                f"{wid}_vx": vx,
                f"{wid}_omegaCW": 0.0,
                f"{wid}_relOmega": 0.0,
                f"{wid}_supportStep": 0.0,
                f"{wid}_topSupport": 0.0,
                f"{wid}_contactX": wx,
                f"{wid}_contactZ": wz - rad,
                f"{wid}_contactUp": 0.0,
                f"{wid}_contactNormal": 0.0,
                f"{wid}_compression": 0.0,
                f"{wid}_compressionRatio": 0.0,
                f"{wid}_centerIntrusion": 0.0,
                f"{wid}_driveTorque": 2.0 if w.get("driven", True) else 0.0,
            })
        for m in manifest["multibody_spec"]["mechanisms"]:
            mid = m["id"]
            if m["type"] == "直线伸缩":
                row.update({
                    f"{mid}_s": 0.02,
                    f"{mid}_v": 0.0,
                    f"{mid}_fDrive": 25.0,
                    f"{mid}_stopPenetration": 0.0,
                })
        return row
    return _builder


def _record_synthetic_run(
    project: Path,
    sources: Path,
    rows: list[dict[str, float]],
    *,
    parse_attempt: int = 1,
    compile_attempt: int = 1,
    sim_attempt: int = 1,
    write_readback: bool = True,
    sim_duration_s: float | None = None,
) -> dict:
    """在真实 SQLite 工具账本与 build_root 中写入一份完整绑定且可通过 traj.load_run 的合成运行证据。"""
    manifest, manifest_sha, _ = tools.bound_sources(project, sources)
    design_id = manifest["design_sha256"]
    mapping_sha = tools.digest_file(project / "生成条件" / design_id / "映射要求.json")
    source_key = sha256((manifest_sha + mapping_sha).encode("ascii")).hexdigest()
    authority, auth_sha, _ = tools.tool_authority(project)
    build_root = tools.build_root(project)
    build_root.mkdir(parents=True, exist_ok=True)

    # Parse
    parse_dir = build_root / f"parse-{parse_attempt:02d}-{source_key[:16]}"
    parse_dir.mkdir(parents=True, exist_ok=True)
    parse_res = {
        "operation": "parse",
        "status": "PASS",
        "attempt": parse_attempt,
        "dependency_attempt": None,
        "evidence_dir": str(parse_dir),
        "source_binding_sha256": source_key,
        "manifest_sha256": manifest_sha,
        "mapping_sha256": mapping_sha,
        "design_sha256": design_id,
        "authority_sha256": auth_sha,
        "transport": "MCP_STDIO",
        "sysml": {"status": "PASS"},
        "parameter_mapping": {"status": "PASS"},
    }
    with tools.ledger(project, create=True) as conn:
        tools.claim(conn, "parse", parse_attempt, source_key, authority, auth_sha, None)
    (parse_dir / "tool-result.json").write_bytes(json_bytes(parse_res))
    tools.finish(project, "parse", parse_attempt, parse_res)

    # Compile
    comp_dir = build_root / f"compile-{compile_attempt:02d}-{source_key[:16]}"
    comp_dir.mkdir(parents=True, exist_ok=True)
    comp_res = {
        "operation": "compile",
        "status": "PASS",
        "attempt": compile_attempt,
        "dependency_attempt": parse_attempt,
        "evidence_dir": str(comp_dir),
        "build_path": str(comp_dir),
        "source_binding_sha256": source_key,
        "manifest_sha256": manifest_sha,
        "mapping_sha256": mapping_sha,
        "design_sha256": design_id,
        "authority_sha256": auth_sha,
        "transport": "MCP_STDIO",
        "compiled_parameter_readback": {"status": "PASS"},
        "compiled_settings_readback": {"status": "PASS"},
        "compiled_terrain_readback": {"status": "PASS"},
    }
    with tools.ledger(project, create=True) as conn:
        tools.claim(conn, "compile", compile_attempt, source_key, authority, auth_sha, parse_attempt)
    (comp_dir / "tool-result.json").write_bytes(json_bytes(comp_res))
    tools.finish(project, "compile", compile_attempt, comp_res)

    # Simulate + CSV
    sim_dir = build_root / f"simulate-{sim_attempt:02d}-{source_key[:16]}"
    sim_dir.mkdir(parents=True, exist_ok=True)
    csv_path = comp_dir / f"run-{sim_attempt:02d}_res.csv"
    fieldnames = list(tools.result_names(manifest))
    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow({col: row[col] for col in fieldnames})
    csv_sha = tools.digest_file(csv_path)

    flag = f"-maxStepSize={manifest['max_step_s']:.16g}"
    sim_res = {
        "operation": "simulate",
        "status": "PASS",
        "attempt": sim_attempt,
        "dependency_attempt": compile_attempt,
        "evidence_dir": str(sim_dir),
        "source_binding_sha256": source_key,
        "manifest_sha256": manifest_sha,
        "mapping_sha256": mapping_sha,
        "design_sha256": design_id,
        "authority_sha256": auth_sha,
        "transport": "MCP_STDIO",
        "csv_path": str(csv_path),
        "csv_sha256": csv_sha,
        "solver": "dassl",
        "runtime_settings_pid": 9000 + sim_attempt,
        "max_step_runtime_argument": flag,
        "process": {
            "launched": True,
            "pid": 9000 + sim_attempt,
            "command": ["mock.exe", "-s=dassl", flag],
            **({"duration_s": float(sim_duration_s)} if sim_duration_s is not None else {}),
        },
    }
    with tools.ledger(project, create=True) as conn:
        tools.claim(conn, "simulate", sim_attempt, source_key, authority, auth_sha, compile_attempt)
    (sim_dir / "tool-result.json").write_bytes(json_bytes(sim_res))
    tools.finish(project, "simulate", sim_attempt, sim_res)

    rb_path = None
    if write_readback:
        rb_path = sim_dir / f"readback-sim{sim_attempt:02d}.json"
        rb_res = {
            "operation": "readback",
            "status": "PASS",
            "transport": "MCP_STDIO",
            "source_binding_sha256": source_key,
            "evidence_path": str(rb_path),
            "simulation_attempt": sim_attempt,
            "simulation_status": "PASS",
            "csv_path": str(csv_path),
            "csv_sha256": csv_sha,
            "finished_utc": datetime.now(timezone.utc).isoformat(),
            "output_grid": {"observed_points": int(manifest["intervals"]) + 1},
        }
        rb_path.write_bytes(json_bytes(rb_res))

    return {
        "parse": parse_res,
        "compile": comp_res,
        "simulate": sim_res,
        "csv_path": csv_path,
        "readback_path": rb_path,
    }


class _SyntheticToolRunner:
    """按真实 SQLite 工具账本与 build_root 契约执行的离线工具桩（记录调用序列、支持注入编译失败/自定义轨迹）。"""

    def __init__(
        self,
        *,
        rows_factory,
        compile_fail_attempts: set[int] | None = None,
        compile_fail_errors: list[str] | None = None,
        interrupt_on: tuple[str, int] | None = None,
        sim_durations: dict[int, float] | None = None,
    ):
        self.rows_factory = rows_factory
        self.compile_fail_attempts = set(compile_fail_attempts or ())
        self.compile_fail_errors = list(compile_fail_errors or ["Error: Variable missingVar not found in scope."])
        self.interrupt_on = interrupt_on
        self.sim_durations = dict(sim_durations or {})
        self.calls: list[tuple[str, int, str]] = []
        self._compile_call_count = 0
        self._sim_call_count = 0

    def __call__(
        self,
        operation: str,
        project: Path,
        sources: Path,
        attempt: int,
        compile_attempt: int = 1,
    ) -> dict:
        self.calls.append((operation, attempt, sources.name))
        if self.interrupt_on == (operation, attempt):
            raise KeyboardInterrupt("simulated Ctrl+C during tool execution")

        manifest, manifest_sha, _ = tools.bound_sources(project, sources)
        design_id = manifest["design_sha256"]
        mapping_sha = tools.digest_file(project / "生成条件" / design_id / "映射要求.json")
        source_key = sha256((manifest_sha + mapping_sha).encode("ascii")).hexdigest()
        authority, auth_sha, _ = tools.tool_authority(project)
        build_root = tools.build_root(project)
        build_root.mkdir(parents=True, exist_ok=True)

        if operation == "parse":
            work = build_root / f"parse-{attempt:02d}-{source_key[:16]}"
            work.mkdir(parents=True, exist_ok=True)
            res = {
                "operation": "parse",
                "status": "PASS",
                "attempt": attempt,
                "dependency_attempt": None,
                "evidence_dir": str(work),
                "source_binding_sha256": source_key,
                "manifest_sha256": manifest_sha,
                "mapping_sha256": mapping_sha,
                "design_sha256": design_id,
                "authority_sha256": auth_sha,
                "transport": "MCP_STDIO",
                "sysml": {"status": "PASS"},
                "parameter_mapping": {"status": "PASS"},
            }
            with tools.ledger(project, create=True) as conn:
                tools.claim(conn, "parse", attempt, source_key, authority, auth_sha, None)
            (work / "tool-result.json").write_bytes(json_bytes(res))
            tools.finish(project, "parse", attempt, res)
            return res

        if operation == "compile":
            self._compile_call_count += 1
            work = build_root / f"compile-{attempt:02d}-{source_key[:16]}"
            work.mkdir(parents=True, exist_ok=True)
            with tools.ledger(project, create=True) as conn:
                parsed = tools.prior_result(conn, "parse", source_key)
                dep = parsed["attempt"]
                tools.claim(conn, "compile", attempt, source_key, authority, auth_sha, dep)
            if self._compile_call_count in self.compile_fail_attempts:
                res = {
                    "operation": "compile",
                    "status": "FAIL",
                    "attempt": attempt,
                    "dependency_attempt": dep,
                    "evidence_dir": str(work),
                    "build_path": str(work),
                    "source_binding_sha256": source_key,
                    "manifest_sha256": manifest_sha,
                    "mapping_sha256": mapping_sha,
                    "design_sha256": design_id,
                    "authority_sha256": auth_sha,
                    "transport": "MCP_STDIO",
                    "reason": "OpenModelica 编译失败",
                    "omc_error_lines": list(self.compile_fail_errors),
                    "omc_errors": "\n".join(self.compile_fail_errors),
                }
            else:
                res = {
                    "operation": "compile",
                    "status": "PASS",
                    "attempt": attempt,
                    "dependency_attempt": dep,
                    "evidence_dir": str(work),
                    "build_path": str(work),
                    "source_binding_sha256": source_key,
                    "manifest_sha256": manifest_sha,
                    "mapping_sha256": mapping_sha,
                    "design_sha256": design_id,
                    "authority_sha256": auth_sha,
                    "transport": "MCP_STDIO",
                    "compiled_parameter_readback": {"status": "PASS"},
                    "compiled_settings_readback": {"status": "PASS"},
                    "compiled_terrain_readback": {"status": "PASS"},
                }
            (work / "tool-result.json").write_bytes(json_bytes(res))
            tools.finish(project, "compile", attempt, res)
            return res

        if operation == "simulate":
            self._sim_call_count += 1
            work = build_root / f"simulate-{attempt:02d}-{source_key[:16]}"
            work.mkdir(parents=True, exist_ok=True)
            with tools.ledger(project, create=True) as conn:
                compiled = tools.prior_result(conn, "compile", source_key, compile_attempt)
                tools.claim(conn, "simulate", attempt, source_key, authority, auth_sha, compile_attempt)
            comp_dir = Path(compiled["build_path"])
            csv_path = comp_dir / f"run-{attempt:02d}_res.csv"
            rows = self.rows_factory(self._sim_call_count, manifest, sources)
            fieldnames = list(tools.result_names(manifest))
            with csv_path.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=fieldnames)
                writer.writeheader()
                for row in rows:
                    writer.writerow({col: row[col] for col in fieldnames})
            csv_sha = tools.digest_file(csv_path)
            flag = f"-maxStepSize={manifest['max_step_s']:.16g}"
            sim_dur = self.sim_durations.get(self._sim_call_count)
            res = {
                "operation": "simulate",
                "status": "PASS",
                "attempt": attempt,
                "dependency_attempt": compile_attempt,
                "evidence_dir": str(work),
                "source_binding_sha256": source_key,
                "manifest_sha256": manifest_sha,
                "mapping_sha256": mapping_sha,
                "design_sha256": design_id,
                "authority_sha256": auth_sha,
                "transport": "MCP_STDIO",
                "csv_path": str(csv_path),
                "csv_sha256": csv_sha,
                "solver": "dassl",
                "runtime_settings_pid": 8000 + attempt,
                "max_step_runtime_argument": flag,
                "process": {
                    "launched": True,
                    "pid": 8000 + attempt,
                    "command": ["mock.exe", "-s=dassl", flag],
                    **({"duration_s": float(sim_dur)} if sim_dur is not None else {}),
                },
            }
            (work / "tool-result.json").write_bytes(json_bytes(res))
            tools.finish(project, "simulate", attempt, res)
            return res

        if operation == "readback":
            with tools.ledger(project) as conn:
                sim = tools.prior_result(conn, "simulate", source_key, attempt)
            sim_dir = Path(sim["evidence_dir"])
            rb_path = sim_dir / f"readback-sim{attempt:02d}.json"
            res = {
                "operation": "readback",
                "status": "PASS",
                "transport": "MCP_STDIO",
                "source_binding_sha256": source_key,
                "evidence_path": str(rb_path),
                "simulation_attempt": attempt,
                "simulation_status": sim["status"],
                "csv_path": sim["csv_path"],
                "csv_sha256": sim["csv_sha256"],
                "finished_utc": datetime.now(timezone.utc).isoformat(),
                "output_grid": {"observed_points": int(manifest["intervals"]) + 1},
            }
            rb_path.write_bytes(json_bytes(res))
            return res

        raise ValueError(f"Unsupported mock operation: {operation}")


# ---------------------------------------------------------------------------
# Module 1: Convergence COMPLETED, Lineage/Hash Chain & Budget Accounting
# ---------------------------------------------------------------------------
class TestConvergenceLineageAndBudgetAccounting(unittest.TestCase):
    def test_design_followup_control_loop_action_and_usage_accounting(self):
        # 1. SOURCE_REPAIRS must remain strictly untouched
        self.assertEqual(
            followup.SOURCE_REPAIRS,
            {"SysML源码纠错": "sysml", "Modelica源码纠错": "modelica"},
        )
        self.assertEqual(followup.CONTROL_LOOP_ACTION, "Modelica控制闭环纠错")
        self.assertEqual(cl.CONTROL_LOOP_ACTION, "Modelica控制闭环纠错")

        with tempfile.TemporaryDirectory() as td:
            project = Path(td) / "budget_proj"
            project.mkdir()
            record_id = "a" * 64
            first_sha = "b" * 64
            now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
            deadline = (now + timedelta(hours=2)).isoformat()
            _, info = model_info(MODEL)
            in_rate = Decimal(info["peak_input_usd_per_m"])
            out_rate = Decimal(info["peak_output_usd_per_m"])

            limits = {
                "编号": "v13-ctrl-budget-01",
                "状态": "已批准",
                "项目": project.name,
                "模型": MODEL,
                "开始UTC": (now - timedelta(hours=1)).isoformat(),
                "截止UTC": deadline,
                "请求次数": 8,
                "纠错轮数": 4,
                "纠错请求次数": 4,
                "输入token": 4800000,
                "输出token": 8 * MAX_OUTPUT_TOKENS,
                "单次输入": 600000,
                "单次输出": MAX_OUTPUT_TOKENS,
                "请求超时秒": 600,
                "费用USD": "10.00",
                "输入单价USD每百万": str(in_rate),
                "输出单价USD每百万": str(out_rate),
            }
            first_auth = {
                "动作": design_http.ACTION,
                "状态": "已批准",
                "项目": project.name,
                "输入记录": record_id,
                "请求SHA256": first_sha,
                "模型": MODEL,
                "分配请求数": 1,
                "共享预算编号": limits["编号"],
                "用户批准记录": "离线测试",
                "截止UTC": deadline,
                "输入上限": 600000,
                "输出上限": MAX_OUTPUT_TOKENS,
                "输入单价USD每百万": str(in_rate),
                "输出单价USD每百万": str(out_rate),
                "请求超时秒": 600,
            }
            (project / "执行授权").mkdir(parents=True)
            (project / "执行授权" / "共享预算.json").write_bytes(json_bytes(limits))
            (project / "执行授权" / "首次设计.json").write_bytes(json_bytes(first_auth))

            # Seed completed 首次整车设计 slot
            first_slot = project / "执行记录" / design_http.ACTION
            (first_slot / "响应").mkdir(parents=True)
            first_raw = json_bytes({
                "id": "chatcmpl-first",
                "usage": {"prompt_tokens": 10000, "completion_tokens": 5000},
                "choices": [{"finish_reason": "stop", "message": {"content": "{}"}}],
            })
            (first_slot / "启动.json").write_bytes(json_bytes({
                "动作": design_http.ACTION,
                "请求SHA256": first_sha,
                "输入记录": record_id,
                "启动UTC": now.isoformat(),
                "执行授权": first_auth,
                "共享预算": limits,
            }))
            (first_slot / "响应" / "原始回复.json").write_bytes(first_raw)
            (first_slot / "响应" / "HTTP.json").write_bytes(json_bytes({
                "请求SHA256": first_sha,
                "原始回复SHA256": sha256(first_raw).hexdigest(),
                "HTTP状态": 200,
            }))

            before = followup.usage(project)
            self.assertEqual(before["请求"], 1)
            self.assertEqual(before["纠错"], 0)
            self.assertEqual(before["源码纠错请求次数"], 0)

            # Unauthorized action still blocked
            body = {
                **streaming_settings(MODEL, max_tokens=65536),
                "messages": [{"role": "user", "content": '{"round":1}'}],
            }
            with self.assertRaisesRegex(ValueError, "动作超出本次执行范围"):
                followup.request(project, record_id, first_sha, "未授权动作", body)

            # CONTROL_LOOP_ACTION admitted & metered cleanly via mocked local subprocess
            reply_bytes = _openai_envelope_bytes(
                "", "  rear_cmdTorque = 20.0;",
                prompt_tokens=12000, completion_tokens=8000,
            )

            def _fake_http_subprocess(cmd, *, input, timeout, check):
                slot_dir = Path(cmd[-1])
                resp_dir = slot_dir / "响应"
                resp_dir.mkdir(parents=True, exist_ok=True)
                (resp_dir / "原始回复.json").write_bytes(reply_bytes)
                (resp_dir / "HTTP.json").write_bytes(json_bytes({
                    "请求SHA256": sha256(input).hexdigest(),
                    "原始回复SHA256": sha256(reply_bytes).hexdigest(),
                    "HTTP状态": 200,
                }))
                return subprocess.CompletedProcess(cmd, 0)

            with patch.object(followup, "api_key", return_value="sk-offline-test-key"), \
                    patch.object(followup.subprocess, "run", side_effect=_fake_http_subprocess):
                got_raw, got_slot = followup.request(
                    project,
                    record_id,
                    first_sha,
                    followup.CONTROL_LOOP_ACTION,
                    body,
                    metadata={"闭环轮次": 1, "闭环编号": "loop-01"},
                )

            self.assertEqual(got_raw, reply_bytes)
            self.assertEqual(got_slot.name, "后续-01")
            launch_meta = json.loads((got_slot / "启动.json").read_bytes())
            self.assertEqual(launch_meta["动作"], "Modelica控制闭环纠错")
            self.assertEqual(launch_meta["闭环轮次"], 1)

            after = followup.usage(project)
            self.assertEqual(after["请求"], 2)
            self.assertEqual(after["纠错"], 1)
            self.assertEqual(after["纠错请求次数"], 1)
            self.assertEqual(after["源码纠错请求次数"], 0, "控制闭环纠错绝不能污染源码纠错请求次数")
            expected_delta = (Decimal(12000) * in_rate + Decimal(8000) * out_rate) / Decimal(1_000_000)
            self.assertEqual(after["估算费用USD上界"] - before["估算费用USD上界"], expected_delta)

    def test_round0_stall_to_round1_primitives_completed_lineage_and_diff(self):
        with tempfile.TemporaryDirectory() as td, ExitStack() as stack:
            tmp = Path(td)
            _patch_dual_attr(stack, "design_tools", "ROOT", tmp)

            cand = _telescopic_ascent_candidate(step_count=2, step_rise=0.12, step_run=0.35, first_riser_x=1.0)
            env = _setup_loop_project(tmp, cand, name="ConvergeProj", r0_with_primitives=False)
            project = env["project"]
            r0_dir = env["r0_dir"]

            # Seed Round 0 simulation: stalls before step 1 (0/2 passed, credibility PASS, underdriven)
            r0_rows = _build_multibody_rows(env["r0_manifest"], x_end=0.65, stall_x=0.65, wheel_drive_torque=8.0)
            _record_synthetic_run(project, r0_dir, r0_rows, parse_attempt=1, compile_attempt=1, sim_attempt=1)

            # Round 1 LLM injects V13ControlPrimitives (with 1st-order fnFilt lowpass) and strategy summary
            r1_vars = (
                "  V13ControlPrimitives.PitchGuard pg(pitchSoftPos=0.65, pitchHardPos=0.85);\n"
                "  V13ControlPrimitives.RateLimitedRamp noseRamp(yInit=0.0, maxRate=0.15, yMin=0.0, yMax=0.12);\n"
                "  V13ControlPrimitives.TractionWheelDrive drvRear(radius=rear_radius, torqueLimit=rear_torqueLimit, frictionMu=rear_frictionMu);\n"
                "  V13ControlPrimitives.TractionWheelDrive drvFront(radius=front_radius, torqueLimit=front_torqueLimit, frictionMu=front_frictionMu);\n"
                "  Real rearFnFilt(start=0.0, fixed=true);\n"
                "  Real frontFnFilt(start=0.0, fixed=true);"
            )
            r1_eqs = (
                "  pg.pitch = chassis.pitch;\n"
                "  pg.pitchRate = chassis.pitchRate;\n"
                "  noseRamp.u = noEvent(if chassis.x >= firstRiserX - 0.3 then 0.08 else 0.0);\n"
                "  der(rearFnFilt) = (rear.contactNormal - rearFnFilt) / 0.05;\n"
                "  der(frontFnFilt) = (front.contactNormal - frontFnFilt) / 0.05;\n"
                "  drvRear.vTarget = 0.28 * pg.speedScale;\n"
                "  drvRear.vActual = chassis.vx;\n"
                "  drvRear.omegaCW = rear.omegaCW;\n"
                "  drvRear.fn = rearFnFilt;\n"
                "  drvFront.vTarget = 0.28 * pg.speedScale;\n"
                "  drvFront.vActual = chassis.vx;\n"
                "  drvFront.omegaCW = front.omegaCW;\n"
                "  drvFront.fn = frontFnFilt;\n"
                "  rear_cmdTorque = drvRear.torque;\n"
                "  front_cmdTorque = drvFront.torque;\n"
                "  nose_cmdTorque = 10.0 * pg.speedScale;\n"
                "  noseSlider_cmdS = noseRamp.y;"
            )
            llm_calls: list[dict] = []

            def _fake_llm(_proj, messages, max_tokens, meta):
                llm_calls.append({"messages": messages, "max_tokens": max_tokens, "meta": meta})
                return (
                    _openai_envelope_bytes(
                        r1_vars, r1_eqs,
                        strategy_summary="接入牵引包络驱动、俯仰保护与限速伸缩斜坡以平稳跨越两级台阶。",
                    ),
                    project / "执行记录" / "后续-01",
                )

            runner = _SyntheticToolRunner(
                rows_factory=lambda _sim_idx, man, _src: _build_multibody_rows(
                    man, x_end=2.20, stall_x=None, wheel_drive_torque=22.0
                )
            )

            summary = cl.run_control_loop(
                project,
                sources=r0_dir,
                max_rounds=3,
                use_control_primitives=True,
                llm_caller=_fake_llm,
                tool_runner=runner,
                multibody_probe_info=env["mb_probe"],
                primitives_probe_info=env["prim_probe"],
            )

            self.assertEqual(summary["status"], cl.STATUS_COMPLETED)
            self.assertEqual(summary["best_round"], 1)
            self.assertEqual(len(llm_calls), 1)
            self.assertIsNone(summary["redesign_advice_path"])
            self.assertEqual(len(summary["rounds"]), 2)
            self.assertEqual(summary["rounds"][0]["ascent_passed_steps"], 0)
            self.assertEqual(summary["rounds"][1]["ascent_passed_steps"], 2)
            self.assertTrue(summary["rounds"][1]["task_completed"])

            # Verify new bundle directory, lineage, control_gate_version, and 3-lib verified_multibody_bundle
            r1_dir = Path(summary["best_sources_dir"])
            self.assertNotEqual(r1_dir.resolve(), r0_dir.resolve())
            self.assertTrue(r1_dir.is_dir())
            r1_manifest, r1_manifest_sha, r1_contents = tools.bound_sources(project, r1_dir)
            self.assertEqual(r1_manifest_sha, summary["best_manifest_sha256"])
            self.assertEqual(r1_manifest["parent_manifest_sha256"], env["r0_manifest_sha"])
            self.assertEqual(r1_manifest["component_manifest"]["control_gate_version"], mba.CONTROL_GATE_VERSION)
            _, libs = mba.verified_multibody_bundle(project, r1_dir, r1_manifest, cand, contents=r1_contents)
            self.assertEqual(
                list(libs.keys()),
                ["V13Planar.mo", "V13MultiBody.mo", "V13ControlPrimitives.mo"],
            )

            # Verify human-readable strategy diff
            sdiff = summary["rounds"][1]["strategy_diff"]
            self.assertTrue(sdiff["has_effective_change"])
            added_insts = {item["instance"]: item["block"] for item in sdiff["added_primitives"]}
            self.assertEqual(
                added_insts,
                {
                    "pg": "PitchGuard",
                    "noseRamp": "RateLimitedRamp",
                    "drvRear": "TractionWheelDrive",
                    "drvFront": "TractionWheelDrive",
                },
            )
            changed_targets = {item["target"] for item in sdiff["changed_commands"]}
            self.assertTrue({"rear_cmdTorque", "front_cmdTorque", "nose_cmdTorque", "noseSlider_cmdS"}.issubset(changed_targets))
            self.assertIn("TractionWheelDrive", sdiff["human_text"])
            self.assertIn("PitchGuard", sdiff["human_text"])
            self.assertIn("模型策略说明", sdiff["human_text"])

            # Verify persisted 控制闭环总结.json completeness
            summary_path = Path(summary["summary_path"])
            self.assertTrue(summary_path.is_file())
            persisted = json.loads(summary_path.read_bytes())
            self.assertEqual(persisted, summary)
            for req_key in (
                "schema_version", "run_id", "project", "design_sha256",
                "initial_sources_dir", "initial_manifest_sha256", "control_gate_version",
                "status", "best_round", "best_sources_dir", "best_simulation_attempt",
                "best_manifest_sha256", "best_metrics", "rounds", "started_utc", "finished_utc",
            ):
                self.assertIn(req_key, persisted)


# ---------------------------------------------------------------------------
# Module 2: Regression Rollback to best_round & Structured Working Memory Injection
# ---------------------------------------------------------------------------
class TestRollbackToBestRoundAndMemoryInjection(unittest.TestCase):
    def test_regression_rolls_back_to_best_round_memory_and_lineage(self):
        with tempfile.TemporaryDirectory() as td, ExitStack() as stack:
            tmp = Path(td)
            _patch_dual_attr(stack, "design_tools", "ROOT", tmp)

            cand = _telescopic_ascent_candidate(step_count=3, step_rise=0.12, step_run=0.35, first_riser_x=1.0)
            cand["入模数值参数"]["initialBodyX"] = 0.40
            r0_vars = "  Real r0BaseGain = 18.0;"
            r0_eqs = (
                "  rear_cmdTorque = r0BaseGain;\n"
                "  front_cmdTorque = r0BaseGain;\n"
                "  nose_cmdTorque = 4.0;\n"
                "  noseSlider_cmdS = 0.02;"
            )
            env = _setup_loop_project(
                tmp, cand, name="RollbackProj", r0_vars=r0_vars, r0_eqs=r0_eqs, r0_with_primitives=False
            )
            project = env["project"]
            r0_dir = env["r0_dir"]

            # Round 0: x0=0.40 -> stall_x=1.40 (net_x=1.00 m), rear clears step 1 (1.16 > 1.14) -> 1/3 passed, stalls before step 2
            r0_rows = _build_multibody_rows(env["r0_manifest"], x_end=1.40, stall_x=1.40, wheel_drive_torque=18.0)
            _record_synthetic_run(project, r0_dir, r0_rows, parse_attempt=1, compile_attempt=1, sim_attempt=1)

            r1_vars = "  Real r1RegressedGain = 3.0;"
            r1_eqs = (
                "  rear_cmdTorque = r1RegressedGain;\n"
                "  front_cmdTorque = r1RegressedGain;\n"
                "  nose_cmdTorque = 2.0;\n"
                "  noseSlider_cmdS = 0.01;"
            )
            r2_vars = (
                "  Real r2RecoveredGain = 28.0;\n"
                "  V13ControlPrimitives.PitchGuard pg(pitchSoftPos=0.68, pitchHardPos=0.88);"
            )
            r2_eqs = (
                "  pg.pitch = chassis.pitch;\n"
                "  pg.pitchRate = chassis.pitchRate;\n"
                "  rear_cmdTorque = r2RecoveredGain * pg.speedScale;\n"
                "  front_cmdTorque = r2RecoveredGain * pg.speedScale;\n"
                "  nose_cmdTorque = 10.0 * pg.speedScale;\n"
                "  noseSlider_cmdS = 0.06;"
            )

            captured_calls: list[dict] = []
            mid_summary_after_r1: list[dict] = []

            def _fake_llm(_proj, messages, max_tokens, meta):
                r_idx = meta["round"]
                user_obj = json.loads(messages[-1]["content"])
                captured_calls.append({
                    "round": r_idx,
                    "system": messages[0]["content"],
                    "user": user_obj,
                    "meta": meta,
                })
                if r_idx == 1:
                    return (
                        _openai_envelope_bytes(r1_vars, r1_eqs, strategy_summary="错误降低驱动增益"),
                        project / "执行记录" / "后续-01",
                    )
                # Right before Round 2 returns, inspect persisted summary on disk after Round 1!
                latest = cl.latest_control_loop_summary(project)
                assert latest is not None
                mid_summary_after_r1.append(latest[1])
                return (
                    _openai_envelope_bytes(r2_vars, r2_eqs, strategy_summary="回退至第0轮底稿并加入高仰角阈值PitchGuard收敛"),
                    project / "执行记录" / "后续-02",
                )

            def _rows_by_sim(sim_call_idx: int, man: dict, _src: Path) -> list[dict[str, float]]:
                if sim_call_idx == 1:
                    # Round 1 regression: net_x = 0.30 m (0.40 -> 0.70), 0/3 passed!
                    return _build_multibody_rows(man, x_end=0.70, stall_x=0.70, wheel_drive_torque=3.0)
                # Round 2 convergence: climbs all 3 steps (x_end = 2.60 m -> 3/3 passed, 完成)
                return _build_multibody_rows(man, x_end=2.60, stall_x=None, wheel_drive_torque=28.0)

            summary = cl.run_control_loop(
                project,
                sources=r0_dir,
                max_rounds=3,
                use_control_primitives=True,
                llm_caller=_fake_llm,
                tool_runner=_SyntheticToolRunner(rows_factory=_rows_by_sim),
                multibody_probe_info=env["mb_probe"],
                primitives_probe_info=env["prim_probe"],
            )

            # 1. Verify Round 0 baseline was 1/3 passed, net_x = 1.00 m
            self.assertEqual(summary["rounds"][0]["ascent_passed_steps"], 1)
            self.assertAlmostEqual(summary["rounds"][0]["net_x_m"], 1.00, places=2)

            # 2. Verify right after Round 1 regression, best_round stayed 0 on disk!
            self.assertEqual(len(mid_summary_after_r1), 1)
            self.assertEqual(mid_summary_after_r1[0]["best_round"], 0)
            self.assertEqual(mid_summary_after_r1[0]["best_manifest_sha256"], env["r0_manifest_sha"])
            self.assertEqual(summary["rounds"][1]["ascent_passed_steps"], 0)
            self.assertAlmostEqual(summary["rounds"][1]["net_x_m"], 0.30, places=2)
            self.assertEqual(summary["rounds"][1]["comparison_vs_best"], "regressed")
            self.assertFalse(summary["rounds"][1]["promoted_to_best"])

            # 3. Verify Round 2 working memory package injected Round 0 (best_round) draft, alert, error table & PitchGuard floor
            self.assertEqual(len(captured_calls), 2)
            r2_call = captured_calls[1]
            self.assertEqual(r2_call["round"], 2)
            u2 = r2_call["user"]
            self.assertEqual(u2["base_round_index"], 0)
            self.assertEqual(u2["base_manifest_sha256"], env["r0_manifest_sha"])
            self.assertIn("r0BaseGain", u2["底稿control_vars"])
            self.assertIn("r0BaseGain", u2["底稿control_equations"])
            self.assertNotIn("r1RegressedGain", u2["底稿control_vars"])
            self.assertNotIn("r1RegressedGain", u2["底稿control_equations"])

            alert = u2.get("previous_round_alert")
            self.assertIsInstance(alert, dict)
            self.assertEqual(alert["failed_or_non_improving_round"], 1)
            self.assertEqual(alert["comparison_vs_best"], "regressed")
            self.assertEqual(alert["rolled_back_to_round"], 0)
            self.assertEqual(alert["rolled_back_to_manifest_sha256"], env["r0_manifest_sha"])

            err_table = u2["历轮错题对照表"]
            self.assertEqual(len(err_table), 2)
            self.assertTrue(err_table[0]["is_best_round"])
            self.assertEqual(err_table[0]["ascent_passed_steps"], 1)
            self.assertFalse(err_table[1]["is_best_round"])
            self.assertEqual(err_table[1]["comparison_vs_best"], "regressed")
            self.assertEqual(err_table[1]["ascent_passed_steps"], 0)

            self.assertIsNotNone(u2["PitchGuard安全仰角下界参考_deg"])
            self.assertIsNotNone(u2["PitchGuard安全仰角下界参考_rad"])
            self.assertGreater(u2["PitchGuard安全仰角下界参考_deg"], 15.0)
            self.assertIn("PitchGuard安全仰角下界参考_deg", r2_call["system"])

            # 4. Verify Round 2 converged -> best_round == 2 and parent_manifest_sha256 points to Round 0 (NOT Round 1)!
            self.assertEqual(summary["status"], cl.STATUS_COMPLETED)
            self.assertEqual(summary["best_round"], 2)
            self.assertTrue(summary["rounds"][2]["rolled_back_to_best"])
            self.assertEqual(summary["rounds"][2]["base_round"], 0)
            r1_manifest_sha = summary["rounds"][1]["manifest_sha256"]
            r2_dir = Path(summary["best_sources_dir"])
            r2_manifest, _, _ = tools.bound_sources(project, r2_dir)
            self.assertEqual(r2_manifest["parent_manifest_sha256"], env["r0_manifest_sha"])
            self.assertNotEqual(r2_manifest["parent_manifest_sha256"], r1_manifest_sha)

    def test_rollback_to_best_round_propagates_prev_diag_mech_poses_and_sim_duration(self):
        """回退至 best_round 时，previous_round_alert 与错题表必须透传上一失败轮的精简诊断、机构位姿/限位标记与仿真耗时。"""
        with tempfile.TemporaryDirectory() as td, ExitStack() as stack:
            tmp = Path(td)
            _patch_dual_attr(stack, "design_tools", "ROOT", tmp)

            cand = _telescopic_ascent_candidate(
                step_count=1,
                step_rise=0.13,
                step_run=0.35,
                first_riser_x=1.0,
                wheel_radius=0.14,
                friction_mu=0.55,
                stop_time_s=10.0,
                output_interval_s=0.1,
            )
            cand["入模数值参数"]["轮组"][0]["torqueLimit"] = 100.0
            cand["入模数值参数"]["轮组"][1]["torqueLimit"] = 100.0
            env = _setup_loop_project(tmp, cand, name="RollbackDiagPropagateProj")
            project = env["project"]
            r0_dir = env["r0_dir"]

            # Round 0 (best_round): 耗时 17.7 s，停滞于 x=1.099
            r0_base_builder = _make_quasi_static_stall_builder(
                step_rise=0.13, wheel_radius=0.14, first_riser_x=1.0, rear_fn=300.0, front_fn=150.0
            )
            r0_rows = _build_multibody_rows(env["r0_manifest"], x_end=1.10, custom_stall_builder=r0_base_builder)
            _record_synthetic_run(project, r0_dir, r0_rows, parse_attempt=1, compile_attempt=1, sim_attempt=1, sim_duration_s=17.72)

            # Round 1 (stalled -> triggers rollback to R0): 耗时飙升至 546.35 s，且 noseSlider 顶到下限硬限位 (s=0.0, stopPen=0.25mm)
            def _r1_builder(t: float, k: int, manifest: dict) -> dict[str, float]:
                row = r0_base_builder(t, k, manifest)
                row["noseSlider_s"] = 0.0 if t >= 2.0 else 0.015 * (1.0 - t / 2.0)
                row["noseSlider_stopPenetration"] = 0.00025 if t >= 2.0 else 0.0
                return row

            captured_r2_user: list[dict] = []

            def _fake_llm(_proj, messages, _max_tokens, meta):
                r_idx = meta["round"]
                if r_idx == 1:
                    return (
                        _openai_envelope_bytes(
                            "",
                            "  rear_cmdTorque = 40.0;\n  front_cmdTorque = 40.0;\n  nose_cmdTorque = 5.0;\n  noseSlider_cmdS = 0.0;",
                            strategy_summary="提高驱动力矩但将伸缩臂收回至下限",
                        ),
                        project / "执行记录" / "后续-01",
                    )
                captured_r2_user.append(json.loads(messages[-1]["content"]))
                return (
                    _openai_envelope_bytes(
                        "",
                        "  rear_cmdTorque = 45.0;\n  front_cmdTorque = 45.0;\n  nose_cmdTorque = 10.0;\n  noseSlider_cmdS = 0.08;",
                        strategy_summary="吸取 R1 耗时飙升与下限限位教训，改用前伸配重并收敛",
                    ),
                    project / "执行记录" / "后续-02",
                )

            def _rows_factory(sim_idx: int, man: dict, _src: Path) -> list[dict[str, float]]:
                if sim_idx == 1:
                    return _build_multibody_rows(man, x_end=1.10, custom_stall_builder=_r1_builder)
                return _build_multibody_rows(man, x_end=1.90, stall_x=None, wheel_drive_torque=35.0)

            summary = cl.run_control_loop(
                project,
                sources=r0_dir,
                max_rounds=2,
                use_control_primitives=True,
                llm_caller=_fake_llm,
                tool_runner=_SyntheticToolRunner(
                    rows_factory=_rows_factory,
                    sim_durations={1: 546.35, 2: 24.80},
                ),
                multibody_probe_info=env["mb_probe"],
                primitives_probe_info=env["prim_probe"],
            )

            self.assertEqual(summary["status"], cl.STATUS_COMPLETED)
            self.assertAlmostEqual(summary["rounds"][0]["simulation_duration_s"], 17.72, places=2)
            self.assertAlmostEqual(summary["rounds"][1]["simulation_duration_s"], 546.35, places=2)
            self.assertAlmostEqual(summary["rounds"][2]["simulation_duration_s"], 24.80, places=2)
            self.assertEqual(len(captured_r2_user), 1)

            u2 = captured_r2_user[0]
            self.assertEqual(u2["base_round_index"], 0)
            alert = u2["previous_round_alert"]
            self.assertEqual(alert["failed_or_non_improving_round"], 1)
            self.assertEqual(alert["rolled_back_to_round"], 0)
            self.assertAlmostEqual(alert["simulation_duration_s"], 546.35, places=2)
            self.assertAlmostEqual(alert["best_simulation_duration_s"], 17.72, places=2)
            self.assertIn("546.4 s", alert["summary"])
            self.assertIn("17.7 s", alert["summary"])

            # 1. 上一轮精简力学诊断摘要完整透传
            pdiag = alert["prev_diagnostics_summary"]
            self.assertIsInstance(pdiag, dict)
            self.assertTrue(pdiag["stall_detected"])
            self.assertIn("start_s", pdiag["focus_window"])
            self.assertTrue(pdiag["quasi_static"]["applicable"])
            self.assertTrue(pdiag["quasi_static"]["quasi_static_infeasible"])
            self.assertEqual(pdiag["quasi_static"]["primary_blocked_wheel_id"], "rear")
            self.assertLess(pdiag["quasi_static"]["net_traction_margin_N"], 0.0)
            self.assertGreater(pdiag["quasi_static"]["wheel_load_share"], pdiag["quasi_static"]["critical_load_share_max"])
            self.assertGreater(pdiag["quasi_static"]["required_com_forward_shift_mm"], 0.0)
            self.assertEqual(pdiag["quasi_static"]["aux_lever_sign"], 1)

            # 2. 各活动机构实测位姿与限位/冻结标记完整透传
            pmechs = alert["prev_mechanism_poses"]
            self.assertIn("noseSlider", pmechs)
            ms = pmechs["noseSlider"]
            self.assertAlmostEqual(ms["start"], 0.015, places=3)
            self.assertAlmostEqual(ms["end"], 0.0, places=3)
            self.assertAlmostEqual(ms["min"], 0.0, places=3)
            self.assertAlmostEqual(ms["max"], 0.015, places=3)
            self.assertTrue(ms["hard_stop_hit"])
            self.assertTrue(ms["frozen_in_stall"])
            for expected_flag in ("near_lower_limit", "frozen_in_stall", "hard_stop_hit"):
                self.assertIn(expected_flag, ms["diagnostic_flags"])

            # 3. 历轮错题对照表同步携带仿真耗时、准静态余量与机构位姿/标记
            err_r1 = u2["历轮错题对照表"][1]
            self.assertAlmostEqual(err_r1["simulation_duration_s"], 546.35, places=2)
            self.assertEqual(err_r1["primary_blocked_wheel_id"], "rear")
            self.assertLess(err_r1["quasi_static_net_margin_N"], 0.0)
            self.assertIn("hard_stop_hit", err_r1["mechanism_poses"]["noseSlider"]["flags"])

    def test_rollback_propagates_chatter_bounce_alert_and_error_table(self):
        """回退至 best_round 时，previous_round_alert 与错题表须透传 chatter_bounce_detected、数值摘要与调参警示。"""
        with tempfile.TemporaryDirectory() as td, ExitStack() as stack:
            tmp = Path(td)
            _patch_dual_attr(stack, "design_tools", "ROOT", tmp)

            cand = _telescopic_ascent_candidate(
                step_count=1,
                step_rise=0.12,
                step_run=0.35,
                first_riser_x=1.0,
                wheel_radius=0.14,
                friction_mu=0.70,
                stop_time_s=10.0,
                output_interval_s=0.02,
            )
            env = _setup_loop_project(tmp, cand, name="RollbackChatterProj")
            project = env["project"]
            r0_dir = env["r0_dir"]

            # Round 0 (best_round): 平稳停滞，无弹跳，耗时 16.2 s
            r0_rows = _build_multibody_rows(env["r0_manifest"], x_end=0.72, stall_x=0.72, wheel_drive_torque=8.0)
            _record_synthetic_run(
                project, r0_dir, r0_rows, parse_attempt=1, compile_attempt=1, sim_attempt=1, sim_duration_s=16.2
            )

            # Round 1 (stalled -> rollback to R0): front 轮触发高频离地弹跳 + 低速失载飞车，耗时暴涨至 520.0 s
            def _chatter_rows(man: dict) -> list[dict[str, float]]:
                base = _build_multibody_rows(man, x_end=0.72, stall_x=0.72, wheel_drive_torque=35.0)
                for k, row in enumerate(base):
                    if row["time"] >= 2.0:
                        in_contact = (k // 2) % 2 == 0
                        fn = 180.0 if in_contact else 0.0
                        row["front_contactNormal"] = fn
                        row["front_contactUp"] = fn
                        row["front_omegaCW"] = 10.0  # r=0.14 -> rim_speed=1.40 m/s >= 0.80
                return base

            captured_r2: list[dict] = []

            def _fake_llm(_proj, messages, _max_tokens, meta):
                r_idx = meta["round"]
                if r_idx == 1:
                    return (
                        _openai_envelope_bytes(
                            "",
                            "  rear_cmdTorque = 35.0;\n  front_cmdTorque = 35.0;\n  nose_cmdTorque = 5.0;\n  noseSlider_cmdS = 0.02;",
                            strategy_summary="拉高增益后诱发高频弹跳",
                        ),
                        project / "执行记录" / "后续-01",
                    )
                captured_r2.append({
                    "system": messages[0]["content"],
                    "user": json.loads(messages[-1]["content"]),
                })
                return (
                    _openai_envelope_bytes(
                        "",
                        "  rear_cmdTorque = 24.0;\n  front_cmdTorque = 24.0;\n  nose_cmdTorque = 8.0;\n  noseSlider_cmdS = 0.06;",
                        strategy_summary="吸取 R1 高频弹跳教训后降低增益收敛",
                    ),
                    project / "执行记录" / "后续-02",
                )

            def _rows_factory(sim_idx: int, man: dict, _src: Path) -> list[dict[str, float]]:
                if sim_idx == 1:
                    return _chatter_rows(man)
                return _build_multibody_rows(man, x_end=1.90, stall_x=None, wheel_drive_torque=24.0)

            summary = cl.run_control_loop(
                project,
                sources=r0_dir,
                max_rounds=2,
                use_control_primitives=True,
                llm_caller=_fake_llm,
                tool_runner=_SyntheticToolRunner(
                    rows_factory=_rows_factory,
                    sim_durations={1: 520.0, 2: 21.5},
                ),
                multibody_probe_info=env["mb_probe"],
                primitives_probe_info=env["prim_probe"],
            )

            self.assertEqual(summary["status"], cl.STATUS_COMPLETED)
            self.assertFalse(summary["rounds"][0]["chatter_bounce_detected"])
            self.assertTrue(summary["rounds"][1]["chatter_bounce_detected"])
            self.assertEqual(len(captured_r2), 1)

            u2 = captured_r2[0]["user"]
            alert = u2["previous_round_alert"]
            self.assertTrue(alert["chatter_bounce_detected"])
            self.assertTrue(alert["prev_metrics"]["chatter_bounce_detected"])
            self.assertTrue(alert["prev_diagnostics_summary"]["chatter_bounce_detected"])
            cb_alert = alert["chatter_bounce"]
            self.assertIsInstance(cb_alert, dict)
            self.assertTrue(cb_alert["detected"])
            self.assertIn("front", cb_alert["affected_wheel_ids"])
            self.assertGreaterEqual(cb_alert["max_flips"], 40)
            self.assertGreaterEqual(cb_alert["max_flip_freq_hz"], 2.0)
            self.assertGreaterEqual(cb_alert["max_rim_speed_p95_mps"], 0.80)
            self.assertIn("高频离地弹跳/失载飞车", alert["summary"])
            self.assertIn("kpVel", alert["summary"])
            self.assertIn("kvSpin", alert["summary"])

            err_r0 = u2["历轮错题对照表"][0]
            err_r1 = u2["历轮错题对照表"][1]
            self.assertFalse(err_r0["chatter_bounce_detected"])
            self.assertTrue(err_r1["chatter_bounce_detected"])
            self.assertIn("chatter_bounce_oscillation", err_r1["indicator_codes"])
            self.assertIn("front", err_r1["chatter_bounce"]["affected_wheel_ids"])
            self.assertGreaterEqual(err_r1["chatter_bounce"]["max_flips"], 40)
            self.assertGreaterEqual(err_r1["chatter_bounce"]["max_flip_freq_hz"], 2.0)

    def test_closed_loop_contract_addendum_clauses(self):
        """闭环修订契约须明确反对为凑倒推=0而悬空弃用摆臂，并要求对限位/冻结/弹跳标记先自查世界角与增益。"""
        text = cl._CLOSED_LOOP_CONTRACT_ADDENDUM
        self.assertIn("倒推=0", text)
        self.assertIn("悬空弃用", text)
        self.assertIn("前伸配重", text)
        for token in (
            "hard_stop_hit",
            "near_lower_limit",
            "frozen_in_stall",
            "chatter_bounce_detected",
            "世界角 = pitch + phi",
            "kpVel",
            "kvSpin",
        ):
            self.assertIn(token, text)


# ---------------------------------------------------------------------------
# Module 3: Bidirectional Early Stop (Pure Fixed-Wheel Hard Stop vs Active Mechanism Guard)
# ---------------------------------------------------------------------------
class TestBidirectionalEarlyStop(unittest.TestCase):
    def test_fixed_wheel_infeasible_early_stop_vs_active_mechanism_protection(self):
        with tempfile.TemporaryDirectory() as td, ExitStack() as stack:
            tmp = Path(td)
            _patch_dual_attr(stack, "design_tools", "ROOT", tmp)

            stall_builder = _make_quasi_static_stall_builder(
                step_rise=0.13,
                wheel_radius=0.14,
                first_riser_x=1.0,
                rear_fn=300.0,
                front_fn=150.0,
            )

            # Counterexample A: Pure fixed-wheel (mechanisms.count == 0) -> Round 0 STOPPED_HARD_BOTTLENECK, 0 LLM calls
            cand_fixed = _fixed_four_wheel_candidate(
                step_count=1,
                step_rise=0.13,
                step_run=0.35,
                first_riser_x=1.0,
                wheel_radius=0.14,
                friction_mu=0.55,
                body_mass=40.0,
                pitch_inertia=2.4,
                torque_limit=100.0,
                dx_half=0.24,
                dz_wheel=-0.07,
                stop_time_s=10.0,
                output_interval_s=0.1,
            )
            env_a = _setup_loop_project(tmp, cand_fixed, name="FixedInfeasibleProj")
            rows_a = _build_multibody_rows(env_a["r0_manifest"], x_end=0.90, custom_stall_builder=stall_builder)
            _record_synthetic_run(env_a["project"], env_a["r0_dir"], rows_a)

            llm_calls_a = 0

            def _must_not_call_llm(*_a, **_kw):
                nonlocal llm_calls_a
                llm_calls_a += 1
                raise AssertionError("纯固定轮硬瓶颈第 0 轮早停时绝不应调用 LLM")

            summary_a = cl.run_control_loop(
                env_a["project"],
                sources=env_a["r0_dir"],
                max_rounds=3,
                use_control_primitives=True,
                llm_caller=_must_not_call_llm,
                tool_runner=_SyntheticToolRunner(rows_factory=lambda *_: rows_a),
                multibody_probe_info=env_a["mb_probe"],
                primitives_probe_info=env_a["prim_probe"],
            )

            self.assertEqual(summary_a["status"], cl.STATUS_HARD_BOTTLENECK)
            self.assertEqual(llm_calls_a, 0)
            self.assertEqual(summary_a["best_round"], 0)
            self.assertEqual(len(summary_a["rounds"]), 1)
            self.assertTrue(summary_a["rounds"][0]["early_stop_recommended"])
            self.assertIn("quasi_static_infeasible", summary_a["rounds"][0]["indicator_codes"])

            advice_path_a = Path(summary_a["redesign_advice_path"])
            self.assertTrue(advice_path_a.is_file())
            advice_text_a = advice_path_a.read_text(encoding="utf-8")
            self.assertIn("物理改型诊断与参数建议", advice_text_a)
            self.assertIn("h_max_self", advice_text_a)
            self.assertIn("P_req", advice_text_a)
            self.assertIn("F_avail", advice_text_a)
            self.assertIn("净余量", advice_text_a)
            self.assertIn("chassisCmX", advice_text_a)

            # Positive Case B: Vehicle WITH active mechanism (mechanisms.count > 0), identical negative quasi-static margin
            # MUST NOT prematurely early-stop at Round 0, MUST proceed to Round 1 LLM revision!
            cand_mech = _telescopic_ascent_candidate(
                step_count=1,
                step_rise=0.13,
                step_run=0.35,
                first_riser_x=1.0,
                wheel_radius=0.14,
                friction_mu=0.55,
                stop_time_s=10.0,
                output_interval_s=0.1,
            )
            cand_mech["入模数值参数"]["轮组"][0]["torqueLimit"] = 100.0
            cand_mech["入模数值参数"]["轮组"][1]["torqueLimit"] = 100.0
            env_b = _setup_loop_project(tmp, cand_mech, name="MechProtectedProj")
            rows_b0 = _build_multibody_rows(env_b["r0_manifest"], x_end=0.90, custom_stall_builder=stall_builder)
            _record_synthetic_run(env_b["project"], env_b["r0_dir"], rows_b0)

            llm_calls_b = 0

            def _llm_b(_proj, _msgs, _tok, _meta):
                nonlocal llm_calls_b
                llm_calls_b += 1
                return (
                    _openai_envelope_bytes(
                        "  V13ControlPrimitives.RateLimitedRamp noseRamp(yInit=0.0, maxRate=0.15, yMin=0.0, yMax=0.12);",
                        (
                            "  noseRamp.u = noEvent(if chassis.x >= firstRiserX - 0.3 then 0.10 else 0.0);\n"
                            "  rear_cmdTorque = 35.0;\n"
                            "  front_cmdTorque = 35.0;\n"
                            "  nose_cmdTorque = 12.0;\n"
                            "  noseSlider_cmdS = noseRamp.y;"
                        ),
                        strategy_summary="利用前伸缩机构辅助卸载后轮越阶",
                    ),
                    env_b["project"] / "执行记录" / "后续-01",
                )

            summary_b = cl.run_control_loop(
                env_b["project"],
                sources=env_b["r0_dir"],
                max_rounds=1,
                use_control_primitives=True,
                llm_caller=_llm_b,
                tool_runner=_SyntheticToolRunner(
                    rows_factory=lambda _i, man, _s: _build_multibody_rows(man, x_end=1.80, stall_x=None)
                ),
                multibody_probe_info=env_b["mb_probe"],
                primitives_probe_info=env_b["prim_probe"],
            )

            self.assertFalse(summary_b["rounds"][0]["early_stop_recommended"])
            self.assertIn("quasi_static_infeasible", summary_b["rounds"][0]["indicator_codes"])
            self.assertEqual(llm_calls_b, 1, "带活动机构车不得在 Round 0 被误杀早停，应正常进入 Round 1")
            self.assertEqual(summary_b["status"], cl.STATUS_COMPLETED)
            self.assertEqual(summary_b["best_round"], 1)

    def test_render_physical_redesign_advice_outputs_com_shift_mm_and_radius_reference(self):
        """存在准静态后轮超载诊断时，render_physical_redesign_advice 须输出定量质心前移估算量（mm）与增大主轮半径参考方向。"""
        with tempfile.TemporaryDirectory() as td, ExitStack() as stack:
            tmp = Path(td)
            _patch_dual_attr(stack, "design_tools", "ROOT", tmp)

            cand = _telescopic_ascent_candidate(
                step_count=1,
                step_rise=0.13,
                step_run=0.35,
                first_riser_x=1.0,
                wheel_radius=0.14,
                friction_mu=0.55,
                stop_time_s=10.0,
                output_interval_s=0.1,
            )
            cand["入模数值参数"]["轮组"][0]["torqueLimit"] = 100.0
            cand["入模数值参数"]["轮组"][1]["torqueLimit"] = 100.0
            env = _setup_loop_project(tmp, cand, name="RedesignAdviceQuantProj")
            stall_builder = _make_quasi_static_stall_builder(
                step_rise=0.13, wheel_radius=0.14, first_riser_x=1.0, rear_fn=300.0, front_fn=150.0
            )
            rows = _build_multibody_rows(env["r0_manifest"], x_end=1.10, custom_stall_builder=stall_builder)
            from week14 import mechanics_diagnostics as mdiag
            diag = mdiag.diagnose_multibody(rows, env["r0_manifest"])

            qsc = diag["quasi_static_climbing_check"]
            req_shift = qsc["required_com_forward_shift_mm"]
            self.assertIsNotNone(req_shift)
            self.assertGreater(req_shift, 0.0)
            ref_r = qsc["by_wheel"]["rear"]["reference_min_radius_mm"]
            self.assertIsNotNone(ref_r)
            self.assertGreater(ref_r, 140.0)

            summary = {
                "project": "RedesignAdviceQuantProj",
                "run_id": "test-quant-01",
                "design_sha256": env["design_id"],
                "status": cl.STATUS_NO_PROGRESS,
                "stop_reason": "测试改型建议量化输出。",
                "best_round": 0,
                "best_sources_dir": str(env["r0_dir"]),
                "best_simulation_attempt": 1,
                "rounds": [
                    {
                        "round": 0,
                        "outcome": "PASS",
                        "task_conclusion": "观察期内未完成",
                        "ascent_passed_steps": 0,
                        "ascent_total_steps": 1,
                        "descent_passed_steps": 0,
                        "descent_total_steps": 0,
                        "net_x_m": 0.80,
                        "end_pitch_deg": 15.1,
                        "peak_pitch_focus_deg": 15.1,
                        "aux_backward_push_N": 0.0,
                        "simulation_duration_s": 18.4,
                        "bottleneck_classification": "mixed_control_and_mechanics",
                        "comparison_vs_best": "baseline",
                    }
                ],
            }
            advice_md = cl.render_physical_redesign_advice(summary, diag, env["requirements"])
            self.assertIn(f"{req_shift:.1f} mm", advice_md)
            self.assertIn(qsc["load_basis_label"], advice_md)
            self.assertIn("增大主轮半径", advice_md)
            self.assertIn(f"r > {ref_r:.0f} mm", advice_md)
            self.assertIn("撬棍力矩", advice_md)
            self.assertIn("18.4", advice_md)

    def test_render_physical_redesign_advice_lever_wording_front_vs_rear_blocked(self):
        """render_physical_redesign_advice 第 4 节杠杆文案须严格区分前主轮卡阶与后主轮卡阶。"""
        base_summary = {
            "project": "LeverWordingProj",
            "run_id": "test-lever-01",
            "design_sha256": "0" * 64,
            "status": cl.STATUS_NO_PROGRESS,
            "stop_reason": "测试前/后主轮杠杆改型文案。",
            "best_round": 0,
            "best_sources_dir": "双源码/装配-demo",
            "best_simulation_attempt": 1,
            "rounds": [],
        }

        def _make_diag(primary_blocked_id: str) -> dict:
            is_rear = primary_blocked_id == "rearMain"
            return {
                "terrain_type": "纯上",
                "vehicle_summary": {
                    "total_mass_kg": 60.0,
                    "weight_N": 588.6,
                    "stair_slope_deg": 28.0,
                    "main_wheel_ids": ["frontMain", "rearMain"],
                    "auxiliary_wheel_ids": ["nose"],
                    "mechanism_ids": ["frontArm", "frontSlide"],
                },
                "stall_localization": {
                    "wheels_at_stall": {},
                    "time_window_truncation": {"detected": False},
                },
                "pitch_geometry": {"applicable": False, "summary": ""},
                "aux_wheel_riser_backward_push": {"applicable": True, "detected": False, "total_mean_backward_push_N": 0.0, "total_peak_backward_push_N": 0.0, "weight_ratio": 0.0, "by_id": {}, "summary": ""},
                "wheel_force_bottlenecks": {"by_id": {}},
                "mechanism_diagnostics": {"count": 2, "ids": ["frontArm", "frontSlide"], "by_id": {}},
                "geometry_clearance_check": {"any_intrusion_detected": False, "min_overall_clearance_m": 0.05},
                "hard_bottleneck_assessment": {
                    "classification": "mixed_control_and_mechanics",
                    "suspected_hard_bottleneck": True,
                    "early_stop_recommended": False,
                    "confidence": "medium",
                    "indicators": [{"code": "quasi_static_infeasible", "severity": "medium"}],
                    "summary": "测试混合瓶颈",
                },
                "quasi_static_climbing_check": {
                    "applicable": True,
                    "has_active_mechanisms": True,
                    "mechanism_protection_applied": True,
                    "quasi_static_infeasible": True,
                    "severity": "medium",
                    "wheel_load_method": "multipatch_reconstruction",
                    "load_basis": "focus_end_snapshot",
                    "load_basis_label": "末态快照（多接触片重构）",
                    "primary_blocked_wheel_id": primary_blocked_id,
                    "required_com_forward_shift_mm": 65.0 if is_rear else None,
                    "required_com_horizontal_shift_mm": 55.0 if is_rear else None,
                    "aux_lever_analysis": {
                        "applicable": True,
                        "front_main_id": "frontMain",
                        "rear_main_id": "rearMain",
                        "source_id": "nose",
                        "aux_minus_front_x_m": 0.287,
                        "lever_sign": 1,
                        "dFz_rear_per_dFn_aux": 0.51,
                        "aux_contact_ahead_of_front_support": True,
                        "lever_effect": "crowbar_increases_rear_load",
                    },
                    "by_wheel": {
                        primary_blocked_id: {
                            "radius_m": 0.18,
                            "step_rise_m": 0.155,
                            "friction_mu": 0.90,
                            "h_max_self_m": 0.0462,
                            "wall_blocked": False,
                            "contact_angle_used_deg": 82.0,
                            "wheel_load_N": 346.7,
                            "wheel_load_share": 0.589,
                            "critical_load_share_max": 0.515,
                            "required_push_N": 320.0,
                            "available_traction_N": 216.9,
                            "aux_backward_push_N": 0.0,
                            "net_traction_margin_N": -103.1,
                            "required_com_forward_shift_mm": 65.0 if is_rear else None,
                            "required_com_horizontal_shift_mm": 55.0 if is_rear else None,
                            "reference_min_radius_mm": 214.0,
                            "load_basis_label": "末态快照（多接触片重构）",
                        }
                    },
                    "load_transfer_hint": "",
                    "summary": "",
                },
            }

        # Case A: 前主轮卡阶（如 B560闭环对照04 R0 卡 frontMain）
        advice_front = cl.render_physical_redesign_advice(base_summary, _make_diag("frontMain"), {"parameters": {}})
        self.assertIn("前置辅助机构 `nose` 位于前主轮前方", advice_front)
        self.assertIn("dFz_rear/dFn_aux = 0.51 > 0", advice_front)
        self.assertIn("适度向下压地可产生抬车头力矩以卸载前主轮", advice_front)
        self.assertIn("同时会将载荷向后主轮转移，须留意防止后主轮在随后登阶时超载", advice_front)
        self.assertNotIn("向下压地承托会因撬棍力矩加重后轮载荷", advice_front)

        # Case B: 后主轮卡阶（如 B560闭环对照03 R0 卡 rearMain）
        advice_rear = cl.render_physical_redesign_advice(base_summary, _make_diag("rearMain"), {"parameters": {}})
        self.assertIn("向下压地承托会因撬棍力矩加重后轮载荷", advice_rear)
        self.assertIn("悬空前伸配重或在前后主轮之间/后方增设支撑点", advice_rear)
        self.assertNotIn("适度向下压地可产生抬车头力矩以卸载前主轮", advice_rear)


# ---------------------------------------------------------------------------
# Module 4: No-Progress, <65536 Budget / Tool Quota Stop, Credibility Stop,
#           --run-initial Guard, Static Auto-Repair & Compile Retry
# ---------------------------------------------------------------------------
class TestStopConditionsGatesAndInitialRunProtection(unittest.TestCase):
    def test_no_progress_two_consecutive_rounds_stops_with_advice(self):
        with tempfile.TemporaryDirectory() as td, ExitStack() as stack:
            tmp = Path(td)
            _patch_dual_attr(stack, "design_tools", "ROOT", tmp)

            cand = _telescopic_ascent_candidate(step_count=2, step_rise=0.12, step_run=0.35, first_riser_x=1.0)
            env = _setup_loop_project(tmp, cand, name="NoProgressProj")
            r0_rows = _build_multibody_rows(env["r0_manifest"], x_end=0.70, stall_x=0.70, wheel_drive_torque=8.0)
            _record_synthetic_run(env["project"], env["r0_dir"], r0_rows)

            llm_calls = 0

            def _llm(_proj, _msgs, _tok, meta):
                nonlocal llm_calls
                llm_calls += 1
                tau = 10.0 + meta["round"]
                return (
                    _openai_envelope_bytes(
                        "",
                        f"  rear_cmdTorque = {tau};\n  front_cmdTorque = {tau};\n  nose_cmdTorque = 3.0;\n  noseSlider_cmdS = 0.03;",
                    ),
                    env["project"] / "执行记录" / f"后续-0{llm_calls}",
                )

            # Round 1: +0.04 m (< 0.10 m); Round 2: +0.05 m (< 0.10 m); both 0 passed steps
            def _rows(sim_idx: int, man: dict, _s: Path):
                x_target = 0.74 if sim_idx == 1 else 0.75
                return _build_multibody_rows(man, x_end=x_target, stall_x=x_target, wheel_drive_torque=10.0)

            summary = cl.run_control_loop(
                env["project"],
                sources=env["r0_dir"],
                max_rounds=3,
                stall_patience=2,
                min_x_progress_m=0.10,
                llm_caller=_llm,
                tool_runner=_SyntheticToolRunner(rows_factory=_rows),
                multibody_probe_info=env["mb_probe"],
                primitives_probe_info=env["prim_probe"],
            )

            self.assertEqual(summary["status"], cl.STATUS_NO_PROGRESS)
            self.assertEqual(llm_calls, 2, "连续 2 轮无进展后应立刻早停，不发起第 3 轮")
            self.assertEqual(summary["best_round"], 0)
            self.assertEqual(summary["no_progress_streak"], 2)
            self.assertTrue(Path(summary["redesign_advice_path"]).is_file())
            self.assertIn("物理改型诊断与参数建议", Path(summary["redesign_advice_path"]).read_text(encoding="utf-8"))

    def test_budget_below_65536_output_tokens_stops_before_llm_call(self):
        with tempfile.TemporaryDirectory() as td, ExitStack() as stack:
            tmp = Path(td)
            _patch_dual_attr(stack, "design_tools", "ROOT", tmp)

            cand = _telescopic_ascent_candidate(step_count=2, step_rise=0.12, step_run=0.35, first_riser_x=1.0)
            # deepseek-flash output=$1.20/M -> $0.05 affords ~38k output tokens (< 65536 anti-truncation floor!)
            env = _setup_loop_project(
                tmp, cand, name="LowBudgetProj", budget_kwargs={"fee_usd": "0.05"}
            )
            r0_rows = _build_multibody_rows(env["r0_manifest"], x_end=0.65, stall_x=0.65, wheel_drive_torque=8.0)
            _record_synthetic_run(env["project"], env["r0_dir"], r0_rows)

            llm_calls = 0

            def _should_not_call(*_a, **_kw):
                nonlocal llm_calls
                llm_calls += 1
                raise AssertionError("effective_max_output < 65536 时不得发起有截断风险的 LLM 调用")

            summary = cl.run_control_loop(
                env["project"],
                sources=env["r0_dir"],
                max_rounds=2,
                llm_caller=_should_not_call,
                tool_runner=_SyntheticToolRunner(rows_factory=lambda *_: r0_rows),
                multibody_probe_info=env["mb_probe"],
                primitives_probe_info=env["prim_probe"],
            )

            self.assertEqual(summary["status"], cl.STATUS_BUDGET_EXHAUSTED)
            self.assertEqual(llm_calls, 0)
            self.assertIn("65536", summary["stop_reason"])
            self.assertEqual(summary["best_round"], 0)
            self.assertEqual(summary["best_sources_dir"], str(env["r0_dir"]))

    def test_tool_ledger_quota_exhausted_stops_cleanly_preserving_best_round(self):
        with tempfile.TemporaryDirectory() as td, ExitStack() as stack:
            tmp = Path(td)
            _patch_dual_attr(stack, "design_tools", "ROOT", tmp)

            cand = _telescopic_ascent_candidate(step_count=2, step_rise=0.12, step_run=0.35, first_riser_x=1.0)
            # Round 0 already uses compile #1 and simulate #1 -> remaining compile/simulate == 0
            env = _setup_loop_project(
                tmp, cand, name="ToolQuotaProj",
                budget_kwargs={"parse_limit": 4, "compile_limit": 1, "simulate_limit": 1},
            )
            r0_rows = _build_multibody_rows(env["r0_manifest"], x_end=0.65, stall_x=0.65, wheel_drive_torque=8.0)
            _record_synthetic_run(env["project"], env["r0_dir"], r0_rows)

            summary = cl.run_control_loop(
                env["project"],
                sources=env["r0_dir"],
                max_rounds=2,
                llm_caller=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("工具额度为 0 时不得调用 LLM")),
                tool_runner=_SyntheticToolRunner(rows_factory=lambda *_: r0_rows),
                multibody_probe_info=env["mb_probe"],
                primitives_probe_info=env["prim_probe"],
            )

            self.assertEqual(summary["status"], cl.STATUS_BUDGET_EXHAUSTED)
            self.assertIn("compile", summary["stop_reason"])
            self.assertEqual(summary["best_round"], 0)
            self.assertEqual(summary["best_sources_dir"], str(env["r0_dir"]))

    def test_credibility_invalid_in_new_round_stops_and_never_overwrites_best_round(self):
        with tempfile.TemporaryDirectory() as td, ExitStack() as stack:
            tmp = Path(td)
            _patch_dual_attr(stack, "design_tools", "ROOT", tmp)

            cand = _telescopic_ascent_candidate(step_count=2, step_rise=0.12, step_run=0.35, first_riser_x=1.0)
            env = _setup_loop_project(tmp, cand, name="CredInvalidProj")
            r0_rows = _build_multibody_rows(env["r0_manifest"], x_end=0.80, stall_x=0.80, wheel_drive_torque=8.0)
            _record_synthetic_run(env["project"], env["r0_dir"], r0_rows)

            def _llm(_proj, _msgs, _tok, _meta):
                return (
                    _openai_envelope_bytes(
                        "",
                        "  rear_cmdTorque = 30.0;\n  front_cmdTorque = 30.0;\n  nose_cmdTorque = 10.0;\n  noseSlider_cmdS = 0.05;",
                    ),
                    env["project"] / "执行记录" / "后续-01",
                )

            # Round 1 advances far BUT injects +500 J energy residual violation -> credibility FAIL!
            runner = _SyntheticToolRunner(
                rows_factory=lambda _i, man, _s: _build_multibody_rows(
                    man, x_end=2.20, stall_x=None, energy_jump_J=500.0
                )
            )

            summary = cl.run_control_loop(
                env["project"],
                sources=env["r0_dir"],
                max_rounds=3,
                llm_caller=_llm,
                tool_runner=runner,
                multibody_probe_info=env["mb_probe"],
                primitives_probe_info=env["prim_probe"],
            )

            self.assertEqual(summary["status"], cl.STATUS_CREDIBILITY_INVALID)
            self.assertEqual(summary["rounds"][1]["outcome"], "CREDIBILITY_INVALID")
            self.assertFalse(summary["rounds"][1]["credibility_passed"])
            # CRITICAL: historical best_round MUST stay Round 0!
            self.assertEqual(summary["best_round"], 0)
            self.assertEqual(summary["best_sources_dir"], str(env["r0_dir"]))
            self.assertEqual(summary["best_simulation_attempt"], 1)
            self.assertEqual(summary["best_manifest_sha256"], env["r0_manifest_sha"])
            advice_txt = Path(summary["redesign_advice_path"]).read_text(encoding="utf-8")
            self.assertIn("数值可信度", advice_txt)

    def test_run_initial_false_guard_and_run_initial_true_auto_chain(self):
        with tempfile.TemporaryDirectory() as td, ExitStack() as stack:
            tmp = Path(td)
            _patch_dual_attr(stack, "design_tools", "ROOT", tmp)

            cand = _telescopic_ascent_candidate(step_count=2, step_rise=0.12, step_run=0.35, first_riser_x=1.0)
            env = _setup_loop_project(tmp, cand, name="RunInitialProj")
            project = env["project"]
            r0_dir = env["r0_dir"]

            runner = _SyntheticToolRunner(
                rows_factory=lambda _i, man, _s: _build_multibody_rows(man, x_end=0.65, stall_x=0.65, wheel_drive_torque=8.0)
            )

            # 1. Default run_initial=False MUST fail fast before creating loop dir or invoking any tool
            with self.assertRaisesRegex(ValueError, "--run-initial"):
                cl.run_control_loop(
                    project,
                    sources=r0_dir,
                    max_rounds=1,
                    run_initial=False,
                    llm_caller=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not call LLM")),
                    tool_runner=runner,
                    multibody_probe_info=env["mb_probe"],
                    primitives_probe_info=env["prim_probe"],
                )
            self.assertEqual(runner.calls, [], "run_initial=False 缺少第 0 轮仿真时工具消耗须为 0")
            self.assertFalse((project / cl.LOOP_DIR_NAME).exists())

            # 2. run_initial=True chains Round 0 parse -> compile -> simulate -> readback automatically
            summary = cl.run_control_loop(
                project,
                sources=r0_dir,
                max_rounds=0,
                run_initial=True,
                llm_caller=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("max_rounds=0 不得调用 LLM")),
                tool_runner=runner,
                multibody_probe_info=env["mb_probe"],
                primitives_probe_info=env["prim_probe"],
            )
            self.assertEqual([op for op, _, _ in runner.calls], ["parse", "compile", "simulate", "readback"])
            self.assertEqual(summary["status"], cl.STATUS_MAX_ROUNDS)
            self.assertEqual(summary["best_round"], 0)
            self.assertEqual(summary["rounds"][0]["parse_attempt"], 1)
            self.assertEqual(summary["rounds"][0]["compile_attempt"], 1)
            self.assertEqual(summary["rounds"][0]["simulation_attempt"], 1)
            self.assertTrue(Path(summary["rounds"][0]["trajectory_report_path"]).is_file())

    def test_static_gate_auto_repair_and_compile_retry_recovery_and_exhaustion(self):
        with tempfile.TemporaryDirectory() as td, ExitStack() as stack:
            tmp = Path(td)
            _patch_dual_attr(stack, "design_tools", "ROOT", tmp)

            cand = _telescopic_ascent_candidate(step_count=2, step_rise=0.12, step_run=0.35, first_riser_x=1.0)

            # Subtest A: Static gate intercepts open-loop time schedule -> 1 auto-repair -> PASS & COMPLETED
            env_s = _setup_loop_project(tmp, cand, name="StaticRepairProj")
            r0_rows = _build_multibody_rows(env_s["r0_manifest"], x_end=0.65, stall_x=0.65, wheel_drive_torque=8.0)
            _record_synthetic_run(env_s["project"], env_s["r0_dir"], r0_rows)

            static_prompts: list[dict] = []

            def _llm_static_repair(_proj, messages, _tok, _meta):
                static_prompts.append(json.loads(messages[-1]["content"]))
                if len(static_prompts) == 1:
                    # Violates v13.2_gate_v1 time > 3.0 s
                    return (
                        _openai_envelope_bytes(
                            "",
                            "  rear_cmdTorque = if time > 8.0 then 35.0 else 15.0;\n  front_cmdTorque = 25.0;\n  nose_cmdTorque = 8.0;\n  noseSlider_cmdS = 0.05;",
                        ),
                        env_s["project"] / "执行记录" / "后续-01",
                    )
                return (
                    _openai_envelope_bytes(
                        "",
                        "  rear_cmdTorque = 28.0;\n  front_cmdTorque = 28.0;\n  nose_cmdTorque = 10.0;\n  noseSlider_cmdS = 0.06;",
                    ),
                    env_s["project"] / "执行记录" / "后续-02",
                )

            summary_s = cl.run_control_loop(
                env_s["project"],
                sources=env_s["r0_dir"],
                max_rounds=1,
                max_static_repairs_per_round=1,
                llm_caller=_llm_static_repair,
                tool_runner=_SyntheticToolRunner(
                    rows_factory=lambda _i, man, _s: _build_multibody_rows(man, x_end=2.20, stall_x=None)
                ),
                multibody_probe_info=env_s["mb_probe"],
                primitives_probe_info=env_s["prim_probe"],
            )
            self.assertEqual(summary_s["status"], cl.STATUS_COMPLETED)
            self.assertEqual(summary_s["rounds"][1]["static_repair_count"], 1)
            self.assertEqual(len(static_prompts), 2)
            retry_ctx_s = static_prompts[1]["本轮定向修复上下文"]
            self.assertEqual(retry_ctx_s["retry_kind"], "static_gate_repair")
            self.assertTrue(any("time" in err for err in retry_ctx_s["本次待修错误"]))

            # Subtest B: Compile fail on attempt 1 -> automatic OMC error retry 1x -> PASS & COMPLETED
            env_c = _setup_loop_project(tmp, cand, name="CompileRetryOkProj")
            _record_synthetic_run(env_c["project"], env_c["r0_dir"], r0_rows)

            comp_prompts: list[dict] = []

            def _llm_compile_retry(_proj, messages, _tok, _meta):
                comp_prompts.append(json.loads(messages[-1]["content"]))
                val = 25.0 if len(comp_prompts) == 1 else 29.0
                return (
                    _openai_envelope_bytes(
                        "",
                        f"  rear_cmdTorque = {val};\n  front_cmdTorque = {val};\n  nose_cmdTorque = 10.0;\n  noseSlider_cmdS = 0.06;",
                    ),
                    env_c["project"] / "执行记录" / f"后续-0{len(comp_prompts)}",
                )

            runner_c = _SyntheticToolRunner(
                rows_factory=lambda _i, man, _s: _build_multibody_rows(man, x_end=2.20, stall_x=None),
                compile_fail_attempts={1},
                compile_fail_errors=["Error: SymbolicJacobian failed on badExpr."],
            )
            summary_c = cl.run_control_loop(
                env_c["project"],
                sources=env_c["r0_dir"],
                max_rounds=1,
                max_compile_retries_per_round=1,
                llm_caller=_llm_compile_retry,
                tool_runner=runner_c,
                multibody_probe_info=env_c["mb_probe"],
                primitives_probe_info=env_c["prim_probe"],
            )
            self.assertEqual(summary_c["status"], cl.STATUS_COMPLETED)
            self.assertEqual(summary_c["rounds"][1]["compile_retry_count"], 1)
            self.assertEqual(len(summary_c["rounds"][1]["compile_retries"]), 1)
            self.assertEqual(len(comp_prompts), 2)
            retry_ctx_c = comp_prompts[1]["本轮定向修复上下文"]
            self.assertEqual(retry_ctx_c["retry_kind"], "omc_compile_retry")
            self.assertTrue(any("SymbolicJacobian" in e for e in retry_ctx_c["本次待修OMC编译报错"]))

            # Subtest C: Compile fails even after retry -> COMPILE_FAIL and best_round preserved at Round 0
            env_f = _setup_loop_project(tmp, cand, name="CompileRetryFailProj")
            _record_synthetic_run(env_f["project"], env_f["r0_dir"], r0_rows)

            call_seq = 0

            def _llm_compile_fail(_proj, _messages, _tok, _meta):
                nonlocal call_seq
                call_seq += 1
                val = 21.0 + call_seq
                return (
                    _openai_envelope_bytes(
                        "",
                        f"  rear_cmdTorque = {val};\n  front_cmdTorque = {val};\n  nose_cmdTorque = 10.0;\n  noseSlider_cmdS = 0.06;",
                    ),
                    env_f["project"] / "执行记录" / f"后续-0{call_seq}",
                )

            runner_f = _SyntheticToolRunner(
                rows_factory=lambda _i, man, _s: _build_multibody_rows(man, x_end=2.20, stall_x=None),
                compile_fail_attempts={1, 2},
                compile_fail_errors=["Error: Failed to compile C code."],
            )
            summary_f = cl.run_control_loop(
                env_f["project"],
                sources=env_f["r0_dir"],
                max_rounds=1,
                max_compile_retries_per_round=1,
                llm_caller=_llm_compile_fail,
                tool_runner=runner_f,
                multibody_probe_info=env_f["mb_probe"],
                primitives_probe_info=env_f["prim_probe"],
            )
            self.assertEqual(summary_f["status"], cl.STATUS_MAX_ROUNDS)
            self.assertEqual(summary_f["rounds"][1]["outcome"], "COMPILE_FAIL")
            self.assertEqual(summary_f["best_round"], 0)
            self.assertEqual(summary_f["best_sources_dir"], str(env_f["r0_dir"]))

    def test_empty_body_stop_reply_auto_retries_within_round_and_completes_or_fails_cleanly(self):
        with tempfile.TemporaryDirectory() as td, ExitStack() as stack:
            tmp = Path(td)
            _patch_dual_attr(stack, "design_tools", "ROOT", tmp)

            cand = _telescopic_ascent_candidate(step_count=2, step_rise=0.12, step_run=0.35, first_riser_x=1.0)
            empty_raw = json.dumps({
                "id": "chatcmpl-empty-body",
                "model": MODEL,
                "usage": {"prompt_tokens": 8000, "completion_tokens": 2000, "total_tokens": 10000},
                "choices": [{
                    "finish_reason": "stop",
                    "message": {"content": "", "reasoning_content": "only reasoning no json body"},
                }],
            }, ensure_ascii=False).encode("utf-8")

            # Subtest A: First call returns finish=stop empty content -> auto-retries within round -> COMPLETED
            env_ok = _setup_loop_project(tmp, cand, name="EmptyRetryOkProj")
            r0_rows = _build_multibody_rows(env_ok["r0_manifest"], x_end=0.65, stall_x=0.65, wheel_drive_torque=8.0)
            _record_synthetic_run(env_ok["project"], env_ok["r0_dir"], r0_rows)

            prompts_ok: list[dict] = []

            def _llm_empty_then_valid(_proj, messages, max_tokens, _meta):
                prompts_ok.append({"max_tokens": max_tokens, "user": json.loads(messages[-1]["content"])})
                if len(prompts_ok) == 1:
                    return empty_raw, env_ok["project"] / "执行记录" / "后续-01"
                return (
                    _openai_envelope_bytes(
                        "",
                        "  rear_cmdTorque = 28.0;\n  front_cmdTorque = 28.0;\n  nose_cmdTorque = 10.0;\n  noseSlider_cmdS = 0.06;",
                        strategy_summary="空正文重试后直接输出完整合法 JSON 并收敛",
                    ),
                    env_ok["project"] / "执行记录" / "后续-02",
                )

            summary_ok = cl.run_control_loop(
                env_ok["project"],
                sources=env_ok["r0_dir"],
                max_rounds=1,
                max_static_repairs_per_round=1,
                llm_caller=_llm_empty_then_valid,
                tool_runner=_SyntheticToolRunner(
                    rows_factory=lambda _i, man, _s: _build_multibody_rows(man, x_end=2.20, stall_x=None)
                ),
                multibody_probe_info=env_ok["mb_probe"],
                primitives_probe_info=env_ok["prim_probe"],
            )
            self.assertEqual(summary_ok["status"], cl.STATUS_COMPLETED)
            self.assertEqual(summary_ok["best_round"], 1)
            self.assertEqual(len(prompts_ok), 2)
            self.assertGreaterEqual(prompts_ok[1]["max_tokens"], cl.MIN_EFFECTIVE_OUTPUT_TOKENS)
            self.assertEqual(summary_ok["rounds"][1]["static_repair_count"], 1)
            self.assertEqual(summary_ok["rounds"][1]["request_slots"], ["后续-01", "后续-02"])
            retry_ctx = prompts_ok[1]["user"]["本轮定向修复上下文"]
            self.assertIn("上一条回复正文为空或非合法 JSON，请直接输出完整合法 JSON 对象", retry_ctx["格式纠错要求"])
            self.assertTrue(any("回复正文为空" in e for e in retry_ctx["本次待修错误"]))

            # Subtest B: Repeated empty body exhausts retry -> cleanly recorded as STATIC_GATE_FAIL without crashing
            env_fail = _setup_loop_project(tmp, cand, name="EmptyRetryExhaustProj")
            _record_synthetic_run(env_fail["project"], env_fail["r0_dir"], r0_rows)
            fail_calls = 0

            def _llm_always_empty(_proj, _messages, _max_tokens, _meta):
                nonlocal fail_calls
                fail_calls += 1
                return empty_raw, env_fail["project"] / "执行记录" / f"后续-0{fail_calls}"

            summary_fail = cl.run_control_loop(
                env_fail["project"],
                sources=env_fail["r0_dir"],
                max_rounds=1,
                max_static_repairs_per_round=1,
                llm_caller=_llm_always_empty,
                tool_runner=_SyntheticToolRunner(rows_factory=lambda *_: r0_rows),
                multibody_probe_info=env_fail["mb_probe"],
                primitives_probe_info=env_fail["prim_probe"],
            )
            self.assertEqual(fail_calls, 2)
            self.assertEqual(summary_fail["status"], cl.STATUS_MAX_ROUNDS)
            self.assertEqual(summary_fail["best_round"], 0)
            self.assertEqual(summary_fail["rounds"][1]["outcome"], "STATIC_GATE_FAIL")
            self.assertEqual(summary_fail["rounds"][1]["request_slots"], ["后续-01", "后续-02"])
            self.assertTrue(any("正文为空" in e for e in summary_fail["rounds"][1]["static_gate_issues"]))


# ---------------------------------------------------------------------------
# Module 5: CLI Integration, best_round Anti-Masking, Ctrl+C & Pending Slots
# ---------------------------------------------------------------------------
class TestCliBestRoundInterruptAndPendingSlotProtection(unittest.TestCase):
    def test_status_reopen_best_diagnose_best_not_masked_by_failed_compile_leaf(self):
        with tempfile.TemporaryDirectory() as td, ExitStack() as stack:
            tmp = Path(td)
            _patch_dual_attr(stack, "design_tools", "ROOT", tmp)
            _patch_dual_attr(stack, "v13", "PROJECTS", tmp / "projects")

            cand = _telescopic_ascent_candidate(step_count=2, step_rise=0.12, step_run=0.35, first_riser_x=1.0)
            env = _setup_loop_project(tmp, cand, name="StatusMaskProj")
            project = env["project"]
            r0_dir = env["r0_dir"]

            r0_rows = _build_multibody_rows(env["r0_manifest"], x_end=1.30, stall_x=1.30, wheel_drive_torque=15.0)
            _record_synthetic_run(project, r0_dir, r0_rows, parse_attempt=1, compile_attempt=1, sim_attempt=1)

            # Round 1 writes a new leaf bundle whose compile FAILS
            runner = _SyntheticToolRunner(
                rows_factory=lambda *_: r0_rows,
                compile_fail_attempts={1},
                compile_fail_errors=["Error: C codegen failure on round 1 leaf."],
            )
            summary = cl.run_control_loop(
                project,
                sources=r0_dir,
                max_rounds=1,
                max_compile_retries_per_round=0,
                llm_caller=lambda _p, _m, _t, _meta: (
                    _openai_envelope_bytes(
                        "",
                        "  rear_cmdTorque = 33.0;\n  front_cmdTorque = 33.0;\n  nose_cmdTorque = 10.0;\n  noseSlider_cmdS = 0.05;",
                    ),
                    project / "执行记录" / "后续-01",
                ),
                tool_runner=runner,
                multibody_probe_info=env["mb_probe"],
                primitives_probe_info=env["prim_probe"],
            )
            self.assertEqual(summary["best_round"], 0)
            self.assertEqual(summary["rounds"][1]["outcome"], "COMPILE_FAIL")
            r1_dir = Path(summary["rounds"][1]["sources_dir"])
            self.assertNotEqual(r1_dir.resolve(), r0_dir.resolve())
            # Latest leaf resolved by resolve_sources_dir is indeed the failed-compile Round 1 bundle
            self.assertEqual(cli.resolve_sources_dir(project, None).resolve(), r1_dir.resolve())

            # 1. status MUST prominently display best_round (Round 0) and anti-masking notice + copyable commands
            status_buf = StringIO()
            with redirect_stdout(status_buf):
                rc_status = cli.run_status(project)
            self.assertEqual(rc_status, 0)
            status_out = status_buf.getvalue()
            self.assertIn("最佳轮次（best_round）：第 0 轮", status_out)
            self.assertIn(r0_dir.name, status_out)
            self.assertIn("未优于历史最佳", status_out)
            self.assertIn("不被遮蔽", status_out)
            self.assertIn(f'reopen "{project.name}" --best', status_out)
            self.assertIn(f'diagnose "{project.name}" --best', status_out)
            self.assertIn("--sources", status_out)

            # 2. reopen --best resolves Round 0 best_sources_dir & best_simulation_attempt cleanly
            reopen_buf = StringIO()
            reopen_args = argparse.Namespace(
                command="reopen", name=project.name, sources=None, attempt=None, readback=None,
                best=True, brief=False, as_json=True,
            )
            with redirect_stdout(reopen_buf):
                rc_reopen = traj.run_trajectory_command(reopen_args, project)
            self.assertEqual(rc_reopen, 0)
            reopen_json = json.loads(reopen_buf.getvalue())
            self.assertTrue(reopen_json["tool_ledger_unchanged"])
            self.assertEqual(Path(reopen_json["binding"]["sources"]).resolve(), r0_dir.resolve())
            self.assertEqual(reopen_json["binding"]["simulation_attempt"], 1)

            # 3. diagnose --best resolves Round 0 cleanly
            diag_buf = StringIO()
            diag_args = argparse.Namespace(
                sources=None, attempt=None, readback=None, best=True, as_json=True, save=False,
            )
            with redirect_stdout(diag_buf):
                rc_diag = cli.run_diagnose(diag_args, project)
            self.assertEqual(rc_diag, 0)
            diag_json = json.loads(diag_buf.getvalue())
            self.assertTrue(diag_json["tool_ledger_unchanged"])
            self.assertEqual(Path(diag_json["binding"]["sources"]).resolve(), r0_dir.resolve())
            self.assertEqual(diag_json["binding"]["simulation_attempt"], 1)

            # 4. Mutual exclusion: --best + --sources raises explicit error for both reopen and diagnose
            with self.assertRaisesRegex(ValueError, "--best 与 --sources 不能同时指定"):
                traj.run_trajectory_command(
                    argparse.Namespace(
                        command="reopen", name=project.name, sources=r0_dir, attempt=None, readback=None,
                        best=True, brief=False, as_json=True,
                    ),
                    project,
                )
            with self.assertRaisesRegex(ValueError, "--best 与 --sources 不能同时指定"):
                cli.run_diagnose(
                    argparse.Namespace(
                        sources=r0_dir, attempt=None, readback=None, best=True, as_json=True, save=False,
                    ),
                    project,
                )

    def test_authorize_defaults_6_and_interactive_11_plus_1_and_improve_control_cli_forwarding(self):
        # 1. Parser defaults for authorize: parse/compile/simulate limits all default to 6
        parser = argparse.ArgumentParser(prog="v13")
        sub = parser.add_subparsers(dest="command")
        cli.add_project_cli_commands(sub)
        parsed_auth = parser.parse_args(["authorize", "DemoAuthProj"])
        self.assertEqual(parsed_auth.parse_limit, 6)
        self.assertEqual(parsed_auth.compile_limit, 6)
        self.assertEqual(parsed_auth.simulate_limit, 6)

        # 2. Interactive authorize wizard preserves exact 11+1 prompts and writes 6/6/6 defaults
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / "InteractiveAuthProj"
            proj.mkdir()
            prompts_seen: list[str] = []
            answers = iter([""] * 11 + ["批准"])

            def _fake_input(prompt: str = "") -> str:
                prompts_seen.append(prompt)
                return next(answers)

            out_buf = StringIO()
            with patch("builtins.input", side_effect=_fake_input), redirect_stdout(out_buf):
                rc = cli.run_authorize(parsed_auth, proj)
            self.assertEqual(rc, 0)
            self.assertEqual(len(prompts_seen), 12, f"交互向导应保持 11+1=12 项提示，实际 {len(prompts_seen)} 项")
            shared = json.loads((proj / "执行授权" / "共享预算.json").read_bytes())
            self.assertEqual(shared["解析次数"], 6)
            self.assertEqual(shared["编译次数"], 6)
            self.assertEqual(shared["仿真次数"], 6)

        # 3. improve-control CLI argument parsing & forwarding via v13.main()
        import control_loop as top_cl

        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / "ImproveCliProj"
            proj.mkdir()
            fake_src = proj / "双源码" / "装配-fake"
            fake_src.mkdir(parents=True)
            fake_summary = {
                "project": proj.name,
                "run_id": "cli-test-01",
                "status": cl.STATUS_COMPLETED,
                "stop_reason": "测试收敛",
                "best_round": 1,
                "best_sources_dir": str(fake_src),
                "best_simulation_attempt": 2,
                "best_metrics": {"task_conclusion": "完成", "ascent_passed_steps": 2, "ascent_total_steps": 2, "descent_passed_steps": 0, "descent_total_steps": 0, "net_x_m": 2.0},
                "rounds": [],
                "summary_path": str(proj / "控制闭环" / "summary.json"),
            }

            with patch.object(v13, "project_path", return_value=proj), \
                    patch.object(top_cl, "run_control_loop", return_value=fake_summary) as mock_loop_def, \
                    patch.object(sys, "argv", ["v13", "improve-control", proj.name]), \
                    redirect_stdout(StringIO()):
                rc_def = v13.main()
            self.assertEqual(rc_def, 0)
            self.assertEqual(mock_loop_def.call_args.kwargs["max_rounds"], 3)
            self.assertEqual(mock_loop_def.call_args.kwargs["use_control_primitives"], True)
            self.assertEqual(mock_loop_def.call_args.kwargs["run_initial"], False)

            with patch.object(v13, "project_path", return_value=proj), \
                    patch.object(top_cl, "run_control_loop", return_value=fake_summary) as mock_loop_custom, \
                    patch.object(
                        sys, "argv",
                        ["v13", "improve-control", proj.name, "--sources", str(fake_src),
                         "--max-rounds", "2", "--no-primitives", "--run-initial"],
                    ), \
                    redirect_stdout(StringIO()):
                rc_custom = v13.main()
            self.assertEqual(rc_custom, 0)
            self.assertEqual(mock_loop_custom.call_args.kwargs["sources"], fake_src)
            self.assertEqual(mock_loop_custom.call_args.kwargs["max_rounds"], 2)
            self.assertEqual(mock_loop_custom.call_args.kwargs["use_control_primitives"], False)
            self.assertEqual(mock_loop_custom.call_args.kwargs["run_initial"], True)

    def test_keyboard_interrupt_ctrl_c_saves_state_returns_130_and_preserves_ledger(self):
        with tempfile.TemporaryDirectory() as td, ExitStack() as stack:
            tmp = Path(td)
            _patch_dual_attr(stack, "design_tools", "ROOT", tmp)

            cand = _telescopic_ascent_candidate(step_count=2, step_rise=0.12, step_run=0.35, first_riser_x=1.0)
            env = _setup_loop_project(tmp, cand, name="InterruptProj")
            project = env["project"]
            r0_dir = env["r0_dir"]

            r0_rows = _build_multibody_rows(env["r0_manifest"], x_end=0.70, stall_x=0.70, wheel_drive_torque=8.0)
            _record_synthetic_run(project, r0_dir, r0_rows, parse_attempt=1, compile_attempt=1, sim_attempt=1)

            ledger_path = project / "执行记录" / "工具账本.sqlite"
            ledger_sha_before = sha256(ledger_path.read_bytes()).hexdigest()

            def _interrupt_llm(*_a, **_kw):
                raise KeyboardInterrupt("user pressed Ctrl+C")

            # Run through run_improve_control_cli while binding our KeyboardInterrupt llm_caller
            orig_run = cl.run_control_loop

            def _wrapped_run(*a, **kw):
                kw.setdefault("llm_caller", _interrupt_llm)
                kw.setdefault("multibody_probe_info", env["mb_probe"])
                kw.setdefault("primitives_probe_info", env["prim_probe"])
                return orig_run(*a, **kw)

            cli_buf = StringIO()
            cli_args = argparse.Namespace(sources=r0_dir, max_rounds=3, no_primitives=False, run_initial=False)
            with patch.object(cl, "run_control_loop", side_effect=_wrapped_run), redirect_stdout(cli_buf):
                rc = cl.run_improve_control_cli(cli_args, project)

            self.assertEqual(rc, 130)
            self.assertIn("INTERRUPTED_BY_USER", cli_buf.getvalue())

            latest = cl.latest_control_loop_summary(project)
            self.assertIsNotNone(latest)
            summary_path, persisted = latest
            self.assertTrue(summary_path.is_file())
            self.assertEqual(persisted["status"], cl.STATUS_INTERRUPTED)
            self.assertTrue(persisted["interrupted_stage"].startswith("round_1_"))
            self.assertEqual(persisted["best_round"], 0)
            self.assertEqual(persisted["best_sources_dir"], str(r0_dir))
            self.assertEqual(persisted["best_simulation_attempt"], 1)
            self.assertEqual(persisted["rounds"][-1]["outcome"], "INTERRUPTED")

            # Historical tool ledger byte-for-byte unchanged!
            self.assertEqual(sha256(ledger_path.read_bytes()).hexdigest(), ledger_sha_before)

    def test_pending_tool_slot_and_pending_api_slot_rejected_with_zero_ledger_mutation(self):
        with tempfile.TemporaryDirectory() as td, ExitStack() as stack:
            tmp = Path(td)
            _patch_dual_attr(stack, "design_tools", "ROOT", tmp)

            cand = _telescopic_ascent_candidate(step_count=2, step_rise=0.12, step_run=0.35, first_riser_x=1.0)
            env = _setup_loop_project(tmp, cand, name="PendingSlotProj")
            project = env["project"]
            r0_dir = env["r0_dir"]

            r0_rows = _build_multibody_rows(env["r0_manifest"], x_end=0.70, stall_x=0.70, wheel_drive_torque=8.0)
            _record_synthetic_run(project, r0_dir, r0_rows, parse_attempt=1, compile_attempt=1, sim_attempt=1)
            ledger_path = project / "执行记录" / "工具账本.sqlite"

            # Subtest A: Unfinished tool slot (attempts.result IS NULL)
            with closing(sqlite3.connect(ledger_path)) as conn:
                conn.execute(
                    "INSERT INTO attempts VALUES (?, ?, ?, ?, ?, ?, NULL)",
                    ("parse", 2, "f" * 64, env["auth_sha"], None, datetime.now(timezone.utc).isoformat()),
                )
                conn.commit()
            sha_tool_pending = sha256(ledger_path.read_bytes()).hexdigest()

            check_a = cl.check_pending_slots(project)
            self.assertTrue(check_a["has_pending"])
            self.assertEqual(len(check_a["pending_tool_slots"]), 1)
            self.assertEqual(check_a["pending_tool_slots"][0]["status"], "PENDING_NULL_RESULT")

            with self.assertRaisesRegex(ValueError, "未完结的历史工具或 API 槽位"):
                cl.run_control_loop(
                    project,
                    sources=r0_dir,
                    max_rounds=1,
                    llm_caller=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not run")),
                    multibody_probe_info=env["mb_probe"],
                    primitives_probe_info=env["prim_probe"],
                )
            self.assertFalse((project / cl.LOOP_DIR_NAME).exists())
            self.assertEqual(sha256(ledger_path.read_bytes()).hexdigest(), sha_tool_pending)

            # Remove pending tool row for Subtest B
            with closing(sqlite3.connect(ledger_path)) as conn:
                conn.execute("DELETE FROM attempts WHERE operation='parse' AND number=2")
                conn.commit()
            sha_clean = sha256(ledger_path.read_bytes()).hexdigest()

            # Subtest B: Unfinished API slot (启动.json exists, no 响应/HTTP.json, not confirmed unsent failure)
            api_slot = project / "执行记录" / "后续-01"
            api_slot.mkdir(parents=True, exist_ok=True)
            (api_slot / "启动.json").write_bytes(json_bytes({
                "动作": cl.CONTROL_LOOP_ACTION,
                "启动UTC": datetime.now(timezone.utc).isoformat(),
                "费用保守预留USD": "0.15",
            }))

            check_b = cl.check_pending_slots(project)
            self.assertTrue(check_b["has_pending"])
            self.assertEqual(len(check_b["pending_api_slots"]), 1)
            self.assertEqual(check_b["pending_api_slots"][0]["slot"], "后续-01")

            with self.assertRaisesRegex(ValueError, "后续-01"):
                cl.run_control_loop(
                    project,
                    sources=r0_dir,
                    max_rounds=1,
                    llm_caller=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not run")),
                    multibody_probe_info=env["mb_probe"],
                    primitives_probe_info=env["prim_probe"],
                )
            self.assertFalse((project / cl.LOOP_DIR_NAME).exists())
            self.assertEqual(sha256(ledger_path.read_bytes()).hexdigest(), sha_clean)

            # Subtest C: Confirmed pre-connect unsent failure is NOT misflagged as pending
            (api_slot / design_http.TRANSPORT_ERROR_FILE).write_bytes(json_bytes({
                "阶段": "connect",
                "已外发请求": False,
                "错误类型": "ConnectionRefusedError",
                "错误摘要": "ConnectionRefusedError: local refuse",
            }))
            check_c = cl.check_pending_slots(project)
            self.assertFalse(check_c["has_pending"])


# ---------------------------------------------------------------------------
# Module 6: Local Real OpenModelica 3-Library Full-Vehicle Closed-Loop Integration (US$0.00)
# ---------------------------------------------------------------------------
# Group 6 vehicle & control constants (shared by static precheck + real OMC integration test)
_OMC_R0_VARS = ""
_OMC_R0_EQS = (
    "  rear_cmdTorque = noEvent(max(-2.0, min(2.0, 20.0 * (0.25 - rear.omegaCW * rear_radius))));\n"
    "  front_cmdTorque = noEvent(max(-2.0, min(2.0, 20.0 * (0.25 - front.omegaCW * front_radius))));"
)

_OMC_R1_VARS = (
    "  V13ControlPrimitives.RateLimitedRamp vRamp(yInit=0.0, maxRate=0.40, yMin=0.0, yMax=0.35, smoothCorner=0.02);\n"
    "  V13ControlPrimitives.PitchGuard pg(pitchSoftPos=0.60, pitchHardPos=0.80, pitchSoftNeg=0.60, pitchHardNeg=0.80, minSpeedScale=0.30);\n"
    "  V13ControlPrimitives.TractionWheelDrive drvRear(radius=rear_radius, torqueLimit=rear_torqueLimit, frictionMu=rear_frictionMu, maxFrictionUtil=1.0, kpVel=300.0, kvSpin=20.0);\n"
    "  V13ControlPrimitives.TractionWheelDrive drvFront(radius=front_radius, torqueLimit=front_torqueLimit, frictionMu=front_frictionMu, maxFrictionUtil=1.0, kpVel=300.0, kvSpin=20.0);\n"
    "  Real rearFnFilt(start=0.0, fixed=true);\n"
    "  Real frontFnFilt(start=0.0, fixed=true);"
)
_OMC_R1_EQS = (
    "  pg.pitch = chassis.pitch;\n"
    "  pg.pitchRate = chassis.pitchRate;\n"
    "  vRamp.u = 0.30 * pg.speedScale;\n"
    "  der(rearFnFilt) = (rear.contactNormal - rearFnFilt) / 0.05;\n"
    "  der(frontFnFilt) = (front.contactNormal - frontFnFilt) / 0.05;\n"
    "  drvRear.vTarget = vRamp.y;\n"
    "  drvRear.vActual = chassis.vx;\n"
    "  drvRear.omegaCW = rear.omegaCW;\n"
    "  drvRear.fn = rearFnFilt;\n"
    "  drvFront.vTarget = vRamp.y;\n"
    "  drvFront.vActual = chassis.vx;\n"
    "  drvFront.omegaCW = front.omegaCW;\n"
    "  drvFront.fn = frontFnFilt;\n"
    "  rear_cmdTorque = drvRear.torque;\n"
    "  front_cmdTorque = drvFront.torque;"
)


def _omc_integration_candidate() -> dict:
    """轻量 4 轮爬 2 级低阶配置：r=0.15 m, h=0.06 m, run=0.35 m, stop=10 s (500 intervals)。

    物理核算：
    - 整车总重 W = 30 * 9.81 = 294.3 N（单轴 ~147.15 N），h = 0.06 m，cos(α) = 0.60，sin(α) = 0.80；
    - 越阶所需单轴最小扭矩 τ_min = W_f * r * sin(α) / (1 + cos(α)) ≈ 11.04 N·m；
    - 准静态外部推力需求 P_req ≈ 29.0 N << 后轮可用牵引 F_avail = 0.90 * 147.15 = 132.4 N（净余量 +103 N，不早停）；
    - Round 0 仅限 2.0 N·m（远小于 11.04 N·m）真实卡死首阶（0/2 通过，可信度 PASS）；
    - Round 1 接入 TractionWheelDrive + RateLimitedRamp + PitchGuard(0.60/0.80 rad)，可用牵引包络 ~19.8 N·m，轻松跨越两级台阶收敛 COMPLETED。
    """
    return _fixed_four_wheel_candidate(
        step_count=2,
        step_rise=0.06,
        step_run=0.35,
        first_riser_x=0.80,
        wheel_radius=0.15,
        friction_mu=0.90,
        body_mass=30.0,
        pitch_inertia=1.8,
        torque_limit=35.0,
        dx_half=0.22,
        dz_wheel=-0.05,
        initial_body_x=0.30,
        stop_time_s=10.0,
        output_interval_s=0.02,
        max_step_s=0.002,
    )


def _inprocess_real_parse_worker(work, project, attempt, source_key, contents, manifest, deadline, *, cap, manifest_raw=None):
    """在隔离 TemporaryDirectory 下直接调用真实 server.parse_worker（100% 真实 sysmlpy ANTLR 解析与参数映射）。"""
    for key, filename in (("modelica", "model.mo"), ("sysml", "model.sysml")):
        (work / filename).write_bytes(contents[key])
    if manifest_raw is None:
        server.save_json(work / "manifest.json", manifest)
    else:
        (work / "manifest.json").write_bytes(manifest_raw)
    server.parse_worker(work)
    parser_result = work / "parser-result.json"
    parsed_payload = json.loads(parser_result.read_bytes())
    return {
        "status": parsed_payload["status"],
        "process": {"status": "PASS", "launched": True, "returncode": 0, "timed_out": False},
        **parsed_payload,
        "parser_result_path": str(parser_result),
        "parser_result_sha256": tools.digest_file(parser_result),
    }


class TestRealOpenModelica3LibClosedLoopIntegration(unittest.TestCase):
    def test_omc_integration_fixture_passes_static_gate_and_sysml_offline(self):
        """始终运行的离线预检：确认第 6 组 Round 0 与 Round 1 源码 100% 通过 v13.2_gate_v1 静态门禁与真实 sysmlpy 解析。"""
        with tempfile.TemporaryDirectory() as td, ExitStack() as stack:
            tmp = Path(td)
            _patch_dual_attr(stack, "design_tools", "ROOT", tmp)

            cand = _omc_integration_candidate()
            env = _setup_loop_project(
                tmp, cand, name="OmcPrecheckProj",
                r0_vars=_OMC_R0_VARS, r0_eqs=_OMC_R0_EQS, r0_with_primitives=False,
            )
            req = env["requirements"]
            skel = mba.build_multibody_skeleton(req, "LoopTestVehicle")

            # Round 0 passes v13.2_gate_v1
            mo0 = mba.splice_control_sections(skel, _OMC_R0_VARS, _OMC_R0_EQS)
            rep0 = mba.check_multibody_modelica(
                mo0, req, "LoopTestVehicle", allow_primitives=False, gate_version=mba.CONTROL_GATE_VERSION
            )
            self.assertEqual(rep0["status"], "PASS", rep0["issues"])

            # Round 1 (3-lib primitives) passes v13.2_gate_v1
            mo1 = mba.splice_control_sections(skel, _OMC_R1_VARS, _OMC_R1_EQS)
            rep1 = mba.check_multibody_modelica(
                mo1, req, "LoopTestVehicle", allow_primitives=True, gate_version=mba.CONTROL_GATE_VERSION
            )
            self.assertEqual(rep1["status"], "PASS", rep1["issues"])
            self.assertEqual(
                rep1["verified"]["control_primitives"],
                {
                    "vRamp": "RateLimitedRamp",
                    "pg": "PitchGuard",
                    "drvRear": "TractionWheelDrive",
                    "drvFront": "TractionWheelDrive",
                },
            )

            # Real sysmlpy parse + parameter mapping PASS
            r0_man, _, r0_contents = tools.bound_sources(env["project"], env["r0_dir"])
            sysml_ev, structure = server.inspect_sysml(r0_contents["sysml"].decode("utf-8-sig"))
            self.assertEqual(sysml_ev["status"], "PASS", sysml_ev)
            pm = server.parameter_mapping(r0_contents["modelica"].decode("utf-8-sig"), structure, r0_man)
            self.assertEqual(pm["status"], "PASS", pm)

    @unittest.skipUnless(tools.OMC.is_file(), "OpenModelica omc executable not available on this host")
    def test_real_omc_3lib_full_vehicle_closed_loop_and_reopen_diagnose_best(self):
        """本地真实 OpenModelica 3 库整车闭环集成测试（US$0.00 API）：Round 0 卡阶 -> 诊断 -> Round 1 接入原语真实编译仿真收敛 -> reopen/diagnose --best 验真。"""
        with tempfile.TemporaryDirectory() as td, ExitStack() as stack:
            tmp = Path(td)
            _patch_dual_attr(stack, "design_tools", "ROOT", tmp)
            _patch_dual_attr(stack, "v13", "PROJECTS", tmp / "projects")

            cand = _omc_integration_candidate()
            env = _setup_loop_project(
                tmp,
                cand,
                name="RealOmcClosedLoop01",
                r0_vars=_OMC_R0_VARS,
                r0_eqs=_OMC_R0_EQS,
                r0_with_primitives=False,
                budget_kwargs={
                    "parse_limit": 6,
                    "compile_limit": 6,
                    "simulate_limit": 6,
                },
            )
            project = env["project"]
            r0_dir = env["r0_dir"]
            fake_confirmed = {"确认回执": env["receipt"], "设计版本": env["version"]}

            # Ensure design_review is loaded so dual-patch intercepts confirmed_mapping cleanly
            import design_review as _top_dr  # noqa: F401
            import week14.design_review as _pkg_dr  # noqa: F401
            _patch_dual_attr(stack, "design_review", "load_confirmed_design", lambda *_a, **_kw: fake_confirmed)
            stack.enter_context(patch.object(server, "run_parser", side_effect=_inprocess_real_parse_worker))

            def _real_dispatch_runner(operation: str, proj: Path, sources: Path, attempt: int, compile_attempt: int = 1):
                return server.dispatch(proj, operation, sources, attempt, compile_attempt)

            llm_calls: list[dict] = []

            def _scripted_round1_llm(_proj, messages, _max_tokens, meta):
                llm_calls.append({"round": meta["round"], "user": json.loads(messages[-1]["content"])})
                return (
                    _openai_envelope_bytes(
                        _OMC_R1_VARS,
                        _OMC_R1_EQS,
                        strategy_summary="接入 TractionWheelDrive + RateLimitedRamp + PitchGuard(0.60/0.80 rad) 释放完整附着牵引跨越两级台阶。",
                    ),
                    project / "执行记录" / "后续-01",
                )

            summary = cl.run_control_loop(
                project,
                sources=r0_dir,
                max_rounds=2,
                use_control_primitives=True,
                run_initial=True,
                llm_caller=_scripted_round1_llm,
                tool_runner=_real_dispatch_runner,
                multibody_probe_info=env["mb_probe"],
                primitives_probe_info=env["prim_probe"],
            )

            # 1. Round 0 real OMC simulation stalled cleanly with credibility PASS
            self.assertGreaterEqual(len(summary["rounds"]), 2, summary)
            r0 = summary["rounds"][0]
            self.assertEqual(r0["outcome"], "PASS", r0)
            self.assertEqual(r0["analysis_status"], "PASS", r0)
            self.assertEqual(r0["credibility_status"], "通过", r0)
            self.assertFalse(r0["task_completed"], "Round 0 弱扭矩 2 N·m 应真实卡阶未完成")
            self.assertEqual(r0["ascent_passed_steps"], 0, r0)

            # 2. Round 1 real 3-lib OMC compile + DASSL simulate + readback + judge ALL PASS & converged!
            r1 = summary["rounds"][1]
            self.assertEqual(len(llm_calls), 1)
            self.assertEqual(r1["analysis_status"], "PASS", r1)
            self.assertEqual(r1["credibility_status"], "通过", r1)
            self.assertGreater(r1["ascent_passed_steps"], r0["ascent_passed_steps"])
            self.assertEqual(r1["ascent_passed_steps"], 2, r1)
            self.assertGreater(r1["net_x_m"], r0["net_x_m"] + 0.50)
            self.assertTrue(r1["task_completed"], r1)
            self.assertEqual(summary["status"], cl.STATUS_COMPLETED, summary)
            self.assertEqual(summary["best_round"], 1)

            # 3. Verify Round 1 3-library bundle with verified_multibody_bundle
            r1_dir = Path(summary["best_sources_dir"])
            r1_manifest, _, r1_contents = tools.bound_sources(project, r1_dir)
            self.assertEqual(r1_manifest["parent_manifest_sha256"], env["r0_manifest_sha"])
            self.assertEqual(r1_manifest["component_manifest"]["control_gate_version"], mba.CONTROL_GATE_VERSION)
            _, libs = mba.verified_multibody_bundle(project, r1_dir, r1_manifest, cand, contents=r1_contents)
            self.assertEqual(
                list(libs.keys()),
                ["V13Planar.mo", "V13MultiBody.mo", "V13ControlPrimitives.mo"],
            )

            # 4. Real reopen --best & diagnose --best verify Round 1 with tool_ledger_unchanged == True
            reopen_buf = StringIO()
            with redirect_stdout(reopen_buf):
                rc_reopen = traj.run_trajectory_command(
                    argparse.Namespace(
                        command="reopen", name=project.name, sources=None, attempt=None, readback=None,
                        best=True, brief=False, as_json=True,
                    ),
                    project,
                )
            self.assertEqual(rc_reopen, 0)
            reopen_out = json.loads(reopen_buf.getvalue())
            self.assertTrue(reopen_out["tool_ledger_unchanged"])
            self.assertEqual(Path(reopen_out["binding"]["sources"]).resolve(), r1_dir.resolve())
            self.assertEqual(reopen_out["binding"]["simulation_attempt"], summary["best_simulation_attempt"])
            self.assertEqual(reopen_out["task"]["conclusion"], "完成")

            diag_buf = StringIO()
            with redirect_stdout(diag_buf):
                rc_diag = cli.run_diagnose(
                    argparse.Namespace(
                        sources=None, attempt=None, readback=None, best=True, as_json=True, save=False,
                    ),
                    project,
                )
            self.assertEqual(rc_diag, 0)
            diag_out = json.loads(diag_buf.getvalue())
            self.assertTrue(diag_out["tool_ledger_unchanged"])
            self.assertTrue(diag_out["task_completed"])
            self.assertEqual(Path(diag_out["binding"]["sources"]).resolve(), r1_dir.resolve())


if __name__ == "__main__":
    unittest.main()
