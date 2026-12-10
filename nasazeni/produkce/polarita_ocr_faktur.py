#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OCR extraktor přijatých českých faktur, tvrdé pojistky ADIS/odběratele a 4-eyes schvalování (krok M-19, Polarita-4.9).

Čistý Python 3.10+ (pouze standardní knihovna).
Implementuje požadavky kroku M-19 (`ai` OCR přijatých faktur, kontrola PSČ/IČO a 4-eyes schvalování):
1. Deterministický OCR extraktor hlavičky i řádků českých přijatých faktur (`extract_invoice_fields`):
   - Vyčítá všechna povinná pole (`cislo_faktury`, `vs`, `dodavatel_ico`, `dodavatel_dic`,
     `dodavatel_ucet`, `odberatel_ico`, `odberatel_dic`, `odberatel_psc`, `datum_vystaveni`,
     `datum_splatnosti`, `duzp`, `celkem_bez_dph`, `dph_celkem`, `celkem_s_dph`, `mena`),
     řádky faktury (`polozky`) a souřadnice zvýraznění (`source_bbox`: stránka + `x, y, w, h`)
     pro každé vyčtené pole pro vizuální kontrolu nad PDF.
2. Tvrdá validace odběratele a `ADIS` (`validate_invoice_hard_guards`):
   - `check_customer_identity`: odběratel musí mít přesné IČO `14180324`, DIČ `CZ14180324`
     a povolené firemní PSČ (`12000`), jinak vrací `HTTP 422 CHYBNY_ODBERATEL`.
   - Český modulo-11 kontrolní součet IČO dodavatele (`validate_czech_ico`).
   - `check_adis_reliability` (injektovatelný lokální/mock klient `ADIS`): nespolehlivý plátce
     (`nespolehlivy_platce=True`) nebo nezveřejněný bankovní účet nad zákonný limit tvrdě zastaví
     průchod (`HTTP 422 ADIS_NESPOLEHLIVY_PLATCE` / `ADIS_NEZVEREJNENY_UCET`).
   - Aritmetická kontrola `soucet(radky) == celkem_bez_dph` a `bez_dph + dph == celkem_s_dph` (`Decimal`).
3. Dvoustupňové 4-eyes schvalování (`InvoiceApprovalWorkflow`):
   - Oddělené stavy: věcné schválení (`schvalit_k_uhrade`) vs. řízení likvidity (`odlozit_kvuli_cashflow`).
   - `3601` (`Eva Kučerová`) smí pouze připravit čistou validní XML předávku pro `ORG-UOL`
     (`export_uol_xml` — ISDOC-kompatibilní validní UTF-8 XML ověřené přes `ElementTree.fromstring` + SHA-256);
     NIKDY nesmí zadat přímý platební příkaz (`payment_executed=False`).
   - Příkaz k platbě odchází výhradně jako návrh do `Decisions` pro jednatele `1001`
     (`mutation_confirm=True`, `status="pending"`).
4. Vizuální side-by-side HTML náhled (`render_invoice_review_html`) se zvýrazněnými rámečky na PDF.
5. Vestavěná sada 20 vzorových českých faktur a CLI (`--demo-20-invoices --json`).
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import html
from http import HTTPStatus
import json
import os
from pathlib import Path
import re
import socket
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
import uuid
import xml.etree.ElementTree as ET
import zlib
from zoneinfo import ZoneInfo

VERSION = "3.35"
RELEASE_TAG = "Polarita-4.9"
PRAGUE_TZ = ZoneInfo("Europe/Prague")

COMPANY_NAME = "Polarita s.r.o."
COMPANY_ICO = "14180324"
COMPANY_DIC = "CZ14180324"
COMPANY_PSC = "12000"
ALLOWED_COMPANY_PSC: frozenset[str] = frozenset({"12000"})
BRANCH_ID = "CZ-101"

OWNER_UCETNI_PID = "3601"
OWNER_UCETNI_NAME = "Eva Kučerová"
OWNER_PROGRAMATOR_PID = "3701"
APPROVER_JEDNATEL_PID = "1001"
APPROVER_JEDNATEL_NAME = "Václav Šercl"
TARGET_ACCOUNTING_ORG = "ORG-UOL"
DEFAULT_DECISIONS_AGENT_ID = os.environ.get("POLARITA_DECISIONS_AGENT_ID", "3602")

DEFAULT_BRANA_SOCK = Path(os.environ.get("POLARITA_BRANA_SOCK", "/run/pol-agent-brana/brana.sock"))
DEFAULT_TRUSTED_SUPPLIERS_JSON = Path(
    os.environ.get("POLARITA_ADIS_SUPPLIERS_JSON", "/etc/polarita-mail-ocr/doveryhodni-dodavatele.json")
)
DEFAULT_ADIS_TTL_SECONDS = 86400
ADIS_SOAP_URL = "https://adisrws.mfcr.cz/dpr/axis2/services/rozhraniCRPDPH.rozhraniCRPDPHSOAP"
CNB_DAILY_FX_URL = (
    "https://www.cnb.cz/cs/financni-trhy/devizovy-trh/kurzy-devizoveho-trhu/"
    "kurzy-devizoveho-trhu/denni_kurz.txt"
)
ISDOC_NAMESPACE = "http://isdoc.cz/namespace/2013"
ISDOC_FORMAT_TAG = "ISDOC-6.0.1"
_UNSET = object()


def get_default_adis_ttl_seconds() -> int:
    """Vrátí platný TTL (v sekundách) pro lokální ADIS záznamy z env `POLARITA_ADIS_TTL_SECONDS`."""
    raw = os.environ.get("POLARITA_ADIS_TTL_SECONDS", "").strip()
    if raw:
        try:
            val = int(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_ADIS_TTL_SECONDS

# Zákonný limit dvojnásobku limitu pro hotovostní platby při ručení za nezveřejněný účet v ADIS.
ZAKONNY_LIMIT_NEZVEREJNENY_UCET_CZK = Decimal("540000.00")
CENT_QUANT = Decimal("0.01")

MANDATORY_FIELDS: tuple[str, ...] = (
    "cislo_faktury",
    "vs",
    "dodavatel_ico",
    "dodavatel_dic",
    "dodavatel_ucet",
    "odberatel_ico",
    "odberatel_dic",
    "odberatel_psc",
    "datum_vystaveni",
    "datum_splatnosti",
    "duzp",
    "celkem_bez_dph",
    "dph_celkem",
    "celkem_s_dph",
    "mena",
)

SUBSTANTIVE_STATES: frozenset[str] = frozenset({"cekajici", "schvalit_k_uhrade", "zamitnout"})
LIQUIDITY_STATES: frozenset[str] = frozenset({"neposouzeno", "uvolnit_k_uhrade", "odlozit_kvuli_cashflow"})

_TWO_COL_SPLIT_X = 285.0
_Y_BUCKET_TOLERANCE = 10.0

_ICO_RE = re.compile(r"\b(\d[\d\s]{6,10}\d)\b")
_DIC_RE = re.compile(r"\b([A-Z]{2}\s*\d{8,10})\b", re.IGNORECASE)
_PSC_RE = re.compile(r"\b(\d{3}\s?\d{2})\b")
_CZ_BANK_RE = re.compile(r"\b((?:\d{1,6}\s*-\s*)?\d{2,10}\s*/\s*\d{4})\b")
_IBAN_RE = re.compile(r"\b([A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){3,6})\b")
_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2}|\d{1,2}\.\s*\d{1,2}\.\s*\d{4})")
_AMOUNT_TOKEN_RE = re.compile(r"(-?\d{1,3}(?:[ .]\d{3})+(?:[.,]\d{1,2})?|-?\d+(?:[.,]\d{1,2})?)")
_CURRENCY_RE = re.compile(r"\b(CZK|EUR|USD|Kč)\b", re.IGNORECASE)
_PROFORMA_RE = re.compile(
    r"(?i)\b(?:proforma(?:\s+faktura)?|zálohov[áa]\s+faktura|zalohov[áa]\s+faktura|"
    r"výzva\s+k\s+(?:úhradě|platbě)|nejedná\s+se\s+o\s+daňový\s+doklad)\b"
)
_PREPAID_RE = re.compile(
    r"(?i)(?:faktura\s+je\s+(?:již\s+)?(?:zaplacen[áa]|uhrazen[áa])|prosím,\s*neplaťte|please\s+do\s+not\s+pay|"
    r"invoice\s+is\s+(?:already\s+)?paid|uhrazeno\s+předem|zaplaceno\s+předem|již\s+uhrazeno|"
    r"stav\s+úhrady\s*:\s*(?:uhrazeno|zaplaceno|paid)|paid\s+in\s+advance)"
)
_FX_RATE_RE = re.compile(
    r"(?i)\b(?:směnný\s+kurz|kurz\s+čnb|kurz|fx\s*rate|exchange\s*rate)\b"
    r"(?:\s*(EUR|USD|GBP|PLN))?\s*:?\s*"
    r"(?:1\s*(EUR|USD|GBP|PLN)\s*=\s*)?"
    r"(\d{1,4}(?:[.,]\d{1,4})?)"
    r"(?:\s*(CZK|Kč)(?:\s*/\s*(EUR|USD|GBP|PLN))?)?"
)


@dataclass(frozen=True)
class OcrLine:
    """Jeden řádek / textový blok z OCR se souřadnicemi na stránce PDF."""

    page: int
    x: float
    y: float
    w: float
    h: float
    text: str


def _canonical_json(data: Any) -> str:
    """Kanonická deterministická serializace JSON."""
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=_json_default)


def _json_default(obj: Any) -> Any:
    """JSON serializátor pro `Decimal`, `date` a `datetime`."""
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    raise TypeError(f"Objekt typu {type(obj).__name__} není serializovatelný do JSON.")


def _sha256_hex(raw: str | bytes) -> str:
    """Vrátí SHA-256 hex otisk."""
    data = raw.encode("utf-8") if isinstance(raw, str) else raw
    return hashlib.sha256(data).hexdigest()


def _format_timestamps(dt_utc: datetime) -> dict[str, Any]:
    """Vrátí časové značky v UTC i Europe/Prague."""
    utc_dt = dt_utc.astimezone(timezone.utc)
    prg_dt = utc_dt.astimezone(PRAGUE_TZ)
    return {
        "timestamp_utc": utc_dt.isoformat(),
        "timestamp_prague": prg_dt.isoformat(),
        "epoch_seconds": int(utc_dt.timestamp()),
    }


def normalize_ico(value: Any) -> str:
    """Normalizuje české IČO odstraněním mezer."""
    return re.sub(r"\s+", "", str(value or "")).strip()


def validate_czech_ico(ico: Any) -> bool:
    """Ověří platnost 8místného českého IČO váženým kontrolním součtem modulo 11."""
    clean = normalize_ico(ico)
    if not re.fullmatch(r"\d{8}", clean):
        return False
    weighted_sum = sum(int(clean[idx]) * (8 - idx) for idx in range(7))
    remainder = weighted_sum % 11
    if remainder == 0:
        expected_digit = 1
    elif remainder == 1:
        expected_digit = 0
    else:
        expected_digit = 11 - remainder
    return int(clean[7]) == expected_digit


def normalize_dic(value: Any) -> str:
    """Normalizuje DIČ (velká písmena bez mezer)."""
    return re.sub(r"\s+", "", str(value or "")).upper().strip()


def normalize_psc(value: Any) -> str:
    """Normalizuje PSČ odstraněním mezer (`120 00` -> `12000`)."""
    return re.sub(r"\s+", "", str(value or "")).strip()


def normalize_bank_account(value: Any) -> str:
    """Normalizuje české číslo účtu (odstraní mezery a úvodní nuly předčíslí/čísla) nebo IBAN."""
    raw = re.sub(r"\s+", "", str(value or "")).upper().strip()
    if not raw:
        return ""
    if "/" in raw:
        left, bank_code = raw.split("/", 1)
        if "-" in left:
            prefix, number = left.split("-", 1)
            prefix_clean = prefix.lstrip("0")
            number_clean = number.lstrip("0") or "0"
            if prefix_clean:
                return f"{prefix_clean}-{number_clean}/{bank_code}"
            return f"{number_clean}/{bank_code}"
        number_clean = left.lstrip("0") or "0"
        return f"{number_clean}/{bank_code}"
    return raw


_THOUSANDS_DOT_ONLY_RE = re.compile(r"^[+-]?[1-9]\d{0,2}(?:\.\d{3})+$")
_XML_INVALID_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _normalize_czech_number_text(value: Any, *, strip_currency: bool = False) -> str:
    """Normalizuje český i ISO zápis čísla na ASCII řetězec vhodný pro `Decimal`."""
    if isinstance(value, bool):
        raise ValueError(f"Neplatná číselná hodnota: {value!r}")
    text = str(value or "").strip()
    if strip_currency:
        text = re.sub(r"(?i)\b(czk|eur|usd|kč)\b", "", text)
    text = text.replace("\u00a0", "").replace(" ", "").strip()
    if not text:
        raise ValueError("Prázdná číselná hodnota.")
    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        text = text.replace(",", ".")
    elif text.count(".") > 1 or _THOUSANDS_DOT_ONLY_RE.fullmatch(text):
        text = text.replace(".", "")
    return text


def parse_czech_decimal(value: Any) -> Decimal:
    """Převede český i ISO zápis částky (`12 450,00 Kč`, `1.250`, `1.250,50`, `12450.00`) na `Decimal`."""
    if isinstance(value, Decimal):
        return value.quantize(CENT_QUANT, rounding=ROUND_HALF_UP)
    if isinstance(value, bool):
        raise ValueError(f"Neplatná číselná hodnota: {value!r}")
    if isinstance(value, (int, float)):
        return Decimal(str(value)).quantize(CENT_QUANT, rounding=ROUND_HALF_UP)
    text = _normalize_czech_number_text(value, strip_currency=True)
    try:
        return Decimal(text).quantize(CENT_QUANT, rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValueError(f"Neplatná číselná hodnota: {value!r}") from exc


def parse_czech_quantity(value: Any) -> Decimal:
    """Převede množství na `Decimal` bez vynuceného zaokrouhlení na 2 místa."""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        raise ValueError(f"Neplatné množství: {value!r}")
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        return Decimal(str(value))
    text = _normalize_czech_number_text(value, strip_currency=False)
    try:
        return Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"Neplatné množství: {value!r}") from exc


def parse_czech_date(value: Any) -> str:
    """Převede české (`DD.MM.YYYY`, `DD. MM. YYYY`) nebo ISO datum na `YYYY-MM-DD`."""
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("Prázdné datum.")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        date.fromisoformat(raw)
        return raw
    match = re.fullmatch(r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})", raw)
    if match:
        day, month, year = int(match.group(1)), int(match.group(2)), int(match.group(3))
        return date(year, month, day).isoformat()
    raise ValueError(f"Neplatný formát data: {value!r}")


def _normalize_currency(raw: str | None) -> str:
    """Normalizuje kód měny (`Kč` -> `CZK`)."""
    token = (raw or "").strip().upper()
    if token in {"KČ", "KC", "CZK", ""}:
        return "CZK"
    return token


def _make_bbox(page: int, x: float, y: float, w: float, h: float) -> dict[str, Any]:
    """Vytvoří kanonický slovník souřadnic `source_bbox`."""
    return {
        "page": int(page),
        "x": round(float(x), 2),
        "y": round(float(y), 2),
        "w": round(float(w), 2),
        "h": round(float(h), 2),
    }


def _sub_bbox(line: OcrLine, start_char: int, end_char: int) -> dict[str, Any]:
    """Vypočte přesnější souřadnice podřetězce uvnitř OCR řádku."""
    total_len = max(1, len(line.text))
    s = max(0, min(total_len, start_char))
    e = max(s + 1, min(total_len, end_char))
    sub_x = line.x + (s / total_len) * line.w
    sub_w = max(12.0, ((e - s) / total_len) * line.w)
    return _make_bbox(line.page, sub_x, line.y, sub_w, line.h)


# =============================================================================
# Čistý stdlib PDF extraktor textu a souřadnic s podporou ToUnicode CMap a CTM
# =============================================================================

_PDF_OBJ_RE = re.compile(rb"(\d+)\s+0\s+obj\b(.*?)\bendobj\b", re.DOTALL)
_PDF_STREAM_BODY_RE = re.compile(rb"stream\r?\n(.*?)\r?\n?endstream", re.DOTALL)
_PDF_CONTENT_TOK_RE = re.compile(
    rb"(/[A-Za-z0-9_.+-]+|\((?:\\.|[^\\)])*\)|<[0-9A-Fa-f\s]*>|\[(?:[^\[\]]|\((?:\\.|[^\\)])*\))*\]|"
    rb"[+-]?(?:\d+\.?\d*|\.\d+)|(?<![A-Za-z0-9_])(?:q|Q|cm|Tf|TL|Tj|TJ|T\*|Td|TD|Tm|BT|ET)(?![A-Za-z0-9_])|['\"])"
)
_PDF_ARRAY_ITEM_RE = re.compile(rb"\((?:\\.|[^\\)])*\)|<[0-9A-Fa-f\s]*>|[+-]?(?:\d+\.?\d*|\.\d+)")


def _pdf_mat_mul(m1: tuple[float, ...], m2: tuple[float, ...]) -> tuple[float, ...]:
    """Vynásobí dvě 2D afinní PDF matice `(a, b, c, d, e, f)` (`m2` v prostoru `m1`)."""
    a1, b1, c1, d1, e1, f1 = m1
    a2, b2, c2, d2, e2, f2 = m2
    return (
        a2 * a1 + b2 * c1,
        a2 * b1 + b2 * d1,
        c2 * a1 + d2 * c1,
        c2 * b1 + d2 * d1,
        e2 * a1 + f2 * c1 + e1,
        e2 * b1 + f2 * d1 + f1,
    )


def _pdf_decompress_stream(obj_body: bytes) -> bytes | None:
    """Extrahuje a případně dekomprimuje stream (`FlateDecode`) z těla PDF objektu."""
    m = _PDF_STREAM_BODY_RE.search(obj_body)
    if not m:
        return None
    raw = m.group(1)
    if b"/FlateDecode" in obj_body:
        for wbits in (zlib.MAX_WBITS, -zlib.MAX_WBITS):
            try:
                return zlib.decompress(raw, wbits)
            except zlib.error:
                continue
    return raw


def _pdf_parse_tounicode_cmap(cmap_bytes: bytes) -> tuple[dict[bytes, str], set[int]]:
    """Vyparsuje PDF `/ToUnicode` CMap (`beginbfchar` a `beginbfrange`) do mapy `bytes -> str`."""
    text = cmap_bytes.decode("latin1", errors="ignore")
    mapping: dict[bytes, str] = {}
    code_lens: set[int] = set()

    def _hex_to_unicode(hex_str: str) -> str:
        raw = bytes.fromhex(hex_str)
        if len(raw) % 2 == 1:
            raw = b"\x00" + raw
        return raw.decode("utf-16-be", errors="replace")

    for block in re.findall(r"beginbfchar(.*?)endbfchar", text, re.DOTALL):
        for src_h, dst_h in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", block):
            if len(src_h) % 2 == 1:
                src_h = "0" + src_h
            src_b = bytes.fromhex(src_h)
            code_lens.add(len(src_b))
            mapping[src_b] = _hex_to_unicode(dst_h)

    for block in re.findall(r"beginbfrange(.*?)endbfrange", text, re.DOTALL):
        for s_h, _e_h, arr in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*\[(.*?)\]", block, re.DOTALL):
            if len(s_h) % 2 == 1:
                s_h = "0" + s_h
            start_i = int(s_h, 16)
            nbytes = max(1, len(s_h) // 2)
            code_lens.add(nbytes)
            for idx, v_h in enumerate(re.findall(r"<([0-9A-Fa-f]+)>", arr)):
                mapping[(start_i + idx).to_bytes(nbytes, "big")] = _hex_to_unicode(v_h)
        cleaned = re.sub(r"<[0-9A-Fa-f]+>\s*<[0-9A-Fa-f]+>\s*\[.*?\]", "", block, flags=re.DOTALL)
        for s_h, e_h, dst_h in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", cleaned):
            if len(s_h) % 2 == 1:
                s_h = "0" + s_h
            start_i = int(s_h, 16)
            end_i = int(e_h, 16)
            nbytes = max(1, len(s_h) // 2)
            code_lens.add(nbytes)
            dst_i = int(dst_h, 16)
            dst_len = max(2, len(dst_h) // 2)
            if end_i < start_i or (end_i - start_i) > 65536:
                continue
            for offset in range(end_i - start_i + 1):
                v = (dst_i + offset).to_bytes(dst_len, "big")
                if len(v) % 2 == 1:
                    v = b"\x00" + v
                mapping[(start_i + offset).to_bytes(nbytes, "big")] = v.decode("utf-16-be", errors="replace")

    return mapping, code_lens


def _pdf_decode_raw_token(tok: bytes) -> bytes:
    """Dekóduje surové bajty z PDF literálu `(...)` nebo hex řetězce `<...>`."""
    if tok.startswith(b"(") and tok.endswith(b")"):
        inner = tok[1:-1]
        out = bytearray()
        idx = 0
        length = len(inner)
        while idx < length:
            ch = inner[idx]
            if ch == 0x5C and idx + 1 < length:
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
        return bytes(out)
    if tok.startswith(b"<") and tok.endswith(b">"):
        hex_clean = re.sub(rb"\s+", b"", tok[1:-1])
        if len(hex_clean) % 2 == 1:
            hex_clean += b"0"
        try:
            return bytes.fromhex(hex_clean.decode("ascii"))
        except ValueError:
            return b""
    return b""


def _pdf_decode_bytes_with_cmap(raw: bytes, cmap: dict[bytes, str] | None, code_lens: set[int]) -> str:
    """Převede bajty PDF řetězce přes `/ToUnicode` CMap (nebo UTF-16BE / UTF-8 / CP1250 fallback)."""
    if not raw:
        return ""
    if cmap:
        lens_desc = sorted(code_lens, reverse=True) or [2, 1]
        out: list[str] = []
        idx = 0
        length = len(raw)
        while idx < length:
            matched = False
            for step in lens_desc:
                if idx + step <= length:
                    chunk = raw[idx : idx + step]
                    if chunk in cmap:
                        out.append(cmap[chunk])
                        idx += step
                        matched = True
                        break
            if not matched:
                out.append(raw[idx : idx + 1].decode("cp1250", errors="ignore"))
                idx += 1
        return "".join(out)
    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be", errors="replace")
    if raw.startswith(b"\xff\xfe"):
        return raw[2:].decode("utf-16-le", errors="replace")
    if len(raw) >= 4 and len(raw) % 2 == 0 and raw[0] == 0 and raw[2] == 0:
        return raw.decode("utf-16-be", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1250", errors="replace")


def extract_pdf_ocr_document(pdf_bytes: bytes) -> dict[str, Any]:
    """Extrahuje text i souřadnice (`pages`/`blocks`) z reálného českého PDF čistě přes stdlib včetně ToUnicode CMap."""
    if not pdf_bytes or not pdf_bytes.lstrip().startswith(b"%PDF"):
        raise ValueError("Soubor nemá platnou PDF hlavičku (%PDF).")

    objs: dict[int, bytes] = {int(m.group(1)): m.group(2) for m in _PDF_OBJ_RE.finditer(pdf_bytes)}
    font_cmaps: dict[int, tuple[dict[bytes, str], set[int]]] = {}
    for oid, body in objs.items():
        m_tu = re.search(rb"/ToUnicode\s+(\d+)\s+0\s+R", body)
        if m_tu:
            tu_body = objs.get(int(m_tu.group(1)))
            if tu_body is not None:
                tu_stream = _pdf_decompress_stream(tu_body)
                if tu_stream:
                    font_cmaps[oid] = _pdf_parse_tounicode_cmap(tu_stream)

    global_fmap: dict[str, tuple[dict[bytes, str], set[int]]] = {}
    for body in objs.values():
        for fm in re.finditer(rb"/Font\s*<<(.*?)>>", body, re.DOTALL):
            for nm in re.finditer(rb"/([A-Za-z0-9_.+-]+)\s+(\d+)\s+0\s+R", fm.group(1)):
                foid = int(nm.group(2))
                if foid in font_cmaps:
                    global_fmap[nm.group(1).decode("latin1")] = font_cmaps[foid]

    page_oids = [
        oid
        for oid, body in sorted(objs.items())
        if re.search(rb"/Type\s*/Page\b", body) and not re.search(rb"/Type\s*/Pages\b", body)
    ]

    pages_out: list[dict[str, Any]] = []
    raw_text_lines: list[str] = []

    for p_idx, poid in enumerate(page_oids, 1):
        pbody = objs[poid]
        page_w, page_h = 595.0, 842.0
        m_mb = re.search(
            rb"/MediaBox\s*\[\s*([+-]?[\d.]+)\s+([+-]?[\d.]+)\s+([+-]?[\d.]+)\s+([+-]?[\d.]+)\s*\]",
            pbody,
        )
        if m_mb:
            try:
                page_w = max(100.0, float(m_mb.group(3)) - float(m_mb.group(1)))
                page_h = max(100.0, float(m_mb.group(4)) - float(m_mb.group(2)))
            except ValueError:
                pass

        local_fmap = dict(global_fmap)
        res_bodies = [pbody]
        m_res = re.search(rb"/Resources\s+(\d+)\s+0\s+R", pbody)
        if m_res and int(m_res.group(1)) in objs:
            res_bodies.append(objs[int(m_res.group(1))])
        for rbody in res_bodies:
            m_fref = re.search(rb"/Font\s+(\d+)\s+0\s+R", rbody)
            if m_fref and int(m_fref.group(1)) in objs:
                for nm in re.finditer(rb"/([A-Za-z0-9_.+-]+)\s+(\d+)\s+0\s+R", objs[int(m_fref.group(1))]):
                    foid = int(nm.group(2))
                    if foid in font_cmaps:
                        local_fmap[nm.group(1).decode("latin1")] = font_cmaps[foid]
            for fm in re.finditer(rb"/Font\s*<<(.*?)>>", rbody, re.DOTALL):
                for nm in re.finditer(rb"/([A-Za-z0-9_.+-]+)\s+(\d+)\s+0\s+R", fm.group(1)):
                    foid = int(nm.group(2))
                    if foid in font_cmaps:
                        local_fmap[nm.group(1).decode("latin1")] = font_cmaps[foid]

        c_oids: list[int] = []
        m_carr = re.search(rb"/Contents\s*\[(.*?)\]", pbody, re.DOTALL)
        m_cone = re.search(rb"/Contents\s+(\d+)\s+0\s+R", pbody)
        if m_carr:
            c_oids = [int(x) for x in re.findall(rb"(\d+)\s+0\s+R", m_carr.group(1))]
        elif m_cone:
            c_oids = [int(m_cone.group(1))]
        strm = b"\n".join(_pdf_decompress_stream(objs[c]) or b"" for c in c_oids if c in objs)
        if not strm:
            continue

        # Extrakce textových běhů se skutečnými souřadnicemi na stránce přes CTM stack + Tm/Td.
        ctm: tuple[float, ...] = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
        ctm_stack: list[tuple[float, ...]] = []
        tm: tuple[float, ...] = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
        tlm: tuple[float, ...] = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
        leading = 14.0
        font_size = 10.0
        cur_cmap: dict[bytes, str] | None = None
        cur_lens: set[int] = set()
        operands: list[bytes] = []

        # Akumulátor pro aktuální řádek uvnitř BT..ET (zachová mezery jako <0007> v jednom slovním/větovém běhu).
        runs: list[tuple[float, float, float, str]] = []  # (y_top, x_left, eff_fs, text)
        run_parts: list[str] = []
        run_x: float | None = None
        run_y: float | None = None
        run_fs: float = 10.0

        def _flush_run() -> None:
            nonlocal run_x, run_y
            if run_parts and run_x is not None and run_y is not None:
                joined = "".join(run_parts).replace("\u00a0", " ").replace("\t", " ")
                if joined.strip():
                    runs.append((run_y, run_x, run_fs, joined))
            run_parts.clear()
            run_x = None
            run_y = None

        def _current_page_pos() -> tuple[float, float, float]:
            full = _pdf_mat_mul(ctm, tm)
            px = full[4]
            py_pdf = full[5]
            py_top = page_h - py_pdf
            scale = max(0.25, abs(full[0]) or abs(full[3]) or 1.0)
            return px, py_top, max(6.0, font_size * scale)

        def _append_text(decoded: str) -> None:
            nonlocal run_x, run_y, run_fs
            if not decoded:
                return
            px, py_top, eff_fs = _current_page_pos()
            if run_y is None or abs(py_top - run_y) > 2.8:
                _flush_run()
                run_x = px
                run_y = py_top
                run_fs = eff_fs
            run_parts.append(decoded)

        for m_tok in _PDF_CONTENT_TOK_RE.finditer(strm):
            tok = m_tok.group(1)
            if tok == b"q":
                ctm_stack.append(ctm)
                operands.clear()
            elif tok == b"Q":
                if ctm_stack:
                    ctm = ctm_stack.pop()
                operands.clear()
            elif tok == b"cm":
                if len(operands) >= 6:
                    try:
                        vals = tuple(float(operands[-6 + k]) for k in range(6))
                        ctm = _pdf_mat_mul(ctm, vals)
                    except ValueError:
                        pass
                operands.clear()
            elif tok == b"BT":
                _flush_run()
                tm = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
                tlm = tm
                operands.clear()
            elif tok == b"ET":
                _flush_run()
                operands.clear()
            elif tok == b"Tf":
                if len(operands) >= 2 and operands[-2].startswith(b"/"):
                    fname = operands[-2][1:].decode("latin1")
                    cur_cmap, cur_lens = local_fmap.get(fname, (None, set()))
                    try:
                        font_size = max(1.0, abs(float(operands[-1])))
                    except ValueError:
                        pass
                operands.clear()
            elif tok == b"TL":
                if operands:
                    try:
                        leading = float(operands[-1])
                    except ValueError:
                        pass
                operands.clear()
            elif tok == b"Tm":
                if len(operands) >= 6:
                    try:
                        tm = tuple(float(operands[-6 + k]) for k in range(6))
                        tlm = tm
                    except ValueError:
                        pass
                operands.clear()
            elif tok in (b"Td", b"TD"):
                if len(operands) >= 2:
                    try:
                        dx = float(operands[-2])
                        dy = float(operands[-1])
                        if tok == b"TD":
                            leading = -dy
                        tlm = _pdf_mat_mul(tlm, (1.0, 0.0, 0.0, 1.0, dx, dy))
                        tm = tlm
                        # Velký horizontální skok (> 25 pt v aktuální souřadné soustavě) oddělí bloky/sloupce.
                        if abs(dy) > 0.5:
                            _flush_run()
                        elif dx > max(font_size * 2.2, 24.0):
                            _flush_run()
                    except ValueError:
                        pass
                operands.clear()
            elif tok == b"T*":
                _flush_run()
                tlm = _pdf_mat_mul(tlm, (1.0, 0.0, 0.0, 1.0, 0.0, -leading))
                tm = tlm
                operands.clear()
            elif tok == b"Tj":
                if operands:
                    raw_b = _pdf_decode_raw_token(operands[-1])
                    _append_text(_pdf_decode_bytes_with_cmap(raw_b, cur_cmap, cur_lens))
                operands.clear()
            elif tok == b"TJ":
                if operands and operands[-1].startswith(b"["):
                    parts: list[str] = []
                    for sub in _PDF_ARRAY_ITEM_RE.finditer(operands[-1][1:-1]):
                        st = sub.group(0)
                        if st.startswith((b"(", b"<")):
                            parts.append(_pdf_decode_bytes_with_cmap(_pdf_decode_raw_token(st), cur_cmap, cur_lens))
                        else:
                            try:
                                if float(st) < -180.0:
                                    parts.append(" ")
                            except ValueError:
                                pass
                    _append_text("".join(parts))
                operands.clear()
            elif tok in (b"'", b'"'):
                _flush_run()
                tlm = _pdf_mat_mul(tlm, (1.0, 0.0, 0.0, 1.0, 0.0, -leading))
                tm = tlm
                if operands:
                    raw_b = _pdf_decode_raw_token(operands[-1])
                    _append_text(_pdf_decode_bytes_with_cmap(raw_b, cur_cmap, cur_lens))
                operands.clear()
            else:
                operands.append(tok)

        _flush_run()

        # Seskupíme textové běhy do řádků podle svislé pozice y_top (tolerance 3.5 pt).
        grouped_rows: list[list[Any]] = []
        for y_top, x_left, eff_fs, txt in sorted(runs, key=lambda t: (t[0], t[1])):
            placed = False
            for row_bucket in grouped_rows:
                if abs(row_bucket[0] - y_top) <= 3.5:
                    row_bucket[1].append((x_left, eff_fs, txt))
                    placed = True
                    break
            if not placed:
                grouped_rows.append([y_top, [(x_left, eff_fs, txt)]])

        page_blocks: list[dict[str, Any]] = []
        scale_x = 595.0 / page_w
        scale_y = 842.0 / page_h

        for y_top, segs in grouped_rows:
            segs.sort(key=lambda t: t[0])
            # Sloučíme bezprostředně navazující segmenty a určíme vizuální buňky.
            cells: list[tuple[float, float, str]] = []  # (x_start_norm, eff_fs, text)
            for x_left, eff_fs, txt in segs:
                x_norm = max(0.0, min(585.0, x_left * scale_x))
                clean_seg = txt.strip()
                if not clean_seg:
                    continue
                if cells:
                    prev_x, prev_fs, prev_txt = cells[-1]
                    est_end = prev_x + max(len(prev_txt) * prev_fs * 0.48, prev_fs * 0.5)
                    if x_norm - est_end < 10.0:
                        joiner = "" if (txt.startswith(" ") or prev_txt.endswith(" ")) else " "
                        cells[-1] = (prev_x, prev_fs, (prev_txt + joiner + clean_seg).strip())
                        continue
                cells.append((x_norm, eff_fs, clean_seg))

            if not cells:
                continue

            y_norm = max(0.0, min(830.0, y_top * scale_y))
            left_cells = [c for c in cells if c[0] < _TWO_COL_SPLIT_X]
            right_cells = [c for c in cells if c[0] >= _TWO_COL_SPLIT_X]
            full_line_preview = " | ".join(c[2] for c in cells)
            is_table_or_total_row = (
                len(cells) >= 4
                or "%" in full_line_preview
                or bool(re.search(r"(?i)^(?:součet|celkem|cena\s+celkem|uhrazeno|zaokrouhlení|základ\s+daně|sazba\s+dph|daňový\s+přehled|položky)", full_line_preview))
            )

            # Dvousloupcová hlavička (Dodavatel vlevo, Odběratel vpravo): rozdělíme na dva nezávislé bloky.
            if left_cells and right_cells and not is_table_or_total_row and (right_cells[0][0] - left_cells[-1][0]) > 40.0:
                l_txt = " ".join(c[2] for c in left_cells)
                r_txt = " ".join(c[2] for c in right_cells)
                l_x = left_cells[0][0]
                r_x = right_cells[0][0]
                page_blocks.append({"page": p_idx, "x": round(l_x, 2), "y": round(y_norm, 2), "w": round(min(260.0, max(40.0, len(l_txt) * 5.8)), 2), "h": 14.0, "text": l_txt})
                page_blocks.append({"page": p_idx, "x": round(r_x, 2), "y": round(y_norm, 2), "w": round(min(280.0, max(40.0, len(r_txt) * 5.8)), 2), "h": 14.0, "text": r_txt})
                raw_text_lines.append(f"{l_txt} | {r_txt}")
            else:
                row_txt = " | ".join(c[2] for c in cells) if len(cells) >= 3 else " ".join(c[2] for c in cells)
                x0 = cells[0][0]
                page_blocks.append({"page": p_idx, "x": round(x0, 2), "y": round(y_norm, 2), "w": round(min(540.0, max(50.0, len(row_txt) * 5.8)), 2), "h": 14.0, "text": row_txt})
                raw_text_lines.append(row_txt)

        if page_blocks:
            pages_out.append({"page_number": p_idx, "blocks": page_blocks})

    return {
        "pages": pages_out,
        "raw_text": "\n".join(raw_text_lines).strip(),
    }


def extract_pdf_text_stdlib(pdf_bytes: bytes) -> str:
    """Extrahuje čitelný UTF-8 text z PDF čistě přes stdlib včetně `/ToUnicode` CMap."""
    doc = extract_pdf_ocr_document(pdf_bytes)
    return str(doc.get("raw_text") or "")


def _to_ocr_lines(ocr_input: str | Mapping[str, Any]) -> list[OcrLine]:
    """Normalizuje vstup (surový text nebo bloky/stránky s bbox) na seznam `OcrLine`."""
    lines: list[OcrLine] = []
    if isinstance(ocr_input, str):
        for idx, raw_line in enumerate(ocr_input.replace("\r\n", "\n").splitlines()):
            clean = raw_line.replace("\u00a0", " ").rstrip()
            if not clean.strip():
                continue
            y = 48.0 + idx * 18.0
            w = min(520.0, max(60.0, len(clean) * 6.2))
            lines.append(OcrLine(page=1, x=40.0, y=y, w=w, h=14.0, text=clean))
        return lines

    if not isinstance(ocr_input, Mapping):
        raise TypeError("Vstup pro extract_invoice_fields musí být str nebo Mapping.")

    if "pages" in ocr_input and isinstance(ocr_input["pages"], Sequence):
        for p_idx, page_obj in enumerate(ocr_input["pages"], 1):
            if not isinstance(page_obj, Mapping):
                continue
            page_no = int(page_obj.get("page_number") or page_obj.get("page") or p_idx)
            items = page_obj.get("blocks") or page_obj.get("lines") or []
            for b_idx, blk in enumerate(items):
                if not isinstance(blk, Mapping):
                    continue
                txt = str(blk.get("text") or "").replace("\u00a0", " ").rstrip()
                if not txt.strip():
                    continue
                lines.append(
                    OcrLine(
                        page=page_no,
                        x=float(blk.get("x", 40.0)),
                        y=float(blk.get("y", 48.0 + b_idx * 18.0)),
                        w=float(blk.get("w", max(60.0, len(txt) * 6.2))),
                        h=float(blk.get("h", 14.0)),
                        text=txt,
                    )
                )
        return lines

    if "blocks" in ocr_input and isinstance(ocr_input["blocks"], Sequence):
        for b_idx, blk in enumerate(ocr_input["blocks"]):
            if not isinstance(blk, Mapping):
                continue
            txt = str(blk.get("text") or "").replace("\u00a0", " ").rstrip()
            if not txt.strip():
                continue
            lines.append(
                OcrLine(
                    page=int(blk.get("page", 1)),
                    x=float(blk.get("x", 40.0)),
                    y=float(blk.get("y", 48.0 + b_idx * 18.0)),
                    w=float(blk.get("w", max(60.0, len(txt) * 6.2))),
                    h=float(blk.get("h", 14.0)),
                    text=txt,
                )
            )
        return lines

    if "raw_text" in ocr_input:
        return _to_ocr_lines(str(ocr_input["raw_text"]))

    raise ValueError("Neznámý formát OCR vstupu (očekáváno 'pages', 'blocks' nebo 'raw_text').")


def _detect_party_tags(lines: list[OcrLine]) -> list[str]:
    """Určí příslušnost každého řádku ke straně (`dodavatel` / `odberatel` / `neutral`)."""
    has_two_columns = any(line.x >= _TWO_COL_SPLIT_X for line in lines) and any(
        line.x < _TWO_COL_SPLIT_X - 40.0 for line in lines
    )
    tags: list[str] = ["neutral"] * len(lines)
    col_section: dict[str, str] = {"left": "neutral", "right": "neutral"}
    seq_section = "neutral"

    ordered_indices = sorted(range(len(lines)), key=lambda i: (lines[i].page, round(lines[i].y / _Y_BUCKET_TOLERANCE), lines[i].x))
    for idx in ordered_indices:
        line = lines[idx]
        low = line.text.lower().strip()
        col_key = "right" if line.x >= _TWO_COL_SPLIT_X else "left"

        if re.match(r"^(?:dodavatel|prodávající)\b", low):
            if has_two_columns:
                col_section[col_key] = "dodavatel"
            else:
                seq_section = "dodavatel"
            tags[idx] = "dodavatel"
            continue
        if re.match(r"^(?:odběratel|odberatel|kupující|příjemce)\b", low):
            if has_two_columns:
                col_section[col_key] = "odberatel"
            else:
                seq_section = "odberatel"
            tags[idx] = "odberatel"
            continue
        if re.match(
            r"^(?:položk|faktura|daňový doklad|platební údaje|bankovní spojení|údaje pro platbu|"
            r"rekapi|součet|celkem|adresa vyzvednutí|dodací adresa|místo dodání|detaily faktury|"
            r"konečný příjemce|za toto zúčtovací|označení dodávky|kód\s*\|)",
            low,
        ):
            if has_two_columns:
                col_section[col_key] = "neutral"
            else:
                seq_section = "neutral"
            tags[idx] = "neutral"
            continue

        if "dodavatel" in low and ("ičo" in low or "dič" in low or "účet" in low or "ucet" in low):
            tags[idx] = "dodavatel"
        elif ("odběratel" in low or "odberatel" in low) and ("ičo" in low or "ič:" in low or "dič" in low or "psč" in low or "psc" in low):
            tags[idx] = "odberatel"
        elif has_two_columns:
            tags[idx] = col_section[col_key]
        else:
            tags[idx] = seq_section
    return tags


def _parse_real_czech_line_item(line: OcrLine) -> dict[str, Any] | None:
    """Vyparsuje řádek položky z reálných českých PDF faktur (UOL, IKEA, Pohoda/Simply Office, AES)."""
    text = line.text.replace("\u00a0", " ").strip()
    if "|" not in text:
        return None
    raw_parts = [p.strip() for p in text.split("|") if p.strip()]
    parts: list[str] = []
    for rp in raw_parts:
        m_merged_vat = re.match(r"^(.*\d)\s+(\d{1,2}(?:[.,]\d+)?\s*%)$", rp)
        if m_merged_vat:
            parts.append(m_merged_vat.group(1).strip())
            parts.append(m_merged_vat.group(2).strip())
        else:
            parts.append(rp)
    if len(parts) < 5:
        return None

    # Najdeme sloupec se sazbou DPH (např. '21 %', '12%', '0 %').
    vat_idx = -1
    for i in range(1, len(parts)):
        if re.fullmatch(r"\d{1,2}(?:[.,]\d+)?\s*%", parts[i]):
            vat_idx = i
            break
    if vat_idx < 2:
        return None

    try:
        vat_rate = parse_czech_quantity(parts[vat_idx].replace("%", "").strip())
        right_parts = parts[vat_idx + 1 :]
        left_parts = parts[:vat_idx]
        if not right_parts:
            return None

        # Pravá strana za DPH %: buď [gross] (UOL, IKEA) nebo [vat, gross] (Pohoda, AES)
        if len(right_parts) >= 2:
            vat_amount = parse_czech_decimal(right_parts[0])
            gross_amount = parse_czech_decimal(right_parts[1])
        else:
            gross_amount = parse_czech_decimal(right_parts[0])
            vat_amount = None

        # Levá strana před DPH %: poslední číselná hodnota je celkem_bez_dph
        net_amount = parse_czech_decimal(left_parts[-1])
        if vat_amount is None:
            vat_amount = (gross_amount - net_amount).quantize(CENT_QUANT, rounding=ROUND_HALF_UP)

        # Najdeme množství + název v levých sloupcích
        # Varianty:
        # 1) UOL: [kod, nazev, "1,000 j", unit_price, net]
        # 2) Pohoda: [nazev, "1", "ks", unit_price, net] nebo [nazev, "1 ks", unit_price, net]
        # 3) IKEA: ["505.994.02 KÄRRNOCKA ... 3", unit_price, (discount?,) net]
        # 4) AES: [nazev, "1", "2 000 Kč", "2 000 Kč"]
        qty = Decimal("1")
        unit = "ks"
        unit_price = net_amount
        name = left_parts[0]

        if len(left_parts) >= 5:
            # Varianta IKEA se slevou: [nazev, qty, orig_price, discount (-...), net]
            if len(left_parts) == 5 and left_parts[3].startswith("-"):
                m_q1_disc = re.fullmatch(r"([\d\s.,]+)\s*([A-Za-záčďéěíňóřšťúůýžÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ]+)?", left_parts[1])
                if m_q1_disc:
                    name = left_parts[0]
                    qty = parse_czech_quantity(m_q1_disc.group(1))
                    unit = (m_q1_disc.group(2) or "ks").strip()
                    unit_price = (net_amount / qty).quantize(CENT_QUANT, rounding=ROUND_HALF_UP) if qty else net_amount
                else:
                    return None
            else:
                # UOL: [kod, nazev, qty_unit, unit_price, net] nebo Pohoda: [nazev, qty, unit, unit_price, net]
                m_q2 = re.fullmatch(r"([\d\s.,]+)\s*([A-Za-záčďéěíňóřšťúůýžÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ]+)?", left_parts[2])
                m_q1 = re.fullmatch(r"([\d\s.,]+)", left_parts[1])
                if m_q1 and re.fullmatch(r"[A-Za-záčďéěíňóřšťúůýžÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ]{1,8}", left_parts[2]):
                    name = left_parts[0]
                    qty = parse_czech_quantity(m_q1.group(1))
                    unit = left_parts[2]
                    unit_price = parse_czech_decimal(left_parts[3])
                elif m_q2:
                    name = left_parts[1]
                    qty = parse_czech_quantity(m_q2.group(1))
                    unit = (m_q2.group(2) or "ks").strip()
                    unit_price = parse_czech_decimal(left_parts[3])
                else:
                    return None
        elif len(left_parts) == 4:
            # [nazev, qty_unit, unit_price, net] nebo IKEA se slevou [kod nazev, qty, orig_price, discount, net] (to má 5)
            m_q1 = re.fullmatch(r"([\d\s.,]+)\s*([A-Za-záčďéěíňóřšťúůýžÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ]+)?", left_parts[1])
            if m_q1:
                name = left_parts[0]
                qty = parse_czech_quantity(m_q1.group(1))
                unit = (m_q1.group(2) or "ks").strip()
                unit_price = parse_czech_decimal(left_parts[2])
            else:
                # IKEA se slevou: ["000.008.54 Výdejní místo ... 1", "98,35", "-57,85", "40,50"]
                m_tail = re.match(r"^(.*?)\s+(\d{1,5}(?:[.,]\d{1,3})?)$", left_parts[0])
                if m_tail:
                    name = m_tail.group(1).strip()
                    qty = parse_czech_quantity(m_tail.group(2))
                else:
                    name = left_parts[0]
                unit_price = (net_amount / qty).quantize(CENT_QUANT, rounding=ROUND_HALF_UP) if qty else net_amount
        elif len(left_parts) == 3:
            # IKEA bez slevy: ["505.994.02 KÄRRNOCKA ... 3", "329,75", "989,25"]
            m_tail = re.match(r"^(.*?)\s+(\d{1,5}(?:[.,]\d{1,3})?)$", left_parts[0])
            if m_tail:
                name = m_tail.group(1).strip()
                qty = parse_czech_quantity(m_tail.group(2))
                unit_price = parse_czech_decimal(left_parts[1])
            else:
                m_q1 = re.fullmatch(r"([\d\s.,]+)\s*([A-Za-záčďéěíňóřšťúůýžÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ]+)?", left_parts[1])
                if not m_q1:
                    return None
                name = left_parts[0]
                qty = parse_czech_quantity(m_q1.group(1))
                unit = (m_q1.group(2) or "ks").strip()
                unit_price = (net_amount / qty).quantize(CENT_QUANT, rounding=ROUND_HALF_UP) if qty else net_amount
        else:
            return None

        # Pokud existuje sleva na řádku, efektivní jednotková cena po slevě je net / qty
        if qty and abs((qty * unit_price).quantize(CENT_QUANT, rounding=ROUND_HALF_UP) - net_amount) > CENT_QUANT:
            if any(p.startswith("-") for p in left_parts[1:-1]):
                unit_price = (net_amount / qty).quantize(CENT_QUANT, rounding=ROUND_HALF_UP)

        if not name or re.match(r"(?i)^(?:součet|celkem|rekapitulace|základ\s+daně|sazba\s+dph)\b", name):
            return None

        return {
            "nazev": name,
            "mnozstvi": qty,
            "jednotka": unit,
            "cena_za_jednotku": unit_price,
            "sazba_dph": vat_rate,
            "celkem_bez_dph": net_amount,
            "dph": vat_amount,
            "celkem_s_dph": gross_amount,
            "source_bbox": _make_bbox(line.page, line.x, line.y, line.w, line.h),
        }
    except (ValueError, InvalidOperation):
        return None


def _parse_invoice_line_item(line: OcrLine) -> dict[str, Any] | None:
    """Pokusí se vyparsovat řádek faktury (`polozky`) ze znakově oddělené nebo mezerové tabulky."""
    text = line.text.strip()
    if "|" in text:
        parts = [p.strip() for p in text.split("|") if p.strip()]
        if len(parts) >= 6 and re.fullmatch(r"\d{1,2}(?:[.,]\d+)?\s*%?", parts[3]):
            try:
                name = parts[0]
                qty_unit = parts[1]
                qty_match = re.match(r"^([\d\s.,]+)\s*([A-Za-záčďéěíňóřšťúůýžÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ]+)?$", qty_unit)
                if not qty_match:
                    return _parse_real_czech_line_item(line)
                qty = parse_czech_quantity(qty_match.group(1))
                unit = (qty_match.group(2) or "ks").strip()
                unit_price = parse_czech_decimal(parts[2])
                vat_rate = parse_czech_quantity(parts[3].replace("%", ""))
                net_amount = parse_czech_decimal(parts[4])
                if len(parts) >= 7:
                    vat_amount = parse_czech_decimal(parts[5])
                    gross_amount = parse_czech_decimal(parts[6])
                else:
                    gross_amount = parse_czech_decimal(parts[5])
                    vat_amount = (gross_amount - net_amount).quantize(CENT_QUANT, rounding=ROUND_HALF_UP)
                return {
                    "nazev": name,
                    "mnozstvi": qty,
                    "jednotka": unit,
                    "cena_za_jednotku": unit_price,
                    "sazba_dph": vat_rate,
                    "celkem_bez_dph": net_amount,
                    "dph": vat_amount,
                    "celkem_s_dph": gross_amount,
                    "source_bbox": _make_bbox(line.page, line.x, line.y, line.w, line.h),
                }
            except ValueError:
                return _parse_real_czech_line_item(line)
        return _parse_real_czech_line_item(line)

    # Alternativní tabulární řádek bez svislítek, např.:
    # "Kabel CYKY-J 3x2,5 | ..." nebo "Kabel CYKY-J 3x2,5   100 m   24,50   21 %   2 450,00   514,50   2 964,50"
    cols = [c.strip() for c in re.split(r"\s{2,}|\t+", text) if c.strip()]
    if len(cols) >= 6:
        try:
            name = cols[0]
            qty_match = re.match(r"^([\d\s.,]+)\s*([A-Za-záčďéěíňóřšťúůýžÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ]+)?$", cols[1])
            if not qty_match:
                return None
            qty = parse_czech_quantity(qty_match.group(1))
            unit = (qty_match.group(2) or "ks").strip()
            unit_price = parse_czech_decimal(cols[2])
            vat_rate = parse_czech_quantity(cols[3].replace("%", ""))
            net_amount = parse_czech_decimal(cols[4])
            if len(cols) >= 7:
                vat_amount = parse_czech_decimal(cols[5])
                gross_amount = parse_czech_decimal(cols[6])
            else:
                gross_amount = parse_czech_decimal(cols[5])
                vat_amount = (gross_amount - net_amount).quantize(CENT_QUANT, rounding=ROUND_HALF_UP)
            return {
                "nazev": name,
                "mnozstvi": qty,
                "jednotka": unit,
                "cena_za_jednotku": unit_price,
                "sazba_dph": vat_rate,
                "celkem_bez_dph": net_amount,
                "dph": vat_amount,
                "celkem_s_dph": gross_amount,
                "source_bbox": _make_bbox(line.page, line.x, line.y, line.w, line.h),
            }
        except ValueError:
            return None
    return None


def _extract_amount_currency_pairs(
    line: OcrLine,
    after_index: int = 0,
    *,
    default_currency: str | None = None,
) -> list[tuple[Decimal, str | None, dict[str, Any]]]:
    """Vyčte všechny `(částka, měna, bbox)` páry na řádku za daným offsetem (ignoruje procenta DPH)."""
    segment = line.text[after_index:]
    raw_matches = list(_AMOUNT_TOKEN_RE.finditer(segment))
    if not raw_matches:
        return []
    # Ignorujeme procentní sazby (např. "21 %")
    matches = [
        m for m in raw_matches
        if not re.match(r"^\s*%", segment[m.end() :])
    ]
    if not matches:
        return []

    pairs: list[tuple[Decimal, str | None, dict[str, Any]]] = []
    for idx_m, m in enumerate(matches):
        next_start = matches[idx_m + 1].start() if idx_m + 1 < len(matches) else len(segment)
        tail = segment[m.end() : next_start]
        curr_m = _CURRENCY_RE.search(tail)
        curr = _normalize_currency(curr_m.group(1)) if curr_m else None
        if curr is None and len(matches) == 1:
            any_curr = _CURRENCY_RE.search(segment)
            if any_curr:
                curr = _normalize_currency(any_curr.group(1))
        if curr is None:
            curr = default_currency
        try:
            val = parse_czech_decimal(m.group(1))
        except ValueError:
            continue
        bbox = _sub_bbox(line, after_index + m.start(1), after_index + m.end(1))
        pairs.append((val, curr, bbox))

    if not pairs:
        return []
    # Pokud řádek obsahuje různé měny (např. "1 000,00 EUR (25 000,00 Kč)"), vrátíme všechny měnové páry;
    # jinak ponecháme poslední/koncovou částku stejně jako dříve.
    explicit_currs = {c for _, c, _ in pairs if c is not None}
    if len(explicit_currs) >= 2:
        return pairs
    return [pairs[-1]]


def _extract_fx_rate_from_line(txt: str) -> tuple[Decimal, str | None] | None:
    """Vyčte směnný kurz CZK/cizí měna (např. `Kurz ČNB: 25,00 CZK/EUR` nebo `1 EUR = 25,00 Kč`)."""
    m = _FX_RATE_RE.search(txt)
    if not m:
        return None
    raw_rate = m.group(3)
    ccy_raw = m.group(1) or m.group(2) or m.group(5)
    try:
        rate = Decimal(raw_rate.replace(",", "."))
    except InvalidOperation:
        return None
    if rate <= 0:
        return None
    norm_ccy = _normalize_currency(ccy_raw) if ccy_raw else None
    return rate, norm_ccy


def _extract_first_amount_on_line(line: OcrLine, after_index: int = 0) -> tuple[Decimal, str | None, dict[str, Any]] | None:
    """Vyčte poslední/relevantní částku a případnou měnu na řádku za daným offsetem."""
    pairs = _extract_amount_currency_pairs(line, after_index)
    if not pairs:
        return None
    return pairs[-1]


def _pick_currency_candidate(
    candidates: Sequence[tuple[Decimal, str | None, dict[str, Any], str]],
    target_curr: str | None,
    *,
    expected_val: Decimal | None = None,
) -> tuple[Decimal, str | None, dict[str, Any], str] | None:
    """Vybere součtovou částku konzistentní s `target_curr` (nikdy nesmíchá odlišnou explicitní měnu)."""
    if not candidates:
        return None
    prio = {"label": 0, "sum_items": 1, "vat_recap": 2}
    if target_curr:
        matching = [c for c in candidates if c[1] == target_curr]
        untagged = [c for c in candidates if c[1] is None]
        pool = matching if matching else untagged
    else:
        pool = list(candidates)
    if not pool:
        return None
    if expected_val is not None:
        exact = [c for c in pool if c[0] == expected_val]
        if exact:
            exact.sort(key=lambda c: prio.get(c[3], 9))
            return exact[0]
    pool.sort(key=lambda c: prio.get(c[3], 9))
    return pool[0]


def extract_invoice_fields(ocr_input: str | Mapping[str, Any]) -> dict[str, Any]:
    """Deterministicky vyčte hlavičku, řádky faktury a souřadnice `source_bbox` z OCR vstupu."""
    lines = _to_ocr_lines(ocr_input)
    tags = _detect_party_tags(lines)

    fields: dict[str, Any] = {}
    source_bbox: dict[str, dict[str, Any]] = {}
    polozky: list[dict[str, Any]] = []
    in_items_table = False
    in_vat_recap = False
    table_header_currency: str | None = None
    vat_recap_currency: str | None = None
    explicit_header_currency: str | None = None
    explicit_header_currency_bbox: dict[str, Any] | None = None
    fx_rate_czk: Decimal | None = None
    detected_currencies: list[str] = []
    net_candidates: list[tuple[Decimal, str | None, dict[str, Any], str]] = []
    vat_candidates: list[tuple[Decimal, str | None, dict[str, Any], str]] = []
    gross_candidates: list[tuple[Decimal, str | None, dict[str, Any], str]] = []
    full_joined = "\n".join(ln.text for ln in lines)
    is_proforma = bool(_PROFORMA_RE.search(full_joined))
    uhrazeno_predem = bool(_PREPAID_RE.search(full_joined))
    cena_celkem_prepaid: tuple[Decimal, str | None, dict[str, Any]] | None = None
    order_number_fallback: tuple[str, dict[str, Any]] | None = None
    split_acct_num: tuple[str, dict[str, Any]] | None = None
    split_bank_code: str | None = None

    def set_field(name: str, value: Any, bbox: dict[str, Any], *, overwrite: bool = False) -> None:
        if name not in fields or overwrite:
            fields[name] = value
            source_bbox[name] = bbox

    for idx, line in enumerate(lines):
        txt = line.text
        low = txt.lower()
        party = tags[idx]
        next_line = lines[idx + 1] if idx + 1 < len(lines) else None

        # Směnný kurz (např. "Kurz: 25,00 CZK/EUR" nebo "Kurz ČNB: 25,00")
        if fx_rate_czk is None:
            parsed_fx = _extract_fx_rate_from_line(txt)
            if parsed_fx is not None:
                fx_rate_czk = parsed_fx[0]

        # Detekce začátku a konce tabulky položek.
        if (
            re.search(r"\b(?:položk[a-záčďéěíňóřšťúůýž]*|název\s+položky|název\s+výrobku|popis\s+plnění|označení\s+dodávky|název)\b", low)
            and re.search(r"\b(?:množství|cena|dph|celkem|základ|ks)\b", low)
        ):
            in_items_table = True
            in_vat_recap = False
            th_curr = _CURRENCY_RE.search(txt)
            table_header_currency = _normalize_currency(th_curr.group(1)) if th_curr else None
            continue

        if re.search(r"\brekapitulace\s+dph\b", low):
            recap_hdr_curr = _CURRENCY_RE.search(txt)
            if recap_hdr_curr:
                vat_recap_currency = _normalize_currency(recap_hdr_curr.group(1))

        if re.search(r"\bsazba\s+dph\b", low) and re.search(r"\bzáklad\s+daně\b", low):
            in_vat_recap = True
            in_items_table = False
            rc_curr = _CURRENCY_RE.search(txt)
            if rc_curr:
                vat_recap_currency = _normalize_currency(rc_curr.group(1))
            if not re.search(r"celkem\s+k\s+úhradě", low):
                continue

        if in_items_table:
            if re.search(r"^(?:celkem|cena\s+celkem|součet\s+položek|zaokrouhlení|základ\s+daně|základ\s+dph|rekapitulace|k\s+úhradě|dph\s+celkem|sazba\s+dph)\b", low.strip()):
                in_items_table = False
            else:
                parsed_item = _parse_invoice_line_item(line)
                if parsed_item is not None:
                    item_idx = len(polozky)
                    curr_m = _CURRENCY_RE.search(txt)
                    item_curr = _normalize_currency(curr_m.group(1)) if curr_m else table_header_currency
                    if item_curr:
                        parsed_item["mena"] = item_curr
                        detected_currencies.append(item_curr)
                    polozky.append(parsed_item)
                    source_bbox[f"polozky[{item_idx}]"] = parsed_item["source_bbox"]
                    continue

        if in_vat_recap and "|" in txt:
            rparts = [p.strip() for p in txt.split("|") if p.strip()]
            if len(rparts) >= 3 and re.fullmatch(r"\d{1,2}(?:[.,]\d+)?\s*%", rparts[0]):
                try:
                    recap_net = parse_czech_decimal(rparts[1])
                    recap_vat = parse_czech_decimal(rparts[2])
                    row_bbox = _make_bbox(line.page, line.x, line.y, line.w, line.h)
                    curr_m = _CURRENCY_RE.search(txt)
                    row_curr = _normalize_currency(curr_m.group(1)) if curr_m else vat_recap_currency
                    if recap_net > Decimal("0.00") or recap_vat > Decimal("0.00"):
                        net_candidates.append((recap_net, row_curr, row_bbox, "vat_recap"))
                        vat_candidates.append((recap_vat, row_curr, row_bbox, "vat_recap"))
                        if len(rparts) >= 4:
                            try:
                                recap_gross = parse_czech_decimal(rparts[3])
                                gross_candidates.append((recap_gross, row_curr, row_bbox, "vat_recap"))
                            except ValueError:
                                pass
                        if row_curr:
                            detected_currencies.append(row_curr)
                    in_vat_recap = False
                except ValueError:
                    pass

        # Součet položek (Pohoda / Simply Office): "Součet položek | 4 072,38 | 855,20 | 4 927,58"
        if re.match(r"^\s*součet\s+položek\b", low) and "|" in txt:
            sparts = [p.strip() for p in txt.split("|") if p.strip()]
            if len(sparts) >= 4:
                try:
                    s_net = parse_czech_decimal(sparts[1])
                    s_vat = parse_czech_decimal(sparts[2])
                    s_bbox = _make_bbox(line.page, line.x, line.y, line.w, line.h)
                    curr_m = _CURRENCY_RE.search(txt)
                    s_curr = _normalize_currency(curr_m.group(1)) if curr_m else table_header_currency
                    net_candidates.append((s_net, s_curr, s_bbox, "sum_items"))
                    vat_candidates.append((s_vat, s_curr, s_bbox, "sum_items"))
                    if s_curr:
                        detected_currencies.append(s_curr)
                except ValueError:
                    pass

        # Zaokrouhlení (Pohoda / Simply Office)
        m_round = re.search(r"\bzaokrouhlení\b\s*:?\s*", txt, re.IGNORECASE)
        if m_round:
            parsed_r = _extract_first_amount_on_line(line, m_round.end())
            if parsed_r is not None:
                fields["zaokrouhleni"] = parsed_r[0]

        # Číslo faktury (řádná faktura, proforma, zálohová faktura, vyúčtování)
        m_inv = re.search(
            r"(?:číslo\s+faktury|číslo\s+dokladu|proforma\s+faktura\s*č\.?|zálohov[áa]\s+faktura\s*č\.?|"
            r"faktura\s*[-–]?\s*daňový\s+doklad(?:\s*č\.?)?|daňový\s+doklad\s*č\.?|faktura\s*č\.?|ev\.\s*č\.?)\s*[:#]?\s*([A-Z0-9][A-Z0-9/\-]{2,29})",
            txt,
            re.IGNORECASE,
        )
        if m_inv and m_inv.group(1).lower() not in {"daňový", "doklad", "faktura", "invoice"}:
            set_field("cislo_faktury", m_inv.group(1).strip(), _sub_bbox(line, m_inv.start(1), m_inv.end(1)))
        elif "číslo vyúčtování" in low and next_line is not None:
            m_o2_inv = re.search(r"\b(\d{8,14})\b", next_line.text)
            if m_o2_inv:
                set_field("cislo_faktury", m_o2_inv.group(1), _sub_bbox(next_line, m_o2_inv.start(1), m_o2_inv.end(1)))

        # Číslo objednávky (záložní VS pro předem uhrazené faktury bez VS)
        m_ord = re.search(r"číslo\s+objednávky\s*:?\s*(\d{5,16})", txt, re.IGNORECASE)
        if m_ord and order_number_fallback is None:
            order_number_fallback = (m_ord.group(1).strip(), _sub_bbox(line, m_ord.start(1), m_ord.end(1)))

        # Variabilní symbol (včetně případu na následujícím řádku)
        m_vs = re.search(
            r"(?:variabilní\s+symbol|var\.?\s*symbol|\bVS\b)\s*:?\s*(\d{4,14})",
            txt,
            re.IGNORECASE,
        )
        if m_vs:
            set_field("vs", m_vs.group(1).strip(), _sub_bbox(line, m_vs.start(1), m_vs.end(1)))
        elif re.search(r"(?:variabilní\s+symbol|var\.?\s*symbol)\s*:?\s*$", low) and next_line is not None:
            m_vs_next = re.match(r"^\s*(\d{4,14})\s*$", next_line.text)
            if m_vs_next:
                set_field("vs", m_vs_next.group(1).strip(), _sub_bbox(next_line, m_vs_next.start(1), m_vs_next.end(1)))

        # Datum vystavení, splatnosti, DUZP
        m_vyst = re.search(
            r"(?:datum\s+vystavení(?:\s+daňového\s+dokladu)?|vystaveno(?:\s+dne)?|\bvystavení\b)\s*:?\s*" + _DATE_RE.pattern,
            txt,
            re.IGNORECASE,
        )
        if m_vyst:
            set_field("datum_vystaveni", parse_czech_date(m_vyst.group(1)), _sub_bbox(line, m_vyst.start(1), m_vyst.end(1)))

        m_splat = re.search(r"(?:datum\s+splatnosti|splatnost(?:\s+do)?)\s*:?\s*" + _DATE_RE.pattern, txt, re.IGNORECASE)
        if m_splat:
            set_field("datum_splatnosti", parse_czech_date(m_splat.group(1)), _sub_bbox(line, m_splat.start(1), m_splat.end(1)))

        m_duzp = re.search(
            r"(?:datum\s+uskutečnění\s+zdanitelného\s+plnění|datum\s+zd\.\s*plnění|\bDUZP\b)\s*:?\s*" + _DATE_RE.pattern,
            txt,
            re.IGNORECASE,
        )
        if m_duzp:
            set_field("duzp", parse_czech_date(m_duzp.group(1)), _sub_bbox(line, m_duzp.start(1), m_duzp.end(1)))

        # Bankovní účet dodavatele (včetně děleného Číslo účtu + Kód banky nebo účtu na následujícím řádku)
        if party in {"dodavatel", "neutral"} and re.search(r"(?:\búč(?:et|tu)\b|\buc(?:et|tu)\b|\biban\b|bankovní)", low):
            m_acct = _CZ_BANK_RE.search(txt) or _IBAN_RE.search(txt)
            if m_acct:
                set_field(
                    "dodavatel_ucet",
                    normalize_bank_account(m_acct.group(1)),
                    _sub_bbox(line, m_acct.start(1), m_acct.end(1)),
                )
            else:
                m_split_acct = re.search(r"číslo\s+účtu\s*:?\s*\|?\s*((?:\d{1,6}-)?\d{4,10})\b", txt, re.IGNORECASE)
                m_split_bank = re.search(r"kód\s+banky\s*:?\s*\|?\s*(\d{4})\b", txt, re.IGNORECASE)
                if m_split_acct and m_split_bank:
                    combined_acct = f"{m_split_acct.group(1)}/{m_split_bank.group(1)}"
                    set_field(
                        "dodavatel_ucet",
                        normalize_bank_account(combined_acct),
                        _sub_bbox(line, m_split_acct.start(1), m_split_bank.end(1)),
                    )
                else:
                    if m_split_acct:
                        split_acct_num = (m_split_acct.group(1), _sub_bbox(line, m_split_acct.start(1), m_split_acct.end(1)))
                    if m_split_bank:
                        split_bank_code = m_split_bank.group(1)
                    if next_line is not None:
                        m_acct_next = _CZ_BANK_RE.search(next_line.text)
                        if m_acct_next:
                            set_field(
                                "dodavatel_ucet",
                                normalize_bank_account(m_acct_next.group(1)),
                                _sub_bbox(next_line, m_acct_next.start(1), m_acct_next.end(1)),
                            )
        elif re.search(r"kód\s+banky\s*:?\s*(\d{4})\b", txt, re.IGNORECASE):
            m_bk = re.search(r"kód\s+banky\s*:?\s*(\d{4})\b", txt, re.IGNORECASE)
            if m_bk:
                split_bank_code = m_bk.group(1)

        # IČO a DIČ dodavatele / odběratele
        if re.search(r"\bič(?:o)?\b", low):
            m_ico = re.search(r"\bič(?:o)?\s*:?\s*\|?\s*(\d[\d\s]{6,10}\d)\b", txt, re.IGNORECASE)
            if m_ico:
                clean_ico = normalize_ico(m_ico.group(1))
                bbox = _sub_bbox(line, m_ico.start(1), m_ico.end(1))
                if party == "dodavatel" or "dodavatel" in low:
                    set_field("dodavatel_ico", clean_ico, bbox)
                elif party == "odberatel" or "odběratel" in low or "odberatel" in low:
                    set_field("odberatel_ico", clean_ico, bbox)

        if re.search(r"\bdič\b", low):
            m_dic = re.search(r"\bdič\s*:?\s*\|?\s*([A-Z]{2}\s*\d{8,10})\b", txt, re.IGNORECASE)
            if m_dic:
                clean_dic = normalize_dic(m_dic.group(1))
                bbox = _sub_bbox(line, m_dic.start(1), m_dic.end(1))
                if party == "dodavatel" or "dodavatel" in low:
                    set_field("dodavatel_dic", clean_dic, bbox)
                elif party == "odberatel" or "odběratel" in low or "odberatel" in low:
                    set_field("odberatel_dic", clean_dic, bbox)

        # Název strany a PSČ odběratele
        if party == "dodavatel" and "dodavatel_nazev" not in fields:
            stripped = re.sub(r"^(?:dodavatel|prodávající)\s*:?\s*", "", txt, flags=re.IGNORECASE).lstrip("| ").strip()
            if stripped and stripped.lower() != "seller" and not re.search(r"^(?:ič|dič|účet|bank|seller\b)", stripped.lower()):
                fields["dodavatel_nazev"] = stripped
        if party == "odberatel":
            if "odberatel_nazev" not in fields:
                stripped = re.sub(r"^(?:odběratel|odberatel|kupující|příjemce)\s*:?\s*", "", txt, flags=re.IGNORECASE).lstrip("| ").strip()
                if stripped and stripped.lower() != "buyer" and not re.search(r"^(?:ič|dič|psč|buyer\b)", stripped.lower()):
                    fields["odberatel_nazev"] = stripped
            m_psc = re.search(
                r"(?:psč\s*:?\s*|\b)(\d{3}\s?\d{2})\b(?=\s+[A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽa-záčďéěíňóřšťúůýž]|\s*$)",
                txt,
                re.IGNORECASE,
            )
            if m_psc and not re.search(r"\b(?:ičo|ič|dič|účet|účtu)\b", low):
                set_field("odberatel_psc", normalize_psc(m_psc.group(1)), _sub_bbox(line, m_psc.start(1), m_psc.end(1)))

        # Explicitní PSČ odběratele i mimo sekci (např. jednořádkový formát)
        m_explicit_psc = re.search(r"(?:odběratel|odberatel)\s+psč\s*:?\s*(\d{3}\s?\d{2})", txt, re.IGNORECASE)
        if m_explicit_psc:
            set_field(
                "odberatel_psc",
                normalize_psc(m_explicit_psc.group(1)),
                _sub_bbox(line, m_explicit_psc.start(1), m_explicit_psc.end(1)),
            )

        # Měna
        m_curr_lbl = re.search(r"\bměna\s*:?\s*(CZK|EUR|USD|Kč)\b", txt, re.IGNORECASE)
        if m_curr_lbl:
            curr = _normalize_currency(m_curr_lbl.group(1))
            curr_bbox = _sub_bbox(line, m_curr_lbl.start(1), m_curr_lbl.end(1))
            if explicit_header_currency is None:
                explicit_header_currency = curr
                explicit_header_currency_bbox = curr_bbox
            set_field("mena", curr, curr_bbox)
            detected_currencies.append(curr)

        # Cena celkem (např. IKEA před odečtením předplatby)
        m_cena_celkem = re.search(r"\bcena\s+celkem\s*:", txt, re.IGNORECASE)
        if m_cena_celkem:
            parsed_cc = _extract_first_amount_on_line(line, m_cena_celkem.end())
            if parsed_cc is not None:
                cena_celkem_prepaid = parsed_cc
                if parsed_cc[1]:
                    detected_currencies.append(parsed_cc[1])

        # Součty (bez DPH, DPH celkem, s DPH) — zachycujeme všechny měnové varianty (X05/N03)
        m_net_lbl = re.search(
            r"(?:celkem\s+bez\s+dph|základ\s+daně\s+celkem|základ\s+dph|základ\s+daně)(?:\s*(?:v\s+|\()(CZK|EUR|USD|Kč)\)?)?\s*:?",
            txt,
            re.IGNORECASE,
        )
        if m_net_lbl:
            lbl_curr = _normalize_currency(m_net_lbl.group(1)) if m_net_lbl.group(1) else None
            pairs = _extract_amount_currency_pairs(line, m_net_lbl.end(), default_currency=lbl_curr)
            for val, curr, bbox in pairs:
                if not (uhrazeno_predem and val == Decimal("0.00") and polozky):
                    net_candidates.append((val, curr, bbox, "label"))
                if curr:
                    detected_currencies.append(curr)

        m_vat_lbl = re.search(
            r"(?:dph\s+celkem|celkem\s+dph|daň\s+celkem)(?:\s*(?:v\s+|\()(CZK|EUR|USD|Kč)\)?)?\s*:?",
            txt,
            re.IGNORECASE,
        )
        if m_vat_lbl:
            lbl_curr = _normalize_currency(m_vat_lbl.group(1)) if m_vat_lbl.group(1) else None
            pairs = _extract_amount_currency_pairs(line, m_vat_lbl.end(), default_currency=lbl_curr)
            for val, curr, bbox in pairs:
                if not (uhrazeno_predem and val == Decimal("0.00") and polozky):
                    vat_candidates.append((val, curr, bbox, "label"))
                if curr:
                    detected_currencies.append(curr)

        m_gross_lbl = re.search(
            r"(?:celkem\s+s\s+dph|celkem\s+k\s+úhradě|částka\s+k\s+úhradě|celkem\s+zaplatíte)(?:\s*(?:v\s+|\()(CZK|EUR|USD|Kč)\)?)?\s*:?",
            txt,
            re.IGNORECASE,
        )
        if m_gross_lbl:
            lbl_curr = _normalize_currency(m_gross_lbl.group(1)) if m_gross_lbl.group(1) else None
            pairs = _extract_amount_currency_pairs(line, m_gross_lbl.end(), default_currency=lbl_curr)
            if not pairs and next_line is not None:
                pairs = _extract_amount_currency_pairs(next_line, 0, default_currency=lbl_curr)
            for val, curr, bbox in pairs:
                if uhrazeno_predem and val == Decimal("0.00") and cena_celkem_prepaid is not None:
                    fields["k_uhrade"] = Decimal("0.00")
                    gross_candidates.append((cena_celkem_prepaid[0], cena_celkem_prepaid[1], cena_celkem_prepaid[2], "label"))
                else:
                    gross_candidates.append((val, curr, bbox, "label"))
                    if curr:
                        detected_currencies.append(curr)

    if "dodavatel_ucet" not in fields and split_acct_num is not None and split_bank_code:
        set_field(
            "dodavatel_ucet",
            normalize_bank_account(f"{split_acct_num[0]}/{split_bank_code}"),
            split_acct_num[1],
        )

    # Jednotné určení autoritativní měny dokladu pro hlavičku, řádky i rekapitulaci DPH (X05/N03).
    doc_currency: str | None = explicit_header_currency
    if doc_currency is None:
        for _val, cand_curr, _bbox, src_kind in gross_candidates:
            if src_kind == "label" and cand_curr:
                doc_currency = cand_curr
                break
    if doc_currency is None:
        item_currs = [it["mena"] for it in polozky if it.get("mena")]
        if item_currs and len(set(item_currs)) == 1:
            doc_currency = item_currs[0]
    if doc_currency is None and detected_currencies:
        doc_currency = detected_currencies[0]
    if doc_currency is None and (gross_candidates or net_candidates) and "kč" in full_joined.lower():
        doc_currency = "CZK"

    # Pokud hlavička je v cizí měně (např. EUR) a položky byly vyčteny v zákonné CZK rekapitulaci
    # (např. řádek 25 000 Kč vs hlavička 1 000 EUR při kurzu 25), převedeme řádky do měny dokladu.
    if polozky and doc_currency and doc_currency != "CZK":
        item_curr_set = {it.get("mena") for it in polozky if it.get("mena")}
        header_gross_doc = _pick_currency_candidate(gross_candidates, doc_currency)
        if item_curr_set == {"CZK"} and header_gross_doc is not None and header_gross_doc[0] > Decimal("0.00"):
            items_gross_czk = sum((parse_czech_decimal(it["celkem_s_dph"]) for it in polozky), Decimal("0.00"))
            eff_fx = fx_rate_czk
            if eff_fx is None and items_gross_czk > Decimal("0.00"):
                gross_czk_cand = _pick_currency_candidate(gross_candidates, "CZK")
                if gross_czk_cand is not None and abs(gross_czk_cand[0] - items_gross_czk) <= Decimal("0.05"):
                    eff_fx = (items_gross_czk / header_gross_doc[0]).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
            if eff_fx is not None and eff_fx > 0:
                converted_gross_sum = (items_gross_czk / eff_fx).quantize(CENT_QUANT, rounding=ROUND_HALF_UP)
                if abs(converted_gross_sum - header_gross_doc[0]) <= Decimal("0.05"):
                    fx_rate_czk = eff_fx
                    fields["celkem_s_dph_czk"] = items_gross_czk
                    fields["celkem_bez_dph_czk"] = sum((parse_czech_decimal(it["celkem_bez_dph"]) for it in polozky), Decimal("0.00"))
                    fields["dph_celkem_czk"] = sum((parse_czech_decimal(it["dph"]) for it in polozky), Decimal("0.00"))
                    for it in polozky:
                        qty_it = parse_czech_quantity(it["mnozstvi"])
                        net_conv = (parse_czech_decimal(it["celkem_bez_dph"]) / eff_fx).quantize(CENT_QUANT, rounding=ROUND_HALF_UP)
                        gross_conv = (parse_czech_decimal(it["celkem_s_dph"]) / eff_fx).quantize(CENT_QUANT, rounding=ROUND_HALF_UP)
                        vat_conv = (gross_conv - net_conv).quantize(CENT_QUANT, rounding=ROUND_HALF_UP)
                        up_conv = (net_conv / qty_it).quantize(CENT_QUANT, rounding=ROUND_HALF_UP) if qty_it else Decimal("0.00")
                        it["celkem_bez_dph"] = net_conv
                        it["dph"] = vat_conv
                        it["celkem_s_dph"] = gross_conv
                        it["cena_za_jednotku"] = up_conv
                        it["mena"] = doc_currency

    if doc_currency:
        for it in polozky:
            it["mena"] = doc_currency

    items_net_hint = sum((parse_czech_decimal(it["celkem_bez_dph"]) for it in polozky), Decimal("0.00")) if polozky else None
    items_vat_hint = sum((parse_czech_decimal(it["dph"]) for it in polozky), Decimal("0.00")) if polozky else None
    items_gross_hint = sum((parse_czech_decimal(it["celkem_s_dph"]) for it in polozky), Decimal("0.00")) if polozky else None

    picked_net = _pick_currency_candidate(net_candidates, doc_currency, expected_val=items_net_hint)
    picked_vat = _pick_currency_candidate(vat_candidates, doc_currency, expected_val=items_vat_hint)
    picked_gross = _pick_currency_candidate(gross_candidates, doc_currency, expected_val=items_gross_hint)
    if picked_net is not None:
        set_field("celkem_bez_dph", picked_net[0], picked_net[2])
    if picked_vat is not None:
        set_field("dph_celkem", picked_vat[0], picked_vat[2])
    if picked_gross is not None:
        set_field("celkem_s_dph", picked_gross[0], picked_gross[2])

    # Předem uhrazený řádný daňový doklad (např. IKEA vyúčtovací faktura k předplatbě):
    if uhrazeno_predem:
        fields["uhrazeno_predem"] = True
        fields["uhrazeno"] = True
        fields["paid"] = True
        fields["payment_status"] = "paid"
        if "celkem_s_dph" not in fields and cena_celkem_prepaid is not None:
            set_field("celkem_s_dph", cena_celkem_prepaid[0], cena_celkem_prepaid[2])
        if "datum_splatnosti" not in fields and "datum_vystaveni" in fields:
            set_field("datum_splatnosti", fields["datum_vystaveni"], source_bbox["datum_vystaveni"])
        if "vs" not in fields:
            if order_number_fallback is not None:
                set_field("vs", order_number_fallback[0], order_number_fallback[1])
            elif "cislo_faktury" in fields:
                digits = re.sub(r"\D", "", str(fields["cislo_faktury"]))[-10:]
                if digits:
                    set_field("vs", digits, source_bbox["cislo_faktury"])
        if "dodavatel_ucet" not in fields:
            ref_bbox = source_bbox.get("dodavatel_ico") or _make_bbox(1, 40.0, 48.0, 60.0, 14.0)
            set_field("dodavatel_ucet", "UHRAZENO_PREDEM", ref_bbox)

    # Pokud jsou položky vyčteny a celkem_s_dph přesně souhlasí se součtem položek, doplníme chybějící mezisoučty bez DPH / DPH.
    if polozky and "celkem_s_dph" in fields and ("celkem_bez_dph" not in fields or "dph_celkem" not in fields):
        items_net = sum((parse_czech_decimal(it["celkem_bez_dph"]) for it in polozky), Decimal("0.00"))
        items_vat = sum((parse_czech_decimal(it["dph"]) for it in polozky), Decimal("0.00"))
        items_gross = sum((parse_czech_decimal(it["celkem_s_dph"]) for it in polozky), Decimal("0.00"))
        if items_gross == parse_czech_decimal(fields["celkem_s_dph"]):
            items_bbox = polozky[0]["source_bbox"]
            set_field("celkem_bez_dph", items_net, items_bbox)
            set_field("dph_celkem", items_vat, items_bbox)

    if doc_currency and "mena" not in fields:
        fallback_bbox = explicit_header_currency_bbox or source_bbox.get("celkem_s_dph") or _make_bbox(1, 40.0, 48.0, 60.0, 14.0)
        set_field("mena", doc_currency, fallback_bbox)

    if doc_currency and doc_currency != "CZK":
        czk_net = _pick_currency_candidate([c for c in net_candidates if c[1] == "CZK"], "CZK")
        czk_vat = _pick_currency_candidate([c for c in vat_candidates if c[1] == "CZK"], "CZK")
        czk_gross = _pick_currency_candidate([c for c in gross_candidates if c[1] == "CZK"], "CZK")
        if czk_net is not None and "celkem_bez_dph_czk" not in fields:
            fields["celkem_bez_dph_czk"] = czk_net[0]
        if czk_vat is not None and "dph_celkem_czk" not in fields:
            fields["dph_celkem_czk"] = czk_vat[0]
        if czk_gross is not None and "celkem_s_dph_czk" not in fields:
            fields["celkem_s_dph_czk"] = czk_gross[0]
        if fx_rate_czk is None and "celkem_s_dph" in fields and "celkem_s_dph_czk" in fields:
            doc_g = parse_czech_decimal(fields["celkem_s_dph"])
            czk_g = parse_czech_decimal(fields["celkem_s_dph_czk"])
            if doc_g > Decimal("0.00") and czk_g > Decimal("0.00"):
                fx_rate_czk = (czk_g / doc_g).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        if fx_rate_czk is not None:
            fields["fx_rate_czk"] = fx_rate_czk
            if "celkem_s_dph_czk" not in fields and "celkem_s_dph" in fields:
                fields["celkem_s_dph_czk"] = (
                    parse_czech_decimal(fields["celkem_s_dph"]) * fx_rate_czk
                ).quantize(CENT_QUANT, rounding=ROUND_HALF_UP)

    if polozky:
        # Agregovaný bounding box přes všechny řádky položek.
        min_x = min(item["source_bbox"]["x"] for item in polozky)
        min_y = min(item["source_bbox"]["y"] for item in polozky)
        max_r = max(item["source_bbox"]["x"] + item["source_bbox"]["w"] for item in polozky)
        max_b = max(item["source_bbox"]["y"] + item["source_bbox"]["h"] for item in polozky)
        source_bbox["polozky"] = _make_bbox(polozky[0]["source_bbox"]["page"], min_x, min_y, max_r - min_x, max_b - min_y)

    fields["polozky"] = polozky
    fields["is_proforma"] = is_proforma
    fields["typ_dokladu"] = "proforma" if is_proforma else "danovy_doklad"

    missing_fields = [name for name in MANDATORY_FIELDS if name not in fields or fields[name] in ("", None)]
    if not polozky:
        missing_fields.append("polozky")

    page_count = max((line.page for line in lines), default=1)
    return {
        "ok": len(missing_fields) == 0,
        "fields": fields,
        "source_bbox": source_bbox,
        "missing_fields": missing_fields,
        "extraction_meta": {
            "page_count": page_count,
            "line_count": len(lines),
            "item_count": len(polozky),
            "typ_dokladu": fields["typ_dokladu"],
            "is_proforma": is_proforma,
            "uhrazeno_predem": uhrazeno_predem,
        },
    }


def _unwrap_fields(invoice_or_extracted: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Vrátí `(fields, source_bbox)` ať je předán výstup `extract_invoice_fields` nebo plochý dict."""
    if "fields" in invoice_or_extracted and isinstance(invoice_or_extracted["fields"], Mapping):
        fields = dict(invoice_or_extracted["fields"])
        bboxes = dict(invoice_or_extracted.get("source_bbox") or {})
        return fields, bboxes
    return dict(invoice_or_extracted), dict(invoice_or_extracted.get("source_bbox") or {})


def check_customer_identity(
    invoice_or_extracted: Mapping[str, Any],
    *,
    allowed_psc: Iterable[str] = ALLOWED_COMPANY_PSC,
    allow_missing_dic_for_proforma: bool = False,
) -> dict[str, Any]:
    """Tvrdá kontrola identity odběratele (`14180324`, `CZ14180324`, povolené firemní PSČ)."""
    fields, _ = _unwrap_fields(invoice_or_extracted)
    ico = normalize_ico(fields.get("odberatel_ico"))
    dic = normalize_dic(fields.get("odberatel_dic"))
    psc = normalize_psc(fields.get("odberatel_psc"))
    is_proforma = bool(fields.get("is_proforma"))
    allowed_set = frozenset(normalize_psc(p) for p in allowed_psc)

    reasons: list[str] = []
    if ico != COMPANY_ICO:
        reasons.append(f"Očekáváno IČO odběratele '{COMPANY_ICO}', nalezeno '{ico or 'CHYBÍ'}'.")
    if dic != COMPANY_DIC:
        if not (allow_missing_dic_for_proforma and is_proforma and not dic):
            reasons.append(f"Očekáváno DIČ odběratele '{COMPANY_DIC}', nalezeno '{dic or 'CHYBÍ'}'.")
    if psc not in allowed_set:
        reasons.append(f"PSČ odběratele '{psc or 'CHYBÍ'}' není v povolené množině {sorted(allowed_set)}.")

    customer_name = str(fields.get("odberatel_nazev") or "").strip()
    if customer_name and "polarita" not in customer_name.lower():
        reasons.append(f"Název odběratele '{customer_name}' neodpovídá společnosti '{COMPANY_NAME}'.")

    if reasons:
        return {
            "ok": False,
            "http_status": int(HTTPStatus.UNPROCESSABLE_ENTITY.value),
            "error_code": "CHYBNY_ODBERATEL",
            "message": "Faktura neprošla tvrdou kontrolou odběratele (oddělení subjektů / IČO / DIČ / PSČ).",
            "reasons": reasons,
            "observed": {
                "odberatel_ico": ico,
                "odberatel_dic": dic,
                "odberatel_psc": psc,
                "odberatel_nazev": customer_name,
            },
        }
    return {
        "ok": True,
        "http_status": int(HTTPStatus.OK.value),
        "odberatel_ico": ico,
        "odberatel_dic": dic or COMPANY_DIC,
        "odberatel_psc": psc,
    }


def _parse_utc_iso(value: Any) -> datetime | None:
    """Naparsuje ISO-8601 časovou značku nebo datetime na timezone-aware UTC datetime."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    return None


def _evaluate_adis_ttl(
    checked_at_utc: Any,
    *,
    now_utc: datetime,
    ttl_seconds: int,
) -> tuple[bool, float | None, str]:
    """Vyhodnotí expiraci záznamu ADIS; chybějící nebo neplatný čas je vždy fail-closed expirovaný."""
    dt = _parse_utc_iso(checked_at_utc)
    if dt is None:
        return True, None, ""
    age_sec = (now_utc.astimezone(timezone.utc) - dt).total_seconds()
    return (age_sec > float(ttl_seconds)), round(max(0.0, age_sec), 3), dt.isoformat()


def parse_cnb_daily_rates(raw_text: str) -> dict[str, Decimal]:
    """Vyparsuje denní kurzovní lístek ČNB (`země|měna|množství|kód|kurz`) na kurzy CZK za 1 jednotku měny."""
    rates: dict[str, Decimal] = {"CZK": Decimal("1")}
    for line in (raw_text or "").splitlines():
        stripped = line.strip()
        if not stripped or "|" not in stripped:
            continue
        parts = [p.strip() for p in stripped.split("|")]
        if len(parts) < 5 or parts[3].lower() in {"kód", "code"}:
            continue
        code = parts[3].upper()
        if not re.fullmatch(r"[A-Z]{3}", code):
            continue
        try:
            amount_unit = Decimal(parts[2].replace(",", "."))
            rate_val = Decimal(parts[4].replace(",", "."))
        except InvalidOperation:
            continue
        if amount_unit <= 0 or rate_val <= 0:
            continue
        rates[code] = rate_val / amount_unit
    return rates


def fetch_cnb_fx_rates(
    fx_date: str | None = None,
    *,
    timeout: float = 5.0,
    http_opener: Callable[[Request, float], bytes] | None = None,
) -> dict[str, Decimal]:
    """Načte denní kurzy ČNB (volitelně pro konkrétní datum `YYYY-MM-DD` nebo `DD.MM.YYYY`)."""
    url = CNB_DAILY_FX_URL
    if fx_date:
        try:
            iso_d = parse_czech_date(fx_date)
            dt_obj = date.fromisoformat(iso_d)
            url = f"{CNB_DAILY_FX_URL}?date={dt_obj.strftime('%d.%m.%Y')}"
        except ValueError:
            pass
    req = Request(url, headers={"User-Agent": "Polarita-OCR-M19/4.5"}, method="GET")
    if http_opener is not None:
        raw_bytes = http_opener(req, float(timeout))
    else:
        with urlopen(req, timeout=float(timeout)) as resp:
            raw_bytes = resp.read()
    return parse_cnb_daily_rates(raw_bytes.decode("utf-8", errors="replace"))


def _load_env_fx_rates() -> dict[str, tuple[Decimal, str]]:
    """Načte konfigurované kurzy z env (`POLARITA_FX_RATES_JSON` a `POLARITA_FX_RATE_<CCY>`)."""
    out: dict[str, tuple[Decimal, str]] = {}
    raw_json = os.environ.get("POLARITA_FX_RATES_JSON", "").strip()
    if raw_json:
        parsed_obj: Any = None
        if raw_json.startswith("{"):
            try:
                parsed_obj = json.loads(raw_json)
            except json.JSONDecodeError:
                parsed_obj = None
        else:
            p = Path(raw_json)
            if p.is_file():
                try:
                    parsed_obj = json.loads(p.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    parsed_obj = None
        if isinstance(parsed_obj, Mapping):
            for k, v in parsed_obj.items():
                ccy = _normalize_currency(str(k))
                try:
                    dec = Decimal(str(v).replace(",", "."))
                    if dec > 0:
                        out[ccy] = (dec, "env_fx_json")
                except InvalidOperation:
                    continue
    for key, val in os.environ.items():
        if key.startswith("POLARITA_FX_RATE_") and val.strip():
            ccy = _normalize_currency(key[len("POLARITA_FX_RATE_") :])
            try:
                dec = Decimal(val.strip().replace(",", "."))
                if dec > 0:
                    out[ccy] = (dec, f"env:{key}")
            except InvalidOperation:
                continue
    return out


def convert_amount_to_czk(
    amount: Any,
    currency: str | None,
    *,
    fx_rates: Mapping[str, Any] | None = None,
    fx_date: str | None = None,
    cnb_fetcher: Callable[[str | None], Mapping[str, Any]] | None = None,
    allow_live_fx: bool = True,
) -> dict[str, Any]:
    """Převede částku v cizí měně na CZK podle dodaného / konfigurovaného / ČNB kurzu (fail-closed při chybějícím kurzu)."""
    orig_amount = parse_czech_decimal(amount)
    ccy = _normalize_currency(currency)
    if ccy == "CZK":
        return {
            "ok": True,
            "currency": "CZK",
            "original_amount": orig_amount,
            "amount_czk": orig_amount,
            "fx_rate": Decimal("1"),
            "fx_source": "native_czk",
            "fx_date": fx_date or "",
        }

    rate_val: Decimal | None = None
    rate_source = ""

    # 1. Explicitně předaná mapa kurzů
    if fx_rates:
        for k, v in fx_rates.items():
            if _normalize_currency(str(k)) == ccy:
                try:
                    cand = Decimal(str(v).replace(",", "."))
                    if cand > 0:
                        rate_val = cand
                        rate_source = "configured_fx_rates"
                        break
                except InvalidOperation:
                    pass

    # 2. Konfigurace z proměnných prostředí
    if rate_val is None:
        env_rates = _load_env_fx_rates()
        if ccy in env_rates:
            rate_val, rate_source = env_rates[ccy]

    # 3. ČNB kurzovní lístek (injektovaný nebo živý, pokud není vypnutý)
    if rate_val is None and (cnb_fetcher is not None or (allow_live_fx and os.environ.get("POLARITA_DISABLE_LIVE_FX", "").strip() != "1")):
        try:
            fetched = cnb_fetcher(fx_date) if cnb_fetcher is not None else fetch_cnb_fx_rates(fx_date)
            if isinstance(fetched, Mapping):
                for k, v in fetched.items():
                    if _normalize_currency(str(k)) == ccy:
                        cand = Decimal(str(v).replace(",", "."))
                        if cand > 0:
                            rate_val = cand
                            rate_source = "cnb_daily_fx"
                            break
        except Exception:
            rate_val = None

    if rate_val is None:
        return {
            "ok": False,
            "currency": ccy,
            "original_amount": orig_amount,
            "amount_czk": None,
            "fx_rate": None,
            "fx_source": "missing",
            "fx_date": fx_date or "",
            "error": f"Chybí směnný kurz ČNB / konfigurace pro měnu '{ccy}'.",
        }

    amount_czk = (orig_amount * rate_val).quantize(CENT_QUANT, rounding=ROUND_HALF_UP)
    return {
        "ok": True,
        "currency": ccy,
        "original_amount": orig_amount,
        "amount_czk": amount_czk,
        "fx_rate": rate_val,
        "fx_source": rate_source,
        "fx_date": fx_date or "",
    }


def build_invoice_payload_json(
    fields: Mapping[str, Any],
    *,
    validation_result: Mapping[str, Any] | None = None,
    raw_isdoc_xml: str | None = None,
    source_meta: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Sestaví úplný strukturovaný JSON payload pro `polarita_vlna34.prijata_faktura_ocr.payload_json` (N03)."""
    sup_ico = normalize_ico(fields.get("dodavatel_ico"))
    sup_dic = normalize_dic(fields.get("dodavatel_dic") or (f"CZ{sup_ico}" if sup_ico else ""))
    sup_name = str(fields.get("dodavatel_nazev") or (f"Dodavatel {sup_ico}" if sup_ico else "")).strip()
    sup_acct = normalize_bank_account(fields.get("dodavatel_ucet"))
    raw_iban = normalize_bank_account(fields.get("dodavatel_iban"))
    if not raw_iban and re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]{11,30}", sup_acct):
        raw_iban = sup_acct

    currency = _normalize_currency(str(fields.get("mena") or "CZK"))
    net_total = parse_czech_decimal(fields.get("celkem_bez_dph", "0"))
    vat_total = parse_czech_decimal(fields.get("dph_celkem", "0"))
    gross_total = parse_czech_decimal(fields.get("celkem_s_dph", "0"))

    lines_out: list[dict[str, Any]] = []
    vat_buckets: dict[Decimal, dict[str, Decimal]] = {}
    for idx, item in enumerate(fields.get("polozky") or (), 1):
        if not isinstance(item, Mapping):
            continue
        qty = parse_czech_quantity(item.get("mnozstvi", "1"))
        unit = str(item.get("jednotka") or "ks")
        unit_price = parse_czech_decimal(item.get("cena_za_jednotku", "0"))
        vat_rate = parse_czech_quantity(item.get("sazba_dph", "21"))
        line_net = parse_czech_decimal(item.get("celkem_bez_dph", "0"))
        line_vat = parse_czech_decimal(item.get("dph", "0"))
        line_gross = parse_czech_decimal(item.get("celkem_s_dph", "0"))
        desc = str(item.get("nazev") or f"Položka {idx}")

        lines_out.append(
            {
                "line_no": idx,
                "description": desc,
                "quantity": str(qty),
                "unit": unit,
                "unit_price": str(unit_price),
                "vat_rate": str(vat_rate),
                "total_without_vat": str(line_net),
                "vat_amount": str(line_vat),
                "total_with_vat": str(line_gross),
                "currency": currency,
                "nazev": desc,
                "mnozstvi": str(qty),
                "jednotka": unit,
                "cena_za_jednotku": str(unit_price),
                "sazba_dph": str(vat_rate),
                "celkem_bez_dph": str(line_net),
                "dph": str(line_vat),
                "celkem_s_dph": str(line_gross),
                "mena": currency,
            }
        )
        b = vat_buckets.setdefault(
            vat_rate,
            {"net": Decimal("0.00"), "vat": Decimal("0.00"), "gross": Decimal("0.00")},
        )
        b["net"] += line_net
        b["vat"] += line_vat
        b["gross"] += line_gross

    vat_breakdown = [
        {
            "vat_rate": str(rate),
            "taxable_amount": str(vat_buckets[rate]["net"]),
            "vat_amount": str(vat_buckets[rate]["vat"]),
            "gross_amount": str(vat_buckets[rate]["gross"]),
            "currency": currency,
        }
        for rate in sorted(vat_buckets)
    ]

    adis_check = (
        ((validation_result or {}).get("checks") or {}).get("adis")
        if isinstance(validation_result, Mapping)
        else None
    )
    adis_meta = None
    if isinstance(adis_check, Mapping):
        adis_meta = {
            "source": adis_check.get("source") or "",
            "checked_at_utc": adis_check.get("checked_at_utc") or "",
            "verified_bank_account": adis_check.get("account") or sup_acct,
            "currency": adis_check.get("currency") or currency,
            "original_amount": str(adis_check.get("original_amount")) if adis_check.get("original_amount") is not None else str(gross_total),
            "amount_czk": str(adis_check.get("amount_czk")) if adis_check.get("amount_czk") is not None else None,
            "fx_rate": str(adis_check.get("fx_rate")) if adis_check.get("fx_rate") is not None else None,
            "fx_source": adis_check.get("fx_source") or "",
            "nespolehlivy_platce": adis_check.get("nespolehlivy_platce"),
            "ucet_zverejnen": adis_check.get("ucet_zverejnen"),
        }

    # Konzistentní kurz a CZK přepočet do payload_json (X05/N03)
    fx_rate_czk_dec: Decimal | None = None
    total_with_vat_czk_dec: Decimal | None = None
    total_without_vat_czk_dec: Decimal | None = None
    total_vat_czk_dec: Decimal | None = None
    if currency == "CZK":
        total_with_vat_czk_dec = gross_total
        total_without_vat_czk_dec = net_total
        total_vat_czk_dec = vat_total
    else:
        raw_fx = fields.get("fx_rate_czk") or fields.get("kurz_czk")
        if raw_fx not in (None, ""):
            try:
                cand_fx = Decimal(str(raw_fx).replace(",", "."))
                if cand_fx > 0:
                    fx_rate_czk_dec = cand_fx
            except InvalidOperation:
                pass
        if fx_rate_czk_dec is None and isinstance(adis_check, Mapping) and adis_check.get("fx_rate") not in (None, ""):
            try:
                cand_fx = Decimal(str(adis_check["fx_rate"]).replace(",", "."))
                if cand_fx > 0:
                    fx_rate_czk_dec = cand_fx
            except InvalidOperation:
                pass
        if fields.get("celkem_s_dph_czk") not in (None, ""):
            total_with_vat_czk_dec = parse_czech_decimal(fields["celkem_s_dph_czk"])
        elif isinstance(adis_check, Mapping) and adis_check.get("amount_czk") not in (None, ""):
            total_with_vat_czk_dec = parse_czech_decimal(adis_check["amount_czk"])
        elif fx_rate_czk_dec is not None:
            total_with_vat_czk_dec = (gross_total * fx_rate_czk_dec).quantize(CENT_QUANT, rounding=ROUND_HALF_UP)

        if fx_rate_czk_dec is None and total_with_vat_czk_dec is not None and gross_total > Decimal("0.00"):
            fx_rate_czk_dec = (total_with_vat_czk_dec / gross_total).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)

        if fields.get("celkem_bez_dph_czk") not in (None, ""):
            total_without_vat_czk_dec = parse_czech_decimal(fields["celkem_bez_dph_czk"])
        elif fx_rate_czk_dec is not None:
            total_without_vat_czk_dec = (net_total * fx_rate_czk_dec).quantize(CENT_QUANT, rounding=ROUND_HALF_UP)

        if fields.get("dph_celkem_czk") not in (None, ""):
            total_vat_czk_dec = parse_czech_decimal(fields["dph_celkem_czk"])
        elif fx_rate_czk_dec is not None:
            total_vat_czk_dec = (vat_total * fx_rate_czk_dec).quantize(CENT_QUANT, rounding=ROUND_HALF_UP)

    is_paid = bool(
        fields.get("uhrazeno_predem")
        or fields.get("uhrazeno")
        or fields.get("paid")
        or str(fields.get("payment_status") or "").strip().lower() in {"paid", "uhrazeno", "prepaid"}
    )

    payload: dict[str, Any] = {
        "schema": "polarita.ocr-invoice-payload.v1",
        "supplier_name": sup_name,
        "supplier_ico": sup_ico,
        "supplier_dic": sup_dic,
        "supplier_bank_account": sup_acct,
        "supplier_iban": raw_iban,
        "variable_symbol": str(fields.get("vs") or "").strip(),
        "invoice_number": str(fields.get("cislo_faktury") or "").strip(),
        "issue_date": str(fields.get("datum_vystaveni") or "").strip(),
        "due_date": str(fields.get("datum_splatnosti") or "").strip(),
        "tax_date": str(fields.get("duzp") or "").strip(),
        "currency": currency,
        "total_without_vat": str(net_total),
        "total_vat": str(vat_total),
        "total_with_vat": str(gross_total),
        "customer_name": str(fields.get("odberatel_nazev") or COMPANY_NAME).strip(),
        "customer_ico": normalize_ico(fields.get("odberatel_ico") or COMPANY_ICO),
        "customer_dic": normalize_dic(fields.get("odberatel_dic") or COMPANY_DIC),
        "customer_psc": normalize_psc(fields.get("odberatel_psc") or COMPANY_PSC),
        "is_proforma": bool(fields.get("is_proforma")),
        "uhrazeno_predem": bool(fields.get("uhrazeno_predem") or is_paid),
        "uhrazeno": is_paid,
        "paid": is_paid,
        "payment_status": "paid" if is_paid else "unpaid",
        "lines": lines_out,
        "vat_breakdown": vat_breakdown,
    }
    if currency != "CZK" and fx_rate_czk_dec is not None:
        payload["fx_rate_czk"] = str(fx_rate_czk_dec)
    if total_with_vat_czk_dec is not None:
        payload["total_with_vat_czk"] = str(total_with_vat_czk_dec)
    if total_without_vat_czk_dec is not None:
        payload["total_without_vat_czk"] = str(total_without_vat_czk_dec)
    if total_vat_czk_dec is not None:
        payload["total_vat_czk"] = str(total_vat_czk_dec)
    payment_date = str(fields.get("payment_date") or fields.get("datum_uhrady") or "").strip()
    if payment_date:
        payload["payment_date"] = payment_date
    if raw_isdoc_xml:
        payload["raw_isdoc_xml"] = raw_isdoc_xml
    if adis_meta is not None:
        payload["adis_decision"] = adis_meta
    if source_meta:
        payload["source_meta"] = dict(source_meta)
    return payload


class LocalAdisRegistryClient:
    """Injektovatelný lokální/mock klient registru plátců DPH `ADIS` (ručení za DPH, s původem a TTL)."""

    def __init__(
        self,
        records: Mapping[str, Mapping[str, Any]] | None = None,
        *,
        ttl_seconds: int | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._by_dic: dict[str, dict[str, Any]] = {}
        self._by_ico: dict[str, dict[str, Any]] = {}
        self.ttl_seconds = int(ttl_seconds) if ttl_seconds is not None else None
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        if records:
            for key, rec in records.items():
                checked_val = rec.get("checked_at_utc") if "checked_at_utc" in rec else rec.get("verified_at_utc")
                self.register_record(
                    dic=str(rec.get("dic") or key),
                    ico=str(rec.get("ico") or ""),
                    nespolehlivy_platce=rec.get("nespolehlivy_platce"),
                    zverejnene_ucty=rec.get("zverejnene_ucty") or (),
                    platce_dph=bool(rec.get("platce_dph", True)),
                    stav=str(rec.get("stav", "OK")),
                    source=str(rec.get("source") or rec.get("zdroj") or "manual_verified"),
                    checked_at_utc=checked_val,
                )

    def _now_utc(self) -> datetime:
        dt = self._now_fn()
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)

    def _effective_ttl(self, ttl_seconds: int | None = None) -> int:
        if ttl_seconds is not None:
            return int(ttl_seconds)
        if self.ttl_seconds is not None:
            return int(self.ttl_seconds)
        return get_default_adis_ttl_seconds()

    def register_record(
        self,
        *,
        dic: str,
        ico: str = "",
        nespolehlivy_platce: bool | None = False,
        zverejnene_ucty: Iterable[str] = (),
        platce_dph: bool = True,
        stav: str = "OK",
        source: str = "manual_verified",
        checked_at_utc: Any = None,
    ) -> None:
        """Zaregistruje záznam dodavatele do lokálního registru `ADIS` včetně původu a času ověření.

        Chybějící nebo prázdný `checked_at_utc` NIKDY nedoplňuje aktuálním časem (N18 fail-closed).
        """
        clean_dic = normalize_dic(dic)
        clean_ico = normalize_ico(ico) or (clean_dic[2:] if clean_dic.startswith("CZ") else "")
        norm_accounts = [normalize_bank_account(acc) for acc in zverejnene_ucty if normalize_bank_account(acc)]
        parsed_dt = None if checked_at_utc is _UNSET else _parse_utc_iso(checked_at_utc)
        checked_iso = parsed_dt.isoformat() if parsed_dt is not None else ""
        clean_source = str(source or "manual_verified").strip() or "manual_verified"
        payload = {
            "stav": stav,
            "dic": clean_dic,
            "ico": clean_ico,
            "platce_dph": platce_dph,
            "nespolehlivy_platce": nespolehlivy_platce,
            "zverejnene_ucty": norm_accounts,
            "source": clean_source,
            "zdroj": clean_source,
            "checked_at_utc": checked_iso,
        }
        if clean_dic:
            self._by_dic[clean_dic] = payload
        if clean_ico:
            self._by_ico[clean_ico] = payload

    def lookup(
        self,
        *,
        dic: str,
        ico: str | None = None,
        account: str | None = None,
        now_utc: datetime | None = None,
        ttl_seconds: int | None = None,
    ) -> dict[str, Any] | None:
        """Vyhledá subjekt v registru `ADIS` a vrátí stav spolehlivosti, zveřejnění účtu, původ a TTL."""
        clean_dic = normalize_dic(dic)
        clean_ico = normalize_ico(ico)
        rec = self._by_dic.get(clean_dic) or (self._by_ico.get(clean_ico) if clean_ico else None)
        if rec is None:
            return None
        eff_now = (now_utc.astimezone(timezone.utc) if now_utc.tzinfo else now_utc.replace(tzinfo=timezone.utc)) if now_utc is not None else self._now_utc()
        eff_ttl = self._effective_ttl(ttl_seconds)
        expired, age_sec, checked_iso = _evaluate_adis_ttl(
            rec.get("checked_at_utc"),
            now_utc=eff_now,
            ttl_seconds=eff_ttl,
        )
        norm_account = normalize_bank_account(account) if account else ""
        published = norm_account in rec["zverejnene_ucty"] if norm_account else False
        return {
            "stav": "EXPIRED" if expired else rec["stav"],
            "dic": rec["dic"],
            "ico": rec["ico"],
            "platce_dph": rec["platce_dph"],
            "nespolehlivy_platce": rec["nespolehlivy_platce"],
            "zverejnene_ucty": list(rec["zverejnene_ucty"]),
            "ucet_zverejnen": published,
            "overeny_ucet": norm_account,
            "source": rec.get("source") or "manual_verified",
            "zdroj": rec.get("source") or "manual_verified",
            "checked_at_utc": checked_iso,
            "ttl_seconds": eff_ttl,
            "age_seconds": age_sec,
            "expired": expired,
        }


class LiveAdisSoapClient:
    """Živý stdlib SOAP klient pro veřejný registr plátců DPH MFČR (`ADIS`, `rozhraniCRPDPH`).

    Bezpečnost: při výpadku sítě, timeoutu nebo `NENALEZEN` vrací `None` (fail-closed -> `ADIS_NEDOSTUPNY`).
    Při `nespolehlivyPlatce="ANO"` vrací `nespolehlivy_platce=True` (tvrdá blokace `ADIS_NESPOLEHLIVY_PLATCE`).
    Cache v paměti respektuje TTL a po expiraci vynutí nový živý dotaz.
    """

    def __init__(
        self,
        *,
        endpoint: str = ADIS_SOAP_URL,
        timeout: float = 8.0,
        http_opener: Callable[[Request, float], bytes] | None = None,
        ttl_seconds: int | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.endpoint = endpoint
        self.timeout = float(timeout)
        self._http_opener = http_opener
        self.ttl_seconds = int(ttl_seconds) if ttl_seconds is not None else None
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._cache: dict[str, dict[str, Any]] = {}

    def _now_utc(self) -> datetime:
        dt = self._now_fn()
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)

    def _effective_ttl(self, ttl_seconds: int | None = None) -> int:
        if ttl_seconds is not None:
            return int(ttl_seconds)
        if self.ttl_seconds is not None:
            return int(self.ttl_seconds)
        return get_default_adis_ttl_seconds()

    @staticmethod
    def _parse_soap_response(
        xml_bytes: bytes,
        *,
        dic: str,
        ico: str,
        norm_account: str,
        checked_at_utc: str = "",
        ttl_seconds: int = DEFAULT_ADIS_TTL_SECONDS,
    ) -> dict[str, Any] | None:
        try:
            root = ET.fromstring(xml_bytes)
        except ET.ParseError:
            return None

        status_code = ""
        unreliable_raw = ""
        accounts: list[str] = []
        for elem in root.iter():
            tag = elem.tag.rsplit("}", 1)[-1]
            if tag == "status":
                status_code = str(elem.attrib.get("statusCode") or "")
            elif tag == "statusPlatceDPH":
                unreliable_raw = str(elem.attrib.get("nespolehlivyPlatce") or "").strip().upper()
            elif tag == "standardniUcet":
                pref = str(elem.attrib.get("predcisli") or "").strip()
                num = str(elem.attrib.get("cislo") or "").strip()
                bank = str(elem.attrib.get("kodBanky") or "").strip()
                if num and bank:
                    raw_acct = f"{pref}-{num}/{bank}" if pref else f"{num}/{bank}"
                    norm = normalize_bank_account(raw_acct)
                    if norm:
                        accounts.append(norm)
            elif tag == "nestandardniUcet":
                raw_nonstd = normalize_bank_account(elem.attrib.get("cislo") or "")
                if raw_nonstd:
                    accounts.append(raw_nonstd)

        if status_code != "0" or unreliable_raw not in {"NE", "ANO"}:
            return None

        nespolehlivy = unreliable_raw == "ANO"
        return {
            "stav": "OK",
            "dic": dic,
            "ico": ico,
            "platce_dph": True,
            "nespolehlivy_platce": nespolehlivy,
            "zverejnene_ucty": accounts,
            "ucet_zverejnen": bool(norm_account) and norm_account in accounts,
            "overeny_ucet": norm_account,
            "source": "live_adis_soap",
            "zdroj": "live_adis_soap",
            "checked_at_utc": checked_at_utc or datetime.now(timezone.utc).isoformat(),
            "ttl_seconds": int(ttl_seconds),
            "age_seconds": 0.0,
            "expired": False,
        }

    def lookup(
        self,
        *,
        dic: str,
        ico: str | None = None,
        account: str | None = None,
        now_utc: datetime | None = None,
        ttl_seconds: int | None = None,
    ) -> dict[str, Any] | None:
        clean_dic = normalize_dic(dic)
        clean_ico = normalize_ico(ico) or (clean_dic[2:] if clean_dic.startswith("CZ") else "")
        norm_account = normalize_bank_account(account) if account else ""
        if not clean_dic.startswith("CZ") or not re.fullmatch(r"\d{8,10}", clean_dic[2:]):
            return None
        eff_now = (now_utc.astimezone(timezone.utc) if now_utc.tzinfo else now_utc.replace(tzinfo=timezone.utc)) if now_utc is not None else self._now_utc()
        eff_ttl = self._effective_ttl(ttl_seconds)
        dic_digits = clean_dic[2:]
        if dic_digits in self._cache:
            cached = self._cache[dic_digits]
            expired, age_sec, _ = _evaluate_adis_ttl(
                cached.get("checked_at_utc"),
                now_utc=eff_now,
                ttl_seconds=eff_ttl,
            )
            if not expired:
                out = dict(cached)
                out["overeny_ucet"] = norm_account
                out["ucet_zverejnen"] = bool(norm_account) and norm_account in out["zverejnene_ucty"]
                out["age_seconds"] = age_sec
                out["ttl_seconds"] = eff_ttl
                out["expired"] = False
                return out
            del self._cache[dic_digits]

        envelope = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/">'
            "<soapenv:Body>"
            '<StatusNespolehlivyPlatceRozsirenyRequest xmlns="http://adis.mfcr.cz/rozhraniCRPDPH/">'
            f"<dic>{dic_digits}</dic>"
            "</StatusNespolehlivyPlatceRozsirenyRequest>"
            "</soapenv:Body>"
            "</soapenv:Envelope>"
        ).encode("utf-8")
        req = Request(
            self.endpoint,
            data=envelope,
            headers={"Content-Type": "text/xml; charset=utf-8", "SOAPAction": ""},
            method="POST",
        )
        try:
            if self._http_opener is not None:
                raw_resp = self._http_opener(req, self.timeout)
            else:
                with urlopen(req, timeout=self.timeout) as resp:
                    raw_resp = resp.read()
        except (HTTPError, URLError, OSError, TimeoutError):
            return None

        parsed = self._parse_soap_response(
            raw_resp,
            dic=clean_dic,
            ico=clean_ico,
            norm_account=norm_account,
            checked_at_utc=eff_now.isoformat(),
            ttl_seconds=eff_ttl,
        )
        if parsed is not None:
            self._cache[dic_digits] = dict(parsed)
        return dict(parsed) if parsed is not None else None


class HybridAdisRegistryClient:
    """Kombinovaný klient `ADIS`: lokální registr s kontrolou TTL, po expiraci nebo nenalezení živý MFČR SOAP."""

    def __init__(
        self,
        local_client: LocalAdisRegistryClient,
        live_client: LiveAdisSoapClient | None = None,
        *,
        ttl_seconds: int | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.local_client = local_client
        self.live_client = live_client
        self.ttl_seconds = int(ttl_seconds) if ttl_seconds is not None else None
        self._now_fn = now_fn

    def lookup(
        self,
        *,
        dic: str,
        ico: str | None = None,
        account: str | None = None,
        now_utc: datetime | None = None,
        ttl_seconds: int | None = None,
    ) -> dict[str, Any] | None:
        eff_ttl = ttl_seconds if ttl_seconds is not None else self.ttl_seconds
        eff_now = now_utc if now_utc is not None else (self._now_fn() if self._now_fn is not None else None)
        rec = self.local_client.lookup(dic=dic, ico=ico, account=account, now_utc=eff_now, ttl_seconds=eff_ttl)
        if rec is not None and rec.get("stav") == "OK" and not rec.get("expired"):
            return rec
        if self.live_client is not None:
            try:
                live_rec = self.live_client.lookup(dic=dic, ico=ico, account=account, now_utc=eff_now, ttl_seconds=eff_ttl)
            except TypeError:
                live_rec = self.live_client.lookup(dic=dic, ico=ico, account=account)
            if live_rec is not None:
                return live_rec
        if rec is not None and rec.get("expired"):
            expired_out = dict(rec)
            expired_out["live_refresh_failed"] = self.live_client is not None
            return expired_out
        return None


def load_trusted_suppliers_into_client(
    client: LocalAdisRegistryClient,
    json_path: Path | str | None = DEFAULT_TRUSTED_SUPPLIERS_JSON,
) -> int:
    """Načte ověřené dodavatele z lokálního JSON registru (`/etc/polarita-mail-ocr/doveryhodni-dodavatele.json`).

    Záznamy bez platného `checked_at_utc` zůstávají označené bez časového razítka, takže při TTL kontrole
    vynutí čerstvý živý dotaz do ADIS nebo fail-closed ruční ověření.
    """
    if json_path is None:
        return 0
    path = Path(json_path)
    if not path.is_file():
        return 0
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0
    entries: Iterable[Mapping[str, Any]]
    if isinstance(raw, Mapping):
        if isinstance(raw.get("dodavatele"), list):
            entries = raw["dodavatele"]
        else:
            entries = [v for v in raw.values() if isinstance(v, Mapping)]
    elif isinstance(raw, list):
        entries = [v for v in raw if isinstance(v, Mapping)]
    else:
        return 0
    count = 0
    for rec in entries:
        dic_val = str(rec.get("dic") or "").strip()
        ico_val = str(rec.get("ico") or "").strip()
        if not dic_val and not ico_val:
            continue
        checked_at = rec.get("checked_at_utc") or rec.get("verified_at_utc") or None
        source = str(rec.get("source") or rec.get("zdroj") or "trusted_suppliers_json").strip()
        client.register_record(
            dic=dic_val or f"CZ{normalize_ico(ico_val)}",
            ico=ico_val,
            nespolehlivy_platce=rec.get("nespolehlivy_platce", False),
            zverejnene_ucty=rec.get("zverejnene_ucty") or (),
            platce_dph=bool(rec.get("platce_dph", True)),
            stav=str(rec.get("stav", "OK")),
            source=source,
            checked_at_utc=checked_at,
        )
        count += 1
    return count


def build_demo_adis_client(
    *,
    ttl_seconds: int | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> LocalAdisRegistryClient:
    """Explicitní testovací/demo ADIS registr pro 20 vzorových faktur (NIKDY nepoužívat v produkci!)."""
    client = LocalAdisRegistryClient(ttl_seconds=ttl_seconds, now_fn=now_fn)
    checked_now = client._now_utc().isoformat()
    for inv in SAMPLE_20_INVOICES:
        gt = inv["ground_truth"]
        client.register_record(
            dic=gt["dodavatel_dic"],
            ico=gt["dodavatel_ico"],
            nespolehlivy_platce=False,
            zverejnene_ucty=[gt["dodavatel_ucet"]],
            platce_dph=True,
            stav="OK",
            source="test_fixture",
            checked_at_utc=checked_now,
        )
    return client


def build_adis_client(
    *,
    enable_live_adis: bool = True,
    trusted_suppliers_json: Path | str | None = DEFAULT_TRUSTED_SUPPLIERS_JSON,
    extra_registry_json: Path | str | None = None,
    ttl_seconds: int | None = None,
    live_client: LiveAdisSoapClient | None = None,
    include_demo_suppliers: bool = False,
    now_fn: Callable[[], datetime] | None = None,
) -> HybridAdisRegistryClient | LocalAdisRegistryClient:
    """Jednotná produkční továrna ADIS klienta sdílená mezi CLI ingestem i `polarita_info_posta`.

    Výchozí produkční registr neobsahuje žádné vzorové/demo dodavatele (`include_demo_suppliers=False`).
    """
    eff_ttl = int(ttl_seconds) if ttl_seconds is not None else get_default_adis_ttl_seconds()
    local_client = (
        build_demo_adis_client(ttl_seconds=eff_ttl, now_fn=now_fn)
        if include_demo_suppliers
        else LocalAdisRegistryClient(ttl_seconds=eff_ttl, now_fn=now_fn)
    )
    if trusted_suppliers_json is not None:
        load_trusted_suppliers_into_client(local_client, trusted_suppliers_json)
    if extra_registry_json is not None:
        load_trusted_suppliers_into_client(local_client, extra_registry_json)
    if enable_live_adis:
        eff_live = live_client if live_client is not None else LiveAdisSoapClient(ttl_seconds=eff_ttl, now_fn=now_fn)
        return HybridAdisRegistryClient(
            local_client=local_client,
            live_client=eff_live,
            ttl_seconds=eff_ttl,
            now_fn=now_fn,
        )
    return local_client


def _default_adis_client(
    *,
    trusted_suppliers_json: Path | str | None = DEFAULT_TRUSTED_SUPPLIERS_JSON,
    ttl_seconds: int | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> LocalAdisRegistryClient:
    """Výchozí produkční lokální `ADIS` registr (BEZ vzorových/demo položek — pouze ověřený JSON overlay)."""
    client = LocalAdisRegistryClient(ttl_seconds=ttl_seconds, now_fn=now_fn)
    load_trusted_suppliers_into_client(client, trusted_suppliers_json)
    return client


def check_adis_reliability(
    invoice_or_extracted: Mapping[str, Any],
    *,
    adis_client: Any = None,
    unpublished_account_limit_czk: Decimal = ZAKONNY_LIMIT_NEZVEREJNENY_UCET_CZK,
    strict_unpublished_account: bool = False,
    ttl_seconds: int | None = None,
    now_utc: datetime | None = None,
    fx_rates: Mapping[str, Any] | None = None,
    cnb_fetcher: Callable[[str | None], Mapping[str, Any]] | None = None,
    allow_live_fx: bool = True,
) -> dict[str, Any]:
    """Ověří v `ADIS`, zda dodavatel není nespolehlivý plátce, zda je účet zveřejněný (s převodem měny na CZK) a zda záznam neexpiroval."""
    fields, _ = _unwrap_fields(invoice_or_extracted)
    dic = normalize_dic(fields.get("dodavatel_dic"))
    ico = normalize_ico(fields.get("dodavatel_ico"))
    account = normalize_bank_account(fields.get("dodavatel_ucet"))
    gross_amount = parse_czech_decimal(fields.get("celkem_s_dph", "0"))
    currency = _normalize_currency(str(fields.get("mena") or "CZK"))
    fx_date = str(fields.get("duzp") or fields.get("datum_vystaveni") or "").strip() or None
    limit = parse_czech_decimal(unpublished_account_limit_czk)
    eff_now = (
        (now_utc.astimezone(timezone.utc) if now_utc.tzinfo else now_utc.replace(tzinfo=timezone.utc))
        if now_utc is not None
        else datetime.now(timezone.utc)
    )
    eff_ttl = int(ttl_seconds) if ttl_seconds is not None else get_default_adis_ttl_seconds()

    client = adis_client if adis_client is not None else build_adis_client(enable_live_adis=True, ttl_seconds=eff_ttl)
    if hasattr(client, "lookup") and callable(client.lookup):
        try:
            adis_resp = client.lookup(dic=dic, ico=ico, account=account, now_utc=eff_now, ttl_seconds=eff_ttl)
        except TypeError:
            adis_resp = client.lookup(dic=dic, ico=ico, account=account)
    elif callable(client):
        adis_resp = client(dic=dic, ico=ico, account=account)
    else:
        raise TypeError("adis_client musí implementovat metodu lookup(...) nebo být volatelný.")

    if not isinstance(adis_resp, Mapping):
        return {
            "ok": False,
            "http_status": int(HTTPStatus.UNPROCESSABLE_ENTITY.value),
            "error_code": "ADIS_NEDOSTUPNY",
            "message": f"Registr ADIS nevrátil platnou odpověď pro DIČ '{dic}' (fail-closed).",
            "currency": currency,
            "original_amount": gross_amount,
            "requires_manual_verification": True,
            "adis_response": adis_resp,
        }

    adis_source = str(adis_resp.get("source") or adis_resp.get("zdroj") or "unknown").strip()
    adis_checked_at = str(adis_resp.get("checked_at_utc") or "").strip()
    is_expired = bool(adis_resp.get("expired")) or adis_resp.get("stav") == "EXPIRED"
    if not is_expired:
        if adis_checked_at:
            exp_flag, _, norm_checked = _evaluate_adis_ttl(adis_checked_at, now_utc=eff_now, ttl_seconds=eff_ttl)
            adis_checked_at = norm_checked
            is_expired = exp_flag
        elif adis_resp.get("stav") == "OK":
            # Záznam bez časového razítka `checked_at_utc` je vždy fail-closed expirovaný (N18).
            is_expired = True

    if is_expired:
        return {
            "ok": False,
            "http_status": int(HTTPStatus.UNPROCESSABLE_ENTITY.value),
            "error_code": "ADIS_EXPIROVANO",
            "message": (
                f"Lokální ADIS záznam pro DIČ '{dic}' (zdroj '{adis_source}', ověřeno '{adis_checked_at or 'neznámo'}') "
                f"expiroval nad TTL {eff_ttl} s a nelze jej obnovit — vyžadováno ruční ověření (fail-closed)."
            ),
            "source": adis_source,
            "checked_at_utc": adis_checked_at,
            "currency": currency,
            "original_amount": gross_amount,
            "requires_manual_verification": True,
            "adis_response": dict(adis_resp),
        }

    if adis_resp.get("stav") != "OK":
        return {
            "ok": False,
            "http_status": int(HTTPStatus.UNPROCESSABLE_ENTITY.value),
            "error_code": "ADIS_NEDOSTUPNY",
            "message": f"Registr ADIS nevrátil platnou odpověď pro DIČ '{dic}' (fail-closed).",
            "source": adis_source,
            "checked_at_utc": adis_checked_at,
            "currency": currency,
            "original_amount": gross_amount,
            "requires_manual_verification": True,
            "adis_response": dict(adis_resp),
        }

    unreliable = adis_resp.get("nespolehlivy_platce")
    if unreliable is None or not isinstance(unreliable, bool):
        return {
            "ok": False,
            "http_status": int(HTTPStatus.UNPROCESSABLE_ENTITY.value),
            "error_code": "ADIS_NEDOSTUPNY",
            "message": "Stav spolehlivosti plátce v ADIS není jednoznačně znám (fail-closed).",
            "source": adis_source,
            "checked_at_utc": adis_checked_at,
            "currency": currency,
            "original_amount": gross_amount,
            "requires_manual_verification": True,
            "adis_response": dict(adis_resp),
        }

    if unreliable is True:
        return {
            "ok": False,
            "http_status": int(HTTPStatus.UNPROCESSABLE_ENTITY.value),
            "error_code": "ADIS_NESPOLEHLIVY_PLATCE",
            "message": f"Dodavatel {dic} je v registru ADIS označen jako nespolehlivý plátce DPH.",
            "source": adis_source,
            "checked_at_utc": adis_checked_at,
            "currency": currency,
            "original_amount": gross_amount,
            "adis_response": dict(adis_resp),
        }

    is_vat_payer = bool(adis_resp.get("platce_dph", True))
    if "ucet_zverejnen" in adis_resp:
        account_published = bool(adis_resp["ucet_zverejnen"])
    else:
        published_set = {normalize_bank_account(u) for u in adis_resp.get("zverejnene_ucty", [])}
        account_published = bool(account) and account in published_set

    eff_fx_rates = dict(fx_rates) if fx_rates else {}
    if currency != "CZK" and not any(_normalize_currency(str(k)) == currency for k in eff_fx_rates):
        doc_fx = fields.get("fx_rate_czk") or fields.get("kurz_czk")
        if doc_fx not in (None, ""):
            try:
                cand_doc_fx = Decimal(str(doc_fx).replace(",", "."))
                if cand_doc_fx > 0:
                    eff_fx_rates[currency] = cand_doc_fx
            except InvalidOperation:
                pass

    fx_info = convert_amount_to_czk(
        gross_amount,
        currency,
        fx_rates=eff_fx_rates or None,
        fx_date=fx_date,
        cnb_fetcher=cnb_fetcher,
        allow_live_fx=allow_live_fx if (currency != "CZK" and is_vat_payer and not account_published) else False,
    )
    amount_czk: Decimal | None = fx_info["amount_czk"]

    warnings: list[str] = []
    if is_vat_payer and not account_published:
        if strict_unpublished_account:
            return {
                "ok": False,
                "http_status": int(HTTPStatus.UNPROCESSABLE_ENTITY.value),
                "error_code": "ADIS_NEZVEREJNENY_UCET",
                "message": (
                    f"Bankovní účet '{account}' dodavatele '{dic}' není zveřejněn v ADIS "
                    f"(zapnut přísný režim; částka {gross_amount} {currency})."
                ),
                "source": adis_source,
                "checked_at_utc": adis_checked_at,
                "currency": currency,
                "original_amount": gross_amount,
                "amount_czk": amount_czk,
                "fx_rate": fx_info.get("fx_rate"),
                "fx_source": fx_info.get("fx_source"),
                "adis_response": dict(adis_resp),
            }
        if not fx_info["ok"] or amount_czk is None:
            return {
                "ok": False,
                "http_status": int(HTTPStatus.UNPROCESSABLE_ENTITY.value),
                "error_code": "ADIS_CHYBI_KURZ_MENY",
                "message": (
                    f"Účet '{account}' dodavatele '{dic}' není zveřejněn v ADIS a pro měnu '{currency}' "
                    f"není dostupný směnný kurz pro přepočet na CZK limit {limit} Kč — vyžadováno ruční ověření (fail-closed)."
                ),
                "source": adis_source,
                "checked_at_utc": adis_checked_at,
                "currency": currency,
                "original_amount": gross_amount,
                "amount_czk": None,
                "fx_rate": None,
                "fx_source": fx_info.get("fx_source"),
                "requires_manual_verification": True,
                "adis_response": dict(adis_resp),
            }
        if amount_czk > limit:
            fx_desc = f" ({gross_amount} {currency} @ {fx_info['fx_rate']} = {amount_czk} CZK)" if currency != "CZK" else f" ({amount_czk} Kč)"
            return {
                "ok": False,
                "http_status": int(HTTPStatus.UNPROCESSABLE_ENTITY.value),
                "error_code": "ADIS_NEZVEREJNENY_UCET",
                "message": (
                    f"Bankovní účet '{account}' dodavatele '{dic}' není zveřejněn v ADIS "
                    f"(částka{fx_desc} překračuje zákonný limit {limit} Kč)."
                ),
                "source": adis_source,
                "checked_at_utc": adis_checked_at,
                "currency": currency,
                "original_amount": gross_amount,
                "amount_czk": amount_czk,
                "fx_rate": fx_info.get("fx_rate"),
                "fx_source": fx_info.get("fx_source"),
                "adis_response": dict(adis_resp),
            }
        fx_warn = f" ({gross_amount} {currency} = {amount_czk} CZK)" if currency != "CZK" else f" {amount_czk} Kč"
        warnings.append(
            f"ADIS_UCET_NEZVEREJNEN_POD_LIMIT: účet '{account}' není v ADIS zveřejněn, částka{fx_warn} <= {limit} Kč."
        )

    return {
        "ok": True,
        "http_status": int(HTTPStatus.OK.value),
        "dic": dic,
        "ico": ico,
        "account": account,
        "nespolehlivy_platce": False,
        "ucet_zverejnen": account_published,
        "source": adis_source,
        "checked_at_utc": adis_checked_at,
        "currency": currency,
        "original_amount": gross_amount,
        "amount_czk": amount_czk,
        "fx_rate": fx_info.get("fx_rate"),
        "fx_source": fx_info.get("fx_source"),
        "warnings": warnings,
        "adis_response": dict(adis_resp),
    }


def _check_arithmetic(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Ověří řádkovou i hlavičkovou aritmetiku faktury v přesném typu `Decimal`."""
    polozky = fields.get("polozky")
    if not isinstance(polozky, Sequence) or isinstance(polozky, (str, bytes)) or len(polozky) == 0:
        return {
            "ok": False,
            "http_status": int(HTTPStatus.UNPROCESSABLE_ENTITY.value),
            "error_code": "CHYBA_ARITMETIKY",
            "message": "Faktura neobsahuje žádné vyčtené položky (`polozky`).",
        }

    try:
        header_net = parse_czech_decimal(fields["celkem_bez_dph"])
        header_vat = parse_czech_decimal(fields["dph_celkem"])
        header_gross = parse_czech_decimal(fields["celkem_s_dph"])
    except (KeyError, ValueError) as exc:
        return {
            "ok": False,
            "http_status": int(HTTPStatus.UNPROCESSABLE_ENTITY.value),
            "error_code": "CHYBA_ARITMETIKY",
            "message": f"Neplatné součtové částky hlavičky: {exc}",
        }

    rows_net_sum = Decimal("0.00")
    rows_vat_sum = Decimal("0.00")
    rows_gross_sum = Decimal("0.00")

    for idx, item in enumerate(polozky):
        try:
            qty = parse_czech_quantity(item["mnozstvi"])
            unit_price = parse_czech_decimal(item["cena_za_jednotku"])
            row_net = parse_czech_decimal(item["celkem_bez_dph"])
            row_vat = parse_czech_decimal(item["dph"])
            row_gross = parse_czech_decimal(item["celkem_s_dph"])
        except (KeyError, ValueError, TypeError) as exc:
            return {
                "ok": False,
                "http_status": int(HTTPStatus.UNPROCESSABLE_ENTITY.value),
                "error_code": "CHYBA_ARITMETIKY",
                "message": f"Chybná číselná hodnota na řádku {idx + 1}: {exc}",
            }

        expected_row_net = (qty * unit_price).quantize(CENT_QUANT, rounding=ROUND_HALF_UP)
        if abs(expected_row_net - row_net) > CENT_QUANT:
            return {
                "ok": False,
                "http_status": int(HTTPStatus.UNPROCESSABLE_ENTITY.value),
                "error_code": "CHYBA_ARITMETIKY",
                "message": (
                    f"Řádek {idx + 1}: množství ({qty}) * cena ({unit_price}) = {expected_row_net} "
                    f"!= celkem_bez_dph ({row_net})."
                ),
            }
        if row_net + row_vat != row_gross:
            return {
                "ok": False,
                "http_status": int(HTTPStatus.UNPROCESSABLE_ENTITY.value),
                "error_code": "CHYBA_ARITMETIKY",
                "message": f"Řádek {idx + 1}: bez DPH ({row_net}) + DPH ({row_vat}) != s DPH ({row_gross}).",
            }
        rows_net_sum += row_net
        rows_vat_sum += row_vat
        rows_gross_sum += row_gross

    rounding_adj = Decimal("0.00")
    if fields.get("zaokrouhleni") not in (None, ""):
        try:
            cand_round = parse_czech_decimal(fields["zaokrouhleni"])
            if abs(cand_round) < Decimal("1.00"):
                rounding_adj = cand_round
        except ValueError:
            rounding_adj = Decimal("0.00")

    if rows_net_sum != header_net:
        return {
            "ok": False,
            "http_status": int(HTTPStatus.UNPROCESSABLE_ENTITY.value),
            "error_code": "CHYBA_ARITMETIKY",
            "message": f"Součet řádků bez DPH ({rows_net_sum}) != hlavička celkem_bez_dph ({header_net}).",
        }
    if header_net + header_vat + rounding_adj != header_gross:
        return {
            "ok": False,
            "http_status": int(HTTPStatus.UNPROCESSABLE_ENTITY.value),
            "error_code": "CHYBA_ARITMETIKY",
            "message": f"Hlavička bez DPH ({header_net}) + DPH ({header_vat}) != celkem_s_dph ({header_gross}).",
        }
    if rows_vat_sum != header_vat or (rows_gross_sum + rounding_adj) != header_gross:
        return {
            "ok": False,
            "http_status": int(HTTPStatus.UNPROCESSABLE_ENTITY.value),
            "error_code": "CHYBA_ARITMETIKY",
            "message": (
                f"Součet DPH/brutto řádků ({rows_vat_sum} / {rows_gross_sum}) "
                f"nesouhlasí s hlavičkou ({header_vat} / {header_gross})."
            ),
        }

    return {
        "ok": True,
        "http_status": int(HTTPStatus.OK.value),
        "celkem_bez_dph": header_net,
        "dph_celkem": header_vat,
        "celkem_s_dph": header_gross,
        "zaokrouhleni": rounding_adj,
    }


def validate_invoice_hard_guards(
    invoice_or_extracted: Mapping[str, Any],
    *,
    adis_client: Any = None,
    allowed_psc: Iterable[str] = ALLOWED_COMPANY_PSC,
    unpublished_account_limit_czk: Decimal = ZAKONNY_LIMIT_NEZVEREJNENY_UCET_CZK,
    strict_unpublished_account: bool = False,
    allow_proforma: bool = False,
    ttl_seconds: int | None = None,
    now_utc: datetime | None = None,
    fx_rates: Mapping[str, Any] | None = None,
    cnb_fetcher: Callable[[str | None], Mapping[str, Any]] | None = None,
    allow_live_fx: bool = True,
) -> dict[str, Any]:
    """Spustí všechny tvrdé pojistky M-19: odběratele, povinná pole, IČO mod-11, aritmetiku, proformu i `ADIS`."""
    fields, source_bbox = _unwrap_fields(invoice_or_extracted)
    is_proforma = bool(fields.get("is_proforma")) or str(fields.get("cislo_faktury") or "").upper().startswith("PROFORMA")

    # Přednostní tvrdá pojistka proti soukromým / cizím dokladům (např. osobní jméno nebo cizí PSČ bez firemního IČO).
    obs_cust_name = str(fields.get("odberatel_nazev") or "").strip()
    obs_cust_psc = normalize_psc(fields.get("odberatel_psc"))
    obs_cust_ico = normalize_ico(fields.get("odberatel_ico"))
    allowed_set = frozenset(normalize_psc(p) for p in allowed_psc)
    if (
        (obs_cust_name and "polarita" not in obs_cust_name.lower())
        or (obs_cust_psc and obs_cust_psc not in allowed_set)
        or (obs_cust_ico and obs_cust_ico != COMPANY_ICO)
    ):
        early_cust = check_customer_identity(
            fields,
            allowed_psc=allowed_psc,
            allow_missing_dic_for_proforma=allow_proforma,
        )
        if not early_cust["ok"]:
            return early_cust

    if is_proforma and not allow_proforma:
        return {
            "ok": False,
            "http_status": int(HTTPStatus.UNPROCESSABLE_ENTITY.value),
            "error_code": "PROFORMA_NENI_DANOVY_DOKLAD",
            "message": "Dokument je zálohová / proforma faktura a nesmí vstoupit jako řádný daňový doklad pro odpočet DPH.",
            "is_proforma": True,
        }

    optional_for_proforma = {"duzp", "odberatel_dic"} if (is_proforma and allow_proforma) else set()
    missing = [
        name
        for name in MANDATORY_FIELDS
        if name not in optional_for_proforma and (name not in fields or fields[name] in ("", None))
    ]
    if not fields.get("polozky"):
        missing.append("polozky")
    if missing:
        return {
            "ok": False,
            "http_status": int(HTTPStatus.UNPROCESSABLE_ENTITY.value),
            "error_code": "CHYBI_POVINNA_POLE",
            "message": f"Chybí povinná pole faktury: {', '.join(missing)}.",
            "missing_fields": missing,
        }

    customer_res = check_customer_identity(
        fields,
        allowed_psc=allowed_psc,
        allow_missing_dic_for_proforma=bool(is_proforma and allow_proforma),
    )
    if not customer_res["ok"]:
        return customer_res

    supplier_ico = normalize_ico(fields.get("dodavatel_ico"))
    if not validate_czech_ico(supplier_ico):
        return {
            "ok": False,
            "http_status": int(HTTPStatus.UNPROCESSABLE_ENTITY.value),
            "error_code": "CHYBNE_ICO_DODAVATELE",
            "message": f"IČO dodavatele '{supplier_ico}' neprošlo kontrolou modulo 11.",
        }

    supplier_dic = normalize_dic(fields.get("dodavatel_dic"))
    if supplier_dic.startswith("CZ") and supplier_dic[2:] != supplier_ico:
        return {
            "ok": False,
            "http_status": int(HTTPStatus.UNPROCESSABLE_ENTITY.value),
            "error_code": "CHYBNE_ICO_DODAVATELE",
            "message": f"DIČ dodavatele '{supplier_dic}' neodpovídá IČO '{supplier_ico}'.",
        }

    arith_res = _check_arithmetic(fields)
    if not arith_res["ok"]:
        return arith_res

    adis_res = check_adis_reliability(
        fields,
        adis_client=adis_client,
        unpublished_account_limit_czk=unpublished_account_limit_czk,
        strict_unpublished_account=strict_unpublished_account,
        ttl_seconds=ttl_seconds,
        now_utc=now_utc,
        fx_rates=fx_rates,
        cnb_fetcher=cnb_fetcher,
        allow_live_fx=allow_live_fx,
    )
    if not adis_res["ok"]:
        return adis_res

    warnings = list(adis_res.get("warnings") or [])
    if is_proforma:
        warnings.append("PROFORMA_NENI_DANOVY_DOKLAD: Zálohová faktura / proforma není daňovým dokladem pro odpočet DPH.")

    return {
        "ok": True,
        "http_status": int(HTTPStatus.OK.value),
        "error_code": None,
        "is_proforma": is_proforma,
        "typ_dokladu": "proforma" if is_proforma else "danovy_doklad",
        "message": (
            "Proforma / zálohová výzva prošla kontrolou odběratele, IČO, aritmetiky a ADIS (bez nároku na odpočet DPH)."
            if is_proforma
            else "Všechny tvrdé pojistky M-19 (odběratel, IČO mod-11, aritmetika, ADIS) prošly."
        ),
        "checks": {
            "customer": customer_res,
            "supplier_ico_mod11": True,
            "arithmetic": arith_res,
            "adis": adis_res,
            "bbox_fields_count": len(source_bbox),
        },
        "warnings": warnings,
    }


def _sanitize_xml_text(value: Any) -> str:
    """Odstraní neplatné XML 1.0 řídicí znaky před serializací."""
    return _XML_INVALID_CTRL_RE.sub("", str(value))


def _add_xml_text(parent: ET.Element, tag: str, text: Any, attrib: Mapping[str, str] | None = None) -> ET.Element:
    """Přidá XML poduzel s bezpečně nastaveným a sanitizovaným textem."""
    clean_attrib = {k: _sanitize_xml_text(v) for k, v in attrib.items()} if attrib else {}
    elem = ET.SubElement(parent, tag, clean_attrib)
    elem.text = _sanitize_xml_text(text)
    return elem


def export_uol_xml(
    invoice_or_extracted: Mapping[str, Any],
    *,
    validation_result: Mapping[str, Any] | None = None,
    adis_client: Any = None,
    prepared_by: str = OWNER_UCETNI_PID,
) -> dict[str, Any]:
    """Vygeneruje čistou ISDOC-kompatibilní UTF-8 XML předávku pro `ORG-UOL`, ověřenou přes `ET.fromstring` + SHA-256."""
    fields, _ = _unwrap_fields(invoice_or_extracted)
    is_proforma = bool(fields.get("is_proforma")) or str(fields.get("cislo_faktury") or "").upper().startswith("PROFORMA")
    val = (
        dict(validation_result)
        if validation_result is not None
        else validate_invoice_hard_guards(fields, adis_client=adis_client, allow_proforma=is_proforma)
    )
    if not val.get("ok"):
        raise ValueError(
            f"XML předávku pro {TARGET_ACCOUNTING_ORG} nelze vytvořit — tvrdá pojistka selhala: "
            f"{val.get('error_code')} ({val.get('message')})"
        )

    ET.register_namespace("", ISDOC_NAMESPACE)
    root = ET.Element(f"{{{ISDOC_NAMESPACE}}}Invoice", {"version": "6.0.1"})

    inv_id = str(fields["cislo_faktury"])
    det_uuid = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"polarita.cz:{inv_id}:{fields['dodavatel_ico']}"))

    _add_xml_text(root, f"{{{ISDOC_NAMESPACE}}}DocumentType", "4" if is_proforma else "1")
    _add_xml_text(root, f"{{{ISDOC_NAMESPACE}}}ID", inv_id)
    _add_xml_text(root, f"{{{ISDOC_NAMESPACE}}}UUID", det_uuid)
    _add_xml_text(root, f"{{{ISDOC_NAMESPACE}}}IssuingSystem", f"{RELEASE_TAG} M-19 OCR")
    _add_xml_text(root, f"{{{ISDOC_NAMESPACE}}}IssueDate", fields["datum_vystaveni"])
    if not is_proforma and fields.get("duzp"):
        _add_xml_text(root, f"{{{ISDOC_NAMESPACE}}}TaxPointDate", fields["duzp"])
    _add_xml_text(root, f"{{{ISDOC_NAMESPACE}}}VATApplicable", "false" if is_proforma else "true")
    note_txt = (
        f"PROFORMA / ZALOHOVA VYZVA — NEJEDNA SE O DANOVY DOKLAD PRO ODPOCET DPH. "
        f"Pripraveno roli {prepared_by} pro {TARGET_ACCOUNTING_ORG}; prikaz k platbe pouze pres Decisions {APPROVER_JEDNATEL_PID}."
        if is_proforma
        else f"Predavka pripravena roli {prepared_by} pro {TARGET_ACCOUNTING_ORG}; prikaz k platbe pouze pres Decisions {APPROVER_JEDNATEL_PID}."
    )
    _add_xml_text(root, f"{{{ISDOC_NAMESPACE}}}Note", note_txt)
    doc_curr = _normalize_currency(str(fields["mena"]))
    doc_fx_rate: Decimal | None = None
    if doc_curr != "CZK" and fields.get("fx_rate_czk") not in (None, ""):
        try:
            cand_fx = Decimal(str(fields["fx_rate_czk"]).replace(",", "."))
            if cand_fx > 0:
                doc_fx_rate = cand_fx
        except InvalidOperation:
            doc_fx_rate = None

    if doc_curr != "CZK" and doc_fx_rate is not None:
        _add_xml_text(root, f"{{{ISDOC_NAMESPACE}}}LocalCurrencyCode", "CZK")
        _add_xml_text(root, f"{{{ISDOC_NAMESPACE}}}ForeignCurrencyCode", doc_curr)
        _add_xml_text(root, f"{{{ISDOC_NAMESPACE}}}CurrRate", str(doc_fx_rate))
        _add_xml_text(root, f"{{{ISDOC_NAMESPACE}}}RefCurrRate", "1")
    else:
        _add_xml_text(root, f"{{{ISDOC_NAMESPACE}}}LocalCurrencyCode", doc_curr)

    # Dodavatel
    sup_party = ET.SubElement(root, f"{{{ISDOC_NAMESPACE}}}AccountingSupplierParty")
    sup_inner = ET.SubElement(sup_party, f"{{{ISDOC_NAMESPACE}}}Party")
    sup_ident = ET.SubElement(sup_inner, f"{{{ISDOC_NAMESPACE}}}PartyIdentification")
    _add_xml_text(sup_ident, f"{{{ISDOC_NAMESPACE}}}ID", normalize_ico(fields["dodavatel_ico"]))
    sup_name_el = ET.SubElement(sup_inner, f"{{{ISDOC_NAMESPACE}}}PartyName")
    _add_xml_text(sup_name_el, f"{{{ISDOC_NAMESPACE}}}Name", fields.get("dodavatel_nazev") or f"Dodavatel {fields['dodavatel_ico']}")
    sup_tax = ET.SubElement(sup_inner, f"{{{ISDOC_NAMESPACE}}}PartyTaxScheme")
    _add_xml_text(sup_tax, f"{{{ISDOC_NAMESPACE}}}CompanyID", normalize_dic(fields["dodavatel_dic"]))
    _add_xml_text(sup_tax, f"{{{ISDOC_NAMESPACE}}}TaxScheme", "VAT")

    # Odběratel
    cust_party = ET.SubElement(root, f"{{{ISDOC_NAMESPACE}}}AccountingCustomerParty")
    cust_inner = ET.SubElement(cust_party, f"{{{ISDOC_NAMESPACE}}}Party")
    cust_ident = ET.SubElement(cust_inner, f"{{{ISDOC_NAMESPACE}}}PartyIdentification")
    _add_xml_text(cust_ident, f"{{{ISDOC_NAMESPACE}}}ID", normalize_ico(fields["odberatel_ico"]))
    cust_name_el = ET.SubElement(cust_inner, f"{{{ISDOC_NAMESPACE}}}PartyName")
    _add_xml_text(cust_name_el, f"{{{ISDOC_NAMESPACE}}}Name", COMPANY_NAME)
    cust_addr = ET.SubElement(cust_inner, f"{{{ISDOC_NAMESPACE}}}PostalAddress")
    _add_xml_text(cust_addr, f"{{{ISDOC_NAMESPACE}}}StreetName", "Na Folimance")
    _add_xml_text(cust_addr, f"{{{ISDOC_NAMESPACE}}}BuildingNumber", "2155/15")
    _add_xml_text(cust_addr, f"{{{ISDOC_NAMESPACE}}}CityName", "Praha 2")
    _add_xml_text(cust_addr, f"{{{ISDOC_NAMESPACE}}}PostalZone", normalize_psc(fields["odberatel_psc"]))
    cust_country = ET.SubElement(cust_addr, f"{{{ISDOC_NAMESPACE}}}Country")
    _add_xml_text(cust_country, f"{{{ISDOC_NAMESPACE}}}IdentificationCode", "CZ")
    cust_tax = ET.SubElement(cust_inner, f"{{{ISDOC_NAMESPACE}}}PartyTaxScheme")
    _add_xml_text(cust_tax, f"{{{ISDOC_NAMESPACE}}}CompanyID", normalize_dic(fields.get("odberatel_dic") or COMPANY_DIC))
    _add_xml_text(cust_tax, f"{{{ISDOC_NAMESPACE}}}TaxScheme", "VAT")

    # Řádky faktury a daňová rekapitulace
    lines_el = ET.SubElement(root, f"{{{ISDOC_NAMESPACE}}}InvoiceLines")
    vat_buckets: dict[Decimal, dict[str, Decimal]] = {}
    for line_idx, item in enumerate(fields["polozky"], 1):
        line_el = ET.SubElement(lines_el, f"{{{ISDOC_NAMESPACE}}}InvoiceLine")
        _add_xml_text(line_el, f"{{{ISDOC_NAMESPACE}}}ID", str(line_idx))
        _add_xml_text(
            line_el,
            f"{{{ISDOC_NAMESPACE}}}InvoicedQuantity",
            str(parse_czech_quantity(item["mnozstvi"])),
            {"unitCode": str(item.get("jednotka") or "ks")},
        )
        net_line = parse_czech_decimal(item["celkem_bez_dph"])
        vat_line = parse_czech_decimal(item["dph"])
        gross_line = parse_czech_decimal(item["celkem_s_dph"])
        vat_rate = parse_czech_quantity(item["sazba_dph"])
        unit_price_line = parse_czech_decimal(item["cena_za_jednotku"])

        if doc_curr != "CZK" and doc_fx_rate is not None:
            net_czk_line = (net_line * doc_fx_rate).quantize(CENT_QUANT, rounding=ROUND_HALF_UP)
            gross_czk_line = (gross_line * doc_fx_rate).quantize(CENT_QUANT, rounding=ROUND_HALF_UP)
            vat_czk_line = (gross_czk_line - net_czk_line).quantize(CENT_QUANT, rounding=ROUND_HALF_UP)
            up_czk_line = (unit_price_line * doc_fx_rate).quantize(CENT_QUANT, rounding=ROUND_HALF_UP)
            _add_xml_text(line_el, f"{{{ISDOC_NAMESPACE}}}LineExtensionAmount", str(net_czk_line))
            _add_xml_text(line_el, f"{{{ISDOC_NAMESPACE}}}LineExtensionAmountCurr", str(net_line))
            _add_xml_text(line_el, f"{{{ISDOC_NAMESPACE}}}LineExtensionAmountTaxInclusive", str(gross_czk_line))
            _add_xml_text(line_el, f"{{{ISDOC_NAMESPACE}}}LineExtensionAmountTaxInclusiveCurr", str(gross_line))
            _add_xml_text(line_el, f"{{{ISDOC_NAMESPACE}}}LineExtensionTaxAmount", str(vat_czk_line))
            _add_xml_text(line_el, f"{{{ISDOC_NAMESPACE}}}LineExtensionTaxAmountCurr", str(vat_line))
            _add_xml_text(line_el, f"{{{ISDOC_NAMESPACE}}}UnitPrice", str(up_czk_line))
            _add_xml_text(line_el, f"{{{ISDOC_NAMESPACE}}}UnitPriceCurr", str(unit_price_line))
        else:
            _add_xml_text(line_el, f"{{{ISDOC_NAMESPACE}}}LineExtensionAmount", str(net_line))
            _add_xml_text(line_el, f"{{{ISDOC_NAMESPACE}}}LineExtensionAmountTaxInclusive", str(gross_line))
            _add_xml_text(line_el, f"{{{ISDOC_NAMESPACE}}}LineExtensionTaxAmount", str(vat_line))
            _add_xml_text(line_el, f"{{{ISDOC_NAMESPACE}}}UnitPrice", str(unit_price_line))
        cls_tax = ET.SubElement(line_el, f"{{{ISDOC_NAMESPACE}}}ClassifiedTaxCategory")
        _add_xml_text(cls_tax, f"{{{ISDOC_NAMESPACE}}}Percent", str(vat_rate))
        _add_xml_text(cls_tax, f"{{{ISDOC_NAMESPACE}}}VATCalculationMethod", "0")
        item_el = ET.SubElement(line_el, f"{{{ISDOC_NAMESPACE}}}Item")
        _add_xml_text(item_el, f"{{{ISDOC_NAMESPACE}}}Description", str(item["nazev"]))

        bucket = vat_buckets.setdefault(vat_rate, {"net": Decimal("0.00"), "vat": Decimal("0.00"), "gross": Decimal("0.00")})
        bucket["net"] += net_line
        bucket["vat"] += vat_line
        bucket["gross"] += gross_line

    header_net_dec = parse_czech_decimal(fields["celkem_bez_dph"])
    header_vat_dec = parse_czech_decimal(fields["dph_celkem"])
    header_gross_dec = parse_czech_decimal(fields["celkem_s_dph"])

    tax_total = ET.SubElement(root, f"{{{ISDOC_NAMESPACE}}}TaxTotal")
    for rate in sorted(vat_buckets):
        sub = ET.SubElement(tax_total, f"{{{ISDOC_NAMESPACE}}}TaxSubTotal")
        if doc_curr != "CZK" and doc_fx_rate is not None:
            sub_net_czk = (vat_buckets[rate]["net"] * doc_fx_rate).quantize(CENT_QUANT, rounding=ROUND_HALF_UP)
            sub_gross_czk = (vat_buckets[rate]["gross"] * doc_fx_rate).quantize(CENT_QUANT, rounding=ROUND_HALF_UP)
            sub_vat_czk = (sub_gross_czk - sub_net_czk).quantize(CENT_QUANT, rounding=ROUND_HALF_UP)
            _add_xml_text(sub, f"{{{ISDOC_NAMESPACE}}}TaxableAmount", str(sub_net_czk))
            _add_xml_text(sub, f"{{{ISDOC_NAMESPACE}}}TaxableAmountCurr", str(vat_buckets[rate]["net"]))
            _add_xml_text(sub, f"{{{ISDOC_NAMESPACE}}}TaxAmount", str(sub_vat_czk))
            _add_xml_text(sub, f"{{{ISDOC_NAMESPACE}}}TaxAmountCurr", str(vat_buckets[rate]["vat"]))
            _add_xml_text(sub, f"{{{ISDOC_NAMESPACE}}}TaxInclusiveAmount", str(sub_gross_czk))
            _add_xml_text(sub, f"{{{ISDOC_NAMESPACE}}}TaxInclusiveAmountCurr", str(vat_buckets[rate]["gross"]))
        else:
            _add_xml_text(sub, f"{{{ISDOC_NAMESPACE}}}TaxableAmount", str(vat_buckets[rate]["net"]))
            _add_xml_text(sub, f"{{{ISDOC_NAMESPACE}}}TaxAmount", str(vat_buckets[rate]["vat"]))
            _add_xml_text(sub, f"{{{ISDOC_NAMESPACE}}}TaxInclusiveAmount", str(vat_buckets[rate]["gross"]))
        cat = ET.SubElement(sub, f"{{{ISDOC_NAMESPACE}}}TaxCategory")
        _add_xml_text(cat, f"{{{ISDOC_NAMESPACE}}}Percent", str(rate))
    if doc_curr != "CZK" and doc_fx_rate is not None:
        hdr_net_czk = (
            parse_czech_decimal(fields["celkem_bez_dph_czk"])
            if fields.get("celkem_bez_dph_czk") not in (None, "")
            else (header_net_dec * doc_fx_rate).quantize(CENT_QUANT, rounding=ROUND_HALF_UP)
        )
        hdr_gross_czk = (
            parse_czech_decimal(fields["celkem_s_dph_czk"])
            if fields.get("celkem_s_dph_czk") not in (None, "")
            else (header_gross_dec * doc_fx_rate).quantize(CENT_QUANT, rounding=ROUND_HALF_UP)
        )
        hdr_vat_czk = (
            parse_czech_decimal(fields["dph_celkem_czk"])
            if fields.get("dph_celkem_czk") not in (None, "")
            else (hdr_gross_czk - hdr_net_czk).quantize(CENT_QUANT, rounding=ROUND_HALF_UP)
        )
        _add_xml_text(tax_total, f"{{{ISDOC_NAMESPACE}}}TaxAmount", str(hdr_vat_czk))
        _add_xml_text(tax_total, f"{{{ISDOC_NAMESPACE}}}TaxAmountCurr", str(header_vat_dec))
    else:
        _add_xml_text(tax_total, f"{{{ISDOC_NAMESPACE}}}TaxAmount", str(header_vat_dec))

    monetary = ET.SubElement(root, f"{{{ISDOC_NAMESPACE}}}LegalMonetaryTotal")
    if doc_curr != "CZK" and doc_fx_rate is not None:
        _add_xml_text(monetary, f"{{{ISDOC_NAMESPACE}}}TaxExclusiveAmount", str(hdr_net_czk))
        _add_xml_text(monetary, f"{{{ISDOC_NAMESPACE}}}TaxExclusiveAmountCurr", str(header_net_dec))
        _add_xml_text(monetary, f"{{{ISDOC_NAMESPACE}}}TaxInclusiveAmount", str(hdr_gross_czk))
        _add_xml_text(monetary, f"{{{ISDOC_NAMESPACE}}}TaxInclusiveAmountCurr", str(header_gross_dec))
        _add_xml_text(monetary, f"{{{ISDOC_NAMESPACE}}}PayableAmount", str(hdr_gross_czk))
        _add_xml_text(monetary, f"{{{ISDOC_NAMESPACE}}}PayableAmountCurr", str(header_gross_dec))
    else:
        _add_xml_text(monetary, f"{{{ISDOC_NAMESPACE}}}TaxExclusiveAmount", str(header_net_dec))
        _add_xml_text(monetary, f"{{{ISDOC_NAMESPACE}}}TaxInclusiveAmount", str(header_gross_dec))
        _add_xml_text(monetary, f"{{{ISDOC_NAMESPACE}}}PayableAmount", str(header_gross_dec))

    pay_means = ET.SubElement(root, f"{{{ISDOC_NAMESPACE}}}PaymentMeans")
    payment = ET.SubElement(pay_means, f"{{{ISDOC_NAMESPACE}}}Payment")
    _add_xml_text(payment, f"{{{ISDOC_NAMESPACE}}}PaidAmount", str(parse_czech_decimal(fields["celkem_s_dph"])))
    _add_xml_text(payment, f"{{{ISDOC_NAMESPACE}}}PaymentMeansCode", "42")
    details = ET.SubElement(payment, f"{{{ISDOC_NAMESPACE}}}Details")
    _add_xml_text(details, f"{{{ISDOC_NAMESPACE}}}PaymentDueDate", fields["datum_splatnosti"])
    _add_xml_text(details, f"{{{ISDOC_NAMESPACE}}}ID", normalize_bank_account(fields["dodavatel_ucet"]))
    _add_xml_text(details, f"{{{ISDOC_NAMESPACE}}}VariableSymbol", str(fields["vs"]))

    ET.indent(root, space="  ")
    xml_bytes = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    # Povinná zpětná validace XML stromu přes xml.etree.ElementTree.fromstring.
    parsed_back = ET.fromstring(xml_bytes)
    if parsed_back.tag != f"{{{ISDOC_NAMESPACE}}}Invoice":
        raise ValueError("Vygenerované XML nemá kořenový element Invoice.")

    xml_str = xml_bytes.decode("utf-8")
    return {
        "ok": True,
        "format": ISDOC_FORMAT_TAG,
        "target_org": TARGET_ACCOUNTING_ORG,
        "prepared_by": prepared_by,
        "payment_executed": False,
        "xml": xml_str,
        "sha256": _sha256_hex(xml_bytes),
        "xml_valid": True,
    }


def _default_submit_decisions(
    proposal: Mapping[str, Any],
    *,
    brana_sock: Path | str = DEFAULT_BRANA_SOCK,
) -> dict[str, Any]:
    """Odešle návrh platebního příkazu do fronty `Decisions` přes `brana.sock` (`spisy.propose_stream_note`)."""
    sock_path = Path(brana_sock)
    agent_id = (os.environ.get("POLARITA_DECISIONS_AGENT_ID") or DEFAULT_DECISIONS_AGENT_ID).strip() or "3602"
    prepared_by_pid = str(proposal.get("prepared_by_pid") or proposal.get("prepared_by") or OWNER_UCETNI_PID)
    approver_pid = str(proposal.get("approver_pid") or proposal.get("approver") or APPROVER_JEDNATEL_PID)
    case_id = str(proposal.get("case_id") or "").strip()
    if not case_id:
        raise ValueError("Návrh do Decisions přes brana.sock (`spisy.propose_stream_note`) vyžaduje platný `case_id`.")
    invoice_id = str(proposal.get("invoice_id") or (proposal.get("diff") or {}).get("cislo_faktury") or "").strip()
    title = str(proposal.get("title") or f"Příkaz k úhradě faktury {invoice_id}").strip()
    if len(title) < 3:
        title = f"Návrh úhrady {invoice_id or 'faktury'}"
    title = title[:180]
    detail_payload = {
        "proposal_id": proposal.get("proposal_id"),
        "operation": proposal.get("operation", "INVOICE_PAYMENT_PROPOSAL"),
        "invoice_id": invoice_id,
        "prepared_by_pid": prepared_by_pid,
        "approver_pid": approver_pid,
        "target_accounting_org": proposal.get("target_accounting_org", TARGET_ACCOUNTING_ORG),
        "mutation_confirm": True,
        "uol_xml_sha256": proposal.get("uol_xml_sha256"),
        "diff": proposal.get("diff") or {},
    }
    detail = json.dumps(detail_payload, ensure_ascii=False, default=_json_default)[:1000]
    req = {
        "agent_id": agent_id,
        "app": "spisy",
        "action": "propose_stream_note",
        "args": {
            "case_id": case_id,
            "zdroj": "faktura",
            "titulek": title,
            "detail": detail,
            "validate_only": False,
            "prepared_by_pid": prepared_by_pid,
            "approver_pid": approver_pid,
        },
    }
    raw_req = (json.dumps(req, ensure_ascii=False, default=_json_default) + "\n").encode("utf-8")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(10.0)
        sock.connect(str(sock_path))
        sock.sendall(raw_req)
        chunks: list[bytes] = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
            if b"\n" in chunk:
                break
    raw_resp = b"".join(chunks).decode("utf-8", errors="replace").strip()
    if not raw_resp:
        raise RuntimeError("Prázdná odpověď z brana.sock pro spisy.propose_stream_note.")
    parsed = json.loads(raw_resp)
    if not isinstance(parsed, dict) or parsed.get("ok") is not True:
        err = parsed.get("error") if isinstance(parsed, dict) else raw_resp
        raise RuntimeError(f"Odeslání návrhu do Decisions přes brana.sock selhalo: {err}")
    return {
        "transport": "brana.sock",
        "agent_id": agent_id,
        "action": "spisy.propose_stream_note",
        "prepared_by_pid": prepared_by_pid,
        "approver_pid": approver_pid,
        "response": parsed,
    }


class InvoiceApprovalWorkflow:
    """Dvoustupňové 4-eyes schvalování přijatých faktur (věcné schválení vs. cashflow + Decisions 1001)."""

    def __init__(
        self,
        *,
        adis_client: Any = None,
        submit_decisions_fn: Callable[[Mapping[str, Any]], Any] | None = None,
        brana_sock: Path | str = DEFAULT_BRANA_SOCK,
        now_fn: Callable[[], datetime] | None = None,
        allowed_psc: Iterable[str] = ALLOWED_COMPANY_PSC,
        unpublished_account_limit_czk: Decimal = ZAKONNY_LIMIT_NEZVEREJNENY_UCET_CZK,
    ) -> None:
        self._adis_client = adis_client
        self._submit_decisions_fn = submit_decisions_fn
        self._brana_sock = brana_sock
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._allowed_psc = tuple(allowed_psc)
        self._unpublished_limit = parse_czech_decimal(unpublished_account_limit_czk)
        self._records: dict[str, dict[str, Any]] = {}
        self._seen_supplier_invoices: set[tuple[str, str]] = set()

    def _now_utc(self) -> datetime:
        dt = self._now_fn()
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)

    def register_invoice(
        self,
        invoice_or_raw: str | Mapping[str, Any],
        *,
        case_id: str | None = None,
    ) -> dict[str, Any]:
        """Vyčte fakturu (pokud je surová), spustí tvrdé pojistky a založí dvoustupňový záznam."""
        if isinstance(invoice_or_raw, str) or (
            isinstance(invoice_or_raw, Mapping) and ("pages" in invoice_or_raw or "blocks" in invoice_or_raw or "raw_text" in invoice_or_raw)
        ):
            extracted = extract_invoice_fields(invoice_or_raw)
        else:
            fields, bboxes = _unwrap_fields(invoice_or_raw)
            extracted = {"ok": True, "fields": fields, "source_bbox": bboxes, "missing_fields": []}

        fields = extracted["fields"]
        validation = validate_invoice_hard_guards(
            extracted,
            adis_client=self._adis_client,
            allowed_psc=self._allowed_psc,
            unpublished_account_limit_czk=self._unpublished_limit,
        )
        invoice_id = str(fields.get("cislo_faktury") or f"UNK-{uuid.uuid4().hex[:8].upper()}")
        supplier_ico = normalize_ico(fields.get("dodavatel_ico") or "")
        dup_key = (supplier_ico, invoice_id)
        if dup_key in self._seen_supplier_invoices or invoice_id in self._records:
            raise ValueError(
                f"Faktura '{invoice_id}' (IČO dodavatele '{supplier_ico}') je již registrována."
            )
        ts = _format_timestamps(self._now_utc())

        record: dict[str, Any] = {
            "invoice_id": invoice_id,
            "case_id": case_id,
            "fields": fields,
            "source_bbox": extracted.get("source_bbox") or {},
            "validation": validation,
            "blocked": not validation["ok"],
            "substantive_status": "cekajici",
            "liquidity_status": "neposouzeno",
            "deferred_until": None,
            "liquidity_note": "",
            "substantive_note": "",
            "uol_handover": None,
            "decisions_proposal": None,
            "payment_executed": False,
            "audit_log": [
                {
                    "event": "REGISTERED",
                    "ok": validation["ok"],
                    "error_code": validation.get("error_code"),
                    "timestamp": ts["timestamp_utc"],
                }
            ],
        }
        self._records[invoice_id] = record
        self._seen_supplier_invoices.add(dup_key)
        return record

    def get_record(self, invoice_id: str) -> dict[str, Any]:
        """Vrátí stavový záznam faktury."""
        if invoice_id not in self._records:
            raise KeyError(f"Neznámá faktura '{invoice_id}'.")
        return self._records[invoice_id]

    def set_substantive_approval(
        self,
        invoice_id: str,
        *,
        decision: str,
        actor_id: str = OWNER_UCETNI_PID,
        note: str = "",
    ) -> dict[str, Any]:
        """Nastaví 1. osu: věcné schválení (`schvalit_k_uhrade` / `zamitnout`)."""
        if decision not in {"schvalit_k_uhrade", "zamitnout"}:
            raise ValueError(f"Neplatné věcné rozhodnutí '{decision}'.")
        rec = self.get_record(invoice_id)
        if rec["blocked"]:
            return {
                "ok": False,
                "http_status": int(HTTPStatus.UNPROCESSABLE_ENTITY.value),
                "error_code": rec["validation"].get("error_code") or "INVOICE_BLOCKED",
                "message": "Zablokovanou fakturu nelze věcně schválit.",
                "payment_executed": False,
            }
        rec["substantive_status"] = decision
        rec["substantive_note"] = note
        rec["audit_log"].append(
            {
                "event": "SUBSTANTIVE_DECISION",
                "decision": decision,
                "actor_id": actor_id,
                "note": note,
                "timestamp": _format_timestamps(self._now_utc())["timestamp_utc"],
            }
        )
        return {
            "ok": True,
            "http_status": int(HTTPStatus.OK.value),
            "invoice_id": invoice_id,
            "substantive_status": rec["substantive_status"],
            "liquidity_status": rec["liquidity_status"],
            "payment_executed": False,
        }

    def set_liquidity_decision(
        self,
        invoice_id: str,
        *,
        decision: str,
        actor_id: str = OWNER_UCETNI_PID,
        deferred_until: str | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        """Nastaví 2. osu: řízení likvidity (`uvolnit_k_uhrade` / `odlozit_kvuli_cashflow`)."""
        if decision not in {"uvolnit_k_uhrade", "odlozit_kvuli_cashflow"}:
            raise ValueError(f"Neplatné rozhodnutí o likviditě '{decision}'.")
        rec = self.get_record(invoice_id)
        if rec["blocked"]:
            return {
                "ok": False,
                "http_status": int(HTTPStatus.UNPROCESSABLE_ENTITY.value),
                "error_code": rec["validation"].get("error_code") or "INVOICE_BLOCKED",
                "message": "Zablokovanou fakturu nelze uvolnit v řízení likvidity.",
                "payment_executed": False,
            }
        parsed_until = parse_czech_date(deferred_until) if deferred_until else None
        rec["liquidity_status"] = decision
        rec["deferred_until"] = parsed_until if decision == "odlozit_kvuli_cashflow" else None
        rec["liquidity_note"] = note
        rec["audit_log"].append(
            {
                "event": "LIQUIDITY_DECISION",
                "decision": decision,
                "actor_id": actor_id,
                "deferred_until": rec["deferred_until"],
                "note": note,
                "timestamp": _format_timestamps(self._now_utc())["timestamp_utc"],
            }
        )
        return {
            "ok": True,
            "http_status": int(HTTPStatus.OK.value),
            "invoice_id": invoice_id,
            "substantive_status": rec["substantive_status"],
            "liquidity_status": rec["liquidity_status"],
            "deferred_until": rec["deferred_until"],
            "payment_executed": False,
        }

    def prepare_uol_handover(
        self,
        invoice_id: str,
        *,
        actor_id: str = OWNER_UCETNI_PID,
    ) -> dict[str, Any]:
        """Role `3601` připraví čistou validní XML předávku pro `ORG-UOL` (bez úhrady)."""
        rec = self.get_record(invoice_id)
        if rec["blocked"]:
            return {
                "ok": False,
                "http_status": int(HTTPStatus.UNPROCESSABLE_ENTITY.value),
                "error_code": rec["validation"].get("error_code") or "INVOICE_BLOCKED",
                "message": "Zablokovanou fakturu nelze předat do ORG-UOL.",
                "payment_executed": False,
            }
        if rec["substantive_status"] != "schvalit_k_uhrade":
            return {
                "ok": False,
                "http_status": int(HTTPStatus.CONFLICT.value),
                "error_code": "CHYBI_VECNE_SCHVALENI",
                "message": "XML předávka pro ORG-UOL vyžaduje věcné schválení (`schvalit_k_uhrade`).",
                "payment_executed": False,
            }

        xml_res = export_uol_xml(
            rec["fields"],
            validation_result=rec["validation"],
            prepared_by=actor_id,
        )
        rec["uol_handover"] = xml_res
        rec["audit_log"].append(
            {
                "event": "UOL_XML_PREPARED",
                "actor_id": actor_id,
                "sha256": xml_res["sha256"],
                "timestamp": _format_timestamps(self._now_utc())["timestamp_utc"],
            }
        )
        return {
            "ok": True,
            "http_status": int(HTTPStatus.OK.value),
            "invoice_id": invoice_id,
            "target_org": TARGET_ACCOUNTING_ORG,
            "prepared_by": actor_id,
            "payment_executed": False,
            "uol_handover": xml_res,
        }

    def propose_payment_to_decisions(
        self,
        invoice_id: str,
        *,
        actor_id: str = OWNER_UCETNI_PID,
        submit_to_decisions: bool = False,
    ) -> dict[str, Any]:
        """Odešle návrh platebního příkazu do `Decisions` pro jednatele `1001` (`mutation_confirm=True`, `pending`)."""
        rec = self.get_record(invoice_id)
        if rec["blocked"]:
            return {
                "ok": False,
                "http_status": int(HTTPStatus.UNPROCESSABLE_ENTITY.value),
                "error_code": rec["validation"].get("error_code") or "INVOICE_BLOCKED",
                "message": "Zablokovanou fakturu nelze navrhnout k úhradě.",
                "payment_executed": False,
            }
        if rec["substantive_status"] != "schvalit_k_uhrade":
            return {
                "ok": False,
                "http_status": int(HTTPStatus.CONFLICT.value),
                "error_code": "CHYBI_VECNE_SCHVALENI",
                "message": "Návrh úhrady do Decisions vyžaduje věcné schválení (`schvalit_k_uhrade`).",
                "payment_executed": False,
            }
        if rec["liquidity_status"] == "odlozit_kvuli_cashflow":
            return {
                "ok": False,
                "http_status": int(HTTPStatus.CONFLICT.value),
                "error_code": "CASHFLOW_ODLOZENO",
                "message": (
                    f"Faktura '{invoice_id}' je věcně schválena, ale odložena kvůli cashflow "
                    f"(do {rec['deferred_until'] or 'odvolání'}) — platební příkaz zadržen."
                ),
                "payment_executed": False,
            }
        if rec["liquidity_status"] != "uvolnit_k_uhrade":
            return {
                "ok": False,
                "http_status": int(HTTPStatus.CONFLICT.value),
                "error_code": "CHYBI_RIzeni_LIKVIDITY",
                "message": "Před návrhem platby musí být likvidita uvolněna (`uvolnit_k_uhrade`).",
                "payment_executed": False,
            }
        if rec["uol_handover"] is None:
            handover_res = self.prepare_uol_handover(invoice_id, actor_id=actor_id)
            if not handover_res["ok"]:
                return handover_res

        fields = rec["fields"]
        ts = _format_timestamps(self._now_utc())
        supplier_ico_val = fields["dodavatel_ico"]
        proposal_id = f"DEC-M19-{uuid.uuid5(uuid.NAMESPACE_DNS, f'dec:{invoice_id}:{supplier_ico_val}').hex[:10].upper()}"
        proposal = {
            "proposal_id": proposal_id,
            "target": "decisions",
            "operation": "INVOICE_PAYMENT_PROPOSAL",
            "case_id": rec["case_id"],
            "invoice_id": invoice_id,
            "prepared_by": actor_id,
            "prepared_by_pid": actor_id,
            "approver": APPROVER_JEDNATEL_PID,
            "approver_pid": APPROVER_JEDNATEL_PID,
            "target_accounting_org": TARGET_ACCOUNTING_ORG,
            "mutation_confirm": True,
            "status": "pending",
            "requires_human_approval": True,
            "payment_executed": False,
            "direct_payment_forbidden": True,
            "substantive_status": rec["substantive_status"],
            "liquidity_status": rec["liquidity_status"],
            "uol_xml_sha256": rec["uol_handover"]["sha256"],
            "created_at_utc": ts["timestamp_utc"],
            "title": (
                f"Příkaz k úhradě faktury {invoice_id} · "
                f"{fields['celkem_s_dph']} {fields['mena']} ({fields.get('dodavatel_nazev') or fields['dodavatel_ico']})"
            ),
            "diff": {
                "cislo_faktury": invoice_id,
                "vs": fields["vs"],
                "dodavatel_ico": fields["dodavatel_ico"],
                "dodavatel_dic": fields["dodavatel_dic"],
                "dodavatel_ucet": fields["dodavatel_ucet"],
                "celkem_bez_dph": str(fields["celkem_bez_dph"]),
                "dph_celkem": str(fields["dph_celkem"]),
                "celkem_s_dph": str(fields["celkem_s_dph"]),
                "mena": fields["mena"],
                "datum_splatnosti": fields["datum_splatnosti"],
                "adis_spolehlivy": True,
                "ucet_zverejnen": rec["validation"]["checks"]["adis"]["ucet_zverejnen"],
            },
        }
        rec["decisions_proposal"] = proposal

        submission = None
        if submit_to_decisions:
            submit_fn = self._submit_decisions_fn or (lambda p: _default_submit_decisions(p, brana_sock=self._brana_sock))
            submission = submit_fn(proposal)

        rec["audit_log"].append(
            {
                "event": "DECISIONS_PAYMENT_PROPOSED",
                "proposal_id": proposal_id,
                "approver": APPROVER_JEDNATEL_PID,
                "payment_executed": False,
                "timestamp": ts["timestamp_utc"],
            }
        )
        return {
            "ok": True,
            "http_status": int(HTTPStatus.OK.value),
            "invoice_id": invoice_id,
            "payment_executed": False,
            "decisions_proposal": proposal,
            "decisions_submission": submission,
        }

    def execute_direct_payment(
        self,
        invoice_id: str,
        *,
        actor_id: str = OWNER_UCETNI_PID,
        mutation_confirmed_by: str | None = None,
    ) -> dict[str, Any]:
        """Tvrdá pojistka: `3601` ani automat nikdy nesmí zadat přímou platbu mimo schválení `1001` v `Decisions`."""
        rec = self.get_record(invoice_id)
        if actor_id == OWNER_UCETNI_PID or mutation_confirmed_by != APPROVER_JEDNATEL_PID:
            rec["audit_log"].append(
                {
                    "event": "FORBIDDEN_DIRECT_PAYMENT_ATTEMPT",
                    "actor_id": actor_id,
                    "mutation_confirmed_by": mutation_confirmed_by,
                    "timestamp": _format_timestamps(self._now_utc())["timestamp_utc"],
                }
            )
            return {
                "ok": False,
                "http_status": int(HTTPStatus.FORBIDDEN.value),
                "error_code": "FORBIDDEN_DIRECT_PAYMENT",
                "message": (
                    f"Role {actor_id} nesmí zadat přímý platební příkaz. "
                    f"Příkaz k platbě schvaluje výhradně jednatel {APPROVER_JEDNATEL_PID} v Decisions."
                ),
                "payment_executed": False,
            }
        return {
            "ok": False,
            "http_status": int(HTTPStatus.FORBIDDEN.value),
            "error_code": "DIRECT_PAYMENT_REQUIRES_BANK_GATEWAY",
            "message": "Modul M-19 pouze předává návrh do Decisions; bankovní příkaz neprovádí přímo.",
            "payment_executed": False,
        }


def render_invoice_review_html(
    invoice_or_extracted: Mapping[str, Any],
    *,
    validation_result: Mapping[str, Any] | None = None,
    workflow_record: Mapping[str, Any] | None = None,
) -> str:
    """Vykreslí side-by-side HTML náhled: vlevo PDF se zvýrazněnými rámečky (`source_bbox`), vpravo data a pojistky."""
    fields, source_bbox = _unwrap_fields(invoice_or_extracted)
    val = validation_result or (workflow_record.get("validation") if workflow_record else None) or {}
    val_ok = bool(val.get("ok"))

    overlays_html: list[str] = []
    for key, bbox in sorted(source_bbox.items()):
        if key == "polozky":
            continue
        val_display = fields.get(key, "")
        if key.startswith("polozky["):
            val_display = key
        left_pct = max(0.0, min(95.0, (float(bbox.get("x", 0.0)) / 595.0) * 100.0))
        top_pct = max(0.0, min(95.0, (float(bbox.get("y", 0.0)) / 842.0) * 100.0))
        width_pct = max(4.0, min(96.0 - left_pct, (float(bbox.get("w", 40.0)) / 595.0) * 100.0))
        height_pct = max(1.6, min(20.0, (float(bbox.get("h", 14.0)) / 842.0) * 100.0))
        is_guard_field = key in {"odberatel_ico", "odberatel_dic", "odberatel_psc", "dodavatel_ico", "dodavatel_dic", "dodavatel_ucet"}
        css_cls = "bbox-guard" if is_guard_field else "bbox-field"
        overlays_html.append(
            f'<div class="bbox-overlay {css_cls}" data-field="{html.escape(key, quote=True)}" '
            f'style="left:{left_pct:.2f}%;top:{top_pct:.2f}%;width:{width_pct:.2f}%;height:{height_pct:.2f}%;" '
            f'title="{html.escape(key, quote=True)}: {html.escape(str(val_display), quote=True)}">'
            f'<span class="bbox-tag">{html.escape(key)}</span></div>'
        )

    rows_html: list[str] = []
    for key in MANDATORY_FIELDS:
        raw_val = fields.get(key, "")
        bbox = source_bbox.get(key)
        bbox_str = (
            f"str.{bbox['page']} ({bbox['x']},{bbox['y']},{bbox['w']}x{bbox['h']})"
            if isinstance(bbox, Mapping)
            else "chybí"
        )
        rows_html.append(
            f"<tr><th>{html.escape(key)}</th><td>{html.escape(str(raw_val))}</td>"
            f"<td class=\"mono\">{html.escape(bbox_str)}</td></tr>"
        )

    items_html: list[str] = []
    for idx, item in enumerate(fields.get("polozky") or [], 1):
        items_html.append(
            "<tr>"
            f"<td>{idx}</td>"
            f"<td>{html.escape(str(item.get('nazev', '')))}</td>"
            f"<td>{html.escape(str(item.get('mnozstvi', '')))} {html.escape(str(item.get('jednotka', '')))}</td>"
            f"<td>{html.escape(str(item.get('cena_za_jednotku', '')))}</td>"
            f"<td>{html.escape(str(item.get('sazba_dph', '')))} %</td>"
            f"<td>{html.escape(str(item.get('celkem_bez_dph', '')))}</td>"
            f"<td>{html.escape(str(item.get('dph', '')))}</td>"
            f"<td>{html.escape(str(item.get('celkem_s_dph', '')))}</td>"
            "</tr>"
        )

    status_badge = (
        '<span class="badge badge-ok">POJISTKY OK (200)</span>'
        if val_ok
        else f'<span class="badge badge-err">BLOKOVÁNO ({html.escape(str(val.get("error_code") or "422"))})</span>'
    )
    substantive = html.escape(str((workflow_record or {}).get("substantive_status", "cekajici")))
    liquidity = html.escape(str((workflow_record or {}).get("liquidity_status", "neposouzeno")))
    uol_sha = html.escape(str(((workflow_record or {}).get("uol_handover") or {}).get("sha256", "nepřipraveno")))
    inv_no = html.escape(str(fields.get("cislo_faktury", "—")))

    return f"""<!DOCTYPE html>
<html lang="cs">
<head>
  <meta charset="utf-8" />
  <title>M-19 OCR kontrola faktury {inv_no} · {RELEASE_TAG}</title>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; margin: 0; background: #0f172a; color: #e2e8f0; }}
    .topbar {{ padding: 12px 20px; background: #1e293b; border-bottom: 1px solid #334155; display: flex; justify-content: space-between; align-items: center; }}
    .split {{ display: grid; grid-template-columns: 1fr 1fr; gap: 16px; padding: 16px; }}
    .pane {{ background: #1e293b; border: 1px solid #334155; border-radius: 8px; padding: 14px; }}
    .pdf-canvas {{ position: relative; width: 100%; aspect-ratio: 595 / 842; background: #ffffff; color: #0f172a; border-radius: 4px; overflow: hidden; }}
    .bbox-overlay {{ position: absolute; border: 2px solid #2563eb; background: rgba(37, 99, 235, 0.14); box-sizing: border-box; }}
    .bbox-guard {{ border-color: #059669; background: rgba(5, 150, 105, 0.16); }}
    .bbox-tag {{ position: absolute; top: -14px; left: 0; font-size: 9px; background: #0f172a; color: #f8fafc; padding: 1px 4px; border-radius: 2px; white-space: nowrap; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 13px; margin-bottom: 14px; }}
    th, td {{ border-bottom: 1px solid #334155; padding: 6px 8px; text-align: left; }}
    .mono {{ font-family: monospace; font-size: 11px; color: #94a3b8; }}
    .badge {{ padding: 4px 8px; border-radius: 4px; font-weight: 600; font-size: 12px; }}
    .badge-ok {{ background: #065f46; color: #d1fae5; }}
    .badge-err {{ background: #991b1b; color: #fee2e2; }}
    .guard-note {{ font-size: 12px; color: #cbd5e1; background: #0f172a; padding: 10px; border-radius: 6px; border-left: 3px solid #f59e0b; }}
  </style>
</head>
<body>
  <header class="topbar">
    <div><strong>{COMPANY_NAME}</strong> · M-19 ai OCR kontrola faktury <code>{inv_no}</code></div>
    <div>{status_badge}</div>
  </header>
  <main class="split">
    <section class="pane">
      <h2>Vizuální PDF zdroj se zvýrazněním vyčtených polí</h2>
      <div class="pdf-canvas" data-pdf-page="1">
        {''.join(overlays_html)}
      </div>
    </section>
    <section class="pane">
      <h2>Vyčtená pole hlavičky a souřadnice</h2>
      <table>
        <thead><tr><th>Pole</th><th>Hodnota</th><th>Zdroj v PDF (source_bbox)</th></tr></thead>
        <tbody>{''.join(rows_html)}</tbody>
      </table>
      <h3>Položky faktury</h3>
      <table>
        <thead><tr><th>#</th><th>Název</th><th>Množství</th><th>Jedn. cena</th><th>DPH %</th><th>Bez DPH</th><th>DPH</th><th>S DPH</th></tr></thead>
        <tbody>{''.join(items_html)}</tbody>
      </table>
      <div class="guard-note">
        <div><strong>4-eyes stav:</strong> věcné schválení = <code>{substantive}</code> | likvidita = <code>{liquidity}</code></div>
        <div><strong>ORG-UOL XML SHA-256:</strong> <code>{uol_sha}</code></div>
        <div>Role <code>3601</code> připravuje XML pro <code>ORG-UOL</code>; platbu vždy potvrzuje jednatel <code>1001</code> v <code>Decisions</code> (<code>payment_executed=False</code>).</div>
      </div>
    </section>
  </main>
</body>
</html>
"""


def _build_sample_ocr_document(spec: Mapping[str, Any]) -> dict[str, Any]:
    """Deterministicky sestaví realistický 2sloupcový/1sloupcový OCR dokument se souřadnicemi pro vzorovou fakturu."""
    gt = spec["ground_truth"]
    style = spec["layout_style"]
    blocks: list[dict[str, Any]] = []

    def add_blk(x: float, y: float, text: str, w: float = 240.0) -> None:
        blocks.append({"page": 1, "x": x, "y": y, "w": w, "h": 14.0, "text": text})

    date_vyst_txt = gt["datum_vystaveni"] if style == "iso" else ".".join(reversed(gt["datum_vystaveni"].split("-")))
    date_splat_txt = gt["datum_splatnosti"] if style == "iso" else ". ".join(str(int(p)) if i < 2 else p for i, p in enumerate(reversed(gt["datum_splatnosti"].split("-"))))
    duzp_txt = gt["duzp"] if style == "iso" else ".".join(reversed(gt["duzp"].split("-")))

    def fmt_cz(d_str: str) -> str:
        val = Decimal(d_str)
        whole, frac = f"{val:.2f}".split(".")
        grouped = f"{int(whole):,}".replace(",", " ")
        return f"{grouped},{frac}"

    if style == "two_column_pohoda":
        add_blk(40.0, 42.0, f"FAKTURA - DAŇOVÝ DOKLAD č.: {gt['cislo_faktury']}", 360.0)
        add_blk(40.0, 62.0, f"Variabilní symbol: {gt['vs']}", 220.0)
        add_blk(40.0, 92.0, "Dodavatel:", 200.0)
        add_blk(40.0, 110.0, gt["dodavatel_nazev"], 220.0)
        add_blk(40.0, 128.0, f"IČO: {gt['dodavatel_ico']}", 180.0)
        add_blk(40.0, 146.0, f"DIČ: {gt['dodavatel_dic']}", 180.0)
        add_blk(40.0, 164.0, f"Bankovní účet: {gt['dodavatel_ucet']}", 230.0)

        add_blk(310.0, 92.0, "Odběratel:", 200.0)
        add_blk(310.0, 110.0, COMPANY_NAME, 220.0)
        add_blk(310.0, 128.0, "Na Folimance 2155/15", 220.0)
        add_blk(310.0, 146.0, "120 00 Praha 2", 180.0)
        add_blk(310.0, 164.0, f"IČO: {gt['odberatel_ico']}", 180.0)
        add_blk(310.0, 182.0, f"DIČ: {gt['odberatel_dic']}", 180.0)

        add_blk(40.0, 214.0, f"Datum vystavení: {date_vyst_txt}", 220.0)
        add_blk(40.0, 232.0, f"DUZP: {duzp_txt}", 200.0)
        add_blk(310.0, 214.0, f"Datum splatnosti: {date_splat_txt}", 220.0)
        add_blk(310.0, 232.0, f"Měna: {gt['mena']}", 140.0)
    else:
        add_blk(40.0, 42.0, f"Číslo faktury: {gt['cislo_faktury']}   VS: {gt['vs']}", 420.0)
        add_blk(40.0, 72.0, f"Dodavatel: {gt['dodavatel_nazev']}", 320.0)
        add_blk(40.0, 90.0, f"IČ: {gt['dodavatel_ico']}   DIČ: {gt['dodavatel_dic']}", 320.0)
        add_blk(40.0, 108.0, f"Číslo účtu: {gt['dodavatel_ucet']}", 300.0)
        add_blk(40.0, 138.0, f"Odběratel: {COMPANY_NAME}", 320.0)
        add_blk(40.0, 156.0, f"IČO: {gt['odberatel_ico']}   DIČ: {gt['odberatel_dic']}", 320.0)
        add_blk(40.0, 174.0, f"Na Folimance 2155/15, PSČ: 120 00 Praha 2", 340.0)
        add_blk(40.0, 206.0, f"Vystaveno: {date_vyst_txt} | Splatnost: {date_splat_txt} | DUZP: {duzp_txt}", 480.0)

    y_cursor = 276.0
    add_blk(40.0, y_cursor, "Položka | Množství | Cena/j | DPH | Bez DPH | DPH | S DPH", 510.0)
    y_cursor += 20.0
    for item in gt["polozky"]:
        row_line = (
            f"{item['nazev']} | {item['mnozstvi']} {item['jednotka']} | "
            f"{fmt_cz(item['cena_za_jednotku'])} | {item['sazba_dph']} % | "
            f"{fmt_cz(item['celkem_bez_dph'])} | {fmt_cz(item['dph'])} | {fmt_cz(item['celkem_s_dph'])}"
        )
        add_blk(40.0, y_cursor, row_line, 515.0)
        y_cursor += 20.0

    y_cursor += 18.0
    curr_lbl = "Kč" if gt["mena"] == "CZK" else gt["mena"]
    add_blk(300.0, y_cursor, f"Celkem bez DPH: {fmt_cz(gt['celkem_bez_dph'])} {curr_lbl}", 250.0)
    add_blk(300.0, y_cursor + 20.0, f"DPH celkem: {fmt_cz(gt['dph_celkem'])} {curr_lbl}", 250.0)
    add_blk(300.0, y_cursor + 40.0, f"Celkem k úhradě: {fmt_cz(gt['celkem_s_dph'])} {curr_lbl}", 250.0)
    return {"pages": [{"page_number": 1, "blocks": blocks}]}


def _build_sample_20_invoices() -> list[dict[str, Any]]:
    """Vytvoří 20 realistických vzorových českých přijatých faktur s přesnými součty i platnými IČO."""
    specs_raw = [
        ("FA-2026-0101", "20260101", "25678914", "19-12345601/0100", "ElektroMateriál Praha a.s.", "two_column_pohoda", "2026-12-01", "2026-12-15", "2026-12-01", "CZK", [("Kabel CYKY-J 3x2,5", "100", "m", "24.50", "21")]),
        ("FA-2026-0102", "20260102", "27123456", "210456789/0800", "Rozvaděče Bohemia s.r.o.", "two_column_pohoda", "2026-12-02", "2026-12-16", "2026-12-02", "CZK", [("Oceloplechová skříň IP54", "2", "ks", "8450.00", "21"), ("Jistič 3P B16A 10kA", "12", "ks", "320.00", "21")]),
        ("FA-2026-0103", "20260103", "28456122", "550112233/0300", "Měřicí Technika Morava s.r.o.", "single_column", "2026-12-02", "2026-12-18", "2026-12-02", "CZK", [("Kalibrace revizního přístroje", "1", "ks", "4900.00", "21")]),
        ("FA-2026-0104", "20260104", "29103452", "107-99887702/0100", "Kabelovna Vltava a.s.", "iso", "2026-12-03", "2026-12-17", "2026-12-03", "CZK", [("Kabel CYKY-J 5x10", "50", "m", "142.00", "21"), ("Chránička kopoflex 63", "100", "m", "38.00", "21")]),
        ("FA-2026-0105", "20260105", "45271895", "300445566/2010", "Hromosvod Servis s.r.o.", "two_column_pohoda", "2026-12-03", "2026-12-20", "2026-12-03", "CZK", [("Zemnicí pásek FeZn 30x4", "80", "m", "68.00", "21")]),
        ("FA-2026-0106", "20260106", "49812343", "670100-22011223/6210", "Svítidla a LED s.r.o.", "single_column", "2026-12-04", "2026-12-18", "2026-12-04", "CZK", [("Nouzové svítidlo LED 3h", "14", "ks", "980.00", "21")]),
        ("FA-2026-0107", "20260107", "60193450", "881234567/5500", "Autodoprava Šumava s.r.o.", "two_column_pohoda", "2026-12-04", "2026-12-19", "2026-12-04", "CZK", [("Přeprava paletového materiálu", "3", "jízda", "2150.00", "21")]),
        ("FA-2026-0108", "20260108", "61854328", "115-33445501/0100", "Datacentrum Hostivař s.r.o.", "iso", "2026-12-05", "2026-12-19", "2026-12-05", "CZK", [("Racková kolokace 10U", "1", "měs", "6800.00", "21")]),
        ("FA-2026-0109", "20260109", "63991233", "445566778/0600", "Bezpečnostní OOPP s.r.o.", "two_column_pohoda", "2026-12-05", "2026-12-21", "2026-12-05", "CZK", [("Dielektrické rukavice 1000V", "6", "pár", "750.00", "21"), ("Izolovaný šroubovák sada", "4", "ks", "1120.00", "21")]),
        ("FA-2026-0110", "20260110", "24156787", "901122334/0800", "Nabíjecí Stanice EV s.r.o.", "single_column", "2026-12-06", "2026-12-20", "2026-12-06", "CZK", [("Wallbox 22kW OCPP 1.6J", "2", "ks", "18500.00", "21")]),
        ("FA-2026-0111", "20260111", "26443210", "220099887/2010", "Účetní kancelář ORG-UOL Partner s.r.o.", "two_column_pohoda", "2026-12-06", "2026-12-22", "2026-12-06", "CZK", [("Měsíční účetní zpracování", "1", "měs", "14500.00", "21")]),
        ("FA-2026-0112", "20260112", "27889017", "77112233/0300", "Tiskárna a Školení s.r.o.", "iso", "2026-12-07", "2026-12-21", "2026-12-07", "CZK", [("Tisk odborných příruček", "50", "ks", "210.00", "12")]),
        ("FA-2026-0113", "20260113", "28991125", "19-88776601/0100", "Průmyslová Automatizace a.s.", "two_column_pohoda", "2026-12-07", "2026-12-23", "2026-12-07", "CZK", [("PLC modul 16DI/16DO", "3", "ks", "5600.00", "21")]),
        ("FA-2026-0114", "20260114", "01234561", "11223344/5500", "Flotila Servis Praha s.r.o.", "single_column", "2026-12-08", "2026-12-22", "2026-12-08", "CZK", [("Servisní prohlídka VAN-101-01", "1", "ks", "7900.00", "21")]),
        ("FA-2026-0115", "20260115", "04567897", "998877665/0800", "Stavební Výkopy Polabí s.r.o.", "two_column_pohoda", "2026-12-08", "2026-12-24", "2026-12-08", "CZK", [("Výkop kabelové rýhy 80cm", "45", "m", "420.00", "21")]),
        ("FA-2026-0116", "20260116", "07891237", "33445566/2010", "Konektory a Svorky s.r.o.", "iso", "2026-12-09", "2026-12-23", "2026-12-09", "CZK", [("Svorka řadová 16mm2", "200", "ks", "19.50", "21"), ("DIN lišta 2m", "20", "ks", "95.00", "21")]),
        ("FA-2026-0117", "20260117", "09123458", "55667788/0600", "Telekomunikace a VoIP s.r.o.", "two_column_pohoda", "2026-12-09", "2026-12-25", "2026-12-09", "CZK", [("SIP trunk tarif 10 kanálů", "1", "měs", "1950.00", "21")]),
        ("FA-2026-0118", "20260118", "11223341", "667788990/0300", "Ekologická Likvidace Odpadů s.r.o.", "single_column", "2026-12-10", "2026-12-26", "2026-12-10", "CZK", [("Likvidace elektroodpadu", "120", "kg", "18.00", "21")]),
        ("FA-2026-0119", "20260119", "15667782", "19-55443322/0100", "Baterie a UPS s.r.o.", "two_column_pohoda", "2026-12-10", "2026-12-28", "2026-12-10", "CZK", [("Akumulátor VRLA 12V 45Ah", "4", "ks", "2890.00", "21")]),
        ("FA-2026-0120", "20260120", "18990011", "778899001/0800", "Solární Měniče CZ s.r.o.", "iso", "2026-12-10", "2026-12-30", "2026-12-10", "CZK", [("Hybridní střídač 10kW", "1", "ks", "42000.00", "21"), ("Přepěťová ochrana T1+T2", "2", "ks", "3450.00", "21")]),
    ]

    result: list[dict[str, Any]] = []
    for inv_no, vs, ico, ucet, name, style, d_vyst, d_splat, duzp, mena, items_raw in specs_raw:
        polozky: list[dict[str, Any]] = []
        net_sum = Decimal("0.00")
        vat_sum = Decimal("0.00")
        gross_sum = Decimal("0.00")
        for item_name, qty_s, unit, price_s, rate_s in items_raw:
            qty = Decimal(qty_s)
            price = Decimal(price_s).quantize(CENT_QUANT, rounding=ROUND_HALF_UP)
            rate = Decimal(rate_s)
            row_net = (qty * price).quantize(CENT_QUANT, rounding=ROUND_HALF_UP)
            row_vat = (row_net * rate / Decimal("100")).quantize(CENT_QUANT, rounding=ROUND_HALF_UP)
            row_gross = (row_net + row_vat).quantize(CENT_QUANT, rounding=ROUND_HALF_UP)
            polozky.append(
                {
                    "nazev": item_name,
                    "mnozstvi": qty_s,
                    "jednotka": unit,
                    "cena_za_jednotku": f"{price:.2f}",
                    "sazba_dph": rate_s,
                    "celkem_bez_dph": f"{row_net:.2f}",
                    "dph": f"{row_vat:.2f}",
                    "celkem_s_dph": f"{row_gross:.2f}",
                }
            )
            net_sum += row_net
            vat_sum += row_vat
            gross_sum += row_gross

        spec = {
            "layout_style": style,
            "ground_truth": {
                "cislo_faktury": inv_no,
                "vs": vs,
                "dodavatel_ico": ico,
                "dodavatel_dic": f"CZ{ico}",
                "dodavatel_ucet": normalize_bank_account(ucet),
                "dodavatel_nazev": name,
                "odberatel_ico": COMPANY_ICO,
                "odberatel_dic": COMPANY_DIC,
                "odberatel_psc": COMPANY_PSC,
                "datum_vystaveni": d_vyst,
                "datum_splatnosti": d_splat,
                "duzp": duzp,
                "celkem_bez_dph": f"{net_sum:.2f}",
                "dph_celkem": f"{vat_sum:.2f}",
                "celkem_s_dph": f"{gross_sum:.2f}",
                "mena": mena,
                "polozky": polozky,
            },
        }
        spec["ocr_document"] = _build_sample_ocr_document(spec)
        result.append(spec)
    return result


SAMPLE_20_INVOICES: list[dict[str, Any]] = _build_sample_20_invoices()


def _compare_field_value(field_name: str, extracted_val: Any, expected_val: Any) -> bool:
    """Porovná vyčtenou hodnotu s referenční hodnotou podle typu pole."""
    if extracted_val is None:
        return False
    if field_name in {"celkem_bez_dph", "dph_celkem", "celkem_s_dph"}:
        try:
            return parse_czech_decimal(extracted_val) == parse_czech_decimal(expected_val)
        except ValueError:
            return False
    if field_name == "dodavatel_ucet":
        return normalize_bank_account(extracted_val) == normalize_bank_account(expected_val)
    if field_name == "odberatel_psc":
        return normalize_psc(extracted_val) == normalize_psc(expected_val)
    return str(extracted_val).strip() == str(expected_val).strip()


def run_demo_20_invoices() -> dict[str, Any]:
    """Spustí ověření brány M-19 nad 20 vzorovými fakturami a negativními scénáři."""
    adis = build_demo_adis_client()
    total_checks = 0
    matched_checks = 0
    passed_validation = 0
    per_invoice: list[dict[str, Any]] = []

    extracted_samples: list[dict[str, Any]] = []
    for sample in SAMPLE_20_INVOICES:
        gt = sample["ground_truth"]
        extracted = extract_invoice_fields(sample["ocr_document"])
        extracted_samples.append(extracted)
        fields = extracted["fields"]
        bboxes = extracted["source_bbox"]

        field_matches = 0
        for fname in MANDATORY_FIELDS:
            total_checks += 1
            if _compare_field_value(fname, fields.get(fname), gt[fname]) and fname in bboxes:
                matched_checks += 1
                field_matches += 1

        val = validate_invoice_hard_guards(extracted, adis_client=adis)
        if val["ok"]:
            passed_validation += 1

        per_invoice.append(
            {
                "cislo_faktury": gt["cislo_faktury"],
                "mandatory_matched": field_matches,
                "mandatory_total": len(MANDATORY_FIELDS),
                "items_extracted": len(fields.get("polozky") or []),
                "validation_ok": val["ok"],
            }
        )

    accuracy_pct = round((matched_checks / total_checks) * 100.0, 2) if total_checks else 0.0

    # Negativní testy pojistek
    bad_customer = dict(extracted_samples[0]["fields"])
    bad_customer["odberatel_ico"] = "99999999"
    bad_customer["odberatel_psc"] = "60200"
    res_bad_customer = validate_invoice_hard_guards(bad_customer, adis_client=adis)

    unreliable_adis = build_demo_adis_client()
    unreliable_adis.register_record(
        dic=extracted_samples[0]["fields"]["dodavatel_dic"],
        ico=extracted_samples[0]["fields"]["dodavatel_ico"],
        nespolehlivy_platce=True,
        zverejnene_ucty=[extracted_samples[0]["fields"]["dodavatel_ucet"]],
        checked_at_utc=unreliable_adis._now_utc().isoformat(),
    )
    res_unreliable = validate_invoice_hard_guards(extracted_samples[0], adis_client=unreliable_adis)

    unpub_adis = build_demo_adis_client()
    unpub_invoice = dict(extracted_samples[1]["fields"])
    unpub_invoice["celkem_bez_dph"] = Decimal("500000.00")
    unpub_invoice["dph_celkem"] = Decimal("105000.00")
    unpub_invoice["celkem_s_dph"] = Decimal("605000.00")
    unpub_invoice["polozky"] = [
        {
            "nazev": "Transformátor 630 kVA",
            "mnozstvi": Decimal("1"),
            "jednotka": "ks",
            "cena_za_jednotku": Decimal("500000.00"),
            "sazba_dph": Decimal("21"),
            "celkem_bez_dph": Decimal("500000.00"),
            "dph": Decimal("105000.00"),
            "celkem_s_dph": Decimal("605000.00"),
        }
    ]
    unpub_adis.register_record(
        dic=unpub_invoice["dodavatel_dic"],
        ico=unpub_invoice["dodavatel_ico"],
        nespolehlivy_platce=False,
        zverejnene_ucty=["99999999/0100"],
        checked_at_utc=unpub_adis._now_utc().isoformat(),
    )
    res_unpub = validate_invoice_hard_guards(unpub_invoice, adis_client=unpub_adis)

    # 4-eyes workflow + ORG-UOL XML + Decisions (1001)
    workflow = InvoiceApprovalWorkflow(adis_client=adis)
    rec = workflow.register_invoice(SAMPLE_20_INVOICES[0]["ocr_document"], case_id="POL-2026-00501")
    inv_id = rec["invoice_id"]
    workflow.set_substantive_approval(inv_id, decision="schvalit_k_uhrade", actor_id=OWNER_UCETNI_PID)
    workflow.set_liquidity_decision(
        inv_id,
        decision="odlozit_kvuli_cashflow",
        actor_id=OWNER_UCETNI_PID,
        deferred_until="2026-12-22",
        note="Prioritní úhrada mezd",
    )
    held_prop = workflow.propose_payment_to_decisions(inv_id, actor_id=OWNER_UCETNI_PID)
    workflow.set_liquidity_decision(inv_id, decision="uvolnit_k_uhrade", actor_id=OWNER_UCETNI_PID)
    handover = workflow.prepare_uol_handover(inv_id, actor_id=OWNER_UCETNI_PID)
    direct_pay_blocked = workflow.execute_direct_payment(inv_id, actor_id=OWNER_UCETNI_PID)
    dec_prop = workflow.propose_payment_to_decisions(inv_id, actor_id=OWNER_UCETNI_PID, submit_to_decisions=False)
    html_preview = render_invoice_review_html(extracted_samples[0], validation_result=rec["validation"], workflow_record=rec)

    all_ok = (
        accuracy_pct > 98.0
        and passed_validation == len(SAMPLE_20_INVOICES)
        and res_bad_customer.get("error_code") == "CHYBNY_ODBERATEL"
        and res_unreliable.get("error_code") == "ADIS_NESPOLEHLIVY_PLATCE"
        and res_unpub.get("error_code") == "ADIS_NEZVEREJNENY_UCET"
        and held_prop.get("error_code") == "CASHFLOW_ODLOZENO"
        and handover["uol_handover"]["xml_valid"]
        and direct_pay_blocked.get("error_code") == "FORBIDDEN_DIRECT_PAYMENT"
        and dec_prop["decisions_proposal"]["mutation_confirm"] is True
        and dec_prop["decisions_proposal"]["status"] == "pending"
        and dec_prop["decisions_proposal"]["approver"] == APPROVER_JEDNATEL_PID
        and dec_prop["payment_executed"] is False
    )

    return {
        "ok": all_ok,
        "version": VERSION,
        "release_tag": RELEASE_TAG,
        "invoices_total": len(SAMPLE_20_INVOICES),
        "passed_validation": passed_validation,
        "mandatory_fields_checked": total_checks,
        "mandatory_fields_matched": matched_checks,
        "mandatory_fields_accuracy_pct": accuracy_pct,
        "negative_guards": {
            "wrong_customer": res_bad_customer,
            "unreliable_vat_payer": res_unreliable,
            "unpublished_account_over_limit": res_unpub,
        },
        "workflow_4eyes": {
            "invoice_id": inv_id,
            "held_when_cashflow_deferred": held_prop,
            "uol_xml_valid": handover["uol_handover"]["xml_valid"],
            "uol_xml_sha256": handover["uol_handover"]["sha256"],
            "direct_payment_blocked": direct_pay_blocked,
            "decisions_proposal": dec_prop["decisions_proposal"],
        },
        "html_review_bytes": len(html_preview.encode("utf-8")),
        "per_invoice": per_invoice,
    }


def main(argv: list[str] | None = None) -> int:
    """Vstupní bod CLI."""
    parser = argparse.ArgumentParser(description="M-19 OCR přijatých faktur, kontrola ADIS/PSČ/IČO a 4-eyes pro ORG-UOL.")
    parser.add_argument("--demo-20-invoices", action="store_true", help="Spustí ověření nad 20 vzorovými českými fakturami.")
    parser.add_argument("--json", action="store_true", help="Vytiskne výsledek ve formátu JSON.")
    args = parser.parse_args(argv)

    if not args.demo_20_invoices:
        parser.print_help()
        return 0

    report = run_demo_20_invoices()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, default=_json_default))
    else:
        print(
            f"M-19 demo: {report['passed_validation']}/{report['invoices_total']} faktur OK, "
            f"přesnost polí {report['mandatory_fields_accuracy_pct']} %"
        )
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
