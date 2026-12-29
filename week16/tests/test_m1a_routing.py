"""M1a Offline Unit Tests: DomainPack 9-stage protocol, project.json store, DomainRegistry,
StairClimberPack thin adapter, v15 CLI/PS1/chat routing, OMC work isolation, and week15 read-only guards.

100% offline, zero DeepSeek API calls, zero writes into week14/week15.
"""

from __future__ import annotations

import argparse
import ast
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

WEEK16_DIR = Path(__file__).resolve().parent.parent
if str(WEEK16_DIR) not in sys.path:
    sys.path.insert(0, str(WEEK16_DIR))

import v14  # noqa: E402
import v14_studio  # noqa: E402
import v15  # noqa: E402
import v15_chat  # noqa: E402
from mbse_core.registry import DomainRegistry, UnknownDomainError  # noqa: E402
from mbse_core.runtime import project_store  # noqa: E402
from mbse_core.runtime.project_store import (  # noqa: E402
    PROJECT_MANIFEST_FILENAME,
    PROJECT_SCHEMA_VERSION,
    ProjectIdentityError,
    ProjectPathError,
    ReadonlyLegacyPathError,
    assert_writable_project_dir,
    is_readonly_legacy_path,
    read_project_manifest,
    resolve_project_path,
    write_project_manifest,
)
from packs.bootstrap import create_default_registry  # noqa: E402
from packs.protocol import (  # noqa: E402
    CommandSpec,
    ConfirmablePack,
    DerivationResult,
    DesignPromptResult,
    DiagnoseResult,
    DomainPack,
    EidsResult,
    JudgeResult,
    ModelicaAssembleResult,
    PackDescriptor,
    PreflightResult,
    RenderablePack,
    SpecReadResult,
    SysmlBuildResult,
)
from packs.stair_climber.pack import StairClimberPack  # noqa: E402
from v14_core import v14_improve_control, v14_post_sim, v14_project_base, v14_workflow  # noqa: E402

GOLDEN_ASYM2 = WEEK16_DIR / "tests" / "fixtures" / "golden_designs" / "asym2_planar"
TEMPLATE_XLSX = WEEK16_DIR / "outputs" / "正式规格表" / "爬楼小车规格表-V2.xlsx"


class _DummySecondPack:
    """Synthetic second domain pack proving DomainRegistry routes independently of stair_climber."""

    def __init__(self, *, eids_error_count: int = 0) -> None:
        self.dispatched: list[tuple[str, list[str], Path | None]] = []
        self.chat_projects: list[Path | None] = []
        self._eids_error_count = eids_error_count
        self._descriptor = PackDescriptor(
            domain_id="uav_quadrotor",
            display_name="四旋翼无人机（测试替身）",
            pack_version="0.1.0",
            description="用于验证多领域注册与自动路由的离线测试领域包",
            supported_commands=("status", "check-sources", "uav-sizing"),
            command_specs=(
                CommandSpec("status", readonly=True, value_flags=("--format",)),
                CommandSpec("check-sources", readonly=True),
                CommandSpec(
                    "uav-sizing",
                    readonly=True,
                    value_flags=("--rotor-count", "--payload-kg"),
                    write_trigger_flags=("--write-spec",),
                ),
            ),
            status="experimental",
        )

    @property
    def descriptor(self) -> PackDescriptor:
        return self._descriptor

    @property
    def domain_id(self) -> str:
        return self._descriptor.domain_id

    @property
    def pack_version(self) -> str:
        return self._descriptor.pack_version

    def new_project(self, project_dir: Path, *, source: Path | None = None, need: str = "", **kwargs) -> Path:
        safe = assert_writable_project_dir(project_dir)
        safe.mkdir(parents=True, exist_ok=True)
        (safe / "uav_need.txt").write_text(need, encoding="utf-8")
        write_project_manifest(safe, domain=self.domain_id, pack_version=self.pack_version, overwrite=True)
        return safe

    def dispatch_cli(self, command: str, argv: list[str], *, project_dir: Path | None = None) -> int:
        self.dispatched.append((command, list(argv), project_dir))
        print(json.dumps({"routed_domain": self.domain_id, "command": command, "project": str(project_dir)}))
        return 0

    def launch_chat(self, project_dir: Path | None = None, argv: list[str] | None = None) -> int:
        self.chat_projects.append(project_dir)
        return 0

    def read_spec(self, project_dir: Path, **kwargs) -> SpecReadResult:
        return SpecReadResult(status="ok", project_dir=project_dir)

    def preflight(self, project_dir: Path, **kwargs) -> PreflightResult:
        return PreflightResult(status="PASS", issues=(), blocking_count=0)

    def build_design_prompt(self, project_dir: Path, **kwargs) -> DesignPromptResult:
        return DesignPromptResult(status="ok", project_dir=project_dir)

    def derive_parameters(self, project_dir: Path, **kwargs) -> DerivationResult:
        return DerivationResult(status="ok")

    def build_sysml(self, project_dir: Path, **kwargs) -> SysmlBuildResult:
        return SysmlBuildResult(status="ok", sysml_path=project_dir / "model.sysml", parse_mode="SLL", ir_kind="generic_v15")

    def build_eids(self, project_dir: Path, **kwargs) -> EidsResult:
        from mbse_core.eids import EIDS_AUTHORITY, EIDS_SCHEMA_VERSION, EidsView

        view = EidsView(
            schema_version=EIDS_SCHEMA_VERSION,
            authority=EIDS_AUTHORITY,
            domain=self.domain_id,
            meta={"package_name": "DummyUAV"},
        )
        if self._eids_error_count > 0:
            return EidsResult(
                status="FAIL",
                eids_json_path=None,
                error_count=self._eids_error_count,
                warn_count=0,
                summary=f"存在 {self._eids_error_count} 项 eIDS ERROR",
                details={
                    "eids_view": view.to_dict(),
                    "check": {"status": "FAIL", "error_count": self._eids_error_count, "warn_count": 0, "findings": []},
                },
            )
        return EidsResult(
            status="PASS",
            eids_json_path=project_dir / "eids_view.json",
            error_count=0,
            warn_count=0,
            summary="ok",
            details={"eids_view": view.to_dict()},
        )

    def assemble_modelica(self, project_dir: Path, **kwargs) -> ModelicaAssembleResult:
        return ModelicaAssembleResult(status="PASS", modelica_path=project_dir / "model.mo")

    def judge(self, project_dir: Path, **kwargs) -> JudgeResult:
        return JudgeResult(status="PASS", metrics_by_key={"hover_min": 20.0}, task_conclusion="完成")

    def diagnose(self, project_dir: Path, **kwargs) -> DiagnoseResult:
        return DiagnoseResult(status="ok", root_cause_code="PASS_COMPLETE")


class TestM1aProtocolAndGuards(unittest.TestCase):
    def test_01_protocol_dataclasses_and_runtime_checkable(self) -> None:
        pack = StairClimberPack()
        self.assertIsInstance(pack, DomainPack)
        self.assertIsInstance(pack, ConfirmablePack)
        self.assertIsInstance(pack, RenderablePack)
        self.assertEqual(pack.descriptor.capabilities.studio_backend, "v14_legacy")
        self.assertGreater(len(pack.descriptor.command_specs), 0)
        self.assertIsInstance(_DummySecondPack(), DomainPack)
        self.assertEqual(pack.domain_id, "stair_climber")
        self.assertEqual(pack.descriptor.domain_id, "stair_climber")

        # Verify all 9 strongly-typed dataclasses serialize cleanly
        samples = [
            SpecReadResult(status="ok", project_dir=Path("p"), total_fields=34, filled_fields=12),
            PreflightResult(status="PASS", issues=(), blocking_count=0),
            DesignPromptResult(status="ok", project_dir=Path("p"), request_sha256="a" * 64),
            DerivationResult(status="ok", derived_fields={"mass": 12.0}, summary="ok"),
            SysmlBuildResult(status="ok", sysml_path=Path("p/model.sysml"), parse_mode="SLL", ir_kind="stair_climber_v14"),
            EidsResult(status="PASS", eids_json_path=Path("p/eids_view.json"), error_count=0, warn_count=1, summary="warn"),
            ModelicaAssembleResult(status="PASS", modelica_path=Path("p/model.mo"), backend="V13Planar", version_id="v1"),
            JudgeResult(status="PASS", metrics_by_key={"ascent_time_s": 44.04}, task_conclusion="完成"),
            DiagnoseResult(status="ok", root_cause_code="PASS_COMPLETE", backend="V13Planar"),
        ]
        for obj in samples:
            as_json = json.dumps(obj.to_dict(), ensure_ascii=False)
            self.assertTrue(as_json.startswith("{"))

    def test_02_omc_work_isolation_and_week14_week15_readonly_guards(self) -> None:
        # 1. OMC work root isolated inside results/omc-work/v15-runs (pure ASCII)
        self.assertEqual(
            v14_workflow.V14_OMC_WORK_ROOT.resolve(),
            (WEEK16_DIR / "results" / "omc-work" / "v15-runs").resolve(),
        )
        self.assertTrue(str(v14_workflow.V14_OMC_WORK_ROOT.resolve()).isascii())

        # 2. project_store, v14_project_base, v14_workflow, and v14_studio all block week14 & week15 writes
        for legacy_dir in (
            WEEK16_DIR.parent / "week14" / "projects" / "demo",
            WEEK16_DIR.parent / "week15" / "projects" / "Asym2_S2A0中文回归",
        ):
            self.assertTrue(is_readonly_legacy_path(legacy_dir))
            self.assertTrue(v14_project_base.is_readonly_legacy_path(legacy_dir))
            self.assertTrue(v14_studio._is_inside_readonly_legacy_week(legacy_dir))
            with self.assertRaises(ReadonlyLegacyPathError):
                assert_writable_project_dir(legacy_dir)
            with self.assertRaises(ReadonlyLegacyPathError):
                write_project_manifest(legacy_dir, domain="stair_climber", pack_version="1.0.0")
            with self.assertRaises(PermissionError):
                v14_project_base.assert_writable_project_dir(legacy_dir)
            with self.assertRaises(PermissionError):
                v14_workflow.confirm_v14_project(legacy_dir)
            with self.assertRaises(PermissionError):
                v14_workflow.run_v14_readback(legacy_dir)
            with self.assertRaises(PermissionError):
                v14_post_sim.run_v14_diagnose(legacy_dir, save=True)
            with self.assertRaises(PermissionError):
                v14_post_sim.run_v14_readback_drill(legacy_dir)
            with self.assertRaises(PermissionError):
                v14_improve_control.run_v14_improve_control(legacy_dir)
            with self.assertRaises(PermissionError):
                v14.main(["patch", str(legacy_dir), "--set", "chassis.bodyMass=10"])
            with self.assertRaises(PermissionError):
                v14.main(["sync", str(legacy_dir)])
            with self.assertRaises(PermissionError):
                v14.main(["build-sysml", str(legacy_dir), "--no-render"])

        # week16 project paths are NOT readonly legacy
        w16_sample = WEEK16_DIR / "projects" / "sample_ok"
        self.assertFalse(is_readonly_legacy_path(w16_sample))
        self.assertFalse(v14_studio._is_inside_readonly_legacy_week(w16_sample))

    def test_03_project_store_manifest_legacy_fallback_and_traversal_defense(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v15_m1a_store_") as td:
            root = Path(td)
            # Traversal, trailing-dot & reserved name rejection for new project names
            for bad in ("", "  ", ".", "..", "trailing.", "../escape", "a/b", r"a\b", "CON", "NUL", "C:drive"):
                with self.assertRaises(ProjectPathError, msg=f"bare name should reject {bad!r}"):
                    resolve_project_path(bad, projects_root=root, must_be_writable=True, allow_explicit_path=False)
            # Traversal & drive-relative rejection even when explicit paths are allowed
            for bad_explicit in (".", "..", "../escape", "foo/../bar", "C:drive"):
                with self.assertRaises(ProjectPathError, msg=f"explicit path should reject {bad_explicit!r}"):
                    resolve_project_path(bad_explicit, projects_root=root, must_be_writable=True, allow_explicit_path=True)

            # Write & read project.json round-trip
            p1 = root / "测试项目_V15"
            written = write_project_manifest(p1, domain="stair_climber", pack_version="1.0.0", metadata={"tag": "qa"})
            self.assertEqual(written.schema_version, PROJECT_SCHEMA_VERSION)
            self.assertTrue((p1 / PROJECT_MANIFEST_FILENAME).is_file())
            loaded = read_project_manifest(p1)
            self.assertFalse(loaded.inferred)
            self.assertEqual(loaded.domain, "stair_climber")
            self.assertEqual(loaded.pack_version, "1.0.0")
            self.assertEqual(loaded.metadata["tag"], "qa")

            # Overwrite guard
            with self.assertRaises(FileExistsError):
                write_project_manifest(p1, domain="stair_climber", pack_version="1.0.1", overwrite=False)

            # Legacy V14 stair-climber project without project.json (explicit Chassis/V13Planar signature) -> read-only fallback writes ZERO bytes
            p_legacy = root / "历史V14项目"
            p_legacy.mkdir()
            (p_legacy / "model.sysml").write_text("package Demo { part def Chassis {} }\n", encoding="utf-8")
            before_files = sorted(p.name for p in p_legacy.iterdir())
            inferred = read_project_manifest(p_legacy, allow_legacy_fallback=True)
            after_files = sorted(p.name for p in p_legacy.iterdir())
            self.assertTrue(inferred.inferred)
            self.assertEqual(inferred.domain, "stair_climber")
            self.assertEqual(before_files, after_files)
            self.assertFalse((p_legacy / PROJECT_MANIFEST_FILENAME).exists())

            # UAV model.sysml (or generic model.sysml / manifest.json / judge.json) without project.json MUST NOT misroute to stair_climber
            uav_sample = WEEK16_DIR / "m0_probe" / "sample_uav_full.sysml"
            p_uav_no_id = root / "无身份证无人机项目"
            p_uav_no_id.mkdir()
            (p_uav_no_id / "model.sysml").write_text(uav_sample.read_text(encoding="utf-8"), encoding="utf-8")
            with self.assertRaises(ProjectIdentityError):
                read_project_manifest(p_uav_no_id, allow_legacy_fallback=True)

            p_generic_files = root / "仅通用文件目录"
            p_generic_files.mkdir()
            (p_generic_files / "manifest.json").write_text("{}\n", encoding="utf-8")
            (p_generic_files / "judge.json").write_text("{}\n", encoding="utf-8")
            (p_generic_files / "model.sysml").write_text("package GenericDrone {}\n", encoding="utf-8")
            with self.assertRaises(ProjectIdentityError):
                read_project_manifest(p_generic_files, allow_legacy_fallback=True)

            # Empty directory with no project.json and no legacy markers -> rejected cleanly
            p_empty = root / "空目录"
            p_empty.mkdir()
            with self.assertRaises(ProjectIdentityError):
                read_project_manifest(p_empty, allow_legacy_fallback=True)

            # Symlink & Windows NTFS junction defense (mocked so test runs without admin privileges)
            with mock.patch.object(Path, "is_symlink", return_value=True):
                with self.assertRaises(ProjectPathError):
                    assert_writable_project_dir(p1)
                with self.assertRaises(ProjectPathError):
                    read_project_manifest(p1)
            if hasattr(Path, "is_junction"):
                with mock.patch.object(Path, "is_junction", return_value=True):
                    with self.assertRaises(ProjectPathError):
                        assert_writable_project_dir(p1)
                    with self.assertRaises(ProjectPathError):
                        read_project_manifest(p1)


class TestM1aRegistryPackAndCli(unittest.TestCase):
    def test_04_registry_multi_domain_routing_and_unknown_domain_error(self) -> None:
        reg = create_default_registry()
        base_domains = list(reg.domain_ids())
        self.assertIn("stair_climber", base_domains)

        dummy = _DummySecondPack()
        reg.register(dummy)
        self.assertEqual(reg.domain_ids(), sorted(base_domains + ["uav_quadrotor"]))

        with self.assertRaises(ValueError):
            reg.register(dummy, replace=False)
        with self.assertRaises(UnknownDomainError):
            reg.get("nonexistent_domain")

        with tempfile.TemporaryDirectory(prefix="v15_m1a_route_") as td:
            root = Path(td)
            uav_dir = dummy.new_project(root / "四旋翼项目01", need="悬停 20 分钟")
            pack, manifest = reg.resolve_for_project(uav_dir)
            self.assertIs(pack, dummy)
            self.assertEqual(manifest.domain, "uav_quadrotor")
            self.assertFalse(manifest.inferred)

            # Route via v15.main -> hits dummy pack, never stair_climber
            buf = StringIO()
            with redirect_stdout(buf):
                rc = v15.main(["status", str(uav_dir)], registry=reg)
            self.assertEqual(rc, 0)
            self.assertEqual(len(dummy.dispatched), 1)
            self.assertEqual(dummy.dispatched[0][0], "status")

            # Custom command declared ONLY by the second domain pack routes dynamically via registry
            # INCLUDING custom CommandSpec.value_flags (--rotor-count, --payload-kg) placed BEFORE project path
            buf_custom = StringIO()
            with redirect_stdout(buf_custom):
                rc_custom = v15.main(
                    ["uav-sizing", "--rotor-count", "6", "--payload-kg", "0.5", str(uav_dir)],
                    registry=reg,
                )
            self.assertEqual(rc_custom, 0)
            self.assertEqual(dummy.dispatched[-1][0], "uav-sizing")
            self.assertEqual(json.loads(buf_custom.getvalue())["routed_domain"], "uav_quadrotor")
            self.assertEqual(Path(json.loads(buf_custom.getvalue())["project"]).resolve(), uav_dir.resolve())

            # `v15 <cmd> <project> --help` routes via valid project manifest (to uav_quadrotor, NOT stair_climber!)
            buf_proj_help = StringIO()
            with redirect_stdout(buf_proj_help):
                rc_proj_help = v15.main(["status", str(uav_dir), "--help"], registry=reg)
            self.assertEqual(rc_proj_help, 0)
            self.assertEqual(dummy.dispatched[-1][0], "status")
            self.assertIn("--help", dummy.dispatched[-1][1])
            self.assertEqual(dummy.dispatched[-1][2].resolve(), uav_dir.resolve())

            buf_help = StringIO()
            with redirect_stdout(buf_help):
                rc_help = v15.main(["uav-sizing", "--help"], registry=reg)
            self.assertEqual(rc_help, 0)
            self.assertEqual(dummy.dispatched[-1][0], "uav-sizing")

            # v15 diagram --help routes via mbse_core/render/diagram_cli.py cleanly
            buf_diag_help = StringIO()
            with redirect_stdout(buf_diag_help):
                rc_diag_help = v15.main(["diagram", "--help"], registry=reg)
            self.assertEqual(rc_diag_help, 0)
            self.assertIn("v15 diagram render", buf_diag_help.getvalue())

            # UAV model.sysml without project.json -> rejected cleanly (rc=2, NO misroute to stair_climber)
            uav_no_id = root / "无身份证无人机"
            uav_no_id.mkdir()
            (uav_no_id / "model.sysml").write_text(
                (WEEK16_DIR / "m0_probe" / "sample_uav_full.sysml").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            err_uav = StringIO()
            with redirect_stderr(err_uav):
                rc_uav_no_id = v15.main(["status", str(uav_no_id)], registry=reg)
            self.assertEqual(rc_uav_no_id, 2)

            # Non-existent project directory -> returns non-zero (NO silent fallback to stair_climber)
            missing_dir = root / "不存在项目目录"
            err_miss = StringIO()
            with redirect_stderr(err_miss):
                rc_miss = v15.main(["status", str(missing_dir)], registry=reg)
            self.assertNotEqual(rc_miss, 0)
            self.assertIn("未找到项目目录", err_miss.getvalue())

            # v15 export-eids-db returns non-zero when eIDS has ERRORs, unless --allow-errors is passed
            reg_err = create_default_registry()
            dummy_err = _DummySecondPack(eids_error_count=2)
            reg_err.register(dummy_err)
            db_blocked = root / "blocked.sqlite"
            out_blocked = StringIO()
            with redirect_stdout(out_blocked):
                rc_blocked = v15.main(
                    ["export-eids-db", str(uav_dir), "--out", str(db_blocked), "--json"],
                    registry=reg_err,
                )
            self.assertNotEqual(rc_blocked, 0)
            self.assertEqual(json.loads(out_blocked.getvalue())["status"], "FAIL")
            self.assertEqual(json.loads(out_blocked.getvalue())["error_count"], 2)
            self.assertFalse(db_blocked.exists())

            out_allow = StringIO()
            with redirect_stdout(out_allow):
                rc_allow = v15.main(
                    ["export-eids-db", str(uav_dir), "--out", str(db_blocked), "--allow-errors", "--json"],
                    registry=reg_err,
                )
            self.assertEqual(rc_allow, 0, out_allow.getvalue())
            allow_data = json.loads(out_allow.getvalue())
            self.assertEqual(allow_data["status"], "WARN_WITH_ERRORS")
            self.assertTrue(allow_data["allow_errors"])
            self.assertTrue(db_blocked.is_file())

            # Unknown domain in project.json -> clean non-zero error (NO silent fallback!)
            bad_dir = root / "未知领域项目"
            write_project_manifest(bad_dir, domain="rocket_stage", pack_version="0.1.0")
            err_buf = StringIO()
            with redirect_stderr(err_buf):
                rc_bad = v15.main(["status", str(bad_dir)], registry=reg)
            self.assertEqual(rc_bad, 2)
            self.assertIn("rocket_stage", err_buf.getvalue())

            # Write commands (including readback, diagnose --save, judge --recompute) targeting week15 -> blocked
            fake_w15_proj = WEEK16_DIR.parent / "week15" / "projects" / "Asym2_S2A0中文回归"
            for bad_argv in (
                ["confirm", str(fake_w15_proj)],
                ["readback", str(fake_w15_proj)],
                ["diagnose", str(fake_w15_proj), "--save"],
                ["judge", str(fake_w15_proj), "--recompute"],
            ):
                err_w15 = StringIO()
                with redirect_stderr(err_w15):
                    rc_w15 = v15.main(bad_argv, registry=reg)
                self.assertNotEqual(rc_w15, 0, f"Expected non-zero rc for {bad_argv}")
                self.assertIn("week14/week15", err_w15.getvalue(), f"Missing guard msg for {bad_argv}")

    def test_05_stair_climber_pack_typed_stages_offline(self) -> None:
        pack = StairClimberPack()
        with tempfile.TemporaryDirectory(prefix="v15_m1a_pack_") as td:
            pdir = Path(td) / "爬楼小车协议测试"
            created = pack.new_project(pdir, source=TEMPLATE_XLSX, need="测试 0 API 协议链路")
            self.assertEqual(created, pdir.resolve())
            manifest = read_project_manifest(pdir)
            self.assertEqual(manifest.domain, "stair_climber")
            self.assertFalse(manifest.inferred)

            # Stage 1: read_spec
            sr = pack.read_spec(pdir)
            self.assertIsInstance(sr, SpecReadResult)
            self.assertEqual(sr.status, "ok")
            self.assertEqual(sr.total_fields, 34)
            self.assertIsNotNone(sr.record_dir)

            # Stage 2: preflight on spec
            pf0 = pack.preflight(pdir)
            self.assertIsInstance(pf0, PreflightResult)
            self.assertEqual(pf0.blocking_count, 0)

            # Stage 3: build_design_prompt (0 API offline preview)
            dp = pack.build_design_prompt(pdir)
            self.assertIsInstance(dp, DesignPromptResult)
            self.assertEqual(dp.status, "ok")
            self.assertEqual(len(dp.request_sha256), 64)

            # Stage 5: build_sysml from golden asym2 design (0 API)
            sb = pack.build_sysml(
                pdir,
                design_path=GOLDEN_ASYM2 / "确认设计.json",
                manifest_path=GOLDEN_ASYM2 / "manifest.json",
                package_name="Asym2ProtocolTest",
                render=False,
            )
            self.assertIsInstance(sb, SysmlBuildResult)
            self.assertEqual(sb.status, "ok", sb.errors)
            self.assertEqual(sb.parse_mode, "SLL")
            self.assertEqual(sb.ir_kind, "stair_climber_v14")
            self.assertTrue(sb.sysml_path.is_file())

            # Stage 4: derive_parameters
            dr = pack.derive_parameters(pdir)
            self.assertIsInstance(dr, DerivationResult)
            self.assertEqual(dr.status, "ok")
            self.assertGreater(dr.derived_fields["attr_path_count"], 20)
            self.assertIn("入模数值参数", dr.derived_fields)

            # Stage 6: build_eids (wired to real eids_adapter in M1b)
            er = pack.build_eids(pdir)
            self.assertIsInstance(er, EidsResult)
            self.assertIn(er.status, ("PASS", "WARN"))
            self.assertEqual(er.error_count, 0)
            self.assertIsNotNone(er.eids_json_path)
            self.assertTrue(er.eids_json_path.is_file())

            # Confirm then Stage 7: assemble_modelica
            conf = v14_workflow.confirm_v14_project(pdir, actor="m1a_test")
            self.assertEqual(conf["status"], "CONFIRMED")
            ma = pack.assemble_modelica(pdir)
            self.assertIsInstance(ma, ModelicaAssembleResult)
            self.assertEqual(ma.status, "PASS", ma.issues)
            self.assertEqual(ma.backend, "V13Planar")
            self.assertTrue(ma.sysml_untouched)
            self.assertIsNotNone(ma.modelica_path)

            # Stage 2 again: preflight post-generate runs full check_v14_sources
            pf1 = pack.preflight(pdir)
            self.assertEqual(pf1.status, "PASS", pf1.issues)
            self.assertEqual(pf1.blocking_count, 0)

            # Stage 8: judge before OMC run returns NOT_RUN cleanly
            jr = pack.judge(pdir)
            self.assertIsInstance(jr, JudgeResult)
            self.assertEqual(jr.status, "NOT_RUN")

    def test_06_v15_cli_domains_doctor_new_and_chat_handoff(self) -> None:
        reg = create_default_registry()
        out_dom = StringIO()
        with redirect_stdout(out_dom):
            rc_dom = v15.main(["domains", "--json"], registry=reg)
        self.assertEqual(rc_dom, 0)
        dom_data = json.loads(out_dom.getvalue())
        self.assertEqual(dom_data["default_domain"], "stair_climber")
        self.assertGreaterEqual(dom_data["count"], 1)

        out_doc = StringIO()
        with redirect_stdout(out_doc):
            rc_doc = v15.main(["doctor", "--json"], registry=reg)
        self.assertEqual(rc_doc, 0, out_doc.getvalue())
        doc_data = json.loads(out_doc.getvalue())
        self.assertEqual(doc_data["status"], "PASS")
        self.assertIn("stair_climber", doc_data["domains"])

        # Test v15_chat domain-selection & handoff wrapper offline
        dummy = _DummySecondPack()
        reg.register(dummy)
        handed: list[tuple[str, str]] = []

        def _capture_handoff(pack: DomainPack, pdir: Path) -> int:
            handed.append((pack.domain_id, pdir.name))
            return 0

        with tempfile.TemporaryDirectory(prefix="v15_m1a_chat_") as td:
            proj_root = Path(td)
            shell = v15_chat.V15ChatShell(
                registry=reg,
                projects_root=proj_root,
                handoff_fn=_capture_handoff,
            )
            keep1, out1 = shell.handle_line("new 无人机联调01 --domain uav_quadrotor")
            self.assertTrue(keep1)
            self.assertIn("uav_quadrotor", out1)
            self.assertEqual(handed[-1], ("uav_quadrotor", "无人机联调01"))
            self.assertTrue((proj_root / "无人机联调01" / "project.json").is_file())

            # Legacy V14 folder without project.json (explicit Chassis marker) -> hands off to stair_climber
            legacy_dir = proj_root / "老爬楼车目录"
            legacy_dir.mkdir()
            (legacy_dir / "model.sysml").write_text("package Legacy { part def Chassis {} }\n", encoding="utf-8")

            # Issue 1 & 2 regression:
            # 1) Landing screen (before selecting a domain) must NOT leak projects from unselected domains
            keep_back, landing_txt = shell.handle_line("b")
            self.assertTrue(keep_back)
            self.assertIn("请先选择领域", landing_txt)
            self.assertNotIn("老爬楼车目录", landing_txt)
            self.assertNotIn("无人机联调01", landing_txt)

            # 2) Selecting a domain by number lists ONLY that domain's projects + guided [n] new project
            domains_order = [d.domain_id for d in reg.list_domains()]
            uav_idx = str(domains_order.index("uav_quadrotor") + 1)
            car_idx = str(domains_order.index("stair_climber") + 1)
            keep_uav, uav_menu = shell.handle_line(uav_idx)
            self.assertTrue(keep_uav)
            self.assertIn("无人机联调01", uav_menu)
            self.assertNotIn("老爬楼车目录", uav_menu)
            self.assertIn("[n]", uav_menu)

            # 3) Guided zero-flag [n] inside selected domain creates project in that domain without --domain
            shell.input_fn = lambda _p: "无人机向导新建02"
            keep_guided, out_guided = shell.handle_line("n")
            self.assertTrue(keep_guided)
            self.assertIn("uav_quadrotor", out_guided)
            self.assertEqual(handed[-1], ("uav_quadrotor", "无人机向导新建02"))

            # 4) Switching to stair_climber domain or all-projects overview (`a`) shows legacy project with 历史回退
            shell.handle_line("b")
            keep_car, car_menu = shell.handle_line(car_idx)
            self.assertTrue(keep_car)
            self.assertIn("老爬楼车目录", car_menu)
            self.assertIn("历史回退", car_menu)
            self.assertNotIn("无人机联调01", car_menu)

            keep_all, all_menu = shell.handle_line("a")
            self.assertTrue(keep_all)
            self.assertIn("无人机联调01", all_menu)
            self.assertIn("老爬楼车目录", all_menu)
            self.assertIn("历史回退", all_menu)

            keep2, out2 = shell.handle_line("use 老爬楼车目录")
            self.assertTrue(keep2)
            self.assertIn("stair_climber", out2)
            self.assertEqual(handed[-1], ("stair_climber", "老爬楼车目录"))

            keep_bad_dom, out_bad_dom = shell.handle_line("new 缺领域项目 --domain")
            self.assertTrue(keep_bad_dom)
            self.assertIn("缺少领域 ID", out_bad_dom)
            self.assertFalse((proj_root / "缺领域项目").exists())

            # Color toggle and cls smoke on V15ChatShell
            self.assertNotIn("\x1b[", shell.render_menu())
            shell_c = v15_chat.V15ChatShell(registry=reg, projects_root=proj_root, handoff_fn=_capture_handoff, color=True)
            self.assertIn("\x1b[", shell_c.render_menu())
            shell.handle_line("b")
            keep_cls, out_cls = shell.handle_line("cls")
            self.assertTrue(keep_cls)
            self.assertIn("请先选择领域", out_cls)

            keep3, _ = shell.handle_line("q")
            self.assertFalse(keep3)

    def test_09_v15_flag_parity_and_cross_cwd_routing(self) -> None:
        """Every value-taking option in v14.py routed commands must be recognized by v15._FLAGS_WITH_VALUE."""
        p14 = v14.build_parser()
        sub14 = p14._subparsers._group_actions[0].choices  # type: ignore[union-attr]
        missing: dict[str, list[str]] = {}
        for cmd, sp in sorted(sub14.items()):
            if cmd not in v15.PROJECT_ROUTED_COMMANDS:
                continue
            for act in sp._actions:
                if not act.option_strings:
                    continue
                if not isinstance(act, (argparse._StoreConstAction, argparse._HelpAction, argparse._VersionAction)):
                    for opt in act.option_strings:
                        if opt not in v15._FLAGS_WITH_VALUE:
                            missing.setdefault(cmd, []).append(opt)
        self.assertEqual(missing, {}, f"v15._FLAGS_WITH_VALUE 遗漏带值标志：{missing}")
        self.assertEqual(
            v15._extract_positional_project_arg(["--simulate-timeout", "900", "MyProj"]),
            "MyProj",
        )

        # Cross-CWD invocation from parent directory D:\mbse works cleanly
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", "-B", str(WEEK16_DIR / "v15.py"), "domains", "--json"],
            cwd=str(WEEK16_DIR.parent),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["default_domain"], "stair_climber")

    def test_10_stair_climber_pack_real_projects_judge_and_diagnose(self) -> None:
        """Verify StairClimberPack.judge() and diagnose() return populated typed fields on real planar & multibody projects."""
        pack = StairClimberPack()
        asym2_dir = WEEK16_DIR / "projects" / "Asym2_S2A0中文回归"
        if (asym2_dir / "judge.json").is_file():
            jr_p = pack.judge(asym2_dir, recompute=False)
            self.assertEqual(jr_p.status, "PASS")
            self.assertEqual(jr_p.task_conclusion, "完成")
            self.assertAlmostEqual(jr_p.metrics_by_key["ascent_time_s"], 44.04, delta=0.05)
            self.assertAlmostEqual(jr_p.metrics_by_key["descent_time_s"], 66.27, delta=0.05)

            dr_p = pack.diagnose(asym2_dir, save=False)
            self.assertEqual(dr_p.status, "ok")
            self.assertEqual(dr_p.backend, "V13Planar")
            self.assertEqual(dr_p.root_cause_code, "PASS_COMPLETE")
            self.assertTrue(dr_p.read_only_verified)

        fw_dir = WEEK16_DIR / "projects" / "四轮极简_S2A实机验收"
        if (fw_dir / "judge.json").is_file():
            jr_m = pack.judge(fw_dir, recompute=False)
            self.assertEqual(jr_m.status, "PASS")
            self.assertEqual(jr_m.task_conclusion, "完成")
            self.assertIn("ascent_time_s", jr_m.metrics_by_key)

            dr_m = pack.diagnose(fw_dir, save=False)
            self.assertEqual(dr_m.status, "ok")
            self.assertEqual(dr_m.backend, "V13MultiBody")
            self.assertEqual(dr_m.root_cause_code, "PASS_COMPLETE")
            self.assertTrue(dr_m.read_only_verified)

    @unittest.skipUnless(os.name == "nt", "PowerShell v15.ps1 wrapper test is Windows-only")
    def test_07_v15_ps1_utf8_smoke(self) -> None:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(WEEK16_DIR / "v15.ps1"), "domains", "--json"],
            cwd=str(WEEK16_DIR),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["default_domain"], "stair_climber")

    def test_08_architecture_import_isolation_invariants(self) -> None:
        """Enforce zero ``import week15`` across week16/ and zero ``import v14_`` inside mbse_core/, packs/protocol.py, v15.py & v15_chat.py."""
        w15_imports: list[str] = []
        core_v14_imports: list[str] = []

        for py_file in sorted(WEEK16_DIR.rglob("*.py")):
            if any(part in ("ids", "results", "projects", "__pycache__") for part in py_file.parts):
                continue
            tree = ast.parse(py_file.read_text(encoding="utf-8-sig"), filename=str(py_file))
            rel = str(py_file.relative_to(WEEK16_DIR)).replace("\\", "/")
            is_core = rel.startswith("mbse_core/") or rel in ("packs/protocol.py", "v15.py", "v15_chat.py")
            for node in ast.walk(tree):
                names: list[str] = []
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    names = [node.module]
                for mod in names:
                    if mod == "week15" or mod.startswith("week15.") or mod == "week14" or mod.startswith("week14."):
                        w15_imports.append(f"{rel}:{node.lineno} -> {mod}")
                    if is_core and (mod == "v14" or mod.startswith("v14_")):
                        core_v14_imports.append(f"{rel}:{node.lineno} -> {mod}")

        self.assertEqual(w15_imports, [], f"检测到违规导入 week14/week15：{w15_imports}")
        self.assertEqual(
            core_v14_imports,
            [],
            f"mbse_core/、packs/protocol.py、v15.py 或 v15_chat.py 禁止导入 v14_*：{core_v14_imports}",
        )

        # Verify packs/stair_climber/pack.py has zero reverse circular import of v15
        pack_ast = ast.parse((WEEK16_DIR / "packs" / "stair_climber" / "pack.py").read_text(encoding="utf-8-sig"))
        pack_v15_imports: list[str] = []
        for node in ast.walk(pack_ast):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "v15" or alias.name.startswith("v15."):
                        pack_v15_imports.append(alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module == "v15" or node.module.startswith("v15."):
                    pack_v15_imports.append(node.module)
        self.assertEqual(pack_v15_imports, [], f"packs/stair_climber/pack.py 禁止反向导入 v15：{pack_v15_imports}")


if __name__ == "__main__":
    unittest.main()
