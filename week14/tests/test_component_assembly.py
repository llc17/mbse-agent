"""Offline wrapper and artifact-binding checks using a synthetic four-step route."""
from hashlib import sha256
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import component_assembly as assembly
from week14 import design_tool_server as server


PARAMETERS = {
    "bodyMass": 16, "lockedPitchInertia": 2, "contactK": 1000, "contactC": 40, "frictionMu": 0.6,
    "slipScale": 0.01, "gravity": 10, "bodyDamping": 1, "pitchDamping": 2, "initialBodyZ": 0.3,
    "axleXNose": 0.9, "axleXFront": 0.5, "axleXRear": -0.5, "axleZNose": 0.03,
    "radiusNose": 0.1, "radiusMain": 0.2, "wheelInertiaNose": 0.01, "wheelInertiaMain": 0.02,
    "stepCount": 4, "stepRun": 0.2, "gap19": 0.3, "gap20": 0.4, "stepRise": 0.2,
    "lastRise19": 0.25, "lastRise20": 0.15, "firstRiserX": 1, "lastRiserX": 1.9,
    "topLanding": 1, "downEntryX": 3.1, "torqueLimitNose": 2, "torqueLimitMain": 4,
    "speedTarget": 0.3, "speedScale": 0.2, "upExitX": 3, "downExitX": 5,
}
MANIFEST = {
    "model_name": "Fixture", "parameters": PARAMETERS, "outputs": list(server.tools.OUTPUTS),
    "optional_outputs": [
        "contactXFront", "contactZFront", "contactUpFront", "contactTangentFront",
        "contactXRear", "contactZRear", "contactUpRear", "contactTangentRear",
        "penetrationNose", "penetrationFront", "penetrationRear",
        "centerIntrusionNose", "centerIntrusionFront", "centerIntrusionRear",
        "mechanicalEnergy", "driveWork", "dissipatedEnergy",
        "wheelBottomNose", "wheelBottomFront", "wheelBottomRear",
    ],
}


def fixture():
    lines = ["model Fixture"]
    for name, value in PARAMETERS.items():
        dtype = "Integer" if name == "stepCount" else "Real"
        lines.append(f"  parameter {dtype} {name}={value};")
    # Explicitly use the alternative Rear, Nose, Front ordering.
    lines.extend("""
  parameter Integer front = 3;
  parameter Real routeFaces[2*stepCount] =
    V13Planar.mirrorFaces(firstRiserX,cat(1,fill(stepRun,stepCount-3),{gap19,gap20}),downEntryX);
  parameter Real routeLevels[2*stepCount+1] =
    V13Planar.mirrorLevels(cat(1,fill(stepRise,stepCount-2),{lastRise19,lastRise20}));
  V13Planar.Vehicle vehicle(
    nWheels=3, nFaces=2*stepCount, terrainFaces=routeFaces, terrainLevels=routeLevels,
    bodyMass=bodyMass, lockedPitchInertia=lockedPitchInertia,
    axleX={axleXRear,axleXNose,axleXFront}, axleZ={0,axleZNose,0},
    radius={radiusMain,radiusNose,radiusMain}, wheelInertia={wheelInertiaMain,wheelInertiaNose,wheelInertiaMain},
    contactK=contactK, contactC=contactC, frictionMu=frictionMu, slipScale=slipScale,
    gravity=gravity, bodyDamping=bodyDamping, pitchDamping=pitchDamping,
    initialBodyX=0, initialBodyZ=initialBodyZ, initialPitch=0, initialVx=0, initialVz=0,
    initialPitchRate=0, initialOmega=fill(0,3));
  Real wheelPositions[3] = vehicle.x;
  output Real xBody = vehicle.bodyX;
  output Real zBody = vehicle.bodyZ;
  output Real pitch = vehicle.pitch;
  output Real xNose = wheelPositions[2];
  output Real xFront = wheelPositions[front];
  output Real xRear = wheelPositions[1];
  output Real zNose = vehicle.z[2];
  output Real zFront = vehicle.z[front];
  output Real zRear = vehicle.z[1];
  output Real noseFrontHeight = vehicle.z[2] - vehicle.z[front];
  output Real normalFront = vehicle.contactNormal[front];
  output Real normalRear = vehicle.contactNormal[1];
  output Real topSupportFront;
  output Real topSupportRear = vehicle.topSupport[1];
  output Integer supportStepFront = vehicle.supportStep[front];
  output Integer supportStepRear = vehicle.supportStep[1];
  output Real maxPenetrationRatio = vehicle.maxCompressionRatio;
  output Real maxCenterIntrusion = vehicle.maxCenterIntrusion;
  output Real torqueNose = vehicle.driveTorque[2];
  output Real torqueFront = vehicle.driveTorque[front];
  output Real torqueRear = vehicle.driveTorque[1];
  output Real contactXFront = vehicle.contactX[front];
  output Real contactZFront = vehicle.contactZ[front];
  output Real contactUpFront = vehicle.contactUp[front];
  output Real contactTangentFront = vehicle.contactTangent[front];
  output Real contactXRear = vehicle.contactX[1];
  output Real contactZRear = vehicle.contactZ[1];
  output Real contactUpRear = vehicle.contactUp[1];
  output Real contactTangentRear = vehicle.contactTangent[1];
  output Real penetrationNose = vehicle.compression[2];
  output Real penetrationFront = vehicle.compression[front];
  output Real penetrationRear = vehicle.compression[1];
  output Real centerIntrusionNose = vehicle.centerIntrusion[2];
  output Real centerIntrusionFront = vehicle.centerIntrusion[front];
  output Real centerIntrusionRear = vehicle.centerIntrusion[1];
  output Real wheelBottomNose = vehicle.z[2] - radiusNose;
  output Real wheelBottomFront = vehicle.z[front] - radiusMain;
  output Real wheelBottomRear = vehicle.z[1] - radiusMain;
  output Real mechanicalEnergy = vehicle.mechanicalEnergy;
  output Real driveWork = vehicle.driveWork;
  output Real dissipatedEnergy = vehicle.dissipatedEnergy;
  output Real energyResidualRatio = vehicle.energyResidualRatio;
equation
  topSupportFront = vehicle.topSupport[front];
  vehicle.driveTorque[1] = torqueLimitMain * noEvent(min(1,max(-1,(speedTarget-radiusMain*vehicle.omega[1])/speedScale)));
  vehicle.driveTorque[2] = max(-1,min(1,(speedTarget-vehicle.omega[2]*radiusNose)/speedScale)) * torqueLimitNose;
  vehicle.driveTorque[front] = torqueLimitMain * min(1,max(-1,(speedTarget-radiusMain*vehicle.omega[front])/speedScale));
end Fixture;
""".splitlines())
    return "\n".join(lines)


class ComponentAssemblyTest(unittest.TestCase):
    def test_accepts_swapped_storage_order_and_equivalent_aliases(self):
        report = assembly.check_wrapper(fixture(), MANIFEST)
        self.assertEqual(report["issues"], [])
        self.assertEqual(report["verified"]["wheel_indices"], {"Nose": 2, "Front": 3, "Rear": 1})
        self.assertEqual(len(report["verified"]["parameters"]), 35)
        self.assertEqual(len(report["verified"]["observations"]), 42)

    def test_rejects_wrong_geometry_torque_support_and_optional_aliases(self):
        errors = {
            "gap19,gap20": ("gap20,gap19", "terrainFaces"),
            "vehicle.omega[front]": ("vehicle.omega[1]", "Front"),
            "vehicle.topSupport[front]": ("vehicle.contactNormal[front]", "topSupportFront"),
            "vehicle.contactX[front]": ("vehicle.contactX[1]", "contactXFront"),
            "vehicle.z[2] - radiusNose": ("vehicle.z[2] - radiusMain", "wheelBottomNose"),
            "vehicle.energyResidualRatio": ("0", "energyResidualRatio"),
            "parameter Real initialBodyZ=0.3": ("parameter Real initialBodyZ=3", "initialBodyZ"),
        }
        for original, (wrong, description) in errors.items():
            with self.subTest(description=description):
                result = assembly.check_wrapper(fixture().replace(original, wrong), MANIFEST)
                self.assertEqual(result["status"], "FAIL")
                self.assertTrue(any(description in issue for issue in result["issues"]))

    def test_accepts_legal_imports_zero_vector_and_real_step_alias_under_any_model_name(self):
        source = fixture().replace("Fixture", "RenamedWrapper").replace(
            "model RenamedWrapper", "model RenamedWrapper\n  import Modelica.Math;\n  import V13Planar;"
        ).replace("initialOmega=fill(0,3)", "initialOmega=zeros(3)").replace(
            "output Integer supportStepFront", "output Real supportStepFront"
        ).replace("routeLevels[2*stepCount+1]", "routeLevels[size(routeFaces,1)+1]")
        report = assembly.check_wrapper(source, {**MANIFEST, "model_name": "RenamedWrapper"})
        self.assertEqual(report["issues"], [])
        self.assertEqual(report["verified"]["component_array_dimensions"]["terrainLevels"],
                         {"declared": 9, "rhs": 9})

    def test_distinguishes_declared_shape_component_shape_and_named_dependencies(self):
        source = fixture()
        wrong_declaration = assembly.check_wrapper(
            source.replace("routeLevels[2*stepCount+1]", "routeLevels[2*stepCount]"), MANIFEST)
        self.assertEqual(wrong_declaration["verified"]["array_dimensions"]["routeLevels"],
                         {"declared": 8, "rhs": 9})
        self.assertEqual(wrong_declaration["verified"]["component_array_dimensions"]["terrainLevels"],
                         {"declared": 9, "rhs": 8})
        self.assertEqual(len(wrong_declaration["issues"]), 2)
        for source_text, replacement, parameter_name in (
            ("lastRise19,lastRise20", "lastRise19,0.15", "lastRise20"),
            ("gap19,gap20", "0.3,gap20", "gap19"),
        ):
            with self.subTest(parameter=parameter_name):
                report = assembly.check_wrapper(source.replace(source_text, replacement), MANIFEST)
                self.assertEqual(report["status"], "FAIL")
                self.assertEqual(len(report["issues"]), 1)
                self.assertIn(parameter_name, report["issues"][0])

    def test_rejects_wrong_types_and_scope(self):
        for original, invalid, reported_name in (
            ("output Real normalFront", "output Integer normalFront", "normalFront"),
            ("parameter Integer front = 3", "parameter Real front = 3", "front"),
            ("nFaces=2*stepCount", "nFaces=8.0", "nFaces"),
            ("model Fixture", "model Fixture\n  import Other.Planar;", "Other.Planar"),
            ("topSupportFront = vehicle.topSupport[front]",
             "vehicle.topSupport[front] = topSupportFront", "vehicle.topSupport"),
        ):
            with self.subTest(field=reported_name):
                report = assembly.check_wrapper(fixture().replace(original, invalid), MANIFEST)
                self.assertEqual(report["status"], "FAIL")
                self.assertTrue(any(reported_name in issue for issue in report["issues"]), report)

    def test_component_build_loads_library_before_wrapper_and_binds_byte_copy(self):
        raw = b"test-library"
        manifest = {**MANIFEST, **server.tools.SETTINGS,
                    "component_manifest": {"library_sha256": sha256(raw).hexdigest()}}
        script = server.build_script(manifest)
        self.assertLess(script.index('loadFile("V13Planar.mo"'), script.index('loadFile("model.mo"'))
        self.assertIn("wheelBottomNose", script)
        with TemporaryDirectory(dir=ROOT / "tests") as root:
            work = Path(root)
            with patch.object(server, "run_external", return_value={"status": "FAIL"}) as no_process:
                server.compile_model(work, {"modelica": b"mock", "library": raw}, manifest, 20, None)
            no_process.assert_called_once()
            self.assertEqual((work / "V13Planar.mo").read_bytes(), raw)
            self.assertEqual((work / "build.mos").read_text(), script)
            with self.assertRaisesRegex(ValueError, "组件库摘要"):
                server.compile_model(work, {"modelica": b"mock", "library": b"corrupt"}, manifest, 20, None)

    def test_component_dispatch_reuses_shared_slots_and_caps_each_vehicle_stage(self):
        tools = server.tools
        with TemporaryDirectory(dir=ROOT / "tests") as root:
            project = Path(root)
            sources = project / "pair"
            sources.mkdir()
            artifacts = project / "work"
            artifacts.mkdir()
            compiler = project / "dummy_omc"
            compiler.touch()
            scopes = {"解析次数": 3, "编译次数": 3, "仿真次数": 3, "编译超时秒": 600, "仿真超时秒": 600}
            component_grant = {"编译超时秒": 100, "仿真超时秒": 90}
            manifest = {**MANIFEST, **tools.SETTINGS, "design_sha256": "d" * 64,
                        "component_manifest": {"library_sha256": "a" * 64}}
            future = datetime.now(timezone.utc) + timedelta(minutes=1)
            with tools.ledger(project, create=True) as connection:
                for op in ("compile", "simulate"):
                    tools.claim(connection, op, 1, "probe", scopes, "component-probe", None)
                    connection.commit()
                    tools.finish(project, op, 1, {"status": "PASS", "attempt": 1})
            with patch.object(tools, "bound_sources", return_value=(manifest, "manifest", {})), \
                    patch.object(server, "confirmed_mapping", return_value=("mapping", {})), \
                    patch("component_assembly.verified_bundle", return_value=(component_grant, b"lib")), \
                    patch("week14.component_budget.live_window", return_value=future), \
                    patch("week14.component_budget.scope_sha", return_value="vehicle"), \
                    patch.object(tools, "build_root", return_value=artifacts), \
                    patch.object(tools, "tool_authority", return_value=(scopes, "shared", future)), \
                    patch.object(tools, "OMC", compiler), \
                    patch.object(server, "run_parser", return_value={"status": "PASS"}) as parse, \
                    patch.object(server, "compile_model", return_value={"status": "PASS"}) as compile_model, \
                    patch.object(server, "check_build", return_value=(artifacts, compiler)), \
                    patch.object(server, "simulate_model", return_value={"status": "PASS"}) as simulate:
                self.assertEqual(server.dispatch(project, "parse", sources, 1)["attempt"], 1)
                self.assertEqual(server.dispatch(project, "compile", sources, 2)["dependency_attempt"], 1)
                self.assertEqual(server.dispatch(project, "simulate", sources, 2, 2)["dependency_attempt"], 2)
                self.assertTrue(server.dispatch(project, "compile", sources, 2)["reused"])
                self.assertEqual(compile_model.call_args.args[-2:], (100, future))
                self.assertEqual(simulate.call_args.args[-2:], (90, future))
                self.assertEqual((parse.call_count, compile_model.call_count, simulate.call_count), (1, 1, 1))
                with self.assertRaisesRegex(ValueError, "仅允许实际执行一次"):
                    server.dispatch(project, "compile", sources, 3)

    def test_r4_2_wheel_inertia_mismatch_hint_and_system_prompt(self):
        self.assertIn("wheelInertiaMain", assembly.SYSTEM)
        self.assertIn("wheelInertiaRear", assembly.SYSTEM)
        bad_src = fixture().replace(
            "parameter Real wheelInertiaMain=0.02;",
            "parameter Real wheelInertiaMain=0.02;\n  parameter Real wheelInertiaRear=0.02;",
        ).replace(
            "wheelInertia={wheelInertiaMain,wheelInertiaNose,wheelInertiaMain}",
            "wheelInertia={wheelInertiaRear,wheelInertiaNose,wheelInertiaMain}",
        )
        report = assembly.check_wrapper(bad_src, MANIFEST)
        self.assertEqual(report["status"], "FAIL")
        self.assertTrue(
            any(
                "wheelInertia" in issue
                and "预期按鼻/前/后轮位绑定 {wheelInertiaNose,wheelInertiaMain,wheelInertiaMain}" in issue
                for issue in report["issues"]
            ),
            report["issues"],
        )


if __name__ == "__main__":
    unittest.main()
