#!/usr/bin/env python3
"""Dílenský terminál rozváděčů a půjčovna měřidel/elektrocentrál (S4 / Blok 16, krok M-14).

Čistý Python 3.10+ (pouze standardní knihovna), bez externích závislostí.
Implementuje specifikaci `balicky/S4-dilensky-terminal-a-pujcovna/README.md` (`Polarita-5.3`):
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
from pathlib import Path
import re
import sys
from typing import Any
from zoneinfo import ZoneInfo

PRAGUE_TZ = ZoneInfo("Europe/Prague")
RELEASE_TAG = "Polarita-5.3"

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


def _render_label_artwork_svg(
    *,
    label_id: str,
    unit: SwitchboardUnit,
    label_type: str,
    manufacturer_name: str,
    datum_vyroby: str,
    product_standard: str,
    template_version: str,
    nahrazuje_stitek_id: str = "",
) -> tuple[bytes, str]:
    """Vygeneruje skutečný tiskový soubor štítku (SVG v měřítku 1:1 v mm) a jeho grafický SHA-256."""
    qr_target = f"https://polarita.cz/lhutnik/spisy?spis={unit.case_id}&amp;sn={unit.serial_number}"
    reprint_line = (
        f'<text x="5" y="54" font-family="monospace" font-size="2.6" fill="#334155">'
        f'Dotisk — nahrazuje: {escape(nahrazuje_stitek_id)}</text>'
        if nahrazuje_stitek_id
        else ""
    )
    svg = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<svg xmlns="http://www.w3.org/2000/svg" width="100mm" height="60mm" viewBox="0 0 100 60">\n'
        '  <rect x="1" y="1" width="98" height="58" rx="2" fill="#ffffff" stroke="#0f172a" stroke-width="0.6"/>\n'
        f'  <text x="5" y="9" font-family="sans-serif" font-size="4.2" font-weight="bold" fill="#0f172a">{escape(manufacturer_name)}</text>\n'
        f'  <text x="5" y="15" font-family="sans-serif" font-size="3.2" fill="#0f172a">Typ: {escape(unit.type_designation)} | {escape(label_type)}</text>\n'
        f'  <text x="5" y="21" font-family="monospace" font-size="3.1" fill="#0f172a">S/N: {escape(unit.serial_number)} | Spis: {escape(unit.case_id)}</text>\n'
        f'  <text x="5" y="27" font-family="sans-serif" font-size="2.9" fill="#0f172a">Un: {escape(unit.rated_voltage)} | InA: {escape(unit.rated_current)} | {escape(unit.ip_rating)}</text>\n'
        f'  <text x="5" y="33" font-family="sans-serif" font-size="2.9" fill="#0f172a">Datum výroby: {escape(datum_vyroby)}</text>\n'
        f'  <text x="5" y="39" font-family="sans-serif" font-size="2.8" fill="#0f172a">Výrobková norma: {escape(product_standard)}</text>\n'
        f'  <text x="5" y="45" font-family="monospace" font-size="2.6" fill="#475569">Šablona: {escape(template_version)} | ID: {escape(label_id)}</text>\n'
        f'  <rect x="75" y="12" width="20" height="20" fill="#f8fafc" stroke="#0f172a" stroke-width="0.4"/>\n'
        f'  <text x="85" y="23" text-anchor="middle" font-family="monospace" font-size="2.4" fill="#0f172a">QR</text>\n'
        f'  <metadata data-qr-url="{qr_target}" data-template-version="{escape(template_version)}" data-label-id="{escape(label_id)}"/>\n'
        f'  {reprint_line}\n'
        '</svg>\n'
    ).encode("utf-8")
    return svg, hashlib.sha256(svg).hexdigest()


class WorkshopTerminalService:
    """Dílenský kiosk kompletace, kusového ověření a tisku štítků CE / PHE (`S4`)."""

    def __init__(self, standards_register_ref: str = "registr-csn-3502/2026.1") -> None:
        self.standards_register_ref = standards_register_ref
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
            unit.status = "VERIFIED_FAIL"
            return {
                "verification_id": ver["verification_id"],
                "status": ver["status"],
                "overall_verdict": overall,
                "protocol_sha256": protocol_sha256,
                "protocol": protocol_record,
                "declaration": None,
                "label_jobs": unit.label_jobs,
            }

        unit.status = "VERIFIED_PASS"
        unit.passport_ref = f"PAS-{unit.serial_number}-{ver['verification_id']}"
        dec_id = f"DECL-{len(self.declarations) + 1:05d}"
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
        ver["status"] = "VOIDED"
        ver["void_reason"] = reason.strip()

        for decl in self.declarations.values():
            if decl["verification_id"] == verification_id and decl["status"] != "REVOKED":
                decl["status"] = "REVOKED"
                decl["revoke_reason"] = reason.strip()

        revoked_now: list[dict[str, Any]] = []
        now_ts = _now_iso()
        for job in unit.label_jobs.values():
            prev_status = job.get("status")
            if prev_status == "READY":
                job["status"] = "BLOCKED"
            elif prev_status == "READY_FOR_PRINT":
                job["status"] = "BLOCKED"
                job["cancelled_before_print"] = True
                job["cancel_reason"] = reason.strip()
            elif prev_status == "PRINTED":
                job["status"] = "REVOKED"
                job["stav_cz"] = "ZNEPLATNENO"
                job["revoked_at"] = now_ts
                job["revoked_by_person_no"] = confirmed_by_person_no
                job["revoke_reason"] = reason.strip()
                recall_entry = {
                    "required": True,
                    "status": "PENDING_REMOVAL",
                    "old_label_id": job.get("label_id", ""),
                    "old_artwork_sha256": job.get("artwork_sha256", ""),
                    "reason": reason.strip(),
                    "removed_at": None,
                    "removed_by_person_no": None,
                    "disposal_note": "",
                    "photo_ref": "",
                    "replaced_by_label_id": None,
                }
                job["recall"] = recall_entry
                snapshot = deepcopy(job)
                unit.label_history.append(snapshot)
                self.revoked_labels.append(snapshot)
                revoked_now.append(snapshot)
        unit.revoked_passport_ref = unit.passport_ref
        unit.status = "IN_VERIFICATION"
        return {
            "verification_status": ver["status"],
            "label_jobs": unit.label_jobs,
            "unit_status": unit.status,
            "revoked_labels": revoked_now,
        }

    def _has_valid_label_prerequisites(self, unit: SwitchboardUnit) -> bool:
        has_signed_decl = any(
            d["unit_id"] == unit.unit_id
            and d["status"] == "SIGNED"
            and self.verifications[d["verification_id"]]["status"] == "CLOSED_PASS"
            for d in self.declarations.values()
        )
        passport_valid = bool(unit.passport_ref) and unit.passport_ref != unit.revoked_passport_ref
        return has_signed_decl and passport_valid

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
    ) -> dict[str, Any]:
        """Připraví skutečný tiskový soubor štítku (SVG) a přepne úlohu do `READY_FOR_PRINT` (Š1).

        Bez reálného tiskového souboru a potvrzení fyzického tisku (`confirm_label_printed` /
        `confirm_physical_print=True` s `printer_job_id`) se úloha NESMÍ přepnout do `PRINTED`
        a kus do `LABELLED`.
        """
        unit = self.units.get(unit_id)
        if unit is None:
            raise TerminalProblem(404, f"Rozváděč '{unit_id}' nenalezen.", error_code="ROZVADEC_NENALEZEN")
        person = self._assert_person_competent(person_no)
        job = unit.label_jobs.get(label_type)
        if job is None:
            raise TerminalProblem(400, f"Neznámý typ štítku '{label_type}'.", error_code="NEPLATNY_STITEK")

        if job["status"] != "READY" or not self._has_valid_label_prerequisites(unit):
            raise TerminalProblem(
                422,
                "Tisk štítku CE/PHE je zablokován: chybí platné ověření, pas nebo podepsané prohlášení 1001 (příp. chybí řízený dotisk).",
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

        eff_manufacturer = str(manufacturer_name if manufacturer_name is not None else unit.manufacturer_name).strip()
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
        label_id = f"LBL-{unit.serial_number}-{label_type}-V{version}-{self._label_seq:04d}"
        replaces_id = str(job.get("nahrazuje_stitek_id") or "")

        svg_bytes, artwork_sha256 = _render_label_artwork_svg(
            label_id=label_id,
            unit=unit,
            label_type=label_type,
            manufacturer_name=eff_manufacturer,
            datum_vyroby=eff_date,
            product_standard=eff_standard,
            template_version=eff_template,
            nahrazuje_stitek_id=replaces_id,
        )

        print_file_path = ""
        if output_dir is not None:
            out_path = Path(output_dir)
            out_path.mkdir(parents=True, exist_ok=True)
            target_file = out_path / f"{label_id}.svg"
            target_file.write_bytes(svg_bytes)
            if hashlib.sha256(target_file.read_bytes()).hexdigest() != artwork_sha256:
                raise TerminalProblem(500, "Ověření SHA-256 zapsaného tiskového souboru selhalo.", error_code="CHYBA_TISKOVEHO_SOUBORU")
            print_file_path = str(target_file)

        job["label_id"] = label_id
        job["version"] = version
        job["status"] = "READY_FOR_PRINT"
        job["render_state"] = "RENDERED"
        job["rendered_by_person_no"] = person
        job["rendered_at"] = _now_iso()
        job["station_code"] = station_code
        job["template_version"] = eff_template
        job["datum_vyroby"] = eff_date
        job["product_standard"] = eff_standard
        job["manufacturer_name"] = eff_manufacturer
        job["print_file_name"] = f"{label_id}.svg"
        job["print_file_mime"] = "image/svg+xml"
        job["print_file_size_bytes"] = len(svg_bytes)
        job["print_file_path"] = print_file_path
        job["print_file_svg"] = svg_bytes.decode("utf-8")
        job["artwork_sha256"] = artwork_sha256
        job["payload_hash"] = artwork_sha256

        if confirm_physical_print:
            return self.confirm_label_printed(
                unit_id=unit_id,
                label_type=label_type,
                person_no=person,
                print_file_sha256=artwork_sha256,
                printer_job_id=str(printer_job_id or ""),
                station_code=station_code,
                photo_ref=photo_ref,
            )
        return job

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
    ) -> dict[str, Any]:
        """Potvrdí skutečnou fyzickou výrobu/tisk vygenerovaného štítku a teprve poté nastaví `PRINTED` / `LABELLED`."""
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
        if not str(printer_job_id or "").strip():
            raise TerminalProblem(
                422,
                "Potvrzení fyzického tisku vyžaduje identifikátor tiskové úlohy / stroje (printer_job_id).",
                error_code="CHYBI_POTVRZENI_TISKU",
            )
        if str(print_file_sha256 or "").strip().lower() != str(job["artwork_sha256"]).lower():
            raise TerminalProblem(
                422,
                "SHA-256 otisk tisknutého souboru nesouhlasí s vygenerovanou grafikou štítku.",
                error_code="NESOULAD_OTISKU_GRAFIKY",
            )
        if not self._has_valid_label_prerequisites(unit):
            job["status"] = "BLOCKED"
            raise TerminalProblem(
                422,
                "Podklady k rozváděči byly před dokončením tisku zneplatněny — tisk byl zablokován.",
                error_code="TISK_ZABLOKOVAN",
            )

        job["status"] = "PRINTED"
        job["printed_by_person_no"] = person
        job["printed_at"] = _now_iso()
        job["printer_job_id"] = str(printer_job_id).strip()
        job["station_code"] = station_code
        if photo_ref:
            job["label_photo_ref"] = str(photo_ref).strip()

        replaces_id = str(job.get("nahrazuje_stitek_id") or "")
        if replaces_id:
            for hist in unit.label_history:
                if hist.get("label_id") == replaces_id and isinstance(hist.get("recall"), dict):
                    hist["recall"]["replaced_by_label_id"] = job["label_id"]
                    hist["recall"]["status"] = "REPLACED"
            for rev in self.revoked_labels:
                if rev.get("label_id") == replaces_id and isinstance(rev.get("recall"), dict):
                    rev["recall"]["replaced_by_label_id"] = job["label_id"]
                    rev["recall"]["status"] = "REPLACED"

        if label_type == "CE_NAMEPLATE":
            unit.status = "LABELLED"
        return job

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
        if job.get("status") != "REVOKED":
            raise TerminalProblem(409, "Řízený dotisk lze založit pouze pro zneplatněný štítek (REVOKED).", error_code="NEPLATNY_STAV")

        expected_old_id = str(job.get("label_id") or "")
        if not expected_old_id or str(nahrazuje_stitek_id or "").strip() != expected_old_id:
            raise TerminalProblem(
                422,
                f"Dotisk musí mít přesnou vazbu nahrazuje_stitek_id='{expected_old_id}'.",
                error_code="NEPLATNA_VAZBA_NA_STARY_STITEK",
            )
        if not self._has_valid_label_prerequisites(unit):
            raise TerminalProblem(
                422,
                "Řízený dotisk nelze uvolnit před novým platným kusovým ověřením, pasem a podepsaným prohlášením 1001.",
                error_code="TISK_ZABLOKOVAN",
            )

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
