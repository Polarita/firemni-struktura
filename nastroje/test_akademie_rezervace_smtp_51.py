#!/usr/bin/env python3
"""Cílená regresní sada Vlny F-3 (Polarita 5.1):
  - Audit 11a: oddělení identity zkoušky (kurz + datum + čas) od sdílené místnosti a data,
  - Audit 11b: dynamické termíny 2027 v interním portálu + autoritativní synchronizace kalendáře
    podle stabilního term_id/external_uid (dynamický čas, mazání zrušených, update in-place),
  - Audit 13: striktní fail-closed ověření SMTP/mail adaptérů (odmítnutí pouhého lokálního Message-ID).
"""

from __future__ import annotations

import ast
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
PROD_DIR = ROOT / "nasazeni" / "produkce"
NASTROJE_DIR = ROOT / "nastroje"

PORTAL_PATH = PROD_DIR / "polarita_vlna34_portal.py"
BRIDGE_PATH = PROD_DIR / "polarita-akademie-bridge.py"
ZAPIS_PATH = PROD_DIR / "akademie_zapis.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


portal = _load_module("polarita_vlna34_portal_f3", PORTAL_PATH)
bridge = _load_module("polarita_akademie_bridge_f3", BRIDGE_PATH)
akademie_zapis = _load_module("akademie_zapis_f3", ZAPIS_PATH)

EXEC_PROFILE = {
    "employee_id": "1001",
    "name": "Václav Šercl",
    "email": "vaclav.sercl@polarita.cz",
    "office": "11",
    "groups": ["11-vedeni", "statutar"],
}


class TestExamBookingIdentityAndNoCollision(unittest.TestCase):
    """Audit 11a: oddělená identita zkoušky (kurz, datum, čas) a nulová kolize E2A vs Vedoucí."""

    def setUp(self) -> None:
        self.store = portal.InMemoryVlna34Backend()

    def test_canonical_2027_terms_have_distinct_course_scoped_codes_on_same_day_and_room(self) -> None:
        terms = self.store.list_exam_terms(active_only=True)
        e2a_terms = [t for t in terms if t["course_code"] == "AKAD-E2A-ELEKTRO"]
        ved_terms = [t for t in terms if t["course_code"] == "AKAD-E2A-VEDOUCI"]

        self.assertEqual([t["exam_date"] for t in e2a_terms], ["2027-01-14", "2027-01-28", "2027-02-11", "2027-02-25"])
        self.assertEqual([t["exam_date"] for t in ved_terms], ["2027-01-14", "2027-01-28", "2027-02-11", "2027-02-25"])

        e2a_codes = {t["term_code"] for t in e2a_terms}
        ved_codes = {t["term_code"] for t in ved_terms}
        self.assertTrue(e2a_codes.isdisjoint(ved_codes), "E2A a Vedoucí nesmí sdílet rezervační kód.")
        self.assertIn("E2A-2027-01-14-0900", e2a_codes)
        self.assertIn("VED-2027-01-14-0900", ved_codes)

        # Sdílená místnost ve stejný den a čas je povolena, identita termínu zůstává oddělená.
        e2a_jan14 = self.store.get_exam_term("E2A-2027-01-14-0900")
        ved_jan14 = self.store.get_exam_term("VED-2027-01-14-0900")
        self.assertIsNotNone(e2a_jan14)
        self.assertIsNotNone(ved_jan14)
        assert e2a_jan14 is not None and ved_jan14 is not None
        self.assertEqual(e2a_jan14["exam_date"], ved_jan14["exam_date"])
        self.assertEqual(e2a_jan14["room"], ved_jan14["room"])
        self.assertNotEqual(e2a_jan14["term_id"], ved_jan14["term_id"])
        self.assertNotEqual(e2a_jan14["external_uid"], ved_jan14["external_uid"])

    def test_full_12_seats_e2a_still_seats_vedouci_same_day_never_on_e2a_waitlist(self) -> None:
        # 1. Obsadit všech 12 míst Elektrotechnika E2A dne 2027-01-14 + 13. uchazeč jde na waitlist E2A.
        for i in range(1, 13):
            res = self.store.enroll_waitlist_atomic(
                term_code="E2A-2027-01-14-0900",
                course_code="AKAD-E2A-ELEKTRO",
                participant_email=f"e2a.{i:02d}@priklad.cz",
                participant_name=f"Elektrotechnik {i:02d}",
            )
            self.assertEqual(res["status"], "CONFIRMED")
            self.assertEqual(res["course_code"], "AKAD-E2A-ELEKTRO")

        e2a_13 = self.store.enroll_waitlist_atomic(
            term_code="E2A-2027-01-14-0900",
            course_code="AKAD-E2A-ELEKTRO",
            participant_email="e2a.13@priklad.cz",
            participant_name="Elektrotechnik 13",
        )
        self.assertEqual(e2a_13["status"], "WAITLISTED")

        # 2. Přihlásit uchazeče o Vedoucího na stejný den 2027-01-14 (sdílená místnost) -> MUSÍ být CONFIRMED 1/12!
        form_body = urlencode({
            "term_code": "VED-2027-01-14-0900",
            "course_code": "AKAD-E2A-VEDOUCI",
            "action": "enroll",
            "participant_name": "Karel Vedoucí",
            "participant_email": "vedouci.01@priklad.cz",
        }).encode("utf-8")
        st, _ct, html_bytes = portal.dispatch_post(
            "/skoleni/waitlist",
            form_body,
            "application/x-www-form-urlencoded",
            EXEC_PROFILE,
            db=self.store,
        )
        self.assertEqual(st, 200)
        self.assertIn("CONFIRMED", html_bytes.decode("utf-8"))

        e2a_rows = self.store.list_waitlist("E2A-2027-01-14-0900")
        ved_rows = self.store.list_waitlist("VED-2027-01-14-0900")
        self.assertEqual(sum(1 for r in e2a_rows if r["status"] == "CONFIRMED"), 12)
        self.assertEqual([r["participant_email"] for r in e2a_rows if r["status"] == "WAITLISTED"], ["e2a.13@priklad.cz"])
        self.assertNotIn("vedouci.01@priklad.cz", [r["participant_email"] for r in e2a_rows])
        self.assertEqual(len(ved_rows), 1)
        self.assertEqual(ved_rows[0]["participant_email"], "vedouci.01@priklad.cz")
        self.assertEqual(ved_rows[0]["status"], "CONFIRMED")
        self.assertEqual(ved_rows[0]["course_code"], "AKAD-E2A-VEDOUCI")

        # 3. Kompatibilita s publikovanými kódy Moodle TERM-E2A-EL-YYYY-MM-DD vs TERM-E2A-VED-YYYY-MM-DD:
        ved_via_pub = self.store.enroll_waitlist_atomic(
            term_code="TERM-E2A-VED-2027-01-14",
            course_code="AKAD-E2A-VEDOUCI",
            participant_email="vedouci.02@priklad.cz",
            participant_name="Vedoucí přes Moodle kód",
        )
        self.assertEqual(ved_via_pub["status"], "CONFIRMED")
        self.assertEqual(ved_via_pub["term_code"], "VED-2027-01-14-0900")
        self.assertEqual(ved_via_pub["course_code"], "AKAD-E2A-VEDOUCI")

        with self.assertRaisesRegex(ValueError, "Nesoulad kurzu"):
            self.store.enroll_waitlist_atomic(
                term_code="TERM-E2A-EL-2027-01-14",
                course_code="AKAD-E2A-VEDOUCI",
                participant_email="kolize.pub@priklad.cz",
                participant_name="Kolize Pub",
            )

    def test_rejects_ambiguous_date_only_code_and_course_mismatch_and_cancelled_term(self) -> None:
        # (a) Nejednoznačný starý kód TERM-2027-01-14 bez rozlišení kurzu -> odmítnout (HTTP 400 + ValueError).
        with self.assertRaisesRegex(ValueError, "Nejednoznačný kód termínu"):
            self.store.enroll_waitlist_atomic(
                term_code="TERM-2027-01-14",
                course_code="AKAD-E2A-VEDOUCI",
                participant_email="kolize@priklad.cz",
                participant_name="Kolize Test",
            )

        bad_ambig = urlencode({
            "term_code": "TERM-2027-01-14",
            "action": "enroll",
            "participant_name": "Kolize Test",
            "participant_email": "kolize@priklad.cz",
        }).encode("utf-8")
        st_amb, _, body_amb = portal.dispatch_post(
            "/skoleni/waitlist", bad_ambig, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store
        )
        self.assertEqual(st_amb, 400)
        self.assertIn("Nejednoznačný kód termínu", body_amb.decode("utf-8"))

        # (b) Nesoulad kurzu a kódu termínu (Vedoucí na E2A kód i obráceně) -> odmítnout!
        with self.assertRaisesRegex(ValueError, "Nesoulad kurzu"):
            self.store.enroll_waitlist_atomic(
                term_code="E2A-2027-01-14-0900",
                course_code="AKAD-E2A-VEDOUCI",
                participant_email="spatny.kurz@priklad.cz",
                participant_name="Špatný Kurz",
            )
        with self.assertRaisesRegex(ValueError, "Nesoulad názvu kurzu"):
            self.store.enroll_waitlist_atomic(
                term_code="E2A-2027-01-14-0900",
                course_name="Vedoucí elektrotechnik (E2A)",
                participant_email="spatny.nazev@priklad.cz",
                participant_name="Špatný Název",
            )

        bad_mismatch = urlencode({
            "term_code": "VED-2027-01-14-0900",
            "course_code": "AKAD-E2A-ELEKTRO",
            "action": "enroll",
            "participant_name": "Nesoulad",
            "participant_email": "nesoulad@priklad.cz",
        }).encode("utf-8")
        st_mis, _, body_mis = portal.dispatch_post(
            "/skoleni/waitlist", bad_mismatch, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store
        )
        self.assertEqual(st_mis, 400)
        self.assertIn("Nesoulad kurzu", body_mis.decode("utf-8"))

        # (c) Zrušený termín nelze rezervovat.
        self.store.cancel_exam_term("EXAM-E2A-2027-01-14", reason="Zrušeno pro zkoušku")
        with self.assertRaisesRegex(ValueError, "CANCELLED"):
            self.store.enroll_waitlist_atomic(
                term_code="E2A-2027-01-14-0900",
                course_code="AKAD-E2A-ELEKTRO",
                participant_email="pozde@priklad.cz",
                participant_name="Pozdě",
            )

    def test_pg_backend_rejects_ambiguous_code_and_creates_terminy_schema(self) -> None:
        pg = portal.PgLhutnikBackend()
        with self.assertRaisesRegex(ValueError, "Nejednoznačný kód termínu"):
            pg.enroll_waitlist_atomic(
                term_code="TERM-2027-01-14",
                course_code="AKAD-E2A-VEDOUCI",
                participant_email="pg.kolize@priklad.cz",
                participant_name="PG Kolize",
            )

        fake_ok = subprocess.CompletedProcess(args=["incus"], returncode=0, stdout="[]\n", stderr="")
        with patch.object(portal.subprocess, "run", return_value=fake_ok) as run_mock:
            pg.list_exam_terms(active_only=True)
        ddl_sql = run_mock.call_args_list[0].kwargs["input"]
        self.assertIn("CREATE TABLE IF NOT EXISTS polarita_vlna34.skoleni_terminy", ddl_sql)
        self.assertIn("skoleni_terminy_active_course_slot_uidx", ddl_sql)
        self.assertIn("E2A-2027-01-14-0900", ddl_sql)
        self.assertIn("VED-2027-01-14-0900", ddl_sql)


class TestPortalDropdown2027AndAuthoritativeCalendarSync(unittest.TestCase):
    """Audit 11b: dynamický 2027 dropdown + cancel 14. ledna + přesun 28. ledna na 13:00 -> přesně 3 události."""

    def setUp(self) -> None:
        self.store = portal.InMemoryVlna34Backend()
        self.cal_store = bridge.InMemoryExamCalendarStore()

    def test_portal_dropdown_shows_2027_terms_and_no_hardcoded_2026_options(self) -> None:
        st, _ct, body = portal.dispatch_get("/skoleni", {}, EXEC_PROFILE, db=self.store)
        self.assertEqual(st, 200)
        html_text = body.decode("utf-8")

        m_sel = re.search(r'<select name="term_code">(.*?)</select>', html_text, re.DOTALL)
        self.assertIsNotNone(m_sel, "Na /skoleni chybí <select name='term_code'>.")
        assert m_sel is not None
        select_html = m_sel.group(1)

        for expected_code in (
            "E2A-2027-01-14-0900",
            "E2A-2027-01-28-0900",
            "E2A-2027-02-11-0900",
            "E2A-2027-02-25-0900",
            "VED-2027-01-14-0900",
            "VED-2027-01-28-0900",
            "VED-2027-02-11-0900",
            "VED-2027-02-25-0900",
        ):
            self.assertIn(f"value='{expected_code}'", select_html)

        self.assertNotIn("TERM-2026-01", select_html)
        self.assertNotIn("TERM-2026-02", select_html)

    def test_cancel_jan14_and_reschedule_jan28_to_1300_leaves_exact_3_events_and_dynamic_time_everywhere(self) -> None:
        # 1. Výchozí synchronizace 4 termínů E2A -> 4 kalendářové události.
        initial_terms = self.store.list_exam_terms(course_code="AKAD-E2A-ELEKTRO", active_only=False)
        sync1 = bridge.sync_exam_calendar_events(initial_terms, self.cal_store, course_code="AKAD-E2A-ELEKTRO")
        self.assertEqual(sync1["created"], 4)
        self.assertEqual(sync1["courses"]["AKAD-E2A-ELEKTRO"]["calendar_events_after"], 4)

        jan28_before = next(
            ev for ev in self.cal_store.list_course_events("AKAD-E2A-ELEKTRO")
            if ev["exam_date"] == "2027-01-28"
        )
        jan28_event_id = jan28_before["id"]
        jan28_uid = jan28_before["external_uid"]
        self.assertEqual(jan28_before["start_time"], "09:00")

        # Přidáme i jednoho studenta na 28. ledna, aby se ověřilo propisování času i do waitlistu.
        enr = self.store.enroll_waitlist_atomic(
            term_code="E2A-2027-01-28-0900",
            course_code="AKAD-E2A-ELEKTRO",
            participant_email="student.jan28@priklad.cz",
            participant_name="Student Leden",
        )
        self.assertEqual(enr["status"], "CONFIRMED")

        # Přidáme i cizí netagovaný duplicitní záznam (simulace starého timestampového importu), musí zmizet!
        self.cal_store.create_event({
            "course_code": "AKAD-E2A-ELEKTRO",
            "name": "Prezenční komisionální zkouška — AKAD-E2A-ELEKTRO (2027-01-28, 09:00 CET)",
            "description": '<div class="polarita-kalendar-termin">stará duplicita 9.00</div>',
            "timestart": jan28_before["timestart"],
            "timeduration": 10800,
        })
        self.assertEqual(len(self.cal_store.list_course_events("AKAD-E2A-ELEKTRO")), 5)

        # 2. Zrušit 14. ledna a přesunout 28. ledna na 13:00 přes živé POST routy portálu!
        st_c, _, _ = portal.dispatch_post(
            "/skoleni/termin",
            urlencode({"term_ref": "EXAM-E2A-2027-01-14", "action": "cancel_term", "reason": "Zrušeno"}).encode("utf-8"),
            "application/x-www-form-urlencoded",
            EXEC_PROFILE,
            db=self.store,
        )
        self.assertEqual(st_c, 200)

        st_r, _, _ = portal.dispatch_post(
            "/skoleni/termin",
            urlencode({
                "term_ref": "EXAM-E2A-2027-01-28",
                "action": "reschedule",
                "new_date": "2027-01-28",
                "new_start_time": "13:00",
            }).encode("utf-8"),
            "application/x-www-form-urlencoded",
            EXEC_PROFILE,
            db=self.store,
        )
        self.assertEqual(st_r, 200)

        # 3. Spustit autoritativní sync kalendáře -> PŘESNĚ 3 události (NIKOLI 5!), update IN PLACE, čas 13:00!
        updated_terms = self.store.list_exam_terms(course_code="AKAD-E2A-ELEKTRO", active_only=False)
        sync2 = bridge.sync_exam_calendar_events(updated_terms, self.cal_store, course_code="AKAD-E2A-ELEKTRO")
        course_events = self.cal_store.list_course_events("AKAD-E2A-ELEKTRO")

        self.assertEqual(len(course_events), 3, f"Očekávány přesně 3 události, nalezeno {len(course_events)}.")
        self.assertEqual(sync2["courses"]["AKAD-E2A-ELEKTRO"]["calendar_events_after"], 3)
        self.assertEqual(sync2["created"], 0, "Přesun termínu nesmí založit novou duplicitní událost!")
        self.assertEqual(sync2["updated"], 3)
        self.assertEqual(sync2["deleted"], 2)  # zrušený 14. leden + sirotčí duplicita

        dates_after = [ev["exam_date"] for ev in course_events]
        self.assertEqual(dates_after, ["2027-01-28", "2027-02-11", "2027-02-25"])
        self.assertNotIn("2027-01-14", dates_after)

        jan28_after = next(ev for ev in course_events if ev["exam_date"] == "2027-01-28")
        self.assertEqual(jan28_after["id"], jan28_event_id, "Událost 28. ledna musí být aktualizována IN PLACE.")
        self.assertEqual(jan28_after["external_uid"], jan28_uid)
        self.assertEqual(jan28_after["start_time"], "13:00")
        self.assertEqual(jan28_after["start_time_cz"], "13.00")
        self.assertEqual(jan28_after["term_code"], "E2A-2027-01-28-1300")
        self.assertIn("13:00", jan28_after["name"])
        self.assertNotIn("09:00", jan28_after["name"])
        self.assertIn("13:00", jan28_after["description"])
        self.assertIn("13.00", jan28_after["description"])
        self.assertNotIn("09:00", jan28_after["description"])
        self.assertNotIn("9.00", jan28_after["description"])

        # 4. Studentský přehled HTML musí ukázat 3 termíny, 28. ledna s 13:00 (13.00) a bez 9.00 ani 14. ledna!
        student_html = self.cal_store.get_student_schedule_html("AKAD-E2A-ELEKTRO")
        self.assertNotIn("2027-01-14", student_html)
        m_row = re.search(r'<tr data-polarita-term-id="EXAM-E2A-2027-01-28">(.*?)</tr>', student_html, re.DOTALL)
        self.assertIsNotNone(m_row)
        assert m_row is not None
        self.assertIn("E2A-2027-01-28-1300", m_row.group(1))
        self.assertIn("13:00", m_row.group(1))
        self.assertIn("13.00", m_row.group(1))
        self.assertNotIn("09:00", m_row.group(1))
        self.assertNotIn("9.00", m_row.group(1))

        # 5. Jednotný pohled /skoleni/terminy.json -> účastník, komise, kalendář i waitlist mají shodný čas 13:00!
        st_j, ct_j, raw_j = portal.dispatch_get(
            "/skoleni/terminy.json",
            {"course_code": ["AKAD-E2A-ELEKTRO"]},
            EXEC_PROFILE,
            db=self.store,
        )
        self.assertEqual(st_j, 200)
        self.assertIn("application/json", ct_j)
        snap = json.loads(raw_j.decode("utf-8"))
        self.assertEqual(snap["active_count"], 3)
        self.assertEqual(len(snap["participant_view"]), 3)
        self.assertEqual(len(snap["commission_view"]), 3)
        self.assertEqual(len(snap["calendar_events"]), 3)

        for view_key in ("participant_view", "commission_view", "calendar_events"):
            rec = next(x for x in snap[view_key] if x["term_id"] == "EXAM-E2A-2027-01-28")
            self.assertEqual(rec["start_time"], "13:00")
            self.assertEqual(rec["start_time_cz"], "13.00")
            self.assertEqual(rec["term_code"], "E2A-2027-01-28-1300")

        wl_student = next(w for w in snap["waitlist"] if w["participant_email"] == "student.jan28@priklad.cz")
        self.assertEqual(wl_student["start_time"], "13:00")
        self.assertEqual(wl_student["term_code"], "E2A-2027-01-28-1300")

        # 6. Portálový dropdown na /skoleni už neobsahuje zrušený 14. leden a ukazuje 28. ledna 13:00!
        st_p, _, html_p = portal.dispatch_get("/skoleni", {}, EXEC_PROFILE, db=self.store)
        self.assertEqual(st_p, 200)
        m_sel = re.search(r'<select name="term_code">(.*?)</select>', html_p.decode("utf-8"), re.DOTALL)
        assert m_sel is not None
        self.assertNotIn("E2A-2027-01-14-0900", m_sel.group(1))
        self.assertIn("E2A-2027-01-28-1300", m_sel.group(1))
        self.assertIn("2027-01-28 13:00", m_sel.group(1))

        # 7. Opakovaný sync je plně idempotentní (stále přesně 3 události, 0 created, 0 deleted).
        sync3 = bridge.sync_exam_calendar_events(updated_terms, self.cal_store, course_code="AKAD-E2A-ELEKTRO")
        self.assertEqual(sync3["created"], 0)
        self.assertEqual(sync3["deleted"], 0)
        self.assertEqual(len(self.cal_store.list_course_events("AKAD-E2A-ELEKTRO")), 3)

        # 8. Vedoucí kurz pro stejný den zůstal nedotčen (stále 4 aktivní termíny).
        ved_terms = self.store.list_exam_terms(course_code="AKAD-E2A-VEDOUCI", active_only=True)
        self.assertEqual(len(ved_terms), 4)

    def test_bridge_cli_sync_exam_calendar_dry_run_and_php_reconciler_contract(self) -> None:
        self.store.cancel_exam_term("EXAM-E2A-2027-01-14", reason="Zrušeno")
        self.store.reschedule_exam_term("EXAM-E2A-2027-01-28", new_start_time="13:00")
        all_terms = self.store.list_exam_terms(course_code="AKAD-E2A-ELEKTRO", active_only=False)

        with tempfile.TemporaryDirectory() as tmp:
            terms_file = Path(tmp) / "terms.json"
            terms_file.write_text(json.dumps({"terms": all_terms}, ensure_ascii=False), encoding="utf-8")
            proc = subprocess.run(
                [
                    sys.executable,
                    str(BRIDGE_PATH),
                    "sync-exam-calendar",
                    "--course",
                    "AKAD-E2A-ELEKTRO",
                    "--input-json",
                    str(terms_file),
                    "--dry-run",
                ],
                capture_output=True,
                text=True,
                check=True,
                timeout=30,
            )
            payload = json.loads(proc.stdout)

        self.assertEqual(payload["status"], "dry_run")
        events = payload["request"]["courses"]["AKAD-E2A-ELEKTRO"]["events"]
        self.assertEqual(len(events), 3)
        jan28 = next(e for e in events if e["exam_date"] == "2027-01-28")
        self.assertEqual(jan28["start_time"], "13:00")
        self.assertEqual(jan28["start_time_cz"], "13.00")
        self.assertEqual(jan28["external_uid"], "polarita-exam:EXAM-E2A-2027-01-28")
        self.assertNotIn("09:00", jan28["name"])
        self.assertNotIn("9.00", jan28["description"])

        # PHP synchronizátor nesmí párovat podle timestart a musí podporovat mazání zrušených událostí.
        php_src = bridge.MOODLE_SYNC_CALENDAR_PHP
        self.assertIn("data-polarita-external-uid", php_src)
        self.assertIn("$calEv->delete(false)", php_src)
        self.assertIn("$DB->set_field('event', 'uuid'", php_src)
        self.assertNotIn("'timestart' => $timestart", php_src)


class TestFailClosedSmtpAdapters(unittest.TestCase):
    """Audit 13: žádný adaptér nesmí hlásit úspěch jen po přidělení lokálního Message-ID bez přenosu."""

    @staticmethod
    def _enrolled_lookup(_email: str, _course: str) -> dict[str, object]:
        return {
            "user_found": True,
            "user_id": 88,
            "username": "ucastnik@priklad.cz",
            "suspended": False,
            "course_id": 4,
            "course_shortname": "AKAD-E2A-ELEKTRO",
            "course_fullname": "Elektrotechnik (E2A)",
            "course_url": "https://akademie.polarita.cz/course/view.php?id=4",
            "enrolled": True,
            "enrolment_count": 1,
        }

    def test_rejects_local_message_id_only_and_unconfirmed_and_spool_adapters(self) -> None:
        unconfirmed_cases = [
            (
                "local_msgid_only",
                {"message_id": "<local-only-001@polarita.cz>"},
                "not_sent_unconfirmed_transport",
            ),
            (
                "sent_true_without_transport_confirmation",
                {"sent": True, "accepted": True, "message_id": "<fake-002@polarita.cz>"},
                "not_sent_unconfirmed_transport",
            ),
            (
                "missing_remote_server_response",
                {
                    "ok": True,
                    "sent": True,
                    "accepted": True,
                    "transport_confirmed": True,
                    "transport": "smtp_tls",
                    "accepted_recipients": ["ucastnik@priklad.cz"],
                    "message_id": "<no-resp-003@polarita.cz>",
                },
                "not_sent_unconfirmed_transport",
            ),
            (
                "missing_accepted_recipients",
                {
                    "ok": True,
                    "sent": True,
                    "accepted": True,
                    "transport_confirmed": True,
                    "transport": "smtp_tls",
                    "smtp_response": "250 OK",
                    "message_id": "<no-rcpt-004@polarita.cz>",
                },
                "not_sent_unconfirmed_transport",
            ),
            (
                "local_spool_adapter",
                {
                    "ok": True,
                    "sent": True,
                    "accepted": True,
                    "transport_confirmed": True,
                    "transport": "local_spool",
                    "accepted_recipients": ["ucastnik@priklad.cz"],
                    "smtp_response": "spooled",
                    "message_id": "<spool-005@polarita.cz>",
                },
                "queued_local_only",
            ),
            (
                "queued_local_flag",
                {"queued": True, "message_id": "<queue-006@polarita.cz>"},
                "queued_local_only",
            ),
            (
                "mismatched_recipient",
                {
                    "ok": True,
                    "sent": True,
                    "accepted": True,
                    "transport_confirmed": True,
                    "transport": "forpsi_smtp_ssl",
                    "accepted_recipients": ["jiny@priklad.cz"],
                    "smtp_response": "250 OK",
                    "message_id": "<wrong-rcpt-007@polarita.cz>",
                },
                "send_failed",
            ),
            (
                "refused_recipient",
                {
                    "ok": True,
                    "sent": True,
                    "accepted": True,
                    "transport_confirmed": True,
                    "transport": "forpsi_smtp_ssl",
                    "accepted_recipients": ["ucastnik@priklad.cz"],
                    "refused_recipients": ["ucastnik@priklad.cz"],
                    "smtp_response": "550 User unknown",
                    "message_id": "<refused-008@polarita.cz>",
                },
                "send_failed",
            ),
            (
                "pluggable_smtp_451_with_positive_flags",
                {
                    "ok": True,
                    "sent": True,
                    "accepted": True,
                    "delivered": True,
                    "transport_confirmed": True,
                    "transport": "custom_smtp_tls",
                    "accepted_recipients": ["ucastnik@priklad.cz"],
                    "refused_recipients": [],
                    "smtp_response": "451 4.7.1 Try again later",
                    "message_id": "<smtp451-009@polarita.cz>",
                },
                "send_failed",
            ),
            (
                "pluggable_smtp_550_with_positive_flags",
                {
                    "ok": True,
                    "sent": True,
                    "accepted": True,
                    "delivered": True,
                    "transport_confirmed": True,
                    "transport": "custom_smtp_tls",
                    "accepted_recipients": ["ucastnik@priklad.cz"],
                    "refused_recipients": [],
                    "smtp_response": "550 5.1.1 User unknown",
                    "message_id": "<smtp550-010@polarita.cz>",
                },
                "send_failed",
            ),
            (
                "pluggable_smtp_code_451_contradicting_250_text",
                {
                    "ok": True,
                    "sent": True,
                    "accepted": True,
                    "delivered": True,
                    "transport_confirmed": True,
                    "transport": "custom_smtp_tls",
                    "accepted_recipients": ["ucastnik@priklad.cz"],
                    "smtp_code": 451,
                    "smtp_response": "250 OK",
                    "message_id": "<contradict-451-011@polarita.cz>",
                },
                "send_failed",
            ),
            (
                "pluggable_smtp_code_550_contradicting_250_text",
                {
                    "ok": True,
                    "sent": True,
                    "accepted": True,
                    "delivered": True,
                    "transport_confirmed": True,
                    "transport": "custom_smtp_tls",
                    "accepted_recipients": ["ucastnik@priklad.cz"],
                    "smtp_code": 550,
                    "smtp_response": "250 2.0.0 OK",
                    "message_id": "<contradict-550-012@polarita.cz>",
                },
                "send_failed",
            ),
            (
                "pluggable_non_empty_text_without_2xx_code",
                {
                    "ok": True,
                    "sent": True,
                    "accepted": True,
                    "delivered": True,
                    "transport_confirmed": True,
                    "transport": "custom_smtp_tls",
                    "accepted_recipients": ["ucastnik@priklad.cz"],
                    "smtp_response": "Message accepted by relay",
                    "message_id": "<no-2xx-013@polarita.cz>",
                },
                "send_failed",
            ),
            (
                "pluggable_delivered_false_contradiction",
                {
                    "ok": True,
                    "sent": True,
                    "accepted": True,
                    "delivered": False,
                    "transport_confirmed": True,
                    "transport": "custom_smtp_tls",
                    "accepted_recipients": ["ucastnik@priklad.cz"],
                    "smtp_code": 250,
                    "smtp_response": "250 2.0.0 OK",
                    "message_id": "<delivered-false-014@polarita.cz>",
                },
                "send_failed",
            ),
            (
                "pluggable_non_empty_error_with_250",
                {
                    "ok": True,
                    "sent": True,
                    "accepted": True,
                    "delivered": True,
                    "transport_confirmed": True,
                    "transport": "custom_smtp_tls",
                    "accepted_recipients": ["ucastnik@priklad.cz"],
                    "error": "451 Temporary lookup failure",
                    "smtp_code": 250,
                    "smtp_response": "250 2.0.0 OK",
                    "message_id": "<err-250-015@polarita.cz>",
                },
                "send_failed",
            ),
            (
                "pluggable_multiline_250_then_451",
                {
                    "ok": True,
                    "sent": True,
                    "accepted": True,
                    "delivered": True,
                    "transport_confirmed": True,
                    "transport": "custom_smtp_tls",
                    "accepted_recipients": ["ucastnik@priklad.cz"],
                    "smtp_response": "250-OK\r\n451 4.3.0 Temporary local problem",
                    "message_id": "<multi-451-016@polarita.cz>",
                },
                "send_failed",
            ),
            (
                "pluggable_per_recipient_550_contradiction",
                {
                    "ok": True,
                    "sent": True,
                    "accepted": True,
                    "delivered": True,
                    "transport_confirmed": True,
                    "transport": "custom_smtp_tls",
                    "accepted_recipients": ["ucastnik@priklad.cz"],
                    "recipient_responses": {"ucastnik@priklad.cz": (550, "User unknown")},
                    "smtp_code": 250,
                    "smtp_response": "250 2.0.0 OK",
                    "message_id": "<rcpt550-017@polarita.cz>",
                },
                "send_failed",
            ),
        ]

        for label, fake_response, expected_status in unconfirmed_cases:
            with self.subTest(case=label):
                res = akademie_zapis.resend_access_for_order(
                    order_ref="ORD-51001",
                    email="ucastnik@priklad.cz",
                    course="AKAD-E2A-ELEKTRO",
                    payment_status="paid",
                    enrolment_lookup=self._enrolled_lookup,
                    email_sender=lambda _mail, r=fake_response: dict(r),
                )
                self.assertFalse(res["ok"], f"{label} nesmí vrátit ok=True.")
                self.assertFalse(res["sent"], f"{label} nesmí vrátit sent=True.")
                self.assertFalse(res["resend_performed"], f"{label} nesmí tvrdit resend_performed=True.")
                self.assertEqual(res["status"], expected_status)
                self.assertFalse(res["delivery"]["sent"])
                self.assertFalse(res["delivery"]["transport_confirmed"])

                classified = akademie_zapis.classify_mail_delivery_result(
                    fake_response,
                    expected_recipient="ucastnik@priklad.cz",
                )
                self.assertFalse(classified["ok"])
                self.assertFalse(classified["sent"])
                self.assertEqual(classified["status"], expected_status)

    def test_real_forpsi_smtp_sender_returns_confirmed_receipt_and_rejects_refused(self) -> None:
        class AcceptingSmtp:
            def __init__(self, *_a, **_kw) -> None:
                pass

            def login(self, _u: str, _p: str) -> None:
                pass

            def send_message(self, _msg) -> dict[str, object]:
                return {}

            def quit(self) -> None:
                pass

        class RefusingSmtp(AcceptingSmtp):
            def send_message(self, _msg) -> dict[str, object]:
                return {"ucastnik@priklad.cz": (550, b"5.1.1 User unknown")}

        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / "forpsi.env"
            env_file.write_text(
                "FORPSI_MAIL_USER=info@polarita.cz\n"
                "FORPSI_MAIL_PASS=tajne-heslo-test\n"
                "FORPSI_SMTP_HOST=smtp.forpsi.com\n"
                "FORPSI_SMTP_PORT=465\n",
                encoding="utf-8",
            )
            ok_sender = akademie_zapis.build_forpsi_smtp_sender(
                env_file=env_file,
                environ={},
                smtp_factory=lambda *a, **kw: AcceptingSmtp(*a, **kw),
            )
            res_ok = akademie_zapis.resend_access_for_order(
                order_ref="ORD-51002",
                email="ucastnik@priklad.cz",
                course="AKAD-E2A-ELEKTRO",
                payment_status="captured",
                enrolment_lookup=self._enrolled_lookup,
                email_sender=ok_sender,
            )
            self.assertTrue(res_ok["ok"])
            self.assertTrue(res_ok["sent"])
            self.assertEqual(res_ok["status"], "access_resent")
            self.assertTrue(res_ok["delivery"]["transport_confirmed"])
            self.assertEqual(res_ok["delivery"]["accepted_recipients"], ["ucastnik@priklad.cz"])
            self.assertEqual(res_ok["delivery"]["result"]["smtp_response"], "250 OK")

            bad_sender = akademie_zapis.build_forpsi_smtp_sender(
                env_file=env_file,
                environ={},
                smtp_factory=lambda *a, **kw: RefusingSmtp(*a, **kw),
            )
            res_refused = akademie_zapis.resend_access_for_order(
                order_ref="ORD-51003",
                email="ucastnik@priklad.cz",
                course="AKAD-E2A-ELEKTRO",
                payment_status="paid",
                enrolment_lookup=self._enrolled_lookup,
                email_sender=bad_sender,
            )
            self.assertFalse(res_refused["ok"])
            self.assertFalse(res_refused["sent"])
            self.assertEqual(res_refused["status"], "send_failed")
            self.assertIn("odmítl příjemce", str(res_refused.get("error")))


class TestRepoInvariantsForF3Files(unittest.TestCase):
    """Ověří kanon.json a zákaz proměnných s předponou db_ v upravených souborech F-3."""

    def test_no_forbidden_patterns_and_no_db_prefixed_variables(self) -> None:
        canon = json.loads((NASTROJE_DIR / "kanon.json").read_text(encoding="utf-8"))
        for path in (PORTAL_PATH, BRIDGE_PATH, ZAPIS_PATH, Path(__file__)):
            src = path.read_text(encoding="utf-8")
            for rule in canon["forbidden"]:
                if rule.get("scope") == "core":
                    continue
                self.assertIsNone(
                    re.search(rule["pattern"], src),
                    f"{path.name} porušuje kanon.json: {rule['reason']}",
                )
            tree = ast.parse(src, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Name) and node.id.startswith("db_"):
                    self.fail(f"{path.name}:{node.lineno} používá zakázanou proměnnou {node.id!r}")
                if isinstance(node, ast.arg) and node.arg.startswith("db_"):
                    self.fail(f"{path.name}:{node.lineno} používá zakázaný parametr {node.arg!r}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
