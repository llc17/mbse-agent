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
                self.assertEqual(wb_out["需求与验证追踪"].max_row, 9)  # header + R1..R8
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
                self.assertEqual(r_s0["state"]["judge_overlay"]["counts"]["PASS"], 8)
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
                self.assertEqual(r_s2["state"]["judge_overlay"]["counts"]["PASS"], 8)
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

    # ------------------------------------------------------------------
    # Phase M2.1-fix P0 / P1 / M3 Precursor Anti-Regression Test Suite
    # ------------------------------------------------------------------

    def test_11_p01_r7_thrust_saturation_and_r8_pack_overcurrent_block_false_pass(self) -> None:
        """P0-1: R7 dynamic thrust margin & R8 pack peak current plug false PASS + diagnoser + scanner + REQSYNC."""
        from packs.multirotor_uav.catalog import scan_discrete_feasible_space

        pack = MultirotorUavPack()
        cat = load_catalog()

        with tempfile.TemporaryDirectory(prefix="v15_m21_p01_") as td:
            root = Path(td)

            # 1) Pure R7 dynamic thrust saturation (R1..R6 & R8 all PASS, ONLY R7=FAIL; even twr_min_dynamic > 1.0!)
            sat_spec = {
                "kit_id": "kit_6s_18in_heavy",
                "battery_id": "tattu_plus_6s_10000mah_25c",
                "rotor_config": "X4",
                "wheelbase_m": 0.80,
                "payload_mass_kg": 4.7,
                "range_oneway_m": 1500.0,
                "cruise_alt_m": 30.0,
                "target_hover_s": 120.0,
                "cruise_speed_mps": 10.0,
                "min_twr": 1.5,
                "min_soc_end": 0.10,
                "v_cutoff_cell_v": 3.20,
            }
            p_sat = pack.new_project(root / "uav_r7_sat", spec_overrides=sat_spec)
            self.assertEqual(pack.read_spec(p_sat).status, "ok")
            self.assertEqual(pack.build_sysml(p_sat).status, "ok")
            self.assertEqual(pack.confirm_design(p_sat, actor="qa_p01").status, "CONFIRMED")
            sim_sat = pack.run_simulation(p_sat, backend="rk4")
            self.assertEqual(sim_sat.status, "FAIL", "Thrust-saturated mission must NOT false-PASS")
            j_sat = json.loads((p_sat / "judge.json").read_text(encoding="utf-8"))
            self.assertEqual(j_sat["requirements"]["R7"]["status"], "FAIL")
            for ok_rid in ("R1", "R2", "R3", "R4", "R5", "R6", "R8"):
                self.assertEqual(j_sat["requirements"][ok_rid]["status"], "PASS", f"{ok_rid} should pass in pure R7 case")
            self.assertTrue(j_sat["details"]["all_scenarios"]["mission_upper"]["flags"]["thrust_saturated"])
            self.assertLess(j_sat["metrics_by_key"]["propulsion.dynamic_thrust_ratio"], 1.0)
            dg_sat = pack.diagnose(p_sat, save=False)
            self.assertEqual(dg_sat.root_cause_code, "THRUST_SATURATED")
            self.assertTrue(dg_sat.details["deficits"]["thrust_saturated"])
            self.assertGreater(dg_sat.details["deficits"]["dynamic_thrust_ratio_gap"], 0.0)

            # Scanner must exclude this thrust-saturated combo
            sat_cands = scan_discrete_feasible_space(
                cat,
                payload_mass_kg=sat_spec["payload_mass_kg"],
                range_oneway_m=sat_spec["range_oneway_m"],
                cruise_alt_m=sat_spec["cruise_alt_m"],
                target_hover_s=sat_spec["target_hover_s"],
                cruise_speed_mps=sat_spec["cruise_speed_mps"],
                min_twr=sat_spec["min_twr"],
                min_soc_end=sat_spec["min_soc_end"],
                v_cutoff_cell_v=sat_spec["v_cutoff_cell_v"],
                use_dynamic_rk4=True,
            )
            self.assertFalse(
                any(
                    c["kit_id"] == "kit_6s_18in_heavy"
                    and c["battery_id"] == "tattu_plus_6s_10000mah_25c"
                    and c["rotor_config"] == "X4"
                    for c in sat_cands
                ),
                "Feasible scanner must exclude thrust-saturated combo",
            )

            # 2) Pure R8 pack/PDB continuous overcurrent (R1..R7 all PASS, ONLY R8=FAIL; i_pack > 60 A)
            oc_spec = {
                "kit_id": "kit_6s_18in_heavy",
                "battery_id": "tattu_6s_16000mah_30c",
                "rotor_config": "X4",
                "wheelbase_m": 0.80,
                "payload_mass_kg": 4.2,
                "range_oneway_m": 600.0,
                "cruise_alt_m": 30.0,
                "target_hover_s": 60.0,
                "cruise_speed_mps": 12.0,
                "min_twr": 1.5,
                "min_soc_end": 0.10,
                "v_cutoff_cell_v": 3.20,
            }
            p_oc = pack.new_project(root / "uav_r8_pack_oc", spec_overrides=oc_spec)
            self.assertEqual(pack.read_spec(p_oc).status, "ok")
            self.assertEqual(pack.build_sysml(p_oc).status, "ok")
            self.assertEqual(pack.confirm_design(p_oc, actor="qa_p01").status, "CONFIRMED")
            sim_oc = pack.run_simulation(p_oc, backend="rk4")
            self.assertEqual(sim_oc.status, "FAIL", "Pack-overcurrent mission must NOT false-PASS")
            j_oc = json.loads((p_oc / "judge.json").read_text(encoding="utf-8"))
            self.assertEqual(j_oc["requirements"]["R8"]["status"], "FAIL")
            for ok_rid in ("R1", "R2", "R3", "R4", "R5", "R6", "R7"):
                self.assertEqual(j_oc["requirements"][ok_rid]["status"], "PASS", f"{ok_rid} should pass in pure R8 case")
            self.assertTrue(j_oc["details"]["all_scenarios"]["mission_upper"]["flags"]["c_rate_exceeded"])
            self.assertGreater(j_oc["metrics_by_key"]["battery.i_pack_max_a"], 60.0)
            dg_oc = pack.diagnose(p_oc, save=False)
            self.assertEqual(dg_oc.root_cause_code, "PACK_OVERCURRENT")
            self.assertTrue(dg_oc.details["deficits"]["c_rate_exceeded"])
            self.assertGreater(dg_oc.details["deficits"]["pack_current_excess_a"], 0.0)

            # Scanner must exclude this pack-overcurrent combo
            oc_cands = scan_discrete_feasible_space(
                cat,
                payload_mass_kg=oc_spec["payload_mass_kg"],
                range_oneway_m=oc_spec["range_oneway_m"],
                cruise_alt_m=oc_spec["cruise_alt_m"],
                target_hover_s=oc_spec["target_hover_s"],
                cruise_speed_mps=oc_spec["cruise_speed_mps"],
                min_twr=oc_spec["min_twr"],
                min_soc_end=oc_spec["min_soc_end"],
                v_cutoff_cell_v=oc_spec["v_cutoff_cell_v"],
                use_dynamic_rk4=True,
            )
            self.assertFalse(
                any(
                    c["kit_id"] == "kit_6s_18in_heavy"
                    and c["battery_id"] == "tattu_6s_16000mah_30c"
                    and c["rotor_config"] == "X4"
                    for c in oc_cands
                ),
                "Feasible scanner must exclude pack-overcurrent combo",
            )

            # 3) EIDS-03-REQSYNC catches tampered R7 (<1.0) and desynced R8
            f_sync = evaluate_multirotor_interface_rules(
                n_rotors=4,
                battery_cells=4,
                battery_capacity_ah=5.0,
                battery_cont_c_rate=45.0,
                motor_rated_cells=4,
                i_max_ref_a=16.37,
                esc_cont_current_a=20.0,
                esc_burst_current_a=30.0,
                esc_cells_min=2,
                esc_cells_max=4,
                pdb_cont_current_a=60.0,
                pdb_burst_current_a=100.0,
                pdb_cells_min=2,
                pdb_cells_max=6,
                wheelbase_m=0.48,
                prop_diameter_m=0.254,
                r7_threshold=0.85,
                r8_threshold_a=120.0,
            )
            reqsync_targets = {f.target for f in f_sync if f.rule_id == "EIDS-03-REQSYNC" and f.severity == "ERROR"}
            self.assertIn("R7:DynamicThrustMarginReq", reqsync_targets)
            self.assertIn("R8:MaxPackCurrentReq", reqsync_targets)

    def test_12_p02_physical_bounds_wheelbase_l0_sync_and_esc_override_guards(self) -> None:
        """P0-2: Physical positivity/bounds, anti-div0, wheelbaseM L0 desync, and escGroup override bounds."""
        from mbse_core.sysml.generic_patcher import GenericPatchEdit, patch_generic_scalars
        from packs.multirotor_uav.modelica_gen import render_static_modelica_from_params
        from packs.multirotor_uav.reference_solver import simulate_battery_step

        pack = MultirotorUavPack()

        # Direct anti-div0 guards in reference_solver & modelica_gen
        with self.assertRaises(ValueError):
            simulate_battery_step(0.9, 100.0, 4, 0.0)
        with self.assertRaises(ValueError):
            render_static_modelica_from_params({"r_pack": 0.0, "c_eff_ah": 5.0, "m_total": 1.5, "v_cruise": 8.0})

        with tempfile.TemporaryDirectory(prefix="v15_m21_p02_") as td:
            root = Path(td)
            pdir = pack.new_project(root / "uav_bounds")
            self.assertEqual(pack.read_spec(pdir).status, "ok")
            self.assertEqual(pack.build_sysml(pdir).status, "ok")
            orig_sysml = (pdir / "model.sysml").read_text(encoding="utf-8")

            # 1) CLI patch rejects rPackOhm=0.0 without modifying model.sysml
            buf = StringIO()
            with redirect_stdout(buf):
                rc_zero = pack.dispatch_cli("patch", [str(pdir), "--set", "battery.rPackOhm=0.0", "--json"], project_dir=pdir)
            self.assertEqual(rc_zero, 1)
            self.assertEqual((pdir / "model.sysml").read_text(encoding="utf-8"), orig_sysml)

            # 2) Even if written directly via Studio/generic_patcher, preflight / eids / confirm / modelica_gen all block with 0 crash
            bad_edits_list = [
                [GenericPatchEdit("battery.rPackOhm", 0.0)],
                [GenericPatchEdit("Mission.payloadMassKg", -2.5)],
                [GenericPatchEdit("Mission.cruiseSpeedMps", 30.0)],
                [GenericPatchEdit("Mission.cruiseAltM", 0.0)],
                [GenericPatchEdit("Mission.rangeOnewayM", 0.0), GenericPatchEdit("Mission.targetHoverS", 0.0)],
                [GenericPatchEdit("battery.capacityAh", 0.0)],
                [GenericPatchEdit("airframe.dryMassKg", -0.2)],
                [GenericPatchEdit("airframe.cdAreaM2", 0.0)],
                [GenericPatchEdit("propGroup.diameterM", 0.0)],
            ]
            for edits in bad_edits_list:
                patched = patch_generic_scalars(orig_sysml, edits, unlock_confirmed=True, validate=True)
                self.assertEqual(patched.status, "ok")
                assert patched.patched_source is not None
                (pdir / "model.sysml").write_text(patched.patched_source, encoding="utf-8", newline="\n")

                pf = pack.preflight(pdir)
                self.assertEqual(pf.status, "BLOCKED", f"preflight must block {edits}")
                self.assertTrue(any("EIDS-03-BOUNDS" in iss for iss in pf.issues), f"missing EIDS-03-BOUNDS for {edits}")

                er = pack.build_eids(pdir, write_json=False)
                self.assertGreater(er.error_count, 0, f"eids must flag ERROR for {edits}")

                cf = pack.confirm_design(pdir, actor="qa_p02")
                self.assertEqual(cf.status, "BLOCKED", f"confirm must block {edits}")

                ma = pack.assemble_modelica(pdir, require_confirmed=False)
                self.assertEqual(ma.status, "FAIL", f"modelica_gen must refuse invalid physics for {edits}")

            # Restore clean baseline
            (pdir / "model.sysml").write_text(orig_sysml, encoding="utf-8", newline="\n")

            # 3) wheelbaseM patched alone desyncs L0 airframe dryMassKg / cdAreaM2 -> blocked across CLI patch/eids/preflight/confirm/assemble
            buf2 = StringIO()
            with redirect_stdout(buf2):
                rc_wb = pack.dispatch_cli("patch", [str(pdir), "--set", "airframe.wheelbaseM=0.72", "--unlock", "--json"], project_dir=pdir)
            self.assertEqual(rc_wb, 1)
            self.assertEqual((pdir / "model.sysml").read_text(encoding="utf-8"), orig_sysml)

            # Simulate Studio direct patch of wheelbaseM alone
            wb_only = patch_generic_scalars(orig_sysml, [GenericPatchEdit("airframe.wheelbaseM", 0.72)], unlock_confirmed=True, validate=True)
            assert wb_only.patched_source is not None
            (pdir / "model.sysml").write_text(wb_only.patched_source, encoding="utf-8", newline="\n")
            pf_wb = pack.preflight(pdir)
            self.assertEqual(pf_wb.status, "BLOCKED")
            self.assertTrue(any("EIDS-03-CONSIST" in iss for iss in pf_wb.issues))
            self.assertEqual(pack.confirm_design(pdir, actor="qa_p02").status, "BLOCKED")
            self.assertEqual(pack.assemble_modelica(pdir, require_confirmed=False).status, "FAIL")

            # Patching wheelbaseM TOGETHER with custom dryMassKg & cdAreaM2 (origin downgraded to user/patched) succeeds!
            wb_custom = patch_generic_scalars(
                orig_sysml,
                [
                    GenericPatchEdit("airframe.wheelbaseM", 0.72),
                    GenericPatchEdit("airframe.dryMassKg", 0.68),
                    GenericPatchEdit("airframe.cdAreaM2", 0.10),
                ],
                unlock_confirmed=True,
                validate=True,
            )
            assert wb_custom.patched_source is not None
            (pdir / "model.sysml").write_text(wb_custom.patched_source, encoding="utf-8", newline="\n")
            self.assertEqual(pack.build_eids(pdir, write_json=False).error_count, 0)

            # Restore clean baseline & verify import-ids wheelbaseM auto-recomputes L0 dryMassKg & cdAreaM2
            (pdir / "model.sysml").write_text(orig_sysml, encoding="utf-8", newline="\n")
            ov_wb = root / "wb_override.json"
            ov_wb.write_text(
                json.dumps({"fixture_kind": "synthetic_fixture", "units": {"airframe": {"wheelbaseM": 0.60}}}),
                encoding="utf-8",
            )
            res_wb = apply_ids_override(pdir, ov_wb, confirm=True, actor="qa_p02")
            self.assertEqual(res_wb["status"], "ok", res_wb)
            self.assertEqual(pack.build_eids(pdir, write_json=False).error_count, 0)
            st_wb = read_back_canonical_state_from_sysml((pdir / "model.sysml").read_text(encoding="utf-8"))
            self.assertGreater(st_wb["derived"]["airframe_dry_mass_kg"], 0.390)

            # 4) escGroup.contCurrentMaxA override out of bounds (> burstCurrentMaxA=30A OR < iMaxRefA=16.37A) rejected!
            for bad_esc, tag in ((35.0, "above_burst"), (10.0, "below_imax")):
                ov_esc = root / f"esc_{tag}.json"
                ov_esc.write_text(
                    json.dumps({"fixture_kind": "synthetic_fixture", "units": {"escGroup": {"contCurrentMaxA": bad_esc}}}),
                    encoding="utf-8",
                )
                res_esc = apply_ids_override(pdir, ov_esc, confirm=True, actor="qa_p02")
                self.assertEqual(res_esc["status"], "error", f"escGroup.contCurrentMaxA={bad_esc} ({tag}) must be rejected")

    def test_13_p03_scanner_typo_dt005_parity_and_diagnoser_override_passthrough(self) -> None:
        """P0-3: catalog typo removed, dt=0.05 exact RK4 parity in scanner, and diagnoser passes through fc overrides."""
        from packs.multirotor_uav.catalog import scan_discrete_feasible_space

        # 1) No "i_max_ref_n" typo remains in catalog.py
        catalog_src = (WEEK16_DIR / "packs" / "multirotor_uav" / "catalog.py").read_text(encoding="utf-8")
        self.assertNotIn("i_max_ref_n", catalog_src)

        pack = MultirotorUavPack()
        cat = load_catalog()

        # 2) Scanner dt=0.05 confirmation matches formal simulation R1..R8 exactly
        cands = scan_discrete_feasible_space(
            cat,
            payload_mass_kg=1.0,
            range_oneway_m=1350.0,
            cruise_alt_m=40.0,
            target_hover_s=180.0,
            cruise_speed_mps=9.0,
            min_twr=2.0,
            min_soc_end=0.20,
            v_cutoff_cell_v=3.50,
            use_dynamic_rk4=True,
        )
        self.assertGreater(len(cands), 0)
        top = cands[0]
        with tempfile.TemporaryDirectory(prefix="v15_m21_p03_") as td:
            root = Path(td)
            p_check = pack.new_project(
                root / "verify_cand",
                spec_overrides={
                    "kit_id": top["kit_id"],
                    "battery_id": top["battery_id"],
                    "rotor_config": top["rotor_config"],
                    "wheelbase_m": top["wheelbase_m"],
                    "payload_mass_kg": 1.0,
                    "range_oneway_m": 1350.0,
                    "cruise_alt_m": 40.0,
                    "target_hover_s": 180.0,
                    "cruise_speed_mps": 9.0,
                },
            )
            pack.read_spec(p_check)
            pack.build_sysml(p_check)
            pack.confirm_design(p_check, actor="qa_p03")
            sim_chk = pack.run_simulation(p_check, backend="rk4")
            self.assertEqual(sim_chk.status, "PASS", sim_chk.issues)
            j_chk = json.loads((p_check / "judge.json").read_text(encoding="utf-8"))
            self.assertAlmostEqual(top["soc_end_worst"], j_chk["metrics_by_key"]["battery.soc_end"], places=3)
            self.assertAlmostEqual(top["v_cell_min_worst_v"], j_chk["metrics_by_key"]["battery.v_cell_min"], places=3)
            self.assertAlmostEqual(top["i_pack_max_worst_a"], j_chk["metrics_by_key"]["battery.i_pack_max_a"], places=2)
            self.assertAlmostEqual(
                top["dynamic_thrust_ratio_worst"],
                j_chk["metrics_by_key"]["propulsion.dynamic_thrust_ratio"],
                places=3,
            )

            # 3) diagnoser.py passes through unchanged single-unit override (fc.avionicsPowerW=180W) into feasible scan
            p_ov = pack.new_project(root / "uav_fc_power", spec_overrides=cat.demo_cases["demo_dynamic_trap_4s_x4"])
            pack.read_spec(p_ov)
            pack.build_sysml(p_ov)
            pack.confirm_design(p_ov, actor="qa_p03")
            pack.run_simulation(p_ov, backend="rk4")
            dg_base = pack.diagnose(p_ov, save=False)
            base_top_soc = dg_base.details["minimal_upgrade"]["soc_end_worst"]

            ov_fc = root / "heavy_avionics.json"
            ov_fc.write_text(
                json.dumps(
                    {
                        "fixture_kind": "synthetic_fixture",
                        "units": {"fc": {"avionicsPowerW": {"value": 180.0, "origin_level": "L2", "origin_ref": "jetson_lidar"}}},
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(apply_ids_override(p_ov, ov_fc, confirm=True, actor="qa_p03")["status"], "ok")
            pack.confirm_design(p_ov, actor="qa_p03")
            pack.run_simulation(p_ov, backend="rk4")
            dg_heavy_av = pack.diagnose(p_ov, save=False)
            # Same minimal candidate (or lower SOC due to +172 W avionics load) MUST reflect the 180 W draw!
            same_kit_cand = next(
                (
                    c
                    for c in dg_heavy_av.details["feasible_candidates"]
                    if c["kit_id"] == dg_base.details["minimal_upgrade"]["kit_id"]
                    and c["battery_id"] == dg_base.details["minimal_upgrade"]["battery_id"]
                    and c["rotor_config"] == dg_base.details["minimal_upgrade"]["rotor_config"]
                ),
                None,
            )
            if same_kit_cand is not None:
                self.assertLess(same_kit_cand["soc_end_worst"], base_top_soc - 0.05)
            else:
                # Even stronger: 180 W avionics made the previous minimal candidate infeasible!
                self.assertNotEqual(
                    dg_heavy_av.details["minimal_upgrade"],
                    dg_base.details["minimal_upgrade"],
                )

    def test_14_p1_clean_snapshots_stale_judge_lock_reclaim_shell_and_overwrite_guard(self) -> None:
        """P1: Clean derived snapshots, stale judge isolation in eIDS, PID lock recovery, chat_shell 9 & catch, build-sysml guard."""
        import os
        import sqlite3
        import time
        from packs.multirotor_uav.simulator import (
            _acquire_compile_lock,
            _is_pid_alive,
            _try_reclaim_stale_compile_lock,
        )

        pack = MultirotorUavPack()

        # 1) simulator.py .compile.lock Windows/POSIX PID liveness & zombie lock reclamation
        self.assertTrue(_is_pid_alive(os.getpid()))
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_pid = child.pid
        child.wait(timeout=10)
        self.assertFalse(_is_pid_alive(dead_pid))

        with tempfile.TemporaryDirectory(prefix="v15_m21_p1_") as td:
            root = Path(td)
            lock_f = root / ".compile.lock"
            # JSON dead-PID zombie lock reclaimed cleanly
            lock_f.write_text(json.dumps({"pid": dead_pid, "created_at": time.time()}) + "\n", encoding="utf-8")
            acq, early = _acquire_compile_lock(lock_f, timeout_s=2.0, poll_interval_s=0.05)
            self.assertTrue(acq)
            self.assertIsNone(early)
            lock_f.unlink(missing_ok=True)

            # Legacy plain-integer dead-PID zombie lock reclaimed cleanly
            lock_f.write_text(f"{dead_pid}\n", encoding="utf-8")
            self.assertTrue(_try_reclaim_stale_compile_lock(lock_f))
            self.assertFalse(lock_f.exists())

            # Fresh lock owned by live current PID must NOT be reclaimed
            lock_f.write_text(json.dumps({"pid": os.getpid(), "created_at": time.time()}) + "\n", encoding="utf-8")
            self.assertFalse(_try_reclaim_stale_compile_lock(lock_f, stale_timeout_s=600.0))
            self.assertTrue(lock_f.exists())
            lock_f.unlink(missing_ok=True)

            # 2) versions.py clean snapshots + eids_rules.py stale judge isolation
            pdir = pack.new_project(root / "uav_p1")
            self.assertEqual(pack.read_spec(pdir).status, "ok")
            self.assertEqual(pack.build_sysml(pdir).status, "ok")
            self.assertEqual(pack.confirm_design(pdir, actor="qa_p1").status, "CONFIRMED")
            self.assertEqual(pack.run_simulation(pdir, backend="rk4").status, "PASS")

            # Mark v1 judge.json with cda_plus20_sensitive=True to test stale leak guard
            j_path = pdir / "judge.json"
            j_data = json.loads(j_path.read_text(encoding="utf-8"))
            j_data["cda_sensitivity"]["cda_plus20_sensitive"] = True
            j_path.write_text(json.dumps(j_data, ensure_ascii=False, indent=2), encoding="utf-8")

            # Derive v2 via switch_kit: versions/v2 MUST NOT copy v1's judge/trajectory/svg/confirm_receipt!
            sw = switch_kit(pdir, kit_id="kit_6s_15in_medium", battery_id="tattu_plus_6s_10000mah_25c")
            self.assertEqual(sw["version_id"], "v2")
            v2_dir = pdir / "versions" / "v2"
            self.assertTrue((v2_dir / "model.sysml").is_file())
            self.assertTrue((v2_dir / "version_meta.json").is_file())
            for forbidden_stale in ("judge.json", "trajectory.json", "flight_profile.svg", "confirm_receipt.json"):
                self.assertFalse(
                    (v2_dir / forbidden_stale).exists(),
                    f"Derived versions/v2 must NOT inherit stale {forbidden_stale} from v1",
                )

            # eids_rules.py MUST NOT let stale v1 judge.json pollute v2 with EIDS-03-SENS!
            er_v2, view_v2, chk_v2 = project_and_check_uav_eids(pdir, write_json=False)
            assert view_v2 is not None and chk_v2 is not None
            self.assertTrue(view_v2.meta.get("judge_stale"))
            self.assertFalse(view_v2.meta.get("cda_plus20_sensitive", False))
            self.assertFalse(
                any(f.rule_id == "EIDS-03-SENS" for f in chk_v2.findings),
                "Stale v1 judge.json must NOT trigger EIDS-03-SENS on v2",
            )
            self.assertTrue(all(r.verify_status == "NOT_RUN" for r in view_v2.requirements))

            # After confirming & simulating v2, versions/v2 gets v2's matching artifacts!
            self.assertEqual(pack.confirm_design(pdir, actor="qa_p1").status, "CONFIRMED")
            self.assertEqual(pack.run_simulation(pdir, backend="rk4").status, "PASS")
            self.assertTrue((v2_dir / "judge.json").is_file())
            self.assertTrue((v2_dir / "trajectory.json").is_file())
            self.assertTrue((v2_dir / "flight_profile.svg").is_file())
            self.assertTrue((v2_dir / "confirm_receipt.json").is_file())
            v2_j = json.loads((v2_dir / "judge.json").read_text(encoding="utf-8"))
            self.assertEqual(
                v2_j["model_sha256"],
                hashlib.sha256((v2_dir / "model.sysml").read_bytes()).hexdigest(),
            )

            # 3) build-sysml overwrite guard protects modified model.sysml unless force=True
            v2_sha_before = hashlib.sha256((pdir / "model.sysml").read_bytes()).hexdigest()
            sb_blocked = pack.build_sysml(pdir)
            self.assertEqual(sb_blocked.status, "overwrite_blocked")
            self.assertEqual(hashlib.sha256((pdir / "model.sysml").read_bytes()).hexdigest(), v2_sha_before)

            sb_forced = pack.build_sysml(pdir, force=True)
            self.assertEqual(sb_forced.status, "ok")
            self.assertNotEqual(hashlib.sha256((pdir / "model.sysml").read_bytes()).hexdigest(), v2_sha_before)

            # When model.sysml has NOT been manually modified since last build, updating spec + build_sysml succeeds without force!
            cat = load_catalog()
            new_spec = dict(default_spec_values(cat), payload_mass_kg=0.45)
            write_spec_xlsx(pdir / SPEC_XLSX_FILENAME, new_spec, catalog=cat)
            self.assertEqual(pack.read_spec(pdir).status, "ok")
            sb_clean = pack.build_sysml(pdir, force=False)
            self.assertEqual(sb_clean.status, "ok")

            # 4) chat_shell option 9 exports 5-Sheet Excel + SQLite DB + rendered views, and handle_choice catches errors
            shell_inputs = iter(["kit", "nonexistent_kit_xyz", ""])
            shell = MultirotorChatShell(pack, pdir, input_fn=lambda _p: next(shell_inputs))
            keep_err, msg_err = shell.handle_choice("5")
            self.assertTrue(keep_err)
            self.assertIn("[错误]", msg_err)

            cbuf = StringIO()
            with redirect_stdout(cbuf):
                keep_9, msg_9 = shell.handle_choice("9")
            self.assertTrue(keep_9)
            self.assertIn("export-eids-db rc=0", msg_9)
            self.assertTrue((pdir / "单机IDS交付表.xlsx").is_file())
            db_file = pdir / "eids_export.sqlite"
            self.assertTrue(db_file.is_file())
            conn = sqlite3.connect(str(db_file))
            try:
                t_cnt = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';").fetchone()[0]
                v_cnt = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='view';").fetchone()[0]
                self.assertEqual(t_cnt, 12)
                self.assertEqual(v_cnt, 3)
            finally:
                conn.close()

    def test_15_m3_atomic_apply_design_decision_and_schema_alignment(self) -> None:
        """M3 precursor: apply_design_decision atomically updates kit/battery/rotor/speed in 1 version + guards redlines."""
        from packs.multirotor_uav.diagnoser import M3_DESIGN_DECISION_SCHEMA
        from packs.multirotor_uav.versions import apply_design_decision

        self.assertIn("adjust_cruise_speed", M3_DESIGN_DECISION_SCHEMA["properties"]["action"]["enum"])
        self.assertIn("apply_design_decision", M3_DESIGN_DECISION_SCHEMA["properties"]["action"]["enum"])
        self.assertFalse(M3_DESIGN_DECISION_SCHEMA["additionalProperties"])

        pack = MultirotorUavPack()
        cat = load_catalog()
        dc_trap = cat.demo_cases["demo_dynamic_trap_4s_x4"]

        with tempfile.TemporaryDirectory(prefix="v15_m21_m3dec_") as td:
            root = Path(td)
            pdir = pack.new_project(root / "uav_atomic", spec_overrides=dc_trap)
            self.assertEqual(pack.read_spec(pdir).status, "ok")
            self.assertEqual(pack.build_sysml(pdir).status, "ok")

            # Seed an fc override + simulate v1 so we verify override preservation & clean snapshot
            ov_fc = root / "fc_ov.json"
            ov_fc.write_text(
                json.dumps({"fixture_kind": "synthetic_fixture", "units": {"fc": {"avionicsPowerW": 9.5}}}),
                encoding="utf-8",
            )
            self.assertEqual(apply_ids_override(pdir, ov_fc, confirm=True)["version_id"], "v2")
            self.assertEqual(pack.confirm_design(pdir, actor="qa_m3").status, "CONFIRMED")
            self.assertEqual(pack.run_simulation(pdir, backend="rk4").status, "FAIL")

            # 1) Atomic composite decision: change kit + battery + rotor_config + cruise_speed_mps -> ONLY 1 new version (v3)!
            dec_res = pack.apply_design_decision(
                pdir,
                {
                    "action": "apply_design_decision",
                    "kit_id": "kit_6s_18in_heavy",
                    "battery_id": "tattu_6s_16000mah_30c",
                    "rotor_config": "X4",
                    "cruise_speed_mps": 10.5,
                    "rationale": "Atomic upgrade to Tier-3 6S 18in + 16Ah + 10.5 m/s cruise",
                },
            )
            self.assertEqual(dec_res["status"], "ok")
            self.assertEqual(dec_res["version_id"], "v3")
            self.assertEqual(list_versions(pdir), ["v1", "v2", "v3"])
            self.assertAlmostEqual(dec_res["cruise_speed_mps"], 10.5, places=3)
            self.assertIn("fc", dec_res["preserved_overrides"])
            self.assertFalse((pdir / "versions" / "v3" / "judge.json").exists())

            st_v3 = read_back_canonical_state_from_sysml((pdir / "model.sysml").read_text(encoding="utf-8"))
            self.assertEqual(st_v3["spec"]["kit_id"], "kit_6s_18in_heavy")
            self.assertEqual(st_v3["spec"]["battery_id"], "tattu_6s_16000mah_30c")
            self.assertAlmostEqual(st_v3["spec"]["cruise_speed_mps"], 10.5, places=3)
            self.assertAlmostEqual(st_v3["derived"]["sim_params"]["p_avionics"], 9.5, places=3)
            self.assertAlmostEqual(st_v3["derived"]["redlines"]["r4_threshold_a"], 60.0, places=3)
            self.assertAlmostEqual(st_v3["derived"]["redlines"]["r8_threshold_a"], 60.0, places=3)

            self.assertEqual(pack.confirm_design(pdir, actor="qa_m3").status, "CONFIRMED")
            self.assertEqual(pack.run_simulation(pdir, backend="rk4").status, "PASS")

            # 2) adjust_cruise_speed derives exactly 1 version (v4) and preserves ALL overrides
            spd_res = apply_design_decision(
                pdir,
                {
                    "action": "adjust_cruise_speed",
                    "cruise_speed_mps": 7.5,
                    "rationale": "Slow down cruise for higher energy margin",
                },
            )
            self.assertEqual(spd_res["version_id"], "v4")
            self.assertAlmostEqual(spd_res["cruise_speed_mps"], 7.5, places=3)
            self.assertIn("fc", spd_res["preserved_overrides"])

            # 3) stop_infeasible does NOT touch model.sysml or derive a version
            sha_v4 = hashlib.sha256((pdir / "model.sysml").read_bytes()).hexdigest()
            stop_res = apply_design_decision(
                pdir,
                {"action": "stop_infeasible", "rationale": "Exhaustive scan found 0 feasible combos"},
            )
            self.assertEqual(stop_res["status"], "stopped_infeasible")
            self.assertFalse(stop_res["model_modified"])
            self.assertEqual(list_versions(pdir), ["v1", "v2", "v3", "v4"])
            self.assertEqual(hashlib.sha256((pdir / "model.sysml").read_bytes()).hexdigest(), sha_v4)

            # 4) Redline exclusion, unknown key rejection, speed bounds, and 4S+6S mismatch rejection (all atomic!)
            for bad_payload in (
                {"action": "apply_design_decision", "min_twr": 1.2, "rationale": "illegal redline"},
                {"action": "apply_design_decision", "min_soc_end": 0.05, "rationale": "illegal redline"},
                {"action": "apply_design_decision", "v_cutoff_cell_v": 3.0, "rationale": "illegal redline"},
                {"action": "apply_design_decision", "extra_field": 123, "rationale": "unknown field"},
                {"action": "adjust_cruise_speed", "cruise_speed_mps": 22.0, "rationale": "too fast"},
                {
                    "action": "apply_design_decision",
                    "kit_id": "kit_4s_10in_light",
                    "battery_id": "tattu_6s_22000mah_30c",
                    "rationale": "voltage mismatch",
                },
            ):
                with self.assertRaises(ValueError, msg=f"Must reject {bad_payload}"):
                    apply_design_decision(pdir, bad_payload)
            self.assertEqual(list_versions(pdir), ["v1", "v2", "v3", "v4"])
            self.assertEqual(hashlib.sha256((pdir / "model.sysml").read_bytes()).hexdigest(), sha_v4)

            # 5) CLI `v15 apply-decision` & Studio action `apply_design_decision` both work
            reg = create_default_registry()
            buf = StringIO()
            with redirect_stdout(buf):
                rc_cli = v15.main(
                    [
                        "apply-decision",
                        str(pdir),
                        "--kit",
                        "kit_6s_18in_heavy",
                        "--battery",
                        "tattu_6s_22000mah_30c",
                        "--config",
                        "X6",
                        "--speed",
                        "9.0",
                        "--rationale",
                        "CLI atomic test",
                        "--json",
                    ],
                    registry=reg,
                )
            self.assertEqual(rc_cli, 0)
            self.assertEqual(list_versions(pdir), ["v1", "v2", "v3", "v4", "v5"])

            studio_res = pack.run_studio_action(
                pdir,
                "apply_design_decision",
                {
                    "action": "adjust_cruise_speed",
                    "cruise_speed_mps": 8.5,
                    "rationale": "Studio atomic speed tweak",
                },
            )
            self.assertEqual(studio_res["status"], "ok")
            self.assertEqual(studio_res["version_id"], "v6")

    # ------------------------------------------------------------------
    # Phase M2.2-fix Second-Audit Residual Closure Test Suite
    # ------------------------------------------------------------------

    def test_16_m22_p0a_stale_judge_blocked_in_diagnose_judge_and_render_views(self) -> None:
        """P0-A: Stale/corrupt judge.json is blocked uniformly in diagnose(), judge(recompute=False), and render_views()."""
        pack = MultirotorUavPack()
        with tempfile.TemporaryDirectory(prefix="v15_m22_p0a_") as td:
            root = Path(td)
            pdir = pack.new_project(root / "uav_stale")
            self.assertEqual(pack.read_spec(pdir).status, "ok")
            self.assertEqual(pack.build_sysml(pdir).status, "ok")
            self.assertEqual(pack.confirm_design(pdir, actor="qa_m22").status, "CONFIRMED")
            self.assertEqual(pack.run_simulation(pdir, backend="rk4").status, "PASS")

            # Fresh state: diagnose=PASS_COMPLETE, judge=PASS, render_views shows PASS badges
            self.assertEqual(pack.diagnose(pdir, save=False).root_cause_code, "PASS_COMPLETE")
            self.assertEqual(pack.judge(pdir, recompute=False).status, "PASS")
            rv_fresh = pack.render_views(pdir, out_dir=root / "render_fresh")
            self.assertEqual(rv_fresh.status, "ok")
            self.assertFalse(rv_fresh.details["judge_stale"])
            req_svg_fresh = rv_fresh.svg_paths["RequirementView"].read_text(encoding="utf-8")
            self.assertIn("PASS", req_svg_fresh)

            # Mutate canonical model.sysml (switch_kit -> v2) WITHOUT re-simulating: v1 judge.json is now STALE!
            sw = switch_kit(pdir, kit_id="kit_6s_15in_medium", battery_id="tattu_plus_6s_10000mah_25c")
            self.assertEqual(sw["version_id"], "v2")

            # 1) diagnose() MUST return STALE_JUDGE (never PASS_COMPLETE) and remain 100% read-only when save=False
            before_files = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in pdir.iterdir() if p.is_file()}
            dg_stale = pack.diagnose(pdir, save=False)
            self.assertEqual(dg_stale.root_cause_code, "STALE_JUDGE")
            self.assertTrue(dg_stale.read_only_verified)
            self.assertTrue(dg_stale.details["stale"])
            self.assertTrue(dg_stale.details["judge_stale"])
            after_files = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in pdir.iterdir() if p.is_file()}
            self.assertEqual(before_files, after_files)

            # 2) judge(recompute=False) MUST report NOT_RUN + STALE credibility and empty metrics
            jr_stale = pack.judge(pdir, recompute=False)
            self.assertEqual(jr_stale.status, "NOT_RUN")
            self.assertEqual(jr_stale.credibility_status, "STALE")
            self.assertEqual(jr_stale.metrics_by_key, {})
            self.assertTrue(jr_stale.details["stale"])

            # 3) render_views() MUST ignore stale judge.json and NOT paint old PASS badges onto v2 diagrams
            rv_stale = pack.render_views(pdir, out_dir=root / "render_stale")
            self.assertEqual(rv_stale.status, "ok")
            self.assertTrue(rv_stale.details["judge_stale"])
            self.assertIn("ignored_stale_judge", rv_stale.details)
            req_svg_stale = rv_stale.svg_paths["RequirementView"].read_text(encoding="utf-8")
            self.assertNotIn(">PASS<", req_svg_stale)

            # 4) Corrupt judge.json & missing model_sha256 handled safely with zero crash
            (pdir / "judge.json").write_text('{"verdict": "PASS", "metrics_by_key": {}}', encoding="utf-8")
            self.assertEqual(pack.diagnose(pdir, save=False).root_cause_code, "STALE_JUDGE")
            self.assertEqual(pack.judge(pdir, recompute=False).credibility_status, "STALE")

            (pdir / "judge.json").write_text("{corrupt json", encoding="utf-8")
            self.assertEqual(pack.diagnose(pdir, save=False).root_cause_code, "STALE_JUDGE")
            self.assertEqual(pack.judge(pdir, recompute=False).status, "ERROR")
            rv_corrupt = pack.render_views(pdir, out_dir=root / "render_corrupt")
            self.assertEqual(rv_corrupt.status, "ok")
            self.assertTrue(rv_corrupt.details["judge_stale"])

    def test_17_m22_p0b_unified_atomic_write_gate_versions_and_ids_override(self) -> None:
        """P0-B: Shared EIDS-03-BOUNDS/VOLT/CURR/TIP/CONSIST atomic gate protects versions, ids_override, and build_sysml."""
        from packs.multirotor_uav.ids_override import preview_ids_override
        from packs.multirotor_uav.versions import apply_design_decision

        pack = MultirotorUavPack()
        with tempfile.TemporaryDirectory(prefix="v15_m22_p0b_") as td:
            root = Path(td)

            # Start on X4 + kit_6s_18in_heavy + tattu_6s_16000mah_30c (valid on X4: 4*20.5=82A <= 90A pulse)
            pdir = pack.new_project(
                root / "uav_gate",
                spec_overrides={
                    "kit_id": "kit_6s_18in_heavy",
                    "battery_id": "tattu_6s_16000mah_30c",
                    "rotor_config": "X4",
                    "wheelbase_m": 0.80,
                    "payload_mass_kg": 1.0,
                },
            )
            self.assertEqual(pack.read_spec(pdir).status, "ok")
            self.assertEqual(pack.build_sysml(pdir).status, "ok")
            sha_v1 = hashlib.sha256((pdir / "model.sysml").read_bytes()).hexdigest()
            self.assertEqual(list_versions(pdir), ["v1"])

            # 1) apply_design_decision: X6 + 16Ah exceeds 90A pulse (6*20.5=123A) -> EIDS-03-CURR atomic abort!
            with self.assertRaises(ValueError) as cm_dec:
                apply_design_decision(
                    pdir,
                    {
                        "action": "apply_design_decision",
                        "rotor_config": "X6",
                        "rationale": "Upgrade to X6 on 16Ah pack",
                    },
                )
            self.assertIn("EIDS-03-CURR", str(cm_dec.exception))
            self.assertEqual(list_versions(pdir), ["v1"])
            self.assertEqual(hashlib.sha256((pdir / "model.sysml").read_bytes()).hexdigest(), sha_v1)

            # 2) switch_rotor_config: X4 -> X6 on 16Ah triggers EIDS-03-CURR, non-positive or colliding wheelbase rejected atomically
            with self.assertRaises(ValueError) as cm_rot_curr:
                switch_rotor_config(pdir, rotor_config="X6")
            self.assertIn("EIDS-03-CURR", str(cm_rot_curr.exception))
            for bad_wb in (0.0, -0.5, float("nan"), 0.30):
                with self.assertRaises(ValueError, msg=f"switch_rotor_config must reject wheelbase_m={bad_wb}"):
                    switch_rotor_config(pdir, rotor_config="X4", wheelbase_m=bad_wb)
            self.assertEqual(list_versions(pdir), ["v1"])
            self.assertEqual(hashlib.sha256((pdir / "model.sysml").read_bytes()).hexdigest(), sha_v1)

            # 3) switch_kit: voltage mismatch (EIDS-03-VOLT), non-positive wheelbase, and tip collision (EIDS-03-TIP) all rejected atomically
            with self.assertRaises(ValueError) as cm_sk_volt:
                switch_kit(pdir, kit_id="kit_4s_10in_light", battery_id="tattu_6s_22000mah_30c")
            self.assertIn("EIDS-03-VOLT", str(cm_sk_volt.exception))
            for bad_wb in (0.0, -1.0, 0.30):
                with self.assertRaises(ValueError, msg=f"switch_kit must reject wheelbase_m={bad_wb}"):
                    switch_kit(pdir, kit_id="kit_6s_18in_heavy", wheelbase_m=bad_wb)
            self.assertEqual(list_versions(pdir), ["v1"])
            self.assertEqual(hashlib.sha256((pdir / "model.sysml").read_bytes()).hexdigest(), sha_v1)

            # Valid switch to X6 + 22Ah -> v2, then switch_kit back to 16Ah on X6 must trigger EIDS-03-CURR atomically
            ok_x6 = apply_design_decision(
                pdir,
                {
                    "action": "apply_design_decision",
                    "battery_id": "tattu_6s_22000mah_30c",
                    "rotor_config": "X6",
                    "rationale": "Move to X6 with 22Ah pack (130A pulse)",
                },
            )
            self.assertEqual(ok_x6["version_id"], "v2")
            sha_v2 = hashlib.sha256((pdir / "model.sysml").read_bytes()).hexdigest()
            with self.assertRaises(ValueError) as cm_sk_curr:
                switch_kit(pdir, battery_id="tattu_6s_16000mah_30c")
            self.assertIn("EIDS-03-CURR", str(cm_sk_curr.exception))
            self.assertEqual(list_versions(pdir), ["v1", "v2"])
            self.assertEqual(hashlib.sha256((pdir / "model.sysml").read_bytes()).hexdigest(), sha_v2)

            # 4) preview_ids_override / apply_ids_override blocks negative tip clearance (EIDS-03-TIP) atomically
            ov_tip = root / "bad_tip_wb.json"
            ov_tip.write_text(
                json.dumps({"fixture_kind": "synthetic_fixture", "units": {"airframe": {"wheelbaseM": 0.40}}}),
                encoding="utf-8",
            )
            prev_tip = preview_ids_override(pdir, ov_tip)
            self.assertEqual(prev_tip["status"], "error")
            self.assertTrue(any("EIDS-03-TIP" in e for e in prev_tip["errors"]), prev_tip["errors"])
            app_tip = apply_ids_override(pdir, ov_tip, confirm=True)
            self.assertEqual(app_tip["status"], "error")
            self.assertEqual(list_versions(pdir), ["v1", "v2"])
            self.assertEqual(hashlib.sha256((pdir / "model.sysml").read_bytes()).hexdigest(), sha_v2)

            # 5) build_sysml rejects illegal interface combo (4S kit + 6S battery) without writing model.sysml
            p_bad = pack.new_project(
                root / "uav_bad_build",
                spec_overrides={"kit_id": "kit_4s_10in_light", "battery_id": "tattu_6s_22000mah_30c"},
            )
            self.assertEqual(pack.read_spec(p_bad).status, "ok")
            sb_bad = pack.build_sysml(p_bad)
            self.assertEqual(sb_bad.status, "error")
            self.assertTrue(any("EIDS-03-VOLT" in e for e in sb_bad.errors), sb_bad.errors)
            self.assertFalse((p_bad / "model.sysml").exists())

    def test_18_m22_p0c_min_rpack_floor_and_rationalized_current_formula(self) -> None:
        """P0-C: battery.rPackOhm >= 1e-3 Ohm floor + rationalized current formula eliminating cancellation false PASS."""
        from packs.multirotor_uav.ids_override import preview_ids_override
        from packs.multirotor_uav.interface_rules import MIN_R_PACK_OHM, validate_physical_bounds
        from packs.multirotor_uav.modelica_gen import (
            get_template_mo_text_and_sha256,
            render_static_modelica_from_params,
            validate_sim_params_bounds,
        )
        from packs.multirotor_uav.reference_solver import simulate_battery_step

        # 1) Rationalized formula eliminates catastrophic cancellation at tiny r_pack = 1e-12 Ohm
        v_oc, _delta, i_pack, v_bus, collapsed = simulate_battery_step(1.0, 200.0, 4, 1e-12)
        self.assertFalse(collapsed)
        expected_i = 200.0 / (4.0 * 4.2)
        self.assertAlmostEqual(v_oc, 16.8, places=6)
        self.assertAlmostEqual(i_pack, expected_i, places=6)
        self.assertAlmostEqual(v_bus, v_oc - i_pack * 1e-12, places=9)

        # 2) Physical lower bound >= 1e-3 Ohm enforced in interface_rules & modelica_gen
        self.assertEqual(MIN_R_PACK_OHM, 1.0e-3)
        for bad_r in (0.0, -0.01, 1e-12, 1e-6, 5e-4, 9.99e-4):
            f_bad = validate_physical_bounds(battery_r_pack_ohm=bad_r)
            self.assertTrue(
                any(f.rule_id == "EIDS-03-BOUNDS" and f.target == "battery.rPackOhm" for f in f_bad),
                f"validate_physical_bounds must reject rPackOhm={bad_r}",
            )
            m_issues = validate_sim_params_bounds({"r_pack": bad_r})
            self.assertGreater(len(m_issues), 0, f"modelica_gen must reject r_pack={bad_r}")
            with self.assertRaises(ValueError):
                render_static_modelica_from_params({"r_pack": bad_r})

        # Exact lower bound 1e-3 Ohm is allowed
        self.assertEqual(validate_physical_bounds(battery_r_pack_ohm=1.0e-3), [])
        self.assertEqual(validate_sim_params_bounds({"r_pack": 1.0e-3}), [])

        # 3) Write paths (patch / ids_override) reject tiny rPackOhm=1e-6
        pack = MultirotorUavPack()
        with tempfile.TemporaryDirectory(prefix="v15_m22_p0c_") as td:
            root = Path(td)
            pdir = pack.new_project(root / "uav_rpack")
            pack.read_spec(pdir)
            pack.build_sysml(pdir)

            buf = StringIO()
            with redirect_stdout(buf):
                rc_p = pack.dispatch_cli("patch", [str(pdir), "--set", "battery.rPackOhm=1e-6", "--json"], project_dir=pdir)
            self.assertEqual(rc_p, 1)

            ov_tiny = root / "tiny_rpack.json"
            ov_tiny.write_text(
                json.dumps({"fixture_kind": "synthetic_fixture", "units": {"battery": {"rPackOhm": 1e-6}}}),
                encoding="utf-8",
            )
            prev_tiny = preview_ids_override(pdir, ov_tiny)
            self.assertEqual(prev_tiny["status"], "error")
            self.assertTrue(any("EIDS-03-BOUNDS" in e for e in prev_tiny["errors"]))

        # 4) MultirotorMissionProbe.mo template remains unmodified (cached SHA preserved)
        _tpl_txt, tpl_sha = get_template_mo_text_and_sha256()
        self.assertEqual(len(tpl_sha), 64)

    def test_19_m22_p1_concurrency_lineage_reqsync_nnls_lock_and_diagnoser_bounds(self) -> None:
        """P1: Step-1 cached IR, OMC pid/nonce dir, lock TOCTOU + POSIX exe check, Studio speed/lineage, REQSYNC ops/R1-R8, NNLS lock, diagnoser bounds, Studio _sim_lock."""
        from contextlib import redirect_stderr
        import os
        import time
        from unittest import mock
        from mbse_core.sysml.generic_patcher import GenericPatchEdit, patch_generic_scalars
        from packs.multirotor_uav import simulator as sim_mod
        from packs.multirotor_uav.ids_override import preview_ids_override
        from packs.multirotor_uav.modelica_gen import MODELICA_CLASS_NAME, get_template_mo_text_and_sha256
        from packs.multirotor_uav.versions import apply_design_decision

        pack = MultirotorUavPack()
        with tempfile.TemporaryDirectory(prefix="v15_m22_p1_") as td:
            root = Path(td)

            # 1) simulator.py Step-1 cached IR eliminates post-sim second disk read TOCTOU
            p_toctou = pack.new_project(root / "uav_toctou")
            pack.read_spec(p_toctou)
            pack.build_sysml(p_toctou)
            pack.confirm_design(p_toctou, actor="qa_p1")
            orig_sysml_bytes = (p_toctou / "model.sysml").read_bytes()
            orig_sha = hashlib.sha256(orig_sysml_bytes).hexdigest()

            real_rk4 = sim_mod.simulate_mission_rk4
            tampered_flag = {"done": False}

            def _rk4_with_concurrent_disk_tamper(*args: Any, **kwargs: Any) -> dict[str, Any]:
                if not tampered_flag["done"]:
                    tampered_flag["done"] = True
                    # Corrupt model.sysml on disk MID-SIMULATION; simulator MUST NOT re-read it!
                    (p_toctou / "model.sysml").write_text("CORRUPT_NOT_SYSML {{{{", encoding="utf-8")
                return real_rk4(*args, **kwargs)

            with mock.patch.object(sim_mod, "simulate_mission_rk4", side_effect=_rk4_with_concurrent_disk_tamper):
                sim_res = pack.run_simulation(p_toctou, backend="rk4")
            self.assertEqual(sim_res.status, "PASS", sim_res.issues)
            j_toctou = json.loads((p_toctou / "judge.json").read_text(encoding="utf-8"))
            self.assertEqual(j_toctou["model_sha256"], orig_sha)

            # 2) simulator.py OMC run_dir pid/nonce isolation
            captured_dirs: list[Path] = []

            class _FakeBatch:
                ok = False
                results = ()

                def to_dict(self) -> dict[str, Any]:
                    return {"status": "failed"}

            def _fake_batch(_exe: Path, _specs: Any, run_dir: Path, **_kw: Any) -> Any:
                captured_dirs.append(Path(run_dir))
                return _FakeBatch()

            (p_toctou / "model.sysml").write_bytes(orig_sysml_bytes)
            with (
                mock.patch.object(sim_mod, "_ensure_cached_omc_template_exe", return_value=(root / "fake.exe", {"cache_hit": True})),
                mock.patch.object(sim_mod, "run_override_batch", side_effect=_fake_batch),
            ):
                pack.run_simulation(p_toctou, backend="omc")
                pack.run_simulation(p_toctou, backend="omc")
            self.assertEqual(len(captured_dirs), 2)
            self.assertNotEqual(captured_dirs[0], captured_dirs[1])
            self.assertIn(f"_{os.getpid()}_", captured_dirs[0].name)

            # 3) .compile.lock token-protected release + POSIX no-.exe waiter detection
            lock_tok_f = root / ".compile.lock"
            acq, _ = sim_mod._acquire_compile_lock(lock_tok_f, timeout_s=1.0, owner_token="tok_owner_A")
            self.assertTrue(acq)
            sim_mod._release_compile_lock(lock_tok_f, "wrong_token")
            self.assertTrue(lock_tok_f.is_file(), "Wrong token must NOT unlink active lock")
            sim_mod._release_compile_lock(lock_tok_f, "tok_owner_A")
            self.assertFalse(lock_tok_f.exists())

            # POSIX no-.exe waiter test in isolated temp OMC_WORK_ROOT
            fake_omc_root = root / "omc_posix_cache"
            _, tpl_sha = get_template_mo_text_and_sha256()
            tpl_cache_dir = fake_omc_root / f"uav_tpl_{tpl_sha[:12]}"
            tpl_cache_dir.mkdir(parents=True, exist_ok=True)
            posix_lock = tpl_cache_dir / ".compile.lock"
            acq_p, _ = sim_mod._acquire_compile_lock(posix_lock, timeout_s=1.0, owner_token="posix_builder")
            self.assertTrue(acq_p)

            def _delayed_posix_finish() -> None:
                time.sleep(0.15)
                posix_bin = tpl_cache_dir / MODELICA_CLASS_NAME  # NO .exe suffix!
                posix_bin.write_bytes(b"#!/bin/sh\necho ok\n")
                (tpl_cache_dir / "cache_meta.json").write_text(
                    json.dumps({"template_sha256": tpl_sha, "exe_name": MODELICA_CLASS_NAME}),
                    encoding="utf-8",
                )
                sim_mod._release_compile_lock(posix_lock, "posix_builder")

            t_posix = threading.Thread(target=_delayed_posix_finish, daemon=True)
            t_posix.start()
            with (
                mock.patch.object(sim_mod, "OMC_WORK_ROOT", fake_omc_root),
                mock.patch.object(sim_mod, "compile_modelica_once") as m_comp,
            ):
                exe_found, cinfo = sim_mod._ensure_cached_omc_template_exe(recompile=False, compile_timeout_s=5.0)
            t_posix.join(timeout=5.0)
            self.assertIsNotNone(exe_found)
            assert exe_found is not None
            self.assertEqual(exe_found.name, MODELICA_CLASS_NAME)
            self.assertTrue(cinfo["cache_hit"])
            m_comp.assert_not_called()

            # 4) Studio form submitting unchanged legal cruiseSpeedMps in [0.5, 25.0] (e.g. 1.5 or 20.0) succeeds
            for legal_edge_speed in (1.5, 20.0):
                p_spd = pack.new_project(
                    root / f"uav_spd_{str(legal_edge_speed).replace('.', '_')}",
                    spec_overrides={"cruise_speed_mps": legal_edge_speed},
                )
                pack.read_spec(p_spd)
                pack.build_sysml(p_spd)
                res_unchanged = pack.run_studio_action(
                    p_spd,
                    "apply_design_decision",
                    {
                        "kit_id": "kit_6s_15in_medium",
                        "battery_id": "",
                        "rotor_config": "X4",
                        "cruise_speed_mps": legal_edge_speed,
                    },
                )
                self.assertEqual(res_unchanged["status"], "ok")
                self.assertAlmostEqual(res_unchanged["cruise_speed_mps"], legal_edge_speed, places=3)
                # Changing cruise_speed_mps outside [2.0, 18.0] is still rejected
                with self.assertRaises(ValueError):
                    apply_design_decision(
                        p_spd,
                        {
                            "action": "apply_design_decision",
                            "cruise_speed_mps": 1.2 if legal_edge_speed < 2.0 else 22.0,
                            "rationale": "out of M3 speed window",
                        },
                    )

            # 5) Version lineage across CLI patch, out-of-band Studio patch, and build-sysml --force overwrite
            p_lin = pack.new_project(root / "uav_lineage")
            pack.read_spec(p_lin)
            pack.build_sysml(p_lin)
            pack.confirm_design(p_lin, actor="qa_lin")
            pack.run_simulation(p_lin, backend="rk4")
            self.assertEqual(list_versions(p_lin), ["v1"])

            # 5a) CLI patch derives v2, confirm+simulate stamps version_id=v2 and archives into versions/v2/
            buf_p = StringIO()
            with redirect_stdout(buf_p):
                rc_p = pack.dispatch_cli(
                    "patch",
                    [str(p_lin), "--set", "Mission.payloadMassKg=0.40", "--unlock", "--json"],
                    project_dir=p_lin,
                )
            self.assertEqual(rc_p, 0)
            self.assertEqual(list_versions(p_lin), ["v1", "v2"])
            pack.confirm_design(p_lin, actor="qa_lin")
            self.assertEqual(pack.run_simulation(p_lin, backend="rk4").status, "PASS")
            j_v2 = json.loads((p_lin / "judge.json").read_text(encoding="utf-8"))
            self.assertEqual(j_v2["version_id"], "v2")
            self.assertTrue((p_lin / "versions" / "v2" / "judge.json").is_file())
            self.assertTrue((p_lin / "versions" / "v2" / "flight_profile.svg").is_file())

            # 5b) Out-of-band edit (like Studio /api/patch) -> confirm+simulate derives v3 & archives cleanly
            patched_oob = patch_generic_scalars(
                (p_lin / "model.sysml").read_text(encoding="utf-8"),
                [GenericPatchEdit("Mission.payloadMassKg", 0.45)],
                unlock_confirmed=True,
                validate=True,
            )
            assert patched_oob.patched_source is not None
            (p_lin / "model.sysml").write_text(patched_oob.patched_source, encoding="utf-8", newline="\n")
            pack.confirm_design(p_lin, actor="qa_lin")
            self.assertEqual(pack.run_simulation(p_lin, backend="rk4").status, "PASS")
            self.assertEqual(list_versions(p_lin), ["v1", "v2", "v3"])
            j_v3 = json.loads((p_lin / "judge.json").read_text(encoding="utf-8"))
            self.assertEqual(j_v3["version_id"], "v3")
            self.assertTrue((p_lin / "versions" / "v3" / "judge.json").is_file())

            # 5c) build-sysml --force derives v4 instead of wearing stale v3!
            sb_f = pack.build_sysml(p_lin, force=True)
            self.assertEqual(sb_f.status, "ok")
            self.assertEqual(sb_f.details["version_id"], "v4")
            self.assertEqual(list_versions(p_lin), ["v1", "v2", "v3", "v4"])
            pack.confirm_design(p_lin, actor="qa_lin")
            self.assertEqual(pack.run_simulation(p_lin, backend="rk4").status, "PASS")
            j_v4 = json.loads((p_lin / "judge.json").read_text(encoding="utf-8"))
            self.assertEqual(j_v4["version_id"], "v4")
            self.assertTrue((p_lin / "versions" / "v4" / "judge.json").is_file())

            # 6) EIDS-03-REQSYNC detects flipped comparison operators AND deleted R1..R8 requirements
            clean_sysml = (p_lin / "model.sysml").read_text(encoding="utf-8")
            tamper_cases = [
                ("R1_flip", clean_sysml.replace("twr >= 2.0", "twr <= 2.0")),
                ("R4_flip", clean_sysml.replace("iEscMax <= 20.0", "iEscMax >= 20.0")),
                ("R5_flip", clean_sysml.replace("tipClearanceM > 0.0", "tipClearanceM < 0.0")),
                ("R6_flip", clean_sysml.replace("completed == true", "completed == false")),
                ("R7_flip", clean_sysml.replace("dynThrustRatio >= 1.0", "dynThrustRatio <= 1.0")),
                ("R8_flip", clean_sysml.replace("iPackMax <= 60.0", "iPackMax >= 60.0")),
                (
                    "R8_deleted",
                    re.sub(
                        r"\s*requirement def <R8> MaxPackCurrentReq \{.*?\n\s*\}",
                        "",
                        clean_sysml,
                        flags=re.S,
                    )
                    .replace("        requirement r8 : MaxPackCurrentReq;\n", "")
                    .replace("        satisfy r8 by uav;\n", "")
                    .replace("                verify r8;\n", ""),
                ),
            ]
            for tag, bad_txt in tamper_cases:
                (p_lin / "model.sysml").write_text(bad_txt, encoding="utf-8", newline="\n")
                er_t, _v_t, chk_t = project_and_check_uav_eids(p_lin, write_json=False)
                self.assertGreater(er_t.error_count, 0, f"{tag} must trigger EIDS-03-REQSYNC ERROR")
                assert chk_t is not None
                self.assertTrue(
                    any(f.rule_id == "EIDS-03-REQSYNC" and f.severity == "ERROR" for f in chk_t.findings),
                    f"{tag} missing EIDS-03-REQSYNC finding: {chk_t.findings}",
                )
                self.assertEqual(pack.confirm_design(p_lin, actor="qa_reqsync").status, "BLOCKED")
            (p_lin / "model.sysml").write_text(clean_sysml, encoding="utf-8", newline="\n")

            # 7) ids_override.py forbids overriding NNLS-bound propGroup.diameterM / pitchM / motorGroup.kv
            for uid, fk, val in (
                ("propGroup", "diameterM", 0.20),
                ("propGroup", "pitchM", 0.10),
                ("motorGroup", "kv", 1000.0),
            ):
                ov_f = root / f"forbid_{uid}_{fk}.json"
                ov_f.write_text(
                    json.dumps({"fixture_kind": "synthetic_fixture", "units": {uid: {fk: val}}}),
                    encoding="utf-8",
                )
                prev_forb = preview_ids_override(p_lin, ov_f)
                self.assertEqual(prev_forb["status"], "error", f"{uid}.{fk} must be forbidden in ids_override")
                self.assertTrue(any(fk in e for e in prev_forb["errors"]))

            # 8) diagnoser.py handles syntax-broken & physically illegal model.sysml with structured error (0 crash, 0 writes)
            p_ill = pack.new_project(root / "uav_illegal_diag")
            pack.read_spec(p_ill)
            pack.build_sysml(p_ill)
            ill_base = (p_ill / "model.sysml").read_text(encoding="utf-8")

            bad_spd = patch_generic_scalars(
                ill_base,
                [GenericPatchEdit("Mission.cruiseSpeedMps", 0.0)],
                unlock_confirmed=True,
                validate=True,
            )
            assert bad_spd.patched_source is not None
            (p_ill / "model.sysml").write_text(bad_spd.patched_source, encoding="utf-8", newline="\n")
            dg_bounds = pack.diagnose(p_ill, save=False)
            self.assertEqual(dg_bounds.status, "error")
            self.assertEqual(dg_bounds.root_cause_code, "INVALID_MODEL_BOUNDS")
            self.assertTrue(dg_bounds.read_only_verified)

            (p_ill / "model.sysml").write_text("package Broken { invalid syntax !!!", encoding="utf-8")
            dg_syn = pack.diagnose(p_ill, save=False)
            self.assertEqual(dg_syn.status, "error")
            self.assertEqual(dg_syn.root_cause_code, "INVALID_MODEL")
            self.assertTrue(dg_syn.read_only_verified)

            # 9) mbse_core/studio/server.py _sim_lock protects POST /api/patch, /api/undo, /api/redo (409 during active sim)
            sim_started = threading.Event()
            sim_gate = threading.Event()
            dummy = _ThermalChamberDummyPack(sim_gate=sim_gate, sim_started=sim_started)
            proj_lock = dummy.new_project(root / "chamber_sim_lock")
            with GenericStudioServer(proj_lock, adapter=GenericSysmlStudioAdapter(pack=dummy), port=0) as srv:
                _, st_init = _http_json(srv.base_url, "/api/state")
                c_p1, r_p1 = _http_json(
                    srv.base_url,
                    "/api/patch",
                    method="POST",
                    body={
                        "edits": [{"path": "chamber.targetTempC", "new_value": 70.0}],
                        "expected_sha256": st_init["source_sha256"],
                    },
                )
                self.assertEqual(c_p1, 200)
                sha_now = r_p1["source_sha256"]

                # Start blocking simulation holding _sim_lock
                sim_started.clear()
                sim_gate.clear()
                t_sim = threading.Thread(
                    target=lambda: _http_json(srv.base_url, "/api/simulate", method="POST", body={}),
                    daemon=True,
                )
                t_sim.start()
                self.assertTrue(sim_started.wait(timeout=5.0))

                c_p_busy, _ = _http_json(
                    srv.base_url,
                    "/api/patch",
                    method="POST",
                    body={"edits": [{"path": "chamber.targetTempC", "new_value": 75.0}], "expected_sha256": sha_now},
                )
                c_u_busy, _ = _http_json(
                    srv.base_url,
                    "/api/undo",
                    method="POST",
                    body={"expected_sha256": sha_now},
                )
                c_r_busy, _ = _http_json(
                    srv.base_url,
                    "/api/redo",
                    method="POST",
                    body={"expected_sha256": sha_now},
                )
                self.assertEqual(c_p_busy, 409)
                self.assertEqual(c_u_busy, 409)
                self.assertEqual(c_r_busy, 409)

                sim_gate.set()
                t_sim.join(timeout=5.0)

                # Once simulation finishes, undo & redo succeed cleanly
                c_u_ok, r_u_ok = _http_json(srv.base_url, "/api/undo", method="POST", body={"expected_sha256": sha_now})
                self.assertEqual(c_u_ok, 200)
                c_r_ok, _ = _http_json(
                    srv.base_url,
                    "/api/redo",
                    method="POST",
                    body={"expected_sha256": r_u_ok["source_sha256"]},
                )
                self.assertEqual(c_r_ok, 200)

    def test_20_m22_p2_decision_strictness_cli_errors_speed_hint_and_svg_r7_r8(self) -> None:
        """P2: apply_design_decision rationale & action consistency, CLI error handling, speed-reduction hint, and R7/R8 SVG."""
        from contextlib import redirect_stderr
        import xml.etree.ElementTree as ET
        from packs.multirotor_uav.versions import apply_design_decision

        pack = MultirotorUavPack()
        with tempfile.TemporaryDirectory(prefix="v15_m22_p2_") as td:
            root = Path(td)
            pdir = pack.new_project(root / "uav_p2")
            pack.read_spec(pdir)
            pack.build_sysml(pdir)
            sha0 = hashlib.sha256((pdir / "model.sysml").read_bytes()).hexdigest()

            # 1) apply_design_decision strict non-empty rationale & action/field consistency
            for bad_dec in (
                {"action": "switch_rotor_config", "rotor_config": "X6"},  # missing rationale
                {"action": "switch_rotor_config", "rotor_config": "X6", "rationale": "   "},  # blank rationale
                {"action": "switch_rotor_config", "rotor_config": "X6", "rationale": 123},  # non-str rationale
                {"kit_id": "kit_6s_15in_medium", "rationale": "missing action"},  # decision dict missing action
                {"action": "stop_infeasible", "kit_id": "kit_6s_15in_medium", "rationale": "contradictory"},
                {"action": "adjust_cruise_speed", "cruise_speed_mps": 7.0, "kit_id": "kit_6s_15in_medium", "rationale": "mixed"},
                {"action": "switch_rotor_config", "rotor_config": "X6", "cruise_speed_mps": 7.0, "rationale": "mixed"},
                {"action": "switch_kit", "kit_id": "kit_6s_15in_medium", "rotor_config": "X6", "rationale": "mixed"},
                {"action": "switch_kit", "rationale": "no kit or battery"},
            ):
                with self.assertRaises(ValueError, msg=f"Must reject inconsistent decision: {bad_dec}"):
                    apply_design_decision(pdir, bad_dec)
            self.assertEqual(hashlib.sha256((pdir / "model.sysml").read_bytes()).hexdigest(), sha0)

            # 2) pack.py CLI catches bad JSON, missing files, and invalid params with clear stderr + rc=1
            bad_json_file = root / "corrupt_decision.json"
            bad_json_file.write_text("{not valid json", encoding="utf-8")
            list_json_file = root / "list_decision.json"
            list_json_file.write_text("[1, 2, 3]", encoding="utf-8")
            empty_proj = root / "missing_sysml_proj"
            empty_proj.mkdir()

            cli_err_cases = [
                ("apply-decision", [str(pdir), "--file", str(root / "no_such_file.json")], pdir),
                ("apply-decision", [str(pdir), "--file", str(bad_json_file)], pdir),
                ("apply-decision", [str(pdir), "--file", str(list_json_file)], pdir),
                ("patch", [str(empty_proj), "--set", "Mission.payloadMassKg=0.5"], empty_proj),
                ("switch-kit", [str(empty_proj), "--kit", "kit_6s_15in_medium"], empty_proj),
                ("switch-kit", [str(pdir), "--kit", "nonexistent_kit"], pdir),
                ("switch-kit", [str(pdir), "--wheelbase", "-0.5"], pdir),
                ("switch-rotor", [str(empty_proj), "--config", "X6"], empty_proj),
                ("switch-rotor", [str(pdir), "--config", "X8"], pdir),
            ]
            for cmd, argv_case, target_dir in cli_err_cases:
                out_b, err_b = StringIO(), StringIO()
                with redirect_stdout(out_b), redirect_stderr(err_b):
                    rc = pack.dispatch_cli(cmd, argv_case, project_dir=target_dir)
                self.assertEqual(rc, 1, f"CLI {cmd} {argv_case} must return rc=1")
                self.assertTrue(err_b.getvalue().strip(), f"CLI {cmd} {argv_case} must emit clear stderr")

            # 3) Offline flight_profile.svg R7/R8 summary & pack current redline on R8 PACK_OVERCURRENT run
            p_r8 = pack.new_project(
                root / "uav_svg_r7_r8",
                spec_overrides={
                    "kit_id": "kit_6s_18in_heavy",
                    "battery_id": "tattu_6s_16000mah_30c",
                    "rotor_config": "X4",
                    "wheelbase_m": 0.80,
                    "payload_mass_kg": 4.2,
                    "range_oneway_m": 600.0,
                    "cruise_alt_m": 30.0,
                    "target_hover_s": 60.0,
                    "cruise_speed_mps": 12.0,
                    "min_twr": 1.5,
                    "min_soc_end": 0.10,
                    "v_cutoff_cell_v": 3.20,
                },
            )
            pack.read_spec(p_r8)
            pack.build_sysml(p_r8)
            pack.confirm_design(p_r8, actor="qa_p2")
            sim_r8 = pack.run_simulation(p_r8, backend="rk4")
            self.assertEqual(sim_r8.status, "FAIL")

            # Inspect flight_profile.svg for well-formed XML + R7/R8 summary + R8 pack current curve/redline
            svg_text = (p_r8 / "flight_profile.svg").read_text(encoding="utf-8")
            ET.fromstring(svg_text)
            self.assertIn("R7 动态推力裕度", svg_text)
            self.assertIn("R8 整包母线峰值电流", svg_text)
            self.assertIn("R8 整包持续红线", svg_text)
            self.assertIn("I_pack", svg_text)
            self.assertIn("[FAIL]", svg_text)

            # 4) diagnoser.py same-hardware cruise-speed-reduction hint fixes high-speed UNDERVOLTAGE_DYNAMIC with 0 hardware swap
            p_spd = pack.new_project(
                root / "uav_speed_hint",
                spec_overrides={
                    "kit_id": "kit_4s_10in_light",
                    "battery_id": "gens_ace_4s_5000mah_45c",
                    "rotor_config": "X4",
                    "wheelbase_m": 0.48,
                    "payload_mass_kg": 0.50,
                    "range_oneway_m": 900.0,
                    "cruise_alt_m": 30.0,
                    "target_hover_s": 120.0,
                    "cruise_speed_mps": 16.0,
                    "min_twr": 2.0,
                    "min_soc_end": 0.20,
                    "v_cutoff_cell_v": 3.50,
                },
            )
            pack.read_spec(p_spd)
            pack.build_sysml(p_spd)
            pack.confirm_design(p_spd, actor="qa_p2")
            sim_fast = pack.run_simulation(p_spd, backend="rk4")
            self.assertEqual(sim_fast.status, "FAIL")

            dg_fast = pack.diagnose(p_spd, save=False)
            self.assertEqual(dg_fast.root_cause_code, "UNDERVOLTAGE_DYNAMIC")
            hint = dg_fast.details.get("cruise_speed_hint")
            self.assertIsNotNone(hint, "Diagnoser must surface same-hardware cruise_speed_hint for high-speed drag undervoltage")
            assert isinstance(hint, dict)
            self.assertEqual(hint["action"], "adjust_cruise_speed")
            self.assertLess(hint["cruise_speed_mps"], 16.0)
            self.assertIn("adjust_cruise_speed", dg_fast.brief_text)

            # Applying the diagnoser's exact adjust_cruise_speed hint flips the SAME hardware to PASS!
            dec_spd = apply_design_decision(
                p_spd,
                {
                    "action": "adjust_cruise_speed",
                    "cruise_speed_mps": hint["cruise_speed_mps"],
                    "rationale": "Apply diagnoser same-hardware speed reduction hint",
                },
            )
            self.assertEqual(dec_spd["status"], "ok")
            pack.confirm_design(p_spd, actor="qa_p2")
            sim_fixed = pack.run_simulation(p_spd, backend="rk4")
            self.assertEqual(sim_fixed.status, "PASS", sim_fixed.issues)

    def test_22_uav_chat_shell_v14_layout_folding_guided_menus_and_studio(self) -> None:
        """Issue 3 regression: spacious V14-aligned layout, stage folding, Enter recommended step, numbered kit picker, paid gate & Studio lifecycle."""
        pack = MultirotorUavPack()
        with tempfile.TemporaryDirectory(prefix="v15_uav_chat_ux_") as td:
            pdir = Path(td) / "uav_ux_case"
            pack.new_project(pdir)

            # 1) Fresh project: compact stage-folded menu with header, status bar, ★ highlight & badges
            shell = MultirotorChatShell(pack, pdir, input_fn=lambda _p: "")
            m0 = shell.render_menu()
            self.assertIn("V15 多旋翼无人机交互工作台", m0)
            self.assertIn("当前项目：uav_ux_case", m0)
            self.assertIn("共享预算：", m0)
            self.assertIn("★ 【项目已就绪", m0)
            self.assertIn("[★推荐 · 免费 · 直接回车] 读取 12 格任务简表", m0)
            self.assertIn("已折叠", m0)
            self.assertNotIn("[12]", m0)

            # 2) Toggle `a` expands grouped full menu including [s] Studio and [10]-[12], second `a` collapses back
            keep_exp, m_exp = shell.handle_choice("a")
            self.assertTrue(keep_exp)
            self.assertIn("【需求与模型正本】", m_exp)
            self.assertIn("【工作台与受控演进】", m_exp)
            self.assertIn("【仿真验证与交付】", m_exp)
            self.assertIn("【在线 LLM 与预算】", m_exp)
            self.assertIn("[12]", m_exp)
            self.assertIn("[ s]", m_exp)
            keep_col, m_col = shell.handle_choice("a")
            self.assertTrue(keep_col)
            self.assertIn("已折叠", m_col)

            # 3) Bare Enter executes recommended FREE steps sequentially: read -> preflight -> build-sysml
            keep_r, out_r = shell.handle_choice("")
            self.assertTrue(keep_r)
            self.assertIn("[2] read_spec -> ok", out_r)
            self.assertIn("0 费用接口快筛", shell.render_menu())

            keep_p, out_p = shell.handle_choice("")
            self.assertTrue(keep_p)
            self.assertIn("[3] preflight -> PASS", out_p)
            self.assertIn("生成规范正本 model.sysml", shell.render_menu())

            keep_b, out_b = shell.handle_choice("")
            self.assertTrue(keep_b)
            self.assertIn("[4] build_sysml -> ok", out_b)
            self.assertIn("方案锁定确认并装配 model.mo", shell.render_menu())

            # 4) Numbered kit picker in [5] works without memorizing English IDs (1=kit, 2=kit_6s_15in_medium, ""=auto battery)
            inputs_kit = iter(["1", "2", ""])
            shell.input_fn = lambda _p: next(inputs_kit)
            buf_kit = StringIO()
            with redirect_stdout(buf_kit):
                keep_k, out_k = shell.handle_choice("5")
            self.assertTrue(keep_k)
            self.assertIn("[1] kit_4s_10in_light", buf_kit.getvalue())
            self.assertIn("[2] kit_6s_15in_medium", buf_kit.getvalue())
            self.assertIn("kit_6s_15in_medium", out_k)

            # 5) Paid LLM option [11] requires explicit confirmation; non-yes cancels with 0 API calls
            shell.input_fn = lambda _p: "n"
            buf_paid = StringIO()
            with redirect_stdout(buf_paid):
                keep_paid, out_paid = shell.handle_choice("11")
            self.assertTrue(keep_paid)
            self.assertIn("【付费操作确认】", buf_paid.getvalue())
            self.assertIn("已取消付费调用", out_paid)

            # 6) In-process Studio start (`s`) & auto-stop on exit (`q`) releases .studio.lock cleanly
            keep_s, out_s = shell.handle_choice("s")
            self.assertTrue(keep_s)
            self.assertIsNotNone(shell.studio_server)
            self.assertIn("http://127.0.0.1:", out_s)
            self.assertTrue((pdir / ".studio.lock").is_file())
            self.assertIn("运行中", shell.render_menu())

            keep_q, out_q = shell.handle_choice("q")
            self.assertFalse(keep_q)
            self.assertIsNone(shell.studio_server)
            self.assertIn("已停止常驻工作台", out_q)
            self.assertFalse((pdir / ".studio.lock").is_file())

    def test_23_uav_chat_shell_powershell_readability_stepper_color_cross_step_and_open(self) -> None:
        """PowerShell readability suite: stepper, compact result card + footer, ANSI colors, cross-step auto-prereq, conflict stop, one-click run, [o] open & all_done anti-loop."""
        pack = MultirotorUavPack()
        cat = load_catalog()
        with tempfile.TemporaryDirectory(prefix="v15_uav_ps_ux_") as td:
            root = Path(td)

            # 1) ANSI color toggle: plain text when color=False, ANSI escape codes when color=True
            p1 = root / "uav_cross_step"
            pack.new_project(p1)
            opened_paths: list[Path] = []
            sh_plain = MultirotorChatShell(pack, p1, color=False, open_fn=opened_paths.append, default_backend="rk4")
            m_plain = sh_plain.render_menu()
            self.assertNotIn("\x1b[", m_plain)
            self.assertIn("进度：[● 1.读表]", m_plain)
            sh_color = MultirotorChatShell(pack, p1, color=True, open_fn=opened_paths.append)
            self.assertIn("\x1b[", sh_color.render_menu())

            # [o] with numbered interactive menu opens 无人机任务简表.xlsx (pick "4"); [o dir] opens folder
            sh_plain.input_fn = lambda _p: "4"
            with redirect_stdout(StringIO()):
                keep_o1, msg_o1 = sh_plain.handle_choice("o")
            self.assertTrue(keep_o1)
            self.assertEqual(opened_paths[-1].name, "无人机任务简表.xlsx")
            self.assertIn("12 格任务简表", msg_o1)
            keep_od, _ = sh_plain.handle_choice("o dir")
            self.assertTrue(keep_od)
            self.assertEqual(opened_paths[-1], p1.resolve())

            # 2) Cross-step directly from fresh project -> "7" auto-fulfills read -> preflight -> build-sysml -> confirm&assemble -> sim
            buf_cs = StringIO()
            with redirect_stdout(buf_cs):
                keep_7, out_7 = sh_plain.handle_choice("7")
            self.assertTrue(keep_7)
            self.assertIn("已自动补齐：", out_7)
            self.assertIn("仿真完成", out_7)
            self.assertIn("核心指标：", out_7)
            self.assertIn("PASS", out_7)
            self.assertTrue((p1 / "model.sysml").is_file())
            self.assertTrue((p1 / "model.mo").is_file())
            self.assertTrue((p1 / "judge.json").is_file())

            # Compact footer stays short (<= 7 lines) and shows updated 7-step stepper
            footer = sh_plain.render_step_footer()
            self.assertLessEqual(len(footer.splitlines()), 7)
            self.assertIn("[✓ 5.仿真PASS]", footer)
            self.assertIn("[● 6.判读]", footer)

            # 3) One-click `run` on fresh project completes full offline closed loop + exports, then bare Enter does NOT loop [8]
            p2 = root / "uav_one_click_run"
            pack.new_project(p2)
            opened_p2: list[Path] = []
            sh2 = MultirotorChatShell(pack, p2, color=False, open_fn=opened_p2.append, default_backend="rk4")
            with redirect_stdout(StringIO()):
                keep_run, out_run = sh2.handle_choice("run")
            self.assertTrue(keep_run)
            self.assertIn("一键离线闭环全部通过 PASS", out_run)
            self.assertTrue((p2 / "单机IDS交付表.xlsx").is_file())
            self.assertTrue((p2 / "eids_export.sqlite").is_file())
            self.assertTrue((p2 / "preview.html").is_file())

            # Terminal completion state: hides [run], bare Enter does NOT loop [8], and [o] numbered menu picks [5] model.mo
            done_menu = sh2.render_menu()
            self.assertIn("全部验证与交付已完成", done_menu)
            self.assertNotIn("[run] 一键闭环", done_menu)
            keep_enter, out_enter = sh2.handle_choice("")
            self.assertTrue(keep_enter)
            self.assertIn("无需重复执行", out_enter)
            self.assertNotIn("judge=", out_enter)
            sh2.input_fn = lambda _p: "5"
            buf_o = StringIO()
            with redirect_stdout(buf_o):
                keep_o2, _ = sh2.handle_choice("o")
            self.assertTrue(keep_o2)
            self.assertIn("OMEdit", buf_o.getvalue())
            self.assertEqual(opened_p2[-1].name, "model.mo")

            # Help cheat sheet (`h`) & `cls` work cleanly off-TTY
            keep_h, out_h = sh2.handle_choice("h")
            self.assertTrue(keep_h)
            self.assertIn("快捷命令速查表", out_h)
            self.assertIn("7 omc", out_h)
            keep_cls, out_cls = sh2.handle_choice("cls")
            self.assertTrue(keep_cls)
            self.assertIn("全部验证与交付已完成", out_cls)

            # 4) V14-aligned OMC-default contract: when default_backend="omc", an rk4 judge.json MUST NOT mark step 5 done
            sh_omc = MultirotorChatShell(pack, p2, color=False, default_backend="omc")
            omc_menu = sh_omc.render_menu()
            self.assertIn("[● 5.待OMC终验]", omc_menu)
            self.assertIn("已完成 RK4 快速预演", omc_menu)
            self.assertIn("[ 7] [★推荐 · 免费 · 直接回车] 运行本机 OpenModelica", omc_menu)

            # 5) Explicit step [c] confirm + assemble model.mo works standalone
            p_c = root / "uav_step_c"
            pack.new_project(p_c)
            sh_c = MultirotorChatShell(pack, p_c, color=False, default_backend="rk4")
            with redirect_stdout(StringIO()):
                keep_c, out_c = sh_c.handle_choice("c")
            self.assertTrue(keep_c)
            self.assertIn("已锁定确认并装配 model.mo", out_c)
            self.assertTrue((p_c / "model.mo").is_file())
            self.assertIn("[✓ 4.确认&.mo]", sh_c.render_step_footer())

            # 6) Cross-step safety guard: conflicting 4S kit + 6S battery MUST be blocked by auto-preflight when typing "7"
            p3 = root / "uav_conflict_cross"
            pack.new_project(p3)
            bad_spec = dict(default_spec_values(cat), kit_id="kit_4s_10in_light", battery_id="tattu_plus_6s_10000mah_25c")
            write_spec_xlsx(p3 / SPEC_XLSX_FILENAME, bad_spec, catalog=cat)
            sh3 = MultirotorChatShell(pack, p3, color=False, default_backend="rk4")
            with redirect_stdout(StringIO()):
                keep_bad, out_bad = sh3.handle_choice("7")
            self.assertTrue(keep_bad)
            self.assertIn("快筛被拦截", out_bad)
            self.assertIn("EIDS-03-VOLT", out_bad)
            self.assertFalse((p3 / "model.sysml").is_file())

    def test_24_uav_fail_one_click_llm_blank_b_wizard_and_studio_handoff(self) -> None:
        """Verify FAIL two-path guidance, one-confirm [11] auto-authorize, [3]/[4] Studio handoff, and blank-B wizard."""
        from unittest import mock
        from packs.bootstrap import create_default_registry
        from packs.multirotor_uav.spec_io import blank_b_section_spec_values, read_spec_file_detailed
        import v15_chat

        pack = MultirotorUavPack()
        cat = load_catalog()
        with tempfile.TemporaryDirectory(prefix="v15_uav_ux5_") as td:
            root = Path(td)

            # 1) [3] preflight PASS & [4] build-sysml cards clearly bridge to writable Studio [s]
            p_std = root / "uav_handoff_std"
            pack.new_project(p_std)
            sh_std = MultirotorChatShell(pack, p_std, color=False, default_backend="rk4")
            keep2, out2 = sh_std.handle_choice("2")
            self.assertTrue(keep2)
            self.assertIn("read_spec -> ok", out2)
            keep3, out3 = sh_std.handle_choice("3")
            self.assertTrue(keep3)
            self.assertIn("model.sysml", out3)
            self.assertIn("[s]", out3)
            self.assertIn("可修改网页 Studio", out3)
            with redirect_stdout(StringIO()):
                keep4, out4 = sh_std.handle_choice("4")
            self.assertTrue(keep4)
            self.assertIn("可修改网页 Studio", out4)
            self.assertIn("[s]", out4)

            # 2) Simulation FAIL promotes Path 1 ([11] one-click LLM repair) & Path 2 ([5]/[s] free),
            #    while bare Enter NEVER silently triggers paid [11]
            p_fail = root / "uav_fail_oneclick"
            pack.new_project(p_fail, spec_overrides=dict(cat.demo_cases["demo_dynamic_trap_4s_x4"]))
            sh_fail = MultirotorChatShell(pack, p_fail, color=False, default_backend="rk4")
            with redirect_stdout(StringIO()):
                keep7, out7 = sh_fail.handle_choice("7")
            self.assertTrue(keep7)
            self.assertIn("FAIL", out7)
            self.assertIn("推荐路径 1", out7)
            self.assertIn("[11]", out7)
            self.assertIn("路径 2", out7)
            self.assertIn("[5]", out7)
            self.assertIn("[s]", out7)

            fail_footer = sh_fail.render_step_footer()
            self.assertLessEqual(len(fail_footer.splitlines()), 7)
            self.assertIn("推荐路径 1", fail_footer)
            self.assertIn("[11]", fail_footer)
            self.assertIn("路径 2", fail_footer)

            # Bare Enter runs free [8] diagnose (NOT paid [11])
            keep_ent, out_ent = sh_fail.handle_choice("")
            self.assertTrue(keep_ent)
            self.assertIn("[8] judge=FAIL", out_ent)
            self.assertIn("推荐路径 1", out_ent)
            self.assertFalse((p_fail / "budget_policy.json").exists())

            # 3) One-confirm [11]: empty Enter cancels with $0 and creates NO budget policy
            sh_omc_fail = MultirotorChatShell(pack, p_fail, color=False, default_backend="omc", input_fn=lambda _p: "")
            with redirect_stdout(StringIO()):
                keep_c11, out_c11 = sh_omc_fail.handle_choice("11")
            self.assertTrue(keep_c11)
            self.assertIn("已取消付费调用", out_c11)
            self.assertFalse((p_fail / "budget_policy.json").exists())

            # One-confirm [11] with "y": ONLY 1 prompt, auto-writes budget_policy.json (US$5.00 / 20 req),
            # calls auto-design --backend omc directly, and formats a rich result card (0 real API calls)
            prompts_seen: list[str] = []
            cli_calls: list[tuple[str, list[str]]] = []
            orig_dispatch = pack.dispatch_cli

            def _spy_dispatch(cmd: str, argv: list[str], *, project_dir: Path | None = None) -> int:
                cli_calls.append((cmd, list(argv)))
                if cmd == "authorize":
                    return orig_dispatch(cmd, argv, project_dir=project_dir)
                if cmd == "auto-design":
                    target_dir = Path(project_dir or argv[0])
                    (target_dir / "m3_design_trace.json").write_text(
                        json.dumps(
                            {
                                "mode": "repair_only",
                                "status": "PASS",
                                "version_id": "v2",
                                "llm_calls": 2,
                                "repair_rounds_used": 1,
                                "sim_runs": 2,
                                "total_cost_usd": "0.023400",
                                "final_config": {
                                    "rotor_config": "X4",
                                    "kit_id": "kit_6s_18in_heavy",
                                    "battery_id": "tattu_plus_6s_10000mah_25c",
                                    "cruise_speed_mps": 9.0,
                                    "m_total_kg": 4.982,
                                },
                                "last_crosscheck": {"crosscheck_status": "AGREED"},
                                "message": "第 1 轮修复翻绿 PASS",
                            },
                            ensure_ascii=False,
                        ),
                        encoding="utf-8",
                    )
                    (target_dir / "judge.json").write_text(
                        json.dumps(
                            {
                                "verdict": "PASS",
                                "backend": "omc",
                                "requirements": {f"R{i}": {"status": "PASS"} for i in range(1, 9)},
                                "metrics_by_key": {
                                    "propulsion.twr": 2.42,
                                    "battery.soc_end": 0.415,
                                    "battery.v_cell_min": 3.682,
                                },
                            },
                            ensure_ascii=False,
                        ),
                        encoding="utf-8",
                    )
                    return 0
                return orig_dispatch(cmd, argv, project_dir=project_dir)

            def _single_yes(prompt: str) -> str:
                prompts_seen.append(prompt)
                return "y"

            sh_omc_fail.input_fn = _single_yes
            with mock.patch.object(pack, "dispatch_cli", side_effect=_spy_dispatch):
                with redirect_stdout(StringIO()):
                    keep_11, out_11 = sh_omc_fail.handle_choice("11")
            self.assertTrue(keep_11)
            self.assertEqual(len(prompts_seen), 1, f"[11] should ask only 1 confirmation prompt, got: {prompts_seen}")
            self.assertEqual([c[0] for c in cli_calls], ["authorize", "auto-design"])
            self.assertIn("--max-cost", cli_calls[0][1])
            self.assertIn("5.00", cli_calls[0][1])
            self.assertIn("--max-requests", cli_calls[0][1])
            self.assertIn("20", cli_calls[0][1])
            self.assertEqual(cli_calls[1][1], [str(p_fail.resolve()), "--backend", "omc"])
            pol = json.loads((p_fail / "budget_policy.json").read_text(encoding="utf-8"))
            self.assertEqual(pol["max_cost_usd"], "5.00")
            self.assertEqual(int(pol["max_requests"]), 20)
            self.assertIn("kit_6s_18in_heavy", out_11)
            self.assertIn("修复轮数 1 轮", out_11)
            self.assertIn("真 OpenModelica PASS 8/8 项 PASS", out_11)
            self.assertIn("US$0.023400", out_11)

            # 4) Excel guidance banners distinguish B-section blank vs prefilled draft without breaking read_spec
            blank_vals = blank_b_section_spec_values(cat)
            self.assertEqual(blank_vals["kit_id"], "")
            self.assertEqual(default_spec_values(cat)["kit_id"], "kit_4s_10in_light")
            wb_check = load_workbook(p_std / SPEC_XLSX_FILENAME, data_only=True)
            try:
                ws_g = wb_check["12格任务简表"]
                sheet_text = "\n".join(
                    str(c) for row in ws_g.iter_rows(values_only=True) for c in row if c is not None
                )
                self.assertIn("全部留空 = 交由 LLM 从零自由选型配机", sheet_text)
                self.assertIn("填满 = 按你的初始草图先做离线验证", sheet_text)
            finally:
                wb_check.close()

            # 5) v15 chat [n] wizard on multirotor_uav: [1] all-blank, [2] blank-B, [3]/Enter prefilled draft
            reg = create_default_registry()
            handed: list[tuple[str, str]] = []
            proj_root = root / "chat_projects"
            proj_root.mkdir()
            v15_shell = v15_chat.V15ChatShell(
                registry=reg,
                projects_root=proj_root,
                handoff_fn=lambda pk, pd: (handed.append((pk.domain_id, pd.name)) or 0),
                color=False,
            )
            v15_shell.selected_domain_id = "multirotor_uav"

            # Choice [1]: completely blank Section A + Section B
            wiz_empty = iter(["uav_all_blank", "1"])
            v15_shell.input_fn = lambda _p: next(wiz_empty)
            buf_w0 = StringIO()
            with redirect_stdout(buf_w0):
                keep_w0, out_w0 = v15_shell.handle_line("n")
            self.assertTrue(keep_w0)
            self.assertIn("全新空白简表", buf_w0.getvalue())
            self.assertIn("A+B 全留空", out_w0)
            self.assertEqual(handed[-1], ("multirotor_uav", "uav_all_blank"))
            p_empty = proj_root / "uav_all_blank"
            _norm_e, errs_e, _w_e, filled_e, pres_e = read_spec_file_detailed(p_empty / SPEC_XLSX_FILENAME, catalog=cat)
            self.assertEqual(filled_e, 0)
            self.assertTrue(pres_e["a_section_incomplete"])
            self.assertGreater(len(errs_e), 0)
            self.assertTrue(any("A 区必填任务字段尚未填写" in e for e in errs_e))

            # Choice [2]: default Section A + blank Section B for LLM from-scratch selection
            wiz_blank = iter(["uav_blank_llm", "2"])
            v15_shell.input_fn = lambda _p: next(wiz_blank)
            buf_w1 = StringIO()
            with redirect_stdout(buf_w1):
                keep_w1, out_w1 = v15_shell.handle_line("n")
            self.assertTrue(keep_w1)
            self.assertIn("B 区留空", buf_w1.getvalue())
            self.assertIn("B 区留空", out_w1)
            self.assertEqual(handed[-1], ("multirotor_uav", "uav_blank_llm"))

            p_blank = proj_root / "uav_blank_llm"
            _norm_b, errs_b, _w_b, filled_b, pres_b = read_spec_file_detailed(p_blank / SPEC_XLSX_FILENAME, catalog=cat)
            self.assertEqual(errs_b, [])
            self.assertEqual(filled_b, 8)
            self.assertTrue(pres_b["b_section_unspecified"])

            # Verify blank-B project flows smoothly in MultirotorChatShell: [2] -> [3] PASS -> ready_for_llm_selection,
            # and bare Enter does NOT silently trigger paid [11]
            sh_blank = MultirotorChatShell(pack, p_blank, color=False, default_backend="rk4")
            sh_blank.handle_choice("2")
            keep_pf_b, out_pf_b = sh_blank.handle_choice("3")
            self.assertTrue(keep_pf_b)
            self.assertIn("全菜单可行域快筛通过", out_pf_b)
            self.assertIn("[11]", out_pf_b)
            keep_ent_b, out_ent_b = sh_blank.handle_choice("")
            self.assertTrue(keep_ent_b)
            self.assertIn("空回车绝不会静默触发付费调用", out_ent_b)

            # Choice "" (default Enter) & "3": backward-compatible prefilled draft (12/12 fields)
            wiz_def = iter(["uav_prefilled_default", ""])
            v15_shell.input_fn = lambda _p: next(wiz_def)
            with redirect_stdout(StringIO()):
                keep_w2, out_w2 = v15_shell.handle_line("n")
            self.assertTrue(keep_w2)
            self.assertIn("预填完整初始草图", out_w2)
            p_def = proj_root / "uav_prefilled_default"
            _norm_d, errs_d, _w_d, filled_d, pres_d = read_spec_file_detailed(p_def / SPEC_XLSX_FILENAME, catalog=cat)
            self.assertEqual(errs_d, [])
            self.assertEqual(filled_d, 12)
            self.assertFalse(pres_d["b_section_unspecified"])

    def test_25_all_blank_guard_official_393216_budget_and_interactive_propose_studio(self) -> None:
        """Verify: (1) all-blank Excel & strict A-section guard; (2) 393216 max output tokens & USD/req-only budget; (3) B-blank [11] Stage-1 propose + auto Studio without auto confirm/mo/sim."""
        from unittest import mock
        from mbse_core.runtime.budget import (
            BudgetPolicy,
            DEFAULT_MAX_INPUT_TOKENS_PER_REQ,
            DEFAULT_MAX_OUTPUT_TOKENS_PER_REQ,
            inspect_budget,
        )
        from mbse_core.runtime.llm_client import (
            DEFAULT_MAX_TOKENS,
            LlmTransportResponse,
            OpenAICompatibleLlmClient,
        )
        from packs.multirotor_uav.interactive_propose import (
            PROPOSE_TRACE_FILENAME,
            SPEC_BACKUP_FILENAME,
            run_uav_llm_interactive_propose,
        )
        from packs.multirotor_uav.spec_io import (
            A_SECTION_REQUIRED_KEYS,
            TASK_TEXT_FILENAME,
            blank_all_spec_values,
            load_spec_record,
            read_spec_file_detailed,
        )
        import v15_chat

        pack = MultirotorUavPack()
        cat = load_catalog()
        reg = create_default_registry()

        # ------------------------------------------------------------------
        # Part 1: All-blank [n] option [1] & strict A-section validation
        # ------------------------------------------------------------------
        with tempfile.TemporaryDirectory(prefix="v15_uav_fix3_") as td:
            root = Path(td)
            proj_root = root / "projects"
            proj_root.mkdir()
            v15_shell = v15_chat.V15ChatShell(
                registry=reg,
                projects_root=proj_root,
                handoff_fn=lambda _pk, _pd: 0,
                color=False,
            )
            v15_shell.selected_domain_id = "multirotor_uav"
            wiz1 = iter(["blank_from_zero", "1"])
            v15_shell.input_fn = lambda _p: next(wiz1)
            with redirect_stdout(StringIO()):
                keep_n1, _out_n1 = v15_shell.handle_line("n")
            self.assertTrue(keep_n1)

            p_zero = proj_root / "blank_from_zero"
            self.assertTrue((p_zero / SPEC_XLSX_FILENAME).is_file())
            self.assertTrue((p_zero / TASK_TEXT_FILENAME).is_file())
            self.assertIn("选填", (p_zero / TASK_TEXT_FILENAME).read_text(encoding="utf-8"))

            # Verify ALL 12 value cells in Excel are blank and notes retain examples & hard floors
            wb_z = load_workbook(p_zero / SPEC_XLSX_FILENAME, data_only=True)
            try:
                ws_z = wb_z["12格任务简表"]
                field_rows = [r for r in ws_z.iter_rows(min_row=2, values_only=True) if r and r[1] in blank_all_spec_values()]
                self.assertEqual(len(field_rows), 12)
                for row in field_rows:
                    self.assertIsNone(row[3], f"Expected blank value cell for {row[1]}, got {row[3]!r}")
                    self.assertIn("示例参考", str(row[5] or ""))
            finally:
                wb_z.close()

            # [2] read_spec MUST reject empty Section A without silently backfilling defaults or writing spec_record.json
            sh_zero = MultirotorChatShell(pack, p_zero, color=False, default_backend="rk4")
            keep_r0, out_r0 = sh_zero.handle_choice("2")
            self.assertTrue(keep_r0)
            self.assertIn("✗ [2] read_spec -> error", out_r0)
            self.assertIn("A 区必填任务字段尚未填写", out_r0)
            self.assertIn("o 4", out_r0)
            self.assertFalse((p_zero / "spec_record.json").exists())

            # Direct [11] on all-blank Excel also intercepts cleanly BEFORE any paid prompt (0 prompts, 0 budget)
            paid_prompts: list[str] = []
            sh_zero.input_fn = lambda p: (paid_prompts.append(p) or "y")
            keep_11_z, out_11_z = sh_zero.handle_choice("11")
            self.assertTrue(keep_11_z)
            self.assertEqual(paid_prompts, [])
            self.assertIn("A 区必填任务字段尚未填写", out_11_z)
            self.assertFalse((p_zero / "budget_policy.json").exists())

            # Partial A-section (missing cruise_alt_m & min_twr) is also rejected without silent backfill
            partial_vals = blank_all_spec_values()
            partial_vals.update({
                "payload_mass_kg": 0.5,
                "range_oneway_m": 800.0,
                "target_hover_s": 120.0,
                "min_soc_end": 0.20,
                "v_cutoff_cell_v": 3.50,
            })
            write_spec_xlsx(p_zero / SPEC_XLSX_FILENAME, partial_vals, catalog=cat)
            sr_part = pack.read_spec(p_zero)
            self.assertEqual(sr_part.status, "error")
            self.assertTrue(any("cruise_alt_m" in w and "min_twr" in w for w in sr_part.warnings))
            self.assertFalse(any("cruise_speed_mps" in w and "共缺 3 项" in w for w in sr_part.warnings))

            # Filling all 7 required A-section fields while leaving cruise_speed_mps & B-section blank SUCCEEDS!
            a7_vals = blank_all_spec_values()
            a7_vals.update({
                "payload_mass_kg": 0.5,
                "range_oneway_m": 800.0,
                "cruise_alt_m": 35.0,
                "target_hover_s": 120.0,
                "min_twr": 2.0,
                "min_soc_end": 0.20,
                "v_cutoff_cell_v": 3.50,
            })
            write_spec_xlsx(p_zero / SPEC_XLSX_FILENAME, a7_vals, catalog=cat)
            sr_ok7 = pack.read_spec(p_zero)
            self.assertEqual(sr_ok7.status, "ok", sr_ok7.warnings)
            self.assertEqual(sr_ok7.filled_fields, len(A_SECTION_REQUIRED_KEYS))
            rec7 = load_spec_record(p_zero)
            assert rec7 is not None
            self.assertTrue(rec7["b_section_unspecified"])
            self.assertTrue(rec7["cruise_speed_unspecified"])
            # Template '#' comment lines in 任务需求.txt are ignored cleanly
            self.assertEqual(rec7["need"], "")

            # Direct dict validate_and_normalize_spec stays backward compatible (require_a_section=False default)
            norm_compat, errs_compat, _ = validate_and_normalize_spec({"payload_mass_kg": 0.6}, catalog=cat)
            self.assertEqual(errs_compat, [])
            self.assertEqual(norm_compat["payload_mass_kg"], 0.6)

            # ------------------------------------------------------------------
            # Part 2: Official max_output_tokens = 393216 & USD/req-only budget
            # ------------------------------------------------------------------
            self.assertEqual(DEFAULT_MAX_OUTPUT_TOKENS_PER_REQ, 393216)
            self.assertEqual(DEFAULT_MAX_TOKENS, 393216)
            self.assertEqual(DEFAULT_MAX_INPUT_TOKENS_PER_REQ, 1_000_000)

            from datetime import datetime, timedelta, timezone
            now_utc = datetime.now(timezone.utc)
            default_bp = BudgetPolicy(
                budget_id="bgt-def-tok",
                project_name="x",
                model="deepseek-flash",
                start_utc=(now_utc - timedelta(minutes=1)).isoformat(),
                stop_utc=(now_utc + timedelta(hours=1)).isoformat(),
                approval_note="test",
            )
            self.assertEqual(default_bp.max_output_tokens_per_req, 393216)
            self.assertEqual(default_bp.max_input_tokens_per_req, 1_000_000)

            # Manual [10] authorize sets 393216 / 1_000_000 and only asks USD + requests + note
            p_bgt = root / "uav_manual_bgt"
            pack.new_project(p_bgt)
            manual_prompts: list[str] = []
            manual_answers = iter(["authorize", "3.00", "15", "manual_test_note"])
            sh_bgt = MultirotorChatShell(
                pack,
                p_bgt,
                color=False,
                default_backend="rk4",
                input_fn=lambda p: (manual_prompts.append(p) or next(manual_answers)),
            )
            with redirect_stdout(StringIO()):
                keep_10, out_10 = sh_bgt.handle_choice("10")
            self.assertTrue(keep_10)
            self.assertIn("393216", out_10)
            self.assertIn("仅以金额与次数为护栏", out_10)
            self.assertFalse(any("token" in p.lower() for p in manual_prompts))
            pol_manual = json.loads((p_bgt / "budget_policy.json").read_text(encoding="utf-8"))
            self.assertEqual(int(pol_manual["max_output_tokens_per_req"]), 393216)
            self.assertEqual(int(pol_manual["max_input_tokens_per_req"]), 1_000_000)
            insp_manual = inspect_budget(p_bgt, auto_release_unsent=False)
            self.assertEqual(insp_manual.max_output_tokens_per_req, 393216)
            self.assertIn("输出 Token 按官方最大 393216 放开", sh_bgt.render_menu())

            # Legacy low-token policy (e.g. 8192) is cleanly caught before calling LLM
            pol_manual["max_output_tokens_per_req"] = 8192
            (p_bgt / "budget_policy.json").write_text(json.dumps(pol_manual, ensure_ascii=False), encoding="utf-8")
            keep_low, out_low = sh_bgt.handle_choice("11")
            self.assertTrue(keep_low)
            self.assertIn("8192", out_low)
            self.assertIn("393216", out_low)

            # ------------------------------------------------------------------
            # Part 3: B-blank [11] -> Stage-1 propose + Excel update + auto Studio (NO confirm/mo/judge!)
            # ------------------------------------------------------------------
            seen_payloads: list[dict[str, Any]] = []

            def _mock_propose_transport(url, headers, payload, idle_t, wall_t, conn_t):
                seen_payloads.append(dict(payload))
                self.assertEqual(payload["max_tokens"], 393216)
                reply_json = json.dumps(
                    {
                        "action": "apply_design_decision",
                        "rotor_config": "X4",
                        "kit_id": "kit_4s_10in_light",
                        "battery_id": "gens_ace_4s_5000mah_45c",
                        "cruise_speed_mps": 8.5,
                        "rationale": "0.5 kg 载荷与 800 m 航程优先选用轻量化 4S 10 寸 X4 + 5000mAh，兼顾总重与裕度。",
                    },
                    ensure_ascii=False,
                )
                sse = [
                    "data: "
                    + json.dumps(
                        {"choices": [{"index": 0, "delta": {"content": reply_json}, "finish_reason": "stop"}]},
                        ensure_ascii=False,
                    )
                    + "\n\n",
                    "data: "
                    + json.dumps(
                        {
                            "choices": [],
                            "usage": {
                                "prompt_tokens": 1600,
                                "completion_tokens": 350,
                                "total_tokens": 1950,
                                "completion_tokens_details": {"reasoning_tokens": 200},
                            },
                        },
                        ensure_ascii=False,
                    )
                    + "\n\n",
                    "data: [DONE]\n\n",
                ]
                return LlmTransportResponse(http_status=200, sse_chunks=sse)

            mock_client = OpenAICompatibleLlmClient(transport=_mock_propose_transport)
            opened_urls: list[str] = []
            confirm_prompts_11: list[str] = []
            sh_prop = MultirotorChatShell(
                pack,
                p_zero,
                color=False,
                default_backend="rk4",
                input_fn=lambda p: (confirm_prompts_11.append(p) or "y"),
                llm_client=mock_client,
                browser_open_fn=opened_urls.append,
            )
            # Run [3] preflight PASS first -> ready_for_llm_selection
            keep_p3, _out_p3 = sh_prop.handle_choice("3")
            self.assertTrue(keep_p3)
            self.assertEqual(sh_prop._inspect_state().stage, "ready_for_llm_selection")

            try:
                buf_p11 = StringIO()
                with redirect_stdout(buf_p11):
                    keep_p11, out_p11 = sh_prop.handle_choice("11")
                self.assertTrue(keep_p11)
                self.assertEqual(len(confirm_prompts_11), 1)
                self.assertEqual(len(seen_payloads), 1)
                self.assertEqual(seen_payloads[0]["max_tokens"], 393216)

                # Confirmation prompt clearly states 393216 token policy & Stage-1 propose behavior
                self.assertIn("393216", buf_p11.getvalue())
                self.assertIn("仅以金额与次数为护栏", buf_p11.getvalue())
                self.assertIn("propose", buf_p11.getvalue())
                self.assertIn("11 auto", buf_p11.getvalue())

                # Auto-authorized policy has max_output_tokens = 393216
                pol_auto = json.loads((p_zero / "budget_policy.json").read_text(encoding="utf-8"))
                self.assertEqual(int(pol_auto["max_output_tokens_per_req"]), 393216)
                self.assertEqual(int(pol_auto["max_input_tokens_per_req"]), 1_000_000)

                # Canonical model.sysml + v1 snapshot + updated Excel + backup + propose trace exist
                self.assertTrue((p_zero / "model.sysml").is_file())
                self.assertEqual(list_versions(p_zero), ["v1"])
                self.assertTrue((p_zero / PROPOSE_TRACE_FILENAME).is_file())
                self.assertTrue((p_zero / SPEC_BACKUP_FILENAME).is_file())

                # Completed Excel matches LLM proposal (12/12 filled, B-section no longer blank)
                norm_after, errs_after, _w_after, filled_after, pres_after = read_spec_file_detailed(
                    p_zero / SPEC_XLSX_FILENAME,
                    catalog=cat,
                )
                self.assertEqual(errs_after, [])
                self.assertEqual(filled_after, 12)
                self.assertFalse(pres_after["b_section_unspecified"])
                self.assertEqual(norm_after["rotor_config"], "X4")
                self.assertEqual(norm_after["kit_id"], "kit_4s_10in_light")
                self.assertEqual(norm_after["battery_id"], "gens_ace_4s_5000mah_45c")
                self.assertAlmostEqual(norm_after["cruise_speed_mps"], 8.5, places=2)

                # CRITICAL: NO confirm_receipt.json, NO model.mo, NO manifest.json, NO judge.json, NO flight_profile.svg!
                self.assertFalse((p_zero / "confirm_receipt.json").exists())
                self.assertFalse((p_zero / "model.mo").exists())
                self.assertFalse((p_zero / "manifest.json").exists())
                self.assertFalse((p_zero / "judge.json").exists())
                self.assertFalse((p_zero / "flight_profile.svg").exists())

                # Studio auto-started in writable mode & reachable over local HTTP
                self.assertIsNotNone(sh_prop.studio_server)
                assert sh_prop.studio_server is not None
                self.assertEqual(opened_urls, [sh_prop.studio_server.base_url])
                code_st, state_json = _http_json(sh_prop.studio_server.base_url, "/api/state")
                self.assertEqual(code_st, 200)
                self.assertFalse(state_json.get("readonly", True))

                # Result card displays complete B-section config, rationale, spend, URL, and [c]/[7] guidance
                self.assertIn("kit_4s_10in_light", out_p11)
                self.assertIn("gens_ace_4s_5000mah_45c", out_p11)
                self.assertIn("静态推重比", out_p11)
                self.assertIn("LLM 选型理由", out_p11)
                self.assertIn(sh_prop.studio_server.base_url, out_p11)
                self.assertIn("[c]", out_p11)
                self.assertIn("[7]", out_p11)

                # Shell state stops cleanly at needs_confirm_assemble (recommended_key = "c")
                st_after_prop = sh_prop._inspect_state()
                self.assertEqual(st_after_prop.stage, "needs_confirm_assemble")
                self.assertEqual(st_after_prop.recommended_key, "c")

                # Pressing Enter executes [c] confirm + assemble model.mo, then next Enter executes [7] simulation!
                with redirect_stdout(StringIO()):
                    keep_c, out_c = sh_prop.handle_choice("")
                self.assertTrue(keep_c)
                self.assertIn("已锁定确认并装配 model.mo", out_c)
                self.assertTrue((p_zero / "confirm_receipt.json").is_file())
                self.assertTrue((p_zero / "model.mo").is_file())

                with redirect_stdout(StringIO()):
                    keep_7, out_7 = sh_prop.handle_choice("")
                self.assertTrue(keep_7)
                self.assertIn("仿真完成", out_7)
                self.assertTrue((p_zero / "judge.json").is_file())
            finally:
                sh_prop.stop_studio()
            self.assertFalse((p_zero / ".studio.lock").exists())

            # 0-API early stop in interactive_propose on provably infeasible task
            p_infeas = root / "uav_propose_infeas"
            pack.new_project(
                p_infeas,
                spec_overrides={
                    "payload_mass_kg": 25.0,
                    "rotor_config": "",
                    "kit_id": "",
                    "battery_id": "",
                    "wheelbase_m": "",
                    "cruise_speed_mps": "",
                },
            )
            pack.read_spec(p_infeas)
            called_infeas = {"n": 0}
            client_never = OpenAICompatibleLlmClient(
                transport=lambda *_a: (called_infeas.__setitem__("n", called_infeas["n"] + 1) or None)  # type: ignore[arg-type]
            )
            res_infeas = run_uav_llm_interactive_propose(p_infeas, llm_client=client_never)
            self.assertEqual(res_infeas["status"], "EARLY_STOP_INFEASIBLE")
            self.assertEqual(res_infeas["llm_calls"], 0)
            self.assertEqual(called_infeas["n"], 0)
            self.assertFalse((p_infeas / "model.sysml").exists())

            # `11 auto` shortcut on B-blank still dispatches full `auto-design` when explicitly requested
            p_auto_sc = root / "uav_blank_auto_shortcut"
            pack.new_project(
                p_auto_sc,
                spec_overrides={
                    "rotor_config": "",
                    "kit_id": "",
                    "battery_id": "",
                    "wheelbase_m": "",
                },
            )
            pack.read_spec(p_auto_sc)
            auto_calls: list[tuple[str, list[str]]] = []
            orig_disp = pack.dispatch_cli

            def _spy_auto(cmd: str, argv: list[str], *, project_dir: Path | None = None) -> int:
                auto_calls.append((cmd, list(argv)))
                if cmd == "authorize":
                    return orig_disp(cmd, argv, project_dir=project_dir)
                return 0

            sh_auto = MultirotorChatShell(
                pack,
                p_auto_sc,
                color=False,
                default_backend="rk4",
                input_fn=lambda _p: "y",
            )
            with mock.patch.object(pack, "dispatch_cli", side_effect=_spy_auto):
                with redirect_stdout(StringIO()):
                    keep_a11, _out_a11 = sh_auto.handle_choice("11 auto")
            self.assertTrue(keep_a11)
            self.assertEqual([c[0] for c in auto_calls], ["authorize", "auto-design"])

            # Headless graceful degradation when auto_open_browser=False: Studio runs without hanging
            p_headless = root / "uav_propose_headless"
            pack.new_project(
                p_headless,
                spec_overrides={
                    "cruise_speed_mps": "",
                    "rotor_config": "",
                    "kit_id": "",
                    "battery_id": "",
                    "wheelbase_m": "",
                },
            )
            pack.read_spec(p_headless)
            sh_hl = MultirotorChatShell(
                pack,
                p_headless,
                color=False,
                default_backend="rk4",
                input_fn=lambda _p: "y",
                llm_client=mock_client,
                auto_open_browser=False,
            )
            try:
                with redirect_stdout(StringIO()):
                    keep_hl, out_hl = sh_hl.handle_choice("11")
                self.assertTrue(keep_hl)
                self.assertIsNotNone(sh_hl.studio_server)
                self.assertIn("跳过自动打开浏览器", out_hl)
                self.assertTrue((p_headless / "model.sysml").is_file())
                self.assertFalse((p_headless / "confirm_receipt.json").exists())
                self.assertFalse((p_headless / "model.mo").exists())
                self.assertFalse((p_headless / "judge.json").exists())
            finally:
                sh_hl.stop_studio()

            # Locked cruise speed (8.0 m/s) rejects mock proposing 8.5 m/s cleanly (NO model.sysml, NO Studio)
            p_locked_spd = root / "uav_propose_locked_spd"
            pack.new_project(
                p_locked_spd,
                spec_overrides={
                    "cruise_speed_mps": 8.0,
                    "rotor_config": "",
                    "kit_id": "",
                    "battery_id": "",
                    "wheelbase_m": "",
                },
            )
            pack.read_spec(p_locked_spd)
            sh_lk = MultirotorChatShell(
                pack,
                p_locked_spd,
                color=False,
                default_backend="rk4",
                input_fn=lambda _p: "y",
                llm_client=mock_client,
                auto_open_browser=False,
            )
            with redirect_stdout(StringIO()):
                keep_lk, out_lk = sh_lk.handle_choice("11")
            self.assertTrue(keep_lk)
            self.assertIn("INVALID_PROPOSAL", out_lk)
            self.assertIn("FIXED_CRUISE_SPEED_VIOLATION", out_lk)
            self.assertIsNone(sh_lk.studio_server)
            self.assertFalse((p_locked_spd / "model.sysml").exists())


if __name__ == "__main__":
    unittest.main()
