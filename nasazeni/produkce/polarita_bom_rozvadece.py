#!/usr/bin/env python3
"""Verzované kusovníky rozváděčů (BOM) a vazba na výrobní pas CE (krok M-21).

Čistý Python 3.10+ (pouze standardní knihovna), finanční výpočty v `Decimal`.
Implementuje krok M-21 (`Polarita-3.35`, Vlna 4) pro `cad-urs-engine` napojený
na `Elektro WMS` (`MAIN-101`):
  1. Neměnné verze kusovníku rozváděče (`v1`, `v2`, `v3`, ...) se SHA-256 otiskem
     (`immutable_snapshot_sha256`): změna jediné komponenty (např. jističe)
     NIKDY nepřepíše historickou `v1`, ale založí novou verzi `v2` s přesným
     diffem (`added`, `removed`, `changed`, `delta_cost_czk`), autorem a důvodem.
  2. Kontrola skladové dostupnosti komponent v `MAIN-101` (`check_stock_and_reserve`):
     porovná požadované množství se skladem `MAIN-101`, založí nebo aktualizuje
     skladovou rezervaci na spis `POL-RRRR-NNNNN` (při přechodu `v1 -> v2` uvolní
     starou rezervaci a založí aktualizovanou pro `v2`) a pro chybějící položky
     vytvoří hromadný nákupní požadavek pro `3302` (`Petra Veselá`) se stavem
     `pending` v `Decisions` při překročení limitu.
  3. Výrobní pas rozváděče `CE` (`generate_ce_passport_pdf`): deterministicky
     generuje platný PDF v1.4 dokument (`%PDF-1.4`) s revizním podkladem,
     číslem spisu, výrobním číslem rozváděče, přesnou verzí kusovníku
     (`bom_version`, `bom_sha256`), kompletním rozpisem komponent, kalkulací,
     `passport_sha256` a `DRAFT` prohlášením o shodě k podpisu `1001`.
  4. CLI (`--demo-dod --json`): provede celý DoD scénář nad `RH-2026-021`.
"""

from __future__ import annotations

import argparse
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import json
from pathlib import Path
import re
import sys
import textwrap
from typing import Any, Mapping, Sequence
import unicodedata
from zoneinfo import ZoneInfo

PRAGUE_TZ = ZoneInfo("Europe/Prague")
RELEASE_TAG = "Polarita-3.35"

CENTRAL_WAREHOUSE_CODE = "MAIN-101"
BRANCH_CODE = "CZ-101"
COMPANY_NAME = "Polarita s.r.o."
COMPANY_ICO = "14180324"
COMPANY_DIC = "CZ14180324"
COMPANY_ISDS = "w9bbdva"

PURCHASER_PID = 3302
PURCHASER_SYSID = "nakupci"
PURCHASER_NAME = "Petra Veselá"
EXECUTIVE_PID = 1001
STANDARDS_REGISTER_PID = 3502

CASE_ID_RE = re.compile(r"^POL-[0-9]{4}-[0-9]{5}$")
SERIAL_RE = re.compile(r"^[A-Z0-9][A-Z0-9._-]{2,47}$")
SKU_RE = re.compile(r"^[A-Za-z0-9._/-]{2,64}$")
VERSION_LABEL_RE = re.compile(r"^v([1-9][0-9]*)$")

CZK_QUANT = Decimal("0.01")
QTY_QUANT = Decimal("0.001")
DEFAULT_PURCHASE_DECISIONS_THRESHOLD_CZK = Decimal("500.00")
DEFAULT_ASSEMBLY_LABOR_CZK = Decimal("1800.00")
DEFAULT_ENGINEERING_OVERHEAD_CZK = Decimal("650.00")


class BomProblem(Exception):
    """Doménová chyba verzovaného kusovníku, skladu MAIN-101 nebo pasu CE."""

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


def _now_iso() -> str:
    return datetime.now(PRAGUE_TZ).isoformat(timespec="seconds")


def _to_decimal(value: Decimal | int | float | str, field_name: str) -> Decimal:
    if isinstance(value, bool):
        raise BomProblem(400, f"Pole '{field_name}' nesmí být bool.", error_code="NEPLATNY_VSTUP")
    if isinstance(value, Decimal):
        dec = value
    else:
        try:
            dec = Decimal(str(value).strip().replace(",", "."))
        except (InvalidOperation, ValueError) as exc:
            raise BomProblem(
                400,
                f"Pole '{field_name}' musí být platné desetinné číslo.",
                error_code="NEPLATNY_VSTUP",
            ) from exc
    if not dec.is_finite():
        raise BomProblem(400, f"Pole '{field_name}' není konečné číslo.", error_code="NEPLATNY_VSTUP")
    return dec


def _q_czk(val: Decimal) -> Decimal:
    return val.quantize(CZK_QUANT, rounding=ROUND_HALF_UP)


def _q_qty(val: Decimal) -> Decimal:
    quantized = val.quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
    if quantized == quantized.to_integral_value():
        return quantized.quantize(Decimal("1"))
    return quantized.normalize()


def _fmt_qty(val: Decimal) -> str:
    q = _q_qty(val)
    return format(q, "f")


def _validate_case_id(case_id: str) -> str:
    cleaned = str(case_id or "").strip().upper()
    if not CASE_ID_RE.fullmatch(cleaned):
        raise BomProblem(400, f"Neplatné číslo spisu '{case_id}' (očekáváno POL-RRRR-NNNNN).", error_code="NEPLATNY_SPIS")
    return cleaned


def _validate_serial(serial_number: str) -> str:
    cleaned = str(serial_number or "").strip().upper()
    if not SERIAL_RE.fullmatch(cleaned):
        raise BomProblem(
            400,
            f"Neplatné výrobní číslo rozváděče '{serial_number}'.",
            error_code="NEPLATNE_VYROBNI_CISLO",
        )
    return cleaned


def _validate_sku(sku: str) -> str:
    cleaned = str(sku or "").strip()
    if not SKU_RE.fullmatch(cleaned):
        raise BomProblem(400, f"Neplatný kód komponenty SKU '{sku}'.", error_code="NEPLATNE_SKU")
    return cleaned


def _validate_person_no(person_no: int) -> int:
    if isinstance(person_no, bool) or not isinstance(person_no, int) or not (1001 <= person_no <= 9999):
        raise BomProblem(400, f"Neplatné osobní číslo '{person_no}' (1001–9999).", error_code="NEPLATNA_OSOBA")
    return person_no


def _sha256_canonical(payload: Any) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


@dataclass
class StockLedgerItem:
    """Skladová karta položky v centrálním skladu MAIN-101 (db_eshop)."""

    sku: str
    name: str
    unit: str
    on_hand_qty: Decimal
    reserved_qty: Decimal
    unit_cost_czk: Decimal
    designation: str = ""
    manufacturer: str = ""
    power_loss_w: Decimal = Decimal("0.00")
    min_stock_qty: Decimal = Decimal("0")
    warehouse_code: str = CENTRAL_WAREHOUSE_CODE

    @property
    def available_qty(self) -> Decimal:
        avail = self.on_hand_qty - self.reserved_qty
        return avail if avail > Decimal("0") else Decimal("0")

    def to_dict(self) -> dict[str, Any]:
        return {
            "warehouse_code": self.warehouse_code,
            "sku": self.sku,
            "name": self.name,
            "designation": self.designation or self.sku,
            "manufacturer": self.manufacturer,
            "unit": self.unit,
            "on_hand_qty": _fmt_qty(self.on_hand_qty),
            "reserved_qty": _fmt_qty(self.reserved_qty),
            "available_qty": _fmt_qty(self.available_qty),
            "unit_cost_czk": str(_q_czk(self.unit_cost_czk)),
            "power_loss_w": str(_q_czk(self.power_loss_w)),
            "min_stock_qty": _fmt_qty(self.min_stock_qty),
        }


class Main101Warehouse:
    """Centrální sklad Elektro WMS (`MAIN-101`) s atomickou rezervací na spis."""

    def __init__(self, warehouse_code: str = CENTRAL_WAREHOUSE_CODE) -> None:
        if warehouse_code != CENTRAL_WAREHOUSE_CODE:
            raise BomProblem(
                400,
                f"Nepodporovaný kód skladu '{warehouse_code}'; vyžadován {CENTRAL_WAREHOUSE_CODE}.",
                error_code="NEPLATNY_SKLAD",
            )
        self.warehouse_code = warehouse_code
        self.stock: dict[str, StockLedgerItem] = {}
        self.reservations: dict[str, dict[str, Any]] = {}
        self._res_seq = 0

    def register_item(
        self,
        *,
        sku: str,
        name: str,
        unit: str,
        on_hand_qty: Decimal | int | str,
        unit_cost_czk: Decimal | int | str,
        designation: str = "",
        manufacturer: str = "",
        power_loss_w: Decimal | int | str = "0.00",
        min_stock_qty: Decimal | int | str = "0",
    ) -> dict[str, Any]:
        clean_sku = _validate_sku(sku)
        clean_name = str(name or "").strip()
        if not clean_name:
            raise BomProblem(400, f"Položka '{clean_sku}' musí mít název.", error_code="CHYBI_NAZEV")
        clean_unit = str(unit or "").strip() or "ks"
        qty = _to_decimal(on_hand_qty, "on_hand_qty")
        if qty < 0:
            raise BomProblem(400, f"Skladová zásoba '{clean_sku}' nesmí být záporná.", error_code="ZAPORNY_SKLAD")
        cost = _q_czk(_to_decimal(unit_cost_czk, "unit_cost_czk"))
        if cost < 0:
            raise BomProblem(400, f"Jednotková cena '{clean_sku}' nesmí být záporná.", error_code="ZAPORNA_CENA")
        loss = _q_czk(_to_decimal(power_loss_w, "power_loss_w"))
        if loss < 0:
            raise BomProblem(400, f"Ztrátový výkon '{clean_sku}' nesmí být záporný.", error_code="ZAPORNY_VYKON")
        min_qty = _to_decimal(min_stock_qty, "min_stock_qty")
        if min_qty < 0:
            raise BomProblem(400, "Minimální zásoba nesmí být záporná.", error_code="NEPLATNE_MNOZSTVI")

        existing = self.stock.get(clean_sku)
        reserved = existing.reserved_qty if existing is not None else Decimal("0")
        if qty < reserved:
            raise BomProblem(
                422,
                f"Nelze nastavit zásobu '{clean_sku}' ({qty}) pod již rezervované množství ({reserved}).",
                error_code="KOLIZE_REZERVACE",
            )
        item = StockLedgerItem(
            sku=clean_sku,
            name=clean_name,
            unit=clean_unit,
            on_hand_qty=qty,
            reserved_qty=reserved,
            unit_cost_czk=cost,
            designation=str(designation or "").strip() or clean_sku,
            manufacturer=str(manufacturer or "").strip(),
            power_loss_w=loss,
            min_stock_qty=min_qty,
        )
        self.stock[clean_sku] = item
        return item.to_dict()

    def get_item(self, sku: str) -> dict[str, Any] | None:
        item = self.stock.get(_validate_sku(sku))
        return item.to_dict() if item is not None else None

    def list_stock(self) -> list[dict[str, Any]]:
        return [self.stock[k].to_dict() for k in sorted(self.stock)]

    def release_reservation(self, reservation_id: str, *, superseded_by: str | None = None) -> dict[str, Any]:
        res = self.reservations.get(reservation_id)
        if res is None:
            raise BomProblem(404, f"Rezervace '{reservation_id}' nenalezena.", error_code="REZERVACE_NENALEZENA")
        if res["status"] == "RELEASED":
            return deepcopy(res)

        for line in res["lines"]:
            reserved_qty = _to_decimal(line["reserved_qty"], "reserved_qty")
            if reserved_qty > 0 and line["sku"] in self.stock:
                ledger = self.stock[line["sku"]]
                new_res = ledger.reserved_qty - reserved_qty
                ledger.reserved_qty = new_res if new_res > Decimal("0") else Decimal("0")

        res["status"] = "RELEASED"
        res["released_at"] = _now_iso()
        if superseded_by is not None:
            res["superseded_by_reservation_id"] = superseded_by
        return deepcopy(res)

    def reserve_components(
        self,
        *,
        case_id: str,
        bom_id: str,
        bom_version: str,
        bom_sha256: str,
        switchboard_serial: str,
        items: Sequence[Mapping[str, Any]],
        previous_reservation_id: str | None = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Atomicky uvolní případnou předchozí rezervaci a zarezervuje dostupné kusy v MAIN-101."""
        stock_snapshot = deepcopy(self.stock)
        reservations_snapshot = deepcopy(self.reservations)
        seq_snapshot = self._res_seq

        try:
            self._res_seq += 1
            reservation_id = f"RES-MAIN101-{self._res_seq:05d}"

            released_prev: dict[str, Any] | None = None
            if previous_reservation_id is not None:
                released_prev = self.release_reservation(previous_reservation_id, superseded_by=reservation_id)

            reserved_lines: list[dict[str, Any]] = []
            shortage_items: list[dict[str, Any]] = []
            all_fulfilled = True

            for item in items:
                sku = _validate_sku(str(item["sku"]))
                req_qty = _to_decimal(item["quantity"], "quantity")
                if req_qty <= 0:
                    raise ValueError(f"Množství pro rezervaci '{sku}' musí být kladné (> 0).")
                unit_cost = _q_czk(_to_decimal(item["unit_cost_czk"], "unit_cost_czk"))
                unit = str(item.get("unit") or "ks")
                name = str(item.get("name") or sku)
                designation = str(item.get("designation") or sku)

                ledger = self.stock.get(sku)
                avail_before = ledger.available_qty if ledger is not None else Decimal("0")

                if ledger is not None and avail_before > 0:
                    qty_to_reserve = req_qty if avail_before >= req_qty else avail_before
                    ledger.reserved_qty = ledger.reserved_qty + qty_to_reserve
                    avail_after = ledger.available_qty
                else:
                    qty_to_reserve = Decimal("0")
                    avail_after = Decimal("0")

                shortage_qty = req_qty - qty_to_reserve
                if shortage_qty > 0:
                    all_fulfilled = False
                    est_cost = _q_czk(shortage_qty * unit_cost)
                    shortage_items.append(
                        {
                            "sku": sku,
                            "name": name,
                            "designation": designation,
                            "unit": unit,
                            "requested_qty": _fmt_qty(req_qty),
                            "available_qty": _fmt_qty(avail_before),
                            "reserved_qty": _fmt_qty(qty_to_reserve),
                            "shortage_qty": _fmt_qty(shortage_qty),
                            "unit_cost_czk": str(unit_cost),
                            "estimated_cost_czk": str(est_cost),
                        }
                    )

                reserved_lines.append(
                    {
                        "sku": sku,
                        "name": name,
                        "designation": designation,
                        "unit": unit,
                        "requested_qty": _fmt_qty(req_qty),
                        "available_before_qty": _fmt_qty(avail_before),
                        "reserved_qty": _fmt_qty(qty_to_reserve),
                        "shortage_qty": _fmt_qty(shortage_qty),
                        "available_after_qty": _fmt_qty(avail_after),
                        "unit_cost_czk": str(unit_cost),
                        "reserved_cost_czk": str(_q_czk(qty_to_reserve * unit_cost)),
                    }
                )

            reservation_status = "FULLY_RESERVED" if all_fulfilled else "PARTIAL_RESERVED"
            reservation_record = {
                "reservation_id": reservation_id,
                "warehouse_code": self.warehouse_code,
                "case_id": case_id,
                "bom_id": bom_id,
                "bom_version": bom_version,
                "bom_sha256": bom_sha256,
                "switchboard_serial": switchboard_serial,
                "status": reservation_status,
                "created_at": _now_iso(),
                "released_at": None,
                "previous_reservation_id": previous_reservation_id,
                "previous_reservation_released": released_prev is not None,
                "superseded_by_reservation_id": None,
                "lines": reserved_lines,
                "shortage_count": len(shortage_items),
            }
            self.reservations[reservation_id] = reservation_record
            return deepcopy(reservation_record), deepcopy(shortage_items)
        except Exception:
            self.stock = stock_snapshot
            self.reservations = reservations_snapshot
            self._res_seq = seq_snapshot
            raise


# --- Čistý Python deterministický generátor PDF v1.4 ------------------------------------------


def _pdf_ascii_cz(text: str) -> str:
    """Převede text do deterministického ASCII pro Type1 Helvetica a escapuje závorky PDF."""
    cleaned = (
        str(text)
        .replace("—", "-")
        .replace("–", "-")
        .replace("„", '"')
        .replace("“", '"')
        .replace("°", " deg")
        .replace("·", "*")
    )
    normalized = unicodedata.normalize("NFKD", cleaned)
    ascii_only = "".join(ch for ch in normalized if not unicodedata.combining(ch) and 32 <= ord(ch) <= 126)
    return ascii_only.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _pdf_date_tag(iso_ts: str) -> str:
    cleaned = iso_ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        dt = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    utc_dt = dt.astimezone(timezone.utc)
    return f"D:{utc_dt.strftime('%Y%m%d%H%M%S')}Z"


def _build_pdf_v14_pages(lines: Sequence[tuple[bool, str]], header_title: str) -> list[bytes]:
    """Rozdělí řádky pasu CE na A4 stránky (s jednoduchým zalamováním > 88 znaků) a sestaví obsahové streamy."""
    max_lines_per_page = 48
    wrapped_lines: list[tuple[bool, str]] = []
    for is_bold, raw_line in lines:
        text = str(raw_line)
        if len(text) <= 88:
            wrapped_lines.append((is_bold, text))
        else:
            for part in textwrap.wrap(text, width=88, break_long_words=True, break_on_hyphens=False):
                wrapped_lines.append((is_bold, part))
    pages: list[bytes] = []
    chunks = [wrapped_lines[i : i + max_lines_per_page] for i in range(0, len(wrapped_lines), max_lines_per_page)] or [[]]

    for page_idx, chunk in enumerate(chunks, 1):
        ops: list[str] = [
            "BT",
            "/F2 12 Tf",
            "40 804 Td",
            f"({_pdf_ascii_cz(f'{header_title} | Strana {page_idx}/{len(chunks)}')}) Tj",
            "0 -22 Td",
        ]
        for is_bold, raw_line in chunk:
            font = "/F2" if is_bold else "/F1"
            size = "9.5" if is_bold else "8.5"
            ops.append(f"{font} {size} Tf")
            ops.append(f"({_pdf_ascii_cz(raw_line)}) Tj")
            ops.append("0 -14 Td")
        ops.append("ET")
        pages.append(("\n".join(ops) + "\n").encode("ascii"))
    return pages


def _assemble_pdf_v14_bytes(
    *,
    page_streams: Sequence[bytes],
    title: str,
    subject: str,
    issued_at: str,
) -> bytes:
    """Sestaví validní PDF v1.4 dokument s tabulkou xref a trailerem."""
    objects: list[bytes] = []
    page_obj_nums: list[int] = []

    objects.append(b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")
    objects.append(b"")  # placeholder pro objekt 2 (Pages)
    objects.append(b"3 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>\nendobj\n")
    objects.append(b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>\nendobj\n")

    info_body = (
        f"5 0 obj\n"
        f"<< /Title ({_pdf_ascii_cz(title)}) "
        f"/Author ({_pdf_ascii_cz(COMPANY_NAME)}) "
        f"/Subject ({_pdf_ascii_cz(subject)}) "
        f"/Producer ({_pdf_ascii_cz(f'cad-urs-engine {RELEASE_TAG}')}) "
        f"/CreationDate ({_pdf_date_tag(issued_at)}) >>\n"
        f"endobj\n"
    ).encode("ascii")
    objects.append(info_body)

    next_obj_num = 6
    for stream_bytes in page_streams:
        page_num = next_obj_num
        content_num = next_obj_num + 1
        next_obj_num += 2
        page_obj_nums.append(page_num)

        page_obj = (
            f"{page_num} 0 obj\n"
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
            f"/Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> "
            f"/Contents {content_num} 0 R >>\n"
            f"endobj\n"
        ).encode("ascii")
        content_obj = (
            f"{content_num} 0 obj\n<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii")
            + stream_bytes
            + b"endstream\nendobj\n"
        )
        objects.append(page_obj)
        objects.append(content_obj)

    kids = " ".join(f"{n} 0 R" for n in page_obj_nums)
    objects[1] = f"2 0 obj\n<< /Type /Pages /Kids [{kids}] /Count {len(page_obj_nums)} >>\nendobj\n".encode("ascii")

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)

    xref_offset = len(out)
    total_objs = len(objects) + 1
    out.extend(f"xref\n0 {total_objs}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))

    out.extend(
        (
            f"trailer\n<< /Size {total_objs} /Root 1 0 R /Info 5 0 R >>\n"
            f"startxref\n{xref_offset}\n%%EOF\n"
        ).encode("ascii")
    )
    return bytes(out)


# --- Verzovaný kusovník rozváděče a pas CE ---------------------------------------------------


class VersionedBomService:
    """Služba verzovaných kusovníků rozváděčů (`cad-urs-engine` + `MAIN-101` + pas `CE`)."""

    def __init__(
        self,
        warehouse: Main101Warehouse | None = None,
        *,
        purchase_decisions_threshold_czk: Decimal | int | str = DEFAULT_PURCHASE_DECISIONS_THRESHOLD_CZK,
        assembly_labor_czk: Decimal | int | str = DEFAULT_ASSEMBLY_LABOR_CZK,
        engineering_overhead_czk: Decimal | int | str = DEFAULT_ENGINEERING_OVERHEAD_CZK,
    ) -> None:
        self.warehouse = warehouse if warehouse is not None else Main101Warehouse()
        self.purchase_decisions_threshold_czk = _q_czk(
            _to_decimal(purchase_decisions_threshold_czk, "purchase_decisions_threshold_czk")
        )
        if self.purchase_decisions_threshold_czk < 0:
            raise BomProblem(400, "Limit pro Decisions nesmí být záporný.", error_code="NEPLATNY_LIMIT")
        self.default_assembly_labor_czk = _q_czk(_to_decimal(assembly_labor_czk, "assembly_labor_czk"))
        self.default_engineering_overhead_czk = _q_czk(
            _to_decimal(engineering_overhead_czk, "engineering_overhead_czk")
        )

        # Úložiště neměnných verzí: bom_id -> {"meta": ..., "versions": {"v1": {...}, ...}, "order": ["v1", ...]}
        self._boms: dict[str, dict[str, Any]] = {}
        self._active_reservation_by_bom: dict[str, str] = {}
        self.purchase_requisitions: list[dict[str, Any]] = []
        self.decisions: list[dict[str, Any]] = []
        self.passports: list[dict[str, Any]] = []
        self.audit_log: list[dict[str, Any]] = []

    def _append_audit(self, event_type: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        entry_body = {
            "seq": len(self.audit_log) + 1,
            "event_type": event_type,
            "recorded_at": _now_iso(),
            "payload": dict(payload),
        }
        entry = {**entry_body, "sha256": _sha256_canonical(entry_body)}
        self.audit_log.append(entry)
        return entry

    def _normalize_bom_items(self, raw_items: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        if not raw_items:
            raise BomProblem(400, "Kusovník musí obsahovat alespoň jednu položku.", error_code="PRAZDNY_KUSOVNIK")

        merged: dict[str, dict[str, Any]] = {}
        for idx, raw in enumerate(raw_items, 1):
            sku = _validate_sku(str(raw.get("sku") or ""))
            qty = _to_decimal(raw.get("quantity", 0), f"items[{idx}].quantity")
            if qty <= 0:
                raise BomProblem(
                    400,
                    f"Množství položky '{sku}' musí být kladné.",
                    error_code="NEPLATNE_MNOZSTVI",
                )

            stock_ref = self.warehouse.stock.get(sku)
            name = str(raw.get("name") or (stock_ref.name if stock_ref else "")).strip()
            if not name:
                raise BomProblem(400, f"Položka '{sku}' nemá zadaný název ani skladovou kartu.", error_code="CHYBI_NAZEV")

            designation = str(raw.get("designation") or (stock_ref.designation if stock_ref else "") or sku).strip()
            unit = str(raw.get("unit") or (stock_ref.unit if stock_ref else "ks")).strip() or "ks"
            manufacturer = str(raw.get("manufacturer") or (stock_ref.manufacturer if stock_ref else "")).strip()
            position = str(raw.get("position") or "").strip()

            if "unit_cost_czk" in raw and raw["unit_cost_czk"] is not None:
                unit_cost = _q_czk(_to_decimal(raw["unit_cost_czk"], f"items[{idx}].unit_cost_czk"))
            elif stock_ref is not None:
                unit_cost = _q_czk(stock_ref.unit_cost_czk)
            else:
                raise BomProblem(
                    400,
                    f"Položka '{sku}' nemá zadanou jednotkovou cenu ani kartu v {CENTRAL_WAREHOUSE_CODE}.",
                    error_code="CHYBI_CENA",
                )
            if unit_cost < 0:
                raise BomProblem(400, f"Jednotková cena '{sku}' nesmí být záporná.", error_code="ZAPORNA_CENA")

            if "power_loss_w" in raw and raw["power_loss_w"] is not None:
                power_loss = _q_czk(_to_decimal(raw["power_loss_w"], f"items[{idx}].power_loss_w"))
            elif stock_ref is not None:
                power_loss = _q_czk(stock_ref.power_loss_w)
            else:
                power_loss = Decimal("0.00")

            if sku in merged:
                existing = merged[sku]
                if _q_czk(_to_decimal(existing["unit_cost_czk"], "unit_cost_czk")) != unit_cost:
                    raise BomProblem(
                        400,
                        f"Duplicitní SKU '{sku}' s odlišnou jednotkovou cenou.",
                        error_code="KONFLIKT_POLOZKY",
                    )
                new_qty = _to_decimal(existing["quantity"], "quantity") + qty
                existing["quantity"] = _fmt_qty(new_qty)
                existing["line_cost_czk"] = str(_q_czk(new_qty * unit_cost))
                existing["line_power_loss_w"] = str(_q_czk(new_qty * power_loss))
                if position and position not in existing["position"]:
                    existing["position"] = f"{existing['position']},{position}".strip(",")
            else:
                merged[sku] = {
                    "sku": sku,
                    "name": name,
                    "designation": designation,
                    "manufacturer": manufacturer,
                    "position": position,
                    "unit": unit,
                    "quantity": _fmt_qty(qty),
                    "unit_cost_czk": str(unit_cost),
                    "line_cost_czk": str(_q_czk(qty * unit_cost)),
                    "power_loss_w": str(power_loss),
                    "line_power_loss_w": str(_q_czk(qty * power_loss)),
                }

        return [merged[k] for k in sorted(merged)]

    @staticmethod
    def _compute_cost_summary(
        items: Sequence[Mapping[str, Any]],
        *,
        assembly_labor_czk: Decimal,
        engineering_overhead_czk: Decimal,
    ) -> dict[str, Any]:
        material_cost = Decimal("0.00")
        total_loss_w = Decimal("0.00")
        total_units = Decimal("0")
        for item in items:
            material_cost += _to_decimal(item["line_cost_czk"], "line_cost_czk")
            total_loss_w += _to_decimal(item["line_power_loss_w"], "line_power_loss_w")
            total_units += _to_decimal(item["quantity"], "quantity")

        material_cost = _q_czk(material_cost)
        labor = _q_czk(assembly_labor_czk)
        overhead = _q_czk(engineering_overhead_czk)
        total_cost = _q_czk(material_cost + labor + overhead)
        return {
            "material_cost_czk": str(material_cost),
            "assembly_labor_czk": str(labor),
            "engineering_overhead_czk": str(overhead),
            "total_cost_czk": str(total_cost),
            "total_power_loss_w": str(_q_czk(total_loss_w)),
            "item_count": len(items),
            "total_units": _fmt_qty(total_units),
        }

    @staticmethod
    def _compute_diff(old_ver: Mapping[str, Any], new_items: Sequence[Mapping[str, Any]], new_cost: Mapping[str, Any], to_version: str) -> dict[str, Any]:
        old_map = {item["sku"]: item for item in old_ver["items"]}
        new_map = {item["sku"]: item for item in new_items}

        added: list[dict[str, Any]] = []
        removed: list[dict[str, Any]] = []
        changed: list[dict[str, Any]] = []

        for sku in sorted(set(new_map) - set(old_map)):
            it = new_map[sku]
            added.append(
                {
                    "sku": sku,
                    "name": it["name"],
                    "designation": it["designation"],
                    "quantity": it["quantity"],
                    "unit": it["unit"],
                    "unit_cost_czk": it["unit_cost_czk"],
                    "line_cost_czk": it["line_cost_czk"],
                }
            )

        for sku in sorted(set(old_map) - set(new_map)):
            it = old_map[sku]
            removed.append(
                {
                    "sku": sku,
                    "name": it["name"],
                    "designation": it["designation"],
                    "quantity": it["quantity"],
                    "unit": it["unit"],
                    "unit_cost_czk": it["unit_cost_czk"],
                    "line_cost_czk": it["line_cost_czk"],
                }
            )

        for sku in sorted(set(old_map) & set(new_map)):
            o = old_map[sku]
            n = new_map[sku]
            o_qty = _to_decimal(o["quantity"], "old_quantity")
            n_qty = _to_decimal(n["quantity"], "new_quantity")
            o_unit = _q_czk(_to_decimal(o["unit_cost_czk"], "old_unit_cost_czk"))
            n_unit = _q_czk(_to_decimal(n["unit_cost_czk"], "new_unit_cost_czk"))
            o_line = _q_czk(_to_decimal(o["line_cost_czk"], "old_line_cost_czk"))
            n_line = _q_czk(_to_decimal(n["line_cost_czk"], "new_line_cost_czk"))
            o_loss = _q_czk(_to_decimal(o.get("power_loss_w", "0.00"), "old_power_loss_w"))
            n_loss = _q_czk(_to_decimal(n.get("power_loss_w", "0.00"), "new_power_loss_w"))
            if (
                o_qty != n_qty
                or o_unit != n_unit
                or o["designation"] != n["designation"]
                or o_loss != n_loss
                or o.get("name") != n.get("name")
                or o.get("unit") != n.get("unit")
                or o.get("manufacturer") != n.get("manufacturer")
            ):
                changed.append(
                    {
                        "sku": sku,
                        "name": n["name"],
                        "old_name": o.get("name"),
                        "new_name": n.get("name"),
                        "designation": n["designation"],
                        "old_unit": o.get("unit"),
                        "new_unit": n.get("unit"),
                        "old_manufacturer": o.get("manufacturer"),
                        "new_manufacturer": n.get("manufacturer"),
                        "old_power_loss_w": str(o_loss),
                        "new_power_loss_w": str(n_loss),
                        "old_quantity": o["quantity"],
                        "new_quantity": n["quantity"],
                        "delta_quantity": _fmt_qty(n_qty - o_qty),
                        "old_unit_cost_czk": str(o_unit),
                        "new_unit_cost_czk": str(n_unit),
                        "old_line_cost_czk": str(o_line),
                        "new_line_cost_czk": str(n_line),
                        "delta_cost_czk": str(_q_czk(n_line - o_line)),
                    }
                )

        old_total = _q_czk(_to_decimal(old_ver["cost_summary"]["total_cost_czk"], "old_total"))
        new_total = _q_czk(_to_decimal(new_cost["total_cost_czk"], "new_total"))
        old_mat = _q_czk(_to_decimal(old_ver["cost_summary"]["material_cost_czk"], "old_mat"))
        new_mat = _q_czk(_to_decimal(new_cost["material_cost_czk"], "new_mat"))
        old_loss = _q_czk(_to_decimal(old_ver["cost_summary"]["total_power_loss_w"], "old_loss"))
        new_loss = _q_czk(_to_decimal(new_cost["total_power_loss_w"], "new_loss"))

        summary_parts: list[str] = []
        if added:
            summary_parts.append("+" + ", ".join(f"{a['designation']} ({a['quantity']} {a['unit']})" for a in added))
        if removed:
            summary_parts.append("-" + ", ".join(f"{r['designation']} ({r['quantity']} {r['unit']})" for r in removed))
        if changed:
            summary_parts.append(
                "~ " + ", ".join(f"{c['designation']}: {c['old_quantity']}->{c['new_quantity']}" for c in changed)
            )
        if not summary_parts:
            summary_parts.append("beze zmeny polozek")

        return {
            "from_version": old_ver["version_label"],
            "to_version": to_version,
            "added": added,
            "removed": removed,
            "changed": changed,
            "delta_cost_czk": str(_q_czk(new_total - old_total)),
            "delta_material_cost_czk": str(_q_czk(new_mat - old_mat)),
            "delta_power_loss_w": str(_q_czk(new_loss - old_loss)),
            "summary": "; ".join(summary_parts),
        }

    @staticmethod
    def _hash_version_snapshot(snapshot_core: Mapping[str, Any]) -> str:
        return _sha256_canonical(snapshot_core)

    def create_bom_v1(
        self,
        *,
        case_id: str,
        switchboard_serial: str,
        type_designation: str,
        items: Sequence[Mapping[str, Any]],
        author_pid: int,
        change_reason: str = "Výchozí kusovník rozváděče",
        bom_id: str | None = None,
        assembly_labor_czk: Decimal | int | str | None = None,
        engineering_overhead_czk: Decimal | int | str | None = None,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        """Založí počáteční neměnnou verzi `v1` kusovníku rozváděče."""
        clean_case = _validate_case_id(case_id)
        clean_serial = _validate_serial(switchboard_serial)
        clean_type = str(type_designation or "").strip()
        if not clean_type:
            raise BomProblem(400, "Chybí typové označení rozváděče.", error_code="CHYBI_TYP_ROZVADECE")
        pid = _validate_person_no(author_pid)
        reason = str(change_reason or "").strip()
        if len(reason) < 3:
            raise BomProblem(400, "Důvod založení kusovníku musí být vyplněn.", error_code="CHYBI_DUVOD")

        resolved_bom_id = str(bom_id or f"BOM-{clean_serial}").strip()
        if resolved_bom_id in self._boms:
            raise BomProblem(
                409,
                f"Kusovník '{resolved_bom_id}' již existuje; pro změnu založte novou verzi.",
                error_code="KUSOVNIK_JIZ_EXISTUJE",
            )

        norm_items = self._normalize_bom_items(items)
        labor = (
            _q_czk(_to_decimal(assembly_labor_czk, "assembly_labor_czk"))
            if assembly_labor_czk is not None
            else self.default_assembly_labor_czk
        )
        overhead = (
            _q_czk(_to_decimal(engineering_overhead_czk, "engineering_overhead_czk"))
            if engineering_overhead_czk is not None
            else self.default_engineering_overhead_czk
        )
        cost_summary = self._compute_cost_summary(
            norm_items,
            assembly_labor_czk=labor,
            engineering_overhead_czk=overhead,
        )

        snapshot_core = {
            "bom_id": resolved_bom_id,
            "case_id": clean_case,
            "switchboard_serial": clean_serial,
            "type_designation": clean_type,
            "warehouse_code": CENTRAL_WAREHOUSE_CODE,
            "version_number": 1,
            "version_label": "v1",
            "parent_version": None,
            "parent_sha256": None,
            "author_pid": pid,
            "change_reason": reason,
            "items": norm_items,
            "cost_summary": cost_summary,
            "diff_from_parent": None,
        }
        snapshot_sha = self._hash_version_snapshot(snapshot_core)
        version_record = {
            **snapshot_core,
            "immutable": True,
            "created_at": created_at or _now_iso(),
            "immutable_snapshot_sha256": snapshot_sha,
        }

        self._boms[resolved_bom_id] = {
            "bom_id": resolved_bom_id,
            "case_id": clean_case,
            "switchboard_serial": clean_serial,
            "type_designation": clean_type,
            "versions": {"v1": deepcopy(version_record)},
            "order": ["v1"],
        }
        self._append_audit(
            "BOM_VERSION_CREATED",
            {
                "bom_id": resolved_bom_id,
                "version_label": "v1",
                "author_pid": pid,
                "immutable_snapshot_sha256": snapshot_sha,
            },
        )
        return deepcopy(version_record)

    def create_next_version(
        self,
        *,
        bom_id: str,
        items: Sequence[Mapping[str, Any]],
        author_pid: int,
        change_reason: str,
        assembly_labor_czk: Decimal | int | str | None = None,
        engineering_overhead_czk: Decimal | int | str | None = None,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        """Vytvoří novou neměnnou verzi (`v2`, `v3`, ...) BEZ jakékoliv mutace historické verze."""
        bom_entry = self._boms.get(bom_id)
        if bom_entry is None:
            raise BomProblem(404, f"Kusovník '{bom_id}' nenalezen.", error_code="KUSOVNIK_NENALEZEN")

        pid = _validate_person_no(author_pid)
        reason = str(change_reason or "").strip()
        if len(reason) < 3:
            raise BomProblem(400, "Nová verze kusovníku vyžaduje důvod změny.", error_code="CHYBI_DUVOD_ZMENY")

        latest_label = bom_entry["order"][-1]
        parent_ver = bom_entry["versions"][latest_label]
        next_num = int(parent_ver["version_number"]) + 1
        next_label = f"v{next_num}"

        norm_items = self._normalize_bom_items(items)
        labor = (
            _q_czk(_to_decimal(assembly_labor_czk, "assembly_labor_czk"))
            if assembly_labor_czk is not None
            else _q_czk(_to_decimal(parent_ver["cost_summary"]["assembly_labor_czk"], "assembly_labor_czk"))
        )
        overhead = (
            _q_czk(_to_decimal(engineering_overhead_czk, "engineering_overhead_czk"))
            if engineering_overhead_czk is not None
            else _q_czk(_to_decimal(parent_ver["cost_summary"]["engineering_overhead_czk"], "engineering_overhead_czk"))
        )
        cost_summary = self._compute_cost_summary(
            norm_items,
            assembly_labor_czk=labor,
            engineering_overhead_czk=overhead,
        )
        diff = self._compute_diff(parent_ver, norm_items, cost_summary, next_label)

        snapshot_core = {
            "bom_id": bom_entry["bom_id"],
            "case_id": bom_entry["case_id"],
            "switchboard_serial": bom_entry["switchboard_serial"],
            "type_designation": bom_entry["type_designation"],
            "warehouse_code": CENTRAL_WAREHOUSE_CODE,
            "version_number": next_num,
            "version_label": next_label,
            "parent_version": parent_ver["version_label"],
            "parent_sha256": parent_ver["immutable_snapshot_sha256"],
            "author_pid": pid,
            "change_reason": reason,
            "items": norm_items,
            "cost_summary": cost_summary,
            "diff_from_parent": diff,
        }
        snapshot_sha = self._hash_version_snapshot(snapshot_core)
        version_record = {
            **snapshot_core,
            "immutable": True,
            "created_at": created_at or _now_iso(),
            "immutable_snapshot_sha256": snapshot_sha,
        }

        bom_entry["versions"][next_label] = deepcopy(version_record)
        bom_entry["order"].append(next_label)
        self._append_audit(
            "BOM_VERSION_CREATED",
            {
                "bom_id": bom_entry["bom_id"],
                "version_label": next_label,
                "parent_version": parent_ver["version_label"],
                "author_pid": pid,
                "delta_cost_czk": diff["delta_cost_czk"],
                "immutable_snapshot_sha256": snapshot_sha,
            },
        )
        return deepcopy(version_record)

    def revise_bom(
        self,
        *,
        bom_id: str,
        author_pid: int,
        change_reason: str,
        replacements: Sequence[Mapping[str, Any]] | None = None,
        add_items: Sequence[Mapping[str, Any]] | None = None,
        remove_skus: Sequence[str] | None = None,
        update_quantities: Mapping[str, Decimal | int | str] | None = None,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        """Založí novou verzi z poslední revize pomocí výměn, přidání, odebrání nebo změny počtů."""
        latest = self.get_version(bom_id)
        item_map: dict[str, dict[str, Any]] = {it["sku"]: deepcopy(it) for it in latest["items"]}

        for sku in remove_skus or ():
            clean_sku = _validate_sku(sku)
            if clean_sku not in item_map:
                raise BomProblem(404, f"Položka '{clean_sku}' není v kusovníku.", error_code="POLOZKA_NENALEZENA")
            del item_map[clean_sku]

        for rep in replacements or ():
            old_sku = _validate_sku(str(rep.get("old_sku") or ""))
            if old_sku not in item_map:
                raise BomProblem(
                    404,
                    f"Nahrazovaná položka '{old_sku}' není v kusovníku.",
                    error_code="POLOZKA_NENALEZENA",
                )
            old_item = item_map[old_sku]
            old_qty = _to_decimal(old_item["quantity"], "old_quantity")
            rep_qty = _to_decimal(rep.get("quantity", old_qty), "replacement_quantity")
            if rep_qty <= 0 or rep_qty > old_qty:
                raise BomProblem(
                    400,
                    f"Neplatné nahrazované množství '{rep_qty}' pro '{old_sku}' (v BOM je {old_qty}).",
                    error_code="NEPLATNE_MNOZSTVI",
                )

            remaining = old_qty - rep_qty
            if remaining == 0:
                del item_map[old_sku]
            else:
                old_item["quantity"] = _fmt_qty(remaining)

            new_sku = _validate_sku(str(rep.get("new_sku") or ""))
            new_entry: dict[str, Any] = {
                "sku": new_sku,
                "quantity": _fmt_qty(rep_qty),
                "position": str(rep.get("position") or old_item.get("position") or "").strip(),
            }
            for opt_key in ("name", "designation", "unit", "unit_cost_czk", "power_loss_w", "manufacturer"):
                if opt_key in rep and rep[opt_key] is not None:
                    new_entry[opt_key] = rep[opt_key]
            if new_sku in item_map:
                merged_qty = _to_decimal(item_map[new_sku]["quantity"], "quantity") + rep_qty
                item_map[new_sku]["quantity"] = _fmt_qty(merged_qty)
            else:
                item_map[new_sku] = new_entry

        for sku, raw_qty in (update_quantities or {}).items():
            clean_sku = _validate_sku(sku)
            if clean_sku not in item_map:
                raise BomProblem(404, f"Položka '{clean_sku}' není v kusovníku.", error_code="POLOZKA_NENALEZENA")
            qty = _to_decimal(raw_qty, f"update_quantities[{clean_sku}]")
            if qty <= 0:
                raise BomProblem(400, f"Množství '{clean_sku}' musí být kladné.", error_code="NEPLATNE_MNOZSTVI")
            item_map[clean_sku]["quantity"] = _fmt_qty(qty)

        next_items: list[dict[str, Any]] = list(item_map.values())
        for add in add_items or ():
            next_items.append(dict(add))

        return self.create_next_version(
            bom_id=bom_id,
            items=next_items,
            author_pid=author_pid,
            change_reason=change_reason,
            created_at=created_at,
        )

    def get_version(self, bom_id: str, version_label: str | None = None) -> dict[str, Any]:
        bom_entry = self._boms.get(bom_id)
        if bom_entry is None:
            raise BomProblem(404, f"Kusovník '{bom_id}' nenalezen.", error_code="KUSOVNIK_NENALEZEN")
        target = version_label or bom_entry["order"][-1]
        if target not in bom_entry["versions"]:
            raise BomProblem(
                404,
                f"Verze '{target}' kusovníku '{bom_id}' neexistuje.",
                error_code="VERZE_NENALEZENA",
            )
        return deepcopy(bom_entry["versions"][target])

    def list_versions(self, bom_id: str) -> list[dict[str, Any]]:
        bom_entry = self._boms.get(bom_id)
        if bom_entry is None:
            raise BomProblem(404, f"Kusovník '{bom_id}' nenalezen.", error_code="KUSOVNIK_NENALEZEN")
        return [deepcopy(bom_entry["versions"][lbl]) for lbl in bom_entry["order"]]

    def diff_versions(self, bom_id: str, from_version: str, to_version: str) -> dict[str, Any]:
        ver_a = self.get_version(bom_id, from_version)
        ver_b = self.get_version(bom_id, to_version)
        return self._compute_diff(ver_a, ver_b["items"], ver_b["cost_summary"], ver_b["version_label"])

    def verify_version_integrity(self, bom_id: str, version_label: str) -> dict[str, Any]:
        ver = self.get_version(bom_id, version_label)
        core = {
            "bom_id": ver["bom_id"],
            "case_id": ver["case_id"],
            "switchboard_serial": ver["switchboard_serial"],
            "type_designation": ver["type_designation"],
            "warehouse_code": ver["warehouse_code"],
            "version_number": ver["version_number"],
            "version_label": ver["version_label"],
            "parent_version": ver["parent_version"],
            "parent_sha256": ver["parent_sha256"],
            "author_pid": ver["author_pid"],
            "change_reason": ver["change_reason"],
            "items": ver["items"],
            "cost_summary": ver["cost_summary"],
            "diff_from_parent": ver["diff_from_parent"],
        }
        recomputed = self._hash_version_snapshot(core)
        stored = ver["immutable_snapshot_sha256"]
        return {
            "bom_id": bom_id,
            "version_label": version_label,
            "valid": recomputed == stored,
            "stored_sha256": stored,
            "recomputed_sha256": recomputed,
        }

    def check_stock_and_reserve(
        self,
        *,
        bom_id: str,
        version_label: str | None = None,
        requested_by_pid: int | None = None,
    ) -> dict[str, Any]:
        """Zkontroluje dostupnost v MAIN-101, aktualizuje rezervaci a založí nákupní požadavek pro 3302."""
        ver = self.get_version(bom_id, version_label)
        requester = _validate_person_no(requested_by_pid if requested_by_pid is not None else ver["author_pid"])

        prev_res_id = self._active_reservation_by_bom.get(bom_id)
        reservation, shortage_items = self.warehouse.reserve_components(
            case_id=ver["case_id"],
            bom_id=ver["bom_id"],
            bom_version=ver["version_label"],
            bom_sha256=ver["immutable_snapshot_sha256"],
            switchboard_serial=ver["switchboard_serial"],
            items=ver["items"],
            previous_reservation_id=prev_res_id,
        )
        self._active_reservation_by_bom[bom_id] = reservation["reservation_id"]

        purchase_requisition: dict[str, Any] | None = None
        decision: dict[str, Any] | None = None

        if shortage_items:
            est_total = Decimal("0.00")
            for short in shortage_items:
                est_total += _to_decimal(short["estimated_cost_czk"], "estimated_cost_czk")
            est_total = _q_czk(est_total)
            exceeds_limit = est_total > self.purchase_decisions_threshold_czk

            req_id = f"POZ-{PURCHASER_PID}-{len(self.purchase_requisitions) + 1:05d}"
            if exceeds_limit:
                dec_id = f"DEC-BOM-{len(self.decisions) + 1:05d}"
                decision = {
                    "decision_id": dec_id,
                    "proposal_type": "BULK_PURCHASE_REQUISITION",
                    "status": "pending",
                    "approver_pid": EXECUTIVE_PID,
                    "assignee_pid": PURCHASER_PID,
                    "assignee_sysid": PURCHASER_SYSID,
                    "assignee_name": PURCHASER_NAME,
                    "requested_by_pid": requester,
                    "case_id": ver["case_id"],
                    "bom_id": ver["bom_id"],
                    "bom_version": ver["version_label"],
                    "bom_sha256": ver["immutable_snapshot_sha256"],
                    "switchboard_serial": ver["switchboard_serial"],
                    "warehouse_code": CENTRAL_WAREHOUSE_CODE,
                    "amount_czk": str(est_total),
                    "threshold_czk": str(self.purchase_decisions_threshold_czk),
                    "created_at": _now_iso(),
                    "reason": (
                        f"Hromadný nákupní požadavek {req_id} pro {PURCHASER_PID} ({PURCHASER_NAME}): "
                        f"chybějící komponenty pro {ver['switchboard_serial']} ({ver['version_label']}) "
                        f"překračují limit {self.purchase_decisions_threshold_czk} CZK."
                    ),
                    "payload": {
                        "requisition_id": req_id,
                        "reservation_id": reservation["reservation_id"],
                        "items": deepcopy(shortage_items),
                    },
                }
                self.decisions.append(decision)

            purchase_requisition = {
                "requisition_id": req_id,
                "status": "pending" if exceeds_limit else "APPROVED_WITHIN_LIMIT",
                "decisions_required": exceeds_limit,
                "decision_id": decision["decision_id"] if decision else None,
                "assignee_pid": PURCHASER_PID,
                "assignee_sysid": PURCHASER_SYSID,
                "assignee_name": PURCHASER_NAME,
                "requested_by_pid": requester,
                "case_id": ver["case_id"],
                "bom_id": ver["bom_id"],
                "bom_version": ver["version_label"],
                "bom_sha256": ver["immutable_snapshot_sha256"],
                "switchboard_serial": ver["switchboard_serial"],
                "warehouse_code": CENTRAL_WAREHOUSE_CODE,
                "items": deepcopy(shortage_items),
                "item_count": len(shortage_items),
                "estimated_total_czk": str(est_total),
                "threshold_czk": str(self.purchase_decisions_threshold_czk),
                "exceeds_limit": exceeds_limit,
                "created_at": _now_iso(),
            }
            self.purchase_requisitions.append(purchase_requisition)

        self._append_audit(
            "MAIN101_RESERVATION_CHECK",
            {
                "bom_id": bom_id,
                "bom_version": ver["version_label"],
                "reservation_id": reservation["reservation_id"],
                "reservation_status": reservation["status"],
                "shortage_count": len(shortage_items),
                "requisition_id": purchase_requisition["requisition_id"] if purchase_requisition else None,
                "decision_id": decision["decision_id"] if decision else None,
            },
        )
        return {
            "bom_id": ver["bom_id"],
            "bom_version": ver["version_label"],
            "bom_sha256": ver["immutable_snapshot_sha256"],
            "case_id": ver["case_id"],
            "switchboard_serial": ver["switchboard_serial"],
            "warehouse_code": CENTRAL_WAREHOUSE_CODE,
            "reservation": reservation,
            "shortage_items": shortage_items,
            "purchase_requisition": deepcopy(purchase_requisition),
            "decision": deepcopy(decision),
        }

    def approve_decision(self, *, decision_id: str, approver_pid: int, note: str = "") -> dict[str, Any]:
        """Schválí pending návrh v Decisions; povoleno výhradně pro jednatele 1001."""
        pid = _validate_person_no(approver_pid)
        if pid != EXECUTIVE_PID:
            raise BomProblem(
                403,
                f"Schválit požadavek v Decisions smí pouze {EXECUTIVE_PID}.",
                error_code="VYHRAZENO_1001",
            )
        target: dict[str, Any] | None = None
        for dec in self.decisions:
            if dec["decision_id"] == decision_id:
                target = dec
                break
        if target is None:
            raise BomProblem(404, f"Rozhodnutí '{decision_id}' nenalezeno.", error_code="DECISION_NENALEZENO")
        if target["status"] != "pending":
            raise BomProblem(
                409,
                f"Rozhodnutí '{decision_id}' již není ve stavu 'pending' (aktuálně '{target['status']}').",
                error_code="DECISION_JIZ_ROZHODNUTO",
            )

        target["status"] = "approved"
        target["approved_by_pid"] = pid
        target["approved_at"] = _now_iso()
        target["approval_note"] = note.strip()

        req_id = target["payload"].get("requisition_id")
        for req in self.purchase_requisitions:
            if req["requisition_id"] == req_id:
                req["status"] = "APPROVED"
        return deepcopy(target)

    def generate_ce_passport_pdf(
        self,
        *,
        bom_id: str,
        version_label: str | None = None,
        issued_at: str | None = None,
        output_path: str | Path | None = None,
    ) -> dict[str, Any]:
        """Vygeneruje deterministický PDF v1.4 výrobní pas rozváděče CE a revizní podklad."""
        ver = self.get_version(bom_id, version_label)
        effective_ts = issued_at or ver["created_at"]

        active_res_id = self._active_reservation_by_bom.get(bom_id)
        reservation_info: dict[str, Any] | None = None
        if active_res_id and active_res_id in self.warehouse.reservations:
            cand = self.warehouse.reservations[active_res_id]
            if cand["bom_version"] == ver["version_label"]:
                reservation_info = deepcopy(cand)

        matching_reqs = [
            deepcopy(req)
            for req in self.purchase_requisitions
            if req["bom_id"] == ver["bom_id"] and req["bom_version"] == ver["version_label"]
        ]
        latest_req = matching_reqs[-1] if matching_reqs else None

        passport_id = f"CE-PAS-{ver['switchboard_serial']}-{ver['version_label'].upper()}"
        declaration_id = f"DECL-CE-{ver['switchboard_serial']}-{ver['version_label'].upper()}"
        revision_basis = {
            "basis_type": "REVIZNI_PODKLAD_ROZVADECE_CE",
            "standards_basis": f"platna norma pro rozvadece nizkeho napeti (registr {STANDARDS_REGISTER_PID})",
            "conformity_basis": "posuzovani shody elektrickych zarizeni nizkeho napeti",
            "total_power_loss_w": ver["cost_summary"]["total_power_loss_w"],
            "author_pid": ver["author_pid"],
            "change_reason": ver["change_reason"],
            "diff_from_parent": ver["diff_from_parent"],
        }
        draft_declaration = {
            "declaration_id": declaration_id,
            "status": "DRAFT",
            "requires_signature_pid": EXECUTIVE_PID,
            "signed_by_pid": None,
            "signed_at": None,
            "issuer": f"{COMPANY_NAME} (ICO {COMPANY_ICO}, DIC {COMPANY_DIC}, ISDS {COMPANY_ISDS})",
            "switchboard_serial": ver["switchboard_serial"],
            "case_id": ver["case_id"],
            "bom_version": ver["version_label"],
            "bom_sha256": ver["immutable_snapshot_sha256"],
        }

        passport_core = {
            "passport_id": passport_id,
            "release": RELEASE_TAG,
            "case_id": ver["case_id"],
            "switchboard_serial": ver["switchboard_serial"],
            "type_designation": ver["type_designation"],
            "bom_id": ver["bom_id"],
            "bom_version": ver["version_label"],
            "bom_sha256": ver["immutable_snapshot_sha256"],
            "parent_version": ver["parent_version"],
            "items": ver["items"],
            "cost_summary": ver["cost_summary"],
            "revision_basis": revision_basis,
            "draft_declaration": draft_declaration,
        }
        passport_sha256 = _sha256_canonical(passport_core)

        lines: list[tuple[bool, str]] = [
            (True, f"Vyrobni pas rozvadece CE: {passport_id} | Spis: {ver['case_id']}"),
            (
                False,
                f"Vyrobce: {COMPANY_NAME} | ICO: {COMPANY_ICO} | DIC: {COMPANY_DIC} | Sklad: {CENTRAL_WAREHOUSE_CODE}",
            ),
            (
                False,
                f"Vyrobni cislo rozvadece: {ver['switchboard_serial']} | Typ: {ver['type_designation']}",
            ),
            (True, "--- Verzovany kusovnik (cad-urs-engine) ---"),
            (
                False,
                f"bom_id: {ver['bom_id']} | bom_version: {ver['version_label']} | "
                f"autor: {ver['author_pid']} | predchozi: {ver['parent_version'] or 'NONE'}",
            ),
            (False, f"bom_sha256: {ver['immutable_snapshot_sha256']}"),
            (False, f"Duvod revize: {ver['change_reason']}"),
        ]

        if ver["diff_from_parent"] is not None:
            diff = ver["diff_from_parent"]
            lines.append((True, f"--- Zmena proti {diff['from_version']} -> {diff['to_version']} ---"))
            lines.append(
                (
                    False,
                    f"Diff souhrn: {diff['summary']} | delta_cost_czk: {diff['delta_cost_czk']} CZK | "
                    f"delta_loss: {diff['delta_power_loss_w']} W",
                )
            )
            for item_a in diff["added"]:
                lines.append(
                    (
                        False,
                        f"  + PRIDANO {item_a['sku']} ({item_a['designation']}) "
                        f"{item_a['quantity']} {item_a['unit']} = {item_a['line_cost_czk']} CZK",
                    )
                )
            for item_r in diff["removed"]:
                lines.append(
                    (
                        False,
                        f"  - ODEBRANO {item_r['sku']} ({item_r['designation']}) "
                        f"{item_r['quantity']} {item_r['unit']}",
                    )
                )
            for item_c in diff["changed"]:
                lines.append(
                    (
                        False,
                        f"  ~ ZMENENO {item_c['sku']} ({item_c['designation']}): "
                        f"{item_c['old_quantity']} -> {item_c['new_quantity']} | delta {item_c['delta_cost_czk']} CZK",
                    )
                )

        lines.append((True, f"--- Kompletni rozpis komponent ({len(ver['items'])} polozek) ---"))
        for idx, it in enumerate(ver["items"], 1):
            pos = f"[{it['position']}] " if it.get("position") else ""
            lines.append(
                (
                    False,
                    f"{idx:02d}. {pos}{it['sku']} | {it['designation']} | {it['name']} | "
                    f"{it['quantity']} {it['unit']} x {it['unit_cost_czk']} = {it['line_cost_czk']} CZK | "
                    f"{it['line_power_loss_w']} W",
                )
            )

        cs = ver["cost_summary"]
        lines.append((True, "--- Kalkulace a revizni podklad CE ---"))
        lines.append(
            (
                False,
                f"Material: {cs['material_cost_czk']} CZK | Montaz: {cs['assembly_labor_czk']} CZK | "
                f"Rezie/projekt: {cs['engineering_overhead_czk']} CZK | Celkem: {cs['total_cost_czk']} CZK",
            )
        )
        lines.append(
            (
                False,
                f"Revizni podklad: {revision_basis['standards_basis']} | "
                f"Celkova ztrata pristroju: {cs['total_power_loss_w']} W",
            )
        )
        if reservation_info is not None:
            lines.append(
                (
                    False,
                    f"Sklad {CENTRAL_WAREHOUSE_CODE}: {reservation_info['reservation_id']} "
                    f"({reservation_info['status']})",
                )
            )
        if latest_req is not None:
            lines.append(
                (
                    False,
                    f"Nakupni pozadavek {latest_req['requisition_id']} pro {PURCHASER_PID} "
                    f"({PURCHASER_NAME}): {latest_req['status']} | {latest_req['estimated_total_czk']} CZK",
                )
            )

        lines.append((True, "--- Pečet integrity a DRAFT prohlaseni o shode ---"))
        lines.append((False, f"passport_sha256: {passport_sha256}"))
        lines.append(
            (
                False,
                f"Prohlaseni o shode: {declaration_id} | stav: {draft_declaration['status']} | "
                f"k podpisu jednatele: {EXECUTIVE_PID}",
            )
        )

        page_streams = _build_pdf_v14_pages(
            lines,
            header_title=f"{COMPANY_NAME} | Vyrobni pas rozvadece CE ({RELEASE_TAG})",
        )
        pdf_bytes = _assemble_pdf_v14_bytes(
            page_streams=page_streams,
            title=f"Vyrobni pas rozvadece CE {ver['switchboard_serial']} {ver['version_label']}",
            subject=f"Spis {ver['case_id']} | BOM {ver['version_label']} | {passport_sha256}",
            issued_at=effective_ts,
        )
        pdf_sha256 = hashlib.sha256(pdf_bytes).hexdigest()

        if output_path is not None:
            out_file = Path(output_path)
            out_file.parent.mkdir(parents=True, exist_ok=True)
            out_file.write_bytes(pdf_bytes)

        result = {
            **passport_core,
            "issued_at": effective_ts,
            "passport_sha256": passport_sha256,
            "pdf_sha256": pdf_sha256,
            "pdf_size_bytes": len(pdf_bytes),
            "page_count": len(page_streams),
            "pdf_bytes": pdf_bytes,
            "reservation": reservation_info,
            "purchase_requisition": latest_req,
        }
        self.passports.append({k: v for k, v in result.items() if k != "pdf_bytes"})
        self._append_audit(
            "CE_PASSPORT_GENERATED",
            {
                "passport_id": passport_id,
                "bom_id": ver["bom_id"],
                "bom_version": ver["version_label"],
                "bom_sha256": ver["immutable_snapshot_sha256"],
                "passport_sha256": passport_sha256,
                "pdf_sha256": pdf_sha256,
            },
        )
        return result


# --- Výchozí demo sklad MAIN-101 a DoD scénář M-21 ---------------------------------------------


def build_demo_service(
    *,
    purchase_decisions_threshold_czk: Decimal | int | str = DEFAULT_PURCHASE_DECISIONS_THRESHOLD_CZK,
) -> VersionedBomService:
    """Připraví centrální sklad MAIN-101 a instanci `VersionedBomService` pro DoD scénář."""
    wh = Main101Warehouse(CENTRAL_WAREHOUSE_CODE)
    wh.register_item(
        sku="SKRIN-RH-36M",
        name="Rozvodnice oceloplechová 36M IP40",
        designation="RH-36M",
        manufacturer="OEZ",
        unit="ks",
        on_hand_qty=3,
        unit_cost_czk="2450.00",
        power_loss_w="0.00",
        min_stock_qty=1,
    )
    wh.register_item(
        sku="VYP-HLAVNI-63A",
        name="Hlavní vypínač 3P 63A",
        designation="63A/3P",
        manufacturer="OEZ",
        unit="ks",
        on_hand_qty=4,
        unit_cost_czk="680.00",
        power_loss_w="4.20",
        min_stock_qty=2,
    )
    wh.register_item(
        sku="CHRANIC-40A-30MA",
        name="Proudový chránič 4P 40A/30mA typ A",
        designation="FI-40/4/003-A",
        manufacturer="OEZ",
        unit="ks",
        on_hand_qty=5,
        unit_cost_czk="890.00",
        power_loss_w="3.60",
        min_stock_qty=2,
    )
    wh.register_item(
        sku="JISTIC-B16-1P",
        name="Jistič modulární B16/1 10kA",
        designation="B16/1",
        manufacturer="OEZ",
        unit="ks",
        on_hand_qty=12,
        unit_cost_czk="165.00",
        power_loss_w="2.10",
        min_stock_qty=4,
    )
    wh.register_item(
        sku="JISTIC-C20-1P",
        name="Jistič modulární C20/1 10kA s pomocným kontaktem",
        designation="C20/1",
        manufacturer="OEZ",
        unit="ks",
        on_hand_qty=0,
        unit_cost_czk="580.00",
        power_loss_w="2.80",
        min_stock_qty=2,
    )
    wh.register_item(
        sku="SVORKOVNICE-PE-N",
        name="Svorkovnice PE/N mosazná sada",
        designation="PE/N-16",
        manufacturer="OEZ",
        unit="sada",
        on_hand_qty=8,
        unit_cost_czk="210.00",
        power_loss_w="0.50",
        min_stock_qty=2,
    )
    wh.register_item(
        sku="LISTA-3F-12M",
        name="Propojovací hřebenová lišta 3F 12M",
        designation="L3F-12M",
        manufacturer="OEZ",
        unit="ks",
        on_hand_qty=6,
        unit_cost_czk="320.00",
        power_loss_w="0.40",
        min_stock_qty=2,
    )
    return VersionedBomService(
        wh,
        purchase_decisions_threshold_czk=purchase_decisions_threshold_czk,
    )


def run_demo_dod(*, pdf_out: str | Path | None = None) -> dict[str, Any]:
    """Spustí kompletní ověřovací scénář DoD M-21 nad rozváděčem `RH-2026-021`."""
    svc = build_demo_service()
    case_id = "POL-2026-00210"
    serial = "RH-2026-021"
    bom_id = f"BOM-{serial}"

    # 1. Založení výchozí verze v1 a rezervace v MAIN-101
    v1_created = svc.create_bom_v1(
        bom_id=bom_id,
        case_id=case_id,
        switchboard_serial=serial,
        type_designation="RH-36M-NN-3x400V",
        author_pid=3401,
        change_reason="Výchozí kusovník rozváděče RH-2026-021 pro spis POL-2026-00210",
        items=[
            {"sku": "SKRIN-RH-36M", "quantity": 1, "position": "-A1"},
            {"sku": "VYP-HLAVNI-63A", "quantity": 1, "position": "-QS1"},
            {"sku": "CHRANIC-40A-30MA", "quantity": 2, "position": "-FA1,-FA2"},
            {"sku": "JISTIC-B16-1P", "quantity": 6, "position": "-FB1..-FB6"},
            {"sku": "SVORKOVNICE-PE-N", "quantity": 1, "position": "-X1"},
            {"sku": "LISTA-3F-12M", "quantity": 1, "position": "-W1"},
        ],
    )
    v1_sha_before = v1_created["immutable_snapshot_sha256"]
    res_v1 = svc.check_stock_and_reserve(bom_id=bom_id, version_label="v1", requested_by_pid=3401)

    # 2. Výměna 1 jističe B16/1 -> C20/1 => vznikne v2 při nezměněné historické v1
    v2_created = svc.revise_bom(
        bom_id=bom_id,
        author_pid=3402,
        change_reason="Výměna 1 jističe B16/1 za C20/1 pro větev čerpadla",
        replacements=[
            {
                "old_sku": "JISTIC-B16-1P",
                "new_sku": "JISTIC-C20-1P",
                "quantity": 1,
                "position": "-FB6",
            }
        ],
    )
    v1_after = svc.get_version(bom_id, "v1")
    v1_sha_after = v1_after["immutable_snapshot_sha256"]
    v1_integrity = svc.verify_version_integrity(bom_id, "v1")

    # 3. Přepočet rezervace v MAIN-101 pro v2 + nákupní požadavek pro 3302 + Decisions
    res_v2 = svc.check_stock_and_reserve(bom_id=bom_id, version_label="v2", requested_by_pid=3402)

    # 4. Generování výrobního pasu rozváděče CE (PDF v1.4) pro v2
    passport = svc.generate_ce_passport_pdf(bom_id=bom_id, version_label="v2", output_path=pdf_out)
    pdf_bytes = passport["pdf_bytes"]
    pdf_text_ascii = pdf_bytes.decode("latin1")

    return {
        "status": "ok",
        "module": "polarita_bom_rozvadece",
        "release": RELEASE_TAG,
        "case_id": case_id,
        "switchboard_serial": serial,
        "bom_id": bom_id,
        "warehouse_code": CENTRAL_WAREHOUSE_CODE,
        "v1": {
            "version_label": v1_created["version_label"],
            "v1_sha256": v1_sha_before,
            "v1_sha256_after_v2": v1_sha_after,
            "v1_unchanged": v1_sha_before == v1_sha_after and v1_created == v1_after and v1_integrity["valid"],
            "total_cost_czk": v1_created["cost_summary"]["total_cost_czk"],
            "reservation_id": res_v1["reservation"]["reservation_id"],
            "reservation_status": res_v1["reservation"]["status"],
        },
        "v2": {
            "version_label": v2_created["version_label"],
            "v2_sha256": v2_created["immutable_snapshot_sha256"],
            "parent_version": v2_created["parent_version"],
            "parent_sha256": v2_created["parent_sha256"],
            "author_pid": v2_created["author_pid"],
            "change_reason": v2_created["change_reason"],
            "diff": v2_created["diff_from_parent"],
            "cost_summary": v2_created["cost_summary"],
            "reservation_id": res_v2["reservation"]["reservation_id"],
            "reservation_status": res_v2["reservation"]["status"],
            "previous_reservation_released": res_v2["reservation"]["previous_reservation_released"],
            "shortage_items": res_v2["shortage_items"],
        },
        "purchase_requisition_3302": res_v2["purchase_requisition"],
        "decision_pending": res_v2["decision"],
        "ce_passport": {
            "passport_id": passport["passport_id"],
            "bom_version": passport["bom_version"],
            "bom_sha256": passport["bom_sha256"],
            "passport_sha256": passport["passport_sha256"],
            "pdf_sha256": passport["pdf_sha256"],
            "pdf_size_bytes": passport["pdf_size_bytes"],
            "page_count": passport["page_count"],
            "pdf_header_valid": pdf_bytes.startswith(b"%PDF-1.4"),
            "pdf_contains_v2": "bom_version: v2" in pdf_text_ascii,
            "pdf_contains_replaced_breaker": "C20/1" in pdf_text_ascii and "JISTIC-C20-1P" in pdf_text_ascii,
            "declaration": passport["draft_declaration"],
        },
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Verzované kusovníky rozváděčů (BOM) a výrobní pas CE (krok M-21)."
    )
    parser.add_argument("--demo-dod", action="store_true", help="Spustí kompletní DoD scénář M-21.")
    parser.add_argument("--json", action="store_true", help="Vypíše výstup ve formátu JSON.")
    parser.add_argument("--pdf-out", type=str, default=None, help="Volitelná cesta pro uložení PDF pasu CE.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.demo_dod:
        raise SystemExit("Zadejte --demo-dod (např. --demo-dod --json).")
    result = run_demo_dod(pdf_out=args.pdf_out)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(
            f"M-21 BOM/CE: {result['switchboard_serial']} | "
            f"v1_unchanged={result['v1']['v1_unchanged']} | "
            f"v2_total={result['v2']['cost_summary']['total_cost_czk']} CZK | "
            f"req_3302={result['purchase_requisition_3302']['requisition_id']} | "
            f"pdf_valid={result['ce_passport']['pdf_header_valid']}"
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
