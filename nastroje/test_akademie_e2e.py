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
        args = akademie_bridge.build_parser().parse_args(
            self._base_cli_args(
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
            "predseda": "Václav Šercl (1001)",
            "clen_1": "Martin Pokorný (3404)",
            "clen_2": "Lukáš Král (3403)",
            "predpoklad_vzdelani": True,
            "predpoklad_praxe": True,
            "predpoklad_zdravotni": True,
            "ustni_okruhy": ["Ochrana před úrazem elektrickým proudem"],
            "ustni_vysledek": "Prospěl",
            "ustni_hodnoceni": "Prospěl — prokázal bezpečné postupy.",
            "celkovy_vyrok": "PROSPĚL",
            "overil_komisar": "Martin Pokorný (3404)",
        }

        contradictory_cases = [
            ("failed_education", {"predpoklad_vzdelani": False}),
            ("failed_experience", {"predpoklad_praxe": False}),
            ("failed_health", {"predpoklad_zdravotni": False}),
            ("failed_written_score", {"skore_pct": 74}),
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


if __name__ == "__main__":
    unittest.main()
