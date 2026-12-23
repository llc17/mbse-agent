"""M2 smoke & safety tests for resident local workbench server (``v14_studio.py``) and ``v14_chat.py``."""

from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import shutil
import tempfile
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from v14_chat import V14ChatShell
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
        with urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


def _http_text(url: str) -> tuple[int, str]:
    with urlopen(url, timeout=15) as resp:
        return resp.status, resp.read().decode("utf-8")


class TestM2StudioAPI(unittest.TestCase):
    def _make_project(self, base: Path, slug: str = "four_wheel") -> Path:
        pdir = base / slug
        pdir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(GOLDEN_OUT / slug / "model.sysml", pdir / "model.sysml")
        shutil.copy2(GOLDEN_OUT / slug / "spec_audit.json", pdir / "spec_audit.json")
        shutil.copy2(GOLDEN_FIX / slug / "确认设计.json", pdir / "确认设计.json")
        shutil.copy2(GOLDEN_FIX / slug / "manifest.json", pdir / "manifest.json")
        shutil.copy2(REF_MO / f"{slug}_model.mo", pdir / "model.mo")
        return pdir

    def test_studio_stage_a_stage_b_concurrency_undo_restore_layout_and_sync(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = self._make_project(Path(td), "four_wheel")
            srv = StudioServer(pdir, port=0, poll_interval_s=0.1, prewarm=True)
            srv.start_background()
            try:
                base = srv.url

                # 1. Health & zero-CDN offline frontend assets
                st, health = _http_json(f"{base}/api/health")
                self.assertEqual(st, 200)
                self.assertGreater(health["parser_warmup_s"], 0.0)

                st_h, html = _http_text(f"{base}/")
                self.assertEqual(st_h, 200)
                self.assertNotIn("http://", html)
                self.assertNotIn("https://", html)
                st_elk, elk_js = _http_text(f"{base}/assets/elk.bundled.js")
                self.assertEqual(st_elk, 200)
                self.assertGreater(len(elk_js), 10000)

                # 2. Initial state & confirm baseline
                st, state0 = _http_json(f"{base}/api/state")
                self.assertEqual(st, 200)
                self.assertTrue(state0["ok"])
                tok0 = state0["version_token"]

                st_c, conf = _http_json(f"{base}/api/confirm", "POST", {"actor": "tester", "expected_version": tok0})
                self.assertEqual(st_c, 200)
                self.assertEqual(conf["receipt"]["status"], "CONFIRMED")

                # 3. Stage B: Drag node & persist layout.json WITHOUT touching model.sysml
                sysml_sha_before_drag = sha256((pdir / "model.sysml").read_bytes()).hexdigest()
                st_l, lay = _http_json(
                    f"{base}/api/layout",
                    "POST",
                    {"view": "InterconnectionView", "nodes": {"part:frontPair": {"x": 420, "y": 180}}},
                )
                self.assertEqual(st_l, 200)
                self.assertEqual(sha256((pdir / "model.sysml").read_bytes()).hexdigest(), sysml_sha_before_drag)
                self.assertTrue((pdir / "layout.json").is_file())
                self.assertAlmostEqual(lay["state"]["node_coords"]["InterconnectionView"]["part:frontPair"]["x"], 420.0, places=1)

                # 4. Stage B: Patch scalar value -> layout.json MUST stay intact!
                st_p, patched = _http_json(
                    f"{base}/api/patch",
                    "POST",
                    {
                        "edits": [{"kind": "attribute", "target": "chassis.speedTarget", "value": 0.15}],
                        "expected_version": tok0,
                    },
                )
                self.assertEqual(st_p, 200)
                self.assertEqual(patched["status"], "ok")
                tok1 = patched["state"]["version_token"]
                self.assertNotEqual(tok1, tok0)
                self.assertAlmostEqual(patched["state"]["node_coords"]["InterconnectionView"]["part:frontPair"]["x"], 420.0, places=1)

                # 5. Optimistic concurrency conflict: using stale tok0 MUST return HTTP 409!
                st_409, conflict = _http_json(
                    f"{base}/api/patch",
                    "POST",
                    {
                        "edits": [{"kind": "attribute", "target": "chassis.speedTarget", "value": 0.18}],
                        "expected_version": tok0,
                    },
                )
                self.assertEqual(st_409, 409)
                self.assertEqual(conflict["status"], "version_conflict")

                # 6. Single-writer lock: holding .studio.lock blocks concurrent write with HTTP 423
                lock_file = pdir / ".studio.lock"
                lock_file.write_text('{"pid": 99999}', encoding="utf-8")
                try:
                    st_423, locked_res = _http_json(
                        f"{base}/api/patch",
                        "POST",
                        {
                            "edits": [{"kind": "attribute", "target": "chassis.speedTarget", "value": 0.16}],
                            "expected_version": tok1,
                        },
                    )
                    self.assertEqual(st_423, 423)
                    self.assertEqual(locked_res["status"], "locked")
                finally:
                    lock_file.unlink(missing_ok=True)

                # 7. Sync derives v2 cleanly
                st_s, synced = _http_json(f"{base}/api/sync", "POST", {"expected_version": tok1})
                self.assertEqual(st_s, 200)
                self.assertEqual(synced["version_id"], "v2")
                self.assertTrue((pdir / "versions" / "v1" / "model.sysml").is_file())
                self.assertTrue((pdir / "versions" / "v2" / "model.mo").is_file())

                # 8. Undo / Redo & Restore to confirmed
                st_u, undone = _http_json(f"{base}/api/undo", "POST", {"expected_version": tok1})
                self.assertEqual(st_u, 200)
                self.assertEqual(undone["state"]["version_token"], tok0)

                st_r, redone = _http_json(f"{base}/api/redo", "POST", {"expected_version": tok0})
                self.assertEqual(st_r, 200)
                self.assertEqual(redone["state"]["version_token"], tok1)

                st_rs, restored = _http_json(
                    f"{base}/api/restore",
                    "POST",
                    {"target": "confirmed", "expected_version": tok1},
                )
                self.assertEqual(st_rs, 200)
                self.assertEqual(restored["state"]["version_token"], tok0)

                # 9. One-click reset layout ("一键重排") removes layout.json
                st_lr, _ = _http_json(f"{base}/api/layout/reset", "POST", {})
                self.assertEqual(st_lr, 200)
                self.assertFalse((pdir / "layout.json").exists())

                # 10. Stage A: external editor modifies model.sysml -> watcher refreshes automatically
                raw = (pdir / "model.sysml").read_text(encoding="utf-8")
                (pdir / "model.sysml").write_text(raw.replace(":>> speedTarget = 0.12;", ":>> speedTarget = 0.13;", 1), encoding="utf-8")
                time.sleep(0.35)
                st_ext, ext_state = _http_json(f"{base}/api/state")
                self.assertEqual(st_ext, 200)
                self.assertNotEqual(ext_state["version_token"], tok0)
                self.assertIn(":>> speedTarget = 0.13;", ext_state["sysml_source"])
            finally:
                srv.close()

    def test_readonly_mode_writes_zero_files_to_source_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "v13_hist"
            pdir.mkdir()
            shutil.copy2(GOLDEN_FIX / "four_wheel" / "确认设计.json", pdir / "确认设计.json")
            shutil.copy2(GOLDEN_FIX / "four_wheel" / "manifest.json", pdir / "manifest.json")
            before_files = sorted(p.name for p in pdir.rglob("*"))

            srv = StudioServer(pdir, port=0, readonly=True, prewarm=False)
            srv.start_background()
            try:
                base = srv.url
                st, state = _http_json(f"{base}/api/state")
                self.assertEqual(st, 200)
                self.assertTrue(state["readonly"])
                self.assertTrue(state["ok"])

                # Write endpoints MUST return 403
                st_p, _ = _http_json(f"{base}/api/patch", "POST", {"edits": [{"kind": "attribute", "target": "chassis.speedTarget", "value": 0.2}]})
                self.assertEqual(st_p, 403)

                # Saving layout writes ONLY into week15/results/studio-cache/, NEVER into source dir
                st_l, lay = _http_json(f"{base}/api/layout", "POST", {"view": "GeneralView", "nodes": {"part:chassis": {"x": 50, "y": 50}}})
                self.assertEqual(st_l, 200)
                self.assertIn("studio-cache", lay["layout_path"])

                after_files = sorted(p.name for p in pdir.rglob("*"))
                self.assertEqual(before_files, after_files)
            finally:
                srv.close()
                # Clean up test cache folder inside week15/results/studio-cache
                if srv.session.cache_dir.exists() and "studio-cache" in str(srv.session.cache_dir):
                    shutil.rmtree(srv.session.cache_dir, ignore_errors=True)

    def test_chat_shell_launches_and_stops_studio(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = self._make_project(Path(td), "four_wheel")
            shell = V14ChatShell(pdir)
            try:
                keep, out = shell.handle_command("studio 0")
                self.assertTrue(keep)
                self.assertIn("http://127.0.0.1:", out)
                assert shell.studio_server is not None
                st, health = _http_json(f"{shell.studio_server.url}/api/health")
                self.assertEqual(st, 200)
                self.assertEqual(health["status"], "ok")
                keep2, out2 = shell.handle_command("studio-stop")
                self.assertTrue(keep2)
                self.assertIn("已停止", out2)
            finally:
                shell.close()


if __name__ == "__main__":
    unittest.main()
