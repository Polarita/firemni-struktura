#!/usr/bin/env python3
"""Jednotkové testy (unittest, stdlib) pro B2 (ranní briefing) a B3 (infra watchdog).

Testované moduly:
  - nasazeni/produkce/polarita-ranni-briefing.py
  - nasazeni/produkce/polarita-watchdog.py
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
BRIEFING_PATH = ROOT / "nasazeni" / "produkce" / "polarita-ranni-briefing.py"
WATCHDOG_PATH = ROOT / "nasazeni" / "produkce" / "polarita-watchdog.py"

# Shodný validátor služby z nasazeni/produkce/telegram_odesli.py
TELEGRAM_SERVICE_REGEX = re.compile(r"^[\w .:/()\-áčďéěíňóřšťúůýžÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ]{1,160}$")


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul z {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _sample_briefing_snapshot(*, healthy: bool = True) -> dict:
    return {
        "generated_at_utc": "2026-12-09T06:00:00+00:00",
        "generated_at_prague": "09.12.2026 07:00",
        "date_cs": "09.12.2026",
        "decisions": {
            "pending_count": 2,
            "items": [
                {"id": "dec-1", "type": "propose_stock_issue", "created_at": "2026-12-08T14:00:00Z"},
                {"id": "dec-2", "type": "propose_spis_vazba", "created_at": "2026-12-08T16:30:00Z"},
            ],
            "error": None,
        },
        "calls": {
            "unique_calls_24h": 3,
            "segments_24h": 5,
            "total_duration_s": 245.5,
            "callers": ["Václav Šercl", "SVJ Sluneční 14"],
            "tasks_24h": 2,
            "open_tasks": 2,
            "recent_tasks": [
                {"id": 1, "caller_name": "Václav Šercl", "category": "pravni_isds", "priority": "P2", "status": "open"}
            ],
            "portal_url": "https://firma.polarita.cz/hovory",
            "jsonl_error": None,
            "tasks_error": None,
        },
        "deadlines": {
            "plan_due_14d": [
                {"kod": "TEST-D1-PREDPIS", "popis": "Kontrola", "pristi_kontrola": "2026-12-01", "po_lhute": True}
            ],
            "revize_due_14d": [],
            "meridla_due_14d": [],
            "deadlines_total_14d": 1,
            "svj_open": [
                {"request_id": "REQ-2026-001", "title": "Pravidelná revize", "priority": "NORMAL", "status": "NEW"},
                {"request_id": "REQ-2026-002", "title": "Nouzové osvětlení", "priority": "HIGH", "status": "IN_PROGRESS"},
            ],
            "svj_open_count": 2,
            "error": None,
        },
        "cashflow": {
            "invoices_total_count": 3,
            "invoices_total_czk": 33988.90,
            "pending_approval_count": 1,
            "pending_approval_czk": 2964.50,
            "ready_to_pay_count": 1,
            "ready_to_pay_czk": 25095.40,
            "deferred_count": 1,
            "deferred_czk": 5929.00,
            "contract_total_czk": 624500.00,
            "billed_total_czk": 212000.00,
            "unbilled_total_czk": 412500.00,
            "ready_to_bill_cases": 2,
            "error": None,
        },
        "server": {
            "load_1m": 1.2 if healthy else 14.5,
            "load_5m": 1.4 if healthy else 11.8,
            "load_15m": 1.1 if healthy else 9.2,
            "mem_total_mib": 8360.0,
            "mem_available_mib": 1520.0 if healthy else 310.0,
            "swap_total_mib": 6143.0,
            "swap_used_pct": 22.0 if healthy else 89.5,
            "sip": {
                "registered": 3 if healthy else 2,
                "expected": 3,
                "ok": healthy,
                "registrations": ["odorik-796321-reg", "odorik-796322-reg", "odorik-796323-reg"] if healthy else ["odorik-796321-reg", "odorik-796322-reg"],
                "unregistered": [] if healthy else ["odorik-796323-reg"],
                "error": None,
            },
            "http_probes": [
                {
                    "name": "akademie",
                    "url": "https://akademie.polarita.cz/login/index.php",
                    "status_code": 200 if healthy else 0,
                    "elapsed_s": 0.42 if healthy else 6.02,
                    "ok": healthy,
                    "error": None if healthy else "TimeoutError: timed out",
                },
                {
                    "name": "firma",
                    "url": "https://firma.polarita.cz/",
                    "status_code": 302,
                    "elapsed_s": 0.35,
                    "ok": True,
                    "error": None,
                },
            ],
            "all_http_ok": healthy,
            "healthy": healthy,
        },
    }


class TestRanniBriefingB2(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_module("polarita_ranni_briefing_test", BRIEFING_PATH)

    def test_parse_live_calls_jsonl_filters_24h(self) -> None:
        now = datetime(2026, 12, 9, 6, 0, tzinfo=timezone.utc)
        lines = [
            json.dumps(
                {
                    "timestamp": (now - timedelta(hours=2)).isoformat(),
                    "call_id": "call-1",
                    "caller_name": "Václav Šercl",
                    "duration_s": 42.5,
                }
            ),
            json.dumps(
                {
                    "timestamp": (now - timedelta(hours=1)).isoformat(),
                    "call_id": "call-1",
                    "caller_name": "Václav Šercl",
                    "duration_s": 30.0,
                }
            ),
            json.dumps(
                {
                    "timestamp": (now - timedelta(hours=30)).isoformat(),
                    "call_id": "call-old",
                    "caller_name": "Starý hovor",
                    "duration_s": 99.0,
                }
            ),
            "not-valid-json",
        ]
        res = self.mod.parse_live_calls_jsonl("\n".join(lines), now_utc=now, window_hours=24)
        self.assertEqual(res["unique_calls_24h"], 1)
        self.assertEqual(res["segments_24h"], 2)
        self.assertEqual(res["total_duration_s"], 72.5)
        self.assertEqual(res["callers"], ["Václav Šercl"])

    def test_parse_meminfo_loadavg_and_sip(self) -> None:
        mem_txt = (
            "MemTotal:        8560640 kB\n"
            "MemFree:          204800 kB\n"
            "MemAvailable:    1536000 kB\n"
            "SwapTotal:       6291456 kB\n"
            "SwapFree:        4718592 kB\n"
        )
        mem = self.mod.parse_meminfo(mem_txt)
        self.assertEqual(mem["mem_available_mib"], 1500.0)
        self.assertEqual(mem["swap_used_pct"], 25.0)

        load = self.mod.parse_loadavg("1.23 2.34 3.45 1/500 12345\n")
        self.assertEqual(load["load_5m"], 2.34)

        sip_ok_out = (
            " <Registration/ServerURI> <Auth> <Status>\n"
            "==========================================\n"
            " odorik-796321-reg/sip:sip.odorik.cz:6688 odorik-796321-auth Registered (exp. 400s)\n"
            " odorik-796322-reg/sip:sip.odorik.cz:6688 odorik-796322-auth Registered (exp. 400s)\n"
            " odorik-796323-reg/sip:sip.odorik.cz:6688 odorik-796323-auth Registered (exp. 400s)\n"
        )
        sip_ok = self.mod.parse_odorik_sip_registrations(sip_ok_out, expected=3)
        self.assertTrue(sip_ok["ok"])
        self.assertEqual(sip_ok["registered"], 3)

        sip_bad_out = sip_ok_out.replace("odorik-796323-auth Registered", "odorik-796323-auth Rejected")
        sip_bad = self.mod.parse_odorik_sip_registrations(sip_bad_out, expected=3)
        self.assertFalse(sip_bad["ok"])
        self.assertEqual(sip_bad["registered"], 2)

    def test_telegram_card_strict_validation_rules(self) -> None:
        snap_ok = _sample_briefing_snapshot(healthy=True)
        card = self.mod.format_telegram_card(snap_ok)
        self.assertNotIn("—", card["service"])
        self.assertNotIn("–", card["service"])
        self.assertIsNotNone(TELEGRAM_SERVICE_REGEX.fullmatch(card["service"]))
        self.assertIn((card["status"], card["kind"]), self.mod.TELEGRAM_ALLOWED_PAIRS)
        self.assertEqual((card["status"], card["kind"]), ("INFO", "TEST"))
        self.assertLessEqual(len(card["detail"]), 380)
        self.assertIn("https://firma.polarita.cz/hovory", card["detail"])

        # Zhoršený stav musí dát WARNING/PROBLEM a detail vždy <= 380
        snap_bad = _sample_briefing_snapshot(healthy=False)
        card_bad = self.mod.format_telegram_card(snap_bad)
        self.assertEqual((card_bad["status"], card_bad["kind"]), ("WARNING", "PROBLEM"))
        self.assertLessEqual(len(card_bad["detail"]), 380)

        # Sanitizer nahradí dlouhou pomlčku za ASCII pomlčku
        sanitized = self.mod.sanitize_telegram_service("Ranní briefing — Anna · 3602")
        self.assertNotIn("—", sanitized)
        self.assertIsNotNone(TELEGRAM_SERVICE_REGEX.fullmatch(sanitized))

        # Oříznutí dlouhého detailu přesně na <= 380
        long_detail = self.mod.truncate_telegram_detail("A" * 500, max_len=380)
        self.assertEqual(len(long_detail), 380)
        self.assertTrue(long_detail.endswith("..."))

    def test_zulip_briefing_contains_all_five_sections(self) -> None:
        md = self.mod.format_zulip_briefing(_sample_briefing_snapshot(healthy=True))
        for expected_fragment in (
            "Anna Sedláčková (ai · 3602 · tajemnik)",
            "Decisions",
            "https://firma.polarita.cz/hovory",
            "db_erp_lhutnik",
            "polarita_vlna34",
            "3/3 Registered",
            "https://akademie.polarita.cz/login/index.php",
            "https://firma.polarita.cz/",
        ):
            self.assertIn(expected_fragment, md)

    def test_dry_run_vs_send_and_brana_fallback(self) -> None:
        snap = _sample_briefing_snapshot(healthy=True)
        tg_calls: list[dict] = []
        zulip_calls: list[dict] = []

        def fake_tg(card, **kwargs):
            tg_calls.append(dict(card))
            return {"ok": True}

        def fake_zulip(content, **kwargs):
            zulip_calls.append({"content": content, **kwargs})
            return {"ok": True}

        dry = self.mod.run_briefing(send=False, snapshot=snap, telegram_sender=fake_tg, zulip_sender=fake_zulip)
        self.assertEqual(dry["mode"], "dry-run")
        self.assertEqual(tg_calls, [])
        self.assertEqual(zulip_calls, [])
        self.assertLessEqual(dry["telegram_detail_len"], 380)

        live = self.mod.run_briefing(send=True, snapshot=snap, telegram_sender=fake_tg, zulip_sender=fake_zulip)
        self.assertEqual(live["mode"], "send")
        self.assertEqual(live["errors"], [])
        self.assertEqual(len(tg_calls), 1)
        self.assertEqual(len(zulip_calls), 1)
        self.assertEqual(zulip_calls[0]["stream"], "11-vedeni")
        self.assertEqual(zulip_calls[0]["topic"], "denni-prehled")
        self.assertEqual(zulip_calls[0]["agent_id"], "3602")

        # Test fallbacku 3602 -> 3101 na brana.sock při PermissionError pro kanál 11-vedeni
        attempted: list[str] = []

        def fake_brana(app, action, args, *, agent_id, sock_path):
            attempted.append(agent_id)
            if agent_id == "3602":
                raise RuntimeError("Agent 3602 nesmí psát do cizího kanálu '11-vedeni'.")
            return {"result": "success", "id": 123}

        res = self.mod.send_zulip_briefing("Test zpráva", brana_fn=fake_brana)
        self.assertTrue(res["ok"])
        self.assertEqual(attempted, ["3602", "3101"])
        self.assertEqual(res["delivered_agent_id"], "3101")

        # Při timeoutu se Nesmí zkoušet fallback 3101 ani zulip-direct (ochrana proti duplicitním zprávám)
        timeout_attempted: list[str] = []

        def fake_brana_timeout(app, action, args, *, agent_id, sock_path):
            timeout_attempted.append(agent_id)
            raise RuntimeError("Volání brana.sock zulip.send_message selhalo: timed out")

        with patch.object(self.mod.urllib.request, "urlopen") as mock_open:
            with self.assertRaises(RuntimeError):
                self.mod.send_zulip_briefing("Test zpráva", brana_fn=fake_brana_timeout)
            mock_open.assert_not_called()
        self.assertEqual(timeout_attempted, ["3602"])

    def test_send_telegram_card_invokes_positional_cli(self) -> None:
        card = self.mod.format_telegram_card(_sample_briefing_snapshot(healthy=True))
        with patch.object(self.mod.subprocess, "run") as mock_run:
            mock_run.return_value = argparse.Namespace(returncode=0, stdout="OK\n", stderr="")
            res = self.mod.send_telegram_card(card, telegram_bin="/usr/local/bin/polarita-telegram-posli")
        self.assertTrue(res["ok"])
        cmd = mock_run.call_args.args[0]
        self.assertEqual(cmd[0], "/usr/local/bin/polarita-telegram-posli")
        self.assertEqual(cmd[1], card["service"])
        self.assertEqual(cmd[2], "INFO")
        self.assertEqual(cmd[3], "TEST")
        self.assertLessEqual(len(cmd[4]), 380)


class TestWatchdogInfraB3(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.wd = _load_module("polarita_watchdog_b3_test", WATCHDOG_PATH)

    def _healthy_snapshot(self) -> dict:
        return {
            "load_1m": 1.2,
            "load_5m": 1.5,
            "load_15m": 1.3,
            "mem_total_mib": 8360.0,
            "mem_available_mib": 1450.0,
            "swap_total_mib": 6143.0,
            "swap_used_pct": 25.0,
            "sip_registered": 3,
            "sip_error": None,
            "http_probes": [
                {
                    "name": "akademie",
                    "url": "https://akademie.polarita.cz/login/index.php",
                    "status_code": 200,
                    "elapsed_s": 0.45,
                    "error": None,
                },
                {
                    "name": "firma",
                    "url": "https://firma.polarita.cz/",
                    "status_code": 302,
                    "elapsed_s": 0.31,
                    "error": None,
                },
            ],
        }

    def test_infra_health_ok(self) -> None:
        res = self.wd.check_infra_health(self._healthy_snapshot())
        self.assertEqual(res["check"], "infra_health")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["alerts"], [])

    def test_load_5m_hysteresis_and_resolved(self) -> None:
        state: dict = {"active_alerts": {}}

        # 1. load_5m = 11.2 (> 10.0) -> CRITICAL alert
        s1 = self._healthy_snapshot()
        s1["load_5m"] = 11.2
        r1 = self.wd.check_infra_health(s1, prev_active_alerts=state["active_alerts"])
        self.assertEqual([a["fingerprint"] for a in r1["alerts"]], ["infra-load-5m"])
        state, to_send1, resolved1 = self.wd.reconcile_alert_state(state, r1["alerts"], now_ts=1000.0, cooldown_minutes=30)
        self.assertEqual(len(to_send1), 1)
        self.assertEqual(resolved1, [])

        # 2. load_5m = 8.9 (mezi 8.0 a 10.0, alert byl aktivní) -> NEsmí spadnout do RESOLVED, cooldown brání spamu
        s2 = self._healthy_snapshot()
        s2["load_5m"] = 8.9
        r2 = self.wd.check_infra_health(s2, prev_active_alerts=state["active_alerts"])
        self.assertEqual([a["fingerprint"] for a in r2["alerts"]], ["infra-load-5m"])
        state, to_send2, resolved2 = self.wd.reconcile_alert_state(state, r2["alerts"], now_ts=1300.0, cooldown_minutes=30)
        self.assertEqual(to_send2, [])
        self.assertEqual(resolved2, [])

        # 3. load_5m = 7.4 (< 8.0) -> RESOLVED se zachovanou critical závažností
        s3 = self._healthy_snapshot()
        s3["load_5m"] = 7.4
        r3 = self.wd.check_infra_health(s3, prev_active_alerts=state["active_alerts"])
        self.assertEqual(r3["alerts"], [])
        state, to_send3, resolved3 = self.wd.reconcile_alert_state(state, r3["alerts"], now_ts=1600.0, cooldown_minutes=30)
        self.assertEqual(to_send3, [])
        self.assertEqual(len(resolved3), 1)
        self.assertEqual(resolved3[0]["fingerprint"], "infra-load-5m")
        self.assertEqual(resolved3[0]["severity"], "critical")

    def test_ram_swap_sip_and_http_alerts(self) -> None:
        bad = self._healthy_snapshot()
        bad["mem_available_mib"] = 320.0
        bad["swap_used_pct"] = 91.5
        bad["sip_registered"] = 2
        bad["http_probes"] = [
            {
                "name": "akademie",
                "url": "https://akademie.polarita.cz/login/index.php",
                "status_code": 0,
                "elapsed_s": 6.1,
                "error": "TimeoutError: timed out",
            },
            {
                "name": "firma",
                "url": "https://firma.polarita.cz/",
                "status_code": 502,
                "elapsed_s": 0.9,
                "error": "HTTP 502",
            },
        ]
        res = self.wd.check_infra_health(bad)
        self.assertEqual(res["status"], "alert")
        fps = {a["fingerprint"] for a in res["alerts"]}
        self.assertEqual(
            fps,
            {"infra-mem-low", "infra-swap-high", "infra-odorik-sip", "infra-http:akademie", "infra-http:firma"},
        )
        for alert in res["alerts"]:
            self.assertEqual(alert["severity"], "critical")

    def test_run_once_sends_zulip_and_deduplicated_telegram(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            creds_file = tmp_path / "brana-creds.json"
            creds_file.write_text(
                json.dumps(
                    {
                        "pg_ro_host": "127.0.0.1",
                        "pg_ro_password": "test",
                        "zulip_bots": {"3701": {"email": "b@polarita.test", "api_key": "k"}},
                    }
                ),
                encoding="utf-8",
            )
            state_file = tmp_path / "state.json"
            log_file = tmp_path / "watchdog.jsonl"

            parser = self.wd.build_parser()
            args = parser.parse_args(
                [
                    "--once",
                    "--creds-file",
                    str(creds_file),
                    "--spool-dir",
                    str(tmp_path / "no-spool"),
                    "--state-file",
                    str(state_file),
                    "--log-file",
                    str(log_file),
                    "--cooldown-minutes",
                    "30",
                ]
            )

            snap_bad = self._healthy_snapshot()
            snap_bad["load_5m"] = 12.5
            snap_bad["sip_registered"] = 1

            snap_ok = self._healthy_snapshot()
            snap_ok["load_5m"] = 5.0
            snap_ok["sip_registered"] = 3

            t0 = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)
            t1 = t0 + timedelta(minutes=5)
            t2 = t0 + timedelta(minutes=10)

            zulip_msgs: list[str] = []
            tg_calls: list[tuple[str, str, str, str]] = []

            def fake_zulip(creds, content, **kwargs):
                zulip_msgs.append(content)
                return {"bot_pid": "3701", "stream": "17-it-secops", "topic": "watchdog"}

            def fake_tg(service, status, kind, detail, **kwargs):
                self.assertNotIn("—", service)
                self.assertIsNotNone(TELEGRAM_SERVICE_REGEX.fullmatch(service))
                self.assertLessEqual(len(detail), 380)
                tg_calls.append((service, status, kind, detail))
                return {"service": service, "status": status, "kind": kind, "detail_len": len(detail)}

            with (
                patch.object(self.wd, "fetch_db_snapshots", return_value=([], [], [])),
                patch.object(self.wd, "send_zulip_message", side_effect=fake_zulip),
                patch.object(self.wd, "send_telegram_alert", side_effect=fake_tg),
            ):
                # Běh 1 (t0): nový kritický stav -> 1× Zulip + 1× Telegram PROBLEM
                with (
                    patch.object(self.wd, "utc_now", return_value=t0),
                    patch.object(self.wd, "collect_infra_snapshot", return_value=snap_bad),
                ):
                    rep1 = self.wd.run_once(args)
                self.assertEqual(rep1["status"], "alert")
                self.assertEqual(len(zulip_msgs), 1)
                self.assertEqual(len(tg_calls), 1)
                self.assertEqual(tg_calls[0][1:3], ("CRITICAL", "PROBLEM"))

                # Běh 2 (t0 + 5 min): stále problém v cooldownu -> 0 nových zpráv (žádný spam!)
                with (
                    patch.object(self.wd, "utc_now", return_value=t1),
                    patch.object(self.wd, "collect_infra_snapshot", return_value=snap_bad),
                ):
                    rep2 = self.wd.run_once(args)
                self.assertEqual(rep2["status"], "alert")
                self.assertEqual(len(zulip_msgs), 1)
                self.assertEqual(len(tg_calls), 1)

                # Běh 3 (t0 + 10 min): obnova -> 1× Zulip RESOLVED + 1× Telegram RECOVERY
                with (
                    patch.object(self.wd, "utc_now", return_value=t2),
                    patch.object(self.wd, "collect_infra_snapshot", return_value=snap_ok),
                ):
                    rep3 = self.wd.run_once(args)
                self.assertEqual(rep3["status"], "ok")
                self.assertEqual(len(zulip_msgs), 2)
                self.assertIn("[RESOLVED]", zulip_msgs[1])
                self.assertEqual(len(tg_calls), 2)
                self.assertEqual(tg_calls[1][1:3], ("OK", "RECOVERY"))

    def test_n27_pg_outage_returns_unknown_and_never_auto_resolves_open_incidents(self) -> None:
        """N27 (a): Výpadek PostgreSQL vrátí stav UNKNOWN („nelze vyhodnotit“) a neuzavře dříve otevřený incident."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            creds_file = tmp_path / "brana-creds.json"
            creds_file.write_text(
                json.dumps(
                    {
                        "pg_ro_host": "127.0.0.1",
                        "pg_ro_password": "test",
                        "zulip_bots": {"3701": {"email": "b@polarita.test", "api_key": "k"}},
                    }
                ),
                encoding="utf-8",
            )
            state_file = tmp_path / "state.json"
            log_file = tmp_path / "watchdog.jsonl"
            parser = self.wd.build_parser()
            args = parser.parse_args(
                [
                    "--once",
                    "--creds-file",
                    str(creds_file),
                    "--spool-dir",
                    str(tmp_path / "no-spool"),
                    "--state-file",
                    str(state_file),
                    "--log-file",
                    str(log_file),
                    "--cooldown-minutes",
                    "30",
                ]
            )

            t0 = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)
            t1 = t0 + timedelta(minutes=5)
            t2 = t0 + timedelta(minutes=10)
            stuck_row = [
                {
                    "kind": "heartbeat_run",
                    "run_id": "run-42",
                    "agent_pid": "3701",
                    "agent_name": "Ondřej Němec",
                    "status": "running",
                    "started_at": (t0 - timedelta(minutes=40)).isoformat(),
                }
            ]
            zulip_msgs: list[str] = []
            tg_calls: list[tuple[str, str, str, str]] = []

            def fake_zulip(_creds, content, **_kw):
                zulip_msgs.append(content)
                return {"ok": True}

            def fake_tg(service, status, kind, detail, **_kw):
                tg_calls.append((service, status, kind, detail))
                return {"ok": True}

            with (
                patch.object(self.wd, "send_zulip_message", side_effect=fake_zulip),
                patch.object(self.wd, "send_telegram_alert", side_effect=fake_tg),
                patch.object(self.wd, "collect_infra_snapshot", return_value=self._healthy_snapshot()),
            ):
                # Běh 1 (t0): Otevře se incident stuck-run:run-42
                with (
                    patch.object(self.wd, "utc_now", return_value=t0),
                    patch.object(self.wd, "fetch_db_snapshots", return_value=(stuck_row, [], [])),
                ):
                    rep1 = self.wd.run_once(args)
                self.assertEqual(rep1["status"], "alert")
                self.assertEqual([a["fingerprint"] for a in rep1["alerts_to_send"]], ["stuck-run:run-42"])

                # Běh 2 (t1): Výpadek PostgreSQL -> UNKNOWN („nelze vyhodnotit“), stuck-run:run-42 NESMÍ být RESOLVED!
                with (
                    patch.object(self.wd, "utc_now", return_value=t1),
                    patch.object(self.wd, "fetch_db_snapshots", side_effect=RuntimeError("PG connection refused")),
                ):
                    rep2 = self.wd.run_once(args)
                self.assertEqual(rep2["status"], "UNKNOWN")
                self.assertEqual(rep2["status_label"], "nelze vyhodnotit")
                self.assertEqual(rep2["checks"]["stuck_agents"]["status"], "UNKNOWN")
                self.assertEqual(rep2["checks"]["stuck_agents"]["status_label"], "nelze vyhodnotit")
                self.assertEqual(rep2["checks"]["finops_quota"]["status"], "UNKNOWN")
                self.assertEqual(rep2["resolved_alerts"], [])
                saved_after_outage = json.loads(state_file.read_text(encoding="utf-8"))
                self.assertIn("stuck-run:run-42", saved_after_outage["active_alerts"])
                self.assertEqual(saved_after_outage["active_alerts"]["stuck-run:run-42"]["evaluation_status"], "UNKNOWN")
                self.assertFalse(any("[RESOLVED]" in m for m in zulip_msgs))

                # Běh 3 (t2): PG se obnoví a běh run-42 je skutečně ukončen -> teprve teď se oba incidenty uzavřou
                with (
                    patch.object(self.wd, "utc_now", return_value=t2),
                    patch.object(self.wd, "fetch_db_snapshots", return_value=([], [], [])),
                ):
                    rep3 = self.wd.run_once(args)
                self.assertEqual(rep3["status"], "ok")
                resolved_fps = {r["fingerprint"] for r in rep3["resolved_alerts"]}
                self.assertEqual(resolved_fps, {"stuck-run:run-42", "watchdog-pg-error"})
                self.assertTrue(any("[RESOLVED]" in m and "stuck-run:run-42" in m for m in zulip_msgs))

    def test_n27_per_channel_delivery_tracks_zulip_and_telegram_independently(self) -> None:
        """N27 (b): Selhání Zulipu nesmí potlačit retry Zulipu ani při úspěchu Telegramu (a naopak)."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            creds_file = tmp_path / "brana-creds.json"
            creds_file.write_text(
                json.dumps(
                    {
                        "pg_ro_host": "127.0.0.1",
                        "pg_ro_password": "test",
                        "zulip_bots": {"3701": {"email": "b@polarita.test", "api_key": "k"}},
                    }
                ),
                encoding="utf-8",
            )
            state_file = tmp_path / "state.json"
            log_file = tmp_path / "watchdog.jsonl"
            parser = self.wd.build_parser()
            args = parser.parse_args(
                [
                    "--once",
                    "--creds-file",
                    str(creds_file),
                    "--spool-dir",
                    str(tmp_path / "no-spool"),
                    "--state-file",
                    str(state_file),
                    "--log-file",
                    str(log_file),
                    "--cooldown-minutes",
                    "30",
                ]
            )

            snap_bad = self._healthy_snapshot()
            snap_bad["load_5m"] = 13.0
            snap_ok = self._healthy_snapshot()
            snap_ok["load_5m"] = 4.0

            t0 = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
            t1 = t0 + timedelta(minutes=2)   # uvnitř 30min cooldownu!
            t2 = t0 + timedelta(minutes=5)   # stále uvnitř cooldownu pro oba
            t3 = t0 + timedelta(minutes=8)   # obnova — Telegram selže, Zulip projde
            t4 = t0 + timedelta(minutes=10)  # retry recovery — Telegram projde, Zulip se neopakuje

            zulip_sent: list[str] = []
            tg_sent: list[tuple[str, str]] = []
            fail_flags = {"zulip": True, "telegram": False}

            def fake_zulip(_creds, content, **_kw):
                if fail_flags["zulip"]:
                    raise RuntimeError("Zulip HTTP 503")
                zulip_sent.append(content)
                return {"ok": True}

            def fake_tg(_service, status, kind, _detail, **_kw):
                if fail_flags["telegram"]:
                    raise RuntimeError("Telegram timeout")
                tg_sent.append((status, kind))
                return {"ok": True}

            with (
                patch.object(self.wd, "fetch_db_snapshots", return_value=([], [], [])),
                patch.object(self.wd, "send_zulip_message", side_effect=fake_zulip),
                patch.object(self.wd, "send_telegram_alert", side_effect=fake_tg),
            ):
                # Běh 1 (t0): Zulip SELŽE, Telegram USPĚJE
                with (
                    patch.object(self.wd, "utc_now", return_value=t0),
                    patch.object(self.wd, "collect_infra_snapshot", return_value=snap_bad),
                ):
                    rep1 = self.wd.run_once(args)
                self.assertEqual(len(rep1["zulip_errors"]), 1)
                self.assertEqual(rep1["telegram_errors"], [])
                self.assertEqual(len(zulip_sent), 0)
                self.assertEqual(tg_sent, [("CRITICAL", "PROBLEM")])

                # Běh 2 (t0 + 2 min, uvnitř cooldownu): Zulip se zotavil -> MUSÍ retry, Telegram se NESMÍ duplikovat!
                fail_flags["zulip"] = False
                with (
                    patch.object(self.wd, "utc_now", return_value=t1),
                    patch.object(self.wd, "collect_infra_snapshot", return_value=snap_bad),
                ):
                    rep2 = self.wd.run_once(args)
                self.assertEqual(rep2["zulip_errors"], [])
                self.assertEqual(len(zulip_sent), 1)
                self.assertIn("infra-load-5m", zulip_sent[0])
                self.assertEqual(len(tg_sent), 1)  # Telegram stále v cooldownu -> 0 duplicit!

                # Běh 3 (t0 + 5 min): oba kanály jsou v cooldownu -> 0 nových zpráv
                with (
                    patch.object(self.wd, "utc_now", return_value=t2),
                    patch.object(self.wd, "collect_infra_snapshot", return_value=snap_bad),
                ):
                    self.wd.run_once(args)
                self.assertEqual(len(zulip_sent), 1)
                self.assertEqual(len(tg_sent), 1)

                # Běh 4 (t0 + 8 min): obnova, Telegram SELŽE, Zulip USPĚJE
                fail_flags["telegram"] = True
                with (
                    patch.object(self.wd, "utc_now", return_value=t3),
                    patch.object(self.wd, "collect_infra_snapshot", return_value=snap_ok),
                ):
                    rep4 = self.wd.run_once(args)
                self.assertEqual(len(zulip_sent), 2)
                self.assertIn("[RESOLVED]", zulip_sent[1])
                self.assertEqual(len(rep4["telegram_errors"]), 1)
                self.assertEqual(len(tg_sent), 1)

                # Běh 5 (t0 + 10 min): Telegram se zotavil -> doručí čekající RECOVERY bez opakování Zulipu!
                fail_flags["telegram"] = False
                with (
                    patch.object(self.wd, "utc_now", return_value=t4),
                    patch.object(self.wd, "collect_infra_snapshot", return_value=snap_ok),
                ):
                    rep5 = self.wd.run_once(args)
                self.assertEqual(rep5["telegram_errors"], [])
                self.assertEqual(len(zulip_sent), 2)  # Zulip už dostal RESOLVED -> nespamuje!
                self.assertEqual(tg_sent, [("CRITICAL", "PROBLEM"), ("OK", "RECOVERY")])

    def test_x10_truncated_batch_marks_only_actually_delivered_ids_and_delivers_overflow_next_pass(self) -> None:
        """X10: Dávka překračující 380 znaků (Telegram) i 4 000 znaků (Zulip) potvrdí jen skutečně doručená ID."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            creds_file = tmp_path / "brana-creds.json"
            creds_file.write_text(
                json.dumps(
                    {
                        "pg_ro_host": "127.0.0.1",
                        "pg_ro_password": "test",
                        "zulip_bots": {"3701": {"email": "b@polarita.test", "api_key": "k"}},
                    }
                ),
                encoding="utf-8",
            )
            state_file = tmp_path / "state.json"
            log_file = tmp_path / "watchdog.jsonl"
            parser = self.wd.build_parser()
            args = parser.parse_args(
                [
                    "--once",
                    "--creds-file",
                    str(creds_file),
                    "--spool-dir",
                    str(tmp_path / "no-spool"),
                    "--state-file",
                    str(state_file),
                    "--log-file",
                    str(log_file),
                    "--cooldown-minutes",
                    "30",
                    "--skip-infra",
                ]
            )

            # 45 kritických alertů (každý ~120 znaků -> celkem > 5 400 znaků > 4 000 Zulip i > 380 Telegram!)
            t0 = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
            many_alerts = [
                {
                    "fingerprint": f"overflow-crit-{i:02d}",
                    "check": "stuck_agents",
                    "severity": "critical",
                    "summary": f"Kritický stav úlohy {i:02d} — překročen limit běhu démona v produkční zóně polarita-hq ({'X' * 50})",
                    "details": {"idx": i},
                }
                for i in range(1, 46)
            ]
            all_fps = [a["fingerprint"] for a in many_alerts]

            zulip_payloads: list[str] = []
            tg_payloads: list[str] = []

            def fake_zulip(_creds, content, **_kw):
                self.assertLessEqual(len(content), self.wd.ZULIP_MESSAGE_MAX_LEN)
                zulip_payloads.append(content)
                return {"ok": True}

            def fake_tg(_service, _status, _kind, detail, **_kw):
                self.assertLessEqual(len(detail), self.wd.TELEGRAM_DETAIL_MAX_LEN)
                tg_payloads.append(detail)
                return {"ok": True}

            stuck_res = {"check": "stuck_agents", "status": "alert", "alerts": many_alerts}
            finops_res = {"check": "finops_quota", "status": "ok", "alerts": []}

            with (
                patch.object(self.wd, "fetch_db_snapshots", return_value=([], [], [])),
                patch.object(self.wd, "check_stuck_agents", return_value=stuck_res),
                patch.object(self.wd, "check_finops_quota", return_value=finops_res),
                patch.object(self.wd, "send_zulip_message", side_effect=fake_zulip),
                patch.object(self.wd, "send_telegram_alert", side_effect=fake_tg),
            ):
                # Běh 1 (t0): Oba kanály musí ořezat dávku a označit jako doručená POUZE ID reálně přítomná v payloadu!
                with patch.object(self.wd, "utc_now", return_value=t0):
                    rep1 = self.wd.run_once(args)

                z_sent_1 = rep1["channel_delivery"]["zulip"]["alerts_sent"]
                z_def_1 = rep1["channel_delivery"]["zulip"]["alerts_deferred"]
                t_sent_1 = rep1["channel_delivery"]["telegram"]["alerts_sent"]
                t_def_1 = rep1["channel_delivery"]["telegram"]["alerts_deferred"]

                self.assertGreater(len(z_sent_1), 0)
                self.assertGreater(len(z_def_1), 0)
                self.assertGreater(len(t_sent_1), 0)
                self.assertGreater(len(t_def_1), 0)

                # Porovnání skutečně doručených ID v textu s potvrzenými ID (X10 přejímka)
                actually_in_zulip_1 = [fp for fp in all_fps if fp in zulip_payloads[0]]
                actually_in_tg_1 = [fp for fp in all_fps if fp in tg_payloads[0]]
                self.assertEqual(actually_in_zulip_1, z_sent_1)
                self.assertEqual(actually_in_tg_1, t_sent_1)

                # Ve stavovém souboru mají last_sent_ts POUZE doručená ID; přeteklá ID mají last_sent_ts == None!
                saved1 = json.loads(state_file.read_text(encoding="utf-8"))
                for fp in all_fps:
                    ch = saved1["active_alerts"][fp]["channels"]
                    if fp in z_sent_1:
                        self.assertIsNotNone(ch["zulip"]["last_sent_ts"])
                    else:
                        self.assertIsNone(ch["zulip"]["last_sent_ts"])
                    if fp in t_sent_1:
                        self.assertIsNotNone(ch["telegram"]["last_sent_ts"])
                    else:
                        self.assertIsNone(ch["telegram"]["last_sent_ts"])

                # Další průchody (uvnitř 30min cooldownu): všechny přeteklé alerty se postupně doručí bez duplicit!
                seen_zulip: list[str] = list(z_sent_1)
                seen_tg: list[str] = list(t_sent_1)
                for step in range(1, 30):
                    t_next = t0 + timedelta(seconds=step * 30)
                    with patch.object(self.wd, "utc_now", return_value=t_next):
                        rep_n = self.wd.run_once(args)
                    z_chunk = rep_n["channel_delivery"]["zulip"]["alerts_sent"]
                    t_chunk = rep_n["channel_delivery"]["telegram"]["alerts_sent"]
                    if z_chunk:
                        self.assertEqual([fp for fp in all_fps if fp in zulip_payloads[-1]], z_chunk)
                        seen_zulip.extend(z_chunk)
                    if t_chunk:
                        self.assertEqual([fp for fp in all_fps if fp in tg_payloads[-1]], t_chunk)
                        seen_tg.extend(t_chunk)
                    if not z_chunk and not t_chunk:
                        break

                # Každý ze 45 alertů byl doručen právě JEDNOU na Zulip i právě JEDNOU na Telegram!
                self.assertEqual(sorted(seen_zulip), sorted(all_fps))
                self.assertEqual(len(seen_zulip), len(all_fps))
                self.assertEqual(sorted(seen_tg), sorted(all_fps))
                self.assertEqual(len(seen_tg), len(all_fps))


class TestBranaZulipRbac3602(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.brana = _load_module("polarita_agent_brana_test", ROOT / "nasazeni" / "produkce" / "polarita-agent-brana.py")

    def test_3602_has_write_only_exception_for_11_vedeni(self) -> None:
        bots = {
            pid: {"email": f"ai-{pid}-bot@polarita.test", "api_key": f"key-{pid}"}
            for pid in ("3101", "3601", "3602", "3701")
        }
        engine = self.brana.BranaEngine({"zulip_bots": bots, "tailnet_host": "localhost"})

        # 3602 smí poslat denní briefing do #11-vedeni (timeout >= 45s)
        with patch.object(self.brana, "http_json", return_value={"result": "success", "id": 77}) as mock_http:
            res = engine.handle_zulip(
                "send_message",
                {"stream": "11-vedeni", "topic": "denni-prehled", "content": "Ranní přehled"},
                "3602",
                "16",
            )
        self.assertEqual(res["stream"], "11-vedeni")
        self.assertEqual(mock_http.call_args.kwargs["timeout"], 45)

        # 3602 NESMÍ číst zprávy z #11-vedeni ani si kanál vypsat v list_streams
        with self.assertRaises(PermissionError):
            engine.handle_zulip("get_messages", {"stream": "11-vedeni"}, "3602", "16")
        with patch.object(
            self.brana,
            "http_json",
            return_value={
                "subscriptions": [
                    {"name": "11-vedeni", "stream_id": 11},
                    {"name": "16-finance-a-kancelar", "stream_id": 16},
                ]
            },
        ) as mock_list:
            visible = engine.handle_zulip("list_streams", {}, "3602", "16")
        self.assertEqual([s["name"] for s in visible], ["16-finance-a-kancelar"])
        self.assertEqual(mock_list.call_args.kwargs["timeout"], 45)

        with patch.object(self.brana, "http_json", return_value={"messages": []}) as mock_get:
            engine.handle_zulip("get_messages", {"stream": "16-finance-a-kancelar"}, "3602", "16")
        self.assertEqual(mock_get.call_args.kwargs["timeout"], 45)

        # Chybějící bot pro pid nesmí tiše použít účet 3101 (fail-closed)
        engine_no_3602 = self.brana.BranaEngine(
            {"zulip_bots": {"3101": bots["3101"]}, "tailnet_host": "localhost"}
        )
        with self.assertRaises(PermissionError):
            engine_no_3602.handle_zulip(
                "send_message",
                {"stream": "16-finance-a-kancelar", "topic": "test", "content": "ahoj"},
                "3602",
                "16",
            )

        # Jiní agenti mimo kancelář 11 (3601, 3701) NESMÍ do #11-vedeni ani psát
        for other_pid, other_office in (("3601", "16"), ("3701", "17")):
            with self.assertRaises(PermissionError):
                engine.handle_zulip(
                    "send_message",
                    {"stream": "11-vedeni", "topic": "pokus", "content": "Neoprávněný zápis"},
                    other_pid,
                    other_office,
                )


class TestWatchdogFinopsIncidentSeverity(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.wd = _load_module("polarita_watchdog_finops_test", WATCHDOG_PATH)

    def test_soft_incident_is_warning_with_agent_name_and_hard_is_critical(self) -> None:
        agents = [
            {
                "agent_id": "b00dec5e-2a68-4978-b433-03715689c907",
                "pid": "3703",
                "name": "Michal Vlček (ai 3703)",
                "budget_monthly_cents": 1500,
                "spent_monthly_cents": 1312.4,
            }
        ]
        incidents = [
            {
                "id": "inc-soft-1",
                "scope_type": "agent",
                "scope_id": "b00dec5e-2a68-4978-b433-03715689c907",
                "agent_pid": "3703",
                "agent_name": "Michal Vlček (ai 3703)",
                "threshold_type": "soft",
                "amount_observed": 1312.4,
                "amount_limit": 1500,
                "resolved_at": None,
            },
            {
                "id": "inc-hard-2",
                "scope_type": "agent",
                "scope_id": "b00dec5e-2a68-4978-b433-03715689c907",
                "threshold_type": "hard",
                "resolved_at": None,
            },
            {
                "id": "inc-unknown-3",
                "scope_type": "agent",
                "scope_id": "b00dec5e-2a68-4978-b433-03715689c907",
                "threshold_type": "open",
                "resolved_at": None,
            },
        ]
        res = self.wd.check_finops_quota(agents, incidents)
        by_fp = {a["fingerprint"]: a for a in res["alerts"]}
        self.assertEqual(by_fp["finops-incident:inc-soft-1"]["severity"], "warning")
        self.assertIn("Michal Vlček (ai 3703)", by_fp["finops-incident:inc-soft-1"]["summary"])
        self.assertIn("$13.12/$15.00", by_fp["finops-incident:inc-soft-1"]["summary"])
        self.assertEqual(by_fp["finops-incident:inc-hard-2"]["severity"], "critical")
        self.assertIn("Michal Vlček (ai 3703)", by_fp["finops-incident:inc-hard-2"]["summary"])
        self.assertEqual(by_fp["finops-incident:inc-unknown-3"]["severity"], "critical")

        # Soft warning nesmí spustit Telegram CRITICAL frontu, hard critical musí
        queues = self.wd.select_channel_pending_notifications({}, res["alerts"], now_ts=1000.0, cooldown_minutes=30)
        tg_fps = {a["fingerprint"] for a in queues["telegram"]["alerts"]}
        self.assertNotIn("finops-incident:inc-soft-1", tg_fps)
        self.assertIn("finops-incident:inc-hard-2", tg_fps)
        self.assertIn("finops-incident:inc-unknown-3", tg_fps)

    def test_transcription_queue_recognizes_fect3d_json_and_skips_quarantine(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spool = root / "voice-spool"
            transcripts = root / "voice-transcripts"
            quarantine = spool / ".quarantine"
            spool.mkdir(parents=True)
            transcripts.mkdir(parents=True)
            quarantine.mkdir(parents=True)

            old_ts = 1000.0
            now_ts = old_ts + 3600.0

            # Přepsaný hovor se stereo stopami (-in / -out / base) nesmí vyvolat falešný warning
            for name in ("call-1.wav", "call-1-in.wav", "call-1-out.wav", "call-2.in.wav"):
                f = spool / name
                f.write_bytes(b"RIFF")
                os.utime(f, (old_ts, old_ts))
            (transcripts / "call-1.fect3d.json").write_text("{}", encoding="utf-8")
            (transcripts / "call-2.fect3d.json").write_text("{}", encoding="utf-8")

            # Soubor v .quarantine/ musí být ignorován
            qf = quarantine / "broken.wav"
            qf.write_bytes(b"RIFF")
            os.utime(qf, (old_ts, old_ts))

            res_ok = self.wd.check_transcription_queue(spool, max_age_minutes=15, now_ts=now_ts, transcripts_dir=transcripts)
            self.assertEqual(res_ok["status"], "ok")
            self.assertEqual(res_ok["alerts"], [])

            # Skutečně nepřepsaný starý hovor mimo .quarantine musí vyvolat alert
            untranscribed = spool / "call-3-missing.wav"
            untranscribed.write_bytes(b"RIFF")
            os.utime(untranscribed, (old_ts, old_ts))
            res_alert = self.wd.check_transcription_queue(spool, max_age_minutes=15, now_ts=now_ts, transcripts_dir=transcripts)
            self.assertEqual(res_alert["status"], "alert")
            self.assertEqual([a["fingerprint"] for a in res_alert["alerts"]], ["transcription-stale:call-3-missing.wav"])


if __name__ == "__main__":
    unittest.main()
