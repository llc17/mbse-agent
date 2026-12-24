"""Comprehensive Phase M2 offline test suite (0 API cost, RK4 fast offline backend).

Covers:
1. Step 1 catalog integrity: frozen L0 SHA-256, tamper detection, LiPo chemistry guard,
   NNLS LOOCV <= 5%, parametric L0 airframe S500 V2 anchor & monotonicity, RK4 t=0 collapse;
2. 12-grid spec I/O (.xlsx data_only=True + .json), formula injection escaping, redline hard floors;
3. Full 9-stage ``tests/pack_compliance.py`` suite with ``check_render=True`` (ELK 5/5 hard checks),
   week14/week15 write refusal, dual-pack coexistence, read-only whole-dir diagnose snapshot;
4. Unified ``interface_rules.py`` (EIDS-03-VOLT/CURR/TIP/CONSIST/REQSYNC/SENS) & layered preflight
   (BLOCKED_INTERFACE / BLOCKED_CONFIG_INFEASIBLE / BLOCKED_TASK_INFEASIBLE / dynamic trap pass-through);
5. Canonical ``model.sysml`` single-source-of-truth switch_kit & switch_rotor_config (preserving
   unchanged unit overrides, dropping changed ones, syncing R4, zero ids_overrides.json),
   external IDS override (.json + .xlsx synthetic_fixture with SHA-256 receipt & confirm gate),
   5-Sheet Excel single-unit IDS export;
6. Modelica static/override 100% parity, dynamic stopTime scaling, R6 collapse prevention;
7. Non-UAV dummy pack (``_ThermalChamberPack``) proving 0-UAV-logic generality of Studio slots
   (POST /api/action, GET /api/artifact/<id>, CSP headers, judge_stale, CONFIRMATION_REQUIRED,
   _sim_lock 409, readonly playback, overrides rejection, traversal rejection);
8. Real ``MultirotorUavPack`` end-to-end Studio loop (PASS -> Studio edit payload/range -> stale ->
   human confirm -> dynamic FAIL -> Studio switch_kit + switch_rotor -> confirm -> PASS);
9. Unified ``v15`` CLI routing (with ``v15.py`` 0 lines changed), offline 1-9 chat shell,
   and strict architecture/isolation static checks.
"""

from __future__ import annotations

import ast
from contextlib import redirect_stdout
import hashlib
from io import StringIO
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from openpyxl import Workbook, load_workbook

WEEK16_DIR = Path(__file__).resolve().parents[1]
if str(WEEK16_DIR) not in sys.path:
    sys.path.insert(0, str(WEEK16_DIR))

from mbse_core.runtime.project_store import read_project_manifest, write_project_manifest  # noqa: E402
from mbse_core.studio import GenericStudioServer, GenericSysmlStudioAdapter  # noqa: E402
from mbse_core.sysml.parser import ensure_parser_warmed  # noqa: E402
from packs.bootstrap import create_default_registry  # noqa: E402
from packs.multirotor_uav.catalog import (  # noqa: E402
    CatalogValidationError,
    compute_parametric_airframe_l0,
    load_catalog,
    validate_catalog_data,
)
from packs.multirotor_uav.chat_shell import MultirotorChatShell  # noqa: E402
from packs.multirotor_uav.eids_rules import export_eids_xlsx, project_and_check_uav_eids  # noqa: E402
from packs.multirotor_uav.ids_override import apply_ids_override  # noqa: E402
from packs.multirotor_uav.interface_rules import evaluate_multirotor_interface_rules  # noqa: E402
from packs.multirotor_uav.modelica_gen import verify_mo_override_parity  # noqa: E402
from packs.multirotor_uav.pack import MultirotorUavPack  # noqa: E402
from packs.multirotor_uav.preflight import run_preflight_on_spec  # noqa: E402
from packs.multirotor_uav.reference_solver import compute_dynamic_stop_time, simulate_mission_rk4  # noqa: E402
from packs.multirotor_uav.spec_io import (  # noqa: E402
    SPEC_XLSX_FILENAME,
    default_spec_values,
    read_spec_file,
    validate_and_normalize_spec,
    write_spec_xlsx,
)
from packs.multirotor_uav.sysml_builder import read_back_canonical_state_from_sysml  # noqa: E402
from packs.multirotor_uav.versions import list_versions, switch_kit, switch_rotor_config  # noqa: E402
from packs.protocol import (  # noqa: E402
    ConfirmablePack,
    DerivationResult,
    DesignPromptResult,
    DiagnoseResult,
    DomainPack,
    EidsPolicyAwarePack,
    EidsResult,
    JudgeResult,
    ModelicaAssembleResult,
    PackCapabilities,
    PackDescriptor,
    PreflightResult,
    RenderablePack,
    SimulatablePack,
    SimulationResult,
    SpecReadResult,
    StudioExtensionPack,
    SysmlBuildResult,
)
from tests.pack_compliance import PackComplianceScenario, run_pack_compliance_suite  # noqa: E402
import v15  # noqa: E402


def _http_req(
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    body: dict[str, Any] | bytes | None = None,
    content_type: str = "application/json",
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    data: bytes | None = None
    headers: dict[str, str] = {}
    if isinstance(body, bytes):
        data = body
        if content_type:
            headers["Content-Type"] = content_type
    elif body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        if content_type:
            headers["Content-Type"] = content_type
    elif method == "POST":
        headers["Content-Length"] = "0"
    if extra_headers:
        headers.update(extra_headers)
    req = Request(base_url + path, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=20) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read()


def _http_json(
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    body: dict[str, Any] | bytes | None = None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    code, _hdrs, raw = _http_req(base_url, path, method=method, body=body, extra_headers=extra_headers)
    try:
        return code, json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError:
        return code, {"raw": raw.decode("utf-8", errors="replace")}


# ---------------------------------------------------------------------------
# Non-UAV Dummy Pack proving 0-UAV-logic generality of StudioExtensionPack slots
# ---------------------------------------------------------------------------

_THERMAL_CHAMBER_SYSML = """package ThermalChamberDemo {
    doc /* 非无人机替身域：恒温试验箱（证明 Studio 通用动作与只读产物插槽零领域耦合） */
    private import ScalarValues::*;

    package Library {
        metadata def Origin {
            attribute level : String;
            attribute refId : String;
        }
        metadata def BackendHint {
            attribute backend : String;
        }
        metadata def JudgeBinding {
            attribute metricKey : String;
            attribute unitScale : Real;
            attribute autoVerifiable : Boolean;
        }
        item def HeatFlux {
            attribute watts : Real;
        }
        port def HeatOutPort {
            out item q : HeatFlux;
        }
        port def HeatInPort {
            in item q : HeatFlux;
        }
        interface def ThermalLink {
            end src : HeatOutPort;
            end dst : HeatInPort;
        }
        part def Heater {
            attribute powerW : Real = 500.0 { @Origin { level = "L1"; refId = "heater_spec"; } }
            port heatOut : HeatOutPort;
        }
        part def Chamber {
            attribute targetTempC : Real = 65.0 { @Origin { level = "user"; refId = "chamber_req"; } }
            port heatIn : HeatInPort;
        }
    }

    package Vehicle {
        private import Library::*;
        part def ThermalRig {
            @BackendHint { backend = "ThermalDummySim"; }
            part <H1> heater : Heater {
                :>> powerW = 500.0 { @Origin { level = "L1"; refId = "heater_spec"; } }
            }
            part <C1> chamber : Chamber {
                :>> targetTempC = 65.0 { @Origin { level = "user"; refId = "chamber_req"; } }
            }
            interface <IF1> link : ThermalLink connect heater.heatOut to chamber.heatIn;
            flow <FL1> of HeatFlux from heater.heatOut.q to chamber.heatIn.q;
        }
    }

    package Requirements {
        private import Library::*;
        private import Vehicle::*;
        requirement def <R1> TempHoldReq {
            doc /* 试验箱稳态温度达到目标 */
            @JudgeBinding { metricKey = "thermal.temp_c"; unitScale = 1.0; autoVerifiable = true; }
            subject rig : ThermalRig;
            attribute tempC : Real;
            require constraint { tempC >= 60.0 }
        }
        part rig : ThermalRig;
        requirement r1 : TempHoldReq;
        satisfy r1 by rig;
        verification def ThermalVerify {
            subject rig : ThermalRig;
            objective {
                verify r1;
            }
        }
    }
}
"""


class _ThermalChamberDummyPack:
    """Non-UAV domain pack implementing StudioExtensionPack + SimulatablePack for generality tests."""

    def __init__(self, *, sim_gate: threading.Event | None = None, sim_started: threading.Event | None = None) -> None:
        self._sim_gate = sim_gate
        self._sim_started = sim_started
        self._confirmed_sha = ""
        self._descriptor = PackDescriptor(
            domain_id="thermal_chamber_dummy",
            display_name="恒温试验箱（通用插槽替身包）",
            pack_version="0.1.0",
            description="非无人机替身包，验证 Studio 动作/产物插槽 100% 领域无关。",
            supported_commands=("status",),
            capabilities=PackCapabilities(
                studio_backend="mbse_core",
                studio_views=("GeneralView", "InterconnectionView", "RequirementView", "GridView"),
                can_patch_scalars=True,
                can_edit_struct=False,
                can_simulate=True,
                has_grid=True,
                has_judge_overlay=True,
                has_eids=True,
            ),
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

    def new_project(self, project_dir: Path, *, source: Path | None = None, need: str = "", **kwargs: Any) -> Path:
        project_dir.mkdir(parents=True, exist_ok=True)
        (project_dir / "model.sysml").write_text(_THERMAL_CHAMBER_SYSML, encoding="utf-8", newline="\n")
        write_project_manifest(project_dir, domain=self.domain_id, pack_version=self.pack_version, overwrite=True)
        return project_dir

    def dispatch_cli(self, command: str, argv: list[str], *, project_dir: Path | None = None) -> int:
        return 0

    def launch_chat(self, project_dir: Path | None = None, argv: list[str] | None = None) -> int:
        return 0

    def read_spec(self, project_dir: Path, **kwargs: Any) -> SpecReadResult:
        return SpecReadResult(status="ok", project_dir=project_dir, total_fields=1, filled_fields=1)

    def preflight(self, project_dir: Path, **kwargs: Any) -> PreflightResult:
        return PreflightResult(status="PASS")

    def build_design_prompt(self, project_dir: Path, **kwargs: Any) -> DesignPromptResult:
        return DesignPromptResult(status="ok", project_dir=project_dir, request_sha256="a" * 64, model="dummy")

    def derive_parameters(self, project_dir: Path, **kwargs: Any) -> DerivationResult:
        return DerivationResult(status="ok", derived_fields={"powerW": 500.0}, summary="ok")

    def build_sysml(self, project_dir: Path, **kwargs: Any) -> SysmlBuildResult:
        return SysmlBuildResult(status="ok", sysml_path=project_dir / "model.sysml", parse_mode="SLL", ir_kind="generic", package_name="ThermalChamberDemo")

    def build_eids(self, project_dir: Path, **kwargs: Any) -> EidsResult:
        return EidsResult(status="PASS")

    def assemble_modelica(self, project_dir: Path, **kwargs: Any) -> ModelicaAssembleResult:
        return ModelicaAssembleResult(status="PASS")

    def judge(self, project_dir: Path, **kwargs: Any) -> JudgeResult:
        return JudgeResult(status="NOT_RUN")

    def diagnose(self, project_dir: Path, **kwargs: Any) -> DiagnoseResult:
        return DiagnoseResult(status="ok")

    def list_studio_actions(self, project_dir: Path) -> list[dict[str, Any]]:
        return [
            {
                "id": "set_heater_tier",
                "label": "切换加热器档位",
                "params": [
                    {
                        "name": "power_w",
                        "label": "功率档位",
                        "type": "select",
                        "options": [{"value": "500.0", "label": "500W"}, {"value": "800.0", "label": "800W"}],
                        "current_value": "500.0",
                    }
                ],
            },
            {
                "id": "confirm_design",
                "label": "确认试验箱正本",
                "params": [],
            },
        ]

    def run_studio_action(self, project_dir: Path, action_id: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        sysml_path = project_dir / "model.sysml"
        if action_id == "set_heater_tier":
            pw = str((params or {}).get("power_w") or "800.0")
            txt = sysml_path.read_text(encoding="utf-8")
            txt = re.sub(r":>> powerW = [0-9.]+", f":>> powerW = {pw}", txt)
            sysml_path.write_text(txt, encoding="utf-8", newline="\n")
            return {"status": "ok", "power_w": pw, "message": f"加热器档位已切换为 {pw} W"}
        if action_id == "confirm_design":
            self._confirmed_sha = hashlib.sha256(sysml_path.read_bytes()).hexdigest()
            return {"status": "CONFIRMED", "sysml_sha256": self._confirmed_sha, "actor": (params or {}).get("actor", "user")}
        raise ValueError(f"Unknown action: {action_id}")

    def list_studio_artifacts(self, project_dir: Path) -> list[dict[str, Any]]:
        svg_path = project_dir / "thermal_curve.svg"
        if not svg_path.is_file():
            return []
        return [
            {
                "id": "thermal_curve",
                "label": "试验箱升温曲线",
                "kind": "image",
                "mime_type": "image/svg+xml; charset=utf-8",
                "sha256": hashlib.sha256(svg_path.read_bytes()).hexdigest(),
                "available": True,
            }
        ]

    def read_studio_artifact(self, project_dir: Path, artifact_id: str) -> tuple[bytes, str] | None:
        if artifact_id != "thermal_curve":
            return None
        svg_path = project_dir / "thermal_curve.svg"
        if not svg_path.is_file():
            return None
        return svg_path.read_bytes(), "image/svg+xml; charset=utf-8"

    def run_simulation(self, project_dir: Path) -> SimulationResult:
        if self._sim_started is not None:
            self._sim_started.set()
        if self._sim_gate is not None:
            self._sim_gate.wait(timeout=5.0)
        cur_sha = hashlib.sha256((project_dir / "model.sysml").read_bytes()).hexdigest()
        if self._confirmed_sha != cur_sha:
            return SimulationResult(
                status="CONFIRMATION_REQUIRED",
                project_dir=project_dir,
                details={"confirm_action_id": "confirm_design", "sysml_sha256": cur_sha, "reason": "未确认"},
            )
        (project_dir / "judge.json").write_text(
            json.dumps({"model_sha256": cur_sha, "metrics_by_key": {"thermal.temp_c": 68.5}}, indent=2),
            encoding="utf-8",
        )
        (project_dir / "thermal_curve.svg").write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" width="120" height="40"><text x="5" y="25">68.5C</text></svg>',
            encoding="utf-8",
        )
        return SimulationResult(status="PASS", project_dir=project_dir, scenario_count=1, passed_count=1)


# ---------------------------------------------------------------------------
# Phase M2 Comprehensive Offline Test Cases
# ---------------------------------------------------------------------------

class TestM2MultirotorUavOffline(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        ensure_parser_warmed(announce=False)

    def test_01_step1_catalog_frozen_l0_lipo_loocv_and_rk4_collapse(self) -> None:
        cat = load_catalog()
        self.assertEqual(len(cat.frozen_l0_sha256), 64)
        self.assertIn("kit_4s_10in_light", cat.kits_by_id)
        self.assertIn("kit_6s_15in_medium", cat.kits_by_id)
        self.assertIn("gens_ace_4s_5000mah_45c", cat.batteries_by_id)
        self.assertIn("tattu_plus_6s_10000mah_25c", cat.batteries_by_id)

        # Every kit passes NNLS LOOCV <= 5% and carries primary URL + verified_date
        for kid, fit in cat.kit_fits.items():
            self.assertTrue(fit["loocv_passed"], f"{kid} LOOCV failed")
            self.assertLessEqual(fit["loocv_interior_max_rel_err_pct"], 5.0)
            self.assertTrue(cat.kits_by_id[kid]["primary_urls"])
            self.assertTrue(cat.kits_by_id[kid]["verified_date"])

        # Tamper detection on frozen_l0_sha256
        tampered = json.loads(json.dumps(cat.raw))
        tampered["frozen_m2_l0_bundle"]["l0_assumptions"]["avionics_default"]["avionics_power_w"] = 9.9
        with self.assertRaises(CatalogValidationError):
            validate_catalog_data(tampered, verify_hash=True)

        # Non-LiPo chemistry strictly rejected
        non_lipo = json.loads(json.dumps(cat.raw))
        non_lipo["batteries"][0]["chemistry"] = "Li-Ion"
        with self.assertRaises(CatalogValidationError):
            validate_catalog_data(non_lipo, verify_hash=False)

        # Parametric L0 airframe anchored identically to Holybro S500 V2 (0.390 kg, 0.060 m2) and monotonic
        af_fam = cat.frozen_l0["airframe_l0_family"]
        s500 = compute_parametric_airframe_l0(0.48, 4, af_fam)
        self.assertAlmostEqual(s500["dry_mass_kg"], 0.390, places=4)
        self.assertAlmostEqual(s500["cd_a_m2"], 0.060, places=4)
        bigger = compute_parametric_airframe_l0(0.90, 6, af_fam)
        self.assertGreater(bigger["dry_mass_kg"], s500["dry_mass_kg"])
        self.assertGreater(bigger["cd_a_m2"], s500["cd_a_m2"])

        # RK4 t=0 immediate voltage collapse detection (delta <= 1e-3) -> mission_completed=False
        from packs.multirotor_uav.catalog import build_sim_params_for_combo

        p_col, _ = build_sim_params_for_combo(
            cat,
            kit_id="kit_4s_10in_light",
            battery_id="gens_ace_4s_5000mah_45c",
            n_rotors=4,
            payload_mass_kg=1.60,
            range_oneway_m=300.0,
            cruise_alt_m=20.0,
            target_hover_s=60.0,
            cruise_speed_mps=6.0,
            min_soc_end=0.10,
            v_cutoff_cell_v=3.20,
            wheelbase_m=0.48,
            forward_power_bound=1,
        )
        p_col["r_pack"] = 0.200  # Forces immediate t=0 collapse
        rk_t0 = simulate_mission_rk4(p_col, dt=0.2, record_trajectory=True)
        self.assertTrue(rk_t0["flags"]["voltage_collapsed"])
        self.assertFalse(rk_t0["mission_completed"])
        self.assertEqual(rk_t0["t_end_s"], 0.0)

    def test_02_spec_12grid_xlsx_json_formula_guard_and_hard_floors(self) -> None:
        cat = load_catalog()
        defaults = default_spec_values(cat)
        with tempfile.TemporaryDirectory(prefix="v15_m2_spec_") as td:
            root = Path(td)
            xlsx = write_spec_xlsx(root / SPEC_XLSX_FILENAME, defaults, catalog=cat, need="=SUM(A1:A2)")
            # Formula injection must be escaped on disk in Excel
            wb = load_workbook(xlsx, data_only=False)
            try:
                ws = wb["12格任务简表"]
                raw_cells = [str(ws.cell(r, 4).value or "") for r in range(2, ws.max_row + 1)]
                self.assertTrue(any(c.startswith("'=SUM") for c in raw_cells))
            finally:
                wb.close()

            norm, errs, warns, filled = read_spec_file(xlsx, catalog=cat)
            self.assertEqual(errs, [])
            self.assertEqual(filled, 12)
            self.assertEqual(norm["kit_id"], "kit_4s_10in_light")

            # JSON roundtrip
            jpath = root / "spec.json"
            jpath.write_text(json.dumps(defaults, ensure_ascii=False), encoding="utf-8")
            norm_j, errs_j, _, filled_j = read_spec_file(jpath, catalog=cat)
            self.assertEqual(errs_j, [])
            self.assertEqual(filled_j, 12)
            self.assertEqual(norm_j["payload_mass_kg"], defaults["payload_mass_kg"])

        # Hard floor violations must be rejected
        for bad_patch, label in (
            ({"min_twr": 1.49}, "min_twr<1.5"),
            ({"min_soc_end": 0.09}, "min_soc_end<0.10"),
            ({"v_cutoff_cell_v": 3.19}, "v_cutoff_cell_v<3.20"),
            ({"cruise_alt_m": 0.0}, "cruise_alt_m<=0"),
            ({"range_oneway_m": 0.0, "target_hover_s": 0.0}, "both range & hover zero"),
        ):
            bad = dict(defaults)
            bad.update(bad_patch)
            _, errs_b, _ = validate_and_normalize_spec(bad, catalog=cat)
            self.assertGreater(len(errs_b), 0, f"Expected hard-floor rejection for {label}")

    def test_03_full_pack_compliance_suite_with_elk_hard_checks(self) -> None:
        pack = MultirotorUavPack()
        self.assertIsInstance(pack, DomainPack)
        self.assertIsInstance(pack, ConfirmablePack)
        self.assertIsInstance(pack, RenderablePack)
        self.assertIsInstance(pack, SimulatablePack)
        self.assertIsInstance(pack, EidsPolicyAwarePack)
        self.assertIsInstance(pack, StudioExtensionPack)

        # Prepare a real judged project so compliance suite also runs read-only whole-dir snapshot diagnose
        with tempfile.TemporaryDirectory(prefix="v15_m2_judged_") as jtd:
            jproj = pack.new_project(Path(jtd) / "uav_judged")
            self.assertEqual(pack.read_spec(jproj).status, "ok")
            self.assertEqual(pack.build_sysml(jproj).status, "ok")
            self.assertEqual(pack.confirm_design(jproj, actor="test").status, "CONFIRMED")
            sim = pack.run_simulation(jproj, backend="rk4")
            self.assertEqual(sim.status, "PASS", sim.issues)

            res = run_pack_compliance_suite(
                self,
                PackComplianceScenario(
                    pack=pack,
                    project_name="uav_compliance",
                    judged_project_dir=jproj,
                    expected_judge_status_unrun="NOT_RUN",
                    check_render=True,
                ),
            )
            # Default template must have strictly 0 warnings on post-assemble preflight & eIDS!
            self.assertEqual(res["preflight_post_assemble"]["status"], "PASS")
            self.assertEqual(res["preflight_post_assemble"]["warning_count"], 0)
            self.assertEqual(res["build_eids"]["status"], "PASS")
            self.assertEqual(res["build_eids"]["warn_count"], 0)
            self.assertTrue(res["render_views"]["all_views_passed"])

    def test_04_unified_interface_rules_and_layered_preflight_blocking(self) -> None:
        cat = load_catalog()
        base = default_spec_values(cat)

        # 1) Voltage mismatch (4S kit + 6S battery) -> BLOCKED_INTERFACE (EIDS-03-VOLT)
        s_volt = dict(base, kit_id="kit_4s_10in_light", battery_id="tattu_plus_6s_10000mah_25c")
        pf_v = run_preflight_on_spec(s_volt, catalog=cat)
        self.assertEqual(pf_v.status, "BLOCKED")
        self.assertEqual(pf_v.details["block_code"], "BLOCKED_INTERFACE")
        self.assertTrue(any("EIDS-03-VOLT" in iss for iss in pf_v.issues))

        # 2) Tip clearance collision (wheelbase too small) -> BLOCKED_INTERFACE (EIDS-03-TIP)
        s_tip = dict(base, wheelbase_m=0.30)
        pf_t = run_preflight_on_spec(s_tip, catalog=cat)
        self.assertEqual(pf_t.status, "BLOCKED")
        self.assertEqual(pf_t.details["block_code"], "BLOCKED_INTERFACE")
        self.assertTrue(any("EIDS-03-TIP" in iss for iss in pf_t.issues))

        # 3) Unit-level rules: CURR, CONSIST, REQSYNC, SENS
        f_curr = evaluate_multirotor_interface_rules(
            n_rotors=4,
            equiv_counts={"escGroup": 4, "motorGroup": 6, "propGroup": 4},
            battery_cells=4,
            battery_capacity_ah=2.0,
            battery_cont_c_rate=10.0,  # 20 A < 4*16.37 A
            motor_rated_cells=4,
            i_max_ref_a=16.37,
            esc_cont_current_a=12.0,  # < 16.37 A
            esc_cells_min=2,
            esc_cells_max=4,
            pdb_cont_current_a=60.0,
            pdb_burst_current_a=50.0,  # < 65.48 A
            pdb_cells_min=2,
            pdb_cells_max=6,
            wheelbase_m=0.48,
            prop_diameter_m=0.254,
            battery_v_cutoff_cell_v=3.50,
            r3_threshold_v=3.40,  # desynced!
            r4_threshold_a=20.0,  # desynced from 12.0!
            cda_plus20_sensitive=True,
        )
        rids = {f.rule_id for f in f_curr}
        self.assertTrue({"EIDS-03-CONSIST", "EIDS-03-CURR", "EIDS-03-REQSYNC", "EIDS-03-SENS"}.issubset(rids))

        # Regression guard: hover continuous current exceeding PDB/BMS continuous rating is WARN only
        # (never ERROR), so overweight missions are classified by static physics, not BLOCKED_INTERFACE.
        f_hov = evaluate_multirotor_interface_rules(
            n_rotors=4,
            battery_cells=4,
            battery_capacity_ah=5.0,
            battery_cont_c_rate=45.0,
            battery_max_cont_a=80.0,
            battery_max_pulse_a=120.0,
            motor_rated_cells=4,
            i_max_ref_a=16.37,
            esc_cont_current_a=20.0,
            esc_cells_min=2,
            esc_cells_max=4,
            pdb_cont_current_a=60.0,
            pdb_burst_current_a=100.0,
            pdb_cells_min=2,
            pdb_cells_max=6,
            wheelbase_m=0.48,
            prop_diameter_m=0.254,
            hover_total_current_a=95.0,
        )
        self.assertTrue(any(f.rule_id == "EIDS-03-CURR" and f.severity == "WARN" for f in f_hov))
        self.assertFalse(any(f.severity == "ERROR" for f in f_hov))

        # 4) Config infeasible (4S X4 3.2 kg payload -> TWR=1.16 < 1.20) vs feasible 6S X6 -> BLOCKED_CONFIG_INFEASIBLE
        s_cfg = dict(base, payload_mass_kg=3.2, range_oneway_m=200.0, target_hover_s=60.0, min_twr=1.5)
        pf_cfg = run_preflight_on_spec(s_cfg, catalog=cat)
        self.assertEqual(pf_cfg.status, "BLOCKED")
        self.assertEqual(pf_cfg.details["block_code"], "BLOCKED_CONFIG_INFEASIBLE")
        self.assertGreater(len(pf_cfg.details["feasible_candidates"]), 0)

        # 5) Task infeasible across entire catalog (25 kg payload) -> BLOCKED_TASK_INFEASIBLE (M3 0-round early stop)
        s_task = dict(base, payload_mass_kg=25.0)
        pf_task = run_preflight_on_spec(s_task, catalog=cat)
        self.assertEqual(pf_task.status, "BLOCKED")
        self.assertEqual(pf_task.details["block_code"], "BLOCKED_TASK_INFEASIBLE")
        self.assertEqual(pf_task.details["feasible_candidates"], [])

        # 6) Dynamic trap (Case B: 1.0 kg / 1350 m) is NOT blocked by preflight -> passes to dynamic simulation
        dc_trap = cat.demo_cases["demo_dynamic_trap_4s_x4"]
        pf_trap = run_preflight_on_spec(dc_trap, catalog=cat)
        self.assertIn(pf_trap.status, ("PASS", "WARN"))
        self.assertEqual(pf_trap.blocking_count, 0)

    def test_05_canonical_switch_readback_ids_override_and_5sheet_xlsx(self) -> None:
        pack = MultirotorUavPack()
        cat = load_catalog()
        dc_trap = cat.demo_cases["demo_dynamic_trap_4s_x4"]

        with tempfile.TemporaryDirectory(prefix="v15_m2_ver_") as td:
            root = Path(td)
            pdir = pack.new_project(root / "uav_trap", spec_overrides=dc_trap)
            self.assertEqual(pack.read_spec(pdir).status, "ok")
            self.assertEqual(pack.build_sysml(pdir).status, "ok")
            self.assertEqual(pack.confirm_design(pdir, actor="tester").status, "CONFIRMED")

            # Dynamic trap FAILS on baseline 4S 10in X4 (R2 & R3)
            sim_v1 = pack.run_simulation(pdir, backend="rk4")
            self.assertEqual(sim_v1.status, "FAIL")
            dg_v1 = pack.diagnose(pdir, save=False)
            self.assertIn(dg_v1.root_cause_code, ("UNDERVOLTAGE_DYNAMIC", "SOC_INSUFFICIENT"))
            self.assertIsNotNone(dg_v1.details["minimal_upgrade"])
            # With Step 4 3-kit catalog, X4 + kit_6s_18in_heavy + 6S 10Ah (5.089 kg) is lighter than
            # X6 + kit_6s_15in_medium + 6S 10Ah (5.240 kg); both must appear in feasible_candidates.
            self.assertEqual(dg_v1.details["minimal_upgrade"]["kit_id"], "kit_6s_18in_heavy")
            self.assertEqual(dg_v1.details["minimal_upgrade"]["rotor_config"], "X4")
            self.assertTrue(
                any(
                    c["kit_id"] == "kit_6s_15in_medium" and c["rotor_config"] == "X6"
                    for c in dg_v1.details["feasible_candidates"]
                )
            )

            # 1) External synthetic_fixture IDS override (.json): unconfirmed returns CONFIRMATION_REQUIRED (0 bytes)
            ov_json = root / "synthetic_bat_override.json"
            ov_json.write_text(
                json.dumps(
                    {
                        "fixture_kind": "synthetic_fixture",
                        "source_url": "local://synthetic_4s_low_r_fixture",
                        "units": {
                            "battery": {
                                "rPackOhm": {"value": 0.022, "origin_level": "L2", "origin_ref": "syn_bench_22mohm"},
                                "capacityAh": {"value": 5.5, "origin_level": "L2", "origin_ref": "syn_bench_5p5ah"},
                                "massKg": {"value": 0.50, "origin_level": "L2", "origin_ref": "syn_scale_500g"},
                            },
                            "fc": {
                                "avionicsPowerW": {"value": 7.5, "origin_level": "L2", "origin_ref": "syn_fc_meter"},
                            },
                        },
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            sha_before = hashlib.sha256((pdir / "model.sysml").read_bytes()).hexdigest()
            prev = apply_ids_override(pdir, ov_json, confirm=False)
            self.assertEqual(prev["status"], "CONFIRMATION_REQUIRED")
            self.assertEqual(hashlib.sha256((pdir / "model.sysml").read_bytes()).hexdigest(), sha_before)

            # Confirmed override derives v2, writes SHA-256 receipt, creates NO ids_overrides.json, flips PASS!
            applied = apply_ids_override(pdir, ov_json, confirm=True, actor="qa_engineer")
            self.assertEqual(applied["status"], "ok")
            self.assertEqual(applied["version_id"], "v2")
            self.assertTrue(Path(applied["receipt_path"]).is_file())
            self.assertFalse((pdir / "ids_overrides.json").exists())
            self.assertEqual(read_project_manifest(pdir).metadata["current_version"], "v2")

            # Confirm receipt from v1 is now stale -> simulation refuses until re-confirmed
            stale_sim = pack.run_simulation(pdir, backend="rk4")
            self.assertEqual(stale_sim.status, "CONFIRMATION_REQUIRED")

            self.assertEqual(pack.confirm_design(pdir, actor="qa_engineer").status, "CONFIRMED")
            sim_v2 = pack.run_simulation(pdir, backend="rk4")
            self.assertEqual(sim_v2.status, "PASS", sim_v2.issues)

            # Forbidden redline override via .xlsx must be rejected
            bad_xlsx = root / "bad_override.xlsx"
            wb_b = Workbook()
            ws_b = wb_b.active
            ws_b.append(["unit_id", "field_key", "value", "origin_level", "origin_ref"])
            ws_b.append(["battery", "vCutoffCellV", 3.10, "L2", "illegal_redline"])
            wb_b.save(bad_xlsx)
            bad_res = apply_ids_override(pdir, bad_xlsx, confirm=True)
            self.assertEqual(bad_res["status"], "error")

            # Valid .xlsx override test
            good_xlsx = root / "fc_override.xlsx"
            wb_g = Workbook()
            ws_g = wb_g.active
            ws_g.append(["unit_id", "field_key", "value", "origin_level", "origin_ref"])
            ws_g.append(["META", "fixture_kind", "synthetic_fixture", "", ""])
            ws_g.append(["fc", "avionicsPowerW", 7.2, "L2", "xlsx_bench_meter"])
            wb_g.save(good_xlsx)
            gx_res = apply_ids_override(pdir, good_xlsx, confirm=True)
            self.assertEqual(gx_res["status"], "ok")
            self.assertEqual(gx_res["version_id"], "v3")

            # 2) Canonical single-source-of-truth switch_kit:
            #    fc.avionicsPowerW (7.2, L2) MUST survive kit+battery switch (unchanged unit),
            #    while battery overrides MUST be dropped and logged in version_meta.json!
            sw_kit = switch_kit(pdir, kit_id="kit_6s_15in_medium", battery_id="tattu_plus_6s_10000mah_25c")
            self.assertEqual(sw_kit["status"], "ok")
            self.assertEqual(sw_kit["version_id"], "v4")
            self.assertIn("fc", sw_kit["preserved_overrides"])
            self.assertAlmostEqual(sw_kit["preserved_overrides"]["fc"]["avionicsPowerW"]["value"], 7.2, places=3)
            self.assertIn("battery", sw_kit["dropped_overrides"])
            self.assertFalse((pdir / "ids_overrides.json").exists())

            # R4 threshold auto-synced to 40.0 A for 6S kit!
            st_after_kit = read_back_canonical_state_from_sysml((pdir / "model.sysml").read_text(encoding="utf-8"))
            self.assertAlmostEqual(st_after_kit["derived"]["redlines"]["r4_threshold_a"], 40.0, places=3)
            self.assertAlmostEqual(st_after_kit["derived"]["sim_params"]["p_avionics"], 7.2, places=3)

            # switch_rotor_config -> X6 derives v5, still preserves fc override
            sw_rot = switch_rotor_config(pdir, rotor_config="X6")
            self.assertEqual(sw_rot["version_id"], "v5")
            self.assertEqual(sw_rot["n_rotors"], 6)
            self.assertIn("fc", sw_rot["preserved_overrides"])
            self.assertEqual(list_versions(pdir), ["v1", "v2", "v3", "v4", "v5"])

            self.assertEqual(pack.confirm_design(pdir, actor="qa_engineer").status, "CONFIRMED")
            sim_v5 = pack.run_simulation(pdir, backend="rk4")
            self.assertEqual(sim_v5.status, "PASS", sim_v5.issues)

            # 3) 5-Sheet Excel single-unit IDS delivery export
            er, view, _ = project_and_check_uav_eids(pdir, write_json=True)
            self.assertEqual(er.error_count, 0, er.details)
            assert view is not None
            xlsx_out = export_eids_xlsx(view, pdir / "单机IDS交付表.xlsx")
            wb_out = load_workbook(xlsx_out, data_only=True)
            try:
                self.assertEqual(
                    wb_out.sheetnames,
                    ["单机总览", "单机参数字典", "端口与接口矩阵", "需求与验证追踪", "体检与接口校核"],
                )
                self.assertGreaterEqual(wb_out["单机总览"].max_row, 8)
                self.assertEqual(wb_out["需求与验证追踪"].max_row, 7)  # header + R1..R6
            finally:
                wb_out.close()

    def test_06_modelica_static_override_parity_dynamic_stoptime_and_r6_collapse(self) -> None:
        pack = MultirotorUavPack()
        cat = load_catalog()

        with tempfile.TemporaryDirectory(prefix="v15_m2_mo_") as td:
            # 1) Long-range mission checks dynamic stopTime > 1000s & 100% static model.mo vs override parity
            pdir = pack.new_project(
                Path(td) / "uav_long",
                spec_overrides={
                    "kit_id": "kit_6s_15in_medium",
                    "battery_id": "tattu_plus_6s_10000mah_25c",
                    "rotor_config": "X6",
                    "wheelbase_m": 0.90,
                    "range_oneway_m": 4000.0,
                    "cruise_speed_mps": 8.0,
                    "target_hover_s": 120.0,
                },
            )
            pack.read_spec(pdir)
            pack.build_sysml(pdir)
            pack.confirm_design(pdir, actor="test")
            ma = pack.assemble_modelica(pdir)
            self.assertEqual(ma.status, "PASS", ma.issues)
            assert ma.modelica_path is not None and ma.manifest_path is not None
            manifest = json.loads(ma.manifest_path.read_text(encoding="utf-8"))
            self.assertGreater(manifest["dynamic_stop_time_s"], 1200.0)
            self.assertAlmostEqual(
                manifest["dynamic_stop_time_s"],
                compute_dynamic_stop_time(manifest["base_params"]),
                places=3,
            )
            # Regression guard: fixed 0.05 s sampling prevents peak under-sampling on long missions
            self.assertEqual(manifest["scenarios"]["mission_upper"]["stepSize"], 0.05)
            mo_txt = ma.modelica_path.read_text(encoding="utf-8")
            self.assertIn("sqrt(max(delta, 0.0))", mo_txt)
            self.assertIn("when delta <= 1.0e-3 then", mo_txt)
            ok, mismatches = verify_mo_override_parity(
                mo_txt,
                manifest["base_params"],
            )
            self.assertTrue(ok, mismatches)

            # 2) Collapse probe triggers R6 FAIL even though early collapse leaves soc_end ~ 99.8%
            dc_col = dict(cat.demo_cases["demo_collapse_r6_probe"])
            r_ov = dc_col.pop("override_r_pack_ohm")
            pcol = pack.new_project(Path(td) / "uav_collapse", spec_overrides=dc_col)
            pack.read_spec(pcol)
            pack.build_sysml(pcol)
            ov_f = Path(td) / "high_r.json"
            ov_f.write_text(
                json.dumps({"fixture_kind": "synthetic_fixture", "units": {"battery": {"rPackOhm": r_ov}}}),
                encoding="utf-8",
            )
            self.assertEqual(apply_ids_override(pcol, ov_f, confirm=True)["status"], "ok")
            self.assertEqual(pack.confirm_design(pcol, actor="test").status, "CONFIRMED")
            sim_c = pack.run_simulation(pcol, backend="rk4")
            self.assertEqual(sim_c.status, "FAIL")
            judge_c = json.loads((pcol / "judge.json").read_text(encoding="utf-8"))
            self.assertEqual(judge_c["requirements"]["R6"]["status"], "FAIL")
            self.assertEqual(judge_c["requirements"]["R2"]["status"], "PASS")
            self.assertFalse(judge_c["metrics_by_key"]["mission.completed"])
            # Upper bound collapses near t=0 leaving soc_end ~ 99.8%; conservative worst-case across
            # lower+upper still stays > 50% due to early collapse termination (proving R6 is essential).
            all_sc = judge_c["details"]["all_scenarios"]
            self.assertTrue(all_sc["mission_upper"]["flags"]["voltage_collapsed"])
            self.assertGreater(all_sc["mission_upper"]["soc_end"], 0.90)
            self.assertGreater(judge_c["metrics_by_key"]["battery.soc_end"], 0.50)
            dg_c = pack.diagnose(pcol, save=False)
            self.assertEqual(dg_c.root_cause_code, "VOLTAGE_COLLAPSE")

    def test_07_non_uav_dummy_pack_proves_studio_slot_generality(self) -> None:
        sim_started = threading.Event()
        sim_gate = threading.Event()
        dummy = _ThermalChamberDummyPack(sim_gate=sim_gate, sim_started=sim_started)
        self.assertIsInstance(dummy, StudioExtensionPack)

        with tempfile.TemporaryDirectory(prefix="v15_m2_dummy_studio_") as td:
            proj = dummy.new_project(Path(td) / "chamber_proj")
            adapter = GenericSysmlStudioAdapter(pack=dummy)

            with GenericStudioServer(proj, adapter=adapter, port=0) as srv:
                # 1) /api/state exposes generic studio_actions and empty studio_artifacts initially
                c0, st0 = _http_json(srv.base_url, "/api/state")
                self.assertEqual(c0, 200)
                self.assertEqual([a["id"] for a in st0["studio_actions"]], ["set_heater_tier", "confirm_design"])
                self.assertEqual(st0["studio_artifacts"], [])
                self.assertFalse(st0["judge_stale"])

                # 2) POST /api/simulate rejects overrides with HTTP 400
                c_ov, _ = _http_json(srv.base_url, "/api/simulate", method="POST", body={"overrides": {"powerW": 999}})
                self.assertEqual(c_ov, 400)

                # 3) Unconfirmed simulation returns CONFIRMATION_REQUIRED (does NOT auto-confirm)
                sim_gate.set()
                c_unconf, r_unconf = _http_json(srv.base_url, "/api/simulate", method="POST", body={})
                self.assertEqual(c_unconf, 200)
                self.assertEqual(r_unconf["status"], "CONFIRMATION_REQUIRED")
                self.assertEqual(r_unconf["confirmation"]["confirm_action_id"], "confirm_design")

                # 4) Human clicks confirm via POST /api/action -> simulation runs -> artifact appears
                c_cf, r_cf = _http_json(
                    srv.base_url,
                    "/api/action",
                    method="POST",
                    body={
                        "action_id": "confirm_design",
                        "params": {"actor": "studio_user"},
                        "expected_sha256": st0["source_sha256"],
                    },
                )
                self.assertEqual(c_cf, 200, r_cf)

                c_sim, r_sim = _http_json(srv.base_url, "/api/simulate", method="POST", body={})
                self.assertEqual(c_sim, 200, r_sim)
                self.assertEqual(r_sim["status"], "PASS")
                self.assertEqual(len(r_sim["state"]["studio_artifacts"]), 1)
                self.assertFalse(r_sim["state"]["judge_stale"])

                # 5) GET /api/artifact/<id> serves SVG with strict security headers; traversal rejected
                c_art, hdrs, raw_art = _http_req(srv.base_url, "/api/artifact/thermal_curve")
                self.assertEqual(c_art, 200)
                self.assertIn("image/svg+xml", hdrs["content-type"])
                self.assertEqual(hdrs["cache-control"], "no-store")
                self.assertEqual(hdrs["x-content-type-options"], "nosniff")
                self.assertEqual(hdrs["content-security-policy"], "default-src 'none'; style-src 'unsafe-inline'")
                self.assertIn(b"68.5C", raw_art)

                c_trav, _, _ = _http_req(srv.base_url, "/api/artifact/..%2Fmodel.sysml")
                self.assertEqual(c_trav, 400)
                c_miss, _, _ = _http_req(srv.base_url, "/api/artifact/nonexistent")
                self.assertEqual(c_miss, 404)

                # 6) POST /api/action mutates model -> clears undo stack + sets judge_stale=True
                c_act, r_act = _http_json(
                    srv.base_url,
                    "/api/action",
                    method="POST",
                    body={
                        "action_id": "set_heater_tier",
                        "params": {"power_w": "800.0"},
                        "expected_sha256": r_sim["state"]["source_sha256"],
                    },
                )
                self.assertEqual(c_act, 200, r_act)
                self.assertTrue(r_act["state"]["judge_stale"])
                self.assertTrue(r_act["state"]["judge_overlay"]["stale"])
                self.assertFalse(r_act["state"]["history"]["can_undo"])

                # 7) While simulation holds _sim_lock, POST /api/action MUST return 409 Conflict
                sim_started.clear()
                sim_gate.clear()
                t = threading.Thread(
                    target=lambda: _http_json(srv.base_url, "/api/simulate", method="POST", body={}),
                    daemon=True,
                )
                t.start()
                self.assertTrue(sim_started.wait(timeout=5.0))
                c_busy, _ = _http_json(
                    srv.base_url,
                    "/api/action",
                    method="POST",
                    body={
                        "action_id": "confirm_design",
                        "params": {"actor": "studio_user"},
                        "expected_sha256": r_act["state"]["source_sha256"],
                    },
                )
                self.assertEqual(c_busy, 409)
                sim_gate.set()
                t.join(timeout=5.0)

            # 8) Readonly Studio mode still serves GET /api/artifact/<id> while blocking POST /api/action (403)
            with GenericStudioServer(proj, adapter=adapter, port=0, readonly=True) as ro_srv:
                c_ro_art, _, _ = _http_req(ro_srv.base_url, "/api/artifact/thermal_curve")
                self.assertEqual(c_ro_art, 200)
                c_ro_act, _ = _http_json(
                    ro_srv.base_url,
                    "/api/action",
                    method="POST",
                    body={"action_id": "confirm_design", "params": {}},
                )
                self.assertEqual(c_ro_act, 403)

    def test_08_uav_studio_e2e_edit_fail_upgrade_flip_green_and_redline_readonly(self) -> None:
        pack = MultirotorUavPack()
        with tempfile.TemporaryDirectory(prefix="v15_m2_uav_studio_") as td:
            pdir = pack.new_project(Path(td) / "uav_studio_demo")
            pack.read_spec(pdir)
            pack.build_sysml(pdir)

            adapter = GenericSysmlStudioAdapter(pack=pack)
            with GenericStudioServer(pdir, adapter=adapter, port=0) as srv:
                # 1) Redlines (battery.vCutoffCellV) and library curve/kit defaults are read-only in Studio!
                c0, st0 = _http_json(srv.base_url, "/api/state")
                self.assertEqual(c0, 200)
                by_path = {s["path"]: s for s in st0["editable_scalars"]}
                for ro_key in ("battery.vCutoffCellV", "motorGroup.c0W", "motorGroup.kitId", "battery.batteryId"):
                    self.assertIn(ro_key, by_path)
                    self.assertFalse(by_path[ro_key]["editable"], f"{ro_key} must be read-only in Studio")

                c_ro_redline, _ = _http_json(
                    srv.base_url,
                    "/api/patch",
                    method="POST",
                    body={
                        "edits": [{"path": "battery.vCutoffCellV", "new_value": 3.0}],
                        "expected_sha256": st0["source_sha256"],
                        "unlock_confirmed": True,
                    },
                )
                self.assertEqual(c_ro_redline, 400)

                # 2) Initial confirm + simulate -> PASS + offline flight_profile.svg served via /api/artifact/
                c_cf0, _ = _http_json(
                    srv.base_url,
                    "/api/action",
                    method="POST",
                    body={"action_id": "confirm_design", "params": {"actor": "studio_user"}, "expected_sha256": st0["source_sha256"]},
                )
                self.assertEqual(c_cf0, 200)
                c_s0, r_s0 = _http_json(srv.base_url, "/api/simulate", method="POST", body={})
                self.assertEqual(c_s0, 200, r_s0)
                self.assertEqual(r_s0["status"], "PASS")
                self.assertEqual(r_s0["state"]["judge_overlay"]["counts"]["PASS"], 6)
                c_svg, hdrs_svg, bytes_svg = _http_req(srv.base_url, "/api/artifact/flight_profile")
                self.assertEqual(c_svg, 200)
                self.assertIn("image/svg+xml", hdrs_svg["content-type"])
                self.assertIn(b"<svg", bytes_svg)

                # 3) User edits payload (0.30 -> 1.00) & range (600 -> 1350) & cruise speed (8 -> 9) in Studio -> judge_stale=True
                c_p, r_p = _http_json(
                    srv.base_url,
                    "/api/patch",
                    method="POST",
                    body={
                        "edits": [
                            {"path": "Mission.payloadMassKg", "new_value": 1.00},
                            {"path": "Mission.rangeOnewayM", "new_value": 1350.0},
                            {"path": "Mission.cruiseSpeedMps", "new_value": 9.0},
                        ],
                        "expected_sha256": r_s0["state"]["source_sha256"],
                        "unlock_confirmed": True,
                    },
                )
                self.assertEqual(c_p, 200, r_p)
                self.assertTrue(r_p["state"]["judge_stale"])

                # 4) Trigger simulate -> CONFIRMATION_REQUIRED -> human confirms -> dynamic FAIL!
                c_req, r_req = _http_json(srv.base_url, "/api/simulate", method="POST", body={})
                self.assertEqual(c_req, 200)
                self.assertEqual(r_req["status"], "CONFIRMATION_REQUIRED")

                c_cf1, _ = _http_json(
                    srv.base_url,
                    "/api/action",
                    method="POST",
                    body={"action_id": "confirm_design", "params": {"actor": "studio_user"}, "expected_sha256": r_p["source_sha256"]},
                )
                self.assertEqual(c_cf1, 200)
                c_s1, r_s1 = _http_json(srv.base_url, "/api/simulate", method="POST", body={})
                self.assertEqual(c_s1, 200)
                self.assertEqual(r_s1["status"], "FAIL")
                self.assertGreater(r_s1["state"]["judge_overlay"]["counts"]["FAIL"], 0)

                # 5) Switch kit to 6S 15in + switch rotor to X6 via Studio controlled actions -> confirm -> FLIP GREEN PASS!
                c_sk, r_sk = _http_json(
                    srv.base_url,
                    "/api/action",
                    method="POST",
                    body={
                        "action_id": "switch_kit",
                        "params": {"kit_id": "kit_6s_15in_medium", "battery_id": "tattu_plus_6s_10000mah_25c"},
                        "expected_sha256": r_s1["state"]["source_sha256"],
                    },
                )
                self.assertEqual(c_sk, 200, r_sk)
                c_sr, r_sr = _http_json(
                    srv.base_url,
                    "/api/action",
                    method="POST",
                    body={
                        "action_id": "switch_rotor_config",
                        "params": {"rotor_config": "X6"},
                        "expected_sha256": r_sk["state"]["source_sha256"],
                    },
                )
                self.assertEqual(c_sr, 200, r_sr)

                c_cf2, _ = _http_json(
                    srv.base_url,
                    "/api/action",
                    method="POST",
                    body={"action_id": "confirm_design", "params": {"actor": "studio_user"}, "expected_sha256": r_sr["state"]["source_sha256"]},
                )
                self.assertEqual(c_cf2, 200)
                c_s2, r_s2 = _http_json(srv.base_url, "/api/simulate", method="POST", body={})
                self.assertEqual(c_s2, 200, r_s2)
                self.assertEqual(r_s2["status"], "PASS")
                self.assertEqual(r_s2["state"]["judge_overlay"]["overall_status"], "PASS")
                self.assertEqual(r_s2["state"]["judge_overlay"]["counts"]["PASS"], 6)
                self.assertFalse(r_s2["state"]["judge_stale"])

    def test_09_v15_cli_routing_chat_shell_and_zero_leakage_guards(self) -> None:
        reg = create_default_registry()
        self.assertIn("multirotor_uav", reg.domain_ids())
        self.assertIn("stair_climber", reg.domain_ids())

        with tempfile.TemporaryDirectory(prefix="v15_m2_cli_") as td:
            pdir = Path(td) / "cli_uav"
            pack = reg.get("multirotor_uav")
            pack.new_project(pdir)

            buf = StringIO()
            with redirect_stdout(buf):
                self.assertEqual(v15.main(["domains", "--json"], registry=reg), 0)
                self.assertEqual(v15.main(["read", str(pdir), "--json"], registry=reg), 0)
                self.assertEqual(v15.main(["preflight", str(pdir), "--json"], registry=reg), 0)
                self.assertEqual(v15.main(["build-sysml", str(pdir), "--json"], registry=reg), 0)
                self.assertEqual(v15.main(["confirm", str(pdir), "--actor", "cli_test", "--json"], registry=reg), 0)
                self.assertEqual(v15.main(["simulate", str(pdir), "--backend", "rk4", "--json"], registry=reg), 0)
                self.assertEqual(v15.main(["eids-xlsx", str(pdir), "--json"], registry=reg), 0)
                self.assertEqual(v15.main(["diagnose", str(pdir), "--json"], registry=reg), 0)
                self.assertEqual(v15.main(["switch-kit", str(pdir), "--kit", "kit_6s_15in_medium", "--json"], registry=reg), 0)
                self.assertEqual(v15.main(["switch-rotor", str(pdir), "--config", "X6", "--json"], registry=reg), 0)
            self.assertTrue((pdir / "单机IDS交付表.xlsx").is_file())

            # Test offline 1-9 chat shell with scripted inputs
            scripted = iter(["1", "2", "3", "4", "7", "8", "q"])
            shell = MultirotorChatShell(pack, pdir, input_fn=lambda _prompt: next(scripted))
            cbuf = StringIO()
            with redirect_stdout(cbuf):
                rc = shell.run()
            self.assertEqual(rc, 0)
            self.assertIn("V15 多旋翼无人机交互工作台", cbuf.getvalue())

        # Static isolation checks:
        # 1) packs/multirotor_uav has ZERO static or dynamic imports of v14_*, week14, week15 (AST check)
        uav_dir = WEEK16_DIR / "packs" / "multirotor_uav"
        forbidden_mod = re.compile(r"(?:^|\.)(?:v14_|week14\b|week15\b)")
        for py in uav_dir.rglob("*.py"):
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertNotRegex(
                            alias.name,
                            forbidden_mod,
                            f"{py.name} must not import {alias.name}",
                        )
                elif isinstance(node, ast.ImportFrom):
                    mod_name = node.module or ""
                    self.assertNotRegex(
                        mod_name,
                        forbidden_mod,
                        f"{py.name} must not import from {mod_name}",
                    )
                    for alias in node.names:
                        self.assertNotRegex(
                            alias.name,
                            forbidden_mod,
                            f"{py.name} must not import symbol {alias.name}",
                        )
                elif isinstance(node, ast.Call):
                    fn = node.func
                    fn_name = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else "")
                    if fn_name in ("__import__", "import_module") and node.args:
                        arg0 = node.args[0]
                        if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                            self.assertNotRegex(
                                arg0.value,
                                forbidden_mod,
                                f"{py.name} must not dynamically import {arg0.value}",
                            )

        # 2) mbse_core/ and studio_assets/v15/ have ZERO UAV-specific logic
        uav_leak_re = re.compile(
            r"\b(?:multirotor_uav|switch_kit|switch_rotor|kit_4s|kit_6s|flight_profile"
            r"|rotor_config|wheelbaseM|propGroup|escGroup|motorGroup|tip_clearance)\b"
        )
        for root_check in (WEEK16_DIR / "mbse_core", WEEK16_DIR / "studio_assets" / "v15"):
            for f in root_check.rglob("*"):
                if f.is_file() and f.suffix in (".py", ".js", ".html", ".css"):
                    self.assertNotRegex(
                        f.read_text(encoding="utf-8"),
                        uav_leak_re,
                        f"UAV-specific logic leaked into shared core file: {f}",
                    )

        # 3) studio_assets/v15/app.js passes node --check
        proc = subprocess.run(
            ["node", "--check", str(WEEK16_DIR / "studio_assets" / "v15" / "app.js")],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_10_step4_zero_code_expansion_3kits_5lipo_full_pipeline(self) -> None:
        """Verify Step 4 data-only kits.json expansion (3 kits + 5 LiPo) works end-to-end."""
        from packs.multirotor_uav.catalog import scan_discrete_feasible_space

        cat = load_catalog()
        # 1) Frozen L0 SHA-256 unchanged & expanded menu complete
        self.assertEqual(
            cat.frozen_l0_sha256,
            "94bd4e68ed36a61f9eaff6032d8bbc759e2cf412c32b826ccdf15178b097aed9",
        )
        self.assertEqual(
            set(cat.list_kit_ids()),
            {"kit_4s_10in_light", "kit_6s_15in_medium", "kit_6s_18in_heavy"},
        )
        self.assertEqual(
            set(cat.list_battery_ids()),
            {
                "tattu_4s_3700mah_45c",
                "gens_ace_4s_5000mah_45c",
                "tattu_plus_6s_10000mah_25c",
                "tattu_6s_16000mah_30c",
                "tattu_6s_22000mah_30c",
            },
        )
        # Strict chemistry=LiPo and 4S/6S coverage
        cells_by_bat = {bid: int(b["cells"]) for bid, b in cat.batteries_by_id.items()}
        for bid, bat in cat.batteries_by_id.items():
            self.assertEqual(bat["chemistry"], "LiPo", f"{bid} must be LiPo")
            self.assertTrue(bat["primary_urls"])
            self.assertTrue(bat["verified_date"])
        self.assertEqual(sum(1 for c in cells_by_bat.values() if c == 4), 2)
        self.assertEqual(sum(1 for c in cells_by_bat.values() if c == 6), 3)

        # Tier 3 kit metadata & NNLS LOOCV <= 5%
        kit3 = cat.get_kit("kit_6s_18in_heavy")
        fit3 = cat.kit_fits["kit_6s_18in_heavy"]
        self.assertEqual(int(kit3["tier_rank"]), 3)
        self.assertEqual(int(kit3["rated_cells"]), 6)
        self.assertEqual(kit3["l1_coverage"], "motor_prop_esc_L1_pdb_airframe_L0")
        self.assertEqual(kit3["whole_aircraft_benchmark"], "none_component_level_only")
        self.assertGreaterEqual(fit3["point_count"], 7)
        self.assertTrue(fit3["loocv_passed"])
        self.assertLessEqual(fit3["loocv_interior_max_rel_err_pct"], 5.0)
        self.assertLessEqual(fit3["loocv_all_max_rel_err_pct"], 5.0)

        # 2) Unified interface rule: pack-level pulse current on X6 (123 A vs 90 A / 130 A)
        base = default_spec_values(cat)
        pf_x6_16 = run_preflight_on_spec(
            dict(
                base,
                rotor_config="X6",
                kit_id="kit_6s_18in_heavy",
                battery_id="tattu_6s_16000mah_30c",
                wheelbase_m=1.10,
                payload_mass_kg=2.5,
            ),
            catalog=cat,
        )
        self.assertEqual(pf_x6_16.status, "BLOCKED")
        self.assertEqual(pf_x6_16.details["block_code"], "BLOCKED_INTERFACE")
        self.assertTrue(any("EIDS-03-CURR" in iss for iss in pf_x6_16.issues))

        pf_x6_22 = run_preflight_on_spec(
            dict(
                base,
                rotor_config="X6",
                kit_id="kit_6s_18in_heavy",
                battery_id="tattu_6s_22000mah_30c",
                wheelbase_m=1.10,
                payload_mass_kg=2.5,
                range_oneway_m=2000.0,
                target_hover_s=300.0,
                cruise_speed_mps=9.0,
            ),
            catalog=cat,
        )
        self.assertEqual(pf_x6_22.status, "PASS", pf_x6_22.issues)
        self.assertEqual(pf_x6_22.warning_count, 0)

        # 3) Fast-screening feasibility scan demonstrates expanded mission envelopes
        #    3a) Heavy long-range mission: ONLY kit_6s_18in_heavy + 16Ah/22Ah solves it
        lr_cands = scan_discrete_feasible_space(
            cat,
            payload_mass_kg=1.5,
            range_oneway_m=3500.0,
            cruise_alt_m=40.0,
            target_hover_s=300.0,
            cruise_speed_mps=9.0,
            min_twr=2.0,
            min_soc_end=0.2,
            v_cutoff_cell_v=3.5,
            use_dynamic_rk4=True,
        )
        self.assertGreaterEqual(len(lr_cands), 2)
        self.assertTrue(all(c["kit_id"] == "kit_6s_18in_heavy" for c in lr_cands))
        self.assertEqual(lr_cands[0]["battery_id"], "tattu_6s_16000mah_30c")
        self.assertEqual(lr_cands[0]["rotor_config"], "X4")

        #    3b) Light agile 4S mission: new 4S 3700mAh wins as lightest feasible pack
        light_cands = scan_discrete_feasible_space(
            cat,
            payload_mass_kg=0.15,
            range_oneway_m=300.0,
            cruise_alt_m=25.0,
            target_hover_s=120.0,
            cruise_speed_mps=7.0,
            min_twr=2.0,
            min_soc_end=0.2,
            v_cutoff_cell_v=3.5,
            use_dynamic_rk4=True,
        )
        self.assertGreater(len(light_cands), 0)
        self.assertEqual(light_cands[0]["kit_id"], "kit_4s_10in_light")
        self.assertEqual(light_cands[0]["battery_id"], "tattu_4s_3700mah_45c")

        # 4) Full end-to-end pipeline on Tier 3 heavy-lift X6 + 22Ah + Excel catalog sheet + Studio actions
        pack = MultirotorUavPack()
        with tempfile.TemporaryDirectory(prefix="v15_m2_step4_") as td:
            root = Path(td)
            p_heavy = pack.new_project(
                root / "uav_heavy_x6",
                spec_overrides={
                    "kit_id": "kit_6s_18in_heavy",
                    "battery_id": "tattu_6s_22000mah_30c",
                    "rotor_config": "X6",
                    "wheelbase_m": 1.10,
                    "payload_mass_kg": 2.5,
                    "range_oneway_m": 2000.0,
                    "cruise_alt_m": 40.0,
                    "target_hover_s": 300.0,
                    "cruise_speed_mps": 9.0,
                },
            )
            # Excel reference sheet automatically lists all 3 kits & 5 batteries
            wb = load_workbook(p_heavy / SPEC_XLSX_FILENAME, data_only=True)
            try:
                ws_ref = wb["可选菜单参考"]
                ref_vals = [
                    str(ws_ref.cell(r, 2).value or "")
                    for r in range(2, ws_ref.max_row + 1)
                ]
                self.assertIn("kit_6s_18in_heavy", ref_vals)
                self.assertIn("tattu_4s_3700mah_45c", ref_vals)
                self.assertIn("tattu_6s_16000mah_30c", ref_vals)
                self.assertIn("tattu_6s_22000mah_30c", ref_vals)
            finally:
                wb.close()

            self.assertEqual(pack.read_spec(p_heavy).status, "ok")
            self.assertEqual(pack.preflight(p_heavy).status, "PASS")
            bs = pack.build_sysml(p_heavy)
            self.assertEqual(bs.status, "ok")
            self.assertEqual(bs.parse_mode, "SLL")

            st_heavy = read_back_canonical_state_from_sysml((p_heavy / "model.sysml").read_text(encoding="utf-8"))
            self.assertAlmostEqual(st_heavy["derived"]["redlines"]["r4_threshold_a"], 60.0, places=3)

            eids_res = pack.build_eids(p_heavy)
            self.assertEqual(eids_res.status, "PASS", eids_res.details)
            self.assertEqual(eids_res.error_count, 0)
            self.assertEqual(eids_res.warn_count, 0)

            self.assertEqual(pack.confirm_design(p_heavy, actor="step4_qa").status, "CONFIRMED")
            ma = pack.assemble_modelica(p_heavy)
            self.assertEqual(ma.status, "PASS", ma.issues)
            assert ma.modelica_path is not None and ma.manifest_path is not None
            man = json.loads(ma.manifest_path.read_text(encoding="utf-8"))
            ok_par, mism = verify_mo_override_parity(
                ma.modelica_path.read_text(encoding="utf-8"),
                man["base_params"],
            )
            self.assertTrue(ok_par, mism)

            sim_h = pack.run_simulation(p_heavy, backend="rk4")
            self.assertEqual(sim_h.status, "PASS", sim_h.issues)
            dg_h = pack.diagnose(p_heavy, save=False)
            self.assertEqual(dg_h.root_cause_code, "PASS_COMPLETE")

            # Studio actions automatically surface all 3 kits & 5 batteries (0 UI/core code edits)
            actions = {a["id"]: a for a in pack.list_studio_actions(p_heavy)}
            kit_opts = {o["value"] for o in actions["switch_kit"]["params"][0]["options"]}
            bat_opts = {o["value"] for o in actions["switch_kit"]["params"][1]["options"] if o["value"]}
            self.assertEqual(kit_opts, set(cat.list_kit_ids()))
            self.assertEqual(bat_opts, set(cat.list_battery_ids()))

            # 5) Gear-shift derivation: Kit 2 X6 FAILS 1.5kg/3500m/300s -> switch_kit to Tier 3 + 16Ah -> PASS!
            p_lr = pack.new_project(
                root / "uav_lr_upgrade",
                spec_overrides={
                    "kit_id": "kit_6s_15in_medium",
                    "battery_id": "tattu_plus_6s_10000mah_25c",
                    "rotor_config": "X4",
                    "wheelbase_m": 0.68,
                    "payload_mass_kg": 1.5,
                    "range_oneway_m": 3500.0,
                    "cruise_alt_m": 40.0,
                    "target_hover_s": 300.0,
                    "cruise_speed_mps": 9.0,
                },
            )
            self.assertEqual(pack.read_spec(p_lr).status, "ok")
            self.assertEqual(pack.build_sysml(p_lr).status, "ok")
            self.assertEqual(pack.confirm_design(p_lr, actor="step4_qa").status, "CONFIRMED")
            sim_lr_v1 = pack.run_simulation(p_lr, backend="rk4")
            self.assertEqual(sim_lr_v1.status, "FAIL")
            dg_lr_v1 = pack.diagnose(p_lr, save=False)
            self.assertEqual(dg_lr_v1.details["minimal_upgrade"]["kit_id"], "kit_6s_18in_heavy")
            self.assertEqual(dg_lr_v1.details["minimal_upgrade"]["battery_id"], "tattu_6s_16000mah_30c")

            sw = switch_kit(p_lr, kit_id="kit_6s_18in_heavy", battery_id="tattu_6s_16000mah_30c")
            self.assertEqual(sw["status"], "ok")
            self.assertEqual(sw["version_id"], "v2")
            self.assertEqual(pack.build_eids(p_lr).error_count, 0)
            self.assertEqual(pack.confirm_design(p_lr, actor="step4_qa").status, "CONFIRMED")
            sim_lr_v2 = pack.run_simulation(p_lr, backend="rk4")
            self.assertEqual(sim_lr_v2.status, "PASS", sim_lr_v2.issues)

            # 6) New light 4S 3700mAh battery full build + eIDS + RK4 PASS
            p_light = pack.new_project(
                root / "uav_light_4s3700",
                spec_overrides={
                    "kit_id": "kit_4s_10in_light",
                    "battery_id": "tattu_4s_3700mah_45c",
                    "rotor_config": "X4",
                    "wheelbase_m": 0.48,
                    "payload_mass_kg": 0.15,
                    "range_oneway_m": 300.0,
                    "cruise_alt_m": 25.0,
                    "target_hover_s": 120.0,
                    "cruise_speed_mps": 7.0,
                },
            )
            self.assertEqual(pack.read_spec(p_light).status, "ok")
            self.assertEqual(pack.build_sysml(p_light).status, "ok")
            self.assertEqual(pack.build_eids(p_light).status, "PASS")
            self.assertEqual(pack.confirm_design(p_light, actor="step4_qa").status, "CONFIRMED")
            self.assertEqual(pack.run_simulation(p_light, backend="rk4").status, "PASS")


if __name__ == "__main__":
    unittest.main()
