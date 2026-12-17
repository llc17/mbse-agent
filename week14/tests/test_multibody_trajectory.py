"""V13 M4 通用多体爬楼任务判读、活动机构统计、7 主题追问与 --brief 离线单测（0 API）。"""

from __future__ import annotations

from bisect import bisect_right
from contextlib import redirect_stdout
import csv
from dataclasses import dataclass
from hashlib import sha256
from io import StringIO
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from week14 import design_tools as tools
from week14 import design_trajectory as trajectory
from week14 import multibody_mapping as mb_map
from week14 import multibody_trajectory as mb_traj


def _terrain_height(x: float, faces: list[float], levels: list[float]) -> float:
    return levels[bisect_right(faces, x)]


def _wheel_kinematics_on_polyline(
    wx: float,
    radius: float,
    faces: list[float],
    levels: list[float],
    *,
    delta: float = 0.002,
    set_support_step: bool = True,
) -> dict[str, float]:
    """生成几何自洽、零轮心穿入且带真实踏面/凸角接触支撑的轮心与接触信号。"""
    r_eff = radius - delta
    tread_idx = bisect_right(faces, wx)
    z_tread = levels[tread_idx]
    wz = z_tread + r_eff

    # 检查附近上行/下行凸角约束，确保严格无穿入且压入比 <= delta / R
    corner_touch: tuple[float, float, int] | None = None
    for i, fx in enumerate(faces):
        z_lo = levels[i]
        z_hi = levels[i + 1]
        if z_hi > z_lo + 1e-9 and fx - r_eff <= wx <= fx:
            z_corner = z_hi + math.sqrt(max(0.0, r_eff * r_eff - (fx - wx) ** 2))
            if z_corner > wz:
                wz = z_corner
                corner_touch = (fx, z_hi, i + 1)
        elif z_lo > z_hi + 1e-9 and fx <= wx <= fx + r_eff:
            z_corner = z_lo + math.sqrt(max(0.0, r_eff * r_eff - (wx - fx) ** 2))
            if z_corner > wz:
                wz = z_corner
                corner_touch = (fx, z_lo, 0)

    # 优先报告当前上踏面接触（若车轮压在当前踏面上）
    if corner_touch is not None:
        cx, cz, asc_face_idx = corner_touch
        dist = math.hypot(wx - cx, wz - cz)
        comp = max(0.0, radius - dist)
        nz = (wz - cz) / dist if dist > 1e-12 else 1.0
        cn = 180.0
        cup = max(0.0, cn * nz)
        ss = float(asc_face_idx) if (set_support_step and asc_face_idx > 0) else 0.0
        ts = cup if ss > 0.0 else 0.0
    else:
        cx = wx
        cz = z_tread
        comp = max(0.0, radius - (wz - z_tread))
        cn = 200.0
        cup = 200.0
        # V13Planar.WheelTerrain 仅对上行踏面报 supportStep = face_index，下行/平地恒报 0
        is_ascent_tread = tread_idx > 0 and levels[tread_idx] > levels[tread_idx - 1] + 1e-9
        ss = float(tread_idx) if (set_support_step and is_ascent_tread) else 0.0
        ts = cup if ss > 0.0 else 0.0

    return {
        "x": wx,
        "z": wz,
        "compression": comp,
        "compressionRatio": comp / radius,
        "centerIntrusion": 0.0,
        "contactX": cx,
        "contactZ": cz,
        "contactUp": cup,
        "contactNormal": cn,
        "supportStep": ss,
        "topSupport": ts,
    }


def build_multibody_fixture(
    *,
    terrain_type: str,
    faces: list[float],
    levels: list[float],
    wheels: list[dict],
    mechanisms: list[dict] | None = None,
    stop_time_s: float = 20.0,
    dt: float = 0.1,
    x_start: float = 0.0,
    x_end: float = 6.0,
    extra_params: dict | None = None,
    mech_profiles: dict | None = None,
    wheel_torque_fn=None,
    set_support_step: bool = True,
) -> tuple[dict, list[dict[str, float]]]:
    """构造完整的 confirmed_multibody_v1 清单与物理守恒轨迹行。"""
    mechanisms = mechanisms or []
    mech_profiles = mech_profiles or {}
    params: dict[str, float | int] = {
        "chassisMass": 36.0,
        "chassisPitchInertia": 2.1,
        "nFaces": len(faces),
        "terrainStartZ": levels[0],
        "terrainEndZ": levels[-1],
        "terrainPeakZ": max(levels),
    }
    if extra_params:
        params.update(extra_params)

    wheel_specs = []
    for w in wheels:
        wid = w["id"]
        driven = bool(w.get("driven", True))
        params[f"{wid}_dx"] = float(w.get("dx", 0.0))
        params[f"{wid}_dz"] = float(w.get("dz", -0.1))
        params[f"{wid}_radius"] = float(w["radius"])
        tlim_param = None
        if driven and w.get("torque_limit") is not None:
            tlim_param = f"{wid}_torqueLimit"
            params[tlim_param] = float(w["torque_limit"])
        wheel_specs.append({
            "id": wid,
            "name": w.get("name", wid),
            "mount": w.get("mount", "chassis"),
            "driven": driven,
            "dx": float(w.get("dx", 0.0)),
            "dz": float(w.get("dz", -0.1)),
            "radius": float(w["radius"]),
            "wheelMass": float(w.get("wheelMass", 1.0)),
            "wheelInertia": float(w.get("wheelInertia", 0.01)),
            "torque_limit_param": tlim_param,
            "cmd_var": f"{wid}_cmdTorque" if driven else None,
        })

    mech_specs = []
    for m in mechanisms:
        mid = m["id"]
        m_type = m["type"]
        params[f"{mid}_dx"] = float(m.get("dx", 0.0))
        params[f"{mid}_dz"] = float(m.get("dz", 0.0))
        if m_type == "直线伸缩":
            params[f"{mid}_sMin"] = float(m.get("sMin", 0.0))
            params[f"{mid}_sMax"] = float(m.get("sMax", 0.12))
            params[f"{mid}_maxForce"] = float(m.get("maxForce", 300.0))
            params[f"{mid}_maxSpeed"] = float(m.get("maxSpeed", 0.15))
        else:
            params[f"{mid}_phiMinDeg"] = float(m.get("phiMinDeg", -30.0))
            params[f"{mid}_phiMaxDeg"] = float(m.get("phiMaxDeg", 45.0))
            params[f"{mid}_maxTorque"] = float(m.get("maxTorque", 40.0))
            params[f"{mid}_maxOmega"] = float(m.get("maxOmega", 1.5))
        mech_specs.append({
            "id": mid,
            "name": m.get("name", mid),
            "type": m_type,
            "mount": m.get("mount", "chassis"),
            "control_mode": m.get("control_mode", "位置伺服"),
            "use_direct": m.get("control_mode") == "直驱",
            "strategy": m.get("strategy", ""),
            "dx": float(m.get("dx", 0.0)),
            "dz": float(m.get("dz", 0.0)),
        })

    outputs = [*mb_map.BODY_OUTPUTS, *mb_map.LEDGER_OUTPUTS, *mb_map.REDLINE_OUTPUTS]
    for w in wheel_specs:
        outputs.extend(f"{w['id']}_{s}" for s in mb_map.WHEEL_OUTPUT_SUFFIXES)
    for m in mech_specs:
        sufs = mb_map.PRISMATIC_OUTPUT_SUFFIXES if m["type"] == "直线伸缩" else mb_map.REVOLUTE_OUTPUT_SUFFIXES
        outputs.extend(f"{m['id']}_{s}" for s in sufs)

    intervals = int(round(stop_time_s / dt))
    manifest = {
        "mapping_schema": "confirmed_multibody_v1",
        "parameters": params,
        "outputs": outputs,
        "optional_outputs": [],
        "stop_time_s": stop_time_s,
        "output_interval_s": dt,
        "intervals": intervals,
        "tolerance": 1e-5,
        "max_step_s": 0.002,
        "terrain_arrays": {
            "terrain_type": terrain_type,
            "nFaces": len(faces),
            "faces": list(faces),
            "levels": list(levels),
        },
        "multibody_spec": {
            "chassis": {"mass": 36.0, "totalVehicleMass": 40.0, "pitchInertia": 2.1},
            "wheels": wheel_specs,
            "mechanisms": mech_specs,
            "terrain": {
                "terrain_type": terrain_type,
                "nFaces": len(faces),
                "faces": list(faces),
                "levels": list(levels),
            },
        },
        "component_manifest": {"library_kind": "v13_multibody"},
    }

    vx_const = (x_end - x_start) / stop_time_s if stop_time_s > 0 else 0.0
    rows: list[dict[str, float]] = []
    for step_idx in range(intervals + 1):
        t = round(step_idx * dt, 10)
        frac = t / stop_time_s if stop_time_s > 0 else 0.0
        xb = x_start + (x_end - x_start) * frac
        zb = _terrain_height(xb, faces, levels) + 0.22
        row: dict[str, float] = {
            "time": t,
            "xBody": xb,
            "zBody": zb,
            "pitch": 0.05 * math.sin(0.5 * t),
            "vx": vx_const,
            "vz": 0.0,
            "pitchRate": 0.025 * math.cos(0.5 * t),
            "mechanicalEnergy": 100.0 + 10.0 * t,
            "driveWork": 12.0 * t,
            "dissipatedEnergy": 2.0 * t,
            "energyResidual": 0.0,
            "energyResidualRatio": 0.0,
            "maxCenterIntrusion": 0.0,
            "maxCompressionRatio": 0.0,
            "maxStopPenetration": 0.0,
        }

        max_comp_ratio = 0.0
        for w in wheels:
            wid = w["id"]
            world_dx = float(w.get("world_dx", w.get("dx", 0.0)))
            wx = xb + world_dx
            wk = _wheel_kinematics_on_polyline(
                wx, float(w["radius"]), faces, levels, set_support_step=set_support_step
            )
            max_comp_ratio = max(max_comp_ratio, wk["compressionRatio"])
            driven = bool(w.get("driven", True))
            if wheel_torque_fn is not None:
                tau = float(wheel_torque_fn(wid, t, driven, w.get("torque_limit")))
            elif driven:
                tlim = float(w.get("torque_limit") or 20.0)
                tau = 0.5 * tlim
            else:
                tau = 0.0
            row.update({
                f"{wid}_x": wk["x"],
                f"{wid}_z": wk["z"],
                f"{wid}_vx": vx_const,
                f"{wid}_omegaCW": vx_const / float(w["radius"]),
                f"{wid}_relOmega": vx_const / float(w["radius"]),
                f"{wid}_supportStep": wk["supportStep"],
                f"{wid}_topSupport": wk["topSupport"],
                f"{wid}_contactX": wk["contactX"],
                f"{wid}_contactZ": wk["contactZ"],
                f"{wid}_contactUp": wk["contactUp"],
                f"{wid}_contactNormal": wk["contactNormal"],
                f"{wid}_compression": wk["compression"],
                f"{wid}_compressionRatio": wk["compressionRatio"],
                f"{wid}_centerIntrusion": wk["centerIntrusion"],
                f"{wid}_driveTorque": tau,
            })

        max_stop = 0.0
        for m in mechanisms:
            mid = m["id"]
            prof = mech_profiles.get(mid)
            if m["type"] == "直线伸缩":
                vals = prof(t) if callable(prof) else {"s": 0.05, "v": 0.01, "fDrive": 50.0, "stopPenetration": 0.0}
                row[f"{mid}_s"] = float(vals["s"])
                row[f"{mid}_v"] = float(vals["v"])
                row[f"{mid}_fDrive"] = float(vals["fDrive"])
                row[f"{mid}_stopPenetration"] = float(vals["stopPenetration"])
                max_stop = max(max_stop, float(vals["stopPenetration"]))
            else:
                vals = prof(t) if callable(prof) else {"phiDeg": 10.0, "w": 0.2, "tauDrive": 10.0, "stopTipPenetration": 0.0}
                row[f"{mid}_phiDeg"] = float(vals["phiDeg"])
                row[f"{mid}_w"] = float(vals["w"])
                row[f"{mid}_tauDrive"] = float(vals["tauDrive"])
                row[f"{mid}_stopTipPenetration"] = float(vals["stopTipPenetration"])
                max_stop = max(max_stop, float(vals["stopTipPenetration"]))

        row["maxCompressionRatio"] = max_comp_ratio
        row["maxStopPenetration"] = max_stop
        rows.append(row)

    return manifest, rows


class MultibodyPositiveTests(TestCase):
    def test_pure_ascent_four_wheels_completes_in_front_to_rear_order(self):
        wheels = [
            {"id": "w4", "name": "末主轮", "mount": "chassis", "driven": True, "dx": -0.45, "radius": 0.10, "torque_limit": 30.0},
            {"id": "w2", "name": "前中轮", "mount": "chassis", "driven": True, "dx": 0.15, "radius": 0.10, "torque_limit": 30.0},
            {"id": "w1", "name": "最前轮", "mount": "chassis", "driven": True, "dx": 0.45, "radius": 0.10, "torque_limit": 30.0},
            {"id": "w3", "name": "后中轮", "mount": "chassis", "driven": True, "dx": -0.15, "radius": 0.10, "torque_limit": 30.0},
        ]
        faces = [1.0, 1.35, 1.70, 2.05]
        levels = [0.0, 0.12, 0.24, 0.36, 0.48]
        manifest, rows = build_multibody_fixture(
            terrain_type="纯上", faces=faces, levels=levels, wheels=wheels,
            stop_time_s=15.0, dt=0.1, x_start=0.2, x_end=3.2,
        )
        report = trajectory.interpret(rows, manifest, [])
        self.assertEqual(report["analysis_status"], "PASS")
        self.assertEqual(report["analysis_mode"], "multibody")
        self.assertEqual(report["task"]["conclusion"], "完成")
        self.assertEqual(report["wheels"]["order_front_to_rear"], ["w1", "w2", "w3", "w4"])
        self.assertEqual(report["wheels"]["main_wheel_ids"], ["w1", "w2", "w3", "w4"])
        self.assertEqual(report["wheels"]["auxiliary_wheel_ids"], [])
        self.assertTrue(report["events"]["ascent"]["applicable"])
        self.assertTrue(report["events"]["ascent"]["completed"])
        self.assertEqual(report["events"]["ascent"]["passed_count"], 4)
        self.assertEqual(report["events"]["ascent"]["last_confirmed_step"], 4)
        self.assertIsNone(report["events"]["ascent"]["steps"][-1]["tread_end_x_m"])
        self.assertFalse(report["events"]["descent"]["applicable"])
        self.assertIsNone(report["events"]["descent"]["completed"])
        self.assertTrue(report["events"]["task_events_met"])
        self.assertFalse(report["events"]["tip_over"]["occurred"])
        # 严格 JSON 可序列化（allow_nan=False）
        json.dumps(report, ensure_ascii=False, allow_nan=False)

    def test_pure_descent_platform_zero_supportStep_and_passive_nose_wheel(self):
        wheels = [
            {"id": "rear", "name": "后主轮组", "mount": "chassis", "driven": True, "dx": -0.26, "radius": 0.12, "torque_limit": 35.0},
            {"id": "front", "name": "前主轮组", "mount": "chassis", "driven": True, "dx": 0.18, "radius": 0.12, "torque_limit": 35.0},
            {"id": "nose", "name": "前置从动防倾轮", "mount": "chassis", "driven": False, "dx": 0.40, "radius": 0.08},
        ]
        faces = [1.0, 1.28, 1.56, 1.84, 2.12]
        levels = [0.60, 0.48, 0.36, 0.24, 0.12, 0.0]
        manifest, rows = build_multibody_fixture(
            terrain_type="纯下", faces=faces, levels=levels, wheels=wheels,
            stop_time_s=15.0, dt=0.1, x_start=0.3, x_end=3.2,
            set_support_step=False,
        )
        # 验证全部行的 supportStep 恒为 0（模拟 V13Planar.WheelTerrain 下行实况）
        self.assertTrue(all(r["front_supportStep"] == 0.0 and r["rear_supportStep"] == 0.0 for r in rows))

        report = trajectory.interpret(rows, manifest, [])
        self.assertEqual(report["analysis_status"], "PASS")
        self.assertEqual(report["task"]["conclusion"], "完成")
        self.assertEqual(report["wheels"]["main_wheel_ids"], ["front", "rear"])
        self.assertEqual(report["wheels"]["auxiliary_wheel_ids"], ["nose"])
        self.assertFalse(report["events"]["ascent"]["applicable"])
        descent = report["events"]["descent"]
        self.assertTrue(descent["applicable"])
        self.assertTrue(descent["completed"])
        self.assertTrue(descent["facing_and_in_order"])
        self.assertTrue(descent["entered_after_up_exit"])
        self.assertTrue(descent["departed_after_entry"])
        self.assertEqual(descent["passed_count"], 5)
        self.assertEqual(descent["last_confirmed_step"], 5)
        self.assertEqual(report["wheels"]["by_id"]["nose"]["torque_limit_Nm"], 0.0)
        self.assertEqual(report["wheels"]["by_id"]["nose"]["max_abs_torque_Nm"], 0.0)
        self.assertEqual(report["mechanisms"]["status"], "无活动机构")

        # 纯下楼工况仅传 --step 3 自动定位下行第 3 级
        ans = trajectory.follow_up(report, "全程", 3)
        self.assertIn("descent_step", ans)
        self.assertEqual(ans["descent_step"]["step"], 3)
        self.assertTrue(ans["descent_step"]["passed"])
        self.assertAlmostEqual(ans["descent_step"]["z_low_m"], 0.24)

    def test_bidirectional_telescopic_nose_stop_buffer_and_full_load_saturation(self):
        wheels = [
            {"id": "rear", "name": "后主轮组", "mount": "chassis", "driven": True, "dx": -0.26, "radius": 0.12, "torque_limit": 35.0},
            {"id": "front", "name": "前主轮组", "mount": "chassis", "driven": True, "dx": 0.16, "radius": 0.12, "torque_limit": 35.0},
            {"id": "nose", "name": "伸缩鼻轮组", "mount": "noseSlider", "driven": True, "dx": 0.0, "world_dx": 0.40, "radius": 0.07, "torque_limit": 12.0},
        ]
        mechs = [
            {"id": "noseSlider", "name": "前鼻轮直线伸缩杆", "type": "直线伸缩", "mount": "chassis",
             "control_mode": "位置伺服", "dx": 0.40, "dz": -0.02, "sMin": 0.0, "sMax": 0.12, "maxForce": 300.0, "maxSpeed": 0.15},
        ]
        faces = [1.0, 1.28, 1.56, 1.84, 2.12, 3.32, 3.60, 3.88, 4.16, 4.44]
        levels = [0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.4, 0.3, 0.2, 0.1, 0.0]

        def slider_profile(t: float) -> dict[str, float]:
            # 两段限位触碰（最大 0.53 mm <= 2.0 mm）+ 一段 100% 额定满负荷推力（300 N，4 s）
            if 1.0 <= t <= 2.0:
                stop_p = 5.3e-4
                f_drv = 300.0
            elif 10.0 <= t <= 11.0:
                stop_p = 3.0e-4
                f_drv = -300.0
            elif 5.0 <= t <= 7.0:
                stop_p = 0.0
                f_drv = 298.0  # >= 99% of 300 N
            else:
                stop_p = 0.0
                f_drv = 60.0
            s_val = 0.11 if 2.0 <= t <= 16.0 else 0.0
            return {"s": s_val, "v": 0.12 if 1.0 <= t <= 3.0 else 0.0, "fDrive": f_drv, "stopPenetration": stop_p}

        manifest, rows = build_multibody_fixture(
            terrain_type="双向对称", faces=faces, levels=levels, wheels=wheels, mechanisms=mechs,
            stop_time_s=20.0, dt=0.1, x_start=0.2, x_end=5.4,
            mech_profiles={"noseSlider": slider_profile},
        )
        # 让伸缩鼻轮上行第 2 级缺失支撑（验证辅助轮不作为单级必踩门禁，但整车仍须全轮过出口）
        for r in rows:
            if 1.15 <= r["nose_x"] <= 1.65:
                r["nose_contactUp"] = 0.0
                r["nose_contactNormal"] = 0.0

        report = trajectory.interpret(rows, manifest, [])
        self.assertEqual(report["analysis_status"], "PASS")
        self.assertEqual(report["task"]["conclusion"], "完成")
        self.assertEqual(report["events"]["ascent"]["passed_count"], 5)
        self.assertEqual(report["events"]["descent"]["passed_count"], 5)
        self.assertEqual(report["wheels"]["main_wheel_ids"], ["front", "rear"])
        self.assertEqual(report["wheels"]["auxiliary_wheel_ids"], ["nose"])
        # 辅助轮上行第 2 级虽未踩实，但主轮全部通过，整车通过
        self.assertNotEqual(report["events"]["ascent"]["steps"][1]["wheels"]["nose"]["status"], "通过")
        self.assertTrue(report["events"]["ascent"]["steps"][1]["passed"])

        m_stat = report["mechanisms"]["by_id"]["noseSlider"]
        self.assertTrue(m_stat["hard_stop"]["within_buffer"])
        self.assertEqual(m_stat["hard_stop"]["contact_count"], 2)
        self.assertAlmostEqual(m_stat["hard_stop"]["max_penetration_mm"], 0.53, places=4)
        self.assertGreater(m_stat["hard_stop"]["contact_duration_s"], 1.5)
        self.assertAlmostEqual(m_stat["effort"]["max_abs"], 300.0)
        self.assertAlmostEqual(m_stat["effort"]["utilization_ratio"], 1.0)
        self.assertGreater(m_stat["effort"]["saturation_duration_s"], 3.5)
        self.assertGreater(m_stat["effort"]["saturation_ratio"], 0.15)
        self.assertEqual(report["credibility"]["height_difference_m"]["pair"], "nose - front")

    def test_revolute_plus_prismatic_series_mechanisms(self):
        wheels = [
            {"id": "rear", "name": "后主轮", "mount": "chassis", "driven": True, "dx": -0.25, "radius": 0.12, "torque_limit": 35.0},
            {"id": "front", "name": "前主轮", "mount": "chassis", "driven": True, "dx": 0.18, "radius": 0.12, "torque_limit": 35.0},
            {"id": "tipWheel", "name": "末端摆臂伸缩轮", "mount": "tipSlider", "driven": True, "dx": 0.0, "world_dx": 0.45, "radius": 0.07, "torque_limit": 10.0},
        ]
        mechs = [
            {"id": "frontArm", "name": "前摆臂", "type": "转动摆臂", "mount": "chassis",
             "control_mode": "位置伺服", "dx": 0.20, "dz": 0.0, "phiMinDeg": -30.0, "phiMaxDeg": 45.0, "maxTorque": 40.0, "maxOmega": 1.5},
            {"id": "tipSlider", "name": "摆臂末端伸缩杆", "type": "直线伸缩", "mount": "frontArm",
             "control_mode": "直驱", "dx": 0.0, "dz": 0.0, "sMin": 0.0, "sMax": 0.10, "maxForce": 200.0, "maxSpeed": 0.2},
        ]
        faces = [1.0, 1.32, 1.64]
        levels = [0.0, 0.12, 0.24, 0.36]

        def arm_prof(t: float) -> dict[str, float]:
            return {
                "phiDeg": -15.0 + 3.0 * t,
                "w": 0.8 if t < 5.0 else 0.1,
                "tauDrive": 40.0 if 2.0 <= t <= 4.0 else 15.0,
                "stopTipPenetration": 1.2e-3 if 9.0 <= t <= 9.5 else 0.0,
            }

        def slider_prof(t: float) -> dict[str, float]:
            return {
                "s": 0.08 if t > 3.0 else 0.02,
                "v": 0.05,
                "fDrive": 150.0,
                "stopPenetration": 0.4e-3 if 3.0 <= t <= 3.5 else 0.0,
            }

        manifest, rows = build_multibody_fixture(
            terrain_type="纯上", faces=faces, levels=levels, wheels=wheels, mechanisms=mechs,
            stop_time_s=12.0, dt=0.1, x_start=0.2, x_end=2.6,
            mech_profiles={"frontArm": arm_prof, "tipSlider": slider_prof},
        )
        report = trajectory.interpret(rows, manifest, [])
        self.assertEqual(report["analysis_status"], "PASS")
        self.assertEqual(report["task"]["conclusion"], "完成")
        self.assertEqual(report["mechanisms"]["count"], 2)
        self.assertEqual(report["mechanisms"]["ids"], ["frontArm", "tipSlider"])
        arm = report["mechanisms"]["by_id"]["frontArm"]
        self.assertEqual(arm["type"], "转动摆臂")
        self.assertEqual(arm["effort"]["quantity"], "tauDrive")
        self.assertEqual(arm["effort"]["unit"], "N·m")
        self.assertAlmostEqual(arm["effort"]["utilization_ratio"], 1.0)
        self.assertTrue(arm["hard_stop"]["within_buffer"])
        self.assertAlmostEqual(arm["hard_stop"]["max_penetration_mm"], 1.2, places=4)
        self.assertEqual(arm["hard_stop"]["contact_count"], 1)
        self.assertAlmostEqual(arm["angle_deg"]["min"], -15.0)
        self.assertAlmostEqual(arm["angle_deg"]["max"], 21.0)
        self.assertAlmostEqual(arm["angular_speed_rad_s"]["limit"], 1.5)
        self.assertTrue(arm["angular_speed_rad_s"]["limit_active"])

        slider = report["mechanisms"]["by_id"]["tipSlider"]
        self.assertEqual(slider["mount"], "frontArm")
        self.assertEqual(slider["type"], "直线伸缩")
        self.assertTrue(slider["use_direct"])
        self.assertIsNone(slider["speed_m_s"]["limit"])
        self.assertFalse(slider["speed_m_s"]["limit_active"])
        self.assertAlmostEqual(slider["hard_stop"]["max_penetration_mm"], 0.4, places=4)
        self.assertAlmostEqual(report["credibility"]["max_stop_penetration_mm"], 1.2, places=4)
        brief_txt = mb_traj.format_trajectory_brief(trajectory.follow_up(report, "活动机构", None), topic="活动机构")
        self.assertIn("峰值速度 0.050 m/s（直驱无限速）", brief_txt)
        self.assertIn("峰值角速 0.800/1.500 rad/s", brief_txt)

    def test_custom_variable_step_polyline_and_flat_ground_and_main_fallbacks(self):
        wheels = [
            {"id": "front", "name": "前轮", "mount": "chassis", "driven": True, "dx": 0.20, "radius": 0.10, "torque_limit": 30.0},
            {"id": "rear", "name": "后轮", "mount": "chassis", "driven": True, "dx": -0.20, "radius": 0.10, "torque_limit": 30.0},
        ]
        # 自定义变阶折线（非均匀阶高与非均匀踏深）
        faces = [1.0, 1.24, 1.56, 2.50, 2.76]
        levels = [0.0, 0.10, 0.24, 0.32, 0.18, 0.0]
        manifest, rows = build_multibody_fixture(
            terrain_type="自定义折线", faces=faces, levels=levels, wheels=wheels,
            stop_time_s=15.0, dt=0.1, x_start=0.2, x_end=3.6,
        )
        report = trajectory.interpret(rows, manifest, [])
        self.assertEqual(report["analysis_status"], "PASS")
        self.assertEqual(report["task"]["conclusion"], "完成")
        self.assertEqual(report["events"]["ascent"]["count"], 3)
        self.assertAlmostEqual(report["events"]["ascent"]["steps"][1]["rise_m"], 0.14)
        self.assertEqual(report["events"]["descent"]["count"], 2)
        self.assertAlmostEqual(report["events"]["descent"]["steps"][0]["drop_m"], 0.14)
        self.assertAlmostEqual(report["events"]["descent"]["steps"][1]["drop_m"], 0.18)

        # 平地兜底（nFaces == 0）
        flat_manifest, flat_rows = build_multibody_fixture(
            terrain_type="平地", faces=[], levels=[0.0], wheels=wheels,
            stop_time_s=10.0, dt=0.1, x_start=0.0, x_end=3.0,
        )
        flat_report = trajectory.interpret(flat_rows, flat_manifest, [])
        self.assertEqual(flat_report["analysis_status"], "PASS")
        self.assertEqual(flat_report["task"]["conclusion"], "平地运行完成")
        self.assertFalse(flat_report["events"]["ascent"]["applicable"])
        self.assertFalse(flat_report["events"]["descent"]["applicable"])

        # 全部机构挂接退化为全部轮组主轮
        arm_mechs = [
            {"id": "armF", "name": "前摆臂", "type": "转动摆臂", "mount": "chassis", "dx": 0.2, "maxTorque": 30.0, "maxOmega": 2.0},
            {"id": "armR", "name": "后摆臂", "type": "转动摆臂", "mount": "chassis", "dx": -0.2, "maxTorque": 30.0, "maxOmega": 2.0},
        ]
        arm_wheels = [
            {"id": "wf", "name": "前臂轮", "mount": "armF", "driven": True, "dx": 0.0, "world_dx": 0.25, "radius": 0.10, "torque_limit": 25.0},
            {"id": "wr", "name": "后臂轮", "mount": "armR", "driven": True, "dx": 0.0, "world_dx": -0.25, "radius": 0.10, "torque_limit": 25.0},
        ]
        am_manifest, am_rows = build_multibody_fixture(
            terrain_type="纯上", faces=[1.0, 1.35], levels=[0.0, 0.10, 0.20],
            wheels=arm_wheels, mechanisms=arm_mechs, stop_time_s=10.0, dt=0.1, x_start=0.2, x_end=2.2,
        )
        am_report = trajectory.interpret(am_rows, am_manifest, [])
        self.assertEqual(am_report["wheels"]["main_selection_rule"], "all_wheels_mechanism_mounted_fallback")
        self.assertEqual(am_report["wheels"]["main_wheel_ids"], ["wf", "wr"])
        self.assertEqual(am_report["task"]["conclusion"], "完成")

        # 车架直挂全为从动轮时退化为全部车架轮
        passive_chassis_wheels = [
            {"id": "cf", "name": "车架前从动", "mount": "chassis", "driven": False, "dx": 0.22, "radius": 0.10},
            {"id": "cr", "name": "车架后从动", "mount": "chassis", "driven": False, "dx": -0.22, "radius": 0.10},
            {"id": "aux", "name": "臂载驱动轮", "mount": "armF", "driven": True, "dx": 0.0, "world_dx": 0.40, "radius": 0.08, "torque_limit": 20.0},
        ]
        pc_mechs = [
            {"id": "armF", "name": "前摆臂", "type": "转动摆臂", "mount": "chassis", "dx": 0.30, "maxTorque": 30.0, "maxOmega": 2.0},
        ]
        pc_manifest, pc_rows = build_multibody_fixture(
            terrain_type="纯上", faces=[1.0, 1.35], levels=[0.0, 0.10, 0.20],
            wheels=passive_chassis_wheels, mechanisms=pc_mechs, stop_time_s=10.0, dt=0.1, x_start=0.2, x_end=2.2,
        )
        pc_report = trajectory.interpret(pc_rows, pc_manifest, [])
        self.assertEqual(pc_report["wheels"]["main_selection_rule"], "chassis_all_passive_fallback")
        self.assertEqual(pc_report["wheels"]["main_wheel_ids"], ["cf", "cr"])
        self.assertEqual(pc_report["wheels"]["auxiliary_wheel_ids"], ["aux"])
        self.assertEqual(pc_report["task"]["conclusion"], "完成")

    def test_in_progress_and_terminal_stall_distinction(self):
        wheels = [
            {"id": "front", "name": "前轮", "mount": "chassis", "driven": True, "dx": 0.20, "radius": 0.10, "torque_limit": 30.0},
            {"id": "rear", "name": "后轮", "mount": "chassis", "driven": True, "dx": -0.20, "radius": 0.10, "torque_limit": 30.0},
        ]
        faces = [1.0, 1.35, 1.70, 2.05]
        levels = [0.0, 0.10, 0.20, 0.30, 0.40]

        # 末 5s 仍在正向推进且未达出口 -> "仍在推进"
        manifest, prog_rows = build_multibody_fixture(
            terrain_type="纯上", faces=faces, levels=levels, wheels=wheels,
            stop_time_s=12.0, dt=0.1, x_start=0.2, x_end=1.6,
        )
        prog_report = trajectory.interpret(prog_rows, manifest, [])
        self.assertEqual(prog_report["analysis_status"], "PASS")
        self.assertEqual(prog_report["task"]["conclusion"], "仍在推进")

        # 末段停滞 6s -> "观察期内未完成" 并记录 observed_terminal_stall_s
        stall_rows = [dict(r) for r in prog_rows]
        freeze_row = dict(stall_rows[60])
        for i in range(61, len(stall_rows)):
            t_i = stall_rows[i]["time"]
            e_m, w_d, d_e = stall_rows[i]["mechanicalEnergy"], stall_rows[i]["driveWork"], stall_rows[i]["dissipatedEnergy"]
            stall_rows[i] = dict(freeze_row)
            stall_rows[i]["time"] = t_i
            stall_rows[i]["vx"] = 0.0
            stall_rows[i]["mechanicalEnergy"] = e_m
            stall_rows[i]["driveWork"] = w_d
            stall_rows[i]["dissipatedEnergy"] = d_e
        stall_report = trajectory.interpret(stall_rows, manifest, [])
        self.assertEqual(stall_report["analysis_status"], "PASS")
        self.assertEqual(stall_report["task"]["conclusion"], "观察期内未完成")
        self.assertGreaterEqual(stall_report["task"]["observed_terminal_stall_s"], 5.9)


class MultibodyNegativeHardGateTests(TestCase):
    def _base_bidirectional(self):
        wheels = [
            {"id": "rear", "name": "后主轮", "mount": "chassis", "driven": True, "dx": -0.25, "radius": 0.12, "torque_limit": 35.0},
            {"id": "front", "name": "前主轮", "mount": "chassis", "driven": True, "dx": 0.18, "radius": 0.12, "torque_limit": 35.0},
            {"id": "nose", "name": "从动鼻轮", "mount": "noseSlider", "driven": False, "dx": 0.0, "world_dx": 0.40, "radius": 0.08},
        ]
        mechs = [
            {"id": "noseSlider", "name": "鼻轮伸缩杆", "type": "直线伸缩", "mount": "chassis",
             "control_mode": "位置伺服", "dx": 0.40, "sMin": 0.0, "sMax": 0.12, "maxForce": 300.0, "maxSpeed": 0.15},
        ]
        faces = [1.0, 1.32, 2.40, 2.72]
        levels = [0.0, 0.10, 0.20, 0.10, 0.0]
        return build_multibody_fixture(
            terrain_type="双向对称", faces=faces, levels=levels, wheels=wheels, mechanisms=mechs,
            stop_time_s=15.0, dt=0.1, x_start=0.2, x_end=3.6,
        )

    def test_stop_penetration_above_2mm_fails_credibility(self):
        manifest, rows = self._base_bidirectional()
        rows[30]["noseSlider_stopPenetration"] = 2.5e-3  # 2.5 mm > 2.0 mm
        report = trajectory.interpret(rows, manifest, [])
        self.assertEqual(report["analysis_status"], "EVIDENCE_INSUFFICIENT")
        self.assertEqual(report["task"]["conclusion"], "证据不足")
        self.assertEqual(report["credibility"]["status"], "证据不足")
        self.assertFalse(report["mechanisms"]["by_id"]["noseSlider"]["hard_stop"]["within_buffer"])
        self.assertTrue(any("2.0 mm" in p for p in report["credibility"]["problems"]))

    def test_actuator_effort_limit_exceeded_fails_credibility(self):
        manifest, rows = self._base_bidirectional()
        rows[40]["noseSlider_fDrive"] = -301.0  # > 300 N
        report = trajectory.interpret(rows, manifest, [])
        self.assertEqual(report["analysis_status"], "EVIDENCE_INSUFFICIENT")
        self.assertEqual(report["task"]["conclusion"], "证据不足")
        self.assertTrue(any("执行器出力超限" in p for p in report["credibility"]["problems"]))

    def test_passive_wheel_nonzero_torque_and_driven_over_torque_fail_credibility(self):
        manifest, rows = self._base_bidirectional()
        rows[20]["nose_driveTorque"] = 0.005  # 从动轮非零扭矩
        report = trajectory.interpret(rows, manifest, [])
        self.assertEqual(report["analysis_status"], "EVIDENCE_INSUFFICIENT")
        self.assertEqual(report["task"]["conclusion"], "证据不足")
        self.assertTrue(any("从动轮" in p for p in report["credibility"]["problems"]))

        manifest2, rows2 = self._base_bidirectional()
        rows2[20]["front_driveTorque"] = 36.0  # > 35 N·m
        report2 = trajectory.interpret(rows2, manifest2, [])
        self.assertEqual(report2["analysis_status"], "EVIDENCE_INSUFFICIENT")
        self.assertTrue(any("主动轮" in p and "超限" in p for p in report2["credibility"]["problems"]))

    def test_energy_residual_and_dissipation_decrease_fail_credibility(self):
        manifest, rows = self._base_bidirectional()
        rows[50]["mechanicalEnergy"] += 25.0
        report = trajectory.interpret(rows, manifest, [])
        self.assertEqual(report["analysis_status"], "EVIDENCE_INSUFFICIENT")
        self.assertEqual(report["task"]["conclusion"], "证据不足")
        self.assertTrue(any("能量残差" in p for p in report["credibility"]["problems"]))

        manifest2, rows2 = self._base_bidirectional()
        # 步间耗散下降超过 1e-6 J（即使仍大于初值 0）
        rows2[50]["dissipatedEnergy"] = rows2[49]["dissipatedEnergy"] - 0.01
        rows2[50]["driveWork"] = (
            rows2[50]["mechanicalEnergy"] - rows2[0]["mechanicalEnergy"] + rows2[50]["dissipatedEnergy"]
        )
        report2 = trajectory.interpret(rows2, manifest2, [])
        self.assertEqual(report2["analysis_status"], "EVIDENCE_INSUFFICIENT")
        self.assertTrue(any("耗散" in p for p in report2["credibility"]["problems"]))

    def test_flat_ground_unreported_intrusion_and_extreme_speed_fail_credibility(self):
        wheels = [
            {"id": "front", "name": "前轮", "mount": "chassis", "driven": True, "dx": 0.2, "radius": 0.1, "torque_limit": 30.0},
            {"id": "rear", "name": "后轮", "mount": "chassis", "driven": True, "dx": -0.2, "radius": 0.1, "torque_limit": 30.0},
        ]
        manifest, rows = build_multibody_fixture(
            terrain_type="平地", faces=[], levels=[0.0], wheels=wheels,
            stop_time_s=10.0, dt=0.1, x_start=0.0, x_end=2.0,
        )
        rows[50]["rear_z"] = -0.02  # 自报 centerIntrusion 仍为 0，独立平地几何应检出穿地
        report = trajectory.interpret(rows, manifest, [])
        self.assertEqual(report["analysis_status"], "EVIDENCE_INSUFFICIENT")
        self.assertAlmostEqual(
            report["credibility"]["terrain_geometry_by_wheel"]["rear"]["center_intrusion_m"]["value"], 0.02
        )

        manifest2, rows2 = build_multibody_fixture(
            terrain_type="平地", faces=[], levels=[0.0], wheels=wheels,
            stop_time_s=10.0, dt=0.1, x_start=0.0, x_end=2.0,
        )
        rows2[50]["vx"] = 60.0  # > 50 m/s
        report2 = trajectory.interpret(rows2, manifest2, [])
        self.assertEqual(report2["analysis_status"], "EVIDENCE_INSUFFICIENT")
        self.assertTrue(any("速度" in p for p in report2["credibility"]["problems"]))

        # 极端下坠（zBody < min(levels) - 10 m）与观察窗未覆盖均判证据不足
        manifest3, rows3 = build_multibody_fixture(
            terrain_type="平地", faces=[], levels=[0.0], wheels=wheels,
            stop_time_s=10.0, dt=0.1, x_start=0.0, x_end=2.0,
        )
        rows3[50]["zBody"] = -12.0
        report3 = trajectory.interpret(rows3, manifest3, [])
        self.assertEqual(report3["analysis_status"], "EVIDENCE_INSUFFICIENT")
        self.assertTrue(any("极端下坠" in p for p in report3["credibility"]["problems"]))

        manifest4, rows4 = build_multibody_fixture(
            terrain_type="平地", faces=[], levels=[0.0], wheels=wheels,
            stop_time_s=10.0, dt=0.1, x_start=0.0, x_end=2.0,
        )
        report4 = trajectory.interpret(rows4[:-5], manifest4, [])
        self.assertEqual(report4["analysis_status"], "EVIDENCE_INSUFFICIENT")
        self.assertFalse(report4["observation"]["window_covered"])
        self.assertEqual(report4["task"]["conclusion"], "证据不足")

    def test_revolute_stop_tip_penetration_and_torque_overlimit_fail_credibility(self):
        wheels = [
            {"id": "front", "name": "前轮", "mount": "chassis", "driven": True, "dx": 0.2, "radius": 0.1, "torque_limit": 30.0},
            {"id": "rear", "name": "后轮", "mount": "chassis", "driven": True, "dx": -0.2, "radius": 0.1, "torque_limit": 30.0},
        ]
        mechs = [
            {"id": "arm", "name": "摆臂", "type": "转动摆臂", "mount": "chassis",
             "dx": 0.2, "phiMinDeg": -30.0, "phiMaxDeg": 45.0, "maxTorque": 40.0, "maxOmega": 1.5},
        ]
        manifest, rows = build_multibody_fixture(
            terrain_type="平地", faces=[], levels=[0.0], wheels=wheels, mechanisms=mechs,
            stop_time_s=5.0, dt=0.1, x_start=0.0, x_end=1.0,
        )
        rows[20]["arm_stopTipPenetration"] = 2.2e-3  # 2.2 mm > 2.0 mm
        rows[25]["arm_tauDrive"] = -41.5             # > 40 N·m
        report = trajectory.interpret(rows, manifest, [])
        self.assertEqual(report["analysis_status"], "EVIDENCE_INSUFFICIENT")
        self.assertFalse(report["mechanisms"]["by_id"]["arm"]["hard_stop"]["within_buffer"])
        self.assertTrue(any("2.0 mm" in p for p in report["credibility"]["problems"]))
        self.assertTrue(any("执行器出力超限" in p for p in report["credibility"]["problems"]))

    def test_credible_tip_over_is_physical_failure_not_insufficient_evidence(self):
        manifest, rows = self._base_bidirectional()
        # 构造可信轨迹中的真实翻车（|pitch| >= 90°），但能量/接触/限位全部守恒可信
        rows[60]["pitch"] = math.radians(95.0)
        rows[61]["pitch"] = math.radians(102.0)
        report = trajectory.interpret(rows, manifest, [])
        self.assertEqual(report["analysis_status"], "PASS")
        self.assertEqual(report["credibility"]["status"], "通过")
        self.assertTrue(report["events"]["tip_over"]["occurred"])
        self.assertFalse(report["events"]["task_events_met"])
        self.assertAlmostEqual(report["events"]["tip_over"]["first_event"]["time_s"], rows[60]["time"])
        self.assertAlmostEqual(report["events"]["tip_over"]["max_abs_pitch_deg"], 102.0, places=3)
        self.assertEqual(report["task"]["conclusion"], "未完成（发生翻车）")

        # 平地工况发生真实翻车：同样必须 task_events_met=False 且判未完成（发生翻车）
        flat_wheels = [
            {"id": "front", "name": "前轮", "mount": "chassis", "driven": True, "dx": 0.2, "radius": 0.1, "torque_limit": 30.0},
            {"id": "rear", "name": "后轮", "mount": "chassis", "driven": True, "dx": -0.2, "radius": 0.1, "torque_limit": 30.0},
        ]
        flat_manifest, flat_rows = build_multibody_fixture(
            terrain_type="平地", faces=[], levels=[0.0], wheels=flat_wheels,
            stop_time_s=6.0, dt=0.1, x_start=0.0, x_end=1.5,
        )
        flat_rows[30]["pitch"] = math.radians(-92.0)
        flat_tip = trajectory.interpret(flat_rows, flat_manifest, [])
        self.assertEqual(flat_tip["analysis_status"], "PASS")
        self.assertEqual(flat_tip["credibility"]["status"], "通过")
        self.assertTrue(flat_tip["events"]["tip_over"]["occurred"])
        self.assertFalse(flat_tip["events"]["task_events_met"])
        self.assertEqual(flat_tip["task"]["conclusion"], "未完成（发生翻车）")

    def test_reverse_descent_and_missing_descent_support_and_aux_not_exited_are_rejected(self):
        # 1. 下楼入口主轮顺序异常（后主轮先于前主轮进入且 |pitch| < 90°，不触发翻车）
        manifest, rows = self._base_bidirectional()
        entry_idx = next(i for i, r in enumerate(rows) if r["front_x"] > 2.40)
        rows[entry_idx]["pitch"] = 0.0
        # 交换下楼入口时刻的前后轮位置，使后主轮先于前主轮进入下楼且 x_front < x_rear（|pitch| < 90°）
        rows[entry_idx]["front_x"], rows[entry_idx]["rear_x"] = rows[entry_idx]["rear_x"], rows[entry_idx]["front_x"]
        # 调整 front/rear 对应 z 避免触发几何穿入
        for wid in ("front", "rear"):
            wk = _wheel_kinematics_on_polyline(rows[entry_idx][f"{wid}_x"], 0.12, [1.0, 1.32, 2.40, 2.72], [0.0, 0.10, 0.20, 0.10, 0.0])
            rows[entry_idx][f"{wid}_z"] = wk["z"]
            rows[entry_idx][f"{wid}_compression"] = wk["compression"]
            rows[entry_idx][f"{wid}_compressionRatio"] = wk["compressionRatio"]
        report_rev = trajectory.interpret(rows, manifest, [])
        self.assertEqual(report_rev["analysis_status"], "PASS")
        self.assertFalse(report_rev["events"]["tip_over"]["occurred"])
        self.assertFalse(report_rev["events"]["descent"]["facing_and_in_order"])
        self.assertFalse(report_rev["events"]["descent"]["completed"])
        self.assertFalse(report_rev["events"]["task_events_met"])
        self.assertNotEqual(report_rev["task"]["conclusion"], "完成")

        # 2. 下行第 2 级漏踩实支撑（contactUp 置 0）
        manifest2, rows2 = self._base_bidirectional()
        for r in rows2:
            if r["front_x"] + 0.12 >= 2.72:
                r["front_contactUp"] = 0.0
                r["front_contactNormal"] = 0.0
        report_nosup = trajectory.interpret(rows2, manifest2, [])
        self.assertEqual(report_nosup["analysis_status"], "PASS")
        step2_front = report_nosup["events"]["descent"]["steps"][1]["wheels"]["front"]
        self.assertEqual(step2_front["status"], "通过窗口无实证竖向支撑")
        self.assertFalse(report_nosup["events"]["descent"]["steps"][1]["passed"])
        self.assertFalse(report_nosup["events"]["descent"]["completed"])
        self.assertNotEqual(report_nosup["task"]["conclusion"], "完成")

        # 3. 辅助轮未跨过底端出口线 -> 整车未驶离，不得判完成
        manifest3, rows3 = self._base_bidirectional()
        for r in rows3:
            if r["nose_x"] > 2.60:
                r["nose_x"] = 2.60
                wk = _wheel_kinematics_on_polyline(2.60, 0.08, [1.0, 1.32, 2.40, 2.72], [0.0, 0.10, 0.20, 0.10, 0.0])
                r["nose_z"] = wk["z"]
                r["nose_compression"] = wk["compression"]
                r["nose_compressionRatio"] = wk["compressionRatio"]
        report_aux = trajectory.interpret(rows3, manifest3, [])
        self.assertEqual(report_aux["analysis_status"], "PASS")
        self.assertIsNone(report_aux["events"]["descent"]["whole_vehicle_exit"])
        self.assertFalse(report_aux["events"]["descent"]["completed"])
        self.assertNotEqual(report_aux["task"]["conclusion"], "完成")


@dataclass
class CliArgs:
    command: str
    sources: Path
    attempt: int = 1
    readback: Path | None = None
    topic: str = "全程"
    step: int | None = None
    brief: bool = False
    as_json: bool = False


class MultibodyBoundCliAndReopenTests(TestCase):
    def _setup_bound_project(
        self,
        manifest: dict,
        rows: list[dict[str, float]],
        project_name: str = "多体判读单测",
        *,
        include_terrain_rb: bool = True,
        terrain_rb: object = ("DEFAULT",),
    ):
        temporary = TemporaryDirectory(dir=tools.ROOT)
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        root_patch = patch.object(tools, "ROOT", root)
        root_patch.start()
        self.addCleanup(root_patch.stop)

        project = root / "projects" / project_name
        sources = project / "双源码" / "装配-mb"
        sources.mkdir(parents=True)
        design = "b" * 64
        full_manifest = dict(manifest) | {"design_sha256": design, "model_name": "MultibodyFixture"}
        for name, ext in (("modelica", "mo"), ("sysml", "sysml")):
            body = f"// {name}".encode("utf-8")
            (sources / f"model.{ext}").write_bytes(body)
            full_manifest[f"{name}_sha256"] = sha256(body).hexdigest()

        def save(path: Path, payload: dict) -> str:
            path.parent.mkdir(parents=True, exist_ok=True)
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            path.write_bytes(raw)
            return sha256(raw).hexdigest()

        manifest_sha = save(sources / "manifest.json", full_manifest)
        mapping_sha = save(
            project / "生成条件" / design / "映射要求.json",
            {"parameters": full_manifest["parameters"], "mapping_schema": "confirmed_multibody_v1"},
        )
        source_key = sha256((manifest_sha + mapping_sha).encode("ascii")).hexdigest()
        save(
            project / "设计审阅" / f"确认-{design}" / "确认回执.json",
            {"设计SHA256": design, "项目": project.name, "输入记录": "1" * 64, "请求SHA256": "2" * 64, "原始回复SHA256": "3" * 64},
        )
        build_root = tools.build_root(project)
        csv_path = build_root / "simulate-01" / "run-01_res.csv"
        csv_path.parent.mkdir(parents=True)
        fieldnames = list(tools.result_names(full_manifest))
        with csv_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)
        csv_sha = tools.digest_file(csv_path)

        for name, dep in (("parse", None), ("compile", 1), ("simulate", 1)):
            directory = build_root / f"{name}-01"
            with tools.ledger(project, create=True) as conn:
                tools.claim(conn, name, 1, source_key, dict.fromkeys(tools.OPERATIONS.values(), 1), "e" * 64, dep)
            rec = {
                "operation": name, "status": "PASS", "attempt": 1, "dependency_attempt": dep,
                "evidence_dir": str(directory), "source_binding_sha256": source_key,
                "authority_sha256": "e" * 64, "transport": "MCP_STDIO", "design_sha256": design,
                "manifest_sha256": manifest_sha, "mapping_sha256": mapping_sha,
            }
            if name == "compile":
                rec.update(
                    compiled_parameter_readback={"status": "PASS"},
                    compiled_settings_readback={"status": "PASS"},
                )
                if include_terrain_rb:
                    rec["compiled_terrain_readback"] = (
                        {"status": "PASS"} if terrain_rb == ("DEFAULT",) else terrain_rb
                    )
            if name == "simulate":
                flag = f"-maxStepSize={full_manifest['max_step_s']:.16g}"
                rec.update(
                    csv_path=str(csv_path), csv_sha256=csv_sha, solver="dassl",
                    runtime_settings_pid=77, max_step_runtime_argument=flag,
                    process={"launched": True, "pid": 77, "command": ["mock", "-s=dassl", flag]},
                )
            save(directory / "tool-result.json", rec)
            tools.finish(project, name, 1, rec)

        rb_path = csv_path.parent / "readback-mb.json"
        save(
            rb_path,
            {
                "status": "PASS", "operation": "readback", "transport": "MCP_STDIO",
                "source_binding_sha256": source_key, "evidence_path": str(rb_path),
                "simulation_attempt": 1, "simulation_status": "PASS",
                "csv_path": str(csv_path), "csv_sha256": csv_sha,
                "finished_utc": "fixture", "output_grid": {"observed_points": full_manifest["intervals"] + 1},
            },
        )
        return project, sources, csv_path, build_root

    def _run(self, project: Path, sources: Path, cmd: str, **kwargs):
        with redirect_stdout(StringIO()) as out:
            code = trajectory.run_trajectory_command(CliArgs(cmd, sources, **kwargs), project)
        return code, out.getvalue()

    def test_cli_judge_all_7_topics_step_queries_brief_and_reopen_tamper_guard(self):
        wheels = [
            {"id": "rear", "name": "后主轮", "mount": "chassis", "driven": True, "dx": -0.25, "radius": 0.12, "torque_limit": 35.0},
            {"id": "front", "name": "前主轮", "mount": "chassis", "driven": True, "dx": 0.18, "radius": 0.12, "torque_limit": 35.0},
            {"id": "nose", "name": "伸缩鼻轮", "mount": "noseSlider", "driven": True, "dx": 0.0, "world_dx": 0.40, "radius": 0.07, "torque_limit": 12.0},
        ]
        mechs = [
            {"id": "noseSlider", "name": "鼻轮伸缩杆", "type": "直线伸缩", "mount": "chassis",
             "control_mode": "位置伺服", "dx": 0.40, "sMin": 0.0, "sMax": 0.12, "maxForce": 300.0, "maxSpeed": 0.15},
        ]
        faces = [1.0, 1.32, 1.64, 2.80, 3.12, 3.44]
        levels = [0.0, 0.10, 0.20, 0.30, 0.20, 0.10, 0.0]
        manifest, rows = build_multibody_fixture(
            terrain_type="双向对称", faces=faces, levels=levels, wheels=wheels, mechanisms=mechs,
            stop_time_s=15.0, dt=0.1, x_start=0.2, x_end=4.2,
        )
        project, sources, csv_path, build_root = self._setup_bound_project(manifest, rows)

        # 1. judge 默认 JSON 与 --brief 中文输出
        code, raw_json = self._run(project, sources, "judge")
        self.assertEqual(code, 0)
        judged = json.loads(raw_json)
        self.assertEqual(judged["analysis_mode"], "multibody")
        self.assertEqual(judged["task"]["conclusion"], "完成")
        report_path = Path(judged["evidence_path"])
        self.assertTrue(report_path.is_file())

        code_b, brief_judge = self._run(project, sources, "judge", brief=True)
        self.assertEqual(code_b, 0)
        self.assertIn("V13 轨迹判读摘要", brief_judge)
        self.assertIn("任务结论：完成", brief_judge)
        self.assertIn("noseSlider", brief_judge)
        self.assertIn("轮组力学与通过统计", brief_judge)

        # 2. 遍历全部 7 主题（默认 JSON 与 --brief），核验只读账本未变动
        self.assertEqual(trajectory.TOPICS, ("全程", "上楼", "下楼", "可信度", "高度差", "活动机构", "轮组"))
        before_files = {p: tools.digest_file(p) for p in build_root.rglob("*") if p.is_file()}
        for topic in trajectory.TOPICS:
            with self.subTest(topic=topic):
                fc, fraw = self._run(project, sources, "follow-up", topic=topic)
                self.assertEqual(fc, 0)
                fout = json.loads(fraw)
                self.assertEqual(fout["analysis_mode"], "multibody")
                self.assertTrue(fout["tool_ledger_unchanged"])
                if topic == "活动机构":
                    self.assertEqual(fout["mechanisms"]["count"], 1)
                    self.assertIn("noseSlider", fout["mechanisms"]["by_id"])
                elif topic == "轮组":
                    self.assertEqual(fout["wheels"]["main_wheel_ids"], ["front", "rear"])
                elif topic == "高度差":
                    self.assertEqual(fout["height_difference"]["status"], "已汇总")
                fc_b, fbrief = self._run(project, sources, "follow-up", topic=topic, brief=True)
                self.assertEqual(fc_b, 0)
                self.assertIn("V13 轨迹判读摘要", fbrief)

        # 3. 上楼 --step 2 与 下楼 --step 2（含 --brief）
        c_up, raw_up = self._run(project, sources, "follow-up", topic="上楼", step=2)
        self.assertEqual(c_up, 0)
        self.assertEqual(json.loads(raw_up)["ascent_step"]["step"], 2)

        c_dn, raw_dn = self._run(project, sources, "follow-up", topic="下楼", step=2)
        self.assertEqual(c_dn, 0)
        dn_out = json.loads(raw_dn)
        self.assertEqual(dn_out["descent_step"]["step"], 2)
        self.assertTrue(dn_out["descent_step"]["passed"])
        c_dn_b, brief_dn = self._run(project, sources, "follow-up", topic="下楼", step=2, brief=True)
        self.assertEqual(c_dn_b, 0)
        self.assertIn("下楼第 2 级", brief_dn)

        # 4. reopen 默认输出人类可读精简摘要，--json 输出完整 JSON，均保持只读文件零变更
        rc_brief, rbrief = self._run(project, sources, "reopen")
        self.assertEqual(rc_brief, 0)
        self.assertIn("V13 项目复开与证据链验真摘要", rbrief)
        self.assertIn("tool_ledger_unchanged: true", rbrief)
        rc, rraw = self._run(project, sources, "reopen", as_json=True)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(rraw)["binding"], judged["binding"])
        self.assertEqual(before_files, {p: tools.digest_file(p) for p in build_root.rglob("*") if p.is_file()})

        # 5. 已保存 trajectory-*.json 篡改被 reopen 拦截
        saved_obj = json.loads(report_path.read_bytes())
        saved_obj["task"]["conclusion"] = "已篡改"
        report_path.write_text(json.dumps(saved_obj, ensure_ascii=False, indent=2), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "复算不同"):
            self._run(project, sources, "reopen")

        # 恢复保存判读后，篡改 CSV 也被 reopen 拦截
        report_path.unlink()
        self.assertEqual(self._run(project, sources, "judge")[0], 0)
        with csv_path.open("ab") as handle:
            handle.write(b"\n")
        with self.assertRaisesRegex(ValueError, "复算不同"):
            self._run(project, sources, "reopen")

    def test_assess_run_fallback_for_multibody_and_legacy_planar_new_topics_graceful(self):
        manifest, rows = build_multibody_fixture(
            terrain_type="平地", faces=[], levels=[0.0],
            wheels=[{"id": "w1", "name": "主轮", "mount": "chassis", "driven": True, "dx": 0.0, "radius": 0.1, "torque_limit": 20.0}],
            stop_time_s=5.0, dt=0.1, x_start=0.0, x_end=1.0,
        )
        project, sources, _, _ = self._setup_bound_project(manifest, rows, project_name="兜底测试")
        # 构造缺少 readback 的 assess_run 异常兜底分支，校验正确识别 multibody 模式
        sim_stub = {"status": "PASS", "solver": "dassl", "process": {"launched": True, "pid": 1, "command": ["-maxStepSize=0.002"]},
                    "runtime_settings_pid": 1, "max_step_runtime_argument": "-maxStepSize=0.002", "csv_sha256": None}
        comp_stub = {
            "compiled_parameter_readback": {"status": "PASS"},
            "compiled_settings_readback": {"status": "PASS"},
            "compiled_terrain_readback": {"status": "PASS"},
        }
        fb = trajectory.assess_run(project, manifest, sim_stub, comp_stub, None)
        self.assertEqual(fb["analysis_status"], "EVIDENCE_INSUFFICIENT")
        self.assertEqual(fb["analysis_mode"], "multibody")
        self.assertEqual(fb["scope"], mb_traj.MULTIBODY_SCOPE)
        self.assertEqual(fb["task"]["conclusion"], "证据不足")
        # 对兜底报告执行全 7 主题 follow-up 与 --brief 不崩溃
        for topic in trajectory.TOPICS:
            ans = trajectory.follow_up(fb, topic, None)
            brief_txt = mb_traj.format_trajectory_brief(ans, topic=topic)
            self.assertIn("证据不足", brief_txt)

        # 旧 planar 报告面对新增主题 活动机构 / 轮组 优雅返回 未提供，且兼容 --brief
        from week14.tests.test_trajectory import MANIFEST as PLANAR_MANIFEST, complete_rows as planar_rows
        planar_rep = trajectory.interpret(planar_rows(), PLANAR_MANIFEST, []) | {"binding": {"project": "legacy", "simulation_attempt": 1}}
        for topic, key in (("活动机构", "mechanisms"), ("轮组", "wheels")):
            ans_p = trajectory.follow_up(planar_rep, topic, None)
            self.assertEqual(ans_p[key]["status"], "未提供")
            brief_p = mb_traj.format_trajectory_brief(ans_p, topic=topic)
            self.assertIn("未提供", brief_p)
        brief_full_p = mb_traj.format_trajectory_brief(trajectory.follow_up(planar_rep, "全程", None), topic="全程")
        self.assertIn("任务结论：完成", brief_full_p)

        # CLI argparse 支持 --brief 与新增主题 活动机构 / 轮组
        import argparse
        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers(dest="command")
        trajectory.add_trajectory_commands(sub)
        parsed_judge = parser.parse_args(["judge", "demo", "--brief"])
        self.assertTrue(parsed_judge.brief)
        parsed_fu = parser.parse_args(["follow-up", "demo", "--topic", "活动机构", "--brief"])
        self.assertEqual(parsed_fu.topic, "活动机构")
        self.assertTrue(parsed_fu.brief)
        parsed_step = parser.parse_args(["follow-up", "demo", "--topic", "下楼", "--step", "3", "--brief"])
        self.assertEqual((parsed_step.topic, parsed_step.step, parsed_step.brief), ("下楼", 3, True))

        # 翻车与 generic 模式 --brief 摘要校验
        tip_brief = mb_traj.format_trajectory_brief(
            {
                "analysis_status": "PASS", "analysis_mode": "multibody", "readback_problems": [],
                "task": {"conclusion": "未完成（发生翻车）", "terrain_type": "纯下"},
                "tip_over": {"occurred": True, "first_event": {"time_s": 4.2, "pitch_deg": 94.5}, "max_abs_pitch_deg": 101.0},
            },
            topic="全程",
        )
        self.assertIn("已发生翻车", tip_brief)
        self.assertIn("未完成（发生翻车）", tip_brief)

        gen_brief = mb_traj.format_trajectory_brief(
            {
                "analysis_status": "PASS", "analysis_mode": "generic", "readback_problems": [],
                "task": {"conclusion": trajectory.GENERIC_CONCLUSION},
                "generic_summary": {"body_pose": {"status": "已汇总", "x_m": {"net_displacement": 3.0}, "z_m": {"max_gain": 0.5}}},
            },
            topic="全程",
        )
        self.assertIn("通用轨迹摘要", gen_brief)


class MultibodyAuditRemediationTests(TestCase):
    def _setup_bound_helper(
        self,
        manifest: dict,
        rows: list[dict[str, float]],
        project_name: str,
        *,
        terrain_rb: object = ("DEFAULT",),
        include_terrain_rb: bool = True,
    ):
        helper = MultibodyBoundCliAndReopenTests()
        helper.addCleanup = self.addCleanup
        return helper._setup_bound_project(
            manifest,
            rows,
            project_name=project_name,
            include_terrain_rb=include_terrain_rb,
            terrain_rb=terrain_rb,
        )

    def _run_cli(self, project: Path, sources: Path, cmd: str, **kwargs):
        with redirect_stdout(StringIO()) as out:
            code = trajectory.run_trajectory_command(CliArgs(cmd, sources, **kwargs), project)
        return code, out.getvalue()

    def test_p0_1_assess_run_requires_compiled_terrain_readback_for_multibody(self):
        wheels = [
            {"id": "front", "name": "前轮", "mount": "chassis", "driven": True, "dx": 0.2, "radius": 0.1, "torque_limit": 30.0},
            {"id": "rear", "name": "后轮", "mount": "chassis", "driven": True, "dx": -0.2, "radius": 0.1, "torque_limit": 30.0},
        ]
        manifest, rows = build_multibody_fixture(
            terrain_type="纯上", faces=[1.0, 1.32], levels=[0.0, 0.10, 0.20], wheels=wheels,
            stop_time_s=10.0, dt=0.1, x_start=0.2, x_end=2.2,
        )
        # 1. 缺失 compiled_terrain_readback
        p_miss, s_miss, _, _ = self._setup_bound_helper(manifest, rows, "缺地形读回", include_terrain_rb=False)
        code_m, raw_m = self._run_cli(p_miss, s_miss, "judge")
        self.assertEqual(code_m, 1)
        out_m = json.loads(raw_m)
        self.assertEqual(out_m["analysis_status"], "EVIDENCE_INSUFFICIENT")
        self.assertEqual(out_m["task"]["conclusion"], "证据不足")
        self.assertIn("编译入口的折线地形数组读回待核。", out_m["readback_problems"])

        # 2. compiled_terrain_readback 为 FAIL / UNKNOWN / None 均拦截
        for label, bad_rb in (
            ("地形读回FAIL", {"status": "FAIL", "different": ["faces[1]"]}),
            ("地形读回UNKNOWN", {"status": "UNKNOWN", "missing": ["levels[2]"]}),
            ("地形读回None", None),
        ):
            with self.subTest(label=label):
                p_bad, s_bad, _, _ = self._setup_bound_helper(manifest, rows, label, terrain_rb=bad_rb)
                code_b, raw_b = self._run_cli(p_bad, s_bad, "judge")
                self.assertEqual(code_b, 1)
                out_b = json.loads(raw_b)
                self.assertEqual(out_b["analysis_status"], "EVIDENCE_INSUFFICIENT")
                self.assertIn("编译入口的折线地形数组读回待核。", out_b["readback_problems"])

    def test_p0_2_valley_polyline_complete_stall_and_in_progress(self):
        wheels = [
            {"id": "front", "name": "前主轮", "mount": "chassis", "driven": True, "dx": 0.20, "radius": 0.10, "torque_limit": 30.0},
            {"id": "rear", "name": "后主轮", "mount": "chassis", "driven": True, "dx": -0.20, "radius": 0.10, "torque_limit": 30.0},
        ]
        # 先下后上（山谷折线）：z 0.20 -> 0.10 -> 0.00 -> 0.10 -> 0.20
        faces = [1.0, 1.32, 2.40, 2.72]
        levels = [0.20, 0.10, 0.00, 0.10, 0.20]

        # 1. 山谷完整通关：down_exit 对应谷底 z=0.0，up_exit 对应出口高台 z=0.20
        manifest, rows = build_multibody_fixture(
            terrain_type="山谷先下后上", faces=faces, levels=levels, wheels=wheels,
            stop_time_s=16.0, dt=0.1, x_start=0.2, x_end=3.6,
        )
        rep = trajectory.interpret(rows, manifest, [])
        self.assertEqual(rep["analysis_status"], "PASS")
        self.assertEqual(rep["task"]["conclusion"], "完成")
        self.assertAlmostEqual(rep["events"]["descent"]["exit_floor_z_m"], 0.0)
        self.assertAlmostEqual(rep["events"]["ascent"]["platform_z_m"], 0.20)
        self.assertTrue(rep["events"]["descent"]["completed"])
        self.assertTrue(rep["events"]["ascent"]["completed"])
        self.assertTrue(rep["events"]["task_events_met"])

        # 2. 山谷尾段仍在爬升（已下至谷底且通过下楼出口，但未跨过末段上楼出口且末 5s 仍在推进）-> "仍在推进"
        manifest_p, prog_rows = build_multibody_fixture(
            terrain_type="山谷先下后上", faces=faces, levels=levels, wheels=wheels,
            stop_time_s=14.0, dt=0.1, x_start=0.2, x_end=2.55,
        )
        rep_p = trajectory.interpret(prog_rows, manifest_p, [])
        self.assertEqual(rep_p["analysis_status"], "PASS")
        self.assertIsNotNone(rep_p["events"]["descent"]["whole_vehicle_exit"])
        self.assertTrue(rep_p["events"]["descent"]["completed"])
        self.assertIsNone(rep_p["events"]["ascent"]["exit_geometry"])
        self.assertFalse(rep_p["events"]["ascent"]["completed"])
        self.assertEqual(rep_p["task"]["conclusion"], "仍在推进")

        # 3. 山谷谷底停滞（下完楼后在谷底停滞 >= 5s）-> "观察期内未完成"
        stall_rows = [dict(r) for r in prog_rows]
        valley_idx = next(i for i, r in enumerate(stall_rows) if r["rear_x"] - 0.10 > 1.32)
        freeze_row = dict(stall_rows[valley_idx])
        for i in range(valley_idx + 1, len(stall_rows)):
            t_i = stall_rows[i]["time"]
            e_m, w_d, d_e = stall_rows[i]["mechanicalEnergy"], stall_rows[i]["driveWork"], stall_rows[i]["dissipatedEnergy"]
            stall_rows[i] = dict(freeze_row)
            stall_rows[i]["time"] = t_i
            stall_rows[i]["vx"] = 0.0
            stall_rows[i]["mechanicalEnergy"] = e_m
            stall_rows[i]["driveWork"] = w_d
            stall_rows[i]["dissipatedEnergy"] = d_e
        rep_s = trajectory.interpret(stall_rows, manifest_p, [])
        self.assertEqual(rep_s["analysis_status"], "PASS")
        self.assertTrue(rep_s["events"]["descent"]["completed"])
        self.assertIsNone(rep_s["events"]["ascent"]["exit_geometry"])
        self.assertEqual(rep_s["task"]["conclusion"], "观察期内未完成")
        self.assertGreaterEqual(rep_s["task"]["observed_terminal_stall_s"], 5.0)

    def test_p1_1_narrow_landing_bidirectional_pass_and_rear_stuck_fail(self):
        wheels = [
            {"id": "rear", "name": "后主轮", "mount": "chassis", "driven": True, "dx": -0.25, "radius": 0.12, "torque_limit": 35.0},
            {"id": "front", "name": "前主轮", "mount": "chassis", "driven": True, "dx": 0.18, "radius": 0.12, "torque_limit": 35.0},
            {"id": "nose", "name": "前鼻轮", "mount": "noseSlider", "driven": True, "dx": 0.0, "world_dx": 0.40, "radius": 0.07, "torque_limit": 12.0},
        ]
        mechs = [
            {"id": "noseSlider", "name": "鼻轮伸缩杆", "type": "直线伸缩", "mount": "chassis",
             "control_mode": "位置伺服", "dx": 0.40, "sMin": 0.0, "sMax": 0.12, "maxForce": 300.0, "maxSpeed": 0.15},
        ]
        # 顶平台宽 2.04 - 1.64 = 0.40 m <= 整车跨距 (0.40 - (-0.25) + 0.07 + 0.12 = 0.84 m)
        faces = [1.0, 1.32, 1.64, 2.04, 2.36, 2.68]
        levels = [0.0, 0.10, 0.20, 0.30, 0.20, 0.10, 0.0]

        manifest, rows = build_multibody_fixture(
            terrain_type="双向窄顶", faces=faces, levels=levels, wheels=wheels, mechanisms=mechs,
            stop_time_s=16.0, dt=0.1, x_start=0.2, x_end=3.6,
        )
        rep = trajectory.interpret(rows, manifest, [])
        self.assertEqual(rep["analysis_status"], "PASS")
        self.assertEqual(rep["events"]["ascent"]["exit_mode"], "narrow_landing_per_wheel")
        self.assertTrue(rep["events"]["ascent"]["completed"])
        self.assertIn("per_wheel_exit", rep["events"]["ascent"])
        self.assertTrue(rep["events"]["descent"]["facing_and_in_order"])
        self.assertTrue(rep["events"]["descent"]["entered_after_up_exit"])
        self.assertTrue(rep["events"]["descent"]["completed"])
        self.assertTrue(rep["events"]["task_events_met"])
        self.assertEqual(rep["task"]["conclusion"], "完成")
        brief_txt = mb_traj.format_trajectory_brief(trajectory.follow_up(rep, "全程", None), topic="全程")
        self.assertIn("窄平台逐轮过顶", brief_txt)

        # 负例：短平台但后轮卡死在末上行立面之前（始终未过顶）-> 不得判完成
        stuck_rows = [dict(r) for r in rows]
        for r in stuck_rows:
            if r["rear_x"] > 1.55:
                r["rear_x"] = 1.55
                wk = _wheel_kinematics_on_polyline(1.55, 0.12, faces, levels)
                r["rear_z"] = wk["z"]
                r["rear_compression"] = wk["compression"]
                r["rear_compressionRatio"] = wk["compressionRatio"]
                r["rear_contactX"] = wk["contactX"]
                r["rear_contactZ"] = wk["contactZ"]
                r["rear_contactUp"] = wk["contactUp"]
                r["rear_contactNormal"] = wk["contactNormal"]
        rep_stuck = trajectory.interpret(stuck_rows, manifest, [])
        self.assertEqual(rep_stuck["analysis_status"], "PASS")
        self.assertEqual(rep_stuck["events"]["ascent"]["exit_mode"], "narrow_landing_per_wheel")
        self.assertIsNone(rep_stuck["events"]["ascent"]["exit_geometry"])
        self.assertFalse(rep_stuck["events"]["ascent"]["completed"])
        self.assertFalse(rep_stuck["events"]["task_events_met"])
        self.assertNotEqual(rep_stuck["task"]["conclusion"], "完成")

        # 宽平台仍严格保持 simultaneous 模式
        wide_faces = [1.0, 1.32, 2.80, 3.12]
        wide_levels = [0.0, 0.10, 0.20, 0.10, 0.0]
        w_manifest, w_rows = build_multibody_fixture(
            terrain_type="双向宽顶", faces=wide_faces, levels=wide_levels, wheels=wheels, mechanisms=mechs,
            stop_time_s=16.0, dt=0.1, x_start=0.2, x_end=4.0,
        )
        w_rep = trajectory.interpret(w_rows, w_manifest, [])
        self.assertEqual(w_rep["analysis_status"], "PASS")
        self.assertEqual(w_rep["events"]["ascent"]["exit_mode"], "simultaneous")
        self.assertEqual(w_rep["task"]["conclusion"], "完成")

    def test_p1_3_body_frame_x0_with_initial_pitch_and_coaxial_main_wheels(self):
        # 1. 初始大俯仰角 + 非 chassis 挂接轮：验证 _body_frame_x0 按 -pitch 旋回车架体坐标系
        # 设 p0 = +0.8 rad（车头上翘）：体坐标系下 armHigh 位于 (x_b=+0.20, z_b=+0.30)，
        # 世界系下 dx_w = 0.20*cos(0.8) - 0.30*sin(0.8) ≈ -0.076 < 0（世界 x 落在 chassis wheel 后方），
        # 但旋回车架体坐标系后 x_b = +0.20 > rear(-0.05)！
        p0 = 0.8
        xb_arm, zb_arm = 0.20, 0.30
        dx_w = xb_arm * math.cos(p0) - zb_arm * math.sin(p0)
        dz_w = xb_arm * math.sin(p0) + zb_arm * math.cos(p0)
        self.assertLess(dx_w, -0.05)  # 世界 x 确实出现反转

        wheels_tilt = [
            {"id": "mid", "name": "车架中轮", "mount": "chassis", "driven": True, "dx": -0.05, "radius": 0.10, "torque_limit": 25.0},
            {"id": "armWheel", "name": "高置摆臂轮", "mount": "armF", "driven": True, "dx": 0.0, "world_dx": 0.20, "radius": 0.08, "torque_limit": 15.0},
        ]
        mechs_tilt = [
            {"id": "armF", "name": "前摆臂", "type": "转动摆臂", "mount": "chassis",
             "dx": 0.15, "phiMinDeg": -30.0, "phiMaxDeg": 60.0, "maxTorque": 30.0, "maxOmega": 2.0},
        ]
        t_manifest, t_rows = build_multibody_fixture(
            terrain_type="平地", faces=[], levels=[0.0], wheels=wheels_tilt, mechanisms=mechs_tilt,
            stop_time_s=4.0, dt=0.1, x_start=0.5, x_end=1.5,
        )
        t_rows[0]["pitch"] = p0
        t_rows[0]["armWheel_x"] = t_rows[0]["xBody"] + dx_w
        t_rows[0]["armWheel_z"] = t_rows[0]["zBody"] + dz_w
        # 更新压缩量避免穿地
        t_rows[0]["armWheel_compression"] = 0.0
        t_rows[0]["armWheel_compressionRatio"] = 0.0
        t_rep = trajectory.interpret(t_rows, t_manifest, [])
        self.assertEqual(t_rep["analysis_status"], "PASS")
        self.assertEqual(t_rep["wheels"]["order_front_to_rear"], ["armWheel", "mid"])

        # 2. 同轴双主轮（相同 dx）+ 后主轮：不按输入序互卡，但严格拦后轮超前任一同轴前轮
        coax_wheels = [
            {"id": "fL", "name": "左前主轮", "mount": "chassis", "driven": True, "dx": 0.20, "world_dx": 0.20, "radius": 0.10, "torque_limit": 30.0},
            {"id": "fR", "name": "右前主轮", "mount": "chassis", "driven": True, "dx": 0.20, "world_dx": 0.215, "radius": 0.10, "torque_limit": 30.0},
            {"id": "rear", "name": "后主轮", "mount": "chassis", "driven": True, "dx": -0.22, "world_dx": -0.22, "radius": 0.10, "torque_limit": 30.0},
        ]
        faces = [1.0, 1.32, 2.40, 2.72]
        levels = [0.0, 0.10, 0.20, 0.10, 0.0]
        c_manifest, c_rows = build_multibody_fixture(
            terrain_type="双向同轴", faces=faces, levels=levels, wheels=coax_wheels,
            stop_time_s=15.0, dt=0.1, x_start=0.2, x_end=3.6,
        )
        # fR 在列表中排在 fL 之后，却因 world_dx=0.215 略早于 fL 过阶与入下楼 -> 同轴轮不得因输入序报错
        c_rep = trajectory.interpret(c_rows, c_manifest, [])
        self.assertEqual(c_rep["analysis_status"], "PASS")
        self.assertEqual(c_rep["wheels"]["order_front_to_rear"], ["fL", "fR", "rear"])
        self.assertTrue(c_rep["events"]["ascent"]["completed"])
        self.assertTrue(c_rep["events"]["descent"]["facing_and_in_order"])
        self.assertTrue(c_rep["events"]["descent"]["completed"])
        self.assertEqual(c_rep["task"]["conclusion"], "完成")

        # 负例：若后轮先于任一同轴前轮 fL 过第 1 级，i<j 校验仍必须拦截（不因 fR 在中间被漏掉）
        bad_coax = [dict(r) for r in c_rows]
        fL_clear = next(i for i, r in enumerate(bad_coax) if r["fL_x"] - 0.10 > 1.0)
        # 延迟 fL 在第 1 级处过阶到 rear 之后
        rear_clear = next(i for i, r in enumerate(bad_coax) if r["rear_x"] - 0.10 > 1.0)
        for i in range(fL_clear, rear_clear + 1):
            bad_coax[i]["fL_x"] = 1.05  # x - 0.10 = 0.95 < 1.0
            wk = _wheel_kinematics_on_polyline(1.05, 0.10, faces, levels)
            bad_coax[i]["fL_z"] = wk["z"]
            bad_coax[i]["fL_compression"] = wk["compression"]
            bad_coax[i]["fL_compressionRatio"] = wk["compressionRatio"]
        c_rep_bad = trajectory.interpret(bad_coax, c_manifest, [])
        self.assertEqual(c_rep_bad["analysis_status"], "PASS")
        self.assertFalse(c_rep_bad["events"]["ascent"]["steps"][0]["main_order_ok"])
        self.assertFalse(c_rep_bad["events"]["ascent"]["completed"])

    def test_p1_4_torque_limit_binding_mechanism_effort_limits_and_top_max_stop_penetration(self):
        wheels = [
            {"id": "front", "name": "前轮", "mount": "chassis", "driven": True, "dx": 0.2, "radius": 0.1, "torque_limit": 30.0},
            {"id": "rear", "name": "后轮", "mount": "chassis", "driven": True, "dx": -0.2, "radius": 0.1, "torque_limit": 30.0},
        ]
        mechs = [
            {"id": "slider", "name": "伸缩杆", "type": "直线伸缩", "mount": "chassis",
             "dx": 0.25, "sMin": 0.0, "sMax": 0.12, "maxForce": 200.0, "maxSpeed": 0.2},
        ]

        # 1. 主动轮已声明 torque_limit_param 但 parameters 缺失 / 非正数 -> 证据不足
        m1, r1 = build_multibody_fixture(
            terrain_type="平地", faces=[], levels=[0.0], wheels=wheels,
            stop_time_s=4.0, dt=0.1, x_start=0.0, x_end=1.0,
        )
        m1["parameters"].pop("front_torqueLimit")
        rep1 = trajectory.interpret(r1, m1, [])
        self.assertEqual(rep1["analysis_status"], "EVIDENCE_INSUFFICIENT")
        self.assertTrue(any("front_torqueLimit" in p for p in rep1["credibility"]["problems"]))

        m1b, r1b = build_multibody_fixture(
            terrain_type="平地", faces=[], levels=[0.0], wheels=wheels,
            stop_time_s=4.0, dt=0.1, x_start=0.0, x_end=1.0,
        )
        m1b["parameters"]["front_torqueLimit"] = 0.0
        rep1b = trajectory.interpret(r1b, m1b, [])
        self.assertEqual(rep1b["analysis_status"], "EVIDENCE_INSUFFICIENT")
        self.assertTrue(any("front_torqueLimit" in p for p in rep1b["credibility"]["problems"]))

        # 未声明 torque_limit_param（None）且无其他有效限值 -> 允许跳过限扭校验
        wheels_unlim = [
            {"id": "front", "name": "前轮", "mount": "chassis", "driven": True, "dx": 0.2, "radius": 0.1},
            {"id": "rear", "name": "后轮", "mount": "chassis", "driven": True, "dx": -0.2, "radius": 0.1},
        ]
        m1c, r1c = build_multibody_fixture(
            terrain_type="平地", faces=[], levels=[0.0], wheels=wheels_unlim,
            stop_time_s=4.0, dt=0.1, x_start=0.0, x_end=1.0,
        )
        rep1c = trajectory.interpret(r1c, m1c, [])
        self.assertEqual(rep1c["analysis_status"], "PASS")

        # 2. 活动机构缺失 / 负数 / 非有限 maxForce -> 证据不足
        for label, mut in (
            ("missing", lambda p: p.pop("slider_maxForce")),
            ("negative", lambda p: p.__setitem__("slider_maxForce", -5.0)),
            ("nan", lambda p: p.__setitem__("slider_maxForce", float("nan"))),
        ):
            with self.subTest(mech_effort=label):
                m2, r2 = build_multibody_fixture(
                    terrain_type="平地", faces=[], levels=[0.0], wheels=wheels, mechanisms=mechs,
                    stop_time_s=4.0, dt=0.1, x_start=0.0, x_end=1.0,
                )
                mut(m2["parameters"])
                rep2 = trajectory.interpret(r2, m2, [])
                self.assertEqual(rep2["analysis_status"], "EVIDENCE_INSUFFICIENT")
                self.assertTrue(any("slider_maxForce" in p for p in rep2["credibility"]["problems"]))

        # 3. maxForce == 0.0 合法：零出力 PASS 且无除零；非零出力被拦截
        mechs_zero = [
            {"id": "slider", "name": "被动伸缩杆", "type": "直线伸缩", "mount": "chassis",
             "dx": 0.25, "sMin": 0.0, "sMax": 0.12, "maxForce": 0.0, "maxSpeed": 0.2},
        ]
        m3, r3 = build_multibody_fixture(
            terrain_type="平地", faces=[], levels=[0.0], wheels=wheels, mechanisms=mechs_zero,
            stop_time_s=4.0, dt=0.1, x_start=0.0, x_end=1.0,
            mech_profiles={"slider": lambda t: {"s": 0.02, "v": 0.0, "fDrive": 0.0, "stopPenetration": 0.0}},
        )
        rep3_ok = trajectory.interpret(r3, m3, [])
        self.assertEqual(rep3_ok["analysis_status"], "PASS")
        self.assertEqual(rep3_ok["mechanisms"]["by_id"]["slider"]["effort"]["limit"], 0.0)
        self.assertIsNone(rep3_ok["mechanisms"]["by_id"]["slider"]["effort"]["utilization_ratio"])

        r3[10]["slider_fDrive"] = 0.02
        rep3_bad = trajectory.interpret(r3, m3, [])
        self.assertEqual(rep3_bad["analysis_status"], "EVIDENCE_INSUFFICIENT")
        self.assertTrue(any("执行器出力超限" in p for p in rep3_bad["credibility"]["problems"]))

        # 4. 顶层 maxStopPenetration 越界（> 2.0 mm 或 < -1e-9）交叉拦截
        m4, r4 = build_multibody_fixture(
            terrain_type="平地", faces=[], levels=[0.0], wheels=wheels,
            stop_time_s=4.0, dt=0.1, x_start=0.0, x_end=1.0,
        )
        r4[15]["maxStopPenetration"] = 2.4e-3
        rep4_hi = trajectory.interpret(r4, m4, [])
        self.assertEqual(rep4_hi["analysis_status"], "EVIDENCE_INSUFFICIENT")
        self.assertTrue(any("maxStopPenetration" in p and "2.0 mm" in p for p in rep4_hi["credibility"]["problems"]))

        r4[15]["maxStopPenetration"] = -1e-5
        rep4_neg = trajectory.interpret(r4, m4, [])
        self.assertEqual(rep4_neg["analysis_status"], "EVIDENCE_INSUFFICIENT")
        self.assertTrue(any("maxStopPenetration" in p and "负值" in p for p in rep4_neg["credibility"]["problems"]))

    def test_p1_5_brief_merges_geometry_recomputed_penetration_and_intrusion(self):
        wheels = [
            {"id": "front", "name": "前轮", "mount": "chassis", "driven": True, "dx": 0.2, "radius": 0.1, "torque_limit": 30.0},
            {"id": "rear", "name": "后轮", "mount": "chassis", "driven": True, "dx": -0.2, "radius": 0.1, "torque_limit": 30.0},
        ]
        manifest, rows = build_multibody_fixture(
            terrain_type="平地", faces=[], levels=[0.0], wheels=wheels,
            stop_time_s=5.0, dt=0.1, x_start=0.0, x_end=1.0,
        )
        # 自报压缩/穿入仍为 0.02/0.0，但独立折线复算检出轮心穿入 0.02 m 与压入比 1.20
        rows[20]["rear_z"] = -0.02
        rep = trajectory.interpret(rows, manifest, [])
        self.assertEqual(rep["analysis_status"], "EVIDENCE_INSUFFICIENT")
        brief_txt = mb_traj.format_trajectory_brief(trajectory.follow_up(rep, "可信度", None), topic="可信度")
        self.assertIn("最大轮压入比=1.2000", brief_txt)
        self.assertIn("最大轮心穿入=0.02m", brief_txt)

    def test_p2_1_direct_drive_mechanisms_disable_speed_limit_and_format_brief(self):
        wheels = [
            {"id": "front", "name": "前轮", "mount": "chassis", "driven": True, "dx": 0.2, "radius": 0.1, "torque_limit": 30.0},
            {"id": "rear", "name": "后轮", "mount": "chassis", "driven": True, "dx": -0.2, "radius": 0.1, "torque_limit": 30.0},
        ]
        mechs = [
            {"id": "directSlider", "name": "直驱伸缩杆", "type": "直线伸缩", "mount": "chassis",
             "control_mode": "直驱", "dx": 0.25, "sMin": 0.0, "sMax": 0.12, "maxForce": 200.0, "maxSpeed": 0.2},
            {"id": "directArm", "name": "直驱摆臂", "type": "转动摆臂", "mount": "chassis",
             "control_mode": "直驱", "dx": -0.25, "phiMinDeg": -30.0, "phiMaxDeg": 45.0, "maxTorque": 35.0, "maxOmega": 1.2},
            {"id": "servoSlider", "name": "伺服伸缩杆", "type": "直线伸缩", "mount": "chassis",
             "control_mode": "位置伺服", "dx": 0.10, "sMin": 0.0, "sMax": 0.10, "maxForce": 150.0, "maxSpeed": 0.3},
        ]
        manifest, rows = build_multibody_fixture(
            terrain_type="平地", faces=[], levels=[0.0], wheels=wheels, mechanisms=mechs,
            stop_time_s=4.0, dt=0.1, x_start=0.0, x_end=1.0,
            mech_profiles={
                "directSlider": lambda t: {"s": 0.05, "v": 0.551, "fDrive": 80.0, "stopPenetration": 0.0},
                "directArm": lambda t: {"phiDeg": 15.0, "w": 2.345, "tauDrive": 15.0, "stopTipPenetration": 0.0},
                "servoSlider": lambda t: {"s": 0.04, "v": 0.120, "fDrive": 40.0, "stopPenetration": 0.0},
            },
        )
        rep = trajectory.interpret(rows, manifest, [])
        self.assertEqual(rep["analysis_status"], "PASS")
        ds = rep["mechanisms"]["by_id"]["directSlider"]
        da = rep["mechanisms"]["by_id"]["directArm"]
        ss = rep["mechanisms"]["by_id"]["servoSlider"]
        self.assertIsNone(ds["speed_m_s"]["limit"])
        self.assertFalse(ds["speed_m_s"]["limit_active"])
        self.assertIsNone(da["angular_speed_rad_s"]["limit"])
        self.assertFalse(da["angular_speed_rad_s"]["limit_active"])
        self.assertAlmostEqual(ss["speed_m_s"]["limit"], 0.3)
        self.assertTrue(ss["speed_m_s"]["limit_active"])
        brief_txt = mb_traj.format_trajectory_brief(trajectory.follow_up(rep, "活动机构", None), topic="活动机构")
        self.assertIn("峰值速度 0.551 m/s（直驱无限速）", brief_txt)
        self.assertIn("峰值角速 2.345 rad/s（直驱无限速）", brief_txt)
        self.assertIn("峰值速度 0.120/0.300 m/s", brief_txt)

    def test_p2_2_explicit_exit_x_validation_and_born_past_first_riser(self):
        wheels = [
            {"id": "front", "name": "前轮", "mount": "chassis", "driven": True, "dx": 0.2, "radius": 0.1, "torque_limit": 30.0},
            {"id": "rear", "name": "后轮", "mount": "chassis", "driven": True, "dx": -0.2, "radius": 0.1, "torque_limit": 30.0},
        ]
        faces = [1.0, 1.32, 2.40, 2.72]
        levels = [0.0, 0.10, 0.20, 0.10, 0.0]

        for label, extra in (
            ("upExitX_before_last_ascent", {"upExitX": 1.20}),
            ("upExitX_after_first_descent", {"upExitX": 2.50}),
            ("upExitX_nan", {"upExitX": float("nan")}),
            ("downExitX_before_last_descent", {"downExitX": 2.60}),
            ("downExitX_inf", {"downExitX": float("inf")}),
        ):
            with self.subTest(bad_exit=label):
                m_bad, r_bad = build_multibody_fixture(
                    terrain_type="双向对称", faces=faces, levels=levels, wheels=wheels,
                    stop_time_s=15.0, dt=0.1, x_start=0.2, x_end=3.6, extra_params=extra,
                )
                with self.assertRaises(ValueError):
                    trajectory.interpret(r_bad, m_bad, [])

        # 出生即越阶：t=0 时前主轮已满足 x - R > first_ascent_x + 1e-9
        m_born, r_born = build_multibody_fixture(
            terrain_type="纯上", faces=[1.0, 1.32], levels=[0.0, 0.10, 0.20], wheels=wheels,
            stop_time_s=10.0, dt=0.1, x_start=0.95, x_end=2.4,
        )
        self.assertGreater(r_born[0]["front_x"] - 0.1, 1.0 + 1e-9)
        rep_born = trajectory.interpret(r_born, m_born, [])
        self.assertEqual(rep_born["analysis_status"], "PASS")
        self.assertTrue(rep_born["events"]["ascent"]["born_past_first_riser"])
        self.assertFalse(rep_born["events"]["ascent"]["completed"])
        self.assertFalse(rep_born["events"]["task_events_met"])
        self.assertNotEqual(rep_born["task"]["conclusion"], "完成")

    def test_p2_3_derived_non_finite_raises_value_error_and_assess_run_degrades_safely(self):
        wheels = [
            {"id": "front", "name": "前轮", "mount": "chassis", "driven": True, "dx": 0.2, "radius": 0.1, "torque_limit": 30.0},
            {"id": "rear", "name": "后轮", "mount": "chassis", "driven": True, "dx": -0.2, "radius": 0.1, "torque_limit": 30.0},
        ]
        mechs = [
            {"id": "slider", "name": "伸缩杆", "type": "直线伸缩", "mount": "chassis",
             "dx": 0.2, "sMin": 0.0, "sMax": 0.12, "maxForce": 200.0, "maxSpeed": 0.2},
        ]
        # 1. stopPenetration = 1e306 -> * 1000.0 溢出为 inf -> 抛 ValueError
        m1, r1 = build_multibody_fixture(
            terrain_type="平地", faces=[], levels=[0.0], wheels=wheels, mechanisms=mechs,
            stop_time_s=2.0, dt=0.1, x_start=0.0, x_end=1.0,
        )
        r1[5]["slider_stopPenetration"] = 1e306
        with self.assertRaises(ValueError):
            trajectory.interpret(r1, m1, [])

        # 2. xBody 有限极端跳变导致 fd_speed / net_x_m 溢出 -> 抛 ValueError，且 assess_run 兜底为可 JSON 序列化报告
        m2, r2 = build_multibody_fixture(
            terrain_type="平地", faces=[], levels=[0.0], wheels=wheels,
            stop_time_s=2.0, dt=0.1, x_start=0.0, x_end=1.0,
        )
        r2[0]["xBody"] = -1e308
        r2[-1]["xBody"] = 1e308
        with self.assertRaises(ValueError):
            trajectory.interpret(r2, m2, [])

        project, sources, _, _ = self._setup_bound_helper(m2, r2, "溢出兜底单测")
        code, raw = self._run_cli(project, sources, "judge")
        self.assertEqual(code, 1)
        out = json.loads(raw)
        self.assertEqual(out["analysis_status"], "EVIDENCE_INSUFFICIENT")
        self.assertEqual(out["analysis_mode"], "multibody")
        self.assertEqual(out["task"]["conclusion"], "证据不足")
        json.dumps(out, ensure_ascii=False, allow_nan=False)

        # 3. mechanicalEnergy 有限极端值导致 energy_residual 产生 nan -> 抛 ValueError
        m3, r3 = build_multibody_fixture(
            terrain_type="平地", faces=[], levels=[0.0], wheels=wheels,
            stop_time_s=2.0, dt=0.1, x_start=0.0, x_end=1.0,
        )
        r3[5]["mechanicalEnergy"] = 1e308
        r3[5]["driveWork"] = -1e308
        with self.assertRaises(ValueError):
            trajectory.interpret(r3, m3, [])

    def test_p2_4_brief_detects_legacy_planar_mode_across_all_topics(self):
        from week14.tests.test_trajectory import MANIFEST as PLANAR_MANIFEST, complete_rows as planar_rows

        planar_rep = trajectory.interpret(planar_rows(), PLANAR_MANIFEST, []) | {
            "binding": {"project": "legacy_planar", "simulation_attempt": 1}
        }
        self.assertNotIn("analysis_mode", planar_rep)
        for topic in trajectory.TOPICS:
            with self.subTest(planar_topic=topic):
                ans = trajectory.follow_up(planar_rep, topic, None)
                brief = mb_traj.format_trajectory_brief(ans, topic=topic)
                self.assertIn("模式：planar", brief)
                self.assertNotIn("模式：unknown", brief)

        # 无 scope 但含 V13Planar 特征文案的极简载荷同样识别为 planar
        minimal_brief = mb_traj.format_trajectory_brief(
            {
                "analysis_status": "PASS",
                "task": {"conclusion": "完成"},
                "mechanisms": {"status": "未提供", "reason": "旧 V13Planar 固定轴构型不含活动机构。"},
            },
            topic="活动机构",
        )
        self.assertIn("模式：planar", minimal_brief)

    def test_p2_5_running_max_dissipation_catches_multi_step_drift(self):
        wheels = [
            {"id": "front", "name": "前轮", "mount": "chassis", "driven": True, "dx": 0.2, "radius": 0.1, "torque_limit": 30.0},
            {"id": "rear", "name": "后轮", "mount": "chassis", "driven": True, "dx": -0.2, "radius": 0.1, "torque_limit": 30.0},
        ]
        # 1050 步：前 50 步上升至 10 J，后 1000 步每步微降 5e-7 J（单步未超 1e-6，累计下降 5e-4 J > 1e-6 J）
        manifest, rows = build_multibody_fixture(
            terrain_type="平地", faces=[], levels=[0.0], wheels=wheels,
            stop_time_s=105.0, dt=0.1, x_start=0.0, x_end=5.0,
        )
        peak_d = 10.0
        for i, r in enumerate(rows):
            if i <= 50:
                d_val = peak_d * (i / 50.0)
            else:
                d_val = peak_d - (i - 50) * 5.0e-7
            r["dissipatedEnergy"] = d_val
            r["driveWork"] = (r["mechanicalEnergy"] - rows[0]["mechanicalEnergy"]) + d_val
        rep = trajectory.interpret(rows, manifest, [])
        self.assertEqual(rep["analysis_status"], "EVIDENCE_INSUFFICIENT")
        self.assertFalse(rep["credibility"]["energy"]["dissipation_non_decreasing"])
        self.assertGreater(rep["credibility"]["energy"]["max_dissipation_drop_from_peak_J"], 4.0e-4)
        self.assertGreater(rep["credibility"]["energy"]["min_dissipation_step_delta_J"], -mb_traj.DISSIPATION_STEP_TOL_J)
        self.assertTrue(any("耗散" in p for p in rep["credibility"]["problems"]))

    def test_p2_6_edge_cases_single_step_single_main_dt0_step_errors_wx_eq_fx_and_readback_drill(self):
        # 1. _wheel_kinematics_on_polyline 在 wx == fx 边界（上行/下行立面均零穿入）
        faces_b = [1.0, 2.0]
        levels_b = [0.0, 0.15, 0.0]
        for fx in faces_b:
            wk = _wheel_kinematics_on_polyline(fx, 0.10, faces_b, levels_b)
            geom = mb_traj._sampled_polyline_geometry(
                [{"time": 0.0, "w_x": wk["x"], "w_z": wk["z"]}],
                [{"id": "w", "radius": 0.10}],
                faces_b,
                levels_b,
            )
            self.assertEqual(geom["w"]["center_intrusion_m"]["value"], 0.0)
            self.assertLessEqual(geom["w"]["penetration_ratio"]["value"], 0.05)

        # 2. 单主轮 + 单级上楼 / 单级下楼
        single_wheel = [
            {"id": "solo", "name": "单主轮", "mount": "chassis", "driven": True, "dx": 0.0, "radius": 0.12, "torque_limit": 30.0},
        ]
        m_up1, r_up1 = build_multibody_fixture(
            terrain_type="单级上", faces=[1.0], levels=[0.0, 0.10], wheels=single_wheel,
            stop_time_s=8.0, dt=0.1, x_start=0.2, x_end=2.0,
        )
        rep_up1 = trajectory.interpret(r_up1, m_up1, [])
        self.assertEqual(rep_up1["analysis_status"], "PASS")
        self.assertEqual(rep_up1["task"]["conclusion"], "完成")
        self.assertEqual(rep_up1["events"]["ascent"]["passed_count"], 1)
        self.assertEqual(rep_up1["credibility"]["height_difference_m"]["status"], "未提供")

        m_dn1, r_dn1 = build_multibody_fixture(
            terrain_type="单级下", faces=[1.0], levels=[0.10, 0.0], wheels=single_wheel,
            stop_time_s=8.0, dt=0.1, x_start=0.2, x_end=2.0, set_support_step=False,
        )
        rep_dn1 = trajectory.interpret(r_dn1, m_dn1, [])
        self.assertEqual(rep_dn1["analysis_status"], "PASS")
        self.assertEqual(rep_dn1["task"]["conclusion"], "完成")
        self.assertEqual(rep_dn1["events"]["descent"]["passed_count"], 1)
        self.assertTrue(rep_dn1["events"]["descent"]["facing_and_in_order"])

        # 3. dt == 0 重复事件行（含限位触碰与饱和统计不重复计时、不除零）
        two_wheels = [
            {"id": "front", "name": "前轮", "mount": "chassis", "driven": True, "dx": 0.2, "radius": 0.10, "torque_limit": 30.0},
            {"id": "rear", "name": "后轮", "mount": "chassis", "driven": True, "dx": -0.2, "radius": 0.10, "torque_limit": 30.0},
        ]
        m_ev, r_ev = build_multibody_fixture(
            terrain_type="单级上", faces=[1.0], levels=[0.0, 0.10], wheels=two_wheels,
            stop_time_s=8.0, dt=0.1, x_start=0.2, x_end=2.0,
        )
        # 插入 3 条 dt==0 事件行
        r_ev_dup = list(r_ev)
        for ins in (40, 20, 10):
            r_ev_dup.insert(ins, dict(r_ev_dup[ins]))
        rep_ev = trajectory.interpret(r_ev_dup, m_ev, [])
        self.assertEqual(rep_ev["analysis_status"], "PASS")
        self.assertEqual(rep_ev["task"]["conclusion"], "完成")
        self.assertEqual(rep_ev["observation"]["same_time_rows"], 3)
        self.assertTrue(rep_ev["observation"]["grid"]["complete"])
        self.assertGreater(rep_ev["observation"]["dt_s"]["min"], 0.0)

        # 4. --step 越界 / 0 / 负数 / 方向不匹配 / 平地报错
        for bad_topic, bad_step in (("上楼", 0), ("上楼", -1), ("上楼", 99), ("下楼", 1), ("全程", 0), ("全程", 5)):
            with self.subTest(up1_step=(bad_topic, bad_step)):
                with self.assertRaises(ValueError):
                    trajectory.follow_up(rep_up1, bad_topic, bad_step)
        for bad_topic, bad_step in (("下楼", 0), ("下楼", -2), ("下楼", 2), ("上楼", 1)):
            with self.subTest(dn1_step=(bad_topic, bad_step)):
                with self.assertRaises(ValueError):
                    trajectory.follow_up(rep_dn1, bad_topic, bad_step)
        m_flat, r_flat = build_multibody_fixture(
            terrain_type="平地", faces=[], levels=[0.0], wheels=two_wheels,
            stop_time_s=4.0, dt=0.1, x_start=0.0, x_end=1.0,
        )
        rep_flat = trajectory.interpret(r_flat, m_flat, [])
        for bad_topic in ("全程", "上楼", "下楼"):
            with self.assertRaises(ValueError):
                trajectory.follow_up(rep_flat, bad_topic, 1)

        # 5. 多体 readback-drill 端到端单测（含篡改检出、恢复复验、账本与原 CSV 不变、幂等复跑）
        project, sources, _, _ = self._setup_bound_helper(m_ev, r_ev, "多体读回演练")
        j_code, _ = self._run_cli(project, sources, "judge")
        self.assertEqual(j_code, 0)
        d_code, d_raw = self._run_cli(project, sources, "readback-drill")
        self.assertEqual(d_code, 0)
        drill = json.loads(d_raw)
        self.assertEqual(drill["status"], "PASS")
        self.assertTrue(drill["original_trajectory_sha256_unchanged"])
        self.assertTrue(drill["tool_ledger_unchanged"])
        self.assertEqual(drill["retest"]["status"], "PASS")
        self.assertTrue(Path(drill["failure"]).is_file())
        # 幂等复跑返回同一复验结果
        d_code2, d_raw2 = self._run_cli(project, sources, "readback-drill")
        self.assertEqual(d_code2, 0)
        self.assertEqual(json.loads(d_raw2), drill)

    def test_m5_p2_2_brief_descent_entry_text_distinguishes_not_reached_vs_abnormal(self):
        # 1. 多体双向楼梯：车体停滞在上楼首阶（尚无任何主轮到达下楼入口）
        wheels = [
            {"id": "nose", "mount": "slider1", "dx": 0.0, "dz": 0.0, "radius": 0.07, "driven": True, "torque_limit": 7.0},
            {"id": "front", "mount": "chassis", "dx": 0.2, "dz": 0.0, "radius": 0.12, "driven": True, "torque_limit": 24.0},
            {"id": "rear", "mount": "chassis", "dx": -0.2, "dz": 0.0, "radius": 0.12, "driven": True, "torque_limit": 24.0},
        ]
        mechs = [
            {"id": "slider1", "type": "直线伸缩", "mount": "chassis", "dx": 0.35, "dz": 0.05,
             "control_mode": "位置伺服", "s_min": 0.0, "s_max": 0.10, "max_force": 300.0, "max_speed": 0.2},
        ]
        faces = [1.0, 1.28, 3.0, 3.28]
        levels = [0.0, 0.12, 0.24, 0.12, 0.0]
        m_stall, r_stall = build_multibody_fixture(
            terrain_type="双向对称", faces=faces, levels=levels, wheels=wheels, mechanisms=mechs,
            stop_time_s=10.0, dt=0.1, x_start=0.0, x_end=0.9,
        )
        rep_stall = trajectory.interpret(r_stall, m_stall, [])
        for topic in ("全程", "下楼"):
            fu = trajectory.follow_up(rep_stall, topic, None)
            brief = mb_traj.format_trajectory_brief(fu, topic=topic)
            self.assertIn("入口姿态：未到达下楼入口", brief)
            self.assertNotIn("姿态/顺序异常", brief)

        # 2. 仅辅助鼻轮越过下楼入口线、主轮均未到达 -> 仍显示「未到达下楼入口」
        fu_aux_only = trajectory.follow_up(rep_stall, "全程", None)
        fu_aux_only["descent"]["wheel_entries"]["nose"] = {"time_s": 8.0, "nose_x": 3.05, "nose_z": 0.31, "pitch": 0.0}
        brief_aux = mb_traj.format_trajectory_brief(fu_aux_only, topic="全程")
        self.assertIn("入口姿态：未到达下楼入口", brief_aux)
        self.assertNotIn("姿态/顺序异常", brief_aux)

        # 3. 确实进入下楼入口但姿态/顺序异常（倒车或主轮顺序颠倒）-> 显示「姿态/顺序异常」
        fu_bad = trajectory.follow_up(rep_stall, "全程", None)
        fu_bad["descent"]["facing_and_in_order"] = False
        fu_bad["descent"]["wheel_entries"]["rear"] = {"time_s": 7.0, "rear_x": 3.05, "rear_z": 0.36, "pitch": 0.0}
        fu_bad["descent"]["wheel_entries"]["front"] = {"time_s": 8.0, "front_x": 3.05, "front_z": 0.36, "pitch": 0.0}
        brief_bad = mb_traj.format_trajectory_brief(fu_bad, topic="全程")
        self.assertIn("入口姿态：姿态/顺序异常", brief_bad)

        # 4. 正常正向通过下楼入口 -> 显示「正向通过」
        fu_ok = trajectory.follow_up(rep_stall, "全程", None)
        fu_ok["descent"]["facing_and_in_order"] = True
        brief_ok = mb_traj.format_trajectory_brief(fu_ok, topic="全程")
        self.assertIn("入口姿态：正向通过", brief_ok)

        # 5. 旧 V13Planar 平面模式未到达下楼入口 -> 同样显示「未到达下楼入口」
        planar_payload = {
            "analysis_status": "PASS",
            "scope": "二维刚性车架",
            "task": {"conclusion": "观察期内未完成"},
            "descent": {
                "entry_line_m": 7.0,
                "wheel_entries": {"Nose": None, "Front": None, "Rear": None},
                "facing_and_in_order": False,
                "entered_after_up_exit": False,
                "whole_vehicle_exit": None,
                "departed_after_entry": False,
            },
        }
        brief_planar = mb_traj.format_trajectory_brief(planar_payload, topic="下楼")
        self.assertIn("入口姿态：未到达下楼入口", brief_planar)
        self.assertNotIn("姿态/顺序异常", brief_planar)


class MultibodyP2WheelsBriefAndZeroJsonDeltaTests(TestCase):
    """V13.2 P2 轮组实支撑过阶/悬空跨越展示口径与 interpret_multibody 零 JSON 改动回归单测。"""

    def test_wheels_section_airborne_crossing_and_clean_normal_output(self):
        wheels = [
            {"id": "rear", "name": "后主轮组", "mount": "chassis", "driven": True, "dx": -0.26, "radius": 0.12, "torque_limit": 35.0},
            {"id": "front", "name": "前主轮组", "mount": "chassis", "driven": True, "dx": 0.16, "radius": 0.12, "torque_limit": 35.0},
            {"id": "nose", "name": "伸缩鼻轮组", "mount": "noseSlider", "driven": True, "dx": 0.0, "world_dx": 0.40, "radius": 0.07, "torque_limit": 12.0},
        ]
        mechs = [
            {"id": "noseSlider", "name": "前鼻轮伸缩杆", "type": "直线伸缩", "mount": "chassis",
             "control_mode": "位置伺服", "dx": 0.40, "dz": -0.02, "sMin": 0.0, "sMax": 0.12, "maxForce": 300.0, "maxSpeed": 0.15},
        ]
        faces = [1.0, 1.28, 1.56, 1.84, 2.12, 3.32, 3.60, 3.88, 4.16, 4.44]
        levels = [0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.4, 0.3, 0.2, 0.1, 0.0]

        # 1. 上行辅助轮悬空跨越 1 级（4/5 实支撑，末态越 5 级），下行全实支撑 5/5；主轮全程无悬空跨越
        manifest, rows = build_multibody_fixture(
            terrain_type="双向对称", faces=faces, levels=levels, wheels=wheels, mechanisms=mechs,
            stop_time_s=20.0, dt=0.1, x_start=0.2, x_end=5.4,
        )
        for r in rows:
            if 1.20 <= r["nose_x"] <= 1.45:
                r["nose_contactUp"] = 0.0
                r["nose_contactNormal"] = 0.0

        report = mb_traj.interpret_multibody(rows, manifest, [])
        self.assertEqual(report["analysis_status"], "PASS")
        self.assertEqual(report["wheels"]["by_id"]["nose"]["ascent_passed_steps"], 4)
        self.assertEqual(report["task"]["last_ascent_faces_with_rear_edge_past"]["nose"], 5)
        self.assertEqual(report["wheels"]["by_id"]["nose"]["descent_passed_steps"], 5)
        self.assertEqual(report["task"]["last_descent_faces_with_rear_edge_past"]["nose"], 5)

        for brief in (
            mb_traj.format_multibody_brief(trajectory.follow_up(report, "全程", None), topic="全程"),
            mb_traj.format_multibody_brief(trajectory.follow_up(report, "轮组", None), topic="轮组"),
            mb_traj.format_reopen_brief(trajectory.follow_up(report, "全程", None)),
        ):
            self.assertNotIn("逐级：", brief)
            self.assertNotIn("（）", brief)
            nose_line = next(line for line in brief.splitlines() if "nose「伸缩鼻轮组」" in line)
            front_line = next(line for line in brief.splitlines() if "front「前主轮组」" in line)
            rear_line = next(line for line in brief.splitlines() if "rear「后主轮组」" in line)
            self.assertIn("实支撑过阶：上 4/5（末态后缘越立面 5 级，含悬空跨越） 下 5/5", nose_line)
            self.assertNotIn("下 5/5（", nose_line)
            self.assertIn("实支撑过阶：上 5/5 下 5/5", front_line)
            self.assertNotIn("含悬空跨越", front_line)
            self.assertNotIn("末态后缘越立面", front_line)
            self.assertIn("实支撑过阶：上 5/5 下 5/5", rear_line)
            self.assertNotIn("含悬空跨越", rear_line)

        # 2. 上行与下行同时存在悬空跨越：双向各自清晰拼接，无多余括号
        rows_both = [dict(r) for r in rows]
        for r in rows_both:
            if 3.20 <= r["nose_x"] <= 4.00:
                r["nose_contactUp"] = 0.0
                r["nose_contactNormal"] = 0.0
        report_both = mb_traj.interpret_multibody(rows_both, manifest, [])
        nose_down_passed = report_both["wheels"]["by_id"]["nose"]["descent_passed_steps"]
        self.assertLess(nose_down_passed, 5)
        brief_both = mb_traj.format_multibody_brief(trajectory.follow_up(report_both, "轮组", None), topic="轮组")
        nose_both_line = next(line for line in brief_both.splitlines() if "nose「伸缩鼻轮组」" in line)
        self.assertIn(
            f"实支撑过阶：上 4/5（末态后缘越立面 5 级，含悬空跨越） 下 {nose_down_passed}/5（末态后缘越立面 5 级，含悬空跨越）",
            nose_both_line,
        )
        self.assertNotIn("（）", nose_both_line)

        # 3. 纯下楼悬空跨越与无悬空跨越对比 + 平地无过阶字段 + _format_wheels_section(wheels_obj) 省略 task 兼容
        down_faces = [1.0, 1.28, 1.56, 1.84]
        down_levels = [0.48, 0.36, 0.24, 0.12, 0.0]
        down_manifest, down_rows = build_multibody_fixture(
            terrain_type="纯下", faces=down_faces, levels=down_levels, wheels=wheels, mechanisms=mechs,
            stop_time_s=15.0, dt=0.1, x_start=0.2, x_end=3.0, set_support_step=False,
        )
        for r in down_rows:
            if 0.90 <= r["nose_x"] <= 1.70:
                r["nose_contactUp"] = 0.0
                r["nose_contactNormal"] = 0.0
        down_rep = mb_traj.interpret_multibody(down_rows, down_manifest, [])
        down_nose_passed = down_rep["wheels"]["by_id"]["nose"]["descent_passed_steps"]
        self.assertLess(down_nose_passed, 4)
        down_brief = mb_traj.format_multibody_brief(trajectory.follow_up(down_rep, "全程", None), topic="全程")
        down_nose_line = next(line for line in down_brief.splitlines() if "nose「伸缩鼻轮组」" in line)
        down_front_line = next(line for line in down_brief.splitlines() if "front「前主轮组」" in line)
        self.assertIn(f"实支撑过阶：下 {down_nose_passed}/4（末态后缘越立面 4 级，含悬空跨越）", down_nose_line)
        self.assertIn("实支撑过阶：下 4/4", down_front_line)
        self.assertNotIn("含悬空跨越", down_front_line)

        no_task_lines = "\n".join(mb_traj._format_wheels_section(down_rep["wheels"]))
        self.assertIn("实支撑过阶：下", no_task_lines)
        self.assertNotIn("逐级：", no_task_lines)
        self.assertNotIn("含悬空跨越", no_task_lines)

        flat_manifest, flat_rows = build_multibody_fixture(
            terrain_type="平地", faces=[], levels=[0.0], wheels=wheels[:2],
            stop_time_s=5.0, dt=0.1, x_start=0.0, x_end=1.5,
        )
        flat_rep = mb_traj.interpret_multibody(flat_rows, flat_manifest, [])
        flat_brief = mb_traj.format_multibody_brief(trajectory.follow_up(flat_rep, "轮组", None), topic="轮组")
        self.assertNotIn("实支撑过阶：", flat_brief)
        self.assertNotIn("逐级：", flat_brief)

    def test_interpret_multibody_zero_json_delta_against_fixture_and_archived_b560(self):
        # 1. 合成样本：format_multibody_brief / format_reopen_brief 不得原地改动 report，且复算严格相等
        wheels = [
            {"id": "front", "name": "前轮", "mount": "chassis", "driven": True, "dx": 0.2, "radius": 0.1, "torque_limit": 30.0},
            {"id": "rear", "name": "后轮", "mount": "chassis", "driven": True, "dx": -0.2, "radius": 0.1, "torque_limit": 30.0},
        ]
        manifest, rows = build_multibody_fixture(
            terrain_type="纯上", faces=[1.0, 1.32], levels=[0.0, 0.10, 0.20], wheels=wheels,
            stop_time_s=8.0, dt=0.1, x_start=0.2, x_end=2.2,
        )
        rep1 = mb_traj.interpret_multibody(rows, manifest, [])
        snapshot_json = json.dumps(rep1, ensure_ascii=False, allow_nan=False)
        _ = mb_traj.format_multibody_brief(trajectory.follow_up(rep1, "全程", None), topic="全程")
        _ = mb_traj.format_reopen_brief(trajectory.follow_up(rep1, "全程", None))
        self.assertEqual(json.dumps(rep1, ensure_ascii=False, allow_nan=False), snapshot_json)
        rep2 = mb_traj.interpret_multibody(rows, manifest, [])
        self.assertEqual(rep2, rep1)
        self.assertEqual(json.dumps(rep2, ensure_ascii=False, allow_nan=False), snapshot_json)

        # 2. 历史只读归档 projects/B560闭环对照03：逐字段 100% 严格相等，零改动、零写盘
        b560_ref = tools.ROOT / "projects" / "B560闭环对照03"
        if not b560_ref.is_dir():
            self.skipTest("缺少历史只读归档 projects/B560闭环对照03")
        build_root = tools.build_root(b560_ref)
        if not build_root.is_dir():
            self.skipTest("缺少 B560闭环对照03 对应的只读 tool-builds 归档")
        saved_paths = sorted(build_root.rglob("trajectory-*.json"))
        if not saved_paths:
            self.skipTest("B560闭环对照03 无已落盘 trajectory-*.json")

        def _snap(root: Path) -> dict[str, tuple[int, str]]:
            return {
                str(p.relative_to(root)): (p.stat().st_size, sha256(p.read_bytes()).hexdigest())
                for p in sorted(root.rglob("*"))
                if p.is_file()
            }

        before_proj = _snap(b560_ref)
        latest_saved = None
        for traj_path in saved_paths:
            saved = json.loads(traj_path.read_bytes())
            latest_saved = saved
            binding = saved["binding"]
            src_manifest = json.loads((Path(binding["sources"]) / "manifest.json").read_bytes())
            sim_rec = json.loads((Path(binding["simulate"]) / "tool-result.json").read_bytes())
            csv_rows, csv_err = trajectory.read_rows(Path(sim_rec["csv_path"]), sim_rec["csv_sha256"], src_manifest)
            self.assertIsNone(csv_err, f"读取 {traj_path.name} 对应 CSV 失败：{csv_err}")
            recomputed = mb_traj.interpret_multibody(csv_rows, src_manifest, [])
            saved_no_binding = {k: v for k, v in saved.items() if k != "binding"}
            self.assertEqual(recomputed, saved_no_binding, f"{traj_path.name} 复算与历史归档存在字段差异")
            self.assertEqual(
                json.dumps(recomputed, ensure_ascii=False, allow_nan=False),
                json.dumps(saved_no_binding, ensure_ascii=False, allow_nan=False),
                f"{traj_path.name} 复算 JSON 键序或数值发生偏移",
            )

        self.assertIsNotNone(latest_saved)
        fu_latest = trajectory.follow_up(latest_saved, "全程", None)
        brief_latest = mb_traj.format_multibody_brief(fu_latest, topic="全程")
        reopen_latest = mb_traj.format_reopen_brief(fu_latest)
        for text in (brief_latest, reopen_latest):
            self.assertNotIn("逐级：", text)
            nose_line = next(line for line in text.splitlines() if "nose_wheel" in line)
            front_line = next(line for line in text.splitlines() if "front_main" in line)
            rear_line = next(line for line in text.splitlines() if "rear_main" in line)
            self.assertIn("实支撑过阶：上 0/6（末态后缘越立面 2 级，含悬空跨越）", nose_line)
            self.assertIn("实支撑过阶：上 1/6", front_line)
            self.assertNotIn("含悬空跨越", front_line)
            self.assertIn("实支撑过阶：上 0/6", rear_line)
            self.assertNotIn("含悬空跨越", rear_line)

        self.assertEqual(before_proj, _snap(b560_ref))
