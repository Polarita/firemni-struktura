#!/usr/bin/env python3
"""Sdílený čistě-Python klient PostgreSQL s povinným TLS (verify-full) a plným SCRAM-SHA-256.

Nulové externí závislosti (pouze standardní knihovna Pythonu 3). Nahrazuje
duplicitní neověřované PG klienty v:
  - polarita-agent-brana.py
  - polarita-watchdog.py
  - polarita-akademie-bridge.py
  - kokpit_hlas.py

Bezpečnostní záruky (nález N20):
  1. Povinné TLS (SSLRequest): při odmítnutí TLS serverem okamžitě selže (žádný downgrade).
  2. Ověření certifikátu `verify-full`: `ssl.CERT_REQUIRED`, `check_hostname = True`,
     minimálně TLS 1.2, důvěryhodný CA bundle (`ca_file` / `POLARITA_PG_CA_FILE` /
     `/srv/polarita/infra/postgres-test/ca.crt` / systémové CA) a kontrola SAN/hostname
     (`server_hostname` / `POLARITA_PG_SERVER_HOSTNAME` / `host`).
  3. Plná vzájemná autentizace SCRAM-SHA-256 (RFC 5802 / RFC 7677):
     - odmítá ne-SCRAM metody (cleartext, MD5 apod.),
     - kontroluje prefix `client_nonce` v `server_nonce` a minimální počet iterací (>= 4096),
     - vypočítá `expected_server_signature = HMAC(ServerKey, AuthMessage)` a ověří `v=<base64>`
       ze server-final zprávy pomocí konstantního `hmac.compare_digest`,
     - odmítne `AuthenticationOk` bez předchozího ověřeného `ServerSignature`.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping
import hashlib
import hmac
import json
import os
from pathlib import Path
import socket
import ssl
import struct
from typing import Any

DEFAULT_PG_CA_FILE = "/srv/polarita/infra/postgres-test/ca.crt"
DEFAULT_PG_MIN_SCRAM_ITERATIONS = 4096
SSL_REQUEST_CODE = 80877103
PROTOCOL_VERSION_3_0 = 196608


class PgClientError(RuntimeError):
    """Obecná chyba sdíleného PostgreSQL klienta."""


class PgTlsError(PgClientError):
    """Chyba TLS vyjednávání nebo konfigurace CA pro PostgreSQL."""


class AuthenticationError(PgClientError):
    """Chyba SCRAM-SHA-256 autentizace nebo nesoulad ServerSignature."""


def resolve_ca_file(ca_file: str | Path | None = None) -> str | None:
    """Vyhodnotí cestu k důvěryhodnému CA certifikátu (explicitní -> env -> výchozí PG CA -> systémové CA)."""
    if ca_file is not None and str(ca_file).strip():
        candidate = Path(ca_file)
        if not candidate.is_file():
            raise PgTlsError(f"Zadaný CA certifikát PostgreSQL neexistuje: {candidate}")
        return str(candidate)

    env_ca = os.environ.get("POLARITA_PG_CA_FILE", "").strip()
    if env_ca:
        candidate = Path(env_ca)
        if not candidate.is_file():
            raise PgTlsError(f"CA certifikát z POLARITA_PG_CA_FILE neexistuje: {candidate}")
        return str(candidate)

    default_ca = Path(DEFAULT_PG_CA_FILE)
    if default_ca.is_file():
        return str(default_ca)

    return None


def resolve_server_hostname(host: str, server_hostname: str | None = None) -> str:
    """Určí očekávaný DNS/IP SAN název serveru pro TLS hostname verification."""
    if server_hostname is not None and str(server_hostname).strip():
        return str(server_hostname).strip()
    env_hostname = os.environ.get("POLARITA_PG_SERVER_HOSTNAME", "").strip()
    if env_hostname:
        return env_hostname
    return host


def create_pg_ssl_context(ca_file: str | Path | None = None) -> ssl.SSLContext:
    """Vytvoří přísný TLS kontext (`verify-full`: CERT_REQUIRED + check_hostname=True)."""
    resolved_ca = resolve_ca_file(ca_file)
    ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=resolved_ca)
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def _escape_scram_username(user: str) -> str:
    return user.replace("=", "=3D").replace(",", "=2C")


def _parse_scram_attributes(text: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    if not text:
        return attrs
    for item in text.split(","):
        if "=" not in item:
            raise AuthenticationError(f"Neplatná SCRAM položka ze serveru: {item!r}")
        key, val = item.split("=", 1)
        if not key or key in attrs:
            raise AuthenticationError(f"Duplicitní nebo prázdný SCRAM atribut: {key!r}")
        attrs[key] = val
    return attrs


def _parse_pg_error(body: bytes) -> str:
    fields: dict[str, str] = {}
    for part in body.split(b"\x00"):
        if not part:
            continue
        code = chr(part[0])
        fields[code] = part[1:].decode("utf-8", errors="replace")
    msg = fields.get("M") or body.decode("utf-8", errors="replace")
    sqlstate = fields.get("C")
    detail = fields.get("D")
    out = f"[{sqlstate}] {msg}" if sqlstate else msg
    if detail:
        out = f"{out} ({detail})"
    return out


def pg_query_scalar(
    host: str,
    port: int,
    db: str,
    user: str,
    password: str,
    sql: str,
    timeout: float = 5.0,
    *,
    ca_file: str | Path | None = None,
    server_hostname: str | None = None,
    ssl_context: ssl.SSLContext | None = None,
    min_iterations: int = DEFAULT_PG_MIN_SCRAM_ITERATIONS,
) -> str | None:
    """Provede jeden SQL dotaz přes ověřené TLS (verify-full) a SCRAM-SHA-256 a vrátí 1. sloupec 1. řádku."""
    if not host or not str(host).strip():
        raise PgClientError("Chybí hostitel PostgreSQL.")
    if min_iterations < DEFAULT_PG_MIN_SCRAM_ITERATIONS:
        raise ValueError(f"min_iterations musí být alespoň {DEFAULT_PG_MIN_SCRAM_ITERATIONS}.")

    expected_hostname = resolve_server_hostname(str(host).strip(), server_hostname)
    if ssl_context is not None:
        if ssl_context.verify_mode != ssl.CERT_REQUIRED or not ssl_context.check_hostname:
            raise PgTlsError("Dodaný SSLContext musí vyžadovat CERT_REQUIRED i check_hostname=True.")
        ctx = ssl_context
    else:
        ctx = create_pg_ssl_context(ca_file=ca_file)

    raw_sock = socket.create_connection((host, int(port)), timeout=timeout)
    try:
        raw_sock.settimeout(timeout)
        raw_sock.sendall(struct.pack("!II", 8, SSL_REQUEST_CODE))
        ssl_reply = raw_sock.recv(1)
        if ssl_reply != b"S":
            raise PgTlsError(f"PostgreSQL odmítl TLS spojení (odpověď SSLRequest: {ssl_reply!r}).")
        sock = ctx.wrap_socket(raw_sock, server_hostname=expected_hostname)
    except Exception:
        raw_sock.close()
        raise

    def recv_exact(n: int) -> bytes:
        if n < 0:
            raise PgClientError(f"Neplatná délka zprávy PostgreSQL: {n}")
        buf = bytearray()
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise EOFError("PostgreSQL ukončil spojení.")
            buf.extend(chunk)
        return bytes(buf)

    def read_msg() -> tuple[bytes, bytes]:
        mtype = recv_exact(1)
        (mlen,) = struct.unpack("!I", recv_exact(4))
        if mlen < 4:
            raise PgClientError(f"Poškozená hlavička PostgreSQL zprávy (délka {mlen}).")
        return mtype, recv_exact(mlen - 4)

    def send_msg(mtype: bytes, payload: bytes) -> None:
        sock.sendall(mtype + struct.pack("!I", len(payload) + 4) + payload)

    try:
        startup = (
            struct.pack("!I", PROTOCOL_VERSION_3_0)
            + f"user\x00{user}\x00database\x00{db}\x00\x00".encode("utf-8")
        )
        sock.sendall(struct.pack("!I", len(startup) + 4) + startup)

        client_nonce = base64.b64encode(os.urandom(18)).decode("ascii")
        client_first_bare = f"n={_escape_scram_username(user)},r={client_nonce}"
        scram_started = False
        expected_server_sig: bytes | None = None
        server_verified = False
        auth_ok = False

        while True:
            mtype, body = read_msg()
            if mtype == b"R":
                if len(body) < 4:
                    raise AuthenticationError("Neúplná autentizační zpráva PostgreSQL.")
                (auth_type,) = struct.unpack("!I", body[:4])
                if auth_type == 10:
                    mechs = [m.decode("ascii", errors="replace") for m in body[4:].split(b"\x00") if m]
                    if "SCRAM-SHA-256" not in mechs:
                        raise AuthenticationError(
                            f"PostgreSQL nenabídl SCRAM-SHA-256 (nabídnuto: {mechs!r})."
                        )
                    client_first = f"n,,{client_first_bare}".encode("utf-8")
                    payload = b"SCRAM-SHA-256\x00" + struct.pack("!I", len(client_first)) + client_first
                    send_msg(b"p", payload)
                    scram_started = True
                elif auth_type == 11:
                    if not scram_started:
                        raise AuthenticationError("Neočekávaná zpráva SCRAM server-first před inicializací.")
                    server_first = body[4:].decode("utf-8")
                    parts = _parse_scram_attributes(server_first)
                    server_nonce = parts.get("r", "")
                    salt_b64 = parts.get("s", "")
                    iter_raw = parts.get("i", "")

                    if not server_nonce.startswith(client_nonce) or len(server_nonce) <= len(client_nonce):
                        raise AuthenticationError(
                            "SCRAM server nonce nezačíná klientským nonce nebo neobsahuje entropii serveru."
                        )
                    try:
                        iterations = int(iter_raw)
                    except ValueError as exc:
                        raise AuthenticationError(f"Neplatný počet SCRAM iterací: {iter_raw!r}") from exc
                    if iterations < min_iterations:
                        raise AuthenticationError(
                            f"Nedostatečný počet SCRAM iterací ({iterations} < {min_iterations})."
                        )
                    try:
                        salt = base64.b64decode(salt_b64, validate=True)
                    except (binascii.Error, ValueError) as exc:
                        raise AuthenticationError("Neplatná base64 sůl v SCRAM server-first.") from exc
                    if not salt:
                        raise AuthenticationError("Prázdná sůl v SCRAM server-first.")

                    salted = hashlib.pbkdf2_hmac(
                        "sha256",
                        password.encode("utf-8"),
                        salt,
                        iterations,
                    )
                    client_key = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
                    stored_key = hashlib.sha256(client_key).digest()
                    server_key = hmac.new(salted, b"Server Key", hashlib.sha256).digest()

                    cf_wo_proof = f"c=biws,r={server_nonce}"
                    auth_msg = f"{client_first_bare},{server_first},{cf_wo_proof}".encode("utf-8")
                    client_sig = hmac.new(stored_key, auth_msg, hashlib.sha256).digest()
                    proof = bytes(a ^ b for a, b in zip(client_key, client_sig))
                    expected_server_sig = hmac.new(server_key, auth_msg, hashlib.sha256).digest()

                    send_msg(
                        b"p",
                        f"{cf_wo_proof},p={base64.b64encode(proof).decode('ascii')}".encode("utf-8"),
                    )
                elif auth_type == 12:
                    if expected_server_sig is None:
                        raise AuthenticationError("Neočekávaná zpráva SCRAM server-final bez výzvy.")
                    server_final = body[4:].decode("utf-8")
                    parts = _parse_scram_attributes(server_final)
                    if "e" in parts:
                        raise AuthenticationError(f"SCRAM server-final vrátil chybu: {parts['e']}")
                    v_b64 = parts.get("v", "")
                    if not v_b64:
                        raise AuthenticationError("SCRAM server-final neobsahuje povinný podpis serveru (v=).")
                    try:
                        received_sig = base64.b64decode(v_b64, validate=True)
                    except (binascii.Error, ValueError) as exc:
                        raise AuthenticationError("Neplatné base64 kódování SCRAM ServerSignature (v=).") from exc
                    if not hmac.compare_digest(received_sig, expected_server_sig):
                        raise AuthenticationError(
                            "Ověření SCRAM-SHA-256 ServerSignature selhalo — identita serveru neodpovídá."
                        )
                    server_verified = True
                elif auth_type == 0:
                    if not server_verified:
                        raise AuthenticationError(
                            "PostgreSQL dokončil autentizaci bez ověřeného SCRAM-SHA-256 ServerSignature."
                        )
                    auth_ok = True
                else:
                    raise AuthenticationError(
                        f"Nepodporovaný nebo nebezpečný typ PG autentizace: {auth_type} (vyžadován SCRAM-SHA-256)."
                    )
            elif mtype == b"Z":
                if not (auth_ok and server_verified):
                    raise AuthenticationError(
                        "PostgreSQL přešel do ReadyForQuery bez dokončeného SCRAM-SHA-256 ověření."
                    )
                break
            elif mtype == b"E":
                raise AuthenticationError(f"PG chyba při přihlášení: {_parse_pg_error(body)}")

        send_msg(b"Q", sql.encode("utf-8") + b"\x00")
        result: str | None = None
        while True:
            mtype, body = read_msg()
            if mtype == b"D" and result is None:
                (ncols,) = struct.unpack("!H", body[:2])
                if ncols >= 1:
                    (col_len,) = struct.unpack("!i", body[2:6])
                    if col_len >= 0:
                        result = body[6 : 6 + col_len].decode("utf-8")
            elif mtype == b"Z":
                break
            elif mtype == b"E":
                raise PgClientError(f"PG chyba dotazu: {_parse_pg_error(body)}")

        send_msg(b"X", b"")
        return result
    finally:
        sock.close()


def pg_query_scalar_from_creds(
    creds: Mapping[str, Any],
    sql: str,
    timeout: float = 10.0,
) -> str | None:
    """Provede skalární dotaz s parametry z `brana-creds` (včetně volitelného CA a server_hostname)."""
    host = creds.get("pg_ro_host")
    pw = creds.get("pg_ro_password")
    if not host or not pw:
        raise PgClientError("Chybí konfigurace PG připojení (pg_ro_host / pg_ro_password).")
    return pg_query_scalar(
        host=str(host),
        port=int(creds.get("pg_ro_port", 5432)),
        db=str(creds.get("pg_ro_db", "db_paperclip")),
        user=str(creds.get("pg_ro_user", "brana_ro")),
        password=str(pw),
        sql=sql,
        timeout=timeout,
        ca_file=creds.get("pg_ro_ca_file"),
        server_hostname=creds.get("pg_ro_server_hostname"),
    )


def pg_query_json_from_creds(
    creds: Mapping[str, Any],
    sql: str,
    timeout: float = 10.0,
) -> list[dict[str, Any]]:
    """Provede dotaz vracející JSON pole (např. `json_agg(...)`) přes sdíleného PG klienta."""
    raw = pg_query_scalar_from_creds(creds, sql, timeout=timeout)
    if not raw:
        return []
    parsed = json.loads(raw)
    return parsed if isinstance(parsed, list) else []
