import csv
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from week14 import component_budget as budget, component_probe as probe
from week14.model_settings import MAX_OUTPUT_TOKENS, MODEL, model_settings


class ComponentTests(unittest.TestCase):
    def test_changed_or_second_assembly_request_is_rejected(self):
        now = datetime.now(timezone.utc)
        grant = {"开始UTC": (now-timedelta(minutes=1)).isoformat(), "截止UTC": (now+timedelta(minutes=1)).isoformat(),
                 "模型": MODEL, "输入token": 60000, "输出token": MAX_OUTPUT_TOKENS,
                 "设计SHA256": "d", "失败ModelicaSHA256": "m", "SysMLSHA256": "s"}
        binding = {"design_sha256": "d", "failed_modelica_sha256": "m", "sysml_sha256": "s", "library_sha256": "l"}
        body = {**model_settings(),
                "messages": [{"role": "user", "content": json.dumps(binding)}]}
        with patch.object(budget, "grant", return_value=grant), patch.object(budget, "probe_pass", return_value={"library_sha256": "l"}):
            self.assertEqual(budget.request_grant(None, body, 60000, []), grant)
            with self.assertRaises(ValueError):
                budget.request_grant(None, dict(body, model="deepseek-v4-pro", max_tokens=12000), 60000, [])
            with self.assertRaises(ValueError):
                budget.request_grant(None, body, 60001, [])
            with self.assertRaises(ValueError):
                budget.request_grant(None, body, 60000, [(None, {"动作": budget.ACTION})])
            body["messages"][0]["content"] = json.dumps(dict(binding, library_sha256="changed"))
            with self.assertRaises(ValueError):
                budget.request_grant(None, body, 60000, [])

    def test_csv_detects_wrong_suspended_force(self):
        samples = {"floorForceZ": 23, "combinedForceX": -62, "combinedForceZ": 23, "cornerNormal": 73,
                   "cornerContactX": 1, "cornerContactZ": .3, "cornerSlip": -.34, "cornerNormalSpeed": -.48,
                   "cornerContactTorque": -3.65*math.tanh(3.4),
                   "cornerContactPower": -35.04 - .34*36.5*math.tanh(3.4), "cornerDampingPower": 23.04,
                   "cornerFrictionPower": .34*36.5*math.tanh(3.4), "cornerElasticEnergy": .3125, "cornerEnergyResidual": 0,
                   "airX": 0, "airZ": 2.955, "airVZ": -.9, "airPitch": .004, "airPitchRate": .08,
                   "airOmega": .4, "airForceX": 0, "airForceZ": 12, "airDriveWork": .048, "airEnergyResidual": 0}
        heights = {10:.2, 24:.31, 30:.36, 73:.31, 77:.2}
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/"sample.csv"
            (path.parent/"model_init.xml").write_text("<model/>", encoding="utf-8")
            with path.open("w", newline="", encoding="utf-8") as output:
                writer = csv.DictWriter(output, fieldnames=["time", "sampleX", "sampleHeight", *samples])
                writer.writeheader()
                for i in range(101):
                    writer.writerow(dict(samples, time=i/1000, sampleX=.95+i*.022, sampleHeight=heights.get(i, 0)))
            report = probe.read_measurements(path)
        self.assertEqual([key for key, data in report["checks"].items() if not data["pass"]], ["airForceZ@0.1"])

    def test_compile_multibody_probe_writes_errors_end_marker_and_omc_error_lines(self):
        with TemporaryDirectory() as tmp:
            work = Path(tmp)
            sources = {
                "V13Planar.mo": b"package V13Planar end V13Planar;\n",
                "V13MultiBody.mo": b"package V13MultiBody end V13MultiBody;\n",
                "V13MultiBodyProbe.mo": b"model V13MultiBodyProbe end V13MultiBodyProbe;\n",
            }
            (work / "compile.stdout.log").write_text(
                "__V13_OMC__=OpenModelica v1.25.7\n"
                "__V13_MSL__=4.0.0\n"
                "__V13_LOADED__=true\n"
                "__V13_CHECK__=\n"
                "__V13_EXE__=\n"
                "__V13_ERRORS__=[V13MultiBodyProbe.mo:12:3] Error: Test syntax failure\n"
                "__V13_ERRORS_END__\n"
                "trailing ignored\n",
                encoding="utf-8",
            )
            (work / "compile.stderr.log").write_text("stderr diagnostic line\n", encoding="utf-8")
            with patch.object(probe.server, "run_external", return_value={"status": "PASS"}):
                res = probe.compile_multibody_probe(work, sources, None, {"编译超时秒": 600})
            mos_text = (work / "probe.mos").read_text(encoding="ascii")
            self.assertIn('print("__V13_ERRORS_END__\\n");', mos_text)
            self.assertEqual(res["status"], "FAIL")
            self.assertEqual(
                res["omc_error_lines"],
                ["[V13MultiBodyProbe.mo:12:3] Error: Test syntax failure", "stderr diagnostic line"],
            )
            self.assertIn("Test syntax failure", res["omc_errors"])

            # Process-level FAIL also captures omc_error_lines
            with patch.object(probe.server, "run_external", return_value={"status": "FAIL", "returncode": 1}):
                res_proc_fail = probe.compile_multibody_probe(work, sources, None, {"编译超时秒": 600})
            self.assertEqual(res_proc_fail["status"], "FAIL")
            self.assertEqual(len(res_proc_fail["omc_error_lines"]), 2)
