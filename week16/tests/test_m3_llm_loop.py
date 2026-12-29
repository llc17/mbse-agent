"""Phase M3a Offline Unit Tests: Budget conservative unlock, stdlib LLM SSE client,
anti-spoiler sanitization, M3 UAV closed-loop design/repair engine, OMC/RK4 crosscheck,
EIDS-03-CONFIRM Studio transparency, Excel formula-injection defense, and v15 CLI routing.

Zero real network calls, zero API cost, zero real OMC calls.
"""

from __future__ import annotations

import ast
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

from openpyxl import load_workbook

WEEK16_DIR = Path(__file__).resolve().parents[1]
if str(WEEK16_DIR) not in sys.path:
    sys.path.insert(0, str(WEEK16_DIR))

import v15  # noqa: E402
from mbse_core.runtime.budget import (  # noqa: E402
    BudgetBlockedError,
    BudgetError,
    BudgetPolicy,
    SLOT_RECEIPT_FILENAME,
    SLOT_TRANSPORT_ERROR_FILENAME,
    claim_slot,
    inspect_budget,
    record_slot_transport_error,
    settle_unresolved_slot_conservatively,
    write_budget_policy,
)
from mbse_core.runtime.llm_client import (  # noqa: E402
    DEFAULT_BASE_URL,
    DEFAULT_IDLE_TIMEOUT_S,
    DEFAULT_MAX_TOKENS,
    DEFAULT_MODEL,
    DEFAULT_REASONING_EFFORT,
    DEFAULT_THINKING_TYPE,
    DEFAULT_WALL_TIMEOUT_S,
    LlmProviderConfig,
    LlmTransportError,
    LlmTransportResponse,
    LlmUsageMissingError,
    OpenAICompatibleLlmClient,
    load_api_key_on_demand,
    redact_secrets,
)
from mbse_core.studio.adapter import GenericSysmlStudioAdapter  # noqa: E402
from packs.multirotor_uav.catalog import (  # noqa: E402
    FULL_SPEED_GRID_MPS,
    load_catalog,
    prove_task_infeasible_across_catalog,
    scan_full_speed_feasible_space,
)
from packs.multirotor_uav.chat_shell import MultirotorChatShell  # noqa: E402
from packs.multirotor_uav.diagnoser import diagnose_uav_project  # noqa: E402
from packs.multirotor_uav.eids_rules import (  # noqa: E402
    export_eids_xlsx,
    project_and_check_uav_eids,
)
from packs.multirotor_uav.llm_designer import (  # noqa: E402
    AUTO_LOOP_CONFIRM_ACTOR,
    AUTO_LOOP_CONFIRM_MODE,
    FORBIDDEN_SPOILER_KEYS,
    FORBIDDEN_SPOILER_PHRASES,
    LlmCacheMissError,
    LlmResponseCache,
    SpoilerLeakageError,
    assert_no_spoiler_leakage,
    build_compact_catalog_menu,
    build_m3_llm_decision_schema,
    build_repair_messages,
    crosscheck_omc_with_rk4,
    invoke_llm_with_cache,
    make_cache_key,
    run_uav_llm_design_loop,
    sanitize_diagnosis_for_llm,
    validate_llm_proposal,
)
from packs.multirotor_uav.pack import MultirotorUavPack  # noqa: E402
from packs.multirotor_uav.preflight import run_preflight, run_preflight_on_spec  # noqa: E402
from packs.multirotor_uav.spec_io import (  # noqa: E402
    SPEC_XLSX_FILENAME,
    load_spec_record,
    write_spec_xlsx,
)


def _make_policy(
    project_dir: Path,
    *,
    max_cost_usd: str = "10.00",
    max_requests: int = 20,
    max_repairs_per_action: int = 3,
    max_output_tokens_per_req: int = DEFAULT_MAX_TOKENS,
) -> BudgetPolicy:
    now = datetime.now(timezone.utc)
    return BudgetPolicy(
        budget_id="bgt-m3a-test",
        project_name=project_dir.name,
        model=DEFAULT_MODEL,
        start_utc=(now - timedelta(minutes=5)).isoformat(),
        stop_utc=(now + timedelta(hours=6)).isoformat(),
        approval_note="M3a offline unit test authorization",
        max_requests=max_requests,
        max_repairs_per_action=max_repairs_per_action,
        max_cost_usd=Decimal(max_cost_usd),
        input_usd_per_m=Decimal("0.30"),
        output_usd_per_m=Decimal("1.20"),
        max_input_tokens_per_req=128000,
        max_output_tokens_per_req=max_output_tokens_per_req,
        timeout_s=DEFAULT_WALL_TIMEOUT_S,
        status="approved",
        bound_sysml_sha256="",
    )


def _sse_chunks_for_reply(
    content: str,
    *,
    reasoning: str = "step-by-step physics check",
    finish_reason: str = "stop",
    include_usage: bool = True,
    prompt_tokens: int = 1200,
    completion_tokens: int = 400,
    reasoning_tokens: int = 260,
    cache_hit_tokens: int = 800,
) -> list[str]:
    mid = max(1, len(content) // 2)
    chunks = [
        ": keep-alive\n\n",
        "data: " + json.dumps({
            "choices": [{"index": 0, "delta": {"reasoning_content": reasoning}, "finish_reason": None}]
        }, ensure_ascii=False) + "\n\n",
        "data: " + json.dumps({
            "choices": [{"index": 0, "delta": {"content": content[:mid]}, "finish_reason": None}]
        }, ensure_ascii=False) + "\n\n",
        "data: " + json.dumps({
            "choices": [{"index": 0, "delta": {"content": content[mid:]}, "finish_reason": finish_reason}]
        }, ensure_ascii=False) + "\n\n",
    ]
    if include_usage:
        chunks.append(
            "data: " + json.dumps({
                "choices": [],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": prompt_tokens + completion_tokens,
                    "prompt_cache_hit_tokens": cache_hit_tokens,
                    "prompt_cache_miss_tokens": prompt_tokens - cache_hit_tokens,
                    "completion_tokens_details": {"reasoning_tokens": reasoning_tokens},
                },
            }, ensure_ascii=False) + "\n\n"
        )
    chunks.append("data: [DONE]\n\n")
    return chunks


class TestM3aBudgetAndLlmClient(unittest.TestCase):
    def test_01_budget_conservative_settlement_unlock_and_guards(self) -> None:
        with tempfile.TemporaryDirectory(prefix="m3a_bgt_") as td:
            pdir = Path(td) / "uav_bgt"
            pdir.mkdir(parents=True)
            pol = _make_policy(pdir, max_cost_usd="5.00", max_output_tokens_per_req=DEFAULT_MAX_TOKENS)
            write_budget_policy(pdir, pol)

            slot = claim_slot(
                pdir,
                category="design",
                action="round_0",
                request_sha256="a" * 64,
                reserved_input_tokens=2000,
                reserved_output_tokens=DEFAULT_MAX_TOKENS,
            )
            record_slot_transport_error(slot.slot_dir, outbound_sent=True, error_summary="mid-stream drop")

            blocked = inspect_budget(pdir)
            self.assertEqual(blocked.status, "unresolved_slots_blocked")
            self.assertEqual(len(blocked.unresolved_slots), 1)
            with self.assertRaises(BudgetBlockedError) as ctx:
                claim_slot(pdir, category="design", action="round_1", request_sha256="b" * 64)
            self.assertEqual(ctx.exception.status, "unresolved_slots_blocked")

            # Operator-only guards
            with self.assertRaises(ValueError):
                settle_unresolved_slot_conservatively(pdir, slot.slot_dir, actor="", note="ok")
            with self.assertRaises(ValueError):
                settle_unresolved_slot_conservatively(pdir, slot.slot_dir, actor="ops", note="  ")
            with self.assertRaises(ValueError):
                settle_unresolved_slot_conservatively(pdir, "../escape", actor="ops", note="bad")

            # Explicit conservative settlement at full reserved cost
            settled = settle_unresolved_slot_conservatively(
                pdir,
                slot.slot_dir.relative_to(pdir),
                actor="human_ops",
                note="confirmed timeout after request left host",
            )
            self.assertEqual(settled.status, "settled_conservative")
            self.assertEqual(settled.actual_cost_usd, slot.reserved_cost_usd)
            self.assertGreater(settled.actual_cost_usd, Decimal("0.47"))

            rec_json = json.loads((slot.slot_dir / SLOT_RECEIPT_FILENAME).read_text(encoding="utf-8"))
            self.assertEqual(rec_json["settlement"], "conservative_reserved")
            self.assertEqual(rec_json["settled_by"], "human_ops")

            unlocked = inspect_budget(pdir)
            self.assertEqual(unlocked.status, "ok")
            self.assertEqual(unlocked.unresolved_slots, [])
            self.assertEqual(unlocked.spent_cost_usd, slot.reserved_cost_usd)

            # Refuse overwriting an already settled slot
            with self.assertRaises(BudgetError):
                settle_unresolved_slot_conservatively(pdir, slot.slot_dir, actor="human_ops", note="again")

            # Anti-tamper check: lowering tokens inside conservative receipt never lowers charged cost below reserved
            rec_json["input_tokens"] = 0
            rec_json["output_tokens"] = 0
            (slot.slot_dir / SLOT_RECEIPT_FILENAME).write_text(json.dumps(rec_json), encoding="utf-8")
            checked = inspect_budget(pdir)
            self.assertEqual(checked.spent_cost_usd, slot.reserved_cost_usd)

    def test_02_llm_client_defaults_sse_usage_guard_timeouts_and_redaction(self) -> None:
        cfg = LlmProviderConfig()
        self.assertEqual(cfg.base_url, DEFAULT_BASE_URL)
        self.assertEqual(cfg.model, DEFAULT_MODEL)
        self.assertEqual(cfg.thinking_type, DEFAULT_THINKING_TYPE)
        self.assertEqual(cfg.reasoning_effort, DEFAULT_REASONING_EFFORT)
        self.assertEqual(cfg.max_tokens, 393216)
        self.assertEqual(cfg.idle_timeout_s, 120.0)
        self.assertEqual(cfg.wall_timeout_s, 1800.0)

        secret = "sk" + "-live-secret-998877665544332211"
        other_secret = "sk" + "-anotherSecret12345"
        red = redact_secrets(
            f"Authorization: Bearer {secret} DEEPSEEK_API_KEY={secret} leak {other_secret}",
            secret_values=(secret,),
        )
        self.assertNotIn(secret, red)
        self.assertNotIn(other_secret, red)
        self.assertIn("[REDACTED_API_KEY]", red)

        with tempfile.TemporaryDirectory(prefix="m3a_llm_") as td:
            root = Path(td)
            dotenv = root / ".env"
            dotenv.write_text(f"# test\nexport CUSTOM_LLM_KEY='{secret}'\n", encoding="utf-8")
            self.assertEqual(load_api_key_on_demand("CUSTOM_LLM_KEY", dotenv_paths=(dotenv,)), secret)

            pdir = root / "proj_llm"
            pdir.mkdir()
            write_budget_policy(pdir, _make_policy(pdir, max_cost_usd="5.00"))

            # 1) Normal SSE streaming with full max_tokens=393216 reservation & secret redaction in audits
            captured_payload: dict[str, object] = {}

            def _ok_transport(url, headers, payload, idle_t, wall_t, conn_t):
                captured_payload.update(payload)
                self.assertEqual(payload["max_tokens"], 393216)
                self.assertEqual(payload["thinking"], {"type": "enabled"})
                self.assertEqual(payload["reasoning_effort"], "max")
                self.assertEqual(idle_t, 120.0)
                return LlmTransportResponse(
                    http_status=200,
                    sse_chunks=_sse_chunks_for_reply(
                        '{"action":"stop_infeasible","rationale":"ok"}',
                        prompt_tokens=1000,
                        completion_tokens=500,
                        reasoning_tokens=320,
                        cache_hit_tokens=600,
                    ),
                )

            client = OpenAICompatibleLlmClient(cfg, transport=_ok_transport, api_key=secret)
            res = client.chat_completion(
                [{"role": "user", "content": "hello"}],
                budget_project_dir=pdir,
                category="design",
                action="test_ok",
            )
            self.assertEqual(res.finish_reason, "stop")
            self.assertEqual(res.input_tokens, 1000)
            self.assertEqual(res.output_tokens, 500)
            self.assertEqual(res.reasoning_tokens, 320)
            self.assertEqual(res.prompt_cache_hit_tokens, 600)
            self.assertEqual(res.actual_cost_usd, Decimal("0.000900"))
            self.assertIsNotNone(res.slot_dir)
            req_audit_txt = (res.slot_dir / "request_audit.json").read_text(encoding="utf-8")
            self.assertNotIn(secret, req_audit_txt)
            self.assertIn("[REDACTED_API_KEY]", req_audit_txt)
            slot_meta = json.loads((res.slot_dir / "slot.json").read_text(encoding="utf-8"))
            self.assertEqual(slot_meta["reserved_output_tokens"], 393216)

            # 2) Pre-connect unsent error -> auto-releases slot, redacts key in error message
            def _unsent_transport(url, headers, payload, idle_t, wall_t, conn_t):
                raise LlmTransportError(f"DNS fail with {secret}", outbound_sent=False)

            client_unsent = OpenAICompatibleLlmClient(cfg, transport=_unsent_transport, api_key=secret)
            with self.assertRaises(LlmTransportError) as ctx_u:
                client_unsent.chat_completion(
                    [{"role": "user", "content": "hello2"}],
                    budget_project_dir=pdir,
                    category="design",
                    action="test_unsent",
                )
            self.assertFalse(ctx_u.exception.outbound_sent)
            self.assertNotIn(secret, str(ctx_u.exception))
            insp_after_unsent = inspect_budget(pdir)
            self.assertEqual(insp_after_unsent.status, "ok")
            self.assertEqual(insp_after_unsent.requests_used, 1)

            # 3) Missing usage on HTTP 200 -> refuses $0 finalization and leaves slot unresolved
            def _no_usage_transport(url, headers, payload, idle_t, wall_t, conn_t):
                return LlmTransportResponse(
                    http_status=200,
                    sse_chunks=_sse_chunks_for_reply('{"action":"stop_infeasible","rationale":"x"}', include_usage=False),
                )

            client_no_usage = OpenAICompatibleLlmClient(cfg, transport=_no_usage_transport, api_key=secret)
            with self.assertRaises(LlmUsageMissingError):
                client_no_usage.chat_completion(
                    [{"role": "user", "content": "hello3"}],
                    budget_project_dir=pdir,
                    category="design",
                    action="test_no_usage",
                )
            insp_blocked = inspect_budget(pdir)
            self.assertEqual(insp_blocked.status, "unresolved_slots_blocked")
            self.assertEqual(len(insp_blocked.unresolved_slots), 1)
            unresolved_dir = Path(insp_blocked.unresolved_slots[0]["slot_dir"])
            self.assertFalse((unresolved_dir / SLOT_RECEIPT_FILENAME).exists())
            te = json.loads((unresolved_dir / SLOT_TRANSPORT_ERROR_FILENAME).read_text(encoding="utf-8"))
            self.assertTrue(te["outbound_sent"])
            self.assertNotIn(secret, te["error_summary"])

            # Unlock via explicit conservative settlement
            settle_unresolved_slot_conservatively(pdir, unresolved_dir, actor="ops", note="missing usage settle")
            self.assertEqual(inspect_budget(pdir).status, "ok")

            # 4) Streaming idle timeout (virtual clock advances > 120s between chunks)
            ticks = iter([0.0, 1.0, 125.0])

            def _idle_transport(url, headers, payload, idle_t, wall_t, conn_t):
                return LlmTransportResponse(
                    http_status=200,
                    sse_chunks=[
                        'data: {"choices":[{"delta":{"content":"{"}}]}\n\n',
                        'data: {"choices":[{"delta":{"content":"}"}}]}\n\n',
                    ],
                )

            client_idle = OpenAICompatibleLlmClient(
                cfg,
                transport=_idle_transport,
                api_key=secret,
                clock_fn=lambda: next(ticks),
            )
            with self.assertRaises(LlmTransportError) as ctx_idle:
                client_idle.chat_completion(
                    [{"role": "user", "content": "slow"}],
                    budget_project_dir=pdir,
                    category="design",
                    action="test_idle",
                )
            self.assertTrue(ctx_idle.exception.outbound_sent)
            self.assertEqual(ctx_idle.exception.error_code, "stream_idle_timeout")
            self.assertEqual(inspect_budget(pdir).status, "unresolved_slots_blocked")


class TestM3aSpecCatalogPreflightAndSanitizer(unittest.TestCase):
    def test_03_b_section_and_cruise_speed_unspecified_preflight_no_false_block(self) -> None:
        cat = load_catalog()
        pack = MultirotorUavPack()
        with tempfile.TemporaryDirectory(prefix="m3a_spec_") as td:
            root = Path(td)
            # Medium-heavy mission (payload=1.8 kg) where 4S default would fail, but 6S is feasible
            src_json = root / "free_task.json"
            src_json.write_text(
                json.dumps(
                    {
                        "payload_mass_kg": 1.8,
                        "range_oneway_m": 1200.0,
                        "cruise_alt_m": 40.0,
                        "target_hover_s": 180.0,
                        "min_twr": 2.0,
                        "min_soc_end": 0.20,
                        "v_cutoff_cell_v": 3.50,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            pdir = root / "proj_free"
            pack.new_project(pdir, source=src_json, need="自由选型中载巡检")
            sr = pack.read_spec(pdir)
            self.assertEqual(sr.status, "ok")
            rec = load_spec_record(pdir)
            assert rec is not None
            self.assertTrue(rec["b_section_unspecified"])
            self.assertTrue(rec["cruise_speed_unspecified"])
            self.assertNotIn("kit_id", rec["user_specified_fields"])
            self.assertNotIn("cruise_speed_mps", rec["user_specified_fields"])

            # Preflight must PASS across full catalog instead of falsely reporting BLOCKED_CONFIG_INFEASIBLE
            pf = run_preflight(pdir, catalog=cat)
            self.assertEqual(pf.status, "PASS")
            self.assertEqual(pf.blocking_count, 0)
            self.assertIsNone(pf.details.get("block_code"))
            self.assertTrue(pf.details.get("b_section_unspecified"))

            # Impossible mission with blank B section MUST still be blocked as BLOCKED_TASK_INFEASIBLE
            pf_imp = run_preflight_on_spec(
                {
                    "payload_mass_kg": 20.0,
                    "range_oneway_m": 1000.0,
                    "cruise_alt_m": 30.0,
                    "target_hover_s": 120.0,
                    "min_twr": 2.0,
                    "min_soc_end": 0.20,
                    "v_cutoff_cell_v": 3.50,
                },
                catalog=cat,
                b_section_unspecified=True,
                cruise_speed_unspecified=True,
            )
            self.assertEqual(pf_imp.status, "BLOCKED")
            self.assertEqual(pf_imp.details.get("block_code"), "BLOCKED_TASK_INFEASIBLE")

    def test_04_catalog_full_speed_grid_ranking_and_infeasibility_proof(self) -> None:
        cat = load_catalog()
        self.assertEqual(FULL_SPEED_GRID_MPS, tuple(float(v) for v in range(2, 19)))
        self.assertEqual(len(FULL_SPEED_GRID_MPS), 17)

        cands = scan_full_speed_feasible_space(
            cat,
            payload_mass_kg=0.3,
            range_oneway_m=600.0,
            cruise_alt_m=30.0,
            target_hover_s=180.0,
            min_twr=2.0,
            min_soc_end=0.20,
            v_cutoff_cell_v=3.50,
        )
        self.assertGreater(len(cands), 5)
        self.assertTrue(cands[0]["grid_optimal"])
        self.assertTrue(all(not c["grid_optimal"] for c in cands[1:]))
        # Verify lightest mass first, then highest SOC margin among equal-mass entries
        for a, b in zip(cands, cands[1:]):
            self.assertLessEqual(a["m_total_kg"], b["m_total_kg"] + 1e-9)
            if abs(a["m_total_kg"] - b["m_total_kg"]) < 1e-9:
                self.assertGreaterEqual(a["soc_end_worst"], b["soc_end_worst"] - 1e-9)

        proof = prove_task_infeasible_across_catalog(
            cat,
            payload_mass_kg=20.0,
            range_oneway_m=500.0,
            cruise_alt_m=30.0,
            target_hover_s=60.0,
            min_twr=2.0,
            min_soc_end=0.20,
            v_cutoff_cell_v=3.50,
        )
        self.assertTrue(proof["infeasible"])
        self.assertEqual(proof["hardware_combos_checked"], 16)
        self.assertEqual(proof["speeds_checked"], list(FULL_SPEED_GRID_MPS))
        self.assertEqual(proof["total_grid_points_checked"], 16 * 17)
        self.assertEqual(proof["feasible_count"], 0)

    def test_05_anti_spoiler_sanitizer_and_compact_menu_guards(self) -> None:
        cat = load_catalog()
        pack = MultirotorUavPack()
        menu = build_compact_catalog_menu(cat)
        self.assertEqual(len(menu["kits"]), 3)
        self.assertEqual(len(menu["batteries"]), 5)
        assert_no_spoiler_leakage(menu, context="compact_menu")

        with tempfile.TemporaryDirectory(prefix="m3a_san_") as td:
            pdir = Path(td) / "trap_proj"
            trap_spec = dict(cat.demo_cases["demo_dynamic_trap_4s_x4"])
            pack.new_project(pdir, spec_overrides=trap_spec, need="动态陷阱测试")
            pack.read_spec(pdir)
            pack.build_sysml(pdir)
            pack.confirm_design(pdir, actor="tester")
            sim = pack.run_simulation(pdir, backend="rk4")
            self.assertEqual(sim.status, "FAIL")

            raw_diag = diagnose_uav_project(pdir, save=False, catalog=cat)
            # Confirm raw human diagnosis DOES contain hints that must be stripped before LLM
            self.assertTrue(raw_diag.get("feasible_candidates"))
            self.assertIsNotNone(raw_diag.get("minimal_upgrade"))

            fake_pf = {
                "status": "BLOCKED",
                "issues": ["[BLOCKED_CONFIG_INFEASIBLE] 菜单存在 4 组可行升级方案（推荐最小升级：X4 + kit_6s_15in_medium）"],
                "details": {"block_code": "BLOCKED_CONFIG_INFEASIBLE", "interface_findings": []},
            }
            judge_data = json.loads((pdir / "judge.json").read_text(encoding="utf-8"))
            sanitized = sanitize_diagnosis_for_llm(
                raw_diag,
                current_config={
                    "rotor_config": "X4",
                    "kit_id": "kit_4s_10in_light",
                    "battery_id": "gens_ace_4s_5000mah_45c",
                    "cruise_speed_mps": 9.0,
                },
                judge_payload=judge_data,
                preflight_result=fake_pf,
            )
            for forbidden_k in FORBIDDEN_SPOILER_KEYS:
                self.assertNotIn(forbidden_k, sanitized)
            san_str = json.dumps(sanitized, ensure_ascii=False)
            for phrase in FORBIDDEN_SPOILER_PHRASES:
                self.assertNotIn(phrase, san_str)
            self.assertTrue(sanitized["failed_requirements"])
            self.assertIn("v_cell_gap_v", sanitized["deficits"])

            msgs = build_repair_messages(
                trap_spec,
                need="动态陷阱",
                cruise_speed_unspecified=False,
                sanitized_diagnosis=sanitized,
                repair_round=1,
                max_repairs=3,
                catalog=cat,
            )
            assert_no_spoiler_leakage(msgs, context="repair_msgs")

            # Verify spoiler assertion triggers immediately on leakage
            with self.assertRaises(SpoilerLeakageError):
                assert_no_spoiler_leakage({"nested": {"minimal_upgrade": {"kit_id": "x"}}})
            with self.assertRaises(SpoilerLeakageError):
                assert_no_spoiler_leakage({"note": "推荐最小升级：X4 + kit_6s"})


class TestM3aValidatorClosedLoopAndIntegrations(unittest.TestCase):
    def test_06_proposal_validator_strict_guards(self) -> None:
        cat = load_catalog()
        spec = dict(cat.demo_cases["demo_dynamic_trap_4s_x4"])
        cur = {
            "rotor_config": "X4",
            "kit_id": "kit_4s_10in_light",
            "battery_id": "gens_ace_4s_5000mah_45c",
            "cruise_speed_mps": 9.0,
        }
        tried = {("X4", "kit_4s_10in_light", "gens_ace_4s_5000mah_45c", 9.0)}

        # Schema omits adjust_cruise_speed & cruise_speed_mps when speed is fixed
        fixed_schema = build_m3_llm_decision_schema(mode="repair", cruise_speed_unspecified=False, fixed_cruise_speed_mps=9.0)
        self.assertNotIn("adjust_cruise_speed", fixed_schema["properties"]["action"]["enum"])
        self.assertNotIn("cruise_speed_mps", fixed_schema["properties"])
        self.assertNotIn("wheelbase_m", fixed_schema["properties"])

        # 1) Truncated output
        v_trunc = validate_llm_proposal(
            '{"action":"switch_kit","kit_id":"kit_6s_15in_medium","rationale":"ok"}',
            finish_reason="length",
            mode="repair",
            spec=spec,
            cruise_speed_unspecified=False,
            catalog=cat,
            current_config=cur,
            tried_signatures=tried,
        )
        self.assertFalse(v_trunc.valid)
        self.assertEqual(v_trunc.error_code, "TRUNCATED_OUTPUT")

        # 2) Bad JSON
        v_json = validate_llm_proposal(
            "not json at all",
            finish_reason="stop",
            mode="repair",
            spec=spec,
            cruise_speed_unspecified=False,
            catalog=cat,
            current_config=cur,
            tried_signatures=tried,
        )
        self.assertFalse(v_json.valid)
        self.assertEqual(v_json.error_code, "INVALID_JSON")

        # 3) Redline edit forbidden
        v_red = validate_llm_proposal(
            json.dumps({"action": "apply_design_decision", "min_twr": 1.5, "kit_id": "kit_6s_15in_medium", "rationale": "x"}),
            finish_reason="stop",
            mode="repair",
            spec=spec,
            cruise_speed_unspecified=False,
            catalog=cat,
            current_config=cur,
            tried_signatures=tried,
        )
        self.assertFalse(v_red.valid)
        self.assertEqual(v_red.error_code, "FORBIDDEN_REDLINE_EDIT")

        # 4) wheelbase_m forbidden in M3 LLM output
        v_wb = validate_llm_proposal(
            json.dumps({"action": "switch_kit", "kit_id": "kit_6s_15in_medium", "wheelbase_m": 0.72, "rationale": "x"}),
            finish_reason="stop",
            mode="repair",
            spec=spec,
            cruise_speed_unspecified=False,
            catalog=cat,
            current_config=cur,
            tried_signatures=tried,
        )
        self.assertFalse(v_wb.valid)
        self.assertEqual(v_wb.error_code, "FORBIDDEN_WHEELBASE_FIELD")

        # 5) Locked cruise speed violation
        v_spd1 = validate_llm_proposal(
            json.dumps({"action": "adjust_cruise_speed", "cruise_speed_mps": 6.0, "rationale": "slow down"}),
            finish_reason="stop",
            mode="repair",
            spec=spec,
            cruise_speed_unspecified=False,
            catalog=cat,
            current_config=cur,
            tried_signatures=tried,
        )
        self.assertFalse(v_spd1.valid)
        self.assertEqual(v_spd1.error_code, "FIXED_CRUISE_SPEED_VIOLATION")

        v_spd2 = validate_llm_proposal(
            json.dumps({"action": "apply_design_decision", "kit_id": "kit_6s_15in_medium", "cruise_speed_mps": 6.0, "rationale": "x"}),
            finish_reason="stop",
            mode="repair",
            spec=spec,
            cruise_speed_unspecified=False,
            catalog=cat,
            current_config=cur,
            tried_signatures=tried,
        )
        self.assertFalse(v_spd2.valid)
        self.assertEqual(v_spd2.error_code, "FIXED_CRUISE_SPEED_VIOLATION")

        # Allowed when cruise_speed_unspecified=True
        v_spd_ok = validate_llm_proposal(
            json.dumps({"action": "adjust_cruise_speed", "cruise_speed_mps": 6.0, "rationale": "lower drag"}),
            finish_reason="stop",
            mode="repair",
            spec=spec,
            cruise_speed_unspecified=True,
            catalog=cat,
            current_config=cur,
            tried_signatures=tried,
        )
        self.assertTrue(v_spd_ok.valid)
        self.assertEqual(v_spd_ok.target_config["cruise_speed_mps"], 6.0)

        # 6) Duplicate proposal rejected
        v_dup = validate_llm_proposal(
            json.dumps({"action": "switch_kit", "kit_id": "kit_4s_10in_light", "battery_id": "gens_ace_4s_5000mah_45c", "rationale": "retry same"}),
            finish_reason="stop",
            mode="repair",
            spec=spec,
            cruise_speed_unspecified=False,
            catalog=cat,
            current_config=cur,
            tried_signatures=tried,
        )
        self.assertFalse(v_dup.valid)
        self.assertEqual(v_dup.error_code, "DUPLICATE_PROPOSAL")

        # 7) Illegal cross-unit interface (6S kit + 4S battery -> EIDS-03-VOLT)
        v_if = validate_llm_proposal(
            json.dumps({"action": "switch_kit", "kit_id": "kit_6s_15in_medium", "battery_id": "gens_ace_4s_5000mah_45c", "rationale": "mismatch"}),
            finish_reason="stop",
            mode="repair",
            spec=spec,
            cruise_speed_unspecified=False,
            catalog=cat,
            current_config=cur,
            tried_signatures=tried,
        )
        self.assertFalse(v_if.valid)
        self.assertEqual(v_if.error_code, "ILLEGAL_INTERFACE")
        self.assertIn("EIDS-03-VOLT", v_if.error_message)

    def test_07_closed_loop_dual_modes_early_stop_invalid_round_and_cache_key(self) -> None:
        cat = load_catalog()
        pack = MultirotorUavPack()

        with tempfile.TemporaryDirectory(prefix="m3a_loop_") as td:
            root = Path(td)

            # --- A) Impossible task -> 0-round, 0-API early stop ---
            p_imp = root / "imp_task"
            write_spec_xlsx(
                p_imp / SPEC_XLSX_FILENAME,
                {
                    "payload_mass_kg": 20.0,
                    "range_oneway_m": 800.0,
                    "cruise_alt_m": 30.0,
                    "target_hover_s": 120.0,
                    "cruise_speed_mps": "",
                    "rotor_config": "",
                    "kit_id": "",
                    "battery_id": "",
                    "wheelbase_m": "",
                },
                catalog=cat,
            )
            pack.read_spec(p_imp)
            called = {"n": 0}

            def _must_not_call(*args, **kwargs):
                called["n"] += 1
                raise AssertionError("LLM must not be called on provably infeasible task")

            client_guard = OpenAICompatibleLlmClient(transport=_must_not_call)
            res_imp = run_uav_llm_design_loop(p_imp, llm_client=client_guard, mode="free_selection", sim_backend="rk4")
            self.assertEqual(res_imp["status"], "EARLY_STOP_INFEASIBLE")
            self.assertEqual(res_imp["llm_calls"], 0)
            self.assertEqual(res_imp["sim_runs"], 0)
            self.assertEqual(called["n"], 0)

            # --- B) Free-selection: Round 0 FAIL -> Repair 1 duplicate (no sim, consumes 1 round) -> Repair 2 PASS ---
            p_free = root / "free_trap"
            write_spec_xlsx(
                p_free / SPEC_XLSX_FILENAME,
                {
                    "payload_mass_kg": 1.0,
                    "range_oneway_m": 1350.0,
                    "cruise_alt_m": 40.0,
                    "target_hover_s": 180.0,
                    "cruise_speed_mps": "",
                    "min_twr": 2.0,
                    "min_soc_end": 0.20,
                    "v_cutoff_cell_v": 3.50,
                    "rotor_config": "",
                    "kit_id": "",
                    "battery_id": "",
                    "wheelbase_m": "",
                },
                catalog=cat,
            )
            pack.read_spec(p_free)
            write_budget_policy(p_free, _make_policy(p_free, max_cost_usd="5.00"))

            replies_free = iter([
                # Round 0: picks 4S trap config -> valid interface, dynamic FAIL
                (
                    json.dumps({
                        "action": "apply_design_decision",
                        "rotor_config": "X4",
                        "kit_id": "kit_4s_10in_light",
                        "battery_id": "gens_ace_4s_5000mah_45c",
                        "cruise_speed_mps": 9.0,
                        "rationale": "初始尝试 4S 轻载方案",
                    }),
                    "stop",
                    "SECRET_REASONING_TOKEN_NEVER_ECHO",
                ),
                # Repair 1: repeats exact same config -> rejected WITHOUT running sim, consumes round 1
                (
                    json.dumps({
                        "action": "apply_design_decision",
                        "rotor_config": "X4",
                        "kit_id": "kit_4s_10in_light",
                        "battery_id": "gens_ace_4s_5000mah_45c",
                        "cruise_speed_mps": 9.0,
                        "rationale": "重复尝试",
                    }),
                    "stop",
                    "dup reasoning",
                ),
                # Repair 2: composite upgrade to X6 + 6S 15in + 6S 10Ah -> PASS (TWR=2.20 >= 2.0)
                (
                    json.dumps({
                        "action": "apply_design_decision",
                        "rotor_config": "X6",
                        "kit_id": "kit_6s_15in_medium",
                        "battery_id": "tattu_plus_6s_10000mah_25c",
                        "cruise_speed_mps": 9.0,
                        "rationale": "针对欠压与推重比升级至 X6 + 6S 15 寸 + 10Ah",
                    }),
                    "stop",
                    "upgrade reasoning",
                ),
            ])
            seen_prompts: list[str] = []

            def _free_transport(url, headers, payload, idle_t, wall_t, conn_t):
                # Independent single-turn check: always [system, user], never echoes prior reasoning
                self.assertEqual(len(payload["messages"]), 2)
                joined = json.dumps(payload["messages"], ensure_ascii=False)
                self.assertNotIn("SECRET_REASONING_TOKEN_NEVER_ECHO", joined)
                assert_no_spoiler_leakage(payload["messages"], context="free_transport_prompt")
                seen_prompts.append(joined)
                content, fr, reas = next(replies_free)
                return LlmTransportResponse(
                    http_status=200,
                    sse_chunks=_sse_chunks_for_reply(content, reasoning=reas, finish_reason=fr),
                )

            cache_dir = root / "llm_cache"
            client_free = OpenAICompatibleLlmClient(transport=_free_transport)
            res_free = run_uav_llm_design_loop(
                p_free,
                llm_client=client_free,
                mode="auto",
                max_repair_rounds=3,
                sim_backend="rk4",
                budget_project_dir=p_free,
                task_id="T03_test",
                arm="v15_agent",
                cache_dir=cache_dir,
                cache_mode="read_write",
            )
            self.assertEqual(res_free["mode"], "free_selection")
            self.assertEqual(res_free["status"], "PASS")
            self.assertEqual(res_free["llm_calls"], 3)
            self.assertEqual(res_free["repair_rounds_used"], 2)
            # Sim ran ONLY twice (Round 0 + Repair 2); Repair 1 duplicate did NOT run sim!
            self.assertEqual(res_free["sim_runs"], 2)
            self.assertFalse(res_free["rounds"][1]["sim_ran"])
            self.assertEqual(res_free["rounds"][1]["error_code"], "DUPLICATE_PROPOSAL")
            self.assertEqual(res_free["version_id"], "v2")

            # Confirm receipt carries transparent auto_loop_pending_human tag
            rec_conf = json.loads((p_free / "confirm_receipt.json").read_text(encoding="utf-8"))
            self.assertEqual(rec_conf["actor"], AUTO_LOOP_CONFIRM_ACTOR)
            self.assertEqual(rec_conf["confirmation_mode"], AUTO_LOOP_CONFIRM_MODE)

            # --- C) Pure-repair mode on pre-filled v1 dynamic trap ---
            p_rep = root / "pure_repair"
            pack.new_project(p_rep, spec_overrides=dict(cat.demo_cases["demo_dynamic_trap_4s_x4"]), need="纯修复测试")
            pack.read_spec(p_rep)

            rep_replies = iter([
                json.dumps({
                    "action": "switch_kit",
                    "kit_id": "kit_6s_18in_heavy",
                    "battery_id": "tattu_plus_6s_10000mah_25c",
                    "rationale": "换档 6S 18 寸重载套件与 10Ah 消除动态欠压并满足 TWR>=2.0",
                })
            ])
            client_rep = OpenAICompatibleLlmClient(
                transport=lambda *a: LlmTransportResponse(
                    http_status=200,
                    sse_chunks=_sse_chunks_for_reply(next(rep_replies)),
                )
            )
            res_rep = run_uav_llm_design_loop(p_rep, llm_client=client_rep, mode="auto", sim_backend="rk4")
            self.assertEqual(res_rep["mode"], "repair_only")
            self.assertEqual(res_rep["status"], "PASS")
            self.assertEqual(res_rep["llm_calls"], 1)
            self.assertEqual(res_rep["repair_rounds_used"], 1)
            self.assertEqual(res_rep["sim_runs"], 2)  # v1 baseline + v2 repaired

            # --- D) 3-round stop-loss with truncated/invalid proposals (0 extra sims) ---
            p_cap = root / "cap_stop"
            pack.new_project(p_cap, spec_overrides=dict(cat.demo_cases["demo_dynamic_trap_4s_x4"]))
            pack.read_spec(p_cap)
            cap_replies = iter([
                ("bad json", "stop"),
                ('{"action":"switch_kit","kit_id":"kit_6s_15in_medium","rationale":"cut"}', "length"),
                (json.dumps({"action": "switch_kit", "kit_id": "kit_6s_15in_medium", "wheelbase_m": 0.7, "rationale": "wb"}), "stop"),
            ])
            def _cap_transport(*_a):
                content, fr = next(cap_replies)
                return LlmTransportResponse(
                    http_status=200,
                    sse_chunks=_sse_chunks_for_reply(content, finish_reason=fr),
                )

            client_cap = OpenAICompatibleLlmClient(transport=_cap_transport)
            res_cap = run_uav_llm_design_loop(p_cap, llm_client=client_cap, mode="repair_only", max_repair_rounds=3, sim_backend="rk4")
            self.assertEqual(res_cap["status"], "FAIL_MAX_REPAIRS")
            self.assertEqual(res_cap["repair_rounds_used"], 3)
            self.assertEqual(res_cap["sim_runs"], 1)  # Only baseline v1 ran sim; all 3 invalid rounds skipped sim

            # --- E) 4-tuple cache key (task_id, arm, repeat_or_round_idx, req_sha12) prevents fake repeats & supports replay_only ---
            cache = LlmResponseCache(root / "repeat_cache")
            call_counter = {"n": 0}

            def _counting_transport(url, headers, payload, idle_t, wall_t, conn_t):
                call_counter["n"] += 1
                return LlmTransportResponse(
                    http_status=200,
                    sse_chunks=_sse_chunks_for_reply(f'{{"call":{call_counter["n"]}}}'),
                )

            c_cnt = OpenAICompatibleLlmClient(transport=_counting_transport)
            same_msgs = [{"role": "user", "content": "identical prompt for 3 independent repeats"}]
            k1_res, k1 = invoke_llm_with_cache(c_cnt, same_msgs, task_id="T01", arm="pure_llm", repeat_or_round_idx="r1", cache=cache, cache_mode="read_write")
            k2_res, k2 = invoke_llm_with_cache(c_cnt, same_msgs, task_id="T01", arm="pure_llm", repeat_or_round_idx="r2", cache=cache, cache_mode="read_write")
            k3_res, k3 = invoke_llm_with_cache(c_cnt, same_msgs, task_id="T01", arm="pure_llm", repeat_or_round_idx="r3", cache=cache, cache_mode="read_write")
            self.assertEqual(call_counter["n"], 3)
            self.assertEqual(len({k1, k2, k3}), 3)
            self.assertEqual(k1[3], k2[3])  # Same req_sha12, distinct repeat index!
            self.assertNotEqual(k1_res.content, k2_res.content)

            # replay_only guarantees 0 network calls on hits and raises LlmCacheMissError on miss
            c_no_net = OpenAICompatibleLlmClient(transport=_must_not_call)
            r1_replay, _ = invoke_llm_with_cache(c_no_net, same_msgs, task_id="T01", arm="pure_llm", repeat_or_round_idx="r1", cache=cache, cache_mode="replay_only")
            self.assertTrue(r1_replay.from_cache)
            self.assertEqual(r1_replay.content, k1_res.content)
            with self.assertRaises(LlmCacheMissError):
                invoke_llm_with_cache(c_no_net, same_msgs, task_id="T01", arm="pure_llm", repeat_or_round_idx="r4", cache=cache, cache_mode="replay_only")

    def test_08_crosscheck_uncertain_margin_eids_confirm_warn_excel_escape_and_v15_cli(self) -> None:
        cat = load_catalog()
        pack = MultirotorUavPack()

        with tempfile.TemporaryDirectory(prefix="m3a_int_") as td:
            root = Path(td)
            pdir = root / "uav_int"
            pack.new_project(pdir, spec_overrides=dict(cat.demo_cases["demo_dynamic_trap_4s_x4"]))
            pack.read_spec(pdir)
            pack.build_sysml(pdir)

            # 1) Auto-loop confirmation -> EIDS-03-CONFIRM (WARN) in both eids_rules AND Studio (0 Studio edits!)
            cf_auto = pack.confirm_design(pdir, actor=AUTO_LOOP_CONFIRM_ACTOR, note="auto_round")
            self.assertEqual(cf_auto.status, "CONFIRMED")
            self.assertEqual(cf_auto.details["confirmation_mode"], AUTO_LOOP_CONFIRM_MODE)

            eids_res, view, summary = project_and_check_uav_eids(pdir, write_json=True)
            assert view is not None and summary is not None
            confirm_warns = [f for f in summary.findings if f.rule_id == "EIDS-03-CONFIRM" and f.severity == "WARN"]
            self.assertEqual(len(confirm_warns), 1)

            adapter = GenericSysmlStudioAdapter(pack=pack)
            snap_auto = adapter.load_snapshot(pdir, include_eids=True)
            studio_eids_ids = [(f["rule_id"], f["severity"]) for f in snap_auto.eids_summary["findings"]]
            self.assertIn(("EIDS-03-CONFIRM", "WARN"), studio_eids_ids)
            conf_action = next(a for a in snap_auto.studio_actions if a["id"] == "confirm_design")
            self.assertIn("升级为人工确认", conf_action["button_label"])

            # One-click human upgrade clears EIDS-03-CONFIRM (WARN)
            pack.run_studio_action(pdir, "confirm_design", {"actor": "studio_user", "note": "reviewed"})
            snap_human = adapter.load_snapshot(pdir, include_eids=True)
            studio_eids_ids_after = [f["rule_id"] for f in snap_human.eids_summary["findings"]]
            self.assertNotIn("EIDS-03-CONFIRM", studio_eids_ids_after)
            rec_after = json.loads((pdir / "confirm_receipt.json").read_text(encoding="utf-8"))
            self.assertEqual(rec_after["confirmation_mode"], "human_confirmed")

            # 2) OMC vs RK4 boundary disagreement -> UNCERTAIN_MARGIN treated conservatively as FAIL
            sim_rk = pack.run_simulation(pdir, backend="rk4")
            self.assertEqual(sim_rk.status, "FAIL")
            rk_judge = json.loads((pdir / "judge.json").read_text(encoding="utf-8"))

            agreed = crosscheck_omc_with_rk4(pdir, rk_judge, catalog=cat)
            self.assertEqual(agreed["crosscheck_status"], "AGREED")
            self.assertEqual(agreed["effective_verdict"], "FAIL")

            synthetic_omc_pass = dict(rk_judge)
            synthetic_omc_pass["verdict"] = "PASS"
            disagreed = crosscheck_omc_with_rk4(pdir, synthetic_omc_pass, catalog=cat)
            self.assertEqual(disagreed["crosscheck_status"], "UNCERTAIN_MARGIN")
            self.assertEqual(disagreed["effective_verdict"], "FAIL")

            # 3) Excel export escapes formula-injection LLM rationale (=, +, -, @)
            pack.apply_design_decision(
                pdir,
                {
                    "action": "switch_kit",
                    "kit_id": "kit_6s_15in_medium",
                    "battery_id": "tattu_plus_6s_10000mah_25c",
                    "rationale": "=CMD|' /C calc'!A0",
                },
            )
            _er2, view2, _s2 = project_and_check_uav_eids(pdir, write_json=False)
            assert view2 is not None
            xlsx_out = export_eids_xlsx(
                view2,
                pdir / "单机IDS交付表.xlsx",
                project_dir=pdir,
                decision_records=[{"version_id": "v_extra", "action": "test", "rationale": "+SUM(1,2)"}],
            )
            wb = load_workbook(xlsx_out, data_only=False)
            try:
                ws5 = wb["体检与接口校核"]
                rat_cells = [
                    str(row[3])
                    for row in ws5.iter_rows(min_row=2, values_only=True)
                    if row and row[0] == "DECISION_RATIONALE"
                ]
                self.assertGreaterEqual(len(rat_cells), 2)
                for cell_val in rat_cells:
                    self.assertTrue(cell_val.startswith("'"), f"Formula injection not escaped: {cell_val!r}")
            finally:
                wb.close()

            # 4) v15.py CLI routing for M3 subcommands (with 0 edits to v15.py!)
            buf_out = io.StringIO()
            with redirect_stdout(buf_out):
                rc_auth = v15.main(["authorize", str(pdir), "--max-cost", "3.50", "--approval-note", "cli_test", "--json"])
            self.assertEqual(rc_auth, 0)
            auth_data = json.loads(buf_out.getvalue())
            self.assertEqual(auth_data["policy"]["max_output_tokens_per_req"], 393216)

            buf_st = io.StringIO()
            with redirect_stdout(buf_st):
                rc_st = v15.main(["budget-status", str(pdir), "--json"])
            self.assertEqual(rc_st, 0)
            st_data = json.loads(buf_st.getvalue())
            self.assertEqual(st_data["status"], "ok")

            # Claim unresolved slot and settle via v15 settle-budget-slot CLI
            s_unres = claim_slot(pdir, category="design", action="cli_unres", request_sha256="c" * 64)
            record_slot_transport_error(s_unres.slot_dir, outbound_sent=True, error_summary="timeout")
            buf_set = io.StringIO()
            with redirect_stdout(buf_set):
                rc_set = v15.main([
                    "settle-budget-slot",
                    str(pdir),
                    "--slot",
                    str(s_unres.slot_dir.relative_to(pdir)),
                    "--actor",
                    "cli_ops",
                    "--note",
                    "verified timeout",
                    "--json",
                ])
            self.assertEqual(rc_set, 0)
            set_data = json.loads(buf_set.getvalue())
            self.assertEqual(set_data["budget_after"]["status"], "ok")

            # eval-m3 is routed cleanly to multirotor_uav via CommandSpec (0 edits to v15.py!)
            buf_ev = io.StringIO()
            with redirect_stdout(buf_ev):
                rc_ev = v15.main(["eval-m3", "--mode", "mock", "--out", str(root / "cli_eval_m3"), "--tasks", "T01", "--repeats", "1", "--json"])
            self.assertEqual(rc_ev, 0)
            ev_data = json.loads(buf_ev.getvalue())
            self.assertEqual(ev_data["summary"]["task_count"], 1)
            self.assertEqual(ev_data["summary"]["arms"]["v15_agent"]["tasks_passed"], 1)

            # Chat shell compact menu folds non-current steps; expanded menu (`a` / show_all=True) includes [10]-[12]
            shell = MultirotorChatShell(pack, pdir, input_fn=lambda _p: "status")
            compact_menu = shell.render_menu()
            self.assertIn("★", compact_menu)
            self.assertIn("已折叠", compact_menu)
            full_menu = shell.render_menu(show_all=True)
            self.assertIn("[10]", full_menu)
            self.assertIn("[11]", full_menu)
            self.assertIn("[12]", full_menu)
            with redirect_stdout(io.StringIO()):
                keep, out_msg = shell.handle_choice("10")
            self.assertTrue(keep)
            self.assertIn("budget-status", out_msg)

    def test_09_architecture_zero_leakage_and_base_isolation(self) -> None:
        def _imported_modules(path: Path) -> set[str]:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            mods: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        mods.add(alias.name)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    mods.add(node.module)
            return mods

        # mbse_core/runtime/budget.py and llm_client.py must contain ZERO UAV logic and ZERO v14_* / packs imports
        for rel in ("mbse_core/runtime/budget.py", "mbse_core/runtime/llm_client.py"):
            fpath = WEEK16_DIR / rel
            mods = _imported_modules(fpath)
            for mod in mods:
                self.assertFalse(mod.startswith("v14_"), f"v14 import {mod!r} leaked into {rel}")
                self.assertFalse(mod.startswith("packs"), f"domain pack import {mod!r} leaked into {rel}")
                self.assertFalse(mod.startswith("week15") or mod.startswith("week14"), f"legacy import {mod!r} in {rel}")
            txt = fpath.read_text(encoding="utf-8")
            for uav_tok in ("multirotor_uav", "kit_4s", "rotor_config", "wheelbase_m"):
                self.assertNotIn(uav_tok, txt, f"UAV symbol {uav_tok!r} leaked into {rel}")

        designer_mods = _imported_modules(WEEK16_DIR / "packs/multirotor_uav/llm_designer.py")
        for mod in designer_mods:
            self.assertFalse(mod.startswith("v14_"), f"v14 import {mod!r} in llm_designer.py")
            self.assertFalse(mod.startswith("week15") or mod.startswith("week14"), f"legacy import {mod!r} in llm_designer.py")


if __name__ == "__main__":
    unittest.main(verbosity=2)
