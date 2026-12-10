#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""13týdenní predikce cash-flow a 4 samostatné osy stavu zakázky (krok M-20, Polarita-4.6).

Čistý Python 3.10+ (pouze standardní knihovna, přesná finanční aritmetika v `Decimal`).
Implementuje:
1. `CashFlow13WeekPredictor` — 13týdenní (`T+1` až `T+13`) prediktor cash-flow nad daty
   z `db_erp_lhutnik`:
   - zpracovává počáteční zůstatek, splatné vydané faktury, splatné přijaté faktury
     (respektuje dvoustupňové schvalování z M-19 včetně stavu `odlozit_kvuli_cashflow`),
     pravidelné `MRR` paušály (*Elektro Správa MRR*), měsíční mzdy/odvody a očekávané zálohy;
   - počítá 3 scénáře (`optimisticky`, `zakladni`, `konzervativni`), přičemž pro každý
     týden platí `optimisticky >= zakladni >= konzervativni`;
   - hlídá minimální rezervu jednatele `1001` (`min_reserve_czk`) i pokles pod `0.00 CZK`
     a generuje strukturovaná varování (`RESERVE_BREACH` / `NEGATIVE_CASHFLOW`) s týdnem,
     deficitem a doporučenými kroky pro `3601` (`Eva Kučerová`) a `1001` (`Václav Šercl`);
   - vykreslí SVG/HTML křivku do Kokpitu (`render_cashflow_svg`, `render_cashflow_cockpit_html`).
2. `FourAxisCaseTracker` — 4 nezávislé osy stavu zakázky v `/spisy` (`POL-RRRR-NNNNN`):
   - `obchodni`, `technicka`, `fakturacni`, `revizni_zarucni`;
   - striktní validace stavů (`ValueError` na neplatný stav), auditní log změn,
     filtrování (`filter_cases`) a detekce úniků peněz (`find_unbilled_completed_cases`).
3. CLI (`--demo-dod --json`) pro lokální ověření DoD brány kroku M-20.
"""

from __future__ import annotations

import argparse
import calendar
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import html
import json
import re
import sys
from typing import Any
from zoneinfo import ZoneInfo

VERSION = "3.35"
RELEASE_TAG = "Polarita-4.6"
SOURCE_DATABASE = "db_erp_lhutnik"
PRAGUE_TZ = ZoneInfo("Europe/Prague")

COMPANY_NAME = "Polarita s.r.o."
COMPANY_ICO = "14180324"
COMPANY_DIC = "CZ14180324"

OWNER_FINANCE_PID = "3601"
OWNER_ZAKAZKY_PID = "3405"
OWNER_TECH_PID = "3701"
APPROVER_JEDNATEL_PID = "1001"

CENT = Decimal("0.01")
ZERO = Decimal("0.00")
ONE = Decimal("1.00")
DEFAULT_MIN_RESERVE_CZK = Decimal("250000.00")
HORIZON_WEEKS = 13

CASE_ID_RE = re.compile(r"^POL-\d{4}-\d{5}$")
SCENARIO_ORDER: tuple[str, ...] = ("optimisticky", "zakladni", "konzervativni")

AXIS_ALLOWED_STATES: dict[str, tuple[str, ...]] = {
    "obchodni": (
        "poptavka",
        "nabidka",
        "objednano",
        "smlouva_podepsana",
        "zruseno",
    ),
    "technicka": (
        "ceka_na_material",
        "naplanovano",
        "v_realizaci",
        "dokonceno_technicky",
        "pozastaveno",
    ),
    "fakturacni": (
        "nefakturovano",
        "zaloha_vystavena",
        "castecne_fakturovano",
        "vyfakturovano",
        "uhrazeno",
        "po_splatnosti",
    ),
    "revizni_zarucni": (
        "ceka_na_revizi",
        "revize_se_zavadami",
        "revize_bez_zavad",
        "v_zaruce",
        "po_zaruce",
    ),
}

DEFAULT_AXIS_STATES: dict[str, str] = {
    "obchodni": "poptavka",
    "technicka": "ceka_na_material",
    "fakturacni": "nefakturovano",
    "revizni_zarucni": "ceka_na_revizi",
}

ALLOWED_RECEIVED_INVOICE_STATUSES: frozenset[str] = frozenset({
    "schvalit_k_uhrade",
    "odlozit_kvuli_cashflow",
    "ceka_na_schvaleni",
    "uhrazeno",
    "zamitnuto",
})

ALLOWED_ISSUED_INVOICE_STATUSES: frozenset[str] = frozenset({
    "vystavena",
    "po_splatnosti",
    "castecne_uhrazeno",
    "uhrazeno",
    "storno",
})

PAID_PAYMENT_STATUSES: frozenset[str] = frozenset({
    "paid",
    "uhrazeno",
    "zaplaceno",
    "prepaid",
    "uhrazeno_predem",
    "vyrovnano",
})


def _to_fx_rate(value: Decimal | int | float | str) -> Decimal:
    """Převede směnný kurz měny na kladný konečný `Decimal` bez předčasného ořezu."""
    if isinstance(value, bool):
        raise ValueError("Logická hodnota není platný směnný kurz.")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value).strip().replace(",", "."))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Neplatný směnný kurz: {value!r}") from exc
    if not dec.is_finite() or dec <= Decimal("0"):
        raise ValueError(f"Směnný kurz musí být kladné konečné číslo: {value!r}")
    return dec


def _normalize_currency(currency: str | None) -> str:
    cur = str(currency or "CZK").strip().upper()
    if cur in {"KČ", "KC"}:
        return "CZK"
    return cur or "CZK"


def _to_decimal(value: Decimal | int | float | str, *, allow_negative: bool = False) -> Decimal:
    """Převede vstupní hodnotu na `Decimal` zaokrouhlený na haléře (`ROUND_HALF_UP`)."""
    if isinstance(value, bool):
        raise ValueError("Logická hodnota není platná finanční částka.")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Neplatná finanční částka: {value!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"Finanční částka musí být konečné číslo: {value!r}")
    quantized = dec.quantize(CENT, rounding=ROUND_HALF_UP)
    if not allow_negative and quantized < ZERO:
        raise ValueError(f"Finanční částka nesmí být záporná: {quantized}")
    return quantized


def _to_probability(value: Decimal | int | float | str) -> Decimal:
    """Převede pravděpodobnost konverze do intervalu [0.00, 1.00]."""
    dec = _to_decimal(value, allow_negative=False)
    if dec > ONE:
        raise ValueError(f"Pravděpodobnost musí být v intervalu 0..1, zadáno {dec}")
    return dec


def _fmt_decimal(value: Decimal) -> str:
    """Formátuje `Decimal` na přesný řetězec se 2 desetinnými místy."""
    return f"{value.quantize(CENT, rounding=ROUND_HALF_UP):.2f}"


def _fmt_czk(value: Decimal) -> str:
    """Formátuje částku v CZK s oddělovači tisíců pro lidsky čitelný výpis a HTML."""
    q = value.quantize(CENT, rounding=ROUND_HALF_UP)
    sign = "-" if q < ZERO else ""
    whole, frac = f"{abs(q):.2f}".split(".")
    grouped = f"{int(whole):,}".replace(",", " ")
    return f"{sign}{grouped},{frac} Kč"


def _parse_date(value: date | datetime | str) -> date:
    """Normalizuje datum z `date`, `datetime` nebo ISO řetězce `YYYY-MM-DD`."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return date.fromisoformat(value.strip()[:10])
    raise ValueError(f"Neplatné datum: {value!r}")


def _validate_case_id(case_id: str) -> str:
    """Ověří formát identifikátoru spisu `POL-RRRR-NNNNN`."""
    if not isinstance(case_id, str) or not CASE_ID_RE.match(case_id):
        raise ValueError(f"Neplatné ID spisu {case_id!r}, očekáván formát POL-RRRR-NNNNN.")
    return case_id


def _month_clamped_date(year: int, month: int, day: int) -> date:
    """Vrátí datum v daném měsíci s bezpečným ořezem dne na délku měsíce."""
    if day < 1:
        raise ValueError(f"Den v měsíci musí být >= 1, zadáno {day}")
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(day, last_day))


def _iter_months_covering(start_date: date, end_date: date) -> list[tuple[int, int]]:
    """Vrátí seřazený seznam `(rok, měsíc)` pokrývající interval `[start_date, end_date]`."""
    months: list[tuple[int, int]] = []
    year, month = start_date.year, start_date.month
    while (year, month) <= (end_date.year, end_date.month):
        months.append((year, month))
        if month == 12:
            year += 1
            month = 1
        else:
            month += 1
    return months


# ---------------------------------------------------------------------------
# Část 1: 13týdenní prediktor cash-flow (`CashFlow13WeekPredictor`)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class IssuedInvoice:
    """Vydaná faktura z `db_erp_lhutnik` (očekávané inkaso)."""

    invoice_id: str
    case_id: str
    client_name: str
    due_date: date
    amount_czk: Decimal
    paid_czk: Decimal = ZERO
    status: str = "vystavena"
    currency: str = "CZK"
    fx_rate_czk: Decimal | None = None
    original_amount: Decimal | None = None
    paid_at: date | None = None
    is_paid: bool = False
    payment_status: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "due_date", _parse_date(self.due_date))
        cur = _normalize_currency(self.currency)
        object.__setattr__(self, "currency", cur)
        rate = _to_fx_rate(self.fx_rate_czk) if self.fx_rate_czk is not None else None
        object.__setattr__(self, "fx_rate_czk", rate)
        if self.original_amount is not None:
            orig = _to_decimal(self.original_amount)
            object.__setattr__(self, "original_amount", orig)
            if cur == "CZK":
                eff_amount = orig
            else:
                if rate is None:
                    raise ValueError(f"Chybí směnný kurz (fx_rate_czk) pro vydanou fakturu {self.invoice_id} v měně {cur}.")
                eff_amount = (orig * rate).quantize(CENT, rounding=ROUND_HALF_UP)
        else:
            raw_amt = _to_decimal(self.amount_czk)
            if cur != "CZK":
                if rate is None:
                    raise ValueError(f"Chybí směnný kurz (fx_rate_czk) pro vydanou fakturu {self.invoice_id} v měně {cur}.")
                object.__setattr__(self, "original_amount", raw_amt)
                eff_amount = (raw_amt * rate).quantize(CENT, rounding=ROUND_HALF_UP)
            else:
                eff_amount = raw_amt
        object.__setattr__(self, "amount_czk", eff_amount)
        object.__setattr__(self, "paid_czk", _to_decimal(self.paid_czk))
        if self.status not in ALLOWED_ISSUED_INVOICE_STATUSES:
            raise ValueError(f"Neplatný stav vydané faktury {self.invoice_id}: {self.status!r}")
        parsed_paid_at = _parse_date(self.paid_at) if self.paid_at not in (None, "") else None
        object.__setattr__(self, "paid_at", parsed_paid_at)
        norm_pay_st = str(self.payment_status or "").strip().lower()
        object.__setattr__(self, "payment_status", norm_pay_st)
        eff_paid = bool(self.is_paid) or parsed_paid_at is not None or norm_pay_st in PAID_PAYMENT_STATUSES or self.status == "uhrazeno"
        object.__setattr__(self, "is_paid", eff_paid)

    @property
    def remaining_czk(self) -> Decimal:
        """Neuhrazená částka k inkasu."""
        if self.is_paid or self.paid_at is not None or self.status in {"uhrazeno", "storno"}:
            return ZERO
        return max(ZERO, (self.amount_czk - self.paid_czk).quantize(CENT, rounding=ROUND_HALF_UP))


@dataclass(frozen=True)
class ReceivedInvoice:
    """Přijatá faktura z `db_erp_lhutnik` s napojením na dvoustupňové stavy M-19."""

    invoice_id: str
    supplier_name: str
    due_date: date
    amount_czk: Decimal
    paid_czk: Decimal = ZERO
    approval_status: str = "schvalit_k_uhrade"
    defer_until: date | None = None
    currency: str = "CZK"
    fx_rate_czk: Decimal | None = None
    original_amount: Decimal | None = None
    paid_at: date | None = None
    is_paid: bool = False
    payment_status: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "due_date", _parse_date(self.due_date))
        cur = _normalize_currency(self.currency)
        object.__setattr__(self, "currency", cur)
        rate = _to_fx_rate(self.fx_rate_czk) if self.fx_rate_czk is not None else None
        object.__setattr__(self, "fx_rate_czk", rate)
        if self.original_amount is not None:
            orig = _to_decimal(self.original_amount)
            object.__setattr__(self, "original_amount", orig)
            if cur == "CZK":
                eff_amount = orig
            else:
                if rate is None:
                    raise ValueError(f"Chybí směnný kurz (fx_rate_czk) pro přijatou fakturu {self.invoice_id} v měně {cur}.")
                eff_amount = (orig * rate).quantize(CENT, rounding=ROUND_HALF_UP)
        else:
            raw_amt = _to_decimal(self.amount_czk)
            if cur != "CZK":
                if rate is None:
                    raise ValueError(f"Chybí směnný kurz (fx_rate_czk) pro přijatou fakturu {self.invoice_id} v měně {cur}.")
                object.__setattr__(self, "original_amount", raw_amt)
                eff_amount = (raw_amt * rate).quantize(CENT, rounding=ROUND_HALF_UP)
            else:
                eff_amount = raw_amt
        object.__setattr__(self, "amount_czk", eff_amount)
        object.__setattr__(self, "paid_czk", _to_decimal(self.paid_czk))
        if self.approval_status not in ALLOWED_RECEIVED_INVOICE_STATUSES:
            raise ValueError(
                f"Neplatný stav přijaté faktury {self.invoice_id}: {self.approval_status!r}"
            )
        if self.defer_until is not None:
            object.__setattr__(self, "defer_until", _parse_date(self.defer_until))
        parsed_paid_at = _parse_date(self.paid_at) if self.paid_at not in (None, "") else None
        object.__setattr__(self, "paid_at", parsed_paid_at)
        norm_pay_st = str(self.payment_status or "").strip().lower()
        object.__setattr__(self, "payment_status", norm_pay_st)
        eff_paid = (
            bool(self.is_paid)
            or parsed_paid_at is not None
            or norm_pay_st in PAID_PAYMENT_STATUSES
            or self.approval_status == "uhrazeno"
        )
        object.__setattr__(self, "is_paid", eff_paid)

    @property
    def remaining_czk(self) -> Decimal:
        """Zbývající částka k úhradě (již uhrazené doklady vrací vždy 0.00 CZK)."""
        if self.is_paid or self.paid_at is not None or self.approval_status in {"uhrazeno", "zamitnuto"}:
            return ZERO
        return max(ZERO, (self.amount_czk - self.paid_czk).quantize(CENT, rounding=ROUND_HALF_UP))


@dataclass(frozen=True)
class MrrContract:
    """Pravidelný měsíční MRR paušál (*Elektro Správa MRR*)."""

    contract_id: str
    client_name: str
    monthly_amount_czk: Decimal
    billing_day: int = 1
    tariff_name: str = "Elektro Správa MRR"
    active: bool = True
    start_date: date | None = None
    end_date: date | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "monthly_amount_czk", _to_decimal(self.monthly_amount_czk))
        if not (1 <= self.billing_day <= 31):
            raise ValueError(f"billing_day musí být 1..31, zadáno {self.billing_day}")
        if self.start_date is not None:
            object.__setattr__(self, "start_date", _parse_date(self.start_date))
        if self.end_date is not None:
            object.__setattr__(self, "end_date", _parse_date(self.end_date))


@dataclass(frozen=True)
class PayrollObligation:
    """Měsíční nebo jednorázový mzdový závazek (mzdy a odvody)."""

    obligation_id: str
    label: str
    amount_czk: Decimal
    pay_day: int | None = None
    due_date: date | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "amount_czk", _to_decimal(self.amount_czk))
        if self.pay_day is None and self.due_date is None:
            raise ValueError(f"Mzdový závazek {self.obligation_id} musí mít `pay_day` nebo `due_date`.")
        if self.pay_day is not None and not (1 <= self.pay_day <= 31):
            raise ValueError(f"pay_day musí být 1..31, zadáno {self.pay_day}")
        if self.due_date is not None:
            object.__setattr__(self, "due_date", _parse_date(self.due_date))


@dataclass(frozen=True)
class ExpectedDeposit:
    """Očekávaná záloha zakázky s pravděpodobností konverze."""

    deposit_id: str
    case_id: str
    client_name: str
    expected_date: date
    amount_czk: Decimal
    conversion_probability: Decimal = Decimal("0.75")

    def __post_init__(self) -> None:
        object.__setattr__(self, "expected_date", _parse_date(self.expected_date))
        object.__setattr__(self, "amount_czk", _to_decimal(self.amount_czk))
        object.__setattr__(
            self,
            "conversion_probability",
            _to_probability(self.conversion_probability),
        )


@dataclass(frozen=True)
class CashFlowDataset:
    """Vstupní datová sada pro 13týdenní prediktor nad `db_erp_lhutnik`."""

    opening_balance_czk: Decimal
    min_reserve_czk: Decimal = DEFAULT_MIN_RESERVE_CZK
    issued_invoices: tuple[IssuedInvoice, ...] = ()
    received_invoices: tuple[ReceivedInvoice, ...] = ()
    mrr_contracts: tuple[MrrContract, ...] = ()
    payroll_obligations: tuple[PayrollObligation, ...] = ()
    expected_deposits: tuple[ExpectedDeposit, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "opening_balance_czk",
            _to_decimal(self.opening_balance_czk, allow_negative=True),
        )
        object.__setattr__(self, "min_reserve_czk", _to_decimal(self.min_reserve_czk))
        object.__setattr__(self, "issued_invoices", tuple(self.issued_invoices))
        object.__setattr__(self, "received_invoices", tuple(self.received_invoices))
        object.__setattr__(self, "mrr_contracts", tuple(self.mrr_contracts))
        object.__setattr__(self, "payroll_obligations", tuple(self.payroll_obligations))
        object.__setattr__(self, "expected_deposits", tuple(self.expected_deposits))

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> CashFlowDataset:
        """Vytvoří dataset ze slovníku (např. výpisu z `db_erp_lhutnik`)."""
        return cls(
            opening_balance_czk=_to_decimal(payload["opening_balance_czk"], allow_negative=True),
            min_reserve_czk=_to_decimal(payload.get("min_reserve_czk", DEFAULT_MIN_RESERVE_CZK)),
            issued_invoices=tuple(IssuedInvoice(**row) for row in payload.get("issued_invoices", ())),
            received_invoices=tuple(ReceivedInvoice(**row) for row in payload.get("received_invoices", ())),
            mrr_contracts=tuple(MrrContract(**row) for row in payload.get("mrr_contracts", ())),
            payroll_obligations=tuple(PayrollObligation(**row) for row in payload.get("payroll_obligations", ())),
            expected_deposits=tuple(ExpectedDeposit(**row) for row in payload.get("expected_deposits", ())),
        )


@dataclass(frozen=True)
class ScenarioConfig:
    """Parametry scénáře zajišťující invariant `optimisticky >= zakladni >= konzervativni`."""

    name: str
    label: str
    invoice_shift_days: int
    invoice_rate: Decimal
    mrr_shift_days: int
    mrr_rate: Decimal
    deposit_shift_days: int
    deposit_multiplier: Decimal
    outflow_shift_days: int = 0


SCENARIO_CONFIGS: dict[str, ScenarioConfig] = {
    "optimisticky": ScenarioConfig(
        name="optimisticky",
        label="Optimistický (včasné inkaso + vyšší konverze záloh)",
        invoice_shift_days=-3,
        invoice_rate=Decimal("1.00"),
        mrr_shift_days=0,
        mrr_rate=Decimal("1.00"),
        deposit_shift_days=-3,
        deposit_multiplier=Decimal("1.25"),
    ),
    "zakladni": ScenarioConfig(
        name="zakladni",
        label="Základní (očekávaný průběh)",
        invoice_shift_days=0,
        invoice_rate=Decimal("1.00"),
        mrr_shift_days=0,
        mrr_rate=Decimal("1.00"),
        deposit_shift_days=0,
        deposit_multiplier=Decimal("1.00"),
    ),
    "konzervativni": ScenarioConfig(
        name="konzervativni",
        label="Konzervativní (zpoždění inkas o +14 d a nižší zálohy)",
        invoice_shift_days=14,
        invoice_rate=Decimal("1.00"),
        mrr_shift_days=14,
        mrr_rate=Decimal("1.00"),
        deposit_shift_days=14,
        deposit_multiplier=Decimal("0.50"),
    ),
}


@dataclass(frozen=True)
class WeekForecast:
    """Týdenní řádek 13týdenní predikce cash-flow."""

    week_index: int
    week_label: str
    week_start: date
    week_end: date
    opening_balance_czk: Decimal
    inflow_invoices_czk: Decimal
    inflow_mrr_czk: Decimal
    inflow_deposits_czk: Decimal
    total_inflow_czk: Decimal
    outflow_invoices_czk: Decimal
    outflow_payroll_czk: Decimal
    total_outflow_czk: Decimal
    net_cashflow_czk: Decimal
    closing_balance_czk: Decimal
    below_reserve: bool
    is_negative: bool
    reserve_deficit_czk: Decimal

    def to_dict(self) -> dict[str, Any]:
        return {
            "week_index": self.week_index,
            "week_label": self.week_label,
            "week_start": self.week_start.isoformat(),
            "week_end": self.week_end.isoformat(),
            "opening_balance_czk": _fmt_decimal(self.opening_balance_czk),
            "inflow_invoices_czk": _fmt_decimal(self.inflow_invoices_czk),
            "inflow_mrr_czk": _fmt_decimal(self.inflow_mrr_czk),
            "inflow_deposits_czk": _fmt_decimal(self.inflow_deposits_czk),
            "total_inflow_czk": _fmt_decimal(self.total_inflow_czk),
            "outflow_invoices_czk": _fmt_decimal(self.outflow_invoices_czk),
            "outflow_payroll_czk": _fmt_decimal(self.outflow_payroll_czk),
            "total_outflow_czk": _fmt_decimal(self.total_outflow_czk),
            "net_cashflow_czk": _fmt_decimal(self.net_cashflow_czk),
            "closing_balance_czk": _fmt_decimal(self.closing_balance_czk),
            "below_reserve": self.below_reserve,
            "is_negative": self.is_negative,
            "reserve_deficit_czk": _fmt_decimal(self.reserve_deficit_czk),
        }


@dataclass(frozen=True)
class CashFlowWarning:
    """Strukturované varování při prolomení rezervy `1001` nebo záporném zůstatku."""

    code: str
    severity: str
    scenario: str
    week_index: int
    week_label: str
    week_start: date
    week_end: date
    closing_balance_czk: Decimal
    threshold_czk: Decimal
    deficit_czk: Decimal
    actions_for_3601: tuple[str, ...]
    actions_for_1001: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "scenario": self.scenario,
            "week_index": self.week_index,
            "week_label": self.week_label,
            "week_start": self.week_start.isoformat(),
            "week_end": self.week_end.isoformat(),
            "closing_balance_czk": _fmt_decimal(self.closing_balance_czk),
            "threshold_czk": _fmt_decimal(self.threshold_czk),
            "deficit_czk": _fmt_decimal(self.deficit_czk),
            "actions_for_3601": list(self.actions_for_3601),
            "actions_for_1001": list(self.actions_for_1001),
        }


@dataclass(frozen=True)
class ScenarioForecast:
    """Kompletní 13týdenní průběh jednoho scénáře."""

    scenario: str
    label: str
    weeks: tuple[WeekForecast, ...]
    total_inflow_czk: Decimal
    total_outflow_czk: Decimal
    ending_balance_czk: Decimal
    min_balance_czk: Decimal
    min_balance_week: str
    reserve_breach_weeks: tuple[str, ...]
    negative_weeks: tuple[str, ...]
    warnings: tuple[CashFlowWarning, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario": self.scenario,
            "label": self.label,
            "weeks": [w.to_dict() for w in self.weeks],
            "total_inflow_czk": _fmt_decimal(self.total_inflow_czk),
            "total_outflow_czk": _fmt_decimal(self.total_outflow_czk),
            "ending_balance_czk": _fmt_decimal(self.ending_balance_czk),
            "min_balance_czk": _fmt_decimal(self.min_balance_czk),
            "min_balance_week": self.min_balance_week,
            "reserve_breach_weeks": list(self.reserve_breach_weeks),
            "negative_weeks": list(self.negative_weeks),
            "warnings": [w.to_dict() for w in self.warnings],
        }


@dataclass(frozen=True)
class CashFlowPrediction:
    """Souhrnný výstup 13týdenního prediktoru pro všechny 3 scénáře."""

    source_database: str
    horizon_start: date
    horizon_end: date
    opening_balance_czk: Decimal
    min_reserve_czk: Decimal
    deferred_payables_czk: Decimal
    deferred_invoice_ids: tuple[str, ...]
    scenarios: dict[str, ScenarioForecast]
    all_warnings: tuple[CashFlowWarning, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_database": self.source_database,
            "horizon_start": self.horizon_start.isoformat(),
            "horizon_end": self.horizon_end.isoformat(),
            "opening_balance_czk": _fmt_decimal(self.opening_balance_czk),
            "min_reserve_czk": _fmt_decimal(self.min_reserve_czk),
            "deferred_payables_czk": _fmt_decimal(self.deferred_payables_czk),
            "deferred_invoice_ids": list(self.deferred_invoice_ids),
            "scenarios": {name: self.scenarios[name].to_dict() for name in SCENARIO_ORDER},
            "all_warnings": [w.to_dict() for w in self.all_warnings],
        }


class CashFlow13WeekPredictor:
    """13týdenní prediktor cash-flow nad daty z `db_erp_lhutnik`."""

    def __init__(self, dataset: CashFlowDataset) -> None:
        self.dataset = dataset

    @classmethod
    def from_erp_payload(cls, payload: Mapping[str, Any]) -> CashFlow13WeekPredictor:
        """Sestaví prediktor přímo ze struktury vyčtené z `db_erp_lhutnik`."""
        return cls(CashFlowDataset.from_mapping(payload))

    @staticmethod
    def _week_index_for_date(effective_date: date, horizon_start: date, horizon_end: date) -> int | None:
        """Namapuje datum do týdne `1..13`; položky po horizontu vrací `None`."""
        if effective_date > horizon_end:
            return None
        if effective_date <= horizon_start:
            return 1
        return ((effective_date - horizon_start).days // 7) + 1

    def _expand_mrr_events(
        self,
        horizon_start: date,
        horizon_end: date,
    ) -> list[tuple[date, Decimal]]:
        """Rozvine aktivní MRR paušály do konkrétních dat splatnosti v horizontu."""
        events: list[tuple[date, Decimal]] = []
        for contract in self.dataset.mrr_contracts:
            if not contract.active or contract.monthly_amount_czk <= ZERO:
                continue
            for year, month in _iter_months_covering(horizon_start, horizon_end):
                occ_date = _month_clamped_date(year, month, contract.billing_day)
                if occ_date < horizon_start or occ_date > horizon_end:
                    continue
                if contract.start_date is not None and occ_date < contract.start_date:
                    continue
                if contract.end_date is not None and occ_date > contract.end_date:
                    continue
                events.append((occ_date, contract.monthly_amount_czk))
        return events

    def _expand_payroll_events(
        self,
        horizon_start: date,
        horizon_end: date,
    ) -> list[tuple[date, Decimal]]:
        """Rozvine měsíční i jednorázové mzdové závazky do dat výplat v horizontu."""
        events: list[tuple[date, Decimal]] = []
        for item in self.dataset.payroll_obligations:
            if item.amount_czk <= ZERO:
                continue
            if item.due_date is not None:
                if horizon_start <= item.due_date <= horizon_end:
                    events.append((item.due_date, item.amount_czk))
                continue
            assert item.pay_day is not None
            for year, month in _iter_months_covering(horizon_start, horizon_end):
                occ_date = _month_clamped_date(year, month, item.pay_day)
                if horizon_start <= occ_date <= horizon_end:
                    events.append((occ_date, item.amount_czk))
        return events

    def _collect_deferred_summary(self) -> tuple[Decimal, tuple[str, ...]]:
        """Spočítá celkovou částku a seznam ID faktur ve stavu `odlozit_kvuli_cashflow`."""
        total = ZERO
        ids: list[str] = []
        for inv in self.dataset.received_invoices:
            if inv.approval_status == "odlozit_kvuli_cashflow" and inv.remaining_czk > ZERO:
                total = (total + inv.remaining_czk).quantize(CENT, rounding=ROUND_HALF_UP)
                ids.append(inv.invoice_id)
        return total, tuple(sorted(ids))

    def _build_warnings(self, scenario_name: str, weeks: Sequence[WeekForecast]) -> list[CashFlowWarning]:
        """Vygeneruje varování `RESERVE_BREACH` a `NEGATIVE_CASHFLOW` s kroky pro 3601 a 1001."""
        warnings: list[CashFlowWarning] = []
        min_reserve = self.dataset.min_reserve_czk
        for week in weeks:
            if week.below_reserve:
                deficit_reserve = (min_reserve - week.closing_balance_czk).quantize(CENT, rounding=ROUND_HALF_UP)
                actions_3601 = (
                    f"3601 (Eva Kučerová): urychlit fakturaci rozpracovaných zakázek před {week.week_label} "
                    "a odeslat upomínky faktur po splatnosti.",
                    "3601 (Eva Kučerová): připravit pro jednatele 1001 v Decisions návrh vybraných přijatých "
                    "faktur ke značce odlozit_kvuli_cashflow.",
                )
                actions_1001 = (
                    f"1001 (Václav Šercl): schválit odklad zbytných plateb v týdnu {week.week_label} "
                    f"(deficit rezervy {_fmt_czk(deficit_reserve)}).",
                    "1001 (Václav Šercl): vyhodnotit aktivaci provozního kontokorentu nebo zálohové fakturace.",
                )
                warnings.append(
                    CashFlowWarning(
                        code="RESERVE_BREACH",
                        severity="CRITICAL" if week.is_negative else "WARNING",
                        scenario=scenario_name,
                        week_index=week.week_index,
                        week_label=week.week_label,
                        week_start=week.week_start,
                        week_end=week.week_end,
                        closing_balance_czk=week.closing_balance_czk,
                        threshold_czk=min_reserve,
                        deficit_czk=deficit_reserve,
                        actions_for_3601=actions_3601,
                        actions_for_1001=actions_1001,
                    )
                )
            if week.is_negative:
                deficit_zero = abs(week.closing_balance_czk).quantize(CENT, rounding=ROUND_HALF_UP)
                warnings.append(
                    CashFlowWarning(
                        code="NEGATIVE_CASHFLOW",
                        severity="CRITICAL",
                        scenario=scenario_name,
                        week_index=week.week_index,
                        week_label=week.week_label,
                        week_start=week.week_start,
                        week_end=week.week_end,
                        closing_balance_czk=week.closing_balance_czk,
                        threshold_czk=ZERO,
                        deficit_czk=deficit_zero,
                        actions_for_3601=(
                            f"3601 (Eva Kučerová): okamžitě zastavit nepovinné platby před {week.week_label} "
                            "a vyžádat zálohy od odběratelů.",
                        ),
                        actions_for_1001=(
                            f"1001 (Václav Šercl): KRITICKÝ SCHODEK {_fmt_czk(deficit_zero)} v {week.week_label} "
                            "— zajistit překlenovací financování nebo odklad dodavatelů.",
                        ),
                    )
                )
        return warnings

    def _simulate_scenario(
        self,
        cfg: ScenarioConfig,
        horizon_start: date,
        horizon_end: date,
        mrr_events: Sequence[tuple[date, Decimal]],
        payroll_events: Sequence[tuple[date, Decimal]],
    ) -> ScenarioForecast:
        """Spočítá 13 týdnů cash-flow pro jeden parametrizovaný scénář."""
        buckets: dict[int, dict[str, Decimal]] = {
            w: {
                "inflow_invoices": ZERO,
                "inflow_mrr": ZERO,
                "inflow_deposits": ZERO,
                "outflow_invoices": ZERO,
                "outflow_payroll": ZERO,
            }
            for w in range(1, HORIZON_WEEKS + 1)
        }

        def add_flow(target_date: date, key: str, amount: Decimal) -> None:
            if amount <= ZERO:
                return
            week_idx = self._week_index_for_date(target_date, horizon_start, horizon_end)
            if week_idx is not None:
                buckets[week_idx][key] = (buckets[week_idx][key] + amount).quantize(CENT, rounding=ROUND_HALF_UP)

        # 1. Vydané faktury (inkasa)
        for inv in self.dataset.issued_invoices:
            rem = inv.remaining_czk
            if rem <= ZERO:
                continue
            eff_date = inv.due_date + timedelta(days=cfg.invoice_shift_days)
            amount = (rem * cfg.invoice_rate).quantize(CENT, rounding=ROUND_HALF_UP)
            add_flow(eff_date, "inflow_invoices", amount)

        # 2. Pravidelné MRR paušály (Elektro Správa MRR)
        for mrr_date, mrr_amount in mrr_events:
            eff_date = mrr_date + timedelta(days=cfg.mrr_shift_days)
            amount = (mrr_amount * cfg.mrr_rate).quantize(CENT, rounding=ROUND_HALF_UP)
            add_flow(eff_date, "inflow_mrr", amount)

        # 3. Očekávané zálohy zakázek (řízená konverze dle scénáře)
        for dep in self.dataset.expected_deposits:
            if dep.amount_czk <= ZERO or dep.expected_date < horizon_start:
                continue
            eff_prob = min(ONE, (dep.conversion_probability * cfg.deposit_multiplier).quantize(CENT, rounding=ROUND_HALF_UP))
            eff_date = dep.expected_date + timedelta(days=cfg.deposit_shift_days)
            amount = (dep.amount_czk * eff_prob).quantize(CENT, rounding=ROUND_HALF_UP)
            add_flow(eff_date, "inflow_deposits", amount)

        # 4. Přijaté faktury (respektuje stav `odlozit_kvuli_cashflow` z M-19, kurz i stav úhrady)
        for r_inv in self.dataset.received_invoices:
            if r_inv.is_paid or r_inv.paid_at is not None:
                continue
            rem = r_inv.remaining_czk
            if rem <= ZERO:
                continue
            if r_inv.approval_status == "odlozit_kvuli_cashflow":
                if r_inv.defer_until is None:
                    continue
                target_date = r_inv.defer_until + timedelta(days=cfg.outflow_shift_days)
            else:
                target_date = r_inv.due_date + timedelta(days=cfg.outflow_shift_days)
            add_flow(target_date, "outflow_invoices", rem)

        # 5. Mzdy a odvody
        for pay_date, pay_amount in payroll_events:
            add_flow(pay_date + timedelta(days=cfg.outflow_shift_days), "outflow_payroll", pay_amount)

        weeks: list[WeekForecast] = []
        running_balance = self.dataset.opening_balance_czk
        total_inflow = ZERO
        total_outflow = ZERO

        for w in range(1, HORIZON_WEEKS + 1):
            w_start = horizon_start + timedelta(days=(w - 1) * 7)
            w_end = w_start + timedelta(days=6)
            b = buckets[w]
            w_in = (b["inflow_invoices"] + b["inflow_mrr"] + b["inflow_deposits"]).quantize(CENT, rounding=ROUND_HALF_UP)
            w_out = (b["outflow_invoices"] + b["outflow_payroll"]).quantize(CENT, rounding=ROUND_HALF_UP)
            net = (w_in - w_out).quantize(CENT, rounding=ROUND_HALF_UP)
            closing = (running_balance + net).quantize(CENT, rounding=ROUND_HALF_UP)
            below_reserve = closing < self.dataset.min_reserve_czk
            is_negative = closing < ZERO
            reserve_deficit = (
                (self.dataset.min_reserve_czk - closing).quantize(CENT, rounding=ROUND_HALF_UP)
                if below_reserve
                else ZERO
            )
            weeks.append(
                WeekForecast(
                    week_index=w,
                    week_label=f"T+{w}",
                    week_start=w_start,
                    week_end=w_end,
                    opening_balance_czk=running_balance,
                    inflow_invoices_czk=b["inflow_invoices"],
                    inflow_mrr_czk=b["inflow_mrr"],
                    inflow_deposits_czk=b["inflow_deposits"],
                    total_inflow_czk=w_in,
                    outflow_invoices_czk=b["outflow_invoices"],
                    outflow_payroll_czk=b["outflow_payroll"],
                    total_outflow_czk=w_out,
                    net_cashflow_czk=net,
                    closing_balance_czk=closing,
                    below_reserve=below_reserve,
                    is_negative=is_negative,
                    reserve_deficit_czk=reserve_deficit,
                )
            )
            running_balance = closing
            total_inflow = (total_inflow + w_in).quantize(CENT, rounding=ROUND_HALF_UP)
            total_outflow = (total_outflow + w_out).quantize(CENT, rounding=ROUND_HALF_UP)

        min_week = min(weeks, key=lambda item: (item.closing_balance_czk, item.week_index))
        warnings = tuple(self._build_warnings(cfg.name, weeks))
        return ScenarioForecast(
            scenario=cfg.name,
            label=cfg.label,
            weeks=tuple(weeks),
            total_inflow_czk=total_inflow,
            total_outflow_czk=total_outflow,
            ending_balance_czk=weeks[-1].closing_balance_czk,
            min_balance_czk=min_week.closing_balance_czk,
            min_balance_week=min_week.week_label,
            reserve_breach_weeks=tuple(w.week_label for w in weeks if w.below_reserve),
            negative_weeks=tuple(w.week_label for w in weeks if w.is_negative),
            warnings=warnings,
        )

    def predict(self, horizon_start: date | datetime | str | None = None) -> CashFlowPrediction:
        """Vypočítá 13týdenní predikci cash-flow pro všechny 3 scénáře."""
        start_d = _parse_date(horizon_start) if horizon_start is not None else datetime.now(PRAGUE_TZ).date()
        end_d = start_d + timedelta(days=(HORIZON_WEEKS * 7) - 1)
        mrr_events = self._expand_mrr_events(start_d, end_d)
        payroll_events = self._expand_payroll_events(start_d, end_d)
        deferred_total, deferred_ids = self._collect_deferred_summary()

        scenarios: dict[str, ScenarioForecast] = {}
        all_warnings: list[CashFlowWarning] = []
        for name in SCENARIO_ORDER:
            forecast = self._simulate_scenario(
                SCENARIO_CONFIGS[name],
                start_d,
                end_d,
                mrr_events,
                payroll_events,
            )
            scenarios[name] = forecast
            all_warnings.extend(forecast.warnings)

        return CashFlowPrediction(
            source_database=SOURCE_DATABASE,
            horizon_start=start_d,
            horizon_end=end_d,
            opening_balance_czk=self.dataset.opening_balance_czk,
            min_reserve_czk=self.dataset.min_reserve_czk,
            deferred_payables_czk=deferred_total,
            deferred_invoice_ids=deferred_ids,
            scenarios=scenarios,
            all_warnings=tuple(all_warnings),
        )


# ---------------------------------------------------------------------------
# Část 2: SVG / HTML vizualizace pro Kokpit
# ---------------------------------------------------------------------------

def render_cashflow_svg(prediction: CashFlowPrediction, *, width: int = 920, height: int = 360) -> str:
    """Vygeneruje čisté inline SVG křivek cash-flow (`T+1`..`T+13`) a rezervy `1001`."""
    if width <= 0 or height <= 0:
        raise ValueError(f"Rozměry SVG musí být kladné (width={width}, height={height}).")
    pad_left = 88
    pad_right = 28
    pad_top = 34
    pad_bottom = 52
    plot_w = width - pad_left - pad_right
    plot_h = height - pad_top - pad_bottom

    values: list[Decimal] = [prediction.min_reserve_czk, ZERO]
    for name in SCENARIO_ORDER:
        for week in prediction.scenarios[name].weeks:
            values.append(week.closing_balance_czk)

    raw_min = min(values)
    raw_max = max(values)
    span = raw_max - raw_min
    if span <= ZERO:
        span = Decimal("100000.00")
    pad_val = (span * Decimal("0.10")).quantize(CENT, rounding=ROUND_HALF_UP)
    y_min = raw_min - pad_val
    y_max = raw_max + pad_val
    y_span = float(y_max - y_min)

    def x_for_idx(idx: int) -> float:
        return pad_left + (idx / max(1, HORIZON_WEEKS - 1)) * plot_w

    def y_for_val(val: Decimal) -> float:
        ratio = float(val - y_min) / y_span
        return pad_top + (1.0 - ratio) * plot_h

    parts: list[str] = [
        f'<svg viewBox="0 0 {width} {height}" width="100%" height="{height}" '
        f'role="img" aria-label="13týdenní predikce cash-flow Polarita" '
        f'xmlns="http://www.w3.org/2000/svg" style="background:#0f172a;border-radius:10px;">',
    ]

    # Horizontální mřížka a popisky osy Y
    for step in range(5):
        frac = Decimal(step) / Decimal(4)
        grid_val = (y_min + (y_max - y_min) * frac).quantize(CENT, rounding=ROUND_HALF_UP)
        gy = y_for_val(grid_val)
        parts.append(
            f'<line x1="{pad_left}" y1="{gy:.1f}" x2="{width - pad_right}" y2="{gy:.1f}" '
            f'stroke="#1e293b" stroke-width="1" />'
        )
        parts.append(
            f'<text x="{pad_left - 8}" y="{gy + 4:.1f}" text-anchor="end" '
            f'fill="#94a3b8" font-size="11" font-family="monospace">'
            f'{html.escape(_fmt_czk(grid_val))}</text>'
        )

    # Hranice 0 Kč a minimální rezervy 1001
    zero_y = y_for_val(ZERO)
    parts.append(
        f'<line x1="{pad_left}" y1="{zero_y:.1f}" x2="{width - pad_right}" y2="{zero_y:.1f}" '
        f'stroke="#475569" stroke-width="1.2" stroke-dasharray="3,3" />'
    )
    reserve_y = y_for_val(prediction.min_reserve_czk)
    parts.append(
        f'<line x1="{pad_left}" y1="{reserve_y:.1f}" x2="{width - pad_right}" y2="{reserve_y:.1f}" '
        f'stroke="#f59e0b" stroke-width="1.8" stroke-dasharray="6,4" />'
    )
    parts.append(
        f'<text x="{width - pad_right - 4}" y="{reserve_y - 6:.1f}" text-anchor="end" '
        f'fill="#fbbf24" font-size="11" font-family="sans-serif">'
        f'Rezerva 1001: {html.escape(_fmt_czk(prediction.min_reserve_czk))}</text>'
    )

    # Popisky osy X (T+1 .. T+13)
    for idx in range(HORIZON_WEEKS):
        px = x_for_idx(idx)
        parts.append(
            f'<text x="{px:.1f}" y="{height - 20}" text-anchor="middle" '
            f'fill="#cbd5e1" font-size="11" font-family="monospace">T+{idx + 1}</text>'
        )

    # Křivky jednotlivých scénářů
    colors = {
        "optimisticky": "#22c55e",
        "zakladni": "#38bdf8",
        "konzervativni": "#ef4444",
    }
    for name in SCENARIO_ORDER:
        forecast = prediction.scenarios[name]
        pts = [
            f"{x_for_idx(i):.1f},{y_for_val(w.closing_balance_czk):.1f}"
            for i, w in enumerate(forecast.weeks)
        ]
        stroke = colors[name]
        parts.append(
            f'<polyline fill="none" stroke="{stroke}" stroke-width="2.6" '
            f'points="{" ".join(pts)}" />'
        )
        for i, week in enumerate(forecast.weeks):
            cx = x_for_idx(i)
            cy = y_for_val(week.closing_balance_czk)
            dot_fill = "#dc2626" if week.below_reserve else stroke
            dot_r = 4.5 if week.below_reserve else 3.0
            parts.append(
                f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{dot_r}" fill="{dot_fill}" '
                f'stroke="#0f172a" stroke-width="1.2">'
                f'<title>{html.escape(name)} {html.escape(week.week_label)}: {html.escape(_fmt_czk(week.closing_balance_czk))}</title>'
                f'</circle>'
            )

    parts.append("</svg>")
    return "\n".join(parts)


def render_cashflow_cockpit_html(
    prediction: CashFlowPrediction,
    leak_report: UnbilledLeakReport | None = None,
) -> str:
    """Vygeneruje kompletní HTML panel pro Kokpit s 13týdenním grafem, varováními a 4 osami."""
    svg_chart = render_cashflow_svg(prediction)

    scenario_cards = []
    for name in SCENARIO_ORDER:
        sc = prediction.scenarios[name]
        breach_info = (
            f"Prolomení rezervy: {', '.join(sc.reserve_breach_weeks)}"
            if sc.reserve_breach_weeks
            else "Bez prolomení rezervy"
        )
        scenario_cards.append(
            f'<div class="card">'
            f'<h3>{html.escape(name)}</h3>'
            f'<div class="metric">{html.escape(_fmt_czk(sc.ending_balance_czk))}</div>'
            f'<div class="sub">Min: {html.escape(_fmt_czk(sc.min_balance_czk))} ({html.escape(sc.min_balance_week)})</div>'
            f'<div class="sub">{html.escape(breach_info)}</div>'
            f'</div>'
        )

    warnings_html = ""
    if prediction.all_warnings:
        rows = []
        for warn in prediction.all_warnings:
            actions = " | ".join(warn.actions_for_3601 + warn.actions_for_1001)
            rows.append(
                f"<tr>"
                f"<td><strong>{html.escape(warn.code)}</strong> ({html.escape(warn.severity)})</td>"
                f"<td>{html.escape(warn.scenario)}</td>"
                f"<td>{html.escape(warn.week_label)} ({warn.week_start.isoformat()})</td>"
                f"<td>{html.escape(_fmt_czk(warn.closing_balance_czk))}</td>"
                f"<td>{html.escape(_fmt_czk(warn.deficit_czk))}</td>"
                f"<td>{html.escape(actions)}</td>"
                f"</tr>"
            )
        warnings_html = (
            "<section><h2>Varování likvidity (rezerva jednatele 1001)</h2>"
            "<table><thead><tr><th>Kód</th><th>Scénář</th><th>Týden</th>"
            "<th>Zůstatek</th><th>Deficit</th><th>Doporučená opatření (3601 / 1001)</th>"
            "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></section>"
        )

    leaks_html = ""
    if leak_report is not None:
        leak_rows = []
        for item in leak_report.findings:
            leak_rows.append(
                f"<tr>"
                f"<td>{html.escape(item.case.case_id)}</td>"
                f"<td>{html.escape(item.case.client_name)}</td>"
                f"<td>{html.escape(item.case.axes['technicka'])}</td>"
                f"<td>{html.escape(item.case.axes['fakturacni'])}</td>"
                f"<td>{html.escape(item.case.axes['revizni_zarucni'])}</td>"
                f"<td>{html.escape(', '.join(item.reasons))}</td>"
                f"<td>{html.escape(_fmt_czk(item.unbilled_amount_czk))}</td>"
                f"</tr>"
            )
        leaks_html = (
            f"<section><h2>Detekce úniků peněz ve /spisy (4 osy zakázky)</h2>"
            f"<p>Nevyfakturovaná rozpracovanost celkem: <strong>"
            f"{html.escape(_fmt_czk(leak_report.unbilled_total_czk))}</strong> "
            f"({leak_report.total_findings} zakázek)</p>"
            f"<table><thead><tr><th>Spis</th><th>Klient</th><th>Technická osa</th>"
            f"<th>Fakturační osa</th><th>Revizní osa</th><th>Důvod</th><th>Nevyfakturováno</th>"
            f"</tr></thead><tbody>{''.join(leak_rows)}</tbody></table></section>"
        )

    return (
        "<!DOCTYPE html>\n"
        '<html lang="cs">\n<head>\n<meta charset="utf-8" />\n'
        f"<title>Kokpit · 13týdenní cash-flow &amp; 4 osy zakázek ({html.escape(RELEASE_TAG)})</title>\n"
        "<style>"
        "body{font-family:system-ui,sans-serif;background:#0b1120;color:#e2e8f0;margin:24px;}"
        ".grid{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin:16px 0;}"
        ".card{background:#111c33;border:1px solid #1e293b;border-radius:8px;padding:12px;}"
        ".metric{font-size:1.3rem;font-weight:700;margin:6px 0;}"
        ".sub{font-size:0.85rem;color:#94a3b8;}"
        "table{width:100%;border-collapse:collapse;margin-top:8px;font-size:0.9rem;}"
        "th,td{border:1px solid #1e293b;padding:8px;text-align:left;}"
        "th{background:#111c33;}"
        "</style>\n</head>\n<body>\n"
        f"<h1>Kokpit Polarita · 13týdenní predikce cash-flow ({html.escape(RELEASE_TAG)})</h1>\n"
        f"<p>Zdroj: <code>{html.escape(prediction.source_database)}</code> | "
        f"Horizont: {prediction.horizon_start.isoformat()} až {prediction.horizon_end.isoformat()} | "
        f"Počáteční zůstatek: <strong>{html.escape(_fmt_czk(prediction.opening_balance_czk))}</strong> | "
        f"Odloženo dle M-19 (<code>odlozit_kvuli_cashflow</code>): "
        f"<strong>{html.escape(_fmt_czk(prediction.deferred_payables_czk))}</strong></p>\n"
        f'<div class="grid">{"".join(scenario_cards)}</div>\n'
        f"<div>{svg_chart}</div>\n"
        f"{warnings_html}\n"
        f"{leaks_html}\n"
        "</body>\n</html>\n"
    )


# ---------------------------------------------------------------------------
# Část 3: 4 nezávislé osy stavu zakázky v `/spisy` (`FourAxisCaseTracker`)
# ---------------------------------------------------------------------------

def _validate_axis_state(axis: str, state: str) -> str:
    """Ověří název osy a povolenou hodnotu stavu; při chybě vyhodí `ValueError`."""
    allowed = AXIS_ALLOWED_STATES.get(axis)
    if allowed is None:
        raise ValueError(
            f"Neznámá osa stavu zakázky {axis!r}. Povolené osy: {', '.join(AXIS_ALLOWED_STATES)}."
        )
    if state not in allowed:
        raise ValueError(
            f"Neplatný stav {state!r} pro osu {axis!r}. Povolené hodnoty: {', '.join(allowed)}."
        )
    return state


@dataclass(frozen=True)
class AxisAuditEntry:
    """Záznam v auditním logu změn stavových os spisu."""

    timestamp_utc: str
    timestamp_prague: str
    case_id: str
    axis: str
    old_state: str | None
    new_state: str
    actor_pid: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp_utc": self.timestamp_utc,
            "timestamp_prague": self.timestamp_prague,
            "case_id": self.case_id,
            "axis": self.axis,
            "old_state": self.old_state,
            "new_state": self.new_state,
            "actor_pid": self.actor_pid,
            "reason": self.reason,
        }


@dataclass
class CaseRecord:
    """Spis zakázky v `/spisy` se 4 oddělenými stavovými osami."""

    case_id: str
    client_name: str
    contract_value_czk: Decimal
    axes: dict[str, str]
    object_name: str = ""
    billed_amount_czk: Decimal = ZERO
    owner_pid: str = OWNER_ZAKAZKY_PID
    updated_at: str = ""

    @property
    def unbilled_amount_czk(self) -> Decimal:
        """Nevyfakturovaná částka zakázky v CZK."""
        return max(ZERO, (self.contract_value_czk - self.billed_amount_czk).quantize(CENT, rounding=ROUND_HALF_UP))

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "client_name": self.client_name,
            "object_name": self.object_name,
            "contract_value_czk": _fmt_decimal(self.contract_value_czk),
            "billed_amount_czk": _fmt_decimal(self.billed_amount_czk),
            "unbilled_amount_czk": _fmt_decimal(self.unbilled_amount_czk),
            "axes": dict(self.axes),
            "owner_pid": self.owner_pid,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class UnbilledCaseFinding:
    """Nalezená zakázka s nevyfakturovanou prací nebo nedořešenou revizní závadou."""

    case: CaseRecord
    reasons: tuple[str, ...]
    severity: str
    unbilled_amount_czk: Decimal

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case.case_id,
            "client_name": self.case.client_name,
            "axes": dict(self.case.axes),
            "reasons": list(self.reasons),
            "severity": self.severity,
            "contract_value_czk": _fmt_decimal(self.case.contract_value_czk),
            "billed_amount_czk": _fmt_decimal(self.case.billed_amount_czk),
            "unbilled_amount_czk": _fmt_decimal(self.unbilled_amount_czk),
        }


@dataclass(frozen=True)
class UnbilledLeakReport:
    """Souhrnný report úniků peněz z 4osého trackeru `/spisy`."""

    total_cases_scanned: int
    total_findings: int
    unbilled_total_czk: Decimal
    unbilled_completed_total_czk: Decimal
    unbilled_in_progress_total_czk: Decimal
    unresolved_defect_count: int
    findings: tuple[UnbilledCaseFinding, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_cases_scanned": self.total_cases_scanned,
            "total_findings": self.total_findings,
            "unbilled_total_czk": _fmt_decimal(self.unbilled_total_czk),
            "unbilled_completed_total_czk": _fmt_decimal(self.unbilled_completed_total_czk),
            "unbilled_in_progress_total_czk": _fmt_decimal(self.unbilled_in_progress_total_czk),
            "unresolved_defect_count": self.unresolved_defect_count,
            "findings": [item.to_dict() for item in self.findings],
        }


class FourAxisCaseTracker:
    """Správa a filtrace 4 nezávislých stavových os zakázky v `/spisy`."""

    def __init__(self, *, now_fn: Any = None) -> None:
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._cases: dict[str, CaseRecord] = {}
        self._audit_log: list[AxisAuditEntry] = []

    def _timestamps(self) -> tuple[str, str]:
        now_dt: datetime = self._now_fn()
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        utc_iso = now_dt.astimezone(timezone.utc).isoformat()
        prague_iso = now_dt.astimezone(PRAGUE_TZ).isoformat()
        return utc_iso, prague_iso

    def register_case(
        self,
        *,
        case_id: str,
        client_name: str,
        contract_value_czk: Decimal | int | float | str,
        object_name: str = "",
        obchodni: str = DEFAULT_AXIS_STATES["obchodni"],
        technicka: str = DEFAULT_AXIS_STATES["technicka"],
        fakturacni: str = DEFAULT_AXIS_STATES["fakturacni"],
        revizni_zarucni: str = DEFAULT_AXIS_STATES["revizni_zarucni"],
        billed_amount_czk: Decimal | int | float | str | None = None,
        owner_pid: str = OWNER_ZAKAZKY_PID,
    ) -> CaseRecord:
        """Založí spis se 4 samostatně validovanými osami a zapíše počáteční audit."""
        _validate_case_id(case_id)
        if case_id in self._cases:
            raise ValueError(f"Spis {case_id} již v trackeru existuje.")

        axes = {
            "obchodni": _validate_axis_state("obchodni", obchodni),
            "technicka": _validate_axis_state("technicka", technicka),
            "fakturacni": _validate_axis_state("fakturacni", fakturacni),
            "revizni_zarucni": _validate_axis_state("revizni_zarucni", revizni_zarucni),
        }
        total_val = _to_decimal(contract_value_czk)
        if billed_amount_czk is not None:
            billed_val = _to_decimal(billed_amount_czk)
        elif fakturacni in {"vyfakturovano", "uhrazeno"}:
            billed_val = total_val
        else:
            billed_val = ZERO

        utc_iso, prague_iso = self._timestamps()
        record = CaseRecord(
            case_id=case_id,
            client_name=client_name,
            object_name=object_name,
            contract_value_czk=total_val,
            billed_amount_czk=billed_val,
            axes=axes,
            owner_pid=owner_pid,
            updated_at=utc_iso,
        )
        self._cases[case_id] = record
        for axis_name, axis_state in axes.items():
            self._audit_log.append(
                AxisAuditEntry(
                    timestamp_utc=utc_iso,
                    timestamp_prague=prague_iso,
                    case_id=case_id,
                    axis=axis_name,
                    old_state=None,
                    new_state=axis_state,
                    actor_pid=owner_pid,
                    reason="Založení spisu se 4 samostatnými osami",
                )
            )
        return record

    def get_case(self, case_id: str) -> CaseRecord:
        """Vrátí spis dle ID nebo vyhodí `KeyError`."""
        _validate_case_id(case_id)
        if case_id not in self._cases:
            raise KeyError(f"Spis {case_id} nebyl nalezen.")
        return self._cases[case_id]

    def update_axis(
        self,
        case_id: str,
        axis: str,
        new_state: str,
        *,
        actor_pid: str = OWNER_ZAKAZKY_PID,
        reason: str = "",
        billed_amount_czk: Decimal | int | float | str | None = None,
    ) -> CaseRecord:
        """Změní právě jednu vybranou osu spisu bez zásahu do zbývajících 3 os."""
        record = self.get_case(case_id)
        _validate_axis_state(axis, new_state)
        old_state = record.axes[axis]

        utc_iso, prague_iso = self._timestamps()
        record.axes[axis] = new_state
        record.updated_at = utc_iso
        if billed_amount_czk is not None:
            record.billed_amount_czk = _to_decimal(billed_amount_czk)
        elif axis == "fakturacni" and new_state in {"vyfakturovano", "uhrazeno"}:
            record.billed_amount_czk = record.contract_value_czk
        elif axis == "fakturacni" and new_state == "nefakturovano":
            record.billed_amount_czk = ZERO

        self._audit_log.append(
            AxisAuditEntry(
                timestamp_utc=utc_iso,
                timestamp_prague=prague_iso,
                case_id=case_id,
                axis=axis,
                old_state=old_state,
                new_state=new_state,
                actor_pid=actor_pid,
                reason=reason or f"Aktualizace osy {axis}",
            )
        )
        return record

    @staticmethod
    def _normalize_filter(axis: str, value: str | Iterable[str] | None) -> set[str] | None:
        if value is None:
            return None
        items = [value] if isinstance(value, str) else list(value)
        if not items:
            return set()
        return {_validate_axis_state(axis, item) for item in items}

    def filter_cases(
        self,
        *,
        obchodni: str | Iterable[str] | None = None,
        technicka: str | Iterable[str] | None = None,
        fakturacni: str | Iterable[str] | None = None,
        revizni_zarucni: str | Iterable[str] | None = None,
        client_query: str | None = None,
    ) -> list[CaseRecord]:
        """Filtruje spisy podle libovolné kombinace 4 os a volitelného dotazu na klienta."""
        filters = {
            "obchodni": self._normalize_filter("obchodni", obchodni),
            "technicka": self._normalize_filter("technicka", technicka),
            "fakturacni": self._normalize_filter("fakturacni", fakturacni),
            "revizni_zarucni": self._normalize_filter("revizni_zarucni", revizni_zarucni),
        }
        query_norm = client_query.strip().lower() if client_query else ""
        matched: list[CaseRecord] = []
        for case_id in sorted(self._cases):
            rec = self._cases[case_id]
            if any(allowed is not None and rec.axes[ax] not in allowed for ax, allowed in filters.items()):
                continue
            if query_norm and query_norm not in rec.client_name.lower() and query_norm not in rec.object_name.lower():
                continue
            matched.append(rec)
        return matched

    def find_unbilled_completed_cases(self, *, include_cancelled: bool = False) -> UnbilledLeakReport:
        """Odhalí zakázky v `dokonceno_technicky`/`v_realizaci` bez fakturace nebo s `revize_se_zavadami`."""
        findings: list[UnbilledCaseFinding] = []
        unbilled_total = ZERO
        completed_total = ZERO
        in_progress_total = ZERO
        defect_count = 0

        for case_id in sorted(self._cases):
            rec = self._cases[case_id]
            if not include_cancelled and rec.axes["obchodni"] == "zruseno":
                continue

            reasons: list[str] = []
            tech = rec.axes["technicka"]
            inv = rec.axes["fakturacni"]
            rev = rec.axes["revizni_zarucni"]

            if tech == "dokonceno_technicky" and inv == "nefakturovano":
                reasons.append("DOKONCENO_NEFAKTUROVANO")
            elif tech == "v_realizaci" and inv == "nefakturovano":
                reasons.append("V_REALIZACI_NEFAKTUROVANO")

            if rev == "revize_se_zavadami":
                reasons.append("REVIZE_SE_ZAVADAMI_BEZ_ODSTRANENI")
                defect_count += 1

            if not reasons:
                continue

            unbilled = rec.unbilled_amount_czk
            unbilled_total = (unbilled_total + unbilled).quantize(CENT, rounding=ROUND_HALF_UP)
            if tech == "dokonceno_technicky" and inv == "nefakturovano":
                completed_total = (completed_total + unbilled).quantize(CENT, rounding=ROUND_HALF_UP)
            elif tech == "v_realizaci" and inv == "nefakturovano":
                in_progress_total = (in_progress_total + unbilled).quantize(CENT, rounding=ROUND_HALF_UP)

            severity = "HIGH" if ("DOKONCENO_NEFAKTUROVANO" in reasons or len(reasons) > 1) else "MEDIUM"
            findings.append(
                UnbilledCaseFinding(
                    case=rec,
                    reasons=tuple(reasons),
                    severity=severity,
                    unbilled_amount_czk=unbilled,
                )
            )

        return UnbilledLeakReport(
            total_cases_scanned=len(self._cases),
            total_findings=len(findings),
            unbilled_total_czk=unbilled_total,
            unbilled_completed_total_czk=completed_total,
            unbilled_in_progress_total_czk=in_progress_total,
            unresolved_defect_count=defect_count,
            findings=tuple(findings),
        )

    def get_audit_log(self, case_id: str | None = None) -> list[AxisAuditEntry]:
        """Vrátí auditní záznamy změn os (pro všechny spisy nebo pro vybraný `case_id`)."""
        if case_id is None:
            return list(self._audit_log)
        _validate_case_id(case_id)
        return [entry for entry in self._audit_log if entry.case_id == case_id]


# ---------------------------------------------------------------------------
# Část 4: Demo DoD data a CLI (`--demo-dod --json`)
# ---------------------------------------------------------------------------

def build_demo_dataset(horizon_start: date | None = None) -> CashFlowDataset:
    """Sestaví reprezentativní demo dataset z `db_erp_lhutnik` pro ověření M-20 DoD."""
    start = horizon_start or date(2026, 12, 14)
    return CashFlowDataset(
        opening_balance_czk=Decimal("320000.00"),
        min_reserve_czk=DEFAULT_MIN_RESERVE_CZK,
        issued_invoices=(
            IssuedInvoice("FV-2026-1001", "POL-2026-00401", "SVJ Javorová 12", start + timedelta(days=4), Decimal("135000.00")),
            IssuedInvoice("FV-2026-1002", "POL-2026-00402", "Bytové družstvo Květnová", start + timedelta(days=25), Decimal("195000.00")),
            IssuedInvoice("FV-2026-1003", "POL-2026-00403", "Kovovýroba Morava s.r.o.", start + timedelta(days=34), Decimal("210000.00")),
            IssuedInvoice("FV-2026-1004", "POL-2026-00404", "Logistika Jižní s.r.o.", start + timedelta(days=52), Decimal("195000.00")),
            IssuedInvoice("FV-2026-1005", "POL-2026-00405", "SVJ Lipová 18", start + timedelta(days=70), Decimal("180000.00")),
        ),
        received_invoices=(
            ReceivedInvoice("FP-2026-2001", "Elektro Velkoobchod a.s.", start + timedelta(days=5), Decimal("125000.00"), approval_status="schvalit_k_uhrade"),
            ReceivedInvoice("FP-2026-2002", "Rozváděče CZ s.r.o.", start + timedelta(days=18), Decimal("145000.00"), approval_status="odlozit_kvuli_cashflow"),
            ReceivedInvoice("FP-2026-2003", "Kabeláž Střed s.r.o.", start + timedelta(days=31), Decimal("110000.00"), approval_status="schvalit_k_uhrade"),
            ReceivedInvoice("FP-2026-2004", "Flotila Servis s.r.o.", start + timedelta(days=58), Decimal("68000.00"), approval_status="schvalit_k_uhrade"),
        ),
        mrr_contracts=(
            MrrContract("MRR-001", "SVJ Javorová 12", Decimal("28500.00"), billing_day=18),
            MrrContract("MRR-002", "Kovovýroba Morava s.r.o.", Decimal("42000.00"), billing_day=20),
            MrrContract("MRR-003", "Retail Park Jih s.r.o.", Decimal("36500.00"), billing_day=22),
        ),
        payroll_obligations=(
            PayrollObligation("PAY-MZDY", "Mzdy a zákonné odvody", Decimal("275000.00"), pay_day=12),
        ),
        expected_deposits=(
            ExpectedDeposit("ZAL-2026-01", "POL-2026-00406", "SVJ Akátová 5", start + timedelta(days=15), Decimal("110000.00"), Decimal("0.80")),
            ExpectedDeposit("ZAL-2026-02", "POL-2026-00407", "Areál Sever s.r.o.", start + timedelta(days=40), Decimal("140000.00"), Decimal("0.75")),
            ExpectedDeposit("ZAL-2026-03", "POL-2026-00408", "Bytové družstvo Severní", start + timedelta(days=62), Decimal("110000.00"), Decimal("0.70")),
        ),
    )


def build_demo_case_tracker() -> FourAxisCaseTracker:
    """Sestaví demo zakázky ve `/spisy` pro ověření 4 os a detekce nevyfakturovaných prací."""
    fixed_now = datetime(2026, 12, 14, 9, 0, 0, tzinfo=timezone.utc)
    tracker = FourAxisCaseTracker(now_fn=lambda: fixed_now)

    tracker.register_case(
        case_id="POL-2026-00410",
        client_name="SVJ Borová 8",
        object_name="Bytový dům Borová 8",
        contract_value_czk=Decimal("185000.00"),
        obchodni="smlouva_podepsana",
        technicka="dokonceno_technicky",
        fakturacni="nefakturovano",
        revizni_zarucni="revize_bez_zavad",
    )
    tracker.register_case(
        case_id="POL-2026-00411",
        client_name="Tiskárna Alfa s.r.o.",
        object_name="Hala B - hlavní rozváděč",
        contract_value_czk=Decimal("92000.00"),
        obchodni="objednano",
        technicka="v_realizaci",
        fakturacni="nefakturovano",
        revizni_zarucni="ceka_na_revizi",
    )
    tracker.register_case(
        case_id="POL-2026-00412",
        client_name="SVJ Jasminová 4",
        object_name="Vchod A+B",
        contract_value_czk=Decimal("64000.00"),
        obchodni="smlouva_podepsana",
        technicka="dokonceno_technicky",
        fakturacni="zaloha_vystavena",
        revizni_zarucni="revize_se_zavadami",
        billed_amount_czk=Decimal("20000.00"),
    )
    tracker.register_case(
        case_id="POL-2026-00413",
        client_name="Kovovýroba Morava s.r.o.",
        object_name="Linka 2",
        contract_value_czk=Decimal("140000.00"),
        obchodni="smlouva_podepsana",
        technicka="dokonceno_technicky",
        fakturacni="vyfakturovano",
        revizni_zarucni="v_zaruce",
    )
    tracker.register_case(
        case_id="POL-2026-00414",
        client_name="SVJ Lipová 18",
        object_name="Společné prostory",
        contract_value_czk=Decimal("55000.00"),
        obchodni="smlouva_podepsana",
        technicka="dokonceno_technicky",
        fakturacni="uhrazeno",
        revizni_zarucni="revize_bez_zavad",
    )
    return tracker


def run_demo_dod() -> dict[str, Any]:
    """Spustí kompletní lokální DoD ověření kroku M-20."""
    horizon_start = date(2026, 12, 14)
    dataset = build_demo_dataset(horizon_start=horizon_start)
    predictor = CashFlow13WeekPredictor(dataset)
    prediction = predictor.predict(horizon_start=horizon_start)

    tracker = build_demo_case_tracker()
    leak_report = tracker.find_unbilled_completed_cases()
    completed_unbilled = tracker.filter_cases(
        technicka="dokonceno_technicky",
        fakturacni="nefakturovano",
    )
    cockpit_html = render_cashflow_cockpit_html(prediction, leak_report=leak_report)

    opt = prediction.scenarios["optimisticky"]
    base = prediction.scenarios["zakladni"]
    cons = prediction.scenarios["konzervativni"]

    ordering_ok = all(
        opt.weeks[i].closing_balance_czk >= base.weeks[i].closing_balance_czk >= cons.weeks[i].closing_balance_czk
        for i in range(HORIZON_WEEKS)
    )

    dod_checks = {
        "thirteen_weeks_three_scenarios": (
            set(prediction.scenarios.keys()) == set(SCENARIO_ORDER)
            and all(len(prediction.scenarios[s].weeks) == HORIZON_WEEKS for s in SCENARIO_ORDER)
        ),
        "scenario_ordering_invariant": ordering_ok,
        "m19_deferral_respected": (
            prediction.deferred_payables_czk == Decimal("145000.00")
            and "FP-2026-2002" in prediction.deferred_invoice_ids
        ),
        "conservative_reserve_breach_detected": (
            len(cons.reserve_breach_weeks) >= 1
            and any(w.code == "RESERVE_BREACH" and w.scenario == "konzervativni" for w in prediction.all_warnings)
        ),
        "cockpit_svg_html_rendered": "<svg" in cockpit_html and "<html" in cockpit_html,
        "four_axes_filtered_and_leaks_found": (
            len(completed_unbilled) == 1
            and completed_unbilled[0].case_id == "POL-2026-00410"
            and leak_report.total_findings == 3
            and leak_report.unbilled_total_czk == Decimal("321000.00")
        ),
    }

    return {
        "step": "M-20",
        "release": RELEASE_TAG,
        "dod_passed": all(dod_checks.values()),
        "dod_checks": dod_checks,
        "cashflow_prediction": prediction.to_dict(),
        "four_axis_leak_report": leak_report.to_dict(),
        "cockpit_html_bytes": len(cockpit_html.encode("utf-8")),
    }


def build_parser() -> argparse.ArgumentParser:
    """Sestaví CLI parser kroku M-20."""
    parser = argparse.ArgumentParser(
        description="M-20 · 13týdenní predikce cash-flow a 4 samostatné osy stavu zakázky."
    )
    parser.add_argument(
        "--demo-dod",
        action="store_true",
        help="Spustí lokální DoD ověření (3 scénáře cash-flow, varování rezervy 1001, 4 osy /spisy).",
    )
    parser.add_argument("--json", action="store_true", help="Vypíše výstup ve formátu JSON.")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Hlavní vstupní bod CLI pro krok M-20."""
    args = build_parser().parse_args(argv)
    if not args.demo_dod:
        raise ValueError("Zadejte --demo-dod (volitelně s --json).")

    result = run_demo_dod()
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        cons = result["cashflow_prediction"]["scenarios"]["konzervativni"]
        leaks = result["four_axis_leak_report"]
        print(
            f"M-20 DoD ({result['release']}): dod_passed={result['dod_passed']} | "
            f"konzervativni_min={cons['min_balance_czk']} ({cons['min_balance_week']}) | "
            f"breach_weeks={cons['reserve_breach_weeks']} | "
            f"unbilled_total={leaks['unbilled_total_czk']}"
        )
    return 0 if result["dod_passed"] else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        print(
            json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False),
            file=sys.stderr,
        )
        sys.exit(1)
