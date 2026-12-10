#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Příjem a `ai` OCR zpracování faktur ze schránky `fakturace@polarita.cz` (Stalwart Mail → `/ocr-faktur`, Polarita-4.6).

Čistý Python 3.10+ (pouze standardní knihovna, bez externích balíčků).
Zajišťuje živý E2E průchod přijaté faktury:
1. Získání příchozích zpráv a příloh (PDF / ISDOC 6.0.1 XML):
   - Lokální IMAP/IMAPS (`imaplib`) nebo JMAP (`urllib.request`) proti Stalwart Mail.
   - Lokální spool / Maildir adresář (`--spool-dir`) s idempotentním stavovým souborem.
   - Přímé zpracování jednoho souboru (`--eml-file`, `--pdf-file`, `--isdoc-file`) pro E2E testy.
2. Kontrola adresáta (`fakturace@polarita.cz`) a deterministická extrakce:
   - Nativní parser ISDOC 6.0.1 XML (`xml.etree.ElementTree`).
   - Čistý stdlib extraktor textu z PDF (`FlateDecode` + `BT/ET` + `Tj/TJ`, volitelně `pdftotext`)
     napojený na `polarita_ocr_faktur.extract_invoice_fields`.
3. Tvrdé bezpečnostní pojistky modulu M-19 (`polarita_ocr_faktur.validate_invoice_hard_guards`):
   - Přesná kontrola odběratele (`14180324`, `CZ14180324`, PSČ `12000`, název `Polarita s.r.o.`).
   - Český kontrolní součet modulo 11 u IČO dodavatele a shoda DIČ.
   - Přesná `Decimal` aritmetika položek a hlavičky.
   - Kontrola spolehlivosti plátce DPH a zveřejněného účtu v registru `ADIS`.
   - Zpětná validace exportu ISDOC 6.0.1 XML pro `ORG-UOL`.
4. Idempotentní zápis do PostgreSQL (`db_erp_lhutnik`, tabulka `polarita_vlna34.prijata_faktura_ocr`):
   - Faktura vstupuje vždy ve stavu `ceka_na_schvaleni` (věcná i likviditní osa) pro 4-eyes
     schválení (`3601` + `1001`) na `https://firma.polarita.cz/ocr-faktur`.
   - Nikdy neprovádí přímý platební příkaz (`payment_executed=False`).
"""

from __future__ import annotations

import argparse
import base64
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from email import policy as email_policy
from email.message import Message
from email.parser import BytesParser
from email.utils import getaddresses
import hashlib
import imaplib
import json
import os
from pathlib import Path
import re
import shutil
import ssl
import subprocess
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET
import zlib

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import polarita_ocr_faktur as m19  # noqa: E402

RELEASE_TAG = "Polarita-4.6"
DEFAULT_RECIPIENT = "fakturace@polarita.cz"
DEFAULT_PG_VM = "postgres-test"
DEFAULT_PG_DATABASE = "db_erp_lhutnik"
DEFAULT_SPOOL_DIR = Path("/var/lib/polarita-mail-ocr/spool")
DEFAULT_STATE_FILE = Path("/var/lib/polarita-mail-ocr/state.json")
MAX_ATTACHMENT_BYTES = 16 * 1024 * 1024

_ID_RE = re.compile(r"^[A-Za-z0-9._:@/-]{1,128}$")
_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9._-]+")
_PDF_STREAM_RE = re.compile(rb"stream\r?\n(.*?)\r?\nendstream", re.DOTALL)
_PDF_BT_ET_RE = re.compile(rb"BT\b(.*?)\bET\b", re.DOTALL)
_PDF_TOKEN_RE = re.compile(
    rb"(\((?:\\.|[^\\)])*\)|<[0-9A-Fa-f\s]*>|\[(?:[^\[\]]|\((?:\\.|[^\\)])*\))*\]|(?<![A-Za-z0-9_])(?:Tj|TJ|T\*|Td|TD|Tm)(?![A-Za-z0-9_])|['\"])"
)
_PDF_LITERAL_RE = re.compile(rb"\((?:\\.|[^\\)])*\)|<[0-9A-Fa-f\s]*>")
_PDF_HEX_RE = re.compile(rb"^<([0-9A-Fa-f\s]*)>$")
_RECIPIENT_HEADERS = (
    "Delivered-To",
    "X-Original-To",
    "Envelope-To",
    "To",
    "Cc",
    "Apparently-To",
)


@dataclass(frozen=True)
class ExtractedAttachment:
    """Jedna kandidátní příloha (PDF / ISDOC XML / text) vytažená z e-mailu nebo souboru."""

    filename: str
    content_type: str
    kind: str  # "pdf" | "isdoc_xml" | "text"
    payload: bytes
    sha256: str
    source_ref: str
    subject: str = ""
    sender: str = ""
    message_id: str = ""


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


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


def _sql_num(val: Any) -> str:
    try:
        dec = Decimal(str(val).replace(",", "."))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Neplatné číslo: {val!r}") from exc
    if not dec.is_finite():
        raise ValueError("Číslo musí být konečné.")
    return str(dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _sql_json(val: Any) -> str:
    raw = json.dumps(val, ensure_ascii=False, default=m19._json_default).encode("utf-8")
    b64 = base64.b64encode(raw).decode("ascii")
    return f"convert_from(decode({_sql_lit(b64)}, 'base64'), 'UTF8')::jsonb"


def make_deterministic_invoice_id(supplier_ico: str, cislo_faktury: str) -> str:
    """Vytvoří deterministický, URL/SQL-bezpečný `invoice_id` z dvojice `(dodavatel_ico, cislo_faktury)`."""
    clean_ico = m19.normalize_ico(supplier_ico)
    raw_no = str(cislo_faktury or "").strip()
    slug = _SAFE_TOKEN_RE.sub("-", raw_no).strip("-._")[:32] or "INV"
    digest = hashlib.sha256(f"{clean_ico}:{raw_no}".encode("utf-8")).hexdigest()[:8].upper()
    candidate = f"FAC-MAIL-{slug}-{digest}"
    if not _ID_RE.fullmatch(candidate):
        candidate = f"FAC-MAIL-{digest}"
    return candidate


# =============================================================================
# Čistý stdlib PDF text extraktor + minimalistický PDF generátor pro E2E testy
# =============================================================================

def _decode_pdf_literal(token: bytes) -> str:
    """Dekóduje PDF literální řetězec `(...)` včetně escape sekvencí a oktalových znaků."""
    inner = token[1:-1]
    out = bytearray()
    idx = 0
    length = len(inner)
    while idx < length:
        ch = inner[idx]
        if ch == 0x5C and idx + 1 < length:  # backslash
            nxt = inner[idx + 1]
            if nxt == ord("n"):
                out.append(0x0A)
                idx += 2
            elif nxt == ord("r"):
                out.append(0x0D)
                idx += 2
            elif nxt == ord("t"):
                out.append(0x09)
                idx += 2
            elif nxt == ord("b"):
                out.append(0x08)
                idx += 2
            elif nxt == ord("f"):
                out.append(0x0C)
                idx += 2
            elif nxt in (ord("("), ord(")"), ord("\\")):
                out.append(nxt)
                idx += 2
            elif nxt in (0x0A, 0x0D):
                idx += 2
                if nxt == 0x0D and idx < length and inner[idx] == 0x0A:
                    idx += 1
            elif ord("0") <= nxt <= ord("7"):
                oct_digits = bytes([nxt])
                idx += 2
                for _ in range(2):
                    if idx < length and ord("0") <= inner[idx] <= ord("7"):
                        oct_digits += bytes([inner[idx]])
                        idx += 1
                    else:
                        break
                out.append(int(oct_digits, 8) & 0xFF)
            else:
                out.append(nxt)
                idx += 2
        else:
            out.append(ch)
            idx += 1

    raw = bytes(out)
    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be", errors="replace")
    if raw.startswith(b"\xff\xfe"):
        return raw[2:].decode("utf-16-le", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1250", errors="replace")


def _decode_pdf_hex(token: bytes) -> str:
    """Dekóduje PDF hex řetězec `<...>` (podporuje UTF-16BE BOM, UTF-8 i CP1250)."""
    m = _PDF_HEX_RE.match(token)
    if not m:
        return ""
    hex_clean = re.sub(rb"\s+", b"", m.group(1))
    if len(hex_clean) % 2 == 1:
        hex_clean += b"0"
    try:
        raw = bytes.fromhex(hex_clean.decode("ascii"))
    except ValueError:
        return ""
    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be", errors="replace")
    if raw.startswith(b"\xff\xfe"):
        return raw[2:].decode("utf-16-le", errors="replace")
    # UTF-16BE bez BOM (časté v PDF Type0 fontech)
    if len(raw) >= 4 and len(raw) % 2 == 0 and raw[0] == 0 and raw[2] == 0:
        return raw.decode("utf-16-be", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1250", errors="replace")


def _decode_pdf_string_token(token: bytes) -> str:
    if token.startswith(b"(") and token.endswith(b")"):
        return _decode_pdf_literal(token)
    if token.startswith(b"<") and token.endswith(b">"):
        return _decode_pdf_hex(token)
    return ""


def _extract_lines_from_pdf_stream(stream_data: bytes) -> list[str]:
    """Vytáhne textové řádky z jednoho dekomprimovaného PDF content streamu (`BT ... ET`)."""
    lines: list[str] = []
    for bt_match in _PDF_BT_ET_RE.finditer(stream_data):
        block = bt_match.group(1)
        current_line_parts: list[str] = []
        last_operand: bytes | None = None

        for tok_match in _PDF_TOKEN_RE.finditer(block):
            tok = tok_match.group(1)
            if tok.startswith((b"(", b"<", b"[")):
                last_operand = tok
            elif tok == b"Tj":
                if last_operand is not None:
                    current_line_parts.append(_decode_pdf_string_token(last_operand))
                    last_operand = None
            elif tok == b"TJ":
                if last_operand is not None and last_operand.startswith(b"["):
                    for sub in _PDF_LITERAL_RE.finditer(last_operand):
                        current_line_parts.append(_decode_pdf_string_token(sub.group(0)))
                    last_operand = None
            elif tok in (b"Td", b"TD", b"T*", b"Tm"):
                if current_line_parts:
                    joined = "".join(current_line_parts).strip()
                    if joined:
                        lines.append(joined)
                    current_line_parts = []
                last_operand = None
            elif tok in (b"'", b'"'):
                if current_line_parts:
                    joined = "".join(current_line_parts).strip()
                    if joined:
                        lines.append(joined)
                    current_line_parts = []
                if last_operand is not None:
                    current_line_parts.append(_decode_pdf_string_token(last_operand))
                    last_operand = None

        if current_line_parts:
            joined = "".join(current_line_parts).strip()
            if joined:
                lines.append(joined)
    return lines


def extract_text_from_pdf_bytes(pdf_bytes: bytes, *, allow_pdftotext: bool = True) -> str:
    """Extrahuje text z PDF bajtů (volitelně `pdftotext -layout`, s plnohodnotným pure-stdlib fallbackem)."""
    if not pdf_bytes or not pdf_bytes.lstrip().startswith(b"%PDF"):
        raise ValueError("Soubor nemá platnou PDF hlavičku (%PDF).")

    if allow_pdftotext and shutil.which("pdftotext"):
        try:
            done = subprocess.run(
                ["pdftotext", "-layout", "-enc", "UTF-8", "-", "-"],
                input=pdf_bytes,
                capture_output=True,
                timeout=15,
            )
            if done.returncode == 0:
                decoded = done.stdout.decode("utf-8", errors="replace").strip()
                if decoded:
                    return decoded
        except (OSError, subprocess.SubprocessError):
            pass

    extracted_lines: list[str] = []
    for match in _PDF_STREAM_RE.finditer(pdf_bytes):
        raw_stream = match.group(1)
        candidates = [raw_stream]
        for wbits in (zlib.MAX_WBITS, -zlib.MAX_WBITS):
            try:
                decompressed = zlib.decompress(raw_stream, wbits)
                candidates.insert(0, decompressed)
                break
            except zlib.error:
                continue
        for cand in candidates:
            if b"BT" in cand and (b"Tj" in cand or b"TJ" in cand):
                lines = _extract_lines_from_pdf_stream(cand)
                if lines:
                    extracted_lines.extend(lines)
                    break

    if not extracted_lines:
        # Záložní průchod přes nekomprimované BT/ET bloky mimo stream wrapper
        extracted_lines.extend(_extract_lines_from_pdf_stream(pdf_bytes))

    return "\n".join(extracted_lines).strip()


def build_minimal_text_pdf_bytes(lines: Sequence[str], *, compress: bool = True) -> bytes:
    """Vygeneruje validní minimalistický PDF 1.4 dokument s UTF-16BE textem (pro deterministické E2E testy)."""
    stream_cmds: list[bytes] = [b"BT", b"/F1 10 Tf", b"40 790 Td", b"14 TL"]
    for idx, line in enumerate(lines):
        hex_utf16 = (b"\xfe\xff" + str(line).encode("utf-16-be")).hex().upper().encode("ascii")
        if idx > 0:
            stream_cmds.append(b"T*")
        stream_cmds.append(b"<" + hex_utf16 + b"> Tj")
    stream_cmds.append(b"ET")
    raw_content = b"\n".join(stream_cmds) + b"\n"

    if compress:
        stream_body = zlib.compress(raw_content)
        stream_dict = f"<< /Length {len(stream_body)} /Filter /FlateDecode >>".encode("ascii")
    else:
        stream_body = raw_content
        stream_dict = f"<< /Length {len(stream_body)} >>".encode("ascii")

    objects: list[bytes] = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n"
        ),
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        b"5 0 obj\n" + stream_dict + b"\nstream\n" + stream_body + b"\nendstream\nendobj\n",
    ]

    buf = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = [0]
    for obj in objects:
        offsets.append(len(buf))
        buf.extend(obj)

    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(offsets)}\n".encode("ascii"))
    buf.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(
        (
            f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n"
        ).encode("ascii")
    )
    return bytes(buf)


# =============================================================================
# Parser ISDOC 6.0.1 XML
# =============================================================================

def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _find_child(elem: ET.Element | None, *path: str) -> ET.Element | None:
    cur = elem
    for step in path:
        if cur is None:
            return None
        nxt = None
        for child in cur:
            if _local_name(child.tag) == step:
                nxt = child
                break
        cur = nxt
    return cur


def _find_text(elem: ET.Element | None, *path: str) -> str:
    node = _find_child(elem, *path)
    if node is None or node.text is None:
        return ""
    return node.text.strip()


def parse_isdoc_xml_bytes(xml_bytes: bytes) -> dict[str, Any]:
    """Vyparsuje ISDOC 6.0.1 XML fakturu do struktury kompatibilní s `polarita_ocr_faktur`."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise ValueError(f"Neplatný XML dokument: {exc}") from exc

    if _local_name(root.tag) != "Invoice":
        raise ValueError(f"XML není faktura ISDOC (kořenový element '{_local_name(root.tag)}').")

    sup_party = _find_child(root, "AccountingSupplierParty", "Party")
    cust_party = _find_child(root, "AccountingCustomerParty", "Party")
    monetary = _find_child(root, "LegalMonetaryTotal")
    tax_total = _find_child(root, "TaxTotal")
    pay_details = _find_child(root, "PaymentMeans", "Payment", "Details")

    fields: dict[str, Any] = {}
    source_bbox: dict[str, dict[str, Any]] = {}

    def put(name: str, value: Any, row_idx: int) -> None:
        if value not in ("", None):
            fields[name] = value
            source_bbox[name] = {"page": 1, "x": 40.0, "y": round(40.0 + row_idx * 16.0, 2), "w": 220.0, "h": 14.0}

    put("cislo_faktury", _find_text(root, "ID"), 0)
    put("vs", _find_text(pay_details, "VariableSymbol") or re.sub(r"\D", "", _find_text(root, "ID")), 1)
    put("dodavatel_ico", m19.normalize_ico(_find_text(sup_party, "PartyIdentification", "ID")), 2)
    put("dodavatel_dic", m19.normalize_dic(_find_text(sup_party, "PartyTaxScheme", "CompanyID")), 3)
    put("dodavatel_nazev", _find_text(sup_party, "PartyName", "Name"), 4)

    bank_acct = _find_text(pay_details, "ID")
    bank_code = _find_text(pay_details, "BankCode")
    iban_val = _find_text(pay_details, "IBAN")
    if bank_acct and bank_code and "/" not in bank_acct:
        bank_acct = f"{bank_acct}/{bank_code}"
    if not bank_acct and iban_val:
        bank_acct = iban_val
    put("dodavatel_ucet", m19.normalize_bank_account(bank_acct), 5)
    if iban_val:
        put("dodavatel_iban", m19.normalize_bank_account(iban_val), 5)

    put("odberatel_ico", m19.normalize_ico(_find_text(cust_party, "PartyIdentification", "ID")), 6)
    put("odberatel_dic", m19.normalize_dic(_find_text(cust_party, "PartyTaxScheme", "CompanyID")), 7)
    put("odberatel_nazev", _find_text(cust_party, "PartyName", "Name"), 8)
    put("odberatel_psc", m19.normalize_psc(_find_text(cust_party, "PostalAddress", "PostalZone")), 9)

    issue_raw = _find_text(root, "IssueDate")
    due_raw = _find_text(pay_details, "PaymentDueDate")
    duzp_raw = _find_text(root, "TaxPointDate") or issue_raw
    if issue_raw:
        put("datum_vystaveni", m19.parse_czech_date(issue_raw), 10)
    if due_raw:
        put("datum_splatnosti", m19.parse_czech_date(due_raw), 11)
    if duzp_raw:
        put("duzp", m19.parse_czech_date(duzp_raw), 12)

    foreign_curr_raw = _find_text(root, "ForeignCurrencyCode")
    local_curr_raw = _find_text(root, "LocalCurrencyCode")
    foreign_curr_norm = m19._normalize_currency(foreign_curr_raw) if foreign_curr_raw else ""
    local_curr_norm = m19._normalize_currency(local_curr_raw) if local_curr_raw else ""

    curr_rate_raw = _find_text(root, "CurrRate")
    ref_curr_rate_raw = _find_text(root, "RefCurrRate") or "1"
    fx_rate_czk: Decimal | None = None
    if curr_rate_raw:
        try:
            cr_val = Decimal(curr_rate_raw.replace(" ", "").replace(",", "."))
            rcr_val = Decimal(ref_curr_rate_raw.replace(" ", "").replace(",", "."))
            if cr_val > 0 and rcr_val > 0:
                fx_rate_czk = (cr_val / rcr_val).normalize()
                if fx_rate_czk == fx_rate_czk.to_integral():
                    fx_rate_czk = fx_rate_czk.quantize(Decimal("0.01"))
        except Exception:
            fx_rate_czk = None

    local_net_raw = _find_text(monetary, "TaxExclusiveAmount")
    local_vat_raw = _find_text(tax_total, "TaxAmount")
    local_gross_raw = _find_text(monetary, "TaxInclusiveAmount") or _find_text(monetary, "PayableAmount")

    foreign_net_raw = _find_text(monetary, "TaxExclusiveAmountCurr")
    foreign_vat_raw = _find_text(tax_total, "TaxAmountCurr")
    foreign_gross_raw = _find_text(monetary, "TaxInclusiveAmountCurr") or _find_text(monetary, "PayableAmountCurr")

    has_foreign_code = bool(foreign_curr_norm and foreign_curr_norm != (local_curr_norm or "CZK"))
    header_has_foreign_amounts = bool(foreign_net_raw or foreign_vat_raw or foreign_gross_raw)
    header_has_local_amounts = bool(local_net_raw or local_vat_raw or local_gross_raw)
    use_foreign_amounts = has_foreign_code and (header_has_foreign_amounts or not header_has_local_amounts)

    doc_curr = (
        foreign_curr_norm
        if use_foreign_amounts
        else (local_curr_norm or foreign_curr_norm or "CZK")
    )

    if use_foreign_amounts:
        if fx_rate_czk is None and foreign_gross_raw and local_gross_raw:
            try:
                fg_val = m19.parse_czech_decimal(foreign_gross_raw)
                lg_val = m19.parse_czech_decimal(local_gross_raw)
                if fg_val > 0 and lg_val > 0:
                    fx_rate_czk = (lg_val / fg_val).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
            except Exception:
                pass
        net_val: Decimal | None = m19.parse_czech_decimal(foreign_net_raw) if foreign_net_raw else None
        vat_val: Decimal | None = m19.parse_czech_decimal(foreign_vat_raw) if foreign_vat_raw else None
        gross_val: Decimal | None = m19.parse_czech_decimal(foreign_gross_raw) if foreign_gross_raw else None
        if net_val is None and local_net_raw and fx_rate_czk:
            net_val = (m19.parse_czech_decimal(local_net_raw) / fx_rate_czk).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if gross_val is None and local_gross_raw and fx_rate_czk:
            gross_val = (m19.parse_czech_decimal(local_gross_raw) / fx_rate_czk).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if vat_val is None:
            if net_val is not None and gross_val is not None:
                vat_val = (gross_val - net_val).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            elif local_vat_raw and fx_rate_czk:
                vat_val = (m19.parse_czech_decimal(local_vat_raw) / fx_rate_czk).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if net_val is not None:
            put("celkem_bez_dph", net_val, 13)
        if vat_val is not None:
            put("dph_celkem", vat_val, 14)
        if gross_val is not None:
            put("celkem_s_dph", gross_val, 15)
    else:
        if local_net_raw:
            put("celkem_bez_dph", m19.parse_czech_decimal(local_net_raw), 13)
        if local_vat_raw:
            put("dph_celkem", m19.parse_czech_decimal(local_vat_raw), 14)
        if local_gross_raw:
            put("celkem_s_dph", m19.parse_czech_decimal(local_gross_raw), 15)

    put("mena", doc_curr, 16)

    if doc_curr != "CZK":
        if fx_rate_czk is not None:
            fields["fx_rate_czk"] = fx_rate_czk
        if (local_curr_norm or "CZK") == "CZK":
            if local_net_raw:
                fields["celkem_bez_dph_czk"] = m19.parse_czech_decimal(local_net_raw)
            if local_vat_raw:
                fields["dph_celkem_czk"] = m19.parse_czech_decimal(local_vat_raw)
            if local_gross_raw:
                fields["celkem_s_dph_czk"] = m19.parse_czech_decimal(local_gross_raw)
        if "celkem_s_dph_czk" not in fields and fx_rate_czk is not None and "celkem_s_dph" in fields:
            fields["celkem_s_dph_czk"] = (fields["celkem_s_dph"] * fx_rate_czk).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    doc_type = _find_text(root, "DocumentType")
    note_text = _find_text(root, "Note")
    is_proforma = (doc_type == "4") or bool(note_text and m19._PROFORMA_RE.search(note_text))
    if is_proforma:
        fields["is_proforma"] = True

    payable_raw = _find_text(monetary, "PayableAmountCurr") if use_foreign_amounts else _find_text(monetary, "PayableAmount")
    paid_deposits_raw = (
        _find_text(monetary, "PaidDepositsAmountCurr")
        if use_foreign_amounts
        else _find_text(monetary, "PaidDepositsAmount")
    )
    uhrazeno_predem = bool(note_text and m19._PREPAID_RE.search(note_text))
    if not uhrazeno_predem and "celkem_s_dph" in fields and fields["celkem_s_dph"] > Decimal("0.00"):
        if payable_raw:
            try:
                if m19.parse_czech_decimal(payable_raw) == Decimal("0.00"):
                    uhrazeno_predem = True
            except Exception:
                pass
        if not uhrazeno_predem and paid_deposits_raw:
            try:
                if m19.parse_czech_decimal(paid_deposits_raw) >= fields["celkem_s_dph"]:
                    uhrazeno_predem = True
            except Exception:
                pass
    if uhrazeno_predem:
        fields["uhrazeno_predem"] = True
        fields["uhrazeno"] = True
        fields["paid"] = True
        fields["payment_status"] = "paid"
        fields["k_uhrade"] = Decimal("0.00")

    polozky: list[dict[str, Any]] = []
    lines_el = _find_child(root, "InvoiceLines")
    if lines_el is not None:
        raw_line_nodes = [el for el in lines_el if _local_name(el.tag) == "InvoiceLine"]
        local_gross_dec = m19.parse_czech_decimal(local_gross_raw) if local_gross_raw else None
        doc_gross_dec = fields.get("celkem_s_dph")

        # Pokud je dokument v cizí měně, ale řádky nemají *Curr elementy a jejich součet odpovídá
        # zákonné CZK rekapitulaci (např. řádek 25 000 Kč vs hlavička 1 000 EUR při kurzu 25),
        # převedeme řádky konzistentně do měny dokladu, aby hlavička i řádky byly ve stejné měně (X05/N03).
        convert_local_lines_to_doc_curr = False
        if use_foreign_amounts and fx_rate_czk is not None and raw_line_nodes:
            any_line_has_curr = any(
                _find_text(le, "LineExtensionAmountCurr") or _find_text(le, "LineExtensionAmountTaxInclusiveCurr")
                for le in raw_line_nodes
            )
            if not any_line_has_curr:
                raw_local_sum = sum(
                    (m19.parse_czech_decimal(_find_text(le, "LineExtensionAmountTaxInclusive") or "0") for le in raw_line_nodes),
                    Decimal("0.00"),
                )
                if (
                    local_gross_dec is not None
                    and abs(raw_local_sum - local_gross_dec) <= Decimal("0.05")
                    and (doc_gross_dec is None or abs(raw_local_sum - doc_gross_dec) > Decimal("0.05"))
                ):
                    convert_local_lines_to_doc_curr = True

        for idx, line_el in enumerate(raw_line_nodes):
            qty_node = _find_child(line_el, "InvoicedQuantity")
            qty_val = m19.parse_czech_quantity((qty_node.text if qty_node is not None and qty_node.text else "1").strip())
            unit_code = (qty_node.attrib.get("unitCode") if qty_node is not None else None) or "ks"

            net_curr_txt = _find_text(line_el, "LineExtensionAmountCurr") if use_foreign_amounts else ""
            gross_curr_txt = _find_text(line_el, "LineExtensionAmountTaxInclusiveCurr") if use_foreign_amounts else ""
            vat_curr_txt = _find_text(line_el, "LineExtensionTaxAmountCurr") if use_foreign_amounts else ""
            unit_price_curr_txt = _find_text(line_el, "UnitPriceCurr") if use_foreign_amounts else ""

            if use_foreign_amounts and (net_curr_txt or gross_curr_txt):
                net_line = m19.parse_czech_decimal(net_curr_txt or "0")
                gross_line = m19.parse_czech_decimal(gross_curr_txt or "0")
                vat_line = (
                    m19.parse_czech_decimal(vat_curr_txt)
                    if vat_curr_txt
                    else (gross_line - net_line).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                )
                if unit_price_curr_txt:
                    unit_price = m19.parse_czech_decimal(unit_price_curr_txt)
                else:
                    raw_up_txt = _find_text(line_el, "UnitPrice")
                    cand_up = m19.parse_czech_decimal(raw_up_txt) if raw_up_txt else None
                    if cand_up is not None and qty_val and abs((qty_val * cand_up).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) - net_line) <= Decimal("0.01"):
                        unit_price = cand_up
                    else:
                        unit_price = (net_line / qty_val).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if qty_val else Decimal("0.00")
            elif convert_local_lines_to_doc_curr and fx_rate_czk is not None:
                raw_net = m19.parse_czech_decimal(_find_text(line_el, "LineExtensionAmount") or "0")
                raw_gross = m19.parse_czech_decimal(_find_text(line_el, "LineExtensionAmountTaxInclusive") or "0")
                net_line = (raw_net / fx_rate_czk).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                gross_line = (raw_gross / fx_rate_czk).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                vat_line = (gross_line - net_line).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                unit_price = (net_line / qty_val).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if qty_val else Decimal("0.00")
            else:
                net_line = m19.parse_czech_decimal(_find_text(line_el, "LineExtensionAmount") or "0")
                gross_line = m19.parse_czech_decimal(_find_text(line_el, "LineExtensionAmountTaxInclusive") or "0")
                vat_line_txt = _find_text(line_el, "LineExtensionTaxAmount")
                vat_line = (
                    m19.parse_czech_decimal(vat_line_txt)
                    if vat_line_txt
                    else (gross_line - net_line).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                )
                unit_price_txt = _find_text(line_el, "UnitPrice")
                unit_price = (
                    m19.parse_czech_decimal(unit_price_txt)
                    if unit_price_txt
                    else (net_line / qty_val).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if qty_val else Decimal("0.00")
                )

            vat_pct_txt = _find_text(line_el, "ClassifiedTaxCategory", "Percent") or "21"
            desc = _find_text(line_el, "Item", "Description") or f"Položka {idx + 1}"
            bbox = {"page": 1, "x": 40.0, "y": round(340.0 + idx * 18.0, 2), "w": 500.0, "h": 14.0}
            polozky.append(
                {
                    "nazev": desc,
                    "mnozstvi": qty_val,
                    "jednotka": unit_code,
                    "cena_za_jednotku": unit_price,
                    "sazba_dph": m19.parse_czech_quantity(vat_pct_txt),
                    "celkem_bez_dph": net_line,
                    "dph": vat_line,
                    "celkem_s_dph": gross_line,
                    "mena": doc_curr,
                    "source_bbox": bbox,
                }
            )
            source_bbox[f"polozky[{idx}]"] = bbox

    fields["polozky"] = polozky
    missing = [name for name in m19.MANDATORY_FIELDS if name not in fields or fields[name] in ("", None)]
    if not polozky:
        missing.append("polozky")

    return {
        "ok": len(missing) == 0,
        "fields": fields,
        "source_bbox": source_bbox,
        "missing_fields": missing,
        "extraction_meta": {
            "source_format": "isdoc_xml",
            "page_count": 1,
            "item_count": len(polozky),
        },
    }


# =============================================================================
# E-mail MIME parser (.eml) a kontrola adresáta fakturace@polarita.cz
# =============================================================================

def _extract_recipient_addresses(msg: Message) -> set[str]:
    raw_values: list[str] = []
    for hdr in _RECIPIENT_HEADERS:
        raw_values.extend(msg.get_all(hdr, []))
    return {addr.strip().lower() for _, addr in getaddresses(raw_values) if addr and "@" in addr}


def _classify_attachment(filename: str, content_type: str, payload: bytes) -> str | None:
    low_name = (filename or "").strip().lower()
    low_ct = (content_type or "").split(";", 1)[0].strip().lower()
    head = payload[:512].lstrip()

    if low_name.endswith(".pdf") or low_ct == "application/pdf" or head.startswith(b"%PDF"):
        return "pdf"
    if (
        low_name.endswith(".isdoc")
        or low_name.endswith(".xml")
        or low_ct in {"application/xml", "text/xml", "application/isdoc+xml"}
        or (head.startswith(b"<?xml") and b"Invoice" in payload[:2048])
        or (head.startswith(b"<Invoice") and b"isdoc" in payload[:2048].lower())
    ):
        return "isdoc_xml"
    return None


def extract_attachments_from_eml(
    eml_bytes: bytes,
    *,
    expected_recipient: str = DEFAULT_RECIPIENT,
    ignore_recipient_check: bool = False,
    source_ref: str = "eml",
) -> tuple[list[ExtractedAttachment], dict[str, Any]]:
    """Vyparsuje RFC822 e-mail, ověří adresáta a vytáhne PDF/ISDOC XML přílohy."""
    msg = BytesParser(policy=email_policy.default).parsebytes(eml_bytes)
    recipients = _extract_recipient_addresses(msg)
    target = (expected_recipient or "").strip().lower()
    subject = str(msg.get("Subject") or "").strip()
    sender = str(msg.get("From") or "").strip()
    message_id = str(msg.get("Message-ID") or "").strip()

    meta: dict[str, Any] = {
        "source_ref": source_ref,
        "subject": subject,
        "sender": sender,
        "message_id": message_id,
        "recipients": sorted(recipients),
        "recipient_matched": True,
    }
    if target and not ignore_recipient_check and target not in recipients:
        meta["recipient_matched"] = False
        return [], meta

    attachments: list[ExtractedAttachment] = []
    text_body_fallback: list[str] = []

    for part in msg.walk():
        if part.is_multipart():
            continue
        filename = str(part.get_filename() or "").strip()
        content_type = str(part.get_content_type() or "application/octet-stream").strip()
        disposition = str(part.get_content_disposition() or "").strip().lower()
        payload = part.get_payload(decode=True)
        if not payload:
            continue
        if len(payload) > MAX_ATTACHMENT_BYTES:
            continue

        kind = _classify_attachment(filename, content_type, payload)
        if kind is not None:
            attachments.append(
                ExtractedAttachment(
                    filename=filename or f"priloha.{ 'pdf' if kind == 'pdf' else 'isdoc' }",
                    content_type=content_type,
                    kind=kind,
                    payload=payload,
                    sha256=_sha256_hex(payload),
                    source_ref=source_ref,
                    subject=subject,
                    sender=sender,
                    message_id=message_id,
                )
            )
        elif disposition != "attachment" and content_type == "text/plain":
            charset = part.get_content_charset() or "utf-8"
            try:
                text_body_fallback.append(payload.decode(charset, errors="replace"))
            except LookupError:
                text_body_fallback.append(payload.decode("utf-8", errors="replace"))

    # Pokud zpráva neobsahuje PDF ani ISDOC přílohu, ale tělo e-mailu nese kompletní text faktury.
    if not attachments and text_body_fallback:
        combined_text = "\n".join(text_body_fallback).strip()
        low_body = combined_text.lower()
        if ("faktura" in low_body or "daňový doklad" in low_body) and ("ičo" in low_body or "ič:" in low_body):
            raw_txt = combined_text.encode("utf-8")
            attachments.append(
                ExtractedAttachment(
                    filename="email-body.txt",
                    content_type="text/plain; charset=utf-8",
                    kind="text",
                    payload=raw_txt,
                    sha256=_sha256_hex(raw_txt),
                    source_ref=source_ref,
                    subject=subject,
                    sender=sender,
                    message_id=message_id,
                )
            )

    return attachments, meta


# =============================================================================
# Klienti pro příjem zpráv: IMAP/IMAPS, JMAP a lokální Spool
# =============================================================================

@dataclass(frozen=True)
class FetchedMailMessage:
    """Surová zpráva stažená z IMAP, JMAP nebo spool adresáře."""

    source_kind: str  # "imap" | "jmap" | "spool"
    source_ref: str
    raw_bytes: bytes
    file_kind: str = "eml"  # "eml" | "pdf" | "isdoc_xml"
    filename: str = ""
    spool_path: Path | None = None


class ImapMailFetcher:
    """Čistý stdlib IMAP/IMAPS klient pro bezpečné čtení schránky `fakturace@polarita.cz`."""

    def __init__(
        self,
        *,
        host: str,
        port: int = 993,
        username: str,
        password: str,
        folder: str = "INBOX",
        use_ssl: bool = True,
        use_starttls: bool = False,
        cafile: str | None = None,
        include_seen: bool = False,
        mark_seen: bool = False,
        timeout: float = 20.0,
        imap_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.username = username
        self.password = password
        self.folder = folder
        self.use_ssl = bool(use_ssl)
        self.use_starttls = bool(use_starttls)
        self.cafile = cafile
        self.include_seen = bool(include_seen)
        self.mark_seen = bool(mark_seen)
        self.timeout = float(timeout)
        self._imap_factory = imap_factory

    def _build_ssl_context(self) -> ssl.SSLContext:
        ctx = ssl.create_default_context(cafile=self.cafile or None)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        return ctx

    def fetch_messages(self) -> list[FetchedMailMessage]:
        if self._imap_factory is not None:
            client = self._imap_factory(self.host, self.port)
        elif self.use_ssl:
            client = imaplib.IMAP4_SSL(
                self.host,
                self.port,
                ssl_context=self._build_ssl_context(),
                timeout=self.timeout,
            )
        else:
            client = imaplib.IMAP4(self.host, self.port, timeout=self.timeout)
            if self.use_starttls:
                client.starttls(ssl_context=self._build_ssl_context())

        messages: list[FetchedMailMessage] = []
        try:
            client.login(self.username, self.password)
            readonly = not self.mark_seen
            status, _ = client.select(self.folder, readonly=readonly)
            if status != "OK":
                raise RuntimeError(f"IMAP select složky '{self.folder}' selhal ({status}).")

            search_criterion = "ALL" if self.include_seen else "UNSEEN"
            status, data = client.uid("SEARCH", None, search_criterion)
            if status != "OK":
                raise RuntimeError(f"IMAP SEARCH ({search_criterion}) selhal ({status}).")

            uids = [u for u in (data[0] or b"").split() if u]
            fetch_spec = "(RFC822)" if self.mark_seen else "(BODY.PEEK[])"
            for uid in uids:
                f_status, f_data = client.uid("FETCH", uid, fetch_spec)
                if f_status != "OK" or not f_data:
                    continue
                raw_msg = b""
                for item in f_data:
                    if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
                        raw_msg = bytes(item[1])
                        break
                if raw_msg:
                    uid_str = uid.decode("ascii", errors="replace")
                    messages.append(
                        FetchedMailMessage(
                            source_kind="imap",
                            source_ref=f"imap://{self.host}:{self.port}/{self.folder}/uid/{uid_str}",
                            raw_bytes=raw_msg,
                            file_kind="eml",
                            filename=f"imap-uid-{uid_str}.eml",
                        )
                    )
        finally:
            try:
                client.logout()
            except Exception:
                pass
        return messages


class JmapMailFetcher:
    """Čistý stdlib JMAP klient (RFC 8620/8621) pro Stalwart Mail."""

    def __init__(
        self,
        *,
        base_url: str,
        username: str,
        password: str,
        mailbox_role: str = "inbox",
        cafile: str | None = None,
        timeout: float = 20.0,
        limit: int = 50,
        http_opener: Callable[[Request, float, ssl.SSLContext | None], bytes] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.mailbox_role = mailbox_role
        self.cafile = cafile
        self.timeout = float(timeout)
        self.limit = int(limit)
        self._http_opener = http_opener

    def _auth_header(self) -> str:
        import base64

        token = base64.b64encode(f"{self.username}:{self.password}".encode("utf-8")).decode("ascii")
        return f"Basic {token}"

    def _ssl_ctx(self) -> ssl.SSLContext | None:
        if not self.base_url.lower().startswith("https://"):
            return None
        ctx = ssl.create_default_context(cafile=self.cafile or None)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        return ctx

    def _request_bytes(self, url: str, *, method: str = "GET", payload: bytes | None = None) -> bytes:
        headers = {
            "Authorization": self._auth_header(),
            "Accept": "application/json, message/rfc822, */*",
        }
        if payload is not None:
            headers["Content-Type"] = "application/json"
        req = Request(url, data=payload, headers=headers, method=method)
        ctx = self._ssl_ctx()
        if self._http_opener is not None:
            return self._http_opener(req, self.timeout, ctx)
        try:
            with urlopen(req, timeout=self.timeout, context=ctx) as resp:
                return resp.read()
        except (HTTPError, URLError) as exc:
            raise RuntimeError(f"JMAP požadavek na {url} selhal: {exc}") from exc

    def _rebase_url(self, target_url: str) -> str:
        """Přesměruje interní Stalwart JMAP URL (např. bez portu) na nakonfigurovaný `base_url`."""
        base = urlsplit(self.base_url)
        parsed = urlsplit(target_url)
        if not parsed.scheme or not parsed.netloc:
            return urljoin(self.base_url + "/", target_url.lstrip("/"))
        if parsed.scheme == base.scheme and parsed.netloc == base.netloc:
            return target_url
        return urlunsplit((base.scheme, base.netloc, parsed.path, parsed.query, parsed.fragment))

    def _jmap_call(self, api_url: str, method_calls: list[list[Any]]) -> dict[str, Any]:
        req_body = {
            "using": ["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail"],
            "methodCalls": method_calls,
        }
        return json.loads(
            self._request_bytes(
                api_url,
                method="POST",
                payload=json.dumps(req_body).encode("utf-8"),
            ).decode("utf-8")
        )

    def _resolve_mailbox_id(self, api_url: str, account_id: str) -> str:
        """Vyhledá přesné JMAP `mailbox_id` podle role (s fallbackem na název složky, fail-closed při nenalezení)."""
        for mb_filter in ({"role": self.mailbox_role}, {"name": self.mailbox_role}):
            resp = self._jmap_call(
                api_url,
                [["Mailbox/query", {"accountId": account_id, "filter": mb_filter}, "mb0"]],
            )
            for call in resp.get("methodResponses") or []:
                if isinstance(call, list) and len(call) >= 2 and call[0] == "Mailbox/query":
                    ids = list((call[1] or {}).get("ids") or [])
                    if ids:
                        return str(ids[0])
        raise RuntimeError(f"JMAP schránka/složka '{self.mailbox_role}' nebyla nalezena.")

    def fetch_messages(self) -> list[FetchedMailMessage]:
        session_url = urljoin(self.base_url + "/", ".well-known/jmap")
        session = json.loads(self._request_bytes(session_url).decode("utf-8"))
        api_url = self._rebase_url(str(session.get("apiUrl") or urljoin(self.base_url + "/", "jmap")))
        download_tpl = str(session.get("downloadUrl") or "")
        primary_accounts = session.get("primaryAccounts") or {}
        account_id = str(
            primary_accounts.get("urn:ietf:params:jmap:mail")
            or next(iter((session.get("accounts") or {}).keys()), "")
        )
        if not account_id:
            raise RuntimeError("JMAP session nevrátila žádný mailový accountId.")

        mailbox_id = self._resolve_mailbox_id(api_url, account_id)
        page_size = max(1, int(self.limit))

        email_items: list[dict[str, Any]] = []
        seen_email_ids: set[str] = set()
        position = 0
        max_pages = 1000

        for _ in range(max_pages):
            resp = self._jmap_call(
                api_url,
                [
                    [
                        "Email/query",
                        {
                            "accountId": account_id,
                            "filter": {"inMailbox": mailbox_id},
                            "sort": [{"property": "receivedAt", "isAscending": False}],
                            "position": position,
                            "limit": page_size,
                            "calculateTotal": True,
                        },
                        "q0",
                    ],
                    [
                        "Email/get",
                        {
                            "accountId": account_id,
                            "#ids": {"resultOf": "q0", "name": "Email/query", "path": "/ids"},
                            "properties": ["id", "blobId", "subject"],
                        },
                        "g0",
                    ],
                ],
            )
            query_data: dict[str, Any] = {}
            page_items: list[dict[str, Any]] = []
            for call in resp.get("methodResponses") or []:
                if not isinstance(call, list) or len(call) < 2:
                    continue
                if call[0] == "Email/query" and isinstance(call[1], dict):
                    query_data = call[1]
                elif call[0] == "Email/get" and isinstance(call[1], dict):
                    page_items = list(call[1].get("list") or [])

            page_ids = list(query_data.get("ids") or [])
            total_raw = query_data.get("total")
            returned_pos = int(query_data.get("position", position))

            for item in page_items:
                eid = str(item.get("id") or "")
                if eid and eid in seen_email_ids:
                    continue
                if eid:
                    seen_email_ids.add(eid)
                email_items.append(item)

            step_count = len(page_ids) if query_data else len(page_items)
            if step_count <= 0:
                break
            position = returned_pos + step_count
            if total_raw is not None:
                if position >= int(total_raw):
                    break
            elif step_count < page_size:
                break

        messages: list[FetchedMailMessage] = []
        for item in email_items:
            email_id = str(item.get("id") or "")
            blob_id = str(item.get("blobId") or "")
            if not blob_id or not download_tpl:
                continue
            dl_url = self._rebase_url(
                download_tpl.replace("{accountId}", quote(account_id, safe=""))
                .replace("{blobId}", quote(blob_id, safe=""))
                .replace("{name}", quote(f"{email_id or blob_id}.eml", safe=""))
                .replace("{type}", quote("message/rfc822", safe=""))
            )
            raw_msg = self._request_bytes(dl_url)
            if raw_msg:
                messages.append(
                    FetchedMailMessage(
                        source_kind="jmap",
                        source_ref=f"jmap://{account_id}/{mailbox_id}/{email_id or blob_id}",
                        raw_bytes=raw_msg,
                        file_kind="eml",
                        filename=f"jmap-{email_id or blob_id}.eml",
                    )
                )
        return messages


def scan_spool_directory(spool_dir: Path) -> list[FetchedMailMessage]:
    """Načte kandidátní `.eml`, `.pdf`, `.isdoc`, `.xml` soubory ze spoolu (příp. Maildir `new/`)."""
    if not spool_dir.exists():
        return []
    scan_dirs = [spool_dir]
    maildir_new = spool_dir / "new"
    if maildir_new.is_dir():
        scan_dirs.append(maildir_new)

    found: list[FetchedMailMessage] = []
    seen_paths: set[Path] = set()
    for folder in scan_dirs:
        for path in sorted(folder.iterdir()):
            if not path.is_file() or path in seen_paths or path.name.startswith("."):
                continue
            seen_paths.add(path)
            low = path.suffix.lower()
            if low == ".eml" or folder.name == "new":
                f_kind = "eml"
            elif low == ".pdf":
                f_kind = "pdf"
            elif low in {".isdoc", ".xml"}:
                f_kind = "isdoc_xml"
            else:
                continue
            raw = path.read_bytes()
            if not raw or len(raw) > MAX_ATTACHMENT_BYTES:
                continue
            found.append(
                FetchedMailMessage(
                    source_kind="spool",
                    source_ref=str(path),
                    raw_bytes=raw,
                    file_kind=f_kind,
                    filename=path.name,
                    spool_path=path,
                )
            )
    return found


# =============================================================================
# Perzistence do db_erp_lhutnik (polarita_vlna34.prijata_faktura_ocr)
# =============================================================================

class InMemoryOcrIngestStore:
    """In-memory úložiště pro deterministické jednotkové testy a `--dry-run`."""

    def __init__(self, initial_rows: Sequence[Mapping[str, Any]] | None = None) -> None:
        self.rows: list[dict[str, Any]] = [dict(r) for r in (initial_rows or [])]

    def insert_invoice_idempotent(self, row: Mapping[str, Any]) -> tuple[bool, str]:
        inv_id = str(row["invoice_id"])
        sup_ico = str(row["dodavatel_ico"])
        inv_no = str(row["cislo_faktury"])
        for existing in self.rows:
            if existing["invoice_id"] == inv_id:
                return False, existing["invoice_id"]
            if existing["dodavatel_ico"] == sup_ico and existing["cislo_faktury"] == inv_no:
                return False, existing["invoice_id"]
        rec = dict(row)
        rec.setdefault("created_at", _utc_now_iso())
        self.rows.append(rec)
        return True, inv_id

    def list_invoices(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.rows]


class PgLhutnikOcrStore:
    """Produkční PostgreSQL úložiště proti `db_erp_lhutnik` (`polarita_vlna34.prijata_faktura_ocr`)."""

    def __init__(
        self,
        *,
        vm: str = DEFAULT_PG_VM,
        database: str = DEFAULT_PG_DATABASE,
        timeout: int = 30,
        psql_runner: Callable[[str], str] | None = None,
    ) -> None:
        self.vm = vm
        self.database = database
        self.timeout = int(timeout)
        self._psql_runner = psql_runner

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
            raise RuntimeError(f"PostgreSQL zápis ({self.vm}/{self.database}) selhal: {detail}")
        return done.stdout.strip()

    def build_idempotent_insert_sql(self, row: Mapping[str, Any]) -> str:
        """Sestaví bezpečný idempotentní INSERT (chrání `invoice_id` i `(dodavatel_ico, cislo_faktury)`) včetně `payload_json`."""
        inv_id = _sql_id(row["invoice_id"])
        sup_ico = _sql_lit(row["dodavatel_ico"])
        sup_name = _sql_lit(row["dodavatel_nazev"])
        inv_no = _sql_lit(row["cislo_faktury"])
        cust_ico = _sql_lit(row["odberatel_ico"])
        cust_dic = _sql_lit(row["odberatel_dic"])
        cust_psc = _sql_lit(row["odberatel_psc"])
        net_val = _sql_num(row["celkem_bez_dph"])
        gross_val = _sql_num(row["celkem_s_dph"])
        adis_st = _sql_id(row.get("adis_status") or "OK")
        sub_st = _sql_id(row.get("substantive_status") or "ceka_na_schvaleni")
        liq_st = _sql_id(row.get("liquidity_status") or "ceka_na_schvaleni")
        uol_sha = _sql_lit(row.get("uol_xml_sha256") or "")
        dec_ref = _sql_lit(row.get("decisions_ref") or "")
        payload_obj = row.get("payload_json")
        if not isinstance(payload_obj, Mapping):
            payload_obj = {}
        payload_sql = _sql_json(payload_obj)

        return (
            "ALTER TABLE polarita_vlna34.prijata_faktura_ocr "
            "ADD COLUMN IF NOT EXISTS payload_json JSONB NOT NULL DEFAULT '{}'::jsonb;\n"
            "INSERT INTO polarita_vlna34.prijata_faktura_ocr ("
            "invoice_id, dodavatel_ico, dodavatel_nazev, cislo_faktury, "
            "odberatel_ico, odberatel_dic, odberatel_psc, "
            "celkem_bez_dph, celkem_s_dph, adis_status, "
            "substantive_status, liquidity_status, uol_xml_sha256, decisions_ref, payload_json"
            ") SELECT "
            f"{inv_id}, {sup_ico}, {sup_name}, {inv_no}, "
            f"{cust_ico}, {cust_dic}, {cust_psc}, "
            f"{net_val}, {gross_val}, {adis_st}, "
            f"{sub_st}, {liq_st}, {uol_sha}, {dec_ref}, {payload_sql} "
            "WHERE NOT EXISTS ("
            "SELECT 1 FROM polarita_vlna34.prijata_faktura_ocr "
            f"WHERE dodavatel_ico = {sup_ico} AND cislo_faktury = {inv_no}"
            ") ON CONFLICT (invoice_id) DO NOTHING RETURNING invoice_id;"
        )

    def insert_invoice_idempotent(self, row: Mapping[str, Any]) -> tuple[bool, str]:
        sql = self.build_idempotent_insert_sql(row)
        returned = self._run_psql(sql).strip()
        if returned:
            return True, returned.splitlines()[0].strip()
        return False, str(row["invoice_id"])


# =============================================================================
# Stavový soubor (deduplikace SHA-256) a ADIS registr
# =============================================================================

def load_adis_client(
    registry_json_path: Path | None = None,
    *,
    enable_live_adis: bool = True,
    ttl_seconds: int | None = None,
) -> m19.HybridAdisRegistryClient | m19.LocalAdisRegistryClient:
    """Sestaví jednotného produkčního ADIS klienta přes `polarita_ocr_faktur.build_adis_client` (bez demo záznamů)."""
    return m19.build_adis_client(
        enable_live_adis=enable_live_adis,
        extra_registry_json=registry_json_path,
        ttl_seconds=ttl_seconds,
        include_demo_suppliers=False,
    )


def _load_state(state_file: Path | None) -> dict[str, Any]:
    if state_file is None or not state_file.is_file():
        return {"processed_sha256": {}, "last_run_utc": None}
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("processed_sha256"), dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"processed_sha256": {}, "last_run_utc": None}


def _save_state(state_file: Path | None, state: Mapping[str, Any]) -> None:
    if state_file is None:
        return
    state_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_file.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp_path.replace(state_file)


# =============================================================================
# Hlavní orchestrační pipeline: Mail/Soubor -> OCR -> M-19 Pojistky -> DB
# =============================================================================

class MailOcrIngestPipeline:
    """Orchestrátor příjmu faktur ze schránky `fakturace@polarita.cz` do `/ocr-faktur`."""

    def __init__(
        self,
        *,
        store: Any,
        adis_client: Any = None,
        expected_recipient: str = DEFAULT_RECIPIENT,
        ignore_recipient_check: bool = False,
        allowed_psc: Iterable[str] = m19.ALLOWED_COMPANY_PSC,
        strict_unpublished_account: bool = False,
        allow_pdftotext: bool = True,
        state_file: Path | None = None,
        fx_rates: Mapping[str, Any] | None = None,
        allow_live_fx: bool = True,
    ) -> None:
        self.store = store
        self.adis_client = adis_client if adis_client is not None else m19.build_adis_client(enable_live_adis=True)
        self.expected_recipient = expected_recipient
        self.ignore_recipient_check = bool(ignore_recipient_check)
        self.allowed_psc = tuple(allowed_psc)
        self.strict_unpublished_account = bool(strict_unpublished_account)
        self.allow_pdftotext = bool(allow_pdftotext)
        self.state_file = state_file
        self.fx_rates = dict(fx_rates) if fx_rates else None
        self.allow_live_fx = bool(allow_live_fx)
        self._state = _load_state(state_file)

    def _extract_document(self, att: ExtractedAttachment) -> dict[str, Any]:
        if att.kind == "isdoc_xml":
            return parse_isdoc_xml_bytes(att.payload)
        if att.kind == "pdf":
            text = extract_text_from_pdf_bytes(att.payload, allow_pdftotext=self.allow_pdftotext)
            if not text:
                raise ValueError(f"Z PDF '{att.filename}' se nepodařilo vytěžit žádný text.")
            extracted = m19.extract_invoice_fields(text)
            extracted.setdefault("extraction_meta", {})["source_format"] = "pdf"
            return extracted
        text = att.payload.decode("utf-8", errors="replace")
        extracted = m19.extract_invoice_fields(text)
        extracted.setdefault("extraction_meta", {})["source_format"] = "text"
        return extracted

    def process_attachment(self, att: ExtractedAttachment, *, invoice_id_override: str | None = None) -> dict[str, Any]:
        """Zpracuje jednu přílohu přes M-19 extraktor, tvrdé pojistky a idempotentní zápis do DB."""
        if att.sha256 in self._state["processed_sha256"] and not invoice_id_override:
            prev = self._state["processed_sha256"][att.sha256]
            return {
                "ok": True,
                "status": "SKIPPED_SEEN",
                "filename": att.filename,
                "kind": att.kind,
                "sha256": att.sha256,
                "invoice_id": prev.get("invoice_id"),
                "payment_executed": False,
            }

        try:
            extracted = self._extract_document(att)
        except Exception as exc:
            return {
                "ok": False,
                "status": "EXTRACTION_FAILED",
                "http_status": 422,
                "error_code": "CHYBA_EXTRAKCE",
                "message": str(exc),
                "filename": att.filename,
                "kind": att.kind,
                "sha256": att.sha256,
                "payment_executed": False,
            }

        validation = m19.validate_invoice_hard_guards(
            extracted,
            adis_client=self.adis_client,
            allowed_psc=self.allowed_psc,
            strict_unpublished_account=self.strict_unpublished_account,
            fx_rates=self.fx_rates,
            allow_live_fx=self.allow_live_fx,
        )
        if not validation.get("ok"):
            return {
                "ok": False,
                "status": "REJECTED_HARD_GUARD",
                "http_status": int(validation.get("http_status") or 422),
                "error_code": validation.get("error_code") or "GUARD_FAILED",
                "message": validation.get("message") or "Tvrdá pojistka M-19 odmítla fakturu.",
                "reasons": validation.get("reasons") or [],
                "filename": att.filename,
                "kind": att.kind,
                "sha256": att.sha256,
                "payment_executed": False,
            }

        fields = extracted["fields"]
        is_proforma = bool(validation.get("is_proforma") or fields.get("is_proforma"))
        uhrazeno_predem = bool(fields.get("uhrazeno_predem") or fields.get("uhrazeno") or fields.get("paid"))
        # Zpětná kontrola validního ISDOC 6.0.1 XML pro ORG-UOL ještě před uložením.
        uol_preview = m19.export_uol_xml(fields, validation_result=validation, prepared_by=m19.OWNER_UCETNI_PID)

        sup_ico = m19.normalize_ico(fields["dodavatel_ico"])
        inv_no = str(fields["cislo_faktury"]).strip()
        invoice_id = (invoice_id_override or "").strip() or make_deterministic_invoice_id(sup_ico, inv_no)
        sup_name = str(fields.get("dodavatel_nazev") or f"Dodavatel {sup_ico}").strip()
        cust_ico = m19.normalize_ico(fields["odberatel_ico"])
        cust_dic = m19.normalize_dic(fields["odberatel_dic"])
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
            if att.kind == "isdoc_xml"
            else None
        )
        payload_json = m19.build_invoice_payload_json(
            fields,
            validation_result=validation,
            raw_isdoc_xml=raw_isdoc_xml,
            source_meta={
                "source_ref": att.source_ref,
                "filename": att.filename,
                "kind": att.kind,
                "sha256": att.sha256,
                "subject": att.subject,
                "sender": att.sender,
                "message_id": att.message_id,
            },
        )

        row = {
            "invoice_id": invoice_id,
            "dodavatel_ico": sup_ico,
            "dodavatel_nazev": sup_name,
            "cislo_faktury": inv_no,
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
        inserted, persisted_id = self.store.insert_invoice_idempotent(row)
        self._state["processed_sha256"][att.sha256] = {
            "invoice_id": persisted_id,
            "cislo_faktury": inv_no,
            "dodavatel_ico": sup_ico,
            "processed_at_utc": _utc_now_iso(),
        }
        return {
            "ok": True,
            "status": "INGESTED" if inserted else "DUPLICATE_INVOICE",
            "inserted": inserted,
            "invoice_id": persisted_id,
            "cislo_faktury": inv_no,
            "dodavatel_ico": sup_ico,
            "dodavatel_nazev": sup_name,
            "odberatel_ico": cust_ico,
            "odberatel_dic": cust_dic,
            "odberatel_psc": cust_psc,
            "celkem_bez_dph": str(net_val),
            "celkem_s_dph": str(gross_val),
            "adis_status": "OK",
            "substantive_status": "ceka_na_schvaleni",
            "liquidity_status": "ceka_na_schvaleni",
            "isdoc_preview_valid": bool(uol_preview.get("xml_valid")),
            "isdoc_preview_sha256": uol_preview.get("sha256"),
            "warnings": list(validation.get("warnings") or []),
            "filename": att.filename,
            "kind": att.kind,
            "sha256": att.sha256,
            "payment_executed": False,
        }

    def process_eml_bytes(
        self,
        eml_bytes: bytes,
        *,
        source_ref: str = "eml",
        invoice_id_override: str | None = None,
    ) -> dict[str, Any]:
        attachments, mail_meta = extract_attachments_from_eml(
            eml_bytes,
            expected_recipient=self.expected_recipient,
            ignore_recipient_check=self.ignore_recipient_check,
            source_ref=source_ref,
        )
        if not mail_meta["recipient_matched"]:
            return {
                "ok": True,
                "status": "SKIPPED_RECIPIENT_MISMATCH",
                "mail": mail_meta,
                "results": [],
                "payment_executed": False,
            }
        if not attachments:
            return {
                "ok": True,
                "status": "NO_INVOICE_ATTACHMENTS",
                "mail": mail_meta,
                "results": [],
                "payment_executed": False,
            }
        results = [
            self.process_attachment(
                att,
                invoice_id_override=invoice_id_override if len(attachments) == 1 else None,
            )
            for att in attachments
        ]
        all_ok = all(r["ok"] for r in results)
        return {
            "ok": all_ok,
            "status": "PROCESSED" if all_ok else "PARTIAL_OR_REJECTED",
            "mail": mail_meta,
            "results": results,
            "payment_executed": False,
        }

    def process_direct_file(
        self,
        path: Path,
        *,
        file_kind: str,
        invoice_id_override: str | None = None,
    ) -> dict[str, Any]:
        raw = path.read_bytes()
        if file_kind == "eml":
            return self.process_eml_bytes(raw, source_ref=str(path), invoice_id_override=invoice_id_override)
        att = ExtractedAttachment(
            filename=path.name,
            content_type="application/pdf" if file_kind == "pdf" else "application/xml",
            kind=file_kind,
            payload=raw,
            sha256=_sha256_hex(raw),
            source_ref=str(path),
        )
        res = self.process_attachment(att, invoice_id_override=invoice_id_override)
        return {
            "ok": res["ok"],
            "status": res["status"],
            "source_ref": str(path),
            "results": [res],
            "payment_executed": False,
        }

    def process_fetched_messages(
        self,
        messages: Sequence[FetchedMailMessage],
        *,
        move_processed: bool = False,
    ) -> list[dict[str, Any]]:
        outcomes: list[dict[str, Any]] = []
        for msg in messages:
            if msg.file_kind == "eml":
                out = self.process_eml_bytes(msg.raw_bytes, source_ref=msg.source_ref)
            else:
                att = ExtractedAttachment(
                    filename=msg.filename or "priloha",
                    content_type="application/pdf" if msg.file_kind == "pdf" else "application/xml",
                    kind=msg.file_kind,
                    payload=msg.raw_bytes,
                    sha256=_sha256_hex(msg.raw_bytes),
                    source_ref=msg.source_ref,
                )
                res = self.process_attachment(att)
                out = {
                    "ok": res["ok"],
                    "status": res["status"],
                    "source_ref": msg.source_ref,
                    "results": [res],
                    "payment_executed": False,
                }
            outcomes.append(out)
            if move_processed and msg.spool_path is not None and msg.spool_path.exists():
                target_sub = "processed" if out["ok"] else "rejected"
                dest_dir = msg.spool_path.parent / target_sub
                dest_dir.mkdir(parents=True, exist_ok=True)
                msg.spool_path.replace(dest_dir / msg.spool_path.name)
        return outcomes

    def flush_state(self) -> None:
        self._state["last_run_utc"] = _utc_now_iso()
        _save_state(self.state_file, self._state)


# =============================================================================
# CLI rozhraní
# =============================================================================

def _read_secret(direct: str | None, file_path: str | None, env_name: str) -> str:
    if direct:
        return direct
    if file_path:
        return Path(file_path).read_text(encoding="utf-8").strip()
    return os.environ.get(env_name, "").strip()


def _build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Příjem a ai OCR zpracování přijatých faktur ze schránky fakturace@polarita.cz do /ocr-faktur."
    )
    p.add_argument("--auto", action="store_true", help="Automatický běh (timer): použije IMAP/JMAP (pokud je nastaven) + spool.")
    p.add_argument("--eml-file", type=Path, help="Zpracuje jeden RFC822 .eml soubor (E2E test).")
    p.add_argument("--pdf-file", type=Path, help="Zpracuje přímo jeden PDF soubor (E2E test).")
    p.add_argument("--isdoc-file", type=Path, help="Zpracuje přímo jeden ISDOC 6.0.1 XML soubor (E2E test).")
    p.add_argument("--spool-dir", type=Path, default=None, help=f"Adresář spool / Maildir (výchozí při --auto: {DEFAULT_SPOOL_DIR}).")
    p.add_argument("--move-processed", action="store_true", help="Přesune zpracované soubory ve spoolu do processed/ nebo rejected/.")

    p.add_argument("--imap-host", default=os.environ.get("POLARITA_MAIL_IMAP_HOST", ""), help="Hostname/IP IMAP serveru (Stalwart).")
    p.add_argument("--imap-port", type=int, default=int(os.environ.get("POLARITA_MAIL_IMAP_PORT", "993")), help="Port IMAP/IMAPS.")
    p.add_argument("--imap-user", default=os.environ.get("POLARITA_MAIL_IMAP_USER", DEFAULT_RECIPIENT), help="Uživatel IMAP.")
    p.add_argument("--imap-password", default="", help="Heslo IMAP (pro testy; v produkci použijte --imap-password-file nebo env).")
    p.add_argument("--imap-password-file", default=os.environ.get("POLARITA_MAIL_IMAP_PASSWORD_FILE", ""), help="Soubor s heslem IMAP.")
    p.add_argument("--imap-folder", default=os.environ.get("POLARITA_MAIL_IMAP_FOLDER", "INBOX"), help="IMAP složka.")
    p.add_argument("--imap-starttls", action="store_true", help="Použije STARTTLS místo implicitního IMAPS.")
    p.add_argument("--imap-no-ssl", action="store_true", help="Vypne implicitní TLS (jen pro lokální STARTTLS/testy).")
    p.add_argument("--imap-cafile", default=os.environ.get("POLARITA_MAIL_CAFILE", ""), help="Volitelný CA certifikát pro TLS ověření.")
    p.add_argument("--include-seen", action="store_true", help="Načte i již přečtené (SEEN) e-maily.")
    p.add_argument("--mark-seen", action="store_true", help="Označí zpracované e-maily v IMAP jako přečtené.")

    p.add_argument("--jmap-url", default=os.environ.get("POLARITA_MAIL_JMAP_URL", ""), help="Základní URL JMAP serveru (Stalwart).")
    p.add_argument("--jmap-user", default=os.environ.get("POLARITA_MAIL_JMAP_USER", DEFAULT_RECIPIENT), help="Uživatel JMAP.")
    p.add_argument("--jmap-password", default="", help="Heslo/token JMAP.")
    p.add_argument("--jmap-password-file", default=os.environ.get("POLARITA_MAIL_JMAP_PASSWORD_FILE", ""), help="Soubor s heslem JMAP.")
    p.add_argument("--jmap-mailbox", default="inbox", help="Role JMAP složky (výchozí inbox).")

    p.add_argument("--recipient", default=DEFAULT_RECIPIENT, help=f"Očekávaný adresát (výchozí {DEFAULT_RECIPIENT}).")
    p.add_argument("--ignore-recipient-check", action="store_true", help="Přeskočí kontrolu hlavičky adresáta v .eml.")
    p.add_argument("--invoice-id", default="", help="Volitelné explicitní invoice_id pro testovací jeden soubor.")

    p.add_argument("--pg-vm", default=os.environ.get("POLARITA_PG_VM", DEFAULT_PG_VM), help=f"Incus instance PostgreSQL (výchozí {DEFAULT_PG_VM}).")
    p.add_argument("--pg-database", default=os.environ.get("POLARITA_PG_DATABASE", DEFAULT_PG_DATABASE), help=f"PostgreSQL databáze (výchozí {DEFAULT_PG_DATABASE}).")
    p.add_argument("--adis-registry-json", type=Path, default=None, help="Volitelný lokální JSON registr ADIS.")
    p.add_argument("--no-live-adis", action="store_true", help="Vypne živé dotazy na MFČR ADIS SOAP (použije pouze lokální registr).")
    p.add_argument("--adis-ttl-seconds", type=int, default=None, help="TTL pro lokální záznamy ADIS v sekundách (výchozí 86400 s).")
    p.add_argument("--strict-unpublished-account", action="store_true", help="Odmítne nezveřejněný bankovní účet i pod zákonným limitem.")
    p.add_argument("--state-file", type=Path, default=None, help=f"Stavový soubor deduplikace (při --auto: {DEFAULT_STATE_FILE}).")
    p.add_argument("--no-state", action="store_true", help="Nečte ani neukládá stavový soubor deduplikace.")
    p.add_argument("--dry-run", action="store_true", help="Nezapisuje do PostgreSQL (použije in-memory úložiště).")
    p.add_argument("--json", action="store_true", help="Vytiskne strukturovaný JSON report.")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    has_direct = bool(args.eml_file or args.pdf_file or args.isdoc_file)
    has_imap = bool(args.imap_host)
    has_jmap = bool(args.jmap_url)
    spool_dir = args.spool_dir or (DEFAULT_SPOOL_DIR if args.auto else None)

    if not (args.auto or has_direct or has_imap or has_jmap or spool_dir):
        parser.print_help()
        return 0

    state_file: Path | None = None
    if not args.no_state:
        if args.state_file is not None:
            state_file = args.state_file
        elif args.auto or spool_dir is not None or has_imap or has_jmap:
            state_file = DEFAULT_STATE_FILE

    store: Any = (
        InMemoryOcrIngestStore()
        if args.dry_run
        else PgLhutnikOcrStore(vm=args.pg_vm, database=args.pg_database)
    )
    adis_client = load_adis_client(
        args.adis_registry_json,
        enable_live_adis=not args.no_live_adis,
        ttl_seconds=args.adis_ttl_seconds,
    )
    pipeline = MailOcrIngestPipeline(
        store=store,
        adis_client=adis_client,
        expected_recipient=args.recipient,
        ignore_recipient_check=args.ignore_recipient_check,
        strict_unpublished_account=args.strict_unpublished_account,
        state_file=state_file,
    )

    outcomes: list[dict[str, Any]] = []
    sources_used: list[str] = []
    warnings: list[str] = []
    errors: list[str] = []

    if args.eml_file:
        sources_used.append(f"eml:{args.eml_file}")
        outcomes.append(pipeline.process_direct_file(args.eml_file, file_kind="eml", invoice_id_override=args.invoice_id or None))
    if args.pdf_file:
        sources_used.append(f"pdf:{args.pdf_file}")
        outcomes.append(pipeline.process_direct_file(args.pdf_file, file_kind="pdf", invoice_id_override=args.invoice_id or None))
    if args.isdoc_file:
        sources_used.append(f"isdoc:{args.isdoc_file}")
        outcomes.append(pipeline.process_direct_file(args.isdoc_file, file_kind="isdoc_xml", invoice_id_override=args.invoice_id or None))

    if has_imap:
        imap_pw = _read_secret(args.imap_password, args.imap_password_file, "POLARITA_MAIL_IMAP_PASSWORD")
        if not imap_pw:
            errors.append("IMAP host je nastaven, ale chybí heslo (POLARITA_MAIL_IMAP_PASSWORD / --imap-password-file).")
        else:
            sources_used.append(f"imap:{args.imap_host}:{args.imap_port}/{args.imap_folder}")
            try:
                fetcher = ImapMailFetcher(
                    host=args.imap_host,
                    port=args.imap_port,
                    username=args.imap_user,
                    password=imap_pw,
                    folder=args.imap_folder,
                    use_ssl=not (args.imap_no_ssl or args.imap_starttls),
                    use_starttls=args.imap_starttls,
                    cafile=args.imap_cafile or None,
                    include_seen=args.include_seen,
                    mark_seen=args.mark_seen,
                )
                outcomes.extend(pipeline.process_fetched_messages(fetcher.fetch_messages()))
            except Exception as exc:
                errors.append(f"IMAP chyba: {exc}")

    if has_jmap:
        jmap_pw = _read_secret(args.jmap_password, args.jmap_password_file, "POLARITA_MAIL_JMAP_PASSWORD")
        if not jmap_pw:
            errors.append("JMAP URL je nastavena, ale chybí heslo (POLARITA_MAIL_JMAP_PASSWORD / --jmap-password-file).")
        else:
            sources_used.append(f"jmap:{args.jmap_url}")
            try:
                fetcher_j = JmapMailFetcher(
                    base_url=args.jmap_url,
                    username=args.jmap_user,
                    password=jmap_pw,
                    mailbox_role=args.jmap_mailbox,
                    cafile=args.imap_cafile or None,
                )
                outcomes.extend(pipeline.process_fetched_messages(fetcher_j.fetch_messages()))
            except Exception as exc:
                errors.append(f"JMAP chyba: {exc}")

    if spool_dir is not None:
        sources_used.append(f"spool:{spool_dir}")
        spool_msgs = scan_spool_directory(spool_dir)
        outcomes.extend(pipeline.process_fetched_messages(spool_msgs, move_processed=args.move_processed))

    if args.auto and not has_imap and not has_jmap:
        warnings.append(
            "IMAP/JMAP přístup k Stalwart Mail není nakonfigurován (stalwart-mx-test aktuálně poslouchá jen SMTP:25); zpracován lokální spool."
        )

    if not args.dry_run:
        pipeline.flush_state()

    flat_results = [r for o in outcomes for r in (o.get("results") or [])]
    ingested_count = sum(1 for r in flat_results if r.get("status") == "INGESTED")
    duplicate_count = sum(1 for r in flat_results if r.get("status") in {"DUPLICATE_INVOICE", "SKIPPED_SEEN"})
    rejected_count = sum(1 for r in flat_results if not r.get("ok"))

    overall_ok = (len(errors) == 0) and (rejected_count == 0 or not has_direct)
    report = {
        "ok": overall_ok,
        "release_tag": RELEASE_TAG,
        "timestamp_utc": _utc_now_iso(),
        "recipient": args.recipient,
        "dry_run": bool(args.dry_run),
        "payment_executed": False,
        "sources": sources_used,
        "summary": {
            "messages_checked": len(outcomes),
            "attachments_evaluated": len(flat_results),
            "ingested": ingested_count,
            "duplicates_or_seen": duplicate_count,
            "rejected": rejected_count,
        },
        "warnings": warnings,
        "errors": errors,
        "outcomes": outcomes,
    }

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(
            f"polarita-mail-ocr-ingest ({RELEASE_TAG}): "
            f"ingested={ingested_count}, duplicates={duplicate_count}, rejected={rejected_count}, errors={len(errors)}"
        )
    return 0 if overall_ok else 1


if __name__ == "__main__":
    sys.exit(main())
