#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OCR extraktor přijatých českých faktur, tvrdé pojistky ADIS/odběratele a 4-eyes schvalování (krok M-19, Polarita-3.35).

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
import uuid
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

VERSION = "3.35"
RELEASE_TAG = "Polarita-3.35"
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
ISDOC_NAMESPACE = "http://isdoc.cz/namespace/2013"
ISDOC_FORMAT_TAG = "ISDOC-6.0.1"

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
_CZ_BANK_RE = re.compile(r"\b((?:\d{1,6}-)?\d{2,10}/\d{4})\b")
_IBAN_RE = re.compile(r"\b([A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){3,6})\b")
_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2}|\d{1,2}\.\s*\d{1,2}\.\s*\d{4})")
_AMOUNT_TOKEN_RE = re.compile(r"(-?\d{1,3}(?:[ .]\d{3})*(?:[.,]\d{1,2})|-?\d+(?:[.,]\d{1,2})?)")
_CURRENCY_RE = re.compile(r"\b(CZK|EUR|USD|Kč)\b", re.IGNORECASE)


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


def _to_ocr_lines(ocr_input: str | Mapping[str, Any]) -> list[OcrLine]:
    """Normalizuje vstup (surový text nebo bloky/stránky s bbox) na seznam `OcrLine`."""
    lines: list[OcrLine] = []
    if isinstance(ocr_input, str):
        for idx, raw_line in enumerate(ocr_input.replace("\r\n", "\n").splitlines()):
            clean = raw_line.rstrip()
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
                txt = str(blk.get("text") or "").rstrip()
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
            txt = str(blk.get("text") or "").rstrip()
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
        if re.match(r"^(?:položk|faktura|daňový doklad|platební údaje|rekapi|součet|celkem)", low):
            if has_two_columns:
                col_section[col_key] = "neutral"
            else:
                seq_section = "neutral"
            tags[idx] = "neutral"
            continue

        if "dodavatel" in low and ("ičo" in low or "dič" in low or "účet" in low or "ucet" in low):
            tags[idx] = "dodavatel"
        elif ("odběratel" in low or "odberatel" in low) and ("ičo" in low or "dič" in low or "psč" in low or "psc" in low):
            tags[idx] = "odberatel"
        elif has_two_columns:
            tags[idx] = col_section[col_key]
        else:
            tags[idx] = seq_section
    return tags


def _parse_invoice_line_item(line: OcrLine) -> dict[str, Any] | None:
    """Pokusí se vyparsovat řádek faktury (`polozky`) ze znakově oddělené nebo mezerové tabulky."""
    text = line.text.strip()
    if "|" in text:
        parts = [p.strip() for p in text.split("|") if p.strip()]
        if len(parts) >= 6:
            try:
                name = parts[0]
                qty_unit = parts[1]
                qty_match = re.match(r"^([\d\s.,]+)\s*([A-Za-záčďéěíňóřšťúůýžÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ]+)?$", qty_unit)
                if not qty_match:
                    return None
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
                return None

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


def _extract_first_amount_on_line(line: OcrLine, after_index: int = 0) -> tuple[Decimal, str | None, dict[str, Any]] | None:
    """Vyčte poslední/relevantní částku a případnou měnu na řádku za daným offsetem."""
    segment = line.text[after_index:]
    matches = list(_AMOUNT_TOKEN_RE.finditer(segment))
    if not matches:
        return None
    # U součtových řádků bývá koncová částka nejdůležitější (příp. jediná po dvojtečce).
    chosen = matches[-1]
    val = parse_czech_decimal(chosen.group(1))
    curr_match = _CURRENCY_RE.search(segment[chosen.end():]) or _CURRENCY_RE.search(segment)
    currency = _normalize_currency(curr_match.group(1)) if curr_match else None
    bbox = _sub_bbox(line, after_index + chosen.start(1), after_index + chosen.end(1))
    return val, currency, bbox


def extract_invoice_fields(ocr_input: str | Mapping[str, Any]) -> dict[str, Any]:
    """Deterministicky vyčte hlavičku, řádky faktury a souřadnice `source_bbox` z OCR vstupu."""
    lines = _to_ocr_lines(ocr_input)
    tags = _detect_party_tags(lines)

    fields: dict[str, Any] = {}
    source_bbox: dict[str, dict[str, Any]] = {}
    polozky: list[dict[str, Any]] = []
    in_items_table = False
    detected_currencies: list[str] = []

    def set_field(name: str, value: Any, bbox: dict[str, Any], *, overwrite: bool = False) -> None:
        if name not in fields or overwrite:
            fields[name] = value
            source_bbox[name] = bbox

    for idx, line in enumerate(lines):
        txt = line.text
        low = txt.lower()
        party = tags[idx]

        # Detekce začátku a konce tabulky položek.
        if re.search(r"\b(?:položk[a-záčďéěíňóřšťúůýž]*|název\s+položky|popis\s+plnění)\b", low) and re.search(
            r"\b(?:množství|cena|dph|celkem)\b", low
        ):
            in_items_table = True
            continue

        if in_items_table:
            if re.search(r"^(?:celkem|základ\s+daně|základ\s+dph|rekapitulace|k\s+úhradě|dph\s+celkem)\b", low.strip()):
                in_items_table = False
            else:
                parsed_item = _parse_invoice_line_item(line)
                if parsed_item is not None:
                    item_idx = len(polozky)
                    polozky.append(parsed_item)
                    source_bbox[f"polozky[{item_idx}]"] = parsed_item["source_bbox"]
                    continue

        # Číslo faktury
        m_inv = re.search(
            r"(?:číslo\s+faktury|číslo\s+dokladu|faktura\s*[-–]?\s*daňový\s+doklad\s*č\.?|daňový\s+doklad\s*č\.?|faktura\s*č\.?|ev\.\s*č\.?)\s*[:#]?\s*([A-Z0-9][A-Z0-9/\-]{2,29})",
            txt,
            re.IGNORECASE,
        )
        if m_inv:
            set_field("cislo_faktury", m_inv.group(1).strip(), _sub_bbox(line, m_inv.start(1), m_inv.end(1)))

        # Variabilní symbol
        m_vs = re.search(
            r"(?:variabilní\s+symbol|var\.?\s*symbol|\bVS\b)\s*:?\s*(\d{4,14})",
            txt,
            re.IGNORECASE,
        )
        if m_vs:
            set_field("vs", m_vs.group(1).strip(), _sub_bbox(line, m_vs.start(1), m_vs.end(1)))

        # Datum vystavení, splatnosti, DUZP
        m_vyst = re.search(r"(?:datum\s+vystavení|vystaveno(?:\s+dne)?)\s*:?\s*" + _DATE_RE.pattern, txt, re.IGNORECASE)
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

        # Bankovní účet dodavatele
        if party in {"dodavatel", "neutral"} and re.search(r"(?:\búč(?:et|tu)\b|\buc(?:et|tu)\b|\biban\b|bankovní)", low):
            m_acct = _CZ_BANK_RE.search(txt) or _IBAN_RE.search(txt)
            if m_acct:
                set_field(
                    "dodavatel_ucet",
                    normalize_bank_account(m_acct.group(1)),
                    _sub_bbox(line, m_acct.start(1), m_acct.end(1)),
                )

        # IČO a DIČ dodavatele / odběratele
        if re.search(r"\bič(?:o)?\b", low):
            m_ico = re.search(r"\bič(?:o)?\s*:?\s*(\d[\d\s]{6,10}\d)\b", txt, re.IGNORECASE)
            if m_ico:
                clean_ico = normalize_ico(m_ico.group(1))
                bbox = _sub_bbox(line, m_ico.start(1), m_ico.end(1))
                if party == "dodavatel" or "dodavatel" in low:
                    set_field("dodavatel_ico", clean_ico, bbox)
                elif party == "odberatel" or "odběratel" in low or "odberatel" in low:
                    set_field("odberatel_ico", clean_ico, bbox)

        if re.search(r"\bdič\b", low):
            m_dic = re.search(r"\bdič\s*:?\s*([A-Z]{2}\s*\d{8,10})\b", txt, re.IGNORECASE)
            if m_dic:
                clean_dic = normalize_dic(m_dic.group(1))
                bbox = _sub_bbox(line, m_dic.start(1), m_dic.end(1))
                if party == "dodavatel" or "dodavatel" in low:
                    set_field("dodavatel_dic", clean_dic, bbox)
                elif party == "odberatel" or "odběratel" in low or "odberatel" in low:
                    set_field("odberatel_dic", clean_dic, bbox)

        # Název strany a PSČ odběratele
        if party == "dodavatel" and "dodavatel_nazev" not in fields:
            stripped = re.sub(r"^(?:dodavatel|prodávající)\s*:?\s*", "", txt, flags=re.IGNORECASE).strip()
            if stripped and not re.search(r"^(?:ič|dič|účet|bank)", stripped.lower()):
                fields["dodavatel_nazev"] = stripped
        if party == "odberatel":
            if "odberatel_nazev" not in fields:
                stripped = re.sub(r"^(?:odběratel|odberatel|kupující|příjemce)\s*:?\s*", "", txt, flags=re.IGNORECASE).strip()
                if stripped and not re.search(r"^(?:ič|dič|psč)", stripped.lower()):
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
            set_field("mena", curr, _sub_bbox(line, m_curr_lbl.start(1), m_curr_lbl.end(1)))
            detected_currencies.append(curr)

        # Součty (bez DPH, DPH celkem, s DPH)
        m_net_lbl = re.search(r"(?:celkem\s+bez\s+dph|základ\s+daně\s+celkem|základ\s+dph|základ\s+daně)\s*:?", txt, re.IGNORECASE)
        if m_net_lbl:
            parsed = _extract_first_amount_on_line(line, m_net_lbl.end())
            if parsed is not None:
                val, curr, bbox = parsed
                set_field("celkem_bez_dph", val, bbox)
                if curr:
                    detected_currencies.append(curr)

        m_vat_lbl = re.search(r"(?:dph\s+celkem|celkem\s+dph|daň\s+celkem)\s*:?", txt, re.IGNORECASE)
        if m_vat_lbl:
            parsed = _extract_first_amount_on_line(line, m_vat_lbl.end())
            if parsed is not None:
                val, curr, bbox = parsed
                set_field("dph_celkem", val, bbox)
                if curr:
                    detected_currencies.append(curr)

        m_gross_lbl = re.search(
            r"(?:celkem\s+s\s+dph|celkem\s+k\s+úhradě|částka\s+k\s+úhradě)\s*:?",
            txt,
            re.IGNORECASE,
        )
        if m_gross_lbl:
            parsed = _extract_first_amount_on_line(line, m_gross_lbl.end())
            if parsed is not None:
                val, curr, bbox = parsed
                set_field("celkem_s_dph", val, bbox)
                if curr:
                    detected_currencies.append(curr)
                    if "mena" not in fields:
                        set_field("mena", curr, bbox)

    if "mena" not in fields and detected_currencies:
        fallback_bbox = source_bbox.get("celkem_s_dph") or _make_bbox(1, 40.0, 48.0, 60.0, 14.0)
        set_field("mena", detected_currencies[0], fallback_bbox)

    if polozky:
        # Agregovaný bounding box přes všechny řádky položek.
        min_x = min(item["source_bbox"]["x"] for item in polozky)
        min_y = min(item["source_bbox"]["y"] for item in polozky)
        max_r = max(item["source_bbox"]["x"] + item["source_bbox"]["w"] for item in polozky)
        max_b = max(item["source_bbox"]["y"] + item["source_bbox"]["h"] for item in polozky)
        source_bbox["polozky"] = _make_bbox(polozky[0]["source_bbox"]["page"], min_x, min_y, max_r - min_x, max_b - min_y)

    fields["polozky"] = polozky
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
) -> dict[str, Any]:
    """Tvrdá kontrola identity odběratele (`14180324`, `CZ14180324`, povolené firemní PSČ)."""
    fields, _ = _unwrap_fields(invoice_or_extracted)
    ico = normalize_ico(fields.get("odberatel_ico"))
    dic = normalize_dic(fields.get("odberatel_dic"))
    psc = normalize_psc(fields.get("odberatel_psc"))
    allowed_set = frozenset(normalize_psc(p) for p in allowed_psc)

    reasons: list[str] = []
    if ico != COMPANY_ICO:
        reasons.append(f"Očekáváno IČO odběratele '{COMPANY_ICO}', nalezeno '{ico or 'CHYBÍ'}'.")
    if dic != COMPANY_DIC:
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
        "odberatel_dic": dic,
        "odberatel_psc": psc,
    }


class LocalAdisRegistryClient:
    """Injektovatelný lokální/mock klient registru plátců DPH `ADIS` (ručení za DPH)."""

    def __init__(self, records: Mapping[str, Mapping[str, Any]] | None = None) -> None:
        self._by_dic: dict[str, dict[str, Any]] = {}
        self._by_ico: dict[str, dict[str, Any]] = {}
        if records:
            for key, rec in records.items():
                self.register_record(
                    dic=str(rec.get("dic") or key),
                    ico=str(rec.get("ico") or ""),
                    nespolehlivy_platce=rec.get("nespolehlivy_platce"),
                    zverejnene_ucty=rec.get("zverejnene_ucty") or (),
                    platce_dph=bool(rec.get("platce_dph", True)),
                    stav=str(rec.get("stav", "OK")),
                )

    def register_record(
        self,
        *,
        dic: str,
        ico: str = "",
        nespolehlivy_platce: bool | None = False,
        zverejnene_ucty: Iterable[str] = (),
        platce_dph: bool = True,
        stav: str = "OK",
    ) -> None:
        """Zaregistruje záznam dodavatele do lokálního mock `ADIS`."""
        clean_dic = normalize_dic(dic)
        clean_ico = normalize_ico(ico) or (clean_dic[2:] if clean_dic.startswith("CZ") else "")
        norm_accounts = [normalize_bank_account(acc) for acc in zverejnene_ucty if normalize_bank_account(acc)]
        payload = {
            "stav": stav,
            "dic": clean_dic,
            "ico": clean_ico,
            "platce_dph": platce_dph,
            "nespolehlivy_platce": nespolehlivy_platce,
            "zverejnene_ucty": norm_accounts,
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
    ) -> dict[str, Any] | None:
        """Vyhledá subjekt v registru `ADIS` a vrátí stav spolehlivosti a zveřejnění účtu."""
        clean_dic = normalize_dic(dic)
        clean_ico = normalize_ico(ico)
        rec = self._by_dic.get(clean_dic) or (self._by_ico.get(clean_ico) if clean_ico else None)
        if rec is None:
            return None
        norm_account = normalize_bank_account(account) if account else ""
        published = norm_account in rec["zverejnene_ucty"] if norm_account else False
        return {
            "stav": rec["stav"],
            "dic": rec["dic"],
            "ico": rec["ico"],
            "platce_dph": rec["platce_dph"],
            "nespolehlivy_platce": rec["nespolehlivy_platce"],
            "zverejnene_ucty": list(rec["zverejnene_ucty"]),
            "ucet_zverejnen": published,
            "overeny_ucet": norm_account,
        }


def _default_adis_client() -> LocalAdisRegistryClient:
    """Sestaví výchozí lokální `ADIS` registr pro vestavěné vzorové dodavatele."""
    client = LocalAdisRegistryClient()
    for inv in SAMPLE_20_INVOICES:
        gt = inv["ground_truth"]
        client.register_record(
            dic=gt["dodavatel_dic"],
            ico=gt["dodavatel_ico"],
            nespolehlivy_platce=False,
            zverejnene_ucty=[gt["dodavatel_ucet"]],
            platce_dph=True,
            stav="OK",
        )
    return client


def check_adis_reliability(
    invoice_or_extracted: Mapping[str, Any],
    *,
    adis_client: Any = None,
    unpublished_account_limit_czk: Decimal = ZAKONNY_LIMIT_NEZVEREJNENY_UCET_CZK,
    strict_unpublished_account: bool = False,
) -> dict[str, Any]:
    """Ověří v `ADIS`, zda dodavatel není nespolehlivý plátce a zda je bankovní účet zveřejněný."""
    fields, _ = _unwrap_fields(invoice_or_extracted)
    dic = normalize_dic(fields.get("dodavatel_dic"))
    ico = normalize_ico(fields.get("dodavatel_ico"))
    account = normalize_bank_account(fields.get("dodavatel_ucet"))
    gross_amount = parse_czech_decimal(fields.get("celkem_s_dph", "0"))
    limit = parse_czech_decimal(unpublished_account_limit_czk)

    client = adis_client if adis_client is not None else _default_adis_client()
    if hasattr(client, "lookup") and callable(client.lookup):
        adis_resp = client.lookup(dic=dic, ico=ico, account=account)
    elif callable(client):
        adis_resp = client(dic=dic, ico=ico, account=account)
    else:
        raise TypeError("adis_client musí implementovat metodu lookup(...) nebo být volatelný.")

    if not isinstance(adis_resp, Mapping) or adis_resp.get("stav") != "OK":
        return {
            "ok": False,
            "http_status": int(HTTPStatus.UNPROCESSABLE_ENTITY.value),
            "error_code": "ADIS_NEDOSTUPNY",
            "message": f"Registr ADIS nevrátil platnou odpověď pro DIČ '{dic}' (fail-closed).",
            "adis_response": adis_resp,
        }

    unreliable = adis_resp.get("nespolehlivy_platce")
    if unreliable is None or not isinstance(unreliable, bool):
        return {
            "ok": False,
            "http_status": int(HTTPStatus.UNPROCESSABLE_ENTITY.value),
            "error_code": "ADIS_NEDOSTUPNY",
            "message": "Stav spolehlivosti plátce v ADIS není jednoznačně znám (fail-closed).",
            "adis_response": dict(adis_resp),
        }

    if unreliable is True:
        return {
            "ok": False,
            "http_status": int(HTTPStatus.UNPROCESSABLE_ENTITY.value),
            "error_code": "ADIS_NESPOLEHLIVY_PLATCE",
            "message": f"Dodavatel {dic} je v registru ADIS označen jako nespolehlivý plátce DPH.",
            "adis_response": dict(adis_resp),
        }

    is_vat_payer = bool(adis_resp.get("platce_dph", True))
    if "ucet_zverejnen" in adis_resp:
        account_published = bool(adis_resp["ucet_zverejnen"])
    else:
        published_set = {normalize_bank_account(u) for u in adis_resp.get("zverejnene_ucty", [])}
        account_published = bool(account) and account in published_set

    warnings: list[str] = []
    if is_vat_payer and not account_published:
        if strict_unpublished_account or gross_amount > limit:
            return {
                "ok": False,
                "http_status": int(HTTPStatus.UNPROCESSABLE_ENTITY.value),
                "error_code": "ADIS_NEZVEREJNENY_UCET",
                "message": (
                    f"Bankovní účet '{account}' dodavatele '{dic}' není zveřejněn v ADIS "
                    f"(částka {gross_amount} Kč překračuje limit {limit} Kč nebo je zapnut přísný režim)."
                ),
                "adis_response": dict(adis_resp),
            }
        warnings.append(
            f"ADIS_UCET_NEZVEREJNEN_POD_LIMIT: účet '{account}' není v ADIS zveřejněn, částka {gross_amount} Kč <= {limit} Kč."
        )

    return {
        "ok": True,
        "http_status": int(HTTPStatus.OK.value),
        "dic": dic,
        "ico": ico,
        "account": account,
        "nespolehlivy_platce": False,
        "ucet_zverejnen": account_published,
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

    if rows_net_sum != header_net:
        return {
            "ok": False,
            "http_status": int(HTTPStatus.UNPROCESSABLE_ENTITY.value),
            "error_code": "CHYBA_ARITMETIKY",
            "message": f"Součet řádků bez DPH ({rows_net_sum}) != hlavička celkem_bez_dph ({header_net}).",
        }
    if header_net + header_vat != header_gross:
        return {
            "ok": False,
            "http_status": int(HTTPStatus.UNPROCESSABLE_ENTITY.value),
            "error_code": "CHYBA_ARITMETIKY",
            "message": f"Hlavička bez DPH ({header_net}) + DPH ({header_vat}) != celkem_s_dph ({header_gross}).",
        }
    if rows_vat_sum != header_vat or rows_gross_sum != header_gross:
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
    }


def validate_invoice_hard_guards(
    invoice_or_extracted: Mapping[str, Any],
    *,
    adis_client: Any = None,
    allowed_psc: Iterable[str] = ALLOWED_COMPANY_PSC,
    unpublished_account_limit_czk: Decimal = ZAKONNY_LIMIT_NEZVEREJNENY_UCET_CZK,
    strict_unpublished_account: bool = False,
) -> dict[str, Any]:
    """Spustí všechny tvrdé pojistky M-19: povinná pole, odběratele, IČO mod-11, aritmetiku i `ADIS`."""
    fields, source_bbox = _unwrap_fields(invoice_or_extracted)

    missing = [name for name in MANDATORY_FIELDS if name not in fields or fields[name] in ("", None)]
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

    customer_res = check_customer_identity(fields, allowed_psc=allowed_psc)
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
    )
    if not adis_res["ok"]:
        return adis_res

    return {
        "ok": True,
        "http_status": int(HTTPStatus.OK.value),
        "error_code": None,
        "message": "Všechny tvrdé pojistky M-19 (odběratel, IČO mod-11, aritmetika, ADIS) prošly.",
        "checks": {
            "customer": customer_res,
            "supplier_ico_mod11": True,
            "arithmetic": arith_res,
            "adis": adis_res,
            "bbox_fields_count": len(source_bbox),
        },
        "warnings": list(adis_res.get("warnings") or []),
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
    val = (
        dict(validation_result)
        if validation_result is not None
        else validate_invoice_hard_guards(fields, adis_client=adis_client)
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

    _add_xml_text(root, f"{{{ISDOC_NAMESPACE}}}DocumentType", "1")
    _add_xml_text(root, f"{{{ISDOC_NAMESPACE}}}ID", inv_id)
    _add_xml_text(root, f"{{{ISDOC_NAMESPACE}}}UUID", det_uuid)
    _add_xml_text(root, f"{{{ISDOC_NAMESPACE}}}IssuingSystem", f"{RELEASE_TAG} M-19 OCR")
    _add_xml_text(root, f"{{{ISDOC_NAMESPACE}}}IssueDate", fields["datum_vystaveni"])
    _add_xml_text(root, f"{{{ISDOC_NAMESPACE}}}TaxPointDate", fields["duzp"])
    _add_xml_text(root, f"{{{ISDOC_NAMESPACE}}}VATApplicable", "true")
    _add_xml_text(
        root,
        f"{{{ISDOC_NAMESPACE}}}Note",
        f"Predavka pripravena roli {prepared_by} pro {TARGET_ACCOUNTING_ORG}; prikaz k platbe pouze pres Decisions {APPROVER_JEDNATEL_PID}.",
    )
    _add_xml_text(root, f"{{{ISDOC_NAMESPACE}}}LocalCurrencyCode", _normalize_currency(str(fields["mena"])))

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
    _add_xml_text(cust_tax, f"{{{ISDOC_NAMESPACE}}}CompanyID", normalize_dic(fields["odberatel_dic"]))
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

        _add_xml_text(line_el, f"{{{ISDOC_NAMESPACE}}}LineExtensionAmount", str(net_line))
        _add_xml_text(line_el, f"{{{ISDOC_NAMESPACE}}}LineExtensionAmountTaxInclusive", str(gross_line))
        _add_xml_text(line_el, f"{{{ISDOC_NAMESPACE}}}LineExtensionTaxAmount", str(vat_line))
        _add_xml_text(line_el, f"{{{ISDOC_NAMESPACE}}}UnitPrice", str(parse_czech_decimal(item["cena_za_jednotku"])))
        cls_tax = ET.SubElement(line_el, f"{{{ISDOC_NAMESPACE}}}ClassifiedTaxCategory")
        _add_xml_text(cls_tax, f"{{{ISDOC_NAMESPACE}}}Percent", str(vat_rate))
        _add_xml_text(cls_tax, f"{{{ISDOC_NAMESPACE}}}VATCalculationMethod", "0")
        item_el = ET.SubElement(line_el, f"{{{ISDOC_NAMESPACE}}}Item")
        _add_xml_text(item_el, f"{{{ISDOC_NAMESPACE}}}Description", str(item["nazev"]))

        bucket = vat_buckets.setdefault(vat_rate, {"net": Decimal("0.00"), "vat": Decimal("0.00"), "gross": Decimal("0.00")})
        bucket["net"] += net_line
        bucket["vat"] += vat_line
        bucket["gross"] += gross_line

    tax_total = ET.SubElement(root, f"{{{ISDOC_NAMESPACE}}}TaxTotal")
    for rate in sorted(vat_buckets):
        sub = ET.SubElement(tax_total, f"{{{ISDOC_NAMESPACE}}}TaxSubTotal")
        _add_xml_text(sub, f"{{{ISDOC_NAMESPACE}}}TaxableAmount", str(vat_buckets[rate]["net"]))
        _add_xml_text(sub, f"{{{ISDOC_NAMESPACE}}}TaxAmount", str(vat_buckets[rate]["vat"]))
        _add_xml_text(sub, f"{{{ISDOC_NAMESPACE}}}TaxInclusiveAmount", str(vat_buckets[rate]["gross"]))
        cat = ET.SubElement(sub, f"{{{ISDOC_NAMESPACE}}}TaxCategory")
        _add_xml_text(cat, f"{{{ISDOC_NAMESPACE}}}Percent", str(rate))
    _add_xml_text(tax_total, f"{{{ISDOC_NAMESPACE}}}TaxAmount", str(parse_czech_decimal(fields["dph_celkem"])))

    monetary = ET.SubElement(root, f"{{{ISDOC_NAMESPACE}}}LegalMonetaryTotal")
    _add_xml_text(monetary, f"{{{ISDOC_NAMESPACE}}}TaxExclusiveAmount", str(parse_czech_decimal(fields["celkem_bez_dph"])))
    _add_xml_text(monetary, f"{{{ISDOC_NAMESPACE}}}TaxInclusiveAmount", str(parse_czech_decimal(fields["celkem_s_dph"])))
    _add_xml_text(monetary, f"{{{ISDOC_NAMESPACE}}}PayableAmount", str(parse_czech_decimal(fields["celkem_s_dph"])))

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
    adis = _default_adis_client()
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

    unreliable_adis = _default_adis_client()
    unreliable_adis.register_record(
        dic=extracted_samples[0]["fields"]["dodavatel_dic"],
        ico=extracted_samples[0]["fields"]["dodavatel_ico"],
        nespolehlivy_platce=True,
        zverejnene_ucty=[extracted_samples[0]["fields"]["dodavatel_ucet"]],
    )
    res_unreliable = validate_invoice_hard_guards(extracted_samples[0], adis_client=unreliable_adis)

    unpub_adis = _default_adis_client()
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
