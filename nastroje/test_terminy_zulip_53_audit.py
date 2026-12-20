#!/usr/bin/env python3
"""Regresní ověřovací sada vlny H-3 pro vydání Polarita-5.7.

Pokrývá všechny 3 nálezy z auditu Polarita-audit-5.2:
  1. P1-05: Termíny zkoušek — stabilní `term_id` + `term_version`, ochrana proti posunu
     času `25. 2. 2027 09:00 -> 14:30` (HTTP 409 Conflict + nabídka nového času, nikdy
     `200 CONFIRMED` s prázdným `term_id`), odmítnutí zkouškových rezervací bez platného
     `term_id` (aplikace i PG trigger), zachování kompatibility historických záznamů.
  2. P2-15: `/planovac` — vyřazení archivovaných spouštěčů (`COALESCE(t.archived, false) = false`)
     ze stavu i výpočtu příštího běhu (včetně ověření dotazu proti skutečnému PostgreSQL)
     a CSP-bezpečné potvrzení `window.confirm(...)` přes same-origin `/planovac.js`
     při mazání sledovaného webu (zvláště posledního).
  3. P2-17: `nasazeni/test/zulip/dohled_odesli.py` — čisté ošetření `BrokenPipeError` /
     `SIGPIPE` a přesměrování FD 1 při předčasném uzavření klientského Unix socketu
     (exit code `0` místo `120` bez ztráty doručení do Zulipu, zachování retry/backoff).
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
PROD_DIR = ROOT / "nasazeni" / "produkce"
ZULIP_DIR = ROOT / "nasazeni" / "test" / "zulip"
if str(PROD_DIR) not in sys.path:
    sys.path.insert(0, str(PROD_DIR))

import polarita_terminy_sluzba as terminy_sluzba
import polarita_vlna34_portal as portal


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


profil = _load_module("polarita_muj_profil_audit53", PROD_DIR / "polarita-muj-profil.py")
dohled_odesli = _load_module("polarita_dohled_odesli_audit53", ZULIP_DIR / "dohled_odesli.py")

EXEC_PROFILE = {
    "uid": "uid-1001",
    "email": "vaclav.sercl@polarita.cz",
    "username": "vaclav.sercl",
    "full_name": "Václav Šercl",
    "employee_id": "1001",
    "branch_id": "CZ-101",
    "employment_type": "STAT",
    "groups": ["/kancelare/11-vedeni"],
    "offices": ["11"],
    "office": "11",
    "is_partner": False,
    "is_executive": True,
    "has_webauthn": True,
}

IT_PROFILE = {
    "uid": "uid-3701",
    "email": "ondrej.nemec@polarita.cz",
    "username": "ondrej.nemec",
    "full_name": "Ondřej Němec",
    "employee_id": "3701",
    "branch_id": "CZ-101",
    "employment_type": "EMP",
    "groups": ["/kancelare/17-it-secops"],
    "offices": ["17"],
    "office": "17",
    "is_partner": False,
    "is_executive": False,
    "has_webauthn": True,
}


def _pg_cmd_prefix(db: str = "db_erp_lhutnik") -> list[str]:
    if Path("/usr/local/lib/polarita-portal/polarita-muj-profil.py").is_file():
        return [
            "incus", "exec", "-T", "postgres-test", "--",
            "runuser", "-u", "postgres", "--",
            "psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-d", db,
        ]
    return [
        "sudo", "-n", "incus", "exec", "-T", "--project", "polarita", "polarita-hq", "--",
        "incus", "exec", "-T", "postgres-test", "--",
        "runuser", "-u", "postgres", "--",
        "psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-d", db,
    ]


def _can_reach_live_postgres(db: str = "db_erp_lhutnik") -> bool:
    if os.environ.get("POLARITA_SKIP_LIVE_PG") == "1":
        return False
    try:
        done = subprocess.run(
            _pg_cmd_prefix(db) + ["-c", "SELECT 1;"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )
        return done.returncode == 0 and done.stdout.strip() == "1"
    except Exception:
        return False


def _make_live_pg_runners(db: str = "db_erp_lhutnik"):
    base_cmd = _pg_cmd_prefix(db)

    def _run_sql(sql: str) -> str:
        done = subprocess.run(
            base_cmd,
            input=sql,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if done.returncode != 0:
            detail = (done.stderr or done.stdout or "").strip()
            raise RuntimeError(f"PG dotaz selhal: {detail}")
        return done.stdout.strip()

    def _query_json(inner_sql: str) -> list[dict]:
        wrapped = "SELECT coalesce(json_agg(t), '[]'::json)::text FROM (" + inner_sql + ") t;"
        raw = _run_sql(wrapped)
        if not raw:
            return []
        data = json.loads(raw)
        return data if isinstance(data, list) else []

    return _run_sql, _query_json


class TestP105TermVersionAndRescheduleConflict(unittest.TestCase):
    """P1-05: stabilní term_id + term_version a ochrana před posunem 25. 2. 2027 09:00 -> 14:30."""

    def setUp(self) -> None:
        self.store = portal.InMemoryVlna34Backend()

    def test_exact_audit_reschedule_2027_02_25_0900_to_1430_via_form_and_stale_code(self) -> None:
        # 1. Otevření formuláře /skoleni před posunem — musí obsahovat stabilní term_id + term_version v term_manifest a <option>
        st_get, _ct, html_get_bytes = portal.dispatch_get("/skoleni", {}, EXEC_PROFILE, db=self.store)
        self.assertEqual(st_get, 200)
        html_get = html_get_bytes.decode("utf-8")
        self.assertIn('name="term_code"', html_get)
        self.assertIn('name="term_manifest"', html_get)

        orig_term = self.store.get_exam_term("EXAM-VED-2027-02-25")
        assert orig_term is not None
        self.assertEqual(orig_term["exam_date"], "2027-02-25")
        self.assertEqual(orig_term["start_time"], "09:00")
        self.assertEqual(orig_term["term_code"], "VED-2027-02-25-0900")
        orig_version = orig_term["term_version"]
        self.assertTrue(orig_version.startswith("v1-"))
        self.assertIn("data-term-id='EXAM-VED-2027-02-25'", html_get)
        self.assertIn(f"data-term-version='{orig_version}'", html_get)
        m_manifest = re.search(r'name="term_manifest" value="([^"]+)"', html_get)
        self.assertIsNotNone(m_manifest)
        assert m_manifest is not None
        import html as _html
        manifest_raw = _html.unescape(m_manifest.group(1))
        manifest_data = json.loads(manifest_raw)
        self.assertEqual(manifest_data["VED-2027-02-25-0900"], ["EXAM-VED-2027-02-25", orig_version])

        # 2. Pořadatel přesune termín z 09:00 na 14:30 (stejné stabilní term_id!)
        moved = self.store.reschedule_exam_term("EXAM-VED-2027-02-25", new_start_time="14:30")
        self.assertEqual(moved["term_id"], "EXAM-VED-2027-02-25")
        self.assertEqual(moved["exam_date"], "2027-02-25")
        self.assertEqual(moved["start_time"], "14:30")
        self.assertEqual(moved["term_code"], "VED-2027-02-25-1430")
        new_version = moved["term_version"]
        self.assertNotEqual(new_version, orig_version)

        # 3a. Odeslání původního otevřeného formuláře (starý term_code + term_manifest z 09:00) -> HTTP 409 Conflict!
        stale_form_body = urlencode({
            "term_code": "VED-2027-02-25-0900",
            "term_manifest": manifest_raw,
            "action": "enroll",
            "participant_name": "Pavel Přesunutý",
            "participant_email": "pavel.presunuty@priklad.cz",
        }).encode("utf-8")
        st_409, _ct, html_409_bytes = portal.dispatch_post(
            "/skoleni/waitlist", stale_form_body, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store
        )
        self.assertEqual(st_409, 409)
        html_409 = html_409_bytes.decode("utf-8")
        self.assertIn("409", html_409)
        self.assertIn("14:30", html_409)
        self.assertIn("VED-2027-02-25-1430", html_409)
        self.assertIn(new_version, html_409)
        # Nesmí vzniknout žádný sirotčí řádek ani CONFIRMED bez term_id!
        self.assertEqual(
            [r for r in self.store.list_waitlist() if r["participant_email"] == "pavel.presunuty@priklad.cz"],
            [],
        )

        # 3b. Odeslání zastaralého časového kódu (VED-2027-02-25-0900 bez term_id) -> HTTP 409 Conflict!
        stale_code_body = urlencode({
            "term_code": "VED-2027-02-25-0900",
            "action": "enroll",
            "participant_name": "Stará Stránka",
            "participant_email": "stara.stranka@priklad.cz",
        }).encode("utf-8")
        st_409b, _ct, html_409b_bytes = portal.dispatch_post(
            "/skoleni/waitlist", stale_code_body, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store
        )
        self.assertEqual(st_409b, 409)
        html_409b = html_409b_bytes.decode("utf-8")
        self.assertIn("14:30", html_409b)
        self.assertIn("VED-2027-02-25-1430", html_409b)
        self.assertEqual(
            [r for r in self.store.list_waitlist() if r["participant_email"] == "stara.stranka@priklad.cz"],
            [],
        )

        # 4. Potvrzení přihlášky na nový čas s aktuálním term_id + term_version -> HTTP 200 CONFIRMED!
        confirm_body = urlencode({
            "term_selection": terminy_sluzba.encode_term_selection("EXAM-VED-2027-02-25", new_version),
            "action": "enroll",
            "participant_name": "Pavel Přesunutý",
            "participant_email": "pavel.presunuty@priklad.cz",
        }).encode("utf-8")
        st_ok, _ct, html_ok_bytes = portal.dispatch_post(
            "/skoleni/waitlist", confirm_body, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store
        )
        self.assertEqual(st_ok, 200)
        self.assertIn("CONFIRMED", html_ok_bytes.decode("utf-8"))

        # 5. Změna kapacity při stejném čase rovněž změní term_version -> stará verze dostane HTTP 409!
        cur_t = self.store.get_exam_term("EXAM-VED-2027-02-25")
        assert cur_t is not None
        self.store.upsert_exam_term({**cur_t, "capacity": 6})
        cap_changed_body = urlencode({
            "term_id": "EXAM-VED-2027-02-25",
            "term_version": new_version,
            "action": "enroll",
            "participant_name": "Kapacita Test",
            "participant_email": "kapacita@priklad.cz",
        }).encode("utf-8")
        st_cap_409, _, _ = portal.dispatch_post(
            "/skoleni/waitlist", cap_changed_body, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store
        )
        self.assertEqual(st_cap_409, 409)

        wl_rows = self.store.list_waitlist("EXAM-VED-2027-02-25")
        self.assertEqual(len(wl_rows), 1)
        self.assertEqual(wl_rows[0]["term_id"], "EXAM-VED-2027-02-25")
        self.assertEqual(wl_rows[0]["term_code"], "VED-2027-02-25-1430")
        self.assertEqual(wl_rows[0]["exam_date"], "2027-02-25")
        self.assertEqual(wl_rows[0]["start_time"], "14:30")
        self.assertEqual(wl_rows[0]["status"], "CONFIRMED")

        refreshed_terms = {t["term_id"]: t for t in self.store.list_exam_terms(active_only=True)}
        self.assertEqual(refreshed_terms["EXAM-VED-2027-02-25"]["confirmed_count"], 1)

    def test_cancel_also_bound_to_term_id_and_version(self) -> None:
        t0 = self.store.get_exam_term("EXAM-VED-2027-02-25")
        assert t0 is not None
        v0 = t0["term_version"]
        self.store.enroll_waitlist_atomic(
            term_id="EXAM-VED-2027-02-25",
            expected_term_version=v0,
            participant_email="odhlaseni@priklad.cz",
            participant_name="Jan Odhlášený",
        )
        # Přesun termínu -> odhlášení se starou verzí nebo starým kódem musí vrátit HTTP 409!
        moved = self.store.reschedule_exam_term("EXAM-VED-2027-02-25", new_start_time="14:30")
        v1 = moved["term_version"]

        stale_cancel = urlencode({
            "term_selection": terminy_sluzba.encode_term_selection("EXAM-VED-2027-02-25", v0),
            "action": "cancel",
            "participant_email": "odhlaseni@priklad.cz",
        }).encode("utf-8")
        st_409, _, _ = portal.dispatch_post(
            "/skoleni/waitlist", stale_cancel, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store
        )
        self.assertEqual(st_409, 409)
        self.assertEqual(self.store.list_waitlist("EXAM-VED-2027-02-25")[0]["status"], "CONFIRMED")

        # Potvrzení odhlášení s aktuální verzí -> HTTP 200 CANCELLED
        ok_cancel = urlencode({
            "term_selection": terminy_sluzba.encode_term_selection("EXAM-VED-2027-02-25", v1),
            "action": "cancel",
            "participant_email": "odhlaseni@priklad.cz",
        }).encode("utf-8")
        st_200, _, _ = portal.dispatch_post(
            "/skoleni/waitlist", ok_cancel, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store
        )
        self.assertEqual(st_200, 200)
        self.assertEqual(self.store.list_waitlist("EXAM-VED-2027-02-25")[0]["status"], "CANCELLED")

    def test_rejects_unlinked_exam_term_while_preserving_legacy_standalone_records(self) -> None:
        # Neexistující zkouškový termín -> HTTP 409 Conflict (žádný CONFIRMED s prázdným term_id)
        for bad_payload in (
            {"term_code": "VED-2027-09-15-0900", "action": "enroll", "participant_name": "X", "participant_email": "x1@ex.cz"},
            {"term_id": "EXAM-VED-2027-09-15", "action": "enroll", "participant_name": "X", "participant_email": "x2@ex.cz"},
            {"term_code": "CUSTOM-999", "course_code": "AKAD-E2A-VEDOUCI", "action": "enroll", "participant_name": "X", "participant_email": "x3@ex.cz"},
        ):
            st, _, _ = portal.dispatch_post(
                "/skoleni/waitlist",
                urlencode(bad_payload).encode("utf-8"),
                "application/x-www-form-urlencoded",
                EXEC_PROFILE,
                db=self.store,
            )
            self.assertEqual(st, 409, f"Očekáváno HTTP 409 pro neexistující zkouškový termín {bad_payload}")
        self.assertEqual(
            [r for r in self.store.list_waitlist() if r["participant_email"] in {"x1@ex.cz", "x2@ex.cz", "x3@ex.cz"}],
            [],
        )

        # Starší samostatný historický záznam (TERM-2026-01) musí zůstat funkční!
        legacy_body = urlencode({
            "term_code": "TERM-2026-01",
            "action": "enroll",
            "participant_name": "Historický Účastník",
            "participant_email": "hist@partner.example",
        }).encode("utf-8")
        st_leg, _, _ = portal.dispatch_post(
            "/skoleni/waitlist", legacy_body, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store
        )
        self.assertEqual(st_leg, 200)

    def test_capacity_change_2_to_1_and_1_to_2_uses_authoritative_term_capacity(self) -> None:
        # Scénář 1 (2 -> 1): A potvrzen na kapacitě 2, pak snížení na 1 -> B s čerstvou verzí MUSÍ být WAITLISTED (nikdy 2/1!)
        t1 = self.store.get_exam_term("EXAM-E2A-2027-02-25")
        assert t1 is not None
        t1_cap2 = self.store.upsert_exam_term({**t1, "capacity": 2})
        a1 = self.store.enroll_waitlist_atomic(
            term_id="EXAM-E2A-2027-02-25",
            expected_term_version=t1_cap2["term_version"],
            participant_email="cap.a@priklad.cz",
            participant_name="Cap A",
        )
        self.assertEqual(a1["status"], "CONFIRMED")

        t1_cap1 = self.store.upsert_exam_term({**t1_cap2, "capacity": 1})
        self.assertNotEqual(t1_cap1["term_version"], t1_cap2["term_version"])
        with self.assertRaises(terminy_sluzba.TermConflictError):
            self.store.enroll_waitlist_atomic(
                term_id="EXAM-E2A-2027-02-25",
                expected_term_version=t1_cap2["term_version"],
                participant_email="cap.b@priklad.cz",
                participant_name="Cap B",
            )
        b1 = self.store.enroll_waitlist_atomic(
            term_id="EXAM-E2A-2027-02-25",
            expected_term_version=t1_cap1["term_version"],
            participant_email="cap.b@priklad.cz",
            participant_name="Cap B",
        )
        self.assertEqual(b1["status"], "WAITLISTED")

        # Scénář 2 (1 -> 2): navýšení kapacity na 2 OKAMŽITĚ v přísném FIFO pořadí povýší čekatele B
        # a nový C už nesmí B předběhnout (dostane WAITLISTED)!
        t1_cap2_again = self.store.upsert_exam_term({**t1_cap1, "capacity": 2})
        wl_after_inc = {r["participant_email"]: r["status"] for r in self.store.list_waitlist("EXAM-E2A-2027-02-25")}
        self.assertEqual(wl_after_inc["cap.a@priklad.cz"], "CONFIRMED")
        self.assertEqual(wl_after_inc["cap.b@priklad.cz"], "CONFIRMED")
        c1 = self.store.enroll_waitlist_atomic(
            term_id="EXAM-E2A-2027-02-25",
            expected_term_version=t1_cap2_again["term_version"],
            participant_email="cap.c@priklad.cz",
            participant_name="Cap C",
        )
        self.assertEqual(c1["status"], "WAITLISTED")

        # Scénář 3: Snížení kapacity pod počet CONFIRMED (2 potvrzení -> pokus nastavit capacity=1) -> ODMÍTNOUT!
        with self.assertRaisesRegex(terminy_sluzba.TermConflictError, "nelze snížit na 1"):
            self.store.upsert_exam_term({**t1_cap2_again, "capacity": 1})
        self.assertEqual(self.store.get_exam_term("EXAM-E2A-2027-02-25")["capacity"], 2)

        # Totéž pro kurz Vedoucí (EXAM-VED-2027-02-11): 1->2 okamžité FIFO povýšení + odmítnutí snížení pod obsazenost
        tv = self.store.get_exam_term("EXAM-VED-2027-02-11")
        assert tv is not None
        tv1 = self.store.upsert_exam_term({**tv, "capacity": 1})
        self.assertEqual(
            self.store.enroll_waitlist_atomic(
                term_id="EXAM-VED-2027-02-11",
                expected_term_version=tv1["term_version"],
                participant_email="ved.a@priklad.cz",
                participant_name="Ved A",
            )["status"],
            "CONFIRMED",
        )
        self.assertEqual(
            self.store.enroll_waitlist_atomic(
                term_id="EXAM-VED-2027-02-11",
                expected_term_version=tv1["term_version"],
                participant_email="ved.b@priklad.cz",
                participant_name="Ved B",
            )["status"],
            "WAITLISTED",
        )
        tv2 = self.store.upsert_exam_term({**tv1, "capacity": 2})
        ved_statuses = {r["participant_email"]: r["status"] for r in self.store.list_waitlist("EXAM-VED-2027-02-11")}
        self.assertEqual(ved_statuses, {"ved.a@priklad.cz": "CONFIRMED", "ved.b@priklad.cz": "CONFIRMED"})
        with self.assertRaisesRegex(terminy_sluzba.TermConflictError, "nelze snížit na 1"):
            self.store.upsert_exam_term({**tv2, "capacity": 1})

        # Scénář 4 (P2 FIFO navrátilec): W1 se odhlásí a vrátí ZA W2 -> po uvolnění místa postoupí W2, ne W1!
        t_fifo = self.store.get_exam_term("EXAM-E2A-2027-01-28")
        assert t_fifo is not None
        t_fifo1 = self.store.upsert_exam_term({**t_fifo, "capacity": 1})
        vf = t_fifo1["term_version"]
        self.store.enroll_waitlist_atomic(term_id="EXAM-E2A-2027-01-28", expected_term_version=vf, participant_email="host@priklad.cz", participant_name="Host")
        self.store.enroll_waitlist_atomic(term_id="EXAM-E2A-2027-01-28", expected_term_version=vf, participant_email="w1@priklad.cz", participant_name="W1")
        self.store.enroll_waitlist_atomic(term_id="EXAM-E2A-2027-01-28", expected_term_version=vf, participant_email="w2@priklad.cz", participant_name="W2")
        self.store.cancel_waitlist_atomic(term_id="EXAM-E2A-2027-01-28", expected_term_version=vf, participant_email="w1@priklad.cz")
        # W1 se znovu přihlásí -> musí skončit za W2
        w1_back = self.store.enroll_waitlist_atomic(term_id="EXAM-E2A-2027-01-28", expected_term_version=vf, participant_email="w1@priklad.cz", participant_name="W1")
        self.assertEqual(w1_back["status"], "WAITLISTED")
        # Odhlášení potvrzeného host@ musí povýšit W2, nikoli navrátilce W1!
        res_prom = self.store.cancel_waitlist_atomic(term_id="EXAM-E2A-2027-01-28", expected_term_version=vf, participant_email="host@priklad.cz")
        self.assertEqual(res_prom["promoted_email"], "w2@priklad.cz")

        # A na jiném termínu: kapacita 1 (1 CONFIRMED, žádný čekatel), navýšení 1 -> 2, nový uchazeč rovnou CONFIRMED!
        t2 = self.store.get_exam_term("EXAM-E2A-2027-02-11")
        assert t2 is not None
        t2_cap1 = self.store.upsert_exam_term({**t2, "capacity": 1})
        self.assertEqual(
            self.store.enroll_waitlist_atomic(
                term_id="EXAM-E2A-2027-02-11",
                expected_term_version=t2_cap1["term_version"],
                participant_email="inc.a@priklad.cz",
                participant_name="Inc A",
            )["status"],
            "CONFIRMED",
        )
        t2_cap2 = self.store.upsert_exam_term({**t2_cap1, "capacity": 2})
        inc_b = self.store.enroll_waitlist_atomic(
            term_id="EXAM-E2A-2027-02-11",
            expected_term_version=t2_cap2["term_version"],
            participant_email="inc.b@priklad.cz",
            participant_name="Inc B",
        )
        self.assertEqual(inc_b["status"], "CONFIRMED")

        # Ověření, že PgTerminyService v SQL vždy bere autoritativní t.capacity ze skoleni_terminy
        captured_sql: list[str] = []
        sample_term = {
            **t2_cap2,
            "term_version": terminy_sluzba.compute_exam_term_version(t2_cap2),
        }

        def _fake_run(sql: str) -> str:
            captured_sql.append(sql)
            if "json_agg(ins)" in sql:
                return json.dumps([{"id": 1, "term_id": sample_term["term_id"], "term_code": sample_term["term_code"], "status": "CONFIRMED", "capacity": 2}])
            return ""

        pg_svc = terminy_sluzba.PgTerminyService(
            run_sql=_fake_run,
            query_json=lambda q: [sample_term] if "FROM polarita_vlna34.skoleni_terminy" in q else [],
            schema="polarita_vlna34",
        )
        pg_svc._ready = True
        pg_svc.enroll_waitlist_atomic(
            term_id=sample_term["term_id"],
            expected_term_version=sample_term["term_version"],
            participant_email="sql.cap@priklad.cz",
            participant_name="SQL Cap",
        )
        self.assertIn("SELECT t.capacity FROM polarita_vlna34.skoleni_terminy t", captured_sql[-1])
        pg_svc.promote_next_waitlist(sample_term["term_id"])
        self.assertIn("SELECT t.capacity FROM polarita_vlna34.skoleni_terminy t", captured_sql[-1])

    def test_real_postgres_reschedule_conflict_and_trigger_rejects_unlinked_exam_row(self) -> None:
        if not _can_reach_live_postgres("db_erp_lhutnik"):
            self.skipTest("Živý PostgreSQL přes polarita-hq není dostupný.")

        run_sql, query_json = _make_live_pg_runners("db_erp_lhutnik")
        test_schema = f"polarita_test_p105_{secrets.token_hex(4)}"
        svc = terminy_sluzba.PgTerminyService(
            run_sql=run_sql,
            query_json=query_json,
            schema=test_schema,
            include_seed=True,
        )
        try:
            run_sql(
                f"CREATE SCHEMA {test_schema};\n"
                f"CREATE TABLE {test_schema}.skoleni_waitlist (\n"
                "  id BIGSERIAL PRIMARY KEY,\n"
                "  term_code TEXT NOT NULL,\n"
                "  course_name TEXT NOT NULL,\n"
                "  capacity INTEGER NOT NULL,\n"
                "  participant_email TEXT NOT NULL,\n"
                "  participant_name TEXT NOT NULL,\n"
                "  status TEXT NOT NULL DEFAULT 'CONFIRMED',\n"
                "  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),\n"
                "  UNIQUE (term_code, participant_email)\n"
                ");\n"
            )
            svc.ensure_schema(force=True)

            orig = svc.get_exam_term("EXAM-VED-2027-02-25")
            assert orig is not None
            v0 = orig["term_version"]
            moved = svc.reschedule_exam_term("EXAM-VED-2027-02-25", new_start_time="14:30")
            v1 = moved["term_version"]
            self.assertNotEqual(v0, v1)
            self.assertEqual(moved["term_code"], "VED-2027-02-25-1430")

            # Stará verze -> TermConflictError
            with self.assertRaises(terminy_sluzba.TermConflictError) as cm_ver:
                svc.enroll_waitlist_atomic(
                    term_id="EXAM-VED-2027-02-25",
                    expected_term_version=v0,
                    participant_email="pg.stale.ver@priklad.cz",
                    participant_name="PG Stale Ver",
                )
            self.assertEqual(cm_ver.exception.current_term["start_time"], "14:30")

            # Starý časový kód VED-2027-02-25-0900 -> TermConflictError
            with self.assertRaises(terminy_sluzba.TermConflictError) as cm_code:
                svc.enroll_waitlist_atomic(
                    term_code="VED-2027-02-25-0900",
                    participant_email="pg.stale.code@priklad.cz",
                    participant_name="PG Stale Code",
                )
            self.assertEqual(cm_code.exception.current_term["term_code"], "VED-2027-02-25-1430")

            # Potvrzení s novou verzí -> úspěch + platný term_id
            ok = svc.enroll_waitlist_atomic(
                term_id="EXAM-VED-2027-02-25",
                expected_term_version=v1,
                participant_email="pg.ok@priklad.cz",
                participant_name="PG OK",
            )
            self.assertEqual(ok["status"], "CONFIRMED")
            self.assertEqual(ok["term_id"], "EXAM-VED-2027-02-25")
            self.assertEqual(ok["term_code"], "VED-2027-02-25-1430")
            self.assertEqual(ok["term_version"], v1)

            # DB trigger musí zablokovat přímý SQL insert zkouškového řádku bez term_id!
            with self.assertRaisesRegex(RuntimeError, "platnou vazbu term_id"):
                run_sql(
                    f"INSERT INTO {test_schema}.skoleni_waitlist "
                    "(term_id, term_code, course_code, course_name, capacity, participant_email, participant_name, status) "
                    "VALUES ('', 'VED-2027-02-25-0900', 'AKAD-E2A-VEDOUCI', 'Vedoucí', 12, 'orphan@ex.cz', 'Orphan', 'CONFIRMED');"
                )

            # Historický samostatný záznam bez term_id projde i přes trigger
            run_sql(
                f"INSERT INTO {test_schema}.skoleni_waitlist "
                "(term_id, term_code, course_code, course_name, capacity, participant_email, participant_name, status) "
                "VALUES ('', 'TERM-2026-01', '', 'Historické školení', 2, 'legacy@ex.cz', 'Legacy', 'CONFIRMED');"
            )

            # Scénář Codex PG 18.7: změna kapacity 2 -> 1 (nesmí přelézt na 2/1!) a 1 -> 2 (B dostane CONFIRMED!)
            t_cap = svc.get_exam_term("EXAM-E2A-2027-02-25")
            assert t_cap is not None
            t_cap2 = svc.upsert_exam_term({**t_cap, "capacity": 2})
            pg_a = svc.enroll_waitlist_atomic(
                term_id="EXAM-E2A-2027-02-25",
                expected_term_version=t_cap2["term_version"],
                participant_email="pg.cap.a@priklad.cz",
                participant_name="PG Cap A",
            )
            self.assertEqual(pg_a["status"], "CONFIRMED")

            # Snížení 2 -> 1 (i kdyby ve waitlistu byla stará capacity=2): B s novou verzí MUSÍ být WAITLISTED!
            t_cap1 = svc.upsert_exam_term({**t_cap2, "capacity": 1})
            pg_b = svc.enroll_waitlist_atomic(
                term_id="EXAM-E2A-2027-02-25",
                expected_term_version=t_cap1["term_version"],
                participant_email="pg.cap.b@priklad.cz",
                participant_name="PG Cap B",
            )
            self.assertEqual(pg_b["status"], "WAITLISTED")

            # Navýšení 1 -> 2 na jiném termínu (s historickým řádkem capacity=1 ve waitlistu): nový C dostane CONFIRMED!
            t_inc = svc.get_exam_term("EXAM-E2A-2027-02-11")
            assert t_inc is not None
            t_inc1 = svc.upsert_exam_term({**t_inc, "capacity": 1})
            self.assertEqual(
                svc.enroll_waitlist_atomic(
                    term_id="EXAM-E2A-2027-02-11",
                    expected_term_version=t_inc1["term_version"],
                    participant_email="pg.inc.a@priklad.cz",
                    participant_name="PG Inc A",
                )["status"],
                "CONFIRMED",
            )
            t_inc2 = svc.upsert_exam_term({**t_inc1, "capacity": 2})
            pg_inc_b = svc.enroll_waitlist_atomic(
                term_id="EXAM-E2A-2027-02-11",
                expected_term_version=t_inc2["term_version"],
                participant_email="pg.inc.b@priklad.cz",
                participant_name="PG Inc B",
            )
            self.assertEqual(pg_inc_b["status"], "CONFIRMED")
            # A na prvním termínu po navýšení 1 -> 2 musí upsert_exam_term OKAMŽITĚ povýšit čekajícího pg.cap.b (FIFO)!
            t_cap2_inc = svc.upsert_exam_term({**t_cap1, "capacity": 2})
            wl_cap = {r["participant_email"]: r["status"] for r in svc.list_waitlist("EXAM-E2A-2027-02-25")}
            self.assertEqual(wl_cap["pg.cap.a@priklad.cz"], "CONFIRMED")
            self.assertEqual(wl_cap["pg.cap.b@priklad.cz"], "CONFIRMED")
            # Nový C už nemůže přeskočit B -> jde na WAITLISTED
            pg_c = svc.enroll_waitlist_atomic(
                term_id="EXAM-E2A-2027-02-25",
                expected_term_version=t_cap2_inc["term_version"],
                participant_email="pg.cap.c@priklad.cz",
                participant_name="PG Cap C",
            )
            self.assertEqual(pg_c["status"], "WAITLISTED")
            # Snížení kapacity pod 2 potvrzené musí být přísně odmítnuto!
            with self.assertRaisesRegex(terminy_sluzba.TermConflictError, "nelze snížit na 1"):
                svc.upsert_exam_term({**t_cap2_inc, "capacity": 1})

            # PG 18.7 FIFO navrátilec (W1 se odhlásí a vrátí ZA W2 -> při uvolnění místa postoupí W2!)
            t_f = svc.get_exam_term("EXAM-VED-2027-01-28")
            assert t_f is not None
            t_f1 = svc.upsert_exam_term({**t_f, "capacity": 1})
            vf_pg = t_f1["term_version"]
            svc.enroll_waitlist_atomic(term_id="EXAM-VED-2027-01-28", expected_term_version=vf_pg, participant_email="pg.h@priklad.cz", participant_name="PG H")
            svc.enroll_waitlist_atomic(term_id="EXAM-VED-2027-01-28", expected_term_version=vf_pg, participant_email="pg.w1@priklad.cz", participant_name="PG W1")
            svc.enroll_waitlist_atomic(term_id="EXAM-VED-2027-01-28", expected_term_version=vf_pg, participant_email="pg.w2@priklad.cz", participant_name="PG W2")
            svc.cancel_waitlist_atomic(term_id="EXAM-VED-2027-01-28", expected_term_version=vf_pg, participant_email="pg.w1@priklad.cz")
            w1_re = svc.enroll_waitlist_atomic(term_id="EXAM-VED-2027-01-28", expected_term_version=vf_pg, participant_email="pg.w1@priklad.cz", participant_name="PG W1")
            self.assertEqual(w1_re["status"], "WAITLISTED")
            prom_pg = svc.cancel_waitlist_atomic(term_id="EXAM-VED-2027-01-28", expected_term_version=vf_pg, participant_email="pg.h@priklad.cz")
            self.assertEqual(prom_pg["promoted_email"], "pg.w2@priklad.cz")

            # PG 18.7 Race condition guard uvnitř BEGIN..COMMIT: přesun mezi get_exam_term a SQL transakcí cancel_waitlist_atomic -> TermConflictError!
            t_race = svc.get_exam_term("EXAM-VED-2027-02-11")
            assert t_race is not None
            v_race = t_race["term_version"]
            svc.enroll_waitlist_atomic(term_id="EXAM-VED-2027-02-11", expected_term_version=v_race, participant_email="race.u@priklad.cz", participant_name="Race U")
            orig_get = svc.get_exam_term
            moved_once = {"done": False}

            def _racy_get(ref: str):
                res_t = orig_get(ref)
                if not moved_once["done"] and res_t is not None and res_t["term_id"] == "EXAM-VED-2027-02-11":
                    moved_once["done"] = True
                    # Simulace souběžného přesunu přesně mezi přečtením verze a spuštěním BEGIN v cancel_waitlist_atomic!
                    svc.reschedule_exam_term("EXAM-VED-2027-02-11", new_start_time="14:30")
                return res_t

            with patch.object(svc, "get_exam_term", side_effect=_racy_get):
                with self.assertRaises(terminy_sluzba.TermConflictError):
                    svc.cancel_waitlist_atomic(
                        term_id="EXAM-VED-2027-02-11",
                        expected_term_version=v_race,
                        participant_email="race.u@priklad.cz",
                    )
            # Účastník MUSÍ zůstat CONFIRMED (souběžný přesun zablokoval staré odhlášení v zamčené transakci!)
            race_rows = svc.list_waitlist("EXAM-VED-2027-02-11")
            self.assertEqual(race_rows[0]["status"], "CONFIRMED")
        finally:
            run_sql(f"DROP SCHEMA IF EXISTS {test_schema} CASCADE;")


class TestP215PlanovacArchivedTriggersAndConfirm(unittest.TestCase):
    """P2-15: filtr archivovaných spouštěčů v db_paperclip + CSP-bezpečné potvrzení mazání webu."""

    def test_summarize_paperclip_routines_ignores_archived_triggers_for_status_and_next_run(self) -> None:
        raw_rows = [
            {
                "id": "r-disabled",
                "title": "HLIDKA-VYP",
                "status": "active",
                "cron": "0 9 * * *",
                "enabled": "true",
                "archived": True,
                "next_run": "2027-01-01 09:00",
                "last_run": "—",
            },
            {
                "id": "r-disabled",
                "title": "HLIDKA-VYP",
                "status": "active",
                "cron": "0 7 * * *",
                "enabled": "false",
                "archived": False,
                "next_run": "—",
                "last_run": "—",
            },
            {
                "id": "r-live",
                "title": "HLIDKA-ZIVA",
                "status": "active",
                "cron": "0 8 * * 1-5",
                "enabled": "true",
                "archived": False,
                "next_run": "2026-12-15 08:00",
                "last_run": "2026-12-14 08:00",
            },
        ]
        active_cnt, total_cnt, normalized = profil.summarize_paperclip_routines(raw_rows)
        self.assertEqual(active_cnt, 1)
        self.assertEqual(total_cnt, 2)
        by_id = {r["id"]: r for r in normalized}
        self.assertEqual(by_id["r-disabled"]["enabled"], "false")
        self.assertEqual(by_id["r-disabled"]["is_active"], "false")
        self.assertEqual(by_id["r-disabled"]["cron"], "0 7 * * *")
        self.assertNotIn("0 9 * * *", by_id["r-disabled"]["cron"])
        self.assertEqual(by_id["r-disabled"]["next_run"], "—")
        self.assertEqual(by_id["r-live"]["is_active"], "true")
        self.assertEqual(by_id["r-live"]["next_run"], "2026-12-15 08:00")

    def test_sql_query_in_planovac_excludes_archived_triggers_against_real_postgres(self) -> None:
        # Ověřit, že zdrojový SQL dotaz v polarita-muj-profil.py filtruje COALESCE(t.archived, false) = false
        src = (PROD_DIR / "polarita-muj-profil.py").read_text(encoding="utf-8")
        self.assertIn("COALESCE(t.archived, false) = false", src)
        self.assertIn("min(t.next_run_at) FILTER (WHERE COALESCE(t.enabled, false) = true AND COALESCE(t.archived, false) = false)", src)

        if not _can_reach_live_postgres("db_paperclip"):
            self.skipTest("Živý PostgreSQL (db_paperclip) není dostupný.")

        run_sql, _ = _make_live_pg_runners("db_paperclip")
        # Izolovaný test přes TEMP tabulky v jedné session — produkční tabulky zůstávají 100% nedotčené!
        sql_test = (
            "CREATE TEMP TABLE t_routines (id uuid, title text, status text);\n"
            "CREATE TEMP TABLE t_triggers (id uuid, routine_id uuid, kind text, enabled boolean, archived boolean, cron_expression text, next_run_at timestamptz);\n"
            "CREATE TEMP TABLE t_runs (routine_id uuid, created_at timestamptz);\n"
            "INSERT INTO t_routines VALUES "
            "  ('11111111-1111-1111-1111-111111111111', 'RUTINA-JEN-ARCHIV-ZAP', 'active'),"
            "  ('22222222-2222-2222-2222-222222222222', 'RUTINA-AKTIVNI', 'active');\n"
            "INSERT INTO t_triggers VALUES "
            "  ('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa', '11111111-1111-1111-1111-111111111111', 'schedule', true, true, '0 9 * * *', '2027-01-01 09:00+01'),"
            "  ('bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb', '11111111-1111-1111-1111-111111111111', 'schedule', false, false, '0 7 * * *', NULL),"
            "  ('cccccccc-cccc-cccc-cccc-cccccccccccc', '22222222-2222-2222-2222-222222222222', 'schedule', true, false, '0 8 * * 1-5', '2026-12-15 08:00+01'),"
            "  ('dddddddd-dddd-dddd-dddd-dddddddddddd', '22222222-2222-2222-2222-222222222222', 'schedule', true, true, '0 6 * * *', '2026-12-15 06:00+01');\n"
            "SELECT r.id::text || '|' || r.title || '|' || r.status || '|' || "
            "COALESCE(NULLIF(string_agg(DISTINCT COALESCE(t.cron_expression, t.kind), ' ; ' ORDER BY COALESCE(t.cron_expression, t.kind)) FILTER (WHERE COALESCE(t.archived, false) = false), ''), 'ručně') || '|' || "
            "COALESCE(bool_or(COALESCE(t.enabled, false)) FILTER (WHERE COALESCE(t.archived, false) = false)::text, 'false') || '|' || "
            "COALESCE(to_char(min(t.next_run_at) FILTER (WHERE COALESCE(t.enabled, false) = true AND COALESCE(t.archived, false) = false) AT TIME ZONE 'Europe/Prague', 'YYYY-MM-DD HH24:MI'), '—') "
            "FROM t_routines r LEFT JOIN t_triggers t ON t.routine_id = r.id AND COALESCE(t.archived, false) = false "
            "WHERE COALESCE(r.status, '') <> 'archived' "
            "GROUP BY r.id, r.title, r.status "
            "ORDER BY r.title;\n"
        )
        out = run_sql(sql_test)
        lines = [ln.strip() for ln in out.splitlines() if "|" in ln]
        self.assertEqual(len(lines), 2)
        by_title = {ln.split("|")[1]: ln.split("|") for ln in lines}
        # RUTINA-JEN-ARCHIV-ZAP nesmí být aktivní a nesmí obsahovat archivovaný cron 0 9 * * * ani příští běh 2027-01-01!
        r_vyp = by_title["RUTINA-JEN-ARCHIV-ZAP"]
        self.assertEqual(r_vyp[3], "0 7 * * *")
        self.assertEqual(r_vyp[4], "false")
        self.assertEqual(r_vyp[5], "—")
        # RUTINA-AKTIVNI nesmí přebírat dřívější archivovaný next_run_at 06:00 ani cron 0 6 * * *!
        r_akt = by_title["RUTINA-AKTIVNI"]
        self.assertEqual(r_akt[3], "0 8 * * 1-5")
        self.assertEqual(r_akt[4], "true")
        self.assertEqual(r_akt[5], "2026-12-15 08:00")

    def test_planovac_delete_portal_confirmation_is_csp_safe_and_warns_on_last_portal(self) -> None:
        single_portal_snap = {
            "generated_at": "2026-12-14T12:00:00+00:00",
            "host_timers": [],
            "container_timers": [],
            "containers_scanned": 1,
            "paperclip_routines": [],
            "ticr_receipt": None,
            "watched_portals": [
                {
                    "name": "Poslední úřední portál",
                    "url": "https://www.ticr.eu/inpage/testove-otazky-ez/",
                    "owner": "3404",
                    "cadence": "Měsíčně",
                    "mode": "Řízená hlídka",
                    "scope": "Testové otázky",
                }
            ],
            "sources": {
                "host_systemd": {"ok": True, "error": ""},
                "host_cron": {"ok": True, "error": ""},
                "containers": {"ok": True, "error": "", "failed_containers": []},
                "paperclip": {"ok": True, "error": ""},
                "watched_portals": {"ok": True, "error": ""},
            },
        }
        with patch.object(profil, "get_scheduled_tasks_snapshot", return_value=single_portal_snap):
            html_out = profil.render_planovac_page(EXEC_PROFILE, prefix="")

        # Striktní CSP (`default-src 'self'`): nesmí být žádný inline `onsubmit=` ani inline `<script>` blok!
        self.assertNotIn("onsubmit=", html_out)
        self.assertNotIn("<script>", html_out)
        self.assertIn('<script src="/planovac.js" defer></script>', html_out)
        self.assertIn("data-confirm=", html_out)
        self.assertIn("poslední sledovaný web", html_out)
        self.assertIn("zůstane prázdný", html_out)

        # Ověřit obsah same-origin /planovac.js (obsahuje window.confirm a preventDefault)
        self.assertIn("window.confirm", profil.PLANOVAC_JS)
        self.assertIn("ev.preventDefault()", profil.PLANOVAC_JS)

        # Pokud je dostupný node, ověřit reálné chování PLANOVAC_JS (cancel -> preventDefault, ok -> submit)
        node_bin = None
        for cand in ("node", "/usr/bin/node"):
            try:
                if subprocess.run([cand, "--version"], capture_output=True, timeout=5).returncode == 0:
                    node_bin = cand
                    break
            except Exception:
                continue
        if node_bin:
            harness = (
                "let submitHandler = null;\n"
                "let confirmResult = false;\n"
                "let confirmedMsg = '';\n"
                "global.document = {\n"
                "  body: { getAttribute: () => '' },\n"
                "  addEventListener: (ev, fn) => { if (ev === 'submit') submitHandler = fn; },\n"
                "};\n"
                "global.window = {\n"
                "  confirm: (m) => { confirmedMsg = m; return confirmResult; },\n"
                "  location: { href: '' },\n"
                "};\n"
                + profil.PLANOVAC_JS
                + "\n"
                "let prevented1 = false;\n"
                "confirmResult = false;\n"
                "submitHandler({ target: { getAttribute: (k) => k === 'data-confirm' ? 'Odebrat poslední?' : '' }, preventDefault: () => { prevented1 = true; } });\n"
                "let prevented2 = false;\n"
                "confirmResult = true;\n"
                "submitHandler({ target: { getAttribute: (k) => k === 'data-confirm' ? 'Odebrat poslední?' : '' }, preventDefault: () => { prevented2 = true; } });\n"
                "console.log(JSON.stringify({ prevented1, prevented2, confirmedMsg }));\n"
            )
            done = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True, timeout=10, check=True)
            res = json.loads(done.stdout.strip())
            self.assertTrue(res["prevented1"])
            self.assertFalse(res["prevented2"])
            self.assertEqual(res["confirmedMsg"], "Odebrat poslední?")


class TestP217ZulipAlertExit120Fix(unittest.TestCase):
    """P2-17: polarita-zulip-alert@ nesmí končit exit 120 při BrokenPipeError po zavření klientského socketu."""

    def test_write_client_ack_handles_broken_pipe_and_econnreset_cleanly(self) -> None:
        class _BrokenStream:
            def write(self, _data: str) -> int:
                raise BrokenPipeError(32, "Broken pipe")

            def flush(self) -> None:
                raise BrokenPipeError(32, "Broken pipe")

        class _ResetStream:
            def write(self, _data: str) -> int:
                raise ConnectionResetError(104, "Connection reset by peer")

            def flush(self) -> None:
                pass

        self.assertFalse(dohled_odesli._write_client_ack("OK\n", stream=_BrokenStream()))
        self.assertFalse(dohled_odesli._write_client_ack("OK\n", stream=_ResetStream()))
        buf = io.StringIO()
        self.assertTrue(dohled_odesli._write_client_ack("OK\n", stream=buf))
        self.assertEqual(buf.getvalue(), "OK\n")

    def test_subprocess_unix_socket_premature_client_close_exits_0_never_120_and_delivers(self) -> None:
        # Spustíme lokální HTTP mock server imitující Zulip webhook a otestujeme REÁLNÝ proces
        # `dohled_odesli.py` připojený přes `socket.socketpair(AF_UNIX, SOCK_STREAM)` na FD 0 a FD 1!
        received_requests: list[bytes] = []
        fail_first_flag = {"fail_once": False}

        class _MockZulipHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args) -> None:
                pass

            def do_POST(self) -> None:
                clen = int(self.headers.get("Content-Length") or "0")
                body = self.rfile.read(clen)
                received_requests.append(body)
                if fail_first_flag["fail_once"]:
                    fail_first_flag["fail_once"] = False
                    self.send_response(503)
                    self.end_headers()
                    self.wfile.write(b'{"result":"error","msg":"temporarily busy"}')
                    return
                time.sleep(0.15)
                payload = b'{"result":"success","ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        srv = HTTPServer(("127.0.0.1", 0), _MockZulipHandler)
        srv_port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()

        try:
            with tempfile.TemporaryDirectory() as tmp:
                cred_dir = Path(tmp) / "creds"
                cred_dir.mkdir()
                (cred_dir / "zulip-webhook").write_text(json.dumps("TEST_DUMMY_KEY"), encoding="utf-8")

                # Wrapper spustí reálný dohled_odesli.main() přesměrovaný na lokální mock port
                runner_code = (
                    "import importlib.util, sys\n"
                    "from http.client import HTTPConnection\n"
                    f"spec = importlib.util.spec_from_file_location('dohled_odesli', {str(ZULIP_DIR / 'dohled_odesli.py')!r})\n"
                    "mod = importlib.util.module_from_spec(spec)\n"
                    "spec.loader.exec_module(mod)\n"
                    "_orig_send = mod.send\n"
                    f"mod.send = lambda ev: _orig_send(ev, conn_factory=lambda _h, _p, timeout=12: HTTPConnection('127.0.0.1', {srv_port}, timeout=timeout), retry_backoff_s=(0.05, 0.05))\n"
                    "raise SystemExit(mod.main())\n"
                )
                env = {
                    **os.environ,
                    "CREDENTIALS_DIRECTORY": str(cred_dir),
                    "POLARITA_WEB": "test.polarita.example",
                    "POLARITA_NOTIFY_UID": str(os.getuid()),
                }
                event_line = json.dumps({
                    "uzel": "polarita-hq",
                    "sluzba": "Test Exit120 Guard",
                    "stav": "OK",
                    "druh": "RECOVERY",
                }).encode("utf-8") + b"\n"

                # Scénář A: Předčasné uzavření klientského socketu (přesná reprodukce exit 120!)
                client_s, server_s = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    proc = subprocess.Popen(
                        [sys.executable, "-c", runner_code],
                        stdin=server_s.fileno(),
                        stdout=server_s.fileno(),
                        stderr=subprocess.PIPE,
                        env=env,
                        close_fds=True,
                    )
                    server_s.close()
                    client_s.sendall(event_line)
                    # Klient okamžitě zavře socket ještě před dokončením HTTP POST do Zulipu!
                    client_s.close()
                    _, stderr_bytes = proc.communicate(timeout=15)
                finally:
                    try:
                        client_s.close()
                    except OSError:
                        pass
                    try:
                        server_s.close()
                    except OSError:
                        pass

                self.assertEqual(
                    proc.returncode,
                    0,
                    f"Proces nesmí skončit exit 120! rc={proc.returncode}, stderr={stderr_bytes.decode('utf-8', 'replace')}",
                )
                self.assertEqual(stderr_bytes, b"", f"Neočekávaný výstup na stderr: {stderr_bytes!r}")
                self.assertEqual(len(received_requests), 1)

                # Scénář B: Normální klient přečte b'OK\n' a transient 503 se korektně opakuje (retry)
                fail_first_flag["fail_once"] = True
                client_s2, server_s2 = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    proc2 = subprocess.Popen(
                        [sys.executable, "-c", runner_code],
                        stdin=server_s2.fileno(),
                        stdout=server_s2.fileno(),
                        stderr=subprocess.PIPE,
                        env=env,
                        close_fds=True,
                    )
                    server_s2.close()
                    client_s2.settimeout(10)
                    client_s2.sendall(event_line)
                    ack = client_s2.recv(16)
                    client_s2.close()
                    _, stderr2 = proc2.communicate(timeout=15)
                finally:
                    try:
                        client_s2.close()
                    except OSError:
                        pass
                    try:
                        server_s2.close()
                    except OSError:
                        pass

                self.assertEqual(proc2.returncode, 0)
                self.assertEqual(ack, b"OK\n")
                self.assertEqual(stderr2, b"")
                # 1 původní + 2 (první 503 + retry 200) = 3 celkem
                self.assertEqual(len(received_requests), 3)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
