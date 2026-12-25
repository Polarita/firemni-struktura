#!/usr/bin/env python3
"""Přísně Read-Only produkční most pro datovou schránku ISDS w9bbdva (POL-296).

Bezpečnostní záruky:
- Výchozí stav bez přihlašovacích údajů nebo při `isds_mode == "paused"` je `PAUSED`
  (nulový síťový provoz, bezpečný auditní záznam).
- Tvrdý Read-Only zámek: `IsdsReadOnlyClient.isds_send_executed = False`.
- Whitelist výhradně 5 read-only SOAP operací a 2 oficiálních ISDS domén (`ws1.czebox.cz`,
  `ws1.mojedatovaschranka.cz`), striktní vazba operace->endpoint (`CreateMessage` na `/DS/dz` blokována),
  zakázané přesměrování (`302`), striktní ochrana XML proti XXE přes Expat + UTF-8 (`<!DOCTYPE` / `<!ENTITY`),
  CaMeL sanitizace a 10letý atomický WORM `.zfo` archiv.
- Přihlašovací údaje jsou uloženy výhradně v OpenBao KV v2 (`test/data/stav-podatelny`,
  AppRole `isds-podatelna-bridge`) a nikdy se neukládají na disk ani do logů.
"""

from __future__ import annotations

import argparse
import base64
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from xml.parsers import expat
from xml.sax.saxutils import escape as xml_escape
from zoneinfo import ZoneInfo

DEFAULT_OPENBAO_BIN_DIR = "/srv/polarita/infra/openbao-test/bin"
DEFAULT_PG_VM = "postgres-test"
DEFAULT_ERP_DB = "db_erp_lhutnik"
DEFAULT_DATABOX_ID = "w9bbdva"
DEFAULT_ZFO_ARCHIVE_DIR = Path("/srv/polarita/data/legal-archive/test/datova-schranka-zfo-10let")
DEFAULT_STATE_FILE = Path("/var/lib/polarita-isds/heslo-stav.json")
DEFAULT_HTTP_TIMEOUT_S = 25.0
MAX_RESPONSE_BYTES = 25 * 1024 * 1024
PRAGUE_TZ = ZoneInfo("Europe/Prague")

ALLOWED_SOAP_OPERATIONS: frozenset[str] = frozenset({
    "GetListOfReceivedMessages",
    "SignedMessageDownload",
    "GetDeliveryInfo",
    "GetOwnerInfoFromLogin2",
    "GetPasswordInfo",
})

ALLOWED_OPERATION_PATHS: dict[str, str] = {
    "GetListOfReceivedMessages": "/DS/dx",
    "GetDeliveryInfo": "/DS/dx",
    "SignedMessageDownload": "/DS/dz",
    "GetOwnerInfoFromLogin2": "/DS/DsManage",
    "GetPasswordInfo": "/DS/DsManage",
}
ALLOWED_ISDS_HOSTS: dict[str, str] = {
    "czebox": "ws1.czebox.cz",
    "prod": "ws1.mojedatovaschranka.cz",
}
ALLOWED_ISDS_PATHS: frozenset[str] = frozenset({"/DS/dx", "/DS/df", "/DS/DsManage"})

_DATABOX_RE = re.compile(r"^[a-z0-9]{7}$")
_DM_ID_RE = re.compile(r"^[0-9A-Za-z_-]{1,32}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_WHITESPACE_RE = re.compile(r"\s+")
_INJECTION_RE = re.compile(
    r"(<script\b[^>]*>.*?</script>|<script\b[^>]*>|<iframe\b[^>]*>|<img\b[^>]*\bon\w+\s*=|"
    r"javascript\s*:|(?:ignore|disregard|forget)\s+(?:all\s+)?(?:previous|prior|above)\s+instructions?|"
    r"\[\[?system\]?\]?\s*:|system\s*:|<\|?system\|?>|\[/?inst\])",
    re.IGNORECASE | re.DOTALL,
)
_XXE_RE = re.compile(r"(?is)<!\s*(?:doctype|entity)\b")
_P1_LEGAL_RE = re.compile(
    r"(?i)(?:soud|exekutor|finan[čc]n[íi]\s+[úu][řr]ad|\bf[úu]\b|čoi|\bcoi\b|"
    r"[čc]esk[áa]\s+obchodn[íi]\s+inspekc|ti[čc]r|inspekc|v[ýy]zv[auye]|"
    r"rozhodnut[íi]|platebn[íi]\s+rozkaz|usnesen[íi]|pokut|p[řr]edvol[áa]n|"
    r"spr[áa]vn[íi]\s+[řr][íi]zen[íi])"
)
_CASE_ID_RE = re.compile(r"\b(POL-\d{4}-\d{5})\b", re.IGNORECASE)


class IsdsBridgeError(RuntimeError):
    """Obecná chyba ISDS read-only mostu."""


class IsdsSecurityError(IsdsBridgeError):
    """Porušení read-only, OpenBao, endpointového nebo XXE bezpečnostního zámku."""


class IsdsHttpError(IsdsBridgeError):
    """Chyba HTTP/SOAP komunikace s ISDS bránou."""

    def __init__(self, message: str, *, http_status: int | None = None) -> None:
        super().__init__(message)
        self.http_status = http_status


class IsdsXmlError(IsdsBridgeError):
    """Poškozená, XXE nebo neočekávaná SOAP XML odpověď."""


@dataclass(frozen=True)
class IsdsConfig:
    databox_id: str = DEFAULT_DATABOX_ID
    env_mode: str = "czebox"
    isds_mode: str = "paused"
    username: str = ""
    password: str = ""

    def has_credentials(self) -> bool:
        return bool(self.username.strip() and self.password)

    def __repr__(self) -> str:
        return (
            f"IsdsConfig(databox_id={self.databox_id!r}, env_mode={self.env_mode!r}, "
            f"isds_mode={self.isds_mode!r}, username={self.username!r}, password='[REDACTED]')"
        )


def redact_isds_secret(text: str, password: str = "", username: str = "") -> str:
    out = str(text or "")
    if not password:
        return out
    needles: list[str] = [password]
    json_esc = json.dumps(password, ensure_ascii=False)[1:-1]
    if json_esc and json_esc != password:
        needles.append(json_esc)
    for enc in (urllib.parse.quote(password, safe=""), urllib.parse.quote_plus(password)):
        if enc and enc != password:
            needles.append(enc)
    if username:
        basic_plain = f"{username}:{password}"
        needles.append(basic_plain)
        needles.append(json.dumps(basic_plain, ensure_ascii=False)[1:-1])
        basic = base64.b64encode(basic_plain.encode("utf-8")).decode("ascii")
        needles.append(basic)
        basic_no_pad = basic.rstrip("=")
        if basic_no_pad:
            needles.append(basic_no_pad)
    for needle in sorted({n for n in needles if n}, key=len, reverse=True):
        out = out.replace(needle, "[REDACTED]")
    return out


def _redact_obj(val: Any, password: str = "", username: str = "") -> Any:
    if isinstance(val, str):
        return redact_isds_secret(val, password, username)
    if isinstance(val, list):
        return [_redact_obj(v, password, username) for v in val]
    if isinstance(val, dict):
        return {k: _redact_obj(v, password, username) for k, v in val.items()}
    return val


def sanitize_isds_text(value: Any, *, max_len: int = 240) -> str:
    raw = "" if value is None else str(value)
    raw = _CONTROL_RE.sub(" ", raw)
    raw = _INJECTION_RE.sub(" [filtered] ", raw)
    raw = _WHITESPACE_RE.sub(" ", raw).strip()
    return raw[:max_len]


def detect_isds_camel(value: Any) -> bool:
    return bool(_INJECTION_RE.search("" if value is None else str(value)))


def validate_isds_endpoint(
    url: str,
    *,
    expected_env_mode: str | None = None,
    expected_operation: str | None = None,
) -> str:
    clean = str(url or "").strip()
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in clean):
        raise IsdsSecurityError("ISDS URL obsahuje nepovolené řídicí nebo bílé znaky.")
    parts = urllib.parse.urlsplit(clean)
    if parts.scheme.lower() != "https":
        raise IsdsSecurityError("ISDS komunikace smí používat výhradně HTTPS.")
    if parts.username or parts.password:
        raise IsdsSecurityError("ISDS URL nesmí obsahovat userinfo.")
    if parts.query or parts.fragment:
        raise IsdsSecurityError("ISDS URL nesmí obsahovat query parametry ani fragment.")
    if parts.port is not None and parts.port != 443:
        raise IsdsSecurityError("ISDS URL smí používat pouze výchozí TLS port 443.")
    host = (parts.hostname or "").lower()
    allowed_hosts = (
        {ALLOWED_ISDS_HOSTS[expected_env_mode]}
        if expected_env_mode in ALLOWED_ISDS_HOSTS
        else set(ALLOWED_ISDS_HOSTS.values())
    )
    if host not in allowed_hosts:
        raise IsdsSecurityError(f"Nepovolená ISDS doména: {host!r}")
    if ".." in parts.path:
        raise IsdsSecurityError(f"Nepovolená ISDS SOAP cesta: {parts.path!r}")
    if expected_operation is not None:
        if expected_operation not in ALLOWED_OPERATION_PATHS:
            raise IsdsSecurityError(f"Zakázaná ISDS SOAP operace: {expected_operation!r}")
        expected_path = ALLOWED_OPERATION_PATHS[expected_operation]
        if parts.path != expected_path:
            raise IsdsSecurityError(
                f"ISDS cesta {parts.path!r} neodpovídá operaci {expected_operation!r} ({expected_path!r})."
            )
    elif parts.path not in ALLOWED_ISDS_PATHS:
        raise IsdsSecurityError(
            f"Nepovolená ISDS SOAP cesta bez kontextu SignedMessageDownload: {parts.path!r}"
        )
    return clean


def build_isds_endpoint(env_mode: str, operation: str) -> str:
    if operation not in ALLOWED_SOAP_OPERATIONS or operation not in ALLOWED_OPERATION_PATHS:
        raise IsdsSecurityError(f"Zakázaná ISDS SOAP operace (pouze read-only): {operation!r}")
    env_clean = str(env_mode or "").strip().lower()
    if env_clean not in ALLOWED_ISDS_HOSTS:
        raise IsdsSecurityError(f"Neplatný režim ISDS prostředí: {env_clean!r}")
    host = ALLOWED_ISDS_HOSTS[env_clean]
    path = ALLOWED_OPERATION_PATHS[operation]
    return validate_isds_endpoint(
        f"https://{host}{path}",
        expected_env_mode=env_clean,
        expected_operation=operation,
    )


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Nikdy nenásleduje HTTP 3xx přesměrování — chrání Basic Auth hlavičku před únikem."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN201
        del req, fp, code, msg, headers, newurl
        return None


def _parse_iso_datetime(raw: str) -> datetime | None:
    txt = str(raw or "").strip()
    if not txt:
        return None
    if txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(txt)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=PRAGUE_TZ)
    return dt


def classify_isds_message(
    *,
    sender_name: str,
    annotation: str,
    ref_number: str,
    delivery_time: str | None,
) -> dict[str, Any]:
    """Určí prioritu, agenta, fikci doručení (+10 d) a zákonnou lhůtu zpracování."""
    combined = f"{sender_name}\n{annotation}\n{ref_number}"
    camel = detect_isds_camel(combined)
    is_p1 = bool(_P1_LEGAL_RE.search(combined))

    dt_delivery = _parse_iso_datetime(delivery_time or "") or datetime.now(timezone.utc)
    fikce_dt = dt_delivery + timedelta(days=10)
    if is_p1:
        priority = "P1"
        target_agent_id = "3501"
        deadline_dt = dt_delivery + timedelta(days=15)
    else:
        priority = "P2"
        target_agent_id = "3602"
        deadline_dt = dt_delivery + timedelta(days=30)

    case_match = _CASE_ID_RE.search(combined)
    case_id = case_match.group(1).upper() if case_match else ""

    return {
        "priority": priority,
        "target_agent_id": target_agent_id,
        "case_id": case_id,
        "fikce_doruceni_at": fikce_dt.isoformat(),
        "legal_deadline_at": deadline_dt.isoformat(),
        "camel_flagged": camel,
        "annotation_sanitized": sanitize_isds_text(annotation, max_len=240),
        "sender_name_sanitized": sanitize_isds_text(sender_name, max_len=140),
    }


def archive_zfo_atomic(
    archive_dir: Path,
    *,
    dm_id: str,
    zfo_bytes: bytes,
    delivery_time: str | None = None,
) -> tuple[str, str]:
    """Atomicky a WORM-idempotentně uloží podepsanou zprávu `.zfo` do 10letého archivu."""
    raw_dm = str(dm_id or "").strip()
    if not _DM_ID_RE.fullmatch(raw_dm):
        raise IsdsBridgeError(f"Neplatné dmID pro archivaci .zfo: {raw_dm!r}")
    if not zfo_bytes:
        raise IsdsBridgeError(f"Prázdný obsah .zfo pro zprávu {raw_dm}.")

    dt = _parse_iso_datetime(delivery_time or "") or datetime.now(timezone.utc)
    year_dir = archive_dir / f"{dt.year:04d}" / f"{dt.month:02d}"
    year_dir.mkdir(parents=True, exist_ok=True)
    target = year_dir / f"DM-{raw_dm}.zfo"
    digest = hashlib.sha256(zfo_bytes).hexdigest()

    if target.exists():
        existing_hash = hashlib.sha256(target.read_bytes()).hexdigest()
        if existing_hash != digest:
            raise IsdsSecurityError(
                f"WORM integrita: archivní soubor {target.name} již existuje s jiným SHA-256."
            )
        return str(target), existing_hash

    tmp = target.with_name(f".{target.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
    try:
        view = memoryview(zfo_bytes)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise IsdsBridgeError("Krátký zápis při ukládání .zfo.")
            view = view[written:]
        os.fsync(fd)
    except Exception:
        os.close(fd)
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        raise
    os.close(fd)

    try:
        os.link(str(tmp), str(target))
    except FileExistsError:
        tmp.unlink(missing_ok=True)
        existing_hash = hashlib.sha256(target.read_bytes()).hexdigest()
        if existing_hash != digest:
            raise IsdsSecurityError(
                f"WORM integrita: archivní soubor {target.name} již existuje s jiným SHA-256."
            )
        return str(target), existing_hash
    finally:
        tmp.unlink(missing_ok=True)

    os.chmod(target, 0o640)
    return str(target), digest


def sync_isds_expiry_state_file(
    exp_date_raw: str,
    *,
    databox_id: str = DEFAULT_DATABOX_ID,
    state_file: Path = DEFAULT_STATE_FILE,
) -> bool:
    """Synchronizuje datum expirace hesla z ISDS `GetPasswordInfo` do hlídacího souboru M-09."""
    parsed = _parse_iso_datetime(exp_date_raw)
    if parsed is None:
        raw_d = str(exp_date_raw or "").strip()[:10]
        try:
            exp_d = date.fromisoformat(raw_d)
        except ValueError:
            return False
    else:
        exp_d = parsed.astimezone(PRAGUE_TZ).date()

    current: dict[str, Any] = {}
    if state_file.is_file():
        try:
            loaded = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                current = loaded
        except Exception:
            current = {}

    if str(current.get("password_expires_at") or "") == exp_d.isoformat():
        return False

    today_d = datetime.now(PRAGUE_TZ).date()
    updated = {
        "databox_id": databox_id,
        "password_changed_at": today_d.isoformat(),
        "password_expires_at": exp_d.isoformat(),
        "max_age_days": int(current.get("max_age_days") or 90),
        "alert_14_at": None,
        "alert_7_at": None,
        "alert_exp_at": None,
    }
    state_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_file.with_name(f".{state_file.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(updated, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, state_file)
    return True


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _find_child_text(elem: ET.Element, name: str) -> str:
    for child in elem.iter():
        if _local_tag(child.tag) == name and child.text:
            return child.text.strip()
    return ""


def _safe_parse_xml(raw_xml: bytes) -> ET.Element:
    if not raw_xml or not raw_xml.strip():
        raise IsdsXmlError("Prázdná SOAP XML odpověď z ISDS.")
    if raw_xml.startswith((b"\xff\xfe", b"\xfe\xff", b"\x00")):
        raise IsdsSecurityError("XML odpověď má nepovolené UTF-16/UTF-32 kódování (XXE ochrana).")
    try:
        utf8_text = raw_xml.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise IsdsSecurityError(f"XML odpověď není platné UTF-8 (XXE ochrana): {exc}") from exc
    if _XXE_RE.search(utf8_text):
        raise IsdsSecurityError("XML odpověď obsahuje zakázanou deklaraci DOCTYPE / ENTITY (XXE ochrana).")

    parser = expat.ParserCreate()
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)

    def _forbid_xxe(*_args: Any, **_kwargs: Any) -> None:
        raise IsdsSecurityError("XML odpověď obsahuje zakázanou deklaraci DOCTYPE / ENTITY (XXE ochrana).")

    parser.StartDoctypeDeclHandler = _forbid_xxe
    parser.EntityDeclHandler = _forbid_xxe
    parser.UnparsedEntityDeclHandler = _forbid_xxe
    parser.NotationDeclHandler = _forbid_xxe
    parser.ExternalEntityRefHandler = _forbid_xxe
    try:
        parser.Parse(raw_xml, True)
    except IsdsSecurityError:
        raise
    except expat.ExpatError as exc:
        raise IsdsXmlError(f"Neplatné SOAP XML z ISDS: {exc}") from exc

    try:
        return ET.fromstring(raw_xml)
    except ET.ParseError as exc:
        raise IsdsXmlError(f"Neplatné SOAP XML z ISDS: {exc}") from exc


def build_soap_envelope(operation: str, body_xml: str) -> bytes:
    if operation not in ALLOWED_SOAP_OPERATIONS:
        raise IsdsSecurityError(f"Zakázaná ISDS SOAP operace: {operation!r}")
    envelope = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" '
        'xmlns:v20="http://isds.czechpoint.cz/v20">'
        "<soapenv:Header/>"
        f"<soapenv:Body>{body_xml}</soapenv:Body>"
        "</soapenv:Envelope>"
    )
    envelope_bytes = envelope.encode("utf-8")
    parsed = _safe_parse_xml(envelope_bytes)
    bodies = [el for el in parsed if _local_tag(el.tag) == "Body"]
    if len(bodies) != 1 or len(bodies[0]) != 1 or _local_tag(bodies[0][0].tag) != operation:
        raise IsdsSecurityError(f"SOAP tělo neodpovídá povolené operaci {operation!r}.")
    return envelope_bytes


def parse_list_received_messages_xml(raw_xml: bytes) -> list[dict[str, str]]:
    root = _safe_parse_xml(raw_xml)
    out: list[dict[str, str]] = []
    for elem in root.iter():
        if _local_tag(elem.tag) == "dmRecord":
            dm_id = _find_child_text(elem, "dmID")
            if not dm_id:
                continue
            if not _DM_ID_RE.fullmatch(dm_id):
                raise IsdsXmlError(f"Neplatné dmID v SOAP odpovědi ISDS: {dm_id!r}")
            out.append({
                "dm_id": dm_id,
                "sender_id": _find_child_text(elem, "dbIDSender"),
                "sender_name": _find_child_text(elem, "dmSender"),
                "annotation": _find_child_text(elem, "dmAnnotation"),
                "ref_number": _find_child_text(elem, "dmSenderRefNumber"),
                "delivery_time": _find_child_text(elem, "dmDeliveryTime"),
                "acceptance_time": _find_child_text(elem, "dmAcceptanceTime"),
                "message_status": _find_child_text(elem, "dmMessageStatus"),
            })
    return out


def parse_signed_message_download_xml(raw_xml: bytes) -> dict[str, Any]:
    root = _safe_parse_xml(raw_xml)
    sig_b64 = _find_child_text(root, "dmSignature")
    if not sig_b64:
        raise IsdsXmlError("V odpovědi SignedMessageDownload chybí <dmSignature>.")
    try:
        zfo_bytes = base64.b64decode(re.sub(r"\s+", "", sig_b64), validate=True)
    except Exception as exc:
        raise IsdsXmlError(f"Neplatný base64 obsah <dmSignature>: {exc}") from exc
    att_names: list[str] = []
    for elem in root.iter():
        if _local_tag(elem.tag) == "dmFile":
            descr = str(elem.attrib.get("dmFileDescr") or "").strip()
            if descr:
                att_names.append(sanitize_isds_text(descr, max_len=140))
    return {"zfo_bytes": zfo_bytes, "attachment_names": att_names}


def parse_password_info_xml(raw_xml: bytes) -> str:
    root = _safe_parse_xml(raw_xml)
    return _find_child_text(root, "pswExpDate")


def parse_owner_info_xml(raw_xml: bytes) -> dict[str, str]:
    root = _safe_parse_xml(raw_xml)
    return {
        "databox_id": _find_child_text(root, "dbID"),
        "firm_name": _find_child_text(root, "firmName"),
        "ico": _find_child_text(root, "ic"),
    }


class IsdsReadOnlyClient:
    """Přísně read-only HTTPS/SOAP klient pro český ISDS (nikdy neodesílá ani nemaže)."""

    isds_send_executed = False

    def __init__(
        self,
        *,
        opener: Any = None,
        timeout_s: float = DEFAULT_HTTP_TIMEOUT_S,
    ) -> None:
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

    def _call_soap(self, config: IsdsConfig, operation: str, body_xml: str) -> tuple[int, bytes]:
        if self.isds_send_executed:
            raise IsdsSecurityError("Read-only ISDS klient nesmí nikdy odeslat zprávu.")
        if operation not in ALLOWED_SOAP_OPERATIONS:
            raise IsdsSecurityError(f"Zakázaná ISDS operace: {operation!r}")
        if not config.has_credentials():
            raise IsdsSecurityError("Chybí přihlašovací údaje ISDS v OpenBao.")

        url = build_isds_endpoint(config.env_mode, operation)
        payload = build_soap_envelope(operation, body_xml)
        basic_raw = f"{config.username}:{config.password}".encode("utf-8")
        auth_hdr = "Basic " + base64.b64encode(basic_raw).decode("ascii")
        req = urllib.request.Request(
            url,
            data=payload,
            method="POST",
            headers={
                "Content-Type": "text/xml; charset=utf-8",
                "SOAPAction": f'"http://isds.czechpoint.cz/v20/{operation}"',
                "Authorization": auth_hdr,
                "User-Agent": "Polarita-ISDS-ReadOnly/5.7",
            },
        )
        try:
            with self._opener.open(req, timeout=self.timeout_s) as resp:
                status = int(getattr(resp, "status", 200))
                if 300 <= status < 400:
                    raise IsdsSecurityError(f"HTTP přesměrování ({status}) v ISDS je zakázáno.")
                raw = resp.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            try:
                code = int(exc.code)
                if 300 <= code < 400:
                    raise IsdsSecurityError(f"HTTP přesměrování ({code}) v ISDS je zakázáno.") from exc
                safe_msg = redact_isds_secret(str(exc), config.password, config.username)
                raise IsdsHttpError(f"ISDS HTTP {code}: {safe_msg}", http_status=code) from exc
            finally:
                exc.close()
        except IsdsSecurityError:
            raise
        except Exception as exc:
            safe_msg = redact_isds_secret(str(exc), config.password, config.username)
            raise IsdsHttpError(f"ISDS síťová chyba: {safe_msg}", http_status=None) from exc

        if len(raw) > MAX_RESPONSE_BYTES:
            raise IsdsHttpError("ISDS odpověď přesáhla limit 25 MiB.", http_status=status)
        return status, raw

    def get_list_of_received_messages(
        self,
        config: IsdsConfig,
        *,
        from_dt: datetime,
        to_dt: datetime,
        limit: int = 200,
    ) -> tuple[int, list[dict[str, str]]]:
        body = (
            "<v20:GetListOfReceivedMessages>"
            f"<v20:dmFromTime>{xml_escape(from_dt.isoformat())}</v20:dmFromTime>"
            f"<v20:dmToTime>{xml_escape(to_dt.isoformat())}</v20:dmToTime>"
            "<v20:dmStatusFilter>-1</v20:dmStatusFilter>"
            "<v20:dmOffset>1</v20:dmOffset>"
            f"<v20:dmLimit>{int(limit)}</v20:dmLimit>"
            "</v20:GetListOfReceivedMessages>"
        )
        status, raw = self._call_soap(config, "GetListOfReceivedMessages", body)
        return status, parse_list_received_messages_xml(raw)

    def signed_message_download(self, config: IsdsConfig, *, dm_id: str) -> dict[str, Any]:
        clean_dm = str(dm_id or "").strip()
        if not _DM_ID_RE.fullmatch(clean_dm):
            raise IsdsBridgeError("Neplatné dmID pro SignedMessageDownload.")
        body = f"<v20:SignedMessageDownload><v20:dmID>{xml_escape(clean_dm)}</v20:dmID></v20:SignedMessageDownload>"
        _status, raw = self._call_soap(config, "SignedMessageDownload", body)
        return parse_signed_message_download_xml(raw)

    def get_password_info(self, config: IsdsConfig) -> str:
        body = "<v20:GetPasswordInfo/>"
        _status, raw = self._call_soap(config, "GetPasswordInfo", body)
        return parse_password_info_xml(raw)

    def get_owner_info(self, config: IsdsConfig) -> dict[str, str]:
        body = "<v20:GetOwnerInfoFromLogin2/>"
        _status, raw = self._call_soap(config, "GetOwnerInfoFromLogin2", body)
        return parse_owner_info_xml(raw)


def load_isds_config_from_openbao(bin_dir: str = DEFAULT_OPENBAO_BIN_DIR) -> IsdsConfig:
    """Načte konfiguraci ISDS výhradně do RAM z OpenBao (`test/data/stav-podatelny`)."""
    if bin_dir not in sys.path:
        sys.path.insert(0, bin_dir)
    import pristupy as p  # type: ignore

    if (p.WORK / "uzamceno").exists() or not (p.VAULT / "inicializovano").exists():
        raise IsdsSecurityError("OpenBao trezor není odemčený a inicializovaný.")

    p.HTTP = p.build_opener(
        p.ProxyHandler({}),
        p.HTTPSHandler(context=ssl.create_default_context(cafile=str(p.WORK / "ca.crt"))),
    )
    manager = p.login(p.recover("bao-sprava"))
    try:
        with p.relace(p.credentials("isds-podatelna-bridge", manager)) as tok:
            res = p.request("GET", "test/data/stav-podatelny", None, tok)
            data = (res.get("data") or {}).get("data") or {}
    finally:
        try:
            p.request("POST", "auth/token/revoke-self", {}, manager)
        except Exception:
            pass

    databox_id = str(data.get("isds_databox_id") or DEFAULT_DATABOX_ID).strip().lower()
    if not _DATABOX_RE.fullmatch(databox_id):
        databox_id = DEFAULT_DATABOX_ID
    env_mode = str(data.get("isds_env") or "czebox").strip().lower()
    if env_mode not in ALLOWED_ISDS_HOSTS:
        env_mode = "czebox"
    isds_mode = str(data.get("isds_mode") or "paused").strip().lower()
    if isds_mode not in {"paused", "active_readonly"}:
        isds_mode = "paused"
    username = str(data.get("isds_username") or "").strip()
    password = str(data.get("isds_password") or "")
    if not username or not password:
        isds_mode = "paused"
    return IsdsConfig(
        databox_id=databox_id,
        env_mode=env_mode,
        isds_mode=isds_mode,
        username=username,
        password=password,
    )


def store_isds_credentials_to_openbao(
    payload: Mapping[str, Any],
    *,
    bin_dir: str = DEFAULT_OPENBAO_BIN_DIR,
) -> dict[str, Any]:
    """Uloží přihlašovací údaje pověřené osoby ISDS do OpenBao (`test/data/stav-podatelny`), zachová `vzorek`."""
    if not isinstance(payload, Mapping):
        raise ValueError("Vstupní payload musí být JSON objekt.")
    databox_id = str(payload.get("databox_id") or DEFAULT_DATABOX_ID).strip().lower()
    if not _DATABOX_RE.fullmatch(databox_id):
        raise ValueError("Neplatné ID datové schránky (očekáváno 7 znaků a-z0-9, např. w9bbdva).")
    env_mode = str(payload.get("env_mode") or "czebox").strip().lower()
    if env_mode not in ALLOWED_ISDS_HOSTS:
        raise ValueError("env_mode musí být 'czebox' nebo 'prod'.")
    isds_mode = str(payload.get("isds_mode") or "paused").strip().lower()
    if isds_mode not in {"paused", "active_readonly"}:
        raise ValueError("isds_mode musí být 'paused' nebo 'active_readonly'.")
    username = str(payload.get("username") or "").strip()
    password = str(payload.get("password") or "")
    if not username or ":" in username or _CONTROL_RE.search(username):
        raise ValueError("Neplatné přihlašovací jméno ISDS pověřené osoby (nesmí obsahovat ':' ani řídicí znaky).")
    if not password or _CONTROL_RE.search(password):
        raise ValueError("Neplatné heslo ISDS pověřené osoby.")

    if bin_dir not in sys.path:
        sys.path.insert(0, bin_dir)
    import pristupy as p  # type: ignore

    if (p.WORK / "uzamceno").exists() or not (p.VAULT / "inicializovano").exists():
        raise IsdsSecurityError("OpenBao trezor není odemčený a inicializovaný.")

    p.HTTP = p.build_opener(
        p.ProxyHandler({}),
        p.HTTPSHandler(context=ssl.create_default_context(cafile=str(p.WORK / "ca.crt"))),
    )
    manager = p.login(p.recover("bao-sprava"))
    try:
        with p.relace(p.credentials("isds-podatelna-bridge", manager)) as tok:
            cur = p.request("GET", "test/data/stav-podatelny", None, tok)
            cur_data = dict(((cur.get("data") or {}).get("data")) or {})
            cur_ver = ((cur.get("data") or {}).get("metadata") or {}).get("version")
        if not cur_data.get("vzorek"):
            raise IsdsSecurityError("V OpenBao test/data/stav-podatelny chybí 'vzorek'!")
        merged = dict(cur_data)
        merged.update({
            "isds_databox_id": databox_id,
            "isds_env": env_mode,
            "isds_mode": isds_mode,
            "isds_username": username,
            "isds_password": password,
            "isds_stored_at": datetime.now(timezone.utc).isoformat(),
        })
        write_body: dict[str, Any] = {"data": merged}
        if cur_ver is not None:
            write_body["options"] = {"cas": int(cur_ver)}
        p.request("POST", "test/data/stav-podatelny", write_body, manager)
        with p.relace(p.credentials("isds-podatelna-bridge", manager)) as verify_tok:
            ver = p.request("GET", "test/data/stav-podatelny", None, verify_tok)
            meta = (ver.get("data") or {}).get("metadata") or {}
    finally:
        try:
            p.request("POST", "auth/token/revoke-self", {}, manager)
        except Exception:
            pass

    return {
        "ok": True,
        "databox_id": databox_id,
        "env_mode": env_mode,
        "isds_mode": isds_mode,
        "openbao_version": meta.get("version"),
    }


def set_isds_mode_in_openbao(mode: str, *, bin_dir: str = DEFAULT_OPENBAO_BIN_DIR) -> dict[str, Any]:
    clean_mode = str(mode or "").strip().lower()
    if clean_mode not in {"paused", "active_readonly"}:
        raise ValueError("Režim musí být 'paused' nebo 'active_readonly'.")
    if bin_dir not in sys.path:
        sys.path.insert(0, bin_dir)
    import pristupy as p  # type: ignore

    if (p.WORK / "uzamceno").exists() or not (p.VAULT / "inicializovano").exists():
        raise IsdsSecurityError("OpenBao trezor není odemčený a inicializovaný.")

    p.HTTP = p.build_opener(
        p.ProxyHandler({}),
        p.HTTPSHandler(context=ssl.create_default_context(cafile=str(p.WORK / "ca.crt"))),
    )
    manager = p.login(p.recover("bao-sprava"))
    try:
        with p.relace(p.credentials("isds-podatelna-bridge", manager)) as tok:
            cur = p.request("GET", "test/data/stav-podatelny", None, tok)
            cur_data = dict(((cur.get("data") or {}).get("data")) or {})
            cur_ver = ((cur.get("data") or {}).get("metadata") or {}).get("version")
        if clean_mode == "active_readonly" and not (
            str(cur_data.get("isds_username") or "").strip() and str(cur_data.get("isds_password") or "")
        ):
            raise IsdsBridgeError("Nelze aktivovat active_readonly bez uložených přihlašovacích údajů ISDS.")
        merged = dict(cur_data)
        merged["isds_mode"] = clean_mode
        merged["isds_mode_updated_at"] = datetime.now(timezone.utc).isoformat()
        write_body: dict[str, Any] = {"data": merged}
        if cur_ver is not None:
            write_body["options"] = {"cas": int(cur_ver)}
        p.request("POST", "test/data/stav-podatelny", write_body, manager)
    finally:
        try:
            p.request("POST", "auth/token/revoke-self", {}, manager)
        except Exception:
            pass
    return {"ok": True, "isds_mode": clean_mode}


def _sql_lit(val: Any) -> str:
    s = "" if val is None else str(val)
    if "\x00" in s:
        raise ValueError("NUL byte není v SQL hodnotě povolen.")
    return "'" + s.replace("'", "''") + "'"


class InMemoryIsdsStore:
    """In-memory úložiště pro deterministické jednotkové testy."""

    def __init__(self) -> None:
        self.messages: dict[tuple[str, str], dict[str, Any]] = {}
        self.runs: list[dict[str, Any]] = []

    def has_message(self, databox_id: str, dm_id: str) -> bool:
        return (databox_id, dm_id) in self.messages

    def apply_message_record(self, rec: Mapping[str, Any]) -> bool:
        key = (str(rec["databox_id"]), str(rec["dm_id"]))
        if key in self.messages:
            return False
        self.messages[key] = dict(rec)
        return True

    def record_sync_run(self, run: Mapping[str, Any]) -> None:
        self.runs.append(dict(run))


class PgIsdsStore:
    """PostgreSQL perzistence proti `db_erp_lhutnik` (`polarita_isds.*`)."""

    def __init__(self, *, pg_vm: str = DEFAULT_PG_VM, database: str = DEFAULT_ERP_DB, timeout: int = 30) -> None:
        self.pg_vm = pg_vm
        self.database = database
        self.timeout = timeout

    def _run_psql(self, sql: str) -> str:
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
            self.database,
        ]
        done = subprocess.run(cmd, input=sql, capture_output=True, text=True, timeout=self.timeout, check=False)
        if done.returncode != 0:
            detail = (done.stderr or done.stdout or f"rc={done.returncode}").strip()
            raise IsdsBridgeError(f"PostgreSQL dotaz ({self.database}) selhal: {detail}")
        return done.stdout.strip()

    def has_message(self, databox_id: str, dm_id: str) -> bool:
        out = self._run_psql(
            "SELECT EXISTS(SELECT 1 FROM polarita_isds.isds_zprava "
            f"WHERE databox_id = {_sql_lit(databox_id)} AND dm_id = {_sql_lit(dm_id)})::text;"
        )
        return out.strip() == "t"

    def apply_message_record(self, rec: Mapping[str, Any]) -> bool:
        att_b64 = base64.b64encode(json.dumps(list(rec.get("attachment_names") or []), ensure_ascii=False).encode("utf-8")).decode("ascii")
        deliv = f"{_sql_lit(rec['delivery_time'])}::timestamptz" if rec.get("delivery_time") else "NULL"
        accept = f"{_sql_lit(rec['acceptance_time'])}::timestamptz" if rec.get("acceptance_time") else "NULL"
        fikce = f"{_sql_lit(rec['fikce_doruceni_at'])}::timestamptz" if rec.get("fikce_doruceni_at") else "NULL"
        deadline = f"{_sql_lit(rec['legal_deadline_at'])}::timestamptz" if rec.get("legal_deadline_at") else "NULL"
        sql = (
            "BEGIN;\n"
            "CREATE TEMP TABLE _isds_ins_res (inserted BOOLEAN NOT NULL) ON COMMIT DROP;\n"
            "DO $$\n"
            "DECLARE v_id BIGINT;\n"
            "BEGIN\n"
            "  INSERT INTO polarita_isds.isds_zprava (\n"
            "    databox_id, dm_id, env_mode, sender_id, sender_name, annotation_sanitized, ref_number,\n"
            "    delivery_time, acceptance_time, fikce_doruceni_at, legal_deadline_at,\n"
            "    priority, target_agent_id, case_id, zfo_path, zfo_sha256, attachment_names, camel_flagged, status\n"
            "  ) VALUES (\n"
            f"    {_sql_lit(rec['databox_id'])}, {_sql_lit(rec['dm_id'])}, {_sql_lit(rec['env_mode'])}, "
            f"{_sql_lit(rec.get('sender_id') or '')}, {_sql_lit(rec.get('sender_name') or '')}, "
            f"{_sql_lit(rec.get('annotation_sanitized') or '')}, {_sql_lit(rec.get('ref_number') or '')}, "
            f"{deliv}, {accept}, {fikce}, {deadline}, "
            f"{_sql_lit(rec.get('priority') or 'P2')}, {_sql_lit(rec.get('target_agent_id') or '3602')}, "
            f"{_sql_lit(rec.get('case_id') or '')}, {_sql_lit(rec.get('zfo_path') or '')}, "
            f"{_sql_lit(rec.get('zfo_sha256') or '')}, "
            f"convert_from(decode({_sql_lit(att_b64)}, 'base64'), 'UTF8')::jsonb, "
            f"{'TRUE' if rec.get('camel_flagged') else 'FALSE'}, {_sql_lit(rec.get('status') or 'prijata')}\n"
            "  )\n"
            "  ON CONFLICT (databox_id, dm_id) DO NOTHING\n"
            "  RETURNING id INTO v_id;\n"
            "  INSERT INTO _isds_ins_res (inserted) VALUES (v_id IS NOT NULL);\n"
            "END $$;\n"
            "SELECT inserted::text FROM _isds_ins_res LIMIT 1;\n"
            "COMMIT;"
        )
        out = self._run_psql(sql)
        return out.strip().lower().splitlines()[-1] in {"t", "true"} if out.strip() else False

    def record_sync_run(self, run: Mapping[str, Any]) -> None:
        http_st = "NULL" if run.get("http_status") is None else str(int(run["http_status"]))
        self._run_psql(
            "INSERT INTO polarita_isds.isds_sync_beh ("
            "  run_id, started_at, finished_at, databox_id, env_mode, isds_mode, "
            "  http_status, messages_listed, messages_new, zfo_archived, status, error_sanitized"
            ") VALUES ("
            f"  {_sql_lit(run['run_id'])}::uuid, {_sql_lit(run['started_at'])}::timestamptz, "
            f"  {_sql_lit(run['finished_at'])}::timestamptz, {_sql_lit(run['databox_id'])}, "
            f"  {_sql_lit(run['env_mode'])}, {_sql_lit(run['isds_mode'])}, {http_st}, "
            f"  {int(run.get('messages_listed') or 0)}, {int(run.get('messages_new') or 0)}, "
            f"  {int(run.get('zfo_archived') or 0)}, {_sql_lit(run['status'])}, {_sql_lit(run.get('error_sanitized') or '')}"
            ");"
        )


def run_sync(
    config: IsdsConfig,
    *,
    client: IsdsReadOnlyClient,
    store: InMemoryIsdsStore | PgIsdsStore,
    archive_dir: Path = DEFAULT_ZFO_ARCHIVE_DIR,
    state_file: Path = DEFAULT_STATE_FILE,
    days: int = 30,
    dry_run: bool = False,
    now_dt: datetime | None = None,
) -> dict[str, Any]:
    """Provede read-only synchronizaci ISDS (nebo čistý PAUSED běh bez síťového provozu)."""
    started = now_dt or datetime.now(timezone.utc)
    run_id = str(uuid.uuid4())

    if not config.has_credentials():
        finished = datetime.now(timezone.utc)
        run_rec = {
            "run_id": run_id,
            "started_at": started.isoformat(),
            "finished_at": finished.isoformat(),
            "databox_id": config.databox_id,
            "env_mode": config.env_mode,
            "isds_mode": "paused",
            "http_status": None,
            "messages_listed": 0,
            "messages_new": 0,
            "zfo_archived": 0,
            "status": "PAUSED_NO_CREDENTIALS",
            "error_sanitized": "",
        }
        if not dry_run:
            store.record_sync_run(run_rec)
        return {
            "ok": True,
            "run_id": run_id,
            "status": "PAUSED_NO_CREDENTIALS",
            "databox_id": config.databox_id,
            "env_mode": config.env_mode,
            "isds_mode": "paused",
            "isds_send_executed": bool(client.isds_send_executed),
            "messages_listed": 0,
            "messages_new": 0,
            "zfo_archived": 0,
        }

    if config.isds_mode != "active_readonly":
        finished = datetime.now(timezone.utc)
        run_rec = {
            "run_id": run_id,
            "started_at": started.isoformat(),
            "finished_at": finished.isoformat(),
            "databox_id": config.databox_id,
            "env_mode": config.env_mode,
            "isds_mode": config.isds_mode,
            "http_status": None,
            "messages_listed": 0,
            "messages_new": 0,
            "zfo_archived": 0,
            "status": "PAUSED_BY_POLICY",
            "error_sanitized": "",
        }
        if not dry_run:
            store.record_sync_run(run_rec)
        return {
            "ok": True,
            "run_id": run_id,
            "status": "PAUSED_BY_POLICY",
            "databox_id": config.databox_id,
            "env_mode": config.env_mode,
            "isds_mode": config.isds_mode,
            "isds_send_executed": bool(client.isds_send_executed),
            "messages_listed": 0,
            "messages_new": 0,
            "zfo_archived": 0,
        }

    to_dt = started
    from_dt = started - timedelta(days=max(1, int(days)))
    http_status: int | None = None
    messages_listed = 0
    messages_new = 0
    zfo_archived = 0
    status = "OK"
    err_sanitized = ""

    try:
        http_status, records = client.get_list_of_received_messages(config, from_dt=from_dt, to_dt=to_dt)
        messages_listed = len(records)

        for item in records:
            dm_id = item["dm_id"]
            if store.has_message(config.databox_id, dm_id):
                continue

            classified = classify_isds_message(
                sender_name=item.get("sender_name") or "",
                annotation=item.get("annotation") or "",
                ref_number=item.get("ref_number") or "",
                delivery_time=item.get("delivery_time") or None,
            )

            zfo_path = ""
            zfo_sha256 = ""
            att_names: list[str] = []
            if not dry_run:
                dl = client.signed_message_download(config, dm_id=dm_id)
                att_names = list(dl.get("attachment_names") or [])
                zfo_path, zfo_sha256 = archive_zfo_atomic(
                    archive_dir,
                    dm_id=dm_id,
                    zfo_bytes=dl["zfo_bytes"],
                    delivery_time=item.get("delivery_time") or None,
                )
                zfo_archived += 1

            msg_rec = {
                "databox_id": config.databox_id,
                "dm_id": dm_id,
                "env_mode": config.env_mode,
                "sender_id": sanitize_isds_text(item.get("sender_id") or "", max_len=32),
                "sender_name": classified["sender_name_sanitized"],
                "annotation_sanitized": classified["annotation_sanitized"],
                "ref_number": sanitize_isds_text(item.get("ref_number") or "", max_len=96),
                "delivery_time": item.get("delivery_time") or None,
                "acceptance_time": item.get("acceptance_time") or None,
                "fikce_doruceni_at": classified["fikce_doruceni_at"],
                "legal_deadline_at": classified["legal_deadline_at"],
                "priority": classified["priority"],
                "target_agent_id": classified["target_agent_id"],
                "case_id": classified["case_id"],
                "zfo_path": zfo_path,
                "zfo_sha256": zfo_sha256,
                "attachment_names": att_names,
                "camel_flagged": classified["camel_flagged"],
                "status": "archivovana" if zfo_path else "prijata",
            }
            if not dry_run:
                if store.apply_message_record(msg_rec):
                    messages_new += 1
            else:
                messages_new += 1

        try:
            exp_raw = client.get_password_info(config)
            if exp_raw and not dry_run:
                sync_isds_expiry_state_file(exp_raw, databox_id=config.databox_id, state_file=state_file)
        except IsdsSecurityError:
            raise
        except Exception:
            pass
    except IsdsSecurityError as exc:
        status = "SECURITY_ERROR"
        err_sanitized = redact_isds_secret(str(exc), config.password, config.username)[:300]
    except IsdsHttpError as exc:
        http_status = exc.http_status
        status = "AUTH_ERROR" if exc.http_status == 401 else "HTTP_ERROR"
        err_sanitized = redact_isds_secret(str(exc), config.password, config.username)[:300]
    except IsdsXmlError as exc:
        status = "XML_ERROR"
        err_sanitized = redact_isds_secret(str(exc), config.password, config.username)[:300]
    except Exception as exc:
        status = "ERROR"
        err_sanitized = redact_isds_secret(str(exc), config.password, config.username)[:300]

    finished = datetime.now(timezone.utc)
    if not dry_run:
        store.record_sync_run({
            "run_id": run_id,
            "started_at": started.isoformat(),
            "finished_at": finished.isoformat(),
            "databox_id": config.databox_id,
            "env_mode": config.env_mode,
            "isds_mode": config.isds_mode,
            "http_status": http_status,
            "messages_listed": messages_listed,
            "messages_new": messages_new,
            "zfo_archived": zfo_archived,
            "status": status,
            "error_sanitized": err_sanitized,
        })

    return {
        "ok": status == "OK",
        "run_id": run_id,
        "status": status,
        "http_status": http_status,
        "databox_id": config.databox_id,
        "env_mode": config.env_mode,
        "isds_mode": config.isds_mode,
        "isds_send_executed": bool(client.isds_send_executed),
        "messages_listed": messages_listed,
        "messages_new": messages_new,
        "zfo_archived": zfo_archived,
        "error": err_sanitized,
    }


def _build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Přísně Read-Only ISDS podatelna w9bbdva (POL-296).")
    p.add_argument("--sync", action="store_true", help="Stáhne příchozí zprávy (nebo zapíše PAUSED běh).")
    p.add_argument("--status", action="store_true", help="Vypíše stav konfigurace z OpenBao bez hesel.")
    p.add_argument("--set-mode", choices=["paused", "active_readonly"], default="", help="Přepne režim ISDS v OpenBao.")
    p.add_argument("--store-credentials-stdin", action="store_true", help="Uloží přihlašovací údaje z JSON na STDIN do OpenBao.")
    p.add_argument("--days", type=int, default=30, help="Počet dnů zpět pro GetListOfReceivedMessages.")
    p.add_argument("--dry-run", action="store_true", help="Bez zápisu do DB a archivu .zfo.")
    p.add_argument("--json", action="store_true", help="Výstup v JSON.")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if not (args.sync or args.status or args.set_mode or args.store_credentials_stdin):
        parser.print_help()
        return 0
    if os.getuid() != 0:
        print("Vyžadován root (pro čtení/zápis OpenBao v RAM).", file=sys.stderr)
        return 1

    if args.store_credentials_stdin:
        raw = sys.stdin.read()
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("Vstup pro --store-credentials-stdin musí být JSON objekt.")
        res = store_isds_credentials_to_openbao(payload)
        cfg = load_isds_config_from_openbao()
        verify_owner: dict[str, str] | None = None
        should_verify = bool(payload.get("verify_connection", cfg.isds_mode == "active_readonly"))
        if cfg.has_credentials() and should_verify:
            try:
                verify_owner = IsdsReadOnlyClient().get_owner_info(cfg)
            except Exception as exc:
                res["verify_warning"] = redact_isds_secret(str(exc), cfg.password, cfg.username)[:200]
        if verify_owner is not None:
            res["owner_info"] = verify_owner
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.set_mode:
        res = set_isds_mode_in_openbao(args.set_mode)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    cfg = load_isds_config_from_openbao()
    if args.status:
        out = {
            "ok": True,
            "databox_id": cfg.databox_id,
            "env_mode": cfg.env_mode,
            "isds_mode": cfg.isds_mode,
            "credentials_present": cfg.has_credentials(),
            "isds_send_executed": False,
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    lock_path = Path("/run/polarita-isds/sync.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh, fcntl.LOCK_EX)
        client = IsdsReadOnlyClient()
        store = PgIsdsStore()
        result = run_sync(
            cfg,
            client=client,
            store=store,
            days=args.days,
            dry_run=bool(args.dry_run),
        )
        safe_result = _redact_obj(result, cfg.password, cfg.username)
        out_json = redact_isds_secret(json.dumps(safe_result, ensure_ascii=False, indent=2), cfg.password, cfg.username)
        print(out_json)
        return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
