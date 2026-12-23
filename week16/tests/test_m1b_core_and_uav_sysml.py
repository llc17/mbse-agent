"""M1b Offline Unit Tests: Independent render chain, multi-port SysML engine, conjugated ports,
mixed warmup, UAV BDD+IBD ELK 0.12.2 5-item geometric hard checks, lightweight eIDS + clean-room
SQLite export, stair_climber 9-stage pack compliance, and architecture isolation guards.

100% offline, zero API cost, standard sandbox only (no OMC needed).
"""

from __future__ import annotations

import ast
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import xml.etree.ElementTree as ET

WEEK16_DIR = Path(__file__).resolve().parent.parent
if str(WEEK16_DIR) not in sys.path:
    sys.path.insert(0, str(WEEK16_DIR))

import v15  # noqa: E402
import v15_chat  # noqa: E402
from mbse_core.eids import (  # noqa: E402
    EIDS_AUTHORITY,
    EIDS_SCHEMA_VERSION,
    STANDARD_TABLES,
    STANDARD_VIEWS,
    EidsValidationFinding,
    EidsView,
    check_eids_view,
    export_eids_sqlite,
    project_generic_ir_to_eids,
)
from mbse_core.render import (  # noqa: E402
    ATTR_END_LINE,
    ATTR_NODE_ID,
    ATTR_START_LINE,
    ATTR_SYSML_ID,
    ATTR_VIEW,
    CLICKABLE_CLASS,
    GridParamRow,
    GridRequirementRow,
    GridViewData,
    ViewSubsetBundle,
    build_layout_report,
    export_drawio,
    find_node_executable,
    layout_fingerprint,
    layout_views,
    render_html_preview,
    render_view_svg,
)
from mbse_core.sysml import (  # noqa: E402
    GenericPatchEdit,
    build_generic_bdd_ibd_views,
    ensure_parser_warmed,
    extract_generic_ir,
    infer_interface_category,
    infer_port_category,
    is_parser_warmed,
    parse_sysml,
    patch_generic_scalars,
    start_async_warmup,
    validate_generic_ir,
    wait_for_warmup_if_running,
    warmup_parser,
)
from mbse_core.sysml import parser as sysml_parser_mod  # noqa: E402
from packs.bootstrap import create_default_registry  # noqa: E402
from packs.stair_climber.pack import StairClimberPack  # noqa: E402
from tests.pack_compliance import PackComplianceScenario, run_pack_compliance_suite  # noqa: E402
from v14_core import v14_workflow  # noqa: E402

SAMPLE_UAV_FULL = WEEK16_DIR / "m0_probe" / "sample_uav_full.sysml"
SAMPLE_UAV_3X = WEEK16_DIR / "m0_probe" / "sample_uav_full_3x_stress.sysml"
GOLDEN_ASYM2 = WEEK16_DIR / "tests" / "fixtures" / "golden_designs" / "asym2_planar"
GOLDEN_ASYM2_SYSML = WEEK16_DIR / "outputs" / "m1-golden" / "asym2_planar" / "model.sysml"
TEMPLATE_XLSX = WEEK16_DIR / "outputs" / "正式规格表" / "爬楼小车规格表-V2.xlsx"
REAL_ASYM2_PROJECT = WEEK16_DIR / "projects" / "Asym2_S2A0中文回归"

CONJUGATED_OK_SYSML = """package ConjugatedPortOk {
    doc /* 标准 ~ 共轭端口正向样板 */
    private import ScalarValues::*;

    package Library {
        item def DCBusPower {
            attribute voltageV : Real;
            attribute currentA : Real;
        }
        port def PowerOutPort {
            out item pwr : DCBusPower;
        }
        interface def PowerBusInterface {
            end supplier : PowerOutPort;
            end consumer : ~PowerOutPort;
        }
        part def BatteryPack {
            attribute cells : Integer = 4;
            port pwrOut : PowerOutPort;
        }
        part def EscUnit {
            attribute contCurrentMaxA : Real = 20.0;
            port pwrIn : ~PowerOutPort;
        }
    }

    package Vehicle {
        private import Library::*;
        part def ConjQuad {
            part <U1> bat : BatteryPack {
                :>> cells = 4;
            }
            part <U2> esc : EscUnit {
                :>> contCurrentMaxA = 20.0;
            }
            interface <IF1> batToEsc : PowerBusInterface connect bat.pwrOut to esc.pwrIn;
            flow <FL1> of DCBusPower from bat.pwrOut.pwr to esc.pwrIn.pwr;
        }
    }
}
"""

CONJUGATED_BAD_OUT_OUT_SYSML = """package ConjugatedPortBad {
    private import ScalarValues::*;

    package Library {
        item def DCBusPower { attribute voltageV : Real; }
        port def PowerOutPort { out item pwr : DCBusPower; }
        port def PowerInPort { in item pwr : DCBusPower; }
        interface def PowerBusInterface {
            end a : PowerOutPort;
            end b : PowerOutPort;
        }
        part def BatteryPack { port pwrOut : PowerOutPort; }
        part def BadLoad { port badOut : ~PowerInPort; }
    }

    package Vehicle {
        private import Library::*;
        part def BadQuad {
            part <U1> bat : BatteryPack;
            part <U2> load : BadLoad;
            interface <IF1> clash : PowerBusInterface connect bat.pwrOut to load.badOut;
        }
    }
}
"""

ISOLATED_FLOW_SYSML = """package IsolatedFlowDemo {
    private import ScalarValues::*;

    package Library {
        item def DCBusPower { attribute voltageV : Real; }
        item def TelemetryData { attribute baudRate : Integer; }
        port def PowerOutPort { out item pwr : DCBusPower; }
        port def PowerInPort { in item pwr : DCBusPower; }
        port def DataOutPort { out item msg : TelemetryData; }
        port def DataInPort { in item msg : TelemetryData; }
        interface def PowerBusInterface { end s : PowerOutPort; end c : PowerInPort; }
        part def SourceUnit {
            port pwrOut : PowerOutPort;
            port txOut : DataOutPort;
        }
        part def SinkUnit {
            port pwrIn : PowerInPort;
            port rxIn : DataInPort;
        }
    }

    package Vehicle {
        private import Library::*;
        part def MiniSys {
            part <U1> src : SourceUnit;
            part <U2> dst : SinkUnit;
            interface <IF1> pwrLink : PowerBusInterface connect src.pwrOut to dst.pwrIn;
            flow <FL1> of DCBusPower from src.pwrOut.pwr to dst.pwrIn.pwr;
            flow <FL2> of TelemetryData from src.txOut.msg to dst.rxIn.msg;
        }
    }
}
"""


class TestM1bCoreAndUavSysml(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.warmup_elapsed_s = warmup_parser()

    def test_01_stair_climber_pack_compliance_and_eids_cli(self) -> None:
        pack = StairClimberPack()
        scenario = PackComplianceScenario(
            pack=pack,
            project_name="爬楼小车M1b合规",
            new_project_kwargs={"source": TEMPLATE_XLSX, "need": "M1b 强类型 9 项合规验证"},
            build_sysml_kwargs={
                "design_path": GOLDEN_ASYM2 / "确认设计.json",
                "manifest_path": GOLDEN_ASYM2 / "manifest.json",
                "package_name": "Asym2M1bCompliance",
                "render": False,
            },
            before_assemble_hook=lambda pdir: v14_workflow.confirm_v14_project(pdir, actor="m1b_compliance"),
            judged_project_dir=REAL_ASYM2_PROJECT if (REAL_ASYM2_PROJECT / "judge.json").is_file() else None,
        )
        summary = run_pack_compliance_suite(self, scenario)
        self.assertEqual(summary["domain_id"], "stair_climber")
        self.assertEqual(summary["build_eids"]["error_count"], 0)
        self.assertEqual(summary["eids_sqlite"]["table_count"], 12)
        self.assertEqual(summary["eids_sqlite"]["view_count"], 3)

        # CLI eids-check & export-eids-db smoke on a fresh temporary project
        reg = create_default_registry()
        with tempfile.TemporaryDirectory(prefix="v15_m1b_cli_") as td:
            pdir = Path(td) / "cli_proj"
            pack.new_project(pdir, source=TEMPLATE_XLSX, need="CLI eIDS 冒烟")
            sb = pack.build_sysml(
                pdir,
                design_path=GOLDEN_ASYM2 / "确认设计.json",
                manifest_path=GOLDEN_ASYM2 / "manifest.json",
                package_name="CliEidsSmoke",
                render=False,
            )
            self.assertEqual(sb.status, "ok")

            # 1) eids-check --no-write --json (does not create eids_view.json)
            buf_ro = StringIO()
            with redirect_stdout(buf_ro):
                rc_ro = v15.main(["eids-check", str(pdir), "--no-write", "--json"], registry=reg)
            self.assertEqual(rc_ro, 0, buf_ro.getvalue())
            data_ro = json.loads(buf_ro.getvalue())
            self.assertIn(data_ro["status"], ("PASS", "WARN"))
            self.assertEqual(data_ro["error_count"], 0)
            self.assertIsNone(data_ro["eids_json_path"])
            self.assertFalse((pdir / "eids_view.json").exists())

            # 2) eids-check --json (writes eids_view.json)
            buf_w = StringIO()
            with redirect_stdout(buf_w):
                rc_w = v15.main(["eids-check", str(pdir), "--json"], registry=reg)
            self.assertEqual(rc_w, 0, buf_w.getvalue())
            self.assertTrue((pdir / "eids_view.json").is_file())

            # 3) export-eids-db --out <path> --json
            db_path = Path(td) / "cli_out.sqlite"
            buf_db = StringIO()
            with redirect_stdout(buf_db):
                rc_db = v15.main(["export-eids-db", str(pdir), "--out", str(db_path), "--json"], registry=reg)
            self.assertEqual(rc_db, 0, buf_db.getvalue())
            db_payload = json.loads(buf_db.getvalue())
            self.assertEqual(db_payload["export"]["table_count"], 12)
            self.assertEqual(db_payload["export"]["view_count"], 3)
            self.assertTrue(db_payload["export"]["foreign_keys_ok"])
            self.assertTrue(db_path.is_file())

            # 4) Direct pack.dispatch_cli("eids-check") matches STAIR_CLIMBER_COMMANDS parity
            buf_direct = StringIO()
            with redirect_stdout(buf_direct):
                rc_direct = pack.dispatch_cli("eids-check", [str(pdir), "--no-write", "--json"])
            self.assertEqual(rc_direct, 0, buf_direct.getvalue())
            self.assertEqual(json.loads(buf_direct.getvalue())["error_count"], 0)

            # 5) Read-only guard: eids-check without --no-write targeting week15 must be blocked
            fake_w15 = WEEK16_DIR.parent / "week15" / "projects" / "Asym2_S2A0中文回归"
            err_w15 = StringIO()
            with redirect_stderr(err_w15):
                rc_w15 = v15.main(["eids-check", str(fake_w15)], registry=reg)
            self.assertNotEqual(rc_w15, 0)
            self.assertIn("week14/week15", err_w15.getvalue())

        # 6) Real judged project (Asym2_S2A0中文回归): judge.json overlay PASS + spec_audit field_name user origin
        if (REAL_ASYM2_PROJECT / "judge.json").is_file() and (REAL_ASYM2_PROJECT / "spec_audit.json").is_file():
            er_real = pack.build_eids(REAL_ASYM2_PROJECT, write_json=False)
            self.assertEqual(er_real.status, "PASS", er_real.details)
            eids_real = EidsView.from_dict(er_real.details["eids_view"])
            self.assertEqual(len(eids_real.requirements), 4)
            for req in eids_real.requirements:
                self.assertEqual(req.verify_status, "PASS", f"{req.req_id} should be PASS from judge.json")
                self.assertTrue(bool(req.measured_value), f"{req.req_id} missing measured_value")
            step_cnt = [v for v in eids_real.values if v.unit_id == "environment" and v.field_key == "stepCount"]
            self.assertEqual(len(step_cnt), 1)
            self.assertEqual(step_cnt[0].value_origin, "user")
            self.assertIn("spec_audit:", step_cnt[0].origin_ref)

    def test_02_uav_samples_lossless_extraction_and_patcher(self) -> None:
        # 1) sample_uav_full.sysml: 8 part usages (7 units + 1 system usage), 14 ports, 7 interfaces, 6 flows, 113 value_spans
        src_full = SAMPLE_UAV_FULL.read_text(encoding="utf-8")
        pr_full = parse_sysml(src_full)
        ir_full = extract_generic_ir(pr_full)
        self.assertEqual(pr_full.mode, "SLL")
        self.assertFalse(ir_full.readonly_non_subset)
        self.assertEqual(len(ir_full.units), 7)
        self.assertEqual(ir_full.part_usage_count, 8)
        self.assertEqual(ir_full.port_decl_count, 14)
        self.assertEqual(sum(len(u.ports) for u in ir_full.units), 14)
        self.assertEqual(len(ir_full.interfaces), 7)
        self.assertEqual(len(ir_full.flows), 6)
        self.assertEqual(len(ir_full.requirements), 5)
        self.assertEqual(len(ir_full.verifications), 1)
        self.assertEqual(ir_full.feature_value_total, 113)
        self.assertEqual(ir_full.feature_value_extracted, 113)

        vr_full = validate_generic_ir(ir_full)
        self.assertTrue(vr_full.ok, vr_full.errors)
        self.assertEqual(vr_full.warnings, [], vr_full.warnings)

        # Verify BOM dry+battery mass summed by equivalent_count equals M0-a no-payload mass 1.395 kg (zero double-counting)
        bom_mass_kg = sum(
            float((u.attrs["dryMassKg"] if "dryMassKg" in u.attrs else u.attrs["massKg"]).value) * u.equivalent_count
            for u in ir_full.units
        )
        self.assertAlmostEqual(bom_mass_kg, 1.395, places=6)

        # Verify all 5 metadata annotation kinds extracted cleanly (@BackendHint, @Origin, @Locked, @Equivalent, @JudgeBinding)
        self.assertEqual(ir_full.backend_hint, "V15MultirotorOMC")
        af_dry = ir_full.find_scalar("airframe.dryMassKg")
        self.assertIsNotNone(af_dry)
        assert af_dry is not None
        self.assertAlmostEqual(af_dry.value, 0.390, places=6)
        self.assertEqual(af_dry.origin_level, "derived")
        self.assertEqual(af_dry.origin_ref, "holybro_s500_v2_arf_minus_propulsion")
        bat_mass = ir_full.find_scalar("battery.massKg")
        self.assertIsNotNone(bat_mass)
        assert bat_mass is not None
        self.assertEqual(bat_mass.origin_level, "L1")
        self.assertEqual(bat_mass.origin_ref, "gens_ace_4s_5000")
        bat_vcut = ir_full.find_scalar("battery.vCutoffCellV")
        self.assertIsNotNone(bat_vcut)
        assert bat_vcut is not None
        self.assertFalse(bat_vcut.is_default)
        self.assertAlmostEqual(bat_vcut.value, 3.50, places=6)
        self.assertEqual(bat_vcut.origin_level, "L0")
        bat_cap = ir_full.find_scalar("battery.capacityAh")
        self.assertIsNotNone(bat_cap)
        assert bat_cap is not None
        self.assertTrue(bat_cap.locked)
        self.assertEqual(bat_cap.lock_source, "user")
        esc_u = ir_full.unit_map()["escGroup"]
        self.assertEqual(esc_u.equivalent_count, 4)
        self.assertEqual(esc_u.equivalent_members, ["ESC1..4"])
        self.assertEqual(ir_full.requirements[0].judge_metric_key, "propulsion.twr")
        self.assertTrue(ir_full.requirements[0].auto_verifiable)

        # 2) sample_uav_full_3x_stress.sysml: 26 part usages (25 units + 1), 43 port decls, 39 interfaces, 32 flows, 225 value_spans
        src_3x = SAMPLE_UAV_3X.read_text(encoding="utf-8")
        pr_3x = parse_sysml(src_3x)
        ir_3x = extract_generic_ir(pr_3x)
        self.assertEqual(pr_3x.mode, "SLL")
        self.assertFalse(ir_3x.readonly_non_subset)
        self.assertEqual(len(ir_3x.units), 25)
        self.assertEqual(ir_3x.part_usage_count, 26)
        self.assertEqual(ir_3x.port_decl_count, 43)
        self.assertEqual(len(ir_3x.interfaces), 39)
        self.assertEqual(len(ir_3x.flows), 32)
        self.assertEqual(len(ir_3x.requirements), 6)
        self.assertEqual(ir_3x.feature_value_total, 225)
        self.assertEqual(ir_3x.feature_value_extracted, 225)

        # Verify 3x stress model eliminates Mission.payloadMassKg + gimbal.massKg +1.20 kg double counting
        stress_bom_mass = sum(
            float((u.attrs["dryMassKg"] if "dryMassKg" in u.attrs else u.attrs["massKg"]).value) * u.equivalent_count
            for u in ir_3x.units
        )
        stress_mission_payload = float(ir_3x.find_scalar("Mission.payloadMassKg").value)  # type: ignore[union-attr]
        self.assertAlmostEqual(stress_mission_payload, 0.0, places=6)
        self.assertAlmostEqual(float(ir_3x.find_scalar("gimbal.massKg").value), 1.200, places=6)  # type: ignore[union-attr]
        self.assertAlmostEqual(stress_bom_mass + stress_mission_payload, 5.565, places=6)
        self.assertLessEqual(stress_bom_mass + stress_mission_payload, 6.50)

        vr_3x = validate_generic_ir(ir_3x)
        self.assertTrue(vr_3x.ok, vr_3x.errors)

        # 3) Surgical patcher: editing @Origin(L1) downgrades provenance to user/patched (anti-pollution), reparses SLL & validates
        res_ok = patch_generic_scalars(src_full, [GenericPatchEdit("battery.massKg", 0.515)])
        self.assertEqual(res_ok.status, "ok", res_ok.errors)
        self.assertEqual(res_ok.parse_mode, "SLL")
        assert res_ok.patched_source is not None and res_ok.ir is not None and res_ok.validation is not None
        self.assertTrue(res_ok.validation.ok)
        self.assertNotIn("gens_ace_4s_5000", res_ok.patched_source)
        self.assertIn('@Origin { level = "L1"; refId = "air2216ii_920kv"; }', res_ok.patched_source)
        patched_bm = res_ok.ir.find_scalar("battery.massKg")
        assert patched_bm is not None
        self.assertAlmostEqual(patched_bm.value, 0.515, places=6)
        self.assertEqual(patched_bm.origin_level, "user")
        self.assertEqual(patched_bm.origin_ref, "patched")
        self.assertEqual(len(res_ok.provenance_changes), 1)
        self.assertEqual(res_ok.provenance_changes[0]["previous_origin_level"], "L1")
        self.assertEqual(res_ok.provenance_changes[0]["new_origin_level"], "user")

        # 3b) Batch patch + tiny float (1e-7 must NOT truncate to 0.0) + unlocked @Locked provenance downgrade
        res_batch = patch_generic_scalars(
            src_full,
            [
                GenericPatchEdit("airframe.cdAreaM2", 1e-7),
                GenericPatchEdit("airframe.dryMassKg", 0.405),
                GenericPatchEdit("airframe.wheelbaseM", 0.500),
            ],
            unlock_confirmed=True,
        )
        self.assertEqual(res_batch.status, "ok", res_batch.errors)
        self.assertEqual(res_batch.parse_mode, "SLL")
        assert res_batch.ir is not None and res_batch.patched_source is not None and res_batch.validation is not None
        self.assertTrue(res_batch.validation.ok)
        cd_patched = res_batch.ir.find_scalar("airframe.cdAreaM2")
        wb_patched = res_batch.ir.find_scalar("airframe.wheelbaseM")
        assert cd_patched is not None and wb_patched is not None
        self.assertAlmostEqual(float(cd_patched.value), 1e-7, delta=1e-12)
        self.assertNotEqual(cd_patched.raw_expr, "0.0")
        self.assertEqual(cd_patched.origin_level, "user")
        self.assertEqual(cd_patched.origin_ref, "patched")
        self.assertAlmostEqual(float(wb_patched.value), 0.500, places=6)
        self.assertEqual(wb_patched.origin_level, "user")
        self.assertEqual(wb_patched.origin_ref, "patched")
        self.assertEqual(len(res_batch.provenance_changes), 3)

        # 4) Surgical patcher: @Locked scalar blocked without unlock_confirmed, succeeds with unlock_confirmed=True
        res_locked = patch_generic_scalars(src_full, {"battery.capacityAh": 6.0}, unlock_confirmed=False)
        self.assertEqual(res_locked.status, "locked_confirmation_required")
        self.assertEqual(len(res_locked.locked_items), 1)
        self.assertEqual(res_locked.locked_items[0]["path"], "battery.capacityAh")
        self.assertIsNone(res_locked.patched_source)

        res_unlocked = patch_generic_scalars(src_full, {"battery.capacityAh": 6.0}, unlock_confirmed=True)
        self.assertEqual(res_unlocked.status, "ok", res_unlocked.errors)
        self.assertEqual(res_unlocked.parse_mode, "SLL")
        assert res_unlocked.ir is not None
        cap_after = res_unlocked.ir.find_scalar("battery.capacityAh")
        assert cap_after is not None
        self.assertAlmostEqual(cap_after.value, 6.0, places=6)
        self.assertEqual(cap_after.origin_level, "user")
        self.assertEqual(cap_after.origin_ref, "patched")
        self.assertTrue(res_unlocked.applied[0]["unlocked"])

        # 5) Anti-injection guard: reject statement injection & non-finite / invalid scalar literals
        for bad_val in ("0.9; attribute injected : Real = 1.0", "NaN", "not_a_num", "0.9\n:>> x = 1.0"):
            res_inj = patch_generic_scalars(src_full, {"airframe.dryMassKg": bad_val})
            self.assertEqual(res_inj.status, "error", f"Should reject injected value {bad_val!r}")
            self.assertIsNone(res_inj.patched_source)

    def test_03_conjugated_port_ast_flip_and_direction_validation(self) -> None:
        pr = parse_sysml(CONJUGATED_OK_SYSML)
        self.assertEqual(pr.mode, "SLL")
        ir = extract_generic_ir(pr)
        self.assertFalse(ir.readonly_non_subset)
        esc = ir.unit_map()["esc"]
        pwr_in = esc.port_by_name("pwrIn")
        self.assertIsNotNone(pwr_in)
        assert pwr_in is not None
        self.assertTrue(pwr_in.conjugated)
        self.assertEqual(pwr_in.port_def_name, "PowerOutPort")
        self.assertEqual(pwr_in.effective_direction, "in")
        self.assertEqual(pwr_in.effective_features[0].direction, "in")
        self.assertEqual(pwr_in.effective_features[0].item_type, "DCBusPower")

        # InterfaceDef conjugated end also recorded
        idef = ir.interface_defs["PowerBusInterface"]
        self.assertFalse(idef.ends[0].conjugated)
        self.assertTrue(idef.ends[1].conjugated)

        vr_ok = validate_generic_ir(ir)
        self.assertTrue(vr_ok.ok, vr_ok.errors)

        # Conjugated out -> out collision (~PowerInPort flips to out!) must be caught as SYSML-03
        ir_bad = extract_generic_ir(CONJUGATED_BAD_OUT_OUT_SYSML)
        bad_port = ir_bad.unit_map()["load"].port_by_name("badOut")
        self.assertIsNotNone(bad_port)
        assert bad_port is not None
        self.assertTrue(bad_port.conjugated)
        self.assertEqual(bad_port.effective_direction, "out")
        vr_bad = validate_generic_ir(ir_bad)
        self.assertFalse(vr_bad.ok)
        self.assertTrue(any(e.code == "SYSML-03" for e in vr_bad.errors), vr_bad.errors)

    def test_04_mixed_warmup_sll_hit_and_async_warmup(self) -> None:
        self.assertTrue(is_parser_warmed())
        self.assertGreater(ensure_parser_warmed(announce=False), 0.0)
        # Idempotent async warmup returns None when already warmed
        self.assertIsNone(start_async_warmup())

        # First parse after mixed warmup hits SLL on BOTH stair-climber golden AND UAV full
        uav_res = parse_sysml(SAMPLE_UAV_FULL.read_text(encoding="utf-8"))
        self.assertEqual(uav_res.mode, "SLL")

        if GOLDEN_ASYM2_SYSML.is_file():
            car_src = GOLDEN_ASYM2_SYSML.read_text(encoding="utf-8-sig")
        else:
            from v14_sysml.builder import build_from_design

            b_res = build_from_design(
                json.loads((GOLDEN_ASYM2 / "确认设计.json").read_text(encoding="utf-8-sig")),
                json.loads((GOLDEN_ASYM2 / "manifest.json").read_text(encoding="utf-8-sig")),
                package_name="Asym2WarmupCheck",
            )
            assert b_res.sysml_text is not None
            car_src = b_res.sysml_text

        car_res = parse_sysml(car_src)
        self.assertEqual(car_res.mode, "SLL")
        print(
            f"\n[M1b Warmup Telemetry] mixed_warmup={self.warmup_elapsed_s:.2f}s | "
            f"uav_full={uav_res.elapsed_s*1000:.1f}ms ({uav_res.mode}) | "
            f"stair_climber={car_res.elapsed_s*1000:.1f}ms ({car_res.mode})"
        )

        # v15_chat with auto_warmup=False does not spawn a warmup thread
        shell = v15_chat.V15ChatShell(auto_warmup=False)
        self.assertIsNone(shell.warmup_thread)

        # Isolated-state test: wait_timeout raises TimeoutError WITHOUT triggering a duplicate warmup,
        # and V15ChatShell handoff barrier blocks until background warmup thread completes.
        release_evt = threading.Event()
        started_evt = threading.Event()
        call_count = 0

        def _fake_slow_warmup() -> float:
            nonlocal call_count
            call_count += 1
            started_evt.set()
            release_evt.wait(timeout=5.0)
            with sysml_parser_mod._WARMUP_STATE_LOCK:
                sysml_parser_mod._WARMUP_DONE = True
                sysml_parser_mod._WARMUP_ELAPSED_S = 0.25
                sysml_parser_mod._WARMUP_ERROR = None
            return 0.25

        orig_done = sysml_parser_mod._WARMUP_DONE
        orig_elapsed = sysml_parser_mod._WARMUP_ELAPSED_S
        orig_thread = sysml_parser_mod._WARMUP_THREAD
        orig_error = sysml_parser_mod._WARMUP_ERROR
        try:
            with sysml_parser_mod._WARMUP_STATE_LOCK:
                sysml_parser_mod._WARMUP_DONE = False
                sysml_parser_mod._WARMUP_ELAPSED_S = None
                sysml_parser_mod._WARMUP_THREAD = None
                sysml_parser_mod._WARMUP_ERROR = None
            with mock.patch.object(sysml_parser_mod, "warmup_parser", side_effect=_fake_slow_warmup):
                t_bg = start_async_warmup()
                self.assertIsNotNone(t_bg)
                assert t_bg is not None
                self.assertTrue(started_evt.wait(timeout=2.0))
                # Timeout must raise TimeoutError and NOT invoke warmup_parser() a second time
                with self.assertRaises(TimeoutError):
                    ensure_parser_warmed(announce=False, wait_timeout=0.05)
                self.assertEqual(call_count, 1)
                with self.assertRaises(TimeoutError):
                    wait_for_warmup_if_running(announce=False, wait_timeout=0.05)
                self.assertEqual(call_count, 1)

                # V15ChatShell handoff barrier must wait for background warmup thread to finish
                handoff_saw_alive: list[bool] = []

                def _release_soon() -> None:
                    time.sleep(0.12)
                    release_evt.set()

                rel_t = threading.Thread(target=_release_soon, daemon=True)
                rel_t.start()
                with tempfile.TemporaryDirectory(prefix="v15_barrier_") as td:
                    pdir = Path(td) / "legacy_car"
                    pdir.mkdir()
                    (pdir / "model.sysml").write_text("package Demo { part def Chassis {} }\n", encoding="utf-8")
                    chat_shell = v15_chat.V15ChatShell(
                        projects_root=Path(td),
                        auto_warmup=True,
                        handoff_fn=lambda _pack, _p: (handoff_saw_alive.append(t_bg.is_alive()), 0)[1],
                    )
                    rc, _banner = chat_shell.handoff_project(pdir)
                    self.assertEqual(rc, 0)
                    self.assertEqual(handoff_saw_alive, [False])
                    self.assertEqual(call_count, 1)
                rel_t.join(timeout=2.0)
                t_bg.join(timeout=2.0)
        finally:
            release_evt.set()
            with sysml_parser_mod._WARMUP_STATE_LOCK:
                sysml_parser_mod._WARMUP_DONE = orig_done
                sysml_parser_mod._WARMUP_ELAPSED_S = orig_elapsed
                sysml_parser_mod._WARMUP_THREAD = orig_thread
                sysml_parser_mod._WARMUP_ERROR = orig_error

        # Real fresh subprocess verification of async warmup + wait_timeout=0.02 (0 duplicate warmup)
        sub_code = (
            "import sys, time\n"
            f"sys.path.insert(0, {str(WEEK16_DIR)!r})\n"
            "from mbse_core.sysml import parser as p\n"
            "t = p.start_async_warmup()\n"
            "assert t is not None\n"
            "timed_out = False\n"
            "try:\n"
            "    p.ensure_parser_warmed(announce=False, wait_timeout=0.02)\n"
            "except TimeoutError:\n"
            "    timed_out = True\n"
            "assert timed_out, 'expected TimeoutError in fresh cold subprocess'\n"
            "assert t.is_alive(), 'background thread should still be running'\n"
            "print('SUBPROC_TIMEOUT_OK')\n"
        )
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", "-B", "-c", sub_code],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("SUBPROC_TIMEOUT_OK", proc.stdout)

    def test_05_uav_bdd_ibd_elk_five_hard_checks_and_preview_exports(self) -> None:
        # Verify find_node_executable prefers PATH before hardcoded fallback
        with mock.patch("shutil.which", return_value=r"C:\custom\node.exe"):
            self.assertEqual(find_node_executable(), r"C:\custom\node.exe")

        # 1) sample_uav_full.sysml (7 units, 14 ports, 7 interfaces folded with 6 flows)
        src_full = SAMPLE_UAV_FULL.read_text(encoding="utf-8")
        ir_full = extract_generic_ir(src_full)
        bundle_full = build_generic_bdd_ibd_views(ir_full)
        pos_full = layout_views(bundle_full)
        rep_full = build_layout_report(ir_full.package_name, pos_full)

        self.assertEqual(rep_full["elkjs_version"], "0.12.2")
        self.assertTrue(rep_full["all_views_passed"], json.dumps(rep_full, ensure_ascii=False, indent=2))
        for vn in ("GeneralView", "InterconnectionView"):
            vrep = rep_full["views"][vn]
            self.assertTrue(vrep["all_passed"], f"{vn} failed: {vrep}")
            for chk in ("no_node_overlap", "ports_on_border", "edges_orthogonal", "edges_no_node_crossing", "text_no_overflow"):
                self.assertTrue(vrep["checks"][chk]["passed"], f"{vn}.{chk}: {vrep['checks'][chk]['violations']}")

        # Deterministic layout reproducibility
        pos_full_2 = layout_views(bundle_full)
        self.assertEqual(layout_fingerprint(pos_full), layout_fingerprint(pos_full_2))

        # IBD deterministic visual aggregation: 7 interface edges (6 flows folded, 0 parallel duplicate edges)
        ibd_edges = pos_full["InterconnectionView"].edges
        self.assertEqual(len(ibd_edges), 7)
        folded_labels = [e.spec.label for e in ibd_edges if e.spec]
        self.assertTrue(any("DCBusPower →" in lbl for lbl in folded_labels), folded_labels)
        self.assertTrue(any("PwmSignal →" in lbl for lbl in folded_labels), folded_labels)
        self.assertTrue(any("RotorForce →" in lbl for lbl in folded_labels), folded_labels)
        # IF6 (motorToProp) has no flow -> keeps clean interface label
        self.assertTrue(any("IF6" in lbl and "MechMount" in lbl for lbl in folded_labels), folded_labels)

        # Isolated flow renders as separate dashed flow_isolated edge
        ir_iso = extract_generic_ir(ISOLATED_FLOW_SYSML)
        b_iso = build_generic_bdd_ibd_views(ir_iso)
        iso_edges = b_iso.views["InterconnectionView"].edges
        self.assertEqual(len(iso_edges), 2)
        self.assertEqual({e.kind for e in iso_edges}, {"power_bus", "flow_isolated"})

        # Render SVG / DrawIO / offline HTML and verify studio.js DOM/JSON contract
        svg_bdd = render_view_svg(pos_full["GeneralView"])
        svg_ibd = render_view_svg(pos_full["InterconnectionView"])
        drawio_xml = export_drawio(pos_full)
        preview_html = render_html_preview(bundle_full, pos_full, src_full, layout_report=rep_full)

        # XML well-formedness & 2 tabs in Draw.io
        ET.fromstring(svg_bdd)
        ET.fromstring(svg_ibd)
        mx_root = ET.fromstring(drawio_xml)
        diag_names = [d.attrib["name"] for d in mx_root.findall("diagram")]
        self.assertEqual(diag_names, ["GeneralView-架构定义", "InterconnectionView-端口互联"])

        # Offline HTML: zero http:// or https:// references
        self.assertNotIn("http://", preview_html)
        self.assertNotIn("https://", preview_html)

        # Verify GridView tab rendering when grid_view is populated (M2 FourViews readiness)
        grid_bundle = ViewSubsetBundle(
            package_name=bundle_full.package_name,
            doc=bundle_full.doc,
            backend_hint=bundle_full.backend_hint,
            mode=bundle_full.mode,
            views=bundle_full.views,
            elements_index=bundle_full.elements_index,
            browser_view=bundle_full.browser_view,
            grid_view=GridViewData(
                parameters=[
                    GridParamRow(
                        sysml_id="attr:airframe.dryMassKg",
                        owner_id="unit:airframe",
                        group="Airframe",
                        owner_short="U1",
                        owner_name="airframe",
                        attr_name="dryMassKg",
                        attr_path="airframe.dryMassKg",
                        zh_label="机架干重",
                        value_text="0.782",
                        unit="kg",
                        value_mode="直接值",
                        formula_expr="",
                        locked=False,
                        lock_source="",
                        sheet_fields=[],
                        equivalent_badge="",
                        source_category="L1",
                        basis_note="holybro_s500_v2",
                        start_line=143,
                        end_line=143,
                    )
                ],
                requirements=[
                    GridRequirementRow(
                        sysml_id="req:R1",
                        short_name="R1",
                        def_name="ThrustWeightRatioReq",
                        usage_name="r1",
                        doc="满载推重比",
                        constraint_expr="twr >= 2.0",
                        extra_params_text="",
                        judge_metric_key="propulsion.twr",
                        judge_unit_scale=1.0,
                        unit_scale_note="×1",
                        auto_verifiable=True,
                        satisfied_by="uav",
                        verified_by="SimulationJudge",
                        locked=False,
                        verify_status="PASS",
                        start_line=202,
                        end_line=208,
                        measured_value="2.45",
                    )
                ],
                summary={"total_params": 1},
            ),
        )
        grid_html = render_html_preview(grid_bundle, pos_full, src_full, layout_report=rep_full)
        self.assertIn("function renderGridView()", grid_html)
        self.assertIn('id="grid-container"', grid_html)
        self.assertIn("airframe.dryMassKg", grid_html)
        self.assertNotIn("http://", grid_html)
        self.assertNotIn("https://", grid_html)

        # studio.js DOM/JSON contract lock: v14-clickable + data-sysml-id / data-node-id / data-view / line attrs + elements_index
        for attr in (CLICKABLE_CLASS, ATTR_SYSML_ID, ATTR_NODE_ID, ATTR_VIEW, ATTR_START_LINE, ATTR_END_LINE):
            self.assertIn(attr, svg_ibd)
        svg_ids = set(re.findall(r'data-sysml-id="([^"]+)"', svg_ibd))
        self.assertGreater(len(svg_ids), 10)
        for sid in svg_ids:
            self.assertIn(sid, bundle_full.elements_index, f"SVG data-sysml-id {sid!r} missing from elements_index")

        # 2) sample_uav_full_3x_stress.sysml (25 units, 78 ports, 39 interfaces): all 5 ELK hard checks PASS
        src_3x = SAMPLE_UAV_3X.read_text(encoding="utf-8")
        ir_3x = extract_generic_ir(src_3x)
        bundle_3x = build_generic_bdd_ibd_views(ir_3x)
        pos_3x = layout_views(bundle_3x)
        rep_3x = build_layout_report(ir_3x.package_name, pos_3x)
        self.assertTrue(rep_3x["all_views_passed"], json.dumps(rep_3x, ensure_ascii=False, indent=2))

        # Write offline preview exports into an isolated temporary directory (never pollute workspace results/)
        with tempfile.TemporaryDirectory(prefix="v15_m1b_preview_") as td:
            preview_dir = Path(td)
            (preview_dir / "uav_full_bdd.svg").write_text(svg_bdd, encoding="utf-8")
            (preview_dir / "uav_full_ibd.svg").write_text(svg_ibd, encoding="utf-8")
            (preview_dir / "uav_full.drawio").write_text(drawio_xml, encoding="utf-8")
            (preview_dir / "uav_full_preview.html").write_text(preview_html, encoding="utf-8")
            (preview_dir / "uav_full_layout_report.json").write_text(
                json.dumps(rep_full, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            (preview_dir / "uav_3x_layout_report.json").write_text(
                json.dumps(rep_3x, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            (preview_dir / "uav_3x_preview.html").write_text(
                render_html_preview(bundle_3x, pos_3x, src_3x, layout_report=rep_3x),
                encoding="utf-8",
            )
            self.assertTrue((preview_dir / "uav_full_preview.html").is_file())
            self.assertTrue((preview_dir / "uav_3x_preview.html").is_file())

    def test_06_negative_error_injection_validator_and_eids(self) -> None:
        base_src = SAMPLE_UAV_FULL.read_text(encoding="utf-8")

        # 1) Dangling port -> SYSML-02
        bad_port_src = base_src.replace("connect battery.pwrOut to pdb.batIn;", "connect battery.noSuchPort to pdb.batIn;")
        vr_dp = validate_generic_ir(extract_generic_ir(bad_port_src))
        self.assertFalse(vr_dp.ok)
        self.assertTrue(any(e.code == "SYSML-02" and "noSuchPort" in e.message for e in vr_dp.errors), vr_dp.errors)

        # 2) Dangling unit -> SYSML-02
        bad_unit_src = base_src.replace("connect battery.pwrOut to pdb.batIn;", "connect ghostBat.pwrOut to pdb.batIn;")
        vr_du = validate_generic_ir(extract_generic_ir(bad_unit_src))
        self.assertFalse(vr_du.ok)
        self.assertTrue(any(e.code == "SYSML-02" and "ghostBat" in e.message for e in vr_du.errors), vr_du.errors)

        # 3) out -> out port collision -> SYSML-03
        bad_dir_src = base_src.replace("connect battery.pwrOut to pdb.batIn;", "connect battery.pwrOut to pdb.escOut;")
        vr_dir = validate_generic_ir(extract_generic_ir(bad_dir_src))
        self.assertFalse(vr_dir.ok)
        self.assertTrue(any(e.code == "SYSML-03" for e in vr_dir.errors), vr_dir.errors)

        # 4) Flow item type mismatch (3-segment AND 2-segment fallback) -> SYSML-04
        bad_flow_src = base_src.replace(
            "flow <FL1> of DCBusPower from battery.pwrOut.pwr to pdb.batIn.pwr;",
            "flow <FL1> of PwmSignal from battery.pwrOut.pwr to pdb.batIn.pwr;",
        )
        vr_fl = validate_generic_ir(extract_generic_ir(bad_flow_src))
        self.assertFalse(vr_fl.ok)
        self.assertTrue(any(e.code == "SYSML-04" for e in vr_fl.errors), vr_fl.errors)

        bad_2seg_flow_src = base_src.replace(
            "flow <FL1> of DCBusPower from battery.pwrOut.pwr to pdb.batIn.pwr;",
            "flow <FL1> of PwmSignal from battery.pwrOut to pdb.batIn;",
        )
        vr_fl2 = validate_generic_ir(extract_generic_ir(bad_2seg_flow_src))
        self.assertFalse(vr_fl2.ok)
        self.assertTrue(any(e.code == "SYSML-04" and "2 段流" in e.message for e in vr_fl2.errors), vr_fl2.errors)

        # 4b) Undefined types (unit.def_name, port.port_def_name, interface.interface_def_name, flow item with empty item_defs)
        undef_part_src = base_src.replace("part <U1> airframe : Airframe", "part <U1> airframe : UnknownAirframeDef")
        vr_up = validate_generic_ir(extract_generic_ir(undef_part_src))
        self.assertFalse(vr_up.ok)
        self.assertTrue(any(e.code == "SYSML-02" and "UnknownAirframeDef" in e.message for e in vr_up.errors), vr_up.errors)

        undef_port_src = base_src.replace("port armMount : MechMountPort;", "port armMount : GhostPortDef;")
        vr_upt = validate_generic_ir(extract_generic_ir(undef_port_src))
        self.assertFalse(vr_upt.ok)
        self.assertTrue(any(e.code == "SYSML-02" and "GhostPortDef" in e.message for e in vr_upt.errors), vr_upt.errors)

        undef_iface_src = base_src.replace(
            "interface <IF1> batToPdb : PowerBusInterface connect battery.pwrOut to pdb.batIn;",
            "interface <IF1> batToPdb : MissingIfaceDef connect battery.pwrOut to pdb.batIn;",
        )
        vr_ui = validate_generic_ir(extract_generic_ir(undef_iface_src))
        self.assertFalse(vr_ui.ok)
        self.assertTrue(any(e.code == "SYSML-02" and "MissingIfaceDef" in e.message for e in vr_ui.errors), vr_ui.errors)

        empty_item_flow_src = """package EmptyItemDefsModel {
            package Library {
                port def POut;
                port def PIn;
                part def A { port o : POut; }
                part def B { port i : PIn; }
            }
            package Vehicle {
                private import Library::*;
                part def Sys {
                    part <U1> a : A;
                    part <U2> b : B;
                    flow <FL1> of GhostItem from a.o to b.i;
                }
            }
        }"""
        vr_eif = validate_generic_ir(extract_generic_ir(empty_item_flow_src))
        self.assertFalse(vr_eif.ok)
        self.assertTrue(any(e.code == "SYSML-04" and "GhostItem" in e.message for e in vr_eif.errors), vr_eif.errors)

        # 4c) Self-loop interface & flow ERROR, duplicate req_id / verification case_id ERROR, orphan port WARN
        self_loop_src = base_src.replace(
            "interface <IF1> batToPdb : PowerBusInterface connect battery.pwrOut to pdb.batIn;",
            "interface <IF1> batToPdb : PowerBusInterface connect pdb.escOut to pdb.batIn;",
        )
        vr_sl = validate_generic_ir(extract_generic_ir(self_loop_src))
        self.assertFalse(vr_sl.ok)
        self.assertTrue(any(e.code == "SYSML-02" and "自环" in e.message for e in vr_sl.errors), vr_sl.errors)

        dup_req_ver_src = base_src.replace(
            "requirement def <R2> LandingSocReq {",
            "requirement def <R1> LandingSocReq {",
        ).replace(
            "verification def SimulationJudge {",
            "verification def SimulationJudge { subject uav : QuadrotorS500; }\n        verification def SimulationJudge {",
        )
        vr_drv = validate_generic_ir(extract_generic_ir(dup_req_ver_src))
        self.assertFalse(vr_drv.ok)
        self.assertTrue(any(e.code == "SYSML-01" and "req_id" in e.message for e in vr_drv.errors), vr_drv.errors)
        self.assertTrue(any(e.code == "SYSML-01" and "case_id" in e.message for e in vr_drv.errors), vr_drv.errors)

        orphan_port_src = base_src.replace(
            "port pwrOut : PowerOutPort;",
            "port pwrOut : PowerOutPort;\n            port sparePort : PowerOutPort;",
        )
        vr_op = validate_generic_ir(extract_generic_ir(orphan_port_src))
        self.assertTrue(vr_op.ok, vr_op.errors)
        self.assertTrue(any(w.code == "SYSML-02" and "sparePort" in w.message for w in vr_op.warnings), vr_op.warnings)

        # 5) Reserved word (quoted 'frame' unit name & quoted 'ref' unit attribute) -> SYSML-01
        bad_res_src = CONJUGATED_OK_SYSML.replace("part <U1> bat : BatteryPack", "part <U1> 'frame' : BatteryPack")
        vr_res = validate_generic_ir(extract_generic_ir(bad_res_src))
        self.assertFalse(vr_res.ok)
        self.assertTrue(any(e.code == "SYSML-01" and "frame" in e.message for e in vr_res.errors), vr_res.errors)

        bad_attr_res_src = base_src.replace(":>> dryMassKg = 0.390", ":>> 'ref' = 0.390")
        vr_attr_res = validate_generic_ir(extract_generic_ir(bad_attr_res_src))
        self.assertFalse(vr_attr_res.ok)
        self.assertTrue(any(e.code == "SYSML-01" and "ref" in e.message for e in vr_attr_res.errors), vr_attr_res.errors)

        # 5b) Duplicate unit short_name -> SYSML-01
        dup_short_src = base_src.replace("part <U2> battery : BatteryPack", "part <U1> battery : BatteryPack")
        vr_dup = validate_generic_ir(extract_generic_ir(dup_short_src))
        self.assertFalse(vr_dup.ok)
        self.assertTrue(any(e.code == "SYSML-01" and "重复" in e.message for e in vr_dup.errors), vr_dup.errors)

        # 5c) Cross-medium interface connection (PowerOut -> SignalIn) & wrong interface def type -> SYSML-04
        cross_med_src = base_src.replace(
            "interface <IF1> batToPdb : PowerBusInterface connect battery.pwrOut to pdb.batIn;",
            "interface <IF1> batToPdb : PowerBusInterface connect battery.pwrOut to escGroup.pwmIn;",
        )
        vr_cm = validate_generic_ir(extract_generic_ir(cross_med_src))
        self.assertFalse(vr_cm.ok)
        self.assertTrue(any(e.code == "SYSML-04" for e in vr_cm.errors), vr_cm.errors)

        wrong_idef_src = base_src.replace(
            "interface <IF1> batToPdb : PowerBusInterface connect battery.pwrOut to pdb.batIn;",
            "interface <IF1> batToPdb : ControlSignalInterface connect battery.pwrOut to pdb.batIn;",
        )
        vr_wi = validate_generic_ir(extract_generic_ir(wrong_idef_src))
        self.assertFalse(vr_wi.ok)
        self.assertTrue(any(e.code == "SYSML-04" for e in vr_wi.errors), vr_wi.errors)

        # 6) Dangling satisfy reference -> SYSML-05
        bad_sat_src = base_src.replace("satisfy r1 by uav;", "satisfy r999 by uav;")
        vr_sat = validate_generic_ir(extract_generic_ir(bad_sat_src))
        self.assertFalse(vr_sat.ok)
        self.assertTrue(any(e.code == "SYSML-05" for e in vr_sat.errors), vr_sat.errors)

        # 6b) EIDS-02 missing satisfy / verify traceability coverage -> WARN
        missing_trace_src = base_src.replace("satisfy r1 by uav;", "").replace("verify r2;", "")
        eids_mt = project_generic_ir_to_eids(extract_generic_ir(missing_trace_src), domain="multirotor_uav", default_origin="L0")
        chk_mt = check_eids_view(eids_mt)
        self.assertEqual(chk_mt.status, "WARN")
        self.assertEqual(chk_mt.error_count, 0)
        self.assertEqual(chk_mt.warn_count, 2)
        self.assertTrue(all(f.rule_id == "EIDS-02" for f in chk_mt.findings), chk_mt.findings)

        # 7) eIDS checker: strict projection of sample_uav_full catches unannotated scalars (EIDS-01)
        ir_uav = extract_generic_ir(base_src)
        eids_strict = project_generic_ir_to_eids(ir_uav, domain="multirotor_uav", default_origin=None)
        chk_strict = check_eids_view(eids_strict)
        self.assertEqual(chk_strict.status, "FAIL")
        self.assertGreater(chk_strict.error_count, 0)
        self.assertTrue(all(f.rule_id == "EIDS-01" for f in chk_strict.findings if f.severity == "ERROR"))

        # 8) eIDS checker with L0 policy passes 0 ERROR, catches tampered hash, and runs custom EIDS-03 domain hook
        eids_ok = project_generic_ir_to_eids(ir_uav, domain="multirotor_uav", default_origin="L0")
        chk_ok = check_eids_view(eids_ok)
        self.assertEqual(chk_ok.status, "PASS", chk_ok.findings)
        self.assertEqual(chk_ok.error_count, 0)
        self.assertEqual(chk_ok.warn_count, 0)
        self.assertEqual(eids_ok.schema_version, EIDS_SCHEMA_VERSION)
        self.assertEqual(eids_ok.authority, EIDS_AUTHORITY)

        # Export UAV eIDS to SQLite & verify 12 tables + 3 SQL views
        with tempfile.TemporaryDirectory(prefix="v15_m1b_uav_db_") as td:
            db_path = Path(td) / "uav_eids.sqlite"
            exp = export_eids_sqlite(eids_ok, db_path)
            self.assertEqual(exp.table_count, 12)
            self.assertEqual(exp.view_count, 3)
            self.assertTrue(exp.foreign_keys_ok)
            conn = sqlite3.connect(str(db_path))
            try:
                tbls = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';")}
                vws = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='view';")}
                self.assertEqual(tbls, set(STANDARD_TABLES))
                self.assertEqual(vws, set(STANDARD_VIEWS))
                cov = conn.execute("SELECT req_id, coverage_status FROM v_requirement_coverage;").fetchall()
                self.assertEqual(len(cov), 5)
                self.assertTrue(all(status == "COVERED" for _, status in cov), cov)
            finally:
                conn.close()

        # Tampered value_hash -> EIDS-01 ERROR
        tampered = EidsView.from_dict(eids_ok.to_dict())
        tampered.values[0].value_hash = "0000000000000000"
        chk_tamp = check_eids_view(tampered)
        self.assertEqual(chk_tamp.status, "FAIL")
        self.assertTrue(any(f.rule_id == "EIDS-01" and "失配" in f.message for f in chk_tamp.findings))

        # Custom domain physics hook (EIDS-03)
        def _uav_esc_margin_hook(view: EidsView) -> list[EidsValidationFinding]:
            findings: list[EidsValidationFinding] = []
            for v in view.values:
                if v.unit_id == "escGroup" and v.field_key == "contCurrentMaxA" and float(v.value_text) < 25.0:
                    findings.append(
                        EidsValidationFinding(
                            rule_id="EIDS-03",
                            severity="WARN",
                            target="escGroup.contCurrentMaxA",
                            message="单路电调持续电流 < 25 A，高机动余量偏紧。",
                        )
                    )
            return findings

        chk_hook = check_eids_view(eids_ok, domain_hooks=[_uav_esc_margin_hook])
        self.assertEqual(chk_hook.status, "WARN")
        self.assertEqual(chk_hook.error_count, 0)
        self.assertEqual(chk_hook.warn_count, 1)
        self.assertEqual(chk_hook.findings[0].rule_id, "EIDS-03")

    def test_07_architecture_isolation_and_zero_leakage_guards(self) -> None:
        w15_imports: list[str] = []
        core_v14_imports: list[str] = []

        for py_file in sorted(WEEK16_DIR.rglob("*.py")):
            if any(part in ("ids", "results", "projects", "__pycache__") for part in py_file.parts):
                continue
            tree = ast.parse(py_file.read_text(encoding="utf-8-sig"), filename=str(py_file))
            rel = str(py_file.relative_to(WEEK16_DIR)).replace("\\", "/")
            is_core = rel.startswith("mbse_core/") or rel == "packs/protocol.py"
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

        self.assertEqual(w15_imports, [], f"违规导入 week14/week15：{w15_imports}")
        self.assertEqual(core_v14_imports, [], f"mbse_core/ 或 packs/protocol.py 违规导入 v14_*：{core_v14_imports}")

        # Verify exporter.py does not read or reference week16/ids/ files
        exporter_src = (WEEK16_DIR / "mbse_core" / "eids" / "exporter.py").read_text(encoding="utf-8")
        self.assertNotIn("ids/", exporter_src.replace("week16/ids/", ""))
        self.assertNotIn("ids\\", exporter_src)

        # Verify week16/v14_sysml has zero diff vs M1a-0 baseline commit 4fed257
        repo_root = WEEK16_DIR.parent
        if (repo_root / ".git").exists():
            proc = subprocess.run(
                ["git", "-c", f"safe.directory={repo_root.as_posix()}", "-C", str(repo_root),
                 "diff", "--stat", "4fed257", "--", "week16/v14_sysml"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "", f"week16/v14_sysml 被意外修改：\n{proc.stdout}")

    def test_08_multi_composite_3level_nesting_metadata_isolation_and_port_domains(self) -> None:
        # 1) Port/interface heuristic classification + @PortDomain override + unknown interface -> generic
        self.assertEqual(infer_port_category("CanBusPort"), "data_link")
        self.assertEqual(infer_port_category("I2cBusPort"), "data_link")
        self.assertEqual(infer_port_category("SpiBusPort"), "data_link")
        self.assertEqual(infer_port_category("UartBusPort"), "data_link")
        self.assertEqual(infer_port_category("PowerBus25VPort"), "power_bus")
        self.assertEqual(infer_port_category("Regulated5VPort"), "logic_power")
        self.assertEqual(infer_port_category("LogicPowerOutPort"), "logic_power")
        self.assertEqual(infer_port_category("CanBusPort", explicit_domain="control_signal"), "control_signal")
        self.assertEqual(infer_interface_category("CanBusInterface"), "data_link")
        self.assertEqual(infer_interface_category("PowerBus25VInterface"), "power_bus")
        self.assertEqual(infer_interface_category("OpaqueCustomInterface"), "generic")

        # 2) Multi-composite part defs (sub-assembly declared BEFORE main system) + 3-level nested package & parts
        #    + metadata isolation (@PortDomain on port must NOT leak to parent part) + malformed unitScale tolerance
        nested_src = """package RootSystem {
            private import ScalarValues::*;

            package SubSystems {
                package DeepLibrary {
                    metadata def BackendHint { attribute backend : String; }
                    metadata def PortDomain { attribute domain : String; }
                    metadata def JudgeBinding {
                        attribute metricKey : String;
                        attribute unitScale : String;
                        attribute autoVerifiable : Boolean;
                    }
                    metadata def Equivalent { attribute members : String; attribute count : Integer; attribute note : String; }
                    metadata def Origin { attribute level : String; attribute refId : String; }

                    item def CanFrame { attribute id : Integer; }
                    item def HvPower { attribute voltageV : Real; }
                    item def CustomBlob { attribute size : Integer; }

                    port def CanBusPort { out item msg : CanFrame; }
                    port def CanBusInPort { in item msg : CanFrame; }
                    port def PowerBus25VPort { out item pwr : HvPower; }
                    port def PowerBus25VInPort { in item pwr : HvPower; }
                    port def OpaquePort {
                        @PortDomain { domain = "control_signal"; }
                        out item blob : CustomBlob;
                    }
                    port def OpaqueInPort {
                        in item blob : CustomBlob;
                    }
                    port def PlainPort;

                    interface def CanBusInterface { end tx : CanBusPort; end rx : CanBusInPort; }
                    interface def PowerBus25VInterface { end src : PowerBus25VPort; end dst : PowerBus25VInPort; }
                    interface def CustomLinkInterface { end a : PlainPort; end b : PlainPort; }
                    connection def CustomConn { end port a : CanBusPort; end port b : CanBusInPort; }

                    part def MotorCore {
                        attribute kv : Real = 920.0;
                        port hvIn : PowerBus25VInPort;
                    }
                    part def EscCore {
                        attribute gain : Real = 0.01;
                        port canIn : CanBusInPort;
                    }
                    part def PropulsionSub {
                        part <M1> motor : MotorCore { :>> kv = 920.0; }
                        part <E1> esc : EscCore { :>> gain = 0.02; }
                    }
                    part def AvionicsBox {
                        port canOut : CanBusPort {
                            @Origin { level = "L1"; refId = "port_only_should_not_leak"; }
                        }
                        port hvOut : PowerBus25VPort;
                        port sigOut : OpaquePort;
                        port plainOut : PlainPort;
                    }
                    part def SensorNode {
                        port canIn : CanBusInPort;
                        port sigIn : OpaqueInPort;
                        port plainIn : PlainPort;
                    }
                }
            }

            package Vehicle {
                private import SubSystems::DeepLibrary::*;

                // Declared BEFORE root system without @BackendHint to test deterministic root selection
                part def HelperAssembly {
                    part <H1> hEsc : EscCore;
                }

                part def MainDrone {
                    @BackendHint { backend = "V15NestedOMC"; }

                    part <U1> avionics : AvionicsBox {
                        port localPort : PlainPort {
                            @Equivalent { members = "LEAK1..9"; count = 9; note = "must_not_leak_to_part"; }
                        }
                        part <U1A> subSensor : SensorNode {
                            part <U1A1> leafCore : EscCore {
                                :>> gain = 0.05;
                            }
                        }
                    }
                    part <U2> propSub : PropulsionSub;
                    part <U3> sensor : SensorNode;

                    interface <IF1> canIf : CanBusInterface connect avionics.canOut to sensor.canIn;
                    interface <IF2> hvIf : PowerBus25VInterface connect avionics.hvOut to propSub.motor.hvIn;
                    interface <IF3> customIf : CustomLinkInterface connect avionics.plainOut to sensor.plainIn;
                    connection <CN1> canConn : CustomConn connect avionics.canOut to propSub.esc.canIn;
                }
            }

            package Requirements {
                private import SubSystems::DeepLibrary::*;
                private import Vehicle::*;

                requirement def <R1> NestedReq {
                    @JudgeBinding { metricKey = "nested.ok"; unitScale = "not_a_number"; autoVerifiable = true; }
                    subject uav : MainDrone;
                    attribute v : Real;
                    require constraint { v >= 1.0 }
                }
            }
        }
        """
        pr = parse_sysml(nested_src)
        self.assertEqual(pr.mode, "SLL")
        ir = extract_generic_ir(pr)

        # ALL composite PartDefs retained in ir.part_defs (PropulsionSub, HelperAssembly, MainDrone)
        self.assertIn("PropulsionSub", ir.part_defs)
        self.assertIn("HelperAssembly", ir.part_defs)
        self.assertIn("MainDrone", ir.part_defs)
        self.assertTrue(ir.part_defs["PropulsionSub"].is_composite)
        self.assertTrue(ir.part_defs["MainDrone"].is_composite)

        # Deterministic root selection chose MainDrone (NOT PropulsionSub / HelperAssembly declared earlier!)
        self.assertEqual(ir.system_def_name, "MainDrone")
        self.assertEqual(ir.backend_hint, "V15NestedOMC")

        # 3-level nested package span captured
        self.assertIn("DeepLibrary", ir.package_spans)

        # 3-level nested part tree populated (avionics -> subSensor -> leafCore) and composite def children (propSub -> motor, esc)
        u_map = ir.unit_map()
        avionics = u_map["avionics"]
        self.assertIsNone(avionics.parent_unit)
        # Port-level @Equivalent metadata must NOT leak into enclosing host unit
        self.assertEqual(avionics.equivalent_count, 1)
        self.assertEqual(avionics.equivalent_members, [])
        self.assertEqual(len(avionics.children), 1)
        self.assertEqual(avionics.children[0].usage_name, "subSensor")
        self.assertEqual(avionics.children[0].parent_unit, "avionics")
        self.assertEqual(len(avionics.children[0].children), 1)
        self.assertEqual(avionics.children[0].children[0].usage_name, "leafCore")
        self.assertEqual(avionics.children[0].children[0].parent_unit, "subSensor")
        leaf_gain = ir.find_scalar("avionics.subSensor.leafCore.gain")
        self.assertIsNotNone(leaf_gain)
        assert leaf_gain is not None
        self.assertAlmostEqual(leaf_gain.value, 0.05, places=6)

        prop_sub = u_map["propSub"]
        self.assertEqual({c.usage_name for c in prop_sub.children}, {"motor", "esc"})
        self.assertTrue(all(c.parent_unit == "propSub" for c in prop_sub.children))

        # Port & interface categories fixed: CanBusPort->data_link, PowerBus25VPort->power_bus, @PortDomain->control_signal, unknown->generic
        self.assertEqual(avionics.port_by_name("canOut").category, "data_link")  # type: ignore[union-attr]
        self.assertEqual(avionics.port_by_name("hvOut").category, "power_bus")  # type: ignore[union-attr]
        self.assertEqual(avionics.port_by_name("sigOut").category, "control_signal")  # type: ignore[union-attr]
        if_by_id = {e.short_name: e for e in ir.interfaces}
        self.assertEqual(if_by_id["IF1"].category, "data_link")
        self.assertEqual(if_by_id["IF2"].category, "power_bus")
        self.assertEqual(if_by_id["IF3"].category, "generic")
        # ConnectionUsageContext inherits port categories (data_link) instead of defaulting to mech_load
        self.assertEqual(if_by_id["CN1"].category, "data_link")

        # Malformed unitScale="not_a_number" safely defaulted to 1.0 without crashing
        self.assertEqual(ir.requirements[0].judge_unit_scale, 1.0)

        # Deterministic root selection WITHOUT @BackendHint (top-level unreferenced composite wins over sub-assembly!)
        no_hint_src = """package TopLevelRootDemo {
            package Lib {
                part def Leaf { attribute x : Real = 1.0; }
                part def SubAssy { part <L1> l : Leaf; }
                part def TopAssy { part <S1> s : SubAssy; }
            }
        }"""
        ir_top = extract_generic_ir(no_hint_src)
        self.assertEqual(ir_top.system_def_name, "TopAssy")
        self.assertIn("SubAssy", ir_top.part_defs)
        self.assertIn("TopAssy", ir_top.part_defs)


if __name__ == "__main__":
    unittest.main()
