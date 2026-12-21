"""Komplexní testy sdílené paměti (CoALA) a živého hlasového toku Polarita s.r.o. (12/2026)."""
from __future__ import annotations

from datetime import datetime
import importlib.util
import json
from pathlib import Path
import sys
import unittest
from unittest import mock

PRODUKCE_DIR = Path(__file__).resolve().parents[1] / "nasazeni" / "produkce"
if str(PRODUKCE_DIR) not in sys.path:
    sys.path.insert(0, str(PRODUKCE_DIR))

import memory_service as mem
import polarita_voice_agent as voice_agent
import polarita_voice_hub as voice_hub
import polarita_vlna34_portal as portal
import telegram_odesli


def _load_hyphen_module(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, PRODUKCE_DIR / filename)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestMemoryAndVoiceFlow2026(unittest.TestCase):
    def test_memory_coala_rbac_and_anti_poisoning(self) -> None:
        backend = mem.InMemoryMemoryBackend()

        # TRUST_UNTRUSTED zápis do sémantických faktů musí být zamítnut 403
        code_untrusted, body_untrusted = mem.handle_memory_request(
            backend,
            "/facts/upsert",
            {
                "actor_id": "3602",
                "actor_office": "11",
                "trust_tier": "TRUST_UNTRUSTED",
                "office_scope": "11",
                "subject": "dodavatel",
                "predicate": "cislo_uctu",
                "object_value": "999999/0100",
            },
        )
        self.assertEqual(code_untrusted, 403)
        self.assertFalse(body_untrusted["ok"])

        # Ověřený vlastník (TRUST_OWNER_VOICE) zapíše sémantický fakt i epizodu
        code_fact, body_fact = mem.handle_memory_request(
            backend,
            "/facts/upsert",
            {
                "actor_id": "3101",
                "actor_office": "11",
                "trust_tier": "TRUST_OWNER_VOICE",
                "office_scope": "11",
                "subject": "rezim_callback",
                "predicate": "nocni_klid",
                "object_value": "21:00-08:00 Europe/Prague",
            },
        )
        self.assertEqual(code_fact, 200)
        self.assertEqual(body_fact["fact"]["subject"], "rezim_callback")

        code_ep, _ = mem.handle_memory_request(
            backend,
            "/episodes/upsert",
            {
                "source_type": "voice_call",
                "source_ref": "call-exec-1:0",
                "actor_id": "3101",
                "caller_trust_tier": "TRUST_OWNER_VOICE",
                "office_scope": "11",
                "title": "Zadání pro IT správu",
                "summary": "Prověřit záložní server.",
                "linked_issue_id": "POL-401",
            },
        )
        self.assertEqual(code_ep, 200)

        # Kancelář 11 (privilegovaná) vidí voice_call epizody
        code_q11, body_q11 = mem.handle_memory_request(
            backend,
            "/episodes/query",
            {"actor_id": "3101", "actor_office": "11", "source_type": "voice_call"},
        )
        self.assertEqual(code_q11, 200)
        self.assertEqual(len(body_q11["items"]), 1)

        # Kancelář 12 (neprivilegovaná) nesmí číst surové voice_call epizody -> 403
        code_q12, _ = mem.handle_memory_request(
            backend,
            "/episodes/query",
            {"actor_id": "3201", "actor_office": "12", "source_type": "voice_call"},
        )
        self.assertEqual(code_q12, 403)

    def test_owner_phone_and_executive_activity_fail_closed(self) -> None:
        owner_target = {
            "uid": "stat-uid-1",
            "extension": "1001",
            "number": "420777111222",
            "trunk": "odorik-1234",
            "channel": "PJSIP/420777111222@odorik-1234",
        }
        self.assertTrue(voice_hub.is_owner_phone("+420 777 111 222", owner_target=owner_target))
        self.assertTrue(voice_hub.is_owner_phone("1001", owner_target=owner_target))
        self.assertFalse(voice_hub.is_owner_phone("+420 777 999 888", owner_target=owner_target))
        self.assertFalse(voice_hub.is_owner_phone("", owner_target=owner_target))

        # Spoofed/neznámé číslo i nepovolený agent (3201) -> PermissionError (HTTP 403)
        with self.assertRaises(PermissionError):
            voice_hub.get_executive_activity(
                {"caller_phone": "+420 600 000 000", "agent_id": "3101"},
                owner_target=owner_target,
                enable_external=False,
            )
        with self.assertRaises(PermissionError):
            voice_hub.get_executive_activity(
                {"caller_phone": "+420777111222", "agent_id": "3201"},
                owner_target=owner_target,
                enable_external=False,
            )

        ok_res = voice_hub.get_executive_activity(
            {"caller_phone": "+420777111222", "agent_id": "3101"},
            owner_target=owner_target,
            enable_external=False,
        )
        self.assertTrue(ok_res["ok"])

        ctx_denied = voice_hub.get_caller_context(
            {"caller_phone": "+420600000000", "agent_id": "3101"},
            owner_target=owner_target,
            enable_external=False,
        )
        self.assertFalse(ctx_denied["executive_tools_enabled"])

        ctx_ok = voice_hub.get_caller_context(
            {"caller_phone": "+420777111222", "agent_id": "3602"},
            owner_target=owner_target,
            enable_external=False,
        )
        self.assertTrue(ctx_ok["executive_tools_enabled"])

    def test_voice_case_single_source_of_truth_and_no_duplicate_issue(self) -> None:
        owner_target = {
            "uid": "stat-uid-1",
            "extension": "1001",
            "number": "420777111222",
            "trunk": "odorik-1234",
            "channel": "PJSIP/420777111222@odorik-1234",
        }
        sql_calls: list[tuple[str, str]] = []
        comments: list[tuple[str, str]] = []
        created_issues: list[dict[str, str]] = []

        def fake_psql_exec(db: str, sql: str, *, postgres_ct: str = "postgres-test") -> str:
            sql_calls.append((db, sql))
            return "POL-901"

        def fake_create_issue(**kwargs) -> str:
            created_issues.append(kwargs)
            return "POL-901"

        with (
            mock.patch.object(voice_hub, "_psql_exec", side_effect=fake_psql_exec),
            mock.patch.object(voice_hub, "_lookup_existing_call_owner", return_value=None),
            mock.patch.object(voice_hub, "create_paperclip_issue_for_call", side_effect=fake_create_issue),
            mock.patch.object(voice_hub, "_upsert_paperclip_comment", side_effect=lambda i, b, **kw: comments.append((i, b)) or True),
            mock.patch.object(voice_hub, "notify_zulip_via_brana", return_value={"ok": True}),
            mock.patch.object(voice_hub, "_sync_voice_episode", return_value={"ok": True}),
            mock.patch.object(voice_hub, "_send_telegram_voice_brief", return_value={"ok": True}),
        ):
            # Explicitní target_agent_id=3703 má přednost před keyword regexem ("faktura")
            vc_res = voice_hub.create_or_update_voice_case(
                {
                    "title": "Faktura a síťové úložiště na pobočce",
                    "summary": "Michal Vlček prověří disk na serveru a stav síťové faktury.",
                    "target_agent_id": "3703",
                    "call_id": "00003101-0000-4000-8000-112233445566",
                    "caller_phone": "+420777111222",
                    "caller_name": "Václav Šercl",
                    "agent_id": "3101",
                    "request_callback": True,
                    "preferred_time": "po vyřízení",
                },
                owner_target=owner_target,
            )
            self.assertEqual(vc_res["assigned_owner_id"], "3703")
            self.assertEqual(vc_res["paperclip_issue_id"], "POL-901")
            self.assertEqual(vc_res["caller_trust_tier"], "TRUST_OWNER_VOICE")
            self.assertIsNotNone(vc_res["callback_hex12"])
            self.assertEqual(len(created_issues), 1)

            # Ukončení hovoru NESMÍ vytvořit druhý tiket ani změnit řešitele 3703
            post_res = voice_hub.record_post_call_task(
                {
                    "call_id": "00003101-0000-4000-8000-112233445566",
                    "transfer_hop": 0,
                    "caller_phone": "+420777111222",
                    "caller_name": "Václav Šercl",
                    "agent_id": "3101",
                    "duration_s": 35.0,
                    "caller_transcript": "Podívej se prosím na fakturu pro síť.",
                    "ai_transcript": "Předal jsem Michalovi Vlčkovi.",
                    "active_voice_case": {
                        "assigned_owner_id": vc_res["assigned_owner_id"],
                        "target_stream": vc_res["target_stream"],
                        "paperclip_issue_id": vc_res["paperclip_issue_id"],
                    },
                },
                owner_target=owner_target,
            )
            self.assertEqual(len(created_issues), 1)
            self.assertEqual(post_res["paperclip_issue_id"], "POL-901")
            self.assertEqual(post_res["classification"]["recommended_owner"], "3703")
            self.assertEqual(len(comments), 1)
            self.assertEqual(comments[0][0], "POL-901")

    def test_quiet_hours_decoupled_callback_and_dispatcher(self) -> None:
        self.assertTrue(voice_hub.is_quiet_hours(datetime(2026, 12, 21, 22, 15, tzinfo=voice_hub.PRAGUE_TZ)))
        self.assertTrue(voice_hub.is_quiet_hours(datetime(2026, 12, 21, 7, 59, tzinfo=voice_hub.PRAGUE_TZ)))
        self.assertFalse(voice_hub.is_quiet_hours(datetime(2026, 12, 21, 8, 0, tzinfo=voice_hub.PRAGUE_TZ)))
        self.assertFalse(voice_hub.is_quiet_hours(datetime(2026, 12, 21, 14, 30, tzinfo=voice_hub.PRAGUE_TZ)))

        owner_target = {
            "uid": "stat-uid-1",
            "extension": "1001",
            "number": "420777111222",
            "trunk": "odorik-1234",
            "channel": "PJSIP/420777111222@odorik-1234",
        }
        submitted: list[str] = []
        with mock.patch.object(voice_hub, "_submit_call", side_effect=lambda ct, body: submitted.append(body)):
            res = voice_hub.originate_agent_callback_call(
                callback_hex12="abcdef012345",
                agent_id="3101",
                owner_target=owner_target,
            )
        self.assertEqual(res["callback_uuid"], "00003101-0000-4000-8005-abcdef012345")
        self.assertEqual(len(submitted), 1)
        self.assertIn("Context: polarita-agent-callback", submitted[0])
        self.assertIn("PJSIP/420777111222@odorik-1234", submitted[0])

        with self.assertRaises(ValueError):
            voice_hub.originate_agent_callback_call(
                callback_hex12="invalid",
                agent_id="3101",
                owner_target=owner_target,
            )

        quiet_dt = datetime(2026, 12, 21, 22, 30, tzinfo=voice_hub.PRAGUE_TZ)
        updates: list[str] = []
        tg_msgs: list[tuple[str, str]] = []

        def fake_ro(db: str, sql: str, **kw) -> str:
            if "FROM polarita_vlna34.voice_callbacks" in sql and "READY_TO_DIAL" in sql:
                payload = json.dumps(
                    [
                        {
                            "callback_hex12": "abcdef012345",
                            "paperclip_issue_id": "POL-901",
                            "target_agent_id": "3101",
                            "target_agent_name": "Marek Kovář",
                            "caller_trust_tier": "TRUST_OWNER_VOICE",
                            "topic": "Ranní revize rozpočtu",
                            "priority": "P2",
                            "result_summary": "Rozpočet připraven.",
                            "attempts": 0,
                            "max_attempts": 2,
                        }
                    ]
                )
                return f"BEGIN\n{payload}\nCOMMIT"
            return "BEGIN\n[]\nCOMMIT"

        # Ověří, že fetch_callback_context a _psql_query_json správně rozbalí víceřádkový JSON mezi BEGIN/COMMIT
        with mock.patch.object(voice_hub, "_psql_exec_ro", return_value="BEGIN\n[]\nCOMMIT"):
            self.assertIsNone(voice_hub.fetch_callback_context("000000000000"))
        with mock.patch.object(
            voice_hub,
            "_psql_exec_ro",
            return_value='BEGIN\n[{"identifier": "POL-1"},\n {"identifier": "POL-2"}]\nCOMMIT',
        ):
            self.assertEqual(len(voice_hub._psql_query_json("db_paperclip", "SELECT 1")), 2)

        dispatcher = voice_hub.CallbackDispatcher(owner_target_fn=lambda: owner_target, channels_fn=lambda: "")
        with (
            mock.patch.object(voice_hub, "_psql_exec_ro", side_effect=fake_ro),
            mock.patch.object(voice_hub, "_psql_exec", side_effect=lambda db, s, **kw: updates.append(s) or ""),
            mock.patch.object(voice_hub, "_send_telegram_voice_brief", side_effect=lambda h, d, **kw: tg_msgs.append((h, d)) or {"ok": True}),
        ):
            d_res = dispatcher.run_once(now=quiet_dt)
        self.assertEqual(d_res["action"], "quiet_deferred")
        self.assertEqual(len(tg_msgs), 1)

    def test_voice_agent_tool_declarations_and_security_boundaries(self) -> None:
        default_decls = voice_agent.build_live_tool_declarations(include_owner_screen=True)
        default_names = {d["name"] for d in default_decls[0]["functionDeclarations"]}
        self.assertNotIn("get_recent_executive_activity", default_names)
        self.assertNotIn("create_or_update_voice_case", default_names)

        exec_decls = voice_agent.build_live_tool_declarations(include_owner_screen=True, include_executive_tools=True)
        exec_names = {d["name"] for d in exec_decls[0]["functionDeclarations"]}
        self.assertIn("get_recent_executive_activity", exec_names)
        self.assertIn("create_or_update_voice_case", exec_names)

    def test_fect3d_hovory_telegram_and_e2big_fixes(self) -> None:
        fect3d = _load_hyphen_module("polarita_fect3d_daemon", "polarita-fect3d-daemon.py")
        mapped = fect3d._map_to_airgap_path(
            Path("/srv/polarita/data/voice-spool/.quarantine/2026/12/21/hovor.in.wav")
        )
        self.assertEqual(str(mapped), "/var/spool/voice-in/.quarantine/2026/12/21/hovor.in.wav")

        self.assertFalse(portal._user_can_access_hovory({}))
        self.assertFalse(portal._user_can_access_hovory({"uid": "u1", "groups": []}))
        self.assertFalse(portal._user_can_access_hovory({"uid": "u1", "employment_type": "EMP", "groups": ["/kancelare/12-marketing"]}))
        self.assertTrue(portal._user_can_access_hovory({"uid": "u1", "groups": ["/kancelare/11-vedeni"]}))
        self.assertTrue(portal._user_can_access_hovory({"uid": "u2", "office": "16"}))

        self.assertIn(("INFO", "VOICE_BRIEF"), telegram_odesli.ALLOWED_PAIRS)

        e2big = _load_hyphen_module("oprav_paperclip_gemini_e2big", "oprav-paperclip-gemini-e2big.py")
        sample_js = (
            "        const buildPrompt = (resumedSession) => {\n"
            + e2big.OLD_PROMPT_BLOCK
            + "\n"
            + e2big.OLD_BUILD_ARGS_CALL
            + "\n        };\n"
        )
        patched_once = e2big.patch_execute_js(sample_js)
        self.assertIn(e2big.MARKER, patched_once)
        self.assertIn("clampUtf8Arg", patched_once)
        self.assertEqual(e2big.patch_execute_js(patched_once), patched_once)

    def test_brana_mcp_memory_tool_and_paperclip_wakeup(self) -> None:
        brana_mcp = _load_hyphen_module("polarita_brana_mcp", "polarita-brana-mcp.py")
        all_actions = ["recent_episodes", "search_episodes", "search_facts", "record_fact"]

        tools_rw = brana_mcp.build_tools_for_agent(
            True,
            None,
            "3101",
            brana_caller=lambda req: {"ok": True, "read_only": False, "apps": {"memory": all_actions}},
        )
        self.assertEqual(len(tools_rw), 1)
        mem_rw = tools_rw[0]
        self.assertEqual(mem_rw["name"], "memory")
        self.assertEqual(mem_rw["inputSchema"]["properties"]["action"]["enum"], all_actions)
        self.assertIn("subject", mem_rw["inputSchema"]["properties"])

        # Read-only agent nesmí dostat zápisovou akci ani zápisové parametry
        tools_ro = brana_mcp.build_tools_for_agent(
            True,
            None,
            "3601",
            brana_caller=lambda req: {
                "ok": True,
                "read_only": True,
                "apps": {"memory": ["recent_episodes", "search_episodes", "search_facts"]},
            },
        )
        self.assertEqual(len(tools_ro), 1)
        mem_ro = tools_ro[0]
        self.assertNotIn("record_fact", mem_ro["inputSchema"]["properties"]["action"]["enum"])
        for forbidden_prop in ("subject", "predicate", "object_value"):
            self.assertNotIn(forbidden_prop, mem_ro["inputSchema"]["properties"])

        # create_paperclip_issue_for_call: HTTP API cesta vs. SQL fallback s agent_wakeup_requests
        fake_proc = mock.Mock(returncode=0, stdout=json.dumps({"identifier": "POL-999"}).encode("utf-8"))
        with (
            mock.patch.object(
                voice_hub,
                "_psql_query_json",
                return_value=[{"agent_uuid": "11111111-1111-1111-1111-111111111111", "session_token": "tok-test"}],
            ),
            mock.patch.object(voice_hub.subprocess, "run", return_value=fake_proc) as run_mock,
        ):
            ident_http = voice_hub.create_paperclip_issue_for_call(
                title="Test HTTP Wakeup",
                description="Zadání přes živé API.",
                owner_agent_id="3703",
                priority="P2",
                use_http_api=True,
            )
        self.assertEqual(ident_http, "POL-999")
        self.assertTrue(run_mock.called)

        captured_sql: list[str] = []
        with mock.patch.object(voice_hub, "_psql_exec", side_effect=lambda db, sql, **kw: captured_sql.append(sql) or "POL-1000"):
            ident_sql = voice_hub.create_paperclip_issue_for_call(
                title="Test SQL Fallback",
                description="Záložní cesta.",
                owner_agent_id="3703",
                priority="P1",
                use_http_api=False,
            )
        self.assertEqual(ident_sql, "POL-1000")
        self.assertEqual(len(captured_sql), 1)
        self.assertIn("UPDATE companies", captured_sql[0])
        self.assertIn("issue_counter", captured_sql[0])
        self.assertIn("INSERT INTO agent_wakeup_requests", captured_sql[0])
        self.assertIn("'issue_assigned'", captured_sql[0])

    def test_openbao_sprava_policy_merge_preserves_existing_roles(self) -> None:
        reg = _load_hyphen_module("zaregistruj_memory_openbao", "zaregistruj-memory-openbao.py")
        existing = (
            'path "auth/token/revoke-self" { capabilities = ["update"] }\n'
            'path "auth/approle/role/web-hlas-hq/role-id" { capabilities = ["read"] }\n'
            'path "test/data/dohled/telegram" { capabilities = ["read"] }\n'
        )
        merged = reg.merge_sprava_policy(existing)
        self.assertIn('path "auth/approle/role/web-hlas-hq/role-id"', merged)
        self.assertIn('path "test/data/dohled/telegram"', merged)
        self.assertIn('path "auth/approle/role/memory-svc/role-id"', merged)
        self.assertIn('path "test/data/memory/*"', merged)
        # Idempotence: opakované sloučení nesmí řádky zdvojit
        self.assertEqual(reg.merge_sprava_policy(merged), merged)
        # Fail-closed na neplatnou/prázdnou politiku
        with self.assertRaises(RuntimeError):
            reg.merge_sprava_policy("")


if __name__ == "__main__":
    unittest.main()
