#!/usr/bin/env python3
"""Bezpečnostní a regresní testy pro nálezy N20, N21 a N22 (Vlna B).

Ověřuje:
  - N20: Sdílený PostgreSQL klient (`polarita_pg_client.py`) s povinným TLS
    `verify-full` (CA + hostname/SAN) a plným SCRAM-SHA-256 `ServerSignature`
    ověřením pomocí `hmac.compare_digest`, plus delegaci všech 4 volajících modulů.
  - N21: Komunikace s Keycloakem v `novy-zamestnanec.py`, `polarita-muj-profil.py`
    a `nasad-muj-profil.py` přes ověřené HTTPS/TLS a fail-closed odmítnutí
    nešifrovaného HTTP pro nelokální hostitele.
  - N22: Synchronizace role, kanálů a reaktivace uživatele v Zulipu při `presun`
    a `navrat` v `novy-zamestnanec.py`.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
PROD_DIR = ROOT / "nasazeni" / "produkce"

PG_CLIENT_PATH = PROD_DIR / "polarita_pg_client.py"
BRANA_PATH = PROD_DIR / "polarita-agent-brana.py"
WATCHDOG_PATH = PROD_DIR / "polarita-watchdog.py"
AKADEMIE_PATH = PROD_DIR / "polarita-akademie-bridge.py"
KOKPIT_HLAS_PATH = PROD_DIR / "kokpit_hlas.py"
OVERENI_VLNA1_PATH = PROD_DIR / "overeni-vlna1-e2e.py"
NOVY_ZAM_PATH = PROD_DIR / "novy-zamestnanec.py"
MUJ_PROFIL_PATH = PROD_DIR / "polarita-muj-profil.py"
NASAD_PROFIL_PATH = PROD_DIR / "nasad-muj-profil.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul z {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _generate_self_signed_cert(
    out_dir: Path,
    prefix: str,
    cn: str,
    san: str,
) -> tuple[Path, Path]:
    key_path = out_dir / f"{prefix}.key"
    crt_path = out_dir / f"{prefix}.crt"
    subprocess.run(
        ["openssl", "genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256", "-out", str(key_path)],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "openssl", "req", "-new", "-x509",
            "-key", str(key_path),
            "-sha256", "-days", "30",
            "-subj", f"/CN={cn}",
            "-addext", f"subjectAltName={san}",
            "-out", str(crt_path),
        ],
        check=True,
        capture_output=True,
    )
    return crt_path, key_path


class _MockScramPgServer:
    """In-process TLS + PostgreSQL wire protocol server pro deterministické testy N20."""

    def __init__(
        self,
        cert_file: Path,
        key_file: Path,
        *,
        password: str = "secret-pg-pass",
        scalar_result: str = "42",
        refuse_tls: bool = False,
        tamper_server_sig: bool = False,
        omit_server_sig: bool = False,
        skip_sasl_final: bool = False,
        bad_server_nonce: bool = False,
        iterations: int = 4096,
        offer_cleartext_only: bool = False,
    ) -> None:
        self.password = password
        self.scalar_result = scalar_result
        self.refuse_tls = refuse_tls
        self.tamper_server_sig = tamper_server_sig
        self.omit_server_sig = omit_server_sig
        self.skip_sasl_final = skip_sasl_final
        self.bad_server_nonce = bad_server_nonce
        self.iterations = iterations
        self.offer_cleartext_only = offer_cleartext_only

        self._ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._ctx.load_cert_chain(str(cert_file), str(key_file))
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(5)
        self.port = self._sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve_loop, daemon=True)

    def __enter__(self) -> "_MockScramPgServer":
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)

    def _serve_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._sock.settimeout(0.2)
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                self._handle_client(conn)
            except Exception:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    @staticmethod
    def _recv_exact(sock, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise EOFError
            buf.extend(chunk)
        return bytes(buf)

    @staticmethod
    def _send_msg(sock, mtype: bytes, payload: bytes) -> None:
        sock.sendall(mtype + struct.pack("!I", len(payload) + 4) + payload)

    def _handle_client(self, raw_sock: socket.socket) -> None:
        raw_sock.settimeout(3.0)
        hdr = self._recv_exact(raw_sock, 8)
        _length, code = struct.unpack("!II", hdr)
        if code != 80877103:
            return
        if self.refuse_tls:
            raw_sock.sendall(b"N")
            return
        raw_sock.sendall(b"S")
        sock = self._ctx.wrap_socket(raw_sock, server_side=True)
        try:
            (startup_len,) = struct.unpack("!I", self._recv_exact(sock, 4))
            _startup_body = self._recv_exact(sock, startup_len - 4)

            if self.offer_cleartext_only:
                self._send_msg(sock, b"R", struct.pack("!I", 3))
                return

            self._send_msg(sock, b"R", struct.pack("!I", 10) + b"SCRAM-SHA-256\x00\x00")
            mtype = self._recv_exact(sock, 1)
            (mlen,) = struct.unpack("!I", self._recv_exact(sock, 4))
            body = self._recv_exact(sock, mlen - 4)
            if mtype != b"p":
                return
            mech_end = body.index(b"\x00")
            cf_len = struct.unpack("!I", body[mech_end + 1 : mech_end + 5])[0]
            client_first = body[mech_end + 5 : mech_end + 5 + cf_len].decode("utf-8")
            client_first_bare = client_first.split(",,", 1)[1]
            cf_parts = dict(item.split("=", 1) for item in client_first_bare.split(","))
            client_nonce = cf_parts["r"]

            server_nonce = "totally-wrong-nonce" if self.bad_server_nonce else f"{client_nonce}srvEntropy99"
            salt = b"polarita-test-salt-16"
            salt_b64 = base64.b64encode(salt).decode("ascii")
            server_first = f"r={server_nonce},s={salt_b64},i={self.iterations}"
            self._send_msg(sock, b"R", struct.pack("!I", 11) + server_first.encode("utf-8"))

            mtype = self._recv_exact(sock, 1)
            (mlen,) = struct.unpack("!I", self._recv_exact(sock, 4))
            cfinal = self._recv_exact(sock, mlen - 4).decode("utf-8")
            if mtype != b"p":
                return

            cf_wo_proof = cfinal.rsplit(",p=", 1)[0]
            salted = hashlib.pbkdf2_hmac("sha256", self.password.encode("utf-8"), salt, self.iterations)
            server_key = hmac.new(salted, b"Server Key", hashlib.sha256).digest()
            auth_msg = f"{client_first_bare},{server_first},{cf_wo_proof}".encode("utf-8")
            server_sig = hmac.new(server_key, auth_msg, hashlib.sha256).digest()

            if not self.skip_sasl_final:
                if self.omit_server_sig:
                    final_payload = b"x=novalues"
                else:
                    if self.tamper_server_sig:
                        server_sig = bytes([server_sig[0] ^ 0xFF]) + server_sig[1:]
                    final_payload = f"v={base64.b64encode(server_sig).decode('ascii')}".encode("utf-8")
                self._send_msg(sock, b"R", struct.pack("!I", 12) + final_payload)

            self._send_msg(sock, b"R", struct.pack("!I", 0))
            self._send_msg(sock, b"Z", b"I")

            qtype = self._recv_exact(sock, 1)
            (qlen,) = struct.unpack("!I", self._recv_exact(sock, 4))
            _qbody = self._recv_exact(sock, qlen - 4)
            if qtype == b"Q":
                val = self.scalar_result.encode("utf-8")
                row = struct.pack("!Hi", 1, len(val)) + val
                self._send_msg(sock, b"D", row)
                self._send_msg(sock, b"C", b"SELECT 1\x00")
                self._send_msg(sock, b"Z", b"I")
        finally:
            sock.close()


class TestN20SharedPgTlsAndScram(unittest.TestCase):
    """Testy nálezu N20: TLS verify-full + SCRAM-SHA-256 ServerSignature + 4 volající moduly."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.tmp_path = Path(cls._tmp.name)
        cls.pg_mod = _load_module("polarita_pg_client_audit", PG_CLIENT_PATH)
        cls.valid_crt, cls.valid_key = _generate_self_signed_cert(
            cls.tmp_path,
            "pg_valid",
            "postgres.polarita.test",
            "DNS:postgres.polarita.test,IP:127.0.0.1",
        )
        cls.other_ca_crt, _ = _generate_self_signed_cert(
            cls.tmp_path,
            "pg_other_ca",
            "untrusted.ca.test",
            "DNS:untrusted.ca.test",
        )
        cls.wrong_host_crt, cls.wrong_host_key = _generate_self_signed_cert(
            cls.tmp_path,
            "pg_wrong_host",
            "wrong.polarita.test",
            "DNS:wrong.polarita.test",
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_valid_tls_and_valid_scram_server_signature_succeeds(self) -> None:
        with _MockScramPgServer(self.valid_crt, self.valid_key, scalar_result="ok-42") as srv:
            res_ip = self.pg_mod.pg_query_scalar(
                "127.0.0.1",
                srv.port,
                "db_paperclip",
                "brana_ro",
                "secret-pg-pass",
                "SELECT 42;",
                ca_file=self.valid_crt,
            )
            self.assertEqual(res_ip, "ok-42")

            res_dns = self.pg_mod.pg_query_scalar(
                "127.0.0.1",
                srv.port,
                "db_paperclip",
                "brana_ro",
                "secret-pg-pass",
                "SELECT 42;",
                ca_file=self.valid_crt,
                server_hostname="postgres.polarita.test",
            )
            self.assertEqual(res_dns, "ok-42")

    def test_untrusted_tls_certificate_is_rejected(self) -> None:
        with _MockScramPgServer(self.valid_crt, self.valid_key) as srv:
            with self.assertRaises(ssl.SSLCertVerificationError):
                self.pg_mod.pg_query_scalar(
                    "127.0.0.1",
                    srv.port,
                    "db_paperclip",
                    "brana_ro",
                    "secret-pg-pass",
                    "SELECT 1;",
                    ca_file=self.other_ca_crt,
                )

    def test_hostname_mismatch_is_rejected(self) -> None:
        with _MockScramPgServer(self.wrong_host_crt, self.wrong_host_key) as srv:
            with self.assertRaises(ssl.SSLCertVerificationError):
                self.pg_mod.pg_query_scalar(
                    "127.0.0.1",
                    srv.port,
                    "db_paperclip",
                    "brana_ro",
                    "secret-pg-pass",
                    "SELECT 1;",
                    ca_file=self.wrong_host_crt,
                    server_hostname="postgres.polarita.test",
                )

    def test_tls_downgrade_refusal_is_rejected(self) -> None:
        with _MockScramPgServer(self.valid_crt, self.valid_key, refuse_tls=True) as srv:
            with self.assertRaises(self.pg_mod.PgTlsError):
                self.pg_mod.pg_query_scalar(
                    "127.0.0.1",
                    srv.port,
                    "db_paperclip",
                    "brana_ro",
                    "secret-pg-pass",
                    "SELECT 1;",
                    ca_file=self.valid_crt,
                )

    def test_tampered_scram_server_signature_is_rejected(self) -> None:
        with _MockScramPgServer(self.valid_crt, self.valid_key, tamper_server_sig=True) as srv:
            with self.assertRaises(self.pg_mod.AuthenticationError):
                self.pg_mod.pg_query_scalar(
                    "127.0.0.1",
                    srv.port,
                    "db_paperclip",
                    "brana_ro",
                    "secret-pg-pass",
                    "SELECT 1;",
                    ca_file=self.valid_crt,
                )

    def test_missing_v_or_skipped_sasl_final_is_rejected(self) -> None:
        with _MockScramPgServer(self.valid_crt, self.valid_key, omit_server_sig=True) as srv:
            with self.assertRaises(self.pg_mod.AuthenticationError):
                self.pg_mod.pg_query_scalar(
                    "127.0.0.1",
                    srv.port,
                    "db_paperclip",
                    "brana_ro",
                    "secret-pg-pass",
                    "SELECT 1;",
                    ca_file=self.valid_crt,
                )
        with _MockScramPgServer(self.valid_crt, self.valid_key, skip_sasl_final=True) as srv:
            with self.assertRaises(self.pg_mod.AuthenticationError):
                self.pg_mod.pg_query_scalar(
                    "127.0.0.1",
                    srv.port,
                    "db_paperclip",
                    "brana_ro",
                    "secret-pg-pass",
                    "SELECT 1;",
                    ca_file=self.valid_crt,
                )

    def test_bad_nonce_low_iterations_and_cleartext_downgrade_are_rejected(self) -> None:
        with _MockScramPgServer(self.valid_crt, self.valid_key, bad_server_nonce=True) as srv:
            with self.assertRaises(self.pg_mod.AuthenticationError):
                self.pg_mod.pg_query_scalar(
                    "127.0.0.1", srv.port, "db_paperclip", "brana_ro", "secret-pg-pass", "SELECT 1;", ca_file=self.valid_crt
                )
        with _MockScramPgServer(self.valid_crt, self.valid_key, iterations=1024) as srv:
            with self.assertRaises(self.pg_mod.AuthenticationError):
                self.pg_mod.pg_query_scalar(
                    "127.0.0.1", srv.port, "db_paperclip", "brana_ro", "secret-pg-pass", "SELECT 1;", ca_file=self.valid_crt
                )
        with _MockScramPgServer(self.valid_crt, self.valid_key, offer_cleartext_only=True) as srv:
            with self.assertRaises(self.pg_mod.AuthenticationError):
                self.pg_mod.pg_query_scalar(
                    "127.0.0.1", srv.port, "db_paperclip", "brana_ro", "secret-pg-pass", "SELECT 1;", ca_file=self.valid_crt
                )

    def test_all_four_callers_delegate_to_shared_client_without_insecure_tls(self) -> None:
        callers = [
            ("brana", BRANA_PATH, "pg_query_scalar"),
            ("watchdog", WATCHDOG_PATH, "pg_query_scalar"),
            ("akademie", AKADEMIE_PATH, "pg_query_scalar"),
            ("kokpit_hlas", KOKPIT_HLAS_PATH, "_pg_query_scalar"),
            ("overeni_vlna1", OVERENI_VLNA1_PATH, "pg_query_scalar"),
        ]
        for label, path, fn_name in callers:
            text = path.read_text(encoding="utf-8")
            self.assertIn("polarita_pg_client", text, f"{label} musí importovat polarita_pg_client")
            self.assertNotIn("CERT_NONE", text, f"{label} nesmí používat ssl.CERT_NONE")
            self.assertNotIn("check_hostname = False", text, f"{label} nesmí vypínat check_hostname")
            self.assertNotIn("elif auth_type == 12:", text, f"{label} nesmí obsahovat duplicitní SCRAM smyčku")

        with _MockScramPgServer(self.valid_crt, self.valid_key, scalar_result="shared-ok") as srv:
            for label, path, fn_name in callers:
                mod = _load_module(f"audit_caller_{label}", path)
                fn = getattr(mod, fn_name)
                with self.subTest(caller=label):
                    val = fn(
                        "127.0.0.1",
                        srv.port,
                        "db_paperclip",
                        "brana_ro",
                        "secret-pg-pass",
                        "SELECT 'shared-ok';",
                        ca_file=self.valid_crt,
                    )
                    self.assertEqual(val, "shared-ok")

    def test_x09_overeni_vlna1_e2e_rejects_untrusted_tls_and_tampered_scram(self) -> None:
        """X09: overeni-vlna1-e2e.py musí odmítnout nedůvěryhodný certifikát, cizí hostname i padělaný SCRAM podpis."""
        mod = _load_module("audit_overeni_vlna1_x09", OVERENI_VLNA1_PATH)
        with _MockScramPgServer(self.valid_crt, self.valid_key, scalar_result='{"ok": true}') as srv:
            out = mod.pg_query_json(
                {
                    "pg_ro_host": "127.0.0.1",
                    "pg_ro_port": srv.port,
                    "pg_ro_db": "db_paperclip",
                    "pg_ro_user": "brana_ro",
                    "pg_ro_password": "secret-pg-pass",
                    "pg_ro_ca_file": str(self.valid_crt),
                    "pg_ro_server_hostname": "postgres.polarita.test",
                },
                "SELECT '{\"ok\": true}';",
            )
            self.assertEqual(out, {"ok": True})

            with self.assertRaises(ssl.SSLCertVerificationError):
                mod.pg_query_scalar(
                    "127.0.0.1",
                    srv.port,
                    "db_paperclip",
                    "brana_ro",
                    "secret-pg-pass",
                    "SELECT 1;",
                    ca_file=self.other_ca_crt,
                )

        with _MockScramPgServer(self.wrong_host_crt, self.wrong_host_key) as srv:
            with self.assertRaises(ssl.SSLCertVerificationError):
                mod.pg_query_scalar(
                    "127.0.0.1",
                    srv.port,
                    "db_paperclip",
                    "brana_ro",
                    "secret-pg-pass",
                    "SELECT 1;",
                    ca_file=self.wrong_host_crt,
                    server_hostname="postgres.polarita.test",
                )

        with _MockScramPgServer(self.valid_crt, self.valid_key, tamper_server_sig=True) as srv:
            with self.assertRaises(mod.polarita_pg_client.AuthenticationError):
                mod.pg_query_scalar(
                    "127.0.0.1",
                    srv.port,
                    "db_paperclip",
                    "brana_ro",
                    "secret-pg-pass",
                    "SELECT 1;",
                    ca_file=self.valid_crt,
                )

        with _MockScramPgServer(self.valid_crt, self.valid_key, skip_sasl_final=True) as srv:
            with self.assertRaises(mod.polarita_pg_client.AuthenticationError):
                mod.pg_query_scalar(
                    "127.0.0.1",
                    srv.port,
                    "db_paperclip",
                    "brana_ro",
                    "secret-pg-pass",
                    "SELECT 1;",
                    ca_file=self.valid_crt,
                )


class TestN21KeycloakVerifiedHttps(unittest.TestCase):
    """Testy nálezu N21: ověřené HTTPS/TLS a zákaz plaintext HTTP ke Keycloaku."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.tmp_path = Path(cls._tmp.name)
        cls.novy_zam = _load_module("novy_zamestnanec_n21", NOVY_ZAM_PATH)
        cls.muj_profil = _load_module("polarita_muj_profil_n21", MUJ_PROFIL_PATH)
        cls.nasad_profil = _load_module("nasad_muj_profil_n21", NASAD_PROFIL_PATH)
        cls.kc_crt, cls.kc_key = _generate_self_signed_cert(
            cls.tmp_path,
            "kc_valid",
            "localhost",
            "DNS:localhost,IP:127.0.0.1",
        )
        cls.wrong_ca_crt, _ = _generate_self_signed_cert(
            cls.tmp_path,
            "kc_other_ca",
            "other.ca.test",
            "DNS:other.ca.test",
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_no_hardcoded_plaintext_keycloak_ip_and_https_defaults(self) -> None:
        for path in (NOVY_ZAM_PATH, MUJ_PROFIL_PATH, NASAD_PROFIL_PATH):
            src = path.read_text(encoding="utf-8")
            self.assertNotIn("10.239.32.11", src, f"{path.name} nesmí obsahovat plaintext IP 10.239.32.11")
        for mod in (self.novy_zam, self.muj_profil, self.nasad_profil):
            self.assertTrue(mod.DEFAULT_KEYCLOAK_URL.startswith("https://"))
            ctx = mod.build_keycloak_ssl_context(ca_file=str(self.kc_crt))
            self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(ctx.check_hostname)

    def test_plaintext_non_loopback_http_keycloak_url_is_rejected(self) -> None:
        bad_urls = [
            "http://10.239.32.11:8080",
            "http://auth.polarita.cz",
            "http://keycloak-test:8080",
            "ftp://auth.polarita.cz",
        ]
        for mod in (self.novy_zam, self.muj_profil, self.nasad_profil):
            for bad in bad_urls:
                with self.subTest(module=mod.__name__, url=bad):
                    with self.assertRaises(ValueError):
                        mod.open_keycloak_connection(bad)

    def test_https_keycloak_verifies_server_cert_and_rejects_untrusted(self) -> None:
        class _KcHandler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                payload = json.dumps({"access_token": "tok-verified-https"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self) -> None:  # noqa: N802
                payload = json.dumps([{"id": "u-1", "email": "jan.novak@polarita.cz"}]).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, fmt: str, *args) -> None:  # noqa: ANN002
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _KcHandler)
        tls_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls_ctx.load_cert_chain(str(self.kc_crt), str(self.kc_key))
        srv.socket = tls_ctx.wrap_socket(srv.socket, server_side=True)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = f"https://127.0.0.1:{port}"
            with patch.object(self.muj_profil, "get_iam_secret", return_value="test-secret"):
                tok = self.muj_profil.kc_token(base_url=url, ca_file=str(self.kc_crt))
                self.assertEqual(tok, "tok-verified-https")
                users = self.muj_profil.kc_api(tok, "GET", "/users", base_url=url, ca_file=str(self.kc_crt))
                self.assertEqual(users[0]["id"], "u-1")

                with self.assertRaises(ssl.SSLCertVerificationError):
                    self.muj_profil.kc_token(base_url=url, ca_file=str(self.wrong_ca_crt))

            with patch.object(self.novy_zam.subprocess, "check_output", return_value="test-secret\n"):
                tok2 = self.novy_zam.kc_token(base_url=url, ca_file=str(self.kc_crt))
                self.assertEqual(tok2, "tok-verified-https")
                with self.assertRaises(ssl.SSLCertVerificationError):
                    self.novy_zam.kc_token(base_url=url, ca_file=str(self.wrong_ca_crt))
        finally:
            srv.shutdown()
            srv.server_close()


class _FakeZulipStateServer:
    """Stavový loopback mock Zulip REST API pro end-to-end testy N22."""

    def __init__(self) -> None:
        self.users: dict[int, dict] = {}
        self.next_id = 100
        self.requests: list[tuple[str, str, dict]] = []
        state = self

        class _Handler(BaseHTTPRequestHandler):
            def _reply(self, code: int, body: dict) -> None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _read_form(self) -> dict[str, str]:
                parsed = urlparse(self.path)
                params = {k: v[-1] for k, v in parse_qs(parsed.query).items()}
                length = int(self.headers.get("Content-Length", "0"))
                if length > 0:
                    raw_body = self.rfile.read(length).decode("utf-8")
                    for k, v in parse_qs(raw_body).items():
                        params[k] = v[-1]
                return params

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                state.requests.append(("GET", parsed.path, {}))
                if parsed.path == "/api/v1/users":
                    self._reply(200, {"result": "success", "members": list(state.users.values())})
                    return
                self._reply(404, {"result": "error", "msg": "not found"})

            def do_POST(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                form = self._read_form()
                state.requests.append(("POST", parsed.path, form))
                if parsed.path == "/api/v1/users":
                    uid = state.next_id
                    state.next_id += 1
                    state.users[uid] = {
                        "user_id": uid,
                        "email": form["email"],
                        "delivery_email": form["email"],
                        "full_name": form.get("full_name", form["email"]),
                        "is_active": True,
                        "role": 400,
                        "streams": [],
                    }
                    self._reply(200, {"result": "success", "user_id": uid})
                    return
                if parsed.path.startswith("/api/v1/users/") and parsed.path.endswith("/reactivate"):
                    uid = int(parsed.path.split("/")[4])
                    state.users[uid]["is_active"] = True
                    self._reply(200, {"result": "success"})
                    return
                if parsed.path == "/api/v1/users/me/subscriptions":
                    principals = json.loads(form["principals"])
                    subs = [s["name"] for s in json.loads(form["subscriptions"])]
                    for u in state.users.values():
                        if u["email"] in principals:
                            for s in subs:
                                if s not in u["streams"]:
                                    u["streams"].append(s)
                    self._reply(200, {"result": "success"})
                    return
                self._reply(404, {"result": "error", "msg": "not found"})

            def do_PATCH(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                form = self._read_form()
                state.requests.append(("PATCH", parsed.path, form))
                if parsed.path.startswith("/api/v1/users/"):
                    uid = int(parsed.path.split("/")[4])
                    if "role" in form:
                        state.users[uid]["role"] = int(form["role"])
                    self._reply(200, {"result": "success"})
                    return
                self._reply(404, {"result": "error", "msg": "not found"})

            def do_DELETE(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                form = self._read_form()
                state.requests.append(("DELETE", parsed.path, form))
                if parsed.path == "/api/v1/users/me/subscriptions":
                    principals = json.loads(form["principals"])
                    subs = set(json.loads(form["subscriptions"]))
                    for u in state.users.values():
                        if u["email"] in principals:
                            u["streams"] = [s for s in u["streams"] if s not in subs]
                    self._reply(200, {"result": "success"})
                    return
                if parsed.path.startswith("/api/v1/users/"):
                    uid = int(parsed.path.split("/")[4])
                    state.users[uid]["is_active"] = False
                    self._reply(200, {"result": "success"})
                    return
                self._reply(404, {"result": "error", "msg": "not found"})

            def log_message(self, fmt: str, *args) -> None:  # noqa: ANN002
                return

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._srv.server_address[1]
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)

    def __enter__(self) -> "_FakeZulipStateServer":
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._srv.shutdown()
        self._srv.server_close()
        self._thread.join(timeout=2.0)


class TestN22ZulipLifecycleSync(unittest.TestCase):
    """Testy nálezu N22: přesun z vedení odebere roli/kanály, návrat reaktivuje účet a obnoví práva."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.novy_zam = _load_module("novy_zamestnanec_n22", NOVY_ZAM_PATH)

    def test_django_shell_sync_script_compiles_cleanly(self) -> None:
        script = self.novy_zam.build_zulip_sync_shell_script(
            email="test.identita@polarita.cz",
            kancelar="14-elektro-revize",
            full_name="Test Identita",
            create_if_missing=True,
            reactivate=True,
        )
        compile(script, "<zulip-sync>", "exec")
        # N22 (Zulip 13.3): do_reactivate_user je v zerver.actions.create_user, do_change_user_role vyžaduje notify=.
        self.assertIn("from zerver.actions.create_user import do_create_user, do_reactivate_user", script)
        self.assertIn("from zerver.actions.users import do_change_user_role", script)
        self.assertNotIn("from zerver.actions.users import do_change_user_role, do_reactivate_user", script)
        self.assertIn("do_change_user_role(u, target_role, acting_user=None, notify=False)", script)
        self.assertIn("bulk_remove_subscriptions", script)
        self.assertIn("bulk_add_subscriptions", script)

    def test_full_lifecycle_nastup_presun_odchod_navrat_syncs_zulip(self) -> None:
        email = "jan.testovy@polarita.cz"
        kc_user = {
            "id": "kc-u-1",
            "username": email,
            "email": email,
            "firstName": "Jan",
            "lastName": "Testový",
            "enabled": True,
            "requiredActions": [],
            "attributes": {
                "employee_id": ["1055"],
                "branch_id": ["CZ-101"],
                "employment_type": ["EMP"],
            },
        }
        kc_groups = {
            "g-11": {"id": "g-11", "name": "11-vedeni", "path": "/kancelare/11-vedeni"},
            "g-14": {"id": "g-14", "name": "14-elektro-revize", "path": "/kancelare/14-elektro-revize"},
            "g-16": {"id": "g-16", "name": "16-finance-kancelar", "path": "/kancelare/16-finance-kancelar"},
        }
        user_group_ids: set[str] = set()
        logouts = {"count": 0}

        def fake_kc_req(_tok: str, method: str, path: str, data=None, ok_codes=(200, 201, 204)):
            if method == "GET" and path.startswith("/admin/realms/polarita/users?"):
                return [dict(kc_user)]
            if method == "PUT" and path == "/admin/realms/polarita/users/kc-u-1":
                kc_user.update(data)
                return None
            if method == "GET" and path == "/admin/realms/polarita/groups?briefRepresentation=false":
                return [{"id": "g-root", "name": "kancelare"}]
            if method == "GET" and path == "/admin/realms/polarita/groups/g-root/children":
                return list(kc_groups.values())
            if method == "GET" and path == "/admin/realms/polarita/users/kc-u-1/groups":
                return [kc_groups[gid] for gid in sorted(user_group_ids)]
            if method == "PUT" and path.startswith("/admin/realms/polarita/users/kc-u-1/groups/"):
                user_group_ids.add(path.rsplit("/", 1)[-1])
                return None
            if method == "DELETE" and path.startswith("/admin/realms/polarita/users/kc-u-1/groups/"):
                user_group_ids.discard(path.rsplit("/", 1)[-1])
                return None
            if method == "POST" and path == "/admin/realms/polarita/users/kc-u-1/logout":
                logouts["count"] += 1
                return None
            if method == "GET" and path == "/admin/realms/polarita/users/kc-u-1/credentials":
                return [{"id": "cred-1", "type": "webauthn"}]
            if method == "DELETE" and path.startswith("/admin/realms/polarita/users/kc-u-1/credentials/"):
                return None
            raise AssertionError(f"Neočekávané KC volání: {method} {path}")

        with _FakeZulipStateServer() as zulip_srv:
            zclient = self.novy_zam.ZulipRestClient(
                f"http://127.0.0.1:{zulip_srv.port}",
                "admin@polarita.cz",
                "fake-zulip-key",
            )
            with patch.object(self.novy_zam, "kc_req", side_effect=fake_kc_req), \
                    patch.object(self.novy_zam, "load_profil_module", return_value=None), \
                    patch.object(self.novy_zam, "PROFIL_DB_PATH", Path("/nonexistent/state.db")):

                # 1. Nástup do vedení (11-vedeni) -> ROLE_REALM_OWNER (100) + kanál 11-vedeni
                self.novy_zam.do_nastup(
                    "tok",
                    argparse.Namespace(
                        cislo="1055", jmeno="Jan", prijmeni="Testový",
                        kancelar="11-vedeni", pobocka="CZ-101", typ="EMP",
                        email=email, dry_run=False,
                    ),
                    zulip_client=zclient,
                )
                u = zulip_srv.users[100]
                self.assertTrue(u["is_active"])
                self.assertEqual(u["role"], 100)
                self.assertEqual(set(u["streams"]), {"11-vedeni", "general"})

                # 2. Přesun z vedení do 14-elektro-revize -> role revokována na 400 + odebrán kanál 11-vedeni
                self.novy_zam.do_presun(
                    "tok",
                    argparse.Namespace(email=email, kancelar="14-elektro-revize"),
                    zulip_client=zclient,
                )
                self.assertEqual(u["role"], 400)
                self.assertNotIn("11-vedeni", u["streams"])
                self.assertEqual(set(u["streams"]), {"14-elektro-a-zakazky", "general"})
                self.assertEqual(user_group_ids, {"g-14"})
                self.assertGreaterEqual(logouts["count"], 1)

                # 3. Odchod -> deaktivace v Keycloaku i v Zulipu
                self.novy_zam.do_odchod("tok", argparse.Namespace(email=email), zulip_client=zclient)
                self.assertFalse(kc_user["enabled"])
                self.assertFalse(u["is_active"])

                # 4. Návrat do 16-finance-kancelar -> POST /api/v1/users/100/reactivate + role 400 + nové kanály
                res_navrat = self.novy_zam.do_navrat(
                    "tok",
                    argparse.Namespace(email=email, kancelar="16-finance-kancelar", pobocka="", typ=""),
                    zulip_client=zclient,
                )
                self.assertTrue(kc_user["enabled"])
                self.assertIn("webauthn-register", kc_user["requiredActions"])
                self.assertTrue(u["is_active"])
                self.assertEqual(u["role"], 400)
                self.assertNotIn("14-elektro-a-zakazky", u["streams"])
                self.assertEqual(set(u["streams"]), {"16-finance-a-kancelar", "general"})
                self.assertTrue(res_navrat["zulip"]["reactivated"])
                reactivate_calls = [
                    r for r in zulip_srv.requests if r[0] == "POST" and r[1] == "/api/v1/users/100/reactivate"
                ]
                self.assertEqual(len(reactivate_calls), 1)

                # 5. Opakovaný idempotentní návrat již aktivního uživatele nevolá znovu /reactivate
                res_navrat_2 = self.novy_zam.do_navrat(
                    "tok",
                    argparse.Namespace(email=email, kancelar="16-finance-kancelar", pobocka="", typ=""),
                    zulip_client=zclient,
                )
                self.assertFalse(res_navrat_2["zulip"]["reactivated"])
                reactivate_calls_after = [
                    r for r in zulip_srv.requests if r[0] == "POST" and r[1] == "/api/v1/users/100/reactivate"
                ]
                self.assertEqual(len(reactivate_calls_after), 1)

    def test_x07_contractor_presun_group_exclusivity_and_downgrade_to_sub(self) -> None:
        """X07: Přesun externisty bez schválení nesmí přidat interní kancelář; přechod EMP -> SUB odebere kancelář i Zulip."""
        email = "sub.audit@polarita.cz"
        kc_user = {
            "id": "kc-x07",
            "username": email,
            "email": email,
            "firstName": "Sub",
            "lastName": "Audit",
            "enabled": True,
            "attributes": {
                "employee_id": ["8202"],
                "branch_id": ["CZ-101"],
                "employment_type": ["SUB"],
            },
        }
        kc_groups = {
            "g-sub": {"id": "g-sub", "name": "sub-externi", "path": "/partneri/sub-externi"},
            "g-14": {"id": "g-14", "name": "14-elektro-revize", "path": "/kancelare/14-elektro-revize"},
        }
        user_group_ids: set[str] = {"g-sub"}

        def fake_kc_req(_tok: str, method: str, path: str, data=None, ok_codes=(200, 201, 204)):
            if method == "GET" and path.startswith("/admin/realms/polarita/users?"):
                return [json.loads(json.dumps(kc_user))]
            if method == "PUT" and path == "/admin/realms/polarita/users/kc-x07":
                kc_user.update(data)
                return None
            if method == "GET" and path == "/admin/realms/polarita/groups?briefRepresentation=false":
                return [{"id": "g-root-k", "name": "kancelare"}, {"id": "g-root-p", "name": "partneri"}]
            if method == "GET" and path == "/admin/realms/polarita/groups/g-root-k/children":
                return [kc_groups["g-14"]]
            if method == "GET" and path == "/admin/realms/polarita/groups/g-root-p/children":
                return [kc_groups["g-sub"]]
            if method == "GET" and path == "/admin/realms/polarita/users/kc-x07/groups":
                return [kc_groups[gid] for gid in sorted(user_group_ids)]
            if method == "PUT" and path.startswith("/admin/realms/polarita/users/kc-x07/groups/"):
                user_group_ids.add(path.rsplit("/", 1)[-1])
                return None
            if method == "DELETE" and path.startswith("/admin/realms/polarita/users/kc-x07/groups/"):
                user_group_ids.discard(path.rsplit("/", 1)[-1])
                return None
            if method == "POST" and path == "/admin/realms/polarita/users/kc-x07/logout":
                return None
            raise AssertionError(f"Neočekávané KC volání: {method} {path}")

        with _FakeZulipStateServer() as zulip_srv:
            zclient = self.novy_zam.ZulipRestClient(
                f"http://127.0.0.1:{zulip_srv.port}",
                "admin@polarita.cz",
                "fake-zulip-key",
            )
            with patch.object(self.novy_zam, "kc_req", side_effect=fake_kc_req):
                # 1. Externista bez --typ -> odmítnuto, skupina beze změny.
                with self.assertRaises(ValueError):
                    self.novy_zam.do_presun(
                        "tok",
                        argparse.Namespace(email=email, kancelar="14-elektro-revize"),
                        zulip_client=zclient,
                    )
                self.assertEqual(user_group_ids, {"g-sub"})

                # 2. Výslovně schválený převod SUB -> EMP: odebere /partneri/sub-externi, přidá /kancelare/14-elektro-revize a založí Zulip.
                res_emp = self.novy_zam.do_presun(
                    "tok",
                    argparse.Namespace(email=email, kancelar="14-elektro-revize", typ="EMP"),
                    zulip_client=zclient,
                )
                self.assertEqual(user_group_ids, {"g-14"})
                self.assertEqual(kc_user["attributes"]["employment_type"], ["EMP"])
                self.assertEqual(res_emp["removed_groups"], ["/partneri/sub-externi"])
                self.assertTrue(zulip_srv.users[100]["is_active"])

                # 3. Přechod zpět EMP -> SUB: odebere /kancelare/14-elektro-revize, přiřadí /partneri/sub-externi a deaktivuje Zulip.
                res_sub = self.novy_zam.do_presun(
                    "tok",
                    argparse.Namespace(email=email, kancelar="", typ="SUB"),
                    zulip_client=zclient,
                )
                self.assertEqual(user_group_ids, {"g-sub"})
                self.assertEqual(kc_user["attributes"]["employment_type"], ["SUB"])
                self.assertEqual(res_sub["group_path"], "/partneri/sub-externi")
                self.assertEqual(res_sub["removed_groups"], ["/kancelare/14-elektro-revize"])
                self.assertFalse(zulip_srv.users[100]["is_active"])


if __name__ == "__main__":
    unittest.main()
