"""M3a HTTP API tests for Studio controlled structural editing, concurrency, undo/redo, restore, and sync closure."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import tempfile
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from v14_core.v14_control_rewrite import write_control_rewrite_budget
from v14_studio import StudioServer

WEEK15_DIR = Path(__file__).resolve().parent.parent
GOLDEN_OUT = WEEK15_DIR / "outputs" / "m1-golden"
GOLDEN_FIX = WEEK15_DIR / "tests" / "fixtures" / "golden_designs"
REF_MO = WEEK15_DIR / "tests" / "fixtures" / "v13_reference_mo"


def _http_json(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


def _http_text(url: str) -> tuple[int, str]:
    with urlopen(url, timeout=15) as resp:
        return resp.status, resp.read().decode("utf-8")


def _mock_wheel_ctrl_reply(wheel_ids: list[str]) -> bytes:
    vlines = ["  Real vTargetRamp;"]
    elines = ["  vTargetRamp = speedTarget * noEvent(min(1.0, max(0.0, time / 1.0)));"]
    for wid in wheel_ids:
        vlines.extend([
            f"  Real {wid}_fnFilt(start=0.0, fixed=true);",
            f"  V13ControlPrimitives.TractionWheelDrive drv_{wid}(",
            f"    radius={wid}_radius,",
            f"    torqueLimit={wid}_torqueLimit,",
            f"    frictionMu={wid}_frictionMu,",
            "    maxFrictionUtil=0.85, kpVel=300.0, kvSpin=40.0, minAirborneTorque=0.5, fnRef=50.0, smoothWidth=1.0);",
        ])
        elines.extend([
            f"  der({wid}_fnFilt) = ({wid}.contactNormal - {wid}_fnFilt) / 0.05;",
            f"  drv_{wid}.vTarget = vTargetRamp;",
            f"  drv_{wid}.vActual = {wid}.vx;",
            f"  drv_{wid}.omegaCW = {wid}.omegaCW;",
            f"  drv_{wid}.fn = {wid}_fnFilt;",
            f"  {wid}_cmdTorque = drv_{wid}.torque;",
        ])
    content = json.dumps(
        {"control_vars": "\n".join(vlines), "control_equations": "\n".join(elines), "strategy_summary": "Studio 离线桩测试策略"},
        ensure_ascii=False,
    )
    return json.dumps({
        "id": "mock-studio-01",
        "object": "chat.completion",
        "model": "deepseek-flash",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 900, "completion_tokens": 350, "total_tokens": 1250},
    }, ensure_ascii=False).encode("utf-8")


class TestM3StudioStructAPI(unittest.TestCase):
    def _make_project(self, base: Path, slug: str = "four_wheel") -> Path:
        pdir = base / slug
        pdir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(GOLDEN_OUT / slug / "model.sysml", pdir / "model.sysml")
        shutil.copy2(GOLDEN_OUT / slug / "spec_audit.json", pdir / "spec_audit.json")
        shutil.copy2(GOLDEN_FIX / slug / "确认设计.json", pdir / "确认设计.json")
        shutil.copy2(GOLDEN_FIX / slug / "manifest.json", pdir / "manifest.json")
        shutil.copy2(REF_MO / f"{slug}_model.mo", pdir / "model.mo")
        return pdir

    def test_studio_struct_endpoints_optimistic_lock_undo_redo_restore_and_sync(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = self._make_project(Path(td), "four_wheel")

            def _mock_llm(body: dict, slot: Path, timeout_s: float) -> tuple[int, bytes]:
                return 200, _mock_wheel_ctrl_reply(["frontPair", "rearPair", "noseAux"])

            srv = StudioServer(pdir, port=0, poll_interval_s=0.1, prewarm=True, llm_caller=_mock_llm)
            srv.start_background()
            try:
                base = srv.url

                # 1. Zero-CDN check & structural UI controls present in studio.html
                st_h, html = _http_text(f"{base}/")
                self.assertEqual(st_h, 200)
                self.assertNotIn("http://", html)
                self.assertNotIn("https://", html)
                self.assertIn("badge-struct-dirty", html)
                self.assertIn("btn-struct-add-part", html)
                self.assertIn("modal-del-part", html)

                # 2. Initial clean state + confirm baseline
                st, state0 = _http_json(f"{base}/api/state")
                self.assertEqual(st, 200)
                self.assertFalse(state0["structure_changed"])
                self.assertFalse(state0["requires_control_rewrite"])
                tok0 = state0["version_token"]

                st_c, conf = _http_json(f"{base}/api/confirm", "POST", {"actor": "studio_qa", "expected_version": tok0})
                self.assertEqual(st_c, 200)
                self.assertEqual(conf["receipt"]["status"], "CONFIRMED")

                # 3. Controlled add-part: Wheel noseAux -> sets structure_changed & requires_control_rewrite!
                st_a, added = _http_json(
                    f"{base}/api/struct/add-part",
                    "POST",
                    {
                        "part_type": "Wheel",
                        "part_id": "noseAux",
                        "mount": "chassis",
                        "zh_name": "前置主动鼻轮组",
                        "params": {"dx": 0.62, "dz": 0.06, "radius": 0.08, "wheelMass": 0.8, "driven": True, "torqueLimit": 14.0, "role": "auxiliary"},
                        "expected_version": tok0,
                    },
                )
                self.assertEqual(st_a, 200, added)
                self.assertEqual(added["status"], "ok")
                st1 = added["state"]
                tok1 = st1["version_token"]
                self.assertNotEqual(tok1, tok0)
                self.assertTrue(st1["structure_changed"])
                self.assertTrue(st1["requires_control_rewrite"])
                self.assertIn("part:noseAux", st1["elements"])

                # 4. Stale version_token MUST return HTTP 409!
                st_409, conflict = _http_json(
                    f"{base}/api/struct/add-requirement",
                    "POST",
                    {"def_name": "ExtraReq", "doc": "附加定性需求", "expected_version": tok0},
                )
                self.assertEqual(st_409, 409)
                self.assertEqual(conflict["status"], "version_conflict")

                # 5. Non-library type rejected with 422
                st_422, bad_t = _http_json(
                    f"{base}/api/struct/add-part",
                    "POST",
                    {"part_type": "HoverJet", "part_id": "jet", "mount": "chassis", "expected_version": tok1},
                )
                self.assertEqual(st_422, 422)
                self.assertEqual(bad_t["status"], "unsupported_library_type")

                # 6. Add & delete requirement + add & delete unused port via HTTP API
                st_ra, req_a = _http_json(
                    f"{base}/api/struct/add-requirement",
                    "POST",
                    {"short_name": "R_PORTABLE", "def_name": "PortableReq", "doc": "单人搬运便携需求", "expected_version": tok1},
                )
                self.assertEqual(st_ra, 200, req_a)
                tok2 = req_a["state"]["version_token"]
                self.assertIn("req:R_PORTABLE", req_a["state"]["elements"])

                st_rd, req_d = _http_json(
                    f"{base}/api/struct/delete-requirement",
                    "POST",
                    {"target": "R_PORTABLE", "expected_version": tok2},
                )
                self.assertEqual(st_rd, 200, req_d)
                tok3 = req_d["state"]["version_token"]
                self.assertNotIn("req:R_PORTABLE", req_d["state"]["elements"])

                st_pa, p_a = _http_json(
                    f"{base}/api/struct/add-port",
                    "POST",
                    {"port_name": "tempMount", "expected_version": tok3},
                )
                self.assertEqual(st_pa, 200, p_a)
                tok4 = p_a["state"]["version_token"]
                st_pd, p_d = _http_json(
                    f"{base}/api/struct/delete-port",
                    "POST",
                    {"port_name": "tempMount", "expected_version": tok4},
                )
                self.assertEqual(st_pd, 200, p_d)
                tok5 = p_d["state"]["version_token"]

                # 7. Delete preview + illegal main-wheel delete rejected with 422
                st_prev, prev = _http_json(
                    f"{base}/api/struct/delete-part",
                    "POST",
                    {"target": "noseAux", "preview_only": True, "expected_version": tok5},
                )
                self.assertEqual(st_prev, 200)
                self.assertEqual(prev["impact"]["orphan_chassis_ports"], ["noseAuxMount"])

                st_ill, ill = _http_json(
                    f"{base}/api/struct/delete-part",
                    "POST",
                    {"target": "frontPair", "cascade": True, "expected_version": tok5},
                )
                self.assertEqual(st_ill, 422)
                self.assertEqual(ill["status"], "illegal_configuration")

                # 8. Sync without rewrite_control asks confirmation; with valid budget + rewrite_control=True derives v2!
                st_sc, sync_ask = _http_json(f"{base}/api/sync", "POST", {"expected_version": tok5})
                self.assertEqual(st_sc, 200)
                self.assertEqual(sync_ask["status"], "control_rewrite_confirmation_required")

                write_control_rewrite_budget(
                    pdir,
                    budget_id="m3-studio-test-01",
                    approval_record="studio-api-unit-test",
                    max_requests=2,
                    max_repairs=1,
                    max_cost_usd="0.50",
                )
                st_sok, sync_ok = _http_json(
                    f"{base}/api/sync",
                    "POST",
                    {"rewrite_control": True, "expected_version": tok5},
                )
                self.assertEqual(st_sok, 200, sync_ok)
                self.assertEqual(sync_ok["status"], "ok")
                self.assertEqual(sync_ok["version_id"], "v2")
                self.assertTrue(sync_ok["control_rewritten"])
                self.assertFalse(sync_ok["state"]["structure_changed"])
                self.assertFalse(sync_ok["state"]["requires_control_rewrite"])

                # 9. Undo / Redo & Restore to confirmed (returns to 2-wheel baseline cleanly!)
                tok_after_sync = sync_ok["state"]["version_token"]
                st_res, restored = _http_json(
                    f"{base}/api/restore",
                    "POST",
                    {"target": "confirmed", "expected_version": tok_after_sync},
                )
                self.assertEqual(st_res, 200, restored)
                self.assertEqual(restored["state"]["version_token"], tok0)
                self.assertNotIn("part:noseAux", restored["state"]["elements"])

                # Undo restore brings back 3-wheel model; redo re-applies restore!
                st_u, undone = _http_json(f"{base}/api/undo", "POST", {"expected_version": tok0})
                self.assertEqual(st_u, 200)
                self.assertIn("part:noseAux", undone["state"]["elements"])
                st_r, redone = _http_json(f"{base}/api/redo", "POST", {"expected_version": undone["state"]["version_token"]})
                self.assertEqual(st_r, 200)
                self.assertNotIn("part:noseAux", redone["state"]["elements"])
            finally:
                srv.close()

    def test_studio_struct_cascade_delete_and_connection_rewire_on_m5(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = self._make_project(Path(td), "m5_arm_slider")
            srv = StudioServer(pdir, port=0, poll_interval_s=0.1, prewarm=False)
            srv.start_background()
            try:
                base = srv.url
                st, state0 = _http_json(f"{base}/api/state")
                self.assertEqual(st, 200)
                tok0 = state0["version_token"]

                # Deleting `arm` without cascade returns 200 with cascade_confirmation_required
                st_b, blocked = _http_json(
                    f"{base}/api/struct/delete-part",
                    "POST",
                    {"target": "arm", "cascade": False, "expected_version": tok0},
                )
                self.assertEqual(st_b, 200)
                self.assertEqual(blocked["status"], "cascade_confirmation_required")
                self.assertEqual([d["id"] for d in blocked["impact"]["dependent_parts"]], ["extension", "noseWheels"])

                # Rewire noseWheels from extension.tip directly onto arm.tip
                st_rw, rw = _http_json(
                    f"{base}/api/struct/add-connection",
                    "POST",
                    {
                        "joint_type": "RevoluteJoint",
                        "source_part": "arm",
                        "source_port": "tip",
                        "target_part": "noseWheels",
                        "target_port": "hub",
                        "replace_existing": True,
                        "expected_version": tok0,
                    },
                )
                self.assertEqual(st_rw, 200, rw)
                tok1 = rw["state"]["version_token"]
                self.assertTrue(rw["state"]["structure_changed"])

                # Now deleting `extension` has ZERO dependent children (only locked attrs)
                st_del, deleted = _http_json(
                    f"{base}/api/struct/delete-part",
                    "POST",
                    {"target": "extension", "cascade": True, "unlock_confirmed": True, "expected_version": tok1},
                )
                self.assertEqual(st_del, 200, deleted)
                self.assertNotIn("part:extension", deleted["state"]["elements"])
                self.assertIn("part:noseWheels", deleted["state"]["elements"])
            finally:
                srv.close()


if __name__ == "__main__":
    unittest.main()
