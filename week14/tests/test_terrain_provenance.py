"""离线重建后的整车文件必须同时绑定产品原件、有效模型与地形映射。"""
from contextlib import ExitStack
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import component_assembly as assembly


class TerrainProvenanceTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name)
        self.bundle = self.project / "pair"
        self.bundle.mkdir()
        archive = ROOT / "results" / "s3-asym2" / "组件装配"
        historical = json.loads((archive / "manifest.json").read_bytes())
        old = historical["component_manifest"]
        design = historical["design_sha256"]
        self.permission = {"设计SHA256": design, "SysMLSHA256": old["sysml_sha256"],
                           "失败ModelicaSHA256": old["failed_modelica_sha256"]}
        probe = {key:old[key] for key in ("probe_sha256", "library_sha256")}
        probe["csv_sha256"] = old["probe_csv_sha256"]
        self.raw = (archive / "model.mo").read_bytes()
        sy = (archive / "model.sysml").read_bytes()
        library = (archive / assembly.LIBRARY).read_bytes()
        req = {k:v for k, v in historical.items() if k not in (
            "component_manifest", "checks_sha256", "model_name", "modelica_sha256", "sysml_sha256")}
        folder = self.project / "生成条件" / design
        folder.mkdir(parents=True)
        (folder / "映射要求.json").write_bytes(assembly.json_bytes(req))
        updated, provenance, changes = assembly.terrain_artifacts(self.raw, req["parameters"])
        self.assertEqual(provenance["status"], "PASS", changes.decode())
        self.assertNotEqual(updated, self.raw)
        self.contents = {"modelica": updated, "sysml": sy}
        self.manifest = dict(req, model_name=assembly.MODEL,
                             component_manifest=assembly.component_record(
                                 self.permission, probe, old["sysml_receipt"], old["modelica_receipt"]),
                             terrain_mapping=provenance, modelica_sha256=assembly.digest(updated),
                             sysml_sha256=assembly.digest(sy))
        report = assembly.reports(self.manifest, updated, sy, None)
        self.assertEqual(report["status"], "PASS", report)
        report_bytes = assembly.json_bytes(report)
        self.manifest["checks_sha256"] = assembly.digest(report_bytes)
        for name, data in ((assembly.LIBRARY, library), ("产品装配原文.mo", self.raw), ("地形映射.json", changes),
                           ("装配核查.json", report_bytes)):
            (self.bundle / name).write_bytes(data)
        stack = self.enterContext(ExitStack())
        for name, value in (("grant", self.permission), ("probe_pass", probe),
                            ("preserved_sysml", (sy, old["sysml_receipt"])),
                            ("product_reply", (self.raw, old["modelica_receipt"]))):
            stack.enter_context(patch.object(assembly, name, return_value=value))

    def verify(self):
        return assembly.verified_bundle(self.project, self.bundle, self.manifest, self.contents, None)

    def test_rebuild_matches_receipt_and_detects_file_substitution(self):
        self.assertEqual(self.verify()[0], self.permission)
        for name in ("产品装配原文.mo", "地形映射.json"):
            file = self.bundle / name
            saved = file.read_bytes()
            file.write_bytes(saved + b" ")
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.verify()
            file.write_bytes(saved)
        self.contents["modelica"] = self.raw
        with self.assertRaises(ValueError):
            self.verify()

    def test_changed_model_cannot_be_claimed_as_raw_product_output(self):
        del self.manifest["terrain_mapping"]
        with self.assertRaises(ValueError):
            self.verify()

    def test_saved_assembly_rebuilds_and_binds_only_the_sysml_import_revision(self):
        original = self.contents["sysml"]
        with self.assertRaisesRegex(ValueError, "第 2 行 import 缺少显式可见性"):
            assembly.verified_bundle(self.project, self.bundle, self.manifest, self.contents, {})
        design = self.permission["设计SHA256"]
        requirements = json.loads((self.project / "生成条件" / design / "映射要求.json").read_bytes())
        with patch.object(assembly, "load_confirmed_design", return_value={"设计版本": {"整车候选": {}}}), \
                patch.object(assembly, "mapping", return_value=(None, requirements)), \
                patch.object(assembly, "request") as request:
            self.assertEqual(assembly.assemble(self.project, design, saved_only=True), 0)
            self.assertEqual(assembly.assemble(self.project, design, saved_only=True), 0)
        request.assert_not_called()
        bundle, = (self.project / "双源码").iterdir()
        manifest = json.loads((bundle / "manifest.json").read_bytes())
        contents = {"modelica": (bundle / "model.mo").read_bytes(), "sysml": (bundle / "model.sysml").read_bytes()}
        self.assertEqual(contents["modelica"], self.contents["modelica"])
        effective = original.replace(b"import ScalarValues::*;", b"private import ScalarValues::*;", 1)
        self.assertNotEqual(effective, original)
        self.assertEqual(contents["sysml"], effective)
        self.assertEqual(manifest["component_manifest"]["sysml_sha256"], assembly.digest(original))
        self.assertEqual(manifest["sysml_sha256"], assembly.digest(effective))
        self.assertEqual(assembly.verified_bundle(self.project, bundle, manifest, contents, {})[0], self.permission)
        for name in (assembly.ORIGINAL_SYSML, assembly.SYSML_IMPORT_DIFF):
            file = bundle / name
            saved = file.read_bytes()
            file.write_bytes(saved + b" ")
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "产品原件或逐行差异"):
                assembly.verified_bundle(self.project, bundle, manifest, contents, {})
            file.write_bytes(saved)
        del manifest["sysml_import_mapping"]
        with self.assertRaises(ValueError):
            assembly.verified_bundle(self.project, bundle, manifest, contents, {})
