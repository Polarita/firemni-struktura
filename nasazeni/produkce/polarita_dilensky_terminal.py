#!/usr/bin/env python3
"""Dílenský terminál rozváděčů a půjčovna měřidel/elektrocentrál (S4 / Blok 16, krok M-14).

Čistý Python 3.10+ (pouze standardní knihovna), bez externích závislostí.
Implementuje specifikaci `balicky/S4-dilensky-terminal-a-pujcovna/README.md` (`Polarita-5.5`):
  1. Dílenský kiosk kompletace a kusového ověření rozváděčů dle platné normy pro
     rozváděče nízkého napětí (registr `3502`, bez oteplení v kusové zkoušce):
     - operace `Start / Pauza / Stop` ke spisu `POL-RRRR-NNNNN` (max 1 běžící na osobu),
     - sken `S/N` přístrojů do kusovníku s odmítnutím duplicitního `S/N`,
     - 9bodový povinný checklist (povinné měření spojitosti/impedance PE a izolačního
       odporu/dielektrických vlastností kalibrovaným měřidlem, funkční zkouška
       jističů/chráničů, fotografie štítku),
     - výstupní výrobní protokol se SHA-256, `DRAFT` prohlášení o shodě pro podpis `1001`
       a atomické zneplatnění se zamčením tiskových úloh CE / PHE.
  2. Půjčovna měřidel a elektrocentrál (`pujcovna-meridel`):
     - bezkolizní kalendář zdrojů `resource_booking` s předností interního revizního výjezdu,
     - povinná rezervace, ověřený B2B / Certified Partner SUB nájemce, schválený ceník,
     - tvrdé propojení na kalibrační zámek z `M-08` (`HTTP 422 KALIBRACE_PROPADLA`),
     - digitální předávací a vratný protokol (kauce, fotodokumentace, motohodiny, pečeť SHA-256)
       a `DRAFT` podklad fakturace v `Decisions`.
  3. Dotykové kiosk HTML rozhraní (`render_terminal_html`) a CLI (`--demo-dod --json`).
"""

from __future__ import annotations

import argparse
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
from html import escape
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import tempfile
from typing import Any, Sequence
from urllib.parse import parse_qs, urlencode, urlsplit
from zoneinfo import ZoneInfo

PRAGUE_TZ = ZoneInfo("Europe/Prague")
RELEASE_TAG = "Polarita-5.5"

CASE_ID_RE = re.compile(r"^POL-[0-9]{4}-[0-9]{5}$")
INSTRUMENT_CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{2,47}$")
SERIAL_NUM_RE = re.compile(r"^[A-Z0-9][A-Z0-9._-]{2,47}$")
STATION_CODE_RE = re.compile(r"^KIOSK-[1-9][0-9]{2}-[0-9]{2}$")
WAREHOUSE_CODE_RE = re.compile(r"^MAIN-[1-9][0-9]{2}$")
CZK_QUANT = Decimal("0.01")

# Body kusového ověření dle balicky/S4-dilensky-terminal-a-pujcovna/kusove-overeni-checklist.md
# a schématu dilensky-terminal.yaml (oteplení je v ověření návrhu výpočtem, ne v kusové zkoušce).
VERIFICATION_POINTS: tuple[dict[str, Any], ...] = (
    {"code": "ENCLOSURE_PROTECTION", "no": 1, "title": "Stupeň ochrany krytem", "instrument_required": False},
    {"code": "CLEARANCES_CREEPAGE", "no": 2, "title": "Vzdušné vzdálenosti a povrchové cesty", "instrument_required": False},
    {"code": "SHOCK_PROTECTION_PE", "no": 3, "title": "Ochrana před úrazem a impedance/spojitost ochranného obvodu PE", "instrument_required": True},
    {"code": "BUILT_IN_COMPONENTS", "no": 4, "title": "Vestavění vestavných součástí proti kusovníku", "instrument_required": False},
    {"code": "INTERNAL_CIRCUITS", "no": 5, "title": "Vnitřní elektrické obvody a spoje", "instrument_required": False},
    {"code": "EXTERNAL_TERMINALS", "no": 6, "title": "Svorky pro vnější vodiče", "instrument_required": False},
    {"code": "MECHANICAL_OPERATION", "no": 7, "title": "Mechanická funkce ovládacích prvků a zámků", "instrument_required": False},
    {"code": "DIELECTRIC_PROPERTIES", "no": 8, "title": "Dielektrické vlastnosti / izolační odpor", "instrument_required": True},
    {"code": "WIRING_FUNCTION", "no": 9, "title": "Zapojení, pracovní charakteristiky a funkční zkouška jističů/chráničů", "instrument_required": False},
)
VERIFICATION_POINT_MAP: dict[str, dict[str, Any]] = {pt["code"]: pt for pt in VERIFICATION_POINTS}
INSTRUMENT_REQUIRED_POINTS: frozenset[str] = frozenset({"SHOCK_PROTECTION_PE", "DIELECTRIC_PROPERTIES"})
INSTRUMENT_METHODS: frozenset[str] = frozenset({"MEASUREMENT", "ELECTRICAL_TEST"})
ALL_METHODS: frozenset[str] = frozenset({"VISUAL", "MECHANICAL_CHECK", "MEASUREMENT", "ELECTRICAL_TEST", "FUNCTION_TEST"})
VALID_VERDICTS: frozenset[str] = frozenset({"VYHOVUJE", "NEVYHOVUJE", "NEPOUZIJE_SE"})

RENTAL_CATEGORIES: frozenset[str] = frozenset(
    {
        "NETWORK_ANALYZER",
        "THERMAL_CAMERA",
        "EV_CHARGER_TESTER",
        "MOBILE_SITE_SWITCHBOARD",
        "GENERATOR",
        "OTHER",
    }
)


class TerminalProblem(Exception):
    """Doménová chyba dílenského terminálu nebo půjčovny se stavovým kódem HTTP."""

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


def _now_prague() -> datetime:
    return datetime.now(PRAGUE_TZ)


def _now_iso() -> str:
    return _now_prague().isoformat(timespec="seconds")


def _parse_date(value: date | datetime | str, field_name: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value or "").strip()
    if not raw:
        raise TerminalProblem(400, f"Chybí datum v poli '{field_name}'.", error_code="CHYBI_DATUM")
    try:
        return date.fromisoformat(raw[:10])
    except ValueError as exc:
        raise TerminalProblem(400, f"Neplatné datum v poli '{field_name}': {raw}", error_code="NEPLATNE_DATUM") from exc


def _parse_dt(value: datetime | str, field_name: str) -> datetime:
    if isinstance(value, datetime):
        dt = value
    else:
        raw = str(value or "").strip()
        if not raw:
            raise TerminalProblem(400, f"Chybí časový údaj v poli '{field_name}'.", error_code="CHYBI_CAS")
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError as exc:
            raise TerminalProblem(400, f"Neplatný časový údaj '{raw}' v poli '{field_name}'.", error_code="NEPLATNY_CAS") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=PRAGUE_TZ)
    return dt


def _to_decimal(value: Decimal | int | float | str, field_name: str) -> Decimal:
    if isinstance(value, bool):
        raise TerminalProblem(400, f"Pole '{field_name}' nesmí být bool.", error_code="NEPLATNY_VSTUP")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value).strip().replace(",", "."))
    except (InvalidOperation, ValueError) as exc:
        raise TerminalProblem(400, f"Pole '{field_name}' musí být desetinné číslo.", error_code="NEPLATNY_VSTUP") from exc
    if not dec.is_finite():
        raise TerminalProblem(400, f"Pole '{field_name}' není konečné číslo.", error_code="NEPLATNY_VSTUP")
    return dec


def _q_czk(val: Decimal) -> Decimal:
    return val.quantize(CZK_QUANT, rounding=ROUND_HALF_UP)


def _validate_case_id(case_id: str) -> str:
    cleaned = str(case_id or "").strip().upper()
    if not CASE_ID_RE.fullmatch(cleaned):
        raise TerminalProblem(400, f"Neplatné číslo spisu '{case_id}'.", error_code="NEPLATNY_SPIS")
    return cleaned


def _validate_person_no(person_no: int) -> int:
    if isinstance(person_no, bool) or not isinstance(person_no, int) or not (1001 <= person_no <= 9999):
        raise TerminalProblem(400, f"Neplatné osobní číslo '{person_no}' (1001–9999).", error_code="NEPLATNA_OSOBA")
    return person_no


def _sha256_canonical(payload: Any) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def check_m08_calibration_lock(
    instrument: dict[str, Any],
    *,
    start_date: date,
    end_date: date,
    today: date | None = None,
) -> None:
    """Tvrdý kalibrační zámek převzatý z kroku M-08 (`HTTP 422 KALIBRACE_PROPADLA`)."""
    if end_date < start_date:
        raise TerminalProblem(400, "Konec období je před začátkem.", error_code="NEPLATNY_ROZSAH_DAT")

    ref_today = today or _now_prague().date()
    code = str(instrument.get("evidencni_cislo") or instrument.get("asset_code") or "").strip()
    status = str(instrument.get("stav") or "").strip().lower()
    cal_no = str(instrument.get("kalibrace_cislo") or "").strip()
    valid_until = _parse_date(instrument.get("kalibrace_platna_do"), "kalibrace_platna_do")

    if status != "aktivni":
        raise TerminalProblem(
            422,
            f"Měřidlo/zdroj {code} je ve stavu '{status}' a podléhá blokaci.",
            error_code="PRISTROJ_NEAKTIVNI",
            details={"evidencni_cislo": code, "stav": status},
        )
    if valid_until < ref_today or valid_until < start_date:
        raise TerminalProblem(
            422,
            f"Kalibrace/revize zdroje {code} ({cal_no}) propadla dne {valid_until.isoformat()}.",
            error_code="KALIBRACE_PROPADLA",
            details={
                "evidencni_cislo": code,
                "kalibrace_cislo": cal_no,
                "kalibrace_platna_do": valid_until.isoformat(),
            },
        )
    if end_date > valid_until:
        raise TerminalProblem(
            422,
            (
                f"Kalibrace/revize zdroje {code} ({cal_no}) platí pouze do {valid_until.isoformat()}, "
                f"požadavek končí {end_date.isoformat()}."
            ),
            error_code="KALIBRACE_VYPRSI_BEHEM_REZERVACE",
            details={
                "evidencni_cislo": code,
                "kalibrace_cislo": cal_no,
                "kalibrace_platna_do": valid_until.isoformat(),
                "end_date": end_date.isoformat(),
            },
        )


@dataclass
class SwitchboardUnit:
    """Rozváděč vyráběný na dílně `MAIN-101` pod spisem `POL-RRRR-NNNNN`."""

    unit_id: str
    case_id: str
    serial_number: str
    type_designation: str
    warehouse_code: str = "MAIN-101"
    branch_code: str = "CZ-101"
    bom_ref: str = ""
    design_verification_ref: str | None = None
    passport_ref: str | None = None
    revoked_passport_ref: str | None = None
    required_serialized_bom: list[str] = field(default_factory=list)
    status: str = "IN_ASSEMBLY"
    label_jobs: dict[str, dict[str, Any]] = field(default_factory=dict)
    manufacturer_name: str = ""
    is_external_order: bool = False
    datum_vyroby: str = ""
    product_standard: str = "vyrobkova-norma-rozvadece-nn"
    rated_voltage: str = "3x400/230 V, 50 Hz"
    rated_current: str = "63 A"
    ip_rating: str = "IP40/20"
    template_version: str = "S4-LABEL-2026.2"
    label_history: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.case_id = _validate_case_id(self.case_id)
        if not WAREHOUSE_CODE_RE.fullmatch(self.warehouse_code):
            raise TerminalProblem(400, f"Neplatný sklad '{self.warehouse_code}'.", error_code="NEPLATNY_SKLAD")
        if not self.label_jobs:
            self.label_jobs = {
                "CE_NAMEPLATE": {"label_type": "CE_NAMEPLATE", "status": "BLOCKED", "version": 1},
                "PHE_BASIS": {"label_type": "PHE_BASIS", "status": "BLOCKED", "version": 1},
            }


# Specifikace standardní QR matice (Model 2, úroveň korekce chyb M, verze 1–10, bez externích závislostí).
_QR_M_SPECS: tuple[dict[str, Any] | None, ...] = (
    None,
    {"ver": 1, "total": 26, "ec_per_block": 10, "g1_blocks": 1, "g1_data": 16, "g2_blocks": 0, "g2_data": 0, "align": ()},
    {"ver": 2, "total": 44, "ec_per_block": 16, "g1_blocks": 1, "g1_data": 28, "g2_blocks": 0, "g2_data": 0, "align": (6, 18)},
    {"ver": 3, "total": 70, "ec_per_block": 26, "g1_blocks": 1, "g1_data": 44, "g2_blocks": 0, "g2_data": 0, "align": (6, 22)},
    {"ver": 4, "total": 100, "ec_per_block": 18, "g1_blocks": 2, "g1_data": 32, "g2_blocks": 0, "g2_data": 0, "align": (6, 26)},
    {"ver": 5, "total": 134, "ec_per_block": 24, "g1_blocks": 2, "g1_data": 43, "g2_blocks": 0, "g2_data": 0, "align": (6, 30)},
    {"ver": 6, "total": 172, "ec_per_block": 16, "g1_blocks": 4, "g1_data": 27, "g2_blocks": 0, "g2_data": 0, "align": (6, 34)},
    {"ver": 7, "total": 196, "ec_per_block": 18, "g1_blocks": 4, "g1_data": 31, "g2_blocks": 0, "g2_data": 0, "align": (6, 22, 38)},
    {"ver": 8, "total": 242, "ec_per_block": 22, "g1_blocks": 2, "g1_data": 38, "g2_blocks": 2, "g2_data": 39, "align": (6, 24, 42)},
    {"ver": 9, "total": 292, "ec_per_block": 22, "g1_blocks": 3, "g1_data": 36, "g2_blocks": 2, "g2_data": 37, "align": (6, 26, 46)},
    {"ver": 10, "total": 346, "ec_per_block": 26, "g1_blocks": 4, "g1_data": 43, "g2_blocks": 1, "g2_data": 44, "align": (6, 28, 50)},
)
_QR_VERSION_BITS: dict[int, int] = {
    7: 0x07C94,
    8: 0x085BC,
    9: 0x09A99,
    10: 0x0A4D3,
}
_PRINTER_JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{2,63}$")
_SIMULATED_PRINTER_RE = re.compile(
    r"(?i)(?:^|[-_:/.\s])(?:sim|simul\w*|fake|mock|dummy|placeholder|none|null|todo|xxx+)(?:$|[-_:/.\s])|^0+$|^n/?a$"
)


def _qr_gf_mul(a: int, b: int) -> int:
    res = 0
    x = a & 0xFF
    y = b & 0xFF
    for _ in range(8):
        if y & 1:
            res ^= x
        hi = x & 0x80
        x = (x << 1) & 0xFF
        if hi:
            x ^= 0x1D
        y >>= 1
    return res


def _qr_rs_generator(degree: int) -> list[int]:
    poly = [1]
    root = 1
    for _ in range(degree):
        nxt = [0] * (len(poly) + 1)
        for j, coeff in enumerate(poly):
            nxt[j] ^= coeff
            nxt[j + 1] ^= _qr_gf_mul(coeff, root)
        poly = nxt
        root = _qr_gf_mul(root, 2)
    return poly


def _qr_rs_remainder(data: list[int], ec_len: int) -> list[int]:
    gen = _qr_rs_generator(ec_len)
    rem = [0] * ec_len
    for byte_val in data:
        factor = byte_val ^ rem.pop(0)
        rem.append(0)
        for j in range(ec_len):
            rem[j] ^= _qr_gf_mul(gen[j + 1], factor)
    return rem


def _qr_format_bits_m(mask: int) -> int:
    data = mask & 7  # ECC M = 00 -> (0 << 3) | mask
    rem = data << 10
    for i in range(4, -1, -1):
        if rem & (1 << (i + 10)):
            rem ^= 0x537 << i
    return ((data << 10) | rem) ^ 0x5412


def _qr_mask_condition(mask: int, r: int, c: int) -> bool:
    if mask == 0:
        return (r + c) % 2 == 0
    if mask == 1:
        return r % 2 == 0
    if mask == 2:
        return c % 3 == 0
    if mask == 3:
        return (r + c) % 3 == 0
    if mask == 4:
        return ((r // 2) + (c // 3)) % 2 == 0
    if mask == 5:
        return ((r * c) % 2) + ((r * c) % 3) == 0
    if mask == 6:
        return (((r * c) % 2) + ((r * c) % 3)) % 2 == 0
    return (((r + c) % 2) + ((r * c) % 3)) % 2 == 0


def _qr_penalty_score(mat: list[list[int]]) -> int:
    n = len(mat)
    score = 0
    dark = 0
    for r in range(n):
        run_color = mat[r][0]
        run_len = 1
        for c in range(1, n):
            if mat[r][c] == run_color:
                run_len += 1
            else:
                if run_len >= 5:
                    score += 3 + (run_len - 5)
                run_color = mat[r][c]
                run_len = 1
        if run_len >= 5:
            score += 3 + (run_len - 5)
    for c in range(n):
        run_color = mat[0][c]
        run_len = 1
        for r in range(1, n):
            if mat[r][c] == run_color:
                run_len += 1
            else:
                if run_len >= 5:
                    score += 3 + (run_len - 5)
                run_color = mat[r][c]
                run_len = 1
        if run_len >= 5:
            score += 3 + (run_len - 5)
    for r in range(n - 1):
        for c in range(n - 1):
            v = mat[r][c]
            if v == mat[r][c + 1] == mat[r + 1][c] == mat[r + 1][c + 1]:
                score += 3
    p1 = (1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0)
    p2 = (0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1)
    for r in range(n):
        row = mat[r]
        for c in range(n - 10):
            seg = tuple(row[c : c + 11])
            if seg == p1 or seg == p2:
                score += 40
    for c in range(n):
        for r in range(n - 10):
            seg = tuple(mat[r + k][c] for k in range(11))
            if seg == p1 or seg == p2:
                score += 40
    for r in range(n):
        dark += sum(mat[r])
    pct = abs((dark * 100) // (n * n) - 50)
    score += (pct // 5) * 10
    return score


def encode_qr_matrix(text: str) -> tuple[list[list[int]], int]:
    """Vytvoří standardní QR matici (Model 2, Byte mód, ECC M, verze 1–10)."""
    payload_bytes = list(str(text or "").encode("utf-8"))
    spec: dict[str, Any] | None = None
    for v in range(1, len(_QR_M_SPECS)):
        cand = _QR_M_SPECS[v]
        assert cand is not None
        total_data = cand["g1_blocks"] * cand["g1_data"] + cand["g2_blocks"] * cand["g2_data"]
        count_bits = 16 if v >= 10 else 8
        if 4 + count_bits + len(payload_bytes) * 8 <= total_data * 8:
            spec = cand
            break
    if spec is None:
        raise TerminalProblem(422, "Text pro QR kód štítku překročil kapacitu QR verze 10.", error_code="QR_PRILIS_DLOUHY")

    total_data = spec["g1_blocks"] * spec["g1_data"] + spec["g2_blocks"] * spec["g2_data"]
    bits: list[int] = []

    def push_bits(val: int, length: int) -> None:
        for shift in range(length - 1, -1, -1):
            bits.append((val >> shift) & 1)

    push_bits(0b0100, 4)  # Byte mode
    push_bits(len(payload_bytes), 16 if spec["ver"] >= 10 else 8)
    for b in payload_bytes:
        push_bits(b, 8)
    max_bits = total_data * 8
    bits.extend([0] * min(4, max_bits - len(bits)))
    while len(bits) % 8 != 0:
        bits.append(0)

    data_codewords: list[int] = []
    for i in range(0, len(bits), 8):
        val = 0
        for j in range(8):
            val = (val << 1) | bits[i + j]
        data_codewords.append(val)
    pad_toggle = 0
    while len(data_codewords) < total_data:
        data_codewords.append(0xEC if pad_toggle % 2 == 0 else 0x11)
        pad_toggle += 1

    blocks: list[tuple[list[int], list[int]]] = []
    offset = 0
    for _ in range(spec["g1_blocks"]):
        chunk = data_codewords[offset : offset + spec["g1_data"]]
        offset += spec["g1_data"]
        blocks.append((chunk, _qr_rs_remainder(chunk, spec["ec_per_block"])))
    for _ in range(spec["g2_blocks"]):
        chunk = data_codewords[offset : offset + spec["g2_data"]]
        offset += spec["g2_data"]
        blocks.append((chunk, _qr_rs_remainder(chunk, spec["ec_per_block"])))

    interleaved: list[int] = []
    max_data_len = max(spec["g1_data"], spec["g2_data"])
    for i in range(max_data_len):
        for blk_data, _ in blocks:
            if i < len(blk_data):
                interleaved.append(blk_data[i])
    for i in range(spec["ec_per_block"]):
        for _, blk_ec in blocks:
            interleaved.append(blk_ec[i])

    size = spec["ver"] * 4 + 17
    mat = [[0] * size for _ in range(size)]
    is_func = [[False] * size for _ in range(size)]

    def set_func(r: int, c: int, dark: bool) -> None:
        if 0 <= r < size and 0 <= c < size:
            mat[r][c] = 1 if dark else 0
            is_func[r][c] = True

    def draw_finder(top: int, left: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if not (0 <= r < size and 0 <= c < size):
                    continue
                in_outer = 0 <= dr <= 6 and 0 <= dc <= 6
                dark = in_outer and (
                    dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4)
                )
                set_func(r, c, dark)

    draw_finder(0, 0)
    draw_finder(0, size - 7)
    draw_finder(size - 7, 0)

    for i in range(8, size - 8):
        set_func(6, i, (i % 2) == 0)
        set_func(i, 6, (i % 2) == 0)

    align = spec["align"]
    for i, ar in enumerate(align):
        for j, ac in enumerate(align):
            if (i == 0 and j == 0) or (i == 0 and j == len(align) - 1) or (i == len(align) - 1 and j == 0):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    set_func(ar + dr, ac + dc, max(abs(dr), abs(dc)) != 1)

    for i in range(9):
        if i != 6:
            set_func(8, i, False)
            set_func(i, 8, False)
    for i in range(size - 8, size):
        set_func(8, i, False)
        set_func(i, 8, False)
    set_func(size - 8, 8, True)

    if spec["ver"] >= 7 and spec["ver"] in _QR_VERSION_BITS:
        v_bits = _QR_VERSION_BITS[spec["ver"]]
        for i in range(18):
            bit = ((v_bits >> i) & 1) == 1
            a = i // 3
            b = size - 11 + (i % 3)
            set_func(a, b, bit)
            set_func(b, a, bit)

    bit_stream: list[int] = []
    for cw in interleaved:
        for shift in range(7, -1, -1):
            bit_stream.append((cw >> shift) & 1)

    bit_idx = 0
    upward = True
    right = size - 1
    while right >= 1:
        if right == 6:
            right = 5
        for step in range(size):
            r = (size - 1 - step) if upward else step
            for dx in range(2):
                c = right - dx
                if not is_func[r][c]:
                    mat[r][c] = bit_stream[bit_idx] if bit_idx < len(bit_stream) else 0
                    bit_idx += 1
        upward = not upward
        right -= 2

    def write_format(target: list[list[int]], mask: int) -> None:
        fmt = _qr_format_bits_m(mask)
        for i in range(6):
            target[8][i] = (fmt >> (14 - i)) & 1
        target[8][7] = (fmt >> 8) & 1
        target[8][8] = (fmt >> 7) & 1
        target[7][8] = (fmt >> 6) & 1
        for i in range(9, 15):
            target[14 - i][8] = (fmt >> (14 - i)) & 1
        for i in range(8):
            target[8][size - 1 - i] = (fmt >> i) & 1
        for i in range(8, 15):
            target[size - 15 + i][8] = (fmt >> i) & 1
        target[size - 8][8] = 1

    best_mat: list[list[int]] | None = None
    best_score: int | None = None
    for mask in range(8):
        cand = [row[:] for row in mat]
        for r in range(size):
            for c in range(size):
                if not is_func[r][c] and _qr_mask_condition(mask, r, c):
                    cand[r][c] ^= 1
        write_format(cand, mask)
        sc = _qr_penalty_score(cand)
        if best_score is None or sc < best_score:
            best_score = sc
            best_mat = cand
    assert best_mat is not None
    return best_mat, int(spec["ver"])


def _qr_matrix_to_svg_path(
    matrix: list[list[int]],
    *,
    x_mm: float,
    y_mm: float,
    box_size_mm: float,
    quiet_modules: int = 4,
) -> tuple[str, float]:
    """Převede QR matici na vektorovou SVG cestu přesně uvnitř zadaného čtverce včetně tiché zóny."""
    n = len(matrix)
    total_modules = n + 2 * quiet_modules
    mod = box_size_mm / float(total_modules)
    parts: list[str] = []
    for r, row in enumerate(matrix):
        c = 0
        while c < n:
            if row[c]:
                start = c
                while c < n and row[c]:
                    c += 1
                run_w = (c - start) * mod
                mx = x_mm + (start + quiet_modules) * mod
                my = y_mm + (r + quiet_modules) * mod
                parts.append(f"M{mx:.4f} {my:.4f}h{run_w:.4f}v{mod:.4f}h-{run_w:.4f}z")
            else:
                c += 1
    return "".join(parts), mod


def _estimate_text_width_mm(text: str, font_size_mm: float, *, mono: bool = False, bold: bool = False) -> float:
    """Konzervativní horní odhad šířky textu v mm pro DejaVu Sans / DejaVu Sans Mono."""
    if not text:
        return 0.0
    if mono:
        factor = 0.66 if bold else 0.63
        return len(text) * font_size_mm * factor
    wide_chars = frozenset("WMmw@%—…")
    narrow_chars = frozenset("ilI1.,:;|!' -/()[]")
    units = 0.0
    for ch in text:
        if ch in wide_chars:
            units += 1.12
        elif ch in narrow_chars:
            units += 0.42
        elif ch.isupper():
            units += 0.86
        else:
            units += 0.68
    bold_mult = 1.09 if bold else 1.0
    return units * font_size_mm * bold_mult * 1.04


def _wrap_lossless_proportional(
    text: str,
    max_width_mm: float,
    font_size_mm: float,
    *,
    max_lines: int = 2,
    mono: bool = False,
    bold: bool = False,
) -> list[str] | None:
    """Bezztrátové zalomení textu do max_lines řádků bez výpustky a bez ztráty znaků."""
    cleaned = " ".join(str(text or "").split())
    if not cleaned:
        return [""]
    if _estimate_text_width_mm(cleaned, font_size_mm, mono=mono, bold=bold) <= max_width_mm:
        return [cleaned]
    if max_lines <= 1:
        return None
    lines: list[str] = []
    rest = cleaned
    while rest:
        if len(lines) >= max_lines:
            return None
        if _estimate_text_width_mm(rest, font_size_mm, mono=mono, bold=bold) <= max_width_mm:
            lines.append(rest)
            break
        if len(lines) == max_lines - 1:
            return None
        # Najdeme nejdelší prefix, který se vejde do max_width_mm.
        hi = len(rest)
        lo = 1
        best = 0
        while lo <= hi:
            mid = (lo + hi) // 2
            if _estimate_text_width_mm(rest[:mid], font_size_mm, mono=mono, bold=bold) <= max_width_mm:
                best = mid
                lo = mid + 1
            else:
                hi = mid - 1
        if best < 4:
            return None
        # Preferujeme čistý zlom za mezerou nebo oddělovačem (-, _, /, —), bez ztráty znaků.
        cut = best
        drop_space = False
        for idx in range(best, max(3, best - 18), -1):
            ch = rest[idx - 1]
            if ch == " ":
                cut = idx - 1
                drop_space = True
                break
            if ch in ("-", "_", "/", "—"):
                cut = idx
                break
        if cut < 3:
            cut = best
            drop_space = False
        line_part = rest[:cut]
        if not line_part or _estimate_text_width_mm(line_part, font_size_mm, mono=mono, bold=bold) > max_width_mm:
            return None
        lines.append(line_part)
        rest = rest[cut + 1 :].lstrip() if drop_space else rest[cut:]
    if not lines or any(_estimate_text_width_mm(ln, font_size_mm, mono=mono, bold=bold) > max_width_mm for ln in lines):
        return None
    return lines


def _layout_lossless_text(
    text: str,
    *,
    field_label: str,
    max_width_mm: float,
    single_line_sizes: tuple[float, ...],
    multi_line_sizes: tuple[float, ...],
    max_lines: int = 2,
    mono: bool = False,
    bold: bool = False,
) -> tuple[list[str], float]:
    """Rozloží povinný údaj štítku (výrobce, typ, norma) BEZ výpustky; pokud se nevejde, odmítne 422."""
    cleaned = " ".join(str(text or "").split())
    if not cleaned:
        return [""], single_line_sizes[0]
    for fs in single_line_sizes:
        if _estimate_text_width_mm(cleaned, fs, mono=mono, bold=bold) <= max_width_mm:
            return [cleaned], fs
    for fs in multi_line_sizes:
        wrapped = _wrap_lossless_proportional(
            cleaned,
            max_width_mm,
            fs,
            max_lines=max_lines,
            mono=mono,
            bold=bold,
        )
        if wrapped is not None:
            return wrapped, fs
    raise TerminalProblem(
        422,
        f"Údaj '{field_label}' ({cleaned}) se nevejde v plném znění na štítek 100×60 mm bez zkrácení.",
        error_code="TEXT_STITKU_PRILIS_DLOUHY",
        details={"field": field_label, "value": cleaned},
    )


def _wrap_exact_text(text: str, max_width_mm: float, font_size_mm: float, max_lines: int) -> list[str] | None:
    """Zalomení identifikátoru do max_lines řádků BEZ jakékoli ztráty znaků."""
    if _estimate_text_width_mm(text, font_size_mm, mono=True) <= max_width_mm:
        return [text]
    if max_lines <= 1:
        return None
    max_chars = int(max_width_mm / (font_size_mm * 0.63))
    if max_chars < 6:
        return None
    lines: list[str] = []
    rest = text
    while rest:
        if len(lines) >= max_lines:
            return None
        if len(rest) <= max_chars:
            lines.append(rest)
            break
        if len(lines) == max_lines - 1:
            return None
        # Preferujeme čistý zlom za oddělovačem, ale nikdy nevynecháme jediný znak.
        cut = max_chars
        for sep_idx in range(max_chars, max(6, max_chars - 14), -1):
            if rest[sep_idx - 1] in ("-", "_", "/", " "):
                cut = sep_idx
                break
        lines.append(rest[:cut])
        rest = rest[cut:]
    if "".join(lines) != text:
        return None
    if any(_estimate_text_width_mm(line, font_size_mm, mono=True) > max_width_mm for line in lines):
        return None
    return lines


def _layout_identifier_lines(
    prefix: str,
    identifier: str,
    *,
    max_width_mm: float,
    single_line_sizes: tuple[float, ...],
    multi_line_sizes: tuple[float, ...],
    max_lines: int = 2,
) -> tuple[list[str], float]:
    """Rozloží identifikační údaj (S/N, Spis, ID štítku) v PLNÉM znění bez zkrácení; jinak odmítne 422."""
    raw_id = str(identifier or "")
    full = f"{prefix}{raw_id}"
    for fs in single_line_sizes:
        if _estimate_text_width_mm(full, fs, mono=True) <= max_width_mm:
            return [full], fs
    for fs in multi_line_sizes:
        wrapped = _wrap_exact_text(full, max_width_mm, fs, max_lines=max_lines)
        if wrapped is not None:
            return wrapped, fs
    raise TerminalProblem(
        422,
        f"Identifikátor '{raw_id}' nelze v plném znění bez zkrácení umístit na štítek 100×60 mm.",
        error_code="IDENTIFIKATOR_PRILIS_DLOUHY",
        details={"identifier": raw_id, "prefix": prefix},
    )


def _validate_printer_job_id(printer_job_id: str) -> str:
    """Ověří reálné neprázdné potvrzení tiskárny a odmítne simulované/placeholder hodnoty."""
    cleaned = str(printer_job_id or "").strip()
    if not cleaned:
        raise TerminalProblem(
            422,
            "Potvrzení fyzického tisku vyžaduje identifikátor tiskové úlohy / stroje (printer_job_id).",
            error_code="CHYBI_POTVRZENI_TISKU",
        )
    if _SIMULATED_PRINTER_RE.search(cleaned) or not _PRINTER_JOB_ID_RE.fullmatch(cleaned):
        raise TerminalProblem(
            422,
            f"Neplatné nebo simulované potvrzení tiskárny '{cleaned}' — vyžaduje se skutečné ID tiskové úlohy.",
            error_code="NEPLATNE_POTVRZENI_TISKARNY",
            details={"printer_job_id": cleaned},
        )
    return cleaned


def _build_label_verify_url(*, label_id: str, version: int, serial_number: str) -> str:
    """Sestaví URL-enkódovanou veřejnou ověřovací adresu konkrétní verze štítku bez údajů spisu."""
    qs = urlencode(
        {
            "id": str(label_id),
            "verze": str(int(version)),
            "sn": str(serial_number),
        }
    )
    return f"https://www.polarita.cz/dilna/stitek/overit?{qs}"


PUBLIC_STATUS_MESSAGES: dict[str, str] = {
    "PLATNY": "Štítek je platný a prošel výstupní kontrolou výrobce.",
    "ZNEPLATNENO": "Tento štítek byl výrobcem zneplatněn — nepoužívejte jej a vyžádejte si náhradní štítek od výrobce.",
    "CEKA_NA_VYSTUPNI_KONTROLU": "Štítek čeká na dokončení výstupní kontroly výrobce a není dosud uvolněn.",
    "ZAMITNUTO_QC": "Štítek neprošel výstupní kontrolou výrobce a nebyl uvolněn k použití.",
    "NEVYDANO": "Štítek nebyl dosud fyzicky vydán.",
    "NENALEZENO": "Štítek nebyl v evidenci výrobce nalezen.",
}


def _sql_lit(val: Any) -> str:
    if val is None:
        return "NULL"
    if isinstance(val, bool):
        return "TRUE" if val else "FALSE"
    if isinstance(val, int):
        return str(val)
    text = str(val).replace("\x00", "")
    return "'" + text.replace("'", "''") + "'"


class InMemoryLabelRegistryStore:
    """In-memory úložiště veřejného registru štítků pro izolované testy (vč. sdílení přes restart služby)."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, int], dict[str, Any]] = {}

    def ensure_table(self) -> None:
        return None

    def _apply_upsert_to_map(self, target_rows: dict[tuple[str, int], dict[str, Any]], record: dict[str, Any]) -> None:
        key = (str(record["label_id"]), int(record["label_version"]))
        new_unit = str(record.get("unit_id") or "")
        new_mfr = str(record.get("manufacturer_name") or "")
        new_status = str(record.get("status") or "READY_FOR_PRINT")
        new_replaced = str(record.get("replaced_by_label_id") or "").strip() or None

        # Ochrana proti přepisu jiným kusem/výrobcem, neměnnost stavu REVOKED a neměnnost replaced_by_label_id
        for (lid, _ver), existing in target_rows.items():
            if lid != key[0]:
                continue
            if existing.get("unit_id") != new_unit or existing.get("manufacturer_name") != new_mfr:
                raise TerminalProblem(
                    409,
                    "Štítek s tímto ID již patří jinému kusu nebo výrobci a nelze jej přepsat.",
                    error_code="STITEK_NELZE_PREPISOVAT",
                    details={"label_id": key[0]},
                )
        existing_exact = target_rows.get(key)
        if existing_exact is not None:
            if existing_exact.get("status") == "REVOKED" and new_status != "REVOKED":
                raise TerminalProblem(
                    409,
                    "Zneplatněný štítek (REVOKED) je trvale neměnný a nelze jej přepsat na platný stav.",
                    error_code="STITEK_NELZE_PREPISOVAT",
                    details={"label_id": key[0], "label_version": key[1]},
                )
            old_replaced = str(existing_exact.get("replaced_by_label_id") or "").strip() or None
            if old_replaced and new_replaced and old_replaced != new_replaced:
                raise TerminalProblem(
                    409,
                    "Jednou zapsaná vazba náhradního štítku (replaced_by_label_id) je trvale neměnná.",
                    error_code="STITEK_NELZE_PREPISOVAT",
                    details={"label_id": key[0], "label_version": key[1]},
                )
            eff_replaced = old_replaced or new_replaced
            eff_revoked_at = existing_exact.get("revoked_at") or record.get("revoked_at")
        else:
            eff_replaced = new_replaced
            eff_revoked_at = record.get("revoked_at")

        # Ukládáme pouze veřejná ověřovací metadata (nikdy case_id ani interní důvody).
        target_rows[key] = {
            "label_id": key[0],
            "label_version": key[1],
            "label_type": str(record.get("label_type") or "CE_NAMEPLATE"),
            "unit_id": new_unit,
            "serial_number": str(record.get("serial_number") or ""),
            "type_designation": str(record.get("type_designation") or ""),
            "manufacturer_name": new_mfr,
            "datum_vyroby": str(record.get("datum_vyroby") or ""),
            "product_standard": str(record.get("product_standard") or ""),
            "template_version": str(record.get("template_version") or ""),
            "artwork_sha256": str(record.get("artwork_sha256") or ""),
            "status": new_status,
            "vystupni_kontrola_ok": bool(record.get("vystupni_kontrola_ok")),
            "printed_at": record.get("printed_at"),
            "revoked_at": eff_revoked_at,
            "replaced_by_label_id": eff_replaced,
            "nahrazuje_stitek_id": record.get("nahrazuje_stitek_id"),
            "is_sample": bool(record.get("is_sample", False)),
        }

    def upsert_labels_atomic(self, records: Sequence[dict[str, Any]]) -> None:
        if not records:
            return
        staged = deepcopy(self.rows)
        for rec in records:
            self._apply_upsert_to_map(staged, rec)
        self.rows = staged

    def upsert_label(self, record: dict[str, Any]) -> None:
        self.upsert_labels_atomic([record])

    def get_label(self, label_id: str, version: int | None = None) -> dict[str, Any] | None:
        wanted = str(label_id or "").strip()
        if version is not None:
            row = self.rows.get((wanted, int(version)))
            return dict(row) if row is not None else None
        matches = [r for (lid, _v), r in self.rows.items() if lid == wanted]
        if not matches:
            return None
        matches.sort(key=lambda r: int(r["label_version"]), reverse=True)
        return dict(matches[0])

    def list_labels(
        self, *, unit_id: str | None = None, serial_number: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for row in self.rows.values():
            if unit_id is not None and row.get("unit_id") != unit_id:
                continue
            if serial_number is not None and row.get("serial_number") != serial_number:
                continue
            out.append(dict(row))
        out.sort(key=lambda r: (str(r.get("printed_at") or ""), int(r.get("label_version") or 0), str(r.get("label_id") or "")), reverse=True)
        return out[:limit]

    def delete_label(self, label_id: str, *, only_sample: bool = True) -> int:
        to_del = [
            k for k, r in self.rows.items()
            if k[0] == label_id and (not only_sample or r.get("is_sample"))
        ]
        for k in to_del:
            del self.rows[k]
        return len(to_del)


class LabelRegistryPgStore:
    """Trvalý PostgreSQL registr štítků (`polarita_vlna34.dilna_stitky` v `db_erp_lhutnik`)."""

    DDL_SQL = """
CREATE SCHEMA IF NOT EXISTS polarita_vlna34;
CREATE TABLE IF NOT EXISTS polarita_vlna34.dilna_stitky (
    label_id TEXT NOT NULL,
    label_version INTEGER NOT NULL DEFAULT 1 CHECK (label_version >= 1),
    label_type TEXT NOT NULL DEFAULT 'CE_NAMEPLATE',
    unit_id TEXT NOT NULL DEFAULT '',
    serial_number TEXT NOT NULL,
    type_designation TEXT NOT NULL DEFAULT '',
    manufacturer_name TEXT NOT NULL DEFAULT '',
    datum_vyroby TEXT NOT NULL DEFAULT '',
    product_standard TEXT NOT NULL DEFAULT '',
    template_version TEXT NOT NULL DEFAULT '',
    artwork_sha256 TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'READY_FOR_PRINT',
    vystupni_kontrola_ok BOOLEAN NOT NULL DEFAULT FALSE,
    printed_at TEXT,
    revoked_at TEXT,
    replaced_by_label_id TEXT,
    nahrazuje_stitek_id TEXT,
    is_sample BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (label_id, label_version)
);
CREATE INDEX IF NOT EXISTS dilna_stitky_sn_idx ON polarita_vlna34.dilna_stitky (serial_number);
CREATE UNIQUE INDEX IF NOT EXISTS dilna_stitky_unit_type_ver_uq
    ON polarita_vlna34.dilna_stitky (unit_id, label_type, label_version)
    WHERE unit_id <> '';
"""

    def __init__(self, *, vm: str = "postgres-test", database: str = "db_erp_lhutnik", timeout: float = 25.0) -> None:
        self.vm = vm
        self.database = database
        self.timeout = timeout
        self._table_ready = False

    def _run_psql(self, sql: str) -> str:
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

    def ensure_table(self) -> None:
        if not self._table_ready:
            self._run_psql(self.DDL_SQL)
            self._table_ready = True

    def _build_upsert_stmt(self, record: dict[str, Any]) -> str:
        lid_lit = _sql_lit(record["label_id"])
        ver_lit = _sql_lit(int(record["label_version"]))
        return f"""
    INSERT INTO polarita_vlna34.dilna_stitky (
        label_id, label_version, label_type, unit_id, serial_number, type_designation,
        manufacturer_name, datum_vyroby, product_standard, template_version, artwork_sha256,
        status, vystupni_kontrola_ok, printed_at, revoked_at, replaced_by_label_id,
        nahrazuje_stitek_id, is_sample, updated_at
    ) VALUES (
        {lid_lit}, {ver_lit},
        {_sql_lit(record.get("label_type") or "CE_NAMEPLATE")}, {_sql_lit(record.get("unit_id") or "")},
        {_sql_lit(record.get("serial_number") or "")}, {_sql_lit(record.get("type_designation") or "")},
        {_sql_lit(record.get("manufacturer_name") or "")}, {_sql_lit(record.get("datum_vyroby") or "")},
        {_sql_lit(record.get("product_standard") or "")}, {_sql_lit(record.get("template_version") or "")},
        {_sql_lit(record.get("artwork_sha256") or "")}, {_sql_lit(record.get("status") or "READY_FOR_PRINT")},
        {_sql_lit(bool(record.get("vystupni_kontrola_ok")))},
        {_sql_lit(record.get("printed_at"))}, {_sql_lit(record.get("revoked_at"))},
        {_sql_lit(record.get("replaced_by_label_id"))}, {_sql_lit(record.get("nahrazuje_stitek_id"))},
        {_sql_lit(bool(record.get("is_sample", False)))}, now()
    )
    ON CONFLICT (label_id, label_version) DO UPDATE SET
        label_type = EXCLUDED.label_type,
        serial_number = EXCLUDED.serial_number,
        type_designation = EXCLUDED.type_designation,
        datum_vyroby = EXCLUDED.datum_vyroby,
        product_standard = EXCLUDED.product_standard,
        template_version = EXCLUDED.template_version,
        artwork_sha256 = EXCLUDED.artwork_sha256,
        status = EXCLUDED.status,
        vystupni_kontrola_ok = EXCLUDED.vystupni_kontrola_ok,
        printed_at = EXCLUDED.printed_at,
        revoked_at = COALESCE(polarita_vlna34.dilna_stitky.revoked_at, EXCLUDED.revoked_at),
        replaced_by_label_id = COALESCE(
            NULLIF(polarita_vlna34.dilna_stitky.replaced_by_label_id, ''),
            NULLIF(EXCLUDED.replaced_by_label_id, '')
        ),
        nahrazuje_stitek_id = EXCLUDED.nahrazuje_stitek_id,
        is_sample = EXCLUDED.is_sample,
        updated_at = now()
    WHERE polarita_vlna34.dilna_stitky.unit_id = EXCLUDED.unit_id
      AND polarita_vlna34.dilna_stitky.manufacturer_name = EXCLUDED.manufacturer_name
      AND (polarita_vlna34.dilna_stitky.status <> 'REVOKED' OR EXCLUDED.status = 'REVOKED')
      AND (
          COALESCE(polarita_vlna34.dilna_stitky.replaced_by_label_id, '') = ''
          OR COALESCE(EXCLUDED.replaced_by_label_id, '') = ''
          OR polarita_vlna34.dilna_stitky.replaced_by_label_id = EXCLUDED.replaced_by_label_id
      );
    GET DIAGNOSTICS v_rc = ROW_COUNT;
    IF v_rc <> 1 THEN
        RAISE EXCEPTION 'STITEK_NELZE_PREPISOVAT:%:%', {lid_lit}, {ver_lit};
    END IF;"""

    def build_upsert_labels_sql(self, records: Sequence[dict[str, Any]]) -> str:
        """Vrátí PL/pgSQL blok `DO ... END;` pro vložení do nadřazené atomické SQL transakce."""
        if not records:
            return ""
        stmts = "\n".join(self._build_upsert_stmt(rec) for rec in records)
        tag = f"$poltx_{secrets.token_hex(6)}$"
        while tag in stmts:
            tag = f"$poltx_{secrets.token_hex(6)}$"
        return (
            f"DO {tag}\n"
            f"DECLARE\n"
            f"    v_rc integer;\n"
            f"BEGIN\n"
            f"{stmts}\n"
            f"END {tag};"
        )

    def upsert_labels_atomic(
        self,
        records: Sequence[dict[str, Any]],
        *,
        extra_sql_statements: Sequence[str] = (),
        advisory_lock_key: str | None = None,
        advisory_lock_keys: Sequence[str] = (),
    ) -> None:
        extras = [str(s).strip() for s in extra_sql_statements if str(s or "").strip()]
        if not records and not extras:
            return
        self.ensure_table()
        parts: list[str] = ["BEGIN;"]
        lock_keys = sorted({k for k in ([advisory_lock_key] if advisory_lock_key else []) + list(advisory_lock_keys) if k})
        for lk in lock_keys:
            parts.append(f"SELECT pg_advisory_xact_lock(hashtextextended({_sql_lit(lk)}, 0));")
        if records:
            parts.append(self.build_upsert_labels_sql(records))
        for stmt in extras:
            parts.append(stmt if stmt.endswith(";") else stmt + ";")
        parts.append("COMMIT;")
        sql = "\n".join(parts) + "\n"
        try:
            self._run_psql(sql)
        except RuntimeError as exc:
            msg = str(exc)
            if "STITEK_NELZE_PREPISOVAT" in msg:
                raise TerminalProblem(
                    409,
                    "Štítek nelze přepsat: je již trvale zneplatněn (REVOKED), má zapsanou náhradu, nebo patří jinému kusu/výrobci.",
                    error_code="STITEK_NELZE_PREPISOVAT",
                    details={"count": len(records), "detail": msg},
                ) from exc
            if "KUS_NELZE_PREPISOVAT" in msg:
                raise TerminalProblem(
                    409,
                    "Rozváděč s tímto unit_id již patří jinému spisu nebo výrobci a nelze jej přepsat.",
                    error_code="KUS_NELZE_PREPISOVAT",
                    details={"detail": msg},
                ) from exc
            if "KONFLIKT_SOUBEZNEHO_ZAPISU" in msg or "dilna_stitky_unit_type_ver_uq" in msg:
                raise TerminalProblem(
                    409,
                    "Souběžný zápis nebo duplicitní verze štítku pro tentýž kus byla odmítnuta — obnovte stav kusu.",
                    error_code="KONFLIKT_SOUBEZNEHO_TISKU",
                    details={"detail": msg},
                ) from exc
            if "NEJNOVJESI_OVERENI_NEVYHOVUJE" in msg:
                raise TerminalProblem(
                    422,
                    "Nejnovější kusové ověření rozváděče v databázi nevyhovělo nebo nemá podepsané prohlášení — operace se štítkem je zablokována.",
                    error_code="NEJNOVJESI_OVERENI_NEVYHOVUJE",
                    details={"detail": msg},
                ) from exc
            raise

    def upsert_label(self, record: dict[str, Any]) -> None:
        self.upsert_labels_atomic([record])

    def get_label(self, label_id: str, version: int | None = None) -> dict[str, Any] | None:
        """Čistě READ-ONLY čtení štítku (žádné DDL / ensure_table — funguje i v default_transaction_read_only=on)."""
        where = f"label_id = {_sql_lit(str(label_id or '').strip())}"
        if version is not None:
            where += f" AND label_version = {_sql_lit(int(version))}"
        sql = f"""
SELECT coalesce(
    (SELECT row_to_json(t)::text FROM (
        SELECT label_id, label_version, label_type, unit_id, serial_number, type_designation,
               manufacturer_name, datum_vyroby, product_standard, template_version,
               artwork_sha256, status, vystupni_kontrola_ok, printed_at, revoked_at,
               replaced_by_label_id, nahrazuje_stitek_id, is_sample
        FROM polarita_vlna34.dilna_stitky
        WHERE {where}
        ORDER BY label_version DESC
        LIMIT 1
    ) t),
    ''
);
"""
        try:
            raw = self._run_psql(sql)
        except RuntimeError as exc:
            if "does not exist" in str(exc):
                return None
            raise
        if not raw:
            return None
        return json.loads(raw)

    def list_labels(
        self, *, unit_id: str | None = None, serial_number: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        """Čistě READ-ONLY výpis štítků bez DDL."""
        conds = ["TRUE"]
        if unit_id is not None:
            conds.append(f"unit_id = {_sql_lit(unit_id)}")
        if serial_number is not None:
            conds.append(f"serial_number = {_sql_lit(serial_number)}")
        sql = f"""
SELECT coalesce(
    (SELECT json_agg(t)::text FROM (
        SELECT label_id, label_version, label_type, unit_id, serial_number, type_designation,
               manufacturer_name, datum_vyroby, product_standard, template_version,
               artwork_sha256, status, vystupni_kontrola_ok, printed_at, revoked_at,
               replaced_by_label_id, nahrazuje_stitek_id, is_sample
        FROM polarita_vlna34.dilna_stitky
        WHERE {' AND '.join(conds)}
        ORDER BY updated_at DESC, label_version DESC
        LIMIT {int(max(1, min(limit, 500)))}
    ) t),
    '[]'
);
"""
        try:
            raw = self._run_psql(sql)
        except RuntimeError as exc:
            if "does not exist" in str(exc):
                return []
            raise
        if not raw:
            return []
        return json.loads(raw)

    def delete_label(self, label_id: str, *, only_sample: bool = True) -> None:
        self.ensure_table()
        cond = f"label_id = {_sql_lit(label_id)}"
        if only_sample:
            cond += " AND is_sample = TRUE"
        self._run_psql(f"DELETE FROM polarita_vlna34.dilna_stitky WHERE {cond};")


def format_public_label_response(
    record: dict[str, Any],
    *,
    prerequisites_valid: bool = True,
) -> dict[str, Any]:
    """Sestaví čistou veřejnou odpověď bez case_id a bez interního důvodu stažení."""
    raw_status = str(record.get("status") or "")
    if raw_status == "REVOKED":
        stav = "ZNEPLATNENO"
        valid = False
    elif raw_status == "PRINTED" and record.get("vystupni_kontrola_ok") is True and prerequisites_valid:
        stav = "PLATNY"
        valid = True
    elif raw_status == "AWAITING_QC":
        stav = "CEKA_NA_VYSTUPNI_KONTROLU"
        valid = False
    elif raw_status == "QC_FAILED":
        stav = "ZAMITNUTO_QC"
        valid = False
    else:
        stav = "NEVYDANO"
        valid = False

    ver_num = int(record.get("label_version") or record.get("version") or 1)
    label_id = str(record.get("label_id") or "")
    sn = str(record.get("serial_number") or "")
    return {
        "label_id": label_id,
        "label_type": str(record.get("label_type") or ""),
        "version": ver_num,
        "stav": stav,
        "valid": valid,
        "verejna_zprava": PUBLIC_STATUS_MESSAGES[stav],
        "manufacturer_name": str(record.get("manufacturer_name") or ""),
        "type_designation": str(record.get("type_designation") or ""),
        "serial_number": sn,
        "datum_vyroby": str(record.get("datum_vyroby") or ""),
        "product_standard": str(record.get("product_standard") or ""),
        "template_version": str(record.get("template_version") or ""),
        "artwork_sha256": str(record.get("artwork_sha256") or ""),
        "printed_at": record.get("printed_at"),
        "revoked_at": record.get("revoked_at"),
        "replaced_by_label_id": record.get("replaced_by_label_id") or None,
        "nahrazuje_stitek_id": record.get("nahrazuje_stitek_id") or None,
        "is_sample": bool(record.get("is_sample", False)),
        "verify_path": "/dilna/stitek/overit?" + urlencode({"id": label_id, "verze": str(ver_num), "sn": sn}),
    }


def verify_label_from_store(
    store: Any,
    *,
    label_id: str,
    version: int | None = None,
    serial_number: str | None = None,
    artwork_sha256: str | None = None,
) -> tuple[int, dict[str, Any]]:
    """Veřejně ověří štítek z trvalého úložiště (bez interních detailů spisu ani důvodů stažení)."""
    wanted_id = str(label_id or "").strip()
    if not wanted_id:
        return 400, {
            "stav": "CHYBI_PARAMETR",
            "valid": False,
            "error_code": "CHYBI_ID_STITKU",
            "verejna_zprava": "Zadejte identifikátor štítku (parametr id) nebo naskenujte QR kód na štítku.",
        }
    rec = store.get_label(wanted_id, version=version)
    if rec is None:
        return 404, {
            "label_id": wanted_id,
            "version": version,
            "stav": "NENALEZENO",
            "valid": False,
            "error_code": "STITEK_NENALEZEN",
            "verejna_zprava": PUBLIC_STATUS_MESSAGES["NENALEZENO"],
        }
    if serial_number is not None and str(serial_number) != str(rec.get("serial_number") or ""):
        return 409, {
            "label_id": wanted_id,
            "stav": "NESOULAD",
            "valid": False,
            "error_code": "STITEK_SN_NESOUHLASI",
            "verejna_zprava": "Sériové číslo v ověřovacím odkazu nesouhlasí se zaevidovaným štítkem.",
        }
    if artwork_sha256 is not None and str(artwork_sha256).strip().lower() != str(rec.get("artwork_sha256") or "").lower():
        return 409, {
            "label_id": wanted_id,
            "stav": "NESOULAD",
            "valid": False,
            "error_code": "NESOULAD_OTISKU_GRAFIKY",
            "verejna_zprava": "Otisk grafiky štítku nesouhlasí s evidovanou verzí.",
        }
    return 200, format_public_label_response(rec)


def handle_public_label_verify(store: Any, target_url: str) -> tuple[int, dict[str, Any]]:
    """Parsuje veřejný dotaz `/dilna/stitek/overit?id=...&verze=...&sn=...` a ověří jej proti úložišti."""
    parsed = urlsplit(str(target_url or ""))
    if parsed.path != "/dilna/stitek/overit":
        return 404, {
            "stav": "NENALEZENO",
            "valid": False,
            "error_code": "NEZNAMA_CESTA",
            "verejna_zprava": "Neznámá ověřovací cesta.",
        }
    params = parse_qs(parsed.query, keep_blank_values=True)
    label_id = (params.get("id") or [""])[0]
    ver_raw = (params.get("verze") or [None])[0]
    sn_raw = (params.get("sn") or [None])[0]
    sha_raw = (params.get("sha256") or [None])[0]
    version: int | None = None
    if ver_raw not in (None, ""):
        try:
            version = int(ver_raw)
        except ValueError:
            return 400, {
                "stav": "CHYBA_VSTUPU",
                "valid": False,
                "error_code": "NEPLATNA_VERZE",
                "verejna_zprava": "Parametr verze štítku musí být celé číslo.",
            }
    return verify_label_from_store(
        store,
        label_id=label_id,
        version=version,
        serial_number=sn_raw,
        artwork_sha256=sha_raw,
    )


def render_label_verify_html(status_code: int, payload: dict[str, Any]) -> str:
    """Vykreslí přehlednou veřejnou HTML stránku ověření štítku rozváděče."""
    stav = str(payload.get("stav") or "NENALEZENO")
    msg = str(payload.get("verejna_zprava") or PUBLIC_STATUS_MESSAGES.get(stav, ""))
    badge_colors = {
        "PLATNY": ("#166534", "#dcfce7", "#86efac"),
        "ZNEPLATNENO": ("#991b1b", "#fee2e2", "#fca5a5"),
        "CEKA_NA_VYSTUPNI_KONTROLU": ("#92400e", "#fef3c7", "#fcd34d"),
        "ZAMITNUTO_QC": ("#991b1b", "#fee2e2", "#fca5a5"),
        "NEVYDANO": ("#334155", "#f1f5f9", "#cbd5e1"),
        "NENALEZENO": ("#991b1b", "#fef2f2", "#fecaca"),
    }
    fg, bg, br = badge_colors.get(stav, ("#334155", "#f1f5f9", "#cbd5e1"))
    rows_html: list[str] = []
    field_map = (
        ("ID štítku", "label_id"),
        ("Verze štítku", "version"),
        ("Výrobce", "manufacturer_name"),
        ("Typ rozváděče", "type_designation"),
        ("Sériové číslo (S/N)", "serial_number"),
        ("Datum výroby", "datum_vyroby"),
        ("Výrobková norma", "product_standard"),
        ("Šablona", "template_version"),
        ("Nahrazen štítkem", "replaced_by_label_id"),
        ("Nahrazuje štítek", "nahrazuje_stitek_id"),
        ("Otisk grafiky (SHA-256)", "artwork_sha256"),
    )
    for label, key in field_map:
        val = payload.get(key)
        if val not in (None, ""):
            rows_html.append(
                f"<tr><th>{escape(label)}</th><td><code>{escape(str(val))}</code></td></tr>"
            )
    sample_note = (
        '<p class="sample">Upozornění: tento záznam je označen jako zkušební vzor (is_sample).</p>'
        if payload.get("is_sample")
        else ""
    )
    table_block = f"<table><tbody>{''.join(rows_html)}</tbody></table>" if rows_html else ""
    return (
        "<!doctype html>\n"
        '<html lang="cs"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>Ověření výrobního štítku · {escape(stav)} · Polarita s.r.o.</title>"
        "<style>"
        "body{font-family:system-ui,-apple-system,sans-serif;background:#f8fafc;color:#0f172a;margin:0;padding:24px}"
        ".card{max-width:680px;margin:0 auto;background:#fff;border:1px solid #cbd5e1;border-radius:12px;padding:24px;box-shadow:0 2px 10px rgba(15,23,42,.05)}"
        f".badge{{display:inline-block;padding:6px 12px;border-radius:999px;font-weight:700;font-size:14px;color:{fg};background:{bg};border:1px solid {br}}}"
        "h1{font-size:20px;margin:0 0 12px}p.msg{font-size:15px;line-height:1.5;margin:14px 0}"
        "table{width:100%;border-collapse:collapse;margin-top:14px}th,td{text-align:left;padding:8px 10px;border-bottom:1px solid #e2e8f0;font-size:14px}"
        "th{color:#475569;width:38%}code{word-break:break-all;font-size:13px}"
        ".sample{margin-top:14px;padding:8px 12px;background:#fffbeb;border:1px solid #fcd34d;border-radius:8px;font-size:13px;color:#92400e}"
        ".foot{margin-top:18px;font-size:12px;color:#64748b}"
        "</style></head><body><main class=\"card\">"
        "<h1>Ověření výrobního štítku rozváděče · Polarita s.r.o.</h1>"
        f'<div class="badge" data-status="{escape(stav)}" data-http="{int(status_code)}">{escape(stav)}</div>'
        f'<p class="msg">{escape(msg)}</p>'
        f"{sample_note}{table_block}"
        '<p class="foot">Veřejné ověření pravosti štítku. Neobsahuje citlivé údaje zakázky ani spisu.</p>'
        "</main></body></html>\n"
    )


def _render_label_artwork_svg(
    *,
    label_id: str,
    unit: SwitchboardUnit,
    label_type: str,
    manufacturer_name: str,
    datum_vyroby: str,
    product_standard: str,
    template_version: str,
    label_version: int = 1,
    nahrazuje_stitek_id: str = "",
) -> tuple[bytes, str]:
    """Vygeneruje skutečný tiskový soubor štítku (SVG 100×60 mm v měřítku 1:1 s reálným QR, bez výpustek)."""
    left_w = 60.5    # Striktně uvnitř x = 4..64.5 mm (< 66 mm i v reálném DejaVu Sans, 5.5 mm od QR 70 mm)
    bottom_w = 90.5  # Striktně uvnitř x = 4..94.5 mm (< 96 mm uvnitř 100 mm štítku)

    # Výrobce, typ, norma i identifikátory NIKDY nezkracujeme výpustkou '…' — bezztrátové zalomení nebo 422.
    mfr_lines, fs_mfr = _layout_lossless_text(
        manufacturer_name,
        field_label="manufacturer_name",
        max_width_mm=left_w,
        single_line_sizes=(3.0, 2.7, 2.4, 2.15),
        multi_line_sizes=(2.45, 2.2, 1.95, 1.75),
        max_lines=2,
        bold=True,
    )
    typ_lines, fs_typ = _layout_lossless_text(
        f"Typ: {unit.type_designation}",
        field_label="type_designation",
        max_width_mm=left_w,
        single_line_sizes=(2.3, 2.1, 1.9),
        multi_line_sizes=(2.05, 1.85, 1.7, 1.55),
        max_lines=2,
    )
    druh_lines, fs_druh = _layout_lossless_text(
        f"Štítek: {label_type} · V{int(label_version)}",
        field_label="label_type",
        max_width_mm=left_w,
        single_line_sizes=(2.1, 1.9, 1.75),
        multi_line_sizes=(1.75,),
        max_lines=1,
    )
    sn_lines, fs_sn = _layout_identifier_lines(
        "S/N: ",
        unit.serial_number,
        max_width_mm=left_w,
        single_line_sizes=(2.2, 2.0),
        multi_line_sizes=(2.0, 1.85, 1.7, 1.55),
        max_lines=2,
    )
    spis_lines, fs_spis = _layout_identifier_lines(
        "Spis: ",
        unit.case_id,
        max_width_mm=left_w,
        single_line_sizes=(2.15, 1.95, 1.8),
        multi_line_sizes=(1.8, 1.65),
        max_lines=2,
    )
    el_lines, fs_el = _layout_lossless_text(
        f"Un: {unit.rated_voltage} | InA: {unit.rated_current}",
        field_label="electrical_params",
        max_width_mm=left_w,
        single_line_sizes=(2.05, 1.9, 1.75),
        multi_line_sizes=(1.8, 1.65),
        max_lines=2,
    )
    ip_dt_lines, fs_ip_dt = _layout_lossless_text(
        f"Krytí: {unit.ip_rating} | Výroba: {datum_vyroby}",
        field_label="ip_and_date",
        max_width_mm=left_w,
        single_line_sizes=(2.05, 1.9, 1.75),
        multi_line_sizes=(1.8, 1.65),
        max_lines=2,
    )
    norm_lines, fs_norm = _layout_lossless_text(
        f"Norma: {product_standard}",
        field_label="product_standard",
        max_width_mm=left_w,
        single_line_sizes=(2.0, 1.85, 1.7),
        multi_line_sizes=(1.85, 1.7, 1.55, 1.45),
        max_lines=2,
    )

    # Identifikátory ve spodní liště NIKDY nezkracujeme — zalomení nebo zmenšení písma, jinak 422.
    id_lines, fs_id = _layout_identifier_lines(
        "ID: ",
        label_id,
        max_width_mm=bottom_w,
        single_line_sizes=(1.9, 1.75, 1.65, 1.55),
        multi_line_sizes=(1.65, 1.55),
        max_lines=2,
    )
    tpl_lines, fs_tpl = _layout_lossless_text(
        f"Šablona: {template_version}",
        field_label="template_version",
        max_width_mm=bottom_w,
        single_line_sizes=(1.85, 1.7, 1.55),
        multi_line_sizes=(1.55,),
        max_lines=1,
        mono=True,
    )
    reprint_lines: list[str] = []
    fs_reprint = 1.75
    if nahrazuje_stitek_id:
        reprint_lines, fs_reprint = _layout_identifier_lines(
            "Nahrazuje: ",
            nahrazuje_stitek_id,
            max_width_mm=bottom_w,
            single_line_sizes=(1.8, 1.65, 1.55, 1.45),
            multi_line_sizes=(1.55,),
            max_lines=1,
        )

    qr_payload = _build_label_verify_url(
        label_id=label_id,
        version=label_version,
        serial_number=unit.serial_number,
    )
    qr_matrix, qr_version = encode_qr_matrix(qr_payload)
    qr_n = len(qr_matrix)
    qr_x, qr_y, qr_size, qr_quiet = 70.0, 8.0, 26.0, 4
    qr_path_d, qr_mod_mm = _qr_matrix_to_svg_path(
        qr_matrix,
        x_mm=qr_x,
        y_mm=qr_y,
        box_size_mm=qr_size,
        quiet_modules=qr_quiet,
    )

    left_svg_lines: list[str] = []
    y_cursor = 6.8

    def _emit_block(lines: list[str], fs: float, *, family: str = "sans-serif", fill: str = "#0f172a", bold: bool = False, gap_after: float = 1.05) -> None:
        nonlocal y_cursor
        w_attr = ' font-weight="bold"' if bold else ""
        line_step = round(max(fs * 1.22, 2.2), 2)
        for idx, text_line in enumerate(lines):
            left_svg_lines.append(
                f'    <text x="4" y="{y_cursor:.2f}" font-family="{family}" font-size="{fs:.2f}"{w_attr} fill="{fill}">{escape(text_line)}</text>'
            )
            y_cursor = round(y_cursor + (line_step if idx + 1 < len(lines) else line_step + gap_after), 2)

    _emit_block(mfr_lines, fs_mfr, bold=True, gap_after=0.95)
    _emit_block(typ_lines, fs_typ, gap_after=0.75)
    _emit_block(druh_lines, fs_druh, fill="#334155", gap_after=0.75)
    _emit_block(sn_lines, fs_sn, family="monospace", gap_after=0.75)
    _emit_block(spis_lines, fs_spis, family="monospace", gap_after=0.75)
    _emit_block(el_lines, fs_el, gap_after=0.75)
    _emit_block(ip_dt_lines, fs_ip_dt, gap_after=0.75)
    _emit_block(norm_lines, fs_norm, gap_after=0.0)

    bottom_svg_lines: list[str] = [
        f'    <text x="4" y="50.2" font-family="monospace" font-size="{fs_tpl:.2f}" fill="#334155">{escape(tpl_lines[0])}</text>',
    ]
    if len(id_lines) == 1:
        bottom_svg_lines.append(
            f'    <text x="4" y="53.3" font-family="monospace" font-size="{fs_id:.2f}" fill="#0f172a">{escape(id_lines[0])}</text>'
        )
        if reprint_lines:
            bottom_svg_lines.append(
                f'    <text x="4" y="56.3" font-family="monospace" font-size="{fs_reprint:.2f}" fill="#475569">{escape(reprint_lines[0])}</text>'
            )
        else:
            bottom_svg_lines.append(
                '    <text x="4" y="56.3" font-family="monospace" font-size="1.75" fill="#475569">Ověření platnosti: www.polarita.cz/dilna/stitek/overit</text>'
            )
    else:
        bottom_svg_lines.append(
            f'    <text x="4" y="53.1" font-family="monospace" font-size="{fs_id:.2f}" fill="#0f172a">{escape(id_lines[0])}</text>'
        )
        bottom_svg_lines.append(
            f'    <text x="4" y="56.1" font-family="monospace" font-size="{fs_id:.2f}" fill="#0f172a">{escape(id_lines[1])}</text>'
        )

    svg = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<svg xmlns="http://www.w3.org/2000/svg" width="100mm" height="60mm" viewBox="0 0 100 60">\n'
        '  <defs>\n'
        '    <clipPath id="label-left-col"><rect x="4" y="3" width="62" height="43.5"/></clipPath>\n'
        '    <clipPath id="label-bottom-bar"><rect x="4" y="47.5" width="92" height="10.5"/></clipPath>\n'
        '  </defs>\n'
        '  <rect x="1" y="1" width="98" height="58" rx="2" fill="#ffffff" stroke="#0f172a" stroke-width="0.6"/>\n'
        '  <g id="label-text-left" clip-path="url(#label-left-col)">\n'
        + "\n".join(left_svg_lines)
        + '\n  </g>\n'
        f'  <rect x="{qr_x:.0f}" y="{qr_y:.0f}" width="{qr_size:.0f}" height="{qr_size:.0f}" fill="#ffffff" stroke="#cbd5e1" stroke-width="0.25"/>\n'
        f'  <g id="qr-code" data-qr-version="{qr_version}" data-qr-modules="{qr_n}" data-qr-ecc="M" data-qr-quiet="{qr_quiet}" data-qr-box="70,8,26,26" data-qr-module-mm="{qr_mod_mm:.6f}">\n'
        f'    <path fill="#0f172a" d="{qr_path_d}"/>\n'
        '  </g>\n'
        '  <text x="83" y="38.0" text-anchor="middle" font-family="sans-serif" font-size="1.85" fill="#475569">Ověření štítku</text>\n'
        '  <line x1="4" y1="47.0" x2="96" y2="47.0" stroke="#cbd5e1" stroke-width="0.25"/>\n'
        '  <g id="label-bottom-meta" clip-path="url(#label-bottom-bar)">\n'
        + "\n".join(bottom_svg_lines)
        + '\n  </g>\n'
        f'  <metadata data-qr-url="{escape(qr_payload)}" data-template-version="{escape(template_version)}" data-label-id="{escape(label_id)}" data-label-version="{int(label_version)}"/>\n'
        '</svg>\n'
    ).encode("utf-8")
    return svg, hashlib.sha256(svg).hexdigest()


_DEFAULT_LABEL_STORE = object()


def _resolve_default_label_store() -> Any:
    mode = os.environ.get("POLARITA_LABEL_STORE_MODE", "").strip().lower()
    if mode == "memory":
        return InMemoryLabelRegistryStore()
    if mode == "pg" or socket.gethostname().split(".")[0] == "polarita-hq":
        return LabelRegistryPgStore()
    return InMemoryLabelRegistryStore()


class WorkshopTerminalService:
    """Dílenský kiosk kompletace, kusového ověření a tisku štítků CE / PHE (`S4`)."""

    def __init__(
        self,
        standards_register_ref: str = "registr-csn-3502/2026.1",
        *,
        label_spool_dir: Path | str | None = None,
        label_store: Any = _DEFAULT_LABEL_STORE,
        is_sample_mode: bool = False,
    ) -> None:
        self.standards_register_ref = standards_register_ref
        self._custom_label_spool_dir: Path | None = Path(label_spool_dir) if label_spool_dir is not None else None
        self._auto_label_spool_dir: Path | None = None
        self.label_store = _resolve_default_label_store() if label_store is _DEFAULT_LABEL_STORE else label_store
        self.is_sample_mode = bool(is_sample_mode)
        self.standards_not_applicable_allowlist: dict[str, set[str]] = {
            "ROZVADEC-NN-BYTOVY": {"MECHANICAL_OPERATION"},
            "ROZVADEC-NN-STAVENISTNI": set(),
        }
        self.persons_competent: dict[int, bool] = {}
        self.instruments: dict[str, dict[str, Any]] = {}
        self.units: dict[str, SwitchboardUnit] = {}
        self.operations: dict[str, dict[str, Any]] = {}
        self.operation_events: list[dict[str, Any]] = []
        self.seen_idempotency_keys: set[str] = set()
        self.component_scans: list[dict[str, Any]] = []
        self.verifications: dict[str, dict[str, Any]] = {}
        self.declarations: dict[str, dict[str, Any]] = {}
        self.decisions_queue: list[dict[str, Any]] = []
        self.protocols: list[dict[str, Any]] = []
        self.revoked_labels: list[dict[str, Any]] = []
        self._ver_seq: int = 0
        self._label_seq: int = 0

    def set_person_competence(self, person_no: int, competent: bool) -> None:
        self.persons_competent[_validate_person_no(person_no)] = bool(competent)

    def register_instrument(self, instrument: dict[str, Any]) -> None:
        code = str(instrument.get("evidencni_cislo") or "").strip().upper()
        if not INSTRUMENT_CODE_RE.fullmatch(code):
            raise TerminalProblem(400, f"Neplatné evidenční číslo měřidla '{code}'.", error_code="NEPLATNE_MERIDLO")
        copy_item = dict(instrument)
        copy_item["evidencni_cislo"] = code
        self.instruments[code] = copy_item

    def register_unit(self, unit: SwitchboardUnit) -> None:
        self.units[unit.unit_id] = unit

    def _assert_person_competent(self, person_no: int) -> int:
        person = _validate_person_no(person_no)
        if not self.persons_competent.get(person, False):
            raise TerminalProblem(
                422,
                f"Pracovník {person} nemá v Clean Room pohledu stav ZPŮSOBILÝ: ANO.",
                error_code="OSOBA_NEZPUSOBILA",
                details={"person_no": person},
            )
        return person

    def _enqueue_decision(self, proposal_type: str, case_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        dec_id = f"DEC-S4-{len(self.decisions_queue) + 1:05d}"
        item = {
            "decision_id": dec_id,
            "status": "pending",
            "mutation_confirm_required": True,
            "approver_person_no": 1001,
            "proposal_type": proposal_type,
            "case_id": case_id,
            "payload": payload,
            "created_at": _now_iso(),
        }
        self.decisions_queue.append(item)
        return item

    def record_operation_event(
        self,
        *,
        unit_id: str,
        operation_id: str,
        person_no: int,
        kind: str,
        station_code: str = "KIOSK-101-01",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Zapisuje neměnné události `START / PAUSE / RESUME / STOP` bez PII."""
        if unit_id not in self.units:
            raise TerminalProblem(404, f"Rozváděč '{unit_id}' nenalezen.", error_code="ROZVADEC_NENALEZEN")
        if not STATION_CODE_RE.fullmatch(station_code):
            raise TerminalProblem(400, f"Neplatný kód kiosku '{station_code}'.", error_code="NEPLATNY_KIOSK")
        person = self._assert_person_competent(person_no)
        norm_kind = kind.strip().upper()
        if norm_kind not in {"START", "PAUSE", "RESUME", "STOP"}:
            raise TerminalProblem(400, f"Neplatný typ operace '{kind}'.", error_code="NEPLATNA_OPERACE")

        if idempotency_key and idempotency_key in self.seen_idempotency_keys:
            return {"status": "IDEMPOTENT_REPLAY", "operation_id": operation_id, "idempotency_key": idempotency_key}

        unit = self.units[unit_id]
        op = self.operations.setdefault(
            operation_id,
            {
                "operation_id": operation_id,
                "unit_id": unit_id,
                "case_id": unit.case_id,
                "person_no": person,
                "station_code": station_code,
                "status": "READY",
            },
        )

        if norm_kind in {"START", "RESUME"}:
            for other_id, other_op in self.operations.items():
                if other_id != operation_id and other_op["person_no"] == person and other_op["status"] == "RUNNING":
                    raise TerminalProblem(
                        409,
                        f"Pracovník {person} už má spuštěnou jinou operaci '{other_id}'.",
                        error_code="SOUBEZNA_OPERACE",
                    )
            op["status"] = "RUNNING"
        elif norm_kind == "PAUSE":
            op["status"] = "PAUSED"
        elif norm_kind == "STOP":
            op["status"] = "DONE"

        evt = {
            "event_id": f"OP-EVT-{len(self.operation_events) + 1:05d}",
            "operation_id": operation_id,
            "unit_id": unit_id,
            "case_id": unit.case_id,
            "person_no": person,
            "station_code": station_code,
            "kind": norm_kind,
            "occurred_at": _now_iso(),
            "idempotency_key": idempotency_key,
        }
        self.operation_events.append(evt)
        if idempotency_key:
            self.seen_idempotency_keys.add(idempotency_key)
        return {"status": op["status"], "event": evt}

    def scan_component(
        self,
        *,
        unit_id: str,
        bom_line_ref: str,
        gtin: str | None,
        serial_number: str,
        person_no: int,
        scan_method: str = "GS1_DATAMATRIX",
        label_photo_key: str | None = None,
    ) -> dict[str, Any]:
        """Zaznamená S/N zabudovaného přístroje do kusovníku; duplicitní S/N odmítá."""
        unit = self.units.get(unit_id)
        if unit is None:
            raise TerminalProblem(404, f"Rozváděč '{unit_id}' nenalezen.", error_code="ROZVADEC_NENALEZEN")
        person = self._assert_person_competent(person_no)
        sn = str(serial_number or "").strip()
        if not sn:
            raise TerminalProblem(400, "Sériové číslo nesmí být prázdné.", error_code="NEPLATNE_SN")
        method = scan_method.strip().upper()
        if method == "MANUAL" and not str(label_photo_key or "").strip():
            raise TerminalProblem(
                422,
                "Ruční zápis S/N vyžaduje fotografii štítku přístroje.",
                error_code="CHYBI_FOTO_STITKU",
            )
        for existing in self.component_scans:
            if existing["serial_number"] == sn and (not gtin or existing["gtin"] == gtin):
                raise TerminalProblem(
                    422,
                    f"Sériové číslo '{sn}' je již naskenováno v rozváděči '{existing['unit_id']}'.",
                    error_code="DUPLICITNI_SN",
                )
        record = {
            "scan_id": f"SCAN-{len(self.component_scans) + 1:05d}",
            "unit_id": unit_id,
            "case_id": unit.case_id,
            "bom_line_ref": bom_line_ref,
            "gtin": gtin,
            "serial_number": sn,
            "scan_method": method,
            "label_photo_key": label_photo_key,
            "scanned_by_person_no": person,
            "scanned_at": _now_iso(),
        }
        self.component_scans.append(record)
        return record

    def open_verification(
        self,
        *,
        unit_id: str,
        verifier_person_no: int,
        station_code: str = "KIOSK-101-01",
        verification_id: str | None = None,
    ) -> dict[str, Any]:
        """Otevře kusové ověření rozváděče po kontrole předpokladů (Hard-Stop)."""
        unit = self.units.get(unit_id)
        if unit is None:
            raise TerminalProblem(404, f"Rozváděč '{unit_id}' nenalezen.", error_code="ROZVADEC_NENALEZEN")
        if not STATION_CODE_RE.fullmatch(station_code):
            raise TerminalProblem(400, f"Neplatný kód kiosku '{station_code}'.", error_code="NEPLATNY_KIOSK")
        person = self._assert_person_competent(verifier_person_no)

        if not unit.design_verification_ref:
            raise TerminalProblem(
                422,
                "Chybí ověření návrhu rozváděče včetně výpočtu oteplení (cad-urs-engine).",
                error_code="CHYBI_OVERENI_NAVRHU",
            )

        scanned_boms = {s["bom_line_ref"] for s in self.component_scans if s["unit_id"] == unit_id}
        missing_boms = [b for b in unit.required_serialized_bom if b not in scanned_boms]
        if missing_boms:
            raise TerminalProblem(
                422,
                f"Chybí naskenovaná S/N pro položky kusovníku: {', '.join(missing_boms)}.",
                error_code="NEUPLNY_KUSOVNIK",
            )

        for ver in self.verifications.values():
            if ver["unit_id"] == unit_id and ver["status"] in {"OPEN", "IN_PROGRESS"}:
                raise TerminalProblem(
                    409,
                    f"Rozváděč '{unit_id}' již má otevřené kusové ověření '{ver['verification_id']}'.",
                    error_code="OTEVRENE_OVERENI",
                )

        if verification_id is not None:
            ver_id = str(verification_id).strip()
            if not ver_id:
                raise TerminalProblem(400, "Neplatné ID kusového ověření.", error_code="NEPLATNE_ID_OVERENI")
            if ver_id in self.verifications:
                raise TerminalProblem(
                    409,
                    f"Kusové ověření '{ver_id}' již existuje.",
                    error_code="DUPLICITNI_ID_OVERENI",
                )
        else:
            self._ver_seq += 1
            ver_id = f"VER-{self._ver_seq:05d}"
            while ver_id in self.verifications:
                self._ver_seq += 1
                ver_id = f"VER-{self._ver_seq:05d}"
        ver_record = {
            "verification_id": ver_id,
            "unit_id": unit_id,
            "case_id": unit.case_id,
            "serial_number": unit.serial_number,
            "type_designation": unit.type_designation,
            "standards_register_ref": self.standards_register_ref,
            "design_verification_ref": unit.design_verification_ref,
            "station_code": station_code,
            "verifier_person_no": person,
            "verifier_competent": True,
            "opened_at": _now_iso(),
            "status": "IN_PROGRESS",
            "items": {},
            "label_photo_keys": [],
            "overall_verdict": None,
            "protocol_sha256": None,
        }
        self.verifications[ver_id] = ver_record
        unit.status = "IN_VERIFICATION"
        return ver_record

    def record_verification_point(
        self,
        *,
        verification_id: str,
        point_code: str,
        method: str,
        verdict: str,
        performed_by_person_no: int,
        instrument_code: str | None = None,
        measured_value: Decimal | int | float | str | None = None,
        measured_unit: str | None = None,
        defect_note: str | None = None,
        not_applicable_reason: str | None = None,
        test_date: date | str | None = None,
    ) -> dict[str, Any]:
        """Zapíše jeden bod 9bodového checklistu kusového ověření."""
        ver = self.verifications.get(verification_id)
        if ver is None:
            raise TerminalProblem(404, f"Ověření '{verification_id}' nenalezeno.", error_code="OVERENI_NENALEZENO")
        if ver["status"] not in {"OPEN", "IN_PROGRESS"}:
            raise TerminalProblem(409, "Ověření již bylo uzavřeno nebo zneplatněno.", error_code="OVERENI_UZAVRENO")

        person = self._assert_person_competent(performed_by_person_no)
        if point_code not in VERIFICATION_POINT_MAP:
            raise TerminalProblem(400, f"Neznámý bod checklistu '{point_code}'.", error_code="NEPLATNY_BOD")

        norm_method = method.strip().upper()
        norm_verdict = verdict.strip().upper()
        if norm_method not in ALL_METHODS:
            raise TerminalProblem(400, f"Neplatný způsob ověření '{method}'.", error_code="NEPLATNA_METODA")
        if norm_verdict not in VALID_VERDICTS:
            raise TerminalProblem(400, f"Neplatný výrok '{verdict}'.", error_code="NEPLATNY_VYROK")

        if norm_verdict == "NEPOUZIJE_SE":
            unit = self.units[ver["unit_id"]]
            allowed = self.standards_not_applicable_allowlist.get(unit.type_designation, set())
            if point_code not in allowed:
                raise TerminalProblem(
                    422,
                    f"Výrok NEPOUZIJE_SE není pro bod '{point_code}' v registru 3502 povolen.",
                    error_code="NEPOUZIJE_SE_ZAKAZANO",
                )
            if not str(not_applicable_reason or "").strip():
                raise TerminalProblem(422, "Výrok NEPOUZIJE_SE vyžaduje zdůvodnění.", error_code="CHYBI_ZDŮVODNENI")

        if norm_verdict == "NEVYHOVUJE" and not str(defect_note or "").strip():
            raise TerminalProblem(422, "Výrok NEVYHOVUJE vyžaduje popis závady.", error_code="CHYBI_POPIS_ZAVADY")

        if point_code in INSTRUMENT_REQUIRED_POINTS and norm_verdict != "NEPOUZIJE_SE":
            if norm_method not in INSTRUMENT_METHODS:
                raise TerminalProblem(
                    422,
                    f"Bod '{point_code}' vyžaduje měření nebo zkoušku kalibrovaným měřidlem.",
                    error_code="POVINNE_MERIDLO",
                )

        needs_instrument = norm_verdict != "NEPOUZIJE_SE" and norm_method in INSTRUMENT_METHODS
        eval_date = _parse_date(test_date, "test_date") if test_date is not None else _now_prague().date()
        cal_snapshot: dict[str, Any] | None = None
        measured_dec: str | None = None
        unit_str: str | None = None

        if needs_instrument:
            code = str(instrument_code or "").strip().upper()
            instrument = self.instruments.get(code)
            if instrument is None:
                raise TerminalProblem(422, f"Chybí platné měřidlo '{code}'.", error_code="CHYBI_MERIDLO")
            check_m08_calibration_lock(instrument, start_date=eval_date, end_date=eval_date, today=eval_date)
            if measured_value is None or not str(measured_unit or "").strip():
                raise TerminalProblem(
                    422,
                    f"Bod '{point_code}' vyžaduje naměřenou hodnotu a jednotku.",
                    error_code="CHYBI_HODNOTA_MERENI",
                )
            measured_dec = str(_to_decimal(measured_value, "measured_value"))
            unit_str = str(measured_unit).strip()
            cal_snapshot = {
                "evidencni_cislo": code,
                "nazev": instrument.get("nazev"),
                "kalibrace_cislo": instrument.get("kalibrace_cislo"),
                "kalibrace_platna_do": instrument.get("kalibrace_platna_do"),
            }

        item_record = {
            "point_code": point_code,
            "point_no": VERIFICATION_POINT_MAP[point_code]["no"],
            "point_title": VERIFICATION_POINT_MAP[point_code]["title"],
            "method": norm_method,
            "verdict": norm_verdict,
            "measured_value": measured_dec,
            "measured_unit": unit_str,
            "instrument": cal_snapshot,
            "performed_by_person_no": person,
            "performed_on": eval_date.isoformat(),
            "defect_note": (defect_note or "").strip() or None,
            "not_applicable_reason": (not_applicable_reason or "").strip() or None,
        }
        ver["items"][point_code] = item_record
        return item_record

    def close_verification(
        self,
        *,
        verification_id: str,
        label_photo_keys: list[str],
        online_with_server: bool = True,
        test_date: date | str | None = None,
    ) -> dict[str, Any]:
        """Uzavře kusové ověření rozváděče, vystaví protokol se SHA-256 a DRAFT prohlášení."""
        if not online_with_server:
            raise TerminalProblem(
                422,
                "Uzavření kusového ověření z offline fronty bez spojení se serverem je zakázáno.",
                error_code="OFFLINE_UZAVRENI_ZAKAZANO",
            )
        ver = self.verifications.get(verification_id)
        if ver is None:
            raise TerminalProblem(404, f"Ověření '{verification_id}' nenalezeno.", error_code="OVERENI_NENALEZENO")
        if ver["status"] not in {"OPEN", "IN_PROGRESS"}:
            raise TerminalProblem(
                409,
                f"Ověření '{verification_id}' je ve stavu '{ver['status']}' a nelze ho znovu uzavřít.",
                error_code="NEPLATNY_STAV",
            )
        self._assert_person_competent(ver["verifier_person_no"])

        missing_points = [pt["code"] for pt in VERIFICATION_POINTS if pt["code"] not in ver["items"]]
        if missing_points:
            raise TerminalProblem(
                422,
                f"Checklist není úplný, chybí body: {', '.join(missing_points)}.",
                error_code="NEUPLNY_CHECKLIST",
            )

        if all(item["verdict"] == "NEPOUZIJE_SE" for item in ver["items"].values()):
            raise TerminalProblem(422, "Všech 9 bodů nemůže mít výrok NEPOUZIJE_SE.", error_code="NEPLATNY_CHECKLIST")

        clean_photos = [str(k).strip() for k in label_photo_keys if str(k).strip()]
        if not clean_photos:
            raise TerminalProblem(
                422,
                "Kusové ověření vyžaduje fotografii výrobního štítku rozváděče.",
                error_code="CHYBI_FOTO_STITKU",
            )

        eval_date = _parse_date(test_date, "test_date") if test_date is not None else _now_prague().date()
        used_instruments: dict[str, dict[str, Any]] = {}
        for item in ver["items"].values():
            inst = item.get("instrument")
            if inst:
                code = inst["evidencni_cislo"]
                current_inst = self.instruments.get(code)
                if current_inst is None:
                    raise TerminalProblem(422, f"Měřidlo '{code}' zmizelo z registru.", error_code="CHYBI_MERIDLO")
                check_m08_calibration_lock(current_inst, start_date=eval_date, end_date=eval_date, today=eval_date)
                used_instruments[code] = inst

        any_fail = any(item["verdict"] == "NEVYHOVUJE" for item in ver["items"].values())
        overall = "NEVYHOVUJE" if any_fail else "VYHOVUJE"
        unit = self.units[ver["unit_id"]]

        ver["label_photo_keys"] = clean_photos
        ver["overall_verdict"] = overall
        ver["closed_at"] = _now_iso()
        ver["status"] = "CLOSED_FAIL" if any_fail else "CLOSED_PASS"

        protocol_body = {
            "protocol_type": "KUSOVE_OVERENI_ROZVADECE",
            "standard_basis": "platná norma pro rozváděče nízkého napětí (registr 3502)",
            "standards_register_ref": ver["standards_register_ref"],
            "verification_id": ver["verification_id"],
            "unit_id": ver["unit_id"],
            "case_id": ver["case_id"],
            "serial_number": ver["serial_number"],
            "type_designation": ver["type_designation"],
            "verifier_person_no": ver["verifier_person_no"],
            "overall_verdict": overall,
            "instruments": list(used_instruments.values()),
            "points": [ver["items"][pt["code"]] for pt in VERIFICATION_POINTS],
            "label_photo_keys": clean_photos,
            "closed_at": ver["closed_at"],
        }
        protocol_sha256 = _sha256_canonical(protocol_body)
        ver["protocol_sha256"] = protocol_sha256
        protocol_record = {**protocol_body, "protocol_sha256": protocol_sha256}
        self.protocols.append(protocol_record)

        if any_fail:
            now_ts = _now_iso()
            fail_reason = "Nové kusové ověření rozváděče nevyhovělo (CLOSED_FAIL)."
            staged_fail_jobs: dict[str, dict[str, Any]] = {}
            revoked_on_fail: list[dict[str, Any]] = []
            for ltype, orig_job in unit.label_jobs.items():
                cand = deepcopy(orig_job)
                prev_status = cand.get("status")
                if prev_status == "READY":
                    cand["status"] = "BLOCKED"
                elif prev_status in {"READY_FOR_PRINT", "AWAITING_QC", "QC_FAILED", "PRINTED"}:
                    cand["status"] = "REVOKED"
                    cand["stav_cz"] = "ZNEPLATNENO"
                    cand["revoked_at"] = now_ts
                    cand["revoked_by_person_no"] = ver["verifier_person_no"]
                    cand["revoke_reason"] = fail_reason
                    cand["recall"] = {
                        "required": True,
                        "status": "PENDING_REMOVAL",
                        "old_label_id": cand.get("label_id", ""),
                        "old_artwork_sha256": cand.get("artwork_sha256", ""),
                        "reason": fail_reason,
                        "removed_at": None,
                        "removed_by_person_no": None,
                        "disposal_note": "",
                        "photo_ref": "",
                        "replaced_by_label_id": None,
                    }
                    revoked_on_fail.append(deepcopy(cand))
                staged_fail_jobs[ltype] = cand

            to_sync_fail = [
                cand for cand in staged_fail_jobs.values()
                if cand.get("label_id") and cand.get("status") in {"REVOKED", "BLOCKED"}
            ]
            self._sync_labels_to_store_atomic(unit, to_sync_fail)

            for ltype, cand in staged_fail_jobs.items():
                unit.label_jobs[ltype] = cand
            for snap in revoked_on_fail:
                unit.label_history.append(deepcopy(snap))
                self.revoked_labels.append(deepcopy(snap))
            for decl in self.declarations.values():
                if decl["unit_id"] == unit.unit_id and decl["status"] != "REVOKED":
                    decl["status"] = "REVOKED"
                    decl["revoke_reason"] = fail_reason
            if unit.passport_ref:
                unit.revoked_passport_ref = unit.passport_ref
            unit.status = "VERIFIED_FAIL"
            return {
                "verification_id": ver["verification_id"],
                "status": ver["status"],
                "overall_verdict": overall,
                "protocol_sha256": protocol_sha256,
                "protocol": protocol_record,
                "declaration": None,
                "label_jobs": unit.label_jobs,
                "revoked_labels": revoked_on_fail,
            }

        unit.status = "VERIFIED_PASS"
        unit.passport_ref = f"PAS-{unit.serial_number}-{ver['verification_id']}"
        dec_id = f"DECL-{ver['verification_id']}-{secrets.token_hex(3).upper()}"
        decl = {
            "declaration_id": dec_id,
            "unit_id": unit.unit_id,
            "verification_id": ver["verification_id"],
            "case_id": unit.case_id,
            "status": "DRAFT",
            "signed_by_person_no": None,
            "signed_by_ai_allowed": False,
            "protocol_sha256": protocol_sha256,
        }
        decision = self._enqueue_decision(
            "EU_DECLARATION_OF_CONFORMITY",
            unit.case_id,
            {
                "declaration_id": dec_id,
                "unit_id": unit.unit_id,
                "serial_number": unit.serial_number,
                "protocol_sha256": protocol_sha256,
                "note": "ai připravilo DRAFT; podpis náleží výhradně osobě 1001.",
            },
        )
        decl["decisions_ref"] = decision["decision_id"]
        self.declarations[dec_id] = decl

        return {
            "verification_id": ver["verification_id"],
            "status": ver["status"],
            "overall_verdict": overall,
            "protocol_sha256": protocol_sha256,
            "protocol": protocol_record,
            "declaration": decl,
            "decision": decision,
            "label_jobs": unit.label_jobs,
        }

    def sign_declaration_and_unlock_labels(
        self,
        *,
        declaration_id: str,
        signer_person_no: int,
        authorized_signer: bool = False,
    ) -> dict[str, Any]:
        """Podepíše EU prohlášení o shodě oprávněným jednatelem (nikdy ai) a odemkne tisk štítků CE / PHE."""
        signer = _validate_person_no(signer_person_no)
        if not authorized_signer and signer != 1001:
            raise TerminalProblem(
                403,
                "EU prohlášení o shodě smí podepsat výhradně oprávněný jednatel (nikdy ai).",
                error_code="PODPIS_POUZE_1001",
            )
        decl = self.declarations.get(declaration_id)
        if decl is None:
            raise TerminalProblem(404, f"Prohlášení '{declaration_id}' nenalezeno.", error_code="PROHLASENI_NENALEZENO")
        if decl["status"] != "DRAFT":
            raise TerminalProblem(
                409,
                f"Prohlášení '{declaration_id}' je ve stavu '{decl['status']}' a nelze ho podepsat.",
                error_code="NEPLATNY_STAV",
            )
        ver = self.verifications[decl["verification_id"]]
        if ver["status"] != "CLOSED_PASS":
            raise TerminalProblem(422, "Ověření není ve stavu CLOSED_PASS.", error_code="NEPLATNY_PODKLAD")

        unit = self.units[decl["unit_id"]]
        decl["status"] = "SIGNED"
        decl["signed_by_person_no"] = signer
        decl["signed_at"] = _now_iso()
        unit.status = "PASSPORT_ISSUED"

        for job in unit.label_jobs.values():
            if job["status"] == "BLOCKED":
                job["status"] = "READY"
        return {"declaration": decl, "unit_status": unit.status, "label_jobs": unit.label_jobs}

    def void_passed_verification(self, *, verification_id: str, confirmed_by_person_no: int, reason: str) -> dict[str, Any]:
        """Atomicky zneplatní uzavřené ověření, odvolá prohlášení, zamkne čekající a zneplatní vytištěné štítky (Š2)."""
        if confirmed_by_person_no != 1001:
            raise TerminalProblem(403, "Zneplatnit ověření smí pouze 1001 v Decisions.", error_code="VYHRAZENO_1001")
        if len(reason.strip()) < 5:
            raise TerminalProblem(400, "Zneplatnění vyžaduje písemný důvod.", error_code="CHYBI_DUVOD")

        ver = self.verifications.get(verification_id)
        if ver is None:
            raise TerminalProblem(404, f"Ověření '{verification_id}' nenalezeno.", error_code="OVERENI_NENALEZENO")
        if ver["status"] != "CLOSED_PASS":
            raise TerminalProblem(409, "Lze zneplatnit pouze uzavřené vyhovující ověření.", error_code="NEPLATNY_STAV")

        unit = self.units[ver["unit_id"]]
        now_ts = _now_iso()
        clean_reason = reason.strip()

        # PERSIST-FIRST: připravíme kandidátní stavy bez mutace paměti a NEJPRVE uložíme REVOKED do label_store!
        staged_jobs: dict[str, dict[str, Any]] = {}
        revoked_now: list[dict[str, Any]] = []
        for ltype, orig_job in unit.label_jobs.items():
            cand = deepcopy(orig_job)
            prev_status = cand.get("status")
            if prev_status == "READY":
                cand["status"] = "BLOCKED"
            elif prev_status == "READY_FOR_PRINT":
                cand["status"] = "BLOCKED"
                cand["cancelled_before_print"] = True
                cand["cancel_reason"] = clean_reason
            elif prev_status in {"PRINTED", "AWAITING_QC", "QC_FAILED"}:
                cand["status"] = "REVOKED"
                cand["stav_cz"] = "ZNEPLATNENO"
                cand["revoked_at"] = now_ts
                cand["revoked_by_person_no"] = confirmed_by_person_no
                cand["revoke_reason"] = clean_reason
                cand["recall"] = {
                    "required": True,
                    "status": "PENDING_REMOVAL",
                    "old_label_id": cand.get("label_id", ""),
                    "old_artwork_sha256": cand.get("artwork_sha256", ""),
                    "reason": clean_reason,
                    "removed_at": None,
                    "removed_by_person_no": None,
                    "disposal_note": "",
                    "photo_ref": "",
                    "replaced_by_label_id": None,
                }
                revoked_now.append(deepcopy(cand))
            staged_jobs[ltype] = cand

        # Atomický zápis všech zneplatněných/blokovaných štítků v JEDNÉ SQL transakci PŘED mutací paměti (fail-closed!).
        to_sync = [
            cand
            for cand in staged_jobs.values()
            if cand.get("label_id") and cand.get("status") in {"REVOKED", "BLOCKED"}
        ]
        self._sync_labels_to_store_atomic(unit, to_sync)

        # Teprve po potvrzeném zápisu do registru přepíšeme lokální stav v paměti.
        ver["status"] = "VOIDED"
        ver["void_reason"] = clean_reason
        for decl in self.declarations.values():
            if decl["verification_id"] == verification_id and decl["status"] != "REVOKED":
                decl["status"] = "REVOKED"
                decl["revoke_reason"] = clean_reason

        for ltype, cand in staged_jobs.items():
            unit.label_jobs[ltype] = cand
        for snapshot in revoked_now:
            unit.label_history.append(deepcopy(snapshot))
            self.revoked_labels.append(deepcopy(snapshot))

        unit.revoked_passport_ref = unit.passport_ref
        unit.status = "IN_VERIFICATION"
        return {
            "verification_status": ver["status"],
            "label_jobs": unit.label_jobs,
            "unit_status": unit.status,
            "revoked_labels": revoked_now,
        }

    def _latest_unit_verification(self, unit: SwitchboardUnit) -> dict[str, Any] | None:
        unit_vers = [
            (idx, v)
            for idx, v in enumerate(self.verifications.values())
            if v.get("unit_id") == unit.unit_id
        ]
        if not unit_vers:
            return None
        unit_vers.sort(key=lambda pair: (str(pair[1].get("closed_at") or pair[1].get("opened_at") or ""), pair[0]))
        return unit_vers[-1][1]

    def _has_valid_label_prerequisites(self, unit: SwitchboardUnit) -> bool:
        latest_ver = self._latest_unit_verification(unit)
        if latest_ver is None or latest_ver.get("status") != "CLOSED_PASS":
            return False
        latest_vid = latest_ver.get("verification_id")
        has_signed_latest_decl = any(
            d["unit_id"] == unit.unit_id
            and d["verification_id"] == latest_vid
            and d["status"] == "SIGNED"
            for d in self.declarations.values()
        )
        passport_valid = bool(unit.passport_ref) and unit.passport_ref != unit.revoked_passport_ref
        return has_signed_latest_decl and passport_valid

    def _assert_valid_label_prerequisites(self, unit: SwitchboardUnit) -> None:
        if self._has_valid_label_prerequisites(unit):
            return
        latest_ver = self._latest_unit_verification(unit)
        if latest_ver is not None and latest_ver.get("status") in {"CLOSED_FAIL", "BLOCKED", "VOIDED"}:
            raise TerminalProblem(
                422,
                f"Nejnovější kusové ověření '{latest_ver.get('verification_id')}' rozváděče nevyhovělo nebo bylo zneplatněno ({latest_ver.get('status')}) — operace se štítkem je zablokována.",
                error_code="NEJNOVJESI_OVERENI_NEVYHOVUJE",
            )
        raise TerminalProblem(
            422,
            "Tisk nebo uvolnění štítku CE/PHE je zablokováno: chybí platné nejnovější ověření, pas nebo podepsané prohlášení 1001.",
            error_code="TISK_ZABLOKOVAN",
        )

    def _build_store_record(self, unit: SwitchboardUnit, job: dict[str, Any]) -> dict[str, Any]:
        recall = job.get("recall") if isinstance(job.get("recall"), dict) else {}
        return {
            "label_id": job["label_id"],
            "label_version": int(job.get("version") or 1),
            "label_type": job.get("label_type", "CE_NAMEPLATE"),
            "unit_id": unit.unit_id,
            "serial_number": unit.serial_number,
            "type_designation": unit.type_designation,
            "manufacturer_name": job.get("manufacturer_name", unit.manufacturer_name),
            "datum_vyroby": job.get("datum_vyroby", unit.datum_vyroby),
            "product_standard": job.get("product_standard", unit.product_standard),
            "template_version": job.get("template_version", unit.template_version),
            "artwork_sha256": job.get("artwork_sha256", ""),
            "status": job.get("status", "READY_FOR_PRINT"),
            "vystupni_kontrola_ok": bool(job.get("vystupni_kontrola_ok", False)),
            "printed_at": job.get("printed_at"),
            "revoked_at": job.get("revoked_at"),
            "replaced_by_label_id": recall.get("replaced_by_label_id"),
            "nahrazuje_stitek_id": job.get("nahrazuje_stitek_id") or None,
            "is_sample": self.is_sample_mode,
        }

    def _sync_labels_to_store_atomic(self, unit: SwitchboardUnit, jobs: Sequence[dict[str, Any]]) -> None:
        if self.label_store is None:
            return
        records = [self._build_store_record(unit, j) for j in jobs if j.get("label_id")]
        if not records:
            return
        if hasattr(self.label_store, "upsert_labels_atomic"):
            self.label_store.upsert_labels_atomic(records)
        else:
            for rec in records:
                self.label_store.upsert_label(rec)

    def _sync_label_to_store(self, unit: SwitchboardUnit, job: dict[str, Any]) -> None:
        self._sync_labels_to_store_atomic(unit, [job])

    def _resolve_label_output_dir(self, output_dir: Path | str | None) -> Path:
        if output_dir is not None:
            return Path(output_dir)
        if self._custom_label_spool_dir is not None:
            return self._custom_label_spool_dir
        if self._auto_label_spool_dir is None:
            self._auto_label_spool_dir = Path(tempfile.mkdtemp(prefix="polarita_s4_labels_"))
        return self._auto_label_spool_dir

    def print_label(
        self,
        *,
        unit_id: str,
        label_type: str,
        person_no: int,
        station_code: str = "KIOSK-101-01",
        template_version: str | None = None,
        datum_vyroby: date | str | None = None,
        product_standard: str | None = None,
        manufacturer_name: str | None = None,
        output_dir: Path | str | None = None,
        confirm_physical_print: bool = False,
        printer_job_id: str | None = None,
        photo_ref: str = "",
        vystupni_kontrola_ok: bool | None = None,
        kontrolor_person_no: int | None = None,
        vystupni_kontrola_poznamka: str = "",
    ) -> dict[str, Any]:
        """Připraví skutečný tiskový soubor štítku (SVG 100×60 mm s QR) na disku a přepne úlohu do `READY_FOR_PRINT` (Š1).

        Bez reálného tiskového souboru na disku, potvrzení tiskárny (`printer_job_id`) a výslovné
        výstupní kontroly kusu (`vystupni_kontrola_ok=True` + `kontrolor_person_no`) se úloha NESMÍ
        přepnout do `PRINTED` ani kus do `LABELLED`.
        """
        unit = self.units.get(unit_id)
        if unit is None:
            raise TerminalProblem(404, f"Rozváděč '{unit_id}' nenalezen.", error_code="ROZVADEC_NENALEZEN")
        person = self._assert_person_competent(person_no)
        job = unit.label_jobs.get(label_type)
        if job is None:
            raise TerminalProblem(400, f"Neznámý typ štítku '{label_type}'.", error_code="NEPLATNY_STITEK")

        self._assert_valid_label_prerequisites(unit)
        if job["status"] != "READY":
            raise TerminalProblem(
                422,
                "Tisk štítku CE/PHE je zablokován: úloha není ve stavu READY (příp. chybí řízený dotisk).",
                error_code="TISK_ZABLOKOVAN",
            )

        eff_template = str(template_version if template_version is not None else unit.template_version).strip()
        if not eff_template:
            raise TerminalProblem(422, "Chybí povinná verze šablony štítku (template_version).", error_code="CHYBI_VERZE_SABLONY")

        eff_date_raw = datum_vyroby if datum_vyroby is not None else (unit.datum_vyroby or _now_prague().date().isoformat())
        eff_date = _parse_date(eff_date_raw, "datum_vyroby").isoformat()

        eff_standard = str(product_standard if product_standard is not None else unit.product_standard).strip()
        if not eff_standard:
            raise TerminalProblem(422, "Chybí povinné označení výrobkové normy.", error_code="CHYBI_VYROBKOVA_NORMA")

        unit_mfr = str(unit.manufacturer_name or "").strip()
        req_mfr = str(manufacturer_name or "").strip() if manufacturer_name is not None else ""
        if unit_mfr and req_mfr and req_mfr.casefold() != unit_mfr.casefold():
            raise TerminalProblem(
                409,
                f"Výrobce '{req_mfr}' zadaný při tisku nesouhlasí s ověřeným výrobcem kusu '{unit_mfr}' — přepis identity výrobce je zakázán.",
                error_code="ROZPOR_IDENTITY_KUSU",
            )
        eff_manufacturer = unit_mfr or req_mfr
        if not eff_manufacturer:
            if unit.is_external_order:
                raise TerminalProblem(
                    422,
                    "U cizí zakázky musí být výslovně zadán skutečný výrobce rozváděče (nelze automaticky dosadit Polarita s.r.o.).",
                    error_code="CHYBI_VYROBCE",
                )
            eff_manufacturer = "Polarita s.r.o."

        self._label_seq += 1
        version = int(job.get("version") or 1)
        uid_tag = hashlib.sha256(f"{unit.unit_id}|{eff_manufacturer}".encode("utf-8")).hexdigest()[:4].upper()
        nonce = secrets.token_hex(4).upper()
        label_id = f"LBL-{unit.serial_number}-{label_type}-V{version}-{uid_tag}{nonce}"
        replaces_id = str(job.get("nahrazuje_stitek_id") or "")

        svg_bytes, artwork_sha256 = _render_label_artwork_svg(
            label_id=label_id,
            unit=unit,
            label_type=label_type,
            manufacturer_name=eff_manufacturer,
            datum_vyroby=eff_date,
            product_standard=eff_standard,
            template_version=eff_template,
            label_version=version,
            nahrazuje_stitek_id=replaces_id,
        )

        out_path = self._resolve_label_output_dir(output_dir)
        out_path.mkdir(parents=True, exist_ok=True)
        target_file = out_path / f"{label_id}.svg"
        target_file.write_bytes(svg_bytes)
        if hashlib.sha256(target_file.read_bytes()).hexdigest() != artwork_sha256:
            raise TerminalProblem(500, "Ověření SHA-256 zapsaného tiskového souboru selhalo.", error_code="CHYBA_TISKOVEHO_SOUBORU")
        print_file_path = str(target_file)

        candidate_job = deepcopy(job)
        candidate_job["label_id"] = label_id
        candidate_job["version"] = version
        candidate_job["status"] = "READY_FOR_PRINT"
        candidate_job["render_state"] = "RENDERED"
        candidate_job["rendered_by_person_no"] = person
        candidate_job["rendered_at"] = _now_iso()
        candidate_job["station_code"] = station_code
        candidate_job["template_version"] = eff_template
        candidate_job["datum_vyroby"] = eff_date
        candidate_job["product_standard"] = eff_standard
        candidate_job["manufacturer_name"] = eff_manufacturer
        candidate_job["print_file_name"] = f"{label_id}.svg"
        candidate_job["print_file_mime"] = "image/svg+xml"
        candidate_job["print_file_size_bytes"] = len(svg_bytes)
        candidate_job["print_file_path"] = print_file_path
        candidate_job["artwork_path"] = print_file_path
        candidate_job["print_file_svg"] = svg_bytes.decode("utf-8")
        candidate_job["artwork_sha256"] = artwork_sha256
        candidate_job["payload_hash"] = artwork_sha256
        candidate_job["verify_url"] = _build_label_verify_url(
            label_id=label_id,
            version=version,
            serial_number=unit.serial_number,
        )

        # PERSIST-FIRST: nejprve potvrzený zápis do registru, až poté lokální mutace!
        self._sync_label_to_store(unit, candidate_job)
        job.clear()
        job.update(candidate_job)

        if confirm_physical_print:
            return self.confirm_label_printed(
                unit_id=unit_id,
                label_type=label_type,
                person_no=person,
                print_file_sha256=artwork_sha256,
                printer_job_id=str(printer_job_id or ""),
                station_code=station_code,
                photo_ref=photo_ref,
                vystupni_kontrola_ok=vystupni_kontrola_ok,
                kontrolor_person_no=kontrolor_person_no,
                vystupni_kontrola_poznamka=vystupni_kontrola_poznamka,
            )
        return job

    def _verify_label_disk_file(self, job: dict[str, Any]) -> tuple[bytes, str]:
        artwork_path_raw = str(job.get("artwork_path") or job.get("print_file_path") or "").strip()
        if not artwork_path_raw:
            job["last_confirm_error"] = "TISKOVY_SOUBOR_CHYBI"
            raise TerminalProblem(
                409,
                "Nelze potvrdit tisk: chybí cesta k vygenerovanému tiskovému souboru na disku (artwork_path).",
                error_code="TISKOVY_SOUBOR_CHYBI",
            )
        artwork_file = Path(artwork_path_raw)
        if not artwork_file.is_file():
            job["last_confirm_error"] = "TISKOVY_SOUBOR_CHYBI"
            raise TerminalProblem(
                409,
                f"Nelze potvrdit tisk: tiskový soubor '{artwork_file.name}' na disku neexistuje nebo byl odstraněn.",
                error_code="TISKOVY_SOUBOR_CHYBI",
                details={"artwork_path": artwork_path_raw},
            )
        disk_bytes = artwork_file.read_bytes()
        if len(disk_bytes) == 0:
            job["last_confirm_error"] = "TISKOVY_SOUBOR_PRAZDNY"
            raise TerminalProblem(
                422,
                f"Nelze potvrdit tisk: tiskový soubor '{artwork_file.name}' na disku je prázdný (0 B).",
                error_code="TISKOVY_SOUBOR_PRAZDNY",
                details={"artwork_path": artwork_path_raw},
            )
        expected_sha = str(job["artwork_sha256"]).strip().lower()
        disk_sha256 = hashlib.sha256(disk_bytes).hexdigest()
        if disk_sha256 != expected_sha:
            job["last_confirm_error"] = "TISKOVY_SOUBOR_ZMENEN"
            raise TerminalProblem(
                422,
                "Nelze potvrdit tisk: tiskový soubor na disku byl po vygenerování změněn (SHA-256 nesouhlasí).",
                error_code="TISKOVY_SOUBOR_ZMENEN",
                details={"expected_sha256": expected_sha, "disk_sha256": disk_sha256},
            )
        return disk_bytes, disk_sha256

    def confirm_label_printed(
        self,
        *,
        unit_id: str,
        label_type: str,
        person_no: int,
        print_file_sha256: str,
        printer_job_id: str,
        station_code: str = "KIOSK-101-01",
        photo_ref: str = "",
        vystupni_kontrola_ok: bool | None = None,
        kontrolor_person_no: int | None = None,
        vystupni_kontrola_poznamka: str = "",
    ) -> dict[str, Any]:
        """Potvrdí tiskovou úlohu na fyzickém souboru.

        (a) Bez výslovné výstupní kontroly (`vystupni_kontrola_ok=None`) zastaví úlohu v `AWAITING_QC`
            (NIKDY automaticky neoznačí `vystupni_kontrola_ok=True`, `PRINTED` ani `LABELLED`).
        (b) Do `PRINTED` / `LABELLED` přejde až po výslovném `vystupni_kontrola_ok=True` a zadaném
            způsobilém kontrolorovi (`kontrolor_person_no`), buď přímo zde nebo krokem `record_label_output_qc`.
        """
        unit = self.units.get(unit_id)
        if unit is None:
            raise TerminalProblem(404, f"Rozváděč '{unit_id}' nenalezen.", error_code="ROZVADEC_NENALEZEN")
        person = self._assert_person_competent(person_no)
        job = unit.label_jobs.get(label_type)
        if job is None:
            raise TerminalProblem(400, f"Neznámý typ štítku '{label_type}'.", error_code="NEPLATNY_STITEK")

        if job.get("status") != "READY_FOR_PRINT" or not job.get("artwork_sha256"):
            raise TerminalProblem(
                409,
                "Nelze potvrdit tisk: úloha nemá vygenerovaný tiskový soubor ve stavu READY_FOR_PRINT.",
                error_code="CHYBI_TISKOVY_SOUBOR",
            )

        # (1) & (2) Tvrdá kontrola fyzické existence, nenulovosti a aktuálního SHA-256 souboru na disku
        disk_bytes, disk_sha256 = self._verify_label_disk_file(job)

        # (3) Neprázdné skutečné potvrzení tiskárny (odmítnutí prázdných a simulovaných placeholderů)
        clean_printer_job_id = _validate_printer_job_id(printer_job_id)

        if str(print_file_sha256 or "").strip().lower() != disk_sha256:
            raise TerminalProblem(
                422,
                "SHA-256 otisk tisknutého souboru nesouhlasí s ověřenou grafikou štítku na disku.",
                error_code="NESOULAD_OTISKU_GRAFIKY",
            )

        # (4) Kontrola explicitně předané výstupní kontroly ještě před mutací stavu
        if vystupni_kontrola_ok is False:
            raise TerminalProblem(
                422,
                "Výstupní kontrola kusu nevyhověla (vystupni_kontrola_ok=False) — štítek nesmí být vydán.",
                error_code="CHYBI_VYSTUPNI_KONTROLA",
            )
        if vystupni_kontrola_ok is not None and not isinstance(vystupni_kontrola_ok, bool):
            raise TerminalProblem(400, "Pole vystupni_kontrola_ok musí být bool nebo None.", error_code="NEPLATNY_VSTUP")
        if vystupni_kontrola_ok is True and kontrolor_person_no is None:
            raise TerminalProblem(
                422,
                "Kladná výstupní kontrola kusu vyžaduje výslovné osobní číslo kontrolora (kontrolor_person_no).",
                error_code="CHYBI_KONTROLOR_QC",
            )
        if vystupni_kontrola_ok is True and kontrolor_person_no is not None:
            self._assert_person_competent(kontrolor_person_no)

        if not self._has_valid_label_prerequisites(unit):
            job["status"] = "BLOCKED"
            self._assert_valid_label_prerequisites(unit)

        now_ts = _now_iso()
        candidate_job = deepcopy(job)
        candidate_job.pop("last_confirm_error", None)
        candidate_job["status"] = "AWAITING_QC"
        candidate_job["printed_by_person_no"] = person
        candidate_job["printed_at"] = now_ts
        candidate_job["printer_job_id"] = clean_printer_job_id
        candidate_job["station_code"] = station_code
        candidate_job["disk_sha256_verified"] = disk_sha256
        candidate_job["disk_size_bytes_verified"] = len(disk_bytes)
        candidate_job["vystupni_kontrola_ok"] = False
        candidate_job["vystupni_kontrola"] = {
            "ok": False,
            "status": "PENDING",
            "kontrolor_person_no": None,
            "overeno_v": None,
            "disk_file_verified": True,
            "disk_sha256": disk_sha256,
            "disk_size_bytes": len(disk_bytes),
            "poznamka": "",
        }
        if photo_ref:
            candidate_job["label_photo_ref"] = str(photo_ref).strip()

        # PERSIST-FIRST: selhání registru nesmí změnit lokální stav (fail-closed)
        self._sync_label_to_store(unit, candidate_job)
        job.clear()
        job.update(candidate_job)

        if vystupni_kontrola_ok is True:
            assert kontrolor_person_no is not None
            return self.record_label_output_qc(
                unit_id=unit_id,
                label_type=label_type,
                kontrolor_person_no=kontrolor_person_no,
                vystupni_kontrola_ok=True,
                poznamka=vystupni_kontrola_poznamka,
                photo_ref=photo_ref,
            )
        return job

    def record_label_output_qc(
        self,
        *,
        unit_id: str,
        label_type: str,
        kontrolor_person_no: int,
        vystupni_kontrola_ok: bool,
        poznamka: str = "",
        photo_ref: str = "",
        naprava_poznamka: str = "",
    ) -> dict[str, Any]:
        """Zaeviduje výslovnou výstupní kontrolu fyzicky vytištěného kusu (vč. perzistence zamítnutí QC_FAILED a qc_history)."""
        unit = self.units.get(unit_id)
        if unit is None:
            raise TerminalProblem(404, f"Rozváděč '{unit_id}' nenalezen.", error_code="ROZVADEC_NENALEZEN")
        kontrolor = self._assert_person_competent(kontrolor_person_no)
        job = unit.label_jobs.get(label_type)
        if job is None:
            raise TerminalProblem(400, f"Neznámý typ štítku '{label_type}'.", error_code="NEPLATNY_STITEK")
        cur_status = job.get("status")
        if cur_status not in {"AWAITING_QC", "QC_FAILED"}:
            raise TerminalProblem(
                409,
                "Výstupní kontrolu lze zapsat pouze pro vytištěný štítek ve stavu AWAITING_QC nebo QC_FAILED.",
                error_code="NEPLATNY_STAV",
            )

        disk_bytes, disk_sha256 = self._verify_label_disk_file(job)
        if not self._has_valid_label_prerequisites(unit):
            job["status"] = "BLOCKED"
            self._assert_valid_label_prerequisites(unit)

        if not isinstance(vystupni_kontrola_ok, bool):
            raise TerminalProblem(
                422,
                "Výstupní kontrola kusu vyžaduje výslovnou hodnotu bool (vystupni_kontrola_ok).",
                error_code="CHYBI_VYSTUPNI_KONTROLA",
            )

        now_ts = _now_iso()
        clean_note = str(poznamka or "").strip()
        clean_remediation = str(naprava_poznamka or "").strip()
        prev_history = list(job.get("qc_history") or [])

        if vystupni_kontrola_ok is False:
            if len(clean_note) < 3:
                raise TerminalProblem(
                    422,
                    "Zamítnutí výstupní kontroly (vystupni_kontrola_ok=False) vyžaduje důvod/poznámku (min. 3 znaky).",
                    error_code="CHYBI_DUVOD_ZAMITNUTI_QC",
                )
            candidate_job = deepcopy(job)
            candidate_job["status"] = "QC_FAILED"
            candidate_job["vystupni_kontrola_ok"] = False
            qc_entry = {
                "kontrolor_person_no": kontrolor,
                "ts": now_ts,
                "passed": False,
                "note": clean_note,
            }
            candidate_job["qc_history"] = prev_history + [qc_entry]
            candidate_job["vystupni_kontrola"] = {
                "ok": False,
                "status": "FAILED",
                "kontrolor_person_no": kontrolor,
                "overeno_v": now_ts,
                "disk_file_verified": True,
                "disk_sha256": disk_sha256,
                "disk_size_bytes": len(disk_bytes),
                "poznamka": clean_note,
            }
            if photo_ref:
                candidate_job["label_photo_ref"] = str(photo_ref).strip()
            # PERSIST-FIRST: zapíšeme QC_FAILED trvale do registru (nikdy PLATNY), zachováme stopu kontrolora i poznámky!
            self._sync_labels_to_store_atomic(unit, [candidate_job])
            job.clear()
            job.update(candidate_job)
            return job

        if cur_status == "QC_FAILED" and len(clean_remediation) < 5:
            raise TerminalProblem(
                409,
                "Štítek byl při výstupní kontrole zamítnut (QC_FAILED) — prosté schválení bez doložené nápravy (naprava_poznamka) nebo nového řízeného tisku je zakázáno.",
                error_code="STITEK_ZAMITNUT_QC",
            )

        candidate_job = deepcopy(job)
        candidate_job["status"] = "PRINTED"
        candidate_job["vystupni_kontrola_ok"] = True
        qc_pass_entry: dict[str, Any] = {
            "kontrolor_person_no": kontrolor,
            "ts": now_ts,
            "passed": True,
            "note": clean_note,
        }
        if clean_remediation:
            qc_pass_entry["naprava_poznamka"] = clean_remediation
        candidate_job["qc_history"] = prev_history + [qc_pass_entry]
        candidate_job["vystupni_kontrola"] = {
            "ok": True,
            "status": "PASSED",
            "kontrolor_person_no": kontrolor,
            "overeno_v": now_ts,
            "disk_file_verified": True,
            "disk_sha256": disk_sha256,
            "disk_size_bytes": len(disk_bytes),
            "poznamka": clean_note,
            "naprava_poznamka": clean_remediation,
        }
        if photo_ref:
            candidate_job["label_photo_ref"] = str(photo_ref).strip()

        replaces_id = str(candidate_job.get("nahrazuje_stitek_id") or "")
        replaced_hist_candidates: list[tuple[dict[str, Any], dict[str, Any]]] = []
        if replaces_id:
            for hist in unit.label_history:
                if hist.get("label_id") == replaces_id and isinstance(hist.get("recall"), dict):
                    hc = deepcopy(hist)
                    hc["recall"]["replaced_by_label_id"] = candidate_job["label_id"]
                    hc["recall"]["status"] = "REPLACED"
                    replaced_hist_candidates.append((hist, hc))

        # PERSIST-FIRST: atomicky zapíšeme PRINTED + vazbu nahrazeného štítku v JEDNÉ SQL transakci;
        # při výpadku DB nebo konfliktu zůstává jak PG, tak lokální stav AWAITING_QC zcela nedotčen!
        jobs_to_sync = [candidate_job] + [hc for _orig_hist, hc in replaced_hist_candidates]
        self._sync_labels_to_store_atomic(unit, jobs_to_sync)

        # Commit lokální paměti až po potvrzeném uložení v registru
        job.clear()
        job.update(candidate_job)
        for orig_hist, hc in replaced_hist_candidates:
            orig_hist["recall"]["replaced_by_label_id"] = hc["recall"]["replaced_by_label_id"]
            orig_hist["recall"]["status"] = hc["recall"]["status"]
        if replaces_id:
            for rev in self.revoked_labels:
                if rev.get("label_id") == replaces_id and isinstance(rev.get("recall"), dict):
                    rev["recall"]["replaced_by_label_id"] = job["label_id"]
                    rev["recall"]["status"] = "REPLACED"

        if label_type == "CE_NAMEPLATE":
            unit.status = "LABELLED"
        return job

    def verify_label_public(
        self,
        *,
        label_id: str,
        version: int | None = None,
        serial_number: str | None = None,
        artwork_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Veřejné ověření konkrétní verze štítku bez case_id a bez interního důvodu stažení."""
        wanted_id = str(label_id or "").strip()
        if not wanted_id:
            raise TerminalProblem(400, "Chybí identifikátor štítku (id).", error_code="CHYBI_ID_STITKU")

        matched_unit: SwitchboardUnit | None = None
        matched_job: dict[str, Any] | None = None
        for unit in self.units.values():
            candidates = list(unit.label_jobs.values()) + list(reversed(unit.label_history))
            for cand in candidates:
                if str(cand.get("label_id") or "") != wanted_id:
                    continue
                if version is not None and int(cand.get("version") or 0) != int(version):
                    continue
                matched_unit = unit
                matched_job = cand
                break
            if matched_job is not None:
                break

        if matched_job is None or matched_unit is None:
            if self.label_store is not None:
                st, data = verify_label_from_store(
                    self.label_store,
                    label_id=wanted_id,
                    version=version,
                    serial_number=serial_number,
                    artwork_sha256=artwork_sha256,
                )
                if st == 200:
                    return data
                raise TerminalProblem(st, str(data.get("verejna_zprava") or "Štítek nebyl nalezen."), error_code=str(data.get("error_code") or "STITEK_NENALEZEN"))
            raise TerminalProblem(404, f"Štítek '{wanted_id}' nebyl nalezen.", error_code="STITEK_NENALEZEN")

        if serial_number is not None and str(serial_number) != matched_unit.serial_number:
            raise TerminalProblem(
                409,
                "Sériové číslo v ověřovacím odkazu nesouhlasí se štítkem.",
                error_code="STITEK_SN_NESOUHLASI",
            )
        if artwork_sha256 is not None and str(artwork_sha256).strip().lower() != str(matched_job.get("artwork_sha256") or "").lower():
            raise TerminalProblem(
                409,
                "Otisk grafiky SHA-256 nesouhlasí s vydanou verzí štítku.",
                error_code="NESOULAD_OTISKU_GRAFIKY",
            )

        recall = matched_job.get("recall") if isinstance(matched_job.get("recall"), dict) else {}
        return format_public_label_response(
            {
                "label_id": matched_job["label_id"],
                "label_version": int(matched_job.get("version") or 1),
                "label_type": matched_job.get("label_type", ""),
                "serial_number": matched_unit.serial_number,
                "type_designation": matched_unit.type_designation,
                "manufacturer_name": matched_job.get("manufacturer_name", ""),
                "datum_vyroby": matched_job.get("datum_vyroby", ""),
                "product_standard": matched_job.get("product_standard", ""),
                "template_version": matched_job.get("template_version", ""),
                "artwork_sha256": matched_job.get("artwork_sha256", ""),
                "status": matched_job.get("status", ""),
                "vystupni_kontrola_ok": bool(matched_job.get("vystupni_kontrola_ok", False)),
                "printed_at": matched_job.get("printed_at"),
                "revoked_at": matched_job.get("revoked_at"),
                "replaced_by_label_id": recall.get("replaced_by_label_id"),
                "nahrazuje_stitek_id": matched_job.get("nahrazuje_stitek_id") or None,
                "is_sample": self.is_sample_mode,
            },
            prerequisites_valid=self._has_valid_label_prerequisites(matched_unit),
        )

    def handle_label_verify_request(self, target_url: str) -> tuple[int, dict[str, Any]]:
        """Obsluha veřejné ověřovací cesty `/dilna/stitek/overit?id=...&verze=...&sn=...`."""
        parsed = urlsplit(str(target_url or ""))
        if parsed.path != "/dilna/stitek/overit":
            return 404, {"error": "Neznámá ověřovací cesta.", "error_code": "NEZNAMA_CESTA"}
        params = parse_qs(parsed.query, keep_blank_values=True)
        label_id = (params.get("id") or [""])[0]
        ver_raw = (params.get("verze") or [None])[0]
        sn_raw = (params.get("sn") or [None])[0]
        sha_raw = (params.get("sha256") or [None])[0]
        version: int | None = None
        if ver_raw not in (None, ""):
            try:
                version = int(ver_raw)
            except ValueError:
                return 400, {"error": "Neplatný parametr verze.", "error_code": "NEPLATNA_VERZE"}
        try:
            data = self.verify_label_public(
                label_id=label_id,
                version=version,
                serial_number=sn_raw,
                artwork_sha256=sha_raw,
            )
            return 200, data
        except TerminalProblem as exc:
            return exc.status, exc.to_dict()

    def record_label_recall(
        self,
        *,
        unit_id: str,
        label_type: str,
        person_no: int,
        disposal_note: str,
        photo_ref: str = "",
    ) -> dict[str, Any]:
        """Zaeviduje fyzické stažení / zničení zneplatněného štítku (Š2)."""
        unit = self.units.get(unit_id)
        if unit is None:
            raise TerminalProblem(404, f"Rozváděč '{unit_id}' nenalezen.", error_code="ROZVADEC_NENALEZEN")
        person = self._assert_person_competent(person_no)
        job = unit.label_jobs.get(label_type)
        if job is None:
            raise TerminalProblem(400, f"Neznámý typ štítku '{label_type}'.", error_code="NEPLATNY_STITEK")
        if job.get("status") != "REVOKED" or not isinstance(job.get("recall"), dict):
            raise TerminalProblem(409, "Stažení lze evidovat pouze u zneplatněného štítku (REVOKED).", error_code="NEPLATNY_STAV")
        if len(str(disposal_note or "").strip()) < 5:
            raise TerminalProblem(400, "Zadejte popis stažení/zničení starého štítku.", error_code="CHYBI_DUVOD")

        now_ts = _now_iso()
        job["recall"]["status"] = "REMOVED"
        job["recall"]["removed_at"] = now_ts
        job["recall"]["removed_by_person_no"] = person
        job["recall"]["disposal_note"] = str(disposal_note).strip()
        job["recall"]["photo_ref"] = str(photo_ref or "").strip()

        old_id = job.get("label_id")
        for collection in (unit.label_history, self.revoked_labels):
            for entry in collection:
                if entry.get("label_id") == old_id and isinstance(entry.get("recall"), dict):
                    entry["recall"].update(job["recall"])
        return dict(job["recall"])

    def authorize_controlled_reprint(
        self,
        *,
        unit_id: str,
        label_type: str,
        duvod: str,
        autorizace: str,
        authorized_by_person_no: int,
        nahrazuje_stitek_id: str,
    ) -> dict[str, Any]:
        """Povolí řízený dotisk štítku po zneplatnění s povinným důvodem, autorizací a vazbou na starou verzi (Š2)."""
        unit = self.units.get(unit_id)
        if unit is None:
            raise TerminalProblem(404, f"Rozváděč '{unit_id}' nenalezen.", error_code="ROZVADEC_NENALEZEN")
        if authorized_by_person_no != 1001:
            raise TerminalProblem(403, "Řízený dotisk smí autorizovat pouze 1001.", error_code="VYHRAZENO_1001")
        if len(str(duvod or "").strip()) < 5:
            raise TerminalProblem(400, "Řízený dotisk vyžaduje písemný důvod (duvod).", error_code="CHYBI_DUVOD")
        if not str(autorizace or "").strip():
            raise TerminalProblem(400, "Řízený dotisk vyžaduje referenci schválení (autorizace).", error_code="CHYBI_AUTORIZACE")

        job = unit.label_jobs.get(label_type)
        if job is None:
            raise TerminalProblem(400, f"Neznámý typ štítku '{label_type}'.", error_code="NEPLATNY_STITEK")
        if job.get("status") not in {"REVOKED", "QC_FAILED"}:
            raise TerminalProblem(409, "Řízený dotisk lze založit pouze pro zneplatněný nebo QC zamítnutý štítek (REVOKED / QC_FAILED).", error_code="NEPLATNY_STAV")

        expected_old_id = str(job.get("label_id") or "")
        if not expected_old_id or str(nahrazuje_stitek_id or "").strip() != expected_old_id:
            raise TerminalProblem(
                422,
                f"Dotisk musí mít přesnou vazbu nahrazuje_stitek_id='{expected_old_id}'.",
                error_code="NEPLATNA_VAZBA_NA_STARY_STITEK",
            )
        self._assert_valid_label_prerequisites(unit)

        old_sync_job = deepcopy(job)
        was_qc_failed = old_sync_job.get("status") == "QC_FAILED"
        if was_qc_failed:
            now_rev = _now_iso()
            old_sync_job["status"] = "REVOKED"
            old_sync_job["stav_cz"] = "ZNEPLATNENO"
            old_sync_job["revoked_at"] = now_rev
            old_sync_job["revoked_by_person_no"] = authorized_by_person_no
            old_sync_job["revoke_reason"] = str(duvod).strip()
            old_sync_job["recall"] = {
                "required": True,
                "status": "PENDING_REMOVAL",
                "old_label_id": expected_old_id,
                "old_artwork_sha256": old_sync_job.get("artwork_sha256", ""),
                "reason": str(duvod).strip(),
                "removed_at": None,
                "removed_by_person_no": None,
                "disposal_note": "",
                "photo_ref": "",
                "replaced_by_label_id": None,
            }

        if self.label_store is not None:
            stored_old = self.label_store.get_label(expected_old_id, version=int(job.get("version") or 1))
            if was_qc_failed:
                if stored_old is None or stored_old.get("status") not in {"QC_FAILED", "REVOKED"}:
                    raise TerminalProblem(
                        409,
                        f"Řízený dotisk po zamítnutí QC vyžaduje potvrzený záznam '{expected_old_id}' v registru.",
                        error_code="STARY_STITEK_NENI_ZNEPLATNEN_V_REGISTRU",
                    )
            else:
                if stored_old is None or stored_old.get("status") != "REVOKED":
                    raise TerminalProblem(
                        409,
                        f"Řízený dotisk vyžaduje potvrzené zneplatnění starého štítku '{expected_old_id}' v registru.",
                        error_code="STARY_STITEK_NENI_ZNEPLATNEN_V_REGISTRU",
                    )
            # Fail-closed potvrzení zápisové dostupnosti (a příp. REVOKED starého QC_FAILED štítku) v atomické transakci
            self._sync_labels_to_store_atomic(unit, [old_sync_job])

        if was_qc_failed:
            unit.label_history.append(deepcopy(old_sync_job))
            self.revoked_labels.append(deepcopy(old_sync_job))

        next_version = int(job.get("version") or 1) + 1
        unit.label_jobs[label_type] = {
            "label_type": label_type,
            "status": "READY",
            "version": next_version,
            "reprint_authorized": True,
            "duvod": str(duvod).strip(),
            "autorizace": str(autorizace).strip(),
            "authorized_by_person_no": authorized_by_person_no,
            "authorized_at": _now_iso(),
            "nahrazuje_stitek_id": expected_old_id,
        }
        return unit.label_jobs[label_type]


class RentalService:
    """Půjčovna měřidel a elektrocentrál (`pujcovna-meridel` / Blok 16)."""

    def __init__(self, min_photos: int = 4) -> None:
        self.min_photos = min_photos
        self.assets: dict[str, dict[str, Any]] = {}
        self.renters: dict[str, dict[str, Any]] = {}
        self.price_lists: dict[str, dict[str, Any]] = {}
        self.bookings: list[dict[str, Any]] = []
        self.reservations: dict[str, dict[str, Any]] = {}
        self.protocols: dict[str, dict[str, Any]] = {}
        self.decisions_queue: list[dict[str, Any]] = []
        self.audit_log: list[dict[str, Any]] = []

    def register_asset(self, asset: dict[str, Any]) -> None:
        code = str(asset.get("evidencni_cislo") or asset.get("asset_code") or "").strip().upper()
        if not INSTRUMENT_CODE_RE.fullmatch(code):
            raise TerminalProblem(400, f"Neplatný kód zdroje '{code}'.", error_code="NEPLATNY_ZDROJ")
        cat = str(asset.get("category") or "NETWORK_ANALYZER").strip().upper()
        if cat not in RENTAL_CATEGORIES:
            raise TerminalProblem(400, f"Neplatná kategorie zdroje '{cat}'.", error_code="NEPLATNA_KATEGORIE")
        item = dict(asset)
        item["asset_code"] = code
        item["evidencni_cislo"] = code
        item["category"] = cat
        item.setdefault("status", "IN_STOCK")
        item.setdefault("rentable", True)
        item.setdefault("accessories", [])
        self.assets[code] = item

    def register_renter(self, renter: dict[str, Any]) -> None:
        rid = str(renter["renter_id"]).strip()
        self.renters[rid] = dict(renter)

    def register_price_list(self, price_list: dict[str, Any]) -> None:
        pid = str(price_list["price_list_id"]).strip()
        self.price_lists[pid] = dict(price_list)

    def _enqueue_decision(self, proposal_type: str, case_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        dec_id = f"DEC-PUJ-{len(self.decisions_queue) + 1:05d}"
        entry = {
            "decision_id": dec_id,
            "status": "pending",
            "mutation_confirm_required": True,
            "approver_person_no": 1001,
            "proposal_type": proposal_type,
            "case_id": case_id,
            "payload": payload,
            "created_at": _now_iso(),
        }
        self.decisions_queue.append(entry)
        return entry

    def _has_overlap(self, asset_code: str, p_from: datetime, p_to: datetime, *, ignore_booking_id: str | None = None) -> list[dict[str, Any]]:
        conflicts: list[dict[str, Any]] = []
        for b in self.bookings:
            if b["asset_code"] != asset_code or b["status"] not in {"HELD", "CONFIRMED"}:
                continue
            if ignore_booking_id and b["booking_id"] == ignore_booking_id:
                continue
            b_from = _parse_dt(b["period_from"], "period_from")
            b_to = _parse_dt(b["period_to"], "period_to")
            # Polootevřený interval [p_from, p_to) — hrana na sebe navazuje bez kolize.
            if p_from < b_to and b_from < p_to:
                conflicts.append(b)
        return conflicts

    def _assert_asset_not_overdue_or_lost(self, asset_code: str, ref_dt: datetime) -> None:
        for res in self.reservations.values():
            if res["asset_code"] != asset_code:
                continue
            if res["status"] in {"OVERDUE", "NOT_RETURNED"}:
                raise TerminalProblem(
                    422,
                    f"Zdroj '{asset_code}' je v prodlení nebo ztracen (výpůjčka {res['reservation_id']}).",
                    error_code="ZDROJ_V_PRODLENI",
                )
            if res["status"] == "HANDED_OVER" and _parse_dt(res["period_to"], "period_to") < ref_dt:
                raise TerminalProblem(
                    422,
                    f"Zdroj '{asset_code}' nebyl vrácen po termínu výpůjčky {res['reservation_id']}.",
                    error_code="ZDROJ_V_PRODLENI",
                )

    def register_internal_booking(
        self,
        *,
        asset_code: str,
        case_id: str,
        period_from: datetime | str,
        period_to: datetime | str,
        kind: str = "INTERNAL_REVISION",
        approved_by_3405: bool = True,
    ) -> dict[str, Any]:
        """Zapíše interní revizní výjezd; vytlačí nepotvrzenou žádost, potvrzenou posílá do Decisions."""
        code = asset_code.strip().upper()
        if code not in self.assets:
            raise TerminalProblem(404, f"Zdroj '{code}' nenalezen.", error_code="ZDROJ_NENALEZEN")
        case_norm = _validate_case_id(case_id)
        p_from = _parse_dt(period_from, "period_from")
        p_to = _parse_dt(period_to, "period_to")
        if p_to <= p_from:
            raise TerminalProblem(400, "Konec rezervace musí být po začátku.", error_code="NEPLATNY_ROZSAH_DAT")
        if kind == "INTERNAL_REVISION" and not approved_by_3405:
            raise TerminalProblem(422, "Interní revizní výjezd musí schválit 3405.", error_code="CHYBI_SCHVALENI_3405")

        conflicts = self._has_overlap(code, p_from, p_to)
        preempted: list[str] = []
        for conflict in conflicts:
            if conflict["booking_kind"] != "RENTAL":
                raise TerminalProblem(409, "Termín je již obsazen jinou interní/servisní rezervací.", error_code="KOLIZE_KALENDARE")
            res = self.reservations[conflict["rental_reservation_id"]]
            if res["status"] == "REQUESTED" and kind == "INTERNAL_REVISION":
                conflict["status"] = "RELEASED"
                conflict["released_reason"] = f"Vytlačeno interním revizním výjezdem {case_norm}"
                res["status"] = "PREEMPTED"
                res["status_reason"] = conflict["released_reason"]
                preempted.append(res["reservation_id"])
            else:
                dec = self._enqueue_decision(
                    "INTERNAL_REVISION_RENTAL_CONFLICT",
                    case_norm,
                    {"asset_code": code, "conflicting_reservation_id": res["reservation_id"]},
                )
                raise TerminalProblem(
                    409,
                    f"Termín koliduje s potvrzenou výpůjčkou '{res['reservation_id']}'; předáno do Decisions ({dec['decision_id']}).",
                    error_code="STRET_S_POTVRZENOU_VYPUJCKOU",
                    details={"decision_id": dec["decision_id"]},
                )

        booking = {
            "booking_id": f"BKG-{len(self.bookings) + 1:05d}",
            "asset_code": code,
            "booking_kind": kind,
            "case_id": case_norm,
            "period_from": p_from.isoformat(),
            "period_to": p_to.isoformat(),
            "rental_reservation_id": None,
            "status": "CONFIRMED",
        }
        self.bookings.append(booking)
        return {"booking": booking, "preempted_reservations": preempted}

    def request_rental(
        self,
        *,
        case_id: str,
        asset_code: str,
        renter_id: str,
        period_from: datetime | str,
        period_to: datetime | str,
        today: date | None = None,
    ) -> dict[str, Any]:
        """Založí půjčovní rezervaci (atomicky s HELD zápisem do `resource_booking`)."""
        case_norm = _validate_case_id(case_id)
        code = asset_code.strip().upper()
        asset = self.assets.get(code)
        if asset is None:
            raise TerminalProblem(404, f"Zdroj '{code}' nenalezen.", error_code="ZDROJ_NENALEZEN")
        if not asset.get("rentable", False) or asset["status"] in {"BLOCKED", "RETIRED"}:
            raise TerminalProblem(422, f"Zdroj '{code}' není uvolněn k pronájmu.", error_code="ZDROJ_NEPUJCOVATELNY")

        renter = self.renters.get(renter_id)
        if renter is None or renter.get("status") != "APPROVED":
            raise TerminalProblem(
                422,
                f"Nájemce '{renter_id}' není schválen osobou 1001 v Decisions.",
                error_code="NAJEMCE_NESCHVALEN",
            )

        p_from = _parse_dt(period_from, "period_from")
        p_to = _parse_dt(period_to, "period_to")
        if p_to <= p_from:
            raise TerminalProblem(400, "Konec výpůjčky musí být po začátku.", error_code="NEPLATNY_ROZSAH_DAT")

        self._assert_asset_not_overdue_or_lost(code, p_from)
        check_m08_calibration_lock(asset, start_date=p_from.date(), end_date=p_to.date(), today=today or p_from.date())

        conflicts = self._has_overlap(code, p_from, p_to)
        if conflicts:
            raise TerminalProblem(
                409,
                f"Zdroj '{code}' je v termínu {p_from.isoformat()}–{p_to.isoformat()} již obsazen.",
                error_code="KOLIZE_KALENDARE",
            )

        res_id = f"RES-{len(self.reservations) + 1:05d}"
        booking_id = f"BKG-{len(self.bookings) + 1:05d}"
        reservation = {
            "reservation_id": res_id,
            "case_id": case_norm,
            "asset_code": code,
            "renter_id": renter_id,
            "period_from": p_from.isoformat(),
            "period_to": p_to.isoformat(),
            "booking_id": booking_id,
            "price_list_id": None,
            "daily_rate_czk": None,
            "deposit_amount_czk": None,
            "deposit_currency": "CZK",
            "deposit_status": "NOT_SET",
            "deposit_waiver_decisions_ref": None,
            "confirmed_decisions_ref": None,
            "status": "REQUESTED",
        }
        booking = {
            "booking_id": booking_id,
            "asset_code": code,
            "booking_kind": "RENTAL",
            "case_id": case_norm,
            "period_from": p_from.isoformat(),
            "period_to": p_to.isoformat(),
            "rental_reservation_id": res_id,
            "status": "HELD",
        }
        self.reservations[res_id] = reservation
        self.bookings.append(booking)
        return {"reservation": reservation, "booking": booking}

    def confirm_rental(
        self,
        *,
        reservation_id: str,
        price_list_id: str,
        confirmed_decisions_ref: str,
        confirmed_by_person_no: int,
        deposit_received: bool = True,
        deposit_waiver_decisions_ref: str | None = None,
        today: date | None = None,
    ) -> dict[str, Any]:
        """Atomicky potvrdí výpůjčku a přepne `resource_booking` na `CONFIRMED`."""
        if confirmed_by_person_no != 1001:
            raise TerminalProblem(403, "Potvrdit výpůjčku smí výhradně 1001 v Decisions.", error_code="VYHRAZENO_1001")
        res = self.reservations.get(reservation_id)
        if res is None:
            raise TerminalProblem(404, f"Rezervace '{reservation_id}' nenalezena.", error_code="REZERVACE_NENALEZENA")
        if res["status"] != "REQUESTED":
            raise TerminalProblem(409, f"Rezervace není ve stavu REQUESTED (je {res['status']}).", error_code="NEPLATNY_STAV")

        plist = self.price_lists.get(price_list_id)
        if plist is None or plist.get("status") != "APPROVED":
            raise TerminalProblem(422, f"Ceník '{price_list_id}' není schválen osobou 1001.", error_code="CENIK_NESCHVALEN")

        asset = self.assets[res["asset_code"]]
        line = plist["lines"].get(asset["category"])
        if line is None or line.get("daily_rate_czk") is None or line.get("deposit_amount_czk") is None:
            raise TerminalProblem(422, f"V ceníku '{price_list_id}' chybí sazba pro '{asset['category']}'.", error_code="CHYBI_SAZBA")

        p_from = _parse_dt(res["period_from"], "period_from")
        p_to = _parse_dt(res["period_to"], "period_to")
        self._assert_asset_not_overdue_or_lost(res["asset_code"], p_from)
        check_m08_calibration_lock(asset, start_date=p_from.date(), end_date=p_to.date(), today=today or p_from.date())

        booking = next(b for b in self.bookings if b["booking_id"] == res["booking_id"])
        res["price_list_id"] = price_list_id
        res["daily_rate_czk"] = str(_q_czk(_to_decimal(line["daily_rate_czk"], "daily_rate_czk")))
        res["deposit_amount_czk"] = str(_q_czk(_to_decimal(line["deposit_amount_czk"], "deposit_amount_czk")))
        res["confirmed_decisions_ref"] = confirmed_decisions_ref
        if deposit_waiver_decisions_ref:
            res["deposit_status"] = "WAIVED"
            res["deposit_waiver_decisions_ref"] = deposit_waiver_decisions_ref
        elif deposit_received:
            res["deposit_status"] = "RECEIVED"
        else:
            res["deposit_status"] = "REQUESTED"
        res["status"] = "CONFIRMED"
        booking["status"] = "CONFIRMED"
        return {"reservation": res, "booking": booking}

    def create_and_seal_protocol(
        self,
        *,
        reservation_id: str,
        direction: str,
        polarita_person_no: int,
        renter_signer_ref: str,
        condition: str,
        accessories_check: dict[str, bool],
        photo_keys: list[str],
        safety_briefing_confirmed: bool = True,
        operating_hours: Decimal | int | float | str | None = None,
        fuel_level_percent: int | None = None,
        supersedes_protocol_id: str | None = None,
        condition_note: str = "",
    ) -> dict[str, Any]:
        """Vytvoří, podepíše a serverově zapečetí protokol předání (`HANDOVER`) nebo vrácení (`RETURN`)."""
        res = self.reservations.get(reservation_id)
        if res is None:
            raise TerminalProblem(404, f"Rezervace '{reservation_id}' nenalezena.", error_code="REZERVACE_NENALEZENA")
        person = _validate_person_no(polarita_person_no)
        dir_norm = direction.strip().upper()
        if dir_norm not in {"HANDOVER", "RETURN"}:
            raise TerminalProblem(400, f"Neplatný směr protokolu '{direction}'.", error_code="NEPLATNY_SMER")

        orig: dict[str, Any] | None = None
        if supersedes_protocol_id:
            orig = self.protocols.get(supersedes_protocol_id)
            if orig is None or orig["reservation_id"] != reservation_id or orig["direction"] != dir_norm:
                raise TerminalProblem(
                    422,
                    "Náhradní protokol musí patřit ke stejné výpůjčce a mít stejný směr jako původní.",
                    error_code="NEPLATNA_NAHRADA_PROTOKOLU",
                )

        clean_photos = [str(k).strip() for k in photo_keys if str(k).strip()]
        if len(clean_photos) < self.min_photos:
            raise TerminalProblem(
                422,
                f"Protokol vyžaduje minimálně {self.min_photos} fotografií (nahráno {len(clean_photos)}).",
                error_code="MALO_FOTOGRAFII",
            )
        if not accessories_check or not all(isinstance(v, bool) for v in accessories_check.values()):
            raise TerminalProblem(422, "Příslušenství musí být odškrtnuto.", error_code="NEZKONTROLOVANE_PRISLUSENSTVI")
        if dir_norm == "HANDOVER" and not safety_briefing_confirmed:
            raise TerminalProblem(422, "Předání vyžaduje potvrzení bezpečnostního poučení.", error_code="CHYBI_POUCENI")

        asset = self.assets[res["asset_code"]]
        op_hours_str = str(_to_decimal(operating_hours, "operating_hours")) if operating_hours is not None else None
        if asset["category"] == "GENERATOR" and (op_hours_str is None or fuel_level_percent is None):
            raise TerminalProblem(
                422,
                "Elektrocentrála vyžaduje zápis motohodin a stavu paliva (%).",
                error_code="CHYBI_MOTOHODINY",
            )

        if orig is not None:
            orig["status"] = "SUPERSEDED"

        proto_id = f"PROT-{len(self.protocols) + 1:05d}"
        body = {
            "protocol_id": proto_id,
            "reservation_id": reservation_id,
            "case_id": res["case_id"],
            "direction": dir_norm,
            "asset_code": res["asset_code"],
            "polarita_person_no": person,
            "renter_signer_ref": renter_signer_ref,
            "condition": condition,
            "condition_note": condition_note,
            "accessories_check": accessories_check,
            "photo_keys": clean_photos,
            "compliance_valid_until": asset["kalibrace_platna_do"],
            "compliance_document_ref": asset.get("kalibrace_cislo"),
            "operating_hours": op_hours_str,
            "fuel_level_percent": fuel_level_percent,
            "safety_briefing_confirmed": safety_briefing_confirmed,
            "performed_at": _now_iso(),
        }
        pdf_sha256 = _sha256_canonical(body)
        record = {
            **body,
            "status": "SEALED",
            "pdf_sha256": pdf_sha256,
            "seal_ref": f"pyHanko-TSA:{pdf_sha256[:16]}",
            "supersedes_protocol_id": supersedes_protocol_id,
        }
        self.protocols[proto_id] = record
        return record

    def hand_over_rental(self, *, reservation_id: str, today: date | None = None) -> dict[str, Any]:
        """Atomická operace `hand_over_rental`: výpůjčka `CONFIRMED -> HANDED_OVER` + zdroj `IN_STOCK -> OUT_RENTAL`."""
        res = self.reservations.get(reservation_id)
        if res is None:
            raise TerminalProblem(404, f"Rezervace '{reservation_id}' nenalezena.", error_code="REZERVACE_NENALEZENA")
        asset = self.assets[res["asset_code"]]

        res_snap = deepcopy(res)
        asset_snap = deepcopy(asset)
        try:
            if res["status"] != "CONFIRMED" or asset["status"] != "IN_STOCK":
                raise TerminalProblem(409, "Výpůjčka musí být CONFIRMED a zdroj IN_STOCK.", error_code="NEPLATNY_STAV")
            if res["deposit_status"] not in {"RECEIVED", "WAIVED"}:
                raise TerminalProblem(422, "Bez přijaté nebo prominuté kauce nelze zdroj vydat.", error_code="CHYBI_KAUCE")
            has_handover = any(
                p["reservation_id"] == reservation_id and p["direction"] == "HANDOVER" and p["status"] == "SEALED"
                for p in self.protocols.values()
            )
            if not has_handover:
                raise TerminalProblem(422, "Chybí zapečetěný předávací protokol (Část A).", error_code="CHYBI_PROTOKOL_PREDANI")

            p_from = _parse_dt(res["period_from"], "period_from")
            p_to = _parse_dt(res["period_to"], "period_to")
            check_m08_calibration_lock(asset, start_date=p_from.date(), end_date=p_to.date(), today=today or p_from.date())

            res["status"] = "HANDED_OVER"
            asset["status"] = "OUT_RENTAL"
            return {"reservation": res, "asset": asset}
        except Exception:
            self.reservations[reservation_id] = res_snap
            self.assets[res["asset_code"]] = asset_snap
            raise

    def take_back_rental(self, *, reservation_id: str) -> dict[str, Any]:
        """Atomická operace `take_back_rental`: výpůjčka `HANDED_OVER/OVERDUE -> RETURNED` + zdroj `OUT_RENTAL -> RETURN_INSPECTION`."""
        res = self.reservations.get(reservation_id)
        if res is None:
            raise TerminalProblem(404, f"Rezervace '{reservation_id}' nenalezena.", error_code="REZERVACE_NENALEZENA")
        asset = self.assets[res["asset_code"]]
        if res["status"] not in {"HANDED_OVER", "OVERDUE"} or asset["status"] != "OUT_RENTAL":
            raise TerminalProblem(409, "Zdroj není vydán nájemci.", error_code="NEPLATNY_STAV")
        has_return = any(
            p["reservation_id"] == reservation_id and p["direction"] == "RETURN" and p["status"] == "SEALED"
            for p in self.protocols.values()
        )
        if not has_return:
            raise TerminalProblem(422, "Chybí zapečetěný vratný protokol (Část B).", error_code="CHYBI_PROTOKOL_VRACENI")

        res["status"] = "RETURNED"
        asset["status"] = "RETURN_INSPECTION"
        return {"reservation": res, "asset": asset}

    def close_rental(self, *, reservation_id: str) -> dict[str, Any]:
        """Atomicky uzavře výpůjčku (`RETURNED -> CLOSED`), uvolní kalendář a předá DRAFT faktury."""
        res = self.reservations.get(reservation_id)
        if res is None:
            raise TerminalProblem(404, f"Rezervace '{reservation_id}' nenalezena.", error_code="REZERVACE_NENALEZENA")
        if res["status"] != "RETURNED":
            raise TerminalProblem(409, "Výpůjčku lze uzavřít až po vrácení (RETURNED).", error_code="NEPLATNY_STAV")

        p_from = _parse_dt(res["period_from"], "period_from")
        p_to = _parse_dt(res["period_to"], "period_to")
        days = max(1, (p_to.date() - p_from.date()).days or 1)
        daily_rate = _to_decimal(res["daily_rate_czk"], "daily_rate_czk")
        net_amount = _q_czk(Decimal(days) * daily_rate)

        if res["deposit_status"] == "RECEIVED":
            res["deposit_status"] = "SETTLED"
        booking = next(b for b in self.bookings if b["booking_id"] == res["booking_id"])
        booking["status"] = "RELEASED"
        booking["released_reason"] = "Výpůjčka řádně uzavřena"
        res["status"] = "CLOSED"

        invoice_decision = self._enqueue_decision(
            "RENTAL_INVOICE_DRAFT",
            res["case_id"],
            {
                "reservation_id": reservation_id,
                "days": days,
                "daily_rate_czk": str(daily_rate),
                "net_amount_czk": str(net_amount),
                "currency": "CZK",
                "target": "finance-uol-marze-engine",
            },
        )
        return {"reservation": res, "booking": booking, "invoice_draft_decision": invoice_decision}


def render_terminal_html(
    workshop: WorkshopTerminalService,
    rental: RentalService,
    *,
    station_code: str = "KIOSK-101-01",
) -> str:
    """Vygeneruje dotykové kiosk HTML rozhraní (`S4` / `Blok 16`) pro dílenský tablet."""
    unit_cards: list[str] = []
    for unit in workshop.units.values():
        ce_status = unit.label_jobs["CE_NAMEPLATE"]["status"]
        phe_status = unit.label_jobs["PHE_BASIS"]["status"]
        unit_cards.append(
            f'<div class="card">'
            f'<div class="row"><strong>{escape(unit.serial_number)} · {escape(unit.type_designation)}</strong>'
            f'<span class="badge">{escape(unit.status)}</span></div>'
            f'<div class="muted">Spis {escape(unit.case_id)} · Štítek CE: {escape(ce_status)} · PHE: {escape(phe_status)}</div>'
            f"</div>"
        )

    checklist_rows: list[str] = []
    for pt in VERIFICATION_POINTS:
        req_badge = '<span class="badge warn">Měřidlo povinné</span>' if pt["instrument_required"] else "Vizuálně / zkouška"
        checklist_rows.append(
            f"<tr><td>{pt['no']}</td><td><code>{escape(pt['code'])}</code></td>"
            f"<td>{escape(pt['title'])}</td><td>{req_badge}</td></tr>"
        )

    asset_rows: list[str] = []
    for asset in rental.assets.values():
        asset_rows.append(
            f"<tr><td><code>{escape(asset['asset_code'])}</code></td>"
            f"<td>{escape(str(asset.get('nazev') or ''))}</td>"
            f"<td>{escape(asset['category'])}</td>"
            f"<td>{escape(str(asset.get('kalibrace_platna_do') or ''))}</td>"
            f"<td><span class=\"badge\">{escape(asset['status'])}</span></td></tr>"
        )

    return "\n".join(
        [
            "<!DOCTYPE html>",
            '<html lang="cs">',
            "<head>",
            '<meta charset="utf-8">',
            '<meta name="viewport" content="width=device-width, initial-scale=1">',
            f"<title>Dílenský terminál S4 ({escape(station_code)}) · Polarita</title>",
            "<style>",
            "body{font-family:system-ui,-apple-system,sans-serif;margin:0;padding:18px;background:#0b1120;color:#f1f5f9;}",
            ".grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:16px;}",
            ".card{background:#1e293b;border:1px solid #334155;border-radius:14px;padding:16px;margin-bottom:14px;}",
            ".row{display:flex;justify-content:space-between;align-items:center;gap:8px;}",
            ".badge{background:#0284c7;color:#fff;padding:4px 10px;border-radius:999px;font-size:12px;font-weight:700;}",
            ".badge.warn{background:#d97706;} .muted{color:#94a3b8;font-size:13px;margin-top:4px;}",
            ".touch-actions{display:flex;gap:10px;flex-wrap:wrap;margin-top:10px;}",
            "button{min-height:48px;padding:12px 18px;border-radius:10px;border:none;font-size:16px;font-weight:700;cursor:pointer;}",
            ".btn-start{background:#16a34a;color:#fff;} .btn-pause{background:#d97706;color:#fff;} .btn-stop{background:#dc2626;color:#fff;}",
            "table{width:100%;border-collapse:collapse;font-size:14px;} th,td{padding:8px;border-bottom:1px solid #334155;text-align:left;}",
            "</style>",
            "</head>",
            "<body>",
            f"<h1>Dílenský terminál rozváděčů &amp; půjčovna měřidel (S4)</h1>",
            f'<div class="muted">Stanice {escape(station_code)} · Sklad MAIN-101 · {escape(RELEASE_TAG)} · Registr norem 3502</div>',
            '<div class="card"><h2>Dotykové ovládání operace</h2>',
            '<div class="touch-actions">',
            '<button type="button" class="btn-start">START operace</button>',
            '<button type="button" class="btn-pause">PAUZA</button>',
            '<button type="button" class="btn-stop">STOP operace</button>',
            "</div></div>",
            '<div class="grid">',
            f'<div class="card"><h2>Rozváděče ve výrobě</h2>{"".join(unit_cards)}</div>',
            '<div class="card"><h2>Checklist kusového ověření (9 bodů)</h2>',
            "<table><thead><tr><th>#</th><th>Kód</th><th>Bod ověření</th><th>Měřidlo</th></tr></thead>",
            f"<tbody>{''.join(checklist_rows)}</tbody></table></div>",
            "</div>",
            '<div class="card"><h2>Půjčovna měřidel a elektrocentrál (kalibrační zámek M-08)</h2>',
            "<table><thead><tr><th>Kód</th><th>Název</th><th>Kategorie</th><th>Kalibrace do</th><th>Stav</th></tr></thead>",
            f"<tbody>{''.join(asset_rows)}</tbody></table></div>",
            "</body>",
            "</html>",
        ]
    )


def run_demo_dod() -> dict[str, Any]:
    """Spustí DoD scénář M-14 pro dílenský terminál S4 a půjčovnu měřidel."""
    today = _now_prague().date()

    # 1. Dílenský terminál a kusové ověření rozváděče
    workshop = WorkshopTerminalService()
    workshop.set_person_competence(1002, True)

    valid_instrument = {
        "evidencni_cislo": "MER-E2A-001",
        "nazev": "Metrel EurotestXD MI 3155",
        "stav": "aktivni",
        "kalibrace_cislo": "KL-2026-0412",
        "kalibrace_platna_do": (today + timedelta(days=180)).isoformat(),
    }
    expired_instrument = {
        "evidencni_cislo": "MER-E2A-EXP",
        "nazev": "Revizní přístroj s propadlou kalibrací",
        "stav": "aktivni",
        "kalibrace_cislo": "KL-2025-0099",
        "kalibrace_platna_do": (today - timedelta(days=5)).isoformat(),
    }
    workshop.register_instrument(valid_instrument)
    workshop.register_instrument(expired_instrument)

    unit = SwitchboardUnit(
        unit_id="UNIT-2026-001",
        case_id="POL-2026-00101",
        serial_number="RZ-2026-00001",
        type_designation="ROZVADEC-NN-BYTOVY",
        bom_ref="BOM-2026-001",
        design_verification_ref="DES-VER-2026-001-OTEPLENI-OK",
        required_serialized_bom=["BOM-LINE-RCD-01"],
    )
    workshop.register_unit(unit)
    workshop.record_operation_event(
        unit_id=unit.unit_id,
        operation_id="OP-001",
        person_no=1002,
        kind="START",
        idempotency_key="demo-op-start-1",
    )
    workshop.record_operation_event(
        unit_id=unit.unit_id,
        operation_id="OP-001",
        person_no=1002,
        kind="STOP",
        idempotency_key="demo-op-stop-1",
    )
    workshop.scan_component(
        unit_id=unit.unit_id,
        bom_line_ref="BOM-LINE-RCD-01",
        gtin="08594005556664",
        serial_number="SN-RCD-2026-8801",
        person_no=1002,
    )
    ver = workshop.open_verification(unit_id=unit.unit_id, verifier_person_no=1002)
    ver_id = ver["verification_id"]

    # Vyplnění všech 9 bodů včetně PE spojitosti, izolačního odporu a funkční zkoušky jističů/chráničů
    for pt in VERIFICATION_POINTS:
        code = pt["code"]
        if code == "SHOCK_PROTECTION_PE":
            workshop.record_verification_point(
                verification_id=ver_id,
                point_code=code,
                method="MEASUREMENT",
                verdict="VYHOVUJE",
                performed_by_person_no=1002,
                instrument_code="MER-E2A-001",
                measured_value="0.04",
                measured_unit="Ohm",
                test_date=today,
            )
        elif code == "DIELECTRIC_PROPERTIES":
            workshop.record_verification_point(
                verification_id=ver_id,
                point_code=code,
                method="ELECTRICAL_TEST",
                verdict="VYHOVUJE",
                performed_by_person_no=1002,
                instrument_code="MER-E2A-001",
                measured_value="485.0",
                measured_unit="MOhm",
                test_date=today,
            )
        elif code == "WIRING_FUNCTION":
            workshop.record_verification_point(
                verification_id=ver_id,
                point_code=code,
                method="FUNCTION_TEST",
                verdict="VYHOVUJE",
                performed_by_person_no=1002,
                test_date=today,
            )
        else:
            workshop.record_verification_point(
                verification_id=ver_id,
                point_code=code,
                method="VISUAL",
                verdict="VYHOVUJE",
                performed_by_person_no=1002,
                test_date=today,
            )

    closed_ver = workshop.close_verification(
        verification_id=ver_id,
        label_photo_keys=["garage://s4/UNIT-2026-001/stitek-ce.jpg"],
        online_with_server=True,
        test_date=today,
    )

    # 2. Půjčovna měřidel + tvrdý kalibrační zámek M-08
    rental = RentalService(min_photos=4)
    rental.register_asset(
        {
            **valid_instrument,
            "category": "NETWORK_ANALYZER",
            "serial_number": "MI3155-2026-001",
            "home_warehouse": "MAIN-101",
            "accessories": ["Merici vodice", "Krokosvorky", "Kalibracni list"],
        }
    )
    rental.register_asset(
        {
            **expired_instrument,
            "category": "NETWORK_ANALYZER",
            "serial_number": "EXP-2025-099",
            "home_warehouse": "MAIN-101",
            "accessories": ["Merici vodice"],
        }
    )
    rental.register_renter({"renter_id": "RENTER-SUB-01", "renter_type": "CERTIFIED_PARTNER_SUB", "status": "APPROVED"})
    rental.register_price_list(
        {
            "price_list_id": "CENIK-2026-01",
            "status": "APPROVED",
            "lines": {"NETWORK_ANALYZER": {"daily_rate_czk": "950.00", "deposit_amount_czk": "10000.00"}},
        }
    )

    p_from = datetime.combine(today + timedelta(days=1), datetime.min.time(), tzinfo=PRAGUE_TZ).replace(hour=8)
    p_to = p_from + timedelta(days=2)

    req_valid = rental.request_rental(
        case_id="POL-2026-00102",
        asset_code="MER-E2A-001",
        renter_id="RENTER-SUB-01",
        period_from=p_from,
        period_to=p_to,
        today=today,
    )
    res_id = req_valid["reservation"]["reservation_id"]
    rental.confirm_rental(
        reservation_id=res_id,
        price_list_id="CENIK-2026-01",
        confirmed_decisions_ref="DEC-1001-CONF-01",
        confirmed_by_person_no=1001,
        deposit_received=True,
        today=today,
    )
    proto_handover = rental.create_and_seal_protocol(
        reservation_id=res_id,
        direction="HANDOVER",
        polarita_person_no=1002,
        renter_signer_ref="CONTACT-SUB-01",
        condition="OK",
        accessories_check={"Merici vodice": True, "Krokosvorky": True, "Kalibracni list": True},
        photo_keys=["g://1.jpg", "g://2.jpg", "g://3.jpg", "g://4.jpg"],
        safety_briefing_confirmed=True,
    )
    handover_res = rental.hand_over_rental(reservation_id=res_id, today=today)

    # Pokus o zápůjčku propadlého měřidla -> tvrdé zamítnutí HTTP 422 KALIBRACE_PROPADLA
    expired_rejected = False
    expired_error: dict[str, Any] = {}
    try:
        rental.request_rental(
            case_id="POL-2026-00103",
            asset_code="MER-E2A-EXP",
            renter_id="RENTER-SUB-01",
            period_from=p_from,
            period_to=p_to,
            today=today,
        )
    except TerminalProblem as err:
        expired_rejected = err.status == 422 and err.error_code == "KALIBRACE_PROPADLA"
        expired_error = err.to_dict()

    html_preview = render_terminal_html(workshop, rental)
    return {
        "status": "ok",
        "module": "polarita_dilensky_terminal",
        "release": RELEASE_TAG,
        "routine_verification": {
            "verification_id": closed_ver["verification_id"],
            "unit_id": unit.unit_id,
            "serial_number": unit.serial_number,
            "overall_verdict": closed_ver["overall_verdict"],
            "protocol_sha256": closed_ver["protocol_sha256"],
            "declaration_status": closed_ver["declaration"]["status"],
            "points_checked": len(closed_ver["protocol"]["points"]),
        },
        "rental_valid_instrument": {
            "asset_code": "MER-E2A-001",
            "reservation_id": res_id,
            "reservation_status": handover_res["reservation"]["status"],
            "asset_status": handover_res["asset"]["status"],
            "handover_protocol_sha256": proto_handover["pdf_sha256"],
            "handover_seal_ref": proto_handover["seal_ref"],
        },
        "rental_expired_calibration_guard": {
            "asset_code": "MER-E2A-EXP",
            "rejected": expired_rejected,
            "response": expired_error,
        },
        "html_rendered_bytes": len(html_preview.encode("utf-8")),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Dílenský terminál rozváděčů a půjčovna měřidel/elektrocentrál (S4 / M-14)."
    )
    parser.add_argument("--demo-dod", action="store_true", help="Spustí DoD scénář S4 + M-08 kalibrační zámek.")
    parser.add_argument("--json", action="store_true", help="Vypíše výstup ve formátu JSON.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.demo_dod:
        raise SystemExit("Zadejte --demo-dod (např. --demo-dod --json).")
    result = run_demo_dod()
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        rv = result["routine_verification"]
        rent = result["rental_valid_instrument"]
        print(
            f"S4 terminál: {rv['serial_number']}={rv['overall_verdict']} (sha256={rv['protocol_sha256'][:12]}) | "
            f"půjčovna {rent['asset_code']}={rent['reservation_status']} | "
            f"expirace_blok={result['rental_expired_calibration_guard']['rejected']}"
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
