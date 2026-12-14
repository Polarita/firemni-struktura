#!/usr/bin/env python3
"""Ověřovací sada pro atomické rušení termínů zkoušek a opravy `/planovac`.

Pokrývá:
  1. Extrakci životního cyklu termínů do `nasazeni/produkce/polarita_terminy_sluzba.py`,
     atomické zrušení termínu (12 potvrzených + 1 na čekací listině -> 0 potvrzených,
     0 čekajících, všichni `zruseno_terminem`), tvrdou pojistku proti povýšení při
     odhlášení i proti nové rezervaci — jak v paměťovém backendu, tak přímo proti
     skutečnému PostgreSQL (`postgres-test` v izolovaném dočasném schématu) včetně
     ověření DB triggerů `trg_guard_waitlist_active_term` a `trg_cascade_cancel_term_waitlist`.
  2. Všech 5 vad `/planovac` v `nasazeni/produkce/polarita-muj-profil.py`:
     a) přesné počty rutin Paperclip (`1 / 2` místo chybných `3 / 3` při více triggerech a pozastavené rutině),
     b) viditelný chybový banner + `N/A` při výpadku zdroje (nikdy tiché `0 / 0`),
     c) kompletní skenování všech hostitelských i kontejnerových časovačů a cronů
        (`/etc/crontab`, `/etc/cron.d/*`, `/etc/cron.{hourly,daily,weekly,monthly}/*`,
        `/var/spool/cron/crontabs/*`, `/etc|/usr/lib|/lib/systemd/system`),
     d) odkaz `/planovac` na kartě IT (`3701`) bez duplicit,
     e) smazání posledního sledovaného webu ponechá `[]` (nikdy neobnoví 11 výchozích).
"""

from __future__ import annotations

from collections import Counter
from html.parser import HTMLParser
import importlib.util
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
PROD_DIR = ROOT / "nasazeni" / "produkce"
if str(PROD_DIR) not in sys.path:
    sys.path.insert(0, str(PROD_DIR))

import polarita_terminy_sluzba as terminy_sluzba
import polarita_vlna34_portal as portal


def _load_profil_module():
    path = PROD_DIR / "polarita-muj-profil.py"
    spec = importlib.util.spec_from_file_location("polarita_muj_profil_audit52", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["polarita_muj_profil_audit52"] = mod
    spec.loader.exec_module(mod)
    return mod


profil = _load_profil_module()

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

IT_3701_PROFILE = {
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


class _HrefParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[dict[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            self.links.append({k: ("" if v is None else v) for k, v in attrs})


def _pg_cmd_prefix() -> list[str]:
    if Path("/usr/local/lib/polarita-portal/polarita-muj-profil.py").is_file():
        return [
            "incus", "exec", "-T", "postgres-test", "--",
            "runuser", "-u", "postgres", "--",
            "psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-d", "db_erp_lhutnik",
        ]
    return [
        "sudo", "-n", "incus", "exec", "-T", "--project", "polarita", "polarita-hq", "--",
        "incus", "exec", "-T", "postgres-test", "--",
        "runuser", "-u", "postgres", "--",
        "psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-d", "db_erp_lhutnik",
    ]


def _can_reach_live_postgres() -> bool:
    if os.environ.get("POLARITA_SKIP_LIVE_PG") == "1":
        return False
    try:
        done = subprocess.run(
            _pg_cmd_prefix() + ["-c", "SELECT 1;"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=45,
        )
        return done.returncode == 0 and done.stdout.strip() == "1"
    except Exception:
        return False


def _make_live_pg_runners():
    base_cmd = _pg_cmd_prefix()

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


class TestTerminLifecycleInMemory(unittest.TestCase):
    """Ověření extrahované služby termínů a přesného scénáře 12+1 v paměti i přes HTTP router."""

    def setUp(self) -> None:
        self.store = portal.InMemoryVlna34Backend()

    def test_exact_audit_scenario_12_confirmed_plus_1_waitlist_cancel_and_withdraw_no_promotion(self) -> None:
        term_code = "E2A-2027-01-14-0900"
        term_id = "EXAM-E2A-2027-01-14"

        for i in range(1, 13):
            res = self.store.enroll_waitlist_atomic(
                term_code=term_code,
                course_code="AKAD-E2A-ELEKTRO",
                participant_email=f"ucastnik.{i:02d}@priklad.cz",
                participant_name=f"Účastník {i:02d}",
            )
            self.assertEqual(res["status"], "CONFIRMED")

        wl_res = self.store.enroll_waitlist_atomic(
            term_code=term_code,
            course_code="AKAD-E2A-ELEKTRO",
            participant_email="nahradnik.13@priklad.cz",
            participant_name="Náhradník 13",
        )
        self.assertEqual(wl_res["status"], "WAITLISTED")

        # Atomické zrušení termínu musí současně uzavřít všech 12 potvrzených + 1 čekajícího
        cancelled = self.store.cancel_exam_term(term_id, reason="Nemoc zkušební komise")
        self.assertEqual(cancelled["status"], "CANCELLED")
        self.assertIsNotNone(cancelled.get("cancelled_at"))
        self.assertEqual(cancelled["affected_confirmed_count"], 12)
        self.assertEqual(cancelled["affected_waitlisted_count"], 1)
        self.assertEqual(cancelled["affected_total_count"], 13)
        self.assertEqual(len(cancelled["affected_confirmed_emails"]), 12)
        self.assertEqual(cancelled["affected_waitlisted_emails"], ["nahradnik.13@priklad.cz"])

        rows_after = self.store.list_waitlist(term_code)
        self.assertEqual(len(rows_after), 13)
        self.assertEqual(sum(1 for r in rows_after if r["status"] in {"CONFIRMED", "OFFERED"}), 0)
        self.assertEqual(sum(1 for r in rows_after if r["status"] == "WAITLISTED"), 0)
        self.assertTrue(all(r["status"] == "zruseno_terminem" for r in rows_after))
        self.assertTrue(all(bool(r.get("cancelled_at")) for r in rows_after))
        self.assertTrue(all("Nemoc zkušební komise" in str(r.get("cancel_reason") or "") for r in rows_after))

        # Následný pokus o odhlášení jednoho ze 12 NESMÍ povýšit 13. náhradníka!
        withdraw = self.store.cancel_waitlist_atomic(
            term_code=term_code,
            participant_email="ucastnik.01@priklad.cz",
        )
        self.assertFalse(withdraw["found"])
        self.assertTrue(withdraw["already_cancelled"])
        self.assertTrue(withdraw["term_cancelled"])
        self.assertIsNone(withdraw["promoted_email"])

        # Explicitní promote_next_waitlist rovněž nesmí nikoho povýšit
        self.assertIsNone(self.store.promote_next_waitlist(term_code))

        # Nová rezervace na zrušený termín musí selhat
        with self.assertRaisesRegex(ValueError, "CANCELLED"):
            self.store.enroll_waitlist_atomic(
                term_code=term_code,
                course_code="AKAD-E2A-ELEKTRO",
                participant_email="novy.14@priklad.cz",
                participant_name="Nový 14",
            )

        # HTTP POST na zrušený termín vrací 400
        body = urlencode({
            "term_code": term_code,
            "action": "enroll",
            "participant_name": "Nový 14",
            "participant_email": "novy.14@priklad.cz",
        }).encode("utf-8")
        st, _ct, html_bytes = portal.dispatch_post(
            "/skoleni/waitlist", body, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store
        )
        self.assertEqual(st, 400)
        self.assertIn("CANCELLED", html_bytes.decode("utf-8"))

    def test_even_stale_active_rows_cannot_be_promoted_on_cancelled_term(self) -> None:
        # Simulace nekonzistentního starého stavu (jako v auditu před opravou):
        # termín je CANCELLED, ale někdo natvrdo podstrčil řádky CONFIRMED + WAITLISTED.
        term_code = "E2A-2027-01-28-0900"
        self.store.enroll_waitlist_atomic(
            term_code=term_code,
            course_code="AKAD-E2A-ELEKTRO",
            participant_email="a@priklad.cz",
            participant_name="A",
        )
        self.store.state["skoleni_waitlist"].append({
            "id": 999,
            "term_id": "EXAM-E2A-2027-01-28",
            "term_code": term_code,
            "course_code": "AKAD-E2A-ELEKTRO",
            "course_name": "Elektrotechnik",
            "capacity": 1,
            "participant_email": "b@priklad.cz",
            "participant_name": "B",
            "status": "WAITLISTED",
            "created_at": "2026-12-11T10:00:00+00:00",
        })
        for raw in self.store.state["skoleni_terminy"]:
            if raw["term_code"] == term_code:
                raw["status"] = "CANCELLED"
        res = self.store.cancel_waitlist_atomic(term_code=term_code, participant_email="a@priklad.cz")
        self.assertTrue(res["term_cancelled"])
        self.assertIsNone(res["promoted_email"])
        b_row = next(r for r in self.store.list_waitlist(term_code) if r["participant_email"] == "b@priklad.cz")
        self.assertEqual(b_row["status"], "WAITLISTED")

    def test_pg_service_sql_uses_for_update_atomic_cancel_and_trigger_guards(self) -> None:
        ddl = terminy_sluzba.build_terminy_schema_ddl("polarita_vlna34", include_seed=True)
        self.assertIn("trg_guard_waitlist_active_term", ddl)
        self.assertIn("trg_cascade_cancel_term_waitlist", ddl)
        self.assertIn("FOR SHARE", ddl)
        self.assertIn("check_violation", ddl)

        captured: list[str] = []

        def fake_run(sql: str) -> str:
            captured.append(sql)
            if "_term_cancel_ctx" in sql:
                return json.dumps({
                    "found": True,
                    "term": {"term_id": "EXAM-E2A-2027-01-14", "term_code": "E2A-2027-01-14-0900", "status": "CANCELLED"},
                    "affected_confirmed_count": 12,
                    "affected_waitlisted_count": 1,
                    "affected_confirmed_emails": [f"u{i:02d}@ex.cz" for i in range(1, 13)],
                    "affected_waitlisted_emails": ["wl13@ex.cz"],
                })
            return json.dumps({
                "found": False,
                "already_cancelled": True,
                "freed_seat": False,
                "promoted_email": None,
                "term_cancelled": True,
            })

        svc = terminy_sluzba.PgTerminyService(run_sql=fake_run, query_json=lambda _: [], schema="polarita_vlna34")
        svc._ready = True
        canc = svc.cancel_exam_term("EXAM-E2A-2027-01-14", reason="Zkouška")
        self.assertEqual(canc["affected_confirmed_count"], 12)
        self.assertEqual(canc["affected_waitlisted_count"], 1)
        self.assertEqual(canc["affected_total_count"], 13)
        cancel_sql = captured[-1]
        self.assertIn("BEGIN;", cancel_sql)
        self.assertIn("FOR UPDATE", cancel_sql)
        self.assertIn("status = 'zruseno_terminem'", cancel_sql)
        self.assertIn("status = 'CANCELLED'", cancel_sql)
        self.assertIn("COMMIT;", cancel_sql)

        w_res = svc.cancel_waitlist_atomic(term_code="E2A-2027-01-14-0900", participant_email="u01@ex.cz")
        self.assertTrue(w_res["term_cancelled"])
        self.assertIsNone(w_res["promoted_email"])
        withdraw_sql = captured[-1]
        self.assertIn("NOT term_cancelled", withdraw_sql)
        self.assertIn("NOT EXISTS", withdraw_sql)
        self.assertIn("ZRUSENO_TERMINEM", withdraw_sql)


class TestTerminLifecycleRealPostgres(unittest.TestCase):
    """Živý integrační test proti reálnému PostgreSQL (`postgres-test`) v izolovaném schématu."""

    def test_real_postgres_12_plus_1_atomic_cancel_and_db_triggers(self) -> None:
        if not _can_reach_live_postgres():
            self.skipTest("Živý PostgreSQL přes incus/polarita-hq není v tomto prostředí dostupný.")

        run_sql, query_json = _make_live_pg_runners()
        test_schema = f"polarita_test_terminy_{secrets.token_hex(4)}"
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

            # 1. Přesný scénář z auditu: 12 potvrzených + 1 náhradník na E2A-2027-01-14-0900
            term_code = "E2A-2027-01-14-0900"
            for i in range(1, 13):
                rec = svc.enroll_waitlist_atomic(
                    term_code=term_code,
                    course_code="AKAD-E2A-ELEKTRO",
                    participant_email=f"pg.u{i:02d}@priklad.cz",
                    participant_name=f"PG Účastník {i:02d}",
                )
                self.assertEqual(rec["status"], "CONFIRMED")

            wl13 = svc.enroll_waitlist_atomic(
                term_code=term_code,
                course_code="AKAD-E2A-ELEKTRO",
                participant_email="pg.wl13@priklad.cz",
                participant_name="PG Náhradník 13",
            )
            self.assertEqual(wl13["status"], "WAITLISTED")

            # 2. Atomické zrušení termínu v 1 transakci (FOR UPDATE)
            cancelled = svc.cancel_exam_term("EXAM-E2A-2027-01-14", reason="Audit PG zrušení termínu")
            self.assertEqual(cancelled["status"], "CANCELLED")
            self.assertIsNotNone(cancelled.get("cancelled_at"))
            self.assertEqual(cancelled["affected_confirmed_count"], 12)
            self.assertEqual(cancelled["affected_waitlisted_count"], 1)
            self.assertEqual(cancelled["affected_total_count"], 13)
            self.assertEqual(len(cancelled["affected_confirmed_emails"]), 12)
            self.assertEqual(cancelled["affected_waitlisted_emails"], ["pg.wl13@priklad.cz"])

            # Ověřit přímo v PG: 0 potvrzených, 0 na čekací listině, 13 zruseno_terminem
            rows = svc.list_waitlist(term_code)
            self.assertEqual(len(rows), 13)
            self.assertEqual(sum(1 for r in rows if r["status"] in {"CONFIRMED", "OFFERED"}), 0)
            self.assertEqual(sum(1 for r in rows if r["status"] == "WAITLISTED"), 0)
            self.assertTrue(all(r["status"] == "zruseno_terminem" for r in rows))
            self.assertTrue(all(r.get("cancelled_at") is not None for r in rows))

            # 3. Pokus o odhlášení 1 ze 12 -> 0 povýšených, waitlist zůstává zavřený
            w_res = svc.cancel_waitlist_atomic(term_code=term_code, participant_email="pg.u01@priklad.cz")
            self.assertFalse(w_res["found"])
            self.assertTrue(w_res["already_cancelled"])
            self.assertTrue(w_res["term_cancelled"])
            self.assertIsNone(w_res["promoted_email"])
            self.assertIsNone(svc.promote_next_waitlist(term_code))

            # 4. Pokus o novou rezervaci přes aplikaci -> odmítnuto (ValueError)
            with self.assertRaisesRegex(ValueError, "CANCELLED"):
                svc.enroll_waitlist_atomic(
                    term_code=term_code,
                    course_code="AKAD-E2A-ELEKTRO",
                    participant_email="pg.late@priklad.cz",
                    participant_name="PG Pozdě",
                )

            # 5. Přímý SQL zásah na zrušený termín MUSÍ zablokovat PostgreSQL trigger trg_guard_waitlist_active_term
            with self.assertRaisesRegex(RuntimeError, "zrušený/uzavřený termín"):
                run_sql(
                    f"UPDATE {test_schema}.skoleni_waitlist SET status = 'CONFIRMED' "
                    f"WHERE term_code = '{term_code}' AND participant_email = 'pg.wl13@priklad.cz';"
                )
            with self.assertRaisesRegex(RuntimeError, "zrušený/uzavřený termín"):
                run_sql(
                    f"INSERT INTO {test_schema}.skoleni_waitlist "
                    "(term_id, term_code, course_code, course_name, capacity, participant_email, participant_name, status) "
                    f"VALUES ('EXAM-E2A-2027-01-14', '{term_code}', 'AKAD-E2A-ELEKTRO', 'Test', 12, 'sql.bypass@priklad.cz', 'Bypass', 'CONFIRMED');"
                )

            # 6. Přímý SQL UPDATE skoleni_terminy SET status='CANCELLED' musí díky triggeru trg_cascade_cancel_term_waitlist
            #    kaskádově uzavřít aktivní rezervace i bez aplikační vrstvy!
            term2 = "VED-2027-01-14-0900"
            svc.enroll_waitlist_atomic(
                term_code=term2,
                course_code="AKAD-E2A-VEDOUCI",
                participant_email="ved.sql@priklad.cz",
                participant_name="Vedoucí SQL",
            )
            run_sql(
                f"UPDATE {test_schema}.skoleni_terminy SET status = 'CANCELLED', cancel_reason = 'Přímý SQL zásah' "
                "WHERE term_id = 'EXAM-VED-2027-01-14';"
            )
            ved_rows = svc.list_waitlist(term2)
            self.assertEqual(len(ved_rows), 1)
            self.assertEqual(ved_rows[0]["status"], "zruseno_terminem")
        finally:
            run_sql(f"DROP SCHEMA IF EXISTS {test_schema} CASCADE;")


class TestPlanovacFiveDefects(unittest.TestCase):
    """Ověření oprav všech 5 vad `/planovac` v `polarita-muj-profil.py`."""

    def test_2a_paperclip_routine_counts_never_double_count_triggers_or_paused(self) -> None:
        # 2 rutiny: první aktivní se 2 triggery, druhá pozastavená s 1 zapnutým triggerem -> 3 řádky před deduplikací!
        # Starý kód zobrazil 3 / 3; správně musí být 1 / 2!
        raw_routines = [
            {"id": "r-1", "title": "HLIDKA-A", "status": "active", "cron": "0 8 * * 1-5", "enabled": "true", "last_run": "2026-12-11 08:00"},
            {"id": "r-1", "title": "HLIDKA-A", "status": "active", "cron": "0 15 * * 1-5", "enabled": "true", "last_run": "2026-12-11 15:00"},
            {"id": "r-2", "title": "HLIDKA-B", "status": "paused", "cron": "0 9 * * 1", "enabled": "true", "last_run": "—"},
        ]
        active_cnt, total_cnt, deduped = profil.summarize_paperclip_routines(raw_routines)
        self.assertEqual(active_cnt, 1)
        self.assertEqual(total_cnt, 2)
        self.assertEqual(len(deduped), 2)
        self.assertIn("0 8 * * 1-5", deduped[0]["cron"])
        self.assertIn("0 15 * * 1-5", deduped[0]["cron"])

        fake_snap = {
            "generated_at": "2026-12-11T12:00:00+00:00",
            "host_timers": [],
            "container_timers": [],
            "containers_scanned": 2,
            "paperclip_routines": raw_routines,
            "ticr_receipt": None,
            "watched_portals": [],
            "sources": {
                "host_systemd": {"ok": True, "error": ""},
                "host_cron": {"ok": True, "error": ""},
                "containers": {"ok": True, "error": "", "failed_containers": []},
                "paperclip": {"ok": True, "error": ""},
                "watched_portals": {"ok": True, "error": ""},
            },
        }
        with patch.object(profil, "get_scheduled_tasks_snapshot", return_value=fake_snap):
            html_out = profil.render_planovac_page(EXEC_PROFILE, prefix="")
        self.assertIn(">1 / 2<", html_out)
        self.assertNotIn(">3 / 3<", html_out)

    def test_2b_source_outage_renders_error_banner_and_na_never_silent_zero_zero(self) -> None:
        outage_snap = {
            "generated_at": "2026-12-11T12:00:00+00:00",
            "host_timers": [],
            "container_timers": [],
            "containers_scanned": 0,
            "paperclip_routines": [],
            "ticr_receipt": None,
            "watched_portals": [],
            "sources": {
                "host_systemd": {"ok": False, "error": "systemctl timeout 10s"},
                "host_cron": {"ok": True, "error": ""},
                "containers": {"ok": False, "error": "Incus daemon nedostupný", "failed_containers": []},
                "paperclip": {"ok": False, "error": "db_paperclip connection refused"},
                "watched_portals": {"ok": False, "error": "Poškozený JSON"},
            },
        }
        with patch.object(profil, "get_scheduled_tasks_snapshot", return_value=outage_snap):
            html_out = profil.render_planovac_page(EXEC_PROFILE, prefix="")
        self.assertIn("Zdroj nedostupný", html_out)
        self.assertIn("systemctl timeout 10s", html_out)
        self.assertIn("Incus daemon nedostupný", html_out)
        self.assertIn("db_paperclip connection refused", html_out)
        self.assertIn("Poškozený JSON", html_out)
        self.assertIn(">N/A<", html_out)
        self.assertIn("Chyba načtení", html_out)
        self.assertNotIn(">0 / 0<", html_out)

    def test_2c_complete_host_and_container_timer_and_cron_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Host crony ve všech 7 umístěních
            (root / "etc").mkdir(parents=True)
            (root / "etc" / "crontab").write_text(
                "# komentář\nSHELL=/bin/sh\n15 3 * * * root /usr/local/bin/custom-root-job\n",
                encoding="utf-8",
            )
            (root / "etc" / "cron.d").mkdir()
            (root / "etc" / "cron.d" / ".placeholder").write_text("ignore", encoding="utf-8")
            (root / "etc" / "cron.d" / "sanoid").write_text(
                "*/15 * * * * root /usr/sbin/sanoid --cron\n", encoding="utf-8"
            )
            (root / "etc" / "cron.d" / "vlastni-zaloha").write_text(
                "@daily backup /usr/local/bin/zaloha.sh\n", encoding="utf-8"
            )
            for period in ("hourly", "daily", "weekly", "monthly"):
                pdir = root / "etc" / f"cron.{period}"
                pdir.mkdir()
                (pdir / ".placeholder").write_text("", encoding="utf-8")
                (pdir / f"job-{period}").write_text("#!/bin/sh\n", encoding="utf-8")
            spool = root / "var" / "spool" / "cron" / "crontabs"
            spool.mkdir(parents=True)
            (spool / "root").write_text("0 4 * * * /root/cleanup.sh\n", encoding="utf-8")
            (spool / "polarita").write_text("*/5 * * * * cmk --inventorize-marked-hosts\n", encoding="utf-8")

            rows, errs = profil._collect_cron_jobs(root=root, host_label="polarita-hq", skip_stock_os=False)
            self.assertEqual(errs, [])
            units = {r["unit"] for r in rows}
            self.assertIn("cron:/etc/crontab", units)
            self.assertIn("cron.d:sanoid", units)
            self.assertIn("cron.d:vlastni-zaloha", units)
            self.assertIn("cron.hourly:job-hourly", units)
            self.assertIn("cron.daily:job-daily", units)
            self.assertIn("cron.weekly:job-weekly", units)
            self.assertIn("cron.monthly:job-monthly", units)
            self.assertIn("crontab:root", units)
            self.assertIn("crontab:polarita", units)

            # Systemd parser nesmí zahazovat sanoid.timer ani vlastní časovače
            sample_timers = (
                "Fri 2026-12-11 15:15:00 CET 1min Fri 2026-12-11 15:00:00 CET 13min ago sanoid.timer sanoid.service\n"
                "Sat 2026-12-12 00:20:57 CET 9h Fri 2026-12-11 00:49:33 CET - logrotate.timer logrotate.service\n"
                "Fri 2027-01-01 07:31:04 CET 2w - - polarita-ticr-mesicni-kontrola.timer polarita-ticr-mesicni-kontrola.service\n"
            )
            parsed_timers = profil._parse_systemd_timers_output(sample_timers, source_host="polarita-hq", include_all=True)
            self.assertEqual(
                {r["unit"] for r in parsed_timers},
                {"sanoid.timer", "logrotate.timer", "polarita-ticr-mesicni-kontrola.timer"},
            )

            # Kontejnerový pre-filtr: /usr/lib/systemd/system + timers.target.wants + cron.d + crontabs
            ct_usrlib = root / "ct_usrlib"
            (ct_usrlib / "usr" / "lib" / "systemd" / "system").mkdir(parents=True)
            (ct_usrlib / "usr" / "lib" / "systemd" / "system" / "polarita-custom.timer").write_text("[Timer]\n", encoding="utf-8")
            self.assertTrue(profil._container_has_nonstock_systemd_timers("ct-usrlib", rootfs=ct_usrlib))

            ct_wants = root / "ct_wants"
            (ct_wants / "etc" / "systemd" / "system" / "timers.target.wants").mkdir(parents=True)
            (ct_wants / "etc" / "systemd" / "system" / "timers.target.wants" / "certbot.timer").write_text("", encoding="utf-8")
            self.assertTrue(profil._container_has_nonstock_systemd_timers("ct-wants", rootfs=ct_wants))

            ct_cron = root / "ct_cron"
            (ct_cron / "var" / "spool" / "cron" / "crontabs").mkdir(parents=True)
            (ct_cron / "var" / "spool" / "cron" / "crontabs" / "polarita").write_text("*/5 * * * * /omd/bin/job\n", encoding="utf-8")
            self.assertFalse(profil._container_has_nonstock_systemd_timers("ct-cron", rootfs=ct_cron))
            self.assertTrue(profil._container_has_polarita_timers("ct-cron", rootfs=ct_cron))
            ct_rows = profil._collect_container_timers("ct-cron", rootfs=ct_cron)
            self.assertEqual(len(ct_rows), 1)
            self.assertEqual(ct_rows[0]["unit"], "crontab:polarita")

    def test_2d_it_3701_has_planovac_acl_and_tile_without_duplicates(self) -> None:
        self.assertTrue(profil._can_access_planovac(IT_3701_PROFILE))
        self.assertIn("planovac", profil.visible_apps_for(IT_3701_PROFILE))

        with (
            patch.object(profil, "get_consent", return_value="2026-12-01T10:00:00+00:00"),
            patch.object(profil, "get_business_kpi", return_value=None),
        ):
            html_out = profil.render_profile_page(IT_3701_PROFILE, prefix="")
        parser = _HrefParser()
        parser.feed(html_out)
        hrefs = [lnk.get("href", "") for lnk in parser.links]
        self.assertEqual({u: c for u, c in Counter(hrefs).items() if c > 1}, {})
        plan_links = [lnk for lnk in parser.links if lnk.get("href") == "/planovac"]
        self.assertEqual(len(plan_links), 1)
        self.assertEqual(plan_links[0].get("target"), "_blank")
        self.assertIn("noopener", (plan_links[0].get("rel") or "").split())

    def test_2e_deleting_last_watched_portal_keeps_empty_list_never_resurrects_11_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pfile = Path(tmp) / "sledovane-weby.json"
            with patch.object(profil, "WATCHED_PORTALS_FILE", pfile):
                # 1. Soubor neexistuje -> jednorázový seed 11 výchozích portálů
                seeded, ok_seed, err_seed = profil.load_watched_external_portals_status()
                self.assertTrue(ok_seed)
                self.assertEqual(err_seed, "")
                self.assertEqual(len(seeded), len(profil.WATCHED_EXTERNAL_PORTALS))
                self.assertTrue(pfile.is_file())

                # 2. Smazání posledního portálu -> uloží se `[]`, nesmí se vzkřísit 11 výchozích!
                profil.save_watched_external_portals([])
                after_del, ok_empty, err_empty = profil.load_watched_external_portals_status()
                self.assertTrue(ok_empty)
                self.assertEqual(err_empty, "")
                self.assertEqual(after_del, [])

                fake_snap = {
                    "generated_at": "2026-12-11T12:00:00+00:00",
                    "host_timers": [],
                    "container_timers": [],
                    "containers_scanned": 1,
                    "paperclip_routines": [],
                    "ticr_receipt": None,
                    "watched_portals": after_del,
                    "sources": {
                        "host_systemd": {"ok": True, "error": ""},
                        "host_cron": {"ok": True, "error": ""},
                        "containers": {"ok": True, "error": "", "failed_containers": []},
                        "paperclip": {"ok": True, "error": ""},
                        "watched_portals": {"ok": True, "error": ""},
                    },
                }
                with patch.object(profil, "get_scheduled_tasks_snapshot", return_value=fake_snap):
                    html_out = profil.render_planovac_page(EXEC_PROFILE, prefix="")
                self.assertIn("Seznam sledovaných webů je prázdný.", html_out)
                self.assertIn("/planovac/web-obnovit", html_out)
                self.assertNotIn("https://www.ticr.eu/inpage/testove-otazky-ez/", html_out)

                # 3. Poškozený soubor -> viditelná chyba, nesmí se tiše přepsat výchozími 11!
                pfile.write_text("{corrupt-json", encoding="utf-8")
                corrupt_items, ok_corrupt, err_corrupt = profil.load_watched_external_portals_status()
                self.assertFalse(ok_corrupt)
                self.assertEqual(corrupt_items, [])
                self.assertIn("Chyba čtení", err_corrupt)
                self.assertEqual(pfile.read_text(encoding="utf-8"), "{corrupt-json")


if __name__ == "__main__":
    unittest.main()
