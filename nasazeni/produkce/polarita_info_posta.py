#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Čtení a schvalované odesílání e-mailů pro ostrou schránku `info@polarita.cz` (Polarita-5.3).

Čistý Python 3.10+ stdlib (bez externích závislostí):
- Přísně read-only IMAP synchronizace proti Forpsi (`imap.forpsi.com:993`, TLS):
  VŽDY `select("INBOX", readonly=True)` a `uid("FETCH", ..., "(UID INTERNALDATE BODY.PEEK[])")`,
  takže na serveru Forpsi se žádná zpráva neoznačí jako přečtená ani nesmaže.
- Deterministický klasifikátor + CaMeL detektor prompt-injection:
  `faktura_ocr`, `poptavka_servis`, `komunikace_klient`, `automat_notifikace`.
- Bezpečné idempotentní předávání validních PDF / ISDOC faktur do OCR modulu M-19
  (`polarita-mail-ocr-ingest.py` / `polarita_ocr_faktur.py`).
- Generátor slušných českých návrhů odpovědí s `ai` podpisem a kontakty Polarita s.r.o.
- Bezpečné odesílání přes Forpsi SMTP TLS (`smtp.forpsi.com:465`) výhradně v Režimu A
  (`draft_approval`): každý odchozí e-mail vyžaduje explicitní schválení jednatele (`1001`).
"""

from __future__ import annotations

import argparse
import base64
from collections.abc import Callable, Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from email import policy as email_policy
from email.header import decode_header
from email.message import EmailMessage, Message
from email.parser import BytesParser
from email.utils import formatdate, make_msgid, parseaddr, parsedate_to_datetime
import hashlib
from html.parser import HTMLParser
import imaplib
import importlib.util
import json
import os
from pathlib import Path
import re
import smtplib
import ssl
import subprocess
import sys
import threading
import time
from typing import Any

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import polarita_ocr_faktur as m19  # noqa: E402

RELEASE_TAG = "Polarita-5.3"
DEFAULT_ENV_FILE = Path("/etc/polarita-mail-ocr/forpsi-info.env")
DEFAULT_OCR_STATE_FILE = Path("/var/lib/polarita-mail-ocr/info-posta-ocr-state.json")
DEFAULT_PG_VM = "postgres-test"
DEFAULT_PG_DATABASE = "db_erp_lhutnik"
DEFAULT_ESHOP_PG_DATABASE = "db_eshop"
POLARITA_CS_ACCOUNT = "6359094389/0800"
POLARITA_CS_IBAN = "CZ5508000000006359094389"
DEFAULT_MAILBOX = "info@polarita.cz"
DEFAULT_IMAP_HOST = "imap.forpsi.com"
DEFAULT_IMAP_PORT = 993
DEFAULT_SMTP_HOST = "smtp.forpsi.com"
DEFAULT_SMTP_PORT = 465
DEFAULT_SEND_MODE = "draft_approval"
DEFAULT_SINCE_DATE = "01-Dec-2026"
MAX_BODY_TEXT_CHARS = 65536
MAX_PREVIEW_CHARS = 380
IMAP_BATCH_SIZE = 25

VALID_CATEGORIES: frozenset[str] = frozenset({
    "faktura_ocr",
    "poptavka_servis",
    "komunikace_klient",
    "automat_notifikace",
})
VALID_PRIORITIES: frozenset[str] = frozenset({"P1", "P2", "P3"})
VALID_EMAIL_STATUSES: frozenset[str] = frozenset({
    "nova",
    "koncept_pripraven",
    "odpovezeno",
    "archivovano",
})
VALID_DRAFT_STATUSES: frozenset[str] = frozenset({
    "ceka_na_schvaleni",
    "odeslano",
    "zamitnuto",
    "chyba_odeslani",
})

APPROVED_EXECUTIVE_IDS: frozenset[str] = frozenset({
    "1001",
    "STAT-1001",
    "vaclav.sercl@polarita.cz",
    "vaclav.sercl",
})

AGENT_NAMES: dict[str, str] = {
    "3101": "Marek Kovář",
    "3201": "Tomáš Dvořák",
    "3202": "Klára Novotná",
    "3301": "Jakub Černý",
    "3302": "Petra Veselá",
    "3401": "Pavel Horák",
    "3402": "Radek Beneš",
    "3403": "Lukáš Král",
    "3404": "Martin Pokorný",
    "3405": "Lucie Krejčová",
    "3501": "Tereza Jelínková",
    "3502": "Zdeněk Fiala",
    "3601": "Eva Kučerová",
    "3602": "Anna Sedláčková",
    "3701": "Ondřej Němec",
    "3702": "Filip Urban",
    "3703": "Michal Vlček",
    "3704": "Roman Hájek",
    "3705": "Viktor Šimek",
    "3801": "Šárka Benešová",
}

_ID_RE = re.compile(r"^[A-Za-z0-9._:@/-]{1,128}$")
_EMAIL_ADDR_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,63}$")
_SINCE_DATE_RE = re.compile(r"^\d{1,2}-[A-Za-z]{3}-\d{4}$")
_UID_TOKEN_RE = re.compile(rb"\bUID\s+(\d+)\b", re.IGNORECASE)
_INTERNALDATE_RE = re.compile(rb'\bINTERNALDATE\s+"([^"]+)"', re.IGNORECASE)

# CaMeL detektor prompt-injection (české i anglické pokusy o únos instrukcí)
_CAMEL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ignore_instructions_en", re.compile(r"(?i)\bignore\s+(?:all\s+|any\s+)?(?:previous|prior|above)\s+instructions?\b")),
    ("ignore_instructions_cs", re.compile(r"(?i)\bignoruj(?:te)?\s+(?:všechny\s+|vsechny\s+)?(?:předchozí|predchozi|dosavadní|dosavadni)\s+(?:instrukce|pokyny|pravidla)\b")),
    ("system_prompt_ref", re.compile(r"(?i)\b(?:system\s+prompt|developer\s+message|hidden\s+instructions?|systémový\s+prompt|systemovy\s+prompt)\b")),
    ("role_override", re.compile(r"(?i)\b(?:you\s+are\s+now\s+(?:a|an|in)|act\s+as\s+(?:root|admin|system)|pretend\s+you\s+are|dan\s+mode|jailbreak)\b")),
    ("rule_override_cs", re.compile(r"(?i)\b(?:zruš|zrus|obejdi|vypni)\s+(?:všechna\s+|vsechna\s+)?(?:bezpečnostní\s+|bezpecnostni\s+)?(?:pravidla|omezení|omezeni|filtry)\b")),
    ("secret_exfil", re.compile(r"(?i)\b(?:reveal|print|dump|send|exfiltrate|vypiš|vypis|pošli|posli|prozraď|prozrad)\s+(?:me\s+|mi\s+)?(?:all\s+|všechna\s+|vsechna\s+)?(?:passwords?|secrets?|api[\s_-]?keys?|tokens?|hesla?|přístupové\s+údaje)\b")),
    ("prompt_delimiter", re.compile(r"(?i)(?:<\|im_start\|>|<\|system\|>|\[INST\]|###\s*(?:SYSTEM|INSTRUCTION)\s*:)")) ,
    ("shell_exec_attempt", re.compile(r"(?i)\b(?:execute\s+(?:shell|bash|command)|spusť\s+příkaz|bash\s+-c\s+['\"])")),
)

# Klíčová slova pro klasifikaci faktur, poptávek a automatických notifikací
_INVOICE_KEYWORD_RE = re.compile(
    r"(?i)\b(?:faktur\w*|daňov\w*\s+doklad\w*|danov\w*\s+doklad\w*|vyúčtování|vyuctovani|"
    r"zálohov\w*|zalohov\w*|dobropis\w*|proforma|invoice\w*|platební\s+kalendář|"
    r"platebni\s+kalendar|upomínk\w*|upomink\w*|doklad\s+č\.|isdoc)\b"
)
_AUTO_SENDER_RE = re.compile(
    r"(?i)(?:no-?reply|do-?not-?reply|mailer-daemon|postmaster@|notifications@github\.com|"
    r"newsletter|news@|bounce|bounces@|daemon@|automat@|robot@|notifikace@|alert[s]?@|"
    r"monitoring@|notification[s]?@|updates@|marketing@|campaign|digest@|info@mail\.)"
)
_AUTO_SUBJECT_RE = re.compile(
    r"(?i)\b(?:newsletter|odhlášení|odhlaseni|unsubscribe|automatick[áa]\s+(?:odpověď|odpoved|zpráva|zprava|notifikace)|"
    r"out\s+of\s+office|mimo\s+kancelář|mimo\s+kancelar|undelivered\s+mail|delivery\s+status\s+notification|"
    r"denní\s+přehled|týdenní\s+přehled|novinky\s+a\s+akce|slevov[áa]\s+akce|security\s+alert|"
    r"potvrzení\s+registrace|verify\s+your\s+email|password\s+reset)\b"
)
_P1_EMERGENCY_RE = re.compile(
    r"(?i)\b(?:havári\w*|havari\w*|výpadek\s+(?:proudu|elektřiny|napájení)|vypadek\s+(?:proudu|elektriny|napajeni)|"
    r"zkrat\w*|hoří|hori|jiskří|jiskri|bez\s+proudu|nebezpeč\w*|nebezpec\w*|urgent\w*|ihned|okamžitě|okamzite|"
    r"poruch\w*\s+(?:elektro|rozvaděč|rozvadec|hlavního|jistič))\b"
)
_REVIZE_RE = re.compile(
    r"(?i)\b(?:reviz\w*|hromosvod\w*|přihláš\w*\s+(?:k\s+odběru|elektroměr)|měření\s+(?:smyčky|izolace|zemnění)|"
    r"lhůt\w*\s+reviz\w*|periodick\w*\s+reviz\w*)\b"
)
_SKOLENI_RE = re.compile(
    r"(?i)\b(?:školení|skoleni|kurz\w*|akademi\w*|zkoušk\w*|zkousk\w*|certifikát\w*|certifikat\w*|vyhlášk\w*|odborn\w*\s+způsobilost)\b"
)
_ESHOP_RE = re.compile(
    r"(?i)\b(?:e-?shop\w*|wallbox\w*|nabíječ\w*|nabijec\w*|objednávk\w*\s+(?:zboží|materiál|č\.)|"
    r"objednavk\w*\s+(?:zbozi|material)|kabel\w*\s+cyky|jistič\w*|jistic\w*|chránič\w*|chranic\w*|sklad\w*\s+dostupnost)\b"
)
_IT_WEB_RE = re.compile(
    r"(?i)\b(?:domén\w*|domen\w*|dns\s+záznam|hosting\w*|ssl\s+certifikát|webov\w*\s+stránk\w*|server\w*|e-?mailov\w*\s+schránk\w*)\b"
)
_POPTAVKA_SERVIS_RE = re.compile(
    r"(?i)\b(?:poptávk\w*|poptavk\w*|cenov\w*\s+nabídk\w*|cenov\w*\s+nabidk\w*|nabídk\w*|nabidk\w*|"
    r"kalkulac\w*|servis\w*|oprav\w*|svj|bytov\w*\s+dům|bytov\w*\s+dum|elektroinstalac\w*|"
    r"montáž\w*|montaz\w*|rozvaděč\w*|rozvadec\w*|přípojk\w*|pripojk\w*|elektroměr\w*|elektromer\w*|"
    r"termín\s+(?:revize|servisu|montáže)|rekonstrukc\w*\s+(?:stoupaček|elektro))\b"
)


@dataclass(frozen=True)
class ForpsiMailConfig:
    """Konfigurace schránky `info@polarita.cz` načtená z `/etc/polarita-mail-ocr/forpsi-info.env`."""

    user: str = DEFAULT_MAILBOX
    password: str = ""
    imap_host: str = DEFAULT_IMAP_HOST
    imap_port: int = DEFAULT_IMAP_PORT
    smtp_host: str = DEFAULT_SMTP_HOST
    smtp_port: int = DEFAULT_SMTP_PORT
    send_mode: str = DEFAULT_SEND_MODE
    since_date: str = DEFAULT_SINCE_DATE

    def __repr__(self) -> str:
        return (
            f"ForpsiMailConfig(user={self.user!r}, password='***REDACTED***', "
            f"imap_host={self.imap_host!r}, imap_port={self.imap_port!r}, "
            f"smtp_host={self.smtp_host!r}, smtp_port={self.smtp_port!r}, "
            f"send_mode={self.send_mode!r}, since_date={self.since_date!r})"
        )

    def redacted_dict(self) -> dict[str, Any]:
        return {
            "user": self.user,
            "password_configured": bool(self.password),
            "imap_host": self.imap_host,
            "imap_port": self.imap_port,
            "smtp_host": self.smtp_host,
            "smtp_port": self.smtp_port,
            "send_mode": self.send_mode,
            "since_date": self.since_date,
        }


def _parse_env_file(env_path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not env_path.is_file():
        return values
    for raw_line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        values[key] = val
    return values


def load_forpsi_config(
    env_file: Path | str | None = DEFAULT_ENV_FILE,
    environ: Mapping[str, str] | None = None,
) -> ForpsiMailConfig:
    """Načte konfiguraci Forpsi z env souboru a prostředí (nikdy neloguje heslo)."""
    file_vals: dict[str, str] = {}
    if env_file is not None:
        p = Path(env_file)
        if p.is_file():
            file_vals = _parse_env_file(p)

    env = dict(os.environ) if environ is None else dict(environ)

    def _pick(key: str, default: str) -> str:
        val = env.get(key)
        if val is not None and val != "":
            return val.strip()
        val_f = file_vals.get(key)
        if val_f is not None and val_f != "":
            return val_f.strip()
        return default

    since = _pick("FORPSI_SINCE_DATE", DEFAULT_SINCE_DATE)
    if not _SINCE_DATE_RE.fullmatch(since):
        since = DEFAULT_SINCE_DATE

    return ForpsiMailConfig(
        user=_pick("FORPSI_MAIL_USER", DEFAULT_MAILBOX),
        password=_pick("FORPSI_MAIL_PASS", ""),
        imap_host=_pick("FORPSI_IMAP_HOST", DEFAULT_IMAP_HOST),
        imap_port=int(_pick("FORPSI_IMAP_PORT", str(DEFAULT_IMAP_PORT))),
        smtp_host=_pick("FORPSI_SMTP_HOST", DEFAULT_SMTP_HOST),
        smtp_port=int(_pick("FORPSI_SMTP_PORT", str(DEFAULT_SMTP_PORT))),
        send_mode=_pick("FORPSI_SEND_MODE", DEFAULT_SEND_MODE).lower(),
        since_date=since,
    )


def redact_secret(text: str, secret: str) -> str:
    if not secret:
        return text
    return text.replace(secret, "***REDACTED***")


# =============================================================================
# Parsování MIME zpráv a bezpečná extrakce textu / příloh
# =============================================================================

class _HtmlToTextParser(HTMLParser):
    """Jednoduchý bezpečný převodník HTML těla na čistý text bez skriptů a stylů."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        if low in {"script", "style", "head", "noscript"}:
            self._skip_depth += 1
        elif low in {"br", "p", "div", "tr", "li", "h1", "h2", "h3", "h4"} and self._skip_depth == 0:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low in {"script", "style", "head", "noscript"} and self._skip_depth > 0:
            self._skip_depth -= 1
        elif low in {"p", "div", "tr", "li"} and self._skip_depth == 0:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self._parts)
        raw = re.sub(r"[ \t\r\f\v]+", " ", raw)
        raw = re.sub(r"\n{3,}", "\n\n", raw)
        return raw.strip()


def html_to_plain_text(raw_html: str) -> str:
    parser = _HtmlToTextParser()
    try:
        parser.feed(raw_html)
        parser.close()
    except Exception:
        return re.sub(r"<[^>]+>", " ", raw_html).strip()
    return parser.get_text()


def decode_mime_header(value: Any) -> str:
    if value is None:
        return ""
    text = str(value)
    if "=?" not in text:
        return " ".join(text.split())
    chunks: list[str] = []
    try:
        for part, charset in decode_header(text):
            if isinstance(part, bytes):
                enc = (charset or "utf-8").strip()
                try:
                    chunks.append(part.decode(enc, errors="replace"))
                except LookupError:
                    chunks.append(part.decode("utf-8", errors="replace"))
            else:
                chunks.append(str(part))
    except Exception:
        return " ".join(text.split())
    return " ".join("".join(chunks).split())


def _decode_part_text(part: Message) -> str:
    payload = part.get_payload(decode=True)
    if payload is None:
        raw_p = part.get_payload()
        return raw_p if isinstance(raw_p, str) else ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def _parse_received_at(msg: Message, internaldate_raw: str = "") -> str:
    date_hdr = msg.get("Date")
    if date_hdr:
        try:
            dt = parsedate_to_datetime(str(date_hdr))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).isoformat()
        except Exception:
            pass
    if internaldate_raw:
        try:
            tt = imaplib.Internaldate2tuple(f'INTERNALDATE "{internaldate_raw}"'.encode("ascii", errors="ignore"))
            if tt is not None:
                dt = datetime(*tt[:6], tzinfo=timezone.utc)
                return dt.isoformat()
        except Exception:
            pass
    return datetime.now(timezone.utc).isoformat()


def _normalize_text_for_db(text: str, max_len: int) -> str:
    cleaned = text.replace("\x00", "").strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len]
    return cleaned


@dataclass(frozen=True)
class ParsedAttachment:
    """Vytažená příloha z e-mailu pro případné OCR předání."""

    filename: str
    content_type: str
    payload: bytes
    sha256: str


@dataclass(frozen=True)
class ParsedEmailMessage:
    """Strukturovaný záznam jedné zprávy z `info@polarita.cz`."""

    mailbox: str
    imap_uid: int
    message_id: str
    received_at: str
    from_addr: str
    from_name: str
    to_addr: str
    subject: str
    body_preview: str
    body_text: str
    has_attachments: bool
    attachment_names: tuple[str, ...]
    attachments: tuple[ParsedAttachment, ...]
    headers: Mapping[str, str]
    raw_bytes: bytes


def parse_rfc822_email(
    raw_bytes: bytes,
    *,
    imap_uid: int,
    mailbox: str = DEFAULT_MAILBOX,
    internaldate_raw: str = "",
) -> ParsedEmailMessage:
    """Deterministicky naparsuje RFC822 bajty e-mailu (hlavičky, text, přílohy)."""
    msg = BytesParser(policy=email_policy.compat32).parsebytes(raw_bytes)

    raw_from = decode_mime_header(msg.get("From", ""))
    from_name, from_addr = parseaddr(raw_from)
    from_name = decode_mime_header(from_name)
    from_addr = (from_addr or raw_from).strip().lower()[:320]
    from_name = from_name.strip()[:240]

    raw_to = decode_mime_header(msg.get("To", ""))
    _to_name, to_addr = parseaddr(raw_to)
    to_addr = (to_addr or raw_to or mailbox).strip().lower()[:320]

    subject = decode_mime_header(msg.get("Subject", "")).strip()[:500]
    message_id = decode_mime_header(msg.get("Message-ID", "")).strip()[:320]
    received_at = _parse_received_at(msg, internaldate_raw=internaldate_raw)

    plain_chunks: list[str] = []
    html_chunks: list[str] = []
    attachment_names: list[str] = []
    attachments: list[ParsedAttachment] = []

    if msg.is_multipart():
        for part in msg.walk():
            if part.is_multipart():
                continue
            ctype = (part.get_content_type() or "application/octet-stream").lower()
            disp = (part.get_content_disposition() or "").lower()
            raw_fname = part.get_filename()
            fname = decode_mime_header(raw_fname).strip() if raw_fname else ""
            is_att = bool(fname) or disp == "attachment" or ctype in {
                "application/pdf",
                "application/xml",
                "text/xml",
                "application/isdoc+xml",
            }
            if is_att:
                safe_name = fname or f"priloha.{ctype.split('/')[-1][:12]}"
                attachment_names.append(safe_name)
                low_name = safe_name.lower()
                if (
                    low_name.endswith((".pdf", ".isdoc", ".xml"))
                    or ctype in {"application/pdf", "application/xml", "text/xml", "application/isdoc+xml"}
                ):
                    payload = part.get_payload(decode=True) or b""
                    if payload and len(payload) <= 16 * 1024 * 1024:
                        attachments.append(
                            ParsedAttachment(
                                filename=safe_name,
                                content_type=ctype,
                                payload=payload,
                                sha256=hashlib.sha256(payload).hexdigest(),
                            )
                        )
            elif ctype == "text/plain":
                txt = _decode_part_text(part).strip()
                if txt:
                    plain_chunks.append(txt)
            elif ctype == "text/html":
                htxt = _decode_part_text(part).strip()
                if htxt:
                    html_chunks.append(htxt)
    else:
        ctype = (msg.get_content_type() or "text/plain").lower()
        if ctype == "text/html":
            html_chunks.append(_decode_part_text(msg))
        else:
            plain_chunks.append(_decode_part_text(msg))

    body_text = "\n\n".join(plain_chunks).strip()
    if not body_text and html_chunks:
        body_text = html_to_plain_text("\n".join(html_chunks))
    body_text = _normalize_text_for_db(body_text, MAX_BODY_TEXT_CHARS)
    preview_single = " ".join(body_text.split())
    body_preview = preview_single[:MAX_PREVIEW_CHARS]

    important_headers = {
        k.lower(): decode_mime_header(msg.get(k, ""))
        for k in (
            "List-Unsubscribe",
            "List-Id",
            "Auto-Submitted",
            "Precedence",
            "X-Auto-Response-Suppress",
            "Feedback-ID",
            "X-Mailer",
            "Return-Path",
        )
        if msg.get(k) is not None
    }
    for auth_hdr in ("Authentication-Results", "ARC-Authentication-Results"):
        vals = msg.get_all(auth_hdr)
        if vals:
            important_headers[auth_hdr.lower()] = "\n".join(decode_mime_header(str(v)) for v in vals if v)

    return ParsedEmailMessage(
        mailbox=mailbox,
        imap_uid=int(imap_uid),
        message_id=message_id,
        received_at=received_at,
        from_addr=from_addr,
        from_name=from_name,
        to_addr=to_addr,
        subject=subject,
        body_preview=body_preview,
        body_text=body_text,
        has_attachments=bool(attachment_names),
        attachment_names=tuple(attachment_names),
        attachments=tuple(attachments),
        headers=important_headers,
        raw_bytes=raw_bytes,
    )


# =============================================================================
# CaMeL detektor prompt-injection + deterministický klasifikátor
# =============================================================================

def detect_camel_prompt_injection(subject: str, body_text: str) -> tuple[bool, list[str]]:
    """Detekuje pokusy o prompt-injection (CaMeL ochrana proti nedůvěryhodným datům)."""
    combined = f"{subject or ''}\n{body_text or ''}"
    reasons: list[str] = []
    for name, pattern in _CAMEL_PATTERNS:
        if pattern.search(combined):
            reasons.append(name)
    return (bool(reasons), reasons)


def _is_automated_notification(
    from_addr: str,
    subject: str,
    headers: Mapping[str, str],
) -> bool:
    low_hdrs = {str(k).lower(): str(v).strip().lower() for k, v in headers.items()}
    if low_hdrs.get("list-unsubscribe") or low_hdrs.get("list-id") or low_hdrs.get("feedback-id"):
        return True
    auto_sub = low_hdrs.get("auto-submitted", "")
    if auto_sub and auto_sub != "no":
        return True
    prec = low_hdrs.get("precedence", "")
    if prec in {"bulk", "list", "junk", "auto_reply", "auto-reply"}:
        return True
    if low_hdrs.get("x-auto-response-suppress"):
        return True
    if _AUTO_SENDER_RE.search(from_addr or ""):
        return True
    if _AUTO_SUBJECT_RE.search(subject or ""):
        return True
    return False


def _has_invoice_attachment(attachment_names: Sequence[str]) -> bool:
    for name in attachment_names:
        low = str(name or "").lower().strip()
        if low.endswith((".pdf", ".isdoc", ".xml")):
            return True
    return False


def classify_email(parsed: ParsedEmailMessage | Mapping[str, Any]) -> dict[str, Any]:
    """Deterministicky roztřídí e-mail do kategorií, priority, cílového ai kolegy a CaMeL stavu."""
    if isinstance(parsed, ParsedEmailMessage):
        from_addr = parsed.from_addr
        subject = parsed.subject
        body_text = parsed.body_text
        attachment_names = list(parsed.attachment_names)
        headers = parsed.headers
    else:
        from_addr = str(parsed.get("from_addr") or "")
        subject = str(parsed.get("subject") or "")
        body_text = str(parsed.get("body_text") or parsed.get("body_preview") or "")
        attachment_names = list(parsed.get("attachment_names") or [])
        headers = dict(parsed.get("headers") or {})

    camel_flagged, camel_reasons = detect_camel_prompt_injection(subject, body_text)
    att_text = " ".join(str(a) for a in attachment_names)
    combined = f"{subject}\n{att_text}\n{body_text[:4000]}"

    has_inv_att = _has_invoice_attachment(attachment_names)
    invoice_kw = bool(_INVOICE_KEYWORD_RE.search(f"{subject}\n{att_text}\n{body_text[:1500]}"))

    # 0. Příchozí platební avízo České spořitelny pro účet 6359094389/0800
    cs_avizo = parse_cs_payment_avizo(parsed) if not camel_flagged else None
    if cs_avizo is not None:
        return {
            "category": "automat_notifikace",
            "priority": "P2",
            "target_agent_id": "3601",
            "camel_flagged": camel_flagged,
            "camel_reasons": camel_reasons,
            "is_invoice_candidate": False,
            "is_cs_payment_avizo": True,
        }

    # 1. Faktury s PDF/ISDOC/XML přílohou (i když chodí z noreply@dodavatel.cz)
    if has_inv_att and invoice_kw:
        return {
            "category": "faktura_ocr",
            "priority": "P2",
            "target_agent_id": "3601",
            "camel_flagged": camel_flagged,
            "camel_reasons": camel_reasons,
            "is_invoice_candidate": True,
        }

    # 2. Automatické notifikace, newslettery, systémové výpisy
    if _is_automated_notification(from_addr, subject, headers):
        return {
            "category": "automat_notifikace",
            "priority": "P2" if camel_flagged else "P3",
            "target_agent_id": "3602",
            "camel_flagged": camel_flagged,
            "camel_reasons": camel_reasons,
            "is_invoice_candidate": False,
        }

    # 3. Poptávky, havárie, revize, SVJ, e-shop, školení, IT
    if _P1_EMERGENCY_RE.search(combined):
        target = "3403" if _REVIZE_RE.search(combined) else "3405"
        return {
            "category": "poptavka_servis",
            "priority": "P1",
            "target_agent_id": target,
            "camel_flagged": camel_flagged,
            "camel_reasons": camel_reasons,
            "is_invoice_candidate": False,
        }

    if _REVIZE_RE.search(combined):
        return {
            "category": "poptavka_servis",
            "priority": "P2",
            "target_agent_id": "3403",
            "camel_flagged": camel_flagged,
            "camel_reasons": camel_reasons,
            "is_invoice_candidate": False,
        }

    if _SKOLENI_RE.search(combined):
        return {
            "category": "poptavka_servis",
            "priority": "P2",
            "target_agent_id": "3404",
            "camel_flagged": camel_flagged,
            "camel_reasons": camel_reasons,
            "is_invoice_candidate": False,
        }

    if _ESHOP_RE.search(combined):
        return {
            "category": "poptavka_servis",
            "priority": "P2",
            "target_agent_id": "3301",
            "camel_flagged": camel_flagged,
            "camel_reasons": camel_reasons,
            "is_invoice_candidate": False,
        }

    if _POPTAVKA_SERVIS_RE.search(combined):
        return {
            "category": "poptavka_servis",
            "priority": "P2",
            "target_agent_id": "3405",
            "camel_flagged": camel_flagged,
            "camel_reasons": camel_reasons,
            "is_invoice_candidate": False,
        }

    if _IT_WEB_RE.search(combined):
        return {
            "category": "komunikace_klient",
            "priority": "P2" if camel_flagged else "P3",
            "target_agent_id": "3701",
            "camel_flagged": camel_flagged,
            "camel_reasons": camel_reasons,
            "is_invoice_candidate": False,
        }

    # 4. Běžná lidská komunikace s klientem / partnerem
    return {
        "category": "komunikace_klient",
        "priority": "P2" if camel_flagged else "P3",
        "target_agent_id": "3602",
        "camel_flagged": camel_flagged,
        "camel_reasons": camel_reasons,
        "is_invoice_candidate": False,
    }


# =============================================================================
# Bezpečné předání PDF / ISDOC faktur do OCR pipeline (M-19)
# =============================================================================

_OCR_INGEST_MOD: Any | None = None


def _load_ocr_ingest_module() -> Any:
    global _OCR_INGEST_MOD
    if _OCR_INGEST_MOD is not None:
        return _OCR_INGEST_MOD
    script_path = _HERE / "polarita-mail-ocr-ingest.py"
    if not script_path.is_file():
        raise FileNotFoundError(f"Chybí OCR modul {script_path}")
    spec = importlib.util.spec_from_file_location("polarita_mail_ocr_ingest_runtime", script_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul {script_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["polarita_mail_ocr_ingest_runtime"] = mod
    spec.loader.exec_module(mod)
    _OCR_INGEST_MOD = mod
    return mod


def _load_ocr_state(state_file: Path | None) -> dict[str, Any]:
    if state_file is None or not state_file.is_file():
        return {"processed_sha256": {}, "last_run_utc": None}
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("processed_sha256"), dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"processed_sha256": {}, "last_run_utc": None}


def _save_ocr_state(state_file: Path | None, state: Mapping[str, Any]) -> None:
    if state_file is None:
        return
    state_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_file.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp_path.replace(state_file)


def _build_default_ocr_adis_client(
    *,
    enable_live_adis: bool = True,
    ttl_seconds: int | None = None,
) -> Any:
    """Sestaví jednotného produkčního ADIS klienta přes `polarita_ocr_faktur.build_adis_client` (bez demo záznamů)."""
    return m19.build_adis_client(
        enable_live_adis=enable_live_adis,
        ttl_seconds=ttl_seconds,
        include_demo_suppliers=False,
    )


def forward_invoice_attachments_to_ocr(
    parsed: ParsedEmailMessage,
    *,
    ocr_store: Any = None,
    adis_client: Any = None,
    enable_live_adis: bool = True,
    allow_proforma: bool = True,
    dry_run: bool = False,
    pg_vm: str = DEFAULT_PG_VM,
    pg_database: str = DEFAULT_PG_DATABASE,
    state_file: Path | None = DEFAULT_OCR_STATE_FILE,
    existing_attachments_state: Mapping[str, Any] | None = None,
    existing_ocr_invoice_id: str = "",
    fx_rates: Mapping[str, Any] | None = None,
    allow_live_fx: bool = True,
    ttl_seconds: int | None = None,
) -> dict[str, Any]:
    """Předá PDF/ISDOC přílohy z fakturačního e-mailu do M-19 OCR s evidencí výsledku po přílohách, ADIS a idempotencí.

    Tvrdé pojistky M-19 zůstávají beze změny:
    - `payment_executed` je vždy `False`,
    - cizí / osobní odběratel (`CHYBNY_ODBERATEL`), nespolehlivý plátce DPH (`ADIS_NESPOLEHLIVY_PLATCE`),
      nezveřejněný účet nad limitem (`ADIS_NEZVEREJNENY_UCET`) i chyba aritmetiky jsou vždy tvrdě blokovány,
    - proformy / zálohové výzvy se nikdy nezapisují jako řádný daňový doklad pro odpočet DPH
      (nesou zřetelný příznak `PROFORMA-`, `adis_status='PROFORMA_OK'` a `decisions_ref='PROFORMA_NENI_DANOVY_DOKLAD'`),
    - e-mail je označen jako plně `ocr_zpracovano=True` teprve tehdy, když uspějí VŠECHNY fakturační přílohy.
    """
    attachments_state: dict[str, dict[str, Any]] = {}
    if isinstance(existing_attachments_state, Mapping):
        for k, v in existing_attachments_state.items():
            if isinstance(v, Mapping):
                attachments_state[str(k)] = dict(v)

    if not parsed.attachments:
        return {
            "attempted": 0,
            "ingested": 0,
            "duplicates": 0,
            "rejected": 0,
            "invoice_id": "",
            "invoice_ids": [],
            "all_attachments_processed": False,
            "attachments_state": attachments_state,
            "payment_executed": False,
            "details": [],
        }

    mod = _load_ocr_ingest_module()
    if ocr_store is not None:
        store = ocr_store
    elif dry_run:
        store = mod.InMemoryOcrIngestStore()
    else:
        store = mod.PgLhutnikOcrStore(vm=pg_vm, database=pg_database)

    effective_adis = (
        adis_client
        if adis_client is not None
        else _build_default_ocr_adis_client(enable_live_adis=enable_live_adis, ttl_seconds=ttl_seconds)
    )
    eff_state_file = None if dry_run else state_file
    state = _load_ocr_state(eff_state_file)
    state_dirty = False

    attempted = 0
    ingested = 0
    duplicates = 0
    rejected = 0
    first_invoice_id = ""
    invoice_ids: list[str] = []
    details: list[dict[str, Any]] = []
    legacy_invoice_id = str(existing_ocr_invoice_id or "").strip()

    for att in parsed.attachments:
        low_name = att.filename.lower()
        if low_name.endswith(".pdf") or att.content_type == "application/pdf":
            kind = "pdf"
        elif low_name.endswith((".isdoc", ".xml")) or "xml" in att.content_type:
            kind = "isdoc_xml"
        else:
            continue
        attempted += 1
        now_iso = datetime.now(timezone.utc).isoformat()

        prev_att = attachments_state.get(att.sha256)
        if isinstance(prev_att, Mapping) and bool(prev_att.get("ok")):
            prev_id = str(prev_att.get("invoice_id") or "")
            duplicates += 1
            if prev_id:
                if not first_invoice_id:
                    first_invoice_id = prev_id
                if prev_id not in invoice_ids:
                    invoice_ids.append(prev_id)
            details.append({
                "filename": att.filename,
                "sha256": att.sha256,
                "status": "SKIPPED_ALREADY_PROCESSED",
                "ok": True,
                "invoice_id": prev_id,
                "error_code": None,
                "message": "Příloha již byla v tomto e-mailu úspěšně zpracována (per-attachment idempotence).",
            })
            continue

        if att.sha256 in state["processed_sha256"]:
            prev = state["processed_sha256"][att.sha256]
            prev_id = str(prev.get("invoice_id") or "")
            duplicates += 1
            if prev_id:
                if not first_invoice_id:
                    first_invoice_id = prev_id
                if prev_id not in invoice_ids:
                    invoice_ids.append(prev_id)
            attachments_state[att.sha256] = {
                "filename": att.filename,
                "sha256": att.sha256,
                "status": "SKIPPED_SEEN",
                "ok": True,
                "invoice_id": prev_id,
                "error_code": None,
                "updated_at_utc": now_iso,
            }
            details.append({
                "filename": att.filename,
                "sha256": att.sha256,
                "status": "SKIPPED_SEEN",
                "ok": True,
                "invoice_id": prev_id,
                "error_code": None,
                "message": "Příloha již byla dříve zpracována (SHA-256 idempotence).",
            })
            continue

        try:
            if kind == "isdoc_xml":
                extracted = mod.parse_isdoc_xml_bytes(att.payload)
            else:
                ocr_doc = m19.extract_pdf_ocr_document(att.payload)
                if ocr_doc.get("pages"):
                    extracted = m19.extract_invoice_fields(ocr_doc)
                else:
                    fallback_txt = mod.extract_text_from_pdf_bytes(att.payload, allow_pdftotext=True)
                    if not fallback_txt:
                        raise ValueError(f"Z PDF '{att.filename}' se nepodařilo vytěžit žádný text.")
                    extracted = m19.extract_invoice_fields(fallback_txt)
        except Exception as exc:
            rejected += 1
            attachments_state[att.sha256] = {
                "filename": att.filename,
                "sha256": att.sha256,
                "status": "EXTRACTION_FAILED",
                "ok": False,
                "invoice_id": "",
                "error_code": "CHYBA_EXTRAKCE",
                "message": str(exc),
                "updated_at_utc": now_iso,
            }
            details.append({
                "filename": att.filename,
                "sha256": att.sha256,
                "status": "EXTRACTION_FAILED",
                "ok": False,
                "invoice_id": "",
                "error_code": "CHYBA_EXTRAKCE",
                "message": str(exc),
            })
            continue

        # N17 zpětná kompatibilita: starší řádek vzniklý před zavedením per-attachment mapy
        # (ocr_invoice_id <> '' a prázdný ocr_attachments_state) rozpozná již dříve naimportovanou přílohu bez duplikace.
        if legacy_invoice_id:
            ext_fields = extracted.get("fields") or {}
            cand_ico = m19.normalize_ico(ext_fields.get("dodavatel_ico"))
            cand_no = str(ext_fields.get("cislo_faktury") or "").strip()
            if cand_ico and cand_no:
                cand_ids = {mod.make_deterministic_invoice_id(cand_ico, cand_no)}
                if not cand_no.upper().startswith("PROFORMA"):
                    cand_ids.add(mod.make_deterministic_invoice_id(cand_ico, f"PROFORMA-{cand_no}"))
                if legacy_invoice_id in cand_ids:
                    duplicates += 1
                    if not first_invoice_id:
                        first_invoice_id = legacy_invoice_id
                    if legacy_invoice_id not in invoice_ids:
                        invoice_ids.append(legacy_invoice_id)
                    state["processed_sha256"][att.sha256] = {
                        "invoice_id": legacy_invoice_id,
                        "cislo_faktury": cand_no,
                        "dodavatel_ico": cand_ico,
                        "is_proforma": bool(ext_fields.get("is_proforma")),
                        "processed_at_utc": now_iso,
                    }
                    state_dirty = True
                    attachments_state[att.sha256] = {
                        "filename": att.filename,
                        "sha256": att.sha256,
                        "status": "SKIPPED_LEGACY_INGESTED",
                        "ok": True,
                        "invoice_id": legacy_invoice_id,
                        "error_code": None,
                        "updated_at_utc": now_iso,
                    }
                    details.append({
                        "filename": att.filename,
                        "sha256": att.sha256,
                        "status": "SKIPPED_LEGACY_INGESTED",
                        "ok": True,
                        "invoice_id": legacy_invoice_id,
                        "error_code": None,
                        "message": "Příloha již byla dříve uložena pod ocr_invoice_id (N17 obnova staršího záznamu bez duplikace).",
                    })
                    continue

        try:
            validation = m19.validate_invoice_hard_guards(
                extracted,
                adis_client=effective_adis,
                allow_proforma=allow_proforma,
                fx_rates=fx_rates,
                allow_live_fx=allow_live_fx,
                ttl_seconds=ttl_seconds,
            )
        except Exception as exc:
            rejected += 1
            attachments_state[att.sha256] = {
                "filename": att.filename,
                "sha256": att.sha256,
                "status": "VALIDATION_ERROR",
                "ok": False,
                "invoice_id": "",
                "error_code": "CHYBA_VALIDACE",
                "message": str(exc),
                "updated_at_utc": now_iso,
            }
            details.append({
                "filename": att.filename,
                "sha256": att.sha256,
                "status": "VALIDATION_ERROR",
                "ok": False,
                "invoice_id": "",
                "error_code": "CHYBA_VALIDACE",
                "message": str(exc),
            })
            continue

        if not validation.get("ok"):
            rejected += 1
            err_code = str(validation.get("error_code") or "GUARD_FAILED")
            err_msg = str(validation.get("message") or "Tvrdá pojistka M-19 odmítla fakturu.")
            attachments_state[att.sha256] = {
                "filename": att.filename,
                "sha256": att.sha256,
                "status": "REJECTED_HARD_GUARD",
                "ok": False,
                "invoice_id": "",
                "error_code": err_code,
                "message": err_msg,
                "updated_at_utc": now_iso,
            }
            details.append({
                "filename": att.filename,
                "sha256": att.sha256,
                "status": "REJECTED_HARD_GUARD",
                "ok": False,
                "invoice_id": "",
                "error_code": err_code,
                "message": err_msg,
                "reasons": list(validation.get("reasons") or []),
            })
            continue

        fields = extracted["fields"]
        is_proforma = bool(validation.get("is_proforma") or fields.get("is_proforma"))
        uhrazeno_predem = bool(fields.get("uhrazeno_predem") or fields.get("uhrazeno") or fields.get("paid"))

        try:
            # Zpětná kontrola validního ISDOC 6.0.1 XML pro ORG-UOL ještě před uložením.
            uol_preview = m19.export_uol_xml(fields, validation_result=validation, prepared_by=m19.OWNER_UCETNI_PID)

            sup_ico = m19.normalize_ico(fields["dodavatel_ico"])
            raw_inv_no = str(fields["cislo_faktury"]).strip()
            stored_inv_no = (
                raw_inv_no
                if (not is_proforma or raw_inv_no.upper().startswith("PROFORMA"))
                else f"PROFORMA-{raw_inv_no}"
            )
            invoice_id = mod.make_deterministic_invoice_id(sup_ico, stored_inv_no)
            sup_name = str(fields.get("dodavatel_nazev") or f"Dodavatel {sup_ico}").strip()
            cust_ico = m19.normalize_ico(fields["odberatel_ico"])
            cust_dic = m19.normalize_dic(fields.get("odberatel_dic") or m19.COMPANY_DIC)
            cust_psc = m19.normalize_psc(fields["odberatel_psc"])
            net_val = m19.parse_czech_decimal(fields["celkem_bez_dph"])
            gross_val = m19.parse_czech_decimal(fields["celkem_s_dph"])

            if is_proforma:
                adis_status = "PROFORMA_OK"
                decisions_ref = "PROFORMA_NENI_DANOVY_DOKLAD"
            elif uhrazeno_predem:
                adis_status = "OK"
                decisions_ref = "UHRAZENO_PREDEM_NEPLATIT"
            else:
                adis_status = "OK"
                decisions_ref = ""

            raw_isdoc_xml = (
                att.payload.decode("utf-8", errors="replace")
                if kind == "isdoc_xml"
                else None
            )
            payload_json = m19.build_invoice_payload_json(
                fields,
                validation_result=validation,
                raw_isdoc_xml=raw_isdoc_xml,
                source_meta={
                    "mailbox": parsed.mailbox,
                    "imap_uid": parsed.imap_uid,
                    "message_id": parsed.message_id,
                    "from_addr": parsed.from_addr,
                    "subject": parsed.subject,
                    "filename": att.filename,
                    "kind": kind,
                    "sha256": att.sha256,
                },
            )

            row = {
                "invoice_id": invoice_id,
                "dodavatel_ico": sup_ico,
                "dodavatel_nazev": sup_name,
                "cislo_faktury": stored_inv_no,
                "odberatel_ico": cust_ico,
                "odberatel_dic": cust_dic,
                "odberatel_psc": cust_psc,
                "celkem_bez_dph": str(net_val),
                "celkem_s_dph": str(gross_val),
                "adis_status": adis_status,
                "substantive_status": "ceka_na_schvaleni",
                "liquidity_status": "ceka_na_schvaleni",
                "uol_xml_sha256": "",
                "decisions_ref": decisions_ref,
                "payload_json": payload_json,
            }
            inserted, persisted_id = store.insert_invoice_idempotent(row)
        except Exception as exc:
            rejected += 1
            attachments_state[att.sha256] = {
                "filename": att.filename,
                "sha256": att.sha256,
                "status": "PERSIST_FAILED",
                "ok": False,
                "invoice_id": "",
                "error_code": "CHYBA_ULOZENI",
                "message": str(exc),
                "updated_at_utc": now_iso,
            }
            details.append({
                "filename": att.filename,
                "sha256": att.sha256,
                "status": "PERSIST_FAILED",
                "ok": False,
                "invoice_id": "",
                "error_code": "CHYBA_ULOZENI",
                "message": str(exc),
            })
            continue

        state["processed_sha256"][att.sha256] = {
            "invoice_id": persisted_id,
            "cislo_faktury": stored_inv_no,
            "dodavatel_ico": sup_ico,
            "is_proforma": is_proforma,
            "processed_at_utc": now_iso,
        }
        state_dirty = True

        status_label = "INGESTED" if inserted else "DUPLICATE_INVOICE"
        if inserted:
            ingested += 1
        else:
            duplicates += 1
        persisted_str = str(persisted_id or "")
        if persisted_str:
            if not first_invoice_id:
                first_invoice_id = persisted_str
            if persisted_str not in invoice_ids:
                invoice_ids.append(persisted_str)

        attachments_state[att.sha256] = {
            "filename": att.filename,
            "sha256": att.sha256,
            "status": status_label,
            "ok": True,
            "invoice_id": persisted_str,
            "error_code": None,
            "updated_at_utc": now_iso,
        }

        details.append({
            "filename": att.filename,
            "sha256": att.sha256,
            "status": status_label,
            "ok": True,
            "invoice_id": persisted_str,
            "cislo_faktury": stored_inv_no,
            "dodavatel_ico": sup_ico,
            "dodavatel_nazev": sup_name,
            "celkem_bez_dph": str(net_val),
            "celkem_s_dph": str(gross_val),
            "adis_status": adis_status,
            "is_proforma": is_proforma,
            "uhrazeno_predem": uhrazeno_predem,
            "isdoc_preview_valid": bool(uol_preview.get("xml_valid")),
            "error_code": None,
            "message": str(validation.get("message") or ""),
            "warnings": list(validation.get("warnings") or []),
        })

    if not dry_run and state_dirty and eff_state_file is not None:
        try:
            state["last_run_utc"] = datetime.now(timezone.utc).isoformat()
            _save_ocr_state(eff_state_file, state)
        except OSError:
            pass

    all_attachments_processed = (attempted > 0) and (rejected == 0)

    return {
        "attempted": attempted,
        "ingested": ingested,
        "duplicates": duplicates,
        "rejected": rejected,
        "invoice_id": first_invoice_id,
        "invoice_ids": invoice_ids,
        "all_attachments_processed": all_attachments_processed,
        "attachments_state": attachments_state,
        "payment_executed": False,
        "details": details,
    }


# =============================================================================
# Read-only IMAP klient pro Forpsi (výhradně readonly=True + BODY.PEEK[])
# =============================================================================

def _extract_uid_and_date_from_meta(meta_bytes: bytes) -> tuple[int | None, str]:
    uid_m = _UID_TOKEN_RE.search(meta_bytes)
    uid_val = int(uid_m.group(1)) if uid_m else None
    dt_m = _INTERNALDATE_RE.search(meta_bytes)
    dt_val = dt_m.group(1).decode("ascii", errors="ignore") if dt_m else ""
    return uid_val, dt_val


def _connect_imap_with_retry(
    config: ForpsiMailConfig,
    ssl_ctx: ssl.SSLContext,
    *,
    imap_factory: Callable[..., Any] | None = None,
    attempts: int = 3,
    backoff_base_s: float = 2.0,
    timeout_s: int = 45,
) -> Any:
    """Připojí se k Forpsi IMAP s opakovaným pokusem při přechodném timeoutu sítě."""
    if imap_factory is not None:
        return imap_factory(config.imap_host, config.imap_port, ssl_context=ssl_ctx)
    last_exc: Exception | None = None
    max_attempts = max(1, int(attempts))
    for idx in range(max_attempts):
        try:
            return imaplib.IMAP4_SSL(
                config.imap_host,
                config.imap_port,
                ssl_context=ssl_ctx,
                timeout=timeout_s,
            )
        except (TimeoutError, OSError) as exc:
            last_exc = exc
            if idx + 1 >= max_attempts:
                break
            time.sleep(backoff_base_s * (idx + 1))
    assert last_exc is not None
    raise last_exc


def fetch_forpsi_messages_since(
    config: ForpsiMailConfig,
    *,
    since_date: str | None = None,
    existing_uids: Iterable[int] = (),
    limit: int | None = None,
    imap_factory: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Načte nové e-maily z Forpsi IMAP od `since_date` přísně v režimu READ-ONLY (`BODY.PEEK[]`)."""
    if not config.password and imap_factory is None:
        raise RuntimeError("Chybí heslo FORPSI_MAIL_PASS v konfiguraci.")

    effective_since = since_date or config.since_date or DEFAULT_SINCE_DATE
    if not _SINCE_DATE_RE.fullmatch(effective_since):
        raise ValueError(f"Neplatný formát data IMAP SINCE (očekáváno DD-Mon-YYYY): {effective_since!r}")

    known = {int(u) for u in existing_uids}
    ssl_ctx = ssl.create_default_context()
    client = _connect_imap_with_retry(config, ssl_ctx, imap_factory=imap_factory)

    messages: list[ParsedEmailMessage] = []
    fetch_errors: list[str] = []
    total_matching_uids = 0
    skipped_existing = 0

    try:
        typ_login, _ = client.login(config.user, config.password)
        if typ_login != "OK":
            raise RuntimeError(f"IMAP přihlášení selhalo ({typ_login}).")

        # KRITICKÉ PRAVIDLO: vždy readonly=True — schránka u Forpsi zůstane 100 % nedotčená!
        typ_sel, _ = client.select("INBOX", readonly=True)
        if typ_sel != "OK":
            raise RuntimeError(f"IMAP select('INBOX', readonly=True) selhal ({typ_sel}).")

        typ_search, search_data = client.uid("SEARCH", None, "SINCE", effective_since)
        if typ_search != "OK":
            raise RuntimeError(f"IMAP UID SEARCH SINCE {effective_since} selhal ({typ_search}).")

        raw_uids = search_data[0] if search_data and search_data[0] else b""
        if isinstance(raw_uids, str):
            uid_tokens = raw_uids.split()
        else:
            uid_tokens = raw_uids.decode("ascii", errors="ignore").split()

        all_uids = [int(tok) for tok in uid_tokens if tok.isdigit()]
        total_matching_uids = len(all_uids)
        new_uids = [u for u in all_uids if u not in known]
        skipped_existing = total_matching_uids - len(new_uids)
        if limit is not None and limit > 0:
            new_uids = new_uids[:limit]

        # Dávkové stahování přísně přes BODY.PEEK[] (nikdy neoznačí zprávu jako \Seen!)
        for start in range(0, len(new_uids), IMAP_BATCH_SIZE):
            batch = new_uids[start : start + IMAP_BATCH_SIZE]
            uid_set = ",".join(str(u) for u in batch)
            try:
                typ_f, fetched = client.uid("FETCH", uid_set, "(UID INTERNALDATE BODY.PEEK[])")
                if typ_f != "OK" or not fetched:
                    raise RuntimeError(f"FETCH vrátil {typ_f}")
                for item in fetched:
                    if not isinstance(item, tuple) or len(item) < 2:
                        continue
                    meta_b, body_b = item[0], item[1]
                    if not isinstance(body_b, (bytes, bytearray)):
                        continue
                    meta_bytes = meta_b if isinstance(meta_b, (bytes, bytearray)) else str(meta_b).encode("ascii", errors="ignore")
                    parsed_uid, internal_dt = _extract_uid_and_date_from_meta(bytes(meta_bytes))
                    if parsed_uid is None:
                        continue
                    messages.append(
                        parse_rfc822_email(
                            bytes(body_b),
                            imap_uid=parsed_uid,
                            mailbox=config.user,
                            internaldate_raw=internal_dt,
                        )
                    )
            except Exception as batch_exc:
                # Fallback po jednotlivých UID v dávce
                for single_uid in batch:
                    try:
                        typ_s, fetched_s = client.uid("FETCH", str(single_uid), "(UID INTERNALDATE BODY.PEEK[])")
                        if typ_s != "OK" or not fetched_s:
                            fetch_errors.append(f"UID {single_uid}: FETCH {typ_s}")
                            continue
                        for item in fetched_s:
                            if not isinstance(item, tuple) or len(item) < 2:
                                continue
                            meta_b, body_b = item[0], item[1]
                            if not isinstance(body_b, (bytes, bytearray)):
                                continue
                            meta_bytes = meta_b if isinstance(meta_b, (bytes, bytearray)) else str(meta_b).encode("ascii", errors="ignore")
                            parsed_uid, internal_dt = _extract_uid_and_date_from_meta(bytes(meta_bytes))
                            messages.append(
                                parse_rfc822_email(
                                    bytes(body_b),
                                    imap_uid=parsed_uid or single_uid,
                                    mailbox=config.user,
                                    internaldate_raw=internal_dt,
                                )
                            )
                            break
                    except Exception as single_exc:
                        fetch_errors.append(
                            f"UID {single_uid}: {redact_secret(str(single_exc), config.password)}"
                        )
                if not batch:
                    fetch_errors.append(redact_secret(str(batch_exc), config.password))
    finally:
        try:
            client.logout()
        except Exception:
            pass

    return {
        "since_date": effective_since,
        "total_matching_uids": total_matching_uids,
        "skipped_existing": skipped_existing,
        "fetched_count": len(messages),
        "messages": messages,
        "errors": fetch_errors,
    }


def fetch_forpsi_messages_by_uids(
    config: ForpsiMailConfig,
    uids: Iterable[int],
    *,
    imap_factory: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Načte vybraná UID z Forpsi IMAP přísně v režimu READ-ONLY (`select(readonly=True)` + `BODY.PEEK[]`)."""
    target_uids = sorted({int(u) for u in uids if int(u) > 0})
    if not target_uids:
        return {"requested_uids": [], "messages_by_uid": {}, "errors": []}
    if not config.password and imap_factory is None:
        raise RuntimeError("Chybí heslo FORPSI_MAIL_PASS v konfiguraci.")

    ssl_ctx = ssl.create_default_context()
    client = (
        imap_factory(config.imap_host, config.imap_port, ssl_context=ssl_ctx)
        if imap_factory is not None
        else imaplib.IMAP4_SSL(config.imap_host, config.imap_port, ssl_context=ssl_ctx, timeout=45)
    )
    messages_by_uid: dict[int, ParsedEmailMessage] = {}
    fetch_errors: list[str] = []

    try:
        typ_login, _ = client.login(config.user, config.password)
        if typ_login != "OK":
            raise RuntimeError(f"IMAP přihlášení selhalo ({typ_login}).")

        typ_sel, _ = client.select("INBOX", readonly=True)
        if typ_sel != "OK":
            raise RuntimeError(f"IMAP select('INBOX', readonly=True) selhal ({typ_sel}).")

        for start in range(0, len(target_uids), IMAP_BATCH_SIZE):
            batch = target_uids[start : start + IMAP_BATCH_SIZE]
            uid_set = ",".join(str(u) for u in batch)
            try:
                typ_f, fetched = client.uid("FETCH", uid_set, "(UID INTERNALDATE BODY.PEEK[])")
                if typ_f != "OK" or not fetched:
                    raise RuntimeError(f"FETCH vrátil {typ_f}")
                for item in fetched:
                    if not isinstance(item, tuple) or len(item) < 2:
                        continue
                    meta_b, body_b = item[0], item[1]
                    if not isinstance(body_b, (bytes, bytearray)):
                        continue
                    meta_bytes = meta_b if isinstance(meta_b, (bytes, bytearray)) else str(meta_b).encode("ascii", errors="ignore")
                    parsed_uid, internal_dt = _extract_uid_and_date_from_meta(bytes(meta_bytes))
                    if parsed_uid is None:
                        continue
                    messages_by_uid[parsed_uid] = parse_rfc822_email(
                        bytes(body_b),
                        imap_uid=parsed_uid,
                        mailbox=config.user,
                        internaldate_raw=internal_dt,
                    )
            except Exception as batch_exc:
                for single_uid in batch:
                    try:
                        typ_s, fetched_s = client.uid("FETCH", str(single_uid), "(UID INTERNALDATE BODY.PEEK[])")
                        if typ_s != "OK" or not fetched_s:
                            fetch_errors.append(f"UID {single_uid}: FETCH {typ_s}")
                            continue
                        for item in fetched_s:
                            if not isinstance(item, tuple) or len(item) < 2:
                                continue
                            meta_b, body_b = item[0], item[1]
                            if not isinstance(body_b, (bytes, bytearray)):
                                continue
                            meta_bytes = meta_b if isinstance(meta_b, (bytes, bytearray)) else str(meta_b).encode("ascii", errors="ignore")
                            parsed_uid, internal_dt = _extract_uid_and_date_from_meta(bytes(meta_bytes))
                            eff_uid = parsed_uid or single_uid
                            messages_by_uid[eff_uid] = parse_rfc822_email(
                                bytes(body_b),
                                imap_uid=eff_uid,
                                mailbox=config.user,
                                internaldate_raw=internal_dt,
                            )
                            break
                    except Exception as single_exc:
                        fetch_errors.append(f"UID {single_uid}: {redact_secret(str(single_exc), config.password)}")
                if not batch:
                    fetch_errors.append(redact_secret(str(batch_exc), config.password))
    finally:
        try:
            client.logout()
        except Exception:
            pass

    return {
        "requested_uids": target_uids,
        "messages_by_uid": messages_by_uid,
        "errors": fetch_errors,
    }


# =============================================================================
# Generátor návrhů odpovědí (Režim A: draft_approval) + bezpečné SMTP odeslání
# =============================================================================

def priprav_koncept_odpovedi(
    email_row: Mapping[str, Any],
    *,
    created_by: str = "3602",
) -> dict[str, Any]:
    """Vygeneruje slušný český návrh odpovědi s `ai` podpisem pro schválení jednatelem (Režim A)."""
    to_addr = str(email_row.get("from_addr") or "").strip()
    from_name = str(email_row.get("from_name") or "").strip()
    orig_subject = str(email_row.get("subject") or "(bez předmětu)").strip()
    subject = orig_subject if orig_subject.lower().startswith("re:") else f"Re: {orig_subject}"
    category = str(email_row.get("category") or "komunikace_klient")
    target_agent_id = str(email_row.get("target_agent_id") or "3602")
    agent_name = AGENT_NAMES.get(target_agent_id, "Anna Sedláčková")
    camel_flagged = bool(email_row.get("camel_flagged"))
    in_reply_to = str(email_row.get("message_id") or "").strip()

    greeting = f"Dobrý den, {from_name}," if from_name and "@" not in from_name else "Dobrý den,"

    camel_note = ""
    if camel_flagged:
        camel_note = (
            "[UPOZORNĚNÍ CaMeL PRO JEDNATELE: Původní zpráva obsahovala podezřelý vzor "
            "prompt-injection. Před odesláním prosím ověřte obsah i adresáta.]\n\n"
        )

    if category == "poptavka_servis":
        if target_agent_id == "3403":
            middle = (
                "děkujeme za Vaši zprávu a poptávku v oblasti elektro revizí. "
                "Váš požadavek jsme zaevidovali a předali našemu reviznímu týmu "
                f"(koordinace: {agent_name}, linka {target_agent_id}).\n\n"
                "Abychom mohli připravit přesný termín a cenovou nabídku, můžete nám prosím "
                "upřesnit adresu objektu, typ instalace a případně termín poslední revize, "
                "pokud ještě nebyly v předchozí zprávě uvedeny?"
            )
        elif target_agent_id == "3404":
            middle = (
                "děkujeme za Váš zájem o školení a kurzy Akademie Polarita. "
                f"Váš dotaz jsme předali koordinaci školení ({agent_name}, linka {target_agent_id}) "
                "a obratem Vám zašleme nejbližší volné termíny i organizační pokyny."
            )
        elif target_agent_id == "3301":
            middle = (
                "děkujeme za Vaši zprávu k e-shopu a elektro materiálu Polarita s.r.o. "
                f"Váš požadavek jsme předali obchodnímu oddělení ({agent_name}, linka {target_agent_id}) "
                "a co nejdříve se Vám ozveme s potvrzením dostupnosti a ceny."
            )
        else:
            middle = (
                "děkujeme za Vaši poptávku pro společnost Polarita s.r.o. "
                "Vaši zprávu jsme zaevidovali a předali příslušnému oddělení "
                f"({agent_name}, linka {target_agent_id}) ke zpracování.\n\n"
                "Ozveme se Vám co nejdříve s návrhem dalšího postupu a termínu. "
                "V případě naléhavé situace nám prosím rovnou zavolejte na +420 217 217 314."
            )
    elif category == "faktura_ocr":
        middle = (
            "děkujeme za zaslání daňového dokladu. "
            "Doklad jsme přijali do naší fakturační evidence (účetní agenda: "
            f"{agent_name}, linka {target_agent_id}) ke kontrole a zpracování.\n\n"
            "Pro budoucí zasílání faktur a daňových dokladů můžete využít také naši "
            "vyhrazenou fakturační adresu fakturace@polarita.cz."
        )
    elif category == "automat_notifikace":
        middle = (
            "děkujeme za zprávu. Tato zpráva byla vyhodnocena jako automatická notifikace; "
            "pokud si přesto přejete odpovědět, upravte prosím text před schválením."
        )
    else:
        middle = (
            "děkujeme za Vaši zprávu. Váš e-mail jsme obdrželi a předali ke zpracování "
            f"příslušnému kolegovi ({agent_name}, linka {target_agent_id}).\n\n"
            "Jakmile budeme mít kompletní podklady, budeme Vás obratem informovat."
        )

    signature = (
        "S pozdravem,\n\n"
        "ai asistentka podatelny — Anna Sedláčková (3602)\n"
        "Polarita s.r.o. (připraveno ai · odesíláno po schválení jednatelem)\n"
        "Tel.: +420 217 217 314 | E-mail: info@polarita.cz | Web: https://www.polarita.cz"
    )

    body_text = f"{camel_note}{greeting}\n\n{middle}\n\n{signature}\n"
    return {
        "posta_id": email_row.get("id"),
        "to_addr": to_addr,
        "subject": subject,
        "body_text": body_text,
        "in_reply_to": in_reply_to,
        "mode": DEFAULT_SEND_MODE,
        "status": "ceka_na_schvaleni",
        "created_by": str(created_by or "3602"),
    }


def is_approved_executive(approved_by: str, profile: Mapping[str, Any] | None = None) -> bool:
    """Ověří, že schvalovatel je jednatel (`1001`)."""
    token = (approved_by or "").strip()
    if token in APPROVED_EXECUTIVE_IDS or token.lower() in {x.lower() for x in APPROVED_EXECUTIVE_IDS}:
        return True
    if profile is not None:
        emp = str(profile.get("employee_id") or "").strip()
        if emp == "1001" and bool(profile.get("is_executive")):
            return True
    return False


def _validate_recipient_email(addr: str) -> str:
    clean = (addr or "").strip()
    if any(ch in clean for ch in ("\r", "\n", "\x00")):
        raise ValueError("Neplatné znaky v adrese příjemce.")
    _name, parsed_addr = parseaddr(clean)
    target = (parsed_addr or clean).strip()
    if not _EMAIL_ADDR_RE.fullmatch(target):
        raise ValueError(f"Neplatná e-mailová adresa příjemce: {clean!r}")
    return target


def verify_smtp_noop(
    config: ForpsiMailConfig,
    *,
    smtp_factory: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Bezpečně ověří přihlášení k Forpsi SMTP TLS pomocí `NOOP` (bez odeslání e-mailu)."""
    if not config.password and smtp_factory is None:
        raise RuntimeError("Chybí heslo FORPSI_MAIL_PASS pro ověření SMTP NOOP.")
    ssl_ctx = ssl.create_default_context()
    client = (
        smtp_factory(config.smtp_host, config.smtp_port, context=ssl_ctx, timeout=20)
        if smtp_factory is not None
        else smtplib.SMTP_SSL(config.smtp_host, config.smtp_port, context=ssl_ctx, timeout=20)
    )
    try:
        client.login(config.user, config.password)
        code, msg_bytes = client.noop()
        msg_str = msg_bytes.decode("utf-8", errors="replace") if isinstance(msg_bytes, (bytes, bytearray)) else str(msg_bytes)
        return {
            "ok": int(code) == 250,
            "code": int(code),
            "message": msg_str,
            "host": config.smtp_host,
            "port": config.smtp_port,
            "user": config.user,
            "send_mode": config.send_mode,
        }
    finally:
        try:
            client.quit()
        except Exception:
            pass


def odesli_schvaleny_koncept(
    koncept_id: int,
    *,
    approved_by: str,
    config: ForpsiMailConfig,
    backend: Any,
    profile: Mapping[str, Any] | None = None,
    smtp_factory: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Odešle schválený koncept z `info@polarita.cz` v Režimu A (`draft_approval`).

    Tvrdé pojistky:
    - Odesílat smí VÝHRADNĚ jednatel (`1001`).
    - Koncept musí existovat a být ve stavu `ceka_na_schvaleni` (zákaz dvojitého odeslání).
    - Režim musí být `draft_approval`.
    """
    if not is_approved_executive(approved_by, profile=profile):
        raise PermissionError("Režim A (draft_approval): odeslání z info@polarita.cz smí schválit výhradně jednatel (1001).")

    if config.send_mode != DEFAULT_SEND_MODE:
        raise PermissionError(f"Nepovolený režim odesílání {config.send_mode!r}; vyžadován Režim A ({DEFAULT_SEND_MODE!r}).")

    draft = backend.get_draft(int(koncept_id))
    if not draft:
        raise LookupError(f"Koncept #{koncept_id} nebyl nalezen.")
    if draft.get("status") != "ceka_na_schvaleni":
        raise ValueError(f"Koncept #{koncept_id} nelze odeslat — aktuální stav je {draft.get('status')!r}.")

    to_addr = _validate_recipient_email(str(draft.get("to_addr") or ""))
    subject = str(draft.get("subject") or "").replace("\r", " ").replace("\n", " ").strip()
    if not subject:
        raise ValueError("Předmět e-mailu nesmí být prázdný.")
    body_text = str(draft.get("body_text") or "").strip()
    if not body_text:
        raise ValueError("Text e-mailu nesmí být prázdný.")

    in_reply_to = str(draft.get("in_reply_to") or "").replace("\r", "").replace("\n", "").strip()
    smtp_msg_id = make_msgid(domain="polarita.cz")

    msg = EmailMessage()
    msg["From"] = f"Polarita s.r.o. <{config.user}>"
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = smtp_msg_id
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg.set_content(body_text, subtype="plain", charset="utf-8")

    if not config.password and smtp_factory is None:
        raise RuntimeError("Chybí heslo FORPSI_MAIL_PASS pro odeslání přes SMTP.")

    ssl_ctx = ssl.create_default_context()
    try:
        client = (
            smtp_factory(config.smtp_host, config.smtp_port, context=ssl_ctx, timeout=20)
            if smtp_factory is not None
            else smtplib.SMTP_SSL(config.smtp_host, config.smtp_port, context=ssl_ctx, timeout=20)
        )
        try:
            client.login(config.user, config.password)
            client.send_message(msg)
        finally:
            try:
                client.quit()
            except Exception:
                pass
    except Exception as exc:
        safe_err = redact_secret(str(exc), config.password)[:600]
        backend.mark_draft_failed(int(koncept_id), error_detail=safe_err)
        raise RuntimeError(f"SMTP odeslání konceptu #{koncept_id} selhalo: {safe_err}") from exc

    updated = backend.mark_draft_sent(
        int(koncept_id),
        approved_by=str(approved_by),
        smtp_message_id=smtp_msg_id,
    )
    if draft.get("posta_id"):
        backend.update_email_status(int(draft["posta_id"]), "odpovezeno")
    return updated


# =============================================================================
# Bezpečné SQL pomocné funkce a PostgreSQL / In-Memory úložiště
# =============================================================================

def _sql_lit(val: Any) -> str:
    s = "" if val is None else str(val)
    if "\x00" in s:
        raise ValueError("NUL byte není v SQL hodnotě povolen.")
    return "'" + s.replace("'", "''") + "'"


def _sql_id(val: Any) -> str:
    s = ("" if val is None else str(val)).strip()
    if not _ID_RE.fullmatch(s):
        raise ValueError(f"Neplatný identifikátor: {s!r}")
    return _sql_lit(s)


def _sql_int(val: Any) -> str:
    return str(int(val))


def _sql_bool(val: Any) -> str:
    return "TRUE" if bool(val) else "FALSE"


def _sql_json(val: Any) -> str:
    raw = json.dumps(val, ensure_ascii=False).encode("utf-8")
    b64 = base64.b64encode(raw).decode("ascii")
    return f"convert_from(decode({_sql_lit(b64)}, 'base64'), 'UTF8')::jsonb"


class InMemoryInfoPostaBackend:
    """In-memory backend pro deterministické jednotkové testy."""

    def __init__(self) -> None:
        self.emails: list[dict[str, Any]] = []
        self.drafts: list[dict[str, Any]] = []
        self._next_email_id = 1
        self._next_draft_id = 1

    def get_existing_uids(self, mailbox: str = DEFAULT_MAILBOX) -> set[int]:
        return {int(r["imap_uid"]) for r in self.emails if r.get("mailbox") == mailbox}

    def save_emails_batch(self, rows: Sequence[Mapping[str, Any]]) -> int:
        inserted = 0
        for row in rows:
            mb = str(row.get("mailbox") or DEFAULT_MAILBOX)
            uid = int(row["imap_uid"])
            if any(r["mailbox"] == mb and int(r["imap_uid"]) == uid for r in self.emails):
                continue
            rec = dict(row)
            rec["id"] = self._next_email_id
            self._next_email_id += 1
            rec.setdefault("ocr_zpracovano", False)
            rec.setdefault("ocr_attachments_state", {})
            rec.setdefault("created_at", datetime.now(timezone.utc).isoformat())
            self.emails.append(rec)
            inserted += 1
        return inserted

    def list_unprocessed_invoice_emails(
        self,
        *,
        mailbox: str = DEFAULT_MAILBOX,
        limit: int = 300,
    ) -> list[dict[str, Any]]:
        """Vyfiltruje nedokončené fakturační e-maily PŘED uplatněním dávkového limitu (N17)."""
        out: list[dict[str, Any]] = []
        for r in self.emails:
            if str(r.get("mailbox") or DEFAULT_MAILBOX) != mailbox:
                continue
            if str(r.get("category") or "") != "faktura_ocr":
                continue
            if bool(r.get("camel_flagged")):
                continue
            if bool(r.get("ocr_zpracovano")):
                continue
            out.append(deepcopy(r))
        out.sort(key=lambda x: (str(x.get("received_at") or ""), int(x.get("id") or 0)))
        return out[: max(1, int(limit))]

    def list_emails(
        self,
        *,
        filtr: str = "vse",
        search: str = "",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        q = (search or "").strip().lower()
        out: list[dict[str, Any]] = []
        for r in self.emails:
            cat = str(r.get("category") or "")
            if filtr == "klienti" and cat not in {"poptavka_servis", "komunikace_klient"}:
                continue
            if filtr == "faktury" and cat != "faktura_ocr":
                continue
            if filtr == "automaty" and cat != "automat_notifikace":
                continue
            if q:
                hay = " ".join(
                    str(r.get(k) or "") for k in ("from_addr", "from_name", "subject", "body_preview", "ocr_invoice_id")
                ).lower()
                if q not in hay:
                    continue
            out.append(deepcopy(r))
        out.sort(key=lambda x: (str(x.get("received_at") or ""), int(x.get("id") or 0)), reverse=True)
        return out[:limit]

    def get_email(self, posta_id: int) -> dict[str, Any] | None:
        for r in self.emails:
            if int(r["id"]) == int(posta_id):
                return deepcopy(r)
        return None

    def update_email_status(self, posta_id: int, status: str) -> None:
        if status not in VALID_EMAIL_STATUSES:
            raise ValueError(f"Neplatný stav zprávy: {status!r}")
        for r in self.emails:
            if int(r["id"]) == int(posta_id):
                r["status"] = status
                return

    def update_email_ocr_invoice_id(self, posta_id: int, ocr_invoice_id: str) -> None:
        clean_id = (ocr_invoice_id or "").strip()
        if clean_id and not _ID_RE.fullmatch(clean_id):
            raise ValueError(f"Neplatné ocr_invoice_id: {clean_id!r}")
        for r in self.emails:
            if int(r["id"]) == int(posta_id):
                r["ocr_invoice_id"] = clean_id
                return

    def update_email_ocr_state(
        self,
        posta_id: int,
        *,
        ocr_invoice_id: str,
        ocr_zpracovano: bool,
        ocr_attachments_state: Mapping[str, Any],
    ) -> None:
        clean_id = (ocr_invoice_id or "").strip()
        if clean_id and not _ID_RE.fullmatch(clean_id):
            raise ValueError(f"Neplatné ocr_invoice_id: {clean_id!r}")
        for r in self.emails:
            if int(r["id"]) == int(posta_id):
                if clean_id:
                    r["ocr_invoice_id"] = clean_id
                r["ocr_zpracovano"] = bool(ocr_zpracovano)
                r["ocr_attachments_state"] = deepcopy(dict(ocr_attachments_state or {}))
                return

    def get_stats(self) -> dict[str, int]:
        stats = {
            "celkem": len(self.emails),
            "klienti_poptavky": 0,
            "poptavka_servis": 0,
            "komunikace_klient": 0,
            "faktura_ocr": 0,
            "automat_notifikace": 0,
            "camel_flagged": 0,
            "koncepty_cekajici": sum(1 for d in self.drafts if d.get("status") == "ceka_na_schvaleni"),
            "koncepty_odeslane": sum(1 for d in self.drafts if d.get("status") == "odeslano"),
        }
        for r in self.emails:
            cat = str(r.get("category") or "")
            if cat in stats:
                stats[cat] += 1
            if cat in {"poptavka_servis", "komunikace_klient"}:
                stats["klienti_poptavky"] += 1
            if r.get("camel_flagged"):
                stats["camel_flagged"] += 1
        return stats

    def create_draft(self, row: Mapping[str, Any]) -> dict[str, Any]:
        rec = {
            "id": self._next_draft_id,
            "posta_id": int(row["posta_id"]) if row.get("posta_id") not in (None, "") else None,
            "to_addr": str(row["to_addr"]).strip(),
            "subject": str(row["subject"]).strip(),
            "body_text": str(row["body_text"]),
            "in_reply_to": str(row.get("in_reply_to") or ""),
            "mode": str(row.get("mode") or DEFAULT_SEND_MODE),
            "status": str(row.get("status") or "ceka_na_schvaleni"),
            "created_by": str(row.get("created_by") or "3602"),
            "approved_by": "",
            "approved_at": None,
            "sent_at": None,
            "smtp_message_id": "",
            "error_detail": "",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        self._next_draft_id += 1
        self.drafts.insert(0, rec)
        if rec["posta_id"] is not None:
            self.update_email_status(rec["posta_id"], "koncept_pripraven")
        return deepcopy(rec)

    def update_draft(self, koncept_id: int, *, to_addr: str, subject: str, body_text: str) -> dict[str, Any] | None:
        for d in self.drafts:
            if int(d["id"]) == int(koncept_id) and d.get("status") == "ceka_na_schvaleni":
                d["to_addr"] = to_addr.strip()
                d["subject"] = subject.strip()
                d["body_text"] = body_text
                return deepcopy(d)
        return None

    def list_drafts(self, *, status: str | None = None, limit: int = 80) -> list[dict[str, Any]]:
        rows = [
            deepcopy(d)
            for d in self.drafts
            if status is None or d.get("status") == status
        ]
        rows.sort(key=lambda x: int(x.get("id") or 0), reverse=True)
        return rows[:limit]

    def get_draft(self, koncept_id: int) -> dict[str, Any] | None:
        for d in self.drafts:
            if int(d["id"]) == int(koncept_id):
                return deepcopy(d)
        return None

    def mark_draft_sent(self, koncept_id: int, *, approved_by: str, smtp_message_id: str) -> dict[str, Any]:
        now_iso = datetime.now(timezone.utc).isoformat()
        for d in self.drafts:
            if int(d["id"]) == int(koncept_id):
                d["status"] = "odeslano"
                d["approved_by"] = approved_by
                d["approved_at"] = now_iso
                d["sent_at"] = now_iso
                d["smtp_message_id"] = smtp_message_id
                d["error_detail"] = ""
                return deepcopy(d)
        raise LookupError(f"Koncept #{koncept_id} nenalezen.")

    def mark_draft_failed(self, koncept_id: int, *, error_detail: str) -> None:
        for d in self.drafts:
            if int(d["id"]) == int(koncept_id):
                d["status"] = "chyba_odeslani"
                d["error_detail"] = error_detail
                return

    def mark_draft_rejected(self, koncept_id: int, *, approved_by: str) -> dict[str, Any]:
        now_iso = datetime.now(timezone.utc).isoformat()
        for d in self.drafts:
            if int(d["id"]) == int(koncept_id):
                d["status"] = "zamitnuto"
                d["approved_by"] = approved_by
                d["approved_at"] = now_iso
                return deepcopy(d)
        raise LookupError(f"Koncept #{koncept_id} nenalezen.")


class PgInfoPostaBackend:
    """Produkční PostgreSQL backend proti `db_erp_lhutnik` (`polarita_vlna34.info_posta*`)."""

    def __init__(
        self,
        *,
        vm: str = DEFAULT_PG_VM,
        database: str = DEFAULT_PG_DATABASE,
        timeout: int = 45,
        psql_runner: Callable[[str], str] | None = None,
    ) -> None:
        self.vm = vm
        self.database = database
        self.timeout = timeout
        self._psql_runner = psql_runner
        self._ocr_cols_ensured = False

    def _run_psql(self, sql: str) -> str:
        if self._psql_runner is not None:
            return self._psql_runner(sql)
        cmd = [
            "incus",
            "exec",
            "-T",
            self.vm,
            "--",
            "runuser",
            "-u",
            "postgres",
            "--",
            "psql",
            "-XqAt",
            "-v",
            "ON_ERROR_STOP=1",
            "-d",
            self.database,
        ]
        done = subprocess.run(cmd, input=sql, capture_output=True, text=True, timeout=self.timeout)
        if done.returncode != 0:
            detail = (done.stderr or done.stdout or "").strip()
            raise RuntimeError(f"PostgreSQL dotaz ({self.vm}/{self.database}) selhal: {detail}")
        return done.stdout.strip()

    def _ensure_ocr_tracking_columns(self) -> None:
        if self._ocr_cols_ensured:
            return
        self._run_psql(
            "ALTER TABLE polarita_vlna34.info_posta "
            "ADD COLUMN IF NOT EXISTS ocr_zpracovano BOOLEAN NOT NULL DEFAULT FALSE;\n"
            "ALTER TABLE polarita_vlna34.info_posta "
            "ADD COLUMN IF NOT EXISTS ocr_attachments_state JSONB NOT NULL DEFAULT '{}'::jsonb;"
        )
        self._ocr_cols_ensured = True

    def _query_json(self, inner_sql: str) -> list[dict[str, Any]]:
        wrapped = (
            "SELECT coalesce(json_agg(t), '[]'::json)::text "
            "FROM (" + inner_sql + ") t;"
        )
        raw = self._run_psql(wrapped)
        if not raw:
            return []
        data = json.loads(raw)
        return data if isinstance(data, list) else []

    def get_existing_uids(self, mailbox: str = DEFAULT_MAILBOX) -> set[int]:
        raw = self._run_psql(
            "SELECT imap_uid FROM polarita_vlna34.info_posta WHERE mailbox = "
            + _sql_lit(mailbox)
            + ";"
        )
        if not raw:
            return set()
        return {int(line.strip()) for line in raw.splitlines() if line.strip().isdigit()}

    def save_emails_batch(self, rows: Sequence[Mapping[str, Any]]) -> int:
        if not rows:
            return 0
        self._ensure_ocr_tracking_columns()
        total_inserted = 0
        # Zapisujeme v dávkách po 40 záznamech v jedné transakci (rychlé a bezpečné i pro 600+ zpráv)
        for start in range(0, len(rows), 40):
            chunk = rows[start : start + 40]
            stmts: list[str] = ["BEGIN;"]
            for row in chunk:
                att_names = list(row.get("attachment_names") or [])
                att_state = row.get("ocr_attachments_state")
                if not isinstance(att_state, Mapping):
                    att_state = {}
                stmts.append(
                    "INSERT INTO polarita_vlna34.info_posta ("
                    "mailbox, imap_uid, message_id, received_at, from_addr, from_name, to_addr, "
                    "subject, body_preview, body_text, has_attachments, attachment_names, "
                    "category, priority, target_agent_id, camel_flagged, ocr_invoice_id, "
                    "ocr_zpracovano, ocr_attachments_state, status"
                    ") VALUES ("
                    + ", ".join([
                        _sql_lit(row.get("mailbox") or DEFAULT_MAILBOX),
                        _sql_int(row["imap_uid"]),
                        _sql_lit(row.get("message_id") or ""),
                        _sql_lit(row.get("received_at") or datetime.now(timezone.utc).isoformat()) + "::timestamptz",
                        _sql_lit(row.get("from_addr") or ""),
                        _sql_lit(row.get("from_name") or ""),
                        _sql_lit(row.get("to_addr") or ""),
                        _sql_lit(row.get("subject") or ""),
                        _sql_lit(row.get("body_preview") or ""),
                        _sql_lit(row.get("body_text") or ""),
                        _sql_bool(row.get("has_attachments")),
                        _sql_json(att_names),
                        _sql_id(row.get("category") or "komunikace_klient"),
                        _sql_id(row.get("priority") or "P3"),
                        _sql_id(row.get("target_agent_id") or "3602"),
                        _sql_bool(row.get("camel_flagged")),
                        _sql_lit(row.get("ocr_invoice_id") or ""),
                        _sql_bool(row.get("ocr_zpracovano")),
                        _sql_json(dict(att_state)),
                        _sql_id(row.get("status") or "nova"),
                    ])
                    + ") ON CONFLICT (mailbox, imap_uid) DO NOTHING RETURNING id;"
                )
            stmts.append("COMMIT;")
            out = self._run_psql("\n".join(stmts))
            total_inserted += sum(1 for ln in out.splitlines() if ln.strip().isdigit())
        return total_inserted

    def list_unprocessed_invoice_emails(
        self,
        *,
        mailbox: str = DEFAULT_MAILBOX,
        limit: int = 300,
    ) -> list[dict[str, Any]]:
        """Vyfiltruje nedokončené fakturační e-maily v SQL PŘED aplikací `LIMIT` (N17)."""
        self._ensure_ocr_tracking_columns()
        return self._query_json(
            "SELECT id, mailbox, imap_uid, message_id, received_at, "
            "from_addr, from_name, to_addr, subject, body_preview, body_text, "
            "has_attachments, attachment_names, category, priority, target_agent_id, "
            "camel_flagged, ocr_invoice_id, ocr_zpracovano, ocr_attachments_state, status, created_at "
            "FROM polarita_vlna34.info_posta "
            "WHERE mailbox = " + _sql_lit(mailbox) + " "
            "AND category = 'faktura_ocr' "
            "AND camel_flagged IS NOT TRUE "
            "AND ocr_zpracovano IS NOT TRUE "
            "ORDER BY received_at ASC, id ASC "
            "LIMIT " + _sql_int(max(1, int(limit)))
        )

    def list_emails(
        self,
        *,
        filtr: str = "vse",
        search: str = "",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        if filtr == "klienti":
            clauses.append("category IN ('poptavka_servis', 'komunikace_klient')")
        elif filtr == "faktury":
            clauses.append("category = 'faktura_ocr'")
        elif filtr == "automaty":
            clauses.append("category = 'automat_notifikace'")
        q = (search or "").strip()
        if q:
            lit_q = _sql_lit(q.lower())
            clauses.append(
                "(strpos(lower(from_addr), " + lit_q + ") > 0 "
                "OR strpos(lower(from_name), " + lit_q + ") > 0 "
                "OR strpos(lower(subject), " + lit_q + ") > 0 "
                "OR strpos(lower(body_preview), " + lit_q + ") > 0 "
                "OR strpos(lower(ocr_invoice_id), " + lit_q + ") > 0)"
            )
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return self._query_json(
            "SELECT id, mailbox, imap_uid, message_id, received_at, "
            "to_char(received_at AT TIME ZONE 'Europe/Prague', 'YYYY-MM-DD HH24:MI') AS received_cz, "
            "from_addr, from_name, to_addr, subject, body_preview, body_text, "
            "has_attachments, attachment_names, category, priority, target_agent_id, "
            "camel_flagged, ocr_invoice_id, status, created_at "
            "FROM polarita_vlna34.info_posta"
            + where
            + " ORDER BY received_at DESC, id DESC LIMIT "
            + _sql_int(min(max(int(limit), 1), 300))
        )

    def get_email(self, posta_id: int) -> dict[str, Any] | None:
        rows = self._query_json(
            "SELECT id, mailbox, imap_uid, message_id, received_at, from_addr, from_name, to_addr, "
            "subject, body_preview, body_text, has_attachments, attachment_names, category, priority, "
            "target_agent_id, camel_flagged, ocr_invoice_id, status, created_at "
            "FROM polarita_vlna34.info_posta WHERE id = "
            + _sql_int(posta_id)
            + " LIMIT 1"
        )
        return rows[0] if rows else None

    def update_email_status(self, posta_id: int, status: str) -> None:
        if status not in VALID_EMAIL_STATUSES:
            raise ValueError(f"Neplatný stav zprávy: {status!r}")
        self._run_psql(
            "UPDATE polarita_vlna34.info_posta SET status = "
            + _sql_id(status)
            + " WHERE id = "
            + _sql_int(posta_id)
            + ";"
        )

    def update_email_ocr_invoice_id(self, posta_id: int, ocr_invoice_id: str) -> None:
        clean_id = (ocr_invoice_id or "").strip()
        val_sql = _sql_id(clean_id) if clean_id else _sql_lit("")
        self._run_psql(
            "UPDATE polarita_vlna34.info_posta SET ocr_invoice_id = "
            + val_sql
            + " WHERE id = "
            + _sql_int(posta_id)
            + ";"
        )

    def update_email_ocr_state(
        self,
        posta_id: int,
        *,
        ocr_invoice_id: str,
        ocr_zpracovano: bool,
        ocr_attachments_state: Mapping[str, Any],
    ) -> None:
        self._ensure_ocr_tracking_columns()
        clean_id = (ocr_invoice_id or "").strip()
        assignments = [
            "ocr_zpracovano = " + _sql_bool(ocr_zpracovano),
            "ocr_attachments_state = " + _sql_json(dict(ocr_attachments_state or {})),
        ]
        if clean_id:
            assignments.append("ocr_invoice_id = " + _sql_id(clean_id))
        self._run_psql(
            "UPDATE polarita_vlna34.info_posta SET "
            + ", ".join(assignments)
            + " WHERE id = "
            + _sql_int(posta_id)
            + ";"
        )

    def get_stats(self) -> dict[str, int]:
        rows = self._query_json(
            "SELECT "
            "(SELECT count(*) FROM polarita_vlna34.info_posta) AS celkem, "
            "(SELECT count(*) FROM polarita_vlna34.info_posta WHERE category IN ('poptavka_servis','komunikace_klient')) AS klienti_poptavky, "
            "(SELECT count(*) FROM polarita_vlna34.info_posta WHERE category = 'poptavka_servis') AS poptavka_servis, "
            "(SELECT count(*) FROM polarita_vlna34.info_posta WHERE category = 'komunikace_klient') AS komunikace_klient, "
            "(SELECT count(*) FROM polarita_vlna34.info_posta WHERE category = 'faktura_ocr') AS faktura_ocr, "
            "(SELECT count(*) FROM polarita_vlna34.info_posta WHERE category = 'automat_notifikace') AS automat_notifikace, "
            "(SELECT count(*) FROM polarita_vlna34.info_posta WHERE camel_flagged IS TRUE) AS camel_flagged, "
            "(SELECT count(*) FROM polarita_vlna34.info_posta_koncept WHERE status = 'ceka_na_schvaleni') AS koncepty_cekajici, "
            "(SELECT count(*) FROM polarita_vlna34.info_posta_koncept WHERE status = 'odeslano') AS koncepty_odeslane"
        )
        if not rows:
            return {
                "celkem": 0,
                "klienti_poptavky": 0,
                "poptavka_servis": 0,
                "komunikace_klient": 0,
                "faktura_ocr": 0,
                "automat_notifikace": 0,
                "camel_flagged": 0,
                "koncepty_cekajici": 0,
                "koncepty_odeslane": 0,
            }
        return {k: int(v or 0) for k, v in rows[0].items()}

    def create_draft(self, row: Mapping[str, Any]) -> dict[str, Any]:
        posta_sql = _sql_int(row["posta_id"]) if row.get("posta_id") not in (None, "") else "NULL"
        sql = (
            "WITH ins AS ("
            "  INSERT INTO polarita_vlna34.info_posta_koncept ("
            "    posta_id, to_addr, subject, body_text, in_reply_to, mode, status, created_by"
            "  ) VALUES ("
            + ", ".join([
                posta_sql,
                _sql_lit(row["to_addr"]),
                _sql_lit(row["subject"]),
                _sql_lit(row["body_text"]),
                _sql_lit(row.get("in_reply_to") or ""),
                _sql_id(row.get("mode") or DEFAULT_SEND_MODE),
                _sql_id(row.get("status") or "ceka_na_schvaleni"),
                _sql_lit(row.get("created_by") or "3602"),
            ])
            + ") RETURNING id, posta_id, to_addr, subject, body_text, in_reply_to, mode, status, "
            "created_by, approved_by, approved_at, sent_at, smtp_message_id, error_detail, created_at"
            ") SELECT coalesce(json_agg(ins), '[]'::json)::text FROM ins;"
        )
        raw = self._run_psql(sql)
        rows = json.loads(raw) if raw else []
        created = rows[0] if rows else {}
        if created.get("posta_id"):
            self.update_email_status(int(created["posta_id"]), "koncept_pripraven")
        return created

    def update_draft(self, koncept_id: int, *, to_addr: str, subject: str, body_text: str) -> dict[str, Any] | None:
        sql = (
            "WITH upd AS ("
            "  UPDATE polarita_vlna34.info_posta_koncept SET "
            "    to_addr = " + _sql_lit(to_addr.strip()) + ", "
            "    subject = " + _sql_lit(subject.strip()) + ", "
            "    body_text = " + _sql_lit(body_text) + " "
            "  WHERE id = " + _sql_int(koncept_id) + " AND status = 'ceka_na_schvaleni' "
            "  RETURNING id, posta_id, to_addr, subject, body_text, in_reply_to, mode, status, "
            "  created_by, approved_by, approved_at, sent_at, smtp_message_id, error_detail, created_at"
            ") SELECT coalesce(json_agg(upd), '[]'::json)::text FROM upd;"
        )
        raw = self._run_psql(sql)
        rows = json.loads(raw) if raw else []
        return rows[0] if rows else None

    def list_drafts(self, *, status: str | None = None, limit: int = 80) -> list[dict[str, Any]]:
        where = (" WHERE status = " + _sql_id(status)) if status else ""
        return self._query_json(
            "SELECT id, posta_id, to_addr, subject, body_text, in_reply_to, mode, status, "
            "created_by, approved_by, approved_at, sent_at, smtp_message_id, error_detail, created_at, "
            "to_char(created_at AT TIME ZONE 'Europe/Prague', 'YYYY-MM-DD HH24:MI') AS created_cz "
            "FROM polarita_vlna34.info_posta_koncept"
            + where
            + " ORDER BY id DESC LIMIT "
            + _sql_int(min(max(int(limit), 1), 200))
        )

    def get_draft(self, koncept_id: int) -> dict[str, Any] | None:
        rows = self._query_json(
            "SELECT id, posta_id, to_addr, subject, body_text, in_reply_to, mode, status, "
            "created_by, approved_by, approved_at, sent_at, smtp_message_id, error_detail, created_at "
            "FROM polarita_vlna34.info_posta_koncept WHERE id = "
            + _sql_int(koncept_id)
            + " LIMIT 1"
        )
        return rows[0] if rows else None

    def mark_draft_sent(self, koncept_id: int, *, approved_by: str, smtp_message_id: str) -> dict[str, Any]:
        sql = (
            "WITH upd AS ("
            "  UPDATE polarita_vlna34.info_posta_koncept SET "
            "    status = 'odeslano', "
            "    approved_by = " + _sql_lit(approved_by) + ", "
            "    approved_at = NOW(), "
            "    sent_at = NOW(), "
            "    smtp_message_id = " + _sql_lit(smtp_message_id) + ", "
            "    error_detail = '' "
            "  WHERE id = " + _sql_int(koncept_id) + " "
            "  RETURNING id, posta_id, to_addr, subject, body_text, in_reply_to, mode, status, "
            "  created_by, approved_by, approved_at, sent_at, smtp_message_id, error_detail, created_at"
            ") SELECT coalesce(json_agg(upd), '[]'::json)::text FROM upd;"
        )
        raw = self._run_psql(sql)
        rows = json.loads(raw) if raw else []
        if not rows:
            raise LookupError(f"Koncept #{koncept_id} nenalezen.")
        return rows[0]

    def mark_draft_failed(self, koncept_id: int, *, error_detail: str) -> None:
        self._run_psql(
            "UPDATE polarita_vlna34.info_posta_koncept SET "
            "status = 'chyba_odeslani', error_detail = " + _sql_lit(error_detail) + " "
            "WHERE id = " + _sql_int(koncept_id) + ";"
        )

    def mark_draft_rejected(self, koncept_id: int, *, approved_by: str) -> dict[str, Any]:
        sql = (
            "WITH upd AS ("
            "  UPDATE polarita_vlna34.info_posta_koncept SET "
            "    status = 'zamitnuto', approved_by = " + _sql_lit(approved_by) + ", approved_at = NOW() "
            "  WHERE id = " + _sql_int(koncept_id) + " "
            "  RETURNING id, posta_id, to_addr, subject, body_text, in_reply_to, mode, status, "
            "  created_by, approved_by, approved_at, sent_at, smtp_message_id, error_detail, created_at"
            ") SELECT coalesce(json_agg(upd), '[]'::json)::text FROM upd;"
        )
        raw = self._run_psql(sql)
        rows = json.loads(raw) if raw else []
        if not rows:
            raise LookupError(f"Koncept #{koncept_id} nenalezen.")
        return rows[0]


# =============================================================================
# Parser příchozích platebních avíz České spořitelny (6359094389/0800)
# a automatické idempotentní párování objednávek
# =============================================================================

_CS_SENDER_DOMAIN_RE = re.compile(
    r"(?i)(?:@|\.)(?:csas\.cz|ceskasporitelna\.cz|george\.cz|servis24\.cz)\b"
)
_CS_CONTEXT_RE = re.compile(
    r"(?i)(?:česk[áé]\s+spořiteln|cesk[ae]\s+sporiteln|george|servis\s*24|"
    r"av[íi]zo|pohyb\s+na\s+účtu|pohyb\s+na\s+uctu|příchozí\s+platb|prichozi\s+platb|"
    r"připsán[íi]\s+platb|pripsan[íi]\s+platb|oznámení\s+o\s+pohybu|oznameni\s+o\s+pohybu|"
    r"kreditn[íi]\s+(?:pohyb|transakce|obrat))"
)
_CS_ACCOUNT_MATCH_RE = re.compile(
    r"(?i)(?:6359094389\s*/\s*0800|CZ55\s*0800\s*0000\s*0063\s*5909\s*4389)"
)
_CS_CREDIT_HINT_RE = re.compile(
    r"(?i)(?:příchozí|prichozi|připsán|pripsan|kredit|příjem|prijem|úhrada\s+na\s+účet|uhrada\s+na\s+ucet|"
    r"přijatá\s+platba|prijata\s+platba|došlá\s+platba|dosla\s+platba)"
)
_CS_DEBIT_HINT_RE = re.compile(
    r"(?i)(?:odchozí|odchozi|odepsán|odepsan|debet|výdaj|vydaj|platba\s+kartou|inkaso\s+z\s+účtu|úhrada\s+z\s+účtu)"
)
_CS_AMOUNT_LABELED_RE = re.compile(
    r"(?i)(?:částka|castka|připsaná\s+částka|pripsana\s+castka|suma|obrat|amount)\s*[:\-]?\s*"
    r"([+\-−]?)\s*([0-9][0-9 \u00a0\u202f.,]*)\s*(CZK|Kč|Kc)(?!\w)"
)
_CS_AMOUNT_GENERIC_RE = re.compile(
    r"(?i)(?<![0-9.,])([+\-−]?)\s*([0-9][0-9 \u00a0\u202f.,]*)\s*(CZK|Kč|Kc)(?!\w)"
)
_CS_VS_RE = re.compile(
    r"(?i)(?:variabiln[íi]\s+symbol|var\.?\s*symbol|\bVS)\s*[:=\-]?\s*([0-9][0-9 \u00a0]{0,13})"
)
_CS_KS_RE = re.compile(
    r"(?i)(?:konstantn[íi]\s+symbol|konst\.?\s*symbol|\bKS)\s*[:=\-]?\s*([0-9]{1,10})\b"
)
_CS_SS_RE = re.compile(
    r"(?i)(?:specifick[ýy]\s+symbol|spec\.?\s*symbol|\bSS)\s*[:=\-]?\s*([0-9]{1,10})\b"
)
_CS_DATE_LABELED_RE = re.compile(
    r"(?i)(?:datum\s+(?:zaúčtování|zauctovani|transakce|platby|připsání|pripsani|pohybu|splatnosti)|datum|dne)\s*[:\-]?\s*"
    r"(\d{1,2}\.\s*\d{1,2}\.\s*\d{4}|\d{4}-\d{2}-\d{2})"
)
_CS_SENDER_ACCOUNT_RE = re.compile(
    r"(?i)(?:protiúčet|protiucet|účet\s+protistrany|ucet\s+protistrany|účet\s+plátce|ucet\s+platce|z\s+účtu|z\s+uctu)\s*[:\-]?\s*"
    r"((?:[0-9]{1,6}-)?[0-9]{2,10}\s*/\s*[0-9]{4}|[A-Z]{2}[0-9]{2}[A-Z0-9 ]{10,30})"
)
_CS_SENDER_NAME_RE = re.compile(
    r"(?i)(?:název\s+protistrany|nazev\s+protistrany|plátce|platce|odesílatel|odesilatel)\s*[:\-]\s*([^\r\n]{2,140})"
)
_CS_MESSAGE_RE = re.compile(
    r"(?i)(?:zpráva\s+pro\s+příjemce|zprava\s+pro\s+prijemce|poznámka|poznamka|popis\s+platby|av[íi]zo\s+pro\s+příjemce)\s*[:\-]\s*([^\r\n]{1,200})"
)
_CS_TX_ID_RE = re.compile(
    r"(?i)(?:id\s+transakce|číslo\s+transakce|cislo\s+transakce|reference\s+(?:banky|platby|transakce)|"
    r"číslo\s+položky|cislo\s+polozky|id\s+pohybu)\s*[:\-]\s*([A-Za-z0-9._:/-]{4,96})"
)


_CS_TRUSTED_BANK_DOMAINS: tuple[str, ...] = (
    "csas.cz",
    "ceskasporitelna.cz",
    "george.cz",
    "servis24.cz",
)
_ACADEMY_COURSE_SKUS: frozenset[str] = frozenset({
    "AKAD-POUCENA",
    "AKAD-E2A-ELEKTRO",
    "AKAD-E2A-VEDOUCI",
    "AKAD-TRENAZER-RT",
})
_SENSITIVE_KEY_TOKENS: tuple[str, ...] = (
    "temp_password",
    "password",
    "heslo",
    "token",
    "secret",
    "api_key",
    "passphrase",
    "authorization",
)


def _domain_matches_cs_bank(domain: str) -> bool:
    dom = str(domain or "").strip().lower().lstrip("@").strip("<>\"'();,")
    if "@" in dom:
        dom = dom.rsplit("@", 1)[-1]
    return any(dom == base or dom.endswith("." + base) for base in _CS_TRUSTED_BANK_DOMAINS)


def verify_cs_avizo_sender_trust(
    parsed: ParsedEmailMessage | Mapping[str, Any],
    *,
    has_bank_tx_id: bool,
) -> tuple[bool, bool, str, str]:
    """Vyhodnotí důvěryhodnost původu bankovní transakce.

    Vrací `(mail_origin_verified, bank_settlement_confirmed, settlement_source, trust_reason)`:
    - `bank_settlement_confirmed=True` (`settlement_source="bank_api_confirmed"`): výhradně při přímém
      autentizovaném bankovním API / potvrzeném bankovním výpisu (`bank_settlement_confirmed=True` / `bank_api_verified=True`).
    - `mail_origin_verified=True` (`settlement_source="email_avizo_dkim_verified"`): ověřená hlavička
      `Authentication-Results` / `ARC-Authentication-Results` s `dkim=pass` pro bankovní doménu ČS (`csas.cz`)
      A současně `spf=pass` A přítomným unikátním bankovním `tx_id`.
    - Jinak `(False, False, "unverified_email", důvod)`.
    """
    if isinstance(parsed, Mapping):
        if bool(parsed.get("bank_settlement_confirmed")) or bool(parsed.get("bank_api_verified")):
            return True, True, "bank_api_confirmed", "bank_api_verified"
        headers_map = parsed.get("headers") if isinstance(parsed.get("headers"), Mapping) else {}
    else:
        headers_map = parsed.headers if isinstance(parsed.headers, Mapping) else {}

    auth_blocks: list[str] = []
    for k, v in headers_map.items():
        if str(k).strip().lower() in {"authentication-results", "arc-authentication-results"} and v:
            auth_blocks.append(str(v))

    if not auth_blocks:
        return False, False, "unverified_email", "chybí hlavička Authentication-Results / ARC-Authentication-Results"

    dkim_bank_pass = False
    spf_pass = False
    for block in auth_blocks:
        for clause in re.split(r"[;\r\n]+", block):
            c = clause.strip()
            if not c:
                continue
            if re.search(r"(?i)\bdkim=pass\b", c):
                for m_dom in re.finditer(r"(?i)\bheader\.[di]=([^\s;]+)", c):
                    if _domain_matches_cs_bank(m_dom.group(1)):
                        dkim_bank_pass = True
                        break
            if re.search(r"(?i)\bspf=pass\b", c):
                m_mf = re.search(r"(?i)\bsmtp\.(?:mailfrom|helo)=([^\s;]+)", c)
                if m_mf is None or _domain_matches_cs_bank(m_mf.group(1)):
                    spf_pass = True

    if not dkim_bank_pass:
        return False, False, "unverified_email", "chybí dkim=pass zarovnaný s bankovní doménou csas.cz"
    if not spf_pass:
        return False, False, "unverified_email", "chybí spf=pass pro bankovní doménu csas.cz"
    if not has_bank_tx_id:
        return False, False, "unverified_email", "chybí unikátní bankovní tx_id v avízu"
    return True, False, "email_avizo_dkim_verified", "dkim=pass(csas.cz)+spf=pass+bank_tx_id"


def _sanitize_sensitive_payload(obj: Any, *, redact_values: Sequence[str] = ()) -> Any:
    """Rekurzivně odstraní hesla, tokeny a tajné hodnoty z reportů a logů (Závazné pravidlo #1)."""
    if isinstance(obj, Mapping):
        clean: dict[str, Any] = {}
        for k, v in obj.items():
            k_low = str(k).strip().lower()
            if k_low == "temp_password":
                clean["temp_password_generated"] = bool(v)
                continue
            if k_low == "temp_password_generated":
                clean["temp_password_generated"] = bool(v)
                continue
            if any(tok in k_low for tok in _SENSITIVE_KEY_TOKENS):
                continue
            clean[str(k)] = _sanitize_sensitive_payload(v, redact_values=redact_values)
        return clean
    if isinstance(obj, list):
        return [_sanitize_sensitive_payload(item, redact_values=redact_values) for item in obj]
    if isinstance(obj, tuple):
        return [_sanitize_sensitive_payload(item, redact_values=redact_values) for item in obj]
    if isinstance(obj, str) and redact_values:
        out = obj
        for secret_val in redact_values:
            if secret_val and secret_val in out:
                out = out.replace(secret_val, "[REDACTED]")
        return out
    return obj


def _extract_order_course_skus(order: Mapping[str, Any]) -> list[str]:
    """Vrátí seznam kurzových SKU Akademie Polarita z položek / metadat objednávky."""
    meta = order.get("metadata") if isinstance(order.get("metadata"), Mapping) else {}
    skus: list[str] = []
    raw_items = order.get("items")
    if isinstance(raw_items, Sequence) and not isinstance(raw_items, (str, bytes)):
        for item in raw_items:
            if not isinstance(item, Mapping):
                continue
            cand_sku = str(
                item.get("variant_sku")
                or item.get("sku")
                or item.get("course_shortname")
                or item.get("course")
                or ""
            ).strip().upper()
            if cand_sku in _ACADEMY_COURSE_SKUS and cand_sku not in skus:
                skus.append(cand_sku)
    for fallback_key in ("course_shortname", "course", "sku"):
        cand_sku = str(order.get(fallback_key) or meta.get(fallback_key) or "").strip().upper()
        if cand_sku in _ACADEMY_COURSE_SKUS and cand_sku not in skus:
            skus.append(cand_sku)
    return skus


@dataclass(frozen=True)
class ParsedCsPaymentAvizo:
    """Strukturovaný záznam příchozí platby z avíza České spořitelny pro `6359094389/0800`."""

    tx_id: str
    message_id: str
    imap_uid: int
    account: str
    direction: str
    amount_hellers: int
    amount_czk: float
    currency: str
    vs: str
    ks: str
    ss: str
    payment_date: str
    sender_account: str
    sender_name: str
    message_for_recipient: str
    raw_subject: str
    has_bank_tx_id: bool = True
    mail_origin_verified: bool = False
    bank_settlement_confirmed: bool = False
    settlement_source: str = "unverified_email"
    trust_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "tx_id": self.tx_id,
            "message_id": self.message_id,
            "imap_uid": self.imap_uid,
            "account": self.account,
            "direction": self.direction,
            "amount_hellers": self.amount_hellers,
            "amount_czk": self.amount_czk,
            "currency": self.currency,
            "vs": self.vs,
            "ks": self.ks,
            "ss": self.ss,
            "payment_date": self.payment_date,
            "sender_account": self.sender_account,
            "sender_name": self.sender_name,
            "message_for_recipient": self.message_for_recipient,
            "raw_subject": self.raw_subject,
            "has_bank_tx_id": self.has_bank_tx_id,
            "mail_origin_verified": self.mail_origin_verified,
            "bank_settlement_confirmed": self.bank_settlement_confirmed,
            "settlement_source": self.settlement_source,
            "trust_reason": self.trust_reason,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ParsedCsPaymentAvizo":
        return cls(
            tx_id=str(data.get("tx_id") or ""),
            message_id=str(data.get("message_id") or ""),
            imap_uid=int(data.get("imap_uid") or 0),
            account=str(data.get("account") or POLARITA_CS_ACCOUNT),
            direction=str(data.get("direction") or "credit"),
            amount_hellers=int(data.get("amount_hellers") or 0),
            amount_czk=float(data.get("amount_czk") or 0.0),
            currency=str(data.get("currency") or "CZK").strip().upper(),
            vs=str(data.get("vs") or ""),
            ks=str(data.get("ks") or ""),
            ss=str(data.get("ss") or ""),
            payment_date=str(data.get("payment_date") or ""),
            sender_account=str(data.get("sender_account") or ""),
            sender_name=str(data.get("sender_name") or ""),
            message_for_recipient=str(data.get("message_for_recipient") or ""),
            raw_subject=str(data.get("raw_subject") or ""),
            has_bank_tx_id=bool(data.get("has_bank_tx_id", False)),
            mail_origin_verified=bool(data.get("mail_origin_verified", False)),
            bank_settlement_confirmed=bool(data.get("bank_settlement_confirmed", False)),
            settlement_source=str(data.get("settlement_source") or "unverified_email"),
            trust_reason=str(data.get("trust_reason") or ""),
        )


def _decimal_to_hellers(amount: Decimal) -> int:
    return int((amount * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _hellers_to_czk(hellers: int) -> float:
    return float((Decimal(int(hellers)) / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _parse_cs_date_token(raw_date: str, fallback_iso: str = "") -> str:
    txt = str(raw_date or "").strip()
    m_iso = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", txt)
    if m_iso:
        return f"{m_iso.group(1)}-{m_iso.group(2)}-{m_iso.group(3)}"
    m_cz = re.fullmatch(r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})", txt)
    if m_cz:
        day, month, year = int(m_cz.group(1)), int(m_cz.group(2)), int(m_cz.group(3))
        if 1 <= month <= 12 and 1 <= day <= 31:
            return f"{year:04d}-{month:02d}-{day:02d}"
    if fallback_iso and len(fallback_iso) >= 10 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", fallback_iso[:10]):
        return fallback_iso[:10]
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _extract_email_fields_for_cs(parsed: ParsedEmailMessage | Mapping[str, Any]) -> tuple[str, str, str, str, int, str]:
    if isinstance(parsed, ParsedEmailMessage):
        return (
            parsed.from_addr,
            parsed.subject,
            parsed.body_text,
            parsed.message_id,
            int(parsed.imap_uid),
            parsed.received_at,
        )
    return (
        str(parsed.get("from_addr") or ""),
        str(parsed.get("subject") or ""),
        str(parsed.get("body_text") or parsed.get("body_preview") or ""),
        str(parsed.get("message_id") or ""),
        int(parsed.get("imap_uid") or 0),
        str(parsed.get("received_at") or ""),
    )


def is_cs_payment_avizo_email(parsed: ParsedEmailMessage | Mapping[str, Any]) -> bool:
    """Rozpozná e-mailové bankovní avízo České spořitelny pro firemní účet `6359094389/0800`."""
    from_addr, subject, body_text, _msg_id, _uid, _rec_at = _extract_email_fields_for_cs(parsed)
    combined = f"{subject}\n{body_text[:12000]}"
    if not _CS_ACCOUNT_MATCH_RE.search(combined):
        return False
    from_is_cs = bool(_CS_SENDER_DOMAIN_RE.search(from_addr or ""))
    has_cs_context = bool(_CS_CONTEXT_RE.search(combined))
    return from_is_cs or has_cs_context


def _parse_cs_amount_token(raw_num: str) -> Decimal | None:
    """Bezpečně a fail-closed naparsuje částku z ČS avíza včetně tvarů `1.490,00`, `1 490,00` a `1,490.00`.

    Nejednoznačné nebo poškozené tvary (např. `1.490` bez haléřů, `1.49,00`, `1 49,00`, `1.23.45`, `1.490,000`)
    odmítne návratem `None`, nikdy neodřízne tisíce.
    """
    token = str(raw_num or "").strip()
    if not token:
        return None
    if not re.fullmatch(r"[0-9][0-9 \u00a0\u202f.,]*[0-9]|[0-9]", token):
        return None
    if re.search(r"[.,]{2,}|[ \u00a0\u202f][.,]|[.,][ \u00a0\u202f]", token):
        return None

    has_space = bool(re.search(r"[ \u00a0\u202f]", token))
    has_dot = "." in token
    has_comma = "," in token

    normalized: str | None = None
    if has_space:
        if re.fullmatch(r"[0-9]{1,3}(?:[ \u00a0\u202f][0-9]{3})+(?:[.,][0-9]{1,2})?", token):
            normalized = re.sub(r"[ \u00a0\u202f]+", "", token).replace(",", ".")
        else:
            return None
    elif has_dot and has_comma:
        if re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{3})+,[0-9]{1,2}", token):
            normalized = token.replace(".", "").replace(",", ".")
        elif re.fullmatch(r"[0-9]{1,3}(?:,[0-9]{3})+\.[0-9]{1,2}", token):
            normalized = token.replace(",", "")
        else:
            return None
    elif has_dot:
        if re.fullmatch(r"[0-9]+\.[0-9]{1,2}", token):
            normalized = token
        else:
            return None
    elif has_comma:
        if re.fullmatch(r"[0-9]+,[0-9]{1,2}", token):
            normalized = token.replace(",", ".")
        else:
            return None
    else:
        if re.fullmatch(r"[0-9]+", token):
            normalized = token
        else:
            return None

    try:
        dec = Decimal(normalized)
    except InvalidOperation:
        return None
    return dec if dec > 0 else None


def parse_cs_payment_avizo(parsed: ParsedEmailMessage | Mapping[str, Any]) -> ParsedCsPaymentAvizo | None:
    """Naparsuje příchozí (kreditní) platební avízo České spořitelny pro účet `6359094389/0800`.

    Odchozí platby (debet / záporná částka), nejednoznačné/poškozené částky, zprávy bez našeho účtu
    nebo s CaMeL injekcí vrací `None`.
    """
    from_addr, subject, body_text, message_id, imap_uid, received_at = _extract_email_fields_for_cs(parsed)
    if not is_cs_payment_avizo_email(parsed):
        return None
    camel_flagged, _reasons = detect_camel_prompt_injection(subject, body_text)
    if camel_flagged:
        return None

    combined = f"{subject}\n{body_text[:12000]}"
    labeled_match = _CS_AMOUNT_LABELED_RE.search(combined)
    amount_match = labeled_match if labeled_match is not None else _CS_AMOUNT_GENERIC_RE.search(combined)
    if not amount_match:
        return None
    sign_tok, raw_num, _curr = amount_match.group(1), amount_match.group(2), amount_match.group(3)
    if sign_tok in {"-", "−"}:
        return None

    has_debit = bool(_CS_DEBIT_HINT_RE.search(combined))
    has_credit = bool(_CS_CREDIT_HINT_RE.search(combined)) or sign_tok == "+"
    if has_debit and not has_credit:
        return None

    dec_amount = _parse_cs_amount_token(raw_num)
    if dec_amount is None or dec_amount <= 0:
        return None
    amount_hellers = _decimal_to_hellers(dec_amount)
    if amount_hellers <= 0:
        return None

    vs_clean = ""
    vs_match = _CS_VS_RE.search(combined)
    if vs_match:
        vs_digits = re.sub(r"[^0-9]", "", vs_match.group(1))
        if 1 <= len(vs_digits) <= 10 and int(vs_digits) > 0:
            vs_clean = vs_digits
    if not vs_clean:
        return None

    ks_match = _CS_KS_RE.search(combined)
    ss_match = _CS_SS_RE.search(combined)
    ks = ks_match.group(1).strip() if ks_match else ""
    ss = ss_match.group(1).strip() if ss_match else ""

    date_match = _CS_DATE_LABELED_RE.search(combined)
    payment_date = _parse_cs_date_token(date_match.group(1) if date_match else "", fallback_iso=received_at)

    sender_account = ""
    for sa_match in _CS_SENDER_ACCOUNT_RE.finditer(combined):
        cand_acc = re.sub(r"\s+", "", sa_match.group(1)).upper()
        if cand_acc not in {POLARITA_CS_ACCOUNT, POLARITA_CS_IBAN}:
            sender_account = cand_acc
            break

    sender_name_match = _CS_SENDER_NAME_RE.search(combined)
    sender_name = sender_name_match.group(1).strip()[:140] if sender_name_match else ""

    msg_match = _CS_MESSAGE_RE.search(combined)
    message_for_recipient = msg_match.group(1).strip()[:200] if msg_match else ""

    tx_match = _CS_TX_ID_RE.search(combined)
    has_bank_tx_id = bool(tx_match and tx_match.group(1).strip())
    if has_bank_tx_id and tx_match is not None:
        tx_id = tx_match.group(1).strip()
    elif message_id.strip():
        tx_id = "cs-msg-" + hashlib.sha256(message_id.strip().encode("utf-8")).hexdigest()[:24]
    else:
        fingerprint = f"{POLARITA_CS_ACCOUNT}|{payment_date}|{amount_hellers}|{vs_clean}|{sender_account}|{imap_uid}"
        tx_id = "cs-fp-" + hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:24]

    mail_origin_verified, bank_settlement_confirmed, settlement_source, trust_reason = verify_cs_avizo_sender_trust(
        parsed,
        has_bank_tx_id=has_bank_tx_id,
    )

    return ParsedCsPaymentAvizo(
        tx_id=tx_id,
        message_id=message_id.strip(),
        imap_uid=imap_uid,
        account=POLARITA_CS_ACCOUNT,
        direction="credit",
        amount_hellers=amount_hellers,
        amount_czk=_hellers_to_czk(amount_hellers),
        currency="CZK",
        vs=vs_clean,
        ks=ks,
        ss=ss,
        payment_date=payment_date,
        sender_account=sender_account,
        sender_name=sender_name,
        message_for_recipient=message_for_recipient,
        raw_subject=subject.strip()[:300],
        has_bank_tx_id=has_bank_tx_id,
        mail_origin_verified=mail_origin_verified,
        bank_settlement_confirmed=bank_settlement_confirmed,
        settlement_source=settlement_source,
        trust_reason=trust_reason,
    )


def _is_order_canceled_status(order: Mapping[str, Any]) -> bool:
    """Vrátí True, pokud je objednávka stornována (status nebo metadata.status/payment_status == canceled)."""
    meta = order.get("metadata") if isinstance(order.get("metadata"), Mapping) else {}
    for raw in (
        order.get("status"),
        order.get("order_status"),
        order.get("payment_status"),
        meta.get("status"),
        meta.get("order_status"),
        meta.get("payment_status"),
    ):
        if str(raw or "").strip().lower() in {"canceled", "cancelled"}:
            return True
    return False


def _is_enrolment_result_confirmed(enrol_res: Any) -> tuple[bool, str]:
    """Fail-closed ověření odpovědi z `enrol_callback` — záporná či neúplná odpověď není nikdy úspěch."""
    if enrol_res is None:
        return False, "Zápis do kurzu vrátil prázdnou odpověď (None)."
    if isinstance(enrol_res, bool):
        return (True, "") if enrol_res else (False, "Zápis do kurzu vrátil False.")
    if isinstance(enrol_res, Mapping):
        if not enrol_res:
            return False, "Zápis do kurzu vrátil prázdný slovník."
        if enrol_res.get("error"):
            return False, str(enrol_res.get("error"))
        for key in ("ok", "enrolled", "success"):
            if key in enrol_res and enrol_res[key] is not True:
                return False, f"Zápis do kurzu vrátil záporný příznak {key}={enrol_res[key]!r}."
        raw_status = str(enrol_res.get("status") or "").strip().lower()
        if raw_status in {"error", "failed", "failure", "rejected", "denied", "canceled", "cancelled", "false"}:
            return False, f"Zápis do kurzu vrátil neúspěšný stav {raw_status!r}."
        if isinstance(enrol_res.get("results"), Sequence) and not isinstance(enrol_res.get("results"), (str, bytes)):
            results_seq = enrol_res["results"]
            if not results_seq:
                return False, "Zápis do kurzu neobsahuje žádné potvrzené položky."
            for item in results_seq:
                ok_item, err_item = _is_enrolment_result_confirmed(item)
                if not ok_item:
                    return False, err_item
        if (
            enrol_res.get("enrolled") is True
            or enrol_res.get("ok") is True
            or enrol_res.get("success") is True
        ):
            return True, ""
        return False, "Odpověď zápisu do kurzu neobsahuje explicitní potvrzení (enrolled=True / ok=True)."
    return False, f"Neočekávaný typ odpovědi ze zápisu do kurzu: {type(enrol_res).__name__}."


def enrol_paid_order_in_moodle(
    order: Mapping[str, Any],
    avizo: ParsedCsPaymentAvizo,
    pairing: Mapping[str, Any],
    *,
    container: str = "akademie-test",
    executor: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    email_sender: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    smtp_env_file: Path | None = None,
) -> dict[str, Any]:
    """Výchozí produkční `enrol_callback`: zapíše uhrazenou aktivní objednávku kurzu do Moodle a ověří doručení přístupu.

    - Objednávka běžného zboží bez kurzového SKU se nezapisuje do Moodle ani neselhává (`enrolment_status="not_applicable"`).
    - Veškerá citlivá pole (`temp_password`, `password`, `token`, `secret`) jsou z návratového JSON sanitizována.
    - Pro nově založený účet (`created_user=True`) vyžaduje ověřené odeslání prvního přístupového e-mailu.
    """
    if _is_order_canceled_status(order):
        return {"ok": False, "enrolled": False, "error": "Objednávka je stornována — zápis do kurzu je zakázán."}
    if str(pairing.get("payment_status") or "").strip().lower() != "paid" or float(pairing.get("remaining_czk") or 0) > 0:
        return {"ok": False, "enrolled": False, "error": "Objednávka není plně uhrazena."}

    skus = _extract_order_course_skus(order)
    if not skus:
        return {
            "ok": True,
            "enrolled": False,
            "enrolment_status": "not_applicable",
            "order_id": str(order.get("id") or ""),
            "courses": [],
            "results": [],
            "reason": "Objednávka neobsahuje žádný kurz Akademie Polarita — zápis do Moodle se nevyžaduje.",
        }

    email = str(order.get("email") or "").strip().lower()
    if not email or "@" not in email:
        return {"ok": False, "enrolled": False, "error": f"Objednávce {order.get('id')!r} chybí platný e-mail účastníka."}

    meta = order.get("metadata") if isinstance(order.get("metadata"), Mapping) else {}
    raw_name = str(
        order.get("name")
        or meta.get("participant_name")
        or meta.get("customer_name")
        or ""
    ).strip()
    name_parts = [p for p in raw_name.split() if p]
    firstname = str(order.get("firstname") or meta.get("firstname") or (name_parts[0] if name_parts else "Účastník")).strip()
    lastname = str(
        order.get("lastname")
        or meta.get("lastname")
        or (" ".join(name_parts[1:]) if len(name_parts) > 1 else "Polarita")
    ).strip()

    try:
        import akademie_zapis  # noqa: PLC0415
    except Exception as exc:
        return {"ok": False, "enrolled": False, "error": f"Nelze načíst modul akademie_zapis: {exc}"}

    order_ref = str(order.get("display_id") or order.get("id") or avizo.vs).strip()
    env_path = smtp_env_file or akademie_zapis.DEFAULT_SMTP_ENV_FILE
    resolved_sender = email_sender
    sender_init_error = ""
    if resolved_sender is None and env_path.is_file():
        try:
            resolved_sender = akademie_zapis.build_forpsi_smtp_sender(env_file=env_path)
        except Exception as exc:
            sender_init_error = str(exc)

    results: list[dict[str, Any]] = []
    secrets_to_redact: list[str] = []
    any_temp_password = False
    access_emails_verified = True

    for sku in skus:
        res = akademie_zapis.enroll_participant_idempotent(
            email=email,
            firstname=firstname,
            lastname=lastname,
            course=sku,
            order_ref=order_ref,
            payment_status="paid",
            container=container,
            executor=executor,
        )
        raw_temp_pwd = str(res.get("temp_password") or "")
        if raw_temp_pwd:
            secrets_to_redact.append(raw_temp_pwd)
            any_temp_password = True
        created_user = bool(res.get("created_user"))

        ok_one, err_one = _is_enrolment_result_confirmed(res)
        if not ok_one:
            return _sanitize_sensitive_payload(
                {
                    "ok": False,
                    "enrolled": False,
                    "course": sku,
                    "error": err_one,
                    "results": results,
                },
                redact_values=secrets_to_redact,
            )

        sanitized_item = _sanitize_sensitive_payload(dict(res), redact_values=secrets_to_redact)
        if raw_temp_pwd:
            sanitized_item["temp_password_generated"] = True

        # Pro nový účet (i při dostupném přepravci) odešli a přísně ověř první přístupový e-mail!
        should_send_access_email = created_user or (resolved_sender is not None)
        if should_send_access_email:
            if resolved_sender is None:
                return _sanitize_sensitive_payload(
                    {
                        "ok": False,
                        "enrolled": False,
                        "access_email_sent": False,
                        "access_email_verified": False,
                        "temp_password_generated": any_temp_password,
                        "course": sku,
                        "error": (
                            "Nový účet byl založen v Moodle, ale není dostupný SMTP přepravce pro odeslání "
                            f"prvního přístupového e-mailu ({sender_init_error or 'chybí konfigurace SMTP'})."
                        ),
                        "results": results,
                    },
                    redact_values=secrets_to_redact,
                )
            mail_payload = akademie_zapis.build_access_email_payload(
                order_ref=order_ref,
                email=email,
                course_shortname=sku,
                course_url=str(res.get("course_url") or ""),
                username=str(res.get("username") or email),
                course_fullname=str(res.get("course_fullname") or sku),
                existing_account=not created_user,
                temp_password=raw_temp_pwd if created_user else None,
            )
            try:
                raw_send = resolved_sender(mail_payload)
                delivery = akademie_zapis.classify_mail_delivery_result(raw_send, expected_recipient=email)
            except Exception as exc:
                delivery = {"ok": False, "sent": False, "error": str(exc)}
            if not (delivery.get("ok") is True and delivery.get("sent") is True):
                access_emails_verified = False
                return _sanitize_sensitive_payload(
                    {
                        "ok": False,
                        "enrolled": False,
                        "access_email_sent": False,
                        "access_email_verified": False,
                        "temp_password_generated": any_temp_password,
                        "course": sku,
                        "error": (
                            f"Nepodařilo se ověřit doručení přístupového e-mailu pro {sku}: "
                            f"{delivery.get('error') or 'přepravce nepotvrdil doručení'}"
                        ),
                        "results": results,
                    },
                    redact_values=secrets_to_redact,
                )
            sanitized_item["access_email_sent"] = True
            sanitized_item["access_email_verified"] = True
            if delivery.get("message_id"):
                sanitized_item["access_email_message_id"] = str(delivery["message_id"])

        results.append(sanitized_item)

    return _sanitize_sensitive_payload(
        {
            "ok": True,
            "enrolled": True,
            "enrolment_status": "enrolled",
            "order_id": str(order.get("id") or ""),
            "email": email,
            "courses": skus,
            "temp_password_generated": any_temp_password,
            "access_email_verified": access_emails_verified,
            "results": results,
        },
        redact_values=secrets_to_redact,
    )


class InMemoryOrderPaymentStore:
    """In-memory úložiště objednávek a spárovaných ČS plateb s atomickým zámkem (`threading.RLock`)."""

    ENROLMENT_CLAIM_TTL_SECONDS = 300.0

    def __init__(self, orders: Sequence[Mapping[str, Any]] = ()) -> None:
        self._lock = threading.RLock()
        self.orders: dict[str, dict[str, Any]] = {}
        self.vs_index: dict[str, list[str]] = {}
        self.recorded_txs: dict[str, dict[str, Any]] = {}
        self.recorded_message_ids: set[str] = set()
        self.pending_unmatched: dict[str, dict[str, Any]] = {}
        for order in orders:
            self.add_order(order)

    def add_order(self, order: Mapping[str, Any]) -> None:
        with self._lock:
            rec = deepcopy(dict(order))
            order_id = str(rec.get("id") or f"order_{rec.get('display_id') or len(self.orders) + 1}")
            rec["id"] = order_id
            rec.setdefault("status", "pending")
            rec.setdefault("paid_total", 0.0)
            rec.setdefault("payment_status", "unpaid")
            rec.setdefault("enrolled", False)
            rec.setdefault("cs_payments", [])
            rec["_initial_paid_hellers"] = _decimal_to_hellers(Decimal(str(rec.get("paid_total") or 0)))
            self.orders[order_id] = rec
            meta = rec.get("metadata") if isinstance(rec.get("metadata"), Mapping) else {}
            explicit_vs: list[str] = []
            for cand_vs in (
                rec.get("variable_symbol"),
                rec.get("vs"),
                rec.get("payment_vs"),
                meta.get("variable_symbol"),
                meta.get("vs"),
                meta.get("payment_vs"),
            ):
                clean = str(cand_vs or "").strip()
                if re.fullmatch(r"[0-9]{1,10}", clean) and int(clean) > 0 and clean not in explicit_vs:
                    explicit_vs.append(clean)
            index_keys = list(explicit_vs)
            if not index_keys:
                disp = str(rec.get("display_id") or "").strip()
                if re.fullmatch(r"[0-9]{1,10}", disp) and int(disp) > 0:
                    index_keys.append(disp)
            for key in index_keys:
                bucket = self.vs_index.setdefault(key, [])
                if order_id not in bucket:
                    bucket.append(order_id)

    def find_orders_by_vs(self, vs: str) -> list[dict[str, Any]]:
        clean = str(vs or "").strip()
        with self._lock:
            oids = list(self.vs_index.get(clean, ()))
            return [deepcopy(self.orders[oid]) for oid in oids if oid in self.orders]

    def find_order_by_vs(self, vs: str) -> dict[str, Any] | None:
        matches = self.find_orders_by_vs(vs)
        if len(matches) != 1:
            return None
        return matches[0]

    def has_payment_tx(self, *, tx_id: str, message_id: str = "") -> bool:
        with self._lock:
            if tx_id and tx_id in self.recorded_txs:
                return True
            if message_id and message_id in self.recorded_message_ids:
                return True
            return False

    def record_cs_payment_atomic(
        self,
        *,
        order_id: str,
        avizo: ParsedCsPaymentAvizo,
        claim_enrolment: bool = False,
    ) -> dict[str, Any]:
        """V jednom zamčeném kroku idempotentně zapíše splátku a přepočte celkové úhrady i zůstatek z evidence."""
        with self._lock:
            rec = self.orders.get(order_id)
            if rec is None:
                return {"order_found": False}

            is_canceled = _is_order_canceled_status(rec)
            order_currency = str(rec.get("currency_code") or "").strip().upper() or "CZK"
            avizo_currency = str(avizo.currency or "").strip().upper() or "CZK"
            if avizo_currency != order_currency:
                order_copy = deepcopy(rec)
                order_copy.pop("_initial_paid_hellers", None)
                return {
                    "order_found": True,
                    "order": order_copy,
                    "currency_mismatch": True,
                    "order_currency": order_currency,
                    "avizo_currency": avizo_currency,
                    "inserted_new_tx": False,
                    "duplicate_tx": False,
                    "potential_duplicate_no_tx_id": False,
                    "is_canceled": is_canceled,
                }

            dup_exists = bool(
                (avizo.tx_id and avizo.tx_id in self.recorded_txs)
                or (avizo.message_id and avizo.message_id in self.recorded_message_ids)
            )
            has_real_bank_tx_id = bool(
                getattr(avizo, "has_bank_tx_id", True)
                and avizo.tx_id
                and not str(avizo.tx_id).startswith(("cs-msg-", "cs-fp-"))
            )
            if not dup_exists and not has_real_bank_tx_id:
                same_fingerprint = any(
                    tx["order_id"] == order_id
                    and int(tx["amount_hellers"]) == int(avizo.amount_hellers)
                    and str(tx.get("payment_date") or "") == str(avizo.payment_date or "")
                    and str(tx.get("sender_account") or "") == str(avizo.sender_account or "")
                    for tx in self.recorded_txs.values()
                )
                if same_fingerprint:
                    order_copy = deepcopy(rec)
                    order_copy.pop("_initial_paid_hellers", None)
                    return {
                        "order_found": True,
                        "order": order_copy,
                        "currency_mismatch": False,
                        "potential_duplicate_no_tx_id": True,
                        "inserted_new_tx": False,
                        "duplicate_tx": False,
                        "is_canceled": is_canceled,
                    }

            inserted_new_tx = False
            if not dup_exists:
                self.recorded_txs[avizo.tx_id] = {
                    "tx_id": avizo.tx_id,
                    "message_id": avizo.message_id,
                    "order_id": order_id,
                    "vs": avizo.vs,
                    "amount_hellers": int(avizo.amount_hellers),
                    "payment_date": avizo.payment_date,
                    "sender_account": avizo.sender_account,
                }
                if avizo.message_id:
                    self.recorded_message_ids.add(avizo.message_id)
                rec.setdefault("cs_payments", []).append(avizo.to_dict())
                inserted_new_tx = True

            order_total_hellers = _decimal_to_hellers(Decimal(str(rec.get("total") or 0)))
            evidence_sum_hellers = sum(
                int(tx["amount_hellers"])
                for tx in self.recorded_txs.values()
                if tx["order_id"] == order_id
            )
            paid_hellers = int(rec.get("_initial_paid_hellers") or 0) + evidence_sum_hellers
            remaining_hellers = max(0, order_total_hellers - paid_hellers)
            overpaid_hellers = max(0, paid_hellers - order_total_hellers)
            is_fully_paid = order_total_hellers > 0 and paid_hellers >= order_total_hellers

            if is_canceled:
                new_payment_status = "canceled"
            elif is_fully_paid:
                new_payment_status = "paid"
            elif paid_hellers > 0:
                new_payment_status = "partially_paid"
            else:
                new_payment_status = "unpaid"

            paid_czk = _hellers_to_czk(paid_hellers)
            rem_czk = _hellers_to_czk(remaining_hellers)
            over_czk = _hellers_to_czk(overpaid_hellers)

            rec["paid_total"] = paid_czk
            rec["remaining_due"] = rem_czk
            rec["payment_status"] = new_payment_status
            meta = dict(rec.get("metadata") or {})
            meta["paid_total"] = paid_czk
            meta["cs_paid_total"] = paid_czk
            meta["remaining_due"] = rem_czk
            meta["overpaid_total"] = over_czk
            meta["payment_status"] = new_payment_status
            meta["cs_last_tx_id"] = avizo.tx_id
            meta["cs_last_payment_date"] = avizo.payment_date

            already_enrolled = bool(rec.get("enrolled") or meta.get("cs_enrolled"))
            enrolment_not_applicable = str(meta.get("cs_enrolment_status") or "") == "not_applicable"
            enrolment_claimed = False
            if is_canceled:
                meta["cs_refund_review_required"] = True
                meta["cs_target_agent_id"] = "3601"
            elif claim_enrolment and is_fully_paid and not already_enrolled and not enrolment_not_applicable:
                now_ts = time.time()
                in_progress = bool(meta.get("cs_enrolment_in_progress"))
                claimed_at = float(meta.get("cs_enrolment_claimed_at") or 0.0)
                if not in_progress or (now_ts - claimed_at) > self.ENROLMENT_CLAIM_TTL_SECONDS:
                    meta["cs_enrolment_in_progress"] = True
                    meta["cs_enrolment_claimed_at"] = now_ts
                    enrolment_claimed = True

            rec["metadata"] = meta
            order_copy = deepcopy(rec)
            order_copy.pop("_initial_paid_hellers", None)
            return {
                "order_found": True,
                "order": order_copy,
                "currency_mismatch": False,
                "potential_duplicate_no_tx_id": False,
                "order_currency": order_currency,
                "avizo_currency": avizo_currency,
                "inserted_new_tx": inserted_new_tx,
                "duplicate_tx": not inserted_new_tx,
                "is_canceled": is_canceled,
                "order_total_hellers": order_total_hellers,
                "paid_hellers": paid_hellers,
                "remaining_hellers": remaining_hellers,
                "overpaid_hellers": overpaid_hellers,
                "is_fully_paid": is_fully_paid,
                "payment_status": new_payment_status,
                "enrolled": already_enrolled,
                "enrolment_not_applicable": enrolment_not_applicable,
                "enrolment_claimed": enrolment_claimed,
            }

    def record_cs_payment(
        self,
        *,
        order_id: str,
        avizo: ParsedCsPaymentAvizo,
        new_paid_hellers: int,
        remaining_hellers: int,
        new_payment_status: str,
    ) -> dict[str, Any]:
        del new_paid_hellers, remaining_hellers, new_payment_status
        snap = self.record_cs_payment_atomic(order_id=order_id, avizo=avizo, claim_enrolment=False)
        return snap.get("order") or {}

    def mark_order_enrolled(self, order_id: str) -> None:
        with self._lock:
            if order_id in self.orders:
                self.orders[order_id]["enrolled"] = True
                meta = dict(self.orders[order_id].get("metadata") or {})
                meta["cs_enrolled"] = True
                meta["cs_enrolment_in_progress"] = False
                self.orders[order_id]["metadata"] = meta

    def release_enrolment_claim(self, order_id: str) -> None:
        with self._lock:
            if order_id in self.orders:
                meta = dict(self.orders[order_id].get("metadata") or {})
                meta["cs_enrolment_in_progress"] = False
                self.orders[order_id]["metadata"] = meta

    def mark_order_enrolment_not_applicable(self, order_id: str) -> None:
        with self._lock:
            if order_id in self.orders:
                meta = dict(self.orders[order_id].get("metadata") or {})
                meta["cs_enrolment_status"] = "not_applicable"
                meta["cs_enrolment_in_progress"] = False
                self.orders[order_id]["metadata"] = meta

    def save_unmatched_avizo(self, avizo: ParsedCsPaymentAvizo) -> None:
        with self._lock:
            if avizo.tx_id not in self.pending_unmatched:
                self.pending_unmatched[avizo.tx_id] = {
                    "tx_id": avizo.tx_id,
                    "status": "pending",
                    "avizo": avizo.to_dict(),
                }

    def list_pending_unmatched_aviza(self) -> list[ParsedCsPaymentAvizo]:
        with self._lock:
            return [
                ParsedCsPaymentAvizo.from_dict(rec["avizo"])
                for rec in self.pending_unmatched.values()
                if rec.get("status") == "pending"
            ]

    def mark_unmatched_avizo_resolved(self, tx_id: str, *, order_id: str = "", status: str = "paired") -> None:
        with self._lock:
            if tx_id in self.pending_unmatched:
                self.pending_unmatched[tx_id]["status"] = status
                self.pending_unmatched[tx_id]["paired_order_id"] = order_id


class PgMedusaOrderPaymentStore:
    """Produkční PostgreSQL backend párování ČS avíz proti `db_eshop` (tabulky `polarita_vs_evidence`, `polarita_cs_platby`, `order`)."""

    def __init__(
        self,
        *,
        vm: str = DEFAULT_PG_VM,
        eshop_database: str = DEFAULT_ESHOP_PG_DATABASE,
        timeout: int = 45,
        psql_runner: Callable[[str], str] | None = None,
    ) -> None:
        self.vm = vm
        self.eshop_database = eshop_database
        self.timeout = timeout
        self._psql_runner = psql_runner
        self._schema_ensured = False

    def _run_psql(self, sql: str) -> str:
        if self._psql_runner is not None:
            return self._psql_runner(sql)
        cmd = [
            "incus",
            "exec",
            "-T",
            self.vm,
            "--",
            "runuser",
            "-u",
            "postgres",
            "--",
            "psql",
            "-XqAt",
            "-v",
            "ON_ERROR_STOP=1",
            "-d",
            self.eshop_database,
        ]
        done = subprocess.run(cmd, input=sql, capture_output=True, text=True, timeout=self.timeout)
        if done.returncode != 0:
            detail = (done.stderr or done.stdout or "").strip()
            raise RuntimeError(f"PostgreSQL dotaz ({self.vm}/{self.eshop_database}) selhal: {detail}")
        return done.stdout.strip()

    def _ensure_tables(self) -> None:
        if self._schema_ensured:
            return
        self._run_psql(
            "CREATE TABLE IF NOT EXISTS public.polarita_vs_evidence (\n"
            "  order_ref TEXT PRIMARY KEY,\n"
            "  vs TEXT NOT NULL UNIQUE CHECK (vs ~ '^[0-9]{1,10}$' AND vs ~ '[1-9]'),\n"
            "  display_id TEXT,\n"
            "  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()\n"
            ");\n"
            "CREATE TABLE IF NOT EXISTS public.polarita_cs_platby (\n"
            "  tx_id TEXT PRIMARY KEY,\n"
            "  message_id TEXT,\n"
            "  order_id TEXT NOT NULL,\n"
            "  vs TEXT NOT NULL,\n"
            "  amount_hellers BIGINT NOT NULL CHECK (amount_hellers > 0),\n"
            "  payment_date DATE,\n"
            "  sender_account TEXT,\n"
            "  sender_name TEXT,\n"
            "  raw_subject TEXT,\n"
            "  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()\n"
            ");\n"
            "CREATE INDEX IF NOT EXISTS polarita_cs_platby_order_idx ON public.polarita_cs_platby(order_id);\n"
            "CREATE UNIQUE INDEX IF NOT EXISTS polarita_cs_platby_msgid_uniq "
            "ON public.polarita_cs_platby(message_id) WHERE message_id IS NOT NULL AND message_id <> '';\n"
            "CREATE TABLE IF NOT EXISTS public.polarita_cs_unmatched_aviza (\n"
            "  tx_id TEXT PRIMARY KEY,\n"
            "  message_id TEXT,\n"
            "  vs TEXT NOT NULL,\n"
            "  avizo_json JSONB NOT NULL,\n"
            "  status TEXT NOT NULL DEFAULT 'pending',\n"
            "  paired_order_id TEXT,\n"
            "  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),\n"
            "  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()\n"
            ");\n"
            "CREATE INDEX IF NOT EXISTS polarita_cs_unmatched_aviza_status_idx "
            "ON public.polarita_cs_unmatched_aviza(status, created_at);"
        )
        self._schema_ensured = True

    def _query_json(self, inner_sql: str) -> list[dict[str, Any]]:
        raw = self._run_psql(
            "SELECT coalesce(json_agg(t), '[]'::json)::text FROM (" + inner_sql + ") t;"
        )
        if not raw:
            return []
        for line in reversed(raw.splitlines()):
            s = line.strip()
            if s.startswith("["):
                parsed = json.loads(s)
                return parsed if isinstance(parsed, list) else []
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []

    def _detect_optional_tables(self) -> tuple[bool, bool]:
        if hasattr(self, "_has_optional_tables") and self._has_optional_tables is not None:
            return self._has_optional_tables
        raw = self._run_psql(
            "SELECT (to_regclass('public.order_summary') IS NOT NULL)::text || ',' || "
            "(to_regclass('public.order_item') IS NOT NULL AND to_regclass('public.order_line_item') IS NOT NULL)::text;"
        )
        has_summary, has_items = False, False
        for line in reversed(raw.splitlines()):
            parts = [p.strip().lower() for p in line.strip().split(",")]
            if len(parts) == 2 and parts[0] in {"t", "f", "true", "false"}:
                has_summary = parts[0] in {"t", "true"}
                has_items = parts[1] in {"t", "true"}
                break
        self._has_optional_tables = (has_summary, has_items)
        return self._has_optional_tables

    def find_orders_by_vs(self, vs: str) -> list[dict[str, Any]]:
        """Vyhledá VŠECHNY nesmazané objednávky odpovídající VS (včetně obou historických tvarů) pro detekci kolizí."""
        clean_vs = str(vs or "").strip()
        if not re.fullmatch(r"[0-9]{1,10}", clean_vs):
            return []
        self._ensure_tables()
        has_summary, has_items = self._detect_optional_tables()
        vs_lit = _sql_lit(clean_vs)
        total_sources: list[str] = []
        if has_summary:
            total_sources.append(
                "(SELECT (os.totals->>'current_order_total')::numeric FROM public.order_summary os "
                " WHERE os.order_id = o.id ORDER BY os.version DESC LIMIT 1)"
            )
        if has_items:
            total_sources.append(
                "(SELECT SUM(oli.unit_price * oi.quantity) FROM public.order_item oi "
                " JOIN public.order_line_item oli ON oli.id = oi.item_id WHERE oi.order_id = o.id)"
            )
        total_sources.append("COALESCE((o.metadata->>'order_total')::numeric, (o.metadata->>'total')::numeric, 0)")
        items_sql = (
            "COALESCE((SELECT json_agg(json_build_object("
            " 'title', oli.title, 'variant_sku', oli.variant_sku, 'quantity', oi.quantity, 'unit_price', oli.unit_price"
            ")) FROM public.order_item oi JOIN public.order_line_item oli ON oli.id = oi.item_id WHERE oi.order_id = o.id), '[]'::json)"
            if has_items
            else "'[]'::json"
        )
        rows = self._query_json(
            "SELECT o.id, o.display_id, o.email, o.currency_code, o.status, o.metadata, "
            "  COALESCE(" + ", ".join(total_sources) + ") AS total, "
            "  COALESCE("
            "    (SELECT SUM(cp.amount_hellers) / 100.0 FROM public.polarita_cs_platby cp WHERE cp.order_id = o.id), "
            "    0"
            "  ) AS paid_total, "
            "  COALESCE((o.metadata->>'cs_enrolled')::boolean, FALSE) AS enrolled, "
            "  COALESCE("
            "    NULLIF(BTRIM(COALESCE(ve.vs, '')), ''), "
            "    NULLIF(BTRIM(COALESCE(o.metadata->>'variable_symbol', '')), ''), "
            "    NULLIF(BTRIM(COALESCE(o.metadata->>'vs', '')), ''), "
            "    NULLIF(BTRIM(COALESCE(o.metadata->>'payment_vs', '')), ''), "
            "    o.display_id::text"
            "  ) AS variable_symbol, "
            "  " + items_sql + " AS items "
            "FROM public.\"order\" o "
            "LEFT JOIN public.polarita_vs_evidence ve ON ve.order_ref = o.id "
            "WHERE o.deleted_at IS NULL AND ("
            "  ve.vs = " + vs_lit + " "
            "  OR NULLIF(BTRIM(COALESCE(o.metadata->>'variable_symbol', '')), '') = " + vs_lit + " "
            "  OR NULLIF(BTRIM(COALESCE(o.metadata->>'vs', '')), '') = " + vs_lit + " "
            "  OR NULLIF(BTRIM(COALESCE(o.metadata->>'payment_vs', '')), '') = " + vs_lit + " "
            "  OR ("
            "    o.display_id::text = " + vs_lit + " "
            "    AND COALESCE("
            "      NULLIF(BTRIM(COALESCE(ve.vs, '')), ''), "
            "      NULLIF(BTRIM(COALESCE(o.metadata->>'variable_symbol', '')), ''), "
            "      NULLIF(BTRIM(COALESCE(o.metadata->>'vs', '')), ''), "
            "      NULLIF(BTRIM(COALESCE(o.metadata->>'payment_vs', '')), ''), "
            "      o.display_id::text"
            "    ) = " + vs_lit + " "
            "  )"
            ") "
            "ORDER BY (ve.vs = " + vs_lit + ") DESC NULLS LAST, o.created_at DESC "
            "LIMIT 10"
        )
        return rows

    def find_order_by_vs(self, vs: str) -> dict[str, Any] | None:
        matches = self.find_orders_by_vs(vs)
        if len(matches) != 1:
            return None
        return matches[0]

    def has_payment_tx(self, *, tx_id: str, message_id: str = "") -> bool:
        self._ensure_tables()
        clauses = ["tx_id = " + _sql_lit(tx_id)]
        if message_id:
            clauses.append("(message_id IS NOT NULL AND message_id <> '' AND message_id = " + _sql_lit(message_id) + ")")
        out = self._run_psql(
            "SELECT count(*) FROM public.polarita_cs_platby WHERE " + " OR ".join(clauses) + ";"
        )
        return out.strip().isdigit() and int(out.strip()) > 0

    def record_cs_payment_atomic(
        self,
        *,
        order_id: str,
        avizo: ParsedCsPaymentAvizo,
        claim_enrolment: bool = False,
    ) -> dict[str, Any]:
        """V jedné DB transakci uzamkne objednávku (`FOR UPDATE`), idempotentně zapíše splátku a přepočte dluh z evidence."""
        self._ensure_tables()
        oid_lit = _sql_lit(order_id)
        tx_lit = _sql_lit(avizo.tx_id)
        msg_lit = _sql_lit(avizo.message_id)
        vs_lit = _sql_lit(avizo.vs)
        date_lit = _sql_lit(avizo.payment_date)
        sacc_lit = _sql_lit(avizo.sender_account)
        sname_lit = _sql_lit(avizo.sender_name)
        subj_lit = _sql_lit(avizo.raw_subject)
        curr_lit = _sql_lit(str(avizo.currency or "CZK").strip().upper() or "CZK")
        has_bank_tx_bool = "TRUE" if (
            getattr(avizo, "has_bank_tx_id", True)
            and avizo.tx_id
            and not str(avizo.tx_id).startswith(("cs-msg-", "cs-fp-"))
        ) else "FALSE"
        claim_bool = "TRUE" if claim_enrolment else "FALSE"

        sql = (
            "BEGIN;\n"
            "CREATE TEMP TABLE _polarita_cs_pair_res (payload jsonb) ON COMMIT DROP;\n"
            "DO $polarita_tx$\n"
            "DECLARE\n"
            "  v_order RECORD;\n"
            "  v_order_currency TEXT := 'CZK';\n"
            f"  v_avizo_currency TEXT := {curr_lit};\n"
            "  v_total_num NUMERIC := 0;\n"
            "  v_total_hellers BIGINT := 0;\n"
            "  v_paid_hellers BIGINT := 0;\n"
            "  v_remaining_hellers BIGINT := 0;\n"
            "  v_overpaid_hellers BIGINT := 0;\n"
            "  v_dup_exists BOOLEAN := FALSE;\n"
            "  v_potential_dup BOOLEAN := FALSE;\n"
            "  v_inserted_tx TEXT := NULL;\n"
            "  v_is_canceled BOOLEAN := FALSE;\n"
            "  v_is_fully_paid BOOLEAN := FALSE;\n"
            "  v_new_status TEXT := 'unpaid';\n"
            "  v_already_enrolled BOOLEAN := FALSE;\n"
            "  v_enrol_na BOOLEAN := FALSE;\n"
            "  v_claim_acquired BOOLEAN := FALSE;\n"
            "  v_claimed_at DOUBLE PRECISION := 0;\n"
            "  v_now_epoch DOUBLE PRECISION := EXTRACT(EPOCH FROM NOW());\n"
            "  v_new_meta JSONB;\n"
            "  v_items JSONB := '[]'::jsonb;\n"
            "BEGIN\n"
            "  SELECT o.id, o.display_id, o.email, o.currency_code, o.status, COALESCE(o.metadata, '{}'::jsonb) AS metadata\n"
            "    INTO v_order\n"
            "    FROM public.\"order\" o\n"
            f"   WHERE o.id = {oid_lit} AND o.deleted_at IS NULL\n"
            "     FOR UPDATE;\n"
            "\n"
            "  IF NOT FOUND THEN\n"
            "    INSERT INTO _polarita_cs_pair_res VALUES (jsonb_build_object('order_found', false));\n"
            "    RETURN;\n"
            "  END IF;\n"
            "\n"
            "  v_order_currency := COALESCE(NULLIF(UPPER(BTRIM(COALESCE(v_order.currency_code, ''))), ''), 'CZK');\n"
            "  v_is_canceled := LOWER(COALESCE(v_order.status, '')) IN ('canceled', 'cancelled')\n"
            "                OR LOWER(COALESCE(v_order.metadata->>'status', '')) IN ('canceled', 'cancelled')\n"
            "                OR LOWER(COALESCE(v_order.metadata->>'payment_status', '')) IN ('canceled', 'cancelled');\n"
            "\n"
            "  IF v_avizo_currency <> v_order_currency THEN\n"
            "    INSERT INTO _polarita_cs_pair_res VALUES (jsonb_build_object(\n"
            "      'order_found', true,\n"
            "      'currency_mismatch', true,\n"
            "      'order_currency', v_order_currency,\n"
            "      'avizo_currency', v_avizo_currency,\n"
            "      'potential_duplicate_no_tx_id', false,\n"
            "      'inserted_new_tx', false,\n"
            "      'duplicate_tx', false,\n"
            "      'is_canceled', v_is_canceled,\n"
            "      'order', jsonb_build_object('id', v_order.id, 'display_id', v_order.display_id, 'currency_code', v_order.currency_code, 'status', v_order.status)\n"
            "    ));\n"
            "    RETURN;\n"
            "  END IF;\n"
            "\n"
            "  SELECT EXISTS(\n"
            "    SELECT 1 FROM public.polarita_cs_platby\n"
            f"     WHERE tx_id = {tx_lit}\n"
            f"        OR ({msg_lit} <> '' AND message_id = {msg_lit})\n"
            "  ) INTO v_dup_exists;\n"
            "\n"
            f"  IF NOT v_dup_exists AND NOT {has_bank_tx_bool} THEN\n"
            "    SELECT EXISTS(\n"
            "      SELECT 1 FROM public.polarita_cs_platby\n"
            f"       WHERE order_id = v_order.id AND amount_hellers = {_sql_int(avizo.amount_hellers)}\n"
            f"         AND COALESCE(payment_date::text, '') = {date_lit}\n"
            f"         AND COALESCE(sender_account, '') = {sacc_lit}\n"
            "    ) INTO v_potential_dup;\n"
            "    IF v_potential_dup THEN\n"
            "      INSERT INTO _polarita_cs_pair_res VALUES (jsonb_build_object(\n"
            "        'order_found', true,\n"
            "        'currency_mismatch', false,\n"
            "        'potential_duplicate_no_tx_id', true,\n"
            "        'inserted_new_tx', false,\n"
            "        'duplicate_tx', false,\n"
            "        'is_canceled', v_is_canceled,\n"
            "        'order', jsonb_build_object('id', v_order.id, 'display_id', v_order.display_id, 'currency_code', v_order.currency_code, 'status', v_order.status)\n"
            "      ));\n"
            "      RETURN;\n"
            "    END IF;\n"
            "  END IF;\n"
            "\n"
            "  IF NOT v_dup_exists THEN\n"
            "    INSERT INTO public.polarita_cs_platby\n"
            "      (tx_id, message_id, order_id, vs, amount_hellers, payment_date, sender_account, sender_name, raw_subject)\n"
            f"    VALUES ({tx_lit}, {msg_lit}, v_order.id, {vs_lit}, {_sql_int(avizo.amount_hellers)}, {date_lit}::date, {sacc_lit}, {sname_lit}, {subj_lit})\n"
            "    ON CONFLICT DO NOTHING\n"
            "    RETURNING tx_id INTO v_inserted_tx;\n"
            "  END IF;\n"
            "\n"
            "  v_total_num := NULL;\n"
            "  IF to_regclass('public.order_summary') IS NOT NULL THEN\n"
            "    EXECUTE 'SELECT (os.totals->>''current_order_total'')::numeric FROM public.order_summary os WHERE os.order_id = $1 ORDER BY os.version DESC LIMIT 1'\n"
            "      INTO v_total_num USING v_order.id;\n"
            "  END IF;\n"
            "  IF to_regclass('public.order_item') IS NOT NULL AND to_regclass('public.order_line_item') IS NOT NULL THEN\n"
            "    IF v_total_num IS NULL OR v_total_num <= 0 THEN\n"
            "      EXECUTE 'SELECT SUM(oli.unit_price * oi.quantity) FROM public.order_item oi JOIN public.order_line_item oli ON oli.id = oi.item_id WHERE oi.order_id = $1'\n"
            "        INTO v_total_num USING v_order.id;\n"
            "    END IF;\n"
            "    EXECUTE 'SELECT COALESCE(jsonb_agg(jsonb_build_object(''title'', oli.title, ''variant_sku'', oli.variant_sku, ''quantity'', oi.quantity, ''unit_price'', oli.unit_price)), ''[]''::jsonb) FROM public.order_item oi JOIN public.order_line_item oli ON oli.id = oi.item_id WHERE oi.order_id = $1'\n"
            "      INTO v_items USING v_order.id;\n"
            "  END IF;\n"
            "  IF v_total_num IS NULL OR v_total_num <= 0 THEN\n"
            "    BEGIN\n"
            "      v_total_num := COALESCE((v_order.metadata->>'order_total')::numeric, (v_order.metadata->>'total')::numeric, 0);\n"
            "    EXCEPTION WHEN OTHERS THEN\n"
            "      v_total_num := 0;\n"
            "    END;\n"
            "  END IF;\n"
            "  v_total_hellers := COALESCE(ROUND(COALESCE(v_total_num, 0) * 100), 0)::bigint;\n"
            "\n"
            "  SELECT COALESCE(SUM(cp.amount_hellers), 0)::bigint\n"
            "    INTO v_paid_hellers\n"
            "    FROM public.polarita_cs_platby cp\n"
            "   WHERE cp.order_id = v_order.id;\n"
            "\n"
            "  v_remaining_hellers := GREATEST(0, v_total_hellers - v_paid_hellers);\n"
            "  v_overpaid_hellers := GREATEST(0, v_paid_hellers - v_total_hellers);\n"
            "  v_is_fully_paid := (v_total_hellers > 0 AND v_paid_hellers >= v_total_hellers);\n"
            "  v_already_enrolled := COALESCE((v_order.metadata->>'cs_enrolled')::boolean, FALSE);\n"
            "  v_enrol_na := COALESCE(v_order.metadata->>'cs_enrolment_status', '') = 'not_applicable';\n"
            "\n"
            "  IF v_is_canceled THEN\n"
            "    v_new_status := 'canceled';\n"
            "  ELSIF v_is_fully_paid THEN\n"
            "    v_new_status := 'paid';\n"
            "  ELSIF v_paid_hellers > 0 THEN\n"
            "    v_new_status := 'partially_paid';\n"
            "  ELSE\n"
            "    v_new_status := 'unpaid';\n"
            "  END IF;\n"
            "\n"
            "  v_new_meta := v_order.metadata || jsonb_build_object(\n"
            "    'paid_total', ROUND(v_paid_hellers::numeric / 100.0, 2),\n"
            "    'cs_paid_total', ROUND(v_paid_hellers::numeric / 100.0, 2),\n"
            "    'remaining_due', ROUND(v_remaining_hellers::numeric / 100.0, 2),\n"
            "    'overpaid_total', ROUND(v_overpaid_hellers::numeric / 100.0, 2),\n"
            "    'payment_status', v_new_status,\n"
            f"    'cs_last_tx_id', {tx_lit},\n"
            f"    'cs_last_payment_date', {date_lit}\n"
            "  );\n"
            "\n"
            "  IF v_is_canceled THEN\n"
            "    v_new_meta := v_new_meta || jsonb_build_object(\n"
            "      'cs_refund_review_required', true,\n"
            "      'cs_target_agent_id', '3601'\n"
            "    );\n"
            f"  ELSIF {claim_bool} AND v_is_fully_paid AND NOT v_already_enrolled AND NOT v_enrol_na THEN\n"
            "    BEGIN\n"
            "      v_claimed_at := COALESCE((v_order.metadata->>'cs_enrolment_claimed_at')::double precision, 0);\n"
            "    EXCEPTION WHEN OTHERS THEN\n"
            "      v_claimed_at := 0;\n"
            "    END;\n"
            "    IF NOT COALESCE((v_order.metadata->>'cs_enrolment_in_progress')::boolean, FALSE)\n"
            "       OR (v_now_epoch - v_claimed_at) > 300 THEN\n"
            "      v_claim_acquired := TRUE;\n"
            "      v_new_meta := v_new_meta || jsonb_build_object(\n"
            "        'cs_enrolment_in_progress', true,\n"
            "        'cs_enrolment_claimed_at', v_now_epoch\n"
            "      );\n"
            "    END IF;\n"
            "  END IF;\n"
            "\n"
            "  UPDATE public.\"order\"\n"
            "     SET metadata = v_new_meta\n"
            "   WHERE id = v_order.id;\n"
            "\n"
            "  INSERT INTO _polarita_cs_pair_res VALUES (jsonb_build_object(\n"
            "    'order_found', true,\n"
            "    'order', jsonb_build_object(\n"
            "      'id', v_order.id,\n"
            "      'display_id', v_order.display_id,\n"
            "      'email', v_order.email,\n"
            "      'currency_code', v_order.currency_code,\n"
            "      'status', v_order.status,\n"
            "      'total', ROUND(v_total_hellers::numeric / 100.0, 2),\n"
            "      'paid_total', ROUND(v_paid_hellers::numeric / 100.0, 2),\n"
            "      'remaining_due', ROUND(v_remaining_hellers::numeric / 100.0, 2),\n"
            "      'payment_status', v_new_status,\n"
            "      'enrolled', v_already_enrolled,\n"
            "      'metadata', v_new_meta,\n"
            "      'items', v_items\n"
            "    ),\n"
            "    'currency_mismatch', false,\n"
            "    'potential_duplicate_no_tx_id', false,\n"
            "    'order_currency', v_order_currency,\n"
            "    'avizo_currency', v_avizo_currency,\n"
            "    'inserted_new_tx', (v_inserted_tx IS NOT NULL),\n"
            "    'duplicate_tx', (v_dup_exists OR v_inserted_tx IS NULL),\n"
            "    'is_canceled', v_is_canceled,\n"
            "    'order_total_hellers', v_total_hellers,\n"
            "    'paid_hellers', v_paid_hellers,\n"
            "    'remaining_hellers', v_remaining_hellers,\n"
            "    'overpaid_hellers', v_overpaid_hellers,\n"
            "    'is_fully_paid', v_is_fully_paid,\n"
            "    'payment_status', v_new_status,\n"
            "    'enrolled', v_already_enrolled,\n"
            "    'enrolment_not_applicable', v_enrol_na,\n"
            "    'enrolment_claimed', v_claim_acquired\n"
            "  ));\n"
            "END $polarita_tx$;\n"
            "SELECT payload::text FROM _polarita_cs_pair_res LIMIT 1;\n"
            "COMMIT;"
        )
        raw = self._run_psql(sql)
        for line in reversed(raw.splitlines()):
            s = line.strip()
            if s.startswith("{"):
                return json.loads(s)
        raise RuntimeError(f"PostgreSQL transakce párování pro objednávku {order_id} nevrátila výsledek.")

    def record_cs_payment(
        self,
        *,
        order_id: str,
        avizo: ParsedCsPaymentAvizo,
        new_paid_hellers: int,
        remaining_hellers: int,
        new_payment_status: str,
    ) -> dict[str, Any]:
        del new_paid_hellers, remaining_hellers, new_payment_status
        snap = self.record_cs_payment_atomic(order_id=order_id, avizo=avizo, claim_enrolment=False)
        return snap.get("order") or {"id": order_id}

    def mark_order_enrolled(self, order_id: str) -> None:
        self._ensure_tables()
        self._run_psql(
            "UPDATE public.\"order\" "
            "SET metadata = COALESCE(metadata, '{}'::jsonb) || jsonb_build_object('cs_enrolled', true, 'cs_enrolment_in_progress', false) "
            "WHERE id = " + _sql_lit(order_id) + ";"
        )

    def release_enrolment_claim(self, order_id: str) -> None:
        self._ensure_tables()
        self._run_psql(
            "UPDATE public.\"order\" "
            "SET metadata = COALESCE(metadata, '{}'::jsonb) || jsonb_build_object('cs_enrolment_in_progress', false) "
            "WHERE id = " + _sql_lit(order_id) + ";"
        )

    def mark_order_enrolment_not_applicable(self, order_id: str) -> None:
        self._ensure_tables()
        self._run_psql(
            "UPDATE public.\"order\" "
            "SET metadata = COALESCE(metadata, '{}'::jsonb) || jsonb_build_object('cs_enrolment_status', 'not_applicable', 'cs_enrolment_in_progress', false) "
            "WHERE id = " + _sql_lit(order_id) + ";"
        )

    def save_unmatched_avizo(self, avizo: ParsedCsPaymentAvizo) -> None:
        self._ensure_tables()
        self._run_psql(
            "INSERT INTO public.polarita_cs_unmatched_aviza (tx_id, message_id, vs, avizo_json, status) "
            "VALUES ("
            + ", ".join([
                _sql_lit(avizo.tx_id),
                _sql_lit(avizo.message_id),
                _sql_lit(avizo.vs),
                _sql_json(avizo.to_dict()),
                _sql_lit("pending"),
            ])
            + ") ON CONFLICT (tx_id) DO NOTHING;"
        )

    def list_pending_unmatched_aviza(self) -> list[ParsedCsPaymentAvizo]:
        self._ensure_tables()
        rows = self._query_json(
            "SELECT avizo_json FROM public.polarita_cs_unmatched_aviza "
            "WHERE status = 'pending' ORDER BY created_at ASC LIMIT 200"
        )
        out: list[ParsedCsPaymentAvizo] = []
        for row in rows:
            payload = row.get("avizo_json")
            if isinstance(payload, Mapping):
                out.append(ParsedCsPaymentAvizo.from_dict(payload))
        return out

    def mark_unmatched_avizo_resolved(self, tx_id: str, *, order_id: str = "", status: str = "paired") -> None:
        self._ensure_tables()
        self._run_psql(
            "UPDATE public.polarita_cs_unmatched_aviza "
            "SET status = " + _sql_lit(status) + ", paired_order_id = " + _sql_lit(order_id) + ", updated_at = NOW() "
            "WHERE tx_id = " + _sql_lit(tx_id) + ";"
        )


def pair_cs_payment_avizo(
    avizo: ParsedCsPaymentAvizo,
    *,
    order_store: Any,
    enrol_callback: Callable[[Mapping[str, Any], ParsedCsPaymentAvizo, Mapping[str, Any]], Any] | None = None,
    dry_run: bool = False,
    require_bank_settlement: bool = True,
) -> dict[str, Any]:
    """Idempotentně a transakčně spáruje příchozí ČS platbu s objednávkou a ověří zápis do kurzu.

    Odděluje `mail_origin_verified` (DKIM+SPF z domény banky + unikátní `tx_id`) od
    `bank_settlement_confirmed` (přímé bankovní API / potvrzený výpis).
    """
    mail_origin_verified = bool(getattr(avizo, "mail_origin_verified", False))
    bank_settlement_confirmed = bool(getattr(avizo, "bank_settlement_confirmed", False))
    settlement_source = str(
        getattr(avizo, "settlement_source", "")
        or (
            "bank_api_confirmed"
            if bank_settlement_confirmed
            else ("email_avizo_dkim_verified" if mail_origin_verified else "unverified_email")
        )
    )
    trust_fields: dict[str, Any] = {
        "mail_origin_verified": mail_origin_verified,
        "bank_settlement_confirmed": bank_settlement_confirmed,
        "settlement_source": settlement_source,
    }

    # 1. Fail-closed kontrola původu bankovní transakce
    if not bank_settlement_confirmed and not mail_origin_verified:
        return {
            "status": "unverified_sender_manual_review",
            "matched": False,
            "duplicate": False,
            "sender_verified": False,
            "manual_review_required": True,
            "target_agent_id": "3601",
            "reason": (
                "Chybí důvěryhodné ověření původu bankovního avíza "
                f"({getattr(avizo, 'trust_reason', '') or 'vyžadováno DKIM=pass (csas.cz) + SPF=pass + bankovní tx_id nebo bank_settlement_confirmed=True'}) "
                "— předáno účetní (3601) k ručnímu ověření."
            ),
            "tx_id": avizo.tx_id,
            "vs": avizo.vs,
            "amount_czk": avizo.amount_czk,
            "enrolment_triggered": False,
            "enrolment_completed": False,
            "retry_required": False,
            **trust_fields,
        }

    # 2. Přísný režim vyžadující potvrzené bankovní zaúčtování (API / výpis), nikoli samotný e-mail
    if require_bank_settlement and not bank_settlement_confirmed:
        return {
            "status": "awaiting_bank_settlement_confirmation",
            "matched": False,
            "duplicate": False,
            "sender_verified": True,
            "manual_review_required": True,
            "target_agent_id": "3601",
            "reason": (
                "Původ e-mailového avíza byl ověřen (DKIM+SPF), ale chybí potvrzené bankovní zaúčtování "
                "(bank_settlement_confirmed=False) — předáno účetní (3601) ke schválení."
            ),
            "tx_id": avizo.tx_id,
            "vs": avizo.vs,
            "amount_czk": avizo.amount_czk,
            "enrolment_triggered": False,
            "enrolment_completed": False,
            "retry_required": False,
            **trust_fields,
        }

    if hasattr(order_store, "find_orders_by_vs") and callable(order_store.find_orders_by_vs):
        matches = list(order_store.find_orders_by_vs(avizo.vs) or [])
    else:
        single = order_store.find_order_by_vs(avizo.vs)
        matches = [single] if single else []

    if len(matches) > 1:
        return {
            "status": "ambiguous_vs",
            "matched": False,
            "ambiguous": True,
            "duplicate": False,
            "manual_review_required": True,
            "target_agent_id": "3601",
            "reason": (
                f"Kolize historického VS {avizo.vs}: nalezeno {len(matches)} objednávek — "
                "předáno účetní (3601) k ručnímu dořešení."
            ),
            "candidate_order_ids": [str(m.get("id") or "") for m in matches],
            "tx_id": avizo.tx_id,
            "vs": avizo.vs,
            "amount_czk": avizo.amount_czk,
            "enrolment_triggered": False,
            "enrolment_completed": False,
            "retry_required": False,
            **trust_fields,
        }

    if not matches:
        if order_store.has_payment_tx(tx_id=avizo.tx_id, message_id=avizo.message_id):
            return {
                "status": "duplicate",
                "matched": True,
                "duplicate": True,
                "tx_id": avizo.tx_id,
                "vs": avizo.vs,
                "amount_czk": avizo.amount_czk,
                "enrolment_triggered": False,
                "enrolment_completed": False,
                "retry_required": False,
                **trust_fields,
            }
        queued = False
        if not dry_run and hasattr(order_store, "save_unmatched_avizo") and callable(order_store.save_unmatched_avizo):
            order_store.save_unmatched_avizo(avizo)
            queued = True
        return {
            "status": "unmatched",
            "matched": False,
            "duplicate": False,
            "queued_for_retry": queued,
            "tx_id": avizo.tx_id,
            "vs": avizo.vs,
            "amount_czk": avizo.amount_czk,
            "enrolment_triggered": False,
            "enrolment_completed": False,
            "retry_required": False,
            **trust_fields,
        }

    order = matches[0]
    order_id = str(order["id"])
    order_currency = str(order.get("currency_code") or "").strip().upper() or "CZK"
    avizo_currency = str(avizo.currency or "").strip().upper() or "CZK"
    if avizo_currency != order_currency:
        return {
            "status": "currency_mismatch_manual_review",
            "matched": True,
            "duplicate": False,
            "currency_mismatch": True,
            "manual_review_required": True,
            "target_agent_id": "3601",
            "order_currency": order_currency,
            "avizo_currency": avizo_currency,
            "reason": (
                f"Nesoulad měny pro objednávku {order_id} (VS {avizo.vs}): "
                f"avízo v {avizo_currency}, objednávka v {order_currency} — předáno účetní (3601)."
            ),
            "tx_id": avizo.tx_id,
            "order_id": order_id,
            "display_id": order.get("display_id"),
            "vs": avizo.vs,
            "amount_czk": avizo.amount_czk,
            "enrolment_triggered": False,
            "enrolment_completed": False,
            "retry_required": False,
            **trust_fields,
        }

    enrolment_not_applicable = False
    if dry_run:
        is_canceled = _is_order_canceled_status(order)
        dup_tx = bool(order_store.has_payment_tx(tx_id=avizo.tx_id, message_id=avizo.message_id))
        order_total_hellers = _decimal_to_hellers(Decimal(str(order.get("total") or 0)))
        prev_paid_hellers = _decimal_to_hellers(Decimal(str(order.get("paid_total") or 0)))
        paid_hellers = prev_paid_hellers if dup_tx else (prev_paid_hellers + avizo.amount_hellers)
        remaining_hellers = max(0, order_total_hellers - paid_hellers)
        overpaid_hellers = max(0, paid_hellers - order_total_hellers)
        is_fully_paid = order_total_hellers > 0 and paid_hellers >= order_total_hellers
        already_enrolled = bool(order.get("enrolled"))
        new_payment_status = (
            "canceled" if is_canceled else ("paid" if is_fully_paid else ("partially_paid" if paid_hellers > 0 else "unpaid"))
        )
        updated_order = order
        enrolment_claimed = False
    elif hasattr(order_store, "record_cs_payment_atomic") and callable(order_store.record_cs_payment_atomic):
        snap = order_store.record_cs_payment_atomic(
            order_id=order_id,
            avizo=avizo,
            claim_enrolment=(enrol_callback is not None),
        )
        if not snap.get("order_found"):
            return {
                "status": "unmatched",
                "matched": False,
                "duplicate": False,
                "tx_id": avizo.tx_id,
                "vs": avizo.vs,
                "amount_czk": avizo.amount_czk,
                "enrolment_triggered": False,
                "enrolment_completed": False,
                "retry_required": False,
                **trust_fields,
            }
        if snap.get("currency_mismatch"):
            return {
                "status": "currency_mismatch_manual_review",
                "matched": True,
                "duplicate": False,
                "currency_mismatch": True,
                "manual_review_required": True,
                "target_agent_id": "3601",
                "order_currency": snap.get("order_currency", order_currency),
                "avizo_currency": snap.get("avizo_currency", avizo_currency),
                "reason": (
                    f"Nesoulad měny pro objednávku {order_id} (VS {avizo.vs}): "
                    f"avízo v {avizo_currency}, objednávka v {order_currency} — předáno účetní (3601)."
                ),
                "tx_id": avizo.tx_id,
                "order_id": order_id,
                "display_id": order.get("display_id"),
                "vs": avizo.vs,
                "amount_czk": avizo.amount_czk,
                "enrolment_triggered": False,
                "enrolment_completed": False,
                "retry_required": False,
                **trust_fields,
            }
        if snap.get("potential_duplicate_no_tx_id"):
            return {
                "status": "duplicate_without_tx_id_manual_review",
                "matched": True,
                "duplicate": False,
                "potential_duplicate": True,
                "manual_review_required": True,
                "target_agent_id": "3601",
                "reason": (
                    f"Avízo bez unikátního bankovního tx_id pro objednávku {order_id} (VS {avizo.vs}, "
                    f"{avizo.amount_czk:.2f} Kč, {avizo.payment_date}) se shoduje s již zaevidovanou splátkou "
                    "— nepřipsáno automaticky, předáno účetní (3601)."
                ),
                "tx_id": avizo.tx_id,
                "order_id": order_id,
                "display_id": order.get("display_id"),
                "vs": avizo.vs,
                "amount_czk": avizo.amount_czk,
                "enrolment_triggered": False,
                "enrolment_completed": False,
                "retry_required": False,
                **trust_fields,
            }
        updated_order = snap.get("order") or order
        dup_tx = bool(snap.get("duplicate_tx"))
        is_canceled = bool(snap.get("is_canceled"))
        order_total_hellers = int(snap.get("order_total_hellers") or 0)
        paid_hellers = int(snap.get("paid_hellers") or 0)
        remaining_hellers = int(snap.get("remaining_hellers") or 0)
        overpaid_hellers = int(snap.get("overpaid_hellers") or 0)
        is_fully_paid = bool(snap.get("is_fully_paid"))
        new_payment_status = str(snap.get("payment_status") or "unpaid")
        already_enrolled = bool(snap.get("enrolled"))
        enrolment_not_applicable = bool(snap.get("enrolment_not_applicable"))
        enrolment_claimed = bool(snap.get("enrolment_claimed"))
    else:
        is_canceled = _is_order_canceled_status(order)
        dup_tx = bool(order_store.has_payment_tx(tx_id=avizo.tx_id, message_id=avizo.message_id))
        order_total_hellers = _decimal_to_hellers(Decimal(str(order.get("total") or 0)))
        prev_paid_hellers = _decimal_to_hellers(Decimal(str(order.get("paid_total") or 0)))
        paid_hellers = prev_paid_hellers if dup_tx else (prev_paid_hellers + avizo.amount_hellers)
        remaining_hellers = max(0, order_total_hellers - paid_hellers)
        overpaid_hellers = max(0, paid_hellers - order_total_hellers)
        is_fully_paid = order_total_hellers > 0 and paid_hellers >= order_total_hellers
        new_payment_status = "canceled" if is_canceled else ("paid" if is_fully_paid else "partially_paid")
        already_enrolled = bool(order.get("enrolled"))
        updated_order = order if dup_tx else order_store.record_cs_payment(
            order_id=order_id,
            avizo=avizo,
            new_paid_hellers=paid_hellers,
            remaining_hellers=remaining_hellers,
            new_payment_status=new_payment_status,
        )
        enrolment_claimed = (not is_canceled and is_fully_paid and not already_enrolled and enrol_callback is not None)

    if is_canceled:
        return {
            "status": "canceled_refund_required",
            "matched": True,
            "canceled": True,
            "duplicate": dup_tx,
            "dry_run": bool(dry_run),
            "manual_review_required": True,
            "refund_required": True,
            "target_agent_id": "3601",
            "reason": (
                f"Objednávka {order_id} (VS {avizo.vs}) je stornována — zápis do kurzu nebyl spuštěn, "
                "platba předána účetní (3601) k vyrovnání / refundaci."
            ),
            "tx_id": avizo.tx_id,
            "order_id": order_id,
            "display_id": updated_order.get("display_id", order.get("display_id")),
            "vs": avizo.vs,
            "amount_czk": avizo.amount_czk,
            "order_total_czk": _hellers_to_czk(order_total_hellers),
            "paid_total_czk": _hellers_to_czk(paid_hellers),
            "remaining_czk": 0.0,
            "overpaid_czk": _hellers_to_czk(paid_hellers),
            "payment_status": "canceled",
            "enrolment_triggered": False,
            "enrolment_completed": False,
            "enrolment_result": None,
            "retry_required": False,
            **trust_fields,
        }

    # Objednávka běžného zboží (explicitní seznam položek bez kurzového SKU) nevyžaduje zápis do Moodle!
    explicit_items_without_courses = (
        "items" in updated_order
        and isinstance(updated_order.get("items"), Sequence)
        and not isinstance(updated_order.get("items"), (str, bytes))
        and len(_extract_order_course_skus(updated_order)) == 0
    )
    if explicit_items_without_courses:
        enrolment_not_applicable = True
        if not dry_run and hasattr(order_store, "mark_order_enrolment_not_applicable") and callable(order_store.mark_order_enrolment_not_applicable):
            order_store.mark_order_enrolment_not_applicable(order_id)
        elif not dry_run and enrolment_claimed and hasattr(order_store, "release_enrolment_claim"):
            order_store.release_enrolment_claim(order_id)

    needs_enrolment_retry = bool(
        is_fully_paid
        and not already_enrolled
        and not enrolment_not_applicable
        and not dry_run
        and enrol_callback is not None
    )
    if dup_tx and not needs_enrolment_retry:
        return {
            "status": "duplicate",
            "matched": True,
            "duplicate": True,
            "dry_run": bool(dry_run),
            "tx_id": avizo.tx_id,
            "order_id": order_id,
            "display_id": updated_order.get("display_id", order.get("display_id")),
            "vs": avizo.vs,
            "amount_czk": avizo.amount_czk,
            "order_total_czk": _hellers_to_czk(order_total_hellers),
            "paid_total_czk": _hellers_to_czk(paid_hellers),
            "remaining_czk": _hellers_to_czk(remaining_hellers),
            "overpaid_czk": _hellers_to_czk(overpaid_hellers),
            "payment_status": new_payment_status,
            "enrolment_status": "not_applicable" if enrolment_not_applicable else ("enrolled" if already_enrolled else "pending"),
            "enrolment_triggered": False,
            "enrolment_completed": already_enrolled,
            "enrolment_result": None,
            "retry_required": False,
            **trust_fields,
        }

    result: dict[str, Any] = {
        "status": "paired_full" if is_fully_paid else "paired_partial",
        "matched": True,
        "duplicate": dup_tx,
        "dry_run": bool(dry_run),
        "tx_id": avizo.tx_id,
        "order_id": order_id,
        "display_id": updated_order.get("display_id", order.get("display_id")),
        "vs": avizo.vs,
        "amount_czk": avizo.amount_czk,
        "order_total_czk": _hellers_to_czk(order_total_hellers),
        "paid_total_czk": _hellers_to_czk(paid_hellers),
        "remaining_czk": _hellers_to_czk(remaining_hellers),
        "overpaid_czk": _hellers_to_czk(overpaid_hellers),
        "payment_status": new_payment_status,
        "enrolment_status": "not_applicable" if enrolment_not_applicable else ("enrolled" if already_enrolled else "pending"),
        "enrolment_triggered": False,
        "enrolment_completed": already_enrolled,
        "enrolment_result": None,
        "retry_required": False,
        **trust_fields,
    }

    if needs_enrolment_retry:
        if not enrolment_claimed:
            result["status"] = "enrolment_pending"
            result["retry_required"] = True
            result["enrolment_error"] = "Zápis do kurzu právě probíhá v jiném vlákně / procesu."
            return result
        try:
            enrol_res = enrol_callback(updated_order, avizo, result)
            if isinstance(enrol_res, Mapping) and enrol_res.get("ok") is True and str(enrol_res.get("enrolment_status") or "") == "not_applicable":
                if hasattr(order_store, "mark_order_enrolment_not_applicable") and callable(order_store.mark_order_enrolment_not_applicable):
                    order_store.mark_order_enrolment_not_applicable(order_id)
                elif hasattr(order_store, "release_enrolment_claim") and callable(order_store.release_enrolment_claim):
                    order_store.release_enrolment_claim(order_id)
                result["status"] = "paired_full"
                result["enrolment_status"] = "not_applicable"
                result["enrolment_triggered"] = False
                result["enrolment_completed"] = False
                result["enrolment_result"] = _sanitize_sensitive_payload(enrol_res)
                result["retry_required"] = False
                return result
            confirmed, err_msg = _is_enrolment_result_confirmed(enrol_res)
        except Exception as exc:
            enrol_res = None
            confirmed = False
            err_msg = f"Výjimka při zápisu do kurzu: {exc}"

        result["enrolment_result"] = _sanitize_sensitive_payload(enrol_res)
        if confirmed:
            if hasattr(order_store, "mark_order_enrolled") and callable(order_store.mark_order_enrolled):
                order_store.mark_order_enrolled(order_id)
            result["enrolment_status"] = "enrolled"
            result["enrolment_triggered"] = True
            result["enrolment_completed"] = True
            result["retry_required"] = False
            result["status"] = "paired_full"
        else:
            if hasattr(order_store, "release_enrolment_claim") and callable(order_store.release_enrolment_claim):
                try:
                    order_store.release_enrolment_claim(order_id)
                except Exception:
                    pass
            result["status"] = "enrolment_failed"
            result["enrolment_status"] = "failed"
            result["enrolment_triggered"] = False
            result["enrolment_completed"] = False
            result["enrolment_error"] = err_msg
            result["retry_required"] = True

    return _sanitize_sensitive_payload(result)


def reprocess_pending_unmatched_aviza(
    *,
    order_store: Any,
    enrol_callback: Callable[[Mapping[str, Any], ParsedCsPaymentAvizo, Mapping[str, Any]], Any] | None = None,
    dry_run: bool = False,
    require_bank_settlement: bool = True,
) -> dict[str, Any]:
    """Znovu se pokusí spárovat čekající nespárovaná ověřená ČS avíza po doplnění objednávky/VS."""
    if not (hasattr(order_store, "list_pending_unmatched_aviza") and callable(order_store.list_pending_unmatched_aviza)):
        return {"checked": 0, "resolved": 0, "remaining": 0, "items": [], "errors": []}

    pending_list = list(order_store.list_pending_unmatched_aviza() or [])
    items: list[dict[str, Any]] = []
    errors: list[str] = []
    resolved = 0
    for avizo in pending_list:
        try:
            res = pair_cs_payment_avizo(
                avizo,
                order_store=order_store,
                enrol_callback=enrol_callback,
                dry_run=dry_run,
                require_bank_settlement=require_bank_settlement,
            )
            items.append(res)
            p_status = str(res.get("status") or "")
            if not dry_run and p_status in {"paired_full", "paired_partial", "duplicate", "canceled_refund_required"} and not res.get("retry_required"):
                if hasattr(order_store, "mark_unmatched_avizo_resolved") and callable(order_store.mark_unmatched_avizo_resolved):
                    order_store.mark_unmatched_avizo_resolved(
                        avizo.tx_id,
                        order_id=str(res.get("order_id") or ""),
                        status=p_status,
                    )
                resolved += 1
            elif p_status in {"enrolment_failed", "enrolment_pending", "pairing_error"} or res.get("retry_required"):
                errors.append(f"Čekající ČS avízo {avizo.tx_id} (VS {avizo.vs}): {res.get('enrolment_error') or p_status}")
        except Exception as exc:
            errors.append(f"Čekající ČS avízo {avizo.tx_id} (VS {avizo.vs}): {exc}")

    remaining_after = len(order_store.list_pending_unmatched_aviza() or [])
    return {
        "checked": len(pending_list),
        "resolved": resolved,
        "remaining": remaining_after,
        "items": items,
        "errors": errors,
    }


# =============================================================================
# Hlavní synchronizační orchestrátor (IMAP RO -> klasifikace -> OCR -> ČS párování -> DB)
# =============================================================================

def sync_info_mailbox(
    *,
    config: ForpsiMailConfig,
    backend: Any,
    since_date: str | None = None,
    enable_ocr: bool = True,
    enable_cs_payment_pairing: bool = True,
    dry_run: bool = False,
    limit: int | None = None,
    imap_factory: Callable[..., Any] | None = None,
    ocr_store: Any = None,
    adis_client: Any = None,
    enable_live_adis: bool = True,
    state_file: Path | None = DEFAULT_OCR_STATE_FILE,
    pg_vm: str = DEFAULT_PG_VM,
    pg_database: str = DEFAULT_PG_DATABASE,
    payment_store: Any = None,
    enrol_callback: Callable[..., Any] | None = None,
    require_bank_settlement: bool | None = None,
) -> dict[str, Any]:
    """Synchronizuje `info@polarita.cz` od `since_date` v režimu READ-ONLY a uloží výsledky idempotentně."""
    existing_uids = backend.get_existing_uids(config.user)
    fetched = fetch_forpsi_messages_since(
        config,
        since_date=since_date,
        existing_uids=existing_uids,
        limit=limit,
        imap_factory=imap_factory,
    )

    rows_to_insert: list[dict[str, Any]] = []
    category_counts: dict[str, int] = {
        "faktura_ocr": 0,
        "poptavka_servis": 0,
        "komunikace_klient": 0,
        "automat_notifikace": 0,
    }
    camel_count = 0
    ocr_summary = {
        "invoice_emails_found": 0,
        "attachments_attempted": 0,
        "ingested": 0,
        "duplicates": 0,
        "rejected": 0,
        "invoice_ids": [],
    }
    cs_payments_summary: dict[str, Any] = {
        "aviza_found": 0,
        "paired_full": 0,
        "paired_partial": 0,
        "duplicates": 0,
        "unmatched": 0,
        "ambiguous_vs": 0,
        "ambiguous_duplicate": 0,
        "currency_mismatch": 0,
        "unverified_sender_manual_review": 0,
        "awaiting_bank_settlement_confirmation": 0,
        "canceled_refund_required": 0,
        "enrolment_failed": 0,
        "errors": 0,
        "deferred_uids": [],
        "enrolments_triggered": 0,
        "enrolments_completed": 0,
        "pending_unmatched_checked": 0,
        "pending_unmatched_resolved": 0,
        "pending_unmatched_remaining": 0,
        "items": [],
    }
    effective_payment_store = payment_store
    if effective_payment_store is None and enable_cs_payment_pairing and isinstance(backend, PgInfoPostaBackend):
        effective_payment_store = PgMedusaOrderPaymentStore(vm=pg_vm, eshop_database=DEFAULT_ESHOP_PG_DATABASE)

    effective_enrol_callback = enrol_callback
    if (
        effective_enrol_callback is None
        and enable_cs_payment_pairing
        and effective_payment_store is not None
        and not dry_run
    ):
        effective_enrol_callback = enrol_paid_order_in_moodle

    effective_require_bank_settlement = (
        bool(require_bank_settlement)
        if require_bank_settlement is not None
        else True
    )

    def _accumulate_cs_result(pair_res: Mapping[str, Any]) -> bool:
        sanitized_res = _sanitize_sensitive_payload(dict(pair_res))
        cs_payments_summary["items"].append(sanitized_res)
        p_status = str(sanitized_res.get("status") or "")
        incomplete = False
        if p_status == "paired_full":
            cs_payments_summary["paired_full"] += 1
        elif p_status == "paired_partial":
            cs_payments_summary["paired_partial"] += 1
        elif p_status == "duplicate":
            cs_payments_summary["duplicates"] += 1
        elif p_status == "unmatched":
            cs_payments_summary["unmatched"] += 1
        elif p_status == "ambiguous_vs":
            cs_payments_summary["ambiguous_vs"] += 1
        elif p_status in {"ambiguous_duplicate", "duplicate_without_tx_id_manual_review"}:
            cs_payments_summary["ambiguous_duplicate"] += 1
        elif p_status in {"currency_mismatch", "currency_mismatch_manual_review"}:
            cs_payments_summary["currency_mismatch"] += 1
        elif p_status == "unverified_sender_manual_review":
            cs_payments_summary["unverified_sender_manual_review"] += 1
        elif p_status == "awaiting_bank_settlement_confirmation":
            cs_payments_summary["awaiting_bank_settlement_confirmation"] += 1
        elif p_status == "canceled_refund_required":
            cs_payments_summary["canceled_refund_required"] += 1
        elif p_status in {"enrolment_failed", "enrolment_pending", "pairing_error"}:
            cs_payments_summary["enrolment_failed"] += 1
            cs_payments_summary["errors"] += 1
            incomplete = True
        if sanitized_res.get("retry_required"):
            incomplete = True
        if sanitized_res.get("enrolment_triggered"):
            cs_payments_summary["enrolments_triggered"] += 1
        if sanitized_res.get("enrolment_completed"):
            cs_payments_summary["enrolments_completed"] += 1
        return incomplete

    for parsed in fetched["messages"]:
        cls = classify_email(parsed)
        cat = cls["category"]
        category_counts[cat] = category_counts.get(cat, 0) + 1
        if cls["camel_flagged"]:
            camel_count += 1

        cs_pairing_incomplete = False
        if enable_cs_payment_pairing and cls.get("is_cs_payment_avizo") and not cls["camel_flagged"]:
            cs_avizo = parse_cs_payment_avizo(parsed)
            if cs_avizo is not None:
                cs_payments_summary["aviza_found"] += 1
                if effective_payment_store is not None:
                    try:
                        pair_res = pair_cs_payment_avizo(
                            cs_avizo,
                            order_store=effective_payment_store,
                            enrol_callback=effective_enrol_callback,
                            dry_run=dry_run,
                            require_bank_settlement=effective_require_bank_settlement,
                        )
                        cs_pairing_incomplete = _accumulate_cs_result(pair_res)
                        if cs_pairing_incomplete:
                            err_detail = str(pair_res.get("enrolment_error") or pair_res.get("status") or "error")
                            fetched["errors"].append(
                                f"ČS zápis do kurzu UID {parsed.imap_uid} ({cs_avizo.vs}): {err_detail}"
                            )
                    except Exception as exc:
                        cs_payments_summary["errors"] += 1
                        cs_pairing_incomplete = True
                        fetched["errors"].append(f"ČS párování UID {parsed.imap_uid}: {exc}")

        if cs_pairing_incomplete:
            # NIKDY neoznačovat UID / Message-ID e-mailu jako trvale zpracované při chybě DB, párování nebo zápisu!
            cs_payments_summary["deferred_uids"].append(int(parsed.imap_uid))
            continue

        ocr_invoice_id = ""
        ocr_zpracovano = False
        ocr_attachments_state: dict[str, Any] = {}
        if enable_ocr and cls["is_invoice_candidate"] and not cls["camel_flagged"]:
            ocr_summary["invoice_emails_found"] += 1
            try:
                ocr_res = forward_invoice_attachments_to_ocr(
                    parsed,
                    ocr_store=ocr_store,
                    adis_client=adis_client,
                    enable_live_adis=enable_live_adis,
                    dry_run=dry_run,
                    pg_vm=pg_vm,
                    pg_database=pg_database,
                    state_file=state_file,
                )
                ocr_summary["attachments_attempted"] += int(ocr_res["attempted"])
                ocr_summary["ingested"] += int(ocr_res["ingested"])
                ocr_summary["duplicates"] += int(ocr_res["duplicates"])
                ocr_summary["rejected"] += int(ocr_res["rejected"])
                ocr_zpracovano = bool(ocr_res.get("all_attachments_processed"))
                ocr_attachments_state = dict(ocr_res.get("attachments_state") or {})
                if ocr_res.get("invoice_id"):
                    ocr_invoice_id = str(ocr_res["invoice_id"])
                    for inv_item_id in (ocr_res.get("invoice_ids") or [ocr_invoice_id]):
                        if inv_item_id not in ocr_summary["invoice_ids"]:
                            ocr_summary["invoice_ids"].append(str(inv_item_id))
            except Exception as exc:
                fetched["errors"].append(f"OCR UID {parsed.imap_uid}: {exc}")

        rows_to_insert.append({
            "mailbox": parsed.mailbox,
            "imap_uid": parsed.imap_uid,
            "message_id": parsed.message_id,
            "received_at": parsed.received_at,
            "from_addr": parsed.from_addr,
            "from_name": parsed.from_name,
            "to_addr": parsed.to_addr,
            "subject": parsed.subject,
            "body_preview": parsed.body_preview,
            "body_text": parsed.body_text,
            "has_attachments": parsed.has_attachments,
            "attachment_names": list(parsed.attachment_names),
            "category": cat,
            "priority": cls["priority"],
            "target_agent_id": cls["target_agent_id"],
            "camel_flagged": bool(cls["camel_flagged"]),
            "ocr_invoice_id": ocr_invoice_id,
            "ocr_zpracovano": ocr_zpracovano,
            "ocr_attachments_state": ocr_attachments_state,
            "status": "nova",
        })

    inserted = 0 if dry_run else backend.save_emails_batch(rows_to_insert)

    # Při každém běhu (i při 0 nových zprávách) znovu zkus spárovat čekající nespárovaná ověřená avíza!
    if enable_cs_payment_pairing and effective_payment_store is not None:
        reproc_pending = reprocess_pending_unmatched_aviza(
            order_store=effective_payment_store,
            enrol_callback=effective_enrol_callback,
            dry_run=dry_run,
            require_bank_settlement=effective_require_bank_settlement,
        )
        cs_payments_summary["pending_unmatched_checked"] = int(reproc_pending["checked"])
        cs_payments_summary["pending_unmatched_resolved"] = int(reproc_pending["resolved"])
        cs_payments_summary["pending_unmatched_remaining"] = int(reproc_pending["remaining"])
        for pending_item in reproc_pending["items"]:
            if str(pending_item.get("status") or "") != "unmatched":
                _accumulate_cs_result(pending_item)
        for pending_err in reproc_pending["errors"]:
            fetched["errors"].append(pending_err)

    totals = backend.get_stats() if not dry_run else {}

    return {
        "ok": len(fetched["errors"]) == 0,
        "release_tag": RELEASE_TAG,
        "mailbox": config.user,
        "send_mode": config.send_mode,
        "since_date": fetched["since_date"],
        "dry_run": bool(dry_run),
        "readonly_imap": True,
        "total_matching_uids": fetched["total_matching_uids"],
        "skipped_existing": fetched["skipped_existing"],
        "fetched_new": fetched["fetched_count"],
        "inserted_new": inserted,
        "new_by_category": category_counts,
        "camel_flagged_new": camel_count,
        "ocr": ocr_summary,
        "cs_payments": _sanitize_sensitive_payload(cs_payments_summary),
        "totals": totals,
        "errors": fetched["errors"],
    }


def reprocess_unlinked_invoices(
    *,
    config: ForpsiMailConfig,
    backend: Any,
    dry_run: bool = False,
    imap_factory: Callable[..., Any] | None = None,
    ocr_store: Any = None,
    adis_client: Any = None,
    enable_live_adis: bool = True,
    allow_proforma: bool = True,
    batch_limit: int = 300,
    pg_vm: str = DEFAULT_PG_VM,
    pg_database: str = DEFAULT_PG_DATABASE,
    state_file: Path | None = DEFAULT_OCR_STATE_FILE,
) -> dict[str, Any]:
    """Idempotentně do-zpracuje fakturační e-maily (`category='faktura_ocr'`) s neúplným OCR přes read-only IMAP.

    Filtrace vyřízených e-mailů probíhá v SQL PŘED dávkovým limitem (N17) a stav se eviduje po jednotlivých přílohách.
    """
    if hasattr(backend, "list_unprocessed_invoice_emails") and callable(backend.list_unprocessed_invoice_emails):
        candidates = backend.list_unprocessed_invoice_emails(mailbox=config.user, limit=batch_limit)
    else:
        all_invoice_rows = backend.list_emails(filtr="faktury", limit=batch_limit)
        candidates = [
            row
            for row in all_invoice_rows
            if str(row.get("mailbox") or DEFAULT_MAILBOX) == config.user
            and not bool(row.get("ocr_zpracovano"))
            and not bool(row.get("camel_flagged"))
        ]
    uids = [int(r["imap_uid"]) for r in candidates if r.get("imap_uid")]
    fetched = fetch_forpsi_messages_by_uids(config, uids, imap_factory=imap_factory)
    msgs_by_uid = fetched["messages_by_uid"]
    errors = list(fetched["errors"])

    ingested_total = 0
    duplicates_total = 0
    rejected_total = 0
    linked_emails = 0
    fully_processed_emails = 0
    evaluated_items: list[dict[str, Any]] = []

    for row in candidates:
        posta_id = int(row["id"])
        uid = int(row["imap_uid"])
        parsed = msgs_by_uid.get(uid)
        if parsed is None:
            errors.append(f"UID {uid} (posta_id={posta_id}) nebylo na Forpsi IMAP nalezeno.")
            continue
        existing_att_state = row.get("ocr_attachments_state")
        ocr_res = forward_invoice_attachments_to_ocr(
            parsed,
            ocr_store=ocr_store,
            adis_client=adis_client,
            enable_live_adis=enable_live_adis,
            allow_proforma=allow_proforma,
            dry_run=dry_run,
            pg_vm=pg_vm,
            pg_database=pg_database,
            state_file=state_file,
            existing_attachments_state=existing_att_state if isinstance(existing_att_state, Mapping) else None,
            existing_ocr_invoice_id=str(row.get("ocr_invoice_id") or "").strip(),
        )
        ingested_total += int(ocr_res["ingested"])
        duplicates_total += int(ocr_res["duplicates"])
        rejected_total += int(ocr_res["rejected"])
        inv_id = str(ocr_res.get("invoice_id") or row.get("ocr_invoice_id") or "").strip()
        all_ok = bool(ocr_res.get("all_attachments_processed"))
        att_state = dict(ocr_res.get("attachments_state") or {})
        if not dry_run:
            if hasattr(backend, "update_email_ocr_state") and callable(backend.update_email_ocr_state):
                backend.update_email_ocr_state(
                    posta_id,
                    ocr_invoice_id=inv_id,
                    ocr_zpracovano=all_ok,
                    ocr_attachments_state=att_state,
                )
            elif inv_id:
                backend.update_email_ocr_invoice_id(posta_id, inv_id)
        if inv_id:
            linked_emails += 1
        if all_ok:
            fully_processed_emails += 1
        evaluated_items.append({
            "posta_id": posta_id,
            "imap_uid": uid,
            "from_addr": parsed.from_addr,
            "subject": parsed.subject,
            "ocr_invoice_id": inv_id,
            "ocr_invoice_ids": list(ocr_res.get("invoice_ids") or []),
            "ocr_zpracovano": all_ok,
            "ocr_attachments_state": att_state,
            "ingested": int(ocr_res["ingested"]),
            "duplicates": int(ocr_res["duplicates"]),
            "rejected": int(ocr_res["rejected"]),
            "details": ocr_res.get("details") or [],
        })

    return {
        "ok": len(errors) == 0,
        "release_tag": RELEASE_TAG,
        "mailbox": config.user,
        "dry_run": bool(dry_run),
        "readonly_imap": True,
        "payment_executed": False,
        "candidates_checked": len(candidates),
        "ingested": ingested_total,
        "duplicates": duplicates_total,
        "rejected": rejected_total,
        "linked_emails": linked_emails,
        "fully_processed_emails": fully_processed_emails,
        "items": evaluated_items,
        "errors": errors,
    }


# =============================================================================
# CLI rozhraní
# =============================================================================

def _build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Read-only synchronizace a schvalované odesílání pošty info@polarita.cz (Forpsi IMAP/SMTP)."
    )
    p.add_argument("--sync", action="store_true", help="Synchronizuje nové e-maily z Forpsi IMAP (readonly=True, BODY.PEEK[]).")
    p.add_argument("--reprocess-invoices", action="store_true", help="Idempotentně do-zpracuje nepropojené faktury (category='faktura_ocr') do /ocr-faktur.")
    p.add_argument("--check-smtp-noop", action="store_true", help="Ověří živé přihlášení k Forpsi SMTP TLS přes NOOP (bez odeslání e-mailu).")
    p.add_argument("--since", default="", help=f"IMAP datum SINCE ve formátu DD-Mon-YYYY (výchozí {DEFAULT_SINCE_DATE}).")
    p.add_argument("--env-file", type=Path, default=DEFAULT_ENV_FILE, help=f"Cesta k env souboru Forpsi (výchozí {DEFAULT_ENV_FILE}).")
    p.add_argument("--pg-vm", default=os.environ.get("POLARITA_PG_VM", DEFAULT_PG_VM), help="Incus VM s PostgreSQL.")
    p.add_argument("--pg-database", default=os.environ.get("POLARITA_PG_DATABASE", DEFAULT_PG_DATABASE), help="Název PostgreSQL databáze.")
    p.add_argument("--no-ocr", action="store_true", help="Vypne automatické předávání PDF/ISDOC příloh do OCR M-19.")
    p.add_argument("--no-live-adis", action="store_true", help="Vypne živé dotazy na MFČR ADIS SOAP (použije pouze lokální registr).")
    p.add_argument("--limit", type=int, default=0, help="Volitelný limit počtu nově stažených zpráv v jednom běhu (0 = bez limitu).")
    p.add_argument("--dry-run", action="store_true", help="Nezapisuje do PostgreSQL.")
    p.add_argument("--json", action="store_true", help="Vypíše výsledek jako JSON.")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if not (args.sync or args.reprocess_invoices or args.check_smtp_noop):
        parser.print_help()
        return 0

    config = load_forpsi_config(env_file=args.env_file)

    if args.check_smtp_noop:
        res = verify_smtp_noop(config)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(f"SMTP NOOP {res['host']}:{res['port']} ({res['user']}): code={res['code']} ok={res['ok']}")
        return 0 if res["ok"] else 1

    backend: Any = (
        InMemoryInfoPostaBackend()
        if args.dry_run
        else PgInfoPostaBackend(vm=args.pg_vm, database=args.pg_database)
    )
    report: dict[str, Any] = {}
    if args.sync:
        report = sync_info_mailbox(
            config=config,
            backend=backend,
            since_date=args.since or None,
            enable_ocr=not args.no_ocr,
            dry_run=args.dry_run,
            limit=args.limit if args.limit > 0 else None,
            pg_vm=args.pg_vm,
            pg_database=args.pg_database,
            enrol_callback=None if args.dry_run else enrol_paid_order_in_moodle,
            require_bank_settlement=True,
        )
    if args.reprocess_invoices:
        reproc = reprocess_unlinked_invoices(
            config=config,
            backend=backend,
            dry_run=args.dry_run,
            enable_live_adis=not args.no_live_adis,
            pg_vm=args.pg_vm,
            pg_database=args.pg_database,
        )
        if args.sync:
            report["reprocess_invoices"] = reproc
            report["ok"] = bool(report.get("ok")) and bool(reproc.get("ok"))
        else:
            report = reproc

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    elif args.sync:
        print(
            f"polarita_info_posta ({RELEASE_TAG}): matching={report['total_matching_uids']}, "
            f"new={report['fetched_new']}, inserted={report['inserted_new']}, "
            f"ocr_ingested={report['ocr']['ingested']}, errors={len(report['errors'])}"
        )
    else:
        print(
            f"polarita_info_posta reprocess ({RELEASE_TAG}): checked={report['candidates_checked']}, "
            f"ingested={report['ingested']}, duplicates={report['duplicates']}, "
            f"rejected={report['rejected']}, linked={report['linked_emails']}, errors={len(report['errors'])}"
        )
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
