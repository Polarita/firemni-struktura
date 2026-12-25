#!/usr/bin/env python3
"""Lokální zero-trust transakční SMTP relay + OpenBao loader pro Polarita s.r.o. (POL-303 / POL-309).

Architektura (Pravidlo 1):
- Přihlašovací údaje Forpsi (`info@polarita.cz`) jsou uloženy výhradně v OpenBao KV v2
  (`test/data/stalwart-mx`, role `stalwart-mx-test`) a čtou se pouze do RAM.
- Kontejnery `medusa-test` (`10.239.32.23`) a `akademie-test` (`10.239.32.24`) zůstávají
  bez přístupu k přímému internetu a nikdy nedostanou SMTP heslo.
- Relay přijímá zprávy výhradně z povolených IP na `10.239.32.1:18225`, vynucuje validaci
  příjemců (zákaz testovacích domén), rate-limit, maximální velikost a DMARC/DKIM zarovnání `From`.
"""

from __future__ import annotations

import argparse
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email import policy as email_policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import formatdate, make_msgid, parseaddr
import json
import os
from pathlib import Path
import re
import signal
import smtplib
import socketserver
import ssl
import sys
import threading
import time
from typing import Any

DEFAULT_OPENBAO_BIN_DIR = "/srv/polarita/infra/openbao-test/bin"
DEFAULT_RELAY_HOST = "10.239.32.1"
DEFAULT_RELAY_PORT = 18225
DEFAULT_AUDIT_LOG_PATH = Path("/var/lib/polarita-smtp-relay/audit.jsonl")
DEFAULT_MAX_BYTES = 10 * 1024 * 1024
DEFAULT_MAX_RECIPIENTS = 5
DEFAULT_RATE_LIMIT_MAX = 30
DEFAULT_RATE_LIMIT_WINDOW_S = 3600.0
DEFAULT_UPSTREAM_TIMEOUT_S = 25.0

ALLOWED_CLIENT_IPS: dict[str, str] = {
    "10.239.32.23": "medusa-test",
    "10.239.32.24": "akademie-test",
}

ALLOWED_ENVELOPE_SENDER_DOMAINS: frozenset[str] = frozenset({
    "polarita.cz",
    "polarita.eu",
    "ejpovice.tail6ca0e4.ts.net",
})

_BLOCKED_EXACT_DOMAINS: frozenset[str] = frozenset({
    "polarita.test",
    "localhost",
    "local",
    "invalid",
    "example",
    "example.com",
    "example.org",
    "example.net",
})
_BLOCKED_DOMAIN_SUFFIXES: tuple[str, ...] = (
    ".polarita.test",
    ".ts.net",
    ".local",
    ".localdomain",
    ".invalid",
    ".example",
    ".test",
    ".localhost",
)

EMAIL_RE = re.compile(r"^[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+$")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_DOMAIN_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


class SmtpRelayError(RuntimeError):
    """Obecná chyba SMTP relaye nebo OpenBao konfigurace."""


class SmtpValidationError(SmtpRelayError):
    """Odmítnutí zprávy pro porušení RFC/bezpečnostní politiky (včetně SMTP kódu)."""

    def __init__(self, smtp_code: int, message: str, audit_status: str = "REJECTED_VALIDATION") -> None:
        super().__init__(message)
        self.smtp_code = int(smtp_code)
        self.audit_status = audit_status


@dataclass(frozen=True)
class SmtpRelayConfig:
    user: str
    password: str
    smtp_host: str = "smtp.forpsi.com"
    smtp_port: int = 465
    use_starttls: bool = False
    listen_host: str = DEFAULT_RELAY_HOST
    listen_port: int = DEFAULT_RELAY_PORT
    allowed_clients: Mapping[str, str] = field(default_factory=lambda: dict(ALLOWED_CLIENT_IPS))
    max_bytes: int = DEFAULT_MAX_BYTES
    max_recipients: int = DEFAULT_MAX_RECIPIENTS
    rate_limit_max: int = DEFAULT_RATE_LIMIT_MAX
    rate_limit_window_s: float = DEFAULT_RATE_LIMIT_WINDOW_S
    audit_log_path: Path | None = DEFAULT_AUDIT_LOG_PATH

    def __repr__(self) -> str:
        return (
            f"SmtpRelayConfig(user={self.user!r}, password='[REDACTED]', "
            f"smtp_host={self.smtp_host!r}, smtp_port={self.smtp_port!r}, "
            f"use_starttls={self.use_starttls!r}, listen={self.listen_host}:{self.listen_port})"
        )


def redact_secret(text: str, secret: str) -> str:
    if not secret:
        return text
    return str(text).replace(secret, "[REDACTED]")


def load_forpsi_credentials_from_openbao(bin_dir: str = DEFAULT_OPENBAO_BIN_DIR) -> dict[str, str]:
    """Načte ostré Forpsi SMTP/IMAP údaje výhradně do RAM z OpenBao (`test/data/stalwart-mx`)."""
    if bin_dir not in sys.path:
        sys.path.insert(0, bin_dir)
    import pristupy as p  # type: ignore

    if (p.WORK / "uzamceno").exists() or not (p.VAULT / "inicializovano").exists():
        raise SmtpRelayError("OpenBao trezor není odemčený a inicializovaný.")

    p.HTTP = p.build_opener(
        p.ProxyHandler({}),
        p.HTTPSHandler(context=ssl.create_default_context(cafile=str(p.WORK / "ca.crt"))),
    )
    manager = p.login(p.recover("bao-sprava"))
    try:
        with p.relace(p.credentials("stalwart-mx-test", manager)) as mx_tok:
            res = p.request("GET", "test/data/stalwart-mx", None, mx_tok)
            data = (res.get("data") or {}).get("data") or {}
    finally:
        try:
            p.request("POST", "auth/token/revoke-self", {}, manager)
        except Exception:
            pass

    user = str(data.get("forpsi_mail_user") or "").strip()
    password = str(data.get("forpsi_mail_pass") or "")
    imap_host = str(data.get("forpsi_imap_host") or "imap.forpsi.com").strip()
    imap_port_raw = str(data.get("forpsi_imap_port") or "993").strip()
    smtp_host = str(data.get("forpsi_smtp_host") or "smtp.forpsi.com").strip()
    smtp_port_raw = str(data.get("forpsi_smtp_port") or "465").strip()
    send_mode = str(data.get("forpsi_send_mode") or "draft_approval").strip().lower()

    if not user or "@" not in user:
        raise SmtpRelayError("V OpenBao test/data/stalwart-mx chybí platný forpsi_mail_user.")
    if not password:
        raise SmtpRelayError("V OpenBao test/data/stalwart-mx chybí forpsi_mail_pass.")
    try:
        smtp_port = int(smtp_port_raw)
        imap_port = int(imap_port_raw)
    except ValueError as exc:
        raise SmtpRelayError("V OpenBao test/data/stalwart-mx jsou neplatné porty IMAP/SMTP.") from exc
    if not (1 <= smtp_port <= 65535) or not (1 <= imap_port <= 65535):
        raise SmtpRelayError("Porty IMAP/SMTP v OpenBao jsou mimo rozsah 1..65535.")

    return {
        "FORPSI_MAIL_USER": user,
        "FORPSI_MAIL_PASS": password,
        "FORPSI_IMAP_HOST": imap_host,
        "FORPSI_IMAP_PORT": str(imap_port),
        "FORPSI_SMTP_HOST": smtp_host,
        "FORPSI_SMTP_PORT": str(smtp_port),
        "FORPSI_SEND_MODE": send_mode or "draft_approval",
    }


def build_relay_config_from_openbao(
    bin_dir: str = DEFAULT_OPENBAO_BIN_DIR,
    *,
    listen_host: str | None = None,
    listen_port: int | None = None,
    audit_log_path: Path | None = DEFAULT_AUDIT_LOG_PATH,
) -> SmtpRelayConfig:
    creds = load_forpsi_credentials_from_openbao(bin_dir=bin_dir)
    port = int(creds["FORPSI_SMTP_PORT"])
    host = listen_host or os.environ.get("POLARITA_SMTP_RELAY_HOST", DEFAULT_RELAY_HOST).strip() or DEFAULT_RELAY_HOST
    lport = (
        int(listen_port)
        if listen_port is not None
        else int(os.environ.get("POLARITA_SMTP_RELAY_PORT", str(DEFAULT_RELAY_PORT)).strip() or DEFAULT_RELAY_PORT)
    )
    return SmtpRelayConfig(
        user=creds["FORPSI_MAIL_USER"],
        password=creds["FORPSI_MAIL_PASS"],
        smtp_host=creds["FORPSI_SMTP_HOST"],
        smtp_port=port,
        use_starttls=(port == 587),
        listen_host=host,
        listen_port=lport,
        audit_log_path=audit_log_path,
    )


def _extract_envelope_addr(arg: str, prefix_kw: str) -> str:
    raw = str(arg or "")
    if _CTRL_RE.search(raw):
        raise SmtpValidationError(501, "5.5.2 Control characters forbidden in SMTP command", "REJECTED_INJECTION")
    idx = raw.find(":")
    if idx < 0 or raw[:idx].strip().upper() != prefix_kw.upper():
        raise SmtpValidationError(501, f"5.5.4 Syntax error in {prefix_kw} parameter", "REJECTED_SYNTAX")
    rest = raw[idx + 1 :].strip()
    if rest.startswith("<"):
        end_idx = rest.find(">")
        if end_idx < 0:
            raise SmtpValidationError(501, "5.5.4 Unclosed angle bracket in SMTP path", "REJECTED_SYNTAX")
        inner = rest[1:end_idx].strip()
        tail = rest[end_idx + 1 :].strip()
        # Zabraň podstrčení druhého e-mailu nebo CR/LF za uzavírací '>'
        if any(ch in tail for ch in ("<", ">", "@")):
            raise SmtpValidationError(501, "5.5.4 Invalid ESMTP parameters", "REJECTED_SYNTAX")
        return inner
    parts = rest.split()
    return parts[0] if parts else ""


def parse_mail_from_command(arg: str, *, client_name: str, max_bytes: int) -> tuple[str, int | None]:
    raw = str(arg or "")
    if _CTRL_RE.search(raw):
        raise SmtpValidationError(501, "5.5.2 Control characters forbidden in MAIL FROM", "REJECTED_INJECTION")
    idx = raw.find(":")
    if idx < 0 or raw[:idx].strip().upper() != "FROM":
        raise SmtpValidationError(501, "5.5.4 Syntax error: expected MAIL FROM:<address>", "REJECTED_SYNTAX")
    rest = raw[idx + 1 :].strip()
    declared_size: int | None = None
    if rest.startswith("<"):
        end_idx = rest.find(">")
        if end_idx < 0:
            raise SmtpValidationError(501, "5.5.4 Unclosed bracket in MAIL FROM", "REJECTED_SYNTAX")
        addr = rest[1:end_idx].strip()
        params_str = rest[end_idx + 1 :].strip()
    else:
        tokens = rest.split()
        addr = tokens[0] if tokens else ""
        params_str = " ".join(tokens[1:])

    for param in params_str.split():
        up = param.upper()
        if up.startswith("SIZE="):
            val = up[5:]
            if not val.isdigit():
                raise SmtpValidationError(501, "5.5.4 Invalid SIZE parameter", "REJECTED_SYNTAX")
            declared_size = int(val)
            if declared_size > max_bytes:
                raise SmtpValidationError(552, "5.3.4 Message size exceeds fixed maximum", "REJECTED_SIZE")
        elif up in {"BODY=7BIT", "BODY=8BITMIME", "SMTPUTF8"}:
            continue
        else:
            raise SmtpValidationError(555, "5.5.4 Unsupported MAIL parameter", "REJECTED_SYNTAX")

    clean_sender = validate_sender_envelope(addr, client_name=client_name)
    return clean_sender, declared_size


def _validate_domain_name(domain: str) -> None:
    if not domain or len(domain) > 253:
        raise SmtpValidationError(550, "5.1.1 Invalid domain", "REJECTED_RECIPIENT")
    labels = domain.split(".")
    if len(labels) < 2 or not all(_DOMAIN_LABEL_RE.fullmatch(lbl) for lbl in labels):
        raise SmtpValidationError(550, "5.1.1 Invalid domain syntax", "REJECTED_RECIPIENT")


def is_blocked_recipient_domain(domain: str) -> bool:
    dom = str(domain or "").strip().lower().rstrip(".")
    if not dom:
        return True
    if dom in _BLOCKED_EXACT_DOMAINS:
        return True
    return dom.endswith(_BLOCKED_DOMAIN_SUFFIXES)


def validate_recipient_address(raw_addr: str) -> str:
    if _CTRL_RE.search(str(raw_addr or "")):
        raise SmtpValidationError(501, "5.5.2 Control characters forbidden in recipient", "REJECTED_INJECTION")
    clean = str(raw_addr or "").strip().lower()
    if clean.startswith("<") and clean.endswith(">"):
        clean = clean[1:-1].strip()
    if not EMAIL_RE.fullmatch(clean):
        raise SmtpValidationError(550, "5.1.3 Bad recipient address syntax", "REJECTED_RECIPIENT")
    _, domain = clean.rsplit("@", 1)
    _validate_domain_name(domain)
    if is_blocked_recipient_domain(domain):
        raise SmtpValidationError(
            550,
            "5.1.1 Test or internal recipient domain rejected",
            "REJECTED_BLOCKED_DOMAIN",
        )
    return clean


def validate_sender_envelope(raw_addr: str, *, client_name: str) -> str:
    del client_name
    if _CTRL_RE.search(str(raw_addr or "")):
        raise SmtpValidationError(501, "5.5.2 Control characters forbidden in sender", "REJECTED_INJECTION")
    clean = str(raw_addr or "").strip().lower()
    if clean == "":
        return ""
    if not EMAIL_RE.fullmatch(clean):
        raise SmtpValidationError(550, "5.1.7 Invalid sender address syntax", "REJECTED_SENDER")
    _, domain = clean.rsplit("@", 1)
    if domain not in ALLOWED_ENVELOPE_SENDER_DOMAINS:
        raise SmtpValidationError(550, "5.7.1 Sender domain not allowed", "REJECTED_SENDER")
    return clean


def prepare_outbound_message(
    raw_data: bytes,
    *,
    auth_user: str,
    client_name: str,
    recipients: Sequence[str],
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> tuple[EmailMessage, str]:
    """Ověří tělo zprávy, zabrání hlavičkové injekci a zarovná `From:` na `auth_user` (`polarita.cz`)."""
    if len(raw_data) > max_bytes:
        raise SmtpValidationError(552, "5.3.4 Message size exceeds fixed maximum", "REJECTED_SIZE")
    if not recipients:
        raise SmtpValidationError(503, "5.5.1 Need RCPT TO before DATA", "REJECTED_SYNTAX")
    if b"\x00" in raw_data:
        raise SmtpValidationError(550, "5.7.1 NUL byte forbidden in message", "REJECTED_INJECTION")

    hdr_end = raw_data.find(b"\r\n\r\n")
    if hdr_end < 0:
        hdr_end = raw_data.find(b"\n\n")
    raw_hdr_block = raw_data if hdr_end < 0 else raw_data[:hdr_end]
    if b"\r" in raw_hdr_block.replace(b"\r\n", b""):
        raise SmtpValidationError(550, "5.7.1 Bare CR header injection detected", "REJECTED_INJECTION")

    parsed = BytesParser(policy=email_policy.SMTP).parsebytes(raw_data)

    for hdr_name, hdr_val in parsed.raw_items():
        if "\x00" in hdr_val:
            raise SmtpValidationError(550, f"5.7.1 NUL byte detected in {hdr_name}", "REJECTED_INJECTION")
        unfolded = re.sub(r"\r?\n[ \t]+", " ", hdr_val)
        if "\r" in unfolded or "\n" in unfolded:
            raise SmtpValidationError(550, f"5.7.1 Header injection detected in {hdr_name}", "REJECTED_INJECTION")

    subject = str(parsed.get("Subject") or "").strip()
    if not subject or _CTRL_RE.search(subject):
        raise SmtpValidationError(550, "5.7.1 Invalid or missing Subject header", "REJECTED_CONTENT")

    display_name = {
        "akademie-test": "Polarita Akademie",
        "medusa-test": "Polarita E-shop",
    }.get(client_name, "Polarita s.r.o.")

    orig_reply_to = str(parsed.get("Reply-To") or "").strip()
    _, reply_addr = parseaddr(orig_reply_to)
    reply_addr = reply_addr.strip().lower()
    if reply_addr and EMAIL_RE.fullmatch(reply_addr) and reply_addr.endswith("@polarita.cz"):
        effective_reply_to = reply_addr
    else:
        effective_reply_to = auth_user

    # Vytvoří čistý EmailMessage nebo bezpečně přepíše hlavičky stávající MIME struktury
    for drop_hdr in ("From", "Sender", "Return-Path", "Bcc", "Reply-To"):
        while drop_hdr in parsed:
            del parsed[drop_hdr]

    parsed["From"] = f"{display_name} <{auth_user}>"
    parsed["Reply-To"] = effective_reply_to
    if not parsed.get("Date"):
        parsed["Date"] = formatdate(localtime=True)
    msg_id = str(parsed.get("Message-ID") or "").strip()
    if not msg_id:
        msg_id = make_msgid(domain="polarita.cz")
        parsed["Message-ID"] = msg_id
    if not parsed.get("To"):
        parsed["To"] = ", ".join(recipients)

    return parsed, msg_id


class SlidingWindowRateLimiter:
    """Klouzavý limit odchozích e-mailů podle zdrojové IP."""

    def __init__(self, *, max_count: int = DEFAULT_RATE_LIMIT_MAX, window_s: float = DEFAULT_RATE_LIMIT_WINDOW_S) -> None:
        self.max_count = int(max_count)
        self.window_s = float(window_s)
        self._events: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str, *, now: float | None = None) -> bool:
        ts = time.monotonic() if now is None else float(now)
        cutoff = ts - self.window_s
        with self._lock:
            q = self._events.setdefault(key, deque())
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= self.max_count:
                return False
            q.append(ts)
            return True


def append_audit_event(audit_path: Path | None, event: Mapping[str, Any]) -> None:
    line = json.dumps(dict(event), ensure_ascii=False)
    print(line, flush=True)
    if audit_path is None:
        return
    try:
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(audit_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, (line + "\n").encode("utf-8"))
        finally:
            os.close(fd)
    except OSError as exc:
        print(f"VAROVANI: Zapis audit logu SMTP relaye selhal: {exc}", file=sys.stderr, flush=True)


class _TrackedSMTP_SSL(smtplib.SMTP_SSL):
    """SMTP_SSL zaznamenávající přesný kód a odpověď koncového `DATA` přenosu."""

    last_data_code: int | None = None
    last_data_msg: str = ""

    def data(self, msg: bytes | str) -> tuple[int, bytes]:  # type: ignore[override]
        code, resp = super().data(msg)
        self.last_data_code = int(code)
        self.last_data_msg = (
            resp.decode("utf-8", errors="replace") if isinstance(resp, (bytes, bytearray)) else str(resp)
        ).strip()
        return code, resp


class _TrackedSMTP(smtplib.SMTP):
    """SMTP (STARTTLS) zaznamenávající přesný kód a odpověď koncového `DATA` přenosu."""

    last_data_code: int | None = None
    last_data_msg: str = ""

    def data(self, msg: bytes | str) -> tuple[int, bytes]:  # type: ignore[override]
        code, resp = super().data(msg)
        self.last_data_code = int(code)
        self.last_data_msg = (
            resp.decode("utf-8", errors="replace") if isinstance(resp, (bytes, bytearray)) else str(resp)
        ).strip()
        return code, resp


def _default_upstream_factory(host: str, port: int, *, use_starttls: bool, timeout: float) -> Any:
    ssl_ctx = ssl.create_default_context()
    if use_starttls:
        client = _TrackedSMTP(host, port, timeout=timeout)
        client.ehlo()
        client.starttls(context=ssl_ctx)
        client.ehlo()
        return client
    return _TrackedSMTP_SSL(host, port, context=ssl_ctx, timeout=timeout)


def deliver_via_upstream_smtp(
    config: SmtpRelayConfig,
    msg: EmailMessage,
    *,
    recipients: Sequence[str],
    smtp_factory: Callable[..., Any] | None = None,
    credentials_reloader: Callable[[], dict[str, str]] | None = None,
) -> tuple[int, str, SmtpRelayConfig]:
    """Předá připravenou zprávu přes autentizovaný `smtp.forpsi.com` a ověří `250` z `DATA` fáze."""
    active_cfg = config
    last_exc: Exception | None = None
    for attempt in range(2):
        client = None
        try:
            client = (
                smtp_factory(active_cfg.smtp_host, active_cfg.smtp_port, timeout=DEFAULT_UPSTREAM_TIMEOUT_S)
                if smtp_factory is not None
                else _default_upstream_factory(
                    active_cfg.smtp_host,
                    active_cfg.smtp_port,
                    use_starttls=active_cfg.use_starttls,
                    timeout=DEFAULT_UPSTREAM_TIMEOUT_S,
                )
            )
            client.login(active_cfg.user, active_cfg.password)
            refused = client.send_message(msg, from_addr=active_cfg.user, to_addrs=list(recipients))
            if refused:
                raise SmtpRelayError(f"Upstream SMTP odmítl příjemce ({len(refused)}).")
            data_code = getattr(client, "last_data_code", 250)
            data_msg = str(getattr(client, "last_data_msg", "2.0.0 OK"))
            if data_code is not None and not (200 <= int(data_code) < 300):
                raise SmtpRelayError(f"Upstream DATA nevrátilo 2xx: {data_code}")
            return int(data_code or 250), redact_secret(data_msg, active_cfg.password)[:160], active_cfg
        except smtplib.SMTPAuthenticationError as exc:
            last_exc = exc
            if attempt == 0 and credentials_reloader is not None:
                fresh = credentials_reloader()
                fresh_port = int(fresh.get("FORPSI_SMTP_PORT", active_cfg.smtp_port))
                active_cfg = SmtpRelayConfig(
                    user=fresh["FORPSI_MAIL_USER"],
                    password=fresh["FORPSI_MAIL_PASS"],
                    smtp_host=fresh.get("FORPSI_SMTP_HOST", active_cfg.smtp_host),
                    smtp_port=fresh_port,
                    use_starttls=(fresh_port == 587),
                    listen_host=active_cfg.listen_host,
                    listen_port=active_cfg.listen_port,
                    allowed_clients=active_cfg.allowed_clients,
                    max_bytes=active_cfg.max_bytes,
                    max_recipients=active_cfg.max_recipients,
                    rate_limit_max=active_cfg.rate_limit_max,
                    rate_limit_window_s=active_cfg.rate_limit_window_s,
                    audit_log_path=active_cfg.audit_log_path,
                )
                continue
            break
        except Exception as exc:
            last_exc = exc
            break
        finally:
            if client is not None:
                try:
                    client.quit()
                except Exception:
                    pass

    safe_err = redact_secret(str(last_exc or "Upstream SMTP failed"), active_cfg.password)[:220]
    raise SmtpRelayError(safe_err)


class PolaritaSmtpRelayServer(socketserver.ThreadingTCPServer):
    """Vláknový SMTP server vázaný na interní rozhraní pro `medusa-test` a `akademie-test`."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        config: SmtpRelayConfig,
        *,
        smtp_factory: Callable[..., Any] | None = None,
        credentials_reloader: Callable[[], dict[str, str]] | None = None,
        rate_limiter: SlidingWindowRateLimiter | None = None,
    ) -> None:
        self._config_lock = threading.Lock()
        self.relay_config = config
        self.smtp_factory = smtp_factory
        self.credentials_reloader = credentials_reloader
        self.rate_limiter = rate_limiter or SlidingWindowRateLimiter(
            max_count=config.rate_limit_max,
            window_s=config.rate_limit_window_s,
        )
        super().__init__((config.listen_host, config.listen_port), _SmtpRelayHandler)

    def get_config(self) -> SmtpRelayConfig:
        with self._config_lock:
            return self.relay_config

    def update_config(self, new_cfg: SmtpRelayConfig) -> None:
        with self._config_lock:
            self.relay_config = new_cfg


class _SmtpRelayHandler(socketserver.StreamRequestHandler):
    def _send_line(self, line: str) -> None:
        self.wfile.write((line + "\r\n").encode("ascii", errors="replace"))
        self.wfile.flush()

    def _audit(
        self,
        *,
        client_ip: str,
        client_name: str,
        recipients: Sequence[str],
        message_id: str,
        status: str,
        upstream_code: int | None,
        detail: str,
        cfg: SmtpRelayConfig,
    ) -> None:
        domains = sorted({r.rsplit("@", 1)[-1] for r in recipients if "@" in r})
        append_audit_event(
            cfg.audit_log_path,
            {
                "ts": datetime.now(timezone.utc).isoformat(),
                "client_ip": client_ip,
                "client_name": client_name,
                "recipient_domains": domains,
                "rcpt_count": len(recipients),
                "message_id": message_id[:160],
                "status": status,
                "upstream_code": upstream_code,
                "detail": redact_secret(detail, cfg.password)[:220],
            },
        )

    def _readline_crlf(self, limit: int = 16384) -> bytes | None:
        line = self.rfile.readline(limit + 1)
        if not line:
            return None
        return line

    def handle(self) -> None:
        self.request.settimeout(30.0)
        server: PolaritaSmtpRelayServer = self.server  # type: ignore[assignment]
        cfg = server.get_config()
        client_ip = str(self.client_address[0] or "")
        client_name = cfg.allowed_clients.get(client_ip, "")
        if not client_name:
            self._audit(
                client_ip=client_ip,
                client_name="unauthorized",
                recipients=[],
                message_id="",
                status="REJECTED_IP",
                upstream_code=421,
                detail="Client IP not authorized",
                cfg=cfg,
            )
            self._send_line("421 4.7.0 Client IP not authorized")
            return

        self._send_line("220 relay.polarita.cz ESMTP Polarita Transactional Relay")
        greeted = False
        mail_from: str | None = None
        recipients: list[str] = []

        while True:
            try:
                raw_line = self._readline_crlf()
            except TimeoutError:
                self._send_line("421 4.4.2 Connection idle timeout")
                return
            if raw_line is None:
                return
            if len(raw_line) > 16384:
                self._send_line("500 5.5.2 Line too long")
                continue

            line = raw_line.rstrip(b"\r\n").decode("utf-8", errors="replace")
            if not line.strip():
                self._send_line("500 5.5.2 Syntax error")
                continue
            parts = line.split(None, 1)
            cmd = parts[0].upper()
            arg = parts[1] if len(parts) > 1 else ""

            if cmd == "QUIT":
                self._send_line("221 2.0.0 Bye")
                return

            if cmd == "NOOP":
                self._send_line("250 2.0.0 OK")
                continue

            if cmd == "RSET":
                mail_from = None
                recipients = []
                self._send_line("250 2.0.0 Reset OK")
                continue

            if cmd == "EHLO":
                greeted = True
                self._send_line("250-relay.polarita.cz Hello")
                self._send_line(f"250-SIZE {cfg.max_bytes}")
                self._send_line("250 8BITMIME")
                continue

            if cmd == "HELO":
                greeted = True
                self._send_line("250 relay.polarita.cz Hello")
                continue

            if cmd == "STARTTLS":
                self._send_line("502 5.5.1 STARTTLS not offered on internal relay")
                continue

            if not greeted:
                self._send_line("503 5.5.1 Send EHLO/HELO first")
                continue

            if cmd == "MAIL":
                try:
                    sender, _ = parse_mail_from_command(arg, client_name=client_name, max_bytes=cfg.max_bytes)
                    mail_from = sender
                    recipients = []
                    self._send_line("250 2.1.0 Originator OK")
                except SmtpValidationError as exc:
                    self._audit(
                        client_ip=client_ip,
                        client_name=client_name,
                        recipients=recipients,
                        message_id="",
                        status=exc.audit_status,
                        upstream_code=exc.smtp_code,
                        detail=str(exc),
                        cfg=cfg,
                    )
                    self._send_line(f"{exc.smtp_code} {exc}")
                continue

            if cmd == "RCPT":
                if mail_from is None:
                    self._send_line("503 5.5.1 Need MAIL FROM first")
                    continue
                if len(recipients) >= cfg.max_recipients:
                    self._send_line("452 4.5.3 Too many recipients")
                    continue
                try:
                    raw_rcpt = _extract_envelope_addr(arg, "TO")
                    rcpt = validate_recipient_address(raw_rcpt)
                    if rcpt not in recipients:
                        recipients.append(rcpt)
                    self._send_line("250 2.1.5 Recipient OK")
                except SmtpValidationError as exc:
                    self._audit(
                        client_ip=client_ip,
                        client_name=client_name,
                        recipients=recipients,
                        message_id="",
                        status=exc.audit_status,
                        upstream_code=exc.smtp_code,
                        detail=str(exc),
                        cfg=cfg,
                    )
                    self._send_line(f"{exc.smtp_code} {exc}")
                continue

            if cmd == "DATA":
                if mail_from is None or not recipients:
                    self._send_line("503 5.5.1 Need MAIL FROM and RCPT TO before DATA")
                    continue

                self._send_line("354 Start mail input; end with <CRLF>.<CRLF>")
                buf = bytearray()
                oversized = False
                eof_aborted = False
                while True:
                    try:
                        chunk = self.rfile.readline(65536)
                    except TimeoutError:
                        self._send_line("421 4.4.2 Data read timeout")
                        return
                    if not chunk:
                        eof_aborted = True
                        break
                    stripped = chunk.rstrip(b"\r\n")
                    if stripped == b".":
                        break
                    if stripped.startswith(b".."):
                        chunk = chunk[1:]
                    if not oversized:
                        if len(buf) + len(chunk) > cfg.max_bytes:
                            oversized = True
                            buf.clear()
                        else:
                            buf.extend(chunk)

                if eof_aborted:
                    return

                if oversized:
                    self._audit(
                        client_ip=client_ip,
                        client_name=client_name,
                        recipients=recipients,
                        message_id="",
                        status="REJECTED_SIZE",
                        upstream_code=552,
                        detail="Message exceeded max_bytes during DATA",
                        cfg=cfg,
                    )
                    self._send_line("552 5.3.4 Message size exceeds fixed maximum")
                    mail_from = None
                    recipients = []
                    continue

                if not server.rate_limiter.allow(client_ip):
                    self._audit(
                        client_ip=client_ip,
                        client_name=client_name,
                        recipients=recipients,
                        message_id="",
                        status="REJECTED_RATE_LIMIT",
                        upstream_code=451,
                        detail="Sliding window rate limit exceeded",
                        cfg=cfg,
                    )
                    self._send_line("451 4.7.1 Rate limit exceeded")
                    mail_from = None
                    recipients = []
                    continue

                cfg = server.get_config()
                try:
                    out_msg, msg_id = prepare_outbound_message(
                        bytes(buf),
                        auth_user=cfg.user,
                        client_name=client_name,
                        recipients=recipients,
                        max_bytes=cfg.max_bytes,
                    )
                except SmtpValidationError as exc:
                    self._audit(
                        client_ip=client_ip,
                        client_name=client_name,
                        recipients=recipients,
                        message_id="",
                        status=exc.audit_status,
                        upstream_code=exc.smtp_code,
                        detail=str(exc),
                        cfg=cfg,
                    )
                    self._send_line(f"{exc.smtp_code} {exc}")
                    mail_from = None
                    recipients = []
                    continue

                try:
                    code, detail, updated_cfg = deliver_via_upstream_smtp(
                        cfg,
                        out_msg,
                        recipients=recipients,
                        smtp_factory=server.smtp_factory,
                        credentials_reloader=server.credentials_reloader,
                    )
                    if updated_cfg is not cfg:
                        server.update_config(updated_cfg)
                    self._audit(
                        client_ip=client_ip,
                        client_name=client_name,
                        recipients=recipients,
                        message_id=msg_id,
                        status="ACCEPTED_UPSTREAM",
                        upstream_code=code,
                        detail=detail,
                        cfg=updated_cfg,
                    )
                    self._send_line(f"250 2.0.0 OK ({msg_id})")
                except SmtpRelayError as exc:
                    self._audit(
                        client_ip=client_ip,
                        client_name=client_name,
                        recipients=recipients,
                        message_id=msg_id,
                        status="UPSTREAM_ERROR",
                        upstream_code=451,
                        detail=str(exc),
                        cfg=cfg,
                    )
                    self._send_line("451 4.4.2 Upstream SMTP delivery failed")
                mail_from = None
                recipients = []
                continue

            self._send_line("502 5.5.1 Command not implemented")


def check_openbao_and_noop(*, bin_dir: str = DEFAULT_OPENBAO_BIN_DIR) -> dict[str, Any]:
    """Ověří čtení OpenBao `test/data/stalwart-mx` a živé spojení + NOOP na Forpsi SMTP TLS."""
    cfg = build_relay_config_from_openbao(bin_dir=bin_dir, audit_log_path=None)
    client = _default_upstream_factory(
        cfg.smtp_host,
        cfg.smtp_port,
        use_starttls=cfg.use_starttls,
        timeout=DEFAULT_UPSTREAM_TIMEOUT_S,
    )
    try:
        client.login(cfg.user, cfg.password)
        code, resp = client.noop()
        msg = (resp.decode("utf-8", errors="replace") if isinstance(resp, (bytes, bytearray)) else str(resp)).strip()
    finally:
        try:
            client.quit()
        except Exception:
            pass
    return {
        "ok": 200 <= int(code) < 300,
        "code": int(code),
        "message": redact_secret(msg, cfg.password),
        "smtp_host": cfg.smtp_host,
        "smtp_port": cfg.smtp_port,
        "user": cfg.user,
        "openbao_role": "stalwart-mx-test",
    }


def _build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Lokální transakční SMTP relay + OpenBao loader pro Polarita s.r.o.")
    p.add_argument("--serve", action="store_true", help="Spustí SMTP relay na 10.239.32.1:18225.")
    p.add_argument("--check-openbao", action="store_true", help="Ověří OpenBao tajemství a živý Forpsi SMTP NOOP.")
    p.add_argument("--bin-dir", default=DEFAULT_OPENBAO_BIN_DIR, help="Cesta k OpenBao helperům.")
    p.add_argument("--json", action="store_true", help="JSON výstup pro kontrolu.")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.check_openbao:
        res = check_openbao_and_noop(bin_dir=args.bin_dir)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(f"SMTP relay check ok={res['ok']} code={res['code']} host={res['smtp_host']}:{res['smtp_port']}")
        return 0 if res["ok"] else 1

    if args.serve:
        if os.getuid() != 0:
            print("Vyžadován root (pro čtení OpenBao v RAM).", file=sys.stderr)
            return 1
        cfg = build_relay_config_from_openbao(bin_dir=args.bin_dir)
        srv = PolaritaSmtpRelayServer(
            cfg,
            credentials_reloader=lambda: load_forpsi_credentials_from_openbao(bin_dir=args.bin_dir),
        )

        def _stop(_sig: int, _frame: Any) -> None:
            threading.Thread(target=srv.shutdown, daemon=True).start()

        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)
        append_audit_event(
            cfg.audit_log_path,
            {
                "ts": datetime.now(timezone.utc).isoformat(),
                "status": "RELAY_STARTED",
                "listen": f"{cfg.listen_host}:{cfg.listen_port}",
                "upstream": f"{cfg.smtp_host}:{cfg.smtp_port}",
                "allowed_clients": sorted(cfg.allowed_clients.values()),
            },
        )
        try:
            srv.serve_forever(poll_interval=0.5)
        finally:
            srv.server_close()
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
