#!/usr/bin/env python3
"""Jednotkové testy (unittest, stdlib) pro krok M-08 — Tvrdý kalibrační zámek měřidel a majetku.

Testované moduly a artefakty:
  - nasazeni/test/metadata-schema-kernel/kalibrace_meridel.py
  - nasazeni/test/metadata-schema-kernel/kalibrace_meridel.sql
  - nasazeni/test/metadata-schema-kernel/kalibrace_meridel_down.sql
  - nasazeni/produkce/polarita-kalibrace-hlidka.py
  - nasazeni/produkce/polarita-kalibrace-hlidka.service / .timer
  - nasazeni/produkce/polarita-agent-brana.py
  - nasazeni/produkce/polarita-brana-mcp.py
"""

from __future__ import annotations

from datetime import date, timedelta
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
METADATA_DIR = ROOT / "nasazeni" / "test" / "metadata-schema-kernel"
PROD_DIR = ROOT / "nasazeni" / "produkce"

if str(METADATA_DIR) not in sys.path:
    sys.path.insert(0, str(METADATA_DIR))

KALIBRACE_PY = METADATA_DIR / "kalibrace_meridel.py"
KALIBRACE_SQL = METADATA_DIR / "kalibrace_meridel.sql"
KALIBRACE_DOWN_SQL = METADATA_DIR / "kalibrace_meridel_down.sql"
HLIDKA_PY = PROD_DIR / "polarita-kalibrace-hlidka.py"
HLIDKA_SERVICE = PROD_DIR / "polarita-kalibrace-hlidka.service"
HLIDKA_TIMER = PROD_DIR / "polarita-kalibrace-hlidka.timer"
BRANA_PY = PROD_DIR / "polarita-agent-brana.py"
MCP_PY = PROD_DIR / "polarita-brana-mcp.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul z {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


zaznamy = _load_module("zaznamy", METADATA_DIR / "zaznamy.py")
kalibrace_meridel = _load_module("kalibrace_meridel", KALIBRACE_PY)
kalibrace_hlidka = _load_module("polarita_kalibrace_hlidka", HLIDKA_PY)


class TestKalibraceMeridelDomain(unittest.TestCase):
    """Testy doménové logiky tvrdého kalibračního zámku v kalibrace_meridel.py (bez PG)."""

    def setUp(self) -> None:
        self.data = {"database": "db_erp_lhutnik", "entity": "meridla"}
        self.dnes = date.today()

    def _meridlo_row(self, **overrides) -> dict:
        base = {
            "id": "00000000-0000-4000-8000-000000000101",
            "evidencni_cislo": "MER-E2A-001",
            "nazev": "Metrel EurotestXD MI 3155",
            "vyrobce": "Metrel",
            "typ_pristroje": "multifunkcni_revizni",
            "vyrobni_cislo": "MI3155-2026-001",
            "pobocka": "CZ-101",
            "stav": "aktivni",
            "kalibrace_cislo": "KL-2026-0412",
            "kalibrace_laborator": "CMI akreditovana laborator 2215",
            "kalibrace_provedena": (self.dnes - timedelta(days=90)).isoformat(),
            "kalibrace_platna_do": (self.dnes + timedelta(days=180)).isoformat(),
            "paperless_doc_id": 42,
            "paperless_url": "/archiv/documents/42/download/",
            "paperless_sha256": "a" * 64,
        }
        base.update(overrides)
        return base

    def test_01_expirovane_meridlo_pri_rezervaci_vraci_422(self) -> None:
        row = self._meridlo_row(kalibrace_platna_do=(self.dnes - timedelta(days=3)).isoformat())

        def fake_query(_data, sql, **_bindings):
            self.assertIn("prehled_meridel", sql)
            return row

        with patch.object(kalibrace_meridel, "query", side_effect=fake_query) as mock_q:
            with self.assertRaises(kalibrace_meridel.Problem) as ctx:
                kalibrace_meridel.rezervuj_meridlo(
                    self.data,
                    {
                        "evidencni_cislo": "MER-E2A-001",
                        "spis": "POL-2026-00001",
                        "od_data": self.dnes.isoformat(),
                        "do_data": self.dnes.isoformat(),
                    },
                )
        self.assertEqual(ctx.exception.status, 422)
        self.assertEqual(ctx.exception.details.get("error_code"), "KALIBRACE_PROPADLA")
        self.assertEqual(mock_q.call_count, 1)

    def test_02_expirovane_meridlo_do_revizni_zpravy_vraci_422(self) -> None:
        row = self._meridlo_row(kalibrace_platna_do=(self.dnes - timedelta(days=1)).isoformat())

        with patch.object(kalibrace_meridel, "query", return_value=row):
            with self.assertRaises(kalibrace_meridel.Problem) as ctx:
                kalibrace_meridel.rezervuj_meridlo(
                    self.data,
                    {
                        "evidencni_cislo": "MER-E2A-001",
                        "od_data": self.dnes.isoformat(),
                        "do_data": self.dnes.isoformat(),
                    },
                    vynuceny_ucel="revizni_zprava",
                    vynuceny_spis="POL-2026-00010",
                )
        self.assertEqual(ctx.exception.status, 422)
        self.assertEqual(ctx.exception.details.get("error_code"), "KALIBRACE_PROPADLA")

    def test_03_kalibrace_vyprsi_behem_rezervace_vraci_422(self) -> None:
        platna_do = self.dnes + timedelta(days=5)
        do_data = self.dnes + timedelta(days=10)
        row = self._meridlo_row(kalibrace_platna_do=platna_do.isoformat())

        with patch.object(kalibrace_meridel, "query", return_value=row):
            with self.assertRaises(kalibrace_meridel.Problem) as ctx:
                kalibrace_meridel.rezervuj_meridlo(
                    self.data,
                    {
                        "evidencni_cislo": "MER-E2A-001",
                        "spis": "POL-2026-00001",
                        "od_data": self.dnes.isoformat(),
                        "do_data": do_data.isoformat(),
                    },
                )
        self.assertEqual(ctx.exception.status, 422)
        self.assertEqual(ctx.exception.details.get("error_code"), "KALIBRACE_VYPRSI_BEHEM_REZERVACE")

    def test_04_servis_a_vyrazeno_vraci_422_pristroj_neaktivni(self) -> None:
        for stav in ("servis", "vyrazeno"):
            with self.subTest(stav=stav):
                row = self._meridlo_row(stav=stav)
                with patch.object(kalibrace_meridel, "query", return_value=row):
                    with self.assertRaises(kalibrace_meridel.Problem) as ctx:
                        kalibrace_meridel.rezervuj_meridlo(
                            self.data,
                            {
                                "evidencni_cislo": "MER-E2A-001",
                                "spis": "POL-2026-00001",
                                "od_data": self.dnes.isoformat(),
                                "do_data": self.dnes.isoformat(),
                            },
                        )
                self.assertEqual(ctx.exception.status, 422)
                self.assertEqual(ctx.exception.details.get("error_code"), "PRISTROJ_NEAKTIVNI")

    def test_05_platne_meridlo_projde_a_predvyplni_revizni_hlavicku(self) -> None:
        row = self._meridlo_row()
        expected_hlavicka = kalibrace_meridel.sestav_revizni_hlavicku(
            row,
            spis="POL-2026-00042",
            rezervace_id="00000000-0000-4000-8000-000000000999",
            dnes=self.dnes,
        )
        expected_result = {
            "rezervace": {
                "id": "00000000-0000-4000-8000-000000000999",
                "spis": "POL-2026-00042",
                "ucel": "revizni_zprava",
                "evidencni_cislo": "MER-E2A-001",
            },
            "revizni_hlavicka": expected_hlavicka,
        }

        def fake_query(_data, sql, **_bindings):
            if "FROM polarita_test_lhutnik.prehled_meridel" in sql:
                return row
            if "SELECT polarita_test_lhutnik.rezervuj_meridlo" in sql:
                return expected_result
            raise AssertionError(f"Neočekávaný SQL dotaz: {sql}")

        for ucel in ("rezervace", "revizni_zprava"):
            with self.subTest(ucel=ucel):
                with patch.object(kalibrace_meridel, "query", side_effect=fake_query):
                    res = kalibrace_meridel.rezervuj_meridlo(
                        self.data,
                        {
                            "evidencni_cislo": "MER-E2A-001",
                            "od_data": self.dnes.isoformat(),
                            "do_data": (self.dnes + timedelta(days=2)).isoformat(),
                        },
                        vynuceny_ucel=ucel,
                        vynuceny_spis="POL-2026-00042",
                    )
                hlavicka = res["revizni_hlavicka"]
                self.assertEqual(hlavicka["kalibracni_list_cislo"], "KL-2026-0412")
                self.assertEqual(hlavicka["kalibrace_platna_do"], row["kalibrace_platna_do"])
                self.assertEqual(hlavicka["paperless_doc_id"], 42)
                self.assertEqual(hlavicka["paperless_pdf_url"], "/archiv/documents/42/download/")
                self.assertEqual(hlavicka["vyrobni_cislo"], "MI3155-2026-001")

    def test_06_pripoj_kalibracni_list_validuje_data_a_navaze_paperless(self) -> None:
        with patch.object(kalibrace_meridel, "query") as mock_q:
            with self.assertRaises(kalibrace_meridel.Problem) as ctx:
                kalibrace_meridel.pripoj_kalibracni_list(
                    self.data,
                    "MER-E2A-001",
                    {
                        "kalibrace_cislo": "KL-2026-0999",
                        "kalibrace_provedena": "2026-06-01",
                        "kalibrace_platna_do": "2026-06-01",
                        "paperless_doc_id": 77,
                    },
                )
        self.assertIn(ctx.exception.status, (400, 422))
        mock_q.assert_not_called()

        captured = {}

        def fake_query(_data, sql, **bindings):
            captured["sql"] = sql
            captured["bindings"] = bindings
            return {
                "evidencni_cislo": "MER-E2A-001",
                "kalibrace_cislo": bindings["kal_cislo"],
                "paperless_doc_id": int(bindings["doc_id"]),
                "paperless_url": bindings["url"],
            }

        with patch.object(kalibrace_meridel, "query", side_effect=fake_query):
            updated = kalibrace_meridel.pripoj_kalibracni_list(
                self.data,
                "MER-E2A-001",
                {
                    "kalibrace_cislo": "KL-2026-0999",
                    "kalibrace_provedena": "2026-06-01",
                    "kalibrace_platna_do": "2027-06-01",
                    "kalibrace_laborator": "CMI Brno",
                    "paperless_doc_id": 77,
                },
            )
        self.assertEqual(captured["bindings"]["doc_id"], "77")
        self.assertEqual(captured["bindings"]["url"], "/archiv/documents/77/download/")
        self.assertEqual(updated["paperless_doc_id"], 77)
        self.assertEqual(updated["paperless_url"], "/archiv/documents/77/download/")

    def test_07_hlavicka_revize_detekuje_pozdejsi_expiraci_pristroje(self) -> None:
        platny = self._meridlo_row(
            evidencni_cislo="MER-E2A-001",
            kalibrace_platna=True,
            kalibrace_cislo_snapshot="KL-2026-0412",
            kalibrace_platna_do_snapshot=(self.dnes + timedelta(days=90)).isoformat(),
            paperless_doc_id_snapshot=42,
            paperless_url_snapshot="/archiv/documents/42/download/",
            rezervace_id="rez-1",
            ucel="revizni_zprava",
        )
        expirovany = self._meridlo_row(
            evidencni_cislo="MER-E2A-002",
            vyrobni_cislo="FL1664-2026-002",
            kalibrace_platna=False,
            kalibrace_platna_do=(self.dnes - timedelta(days=1)).isoformat(),
            kalibrace_cislo_snapshot="KL-2025-1188",
            kalibrace_platna_do_snapshot=(self.dnes - timedelta(days=1)).isoformat(),
            paperless_doc_id_snapshot=43,
            paperless_url_snapshot="/archiv/documents/43/download/",
            rezervace_id="rez-2",
            ucel="rezervace",
        )

        with patch.object(kalibrace_meridel, "query", return_value=[platny]):
            res_ok = kalibrace_meridel.hlavicka_revize(self.data, "POL-2026-00042")
        self.assertTrue(res_ok["vse_platne"])
        self.assertEqual(res_ok["pocet"], 1)
        self.assertEqual(res_ok["pristroje"][0]["meridlo_evidencni_cislo"], "MER-E2A-001")

        with patch.object(kalibrace_meridel, "query", return_value=[platny, expirovany]):
            res_expired = kalibrace_meridel.hlavicka_revize(self.data, "POL-2026-00042")
        self.assertFalse(res_expired["vse_platne"])
        self.assertEqual(res_expired["pocet"], 2)

    def test_08_render_meridla_html_semafor_paperless_a_bez_xss(self) -> None:
        xss_row = self._meridlo_row(
            evidencni_cislo="MER-XSS-001",
            nazev='<script>alert("xss")</script>Multimetr',
            vyrobce='<img src=x onerror=alert(1)>',
            vyrobni_cislo='SN-<svg/onload=alert(1)>',
            kalibrace_cislo='KL-<b>2026</b>',
            semafor="t14",
            zbyva_dnu=7,
            kalibrace_platna=True,
            paperless_doc_id=55,
            paperless_url="/archiv/documents/55/download/",
        )
        with patch.object(kalibrace_meridel, "query", return_value=[xss_row]):
            html = kalibrace_meridel.render_meridla_html(self.data)

        self.assertIn("≤ 14 dnů", html)
        self.assertIn('href="/archiv/documents/55/download/"', html)
        self.assertIn("PDF kalibrační list (#55)", html)
        self.assertNotIn("<script>", html)
        self.assertNotIn("<img src=x", html)
        self.assertNotIn("<svg/onload", html)
        self.assertIn("&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;", html)


class TestKalibraceHlidka(unittest.TestCase):
    """Testy eskalační hlídky 60 / 30 / 14 dnů, idempotence a Paperless sync."""

    def setUp(self) -> None:
        self.dnes = date(2026, 6, 1)

    def _row(self, delta_days: int, **overrides) -> dict:
        base = {
            "evidencni_cislo": "MER-E2A-001",
            "nazev": "Metrel EurotestXD MI 3155",
            "vyrobni_cislo": "MI3155-2026-001",
            "stav": "aktivni",
            "kalibrace_cislo": "KL-2026-0412",
            "kalibrace_platna_do": (self.dnes + timedelta(days=delta_days)).isoformat(),
            "paperless_doc_id": 12,
            "paperless_url": "/archiv/documents/12/download/",
            "upozorneni_60_at": None,
            "upozorneni_30_at": None,
            "upozorneni_14_at": None,
            "upozorneni_exp_at": None,
        }
        base.update(overrides)
        return base

    def test_09_eskalacni_prahy_60_30_14_expirovano_a_ok(self) -> None:
        self.assertIsNone(kalibrace_hlidka.vyhodnot_eskalaci_meridla(self._row(61), dnes=self.dnes))

        a60 = kalibrace_hlidka.vyhodnot_eskalaci_meridla(self._row(60), dnes=self.dnes)
        self.assertIsNotNone(a60)
        self.assertEqual(a60["uroven"], "t60")
        self.assertEqual(a60["sloupec"], "upozorneni_60_at")
        self.assertEqual(a60["priorita"], "P3")

        a30 = kalibrace_hlidka.vyhodnot_eskalaci_meridla(self._row(30), dnes=self.dnes)
        self.assertIsNotNone(a30)
        self.assertEqual(a30["uroven"], "t30")
        self.assertEqual(a30["sloupec"], "upozorneni_30_at")
        self.assertEqual(a30["priorita"], "P2")

        a14 = kalibrace_hlidka.vyhodnot_eskalaci_meridla(self._row(14), dnes=self.dnes)
        self.assertIsNotNone(a14)
        self.assertEqual(a14["uroven"], "t14")
        self.assertEqual(a14["sloupec"], "upozorneni_14_at")
        self.assertEqual(a14["priorita"], "P2_URGENT")

        a_exp = kalibrace_hlidka.vyhodnot_eskalaci_meridla(self._row(-1), dnes=self.dnes)
        self.assertIsNotNone(a_exp)
        self.assertEqual(a_exp["uroven"], "expirovano")
        self.assertEqual(a_exp["sloupec"], "upozorneni_exp_at")
        self.assertEqual(a_exp["priorita"], "P1_ZAMEK")
        self.assertIn("422", a_exp["predmet"])

    def test_10_idempotence_a_prechod_na_nizsi_prah(self) -> None:
        row_25 = self._row(25, upozorneni_30_at="2026-05-25T06:50:00+02:00")
        self.assertIsNone(kalibrace_hlidka.vyhodnot_eskalaci_meridla(row_25, dnes=self.dnes))

        row_14 = self._row(14, upozorneni_30_at="2026-05-25T06:50:00+02:00")
        alert = kalibrace_hlidka.vyhodnot_eskalaci_meridla(row_14, dnes=self.dnes)
        self.assertIsNotNone(alert)
        self.assertEqual(alert["uroven"], "t14")
        self.assertEqual(alert["sloupec"], "upozorneni_14_at")

    def test_11_vyrazene_a_servisovane_meridlo_negeneruje_alarm(self) -> None:
        for stav in ("servis", "vyrazeno"):
            with self.subTest(stav=stav):
                row = self._row(-5, stav=stav)
                self.assertIsNone(kalibrace_hlidka.vyhodnot_eskalaci_meridla(row, dnes=self.dnes))

    def test_12_sestav_zulip_zpravu_obsahuje_odkazy_a_vlastniky(self) -> None:
        alert = kalibrace_hlidka.vyhodnot_eskalaci_meridla(self._row(-2), dnes=self.dnes)
        assert alert is not None
        msg = kalibrace_hlidka.sestav_zulip_zpravu(alert)

        self.assertIn("MER-E2A-001", msg)
        self.assertIn("MI3155-2026-001", msg)
        self.assertIn("KL-2026-0412", msg)
        self.assertIn("/lhutnik/meridla", msg)
        self.assertIn("/archiv/documents/12/download/", msg)
        self.assertIn("3403", msg)
        self.assertIn("Lukáš Král", msg)
        self.assertIn("3405", msg)
        self.assertIn("Lucie Krejčová", msg)
        self.assertIn("HTTP 422", msg)

    def test_13_spust_hlidku_a_paperless_sync_mock(self) -> None:
        rows = [
            self._row(10, evidencni_cislo="MER-E2A-010"),
            self._row(20, evidencni_cislo="MER-E2A-020", upozorneni_30_at="2026-05-20T06:50:00Z"),
        ]
        sent_messages: list[str] = []

        def fake_send(content, **_kwargs):
            sent_messages.append(content)
            return {"transport": "brana.sock", "bot_pid": "3403"}

        with patch.object(kalibrace_hlidka, "fetch_meridla_overview", return_value=rows), \
                patch.object(kalibrace_hlidka, "send_zulip_alert", side_effect=fake_send), \
                patch.object(kalibrace_hlidka, "mark_alerts_sent_in_db", return_value=1) as mock_mark:
            res = kalibrace_hlidka.spust_hlidku(dry_run=False, dnes=self.dnes)

        self.assertEqual(res["alerts_count"], 1)
        self.assertEqual(res["sent_count"], 1)
        self.assertEqual(res["updated_db_count"], 1)
        self.assertEqual(len(sent_messages), 1)
        mock_mark.assert_called_once()

        missing_rows = [
            {
                "evidencni_cislo": "MER-E2A-099",
                "nazev": "Gossen Metrawatt",
                "vyrobni_cislo": "GM-9900",
                "kalibrace_cislo": "KL-2026-9900",
            }
        ]
        paperless_resp = {
            "count": 1,
            "documents": [
                {"id": 88, "title": "Kalibracni list MER-E2A-099 GM-9900.pdf", "archive_serial_number": "KL-2026-9900"}
            ],
        }
        with patch.object(kalibrace_hlidka, "fetch_meridla_missing_paperless", return_value=missing_rows), \
                patch.object(kalibrace_hlidka, "call_brana", return_value=paperless_resp), \
                patch.object(kalibrace_hlidka, "_update_paperless_links_in_db", return_value=1) as mock_upd:
            sync_res = kalibrace_hlidka.synchronizuj_paperless_kalibrace(dry_run=False)

        self.assertEqual(sync_res["matched_count"], 1)
        self.assertEqual(sync_res["updated_count"], 1)
        self.assertEqual(sync_res["matched"][0]["paperless_doc_id"], 88)
        self.assertEqual(sync_res["matched"][0]["paperless_url"], "/archiv/documents/88/download/")
        mock_upd.assert_called_once()


class TestSqlAndBranaIntegration(unittest.TestCase):
    """Testy SQL migrací M-08, systemd unitů a napojení v MCP bráně."""

    def test_14_sql_migrace_a_down_obsahuji_zamek_p0422_a_granty(self) -> None:
        up_sql = KALIBRACE_SQL.read_text(encoding="utf-8")
        down_sql = KALIBRACE_DOWN_SQL.read_text(encoding="utf-8")

        self.assertIn("CREATE TRIGGER trg_meridlo_kalibracni_zamek", up_sql)
        self.assertIn("ERRCODE = 'P0422'", up_sql)
        self.assertIn("polarita_test_lhutnik.prehled_meridel", up_sql)
        self.assertIn("GRANT", up_sql)
        self.assertIn("pol_metadata_api", up_sql)
        self.assertIn("db_erp_lhutnik", up_sql)

        self.assertIn("DROP TRIGGER IF EXISTS trg_meridlo_kalibracni_zamek", down_sql)
        self.assertIn("DROP VIEW IF EXISTS polarita_test_lhutnik.prehled_meridel", down_sql)
        self.assertIn("DROP TABLE IF EXISTS polarita_test_lhutnik.meridla", down_sql)

    def test_15_systemd_service_a_timer_maji_pozadovany_rozvrh(self) -> None:
        self.assertTrue(os.access(HLIDKA_PY, os.X_OK), "polarita-kalibrace-hlidka.py musí být spustitelný (chmod +x)")
        svc = HLIDKA_SERVICE.read_text(encoding="utf-8")
        tmr = HLIDKA_TIMER.read_text(encoding="utf-8")

        self.assertIn("LoadCredentialEncrypted=brana-creds:", svc)
        self.assertIn("polarita-kalibrace-hlidka.py", svc)
        self.assertIn("OnCalendar=*-*-* 06:50:00 Europe/Prague", tmr)
        self.assertIn("Persistent=true", tmr)
        self.assertIn("RandomizedDelaySec=120", tmr)

    def test_16_brana_a_mcp_obsahuji_list_instruments_a_revision_instrument_header(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            audit_file = Path(tmp_dir) / "audit.jsonl"
            prev_audit = os.environ.get("POLARITA_BRANA_AUDIT")
            os.environ["POLARITA_BRANA_AUDIT"] = str(audit_file)
            try:
                brana = _load_module("polarita_agent_brana_m08_test", BRANA_PY)
                mcp = _load_module("polarita_brana_mcp_m08_test", MCP_PY)
                brana.AUDIT_PATH = audit_file

                self.assertIn("list_instruments", brana.APP_READ_ACTIONS["lhutnik"])
                self.assertIn("revision_instrument_header", brana.APP_READ_ACTIONS["lhutnik"])
                lhutnik_enum = mcp.APP_TOOLS["lhutnik"][0]["inputSchema"]["properties"]["action"]["enum"]
                self.assertIn("list_instruments", lhutnik_enum)
                self.assertIn("revision_instrument_header", lhutnik_enum)

                engine = brana.BranaEngine(
                    {
                        "agents_by_uuid": {
                            "00000000-0000-4000-8000-000000003403": "3403",
                            "00000000-0000-4000-8000-000000003601": "3601",
                            "00000000-0000-4000-8000-000000003201": "3201",
                        }
                    }
                )

                def fake_meta_get(path: str):
                    if path == "/api/meridla":
                        return (200, {"meridla": [{"evidencni_cislo": "MER-E2A-001", "semafor": "ok"}], "pocet": 1})
                    if path == "/api/revize/POL-2026-00042/hlavicka-meridel":
                        return (200, {"spis": "POL-2026-00042", "pristroje": [], "pocet": 0, "vse_platne": False})
                    return (404, {"error": "Not found"})

                with patch.object(engine, "_metadata_get", side_effect=fake_meta_get):
                    res_list = engine.dispatch({"app": "lhutnik", "action": "list_instruments", "args": {}, "agent_id": "3403"})
                    self.assertTrue(res_list["ok"], res_list)
                    self.assertEqual(res_list["data"]["pocet"], 1)

                    res_hdr = engine.dispatch(
                        {
                            "app": "lhutnik",
                            "action": "revision_instrument_header",
                            "args": {"case_id": "POL-2026-00042"},
                            "agent_id": "3601",
                        }
                    )
                    self.assertTrue(res_hdr["ok"], res_hdr)
                    self.assertEqual(res_hdr["data"]["spis"], "POL-2026-00042")

                    res_bad = engine.dispatch(
                        {
                            "app": "lhutnik",
                            "action": "revision_instrument_header",
                            "args": {"case_id": "BAD-SPIS"},
                            "agent_id": "3403",
                        }
                    )
                    self.assertFalse(res_bad["ok"])
                    self.assertEqual(res_bad["code"], "VALIDATION_ERROR")

                res_forbidden = engine.dispatch(
                    {"app": "lhutnik", "action": "list_instruments", "args": {}, "agent_id": "3201"}
                )
                self.assertFalse(res_forbidden["ok"])
                self.assertEqual(res_forbidden["code"], "FORBIDDEN")
            finally:
                if prev_audit is None:
                    os.environ.pop("POLARITA_BRANA_AUDIT", None)
                else:
                    os.environ["POLARITA_BRANA_AUDIT"] = prev_audit


if __name__ == "__main__":
    unittest.main()
