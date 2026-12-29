"""R2b end-to-end offline regression tests for V15 capability-driven multi-domain Studio.

Covers:
1. ``StudioDomainAdapter`` Protocol & ``GenericSysmlStudioAdapter`` multi-view / Grid / Judge Overlay / eIDS;
2. ``GenericStudioServer(port=0)`` on ``127.0.0.1``: ``/api/state``, static offline assets (zero CDN),
   ``/api/events`` SSE live stream;
3. ``/api/patch`` normal edit + R1 provenance downgrade + ``@Locked`` gate & unlock + SHA-256 409 conflict
   + 400 injection/default validation;
4. ``/api/undo`` & ``/api/redo`` exact byte/SHA restoration + ``/api/layout`` & ``/api/layout/reset``;
5. ``.studio.lock`` single-writer lock + HTTP 413 payload limit + HTTP 400 malformed JSON;
6. ``/api/eids/check``, ``/api/simulate`` hook, and ``/api/export`` (SVG / Draw.io / HTML / 12-table SQLite);
7. ``week15`` automatic forced read-only protection with zero bytes written & cache redirection;
8. ``v15 studio`` CLI routing split (``v14_legacy`` vs ``mbse_core`` & ``week15`` auto-readonly).
All tests run 100% offline with 0 API cost.
"""

from __future__ import annotations

import hashlib
from http.client import HTTPConnection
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
from contextlib import redirect_stderr, redirect_stdout
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

WEEK16_DIR = Path(__file__).resolve().parents[1]
if str(WEEK16_DIR) not in sys.path:
    sys.path.insert(0, str(WEEK16_DIR))

from mbse_core.eids import EidsProjectionPolicy, FieldCatalogEntry  # noqa: E402
from mbse_core.eids.exporter import STANDARD_TABLES, STANDARD_VIEWS
from mbse_core.registry import DomainRegistry
from mbse_core.runtime.project_store import write_project_manifest
from mbse_core.studio import (
    GenericStudioServer,
    GenericStudioSession,
    GenericSysmlStudioAdapter,
    LOCK_FILENAME,
    StudioDomainAdapter,
    StudioLockError,
)
from mbse_core.sysml.parser import ensure_parser_warmed
from packs.protocol import (
    DerivationResult,
    DesignPromptResult,
    DiagnoseResult,
    EidsPolicyAwarePack,
    EidsResult,
    JudgeResult,
    ModelicaAssembleResult,
    PackCapabilities,
    PackDescriptor,
    PreflightResult,
    SimulatablePack,
    SimulationResult,
    SpecReadResult,
    SysmlBuildResult,
)
from packs.stair_climber.pack import StairClimberPack
import v15

SAMPLE_UAV_SYSML = WEEK16_DIR / "m0_probe" / "sample_uav_full.sysml"

_PASSING_UAV_JUDGE: dict[str, Any] = {
    "propulsion": {"twr": 2.45},
    "battery": {"soc_end": 0.42, "v_bus_min": 14.8},
    "esc": {"i_max_a": 15.2},
    "geometry": {"tip_clearance_m": 0.042},
}

_MIXED_UAV_JUDGE: dict[str, Any] = {
    "propulsion": {"twr": 2.35},
    "battery": {"soc_end": 0.14, "v_bus_min": 14.6},
    "esc": {"i_max_a": 16.0},
    "geometry": {"tip_clearance_m": 0.038},
}


def _http_json(
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    body: dict[str, Any] | bytes | None = None,
    content_type: str = "application/json",
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    data: bytes | None
    headers: dict[str, str] = {}
    if isinstance(body, bytes):
        data = body
        if content_type:
            headers["Content-Type"] = content_type
    elif body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        if content_type:
            headers["Content-Type"] = content_type
    else:
        data = None
        if method == "POST":
            headers["Content-Length"] = "0"
    if extra_headers:
        headers.update(extra_headers)

    req = Request(base_url + path, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw)
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {"raw": raw}
        return exc.code, payload


def _http_text(base_url: str, path: str) -> tuple[int, str, str]:
    with urlopen(base_url + path, timeout=15) as resp:
        return resp.status, resp.headers.get("Content-Type", ""), resp.read().decode("utf-8")


def _snapshot_tree(root: Path) -> list[tuple[str, int, str]]:
    entries: list[tuple[str, int, str]] = []
    for p in sorted(root.rglob("*")):
        rel = str(p.relative_to(root)).replace("\\", "/")
        if p.is_file():
            data = p.read_bytes()
            entries.append((rel, len(data), hashlib.sha256(data).hexdigest()))
        else:
            entries.append((rel + "/", -1, "dir"))
    return entries


def _create_uav_project(
    root: Path,
    *,
    judge_data: dict[str, Any] | None = None,
    with_manifest: bool = True,
    clean_all_origins: bool = False,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    src = SAMPLE_UAV_SYSML.read_text(encoding="utf-8")
    if clean_all_origins:
        # Also explicitly redefine pdb.burstCurrentMaxA with @Origin so all scalars carry controlled provenance
        src = src.replace(
            ':>> contCurrentMaxA = 60.0 { @Origin { level = "L1"; refId = "holybro_s500_v2"; } }',
            ':>> contCurrentMaxA = 60.0 { @Origin { level = "L1"; refId = "holybro_s500_v2"; } }\n'
            '                :>> burstCurrentMaxA = 100.0 { @Origin { level = "L1"; refId = "holybro_s500_v2"; } }',
        )
    (root / "model.sysml").write_text(src, encoding="utf-8", newline="\n")
    if judge_data is not None:
        (root / "judge.json").write_text(
            json.dumps(judge_data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    if with_manifest:
        write_project_manifest(
            root,
            domain="multirotor_uav",
            pack_version="0.1.0",
            overwrite=True,
        )
    return root


class _DummyUavPack:
    """Minimal mbse_core-backed domain pack for testing v15 studio routing split."""

    def __init__(self) -> None:
        self._descriptor = PackDescriptor(
            domain_id="multirotor_uav",
            display_name="多旋翼无人机（测试替身）",
            pack_version="0.1.0",
            description="R2b Studio 分流验证用替身领域包。",
            supported_commands=("status", "studio"),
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
        return project_dir

    def dispatch_cli(self, command: str, argv: list[str], *, project_dir: Path | None = None) -> int:
        return 0

    def launch_chat(self, project_dir: Path | None = None, argv: list[str] | None = None) -> int:
        return 0

    def read_spec(self, project_dir: Path, **kwargs: Any) -> SpecReadResult:
        return SpecReadResult(status="ok", project_dir=project_dir)

    def preflight(self, project_dir: Path, **kwargs: Any) -> PreflightResult:
        return PreflightResult(status="PASS")

    def build_design_prompt(self, project_dir: Path, **kwargs: Any) -> DesignPromptResult:
        return DesignPromptResult(status="ok", project_dir=project_dir)

    def derive_parameters(self, project_dir: Path, **kwargs: Any) -> DerivationResult:
        return DerivationResult(status="ok")

    def build_sysml(self, project_dir: Path, **kwargs: Any) -> SysmlBuildResult:
        return SysmlBuildResult(status="ok", sysml_path=project_dir / "model.sysml", parse_mode="SLL", ir_kind="generic")

    def build_eids(self, project_dir: Path, **kwargs: Any) -> EidsResult:
        return EidsResult(status="PASS")

    def assemble_modelica(self, project_dir: Path, **kwargs: Any) -> ModelicaAssembleResult:
        return ModelicaAssembleResult(status="PASS")

    def judge(self, project_dir: Path, **kwargs: Any) -> JudgeResult:
        return JudgeResult(status="NOT_RUN")

    def diagnose(self, project_dir: Path, **kwargs: Any) -> DiagnoseResult:
        return DiagnoseResult(status="ok")


class TestR2bStudioEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        ensure_parser_warmed(announce=False)

    def test_01_adapter_state_multiview_capabilities_and_offline_assets(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v15_r2b_uav_") as td:
            proj = _create_uav_project(Path(td) / "uav_demo", judge_data=_MIXED_UAV_JUDGE)
            adapter = GenericSysmlStudioAdapter(domain_id="multirotor_uav", pack_version="0.1.0")
            self.assertIsInstance(adapter, StudioDomainAdapter)

            with GenericStudioServer(proj, adapter=adapter, port=0) as srv:
                self.assertEqual(srv.host, "127.0.0.1")
                self.assertGreater(srv.port, 0)

                code, st = _http_json(srv.base_url, "/api/state")
                self.assertEqual(code, 200)
                self.assertEqual(st["schema"], "v15_studio_state_v1")
                self.assertEqual(st["domain"], "multirotor_uav")
                self.assertEqual(st["package_name"], "MultirotorUAV_Full")
                self.assertEqual(st["parse_mode"], "SLL")
                self.assertFalse(st["readonly"])

                caps = st["capabilities"]
                self.assertEqual(caps["studio_backend"], "mbse_core")
                self.assertEqual(
                    caps["studio_views"],
                    ["GeneralView", "InterconnectionView", "RequirementView", "GridView"],
                )
                self.assertTrue(caps["can_patch_scalars"])
                self.assertFalse(caps["can_edit_struct"])
                self.assertFalse(caps["can_simulate"])
                self.assertTrue(caps["has_grid"])
                self.assertTrue(caps["has_judge_overlay"])
                self.assertTrue(caps["has_eids"])

                # All 3 diagram views laid out and SVG zero-clipped
                self.assertTrue(st["layout_report"]["all_views_passed"])
                self.assertTrue(st["layout_report"]["all_svg_in_bounds"])
                for vn in ("GeneralView", "InterconnectionView", "RequirementView"):
                    self.assertIn(vn, st["svg_by_view"])
                    self.assertIn("v14-clickable", st["svg_by_view"][vn])

                # GridView, browser tree & elements index populated
                self.assertIsNotNone(st["grid_view"])
                self.assertGreaterEqual(len(st["grid_view"]["parameters"]), 15)
                self.assertEqual(len(st["grid_view"]["requirements"]), 5)
                self.assertIn("req:R1", st["elements_index"])
                self.assertIn("ver:SimulationJudge", st["elements_index"])

                # Judge overlay reflects R2 FAIL (0.14 < 0.20) while others PASS
                judge = st["judge_overlay"]
                self.assertTrue(judge["available"])
                self.assertEqual(judge["overall_status"], "FAIL")
                self.assertEqual(judge["counts"]["PASS"], 4)
                self.assertEqual(judge["counts"]["FAIL"], 1)
                self.assertEqual(judge["requirements"]["R2"]["status"], "FAIL")
                self.assertLess(judge["requirements"]["R2"]["margin"], 0.0)
                self.assertEqual(judge["requirements"]["R1"]["status"], "PASS")
                self.assertGreater(judge["requirements"]["R1"]["margin"], 0.0)

                # Offline static assets served with zero http:// or https:// CDN references
                for route, expected_ct in (
                    ("/", "text/html"),
                    ("/app.js", "application/javascript"),
                    ("/style.css", "text/css"),
                ):
                    scode, ctype, text = _http_text(srv.base_url, route)
                    self.assertEqual(scode, 200)
                    self.assertIn(expected_ct, ctype)
                    self.assertNotRegex(text, re.compile(r"https?://", re.IGNORECASE))

    def test_02_sse_events_connected_and_patch_broadcast(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v15_r2b_sse_") as td:
            proj = _create_uav_project(Path(td) / "uav_sse")
            with GenericStudioServer(proj, port=0) as srv:
                events: list[tuple[str, dict[str, Any]]] = []
                connected_evt = threading.Event()
                changed_evt = threading.Event()

                def _reader() -> None:
                    conn = HTTPConnection(srv.host, srv.port, timeout=10)
                    try:
                        conn.request("GET", "/api/events")
                        resp = conn.getresponse()
                        self.assertEqual(resp.status, 200)
                        cur_event = ""
                        while True:
                            line = resp.readline()
                            if not line:
                                break
                            decoded = line.decode("utf-8", errors="replace").strip()
                            if decoded.startswith("event:"):
                                cur_event = decoded.split(":", 1)[1].strip()
                            elif decoded.startswith("data:"):
                                payload = json.loads(decoded.split(":", 1)[1].strip())
                                events.append((cur_event, payload))
                                if cur_event == "connected":
                                    connected_evt.set()
                                elif cur_event == "state_changed":
                                    changed_evt.set()
                                    break
                    finally:
                        conn.close()

                t = threading.Thread(target=_reader, daemon=True)
                t.start()
                self.assertTrue(connected_evt.wait(timeout=5.0), "未在 5 秒内收到 SSE connected 事件")

                _, st = _http_json(srv.base_url, "/api/state")
                pcode, pres = _http_json(
                    srv.base_url,
                    "/api/patch",
                    method="POST",
                    body={
                        "edits": [{"path": "airframe.cdAreaM2", "new_value": 0.072}],
                        "expected_sha256": st["source_sha256"],
                    },
                )
                self.assertEqual(pcode, 200, pres)
                self.assertTrue(changed_evt.wait(timeout=5.0), "修改参数后未收到 SSE state_changed 推送")
                t.join(timeout=3.0)

                ev_names = [e[0] for e in events]
                self.assertIn("connected", ev_names)
                self.assertIn("state_changed", ev_names)

    def test_03_patch_normal_locked_provenance_downgrade_409_and_validation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v15_r2b_patch_") as td:
            proj = _create_uav_project(Path(td) / "uav_patch")
            sysml_path = proj / "model.sysml"

            with GenericStudioServer(proj, port=0) as srv:
                _, st0 = _http_json(srv.base_url, "/api/state")
                sha0 = st0["source_sha256"]

                # 1. Normal unlocked edit: airframe.cdAreaM2 (L0 -> user/patched provenance downgrade)
                code1, res1 = _http_json(
                    srv.base_url,
                    "/api/patch",
                    method="POST",
                    body={
                        "edits": [{"path": "airframe.cdAreaM2", "new_value": 0.075}],
                        "expected_sha256": sha0,
                        "unlock_confirmed": False,
                    },
                )
                self.assertEqual(code1, 200, res1)
                self.assertEqual(res1["status"], "ok")
                self.assertTrue(res1["written"])
                self.assertEqual(res1["parse_mode"], "SLL")
                self.assertGreaterEqual(len(res1["provenance_changes"]), 1)
                self.assertEqual(res1["provenance_changes"][0]["previous_origin_level"], "L0")
                self.assertEqual(res1["provenance_changes"][0]["new_origin_level"], "user")
                self.assertEqual(res1["provenance_changes"][0]["new_origin_ref"], "patched")
                sha1 = res1["source_sha256"]
                self.assertNotEqual(sha1, sha0)
                disk_text1 = sysml_path.read_text(encoding="utf-8")
                self.assertIn(':>> cdAreaM2 = 0.075 { @Origin { level = "user"; refId = "patched"; } }', disk_text1)

                # 2. @Locked attribute without unlock_confirmed -> blocked cleanly, zero disk write
                code2, res2 = _http_json(
                    srv.base_url,
                    "/api/patch",
                    method="POST",
                    body={
                        "edits": [{"path": "Mission.payloadMassKg", "new_value": 0.55}],
                        "expected_sha256": sha1,
                        "unlock_confirmed": False,
                    },
                )
                self.assertEqual(code2, 200)
                self.assertEqual(res2["status"], "locked_confirmation_required")
                self.assertFalse(res2["written"])
                self.assertEqual(res2["locked_items"][0]["path"], "Mission.payloadMassKg")
                self.assertEqual(hashlib.sha256(sysml_path.read_bytes()).hexdigest(), sha1)

                # 3. @Locked attribute WITH unlock_confirmed=True -> written + provenance downgraded
                code3, res3 = _http_json(
                    srv.base_url,
                    "/api/patch",
                    method="POST",
                    body={
                        "edits": [{"path": "Mission.payloadMassKg", "new_value": 0.55}],
                        "expected_sha256": sha1,
                        "unlock_confirmed": True,
                    },
                )
                self.assertEqual(code3, 200, res3)
                self.assertEqual(res3["status"], "ok")
                self.assertTrue(res3["written"])
                self.assertTrue(res3["applied"][0]["unlocked"])
                self.assertEqual(res3["provenance_changes"][0]["new_origin_level"], "user")
                self.assertEqual(res3["provenance_changes"][0]["new_origin_ref"], "patched")
                sha2 = res3["source_sha256"]
                self.assertNotEqual(sha2, sha1)
                self.assertIn("payloadMassKg : Real = 0.55", sysml_path.read_text(encoding="utf-8"))

                # 4. SHA-256 409 optimistic lock conflict with stale sha0
                code4, res4 = _http_json(
                    srv.base_url,
                    "/api/patch",
                    method="POST",
                    body={
                        "edits": [{"path": "fc.avionicsPowerW", "new_value": 9.5}],
                        "expected_sha256": sha0,
                    },
                )
                self.assertEqual(code4, 409)
                self.assertEqual(res4["status"], "conflict")
                self.assertEqual(res4["current_sha256"], sha2)
                self.assertEqual(hashlib.sha256(sysml_path.read_bytes()).hexdigest(), sha2)

                # 4b. External disk drift detected even when expected_sha256 is omitted -> HTTP 409
                sysml_path.write_text(
                    sysml_path.read_text(encoding="utf-8") + "\n// external edit\n",
                    encoding="utf-8",
                )
                code4b, res4b = _http_json(
                    srv.base_url,
                    "/api/patch",
                    method="POST",
                    body={"edits": [{"path": "fc.avionicsPowerW", "new_value": 9.5}]},
                )
                self.assertEqual(code4b, 409)
                self.assertEqual(res4b["status"], "conflict")
                # Reload refreshes session snapshot cleanly
                c_rel, st_rel = _http_json(srv.base_url, "/api/state?reload=1")
                self.assertEqual(c_rel, 200)
                sha2 = st_rel["source_sha256"]

                # 5. Injection / inherited default rejected with HTTP 400
                code5, _ = _http_json(
                    srv.base_url,
                    "/api/patch",
                    method="POST",
                    body={
                        "edits": [{"path": "fc.avionicsPowerW", "new_value": "9.0; part evil {}"}],
                        "expected_sha256": sha2,
                    },
                )
                self.assertEqual(code5, 400)
                code6, _ = _http_json(
                    srv.base_url,
                    "/api/patch",
                    method="POST",
                    body={
                        "edits": [{"path": "pdb.burstCurrentMaxA", "new_value": 120.0}],
                        "expected_sha256": sha2,
                    },
                )
                self.assertEqual(code6, 400)

                # 6. /api/simulate without registered hook returns HTTP 501 unsupported
                code7, res7 = _http_json(srv.base_url, "/api/simulate", method="POST", body={})
                self.assertEqual(code7, 501)
                self.assertEqual(res7["status"], "unsupported")

    def test_04_undo_redo_and_layout_persistence_reset(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v15_r2b_hist_") as td:
            proj = _create_uav_project(Path(td) / "uav_hist")
            sysml_path = proj / "model.sysml"
            orig_bytes = sysml_path.read_bytes()
            sha0 = hashlib.sha256(orig_bytes).hexdigest()

            with GenericStudioServer(proj, port=0) as srv:
                # Patch #1 & Patch #2
                c1, r1 = _http_json(
                    srv.base_url,
                    "/api/patch",
                    method="POST",
                    body={"edits": {"airframe.cdAreaM2": 0.085}, "expected_sha256": sha0},
                )
                self.assertEqual(c1, 200)
                sha1 = r1["source_sha256"]

                c2, r2 = _http_json(
                    srv.base_url,
                    "/api/patch",
                    method="POST",
                    body={"edits": {"fc.avionicsPowerW": 11.2}, "expected_sha256": sha1},
                )
                self.assertEqual(c2, 200)
                sha2 = r2["source_sha256"]
                self.assertTrue(r2["state"]["history"]["can_undo"])
                self.assertFalse(r2["state"]["history"]["can_redo"])

                # Undo #1 -> sha1
                cu1, ru1 = _http_json(srv.base_url, "/api/undo", method="POST", body={"expected_sha256": sha2})
                self.assertEqual(cu1, 200)
                self.assertEqual(ru1["source_sha256"], sha1)
                self.assertTrue(ru1["state"]["history"]["can_redo"])

                # Undo #2 -> exact original bytes & sha0
                cu2, ru2 = _http_json(srv.base_url, "/api/undo", method="POST", body={"expected_sha256": sha1})
                self.assertEqual(cu2, 200)
                self.assertEqual(ru2["source_sha256"], sha0)
                self.assertEqual(sysml_path.read_bytes(), orig_bytes)
                self.assertFalse(ru2["state"]["history"]["can_undo"])

                # Undo on empty stack -> 400
                cu_empty, _ = _http_json(srv.base_url, "/api/undo", method="POST", body={})
                self.assertEqual(cu_empty, 400)

                # Redo -> sha1
                cr1, rr1 = _http_json(srv.base_url, "/api/redo", method="POST", body={"expected_sha256": sha0})
                self.assertEqual(cr1, 200)
                self.assertEqual(rr1["source_sha256"], sha1)

                # Layout persistence & reset
                cl_bad, _ = _http_json(
                    srv.base_url,
                    "/api/layout",
                    method="POST",
                    body={"view": "GeneralView", "nodes": {"unit_airframe": {"x": float("nan") if False else "bad", "y": 10}}},
                )
                self.assertEqual(cl_bad, 400)

                cl_ok, rl_ok = _http_json(
                    srv.base_url,
                    "/api/layout",
                    method="POST",
                    body={"view": "GeneralView", "nodes": {"unit_airframe": {"x": 240, "y": 160}}},
                )
                self.assertEqual(cl_ok, 200, rl_ok)
                self.assertTrue((proj / "layout.json").is_file())
                self.assertEqual(
                    rl_ok["layout_overrides"]["views"]["GeneralView"]["nodes"]["unit_airframe"],
                    {"x": 240.0, "y": 160.0},
                )

                crst, rrst = _http_json(srv.base_url, "/api/layout/reset", method="POST", body={})
                self.assertEqual(crst, 200)
                self.assertFalse((proj / "layout.json").exists())
                self.assertEqual(rrst["state"]["layout_overrides"], {})

    def test_05_single_writer_lock_body_limit_and_400_validation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v15_r2b_lock_") as td:
            proj = _create_uav_project(Path(td) / "uav_lock")
            lock_file = proj / LOCK_FILENAME

            with GenericStudioServer(proj, port=0, max_body_bytes=256) as srv:
                self.assertTrue(lock_file.is_file())

                # Second writable session MUST fail with StudioLockError
                with self.assertRaises(StudioLockError):
                    GenericStudioSession(proj, readonly=False)

                # Concurrent read-only session succeeds cleanly without touching lock
                ro_session = GenericStudioSession(proj, readonly=True)
                try:
                    self.assertTrue(ro_session.readonly)
                finally:
                    ro_session.close()
                self.assertTrue(lock_file.is_file())

                # Request body > 256 bytes -> HTTP 413
                big_payload = json.dumps({"edits": {"airframe.cdAreaM2": 0.07}, "pad": "x" * 400}).encode("utf-8")
                c413, r413 = _http_json(srv.base_url, "/api/patch", method="POST", body=big_payload)
                self.assertEqual(c413, 413)
                self.assertEqual(r413["code"], "payload_too_large")

                # Malformed JSON & non-object JSON -> HTTP 400
                c400_a, _ = _http_json(srv.base_url, "/api/patch", method="POST", body=b"{not-json")
                self.assertEqual(c400_a, 400)
                c400_b, _ = _http_json(srv.base_url, "/api/patch", method="POST", body=b"[1, 2, 3]")
                self.assertEqual(c400_b, 400)

            # Lock released cleanly on server close
            self.assertFalse(lock_file.exists())

    def test_06_eids_check_simulate_hook_and_full_offline_export(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v15_r2b_exp_") as td:
            proj = _create_uav_project(
                Path(td) / "uav_export",
                judge_data=_MIXED_UAV_JUDGE,
                clean_all_origins=True,
            )

            sim_calls: list[dict[str, Any]] = []

            def _mock_simulate(project_dir: Path, payload: dict[str, Any]) -> dict[str, Any]:
                sim_calls.append(dict(payload))
                (project_dir / "judge.json").write_text(
                    json.dumps(_PASSING_UAV_JUDGE, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
                return {"status": "PASS", "scenario_count": 1, "passed_count": 1}

            adapter = GenericSysmlStudioAdapter(
                domain_id="multirotor_uav",
                pack_version="0.1.0",
                simulate_hook=_mock_simulate,
            )
            with GenericStudioServer(proj, adapter=adapter, port=0) as srv:
                # 1. /api/eids/check passes with 0 errors when all origins are annotated
                ce, re_eids = _http_json(srv.base_url, "/api/eids/check", method="POST", body={"write_json": False})
                self.assertEqual(ce, 200, re_eids)
                self.assertEqual(re_eids["status"], "PASS")
                self.assertEqual(re_eids["error_count"], 0)
                self.assertGreaterEqual(re_eids["counts"]["units"], 7)

                # 2. /api/simulate invokes hook & updates Judge Overlay to PASS
                cs, rs = _http_json(srv.base_url, "/api/simulate", method="POST", body={"scenario": "hover_cruise"})
                self.assertEqual(cs, 200, rs)
                self.assertEqual(rs["status"], "PASS")
                self.assertEqual(sim_calls, [{"scenario": "hover_cruise"}])
                self.assertEqual(rs["state"]["judge_overlay"]["overall_status"], "PASS")
                self.assertEqual(rs["state"]["judge_overlay"]["counts"]["PASS"], 5)

                # 3. /api/export produces SVG, Draw.io, offline HTML, and 12-table/3-view SQLite
                cx, rx = _http_json(
                    srv.base_url,
                    "/api/export",
                    method="POST",
                    body={"formats": ["svg", "drawio", "html", "sqlite"], "strict_eids": True},
                )
                self.assertEqual(cx, 200, rx)
                self.assertEqual(rx["status"], "ok")
                self.assertTrue(rx["layout_passed"])

                svg_files = rx["files"]["svg"]
                for vn in ("GeneralView", "InterconnectionView", "RequirementView"):
                    self.assertIn(vn, svg_files)
                    self.assertTrue(Path(svg_files[vn]).is_file())
                    self.assertIn("<svg", Path(svg_files[vn]).read_text(encoding="utf-8"))

                drawio_path = Path(rx["files"]["drawio"])
                self.assertTrue(drawio_path.is_file())
                self.assertIn("<mxfile", drawio_path.read_text(encoding="utf-8"))

                html_path = Path(rx["files"]["html"])
                self.assertTrue(html_path.is_file())
                html_txt = html_path.read_text(encoding="utf-8")
                self.assertNotRegex(html_txt, re.compile(r"https?://", re.IGNORECASE))

                db_path = Path(rx["files"]["sqlite"])
                self.assertTrue(db_path.is_file())
                conn = sqlite3.connect(str(db_path))
                try:
                    conn.execute("PRAGMA foreign_keys = ON;")
                    self.assertEqual(conn.execute("PRAGMA foreign_key_check;").fetchall(), [])
                    tables = {
                        row[0]
                        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()
                    }
                    views = {
                        row[0]
                        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='view';").fetchall()
                    }
                    self.assertTrue(set(STANDARD_TABLES).issubset(tables))
                    self.assertTrue(set(STANDARD_VIEWS).issubset(views))
                    req_rows = conn.execute("SELECT req_id, verify_status, margin FROM v_requirement_coverage;").fetchall()
                    self.assertEqual(len(req_rows), 5)
                    self.assertTrue(all(r[1] == "PASS" for r in req_rows))
                finally:
                    conn.close()

    def test_07_week15_automatic_readonly_protection_zero_bytes_written(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v15_r2b_w15_") as td:
            # Simulate a historical week15 project path without touching real D:\mbse\week15
            legacy_proj = _create_uav_project(
                Path(td) / "week15" / "projects" / "LegacyUAV",
                judge_data=_PASSING_UAV_JUDGE,
                with_manifest=False,
                clean_all_origins=True,
            )
            cache_root = Path(td) / "studio-cache"
            before_snap = _snapshot_tree(legacy_proj)

            # Even with readonly=False requested, week15 triggers automatic forced read-only mode
            with GenericStudioServer(legacy_proj, port=0, readonly=False, cache_root=cache_root) as srv:
                self.assertTrue(srv.session.readonly)
                self.assertTrue(srv.session.is_legacy_readonly)
                self.assertFalse((legacy_proj / LOCK_FILENAME).exists())

                code_st, st = _http_json(srv.base_url, "/api/state")
                self.assertEqual(code_st, 200)
                self.assertTrue(st["readonly"])
                self.assertTrue(st["is_legacy_readonly"])
                self.assertFalse(st["capabilities"]["can_patch_scalars"])
                self.assertFalse(st["capabilities"]["can_simulate"])

                # Mutating endpoints blocked with HTTP 403
                c_patch, _ = _http_json(
                    srv.base_url,
                    "/api/patch",
                    method="POST",
                    body={"edits": {"airframe.cdAreaM2": 0.09}, "expected_sha256": st["source_sha256"]},
                )
                self.assertEqual(c_patch, 403)
                c_undo, _ = _http_json(srv.base_url, "/api/undo", method="POST", body={})
                self.assertEqual(c_undo, 403)
                c_redo, _ = _http_json(srv.base_url, "/api/redo", method="POST", body={})
                self.assertEqual(c_redo, 403)
                c_sim, _ = _http_json(srv.base_url, "/api/simulate", method="POST", body={})
                self.assertEqual(c_sim, 403)
                c_eids_w, _ = _http_json(srv.base_url, "/api/eids/check", method="POST", body={"write_json": True})
                self.assertEqual(c_eids_w, 403)

                # Explicit export into week15 blocked with HTTP 403
                c_exp_w15, _ = _http_json(
                    srv.base_url,
                    "/api/export",
                    method="POST",
                    body={"out_dir": str(legacy_proj / "illegal_out")},
                )
                self.assertEqual(c_exp_w15, 403)

                # Layout & default export redirect safely to studio-cache (0 bytes into week15)
                c_lay, r_lay = _http_json(
                    srv.base_url,
                    "/api/layout",
                    method="POST",
                    body={"view": "GeneralView", "nodes": {"unit_airframe": {"x": 200, "y": 150}}},
                )
                self.assertEqual(c_lay, 200, r_lay)
                self.assertTrue(r_lay["cached_in_studio_cache"])
                self.assertTrue(Path(r_lay["layout_path"]).resolve().is_relative_to(cache_root.resolve()))

                c_exp, r_exp = _http_json(
                    srv.base_url,
                    "/api/export",
                    method="POST",
                    body={"formats": ["svg", "drawio", "html", "sqlite"]},
                )
                self.assertEqual(c_exp, 200, r_exp)
                self.assertTrue(r_exp["cached_in_studio_cache"])
                self.assertTrue(Path(r_exp["out_dir"]).resolve().is_relative_to(cache_root.resolve()))
                self.assertTrue(Path(r_exp["files"]["sqlite"]).is_file())

            # Zero bytes written or modified anywhere inside week15 directory
            after_snap = _snapshot_tree(legacy_proj)
            self.assertEqual(before_snap, after_snap)

    def test_08_v15_studio_cli_routing_split_and_week15_readonly_passthrough(self) -> None:
        reg = DomainRegistry()

        # Spy subclass of StairClimberPack so no real V14 HTTP server blocks the test
        dispatched_v14: list[tuple[str, list[str], Path | None]] = []

        class _SpyStairPack(StairClimberPack):
            def dispatch_cli(self, command: str, argv: list[str], *, project_dir: Path | None = None) -> int:
                dispatched_v14.append((command, list(argv), project_dir))
                return 0

        reg.register(_SpyStairPack())
        reg.register(_DummyUavPack())

        dispatched_generic: list[tuple[list[str], Path, str | None, bool]] = []

        def _spy_generic_runner(
            argv: list[str],
            *,
            project_dir: Path,
            pack: Any = None,
            force_readonly: bool = False,
        ) -> int:
            dispatched_generic.append(
                (list(argv), project_dir, (pack.domain_id if pack is not None else None), force_readonly)
            )
            return 0

        with tempfile.TemporaryDirectory(prefix="v15_r2b_route_") as td:
            base = Path(td)

            # 1. stair_climber project -> v14_legacy
            car_proj = base / "car_v15"
            car_proj.mkdir()
            write_project_manifest(car_proj, domain="stair_climber", pack_version="1.0.0", overwrite=True)
            rc1 = v15._cmd_studio([str(car_proj), "--port", "8765"], reg, generic_runner=_spy_generic_runner)
            self.assertEqual(rc1, 0)
            self.assertEqual(len(dispatched_v14), 1)
            self.assertEqual(dispatched_v14[-1][0], "studio")
            self.assertNotIn("--readonly", dispatched_v14[-1][1])

            # 2. week15 legacy stair_climber project -> auto-adds --readonly instead of failing
            w15_car = base / "week15" / "projects" / "LegacyCar"
            w15_car.mkdir(parents=True)
            (w15_car / "model.sysml").write_text("package OldCar { part def Chassis {} }\n", encoding="utf-8")
            buf = StringIO()
            with redirect_stdout(buf):
                rc2 = v15._cmd_studio([str(w15_car)], reg, generic_runner=_spy_generic_runner)
            self.assertEqual(rc2, 0)
            self.assertIn("只读保护", buf.getvalue())
            self.assertIn("--readonly", dispatched_v14[-1][1])

            # 3. multirotor_uav (studio_backend="mbse_core") -> generic_runner
            uav_proj = _create_uav_project(base / "uav_v15")
            rc3 = v15._cmd_studio([str(uav_proj), "--port", "0"], reg, generic_runner=_spy_generic_runner)
            self.assertEqual(rc3, 0)
            self.assertEqual(dispatched_generic[-1][1], uav_proj.resolve())
            self.assertEqual(dispatched_generic[-1][2], "multirotor_uav")
            self.assertFalse(dispatched_generic[-1][3])

            # 4. week15 standalone UAV folder -> generic_runner with force_readonly=True
            w15_uav = _create_uav_project(base / "week15" / "uav_ro", with_manifest=False)
            rc4 = v15._cmd_studio([str(w15_uav)], reg, generic_runner=_spy_generic_runner)
            self.assertEqual(rc4, 0)
            self.assertEqual(dispatched_generic[-1][1], w15_uav.resolve())
            self.assertIsNone(dispatched_generic[-1][2])
            self.assertTrue(dispatched_generic[-1][3])

            # 5. Unknown domain in project.json -> exit code 2
            bad_proj = base / "bad_dom"
            bad_proj.mkdir()
            write_project_manifest(bad_proj, domain="unknown_rocket", pack_version="0.1.0", overwrite=True)
            err_buf = StringIO()
            with redirect_stderr(err_buf):
                rc5 = v15._cmd_studio([str(bad_proj)], reg, generic_runner=_spy_generic_runner)
            self.assertEqual(rc5, 2)
            self.assertIn("unknown_rocket", err_buf.getvalue())

            # 6. v15 studio --help returns 0 cleanly
            help_buf = StringIO()
            with redirect_stdout(help_buf):
                rc_help = v15._cmd_studio(["--help"], reg, generic_runner=_spy_generic_runner)
            self.assertEqual(rc_help, 0)
            self.assertIn("mbse_core", help_buf.getvalue())

    def test_09_r2fix_frontend_js_css_undo_reload_csrf_export_and_nonblocking_sim(self) -> None:
        # 1) P0-1 & P0-2 & P1-5: Static + syntax verification of studio_assets/v15/app.js & style.css
        app_js_path = WEEK16_DIR / "studio_assets" / "v15" / "app.js"
        style_css_path = WEEK16_DIR / "studio_assets" / "v15" / "style.css"
        proc = subprocess.run(
            ["node", "--check", str(app_js_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        js_src = app_js_path.read_text(encoding="utf-8")
        # P0-1: drag onMouseUp must NOT subtract boundsInfo.offset
        self.assertNotIn("boundsInfo.offset", js_src)
        self.assertNotIn("Number(offset[0]", js_src)
        self.assertIn('parseFloat(rectEl.getAttribute("x")', js_src)
        self.assertIn('parseFloat(rectEl.getAttribute("y")', js_src)
        # P0-2: Grid filter updates tbody via renderParamRows(), never recursively calling renderGridView(grid)
        self.assertIn("function renderParamRows()", js_src)
        self.assertNotIn("state.gridFilter = filterInput.value;\n        renderGridView(grid);", js_src)
        # P1-5: Selected CSS highlight limited to outline / port-box / edge-line
        css_src = style_css_path.read_text(encoding="utf-8")
        self.assertIn(".v14-selected > .v14-box-outline", css_src)
        self.assertIn(".v14-selected > .v14-port-box", css_src)
        self.assertIn(".v14-selected > .v14-edge-line", css_src)
        self.assertNotIn(".v14-selected > rect", css_src)

        with tempfile.TemporaryDirectory(prefix="v15_r2fix_studio_") as td:
            root = Path(td)
            proj = _create_uav_project(root / "uav_sec", clean_all_origins=True)
            outside_dir = root / "outside_host_dir"
            sysml_path = proj / "model.sysml"

            # 2) P0-3: External disk rewrite + reload clears Undo stack and NEVER overwrites external edit
            with GenericStudioServer(proj, port=0, sse_keepalive_interval_s=0.15) as srv:
                _, st0 = _http_json(srv.base_url, "/api/state")
                c_p, r_p = _http_json(
                    srv.base_url,
                    "/api/patch",
                    method="POST",
                    body={
                        "edits": {"airframe.cdAreaM2": 0.088},
                        "expected_sha256": st0["source_sha256"],
                    },
                )
                self.assertEqual(c_p, 200, r_p)
                self.assertTrue(r_p["state"]["history"]["can_undo"])

                # Simulate external editor modifying model.sysml directly on disk
                ext_text = sysml_path.read_text(encoding="utf-8") + "\n// external tool edit\n"
                sysml_path.write_text(ext_text, encoding="utf-8", newline="\n")
                ext_bytes = sysml_path.read_bytes()
                ext_sha = hashlib.sha256(ext_bytes).hexdigest()

                # Even passing ext_sha before reload MUST be blocked with 409 because top.after_sha256 != ext_sha
                c_undo_conflict, _ = _http_json(
                    srv.base_url,
                    "/api/undo",
                    method="POST",
                    body={"expected_sha256": ext_sha},
                )
                self.assertEqual(c_undo_conflict, 409)
                self.assertEqual(sysml_path.read_bytes(), ext_bytes)

                # Reloading detects external SHA drift and clears both Undo and Redo stacks
                c_rel, st_rel = _http_json(srv.base_url, "/api/state?reload=1")
                self.assertEqual(c_rel, 200)
                self.assertEqual(st_rel["source_sha256"], ext_sha)
                self.assertFalse(st_rel["history"]["can_undo"])
                self.assertEqual(st_rel["history"]["undo_count"], 0)
                self.assertEqual(st_rel["history"]["redo_count"], 0)

                c_undo_empty, _ = _http_json(
                    srv.base_url,
                    "/api/undo",
                    method="POST",
                    body={"expected_sha256": ext_sha},
                )
                self.assertEqual(c_undo_empty, 400)
                self.assertEqual(sysml_path.read_bytes(), ext_bytes)

                # 3) P0-4: /api/export rejects out_dir outside allowed_root (project_dir), allows inside subdir
                c_exp_out, _ = _http_json(
                    srv.base_url,
                    "/api/export",
                    method="POST",
                    body={"formats": ["svg"], "out_dir": str(outside_dir)},
                )
                self.assertEqual(c_exp_out, 400)
                self.assertFalse(outside_dir.exists())

                c_exp_in, r_exp_in = _http_json(
                    srv.base_url,
                    "/api/export",
                    method="POST",
                    body={"formats": ["svg"], "out_dir": "custom_exports"},
                )
                self.assertEqual(c_exp_in, 200, r_exp_in)
                self.assertTrue(Path(r_exp_in["out_dir"]).resolve().is_relative_to(proj.resolve()))

                # 4) P0-4: CSRF protection on POST (non-loopback Origin -> 403, non-JSON Content-Type -> 415)
                for bad_origin in ("https://evil.example", "http://192.168.1.10:8080", "null"):
                    c_ori, r_ori = _http_json(
                        srv.base_url,
                        "/api/export",
                        method="POST",
                        body={"formats": ["svg"]},
                        extra_headers={"Origin": bad_origin},
                    )
                    self.assertEqual(c_ori, 403, f"Origin {bad_origin} must be rejected")
                    self.assertEqual(r_ori["code"], "forbidden_origin")

                for ok_origin in ("http://127.0.0.1:8766", "http://localhost:8766", "http://[::1]:8766"):
                    c_ok_ori, _ = _http_json(
                        srv.base_url,
                        "/api/eids/check",
                        method="POST",
                        body={"write_json": False},
                        extra_headers={"Origin": ok_origin},
                    )
                    self.assertEqual(c_ok_ori, 200, f"Loopback origin {ok_origin} should be allowed")

                c_ct, r_ct = _http_json(
                    srv.base_url,
                    "/api/patch",
                    method="POST",
                    body=b'{"edits":{"airframe.cdAreaM2":0.07}}',
                    content_type="text/plain",
                )
                self.assertEqual(c_ct, 415)
                self.assertEqual(r_ct["code"], "unsupported_media_type")

                # 5) P1-3: SSE keepalive cleans up subscriber after client disconnect
                conn = HTTPConnection(srv.host, srv.port, timeout=5)
                conn.request("GET", "/api/events")
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                first_line = resp.readline().decode("utf-8", errors="replace")
                self.assertIn("connected", first_line)
                self.assertEqual(len(srv.session._subscribers), 1)
                resp.close()
                conn.close()
                deadline = time.monotonic() + 3.0
                while len(srv.session._subscribers) > 0 and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertEqual(len(srv.session._subscribers), 0)

            # 6) P1-2: Non-blocking simulation (health & state stay responsive during run_simulation),
            #    can_simulate requires hook AND capability, and pack.run_simulation payload is whitelisted
            self.assertFalse(
                GenericSysmlStudioAdapter(pack=_DummyUavPack())
                .load_snapshot(proj)
                .capabilities["can_simulate"]
            )

            sim_started = threading.Event()
            allow_finish = threading.Event()
            captured_kwargs: list[dict[str, Any]] = []

            class _SimPolicyPack(_DummyUavPack):
                def get_eids_policy(self) -> EidsProjectionPolicy:
                    return EidsProjectionPolicy(
                        field_catalog={"dryMassKg": FieldCatalogEntry("dryMassKg", "自定义机架干重", "kg")},
                        metric_aliases={"esc.i_max_a": "sim.esc_peak"},
                    )

                def run_simulation(self, project_dir: Path, **kwargs: Any) -> SimulationResult:
                    captured_kwargs.append(dict(kwargs))
                    sim_started.set()
                    allow_finish.wait(timeout=5.0)
                    return SimulationResult(status="PASS", project_dir=project_dir, scenario_count=1, passed_count=1)

            sim_pack = _SimPolicyPack()
            self.assertIsInstance(sim_pack, SimulatablePack)
            self.assertIsInstance(sim_pack, EidsPolicyAwarePack)
            sim_adapter = GenericSysmlStudioAdapter(pack=sim_pack)
            snap_pol = sim_adapter.load_snapshot(proj)
            self.assertTrue(snap_pol.capabilities["can_simulate"])
            self.assertTrue(any(s["zh_label"] == "自定义机架干重" for s in snap_pol.editable_scalars))

            with GenericStudioServer(proj, adapter=sim_adapter, port=0) as sim_srv:
                sim_outcome: dict[str, Any] = {}

                def _call_sim() -> None:
                    code, data = _http_json(
                        sim_srv.base_url,
                        "/api/simulate",
                        method="POST",
                        body={
                            "scenario": "hover_check",
                            "omc_exe": "C:/evil/cmd.exe",
                            "work_dir": "C:/Windows/System32",
                            "__dunder__": 1,
                        },
                    )
                    sim_outcome["code"] = code
                    sim_outcome["data"] = data

                sim_t = threading.Thread(target=_call_sim, daemon=True)
                sim_t.start()
                self.assertTrue(sim_started.wait(timeout=5.0))

                # While simulation is running, /api/health and /api/state MUST NOT block!
                t0 = time.monotonic()
                ch, rh = _http_json(sim_srv.base_url, "/api/health")
                cs, rs = _http_json(sim_srv.base_url, "/api/state")
                elapsed = time.monotonic() - t0
                self.assertEqual(ch, 200)
                self.assertEqual(rh["status"], "ok")
                self.assertEqual(cs, 200)
                self.assertEqual(rs["domain"], "multirotor_uav")
                self.assertLess(elapsed, 2.5, f"/api/health or /api/state blocked during simulation ({elapsed:.2f}s)")

                # Second concurrent /api/simulate is rejected cleanly with 409
                c_dup, _ = _http_json(sim_srv.base_url, "/api/simulate", method="POST", body={})
                self.assertEqual(c_dup, 409)

                allow_finish.set()
                sim_t.join(timeout=5.0)
                self.assertEqual(sim_outcome.get("code"), 200, sim_outcome)
                # Whitelist kept only `scenario` and stripped unsafe `omc_exe` / `work_dir` / `__dunder__`
                self.assertEqual(captured_kwargs, [{"scenario": "hover_check"}])

    def test_10_v15_studio_hidden_readonly_banner_and_bottom_source_drawer(self) -> None:
        """Verify [hidden] beats .readonly-banner flex display and source viewer is a V14-aligned bottom bidirectional drawer."""
        with tempfile.TemporaryDirectory(prefix="v15_r2b_ui_") as td:
            proj = _create_uav_project(Path(td) / "uav_ui_check", judge_data=_PASSING_UAV_JUDGE)
            with GenericStudioServer(proj, port=0, readonly=False) as srv:
                c_st, st = _http_json(srv.base_url, "/api/state")
                self.assertEqual(c_st, 200)
                self.assertFalse(st["readonly"])
                self.assertFalse(st["readonly_non_subset"])

                c_html, _, html = _http_text(srv.base_url, "/")
                c_css, _, css = _http_text(srv.base_url, "/style.css")
                c_js, _, js = _http_text(srv.base_url, "/app.js")
                self.assertEqual((c_html, c_css, c_js), (200, 200, 200))

                # 1) Global [hidden] rule prevents display:flex elements (such as .readonly-banner) from showing when hidden
                self.assertRegex(css, re.compile(r"\[hidden\]\s*\{[^}]*display\s*:\s*none\s*!important", re.S))
                self.assertIn('id="readonly-banner" hidden', html)

                # 2) Right pane keeps only 2 tabs (inspector + quality); source moved to independent collapsible bottom drawer
                self.assertIn('data-rtab="inspector"', html)
                self.assertIn('data-rtab="quality"', html)
                self.assertNotIn('data-rtab="source"', html)
                self.assertNotIn('id="rpanel-source"', html)
                self.assertIn('class="source-drawer collapsed" id="source-pane"', html)
                self.assertIn('id="btn-toggle-source"', html)
                self.assertIn('id="source-status"', html)
                self.assertIn('id="source-container"', html)
                self.assertGreater(html.index('id="source-pane"'), html.index("</main>"))

                # 3) Bidirectional source linkage hooks & valid JS syntax (zero external URLs)
                for tok in (
                    "setSourceDrawerExpanded",
                    "highlightSourceRange",
                    "findBestElementForLine",
                    "parent_sysml_id",
                    "btn-jump-source-line",
                ):
                    self.assertIn(tok, js)
                self.assertNotRegex(html + css + js, re.compile(r"https?://", re.IGNORECASE))

                proc = subprocess.run(
                    ["node", "--check", str(WEEK16_DIR / "studio_assets" / "v15" / "app.js")],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)

            # Confirm readonly=True server still exposes readonly=True for banner display
            with GenericStudioServer(proj, port=0, readonly=True) as ro_srv:
                c_ro, st_ro = _http_json(ro_srv.base_url, "/api/state")
                self.assertEqual(c_ro, 200)
                self.assertTrue(st_ro["readonly"])


if __name__ == "__main__":
    unittest.main()
