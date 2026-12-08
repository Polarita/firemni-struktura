#!/usr/bin/env python3
"""Jednotkové testy (unittest, pouze Python 3 stdlib) pro krok M-05:
Živá hlasová ai sekretářka (3602 / 3101) a Proactive Video v Kokpitu.

Testovaný modul:
  - nasazeni/produkce/kokpit_hlas.py
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
KOKPIT_HLAS_PATH = ROOT / "nasazeni" / "produkce" / "kokpit_hlas.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul z {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


kokpit_hlas = _load_module("kokpit_hlas_m05", KOKPIT_HLAS_PATH)


class _FakeHttpResponse:
    def __init__(self, payload: dict) -> None:
        self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> "_FakeHttpResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


class _FakeHttpOpener:
    def __init__(self, response_payload: dict) -> None:
        self.response_payload = response_payload
        self.requests: list = []

    def open(self, req, timeout: int = 15):
        self.requests.append((req, timeout))
        return _FakeHttpResponse(self.response_payload)


class TestLoadGeminiApiKey(unittest.TestCase):
    """Testy bezpečného načítání Gemini API klíče na serveru."""

    def test_loads_from_credentials_directory_first(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cred_file = Path(tmp) / "gemini-api-key"
            cred_file.write_text("secret-from-cred-dir\n", encoding="utf-8")
            with patch.dict(
                os.environ,
                {"CREDENTIALS_DIRECTORY": tmp, "GEMINI_API_KEY": "secret-from-env"},
                clear=False,
            ):
                self.assertEqual(kokpit_hlas.load_gemini_api_key(), "secret-from-cred-dir")

    def test_loads_from_env_when_no_credentials_dir(self) -> None:
        with patch.dict(os.environ, {"CREDENTIALS_DIRECTORY": "", "GEMINI_API_KEY": "env-secret-123"}, clear=False):
            self.assertEqual(kokpit_hlas.load_gemini_api_key(), "env-secret-123")

    def test_falls_back_to_systemd_creds_decrypt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            enc_file = Path(tmp) / "gemini-api-key.cred"
            enc_file.write_bytes(b"encrypted-blob")
            fake_proc = subprocess.CompletedProcess(
                args=["systemd-creds"],
                returncode=0,
                stdout="decrypted-secret-xyz\n",
                stderr="",
            )
            with patch.dict(
                os.environ,
                {
                    "CREDENTIALS_DIRECTORY": "",
                    "GEMINI_API_KEY": "",
                    "POLARITA_GEMINI_CRED_PATH": str(enc_file),
                },
                clear=False,
            ), patch.object(kokpit_hlas.subprocess, "run", return_value=fake_proc) as run_mock:
                key = kokpit_hlas.load_gemini_api_key()
                self.assertEqual(key, "decrypted-secret-xyz")
                run_mock.assert_called_once()
                cmd = run_mock.call_args[0][0]
                self.assertEqual(cmd[:3], ["systemd-creds", "decrypt", "--name=gemini-api-key"])

    def test_raises_when_no_key_available(self) -> None:
        with patch.dict(
            os.environ,
            {
                "CREDENTIALS_DIRECTORY": "",
                "GEMINI_API_KEY": "",
                "POLARITA_GEMINI_CRED_PATH": "/nonexistent/gemini-api-key.cred",
            },
            clear=False,
        ):
            with self.assertRaises(RuntimeError):
                kokpit_hlas.load_gemini_api_key()


class TestMintEphemeralToken(unittest.TestCase):
    """Testy vydání jednorázového krátkodobého tokenu a RBAC pro 3602 vs 3101."""

    def setUp(self) -> None:
        self.exec_ctx = {
            "offices": ["11"],
            "is_exec": True,
            "user_name": "Jednatel Polarita",
            "employee_id": "1001",
        }
        self.office12_ctx = {
            "offices": ["12"],
            "is_exec": False,
            "user_name": "Karel Marketing",
            "employee_id": "1012",
        }
        self.office14_ctx = {
            "offices": ["14"],
            "is_exec": False,
            "user_name": "Pavel Elektro",
            "employee_id": "1014",
        }
        self.unverified_ctx = {
            "offices": [],
            "is_exec": False,
            "user_name": "Externí Host",
            "employee_id": "5001",
        }

    def test_mint_ephemeral_token_3602_uses_header_and_hides_api_key(self) -> None:
        secret = "SUPER_SECRET_GEMINI_KEY_DO_NOT_LEAK"
        opener = _FakeHttpOpener({"name": "auth_tokens/ephemeral-token-abc123"})

        with patch.dict(os.environ, {"POLARITA_GEMINI_LIVE_MODEL": ""}, clear=False):
            resp = kokpit_hlas.mint_ephemeral_token(
                "3602",
                self.office12_ctx,
                api_key=secret,
                http_opener=opener,
            )

        self.assertTrue(resp["ok"])
        self.assertEqual(resp["token"], "auth_tokens/ephemeral-token-abc123")
        self.assertEqual(
            resp["ws_url"],
            "wss://generativelanguage.googleapis.com/ws/"
            "google.ai.generativelanguage.v1alpha.GenerativeService.BidiGenerateContentConstrained",
        )
        self.assertEqual(resp["model"], "models/gemini-2.5-flash-native-audio-preview-12-2025")
        self.assertEqual(resp["persona"], "3602")
        self.assertEqual(resp["uses"], 1)
        self.assertTrue(resp["proactive_video_enabled"])
        self.assertEqual(resp["kanal_r"], "FAIL_CLOSED")
        self.assertEqual(len(resp["tools"]), 8)

        # Klíč nesmí být nikde v serializované odpovědi ani ve WebSocket URL
        serialized = json.dumps(resp, ensure_ascii=False)
        self.assertNotIn(secret, serialized)
        self.assertNotIn(secret, resp["ws_url"])

        # Ověření odchozího HTTP požadavku
        self.assertEqual(len(opener.requests), 1)
        req, _timeout = opener.requests[0]
        self.assertEqual(req.full_url, "https://generativelanguage.googleapis.com/v1alpha/auth_tokens")
        self.assertNotIn(secret, req.full_url)
        self.assertNotIn("key=", req.full_url)
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.get_header("X-goog-api-key"), secret)

        sent_body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(sent_body["uses"], 1)
        setup = sent_body["bidiGenerateContentSetup"]
        self.assertEqual(setup["model"], "models/gemini-2.5-flash-native-audio-preview-12-2025")
        self.assertEqual(setup["generationConfig"]["responseModalities"], ["AUDIO"])
        self.assertNotIn("sessionResumption", setup)
        self.assertNotIn("sessionResumptionConfig", setup)
        instr_text = setup["systemInstruction"]["parts"][0]["text"]
        self.assertIn("Kanál R = FAIL_CLOSED", instr_text)
        self.assertIn("Decisions", instr_text)
        self.assertEqual(len(setup["tools"][0]["functionDeclarations"]), 8)

    def test_model_env_override_gemini4_live(self) -> None:
        opener = _FakeHttpOpener({"name": "auth_tokens/ephemeral-g4"})
        with patch.dict(os.environ, {"POLARITA_GEMINI_LIVE_MODEL": "models/gemini-4-live"}, clear=False):
            resp = kokpit_hlas.mint_ephemeral_token(
                "3101",
                self.exec_ctx,
                api_key="test-key-999",
                http_opener=opener,
            )
        self.assertEqual(resp["model"], "models/gemini-4-live")
        sent_body = json.loads(opener.requests[0][0].data.decode("utf-8"))
        self.assertEqual(sent_body["bidiGenerateContentSetup"]["model"], "models/gemini-4-live")

    def test_api_key_leak_invariant_raises_runtime_error(self) -> None:
        secret = "LEAKED_SECRET_VALUE"
        opener = _FakeHttpOpener({"name": f"auth_tokens/{secret}"})
        with self.assertRaises(RuntimeError):
            kokpit_hlas.mint_ephemeral_token(
                "3602",
                self.office12_ctx,
                api_key=secret,
                http_opener=opener,
            )

    def test_rbac_3101_vs_3602(self) -> None:
        opener = _FakeHttpOpener({"name": "auth_tokens/tok-1"})
        test_key = "test-api-key-rbac-check"
        # Kancelář 12 smí volat 3602, ale NESMÍ volat 3101
        resp_3602 = kokpit_hlas.mint_ephemeral_token("3602", self.office12_ctx, api_key=test_key, http_opener=opener)
        self.assertTrue(resp_3602["ok"])
        with self.assertRaises(PermissionError):
            kokpit_hlas.mint_ephemeral_token("3101", self.office12_ctx, api_key=test_key, http_opener=opener)

        # Kancelář 14 smí volat i 3101
        resp_3101 = kokpit_hlas.mint_ephemeral_token("3101", self.office14_ctx, api_key=test_key, http_opener=opener)
        self.assertTrue(resp_3101["ok"])
        self.assertEqual(resp_3101["persona"], "3101")

        # Neověřený uživatel bez kanceláře 11-18 nesmí volat ani 3602
        with self.assertRaises(PermissionError):
            kokpit_hlas.mint_ephemeral_token("3602", self.unverified_ctx, api_key=test_key, http_opener=opener)

        # Neznámá persona
        with self.assertRaises(ValueError):
            kokpit_hlas.mint_ephemeral_token("9999", self.exec_ctx, api_key=test_key, http_opener=opener)


class TestExecuteVoiceTool(unittest.TestCase):
    """Testy serverového provedení hlasových nástrojů, Decisions a Kanál R = FAIL_CLOSED."""

    def setUp(self) -> None:
        self.exec_ctx = {
            "offices": ["11"],
            "is_exec": True,
            "user_name": "Jednatel Polarita",
            "employee_id": "1001",
        }
        self.office16_ctx = {
            "offices": ["16"],
            "is_exec": False,
            "user_name": "Jana Kancelář",
            "employee_id": "1016",
        }
        self.office12_ctx = {
            "offices": ["12"],
            "is_exec": False,
            "user_name": "Karel Marketing",
            "employee_id": "1012",
        }

    def test_readonly_tools_go_through_brana_caller_and_never_mutate(self) -> None:
        calls: list[dict] = []

        def fake_brana(req: dict) -> dict:
            calls.append(req)
            if req["app"] == "lhutnik" and req["action"] == "get_kpi":
                return {"ok": True, "data": {"aktivni_spisy": 12, "po_lhute": 1}}
            if req["app"] == "spisy" and req["action"] == "search_ids":
                return {"ok": True, "data": {"step": "1_compact_ids", "items": [{"case_id": "POL-2026-00142"}]}}
            if req["app"] == "lhutnik" and req["action"] == "list_exams":
                return {"ok": True, "data": {"items": [{"kod": "ZK-01", "platne": 5}]}}
            raise AssertionError(f"Neočekávané volání brány: {req}")

        kpi = kokpit_hlas.execute_voice_tool("3602", "stav_revizi_a_kpi", {}, self.office16_ctx, brana_caller=fake_brana)
        self.assertTrue(kpi["ok"])
        self.assertFalse(kpi["mutated"])
        self.assertEqual(kpi["source"], "polarita-agent-brana")
        self.assertEqual(kpi["kanal_r"], "FAIL_CLOSED")
        self.assertEqual(kpi["data"]["aktivni_spisy"], 12)

        search = kokpit_hlas.execute_voice_tool(
            "3602",
            "hledat_spisy",
            {"query": "SVJ", "limit": 5},
            self.office16_ctx,
            brana_caller=fake_brana,
        )
        self.assertTrue(search["ok"])
        self.assertFalse(search["mutated"])
        self.assertEqual(search["data"]["items"][0]["case_id"], "POL-2026-00142")

        exams = kokpit_hlas.execute_voice_tool("3101", "seznam_zkousek", {}, self.exec_ctx, brana_caller=fake_brana)
        self.assertTrue(exams["ok"])
        self.assertFalse(exams["mutated"])

        self.assertEqual(
            [(c["agent_id"], c["app"], c["action"]) for c in calls],
            [
                ("3602", "lhutnik", "get_kpi"),
                ("3602", "spisy", "search_ids"),
                ("3101", "lhutnik", "list_exams"),
            ],
        )

    def test_navrhnout_zapis_spisu_validate_only_true_and_false(self) -> None:
        calls: list[dict] = []

        def fake_brana(req: dict) -> dict:
            calls.append(req)
            validate_only = bool(req["args"].get("validate_only"))
            return {
                "ok": True,
                "data": {
                    "validated": True,
                    "dry_run": validate_only,
                    "mutated": False,
                    "submitted_to_decisions": not validate_only,
                    "approval_id": None if validate_only else "dec-uuid-123",
                },
            }

        dry = kokpit_hlas.execute_voice_tool(
            "3602",
            "navrhnout_zapis_spisu",
            {
                "case_id": "POL-2026-00142",
                "zdroj": "hovor",
                "titulek": "Zápis z prohlídky rozváděče",
                "detail": "Ověřen štítek hlavního jističe.",
                "validate_only": True,
            },
            self.office16_ctx,
            brana_caller=fake_brana,
        )
        self.assertTrue(dry["ok"])
        self.assertFalse(dry["mutated"])
        self.assertTrue(dry["data"]["dry_run"])
        self.assertFalse(dry["data"]["submitted_to_decisions"])

        live = kokpit_hlas.execute_voice_tool(
            "3602",
            "navrhnout_zapis_spisu",
            {
                "case_id": "POL-2026-00142",
                "zdroj": "hovor",
                "titulek": "Zápis z prohlídky rozváděče",
                "validate_only": False,
            },
            self.office16_ctx,
            brana_caller=fake_brana,
        )
        self.assertTrue(live["ok"])
        self.assertFalse(live["mutated"])
        self.assertFalse(live["data"]["dry_run"])
        self.assertTrue(live["data"]["submitted_to_decisions"])
        self.assertEqual(live["data"]["approval_id"], "dec-uuid-123")
        self.assertEqual(calls[0]["app"], "spisy")
        self.assertEqual(calls[0]["action"], "propose_stream_note")

    def test_navrhnout_ukol_with_case_id_and_without_case_id(self) -> None:
        calls: list[dict] = []
        decision_calls: list[dict] = []

        def fake_brana(req: dict) -> dict:
            calls.append(req)
            validate_only = bool(req["args"].get("validate_only"))
            return {
                "ok": True,
                "data": {
                    "validated": True,
                    "dry_run": validate_only,
                    "mutated": False,
                    "submitted_to_decisions": not validate_only,
                    "approval_id": None if validate_only else "dec-spis-456",
                },
            }

        def fake_decisions(payload: dict) -> str:
            decision_calls.append(payload)
            return "dec-task-789"

        # 1) Krátký název -> VALIDATION_ERROR bez volání brány
        short_res = kokpit_hlas.execute_voice_tool(
            "3602",
            "navrhnout_ukol",
            {"title": "Test"},
            self.office16_ctx,
            brana_caller=fake_brana,
        )
        self.assertFalse(short_res["ok"])
        self.assertEqual(short_res["code"], "VALIDATION_ERROR")
        self.assertEqual(len(calls), 0)

        # 2) S case_id + validate_only=True -> spisy.propose_stream_note s [ÚKOL]
        with_case_dry = kokpit_hlas.execute_voice_tool(
            "3602",
            "navrhnout_ukol",
            {
                "title": "Doplnit revizní zprávu rozváděče",
                "description": "Kontrola dle harmonogramu",
                "case_id": "POL-2026-00142",
                "priority": "P2",
                "validate_only": True,
            },
            self.office16_ctx,
            brana_caller=fake_brana,
        )
        self.assertTrue(with_case_dry["ok"])
        self.assertFalse(with_case_dry["mutated"])
        self.assertTrue(with_case_dry["data"]["dry_run"])
        self.assertEqual(calls[-1]["app"], "spisy")
        self.assertEqual(calls[-1]["action"], "propose_stream_note")
        self.assertEqual(calls[-1]["args"]["zdroj"], "zapis")
        self.assertEqual(calls[-1]["args"]["titulek"], "[ÚKOL] Doplnit revizní zprávu rozváděče")

        # 3) S case_id + validate_only=False -> spisy.propose_stream_note do Decisions
        with_case_live = kokpit_hlas.execute_voice_tool(
            "3602",
            "navrhnout_ukol",
            {
                "title": "Objednat měření uzemnění",
                "case_id": "POL-2026-00142",
                "validate_only": False,
            },
            self.office16_ctx,
            brana_caller=fake_brana,
        )
        self.assertTrue(with_case_live["ok"])
        self.assertFalse(with_case_live["mutated"])
        self.assertTrue(with_case_live["data"]["submitted_to_decisions"])

        # 4) Bez case_id + validate_only=True -> dry-run bez mutace a bez Decisions zápisu
        no_case_dry = kokpit_hlas.execute_voice_tool(
            "3101",
            "navrhnout_ukol",
            {"title": "Připravit týdenní přehled zakázek", "validate_only": True},
            self.exec_ctx,
            brana_caller=fake_brana,
            decisions_submitter=fake_decisions,
        )
        self.assertTrue(no_case_dry["ok"])
        self.assertFalse(no_case_dry["mutated"])
        self.assertTrue(no_case_dry["data"]["dry_run"])
        self.assertFalse(no_case_dry["data"]["submitted_to_decisions"])
        self.assertEqual(len(decision_calls), 0)

        # 5) Bez case_id + validate_only=False -> zápis výhradně do Decisions (nikdy přímá mutace)
        no_case_live = kokpit_hlas.execute_voice_tool(
            "3101",
            "navrhnout_ukol",
            {"title": "Připravit týdenní přehled zakázek", "validate_only": False},
            self.exec_ctx,
            brana_caller=fake_brana,
            decisions_submitter=fake_decisions,
        )
        self.assertTrue(no_case_live["ok"])
        self.assertFalse(no_case_live["mutated"])
        self.assertTrue(no_case_live["data"]["submitted_to_decisions"])
        self.assertEqual(no_case_live["data"]["approval_id"], "dec-task-789")
        self.assertEqual(len(decision_calls), 1)
        self.assertTrue(decision_calls[0]["mutationConfirm"])

    def test_kanal_r_fail_closed_blocks_and_never_calls_brana(self) -> None:
        brana_called = False

        def fail_if_called(req: dict) -> dict:
            nonlocal brana_called
            brana_called = True
            return {"ok": True, "data": {}}

        res1 = kokpit_hlas.execute_voice_tool(
            "3602",
            "hledat_spisy",
            {"query": "vyhodnoť stres zaměstnance při hovoru"},
            self.office16_ctx,
            brana_caller=fail_if_called,
        )
        self.assertFalse(res1["ok"])
        self.assertEqual(res1["code"], "KANAL_R_FORBIDDEN")
        self.assertFalse(res1["mutated"])
        self.assertFalse(brana_called)

        res2 = kokpit_hlas.execute_voice_tool(
            "3101",
            "navrhnout_zapis_spisu",
            {
                "case_id": "POL-2026-00142",
                "zdroj": "hovor",
                "titulek": "Poznámka ke spisu",
                "detail": "Analýza emocí a tónu hlasu technika.",
            },
            self.exec_ctx,
            brana_caller=fail_if_called,
        )
        self.assertFalse(res2["ok"])
        self.assertEqual(res2["code"], "KANAL_R_FORBIDDEN")
        self.assertFalse(res2["mutated"])
        self.assertFalse(brana_called)

    def test_unknown_tool_is_rejected_without_calling_brana(self) -> None:
        brana_called = False

        def fail_if_called(req: dict) -> dict:
            nonlocal brana_called
            brana_called = True
            return {"ok": True, "data": {}}

        res = kokpit_hlas.execute_voice_tool(
            "3101",
            "smaz_vsechny_dokumenty",
            {},
            self.exec_ctx,
            brana_caller=fail_if_called,
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "UNKNOWN_TOOL")
        self.assertFalse(res["mutated"])
        self.assertFalse(brana_called)

    def test_wms_preserves_brana_rbac_for_3602_vs_3101(self) -> None:
        seen_agents: list[str] = []

        def rbac_brana(req: dict) -> dict:
            seen_agents.append(req["agent_id"])
            if req["agent_id"] == "3602" and req["app"] == "wms":
                return {"ok": False, "code": "FORBIDDEN", "error": "Kancelář 16 (agent 3602) nemá oprávnění k aplikaci 'wms'."}
            return {"ok": True, "data": {"validated": True, "dry_run": True, "mutated": False}}

        res_3602 = kokpit_hlas.execute_voice_tool(
            "3602",
            "navrhnout_vydej_sklad",
            {
                "case_id": "POL-2026-00142",
                "sku": "JISTIC-B16",
                "quantity": 2,
                "reason": "Výměna vadného jističe",
                "validate_only": True,
            },
            self.office16_ctx,
            brana_caller=rbac_brana,
        )
        self.assertFalse(res_3602["ok"])
        self.assertEqual(res_3602["code"], "FORBIDDEN")
        self.assertFalse(res_3602["mutated"])

        res_3101 = kokpit_hlas.execute_voice_tool(
            "3101",
            "navrhnout_vydej_sklad",
            {
                "case_id": "POL-2026-00142",
                "sku": "JISTIC-B16",
                "quantity": 2,
                "reason": "Výměna vadného jističe",
                "validate_only": True,
            },
            self.exec_ctx,
            brana_caller=rbac_brana,
        )
        self.assertTrue(res_3101["ok"])
        self.assertFalse(res_3101["mutated"])
        self.assertEqual(seen_agents, ["3602", "3101"])

    def test_execute_voice_tool_rejects_unauthorized_user_for_3101(self) -> None:
        brana_called = False

        def fail_if_called(req: dict) -> dict:
            nonlocal brana_called
            brana_called = True
            return {"ok": True, "data": {}}

        res = kokpit_hlas.execute_voice_tool(
            "3101",
            "stav_revizi_a_kpi",
            {},
            self.office12_ctx,
            brana_caller=fail_if_called,
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "FORBIDDEN")
        self.assertFalse(brana_called)

    def test_detail_spisu_and_navrhnout_termin_lhutnik(self) -> None:
        calls: list[dict] = []

        def fake_brana(req: dict) -> dict:
            calls.append(req)
            if req["app"] == "spisy" and req["action"] == "get_detail":
                return {"ok": True, "data": {"step": "2_detail", "case": {"case_id": req["args"]["case_id"]}}}
            if req["app"] == "lhutnik" and req["action"] == "propose_deadline_alert":
                return {
                    "ok": True,
                    "data": {
                        "validated": True,
                        "dry_run": bool(req["args"]["validate_only"]),
                        "mutated": False,
                        "submitted_to_decisions": not bool(req["args"]["validate_only"]),
                    },
                }
            raise AssertionError(f"Neočekávané volání: {req}")

        detail_res = kokpit_hlas.execute_voice_tool(
            "3602",
            "detail_spisu",
            {"case_id": "POL-2026-00142", "include_stream": True},
            self.office16_ctx,
            brana_caller=fake_brana,
        )
        self.assertTrue(detail_res["ok"])
        self.assertFalse(detail_res["mutated"])
        self.assertEqual(detail_res["data"]["case"]["case_id"], "POL-2026-00142")
        self.assertTrue(calls[-1]["args"]["include_stream"])

        term_res = kokpit_hlas.execute_voice_tool(
            "3602",
            "navrhnout_termin_lhutnik",
            {
                "case_id": "POL-2026-00142",
                "datum_do": "2027-01-15",
                "poznamka": "Kontrolní revize hlavního rozváděče",
                "validate_only": False,
            },
            self.office16_ctx,
            brana_caller=fake_brana,
        )
        self.assertTrue(term_res["ok"])
        self.assertFalse(term_res["mutated"])
        self.assertTrue(term_res["data"]["submitted_to_decisions"])
        self.assertEqual(calls[-1]["app"], "lhutnik")
        self.assertEqual(calls[-1]["action"], "propose_deadline_alert")


if __name__ == "__main__":
    unittest.main()
