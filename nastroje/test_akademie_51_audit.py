#!/usr/bin/env python3
"""Komplexní regresní testy oprav Polarita 5.1 (Wave F — F-2: auditní body 6, 7, 8, 10, 12).

Ověřované oblasti:
  - Bod 6 (P0): Výpočet procent z bodů/odpovědí a blokování rozporných dat v akademie_doklady.py + šablonách.
  - Bod 7 (P1): Lhůta pravidelné revize v mokrých prostorech (1 rok, souběh nejkratší, řád preventivní údržby až 2x).
  - Bod 8 (P1): Pořadí kroků první pomoci dle České resuscitační rady (bezpečnost -> vědomí -> 155 -> dýchání s operátorem).
  - Bod 10 (P1): Odlišné papírové varianty A/B, obnova zastaralých položek a manifest pro kontrolu garanta.
  - Bod 12 (P1): Zobrazení procent studentovi (reviewmaxmarks), oddělené neomezené procvičování, veřejné QR ověření a idempotentní kalendář.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PROD_DIR = ROOT / "nasazeni" / "produkce"
SABLONY_DIR = PROD_DIR / "akademie-sablony"
TEST_AKAD_DIR = ROOT / "nasazeni" / "test" / "akademie"

DOKLADY_PATH = PROD_DIR / "akademie_doklady.py"
DATA_JSON_PATH = PROD_DIR / "akademie-kurzy-data.json"
PROVISION_PHP_PATH = PROD_DIR / "akademie-napln-kurzy.php"
PROTOKOL_TYP_PATH = SABLONY_DIR / "protokol_komise.typ"
OSVEDCENI_TYP_PATH = SABLONY_DIR / "osvedceni_zpusobilost.typ"
KOMISE_PHP_PATH = TEST_AKAD_DIR / "komise.php"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul z {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


akademie_doklady = _load_module("akademie_doklady_51", DOKLADY_PATH)


class TestAuditItem06CommissionProtocolMath(unittest.TestCase):
    """Auditní bod 6 (P0): výpočet procent z dosažených bodů a blokování rozporných hodnot."""

    def _base_protocol_payload(self, **overrides: object) -> dict[str, object]:
        payload: dict[str, object] = {
            "druh": "elektrotechnik",
            "kurz": "Elektrotechnik (E2A)",
            "spis": "POL-2027-00051",
            "cislo_protokolu": "PROT-2027-00051",
            "cislo_osvedceni": "AKAD-2027-00051",
            "jmeno": "Jan",
            "prijmeni": "Zkoušený",
            "ucastnik_kod": "UC-2027-051",
            "provedeno": "2027-01-14",
            "predseda": "Václav Šercl (1001)",
            "clen_1": "Martin Pokorný (3404)",
            "clen_2": "Lukáš Král (3403)",
            "predpoklad_vzdelani": True,
            "predpoklad_praxe": True,
            "predpoklad_zdravotni": True,
            "ustni_okruhy": ["Ochrana před úrazem elektrickým proudem"],
            "ustni_vysledek": "Prospěl",
            "ustni_hodnoceni": "Prospěl — správné postupy.",
            "celkovy_vyrok": "PROSPĚL",
            "overil_komisar": "Martin Pokorný (3404)",
        }
        payload.update(overrides)
        return payload

    def test_15_of_20_with_manual_80_pct_is_blocked(self) -> None:
        """Reprodukce auditu: 15/20 + ručně zapsaných 80 % musí vyvolat DocumentValidationError."""
        for key in ("skore_pct", "pisemna_skore_pct"):
            with self.subTest(score_field=key):
                payload = self._base_protocol_payload(
                    spravne_odpovedi=15,
                    celkem_otazek=20,
                    **{key: 80},
                )
                with self.assertRaises(akademie_doklady.DocumentValidationError) as ctx:
                    akademie_doklady.build_document_context(payload, template_kind="protokol")
                self.assertIn("75", str(ctx.exception))

        # Musí být zablokováno i pro osvědčení a zápis osoby poučené.
        osv_payload = self._base_protocol_payload(spravne_odpovedi=15, celkem_otazek=20, skore_pct=80)
        with self.assertRaises(akademie_doklady.DocumentValidationError):
            akademie_doklady.build_document_context(osv_payload, template_kind="osvedceni")

        zapis_payload = {
            "druh": "pouceni",
            "spis": "POL-2027-00052",
            "cislo_zapisu": "ZAP-2027-00052",
            "jmeno": "Eva",
            "prijmeni": "Poučená",
            "ucastnik_kod": "UC-2027-052",
            "provedeno": "2027-01-14",
            "skolitel": "Martin Pokorný (3404)",
            "spravne_odpovedi": 11,
            "celkem_otazek": 15,
            "skore_pct": 80,
            "celkovy_vyrok": "PROSPĚL",
        }
        with self.assertRaises(akademie_doklady.DocumentValidationError):
            akademie_doklady.build_document_context(zapis_payload, template_kind="zapis")

    def test_15_of_20_can_never_produce_prospel_and_16_of_20_is_exact_80(self) -> None:
        """15/20 = 75 % nesmí nikdy dát PROSPĚL; 16/20 = 80 % projde a spočítá platnost +3 roky."""
        fail_attempt = self._base_protocol_payload(spravne_odpovedi=15, celkem_otazek=20)
        with self.assertRaises(akademie_doklady.DocumentValidationError):
            akademie_doklady.build_document_context(fail_attempt, template_kind="protokol")

        # 15/20 s výrokem NEPROSPĚL projde bez platnosti do.
        fail_record = self._base_protocol_payload(
            spravne_odpovedi=15,
            celkem_otazek=20,
            celkovy_vyrok="NEPROSPĚL",
        )
        ctx_fail = akademie_doklady.build_document_context(fail_record, template_kind="protokol")
        self.assertEqual(ctx_fail["skore_pct"], 75)
        self.assertEqual(ctx_fail["pisemna_skore_pct"], 75)
        self.assertEqual(ctx_fail["pisemna_body_dosazene"], 15)
        self.assertEqual(ctx_fail["pisemna_body_max"], 20)
        self.assertNotIn("platnost_do", ctx_fail)

        # 16/20 = přesně 80 % -> PROSPĚL a platnost +3 roky.
        pass_record = self._base_protocol_payload(spravne_odpovedi=16, celkem_otazek=20)
        ctx_pass = akademie_doklady.build_document_context(pass_record, template_kind="protokol")
        self.assertEqual(ctx_pass["skore_pct"], 80)
        self.assertEqual(ctx_pass["pisemna_skore_pct"], 80)
        self.assertEqual(ctx_pass["pisemna_body_dosazene"], 16)
        self.assertEqual(ctx_pass["pisemna_body_max"], 20)
        self.assertEqual(ctx_pass["platnost_do"], "2030-01-14")

    def test_weighted_points_support_and_mismatch_blocking(self) -> None:
        """Vážený test počítá procenta z ověřených vah archu a blokuje jednobodový i vážený rozpor."""
        # 1. Jednobodový arch (bez explicitních vah): 16/20 bodů + 15/20 správných MUSÍ být zablokováno!
        unit_contradiction = self._base_protocol_payload(
            pisemna_body_dosazene=16,
            pisemna_body_max=20,
            spravne_odpovedi=15,
            celkem_otazek=20,
            skore_pct=80,
        )
        with self.assertRaises(akademie_doklady.DocumentValidationError) as ctx_unit:
            akademie_doklady.build_document_context(unit_contradiction, template_kind="protokol")
        self.assertIn("jednobodového archu", str(ctx_unit.exception))

        # 2. Samotné procento bez počtů na protokolu komise MUSÍ být zablokováno!
        bare_pct = self._base_protocol_payload(skore_pct=80)
        with self.assertRaises(akademie_doklady.DocumentValidationError) as ctx_bare:
            akademie_doklady.build_document_context(bare_pct, template_kind="protokol")
        self.assertIn("samotné procento bez počtů", str(ctx_bare.exception))

        # 3. Vážený test bez předaných vah archu (24/30 bodů vs 15/20 správných) MUSÍ být zablokován!
        unverified_weighted = self._base_protocol_payload(
            pisemna_body_dosazene=24,
            pisemna_body_max=30,
            spravne_odpovedi=15,
            celkem_otazek=20,
            skore_pct=80,
        )
        with self.assertRaises(akademie_doklady.DocumentValidationError):
            akademie_doklady.build_document_context(unverified_weighted, template_kind="protokol")

        # 4. Vážený test S konkrétními vahami archu (10x2 b. + 10x1 b. = 30 b.; 16/20 = 80 % správných i 24/30 = 80 % bodů) -> projde!
        weights_30 = [2] * 10 + [1] * 10
        weighted_ok = self._base_protocol_payload(
            pisemna_body_dosazene=24,
            pisemna_body_max=30,
            spravne_odpovedi=16,
            celkem_otazek=20,
            arch_vahy=weights_30,
            arch_verze="2027-01-r2",
            arch_varianta="A",
            skore_pct=80,
        )
        ctx_w = akademie_doklady.build_document_context(weighted_ok, template_kind="protokol")
        self.assertEqual(ctx_w["skore_pct"], 80)
        self.assertEqual(ctx_w["pisemna_body_dosazene"], 24)
        self.assertEqual(ctx_w["pisemna_body_max"], 30)
        self.assertEqual(ctx_w["spravne_odpovedi"], 16)
        self.assertEqual(ctx_w["celkem_otazek"], 20)
        self.assertEqual(ctx_w["arch_rezim"], "vazeny")
        self.assertEqual(ctx_w["platnost_do"], "2030-01-14")

        # 5. Nemožný součet u váženého archu: 15/20 nemůže dát 28/30 (max pro 15 správných je 25) ani 18/30 (min 20) ani 24.5!
        for bad_pts, bad_pct in ((28, 93.33), (18, 60), (24.5, 81.67)):
            with self.subTest(impossible_weighted_points=bad_pts):
                imp = self._base_protocol_payload(
                    pisemna_body_dosazene=bad_pts,
                    pisemna_body_max=30,
                    spravne_odpovedi=15,
                    celkem_otazek=20,
                    arch_vahy=weights_30,
                    skore_pct=bad_pct,
                    celkovy_vyrok="PROSPĚL" if bad_pct >= 80 else "NEPROSPĚL",
                )
                with self.assertRaises(akademie_doklady.DocumentValidationError):
                    akademie_doklady.build_document_context(imp, template_kind="protokol")

        # 6. Vyhodnocení přímo z odpovědního archu (arch_odpovedi) s přesnými vahami projde (>= 80 % správných i bodů) a blokuje jakýkoli rozpor.
        sheet_ok = self._base_protocol_payload(
            arch_odpovedi=[{"spravne": True, "vaha": 2}] * 8
            + [{"spravne": False, "vaha": 2}] * 2
            + [{"spravne": True, "vaha": 1}] * 8
            + [{"spravne": False, "vaha": 1}] * 2,
        )
        ctx_sheet = akademie_doklady.build_document_context(sheet_ok, template_kind="protokol")
        self.assertEqual(ctx_sheet["pisemna_body_dosazene"], 24)
        self.assertEqual(ctx_sheet["pisemna_body_max"], 30)
        self.assertEqual(ctx_sheet["spravne_odpovedi"], 16)
        self.assertEqual(ctx_sheet["celkem_otazek"], 20)
        self.assertEqual(ctx_sheet["skore_pct"], 80)

        sheet_mismatch = dict(sheet_ok, pisemna_body_dosazene=25, pisemna_body_max=30)
        with self.assertRaises(akademie_doklady.DocumentValidationError):
            akademie_doklady.build_document_context(sheet_mismatch, template_kind="protokol")

        # 7. Rozpor u váženého testu: 23/30 = 76.67 %, ručně zadaných 80 % -> blok!
        weighted_mismatch = self._base_protocol_payload(
            pisemna_body_dosazene=23,
            pisemna_body_max=30,
            arch_vahy=weights_30,
            skore_pct=80,
        )
        with self.assertRaises(akademie_doklady.DocumentValidationError):
            akademie_doklady.build_document_context(weighted_mismatch, template_kind="protokol")

        # 8. Tolerance 0.05 % pro zaokrouhlení: 25/30 = 83.3333 % -> 83.33 projde, 83.45 selže.
        tol_ok = self._base_protocol_payload(
            pisemna_body_dosazene=25,
            pisemna_body_max=30,
            arch_vahy=weights_30,
            skore_pct=83.33,
        )
        self.assertEqual(
            akademie_doklady.build_document_context(tol_ok, template_kind="protokol")["skore_pct"],
            83.33,
        )
        tol_bad = self._base_protocol_payload(
            pisemna_body_dosazene=25,
            pisemna_body_max=30,
            arch_vahy=weights_30,
            skore_pct=83.45,
        )
        with self.assertRaises(akademie_doklady.DocumentValidationError):
            akademie_doklady.build_document_context(tol_bad, template_kind="protokol")

    def test_incomplete_or_out_of_range_score_fields_rejected(self) -> None:
        bad_cases = [
            {"spravne_odpovedi": 16},
            {"celkem_otazek": 20},
            {"spravne_odpovedi": 21, "celkem_otazek": 20},
            {"spravne_odpovedi": -1, "celkem_otazek": 20},
            {"spravne_odpovedi": 0, "celkem_otazek": 0},
            {"pisemna_body_dosazene": 24},
            {"pisemna_body_max": 30},
            {"pisemna_body_dosazene": 31, "pisemna_body_max": 30},
            {"pisemna_body_dosazene": 24, "pisemna_body_max": 0},
            {"skore_pct": 80, "pisemna_skore_pct": 85},
        ]
        for override in bad_cases:
            with self.subTest(override=override):
                payload = self._base_protocol_payload(**override)
                with self.assertRaises(akademie_doklady.DocumentValidationError):
                    akademie_doklady.build_document_context(payload, template_kind="protokol")

    def test_cli_blocks_15_of_20_with_manual_80_pct(self) -> None:
        payload = self._base_protocol_payload(spravne_odpovedi=15, celkem_otazek=20, skore_pct=80)
        with tempfile.TemporaryDirectory() as tmp:
            json_path = Path(tmp) / "bad_15_20.json"
            json_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(DOKLADY_PATH), "--template", "protokol", "--input-json", str(json_path), "--check-only"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("Rozporný výsledek písemného testu", proc.stderr)

    def test_templates_and_komise_php_support_points_commission_date_and_signatures(self) -> None:
        protokol_typ = PROTOKOL_TYP_PATH.read_text(encoding="utf-8")
        self.assertIn("pisemna_body_dosazene", protokol_typ)
        self.assertIn("pisemna_body_max", protokol_typ)
        self.assertIn("Datum zkoušky", protokol_typ)
        self.assertIn("Předseda komise", protokol_typ)
        self.assertIn("Podpisy členů komise", protokol_typ)

        osvedceni_typ = OSVEDCENI_TYP_PATH.read_text(encoding="utf-8")
        self.assertIn("Datum zkoušky", osvedceni_typ)
        self.assertIn("Tříčlenná zkušební komise", osvedceni_typ)
        self.assertIn("Kvalifikovaný elektronický podpis", osvedceni_typ)

        komise_php = KOMISE_PHP_PATH.read_text(encoding="utf-8")
        self.assertIn("sumgrades", komise_php)
        self.assertIn("computedPct", komise_php)
        self.assertIn("pisemna_body_dosazene", komise_php)
        self.assertIn("pisemna_body_max", komise_php)


class TestAuditItem07And08FactualContent(unittest.TestCase):
    """Auditní body 7 a 8 (P1): mokré prostory (1 rok) a pořadí první pomoci (155 před dýcháním)."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.raw_json = DATA_JSON_PATH.read_text(encoding="utf-8")
        cls.data = json.loads(cls.raw_json)
        cls.questions = {
            q["code"]: q
            for cat in cls.data["question_categories"]
            for q in cat["questions"]
        }
        cls.lessons = {
            m["code"]: m["content_html"]
            for c in cls.data["courses"]
            for m in c.get("modules", [])
        }

    def test_wet_spaces_period_is_one_year_with_overlap_and_maintenance_rules(self) -> None:
        # Nikde v datech nesmí zůstat zavádějící "1 až 3 roky".
        self.assertNotIn("1 až 3 roky", self.raw_json)

        q = self.questions["REVIZE_MERENI-012"]
        correct = next(a for a in q["answers"] if float(a["fraction"]) == 1.0)
        combined_q = (correct["text"] + " " + correct["feedback"]).casefold()
        for phrase in ("mokré prostory", "1 rok", "nejkratší", "řádu preventivní údržby", "dvojnásobek"):
            self.assertIn(phrase, combined_q)

        for lesson_code in ("E2A-VED-M03", "RT-M04"):
            html = self.lessons[lesson_code].casefold()
            self.assertIn("mokré prostory", html)
            self.assertIn("1 rok", html)
            self.assertIn("nejkratší", html)
            self.assertIn("řádu preventivní údržby", html)
            self.assertIn("dvojnásobek", html)

    def test_first_aid_calls_155_before_checking_breathing_with_operator(self) -> None:
        # Všechny tři lekce první pomoci (Poučená, Elektrotechnik, Vedoucí) musí volat 155 PŘED kontrolou dýchání.
        for lesson_code, section_marker in (
            ("POUCENA-M04", "Krok 2:"),
            ("E2A-EL-M05", "Neodkladná resuscitace"),
            ("E2A-VED-M06", "KPR a AED"),
        ):
            with self.subTest(lesson=lesson_code):
                html = self.lessons[lesson_code]
                idx_section = html.index(section_marker)
                kpr_part = html[idx_section:]
                low = kpr_part.casefold()
                self.assertIn("hlasitý odposlech", low)
                self.assertIn("operátorem", low)
                self.assertIn("tanr", low)
                # V krokovém postupu (od kontroly vědomí/nereaguje) musí volání 155 předcházet kontrole normálního dýchání.
                idx_unresponsive = low.index("nereaguje")
                after_unresponsive = low[idx_unresponsive:]
                pos_155 = after_unresponsive.index("155")
                pos_breathing = after_unresponsive.index("dýchání")
                self.assertLess(
                    pos_155,
                    pos_breathing,
                    f"V lekci {lesson_code} musí volání 155 následovat okamžitě po zjištění nereagování, PŘED kontrolou dýchání.",
                )

        # Odpovídající kvízové otázky PRVNI_POMOC-006 a PRVNI_POMOC-012.
        for q_code in ("PRVNI_POMOC-006", "PRVNI_POMOC-012"):
            q = self.questions[q_code]
            correct = next(a for a in q["answers"] if float(a["fraction"]) == 1.0)
            low = (correct["text"] + " " + correct["feedback"]).casefold()
            self.assertIn("155", low)
            self.assertIn("hlasitý odposlech", low)
            self.assertIn("operátorem", low)
            self.assertIn("české resuscitační rady", low)
            self.assertLess(correct["text"].casefold().index("155"), correct["text"].casefold().index("dýchání"))

    def test_no_forbidden_statute_or_norm_citations(self) -> None:
        for pat in (r"§ ?\d", r"\d+/\d{4} Sb\.", r"ČSN ?(EN|IEC|ISO|\d)", r"\b(190/2022|194/2022|250/2021)\b"):
            self.assertIsNone(re.search(pat, self.raw_json), f"Zakázaná citace {pat} v akademie-kurzy-data.json")


class TestAuditItem10And12MoodleProvisioning(unittest.TestCase):
    """Auditní body 10 a 12: odlišné archy A/B, manifest garanta, student %, procvičování, veřejné QR a kalendář."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.php = PROVISION_PHP_PATH.read_text(encoding="utf-8")
        cls.data = json.loads(DATA_JSON_PATH.read_text(encoding="utf-8"))
        cls.cats = {c["code"]: c for c in cls.data["question_categories"]}
        cls.courses = {c["code"]: c for c in cls.data["courses"]}

    def test_distinct_paper_ab_variants_and_garant_manifest(self) -> None:
        # Nikdy už nesmí dělat pouhé array_reverse($variantA).
        self.assertNotIn("$variantB = array_reverse($variantA);", self.php)
        self.assertIn("function polarita_select_offline_variants(", self.php)
        self.assertIn("function polarita_build_offline_sheet_manifest(", self.php)
        self.assertIn("function polarita_load_offline_group_items_from_db(", self.php)
        self.assertIn("function polarita_verify_frozen_manifest_matches_db(", self.php)
        self.assertIn("function polarita_persist_frozen_manifest(", self.php)
        self.assertIn("offline_manifest_json_", self.php)
        self.assertIn("offline_manifest_sha256_", self.php)
        self.assertIn("offline_manifest_by_oq_", self.php)
        self.assertIn("offline_manifest_frozen_", self.php)
        self.assertIn("offline_manifest_pending_next_", self.php)
        self.assertIn("questionbankentryid", self.php)
        self.assertIn("answer_key_hash", self.php)

        # Oba prezenční kurzy mají dostatečný fond (>= 2 * question_count) pro zcela disjunktní varianty A a B.
        for code in ("AKAD-E2A-ELEKTRO", "AKAD-E2A-VEDOUCI"):
            oq = self.courses[code]["offline_quiz"]
            pool = sum(len(self.cats[cat]["questions"]) for cat in oq["categories"])
            self.assertGreaterEqual(
                pool,
                2 * int(oq["question_count"]),
                f"{code} nemá dostatek otázek ({pool}) pro 100 % disjunktní varianty A a B (2 * {oq['question_count']}).",
            )

    def test_frozen_manifest_never_mutated_after_question_bank_version_bump(self) -> None:
        """Audit 5.2 (str. 5): aktualizace otázky v bance nesmí přepsat zmrazený manifest použitého archu (40/40 E2A)."""
        bridge_mod = _load_module("polarita_akademie_bridge_52", PROD_DIR / "polarita-akademie-bridge.py")
        reg = bridge_mod.FrozenArchManifestRegistry()

        variant_a_v1 = [
            {
                "slot": i,
                "code": f"E2A-A-{i:02d}",
                "questionid": 1000 + i,
                "questionbankentryid": 500 + i,
                "version": 1,
                "weight": 1.0,
                "answer_key_hash": f"hash-a-{i:02d}-v1",
            }
            for i in range(1, 21)
        ]
        variant_b_v1 = [
            {
                "slot": i,
                "code": f"E2A-B-{i:02d}",
                "questionid": 2000 + i,
                "questionbankentryid": 600 + i,
                "version": 1,
                "weight": 1.0,
                "answer_key_hash": f"hash-b-{i:02d}-v1",
            }
            for i in range(1, 21)
        ]
        manifest_v1 = {
            "course_code": "AKAD-E2A-ELEKTRO",
            "offlinequiz_id": 2,
            "variant_a": variant_a_v1,
            "variant_b": variant_b_v1,
        }
        frozen = reg.freeze_manifest(
            "AKAD-E2A-ELEKTRO:oq2",
            manifest_v1,
            term_codes=["TERM-E2A-EL-2027-01-14"],
        )
        self.assertTrue(frozen["immutable"])
        self.assertTrue(frozen["frozen"])

        # Simuluj vydání v2 jedné otázky v bance a pokus o přepsání téhož klíče archu.
        variant_a_v2 = [dict(row) for row in variant_a_v1]
        variant_a_v2[0]["questionid"] = 9999
        variant_a_v2[0]["version"] = 2
        variant_a_v2[0]["answer_key_hash"] = "hash-a-01-v2"
        after_attempt = reg.freeze_manifest(
            "AKAD-E2A-ELEKTRO:oq2",
            {
                "course_code": "AKAD-E2A-ELEKTRO",
                "offlinequiz_id": 2,
                "variant_a": variant_a_v2,
                "variant_b": variant_b_v1,
            },
            term_codes=["TERM-E2A-EL-2027-01-14"],
        )

        # Zmrazený manifest zůstává 100% totožný (40/40) s původním klíčem v1!
        self.assertEqual(after_attempt["manifest_sha256"], frozen["manifest_sha256"])
        check_orig = bridge_mod.verify_frozen_arch_manifest(after_attempt, variant_a_v1, variant_b_v1)
        self.assertTrue(check_orig["ok"])
        self.assertEqual(check_orig["checked_positions"], 40)
        self.assertEqual(check_orig["mismatch_count"], 0)

        # Kontrola proti zmutované v2 musí přesně nahlásit nesoulad 1/40.
        check_drifted = bridge_mod.verify_frozen_arch_manifest(after_attempt, variant_a_v2, variant_b_v1)
        self.assertFalse(check_drifted["ok"])
        self.assertEqual(check_drifted["mismatch_count"], 1)
        self.assertEqual(reg.get_by_term("TERM-E2A-EL-2027-01-14")["manifest_sha256"], frozen["manifest_sha256"])

        # komise.php musí ověřovat váhy archu i vazbu na frozen manifest.
        komise_php = KOMISE_PHP_PATH.read_text(encoding="utf-8")
        self.assertIn("offlinequiz_group_questions", komise_php)
        self.assertIn("offline_manifest_by_oq_", komise_php)
        self.assertIn("arch_vahy", komise_php)
        self.assertIn("spravne_odpovedi", komise_php)
        self.assertIn("celkem_otazek", komise_php)

        # protokol_komise.typ musí obsahovat přímou pojistku proti rozporu jednobodového archu a holému procentu.
        protokol_typ = PROTOKOL_TYP_PATH.read_text(encoding="utf-8")
        self.assertIn("panic(", protokol_typ)
        self.assertIn("jednobodového archu", protokol_typ)
        self.assertIn("arch_vahy", protokol_typ)

    def test_student_percentage_visibility_practice_quiz_and_public_qr_verify(self) -> None:
        # 1. Moodle 4.3+/5.x reviewmaxmarks + reviewmarks + reviewoverallfeedback + zobrazení procent v kurzu.
        for token in (
            "'maxmarksimmediately' => 1",
            "'maxmarksopen' => 1",
            "'maxmarksclosed' => 1",
            "'marksimmediately' => 1",
            "'overallfeedbackimmediately' => 1",
            "reviewmaxmarks",
            "GRADE_DISPLAY_TYPE_REAL_PERCENTAGE",
            "report_user_showpercentage",
        ):
            self.assertIn(token, self.php)

        # 2. Oddělený nehodnocený cvičný test s neomezenými pokusy a okamžitou zpětnou vazbou.
        self.assertIn("function polarita_ensure_practice_quiz(", self.php)
        self.assertIn('"{$shortname}-PRACTICE"', self.php)
        self.assertIn("GRADE_TYPE_NONE", self.php)

        # 3. Veřejné QR ověření certifikátů bez přihlášení.
        self.assertIn("set_config('verifyallcertificates', 1, 'customcert');", self.php)
        self.assertIn("set_config('verifyany', 1, 'customcert');", self.php)
        self.assertIn("'verifyany' => 1", self.php)

    def test_calendar_idempotency_dynamic_time_and_distinct_course_exam_codes(self) -> None:
        # Kódy termínů se mezi Elektrotechnikem a Vedoucím nesmí překrývat ani ve stejný den.
        el_codes = {slot["code"] for slot in self.courses["AKAD-E2A-ELEKTRO"]["exam_dates"]}
        ved_codes = {slot["code"] for slot in self.courses["AKAD-E2A-VEDOUCI"]["exam_dates"]}
        self.assertEqual(len(el_codes), 4)
        self.assertEqual(len(ved_codes), 4)
        self.assertEqual(el_codes & ved_codes, set(), "Kódy termínů E2A a Vedoucího kolidují!")

        # Dynamické formátování času a idempotentní párování podle uuid + úklid zrušených termínů.
        self.assertIn("function polarita_format_exam_time_label(", self.php)
        self.assertIn("'uuid' => $eventUuid", self.php)
        self.assertIn("polarita-exam:{$shortname}:{$termCode}", self.php)
        self.assertIn("$obsolete->delete(false);", self.php)
        self.assertNotIn("({$dateLabel}, 09:00 CET)", self.php)


if __name__ == "__main__":
    unittest.main()
