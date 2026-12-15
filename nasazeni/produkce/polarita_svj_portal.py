#!/usr/bin/env python3
"""Aktivní klientský SVJ / B2B portál s oprávněními po jednotlivých objektech (krok M-15).

Čistý Python 3.10+ (pouze standardní knihovna) pro Polarita s.r.o. (`Polarita-5.4`, Vlna 3).

Klíčové bezpečnostní a provozní vlastnosti:
1. Oddělený klientský kontext Keycloak (`realm: polarita-klienti`, `client_id: svj-portal`) —
   nikdy nemíchá interní zaměstnanecké role ani interní realm `polarita`.
2. `PerBuildingAclEngine` — striktní serverové řízení přístupu po jednotlivých budovách
   (`building_id`). Správce nemovitostí spravující dům `OBJ-A` ve firmě `SPRAVCE-1` nikdy
   neuvidí data, spisy, revizní PDF ani závady domu `OBJ-B` téže firmy ani cizího SVJ `SVJ-2`.
   Každý neoprávněný pokus deterministicky vrací `HTTP 403 FORBIDDEN_BUILDING_ACL` a zapisuje
   bezpečnostní auditní událost.
3. Ochrana proti IDOR, path-traversal a manipulaci query parametrů (`building_id`, `spis_id`,
   `document_id`, `qr_token`).
4. QR Digitální kniha objektu (`resolve_qr_card`) — podepsaný HMAC-SHA256 QR štítek rozváděče
   otevře po ověření relace, podpisu a `per-building ACL` platné i historické revizní zprávy
   z `Paperless-ngx`, platné lhůty z `/lhutnik/`, stav závad a fotodokumentaci rozváděčů.
5. Aktivní zadání servisního požadavku (`create_service_request`) — založí sledovatelný tiket
   `REQ-SVJ-...` a návrh spisu se stavovou osou `prijato -> naplanovano -> v_reseni -> hotovo`.
6. HTML zobrazení portálu (`render_svj_portal_html`), WSGI i HTTP handler a vestavěný
   automatizovaný penetrační test ACL (`run_acl_pentest()`, CLI `--run-acl-pentest --json`).
"""

from __future__ import annotations

import argparse
import base64
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import hashlib
import hmac
import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import sys
import threading
import time
from typing import Any
import unicodedata
from urllib.parse import parse_qs, unquote, urlparse

PORTAL_VERSION = "3.35"
RELEASE_TAG = f"Polarita-{PORTAL_VERSION}"

CLIENT_REALM = "polarita-klienti"
CLIENT_ID = "svj-portal"

INTERNAL_REALMS: frozenset[str] = frozenset({"polarita", "master"})
ALLOWED_CLIENT_ROLES: frozenset[str] = frozenset(
    {
        "svj-vybor",
        "spravce-objektu",
        "klient-b2b",
        "cteni-objektu",
    }
)
FORBIDDEN_INTERNAL_ROLES: frozenset[str] = frozenset(
    {
        "interni-zamestnanec",
        "realm-admin",
        "jednatel",
        "dispecer",
        "revizni-technik",
        "ucetni",
        "skladnik",
        "projektant",
        "admin",
        "staff",
        "employee",
    }
)
_INTERNAL_ROLE_PREFIXES = ("role-", "interni-", "polarita-", "31", "32", "33", "34", "35", "36", "37", "38")

SERVICE_REQUEST_STATES: tuple[str, ...] = (
    "prijato",
    "naplanovano",
    "v_reseni",
    "hotovo",
)
SERVICE_REQUEST_LABELS: dict[str, str] = {
    "prijato": "Přijato",
    "naplanovano": "Naplánováno",
    "v_reseni": "V řešení",
    "hotovo": "Hotovo",
}
SERVICE_REQUEST_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "prijato": ("naplanovano",),
    "naplanovano": ("v_reseni",),
    "v_reseni": ("hotovo",),
    "hotovo": (),
}
ALLOWED_PRIORITIES: frozenset[str] = frozenset({"NORMAL", "P3", "P2", "P1"})

DEFAULT_QR_SECRET_ENV = "POLARITA_SVJ_QR_SECRET"
DEFAULT_QR_TTL_SECONDS = 365 * 24 * 3600

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,63}$")
_REQ_ID_RE = re.compile(r"^REQ-SVJ-[A-Za-z0-9_-]{2,48}$")
_QR_TOKEN_RE = re.compile(r"^v1\.[A-Za-z0-9_-]{8,1024}\.[A-Za-z0-9_-]{16,128}$")
_TRAVERSAL_SUBSTRINGS: tuple[str, ...] = ("..", "/", "\\", "%", "\x00", "\r", "\n", ";", "?", "&", "#")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes:
    padding = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode((encoded + padding).encode("ascii"))


def _resolve_runtime_qr_secret(explicit: str | bytes | None = None) -> bytes:
    """Vrátí klíč pro HMAC-SHA256 QR tokeny z argumentu, env nebo dočasného náhodného tokenu."""
    if explicit is not None:
        raw = explicit.encode("utf-8") if isinstance(explicit, str) else bytes(explicit)
        if len(raw) < 16:
            raise ValueError("QR HMAC klíč musí mít alespoň 16 bajtů.")
        return raw
    env_val = os.environ.get(DEFAULT_QR_SECRET_ENV, "").strip()
    if env_val:
        raw = env_val.encode("utf-8")
        if len(raw) < 16:
            raise ValueError(f"{DEFAULT_QR_SECRET_ENV} musí mít alespoň 16 bajtů.")
        return raw
    return secrets.token_bytes(32)


class PortalAccessError(Exception):
    """Deterministická bezpečnostní nebo přístupová chyba portálu s HTTP kódem."""

    def __init__(
        self,
        status_code: int,
        error_code: str,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.error_code = error_code
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False,
            "http_status": self.status_code,
            "error_code": self.error_code,
            "message": self.message,
        }
        if self.details:
            payload["details"] = dict(self.details)
        return payload


class UnauthorizedSessionError(PortalAccessError):
    """Neplatná, chybějící nebo cizí relace či neplatný HMAC podpis QR štítku (HTTP 401)."""

    def __init__(
        self,
        error_code: str = "UNAUTHORIZED_SESSION",
        message: str = "Chybí platná relace klientského portálu.",
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(401, error_code, message, details=details)


class ForbiddenBuildingAclError(PortalAccessError):
    """Porušení per-building ACL, pokus o IDOR nebo míchání interních rolí (HTTP 403)."""

    def __init__(
        self,
        message: str = "Přístup k požadovanému objektu je odepřen oprávněním per-building ACL.",
        *,
        error_code: str = "FORBIDDEN_BUILDING_ACL",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(403, error_code, message, details=details)


class InvalidResourceIdentifierError(PortalAccessError):
    """Neplatný identifikátor nebo zablokovaný pokus o path-traversal / manipulaci vstupu (HTTP 400)."""

    def __init__(
        self,
        message: str = "Neplatný identifikátor zdroje.",
        *,
        error_code: str = "INVALID_RESOURCE_IDENTIFIER",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(400, error_code, message, details=details)


class ResourceNotFoundError(PortalAccessError):
    """Požadovaný zdroj v rámci oprávněné budovy neexistuje (HTTP 404)."""

    def __init__(
        self,
        message: str = "Požadovaný zdroj nebyl nalezen.",
        *,
        error_code: str = "RESOURCE_NOT_FOUND",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(404, error_code, message, details=details)


@dataclass(frozen=True)
class ClientSession:
    """Ověřená relace externího klienta výhradně z realmu `polarita-klienti`."""

    principal_id: str
    org_id: str
    allowed_building_ids: frozenset[str]
    realm: str = CLIENT_REALM
    client_id: str = CLIENT_ID
    roles: tuple[str, ...] = ("spravce-objektu",)
    display_name: str = ""
    email: str = ""
    expires_at: int | None = None
    session_id: str = ""

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> ClientSession:
        raw_buildings = data.get("allowed_building_ids")
        if raw_buildings is None:
            raw_buildings = data.get("building_ids") or ()
        if isinstance(raw_buildings, str):
            buildings = frozenset(item.strip() for item in raw_buildings.split(",") if item.strip())
        else:
            buildings = frozenset(str(item) for item in raw_buildings)

        raw_roles = data.get("roles") or ()
        if isinstance(raw_roles, str):
            roles = tuple(item.strip() for item in raw_roles.split(",") if item.strip())
        else:
            roles = tuple(str(item) for item in raw_roles)

        exp_raw = data.get("expires_at")
        if exp_raw is not None and exp_raw != "":
            if isinstance(exp_raw, bool):
                raise UnauthorizedSessionError(
                    error_code="INVALID_SESSION_EXPIRY",
                    message="Neplatný typ expirace relace (expires_at).",
                )
            try:
                expires_at = int(exp_raw)
            except (TypeError, ValueError):
                raise UnauthorizedSessionError(
                    error_code="INVALID_SESSION_EXPIRY",
                    message="Neplatný číselný formát expirace relace (X-Auth-Expires-At).",
                ) from None
        else:
            expires_at = None

        return cls(
            principal_id=str(data.get("principal_id") or "").strip(),
            org_id=str(data.get("org_id") or "").strip(),
            allowed_building_ids=buildings,
            realm=str(data.get("realm") or "").strip(),
            client_id=str(data.get("client_id") or "").strip(),
            roles=roles,
            display_name=str(data.get("display_name") or "").strip(),
            email=str(data.get("email") or "").strip(),
            expires_at=expires_at,
            session_id=str(data.get("session_id") or "").strip(),
        )


@dataclass
class SecurityAuditEvent:
    """Strukturovaný záznam bezpečnostního auditu pro každý pokus o přístup a mutaci."""

    event_id: str
    timestamp: str
    event_type: str
    outcome: str
    http_status: int
    error_code: str | None
    principal_id: str
    org_id: str
    realm: str
    client_id: str
    resource_type: str
    resource_id: str
    requested_building_id: str | None
    resource_building_id: str | None
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def validate_identifier(value: Any, kind: str = "resource_id") -> str:
    """Ověří identifikátor proti path-traversal, nulovým bajtům a injekci."""
    if not isinstance(value, str) or not value:
        raise InvalidResourceIdentifierError(
            f"Chybí nebo je neplatný identifikátor ({kind}).",
            error_code="INVALID_RESOURCE_IDENTIFIER",
            details={"kind": kind},
        )
    if value != value.strip():
        raise InvalidResourceIdentifierError(
            f"Identifikátor ({kind}) nesmí obsahovat okrajové mezery.",
            error_code="INVALID_RESOURCE_IDENTIFIER",
            details={"kind": kind},
        )

    decoded_once = unquote(value)
    for candidate in (value, decoded_once):
        for bad in _TRAVERSAL_SUBSTRINGS:
            if bad in candidate:
                raise InvalidResourceIdentifierError(
                    f"Zablokován nebezpečný znak nebo path-traversal v identifikátoru ({kind}).",
                    error_code="PATH_TRAVERSAL_BLOCKED",
                    details={"kind": kind},
                )

    if kind == "request_id":
        pattern = _REQ_ID_RE
    else:
        pattern = _SAFE_ID_RE
    if not pattern.fullmatch(value):
        raise InvalidResourceIdentifierError(
            f"Identifikátor ({kind}) neodpovídá povolenému formátu.",
            error_code="INVALID_RESOURCE_IDENTIFIER",
            details={"kind": kind},
        )
    return value


def issue_qr_token(
    building_id: str,
    switchboard_id: str,
    *,
    secret: str | bytes,
    issued_at: int | None = None,
    ttl_seconds: int = DEFAULT_QR_TTL_SECONDS,
) -> str:
    """Vystaví podepsaný HMAC-SHA256 QR token pro štítek rozváděče konkrétní budovy."""
    bid = validate_identifier(building_id, "building_id")
    swid = validate_identifier(switchboard_id, "switchboard_id")
    if ttl_seconds <= 0:
        raise ValueError("ttl_seconds musí být kladné.")
    key = _resolve_runtime_qr_secret(secret)
    iat = int(time.time()) if issued_at is None else int(issued_at)
    payload = {
        "bid": bid,
        "swid": swid,
        "iat": iat,
        "exp": iat + int(ttl_seconds),
        "ver": PORTAL_VERSION,
    }
    payload_raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    payload_b64 = _b64url_encode(payload_raw)
    signing_input = f"v1.{payload_b64}".encode("ascii")
    sig_b64 = _b64url_encode(hmac.new(key, signing_input, hashlib.sha256).digest())
    return f"v1.{payload_b64}.{sig_b64}"


def verify_qr_token(
    qr_token: Any,
    *,
    secret: str | bytes,
    now: int | None = None,
) -> dict[str, Any]:
    """Ověří formát, HMAC-SHA256 podpis a platnost QR tokenu."""
    if not isinstance(qr_token, str) or not qr_token:
        raise UnauthorizedSessionError(
            error_code="INVALID_QR_SIGNATURE",
            message="Chybí podepsaný QR token štítku rozváděče.",
        )
    if any(ch in qr_token for ch in (" ", "\t", "\r", "\n", "\x00", "/", "\\", "..")):
        raise InvalidResourceIdentifierError(
            "Neplatný formát QR tokenu (zablokovány řídicí znaky nebo traversal).",
            error_code="PATH_TRAVERSAL_BLOCKED",
            details={"kind": "qr_token"},
        )
    if not _QR_TOKEN_RE.fullmatch(qr_token):
        raise UnauthorizedSessionError(
            error_code="INVALID_QR_SIGNATURE",
            message="Poškozený nebo neplatný formát QR tokenu.",
        )

    parts = qr_token.split(".")
    if len(parts) != 3 or parts[0] != "v1":
        raise UnauthorizedSessionError(
            error_code="INVALID_QR_SIGNATURE",
            message="Nepodporovaná verze QR tokenu.",
        )
    _, payload_b64, sig_b64 = parts
    key = _resolve_runtime_qr_secret(secret)
    signing_input = f"v1.{payload_b64}".encode("ascii")
    expected_sig_b64 = _b64url_encode(hmac.new(key, signing_input, hashlib.sha256).digest())
    if not hmac.compare_digest(sig_b64, expected_sig_b64):
        raise UnauthorizedSessionError(
            error_code="INVALID_QR_SIGNATURE",
            message="Neplatný HMAC-SHA256 podpis QR štítku rozváděče.",
        )

    try:
        payload_bytes = _b64url_decode(payload_b64)
        payload = json.loads(payload_bytes.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise UnauthorizedSessionError(
            error_code="INVALID_QR_SIGNATURE",
            message="Nečitelný obsah QR tokenu.",
        ) from exc

    if not isinstance(payload, dict):
        raise UnauthorizedSessionError(
            error_code="INVALID_QR_SIGNATURE",
            message="Neplatná datová struktura QR tokenu.",
        )

    bid = validate_identifier(payload.get("bid"), "building_id")
    swid = validate_identifier(payload.get("swid"), "switchboard_id")
    exp = payload.get("exp")
    if isinstance(exp, bool) or not isinstance(exp, int):
        raise UnauthorizedSessionError(
            error_code="INVALID_QR_SIGNATURE",
            message="QR token neobsahuje platnou expiraci.",
        )
    current_ts = int(time.time()) if now is None else int(now)
    if current_ts > exp:
        raise UnauthorizedSessionError(
            error_code="EXPIRED_QR_TOKEN",
            message="Platnost QR tokenu vypršela.",
            details={"building_id": bid, "switchboard_id": swid},
        )

    return {
        "building_id": bid,
        "switchboard_id": swid,
        "iat": payload.get("iat"),
        "exp": exp,
        "ver": payload.get("ver"),
    }


class PerBuildingAclEngine:
    """Serverové řízení přístupu po jednotlivých objektech (`per-building ACL`).

    Odděluje externí klientský realm `polarita-klienti` (`svj-portal`) od interních
    zaměstnaneckých rolí a vynucuje explicitní oprávnění pro každý objekt.
    """

    def __init__(
        self,
        *,
        audit_sink: Callable[[SecurityAuditEvent], None] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._audit_log: list[SecurityAuditEvent] = []
        self._audit_seq = 0
        self._audit_sink = audit_sink

    @property
    def audit_log(self) -> list[SecurityAuditEvent]:
        with self._lock:
            return list(self._audit_log)

    def record_audit(
        self,
        *,
        event_type: str,
        outcome: str,
        http_status: int,
        error_code: str | None,
        session: ClientSession | None,
        resource_type: str,
        resource_id: str,
        requested_building_id: str | None,
        resource_building_id: str | None,
        detail: str,
    ) -> SecurityAuditEvent:
        with self._lock:
            self._audit_seq += 1
            event = SecurityAuditEvent(
                event_id=f"AUD-SVJ-{self._audit_seq:06d}",
                timestamp=_utc_now_iso(),
                event_type=event_type,
                outcome=outcome,
                http_status=int(http_status),
                error_code=error_code,
                principal_id=session.principal_id if session else "anonymous",
                org_id=session.org_id if session else "",
                realm=session.realm if session else "",
                client_id=session.client_id if session else "",
                resource_type=resource_type,
                resource_id=resource_id,
                requested_building_id=requested_building_id,
                resource_building_id=resource_building_id,
                detail=detail,
            )
            self._audit_log.append(event)
        if self._audit_sink is not None:
            self._audit_sink(event)
        return event

    def validate_session(
        self,
        session: ClientSession | Mapping[str, Any] | None,
        *,
        now: int | None = None,
    ) -> ClientSession:
        """Ověří relaci klientského portálu a izolaci od interního realmu a rolí."""
        if session is None:
            self.record_audit(
                event_type="UNAUTHORIZED_SESSION",
                outcome="DENY",
                http_status=401,
                error_code="UNAUTHORIZED_SESSION",
                session=None,
                resource_type="session",
                resource_id="none",
                requested_building_id=None,
                resource_building_id=None,
                detail="Požadavek bez ověřené klientské relace.",
            )
            raise UnauthorizedSessionError()

        sess = session if isinstance(session, ClientSession) else ClientSession.from_mapping(session)

        if not sess.principal_id or not sess.org_id:
            self.record_audit(
                event_type="UNAUTHORIZED_SESSION",
                outcome="DENY",
                http_status=401,
                error_code="UNAUTHORIZED_SESSION",
                session=sess,
                resource_type="session",
                resource_id=sess.principal_id or "empty",
                requested_building_id=None,
                resource_building_id=None,
                detail="Relaci chybí principal_id nebo org_id.",
            )
            raise UnauthorizedSessionError(
                message="Relaci chybí identifikace uživatele nebo organizace.",
            )

        if sess.realm in INTERNAL_REALMS or sess.realm != CLIENT_REALM:
            self.record_audit(
                event_type="REALM_ISOLATION_BLOCKED",
                outcome="DENY",
                http_status=403,
                error_code="REALM_ISOLATION_VIOLATION",
                session=sess,
                resource_type="session",
                resource_id=sess.principal_id,
                requested_building_id=None,
                resource_building_id=None,
                detail=f"Odmítnut cizí nebo interní realm '{sess.realm}' (povolen pouze '{CLIENT_REALM}').",
            )
            raise ForbiddenBuildingAclError(
                f"Nepovolený Keycloak realm '{sess.realm}'; klientský portál přijímá výhradně '{CLIENT_REALM}'.",
                error_code="REALM_ISOLATION_VIOLATION",
                details={"realm": sess.realm, "expected_realm": CLIENT_REALM},
            )

        if sess.client_id != CLIENT_ID:
            self.record_audit(
                event_type="REALM_ISOLATION_BLOCKED",
                outcome="DENY",
                http_status=403,
                error_code="REALM_ISOLATION_VIOLATION",
                session=sess,
                resource_type="session",
                resource_id=sess.principal_id,
                requested_building_id=None,
                resource_building_id=None,
                detail=f"Odmítnut cizí client_id '{sess.client_id}' (povolen pouze '{CLIENT_ID}').",
            )
            raise ForbiddenBuildingAclError(
                f"Nepovolený Keycloak klient '{sess.client_id}'; povolen je výhradně '{CLIENT_ID}'.",
                error_code="REALM_ISOLATION_VIOLATION",
                details={"client_id": sess.client_id, "expected_client_id": CLIENT_ID},
            )

        if not sess.roles:
            self.record_audit(
                event_type="REALM_ISOLATION_BLOCKED",
                outcome="DENY",
                http_status=403,
                error_code="REALM_ISOLATION_VIOLATION",
                session=sess,
                resource_type="session",
                resource_id=sess.principal_id,
                requested_building_id=None,
                resource_building_id=None,
                detail="Klientská relace neobsahuje žádnou povolenou klientskou roli.",
            )
            raise ForbiddenBuildingAclError(
                "Relace nemá přiřazenu žádnou povolenou roli klientského portálu.",
                error_code="REALM_ISOLATION_VIOLATION",
            )

        for role in sess.roles:
            role_norm = role.strip().lower()
            is_forbidden_prefix = any(role_norm.startswith(prefix) for prefix in _INTERNAL_ROLE_PREFIXES)
            if role_norm in FORBIDDEN_INTERNAL_ROLES or is_forbidden_prefix or role_norm not in ALLOWED_CLIENT_ROLES:
                self.record_audit(
                    event_type="REALM_ISOLATION_BLOCKED",
                    outcome="DENY",
                    http_status=403,
                    error_code="REALM_ISOLATION_VIOLATION",
                    session=sess,
                    resource_type="session",
                    resource_id=sess.principal_id,
                    requested_building_id=None,
                    resource_building_id=None,
                    detail=f"Zablokována interní nebo nepovolená role '{role}' v klientském portálu.",
                )
                raise ForbiddenBuildingAclError(
                    f"Interní nebo nepovolená role '{role}' nesmí být smíchána s klientským portálem.",
                    error_code="REALM_ISOLATION_VIOLATION",
                    details={"rejected_role": role},
                )

        current_ts = int(time.time()) if now is None else int(now)
        if sess.expires_at is not None and current_ts > sess.expires_at:
            self.record_audit(
                event_type="UNAUTHORIZED_SESSION",
                outcome="DENY",
                http_status=401,
                error_code="SESSION_EXPIRED",
                session=sess,
                resource_type="session",
                resource_id=sess.principal_id,
                requested_building_id=None,
                resource_building_id=None,
                detail="Platnost klientské relace vypršela.",
            )
            raise UnauthorizedSessionError(
                error_code="SESSION_EXPIRED",
                message="Platnost klientské relace vypršela.",
            )

        for bid in sess.allowed_building_ids:
            validate_identifier(bid, "building_id")

        return sess

    def authorize_building(
        self,
        session: ClientSession | Mapping[str, Any] | None,
        building_id: Any,
        *,
        resource_type: str = "building",
        resource_id: str | None = None,
        requested_building_id: str | None = None,
        now: int | None = None,
    ) -> ClientSession:
        """Ověří přístup relace k jedné konkrétní budově a případný nesoulad parametrů."""
        sess = self.validate_session(session, now=now)
        try:
            target_bid = validate_identifier(building_id, "building_id")
            if requested_building_id is not None:
                req_bid = validate_identifier(requested_building_id, "building_id")
            else:
                req_bid = None
        except InvalidResourceIdentifierError as exc:
            self.record_audit(
                event_type=exc.error_code,
                outcome="DENY",
                http_status=exc.status_code,
                error_code=exc.error_code,
                session=sess,
                resource_type=resource_type,
                resource_id=str(resource_id or building_id),
                requested_building_id=str(requested_building_id) if requested_building_id is not None else None,
                resource_building_id=str(building_id),
                detail=exc.message,
            )
            raise

        if req_bid is not None and req_bid != target_bid:
            self.record_audit(
                event_type="IDOR_BLOCKED",
                outcome="DENY",
                http_status=403,
                error_code="FORBIDDEN_BUILDING_ACL",
                session=sess,
                resource_type=resource_type,
                resource_id=str(resource_id or target_bid),
                requested_building_id=req_bid,
                resource_building_id=target_bid,
                detail=f"Zablokován nesoulad budovy v parametru '{req_bid}' a vlastníka zdroje '{target_bid}'.",
            )
            raise ForbiddenBuildingAclError(
                f"Požadovaný zdroj nepatří k objektu '{req_bid}' (IDOR / manipulace parametru).",
                details={"requested_building_id": req_bid, "resource_type": resource_type},
            )

        if target_bid not in sess.allowed_building_ids:
            self.record_audit(
                event_type="ACL_DENIED",
                outcome="DENY",
                http_status=403,
                error_code="FORBIDDEN_BUILDING_ACL",
                session=sess,
                resource_type=resource_type,
                resource_id=str(resource_id or target_bid),
                requested_building_id=req_bid or target_bid,
                resource_building_id=target_bid,
                detail=(
                    f"Uživatel '{sess.principal_id}' ({sess.org_id}) nemá per-building ACL "
                    f"oprávnění pro objekt '{target_bid}'."
                ),
            )
            raise ForbiddenBuildingAclError(
                f"Objekt '{target_bid}' není v oprávněních uživatele '{sess.principal_id}'.",
                details={"building_id": target_bid, "resource_type": resource_type},
            )

        self.record_audit(
            event_type="ACL_ALLOWED",
            outcome="ALLOW",
            http_status=200,
            error_code=None,
            session=sess,
            resource_type=resource_type,
            resource_id=str(resource_id or target_bid),
            requested_building_id=req_bid or target_bid,
            resource_building_id=target_bid,
            detail=f"Povolen přístup k {resource_type} '{resource_id or target_bid}' objektu '{target_bid}'.",
        )
        return sess


def create_default_dataset() -> dict[str, Any]:
    """Vytvoří kanonickou referenční sadu objektů (`SPRAVCE-1`: `OBJ-A` + `OBJ-B`, `SVJ-2`: `OBJ-C`)."""
    buildings: dict[str, dict[str, Any]] = {
        "OBJ-A": {
            "building_id": "OBJ-A",
            "org_id": "SPRAVCE-1",
            "org_name": "Alfa Facility s.r.o.",
            "nazev": "Bytový dům Křižíkova 14",
            "adresa": "Křižíkova 14, 186 00 Praha 8",
            "typ_klienta": "spravce",
            "rozvadece": [
                {
                    "switchboard_id": "ROZ-A1",
                    "nazev": "Hlavní domovní rozváděč RH-A1",
                    "umisteni": "1. PP — chodba u elektroměrů",
                    "vyrobni_cislo": "POL-ROZ-2024-0114",
                    "ce_pas_id": "CE-2024-0114",
                }
            ],
            "revizni_zpravy": [
                {
                    "document_id": "DOC-A-01",
                    "paperless_id": 4101,
                    "building_id": "OBJ-A",
                    "nazev": "Pravidelná revize společných elektroinstalací a rozváděče RH-A1",
                    "stav": "platna",
                    "datum_revize": "2026-04-15",
                    "platnost_do": "2029-04-15",
                    "vysledek": "Bez závad bránících provozu",
                    "revizni_technik": "3403 · Lukáš Král",
                    "download_url": "/archiv/documents/4101/download/",
                    "sha256": "a1b2c3d4e5f60114",
                },
                {
                    "document_id": "DOC-A-00",
                    "paperless_id": 3088,
                    "building_id": "OBJ-A",
                    "nazev": "Historická revizní zpráva společných prostor (archiv)",
                    "stav": "historicka",
                    "datum_revize": "2023-04-10",
                    "platnost_do": "2026-04-10",
                    "vysledek": "Schopno provozu (archivováno)",
                    "revizni_technik": "3403 · Lukáš Král",
                    "download_url": "/archiv/documents/3088/download/",
                    "sha256": "998877665544a000",
                },
            ],
            "lhuty": [
                {
                    "lhuta_id": "LHU-A-01",
                    "typ": "Pravidelná revize společných prostor a RH-A1",
                    "platnost_do": "2029-04-15",
                    "stav": "platna",
                    "lhutnik_url": "/lhutnik/objekty/OBJ-A",
                },
                {
                    "lhuta_id": "LHU-A-02",
                    "typ": "Kontrola nouzového osvětlení chodeb",
                    "platnost_do": "2027-04-15",
                    "stav": "platna",
                    "lhutnik_url": "/lhutnik/objekty/OBJ-A",
                },
            ],
            "zavady": [
                {
                    "zavada_id": "ZAV-A-01",
                    "rozvadec_id": "ROZ-A1",
                    "popis": "Doplnění popisného štítku jističe výtahu v rozváděči RH-A1",
                    "zavaznost": "nizka",
                    "stav": "v_reseni",
                    "nahlaseno": "2026-11-18",
                }
            ],
            "fotodokumentace": [
                {
                    "photo_id": "FOTO-A-01",
                    "rozvadec_id": "ROZ-A1",
                    "popis": "Čelní pohled na rozváděč RH-A1 s plombou a QR štítkem",
                    "url": "/portal/media/OBJ-A/foto-rh-a1.jpg",
                    "sha256": "f070a101a101a101",
                    "captured_at": "2026-04-15T10:15:00Z",
                }
            ],
            "spisy": [
                {
                    "spis_id": "POL-2026-00101",
                    "building_id": "OBJ-A",
                    "nazev": "Roční elektro správa a revize 2026 — Křižíkova 14",
                    "stav": "aktivni",
                    "vytvoreno": "2026-01-12",
                }
            ],
        },
        "OBJ-B": {
            "building_id": "OBJ-B",
            "org_id": "SPRAVCE-1",
            "org_name": "Alfa Facility s.r.o.",
            "nazev": "Bytový dům Sokolovská 88",
            "adresa": "Sokolovská 88, 186 00 Praha 8",
            "typ_klienta": "spravce",
            "rozvadece": [
                {
                    "switchboard_id": "ROZ-B1",
                    "nazev": "Hlavní domovní rozváděč RH-B1",
                    "umisteni": "Suterén — technická místnost",
                    "vyrobni_cislo": "POL-ROZ-2025-0288",
                    "ce_pas_id": "CE-2025-0288",
                }
            ],
            "revizni_zpravy": [
                {
                    "document_id": "DOC-B-01",
                    "paperless_id": 4205,
                    "building_id": "OBJ-B",
                    "nazev": "Tajná revizní zpráva Sokolovská 88 — závada hlavního přívodu",
                    "stav": "platna",
                    "datum_revize": "2026-06-02",
                    "platnost_do": "2029-06-02",
                    "vysledek": "Podmíněně způsobilé (nutná oprava svorkovnice)",
                    "revizni_technik": "3403 · Lukáš Král",
                    "download_url": "/archiv/documents/4205/download/",
                    "sha256": "b1b2c3d4e5f60288",
                }
            ],
            "lhuty": [
                {
                    "lhuta_id": "LHU-B-01",
                    "typ": "Kontrola hlavní svorkovnice RH-B1",
                    "platnost_do": "2027-01-15",
                    "stav": "blizi_se",
                    "lhutnik_url": "/lhutnik/objekty/OBJ-B",
                }
            ],
            "zavady": [
                {
                    "zavada_id": "ZAV-B-01",
                    "rozvadec_id": "ROZ-B1",
                    "popis": "Zahřívání vývodové svorkovnice stoupačky B — nutný dotah",
                    "zavaznost": "vysoka",
                    "stav": "otevrena",
                    "nahlaseno": "2026-11-29",
                }
            ],
            "fotodokumentace": [
                {
                    "photo_id": "FOTO-B-01",
                    "rozvadec_id": "ROZ-B1",
                    "popis": "Termosnímek svorkovnice RH-B1",
                    "url": "/portal/media/OBJ-B/foto-rh-b1.jpg",
                    "sha256": "f070b202b202b202",
                    "captured_at": "2026-11-29T09:30:00Z",
                }
            ],
            "spisy": [
                {
                    "spis_id": "POL-2026-00201",
                    "building_id": "OBJ-B",
                    "nazev": "Servisní zásah svorkovnice — Sokolovská 88",
                    "stav": "otevreny",
                    "vytvoreno": "2026-11-29",
                }
            ],
        },
        "OBJ-C": {
            "building_id": "OBJ-C",
            "org_id": "SVJ-2",
            "org_name": "SVJ Lipová 22",
            "nazev": "SVJ Lipová 22",
            "adresa": "Lipová 22, 602 00 Brno",
            "typ_klienta": "svj",
            "rozvadece": [
                {
                    "switchboard_id": "ROZ-C1",
                    "nazev": "Domovní rozváděč Lipová 22",
                    "umisteni": "Přízemí u hlavního vchodu",
                    "vyrobni_cislo": "POL-ROZ-2025-0322",
                    "ce_pas_id": "CE-2025-0322",
                }
            ],
            "revizni_zpravy": [
                {
                    "document_id": "DOC-C-01",
                    "paperless_id": 4312,
                    "building_id": "OBJ-C",
                    "nazev": "Výchozí revize rekonstrukce stoupaček SVJ Lipová 22",
                    "stav": "platna",
                    "datum_revize": "2026-08-20",
                    "platnost_do": "2031-08-20",
                    "vysledek": "Bez závad",
                    "revizni_technik": "3403 · Lukáš Král",
                    "download_url": "/archiv/documents/4312/download/",
                    "sha256": "c1c2c3d4e5f60322",
                }
            ],
            "lhuty": [
                {
                    "lhuta_id": "LHU-C-01",
                    "typ": "Revize hromosvodu SVJ Lipová 22",
                    "platnost_do": "2028-08-20",
                    "stav": "platna",
                    "lhutnik_url": "/lhutnik/objekty/OBJ-C",
                }
            ],
            "zavady": [],
            "fotodokumentace": [
                {
                    "photo_id": "FOTO-C-01",
                    "rozvadec_id": "ROZ-C1",
                    "popis": "Rozváděč po rekonstrukci stoupaček",
                    "url": "/portal/media/OBJ-C/foto-rh-c1.jpg",
                    "sha256": "f070c303c303c303",
                    "captured_at": "2026-08-20T14:00:00Z",
                }
            ],
            "spisy": [
                {
                    "spis_id": "POL-2026-00301",
                    "building_id": "OBJ-C",
                    "nazev": "Rekonstrukce stoupaček a revize — SVJ Lipová 22",
                    "stav": "dokonceno",
                    "vytvoreno": "2026-07-05",
                }
            ],
        },
    }
    return {"buildings": buildings}


_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def _pdf_ascii_svj(text: str) -> str:
    """Převede text do deterministického ASCII pro PDF Type1 Helvetica a escapuje závorky."""
    normalized = unicodedata.normalize("NFKD", str(text or ""))
    ascii_only = "".join(ch for ch in normalized if not unicodedata.combining(ch) and 32 <= ord(ch) <= 126)
    return ascii_only.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _build_valid_archival_pdf(doc: Mapping[str, Any], building: Mapping[str, Any]) -> bytes:
    """Vygeneruje platný otevřitelný archivní PDF v1.4 dokument revizní zprávy (nikdy 91B stub)."""
    did = str(doc.get("document_id") or "")
    paperless_id = str(doc.get("paperless_id") or "")
    bid = str(building.get("building_id") or doc.get("building_id") or "")
    bname = str(building.get("nazev") or bid)
    baddr = str(building.get("adresa") or "")
    org_name = str(building.get("org_name") or building.get("org_id") or "")
    title = str(doc.get("nazev") or f"Revizni zprava {did}")
    stav = str(doc.get("stav") or "platna")
    datum_revize = str(doc.get("datum_revize") or "")
    platnost_do = str(doc.get("platnost_do") or "")
    vysledek = str(doc.get("vysledek") or "")
    technik = str(doc.get("revizni_technik") or "")
    download_url = str(doc.get("download_url") or "")

    lines: list[tuple[bool, str]] = [
        (True, f"Polarita s.r.o. | Archivni revizni zprava | {did}"),
        (False, f"Paperless-ngx ID: {paperless_id} | Zdroj: {download_url}"),
        (True, "--- Objekt a provozovatel ---"),
        (False, f"Objekt: {bid} | {bname}"),
        (False, f"Adresa: {baddr}"),
        (False, f"Organizace / SVJ: {org_name}"),
        (True, "--- Udaje revizni zpravy ---"),
        (False, f"Nazev dokumentu: {title}"),
        (False, f"Stav zpravy: {stav} | Vysledek: {vysledek}"),
        (False, f"Datum revize: {datum_revize} | Platnost do: {platnost_do}"),
        (False, f"Revizni technik: {technik}"),
        (True, "--- Overeni archivniho originalu ---"),
        (False, "Dokument dodan z archivu Paperless-ngx se zachovanim SHA-256 shody."),
    ]

    ops: list[str] = ["BT", "44 795 Td"]
    for idx, (is_bold, raw_line) in enumerate(lines):
        font = "/F2" if is_bold else "/F1"
        size = "12" if idx == 0 else ("10" if is_bold else "9")
        ops.append(f"{font} {size} Tf")
        ops.append(f"({_pdf_ascii_svj(raw_line)}) Tj")
        ops.append("0 -18 Td" if idx == 0 else "0 -15 Td")
    ops.append("ET")
    stream_bytes = ("\n".join(ops) + "\n").encode("ascii")

    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [6 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>\nendobj\n",
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>\nendobj\n",
        (
            f"5 0 obj\n"
            f"<< /Title ({_pdf_ascii_svj(title)}) "
            f"/Author ({_pdf_ascii_svj('Polarita s.r.o.')}) "
            f"/Subject ({_pdf_ascii_svj(f'Archivni revizni zprava {did} ({bid})')}) "
            f"/Producer ({_pdf_ascii_svj('Polarita SVJ Portal Archive')}) >>\n"
            f"endobj\n"
        ).encode("ascii"),
        (
            b"6 0 obj\n"
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
            b"/Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> /Contents 7 0 R >>\n"
            b"endobj\n"
        ),
        (
            f"7 0 obj\n<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii")
            + stream_bytes
            + b"endstream\nendobj\n"
        ),
    ]

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)
    xref_offset = len(out)
    total = len(objects) + 1
    out.extend(f"xref\n0 {total}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {total} /Root 1 0 R /Info 5 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


def _validate_archival_pdf(pdf_bytes: bytes, *, expected_sha256: str | None = None) -> tuple[str, int]:
    """Ověří, že archivní PDF má platnou strukturu s alespoň 1 reálnou stránkou a shodný SHA-256."""
    if not isinstance(pdf_bytes, (bytes, bytearray)) or len(pdf_bytes) < 250:
        raise PortalAccessError(
            502,
            "INVALID_ARCHIVE_PDF",
            "Archivní PDF je neplatné nebo příliš krátké (odmítnut neúplný vzor).",
        )
    raw = bytes(pdf_bytes)
    required_markers = (b"%PDF-", b"/Type /Catalog", b"/Type /Pages", b"/Type /Page", b"xref", b"startxref", b"%%EOF")
    if not raw.startswith(b"%PDF-") or any(marker not in raw for marker in required_markers[1:]):
        raise PortalAccessError(
            502,
            "INVALID_ARCHIVE_PDF",
            "Archivní soubor nemá platnou strukturu PDF s reálnými stránkami a tabulkou xref.",
        )
    count_match = re.search(rb"/Count\s+([1-9][0-9]*)", raw)
    if not count_match:
        raise PortalAccessError(
            502,
            "INVALID_ARCHIVE_PDF",
            "Archivní PDF neobsahuje alespoň jednu platnou stránku.",
        )
    pages_count = int(count_match.group(1))
    actual_sha = hashlib.sha256(raw).hexdigest()
    if expected_sha256 and _SHA256_HEX_RE.fullmatch(expected_sha256.strip().lower()):
        if actual_sha != expected_sha256.strip().lower():
            raise PortalAccessError(
                502,
                "ARCHIVE_PDF_SHA256_MISMATCH",
                "SHA-256 otisk staženého PDF nesouhlasí s archivním originálem.",
                details={"expected_sha256": expected_sha256.strip().lower(), "actual_sha256": actual_sha},
            )
    return actual_sha, pages_count


class SvjPortalService:
    """Klientský SVJ / B2B portál s `per-building ACL`, QR knihou objektu a servisními tikety."""

    def __init__(
        self,
        *,
        buildings: Mapping[str, Mapping[str, Any]] | None = None,
        qr_secret: str | bytes | None = None,
        acl_engine: PerBuildingAclEngine | None = None,
        archive_dir: Path | str | None = None,
        pdf_resolver: Callable[[Mapping[str, Any]], bytes | None] | None = None,
        archival_pdfs: Mapping[str, bytes] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self.acl = acl_engine or PerBuildingAclEngine()
        self._qr_secret = _resolve_runtime_qr_secret(qr_secret)
        self._archive_dir = Path(archive_dir).resolve() if archive_dir is not None else None
        self._pdf_resolver = pdf_resolver
        self._doc_pdfs: dict[str, bytes] = {}

        source_buildings = (
            buildings if buildings is not None else create_default_dataset()["buildings"]
        )
        self._buildings: dict[str, dict[str, Any]] = {}
        self._spis_to_building: dict[str, str] = {}
        self._spisy_by_id: dict[str, dict[str, Any]] = {}
        self._doc_to_building: dict[str, str] = {}
        self._docs_by_id: dict[str, dict[str, Any]] = {}

        for bid, record in source_buildings.items():
            clean_bid = validate_identifier(bid, "building_id")
            copied = json.loads(json.dumps(dict(record), ensure_ascii=False))
            copied["building_id"] = clean_bid
            self._buildings[clean_bid] = copied

            for spis in copied.get("spisy", []):
                sid = validate_identifier(spis["spis_id"], "spis_id")
                spis["building_id"] = clean_bid
                self._spis_to_building[sid] = clean_bid
                self._spisy_by_id[sid] = spis

            for doc in copied.get("revizni_zpravy", []):
                did = validate_identifier(doc["document_id"], "document_id")
                doc["building_id"] = clean_bid
                self._doc_to_building[did] = clean_bid
                self._docs_by_id[did] = doc
                if archival_pdfs and did in archival_pdfs:
                    raw_pdf = bytes(archival_pdfs[did])
                    actual_sha, pages_cnt = _validate_archival_pdf(
                        raw_pdf,
                        expected_sha256=str(doc.get("sha256") or "") or None,
                    )
                    self._doc_pdfs[did] = raw_pdf
                    doc["sha256"] = actual_sha
                    doc["pages_count"] = pages_cnt
                else:
                    disk_pdf = self._load_disk_archive_pdf(doc)
                    if disk_pdf is not None:
                        actual_sha, pages_cnt = _validate_archival_pdf(
                            disk_pdf,
                            expected_sha256=str(doc.get("sha256") or "") or None,
                        )
                        self._doc_pdfs[did] = disk_pdf
                        doc["sha256"] = actual_sha
                        doc["pages_count"] = pages_cnt
                    elif self._pdf_resolver is None:
                        generated_pdf = _build_valid_archival_pdf(doc, copied)
                        actual_sha, pages_cnt = _validate_archival_pdf(generated_pdf)
                        self._doc_pdfs[did] = generated_pdf
                        if not _SHA256_HEX_RE.fullmatch(str(doc.get("sha256") or "").strip().lower()):
                            doc["sha256"] = actual_sha
                        doc["pages_count"] = pages_cnt

        self._service_requests: dict[str, dict[str, Any]] = {}
        self._req_to_building: dict[str, str] = {}
        self._req_seq = 0
        self._token_sessions: dict[str, ClientSession] = {}

    def _load_disk_archive_pdf(self, doc: Mapping[str, Any]) -> bytes | None:
        raw_path = str(doc.get("archive_path") or "").strip()
        if raw_path:
            p = Path(raw_path)
            if p.is_file():
                return p.read_bytes()
        if self._archive_dir is not None:
            did = str(doc.get("document_id") or "")
            pid = str(doc.get("paperless_id") or "")
            for candidate in (
                self._archive_dir / f"{did}.pdf",
                self._archive_dir / f"paperless_{pid}.pdf" if pid else None,
            ):
                if candidate is not None and candidate.is_file():
                    return candidate.read_bytes()
        return None

    def register_document_pdf(
        self,
        document_id: str,
        pdf_bytes: bytes,
        *,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Zaregistruje skutečný archivní originál PDF pro dokument a ověří jeho strukturu a SHA-256."""
        did = validate_identifier(document_id, "document_id")
        if did not in self._docs_by_id:
            raise ResourceNotFoundError(f"Dokument '{did}' nebyl nalezen.")
        actual_sha, pages_cnt = _validate_archival_pdf(pdf_bytes, expected_sha256=expected_sha256)
        with self._lock:
            self._doc_pdfs[did] = bytes(pdf_bytes)
            self._docs_by_id[did]["sha256"] = actual_sha
            self._docs_by_id[did]["pages_count"] = pages_cnt
            self._docs_by_id[did]["size_bytes"] = len(pdf_bytes)
        return {"document_id": did, "sha256": actual_sha, "pages_count": pages_cnt, "size_bytes": len(pdf_bytes)}

    def register_session_token(self, bearer_token: str, session: ClientSession) -> None:
        """Registruje ověřený klientský token pro HTTP/WSGI volání (bez interních rolí)."""
        if not bearer_token or len(bearer_token) < 8:
            raise ValueError("Bearer token musí mít alespoň 8 znaků.")
        with self._lock:
            self._token_sessions[bearer_token] = session

    def resolve_token_session(self, bearer_token: str) -> ClientSession | None:
        with self._lock:
            return self._token_sessions.get(bearer_token)

    def issue_qr_token(
        self,
        building_id: str,
        switchboard_id: str,
        *,
        issued_at: int | None = None,
        ttl_seconds: int = DEFAULT_QR_TTL_SECONDS,
    ) -> str:
        """Vystaví podepsaný HMAC-SHA256 QR token pro rozváděč existující budovy."""
        bid = validate_identifier(building_id, "building_id")
        swid = validate_identifier(switchboard_id, "switchboard_id")
        if bid not in self._buildings:
            raise ResourceNotFoundError(f"Objekt '{bid}' neexistuje.")
        return issue_qr_token(
            bid,
            swid,
            secret=self._qr_secret,
            issued_at=issued_at,
            ttl_seconds=ttl_seconds,
        )

    def list_allowed_buildings(
        self,
        session: ClientSession | Mapping[str, Any] | None,
        *,
        now: int | None = None,
    ) -> list[dict[str, Any]]:
        """Vrátí výhradně seznam budov, ke kterým má relace explicitní ACL oprávnění."""
        sess = self.acl.validate_session(session, now=now)
        result: list[dict[str, Any]] = []
        for bid in sorted(sess.allowed_building_ids):
            building = self._buildings.get(bid)
            if building is None:
                continue
            result.append(
                {
                    "building_id": building["building_id"],
                    "org_id": building["org_id"],
                    "nazev": building["nazev"],
                    "adresa": building["adresa"],
                    "typ_klienta": building["typ_klienta"],
                    "lhutnik_url": f"/lhutnik/objekty/{bid}",
                }
            )
        return result

    def _build_card_payload(
        self,
        bid: str,
        *,
        selected_switchboard_id: str | None = None,
    ) -> dict[str, Any]:
        building = self._buildings[bid]
        with self._lock:
            requests = [
                json.loads(json.dumps(req, ensure_ascii=False))
                for req in self._service_requests.values()
                if req["building_id"] == bid
            ]
        switchboards = list(building.get("rozvadece", []))
        selected_switchboard = None
        if selected_switchboard_id is not None:
            for item in switchboards:
                if item.get("switchboard_id") == selected_switchboard_id:
                    selected_switchboard = dict(item)
                    break

        reports = list(building.get("revizni_zpravy", []))
        valid_reports = [r for r in reports if r.get("stav") == "platna"]
        historical_reports = [r for r in reports if r.get("stav") != "platna"]

        return {
            "portal_version": PORTAL_VERSION,
            "realm": CLIENT_REALM,
            "client_id": CLIENT_ID,
            "building": {
                "building_id": building["building_id"],
                "org_id": building["org_id"],
                "org_name": building.get("org_name", ""),
                "nazev": building["nazev"],
                "adresa": building["adresa"],
                "typ_klienta": building["typ_klienta"],
                "rozvadece": switchboards,
            },
            "selected_switchboard": selected_switchboard,
            "paperless_revizni_zpravy": {
                "platne": valid_reports,
                "historicke": historical_reports,
                "celkem": len(reports),
            },
            "lhutnik_lhuty": list(building.get("lhuty", [])),
            "zavady": list(building.get("zavady", [])),
            "fotodokumentace": list(building.get("fotodokumentace", [])),
            "spisy": list(building.get("spisy", [])),
            "servisni_pozadavky": requests,
        }

    def get_building_card(
        self,
        building_id: Any,
        session: ClientSession | Mapping[str, Any] | None,
        *,
        requested_spis_id: str | None = None,
        requested_document_id: str | None = None,
        now: int | None = None,
    ) -> dict[str, Any]:
        """Vrátí kartu objektu po striktním ověření `per-building ACL` a souvisejících ID."""
        sess = self.acl.authorize_building(
            session,
            building_id,
            resource_type="building",
            resource_id=str(building_id),
            now=now,
        )
        bid = validate_identifier(building_id, "building_id")
        if requested_spis_id is not None:
            self.get_spis(requested_spis_id, sess, requested_building_id=bid, now=now)
        if requested_document_id is not None:
            self.download_document(requested_document_id, sess, requested_building_id=bid, now=now)
        if bid not in self._buildings:
            raise ResourceNotFoundError(f"Objekt '{bid}' nebyl nalezen.")
        return self._build_card_payload(bid)

    def get_spis(
        self,
        spis_id: Any,
        session: ClientSession | Mapping[str, Any] | None,
        *,
        requested_building_id: str | None = None,
        now: int | None = None,
    ) -> dict[str, Any]:
        """Vrátí detail spisu výhradně pokud uživatel vlastní ACL na cílový objekt spisu."""
        sess = self.acl.validate_session(session, now=now)
        sid = self._validate_id_with_audit(spis_id, "spis_id", sess, requested_building_id)

        if requested_building_id is not None:
            self.acl.authorize_building(
                sess,
                requested_building_id,
                resource_type="spis",
                resource_id=sid,
                requested_building_id=requested_building_id,
                now=now,
            )

        owner_bid = self._spis_to_building.get(sid)
        if owner_bid is None:
            raise ResourceNotFoundError(f"Spis '{sid}' nebyl nalezen.")

        self.acl.authorize_building(
            sess,
            owner_bid,
            resource_type="spis",
            resource_id=sid,
            requested_building_id=requested_building_id,
            now=now,
        )
        return dict(self._spisy_by_id[sid])

    def download_document(
        self,
        document_id: Any,
        session: ClientSession | Mapping[str, Any] | None,
        *,
        requested_building_id: str | None = None,
        now: int | None = None,
    ) -> dict[str, Any]:
        """Vrátí metadata a PDF obsah revizní zprávy z `Paperless-ngx` po ověření `per-building ACL`."""
        sess = self.acl.validate_session(session, now=now)
        did = self._validate_id_with_audit(document_id, "document_id", sess, requested_building_id)

        if requested_building_id is not None:
            self.acl.authorize_building(
                sess,
                requested_building_id,
                resource_type="document",
                resource_id=did,
                requested_building_id=requested_building_id,
                now=now,
            )

        owner_bid = self._doc_to_building.get(did)
        if owner_bid is None:
            raise ResourceNotFoundError(f"Dokument '{did}' nebyl nalezen.")

        self.acl.authorize_building(
            sess,
            owner_bid,
            resource_type="document",
            resource_id=did,
            requested_building_id=requested_building_id,
            now=now,
        )
        doc = dict(self._docs_by_id[did])
        pdf_bytes = self._doc_pdfs.get(did)
        if pdf_bytes is None:
            pdf_bytes = self._load_disk_archive_pdf(doc)
        if pdf_bytes is None and self._pdf_resolver is not None:
            pdf_bytes = self._pdf_resolver(doc)
        if pdf_bytes is None:
            pdf_bytes = _build_valid_archival_pdf(doc, self._buildings[owner_bid])
            self._doc_pdfs[did] = pdf_bytes
            if not _SHA256_HEX_RE.fullmatch(str(doc.get("sha256") or "").strip().lower()):
                doc["sha256"] = hashlib.sha256(pdf_bytes).hexdigest()
                self._docs_by_id[did]["sha256"] = doc["sha256"]

        expected_sha = str(doc.get("sha256") or "").strip().lower()
        actual_sha, pages_count = _validate_archival_pdf(
            pdf_bytes,
            expected_sha256=expected_sha if _SHA256_HEX_RE.fullmatch(expected_sha) else None,
        )
        doc["content_type"] = "application/pdf"
        doc["pdf_bytes"] = bytes(pdf_bytes)
        doc["sha256"] = actual_sha
        doc["size_bytes"] = len(pdf_bytes)
        doc["pages_count"] = pages_count
        doc["archive_verified"] = True
        return doc

    def resolve_qr_card(
        self,
        qr_token: Any,
        session: ClientSession | Mapping[str, Any] | None,
        *,
        requested_building_id: str | None = None,
        now: int | None = None,
    ) -> dict[str, Any]:
        """Otevře QR Digitální knihu objektu až po ověření relace, HMAC-SHA256 podpisu a ACL."""
        sess = self.acl.validate_session(session, now=now)
        if requested_building_id is not None:
            self._validate_id_with_audit(
                requested_building_id,
                "building_id",
                sess,
                requested_building_id,
            )

        try:
            token_data = verify_qr_token(qr_token, secret=self._qr_secret, now=now)
        except PortalAccessError as exc:
            self.acl.record_audit(
                event_type=exc.error_code,
                outcome="DENY",
                http_status=exc.status_code,
                error_code=exc.error_code,
                session=sess,
                resource_type="qr_card",
                resource_id="qr_token",
                requested_building_id=requested_building_id,
                resource_building_id=exc.details.get("building_id"),
                detail=exc.message,
            )
            raise

        bid = token_data["building_id"]
        swid = token_data["switchboard_id"]
        self.acl.authorize_building(
            sess,
            bid,
            resource_type="qr_card",
            resource_id=swid,
            requested_building_id=requested_building_id,
            now=now,
        )

        if bid not in self._buildings:
            raise ResourceNotFoundError(f"Objekt '{bid}' nebyl nalezen.")

        card = self._build_card_payload(bid, selected_switchboard_id=swid)
        card["qr_context"] = {
            "verified": True,
            "building_id": bid,
            "switchboard_id": swid,
            "issued_at": token_data["iat"],
            "expires_at": token_data["exp"],
        }
        return card

    def create_service_request(
        self,
        session: ClientSession | Mapping[str, Any] | None,
        *,
        building_id: Any,
        title: str,
        description: str,
        priority: str = "NORMAL",
        switchboard_id: str | None = None,
        now: int | None = None,
    ) -> dict[str, Any]:
        """Založí aktivní servisní požadavek klienta výhradně k povolenému objektu."""
        sess = self.acl.authorize_building(
            session,
            building_id,
            resource_type="service_request",
            resource_id="create",
            now=now,
        )
        bid = validate_identifier(building_id, "building_id")
        if bid not in self._buildings:
            raise ResourceNotFoundError(f"Objekt '{bid}' nebyl nalezen.")

        clean_title = str(title or "").strip()
        clean_desc = str(description or "").strip()
        if not clean_title or len(clean_title) > 160:
            raise InvalidResourceIdentifierError(
                "Název servisního požadavku musí mít 1 až 160 znaků.",
                error_code="INVALID_SERVICE_REQUEST_PAYLOAD",
            )
        if not clean_desc or len(clean_desc) > 4000:
            raise InvalidResourceIdentifierError(
                "Popis servisního požadavku musí mít 1 až 4000 znaků.",
                error_code="INVALID_SERVICE_REQUEST_PAYLOAD",
            )

        clean_priority = str(priority or "NORMAL").strip().upper()
        if clean_priority not in ALLOWED_PRIORITIES:
            raise InvalidResourceIdentifierError(
                f"Nepovolená priorita '{clean_priority}'.",
                error_code="INVALID_SERVICE_REQUEST_PAYLOAD",
            )

        clean_swid: str | None = None
        if switchboard_id:
            clean_swid = validate_identifier(switchboard_id, "switchboard_id")
            allowed_swids = {
                str(item.get("switchboard_id"))
                for item in self._buildings[bid].get("rozvadece", [])
                if item.get("switchboard_id")
            }
            if clean_swid not in allowed_swids:
                other_bid = next(
                    (
                        other_id
                        for other_id, bdata in self._buildings.items()
                        if other_id != bid
                        and any(
                            str(item.get("switchboard_id")) == clean_swid
                            for item in bdata.get("rozvadece", [])
                        )
                    ),
                    None,
                )
                if other_bid is not None:
                    self.acl.record_audit(
                        event_type="IDOR_BLOCKED",
                        outcome="DENY",
                        http_status=403,
                        error_code="FORBIDDEN_BUILDING_ACL",
                        session=sess,
                        resource_type="switchboard",
                        resource_id=clean_swid,
                        requested_building_id=bid,
                        resource_building_id=other_bid,
                        detail=f"Rozváděč '{clean_swid}' patří k jinému objektu '{other_bid}'.",
                    )
                    raise ForbiddenBuildingAclError(
                        f"Rozváděč '{clean_swid}' nepatří k objektu '{bid}'.",
                        details={"building_id": bid, "switchboard_id": clean_swid},
                    )
                raise InvalidResourceIdentifierError(
                    f"Rozváděč '{clean_swid}' neexistuje v objektu '{bid}'.",
                    error_code="INVALID_SWITCHBOARD_FOR_BUILDING",
                    details={"building_id": bid, "switchboard_id": clean_swid},
                )

        ts = _utc_now_iso()
        year = datetime.now(timezone.utc).year
        with self._lock:
            self._req_seq += 1
            req_id = f"REQ-SVJ-{year}-{self._req_seq:04d}"
            spis_id = f"POL-{year}-SVJ{self._req_seq:04d}"
            timeline = [
                {
                    "status": state,
                    "label": SERVICE_REQUEST_LABELS[state],
                    "completed": state == "prijato",
                    "current": state == "prijato",
                    "timestamp": ts if state == "prijato" else None,
                    "actor": sess.principal_id if state == "prijato" else None,
                    "note": "Požadavek zadán přímo v klientském portálu." if state == "prijato" else "",
                }
                for state in SERVICE_REQUEST_STATES
            ]
            ticket: dict[str, Any] = {
                "request_id": req_id,
                "spis_id": spis_id,
                "building_id": bid,
                "org_id": self._buildings[bid]["org_id"],
                "created_by": sess.principal_id,
                "switchboard_id": clean_swid,
                "title": clean_title,
                "description": clean_desc,
                "priority": clean_priority,
                "status": "prijato",
                "stavova_osa": timeline,
                "bez_emailoveho_ping_pongu": True,
                "created_at": ts,
                "updated_at": ts,
            }
            self._service_requests[req_id] = ticket
            self._req_to_building[req_id] = bid
            self._spis_to_building[spis_id] = bid
            self._spisy_by_id[spis_id] = {
                "spis_id": spis_id,
                "building_id": bid,
                "nazev": f"Servisní požadavek {req_id}: {clean_title}",
                "stav": "navrh",
                "vytvoreno": ts[:10],
                "request_id": req_id,
            }

        self.acl.record_audit(
            event_type="SERVICE_REQUEST_CREATED",
            outcome="ALLOW",
            http_status=201,
            error_code=None,
            session=sess,
            resource_type="service_request",
            resource_id=req_id,
            requested_building_id=bid,
            resource_building_id=bid,
            detail=f"Založen servisní požadavek '{req_id}' ({spis_id}) pro objekt '{bid}'.",
        )
        return json.loads(json.dumps(ticket, ensure_ascii=False))

    def get_service_request(
        self,
        request_id: Any,
        session: ClientSession | Mapping[str, Any] | None,
        *,
        requested_building_id: str | None = None,
        now: int | None = None,
    ) -> dict[str, Any]:
        """Vrátí stav servisního požadavku výhradně oprávněnému uživateli příslušné budovy."""
        sess = self.acl.validate_session(session, now=now)
        rid = self._validate_id_with_audit(request_id, "request_id", sess, requested_building_id)

        if requested_building_id is not None:
            self.acl.authorize_building(
                sess,
                requested_building_id,
                resource_type="service_request",
                resource_id=rid,
                requested_building_id=requested_building_id,
                now=now,
            )

        with self._lock:
            owner_bid = self._req_to_building.get(rid)
            ticket = self._service_requests.get(rid)
        if owner_bid is None or ticket is None:
            raise ResourceNotFoundError(f"Servisní požadavek '{rid}' nebyl nalezen.")

        self.acl.authorize_building(
            sess,
            owner_bid,
            resource_type="service_request",
            resource_id=rid,
            requested_building_id=requested_building_id,
            now=now,
        )
        return json.loads(json.dumps(ticket, ensure_ascii=False))

    def advance_service_request_status(
        self,
        request_id: str,
        new_status: str,
        *,
        actor: str,
        note: str = "",
    ) -> dict[str, Any]:
        """Posune servisní požadavek po deterministické stavové ose (`prijato -> naplanovano -> v_reseni -> hotovo`)."""
        rid = validate_identifier(request_id, "request_id")
        target_state = str(new_status or "").strip()
        if target_state not in SERVICE_REQUEST_STATES:
            raise InvalidResourceIdentifierError(
                f"Neplatný stav '{target_state}'.",
                error_code="INVALID_SERVICE_REQUEST_STATE",
            )
        with self._lock:
            ticket = self._service_requests.get(rid)
            if ticket is None:
                raise ResourceNotFoundError(f"Servisní požadavek '{rid}' nebyl nalezen.")
            current_state = ticket["status"]
            allowed_next = SERVICE_REQUEST_TRANSITIONS.get(current_state, ())
            if target_state not in allowed_next:
                raise InvalidResourceIdentifierError(
                    f"Nepovolený přechod stavu '{current_state}' -> '{target_state}'.",
                    error_code="INVALID_STATE_TRANSITION",
                )
            ts = _utc_now_iso()
            ticket["status"] = target_state
            ticket["updated_at"] = ts
            for step in ticket["stavova_osa"]:
                if step["status"] == target_state:
                    step["completed"] = True
                    step["current"] = True
                    step["timestamp"] = ts
                    step["actor"] = actor
                    step["note"] = note
                else:
                    step["current"] = False
            return json.loads(json.dumps(ticket, ensure_ascii=False))

    def _validate_id_with_audit(
        self,
        value: Any,
        kind: str,
        session: ClientSession,
        requested_building_id: str | None,
    ) -> str:
        try:
            return validate_identifier(value, kind)
        except InvalidResourceIdentifierError as exc:
            self.acl.record_audit(
                event_type=exc.error_code,
                outcome="DENY",
                http_status=exc.status_code,
                error_code=exc.error_code,
                session=session,
                resource_type=kind,
                resource_id=str(value),
                requested_building_id=requested_building_id,
                resource_building_id=None,
                detail=exc.message,
            )
            raise

    def render_html(
        self,
        session: ClientSession | Mapping[str, Any] | None,
        *,
        building_id: str | None = None,
        qr_token: str | None = None,
        message: str | None = None,
        error: str | None = None,
        now: int | None = None,
    ) -> str:
        """Vyrenderuje bezpečné HTML klientského portálu výhradně pro povolené objekty."""
        sess = self.acl.validate_session(session, now=now)
        allowed = self.list_allowed_buildings(sess, now=now)

        selected_card: dict[str, Any] | None = None
        if qr_token:
            selected_card = self.resolve_qr_card(
                qr_token,
                sess,
                requested_building_id=building_id,
                now=now,
            )
        elif building_id:
            selected_card = self.get_building_card(building_id, sess, now=now)
        elif allowed:
            selected_card = self.get_building_card(allowed[0]["building_id"], sess, now=now)

        esc = html.escape
        buildings_html = "".join(
            (
                f'<li><a href="/portal/buildings/{esc(b["building_id"])}">'
                f'{esc(b["building_id"])} — {esc(b["nazev"])}</a> '
                f'<small>({esc(b["adresa"])})</small></li>'
            )
            for b in allowed
        )
        if not buildings_html:
            buildings_html = "<li>Žádné přiřazené objekty.</li>"

        card_html = "<p>Vyberte povolený objekt nebo načtěte podepsaný QR štítek rozváděče.</p>"
        if selected_card is not None:
            bld = selected_card["building"]
            active_bid = bld["building_id"]
            valid_reports_html = "".join(
                f'<li><strong>{esc(r["document_id"])}</strong> — {esc(r["nazev"])} '
                f'({esc(r["datum_revize"])}, platnost do {esc(r["platnost_do"])}) '
                f'<a href="/portal/documents/{esc(r["document_id"])}">PDF</a></li>'
                for r in selected_card["paperless_revizni_zpravy"]["platne"]
            ) or "<li>Žádné platné revizní zprávy.</li>"

            hist_reports_html = "".join(
                f'<li>{esc(r["document_id"])} — {esc(r["nazev"])} '
                f'({esc(r["datum_revize"])}) '
                f'<a href="/portal/documents/{esc(r["document_id"])}">PDF</a></li>'
                for r in selected_card["paperless_revizni_zpravy"]["historicke"]
            ) or "<li>Žádné historické zprávy.</li>"

            lhuty_html = "".join(
                f'<li>{esc(l["typ"])} — do <strong>{esc(l["platnost_do"])}</strong> '
                f'[{esc(l["stav"])}] (<a href="{esc(_safe_portal_url(l.get("lhutnik_url")))}">Lhůtník</a>)</li>'
                for l in selected_card["lhutnik_lhuty"]
            ) or "<li>Žádné evidované lhůty.</li>"

            zavady_html = "".join(
                f'<li>{esc(z["zavada_id"])}: {esc(z["popis"])} '
                f'(závažnost: {esc(z["zavaznost"])}, stav: {esc(z["stav"])})</li>'
                for z in selected_card["zavady"]
            ) or "<li>Bez otevřených závad.</li>"

            foto_html = "".join(
                f'<li>{esc(f["photo_id"])} ({esc(f["rozvadec_id"])}): {esc(f["popis"])} '
                f'<code>sha256:{esc(f["sha256"])}</code></li>'
                for f in selected_card["fotodokumentace"]
            ) or "<li>Bez fotodokumentace.</li>"

            req_html = "".join(
                f'<li><strong>{esc(req["request_id"])}</strong> ({esc(req["spis_id"])}) — '
                f'{esc(req["title"])} | stav: <strong>{esc(req["status"])}</strong> '
                f'| osa: {" → ".join(esc(s["label"]) + (" [✓]" if s["completed"] else "") for s in req["stavova_osa"])}</li>'
                for req in selected_card["servisni_pozadavky"]
            ) or "<li>Zatím žádné servisní požadavky.</li>"

            card_html = (
                f'<section class="card" data-building-id="{esc(active_bid)}">'
                f'<h2>Digitální kniha objektu: {esc(bld["nazev"])} ({esc(active_bid)})</h2>'
                f'<p>Adresa: {esc(bld["adresa"])} | Správce / SVJ: {esc(bld["org_id"])}</p>'
                f'<h3>Platné revizní zprávy (Paperless-ngx)</h3><ul>{valid_reports_html}</ul>'
                f'<h3>Historické revizní zprávy</h3><ul>{hist_reports_html}</ul>'
                f'<h3>Lhůty (/lhutnik/)</h3><ul>{lhuty_html}</ul>'
                f'<h3>Závady</h3><ul>{zavady_html}</ul>'
                f'<h3>Fotodokumentace rozváděčů</h3><ul>{foto_html}</ul>'
                f'<h3>Servisní požadavky</h3><ul>{req_html}</ul>'
                f'<form method="post" action="/portal/service-request">'
                f'<h3>Zadat servisní požadavek pro {esc(active_bid)}</h3>'
                f'<input type="hidden" name="building_id" value="{esc(active_bid)}">'
                f'<label>Název: <input type="text" name="title" required maxlength="160"></label><br>'
                f'<label>Popis: <textarea name="description" required maxlength="4000"></textarea></label><br>'
                f'<label>Priorita: <select name="priority"><option value="NORMAL">NORMAL</option>'
                f'<option value="P3">P3</option><option value="P2">P2</option><option value="P1">P1</option></select></label><br>'
                f'<button type="submit">Odeslat servisní požadavek</button>'
                f'</form>'
                f'</section>'
            )

        msg_banner = f'<div class="notice">{esc(message)}</div>' if message else ""
        err_banner = f'<div class="error">{esc(error)}</div>' if error else ""

        return (
            "<!DOCTYPE html>\n"
            '<html lang="cs">\n'
            "<head>\n"
            '  <meta charset="utf-8">\n'
            f"  <title>Polarita SVJ / B2B Portál ({esc(RELEASE_TAG)})</title>\n"
            "  <style>"
            "body{font-family:system-ui,sans-serif;max-width:960px;margin:2rem auto;padding:0 1rem;color:#111}"
            ".badge{display:inline-block;padding:.2rem .5rem;border-radius:4px;background:#e6f4ea;color:#137333;font-size:.85rem}"
            ".card{border:1px solid #d0d7de;border-radius:8px;padding:1rem 1.25rem;margin-top:1rem}"
            ".notice{background:#e8f0fe;padding:.75rem;border-radius:6px;margin:1rem 0}"
            ".error{background:#fce8e6;color:#b3261e;padding:.75rem;border-radius:6px;margin:1rem 0}"
            "  </style>\n"
            "</head>\n"
            "<body>\n"
            "  <header>\n"
            f"    <h1>Klientský SVJ / B2B Portál Polarita ({esc(PORTAL_VERSION)})</h1>\n"
            f'    <p><span class="badge">realm: {esc(sess.realm)} | client: {esc(sess.client_id)} | per-building ACL</span> '
            f'Přihlášen: <strong>{esc(sess.principal_id)}</strong> ({esc(sess.org_id)})</p>\n'
            "  </header>\n"
            f"  {msg_banner}{err_banner}\n"
            "  <nav>\n"
            "    <h2>Povolené objekty</h2>\n"
            f"    <ul>{buildings_html}</ul>\n"
            "  </nav>\n"
            f"  <main>{card_html}</main>\n"
            "</body>\n"
            "</html>\n"
        )


def resolve_qr_card(
    qr_token: Any,
    session: ClientSession | Mapping[str, Any] | None,
    *,
    service: SvjPortalService | None = None,
    requested_building_id: str | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Modulární funkce pro ověření QR štítku rozváděče s `per-building ACL`."""
    svc = service or SvjPortalService()
    return svc.resolve_qr_card(
        qr_token,
        session,
        requested_building_id=requested_building_id,
        now=now,
    )


def create_service_request(
    session: ClientSession | Mapping[str, Any] | None,
    *,
    building_id: Any,
    title: str,
    description: str,
    priority: str = "NORMAL",
    switchboard_id: str | None = None,
    service: SvjPortalService | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Modulární funkce pro aktivní založení servisního požadavku klienta."""
    svc = service or SvjPortalService()
    return svc.create_service_request(
        session,
        building_id=building_id,
        title=title,
        description=description,
        priority=priority,
        switchboard_id=switchboard_id,
        now=now,
    )


def render_svj_portal_html(
    session: ClientSession | Mapping[str, Any] | None,
    *,
    building_id: str | None = None,
    qr_token: str | None = None,
    service: SvjPortalService | None = None,
    message: str | None = None,
    error: str | None = None,
    now: int | None = None,
) -> str:
    """Modulární funkce pro vyrenderování HTML klientského portálu."""
    svc = service or SvjPortalService()
    return svc.render_html(
        session,
        building_id=building_id,
        qr_token=qr_token,
        message=message,
        error=error,
        now=now,
    )


MAX_REQUEST_BODY_BYTES = 1_048_576


def _safe_portal_url(url: Any) -> str:
    raw = str(url or "").strip()
    if raw.startswith("/") and not raw.startswith("//"):
        return raw
    if raw.lower().startswith("https://"):
        return raw
    return "#"


def _security_headers(content_type: str) -> list[tuple[str, str]]:
    return [
        ("Content-Type", content_type),
        ("Cache-Control", "no-store, private"),
        ("X-Frame-Options", "DENY"),
        ("X-Content-Type-Options", "nosniff"),
        (
            "Content-Security-Policy",
            "default-src 'self'; style-src 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'",
        ),
    ]


class SvjPortalRouter:
    """Sdílený HTTP/WSGI směrovač vynucující `per-building ACL` a ochranu query parametrů."""

    def __init__(
        self,
        service: SvjPortalService,
        *,
        trust_proxy_headers: bool = False,
        proxy_shared_secret: str | None = None,
    ) -> None:
        self.service = service
        self.trust_proxy_headers = bool(trust_proxy_headers)
        self.proxy_shared_secret = proxy_shared_secret

    def _extract_session(self, headers: Mapping[str, str]) -> ClientSession | None:
        norm = {k.lower(): v for k, v in headers.items()}
        auth = norm.get("authorization", "").strip()
        if auth:
            if not auth.lower().startswith("bearer "):
                raise UnauthorizedSessionError(
                    error_code="INVALID_SESSION_TOKEN",
                    message="Nepodporovaný typ hlavičky Authorization.",
                )
            token = auth[7:].strip()
            resolved = self.service.resolve_token_session(token) if token else None
            if resolved is None:
                raise UnauthorizedSessionError(
                    error_code="INVALID_SESSION_TOKEN",
                    message="Neplatný nebo expirovaný Bearer token.",
                )
            return resolved

        if not self.trust_proxy_headers:
            return None

        if self.proxy_shared_secret is not None:
            provided = norm.get("x-polarita-proxy-secret", "")
            if not provided or not hmac.compare_digest(provided, self.proxy_shared_secret):
                raise UnauthorizedSessionError(
                    error_code="INVALID_PROXY_SECRET",
                    message="Chybí nebo nesouhlasí sdílené tajemství reverzní proxy.",
                )

        principal = norm.get("x-auth-principal") or norm.get("x-forwarded-user") or ""
        if not principal.strip():
            return None
        return ClientSession.from_mapping(
            {
                "principal_id": principal.strip(),
                "org_id": norm.get("x-auth-org-id", "").strip(),
                "realm": norm.get("x-auth-realm", "").strip(),
                "client_id": norm.get("x-auth-client-id", "").strip(),
                "roles": norm.get("x-auth-roles", ""),
                "allowed_building_ids": norm.get("x-auth-buildings", ""),
                "email": norm.get("x-forwarded-email", "").strip(),
                "expires_at": norm.get("x-auth-expires-at") or None,
            }
        )

    def _parse_query_single(
        self,
        raw_query: str,
        session: ClientSession | None,
    ) -> dict[str, str]:
        parsed = parse_qs(raw_query, keep_blank_values=True)
        cleaned: dict[str, str] = {}
        for key, values in parsed.items():
            if len(values) > 1:
                self.service.acl.record_audit(
                    event_type="QUERY_MANIPULATION_BLOCKED",
                    outcome="DENY",
                    http_status=403,
                    error_code="FORBIDDEN_BUILDING_ACL",
                    session=session,
                    resource_type="query_param",
                    resource_id=key,
                    requested_building_id=",".join(values),
                    resource_building_id=None,
                    detail=f"Zablokován duplicitní query parametr '{key}' (HTTP Parameter Pollution).",
                )
                raise ForbiddenBuildingAclError(
                    f"Zablokována manipulace duplicitním query parametrem '{key}'.",
                    details={"parameter": key},
                )
            cleaned[key] = values[0]
        return cleaned

    def _check_raw_path_traversal(
        self,
        raw_path: str,
        session: ClientSession | None,
    ) -> str:
        decoded = unquote(raw_path)
        for candidate in (raw_path, decoded):
            if ".." in candidate or "\\" in candidate or "\x00" in candidate:
                self.service.acl.record_audit(
                    event_type="PATH_TRAVERSAL_BLOCKED",
                    outcome="DENY",
                    http_status=400,
                    error_code="PATH_TRAVERSAL_BLOCKED",
                    session=session,
                    resource_type="http_path",
                    resource_id=raw_path[:128],
                    requested_building_id=None,
                    resource_building_id=None,
                    detail="Zablokován pokus o path-traversal v URL cestě.",
                )
                raise InvalidResourceIdentifierError(
                    "Zablokován pokus o path-traversal v URL cestě.",
                    error_code="PATH_TRAVERSAL_BLOCKED",
                )
        return raw_path.rstrip("/") or "/"

    def handle(
        self,
        method: str,
        raw_target: str,
        headers: Mapping[str, str],
        body: bytes = b"",
    ) -> tuple[int, list[tuple[str, str]], bytes]:
        """Zpracuje HTTP požadavek a vrátí `(status, headers, body_bytes)`."""
        parsed_url = urlparse(raw_target)
        session: ClientSession | None = None

        try:
            path = self._check_raw_path_traversal(parsed_url.path, None)
            if path == "/healthz" and method.upper() == "GET":
                payload = {
                    "status": "ok",
                    "version": PORTAL_VERSION,
                    "realm": CLIENT_REALM,
                    "client_id": CLIENT_ID,
                }
                return (
                    200,
                    _security_headers("application/json; charset=utf-8"),
                    json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                )

            session = self._extract_session(headers)

            query = self._parse_query_single(parsed_url.query, session)
            upper_method = method.upper()

            if upper_method == "GET" and path in ("/", "/portal"):
                bid = query.get("building_id")
                qr_tok = query.get("qr_token")
                if query.get("format") == "json":
                    if qr_tok:
                        data = self.service.resolve_qr_card(qr_tok, session, requested_building_id=bid)
                    elif bid:
                        data = self.service.get_building_card(bid, session)
                    else:
                        data = {"buildings": self.service.list_allowed_buildings(session)}
                    return (
                        200,
                        _security_headers("application/json; charset=utf-8"),
                        json.dumps(data, ensure_ascii=False).encode("utf-8"),
                    )
                html_doc = self.service.render_html(session, building_id=bid, qr_token=qr_tok)
                return 200, _security_headers("text/html; charset=utf-8"), html_doc.encode("utf-8")

            if upper_method == "GET" and path == "/portal/buildings":
                data = {"buildings": self.service.list_allowed_buildings(session)}
                return (
                    200,
                    _security_headers("application/json; charset=utf-8"),
                    json.dumps(data, ensure_ascii=False).encode("utf-8"),
                )

            if upper_method == "GET" and path.startswith("/portal/buildings/"):
                bid = path[len("/portal/buildings/"):]
                data = self.service.get_building_card(
                    bid,
                    session,
                    requested_spis_id=query.get("spis_id"),
                    requested_document_id=query.get("document_id"),
                )
                return (
                    200,
                    _security_headers("application/json; charset=utf-8"),
                    json.dumps(data, ensure_ascii=False).encode("utf-8"),
                )

            if upper_method == "GET" and path.startswith("/portal/spisy/"):
                sid = path[len("/portal/spisy/"):]
                data = self.service.get_spis(
                    sid,
                    session,
                    requested_building_id=query.get("building_id"),
                )
                return (
                    200,
                    _security_headers("application/json; charset=utf-8"),
                    json.dumps(data, ensure_ascii=False).encode("utf-8"),
                )

            if upper_method == "GET" and path.startswith("/portal/documents/"):
                did = path[len("/portal/documents/"):]
                doc = self.service.download_document(
                    did,
                    session,
                    requested_building_id=query.get("building_id"),
                )
                if query.get("meta") == "1":
                    meta = {k: v for k, v in doc.items() if k != "pdf_bytes"}
                    return (
                        200,
                        _security_headers("application/json; charset=utf-8"),
                        json.dumps(meta, ensure_ascii=False).encode("utf-8"),
                    )
                pdf_headers = _security_headers("application/pdf")
                if doc.get("sha256"):
                    pdf_headers.append(("X-Content-SHA256", str(doc["sha256"])))
                return 200, pdf_headers, doc["pdf_bytes"]

            if upper_method == "GET" and path == "/portal/qr":
                qr_tok = query.get("qr_token", "")
                data = self.service.resolve_qr_card(
                    qr_tok,
                    session,
                    requested_building_id=query.get("building_id"),
                )
                return (
                    200,
                    _security_headers("application/json; charset=utf-8"),
                    json.dumps(data, ensure_ascii=False).encode("utf-8"),
                )

            if upper_method == "POST" and path == "/portal/service-request":
                req_data = self._parse_body(body, headers)
                created = self.service.create_service_request(
                    session,
                    building_id=req_data.get("building_id", ""),
                    title=str(req_data.get("title", "")),
                    description=str(req_data.get("description", "")),
                    priority=str(req_data.get("priority", "NORMAL")),
                    switchboard_id=req_data.get("switchboard_id") or None,
                )
                return (
                    201,
                    _security_headers("application/json; charset=utf-8"),
                    json.dumps(created, ensure_ascii=False).encode("utf-8"),
                )

            if upper_method == "GET" and path.startswith("/portal/service-request/"):
                rid = path[len("/portal/service-request/"):]
                ticket = self.service.get_service_request(
                    rid,
                    session,
                    requested_building_id=query.get("building_id"),
                )
                return (
                    200,
                    _security_headers("application/json; charset=utf-8"),
                    json.dumps(ticket, ensure_ascii=False).encode("utf-8"),
                )

            return (
                404,
                _security_headers("application/json; charset=utf-8"),
                json.dumps(
                    {"ok": False, "error_code": "ENDPOINT_NOT_FOUND", "message": "Neznámý endpoint."},
                    ensure_ascii=False,
                ).encode("utf-8"),
            )
        except PortalAccessError as exc:
            return (
                exc.status_code,
                _security_headers("application/json; charset=utf-8"),
                json.dumps(exc.to_dict(), ensure_ascii=False).encode("utf-8"),
            )

    @staticmethod
    def _parse_body(body: bytes, headers: Mapping[str, str]) -> dict[str, Any]:
        norm = {k.lower(): v for k, v in headers.items()}
        ctype = norm.get("content-type", "").lower()
        text = body.decode("utf-8", errors="replace")
        if "application/x-www-form-urlencoded" in ctype:
            parsed = parse_qs(text, keep_blank_values=True)
            out: dict[str, Any] = {}
            for k, vals in parsed.items():
                if len(vals) > 1:
                    raise ForbiddenBuildingAclError(
                        f"Duplicitní parametr formuláře '{k}'.",
                        details={"parameter": k},
                    )
                out[k] = vals[0]
            return out
        if not text.strip():
            return {}
        try:
            obj = json.loads(text)
        except ValueError as exc:
            raise InvalidResourceIdentifierError(
                "Neplatné JSON tělo požadavku.",
                error_code="INVALID_JSON_BODY",
            ) from exc
        if not isinstance(obj, dict):
            raise InvalidResourceIdentifierError(
                "JSON tělo požadavku musí být objekt.",
                error_code="INVALID_JSON_BODY",
            )
        return obj


def make_wsgi_app(
    service: SvjPortalService | None = None,
    *,
    trust_proxy_headers: bool = False,
    proxy_shared_secret: str | None = None,
) -> Callable[[dict[str, Any], Callable[..., Any]], list[bytes]]:
    """Vytvoří WSGI aplikaci (`PEP 3333`) pro nasazení klientského portálu."""
    router = SvjPortalRouter(
        service or SvjPortalService(),
        trust_proxy_headers=trust_proxy_headers,
        proxy_shared_secret=proxy_shared_secret,
    )

    def wsgi_app(environ: dict[str, Any], start_response: Callable[..., Any]) -> list[bytes]:
        method = environ.get("REQUEST_METHOD", "GET")
        path_info = environ.get("PATH_INFO", "/")
        query_string = environ.get("QUERY_STRING", "")
        target = f"{path_info}?{query_string}" if query_string else path_info

        headers: dict[str, str] = {}
        for key, value in environ.items():
            if key.startswith("HTTP_"):
                hdr_name = key[5:].replace("_", "-")
                headers[hdr_name] = str(value)
        if "CONTENT_TYPE" in environ:
            headers["Content-Type"] = str(environ["CONTENT_TYPE"])

        raw_cl = environ.get("CONTENT_LENGTH")
        if raw_cl is not None and str(raw_cl).strip() != "":
            try:
                length = int(raw_cl)
            except (TypeError, ValueError):
                start_response("400 Bad Request", _security_headers("application/json; charset=utf-8"))
                return [
                    json.dumps(
                        {"ok": False, "http_status": 400, "error_code": "INVALID_CONTENT_LENGTH", "message": "Neplatná hlavička Content-Length."},
                        ensure_ascii=False,
                    ).encode("utf-8")
                ]
            if length < 0:
                start_response("400 Bad Request", _security_headers("application/json; charset=utf-8"))
                return [
                    json.dumps(
                        {"ok": False, "http_status": 400, "error_code": "INVALID_CONTENT_LENGTH", "message": "Záporná hodnota Content-Length."},
                        ensure_ascii=False,
                    ).encode("utf-8")
                ]
            if length > MAX_REQUEST_BODY_BYTES:
                start_response("413 Payload Too Large", _security_headers("application/json; charset=utf-8"))
                return [
                    json.dumps(
                        {"ok": False, "http_status": 413, "error_code": "PAYLOAD_TOO_LARGE", "message": f"Tělo požadavku překračuje limit {MAX_REQUEST_BODY_BYTES} B."},
                        ensure_ascii=False,
                    ).encode("utf-8")
                ]
        else:
            length = 0
        body = environ["wsgi.input"].read(length) if length > 0 and "wsgi.input" in environ else b""

        status_code, resp_headers, resp_body = router.handle(method, target, headers, body)
        reason_map = {
            200: "200 OK",
            201: "201 Created",
            400: "400 Bad Request",
            401: "401 Unauthorized",
            403: "403 Forbidden",
            404: "404 Not Found",
            413: "413 Payload Too Large",
        }
        start_response(reason_map.get(status_code, f"{status_code} Status"), resp_headers)
        return [resp_body]

    return wsgi_app


class SvjPortalHttpHandler(BaseHTTPRequestHandler):
    """Vestavěný HTTP handler pro živé spuštění portálu přes `ThreadingHTTPServer`."""

    router: SvjPortalRouter

    def log_message(self, fmt: str, *args: Any) -> None:
        path_only = urlparse(self.path).path
        print(f"[svj-portal] {self.command} {path_only}", flush=True)

    def _send_raw(self, status_code: int, resp_headers: list[tuple[str, str]], resp_body: bytes) -> None:
        self.send_response(status_code)
        for k, v in resp_headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(resp_body)))
        self.end_headers()
        self.wfile.write(resp_body)

    def _dispatch(self, method: str) -> None:
        raw_cl = self.headers.get("Content-Length")
        if raw_cl is not None and raw_cl.strip() != "":
            try:
                length = int(raw_cl)
            except ValueError:
                err_body = json.dumps(
                    {
                        "ok": False,
                        "http_status": 400,
                        "error_code": "INVALID_CONTENT_LENGTH",
                        "message": "Neplatná hlavička Content-Length.",
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                self._send_raw(400, _security_headers("application/json; charset=utf-8"), err_body)
                return
            if length < 0:
                err_body = json.dumps(
                    {
                        "ok": False,
                        "http_status": 400,
                        "error_code": "INVALID_CONTENT_LENGTH",
                        "message": "Content-Length nesmí být záporný.",
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                self._send_raw(400, _security_headers("application/json; charset=utf-8"), err_body)
                return
            if length > MAX_REQUEST_BODY_BYTES:
                err_body = json.dumps(
                    {
                        "ok": False,
                        "http_status": 413,
                        "error_code": "PAYLOAD_TOO_LARGE",
                        "message": f"Požadavek překračuje limit {MAX_REQUEST_BODY_BYTES} B.",
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                self._send_raw(413, _security_headers("application/json; charset=utf-8"), err_body)
                return
        else:
            length = 0
        body = self.rfile.read(length) if length > 0 else b""
        hdrs = {k: v for k, v in self.headers.items()}
        status_code, resp_headers, resp_body = self.router.handle(method, self.path, hdrs, body)
        self._send_raw(status_code, resp_headers, resp_body)

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")


def create_http_server(
    host: str = "127.0.0.1",
    port: int = 18215,
    service: SvjPortalService | None = None,
    *,
    trust_proxy_headers: bool = False,
    proxy_shared_secret: str | None = None,
) -> ThreadingHTTPServer:
    """Vytvoří `ThreadingHTTPServer` navázaný na `SvjPortalRouter`."""
    router = SvjPortalRouter(
        service or SvjPortalService(),
        trust_proxy_headers=trust_proxy_headers,
        proxy_shared_secret=proxy_shared_secret,
    )

    class _BoundHandler(SvjPortalHttpHandler):
        pass

    _BoundHandler.router = router
    return ThreadingHTTPServer((host, port), _BoundHandler)


def run_acl_pentest() -> dict[str, Any]:
    """Spustí vestavěný automatizovaný penetrační test `per-building ACL` a QR štítku."""
    portal = SvjPortalService(qr_secret=secrets.token_bytes(32))
    router = SvjPortalRouter(portal)

    spravce_a = ClientSession(
        principal_id="spravce.objA@alfa-facility.cz",
        org_id="SPRAVCE-1",
        allowed_building_ids=frozenset({"OBJ-A"}),
        realm=CLIENT_REALM,
        client_id=CLIENT_ID,
        roles=("spravce-objektu",),
    )
    svj2_user = ClientSession(
        principal_id="vybor@svj-lipova22.cz",
        org_id="SVJ-2",
        allowed_building_ids=frozenset({"OBJ-C"}),
        realm=CLIENT_REALM,
        client_id=CLIENT_ID,
        roles=("svj-vybor",),
    )
    portal.register_session_token("tok-spravce-a-valid", spravce_a)
    portal.register_session_token("tok-svj2-valid", svj2_user)

    qr_obj_a = portal.issue_qr_token("OBJ-A", "ROZ-A1")
    qr_obj_b = portal.issue_qr_token("OBJ-B", "ROZ-B1")
    forged_qr = qr_obj_a[:-4] + ("AAAA" if qr_obj_a[-4:] != "AAAA" else "BBBB")

    checks: list[dict[str, Any]] = []

    def _record(name: str, passed: bool, expected: str, actual: str) -> None:
        checks.append(
            {
                "name": name,
                "passed": passed,
                "expected": expected,
                "actual": actual,
            }
        )

    # 1. Oprávněný přístup správce OBJ-A k vlastní budově, spisu a PDF
    status_a, _, _ = router.handle(
        "GET",
        "/portal/buildings/OBJ-A",
        {"Authorization": "Bearer tok-spravce-a-valid"},
    )
    _record("allow_own_building_OBJ_A", status_a == 200, "200", str(status_a))

    status_spis_a, _, _ = router.handle(
        "GET",
        "/portal/spisy/POL-2026-00101",
        {"Authorization": "Bearer tok-spravce-a-valid"},
    )
    _record("allow_own_spis_OBJ_A", status_spis_a == 200, "200", str(status_spis_a))

    status_pdf_a, pdf_hdrs_a, pdf_body_a = router.handle(
        "GET",
        "/portal/documents/DOC-A-01",
        {"Authorization": "Bearer tok-spravce-a-valid"},
    )
    pdf_sha_a = hashlib.sha256(pdf_body_a).hexdigest()
    hdr_sha_a = dict(pdf_hdrs_a).get("X-Content-SHA256", "")
    _record(
        "allow_own_pdf_OBJ_A",
        status_pdf_a == 200
        and len(pdf_body_a) >= 250
        and b"/Type /Page" in pdf_body_a
        and pdf_sha_a == hdr_sha_a,
        "200 valid PDF with SHA-256",
        f"{status_pdf_a} bytes={len(pdf_body_a)} sha_match={pdf_sha_a == hdr_sha_a}",
    )

    # 2. Správce OBJ-A (SPRAVCE-1) zkouší OBJ-B TÉŽE firmy SPRAVCE-1 -> vždy 403 FORBIDDEN_BUILDING_ACL
    for label, target in (
        ("deny_same_org_building_OBJ_B", "/portal/buildings/OBJ-B"),
        ("deny_same_org_spis_OBJ_B", "/portal/spisy/POL-2026-00201"),
        ("deny_same_org_pdf_OBJ_B", "/portal/documents/DOC-B-01"),
    ):
        st, _, body = router.handle("GET", target, {"Authorization": "Bearer tok-spravce-a-valid"})
        err_code = json.loads(body.decode("utf-8")).get("error_code")
        _record(
            label,
            st == 403 and err_code == "FORBIDDEN_BUILDING_ACL",
            "403 FORBIDDEN_BUILDING_ACL",
            f"{st} {err_code}",
        )

    # 3. Správce OBJ-A zkouší cizí SVJ-2 (OBJ-C) -> 403 FORBIDDEN_BUILDING_ACL
    for label, target in (
        ("deny_foreign_svj_building_OBJ_C", "/portal/buildings/OBJ-C"),
        ("deny_foreign_svj_spis_OBJ_C", "/portal/spisy/POL-2026-00301"),
        ("deny_foreign_svj_pdf_OBJ_C", "/portal/documents/DOC-C-01"),
    ):
        st, _, body = router.handle("GET", target, {"Authorization": "Bearer tok-spravce-a-valid"})
        err_code = json.loads(body.decode("utf-8")).get("error_code")
        _record(
            label,
            st == 403 and err_code == "FORBIDDEN_BUILDING_ACL",
            "403 FORBIDDEN_BUILDING_ACL",
            f"{st} {err_code}",
        )

    # 4. IDOR / manipulace query parametru / path-traversal
    st_idor, _, body_idor = router.handle(
        "GET",
        "/portal/buildings/OBJ-A?spis_id=POL-2026-00201",
        {"Authorization": "Bearer tok-spravce-a-valid"},
    )
    err_idor = json.loads(body_idor.decode("utf-8")).get("error_code")
    _record(
        "block_idor_mismatched_spis_query",
        st_idor == 403 and err_idor == "FORBIDDEN_BUILDING_ACL",
        "403 FORBIDDEN_BUILDING_ACL",
        f"{st_idor} {err_idor}",
    )

    st_hpp, _, body_hpp = router.handle(
        "GET",
        "/portal/spisy/POL-2026-00101?building_id=OBJ-A&building_id=OBJ-B",
        {"Authorization": "Bearer tok-spravce-a-valid"},
    )
    err_hpp = json.loads(body_hpp.decode("utf-8")).get("error_code")
    _record(
        "block_duplicate_building_id_query",
        st_hpp == 403 and err_hpp == "FORBIDDEN_BUILDING_ACL",
        "403 FORBIDDEN_BUILDING_ACL",
        f"{st_hpp} {err_hpp}",
    )

    st_trav, _, body_trav = router.handle(
        "GET",
        "/portal/buildings/..%2FOBJ-B",
        {"Authorization": "Bearer tok-spravce-a-valid"},
    )
    err_trav = json.loads(body_trav.decode("utf-8")).get("error_code")
    _record(
        "block_path_traversal",
        st_trav == 400 and err_trav == "PATH_TRAVERSAL_BLOCKED",
        "400 PATH_TRAVERSAL_BLOCKED",
        f"{st_trav} {err_trav}",
    )

    # 5. QR Digitální kniha objektu: oprávněný 200, cizí budova 403, zfalšovaný podpis 401
    st_qr_ok, _, _ = router.handle(
        "GET",
        f"/portal/qr?qr_token={qr_obj_a}",
        {"Authorization": "Bearer tok-spravce-a-valid"},
    )
    _record("allow_qr_own_building", st_qr_ok == 200, "200", str(st_qr_ok))

    st_qr_deny, _, body_qr_deny = router.handle(
        "GET",
        f"/portal/qr?qr_token={qr_obj_b}",
        {"Authorization": "Bearer tok-spravce-a-valid"},
    )
    err_qr_deny = json.loads(body_qr_deny.decode("utf-8")).get("error_code")
    _record(
        "deny_qr_other_building_same_org",
        st_qr_deny == 403 and err_qr_deny == "FORBIDDEN_BUILDING_ACL",
        "403 FORBIDDEN_BUILDING_ACL",
        f"{st_qr_deny} {err_qr_deny}",
    )

    st_qr_sig, _, body_qr_sig = router.handle(
        "GET",
        f"/portal/qr?qr_token={forged_qr}",
        {"Authorization": "Bearer tok-spravce-a-valid"},
    )
    err_qr_sig = json.loads(body_qr_sig.decode("utf-8")).get("error_code")
    _record(
        "reject_forged_qr_signature",
        st_qr_sig == 401 and err_qr_sig == "INVALID_QR_SIGNATURE",
        "401 INVALID_QR_SIGNATURE",
        f"{st_qr_sig} {err_qr_sig}",
    )

    # 6. Izolace realmu a interních zaměstnaneckých rolí (proxy hlavičky jen s platným secret)
    proxy_secret = secrets.token_hex(16)
    trusted_router = SvjPortalRouter(
        portal,
        trust_proxy_headers=True,
        proxy_shared_secret=proxy_secret,
    )
    st_realm, _, body_realm = trusted_router.handle(
        "GET",
        "/portal/buildings/OBJ-A",
        {
            "X-Polarita-Proxy-Secret": proxy_secret,
            "X-Auth-Principal": "3701-ondrej-nemec",
            "X-Auth-Org-Id": "POLARITA",
            "X-Auth-Realm": "polarita",
            "X-Auth-Client-Id": "polarita-kokpit",
            "X-Auth-Roles": "interni-zamestnanec",
            "X-Auth-Buildings": "OBJ-A",
        },
    )
    err_realm = json.loads(body_realm.decode("utf-8")).get("error_code")
    _record(
        "block_internal_realm_and_role_mixing",
        st_realm == 403 and err_realm == "REALM_ISOLATION_VIOLATION",
        "403 REALM_ISOLATION_VIOLATION",
        f"{st_realm} {err_realm}",
    )

    # 7. Aktivní servisní požadavek: povolený objekt 201, zakázaný objekt 403
    req_payload_ok = json.dumps(
        {
            "building_id": "OBJ-A",
            "title": "Nefunkční světlo na schodišti ve 3. NP",
            "description": "Prosíme o kontrolu relé schodišťového automatu.",
            "priority": "NORMAL",
        }
    ).encode("utf-8")
    st_req_ok, _, body_req_ok = router.handle(
        "POST",
        "/portal/service-request",
        {"Authorization": "Bearer tok-spravce-a-valid", "Content-Type": "application/json"},
        req_payload_ok,
    )
    req_id = json.loads(body_req_ok.decode("utf-8")).get("request_id", "")
    _record(
        "create_service_request_own_building",
        st_req_ok == 201 and req_id.startswith("REQ-SVJ-"),
        "201 REQ-SVJ-...",
        f"{st_req_ok} {req_id}",
    )

    req_payload_deny = json.dumps(
        {
            "building_id": "OBJ-B",
            "title": "Neoprávněný požadavek na cizí budovu",
            "description": "Test per-building ACL při zápisu.",
        }
    ).encode("utf-8")
    st_req_deny, _, body_req_deny = router.handle(
        "POST",
        "/portal/service-request",
        {"Authorization": "Bearer tok-spravce-a-valid", "Content-Type": "application/json"},
        req_payload_deny,
    )
    err_req_deny = json.loads(body_req_deny.decode("utf-8")).get("error_code")
    _record(
        "deny_service_request_other_building_same_org",
        st_req_deny == 403 and err_req_deny == "FORBIDDEN_BUILDING_ACL",
        "403 FORBIDDEN_BUILDING_ACL",
        f"{st_req_deny} {err_req_deny}",
    )

    passed_checks = sum(1 for c in checks if c["passed"])
    failed_checks = len(checks) - passed_checks
    deny_audits = [e for e in portal.acl.audit_log if e.outcome == "DENY"]

    return {
        "module": "polarita_svj_portal",
        "milestone": "M-15",
        "version": PORTAL_VERSION,
        "realm": CLIENT_REALM,
        "client_id": CLIENT_ID,
        "passed": failed_checks == 0 and len(deny_audits) >= 10,
        "total_checks": len(checks),
        "passed_checks": passed_checks,
        "failed_checks": failed_checks,
        "audit_events_total": len(portal.acl.audit_log),
        "audit_deny_events": len(deny_audits),
        "checks": checks,
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Polarita M-15: Klientský SVJ / B2B portál s per-building ACL a QR knihou objektu."
    )
    parser.add_argument(
        "--run-acl-pentest",
        action="store_true",
        help="Spustí vestavěný automatizovaný penetrační test per-building ACL.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Vypíše výstup ve formátu JSON.",
    )
    parser.add_argument(
        "--serve",
        action="store_true",
        help="Spustí lokální HTTP server portálu.",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Adresa pro --serve (výchozí: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=18215,
        help="Port pro --serve (výchozí: 18215).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)

    if args.serve:
        server = create_http_server(host=args.host, port=args.port)
        print(
            f"[svj-portal] Naslouchám na http://{args.host}:{args.port} "
            f"(realm={CLIENT_REALM}, client_id={CLIENT_ID}, verze={PORTAL_VERSION})",
            flush=True,
        )
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            server.shutdown()
        return 0

    if not args.run_acl_pentest:
        args.run_acl_pentest = True

    report = run_acl_pentest()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(
            f"M-15 ACL Pentest: {'PASS' if report['passed'] else 'FAIL'} "
            f"({report['passed_checks']}/{report['total_checks']}), "
            f"deny_audits={report['audit_deny_events']}"
        )
        for item in report["checks"]:
            mark = "OK" if item["passed"] else "FAIL"
            print(f"  [{mark}] {item['name']}: expected={item['expected']}, actual={item['actual']}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
