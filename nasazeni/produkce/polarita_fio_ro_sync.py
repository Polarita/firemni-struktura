#!/usr/bin/env python3
"""Produkční most pro Fio banka Read-Only API (POL-295 / POL-372).

Bezpečnostní záruky:
- Čte tajemství výhradně z OpenBao (`test/data/banky-cteni`) přes krátkodobou AppRole `16001-ucetni`.
- Neobejitelný read-only zámek: povolen pouze HTTPS `GET` na `fioapi.fio.cz` pro `/v1/rest/last/...`
  a `/v1/rest/periods/...` s `allow_redirects=False` (`payment_executed = False`).
- Žádný průchod peněžních částek přes `float` (pouze `Decimal` + odmítnutí `NaN`/`Infinity`).
- Plná redakce tokenu v chybách/logách, CaMeL sanitizace textů banky a minimalizace PII účtů.
- Idempotence nad `fio_tx_id` (`column22`) a zápis ověřeného zůstatku pro `/cashflow` (`ucetni_zustatek`).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import fcntl
import json
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
import time
from typing import Any, Callable, Mapping
import urllib.error
import urllib.parse
import urllib.request

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

DEFAULT_OPENBAO_BIN_DIR = "/srv/polarita/infra/openbao-test/bin"
DEFAULT_PG_VM = "postgres-test"
DEFAULT_ERP_DB = "db_erp_lhutnik"
DEFAULT_ESHOP_DB = "db_eshop"
DEFAULT_STATE_PATH = Path("/var/lib/polarita-fio-ro/state.json")
FIO_API_HOST = "fioapi.fio.cz"
DEFAULT_MIN_INTERVAL_S = 31.0
MAX_RESPONSE_BYTES = 10 * 1024 * 1024
DEFAULT_HTTP_TIMEOUT_S = 20.0
ROUNDING_TOLERANCE_CZK = Decimal("1.00")

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_WHITESPACE_RE = re.compile(r"\s+")
_INJECTION_RE = re.compile(
    r"(<script\b[^>]*>.*?</script>|<script\b[^>]*>|ignore\s+previous|system\s*:|<\|?system\|?>|\[/?inst\])",
    re.IGNORECASE | re.DOTALL,
)


class FioSyncError(RuntimeError):
    """Obecná chyba Fio Read-Only synchronizace."""


class FioSecurityError(FioSyncError):
    """Porušení read-only nebo OpenBao bezpečnostních pravidel."""


class FioRateLimitError(FioSyncError):
    """Ochrana před překročením 30s limitu Fio API (nebo HTTP 409)."""


class FioBankError(FioSyncError):
    """Chyba komunikace nebo výpadek Fio banky (HTTP 5xx / síť)."""


class FioParseError(FioSyncError):
    """Neplatná nebo poškozená odpověď Fio API."""


@dataclass(frozen=True)
class FioConfig:
    api_token: str
    account_number: str
    bank_id: str = "2010"
    currency: str = "CZK"
    mode: str = "read_only"

    def __repr__(self) -> str:
        return (
            f"FioConfig(account_number={self.account_number!r}, "
            f"bank_id={self.bank_id!r}, currency={self.currency!r}, "
            f"mode={self.mode!r}, api_token='[REDACTED]')"
        )


@dataclass(frozen=True)
class ParsedFioTransaction:
    fio_tx_id: str
    tx_date: str
    amount_czk: Decimal
    currency: str
    direction: str
    vs: str
    ks: str
    ss: str
    counterparty_masked: str
    message_sanitized: str


@dataclass(frozen=True)
class ParsedFioStatement:
    account_number: str
    currency: str
    closing_balance_czk: Decimal
    date_start: str
    date_end: str
    transactions: tuple[ParsedFioTransaction, ...]


def redact_fio_token(text: Any, token: str | None) -> str:
    """Nahradí surový i URL-kódovaný Fio token v libovolném textu."""
    out = str(text or "")
    if not token:
        return out
    tok = str(token).strip()
    if tok:
        out = out.replace(tok, "[REDACTED-FIO-TOKEN]")
        quoted = urllib.parse.quote(tok, safe="")
        if quoted and quoted != tok:
            out = out.replace(quoted, "[REDACTED-FIO-TOKEN]")
    return out


def _reject_non_finite(token: str) -> Any:
    raise FioParseError(f"Neplatná nečíselná hodnota v JSON odpovědi: {token!r}")


def _to_decimal_2(value: Any, *, field_name: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise FioParseError(f"Chybí nebo je neplatná peněžní hodnota pro {field_name}.")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise FioParseError(f"Nelze převést {field_name} na Decimal.") from exc
    if not dec.is_finite():
        raise FioParseError(f"Nekonečná nebo NaN hodnota v poli {field_name}.")
    return dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def sanitize_bank_text(raw: Any, *, max_len: int = 160) -> str:
    """CaMeL sanitizace nedůvěryhodného textu z bankovního výpisu."""
    text = str(raw or "")
    text = _CONTROL_RE.sub(" ", text)
    text = _INJECTION_RE.sub("[filtered]", text)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    if len(text) > max_len:
        return text[: max_len - 3].rstrip() + "..."
    return text


def mask_counterparty(account: Any, bank_code: Any, name: Any) -> str:
    """Minimalizace PII protistrany: maskovaný účet `****1234/0800` a zkrácený název."""
    acct_digits = re.sub(r"\s+", "", str(account or "").strip())
    bank_clean = re.sub(r"[^0-9A-Za-z]", "", str(bank_code or "").strip())[:11]
    if acct_digits:
        tail = acct_digits[-4:] if len(acct_digits) >= 4 else acct_digits
        acct_part = f"****{tail}/{bank_clean}" if bank_clean else f"****{tail}"
    else:
        acct_part = ""
    name_clean = sanitize_bank_text(name, max_len=24)
    if acct_part and name_clean:
        return f"{acct_part} ({name_clean})"
    return acct_part or name_clean


def normalize_vs(raw: Any) -> str:
    digits = re.sub(r"\D+", "", str(raw or "").strip())
    digits = digits.lstrip("0")
    if not digits or len(digits) > 10:
        return ""
    return digits


def _normalize_date(raw: Any) -> str:
    text = str(raw or "").strip()
    if len(text) >= 10 and _DATE_RE.fullmatch(text[:10]):
        return text[:10]
    raise FioParseError(f"Neplatný formát data ve výpisu Fio: {text!r}")


def validate_readonly_request(method: str, url: str) -> None:
    """Tvrdý fail-closed kontrolor povolující výhradně GET na schválené Fio read-only endpointy."""
    if str(method).upper() != "GET":
        raise FioSecurityError(f"Zakázaná HTTP metoda pro Fio Read-Only API: {method!r}")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https":
        raise FioSecurityError("Povoleno je pouze HTTPS spojení.")
    if parsed.hostname != FIO_API_HOST or parsed.port not in (None, 443):
        raise FioSecurityError(f"Nepovolený cílový hostitel pro Fio API: {parsed.hostname!r}")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise FioSecurityError("URL Fio API nesmí obsahovat query parametry, fragment ani přihlašovací údaje.")
    path = parsed.path
    lower_path = path.lower()
    if ".." in path or any(bad in lower_path for bad in ("/import", "/set-last", "/payment", "/xml", "/abo")):
        raise FioSecurityError("Zakázaná cesta Fio API (povoleny jsou pouze JSON read-only výpisy).")
    if re.fullmatch(r"/v1/rest/last/[A-Za-z0-9_-]{32,128}/transactions\.json", path):
        return
    if re.fullmatch(
        r"/v1/rest/periods/[A-Za-z0-9_-]{32,128}/\d{4}-\d{2}-\d{2}/\d{4}-\d{2}-\d{2}/transactions\.json",
        path,
    ):
        return
    raise FioSecurityError("URL neodpovídá schváleným Fio Read-Only JSON cestám.")


def build_readonly_url(
    token: str,
    *,
    mode: str = "last",
    date_from: str | None = None,
    date_to: str | None = None,
) -> str:
    clean_tok = str(token or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", clean_tok):
        raise FioSecurityError("Neplatný formát Fio API tokenu.")
    if mode == "last":
        url = f"https://{FIO_API_HOST}/v1/rest/last/{clean_tok}/transactions.json"
    elif mode == "periods":
        if not date_from or not date_to or not _DATE_RE.fullmatch(date_from) or not _DATE_RE.fullmatch(date_to):
            raise ValueError("Režim periods vyžaduje platná data YYYY-MM-DD.")
        try:
            d_from = date.fromisoformat(date_from)
            d_to = date.fromisoformat(date_to)
        except ValueError as exc:
            raise ValueError("Režim periods vyžaduje platné kalendářní datum YYYY-MM-DD.") from exc
        if d_from > d_to:
            raise ValueError("date_from nesmí být po date_to.")
        url = f"https://{FIO_API_HOST}/v1/rest/periods/{clean_tok}/{date_from}/{date_to}/transactions.json"
    else:
        raise ValueError(f"Nepodporovaný režim Fio synchronizace: {mode!r}")
    validate_readonly_request("GET", url)
    return url


def load_fio_config_from_openbao(bin_dir: str = DEFAULT_OPENBAO_BIN_DIR) -> FioConfig:
    """Načte Fio RO konfiguraci výhradně z OpenBao (`16001-ucetni` -> `test/data/banky-cteni`)."""
    if bin_dir not in sys.path:
        sys.path.insert(0, bin_dir)
    import pristupy as p  # type: ignore

    if (p.WORK / "uzamceno").exists() or not (p.VAULT / "inicializovano").exists():
        raise FioSecurityError("OpenBao trezor není odemčený a inicializovaný.")

    p.HTTP = p.build_opener(
        p.ProxyHandler({}),
        p.HTTPSHandler(context=ssl.create_default_context(cafile=str(p.WORK / "ca.crt"))),
    )
    manager = p.login(p.recover("bao-sprava"))
    try:
        with p.relace(p.credentials("16001-ucetni", manager)) as ucetni_tok:
            res = p.request("GET", "test/data/banky-cteni", None, ucetni_tok)
            data = (res.get("data") or {}).get("data") or {}
    finally:
        try:
            p.request("POST", "auth/token/revoke-self", {}, manager)
        except Exception:
            pass

    mode = str(data.get("fio_mode") or "").strip().lower()
    if mode != "read_only":
        raise FioSecurityError(f"Očekáván fio_mode='read_only' v OpenBao, zjištěno: {mode!r}")
    token = str(data.get("fio_api_token") or "").strip()
    if len(token) < 32:
        raise FioSecurityError("V OpenBao chybí platný Fio Read-Only token.")
    acct = str(data.get("fio_account_number") or "").strip()
    if not acct:
        acct_id = str(data.get("fio_account_id") or "").strip()
        bank_id = str(data.get("fio_bank_id") or "2010").strip()
        acct = f"{acct_id}/{bank_id}" if acct_id else ""
    if not acct:
        raise FioSecurityError("V OpenBao chybí číslo účtu fio_account_number.")
    return FioConfig(
        api_token=token,
        account_number=acct,
        bank_id=str(data.get("fio_bank_id") or "2010").strip(),
        currency=str(data.get("fio_currency") or "CZK").strip().upper(),
        mode=mode,
    )


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN201
        return None


class FioReadOnlyClient:
    """Nepřekročitelně čtecí HTTP klient pro Fio API (`payment_executed = False`)."""

    payment_executed: bool = False

    def __init__(
        self,
        *,
        state_path: Path = DEFAULT_STATE_PATH,
        min_interval_s: float = DEFAULT_MIN_INTERVAL_S,
        timeout_s: float = DEFAULT_HTTP_TIMEOUT_S,
        opener: Any | None = None,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self.state_path = Path(state_path)
        self.min_interval_s = float(min_interval_s)
        self.timeout_s = float(timeout_s)
        self._now_fn = now_fn
        self._opener = opener or urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirectHandler(),
            urllib.request.HTTPSHandler(context=ssl.create_default_context()),
        )

    def _read_last_call_ts(self) -> float | None:
        if not self.state_path.is_file():
            return None
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            val = data.get("last_fio_call_ts")
            return float(val) if val is not None else None
        except Exception:
            return None

    def _write_last_call_ts(self, ts: float, *, status: str) -> None:
        self.state_path.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(
                {
                    "last_fio_call_ts": ts,
                    "last_status": status,
                    "updated_utc": datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds"),
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        os.chmod(tmp, 0o600)
        tmp.replace(self.state_path)

    def fetch_raw_statement(
        self,
        config: FioConfig,
        *,
        mode: str = "last",
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> tuple[int, bytes]:
        if config.mode != "read_only":
            raise FioSecurityError("Konfigurace Fio není v režimu read_only.")
        url = build_readonly_url(config.api_token, mode=mode, date_from=date_from, date_to=date_to)
        validate_readonly_request("GET", url)

        now = self._now_fn()
        last_ts = self._read_last_call_ts()
        if self.min_interval_s > 0 and last_ts is not None:
            delta = now - last_ts
            if delta < self.min_interval_s:
                wait_left = round(self.min_interval_s - delta, 1)
                raise FioRateLimitError(
                    f"Ochrana limitu Fio API (30 s): od posledního dotazu uplynulo {delta:.1f} s (čekejte {wait_left} s)."
                )

        req = urllib.request.Request(
            url,
            method="GET",
            headers={"Accept": "application/json", "User-Agent": "Polarita-FioRO/1.0"},
        )
        if req.get_method() != "GET":
            raise FioSecurityError("Zakázaná HTTP metoda požadavku.")

        self._write_last_call_ts(now, status="IN_FLIGHT")
        try:
            with self._opener.open(req, timeout=self.timeout_s) as resp:
                status = int(getattr(resp, "status", 200) or 200)
                if 300 <= status < 400:
                    raise FioSecurityError(f"Fio API vrátilo zakázané přesměrování HTTP {status}.")
                raw = resp.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            try:
                code = int(exc.code)
                if 300 <= code < 400:
                    raise FioSecurityError(f"Fio API vrátilo zakázané přesměrování HTTP {code}.") from exc
                if code == 409:
                    self._write_last_call_ts(self._now_fn(), status="HTTP_409")
                    raise FioRateLimitError("Fio API odmítlo požadavek HTTP 409 (limit 1 dotaz za 30 s).") from exc
                msg = redact_fio_token(f"Fio API vrátilo chybu HTTP {code}: {exc.reason}", config.api_token)
                self._write_last_call_ts(self._now_fn(), status=f"HTTP_{code}")
                raise FioBankError(msg) from exc
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
        except FioSyncError:
            raise
        except Exception as exc:
            msg = redact_fio_token(f"Výpadek spojení s Fio API ({type(exc).__name__}): {exc}", config.api_token)
            self._write_last_call_ts(self._now_fn(), status="NET_ERROR")
            raise FioBankError(msg) from exc

        if len(raw) > MAX_RESPONSE_BYTES:
            raise FioParseError("Odpověď Fio API přesáhla bezpečnostní limit 10 MiB.")
        if not raw or not raw.strip():
            raise FioParseError("Fio API vrátilo prázdnou odpověď při HTTP 200 (fail-closed).")
        self._write_last_call_ts(self._now_fn(), status=f"HTTP_{status}")
        return status, raw


def _col_val(tx: Mapping[str, Any], key: str) -> Any:
    cell = tx.get(key)
    if isinstance(cell, Mapping):
        return cell.get("value")
    return cell


def parse_fio_statement_json(raw: bytes | str, *, fallback_account: str = "") -> ParsedFioStatement:
    """Parsuje JSON výpis Fio v1 s přísnou Decimal přesností a CaMeL sanitizací."""
    raw_text = raw.decode("utf-8", errors="strict") if isinstance(raw, (bytes, bytearray)) else str(raw)
    if not raw_text.strip():
        raise FioParseError("Prázdný JSON výpis Fio.")
    try:
        doc = json.loads(
            raw_text,
            parse_float=Decimal,
            parse_int=Decimal,
            parse_constant=_reject_non_finite,
        )
    except FioParseError:
        raise
    except Exception as exc:
        raise FioParseError(f"Neplatný JSON výpis Fio: {type(exc).__name__}") from exc

    if not isinstance(doc, Mapping) or not isinstance(doc.get("accountStatement"), Mapping):
        raise FioParseError("Chybí kořenový objekt accountStatement.")
    stmt = doc["accountStatement"]
    info = stmt.get("info")
    if not isinstance(info, Mapping):
        raise FioParseError("Chybí sekce accountStatement.info.")

    acct_id = str(info.get("accountId") or "").strip()
    bank_id = str(info.get("bankId") or "").strip()
    account_number = f"{acct_id}/{bank_id}" if (acct_id and bank_id) else (fallback_account or acct_id)
    if not account_number:
        raise FioParseError("Ve výpisu chybí identifikace účtu.")

    currency = str(info.get("currency") or "CZK").strip().upper()
    closing_balance = _to_decimal_2(info.get("closingBalance"), field_name="closingBalance")
    date_start = _normalize_date(info.get("dateStart"))
    date_end = _normalize_date(info.get("dateEnd"))

    tx_list_obj = stmt.get("transactionList") or {}
    raw_txs = tx_list_obj.get("transaction") if isinstance(tx_list_obj, Mapping) else None
    if raw_txs is None:
        raw_txs = []
    if not isinstance(raw_txs, list):
        raise FioParseError("Neplatný seznam transakcí transactionList.transaction.")

    parsed_txs: list[ParsedFioTransaction] = []
    for item in raw_txs:
        if not isinstance(item, Mapping):
            raise FioParseError("Neplatný záznam transakce Fio.")
        tx_id_raw = _col_val(item, "column22")
        if tx_id_raw is None or not str(tx_id_raw).strip():
            raise FioParseError("Transakci Fio chybí jednoznačné ID (column22).")
        fio_tx_id = str(int(tx_id_raw)) if isinstance(tx_id_raw, Decimal) else str(tx_id_raw).strip()

        tx_date = _normalize_date(_col_val(item, "column0"))
        amount = _to_decimal_2(_col_val(item, "column1"), field_name=f"column1({fio_tx_id})")
        tx_cur = str(_col_val(item, "column14") or currency or "CZK").strip().upper()
        if amount == Decimal("0.00"):
            direction = "ZERO"
        elif amount > Decimal("0.00"):
            direction = "INCOMING"
        else:
            direction = "OUTGOING"

        vs = normalize_vs(_col_val(item, "column5"))
        ks = re.sub(r"\D+", "", str(_col_val(item, "column4") or ""))[:10]
        ss = re.sub(r"\D+", "", str(_col_val(item, "column6") or ""))[:10]
        cp_masked = mask_counterparty(_col_val(item, "column2"), _col_val(item, "column3"), _col_val(item, "column10"))
        raw_msg = _col_val(item, "column16") or _col_val(item, "column25") or _col_val(item, "column7") or ""
        msg_clean = sanitize_bank_text(raw_msg, max_len=160)

        parsed_txs.append(
            ParsedFioTransaction(
                fio_tx_id=fio_tx_id,
                tx_date=tx_date,
                amount_czk=amount,
                currency=tx_cur,
                direction=direction,
                vs=vs,
                ks=ks,
                ss=ss,
                counterparty_masked=cp_masked,
                message_sanitized=msg_clean,
            )
        )

    return ParsedFioStatement(
        account_number=account_number,
        currency=currency,
        closing_balance_czk=closing_balance,
        date_start=date_start,
        date_end=date_end,
        transactions=tuple(parsed_txs),
    )


def _sql_lit(value: Any) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _sql_num(value: Decimal) -> str:
    return str(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


@dataclass
class InMemoryFioStore:
    """Paměťový backend pro rychlé deterministické testy párování a idempotence."""

    vydane_faktury: list[dict[str, Any]] = field(default_factory=list)
    obchodni_faktury: list[dict[str, Any]] = field(default_factory=list)
    ucetni_zustatky: list[dict[str, Any]] = field(default_factory=list)
    fio_pohyby: dict[str, dict[str, Any]] = field(default_factory=dict)
    sync_runs: list[dict[str, Any]] = field(default_factory=list)

    def has_tx(self, fio_tx_id: str) -> bool:
        return fio_tx_id in self.fio_pohyby

    def find_open_vydana_faktura_by_vs(self, vs: str) -> dict[str, Any] | None:
        if not vs:
            return None
        for row in self.vydane_faktury:
            inv_digits = normalize_vs(row.get("invoice_id"))
            spis_digits = normalize_vs(row.get("spis_id"))
            if vs in (inv_digits, spis_digits) or str(row.get("invoice_id")) == vs:
                if str(row.get("status") or "").lower() not in {"uhrazena", "paid", "storno", "cancelled"}:
                    return row
        return None

    def find_open_obchodni_faktura_by_vs(self, vs: str) -> dict[str, Any] | None:
        if not vs:
            return None
        for row in self.obchodni_faktury:
            if row.get("uhrazeno"):
                continue
            if normalize_vs(row.get("cislo")) == vs or str(row.get("cislo")) == vs:
                return row
        return None

    def apply_tx_record(
        self,
        record: dict[str, Any],
        *,
        invoice_update: dict[str, Any] | None = None,
    ) -> bool:
        tx_id = record["fio_tx_id"]
        if tx_id in self.fio_pohyby:
            return False
        self.fio_pohyby[tx_id] = dict(record)
        if invoice_update:
            kind = invoice_update["kind"]
            if kind == "vydana_faktura":
                row = next(r for r in self.vydane_faktury if r["invoice_id"] == invoice_update["target_id"])
                row["paid_czk"] = Decimal(str(invoice_update["new_paid_czk"]))
                row["status"] = invoice_update["new_status"]
            elif kind == "obchodni_faktura":
                row = next(r for r in self.obchodni_faktury if str(r["id"]) == str(invoice_update["target_id"]))
                if invoice_update["mark_paid"]:
                    row["uhrazeno"] = True
                    row["uhrazeno_dne"] = invoice_update["tx_date"]
        return True

    def upsert_verified_balance(self, *, account_number: str, closing_balance_czk: Decimal, now_dt: datetime) -> bool:
        source_name = f"fio_ro_api:{account_number}"
        existing = [r for r in self.ucetni_zustatky if r.get("source_name") == source_name and r.get("verified")]
        if existing:
            latest = existing[-1]
            latest_bal = _to_decimal_2(latest["balance_czk"], field_name="balance_czk")
            age = (now_dt - latest["as_of_dt"]).total_seconds()
            if latest_bal == closing_balance_czk and age < 6 * 3600:
                return False
        self.ucetni_zustatky.append(
            {
                "id": len(self.ucetni_zustatky) + 1,
                "source_name": source_name,
                "balance_czk": closing_balance_czk,
                "min_reserve_czk": Decimal("250000.00"),
                "verified": True,
                "as_of": now_dt.isoformat(),
                "as_of_dt": now_dt,
            }
        )
        return True

    def record_sync_run(self, run: dict[str, Any]) -> None:
        self.sync_runs.append(dict(run))


class PgFioStore:
    """Produkční PostgreSQL backend proti `db_erp_lhutnik` (`polarita_finance` + `polarita_vlna34`)."""

    def __init__(
        self,
        *,
        vm: str = DEFAULT_PG_VM,
        database: str = DEFAULT_ERP_DB,
        timeout: int = 45,
        psql_runner: Callable[[str], str] | None = None,
    ) -> None:
        self.vm = vm
        self.database = database
        self.timeout = timeout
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
        done = subprocess.run(cmd, input=sql, capture_output=True, text=True, timeout=self.timeout, check=False)
        if done.returncode != 0:
            detail = (done.stderr or done.stdout or f"rc={done.returncode}").strip()
            raise FioSyncError(f"PostgreSQL dotaz ({self.database}) selhal: {detail}")
        return done.stdout.strip()

    def _query_json(self, sql: str) -> list[dict[str, Any]]:
        raw = self._run_psql(f"SELECT coalesce(json_agg(row_to_json(t)), '[]'::json)::text FROM ({sql}) t;")
        if not raw:
            return []
        return list(json.loads(raw, parse_float=Decimal, parse_int=Decimal))

    def has_tx(self, fio_tx_id: str) -> bool:
        out = self._run_psql(
            f"SELECT EXISTS(SELECT 1 FROM polarita_finance.fio_pohyb WHERE fio_tx_id = {_sql_lit(fio_tx_id)})::text;"
        )
        return out.strip() == "t"

    def find_open_vydana_faktura_by_vs(self, vs: str) -> dict[str, Any] | None:
        if not vs:
            return None
        rows = self._query_json(
            "SELECT invoice_id, spis_id, amount_czk, paid_czk, status "
            "FROM polarita_vlna34.vydana_faktura "
            "WHERE lower(status) NOT IN ('uhrazena', 'paid', 'storno', 'cancelled') "
            f"  AND (invoice_id = {_sql_lit(vs)} "
            f"       OR ltrim(regexp_replace(invoice_id, '[^0-9]', '', 'g'), '0') = {_sql_lit(vs)} "
            f"       OR ltrim(regexp_replace(spis_id, '[^0-9]', '', 'g'), '0') = {_sql_lit(vs)}) "
            "ORDER BY due_date ASC LIMIT 1"
        )
        return rows[0] if rows else None

    def find_open_obchodni_faktura_by_vs(self, vs: str) -> dict[str, Any] | None:
        if not vs:
            return None
        rows = self._query_json(
            "SELECT id::text AS id, cislo, castka_czk "
            "FROM polarita_test_spisy.obchodni_faktura "
            "WHERE NOT uhrazeno "
            f"  AND (cislo = {_sql_lit(vs)} "
            f"       OR ltrim(regexp_replace(cislo, '[^0-9]', '', 'g'), '0') = {_sql_lit(vs)}) "
            "ORDER BY datum_splatnosti ASC LIMIT 1"
        )
        return rows[0] if rows else None

    def apply_tx_record(
        self,
        record: dict[str, Any],
        *,
        invoice_update: dict[str, Any] | None = None,
    ) -> bool:
        """Atomicky zapíše pohyb (ON CONFLICT DO NOTHING) a v téže transakci aktualizuje fakturu."""
        upd_sql = ""
        if invoice_update:
            kind = invoice_update["kind"]
            if kind == "vydana_faktura":
                upd_sql = (
                    "UPDATE polarita_vlna34.vydana_faktura "
                    f"SET paid_czk = {_sql_num(Decimal(str(invoice_update['new_paid_czk'])))}, "
                    f"    status = {_sql_lit(invoice_update['new_status'])}, "
                    "    updated_at = NOW() "
                    f"WHERE invoice_id = {_sql_lit(invoice_update['target_id'])};\n"
                )
            elif kind == "obchodni_faktura" and invoice_update["mark_paid"]:
                upd_sql = (
                    "UPDATE polarita_test_spisy.obchodni_faktura "
                    f"SET uhrazeno = TRUE, uhrazeno_dne = {_sql_lit(invoice_update['tx_date'])}::date "
                    f"WHERE id = {_sql_lit(invoice_update['target_id'])}::uuid;\n"
                )

        # Pouze pokud INSERT reálně vložil nový řádek (nebyl konflikt na fio_tx_id), provede se UPDATE faktury.
        sql = (
            "BEGIN;\n"
            "CREATE TEMP TABLE _fio_ins_res (inserted BOOLEAN NOT NULL) ON COMMIT DROP;\n"
            "DO $$\n"
            "DECLARE v_inserted BIGINT;\n"
            "BEGIN\n"
            "  INSERT INTO polarita_finance.fio_pohyb (\n"
            "    fio_tx_id, account_number, tx_date, amount_czk, currency, direction,\n"
            "    vs, ks, ss, counterparty_masked, message_sanitized,\n"
            "    pairing_status, matched_target_type, matched_target_id,\n"
            "    rounding_diff_czk, overpayment_czk, moodle_enrolment_status, manual_review_required\n"
            "  ) VALUES (\n"
            f"    {_sql_lit(record['fio_tx_id'])}, {_sql_lit(record['account_number'])}, "
            f"{_sql_lit(record['tx_date'])}::date, {_sql_num(record['amount_czk'])}, {_sql_lit(record['currency'])}, "
            f"{_sql_lit(record['direction'])}, {_sql_lit(record['vs'])}, {_sql_lit(record['ks'])}, "
            f"{_sql_lit(record['ss'])}, {_sql_lit(record['counterparty_masked'])}, {_sql_lit(record['message_sanitized'])}, "
            f"{_sql_lit(record['pairing_status'])}, {_sql_lit(record['matched_target_type'])}, {_sql_lit(record['matched_target_id'])}, "
            f"{_sql_num(record['rounding_diff_czk'])}, {_sql_num(record['overpayment_czk'])}, "
            f"{_sql_lit(record['moodle_enrolment_status'])}, {'TRUE' if record['manual_review_required'] else 'FALSE'}\n"
            "  )\n"
            "  ON CONFLICT (fio_tx_id) DO NOTHING\n"
            "  RETURNING id INTO v_inserted;\n"
            "  IF v_inserted IS NOT NULL THEN\n"
            + ("    " + upd_sql.replace("\n", "\n    ") if upd_sql else "    NULL;\n")
            + "    INSERT INTO _fio_ins_res (inserted) VALUES (TRUE);\n"
            "  ELSE\n"
            "    INSERT INTO _fio_ins_res (inserted) VALUES (FALSE);\n"
            "  END IF;\n"
            "END $$;\n"
            "SELECT inserted::text FROM _fio_ins_res LIMIT 1;\n"
            "COMMIT;"
        )
        out = self._run_psql(sql)
        return out.strip().lower().splitlines()[-1] in {"t", "true"} if out.strip() else False

    def upsert_verified_balance(self, *, account_number: str, closing_balance_czk: Decimal, now_dt: datetime) -> bool:
        source_name = f"fio_ro_api:{account_number}"
        rows = self._query_json(
            "SELECT id, balance_czk, EXTRACT(EPOCH FROM (NOW() - as_of)) AS age_s "
            "FROM polarita_vlna34.ucetni_zustatek "
            f"WHERE source_name = {_sql_lit(source_name)} AND verified = TRUE "
            "ORDER BY as_of DESC, id DESC LIMIT 1"
        )
        if rows:
            latest_bal = _to_decimal_2(rows[0]["balance_czk"], field_name="balance_czk")
            age_s = float(rows[0].get("age_s") or 0.0)
            if latest_bal == closing_balance_czk and age_s < 6 * 3600:
                return False
        self._run_psql(
            "INSERT INTO polarita_vlna34.ucetni_zustatek (balance_czk, source_name, as_of, verified) "
            f"VALUES ({_sql_num(closing_balance_czk)}, {_sql_lit(source_name)}, {_sql_lit(now_dt.isoformat())}::timestamptz, TRUE);"
        )
        return True

    def record_sync_run(self, run: dict[str, Any]) -> None:
        http_st = "NULL" if run.get("http_status") is None else str(int(run["http_status"]))
        bal_sql = (
            "NULL"
            if run.get("closing_balance_czk") is None
            else _sql_num(Decimal(str(run["closing_balance_czk"])))
        )
        self._run_psql(
            "INSERT INTO polarita_finance.fio_sync_beh ("
            "started_at, finished_at, mode, http_status, closing_balance_czk, "
            "tx_fetched, tx_new, tx_paired, status, error_sanitized"
            ") VALUES ("
            f"{_sql_lit(run['started_at'])}::timestamptz, {_sql_lit(run['finished_at'])}::timestamptz, "
            f"{_sql_lit(run['mode'])}, {http_st}, {bal_sql}, "
            f"{int(run.get('tx_fetched') or 0)}, {int(run.get('tx_new') or 0)}, "
            f"{int(run.get('tx_paired') or 0)}, {_sql_lit(run['status'])}, "
            f"{_sql_lit(sanitize_bank_text(run.get('error_sanitized') or '', max_len=300))}"
            ");"
        )


def _evaluate_invoice_match(
    amount: Decimal,
    total_czk: Decimal,
    already_paid: Decimal,
) -> tuple[str, Decimal, Decimal, bool, bool]:
    """Vyhodnotí shodu příchozí úhrady vůči zbývající částce faktury (Rule 4 scénáře)."""
    remaining = (total_czk - already_paid).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if remaining <= Decimal("0.00"):
        return "OVERPAYMENT", Decimal("0.00"), amount, True, True
    diff = (amount - remaining).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if diff == Decimal("0.00"):
        return "EXACT_VS_AMOUNT", Decimal("0.00"), Decimal("0.00"), True, False
    if abs(diff) <= ROUNDING_TOLERANCE_CZK:
        return "ROUNDING_MATCH", diff, Decimal("0.00"), True, False
    if diff < -ROUNDING_TOLERANCE_CZK:
        return "PARTIAL_PAYMENT", Decimal("0.00"), Decimal("0.00"), False, False
    return "OVERPAYMENT", Decimal("0.00"), diff, True, True


def _pair_with_medusa(
    tx: ParsedFioTransaction,
    *,
    account_number: str,
    order_store: Any,
    enrol_callback: Callable[..., Any] | None,
) -> dict[str, Any] | None:
    if not tx.vs or order_store is None:
        return None
    import polarita_info_posta as pip  # noqa: PLC0415

    avizo = pip.ParsedCsPaymentAvizo(
        tx_id=f"fio:{tx.fio_tx_id}",
        message_id=f"fio:{tx.fio_tx_id}",
        imap_uid=0,
        account=account_number,
        direction="INCOMING",
        amount_hellers=int((tx.amount_czk * 100).to_integral_value(rounding=ROUND_HALF_UP)),
        amount_czk=float(tx.amount_czk),
        currency=tx.currency,
        vs=tx.vs,
        ks=tx.ks,
        ss=tx.ss,
        payment_date=tx.tx_date,
        sender_account=tx.counterparty_masked,
        sender_name=tx.counterparty_masked,
        message_for_recipient=tx.message_sanitized,
        raw_subject="Fio banka Read-Only API",
        has_bank_tx_id=True,
        mail_origin_verified=True,
        bank_settlement_confirmed=True,
        settlement_source="fio_ro_api_confirmed",
    )
    res = pip.pair_cs_payment_avizo(
        avizo,
        order_store=order_store,
        enrol_callback=enrol_callback,
        dry_run=False,
        require_bank_settlement=True,
    )
    status = str(res.get("status") or "").strip().lower()
    if status == "unmatched":
        return None
    return res


def classify_and_apply_transaction(
    tx: ParsedFioTransaction,
    *,
    account_number: str,
    store: Any,
    order_store: Any | None = None,
    enrol_callback: Callable[..., Any] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Deterministicky zařadí a zaúčtuje jeden Fio pohyb (idempotentně dle fio_tx_id)."""
    if store.has_tx(tx.fio_tx_id):
        return {
            "fio_tx_id": tx.fio_tx_id,
            "duplicate": True,
            "applied": False,
            "pairing_status": "DUPLICATE_IGNORED",
        }

    record: dict[str, Any] = {
        "fio_tx_id": tx.fio_tx_id,
        "account_number": account_number,
        "tx_date": tx.tx_date,
        "amount_czk": tx.amount_czk,
        "currency": tx.currency,
        "direction": tx.direction,
        "vs": tx.vs,
        "ks": tx.ks,
        "ss": tx.ss,
        "counterparty_masked": tx.counterparty_masked,
        "message_sanitized": tx.message_sanitized,
        "pairing_status": "UNMATCHED",
        "matched_target_type": "none",
        "matched_target_id": "",
        "rounding_diff_czk": Decimal("0.00"),
        "overpayment_czk": Decimal("0.00"),
        "moodle_enrolment_status": "not_applicable",
        "manual_review_required": False,
    }
    invoice_update: dict[str, Any] | None = None

    if tx.direction == "ZERO":
        record["pairing_status"] = "ZERO_IGNORED"
    elif tx.direction == "OUTGOING":
        record["pairing_status"] = "OUTGOING"
    elif tx.currency != "CZK":
        record["pairing_status"] = "CONFLICT_REVIEW"
        record["manual_review_required"] = True
    else:
        vydana = store.find_open_vydana_faktura_by_vs(tx.vs)
        if vydana is not None:
            total_czk = _to_decimal_2(vydana["amount_czk"], field_name="amount_czk")
            already_paid = _to_decimal_2(vydana.get("paid_czk") or 0, field_name="paid_czk")
            p_status, r_diff, over_amt, mark_paid, manual_rev = _evaluate_invoice_match(
                tx.amount_czk, total_czk, already_paid
            )
            new_paid = (already_paid + tx.amount_czk).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            new_inv_status = "uhrazena" if mark_paid else "castecne_uhrazena"
            record.update(
                {
                    "pairing_status": p_status,
                    "matched_target_type": "vydana_faktura",
                    "matched_target_id": str(vydana["invoice_id"]),
                    "rounding_diff_czk": r_diff,
                    "overpayment_czk": over_amt,
                    "manual_review_required": manual_rev,
                }
            )
            invoice_update = {
                "kind": "vydana_faktura",
                "target_id": str(vydana["invoice_id"]),
                "new_paid_czk": new_paid,
                "new_status": new_inv_status,
                "tx_date": tx.tx_date,
            }
        else:
            obchodni = store.find_open_obchodni_faktura_by_vs(tx.vs)
            if obchodni is not None:
                total_czk = _to_decimal_2(obchodni["castka_czk"], field_name="castka_czk")
                p_status, r_diff, over_amt, mark_paid, manual_rev = _evaluate_invoice_match(
                    tx.amount_czk, total_czk, Decimal("0.00")
                )
                record.update(
                    {
                        "pairing_status": p_status,
                        "matched_target_type": "obchodni_faktura",
                        "matched_target_id": str(obchodni["id"]),
                        "rounding_diff_czk": r_diff,
                        "overpayment_czk": over_amt,
                        "manual_review_required": manual_rev or (not mark_paid),
                    }
                )
                invoice_update = {
                    "kind": "obchodni_faktura",
                    "target_id": str(obchodni["id"]),
                    "mark_paid": mark_paid,
                    "tx_date": tx.tx_date,
                }
            elif order_store is not None and tx.vs:
                med = _pair_with_medusa(
                    tx,
                    account_number=account_number,
                    order_store=order_store,
                    enrol_callback=enrol_callback,
                )
                if med is not None:
                    med_status = str(med.get("status") or "").strip().lower()
                    med_pay_status = str(med.get("payment_status") or "").strip().lower()
                    overpaid_val = Decimal(str(med.get("overpaid_czk") or 0))
                    enrol_st = str(med.get("enrolment_status") or ("enrolled" if med.get("enrolment_completed") else "not_applicable"))
                    if overpaid_val > Decimal("0.00") or "overpayment" in med_status:
                        pair_st = "OVERPAYMENT"
                    elif "partial" in med_status or med_pay_status == "partial":
                        pair_st = "PARTIAL_PAYMENT"
                    elif bool(med.get("matched")) and med_status in {"paired_full", "paired_rounding", "paid", "already_paid"} and not med.get("retry_required"):
                        pair_st = "MEDUSA_MOODLE_PAIRED"
                    else:
                        pair_st = "CONFLICT_REVIEW"
                    record.update(
                        {
                            "pairing_status": pair_st,
                            "matched_target_type": "medusa_order",
                            "matched_target_id": str(med.get("order_id") or tx.vs),
                            "overpayment_czk": max(Decimal("0.00"), overpaid_val.quantize(Decimal("0.01"))),
                            "moodle_enrolment_status": enrol_st,
                            "manual_review_required": bool(med.get("manual_review_required", pair_st in {"OVERPAYMENT", "CONFLICT_REVIEW"})),
                        }
                    )

    if dry_run:
        return {
            "fio_tx_id": tx.fio_tx_id,
            "duplicate": False,
            "applied": False,
            "dry_run": True,
            "pairing_status": record["pairing_status"],
            "matched_target_type": record["matched_target_type"],
            "matched_target_id": record["matched_target_id"],
        }

    applied = store.apply_tx_record(record, invoice_update=invoice_update)
    return {
        "fio_tx_id": tx.fio_tx_id,
        "duplicate": not applied,
        "applied": applied,
        "pairing_status": record["pairing_status"] if applied else "DUPLICATE_IGNORED",
        "matched_target_type": record["matched_target_type"],
        "matched_target_id": record["matched_target_id"],
        "moodle_enrolment_status": record["moodle_enrolment_status"],
    }


def run_sync(
    config: FioConfig,
    *,
    client: FioReadOnlyClient,
    store: Any,
    order_store: Any | None = None,
    enrol_callback: Callable[..., Any] | None = None,
    mode: str = "last",
    days: int | None = None,
    dry_run: bool = False,
    now_dt: datetime | None = None,
) -> dict[str, Any]:
    """Provede celý synchronizační cyklus Fio Read-Only API -> DB -> /cashflow."""
    started = now_dt or datetime.now(timezone.utc)
    eff_mode = "periods" if (days is not None and days > 0) else mode
    date_from = None
    date_to = None
    if eff_mode == "periods":
        end_d = started.astimezone(timezone.utc).date()
        span = max(1, int(days or 30)) - 1
        start_d = end_d - timedelta(days=span)
        date_from = start_d.isoformat()
        date_to = end_d.isoformat()

    http_status: int | None = None
    closing_balance: Decimal | None = None
    tx_fetched = 0
    tx_new = 0
    tx_paired = 0
    balance_updated = False
    tx_results: list[dict[str, Any]] = []

    try:
        http_status, raw = client.fetch_raw_statement(
            config, mode=eff_mode, date_from=date_from, date_to=date_to
        )
        stmt = parse_fio_statement_json(raw, fallback_account=config.account_number)
        closing_balance = stmt.closing_balance_czk
        tx_fetched = len(stmt.transactions)

        for tx in stmt.transactions:
            res = classify_and_apply_transaction(
                tx,
                account_number=stmt.account_number,
                store=store,
                order_store=order_store,
                enrol_callback=enrol_callback,
                dry_run=dry_run,
            )
            tx_results.append(res)
            if res.get("applied"):
                tx_new += 1
                if res.get("pairing_status") in {
                    "EXACT_VS_AMOUNT",
                    "ROUNDING_MATCH",
                    "MEDUSA_MOODLE_PAIRED",
                }:
                    tx_paired += 1

        if not dry_run:
            balance_updated = store.upsert_verified_balance(
                account_number=stmt.account_number,
                closing_balance_czk=stmt.closing_balance_czk,
                now_dt=started,
            )

        finished = datetime.now(timezone.utc)
        run_summary = {
            "ok": True,
            "status": "OK",
            "payment_executed": FioReadOnlyClient.payment_executed,
            "mode": "dry_run" if dry_run else eff_mode,
            "account_number": stmt.account_number,
            "currency": stmt.currency,
            "http_status": http_status,
            "closing_balance_czk": str(stmt.closing_balance_czk),
            "balance_snapshot_inserted": balance_updated,
            "date_start": stmt.date_start,
            "date_end": stmt.date_end,
            "tx_fetched": tx_fetched,
            "tx_new": tx_new,
            "tx_paired": tx_paired,
            "started_at": started.isoformat(timespec="seconds"),
            "finished_at": finished.isoformat(timespec="seconds"),
            "error_sanitized": "",
        }
        if not dry_run:
            store.record_sync_run(run_summary)
        return run_summary

    except FioRateLimitError as exc:
        finished = datetime.now(timezone.utc)
        err_clean = redact_fio_token(str(exc), config.api_token)
        run_summary = {
            "ok": True,
            "status": "RATE_LIMITED",
            "payment_executed": FioReadOnlyClient.payment_executed,
            "mode": "dry_run" if dry_run else eff_mode,
            "account_number": config.account_number,
            "http_status": 409 if "409" in err_clean else None,
            "closing_balance_czk": None,
            "tx_fetched": 0,
            "tx_new": 0,
            "tx_paired": 0,
            "started_at": started.isoformat(timespec="seconds"),
            "finished_at": finished.isoformat(timespec="seconds"),
            "error_sanitized": err_clean,
        }
        if not dry_run:
            store.record_sync_run(run_summary)
        return run_summary

    except Exception as exc:
        finished = datetime.now(timezone.utc)
        err_clean = redact_fio_token(f"{type(exc).__name__}: {exc}", config.api_token)
        status_label = "PARSE_ERROR" if isinstance(exc, FioParseError) else "BANK_ERROR"
        run_summary = {
            "ok": False,
            "status": status_label,
            "payment_executed": FioReadOnlyClient.payment_executed,
            "mode": "dry_run" if dry_run else eff_mode,
            "account_number": config.account_number,
            "http_status": http_status,
            "closing_balance_czk": None,
            "tx_fetched": tx_fetched,
            "tx_new": tx_new,
            "tx_paired": tx_paired,
            "started_at": started.isoformat(timespec="seconds"),
            "finished_at": finished.isoformat(timespec="seconds"),
            "error_sanitized": err_clean,
        }
        if not dry_run:
            try:
                store.record_sync_run(run_summary)
            except Exception:
                pass
        return run_summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Synchronizace Fio banka Read-Only API (POL-295).")
    parser.add_argument("--sync", action="store_true", help="Stáhne výpis a spáruje příchozí platby.")
    parser.add_argument("--dry-run", action="store_true", help="Pouze čte a klasifikuje bez zápisu do DB.")
    parser.add_argument("--mode", choices=("last", "periods"), default="last")
    parser.add_argument("--days", type=int, default=None, help="Počet dnů zpět pro režim periods.")
    parser.add_argument("--json", action="store_true", help="Vytiskne strukturovaný JSON výstup bez tajemství.")
    parser.add_argument("--state-file", default=str(DEFAULT_STATE_PATH))
    return parser


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)
    args = build_parser().parse_args(argv)
    if not args.sync and not args.dry_run:
        args.dry_run = True

    if os.getuid() != 0:
        print("Vyžadován root (pro čtení OpenBao AppRole v RAM).", file=sys.stderr)
        return 1

    lock_path = Path("/run/polarita-fio-ro-sync.lock")
    with lock_path.open("a", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh, fcntl.LOCK_EX)
        config = load_fio_config_from_openbao()
        client = FioReadOnlyClient(state_path=Path(args.state_file))
        store = PgFioStore()

        order_store = None
        enrol_cb = None
        try:
            import polarita_info_posta as pip  # noqa: PLC0415

            order_store = pip.PgMedusaOrderPaymentStore(eshop_database=DEFAULT_ESHOP_DB)
            enrol_cb = pip.enrol_paid_order_in_moodle
        except Exception as exc:
            order_store = None
            print(f"VAROVANI: Medusa/Moodle bridge neni dostupny: {exc}", file=sys.stderr)

        result = run_sync(
            config,
            client=client,
            store=store,
            order_store=order_store,
            enrol_callback=enrol_cb,
            mode=args.mode,
            days=args.days,
            dry_run=bool(args.dry_run),
        )
        # Pojistka proti případnému úniku tokenu v serializovaném JSON výstupu.
        out_json = redact_fio_token(json.dumps(result, ensure_ascii=False, indent=2), config.api_token)
        if args.json or True:
            print(out_json)
        return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
