"""V13.2 Phase 1 定量轨迹力学诊断包（mechanics_diagnostics.py）离线单元测试。"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import sys
import unittest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WEEK14_ROOT = Path(__file__).resolve().parents[1]
if __package__ and __package__.startswith("week14"):
    from week14 import mechanics_diagnostics as md, multibody_trajectory as mb_traj
else:
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))
    try:
        from week14 import mechanics_diagnostics as md, multibody_trajectory as mb_traj
    except ModuleNotFoundError:
        if str(_WEEK14_ROOT) not in sys.path:
            sys.path.insert(0, str(_WEEK14_ROOT))
        import mechanics_diagnostics as md
        import multibody_trajectory as mb_traj

MAX_READONLY_REGRESSION_CSV_BYTES = 200 * 1024 * 1024  # 200 MB 保护阈值，跳过超大异常轨迹文件


def _base_manifest(
    *,
    faces: list[float] | None = None,
    levels: list[float] | None = None,
    terrain_type: str = "纯上",
    with_mechanisms: bool = True,
    with_aux_wheel: bool = True,
    wheel_radius: float = 0.18,
    torque_limit: float = 100.0,
) -> dict:
    if faces is None:
        faces = [2.0, 2.30]
    if levels is None:
        levels = [0.0, 0.15, 0.30]

    wheels = [
        {"id": "frontMain", "name": "前主轮", "role": "main", "mount": "chassis", "driven": True, "dx": 0.25, "dz": -0.10, "radius": wheel_radius},
        {"id": "rearMain", "name": "后主轮", "role": "main", "mount": "chassis", "driven": True, "dx": -0.25, "dz": -0.10, "radius": wheel_radius},
    ]
    mechanisms = []
    params = {
        "chassisMass": 40.0,
        "chassisPitchInertia": 2.5,
        "gravity": 9.81,
        "initialBodyX": 0.0,
        "initialBodyZ": 0.28,
        "speedTarget": 0.15,
        "nFaces": len(faces),
        "frontMain_dx": 0.25,
        "frontMain_dz": -0.10,
        "frontMain_radius": wheel_radius,
        "frontMain_wheelMass": 10.0,
        "frontMain_frictionMu": 0.8,
        "frontMain_slipScale": 0.01,
        "frontMain_torqueLimit": torque_limit,
        "rearMain_dx": -0.25,
        "rearMain_dz": -0.10,
        "rearMain_radius": wheel_radius,
        "rearMain_wheelMass": 10.0,
        "rearMain_frictionMu": 0.8,
        "rearMain_slipScale": 0.01,
        "rearMain_torqueLimit": torque_limit,
    }
    if with_mechanisms:
        mechanisms = [
            {"id": "armSwing", "name": "前摆臂", "type": "转动摆臂", "mount": "chassis", "control_mode": "位置伺服", "use_direct": False},
            {"id": "armExtend", "name": "前伸缩", "type": "直线伸缩", "mount": "armSwing", "control_mode": "位置伺服", "use_direct": False},
        ]
        params.update({
            "armSwing_dx": 0.30,
            "armSwing_dz": -0.08,
            "armSwing_armDx": 0.16,
            "armSwing_armDz": 0.0,
            "armSwing_phiMinDeg": -85.0,
            "armSwing_phiMaxDeg": 70.0,
            "armSwing_armMass": 2.0,
            "armSwing_maxTorque": 180.0,
            "armSwing_maxOmega": 0.5,
            "armExtend_dx": 0.0,
            "armExtend_dz": 0.0,
            "armExtend_axisX": 1.0,
            "armExtend_axisZ": 0.0,
            "armExtend_sMin": 0.0,
            "armExtend_sMax": 0.10,
            "armExtend_sliderMass": 3.0,
            "armExtend_maxForce": 1000.0,
            "armExtend_maxSpeed": 0.05,
        })
    if with_aux_wheel:
        mount = "armExtend" if with_mechanisms else "chassis"
        wheels.insert(
            0,
            {"id": "nosePair", "name": "鼻轮", "role": "auxiliary", "mount": mount, "driven": True, "dx": 0.45 if mount == "chassis" else 0.0, "dz": -0.05 if mount == "chassis" else 0.0, "radius": 0.07},
        )
        params.update({
            "nosePair_dx": 0.45 if mount == "chassis" else 0.0,
            "nosePair_dz": -0.05 if mount == "chassis" else 0.0,
            "nosePair_radius": 0.07,
            "nosePair_wheelMass": 5.0,
            "nosePair_frictionMu": 0.8,
            "nosePair_slipScale": 0.01,
            "nosePair_torqueLimit": 20.0,
        })

    return {
        "mapping_schema": "confirmed_multibody_v1",
        "parameters": params,
        "terrain_arrays": {
            "terrain_type": terrain_type,
            "nFaces": len(faces),
            "faces": list(faces),
            "levels": list(levels),
        },
        "multibody_spec": {
            "chassis": {"initialBodyZ": 0.28},
            "wheels": wheels,
            "mechanisms": mechanisms,
        },
        "simulation": {"stopTime": 20.0, "interval": 0.1},
    }


def _make_row(
    t: float,
    *,
    x_body: float,
    z_body: float,
    pitch: float = 0.0,
    vx: float = 0.0,
    vz: float = 0.0,
    pitch_rate: float = 0.0,
    wheels_cfg: dict[str, dict],
    mechs_cfg: dict[str, dict] | None = None,
    mech_energy: float = 100.0,
    drive_work: float = 0.0,
    diss_energy: float = 0.0,
    extra: dict[str, float] | None = None,
) -> dict[str, float]:
    row: dict[str, float] = {
        "time": t,
        "xBody": x_body,
        "zBody": z_body,
        "pitch": pitch,
        "vx": vx,
        "vz": vz,
        "pitchRate": pitch_rate,
        "mechanicalEnergy": mech_energy,
        "driveWork": drive_work,
        "dissipatedEnergy": diss_energy,
        "energyResidual": 0.0,
        "energyResidualRatio": 0.0,
        "maxCenterIntrusion": 0.0,
        "maxCompressionRatio": 0.01,
        "maxStopPenetration": 0.0,
    }
    for wid, wc in wheels_cfg.items():
        wx = wc["x"]
        wz = wc["z"]
        row.update({
            f"{wid}_x": wx,
            f"{wid}_z": wz,
            f"{wid}_vx": wc.get("vx", vx),
            f"{wid}_omegaCW": wc.get("omega", 0.0),
            f"{wid}_relOmega": wc.get("omega", 0.0),
            f"{wid}_supportStep": wc.get("supportStep", 0.0),
            f"{wid}_topSupport": wc.get("topSupport", 0.0),
            f"{wid}_contactX": wc.get("contactX", wx),
            f"{wid}_contactZ": wc.get("contactZ", wz - wc.get("radius", 0.18)),
            f"{wid}_contactUp": wc.get("contactUp", wc.get("contactNormal", 0.0)),
            f"{wid}_contactNormal": wc.get("contactNormal", 0.0),
            f"{wid}_compression": wc.get("compression", 0.001 if wc.get("contactNormal", 0.0) > 0 else 0.0),
            f"{wid}_compressionRatio": wc.get("compressionRatio", 0.005 if wc.get("contactNormal", 0.0) > 0 else 0.0),
            f"{wid}_centerIntrusion": 0.0,
            f"{wid}_driveTorque": wc.get("torque", 0.0),
        })
        if "vz" in wc:
            row[f"{wid}_vz"] = wc["vz"]
    if mechs_cfg:
        for mid, mc in mechs_cfg.items():
            if mc.get("type") == "prismatic":
                row.update({
                    f"{mid}_s": mc.get("s", 0.02),
                    f"{mid}_v": mc.get("v", 0.0),
                    f"{mid}_fDrive": mc.get("fDrive", 0.0),
                    f"{mid}_stopPenetration": mc.get("stopPen", 0.0),
                })
            else:
                row.update({
                    f"{mid}_phiDeg": mc.get("phiDeg", 0.0),
                    f"{mid}_w": mc.get("w", 0.0),
                    f"{mid}_tauDrive": mc.get("tauDrive", 0.0),
                    f"{mid}_stopTipPenetration": mc.get("stopPen", 0.0),
                })
    if extra:
        row.update(extra)
    return row


def _synthetic_pass_report(
    manifest: dict,
    *,
    conclusion: str = "观察期内未完成",
    cred_status: str = "通过",
    analysis_status: str = "PASS",
    ascent_passed: int = 0,
    ascent_total: int = 2,
    tip_over: bool = False,
    wheel_sat_s: dict[str, float] | None = None,
    wheel_peak_fn: dict[str, float] | None = None,
    mech_eff_util: dict[str, float] | None = None,
    mech_stop_mm: dict[str, float] | None = None,
) -> dict:
    wheel_sat_s = wheel_sat_s or {}
    wheel_peak_fn = wheel_peak_fn or {}
    mech_eff_util = mech_eff_util or {}
    mech_stop_mm = mech_stop_mm or {}

    wheels_by_id = {}
    for w in manifest["multibody_spec"]["wheels"]:
        wid = w["id"]
        sat_s = wheel_sat_s.get(wid, 0.0)
        wheels_by_id[wid] = {
            "id": wid,
            "max_abs_torque_Nm": 100.0 if sat_s > 0 else 20.0,
            "torque_utilization_ratio": 1.0 if sat_s > 0 else 0.2,
            "torque_saturation_duration_s": sat_s,
            "torque_saturation_ratio": min(1.0, sat_s / 20.0),
            "max_contact_normal_N": wheel_peak_fn.get(wid, 300.0),
            "max_contact_up_N": wheel_peak_fn.get(wid, 300.0),
            "ascent_passed_steps": ascent_passed,
            "ascent_total_steps": ascent_total,
            "descent_passed_steps": 0,
            "descent_total_steps": 0,
        }
    mechs_by_id = {}
    for m in manifest["multibody_spec"]["mechanisms"]:
        mid = m["id"]
        util = mech_eff_util.get(mid, 0.25)
        stop_mm = mech_stop_mm.get(mid, 0.0)
        mechs_by_id[mid] = {
            "id": mid,
            "effort": {
                "max_abs": util * (1000.0 if m["type"] == "直线伸缩" else 180.0),
                "utilization_ratio": util,
                "saturation_duration_s": 10.0 if util >= 0.99 else 0.0,
                "saturation_ratio": 0.5 if util >= 0.99 else 0.0,
            },
            "hard_stop": {
                "contact_count": 1 if stop_mm > 0 else 0,
                "contact_duration_s": 1.0 if stop_mm > 0 else 0.0,
                "max_penetration_mm": stop_mm,
                "buffer_limit_mm": 2.0,
                "within_buffer": stop_mm <= 2.0,
            },
        }
    return {
        "analysis_status": analysis_status,
        "credibility": {"status": cred_status},
        "task": {
            "conclusion": conclusion,
            "ascent_passed_steps": ascent_passed,
            "ascent_total_steps": ascent_total,
            "descent_passed_steps": 0,
            "descent_total_steps": 0,
            "tip_over_occurred": tip_over,
        },
        "wheels": {"by_id": wheels_by_id},
        "mechanisms": {"by_id": mechs_by_id},
    }


class MechanicsDiagnosticsTests(unittest.TestCase):
    def test_completed_run_reports_nominal_no_stall(self):
        manifest = _base_manifest(faces=[1.0], levels=[0.0, 0.12], with_mechanisms=False, with_aux_wheel=False)
        rows = []
        for k in range(101):
            t = k * 0.1
            xb = 0.2 + 0.15 * t
            z_front = 0.30 if xb + 0.25 >= 1.0 else 0.18
            z_rear = 0.30 if xb - 0.25 >= 1.0 else 0.18
            rows.append(
                _make_row(
                    t,
                    x_body=xb,
                    z_body=0.5 * (z_front + z_rear) + 0.10,
                    vx=0.15,
                    wheels_cfg={
                        "frontMain": {"x": xb + 0.25, "z": z_front, "vx": 0.15, "omega": 0.15 / 0.18, "contactNormal": 300.0, "contactUp": 300.0, "torque": 20.0},
                        "rearMain": {"x": xb - 0.25, "z": z_rear, "vx": 0.15, "omega": 0.15 / 0.18, "contactNormal": 300.0, "contactUp": 300.0, "torque": 20.0},
                    },
                )
            )
        report = _synthetic_pass_report(manifest, conclusion="完成", ascent_passed=1, ascent_total=1)
        diag = md.diagnose_multibody(rows, manifest, report=report)

        self.assertEqual(diag["schema_version"], md.DIAGNOSTIC_SCHEMA_VERSION)
        self.assertTrue(diag["task_completed"])
        self.assertFalse(diag["stall_localization"]["stall_detected"])
        self.assertEqual(diag["hard_bottleneck_assessment"]["classification"], "completed")
        self.assertFalse(diag["hard_bottleneck_assessment"]["suspected_hard_bottleneck"])
        self.assertFalse(diag["hard_bottleneck_assessment"]["early_stop_recommended"])
        for wid in ("frontMain", "rearMain"):
            self.assertEqual(diag["wheel_force_bottlenecks"]["by_id"][wid]["bottleneck_tag"], "nominal")

    def test_pure_flat_terrain_nfaces_zero(self):
        manifest = _base_manifest(faces=[], levels=[0.0], terrain_type="平地", with_mechanisms=False, with_aux_wheel=False)
        rows = [
            _make_row(
                k * 0.1,
                x_body=0.1 * k * 0.1,
                z_body=0.28,
                vx=0.1,
                wheels_cfg={
                    "frontMain": {"x": 0.25 + 0.01 * k, "z": 0.18, "vx": 0.1, "omega": 0.1 / 0.18, "contactNormal": 294.3, "contactUp": 294.3, "torque": 5.0},
                    "rearMain": {"x": -0.25 + 0.01 * k, "z": 0.18, "vx": 0.1, "omega": 0.1 / 0.18, "contactNormal": 294.3, "contactUp": 294.3, "torque": 5.0},
                },
            )
            for k in range(51)
        ]
        report = _synthetic_pass_report(manifest, conclusion="完成", ascent_passed=0, ascent_total=0)
        diag = md.diagnose_multibody(rows, manifest, report=report)
        self.assertIsNone(diag["vehicle_summary"]["stair_slope_deg"])
        self.assertIsNone(diag["stall_localization"]["wheels_at_stall"]["frontMain"]["next_face_index"])
        self.assertFalse(diag["geometry_clearance_check"]["any_intrusion_detected"])

    def test_pure_mechanical_hard_bottleneck_recommends_early_stop(self):
        # 阶高 0.24 m > 1.25 * r (r=0.16 m -> ratio=1.5), 双主轮均满扭矩 100/100 N·m 顶死, 车架接近水平, 无活动机构耦合
        manifest = _base_manifest(
            faces=[2.0],
            levels=[0.0, 0.24],
            with_mechanisms=False,
            with_aux_wheel=False,
            wheel_radius=0.16,
            torque_limit=100.0,
        )
        rows = []
        for k in range(121):
            t = k * 0.1
            xb = min(1.59, 0.5 + 0.4 * t)
            stalled = t >= 3.0
            vx = 0.0 if stalled else 0.4
            tau = 100.0 if stalled else 30.0
            rows.append(
                _make_row(
                    t,
                    x_body=xb,
                    z_body=0.26,
                    pitch=math.radians(3.0),
                    vx=vx,
                    wheels_cfg={
                        "frontMain": {
                            "x": xb + 0.25, "z": 0.16, "radius": 0.16, "vx": vx, "omega": 0.05,
                            "contactX": 2.0, "contactZ": 0.16, "contactNormal": 450.0, "contactUp": 100.0, "torque": tau,
                        },
                        "rearMain": {
                            "x": xb - 0.25, "z": 0.16, "radius": 0.16, "vx": vx, "omega": 0.05,
                            "contactX": xb - 0.25, "contactZ": 0.0, "contactNormal": 450.0, "contactUp": 450.0, "torque": tau,
                        },
                    },
                )
            )
        report = _synthetic_pass_report(
            manifest,
            conclusion="观察期内未完成",
            ascent_passed=0,
            ascent_total=1,
            wheel_sat_s={"frontMain": 9.0, "rearMain": 9.0},
            wheel_peak_fn={"frontMain": 450.0, "rearMain": 450.0},
        )
        diag = md.diagnose_multibody(rows, manifest, report=report)
        hb = diag["hard_bottleneck_assessment"]
        self.assertTrue(diag["stall_localization"]["stall_detected"])
        self.assertEqual(hb["classification"], "likely_mechanical_bottleneck")
        self.assertTrue(hb["suspected_hard_bottleneck"])
        self.assertTrue(hb["early_stop_recommended"])
        self.assertEqual(hb["confidence"], "high")
        codes = {i["code"] for i in hb["indicators"]}
        self.assertIn("main_wheel_torque_saturated", codes)
        self.assertIn("wheel_radius_much_smaller_than_step_rise", codes)

    def test_underloaded_slip_and_airborne_aux_classified_as_control_fixable(self):
        manifest = _base_manifest(faces=[2.0], levels=[0.0, 0.14], with_mechanisms=False, with_aux_wheel=True)
        rows = []
        for k in range(121):
            t = k * 0.1
            xb = min(1.55, 0.8 + 0.3 * t)
            stalled = t >= 3.0
            vx = 0.0 if stalled else 0.3
            rows.append(
                _make_row(
                    t,
                    x_body=xb,
                    z_body=0.28,
                    pitch=math.radians(5.0),
                    vx=vx,
                    wheels_cfg={
                        "nosePair": {
                            "x": xb + 0.45, "z": 0.25, "radius": 0.07, "vx": vx, "omega": 1.0,
                            "contactNormal": 0.0, "contactUp": 0.0, "torque": 2.0,
                        },
                        "frontMain": {
                            "x": xb + 0.25, "z": 0.18, "radius": 0.18, "vx": vx, "omega": 2.0 if stalled else 1.6,
                            "contactX": xb + 0.25, "contactZ": 0.0, "contactNormal": 55.0, "contactUp": 55.0, "torque": 18.0,
                        },
                        "rearMain": {
                            "x": xb - 0.25, "z": 0.18, "radius": 0.18, "vx": vx, "omega": 0.1,
                            "contactX": xb - 0.25, "contactZ": 0.0, "contactNormal": 520.0, "contactUp": 520.0, "torque": 25.0,
                        },
                    },
                )
            )
        report = _synthetic_pass_report(manifest, conclusion="观察期内未完成", ascent_passed=0, ascent_total=1)
        diag = md.diagnose_multibody(rows, manifest, report=report)
        wb = diag["wheel_force_bottlenecks"]["by_id"]
        self.assertEqual(wb["nosePair"]["bottleneck_tag"], "airborne_no_support")
        self.assertEqual(wb["frontMain"]["bottleneck_tag"], "traction_slip_underloaded")
        self.assertEqual(wb["rearMain"]["bottleneck_tag"], "underdriven_control_output")
        hb = diag["hard_bottleneck_assessment"]
        self.assertEqual(hb["classification"], "control_fixable_likely")
        self.assertFalse(hb["early_stop_recommended"])
        prims = {op["primitive"] for op in hb["control_opportunities"]}
        self.assertIn("TractionWheelDrive", prims)
        self.assertIn("ContactConfirm", prims)

    def test_all_driven_mains_sustained_friction_spinout_triggers_early_stop(self):
        # 双主轮均承重良好且同时高速打滑空转（摩擦圆饱和），无活动机构偏载耦合 -> 判为高置信度抓地力/摩擦硬瓶颈
        manifest = _base_manifest(faces=[2.0], levels=[0.0, 0.14], with_mechanisms=False, with_aux_wheel=False)
        rows = []
        for k in range(121):
            t = k * 0.1
            xb = min(1.55, 0.8 + 0.3 * t)
            stalled = t >= 3.0
            vx = 0.0 if stalled else 0.3
            rows.append(
                _make_row(
                    t,
                    x_body=xb,
                    z_body=0.28,
                    pitch=math.radians(4.0),
                    vx=vx,
                    wheels_cfg={
                        "frontMain": {
                            "x": xb + 0.25, "z": 0.18, "radius": 0.18, "vx": vx, "omega": 3.0 if stalled else 1.6,
                            "contactX": xb + 0.25, "contactZ": 0.0, "contactNormal": 290.0, "contactUp": 290.0, "torque": 60.0,
                        },
                        "rearMain": {
                            "x": xb - 0.25, "z": 0.18, "radius": 0.18, "vx": vx, "omega": 3.0 if stalled else 1.6,
                            "contactX": xb - 0.25, "contactZ": 0.0, "contactNormal": 290.0, "contactUp": 290.0, "torque": 60.0,
                        },
                    },
                )
            )
        report = _synthetic_pass_report(manifest, conclusion="观察期内未完成", ascent_passed=0, ascent_total=1)
        diag = md.diagnose_multibody(rows, manifest, report=report)
        hb = diag["hard_bottleneck_assessment"]
        self.assertEqual(hb["classification"], "likely_mechanical_bottleneck")
        self.assertTrue(hb["early_stop_recommended"])
        self.assertIn("all_driven_mains_friction_saturated", {i["code"] for i in hb["indicators"]})

    def test_mixed_pitch_coupling_with_rear_torque_saturation_no_premature_early_stop(self):
        # 真实离地翘头过仰：停滞时前主轮脱离第 2 级踏面悬空 +90 mm（excess≈10.4° >= 5°），同时摆臂逼近下限、后轮满扭矩顶死
        manifest = _base_manifest(faces=[2.0, 2.29], levels=[0.0, 0.155, 0.31], with_mechanisms=True, with_aux_wheel=True)
        rows = []
        for k in range(121):
            t = k * 0.1
            stalled = t >= 2.5
            xb = 2.07 if stalled else 1.2 + 0.35 * t
            pitch_rad = math.radians(44.5 if stalled else 5.0)
            rows.append(
                _make_row(
                    t,
                    x_body=xb,
                    z_body=0.52 if stalled else 0.30,
                    pitch=pitch_rad,
                    vx=0.0 if stalled else 0.35,
                    wheels_cfg={
                        "nosePair": {
                            "x": 2.51, "z": 0.39, "radius": 0.07, "vx": 0.0, "omega": 1.0,
                            "contactX": 2.58, "contactZ": 0.39, "contactNormal": 85.0, "contactUp": 0.0, "torque": 5.0,
                        },
                        "frontMain": {
                            "x": 2.288, "z": 0.580 if stalled else 0.490, "radius": 0.18, "vx": 0.0, "omega": 0.45,
                            "contactX": 2.29, "contactZ": 0.31,
                            "contactNormal": 0.0 if stalled else 200.0,
                            "contactUp": 0.0 if stalled else 200.0,
                            "torque": 10.0,
                        },
                        "rearMain": {
                            "x": 1.822, "z": 0.180, "radius": 0.18, "vx": 0.0, "omega": 0.30,
                            "contactX": 2.00, "contactZ": 0.155, "contactNormal": 320.0, "contactUp": 45.0, "torque": 100.0 if stalled else 30.0,
                        },
                    },
                    mechs_cfg={
                        "armSwing": {"type": "revolute", "phiDeg": -81.0 if stalled else -10.0, "w": 0.0, "tauDrive": 65.0, "stopPen": 0.0},
                        "armExtend": {"type": "prismatic", "s": 0.03, "v": 0.0, "fDrive": 200.0, "stopPen": 0.0005 if stalled else 0.0},
                    },
                )
            )
        report = _synthetic_pass_report(
            manifest,
            conclusion="观察期内未完成",
            ascent_passed=0,
            ascent_total=2,
            wheel_sat_s={"rearMain": 9.5},
            wheel_peak_fn={"rearMain": 1400.0, "frontMain": 200.0, "nosePair": 85.0},
            mech_eff_util={"armSwing": 0.36, "armExtend": 0.20},
            mech_stop_mm={"armExtend": 0.5},
        )
        diag = md.diagnose_multibody(rows, manifest, report=report)
        wb = diag["wheel_force_bottlenecks"]["by_id"]
        self.assertEqual(wb["rearMain"]["bottleneck_tag"], "torque_and_friction_saturated")
        self.assertEqual(diag["stall_localization"]["wheels_at_stall"]["rearMain"]["contact_mode"], "corner_wedge")
        self.assertEqual(diag["stall_localization"]["wheels_at_stall"]["nosePair"]["contact_mode"], "riser_push")
        self.assertIn("near_lower_limit", diag["mechanism_diagnostics"]["by_id"]["armSwing"]["diagnostic_flags"])
        self.assertIn("hard_stop_hit", diag["mechanism_diagnostics"]["by_id"]["armExtend"]["diagnostic_flags"])

        pg = diag["pitch_geometry"]
        self.assertFalse(pg["terrain_locked_pitch"])
        self.assertEqual(pg["lifted_side"], "front")
        self.assertGreaterEqual(pg["excess_over_terrain_pitch_deg"], 5.0)

        hb = diag["hard_bottleneck_assessment"]
        self.assertEqual(hb["classification"], "mixed_control_and_mechanics")
        self.assertTrue(hb["suspected_hard_bottleneck"])
        self.assertFalse(hb["early_stop_recommended"])
        codes = {i["code"] for i in hb["indicators"]}
        self.assertIn("main_wheel_torque_saturated", codes)
        self.assertIn("pitch_actuator_overdrive_coupling", codes)
        prims = {op["primitive"] for op in hb["control_opportunities"]}
        self.assertTrue({"PitchGuard", "SequentialStageLatch", "RateLimitedRamp"}.issubset(prims))

    def test_mechanism_tracking_error_when_cmd_exported_vs_absent(self):
        manifest = _base_manifest(faces=[2.0], levels=[0.0, 0.14], with_mechanisms=True, with_aux_wheel=False)
        base_rows = []
        with_cmd_rows = []
        for k in range(81):
            t = k * 0.1
            row = _make_row(
                t,
                x_body=1.2,
                z_body=0.28,
                wheels_cfg={
                    "frontMain": {"x": 1.45, "z": 0.18, "contactNormal": 300.0, "contactUp": 300.0, "torque": 10.0},
                    "rearMain": {"x": 0.95, "z": 0.18, "contactNormal": 300.0, "contactUp": 300.0, "torque": 10.0},
                },
                mechs_cfg={
                    "armSwing": {"type": "revolute", "phiDeg": -20.0, "w": 0.0, "tauDrive": 20.0, "stopPen": 0.0},
                    "armExtend": {"type": "prismatic", "s": 0.02, "v": 0.0, "fDrive": 50.0, "stopPen": 0.0},
                },
            )
            base_rows.append(row)
            cmd_row = dict(row, armSwing_cmdDeg=-10.0, armExtend_cmdS=0.05)
            with_cmd_rows.append(cmd_row)

        report = _synthetic_pass_report(manifest, conclusion="观察期内未完成", ascent_passed=0, ascent_total=1)
        d_absent = md.diagnose_multibody(base_rows, manifest, report=report)
        self.assertFalse(d_absent["mechanism_diagnostics"]["by_id"]["armSwing"]["tracking"]["available"])
        self.assertFalse(d_absent["mechanism_diagnostics"]["by_id"]["armExtend"]["tracking"]["available"])

        d_present = md.diagnose_multibody(with_cmd_rows, manifest, report=report)
        tr_swing = d_present["mechanism_diagnostics"]["by_id"]["armSwing"]["tracking"]
        tr_ext = d_present["mechanism_diagnostics"]["by_id"]["armExtend"]["tracking"]
        self.assertTrue(tr_swing["available"])
        self.assertAlmostEqual(tr_swing["max_abs_error"], 10.0, places=6)
        self.assertIn("tracking_error_high", d_present["mechanism_diagnostics"]["by_id"]["armSwing"]["diagnostic_flags"])
        self.assertTrue(tr_ext["available"])
        self.assertAlmostEqual(tr_ext["max_abs_error"], 0.03, places=6)
        self.assertIn("tracking_error_high", d_present["mechanism_diagnostics"]["by_id"]["armExtend"]["diagnostic_flags"])

    def test_post_hoc_geometry_clearance_detects_arm_intrusion(self):
        manifest = _base_manifest(faces=[1.0], levels=[0.0, 0.20], with_mechanisms=True, with_aux_wheel=False)
        # 车架在 (0.65, 0.28), armSwing 根部在 (0.95, 0.20), 向下摆角 -60° -> 末端深入 (1.03, 0.06) 穿入 x>=1.0, z<=0.20 台阶实体！
        rows = [
            _make_row(
                k * 0.1,
                x_body=0.65,
                z_body=0.28,
                pitch=0.0,
                wheels_cfg={
                    "frontMain": {"x": 0.90, "z": 0.18, "contactNormal": 300.0, "contactUp": 300.0, "torque": 10.0},
                    "rearMain": {"x": 0.40, "z": 0.18, "contactNormal": 300.0, "contactUp": 300.0, "torque": 10.0},
                },
                mechs_cfg={
                    "armSwing": {"type": "revolute", "phiDeg": -60.0, "w": 0.0, "tauDrive": 10.0, "stopPen": 0.0},
                    "armExtend": {"type": "prismatic", "s": 0.05, "v": 0.0, "fDrive": 10.0, "stopPen": 0.0},
                },
            )
            for k in range(81)
        ]
        report = _synthetic_pass_report(manifest, conclusion="观察期内未完成", ascent_passed=0, ascent_total=1)
        diag = md.diagnose_multibody(rows, manifest, report=report)
        gc = diag["geometry_clearance_check"]
        self.assertTrue(gc["any_intrusion_detected"])
        self.assertTrue(gc["mechanism_links"]["armSwing"]["intrusion_detected"])
        self.assertLess(gc["mechanism_links"]["armSwing"]["min_clearance_m"], -0.02)
        codes = {i["code"] for i in diag["hard_bottleneck_assessment"]["indicators"]}
        self.assertIn("post_hoc_geometry_clearance_intrusion", codes)

    def test_slip_reconstruction_matches_contact_patch_and_handles_duplicate_time_rows(self):
        manifest = _base_manifest(faces=[2.0], levels=[0.0, 0.15], with_mechanisms=False, with_aux_wheel=False, wheel_radius=0.20)
        # 在平地上 vx=0.10, omega=1.5 rad/s, r=0.20 -> pointVX = vx - r*omega = 0.10 - 0.30 = -0.20 m/s -> |slip| = 0.20 m/s
        # 故意插入 dt==0 的重复事件行，确认有限差分 vz 不产生除零或 NaN
        times = [0.0, 0.1, 0.1, 0.2, 0.3]
        rows = [
            _make_row(
                t,
                x_body=0.5,
                z_body=0.30,
                vx=0.10,
                wheels_cfg={
                    "frontMain": {
                        "x": 0.75, "z": 0.20, "radius": 0.20, "vx": 0.10, "omega": 1.5,
                        "contactX": 0.75, "contactZ": 0.0, "contactNormal": 300.0, "contactUp": 300.0, "torque": 20.0,
                    },
                    "rearMain": {
                        "x": 0.25, "z": 0.20, "radius": 0.20, "vx": 0.10, "omega": 0.5,
                        "contactX": 0.25, "contactZ": 0.0, "contactNormal": 300.0, "contactUp": 300.0, "torque": 20.0,
                    },
                },
            )
            for t in times
        ]
        report = _synthetic_pass_report(manifest, conclusion="观察期内未完成", ascent_passed=0, ascent_total=1)
        diag = md.diagnose_multibody(rows, manifest, report=report)
        slip_front = diag["wheel_force_bottlenecks"]["by_id"]["frontMain"]["focus_window"]["slip"]
        slip_rear = diag["wheel_force_bottlenecks"]["by_id"]["rearMain"]["focus_window"]["slip"]
        self.assertEqual(slip_front["vz_source"], "finite_difference_z")
        self.assertAlmostEqual(slip_front["mean_abs_tangential_slip_m_s"], 0.20, places=6)
        self.assertAlmostEqual(slip_rear["mean_abs_tangential_slip_m_s"], 0.0, places=6)
        self.assertAlmostEqual(slip_front["mean_friction_util_in_contact"], abs(math.tanh(0.20 / 0.01)), places=6)

    def test_credibility_invalid_returns_early_stop(self):
        manifest = _base_manifest(faces=[], levels=[0.0], terrain_type="平地", with_mechanisms=False, with_aux_wheel=False)
        rows = [
            _make_row(
                k * 0.1,
                x_body=0.0,
                z_body=0.28,
                wheels_cfg={
                    "frontMain": {"x": 0.25, "z": 0.18, "contactNormal": 200.0, "contactUp": 200.0, "torque": 0.0},
                    "rearMain": {"x": -0.25, "z": 0.18, "contactNormal": 200.0, "contactUp": 200.0, "torque": 0.0},
                },
            )
            for k in range(11)
        ]
        report = _synthetic_pass_report(manifest, conclusion="结果不可信", cred_status="不通过", analysis_status="PASS")
        diag = md.diagnose_multibody(rows, manifest, report=report)
        self.assertEqual(diag["hard_bottleneck_assessment"]["classification"], "credibility_invalid")
        self.assertTrue(diag["hard_bottleneck_assessment"]["early_stop_recommended"])

    def test_does_not_mutate_interpret_multibody_report_or_manifest(self):
        manifest = _base_manifest(faces=[1.0], levels=[0.0, 0.10], with_mechanisms=False, with_aux_wheel=False)
        rows = [
            _make_row(
                k * 0.1,
                x_body=0.2 + 0.05 * k * 0.1,
                z_body=0.28,
                vx=0.05,
                wheels_cfg={
                    "frontMain": {"x": 0.45 + 0.005 * k, "z": 0.18, "vx": 0.05, "omega": 0.05 / 0.18, "contactNormal": 300.0, "contactUp": 300.0, "torque": 10.0},
                    "rearMain": {"x": -0.05 + 0.005 * k, "z": 0.18, "vx": 0.05, "omega": 0.05 / 0.18, "contactNormal": 300.0, "contactUp": 300.0, "torque": 10.0},
                },
            )
            for k in range(201)
        ]
        manifest_copy = copy.deepcopy(manifest)
        report_before = mb_traj.interpret_multibody(rows, manifest)
        report_json_before = json.dumps(report_before, sort_keys=True, ensure_ascii=False)

        diag = md.diagnose_multibody(rows, manifest, report=report_before)
        report_json_after = json.dumps(report_before, sort_keys=True, ensure_ascii=False)
        report_fresh = json.dumps(mb_traj.interpret_multibody(rows, manifest), sort_keys=True, ensure_ascii=False)

        self.assertEqual(manifest, manifest_copy)
        self.assertEqual(report_json_before, report_json_after)
        self.assertEqual(report_json_before, report_fresh)

        compact = md.compact_feedback_payload(diag)
        brief = md.format_diagnostics_brief(diag)
        self.assertTrue(json.dumps(compact, ensure_ascii=False))
        for heading in ("1. 卡阶定位", "2. 轮组受力瓶颈", "3. 活动机构诊断", "4. 2D 中心线后验净距", "5. 机械硬瓶颈初判"):
            self.assertIn(heading, brief)

    def test_descent_terrain_and_passive_wheel_auto_interpret(self):
        manifest = _base_manifest(
            faces=[2.0, 2.30],
            levels=[0.30, 0.15, 0.0],
            terrain_type="纯下",
            with_mechanisms=False,
            with_aux_wheel=True,
        )
        # 将辅助轮设为被动轮
        manifest["multibody_spec"]["wheels"][0]["driven"] = False
        manifest["parameters"].pop("nosePair_torqueLimit", None)
        rows = []
        for k in range(101):
            t = k * 0.1
            xb = min(1.50, 0.8 + 0.3 * t)
            stalled = t >= 3.0
            vx = 0.0 if stalled else 0.3
            rows.append(
                _make_row(
                    t,
                    x_body=xb,
                    z_body=0.58,
                    pitch=math.radians(-4.0),
                    vx=vx,
                    wheels_cfg={
                        "nosePair": {
                            "x": xb + 0.45, "z": 0.37, "radius": 0.07, "vx": vx, "omega": 0.0,
                            "contactX": xb + 0.45, "contactZ": 0.30, "contactNormal": 80.0, "contactUp": 80.0, "torque": 0.0,
                        },
                        "frontMain": {
                            "x": xb + 0.25, "z": 0.48, "radius": 0.18, "vx": vx, "omega": 0.0,
                            "contactX": xb + 0.25, "contactZ": 0.30, "contactNormal": 300.0, "contactUp": 300.0, "torque": 15.0,
                        },
                        "rearMain": {
                            "x": xb - 0.25, "z": 0.48, "radius": 0.18, "vx": vx, "omega": 0.0,
                            "contactX": xb - 0.25, "contactZ": 0.30, "contactNormal": 300.0, "contactUp": 300.0, "torque": 15.0,
                        },
                    },
                )
            )
        # report=None 自动调用 interpret_multibody
        diag = md.diagnose_multibody(rows, manifest)
        self.assertEqual(diag["terrain_type"], "纯下")
        self.assertEqual(diag["stall_localization"]["wheels_at_stall"]["frontMain"]["next_face_type"], "descent_drop")
        self.assertFalse(diag["wheel_force_bottlenecks"]["by_id"]["nosePair"]["driven"])
        self.assertIsNone(diag["wheel_force_bottlenecks"]["by_id"]["nosePair"]["focus_window"]["mean_utilization_ratio"])
        self.assertNotIn(
            "wheel_radius_much_smaller_than_step_rise",
            {i["code"] for i in diag["hard_bottleneck_assessment"]["indicators"]},
        )

    def test_real_b560_readonly_baseline_diagnostics(self):
        """在既有 B560终验01 真实 30,002 行轨迹上做只读诊断回归验证（不修改任何归档文件）。"""
        root = Path(__file__).resolve().parent.parent
        csv_path = root / "results" / "tool-builds" / "10f595739598fb9e03395c28" / "compile-01-6320f3187afaa26a" / "run-01_res.csv"
        manifest_path = (
            root
            / "projects"
            / "B560终验01"
            / "双源码"
            / "装配-f36b23b3c1c356f0cebb61c81548302a8af2c97e56bbeefd5c774c57dd0751b3"
            / "manifest.json"
        )
        report_path = (
            root
            / "results"
            / "tool-builds"
            / "10f595739598fb9e03395c28"
            / "simulate-01-6320f3187afaa26a"
            / "trajectory-21c2048d9e95b613a24b5422ac1090d86d0e4a82ff6b1d9ff8ddac201b889ca0.json"
        )
        if not (csv_path.is_file() and manifest_path.is_file() and report_path.is_file()):
            self.skipTest("本地缺少 B560终验01 只读基线样本，跳过实测轨迹回归。")

        b560_dir = root / "projects" / "B560终验01"
        b560_before = sorted(
            (str(p.relative_to(b560_dir)), p.stat().st_size, p.stat().st_mtime_ns)
            for p in b560_dir.rglob("*")
            if p.is_file()
        )
        diag = md.diagnose_saved_run(csv_path, manifest_path, report_path)
        b560_after = sorted(
            (str(p.relative_to(b560_dir)), p.stat().st_size, p.stat().st_mtime_ns)
            for p in b560_dir.rglob("*")
            if p.is_file()
        )
        self.assertEqual(b560_before, b560_after, "B560终验01 只读归档目录发生意外变动。")
        self.assertEqual(diag["task_conclusion"], "观察期内未完成")
        self.assertTrue(diag["stall_localization"]["stall_detected"])
        self.assertFalse(diag["time_window_truncated"])
        self.assertGreater(diag["stall_localization"]["peak_pitch_focus"]["pitch_deg"], 34.0)
        self.assertEqual(diag["wheel_force_bottlenecks"]["primary_bottleneck_wheels"][0], "rearMain")
        self.assertEqual(diag["wheel_force_bottlenecks"]["by_id"]["rearMain"]["bottleneck_tag"], "torque_and_friction_saturated")
        self.assertEqual(diag["wheel_force_bottlenecks"]["by_id"]["frontMain"]["bottleneck_tag"], "traction_slip_underloaded")
        self.assertEqual(diag["wheel_force_bottlenecks"]["by_id"]["nosePair"]["bottleneck_tag"], "riser_blocked_no_lift")
        self.assertIn("near_lower_limit", diag["mechanism_diagnostics"]["by_id"]["armSwing"]["diagnostic_flags"])
        self.assertIn("hard_stop_hit", diag["mechanism_diagnostics"]["by_id"]["armExtend"]["diagnostic_flags"])
        self.assertFalse(diag["geometry_clearance_check"]["any_intrusion_detected"])

        # V13.2 修正后物理事实：B560 ~33.6° 仰角为前后主轮均接地锁死的楼梯几何仰角，绝不误判为摆臂顶翘
        pg = diag["pitch_geometry"]
        self.assertTrue(pg["applicable"])
        self.assertTrue(pg["terrain_locked_pitch"])
        self.assertEqual(pg["excess_over_terrain_pitch_deg"], 0.0)
        self.assertEqual(pg["lifted_side"], "none")
        self.assertGreater(pg["recommended_pitch_guard_floor_deg"], 39.0)

        hb = diag["hard_bottleneck_assessment"]
        self.assertEqual(hb["classification"], "mixed_control_and_mechanics")
        self.assertFalse(hb["early_stop_recommended"])
        indicator_map = {ind["code"]: ind for ind in hb["indicators"]}
        self.assertNotIn("pitch_actuator_overdrive_coupling", indicator_map)

        # V13.2 辅助轮立面水平倒推力：B560 nosePair 检出 ~83-90 N、占车重 ~11%
        abp = diag["aux_wheel_riser_backward_push"]
        self.assertTrue(abp["applicable"])
        self.assertTrue(abp["detected"])
        self.assertEqual(abp["affected_wheel_ids"], ["nosePair"])
        self.assertGreaterEqual(abp["total_mean_backward_push_N"], 83.0)
        self.assertLessEqual(abp["total_mean_backward_push_N"], 92.0)
        self.assertGreaterEqual(abp["weight_ratio"], 0.10)
        self.assertLessEqual(abp["weight_ratio"], 0.13)
        self.assertIn("aux_wheel_riser_backward_push", indicator_map)

        # V13.2 准静态核算与活动机构防误杀：输出定量参考（severity="medium"）且 early_stop_recommended=False
        qsc = diag["quasi_static_climbing_check"]
        self.assertTrue(qsc["applicable"])
        self.assertTrue(qsc["has_active_mechanisms"])
        self.assertTrue(qsc["quasi_static_infeasible"])
        self.assertTrue(qsc["mechanism_protection_applied"])
        self.assertFalse(qsc["hard_early_stop_eligible"])
        self.assertEqual(qsc["severity"], "medium")
        self.assertEqual(qsc["primary_blocked_wheel_id"], "rearMain")
        self.assertTrue(qsc["load_transfer_hint"])
        self.assertIn("quasi_static_infeasible", indicator_map)
        self.assertEqual(indicator_map["quasi_static_infeasible"]["severity"], "medium")

        compact = md.compact_feedback_payload(diag)
        self.assertTrue(json.dumps(compact, ensure_ascii=False))
        brief = md.format_diagnostics_brief(diag)
        self.assertIn("俯仰几何因果", brief)
        self.assertIn("辅助轮立面倒推力", brief)
        self.assertIn("6. 准静态越阶可行性核算", brief)

    def test_pitch_geometry_terrain_locked_vs_lifted_overdrive_contrast(self):
        """对照测试：双主轮接地锁死仰角不误触发耦合 vs 真实离地过仰（>=5° 或逼近限位致单侧悬空）触发耦合。"""
        manifest = _base_manifest(faces=[2.0, 2.29], levels=[0.0, 0.155, 0.31], with_mechanisms=True, with_aux_wheel=False)

        def _build_rows(front_z: float, front_fn: float, pitch_deg: float) -> list[dict[str, float]]:
            out = []
            for k in range(101):
                t = k * 0.1
                stalled = t >= 2.0
                xb = 2.07 if stalled else 1.2 + 0.43 * t
                out.append(
                    _make_row(
                        t,
                        x_body=xb,
                        z_body=0.47,
                        pitch=math.radians(pitch_deg if stalled else 4.0),
                        vx=0.0 if stalled else 0.43,
                        wheels_cfg={
                            "frontMain": {
                                "x": 2.288, "z": front_z if stalled else 0.18, "radius": 0.18,
                                "vx": 0.0 if stalled else 0.43, "omega": 0.3,
                                "contactX": 2.29, "contactZ": 0.31 if stalled else 0.0,
                                "contactNormal": front_fn if stalled else 250.0,
                                "contactUp": front_fn if stalled else 250.0,
                                "torque": 15.0,
                            },
                            "rearMain": {
                                "x": 1.822, "z": 0.180, "radius": 0.18,
                                "vx": 0.0 if stalled else 0.43, "omega": 0.3,
                                "contactX": 2.00, "contactZ": 0.155,
                                "contactNormal": 320.0, "contactUp": 45.0,
                                "torque": 100.0 if stalled else 25.0,
                            },
                        },
                        mechs_cfg={
                            "armSwing": {"type": "revolute", "phiDeg": -82.0 if stalled else 0.0, "w": 0.0, "tauDrive": 40.0, "stopPen": 0.0},
                            "armExtend": {"type": "prismatic", "s": 0.02, "v": 0.0, "fDrive": 100.0, "stopPen": 0.0},
                        },
                    )
                )
            return out

        report = _synthetic_pass_report(
            manifest, conclusion="观察期内未完成", ascent_passed=0, ascent_total=2, wheel_sat_s={"rearMain": 8.0}
        )

        # 1. 双主轮均接地（frontMain 在 z=0.490 贴紧 0.31 踏面, Fn=70 N）-> 地形锁死仰角，不触发过仰耦合
        diag_locked = md.diagnose_multibody(_build_rows(front_z=0.490, front_fn=70.0, pitch_deg=33.6), manifest, report=report)
        pg_locked = diag_locked["pitch_geometry"]
        self.assertTrue(pg_locked["terrain_locked_pitch"])
        self.assertEqual(pg_locked["excess_over_terrain_pitch_deg"], 0.0)
        self.assertEqual(pg_locked["lifted_side"], "none")
        self.assertGreater(pg_locked["recommended_pitch_guard_floor_deg"], 39.0)
        codes_locked = {ind["code"] for ind in diag_locked["hard_bottleneck_assessment"]["indicators"]}
        self.assertNotIn("pitch_actuator_overdrive_coupling", codes_locked)

        # 2. 前主轮真实离地悬空 +80 mm（L=0.50 m -> arcsin(0.08/0.50)=9.21° >= 5°）-> 触发过仰耦合
        diag_lifted = md.diagnose_multibody(_build_rows(front_z=0.570, front_fn=0.0, pitch_deg=42.8), manifest, report=report)
        pg_lifted = diag_lifted["pitch_geometry"]
        self.assertFalse(pg_lifted["terrain_locked_pitch"])
        self.assertEqual(pg_lifted["lifted_side"], "front")
        self.assertAlmostEqual(pg_lifted["lift_clearance_m"], 0.08, delta=0.002)
        self.assertAlmostEqual(pg_lifted["excess_over_terrain_pitch_deg"], math.degrees(math.asin(0.08 / 0.50)), delta=0.2)
        codes_lifted = {ind["code"] for ind in diag_lifted["hard_bottleneck_assessment"]["indicators"]}
        self.assertIn("pitch_actuator_overdrive_coupling", codes_lifted)
        prims_lifted = {op["primitive"] for op in diag_lifted["hard_bottleneck_assessment"]["control_opportunities"]}
        self.assertIn("PitchGuard", prims_lifted)

        # 3. 活动机构逼近限位且单侧主轮持续悬空卸载（即使抬高 30 mm < 5° 也应检出卸载耦合）
        diag_unload = md.diagnose_multibody(_build_rows(front_z=0.520, front_fn=0.0, pitch_deg=37.0), manifest, report=report)
        pg_unload = diag_unload["pitch_geometry"]
        self.assertFalse(pg_unload["terrain_locked_pitch"])
        self.assertLess(pg_unload["excess_over_terrain_pitch_deg"], 5.0)
        codes_unload = {ind["code"] for ind in diag_unload["hard_bottleneck_assessment"]["indicators"]}
        self.assertIn("pitch_actuator_overdrive_coupling", codes_unload)

    def test_aux_wheel_riser_backward_push_ascent_vs_descent(self):
        """辅助轮立面水平倒推力：上升工况准确定量检出，纯下楼工况不误报。"""
        # 上升工况：nosePair 顶在立面上（contactX > nosePair_x -> nx = -1.0, Fn = 88 N）
        manifest_up = _base_manifest(faces=[2.0], levels=[0.0, 0.155], terrain_type="纯上", with_mechanisms=True, with_aux_wheel=True)
        rows_up = []
        for k in range(101):
            t = k * 0.1
            stalled = t >= 2.0
            xb = 1.65 if stalled else 1.0 + 0.32 * t
            rows_up.append(
                _make_row(
                    t,
                    x_body=xb,
                    z_body=0.28,
                    vx=0.0 if stalled else 0.32,
                    wheels_cfg={
                        "nosePair": {
                            "x": 1.93, "z": 0.10, "radius": 0.07, "vx": 0.0, "omega": 1.0,
                            "contactX": 2.00, "contactZ": 0.10,
                            "contactNormal": 88.0 if stalled else 0.0,
                            "contactUp": 0.0, "torque": 6.0,
                        },
                        "frontMain": {
                            "x": 1.80, "z": 0.18, "radius": 0.18, "vx": 0.0, "omega": 0.2,
                            "contactX": 1.80, "contactZ": 0.0, "contactNormal": 320.0, "contactUp": 320.0, "torque": 30.0,
                        },
                        "rearMain": {
                            "x": 1.30, "z": 0.18, "radius": 0.18, "vx": 0.0, "omega": 0.2,
                            "contactX": 1.30, "contactZ": 0.0, "contactNormal": 320.0, "contactUp": 320.0, "torque": 30.0,
                        },
                    },
                    mechs_cfg={
                        "armSwing": {"type": "revolute", "phiDeg": -20.0, "w": 0.0, "tauDrive": 20.0, "stopPen": 0.0},
                        "armExtend": {"type": "prismatic", "s": 0.02, "v": 0.0, "fDrive": 50.0, "stopPen": 0.0},
                    },
                )
            )
        report_up = _synthetic_pass_report(manifest_up, conclusion="观察期内未完成", ascent_passed=0, ascent_total=1)
        diag_up = md.diagnose_multibody(rows_up, manifest_up, report=report_up)
        abp_up = diag_up["aux_wheel_riser_backward_push"]
        self.assertTrue(abp_up["applicable"])
        self.assertTrue(abp_up["detected"])
        self.assertEqual(abp_up["affected_wheel_ids"], ["nosePair"])
        self.assertAlmostEqual(abp_up["total_mean_backward_push_N"], 88.0, places=2)
        self.assertAlmostEqual(abp_up["total_peak_backward_push_N"], 88.0, places=2)
        self.assertAlmostEqual(abp_up["weight_ratio"], 88.0 / diag_up["vehicle_summary"]["weight_N"], places=4)
        self.assertIn("aux_wheel_riser_backward_push", {i["code"] for i in diag_up["hard_bottleneck_assessment"]["indicators"]})
        compact_up = md.compact_feedback_payload(diag_up)
        self.assertTrue(compact_up["aux_wheel_riser_backward_push"]["detected"])
        self.assertIn("辅助轮立面倒推力", md.format_diagnostics_brief(diag_up))

        # 纯下楼工况：不适用且绝不误报上升立面倒推力
        manifest_down = _base_manifest(faces=[2.0], levels=[0.155, 0.0], terrain_type="纯下", with_mechanisms=True, with_aux_wheel=True)
        report_down = _synthetic_pass_report(manifest_down, conclusion="观察期内未完成", ascent_passed=0, ascent_total=0)
        diag_down = md.diagnose_multibody(rows_up, manifest_down, report=report_down)
        abp_down = diag_down["aux_wheel_riser_backward_push"]
        self.assertFalse(abp_down["applicable"])
        self.assertFalse(abp_down["detected"])
        self.assertEqual(abp_down["total_mean_backward_push_N"], 0.0)
        self.assertNotIn("aux_wheel_riser_backward_push", {i["code"] for i in diag_down["hard_bottleneck_assessment"]["indicators"]})

    def test_quasi_static_climbing_fixed_early_stop_vs_active_mechanism_protection(self):
        """准静态越阶可行性核算：纯固定轮硬无解触发第 0 轮早停 vs 带活动机构车仅参考防误杀，另测 h>=r 无除零。"""
        def _build_scenario(with_mechanisms: bool, step_rise: float = 0.16, mu: float = 0.6) -> dict:
            manifest = _base_manifest(
                faces=[2.0],
                levels=[0.0, step_rise],
                with_mechanisms=with_mechanisms,
                with_aux_wheel=False,
                wheel_radius=0.18,
                torque_limit=100.0,
            )
            manifest["parameters"]["frontMain_frictionMu"] = mu
            manifest["parameters"]["rearMain_frictionMu"] = mu
            rows = []
            for k in range(101):
                t = k * 0.1
                stalled = t >= 2.0
                xb = 2.07 if stalled else 1.2 + 0.43 * t
                # 故意令扭矩未饱和且无高速打滑，单独检验准静态核算的判别能力
                mechs_cfg = (
                    {
                        "armSwing": {"type": "revolute", "phiDeg": -10.0, "w": 0.0, "tauDrive": 20.0, "stopPen": 0.0},
                        "armExtend": {"type": "prismatic", "s": 0.02, "v": 0.0, "fDrive": 40.0, "stopPen": 0.0},
                    }
                    if with_mechanisms
                    else None
                )
                rows.append(
                    _make_row(
                        t,
                        x_body=xb,
                        z_body=0.36,
                        pitch=math.radians(18.0 if stalled else 0.0),
                        vx=0.0 if stalled else 0.43,
                        wheels_cfg={
                            "frontMain": {
                                "x": 2.32, "z": step_rise + 0.18, "radius": 0.18,
                                "vx": 0.0, "omega": 0.0,
                                "contactX": 2.32, "contactZ": step_rise,
                                "contactNormal": 150.0, "contactUp": 150.0, "torque": 10.0,
                            },
                            "rearMain": {
                                "x": 1.821, "z": 0.180, "radius": 0.18,
                                "vx": 0.0, "omega": 0.0,
                                "contactX": 2.00, "contactZ": min(step_rise, 0.180),
                                "contactNormal": 300.0, "contactUp": 33.3 if step_rise < 0.18 else 0.0, "torque": 40.0,
                            },
                        },
                        mechs_cfg=mechs_cfg,
                    )
                )
            report = _synthetic_pass_report(manifest, conclusion="观察期内未完成", ascent_passed=0, ascent_total=1)
            return md.diagnose_multibody(rows, manifest, report=report)

        # 1. 纯固定轮（mechanisms.count == 0）：准静态硬无解 -> 触发第 0 轮早停
        diag_fixed = _build_scenario(with_mechanisms=False, step_rise=0.16, mu=0.6)
        qsc_fixed = diag_fixed["quasi_static_climbing_check"]
        self.assertTrue(qsc_fixed["applicable"])
        self.assertFalse(qsc_fixed["has_active_mechanisms"])
        self.assertFalse(qsc_fixed["mechanism_protection_applied"])
        self.assertTrue(qsc_fixed["quasi_static_infeasible"])
        self.assertTrue(qsc_fixed["hard_early_stop_eligible"])
        self.assertEqual(qsc_fixed["severity"], "high")
        rw = qsc_fixed["by_wheel"]["rearMain"]
        expected_h_self = 0.18 * (1.0 - 1.0 / math.sqrt(1.0 + 0.6 * 0.6))
        self.assertAlmostEqual(rw["h_max_self_m"], expected_h_self, places=6)
        self.assertTrue(rw["exceeds_self_climb_limit"])
        self.assertLess(rw["net_traction_margin_N"], -100.0)
        self.assertLess(rw["critical_load_share_max"], rw["wheel_load_share"])
        hb_fixed = diag_fixed["hard_bottleneck_assessment"]
        self.assertEqual(hb_fixed["classification"], "likely_mechanical_bottleneck")
        self.assertTrue(hb_fixed["early_stop_recommended"])
        self.assertIn("quasi_static_infeasible", {i["code"] for i in hb_fixed["indicators"]})

        # 2. 带活动机构车（mechanisms.count > 0）：同位姿防误杀 -> severity="medium"，绝不触发早停
        diag_mech = _build_scenario(with_mechanisms=True, step_rise=0.16, mu=0.6)
        qsc_mech = diag_mech["quasi_static_climbing_check"]
        self.assertTrue(qsc_mech["applicable"])
        self.assertTrue(qsc_mech["has_active_mechanisms"])
        self.assertTrue(qsc_mech["mechanism_protection_applied"])
        self.assertTrue(qsc_mech["quasi_static_infeasible"])
        self.assertFalse(qsc_mech["hard_early_stop_eligible"])
        self.assertEqual(qsc_mech["severity"], "medium")
        self.assertTrue(qsc_mech["load_transfer_hint"])
        hb_mech = diag_mech["hard_bottleneck_assessment"]
        self.assertFalse(hb_mech["early_stop_recommended"])
        qs_ind = next(i for i in hb_mech["indicators"] if i["code"] == "quasi_static_infeasible")
        self.assertEqual(qs_ind["severity"], "medium")

        # 3. h >= r 且 mu = 0 不可攀几何壁面边界测试（无除零、全有限、可序列化）
        diag_wall_zero = _build_scenario(with_mechanisms=False, step_rise=0.22, mu=0.0)
        rw_wall_zero = diag_wall_zero["quasi_static_climbing_check"]["by_wheel"]["rearMain"]
        self.assertTrue(rw_wall_zero["wall_blocked"])
        self.assertIsNone(rw_wall_zero["required_push_coeff"])
        self.assertIsNone(rw_wall_zero["required_push_N"])
        self.assertFalse(rw_wall_zero["quasi_static_feasible"])
        self.assertTrue(diag_wall_zero["hard_bottleneck_assessment"]["early_stop_recommended"])
        self.assertTrue(json.dumps(md.compact_feedback_payload(diag_wall_zero), ensure_ascii=False))

        # 4. h >= r 且 mu > 0（垂直壁面摩擦上限 1/mu，同样无除零且判不可攀）
        diag_wall_pos = _build_scenario(with_mechanisms=False, step_rise=0.22, mu=0.8)
        rw_wall_pos = diag_wall_pos["quasi_static_climbing_check"]["by_wheel"]["rearMain"]
        self.assertTrue(rw_wall_pos["wall_blocked"])
        self.assertAlmostEqual(rw_wall_pos["required_push_coeff"], 1.0 / 0.8, places=6)
        self.assertFalse(rw_wall_pos["quasi_static_feasible"])
        self.assertTrue(diag_wall_pos["hard_bottleneck_assessment"]["early_stop_recommended"])
        self.assertIn("几何立面硬阻挡", diag_wall_pos["quasi_static_climbing_check"]["summary"])
        self.assertNotIn("净余量 +", diag_wall_pos["quasi_static_climbing_check"]["summary"])
        brief_wall = md.format_diagnostics_brief(diag_wall_pos)
        self.assertIn("几何壁面硬阻挡 r<=h", brief_wall)
        self.assertIn("无准静态翻越几何路径", brief_wall)

    def test_time_window_truncated_slow_progress_not_stalled(self):
        """观察窗减速截断：未完成且未卡死、末段仍以 >0.02 m/s 沿前进方向推进时准确标记且不早停。"""
        manifest = _base_manifest(faces=[2.0, 2.30], levels=[0.0, 0.12, 0.24], with_mechanisms=False, with_aux_wheel=False)

        def _cruise_rows(speed: float, duration_s: float = 20.0) -> list[dict[str, float]]:
            steps = int(round(duration_s / 0.1))
            out = []
            for k in range(steps + 1):
                t = k * 0.1
                xb = 0.2 + speed * t
                out.append(
                    _make_row(
                        t,
                        x_body=xb,
                        z_body=0.28,
                        vx=speed,
                        wheels_cfg={
                            "frontMain": {
                                "x": xb + 0.25, "z": 0.18, "radius": 0.18, "vx": speed, "omega": speed / 0.18,
                                "contactNormal": 294.3, "contactUp": 294.3, "torque": 12.0,
                            },
                            "rearMain": {
                                "x": xb - 0.25, "z": 0.18, "radius": 0.18, "vx": speed, "omega": speed / 0.18,
                                "contactNormal": 294.3, "contactUp": 294.3, "torque": 12.0,
                            },
                        },
                    )
                )
            return out

        report = _synthetic_pass_report(manifest, conclusion="仍在推进", ascent_passed=0, ascent_total=2)

        # 1. 正常 20 s 观察窗，末段 10 s 均速 0.05 m/s > 0.02 m/s
        diag = md.diagnose_multibody(_cruise_rows(0.05, 20.0), manifest, report=report)
        self.assertFalse(diag["task_completed"])
        self.assertFalse(diag["stall_localization"]["stall_detected"])
        self.assertTrue(diag["time_window_truncated"])
        self.assertTrue(diag["stall_localization"]["time_window_truncated"])
        twt = diag["stall_localization"]["time_window_truncation"]
        self.assertAlmostEqual(twt["tail_mean_speed_mps"], 0.05, places=4)
        self.assertGreater(twt["remaining_distance_m"], 1.0)
        self.assertAlmostEqual(twt["estimated_remaining_time_s"], twt["remaining_distance_m"] / 0.05, places=2)
        hb = diag["hard_bottleneck_assessment"]
        self.assertEqual(hb["classification"], "control_fixable_likely")
        self.assertFalse(hb["suspected_hard_bottleneck"])
        self.assertFalse(hb["early_stop_recommended"])
        self.assertIn("time_window_truncated", {i["code"] for i in hb["indicators"]})
        self.assertTrue(md.compact_feedback_payload(diag)["time_window_truncated"])
        self.assertIn("观察窗减速截断", md.format_diagnostics_brief(diag))

        # 2. 短时长（6 s < 10 s）取末段可用窗口仍准确识别
        diag_short = md.diagnose_multibody(_cruise_rows(0.05, 6.0), manifest, report=report)
        self.assertTrue(diag_short["time_window_truncated"])
        self.assertAlmostEqual(diag_short["stall_localization"]["time_window_truncation"]["tail_window_duration_s"], 6.0, places=3)

        # 3. 极慢蠕动 0.005 m/s <= 0.02 m/s 不标记为 time_window_truncated
        diag_creep = md.diagnose_multibody(_cruise_rows(0.005, 20.0), manifest, report=report)
        self.assertFalse(diag_creep["time_window_truncated"])

        # 4. 纯下楼正向推进慢速截断同样准确识别
        manifest_down = _base_manifest(
            faces=[2.0, 2.30], levels=[0.24, 0.12, 0.0], terrain_type="纯下", with_mechanisms=False, with_aux_wheel=False
        )
        rows_down = []
        for k in range(201):
            t = k * 0.1
            xb = 0.2 + 0.04 * t
            rows_down.append(
                _make_row(
                    t,
                    x_body=xb,
                    z_body=0.52,
                    vx=0.04,
                    wheels_cfg={
                        "frontMain": {
                            "x": xb + 0.25, "z": 0.42, "radius": 0.18, "vx": 0.04, "omega": 0.04 / 0.18,
                            "contactX": xb + 0.25, "contactZ": 0.24, "contactNormal": 294.3, "contactUp": 294.3, "torque": 10.0,
                        },
                        "rearMain": {
                            "x": xb - 0.25, "z": 0.42, "radius": 0.18, "vx": 0.04, "omega": 0.04 / 0.18,
                            "contactX": xb - 0.25, "contactZ": 0.24, "contactNormal": 294.3, "contactUp": 294.3, "torque": 10.0,
                        },
                    },
                )
            )
        report_down = _synthetic_pass_report(manifest_down, conclusion="仍在推进", ascent_passed=0, ascent_total=0)
        diag_down = md.diagnose_multibody(rows_down, manifest_down, report=report_down)
        self.assertTrue(diag_down["time_window_truncated"])
        self.assertFalse(diag_down["hard_bottleneck_assessment"]["early_stop_recommended"])

    def test_real_m5_non_b560_archives_readonly_regression(self):
        """在 4 个小体积非 B560 M5 真实归档上做严格只读回归（>200 MB CSV 自动跳过，缺档自动 skip，且验证目录与账本零改动）。"""
        root = Path(__file__).resolve().parent.parent
        archive_specs = [
            {
                "name": "M5终审_纯四轮不等阶纯上",
                "terrain_type": "纯上",
                "task_completed": False,
                "stall_detected": True,
                "time_window_truncated": False,
                "terrain_locked_pitch": True,
                "aux_applicable": False,
                "aux_detected": False,
                "qs_applicable": True,
                "qs_infeasible": True,
                "early_stop": True,
            },
            {
                "name": "M5复验_摆臂纯下高台_R2",
                "terrain_type": "纯下",
                "task_completed": True,
                "stall_detected": False,
                "time_window_truncated": False,
                "terrain_locked_pitch": None,  # 下楼越沿瞬态悬空允许非锁死
                "aux_applicable": False,
                "aux_detected": False,
                "qs_applicable": False,
                "qs_infeasible": False,
                "early_stop": False,
            },
            {
                "name": "M5复验_零台阶平地巡航_R2",
                "terrain_type": "平地",
                "task_completed": True,
                "stall_detected": False,
                "time_window_truncated": False,
                "terrain_locked_pitch": True,
                "aux_applicable": False,
                "aux_detected": False,
                "qs_applicable": False,
                "qs_infeasible": False,
                "early_stop": False,
            },
            {
                "name": "M5终验预演_稀疏后置摆臂双向",
                "terrain_type": "双向对称",
                "task_completed": False,
                "stall_detected": True,
                "time_window_truncated": False,
                "terrain_locked_pitch": True,
                "aux_applicable": True,
                "aux_detected": False,
                "qs_applicable": True,
                "qs_infeasible": False,
                "early_stop": False,
            },
        ]

        def _snapshot_project(proj_dir: Path) -> tuple[list[tuple[str, int, int]], str]:
            files_meta = sorted(
                (str(p.relative_to(proj_dir)), p.stat().st_size, p.stat().st_mtime_ns)
                for p in proj_dir.rglob("*")
                if p.is_file()
            )
            db_path = proj_dir / "执行记录" / "工具账本.sqlite"
            db_sha = hashlib.sha256(db_path.read_bytes()).hexdigest() if db_path.is_file() else ""
            return files_meta, db_sha

        def _locate_run_readonly(proj_dir: Path) -> tuple[Path, Path, Path] | None:
            manifests = sorted((proj_dir / "双源码").rglob("manifest.json")) if (proj_dir / "双源码").is_dir() else []
            db_path = proj_dir / "执行记录" / "工具账本.sqlite"
            if not manifests or not db_path.is_file():
                return None
            con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
            try:
                row = con.execute(
                    "SELECT result FROM attempts WHERE operation='simulate' ORDER BY number DESC LIMIT 1"
                ).fetchone()
            finally:
                con.close()
            if not row:
                return None
            res = json.loads(row[0])
            csv_p = Path(res["csv_path"]) if res.get("csv_path") else None
            ev_dir = Path(res["evidence_dir"]) if res.get("evidence_dir") else None
            if csv_p is None or not csv_p.is_file() or ev_dir is None or not ev_dir.is_dir():
                return None
            if csv_p.stat().st_size > MAX_READONLY_REGRESSION_CSV_BYTES:
                return None
            traj_files = sorted(ev_dir.glob("trajectory-*.json"))
            if not traj_files:
                return None
            return csv_p, manifests[-1], traj_files[-1]

        ran_count = 0
        for spec in archive_specs:
            proj_dir = root / "projects" / spec["name"]
            if not proj_dir.is_dir():
                continue
            located = _locate_run_readonly(proj_dir)
            if located is None:
                continue
            csv_p, manifest_p, report_p = located
            with self.subTest(archive=spec["name"]):
                snap_before = _snapshot_project(proj_dir)
                diag = md.diagnose_saved_run(csv_p, manifest_p, report_p)
                snap_after = _snapshot_project(proj_dir)
                self.assertEqual(snap_before, snap_after, f"归档目录或工具账本发生意外变动：{spec['name']}")

                # 顶层 schema 与序列化校验
                self.assertEqual(diag["schema_version"], md.DIAGNOSTIC_SCHEMA_VERSION)
                for key in (
                    "terrain_type",
                    "task_completed",
                    "time_window_truncated",
                    "stall_localization",
                    "pitch_geometry",
                    "wheel_force_bottlenecks",
                    "aux_wheel_riser_backward_push",
                    "mechanism_diagnostics",
                    "geometry_clearance_check",
                    "quasi_static_climbing_check",
                    "hard_bottleneck_assessment",
                ):
                    self.assertIn(key, diag)

                compact = md.compact_feedback_payload(diag)
                self.assertTrue(json.dumps(compact, ensure_ascii=False))
                brief = md.format_diagnostics_brief(diag)
                for heading in (
                    "1. 卡阶定位",
                    "2. 轮组受力瓶颈",
                    "3. 活动机构诊断",
                    "4. 2D 中心线后验净距",
                    "5. 机械硬瓶颈初判",
                    "6. 准静态越阶可行性核算",
                ):
                    self.assertIn(heading, brief)

                # 分车型物理判据合理性验证
                self.assertEqual(diag["terrain_type"], spec["terrain_type"])
                self.assertEqual(diag["task_completed"], spec["task_completed"])
                self.assertEqual(diag["stall_localization"]["stall_detected"], spec["stall_detected"])
                self.assertEqual(diag["time_window_truncated"], spec["time_window_truncated"])
                if spec["terrain_locked_pitch"] is not None:
                    self.assertEqual(diag["pitch_geometry"]["terrain_locked_pitch"], spec["terrain_locked_pitch"])
                    if spec["terrain_locked_pitch"]:
                        self.assertEqual(diag["pitch_geometry"]["excess_over_terrain_pitch_deg"], 0.0)
                self.assertEqual(diag["aux_wheel_riser_backward_push"]["applicable"], spec["aux_applicable"])
                self.assertEqual(diag["aux_wheel_riser_backward_push"]["detected"], spec["aux_detected"])
                self.assertEqual(diag["quasi_static_climbing_check"]["applicable"], spec["qs_applicable"])
                self.assertEqual(diag["quasi_static_climbing_check"]["quasi_static_infeasible"], spec["qs_infeasible"])
                self.assertEqual(diag["hard_bottleneck_assessment"]["early_stop_recommended"], spec["early_stop"])
                ran_count += 1

        if ran_count == 0:
            self.skipTest("本地环境中缺少全部 4 个非 B560 M5 回归归档或其小体积 CSV，跳过多车型只读回归。")

    def test_transient_stall_breakout_switches_focus_to_terminal_stall(self):
        """过渡短停 + 后续前进 >0.05 m + 终端停滞（复现 B560 R0 场景）：跳过过渡短停并切至 terminal_stall_window。"""
        manifest = _base_manifest(faces=[2.0, 2.29], levels=[0.0, 0.155, 0.31], with_mechanisms=True, with_aux_wheel=True)
        manifest["parameters"]["frontMain_frictionMu"] = 0.90
        manifest["parameters"]["rearMain_frictionMu"] = 0.90
        rows = []
        for k in range(451):
            t = k * 0.1  # 0.0 .. 45.0 s
            if t < 5.0:
                xb = 0.80 + 0.15 * t
                vx = 0.15
                pitch = 0.0
                front_x, front_z, front_cx, front_cz, front_fn, front_up = xb + 0.25, 0.18, xb + 0.25, 0.0, 300.0, 300.0
                rear_x, rear_z, rear_cx, rear_cz, rear_fn, rear_up = xb - 0.25, 0.18, xb - 0.25, 0.0, 300.0, 300.0
                nose_x, nose_z, nose_fn = xb + 0.45, 0.23, 20.0
            elif t <= 11.0:
                # 过渡短停 6.0 s（xBody 在 [1.55, 1.56] 内，范围 10 mm <= 20 mm）
                xb = 1.55 + 0.01 * ((t - 5.0) / 6.0)
                vx = 0.0
                pitch = math.radians(1.5)
                front_x, front_z, front_cx, front_cz, front_fn, front_up = xb + 0.25, 0.18, 2.00, 0.155, 280.0, 60.0
                rear_x, rear_z, rear_cx, rear_cz, rear_fn, rear_up = xb - 0.25, 0.18, xb - 0.25, 0.0, 480.0, 480.0
                nose_x, nose_z, nose_fn = xb + 0.45, 0.23, 5.0
            elif t < 20.0:
                # 克服短停，前向推进 +0.51 m（>> 0.05 m）爬上第一级台阶
                u = (t - 11.0) / 9.0
                xb = 1.56 + 0.51 * u
                vx = 0.51 / 9.0
                pitch = math.radians(1.5 + 32.0 * u)
                front_x, front_z, front_cx, front_cz, front_fn, front_up = 1.81 + 0.48 * u, 0.18 + 0.31 * u, 2.29, 0.31, 300.0, 300.0
                rear_x, rear_z, rear_cx, rear_cz, rear_fn, rear_up = 1.31 + 0.51 * u, 0.18, 1.31 + 0.51 * u, 0.0, 450.0, 450.0
                nose_x, nose_z, nose_fn = xb + 0.45, 0.50, 0.0
            else:
                # 终端停滞 [20.0s, 45.0s]：rearMain 卡在首阶立面、nosePair 悬空
                xb = 2.07
                vx = 0.0
                pitch = math.radians(33.6)
                front_x, front_z, front_cx, front_cz, front_fn, front_up = 2.29, 0.49, 2.29, 0.31, 220.0, 220.0
                rear_x, rear_z, rear_cx, rear_cz, rear_fn, rear_up = 1.821, 0.18, 2.00, 0.155, 320.0, 45.0
                nose_x, nose_z, nose_fn = 2.52, 0.66, 0.0

            rows.append(
                _make_row(
                    t,
                    x_body=xb,
                    z_body=0.37 if t >= 20.0 else 0.28,
                    pitch=pitch,
                    vx=vx,
                    wheels_cfg={
                        "nosePair": {
                            "x": nose_x, "z": nose_z, "radius": 0.07, "vx": vx, "omega": 0.0,
                            "contactX": nose_x, "contactZ": nose_z - 0.07, "contactNormal": nose_fn, "contactUp": nose_fn, "torque": 0.0,
                        },
                        "frontMain": {
                            "x": front_x, "z": front_z, "radius": 0.18, "vx": vx, "omega": 0.1,
                            "contactX": front_cx, "contactZ": front_cz, "contactNormal": front_fn, "contactUp": front_up, "torque": 35.0,
                        },
                        "rearMain": {
                            "x": rear_x, "z": rear_z, "radius": 0.18, "vx": vx, "omega": 0.1,
                            "contactX": rear_cx, "contactZ": rear_cz, "contactNormal": rear_fn, "contactUp": rear_up, "torque": 40.0,
                        },
                    },
                    mechs_cfg={
                        "armSwing": {"type": "revolute", "phiDeg": 16.5, "w": 0.0, "tauDrive": 20.0, "stopPen": 0.0},
                        "armExtend": {"type": "prismatic", "s": 0.0, "v": 0.0, "fDrive": 30.0, "stopPen": 0.0},
                    },
                )
            )
        report = _synthetic_pass_report(manifest, conclusion="观察期内未完成", ascent_passed=0, ascent_total=2)
        diag = md.diagnose_multibody(rows, manifest, report=report)
        sl = diag["stall_localization"]
        self.assertTrue(sl["stall_detected"])
        self.assertEqual(sl["focus_window"]["mode"], "terminal_stall_window")
        self.assertGreaterEqual(sl["focus_window"]["start_s"], 19.5)
        self.assertAlmostEqual(sl["focus_window"]["end_s"], 45.0, places=2)
        self.assertEqual(sl["transient_stalls_skipped"], 1)
        self.assertTrue(sl["first_stall"]["overcome_transient"])
        self.assertGreater(sl["first_stall"]["post_forward_advance_m"], 0.45)
        self.assertEqual(diag["wheel_force_bottlenecks"]["by_id"]["nosePair"]["bottleneck_tag"], "airborne_no_support")
        self.assertEqual(diag["quasi_static_climbing_check"]["primary_blocked_wheel_id"], "rearMain")
        self.assertTrue(diag["quasi_static_climbing_check"]["quasi_static_infeasible"])
        brief = md.format_diagnostics_brief(diag)
        self.assertIn("（已跳过 1 段过渡短停）", brief)
        self.assertEqual(md.compact_feedback_payload(diag)["transient_stalls_skipped"], 1)

    def test_multi_step_transient_stalls_skipped_before_terminal_stall(self):
        """多阶过渡短停 + 终端停滞：跳过全部 2 段已克服短停并切至 terminal_stall_window。"""
        manifest = _base_manifest(faces=[1.5, 1.8, 2.1], levels=[0.0, 0.12, 0.24, 0.36], with_mechanisms=False, with_aux_wheel=False)
        rows = []
        for k in range(501):
            t = k * 0.1  # 0 .. 50 s
            if t < 4.0:
                xb = 0.5 + 0.125 * t  # 0.5 -> 1.0
            elif t <= 10.0:
                xb = 1.0  # 过渡短停 1 (6s)
            elif t < 16.0:
                xb = 1.0 + 0.05 * (t - 10.0)  # 1.0 -> 1.3 (+0.30m)
            elif t <= 22.0:
                xb = 1.3  # 过渡短停 2 (6s)
            elif t < 28.0:
                xb = 1.3 + 0.05 * (t - 22.0)  # 1.3 -> 1.6 (+0.30m)
            else:
                xb = 1.6  # 终端停滞 [28.0s, 50.0s]
            rows.append(
                _make_row(
                    t,
                    x_body=xb,
                    z_body=0.28,
                    vx=0.0 if (4.0 <= t <= 10.0 or 16.0 <= t <= 22.0 or t >= 28.0) else 0.05,
                    wheels_cfg={
                        "frontMain": {"x": xb + 0.25, "z": 0.18, "contactNormal": 280.0, "contactUp": 280.0, "torque": 25.0},
                        "rearMain": {"x": xb - 0.25, "z": 0.18, "contactNormal": 300.0, "contactUp": 300.0, "torque": 25.0},
                    },
                )
            )
        report = _synthetic_pass_report(manifest, conclusion="观察期内未完成", ascent_passed=1, ascent_total=3)
        diag = md.diagnose_multibody(rows, manifest, report=report)
        sl = diag["stall_localization"]
        self.assertTrue(sl["stall_detected"])
        self.assertEqual(sl["focus_window"]["mode"], "terminal_stall_window")
        self.assertEqual(sl["transient_stalls_skipped"], 2)
        self.assertGreaterEqual(sl["focus_window"]["start_s"], 27.5)
        self.assertIn("（已跳过 2 段过渡短停）", md.format_diagnostics_brief(diag))

    def test_transient_stall_recovery_triggers_time_window_truncated(self):
        """过渡短停后恢复稳定推进且无终端停滞：stall_detected=False，交由 time_window_truncated 识别。"""
        manifest = _base_manifest(faces=[3.0, 3.3], levels=[0.0, 0.12, 0.24], with_mechanisms=False, with_aux_wheel=False)
        rows = []
        for k in range(301):
            t = k * 0.1  # 0 .. 30 s
            if t < 4.0:
                xb = 0.2 + 0.10 * t  # 0.2 -> 0.6
                vx = 0.10
            elif t <= 10.0:
                xb = 0.6  # 过渡短停 6 s
                vx = 0.0
            else:
                xb = 0.6 + 0.06 * (t - 10.0)  # 恢复以 0.06 m/s 前进 1.20 m
                vx = 0.06
            rows.append(
                _make_row(
                    t,
                    x_body=xb,
                    z_body=0.28,
                    vx=vx,
                    wheels_cfg={
                        "frontMain": {"x": xb + 0.25, "z": 0.18, "vx": vx, "omega": vx / 0.18, "contactNormal": 294.0, "contactUp": 294.0, "torque": 12.0},
                        "rearMain": {"x": xb - 0.25, "z": 0.18, "vx": vx, "omega": vx / 0.18, "contactNormal": 294.0, "contactUp": 294.0, "torque": 12.0},
                    },
                )
            )
        report = _synthetic_pass_report(manifest, conclusion="仍在推进", ascent_passed=0, ascent_total=2)
        diag = md.diagnose_multibody(rows, manifest, report=report)
        sl = diag["stall_localization"]
        self.assertFalse(sl["stall_detected"])
        self.assertEqual(sl["transient_stalls_skipped"], 1)
        self.assertTrue(diag["time_window_truncated"])
        self.assertTrue(sl["time_window_truncation"]["detected"])
        self.assertAlmostEqual(sl["time_window_truncation"]["tail_mean_speed_mps"], 0.06, places=4)
        self.assertEqual(diag["hard_bottleneck_assessment"]["classification"], "control_fixable_likely")
        self.assertIn("（已跳过 1 段过渡短停）", md.format_diagnostics_brief(diag))

    def test_no_terminal_stall_with_post_stall_oscillation_above_20mm_keeps_stall_detected(self):
        """无终端停滞（末段振荡峰峰值 >20 mm）但未突破 50 mm 前进：必须准确保持 stall_detected=True。"""
        manifest = _base_manifest(faces=[2.0], levels=[0.0, 0.14], with_mechanisms=False, with_aux_wheel=False)
        rows = []
        for k in range(251):
            t = k * 0.1  # 0 .. 25 s
            if t < 3.0:
                xb = 0.8 + 0.20 * t  # 0.8 -> 1.4
                vx = 0.20
            elif t <= 11.0:
                xb = 1.40  # 卡滞窗 8 s
                vx = 0.0
            else:
                # 峰峰值 36 mm (> 20 mm -> term_osc=False)，但最大前向仅 1.418 (+18 mm < 50 mm -> 非克服过渡短停)
                xb = 1.40 + 0.018 * math.sin(2.0 * math.pi * 0.5 * (t - 11.0))
                vx = 0.018 * math.pi * math.cos(2.0 * math.pi * 0.5 * (t - 11.0))
            rows.append(
                _make_row(
                    t,
                    x_body=xb,
                    z_body=0.28,
                    vx=vx,
                    wheels_cfg={
                        "frontMain": {"x": xb + 0.25, "z": 0.18, "vx": vx, "omega": 0.2, "contactNormal": 290.0, "contactUp": 290.0, "torque": 30.0},
                        "rearMain": {"x": xb - 0.25, "z": 0.18, "vx": vx, "omega": 0.2, "contactNormal": 300.0, "contactUp": 300.0, "torque": 30.0},
                    },
                )
            )
        report = _synthetic_pass_report(manifest, conclusion="观察期内未完成", ascent_passed=0, ascent_total=1)
        diag = md.diagnose_multibody(rows, manifest, report=report)
        sl = diag["stall_localization"]
        self.assertFalse(sl["terminal_stall"]["detected"])
        self.assertTrue(sl["stall_detected"])
        self.assertEqual(sl["transient_stalls_skipped"], 0)
        self.assertFalse(sl["first_stall"]["overcome_transient"])
        self.assertLess(sl["first_stall"]["post_forward_advance_m"], md.STALL_BREAKOUT_ADVANCE_M)
        self.assertAlmostEqual(sl["focus_window"]["start_s"], 3.0, delta=0.2)
        self.assertAlmostEqual(sl["focus_window"]["end_s"], 11.1, delta=0.3)

    def test_post_tip_over_wreckage_selects_pre_tip_over_stall_window(self):
        """翻车后残骸场景：跳过翻车后的静止残骸，聚焦翻车前最后一个未克服停滞窗 pre_tip_over_stall_window。"""
        manifest = _base_manifest(faces=[2.0], levels=[0.0, 0.15], with_mechanisms=False, with_aux_wheel=False)
        rows = []
        for k in range(351):
            t = k * 0.1  # 0 .. 35 s
            if t < 3.0:
                xb, pitch = 0.6 + 0.20 * t, 0.0
            elif t <= 10.0:
                xb, pitch = 1.20, math.radians(15.0)  # 翻车前真实卡滞窗 [3s, 10s]
            elif t < 12.0:
                xb, pitch = 1.20 + 0.01 * (t - 10.0), math.radians(15.0 + 45.0 * (t - 10.0))  # 11.7s 突破 90° 翻车
            else:
                xb, pitch = 1.22, math.radians(110.0)  # 翻车后静止残骸 [12s, 35s]
            rows.append(
                _make_row(
                    t,
                    x_body=xb,
                    z_body=0.28,
                    pitch=pitch,
                    wheels_cfg={
                        "frontMain": {"x": xb + 0.25, "z": 0.18, "contactNormal": 200.0, "contactUp": 200.0, "torque": 25.0},
                        "rearMain": {"x": xb - 0.25, "z": 0.18, "contactNormal": 350.0, "contactUp": 350.0, "torque": 25.0},
                    },
                )
            )
        report = _synthetic_pass_report(manifest, conclusion="未完成（发生翻车）", ascent_passed=0, ascent_total=1, tip_over=True)
        diag = md.diagnose_multibody(rows, manifest, report=report)
        sl = diag["stall_localization"]
        self.assertTrue(sl["stall_detected"])
        self.assertEqual(sl["focus_window"]["mode"], "pre_tip_over_stall_window")
        self.assertLess(sl["focus_window"]["end_s"], 12.0)
        self.assertLess(abs(sl["pose_at_end"]["pitch_deg"]), 90.0)

    def test_aux_lever_sign_positive_vs_negative_general_geometry_hints(self):
        """通用几何符号 sign(x_aux_contact - x_front_support)：正值报撬棍加重后轮并区分配重，负值报向下承托分担后轮。"""
        def _build_layout(aux_x_at_stall: float, aux_dx_mount: float) -> dict:
            manifest = _base_manifest(faces=[2.0], levels=[0.0, 0.16], with_mechanisms=True, with_aux_wheel=True)
            manifest["parameters"]["frontMain_frictionMu"] = 0.70
            manifest["parameters"]["rearMain_frictionMu"] = 0.70
            manifest["parameters"]["armSwing_dx"] = aux_dx_mount
            rows = []
            for k in range(101):
                t = k * 0.1
                stalled = t >= 2.0
                xb = 2.07 if stalled else 1.2 + 0.43 * t
                rows.append(
                    _make_row(
                        t,
                        x_body=xb,
                        z_body=0.36,
                        pitch=math.radians(20.0 if stalled else 0.0),
                        vx=0.0 if stalled else 0.43,
                        wheels_cfg={
                            "nosePair": {
                                "x": aux_x_at_stall if stalled else xb + aux_dx_mount,
                                "z": 0.35, "radius": 0.07, "vx": 0.0, "omega": 0.0,
                                "contactX": aux_x_at_stall if stalled else xb + aux_dx_mount,
                                "contactZ": 0.28, "contactNormal": 0.0, "contactUp": 0.0, "torque": 0.0,
                            },
                            "frontMain": {
                                "x": 2.32, "z": 0.34, "radius": 0.18, "vx": 0.0, "omega": 0.0,
                                "contactX": 2.32, "contactZ": 0.16, "contactNormal": 180.0, "contactUp": 180.0, "torque": 15.0,
                            },
                            "rearMain": {
                                "x": 1.82, "z": 0.18, "radius": 0.18, "vx": 0.0, "omega": 0.0,
                                "contactX": 2.00, "contactZ": 0.16, "contactNormal": 300.0, "contactUp": 40.0, "torque": 35.0,
                            },
                        },
                        mechs_cfg={
                            "armSwing": {"type": "revolute", "phiDeg": 10.0, "w": 0.0, "tauDrive": 20.0, "stopPen": 0.0},
                            "armExtend": {"type": "prismatic", "s": 0.02, "v": 0.0, "fDrive": 30.0, "stopPen": 0.0},
                        },
                    )
                )
            report = _synthetic_pass_report(manifest, conclusion="观察期内未完成", ascent_passed=0, ascent_total=1)
            return md.diagnose_multibody(rows, manifest, report=report)

        # 布局 A：辅助接触点在前主轮支点前方（x_aux = 2.57 > x_front = 2.32，span = 0.50 -> dFz_rear/dFn_aux = +0.50）
        diag_ahead = _build_layout(aux_x_at_stall=2.57, aux_dx_mount=0.35)
        qsc_ahead = diag_ahead["quasi_static_climbing_check"]
        lev_ahead = qsc_ahead["aux_lever_analysis"]
        self.assertTrue(lev_ahead["applicable"])
        self.assertEqual(lev_ahead["lever_sign"], 1)
        self.assertTrue(lev_ahead["aux_contact_ahead_of_front_support"])
        self.assertEqual(lev_ahead["lever_effect"], "crowbar_increases_rear_load")
        self.assertAlmostEqual(lev_ahead["dFz_rear_per_dFn_aux"], 0.50, places=3)
        hint_ahead = qsc_ahead["load_transfer_hint"]
        self.assertIn("撬棍", hint_ahead)
        self.assertIn("悬空前伸质心配重（不向下顶地）", hint_ahead)
        self.assertIn("切勿在前主轮前方向下压地承托", hint_ahead)
        self.assertNotIn("前置摆臂", hint_ahead)

        # 布局 B：辅助接触点在前后主轮之间（x_aux = 2.07 < x_front = 2.32，span = 0.50 -> dFz_rear/dFn_aux = -0.50）
        diag_mid = _build_layout(aux_x_at_stall=2.07, aux_dx_mount=0.0)
        qsc_mid = diag_mid["quasi_static_climbing_check"]
        lev_mid = qsc_mid["aux_lever_analysis"]
        self.assertTrue(lev_mid["applicable"])
        self.assertEqual(lev_mid["lever_sign"], -1)
        self.assertFalse(lev_mid["aux_contact_ahead_of_front_support"])
        self.assertEqual(lev_mid["lever_effect"], "direct_shares_rear_load")
        self.assertAlmostEqual(lev_mid["dFz_rear_per_dFn_aux"], -0.50, places=3)
        hint_mid = qsc_mid["load_transfer_hint"]
        self.assertIn("位于前主轮支点后方", hint_mid)
        self.assertIn("向下承托地面", hint_mid)
        self.assertNotIn("撬棍", hint_mid)

    def test_quasi_static_overload_com_forward_shift_threshold_and_load_basis(self):
        """准静态后轮超载时输出定量整车质心前移估算量（mm）与明确统计口径（聚焦窗均值 vs 末态快照）。"""
        manifest = _base_manifest(faces=[2.0], levels=[0.0, 0.155], with_mechanisms=False, with_aux_wheel=False)
        manifest["parameters"]["frontMain_frictionMu"] = 0.90
        manifest["parameters"]["rearMain_frictionMu"] = 0.90
        pitch_deg = 30.0
        pitch_rad = math.radians(pitch_deg)
        rows = []
        for k in range(101):
            t = k * 0.1
            stalled = t >= 2.0
            xb = 2.07 if stalled else 1.0 + 0.5 * t
            rows.append(
                _make_row(
                    t,
                    x_body=xb,
                    z_body=0.35,
                    pitch=pitch_rad if stalled else 0.0,
                    vx=0.0 if stalled else 0.5,
                    wheels_cfg={
                        "frontMain": {
                            "x": 2.30, "z": 0.335, "radius": 0.18, "vx": 0.0, "omega": 0.0,
                            "contactX": 2.30, "contactZ": 0.155, "contactNormal": 210.0, "contactUp": 210.0, "torque": 15.0,
                        },
                        "rearMain": {
                            "x": 1.821, "z": 0.180, "radius": 0.18, "vx": 0.0, "omega": 0.0,
                            "contactX": 2.00, "contactZ": 0.155, "contactNormal": 320.0, "contactUp": 45.0, "torque": 35.0,
                        },
                    },
                )
            )
        report = _synthetic_pass_report(manifest, conclusion="观察期内未完成", ascent_passed=0, ascent_total=1)

        # 1. 无 contactK -> 聚焦窗均值（垂向静力残差）口径
        diag_mean = md.diagnose_multibody(rows, manifest, report=report)
        qsc_m = diag_mean["quasi_static_climbing_check"]
        self.assertEqual(qsc_m["load_basis"], "focus_window_mean")
        self.assertIn("聚焦窗均值", qsc_m["load_basis_label"])
        rw_m = qsc_m["by_wheel"]["rearMain"]
        span_x = 2.30 - 1.821
        expected_horiz_mm = (rw_m["wheel_load_share"] - rw_m["critical_load_share_max"]) * span_x * 1000.0
        expected_body_mm = expected_horiz_mm / math.cos(pitch_rad)
        self.assertAlmostEqual(qsc_m["required_com_horizontal_shift_mm"], expected_horiz_mm, places=3)
        self.assertAlmostEqual(qsc_m["required_com_forward_shift_mm"], expected_body_mm, places=3)
        self.assertIsNotNone(rw_m["reference_min_radius_mm"])
        self.assertGreater(rw_m["reference_min_radius_mm"], 180.0)
        self.assertIn(f"{expected_body_mm:.1f} mm", qsc_m["load_transfer_hint"])
        self.assertIn("聚焦窗均值", qsc_m["load_transfer_hint"])
        compact_m = md.compact_feedback_payload(diag_mean)
        self.assertEqual(compact_m["quasi_static_climbing_check"]["load_basis"], "focus_window_mean")
        self.assertAlmostEqual(compact_m["quasi_static_climbing_check"]["required_com_forward_shift_mm"], round(expected_body_mm, 1), places=1)

        # 2. 提供 contactK 且满足总重力重构 -> 末态快照（多接触片重构）口径
        manifest_mp = copy.deepcopy(manifest)
        manifest_mp["parameters"]["frontMain_contactK"] = 1.0e6
        manifest_mp["parameters"]["rearMain_contactK"] = 1.0e6
        # 设置末态轻微压入使两轮总垂向力精确等于整车重力 588.6 N（front ~ 200 N, rear ~ 388.6 N -> 66.0%）
        rows_mp = copy.deepcopy(rows)
        for r in rows_mp:
            if r["time"] >= 2.0:
                r["frontMain_z"] = 0.155 + 0.18 - 0.000200  # 200 N
                r["rearMain_z"] = 0.18 - 0.0003886          # 388.6 N on lower tread
                r["rearMain_x"] = 1.820                     # 贴紧立面但无额外角点压入干扰
        diag_snap = md.diagnose_multibody(rows_mp, manifest_mp, report=report)
        qsc_s = diag_snap["quasi_static_climbing_check"]
        self.assertEqual(qsc_s["load_basis"], "focus_end_snapshot")
        self.assertIn("末态快照", qsc_s["load_basis_label"])
        self.assertIsNotNone(qsc_s["required_com_forward_shift_mm"])
        self.assertGreater(qsc_s["required_com_forward_shift_mm"], 0.0)
        self.assertIn("末态快照", md.format_diagnostics_brief(diag_snap))

    def test_chatter_bounce_detects_high_freq_fn_flips_and_guards_short_window(self):
        """稳态高频 Fn 离地–重触弹跳检出 contact_chatter，且聚焦窗 < 2.0 s 时不误报。"""
        manifest = _base_manifest(faces=[2.0], levels=[0.0, 0.15], with_mechanisms=False, with_aux_wheel=False)
        rows = []
        for k in range(501):
            t = round(k * 0.02, 6)  # 0.0 .. 10.0 s (dt = 0.02 s)
            stalled = t >= 2.0
            xb = 1.55 if stalled else 0.75 + 0.40 * t
            vx = 0.0 if stalled else 0.40
            # 停滞段每 2 步翻转一次接触状态 -> 周期 0.08 s -> 25 Hz 翻转频率，共 ~200 次翻转
            front_fn = (180.0 if ((k // 2) % 2 == 0) else 0.0) if stalled else 280.0
            rows.append(
                _make_row(
                    t,
                    x_body=xb,
                    z_body=0.28,
                    vx=vx,
                    wheels_cfg={
                        "frontMain": {
                            "x": xb + 0.25, "z": 0.18, "radius": 0.18, "vx": vx, "omega": 0.8 if stalled else 2.2,
                            "contactX": xb + 0.25, "contactZ": 0.0,
                            "contactNormal": front_fn, "contactUp": front_fn, "torque": 35.0,
                        },
                        "rearMain": {
                            "x": xb - 0.25, "z": 0.18, "radius": 0.18, "vx": vx, "omega": 0.2 if stalled else 2.2,
                            "contactX": xb - 0.25, "contactZ": 0.0,
                            "contactNormal": 300.0, "contactUp": 300.0, "torque": 30.0,
                        },
                    },
                )
            )
        report = _synthetic_pass_report(manifest, conclusion="观察期内未完成", ascent_passed=0, ascent_total=1)
        diag = md.diagnose_multibody(rows, manifest, report=report)

        self.assertTrue(diag["chatter_bounce_detected"])
        cb = diag["chatter_bounce_check"]
        self.assertTrue(cb["chatter_bounce_detected"])
        self.assertTrue(cb["contact_chatter_detected"])
        self.assertEqual(cb["affected_wheel_ids"], ["frontMain"])
        self.assertTrue(cb["per_wheel"]["frontMain"]["contact_chatter"])
        self.assertFalse(cb["per_wheel"]["rearMain"]["contact_chatter"])
        self.assertGreaterEqual(cb["max_flips"], md.CHATTER_MIN_FLIPS)
        self.assertGreaterEqual(cb["max_flip_freq_hz"], md.CHATTER_MIN_FLIP_FREQ_HZ)
        self.assertIn("kpVel", cb["tuning_hint"])
        self.assertIn("kvSpin", cb["tuning_hint"])

        wb_front = diag["wheel_force_bottlenecks"]["by_id"]["frontMain"]
        self.assertTrue(wb_front["contact_chatter"])
        self.assertGreaterEqual(wb_front["fn_zero_flips"], md.CHATTER_MIN_FLIPS)
        self.assertGreaterEqual(wb_front["fn_flip_freq_hz"], md.CHATTER_MIN_FLIP_FREQ_HZ)
        self.assertFalse(diag["wheel_force_bottlenecks"]["by_id"]["rearMain"]["contact_chatter"])

        ind_codes = [i["code"] for i in diag["hard_bottleneck_assessment"]["indicators"]]
        self.assertIn("chatter_bounce_oscillation", ind_codes)

        compact = md.compact_feedback_payload(diag)
        self.assertTrue(compact["chatter_bounce_detected"])
        self.assertIn("chatter_bounce_oscillation", compact["bottleneck_assessment"]["indicator_codes"])
        self.assertEqual(compact["chatter_bounce_check"]["affected_wheel_ids"], ["frontMain"])

        brief = md.format_diagnostics_brief(diag)
        self.assertIn("高频离地弹跳/失载飞车：检出", brief)
        self.assertIn("弹跳/飞车调参提示", brief)

        # 聚焦窗 < CHATTER_MIN_WINDOW_S（2.0 s）时绝不误报
        ordered_wheels, *_ = mb_traj._extract_wheels_and_mechanisms(manifest, rows)
        short_cb = md._analyze_chatter_bounce(rows, 100, 150, ordered_wheels)  # 1.0 s < 2.0 s
        self.assertFalse(short_cb["applicable"])
        self.assertFalse(short_cb["chatter_bounce_detected"])
        self.assertEqual(short_cb["affected_wheel_ids"], [])

    def test_chatter_bounce_detects_low_speed_wheel_spinaway(self):
        """低车速下持续轮缘飞车（p95 轮缘速度 >= 0.80 m/s 且 p95 滑移 >= 0.60 m/s）检出 wheel_spinaway。"""
        manifest = _base_manifest(faces=[2.0], levels=[0.0, 0.14], with_mechanisms=False, with_aux_wheel=False)
        rows = []
        for k in range(201):
            t = round(k * 0.05, 6)  # 0.0 .. 10.0 s
            stalled = t >= 2.0
            xb = 1.50 if stalled else 0.90 + 0.30 * t
            vx = 0.0 if stalled else 0.30
            # frontMain 失载悬空但轮速飙升至 omega=12 rad/s -> rim_speed=2.16 m/s (0 次 Fn 翻转)
            rows.append(
                _make_row(
                    t,
                    x_body=xb,
                    z_body=0.28,
                    vx=vx,
                    wheels_cfg={
                        "frontMain": {
                            "x": xb + 0.25, "z": 0.22 if stalled else 0.18, "radius": 0.18,
                            "vx": vx, "omega": 12.0 if stalled else 1.67,
                            "contactX": xb + 0.25, "contactZ": 0.0,
                            "contactNormal": 0.0 if stalled else 280.0,
                            "contactUp": 0.0 if stalled else 280.0,
                            "torque": 25.0,
                        },
                        "rearMain": {
                            "x": xb - 0.25, "z": 0.18, "radius": 0.18,
                            "vx": vx, "omega": 0.1 if stalled else 1.67,
                            "contactX": xb - 0.25, "contactZ": 0.0,
                            "contactNormal": 550.0 if stalled else 300.0,
                            "contactUp": 550.0 if stalled else 300.0,
                            "torque": 20.0,
                        },
                    },
                )
            )
        report = _synthetic_pass_report(manifest, conclusion="观察期内未完成", ascent_passed=0, ascent_total=1)
        diag = md.diagnose_multibody(rows, manifest, report=report)

        self.assertTrue(diag["chatter_bounce_detected"])
        cb = diag["chatter_bounce_check"]
        self.assertTrue(cb["wheel_spinaway_detected"])
        self.assertFalse(cb["contact_chatter_detected"])
        self.assertEqual(cb["affected_wheel_ids"], ["frontMain"])
        pw_f = cb["per_wheel"]["frontMain"]
        self.assertTrue(pw_f["wheel_spinaway"])
        self.assertFalse(pw_f["contact_chatter"])
        self.assertGreater(pw_f["rim_speed_p95_mps"], 2.0)
        self.assertGreater(pw_f["slip_p95_mps"], 2.0)
        self.assertTrue(diag["wheel_force_bottlenecks"]["by_id"]["frontMain"]["wheel_spinaway"])
        self.assertIn(
            "chatter_bounce_oscillation",
            [i["code"] for i in diag["hard_bottleneck_assessment"]["indicators"]],
        )
        self.assertFalse(diag["hard_bottleneck_assessment"]["early_stop_recommended"])

    def test_chatter_bounce_ignores_low_freq_liftoff_and_transient_rim_spike(self):
        """正常低频偶发离地（< 1 Hz）与单点瞬态轮速尖峰（rim_peak 高但 p95 低）绝不误报。"""
        manifest = _base_manifest(faces=[2.0], levels=[0.0, 0.14], with_mechanisms=False, with_aux_wheel=False)
        rows = []
        spike_steps = {100, 180, 260}  # 仅 3/361 (< 1%) 瞬态尖峰
        for k in range(401):
            t = round(k * 0.05, 6)  # 0.0 .. 20.0 s
            stalled = t >= 2.0
            xb = 1.50 if stalled else 0.90 + 0.30 * t
            vx = 0.0 if stalled else 0.30
            # 低频偶发离地：每 60 步（3.0 s）离地 5 步 -> 18 s 内约 12 次翻转（0.67 Hz < 2.0 Hz）
            front_fn = (0.0 if (stalled and (k % 60) < 5) else 280.0)
            omega_f = 15.0 if k in spike_steps else 0.5  # 瞬态峰值 2.70 m/s，p95 仍为 0.09 m/s
            rows.append(
                _make_row(
                    t,
                    x_body=xb,
                    z_body=0.28,
                    vx=vx,
                    wheels_cfg={
                        "frontMain": {
                            "x": xb + 0.25, "z": 0.18, "radius": 0.18,
                            "vx": vx, "omega": omega_f,
                            "contactX": xb + 0.25, "contactZ": 0.0,
                            "contactNormal": front_fn, "contactUp": front_fn, "torque": 25.0,
                        },
                        "rearMain": {
                            "x": xb - 0.25, "z": 0.18, "radius": 0.18,
                            "vx": vx, "omega": 0.5,
                            "contactX": xb - 0.25, "contactZ": 0.0,
                            "contactNormal": 300.0, "contactUp": 300.0, "torque": 25.0,
                        },
                    },
                )
            )
        report = _synthetic_pass_report(manifest, conclusion="观察期内未完成", ascent_passed=0, ascent_total=1)
        diag = md.diagnose_multibody(rows, manifest, report=report)

        self.assertFalse(diag["chatter_bounce_detected"])
        cb = diag["chatter_bounce_check"]
        self.assertFalse(cb["chatter_bounce_detected"])
        self.assertEqual(cb["affected_wheel_ids"], [])
        pw_f = cb["per_wheel"]["frontMain"]
        self.assertGreater(pw_f["fn_zero_flips"], 0)
        self.assertLess(pw_f["fn_flip_freq_hz"], 1.0)
        self.assertGreater(pw_f["rim_speed_peak_mps"], 2.0)
        self.assertLess(pw_f["rim_speed_p95_mps"], 0.2)
        self.assertFalse(pw_f["contact_chatter"])
        self.assertFalse(pw_f["wheel_spinaway"])
        self.assertNotIn(
            "chatter_bounce_oscillation",
            [i["code"] for i in diag["hard_bottleneck_assessment"]["indicators"]],
        )
        self.assertFalse(md.compact_feedback_payload(diag)["chatter_bounce_detected"])

    def test_real_b560_closed_loop_03_and_04_chatter_bounce_readonly_regression(self):
        """只读复核 B560闭环对照03 R0(False) vs R1(True) 与 B560闭环对照04 R0(False) vs R1(True)。"""
        root = Path(__file__).resolve().parent.parent
        specs = [
            ("B560闭环对照03", 1, False),  # R0 正常
            ("B560闭环对照03", 2, True),   # R1 546.3 s 高频弹跳 + 失载飞车
            ("B560闭环对照04", 1, False),  # R0 正常
            ("B560闭环对照04", 2, True),   # R1 506.6 s 高频弹跳 + 失载飞车
        ]

        def _locate(proj_dir: Path, sim_num: int) -> tuple[Path, Path, Path] | None:
            db_path = proj_dir / "执行记录" / "工具账本.sqlite"
            if not db_path.is_file():
                return None
            con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
            try:
                row = con.execute(
                    "SELECT result FROM attempts WHERE operation='simulate' AND number=?",
                    (sim_num,),
                ).fetchone()
            finally:
                con.close()
            if not row or not row[0]:
                return None
            res = json.loads(row[0])
            csv_p = Path(res["csv_path"]) if res.get("csv_path") else None
            ev_dir = Path(res["evidence_dir"]) if res.get("evidence_dir") else None
            m_sha = res.get("manifest_sha256")
            if csv_p is None or not csv_p.is_file() or ev_dir is None or not ev_dir.is_dir():
                return None
            if csv_p.stat().st_size > MAX_READONLY_REGRESSION_CSV_BYTES:
                return None
            manifest_p = None
            for mp in (proj_dir / "双源码").rglob("manifest.json"):
                if hashlib.sha256(mp.read_bytes()).hexdigest() == m_sha:
                    manifest_p = mp
                    break
            traj_files = sorted(ev_dir.glob("trajectory-*.json"))
            if manifest_p is None or not traj_files:
                return None
            return csv_p, manifest_p, traj_files[-1]

        ran = 0
        for proj_name, sim_num, expected in specs:
            proj_dir = root / "projects" / proj_name
            if not proj_dir.is_dir():
                continue
            located = _locate(proj_dir, sim_num)
            if located is None:
                continue
            csv_p, manifest_p, report_p = located
            with self.subTest(archive=f"{proj_name}#sim{sim_num}"):
                db_path = proj_dir / "执行记录" / "工具账本.sqlite"
                db_sha_before = hashlib.sha256(db_path.read_bytes()).hexdigest()
                diag = md.diagnose_saved_run(csv_p, manifest_p, report_p)
                db_sha_after = hashlib.sha256(db_path.read_bytes()).hexdigest()
                self.assertEqual(db_sha_before, db_sha_after)
                self.assertEqual(diag["chatter_bounce_detected"], expected)
                self.assertEqual(diag["chatter_bounce_check"]["chatter_bounce_detected"], expected)
                ind_codes = [i["code"] for i in diag["hard_bottleneck_assessment"]["indicators"]]
                if expected:
                    self.assertIn("chatter_bounce_oscillation", ind_codes)
                    self.assertTrue(diag["chatter_bounce_check"]["affected_wheel_ids"])
                else:
                    self.assertNotIn("chatter_bounce_oscillation", ind_codes)
                ran += 1

        if ran == 0:
            self.skipTest("本地缺少 B560闭环对照03/04 只读回归样本，跳过实测弹跳复核。")


if __name__ == "__main__":
    unittest.main()
