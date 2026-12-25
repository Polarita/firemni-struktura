#!/usr/bin/env python3
"""Jednotkové testy (unittest, stdlib) pro OpenBao transakční SMTP relay (`polarita_smtp_relay.py`)."""

from __future__ import annotations

import json
from pathlib import Path
import smtplib
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
PROD_DIR = ROOT / "nasazeni" / "produkce"
if str(PROD_DIR) not in sys.path:
    sys.path.insert(0, str(PROD_DIR))

import akademie_zapis  # noqa: E402
import polarita_info_posta as info_posta  # noqa: E402
import polarita_smtp_relay as relay  # noqa: E402


class _FakeUpstreamClient:
    def __init__(self, *, mode: str = "ok", password_in_err: str = "") -> None:
        self.mode = mode
        self.password_in_err = password_in_err
        self.sent: list[dict[str, object]] = []
        self.last_data_code = 250
        self.last_data_msg = "2.0.0 Ok: queued as TEST123"

    def login(self, user: str, password: str) -> tuple[int, bytes]:
        if self.mode == "auth_fail":
            raise smtplib.SMTPAuthenticationError(535, f"5.7.8 Auth failed {password}".encode("utf-8"))
        self.login_user = user
        self.login_password = password
        return 235, b"2.7.0 Authentication successful"

    def send_message(self, msg, *, from_addr: str, to_addrs: list[str]):  # noqa: ANN001, ANN201
        if self.mode == "upstream_down":
            raise smtplib.SMTPServerDisconnected(f"Connection reset ({self.password_in_err})")
        self.sent.append({
            "from_addr": from_addr,
            "to_addrs": list(to_addrs),
            "header_from": str(msg.get("From") or ""),
            "header_reply_to": str(msg.get("Reply-To") or ""),
            "header_bcc": msg.get("Bcc"),
            "header_sender": msg.get("Sender"),
            "subject": str(msg.get("Subject") or ""),
        })
        return {}

    def quit(self) -> tuple[int, bytes]:
        return 221, b"Bye"


class TestPolaritaSmtpRelay(unittest.TestCase):
    def _start_relay(self, *, tmpdir: Path, client_name: str = "akademie-test", mode: str = "ok", rate_limit: int = 10, max_bytes: int = 65536, allowed_ip: str = "127.0.0.1"):
        secret = "SuperTajneSmtpHeslo123!"
        audit_path = tmpdir / "audit.jsonl"
        cfg = relay.SmtpRelayConfig(
            user="info@polarita.cz",
            password=secret,
            smtp_host="smtp.forpsi.com",
            smtp_port=465,
            listen_host="127.0.0.1",
            listen_port=0,
            allowed_clients={allowed_ip: client_name},
            max_bytes=max_bytes,
            rate_limit_max=rate_limit,
            rate_limit_window_s=3600.0,
            audit_log_path=audit_path,
        )
        fake_clients: list[_FakeUpstreamClient] = []

        def factory(_host: str, _port: int, timeout: float = 25.0):
            del timeout
            c = _FakeUpstreamClient(mode=mode, password_in_err=secret)
            fake_clients.append(c)
            return c

        srv = relay.PolaritaSmtpRelayServer(cfg, smtp_factory=factory)
        th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        return srv, th, fake_clients, audit_path, secret

    def test_unauthorized_ip_rejected_421(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            srv, th, _clients, audit_path, _sec = self._start_relay(tmpdir=Path(tmp), allowed_ip="10.239.32.24")
            try:
                port = srv.server_address[1]
                with self.assertRaises(smtplib.SMTPConnectError) as ctx:
                    smtplib.SMTP("127.0.0.1", port, timeout=5)
                self.assertEqual(ctx.exception.smtp_code, 421)
            finally:
                srv.shutdown()
                srv.server_close()
                th.join(timeout=2)
            lines = [json.loads(x) for x in audit_path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(lines[-1]["status"], "REJECTED_IP")

    def test_recipient_sender_size_injection_and_rate_limit_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            srv, th, clients, audit_path, _sec = self._start_relay(
                tmpdir=Path(tmp),
                client_name="medusa-test",
                rate_limit=1,
                max_bytes=2048,
            )
            try:
                port = srv.server_address[1]
                with smtplib.SMTP("127.0.0.1", port, timeout=5) as c:
                    c.ehlo("medusa-test")
                    # Cizí doména odesílatele
                    code, _ = c.mail("spoof@attacker.org")
                    self.assertEqual(code, 550)

                    # Odesílatel OK, ale testovací/interní doména příjemce zakázána
                    code, _ = c.mail("info@polarita.cz")
                    self.assertEqual(code, 250)
                    for blocked in ("user@polarita.test", "a@example.com", "b@ejpovice.ts.net", "c@localhost.localdomain"):
                        rc, _ = c.rcpt(blocked)
                        self.assertEqual(rc, 550, f"Melo odmitnout {blocked}")

                    # Nadměrná SIZE v MAIL FROM
                    code_sz, _ = c.mail("info@polarita.cz", options=["SIZE=999999"])
                    self.assertEqual(code_sz, 552)

                    # Nadměrná velikost přes ESMTP SIZE= v sendmail -> 552 (SMTPSenderRefused)
                    with self.assertRaises(smtplib.SMTPSenderRefused) as ctx_big_ehlo:
                        c.sendmail("info@polarita.cz", ["zakaznik@seznam.cz"], b"Subject: Big\r\n\r\n" + b"A" * 4000)
                    self.assertEqual(ctx_big_ehlo.exception.smtp_code, 552)

                    # Nadměrné tělo přímo v DATA (bez SIZE= parametru) -> vrátí 552
                    c.rset()
                    self.assertEqual(c.docmd("MAIL FROM:<info@polarita.cz>")[0], 250)
                    self.assertEqual(c.docmd("RCPT TO:<zakaznik@seznam.cz>")[0], 250)
                    code_big_data, _ = c.data(b"Subject: Big\r\n\r\n" + b"A" * 4000)
                    self.assertEqual(code_big_data, 552)

                    # Úspěšný e-mail s validně zalomenou hlavičkou a Bcc (Bcc i Sender musí zmizet, From se zarovná)
                    folded_msg = (
                        b"From: Neznamy <fake@polarita.eu>\r\n"
                        b"Sender: hijack@evil.org\r\n"
                        b"Bcc: tajny@seznam.cz\r\n"
                        b"Subject: =?UTF-8?Q?Potvrzen=C3=AD_objedn=C3=A1vky?=\r\n"
                        b" =?UTF-8?Q?_123?=\r\n"
                        b"Content-Type: text/plain;\r\n"
                        b" charset=\"utf-8\"\r\n"
                        b"\r\n"
                        b"Dekujeme za objednavku.\r\n"
                    )
                    c.sendmail("noreply@polarita.eu", ["zakaznik@seznam.cz"], folded_msg)

                    # Druhý e-mail okamžitě překročí rate_limit=1 -> 451
                    with self.assertRaises(smtplib.SMTPDataError) as ctx_rl:
                        c.sendmail("info@polarita.cz", ["zakaznik@seznam.cz"], b"Subject: Druhy\r\n\r\nTelo")
                    self.assertEqual(ctx_rl.exception.smtp_code, 451)
            finally:
                srv.shutdown()
                srv.server_close()
                th.join(timeout=2)

            self.assertEqual(len(clients), 1)
            sent = clients[0].sent[0]
            self.assertEqual(sent["from_addr"], "info@polarita.cz")
            self.assertEqual(sent["header_from"], "Polarita E-shop <info@polarita.cz>")
            self.assertIsNone(sent["header_bcc"])
            self.assertIsNone(sent["header_sender"])
            audit_lines = [json.loads(x) for x in audit_path.read_text(encoding="utf-8").splitlines()]
            self.assertTrue(any(e["status"] == "ACCEPTED_UPSTREAM" for e in audit_lines))
            self.assertTrue(any(e["status"] == "REJECTED_RATE_LIMIT" for e in audit_lines))

    def test_upstream_outage_returns_451_and_redacts_secret(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            srv, th, _clients, audit_path, secret = self._start_relay(
                tmpdir=Path(tmp),
                client_name="akademie-test",
                mode="upstream_down",
            )
            try:
                port = srv.server_address[1]
                with smtplib.SMTP("127.0.0.1", port, timeout=5) as c:
                    with self.assertRaises(smtplib.SMTPDataError) as ctx:
                        c.sendmail("info@polarita.cz", ["student@seznam.cz"], b"Subject: Pristup\r\n\r\nHeslo")
                    self.assertEqual(ctx.exception.smtp_code, 451)
            finally:
                srv.shutdown()
                srv.server_close()
                th.join(timeout=2)
            raw_audit = audit_path.read_text(encoding="utf-8")
            self.assertNotIn(secret, raw_audit)
            self.assertIn("[REDACTED]", raw_audit)
            self.assertIn("UPSTREAM_ERROR", raw_audit)

    def test_openbao_credential_reload_on_auth_error(self) -> None:
        msg, msg_id = relay.prepare_outbound_message(
            b"Subject: Kurz\r\n\r\nTelo zpravy",
            auth_user="info@polarita.cz",
            client_name="akademie-test",
            recipients=["student@seznam.cz"],
        )
        self.assertEqual(msg["From"], "Polarita Akademie <info@polarita.cz>")
        self.assertIn("@polarita.cz>", msg_id)

        with self.assertRaises(relay.SmtpValidationError) as ctx_inj:
            relay.prepare_outbound_message(
                b"Subject: Test\rEvil: 1\r\n\r\nBody",
                auth_user="info@polarita.cz",
                client_name="medusa-test",
                recipients=["zakaznik@seznam.cz"],
            )
        self.assertEqual(ctx_inj.exception.smtp_code, 550)

        with self.assertRaises(relay.SmtpValidationError) as ctx_env_inj:
            relay.validate_recipient_address("a@seznam.cz\r\nRCPT TO:<b@seznam.cz>")
        self.assertEqual(ctx_env_inj.exception.smtp_code, 501)

        cfg = relay.SmtpRelayConfig(user="info@polarita.cz", password="OldPassword!", audit_log_path=None)
        self.assertNotIn("OldPassword!", repr(cfg))
        seen_passwords: list[str] = []

        def factory(_host: str, _port: int, timeout: float = 25.0):
            del timeout
            mode = "auth_fail" if len(seen_passwords) == 0 else "ok"
            c = _FakeUpstreamClient(mode=mode)
            orig_login = c.login

            def wrapped_login(u: str, pw: str):
                seen_passwords.append(pw)
                return orig_login(u, pw)

            c.login = wrapped_login  # type: ignore[method-assign]
            return c

        code, _detail, updated = relay.deliver_via_upstream_smtp(
            cfg,
            msg,
            recipients=["student@seznam.cz"],
            smtp_factory=factory,
            credentials_reloader=lambda: {
                "FORPSI_MAIL_USER": "info@polarita.cz",
                "FORPSI_MAIL_PASS": "NewPassword!",
                "FORPSI_SMTP_HOST": "smtp.forpsi.com",
                "FORPSI_SMTP_PORT": "465",
            },
        )
        self.assertEqual(code, 250)
        self.assertEqual(seen_passwords, ["OldPassword!", "NewPassword!"])
        self.assertEqual(updated.password, "NewPassword!")

    def test_openbao_fallback_in_info_posta_and_akademie_zapis(self) -> None:
        fake_creds = {
            "FORPSI_MAIL_USER": "info@polarita.cz",
            "FORPSI_MAIL_PASS": "BaoRamSecret99",
            "FORPSI_IMAP_HOST": "imap.forpsi.com",
            "FORPSI_IMAP_PORT": "993",
            "FORPSI_SMTP_HOST": "smtp.forpsi.com",
            "FORPSI_SMTP_PORT": "465",
            "FORPSI_SEND_MODE": "draft_approval",
        }
        with patch.object(relay, "load_forpsi_credentials_from_openbao", return_value=fake_creds) as m_load, \
             patch.object(Path, "is_file", return_value=False):
            cfg_ip = info_posta.load_forpsi_config()
            self.assertEqual(cfg_ip.password, "BaoRamSecret99")
            cfg_ak = akademie_zapis.load_forpsi_smtp_config()
            self.assertEqual(cfg_ak["password"], "BaoRamSecret99")
            self.assertEqual(cfg_ak["env_file"], "openbao:test/data/stalwart-mx")
            self.assertEqual(m_load.call_count, 2)

        # Explicitní neexistující env_file v testech NIKDY nevolá OpenBao
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.env"
            with self.assertRaises(akademie_zapis.SmtpConfigurationError):
                akademie_zapis.build_forpsi_smtp_sender(env_file=missing, environ={})


if __name__ == "__main__":
    unittest.main()
