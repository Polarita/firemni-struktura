#!/usr/bin/env python3
"""Regresní a adversariální testy pro optimalizaci sber.py a 3pilířový modul hlášení chyb (chybnik)."""

from __future__ import annotations

import base64
import hashlib
from http.server import ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
ZALOHY_DIR = ROOT / "nasazeni" / "test" / "zalohy"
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
if str(PRODUKCE_DIR) not in sys.path:
    sys.path.insert(0, str(PRODUKCE_DIR))
_ensure_optional_boto_stubs()

sber_mod = _load_module("polarita_sber_opt_test", ZALOHY_DIR / "sber.py")
chybnik_mod = _load_module("chybnik", PRODUKCE_DIR / "chybnik.py")
profil_mod = _load_module("polarita_profil_chybnik_test", PRODUKCE_DIR / "polarita-muj-profil.py")

TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00"
    b"\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82"
)


class TestSberOptimization(unittest.TestCase):
    def test_paperclip_ignore_skips_only_nonessential_cache_and_keeps_critical(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "src"
            root = base / "backup_root"
            dst = root / "paperclip" / "data"
            root.mkdir()

            # Nepodstatné složky, které musí být vyloučeny
            excluded_files = [
                src / ".codex" / "log" / "run.log",
                src / ".gemini" / "tmp" / "session-1.json",
                src / ".gemini" / "history" / "hist.jsonl",
                src / "instances" / "default" / "data" / "run-logs" / "c1" / "r1.ndjson",
                src / "instances" / "default" / "data" / "workspace-operation-logs" / "c1" / "op.ndjson",
                src / "instances" / "default" / "isolated-workspaces" / "c1" / "w1" / "tmp.txt",
                src / "instances" / "default" / "isolated-workspace-attempts" / "c1" / "a1" / "tmp.txt",
                src / "instances" / "default" / "locks" / "l1.lock",
                src / "instances" / "default" / "companies" / "cid1" / "codex-home" / "auth.json",
                src / "instances" / "default" / "companies" / "cid1" / "acp-engine" / "agents" / "a1" / "s.json",
                src / "instances" / "default" / "companies" / "cid1" / "agents" / "a1" / "workspace" / "__pycache__" / "x.pyc",
                src / "instances" / "default" / "companies" / "cid1" / "agents" / "a1" / "workspace" / "node_modules" / "pkg" / "index.js",
            ]
            # Kritická data pro obnovu (over_paperclip.py), která musí vždy zůstat
            kept_files = [
                src / ".gemini" / "settings.json",
                src / "eval" / "stage1.abcd1234" / "report.json",
                src / "instances" / "default" / "secrets" / "master.key",
                src / "instances" / "default" / "data" / "storage" / "c1" / "asset.bin",
                src / "instances" / "default" / "companies" / "cid1" / "agents" / "a1" / "instructions" / "AGENTS.md",
                src / "instances" / "default" / "companies" / "cid1" / "agents" / "a1" / "workspace" / "script.py",
                src / "instances" / "default" / "accounting-receipts" / "r1.json",
            ]
            for f in excluded_files + kept_files:
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_bytes(f"obsah:{f.name}".encode("utf-8"))

            os.symlink("stage1.abcd1234", src / "eval" / "posledni-stage1")

            stats = {"skipped_dirs": 0}
            sums: dict[str, str] = {}
            sber_mod.copytree_hashed(src, dst, root, sums, ignore=sber_mod.make_paperclip_ignore(src, stats))

            self.assertGreaterEqual(stats["skipped_dirs"], 10)
            for ef in excluded_files:
                rel_in_src = ef.relative_to(src)
                self.assertFalse((dst / rel_in_src).exists(), msg=f"Nemělo být zkopírováno: {rel_in_src}")

            expected_keys = set()
            for kf in kept_files:
                rel_in_src = kf.relative_to(src)
                copied = dst / rel_in_src
                self.assertTrue(copied.is_file(), msg=f"Chybí kritický soubor: {rel_in_src}")
                key = str(copied.relative_to(root))
                expected_keys.add(key)
                self.assertEqual(sums[key], hashlib.sha256(kf.read_bytes()).hexdigest())
                self.assertEqual(sums[key], sber_mod.hashfile(copied))

            self.assertTrue((dst / "eval" / "posledni-stage1").is_symlink())
            self.assertEqual(os.readlink(dst / "eval" / "posledni-stage1"), "stage1.abcd1234")
            self.assertEqual(set(sums), expected_keys)


class TestChybnikCoreAndSecurity(unittest.TestCase):
    def setUp(self) -> None:
        self.con = sqlite3.connect(":memory:")
        chybnik_mod.init_schema(self.con)
        self.cfg = chybnik_mod.ChybnikConfig(
            gitea_api_url="http://127.0.0.1:3000/api/v1",
            gitea_owner="spravce",
            gitea_repo="test-repo",
            gitea_user="bot",
            release="Polarita-5.6",
        )

    def tearDown(self) -> None:
        self.con.close()

    def test_scrub_removes_secrets_cookies_and_pii_while_preserving_context(self) -> None:
        raw_msg = (
            "Selhalo volání s Bearer tajny_api_token_123456, JWT eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig123456, "
            "Cookie: __Secure-paperclip-default.session_token=tajne_cookie_abc; pol_medusa_sid=med123, "
            "heslo=SuperTajne123, email jan.novak@polarita.cz, tel +420 777 123 456, RC 850101/1234, "
            "IBAN CZ5508000000006359094389"
        )
        scrubbed = chybnik_mod.scrub_text(raw_msg)
        for leaked in ("tajny_api_token_123456", "sig123456", "tajne_cookie_abc", "med123", "SuperTajne123", "jan.novak@polarita.cz", "777 123 456", "850101/1234", "CZ5508000000006359094389"):
            self.assertNotIn(leaked, scrubbed)
        self.assertIn("[CENZUROVANO", scrubbed)

        url = chybnik_mod.scrub_url("https://user:tajneheslo@firma.polarita.cz/spis?token=abc123&id=42#sec")
        self.assertNotIn("tajneheslo", url)
        self.assertNotIn("abc123", url)
        self.assertIn("id=42", url)

        multi_cookie = chybnik_mod.scrub_text("cookie: prvni_klic=taj1; druhy_klic=taj2\nOK")
        self.assertNotIn("taj1", multi_cookie)
        self.assertNotIn("taj2", multi_cookie)
        self.assertIn("OK", multi_cookie)

    def test_rejects_invalid_and_oversized_screenshots_and_bad_inputs(self) -> None:
        svg_uri = "data:image/svg+xml;base64," + base64.b64encode(b"<svg><script>alert(1)</script></svg>").decode()
        with self.assertRaises(ValueError):
            chybnik_mod.validate_screenshot_data_url(svg_uri)

        fake_png = "data:image/png;base64," + base64.b64encode(b"<html onclick=alert(1)></html>").decode()
        with self.assertRaises(ValueError):
            chybnik_mod.validate_screenshot_data_url(fake_png)

        too_big = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * (chybnik_mod.MAX_SCREENSHOT_BYTES + 100)).decode()
        with self.assertRaises(ValueError):
            chybnik_mod.validate_screenshot_data_url(too_big)

        with self.assertRaises(ValueError):
            chybnik_mod.record_report(self.con, {"title": "a", "severity": "vysoka"}, cfg=self.cfg)
        with self.assertRaises(ValueError):
            chybnik_mod.record_report(self.con, {"title": "Chyba formuláře", "severity": "neznama"}, cfg=self.cfg)

    def test_deduplication_single_issue_comment_resolve_and_reopen(self) -> None:
        gitea_calls: list[tuple[str, str, dict]] = []
        pc_calls: list[dict] = []

        def fake_gitea(method, path, payload=None):
            gitea_calls.append((method, path, payload or {}))
            if method == "POST" and path.endswith("/issues"):
                return {"number": 42, "html_url": "https://git.local/spravce/test-repo/issues/42"}
            return {"ok": True}

        def fake_paperclip(payload):
            pc_calls.append(payload)
            return "PC-BUG-42"

        shot = "data:image/png;base64," + base64.b64encode(TINY_PNG).decode("ascii")
        payload_1 = {
            "title": "Tlačítko uložit vrací chybu 500",
            "description": "Krok 1: klik s Bearer supertajny_token_abc",
            "severity": "vysoka",
            "app": "portal",
            "url": "https://firma.polarita.cz/spisy/123?token=tajne",
            "selector": "form#spis > button.save",
            "message": "TypeError pro ID 12345 v 2026-12-19T20:00:00Z",
            "console": [{"level": "error", "message": "Selhání s __Secure-pol-test=tajne_hodnota"}],
            "network": [{"method": "POST", "url": "https://firma.polarita.cz/api?secret=abc", "status": 500, "duration_ms": 92}],
            "screenshot": shot,
        }
        r1 = chybnik_mod.record_report(
            self.con,
            payload_1,
            source_kind="manual",
            reporter_label="Tester (1002)",
            request_id="req-1",
            cfg=self.cfg,
            gitea_requester=fake_gitea,
            paperclip_dispatcher=fake_paperclip,
        )
        self.assertFalse(r1["deduplicated"])
        self.assertEqual(r1["occurrences"], 1)
        self.assertEqual(r1["gitea_issue_number"], 42)
        self.assertEqual(r1["gitea_action"], "created")
        self.assertEqual(r1["paperclip_task_id"], "PC-BUG-42")
        self.assertIsNotNone(r1["attachment_id"])
        self.assertEqual(len(pc_calls), 1)
        self.assertNotIn("supertajny_token_abc", gitea_calls[0][2]["body"])
        self.assertNotIn("tajne_hodnota", gitea_calls[0][2]["body"])

        # Opakovaný výskyt se stejným obsahem (jiné ID / timestamp) -> stejný fingerprint, komentář místo duplicity
        payload_2 = dict(payload_1)
        payload_2["url"] = "https://firma.polarita.cz/spisy/999"
        payload_2["message"] = "TypeError pro ID 98765 v 2026-12-19T20:05:00Z"
        r2 = chybnik_mod.record_report(
            self.con,
            payload_2,
            source_kind="manual",
            reporter_label="Tester (1003)",
            request_id="req-2",
            cfg=self.cfg,
            gitea_requester=fake_gitea,
            paperclip_dispatcher=fake_paperclip,
        )
        self.assertTrue(r2["deduplicated"])
        self.assertEqual(r2["issue_id"], r1["issue_id"])
        self.assertEqual(r2["occurrences"], 2)
        self.assertEqual(r2["gitea_action"], "commented")
        self.assertEqual(len(pc_calls), 1)  # Paperclip se nedupikuje
        self.assertIn("/issues/42/comments", gitea_calls[1][1])

        # Uzavření chyby vyžaduje výsledek retestu a uzavře Gitea Issue
        with self.assertRaises(ValueError):
            chybnik_mod.resolve_issue(self.con, r1["issue_id"], fix_commit_url="abc1234", retest_result="", resolved_by="1001", cfg=self.cfg, gitea_requester=fake_gitea)

        res_close = chybnik_mod.resolve_issue(
            self.con,
            r1["issue_id"],
            fix_commit_url="https://git.local/spravce/test-repo/commit/abc1234",
            retest_result="Playwright i curl test prošel (HTTP 200)",
            resolved_by="1001",
            cfg=self.cfg,
            gitea_requester=fake_gitea,
        )
        self.assertEqual(res_close["status"], "resolved")
        self.assertTrue(res_close["gitea_closed"])
        self.assertEqual(gitea_calls[-1][0], "PATCH")
        self.assertEqual(gitea_calls[-1][2], {"state": "closed"})

        # Další výskyt po uzavření musí otevřít nový úkol
        r3 = chybnik_mod.record_report(
            self.con,
            payload_1,
            source_kind="manual",
            reporter_label="Tester (1002)",
            cfg=self.cfg,
            gitea_requester=fake_gitea,
            paperclip_dispatcher=fake_paperclip,
        )
        self.assertFalse(r3["deduplicated"])
        self.assertNotEqual(r3["issue_id"], r1["issue_id"])

    def test_gitea_outage_503_saves_locally_as_pending_without_crash(self) -> None:
        def failing_gitea(method, path, payload=None):
            raise URLError("HTTP 503 nedostupné")

        res = chybnik_mod.record_report(
            self.con,
            {"title": "Výpadek brány", "severity": "kriticka", "message": "503 Service Unavailable"},
            source_kind="auto_backend",
            cfg=self.cfg,
            gitea_requester=failing_gitea,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["gitea_sync_status"], "pending")
        self.assertIsNone(res["gitea_issue_number"])
        issues = chybnik_mod.list_issues(self.con)
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["gitea_sync_status"], "pending")

    def test_render_chybnik_html_escapes_xss_payloads(self) -> None:
        def noop_gitea(method, path, payload=None):
            raise URLError("offline")

        chybnik_mod.record_report(
            self.con,
            {
                "title": "<script>alert('xss')</script>Chyba",
                "message": "bad",
                "url": "https://firma.polarita.cz/?q=<img src=x onerror=alert(1)>",
            },
            cfg=self.cfg,
            gitea_requester=noop_gitea,
        )
        rendered = chybnik_mod.render_chybnik_html(self.con, can_resolve=True)
        self.assertNotIn("<script>alert('xss')</script>", rendered)
        self.assertIn("&lt;script&gt;alert(&#x27;xss&#x27;)&lt;/script&gt;", rendered)


class TestPortalChybnikEndpoints(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.state_file = Path(self.tmpdir.name) / "state.db"
        self.audit_path = Path(self.tmpdir.name) / "audit.jsonl"
        self.orig_db = profil_mod.DB_PATH
        self.orig_state_dir = profil_mod.STATE_DIR
        self.orig_audit = profil_mod.AUDIT_PATH
        profil_mod.STATE_DIR = Path(self.tmpdir.name)
        profil_mod.DB_PATH = self.state_file
        profil_mod.AUDIT_PATH = self.audit_path
        profil_mod.CHYBNIK_AUTO_RL.clear()
        profil_mod.init_db()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), profil_mod.ProfilHandler)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        profil_mod.STATE_DIR = self.orig_state_dir
        profil_mod.DB_PATH = self.orig_db
        profil_mod.AUDIT_PATH = self.orig_audit
        self.tmpdir.cleanup()

    def _req(self, method: str, path: str, *, body: bytes | None = None, headers: dict[str, str] | None = None):
        hdrs = dict(headers or {})
        if body is not None and "Content-Type" not in hdrs:
            hdrs["Content-Type"] = "application/json"
        req = Request(f"http://127.0.0.1:{self.port}{path}", data=body, headers=hdrs, method=method)
        try:
            with urlopen(req, timeout=5) as resp:
                return resp.status, resp.read()
        except HTTPError as err:
            return err.code, err.read()

    def test_auth_csrf_role_and_attachment_guards(self) -> None:
        # 1. Nepřihlášený požadavek musí selhat (403)
        st, _ = self._req("GET", "/api/chyby")
        self.assertEqual(st, 403)
        st_js, _ = self._req("GET", "/chybnik-widget.js")
        self.assertEqual(st_js, 403)

        # 2. Cizí Origin, chybějící Origin/Referer i cizí Referer u POST -> CSRF 403
        for bad_hdrs in (
            {"Origin": "https://zloduch.example"},
            {"X-Forwarded-Email": "jednatel@polarita.cz"},
            {"X-Forwarded-Email": "jednatel@polarita.cz", "Referer": "https://zloduch.example/utok"},
        ):
            st_csrf, _ = self._req(
                "POST",
                "/api/chyby/hlaseni",
                body=b'{"title":"Test"}',
                headers=bad_hdrs,
            )
            self.assertEqual(st_csrf, 403)

        emp_profile = {
            "uid": "u-1002",
            "email": "technik@polarita.cz",
            "username": "technik",
            "full_name": "Jan Technik",
            "employee_id": "1002",
            "branch_id": "CZ-101",
            "employment_type": "EMP",
            "groups": ["/kancelare/14-elektro"],
            "offices": ["14"],
            "is_partner": False,
            "is_executive": False,
            "has_webauthn": True,
        }
        exec_profile = {
            **emp_profile,
            "uid": "u-1001",
            "email": "jednatel@polarita.cz",
            "full_name": "Václav Šercl",
            "employee_id": "1001",
            "groups": ["/kancelare/11-vedeni"],
            "offices": ["11"],
            "is_executive": True,
        }

        def fake_kc(ident: str):
            return exec_profile if "jednatel" in ident else emp_profile

        with patch.object(profil_mod, "fetch_kc_profile", side_effect=fake_kc):
            shot_uri = "data:image/png;base64," + base64.b64encode(TINY_PNG).decode("ascii")
            payload = json.dumps({"title": "Chyba z prohlížeče", "severity": "stredni", "screenshot": shot_uri}).encode("utf-8")
            st_post, raw_post = self._req(
                "POST",
                "/api/chyby/hlaseni",
                body=payload,
                headers={"X-Forwarded-Email": "technik@polarita.cz", "Origin": "https://firma.polarita.cz"},
            )
            self.assertEqual(st_post, 201)
            created = json.loads(raw_post.decode("utf-8"))
            att_id = created["attachment_id"]
            self.assertIsNotNone(att_id)

            # Příloha se vrací se správnými bajty
            st_att, raw_att = self._req("GET", f"/api/chyby/priloha/{att_id}", headers={"X-Forwarded-Email": "technik@polarita.cz"})
            self.assertEqual(st_att, 200)
            self.assertEqual(raw_att, TINY_PNG)

            # Běžný zaměstnanec nesmí uzavřít chybu -> 403
            st_res_emp, _ = self._req(
                "POST",
                "/api/chyby/vyresit",
                body=json.dumps({"issue_id": created["issue_id"], "retest_result": "OK"}).encode("utf-8"),
                headers={"X-Forwarded-Email": "technik@polarita.cz", "Origin": "https://firma.polarita.cz"},
            )
            self.assertEqual(st_res_emp, 403)

            # Jednatel chybu smí uzavřít -> 200
            st_res_exec, raw_exec = self._req(
                "POST",
                "/api/chyby/vyresit",
                body=json.dumps({"issue_id": created["issue_id"], "fix_commit_url": "abc1234", "retest_result": "Test OK"}).encode("utf-8"),
                headers={"X-Forwarded-Email": "jednatel@polarita.cz", "Origin": "https://firma.polarita.cz"},
            )
            self.assertEqual(st_res_exec, 200)
            self.assertEqual(json.loads(raw_exec.decode("utf-8"))["status"], "resolved")

            # Stránka /chyby obsahuje odkaz i widget
            st_page, raw_page = self._req("GET", "/chyby", headers={"X-Forwarded-Email": "jednatel@polarita.cz"})
            self.assertEqual(st_page, 200)
            self.assertIn("chybnik-widget.js", raw_page.decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
