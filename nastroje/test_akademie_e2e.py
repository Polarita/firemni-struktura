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
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
PROD_DIR = ROOT / "nasazeni" / "produkce"

DATA_JSON_PATH = PROD_DIR / "akademie-kurzy-data.json"
DOKLADY_PATH = PROD_DIR / "akademie_doklady.py"
ZAPIS_PATH = PROD_DIR / "akademie_zapis.py"
BRIDGE_PATH = PROD_DIR / "polarita-akademie-bridge.py"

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


if __name__ == "__main__":
    unittest.main()
