"""Offline contract, CSV readback, mocked compile, and real OMC verification tests for V13ControlPrimitives."""
from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
import math
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if __package__ and __package__.startswith("week14"):
    from week14 import control_primitives_probe as probe, design_tools as tools
else:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    import control_primitives_probe as probe
    import design_tools as tools

MODULES = ROOT / "modules"
LIB_FILE = MODULES / probe.PRIMITIVES_LIBRARY_NAME
PROBE_FILE = MODULES / probe.PRIMITIVES_PROBE_NAME


def _extract_block(source: str, kind: str, name: str) -> str:
    pattern = re.compile(
        rf"^\s*(?:pure\s+)?{kind}\s+{re.escape(name)}\b.*?^\s*end\s+{re.escape(name)}\s*;",
        re.MULTILINE | re.DOTALL,
    )
    match = pattern.search(source)
    if not match:
        raise AssertionError(f"Missing {kind} {name} in source.")
    return match.group(0)


def _build_valid_synthetic_rows() -> list[dict[str, float]]:
    """Construct a valid 401-row synthetic trajectory passing every probe check."""
    rows: list[dict[str, float]] = []
    n = probe.PRIMITIVES_INTERVALS
    dt = probe.PRIMITIVES_STOP / n
    for i in range(n + 1):
        t = round(i * dt, 9)

        # 1. ContactConfirm trajectory
        if t < 0.10:
            cc_conf, cc_lvl = 0.0, 0.0
        elif t < 0.13:
            cc_conf, cc_lvl = 0.0, (t - 0.10) / 0.05
        elif t < 0.20:
            cc_conf, cc_lvl = 0.0, 0.0
        elif t < 0.25:
            cc_conf, cc_lvl = 0.0, (t - 0.20) / 0.05
        elif t < 0.60:
            cc_conf, cc_lvl = 1.0, 1.0
        elif t < 0.61:
            cc_conf, cc_lvl = 1.0, 1.0 - (t - 0.60) / 0.02
        elif t < 0.80:
            cc_conf, cc_lvl = 1.0, 1.0
        elif t < 0.82:
            cc_conf, cc_lvl = 1.0, 1.0 - (t - 0.80) / 0.02
        elif t < 1.00:
            cc_conf, cc_lvl = 0.0, 0.0
        elif t < 1.03:
            cc_conf, cc_lvl = 0.0, (t - 1.00) / 0.05
        elif t < 1.10:
            cc_conf, cc_lvl = 0.0, 0.0
        elif t < 1.15:
            cc_conf, cc_lvl = 0.0, (t - 1.10) / 0.05
        else:
            cc_conf, cc_lvl = 1.0, 1.0

        # 2. TractionWheelDrive trajectory
        if t < 0.20:
            fn, vt, va, om = 0.0, 0.60, 0.0, 0.0
        elif t < 0.40:
            fn, vt, va, om = 0.0, 0.60, 0.0, 4.0
        elif t < 0.60:
            fn, vt, va, om = 50.0, 0.60, 0.0, 0.0
        elif t < 0.80:
            fn, vt, va, om = 50.0, 0.30, 0.28, 1.9
        elif t < 1.20:
            fn, vt, va, om = 2000.0, 1.00, 0.0, 0.0
        elif t < 1.60:
            fn, vt, va, om = 100.0, 0.45, 0.30, 20.0
        else:
            fn, vt, va, om = 100.0, -0.30, -0.20, -1.5
        tau_fric = 0.90 * 0.8 * fn * 0.15
        env = min(100.0, max(0.5, tau_fric))
        cw = fn / (fn + 50.0)
        tau_raw = 250.0 * (vt - va) * cw + 15.0 * (vt / 0.15 - om)
        tau = env * math.tanh(tau_raw / max(env, 1.0))
        slip = 0.15 * om - va

        # 3. RateLimitedRamp trajectory
        if t < 0.75:
            ry = probe._analytical_ramp_step(t)
            rd = 0.8 * math.tanh((0.30 - ry) / 0.02)
        elif t < 1.15:
            y75 = probe._analytical_ramp_step(0.75)
            ry = probe._analytical_ramp_step(t - 0.75, y0=y75, target=0.40)
            rd = 0.8 * math.tanh((0.40 - ry) / 0.02)
        else:
            ry = probe._analytical_ramp_step(t - 1.15, y0=0.40, target=-0.15)
            rd = 0.8 * math.tanh((-0.15 - ry) / 0.02)

        # 4. SequentialStageLatch trajectories
        if t < 0.10:
            lc_s, lc_d = 1.0, t
        elif t < 0.20:
            lc_s, lc_d = 2.0, t - 0.10
        elif t < 0.30:
            lc_s, lc_d = 3.0, t - 0.20
        else:
            lc_s, lc_d = 4.0, t - 0.30

        if t < 0.20:
            lr_s, lr_d = 1.0, t
        elif t < 0.40:
            lr_s, lr_d = 2.0, t - 0.20
        elif t < 0.60:
            lr_s, lr_d = 3.0, t - 0.40
        elif t < 0.80:
            lr_s, lr_d = 1.0, t - 0.60
        else:
            lr_s, lr_d = 2.0, t - 0.80

        if t < 0.22:
            lfb_s, lfb_y = 1.0, min(0.25, t)
        elif t < 0.52:
            lfb_s, lfb_y = 2.0, min(0.55, t)
        else:
            lfb_s, lfb_y = 3.0, min(0.85, 0.52 + (t - 0.52))

        # 5. PitchGuard trajectory
        if t < 0.40:
            pg_sev, pg_ss, pg_bias, pg_act = 0.0, 1.0, 0.0, 0.0
        elif t < 0.80:
            pg_sev, pg_ss, pg_bias, pg_act = 0.5, 0.6, math.tanh(-0.25), 1.0
        elif t < 1.20:
            pg_sev, pg_ss, pg_bias, pg_act = 1.0, 0.2, math.tanh(-0.95), 1.0
        elif t < 1.60:
            pg_sev, pg_ss, pg_bias, pg_act = 0.5, 0.6, math.tanh(0.25), 1.0
        else:
            pg_sev, pg_ss, pg_bias, pg_act = 1.0, 0.2, math.tanh(0.95), 1.0

        # 6. Integrated closed-loop trajectory
        if t < 0.15:
            ic, ist, iry, itau, ienv, ivel, iom = 0.0, 1.0, 0.0, 0.0, 0.5, 0.0, 0.0
        elif t < 0.70:
            ic, ist, iry, itau, ienv, ivel, iom = 1.0, 2.0, min(0.5, 0.8 * (t - 0.15)), 5.0, 12.96, 0.30, 2.0
        else:
            ic, ist, iry, itau, ienv, ivel, iom = 1.0, 3.0, 0.60, 2.0, 12.96, 0.55, 3.7
        if 1.18 <= t <= 1.42:
            iss, iga = 0.35, 1.0
        else:
            iss, iga = 1.0, 0.0

        rows.append({
            "time": t,
            "ccConfirmed": cc_conf,
            "ccLevel": cc_lvl,
            "twdTorque": tau,
            "twdEnvelope": env,
            "twdSlip": slip,
            "twdSymErr": 0.0,
            "twdZeroTorque": 0.0,
            "rampY": ry,
            "rampDydt": rd,
            "latchCasStage": lc_s,
            "latchCasDwell": lc_d,
            "latchResStage": lr_s,
            "latchResDwell": lr_d,
            "latchFbStage": lfb_s,
            "latchFbY": lfb_y,
            "pgSpeedScale": pg_ss,
            "pgGuardBias": pg_bias,
            "pgSeverity": pg_sev,
            "pgActive": pg_act,
            "intConfirmed": ic,
            "intStage": ist,
            "intRampY": iry,
            "intSpeedScale": iss,
            "intGuardActive": iga,
            "intTorque": itau,
            "intEnvelope": ienv,
            "intVel": ivel,
            "intOmega": iom,
        })
    return rows


def _write_csv(path: Path, rows: list[dict[str, float]], fieldnames: list[str] | None = None) -> None:
    cols = fieldnames or list(rows[0].keys())
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=cols)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


class ControlPrimitivesStaticContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.lib_src = LIB_FILE.read_text(encoding="utf-8")
        cls.probe_src = PROBE_FILE.read_text(encoding="utf-8")

    def test_package_header_ascii_and_all_five_blocks_present(self) -> None:
        self.assertTrue(LIB_FILE.is_file())
        self.assertTrue(PROBE_FILE.is_file())
        self.assertTrue(self.lib_src.lstrip().startswith("within;"))
        self.assertIn("package V13ControlPrimitives", self.lib_src)
        self.assertIn("end V13ControlPrimitives;", self.lib_src)
        # Strict ASCII library source
        self.lib_src.encode("ascii")
        self.probe_src.encode("ascii")

        fn_block = _extract_block(self.lib_src, "function", "anyTrue")
        self.assertIn("input Boolean v[:];", fn_block)
        self.assertIn("output Boolean res;", fn_block)

        for name in probe.PRIMITIVES_BLOCK_NAMES:
            blk = _extract_block(self.lib_src, "block", name)
            self.assertIn("initial equation", blk, f"{name} missing parameter assertion block")
            self.assertIn("assert(", blk, f"{name} missing parameter assertions")

    def test_vehicle_agnostic_and_standalone_msl_only(self) -> None:
        forbidden_tokens = (
            "V13Planar",
            "V13MultiBody",
            "B560",
            "Asym2",
            "stair",
            "riser",
            "tread",
            "noseWheel",
            "frontLeg",
            "rearLeg",
            "external",
            "ExternalObject",
        )
        lowered = self.lib_src.lower()
        for tok in forbidden_tokens:
            self.assertNotIn(tok.lower(), lowered, f"Forbidden domain/external token in library: {tok}")

    def test_no_default_bindings_on_top_level_inputs(self) -> None:
        for name in probe.PRIMITIVES_BLOCK_NAMES:
            blk = _extract_block(self.lib_src, "block", name)
            for line in blk.splitlines():
                stripped = line.strip()
                if stripped.startswith((
                    "Modelica.Blocks.Interfaces.RealInput",
                    "Modelica.Blocks.Interfaces.BooleanInput",
                    "Modelica.Blocks.Interfaces.IntegerInput",
                    "input Real",
                    "input Boolean",
                    "input Integer",
                )):
                    before_if = stripped.split(" if ")[0]
                    no_mods = re.sub(r"\([^)]*\)", "", before_if)
                    no_strings = re.sub(r'"[^"]*"', "", no_mods)
                    self.assertNotIn("=", no_strings, f"Illegal default input binding in {name}: {stripped}")

    def test_key_structural_invariants(self) -> None:
        cc = _extract_block(self.lib_src, "block", "ContactConfirm")
        self.assertIn("pre(confirmedState)", cc)

        latch = _extract_block(self.lib_src, "block", "SequentialStageLatch")
        self.assertIn("annotation(Evaluate=true)", latch)
        self.assertIn("BooleanInput reset if allowReset", latch)
        self.assertIn("pre(currentStage)", latch)
        self.assertIn("anyTrue(stageMatch)", latch)
        self.assertNotIn("advance[currentStage]", latch)
        self.assertNotIn("advance[pre(currentStage)]", latch)

        pg = _extract_block(self.lib_src, "block", "PitchGuard")
        self.assertIn("3.0 - 2.0 * uPos", pg)
        self.assertIn("3.0 - 2.0 * uNeg", pg)
        self.assertIn("severity > 1e-6", pg)


class ControlPrimitivesCsvReadbackTests(unittest.TestCase):
    def test_valid_synthetic_csv_passes_all_checks(self) -> None:
        rows = _build_valid_synthetic_rows()
        with TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "probe_res.csv"
            _write_csv(csv_path, rows)
            report = probe.read_primitives_probe_measurements(csv_path)
        self.assertEqual(report["rows"], probe.PRIMITIVES_INTERVALS + 1)
        failed = [k for k, v in report["checks"].items() if not v["pass"]]
        self.assertEqual(failed, [], f"Unexpected failures on valid synthetic CSV: {failed}")
        self.assertGreaterEqual(len(report["checks"]), 30)

    def test_injected_violations_detected_per_primitive(self) -> None:
        mutations = [
            ("ContactConfirm", lambda r: r.__setitem__("ccConfirmed", 1.0) if abs(r["time"] - 0.16) < 1e-6 else None,
             "cc_bounce_rejected@0.0..0.245"),
            ("TractionWheelDrive", lambda r: r.__setitem__("twdSymErr", 0.05) if abs(r["time"] - 1.0) < 1e-6 else None,
             "twd_reverse_symmetry_max_err"),
            ("RateLimitedRamp", lambda r: r.__setitem__("rampY", 0.25) if abs(r["time"] - 0.20) < 1e-6 else None,
             "ramp_analytical_step_max_err"),
            ("SequentialStageLatch", lambda r: r.__setitem__("latchCasStage", 4.0) if abs(r["time"] - 0.05) < 1e-6 else None,
             "latch_anti_cascade_sequence"),
            ("PitchGuard", lambda r: r.__setitem__("pgGuardBias", 0.25) if abs(r["time"] - 0.60) < 1e-6 else None,
             "pg_nose_up_mid@0.60"),
            ("Integrated", lambda r: r.__setitem__("intTorque", 25.0) if abs(r["time"] - 0.50) < 1e-6 else None,
             "int_torque_within_envelope"),
        ]
        for label, mutator, expected_check in mutations:
            with self.subTest(primitive=label):
                rows = _build_valid_synthetic_rows()
                for row in rows:
                    mutator(row)
                with TemporaryDirectory() as tmp:
                    csv_path = Path(tmp) / "probe_res.csv"
                    _write_csv(csv_path, rows)
                    report = probe.read_primitives_probe_measurements(csv_path)
                self.assertFalse(report["checks"][expected_check]["pass"],
                                 f"Mutation on {label} did not fail {expected_check}")

    def test_corrupted_csv_rejected(self) -> None:
        base_rows = _build_valid_synthetic_rows()
        with TemporaryDirectory() as tmp:
            # 1. Missing required column
            p_missing = Path(tmp) / "missing.csv"
            trimmed = [{k: v for k, v in r.items() if k != "pgSeverity"} for r in base_rows]
            _write_csv(p_missing, trimmed)
            with self.assertRaises(ValueError):
                probe.read_primitives_probe_measurements(p_missing)

            # 2. Non-monotonic time
            p_nonmono = Path(tmp) / "nonmono.csv"
            bad_rows = [dict(r) for r in base_rows]
            bad_rows[10]["time"] = bad_rows[9]["time"] - 0.001
            _write_csv(p_nonmono, bad_rows)
            with self.assertRaises(ValueError):
                probe.read_primitives_probe_measurements(p_nonmono)

            # 3. Non-finite NaN value
            p_nan = Path(tmp) / "nan.csv"
            nan_rows = [dict(r) for r in base_rows]
            nan_rows[5]["rampY"] = float("nan")
            _write_csv(p_nan, nan_rows)
            with self.assertRaises(ValueError):
                probe.read_primitives_probe_measurements(p_nan)

            # 4. Incomplete grid (dropped interior point)
            p_grid = Path(tmp) / "grid.csv"
            _write_csv(p_grid, base_rows[:50] + base_rows[51:])
            with self.assertRaises(ValueError):
                probe.read_primitives_probe_measurements(p_grid)

            # 5. Duplicate header
            p_dup = Path(tmp) / "dup.csv"
            p_dup.write_text("time,time\n0.0,0.0\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                probe.read_primitives_probe_measurements(p_dup)


class ControlPrimitivesCompileMockTests(unittest.TestCase):
    def test_compile_primitives_probe_captures_errors_and_missing_exe_fail(self) -> None:
        with TemporaryDirectory() as tmp:
            work = Path(tmp)
            sources = {
                probe.PRIMITIVES_LIBRARY_NAME: b"within;\npackage V13ControlPrimitives end V13ControlPrimitives;\n",
                probe.PRIMITIVES_PROBE_NAME: b"within;\nmodel V13ControlPrimitivesProbe end V13ControlPrimitivesProbe;\n",
            }
            (work / "compile.stdout.log").write_text(
                "__V13_OMC__=OpenModelica v1.25.7\n"
                "__V13_MSL__=4.0.0\n"
                "__V13_LOADED__=true\n"
                "__V13_CHECK__=\n"
                "__V13_EXE__=\n"
                "__V13_ERRORS__=[V13ControlPrimitivesProbe.mo:42:5] Error: Mock syntax error\n"
                "__V13_ERRORS_END__\n"
                "ignored tail\n",
                encoding="utf-8",
            )
            (work / "compile.stderr.log").write_text("stderr line\n", encoding="utf-8")
            with patch.object(probe.server, "run_external", return_value={"status": "PASS"}):
                res = probe.compile_primitives_probe(work, sources, None, {"编译超时秒": 300})

            mos = (work / "probe.mos").read_text(encoding="ascii")
            self.assertIn('print("__V13_ERRORS_END__\\n");', mos)
            self.assertIn('loadFile("V13ControlPrimitives.mo"', mos)
            self.assertIn('loadFile("V13ControlPrimitivesProbe.mo"', mos)
            self.assertEqual(res["status"], "FAIL")
            self.assertEqual(
                res["omc_error_lines"],
                ["[V13ControlPrimitivesProbe.mo:42:5] Error: Mock syntax error", "stderr line"],
            )
            self.assertIn("Mock syntax error", res["omc_errors"])

            # Process-level failure also preserves extracted OMC diagnostics
            with patch.object(probe.server, "run_external", return_value={"status": "FAIL", "returncode": 1}):
                res_fail = probe.compile_primitives_probe(work, sources, None, {"编译超时秒": 300})
            self.assertEqual(res_fail["status"], "FAIL")
            self.assertEqual(len(res_fail["omc_error_lines"]), 2)


class ControlPrimitivesRealOmcProbeTests(unittest.TestCase):
    @unittest.skipUnless(tools.OMC.is_file(), "OpenModelica omc executable not available on this host")
    def test_real_omc_end_to_end_probe_and_cache_reuse(self) -> None:
        # 1. Isolated work_dir fresh compile + DASSL simulation
        with TemporaryDirectory() as tmp:
            isolated = probe.ensure_primitives_probe(project=None, timeout_s=300, work_dir=tmp)
            self.assertFalse(isolated["reused"])
            self.assertEqual(Path(isolated["probe_dir"]).resolve(), Path(tmp).resolve())
            self.assertTrue(isolated["omc_version"])
            self.assertTrue(isolated["msl_version"])
            self.assertGreaterEqual(isolated["checks_passed"], 30)

            # Check zero compile errors AND zero warnings (no algebraic loops, no chattering)
            self.assertEqual(
                isolated["omc_error_lines"],
                [],
                f"Unexpected OMC diagnostics: {isolated['omc_error_lines']}",
            )

            sim_stdout = (Path(tmp) / "simulate.stdout.log").read_text(encoding="utf-8", errors="replace")
            self.assertNotIn("chattering", sim_stdout.lower())

        # 2. Shared cache run + verified cache reuse
        first = probe.ensure_primitives_probe(project=None, timeout_s=300)
        second = probe.ensure_primitives_probe(project=None, timeout_s=300)
        self.assertTrue(second["reused"])
        self.assertEqual(first["library_sha256"], second["library_sha256"])
        self.assertEqual(first["probe_sha256"], second["probe_sha256"])
        self.assertEqual(first["csv_sha256"], second["csv_sha256"])
        self.assertEqual(first["probe_dir"], second["probe_dir"])
        self.assertEqual(first["checks_passed"], second["checks_passed"])
        self.assertEqual(isolated["csv_sha256"], second["csv_sha256"])

    @unittest.skipUnless(tools.OMC.is_file(), "OpenModelica omc executable not available on this host")
    def test_real_omc_coload_with_planar_and_multibody_zero_errors(self) -> None:
        """Verify V13ControlPrimitives.mo co-loads cleanly alongside V13Planar.mo and V13MultiBody.mo."""
        with TemporaryDirectory() as tmp:
            work = Path(tmp)
            for name in ("V13Planar.mo", "V13MultiBody.mo", probe.PRIMITIVES_LIBRARY_NAME, probe.PRIMITIVES_PROBE_NAME):
                (work / name).write_bytes((MODULES / name).read_bytes())
            script = (
                'setCommandLineOptions("--ignoreCommandLineOptionsAnnotation=true --ignoreSimulationFlagsAnnotation=true");\n'
                'msl := loadModel(Modelica);\n'
                'a := loadFile("V13Planar.mo", uses=false, allowWithin=false);\n'
                'b := loadFile("V13MultiBody.mo", uses=false, allowWithin=false);\n'
                'c := loadFile("V13ControlPrimitives.mo", uses=false, allowWithin=false);\n'
                'p := loadFile("V13ControlPrimitivesProbe.mo", uses=false, allowWithin=false);\n'
                'print("__V13_LOADED__=" + String(msl and a and b and c and p) + "\\n");\n'
                'checked := checkModel(V13ControlPrimitivesProbe);\n'
                'print("__V13_CHECK__=" + checked + "\\n");\n'
                'print("__V13_ERRORS__=" + getErrorString() + "\\n");\n'
                'print("__V13_ERRORS_END__\\n");\n'
            )
            (work / "coload.mos").write_text(script, encoding="ascii", newline="\n")
            deadline = datetime.now(timezone.utc) + timedelta(seconds=120)
            proc = probe.server.run_external([str(tools.OMC), "coload.mos"], work, work, "coload", 120, deadline)
            self.assertEqual(proc["status"], "PASS")
            stdout = (work / "coload.stdout.log").read_text(encoding="utf-8", errors="replace")
            stderr = (work / "coload.stderr.log").read_text(encoding="utf-8", errors="replace")
            self.assertEqual(probe.server.omc_marker(stdout, "__V13_LOADED__"), "true")
            self.assertIn("completed successfully", probe.server.omc_marker(stdout, "__V13_CHECK__").lower())
            self.assertEqual(probe.server.extract_omc_errors(stdout, stderr), [])


if __name__ == "__main__":
    unittest.main()
