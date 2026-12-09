#!/usr/bin/env python3
"""Mobilní režim Elektro WMS („Jednoduchý sklad“ pro servisní vozy VAN-*) a čtečka GS1 (krok M-14).

Čistý Python 3.10+ (pouze standardní knihovna), bez externích závislostí.
Rozšiřuje centrální sklad `MAIN-101` (`db_eshop`) pro výjezdy servisních vozů (`VAN-01`, `VAN-02`, ...)
a napojuje je na spis zakázky `POL-RRRR-NNNNN` (`db_erp_lhutnik`, release `Polarita-4.5`):
  1. Dekodér `GS1` čárových/QR kódů (`parse_gs1_code`) podporující `GS1 AI` `(01)` GTIN,
     `(10)` šarže/LOT, `(21)` sériové číslo, `(310x)` délka/hmotnost s desetinným posunem,
     `(37)` počet kusů, FNC1 (`\\x1d`) i závorkovou notaci.
  2. Okamžitý atomický výdej ze skladu `VAN-*` na spis `POL-RRRR-NNNNN` se zákazem
     záporného stavu (`HTTP 422 NEDOSTATEK_ZASOBY`), přesnou evidencí kabelových bubnů
     v milimetrech (`mm`) a metrech (`m`) a automatickým promítnutím do nákladů zakázky
     a hrubé marže spisu (přesná aritmetika `Decimal`).
  3. Prahování pro `Decisions`: běžný drobný výdej ze zásoby vozu `VAN-*` se zapíše jako
     auditovaný skladový pohyb na zakázku; doobjednávka, odpis, cenová mutace nebo výdej
     nad prahovou hodnotou odchází výhradně jako `pending` návrh do `Decisions`.
  4. Mobilní HTML rozhraní (`render_van_wms_html`) s kamerovým/klávesnicovým GS1 skenerem
     a přehledem kabelových bubnů.
"""

from __future__ import annotations

import argparse
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
from html import escape
import json
import os
from pathlib import Path
import re
import sys
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

PRAGUE_TZ = ZoneInfo("Europe/Prague")
RELEASE_TAG = "Polarita-4.5"

CASE_ID_RE = re.compile(r"^POL-[0-9]{4}-[0-9]{5}$")
VAN_CODE_RE = re.compile(r"^VAN-[0-9]{2,3}$")
STOCK_LOCATION_RE = re.compile(r"^(?:VAN-[0-9]{2,3}|SKLAD-[A-Z0-9_-]{2,32}|MAIN-[0-9]{2,4})$")
CENTRAL_WAREHOUSE_CODE = "MAIN-101"
DEFAULT_MAIN_WAREHOUSE = "SKLAD-HLAVNI"
SKU_RE = re.compile(r"^[A-Za-z0-9._-]{2,64}$")
GTIN_RE = re.compile(r"^[0-9]{14}$")
EAN_GTIN_RE = re.compile(r"^[0-9]{8,14}$")
ALLOWED_UNITS: frozenset[str] = frozenset({"ks", "m", "bal", "sada", "kg", "l"})
CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
SAFE_REF_RE = re.compile(r"[^A-Za-z0-9._:/-]+")
PERSON_NO_MIN = 1001
PERSON_NO_MAX = 9999

FNC1 = "\x1d"
SYMBOLOGY_PREFIX_RE = re.compile(r"^\](?:C1|d2|Q3|e0)")
PAREN_TOKEN_RE = re.compile(r"\(([0-9]{2,4})\)")

# Pevná délka vybraných GS1 AI bez nutnosti oddělovače FNC1 v surovém řetězci.
FIXED_LENGTH_GS1_AI: dict[str, int] = {
    "00": 18,
    "01": 14,
    "02": 14,
    "11": 6,
    "12": 6,
    "13": 6,
    "15": 6,
    "16": 6,
    "17": 6,
    "20": 2,
}
VARIABLE_LENGTH_GS1_AI: frozenset[str] = frozenset({"10", "21", "30", "37"})

DEFAULT_DECISIONS_THRESHOLD_CZK = Decimal("10000.00")
CZK_QUANT = Decimal("0.01")
M_QUANT = Decimal("0.001")


class VanWmsProblem(Exception):
    """Doménová chyba skladu VAN-* s HTTP stavem a strojovým kódem chyby."""

    def __init__(
        self,
        status: int,
        message: str,
        *,
        error_code: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.error_code = error_code
        self.details = dict(details or {})
        self.details.setdefault("error_code", error_code)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "error": self.message,
            "error_code": self.error_code,
            "details": self.details,
        }


def _prague_now_iso() -> str:
    return datetime.now(PRAGUE_TZ).isoformat(timespec="seconds")


def _to_decimal(value: Decimal | int | float | str, field_name: str) -> Decimal:
    if isinstance(value, bool):
        raise VanWmsProblem(400, f"Pole '{field_name}' nesmí být bool.", error_code="NEPLATNY_VSTUP")
    if isinstance(value, Decimal):
        dec = value
    else:
        try:
            dec = Decimal(str(value).strip().replace(",", "."))
        except (InvalidOperation, ValueError) as exc:
            raise VanWmsProblem(
                400,
                f"Pole '{field_name}' musí být platné desetinné číslo.",
                error_code="NEPLATNY_VSTUP",
            ) from exc
    if not dec.is_finite():
        raise VanWmsProblem(400, f"Pole '{field_name}' není konečné číslo.", error_code="NEPLATNY_VSTUP")
    return dec


def _q_czk(amount: Decimal) -> Decimal:
    return amount.quantize(CZK_QUANT, rounding=ROUND_HALF_UP)


def _q_meters(meters: Decimal) -> Decimal:
    return meters.quantize(M_QUANT, rounding=ROUND_HALF_UP)


def meters_to_mm(meters: Decimal | int | float | str) -> int:
    """Převede délku v metrech přesně na celočíselné milimetry (1 m = 1000 mm)."""
    dec_m = _to_decimal(meters, "length_m")
    if dec_m <= 0:
        raise VanWmsProblem(400, "Délka kabelu musí být kladná.", error_code="NEPLATNA_DELKA")
    mm_dec = (dec_m * Decimal("1000")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return int(mm_dec)


def mm_to_meters(mm: int) -> Decimal:
    """Převede milimetry na přesnou délku v metrech (`Decimal`)."""
    return (Decimal(mm) / Decimal("1000")).quantize(M_QUANT, rounding=ROUND_HALF_UP)


def validate_case_id(case_id: str) -> str:
    cleaned = str(case_id or "").strip().upper()
    if not CASE_ID_RE.fullmatch(cleaned):
        raise VanWmsProblem(
            400,
            f"Neplatné číslo spisu '{case_id}' (očekáváno POL-RRRR-NNNNN).",
            error_code="NEPLATNY_SPIS",
        )
    return cleaned


def validate_warehouse_code(code: str) -> str:
    """Ověří kód skladu nebo servisního vozu (`VAN-01`, `SKLAD-HLAVNI`, `MAIN-101`)."""
    cleaned = str(code or "").strip().upper()
    if not STOCK_LOCATION_RE.fullmatch(cleaned):
        raise VanWmsProblem(
            400,
            f"Neplatný kód skladu nebo vozu '{code}' (očekáváno např. VAN-01, SKLAD-HLAVNI nebo MAIN-101).",
            error_code="NEPLATNY_SKLAD",
        )
    return cleaned


def validate_van_code(van_code: str) -> str:
    cleaned = str(van_code or "").strip().upper()
    if not STOCK_LOCATION_RE.fullmatch(cleaned):
        raise VanWmsProblem(
            400,
            f"Neplatný kód skladu nebo servisního vozu '{van_code}' (očekáváno VAN-01 až VAN-999, SKLAD-* nebo MAIN-*).",
            error_code="NEPLATNY_SKLAD_VOZU",
        )
    return cleaned


def validate_sku(sku: str) -> str:
    cleaned = str(sku or "").strip().upper()
    if not cleaned or not SKU_RE.fullmatch(cleaned):
        raise VanWmsProblem(
            400,
            f"Neplatné SKU '{sku}' (povoleny 2–64 znaky A-Z, 0-9, '.', '_', '-').",
            error_code="NEPLATNE_SKU",
        )
    return cleaned


def validate_unit(unit: str) -> str:
    cleaned = str(unit or "").strip().lower()
    if cleaned not in ALLOWED_UNITS:
        allowed_txt = ", ".join(sorted(ALLOWED_UNITS))
        raise VanWmsProblem(
            400,
            f"Neplatná měrná jednotka '{unit}' (povolené: {allowed_txt}).",
            error_code="NEPLATNA_JEDNOTKA",
        )
    return cleaned


def validate_ean_gtin(code: str) -> str:
    cleaned = str(code or "").strip()
    if not cleaned:
        return ""
    if not EAN_GTIN_RE.fullmatch(cleaned):
        raise VanWmsProblem(
            400,
            f"Neplatný EAN/GTIN '{code}' (očekáváno 8 až 14 číslic).",
            error_code="NEPLATNY_GTIN",
        )
    return cleaned


def sanitize_text(
    value: Any,
    *,
    field_name: str,
    max_len: int = 160,
    required: bool = False,
) -> str:
    """Vyčistí vstupní text od řídicích znaků, NUL bajtů a nadbytečných mezer."""
    raw = "" if value is None else str(value)
    if "\x00" in raw:
        raise VanWmsProblem(
            400,
            f"Pole '{field_name}' obsahuje nepovolený NUL znak.",
            error_code="NEPLATNY_VSTUP",
        )
    cleaned = " ".join(CONTROL_CHARS_RE.sub(" ", raw).split())
    if required and not cleaned:
        raise VanWmsProblem(
            400,
            f"Pole '{field_name}' je povinné a nesmí být prázdné.",
            error_code="CHYBI_POVINNE_POLE",
        )
    if len(cleaned) > max_len:
        raise VanWmsProblem(
            400,
            f"Pole '{field_name}' překračuje maximální délku {max_len} znaků.",
            error_code="PRILIS_DLOUHY_TEXT",
        )
    return cleaned


def build_receipt_ref(document_no: str = "") -> str:
    """Sestaví bezpečný referenční kód příjmu pro sloupec `spis_id` v `van_pohyb`."""
    clean_doc = sanitize_text(document_no, field_name="document_no", max_len=64)
    if not clean_doc:
        return "PRIJEM"
    safe_doc = SAFE_REF_RE.sub("-", clean_doc).strip("-")
    if not safe_doc:
        return "PRIJEM"
    return f"PRIJEM:{safe_doc[:96]}"


def validate_person_no(person_no: int) -> int:
    if isinstance(person_no, bool) or not isinstance(person_no, int):
        raise VanWmsProblem(400, "Osobní číslo musí být celé číslo.", error_code="NEPLATNA_OSOBA")
    if person_no < PERSON_NO_MIN or person_no > PERSON_NO_MAX:
        raise VanWmsProblem(
            400,
            f"Osobní číslo musí být v rozsahu {PERSON_NO_MIN}–{PERSON_NO_MAX}.",
            error_code="NEPLATNA_OSOBA",
        )
    return person_no


def _gtin_check_digit_valid(gtin: str) -> bool:
    if not GTIN_RE.fullmatch(gtin):
        return False
    digits = [int(ch) for ch in gtin]
    total = 0
    for idx, digit in enumerate(reversed(digits[:-1])):
        total += digit * (3 if idx % 2 == 0 else 1)
    expected = (10 - (total % 10)) % 10
    return expected == digits[-1]


def _is_measure_gs1_ai(ai_code: str) -> bool:
    """Rozpozná 4místné GS1 AI měrné jednotky (např. 310x hmotnost/délka, 311x délka)."""
    return len(ai_code) == 4 and ai_code[:3] in {"310", "311"} and ai_code[3].isdigit()


def _parse_parenthesized_gs1(cleaned: str) -> list[tuple[str, str]]:
    matches = list(PAREN_TOKEN_RE.finditer(cleaned))
    if not matches or matches[0].start() != 0:
        raise VanWmsProblem(
            400,
            "Závorkový GS1 kód musí začínat aplikačním identifikátorem v závorce, např. (01).",
            error_code="NEPLATNY_GS1_KOD",
        )
    pairs: list[tuple[str, str]] = []
    for idx, match in enumerate(matches):
        ai_code = match.group(1)
        val_start = match.end()
        val_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(cleaned)
        raw_val = cleaned[val_start:val_end].replace(FNC1, "").strip()
        if not raw_val:
            raise VanWmsProblem(
                400,
                f"Prázdná hodnota pro GS1 AI ({ai_code}).",
                error_code="NEPLATNY_GS1_KOD",
            )
        pairs.append((ai_code, raw_val))
    return pairs


def _parse_fnc1_gs1(cleaned: str) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    pos = 0
    length = len(cleaned)
    while pos < length:
        while pos < length and cleaned[pos] == FNC1:
            pos += 1
        if pos >= length:
            break
        if pos + 2 > length or not cleaned[pos:pos + 2].isdigit():
            raise VanWmsProblem(
                400,
                f"Neplatný GS1 AI identifikátor na pozici {pos}.",
                error_code="NEPLATNY_GS1_KOD",
            )
        ai2 = cleaned[pos:pos + 2]
        ai4 = cleaned[pos:pos + 4] if pos + 4 <= length else ""

        if ai2 in FIXED_LENGTH_GS1_AI:
            fixed_len = FIXED_LENGTH_GS1_AI[ai2]
            start = pos + 2
            end = start + fixed_len
            if end > length:
                raise VanWmsProblem(
                    400,
                    f"Zkrácená hodnota pro pevný GS1 AI ({ai2}).",
                    error_code="NEPLATNY_GS1_KOD",
                )
            pairs.append((ai2, cleaned[start:end]))
            pos = end
            continue

        if _is_measure_gs1_ai(ai4):
            start = pos + 4
            end = start + 6
            if end > length:
                raise VanWmsProblem(
                    400,
                    f"Zkrácená hodnota pro měrný GS1 AI ({ai4}).",
                    error_code="NEPLATNY_GS1_KOD",
                )
            pairs.append((ai4, cleaned[start:end]))
            pos = end
            continue

        if ai2 in VARIABLE_LENGTH_GS1_AI:
            start = pos + 2
            sep_idx = cleaned.find(FNC1, start)
            if sep_idx == -1:
                raw_val = cleaned[start:]
                pos = length
            else:
                raw_val = cleaned[start:sep_idx]
                pos = sep_idx + 1
            if not raw_val:
                raise VanWmsProblem(
                    400,
                    f"Prázdná hodnota pro proměnlivý GS1 AI ({ai2}).",
                    error_code="NEPLATNY_GS1_KOD",
                )
            pairs.append((ai2, raw_val))
            continue

        raise VanWmsProblem(
            400,
            f"Nepodporovaný GS1 AI '{ai2}' na pozici {pos}.",
            error_code="NEPLATNY_GS1_KOD",
        )
    return pairs


def parse_gs1_code(raw_code: str) -> dict[str, Any]:
    """Dekóduje GS1 čárový/QR kód (FNC1 `\\x1d` i závorkovou notaci).

    Podporované GS1 AI:
      - `(01)` GTIN (14 číslic)
      - `(10)` šarže / LOT
      - `(21)` sériové číslo
      - `(310x)` / `(311x)` délka nebo hmotnost (6 číslic s `x` desetinnými místy)
      - `(37)` počet kusů
    """
    if not isinstance(raw_code, str) or not raw_code.strip():
        raise VanWmsProblem(400, "Prázdný GS1 kód.", error_code="NEPLATNY_GS1_KOD")

    cleaned = raw_code.strip()
    symbology = None
    sym_match = SYMBOLOGY_PREFIX_RE.match(cleaned)
    if sym_match:
        symbology = sym_match.group(0)
        cleaned = cleaned[sym_match.end():]

    if "(" in cleaned:
        notation = "parenthesized"
        pairs = _parse_parenthesized_gs1(cleaned)
    else:
        notation = "fnc1"
        pairs = _parse_fnc1_gs1(cleaned)

    if not pairs:
        raise VanWmsProblem(400, "GS1 kód neobsahuje žádný platný GS1 AI.", error_code="NEPLATNY_GS1_KOD")

    ais: dict[str, str] = {}
    warnings: list[str] = []
    gtin: str | None = None
    lot: str | None = None
    serial_number: str | None = None
    measure_value: str | None = None
    measure_decimals: int | None = None
    measure_ai: str | None = None
    quantity: int | None = None

    for ai_code, raw_val in pairs:
        ais[ai_code] = raw_val
        if ai_code == "01":
            if not GTIN_RE.fullmatch(raw_val):
                raise VanWmsProblem(
                    400,
                    f"GS1 AI (01) GTIN musí mít 14 číslic, obdrženo '{raw_val}'.",
                    error_code="NEPLATNY_GS1_KOD",
                )
            gtin = raw_val
            if not _gtin_check_digit_valid(gtin):
                warnings.append(f"GTIN {gtin} nemá platnou kontrolní číslici GS1.")
        elif ai_code == "10":
            if len(raw_val) > 20:
                raise VanWmsProblem(400, "GS1 AI (10) šarže překračuje 20 znaků.", error_code="NEPLATNY_GS1_KOD")
            lot = raw_val
        elif ai_code == "21":
            if len(raw_val) > 20:
                raise VanWmsProblem(400, "GS1 AI (21) sériové číslo překračuje 20 znaků.", error_code="NEPLATNY_GS1_KOD")
            serial_number = raw_val
        elif _is_measure_gs1_ai(ai_code):
            if not re.fullmatch(r"[0-9]{6}", raw_val):
                raise VanWmsProblem(
                    400,
                    f"GS1 AI ({ai_code}) vyžaduje 6 číslic, obdrženo '{raw_val}'.",
                    error_code="NEPLATNY_GS1_KOD",
                )
            measure_decimals = int(ai_code[3])
            measure_ai = ai_code
            raw_measure = Decimal(int(raw_val)) / (Decimal(10) ** measure_decimals)
            measure_str = format(raw_measure, "f")
            if "." in measure_str:
                measure_str = measure_str.rstrip("0").rstrip(".")
            measure_value = measure_str
        elif ai_code == "37":
            if not re.fullmatch(r"[0-9]{1,8}", raw_val) or int(raw_val) <= 0:
                raise VanWmsProblem(
                    400,
                    f"GS1 AI (37) počet kusů musí být kladné celé číslo, obdrženo '{raw_val}'.",
                    error_code="NEPLATNY_GS1_KOD",
                )
            quantity = int(raw_val)

    return {
        "raw": raw_code,
        "notation": notation,
        "symbology": symbology,
        "ais": ais,
        "gtin": gtin,
        "lot": lot,
        "batch": lot,
        "serial_number": serial_number,
        "measure_ai": measure_ai,
        "measure_decimals": measure_decimals,
        "measure_value": measure_value,
        "quantity": quantity,
        "warnings": warnings,
    }


@dataclass
class VanStockItem:
    """Skladová karta materiálu nebo kabelového bubnu na servisním voze `VAN-*`."""

    van_code: str
    sku: str
    name: str
    gtin: str
    unit: str  # "ks" | "m" | "bal" | "sada"
    unit_cost_czk: Decimal
    unit_price_czk: Decimal
    quantity: Decimal = Decimal("0")
    is_cable_drum: bool = False
    drum_id: str | None = None
    lot: str | None = None
    serial_number: str | None = None
    initial_mm: int = 0
    remaining_mm: int = 0

    def __post_init__(self) -> None:
        self.van_code = validate_warehouse_code(self.van_code)
        self.sku = validate_sku(self.sku)
        self.name = sanitize_text(self.name, field_name="name", max_len=160, required=True)
        self.gtin = validate_ean_gtin(self.gtin)
        self.unit = validate_unit(self.unit)
        self.unit_cost_czk = _q_czk(_to_decimal(self.unit_cost_czk, "unit_cost_czk"))
        self.unit_price_czk = _q_czk(_to_decimal(self.unit_price_czk, "unit_price_czk"))
        self.quantity = _to_decimal(self.quantity, "quantity")
        if self.unit_cost_czk < Decimal("0.00"):
            raise VanWmsProblem(400, "Jednotková nákupní cena nesmí být záporná.", error_code="ZAPORNA_CENA")
        if self.unit_price_czk < Decimal("0.00"):
            raise VanWmsProblem(400, "Jednotková prodejní cena nesmí být záporná.", error_code="ZAPORNA_CENA")
        if self.quantity < Decimal("0"):
            raise VanWmsProblem(400, "Množství na skladě nesmí být záporné.", error_code="ZAPORNE_MNOZSTVI")
        if self.is_cable_drum:
            if self.remaining_mm < 0 or self.initial_mm < 0:
                raise VanWmsProblem(400, "Délka bubnu v mm nesmí být záporná.", error_code="NEPLATNA_DELKA")
            self.unit = "m"
            self.quantity = mm_to_meters(self.remaining_mm)

    def to_dict(self) -> dict[str, Any]:
        return {
            "van_code": self.van_code,
            "sku": self.sku,
            "name": self.name,
            "gtin": self.gtin,
            "unit": self.unit,
            "unit_cost_czk": str(self.unit_cost_czk),
            "unit_price_czk": str(self.unit_price_czk),
            "quantity": str(self.quantity),
            "is_cable_drum": self.is_cable_drum,
            "drum_id": self.drum_id,
            "lot": self.lot,
            "serial_number": self.serial_number,
            "initial_mm": self.initial_mm,
            "remaining_mm": self.remaining_mm,
            "remaining_m": str(mm_to_meters(self.remaining_mm)) if self.is_cable_drum else None,
        }


@dataclass
class CaseFinancialState:
    """Finanční přehled spisu `POL-RRRR-NNNNN` pro náklady a hrubou marži."""

    case_id: str
    title: str
    revenue_czk: Decimal
    labor_cost_czk: Decimal = Decimal("0.00")
    material_cost_czk: Decimal = Decimal("0.00")
    issued_lines: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.case_id = validate_case_id(self.case_id)
        self.revenue_czk = _q_czk(_to_decimal(self.revenue_czk, "revenue_czk"))
        self.labor_cost_czk = _q_czk(_to_decimal(self.labor_cost_czk, "labor_cost_czk"))
        self.material_cost_czk = _q_czk(_to_decimal(self.material_cost_czk, "material_cost_czk"))
        if self.revenue_czk < Decimal("0.00"):
            raise VanWmsProblem(400, "Výnos spisu nesmí být záporný.", error_code="ZAPORNY_VYNOS")
        if self.labor_cost_czk < Decimal("0.00") or self.material_cost_czk < Decimal("0.00"):
            raise VanWmsProblem(400, "Náklady spisu nesmí být záporné.", error_code="ZAPORNE_NAKLADY")

    def summary(self) -> dict[str, Any]:
        total_cost = _q_czk(self.labor_cost_czk + self.material_cost_czk)
        gross_margin = _q_czk(self.revenue_czk - total_cost)
        if self.revenue_czk > Decimal("0.00"):
            margin_pct = ((gross_margin / self.revenue_czk) * Decimal("100")).quantize(
                CZK_QUANT, rounding=ROUND_HALF_UP
            )
        else:
            margin_pct = Decimal("0.00")
        return {
            "case_id": self.case_id,
            "title": self.title,
            "revenue_czk": str(self.revenue_czk),
            "labor_cost_czk": str(self.labor_cost_czk),
            "material_cost_czk": str(self.material_cost_czk),
            "total_cost_czk": str(total_cost),
            "gross_margin_czk": str(gross_margin),
            "gross_margin_pct": str(margin_pct),
            "issued_count": len(self.issued_lines),
        }


class VanWmsService:
    """Atomická doménová služba pro dodávkový „Jednoduchý sklad“ (`VAN-*`)."""

    def __init__(self, decisions_threshold_czk: Decimal | str = DEFAULT_DECISIONS_THRESHOLD_CZK) -> None:
        self.decisions_threshold_czk = _q_czk(_to_decimal(decisions_threshold_czk, "decisions_threshold_czk"))
        self.stock: dict[tuple[str, str], VanStockItem] = {}
        self.cases: dict[str, CaseFinancialState] = {}
        self.movements: list[dict[str, Any]] = []
        self.audit_log: list[dict[str, Any]] = []
        self.decisions_queue: list[dict[str, Any]] = []
        self._idempotency_cache: dict[str, dict[str, Any]] = {}

    def register_stock_item(self, item: VanStockItem) -> None:
        key = (item.van_code, item.sku)
        self.stock[key] = item

    def register_case(self, case: CaseFinancialState) -> None:
        self.cases[case.case_id] = case

    def get_stock_item(self, van_code: str, sku: str) -> VanStockItem:
        van = validate_van_code(van_code)
        item = self.stock.get((van, sku))
        if item is None:
            raise VanWmsProblem(
                404,
                f"Položka '{sku}' není na skladě vozu '{van}'.",
                error_code="POLOZKA_NENALEZENA",
                details={"van_code": van, "sku": sku},
            )
        return item

    def find_by_gs1(self, van_code: str, parsed_gs1: dict[str, Any]) -> VanStockItem:
        van = validate_van_code(van_code)
        gtin = str(parsed_gs1.get("gtin") or "").strip()
        lot = str(parsed_gs1.get("lot") or "").strip() or None
        if not gtin:
            raise VanWmsProblem(
                400,
                "GS1 kód neobsahuje povinný identifikátor (01) GTIN.",
                error_code="CHYBI_GTIN",
                details={"van_code": van},
            )
        candidates = [
            item
            for (v_code, _sku), item in self.stock.items()
            if v_code == van and item.gtin == gtin
        ]
        if lot is not None:
            candidates = [item for item in candidates if item.lot == lot]
        if not candidates:
            raise VanWmsProblem(
                404,
                f"Na voze {van} nebyla nalezena položka pro GTIN '{gtin}'"
                + (f" a šarži (10) '{lot}'" if lot else "")
                + ".",
                error_code="POLOZKA_NENALEZENA",
                details={"van_code": van, "gtin": gtin, "lot": lot},
            )
        return candidates[0]

    def _append_audit(self, event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        prev_hash = self.audit_log[-1]["sha256"] if self.audit_log else "0" * 64
        record_body = {
            "event_id": f"AUD-{len(self.audit_log) + 1:06d}",
            "timestamp": _prague_now_iso(),
            "event_type": event_type,
            "prev_sha256": prev_hash,
            "payload": payload,
        }
        canonical = json.dumps(record_body, ensure_ascii=False, sort_keys=True)
        record_body["sha256"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        self.audit_log.append(record_body)
        return record_body

    def _enqueue_decision(
        self,
        *,
        proposal_type: str,
        van_code: str,
        requested_by_person_no: int,
        reason: str,
        amount_czk: Decimal,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        decision_id = f"DEC-VAN-{len(self.decisions_queue) + 1:05d}"
        entry = {
            "decision_id": decision_id,
            "status": "pending",
            "mutation_confirm_required": True,
            "approver_person_no": 1001,
            "proposal_type": proposal_type,
            "van_code": van_code,
            "requested_by_person_no": requested_by_person_no,
            "amount_czk": str(_q_czk(amount_czk)),
            "reason": reason,
            "payload": payload,
            "created_at": _prague_now_iso(),
        }
        self.decisions_queue.append(entry)
        self._append_audit("DECISIONS_PROPOSAL_CREATED", entry)
        return entry

    def _resolve_line_request(
        self,
        van_code: str,
        line: dict[str, Any],
    ) -> tuple[VanStockItem, dict[str, Any] | None, Decimal, int | None]:
        gs1_parsed: dict[str, Any] | None = None
        if line.get("gs1_code"):
            gs1_parsed = parse_gs1_code(str(line["gs1_code"]))
            if line.get("sku"):
                item = self.get_stock_item(van_code, str(line["sku"]))
            else:
                item = self.find_by_gs1(van_code, gs1_parsed)
        else:
            sku = str(line.get("sku") or "").strip()
            item = self.get_stock_item(van_code, sku)

        if item.is_cable_drum:
            if line.get("length_mm") is not None:
                raw_mm = line["length_mm"]
                if isinstance(raw_mm, bool) or not isinstance(raw_mm, int) or raw_mm <= 0:
                    raise VanWmsProblem(
                        400,
                        "Pole 'length_mm' musí být kladné celé číslo.",
                        error_code="NEPLATNA_DELKA",
                    )
                issued_mm = raw_mm
            elif line.get("length_m") is not None:
                issued_mm = meters_to_mm(line["length_m"])
            elif gs1_parsed and gs1_parsed.get("measure_value") is not None:
                issued_mm = meters_to_mm(gs1_parsed["measure_value"])
            else:
                raise VanWmsProblem(
                    400,
                    f"Kabelový buben '{item.sku}' vyžaduje délku v mm (`length_mm`) nebo v m (`length_m`).",
                    error_code="NEPLATNA_DELKA",
                )
            issued_qty = mm_to_meters(issued_mm)
            return item, gs1_parsed, issued_qty, issued_mm

        if line.get("quantity") is not None:
            qty = _to_decimal(line["quantity"], "quantity")
        elif gs1_parsed and gs1_parsed.get("quantity") is not None:
            qty = Decimal(gs1_parsed["quantity"])
        else:
            qty = Decimal("1")

        if qty <= 0:
            raise VanWmsProblem(400, "Množství pro výdej musí být kladné.", error_code="NEPLATNE_MNOZSTVI")
        return item, gs1_parsed, qty, None

    def issue_to_case(
        self,
        *,
        van_code: str,
        case_id: str,
        person_no: int,
        items: list[dict[str, Any]],
        note: str = "",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Atomicky vydá 1..N položek z vozu `VAN-*` na spis `POL-RRRR-NNNNN`.

        - Záporný stav zásoby (kusy i mm bubnu) odmítá `HTTP 422 NEDOSTATEK_ZASOBY`.
        - Při selhání jakékoli položky vrací celý stav před transakcí (atomický rollback).
        - Drobné výdeje do prahu `Decisions` zapíše ihned s auditem a přepočtem marže spisu;
          výdeje nad prahem směruje jako `pending` návrh do `Decisions`.
        """
        clean_idem: str | None = None
        if idempotency_key is not None:
            clean_idem = str(idempotency_key).strip()
            if not clean_idem:
                raise VanWmsProblem(400, "Prázdný idempotency_key.", error_code="NEPLATNY_IDEMPOTENCY_KEY")
            cached = self._idempotency_cache.get(clean_idem)
            if cached is not None:
                return {**deepcopy(cached), "idempotent_replay": True}

        van = validate_van_code(van_code)
        case_norm = validate_case_id(case_id)
        person = validate_person_no(person_no)
        if not items:
            raise VanWmsProblem(400, "Seznam položek k výdeji nesmí být prázdný.", error_code="PRAZDNY_VYDEJ")
        if case_norm not in self.cases:
            raise VanWmsProblem(
                404,
                f"Spis '{case_norm}' nebyl nalezen.",
                error_code="SPIS_NENALEZEN",
                details={"case_id": case_norm},
            )

        stock_snapshot = deepcopy(self.stock)
        cases_snapshot = deepcopy(self.cases)

        try:
            prepared_lines: list[dict[str, Any]] = []
            batch_cost = Decimal("0.00")

            for raw_line in items:
                item, gs1_parsed, issued_qty, issued_mm = self._resolve_line_request(van, raw_line)

                if item.is_cable_drum:
                    assert issued_mm is not None
                    if item.remaining_mm < issued_mm:
                        raise VanWmsProblem(
                            422,
                            (
                                f"Nedostatek kabelu na bubnu {item.drum_id or item.sku} ({van}): "
                                f"zbývá {item.remaining_mm} mm ({mm_to_meters(item.remaining_mm)} m), "
                                f"požadováno {issued_mm} mm ({issued_qty} m)."
                            ),
                            error_code="NEDOSTATEK_ZASOBY",
                            details={
                                "van_code": van,
                                "sku": item.sku,
                                "drum_id": item.drum_id,
                                "available_mm": item.remaining_mm,
                                "requested_mm": issued_mm,
                            },
                        )
                    item.remaining_mm -= issued_mm
                    item.quantity = mm_to_meters(item.remaining_mm)
                    line_cost = _q_czk((Decimal(issued_mm) / Decimal("1000")) * item.unit_cost_czk)
                else:
                    if item.quantity < issued_qty:
                        raise VanWmsProblem(
                            422,
                            (
                                f"Nedostatek zásoby položky {item.sku} na {van}: "
                                f"skladem {item.quantity} {item.unit}, požadováno {issued_qty} {item.unit}."
                            ),
                            error_code="NEDOSTATEK_ZASOBY",
                            details={
                                "van_code": van,
                                "sku": item.sku,
                                "available": str(item.quantity),
                                "requested": str(issued_qty),
                            },
                        )
                    item.quantity -= issued_qty
                    line_cost = _q_czk(issued_qty * item.unit_cost_czk)

                batch_cost = _q_czk(batch_cost + line_cost)
                prepared_lines.append(
                    {
                        "sku": item.sku,
                        "name": item.name,
                        "gtin": item.gtin,
                        "unit": item.unit,
                        "quantity": str(issued_qty),
                        "is_cable_drum": item.is_cable_drum,
                        "drum_id": item.drum_id,
                        "issued_mm": issued_mm,
                        "remaining_mm_after": item.remaining_mm if item.is_cable_drum else None,
                        "remaining_m_after": str(item.quantity) if item.is_cable_drum else None,
                        "remaining_qty_after": str(item.quantity),
                        "unit_cost_czk": str(item.unit_cost_czk),
                        "line_cost_czk": str(line_cost),
                        "gs1": gs1_parsed,
                    }
                )

            # Výdej nad prahem odchází pouze jako pending návrh do Decisions (bez mutace skladu).
            if batch_cost > self.decisions_threshold_czk:
                self.stock = stock_snapshot
                self.cases = cases_snapshot
                decision = self._enqueue_decision(
                    proposal_type="HIGH_VALUE_VAN_ISSUE",
                    van_code=van,
                    requested_by_person_no=person,
                    reason=note or f"Výdej materiálu na spis {case_norm} přesahuje práh {self.decisions_threshold_czk} CZK.",
                    amount_czk=batch_cost,
                    payload={
                        "case_id": case_norm,
                        "items": prepared_lines,
                    },
                )
                result = {
                    "status": "PENDING_DECISIONS",
                    "decisions_required": True,
                    "decision": decision,
                    "van_code": van,
                    "case_id": case_norm,
                    "batch_cost_czk": str(batch_cost),
                    "case_financials": self.cases[case_norm].summary(),
                    "idempotent_replay": False,
                }
                if clean_idem is not None:
                    self._idempotency_cache[clean_idem] = deepcopy(result)
                return result

            case_obj = self.cases[case_norm]
            case_obj.material_cost_czk = _q_czk(case_obj.material_cost_czk + batch_cost)
            movement_id = f"MOV-VAN-{len(self.movements) + 1:05d}"
            movement = {
                "movement_id": movement_id,
                "status": "APPLIED",
                "decisions_required": False,
                "van_code": van,
                "case_id": case_norm,
                "person_no": person,
                "issued_at": _prague_now_iso(),
                "note": note,
                "lines": prepared_lines,
                "batch_cost_czk": str(batch_cost),
            }
            case_obj.issued_lines.extend(prepared_lines)
            self.movements.append(movement)
            audit = self._append_audit("VAN_STOCK_ISSUE", movement)
            result = {
                "status": "APPLIED",
                "decisions_required": False,
                "movement_id": movement_id,
                "audit_sha256": audit["sha256"],
                "van_code": van,
                "case_id": case_norm,
                "person_no": person,
                "lines": prepared_lines,
                "batch_cost_czk": str(batch_cost),
                "case_financials": case_obj.summary(),
                "idempotent_replay": False,
            }
            if clean_idem is not None:
                self._idempotency_cache[clean_idem] = deepcopy(result)
            return result
        except Exception:
            self.stock = stock_snapshot
            self.cases = cases_snapshot
            raise

    def propose_reorder(
        self,
        *,
        van_code: str,
        sku: str,
        quantity: Decimal | int | str,
        person_no: int,
        reason: str,
    ) -> dict[str, Any]:
        """Nákupní doobjednávka jde výhradně jako `pending` návrh do `Decisions`."""
        van = validate_van_code(van_code)
        person = validate_person_no(person_no)
        item = self.get_stock_item(van, sku)
        qty = _to_decimal(quantity, "quantity")
        if qty <= 0:
            raise VanWmsProblem(400, "Počet pro doobjednání musí být kladný.", error_code="NEPLATNE_MNOZSTVI")
        estimated_cost = _q_czk(qty * item.unit_cost_czk)
        return self._enqueue_decision(
            proposal_type="PURCHASE_REORDER",
            van_code=van,
            requested_by_person_no=person,
            reason=reason.strip() or f"Doplnění minimální zásoby {sku} na {van}",
            amount_czk=estimated_cost,
            payload={"sku": sku, "quantity": str(qty), "unit": item.unit, "source_warehouse": CENTRAL_WAREHOUSE_CODE},
        )

    def propose_writeoff(
        self,
        *,
        van_code: str,
        sku: str,
        quantity: Decimal | int | str,
        person_no: int,
        reason: str,
    ) -> dict[str, Any]:
        """Odpis zásoby jde výhradně jako `pending` návrh do `Decisions` (sklad nemění)."""
        van = validate_van_code(van_code)
        person = validate_person_no(person_no)
        item = self.get_stock_item(van, sku)
        qty = _to_decimal(quantity, "quantity")
        if qty <= 0:
            raise VanWmsProblem(400, "Množství k odpisu musí být kladné.", error_code="NEPLATNE_MNOZSTVI")
        if len(reason.strip()) < 5:
            raise VanWmsProblem(400, "Odpis vyžaduje odůvodnění (min. 5 znaků).", error_code="CHYBI_DUVOD")
        writeoff_cost = _q_czk(qty * item.unit_cost_czk)
        return self._enqueue_decision(
            proposal_type="STOCK_WRITEOFF",
            van_code=van,
            requested_by_person_no=person,
            reason=reason.strip(),
            amount_czk=writeoff_cost,
            payload={"sku": sku, "quantity": str(qty), "unit": item.unit},
        )

    def propose_price_mutation(
        self,
        *,
        van_code: str,
        sku: str,
        new_unit_price_czk: Decimal | int | str,
        person_no: int,
        reason: str,
    ) -> dict[str, Any]:
        """Cenová mutace jde výhradně jako `pending` návrh do `Decisions` (ceník nemění)."""
        van = validate_van_code(van_code)
        person = validate_person_no(person_no)
        item = self.get_stock_item(van, sku)
        new_price = _q_czk(_to_decimal(new_unit_price_czk, "new_unit_price_czk"))
        if new_price <= 0:
            raise VanWmsProblem(400, "Nová cena musí být kladná.", error_code="NEPLATNA_CENA")
        if len(reason.strip()) < 5:
            raise VanWmsProblem(400, "Cenová mutace vyžaduje odůvodnění.", error_code="CHYBI_DUVOD")
        return self._enqueue_decision(
            proposal_type="PRICE_MUTATION",
            van_code=van,
            requested_by_person_no=person,
            reason=reason.strip(),
            amount_czk=abs(new_price - item.unit_price_czk),
            payload={
                "sku": sku,
                "old_unit_price_czk": str(item.unit_price_czk),
                "new_unit_price_czk": str(new_price),
            },
        )

    def prijmi_zbozi(
        self,
        *,
        van_code: str = "VAN-01",
        sku: str = "",
        quantity: Decimal | int | float | str | None = None,
        person_no: int = 1001,
        name: str = "",
        unit: str = "ks",
        unit_cost_czk: Decimal | int | float | str | None = None,
        unit_price_czk: Decimal | int | float | str | None = None,
        gtin: str = "",
        lot: str = "",
        serial_number: str = "",
        gs1_code: str = "",
        is_cable_drum: bool | None = None,
        length_mm: int | None = None,
        supplier: str = "",
        document_no: str = "",
        note: str = "",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Atomicky přijme zboží na sklad (`SKLAD-HLAVNI`, `VAN-01`, `MAIN-101`).

        - Podporuje navýšení existující skladové karty i založení nové položky.
        - Tvrdě vyžaduje kladné množství (`> 0`), platné SKU, název u nové položky
          a sanitizaci textových polí.
        - Zapisuje auditní pohyb typu `PRIJEM` do `self.movements` a `self.audit_log`.
        """
        clean_idem: str | None = None
        if idempotency_key is not None:
            clean_idem = sanitize_text(idempotency_key, field_name="idempotency_key", max_len=128)
            if not clean_idem:
                raise VanWmsProblem(400, "Prázdný idempotency_key.", error_code="NEPLATNY_IDEMPOTENCY_KEY")
            cache_key = f"PRIJEM:{clean_idem}"
            cached = self._idempotency_cache.get(cache_key)
            if cached is not None:
                return {**deepcopy(cached), "idempotent_replay": True}

        warehouse = validate_warehouse_code(van_code)
        person = validate_person_no(person_no)

        parsed_gs1: dict[str, Any] | None = None
        clean_gs1 = sanitize_text(gs1_code, field_name="gs1_code", max_len=256)
        if clean_gs1:
            parsed_gs1 = parse_gs1_code(clean_gs1)

        raw_sku = str(sku or "").strip()
        if raw_sku:
            sku_clean = validate_sku(raw_sku)
            existing = self.stock.get((warehouse, sku_clean))
        elif parsed_gs1 and parsed_gs1.get("gtin"):
            existing = self.find_by_gs1(warehouse, parsed_gs1)
            sku_clean = existing.sku
        else:
            raise VanWmsProblem(400, "SKU položky je povinné.", error_code="NEPLATNE_SKU")

        clean_name = sanitize_text(name, field_name="name", max_len=160)
        clean_supplier = sanitize_text(supplier, field_name="supplier", max_len=160)
        clean_doc = sanitize_text(document_no, field_name="document_no", max_len=64)
        clean_note = sanitize_text(note, field_name="note", max_len=300)
        clean_lot = sanitize_text(
            lot or (parsed_gs1.get("lot") if parsed_gs1 else ""),
            field_name="lot",
            max_len=64,
        )
        clean_serial = sanitize_text(
            serial_number or (parsed_gs1.get("serial_number") if parsed_gs1 else ""),
            field_name="serial_number",
            max_len=64,
        )
        clean_gtin = validate_ean_gtin(gtin or (parsed_gs1.get("gtin") if parsed_gs1 else ""))

        if existing is not None:
            drum_flag = existing.is_cable_drum
        else:
            drum_flag = bool(is_cable_drum) or (
                length_mm is not None and not isinstance(length_mm, bool) and int(length_mm) > 0
            )

        if drum_flag:
            if length_mm is not None:
                if isinstance(length_mm, bool) or not isinstance(length_mm, int) or length_mm <= 0:
                    raise VanWmsProblem(
                        400,
                        "Délka kabelového bubnu pro příjem (`length_mm`) musí být kladné celé číslo.",
                        error_code="NEPLATNA_DELKA",
                    )
                received_mm = length_mm
            elif quantity is not None and str(quantity).strip() != "":
                qty_dec = _to_decimal(quantity, "quantity")
                if qty_dec <= Decimal("0"):
                    raise VanWmsProblem(
                        400,
                        "Množství pro příjem musí být kladné (> 0).",
                        error_code="NEPLATNE_MNOZSTVI",
                    )
                received_mm = meters_to_mm(qty_dec)
            elif parsed_gs1 and parsed_gs1.get("measure_value") is not None:
                received_mm = meters_to_mm(parsed_gs1["measure_value"])
            else:
                raise VanWmsProblem(
                    400,
                    "Pro příjem kabelového bubnu zadejte kladnou délku v metrech nebo milimetrech.",
                    error_code="NEPLATNE_MNOZSTVI",
                )
            received_qty = mm_to_meters(received_mm)
        else:
            if quantity is not None and str(quantity).strip() != "":
                received_qty = _to_decimal(quantity, "quantity")
            elif parsed_gs1 and parsed_gs1.get("quantity") is not None:
                received_qty = Decimal(parsed_gs1["quantity"])
            else:
                raise VanWmsProblem(
                    400,
                    "Množství pro příjem je povinné a musí být kladné (> 0).",
                    error_code="NEPLATNE_MNOZSTVI",
                )
            if received_qty <= Decimal("0"):
                raise VanWmsProblem(
                    400,
                    "Množství pro příjem musí být kladné (> 0).",
                    error_code="NEPLATNE_MNOZSTVI",
                )
            received_mm = 0

        cost_override: Decimal | None = None
        if unit_cost_czk is not None and str(unit_cost_czk).strip() != "":
            cost_override = _q_czk(_to_decimal(unit_cost_czk, "unit_cost_czk"))
            if cost_override < Decimal("0.00"):
                raise VanWmsProblem(400, "Jednotková nákupní cena nesmí být záporná.", error_code="ZAPORNA_CENA")

        price_override: Decimal | None = None
        if unit_price_czk is not None and str(unit_price_czk).strip() != "":
            price_override = _q_czk(_to_decimal(unit_price_czk, "unit_price_czk"))
            if price_override < Decimal("0.00"):
                raise VanWmsProblem(400, "Jednotková prodejní cena nesmí být záporná.", error_code="ZAPORNA_CENA")

        stock_snapshot = deepcopy(self.stock)
        try:
            if existing is not None:
                item = self.stock[(warehouse, sku_clean)]
                if drum_flag:
                    item.remaining_mm += received_mm
                    item.initial_mm = max(item.initial_mm, item.remaining_mm)
                    item.quantity = mm_to_meters(item.remaining_mm)
                else:
                    item.quantity += received_qty
                if cost_override is not None and cost_override > Decimal("0.00"):
                    item.unit_cost_czk = cost_override
                if price_override is not None and price_override > Decimal("0.00"):
                    item.unit_price_czk = price_override
                if clean_gtin:
                    item.gtin = clean_gtin
                if clean_lot:
                    item.lot = clean_lot
                if clean_serial:
                    item.serial_number = clean_serial
                effective_cost = cost_override if (cost_override is not None and cost_override > Decimal("0.00")) else item.unit_cost_czk
                created_new = False
            else:
                if not clean_name:
                    raise VanWmsProblem(
                        400,
                        f"Pro založení nové skladové položky '{sku_clean}' je povinný název.",
                        error_code="CHYBI_NAZEV",
                    )
                clean_unit = validate_unit("m" if drum_flag else unit)
                effective_cost = cost_override if cost_override is not None else Decimal("0.00")
                effective_price = price_override if price_override is not None else effective_cost
                item = VanStockItem(
                    van_code=warehouse,
                    sku=sku_clean,
                    name=clean_name,
                    gtin=clean_gtin,
                    unit=clean_unit,
                    unit_cost_czk=effective_cost,
                    unit_price_czk=effective_price,
                    quantity=received_qty,
                    is_cable_drum=drum_flag,
                    drum_id=sku_clean if drum_flag else None,
                    lot=clean_lot or None,
                    serial_number=clean_serial or None,
                    initial_mm=received_mm if drum_flag else 0,
                    remaining_mm=received_mm if drum_flag else 0,
                )
                self.stock[(warehouse, sku_clean)] = item
                created_new = True

            batch_cost = _q_czk(received_qty * effective_cost)
            movement_id = f"MOV-PRIJEM-{len(self.movements) + 1:05d}"
            receipt_ref = build_receipt_ref(clean_doc)
            movement = {
                "movement_id": movement_id,
                "movement_type": "PRIJEM",
                "status": "APPLIED",
                "van_code": warehouse,
                "spis_id": receipt_ref,
                "sku": item.sku,
                "name": item.name,
                "unit": item.unit,
                "quantity": str(received_qty),
                "received_mm": received_mm,
                "qty_after": str(item.quantity),
                "remaining_mm_after": item.remaining_mm if item.is_cable_drum else 0,
                "unit_cost_czk": str(effective_cost),
                "batch_cost_czk": str(batch_cost),
                "gtin": item.gtin,
                "lot": item.lot or "",
                "serial_number": item.serial_number or "",
                "supplier": clean_supplier,
                "document_no": clean_doc,
                "note": clean_note,
                "person_no": person,
                "created_new_item": created_new,
                "received_at": _prague_now_iso(),
                "gs1": parsed_gs1,
            }
            self.movements.append(movement)
            audit = self._append_audit("VAN_STOCK_RECEIPT", movement)
            result = {
                "status": "APPLIED",
                "movement_type": "PRIJEM",
                "movement_id": movement_id,
                "receipt_ref": receipt_ref,
                "audit_sha256": audit["sha256"],
                "van_code": warehouse,
                "sku": item.sku,
                "created_new_item": created_new,
                "received_qty": str(received_qty),
                "received_mm": received_mm,
                "batch_cost_czk": str(batch_cost),
                "item": item.to_dict(),
                "movement": movement,
                "idempotent_replay": False,
            }
            if clean_idem is not None:
                self._idempotency_cache[f"PRIJEM:{clean_idem}"] = deepcopy(result)
            return result
        except Exception:
            self.stock = stock_snapshot
            raise

    receive_stock = prijmi_zbozi

    def list_cable_drums(self, van_code: str | None = None) -> list[dict[str, Any]]:
        target_van = validate_warehouse_code(van_code) if van_code else None
        drums = [
            item.to_dict()
            for item in self.stock.values()
            if item.is_cable_drum and (target_van is None or item.van_code == target_van)
        ]
        drums.sort(key=lambda d: (d["van_code"], d["sku"]))
        return drums

    def list_van_stock(self, van_code: str) -> list[dict[str, Any]]:
        van = validate_warehouse_code(van_code)
        rows = [item.to_dict() for item in self.stock.values() if item.van_code == van]
        rows.sort(key=lambda r: r["sku"])
        return rows


def zapis_prijem(service: VanWmsService, **kwargs: Any) -> dict[str, Any]:
    """Veřejný modulový vstup pro bezpečný příjem zboží na sklad (`PRIJEM`)."""
    return service.prijmi_zbozi(**kwargs)


prijmi_zbozi = zapis_prijem


def render_van_wms_html(
    service: VanWmsService,
    *,
    van_code: str = "VAN-01",
    case_id: str = "POL-2026-00101",
) -> str:
    """Vygeneruje mobilní HTML rozhraní „Jednoduchý sklad VAN-*“ s GS1 skenerem a bubny."""
    van = validate_van_code(van_code)
    case_norm = validate_case_id(case_id)
    items = service.list_van_stock(van)
    drums = service.list_cable_drums(van)
    case_obj = service.cases.get(case_norm)
    financials = case_obj.summary() if case_obj else None

    drum_cards: list[str] = []
    for drum in drums:
        initial_mm = int(drum["initial_mm"] or 1)
        rem_mm = int(drum["remaining_mm"])
        pct = max(0, min(100, round((rem_mm / initial_mm) * 100)))
        drum_cards.append(
            f'<div class="card drum-card">'
            f'<div class="row"><strong>{escape(str(drum["drum_id"] or drum["sku"]))}</strong>'
            f'<span class="badge">{escape(str(drum["remaining_m"]))} m / {rem_mm} mm</span></div>'
            f'<div class="muted">{escape(drum["name"])} · GTIN {escape(drum["gtin"])}</div>'
            f'<div class="bar"><div class="bar-fill" style="width:{pct}%"></div></div>'
            f'<div class="muted">Zbývá {pct} % (původně {initial_mm} mm)</div>'
            f"</div>"
        )

    stock_rows: list[str] = []
    for row in items:
        qty_display = (
            f'{escape(str(row["remaining_m"]))} m ({row["remaining_mm"]} mm)'
            if row["is_cable_drum"]
            else f'{escape(row["quantity"])} {escape(row["unit"])}'
        )
        stock_rows.append(
            f"<tr><td><code>{escape(row['sku'])}</code></td>"
            f"<td>{escape(row['name'])}</td>"
            f"<td><code>{escape(row['gtin'])}</code></td>"
            f"<td><strong>{qty_display}</strong></td>"
            f"<td>{escape(row['unit_cost_czk'])} CZK</td></tr>"
        )

    decisions_rows: list[str] = []
    for dec in service.decisions_queue:
        decisions_rows.append(
            f'<li><code>{escape(dec["decision_id"])}</code> · {escape(dec["proposal_type"])} · '
            f'<span class="badge pending">{escape(dec["status"])}</span> ({escape(dec["amount_czk"])} CZK)</li>'
        )

    fin_html = (
        f'<div class="card fin-card"><h3>Zakázka {escape(financials["case_id"])}</h3>'
        f'<p>Výnos: <strong>{escape(financials["revenue_czk"])} CZK</strong> · '
        f'Náklady celkem: <strong>{escape(financials["total_cost_czk"])} CZK</strong> '
        f'(materiál {escape(financials["material_cost_czk"])} CZK)</p>'
        f'<p>Hrubá marže: <strong>{escape(financials["gross_margin_czk"])} CZK '
        f'({escape(financials["gross_margin_pct"])} %)</strong></p></div>'
        if financials
        else ""
    )

    return "\n".join(
        [
            "<!DOCTYPE html>",
            '<html lang="cs">',
            "<head>",
            '<meta charset="utf-8">',
            '<meta name="viewport" content="width=device-width, initial-scale=1">',
            f"<title>Jednoduchý sklad {escape(van)} · Polarita Elektro WMS</title>",
            "<style>",
            "body{font-family:system-ui,-apple-system,sans-serif;margin:0;padding:16px;background:#0f172a;color:#e2e8f0;}",
            "h1,h2,h3{margin:0 0 8px 0;} .card{background:#1e293b;border:1px solid #334155;border-radius:12px;padding:14px;margin-bottom:14px;}",
            ".row{display:flex;justify-content:space-between;align-items:center;gap:8px;}",
            ".badge{background:#0284c7;color:#fff;padding:3px 8px;border-radius:999px;font-size:12px;font-weight:600;}",
            ".badge.pending{background:#d97706;} .muted{color:#94a3b8;font-size:13px;margin-top:4px;}",
            ".bar{height:10px;background:#334155;border-radius:999px;overflow:hidden;margin-top:8px;}",
            ".bar-fill{height:100%;background:#22c55e;}",
            "input,button{width:100%;box-sizing:border-box;padding:12px;border-radius:8px;border:1px solid #475569;margin-top:8px;font-size:16px;}",
            "input{background:#0f172a;color:#f8fafc;} button{background:#2563eb;color:#fff;font-weight:700;cursor:pointer;border:none;}",
            "table{width:100%;border-collapse:collapse;font-size:14px;} th,td{padding:8px;border-bottom:1px solid #334155;text-align:left;}",
            "</style>",
            "</head>",
            "<body>",
            f"<h1>Jednoduchý sklad {escape(van)}</h1>",
            f'<div class="muted">Elektro WMS ({escape(CENTRAL_WAREHOUSE_CODE)}) · Spis {escape(case_norm)} · {escape(RELEASE_TAG)}</div>',
            '<div class="card" id="gs1-scanner-panel">',
            "<h2>GS1 skener (kamera / čtečka)</h2>",
            '<label for="gs1-input">Naskenujte GS1 DataMatrix / GS1-128 / QR kód</label>',
            '<input id="gs1-input" type="text" placeholder="(01)08594001234567(10)LOT26A(3103)012500">',
            f'<input id="case-input" type="text" value="{escape(case_norm)}" aria-label="Číslo spisu">',
            '<button type="button" id="btn-scan-gs1" onclick="previewGs1()">Dekódovat GS1 a připravit výdej</button>',
            '<pre id="gs1-preview" class="muted">Připraven ke čtení GS1 AI (01), (10), (21), (310x), (37)…</pre>',
            "</div>",
            fin_html,
            '<div class="card"><h2>Kabelové bubny (mm / m)</h2>',
            "".join(drum_cards) if drum_cards else '<div class="muted">Žádné kabelové bubny na voze.</div>',
            "</div>",
            '<div class="card"><h2>Zásoby na servisním voze</h2>',
            "<table><thead><tr><th>SKU</th><th>Název</th><th>GTIN</th><th>Stav</th><th>Nákup</th></tr></thead>",
            f"<tbody>{''.join(stock_rows)}</tbody></table></div>",
            '<div class="card"><h2>Návrhy v Decisions (pending)</h2>',
            f"<ul>{''.join(decisions_rows) if decisions_rows else '<li class=\"muted\">Žádné čekající návrhy.</li>'}</ul></div>",
            "<script>",
            "function previewGs1(){",
            "  var raw=document.getElementById('gs1-input').value.trim();",
            "  var out={}; var re=/\\((\\d{2,4})\\)([^()]+)/g; var m;",
            "  while((m=re.exec(raw))!==null){out[m[1]]=m[2];}",
            "  document.getElementById('gs1-preview').textContent=JSON.stringify(out);",
            "}",
            "</script>",
            "</body>",
            "</html>",
        ]
    )


def build_demo_dod_service() -> VanWmsService:
    """Vytvoří ukázkový stav vozu VAN-01 a spisu POL-2026-00101 pro DoD ověření."""
    svc = VanWmsService()
    svc.register_case(
        CaseFinancialState(
            case_id="POL-2026-00101",
            title="Rekonstrukce domovního rozváděče SVJ Lipová",
            revenue_czk=Decimal("28500.00"),
            labor_cost_czk=Decimal("6400.00"),
        )
    )
    svc.register_stock_item(
        VanStockItem(
            van_code="VAN-01",
            sku="KAB-CYKY-3X15-BUBEN",
            name="Kabel CYKY-J 3x1,5 (buben 100 m)",
            gtin="08594001234561",
            unit="m",
            unit_cost_czk=Decimal("24.00"),
            unit_price_czk=Decimal("36.00"),
            is_cable_drum=True,
            drum_id="BUB-VAN01-01",
            lot="LOT26CYKY01",
            initial_mm=100000,
            remaining_mm=100000,
        )
    )
    svc.register_stock_item(
        VanStockItem(
            van_code="VAN-01",
            sku="JIST-B16-1P",
            name="Jistič B16A 1P 10kA",
            gtin="08594009876541",
            unit="ks",
            unit_cost_czk=Decimal("145.00"),
            unit_price_czk=Decimal("220.00"),
            quantity=Decimal("12"),
            lot="LOT26JIST08",
        )
    )
    svc.register_stock_item(
        VanStockItem(
            van_code="VAN-01",
            sku="CHRANIC-40A-30MA",
            name="Proudový chránič 4P 40A/30mA typ A",
            gtin="08594005556664",
            unit="ks",
            unit_cost_czk=Decimal("890.00"),
            unit_price_czk=Decimal("1290.00"),
            quantity=Decimal("4"),
            lot="LOT26RCD03",
        )
    )
    return svc


def run_demo_dod() -> dict[str, Any]:
    """Spustí DoD scénář M-14: výdej 3 položek z VAN-01 na spis POL-2026-00101 + výpočet marže."""
    svc = build_demo_dod_service()
    gs1_cable = "(01)08594001234561(10)LOT26CYKY01(3103)012500"
    gs1_breaker = "(01)08594009876541(10)LOT26JIST08(21)SN-JIST-2026-01(37)4"

    parsed_cable = parse_gs1_code(gs1_cable)
    parsed_breaker = parse_gs1_code(gs1_breaker)

    issue_result = svc.issue_to_case(
        van_code="VAN-01",
        case_id="POL-2026-00101",
        person_no=1002,
        note="Montáž podružného rozváděče ze skladu VAN-01",
        items=[
            {"gs1_code": gs1_cable, "length_m": "12.500"},
            {"gs1_code": gs1_breaker, "quantity": 4},
            {"sku": "CHRANIC-40A-30MA", "quantity": 1},
        ],
    )

    # Ověření zákazu záporného stavu (HTTP 422 NEDOSTATEK_ZASOBY)
    negative_stock_rejected = False
    negative_stock_error: dict[str, Any] = {}
    try:
        svc.issue_to_case(
            van_code="VAN-01",
            case_id="POL-2026-00101",
            person_no=1002,
            items=[{"sku": "CHRANIC-40A-30MA", "quantity": 99}],
        )
    except VanWmsProblem as err:
        negative_stock_rejected = err.status == 422 and err.error_code == "NEDOSTATEK_ZASOBY"
        negative_stock_error = err.to_dict()

    # Nákupní doobjednávka musí jít pouze jako pending do Decisions
    reorder_decision = svc.propose_reorder(
        van_code="VAN-01",
        sku="CHRANIC-40A-30MA",
        quantity=5,
        person_no=1002,
        reason="Doplnění proudových chráničů po výdeji na spis POL-2026-00101",
    )

    html_preview = render_van_wms_html(svc, van_code="VAN-01", case_id="POL-2026-00101")
    return {
        "status": "ok",
        "module": "polarita_van_wms",
        "release": RELEASE_TAG,
        "van_code": "VAN-01",
        "case_id": "POL-2026-00101",
        "gs1_samples": {"cable": parsed_cable, "breaker": parsed_breaker},
        "issued_count": len(issue_result["lines"]),
        "issue_result": issue_result,
        "cable_drums": svc.list_cable_drums("VAN-01"),
        "negative_stock_guard": {
            "rejected": negative_stock_rejected,
            "response": negative_stock_error,
        },
        "decisions_pending": svc.decisions_queue,
        "reorder_decision_id": reorder_decision["decision_id"],
        "html_rendered_bytes": len(html_preview.encode("utf-8")),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Mobilní režim Elektro WMS („Jednoduchý sklad VAN-*“) a GS1 čtečka (M-14)."
    )
    parser.add_argument("--demo-dod", action="store_true", help="Spustí DoD scénář M-14 pro VAN-01.")
    parser.add_argument("--json", action="store_true", help="Vypíše výstup ve formátu JSON.")
    parser.add_argument("--html-out", default=None, help="Volitelná cesta pro uložení HTML rozhraní.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.demo_dod:
        raise SystemExit("Zadejte --demo-dod (např. --demo-dod --json).")

    result = run_demo_dod()
    if args.html_out:
        svc = build_demo_dod_service()
        svc.issue_to_case(
            van_code="VAN-01",
            case_id="POL-2026-00101",
            person_no=1002,
            items=[
                {"sku": "KAB-CYKY-3X15-BUBEN", "length_m": "12.500"},
                {"sku": "JIST-B16-1P", "quantity": 4},
                {"sku": "CHRANIC-40A-30MA", "quantity": 1},
            ],
        )
        Path(args.html_out).write_text(render_van_wms_html(svc), encoding="utf-8")

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        fin = result["issue_result"]["case_financials"]
        print(
            f"VAN-01 -> {fin['case_id']}: položek={result['issued_count']} | "
            f"materiál={fin['material_cost_czk']} CZK | hrubá_marže={fin['gross_margin_czk']} CZK "
            f"({fin['gross_margin_pct']} %)"
        )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        print(
            json.dumps({"status": "error", "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False),
            file=sys.stderr,
        )
        sys.exit(1)
