"""Offline contract & structural unit tests for modules/V13MultiBody.mo (M1)."""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULES = ROOT / "modules"
MB_FILE = MODULES / "V13MultiBody.mo"
PROBE_FILE = MODULES / "V13MultiBodyProbe.mo"
PLANAR_FILE = MODULES / "V13Planar.mo"


def _extract_block(source: str, kind: str, name: str) -> str:
    pattern = re.compile(
        rf"^\s*{kind}\s+{re.escape(name)}\b.*?^\s*end\s+{re.escape(name)}\s*;",
        re.MULTILINE | re.DOTALL,
    )
    match = pattern.search(source)
    if not match:
        raise AssertionError(f"Missing {kind} {name} in source.")
    return match.group(0)


class V13MultiBodyContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mb_src = MB_FILE.read_text(encoding="utf-8")
        cls.probe_src = PROBE_FILE.read_text(encoding="utf-8")
        cls.planar_src = PLANAR_FILE.read_text(encoding="utf-8")

    def test_files_exist_and_v13planar_preserved(self) -> None:
        self.assertTrue(MB_FILE.is_file())
        self.assertTrue(PROBE_FILE.is_file())
        self.assertIn("package V13MultiBody", self.mb_src)
        self.assertIn("package V13Planar", self.planar_src)
        self.assertIn("model WheelTerrain", self.planar_src)
        self.assertIn("model Vehicle", self.planar_src)

    def test_all_frozen_models_and_terrain_functions_exist(self) -> None:
        frozen_models = (
            "Chassis2D",
            "Mount2D",
            "WheelContactUnit",
            "PrismaticActuator",
            "RevoluteActuator",
            "EnergyLedger",
        )
        for name in frozen_models:
            block = _extract_block(self.mb_src, "model", name)
            self.assertIn(f"end {name};", block)

        frozen_functions = (
            "ascentFaces",
            "ascentLevels",
            "descentFaces",
            "descentLevels",
            "upDownFaces",
            "upDownLevels",
            "uniformAscentFaces",
            "uniformAscentLevels",
            "uniformDescentFaces",
            "uniformDescentLevels",
            "uniformUpDownFaces",
            "uniformUpDownLevels",
        )
        for name in frozen_functions:
            block = _extract_block(self.mb_src, "function", name)
            self.assertIn(f"end {name};", block)

    def test_decoupling_iron_law_between_actuators_and_wheels(self) -> None:
        prismatic = _extract_block(self.mb_src, "model", "PrismaticActuator")
        revolute = _extract_block(self.mb_src, "model", "RevoluteActuator")
        wheel = _extract_block(self.mb_src, "model", "WheelContactUnit")

        for act in (prismatic, revolute):
            self.assertIn("MB.Interfaces.Frame_a frame_a;", act)
            self.assertIn("MB.Interfaces.Frame_b frame_b;", act)
            self.assertNotIn("WheelContactUnit", act)
            self.assertNotIn("WheelTerrain", act)

        self.assertIn("MB.Interfaces.Frame_a frame_a", wheel)
        self.assertIn("V13Planar.WheelTerrain wheelTerrain(", wheel)
        self.assertNotIn("PrismaticActuator", wheel)
        self.assertNotIn("RevoluteActuator", wheel)
        self.assertNotIn("model ContactPatch", self.mb_src)

    def test_coordinate_and_sign_conventions_frozen(self) -> None:
        chassis = _extract_block(self.mb_src, "model", "Chassis2D")
        self.assertRegex(chassis, r"n\s*=\s*\{0\.0,\s*-1\.0,\s*0\.0\}")
        self.assertRegex(chassis, r"n_x\s*=\s*\{1\.0,\s*0\.0,\s*0\.0\}")
        self.assertIn("pitchDrag.torque = {0.0, pitchDamping*pitchRate, 0.0};", chassis)

        wheel = _extract_block(self.mb_src, "model", "WheelContactUnit")
        self.assertRegex(wheel, r"n\s*=\s*\{0\.0,\s*1\.0,\s*0\.0\}")
        self.assertIn("contactForce.force = {wheelTerrain.forceX, 0.0, wheelTerrain.forceZ};", wheel)
        self.assertIn("contactTorque.torque = {0.0, wheelTerrain.torqueCW, 0.0};", wheel)
        self.assertIn("drivePower = driveTorque*spin.w;", wheel)

        revolute = _extract_block(self.mb_src, "model", "RevoluteActuator")
        self.assertRegex(revolute, r"n\s*=\s*\{0\.0,\s*-1\.0,\s*0\.0\}")
        self.assertIn("lengthDirection={1.0, 0.0, 0.0}", revolute)

        mount = _extract_block(self.mb_src, "model", "Mount2D")
        self.assertIn("lengthDirection={1.0, 0.0, 0.0}", mount)

        prismatic = _extract_block(self.mb_src, "model", "PrismaticActuator")
        self.assertIn("n={axisX, 0.0, axisZ}", prismatic)
        self.assertIn("axisX^2 + axisZ^2 > 1e-12", prismatic)

    def test_dual_mode_conditional_inputs_and_no_illegal_default_bindings(self) -> None:
        prismatic = _extract_block(self.mb_src, "model", "PrismaticActuator")
        self.assertIn("parameter Boolean useDirectForce = false", prismatic)
        self.assertIn('RealInput sTarget(unit="m") if not useDirectForce', prismatic)
        self.assertIn('RealInput fCmd(unit="N") if useDirectForce', prismatic)
        self.assertIn("RealPassThrough sTargetMux;", prismatic)
        self.assertIn("RealPassThrough fCmdMux;", prismatic)

        revolute = _extract_block(self.mb_src, "model", "RevoluteActuator")
        self.assertIn("parameter Boolean useDirectTorque = false", revolute)
        self.assertIn('RealInput phiTarget(unit="rad") if not useDirectTorque', revolute)
        self.assertIn('RealInput tauCmd(unit="N.m") if useDirectTorque', revolute)
        self.assertIn("RealPassThrough phiTargetMux;", revolute)
        self.assertIn("RealPassThrough tauCmdMux;", revolute)

        # Ensure no model-level input connector carries a default "= value" binding equation
        for name in ("WheelContactUnit", "PrismaticActuator", "RevoluteActuator", "EnergyLedger"):
            block = _extract_block(self.mb_src, "model", name)
            for line in block.splitlines():
                stripped = line.strip()
                if stripped.startswith(("input Real", "Modelica.Blocks.Interfaces.RealInput")):
                    without_parens = re.sub(r"\([^)]*\)", "", stripped.split("if")[0])
                    without_strings = re.sub(r'"[^"]*"', "", without_parens)
                    self.assertNotIn("=", without_strings, f"Illegal default binding in {name}: {stripped}")

    def test_hard_stop_and_energy_ledger_contract(self) -> None:
        for name in ("PrismaticActuator", "RevoluteActuator"):
            block = _extract_block(self.mb_src, "model", name)
            self.assertIn("stopElasticEnergy = 0.5*stopStiffness*(penLo^2 + penHi^2);", block)
            self.assertIn("stopDissipatedPower =", block)
            self.assertIn("noEvent(if penLo > 0.0 then max(0.0,", block)
            self.assertIn("noEvent(if penHi > 0.0 then max(0.0,", block)

        ledger = _extract_block(self.mb_src, "model", "EnergyLedger")
        for token in (
            "initialMechanicalEnergy = mechanicalEnergy;",
            "der(driveWork) = drivePower;",
            "der(dissipatedEnergy) = dissipatedPower;",
            "energyResidual = mechanicalEnergy - initialMechanicalEnergy - driveWork + dissipatedEnergy;",
            "energyResidualRatio = abs(energyResidual)/max(1.0,",
        ):
            self.assertIn(token, ledger)

    def test_probe_covers_all_components_dual_modes_and_series_chaining(self) -> None:
        for required in (
            "V13MultiBody.Chassis2D",
            "V13MultiBody.Mount2D",
            "V13MultiBody.WheelContactUnit",
            "V13MultiBody.PrismaticActuator",
            "V13MultiBody.RevoluteActuator",
            "V13MultiBody.EnergyLedger",
            "useDirectForce=true",
            "useDirectForce=false",
            "useDirectTorque=true",
            "useDirectTorque=false",
            "connect(seriesArm.frame_b, seriesSlider.frame_a);",
            "connect(seriesSlider.frame_b, seriesWheel.frame_a);",
            "when terminal() then",
        ):
            self.assertIn(required, self.probe_src)


if __name__ == "__main__":
    unittest.main()
