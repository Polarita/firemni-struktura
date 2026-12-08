#!/usr/bin/env python3
"""Jednotkové testy (unittest, stdlib) pro krok M-09 — Provozní pojistky.

Testované moduly a artefakty:
  - nasazeni/produkce/polarita-isds-hlidka.py
  - nasazeni/produkce/polarita-isds-hlidka.service / .timer
  - nasazeni/produkce/polarita-chytre-upominky.py
"""

from __future__ import annotations

from contextlib import redirect_stdout
from datetime import date, timedelta
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PROD_DIR = ROOT / "nasazeni" / "produkce"

ISDS_PY = PROD_DIR / "polarita-isds-hlidka.py"
ISDS_SERVICE = PROD_DIR / "polarita-isds-hlidka.service"
ISDS_TIMER = PROD_DIR / "polarita-isds-hlidka.timer"
UPOMINKY_PY = PROD_DIR / "polarita-chytre-upominky.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul z {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


isds_hlidka = _load_module("polarita_isds_hlidka", ISDS_PY)
chytre_upominky = _load_module("polarita_chytre_upominky", UPOMINKY_PY)


class TestIsdsHlidka(unittest.TestCase):
    """Testy 14denní a 7denní hlídky expirace hesla ISDS (`w9bbdva`)."""

    def setUp(self) -> None:
        self.dnes = date(2026, 9, 1)

    def _stav(self, days_left: int, **overrides) -> dict:
        expires = self.dnes + timedelta(days=days_left)
        changed = expires - timedelta(days=90)
        base = {
            "databox_id": "w9bbdva",
            "password_changed_at": changed.isoformat(),
            "password_expires_at": expires.isoformat(),
            "max_age_days": 90,
            "alert_14_at": None,
            "alert_7_at": None,
            "alert_exp_at": None,
        }
        base.update(overrides)
        return base

    def test_01_prahy_expirace_ok_t14_t7_expirovano_a_checkmk_stavy(self) -> None:
        ok = isds_hlidka.vyhodnot_isds_expiraci(self._stav(15), dnes=self.dnes)
        self.assertEqual(ok["uroven"], "ok")
        self.assertEqual(ok["checkmk_state"], 0)
        self.assertFalse(ok["should_notify"])
        self.assertIsNone(ok["alert_field"])

        for days_left in (14, 8):
            with self.subTest(days_left=days_left):
                t14 = isds_hlidka.vyhodnot_isds_expiraci(self._stav(days_left), dnes=self.dnes)
                self.assertEqual(t14["uroven"], "t14")
                self.assertEqual(t14["checkmk_state"], 1)
                self.assertTrue(t14["should_notify"])
                self.assertEqual(t14["alert_field"], "alert_14_at")

        for days_left in (7, 0):
            with self.subTest(days_left=days_left):
                t7 = isds_hlidka.vyhodnot_isds_expiraci(self._stav(days_left), dnes=self.dnes)
                self.assertEqual(t7["uroven"], "t7")
                self.assertEqual(t7["checkmk_state"], 2)
                self.assertTrue(t7["should_notify"])
                self.assertEqual(t7["alert_field"], "alert_7_at")

        exp = isds_hlidka.vyhodnot_isds_expiraci(self._stav(-2), dnes=self.dnes)
        self.assertEqual(exp["uroven"], "expirovano")
        self.assertEqual(exp["checkmk_state"], 2)
        self.assertTrue(exp["should_notify"])
        self.assertEqual(exp["alert_field"], "alert_exp_at")

    def test_02_idempotence_a_eskalace_bez_duplicitniho_spamu(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            state_path = Path(tmp_dir) / "heslo-stav.json"
            isds_hlidka.save_state_file(state_path, self._stav(12))

            sent: list[dict] = []

            def fake_send(**kwargs):
                sent.append(kwargs)
                return {"ok": True}

            res1 = isds_hlidka.spust_isds_hlidku(
                state_file=state_path,
                dry_run=False,
                send_fn=fake_send,
                dnes=self.dnes,
            )
            self.assertTrue(res1["notified"])
            self.assertTrue(res1["state_updated"])
            self.assertEqual(len(sent), 2)

            saved = isds_hlidka.load_state_file(state_path)
            self.assertIsNotNone(saved["alert_14_at"])
            self.assertIsNone(saved["alert_7_at"])

            # Druhý běh ve stejném prahu nesmí poslat duplicitní upozornění.
            sent.clear()
            res2 = isds_hlidka.spust_isds_hlidku(
                state_file=state_path,
                dry_run=False,
                send_fn=fake_send,
                dnes=self.dnes,
            )
            self.assertFalse(res2["notified"])
            self.assertFalse(res2["state_updated"])
            self.assertEqual(len(sent), 0)

            # Přechod na práh <= 7 dnů musí odeslat nový kritický alert.
            res3 = isds_hlidka.spust_isds_hlidku(
                state_file=state_path,
                dry_run=False,
                send_fn=fake_send,
                dnes=self.dnes + timedelta(days=5),
            )
            self.assertTrue(res3["notified"])
            self.assertEqual(res3["vysledek"]["uroven"], "t7")
            self.assertEqual(len(sent), 2)
            saved_after = isds_hlidka.load_state_file(state_path)
            self.assertIsNotNone(saved_after["alert_7_at"])

    def test_03_simulace_posle_oba_kanaly_a_neprepise_stavovy_soubor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            state_path = Path(tmp_dir) / "heslo-stav.json"
            original_state = self._stav(60)
            isds_hlidka.save_state_file(state_path, original_state)
            original_raw = state_path.read_text(encoding="utf-8")

            sent: list[dict] = []

            def fake_send(**kwargs):
                sent.append(kwargs)
                return {"id": len(sent)}

            res = isds_hlidka.spust_isds_hlidku(
                state_file=state_path,
                dry_run=False,
                simulate_days_left=14,
                send_fn=fake_send,
                dnes=self.dnes,
            )
            self.assertTrue(res["simulace"])
            self.assertFalse(res["state_updated"])
            self.assertEqual(state_path.read_text(encoding="utf-8"), original_raw)

            self.assertEqual(len(sent), 2)
            streams = {(item["stream"], item["topic"], item["agent_id"]) for item in sent}
            self.assertEqual(
                streams,
                {
                    ("16-finance-a-kancelar", "provoz", "3602"),
                    ("17-it-secops", "provoz", "3704"),
                },
            )
            for item in sent:
                self.assertIn("[SIMULACE/TEST]", item["content"])
                self.assertIn("w9bbdva", item["content"])

    def test_04_zprava_a_format_checkmk_local(self) -> None:
        vysledek = isds_hlidka.vyhodnot_isds_expiraci(self._stav(11), dnes=self.dnes)
        msg = isds_hlidka.sestav_isds_alert_zpravu(vysledek)
        self.assertIn("w9bbdva", msg)
        self.assertIn("11", msg)
        self.assertIn("1001", msg)
        self.assertIn("OpenBao", msg)
        self.assertIn("3602", msg)
        self.assertIn("3704", msg)

        line = isds_hlidka.format_checkmk_local(vysledek)
        self.assertEqual(
            line,
            f'1 "Polarita ISDS w9bbdva" days_left=11;14:;7: {vysledek["summary"]}',
        )

    def test_05_cli_init_checkmk_local_a_simulace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            state_path = Path(tmp_dir) / "heslo-stav.json"
            buf_init = io.StringIO()
            with redirect_stdout(buf_init):
                rc_init = isds_hlidka.main(
                    ["--state-file", str(state_path), "--init-changed-today", "--today", "2026-09-01", "--json"]
                )
            self.assertEqual(rc_init, 0)
            init_data = json.loads(buf_init.getvalue())
            self.assertEqual(init_data["stav"]["databox_id"], "w9bbdva")
            self.assertEqual(init_data["stav"]["password_expires_at"], "2026-11-30")

            buf_cmk = io.StringIO()
            with redirect_stdout(buf_cmk):
                rc_cmk = isds_hlidka.main(
                    ["--state-file", str(state_path), "--checkmk-local", "--today", "2026-09-01"]
                )
            self.assertEqual(rc_cmk, 0)
            cmk_line = buf_cmk.getvalue().strip()
            self.assertTrue(cmk_line.startswith('0 "Polarita ISDS w9bbdva" days_left=90;14:;7: '))

            buf_sim = io.StringIO()
            with redirect_stdout(buf_sim):
                rc_sim = isds_hlidka.main(
                    ["--state-file", str(state_path), "--simulate-days-left", "7", "--dry-run", "--json"]
                )
            self.assertEqual(rc_sim, 0)
            sim_data = json.loads(buf_sim.getvalue())
            self.assertEqual(sim_data["vysledek"]["uroven"], "t7")
            self.assertEqual(sim_data["vysledek"]["checkmk_state"], 2)

    def test_06_systemd_service_timer_a_opravneni(self) -> None:
        self.assertTrue(os.access(ISDS_PY, os.X_OK), "polarita-isds-hlidka.py musí být spustitelný")
        self.assertTrue(os.access(UPOMINKY_PY, os.X_OK), "polarita-chytre-upominky.py musí být spustitelný")

        svc = ISDS_SERVICE.read_text(encoding="utf-8")
        tmr = ISDS_TIMER.read_text(encoding="utf-8")

        self.assertIn("polarita-isds-hlidka.py", svc)
        self.assertIn("StateDirectory=polarita-isds", svc)
        self.assertIn("LoadCredentialEncrypted=brana-creds:", svc)
        self.assertIn("OnCalendar=*-*-* 06:45:00 Europe/Prague", tmr)
        self.assertIn("Persistent=true", tmr)


class TestChytreUpominky(unittest.TestCase):
    """Testy chytrých platebních upomínek a detekce podezřelých nespárovaných plateb."""

    def setUp(self) -> None:
        self.dnes = date(2026, 9, 15)

    def _faktura(self, **overrides) -> dict:
        base = {
            "cislo": "FV-2026-0012",
            "vs": "20260012",
            "castka_czk": 15000.0,
            "datum_splatnosti": (self.dnes - timedelta(days=10)).isoformat(),
            "klient_nazev": "SVJ Lipová 18",
            "klient_ico": "24681357",
            "klient_ucet": "123456789/0800",
            "spis": "POL-2026-00012",
        }
        base.update(overrides)
        return base

    def _platba(self, **overrides) -> dict:
        base = {
            "platba_id": "BANK-001",
            "vs": "20260012",
            "castka_czk": 15000.0,
            "datum_pripsani": (self.dnes - timedelta(days=4)).isoformat(),
            "protiucet": "123456789/0800",
            "nazev_platce": "SVJ Lipová 18",
            "zprava_pro_prijemce": "",
        }
        base.update(overrides)
        return base

    def test_07_damerau_levenshtein_prohozeni_cislic_a_chyby(self) -> None:
        self.assertEqual(chytre_upominky.damerau_levenshtein("20260012", "20260021"), 1)
        self.assertEqual(chytre_upominky.damerau_levenshtein("20260012", "20260019"), 1)
        self.assertEqual(chytre_upominky.damerau_levenshtein("20260012", "2026012"), 1)
        self.assertEqual(chytre_upominky.damerau_levenshtein("20260012", "20260012"), 0)
        self.assertEqual(chytre_upominky.damerau_levenshtein("", "2026"), 4)

    def test_08_preklep_vs_transpozice_zadrzi_upominku_a_vytvori_ukol_3601(self) -> None:
        faktura = self._faktura()
        platba = self._platba(vs="20260021", nazev_platce="Neznámý plátce", protiucet="999000/0100")

        res = chytre_upominky.vyhodnot_upominku(faktura, [platba], dnes=self.dnes)
        self.assertEqual(res["rozhodnuti"], "ZADRZET_K_RUCNIMU_SPAROVANI")
        self.assertFalse(res["odeslano"])
        self.assertFalse(res["vyzaduje_decisions"])
        self.assertIsNone(res["decisions_navrh"])
        self.assertEqual(res["podezrele_platby"][0]["duvod"], "VS_PREKLEP")
        self.assertIsNotNone(res["ukol_3601"])
        self.assertEqual(res["ukol_3601"]["assignee_pid"], "3601")
        self.assertEqual(res["ukol_3601"]["predavka_pro"], "ORG-UOL")

    def test_09_preklep_vs_jedna_chybna_cislice_a_vs_ve_zprave(self) -> None:
        faktura = self._faktura()
        platba_1_cislice = self._platba(
            platba_id="BANK-002",
            vs="20260019",
            nazev_platce="Jiný účet",
            protiucet="111222/0300",
        )
        res1 = chytre_upominky.vyhodnot_upominku(faktura, [platba_1_cislice], dnes=self.dnes)
        self.assertEqual(res1["rozhodnuti"], "ZADRZET_K_RUCNIMU_SPAROVANI")
        self.assertEqual(res1["podezrele_platby"][0]["duvod"], "VS_PREKLEP")

        platba_ve_zprave = self._platba(
            platba_id="BANK-003",
            vs="",
            nazev_platce="Jiný účet",
            protiucet="111222/0300",
            zprava_pro_prijemce="Uhrada faktury 20260012 dekuji",
        )
        res2 = chytre_upominky.vyhodnot_upominku(faktura, [platba_ve_zprave], dnes=self.dnes)
        self.assertEqual(res2["rozhodnuti"], "ZADRZET_K_RUCNIMU_SPAROVANI")
        self.assertEqual(res2["podezrele_platby"][0]["duvod"], "VS_PREKLEP")

    def test_10_castecna_platba_zadrzi_upominku(self) -> None:
        faktura = self._faktura(castka_czk=20000.0)
        platba = self._platba(castka_czk=8000.0)

        res = chytre_upominky.vyhodnot_upominku(faktura, [platba], dnes=self.dnes)
        self.assertEqual(res["rozhodnuti"], "ZADRZET_K_RUCNIMU_SPAROVANI")
        self.assertEqual(res["podezrele_platby"][0]["duvod"], "CASTECNA_PLATBA")
        self.assertFalse(res["odeslano"])
        self.assertIsNotNone(res["ukol_3601"])

    def test_11_jiny_ucet_platce_zadrzi_upominku(self) -> None:
        faktura = self._faktura(klient_ucet="123456789/0800")
        platba = self._platba(
            protiucet="777888999/2010",
            nazev_platce="Jan Novák — soukromý účet jednatele",
            castka_czk=15000.0,
            vs="20260012",
        )

        res = chytre_upominky.vyhodnot_upominku(faktura, [platba], dnes=self.dnes)
        self.assertEqual(res["rozhodnuti"], "ZADRZET_K_RUCNIMU_SPAROVANI")
        self.assertEqual(res["podezrele_platby"][0]["duvod"], "JINY_UCET_PLATCE")
        self.assertFalse(res["odeslano"])

    def test_12_shoda_castky_a_platce_bez_vs_zadrzi_upominku(self) -> None:
        faktura = self._faktura(klient_ucet=None)
        platba_nazev = self._platba(
            platba_id="BANK-010",
            vs="",
            protiucet="444555666/0100",
            nazev_platce="SVJ Lipova 18",
        )
        res_nazev = chytre_upominky.vyhodnot_upominku(faktura, [platba_nazev], dnes=self.dnes)
        self.assertEqual(res_nazev["rozhodnuti"], "ZADRZET_K_RUCNIMU_SPAROVANI")
        self.assertEqual(res_nazev["podezrele_platby"][0]["duvod"], "SHODA_CASTKY_A_PLATCE")

        platba_reg = self._platba(
            platba_id="BANK-011",
            vs="99999999",
            protiucet="444555666/0100",
            nazev_platce="Účetní centrum",
            zprava_pro_prijemce="Platba za partnera 24681357",
        )
        res_reg = chytre_upominky.vyhodnot_upominku(faktura, [platba_reg], dnes=self.dnes)
        self.assertEqual(res_reg["rozhodnuti"], "ZADRZET_K_RUCNIMU_SPAROVANI")
        self.assertEqual(res_reg["podezrele_platby"][0]["duvod"], "SHODA_CASTKY_A_PLATCE")

    def test_13_faktura_ve_splatnosti_a_toleranci_neposila_upominku(self) -> None:
        faktura_v_toleranci = self._faktura(datum_splatnosti=(self.dnes - timedelta(days=3)).isoformat())
        res = chytre_upominky.vyhodnot_upominku(faktura_v_toleranci, [], dnes=self.dnes, tolerance_dnu=3)
        self.assertEqual(res["rozhodnuti"], "NEPOSILAT_V_LHUTE")
        self.assertFalse(res["vyzaduje_decisions"])
        self.assertFalse(res["odeslano"])
        self.assertIsNone(res["ukol_3601"])
        self.assertIsNone(res["decisions_navrh"])

    def test_14_skutecny_neplatic_vytvori_navrh_do_decisions_a_nikdy_neodesila_naprimo(self) -> None:
        faktura = self._faktura()
        cizi_platba = self._platba(
            vs="88887777",
            castka_czk=4200.0,
            protiucet="999111222/0300",
            nazev_platce="Zcela jiná firma Alfa s.r.o.",
        )

        res = chytre_upominky.vyhodnot_upominku(faktura, [cizi_platba], dnes=self.dnes)
        self.assertEqual(res["rozhodnuti"], "NAVRH_DO_DECISIONS")
        self.assertTrue(res["vyzaduje_decisions"])
        self.assertFalse(res["odeslano"])
        self.assertIsNotNone(res["decisions_navrh"])
        self.assertTrue(res["decisions_navrh"]["mutation_confirm"])
        self.assertFalse(res["decisions_navrh"]["odeslano"])
        self.assertEqual(res["decisions_navrh"]["predavka_pro"], "ORG-UOL")

    def test_15_zpracuj_davku_upominek_s_mock_decisions_a_task_callbacky(self) -> None:
        faktury = [
            self._faktura(cislo="FV-2026-0012", vs="20260012"),
            self._faktura(
                cislo="FV-2026-0088",
                vs="20260088",
                castka_czk=9800.0,
                klient_nazev="Neplatič Beta s.r.o.",
                klient_ico="98765432",
                klient_ucet="333222111/0100",
            ),
            self._faktura(
                cislo="FV-2026-0025",
                vs="20260025",
                datum_splatnosti=(self.dnes - timedelta(days=1)).isoformat(),
            ),
        ]
        platby = [self._platba(vs="20260021")]

        created_tasks: list[dict] = []
        submitted_decisions: list[dict] = []

        def fake_task(ukol):
            created_tasks.append(dict(ukol))
            return {"task_id": 101}

        def fake_decisions(navrh):
            submitted_decisions.append(dict(navrh))
            return {"approval_id": "dec-2026-001"}

        res = chytre_upominky.zpracuj_davku_upominek(
            faktury,
            platby,
            dnes=self.dnes,
            dry_run=False,
            submit_decisions_fn=fake_decisions,
            create_task_fn=fake_task,
        )
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["counts"], {"zadrzene": 1, "do_decisions": 1, "v_lhute": 1})
        self.assertEqual(len(created_tasks), 1)
        self.assertEqual(created_tasks[0]["faktura_cislo"], "FV-2026-0012")
        self.assertEqual(len(submitted_decisions), 1)
        self.assertEqual(submitted_decisions[0]["proposal"]["faktura_cislo"], "FV-2026-0088")
        self.assertTrue(submitted_decisions[0]["mutation_confirm"])
        self.assertFalse(submitted_decisions[0]["odeslano"])

    def test_16_cli_demo_dod_dry_run_json(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = chytre_upominky.main(["--demo-dod", "--dry-run", "--json", "--today", "2026-09-15"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["counts"], {"zadrzene": 1, "do_decisions": 1, "v_lhute": 1})
        self.assertEqual(data["zadrzene"][0]["podezrele_platby"][0]["duvod"], "VS_PREKLEP")


if __name__ == "__main__":
    unittest.main()
