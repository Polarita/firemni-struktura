#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""1-klik potvrzení termínu revize bez loginu a vícepásmové webové nabídky (krok M-16, Polarita-3.35).

Čistý Python 3.10+ (pouze standardní knihovna + cenové jádro S3 z `balicky/S3-konfigurator-a-tarify/pricing.py`).
Implementuje:
1. `SignedScheduleLinkService` — kryptograficky podepsané (HMAC-SHA256 + `nonce` + `exp`)
   jednorázové 1-klik URL odkazy do e-mailu pro výbor SVJ k potvrzení (`confirm`) nebo
   přeplánování (`reschedule`) termínu revize bez přihlášení:
   - Platný klik zapíše IP adresu, User-Agent, časovou stopu (UTC + Europe/Prague)
     a SHA-256 důkazní otisk, aktualizuje záznam pro `/lhutnik/`, kalendář zdrojů
     a 360° Stream spisu, a označí token za spotřebovaný.
   - Po vypršení platnosti (`exp`) vrátí `HTTP 410 Gone` (`TOKEN_EXPIRED`).
   - Po opakovaném použití vrátí `HTTP 410 Gone` (`TOKEN_USED`).
   - Zfalšovaný nebo narušený podpis vrátí `HTTP 403 Forbidden` (`INVALID_SIGNATURE`).
2. `MultiTierQuoteService` — interaktivní vícepásmové webové nabídky napojené na cenové jádro S3
   (`Blok 15`, `cenik.json` schválený jednatelem `1001`):
   - Generuje 3 varianty: `Základ` (jednorázová revize), `Standard` (revize + odstranění
     drobných závad + digitální kniha) a `Elektro Správa MRR` (pravidelná paušální péče +
     24/7 pohotovost + prioritní SLA).
   - Výběr varianty klientem na webu NIKDY sám neuzavře smlouvu ani nemutuje účetní databázi
     napřímo — deterministicky založí strukturovaný návrh smlouvy do `Decisions`
     (`mutation_confirm=True`, `status="pending"`) a připraví předávku do podpisového workflow
     (`esign-bridge` dle S5 ve stavu `DRAFT`).
3. HTML šablony (`render_confirm_page_html`, `render_quote_page_html`), volitelný HTTP handler
   a CLI (`--demo-dod --json`).
"""

from __future__ import annotations

import argparse
import base64
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import hmac
import html
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import socket
import sys
import threading
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse
import uuid
from zoneinfo import ZoneInfo

VERSION = "3.35"
RELEASE_TAG = "Polarita-3.35"
PRAGUE_TZ = ZoneInfo("Europe/Prague")

COMPANY_NAME = "Polarita s.r.o."
COMPANY_ICO = "14180324"
COMPANY_DIC = "CZ14180324"
BRANCH_ID = "CZ-101"

CASE_ID_RE = re.compile(r"^POL-\d{4}-\d{5}$")
DEFAULT_LINK_TTL_SECONDS = 7 * 24 * 3600
MAX_USER_AGENT_LEN = 512

REPO_ROOT = Path(__file__).resolve().parents[2]
_S3_CANDIDATES = (
    Path(os.environ["POLARITA_S3_DIR"]) if os.environ.get("POLARITA_S3_DIR") else None,
    Path(__file__).resolve().parent / "balicky" / "S3-konfigurator-a-tarify",
    REPO_ROOT / "balicky" / "S3-konfigurator-a-tarify",
)
S3_DIR = next(
    (c for c in _S3_CANDIDATES if c is not None and (c / "pricing.py").is_file()),
    REPO_ROOT / "balicky" / "S3-konfigurator-a-tarify",
)
S3_PRICING_PATH = S3_DIR / "pricing.py"
DEFAULT_BRANA_SOCK = Path(os.environ.get("POLARITA_BRANA_SOCK", "/run/pol-agent-brana/brana.sock"))

OWNER_ZAKAZKY_PID = "3405"
OWNER_ROZPOCTAR_PID = "3402"
OWNER_PRAVO_PID = "3501"
APPROVER_JEDNATEL_PID = "1001"
ARCHIVE_BASE_DIR = "/srv/polarita/data/legal-archive/"

_S3_MODULE_CACHE: Any | None = None


def _load_s3_pricing() -> Any:
    """Načte deterministické cenové jádro balíčku S3 (`pricing.py`)."""
    global _S3_MODULE_CACHE
    if _S3_MODULE_CACHE is not None:
        return _S3_MODULE_CACHE
    spec = importlib.util.spec_from_file_location("polarita_s3_pricing", S3_PRICING_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst S3 cenové jádro z {S3_PRICING_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["polarita_s3_pricing"] = module
    spec.loader.exec_module(module)
    _S3_MODULE_CACHE = module
    return module


def _canonical_json(data: Any) -> str:
    """Kanonická deterministická serializace JSON bez mezer pro kryptografické otisky."""
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256_hex(text: str | bytes) -> str:
    """Vrátí hexadecimální SHA-256 otisk."""
    raw = text.encode("utf-8") if isinstance(text, str) else text
    return hashlib.sha256(raw).hexdigest()


def _b64url_encode(raw: bytes) -> str:
    """Zakóduje bajty do URL-safe base64 bez koncového '='."""
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(token_part: str) -> bytes:
    """Dekóduje URL-safe base64 část tokenu; při chybě vyvolá ValueError."""
    if not token_part or not re.fullmatch(r"[A-Za-z0-9_-]+", token_part):
        raise ValueError("Neplatné znaky v base64url části tokenu.")
    padding = "=" * (-len(token_part) % 4)
    return base64.urlsafe_b64decode(token_part + padding)


def _validate_case_id(case_id: str) -> str:
    """Ověří formát čísla spisu `POL-RRRR-NNNNN`."""
    cleaned = str(case_id or "").strip()
    if not CASE_ID_RE.fullmatch(cleaned):
        raise ValueError(f"Neplatné case_id '{case_id}'; očekáván formát POL-RRRR-NNNNN.")
    return cleaned


def _normalize_client_ip(client_ip: str | None) -> str:
    """Ověří a normalizuje IPv4/IPv6 adresu klienta."""
    raw = str(client_ip or "").strip()
    if not raw:
        raise ValueError("Chybí IP adresa klienta pro auditní záznam.")
    return str(ipaddress.ip_address(raw))


def _sanitize_user_agent(user_agent: str | None) -> str:
    """Vyčistí User-Agent hlavičku od řídicích znaků a omezí její délku."""
    raw = str(user_agent or "").strip()
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", raw).strip()
    if not cleaned:
        return "unknown"
    return cleaned[:MAX_USER_AGENT_LEN]


def _format_timestamps(dt_utc: datetime) -> dict[str, Any]:
    """Vytvoří časovou stopu současně v UTC i Europe/Prague."""
    if dt_utc.tzinfo is None:
        dt_utc = dt_utc.replace(tzinfo=timezone.utc)
    else:
        dt_utc = dt_utc.astimezone(timezone.utc)
    dt_prague = dt_utc.astimezone(PRAGUE_TZ)
    return {
        "epoch": int(dt_utc.timestamp()),
        "utc_iso": dt_utc.isoformat(),
        "prague_iso": dt_prague.isoformat(),
        "prague_human": dt_prague.strftime("%d.%m.%Y %H:%M:%S %Z"),
    }


def _parse_iso_term(term_value: str) -> str:
    """Validuje termín ve formátu YYYY-MM-DD nebo ISO-8601 datetime."""
    raw = str(term_value or "").strip()
    if not raw:
        raise ValueError("Termín revize nesmí být prázdný.")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        date.fromisoformat(raw)
        return raw
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=PRAGUE_TZ)
    return parsed.isoformat()


def _czk_str(value: Decimal | int | float) -> str:
    """Formátuje částku v celých Kč s mezerami po tisících."""
    whole = Decimal(str(value)).quantize(Decimal("1"))
    return f"{int(whole):,}".replace(",", " ") + " Kč"


class SignedScheduleLinkService:
    """Služba podepsaných jednorázových 1-klik odkazů pro potvrzení či přeplánování termínu revize."""

    VALID_ACTIONS = frozenset({"confirm", "reschedule"})

    def __init__(
        self,
        *,
        secret_key: bytes | str,
        base_url: str = "https://portal.polarita.cz/terminy",
        now_fn: Callable[[], datetime] | None = None,
        state_path: Path | str | None = None,
    ) -> None:
        if isinstance(secret_key, str):
            key_bytes = secret_key.encode("utf-8")
        elif isinstance(secret_key, (bytes, bytearray)):
            key_bytes = bytes(secret_key)
        else:
            raise TypeError("secret_key musí být bytes nebo str.")
        if len(key_bytes) < 16:
            raise ValueError("secret_key musí mít alespoň 16 bajtů.")
        self._secret_key = key_bytes
        self.base_url = base_url.rstrip("/")
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._state_path = Path(state_path) if state_path is not None else None
        self._lock = threading.RLock()

        self._tokens: dict[str, dict[str, Any]] = {}
        self._consumed_nonces: dict[str, dict[str, Any]] = {}
        self._lhutnik_records: dict[str, dict[str, Any]] = {}
        self._resource_calendar: dict[str, dict[str, Any]] = {}
        self._stream_events: dict[str, list[dict[str, Any]]] = {}
        self._audit_log: list[dict[str, Any]] = []

        if self._state_path is not None and self._state_path.exists():
            self._load_state()

    def _now_utc(self) -> datetime:
        current = self._now_fn()
        if current.tzinfo is None:
            return current.replace(tzinfo=timezone.utc)
        return current.astimezone(timezone.utc)

    def _sign_encoded_payload(self, payload_b64: str) -> bytes:
        return hmac.new(self._secret_key, payload_b64.encode("ascii"), hashlib.sha256).digest()

    def _save_state(self) -> None:
        if self._state_path is None:
            return
        with self._lock:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            snapshot = {
                "tokens": self._tokens,
                "consumed_nonces": self._consumed_nonces,
                "lhutnik_records": self._lhutnik_records,
                "resource_calendar": self._resource_calendar,
                "stream_events": self._stream_events,
                "audit_log": self._audit_log,
            }
            tmp_path = self._state_path.with_name(
                f".{self._state_path.name}.tmp.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}"
            )
            tmp_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp_path, self._state_path)

    def _load_state(self) -> None:
        if self._state_path is None or not self._state_path.exists():
            return
        with self._lock:
            snapshot = json.loads(self._state_path.read_text(encoding="utf-8"))
            self._tokens = dict(snapshot.get("tokens") or {})
            self._consumed_nonces = dict(snapshot.get("consumed_nonces") or {})
            self._lhutnik_records = dict(snapshot.get("lhutnik_records") or {})
            self._resource_calendar = dict(snapshot.get("resource_calendar") or {})
            self._stream_events = dict(snapshot.get("stream_events") or {})
            self._audit_log = list(snapshot.get("audit_log") or [])

    def create_link(
        self,
        *,
        case_id: str,
        object_id: str,
        object_name: str,
        proposed_term: str,
        action: str = "confirm",
        revision_type: str = "Pravidelná elektro revize společných prostor a hromosvodu",
        recipient_email: str = "vybor@klient.example",
        technician_id: str = "3403",
        van_code: str = "VAN-01",
        ttl_seconds: int = DEFAULT_LINK_TTL_SECONDS,
        offered_slots: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Vygeneruje podepsaný jednorázový 1-klik URL odkaz pro potvrzení nebo přeplánování."""
        valid_case_id = _validate_case_id(case_id)
        if action not in self.VALID_ACTIONS:
            raise ValueError(f"Neplatná akce '{action}'; povolené: {sorted(self.VALID_ACTIONS)}.")
        if not isinstance(ttl_seconds, int) or isinstance(ttl_seconds, bool) or ttl_seconds <= 0:
            raise ValueError("ttl_seconds musí být kladné celé číslo.")

        clean_term = _parse_iso_term(proposed_term)
        clean_object_id = str(object_id or "").strip()
        clean_object_name = str(object_name or "").strip()
        if not clean_object_id or not clean_object_name:
            raise ValueError("object_id a object_name nesmí být prázdné.")

        now_utc = self._now_utc()
        iat = int(now_utc.timestamp())
        exp = iat + ttl_seconds
        exp_dt = datetime.fromtimestamp(exp, tz=timezone.utc)
        exp_ts = _format_timestamps(exp_dt)
        iat_ts = _format_timestamps(now_utc)

        nonce = secrets.token_urlsafe(18)
        token_id = f"SLK-{uuid.uuid4().hex[:12].upper()}"
        slots = [_parse_iso_term(s) for s in (offered_slots or ())]

        payload = {
            "v": 1,
            "token_id": token_id,
            "nonce": nonce,
            "action": action,
            "case_id": valid_case_id,
            "object_id": clean_object_id,
            "object_name": clean_object_name,
            "proposed_term": clean_term,
            "revision_type": str(revision_type).strip(),
            "recipient_email": str(recipient_email).strip(),
            "technician_id": str(technician_id).strip(),
            "van_code": str(van_code).strip(),
            "offered_slots": slots,
            "iat": iat,
            "exp": exp,
        }
        payload_b64 = _b64url_encode(_canonical_json(payload).encode("utf-8"))
        sig_b64 = _b64url_encode(self._sign_encoded_payload(payload_b64))
        token = f"{payload_b64}.{sig_b64}"

        route = "potvrdit" if action == "confirm" else "preplanovat"
        url = f"{self.base_url}/{route}?{urlencode({'token': token})}"

        with self._lock:
            self._tokens[nonce] = {
                "token_id": token_id,
                "case_id": valid_case_id,
                "object_id": clean_object_id,
                "object_name": clean_object_name,
                "action": action,
                "proposed_term": clean_term,
                "issued_at_utc": iat_ts["utc_iso"],
                "expires_at_utc": exp_ts["utc_iso"],
                "exp": exp,
                "consumed": False,
            }
            self._lhutnik_records.setdefault(
                valid_case_id,
                {
                    "case_id": valid_case_id,
                    "object_id": clean_object_id,
                    "object_name": clean_object_name,
                    "revision_type": payload["revision_type"],
                    "scheduled_term": clean_term,
                    "status": "PROPOSED",
                    "lhutnik_path": f"/lhutnik/spis/{valid_case_id}",
                    "updated_at_utc": iat_ts["utc_iso"],
                },
            )
            self._resource_calendar.setdefault(
                valid_case_id,
                {
                    "case_id": valid_case_id,
                    "object_id": clean_object_id,
                    "technician_id": payload["technician_id"],
                    "van_code": payload["van_code"],
                    "term": clean_term,
                    "calendar_status": "TENTATIVE",
                    "updated_at_utc": iat_ts["utc_iso"],
                },
            )
            self._save_state()

        action_label = "Potvrzení termínu revize" if action == "confirm" else "Přeplánování termínu revize"
        return {
            "token": token,
            "token_id": token_id,
            "nonce": nonce,
            "action": action,
            "case_id": valid_case_id,
            "object_id": clean_object_id,
            "object_name": clean_object_name,
            "proposed_term": clean_term,
            "url": url,
            "iat": iat,
            "exp": exp,
            "issued_at_utc": iat_ts["utc_iso"],
            "expires_at_utc": exp_ts["utc_iso"],
            "expires_at_prague": exp_ts["prague_iso"],
            "email_subject": f"{action_label} · {clean_object_name} ({valid_case_id})",
            "email_preview": (
                f"Dobrý den, jedním kliknutím bez přihlášení potvrďte termín revize "
                f"{clean_term} pro objekt {clean_object_name}: {url}"
            ),
        }

    def _verify_and_decode(self, token: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Ověří HMAC-SHA256 podpis a dekóduje payload. Při neplatném podpisu vrací (None, error_response)."""
        if not isinstance(token, str) or token.count(".") != 1:
            return None, self._error_response(
                HTTPStatus.FORBIDDEN,
                "INVALID_SIGNATURE",
                "Neplatný nebo poškozený formát podepsaného odkazu.",
            )
        payload_b64, sig_b64 = token.split(".", 1)
        try:
            provided_sig = _b64url_decode(sig_b64)
            expected_sig = self._sign_encoded_payload(payload_b64)
        except ValueError:
            return None, self._error_response(
                HTTPStatus.FORBIDDEN,
                "INVALID_SIGNATURE",
                "Podpis odkazu má neplatné kódování.",
            )

        if not hmac.compare_digest(provided_sig, expected_sig):
            return None, self._error_response(
                HTTPStatus.FORBIDDEN,
                "INVALID_SIGNATURE",
                "Kryptografický podpis odkazu nesouhlasí (HTTP 403).",
            )

        try:
            payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
            return None, self._error_response(
                HTTPStatus.FORBIDDEN,
                "INVALID_SIGNATURE",
                "Obsah podepsaného odkazu nelze přečíst.",
            )

        required_keys = {"v", "token_id", "nonce", "action", "case_id", "object_id", "object_name", "proposed_term", "exp"}
        if not isinstance(payload, dict) or not required_keys.issubset(payload.keys()):
            return None, self._error_response(
                HTTPStatus.FORBIDDEN,
                "INVALID_SIGNATURE",
                "Podepsaný odkaz neobsahuje povinná pole.",
            )
        if payload.get("action") not in self.VALID_ACTIONS or not CASE_ID_RE.fullmatch(str(payload.get("case_id", ""))):
            return None, self._error_response(
                HTTPStatus.FORBIDDEN,
                "INVALID_SIGNATURE",
                "Podepsaný odkaz obsahuje neplatnou akci nebo číslo spisu.",
            )
        return payload, None

    def _error_response(
        self,
        status: HTTPStatus,
        error_code: str,
        message: str,
        *,
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        ts = _format_timestamps(self._now_utc())
        body: dict[str, Any] = {
            "ok": False,
            "http_status": int(status.value),
            "http_reason": status.phrase,
            "error_code": error_code,
            "message": message,
            "timestamp_utc": ts["utc_iso"],
            "timestamp_prague": ts["prague_iso"],
        }
        if extra:
            body.update(extra)
        return body

    def verify_token_preview(self, token: str) -> dict[str, Any]:
        """Zkontroluje platnost odkazu bez jeho spotřebování (např. pro zobrazení formuláře přeplánování)."""
        with self._lock:
            payload, err = self._verify_and_decode(token)
            if err is not None:
                return err
            assert payload is not None
            now_ts = _format_timestamps(self._now_utc())
            if now_ts["epoch"] >= int(payload["exp"]):
                return self._error_response(
                    HTTPStatus.GONE,
                    "TOKEN_EXPIRED",
                    "Platnost jednorázového odkazu vypršela (410 Gone).",
                    extra={"case_id": payload["case_id"], "token_id": payload["token_id"]},
                )
            nonce = str(payload["nonce"])
            if nonce in self._consumed_nonces or self._tokens.get(nonce, {}).get("consumed"):
                return self._error_response(
                    HTTPStatus.GONE,
                    "TOKEN_USED",
                    "Jednorázový odkaz již byl použit a je zneplatněn (410 Gone).",
                    extra={"case_id": payload["case_id"], "token_id": payload["token_id"]},
                )
            return {
                "ok": True,
                "http_status": int(HTTPStatus.OK.value),
                "http_reason": HTTPStatus.OK.phrase,
                "status": "VALID_PREVIEW",
                "payload": payload,
            }

    def handle_click(
        self,
        token: str,
        *,
        client_ip: str,
        user_agent: str,
        requested_term: str | None = None,
        expected_action: str | None = None,
    ) -> dict[str, Any]:
        """Zpracuje 1-klik potvrzení nebo přeplánování termínu a zapíše důkazní stopu."""
        with self._lock:
            return self._handle_click_locked(
                token,
                client_ip=client_ip,
                user_agent=user_agent,
                requested_term=requested_term,
                expected_action=expected_action,
            )

    def _handle_click_locked(
        self,
        token: str,
        *,
        client_ip: str,
        user_agent: str,
        requested_term: str | None = None,
        expected_action: str | None = None,
    ) -> dict[str, Any]:
        payload, err = self._verify_and_decode(token)
        if err is not None:
            self._audit_log.append(
                {
                    "event": "CLICK_REJECTED",
                    "error_code": err["error_code"],
                    "http_status": err["http_status"],
                    "client_ip": _normalize_client_ip(client_ip) if client_ip else "unknown",
                    "user_agent": _sanitize_user_agent(user_agent),
                    "timestamp_utc": err["timestamp_utc"],
                }
            )
            self._save_state()
            return err
        assert payload is not None

        now_utc = self._now_utc()
        ts = _format_timestamps(now_utc)
        nonce = str(payload["nonce"])
        case_id = str(payload["case_id"])
        action = str(payload["action"])

        if ts["epoch"] >= int(payload["exp"]):
            resp = self._error_response(
                HTTPStatus.GONE,
                "TOKEN_EXPIRED",
                "Platnost jednorázového odkazu vypršela (410 Gone). Požádejte o nový termín.",
                extra={"case_id": case_id, "token_id": payload["token_id"], "nonce": nonce},
            )
            self._audit_log.append({"event": "TOKEN_EXPIRED", "case_id": case_id, "nonce": nonce, "timestamp_utc": ts["utc_iso"]})
            self._save_state()
            return resp

        if nonce in self._consumed_nonces or self._tokens.get(nonce, {}).get("consumed"):
            resp = self._error_response(
                HTTPStatus.GONE,
                "TOKEN_USED",
                "Jednorázový odkaz již byl jednou použit (410 Gone).",
                extra={
                    "case_id": case_id,
                    "token_id": payload["token_id"],
                    "nonce": nonce,
                    "previously_consumed_at_utc": self._consumed_nonces.get(nonce, {}).get("consumed_at_utc"),
                },
            )
            self._audit_log.append({"event": "TOKEN_USED_REPLAY", "case_id": case_id, "nonce": nonce, "timestamp_utc": ts["utc_iso"]})
            self._save_state()
            return resp

        if expected_action is not None and action != expected_action:
            return self._error_response(
                HTTPStatus.BAD_REQUEST,
                "ACTION_MISMATCH",
                f"Odkaz je určen pro akci '{action}', nikoli '{expected_action}'.",
            )

        clean_ip = _normalize_client_ip(client_ip)
        clean_ua = _sanitize_user_agent(user_agent)

        if action == "confirm":
            final_term = str(payload["proposed_term"])
            new_status = "CONFIRMED"
            calendar_status = "BOOKED"
            stream_title = f"1-klik potvrzení termínu revize ({final_term})"
        else:
            if not requested_term:
                return self._error_response(
                    HTTPStatus.BAD_REQUEST,
                    "MISSING_REQUESTED_TERM",
                    "Pro přeplánování termínu je nutné zadat nový požadovaný termín.",
                    extra={"case_id": case_id, "offered_slots": payload.get("offered_slots") or []},
                )
            try:
                final_term = _parse_iso_term(requested_term)
            except ValueError as exc:
                return self._error_response(
                    HTTPStatus.BAD_REQUEST,
                    "INVALID_TERM",
                    f"Neplatný formát požadovaného termínu: {exc}",
                    extra={"case_id": case_id},
                )
            offered = payload.get("offered_slots") or []
            if offered and final_term not in offered:
                return self._error_response(
                    HTTPStatus.BAD_REQUEST,
                    "TERM_NOT_IN_OFFERED_SLOTS",
                    "Zvolený termín není mezi nabídnutými volnými okny.",
                    extra={"case_id": case_id, "offered_slots": offered},
                )
            new_status = "RESCHEDULED"
            calendar_status = "RESCHEDULED"
            stream_title = f"1-klik přeplánování termínu revize ({payload['proposed_term']} -> {final_term})"

        evidence_basis = {
            "token_id": payload["token_id"],
            "nonce": nonce,
            "case_id": case_id,
            "object_id": payload["object_id"],
            "action": action,
            "proposed_term": payload["proposed_term"],
            "final_term": final_term,
            "client_ip": clean_ip,
            "user_agent": clean_ua,
            "timestamp_utc": ts["utc_iso"],
        }
        evidence_sha256 = _sha256_hex(_canonical_json(evidence_basis))

        self._consumed_nonces[nonce] = {
            "token_id": payload["token_id"],
            "case_id": case_id,
            "action": action,
            "consumed_at_utc": ts["utc_iso"],
            "consumed_at_prague": ts["prague_iso"],
            "client_ip": clean_ip,
            "user_agent": clean_ua,
            "evidence_sha256": evidence_sha256,
        }
        if nonce in self._tokens:
            self._tokens[nonce]["consumed"] = True
            self._tokens[nonce]["consumed_at_utc"] = ts["utc_iso"]

        lhutnik_update = {
            "case_id": case_id,
            "object_id": payload["object_id"],
            "object_name": payload["object_name"],
            "revision_type": payload.get("revision_type"),
            "status": new_status,
            "previous_term": payload["proposed_term"],
            "scheduled_term": final_term,
            "confirmed_via": "1-click-hmac-no-login",
            "confirmed_at_utc": ts["utc_iso"],
            "confirmed_at_prague": ts["prague_iso"],
            "evidence_sha256": evidence_sha256,
            "lhutnik_path": f"/lhutnik/spis/{case_id}",
            "updated_at_utc": ts["utc_iso"],
        }
        self._lhutnik_records[case_id] = lhutnik_update

        calendar_update = {
            "case_id": case_id,
            "object_id": payload["object_id"],
            "object_name": payload["object_name"],
            "technician_id": payload.get("technician_id") or "3403",
            "van_code": payload.get("van_code") or "VAN-01",
            "term": final_term,
            "previous_term": payload["proposed_term"] if action == "reschedule" else None,
            "calendar_status": calendar_status,
            "updated_at_utc": ts["utc_iso"],
            "updated_at_prague": ts["prague_iso"],
        }
        self._resource_calendar[case_id] = calendar_update

        stream_event = {
            "event_id": f"STR-{uuid.uuid4().hex[:10].upper()}",
            "case_id": case_id,
            "zdroj": "revize",
            "channel": "1-klik-email",
            "titulek": stream_title,
            "detail": (
                f"Výbor SVJ / klient potvrdil bez přihlášení ({action}). "
                f"Termín: {final_term} | IP: {clean_ip} | Čas: {ts['prague_human']} | "
                f"Důkaz SHA-256: {evidence_sha256[:16]}..."
            ),
            "odkaz": f"/lhutnik/spis/{case_id}",
            "timestamp_utc": ts["utc_iso"],
            "timestamp_prague": ts["prague_iso"],
            "client_ip": clean_ip,
            "user_agent": clean_ua,
            "evidence_sha256": evidence_sha256,
        }
        self._stream_events.setdefault(case_id, []).append(stream_event)
        self._audit_log.append(
            {
                "event": f"SCHEDULE_{new_status}",
                "case_id": case_id,
                "token_id": payload["token_id"],
                "nonce": nonce,
                "client_ip": clean_ip,
                "timestamp_utc": ts["utc_iso"],
                "evidence_sha256": evidence_sha256,
            }
        )
        self._save_state()

        return {
            "ok": True,
            "http_status": int(HTTPStatus.OK.value),
            "http_reason": HTTPStatus.OK.phrase,
            "status": new_status,
            "action": action,
            "token_id": payload["token_id"],
            "nonce": nonce,
            "token_consumed": True,
            "case_id": case_id,
            "object_id": payload["object_id"],
            "object_name": payload["object_name"],
            "proposed_term": payload["proposed_term"],
            "confirmed_term": final_term,
            "evidence": {
                "client_ip": clean_ip,
                "user_agent": clean_ua,
                "timestamp_utc": ts["utc_iso"],
                "timestamp_prague": ts["prague_iso"],
                "prague_human": ts["prague_human"],
                "evidence_sha256": evidence_sha256,
            },
            "lhutnik_update": lhutnik_update,
            "resource_calendar_update": calendar_update,
            "stream_event": stream_event,
        }

    def get_lhutnik_record(self, case_id: str) -> dict[str, Any] | None:
        """Vrátí aktuální stav záznamu pro `/lhutnik/`."""
        with self._lock:
            rec = self._lhutnik_records.get(_validate_case_id(case_id))
            return dict(rec) if rec is not None else None

    def get_calendar_entry(self, case_id: str) -> dict[str, Any] | None:
        """Vrátí aktuální rezervaci v kalendáři zdrojů."""
        with self._lock:
            entry = self._resource_calendar.get(_validate_case_id(case_id))
            return dict(entry) if entry is not None else None

    def get_stream_events(self, case_id: str) -> list[dict[str, Any]]:
        """Vrátí události zapsané do 360° Streamu spisu."""
        with self._lock:
            return list(self._stream_events.get(_validate_case_id(case_id), []))


def _default_submit_decisions(
    proposal: Mapping[str, Any],
    *,
    brana_sock: Path | str = DEFAULT_BRANA_SOCK,
) -> dict[str, Any]:
    """Odešle návrh smlouvy do fronty `Decisions` přes `brana.sock` (nikdy přímá mutace DB)."""
    sock_path = Path(brana_sock)
    req = {
        "agent_id": OWNER_ZAKAZKY_PID,
        "app": "decisions",
        "action": "propose",
        "args": dict(proposal),
    }
    raw_req = (json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8")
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
    parsed = json.loads(raw_resp) if raw_resp else {}
    return {"transport": "brana.sock", "action": "decisions.propose", "response": parsed}


class MultiTierQuoteService:
    """Generátor 3pásmových webových nabídek napojený na S3 (`cenik.json`) + Decisions + esign-bridge."""

    VARIANT_ORDER = ("ZAKLAD", "STANDARD", "ELEKTRO_SPRAVA_MRR")

    def __init__(
        self,
        *,
        price_list: Mapping[str, Any] | None = None,
        offer_date: date | None = None,
        submit_decisions_fn: Callable[[Mapping[str, Any]], Any] | None = None,
        brana_sock: Path | str = DEFAULT_BRANA_SOCK,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._pricing = _load_s3_pricing()
        if price_list is None:
            loaded = self._pricing.load_price_list()
        else:
            loaded = self._pricing.validate_price_list(dict(price_list))
        self._price_list: dict[str, Any] = loaded
        self._default_offer_date = offer_date
        self._submit_decisions_fn = submit_decisions_fn
        self._brana_sock = Path(brana_sock)
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._proposals: list[dict[str, Any]] = []

    def _now_utc(self) -> datetime:
        current = self._now_fn()
        if current.tzinfo is None:
            return current.replace(tzinfo=timezone.utc)
        return current.astimezone(timezone.utc)

    def _effective_offer_date(self, offer_date: date | None) -> date:
        if offer_date is not None:
            return offer_date
        if self._default_offer_date is not None:
            return self._default_offer_date
        return self._now_fn().astimezone(PRAGUE_TZ).date()

    def _find_mrr_tariff(self, tariff_code: str) -> dict[str, Any]:
        for item in self._price_list["mrr_tariffs"]:
            if item["code"] == tariff_code:
                return item
        raise self._pricing.PricingError(f"Neznámý S3 tarif MRR: {tariff_code}")

    def build_quote(
        self,
        *,
        case_id: str,
        client_name: str,
        object_name: str,
        objects: int = 1,
        extra_entrances: int = 0,
        reduced_residential_vat: bool = True,
        offer_date: date | None = None,
        mrr_tariff_code: str = "MAXI_AREAL_B2B",
        zaklad_revision_hours: float = 4.0,
        standard_revision_hours: float = 5.0,
        standard_electrotech_hours: float = 3.0,
        standard_material_purchase_cost: float = 1200.0,
        zaklad_direct_cost_ratio: float = 0.62,
        standard_direct_cost_ratio: float = 0.65,
    ) -> dict[str, Any]:
        """Vytvoří 3 varianty nabídky (Základ / Standard / Elektro Správa MRR) nad S3 cenovým jádrem."""
        valid_case_id = _validate_case_id(case_id)
        if not str(client_name or "").strip() or not str(object_name or "").strip():
            raise ValueError("client_name a object_name nesmí být prázdné.")
        if isinstance(objects, bool) or not isinstance(objects, int) or objects < 1:
            raise ValueError("objects musí být celé číslo >= 1.")
        if isinstance(extra_entrances, bool) or not isinstance(extra_entrances, int) or extra_entrances < 0:
            raise ValueError("extra_entrances musí být celé číslo >= 0.")

        ref_date = self._effective_offer_date(offer_date)
        self._pricing.require_approved(self._price_list, ref_date)

        scale = Decimal(objects) + Decimal(extra_entrances) * Decimal("0.5")
        vat_rate_pct = (
            self._price_list["meta"]["vat_rates"]["residential_reduced_pct"]
            if reduced_residential_vat
            else self._price_list["meta"]["vat_rates"]["standard_pct"]
        )

        # 1. Varianta Základ: jednorázová revize
        zaklad_hours = float((Decimal(str(zaklad_revision_hours)) * scale).quantize(Decimal("0.5")))
        zaklad_labour_net = self._pricing.labour_price(
            self._price_list,
            {"revision_technician": zaklad_hours},
        )
        zaklad_direct_costs = (zaklad_labour_net * Decimal(str(zaklad_direct_cost_ratio))).quantize(Decimal("0.01"))
        zaklad_margin = self._pricing.offer_margin_check(
            self._price_list,
            zaklad_labour_net,
            Decimal("0.00"),
            zaklad_direct_costs,
            offer_date=ref_date,
        )
        zaklad_vat = self._pricing.with_vat(
            self._price_list,
            zaklad_margin["price_without_vat"],
            reduced_residential=reduced_residential_vat,
        )
        variant_zaklad = {
            "code": "ZAKLAD",
            "label": "Základ",
            "subtitle": "Jednorázová revize",
            "billing_model": "one_off",
            "s3_source": "hourly_rates.revision_technician",
            "s3_tariff_code": None,
            "price_without_vat_czk": str(zaklad_margin["price_without_vat"]),
            "price_with_vat_czk": str(zaklad_vat),
            "price_display": _czk_str(zaklad_margin["price_without_vat"]),
            "period_label": "jednorázově bez DPH",
            "vat_rate_pct": vat_rate_pct,
            "labour_without_vat_czk": str(zaklad_labour_net),
            "material_without_vat_czk": "0.00",
            "margin_check": {
                "contribution_margin_pct": str(zaklad_margin["contribution_margin_pct"]),
                "minimum_pct": str(zaklad_margin["minimum_pct"]),
                "hard_stop": bool(zaklad_margin["hard_stop"]),
            },
            "sla_response": "dle sjednaného termínu revize",
            "includes": [
                "Jednorázová revize elektrické instalace objektu",
                "Výchozí / pravidelná revizní zpráva v PDF",
                "Zápis lhůty příští revize do /lhutnik/",
            ],
            "document_type": "Smlouva o dílo",
            "s1_template": "sestava-01-smlouva-o-dilo",
        }

        # 2. Varianta Standard: revize + odstranění drobných závad + digitální kniha
        std_rev_h = float((Decimal(str(standard_revision_hours)) * scale).quantize(Decimal("0.5")))
        std_elec_h = float((Decimal(str(standard_electrotech_hours)) * scale).quantize(Decimal("0.5")))
        std_labour_net = self._pricing.labour_price(
            self._price_list,
            {"revision_technician": std_rev_h, "electrotechnician": std_elec_h},
        )
        std_mat_cost = (Decimal(str(standard_material_purchase_cost)) * scale).quantize(Decimal("0.01"))
        std_material_net = self._pricing.material_price(self._price_list, std_mat_cost)
        std_total_net = std_labour_net + std_material_net
        std_direct_costs = (std_total_net * Decimal(str(standard_direct_cost_ratio))).quantize(Decimal("0.01"))
        std_margin = self._pricing.offer_margin_check(
            self._price_list,
            std_labour_net,
            std_material_net,
            std_direct_costs,
            offer_date=ref_date,
        )
        std_vat = self._pricing.with_vat(
            self._price_list,
            std_margin["price_without_vat"],
            reduced_residential=reduced_residential_vat,
        )
        variant_standard = {
            "code": "STANDARD",
            "label": "Standard",
            "subtitle": "Revize + odstranění drobných závad + digitální kniha",
            "billing_model": "one_off",
            "s3_source": "hourly_rates + material_markup_pct",
            "s3_tariff_code": None,
            "price_without_vat_czk": str(std_margin["price_without_vat"]),
            "price_with_vat_czk": str(std_vat),
            "price_display": _czk_str(std_margin["price_without_vat"]),
            "period_label": "jednorázově bez DPH",
            "vat_rate_pct": vat_rate_pct,
            "labour_without_vat_czk": str(std_labour_net),
            "material_without_vat_czk": str(std_material_net),
            "margin_check": {
                "contribution_margin_pct": str(std_margin["contribution_margin_pct"]),
                "minimum_pct": str(std_margin["minimum_pct"]),
                "hard_stop": bool(std_margin["hard_stop"]),
            },
            "sla_response": "kompletní vyřízení do 10 pracovních dnů",
            "includes": [
                "Vše z varianty Základ",
                "Odstranění drobných závad na místě (svorky, popisky, jističe, krytí)",
                "Založení Digitální knihy objektu pod QR kódem na rozváděči",
                "Uložení fotodokumentace a protokolů do 360° Karty spisu",
            ],
            "document_type": "Smlouva o dílo",
            "s1_template": "sestava-01-smlouva-o-dilo",
        }

        # 3. Varianta Elektro Správa MRR: pravidelná paušální péče + 24/7 pohotovost + prioritní SLA
        tariff = self._find_mrr_tariff(mrr_tariff_code)
        mrr_monthly_net = self._pricing.monthly_fee(self._price_list, mrr_tariff_code, objects, extra_entrances)
        mrr_annual_net = self._pricing.annual_fee(self._price_list, mrr_tariff_code, objects, extra_entrances)
        mrr_monthly_vat = self._pricing.with_vat(
            self._price_list,
            mrr_monthly_net,
            reduced_residential=reduced_residential_vat,
        )
        mrr_annual_vat = self._pricing.with_vat(
            self._price_list,
            mrr_annual_net,
            reduced_residential=reduced_residential_vat,
        )
        mrr_includes = list(tariff["includes"])
        if not any("24/7" in item for item in mrr_includes):
            mrr_includes.append("24/7 pohotovostní dispečink P1 a prioritní SLA odezva")
        variant_mrr = {
            "code": "ELEKTRO_SPRAVA_MRR",
            "label": "Elektro Správa MRR",
            "subtitle": "Pravidelná paušální péče + 24/7 pohotovost + prioritní SLA",
            "billing_model": "mrr",
            "s3_source": f"mrr_tariffs[{mrr_tariff_code}]",
            "s3_tariff_code": mrr_tariff_code,
            "s3_tariff_label": tariff["label"],
            "monthly_without_vat_czk": str(mrr_monthly_net),
            "monthly_with_vat_czk": str(mrr_monthly_vat),
            "annual_without_vat_czk": str(mrr_annual_net),
            "annual_with_vat_czk": str(mrr_annual_vat),
            "price_without_vat_czk": str(mrr_monthly_net),
            "price_with_vat_czk": str(mrr_monthly_vat),
            "price_display": _czk_str(mrr_monthly_net) + " / měs.",
            "annual_display": _czk_str(mrr_annual_net) + " / rok",
            "period_label": "měsíční paušál bez DPH",
            "vat_rate_pct": vat_rate_pct,
            "labour_discount_pct": tariff["labour_discount_pct"],
            "sla_response": f"{tariff['sla_response']} + 24/7 pohotovost P1",
            "margin_check": {
                "contribution_margin_pct": str(self._price_list["minimum_contribution_margin_pct"]),
                "minimum_pct": str(self._price_list["minimum_contribution_margin_pct"]),
                "hard_stop": False,
            },
            "includes": mrr_includes,
            "indexation": self._price_list["indexation"],
            "document_type": "Servisní smlouva Elektro Správa SVJ a Firem (MRR)",
            "s1_template": "sestava-02-pausalni-servisni-smlouva-mrr",
        }

        quote_id = f"NAB-{ref_date.strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"
        return {
            "quote_id": quote_id,
            "case_id": valid_case_id,
            "client_name": str(client_name).strip(),
            "object_name": str(object_name).strip(),
            "objects": objects,
            "extra_entrances": extra_entrances,
            "offer_date": ref_date.isoformat(),
            "currency": self._price_list["meta"]["currency"],
            "pricing_version": self._price_list["meta"]["version"],
            "pricing_status": self._price_list["meta"]["status"],
            "pricing_approved_by": self._price_list["meta"]["approved_by"],
            "non_binding_notice": (
                "Výběr varianty je nezávazná poptávka. Smlouvu schvaluje jednatel 1001 "
                "v Decisions a oboustranný podpis probíhá přes konektor esign-bridge."
            ),
            "variants": [variant_zaklad, variant_standard, variant_mrr],
            "variants_by_code": {
                "ZAKLAD": variant_zaklad,
                "STANDARD": variant_standard,
                "ELEKTRO_SPRAVA_MRR": variant_mrr,
            },
        }

    def select_variant(
        self,
        quote: Mapping[str, Any],
        variant_code: str,
        *,
        client_contact: Mapping[str, Any],
        submit_to_decisions: bool = False,
        client_ip: str | None = None,
        user_agent: str | None = None,
    ) -> dict[str, Any]:
        """Zpracuje online výběr varianty: NIKDY neuzavře smlouvu napřímo, založí návrh do Decisions + esign-bridge."""
        case_id = _validate_case_id(str(quote["case_id"]))
        offer_date = date.fromisoformat(str(quote["offer_date"]))
        self._pricing.require_approved(self._price_list, offer_date)

        variants_map = quote.get("variants_by_code") or {v["code"]: v for v in quote.get("variants", [])}
        normalized_req = str(variant_code or "").strip()
        selected: dict[str, Any] | None = variants_map.get(normalized_req.upper())
        if selected is None:
            for item in variants_map.values():
                if item["label"].lower() == normalized_req.lower() or item["code"].lower() == normalized_req.lower():
                    selected = item
                    break
        if selected is None:
            raise ValueError(f"Neznámá varianta nabídky '{variant_code}'.")

        contact_name = str(client_contact.get("name") or quote.get("client_name") or "").strip()
        contact_email = str(client_contact.get("email") or "").strip()
        contact_phone = str(client_contact.get("phone") or "").strip()
        if not contact_name or not contact_email:
            raise ValueError("client_contact musí obsahovat alespoň 'name' a 'email'.")

        ts = _format_timestamps(self._now_utc())
        clean_ip = _normalize_client_ip(client_ip) if client_ip else "127.0.0.1"
        clean_ua = _sanitize_user_agent(user_agent)

        draft_summary = {
            "quote_id": quote["quote_id"],
            "case_id": case_id,
            "branch_id": BRANCH_ID,
            "client_name": quote["client_name"],
            "object_name": quote["object_name"],
            "objects": quote["objects"],
            "extra_entrances": quote["extra_entrances"],
            "variant_code": selected["code"],
            "variant_label": selected["label"],
            "billing_model": selected["billing_model"],
            "s3_tariff_code": selected.get("s3_tariff_code"),
            "price_without_vat_czk": selected["price_without_vat_czk"],
            "price_with_vat_czk": selected["price_with_vat_czk"],
            "document_type": selected["document_type"],
            "s1_template": selected["s1_template"],
            "signer_client": {
                "name": contact_name,
                "email": contact_email,
                "phone": contact_phone,
            },
        }
        draft_sha256 = _sha256_hex(_canonical_json(draft_summary))

        proposal_id = f"DEC-M16-{uuid.uuid4().hex[:10].upper()}"
        envelope_id = f"ENV-{case_id}-{uuid.uuid4().hex[:6].upper()}"
        hard_stop = bool(selected.get("margin_check", {}).get("hard_stop", False))

        decisions_proposal = {
            "proposal_id": proposal_id,
            "target": "decisions",
            "operation": "CONTRACT_PROPOSAL",
            "case_id": case_id,
            "quote_id": quote["quote_id"],
            "envelope_id": envelope_id,
            "mutation_confirm": True,
            "status": "pending",
            "requires_human_approval": True,
            "direct_db_mutation": False,
            "contract_concluded": False,
            "prepared_by": OWNER_ZAKAZKY_PID,
            "pricing_by": OWNER_ROZPOCTAR_PID,
            "legal_reviewer": OWNER_PRAVO_PID,
            "approver": APPROVER_JEDNATEL_PID,
            "margin_hard_stop": hard_stop,
            "title": (
                f"Návrh smlouvy {case_id} · {selected['label']} "
                f"({selected['price_display']})"
            ),
            "summary": (
                f"Klient '{quote['client_name']}' zvolil na webu variantu '{selected['label']}' "
                f"({selected['price_display']}). Smlouva není uzavřena — čeká na posouzení 3501 "
                f"a schválení 1001 (mutation_confirm) před odesláním přes esign-bridge."
            ),
            "variant_code": selected["code"],
            "variant_label": selected["label"],
            "billing_model": selected["billing_model"],
            "s3_tariff_code": selected.get("s3_tariff_code"),
            "price_summary": {
                "price_without_vat_czk": selected["price_without_vat_czk"],
                "price_with_vat_czk": selected["price_with_vat_czk"],
                "monthly_without_vat_czk": selected.get("monthly_without_vat_czk"),
                "annual_without_vat_czk": selected.get("annual_without_vat_czk"),
                "vat_rate_pct": selected["vat_rate_pct"],
            },
            "diff": {
                "before": {
                    "contract_status": "NONE",
                    "envelope_state": None,
                    "billing_calendar_active": False,
                },
                "after": {
                    "contract_status": "PROPOSED_FOR_APPROVAL",
                    "envelope_state": "PENDING_APPROVAL",
                    "variant_code": selected["code"],
                    "variant_label": selected["label"],
                    "s1_template": selected["s1_template"],
                    "sha256_draft_payload": draft_sha256,
                },
            },
            "created_at_utc": ts["utc_iso"],
            "created_at_prague": ts["prague_iso"],
            "client_audit": {
                "client_ip": clean_ip,
                "user_agent": clean_ua,
            },
        }

        esign_bridge_handoff = {
            "connector": "esign-bridge",
            "package": "S5",
            "envelope_id": envelope_id,
            "decisions_proposal_id": proposal_id,
            "case_id": case_id,
            "branch_id": BRANCH_ID,
            "state": "DRAFT",
            "next_states": ["PENDING_APPROVAL", "SENT", "CLIENT_SIGNED", "COUNTERSIGNED_1001", "ARCHIVED"],
            "document_type": selected["document_type"],
            "s1_template": selected["s1_template"],
            "s3_tariff_code": selected.get("s3_tariff_code"),
            "sha256_draft_payload": draft_sha256,
            "signer_client": {
                "name": contact_name,
                "email": contact_email,
                "phone": contact_phone,
            },
            "signer_polarita": APPROVER_JEDNATEL_PID,
            "polarita_signature_method": "JSignPdf + osobní QES na čipu QSCD + kvalifikované časové razítko TSA",
            "server_seal_forbidden": True,
            "client_signature_level": (
                "NEOVĚŘENO — ke schválení 3501 + 1001 (BankID nebo vlastní QES klienta; "
                "SMS PIN je pouze prostý elektronický podpis a nikdy se neoznačuje jako QES)"
            ),
            "channel": "Stalwart Mail",
            "requires_verified_pass_3501": True,
            "requires_mutation_confirm": True,
            "provider_link_created": False,
            "archive_target": ARCHIVE_BASE_DIR,
            "legal_hold": True,
            "created_at_utc": ts["utc_iso"],
        }

        stream_event = {
            "event_id": f"STR-{uuid.uuid4().hex[:10].upper()}",
            "case_id": case_id,
            "zdroj": "zapis",
            "titulek": f"Online výběr nabídky: {selected['label']} -> návrh do Decisions ({proposal_id})",
            "detail": (
                f"Klient zvolil variantu {selected['label']} ({selected['price_display']}). "
                f"Založen návrh {proposal_id} v Decisions a koncept obálky {envelope_id} (DRAFT) pro esign-bridge."
            ),
            "timestamp_utc": ts["utc_iso"],
            "timestamp_prague": ts["prague_iso"],
        }

        submission_result: dict[str, Any] | None = None
        if submit_to_decisions:
            cb = self._submit_decisions_fn or (
                lambda p: _default_submit_decisions(p, brana_sock=self._brana_sock)
            )
            submission_result = cb(decisions_proposal)

        record = {
            "ok": True,
            "status": "PROPOSAL_CREATED",
            "case_id": case_id,
            "quote_id": quote["quote_id"],
            "selected_variant": selected,
            "contract_concluded": False,
            "direct_db_mutation": False,
            "decisions_proposal": decisions_proposal,
            "esign_bridge_handoff": esign_bridge_handoff,
            "stream_event": stream_event,
            "decisions_submission": submission_result,
        }
        self._proposals.append(record)
        return record

    def list_proposals(self) -> list[dict[str, Any]]:
        """Vrátí seznam všech vytvořených návrhů do Decisions."""
        return list(self._proposals)


def render_confirm_page_html(
    result: Mapping[str, Any],
    *,
    reschedule_action_url: str | None = None,
    reschedule_token: str | None = None,
    offered_slots: Sequence[str] | None = None,
) -> str:
    """Vyrenderuje bezpečnou responzivní HTML5 stránku výsledku 1-klik potvrzení/přeplánování."""
    status_code = int(result.get("http_status", 200))
    ok = bool(result.get("ok"))
    case_id = html.escape(str(result.get("case_id") or "—"), quote=True)
    obj_name = html.escape(str(result.get("object_name") or "Objekt SVJ / B2B"), quote=True)
    message = html.escape(str(result.get("message") or ""), quote=True)

    if ok and result.get("status") == "VALID_PREVIEW":
        payload = result.get("payload") or {}
        obj_name = html.escape(str(payload.get("object_name") or obj_name), quote=True)
        case_id = html.escape(str(payload.get("case_id") or case_id), quote=True)
        proposed_term = html.escape(str(payload.get("proposed_term") or ""), quote=True)
        slots = list(offered_slots or payload.get("offered_slots") or ())
        options_html = "".join(
            f'<option value="{html.escape(str(s), quote=True)}">{html.escape(str(s), quote=True)}</option>'
            for s in slots
        )
        form_url = html.escape(reschedule_action_url or "/terminy/preplanovat", quote=True)
        hidden_token_html = (
            f"<input type='hidden' name='token' value='{html.escape(str(reschedule_token), quote=True)}'>"
            if reschedule_token
            else ""
        )
        body_html = (
            f"<h1>Přeplánování termínu revize</h1>"
            f"<p class='meta'>Spis <strong>{case_id}</strong> · {obj_name}</p>"
            f"<p>Původně navržený termín: <strong>{proposed_term}</strong></p>"
            f"<form method='post' action='{form_url}'>"
            f"{hidden_token_html}"
            f"<label for='requested_term'>Vyberte nový termín:</label>"
            + (
                f"<select id='requested_term' name='requested_term'>{options_html}</select>"
                if options_html
                else "<input id='requested_term' name='requested_term' type='text' placeholder='YYYY-MM-DD' required>"
            )
            + "<button type='submit'>Potvrdit nový termín</button></form>"
        )
        badge_cls = "badge-info"
        badge_txt = "VÝBĚR TERMÍNU"
    elif ok:
        ev = result.get("evidence") or {}
        term = html.escape(str(result.get("confirmed_term") or ""), quote=True)
        ip_str = html.escape(str(ev.get("client_ip") or ""), quote=True)
        ts_prague = html.escape(str(ev.get("prague_human") or ev.get("timestamp_prague") or ""), quote=True)
        ts_utc = html.escape(str(ev.get("timestamp_utc") or ""), quote=True)
        digest = html.escape(str(ev.get("evidence_sha256") or ""), quote=True)
        action_word = "přeplánován" if result.get("action") == "reschedule" else "potvrzen"
        badge_cls = "badge-ok"
        badge_txt = f"HTTP {status_code} · POTVRZENO"
        body_html = (
            f"<h1>Termín revize byl {action_word}</h1>"
            f"<p class='meta'>Spis <strong>{case_id}</strong> · {obj_name}</p>"
            f"<div class='box'>"
            f"<div><strong>Schválený termín:</strong> {term}</div>"
            f"<div><strong>Zapsáno v:</strong> /lhutnik/, kalendář zdrojů a 360° Stream spisu</div>"
            f"<div><strong>IP adresa:</strong> {ip_str}</div>"
            f"<div><strong>Časová stopa (Europe/Prague):</strong> {ts_prague}</div>"
            f"<div><strong>Časová stopa (UTC):</strong> {ts_utc}</div>"
            f"<div><strong>Důkazní otisk SHA-256:</strong> <code>{digest}</code></div>"
            f"</div>"
            f"<p class='note'>Jednorázový odkaz byl spotřebován a při dalším otevření vrátí 410 Gone.</p>"
        )
    else:
        error_code = html.escape(str(result.get("error_code") or "ERROR"), quote=True)
        badge_cls = "badge-err"
        badge_txt = f"HTTP {status_code} · {error_code}"
        body_html = (
            f"<h1>Odkaz nelze použít ({status_code})</h1>"
            f"<p class='meta'>Spis <strong>{case_id}</strong> · Kód: <code>{error_code}</code></p>"
            f"<p>{message}</p>"
            f"<p class='note'>Potřebujete-li nový termín revize, odpovězte na původní e-mail společnosti {html.escape(COMPANY_NAME)}.</p>"
        )

    return f"""<!DOCTYPE html>
<html lang="cs">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(COMPANY_NAME)} · 1-klik potvrzení termínu</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; background: #f8fafc; color: #0f172a; margin: 0; padding: 24px; }}
  .card {{ max-width: 680px; margin: 24px auto; background: #fff; border: 1px solid #cbd5e1; border-radius: 12px; padding: 24px; }}
  .badge {{ display: inline-block; padding: 4px 10px; border-radius: 999px; font-size: 12px; font-weight: 700; margin-bottom: 12px; }}
  .badge-ok {{ background: #dcfce7; color: #166534; }}
  .badge-err {{ background: #fee2e2; color: #991b1b; }}
  .badge-info {{ background: #dbeafe; color: #1e40af; }}
  h1 {{ margin: 0 0 8px 0; font-size: 22px; }}
  .meta {{ color: #475569; margin: 0 0 16px 0; }}
  .box {{ background: #f1f5f9; border-radius: 8px; padding: 14px; line-height: 1.6; font-size: 14px; word-break: break-word; }}
  .note {{ color: #64748b; font-size: 13px; margin-top: 16px; }}
  button {{ margin-top: 12px; background: #0f172a; color: #fff; border: 0; padding: 10px 16px; border-radius: 8px; cursor: pointer; }}
  select, input {{ display: block; width: 100%; padding: 8px; margin-top: 6px; border: 1px solid #94a3b8; border-radius: 6px; }}
</style>
</head>
<body>
  <main class="card">
    <div class="badge {badge_cls}">{badge_txt}</div>
    {body_html}
  </main>
</body>
</html>
"""


def render_quote_page_html(
    quote: Mapping[str, Any],
    *,
    action_url: str = "/nabidky/vyber",
    selection_result: Mapping[str, Any] | None = None,
) -> str:
    """Vyrenderuje responzivní HTML5 stránku 3pásmové nabídky (Základ / Standard / Elektro Správa MRR)."""
    case_id = html.escape(str(quote.get("case_id") or ""), quote=True)
    quote_id = html.escape(str(quote.get("quote_id") or ""), quote=True)
    client_name = html.escape(str(quote.get("client_name") or ""), quote=True)
    object_name = html.escape(str(quote.get("object_name") or ""), quote=True)
    notice = html.escape(str(quote.get("non_binding_notice") or ""), quote=True)
    safe_action_url = html.escape(action_url, quote=True)

    selection_banner = ""
    if selection_result and selection_result.get("ok"):
        dec = selection_result.get("decisions_proposal") or {}
        esg = selection_result.get("esign_bridge_handoff") or {}
        sel_var = selection_result.get("selected_variant") or {}
        selection_banner = (
            "<section class='selected-banner'>"
            f"<strong>Návrh předán do schvalování Decisions ({html.escape(str(dec.get('proposal_id') or ''), quote=True)})</strong>"
            f"<div>Zvolená varianta: {html.escape(str(sel_var.get('label') or ''), quote=True)} · "
            f"Obálka esign-bridge: <code>{html.escape(str(esg.get('envelope_id') or ''), quote=True)}</code> "
            f"(stav <code>{html.escape(str(esg.get('state') or ''), quote=True)}</code>). "
            f"Smlouva nebyla uzavřena automaticky — čeká na schválení jednatelem 1001.</div>"
            "</section>"
        )

    cards_html: list[str] = []
    for variant in quote.get("variants") or []:
        v_code = html.escape(str(variant.get("code") or ""), quote=True)
        v_label = html.escape(str(variant.get("label") or ""), quote=True)
        v_sub = html.escape(str(variant.get("subtitle") or ""), quote=True)
        v_price = html.escape(str(variant.get("price_display") or ""), quote=True)
        v_period = html.escape(str(variant.get("period_label") or ""), quote=True)
        v_sla = html.escape(str(variant.get("sla_response") or ""), quote=True)
        featured_cls = " tier-featured" if variant.get("code") == "ELEKTRO_SPRAVA_MRR" else ""
        items_li = "".join(
            f"<li>{html.escape(str(inc), quote=True)}</li>" for inc in (variant.get("includes") or [])
        )
        annual_line = ""
        if variant.get("annual_display"):
            annual_line = f"<div class='annual'>Ročně: {html.escape(str(variant['annual_display']), quote=True)} bez DPH</div>"
        cards_html.append(
            f"<article class='tier{featured_cls}' data-variant='{v_code}'>"
            f"<h2>{v_label}</h2>"
            f"<p class='sub'>{v_sub}</p>"
            f"<div class='price'>{v_price}</div>"
            f"<div class='period'>{v_period} (DPH {html.escape(str(variant.get('vat_rate_pct') or ''), quote=True)} %)</div>"
            f"{annual_line}"
            f"<div class='sla'>SLA: {v_sla}</div>"
            f"<ul>{items_li}</ul>"
            f"<form method='post' action='{safe_action_url}'>"
            f"<input type='hidden' name='quote_id' value='{quote_id}'>"
            f"<input type='hidden' name='variant_code' value='{v_code}'>"
            f"<label>Kontaktní osoba <input type='text' name='contact_name' value='{client_name}' required></label>"
            f"<label>E-mail <input type='email' name='contact_email' required placeholder='kontakt@firma.cz'></label>"
            f"<label>Telefon <input type='tel' name='contact_phone' placeholder='+420 ...'></label>"
            f"<button type='submit'>Zvolit variantu {v_label}</button>"
            f"</form>"
            f"</article>"
        )

    return f"""<!DOCTYPE html>
<html lang="cs">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(COMPANY_NAME)} · Vícepásmová nabídka {case_id}</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; background: #f8fafc; color: #0f172a; margin: 0; padding: 24px; }}
  .wrap {{ max-width: 1080px; margin: 0 auto; }}
  header {{ margin-bottom: 20px; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 16px; }}
  .tier {{ background: #fff; border: 1px solid #cbd5e1; border-radius: 12px; padding: 20px; display: flex; flex-direction: column; }}
  .tier-featured {{ border: 2px solid #0284c7; background: #f0f9ff; }}
  .price {{ font-size: 26px; font-weight: 800; margin: 10px 0 4px 0; }}
  .period, .annual, .sla, .sub {{ color: #475569; font-size: 13px; margin-bottom: 6px; }}
  ul {{ padding-left: 18px; line-height: 1.5; flex: 1; font-size: 14px; }}
  button {{ width: 100%; background: #0f172a; color: #fff; border: 0; padding: 11px 14px; border-radius: 8px; font-weight: 600; cursor: pointer; }}
  .tier-featured button {{ background: #0284c7; }}
  .notice {{ margin-top: 20px; padding: 14px; background: #fef3c7; border: 1px solid #f59e0b; border-radius: 8px; font-size: 13px; }}
  .selected-banner {{ margin-bottom: 18px; padding: 14px; background: #dcfce7; border: 1px solid #16a34a; border-radius: 8px; font-size: 14px; }}
</style>
</head>
<body>
  <div class="wrap">
    <header>
      <h1>Cenová nabídka · {object_name}</h1>
      <div>Klient: <strong>{client_name}</strong> · Spis: <strong>{case_id}</strong> · Nabídka: <code>{quote_id}</code></div>
    </header>
    {selection_banner}
    <section class="grid">
      {''.join(cards_html)}
    </section>
    <p class="notice">{notice}</p>
  </div>
</body>
</html>
"""


def create_http_handler(
    schedule_service: SignedScheduleLinkService,
    quote_service: MultiTierQuoteService | None = None,
    *,
    quotes_by_id: dict[str, dict[str, Any]] | None = None,
    trust_proxy: bool = False,
) -> type[BaseHTTPRequestHandler]:
    """Vytvoří stdlib HTTP handler pro 1-klik potvrzení termínu (200/410/403) a výběr nabídky."""
    quote_store = quotes_by_id if quotes_by_id is not None else {}

    class JednoklikNabidkyHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_security_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; style-src 'unsafe-inline'; frame-ancestors 'none'",
            )

        def _send_html(self, status_code: int, html_body: str) -> None:
            raw = html_body.encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self._send_security_headers()
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_json(self, status_code: int, payload: Mapping[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self._send_security_headers()
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _client_ip(self) -> str:
            if trust_proxy:
                forwarded = self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
                if forwarded:
                    try:
                        return _normalize_client_ip(forwarded)
                    except ValueError:
                        pass
            return _normalize_client_ip(self.client_address[0])

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            wants_json = "application/json" in self.headers.get("Accept", "") or qs.get("format", [""])[0] == "json"
            token = (qs.get("token") or [""])[0]

            if parsed.path.endswith("/potvrdit"):
                res = schedule_service.handle_click(
                    token,
                    client_ip=self._client_ip(),
                    user_agent=self.headers.get("User-Agent", ""),
                    expected_action="confirm",
                )
                if wants_json:
                    self._send_json(int(res["http_status"]), res)
                else:
                    self._send_html(int(res["http_status"]), render_confirm_page_html(res))
                return

            if parsed.path.endswith("/preplanovat"):
                requested_term = (qs.get("requested_term") or [None])[0]
                if requested_term:
                    res = schedule_service.handle_click(
                        token,
                        client_ip=self._client_ip(),
                        user_agent=self.headers.get("User-Agent", ""),
                        requested_term=requested_term,
                        expected_action="reschedule",
                    )
                else:
                    res = schedule_service.verify_token_preview(token)
                if wants_json:
                    self._send_json(int(res["http_status"]), res)
                else:
                    self._send_html(
                        int(res["http_status"]),
                        render_confirm_page_html(
                            res,
                            reschedule_action_url="/terminy/preplanovat",
                            reschedule_token=token,
                        ),
                    )
                return

            if parsed.path.startswith("/nabidky/") and quote_service is not None:
                quote_id = parsed.path.rsplit("/", 1)[-1]
                quote = quote_store.get(quote_id)
                if quote is None:
                    self._send_json(404, {"ok": False, "http_status": 404, "error_code": "QUOTE_NOT_FOUND"})
                    return
                self._send_html(200, render_quote_page_html(quote))
                return

            self._send_json(404, {"ok": False, "http_status": 404, "error_code": "NOT_FOUND"})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            raw_cl = self.headers.get("Content-Length")
            if raw_cl is not None and raw_cl.strip() != "":
                try:
                    length = int(raw_cl)
                except ValueError:
                    self._send_json(
                        400,
                        {"ok": False, "http_status": 400, "error_code": "INVALID_CONTENT_LENGTH", "message": "Neplatná hlavička Content-Length."},
                    )
                    return
            else:
                length = 0
            if length < 0 or length > 65536:
                self._send_json(
                    400 if length < 0 else 413,
                    {
                        "ok": False,
                        "http_status": 400 if length < 0 else 413,
                        "error_code": "INVALID_CONTENT_LENGTH",
                        "message": "Neplatná nebo příliš velká délka těla požadavku.",
                    },
                )
                return

            raw_body = self.rfile.read(length).decode("utf-8", errors="replace") if length > 0 else ""
            if "application/json" in self.headers.get("Content-Type", "").lower():
                try:
                    form = json.loads(raw_body) if raw_body.strip() else {}
                except (json.JSONDecodeError, ValueError):
                    self._send_json(
                        400,
                        {"ok": False, "http_status": 400, "error_code": "INVALID_JSON", "message": "Neplatný JSON vstup."},
                    )
                    return
                if not isinstance(form, dict):
                    self._send_json(
                        400,
                        {"ok": False, "http_status": 400, "error_code": "INVALID_JSON", "message": "JSON tělo musí být objekt."},
                    )
                    return
            else:
                form = {k: v[0] for k, v in parse_qs(raw_body).items() if v}

            if parsed.path.endswith("/preplanovat"):
                token = str(form.get("token") or (qs.get("token") or [""])[0])
                requested_term = str(form.get("requested_term") or "")
                res = schedule_service.handle_click(
                    token,
                    client_ip=self._client_ip(),
                    user_agent=self.headers.get("User-Agent", ""),
                    requested_term=requested_term,
                    expected_action="reschedule",
                )
                self._send_html(int(res["http_status"]), render_confirm_page_html(res))
                return

            if parsed.path == "/nabidky/vyber" and quote_service is not None:
                quote_id = str(form.get("quote_id") or "")
                variant_code = str(form.get("variant_code") or "")
                quote = quote_store.get(quote_id)
                if quote is None:
                    self._send_json(404, {"ok": False, "http_status": 404, "error_code": "QUOTE_NOT_FOUND"})
                    return
                contact_name = str(form.get("contact_name") or "").strip()
                contact_email = str(form.get("contact_email") or "").strip()
                contact_phone = str(form.get("contact_phone") or "").strip()
                if not contact_name or not contact_email:
                    self._send_json(
                        400,
                        {
                            "ok": False,
                            "http_status": 400,
                            "error_code": "MISSING_CONTACT",
                            "message": "Chybí povinné kontaktní údaje (contact_name, contact_email).",
                        },
                    )
                    return
                try:
                    selection = quote_service.select_variant(
                        quote,
                        variant_code,
                        client_contact={
                            "name": contact_name,
                            "email": contact_email,
                            "phone": contact_phone,
                        },
                        client_ip=self._client_ip(),
                        user_agent=self.headers.get("User-Agent", ""),
                    )
                except ValueError as exc:
                    self._send_json(
                        400,
                        {
                            "ok": False,
                            "http_status": 400,
                            "error_code": "INVALID_SELECTION",
                            "message": str(exc),
                        },
                    )
                    return
                self._send_json(200, selection)
                return

            self._send_json(404, {"ok": False, "http_status": 404, "error_code": "NOT_FOUND"})

    return JednoklikNabidkyHandler


def run_demo_dod() -> dict[str, Any]:
    """Spustí deterministickou DoD demonstraci všech požadavků kroku M-16."""
    current_time = [datetime(2026, 12, 10, 9, 15, 0, tzinfo=timezone.utc)]
    ephemeral_secret = secrets.token_bytes(32)
    schedule_svc = SignedScheduleLinkService(
        secret_key=ephemeral_secret,
        now_fn=lambda: current_time[0],
    )

    # 1. Generování 1-klik potvrzovacího odkazu a validní klik s IP/časem
    confirm_link = schedule_svc.create_link(
        case_id="POL-2026-00316",
        object_id="OBJ-SVJ-18",
        object_name="SVJ Lipová 18, Praha 4",
        proposed_term="2026-12-18T09:00:00+01:00",
        action="confirm",
        recipient_email="predseda@svj-lipova.example",
        ttl_seconds=3600,
    )
    confirm_ok = schedule_svc.handle_click(
        confirm_link["token"],
        client_ip="198.51.100.42",
        user_agent="Mozilla/5.0 (Polarita-DoD-Test)",
    )

    # 2. Opakovaný klik na spotřebovaný token -> 410 Gone (TOKEN_USED)
    replay_410 = schedule_svc.handle_click(
        confirm_link["token"],
        client_ip="198.51.100.42",
        user_agent="Mozilla/5.0 (Polarita-DoD-Test)",
    )

    # 3. Expirovaný odkaz -> 410 Gone (TOKEN_EXPIRED)
    exp_link = schedule_svc.create_link(
        case_id="POL-2026-00317",
        object_id="OBJ-SVJ-19",
        object_name="Bytové družstvo Jasná 4",
        proposed_term="2026-12-19T10:00:00+01:00",
        action="confirm",
        ttl_seconds=60,
    )
    current_time[0] = current_time[0] + timedelta(seconds=120)
    expired_410 = schedule_svc.handle_click(
        exp_link["token"],
        client_ip="198.51.100.43",
        user_agent="Mozilla/5.0 (Polarita-DoD-Test)",
    )

    # 4. Zfalšovaný podpis -> 403 Forbidden (INVALID_SIGNATURE)
    parts = confirm_link["token"].split(".")
    tampered_sig = ("A" if parts[1][0] != "A" else "B") + parts[1][1:]
    tampered_403 = schedule_svc.handle_click(
        f"{parts[0]}.{tampered_sig}",
        client_ip="198.51.100.99",
        user_agent="curl/8.0",
    )

    # 5. Přeplánování termínu -> 200 OK
    resched_link = schedule_svc.create_link(
        case_id="POL-2026-00318",
        object_id="OBJ-SVJ-20",
        object_name="SVJ Borová 9",
        proposed_term="2026-12-20T08:00:00+01:00",
        action="reschedule",
        offered_slots=["2026-12-22T10:30:00+01:00", "2026-12-23T13:00:00+01:00"],
        ttl_seconds=3600,
    )
    resched_ok = schedule_svc.handle_click(
        resched_link["token"],
        client_ip="203.0.113.15",
        user_agent="Mozilla/5.0 (Polarita-DoD-Test)",
        requested_term="2026-12-22T10:30:00+01:00",
    )

    # 6. Vícepásmová webová nabídka nad S3 + výběr Elektro Správa MRR -> Decisions + esign-bridge
    quote_svc = MultiTierQuoteService(
        offer_date=date(2026, 12, 10),
        now_fn=lambda: current_time[0],
    )
    quote = quote_svc.build_quote(
        case_id="POL-2026-00316",
        client_name="SVJ Lipová 18",
        object_name="SVJ Lipová 18, Praha 4",
        objects=2,
        extra_entrances=3,
        reduced_residential_vat=True,
        mrr_tariff_code="MAXI_AREAL_B2B",
    )
    selection = quote_svc.select_variant(
        quote,
        "ELEKTRO_SPRAVA_MRR",
        client_contact={
            "name": "Ing. Jan Novák",
            "email": "predseda@svj-lipova.example",
            "phone": "+420 777 123 456",
        },
        submit_to_decisions=False,
        client_ip="198.51.100.42",
        user_agent="Mozilla/5.0 (Polarita-DoD-Test)",
    )

    confirm_html = render_confirm_page_html(confirm_ok)
    quote_html = render_quote_page_html(quote, selection_result=selection)

    dod_checks = {
        "one_click_confirm_200": confirm_ok["http_status"] == 200 and confirm_ok["token_consumed"] is True,
        "ip_and_timestamps_recorded": (
            confirm_ok["evidence"]["client_ip"] == "198.51.100.42"
            and bool(confirm_ok["evidence"]["timestamp_utc"])
            and bool(confirm_ok["evidence"]["timestamp_prague"])
            and len(confirm_ok["evidence"]["evidence_sha256"]) == 64
        ),
        "lhutnik_calendar_stream_updated": (
            schedule_svc.get_lhutnik_record("POL-2026-00316")["status"] == "CONFIRMED"
            and schedule_svc.get_calendar_entry("POL-2026-00316")["calendar_status"] == "BOOKED"
            and len(schedule_svc.get_stream_events("POL-2026-00316")) == 1
        ),
        "replay_returns_410_gone": replay_410["http_status"] == 410 and replay_410["error_code"] == "TOKEN_USED",
        "expired_returns_410_gone": expired_410["http_status"] == 410 and expired_410["error_code"] == "TOKEN_EXPIRED",
        "tampered_sig_returns_403": tampered_403["http_status"] == 403 and tampered_403["error_code"] == "INVALID_SIGNATURE",
        "reschedule_works": resched_ok["http_status"] == 200 and resched_ok["status"] == "RESCHEDULED",
        "quote_has_3_variants": [v["code"] for v in quote["variants"]] == ["ZAKLAD", "STANDARD", "ELEKTRO_SPRAVA_MRR"],
        "decisions_proposal_created": (
            selection["decisions_proposal"]["mutation_confirm"] is True
            and selection["decisions_proposal"]["status"] == "pending"
            and selection["direct_db_mutation"] is False
            and selection["contract_concluded"] is False
        ),
        "esign_bridge_draft_ready": (
            selection["esign_bridge_handoff"]["connector"] == "esign-bridge"
            and selection["esign_bridge_handoff"]["state"] == "DRAFT"
            and selection["esign_bridge_handoff"]["provider_link_created"] is False
        ),
        "html_rendered": "<html" in confirm_html and "<html" in quote_html,
    }

    return {
        "step": "M-16",
        "release": RELEASE_TAG,
        "dod_passed": all(dod_checks.values()),
        "dod_checks": dod_checks,
        "confirm_result": confirm_ok,
        "replay_result": replay_410,
        "expired_result": expired_410,
        "tampered_result": tampered_403,
        "reschedule_result": resched_ok,
        "quote": {
            "quote_id": quote["quote_id"],
            "case_id": quote["case_id"],
            "pricing_version": quote["pricing_version"],
            "pricing_status": quote["pricing_status"],
            "variants": [
                {
                    "code": v["code"],
                    "label": v["label"],
                    "price_display": v["price_display"],
                    "s3_tariff_code": v.get("s3_tariff_code"),
                }
                for v in quote["variants"]
            ],
        },
        "selection_result": {
            "decisions_proposal": selection["decisions_proposal"],
            "esign_bridge_handoff": selection["esign_bridge_handoff"],
            "direct_db_mutation": selection["direct_db_mutation"],
            "contract_concluded": selection["contract_concluded"],
        },
    }


def build_parser() -> argparse.ArgumentParser:
    """Sestaví CLI parser kroku M-16."""
    parser = argparse.ArgumentParser(
        description="M-16 · 1-klik potvrzení termínu revize bez loginu a vícepásmové webové nabídky."
    )
    parser.add_argument(
        "--demo-dod",
        action="store_true",
        help="Spustí kompletní DoD ověření (1-klik potvrzení, 410 Gone, 403, nabídka MRR -> Decisions + esign-bridge).",
    )
    parser.add_argument("--json", action="store_true", help="Vypíše výstup ve formátu JSON.")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Hlavní vstupní bod CLI pro M-16."""
    args = build_parser().parse_args(argv)
    if not args.demo_dod:
        raise ValueError("Zadejte --demo-dod (volitelně s --json).")

    result = run_demo_dod()
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(
            f"M-16 DoD ({result['release']}): dod_passed={result['dod_passed']} | "
            f"confirm={result['confirm_result']['http_status']} | "
            f"replay={result['replay_result']['http_status']} | "
            f"expired={result['expired_result']['http_status']} | "
            f"tampered={result['tampered_result']['http_status']} | "
            f"decisions={result['selection_result']['decisions_proposal']['proposal_id']}"
        )
    return 0 if result["dod_passed"] else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
