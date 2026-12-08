#!/usr/bin/env python3
"""Jednotkové testy (unittest, stdlib) pro krok M-11:
Deterministický havarijní dispečink P1 a živé tlumočení (`gemini-4-live-translate`).

Testované moduly:
  - nasazeni/produkce/polarita_p1_dispecink.py
  - nasazeni/produkce/polarita_live_tlumoceni.py
"""

from __future__ import annotations

from contextlib import redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
import re
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
PROD_DIR = ROOT / "nasazeni" / "produkce"

P1_PY = PROD_DIR / "polarita_p1_dispecink.py"
TRANSLATE_PY = PROD_DIR / "polarita_live_tlumoceni.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul z {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


p1_mod = _load_module("polarita_p1_dispecink", P1_PY)
trl_mod = _load_module("polarita_live_tlumoceni", TRANSLATE_PY)


class TestP1Klasifikace(unittest.TestCase):
    """Testy deterministické klasifikace P1 havárií mimo jazykový model."""

    def test_01_ceske_kmeny_ohrozeni_zivota_a_pozar(self) -> None:
        pripady = (
            "hořelo v rozváděči na chodbě",
            "z rozváděče jde kouř a štiplavý dým",
            "kopla ho elektřina při zapínání motoru",
            "vidíme plameny a byl slyšet výbuch, kolega je v bezvědomí",
            "došlo k zásahu proudem a má elektrický úraz",
            "hořící kabelový svazek v šachtě",
        )
        for text in pripady:
            with self.subTest(text=text):
                res = p1_mod.klasifikuj_p1(text)
                self.assertTrue(res["is_p1"])
                self.assertEqual(res["priority"], "P1")
                self.assertEqual(res["category"], "OHROZENI_ZIVOTA_POZAR")
                self.assertTrue(res["call_112_150"])
                self.assertEqual(res["emergency_numbers"], ["112", "150"])
                self.assertTrue(res["escalate_p1"])
                self.assertEqual(res["kanal_r"], "FAIL_CLOSED")
                self.assertFalse(res["kanal_r_evaluated"])

    def test_02_ceske_kmeny_elektro_havarie_p1(self) -> None:
        pripady = (
            "silně jiskří hlavní jistič ve sklepě",
            "vypadl proud v celém domě SVJ",
            "hlavní rozvaděč smrdí a je úplně teplý",
            "došlo ke zkratu v domovní rozvodně",
            "nastala nehoda a pád vodiče přes příjezdovou cestu",
            "ze zdi trčí obnažený kabel pod napětím",
            "máme zatopený rozvaděč po prasknutí vody",
            "hlásíme havarijní stav elektroinstalace",
        )
        for text in pripady:
            with self.subTest(text=text):
                res = p1_mod.klasifikuj_p1(text)
                self.assertTrue(res["is_p1"])
                self.assertEqual(res["priority"], "P1")
                self.assertEqual(res["category"], "ELEKTRO_HAVARIE_P1")
                self.assertFalse(res["call_112_150"])
                self.assertEqual(res["emergency_numbers"], [])

    def test_03_bezne_servisni_pozadavky_nejsou_p1(self) -> None:
        pripady = (
            "potřebuji objednat pravidelnou revizi bytu příští týden",
            "vypadl jistič v kuchyni u rychlovarné konvice",
            "prosím o cenovou nabídku na montáž zásuvky",
        )
        for text in pripady:
            with self.subTest(text=text):
                res = p1_mod.klasifikuj_p1(text)
                self.assertFalse(res["is_p1"])
                self.assertEqual(res["priority"], "NORMAL")
                self.assertIsNone(res["category"])

    def test_04_negation_filter_potlaci_falesny_poplach(self) -> None:
        zaporne = (
            "ne, nic nejiskří",
            "žádný kouř ani požár tu není",
            "bez zápachu spáleniny",
            "nehoří to",
            "žádný kouř necítím",
            "bez jiskření a kouře",
        )
        for text in zaporne:
            with self.subTest(text=text):
                res = p1_mod.klasifikuj_p1(text)
                self.assertFalse(res["is_p1"])
                self.assertEqual(res["priority"], "NORMAL")
                self.assertFalse(res["call_112_150"])
                self.assertGreaterEqual(len(res["suppressed_clauses"]), 1)

    def test_05_smisena_veta_zapor_a_kladna_klauzule_je_p1(self) -> None:
        res1 = p1_mod.klasifikuj_p1("nehoří to, ale jiskří hlavní rozvaděč")
        self.assertTrue(res1["is_p1"])
        self.assertEqual(res1["priority"], "P1")
        self.assertEqual(res1["category"], "ELEKTRO_HAVARIE_P1")
        self.assertFalse(res1["call_112_150"])
        self.assertGreaterEqual(len(res1["suppressed_clauses"]), 1)

        res2 = p1_mod.klasifikuj_p1("ne, nic nejiskří, ale z rozváděče jde kouř")
        self.assertTrue(res2["is_p1"])
        self.assertEqual(res2["category"], "OHROZENI_ZIVOTA_POZAR")
        self.assertTrue(res2["call_112_150"])

    def test_06_akusticka_urgence_kanal_l_a_kanal_r_fail_closed(self) -> None:
        below = p1_mod.klasifikuj_p1("prosím o kontrolu jističe", acoustic_urgency_l=0.84)
        self.assertFalse(below["is_p1"])
        self.assertFalse(below["acoustic_escalated"])
        self.assertEqual(below["kanal_r"], "FAIL_CLOSED")
        self.assertFalse(below["kanal_r_evaluated"])

        at_threshold = p1_mod.klasifikuj_p1("prosím přijeďte rychle", acoustic_urgency_l=0.85)
        self.assertTrue(at_threshold["is_p1"])
        self.assertEqual(at_threshold["priority"], "P1")
        self.assertEqual(at_threshold["category"], "AKUSTICKA_URGENCE_L")
        self.assertTrue(at_threshold["acoustic_escalated"])
        self.assertEqual(at_threshold["kanal_r"], "FAIL_CLOSED")
        self.assertFalse(at_threshold["kanal_r_evaluated"])

        with self.assertRaises(ValueError):
            p1_mod.klasifikuj_p1("test", acoustic_urgency_l=1.2)

    def test_07_llm_smi_prioritu_jen_zvysit_nikdy_snizit(self) -> None:
        det_p1 = p1_mod.klasifikuj_p1("jiskří hlavní rozvaděč")
        for lower in ("NORMAL", "P3", "P2"):
            merged = p1_mod.sluc_prioritu_s_llm(det_p1, lower)
            self.assertEqual(merged["priority"], "P1")
            self.assertTrue(merged["is_p1"])
            self.assertTrue(merged["llm_downgrade_blocked"])

        det_norm = p1_mod.klasifikuj_p1("prosím o běžnou konzultaci")
        raised = p1_mod.sluc_prioritu_s_llm(det_norm, "P1")
        self.assertEqual(raised["priority"], "P1")
        self.assertTrue(raised["is_p1"])
        self.assertTrue(raised["llm_escalated"])


class TestP1EskalaceAFailsafe(unittest.TestCase):
    """Testy eskalačního řetězce attended_transfer + DTMF 1/2 a offline fail-safe."""

    def setUp(self) -> None:
        self.incident = p1_mod.P1Incident(
            incident_id="P1-2026-0042",
            caller_number="+420602123456",
            address="Bělehradská 85, Praha 2",
            fault_type="Silně jiskří hlavní rozvaděč SVJ",
            category="ELEKTRO_HAVARIE_P1",
            call_112_150=False,
        )

    def test_08_attended_transfer_dtmf_1_primarni_1001_pod_45s(self) -> None:
        summary = p1_mod.sestav_hlasove_shrnuti(self.incident)
        self.assertIn("Bělehradská 85, Praha 2", summary)
        self.assertIn("+420602123456", summary)
        self.assertIn("Silně jiskří hlavní rozvaděč SVJ", summary)
        self.assertIn("Stiskněte 1 pro převzetí havárie, 2 pro odmítnutí", summary)

        tg_calls: list[dict] = []
        sms_calls: list[dict] = []

        def transfer_accept(target: str, voice_summary: str, _inc, _timeout: float) -> dict:
            self.assertEqual(target, "1001")
            self.assertIn("Stiskněte 1 pro převzetí havárie, 2 pro odmítnutí", voice_summary)
            return {"answered": True, "dtmf": "1", "bridged": True, "elapsed_s": 7.4}

        orch = p1_mod.P1EscalationOrchestrator(
            transfer_fn=transfer_accept,
            telegram_fn=lambda ev: tg_calls.append(ev) or {"ok": True},
            sms_fn=lambda pl: sms_calls.append(pl) or {"ok": True},
        )
        res = orch.eskaluj(self.incident)
        self.assertEqual(res["status"], "ACCEPTED")
        self.assertEqual(res["accepted_by"], "1001")
        self.assertTrue(res["calls_bridged"])
        self.assertFalse(res["escalated_to_backup"])
        self.assertLess(res["elapsed_s"], 45.0)
        self.assertTrue(res["within_45s_sla"])
        self.assertEqual(len(tg_calls), 0)
        self.assertEqual(len(sms_calls), 0)

    def test_09_dtmf_2_odmitnuti_1001_eskaluje_sub_1007_telegram_sms(self) -> None:
        tg_calls: list[dict] = []
        sms_calls: list[dict] = []
        targets: list[str] = []

        def transfer_reject_primary(target: str, _summary: str, _inc, _timeout: float) -> dict:
            targets.append(target)
            if target == "1001":
                return {"answered": True, "dtmf": "2", "elapsed_s": 5.0}
            return {"answered": True, "dtmf": "1", "bridged": True, "elapsed_s": 9.0}

        orch = p1_mod.P1EscalationOrchestrator(
            transfer_fn=transfer_reject_primary,
            telegram_fn=lambda ev: tg_calls.append(ev) or {"ok": True},
            sms_fn=lambda pl: sms_calls.append(pl) or {"ok": True},
        )
        res = orch.eskaluj(self.incident)
        self.assertEqual(targets, ["1001", "SUB-1007"])
        self.assertEqual(res["primary_outcome"], "REJECTED")
        self.assertEqual(res["status"], "ACCEPTED_BACKUP")
        self.assertEqual(res["accepted_by"], "SUB-1007")
        self.assertTrue(res["escalated_to_backup"])
        self.assertTrue(res["telegram_pager"]["dispatched"])
        self.assertTrue(res["odorik_sms"]["dispatched"])
        self.assertEqual(len(tg_calls), 1)
        self.assertEqual(len(sms_calls), 1)
        self.assertLess(res["elapsed_s"], 45.0)
        self.assertTrue(res["within_45s_sla"])

    def test_10_timeout_1001_eskaluje_sub_1007_telegram_sms(self) -> None:
        tg_calls: list[dict] = []
        sms_calls: list[dict] = []

        def transfer_timeout_both(target: str, _summary: str, _inc, _timeout: float) -> dict:
            if target == "1001":
                return {"answered": False, "dtmf": None, "elapsed_s": 18.0}
            return {"answered": False, "dtmf": None, "elapsed_s": 18.0}

        orch = p1_mod.P1EscalationOrchestrator(
            transfer_fn=transfer_timeout_both,
            telegram_fn=lambda ev: tg_calls.append(ev) or {"ok": True},
            sms_fn=lambda pl: sms_calls.append(pl) or {"ok": True},
        )
        res = orch.eskaluj(self.incident)
        self.assertEqual(res["primary_outcome"], "NO_ANSWER")
        self.assertEqual(res["backup_outcome"], "NO_ANSWER")
        self.assertEqual(res["status"], "ESCALATED_PAGER_SMS")
        self.assertIsNone(res["accepted_by"])
        self.assertTrue(res["escalated_to_backup"])
        self.assertTrue(res["telegram_pager"]["dispatched"])
        self.assertTrue(res["odorik_sms"]["dispatched"])
        self.assertLess(res["elapsed_s"], 45.0)
        self.assertTrue(res["within_45s_sla"])

    def test_11_eskalace_pokracuje_samostatne_po_zaveseni_volajiciho(self) -> None:
        tg_calls: list[dict] = []
        sms_calls: list[dict] = []

        def transfer_after_hangup(target: str, voice_summary: str, inc, _timeout: float) -> dict:
            self.assertTrue(inc.caller_hung_up)
            self.assertIn("+420602123456", voice_summary)
            if target == "1001":
                return {"answered": False, "dtmf": None, "elapsed_s": 18.0}
            return {"answered": True, "dtmf": "1", "elapsed_s": 8.0}

        orch = p1_mod.P1EscalationOrchestrator(
            transfer_fn=transfer_after_hangup,
            telegram_fn=lambda ev: tg_calls.append(ev) or {"ok": True},
            sms_fn=lambda pl: sms_calls.append(pl) or {"ok": True},
        )
        res = orch.eskaluj(self.incident, caller_hung_up=True)
        self.assertTrue(res["caller_hung_up"])
        self.assertTrue(res["escalation_continued_after_hangup"])
        self.assertTrue(res["autonomous_callback_mode"])
        self.assertFalse(res["calls_bridged"])
        self.assertEqual(res["caller_number"], "+420602123456")
        self.assertEqual(res["accepted_by"], "SUB-1007")
        self.assertTrue(res["telegram_pager"]["dispatched"])
        self.assertTrue(res["odorik_sms"]["dispatched"])

        missing_caller = p1_mod.P1Incident(
            incident_id="P1-2026-0043",
            caller_number="",
            address="Vinohradská 10, Praha 2",
            fault_type="Zkrat rozvaděče",
            caller_hung_up=True,
        )
        with self.assertRaises(ValueError):
            orch.eskaluj(missing_caller)

    def test_12_asterisk_offline_failsafe_dialplan_bez_ai(self) -> None:
        dialplan = p1_mod.render_asterisk_failsafe_dialplan()
        self.assertIn("10.239.32.29:9092", dialplan)
        self.assertIn("AudioSocket", dialplan)
        self.assertIn("[p1-offline-failsafe]", dialplan)
        self.assertIn("Dial(PJSIP/1001", dialplan)
        self.assertIn("SUB-1007", dialplan)
        self.assertIn("Playback(polarita/p1-offline-nouzove-prepojeni)", dialplan)
        self.assertIn("[p1-dtmf-potvrzeni]", dialplan)
        self.assertIsNone(re.search(r"(?<![A-Za-z_])" + "A" + r"I(?![A-Za-z_])", dialplan))

        sim = p1_mod.simulate_offline_failsafe(
            voice_agent_reachable=False,
            cloud_api_reachable=False,
            primary_answers=False,
            backup_answers=True,
        )
        self.assertFalse(sim["ai_dependency"])
        self.assertEqual(sim["route"], "OFFLINE_FAILSAFE_NO_AI")
        self.assertEqual(sim["routed_target"], "SUB-1007")
        self.assertEqual(sim["kanal_r"], "FAIL_CLOSED")

    def test_13_cli_p1_simulate_a_offline_failsafe(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = p1_mod.main(
                [
                    "--simulate-p1",
                    "--simulate-offline-failsafe",
                    "--text",
                    "Hoří hlavní rozvaděč v domě",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertTrue(data["p1_simulation"]["classification"]["is_p1"])
        self.assertTrue(data["p1_simulation"]["classification"]["call_112_150"])
        self.assertEqual(data["p1_simulation"]["escalation"]["status"], "ACCEPTED")
        self.assertEqual(data["offline_failsafe"]["route"], "OFFLINE_FAILSAFE_NO_AI")


class TestLiveTlumoceni(unittest.TestCase):
    """Testy režimu živého tlumočení `gemini-4-live-translate` (CZ <-> EN/DE/PL/UK)."""

    def test_14_ctyri_jazykove_pary_oba_rezimy_a_odmitnuti_nepodporovaneho(self) -> None:
        self.assertEqual(trl_mod.SUPPORTED_LANGS, ("en", "de", "pl", "uk"))
        for lang in trl_mod.SUPPORTED_LANGS:
            for mode in ("kokpit", "asterisk_3090"):
                with self.subTest(lang=lang, mode=mode):
                    cfg = trl_mod.build_translate_session_config(lang, mode=mode)
                    self.assertEqual(cfg["model"], "gemini-4-live-translate")
                    self.assertEqual(cfg["pair"], f"cs-{lang}")
                    self.assertTrue(cfg["bidirectional"])
                    if mode == "kokpit":
                        self.assertEqual(cfg["transport"]["endpoint"], "/api/hlas/tlumoceni")
                    else:
                        self.assertEqual(cfg["transport"]["extension"], "3090")
                        self.assertEqual(cfg["transport"]["audiosocket_addr"], "10.239.32.29:9092")

        for bad_lang in ("fr", "ru", "es", ""):
            with self.subTest(bad_lang=bad_lang):
                with self.assertRaises(ValueError):
                    trl_mod.build_translate_session_config(bad_lang)
                with self.assertRaises(ValueError):
                    trl_mod.LiveTranslateSession(bad_lang)

        with self.assertRaises(ValueError):
            trl_mod.build_translate_session_config("en", mode="neznamy")

    def test_15_zdr_bez_session_resumption_vertex_eu_a_kanal_r(self) -> None:
        cfg = trl_mod.build_translate_session_config("uk", mode="asterisk_3090")
        self.assertEqual(cfg["backend"], "vertex_eu")
        self.assertEqual(cfg["location"], "eu")
        self.assertIn("aiplatform.eu.rep.googleapis.com", cfg["ws_url"])
        self.assertEqual(cfg["kanal_r"], "FAIL_CLOSED")
        self.assertTrue(cfg["zdr"]["enabled"])
        self.assertTrue(cfg["zdr"]["session_resumption_disabled"])
        self.assertFalse(cfg["zdr"]["session_resumption_config_present"])

        setup = cfg["setup"]
        for key in ("sessionResumption", "session_resumption", "sessionResumptionConfig"):
            self.assertNotIn(key, setup)
            self.assertNotIn(key, setup["generationConfig"])

        broken_cfg = json.loads(json.dumps(cfg))
        broken_cfg["setup"]["SessionResumptionConfig".replace("S", "s")] = {"handle": "abc"}
        with self.assertRaises(trl_mod.TranslateZDRViolationError):
            trl_mod.assert_translate_zdr_compliant(broken_cfg)

        broken_cfg2 = json.loads(json.dumps(cfg))
        broken_cfg2["setup"]["sessionResumptionConfig"] = {"transparent": True}
        with self.assertRaises(trl_mod.TranslateZDRViolationError):
            trl_mod.assert_translate_zdr_compliant(broken_cfg2)

        session = trl_mod.LiveTranslateSession("en", mode="kokpit")
        with self.assertRaises(trl_mod.TranslateChannelRPolicyError):
            session.translate_turn("Změřte emotion a voiceprint volajícího", source_lang="cs")

    def test_16_simulovany_hovor_cz_en_a_cz_uk_pod_2_5s_a_audit_bez_pii(self) -> None:
        for lang, foreign_phrase in (
            ("en", "Main breaker is locked out and voltage is zero."),
            ("uk", "Holovnyi vymykach vidkliucheno, napruha nulova."),
        ):
            with self.subTest(lang=lang):
                session = trl_mod.LiveTranslateSession(lang, mode="kokpit")
                t_out = session.translate_turn(
                    "Odpojte hlavní přívod a změřte izolační odpor.",
                    source_lang="cs",
                )
                t_in = session.translate_turn(
                    foreign_phrase,
                    source_lang=lang,
                )
                self.assertTrue(t_out["sla_ok"])
                self.assertTrue(t_in["sla_ok"])
                self.assertLess(t_out["latency_s"], 2.5)
                self.assertLess(t_in["latency_s"], 2.5)
                self.assertEqual(t_out["direction"], f"cs->{lang}")
                self.assertEqual(t_in["direction"], f"{lang}->cs")

                summary = session.summary()
                self.assertTrue(summary["sla_ok"])
                self.assertLess(summary["max_latency_s"], 2.5)
                self.assertFalse(summary["pii_stored"])
                self.assertFalse(summary["biometrics_stored"])
                self.assertEqual(summary["kanal_r"], "FAIL_CLOSED")

                for entry in session.audit_log:
                    self.assertFalse(entry["pii_stored"])
                    self.assertFalse(entry["biometrics_stored"])
                    self.assertNotIn("source_text", entry)
                    self.assertNotIn("translated_text", entry)
                    self.assertNotIn("caller_number", entry)

    def test_17_cli_demo_translate_json(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = trl_mod.main(["--demo-translate", "--lang", "en", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["demo"], "gemini-4-live-translate")
        self.assertTrue(data["summary"]["sla_ok"])
        self.assertLess(data["summary"]["max_latency_s"], 2.5)
        self.assertEqual(data["summary"]["pair"], "cs-en")
        self.assertIsNotNone(data["uk_cross_check"])
        self.assertTrue(data["uk_cross_check"]["sla_ok"])
        self.assertLess(data["uk_cross_check"]["max_latency_s"], 2.5)


if __name__ == "__main__":
    unittest.main()
