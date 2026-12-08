#!/usr/bin/env python3
"""Jednotkové testy (unittest, stdlib) pro krok M-03 jednotné brány Polarita s.r.o.

Testované moduly:
  - nasazeni/produkce/polarita-agent-brana.py
  - nasazeni/produkce/polarita-brana-mcp.py
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
BRANA_PATH = ROOT / "nasazeni" / "produkce" / "polarita-agent-brana.py"
MCP_PATH = ROOT / "nasazeni" / "produkce" / "polarita-brana-mcp.py"

TEST_UUIDS = {
    "3201": "00000000-0000-4000-8000-000000003201",
    "3301": "00000000-0000-4000-8000-000000003301",
    "3401": "00000000-0000-4000-8000-000000003401",
    "3601": "00000000-0000-4000-8000-000000003601",
    "3701": "00000000-0000-4000-8000-000000003701",
}


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul z {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class BranaM03TestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp_dir = tempfile.TemporaryDirectory()
        cls._audit_file = Path(cls._tmp_dir.name) / "audit.jsonl"
        cls._prev_audit_env = os.environ.get("POLARITA_BRANA_AUDIT")
        os.environ["POLARITA_BRANA_AUDIT"] = str(cls._audit_file)

        cls.brana = _load_module("polarita_agent_brana_m03", BRANA_PATH)
        cls.mcp = _load_module("polarita_brana_mcp_m03", MCP_PATH)
        cls.brana.AUDIT_PATH = cls._audit_file

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._prev_audit_env is None:
            os.environ.pop("POLARITA_BRANA_AUDIT", None)
        else:
            os.environ["POLARITA_BRANA_AUDIT"] = cls._prev_audit_env
        cls._tmp_dir.cleanup()

    def setUp(self) -> None:
        self._audit_patch = patch.object(self.brana, "AUDIT_PATH", self._audit_file)
        self._audit_patch.start()
        self.engine = self.brana.BranaEngine(
            {
                "agents_by_uuid": {uid: pid for pid, uid in TEST_UUIDS.items()},
                "medusa_jwt": "test-medusa-secret-key-0123456789",
                "pg_ro_host": "127.0.0.1",
                "pg_ro_port": 5432,
                "pg_ro_db": "db_paperclip",
                "pg_ro_user": "brana_ro",
                "pg_ro_password": "test-ro-password",
                "zulip_bots": {
                    "3601": {"email": "bot3601@polarita.local", "api_key": "k3601"},
                    "3401": {"email": "bot3401@polarita.local", "api_key": "k3401"},
                },
            }
        )

    def tearDown(self) -> None:
        self._audit_patch.stop()


class TestReadOnlyAndConditionalRegistration(BranaM03TestBase):
    """1. Přísný Read-Only profil 3601 a podmíněná registrace nástrojů."""

    def test_3601_allowed_tools_map_contains_no_write_actions(self) -> None:
        tools_map = self.brana.allowed_tools_map("3601", "16")
        self.assertEqual(
            set(tools_map.keys()),
            {"zulip", "vikunja", "vault", "paperless", "chatwoot", "spisy", "lhutnik"},
        )
        for app, actions in tools_map.items():
            forbidden_writes = set(self.brana.APP_WRITE_ACTIONS.get(app, ()))
            self.assertTrue(
                forbidden_writes.isdisjoint(actions),
                f"Aplikace {app} pro 3601 nesmí obsahovat zápisové akce: {forbidden_writes & set(actions)}",
            )
            self.assertEqual(actions, list(self.brana.APP_READ_ACTIONS[app]))

    def test_3601_mcp_tools_strip_write_actions_and_write_params(self) -> None:
        tools = self.mcp.build_tools_for_agent(
            all_mode=True,
            single_app=None,
            aid="3601",
            brana_caller=self.engine.dispatch,
        )
        by_name = {t["name"]: t for t in tools}
        self.assertEqual(
            set(by_name.keys()),
            {"zulip", "vikunja", "vault", "paperless", "chatwoot", "spisy", "lhutnik"},
        )
        all_write_actions = set(self.mcp.WRITE_ACTION_NAMES)
        for app_actions in self.brana.APP_WRITE_ACTIONS.values():
            all_write_actions.update(app_actions)

        for name, tool in by_name.items():
            props = tool["inputSchema"]["properties"]
            enum_actions = props["action"]["enum"]
            self.assertTrue(
                all_write_actions.isdisjoint(enum_actions),
                f"Nástroj {name} pro 3601 obsahuje zakázané akce: {all_write_actions & set(enum_actions)}",
            )

        for ro_app in ("spisy", "lhutnik"):
            props = by_name[ro_app]["inputSchema"]["properties"]
            for write_param in (
                "validate_only",
                "reason",
                "klient_id",
                "objekt_id",
                "zarizeni_id",
                "zdroj",
                "titulek",
                "detail",
                "odkaz",
                "datum_do",
                "poznamka",
            ):
                self.assertNotIn(write_param, props, f"{ro_app} pro 3601 nesmí mít parametr {write_param}")

    def test_3601_direct_dispatch_write_actions_forbidden(self) -> None:
        res_spis = self.engine.dispatch(
            {
                "app": "spisy",
                "action": "propose_spis_vazba",
                "args": {
                    "case_id": "POL-2026-00001",
                    "klient_id": TEST_UUIDS["3601"],
                    "reason": "Testovací změna vazby",
                    "validate_only": True,
                },
                "agent_id": "3601",
            }
        )
        self.assertFalse(res_spis["ok"])
        self.assertEqual(res_spis["code"], "FORBIDDEN")

        res_zulip = self.engine.dispatch(
            {
                "app": "zulip",
                "action": "send_message",
                "args": {"topic": "Test", "content": "Zpráva"},
                "agent_id": "3601",
            }
        )
        self.assertFalse(res_zulip["ok"])
        self.assertEqual(res_zulip["code"], "FORBIDDEN")

        for app, action, args in (
            ("spisy", "propose_stream_note", {"case_id": "POL-2026-00001", "zdroj": "email", "titulek": "Poznámka"}),
            ("lhutnik", "propose_deadline_alert", {"case_id": "POL-2026-00001", "datum_do": "2026-12-31", "poznamka": "Termín"}),
            ("vikunja", "create_task", {"title": "Úkol"}),
            ("paperless", "add_note", {"document_id": 1, "note": "Poznámka"}),
            ("chatwoot", "add_private_note", {"conversation_id": 1, "content": "Poznámka"}),
        ):
            res = self.engine.dispatch({"app": app, "action": action, "args": args, "agent_id": "3601"})
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "FORBIDDEN")

    def test_3201_office_12_has_no_spisy_lhutnik_wms(self) -> None:
        tools = self.mcp.build_tools_for_agent(
            all_mode=True,
            single_app=None,
            aid="3201",
            brana_caller=self.engine.dispatch,
        )
        names = {t["name"] for t in tools}
        for forbidden_app in ("spisy", "lhutnik", "wms"):
            self.assertNotIn(forbidden_app, names)
            single = self.mcp.build_tools_for_agent(
                all_mode=False,
                single_app=forbidden_app,
                aid="3201",
                brana_caller=self.engine.dispatch,
            )
            self.assertEqual(single, [])

        for app, action in (
            ("spisy", "search_ids"),
            ("lhutnik", "search_deadlines"),
            ("wms", "list_warehouses"),
        ):
            res = self.engine.dispatch({"app": app, "action": action, "args": {}, "agent_id": "3201"})
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "FORBIDDEN")

    def test_3301_office_13_wms_write_but_spisy_read_only(self) -> None:
        tools = self.mcp.build_tools_for_agent(
            all_mode=True,
            single_app=None,
            aid="3301",
            brana_caller=self.engine.dispatch,
        )
        by_name = {t["name"]: t for t in tools}
        self.assertIn("wms", by_name)
        self.assertIn("propose_stock_issue", by_name["wms"]["inputSchema"]["properties"]["action"]["enum"])
        self.assertIn("validate_only", by_name["wms"]["inputSchema"]["properties"])

        self.assertIn("spisy", by_name)
        spisy_props = by_name["spisy"]["inputSchema"]["properties"]
        self.assertEqual(spisy_props["action"]["enum"], ["search_ids", "get_detail", "list_clients"])
        self.assertNotIn("validate_only", spisy_props)
        self.assertNotIn("klient_id", spisy_props)

        res = self.engine.dispatch(
            {
                "app": "spisy",
                "action": "propose_spis_vazba",
                "args": {
                    "case_id": "POL-2026-00001",
                    "klient_id": TEST_UUIDS["3301"],
                    "reason": "Pokus o zápis z kanceláře 13",
                    "validate_only": True,
                },
                "agent_id": "3301",
            }
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "FORBIDDEN")

    def test_unknown_agent_fail_closed(self) -> None:
        self.assertEqual(
            self.mcp.build_tools_for_agent(
                all_mode=True,
                single_app=None,
                aid=None,
                brana_caller=self.engine.dispatch,
            ),
            [],
        )
        self.assertEqual(
            self.mcp.build_tools_for_agent(
                all_mode=True,
                single_app=None,
                aid="9999",
                brana_caller=self.engine.dispatch,
            ),
            [],
        )
        with patch.object(self.engine, "lookup_active_paperclip_agent", return_value=None):
            res_none = self.engine.dispatch({"app": "spisy", "action": "search_ids", "args": {}, "agent_id": None})
            self.assertFalse(res_none["ok"])
            self.assertEqual(res_none["code"], "FORBIDDEN")
        res_bad = self.engine.dispatch({"app": "spisy", "action": "search_ids", "args": {}, "agent_id": "9999"})
        self.assertFalse(res_bad["ok"])
        self.assertEqual(res_bad["code"], "FORBIDDEN")


class TestValidateOnlyDryRun(BranaM03TestBase):
    """2. validate_only=true (dry-run validace bez zápisu)."""

    def _mock_existing_case(self, path: str):
        if path == "/api/spisy/POL-2026-00001":
            return (200, {"case_id": "POL-2026-00001", "nazev": "Rekonstrukce rozvaděče"})
        return (404, {"error": "Spis nenalezen"})

    def test_validation_errors_never_submit_decision(self) -> None:
        invalid_cases = [
            (
                "neplatný case_id",
                "spisy",
                "propose_spis_vazba",
                {"case_id": "BAD-1", "klient_id": TEST_UUIDS["3401"], "reason": "Důvod změny", "validate_only": True},
            ),
            (
                "neexistující spis 404",
                "spisy",
                "propose_spis_vazba",
                {"case_id": "POL-2026-99999", "klient_id": TEST_UUIDS["3401"], "reason": "Důvod změny", "validate_only": True},
            ),
            (
                "neplatné UUID v klient_id",
                "spisy",
                "propose_spis_vazba",
                {"case_id": "POL-2026-00001", "klient_id": "not-a-uuid", "reason": "Důvod změny", "validate_only": True},
            ),
            (
                "neplatný zdroj streamu",
                "spisy",
                "propose_stream_note",
                {"case_id": "POL-2026-00001", "zdroj": "telegram", "titulek": "Zpráva z terénu", "validate_only": True},
            ),
            (
                "nebezpečný odkaz javascript:",
                "spisy",
                "propose_stream_note",
                {
                    "case_id": "POL-2026-00001",
                    "zdroj": "email",
                    "titulek": "Příloha e-mailu",
                    "odkaz": "javascript:alert(1)",
                    "validate_only": True,
                },
            ),
            (
                "neplatné datum datum_do",
                "lhutnik",
                "propose_deadline_alert",
                {"case_id": "POL-2026-00001", "datum_do": "2026-99-99", "poznamka": "Lhůta revize", "validate_only": True},
            ),
            (
                "záporné quantity ve WMS",
                "wms",
                "propose_stock_issue",
                {
                    "case_id": "POL-2026-00001",
                    "sku": "KABEL-CYKY-3X15",
                    "quantity": -5,
                    "unit": "m",
                    "warehouse": "MAIN-101",
                    "reason": "Výdej na zakázku",
                    "validate_only": True,
                },
            ),
            (
                "bool quantity=True ve WMS",
                "wms",
                "propose_stock_issue",
                {
                    "case_id": "POL-2026-00001",
                    "sku": "KABEL-CYKY-3X15",
                    "quantity": True,
                    "unit": "ks",
                    "warehouse": "MAIN-101",
                    "reason": "Výdej na zakázku",
                    "validate_only": True,
                },
            ),
            (
                "bool quantity=False ve WMS",
                "wms",
                "propose_stock_issue",
                {
                    "case_id": "POL-2026-00001",
                    "sku": "KABEL-CYKY-3X15",
                    "quantity": False,
                    "unit": "ks",
                    "warehouse": "MAIN-101",
                    "reason": "Výdej na zakázku",
                    "validate_only": True,
                },
            ),
            (
                "cizí sklad MAIN-999 ve WMS",
                "wms",
                "propose_stock_issue",
                {
                    "case_id": "POL-2026-00001",
                    "sku": "KABEL-CYKY-3X15",
                    "quantity": 10,
                    "unit": "m",
                    "warehouse": "MAIN-999",
                    "reason": "Výdej na zakázku",
                    "validate_only": True,
                },
            ),
        ]

        with patch.object(self.engine, "_metadata_get", side_effect=self._mock_existing_case), \
                patch.object(self.engine, "submit_decision") as mock_submit:
            for label, app, action, args in invalid_cases:
                with self.subTest(label=label):
                    res = self.engine.dispatch({"app": app, "action": action, "args": args, "agent_id": "3401"})
                    self.assertFalse(res["ok"], f"{label} mělo selhat")
                    self.assertEqual(res.get("code"), "VALIDATION_ERROR")
                    self.assertIs(res.get("mutated"), False)
                    mock_submit.assert_not_called()

    def test_valid_dry_run_all_proposals(self) -> None:
        valid_cases = [
            (
                "spisy",
                "propose_spis_vazba",
                {
                    "case_id": "POL-2026-00001",
                    "klient_id": TEST_UUIDS["3401"],
                    "reason": "Přiřazení hlavního klienta SVJ",
                    "validate_only": True,
                },
            ),
            (
                "spisy",
                "propose_stream_note",
                {
                    "case_id": "POL-2026-00001",
                    "zdroj": "revize",
                    "titulek": "Vložena zpráva o výchozí revizi",
                    "detail": "Bez závad",
                    "odkaz": "/spisy/POL-2026-00001",
                    "validate_only": True,
                },
            ),
            (
                "lhutnik",
                "propose_deadline_alert",
                {
                    "case_id": "POL-2026-00001",
                    "datum_do": "2027-03-15",
                    "poznamka": "Termín pravidelné prohlídky rozvaděče",
                    "validate_only": True,
                },
            ),
            (
                "wms",
                "propose_stock_issue",
                {
                    "case_id": "POL-2026-00001",
                    "sku": "KABEL-CYKY-3X15",
                    "quantity": 25,
                    "unit": "m",
                    "warehouse": "MAIN-101",
                    "reason": "Spotřeba pro bytový dům č. 4",
                    "validate_only": True,
                },
            ),
        ]

        with patch.object(self.engine, "_metadata_get", side_effect=self._mock_existing_case), \
                patch.object(self.engine, "submit_decision") as mock_submit:
            for app, action, args in valid_cases:
                with self.subTest(app=app, action=action):
                    res = self.engine.dispatch({"app": app, "action": action, "args": args, "agent_id": "3401"})
                    self.assertTrue(res["ok"], res)
                    data = res["data"]
                    self.assertIs(data["validated"], True)
                    self.assertIs(data["dry_run"], True)
                    self.assertIs(data["mutated"], False)
                    self.assertIs(data["submitted_to_decisions"], False)
                    mock_submit.assert_not_called()


class TestMandatoryDecisionsGate(BranaM03TestBase):
    """3. Povinná brána Decisions (validate_only=false)."""

    def test_proposals_route_exclusively_to_decisions_for_3401_and_3701(self) -> None:
        proposals = [
            (
                "spisy",
                "propose_spis_vazba",
                {
                    "case_id": "POL-2026-00001",
                    "klient_id": TEST_UUIDS["3401"],
                    "reason": "Přiřazení objektu ke spisu",
                    "validate_only": False,
                },
            ),
            (
                "spisy",
                "propose_stream_note",
                {
                    "case_id": "POL-2026-00001",
                    "zdroj": "zapis",
                    "titulek": "Kontrolní den na stavbě",
                    "odkaz": "https://polarita.local/spisy/POL-2026-00001",
                    "validate_only": False,
                },
            ),
            (
                "lhutnik",
                "propose_deadline_alert",
                {
                    "case_id": "POL-2026-00001",
                    "datum_do": "2027-06-30",
                    "poznamka": "Kontrolní termín předání dokumentace",
                    "validate_only": False,
                },
            ),
            (
                "wms",
                "propose_stock_issue",
                {
                    "case_id": "POL-2026-00001",
                    "sku": "JISTIC-B16-1P",
                    "quantity": 12,
                    "unit": "ks",
                    "warehouse": "MAIN-101",
                    "reason": "Výdej jističů na hlavní rozvaděč",
                    "validate_only": False,
                },
            ),
        ]

        def fake_unix_http(sock_path, path, method="GET", body=None, timeout=15.0):
            if method != "GET":
                raise AssertionError(f"Zakázaný zápis {method} na metadata socket: {path}")
            if path == "/api/spisy/POL-2026-00001":
                return (200, {"case_id": "POL-2026-00001", "nazev": "Hlavní rozvaděč"})
            return (404, {"error": "Not found"})

        for agent_pid in ("3401", "3701"):
            for app, action, args in proposals:
                with self.subTest(agent=agent_pid, app=app, action=action):
                    with patch.object(self.brana, "unix_http_json", side_effect=fake_unix_http) as mock_unix, \
                            patch.object(self.brana, "http_json", side_effect=AssertionError("Medusa HTTP nesmí být voláno")) as mock_http, \
                            patch.object(self.engine, "submit_decision", return_value=f"dec-{agent_pid}-{action}") as mock_submit:
                        res = self.engine.dispatch({"app": app, "action": action, "args": args, "agent_id": agent_pid})
                        self.assertTrue(res["ok"], res)
                        data = res["data"]
                        self.assertIs(data["mutated"], False)
                        self.assertIs(data["submitted_to_decisions"], True)
                        self.assertEqual(data["status"], "pending")
                        self.assertTrue(bool(data.get("approval_id")))
                        mock_submit.assert_called_once()
                        mock_http.assert_not_called()
                        for call in mock_unix.call_args_list:
                            method = call.kwargs.get("method", "GET")
                            self.assertEqual(method, "GET")


class TestTwoStepSearch(BranaM03TestBase):
    """4. Dvoukrokové vyhledávání (search_ids -> get_detail, search_stock_ids -> get_stock_detail)."""

    def test_spisy_two_step_search(self) -> None:
        full_spis = {
            "case_id": "POL-2026-00042",
            "nazev": "Bytový dům Květnová — elektroinstalace",
            "odbor": "14",
            "stav": "otevreny",
            "klient_nazev": "SVJ Květnová 12",
            "popis": "Rozsáhlý technický popis projektu s dlouhým textem...",
            "zarizeni": [{"id": "zar-1", "nazev": "Rozvaděč RH"}],
            "stream": [{"id": 1, "titulek": "Původní událost"}],
        }
        stream_rows = [
            {"id": 10, "zdroj": "email", "titulek": "Dotaz klienta"},
            {"id": 11, "zdroj": "revize", "titulek": "Protokol nahraný"},
        ]

        def fake_meta_get(path: str):
            if path.startswith("/api/spisy?"):
                return (200, [full_spis])
            if path == "/api/spisy/POL-2026-00042":
                return (200, full_spis)
            if path == "/api/spisy/POL-2026-00042/stream":
                return (200, stream_rows)
            return (404, {})

        with patch.object(self.engine, "_metadata_get", side_effect=fake_meta_get) as mock_get:
            step1 = self.engine.dispatch(
                {"app": "spisy", "action": "search_ids", "args": {"query": "Květnová", "limit": 10}, "agent_id": "3401"}
            )
            self.assertTrue(step1["ok"], step1)
            d1 = step1["data"]
            self.assertEqual(d1["step"], "1_compact_ids")
            self.assertEqual(d1["returned"], 1)
            self.assertEqual(
                set(d1["items"][0].keys()),
                {"case_id", "nazev", "odbor", "stav", "klient"},
            )
            self.assertNotIn("popis", d1["items"][0])
            self.assertNotIn("stream", d1["items"][0])
            self.assertNotIn("zarizeni", d1["items"][0])

            step2_no_stream = self.engine.dispatch(
                {"app": "spisy", "action": "get_detail", "args": {"case_id": "POL-2026-00042"}, "agent_id": "3401"}
            )
            self.assertTrue(step2_no_stream["ok"], step2_no_stream)
            d2 = step2_no_stream["data"]
            self.assertEqual(d2["step"], "2_detail")
            self.assertEqual(d2["case"], full_spis)
            self.assertNotIn("stream", d2)
            self.assertEqual(mock_get.call_count, 2)

            step2_with_stream = self.engine.dispatch(
                {
                    "app": "spisy",
                    "action": "get_detail",
                    "args": {"case_id": "POL-2026-00042", "include_stream": True},
                    "agent_id": "3401",
                }
            )
            self.assertTrue(step2_with_stream["ok"], step2_with_stream)
            d2s = step2_with_stream["data"]
            self.assertEqual(d2s["step"], "2_detail")
            self.assertEqual(d2s["case"], full_spis)
            self.assertEqual(d2s["stream"], stream_rows)

    def test_wms_two_step_search(self) -> None:
        compact_resp = {
            "count": 1,
            "inventory_items": [
                {
                    "id": "iitem_01ABC",
                    "sku": "KABEL-CYKY-3X15",
                    "title": "Kabel CYKY-J 3x1,5",
                    "description": "Dlouhý popis položky mimo krok 1",
                    "location_levels": [{"location_id": "sloc_main", "stocked_quantity": 250}],
                }
            ],
        }
        detail_resp = {
            "inventory_item": {
                "id": "iitem_01ABC",
                "sku": "KABEL-CYKY-3X15",
                "title": "Kabel CYKY-J 3x1,5",
                "description": "Instalační kabel 3x1,5 mm2",
                "requires_shipping": True,
                "location_levels": [
                    {
                        "location_id": "sloc_main",
                        "stocked_quantity": 250,
                        "reserved_quantity": 20,
                        "available_quantity": 230,
                        "extra_internal_field": "ignored",
                    }
                ],
            }
        }

        def fake_http_json(url: str, method: str = "GET", headers=None, body=None, form=None, timeout: int = 20):
            self.assertEqual(method, "GET")
            if "/inventory-items?" in url:
                return compact_resp
            if url.endswith("/inventory-items/iitem_01ABC"):
                return detail_resp
            raise AssertionError(f"Neočekávané URL: {url}")

        with patch.object(self.brana, "http_json", side_effect=fake_http_json):
            step1 = self.engine.dispatch(
                {"app": "wms", "action": "search_stock_ids", "args": {"query": "CYKY"}, "agent_id": "3301"}
            )
            self.assertTrue(step1["ok"], step1)
            d1 = step1["data"]
            self.assertEqual(d1["step"], "1_compact_ids")
            self.assertEqual(d1["warehouse"], "MAIN-101")
            self.assertEqual(
                d1["items"],
                [
                    {
                        "id": "iitem_01ABC",
                        "sku": "KABEL-CYKY-3X15",
                        "title": "Kabel CYKY-J 3x1,5",
                        "warehouse": "MAIN-101",
                    }
                ],
            )

            step2 = self.engine.dispatch(
                {"app": "wms", "action": "get_stock_detail", "args": {"item_id": "iitem_01ABC"}, "agent_id": "3301"}
            )
            self.assertTrue(step2["ok"], step2)
            d2 = step2["data"]
            self.assertEqual(d2["step"], "2_detail")
            self.assertEqual(d2["warehouse"], "MAIN-101")
            self.assertEqual(
                d2["location_levels"],
                [
                    {
                        "location_id": "sloc_main",
                        "stocked_quantity": 250,
                        "reserved_quantity": 20,
                        "available_quantity": 230,
                    }
                ],
            )


if __name__ == "__main__":
    unittest.main()
