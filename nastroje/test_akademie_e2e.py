#!/usr/bin/env python3
"""Jednotkové testy (unittest, stdlib) pro Elektro Akademii Polarita (kroky A-01 až A-05).

Testované zdroje:
  - nasazeni/produkce/akademie-kurzy-data.json
  - nasazeni/produkce/akademie_doklady.py
  - nasazeni/produkce/akademie_zapis.py
  - nasazeni/produkce/polarita-akademie-bridge.py
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
PROD_DIR = ROOT / "nasazeni" / "produkce"
KERNEL_DIR = ROOT / "nasazeni" / "test" / "metadata-schema-kernel"

DATA_JSON_PATH = PROD_DIR / "akademie-kurzy-data.json"
MOODLE_PROVISION_PHP_PATH = PROD_DIR / "akademie-napln-kurzy.php"
DOKLADY_PATH = PROD_DIR / "akademie_doklady.py"
ZAPIS_PATH = PROD_DIR / "akademie_zapis.py"
BRIDGE_PATH = PROD_DIR / "polarita-akademie-bridge.py"
KERNEL_SERVER_PATH = KERNEL_DIR / "server.py"
AKADEMIE_ZKOUSKY_SQL_PATH = KERNEL_DIR / "akademie_zkousky.sql"

EXPECTED_COURSES = (
    "AKAD-POUCENA",
    "AKAD-E2A-ELEKTRO",
    "AKAD-E2A-VEDOUCI",
    "AKAD-TRENAZER-RT",
)

VERIFICATION_CODE_RE = re.compile(r"^POL-AK-[0-9A-HJKMNP-TV-Z]{4}-[0-9A-HJKMNP-TV-Z]{4}-[0-9A-HJKMNP-TV-Z]{4}$")


def _load_module(name: str, path: Path):
    """Načte Python modul ze zadané cesty přes importlib.util.spec_from_file_location."""
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul z {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


akademie_doklady = _load_module("akademie_doklady", DOKLADY_PATH)
akademie_zapis = _load_module("akademie_zapis", ZAPIS_PATH)
akademie_bridge = _load_module("polarita_akademie_bridge", BRIDGE_PATH)


def _load_kernel_server():
    kernel_dir_str = str(KERNEL_DIR)
    if kernel_dir_str not in sys.path:
        sys.path.insert(0, kernel_dir_str)
    return _load_module("polarita_metadata_kernel_server", KERNEL_SERVER_PATH)


kernel_server = _load_kernel_server()


class TestAkademieKurzyData(unittest.TestCase):
    """Testy katalogu otázek, kurzů a studijních lekcí v akademie-kurzy-data.json."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.data = json.loads(DATA_JSON_PATH.read_text(encoding="utf-8"))

    def test_six_categories_and_minimum_question_count(self) -> None:
        categories = self.data["question_categories"]
        self.assertEqual(len(categories), 6)
        total_questions = sum(len(cat["questions"]) for cat in categories)
        self.assertGreaterEqual(total_questions, 72)

    def test_unique_question_codes_and_answer_fractions(self) -> None:
        seen_codes: set[str] = set()
        for category in self.data["question_categories"]:
            for question in category["questions"]:
                code = question.get("code")
                self.assertIsInstance(code, str)
                self.assertTrue(code.strip())
                self.assertNotIn(code, seen_codes, f"Duplicitní kód otázky: {code}")
                seen_codes.add(code)

                answers = question["answers"]
                self.assertEqual(len(answers), 4, f"Otázka {code} musí mít 4 odpovědi.")
                fractions = [float(ans["fraction"]) for ans in answers]
                self.assertEqual(fractions.count(1.0), 1, f"Otázka {code} musí mít právě 1 správnou odpověď.")
                self.assertEqual(fractions.count(0.0), 3, f"Otázka {code} musí mít právě 3 nesprávné odpovědi.")

    def test_four_courses_and_quiz_categories_exist(self) -> None:
        category_codes = {cat["code"] for cat in self.data["question_categories"]}
        courses = self.data["courses"]
        self.assertEqual(len(courses), 4)
        self.assertEqual([c["code"] for c in courses], list(EXPECTED_COURSES))

        for course in courses:
            for quiz_key in ("quiz", "offline_quiz"):
                quiz = course.get(quiz_key)
                if quiz is None:
                    continue
                for cat_code in quiz["categories"]:
                    self.assertIn(
                        cat_code,
                        category_codes,
                        f"Neznámá kategorie {cat_code} v {course['code']}.{quiz_key}",
                    )

    def test_nineteen_study_lessons_with_nonempty_html(self) -> None:
        all_modules = [
            module
            for course in self.data["courses"]
            for module in course.get("modules", [])
        ]
        self.assertEqual(len(all_modules), 19)
        for module in all_modules:
            html = module.get("content_html", "")
            self.assertIsInstance(html, str)
            self.assertTrue(html.strip(), f"Lekce {module.get('code')} má prázdné HTML.")
            self.assertIn("<", html)
            self.assertIn(">", html)


class TestAkademieDoklady(unittest.TestCase):
    """Testy ověřovacích kódů, SVG QR kódů a validace kontextu v akademie_doklady.py."""

    def _base_elektro_payload(self, druh: str = "elektrotechnik") -> dict[str, object]:
        return {
            "druh": druh,
            "spis": "POL-2026-00101",
            "cislo_osvedceni": "AKAD-2026-00001",
            "jmeno": "Jan",
            "prijmeni": "Novák",
            "ucastnik_kod": "UC-2026-001",
            "provedeno": "2026-06-15",
            "skore_pct": 92,
            "predseda": "Václav Šercl (1001)",
            "clen_1": "Martin Pokorný (3404)",
            "clen_2": "Lukáš Král (3403)",
        }

    def _base_pouceni_payload(self) -> dict[str, object]:
        return {
            "druh": "pouceni",
            "spis": "POL-2026-00102",
            "cislo_zapisu": "ZAP-2026-00001",
            "jmeno": "Petr",
            "prijmeni": "Svoboda",
            "ucastnik_kod": "UC-2026-002",
            "provedeno": "2026-06-15",
            "skore_pct": 88,
            "skolitel": "Martin Pokorný (3404)",
        }

    def test_verification_code_deterministic_and_format(self) -> None:
        code1 = akademie_doklady.generate_verification_code("AKAD-2026-00001", "2026-06-15")
        code2 = akademie_doklady.generate_verification_code("AKAD-2026-00001", "2026-06-15")
        other = akademie_doklady.generate_verification_code("AKAD-2026-00002", "2026-06-15")

        self.assertEqual(code1, code2)
        self.assertNotEqual(code1, other)
        self.assertRegex(code1, VERIFICATION_CODE_RE)
        self.assertTrue(akademie_doklady.verify_verification_code("AKAD-2026-00001", "2026-06-15", code1.lower()))
        self.assertFalse(akademie_doklady.verify_verification_code("AKAD-2026-00001", "2026-06-15", other))

    def test_generate_qr_svg_returns_valid_svg(self) -> None:
        url = "https://akademie.polarita.cz/overeni?code=POL-AK-1234-5678-9ABC"
        svg_builtin = akademie_doklady.generate_qr_svg(url, prefer_qrencode=False)
        self.assertIn("<svg", svg_builtin)
        self.assertIn("</svg>", svg_builtin)
        self.assertIn("viewBox=", svg_builtin)
        self.assertIn("<path", svg_builtin)

        svg_default = akademie_doklady.generate_qr_svg(url)
        self.assertIn("<svg", svg_default)
        self.assertIn("</svg>", svg_default)

        with self.assertRaises(akademie_doklady.DocumentValidationError):
            akademie_doklady.generate_qr_svg("   ", prefer_qrencode=False)

    def test_build_document_context_accepts_all_qualification_types(self) -> None:
        ctx_elektro = akademie_doklady.build_document_context(self._base_elektro_payload("elektrotechnik"))
        self.assertEqual(ctx_elektro["druh"], "elektrotechnik")
        self.assertEqual(ctx_elektro["platnost_do"], "2029-06-15")
        self.assertRegex(ctx_elektro["overeni_kod"], VERIFICATION_CODE_RE)
        self.assertIn("<svg", ctx_elektro["qr_svg"])

        vedouci_payload = self._base_elektro_payload("vedouci")
        vedouci_payload["platnost_do"] = "2029-06-15"
        ctx_vedouci = akademie_doklady.build_document_context(vedouci_payload)
        self.assertEqual(ctx_vedouci["druh"], "vedouci")
        self.assertEqual(ctx_vedouci["platnost_do"], "2029-06-15")

        ctx_pouceni = akademie_doklady.build_document_context(self._base_pouceni_payload())
        self.assertEqual(ctx_pouceni["druh"], "pouceni")
        self.assertEqual(ctx_pouceni["platnost_do"], "2029-06-15")
        self.assertIn("<svg", ctx_pouceni["qr_svg"])

    def test_build_document_context_rejects_duplicate_commission_member(self) -> None:
        for druh in ("elektrotechnik", "vedouci"):
            with self.subTest(druh=druh, variant="exact"):
                payload = self._base_elektro_payload(druh)
                payload["clen_1"] = payload["predseda"]
                with self.assertRaises(akademie_doklady.DocumentValidationError):
                    akademie_doklady.build_document_context(payload)

            with self.subTest(druh=druh, variant="badge_normalized"):
                payload = self._base_elektro_payload(druh)
                payload["clen_2"] = "martin pokorný (9999)"
                with self.assertRaises(akademie_doklady.DocumentValidationError):
                    akademie_doklady.build_document_context(payload)

    def test_build_document_context_rejects_invalid_three_year_expiry(self) -> None:
        for bad_date in ("2027-06-15", "2029-06-14", "2030-06-15"):
            with self.subTest(platnost_do=bad_date):
                payload = self._base_elektro_payload("elektrotechnik")
                payload["platnost_do"] = bad_date
                with self.assertRaises(akademie_doklady.DocumentValidationError):
                    akademie_doklady.build_document_context(payload)

    def test_build_document_context_allows_shorter_validity_for_pouceni(self) -> None:
        payload = self._base_pouceni_payload()
        payload["platnost_do"] = "2027-06-15"
        ctx = akademie_doklady.build_document_context(payload)
        self.assertEqual(ctx["platnost_do"], "2027-06-15")

        for bad_date in ("2026-06-15", "2029-06-16"):
            with self.subTest(invalid_platnost_do=bad_date):
                bad_payload = self._base_pouceni_payload()
                bad_payload["platnost_do"] = bad_date
                with self.assertRaises(akademie_doklady.DocumentValidationError):
                    akademie_doklady.build_document_context(bad_payload)


class TestAkademieZapisValidation(unittest.TestCase):
    """Testy vstupních validátorů a generátoru hesel v akademie_zapis.py."""

    def test_validate_email(self) -> None:
        self.assertEqual(
            akademie_zapis.validate_email("  Jan.Novak+akad@Polarita.CZ "),
            "jan.novak+akad@polarita.cz",
        )
        for bad in ("", "   ", "bez-zavinace.cz", "jan@localhost", "jan\n@polarita.cz", "a" * 90 + "@polarita.cz"):
            with self.subTest(email=bad):
                with self.assertRaises(akademie_zapis.InputValidationError):
                    akademie_zapis.validate_email(bad)

    def test_validate_person_name_rejects_control_chars_and_html(self) -> None:
        self.assertEqual(akademie_zapis.validate_person_name("  Jan   Novák  ", "firstname"), "Jan Novák")
        for bad in ("", "   ", "Jan\x00Novák", "Jan\x1bNovák", "Jan\x7fNovák", "<script>alert(1)</script>", "Jan<b>", "Jan>"):
            with self.subTest(name=bad):
                with self.assertRaises(akademie_zapis.InputValidationError):
                    akademie_zapis.validate_person_name(bad, "firstname")

    def test_validate_course(self) -> None:
        for course in EXPECTED_COURSES:
            self.assertEqual(akademie_zapis.validate_course(f"  {course.lower()} "), course)

        for bad in ("", "AKAD-NEEXISTUJE", "E2A-ELEKTRO", "AKAD-POUCENA; rm -rf /"):
            with self.subTest(course=bad):
                with self.assertRaises(akademie_zapis.InputValidationError):
                    akademie_zapis.validate_course(bad)

    def test_generate_temp_password(self) -> None:
        pwd = akademie_zapis.generate_temp_password()
        self.assertEqual(len(pwd), 16)
        self.assertTrue(any(ch.isupper() for ch in pwd))
        self.assertTrue(any(ch.islower() for ch in pwd))
        self.assertTrue(any(ch.isdigit() for ch in pwd))
        self.assertTrue(any(ch in "!@#$%&*+-=?" for ch in pwd))

        with self.assertRaises(ValueError):
            akademie_zapis.generate_temp_password(11)


class TestAkademieBridgeReminders(unittest.TestCase):
    """Testy vyhodnocování lhůt a filtrování absolventů v polarita-akademie-bridge.py."""

    def _make_row(
        self,
        spis: str,
        platnost_do: str,
        *,
        stav: str = "platne",
        pripominka_90_at: str | None = None,
        pripominka_30_at: str | None = None,
        pripominka_7_at: str | None = None,
        pripominka_exp_at: str | None = None,
    ) -> dict[str, object]:
        return {
            "protokol": f"00000000-0000-4000-8000-{spis[-5:].rjust(12, '0')}",
            "spis": spis,
            "druh": "elektrotechnik",
            "ucastnik_kod": f"UC-{spis[-3:]}",
            "cislo_osvedceni": f"AKAD-2026-{spis[-5:]}",
            "overeni_kod": "POL-AK-0001-0002-0003",
            "kurz_kod": "AKAD-E2A-ELEKTRO",
            "stav": stav,
            "platnost_do": platnost_do,
            "pripominka_90_at": pripominka_90_at,
            "pripominka_30_at": pripominka_30_at,
            "pripominka_7_at": pripominka_7_at,
            "pripominka_exp_at": pripominka_exp_at,
        }

    def test_evaluate_reminders_classifies_horizons_and_ignores_sent_or_invalidated(self) -> None:
        today = "2026-06-01"
        rows = [
            self._make_row("POL-2026-00001", "2026-08-30"),  # +90 d -> T-90
            self._make_row("POL-2026-00002", "2026-07-01"),  # +30 d -> T-30
            self._make_row("POL-2026-00003", "2026-06-08"),  # +7 d -> T-7
            self._make_row("POL-2026-00004", "2026-05-31"),  # -1 d -> T+1 (expirovano)
            self._make_row("POL-2026-00005", "2026-09-05"),  # +96 d -> mimo horizont
            # Již odeslané připomínky musí být ignorovány:
            self._make_row("POL-2026-00006", "2026-08-20", pripominka_90_at="2026-05-25T08:00:00Z"),
            self._make_row("POL-2026-00007", "2026-06-20", pripominka_30_at="2026-05-30T08:00:00Z"),
            self._make_row("POL-2026-00008", "2026-06-05", pripominka_7_at="2026-05-31T08:00:00Z"),
            self._make_row("POL-2026-00009", "2026-05-20", pripominka_exp_at="2026-05-21T08:00:00Z"),
            # Předchozí horizont odeslán, aktuální horizont T-30 ještě ne -> musí se zařadit:
            self._make_row("POL-2026-00010", "2026-06-25", pripominka_90_at="2026-04-01T08:00:00Z"),
            # Neplatný stav (stav != 'platne', konkrétně zneplatneno) -> ignorováno:
            self._make_row("POL-2026-00011", "2026-06-04", stav="zneplatneno"),
        ]

        result = akademie_bridge.evaluate_reminders(rows, today=today)
        self.assertEqual(result["today"], today)
        self.assertEqual(result["checked_rows"], len(rows))
        self.assertEqual(result["counts_by_horizon"], {"T-90": 1, "T-30": 2, "T-7": 1, "T+1": 1})
        self.assertEqual(result["reminders_count"], 5)

        by_spis = {item["spis"]: item for item in result["reminders"]}
        self.assertEqual(by_spis["POL-2026-00001"]["horizont"], "T-90")
        self.assertEqual(by_spis["POL-2026-00002"]["horizont"], "T-30")
        self.assertEqual(by_spis["POL-2026-00010"]["horizont"], "T-30")
        self.assertEqual(by_spis["POL-2026-00003"]["horizont"], "T-7")
        self.assertEqual(by_spis["POL-2026-00004"]["horizont"], "T+1")
        self.assertEqual(by_spis["POL-2026-00004"]["semafor"], "expirovano")

        for ignored_spis in (
            "POL-2026-00005",
            "POL-2026-00006",
            "POL-2026-00007",
            "POL-2026-00008",
            "POL-2026-00009",
            "POL-2026-00011",
        ):
            self.assertNotIn(ignored_spis, by_spis)

    def test_filter_passing_moodle_users(self) -> None:
        enrolled = [
            {"id": 101, "fullname": "Jan Novák", "email": "jan.novak@polarita.cz", "roles": ["student"]},
            {"id": 102, "fullname": "Petr Procházka", "email": "petr.prochazka@polarita.cz", "roles": ["student"]},
            {"id": 103, "fullname": "Karel Svoboda", "email": "karel.svoboda@polarita.cz", "roles": ["student"]},
            {"id": 104, "fullname": "Školitel Test", "email": "skolitel@polarita.cz", "roles": ["editingteacher"]},
        ]
        grades = {
            "usergrades": [
                {
                    "userid": 101,
                    "gradeitems": [{"itemtype": "course", "graderaw": 80.0, "grademin": 0.0, "grademax": 100.0}],
                },
                {
                    "userid": 102,
                    "gradeitems": [{"itemtype": "course", "graderaw": 79.9, "grademin": 0.0, "grademax": 100.0}],
                },
                {
                    "userid": 103,
                    "gradeitems": [{"itemtype": "course", "graderaw": 94.5, "grademin": 0.0, "grademax": 100.0}],
                },
                {
                    "userid": 104,
                    "gradeitems": [{"itemtype": "course", "graderaw": 100.0, "grademin": 0.0, "grademax": 100.0}],
                },
            ]
        }

        passing = akademie_bridge.filter_passing_moodle_users(enrolled, grades)
        self.assertEqual([u["user_id"] for u in passing], [103, 101])
        self.assertEqual([u["score_pct"] for u in passing], [94.5, 80.0])


class TestAkademieProtocolDraftN32(unittest.TestCase):
    """N32: Návrh protokolu zkoušky nesmí předvyplnit nedoložené předpoklady ani kladný výsledek."""

    def _base_draft_kwargs(self, **overrides: object) -> dict[str, object]:
        base: dict[str, object] = {
            "course": "AKAD-E2A-ELEKTRO",
            "spis": "POL-2026-00201",
            "cislo_osvedceni": "AKAD-2026-00201",
            "jmeno": "Jan",
            "prijmeni": "Novák",
            "ucastnik_kod": "UC-2026-201",
            "provedeno": "2026-06-15",
            "skore_pct": 92.0,
        }
        base.update(overrides)
        return base

    def _base_cli_args(self, *extra: str) -> list[str]:
        return [
            "propose-certificate",
            "--course",
            "AKAD-E2A-ELEKTRO",
            "--spis",
            "POL-2026-00201",
            "--cislo-osvedceni",
            "AKAD-2026-00201",
            "--jmeno",
            "Jan",
            "--prijmeni",
            "Novák",
            "--ucastnik-kod",
            "UC-2026-201",
            "--provedeno",
            "2026-06-15",
            "--skore-pct",
            "92",
            *extra,
        ]

    def test_draft_leaves_prerequisites_and_oral_verdict_unset(self) -> None:
        draft = akademie_bridge.build_commission_protocol_draft(**self._base_draft_kwargs())

        self.assertIsNone(draft["predpoklad_vzdelani"])
        self.assertIsNone(draft["predpoklad_praxe"])
        self.assertIsNone(draft["predpoklad_zdravotni"])
        self.assertIsNone(draft["doklad_vzdelani"])
        self.assertIsNone(draft["delka_praxe"])
        self.assertIsNone(draft["lekar_posudek"])
        self.assertIsNone(draft["ustni_vysledek"])
        self.assertIsNone(draft["ustni_hodnoceni"])
        self.assertIsNone(draft["celkovy_vyrok"])
        self.assertIsNone(draft["platnost_do"])
        self.assertIsNone(draft["overil_komisar"])
        self.assertEqual(draft["ustni_okruhy"], [])
        self.assertFalse(draft["muze_vydat_osvedceni"])
        self.assertEqual(draft["stav_navrhu"], "ceka_na_podklady_komise")

        for required_missing in (
            "predpoklad_vzdelani",
            "predpoklad_praxe",
            "predpoklad_zdravotni",
            "ustni_hodnoceni",
            "celkovy_vyrok",
            "overil_komisar",
        ):
            self.assertIn(required_missing, draft["chybejici_podklady"])

        for val in draft.values():
            if isinstance(val, str):
                self.assertNotIn("prospěl", val.casefold())

    def test_cli_draft_only_leaves_unverified_fields_blank(self) -> None:
        args = akademie_bridge.build_parser().parse_args(self._base_cli_args("--draft-only"))
        report = akademie_bridge.handle_propose_certificate(args)

        self.assertEqual(report["status"], "draft")
        self.assertFalse(report["muze_vydat_osvedceni"])
        self.assertEqual(report["planned_pdfs"], {})
        self.assertIsNone(report["platnost_do"])
        draft = report["draft_protocol"]
        self.assertIsNone(draft["predpoklad_vzdelani"])
        self.assertIsNone(draft["predpoklad_praxe"])
        self.assertIsNone(draft["predpoklad_zdravotni"])
        self.assertIsNone(draft["ustni_vysledek"])
        self.assertIsNone(draft["ustni_hodnoceni"])
        self.assertIsNone(draft["celkovy_vyrok"])

    def test_incomplete_exam_cannot_produce_passing_draft_or_certificate(self) -> None:
        verified = {
            "predpoklad_vzdelani": True,
            "predpoklad_praxe": True,
            "predpoklad_zdravotni": True,
            "ustni_vysledek": "Prospěl",
            "ustni_hodnoceni": "Prospěl — prokázal bezpečné postupy.",
            "celkovy_vyrok": "PROSPĚL",
            "overil_komisar": "Martin Pokorný (3404)",
        }

        for omitted_field in (
            "predpoklad_vzdelani",
            "predpoklad_praxe",
            "predpoklad_zdravotni",
            "ustni_vysledek",
            "overil_komisar",
        ):
            with self.subTest(omitted=omitted_field):
                payload = self._base_draft_kwargs(**verified)
                payload[omitted_field] = None
                if omitted_field == "ustni_vysledek":
                    payload["ustni_hodnoceni"] = None
                with self.assertRaises(ValueError):
                    akademie_bridge.build_commission_protocol_draft(**payload)

        with self.subTest(variant="unauthorized_examiner"):
            payload = self._base_draft_kwargs(**{**verified, "overil_komisar": "Neoprávněná Osoba"})
            with self.assertRaises(ValueError):
                akademie_bridge.build_commission_protocol_draft(**payload)

        with self.subTest(variant="propose_certificate_without_examiner_inputs"):
            args = akademie_bridge.build_parser().parse_args(self._base_cli_args("--dry-run"))
            with self.assertRaises(ValueError):
                akademie_bridge.handle_propose_certificate(args)

    def test_failed_exam_cannot_produce_passing_draft_or_certificate(self) -> None:
        base_verified = {
            "predpoklad_vzdelani": True,
            "predpoklad_praxe": True,
            "predpoklad_zdravotni": True,
            "ustni_vysledek": "Prospěl",
            "ustni_hodnoceni": "Prospěl u ústní zkoušky.",
            "overil_komisar": "Martin Pokorný (3404)",
        }
        failure_cases = [
            ("low_written_score", {"skore_pct": 79.5}),
            ("missing_education", {"predpoklad_vzdelani": False}),
            ("missing_experience", {"predpoklad_praxe": False}),
            ("unfit_health", {"predpoklad_zdravotni": False}),
            ("oral_failed_vysledek", {"ustni_vysledek": "Neprospěl", "ustni_hodnoceni": "Neprospěl z ochrany před úrazem."}),
            ("oral_failed_hodnoceni", {"ustni_vysledek": None, "ustni_hodnoceni": "Nevyhověl při praktickém měření."}),
        ]

        for label, failure_override in failure_cases:
            with self.subTest(case=label):
                attempt_pass = self._base_draft_kwargs(**base_verified, celkovy_vyrok="PROSPĚL")
                attempt_pass.update(failure_override)
                with self.assertRaises(ValueError):
                    akademie_bridge.build_commission_protocol_draft(**attempt_pass)

                draft_failed_kwargs = self._base_draft_kwargs(**base_verified, celkovy_vyrok="NEPROSPĚL")
                draft_failed_kwargs.update(failure_override)
                draft_failed = akademie_bridge.build_commission_protocol_draft(**draft_failed_kwargs)
                self.assertEqual(draft_failed["stav_navrhu"], "neprospel")
                self.assertFalse(draft_failed["muze_vydat_osvedceni"])
                self.assertIsNone(draft_failed["platnost_do"])
                self.assertNotEqual(draft_failed["celkovy_vyrok"], "PROSPĚL")

        with self.subTest(case="cli_failed_verdict_rejected"):
            args = akademie_bridge.build_parser().parse_args(
                self._base_cli_args(
                    "--predpoklad-vzdelani", "ANO",
                    "--predpoklad-praxe", "ANO",
                    "--predpoklad-zdravotni", "ANO",
                    "--ustni-vysledek", "Neprospěl",
                    "--celkovy-vyrok", "NEPROSPĚL",
                    "--overil-komisar", "Martin Pokorný (3404)",
                    "--dry-run",
                )
            )
            with self.assertRaises(ValueError):
                akademie_bridge.handle_propose_certificate(args)

    def test_complete_examiner_verified_exam_succeeds_in_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            attempts_file = str(Path(tmpdir) / "attempts.json")
            args = akademie_bridge.build_parser().parse_args(
                self._base_cli_args(
                    "--spravne-odpovedi", "23",
                    "--celkem-otazek", "25",
                    "--predpoklad-vzdelani", "ANO",
                    "--predpoklad-praxe", "ANO",
                    "--predpoklad-zdravotni", "ANO",
                    "--doklad-vzdelani", "Výuční list elektro č. 2018/44",
                    "--delka-praxe", "Potvrzení zaměstnavatele: 3 roky",
                    "--lekar-posudek", "Posudek pracovnělékařské služby ze dne 2026-05-10",
                    "--ustni-vysledek", "Prospěl",
                    "--ustni-hodnoceni", "Prospěl — prokázal znalost předpisů a měření.",
                    "--celkovy-vyrok", "PROSPĚL",
                    "--overil-komisar", "Martin Pokorný (3404)",
                    "--attempts-store", attempts_file,
                    "--dry-run",
                )
            )
            report = akademie_bridge.handle_propose_certificate(args)

        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["platnost_do"], "2029-06-15")
        self.assertIn("osvedceni", report["planned_pdfs"])
        self.assertIn("protokol_komise", report["planned_pdfs"])
        draft = report["draft_protocol"]
        self.assertTrue(draft["muze_vydat_osvedceni"])
        self.assertEqual(draft["stav_navrhu"], "pripraven_k_podpisu")
        self.assertTrue(draft["predpoklad_vzdelani"])
        self.assertTrue(draft["predpoklad_praxe"])
        self.assertTrue(draft["predpoklad_zdravotni"])
        self.assertEqual(draft["celkovy_vyrok"], "PROSPĚL")

    def test_pouceni_requires_explicit_passing_verdict_and_blocks_failed_exam(self) -> None:
        base_pouceni = [
            "propose-certificate",
            "--course", "AKAD-POUCENA",
            "--spis", "POL-2026-00202",
            "--cislo-osvedceni", "ZAP-2026-00202",
            "--jmeno", "Petr",
            "--prijmeni", "Svoboda",
            "--ucastnik-kod", "UC-2026-202",
            "--provedeno", "2026-06-15",
            "--skore-pct", "88",
        ]
        draft_args = akademie_bridge.build_parser().parse_args([*base_pouceni, "--draft-only"])
        draft_report = akademie_bridge.handle_propose_certificate(draft_args)
        self.assertEqual(draft_report["status"], "draft")
        self.assertIsNone(draft_report["draft_protocol"]["celkovy_vyrok"])
        self.assertFalse(draft_report["muze_vydat_osvedceni"])

        missing_verdict_args = akademie_bridge.build_parser().parse_args([*base_pouceni, "--dry-run"])
        with self.assertRaises(ValueError):
            akademie_bridge.handle_propose_certificate(missing_verdict_args)

        ok_args = akademie_bridge.build_parser().parse_args(
            [*base_pouceni, "--celkovy-vyrok", "PROSPĚL", "--dry-run"]
        )
        ok_report = akademie_bridge.handle_propose_certificate(ok_args)
        self.assertEqual(ok_report["status"], "ok")
        self.assertIn("zapis_pouceni", ok_report["planned_pdfs"])

    def test_n32_contradictory_payload_rejected_by_both_bridge_and_doklady_cli(self) -> None:
        """N32: Stejná rozporná sada podkladů musí být odmítnuta jak bridge, tak přímým CLI akademie_doklady.py."""
        base_verified = {
            "druh": "elektrotechnik",
            "kurz": "Elektrotechnik E2A",
            "spis": "POL-2026-00299",
            "cislo_protokolu": "PROT-AKAD-2026-00299",
            "cislo_osvedceni": "AKAD-2026-00299",
            "jmeno": "Jan",
            "prijmeni": "Rozporný",
            "ucastnik_kod": "UC-2026-299",
            "provedeno": "2026-06-15",
            "skore_pct": 90,
            "spravne_odpovedi": 18,
            "celkem_otazek": 20,
            "predseda": "Václav Šercl (1001)",
            "clen_1": "Martin Pokorný (3404)",
            "clen_2": "Lukáš Král (3403)",
            "predpoklad_vzdelani": True,
            "predpoklad_praxe": True,
            "predpoklad_zdravotni": True,
            "ustni_okruhy": ["Ochrana před úrazem elektrickým proudem"],
            "ustni_vyhovujici": 5,
            "ustni_celkem": 5,
            "ustni_vysledek": "Prospěl",
            "ustni_hodnoceni": "Prospěl — prokázal bezpečné postupy (5/5).",
            "celkovy_vyrok": "PROSPĚL",
            "overil_komisar": "Martin Pokorný (3404)",
        }

        contradictory_cases = [
            ("failed_education", {"predpoklad_vzdelani": False}),
            ("failed_experience", {"predpoklad_praxe": False}),
            ("failed_health", {"predpoklad_zdravotni": False}),
            ("failed_written_score", {"skore_pct": 75, "spravne_odpovedi": 15, "celkem_otazek": 20}),
            ("failed_oral_verdict", {"ustni_vysledek": "Neprospěl", "ustni_hodnoceni": "Neprospěl z ochrany NN."}),
            ("missing_examiner_proof", {"overil_komisar": None}),
            ("unauthorized_examiner", {"overil_komisar": "Cizí Hodnotitel (9999)"}),
        ]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            for label, override in contradictory_cases:
                with self.subTest(case=label):
                    payload = {**base_verified, **override}
                    # 1. Cesta přes polarita-akademie-bridge.py musí vyvolat ValueError.
                    bridge_kwargs = {
                        "course": "AKAD-E2A-ELEKTRO",
                        "spis": payload["spis"],
                        "cislo_osvedceni": payload["cislo_osvedceni"],
                        "jmeno": payload["jmeno"],
                        "prijmeni": payload["prijmeni"],
                        "ucastnik_kod": payload["ucastnik_kod"],
                        "provedeno": payload["provedeno"],
                        "skore_pct": payload["skore_pct"],
                        "predseda": payload["predseda"],
                        "clen_1": payload["clen_1"],
                        "clen_2": payload["clen_2"],
                        "predpoklad_vzdelani": payload["predpoklad_vzdelani"],
                        "predpoklad_praxe": payload["predpoklad_praxe"],
                        "predpoklad_zdravotni": payload["predpoklad_zdravotni"],
                        "ustni_okruhy": payload["ustni_okruhy"],
                        "ustni_vysledek": payload["ustni_vysledek"],
                        "ustni_hodnoceni": payload["ustni_hodnoceni"],
                        "celkovy_vyrok": payload["celkovy_vyrok"],
                        "overil_komisar": payload["overil_komisar"],
                    }
                    with self.assertRaises(ValueError):
                        akademie_bridge.build_commission_protocol_draft(**bridge_kwargs)

                    # 2. Přímá cesta přes akademie_doklady.py CLI musí tutéž rozpornou sadu rovněž odmítnout (ValueError + nenulový exit).
                    json_file = tmp_dir / f"{label}.json"
                    cli_payload = {k: v for k, v in payload.items() if v is not None}
                    json_file.write_text(json.dumps(cli_payload, ensure_ascii=False), encoding="utf-8")

                    with self.assertRaises(ValueError):
                        akademie_doklady.main(
                            ["--template", "protokol", "--input-json", str(json_file), "--check-only"]
                        )

                    proc = subprocess.run(
                        [
                            sys.executable,
                            str(DOKLADY_PATH),
                            "--template",
                            "protokol",
                            "--input-json",
                            str(json_file),
                            "--check-only",
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertNotEqual(proc.returncode, 0, f"CLI musí odmítnout rozpornou sadu '{label}'.")

            # 3. Úplná bezrozporná sada musí projít jak v bridge, tak v akademie_doklady.py CLI (exit 0).
            valid_json = tmp_dir / "valid_protocol.json"
            valid_json.write_text(json.dumps(base_verified, ensure_ascii=False), encoding="utf-8")
            proc_ok = subprocess.run(
                [
                    sys.executable,
                    str(DOKLADY_PATH),
                    "--template",
                    "protokol",
                    "--input-json",
                    str(valid_json),
                    "--check-only",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
            self.assertIn('"status": "ok"', proc_ok.stdout)


class TestCertificateExpiryBoundaryN33(unittest.TestCase):
    """N33: Osvědčení je platné den před koncem i v poslední den platnosti (zbyva_dnu == 0), neplatné až den poté (-1) nebo při None."""

    def _dispatch_get(self, path: str, query_result: object) -> tuple[int, object, str]:
        captured: dict[str, object] = {}

        handler = object.__new__(kernel_server.Handler)
        handler.command = "GET"
        handler.path = path
        handler.headers = {}
        handler.server = SimpleNamespace(data={"entity": "termin"}, directory=KERNEL_DIR)

        def fake_reply(status, payload, mime="application/json", tag=None):
            captured["status"] = status
            captured["payload"] = payload
            captured["mime"] = mime

        handler.reply = fake_reply
        with mock.patch.object(kernel_server, "query", return_value=query_result):
            handler.dispatch()
        return int(captured["status"]), captured["payload"], str(captured["mime"])

    def _cert_row(self, zbyva_dnu: int | None, semafor: str, stav: str = "platne") -> dict[str, object]:
        return {
            "protokol": "00000000-0000-4000-8000-000000000001",
            "spis": "POL-2026-00301",
            "cislo_osvedceni": "AKAD-2026-00301",
            "druh": "elektrotechnik",
            "ucastnik_kod": "UC-2026-301",
            "kurz_kod": "AKAD-E2A-ELEKTRO",
            "skore_pct": 92,
            "provedeno": "2023-06-15",
            "platnost_do": "2026-06-15",
            "stav": stav,
            "zbyva_dnu": zbyva_dnu,
            "semafor": semafor,
            "overeni_kod": "POL-AK-1234-5678-9ABC",
        }

    def test_remaining_days_and_validity_helper_boundaries(self) -> None:
        self.assertEqual(kernel_server.remaining_days_or_expired({"zbyva_dnu": 1}), 1)
        self.assertEqual(kernel_server.remaining_days_or_expired({"zbyva_dnu": 0}), 0)
        self.assertEqual(kernel_server.remaining_days_or_expired({"zbyva_dnu": -1}), -1)
        self.assertEqual(kernel_server.remaining_days_or_expired({"zbyva_dnu": None}), -1)
        self.assertEqual(kernel_server.remaining_days_or_expired({"zbyva_dnu": True}), -1)
        self.assertEqual(kernel_server.remaining_days_or_expired({"zbyva_dnu": False}), -1)
        self.assertEqual(kernel_server.remaining_days_or_expired({}), -1)

        # Den před koncem (1), poslední den platnosti (0), den po konci (-1), chybějící hodnota (None)
        self.assertTrue(kernel_server.je_osvedceni_platne({"stav": "platne", "zbyva_dnu": 1}))
        self.assertTrue(kernel_server.je_osvedceni_platne({"stav": "platne", "zbyva_dnu": 0}))
        self.assertFalse(kernel_server.je_osvedceni_platne({"stav": "platne", "zbyva_dnu": -1}))
        self.assertFalse(kernel_server.je_osvedceni_platne({"stav": "platne", "zbyva_dnu": None}))
        self.assertFalse(kernel_server.je_osvedceni_platne({"stav": "zneplatneno", "zbyva_dnu": 0}))
        self.assertFalse(kernel_server.je_osvedceni_platne({"stav": "ceka_decisions", "zbyva_dnu": 1}))

    def test_http_api_public_verify_and_registry_agree_on_all_boundary_dates(self) -> None:
        code = "POL-AK-1234-5678-9ABC"
        cases = [
            ("day_before_expiry", 1, "t7", True, "(1 d)"),
            ("last_day_of_validity", 0, "t7", True, "(0 d)"),
            ("day_after_expiry", -1, "expirovano", False, "(-1 d)"),
            ("missing_remaining_days", None, "expirovano", False, "(—)"),
        ]

        for label, days, semafor, expected_valid, expected_days_txt in cases:
            with self.subTest(case=label, zbyva_dnu=days):
                row_api = self._cert_row(days, semafor)
                st_api, body_api, _ = self._dispatch_get(f"/api/overeni/{code}", dict(row_api))
                self.assertEqual(st_api, 200)
                self.assertIsInstance(body_api, dict)
                self.assertTrue(body_api["nalezeno"])
                self.assertIs(body_api["platne"], expected_valid)
                self.assertEqual(body_api["zbyva_dnu"], days)

                st_html, raw_html, _ = self._dispatch_get(f"/overeni?code={code}", dict(row_api))
                self.assertEqual(st_html, 200)
                html = raw_html.decode("utf-8") if isinstance(raw_html, bytes) else str(raw_html)
                if expected_valid:
                    self.assertIn("PLATNÉ OSVĚDČENÍ", html)
                    self.assertNotIn("NEPLATNÉ / EXPIROVANÉ OSVĚDČENÍ", html)
                else:
                    self.assertIn("NEPLATNÉ / EXPIROVANÉ OSVĚDČENÍ", html)

                st_reg_api, body_reg_api, _ = self._dispatch_get("/api/zkousky", [dict(row_api)])
                self.assertEqual(st_reg_api, 200)
                self.assertEqual(body_reg_api["pocet"], 1)
                self.assertIs(body_reg_api["zkousky"][0]["platne"], expected_valid)

                st_reg_html, raw_reg_html, _ = self._dispatch_get("/zkousky", [dict(row_api)])
                self.assertEqual(st_reg_html, 200)
                reg_html = raw_reg_html.decode("utf-8") if isinstance(raw_reg_html, bytes) else str(raw_reg_html)
                self.assertIn(expected_days_txt, reg_html)
                if expected_valid:
                    self.assertNotIn("EXPIROVÁNO", reg_html)
                else:
                    self.assertIn("EXPIROVÁNO", reg_html)

    def test_sql_view_and_reminder_horizon_match_last_day_valid_rule(self) -> None:
        sql_text = AKADEMIE_ZKOUSKY_SQL_PATH.read_text(encoding="utf-8")
        self.assertIn("(platnost_do - current_date) AS zbyva_dnu", sql_text)
        self.assertIn("WHEN platnost_do IS NULL OR (platnost_do - current_date) < 0 THEN 'expirovano'", sql_text)
        self.assertIn(
            "(stav = 'platne' AND platnost_do IS NOT NULL AND (platnost_do - current_date) >= 0) AS platne",
            sql_text,
        )

        server_text = KERNEL_SERVER_PATH.read_text(encoding="utf-8")
        self.assertNotIn('row.get("zbyva_dnu") or -1', server_text)

        today = "2026-06-15"
        reminder_rows = [
            {
                "protokol": "00000000-0000-4000-8000-000000000101",
                "spis": "POL-2026-00311",
                "druh": "elektrotechnik",
                "ucastnik_kod": "UC-311",
                "stav": "platne",
                "platnost_do": "2026-06-16",  # den před koncem (+1)
            },
            {
                "protokol": "00000000-0000-4000-8000-000000000102",
                "spis": "POL-2026-00312",
                "druh": "elektrotechnik",
                "ucastnik_kod": "UC-312",
                "stav": "platne",
                "platnost_do": "2026-06-15",  # poslední den platnosti (0)
            },
            {
                "protokol": "00000000-0000-4000-8000-000000000103",
                "spis": "POL-2026-00313",
                "druh": "elektrotechnik",
                "ucastnik_kod": "UC-313",
                "stav": "platne",
                "platnost_do": "2026-06-14",  # den po konci (-1)
            },
        ]
        eval_res = akademie_bridge.evaluate_reminders(reminder_rows, today=today)
        by_spis = {item["spis"]: item for item in eval_res["reminders"]}
        self.assertEqual(by_spis["POL-2026-00311"]["zbyva_dnu"], 1)
        self.assertEqual(by_spis["POL-2026-00311"]["semafor"], "t7")
        self.assertEqual(by_spis["POL-2026-00312"]["zbyva_dnu"], 0)
        self.assertEqual(by_spis["POL-2026-00312"]["semafor"], "t7")
        self.assertEqual(by_spis["POL-2026-00313"]["zbyva_dnu"], -1)
        self.assertEqual(by_spis["POL-2026-00313"]["semafor"], "expirovano")


class TestWaveDMoodleCertificateGateAndStudyFlow(unittest.TestCase):
    """Wave D: dvoustupňová brána dokladu E2A/Vedoucí, lekce před testem, průvodce studiem a návod na loginu."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.php_source = MOODLE_PROVISION_PHP_PATH.read_text(encoding="utf-8")
        cls.data = json.loads(DATA_JSON_PATH.read_text(encoding="utf-8"))
        cls.courses_by_code = {c["code"]: c for c in cls.data["courses"]}

    def test_varianta_a_titles_prices_and_two_stage_metadata(self) -> None:
        expected = {
            "AKAD-POUCENA": ("Školení osob poučených v elektrotechnice", 1490, False),
            "AKAD-E2A-ELEKTRO": (
                "Elektrotechnik (E2A) — online příprava + prezenční komisionální přezkoušení",
                3900,
                True,
            ),
            "AKAD-E2A-VEDOUCI": (
                "Vedoucí elektrotechnik (E2A) — online příprava + prezenční komisionální přezkoušení",
                4900,
                True,
            ),
            "AKAD-TRENAZER-RT": ("Zkušební trenažér revizního technika (TIČR)", 2490, False),
        }
        for code, (name, price, req_in_person) in expected.items():
            course = self.courses_by_code[code]
            self.assertEqual(course["name"], name)
            self.assertEqual(course["price_czk"], price)
            self.assertIs(course["requires_in_person_exam"], req_in_person)
            if req_in_person:
                self.assertEqual(
                    course["online_prep_confirmation_title"],
                    "Potvrzení o absolvování online přípravy a výběr termínu prezenční zkoušky",
                )
                self.assertIsNotNone(course["offline_quiz"])
                self.assertEqual(course["offline_quiz"]["passing_grade_pct"], 80)
            if code in akademie_bridge.COURSE_CONFIG:
                self.assertEqual(akademie_bridge.COURSE_CONFIG[code]["kurz"], name)
                self.assertIs(akademie_bridge.COURSE_CONFIG[code]["requires_in_person_exam"], req_in_person)

    def test_php_lesson_before_quiz_availability_gate(self) -> None:
        src = self.php_source
        self.assertTrue(src.startswith("<?php"))
        # Lekce musí vracet pole cm objektů a předávat se do polarita_ensure_quiz.
        self.assertIn("$lessonCms = polarita_ensure_lessons($course, $shortname, $courseData['modules'] ?? []);", src)
        self.assertIn("$quiz = polarita_ensure_quiz($course, $courseData, $qResult['by_category'], $lessonCms);", src)

        m_quiz_fn = re.search(
            r"function polarita_ensure_quiz\(.*?\n\}\n",
            src,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(m_quiz_fn)
        quiz_fn = m_quiz_fn.group(0)
        self.assertIn("!$isTrenazer && !empty($lessonCms)", quiz_fn)
        self.assertIn("'type' => 'completion'", quiz_fn)
        self.assertIn("'cm' => (int)$lessonCm->id", quiz_fn)
        self.assertIn("'e' => 1", quiz_fn)
        self.assertIn("$quizOptions['availabilityconditionsjson'] = json_encode($quizAvailability, JSON_THROW_ON_ERROR);", quiz_fn)
        self.assertIn("json_decode($cm->availability ?? 'null', true) != $quizAvailability", quiz_fn)

    def test_php_two_stage_certificate_gate_blocks_online_only_unlock(self) -> None:
        src = self.php_source
        # Prezenční offlinequiz se musí zajistit dříve než výsledný certifikát.
        pos_offline = src.index("polarita_ensure_offlinequiz($course, $shortname")
        pos_prep = src.index("polarita_ensure_online_prep_confirmation($course, $courseData, $quiz)")
        pos_cert = src.index("polarita_ensure_certificate($course, $courseData, $quiz, $offlineQuiz)")
        self.assertLess(pos_offline, pos_prep)
        self.assertLess(pos_prep, pos_cert)

        # Mezistupeň po online testu (>= 80 %): potvrzení online přípravy + výběr termínu.
        m_prep_fn = re.search(
            r"function polarita_ensure_online_prep_confirmation\(.*?\n\}\n",
            src,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(m_prep_fn)
        prep_fn = m_prep_fn.group(0)
        self.assertIn("Potvrzení o absolvování online přípravy a výběr termínu prezenční zkoušky", prep_fn)
        self.assertIn('"{$shortname}-ONLINE-PREP"', prep_fn)
        self.assertIn("'type' => 'grade', 'id' => $quizGradeItemId, 'min' => $passingPct", prep_fn)
        self.assertIn("+420 217 217 314", prep_fn)
        self.assertIn("info@polarita.cz", prep_fn)
        self.assertIn("nenahrazuje konečný doklad o složení zkoušky", prep_fn)

        # Konečný doklad pro E2A/Vedoucí vyžaduje složenou AND podmínku: online test >= 80 % A prezenční test >= 80 % + completion.
        m_cert_fn = re.search(
            r"function polarita_ensure_certificate\(.*?\n\}\n",
            src,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(m_cert_fn)
        cert_fn = m_cert_fn.group(0)
        self.assertIn("if ($requiresInPerson)", cert_fn)
        self.assertIn("'op' => '&'", cert_fn)
        self.assertIn("['type' => 'grade', 'id' => $quizGradeItemId, 'min' => $passingPct]", cert_fn)
        self.assertIn("['type' => 'grade', 'id' => $offlineGradeItemId, 'min' => $offlinePassingPct]", cert_fn)
        self.assertIn("['type' => 'completion', 'cm' => (int)$offlineQuiz->cmid, 'e' => 1]", cert_fn)
        self.assertIn("'showc' => [true, true, true]", cert_fn)
        # Automatické vydání i e-mailování studentům zůstávají vypnuté.
        self.assertIn("'emailstudents' => 0", cert_fn)
        self.assertIn("'issueautomatically' => 0", cert_fn)

    def test_php_student_study_guidance_and_login_auth_instructions(self) -> None:
        src = self.php_source
        # Přihlašovací stránka Moodle (auth_instructions) pro nové návštěvníky + poznámka k OIDC pro zaměstnance.
        self.assertIn("set_config('auth_instructions', $authInstructions);", src)
        self.assertIn('href="https://www.polarita.cz/akademie/">Ještě nemám kurz – vybrat kurz</a>', src)
        self.assertIn("Ředitelství Polarity", src)
        self.assertIn("výhradně pro zaměstnance", src)

        # Průvodce kurzem: osnova, "Začít první lekci", "Pokračovat".
        self.assertIn("Osnova kurzu", src)
        self.assertIn("Začít první lekci", src)
        self.assertIn("Pokračovat", src)

        # Zadání online testu: rozsah, limit, hranice, 2 pokusy, opravný 2. pokus, kontakt podpory po vyčerpání pokusů.
        self.assertIn("časový limit {$timeLimit} minut", src)
        self.assertIn("hranice úspěchu {$passingPct} %", src)
        self.assertIn("maximálně {$attempts} pokusy", src)
        self.assertIn("opravný 2. pokus", src)
        self.assertIn("Po vyčerpání obou pokusů", src)
        self.assertIn("+420 217 217 314", src)
        self.assertIn("info@polarita.cz", src)

        # Ověření E2A parametrů z akademie-kurzy-data.json: 25 otázek, 45 minut, 80 %, 2 pokusy.
        e2a_quiz = self.courses_by_code["AKAD-E2A-ELEKTRO"]["quiz"]
        self.assertEqual(e2a_quiz["question_count"], 25)
        self.assertEqual(e2a_quiz["time_limit_minutes"], 45)
        self.assertEqual(e2a_quiz["passing_grade_pct"], 80)
        self.assertEqual(e2a_quiz["attempts_allowed"], 2)

    def test_bridge_require_in_person_blocks_online_only_pass(self) -> None:
        enrolled = [
            {"id": 201, "fullname": "Online Jen", "email": "online.jen@priklad.cz", "roles": ["student"]},
            {"id": 202, "fullname": "Komplet Prosel", "email": "komplet@priklad.cz", "roles": ["student"]},
            {"id": 203, "fullname": "Neprosel Prezencni", "email": "neprosel@priklad.cz", "roles": ["student"]},
        ]
        grades = {
            "usergrades": [
                {
                    "userid": 201,
                    "gradeitems": [
                        {"itemtype": "mod", "itemmodule": "quiz", "graderaw": 96.0, "grademin": 0.0, "grademax": 100.0},
                    ],
                },
                {
                    "userid": 202,
                    "gradeitems": [
                        {"itemtype": "mod", "itemmodule": "quiz", "graderaw": 84.0, "grademin": 0.0, "grademax": 100.0},
                        {"itemtype": "mod", "itemmodule": "offlinequiz", "graderaw": 88.0, "grademin": 0.0, "grademax": 100.0},
                    ],
                },
                {
                    "userid": 203,
                    "gradeitems": [
                        {"itemtype": "mod", "itemmodule": "quiz", "graderaw": 92.0, "grademin": 0.0, "grademax": 100.0},
                        {"itemtype": "mod", "itemmodule": "offlinequiz", "graderaw": 75.0, "grademin": 0.0, "grademax": 100.0},
                    ],
                },
            ]
        }
        passing = akademie_bridge.filter_passing_moodle_users(enrolled, grades, require_in_person=True)
        self.assertEqual([u["user_id"] for u in passing], [202])
        self.assertEqual(passing[0]["online_score_pct"], 84.0)
        self.assertEqual(passing[0]["offline_score_pct"], 88.0)


class TestWaveDIdempotentEnrolmentAndResendAccess(unittest.TestCase):
    """Wave D: idempotentní zápis při opakovaném potvrzení platby, přímá URL kurzu a --resend-access."""

    def test_repeated_payment_confirmation_is_strictly_idempotent_and_returns_direct_course_url(self) -> None:
        users_by_email: dict[str, dict[str, object]] = {}
        enrolments: set[tuple[int, str]] = set()
        next_uid = 500
        course_ids = {"AKAD-E2A-ELEKTRO": 4}

        def fake_moodle_executor(_container: str, payload: dict[str, object]) -> dict[str, object]:
            nonlocal next_uid
            self.assertEqual(payload["action"], "enroll")
            email = str(payload["email"]).lower()
            course = str(payload["course"])
            cid = course_ids[course]
            created_user = False
            if email not in users_by_email:
                next_uid += 1
                users_by_email[email] = {"user_id": next_uid, "username": email, "email": email}
                created_user = True
            user = users_by_email[email]
            uid = int(user["user_id"])
            key = (uid, course)
            already_enrolled = key in enrolments
            created_enrolment = False
            if not already_enrolled:
                enrolments.add(key)
                created_enrolment = True
            return {
                "user_id": uid,
                "username": user["username"],
                "email": email,
                "course_id": cid,
                "course_shortname": course,
                "course_url": f"{payload['base_url']}/course/view.php?id={cid}",
                "created_user": created_user,
                "created_enrolment": created_enrolment,
                "already_enrolled": already_enrolled,
                "idempotent_replay": (not created_user and already_enrolled),
                "enrolled": True,
                "enrolment_count": sum(1 for item in enrolments if item == key),
                "order_ref": payload["order_ref"],
            }

        first = akademie_zapis.enroll_participant_idempotent(
            email="elektrikar.e2a@priklad.cz",
            firstname="Karel",
            lastname="Dvořák",
            course="AKAD-E2A-ELEKTRO",
            order_ref="ORD-90042",
            payment_status="captured",
            executor=fake_moodle_executor,
        )
        second = akademie_zapis.enroll_participant_idempotent(
            email="elektrikar.e2a@priklad.cz",
            firstname="Karel",
            lastname="Dvořák",
            course="AKAD-E2A-ELEKTRO",
            order_ref="ORD-90042",
            payment_status="captured",
            executor=fake_moodle_executor,
        )

        self.assertTrue(first["created_user"])
        self.assertTrue(first["created_enrolment"])
        self.assertFalse(first["idempotent_replay"])
        self.assertEqual(first["course_url"], "https://akademie.polarita.cz/course/view.php?id=4")

        # Opakované potvrzení platby nesmí vytvořit duplicitního uživatele ani duplicitní zápis.
        self.assertFalse(second["created_user"])
        self.assertFalse(second["created_enrolment"])
        self.assertTrue(second["already_enrolled"])
        self.assertTrue(second["idempotent_replay"])
        self.assertEqual(second["user_id"], first["user_id"])
        self.assertEqual(second["enrolment_count"], 1)
        self.assertEqual(second["course_url"], "https://akademie.polarita.cz/course/view.php?id=4")
        self.assertEqual(len(users_by_email), 1)
        self.assertEqual(len(enrolments), 1)

        # Neuhrazená objednávka nesmí zapsat účastníka.
        with self.assertRaises(akademie_zapis.InputValidationError):
            akademie_zapis.enroll_participant_idempotent(
                email="elektrikar.e2a@priklad.cz",
                firstname="Karel",
                lastname="Dvořák",
                course="AKAD-E2A-ELEKTRO",
                order_ref="ORD-90043",
                payment_status="awaiting",
                executor=fake_moodle_executor,
            )

    def test_resend_access_distinguishes_unpaid_missing_failed_and_resent(self) -> None:
        sent_emails: list[dict[str, object]] = []
        lookup_calls: list[tuple[str, str]] = []

        def fake_sender(mail_payload: dict[str, object]) -> dict[str, object]:
            sent_emails.append(dict(mail_payload))
            to_addr = str(mail_payload.get("to") or "")
            return {
                "ok": True,
                "accepted": True,
                "sent": True,
                "transport_confirmed": True,
                "transport": "forpsi_smtp_ssl",
                "accepted_recipients": [to_addr],
                "refused_recipients": [],
                "smtp_response": "250 2.0.0 OK",
                "message_id": "<resend-90042@polarita.cz>",
            }

        # (a) Neuhrazená objednávka -> nesmí volat Moodle ani odeslat e-mail.
        def should_not_lookup(email: str, course: str) -> dict[str, object]:
            lookup_calls.append((email, course))
            raise AssertionError("U neuhrazené objednávky se nesmí ověřovat zápis v Moodle.")

        res_unpaid = akademie_zapis.resend_access_for_order(
            order_ref="ORD-90051",
            email="ucastnik@priklad.cz",
            course="AKAD-E2A-ELEKTRO",
            payment_status="awaiting",
            enrolment_lookup=should_not_lookup,
            email_sender=fake_sender,
        )
        self.assertFalse(res_unpaid["ok"])
        self.assertEqual(res_unpaid["status"], "unpaid_order")
        self.assertFalse(res_unpaid["resend_performed"])
        self.assertFalse(res_unpaid["creates_new_order"])
        self.assertFalse(res_unpaid["creates_duplicate_enrolment"])
        self.assertEqual(lookup_calls, [])
        self.assertEqual(sent_emails, [])

        # (b1) Uhrazeno, ale zápis v Moodle chybí -> enrolment_missing, bez odeslání e-mailu.
        res_missing = akademie_zapis.resend_access_for_order(
            order_ref="ORD-90052",
            email="ucastnik@priklad.cz",
            course="AKAD-E2A-ELEKTRO",
            payment_status="paid",
            enrolment_lookup=lambda _e, _c: {"user_found": False, "enrolled": False, "enrolment_count": 0},
            email_sender=fake_sender,
        )
        self.assertFalse(res_missing["ok"])
        self.assertEqual(res_missing["status"], "enrolment_missing")
        self.assertFalse(res_missing["enrolment_verified"])
        self.assertFalse(res_missing["resend_performed"])
        self.assertFalse(res_missing["creates_new_order"])
        self.assertEqual(sent_emails, [])

        # (b2) Uhrazeno, ale dotaz do Moodle selže -> enrolment_failed, bez odeslání e-mailu.
        def failing_lookup(_email: str, _course: str) -> dict[str, object]:
            raise akademie_zapis.BridgeExecutionError("Moodle helper dočasně nedostupný.")

        res_failed = akademie_zapis.resend_access_for_order(
            order_ref="ORD-90053",
            email="ucastnik@priklad.cz",
            course="AKAD-E2A-ELEKTRO",
            payment_status="captured",
            enrolment_lookup=failing_lookup,
            email_sender=fake_sender,
        )
        self.assertFalse(res_failed["ok"])
        self.assertEqual(res_failed["status"], "enrolment_failed")
        self.assertFalse(res_failed["enrolment_verified"])
        self.assertFalse(res_failed["resend_performed"])
        self.assertEqual(sent_emails, [])

        # (c) Uhrazeno + aktivní zápis v Moodle -> access_resent s přímou URL kurzu.
        res_ok = akademie_zapis.resend_access_for_order(
            order_ref="ORD-90054",
            email="ucastnik@priklad.cz",
            course="AKAD-E2A-ELEKTRO",
            payment_status="captured",
            enrolment_lookup=lambda _e, _c: {
                "user_found": True,
                "user_id": 77,
                "username": "ucastnik@priklad.cz",
                "suspended": False,
                "course_id": 4,
                "course_shortname": "AKAD-E2A-ELEKTRO",
                "course_fullname": "Elektrotechnik (E2A) — online příprava + prezenční komisionální přezkoušení",
                "course_url": "https://akademie.polarita.cz/course/view.php?id=4",
                "enrolled": True,
                "enrolment_count": 1,
            },
            email_sender=fake_sender,
        )
        self.assertTrue(res_ok["ok"])
        self.assertEqual(res_ok["status"], "access_resent")
        self.assertTrue(res_ok["resend_performed"])
        self.assertTrue(res_ok["enrolment_verified"])
        self.assertEqual(res_ok["enrolment_count"], 1)
        self.assertFalse(res_ok["creates_new_order"])
        self.assertFalse(res_ok["creates_duplicate_enrolment"])
        self.assertEqual(res_ok["course_url"], "https://akademie.polarita.cz/course/view.php?id=4")
        self.assertEqual(len(sent_emails), 1)
        self.assertEqual(sent_emails[0]["to"], "ucastnik@priklad.cz")
        self.assertIn("https://akademie.polarita.cz/course/view.php?id=4", str(sent_emails[0]["body"]))
        self.assertIn("ORD-90054", str(sent_emails[0]["body"]))

    def test_cli_resend_access_flag_and_php_helper_check_enrolment(self) -> None:
        # PHP_HELPER musí obsahovat read-only akci check-enrolment i idempotentní hlášení duplicit.
        self.assertIn("if ($action === 'check-enrolment')", akademie_zapis.PHP_HELPER)
        self.assertIn("'idempotent_replay' => (!$createdUser && $alreadyEnrolled)", akademie_zapis.PHP_HELPER)

        # CLI přepínač --resend-access musí fungovat bez vytváření nové objednávky.
        parsed = akademie_zapis.build_parser().parse_args(
            [
                "--resend-access",
                "--order-ref",
                "ORD-90099",
                "--email",
                "ucastnik@priklad.cz",
                "--course",
                "AKAD-E2A-ELEKTRO",
                "--payment-status",
                "not_paid",
            ]
        )
        self.assertEqual(parsed.command, "resend-access")
        self.assertEqual(parsed.order_ref, "ORD-90099")
        self.assertEqual(parsed.payment_status, "not_paid")

        proc = subprocess.run(
            [
                sys.executable,
                str(ZAPIS_PATH),
                "--resend-access",
                "--order-ref",
                "ORD-90099",
                "--email",
                "ucastnik@priklad.cz",
                "--course",
                "AKAD-E2A-ELEKTRO",
                "--payment-status",
                "not_paid",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 1)
        cli_out = json.loads(proc.stdout)
        self.assertEqual(cli_out["status"], "unpaid_order")
        self.assertFalse(cli_out["creates_new_order"])


class TestWaveEAcademyAuditFixes(unittest.TestCase):
    """Wave E: odstranění klíčů, fail-closed SMTP resend, opravy obsahu/TIČR 2027, 1. běh PDF, losování a kalendář 2027."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.raw_json_text = DATA_JSON_PATH.read_text(encoding="utf-8")
        cls.data = json.loads(cls.raw_json_text)
        cls.courses_by_code = {c["code"]: c for c in cls.data["courses"]}
        cls.questions_by_code = {
            q["code"]: q
            for cat in cls.data["question_categories"]
            for q in cat["questions"]
        }
        cls.php_source = MOODLE_PROVISION_PHP_PATH.read_text(encoding="utf-8")

    def _enrolled_lookup_ok(self, email: str, course: str) -> dict[str, object]:
        return {
            "user_found": True,
            "user_id": 88,
            "username": email,
            "suspended": False,
            "course_id": 4,
            "course_shortname": course,
            "course_fullname": "Elektrotechnik (E2A) — online příprava + prezenční komisionální přezkoušení",
            "course_url": "https://akademie.polarita.cz/course/view.php?id=4",
            "enrolled": True,
            "enrolment_count": 1,
        }

    def test_no_hardcoded_enrol_keys_and_self_enrol_disabled_by_default(self) -> None:
        # 1. Žádné statické enrol_key / hesla v akademie-kurzy-data.json.
        for secret_token in (
            "enrol_key",
            "POLARITA-POUCENA-2026",
            "POLARITA-E2A-2026",
            "POLARITA-VEDOUCI-2026",
            "POLARITA-RT-2026",
        ):
            self.assertNotIn(secret_token, self.raw_json_text)

        for course in self.data["courses"]:
            self.assertNotIn("enrol_key", course)
            self.assertNotIn("password", course)

        # 2. PHP provisioning ve výchozím stavu zakazuje enrol_self (ENROL_INSTANCE_DISABLED) a čistí heslo.
        self.assertIn("function polarita_resolve_runtime_self_enrol_key(", self.php_source)
        self.assertIn("POLARITA_MOODLE_ENROL_KEY_", self.php_source)
        self.assertIn("strlen($key) < 16", self.php_source)
        self.assertIn("ENROL_INSTANCE_DISABLED", self.php_source)
        self.assertIn("$DB->set_field('enrol', 'password', '', ['id' => $selfInstance->id]);", self.php_source)
        self.assertNotIn("$courseData['enrol_key']", self.php_source)

    def test_resend_access_fails_closed_without_transport_or_on_smtp_error(self) -> None:
        # (a) Bez připojeného odesílače -> fail-closed not_sent_no_transport (NIKDY ok=True ani access_resent!).
        res_no_sender = akademie_zapis.resend_access_for_order(
            order_ref="ORD-95001",
            email="ucastnik@priklad.cz",
            course="AKAD-E2A-ELEKTRO",
            payment_status="paid",
            enrolment_lookup=self._enrolled_lookup_ok,
            email_sender=None,
        )
        self.assertFalse(res_no_sender["ok"])
        self.assertEqual(res_no_sender["status"], "not_sent_no_transport")
        self.assertNotEqual(res_no_sender["status"], "access_resent")
        self.assertFalse(res_no_sender["sent"])
        self.assertFalse(res_no_sender["resend_performed"])
        self.assertTrue(res_no_sender["retryable"])
        self.assertFalse(res_no_sender["delivery"]["sent"])

        # (b) Offline síť / chyba SMTP -> fail-closed send_failed (NIKDY ok=True ani access_resent!).
        def offline_sender(_mail: dict[str, object]) -> dict[str, object]:
            raise OSError("Network is unreachable")

        res_offline = akademie_zapis.resend_access_for_order(
            order_ref="ORD-95002",
            email="ucastnik@priklad.cz",
            course="AKAD-E2A-ELEKTRO",
            payment_status="captured",
            enrolment_lookup=self._enrolled_lookup_ok,
            email_sender=offline_sender,
        )
        self.assertFalse(res_offline["ok"])
        self.assertEqual(res_offline["status"], "send_failed")
        self.assertNotEqual(res_offline["status"], "access_resent")
        self.assertFalse(res_offline["sent"])
        self.assertFalse(res_offline["resend_performed"])
        self.assertTrue(res_offline["retryable"])
        self.assertIn("Network is unreachable", str(res_offline.get("error")))

        # (c) Odesílač bez potvrzení přijetí -> fail-closed send_failed.
        res_unconfirmed = akademie_zapis.resend_access_for_order(
            order_ref="ORD-95003",
            email="ucastnik@priklad.cz",
            course="AKAD-E2A-ELEKTRO",
            payment_status="paid",
            enrolment_lookup=self._enrolled_lookup_ok,
            email_sender=lambda _mail: {"sent": False},
        )
        self.assertFalse(res_unconfirmed["ok"])
        self.assertEqual(res_unconfirmed["status"], "send_failed")
        self.assertFalse(res_unconfirmed["sent"])
        self.assertTrue(res_unconfirmed["retryable"])

        # (d) dry_run nesmí tvrdit access_resent ani sent=True.
        res_dry = akademie_zapis.resend_access_for_order(
            order_ref="ORD-95004",
            email="ucastnik@priklad.cz",
            course="AKAD-E2A-ELEKTRO",
            payment_status="paid",
            dry_run=True,
            enrolment_lookup=self._enrolled_lookup_ok,
            email_sender=None,
        )
        self.assertTrue(res_dry["ok"])
        self.assertEqual(res_dry["status"], "dry_run_prepared")
        self.assertNotEqual(res_dry["status"], "access_resent")
        self.assertFalse(res_dry["sent"])
        self.assertFalse(res_dry["resend_performed"])

    def test_forpsi_smtp_sender_delivers_and_confirms_access_resent(self) -> None:
        recorded: dict[str, object] = {}

        class FakeSmtpClient:
            def __init__(self, host: str, port: int, **_kwargs: object) -> None:
                recorded["host"] = host
                recorded["port"] = port
                recorded["ehlo_count"] = 0
                recorded["starttls"] = False
                recorded["quit"] = False

            def ehlo(self) -> None:
                recorded["ehlo_count"] = int(recorded["ehlo_count"]) + 1

            def starttls(self, context=None) -> None:
                recorded["starttls"] = True

            def login(self, user: str, password: str) -> None:
                recorded["login_user"] = user
                recorded["login_pass"] = password

            def send_message(self, msg) -> dict[str, object]:
                recorded["to"] = msg["To"]
                recorded["subject"] = msg["Subject"]
                recorded["message_id"] = msg["Message-ID"]
                recorded["body"] = msg.get_content()
                return {}

            def quit(self) -> None:
                recorded["quit"] = True

        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / "forpsi-info.env"
            env_file.write_text(
                "FORPSI_MAIL_USER=info@polarita.cz\n"
                "FORPSI_MAIL_PASS=tajne-smtp-heslo-123\n"
                "FORPSI_SMTP_HOST=smtp.forpsi.com\n"
                "FORPSI_SMTP_PORT=465\n",
                encoding="utf-8",
            )
            sender = akademie_zapis.build_forpsi_smtp_sender(
                env_file=env_file,
                environ={},
                smtp_factory=lambda h, p, **kw: FakeSmtpClient(h, p, **kw),
            )
            res_ok = akademie_zapis.resend_access_for_order(
                order_ref="ORD-95010",
                email="absolvent@priklad.cz",
                course="AKAD-E2A-ELEKTRO",
                payment_status="paid",
                enrolment_lookup=self._enrolled_lookup_ok,
                email_sender=sender,
            )

        self.assertTrue(res_ok["ok"])
        self.assertTrue(res_ok["sent"])
        self.assertTrue(res_ok["resend_performed"])
        self.assertEqual(res_ok["status"], "access_resent")
        self.assertFalse(res_ok["retryable"])
        self.assertEqual(recorded["host"], "smtp.forpsi.com")
        self.assertEqual(recorded["port"], 465)
        self.assertEqual(recorded["login_user"], "info@polarita.cz")
        self.assertEqual(recorded["to"], "absolvent@priklad.cz")
        self.assertTrue(recorded["quit"])
        self.assertIn("ORD-95010", str(recorded["body"]))

        # Chybějící heslo bez mock factory musí selhat konfigurací (fail-closed).
        with tempfile.TemporaryDirectory() as tmp:
            empty_env = Path(tmp) / "missing.env"
            with self.assertRaises(akademie_zapis.SmtpConfigurationError):
                akademie_zapis.build_forpsi_smtp_sender(env_file=empty_env, environ={})

        # CLI přepínače --send-live-email a --smtp-env-file jsou registrovány.
        parsed = akademie_zapis.build_parser().parse_args(
            [
                "--resend-access",
                "--order-ref",
                "ORD-95011",
                "--email",
                "ucastnik@priklad.cz",
                "--course",
                "AKAD-POUCENA",
                "--payment-status",
                "paid",
                "--send-live-email",
                "--smtp-env-file",
                "/tmp/custom-forpsi.env",
            ]
        )
        self.assertTrue(parsed.send_live_email)
        self.assertEqual(parsed.smtp_env_file, "/tmp/custom-forpsi.env")

    def test_factual_content_fixes_and_ticr_2027_governance_metadata(self) -> None:
        # 1. AKAD-POUCENA: správný název online výstupu + náležitosti zákonného zápisu u zaměstnavatele.
        poucena = self.courses_by_code["AKAD-POUCENA"]
        self.assertEqual(
            poucena["certificate_title"],
            "Potvrzení o absolvování obecné online přípravy osoby poučené",
        )
        poucena_m03 = next(m for m in poucena["modules"] if m["code"] == "POUCENA-M03")["content_html"]
        for phrase in (
            "Potvrzení o absolvování obecné online přípravy osoby poučené",
            "specifikace pracoviště",
            "individuální rozsah",
            "pověřenou znalou osobou",
            "lhůta opakování",
            "podpisy",
        ):
            self.assertIn(phrase.casefold(), poucena_m03.casefold())

        # 2. Platnost dokladů: zkouška osoby znalé = 3 roky, úřední osvědčení RT (TIČR) = 5 let.
        q002 = self.questions_by_code["VEDENI_PROVOZ-002"]
        correct_002 = next(a for a in q002["answers"] if float(a["fraction"]) == 1.0)
        self.assertIn("3 roky", correct_002["text"])
        self.assertIn("5 let", correct_002["text"])
        self.assertIn("TIČR", correct_002["text"])

        q013 = self.questions_by_code["VEDENI_PROVOZ-013"]
        correct_013 = next(a for a in q013["answers"] if float(a["fraction"]) == 1.0)
        self.assertIn("5 let", correct_013["text"])

        ved_m01 = next(m for m in self.courses_by_code["AKAD-E2A-VEDOUCI"]["modules"] if m["code"] == "E2A-VED-M01")["content_html"]
        self.assertIn("tříletou platnost (3 roky)", ved_m01)
        self.assertIn("pětiletou platnost (5 let)", ved_m01)
        self.assertNotIn("revizního technika má platnost maximálně <strong>3 roky</strong>", ved_m01)

        rt_m04 = next(m for m in self.courses_by_code["AKAD-TRENAZER-RT"]["modules"] if m["code"] == "RT-M04")["content_html"]
        self.assertIn("3letou platnost", rt_m04)
        self.assertIn("5letou platnost", rt_m04)
        self.assertNotIn("vedoucích elektrotechniků i revizních techniků", rt_m04)

        # 3. Předseda komise (způsobilost k provádění revizí + výjimka pro provozovatele sítí) a praxe E2A (2 roky / 1 rok).
        q003 = self.questions_by_code["VEDENI_PROVOZ-003"]
        correct_003 = next(a for a in q003["answers"] if float(a["fraction"]) == 1.0)
        self.assertIn("způsobilostí k provádění revizí", correct_003["text"])
        self.assertIn("provozovatele sítí", correct_003["text"])
        self.assertNotIn("vyšší kvalifikací", correct_003["text"])

        q004 = self.questions_by_code["VEDENI_PROVOZ-004"]
        correct_004 = next(a for a in q004["answers"] if float(a["fraction"]) == 1.0)
        self.assertIn("nejméně 2 roky", correct_004["text"])
        self.assertIn("nejméně 1 rok na elektrickém zařízení příslušného druhu a napětí", correct_004["text"])
        self.assertNotIn("dle stupně vzdělání", correct_004["text"])

        self.assertIn("způsobilostí k provádění revizí", ved_m01)
        self.assertIn("provozovatele sítí", ved_m01)
        self.assertIn("nejméně 2 roky odborné praxe, z toho nejméně 1 rok na elektrickém zařízení příslušného druhu a napětí", ved_m01)

        # 4. RT lekce 1: povinné údaje v revizní zprávě.
        rt_m01 = next(m for m in self.courses_by_code["AKAD-TRENAZER-RT"]["modules"] if m["code"] == "RT-M01")["content_html"]
        for mandatory_field in (
            "Datum zahájení a datum ukončení revize",
            "datum předání revizní zprávy",
            "potvrzení o předání nebo převzetí",
            "uznávaným elektronickým podpisem",
        ):
            self.assertIn(mandatory_field.casefold(), rt_m01.casefold())

        # 5. TIČR 2027 versioning & governance metadata na úrovni katalogu, kategorií i každé otázky.
        required_gov_keys = ("verze", "ucinnost_od", "zdroj", "schvalil_garant", "posledni_kontrola_ticr")
        self.assertIn("catalog_governance", self.data)
        for key in required_gov_keys:
            self.assertTrue(str(self.data["catalog_governance"].get(key, "")).strip())
        self.assertEqual(self.data["catalog_governance"]["ucinnost_od"], "2027-01-01")

        for cat in self.data["question_categories"]:
            for key in required_gov_keys:
                self.assertTrue(str(cat.get(key, "")).strip(), f"Chybí {key} v kategorii {cat['code']}")
            for q in cat["questions"]:
                for key in required_gov_keys:
                    self.assertTrue(str(q.get(key, "")).strip(), f"Chybí {key} v otázce {q['code']}")
                self.assertEqual(q["ucinnost_od"], "2027-01-01")

        # 6. Žádné zakázané citace paragrafů ani čísel předpisů/norem dle kanon.json.
        for forbidden_re in (r"§ ?\d", r"\d+/\d{4} Sb\.", r"ČSN ?(EN|IEC|ISO|\d)"):
            self.assertIsNone(re.search(forbidden_re, self.raw_json_text), f"Nalezen zakázaný vzor {forbidden_re} v JSON.")
            self.assertIsNone(re.search(forbidden_re, self.php_source), f"Nalezen zakázaný vzor {forbidden_re} v PHP.")

    def test_php_first_run_customcert_fix_random_quiz_and_2027_calendar(self) -> None:
        src = self.php_source

        # 1. Oprava 1. běhu customcert PDF: data se naplní před factory->create() + okamžitá kontrola a post-condition assert.
        m_cert = re.search(r"function polarita_ensure_certificate\(.*?\n\}\n", src, flags=re.DOTALL)
        self.assertIsNotNone(m_cert)
        cert_fn = m_cert.group(0)
        pos_data_assign = cert_fn.index("$record->data = $jsonData;")
        pos_instance_create = cert_fn.index("$elementInstance = $factory->create($elType, $record);")
        pos_repo_create = cert_fn.index("$elements->create($elementInstance, element_layout::from_record($record));")
        self.assertLess(pos_data_assign, pos_instance_create)
        self.assertLess(pos_instance_create, pos_repo_create)
        self.assertIn("nema po 1. behu ulozena kompletni data prvku", cert_fn)

        # Obohacené prvky šablon: E2A/Vedoucí (platnost_do, predseda_komise, podpis, odborná kvalifikace) a Poučená.
        self.assertIn("platnost_do", src)
        self.assertIn("predseda_komise", src)
        self.assertIn("Podpis předsedy komise", src)
        self.assertIn("Odborná kvalifikace", src)
        self.assertIn("Potvrzení o absolvování obecné online přípravy osoby poučené", src)
        self.assertIn("specifikace pracoviště", src)
        self.assertIn("individuálního rozsahu", src)
        self.assertIn("ověření pověřenou znalou osobou", src)
        self.assertIn("lhůty opakování", src)
        self.assertIn("podpisů obou osob", src)

        # 2. Náhodný výběr otázek v online testech přes question_set_references / add_random_questions.
        self.assertIn("function polarita_plan_random_counts_by_category(", src)
        self.assertIn("function polarita_add_random_slots_for_category(", src)
        self.assertIn("add_random_questions(", src)
        self.assertIn("question_set_references", src)
        self.assertIn("includesubcategories", src)
        self.assertIn("$DB->set_field('quiz_sections', 'shufflequestions', 1", src)
        self.assertIn("$verifiedRandom !== $targetCount || $verifiedFixed !== 0", src)

        # 3. Publikované termíny prezenčních zkoušek od ledna 2027 v kurzovém kalendáři Moodle + kapacita 12 + náhradníci.
        self.assertIn("require_once $CFG->dirroot . '/calendar/lib.php';", src)
        self.assertIn("function polarita_ensure_exam_calendar_events(", src)
        self.assertIn("calendar_event::create($eventPayload, false)", src)
        self.assertIn("2027-01-14", src)
        self.assertIn("2027-01-28", src)
        self.assertIn("2027-02-11", src)
        self.assertIn("09:00 CET", src)
        self.assertIn("waitlist", src.lower())

        for in_person_code in ("AKAD-E2A-ELEKTRO", "AKAD-E2A-VEDOUCI"):
            exam_dates = self.courses_by_code[in_person_code].get("exam_dates")
            self.assertIsInstance(exam_dates, list)
            self.assertGreaterEqual(len(exam_dates), 3)
            for slot in exam_dates:
                self.assertGreaterEqual(slot["date"], "2027-01-01")
                self.assertEqual(slot["capacity"], 12)
                self.assertTrue(slot["waitlist_enabled"])


if __name__ == "__main__":
    unittest.main()
