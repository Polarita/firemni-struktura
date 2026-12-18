#!/usr/bin/env python3
"""Regresní testy pro opravy zálohování, off-site koordinace a dohledu Checkmk / portálu (bod 3)."""

from __future__ import annotations

import datetime as dt
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

ROOT = Path(__file__).resolve().parents[1]
DOHLED_DIR = ROOT / "nasazeni" / "test" / "dohled"
ZALOHY_DIR = ROOT / "nasazeni" / "test" / "zalohy"
OBJEKTY_DIR = ROOT / "nasazeni" / "test" / "objekty"
PRODUKCE_DIR = ROOT / "nasazeni" / "produkce"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul {name} z {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _ensure_optional_boto_stubs() -> None:
    if "boto3" not in sys.modules and importlib.util.find_spec("boto3") is None:
        sys.modules["boto3"] = types.ModuleType("boto3")
    if "botocore" not in sys.modules and importlib.util.find_spec("botocore") is None:
        botocore_mod = types.ModuleType("botocore")
        config_mod = types.ModuleType("botocore.config")
        exceptions_mod = types.ModuleType("botocore.exceptions")
        setattr(config_mod, "Config", type("Config", (), {}))
        setattr(exceptions_mod, "ClientError", type("ClientError", (Exception,), {}))
        sys.modules["botocore"] = botocore_mod
        sys.modules["botocore.config"] = config_mod
        sys.modules["botocore.exceptions"] = exceptions_mod


if str(ZALOHY_DIR) not in sys.path:
    sys.path.insert(0, str(ZALOHY_DIR))
_ensure_optional_boto_stubs()

sbirej_mod = _load_module("polarita_sbirej_bod3", DOHLED_DIR / "sbirej.py")
livestatus_mod = _load_module("polarita_livestatus_bod3", DOHLED_DIR / "livestatus.py")
odesli_mod = _load_module("polarita_odesli_bod3", DOHLED_DIR / "odesli_stav.py")
sber_mod = _load_module("polarita_sber_bod3", ZALOHY_DIR / "sber.py")
provoz_mod = _load_module("polarita_provoz_bod3", OBJEKTY_DIR / "provoz.py")
offsite_mod = _load_module("polarita_offsite_bod3", PRODUKCE_DIR / "offsite-restic-sync.py")
profil_mod = _load_module("polarita_profil_bod3", PRODUKCE_DIR / "polarita-muj-profil.py")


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
    "is_partner": False,
    "is_executive": True,
    "has_webauthn": True,
}


class TestSbirejTimeoutAndProbes(unittest.TestCase):
    def test_timeout_returns_unknown_instead_of_critical(self) -> None:
        def raise_timeout():
            raise subprocess.TimeoutExpired(cmd="incus", timeout=10)

        name, res = sbirej_mod.measure(("Paperclip", raise_timeout))
        self.assertEqual(name, "Paperclip")
        self.assertEqual(res[0], 3)
        self.assertIn("timeout", res[2].lower())

        name_mx, res_mx = sbirej_mod.measure(("MX fronta", lambda: (_ for _ in ()).throw(TimeoutError())))
        self.assertEqual(name_mx, "MX fronta")
        self.assertEqual(res_mx[0], 3)
        self.assertIn("neznámý", res_mx[2].lower())

    def test_real_failure_returns_critical(self) -> None:
        def fail_probe():
            raise subprocess.CalledProcessError(1, ["curl"])

        _, res = sbirej_mod.measure(("Garage", fail_probe))
        self.assertEqual(res[0], 2)
        self.assertIn("neuspěla", res[2])

    def test_paperclip_prefers_curl_and_rejects_empty_or_invalid_http200(self) -> None:
        with patch.object(
            sbirej_mod,
            "inside",
            return_value='{"status":"ok","deploymentMode":"authenticated"}',
        ) as mock_inside:
            res = sbirej_mod.paperclip()
            self.assertEqual(res[0], 0)
            self.assertIn("curl", mock_inside.call_args[0])

        with patch.object(sbirej_mod, "inside", return_value=""):
            _, res_empty = sbirej_mod.measure(("Paperclip", sbirej_mod.paperclip))
            self.assertEqual(res_empty[0], 2)

        with patch.object(sbirej_mod, "inside", return_value='{"status":"ok","deploymentMode":"local_trusted"}'):
            res_bad_mode = sbirej_mod.paperclip()
            self.assertEqual(res_bad_mode[0], 2)

    def test_curl_28_fallback_124_and_urlerror_timeout_return_unknown_not_critical(self) -> None:
        with patch.object(sbirej_mod, "inside", side_effect=subprocess.CalledProcessError(28, ["curl"])):
            _, res_pc = sbirej_mod.measure(("Paperclip", sbirej_mod.paperclip))
            self.assertEqual(res_pc[0], 3)
            _, res_ga = sbirej_mod.measure(("Garage", sbirej_mod.garage))
            self.assertEqual(res_ga[0], 3)

        with patch.object(
            sbirej_mod,
            "inside",
            side_effect=[subprocess.CalledProcessError(127, ["curl"]), subprocess.CalledProcessError(124, ["python3"])],
        ):
            _, res_fb = sbirej_mod.measure(("Paperclip", sbirej_mod.paperclip))
            self.assertEqual(res_fb[0], 3)

        with patch.object(sbirej_mod, "app_status", side_effect=URLError(TimeoutError("timed out"))):
            _, res_url_to = sbirej_mod.measure(("Zulip", sbirej_mod.zulip))
            self.assertEqual(res_url_to[0], 3)

        with patch.object(sbirej_mod, "app_status", side_effect=URLError(ConnectionRefusedError("refused"))):
            _, res_url_err = sbirej_mod.measure(("Zulip", sbirej_mod.zulip))
            self.assertEqual(res_url_err[0], 2)

    def test_offsite_wal_rpo_uses_pipe_separator_for_multiple_metrics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            doc = Path(tmp) / "wal.json"
            doc.write_text(
                json.dumps(
                    {
                        "ok": True,
                        "vzdaleny_wal_overen": True,
                        "offsite_wal_lag_s": 12.5,
                        "cas_utc": "2026-12-18T12:00:00Z",
                        "flush_utc": "2026-12-18T11:59:00Z",
                    }
                ),
                encoding="utf-8",
            )
            now = dt.datetime(2026, 12, 18, 12, 0, 30, tzinfo=dt.timezone.utc).timestamp()
            st, metrics, _ = sbirej_mod.offsite_wal_rpo(path=doc, now_ts=now)
            self.assertEqual(st, 0)
            self.assertIn("|wal_age=", metrics)
            self.assertIn("|rpo_age=", metrics)
            self.assertNotIn(" ", metrics)

    def test_build_stav_record_preserves_last_success(self) -> None:
        prev = {
            "cas": 1000,
            "sluzby": {"Paperclip": [0, "-", "OK"], "Garage": [0, "-", "OK"]},
            "posledni_uspech": {"Paperclip": 1000, "Garage": 950},
        }
        cur = {
            "Paperclip": (3, "-", "Překročen čas měření (timeout)"),
            "Garage": (0, "-", "Cluster je v provozu"),
        }
        rec = sbirej_mod.build_stav_record(cur, previous_record=prev, now_ts=1200)
        self.assertEqual(rec["cas"], 1200)
        self.assertEqual(rec["posledni_uspech"]["Paperclip"], 1000)
        self.assertEqual(rec["posledni_uspech"]["Garage"], 1200)


class TestBackupStageCleanupAndCoordination(unittest.TestCase):
    def test_cleanup_stale_stages_removes_only_sber_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stale1 = root / "sber-abc123"
            stale2 = root / "sber-def456"
            keep_repo = root / "restic-test"
            keep_dir = root / "s1-eshop-20261209"
            keep_file = root / "sber-file.txt"
            stale1.mkdir()
            (stale1 / "cluster.sql.gz").write_bytes(b"partial")
            stale2.mkdir()
            keep_repo.mkdir()
            (keep_repo / "config").write_text("keep", encoding="utf-8")
            keep_dir.mkdir()
            keep_file.write_text("keep", encoding="utf-8")
            os.symlink(keep_dir, root / "sber-link")

            removed = sber_mod.cleanup_stale_stages(root)
            self.assertEqual(sorted(removed), ["sber-abc123", "sber-def456"])
            self.assertFalse(stale1.exists())
            self.assertFalse(stale2.exists())
            self.assertTrue((keep_repo / "config").is_file())
            self.assertTrue(keep_dir.is_dir())
            self.assertTrue(keep_file.is_file())
            self.assertTrue((root / "sber-link").is_symlink())

    def test_offsite_waits_for_exclusive_sber_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / ".sber"
            events: list[str] = []
            holder = lock_path.open("a")
            fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
            events.append("ex_acquired")

            def worker() -> None:
                with offsite_mod.coordinate_with_sber(lock_path):
                    events.append("sh_acquired")

            t = threading.Thread(target=worker)
            t.start()
            t.join(timeout=0.15)
            self.assertTrue(t.is_alive(), "coordinate_with_sber nesmí pokračovat, dokud běží sber.py")
            self.assertEqual(events, ["ex_acquired"])

            fcntl.flock(holder.fileno(), fcntl.LOCK_UN)
            holder.close()
            t.join(timeout=2.0)
            self.assertFalse(t.is_alive())
            self.assertEqual(events, ["ex_acquired", "sh_acquired"])

    def test_offsite_rejects_stale_remote_snapshot(self) -> None:
        now = dt.datetime(2026, 12, 18, 13, 0, tzinfo=dt.timezone.utc)
        stale_time = (now - dt.timedelta(hours=40)).isoformat()
        res = offsite_mod.verify_offsite_sync_state(
            remote_snapshots=[{"id": "aaa11111", "original": "bbb22222", "time": stale_time}],
            local_snapshots=[{"id": "bbb22222", "time": stale_time}],
            now_utc=now,
            max_age_hours=36.0,
            snapshot_files=[
                {"type": "file", "path": "/muj-profil/state.db", "size": 100},
                {"type": "file", "path": "/muj-profil/audit.jsonl", "size": 50},
            ],
        )
        self.assertFalse(res["ok"])
        self.assertIn("REMOTE_SNAPSHOT_STALE", [e["code"] for e in res["errors"]])

    def test_provoz_revoke_best_effort_ignores_403_but_raises_500(self) -> None:
        import io

        def raise_403(*_args, **_kwargs):
            raise HTTPError("https://10.239.33.10:8200/v1/auth/token/revoke-self", 403, "Forbidden", None, io.BytesIO(b""))

        def raise_500(*_args, **_kwargs):
            raise HTTPError("https://10.239.33.10:8200/v1/auth/token/revoke-self", 500, "Server Error", None, io.BytesIO(b""))

        with patch.object(provoz_mod.p, "request", side_effect=raise_403):
            provoz_mod._revoke_best_effort("dummy-token")

        with patch.object(provoz_mod.p, "request", side_effect=raise_500):
            with self.assertRaises(HTTPError) as ctx:
                provoz_mod._revoke_best_effort("dummy-token")
            self.assertEqual(ctx.exception.code, 500)

        with (
            patch.object(provoz_mod.ssl, "create_default_context", return_value=None),
            patch.object(provoz_mod.p, "HTTPSHandler", return_value=provoz_mod.p.ProxyHandler({})),
            patch.object(provoz_mod.p, "recover", return_value="role"),
            patch.object(provoz_mod.p, "login", return_value="tok"),
            patch.object(provoz_mod.p, "request", side_effect=raise_403),
        ):
            with provoz_mod.manager() as tok:
                self.assertEqual(tok, "tok")


class TestLivestatusAndPortalFreshness(unittest.TestCase):
    def test_livestatus_reads_checkmk_and_polarita_with_detail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sock_path = os.path.join(tmp, "live")
            rows = [
                ["Check_MK", 2, 1, 1797598000, 0, 0.0, "CRITICAL - checkmk timeout 60s"],
                ["Polarita Paperclip", 0, 1, 1797598000, 0, 0.0, "OK - Orchestrátor přijímá"],
                ["Other Service", 0, 1, 1797598000, 0, 0.0, "ignored"],
            ]
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(sock_path)
            srv.listen(1)

            def serve_once() -> None:
                conn, _ = srv.accept()
                with conn:
                    conn.recv(4096)
                    conn.sendall(json.dumps(rows).encode("utf-8"))

            th = threading.Thread(target=serve_once)
            th.start()
            try:
                out = livestatus_mod.query_services(sock_path)
            finally:
                th.join(timeout=2.0)
                srv.close()

            self.assertIn("Check_MK", out)
            self.assertIn("Polarita Paperclip", out)
            self.assertNotIn("Other Service", out)
            self.assertEqual(out["Check_MK"]["stav"], 2)
            self.assertIn("timeout", out["Check_MK"]["detail"])
            self.assertEqual(out["Polarita Paperclip"]["detail"], "OK - Orchestrátor přijímá")

    def test_odesli_stav_pushes_error_meta_when_livestatus_fails(self) -> None:
        calls: list[tuple[list[str], bytes | None]] = []

        def fake_run(cmd, **kwargs):
            calls.append((cmd, kwargs.get("input")))
            if "livestatus.py" in " ".join(cmd):
                return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"timeout")
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

        payload = odesli_mod.dispatch_status(runner=fake_run, now_ts=1797600000)
        self.assertFalse(payload["_meta"]["livestatus_ok"])
        self.assertEqual(payload["_meta"]["zapsano"], 1797600000)
        self.assertEqual(len(calls), 3)
        wd_in = json.loads(calls[1][1].decode("utf-8"))
        self.assertEqual(wd_in, {"polarita-hq": 1797600000, "checkmk": 0})
        portal_in = json.loads(calls[2][1].decode("utf-8"))
        self.assertFalse(portal_in["_meta"]["livestatus_ok"])

    def test_portal_marks_stale_or_failed_checkmk_as_unknown_never_green(self) -> None:
        now = 1797600000.0
        fresh_samples = {
            "_meta": {"zapsano": int(now) - 10, "livestatus_ok": True, "chyba": None},
            "Check_MK": {"stav": 0, "cas": int(now) - 10, "detail": "OK"},
            "Polarita Paperclip": {"stav": 0, "cas": int(now) - 10, "zmeny_pct": 0.0, "detail": "OK"},
        }
        ev_fresh = profil_mod.evaluate_checkmk_samples(fresh_samples, now_ts=now)
        self.assertFalse(ev_fresh["is_stale"])
        self.assertEqual(ev_fresh["cnt_ok"], 1)
        self.assertEqual(ev_fresh["total"], 1)

        stale_samples = {
            "_meta": {"zapsano": int(now) - 500, "livestatus_ok": True, "chyba": None},
            "Check_MK": {"stav": 0, "cas": int(now) - 500, "detail": "OK"},
            "Polarita Paperclip": {"stav": 0, "cas": int(now) - 500, "zmeny_pct": 0.0, "detail": "OK"},
        }
        ev_stale = profil_mod.evaluate_checkmk_samples(stale_samples, now_ts=now)
        self.assertTrue(ev_stale["is_stale"])
        self.assertEqual(ev_stale["cnt_ok"], 0)
        self.assertEqual(ev_stale["cnt_unknown"], 1)
        html_stale = profil_mod.render_dohled_page(EXEC_PROFILE, raw_samples=stale_samples, now_ts=now)
        self.assertIn("role='alert'", html_stale)
        self.assertIn("Zastaralé / neznámý", html_stale)
        self.assertNotIn("badge' style='background:#dcfce7", html_stale)

        broken_core = {
            "_meta": {"zapsano": int(now) - 5, "livestatus_ok": True, "chyba": None},
            "Check_MK": {"stav": 2, "cas": int(now) - 5, "detail": "CRITICAL - Timed out after 60s"},
            "Polarita Paperclip": {"stav": 0, "cas": int(now) - 5, "zmeny_pct": 0.0, "detail": "OK"},
        }
        ev_core = profil_mod.evaluate_checkmk_samples(broken_core, now_ts=now)
        self.assertTrue(ev_core["is_stale"])
        self.assertEqual(ev_core["cnt_ok"], 0)
        self.assertEqual(ev_core["cnt_unknown"], 1)
        html_core = profil_mod.render_dohled_page(EXEC_PROFILE, raw_samples=broken_core, now_ts=now)
        self.assertIn("Hlavní aktivní kontrola Check_MK není v pořádku", html_core)
        self.assertIn("Zastaralé / neznámý", html_core)
        self.assertNotIn("background:#dcfce7", html_core)

        for label, bad_payload in (
            ("missing_meta", {"Check_MK": {"stav": 0, "cas": int(now) - 5}, "Polarita Paperclip": {"stav": 0, "cas": int(now) - 5}}),
            ("missing_core", {"_meta": {"zapsano": int(now) - 5, "livestatus_ok": True}, "Polarita Paperclip": {"stav": 0, "cas": int(now) - 5}}),
            ("null_zapsano", {"_meta": {"zapsano": None, "livestatus_ok": True}, "Check_MK": {"stav": 0, "cas": int(now) - 5}, "Polarita Paperclip": {"stav": 0, "cas": int(now) - 5}}),
            ("null_core_cas", {"_meta": {"zapsano": int(now) - 5, "livestatus_ok": True}, "Check_MK": {"stav": 0, "cas": None}, "Polarita Paperclip": {"stav": 0, "cas": int(now) - 5}}),
        ):
            ev_bad = profil_mod.evaluate_checkmk_samples(bad_payload, now_ts=now)
            self.assertTrue(ev_bad["is_stale"], msg=label)
            self.assertEqual(ev_bad["cnt_ok"], 0, msg=label)
            self.assertEqual(ev_bad["cnt_unknown"], 1, msg=label)

        with patch.dict(
            profil_mod.METRICS_CACHE,
            {"ts": time.time() - 500, "data": {"chk_ok": 10, "chk_total": 10, "chk_unknown": 0, "chk_stale": False, "chk_error": None}},
        ):
            stale_metrics = profil_mod.get_executive_metrics()
            self.assertTrue(stale_metrics["chk_stale"])
            self.assertEqual(stale_metrics["chk_ok"], 0)
            self.assertEqual(stale_metrics["chk_unknown"], 10)

        html_err = profil_mod.render_dohled_page(EXEC_PROFILE, raw_samples={}, read_error="TimeoutExpired", now_ts=now)
        self.assertIn("TimeoutExpired", html_err)
        self.assertIn("role='alert'", html_err)


if __name__ == "__main__":
    unittest.main()
