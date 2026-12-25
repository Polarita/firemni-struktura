#!/usr/bin/env python3
"""Zero-trust platební most Comgate + Medusa -> Moodle + daňové doklady (POL-294 / POL-300).

Bezpečnostní záruky:
- Výchozí stav bez údajů v OpenBao (`test/data/agent-13001`, AppRole `13001-eshop`)
  nebo při `comgate_mode == "paused"` je fail-closed `PAUSED` (nulová síťová komunikace).
- Pevně ukotvené HTTPS URL (`https://payments.comgate.cz/v1.0/{create,status}`), blokované
  přesměrování (`_NoRedirectHandler`), konstantně-časové `hmac.compare_digest` ověření
  `merchant`/`secret` i povinné server-to-server ověření přes `/v1.0/status`.
- Částky vždy autoritativně ze serverové DB v haléřích (klient nemůže podvrhnout cenu),
  úplná redakce tajemství (`redact_comgate_secret`), B2C i B2B multi-seat zápis (`POL-223`)
  a atomické číslování daňových dokladů `FAK-RRRR-NNNNN`.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import ssl
import subprocess
import sys
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

DEFAULT_OPENBAO_BIN_DIR = "/srv/polarita/infra/openbao-test/bin"
OPENBAO_SLOT_PATH = "test/data/agent-13001"
OPENBAO_ROLE = "13001-eshop"
DEFAULT_PG_VM = "postgres-test"
DEFAULT_ERP_DB = "db_erp_lhutnik"
DEFAULT_ESHOP_DB = "db_eshop"
DEFAULT_WEBHOOK_BIND = ("10.239.31.1", 18226)
DEFAULT_INTERNAL_BIND = ("10.239.32.1", 18226)
DEFAULT_HTTP_TIMEOUT_S = 20.0
MAX_HTTP_BODY_BYTES = 64 * 1024
MAX_RESPONSE_BYTES = 1024 * 1024
PRAGUE_TZ = ZoneInfo("Europe/Prague")

COMGATE_CREATE_URL = "https://payments.comgate.cz/v1.0/create"
COMGATE_STATUS_URL = "https://payments.comgate.cz/v1.0/status"
ALLOWED_COMGATE_HOSTS: frozenset[str] = frozenset({"payments.comgate.cz"})
ALLOWED_COMGATE_PATHS: frozenset[str] = frozenset({"/v1.0/create", "/v1.0/status"})
ALLOWED_MODES: frozenset[str] = frozenset({"paused", "test", "live"})

COURSE_HANDLE_MAP: dict[str, str] = {
    "kurz-akad-poucena": "AKAD-POUCENA",
    "kurz-akad-e2a-elektro": "AKAD-E2A-ELEKTRO",
    "kurz-akad-e2a-vedouci": "AKAD-E2A-VEDOUCI",
    "kurz-akad-trenazer-rt": "AKAD-TRENAZER-RT",
}

_ORDER_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_TRANS_ID_RE = re.compile(r"^[A-Za-z0-9._-]{4,128}$")
_MERCHANT_RE = re.compile(r"^[A-Za-z0-9._-]{2,64}$")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")

_PAID_STATUSES = frozenset({"PAID"})
_PENDING_STATUSES = frozenset({"PENDING", "AUTHORIZED"})
_CANCELLED_STATUSES = frozenset({"CANCELLED"})
_REFUNDED_STATUSES = frozenset({"REFUNDED"})


class ComgateBridgeError(RuntimeError):
    """Obecná chyba Comgate mostu."""


class ComgateSecurityError(ComgateBridgeError):
    """Porušení bezpečnostních zámků (URL, redirect, auth, tajemství)."""


class ComgateValidationError(ComgateBridgeError):
    """Neplatný vstup objednávky nebo částky."""


class ComgateMismatchError(ComgateBridgeError):
    """Nesoulad částky, měny nebo refId mezi objednávkou a odpovědí Comgate."""


class ComgateHttpError(ComgateBridgeError):
    """Chyba síťové komunikace proti Comgate."""

    def __init__(self, message: str, *, http_status: int | None = None) -> None:
        super().__init__(message)
        self.http_status = http_status


@dataclass(frozen=True)
class ComgateConfig:
    merchant: str = ""
    secret: str = ""
    mode: str = "paused"

    def has_credentials(self) -> bool:
        return bool(self.merchant.strip() and self.secret)

    def is_active(self) -> bool:
        return self.mode in {"test", "live"} and self.has_credentials()

    def is_test_mode(self) -> bool:
        return self.mode != "live"

    def __repr__(self) -> str:
        return f"ComgateConfig(merchant={self.merchant!r}, secret='[REDACTED]', mode={self.mode!r})"


def redact_comgate_secret(text: Any, secret: str = "", merchant: str = "") -> str:
    out = "" if text is None else str(text)
    needles: list[str] = []
    for item in (secret, merchant):
        val = str(item or "")
        if not val:
            continue
        needles.append(val)
        json_esc = json.dumps(val, ensure_ascii=False)[1:-1]
        if json_esc and json_esc != val:
            needles.append(json_esc)
        for enc in (urllib.parse.quote(val, safe=""), urllib.parse.quote_plus(val)):
            if enc and enc != val:
                needles.append(enc)
    for needle in sorted({n for n in needles if n}, key=len, reverse=True):
        out = out.replace(needle, "[REDACTED]")
    return out


def _redact_obj(val: Any, secret: str = "", merchant: str = "") -> Any:
    if isinstance(val, str):
        return redact_comgate_secret(val, secret, merchant)
    if isinstance(val, list):
        return [_redact_obj(v, secret, merchant) for v in val]
    if isinstance(val, dict):
        return {k: _redact_obj(v, secret, merchant) for k, v in val.items()}
    return val


def validate_comgate_url(url: str) -> str:
    raw = str(url or "")
    if not raw or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in raw):
        raise ComgateSecurityError("Comgate URL obsahuje nepovolené bílé nebo řídicí znaky.")
    parts = urllib.parse.urlsplit(raw)
    if parts.scheme.lower() != "https":
        raise ComgateSecurityError("Comgate komunikace smí používat výhradně HTTPS.")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ComgateSecurityError("Comgate URL nesmí obsahovat userinfo, query ani fragment.")
    if parts.port is not None and parts.port != 443:
        raise ComgateSecurityError("Comgate URL smí používat výhradně port 443.")
    if (parts.hostname or "").lower() not in ALLOWED_COMGATE_HOSTS:
        raise ComgateSecurityError(f"Nepovolená doména platební brány: {parts.hostname!r}")
    if ".." in parts.path or parts.path not in ALLOWED_COMGATE_PATHS:
        raise ComgateSecurityError(f"Nepovolená cesta platební brány: {parts.path!r}")
    return raw


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Nikdy nenásleduje HTTP 3xx přesměrování."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN201
        del req, fp, code, msg, headers, newurl
        return None


def _to_halere(major_amount: Any, *, field_name: str = "amount") -> int:
    try:
        dec = Decimal(str(major_amount))
    except (InvalidOperation, ValueError) as exc:
        raise ComgateValidationError(f"Neplatná peněžní hodnota ({field_name}).") from exc
    if not dec.is_finite():
        raise ComgateValidationError(f"Nekonečná hodnota ({field_name}) není povolena.")
    return int((dec * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def validate_comgate_redirect_url(url: str) -> str:
    raw = str(url or "")
    if not raw or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in raw):
        raise ComgateSecurityError("Comgate redirect URL obsahuje nepovolené bílé nebo řídicí znaky.")
    parts = urllib.parse.urlsplit(raw)
    if parts.scheme.lower() != "https":
        raise ComgateSecurityError("Comgate redirect URL smí používat výhradně HTTPS.")
    if parts.username or parts.password:
        raise ComgateSecurityError("Comgate redirect URL nesmí obsahovat userinfo.")
    if parts.port is not None and parts.port != 443:
        raise ComgateSecurityError("Comgate redirect URL smí používat výhradně port 443.")
    if (parts.hostname or "").lower() not in ALLOWED_COMGATE_HOSTS:
        raise ComgateSecurityError(f"Nepovolená doména redirect URL Comgate: {parts.hostname!r}")
    return raw


def _compute_line_vat(line_gross_h: int, vat_rate: Decimal) -> tuple[int, int]:
    divisor = Decimal("1") + (vat_rate / Decimal("100"))
    if divisor <= Decimal("0"):
        raise ComgateValidationError("Sazba DPH nesmí být záporná.")
    sub_h = int((Decimal(line_gross_h) / divisor).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return sub_h, line_gross_h - sub_h


def compute_tax_breakdown(items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Deterministicky spočítá haléřový rozpis po položkách (základ dle sazby DPH, DPH, PHE, celkem)."""
    if not items:
        raise ComgateValidationError("Objednávka neobsahuje žádné položky.")

    subtotal_h = 0
    vat_h = 0
    phe_h = 0
    normalized_items: list[dict[str, Any]] = []

    for it in items:
        qty = int(it.get("quantity") or 0)
        if qty <= 0:
            raise ComgateValidationError("Množství položky musí být kladné.")
        if "unit_price_halere" in it:
            unit_h = int(it["unit_price_halere"])
        else:
            unit_h = _to_halere(it.get("unit_price") or 0, field_name="unit_price")
        if unit_h < 0:
            raise ComgateValidationError("Jednotková cena nesmí být záporná.")

        if "phe_unit_halere" in it:
            phe_unit_h = int(it["phe_unit_halere"] or 0)
        elif it.get("phe_czk") is not None:
            phe_unit_h = _to_halere(it.get("phe_czk") or 0, field_name="phe_czk")
        else:
            phe_unit_h = 0
        if phe_unit_h < 0:
            raise ComgateValidationError("PHE nesmí být záporné.")

        vat_rate = Decimal(str(it.get("vat_rate_pct") if it.get("vat_rate_pct") is not None else "21"))
        line_gross_h = qty * unit_h
        line_phe_h = qty * phe_unit_h
        line_sub_h, line_vat_h = _compute_line_vat(line_gross_h, vat_rate)
        subtotal_h += line_sub_h
        vat_h += line_vat_h
        phe_h += line_phe_h
        normalized_items.append({
            "title": str(it.get("title") or "Položka").strip()[:160],
            "handle": str(it.get("handle") or it.get("product_handle") or "").strip()[:128],
            "quantity": qty,
            "unit_price_halere": unit_h,
            "phe_unit_halere": phe_unit_h,
            "vat_rate_pct": str(vat_rate),
            "line_total_halere": line_gross_h + line_phe_h,
        })

    total_h = subtotal_h + vat_h + phe_h
    if total_h <= 0:
        raise ComgateValidationError("Celková částka objednávky musí být větší než 0 haléřů.")

    return {
        "subtotal_halere": subtotal_h,
        "vat_halere": vat_h,
        "phe_halere": phe_h,
        "total_halere": total_h,
        "items": normalized_items,
    }


def _parse_kv_response(raw_bytes: bytes) -> dict[str, str]:
    text = raw_bytes.decode("utf-8", errors="replace").strip()
    if not text:
        raise ComgateHttpError("Prázdná odpověď od platební brány Comgate.")
    parsed = urllib.parse.parse_qs(text, keep_blank_values=True)
    return {k: (vals[0] if vals else "") for k, vals in parsed.items()}


class ComgateHttpClient:
    """Strict HTTPS form-POST klient pro Comgate REST v1.0 (`/create` a `/status`)."""

    def __init__(self, *, opener: Any = None, timeout_s: float = DEFAULT_HTTP_TIMEOUT_S) -> None:
        if opener is None:
            ssl_ctx = ssl.create_default_context()
            self._opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                _NoRedirectHandler(),
                urllib.request.HTTPSHandler(context=ssl_ctx),
            )
        else:
            self._opener = opener
        self.timeout_s = float(timeout_s)

    def _post_form(self, url: str, fields: Mapping[str, str], config: ComgateConfig) -> dict[str, str]:
        safe_url = validate_comgate_url(url)
        body = urllib.parse.urlencode(fields).encode("utf-8")
        req = urllib.request.Request(
            safe_url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
                "User-Agent": "Polarita-Comgate-Bridge/5.7",
            },
        )
        try:
            with self._opener.open(req, timeout=self.timeout_s) as resp:
                status = int(getattr(resp, "status", 200))
                if 300 <= status < 400:
                    raise ComgateSecurityError(f"HTTP přesměrování ({status}) v Comgate je zakázáno.")
                raw = resp.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            try:
                code = int(exc.code)
                if 300 <= code < 400:
                    raise ComgateSecurityError(f"HTTP přesměrování ({code}) v Comgate je zakázáno.") from exc
                safe_msg = redact_comgate_secret(str(exc), config.secret, config.merchant)
                raise ComgateHttpError(f"Comgate HTTP {code}: {safe_msg}", http_status=code) from exc
            finally:
                exc.close()
        except ComgateSecurityError:
            raise
        except Exception as exc:
            safe_msg = redact_comgate_secret(str(exc), config.secret, config.merchant)
            raise ComgateHttpError(f"Comgate síťová chyba: {safe_msg}", http_status=503) from exc

        if len(raw) > MAX_RESPONSE_BYTES:
            raise ComgateHttpError("Odpověď Comgate překročila bezpečnostní limit.", http_status=502)
        return _parse_kv_response(raw)

    def create_payment(
        self,
        config: ComgateConfig,
        *,
        order_id: str,
        amount_halere: int,
        currency: str,
        label: str,
        email: str,
        ref_id: str,
    ) -> dict[str, str]:
        if not config.is_active():
            raise ComgateSecurityError("Platební brána Comgate je pozastavena nebo nemá přihlašovací údaje.")
        if amount_halere <= 0:
            raise ComgateValidationError("Částka pro založení platby musí být kladná.")
        fields = {
            "merchant": config.merchant,
            "secret": config.secret,
            "price": str(int(amount_halere)),
            "curr": currency.upper(),
            "label": str(label or f"Polarita {order_id}")[:16],
            "refId": ref_id,
            "email": email,
            "method": "ALL",
            "country": "CZ",
            "lang": "cs",
            "prepareOnly": "true",
            "test": "true" if config.is_test_mode() else "false",
        }
        data = self._post_form(COMGATE_CREATE_URL, fields, config)
        if data.get("code") != "0" or not data.get("transId") or not data.get("redirect"):
            msg = redact_comgate_secret(data.get("message") or "Neznámá chyba založení platby", config.secret, config.merchant)
            raise ComgateHttpError(f"Comgate create selhal (code={data.get('code')}): {msg}", http_status=502)
        safe_redirect = validate_comgate_redirect_url(data["redirect"].strip())
        return {
            "transId": data["transId"].strip(),
            "redirect": safe_redirect,
        }

    def check_status(self, config: ComgateConfig, *, trans_id: str) -> dict[str, str]:
        if not config.is_active():
            raise ComgateSecurityError("Platební brána Comgate je pozastavena nebo nemá přihlašovací údaje.")
        clean_tx = str(trans_id or "").strip()
        if not _TRANS_ID_RE.fullmatch(clean_tx):
            raise ComgateValidationError("Neplatný identifikátor transakce transId.")
        data = self._post_form(
            COMGATE_STATUS_URL,
            {"merchant": config.merchant, "secret": config.secret, "transId": clean_tx},
            config,
        )
        if data.get("code") != "0":
            msg = redact_comgate_secret(data.get("message") or "Chyba /status", config.secret, config.merchant)
            raise ComgateHttpError(f"Comgate status selhal (code={data.get('code')}): {msg}", http_status=502)
        return data


@contextmanager
def _openbao_session(bin_dir: str = DEFAULT_OPENBAO_BIN_DIR):
    if bin_dir not in sys.path:
        sys.path.insert(0, bin_dir)
    import pristupy as p  # type: ignore

    if (p.WORK / "uzamceno").exists() or not (p.VAULT / "inicializovano").exists():
        raise ComgateSecurityError("OpenBao trezor není odemčený a inicializovaný.")

    p.HTTP = p.build_opener(
        p.ProxyHandler({}),
        p.HTTPSHandler(context=ssl.create_default_context(cafile=str(p.WORK / "ca.crt"))),
    )
    manager = p.login(p.recover("bao-sprava"))
    try:
        yield p, manager
    finally:
        try:
            p.request("POST", "auth/token/revoke-self", {}, manager)
        except Exception:
            pass


def load_comgate_config_from_openbao(bin_dir: str = DEFAULT_OPENBAO_BIN_DIR) -> ComgateConfig:
    with _openbao_session(bin_dir) as (p, manager):
        with p.relace(p.credentials(OPENBAO_ROLE, manager)) as tok:
            res = p.request("GET", OPENBAO_SLOT_PATH, None, tok)
            data = (res.get("data") or {}).get("data") or {}
    merchant = str(data.get("comgate_merchant") or "").strip()
    secret = str(data.get("comgate_secret") or "")
    mode = str(data.get("comgate_mode") or "paused").strip().lower()
    if mode not in ALLOWED_MODES:
        mode = "paused"
    if not merchant or not secret:
        mode = "paused"
    return ComgateConfig(merchant=merchant, secret=secret, mode=mode)


def store_comgate_credentials_to_openbao(
    payload: Mapping[str, Any],
    *,
    bin_dir: str = DEFAULT_OPENBAO_BIN_DIR,
) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise ValueError("Vstupní payload musí být JSON objekt.")
    merchant = str(payload.get("merchant") or "").strip()
    secret = str(payload.get("secret") or "")
    mode = str(payload.get("mode") or "test").strip().lower()
    if not _MERCHANT_RE.fullmatch(merchant):
        raise ValueError("Neplatné Comgate merchant ID.")
    if not secret or _CTRL_RE.search(secret):
        raise ValueError("Neplatný Comgate secret.")
    if mode not in ALLOWED_MODES:
        raise ValueError("Režim Comgate musí být 'paused', 'test' nebo 'live'.")

    with _openbao_session(bin_dir) as (p, manager):
        with p.relace(p.credentials(OPENBAO_ROLE, manager)) as tok:
            cur = p.request("GET", OPENBAO_SLOT_PATH, None, tok)
            cur_data = dict(((cur.get("data") or {}).get("data")) or {})
            cur_ver = ((cur.get("data") or {}).get("metadata") or {}).get("version")
        if not cur_data.get("vzorek"):
            raise ComgateSecurityError(f"V OpenBao {OPENBAO_SLOT_PATH} chybí 'vzorek'!")
        merged = dict(cur_data)
        merged.update({
            "comgate_merchant": merchant,
            "comgate_secret": secret,
            "comgate_mode": mode,
            "comgate_stored_at": datetime.now(timezone.utc).isoformat(),
        })
        body: dict[str, Any] = {"data": merged}
        if cur_ver is not None:
            body["options"] = {"cas": int(cur_ver)}
        p.request("POST", OPENBAO_SLOT_PATH, body, manager)
        with p.relace(p.credentials(OPENBAO_ROLE, manager)) as verify_tok:
            ver = p.request("GET", OPENBAO_SLOT_PATH, None, verify_tok)
            meta = (ver.get("data") or {}).get("metadata") or {}
    return {
        "ok": True,
        "merchant": merchant,
        "comgate_mode": mode,
        "openbao_version": meta.get("version"),
    }


def set_comgate_mode_in_openbao(mode: str, *, bin_dir: str = DEFAULT_OPENBAO_BIN_DIR) -> dict[str, Any]:
    clean_mode = str(mode or "").strip().lower()
    if clean_mode not in ALLOWED_MODES:
        raise ValueError("Režim musí být 'paused', 'test' nebo 'live'.")
    with _openbao_session(bin_dir) as (p, manager):
        with p.relace(p.credentials(OPENBAO_ROLE, manager)) as tok:
            cur = p.request("GET", OPENBAO_SLOT_PATH, None, tok)
            cur_data = dict(((cur.get("data") or {}).get("data")) or {})
            cur_ver = ((cur.get("data") or {}).get("metadata") or {}).get("version")
        if clean_mode in {"test", "live"} and not (
            str(cur_data.get("comgate_merchant") or "").strip() and str(cur_data.get("comgate_secret") or "")
        ):
            raise ComgateBridgeError("Nelze aktivovat test/live režim bez uloženého merchant/secret.")
        merged = dict(cur_data)
        merged["comgate_mode"] = clean_mode
        merged["comgate_mode_updated_at"] = datetime.now(timezone.utc).isoformat()
        body: dict[str, Any] = {"data": merged}
        if cur_ver is not None:
            body["options"] = {"cas": int(cur_ver)}
        p.request("POST", OPENBAO_SLOT_PATH, body, manager)
    return {"ok": True, "comgate_mode": clean_mode}


def _sql_lit(val: Any) -> str:
    s = "" if val is None else str(val)
    if "\x00" in s:
        raise ValueError("NUL byte není v SQL hodnotě povolen.")
    return "'" + s.replace("'", "''") + "'"


def _format_czk(halere: int) -> str:
    dec = (Decimal(int(halere)) / Decimal("100")).quantize(Decimal("0.01"))
    return f"{dec:.2f} Kč"


def _default_smtp_sender(to_addr: str, subject: str, body_text: str) -> dict[str, Any]:
    import polarita_smtp_relay as relay  # noqa: PLC0415

    clean_to = relay.validate_recipient_address(to_addr)
    cfg = relay.build_relay_config_from_openbao(audit_log_path=None)
    msg = EmailMessage()
    msg["From"] = f"Polarita s.r.o. <{cfg.user}>"
    msg["To"] = clean_to
    msg["Reply-To"] = cfg.user
    msg["Subject"] = str(subject).replace("\r", " ").replace("\n", " ").strip()
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain="polarita.cz")
    msg.set_content(body_text, subtype="plain", charset="utf-8")
    code, resp_text, _ = relay.deliver_via_upstream_smtp(cfg, msg, recipients=[clean_to])
    return {"ok": 200 <= code < 300, "smtp_code": code, "response": resp_text}


def _default_moodle_enroll(
    *,
    email: str,
    firstname: str,
    lastname: str,
    course_shortname: str,
    order_ref: str,
) -> dict[str, Any]:
    import akademie_zapis  # noqa: PLC0415

    return akademie_zapis.enroll_participant_idempotent(
        email=email,
        firstname=firstname,
        lastname=lastname,
        course=course_shortname,
        order_ref=order_ref,
        payment_status="paid",
    )


def _default_zulip_alert(title: str, body_markdown: str) -> bool:
    """Odešle clean-room provozní alert do Zulipu (bez PII zákazníka)."""
    creds_path = Path("/etc/polarita/agent-brana/brana-creds")
    cred_enc = Path("/etc/polarita/agent-brana/brana-creds.cred")
    raw = ""
    try:
        if creds_path.is_file():
            raw = creds_path.read_text(encoding="utf-8")
        elif cred_enc.is_file():
            raw = subprocess.check_output(
                ["systemd-creds", "decrypt", "--name=brana-creds", str(cred_enc), "-"],
                text=True,
                timeout=10,
            )
        if not raw:
            return False
        creds = json.loads(raw)
        bots = creds.get("zulip_bots") or creds.get("bots") or {}
        bot = bots.get("3301") or bots.get("3701") or (next(iter(bots.values())) if isinstance(bots, dict) and bots else None)
        if not isinstance(bot, dict):
            return False
        b_email = str(bot.get("email") or "").strip()
        b_key = str(bot.get("api_key") or "").strip()
        if not b_email or not b_key:
            return False
        auth = "Basic " + base64_encode_str(f"{b_email}:{b_key}")
        form = urllib.parse.urlencode({
            "type": "stream",
            "to": "13-eshop-a-nakup",
            "topic": f"comgate · {title[:48]}",
            "content": body_markdown,
        }).encode("utf-8")
        req = urllib.request.Request(
            "http://127.0.0.1:18465/api/v1/messages",
            data=form,
            headers={"Authorization": auth, "Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=8) as r:
            return 200 <= int(getattr(r, "status", 200)) < 300
    except Exception:
        return False


def base64_encode_str(raw: str) -> str:
    import base64 as _b64

    return _b64.b64encode(raw.encode("utf-8")).decode("ascii")


class InMemoryComgateStore:
    """In-memory úložiště pro jednotkové testy všech hranic platební brány."""

    def __init__(self) -> None:
        self.orders: dict[str, dict[str, Any]] = {}
        self.transactions: dict[str, dict[str, Any]] = {}
        self.webhook_logs: list[dict[str, Any]] = []
        self.invoices: dict[str, dict[str, Any]] = {}
        self.b2b_codes: list[dict[str, Any]] = []
        self.moodle_queue: dict[tuple[str, str], dict[str, Any]] = {}
        self._invoice_seq = 0
        self._lock = threading.Lock()

    def get_order(self, order_id: str) -> dict[str, Any] | None:
        with self._lock:
            o = self.orders.get(order_id)
            return dict(o) if o is not None else None

    def update_order_payment_meta(self, order_id: str, patch: Mapping[str, Any]) -> None:
        with self._lock:
            o = self.orders.get(order_id)
            if o is None:
                return
            meta = dict(o.get("metadata") or {})
            if meta.get("payment_status") == "captured" and patch.get("payment_status") in {"pending", "cancelled"}:
                return
            meta.update(patch)
            o["metadata"] = meta

    def upsert_transaction(self, rec: Mapping[str, Any]) -> None:
        with self._lock:
            tid = str(rec["trans_id"])
            tx = dict(self.transactions.get(tid) or {})
            old_st = str(tx.get("status") or "")
            new_st = str(rec.get("status") or "")
            if old_st == "REFUNDED" and new_st != "REFUNDED":
                return
            if old_st == "PAID" and new_st not in {"PAID", "REFUNDED"}:
                return
            tx.update(rec)
            self.transactions[tid] = tx

    def get_transaction(self, trans_id: str) -> dict[str, Any] | None:
        with self._lock:
            tx = self.transactions.get(trans_id)
            return dict(tx) if tx is not None else None

    def get_paid_transaction_for_order(self, order_id: str) -> dict[str, Any] | None:
        with self._lock:
            for tx in self.transactions.values():
                if str(tx.get("order_id") or "") == order_id and str(tx.get("status") or "") in {"PAID", "REFUNDED"}:
                    return dict(tx)
            return None

    def log_webhook(self, rec: Mapping[str, Any]) -> None:
        with self._lock:
            self.webhook_logs.append(dict(rec))

    def get_or_issue_invoice(self, rec: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
        with self._lock:
            oid = str(rec["order_id"])
            if oid in self.invoices:
                return dict(self.invoices[oid]), False
            self._invoice_seq += 1
            year = date.today().year
            cislo = f"FAK-{year}-{self._invoice_seq:05d}"
            inv = dict(rec)
            inv["doklad_cislo"] = cislo
            inv.setdefault("email_sent_at", None)
            self.invoices[oid] = inv
            return dict(inv), True

    def mark_invoice_email_sent(self, order_id: str) -> None:
        with self._lock:
            if order_id in self.invoices:
                self.invoices[order_id]["email_sent_at"] = datetime.now(timezone.utc).isoformat()

    def save_b2b_codes(self, codes: Sequence[Mapping[str, Any]]) -> None:
        with self._lock:
            by_key: dict[tuple[str, str, int], int] = {
                (str(c["order_id"]), str(c["course_shortname"]), int(c["seat_index"])): i
                for i, c in enumerate(self.b2b_codes)
            }
            for c in codes:
                k = (str(c["order_id"]), str(c["course_shortname"]), int(c["seat_index"]))
                if k in by_key:
                    idx = by_key[k]
                    existing = self.b2b_codes[idx]
                    if existing.get("status", "active") == "active" and not existing.get("redeemed_at"):
                        existing["code_hash"] = c["code_hash"]
                        existing["code_prefix"] = c["code_prefix"]
                else:
                    row = dict(c)
                    row.setdefault("status", "active")
                    row.setdefault("redeemed_at", None)
                    self.b2b_codes.append(row)
                    by_key[k] = len(self.b2b_codes) - 1

    def get_moodle_queue_entry(self, order_id: str, course_shortname: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.moodle_queue.get((order_id, course_shortname))
            return dict(row) if row is not None else None

    def upsert_moodle_queue(self, rec: Mapping[str, Any]) -> None:
        with self._lock:
            key = (str(rec["order_id"]), str(rec["course_shortname"]))
            self.moodle_queue[key] = dict(rec)

    def list_retry_moodle_queue(self, *, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = [dict(r) for r in self.moodle_queue.values() if r.get("status") == "retry_pending"]
            return rows[:limit]


class PgComgateStore:
    """Produkční PostgreSQL perzistence nad `db_erp_lhutnik` (`polarita_platby.*`) a `db_eshop`."""

    def __init__(
        self,
        *,
        pg_vm: str = DEFAULT_PG_VM,
        erp_db: str = DEFAULT_ERP_DB,
        eshop_db: str = DEFAULT_ESHOP_DB,
        timeout: int = 30,
    ) -> None:
        self.pg_vm = pg_vm
        self.erp_db = erp_db
        self.eshop_db = eshop_db
        self.timeout = timeout

    def _run_psql(self, database: str, sql: str) -> str:
        cmd = [
            "incus",
            "exec",
            "-T",
            self.pg_vm,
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
            database,
        ]
        done = subprocess.run(cmd, input=sql, capture_output=True, text=True, timeout=self.timeout, check=False)
        if done.returncode != 0:
            detail = (done.stderr or done.stdout or f"rc={done.returncode}").strip()
            raise ComgateBridgeError(f"PostgreSQL dotaz ({database}) selhal: {detail}")
        return done.stdout.strip()

    def _query_json(self, database: str, select_sql: str) -> list[dict[str, Any]]:
        wrapped = "SELECT coalesce(json_agg(t), '[]'::json)::text FROM (" + select_sql + ") t;"
        raw = self._run_psql(database, wrapped)
        if not raw:
            return []
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []

    def get_order(self, order_id: str) -> dict[str, Any] | None:
        rows = self._query_json(
            self.eshop_db,
            "SELECT o.id, o.display_id, o.email, o.status::text AS order_status, "
            "o.canceled_at::text AS canceled_at, upper(coalesce(o.currency_code, 'czk')) AS currency, "
            "coalesce(o.metadata, '{}'::jsonb) AS metadata, "
            "(SELECT coalesce(totals->>'current_order_total', totals->>'original_order_total') "
            " FROM public.order_summary os WHERE os.order_id = o.id AND os.deleted_at IS NULL "
            " ORDER BY os.version DESC LIMIT 1) AS summary_total "
            f"FROM public.\"order\" o WHERE o.id = {_sql_lit(order_id)} AND o.deleted_at IS NULL LIMIT 1",
        )
        if not rows:
            return None
        order = rows[0]
        items_rows = self._query_json(
            self.eshop_db,
            "SELECT oli.title, oli.product_handle AS handle, oi.quantity::int AS quantity, "
            "coalesce(oi.unit_price, oli.unit_price, 0)::text AS unit_price, "
            "coalesce(oli.metadata->>'phe_czk', oli.metadata->>'phe', '0') AS phe_czk "
            "FROM public.order_item oi "
            "JOIN public.order_line_item oli ON oli.id = oi.item_id "
            f"WHERE oi.order_id = {_sql_lit(order_id)} AND oi.deleted_at IS NULL AND oli.deleted_at IS NULL "
            "ORDER BY oli.created_at ASC",
        )
        if not items_rows:
            return None
        breakdown = compute_tax_breakdown(items_rows)
        meta = order.get("metadata") if isinstance(order.get("metadata"), dict) else {}
        vs = str(meta.get("variable_symbol") or meta.get("vs") or meta.get("payment_vs") or order.get("display_id") or "")
        firstname = str(meta.get("first_name") or meta.get("firstname") or "Účastník").strip()
        lastname = str(meta.get("last_name") or meta.get("lastname") or "Akademie").strip()
        subtotal_h = breakdown["subtotal_halere"]
        vat_h = breakdown["vat_halere"]
        phe_h = breakdown["phe_halere"]
        summary_h = breakdown["total_halere"]
        if order.get("summary_total"):
            try:
                cand_h = _to_halere(order["summary_total"], field_name="summary_total")
                if cand_h > 0 and cand_h != summary_h:
                    if cand_h < phe_h:
                        raise ComgateValidationError("Rozpor mezi summary_total a součtem PHE položek.")
                    taxable_orig = max(1, subtotal_h + vat_h)
                    taxable_adj = cand_h - phe_h
                    subtotal_h = int(
                        (Decimal(subtotal_h) * Decimal(taxable_adj) / Decimal(taxable_orig)).quantize(
                            Decimal("1"), rounding=ROUND_HALF_UP
                        )
                    )
                    vat_h = taxable_adj - subtotal_h
                    summary_h = cand_h
            except ComgateValidationError:
                pass
        return {
            "order_id": order["id"],
            "display_id": order.get("display_id"),
            "order_status": str(order.get("order_status") or "").strip().lower(),
            "canceled_at": order.get("canceled_at"),
            "email": str(order.get("email") or "").strip().lower(),
            "firstname": firstname,
            "lastname": lastname,
            "vs": vs,
            "currency": str(order.get("currency") or "CZK").upper(),
            "metadata": meta,
            "items": breakdown["items"],
            "subtotal_halere": subtotal_h,
            "vat_halere": vat_h,
            "phe_halere": phe_h,
            "total_halere": summary_h,
        }

    def update_order_payment_meta(self, order_id: str, patch: Mapping[str, Any]) -> None:
        patch_b64 = base64_encode_str(json.dumps(dict(patch), ensure_ascii=False))
        skip_if_captured = ""
        if patch.get("payment_status") in {"pending", "cancelled"}:
            skip_if_captured = " AND COALESCE(metadata->>'payment_status', '') <> 'captured'"
        self._run_psql(
            self.eshop_db,
            "UPDATE public.\"order\" "
            f"SET metadata = COALESCE(metadata, '{{}}'::jsonb) || convert_from(decode({_sql_lit(patch_b64)}, 'base64'), 'UTF8')::jsonb, "
            "updated_at = NOW() "
            f"WHERE id = {_sql_lit(order_id)} AND deleted_at IS NULL{skip_if_captured};",
        )

    def upsert_transaction(self, rec: Mapping[str, Any]) -> None:
        v_amt = "NULL" if rec.get("verified_amount_halere") is None else str(int(rec["verified_amount_halere"]))
        v_at = f"{_sql_lit(rec['verified_at'])}::timestamptz" if rec.get("verified_at") else "NULL"
        self._run_psql(
            self.erp_db,
            "INSERT INTO polarita_platby.comgate_transakce ("
            "  trans_id, order_id, vs, amount_halere, currency, status, "
            "  verified_status, verified_amount_halere, verified_at, test_mode, redirect_url"
            ") VALUES ("
            f"  {_sql_lit(rec['trans_id'])}, {_sql_lit(rec['order_id'])}, {_sql_lit(rec.get('vs') or '')}, "
            f"  {int(rec['amount_halere'])}, {_sql_lit(rec.get('currency') or 'CZK')}, {_sql_lit(rec['status'])}, "
            f"  {_sql_lit(rec.get('verified_status') or '')}, {v_amt}, {v_at}, "
            f"  {'TRUE' if rec.get('test_mode', True) else 'FALSE'}, {_sql_lit(rec.get('redirect_url') or '')}"
            ") ON CONFLICT (trans_id) DO UPDATE SET "
            "  status = EXCLUDED.status, "
            "  verified_status = EXCLUDED.verified_status, "
            "  verified_amount_halere = EXCLUDED.verified_amount_halere, "
            "  verified_at = COALESCE(EXCLUDED.verified_at, polarita_platby.comgate_transakce.verified_at), "
            "  updated_at = NOW() "
            "WHERE polarita_platby.comgate_transakce.status NOT IN ('PAID', 'REFUNDED') "
            "   OR (polarita_platby.comgate_transakce.status = 'PAID' AND EXCLUDED.status = 'REFUNDED');",
        )

    def get_transaction(self, trans_id: str) -> dict[str, Any] | None:
        rows = self._query_json(
            self.erp_db,
            "SELECT trans_id, order_id, vs, amount_halere, currency, status, verified_status, "
            "verified_amount_halere, verified_at::text AS verified_at, test_mode, redirect_url "
            f"FROM polarita_platby.comgate_transakce WHERE trans_id = {_sql_lit(trans_id)} LIMIT 1",
        )
        return rows[0] if rows else None

    def get_paid_transaction_for_order(self, order_id: str) -> dict[str, Any] | None:
        rows = self._query_json(
            self.erp_db,
            "SELECT trans_id, order_id, status FROM polarita_platby.comgate_transakce "
            f"WHERE order_id = {_sql_lit(order_id)} AND status IN ('PAID', 'REFUNDED') "
            "ORDER BY created_at ASC LIMIT 1",
        )
        return rows[0] if rows else None

    def log_webhook(self, rec: Mapping[str, Any]) -> None:
        self._run_psql(
            self.erp_db,
            "INSERT INTO polarita_platby.platba_webhook_log "
            "(provider, trans_id, order_id, http_status, outcome, detail_sanitized) VALUES ("
            f"{_sql_lit(rec.get('provider') or 'comgate')}, {_sql_lit(rec.get('trans_id') or '')}, "
            f"{_sql_lit(rec.get('order_id') or '')}, {int(rec['http_status'])}, "
            f"{_sql_lit(rec['outcome'])}, {_sql_lit(str(rec.get('detail_sanitized') or '')[:300])});",
        )

    def get_or_issue_invoice(self, rec: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
        items_b64 = base64_encode_str(json.dumps(list(rec.get("items_json") or []), ensure_ascii=False))
        year = datetime.now(PRAGUE_TZ).year
        sql = (
            "BEGIN;\n"
            "CREATE TEMP TABLE _fak_res (doklad_cislo TEXT NOT NULL, issued_now BOOLEAN NOT NULL, email_sent_at TEXT) ON COMMIT DROP;\n"
            "DO $$\n"
            "DECLARE v_existing TEXT;\n"
            "DECLARE v_sent_at TEXT;\n"
            "DECLARE v_seq BIGINT;\n"
            "DECLARE v_cislo TEXT;\n"
            "BEGIN\n"
            f"  SELECT doklad_cislo, email_sent_at::text INTO v_existing, v_sent_at FROM polarita_platby.danovy_doklad WHERE order_id = {_sql_lit(rec['order_id'])} FOR UPDATE;\n"
            "  IF v_existing IS NOT NULL THEN\n"
            "    INSERT INTO _fak_res (doklad_cislo, issued_now, email_sent_at) VALUES (v_existing, FALSE, v_sent_at);\n"
            "  ELSE\n"
            "    SELECT nextval('polarita_platby.seq_danovy_doklad_2026') INTO v_seq;\n"
            f"    v_cislo := 'FAK-{year}-' || lpad(v_seq::text, 5, '0');\n"
            "    INSERT INTO polarita_platby.danovy_doklad (\n"
            "      order_id, doklad_cislo, trans_id, duzp, buyer_email, subtotal_halere, vat_halere,\n"
            "      phe_halere, total_halere, currency, payment_method, items_json\n"
            "    ) VALUES (\n"
            f"      {_sql_lit(rec['order_id'])}, v_cislo, {_sql_lit(rec.get('trans_id') or '')}, "
            f"{_sql_lit(rec['duzp'])}::date, {_sql_lit(rec.get('buyer_email') or '')}, "
            f"{int(rec['subtotal_halere'])}, {int(rec['vat_halere'])}, {int(rec.get('phe_halere') or 0)}, "
            f"{int(rec['total_halere'])}, {_sql_lit(rec.get('currency') or 'CZK')}, "
            f"{_sql_lit(rec.get('payment_method') or 'comgate')}, "
            f"convert_from(decode({_sql_lit(items_b64)}, 'base64'), 'UTF8')::jsonb\n"
            "    );\n"
            "    INSERT INTO _fak_res (doklad_cislo, issued_now, email_sent_at) VALUES (v_cislo, TRUE, NULL);\n"
            "  END IF;\n"
            "END $$;\n"
            "SELECT json_build_object('doklad_cislo', doklad_cislo, 'issued_now', issued_now, 'email_sent_at', email_sent_at)::text FROM _fak_res LIMIT 1;\n"
            "COMMIT;"
        )
        out = self._run_psql(self.erp_db, sql).splitlines()[-1]
        res = json.loads(out)
        inv = dict(rec)
        inv["doklad_cislo"] = res["doklad_cislo"]
        inv["email_sent_at"] = res.get("email_sent_at")
        return inv, bool(res["issued_now"])

    def mark_invoice_email_sent(self, order_id: str) -> None:
        self._run_psql(
            self.erp_db,
            f"UPDATE polarita_platby.danovy_doklad SET email_sent_at = NOW() WHERE order_id = {_sql_lit(order_id)} AND email_sent_at IS NULL;",
        )

    def save_b2b_codes(self, codes: Sequence[Mapping[str, Any]]) -> None:
        if not codes:
            return
        values = [
            f"({_sql_lit(c['order_id'])}, {_sql_lit(c['course_shortname'])}, {int(c['seat_index'])}, "
            f"{_sql_lit(c['code_hash'])}, {_sql_lit(c['code_prefix'])})"
            for c in codes
        ]
        self._run_psql(
            self.erp_db,
            "INSERT INTO polarita_platby.b2b_aktivacni_kod "
            "(order_id, course_shortname, seat_index, code_hash, code_prefix) VALUES "
            + ", ".join(values)
            + " ON CONFLICT (order_id, course_shortname, seat_index) DO UPDATE SET "
            "code_hash = EXCLUDED.code_hash, code_prefix = EXCLUDED.code_prefix "
            "WHERE polarita_platby.b2b_aktivacni_kod.status = 'active' "
            "AND polarita_platby.b2b_aktivacni_kod.redeemed_at IS NULL;",
        )

    def get_moodle_queue_entry(self, order_id: str, course_shortname: str) -> dict[str, Any] | None:
        rows = self._query_json(
            self.erp_db,
            "SELECT order_id, course_shortname, trans_id, buyer_email, quantity, mode, status, attempts, last_error "
            "FROM polarita_platby.moodle_zapis_fronta "
            f"WHERE order_id = {_sql_lit(order_id)} AND course_shortname = {_sql_lit(course_shortname)} LIMIT 1",
        )
        return rows[0] if rows else None

    def upsert_moodle_queue(self, rec: Mapping[str, Any]) -> None:
        nxt = "NOW() + INTERVAL '10 minutes'" if rec.get("status") == "retry_pending" else "NULL"
        self._run_psql(
            self.erp_db,
            "INSERT INTO polarita_platby.moodle_zapis_fronta ("
            "  order_id, course_shortname, trans_id, buyer_email, quantity, mode, status, attempts, last_error, next_retry_at"
            ") VALUES ("
            f"  {_sql_lit(rec['order_id'])}, {_sql_lit(rec['course_shortname'])}, {_sql_lit(rec.get('trans_id') or '')}, "
            f"  {_sql_lit(rec.get('buyer_email') or '')}, {int(rec['quantity'])}, {_sql_lit(rec['mode'])}, "
            f"  {_sql_lit(rec['status'])}, {int(rec.get('attempts') or 0)}, {_sql_lit(str(rec.get('last_error') or '')[:300])}, {nxt}"
            ") ON CONFLICT (order_id, course_shortname) DO UPDATE SET "
            "  status = EXCLUDED.status, attempts = EXCLUDED.attempts, last_error = EXCLUDED.last_error, "
            "  next_retry_at = EXCLUDED.next_retry_at, updated_at = NOW();",
        )

    def list_retry_moodle_queue(self, *, limit: int = 20) -> list[dict[str, Any]]:
        return self._query_json(
            self.erp_db,
            "SELECT order_id, course_shortname, trans_id, buyer_email, quantity, mode, status, attempts, last_error "
            "FROM polarita_platby.moodle_zapis_fronta "
            "WHERE status = 'retry_pending' AND (next_retry_at IS NULL OR next_retry_at <= NOW()) "
            f"ORDER BY updated_at ASC LIMIT {int(limit)}",
        )


def _format_invoice_email_body(order: Mapping[str, Any], invoice: Mapping[str, Any]) -> str:
    lines = [
        "Dobrý den,",
        "",
        f"potvrzujeme přijetí úhrady za objednávku {order.get('display_id') or order['order_id']}.",
        f"Řádný daňový doklad č.: {invoice['doklad_cislo']}",
        f"DUZP / datum vystavení: {invoice['duzp']}",
        "Dodavatel: Polarita s.r.o., IČO 14180324",
        "",
        "Položky dokladu:",
    ]
    for it in invoice.get("items_json") or []:
        lines.append(f"- {it['title']} ({it['quantity']} ks): {_format_czk(int(it['line_total_halere']))}")
    lines.extend([
        "",
        f"Základ DPH: {_format_czk(int(invoice['subtotal_halere']))}",
        f"DPH celkem: {_format_czk(int(invoice['vat_halere']))}",
    ])
    if int(invoice.get("phe_halere") or 0) > 0:
        lines.append(f"Recyklační příspěvek PHE: {_format_czk(int(invoice['phe_halere']))}")
    lines.extend([
        f"Celkem uhrazeno: {_format_czk(int(invoice['total_halere']))} ({invoice.get('currency', 'CZK')})",
        "",
        "S pozdravem",
        "Polarita s.r.o. | info@polarita.cz | +420 217 217 314",
    ])
    return "\n".join(lines)


def _fulfill_academy_items(
    *,
    order: Mapping[str, Any],
    trans_id: str,
    store: InMemoryComgateStore | PgComgateStore,
    enrol_fn: Callable[..., dict[str, Any]],
    smtp_fn: Callable[[str, str, str], dict[str, Any]],
    zulip_fn: Callable[[str, str], bool],
) -> list[dict[str, Any]]:
    import akademie_zapis  # noqa: PLC0415

    course_quantities: dict[str, int] = {}
    for it in order.get("items") or []:
        handle = str(it.get("handle") or "").strip().lower()
        course_shortname = COURSE_HANDLE_MAP.get(handle)
        if not course_shortname:
            continue
        course_quantities[course_shortname] = course_quantities.get(course_shortname, 0) + max(1, int(it.get("quantity") or 1))

    outcomes: list[dict[str, Any]] = []
    for course_shortname, qty in course_quantities.items():
        order_id = str(order["order_id"])
        existing = store.get_moodle_queue_entry(order_id, course_shortname)
        if existing and existing.get("status") == "done":
            outcomes.append({"course": course_shortname, "status": "done", "idempotent": True})
            continue

        mode = "b2b" if qty > 1 else "b2c"
        buyer_email = str(order.get("email") or "").strip().lower()
        prev_attempts = int((existing or {}).get("attempts") or 0)

        try:
            if mode == "b2c":
                res = enrol_fn(
                    email=buyer_email,
                    firstname=str(order.get("firstname") or "Účastník"),
                    lastname=str(order.get("lastname") or "Akademie"),
                    course_shortname=course_shortname,
                    order_ref=order_id,
                )
                mail_payload = akademie_zapis.build_access_email_payload(
                    order_ref=str(order.get("display_id") or order_id),
                    email=buyer_email,
                    course_shortname=course_shortname,
                    course_url=str(res.get("course_url") or f"https://akademie.polarita.cz/"),
                    username=res.get("username"),
                    course_fullname=res.get("course_fullname"),
                    existing_account=bool(res.get("existing_account", True)),
                    temp_password=res.get("temp_password"),
                )
                smtp_fn(buyer_email, mail_payload["subject"], mail_payload["body"])
            else:
                plain_codes: list[str] = []
                code_rows: list[dict[str, Any]] = []
                for idx in range(1, qty + 1):
                    raw_code = f"POL-SEAT-{secrets.token_hex(6).upper()}"
                    plain_codes.append(raw_code)
                    code_rows.append({
                        "order_id": order_id,
                        "course_shortname": course_shortname,
                        "seat_index": idx,
                        "code_hash": hashlib.sha256(raw_code.encode("utf-8")).hexdigest(),
                        "code_prefix": raw_code[:13],
                    })
                store.save_b2b_codes(code_rows)
                b2b_body = "\n".join([
                    "Dobrý den,",
                    "",
                    f"děkujeme za firemní objednávku {qty} míst do kurzu {course_shortname} ({order.get('display_id') or order_id}).",
                    "Jednorázové aktivační kódy pro Vaše zaměstnance:",
                    *[f"- Místo {i}: {c}" for i, c in enumerate(plain_codes, 1)],
                    "",
                    "Přehled a aktivace probíhají v portálu Elektro Akademie Polarita (https://akademie.polarita.cz).",
                ])
                smtp_fn(buyer_email, f"Firemní aktivační kódy ({course_shortname}) · Polarita Akademie", b2b_body)

            store.upsert_moodle_queue({
                "order_id": order_id,
                "course_shortname": course_shortname,
                "trans_id": trans_id,
                "buyer_email": buyer_email,
                "quantity": qty,
                "mode": mode,
                "status": "done",
                "attempts": prev_attempts + 1,
                "last_error": "",
            })
            outcomes.append({"course": course_shortname, "mode": mode, "status": "done"})
        except Exception as exc:
            attempts_now = prev_attempts + 1
            q_status = "dead_letter" if attempts_now >= 5 else "retry_pending"
            store.upsert_moodle_queue({
                "order_id": order_id,
                "course_shortname": course_shortname,
                "trans_id": trans_id,
                "buyer_email": buyer_email,
                "quantity": qty,
                "mode": mode,
                "status": q_status,
                "attempts": attempts_now,
                "last_error": str(exc)[:300],
            })
            zulip_fn(
                "moodle-retry",
                f"Dočasné selhání zápisu kurzu `{course_shortname}` pro objednávku `{order_id}` (stav `{q_status}`, pokus `{attempts_now}`).",
            )
            outcomes.append({"course": course_shortname, "mode": mode, "status": q_status})
    return outcomes


def create_comgate_payment(
    *,
    config: ComgateConfig,
    client: ComgateHttpClient,
    store: InMemoryComgateStore | PgComgateStore,
    order_id: str,
) -> tuple[int, dict[str, Any]]:
    clean_oid = str(order_id or "").strip()
    if not _ORDER_ID_RE.fullmatch(clean_oid):
        return 400, {"ok": False, "error": "Neplatný parametr order_id."}

    order = store.get_order(clean_oid)
    if order is None:
        return 404, {"ok": False, "error": "Objednávka nebyla nalezena.", "order_id": clean_oid}

    order_status = str(order.get("order_status") or "").strip().lower()
    meta = order.get("metadata") if isinstance(order.get("metadata"), Mapping) else {}
    pay_status = str(meta.get("payment_status") or "").strip().lower()
    if order_status in {"canceled", "cancelled", "completed", "archived"} or order.get("canceled_at"):
        return 409, {"ok": False, "status": "ORDER_NOT_PAYABLE", "error": "Zrušenou nebo uzavřenou objednávku nelze uhradit.", "order_id": clean_oid}
    if pay_status in {"captured", "paid", "refunded"} or store.get_paid_transaction_for_order(clean_oid) is not None:
        return 409, {"ok": False, "status": "ORDER_ALREADY_PAID", "error": "Objednávka je již uhrazena nebo refundována.", "order_id": clean_oid}

    amount_h = int(order.get("total_halere") or 0)
    if amount_h <= 0:
        return 400, {"ok": False, "error": "Částka objednávky musí být kladná.", "order_id": clean_oid}

    if not config.is_active():
        status_code = "PAUSED_NO_CREDENTIALS" if not config.has_credentials() else "PAUSED_BY_POLICY"
        return 503, {
            "ok": False,
            "status": status_code,
            "comgate_mode": config.mode,
            "fallback": "bank_transfer_qr",
            "order_id": clean_oid,
            "vs": order.get("vs") or "",
            "amount_halere": amount_h,
        }

    currency = str(order.get("currency") or "CZK").upper()
    if not _CURRENCY_RE.fullmatch(currency):
        return 400, {"ok": False, "error": "Nepodporovaná měna objednávky."}

    try:
        res = client.create_payment(
            config,
            order_id=clean_oid,
            amount_halere=amount_h,
            currency=currency,
            label=f"Polarita {order.get('vs') or clean_oid}",
            email=str(order.get("email") or "objednavky@polarita.cz"),
            ref_id=clean_oid,
        )
    except ComgateSecurityError as exc:
        return 502, {"ok": False, "status": "SECURITY_ERROR", "error": redact_comgate_secret(exc, config.secret, config.merchant)}
    except ComgateHttpError as exc:
        return 503, {"ok": False, "status": "GATEWAY_UNAVAILABLE", "error": redact_comgate_secret(exc, config.secret, config.merchant)}

    store.upsert_transaction({
        "trans_id": res["transId"],
        "order_id": clean_oid,
        "vs": str(order.get("vs") or ""),
        "amount_halere": amount_h,
        "currency": currency,
        "status": "INIT",
        "verified_status": "",
        "verified_amount_halere": None,
        "verified_at": None,
        "test_mode": config.is_test_mode(),
        "redirect_url": res["redirect"],
    })
    store.update_order_payment_meta(clean_oid, {
        "payment_gateway": "comgate",
        "payment_status": "pending",
        "comgate_trans_id": res["transId"],
    })
    return 200, {
        "ok": True,
        "order_id": clean_oid,
        "trans_id": res["transId"],
        "redirect_url": res["redirect"],
        "amount_halere": amount_h,
        "currency": currency,
        "test_mode": config.is_test_mode(),
    }


def process_comgate_webhook(
    *,
    config: ComgateConfig,
    payload: Mapping[str, Any],
    client: ComgateHttpClient,
    store: InMemoryComgateStore | PgComgateStore,
    enrol_fn: Callable[..., dict[str, Any]] = _default_moodle_enroll,
    smtp_fn: Callable[[str, str, str], dict[str, Any]] = _default_smtp_sender,
    zulip_fn: Callable[[str, str], bool] = _default_zulip_alert,
) -> tuple[int, dict[str, Any]]:
    if not config.is_active():
        status_code = "PAUSED_NO_CREDENTIALS" if not config.has_credentials() else "PAUSED_BY_POLICY"
        store.log_webhook({
            "trans_id": str(payload.get("transId") or "")[:64],
            "order_id": str(payload.get("refId") or "")[:128],
            "http_status": 503,
            "outcome": status_code,
            "detail_sanitized": "Comgate webhook odmítnut v režimu PAUSED.",
        })
        return 503, {"ok": False, "status": status_code}

    in_merchant = str(payload.get("merchant") or "")
    in_secret = str(payload.get("secret") or "")
    if not (
        hmac.compare_digest(in_merchant.encode("utf-8"), config.merchant.encode("utf-8"))
        and hmac.compare_digest(in_secret.encode("utf-8"), config.secret.encode("utf-8"))
    ):
        store.log_webhook({
            "trans_id": str(payload.get("transId") or "")[:64],
            "order_id": str(payload.get("refId") or "")[:128],
            "http_status": 403,
            "outcome": "AUTH_FAILED",
            "detail_sanitized": "Neplatný Comgate merchant/secret v PUSH notifikaci.",
        })
        return 403, {"ok": False, "error": "Neautorizovaná notifikace."}

    trans_id = str(payload.get("transId") or "").strip()
    order_id = str(payload.get("refId") or "").strip()
    if not _TRANS_ID_RE.fullmatch(trans_id) or not _ORDER_ID_RE.fullmatch(order_id):
        store.log_webhook({
            "trans_id": trans_id[:64],
            "order_id": order_id[:128],
            "http_status": 400,
            "outcome": "INVALID_IDS",
            "detail_sanitized": "Chybí nebo je neplatné transId / refId.",
        })
        return 400, {"ok": False, "error": "Neplatné transId nebo refId."}

    order = store.get_order(order_id)
    if order is None:
        store.log_webhook({
            "trans_id": trans_id,
            "order_id": order_id,
            "http_status": 404,
            "outcome": "ORDER_NOT_FOUND",
            "detail_sanitized": "Objednávka nebyla nalezena.",
        })
        return 404, {"ok": False, "error": "Objednávka nebyla nalezena."}

    expected_h = int(order.get("total_halere") or 0)
    expected_curr = str(order.get("currency") or "CZK").upper()
    if expected_h <= 0:
        return 400, {"ok": False, "error": "Neplatná částka objednávky."}

    try:
        verified = client.check_status(config, trans_id=trans_id)
    except (ComgateSecurityError, ComgateHttpError) as exc:
        msg = redact_comgate_secret(exc, config.secret, config.merchant)
        store.log_webhook({
            "trans_id": trans_id,
            "order_id": order_id,
            "http_status": 503,
            "outcome": "VERIFY_UNAVAILABLE",
            "detail_sanitized": msg[:300],
        })
        return 503, {"ok": False, "status": "VERIFY_UNAVAILABLE", "error": msg}

    v_status = str(verified.get("status") or "").strip().upper()
    v_curr = str(verified.get("curr") or "").strip().upper()
    v_ref = str(verified.get("refId") or "").strip()
    try:
        v_price_h = int(str(verified.get("price") or "0"))
    except ValueError:
        v_price_h = -1

    now_iso = datetime.now(timezone.utc).isoformat()
    if not v_curr or not v_ref or v_ref != order_id or v_price_h != expected_h or v_curr != expected_curr:
        store.upsert_transaction({
            "trans_id": trans_id,
            "order_id": order_id,
            "vs": str(order.get("vs") or ""),
            "amount_halere": expected_h,
            "currency": expected_curr,
            "status": "MISMATCH",
            "verified_status": v_status,
            "verified_amount_halere": v_price_h,
            "verified_at": now_iso,
            "test_mode": config.is_test_mode(),
        })
        store.log_webhook({
            "trans_id": trans_id,
            "order_id": order_id,
            "http_status": 409,
            "outcome": "AMOUNT_OR_REF_MISMATCH",
            "detail_sanitized": f"Očekáváno {expected_h} {expected_curr} ({order_id}), Comgate={v_price_h} {v_curr} ({v_ref})",
        })
        zulip_fn(
            "amount-mismatch",
            f"Rozpor platby Comgate `{trans_id}` pro objednávku `{order_id}`: očekáváno `{expected_h}` hal., ověřeno `{v_price_h} {v_curr}`.",
        )
        return 409, {"ok": False, "status": "MISMATCH", "error": "Nesoulad částky, měny nebo refId."}

    existing_tx = store.get_transaction(trans_id)
    if existing_tx and str(existing_tx.get("status") or "") in {"PAID", "REFUNDED"} and v_status in (_PENDING_STATUSES | _CANCELLED_STATUSES):
        cur_st = str(existing_tx["status"])
        store.log_webhook({
            "trans_id": trans_id,
            "order_id": order_id,
            "http_status": 200,
            "outcome": f"IGNORED_LATE_{v_status}",
            "detail_sanitized": f"Opožděný stav {v_status} ignorován (aktuálně {cur_st}).",
        })
        return 200, {"ok": True, "status": cur_st, "idempotent": True, "fulfilled": cur_st == "PAID"}

    if v_status in _PENDING_STATUSES:
        store.upsert_transaction({
            "trans_id": trans_id,
            "order_id": order_id,
            "vs": str(order.get("vs") or ""),
            "amount_halere": expected_h,
            "currency": expected_curr,
            "status": v_status,
            "verified_status": v_status,
            "verified_amount_halere": v_price_h,
            "verified_at": now_iso,
            "test_mode": config.is_test_mode(),
        })
        store.log_webhook({"trans_id": trans_id, "order_id": order_id, "http_status": 200, "outcome": v_status, "detail_sanitized": "Čeká na dokončení."})
        return 200, {"ok": True, "status": v_status, "fulfilled": False}

    if v_status in _CANCELLED_STATUSES:
        store.upsert_transaction({
            "trans_id": trans_id,
            "order_id": order_id,
            "vs": str(order.get("vs") or ""),
            "amount_halere": expected_h,
            "currency": expected_curr,
            "status": "CANCELLED",
            "verified_status": v_status,
            "verified_amount_halere": v_price_h,
            "verified_at": now_iso,
            "test_mode": config.is_test_mode(),
        })
        store.update_order_payment_meta(order_id, {"payment_gateway": "comgate", "payment_status": "cancelled", "comgate_trans_id": trans_id})
        store.log_webhook({"trans_id": trans_id, "order_id": order_id, "http_status": 200, "outcome": "CANCELLED", "detail_sanitized": "Platba zrušena."})
        return 200, {"ok": True, "status": "CANCELLED", "fulfilled": False}

    if v_status in _REFUNDED_STATUSES:
        store.upsert_transaction({
            "trans_id": trans_id,
            "order_id": order_id,
            "vs": str(order.get("vs") or ""),
            "amount_halere": expected_h,
            "currency": expected_curr,
            "status": "REFUNDED",
            "verified_status": v_status,
            "verified_amount_halere": v_price_h,
            "verified_at": now_iso,
            "test_mode": config.is_test_mode(),
        })
        store.update_order_payment_meta(order_id, {"payment_gateway": "comgate", "payment_status": "refunded", "comgate_trans_id": trans_id})
        store.log_webhook({"trans_id": trans_id, "order_id": order_id, "http_status": 200, "outcome": "REFUNDED", "detail_sanitized": "Platba refundována (nutno vystavit opravný doklad 3601)."})
        return 200, {"ok": True, "status": "REFUNDED", "fulfilled": False}

    if v_status not in _PAID_STATUSES:
        store.log_webhook({"trans_id": trans_id, "order_id": order_id, "http_status": 400, "outcome": f"UNKNOWN_{v_status}", "detail_sanitized": f"Neznámý stav {v_status}"})
        return 400, {"ok": False, "error": f"Nepodporovaný stav Comgate: {v_status}"}

    prev_tx = store.get_transaction(trans_id)
    other_paid = store.get_paid_transaction_for_order(order_id)
    if other_paid is not None and str(other_paid.get("trans_id") or "") != trans_id:
        store.upsert_transaction({
            "trans_id": trans_id,
            "order_id": order_id,
            "vs": str(order.get("vs") or ""),
            "amount_halere": expected_h,
            "currency": expected_curr,
            "status": "PAID",
            "verified_status": v_status,
            "verified_amount_halere": v_price_h,
            "verified_at": now_iso,
            "test_mode": config.is_test_mode(),
        })
        duzp = datetime.now(PRAGUE_TZ).date().isoformat()
        invoice, _ = store.get_or_issue_invoice({
            "order_id": order_id,
            "trans_id": str(other_paid.get("trans_id") or trans_id),
            "duzp": duzp,
            "buyer_email": str(order.get("email") or ""),
            "subtotal_halere": int(order["subtotal_halere"]),
            "vat_halere": int(order["vat_halere"]),
            "phe_halere": int(order.get("phe_halere") or 0),
            "total_halere": expected_h,
            "currency": expected_curr,
            "payment_method": "comgate",
            "items_json": list(order.get("items") or []),
        })
        zulip_fn(
            "duplicate-paid-tx",
            f"Detekována druhá úhrada Comgate `{trans_id}` pro již uhrazenou objednávku `{order_id}` (původní `{other_paid.get('trans_id')}` -> předáno účetní `3601`).",
        )
        store.log_webhook({
            "trans_id": trans_id,
            "order_id": order_id,
            "http_status": 200,
            "outcome": "PAID_DUPLICATE_TRANS_ID",
            "detail_sanitized": f"Objednávka již uhrazena pod {other_paid.get('trans_id')}, doklad {invoice['doklad_cislo']}",
        })
        return 200, {
            "ok": True,
            "status": "PAID",
            "fulfilled": True,
            "idempotent": True,
            "duplicate_trans_id": True,
            "doklad_cislo": invoice["doklad_cislo"],
            "academy": [],
        }

    store.upsert_transaction({
        "trans_id": trans_id,
        "order_id": order_id,
        "vs": str(order.get("vs") or ""),
        "amount_halere": expected_h,
        "currency": expected_curr,
        "status": "PAID",
        "verified_status": v_status,
        "verified_amount_halere": v_price_h,
        "verified_at": now_iso,
        "test_mode": config.is_test_mode(),
    })
    store.update_order_payment_meta(order_id, {
        "payment_gateway": "comgate",
        "payment_status": "captured",
        "comgate_trans_id": trans_id,
        "paid_at": now_iso,
    })

    duzp = datetime.now(PRAGUE_TZ).date().isoformat()
    invoice, issued_now = store.get_or_issue_invoice({
        "order_id": order_id,
        "trans_id": trans_id,
        "duzp": duzp,
        "buyer_email": str(order.get("email") or ""),
        "subtotal_halere": int(order["subtotal_halere"]),
        "vat_halere": int(order["vat_halere"]),
        "phe_halere": int(order.get("phe_halere") or 0),
        "total_halere": expected_h,
        "currency": expected_curr,
        "payment_method": "comgate",
        "items_json": list(order.get("items") or []),
    })

    academy_outcomes = _fulfill_academy_items(
        order=order,
        trans_id=trans_id,
        store=store,
        enrol_fn=enrol_fn,
        smtp_fn=smtp_fn,
        zulip_fn=zulip_fn,
    )

    if (issued_now or not invoice.get("email_sent_at")) and order.get("email"):
        try:
            smtp_fn(
                str(order["email"]),
                f"Daňový doklad {invoice['doklad_cislo']} · Polarita s.r.o.",
                _format_invoice_email_body(order, invoice),
            )
            store.mark_invoice_email_sent(order_id)
        except Exception as exc:
            zulip_fn("invoice-smtp-err", f"Odeslání daňového dokladu `{invoice['doklad_cislo']}` selhalo: {str(exc)[:180]}")

    is_repeat = bool(prev_tx and prev_tx.get("status") == "PAID" and not issued_now)
    store.log_webhook({
        "trans_id": trans_id,
        "order_id": order_id,
        "http_status": 200,
        "outcome": "PAID_IDEMPOTENT" if is_repeat else "PAID_FULFILLED",
        "detail_sanitized": f"Doklad {invoice['doklad_cislo']}, kurzy={len(academy_outcomes)}",
    })
    return 200, {
        "ok": True,
        "status": "PAID",
        "fulfilled": True,
        "idempotent": is_repeat,
        "doklad_cislo": invoice["doklad_cislo"],
        "academy": academy_outcomes,
    }


def retry_moodle_queue(
    store: InMemoryComgateStore | PgComgateStore,
    *,
    enrol_fn: Callable[..., dict[str, Any]] = _default_moodle_enroll,
    smtp_fn: Callable[[str, str, str], dict[str, Any]] = _default_smtp_sender,
    zulip_fn: Callable[[str, str], bool] = _default_zulip_alert,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for row in store.list_retry_moodle_queue():
        order = store.get_order(str(row["order_id"]))
        if order is None:
            continue
        res = _fulfill_academy_items(
            order=order,
            trans_id=str(row.get("trans_id") or ""),
            store=store,
            enrol_fn=enrol_fn,
            smtp_fn=smtp_fn,
            zulip_fn=zulip_fn,
        )
        results.extend(res)
    return results


def _parse_http_body(headers: Any, raw_body: bytes) -> dict[str, Any]:
    ctype = str(headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
    text = raw_body.decode("utf-8", errors="replace").strip()
    if not text:
        return {}
    if ctype == "application/json" or text.startswith("{"):
        parsed = json.loads(text)
        if not isinstance(parsed, dict):
            raise ComgateValidationError("JSON tělo musí být objekt.")
        return parsed
    qs = urllib.parse.parse_qs(text, keep_blank_values=True)
    return {k: (vals[0] if vals else "") for k, vals in qs.items()}


def _make_handler(
    *,
    role: str,
    store: InMemoryComgateStore | PgComgateStore,
    client: ComgateHttpClient,
    config_loader: Callable[[], ComgateConfig],
):
    class _ComgateHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            del format, args

        def _send_json(self, code: int, payload: Mapping[str, Any]) -> None:
            raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_bounded_body(self) -> bytes:
            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                return b""
            try:
                length = int(raw_len)
            except ValueError as exc:
                raise ComgateValidationError("Neplatná hlavička Content-Length.") from exc
            if length < 0 or length > MAX_HTTP_BODY_BYTES:
                raise ComgateHttpError("Překročena maximální velikost požadavku (64 KiB).", http_status=413)
            return self.rfile.read(length)

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if role == "internal" and path == "/health":
                cfg = config_loader()
                self._send_json(200, {"ok": True, "comgate_mode": cfg.mode, "credentials_present": cfg.has_credentials()})
                return
            if (role == "webhook" and path == "/hooks/payment/comgate") or (
                role == "internal" and path == "/internal/comgate/create"
            ):
                self._send_json(405, {"ok": False, "error": "Method Not Allowed"})
                return
            self._send_json(404, {"ok": False, "error": "Not Found"})

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            try:
                raw_body = self._read_bounded_body()
                payload = _parse_http_body(self.headers, raw_body)
            except ComgateHttpError as exc:
                self._send_json(exc.http_status or 413, {"ok": False, "error": str(exc)})
                return
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": f"Neplatný požadavek: {exc}"})
                return

            cfg = config_loader()
            try:
                if role == "webhook" and path == "/hooks/payment/comgate":
                    code, resp = process_comgate_webhook(config=cfg, payload=payload, client=client, store=store)
                    self._send_json(code, _redact_obj(resp, cfg.secret, cfg.merchant))
                    return
                if role == "internal" and path == "/internal/comgate/create":
                    oid = str(payload.get("order_id") or "").strip()
                    code, resp = create_comgate_payment(config=cfg, client=client, store=store, order_id=oid)
                    self._send_json(code, _redact_obj(resp, cfg.secret, cfg.merchant))
                    return
                self._send_json(404, {"ok": False, "error": "Not Found"})
            except Exception as exc:
                safe = redact_comgate_secret(str(exc), cfg.secret, cfg.merchant)
                self._send_json(500, {"ok": False, "error": safe})

    return _ComgateHandler


def _make_ttl_config_loader(ttl_s: float = 10.0) -> Callable[[], ComgateConfig]:
    lock = threading.Lock()
    state: dict[str, Any] = {"cfg": None, "ts": 0.0}

    def _load() -> ComgateConfig:
        now = time.monotonic()
        with lock:
            if state["cfg"] is not None and (now - float(state["ts"])) < ttl_s:
                return state["cfg"]
        cfg = load_comgate_config_from_openbao()
        with lock:
            state["cfg"] = cfg
            state["ts"] = time.monotonic()
        return cfg

    return _load


def serve_forever(
    *,
    webhook_bind: tuple[str, int] = DEFAULT_WEBHOOK_BIND,
    internal_bind: tuple[str, int] = DEFAULT_INTERNAL_BIND,
) -> int:
    store = PgComgateStore()
    client = ComgateHttpClient()
    cached_loader = _make_ttl_config_loader(ttl_s=10.0)
    srv_hook = ThreadingHTTPServer(
        webhook_bind,
        _make_handler(role="webhook", store=store, client=client, config_loader=cached_loader),
    )
    srv_int = ThreadingHTTPServer(
        internal_bind,
        _make_handler(role="internal", store=store, client=client, config_loader=cached_loader),
    )
    t = threading.Thread(target=srv_hook.serve_forever, daemon=True)
    t.start()
    try:
        srv_int.serve_forever()
    finally:
        srv_hook.shutdown()
        srv_hook.server_close()
        srv_int.server_close()
    return 0


def _build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Comgate zero-trust platební most (POL-294 / POL-300).")
    p.add_argument("--serve", action="store_true", help="Spustí interní a webhook HTTP servery.")
    p.add_argument("--status", action="store_true", help="Vypíše stav Comgate v OpenBao bez tajemství.")
    p.add_argument("--set-mode", choices=sorted(ALLOWED_MODES), default="", help="Přepne režim Comgate v OpenBao.")
    p.add_argument("--store-credentials-stdin", action="store_true", help="Uloží Comgate údaje z JSON na STDIN do OpenBao.")
    p.add_argument("--retry-moodle-queue", action="store_true", help="Zpracuje čekající zápisy do Moodle.")
    p.add_argument("--json", action="store_true", help="Výstup v JSON.")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if not (args.serve or args.status or args.set_mode or args.store_credentials_stdin or args.retry_moodle_queue):
        parser.print_help()
        return 0
    if os.getuid() != 0:
        print("Vyžadován root (pro čtení/zápis OpenBao v RAM).", file=sys.stderr)
        return 1

    if args.store_credentials_stdin:
        payload = json.loads(sys.stdin.read())
        res = store_comgate_credentials_to_openbao(payload)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.set_mode:
        res = set_comgate_mode_in_openbao(args.set_mode)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.status:
        cfg = load_comgate_config_from_openbao()
        print(json.dumps({
            "ok": True,
            "comgate_mode": cfg.mode,
            "credentials_present": cfg.has_credentials(),
            "merchant_masked": (cfg.merchant[:2] + "***") if cfg.merchant else "",
            "openbao_slot": OPENBAO_SLOT_PATH,
        }, ensure_ascii=False, indent=2))
        return 0
    if args.retry_moodle_queue:
        res = retry_moodle_queue(PgComgateStore())
        print(json.dumps({"ok": True, "retried": res}, ensure_ascii=False, indent=2))
        return 0
    return serve_forever()


if __name__ == "__main__":
    raise SystemExit(main())
