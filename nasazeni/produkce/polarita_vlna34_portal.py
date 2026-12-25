#!/usr/bin/env python3
"""Živý webový router portálu pro moduly Vlny 3 (M-13..M-17) a Vlny 4 (M-19..M-23).

Propojuje `polarita-muj-profil.py` (za Keycloak SSO a CSRF ochranou) se skutečnou
PostgreSQL perzistencí (`db_erp_lhutnik`, schéma `polarita_vlna34`) a s doménovými
moduly Vlny 3 a Vlny 4 v čistém Pythonu 3.10+ stdlib bez externích závislostí.
"""

from __future__ import annotations

import base64
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import hmac
import html
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
from typing import Any, Mapping, Sequence
from urllib.parse import parse_qs, quote
from zoneinfo import ZoneInfo

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import polarita_bom_rozvadece as m21
import polarita_cashflow_osy as m20
import polarita_dilensky_terminal as m14b
import polarita_info_posta as info_posta
import polarita_jednoklik_nabidky as m16
import polarita_manual_builder_s6 as m23
import polarita_ocr_faktur as m19
import polarita_skoleni_scriberr as m22
import polarita_svj_portal as m15
import polarita_terenni_pwa as m13
import polarita_terminy_sluzba as terminy_sluzba
import polarita_van_wms as m14a
import polarita_verejny_asistent as m17

RELEASE_TAG = "Polarita-5.7"
DEFAULT_PG_VM = "postgres-test"
DEFAULT_PG_DB = "db_erp_lhutnik"
DEFAULT_TERENNI_STORAGE_DIR = "/srv/polarita/data/terenni-protokoly"
DEFAULT_DILNA_STORAGE_DIR = "/srv/polarita/data/dilna-stitky"

_ID_RE = re.compile(r"^[A-Za-z0-9._:@/-]{1,128}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_TERENNI_PDF_ROUTE_RE = re.compile(r"^/terenni-pwa/protokol/([A-Za-z0-9._-]{1,80})/pdf$")
_TERENNI_ATTACHMENTS_ROUTE_RE = re.compile(r"^/terenni-pwa/protokol/([A-Za-z0-9._-]{1,80})/prilohy$")
_TERENNI_PHOTO_ROUTE_RE = re.compile(r"^/terenni-pwa/protokol/([A-Za-z0-9._-]{1,80})/foto/([0-9]{1,3})$")
_TERENNI_SIGNATURE_ROUTE_RE = re.compile(r"^/terenni-pwa/protokol/([A-Za-z0-9._-]{1,80})/podpis$")
_JEDNOKLIK_CSRF_SECRET: bytes = (
    os.environ.get("POLARITA_JEDNOKLIK_CSRF_SECRET", "").encode("utf-8") or secrets.token_bytes(32)
)
_PE_RESISTANCE_MAX_OHM = Decimal("0.10")
_INSULATION_RESISTANCE_MIN_MOHM = Decimal("1.0")

_CSS = """
:root { --bg:#f4f7fb; --card:#ffffff; --ink:#0f172a; --muted:#475569; --line:#dbe4ef; --brand:#0b5fff; --ok:#0f766e; --warn:#b45309; --danger:#b91c1c; }
* { box-sizing:border-box; }
body { margin:0; font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif; background:var(--bg); color:var(--ink); line-height:1.5; }
.wrap { max-width:1080px; margin:0 auto; padding:22px 16px 48px; }
.top { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:12px; margin-bottom:18px; }
.brand { font-size:20px; font-weight:700; color:var(--ink); }
.card { background:var(--card); border:1px solid var(--line); border-radius:14px; padding:18px 20px; box-shadow:0 1px 3px rgba(15,23,42,.04); margin-bottom:16px; }
.grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(260px,1fr)); gap:14px; margin-bottom:14px; }
.apps { display:grid; grid-template-columns:repeat(auto-fill,minmax(215px,1fr)); gap:10px; }
.app-tile { display:block; padding:12px 14px; border:1px solid var(--line); border-radius:10px; text-decoration:none; color:var(--ink); background:#fbfdff; }
.app-tile:hover { border-color:var(--brand); background:#f0f6ff; }
.app-tile strong { display:block; font-size:14px; margin-bottom:3px; }
.app-tile span { font-size:12px; color:var(--muted); }
h1 { margin:0 0 6px; font-size:23px; }
h2 { margin:0 0 10px; font-size:17px; }
h3 { margin:12px 0 8px; font-size:15px; color:#1e3a8a; }
p { margin:0 0 10px; color:var(--muted); }
.badge { display:inline-block; padding:2px 9px; border-radius:999px; font-size:12px; font-weight:600; background:#e0ecff; color:#0b46b5; }
.badge-ok { background:#dcfce7; color:#166534; }
.badge-warn { background:#fef3c7; color:#92400e; }
.badge-err { background:#fee2e2; color:#991b1b; }
.alert { padding:12px 14px; border-radius:10px; margin-bottom:14px; font-size:14px; background:#eff6ff; border:1px solid #bfdbfe; color:#1e3a8a; }
.alert-ok { background:#ecfdf5; border-color:#a7f3d0; color:#065f46; }
.alert-err { background:#fef2f2; border-color:#fecaca; color:#991b1b; }
.btn { display:inline-block; padding:8px 14px; border-radius:9px; border:0; background:var(--brand); color:#fff; font-weight:600; font-size:13.5px; cursor:pointer; text-decoration:none; }
.btn:hover { filter:brightness(.94); }
.btn-sec { background:#e2e8f0; color:var(--ink); }
.btn-danger { background:var(--danger); color:#fff; }
.fgrid { display:grid; grid-template-columns:repeat(auto-fit,minmax(190px,1fr)); gap:10px 14px; margin:12px 0; }
.fgrid label { display:block; font-size:12px; font-weight:600; color:var(--muted); margin-bottom:4px; }
input, select, textarea { padding:8px 10px; border:1px solid var(--line); border-radius:8px; font-size:13.5px; background:#fff; width:100%; font-family:inherit; }
table { width:100%; border-collapse:collapse; font-size:13.5px; margin-top:8px; }
th, td { text-align:left; padding:8px 10px; border-bottom:1px solid var(--line); vertical-align:top; }
th { font-size:12px; text-transform:uppercase; color:var(--muted); background:#f8fafc; }
code, pre { font-family:ui-monospace,SFMono-Regular,Consolas,monospace; }
code { background:#edf2f7; padding:2px 6px; border-radius:5px; font-size:12.5px; }
pre { background:#0f172a; color:#e2e8f0; padding:12px; border-radius:10px; overflow-x:auto; font-size:12.5px; }
.row { display:flex; flex-wrap:wrap; gap:8px; align-items:center; }
.split { display:grid; grid-template-columns:1fr 1fr; gap:16px; }
@media (max-width:760px) { .split { grid-template-columns:1fr; } }
"""

_GET_ROUTES: frozenset[str] = frozenset({
    "/teren",
    "/teren/offline",
    "/teren/manifest.webmanifest",
    "/teren/sw.js",
    "/teren/protokol.pdf",
    "/api/teren/vyjezdy",
    "/van-wms",
    "/van-wms/prijem",
    "/dilna",
    "/dilna/stitek/soubor",
    "/svj",
    "/svj/acl-audit",
    "/jednoklik",
    "/jednoklik/potvrdit",
    "/verejny-asistent",
    "/ocr-faktur",
    "/ocr-faktur/xml",
    "/cashflow",
    "/bom",
    "/bom/pas-ce.pdf",
    "/skoleni",
    "/skoleni/titulky.vtt",
    "/skoleni/terminy.json",
    "/prirucka",
    "/prirucka/manual.pdf",
    "/hovory",
    "/hovory/audio",
    "/posta",
})

_POST_ROUTES: frozenset[str] = frozenset({
    "/api/teren/sync",
    "/api/teren/cvicny-sync",
    "/van-wms/vydat",
    "/van-wms/prijem",
    "/dilna/zkouska",
    "/dilna/stitek",
    "/dilna/pujcovna",
    "/svj/pozadavek",
    "/jednoklik/vytvorit",
    "/jednoklik/potvrdit",
    "/jednoklik/nabidka",
    "/ocr-faktur/schvalit",
    "/ocr-faktur/vecne-schvaleni",
    "/ocr-faktur/likvidita",
    "/ocr-faktur/znovuotevrit",
    "/cashflow/osa",
    "/bom/revize",
    "/skoleni/waitlist",
    "/skoleni/termin",
    "/hovory/kontakt",
    "/posta/koncept",
    "/posta/odeslat",
    "/posta/synchronizovat",
})

_DOWNLOAD_HEADERS: dict[str, dict[str, str]] = {
    "/ocr-faktur/xml": {"Content-Disposition": 'attachment; filename="uol-predavka.isdoc.xml"'},
    "/bom/pas-ce.pdf": {"Content-Disposition": 'inline; filename="pas-ce-rozvadece.pdf"'},
    "/skoleni/titulky.vtt": {"Content-Disposition": 'attachment; filename="skoleni-titulky.vtt"'},
    "/prirucka/manual.pdf": {"Content-Disposition": 'inline; filename="polarita-prirucka-s6.pdf"'},
    "/teren/protokol.pdf": {"Content-Disposition": 'inline; filename="terenni-protokol.pdf"'},
    "/teren/sw.js": {"Service-Worker-Allowed": "/"},
}

KOKPIT_VLNA34_CARDS: tuple[tuple[str, str, str], ...] = (
    ("/posta", "Pošta info@polarita.cz", "Ostrá schránka Forpsi (read-only IMAP), třídění, OCR faktury a Režim A schvalování"),
    ("/hovory", "Hovory, nahrávky & přepisy", "Poslech WAV nahrávek, živé přepisy ai, přiřazené úkoly a adresář volajících"),
    ("/teren", "M-13 Terénní PWA", "Offline výjezdy, checklisty, revize a synchronizace protokolů"),
    ("/van-wms", "M-14 VAN-01 Sklad", "Výdej materiálu a kabelových bubnů (mm) na zakázku"),
    ("/dilna", "M-14 Dílna S4 & Půjčovna", "Kusové ověřování rozváděčů a kalibrační zámek půjčovny"),
    ("/svj", "M-15 SVJ Portál", "Digitální kniha objektu, požadavky výboru a 18/18 ACL audit"),
    ("/jednoklik", "M-16 Jednoklik & Nabídky", "Jednorázové potvrzení termínu (410 Gone) a S3 varianty"),
    ("/verejny-asistent", "M-17 Veřejný asistent", "Chatwoot CE widget, Caddy pravidla a brána private=true"),
    ("/ocr-faktur", "M-19 OCR Faktur & UOL", "Kontrola ADIS/IČO, 4-eyes schvalování a ISDOC XML export"),
    ("/cashflow", "M-20 Cash-flow & 4 osy", "13týdenní predikce likvidity a detekce nevyfakturovaných spisů"),
    ("/bom", "M-21 Verzovaný BOM & CE", "Revize kusovníku v1->v2 a generování výrobního pasu CE (PDF)"),
    ("/skoleni", "M-22 Školení & Scriberr", "ConfBridge 8000, air-gap titulky .vtt a FIFO waitlist"),
    ("/prirucka", "M-23 S6 Příručka", "Živá 6kapitolová příručka bez PII a stažení PDF v1.4"),
)


def _esc(val: Any) -> str:
    return html.escape("" if val is None else str(val), quote=True)


def _norm_path(path: str) -> str:
    clean = (path or "/").rstrip("/") or "/"
    if clean == "/muj-profil":
        return "/"
    if clean.startswith("/muj-profil/"):
        return clean[len("/muj-profil"):]
    return clean


def handles_get(path: str) -> bool:
    """Vrátí True, pokud router obsluhuje zadanou GET cestu."""
    norm = _norm_path(path)
    return (
        norm in _GET_ROUTES
        or bool(_TERENNI_PDF_ROUTE_RE.fullmatch(norm))
        or bool(_TERENNI_ATTACHMENTS_ROUTE_RE.fullmatch(norm))
        or bool(_TERENNI_PHOTO_ROUTE_RE.fullmatch(norm))
        or bool(_TERENNI_SIGNATURE_ROUTE_RE.fullmatch(norm))
    )


def handles_post(path: str) -> bool:
    """Vrátí True, pokud router obsluhuje zadanou POST cestu."""
    return _norm_path(path) in _POST_ROUTES


def response_headers(path: str, content_type: str) -> dict[str, str]:
    """Vrátí povinné bezpečnostní hlavičky odpovědi včetně hlaviček ke stažení."""
    norm = _norm_path(path)
    hdrs: dict[str, str] = {
        "Cache-Control": "no-store, private",
        "X-Content-Type-Options": "nosniff",
    }
    if content_type.startswith("text/html"):
        hdrs["X-Frame-Options"] = "DENY"
        hdrs["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline' 'self'; "
            "img-src 'self' data: blob:; media-src 'self'; frame-ancestors 'none'"
        )
    if norm in _DOWNLOAD_HEADERS:
        hdrs.update(_DOWNLOAD_HEADERS[norm])
    elif _TERENNI_PDF_ROUTE_RE.fullmatch(norm):
        hdrs["Content-Disposition"] = 'inline; filename="terenni-protokol.pdf"'
    return hdrs


def _get_terenni_storage_dir() -> Path:
    raw = os.environ.get("POLARITA_TERENNI_STORAGE_DIR", "").strip() or DEFAULT_TERENNI_STORAGE_DIR
    return Path(raw)


def _get_dilna_storage_dir() -> Path:
    raw = os.environ.get("POLARITA_DILNA_STORAGE_DIR", "").strip() or DEFAULT_DILNA_STORAGE_DIR
    return Path(raw)


def _get_paperless_consume_dir() -> Path | None:
    raw = os.environ.get("POLARITA_PAPERLESS_CONSUME_DIR", "").strip()
    return Path(raw) if raw else None


def _make_jednoklik_csrf(token_value: str) -> str:
    return hmac.new(_JEDNOKLIK_CSRF_SECRET, token_value.encode("utf-8"), hashlib.sha256).hexdigest()


def _verify_jednoklik_csrf(token_value: str, csrf_token: str) -> bool:
    if not token_value or not csrf_token:
        return False
    expected = _make_jednoklik_csrf(token_value)
    return hmac.compare_digest(expected, csrf_token.strip())


# =============================================================================
# Bezpečné SQL literály (žádná surová konkatenace ani .execute(f"..."))
# =============================================================================

def _sql_lit(val: Any) -> str:
    s = "" if val is None else str(val)
    if "\x00" in s:
        raise ValueError("NUL byte není v SQL hodnotě povolen.")
    return "'" + s.replace("'", "''") + "'"


def _sql_id(val: Any) -> str:
    s = ("" if val is None else str(val)).strip()
    if not _ID_RE.fullmatch(s):
        raise ValueError(f"Neplatný identifikátor: {s!r}")
    return _sql_lit(s)


def _sql_int(val: Any) -> str:
    return str(int(val))


def _sql_num(val: Any) -> str:
    try:
        dec = Decimal(str(val).replace(",", "."))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Neplatné číslo: {val!r}") from exc
    if not dec.is_finite():
        raise ValueError("Číslo musí být konečné.")
    return str(dec)


def _sql_bool(val: Any) -> str:
    return "TRUE" if bool(val) else "FALSE"


def _sql_date(val: Any) -> str:
    s = ("" if val is None else str(val)).strip()
    if not _DATE_RE.fullmatch(s):
        raise ValueError(f"Neplatné datum (očekáváno YYYY-MM-DD): {s!r}")
    date.fromisoformat(s)
    return _sql_lit(s)


def _sql_json(val: Any) -> str:
    raw = json.dumps(val, ensure_ascii=False).encode("utf-8")
    b64 = base64.b64encode(raw).decode("ascii")
    return f"convert_from(decode({_sql_lit(b64)}, 'base64'), 'UTF8')::jsonb"


# =============================================================================
# Autoritativní evidence prezenčních termínů zkoušek 2027 (delegováno do polarita_terminy_sluzba)
# =============================================================================

EXAM_COURSE_CATALOG = terminy_sluzba.EXAM_COURSE_CATALOG
DEFAULT_EXAM_ROOM = terminy_sluzba.DEFAULT_EXAM_ROOM
DEFAULT_EXAM_TZ = terminy_sluzba.DEFAULT_EXAM_TZ
DEFAULT_2027_EXAM_DATES = terminy_sluzba.DEFAULT_2027_EXAM_DATES
normalize_exam_start_time = terminy_sluzba.normalize_exam_start_time
format_exam_time_cz = terminy_sluzba.format_exam_time_cz
build_exam_start_iso = terminy_sluzba.build_exam_start_iso
normalize_exam_course_code = terminy_sluzba.normalize_exam_course_code
exam_course_prefix = terminy_sluzba.exam_course_prefix
canonical_exam_term_id = terminy_sluzba.canonical_exam_term_id
canonical_exam_external_uid = terminy_sluzba.canonical_exam_external_uid
canonical_exam_term_code = terminy_sluzba.canonical_exam_term_code
_infer_course_code = terminy_sluzba._infer_course_code
_is_ambiguous_date_only_term_code = terminy_sluzba._is_ambiguous_date_only_term_code
load_canonical_exam_terms_2027 = terminy_sluzba.load_canonical_exam_terms_2027
_validate_term_booking_identity = terminy_sluzba._validate_term_booking_identity
build_exam_schedule_snapshot = terminy_sluzba.build_exam_schedule_snapshot


# =============================================================================
# PostgreSQL backend (db_erp_lhutnik) + injektovatelný in-memory fallback
# =============================================================================

def _default_seed_state() -> dict[str, Any]:
    today = date.today()
    now_iso = datetime.now(timezone.utc).isoformat()
    return {
        "pwa_protokol": [
            {
                "idempotency_key": "idem-pol-2026-00101-rev1",
                "spis_id": "POL-2026-00101",
                "protocol_id": "PROT-2026-00101",
                "dispatch_type": "revize_ez",
                "technician_id": "3403",
                "meter_evidencni_cislo": "MER-E2A-001",
                "photos_count": 5,
                "protocol_sha256": "a1f2c3d4e5f60718293a4b5c6d7e8f90123456789abcdef0123456789abcdef0",
                "pdf_path": "",
                "status": "SYNCED",
                "is_practice": False,
                "payload": {"object_name": "SVJ Sluneční 14 — hlavní rozvodna", "verdict": "BEZ_ZAVAD"},
                "created_at": "2026-12-08T09:15:00+00:00",
            },
            {
                "idempotency_key": "idem-pol-2026-00413-rev1",
                "spis_id": "POL-2026-00413",
                "protocol_id": "PROT-2026-00413",
                "dispatch_type": "revize_ez",
                "technician_id": "3403",
                "meter_evidencni_cislo": "MER-E2A-001",
                "photos_count": 4,
                "protocol_sha256": "b2e3d4c5f6a71829304b5c6d7e8f90123456789abcdef0123456789abcdef12",
                "pdf_path": "",
                "status": "SYNCED",
                "is_practice": False,
                "payload": {"object_name": "SVJ Lipová 8 — podružný rozváděč R2", "verdict": "BEZ_ZAVAD"},
                "created_at": "2026-12-08T13:40:00+00:00",
            },
        ],
        "terenni_vyjezd": [
            {
                "dispatch_id": "VYJ-2026-001",
                "spis_id": "POL-2026-00101",
                "dispatch_type": "revize_ez",
                "technician_id": "3403",
                "scheduled_date": today.isoformat(),
                "object_name": "SVJ Sluneční 14 — hlavní rozvodna",
                "meter_code": "MER-E2A-001",
                "status": "PLANNED",
                "notes": "Pravidelná revize společné rozvodny",
                "created_at": "2026-12-08T07:00:00+00:00",
            },
            {
                "dispatch_id": "VYJ-2026-002",
                "spis_id": "POL-2026-00413",
                "dispatch_type": "revize_ez",
                "technician_id": "3403",
                "scheduled_date": today.isoformat(),
                "object_name": "SVJ Lipová 8 — podružný rozváděč R2",
                "meter_code": "MER-E2A-001",
                "status": "PLANNED",
                "notes": "Kontrola podružného rozváděče",
                "created_at": "2026-12-08T07:05:00+00:00",
            },
            {
                "dispatch_id": "VYJ-2026-003",
                "spis_id": "POL-2026-00103",
                "dispatch_type": "montaz_rozvadece",
                "technician_id": "3404",
                "scheduled_date": today.isoformat(),
                "object_name": "Bytový dům Květnová 4 — hlavní rozváděč",
                "meter_code": "MER-E2A-001",
                "status": "PLANNED",
                "notes": "Osazení nového rozváděče",
                "created_at": "2026-12-08T07:10:00+00:00",
            },
        ],
        "dilna_zpusobilost": [
            {
                "person_no": 1001,
                "certificate_no": "NV194-2026-1001",
                "scope": "dilna_s4",
                "valid_until": (today + timedelta(days=365)).isoformat(),
                "active": True,
                "granted_by": "1001",
            },
            {
                "person_no": 3403,
                "certificate_no": "NV194-2026-3403",
                "scope": "dilna_s4",
                "valid_until": (today + timedelta(days=365)).isoformat(),
                "active": True,
                "granted_by": "1001",
            },
        ],
        "van_sklad": [
            {
                "van_code": "VAN-01",
                "sku": "CYKY-J-3X25",
                "gtin": "08594001112223",
                "lot": "LOT-2026-K01",
                "name": "Kabel CYKY-J 3x2,5 (buben 50 m)",
                "unit": "m",
                "qty": 50.0,
                "unit_cost_czk": 24.50,
                "is_cable_drum": True,
                "remaining_mm": 50000,
            },
            {
                "van_code": "VAN-01",
                "sku": "CYKY-J-5X6",
                "gtin": "08594001113339",
                "lot": "LOT-2026-K02",
                "name": "Kabel CYKY-J 5x6 (buben 35 m)",
                "unit": "m",
                "qty": 35.0,
                "unit_cost_czk": 78.00,
                "is_cable_drum": True,
                "remaining_mm": 35000,
            },
            {
                "van_code": "VAN-01",
                "sku": "JISTIC-B16-1P",
                "gtin": "08594005551119",
                "lot": "LOT-2026-J16",
                "name": "Jistič OEZ B16/1 10kA",
                "unit": "ks",
                "qty": 24.0,
                "unit_cost_czk": 165.00,
                "is_cable_drum": False,
                "remaining_mm": 0,
            },
            {
                "van_code": "VAN-01",
                "sku": "CHRANIC-40A-30MA",
                "gtin": "08594005552222",
                "lot": "LOT-2026-RCD",
                "name": "Proudový chránič 4P 40A/30mA typ A",
                "unit": "ks",
                "qty": 6.0,
                "unit_cost_czk": 890.00,
                "is_cable_drum": False,
                "remaining_mm": 0,
            },
        ],
        "van_pohyb": [
            {
                "id": 1,
                "van_code": "VAN-01",
                "spis_id": "POL-2026-00101",
                "sku": "JISTIC-B16-1P",
                "qty": 4.0,
                "length_mm": 0,
                "batch_cost_czk": 660.00,
                "issued_by": "3403",
                "created_at": "2026-12-08T10:15:00+00:00",
            },
        ],
        "meridla": {
            "MER-E2A-001": {
                "evidencni_cislo": "MER-E2A-001",
                "nazev": "Metrel EurotestXD MI 3155",
                "vyrobni_cislo": "MI3155-2026-001",
                "kalibrace_cislo": "KL-2026-0412",
                "kalibrace_platna_do": (today + timedelta(days=180)).isoformat(),
                "stav": "aktivni",
            },
            "MER-E2A-EXP": {
                "evidencni_cislo": "MER-E2A-EXP",
                "nazev": "Záložní měřič smyčky (expirovaný)",
                "vyrobni_cislo": "EXP-2024-099",
                "kalibrace_cislo": "KL-2024-0099",
                "kalibrace_platna_do": (today - timedelta(days=5)).isoformat(),
                "stav": "aktivni",
            },
        },
        "dilna_overeni": [
            {
                "verification_id": "VER-2026-001",
                "spis_id": "POL-2026-00101",
                "switchboard_sn": "RH-2026-021",
                "points_checked": 9,
                "verdict": "PASSED",
                "protocol_sha256": "c3d4e5f6a7b82930415c6d7e8f90123456789abcdef0123456789abcdef3456",
                "declaration_status": "SIGNED",
                "created_at": "2026-12-08T11:00:00+00:00",
            }
        ],
        "pujcovna_rezervace": [
            {
                "reservation_id": "RES-2026-001",
                "asset_code": "MER-E2A-001",
                "tenant_name": "Elektro Novák s.r.o.",
                "date_from": today.isoformat(),
                "date_to": (today + timedelta(days=3)).isoformat(),
                "status": "ACTIVE",
                "handover_sha256": "e5f6a7b8c9d04152637e8f90123456789abcdef0123456789abcdef11223344",
                "created_at": "2026-12-08T08:30:00+00:00",
            }
        ],
        "svj_opravneni": [
            {
                "user_email": "vybor@slunecni14.example",
                "org_id": "ORG-SVJ-SLUNECNI",
                "building_id": "BLD-SLUNECNI-14",
                "role": "svj-vybor",
            },
            {
                "user_email": "spravce@lipova8.example",
                "org_id": "ORG-SVJ-LIPOVA",
                "building_id": "BLD-LIPOVA-8",
                "role": "spravce-objektu",
            },
        ],
        "svj_pozadavek": [
            {
                "request_id": "REQ-2026-001",
                "building_id": "BLD-SLUNECNI-14",
                "org_id": "ORG-SVJ-SLUNECNI",
                "spis_id": "POL-2026-00101",
                "title": "Pravidelná revize společné rozvodny",
                "description": "Požadavek výboru SVJ na termín revize hlavního rozváděče RH-2026-021.",
                "priority": "NORMAL",
                "status": "NEW",
                "created_by": "vybor@slunecni14.example",
                "created_at": "2026-12-08T09:00:00+00:00",
            },
            {
                "request_id": "REQ-2026-002",
                "building_id": "BLD-LIPOVA-8",
                "org_id": "ORG-SVJ-LIPOVA",
                "spis_id": "POL-2026-00102",
                "title": "Kontrola nouzového osvětlení schodiště",
                "description": "Nefunkční svítidlo ve 3. NP u výtahu.",
                "priority": "HIGH",
                "status": "IN_PROGRESS",
                "created_by": "spravce@lipova8.example",
                "created_at": "2026-12-08T14:10:00+00:00",
            },
        ],
        "jednoklik_token": [
            {
                "token_id": "TOK-2026-001",
                "spis_id": "POL-2026-00101",
                "building_id": "BLD-SLUNECNI-14",
                "scheduled_term": "2026-12-18 09:00",
                "token_value": "tok-slunecni-2026-active-01",
                "status": "ACTIVE",
                "confirmed_ip": "",
                "evidence_sha256": "",
                "expires_at": (datetime.now(timezone.utc) + timedelta(days=7)).isoformat(),
                "used_at": None,
            },
            {
                "token_id": "TOK-2026-002",
                "spis_id": "POL-2026-00102",
                "building_id": "BLD-LIPOVA-8",
                "scheduled_term": "2026-12-15 10:30",
                "token_value": "tok-lipova-2026-used-02",
                "status": "USED",
                "confirmed_ip": "10.10.20.14",
                "evidence_sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
                "expires_at": (datetime.now(timezone.utc) + timedelta(days=5)).isoformat(),
                "used_at": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
            },
        ],
        "nabidka_vyber": [
            {
                "selection_id": "SEL-2026-001",
                "idempotency_key": "seed-sel-2026-001",
                "spis_id": "POL-2026-00101",
                "client_name": "SVJ Sluneční 14",
                "variant_code": "STANDARD",
                "monthly_czk": 4850.00,
                "contact_name": "Jana Horáková",
                "contact_email": "horakova@slunecni14.example",
                "decisions_ref": "DEC-2026-M16-001",
                "handover_status": "DELIVERED",
                "esign_state": "WAITING_CLIENT",
                "created_at": "2026-12-08T12:00:00+00:00",
            }
        ],
        "decisions_navrh": [
            {
                "decision_id": "DEC-2026-M16-001",
                "idempotency_key": "seed-sel-2026-001",
                "proposal_type": "CONTRACT_PROPOSAL",
                "spis_id": "POL-2026-00101",
                "status": "pending",
                "payload_json": {"variant_code": "STANDARD", "client_name": "SVJ Sluneční 14"},
                "created_at": "2026-12-08T12:00:00+00:00",
            }
        ],
        "prijata_faktura_ocr": [
            {
                "invoice_id": "FAC-2026-001",
                "dodavatel_ico": "25678914",
                "dodavatel_nazev": "ElektroMateriál Praha a.s.",
                "cislo_faktury": "FA-2026-0101",
                "odberatel_ico": "14180324",
                "odberatel_dic": "CZ14180324",
                "odberatel_psc": "12000",
                "celkem_bez_dph": 2450.00,
                "celkem_s_dph": 2964.50,
                "adis_status": "OK",
                "substantive_status": "ceka_na_schvaleni",
                "liquidity_status": "ceka_na_schvaleni",
                "uol_xml_sha256": "",
                "decisions_ref": "",
                "substantive_actor": "",
                "substantive_at": None,
                "substantive_decisions_ref": "",
                "liquidity_actor": "",
                "liquidity_at": None,
                "liquidity_decisions_ref": "",
                "payload_json": {
                    "supplier_name": "ElektroMateriál Praha a.s.",
                    "supplier_ico": "25678914",
                    "supplier_dic": "CZ25678914",
                    "supplier_bank_account": "19-12345601/0100",
                    "supplier_iban": "",
                    "variable_symbol": "20260101",
                    "invoice_number": "FA-2026-0101",
                    "issue_date": "2026-12-01",
                    "due_date": "2026-12-15",
                    "tax_date": "2026-12-01",
                    "currency": "CZK",
                    "total_without_vat": "2450.00",
                    "total_vat": "514.50",
                    "total_with_vat": "2964.50",
                    "lines": [
                        {
                            "description": "Kabel CYKY-J 3x2,5 100m",
                            "quantity": "1",
                            "unit": "ks",
                            "unit_price": "2450.00",
                            "vat_rate": "21",
                            "total_without_vat": "2450.00",
                            "vat_amount": "514.50",
                            "total_with_vat": "2964.50",
                        }
                    ],
                    "vat_breakdown": [
                        {
                            "vat_rate": "21",
                            "taxable_amount": "2450.00",
                            "vat_amount": "514.50",
                            "total_with_vat": "2964.50",
                        }
                    ],
                    "adis": {
                        "stav": "OK",
                        "source": "live_adis_soap",
                        "checked_at_utc": now_iso,
                        "zverejnene_ucty": ["19-12345601/0100"],
                        "verified_amount": "2964.50",
                        "verified_currency": "CZK",
                    },
                },
                "created_at": "2026-12-08T08:00:00+00:00",
            },
            {
                "invoice_id": "FAC-2026-002",
                "dodavatel_ico": "27123456",
                "dodavatel_nazev": "Rozvaděče Bohemia s.r.o.",
                "cislo_faktury": "FA-2026-0102",
                "odberatel_ico": "14180324",
                "odberatel_dic": "CZ14180324",
                "odberatel_psc": "12000",
                "celkem_bez_dph": 20740.00,
                "celkem_s_dph": 25095.40,
                "adis_status": "OK",
                "substantive_status": "schvalit_k_uhrade",
                "liquidity_status": "uvolnit_k_uhrade",
                "uol_xml_sha256": "9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c4d3e2f1a0b9c8d7e6f5a4b3c2d1e0f9a8b",
                "decisions_ref": "DEC-2026-F002-LIQ",
                "substantive_actor": "3701",
                "substantive_at": "2026-12-08T09:10:00+00:00",
                "substantive_decisions_ref": "DEC-2026-F002-SUB",
                "liquidity_actor": "1001",
                "liquidity_at": "2026-12-08T09:45:00+00:00",
                "liquidity_decisions_ref": "DEC-2026-F002-LIQ",
                "payload_json": {
                    "supplier_name": "Rozvaděče Bohemia s.r.o.",
                    "supplier_ico": "27123456",
                    "supplier_dic": "CZ27123456",
                    "supplier_bank_account": "27-22345602/0300",
                    "supplier_iban": "",
                    "variable_symbol": "20260102",
                    "invoice_number": "FA-2026-0102",
                    "issue_date": "2026-12-02",
                    "due_date": "2026-12-16",
                    "tax_date": "2026-12-02",
                    "currency": "CZK",
                    "total_without_vat": "20740.00",
                    "total_vat": "4355.40",
                    "total_with_vat": "25095.40",
                    "lines": [
                        {
                            "description": "Rozváděčová skříň RH-36M",
                            "quantity": "1",
                            "unit": "ks",
                            "unit_price": "20740.00",
                            "vat_rate": "21",
                            "total_without_vat": "20740.00",
                            "vat_amount": "4355.40",
                            "total_with_vat": "25095.40",
                        }
                    ],
                    "vat_breakdown": [
                        {
                            "vat_rate": "21",
                            "taxable_amount": "20740.00",
                            "vat_amount": "4355.40",
                            "total_with_vat": "25095.40",
                        }
                    ],
                    "adis": {
                        "stav": "OK",
                        "source": "live_adis_soap",
                        "checked_at_utc": now_iso,
                        "zverejnene_ucty": ["27-22345602/0300"],
                        "verified_amount": "25095.40",
                        "verified_currency": "CZK",
                    },
                },
                "created_at": "2026-12-08T09:00:00+00:00",
            },
            {
                "invoice_id": "FAC-2026-003",
                "dodavatel_ico": "28456122",
                "dodavatel_nazev": "Měřicí Technika Morava s.r.o.",
                "cislo_faktury": "FA-2026-0103",
                "odberatel_ico": "14180324",
                "odberatel_dic": "CZ14180324",
                "odberatel_psc": "12000",
                "celkem_bez_dph": 4900.00,
                "celkem_s_dph": 5929.00,
                "adis_status": "OK",
                "substantive_status": "schvalit_k_uhrade",
                "liquidity_status": "odlozit_kvuli_cashflow",
                "uol_xml_sha256": "",
                "decisions_ref": "DEC-2026-F003-LIQ",
                "substantive_actor": "3701",
                "substantive_at": "2026-12-08T10:10:00+00:00",
                "substantive_decisions_ref": "DEC-2026-F003-SUB",
                "liquidity_actor": "1001",
                "liquidity_at": "2026-12-08T10:30:00+00:00",
                "liquidity_decisions_ref": "DEC-2026-F003-LIQ",
                "payload_json": {
                    "supplier_name": "Měřicí Technika Morava s.r.o.",
                    "supplier_ico": "28456122",
                    "supplier_dic": "CZ28456122",
                    "supplier_bank_account": "35-32345603/0800",
                    "supplier_iban": "",
                    "variable_symbol": "20260103",
                    "invoice_number": "FA-2026-0103",
                    "issue_date": "2026-12-03",
                    "due_date": "2026-12-17",
                    "tax_date": "2026-12-03",
                    "currency": "CZK",
                    "total_without_vat": "4900.00",
                    "total_vat": "1029.00",
                    "total_with_vat": "5929.00",
                    "lines": [
                        {
                            "description": "Kalibrace měřiče impedance",
                            "quantity": "1",
                            "unit": "ks",
                            "unit_price": "4900.00",
                            "vat_rate": "21",
                            "total_without_vat": "4900.00",
                            "vat_amount": "1029.00",
                            "total_with_vat": "5929.00",
                        }
                    ],
                    "vat_breakdown": [
                        {
                            "vat_rate": "21",
                            "taxable_amount": "4900.00",
                            "vat_amount": "1029.00",
                            "total_with_vat": "5929.00",
                        }
                    ],
                    "adis": {
                        "stav": "OK",
                        "source": "live_adis_soap",
                        "checked_at_utc": now_iso,
                        "zverejnene_ucty": ["35-32345603/0800"],
                        "verified_amount": "5929.00",
                        "verified_currency": "CZK",
                    },
                },
                "created_at": "2026-12-08T10:00:00+00:00",
            },
        ],
        "ocr_rozhodnuti": [],
        "ucetni_zustatek": [],
        "vydana_faktura": [],
        "spis_ctyri_osy": [
            {
                "spis_id": "POL-2026-00101",
                "klient_nazev": "SVJ Sluneční 14 — Rozváděč RH-2026-021",
                "obchodni": "smlouva_podepsana",
                "technicka": "dokonceno_technicky",
                "fakturacni": "nefakturovano",
                "revizni_zarucni": "revize_bez_zavad",
                "contract_value_czk": 148500.00,
                "billed_amount_czk": 0.00,
                "updated_at": "2026-12-08T12:00:00+00:00",
            },
            {
                "spis_id": "POL-2026-00102",
                "klient_nazev": "SVJ Lipová 8 — Rekonstrukce stoupaček",
                "obchodni": "smlouva_podepsana",
                "technicka": "dokonceno_technicky",
                "fakturacni": "vyfakturovano",
                "revizni_zarucni": "v_zaruce",
                "contract_value_czk": 92000.00,
                "billed_amount_czk": 92000.00,
                "updated_at": "2026-12-08T12:05:00+00:00",
            },
            {
                "spis_id": "POL-2026-00103",
                "klient_nazev": "Bytový dům Květnová 4 — Hromosvod",
                "obchodni": "objednano",
                "technicka": "dokonceno_technicky",
                "fakturacni": "nefakturovano",
                "revizni_zarucni": "ceka_na_revizi",
                "contract_value_czk": 64000.00,
                "billed_amount_czk": 0.00,
                "updated_at": "2026-12-08T12:10:00+00:00",
            },
            {
                "spis_id": "POL-2026-00104",
                "klient_nazev": "Areál Logistika Jih — Rozvodna NN",
                "obchodni": "smlouva_podepsana",
                "technicka": "v_realizaci",
                "fakturacni": "zaloha_vystavena",
                "revizni_zarucni": "ceka_na_revizi",
                "contract_value_czk": 320000.00,
                "billed_amount_czk": 120000.00,
                "updated_at": "2026-12-08T12:15:00+00:00",
            },
        ],
        "bom_verze": [
            {
                "bom_id": "BOM-2026-021",
                "version_no": 1,
                "spis_id": "POL-2026-00101",
                "switchboard_sn": "RH-2026-021",
                "change_reason": "Výchozí kusovník rozváděče RH-2026-021",
                "total_cost_czk": 6000.00,
                "snapshot_sha256": "1111222233334444555566667777888899990000aaaabbbbccccddddeeeeffff",
                "components": [
                    {"sku": "SKRIN-RH-36M", "name": "Rozvodnice oceloplechová 36M IP40", "qty": 1, "unit_cost_czk": 2450.00},
                    {"sku": "VYP-HLAVNI-63A", "name": "Hlavní vypínač 3P 63A", "qty": 1, "unit_cost_czk": 680.00},
                    {"sku": "CHRANIC-40A-30MA", "name": "Proudový chránič 4P 40A/30mA typ A", "qty": 1, "unit_cost_czk": 890.00},
                    {"sku": "JISTIC-B16-1P", "name": "Jistič modulární B16/1 10kA", "qty": 12, "unit_cost_czk": 165.00},
                ],
                "ce_passport_sha256": "aaaa1111bbbb2222cccc3333dddd4444eeee5555ffff66667777888899990000",
                "created_at": "2026-12-07T10:00:00+00:00",
            },
            {
                "bom_id": "BOM-2026-021",
                "version_no": 2,
                "spis_id": "POL-2026-00101",
                "switchboard_sn": "RH-2026-021",
                "change_reason": "Revize v2: doplněn 2. chránič pro venkovní zásuvky",
                "total_cost_czk": 6890.00,
                "snapshot_sha256": "2222333344445555666677778888999900001111bbbbccccddddeeeeffffaaaa",
                "components": [
                    {"sku": "SKRIN-RH-36M", "name": "Rozvodnice oceloplechová 36M IP40", "qty": 1, "unit_cost_czk": 2450.00},
                    {"sku": "VYP-HLAVNI-63A", "name": "Hlavní vypínač 3P 63A", "qty": 1, "unit_cost_czk": 680.00},
                    {"sku": "CHRANIC-40A-30MA", "name": "Proudový chránič 4P 40A/30mA typ A", "qty": 2, "unit_cost_czk": 890.00},
                    {"sku": "JISTIC-B16-1P", "name": "Jistič modulární B16/1 10kA", "qty": 12, "unit_cost_czk": 165.00},
                ],
                "ce_passport_sha256": "bbbb2222cccc3333dddd4444eeee5555ffff666677778888999900001111aaaa",
                "created_at": "2026-12-08T15:30:00+00:00",
            },
        ],
        "skoleni_terminy": load_canonical_exam_terms_2027(),
        "skoleni_waitlist": [
            {
                "id": 1,
                "term_code": "TERM-2026-01",
                "course_name": "Revize elektrických instalací a měření v praxi",
                "capacity": 2,
                "participant_email": "karel.novak@partner.example",
                "participant_name": "Karel Novák",
                "status": "CONFIRMED",
                "created_at": "2026-12-05T09:00:00+00:00",
            },
            {
                "id": 2,
                "term_code": "TERM-2026-01",
                "course_name": "Revize elektrických instalací a měření v praxi",
                "capacity": 2,
                "participant_email": "petr.dvorak@partner.example",
                "participant_name": "Petr Dvořák",
                "status": "CONFIRMED",
                "created_at": "2026-12-05T09:10:00+00:00",
            },
            {
                "id": 3,
                "term_code": "TERM-2026-01",
                "course_name": "Revize elektrických instalací a měření v praxi",
                "capacity": 2,
                "participant_email": "jana.svobodova@partner.example",
                "participant_name": "Jana Svobodová",
                "status": "WAITLISTED",
                "created_at": "2026-12-05T10:00:00+00:00",
            },
            {
                "id": 4,
                "term_code": "TERM-2026-02",
                "course_name": "Kusové ověřování rozváděčů v dílně S4",
                "capacity": 6,
                "participant_email": "tomas.blaha@partner.example",
                "participant_name": "Tomáš Bláha",
                "status": "CONFIRMED",
                "created_at": "2026-12-06T11:00:00+00:00",
            },
        ],
    }


def _balance_sort_key(row: Mapping[str, Any]) -> tuple[datetime, int]:
    raw_as_of = str(row.get("as_of") or "").strip()
    dt = datetime.min.replace(tzinfo=timezone.utc)
    if raw_as_of:
        try:
            parsed = datetime.fromisoformat(raw_as_of)
            dt = parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return (dt, int(row.get("id") or 0))


def _aggregate_verified_balance_snapshots(
    verified_rows: Sequence[Mapping[str, Any]],
    last_data_at: Any,
) -> dict[str, Any]:
    """Vybere nejnovější ověřený snímek za každý účet (`source_name`) a při více účtech je bezpečně sečte."""
    latest_by_source: dict[str, dict[str, Any]] = {}
    for raw in verified_rows:
        if not bool(raw.get("verified")):
            continue
        src = str(raw.get("source_name") or "ucto_banka").strip() or "ucto_banka"
        cand = dict(raw)
        prev = latest_by_source.get(src)
        if prev is None or _balance_sort_key(cand) > _balance_sort_key(prev):
            latest_by_source[src] = cand

    account_snapshots = sorted(latest_by_source.values(), key=_balance_sort_key, reverse=True)
    if not account_snapshots:
        return {
            "verified_snapshot": None,
            "account_snapshots": [],
            "last_data_at": last_data_at,
        }
    if len(account_snapshots) == 1:
        return {
            "verified_snapshot": deepcopy(account_snapshots[0]),
            "account_snapshots": deepcopy(account_snapshots),
            "last_data_at": last_data_at,
        }

    total_bal = sum(
        (Decimal(str(r.get("balance_czk") or "0.00")) for r in account_snapshots),
        Decimal("0.00"),
    ).quantize(Decimal("0.01"))
    max_reserve = max(
        (Decimal(str(r.get("min_reserve_czk") or m20.DEFAULT_MIN_RESERVE_CZK)) for r in account_snapshots),
        default=m20.DEFAULT_MIN_RESERVE_CZK,
    ).quantize(Decimal("0.01"))
    combined_snap = {
        "id": int(account_snapshots[0].get("id") or 0),
        "balance_czk": str(total_bal),
        "min_reserve_czk": str(max_reserve),
        "source_name": " + ".join(str(r.get("source_name") or "ucto") for r in account_snapshots),
        "as_of": account_snapshots[0].get("as_of"),
        "verified": True,
    }
    return {
        "verified_snapshot": combined_snap,
        "account_snapshots": deepcopy(account_snapshots),
        "last_data_at": last_data_at,
    }


def _describe_balance_source(source_name: str) -> tuple[str, str]:
    src = str(source_name or "ucto").strip()
    if src.startswith("fio_ro_api:"):
        acc = src.split(":", 1)[1]
        return f"Fio banka ({acc})", "Živé bankovní API (Read-Only)"
    if src.startswith("cs_avizo_email:"):
        acc = src.split(":", 1)[1]
        return f"Česká spořitelna ({acc})", "Ověřené e-mailové avízo DKIM+SPF (orientační, bez pohybů mimo avíza)"
    return src, "Ověřený účetní zdroj"


class InMemoryVlna34Backend:
    """Injektovatelný in-memory backend pro deterministické jednotkové testy."""

    def __init__(self, initial_state: dict[str, Any] | None = None) -> None:
        self.state = deepcopy(initial_state) if initial_state is not None else _default_seed_state()
        self.state.setdefault("terenni_vyjezd", [])
        self.state.setdefault("dilna_zpusobilost", [])
        self.state.setdefault("dilna_stitek_stav", {})
        self.state.setdefault("decisions_navrh", [])
        self.state.setdefault("svj_opravneni", [])
        self.state.setdefault("ocr_rozhodnuti", [])
        self.state.setdefault("ucetni_zustatek", [])
        self.state.setdefault("vydana_faktura", [])
        self.state.setdefault("skoleni_terminy", load_canonical_exam_terms_2027())
        self._lock = threading.RLock()
        self._dilna_ver_seq = 1000
        self._label_store = m14b.InMemoryLabelRegistryStore()
        self._info_posta = info_posta.InMemoryInfoPostaBackend()
        self._terminy = terminy_sluzba.InMemoryTerminyService(self.state, self._lock)

    def get_label_store(self) -> m14b.InMemoryLabelRegistryStore:
        return self._label_store

    def get_info_posta_backend(self) -> info_posta.InMemoryInfoPostaBackend:
        return self._info_posta

    def get_isds_live_overview(self, *, limit: int = 20) -> dict[str, Any]:
        safe_limit = max(1, min(100, int(limit)))
        with self._lock:
            all_msgs = deepcopy(self.state.get("isds_zprava", []))
            runs = deepcopy(self.state.get("isds_sync_beh", []))
            pw_state = deepcopy(self.state.get("isds_heslo_stav", {}))
        last_run = runs[-1] if runs else None
        databox_id = str(
            (pw_state.get("databox_id") if isinstance(pw_state, Mapping) else "")
            or (last_run.get("databox_id") if isinstance(last_run, Mapping) else "")
            or "w9bbdva"
        )
        exp_raw = str(pw_state.get("password_expires_at") or "").strip() if isinstance(pw_state, Mapping) else ""
        sorted_msgs = sorted(
            all_msgs,
            key=lambda r: (str(r.get("delivery_time") or r.get("created_at") or ""), str(r.get("dm_id") or "")),
            reverse=True,
        )
        stats = {
            "celkem": len(all_msgs),
            "p1": sum(1 for r in all_msgs if str(r.get("priority") or "").upper() == "P1"),
            "camel": sum(1 for r in all_msgs if bool(r.get("camel_flagged"))),
        }
        return {
            "available": True,
            "databox_id": databox_id,
            "password_expires_at": exp_raw,
            "password_days_left": _compute_isds_password_days_left(exp_raw),
            "last_run": last_run,
            "stats": stats,
            "messages": sorted_msgs[:safe_limit],
        }

    def list_pwa_protocols(
        self, *, include_practice: bool = False, technician_id: str | None = None
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = deepcopy(self.state["pwa_protokol"])
        if not include_practice:
            rows = [r for r in rows if not bool(r.get("is_practice"))]
        if technician_id is not None:
            tech = str(technician_id).strip()
            rows = [r for r in rows if str(r.get("technician_id") or "").strip() == tech]
        return rows

    def list_pwa_dispatches(
        self, *, technician_id: str | None = None, target_date: str | None = None
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = deepcopy(self.state.get("terenni_vyjezd", []))
        if technician_id is not None:
            tech = str(technician_id).strip()
            rows = [r for r in rows if str(r.get("technician_id") or "").strip() == tech]
        if target_date is not None:
            day = str(target_date).strip()[:10]
            rows = [r for r in rows if str(r.get("scheduled_date") or "").strip()[:10] == day]
        rows.sort(key=lambda r: (str(r.get("scheduled_date") or ""), str(r.get("dispatch_id") or "")))
        return rows

    def save_pwa_dispatch(self, row: Mapping[str, Any]) -> dict[str, Any]:
        rec = dict(row)
        rec.setdefault("status", "PLANNED")
        rec.setdefault("notes", "")
        rec.setdefault("created_at", datetime.now(timezone.utc).isoformat())
        with self._lock:
            items = self.state.setdefault("terenni_vyjezd", [])
            for idx, existing in enumerate(items):
                if existing.get("dispatch_id") == rec["dispatch_id"]:
                    items[idx] = rec
                    return deepcopy(rec)
            items.append(rec)
            return deepcopy(rec)

    def get_pwa_protocol(self, protocol_id: str) -> dict[str, Any] | None:
        with self._lock:
            for r in self.state["pwa_protokol"]:
                if r.get("protocol_id") == protocol_id or r.get("idempotency_key") == protocol_id:
                    return deepcopy(r)
        return None

    def get_pwa_protocol_by_idempotency(self, idempotency_key: str) -> dict[str, Any] | None:
        with self._lock:
            for r in self.state["pwa_protokol"]:
                if r.get("idempotency_key") == idempotency_key:
                    return deepcopy(r)
        return None

    def save_pwa_protocol(self, row: Mapping[str, Any]) -> bool:
        key = str(row["idempotency_key"])
        with self._lock:
            if any(r["idempotency_key"] == key for r in self.state["pwa_protokol"]):
                return False
            rec = dict(row)
            rec.setdefault("pdf_path", "")
            rec.setdefault("is_practice", False)
            rec.setdefault("created_at", datetime.now(timezone.utc).isoformat())
            self.state["pwa_protokol"].insert(0, rec)
            return True

    def list_van_stock(self, van_code: str = "VAN-01") -> list[dict[str, Any]]:
        return [deepcopy(r) for r in self.state["van_sklad"] if r["van_code"] == van_code]

    def list_all_van_stock(self) -> list[dict[str, Any]]:
        rows = [deepcopy(r) for r in self.state["van_sklad"]]
        rows.sort(key=lambda r: (r["van_code"], r["sku"]))
        return rows

    def list_van_movements(self, limit: int = 20) -> list[dict[str, Any]]:
        return deepcopy(self.state["van_pohyb"][:limit])

    def has_van_receipt_idempotency(self, idempotency_key: str) -> bool:
        marker = f"idem={idempotency_key}"
        for mv in self.state["van_pohyb"]:
            if str(mv.get("spis_id") or "").startswith("PRIJEM") and marker in str(mv.get("issued_by") or ""):
                return True
        return False

    def apply_van_receipt(
        self,
        *,
        van_code: str,
        sku: str,
        name: str,
        unit: str,
        gtin: str,
        lot: str,
        unit_cost_czk: Decimal,
        is_cable_drum: bool,
        new_qty: Decimal,
        new_remaining_mm: int,
        received_qty: Decimal,
        length_mm: int,
        batch_cost_czk: Decimal,
        receipt_ref: str,
        received_by: str,
    ) -> None:
        updated = False
        for item in self.state["van_sklad"]:
            if item["van_code"] == van_code and item["sku"] == sku:
                item["qty"] = float(new_qty)
                item["remaining_mm"] = int(new_remaining_mm)
                if unit_cost_czk > Decimal("0.00"):
                    item["unit_cost_czk"] = float(unit_cost_czk)
                if gtin:
                    item["gtin"] = gtin
                if lot:
                    item["lot"] = lot
                updated = True
                break
        if not updated:
            self.state["van_sklad"].append(
                {
                    "van_code": van_code,
                    "sku": sku,
                    "gtin": gtin,
                    "lot": lot,
                    "name": name,
                    "unit": unit,
                    "qty": float(new_qty),
                    "unit_cost_czk": float(unit_cost_czk),
                    "is_cable_drum": bool(is_cable_drum),
                    "remaining_mm": int(new_remaining_mm),
                }
            )
        next_id = max((int(m.get("id", 0)) for m in self.state["van_pohyb"]), default=0) + 1
        self.state["van_pohyb"].insert(
            0,
            {
                "id": next_id,
                "van_code": van_code,
                "spis_id": receipt_ref,
                "sku": sku,
                "qty": float(received_qty),
                "length_mm": int(length_mm),
                "batch_cost_czk": float(batch_cost_czk),
                "issued_by": received_by,
                "movement_type": "PRIJEM",
                "created_at": datetime.now(timezone.utc).isoformat(),
            },
        )

    def apply_van_issue(
        self,
        *,
        van_code: str,
        sku: str,
        spis_id: str,
        new_qty: Decimal | None = None,
        new_remaining_mm: int | None = None,
        issued_qty: Decimal,
        length_mm: int,
        batch_cost_czk: Decimal,
        issued_by: str,
        is_cable_drum: bool | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            target = None
            for item in self.state["van_sklad"]:
                if item["van_code"] == van_code and item["sku"] == sku:
                    target = item
                    break
            if target is None:
                raise m14a.VanWmsProblem(
                    404,
                    f"Položka {sku} nebyla ve vozidle {van_code} nalezena.",
                    error_code="POLOZKA_NENALEZENA",
                )
            drum = bool(target.get("is_cable_drum")) if is_cable_drum is None else bool(is_cable_drum)
            unit_cost = Decimal(str(target.get("unit_cost_czk") or "0.00"))
            if drum:
                req_mm = int(length_mm)
                cur_mm = int(target.get("remaining_mm") or 0)
                if req_mm <= 0 or cur_mm < req_mm:
                    raise m14a.VanWmsProblem(
                        422,
                        f"Nedostatečná délka na bubnu {sku} ve vozidle {van_code} (zbývá {cur_mm} mm, požadováno {req_mm} mm).",
                        error_code="NEDOSTATEK_ZASOB",
                    )
                after_mm = cur_mm - req_mm
                after_qty = (Decimal(after_mm) / Decimal("1000")).quantize(Decimal("0.001"))
                real_issued_qty = (Decimal(req_mm) / Decimal("1000")).quantize(Decimal("0.001"))
                real_cost = (real_issued_qty * unit_cost).quantize(Decimal("0.01"))
                target["remaining_mm"] = after_mm
                target["qty"] = float(after_qty)
            else:
                req_qty = Decimal(str(issued_qty))
                cur_qty = Decimal(str(target.get("qty") or "0"))
                if req_qty <= Decimal("0") or cur_qty < req_qty:
                    raise m14a.VanWmsProblem(
                        422,
                        f"Nedostatek zásob {sku} ve vozidle {van_code} (zbývá {cur_qty}, požadováno {req_qty}).",
                        error_code="NEDOSTATEK_ZASOB",
                    )
                after_qty = (cur_qty - req_qty).quantize(Decimal("0.001"))
                after_mm = int(target.get("remaining_mm") or 0)
                real_issued_qty = req_qty
                real_cost = (real_issued_qty * unit_cost).quantize(Decimal("0.01"))
                target["qty"] = float(after_qty)
                req_mm = 0

            next_id = max((int(m.get("id", 0)) for m in self.state["van_pohyb"]), default=0) + 1
            self.state["van_pohyb"].insert(
                0,
                {
                    "id": next_id,
                    "van_code": van_code,
                    "spis_id": spis_id,
                    "sku": sku,
                    "qty": float(real_issued_qty),
                    "length_mm": int(req_mm),
                    "batch_cost_czk": float(real_cost),
                    "issued_by": issued_by,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                },
            )
            return {
                "qty": float(after_qty),
                "remaining_mm": int(after_mm),
                "issued_qty": float(real_issued_qty),
                "length_mm": int(req_mm),
                "batch_cost_czk": str(real_cost),
                "movement_id": next_id,
            }

    def list_meridla(self) -> list[dict[str, Any]]:
        return [deepcopy(v) for v in self.state["meridla"].values()]

    def get_meridlo(self, evidencni_cislo: str) -> dict[str, Any] | None:
        row = self.state["meridla"].get(evidencni_cislo)
        return deepcopy(row) if row else None

    def list_dilna_verifications(self) -> list[dict[str, Any]]:
        with self._lock:
            return deepcopy(self.state["dilna_overeni"])

    def allocate_dilna_verification_id(self) -> str:
        with self._lock:
            existing_ids = {str(r.get("verification_id") or "") for r in self.state["dilna_overeni"]}
            while True:
                self._dilna_ver_seq += 1
                cand = f"VER-S4-{self._dilna_ver_seq:06d}"
                if cand not in existing_ids:
                    return cand

    def has_workshop_competence(self, person_no: int) -> bool:
        today_iso = date.today().isoformat()
        with self._lock:
            for rec in self.state.get("dilna_zpusobilost", []):
                if int(rec.get("person_no") or 0) == int(person_no):
                    if not bool(rec.get("active", True)):
                        return False
                    valid_until = str(rec.get("valid_until") or "").strip()[:10]
                    return bool(valid_until and valid_until >= today_iso)
        return False

    def grant_workshop_competence(
        self, *, person_no: int, certificate_no: str, valid_until: str, active: bool = True, granted_by: str = "1001"
    ) -> None:
        with self._lock:
            rows = self.state.setdefault("dilna_zpusobilost", [])
            entry = {
                "person_no": int(person_no),
                "certificate_no": str(certificate_no),
                "scope": "dilna_s4",
                "valid_until": str(valid_until)[:10],
                "active": bool(active),
                "granted_by": str(granted_by),
            }
            for idx, r in enumerate(rows):
                if int(r.get("person_no") or 0) == int(person_no):
                    rows[idx] = entry
                    return
            rows.append(entry)

    def save_dilna_verification(self, row: Mapping[str, Any]) -> None:
        ver_id = str(row["verification_id"]).strip()
        with self._lock:
            if any(str(r.get("verification_id") or "") == ver_id for r in self.state["dilna_overeni"]):
                raise m14b.TerminalProblem(
                    409,
                    f"Protokol kusového ověření '{ver_id}' již existuje (porušení unikátní identity).",
                    error_code="DUPLICITNI_ID_OVERENI",
                )
            rec = dict(row)
            rec.setdefault("created_at", datetime.now(timezone.utc).isoformat())
            self.state["dilna_overeni"].insert(0, rec)

    def update_dilna_verification_declaration_status(self, verification_id: str, declaration_status: str) -> None:
        ver_id = str(verification_id).strip()
        with self._lock:
            for rec in self.state["dilna_overeni"]:
                if str(rec.get("verification_id") or "") == ver_id:
                    rec["declaration_status"] = str(declaration_status).strip().upper()
                    break

    def get_dilna_unit_state(self, unit_id: str) -> dict[str, Any] | None:
        with self._lock:
            raw = self.state.setdefault("dilna_stitek_stav", {}).get(str(unit_id).strip())
            return deepcopy(raw) if isinstance(raw, dict) else None

    def save_dilna_unit_state(self, unit_id: str, unit_state: Mapping[str, Any]) -> None:
        with self._lock:
            self.state.setdefault("dilna_stitek_stav", {})[str(unit_id).strip()] = deepcopy(dict(unit_state))

    def get_dilna_verification(self, verification_id: str) -> dict[str, Any] | None:
        vid = str(verification_id or "").strip().upper()
        with self._lock:
            for rec in self.state["dilna_overeni"]:
                if str(rec.get("verification_id") or "").strip().upper() == vid:
                    return deepcopy(rec)
        return None

    def find_dilna_unit_states_by_sn(self, switchboard_sn: str) -> list[dict[str, Any]]:
        sn_u = str(switchboard_sn or "").strip().upper()
        with self._lock:
            out: list[dict[str, Any]] = []
            for ust in self.state.setdefault("dilna_stitek_stav", {}).values():
                u = ust.get("unit") if isinstance(ust.get("unit"), Mapping) else {}
                if str(u.get("serial_number") or "").strip().upper() == sn_u:
                    out.append(deepcopy(ust))
            return out

    def find_dilna_unit_state_by_label_id(self, label_id: str) -> dict[str, Any] | None:
        wanted = str(label_id or "").strip()
        if not wanted:
            return None
        with self._lock:
            for ust in self.state.setdefault("dilna_stitek_stav", {}).values():
                u = ust.get("unit") if isinstance(ust.get("unit"), Mapping) else {}
                cands = list((u.get("label_jobs") or {}).values()) + list(reversed(u.get("label_history") or []))
                for cand in cands:
                    if isinstance(cand, Mapping) and str(cand.get("label_id") or "") == wanted:
                        return deepcopy(ust)
        return None

    def list_dilna_unit_states(self) -> list[dict[str, Any]]:
        with self._lock:
            vals = list(self.state.setdefault("dilna_stitek_stav", {}).values())
            return deepcopy(vals)

    def commit_dilna_stitek_tx(
        self,
        *,
        unit_id: str,
        label_records: Sequence[dict[str, Any]],
        unit_state: Mapping[str, Any],
        expected_state_version: int,
        verification_decl_updates: Sequence[tuple[str, str]] = (),
        require_latest_ver_ok: bool = False,
    ) -> None:
        uid = str(unit_id).strip()
        with self._lock:
            stav_map = self.state.setdefault("dilna_stitek_stav", {})
            existing = stav_map.get(uid)
            if not isinstance(existing, dict):
                raise m14b.TerminalProblem(404, f"Rozváděč '{uid}' nenalezen.", error_code="ROZVADEC_NENALEZEN")
            ex_u = existing.get("unit") if isinstance(existing.get("unit"), dict) else {}
            new_u = unit_state.get("unit") if isinstance(unit_state.get("unit"), Mapping) else {}
            if ex_u.get("case_id") != new_u.get("case_id") or ex_u.get("manufacturer_name") != new_u.get("manufacturer_name"):
                raise m14b.TerminalProblem(
                    409,
                    "Rozváděč s tímto unit_id již patří jinému spisu nebo výrobci.",
                    error_code="KUS_NELZE_PREPISOVAT",
                )
            cur_ver = int(existing.get("state_version") or 1)
            if cur_ver != int(expected_state_version):
                raise m14b.TerminalProblem(
                    409,
                    "Souběžný zápis nebo duplicitní tisk na stejném rozváděči byl odmítnut — obnovte stav kusu.",
                    error_code="KONFLIKT_SOUBEZNEHO_TISKU",
                )
            if require_latest_ver_ok:
                sn_u = str(ex_u.get("serial_number") or "").upper()
                spis_u = str(ex_u.get("case_id") or "").upper()
                mfr_u = str(ex_u.get("manufacturer_name") or "").strip().casefold()
                latest_ov = None
                for ov in self.state["dilna_overeni"]:
                    pj = ov.get("payload_json") if isinstance(ov.get("payload_json"), Mapping) else {}
                    ov_uid = str(pj.get("unit_id") or "").strip()
                    if ov_uid == uid or (
                        not ov_uid
                        and str(ov.get("switchboard_sn") or "").upper() == sn_u
                        and str(ov.get("spis_id") or "").upper() == spis_u
                        and str(pj.get("manufacturer_name") or "Polarita s.r.o.").strip().casefold() == mfr_u
                    ):
                        latest_ov = ov
                        break
                if latest_ov is None or str(latest_ov.get("verdict") or "") != "VYHOVUJE" or str(latest_ov.get("declaration_status") or "") != "SIGNED":
                    raise m14b.TerminalProblem(
                        422,
                        "Nejnovější kusové ověření rozváděče v databázi nevyhovělo nebo nemá podepsané prohlášení — operace se štítkem je zablokována.",
                        error_code="NEJNOVJESI_OVERENI_NEVYHOVUJE",
                    )
            snap_rows = deepcopy(self._label_store.rows)
            snap_stav = deepcopy(stav_map)
            snap_overeni = deepcopy(self.state["dilna_overeni"])
            try:
                if label_records:
                    self._label_store.upsert_labels_atomic(list(label_records))
                new_state = deepcopy(dict(unit_state))
                new_state["state_version"] = cur_ver + 1
                stav_map[uid] = new_state
                for vid, dstat in verification_decl_updates:
                    for rec in self.state["dilna_overeni"]:
                        if str(rec.get("verification_id") or "") == str(vid).strip():
                            rec["declaration_status"] = str(dstat).strip().upper()
            except Exception:
                self._label_store.rows = snap_rows
                self.state["dilna_stitek_stav"] = snap_stav
                self.state["dilna_overeni"] = snap_overeni
                raise

    def commit_dilna_zkouska_tx(
        self,
        *,
        verification_row: Mapping[str, Any],
        unit_id: str,
        unit_state: Mapping[str, Any],
        expected_state_version: int | None,
        revoked_label_records: Sequence[dict[str, Any]] = (),
        verification_decl_updates: Sequence[tuple[str, str]] = (),
        extra_unit_state_updates: Sequence[tuple[str, Mapping[str, Any], int | None]] = (),
    ) -> None:
        uid = str(unit_id).strip()
        ver_id = str(verification_row["verification_id"]).strip()
        with self._lock:
            stav_map = self.state.setdefault("dilna_stitek_stav", {})
            existing = stav_map.get(uid)
            new_u = unit_state.get("unit") if isinstance(unit_state.get("unit"), Mapping) else {}
            if expected_state_version is None:
                if isinstance(existing, dict):
                    ex_u = existing.get("unit") if isinstance(existing.get("unit"), dict) else {}
                    if ex_u.get("case_id") != new_u.get("case_id") or ex_u.get("manufacturer_name") != new_u.get("manufacturer_name"):
                        raise m14b.TerminalProblem(
                            409,
                            "Rozváděč s tímto unit_id již patří jinému spisu nebo výrobci.",
                            error_code="KUS_NELZE_PREPISOVAT",
                        )
                    raise m14b.TerminalProblem(
                        409,
                        "Souběžné první založení téhož rozváděče bylo odmítnuto — obnovte stav kusu.",
                        error_code="KONFLIKT_SOUBEZNEHO_TISKU",
                    )
                next_ver = 1
            else:
                if not isinstance(existing, dict):
                    raise m14b.TerminalProblem(
                        409,
                        "Souběžná změna rozváděče — opakujte akci po obnovení stavu.",
                        error_code="KONFLIKT_SOUBEZNEHO_TISKU",
                    )
                ex_u = existing.get("unit") if isinstance(existing.get("unit"), dict) else {}
                if ex_u.get("case_id") != new_u.get("case_id") or ex_u.get("manufacturer_name") != new_u.get("manufacturer_name"):
                    raise m14b.TerminalProblem(
                        409,
                        "Rozváděč s tímto unit_id již patří jinému spisu nebo výrobci.",
                        error_code="KUS_NELZE_PREPISOVAT",
                    )
                cur_ver = int(existing.get("state_version") or 1)
                if cur_ver != int(expected_state_version):
                    raise m14b.TerminalProblem(
                        409,
                        "Souběžná změna rozváděče — opakujte akci po obnovení stavu.",
                        error_code="KONFLIKT_SOUBEZNEHO_TISKU",
                    )
                next_ver = cur_ver + 1
            if any(str(r.get("verification_id") or "") == ver_id for r in self.state["dilna_overeni"]):
                raise m14b.TerminalProblem(
                    409,
                    f"Protokol kusového ověření '{ver_id}' již existuje (porušení unikátní identity).",
                    error_code="DUPLICITNI_ID_OVERENI",
                )
            snap_rows = deepcopy(self._label_store.rows)
            snap_stav = deepcopy(stav_map)
            snap_overeni = deepcopy(self.state["dilna_overeni"])
            try:
                if revoked_label_records:
                    self._label_store.upsert_labels_atomic(list(revoked_label_records))
                rec = dict(verification_row)
                rec.setdefault("created_at", datetime.now(timezone.utc).isoformat())
                self.state["dilna_overeni"].insert(0, rec)
                for vid, dstat in verification_decl_updates:
                    for ov in self.state["dilna_overeni"]:
                        if str(ov.get("verification_id") or "") == str(vid).strip():
                            ov["declaration_status"] = str(dstat).strip().upper()
                new_state = deepcopy(dict(unit_state))
                new_state["state_version"] = next_ver
                stav_map[uid] = new_state
                for ex_uid, ex_state, ex_exp_ver in extra_unit_state_updates:
                    ex_uid_c = str(ex_uid).strip()
                    ex_cur = stav_map.get(ex_uid_c)
                    if ex_exp_ver is not None and isinstance(ex_cur, dict) and int(ex_cur.get("state_version") or 1) != int(ex_exp_ver):
                        raise m14b.TerminalProblem(
                            409,
                            "Souběžná změna staršího záznamu rozváděče — opakujte akci.",
                            error_code="KONFLIKT_SOUBEZNEHO_TISKU",
                        )
                    ex_copy = deepcopy(dict(ex_state))
                    ex_copy["state_version"] = (int(ex_exp_ver) + 1) if ex_exp_ver is not None else 1
                    stav_map[ex_uid_c] = ex_copy
            except Exception:
                self._label_store.rows = snap_rows
                self.state["dilna_stitek_stav"] = snap_stav
                self.state["dilna_overeni"] = snap_overeni
                raise

    def list_pujcovna_reservations(self) -> list[dict[str, Any]]:
        with self._lock:
            return deepcopy(self.state["pujcovna_rezervace"])

    def save_pujcovna_reservation(self, row: Mapping[str, Any]) -> None:
        asset_code = str(row["asset_code"]).strip().upper()
        d_from = date.fromisoformat(str(row["date_from"])[:10])
        d_to = date.fromisoformat(str(row["date_to"])[:10])
        if d_to <= d_from:
            raise m14b.TerminalProblem(
                400,
                "Datum konce rezervace musí být po datu začátku.",
                error_code="NEPLATNY_ROZSAH_DAT",
            )
        with self._lock:
            for existing in self.state["pujcovna_rezervace"]:
                if str(existing.get("asset_code", "")).upper() != asset_code:
                    continue
                if str(existing.get("status", "")).upper() not in {"ACTIVE", "CONFIRMED", "HELD"}:
                    continue
                ex_from = date.fromisoformat(str(existing["date_from"])[:10])
                ex_to = date.fromisoformat(str(existing["date_to"])[:10])
                if d_from < ex_to and ex_from < d_to:
                    raise m14b.TerminalProblem(
                        409,
                        f"Přístroj {asset_code} je již rezervován v termínu {ex_from.isoformat()} až {ex_to.isoformat()} ({existing['reservation_id']}).",
                        error_code="KOLIZE_REZERVACE",
                    )
            rec = dict(row)
            rec.setdefault("created_at", datetime.now(timezone.utc).isoformat())
            self.state["pujcovna_rezervace"].insert(0, rec)

    def list_svj_permissions(self, user_email: str) -> list[dict[str, str]]:
        norm = (user_email or "").strip().lower()
        with self._lock:
            return [
                deepcopy(p)
                for p in self.state.get("svj_opravneni", [])
                if str(p.get("user_email") or "").strip().lower() == norm
            ]

    def grant_svj_permission(self, *, user_email: str, org_id: str, building_id: str, role: str = "svj-vybor") -> None:
        norm = user_email.strip().lower()
        with self._lock:
            for p in self.state.setdefault("svj_opravneni", []):
                if p["user_email"].lower() == norm and p["org_id"] == org_id and p["building_id"] == building_id:
                    return
            self.state["svj_opravneni"].append({
                "user_email": norm,
                "org_id": org_id,
                "building_id": building_id,
                "role": role,
            })

    def list_svj_requests(
        self,
        *,
        allowed_pairs: Sequence[tuple[str, str]] | None = None,
        building_id: str | None = None,
        org_id: str | None = None,
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = deepcopy(self.state["svj_pozadavek"])
        if allowed_pairs is not None:
            allowed_set = {(str(o), str(b)) for o, b in allowed_pairs}
            rows = [r for r in rows if (str(r["org_id"]), str(r["building_id"])) in allowed_set]
        if building_id:
            rows = [r for r in rows if str(r["building_id"]) == building_id]
        if org_id:
            rows = [r for r in rows if str(r["org_id"]) == org_id]
        return rows

    def save_svj_request(self, row: Mapping[str, Any]) -> None:
        rec = dict(row)
        rec.setdefault("created_at", datetime.now(timezone.utc).isoformat())
        self.state["svj_pozadavek"].insert(0, rec)

    def list_jednoklik_tokens(self) -> list[dict[str, Any]]:
        return deepcopy(self.state["jednoklik_token"])

    def get_jednoklik_token(self, token_value: str) -> dict[str, Any] | None:
        for row in self.state["jednoklik_token"]:
            if row["token_value"] == token_value:
                return deepcopy(row)
        return None

    def save_jednoklik_token(self, row: Mapping[str, Any]) -> None:
        self.state["jednoklik_token"].insert(0, dict(row))

    def consume_jednoklik_token(
        self, token_value: str, *, confirmed_ip: str, evidence_sha256: str
    ) -> dict[str, Any] | None:
        for row in self.state["jednoklik_token"]:
            if row["token_value"] == token_value and row["status"] == "ACTIVE":
                row["status"] = "USED"
                row["confirmed_ip"] = confirmed_ip
                row["evidence_sha256"] = evidence_sha256
                row["used_at"] = datetime.now(timezone.utc).isoformat()
                return deepcopy(row)
        return None

    def list_nabidka_selections(self) -> list[dict[str, Any]]:
        with self._lock:
            return deepcopy(self.state["nabidka_vyber"])

    def get_nabidka_selection_by_idempotency(self, idempotency_key: str) -> dict[str, Any] | None:
        key = str(idempotency_key or "").strip()
        if not key:
            return None
        with self._lock:
            for row in self.state["nabidka_vyber"]:
                if str(row.get("idempotency_key") or "") == key:
                    return deepcopy(row)
        return None

    def save_nabidka_selection(self, row: Mapping[str, Any]) -> None:
        rec = dict(row)
        rec.setdefault("idempotency_key", "")
        rec.setdefault("handover_status", "PENDING")
        rec.setdefault("created_at", datetime.now(timezone.utc).isoformat())
        with self._lock:
            items = self.state["nabidka_vyber"]
            for idx, existing in enumerate(items):
                if existing.get("selection_id") == rec["selection_id"] or (
                    rec["idempotency_key"] and existing.get("idempotency_key") == rec["idempotency_key"]
                ):
                    merged = {**existing, **rec}
                    items[idx] = merged
                    return
            items.insert(0, rec)

    def submit_decisions_proposal(
        self, proposal: Mapping[str, Any], *, idempotency_key: str
    ) -> dict[str, Any]:
        key = str(idempotency_key or "").strip()
        if not key:
            raise ValueError("Chybí idempotency_key pro předání návrhu do Decisions.")
        with self._lock:
            items = self.state.setdefault("decisions_navrh", [])
            for existing in items:
                if str(existing.get("idempotency_key") or "") == key:
                    return {
                        "ok": True,
                        "decision_id": existing["decision_id"],
                        "decisions_ref": existing["decision_id"],
                        "status": existing.get("status") or "pending",
                        "deduplicated": True,
                    }
            dec_id = str(proposal.get("proposal_id") or f"DEC-M16-{secrets.token_hex(5).upper()}").strip()
            rec = {
                "decision_id": dec_id,
                "idempotency_key": key,
                "proposal_type": str(proposal.get("operation") or "CONTRACT_PROPOSAL"),
                "spis_id": str(proposal.get("case_id") or ""),
                "status": str(proposal.get("status") or "pending"),
                "payload_json": deepcopy(dict(proposal)),
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            items.insert(0, rec)
            return {
                "ok": True,
                "decision_id": dec_id,
                "decisions_ref": dec_id,
                "status": rec["status"],
                "deduplicated": False,
            }

    def get_decisions_proposal(self, decision_id: str) -> dict[str, Any] | None:
        did = str(decision_id or "").strip()
        if not did:
            return None
        with self._lock:
            for item in self.state.get("decisions_navrh", []):
                if str(item.get("decision_id") or "") == did:
                    return deepcopy(item)
        return None

    def list_ocr_invoices(self) -> list[dict[str, Any]]:
        return deepcopy(self.state["prijata_faktura_ocr"])

    def get_ocr_invoice(self, invoice_id: str) -> dict[str, Any] | None:
        for row in self.state["prijata_faktura_ocr"]:
            if row["invoice_id"] == invoice_id:
                return deepcopy(row)
        return None

    def update_ocr_invoice(
        self,
        invoice_id: str,
        *,
        substantive_status: str,
        liquidity_status: str,
        uol_xml_sha256: str,
        decisions_ref: str,
        substantive_actor: str | None = None,
        substantive_at: str | None = None,
        substantive_decisions_ref: str | None = None,
        liquidity_actor: str | None = None,
        liquidity_at: str | None = None,
        liquidity_decisions_ref: str | None = None,
    ) -> None:
        with self._lock:
            for row in self.state["prijata_faktura_ocr"]:
                if row["invoice_id"] == invoice_id:
                    row["substantive_status"] = substantive_status
                    row["liquidity_status"] = liquidity_status
                    row["uol_xml_sha256"] = uol_xml_sha256
                    row["decisions_ref"] = decisions_ref
                    if substantive_actor is not None:
                        row["substantive_actor"] = substantive_actor
                    if substantive_at is not None:
                        row["substantive_at"] = substantive_at
                    if substantive_decisions_ref is not None:
                        row["substantive_decisions_ref"] = substantive_decisions_ref
                    if liquidity_actor is not None:
                        row["liquidity_actor"] = liquidity_actor
                    if liquidity_at is not None:
                        row["liquidity_at"] = liquidity_at
                    if liquidity_decisions_ref is not None:
                        row["liquidity_decisions_ref"] = liquidity_decisions_ref
                    return

    def record_ocr_decision(
        self,
        *,
        decision_id: str,
        invoice_id: str,
        step: str,
        decision: str,
        actor_id: str,
        note: str = "",
    ) -> dict[str, Any]:
        rec = {
            "decision_id": decision_id,
            "invoice_id": invoice_id,
            "step": step,
            "decision": decision,
            "actor_id": actor_id,
            "note": note,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        with self._lock:
            self.state.setdefault("ocr_rozhodnuti", []).insert(0, rec)
        return deepcopy(rec)

    def apply_ocr_decision_atomic(
        self,
        *,
        decision_id: str,
        invoice_id: str,
        step: str,
        decision: str,
        actor_id: str,
        note: str = "",
        substantive_status: str,
        liquidity_status: str,
        uol_xml_sha256: str,
        decisions_ref: str,
        substantive_actor: str | None = None,
        substantive_at: str | None = None,
        substantive_decisions_ref: str | None = None,
        liquidity_actor: str | None = None,
        liquidity_at: str | None = None,
        liquidity_decisions_ref: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            target = next((r for r in self.state["prijata_faktura_ocr"] if r["invoice_id"] == invoice_id), None)
            if target is None:
                raise KeyError(f"Faktura {invoice_id} nenalezena.")
            rec = {
                "decision_id": decision_id,
                "invoice_id": invoice_id,
                "step": step,
                "decision": decision,
                "actor_id": actor_id,
                "note": note,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            self.state.setdefault("ocr_rozhodnuti", []).insert(0, rec)
            target["substantive_status"] = substantive_status
            target["liquidity_status"] = liquidity_status
            target["uol_xml_sha256"] = uol_xml_sha256
            target["decisions_ref"] = decisions_ref
            if substantive_actor is not None:
                target["substantive_actor"] = substantive_actor
            if substantive_at is not None:
                target["substantive_at"] = substantive_at or None
            if substantive_decisions_ref is not None:
                target["substantive_decisions_ref"] = substantive_decisions_ref
            if liquidity_actor is not None:
                target["liquidity_actor"] = liquidity_actor
            if liquidity_at is not None:
                target["liquidity_at"] = liquidity_at or None
            if liquidity_decisions_ref is not None:
                target["liquidity_decisions_ref"] = liquidity_decisions_ref
            return deepcopy(rec)

    def list_ocr_decisions(self, invoice_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            rows = deepcopy(self.state.get("ocr_rozhodnuti", []))
        if invoice_id is not None:
            rows = [r for r in rows if r["invoice_id"] == invoice_id]
        return rows

    def get_latest_accounting_balance(self) -> dict[str, Any]:
        with self._lock:
            snaps = deepcopy(self.state.get("ucetni_zustatek", []))
        if not snaps:
            return {"verified_snapshot": None, "account_snapshots": [], "last_data_at": None}
        snaps.sort(key=_balance_sort_key, reverse=True)
        last_at = snaps[0].get("as_of")
        return _aggregate_verified_balance_snapshots(snaps, last_at)

    def set_accounting_balance(
        self,
        *,
        balance_czk: Decimal | str | float,
        min_reserve_czk: Decimal | str | float = Decimal("250000.00"),
        source_name: str = "ucto_banka",
        as_of: str | None = None,
        verified: bool = True,
    ) -> dict[str, Any]:
        with self._lock:
            snaps = self.state.setdefault("ucetni_zustatek", [])
            next_id = max((int(s.get("id") or 0) for s in snaps), default=0) + 1
            rec = {
                "id": next_id,
                "balance_czk": str(Decimal(str(balance_czk)).quantize(Decimal("0.01"))),
                "min_reserve_czk": str(Decimal(str(min_reserve_czk)).quantize(Decimal("0.01"))),
                "source_name": source_name,
                "as_of": as_of or datetime.now(timezone.utc).isoformat(),
                "verified": bool(verified),
            }
            snaps.append(rec)
            return deepcopy(rec)

    def list_issued_invoices(self) -> list[dict[str, Any]]:
        with self._lock:
            return deepcopy(self.state.get("vydana_faktura", []))

    def save_issued_invoice(self, row: Mapping[str, Any]) -> None:
        with self._lock:
            items = self.state.setdefault("vydana_faktura", [])
            for idx, existing in enumerate(items):
                if existing["invoice_id"] == row["invoice_id"]:
                    items[idx] = dict(row)
                    return
            items.append(dict(row))

    def list_four_axis_cases(self) -> list[dict[str, Any]]:
        return deepcopy(self.state["spis_ctyri_osy"])

    def update_four_axis_case(
        self, spis_id: str, *, axis: str, new_state: str, billed_amount_czk: Decimal | None = None
    ) -> dict[str, Any] | None:
        for row in self.state["spis_ctyri_osy"]:
            if row["spis_id"] == spis_id:
                row[axis] = new_state
                if billed_amount_czk is not None:
                    row["billed_amount_czk"] = float(billed_amount_czk)
                row["updated_at"] = datetime.now(timezone.utc).isoformat()
                return deepcopy(row)
        return None

    def list_bom_versions(self, bom_id: str | None = None) -> list[dict[str, Any]]:
        rows = [
            deepcopy(r)
            for r in self.state["bom_verze"]
            if bom_id is None or r["bom_id"] == bom_id
        ]
        rows.sort(key=lambda r: (r["bom_id"], int(r["version_no"])))
        return rows

    def save_bom_version(self, row: Mapping[str, Any]) -> None:
        rec = dict(row)
        rec.setdefault("created_at", datetime.now(timezone.utc).isoformat())
        self.state["bom_verze"].append(rec)

    def list_exam_terms(
        self,
        course_code: str | None = None,
        *,
        active_only: bool = True,
    ) -> list[dict[str, Any]]:
        return self._terminy.list_exam_terms(course_code=course_code, active_only=active_only)

    def get_exam_term(self, term_ref: str) -> dict[str, Any] | None:
        return self._terminy.get_exam_term(term_ref)

    def create_exam_term(self, term: Mapping[str, Any]) -> dict[str, Any]:
        return self._terminy.create_exam_term(term)

    def upsert_exam_term(self, term: Mapping[str, Any]) -> dict[str, Any]:
        return self._terminy.upsert_exam_term(term)

    def reschedule_exam_term(
        self,
        term_ref: str,
        *,
        new_date: str | None = None,
        new_start_time: str | None = None,
        new_room: str | None = None,
    ) -> dict[str, Any]:
        return self._terminy.reschedule_exam_term(
            term_ref, new_date=new_date, new_start_time=new_start_time, new_room=new_room
        )

    def cancel_exam_term(self, term_ref: str, *, reason: str = "") -> dict[str, Any]:
        return self._terminy.cancel_exam_term(term_ref, reason=reason)

    def list_waitlist(
        self,
        term_code: str | None = None,
        *,
        course_code: str | None = None,
    ) -> list[dict[str, Any]]:
        return self._terminy.list_waitlist(term_code=term_code, course_code=course_code)

    def record_failed_exam_attempt(
        self,
        *,
        participant_email: str = "",
        ucastnik_kod: str = "",
        course_code: str,
        failed_exam_date: str,
        protocol_no: str = "",
    ) -> dict[str, Any]:
        return self._terminy.record_failed_exam_attempt(
            participant_email=participant_email,
            ucastnik_kod=ucastnik_kod,
            course_code=course_code,
            failed_exam_date=failed_exam_date,
            protocol_no=protocol_no,
        )

    def enroll_waitlist_atomic(
        self,
        *,
        term_code: str = "",
        term_id: str = "",
        expected_term_version: str = "",
        course_name: str = "",
        capacity: int = 12,
        participant_email: str,
        participant_name: str,
        ucastnik_kod: str = "",
        course_code: str = "",
        last_failed_exam_date: str = "",
        previous_failed_dates: Sequence[str] = (),
    ) -> dict[str, Any]:
        return self._terminy.enroll_waitlist_atomic(
            term_code=term_code,
            term_id=term_id,
            expected_term_version=expected_term_version,
            course_name=course_name,
            capacity=capacity,
            participant_email=participant_email,
            participant_name=participant_name,
            ucastnik_kod=ucastnik_kod,
            course_code=course_code,
            last_failed_exam_date=last_failed_exam_date,
            previous_failed_dates=previous_failed_dates,
        )

    def promote_next_waitlist(self, term_ref: str) -> str | None:
        return self._terminy.promote_next_waitlist(term_ref)

    def cancel_waitlist_atomic(
        self,
        *,
        term_code: str = "",
        participant_email: str,
        term_id: str = "",
        expected_term_version: str = "",
    ) -> dict[str, Any]:
        return self._terminy.cancel_waitlist_atomic(
            term_code=term_code,
            participant_email=participant_email,
            term_id=term_id,
            expected_term_version=expected_term_version,
        )

    def enroll_waitlist(
        self,
        *,
        term_code: str,
        course_name: str,
        capacity: int,
        participant_email: str,
        participant_name: str,
        status: str,
    ) -> dict[str, Any]:
        return self._terminy.enroll_waitlist(
            term_code=term_code,
            course_name=course_name,
            capacity=capacity,
            participant_email=participant_email,
            participant_name=participant_name,
            status=status,
        )

    def update_waitlist_status(self, entry_id: int, status: str) -> None:
        self._terminy.update_waitlist_status(entry_id, status)


class PgLhutnikBackend:
    """Produkční PostgreSQL backend proti `db_erp_lhutnik` (schéma `polarita_vlna34`)."""

    def __init__(
        self,
        *,
        vm: str = DEFAULT_PG_VM,
        database: str = DEFAULT_PG_DB,
        timeout: int = 30,
    ) -> None:
        self.vm = vm
        self.database = database
        self.timeout = timeout
        self._skoleni_terminy_ready = False
        self._terminy = terminy_sluzba.PgTerminyService(
            run_sql=self.run_sql,
            query_json=self.query_json,
            schema="polarita_vlna34",
        )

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

    def query_json(self, inner_select_sql: str) -> list[dict[str, Any]]:
        wrapped = (
            "SELECT coalesce(json_agg(t), '[]'::json)::text "
            "FROM (" + inner_select_sql + ") t;"
        )
        raw = self._run_psql(wrapped)
        if not raw:
            return []
        data = json.loads(raw)
        return data if isinstance(data, list) else []

    def run_sql(self, sql_stmt: str) -> str:
        return self._run_psql(sql_stmt)

    # --- M-13 PWA ---
    def list_pwa_protocols(
        self, *, include_practice: bool = False, technician_id: str | None = None
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        if not include_practice:
            clauses.append("COALESCE(is_practice, FALSE) = FALSE")
        if technician_id is not None:
            clauses.append("technician_id = " + _sql_id(technician_id))
        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return self.query_json(
            "SELECT idempotency_key, spis_id, protocol_id, dispatch_type, technician_id, "
            "meter_evidencni_cislo, photos_count, protocol_sha256, pdf_path, status, "
            "COALESCE(is_practice, FALSE) AS is_practice, payload, created_at "
            "FROM polarita_vlna34.pwa_protokol" + where_sql + " ORDER BY created_at DESC LIMIT 50"
        )

    def list_pwa_dispatches(
        self, *, technician_id: str | None = None, target_date: str | None = None
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        if technician_id is not None:
            clauses.append("technician_id = " + _sql_id(technician_id))
        if target_date is not None:
            clauses.append("scheduled_date = " + _sql_date(str(target_date)[:10]) + "::date")
        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return self.query_json(
            "SELECT dispatch_id, spis_id, dispatch_type, technician_id, "
            "scheduled_date::text AS scheduled_date, object_name, meter_code, status, notes, created_at "
            "FROM polarita_vlna34.terenni_vyjezd" + where_sql + " ORDER BY scheduled_date ASC, dispatch_id ASC LIMIT 100"
        )

    def save_pwa_dispatch(self, row: Mapping[str, Any]) -> dict[str, Any]:
        sql = (
            "INSERT INTO polarita_vlna34.terenni_vyjezd ("
            "dispatch_id, spis_id, dispatch_type, technician_id, scheduled_date, object_name, meter_code, status, notes"
            ") VALUES ("
            + ", ".join([
                _sql_id(row["dispatch_id"]),
                _sql_id(row["spis_id"]),
                _sql_id(row["dispatch_type"]),
                _sql_id(row["technician_id"]),
                _sql_date(str(row["scheduled_date"])[:10]) + "::date",
                _sql_lit(row["object_name"]),
                _sql_lit(row.get("meter_code") or ""),
                _sql_id(row.get("status") or "PLANNED"),
                _sql_lit(row.get("notes") or ""),
            ])
            + ") ON CONFLICT (dispatch_id) DO UPDATE SET "
            "technician_id = EXCLUDED.technician_id, scheduled_date = EXCLUDED.scheduled_date, "
            "object_name = EXCLUDED.object_name, meter_code = EXCLUDED.meter_code, "
            "status = EXCLUDED.status, notes = EXCLUDED.notes "
            "RETURNING dispatch_id;"
        )
        self.run_sql(sql)
        return dict(row)

    def get_pwa_protocol(self, protocol_id: str) -> dict[str, Any] | None:
        rows = self.query_json(
            "SELECT idempotency_key, spis_id, protocol_id, dispatch_type, technician_id, "
            "meter_evidencni_cislo, photos_count, protocol_sha256, pdf_path, status, "
            "COALESCE(is_practice, FALSE) AS is_practice, payload, created_at "
            "FROM polarita_vlna34.pwa_protokol "
            "WHERE protocol_id = " + _sql_id(protocol_id) + " OR idempotency_key = " + _sql_id(protocol_id) + " "
            "ORDER BY created_at DESC LIMIT 1"
        )
        return rows[0] if rows else None

    def get_pwa_protocol_by_idempotency(self, idempotency_key: str) -> dict[str, Any] | None:
        rows = self.query_json(
            "SELECT idempotency_key, spis_id, protocol_id, dispatch_type, technician_id, "
            "meter_evidencni_cislo, photos_count, protocol_sha256, pdf_path, status, "
            "COALESCE(is_practice, FALSE) AS is_practice, payload, created_at "
            "FROM polarita_vlna34.pwa_protokol WHERE idempotency_key = "
            + _sql_id(idempotency_key)
            + " LIMIT 1"
        )
        return rows[0] if rows else None

    def save_pwa_protocol(self, row: Mapping[str, Any]) -> bool:
        sql = (
            "INSERT INTO polarita_vlna34.pwa_protokol ("
            "idempotency_key, spis_id, protocol_id, dispatch_type, technician_id, "
            "meter_evidencni_cislo, photos_count, protocol_sha256, pdf_path, status, is_practice, payload"
            ") VALUES ("
            + ", ".join([
                _sql_id(row["idempotency_key"]),
                _sql_id(row["spis_id"]),
                _sql_id(row["protocol_id"]),
                _sql_id(row["dispatch_type"]),
                _sql_id(row["technician_id"]),
                _sql_id(row["meter_evidencni_cislo"]),
                _sql_int(row["photos_count"]),
                _sql_lit(row["protocol_sha256"]),
                _sql_lit(row.get("pdf_path") or ""),
                _sql_id(row["status"]),
                _sql_bool(bool(row.get("is_practice"))),
                _sql_json(row.get("payload") or {}),
            ])
            + ") ON CONFLICT (idempotency_key) DO NOTHING RETURNING idempotency_key;"
        )
        return bool(self.run_sql(sql))

    # --- M-14a VAN WMS ---
    def list_van_stock(self, van_code: str = "VAN-01") -> list[dict[str, Any]]:
        return self.query_json(
            "SELECT van_code, sku, gtin, lot, name, unit, qty, unit_cost_czk, is_cable_drum, remaining_mm "
            "FROM polarita_vlna34.van_sklad "
            "WHERE van_code = " + _sql_id(van_code) + " ORDER BY sku ASC"
        )

    def list_all_van_stock(self) -> list[dict[str, Any]]:
        return self.query_json(
            "SELECT van_code, sku, gtin, lot, name, unit, qty, unit_cost_czk, is_cable_drum, remaining_mm "
            "FROM polarita_vlna34.van_sklad ORDER BY van_code ASC, sku ASC"
        )

    def list_van_movements(self, limit: int = 20) -> list[dict[str, Any]]:
        return self.query_json(
            "SELECT id, van_code, spis_id, sku, qty, length_mm, batch_cost_czk, issued_by, created_at "
            "FROM polarita_vlna34.van_pohyb ORDER BY created_at DESC, id DESC LIMIT " + _sql_int(limit)
        )

    def has_van_receipt_idempotency(self, idempotency_key: str) -> bool:
        marker = f"idem={idempotency_key}"
        sql = (
            "SELECT 1 FROM polarita_vlna34.van_pohyb "
            "WHERE spis_id LIKE 'PRIJEM%' AND position("
            + _sql_lit(marker)
            + " IN issued_by) > 0 LIMIT 1;"
        )
        return bool(self.run_sql(sql))

    def apply_van_receipt(
        self,
        *,
        van_code: str,
        sku: str,
        name: str,
        unit: str,
        gtin: str,
        lot: str,
        unit_cost_czk: Decimal,
        is_cable_drum: bool,
        new_qty: Decimal,
        new_remaining_mm: int,
        received_qty: Decimal,
        length_mm: int,
        batch_cost_czk: Decimal,
        receipt_ref: str,
        received_by: str,
    ) -> None:
        stmt = (
            "BEGIN;\n"
            "INSERT INTO polarita_vlna34.van_sklad ("
            "van_code, sku, gtin, lot, name, unit, qty, unit_cost_czk, is_cable_drum, remaining_mm"
            ") VALUES ("
            + ", ".join([
                _sql_id(van_code),
                _sql_id(sku),
                _sql_lit(gtin),
                _sql_lit(lot),
                _sql_lit(name),
                _sql_id(unit),
                _sql_num(received_qty),
                _sql_num(unit_cost_czk),
                _sql_bool(is_cable_drum),
                _sql_int(length_mm if is_cable_drum else 0),
            ])
            + ") ON CONFLICT (van_code, sku) DO UPDATE SET "
            "qty = polarita_vlna34.van_sklad.qty + EXCLUDED.qty, "
            "remaining_mm = polarita_vlna34.van_sklad.remaining_mm + EXCLUDED.remaining_mm, "
            "unit_cost_czk = CASE WHEN EXCLUDED.unit_cost_czk > 0 THEN EXCLUDED.unit_cost_czk "
            "ELSE polarita_vlna34.van_sklad.unit_cost_czk END, "
            "gtin = CASE WHEN EXCLUDED.gtin <> '' THEN EXCLUDED.gtin "
            "ELSE polarita_vlna34.van_sklad.gtin END, "
            "lot = CASE WHEN EXCLUDED.lot <> '' THEN EXCLUDED.lot "
            "ELSE polarita_vlna34.van_sklad.lot END;\n"
            "INSERT INTO polarita_vlna34.van_pohyb ("
            "van_code, spis_id, sku, qty, length_mm, batch_cost_czk, issued_by"
            ") VALUES ("
            + ", ".join([
                _sql_id(van_code),
                _sql_id(receipt_ref),
                _sql_id(sku),
                _sql_num(received_qty),
                _sql_int(length_mm),
                _sql_num(batch_cost_czk),
                _sql_lit(received_by),
            ])
            + ");\nCOMMIT;\n"
        )
        self.run_sql(stmt)

    def apply_van_issue(
        self,
        *,
        van_code: str,
        sku: str,
        spis_id: str,
        new_qty: Decimal | None = None,
        new_remaining_mm: int | None = None,
        issued_qty: Decimal,
        length_mm: int,
        batch_cost_czk: Decimal,
        issued_by: str,
        is_cable_drum: bool | None = None,
    ) -> dict[str, Any]:
        if is_cable_drum:
            req_mm = int(length_mm)
            if req_mm <= 0:
                raise m14a.VanWmsProblem(400, "Délka výdeje kabelového bubnu musí být > 0 mm.", error_code="NEPLATNA_DELKA")
            stmt = (
                "WITH upd AS ("
                "  UPDATE polarita_vlna34.van_sklad SET "
                "    remaining_mm = remaining_mm - " + _sql_int(req_mm) + ", "
                "    qty = ROUND(((remaining_mm - " + _sql_int(req_mm) + ")::numeric / 1000.0), 3) "
                "  WHERE van_code = " + _sql_id(van_code) + " "
                "    AND sku = " + _sql_id(sku) + " "
                "    AND is_cable_drum = TRUE "
                "    AND remaining_mm >= " + _sql_int(req_mm) + " "
                "  RETURNING qty, remaining_mm, unit_cost_czk"
                "), ins AS ("
                "  INSERT INTO polarita_vlna34.van_pohyb ("
                "    van_code, spis_id, sku, qty, length_mm, batch_cost_czk, issued_by"
                "  ) "
                "  SELECT "
                + ", ".join([
                    _sql_id(van_code),
                    _sql_id(spis_id),
                    _sql_id(sku),
                    "ROUND((" + _sql_int(req_mm) + "::numeric / 1000.0), 3)",
                    _sql_int(req_mm),
                    "ROUND(((" + _sql_int(req_mm) + "::numeric / 1000.0) * upd.unit_cost_czk)::numeric, 2)",
                    _sql_lit(issued_by),
                ])
                + "  FROM upd "
                "  RETURNING id, qty AS issued_qty, length_mm, batch_cost_czk"
                ") "
                "SELECT coalesce(json_agg(json_build_object("
                "'qty', upd.qty, 'remaining_mm', upd.remaining_mm, "
                "'issued_qty', ins.issued_qty, 'length_mm', ins.length_mm, "
                "'batch_cost_czk', ins.batch_cost_czk, 'movement_id', ins.id"
                ")), '[]'::json)::text FROM upd JOIN ins ON TRUE;"
            )
        else:
            req_qty = Decimal(str(issued_qty))
            if req_qty <= Decimal("0"):
                raise m14a.VanWmsProblem(400, "Množství výdeje musí být > 0.", error_code="NEPLATNE_MNOZSTVI")
            stmt = (
                "WITH upd AS ("
                "  UPDATE polarita_vlna34.van_sklad SET "
                "    qty = qty - " + _sql_num(req_qty) + " "
                "  WHERE van_code = " + _sql_id(van_code) + " "
                "    AND sku = " + _sql_id(sku) + " "
                "    AND is_cable_drum = FALSE "
                "    AND qty >= " + _sql_num(req_qty) + " "
                "  RETURNING qty, remaining_mm, unit_cost_czk"
                "), ins AS ("
                "  INSERT INTO polarita_vlna34.van_pohyb ("
                "    van_code, spis_id, sku, qty, length_mm, batch_cost_czk, issued_by"
                "  ) "
                "  SELECT "
                + ", ".join([
                    _sql_id(van_code),
                    _sql_id(spis_id),
                    _sql_id(sku),
                    _sql_num(req_qty),
                    "0",
                    "ROUND((" + _sql_num(req_qty) + " * upd.unit_cost_czk)::numeric, 2)",
                    _sql_lit(issued_by),
                ])
                + "  FROM upd "
                "  RETURNING id, qty AS issued_qty, length_mm, batch_cost_czk"
                ") "
                "SELECT coalesce(json_agg(json_build_object("
                "'qty', upd.qty, 'remaining_mm', upd.remaining_mm, "
                "'issued_qty', ins.issued_qty, 'length_mm', ins.length_mm, "
                "'batch_cost_czk', ins.batch_cost_czk, 'movement_id', ins.id"
                ")), '[]'::json)::text FROM upd JOIN ins ON TRUE;"
            )
        raw = self.run_sql(stmt)
        rows = json.loads(raw) if raw else []
        if not rows:
            raise m14a.VanWmsProblem(
                422,
                f"Nedostatek zásob pro {sku} ve vozidle {van_code} (atomický odpis odmítnut).",
                error_code="NEDOSTATEK_ZASOB",
            )
        return rows[0]

    # --- M-14b Dílna S4 & Půjčovna + polarita_test_lhutnik.meridla ---
    def list_meridla(self) -> list[dict[str, Any]]:
        return self.query_json(
            "SELECT evidencni_cislo, nazev, vyrobni_cislo, kalibrace_cislo, "
            "kalibrace_platna_do::text AS kalibrace_platna_do, stav "
            "FROM polarita_test_lhutnik.meridla ORDER BY evidencni_cislo ASC"
        )

    def get_meridlo(self, evidencni_cislo: str) -> dict[str, Any] | None:
        rows = self.query_json(
            "SELECT evidencni_cislo, nazev, vyrobni_cislo, kalibrace_cislo, "
            "kalibrace_platna_do::text AS kalibrace_platna_do, stav "
            "FROM polarita_test_lhutnik.meridla WHERE evidencni_cislo = "
            + _sql_id(evidencni_cislo)
            + " LIMIT 1"
        )
        return rows[0] if rows else None

    def list_dilna_verifications(self) -> list[dict[str, Any]]:
        return self.query_json(
            "SELECT verification_id, spis_id, switchboard_sn, points_checked, verdict, "
            "protocol_sha256, declaration_status, verifier_id, instrument_code, payload_json, created_at "
            "FROM polarita_vlna34.dilna_overeni ORDER BY created_at DESC LIMIT 50"
        )

    def allocate_dilna_verification_id(self) -> str:
        sql = (
            "CREATE SEQUENCE IF NOT EXISTS polarita_vlna34.dilna_overeni_seq START WITH 1001;\n"
            "SELECT nextval('polarita_vlna34.dilna_overeni_seq')::text;\n"
        )
        out = self.run_sql(sql)
        seq_str = next((ln.strip() for ln in reversed(out.splitlines()) if ln.strip().isdigit()), "")
        if not seq_str:
            raise RuntimeError(f"Nepodařilo se alokovat sekvenční ID kusového ověření: {out!r}")
        return f"VER-S4-{int(seq_str):06d}"

    def has_workshop_competence(self, person_no: int) -> bool:
        rows = self.query_json(
            "SELECT person_no, certificate_no, valid_until::text AS valid_until, active "
            "FROM polarita_vlna34.dilna_zpusobilost "
            "WHERE person_no = " + _sql_int(person_no) + " AND active = TRUE AND valid_until >= CURRENT_DATE "
            "LIMIT 1"
        )
        return bool(rows)

    def save_dilna_verification(self, row: Mapping[str, Any]) -> None:
        sql = (
            "INSERT INTO polarita_vlna34.dilna_overeni ("
            "verification_id, spis_id, switchboard_sn, points_checked, verdict, "
            "protocol_sha256, declaration_status, verifier_id, instrument_code, payload_json"
            ") VALUES ("
            + ", ".join([
                _sql_id(row["verification_id"]),
                _sql_id(row["spis_id"]),
                _sql_id(row["switchboard_sn"]),
                _sql_int(row["points_checked"]),
                _sql_id(row["verdict"]),
                _sql_lit(row["protocol_sha256"]),
                _sql_id(row["declaration_status"]),
                _sql_lit(row.get("verifier_id") or ""),
                _sql_lit(row.get("instrument_code") or ""),
                _sql_json(row.get("payload_json") or {}),
            ])
            + ");"
        )
        self.run_sql(sql)

    def get_label_store(self) -> m14b.LabelRegistryPgStore:
        return m14b.LabelRegistryPgStore(
            vm=self.vm,
            database=self.database,
            timeout=float(self.timeout),
        )

    def _ensure_dilna_stitek_stav_table(self) -> None:
        if getattr(self, "_dilna_stitek_stav_ready", False):
            return
        self.run_sql(
            "CREATE SCHEMA IF NOT EXISTS polarita_vlna34;\n"
            "CREATE TABLE IF NOT EXISTS polarita_vlna34.dilna_stitek_stav (\n"
            "  unit_id TEXT PRIMARY KEY,\n"
            "  spis_id TEXT NOT NULL DEFAULT '',\n"
            "  serial_number TEXT NOT NULL DEFAULT '',\n"
            "  state_json JSONB NOT NULL DEFAULT '{}'::jsonb,\n"
            "  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()\n"
            ");\n"
        )
        self._dilna_stitek_stav_ready = True

    def update_dilna_verification_declaration_status(self, verification_id: str, declaration_status: str) -> None:
        self.run_sql(
            "UPDATE polarita_vlna34.dilna_overeni SET declaration_status = "
            + _sql_id(declaration_status)
            + " WHERE verification_id = "
            + _sql_id(verification_id)
            + ";"
        )

    def get_dilna_unit_state(self, unit_id: str) -> dict[str, Any] | None:
        try:
            rows = self.query_json(
                "SELECT state_json FROM polarita_vlna34.dilna_stitek_stav WHERE unit_id = "
                + _sql_lit(str(unit_id).strip())
                + " LIMIT 1"
            )
        except Exception as exc:
            if "does not exist" in str(exc):
                return None
            raise
        if not rows:
            return None
        val = rows[0].get("state_json")
        return deepcopy(val) if isinstance(val, dict) else None

    def save_dilna_unit_state(self, unit_id: str, unit_state: Mapping[str, Any]) -> None:
        self._ensure_dilna_stitek_stav_table()
        unit_obj = unit_state.get("unit") if isinstance(unit_state.get("unit"), Mapping) else {}
        self.run_sql(
            "INSERT INTO polarita_vlna34.dilna_stitek_stav (unit_id, spis_id, serial_number, state_json, updated_at) VALUES ("
            + ", ".join([
                _sql_lit(str(unit_id).strip()),
                _sql_lit(str(unit_obj.get("case_id") or "")),
                _sql_lit(str(unit_obj.get("serial_number") or "")),
                _sql_json(dict(unit_state)),
                "now()",
            ])
            + ") ON CONFLICT (unit_id) DO UPDATE SET "
            "spis_id = EXCLUDED.spis_id, "
            "serial_number = EXCLUDED.serial_number, "
            "state_json = EXCLUDED.state_json, "
            "updated_at = now();"
        )

    def get_dilna_verification(self, verification_id: str) -> dict[str, Any] | None:
        try:
            rows = self.query_json(
                "SELECT verification_id, spis_id, switchboard_sn, points_checked, verdict, "
                "protocol_sha256, declaration_status, verifier_id, instrument_code, payload_json, created_at "
                "FROM polarita_vlna34.dilna_overeni WHERE verification_id = "
                + _sql_lit(str(verification_id or "").strip())
                + " LIMIT 1"
            )
        except Exception as exc:
            if "does not exist" in str(exc):
                return None
            raise
        return deepcopy(rows[0]) if rows else None

    def find_dilna_unit_states_by_sn(self, switchboard_sn: str) -> list[dict[str, Any]]:
        """Přímý neomezený SQL dotaz přes celou tabulku dilna_stitek_stav (bez LIMIT 50)."""
        try:
            rows = self.query_json(
                "SELECT state_json FROM polarita_vlna34.dilna_stitek_stav "
                "WHERE UPPER(serial_number) = UPPER(" + _sql_lit(str(switchboard_sn or "").strip()) + ") "
                "ORDER BY updated_at DESC"
            )
        except Exception as exc:
            if "does not exist" in str(exc):
                return []
            raise
        return [deepcopy(r["state_json"]) for r in rows if isinstance(r.get("state_json"), dict)]

    def find_dilna_unit_state_by_label_id(self, label_id: str) -> dict[str, Any] | None:
        """Přímý neomezený SQL dotaz podle label_id napříč celou DB (bez LIMIT 50)."""
        wanted = str(label_id or "").strip()
        if not wanted:
            return None
        lid_lit = _sql_lit(wanted)
        # 1. Rychlá indexovaná cesta přes registr dilna_stitky -> unit_id
        try:
            rows = self.query_json(
                "SELECT s.state_json FROM polarita_vlna34.dilna_stitek_stav s "
                "INNER JOIN polarita_vlna34.dilna_stitky d ON d.unit_id = s.unit_id "
                f"WHERE d.label_id = {lid_lit} LIMIT 1"
            )
            if rows and isinstance(rows[0].get("state_json"), dict):
                return deepcopy(rows[0]["state_json"])
        except Exception as exc:
            if "does not exist" not in str(exc):
                raise
        # 2. Přímý fallback přes JSONB label_jobs a label_history napříč celou tabulkou dilna_stitek_stav
        try:
            rows2 = self.query_json(
                "SELECT s.state_json FROM polarita_vlna34.dilna_stitek_stav s "
                "WHERE EXISTS ("
                "  SELECT 1 FROM jsonb_each(COALESCE(s.state_json->'unit'->'label_jobs', '{}'::jsonb)) j "
                f"  WHERE j.value->>'label_id' = {lid_lit}"
                ") OR EXISTS ("
                "  SELECT 1 FROM jsonb_array_elements(COALESCE(s.state_json->'unit'->'label_history', '[]'::jsonb)) h "
                f"  WHERE h->>'label_id' = {lid_lit}"
                ") LIMIT 1"
            )
        except Exception as exc:
            if "does not exist" in str(exc):
                return None
            raise
        if rows2 and isinstance(rows2[0].get("state_json"), dict):
            return deepcopy(rows2[0]["state_json"])
        return None

    def list_dilna_unit_states(self) -> list[dict[str, Any]]:
        try:
            rows = self.query_json(
                "SELECT state_json FROM polarita_vlna34.dilna_stitek_stav ORDER BY updated_at DESC LIMIT 50"
            )
        except Exception as exc:
            if "does not exist" in str(exc):
                return []
            raise
        return [deepcopy(r["state_json"]) for r in rows if isinstance(r.get("state_json"), dict)]

    def _build_dilna_unit_state_plpgsql(
        self,
        unit_id: str,
        unit_state: Mapping[str, Any],
        *,
        expected_state_version: int | None,
    ) -> str:
        uid = str(unit_id).strip()
        unit_obj = unit_state.get("unit") if isinstance(unit_state.get("unit"), Mapping) else {}
        spis_s = str(unit_obj.get("case_id") or "")
        sn_s = str(unit_obj.get("serial_number") or "")
        mfr_s = str(unit_obj.get("manufacturer_name") or "")
        next_ver = (int(expected_state_version) + 1) if expected_state_version is not None else 1
        state_copy = deepcopy(dict(unit_state))
        state_copy["state_version"] = next_ver
        uid_lit = _sql_lit(uid)
        spis_lit = _sql_lit(spis_s)
        sn_lit = _sql_lit(sn_s)
        mfr_lit = _sql_lit(mfr_s)
        json_lit = _sql_json(state_copy)

        if expected_state_version is not None:
            body = (
                f"    UPDATE polarita_vlna34.dilna_stitek_stav SET\n"
                f"        spis_id = {spis_lit},\n"
                f"        serial_number = {sn_lit},\n"
                f"        state_json = {json_lit},\n"
                f"        updated_at = now()\n"
                f"    WHERE unit_id = {uid_lit}\n"
                f"      AND spis_id = {spis_lit}\n"
                f"      AND COALESCE(state_json->'unit'->>'manufacturer_name', '') = {mfr_lit}\n"
                f"      AND COALESCE((state_json->>'state_version')::int, 1) = {int(expected_state_version)};\n"
                f"    GET DIAGNOSTICS v_rc = ROW_COUNT;\n"
                f"    IF v_rc <> 1 THEN\n"
                f"        IF EXISTS (\n"
                f"            SELECT 1 FROM polarita_vlna34.dilna_stitek_stav\n"
                f"            WHERE unit_id = {uid_lit}\n"
                f"              AND (spis_id <> {spis_lit} OR COALESCE(state_json->'unit'->>'manufacturer_name', '') <> {mfr_lit})\n"
                f"        ) THEN\n"
                f"            RAISE EXCEPTION 'KUS_NELZE_PREPISOVAT:%', {uid_lit};\n"
                f"        END IF;\n"
                f"        RAISE EXCEPTION 'KONFLIKT_SOUBEZNEHO_ZAPISU:%', {uid_lit};\n"
                f"    END IF;"
            )
        else:
            # První založení kusu: PŘÍSNĚ ON CONFLICT DO NOTHING (nikdy bezpodmínečný DO UPDATE!)
            body = (
                f"    INSERT INTO polarita_vlna34.dilna_stitek_stav (unit_id, spis_id, serial_number, state_json, updated_at)\n"
                f"    VALUES ({uid_lit}, {spis_lit}, {sn_lit}, {json_lit}, now())\n"
                f"    ON CONFLICT (unit_id) DO NOTHING;\n"
                f"    GET DIAGNOSTICS v_rc = ROW_COUNT;\n"
                f"    IF v_rc <> 1 THEN\n"
                f"        IF EXISTS (\n"
                f"            SELECT 1 FROM polarita_vlna34.dilna_stitek_stav\n"
                f"            WHERE unit_id = {uid_lit}\n"
                f"              AND (spis_id <> {spis_lit} OR COALESCE(state_json->'unit'->>'manufacturer_name', '') <> {mfr_lit})\n"
                f"        ) THEN\n"
                f"            RAISE EXCEPTION 'KUS_NELZE_PREPISOVAT:%', {uid_lit};\n"
                f"        END IF;\n"
                f"        RAISE EXCEPTION 'KONFLIKT_SOUBEZNEHO_ZAPISU:%', {uid_lit};\n"
                f"    END IF;"
            )
        tag = f"$polst_{secrets.token_hex(6)}$"
        while tag in body:
            tag = f"$polst_{secrets.token_hex(6)}$"
        return f"DO {tag}\nDECLARE\n    v_rc integer;\nBEGIN\n{body}\nEND {tag};"

    def _build_latest_ver_ok_guard_plpgsql(self, unit_id: str, unit_state: Mapping[str, Any]) -> str:
        unit_obj = unit_state.get("unit") if isinstance(unit_state.get("unit"), Mapping) else {}
        uid_lit = _sql_lit(str(unit_id).strip())
        spis_lit = _sql_lit(str(unit_obj.get("case_id") or "").strip().upper())
        sn_lit = _sql_lit(str(unit_obj.get("serial_number") or "").strip().upper())
        mfr_lit = _sql_lit(str(unit_obj.get("manufacturer_name") or "Polarita s.r.o.").strip().lower())
        body = (
            f"    SELECT verification_id, verdict, declaration_status\n"
            f"    INTO v_latest_id, v_latest_verdict, v_latest_decl\n"
            f"    FROM polarita_vlna34.dilna_overeni\n"
            f"    WHERE payload_json->>'unit_id' = {uid_lit}\n"
            f"       OR (COALESCE(payload_json->>'unit_id', '') = ''\n"
            f"           AND UPPER(switchboard_sn) = {sn_lit}\n"
            f"           AND UPPER(spis_id) = {spis_lit}\n"
            f"           AND LOWER(COALESCE(payload_json->>'manufacturer_name', 'polarita s.r.o.')) = {mfr_lit})\n"
            f"    ORDER BY created_at DESC, verification_id DESC\n"
            f"    LIMIT 1;\n"
            f"    IF v_latest_id IS NULL OR v_latest_verdict <> 'VYHOVUJE' OR v_latest_decl <> 'SIGNED' THEN\n"
            f"        RAISE EXCEPTION 'NEJNOVJESI_OVERENI_NEVYHOVUJE:%:%:%', COALESCE(v_latest_id, ''), COALESCE(v_latest_verdict, ''), COALESCE(v_latest_decl, '');\n"
            f"    END IF;"
        )
        tag = f"$polver_{secrets.token_hex(6)}$"
        while tag in body:
            tag = f"$polver_{secrets.token_hex(6)}$"
        return (
            f"DO {tag}\n"
            f"DECLARE\n"
            f"    v_latest_id TEXT;\n"
            f"    v_latest_verdict TEXT;\n"
            f"    v_latest_decl TEXT;\n"
            f"BEGIN\n{body}\nEND {tag};"
        )

    def commit_dilna_stitek_tx(
        self,
        *,
        unit_id: str,
        label_records: Sequence[dict[str, Any]],
        unit_state: Mapping[str, Any],
        expected_state_version: int,
        verification_decl_updates: Sequence[tuple[str, str]] = (),
        require_latest_ver_ok: bool = False,
    ) -> None:
        self._ensure_dilna_stitek_stav_table()
        label_store = self.get_label_store()
        extra_stmts: list[str] = []
        if require_latest_ver_ok:
            extra_stmts.append(self._build_latest_ver_ok_guard_plpgsql(unit_id, unit_state))
        extra_stmts.append(
            self._build_dilna_unit_state_plpgsql(
                unit_id, unit_state, expected_state_version=int(expected_state_version)
            )
        )
        for vid, dstat in verification_decl_updates:
            extra_stmts.append(
                "UPDATE polarita_vlna34.dilna_overeni SET declaration_status = "
                + _sql_id(dstat)
                + " WHERE verification_id = "
                + _sql_id(vid)
                + ";"
            )
        label_store.upsert_labels_atomic(
            list(label_records),
            extra_sql_statements=extra_stmts,
            advisory_lock_key=f"dilna_unit:{str(unit_id).strip()}",
        )

    def commit_dilna_zkouska_tx(
        self,
        *,
        verification_row: Mapping[str, Any],
        unit_id: str,
        unit_state: Mapping[str, Any],
        expected_state_version: int | None,
        revoked_label_records: Sequence[dict[str, Any]] = (),
        verification_decl_updates: Sequence[tuple[str, str]] = (),
        extra_unit_state_updates: Sequence[tuple[str, Mapping[str, Any], int | None]] = (),
    ) -> None:
        self._ensure_dilna_stitek_stav_table()
        label_store = self.get_label_store()
        insert_ver_sql = (
            "INSERT INTO polarita_vlna34.dilna_overeni ("
            "verification_id, spis_id, switchboard_sn, points_checked, verdict, "
            "protocol_sha256, declaration_status, verifier_id, instrument_code, payload_json"
            ") VALUES ("
            + ", ".join([
                _sql_id(verification_row["verification_id"]),
                _sql_id(verification_row["spis_id"]),
                _sql_id(verification_row["switchboard_sn"]),
                _sql_int(verification_row["points_checked"]),
                _sql_id(verification_row["verdict"]),
                _sql_lit(verification_row["protocol_sha256"]),
                _sql_id(verification_row["declaration_status"]),
                _sql_lit(verification_row.get("verifier_id") or ""),
                _sql_lit(verification_row.get("instrument_code") or ""),
                _sql_json(verification_row.get("payload_json") or {}),
            ])
            + ");"
        )
        extra_stmts = [
            insert_ver_sql,
            self._build_dilna_unit_state_plpgsql(
                unit_id, unit_state, expected_state_version=expected_state_version
            ),
        ]
        lock_keys = [f"dilna_unit:{str(unit_id).strip()}"]
        for ex_uid, ex_state, ex_exp_ver in extra_unit_state_updates:
            lock_keys.append(f"dilna_unit:{str(ex_uid).strip()}")
            extra_stmts.append(
                self._build_dilna_unit_state_plpgsql(
                    ex_uid, ex_state, expected_state_version=ex_exp_ver
                )
            )
        for vid, dstat in verification_decl_updates:
            extra_stmts.append(
                "UPDATE polarita_vlna34.dilna_overeni SET declaration_status = "
                + _sql_id(dstat)
                + " WHERE verification_id = "
                + _sql_id(vid)
                + ";"
            )
        label_store.upsert_labels_atomic(
            list(revoked_label_records),
            extra_sql_statements=extra_stmts,
            advisory_lock_keys=lock_keys,
        )

    def list_pujcovna_reservations(self) -> list[dict[str, Any]]:
        return self.query_json(
            "SELECT reservation_id, asset_code, tenant_name, date_from::text AS date_from, "
            "date_to::text AS date_to, status, handover_sha256, created_at "
            "FROM polarita_vlna34.pujcovna_rezervace ORDER BY created_at DESC LIMIT 50"
        )

    def save_pujcovna_reservation(self, row: Mapping[str, Any]) -> None:
        asset_code = str(row["asset_code"]).strip().upper()
        d_from = date.fromisoformat(str(row["date_from"])[:10])
        d_to = date.fromisoformat(str(row["date_to"])[:10])
        if d_to <= d_from:
            raise m14b.TerminalProblem(
                400,
                "Datum konce rezervace musí být po datu začátku.",
                error_code="NEPLATNY_ROZSAH_DAT",
            )
        sql = (
            "BEGIN;\n"
            "SELECT pg_advisory_xact_lock(hashtext(" + _sql_lit("pujcovna:" + asset_code) + "));\n"
            "INSERT INTO polarita_vlna34.pujcovna_rezervace ("
            "reservation_id, asset_code, tenant_name, date_from, date_to, status, handover_sha256"
            ") SELECT "
            + ", ".join([
                _sql_id(row["reservation_id"]),
                _sql_id(asset_code),
                _sql_lit(row["tenant_name"]),
                _sql_date(d_from.isoformat()) + "::date",
                _sql_date(d_to.isoformat()) + "::date",
                _sql_id(row["status"]),
                _sql_lit(row["handover_sha256"]),
            ])
            + " WHERE NOT EXISTS ("
            "  SELECT 1 FROM polarita_vlna34.pujcovna_rezervace "
            "  WHERE asset_code = " + _sql_id(asset_code) + " "
            "    AND status IN ('ACTIVE', 'CONFIRMED', 'HELD') "
            "    AND date_from < " + _sql_date(d_to.isoformat()) + "::date "
            "    AND " + _sql_date(d_from.isoformat()) + "::date < date_to"
            ") RETURNING reservation_id;\n"
            "COMMIT;\n"
        )
        try:
            out = self.run_sql(sql)
        except RuntimeError as exc:
            msg = str(exc)
            if "excl_pujcovna_rezervace_no_overlap" in msg or "23P01" in msg:
                raise m14b.TerminalProblem(
                    409,
                    f"Přístroj {asset_code} má kolidující rezervaci v požadovaném termínu.",
                    error_code="KOLIZE_REZERVACE",
                ) from exc
            raise
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        if str(row["reservation_id"]) not in lines:
            raise m14b.TerminalProblem(
                409,
                f"Přístroj {asset_code} je v termínu {d_from.isoformat()} až {d_to.isoformat()} již rezervován.",
                error_code="KOLIZE_REZERVACE",
            )

    # --- M-15 SVJ ---
    def list_svj_permissions(self, user_email: str) -> list[dict[str, str]]:
        norm = (user_email or "").strip().lower()
        if not norm:
            return []
        return self.query_json(
            "SELECT user_email, org_id, building_id, role "
            "FROM polarita_vlna34.svj_opravneni "
            "WHERE lower(user_email) = " + _sql_lit(norm)
        )

    def list_svj_requests(
        self,
        *,
        allowed_pairs: Sequence[tuple[str, str]] | None = None,
        building_id: str | None = None,
        org_id: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        if allowed_pairs is not None:
            if not allowed_pairs:
                return []
            pair_sql = ", ".join(
                f"({_sql_id(o)}, {_sql_id(b)})" for o, b in allowed_pairs
            )
            clauses.append(f"(org_id, building_id) IN ({pair_sql})")
        if building_id:
            clauses.append("building_id = " + _sql_id(building_id))
        if org_id:
            clauses.append("org_id = " + _sql_id(org_id))
        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return self.query_json(
            "SELECT request_id, building_id, org_id, spis_id, title, description, priority, status, created_by, created_at "
            "FROM polarita_vlna34.svj_pozadavek" + where_sql + " ORDER BY created_at DESC LIMIT 50"
        )

    def save_svj_request(self, row: Mapping[str, Any]) -> None:
        sql = (
            "INSERT INTO polarita_vlna34.svj_pozadavek ("
            "request_id, building_id, org_id, spis_id, title, description, priority, status, created_by"
            ") VALUES ("
            + ", ".join([
                _sql_id(row["request_id"]),
                _sql_id(row["building_id"]),
                _sql_id(row["org_id"]),
                _sql_lit(row.get("spis_id") or ""),
                _sql_lit(row["title"]),
                _sql_lit(row["description"]),
                _sql_id(row["priority"]),
                _sql_id(row["status"]),
                _sql_lit(row.get("created_by") or ""),
            ])
            + ");"
        )
        self.run_sql(sql)

    # --- M-16 Jednoklik & Nabídky ---
    def list_jednoklik_tokens(self) -> list[dict[str, Any]]:
        return self.query_json(
            "SELECT token_id, spis_id, building_id, scheduled_term, token_value, status, "
            "confirmed_ip, evidence_sha256, expires_at, used_at "
            "FROM polarita_vlna34.jednoklik_token ORDER BY expires_at DESC LIMIT 50"
        )

    def get_jednoklik_token(self, token_value: str) -> dict[str, Any] | None:
        rows = self.query_json(
            "SELECT token_id, spis_id, building_id, scheduled_term, token_value, status, "
            "confirmed_ip, evidence_sha256, expires_at, used_at "
            "FROM polarita_vlna34.jednoklik_token WHERE token_value = "
            + _sql_lit(token_value)
            + " LIMIT 1"
        )
        return rows[0] if rows else None

    def save_jednoklik_token(self, row: Mapping[str, Any]) -> None:
        sql = (
            "INSERT INTO polarita_vlna34.jednoklik_token ("
            "token_id, spis_id, building_id, scheduled_term, token_value, status, "
            "confirmed_ip, evidence_sha256, expires_at, used_at"
            ") VALUES ("
            + ", ".join([
                _sql_id(row["token_id"]),
                _sql_id(row["spis_id"]),
                _sql_id(row["building_id"]),
                _sql_lit(row["scheduled_term"]),
                _sql_lit(row["token_value"]),
                _sql_id(row["status"]),
                _sql_lit(row.get("confirmed_ip") or ""),
                _sql_lit(row.get("evidence_sha256") or ""),
                _sql_lit(row["expires_at"]) + "::timestamptz",
                "NULL",
            ])
            + ");"
        )
        self.run_sql(sql)

    def consume_jednoklik_token(
        self, token_value: str, *, confirmed_ip: str, evidence_sha256: str
    ) -> dict[str, Any] | None:
        sql = (
            "WITH upd AS ("
            "  UPDATE polarita_vlna34.jednoklik_token SET "
            "    status = 'USED', "
            "    confirmed_ip = " + _sql_lit(confirmed_ip) + ", "
            "    evidence_sha256 = " + _sql_lit(evidence_sha256) + ", "
            "    used_at = NOW() "
            "  WHERE token_value = " + _sql_lit(token_value) + " "
            "    AND status = 'ACTIVE' AND expires_at > NOW() "
            "  RETURNING token_id, spis_id, building_id, scheduled_term, token_value, status, "
            "    confirmed_ip, evidence_sha256, expires_at, used_at"
            ") SELECT coalesce(json_agg(upd), '[]'::json)::text FROM upd;"
        )
        raw = self.run_sql(sql)
        rows = json.loads(raw) if raw else []
        return rows[0] if rows else None

    def list_nabidka_selections(self) -> list[dict[str, Any]]:
        return self.query_json(
            "SELECT selection_id, COALESCE(idempotency_key, '') AS idempotency_key, spis_id, client_name, "
            "variant_code, monthly_czk, contact_name, contact_email, decisions_ref, "
            "COALESCE(handover_status, 'DELIVERED') AS handover_status, esign_state, created_at "
            "FROM polarita_vlna34.nabidka_vyber ORDER BY created_at DESC LIMIT 50"
        )

    def get_nabidka_selection_by_idempotency(self, idempotency_key: str) -> dict[str, Any] | None:
        key = str(idempotency_key or "").strip()
        if not key:
            return None
        rows = self.query_json(
            "SELECT selection_id, COALESCE(idempotency_key, '') AS idempotency_key, spis_id, client_name, "
            "variant_code, monthly_czk, contact_name, contact_email, decisions_ref, "
            "COALESCE(handover_status, 'PENDING') AS handover_status, esign_state, created_at "
            "FROM polarita_vlna34.nabidka_vyber WHERE idempotency_key = " + _sql_lit(key) + " LIMIT 1"
        )
        return rows[0] if rows else None

    def save_nabidka_selection(self, row: Mapping[str, Any]) -> None:
        sql = (
            "INSERT INTO polarita_vlna34.nabidka_vyber ("
            "selection_id, idempotency_key, spis_id, client_name, variant_code, monthly_czk, "
            "contact_name, contact_email, decisions_ref, handover_status, esign_state"
            ") VALUES ("
            + ", ".join([
                _sql_id(row["selection_id"]),
                _sql_lit(row.get("idempotency_key") or ""),
                _sql_id(row["spis_id"]),
                _sql_lit(row["client_name"]),
                _sql_id(row["variant_code"]),
                _sql_num(row["monthly_czk"]),
                _sql_lit(row["contact_name"]),
                _sql_lit(row["contact_email"]),
                _sql_lit(row.get("decisions_ref") or ""),
                _sql_id(row.get("handover_status") or "PENDING"),
                _sql_id(row["esign_state"]),
            ])
            + ") ON CONFLICT (selection_id) DO UPDATE SET "
            "decisions_ref = EXCLUDED.decisions_ref, "
            "handover_status = EXCLUDED.handover_status, "
            "esign_state = EXCLUDED.esign_state;"
        )
        self.run_sql(sql)

    def submit_decisions_proposal(
        self, proposal: Mapping[str, Any], *, idempotency_key: str
    ) -> dict[str, Any]:
        key = str(idempotency_key or "").strip()
        if not key:
            raise ValueError("Chybí idempotency_key pro předání návrhu do Decisions.")
        dec_id = str(proposal.get("proposal_id") or f"DEC-M16-{secrets.token_hex(5).upper()}").strip()
        sql = (
            "BEGIN;\n"
            "INSERT INTO polarita_vlna34.decisions_navrh ("
            "decision_id, idempotency_key, proposal_type, spis_id, status, payload_json"
            ") VALUES ("
            + ", ".join([
                _sql_id(dec_id),
                _sql_lit(key),
                _sql_id(str(proposal.get("operation") or "CONTRACT_PROPOSAL")),
                _sql_id(str(proposal.get("case_id") or "")),
                _sql_id(str(proposal.get("status") or "pending")),
                _sql_json(dict(proposal)),
            ])
            + ") ON CONFLICT (idempotency_key) DO NOTHING;\n"
            "SELECT json_build_object("
            "  'ok', TRUE, "
            "  'decision_id', decision_id, "
            "  'decisions_ref', decision_id, "
            "  'status', status"
            ")::text "
            "FROM polarita_vlna34.decisions_navrh WHERE idempotency_key = " + _sql_lit(key) + " LIMIT 1;\n"
            "COMMIT;\n"
        )
        out = self.run_sql(sql)
        json_line = next((ln.strip() for ln in reversed(out.splitlines()) if ln.strip().startswith("{")), "")
        if not json_line:
            raise RuntimeError("Zápis návrhu do Decisions nevrátil trvalé potvrzení.")
        return json.loads(json_line)

    def get_decisions_proposal(self, decision_id: str) -> dict[str, Any] | None:
        did = str(decision_id or "").strip()
        if not did:
            return None
        rows = self.query_json(
            "SELECT decision_id, idempotency_key, proposal_type, spis_id, status, payload_json, created_at "
            "FROM polarita_vlna34.decisions_navrh WHERE decision_id = " + _sql_id(did) + " LIMIT 1"
        )
        return rows[0] if rows else None

    # --- M-19 OCR Faktur ---
    def list_ocr_invoices(self) -> list[dict[str, Any]]:
        return self.query_json(
            "SELECT invoice_id, dodavatel_ico, dodavatel_nazev, cislo_faktury, "
            "odberatel_ico, odberatel_dic, odberatel_psc, celkem_bez_dph, celkem_s_dph, "
            "adis_status, substantive_status, liquidity_status, uol_xml_sha256, decisions_ref, "
            "payload_json, substantive_actor, substantive_at, substantive_decisions_ref, "
            "liquidity_actor, liquidity_at, liquidity_decisions_ref, created_at "
            "FROM polarita_vlna34.prijata_faktura_ocr ORDER BY invoice_id ASC"
        )

    def get_ocr_invoice(self, invoice_id: str) -> dict[str, Any] | None:
        rows = self.query_json(
            "SELECT invoice_id, dodavatel_ico, dodavatel_nazev, cislo_faktury, "
            "odberatel_ico, odberatel_dic, odberatel_psc, celkem_bez_dph, celkem_s_dph, "
            "adis_status, substantive_status, liquidity_status, uol_xml_sha256, decisions_ref, "
            "payload_json, substantive_actor, substantive_at, substantive_decisions_ref, "
            "liquidity_actor, liquidity_at, liquidity_decisions_ref, created_at "
            "FROM polarita_vlna34.prijata_faktura_ocr WHERE invoice_id = "
            + _sql_id(invoice_id)
            + " LIMIT 1"
        )
        return rows[0] if rows else None

    def update_ocr_invoice(
        self,
        invoice_id: str,
        *,
        substantive_status: str,
        liquidity_status: str,
        uol_xml_sha256: str,
        decisions_ref: str,
        substantive_actor: str | None = None,
        substantive_at: str | None = None,
        substantive_decisions_ref: str | None = None,
        liquidity_actor: str | None = None,
        liquidity_at: str | None = None,
        liquidity_decisions_ref: str | None = None,
    ) -> None:
        sets = [
            "substantive_status = " + _sql_id(substantive_status),
            "liquidity_status = " + _sql_id(liquidity_status),
            "uol_xml_sha256 = " + _sql_lit(uol_xml_sha256),
            "decisions_ref = " + _sql_lit(decisions_ref),
        ]
        if substantive_actor is not None:
            sets.append("substantive_actor = " + _sql_lit(substantive_actor))
        if substantive_at is not None:
            sets.append("substantive_at = " + (_sql_lit(substantive_at) + "::timestamptz" if substantive_at else "NULL"))
        if substantive_decisions_ref is not None:
            sets.append("substantive_decisions_ref = " + _sql_lit(substantive_decisions_ref))
        if liquidity_actor is not None:
            sets.append("liquidity_actor = " + _sql_lit(liquidity_actor))
        if liquidity_at is not None:
            sets.append("liquidity_at = " + (_sql_lit(liquidity_at) + "::timestamptz" if liquidity_at else "NULL"))
        if liquidity_decisions_ref is not None:
            sets.append("liquidity_decisions_ref = " + _sql_lit(liquidity_decisions_ref))
        sql = (
            "UPDATE polarita_vlna34.prijata_faktura_ocr SET "
            + ", ".join(sets)
            + " WHERE invoice_id = " + _sql_id(invoice_id) + ";"
        )
        self.run_sql(sql)

    def record_ocr_decision(
        self,
        *,
        decision_id: str,
        invoice_id: str,
        step: str,
        decision: str,
        actor_id: str,
        note: str = "",
    ) -> dict[str, Any]:
        sql = (
            "WITH ins AS ("
            "  INSERT INTO polarita_vlna34.ocr_rozhodnuti ("
            "    decision_id, invoice_id, step, decision, actor_id, note"
            "  ) VALUES ("
            + ", ".join([
                _sql_id(decision_id),
                _sql_id(invoice_id),
                _sql_id(step),
                _sql_id(decision),
                _sql_lit(actor_id),
                _sql_lit(note),
            ])
            + ") RETURNING decision_id, invoice_id, step, decision, actor_id, note, created_at"
            ") SELECT coalesce(json_agg(ins), '[]'::json)::text FROM ins;"
        )
        raw = self.run_sql(sql)
        rows = json.loads(raw) if raw else []
        return rows[0] if rows else {}

    def apply_ocr_decision_atomic(
        self,
        *,
        decision_id: str,
        invoice_id: str,
        step: str,
        decision: str,
        actor_id: str,
        note: str = "",
        substantive_status: str,
        liquidity_status: str,
        uol_xml_sha256: str,
        decisions_ref: str,
        substantive_actor: str | None = None,
        substantive_at: str | None = None,
        substantive_decisions_ref: str | None = None,
        liquidity_actor: str | None = None,
        liquidity_at: str | None = None,
        liquidity_decisions_ref: str | None = None,
    ) -> dict[str, Any]:
        sets = [
            "substantive_status = " + _sql_id(substantive_status),
            "liquidity_status = " + _sql_id(liquidity_status),
            "uol_xml_sha256 = " + _sql_lit(uol_xml_sha256),
            "decisions_ref = " + _sql_lit(decisions_ref),
        ]
        if substantive_actor is not None:
            sets.append("substantive_actor = " + _sql_lit(substantive_actor))
        if substantive_at is not None:
            sets.append("substantive_at = " + (_sql_lit(substantive_at) + "::timestamptz" if substantive_at else "NULL"))
        if substantive_decisions_ref is not None:
            sets.append("substantive_decisions_ref = " + _sql_lit(substantive_decisions_ref))
        if liquidity_actor is not None:
            sets.append("liquidity_actor = " + _sql_lit(liquidity_actor))
        if liquidity_at is not None:
            sets.append("liquidity_at = " + (_sql_lit(liquidity_at) + "::timestamptz" if liquidity_at else "NULL"))
        if liquidity_decisions_ref is not None:
            sets.append("liquidity_decisions_ref = " + _sql_lit(liquidity_decisions_ref))
        sql = (
            "BEGIN;\n"
            "INSERT INTO polarita_vlna34.ocr_rozhodnuti ("
            "  decision_id, invoice_id, step, decision, actor_id, note"
            ") VALUES ("
            + ", ".join([
                _sql_id(decision_id),
                _sql_id(invoice_id),
                _sql_id(step),
                _sql_id(decision),
                _sql_lit(actor_id),
                _sql_lit(note),
            ])
            + ");\n"
            "WITH upd AS ("
            "  UPDATE polarita_vlna34.prijata_faktura_ocr SET "
            + ", ".join(sets)
            + " WHERE invoice_id = " + _sql_id(invoice_id)
            + " RETURNING invoice_id, substantive_status, liquidity_status, decisions_ref"
            ") SELECT coalesce(json_agg(upd), '[]'::json)::text FROM upd;\n"
            "COMMIT;\n"
        )
        out = self.run_sql(sql)
        json_line = next((ln.strip() for ln in reversed(out.splitlines()) if ln.strip().startswith("[")), "[]")
        rows = json.loads(json_line) if json_line else []
        if not rows:
            raise RuntimeError(f"Atomická aktualizace faktury {invoice_id} nezměnila žádný řádek.")
        return {
            "decision_id": decision_id,
            "invoice_id": invoice_id,
            "step": step,
            "decision": decision,
            "actor_id": actor_id,
            "note": note,
        }

    def list_ocr_decisions(self, invoice_id: str | None = None) -> list[dict[str, Any]]:
        where = (" WHERE invoice_id = " + _sql_id(invoice_id)) if invoice_id else ""
        return self.query_json(
            "SELECT decision_id, invoice_id, step, decision, actor_id, note, created_at "
            "FROM polarita_vlna34.ocr_rozhodnuti" + where + " ORDER BY created_at DESC LIMIT 100"
        )

    # --- M-20 4 osy & účetní zdroje cash-flow ---
    def get_latest_accounting_balance(self) -> dict[str, Any]:
        rows = self.query_json(
            "SELECT id, balance_czk, min_reserve_czk, source_name, as_of, verified "
            "FROM ("
            "  SELECT DISTINCT ON (source_name) id, balance_czk, min_reserve_czk, source_name, as_of, verified "
            "  FROM polarita_vlna34.ucetni_zustatek "
            "  WHERE verified = TRUE "
            "  ORDER BY source_name, as_of DESC, id DESC"
            ") latest_per_src "
            "ORDER BY as_of DESC, id DESC LIMIT 20"
        )
        last_rows = self.query_json(
            "SELECT as_of FROM polarita_vlna34.ucetni_zustatek ORDER BY as_of DESC, id DESC LIMIT 1"
        )
        last_at = last_rows[0].get("as_of") if last_rows else None
        return _aggregate_verified_balance_snapshots(rows, last_at)

    def list_issued_invoices(self) -> list[dict[str, Any]]:
        return self.query_json(
            "SELECT invoice_id, spis_id, client_name, due_date::text AS due_date, "
            "amount_czk, paid_czk, status, updated_at "
            "FROM polarita_vlna34.vydana_faktura ORDER BY due_date ASC"
        )
    def list_four_axis_cases(self) -> list[dict[str, Any]]:
        return self.query_json(
            "SELECT spis_id, klient_nazev, obchodni, technicka, fakturacni, revizni_zarucni, "
            "contract_value_czk, billed_amount_czk, updated_at "
            "FROM polarita_vlna34.spis_ctyri_osy ORDER BY spis_id ASC"
        )

    def update_four_axis_case(
        self, spis_id: str, *, axis: str, new_state: str, billed_amount_czk: Decimal | None = None
    ) -> dict[str, Any] | None:
        if axis not in {"obchodni", "technicka", "fakturacni", "revizni_zarucni"}:
            raise ValueError(f"Neplatná osa: {axis!r}")
        extra = ""
        if billed_amount_czk is not None:
            extra = ", billed_amount_czk = " + _sql_num(billed_amount_czk)
        sql = (
            "WITH upd AS ("
            "  UPDATE polarita_vlna34.spis_ctyri_osy SET "
            + axis
            + " = "
            + _sql_id(new_state)
            + extra
            + ", updated_at = NOW() "
            "  WHERE spis_id = " + _sql_id(spis_id) + " "
            "  RETURNING spis_id, klient_nazev, obchodni, technicka, fakturacni, revizni_zarucni, "
            "    contract_value_czk, billed_amount_czk, updated_at"
            ") SELECT coalesce(json_agg(upd), '[]'::json)::text FROM upd;"
        )
        raw = self.run_sql(sql)
        rows = json.loads(raw) if raw else []
        return rows[0] if rows else None

    # --- M-21 BOM ---
    def list_bom_versions(self, bom_id: str | None = None) -> list[dict[str, Any]]:
        where = (" WHERE bom_id = " + _sql_id(bom_id)) if bom_id else ""
        return self.query_json(
            "SELECT bom_id, version_no, spis_id, switchboard_sn, change_reason, total_cost_czk, "
            "snapshot_sha256, components, ce_passport_sha256, created_at "
            "FROM polarita_vlna34.bom_verze" + where + " ORDER BY bom_id ASC, version_no ASC"
        )

    def save_bom_version(self, row: Mapping[str, Any]) -> None:
        sql = (
            "INSERT INTO polarita_vlna34.bom_verze ("
            "bom_id, version_no, spis_id, switchboard_sn, change_reason, total_cost_czk, "
            "snapshot_sha256, components, ce_passport_sha256"
            ") VALUES ("
            + ", ".join([
                _sql_id(row["bom_id"]),
                _sql_int(row["version_no"]),
                _sql_id(row["spis_id"]),
                _sql_id(row["switchboard_sn"]),
                _sql_lit(row["change_reason"]),
                _sql_num(row["total_cost_czk"]),
                _sql_lit(row["snapshot_sha256"]),
                _sql_json(row["components"]),
                _sql_lit(row.get("ce_passport_sha256") or ""),
            ])
            + ");"
        )
        self.run_sql(sql)

    # --- M-22 Školení termíny 2027 & waitlist (delegováno do polarita_terminy_sluzba) ---
    def _ensure_skoleni_terminy_schema(self) -> None:
        self._terminy.ensure_schema()
        self._skoleni_terminy_ready = self._terminy._ready

    def list_exam_terms(
        self,
        course_code: str | None = None,
        *,
        active_only: bool = True,
    ) -> list[dict[str, Any]]:
        rows = self._terminy.list_exam_terms(course_code=course_code, active_only=active_only)
        self._skoleni_terminy_ready = self._terminy._ready
        return rows

    def get_exam_term(self, term_ref: str) -> dict[str, Any] | None:
        res = self._terminy.get_exam_term(term_ref)
        self._skoleni_terminy_ready = self._terminy._ready
        return res

    def create_exam_term(self, term: Mapping[str, Any]) -> dict[str, Any]:
        return self._terminy.create_exam_term(term)

    def upsert_exam_term(self, term: Mapping[str, Any]) -> dict[str, Any]:
        return self._terminy.upsert_exam_term(term)

    def reschedule_exam_term(
        self,
        term_ref: str,
        *,
        new_date: str | None = None,
        new_start_time: str | None = None,
        new_room: str | None = None,
    ) -> dict[str, Any]:
        return self._terminy.reschedule_exam_term(
            term_ref, new_date=new_date, new_start_time=new_start_time, new_room=new_room
        )

    def cancel_exam_term(self, term_ref: str, *, reason: str = "") -> dict[str, Any]:
        return self._terminy.cancel_exam_term(term_ref, reason=reason)

    def list_waitlist(
        self,
        term_code: str | None = None,
        *,
        course_code: str | None = None,
    ) -> list[dict[str, Any]]:
        return self._terminy.list_waitlist(term_code=term_code, course_code=course_code)

    def record_failed_exam_attempt(
        self,
        *,
        participant_email: str = "",
        ucastnik_kod: str = "",
        course_code: str,
        failed_exam_date: str,
        protocol_no: str = "",
    ) -> dict[str, Any]:
        return self._terminy.record_failed_exam_attempt(
            participant_email=participant_email,
            ucastnik_kod=ucastnik_kod,
            course_code=course_code,
            failed_exam_date=failed_exam_date,
            protocol_no=protocol_no,
        )

    def enroll_waitlist_atomic(
        self,
        *,
        term_code: str = "",
        term_id: str = "",
        expected_term_version: str = "",
        course_name: str = "",
        capacity: int = 12,
        participant_email: str,
        participant_name: str,
        ucastnik_kod: str = "",
        course_code: str = "",
        last_failed_exam_date: str = "",
        previous_failed_dates: Sequence[str] = (),
    ) -> dict[str, Any]:
        return self._terminy.enroll_waitlist_atomic(
            term_code=term_code,
            term_id=term_id,
            expected_term_version=expected_term_version,
            course_name=course_name,
            capacity=capacity,
            participant_email=participant_email,
            participant_name=participant_name,
            ucastnik_kod=ucastnik_kod,
            course_code=course_code,
            last_failed_exam_date=last_failed_exam_date,
            previous_failed_dates=previous_failed_dates,
        )

    def promote_next_waitlist(self, term_ref: str) -> str | None:
        return self._terminy.promote_next_waitlist(term_ref)

    def cancel_waitlist_atomic(
        self,
        *,
        term_code: str = "",
        participant_email: str,
        term_id: str = "",
        expected_term_version: str = "",
    ) -> dict[str, Any]:
        return self._terminy.cancel_waitlist_atomic(
            term_code=term_code,
            participant_email=participant_email,
            term_id=term_id,
            expected_term_version=expected_term_version,
        )

    def enroll_waitlist(
        self,
        *,
        term_code: str,
        course_name: str,
        capacity: int,
        participant_email: str,
        participant_name: str,
        status: str,
    ) -> dict[str, Any]:
        return self._terminy.enroll_waitlist(
            term_code=term_code,
            course_name=course_name,
            capacity=capacity,
            participant_email=participant_email,
            participant_name=participant_name,
            status=status,
        )

    def update_waitlist_status(self, entry_id: int, status: str) -> None:
        self._terminy.update_waitlist_status(entry_id, status)

    def get_info_posta_backend(self) -> info_posta.PgInfoPostaBackend:
        return info_posta.PgInfoPostaBackend(vm=self.vm, database=self.database)

    def get_isds_live_overview(self, *, limit: int = 20) -> dict[str, Any]:
        safe_limit = max(1, min(100, int(limit)))
        pw_state: dict[str, Any] = {}
        state_path = Path("/var/lib/polarita-isds/heslo-stav.json")
        try:
            if state_path.is_file():
                loaded = json.loads(state_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    pw_state = loaded
        except Exception:
            pw_state = {}
        databox_id = str(pw_state.get("databox_id") or "w9bbdva")
        exp_raw = str(pw_state.get("password_expires_at") or "").strip()
        try:
            runs = self.query_json(
                "SELECT run_id::text AS run_id, started_at::text AS started_at, finished_at::text AS finished_at, "
                "databox_id, env_mode, isds_mode, http_status, messages_listed, messages_new, zfo_archived, "
                "status, error_sanitized "
                "FROM polarita_isds.isds_sync_beh "
                "ORDER BY finished_at DESC NULLS LAST, started_at DESC LIMIT 1"
            )
            stats_rows = self.query_json(
                "SELECT COUNT(*)::int AS celkem, "
                "COUNT(*) FILTER (WHERE priority = 'P1')::int AS p1, "
                "COUNT(*) FILTER (WHERE camel_flagged)::int AS camel "
                "FROM polarita_isds.isds_zprava"
            )
            msgs = self.query_json(
                "SELECT databox_id, dm_id, env_mode, sender_id, sender_name, annotation_sanitized, ref_number, "
                "delivery_time::text AS delivery_time, acceptance_time::text AS acceptance_time, "
                "fikce_doruceni_at::text AS fikce_doruceni_at, legal_deadline_at::text AS legal_deadline_at, "
                "priority, target_agent_id, case_id, zfo_path, zfo_sha256, camel_flagged, status "
                "FROM polarita_isds.isds_zprava "
                f"ORDER BY delivery_time DESC NULLS LAST, created_at DESC LIMIT {safe_limit}"
            )
            last_run = runs[0] if runs else None
            if isinstance(last_run, Mapping) and str(last_run.get("databox_id") or "").strip():
                databox_id = str(last_run["databox_id"]).strip()
            stats = stats_rows[0] if stats_rows else {"celkem": 0, "p1": 0, "camel": 0}
            return {
                "available": True,
                "databox_id": databox_id,
                "password_expires_at": exp_raw,
                "password_days_left": _compute_isds_password_days_left(exp_raw),
                "last_run": last_run,
                "stats": {
                    "celkem": int(stats.get("celkem") or 0),
                    "p1": int(stats.get("p1") or 0),
                    "camel": int(stats.get("camel") or 0),
                },
                "messages": msgs,
            }
        except Exception as exc:
            return {
                "available": False,
                "databox_id": databox_id,
                "password_expires_at": exp_raw,
                "password_days_left": _compute_isds_password_days_left(exp_raw),
                "error": str(exc),
                "last_run": None,
                "stats": {"celkem": 0, "p1": 0, "camel": 0},
                "messages": [],
            }


_DEFAULT_MEMORY_BACKEND: InMemoryVlna34Backend | None = None


def _get_backend(db: Any = None) -> Any:
    global _DEFAULT_MEMORY_BACKEND
    if db is not None:
        return db
    if os.environ.get("POLARITA_VLNA34_BACKEND") == "memory":
        if _DEFAULT_MEMORY_BACKEND is None:
            _DEFAULT_MEMORY_BACKEND = InMemoryVlna34Backend()
        return _DEFAULT_MEMORY_BACKEND
    return PgLhutnikBackend()


# =============================================================================
# Sdílené pomocné funkce pro HTML, parsování těla a odpovědi
# =============================================================================

def _html_resp(status: int, html_body: str) -> tuple[int, str, bytes]:
    return (status, "text/html; charset=utf-8", html_body.encode("utf-8"))


def _json_resp(status: int, payload: Any) -> tuple[int, str, bytes]:
    return (status, "application/json; charset=utf-8", json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def _render_page(
    title: str,
    subtitle: str,
    body_html: str,
    *,
    prefix: str = "",
    profile: Mapping[str, Any] | None = None,
    flash: str = "",
    flash_kind: str = "ok",
) -> str:
    p = prefix.rstrip("/")
    home_href = f"{p}/" if p else "/"
    user_label = _esc((profile or {}).get("full_name") or (profile or {}).get("email") or "Polarita SSO")
    flash_html = ""
    if flash:
        cls = "alert-err" if flash_kind == "err" else "alert-ok"
        flash_html = f'<div class="alert {cls}">{_esc(flash)}</div>'

    nav_links = (
        f'<a class="btn btn-sec" href="{_esc(home_href)}">← Zpět do Kokpitu</a>'
        f'<a class="btn btn-sec" href="{_esc(p)}/posta">Pošta</a>'
        f'<a class="btn btn-sec" href="{_esc(p)}/hovory">Hovory</a>'
        f'<a class="btn btn-sec" href="{_esc(p)}/teren">Terén</a>'
        f'<a class="btn btn-sec" href="{_esc(p)}/van-wms">VAN-01</a>'
        f'<a class="btn btn-sec" href="{_esc(p)}/dilna">Dílna</a>'
        f'<a class="btn btn-sec" href="{_esc(p)}/svj">SVJ</a>'
        f'<a class="btn btn-sec" href="{_esc(p)}/ocr-faktur">OCR</a>'
        f'<a class="btn btn-sec" href="{_esc(p)}/cashflow">Cash-flow</a>'
        f'<a class="btn btn-sec" href="{_esc(p)}/bom">BOM</a>'
        f'<a class="btn btn-sec" href="{_esc(p)}/skoleni">Školení</a>'
        f'<a class="btn btn-sec" href="{_esc(p)}/prirucka">Příručka</a>'
    )
    return f"""<!doctype html>
<html lang="cs">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>{_esc(title)} · Polarita s.r.o.</title>
  <style>{_CSS}</style>
</head>
<body>
  <div class="wrap">
    <div class="top">
      <div>
        <div class="brand">Polarita s.r.o. · {_esc(title)}</div>
        <p style="margin:2px 0 0;font-size:13px">{_esc(subtitle)} · Uživatel: <code>{user_label}</code></p>
      </div>
      <div class="row">{nav_links}</div>
    </div>
    {flash_html}
    {body_html}
  </div>
</body>
</html>"""


def _parse_post_payload(raw_body: bytes, content_type: str) -> tuple[dict[str, str], Any | None]:
    text = raw_body.decode("utf-8", errors="replace")
    ct = (content_type or "").lower()
    if "application/json" in ct or text.lstrip().startswith(("{", "[")):
        parsed = json.loads(text) if text.strip() else {}
        if isinstance(parsed, dict):
            return ({str(k): "" if v is None else str(v) for k, v in parsed.items()}, parsed)
        return ({}, parsed)
    qs = parse_qs(text, keep_blank_values=True)
    return ({k: v[0] for k, v in qs.items()}, None)


def render_kokpit_vlna34_cards(prefix: str = "") -> str:
    """Vrátí kompaktní sekci s 11 klikacími kartami do Kokpitu pro moduly Vlny 3 a 4."""
    p = prefix.rstrip("/")
    tiles = "".join(
        f'<a class="app-tile" href="{_esc(p + route)}" target="_blank" rel="noopener noreferrer">'
        f'<strong>{_esc(title)}</strong><span>{_esc(desc)}</span></a>'
        for route, title, desc in KOKPIT_VLNA34_CARDS
    )
    return (
        '<div class="card">'
        '<h2>Moduly Vlny 3 a Vlny 4 (živý provoz · PostgreSQL)</h2>'
        '<p>Přímý vstup do živých provozních obrazovek napojených na <code>db_erp_lhutnik</code> (<code>polarita_vlna34</code>).</p>'
        f'<div class="apps">{tiles}</div>'
        '</div>'
    )


# =============================================================================
# M-13: Terénní PWA (/teren, /api/teren/...)
# =============================================================================

def _build_m13_engine(
    storage_dir: str | Path,
    backend: Any,
    *,
    paperless_consume_dir: str | Path | None = None,
) -> m13.FieldPwaEngine:
    meridla = {r["evidencni_cislo"]: r for r in backend.list_meridla()}
    dispatches: dict[str, dict[str, Any]] = {}
    if hasattr(backend, "list_pwa_dispatches"):
        for d in backend.list_pwa_dispatches():
            spis = str(d.get("spis_id") or "").strip().upper()
            if spis:
                dispatches[spis] = dict(d)
    return m13.FieldPwaEngine(
        storage_dir=storage_dir,
        paperless_consume_dir=paperless_consume_dir,
        meters_catalog=meridla,
        dispatches_catalog=dispatches,
    )


def _is_authenticated_profile(profile: Mapping[str, Any] | None) -> bool:
    if not profile:
        return False
    uid = str(profile.get("uid") or "").strip().lower()
    if uid == "public":
        return False
    return bool(
        str(profile.get("employee_id") or "").strip()
        or str(profile.get("email") or "").strip()
        or uid
    )


def _resolve_persisted_teren_path(raw_path: str) -> Path | None:
    cleaned = str(raw_path or "").strip()
    if not cleaned:
        return None
    storage_root = _get_terenni_storage_dir().resolve()
    candidate = Path(cleaned).resolve()
    try:
        candidate.relative_to(storage_root)
    except ValueError:
        return None
    return candidate


def _resolve_persisted_teren_pdf(row: Mapping[str, Any]) -> Path | None:
    payload = row.get("payload") if isinstance(row.get("payload"), Mapping) else {}
    raw_path = str(row.get("pdf_path") or payload.get("spis_pdf_path") or "").strip()
    return _resolve_persisted_teren_path(raw_path)


def _render_teren_page(
    backend: Any, profile: Mapping[str, Any], prefix: str, *, flash: str = "", flash_kind: str = "ok"
) -> str:
    p = prefix.rstrip("/")
    rows = backend.list_pwa_protocols(include_practice=False) if hasattr(backend, "list_pwa_protocols") else []
    all_rows = backend.list_pwa_protocols(include_practice=True) if hasattr(backend, "list_pwa_protocols") else []
    practice_rows = [r for r in all_rows if bool(r.get("is_practice"))]
    try:
        meridla = backend.list_meridla()
    except Exception:
        meridla = []
    trs = "".join(
        f"<tr><td><code>{_esc(r['spis_id'])}</code></td>"
        f"<td><code>{_esc(r['protocol_id'])}</code></td>"
        f"<td>{_esc(r['dispatch_type'])}</td>"
        f"<td><code>{_esc(r['meter_evidencni_cislo'])}</code></td>"
        f"<td>{_esc(r['photos_count'])}</td>"
        f"<td><span class='badge badge-ok'>{_esc(r['status'])}</span></td>"
        f"<td><code>{_esc(str(r['protocol_sha256'])[:16])}…</code> "
        f"<a class='btn btn-sec' style='padding:3px 8px;font-size:12px' href='{_esc(p)}/terenni-pwa/protokol/{_esc(quote(str(r['protocol_id'])))}/pdf'>PDF</a> "
        f"<a class='btn btn-sec' style='padding:3px 8px;font-size:12px' href='{_esc(p)}/terenni-pwa/protokol/{_esc(quote(str(r['protocol_id'])))}/prilohy'>Přílohy</a></td></tr>"
        for r in rows
    )
    practice_trs = "".join(
        f"<tr><td><span class='badge badge-warn'>CVIČNÝ ZÁZNAM</span> <code>{_esc(r['spis_id'])}</code></td>"
        f"<td><code>{_esc(r['protocol_id'])}</code></td>"
        f"<td>{_esc(r['dispatch_type'])}</td>"
        f"<td><code>{_esc(r['technician_id'])}</code></td>"
        f"<td><code>{_esc(str(r['protocol_sha256'])[:16])}…</code></td></tr>"
        for r in practice_rows
    )
    meter_badges = " ".join(
        f"<span class='badge'><code>{_esc(m['evidencni_cislo'])}</code> platné do {_esc(m['kalibrace_platna_do'])}</span>"
        for m in meridla
    )
    auth_tech = str(profile.get("employee_id") or "").strip() or "3403"
    body = f"""
    <div class="card">
      <h2>Terénní offline PWA (M-13) — přehled skutečných synchronizovaných výjezdů</h2>
      <p>Aktivní měřidla: {meter_badges or '<span class="badge badge-err">Registr měřidel nedostupný</span>'}</p>
      <div class="row" style="margin-bottom:10px">
        <a class="btn btn-sec" href="{_esc(p)}/teren/offline">Offline fallback HTML</a>
        <a class="btn btn-sec" href="{_esc(p)}/teren/manifest.webmanifest">PWA Manifest</a>
        <a class="btn btn-sec" href="{_esc(p)}/teren/sw.js">Service Worker</a>
        <a class="btn btn-sec" href="{_esc(p)}/api/teren/vyjezdy">JSON API přidělených výjezdů</a>
      </div>
      <table>
        <thead><tr><th>Spis</th><th>Protokol</th><th>Typ</th><th>Měřidlo</th><th>Fotky</th><th>Stav</th><th>SHA-256 / PDF / Přílohy</th></tr></thead>
        <tbody>{trs or '<tr><td colspan="7">Žádné záznamy</td></tr>'}</tbody>
      </table>
    </div>
    <div class="card">
      <h2>Cvičný / simulační režim (odděleno od skutečných spisů)</h2>
      <p><span class="badge badge-warn">CVIČNÝ REŽIM</span> Záznamy odeslané tímto formulářem jsou označeny jako cvičné (<code>is_practice=true</code>), neodesílají se do Paperless a nevstupují do skutečné evidence spisů.</p>
      <form method="post" action="{_esc(p)}/api/teren/cvicny-sync">
        <input type="hidden" name="is_practice" value="1">
        <div class="fgrid">
          <div><label for="teren-spis-id">Spis ID (cvičný)</label><input id="teren-spis-id" name="spis_id" value="POL-2026-00413" required></div>
          <div><label for="teren-idem-key">Klíč idempotence</label><input id="teren-idem-key" name="idempotency_key" value="cvicny-pol-2026-00413-web-1" required></div>
          <div><label for="teren-meter-code">Měřidlo</label><input id="teren-meter-code" name="meter_code" value="MER-E2A-001" required></div>
          <div><label for="teren-tech-id">Technik</label><input id="teren-tech-id" name="technician_id" value="{_esc(auth_tech)}" required></div>
        </div>
        <button class="btn btn-sec" type="submit">Spustit cvičnou synchronizaci (mimo ostrý spis)</button>
      </form>
      <table style="margin-top:12px">
        <thead><tr><th>Cvičný spis</th><th>Protokol</th><th>Typ</th><th>Technik</th><th>SHA-256</th></tr></thead>
        <tbody>{practice_trs or '<tr><td colspan="5">Žádné cvičné záznamy</td></tr>'}</tbody>
      </table>
    </div>
    """
    return _render_page("M-13 Terénní PWA", "Offline-first revize a synchronizace", body, prefix=prefix, profile=profile, flash=flash, flash_kind=flash_kind)


def _handle_teren_dispatches(
    query: Mapping[str, list[str]], backend: Any, profile: Mapping[str, Any]
) -> tuple[int, str, bytes]:
    if not _is_authenticated_profile(profile):
        return _json_resp(403, {"ok": False, "error_code": "NEPRIHLASENY_UZIVATEL", "error": "Výjezdy vyžadují přihlášení technika."})

    auth_emp_id = str(profile.get("employee_id") or "").strip()
    is_exec = bool(profile.get("is_executive")) or auth_emp_id == "1001"
    req_tech = (query.get("technician_id") or [""])[0].strip()
    target_date = (query.get("date") or [""])[0].strip() or None

    if not is_exec:
        if not auth_emp_id:
            return _json_resp(403, {"ok": False, "error_code": "CHYBI_IDENTITA_TECHNIKA", "error": "Přihlášený účet nemá osobní číslo technika."})
        if req_tech and req_tech != auth_emp_id:
            return _json_resp(
                403,
                {
                    "ok": False,
                    "error_code": "CIZI_VYJEZDY_ZAKAZANY",
                    "error": f"Technik {auth_emp_id} nesmí číst výjezdy přiřazené technikovi {req_tech}.",
                },
            )
        scoped_tech: str | None = auth_emp_id
    else:
        scoped_tech = req_tech or None

    try:
        meridla = {m["evidencni_cislo"]: m for m in backend.list_meridla()}
    except Exception:
        meridla = {}

    raw_dispatches = (
        backend.list_pwa_dispatches(technician_id=scoped_tech, target_date=target_date)
        if hasattr(backend, "list_pwa_dispatches")
        else []
    )
    enriched_dispatches: list[dict[str, Any]] = []
    for d in raw_dispatches:
        dtype = str(d.get("dispatch_type") or "revize_ez")
        mcode = str(d.get("meter_code") or "").strip().upper()
        enriched_dispatches.append({
            **d,
            "checklist_template": [dict(x) for x in m13.CHECKLIST_TEMPLATES.get(dtype, ())],
            "meter_snapshot": dict(meridla[mcode]) if mcode in meridla else None,
            "min_photos": max(m13.MIN_PHOTOS_REQUIRED, int(d.get("min_photos") or m13.MIN_PHOTOS_REQUIRED)),
        })

    protocols = backend.list_pwa_protocols(include_practice=False, technician_id=scoped_tech)
    return _json_resp(
        200,
        {
            "ok": True,
            "technician_id": scoped_tech or auth_emp_id,
            "offline_ready": True,
            "pwa_idb_name": m13.PWA_IDB_NAME,
            "cache_name": m13.PWA_CACHE_NAME,
            "dispatches": enriched_dispatches,
            "protocols": protocols,
            "checklist_templates": {k: [dict(x) for x in v] for k, v in m13.CHECKLIST_TEMPLATES.items()},
        },
    )


def _handle_teren_sync(
    raw_body: bytes,
    content_type: str,
    backend: Any,
    profile: Mapping[str, Any] | None = None,
    *,
    is_practice_route: bool = False,
) -> tuple[int, str, bytes]:
    form, json_obj = _parse_post_payload(raw_body, content_type)
    storage_dir = _get_terenni_storage_dir()
    paperless_dir = _get_paperless_consume_dir()
    try:
        storage_dir.mkdir(parents=True, exist_ok=True)
        if paperless_dir is not None and not is_practice_route:
            paperless_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return _json_resp(
            500,
            {
                "ok": False,
                "persisted": False,
                "error_code": "ULOZISTE_NEDOSTUPNE",
                "error": f"Trvalé úložiště terénních protokolů není zapisovatelné: {exc}",
            },
        )

    raw_practice_flag = (
        json_obj.get("is_practice")
        if isinstance(json_obj, dict) and "is_practice" in json_obj
        else form.get("is_practice")
    )
    is_practice = bool(
        is_practice_route
        or str(raw_practice_flag or "").strip().lower() in {"1", "true", "ano", "yes"}
    )

    # Idempotence před zápisem: pokud klíč existuje v DB a PDF je ověřitelně na disku, vrátíme stávající protokol.
    candidate_idem = ""
    if isinstance(json_obj, dict) and "items" not in json_obj:
        candidate_idem = str(json_obj.get("idempotency_key") or json_obj.get("client_sync_id") or "").strip()
    elif not json_obj:
        candidate_idem = str(form.get("idempotency_key") or form.get("client_sync_id") or "").strip()

    if candidate_idem and hasattr(backend, "get_pwa_protocol_by_idempotency"):
        existing_row = backend.get_pwa_protocol_by_idempotency(candidate_idem)
        if existing_row is not None:
            existing_pdf = _resolve_persisted_teren_pdf(existing_row)
            expected_sha = str(existing_row.get("protocol_sha256") or "")
            if (
                existing_pdf is not None
                and existing_pdf.is_file()
                and hashlib.sha256(existing_pdf.read_bytes()).hexdigest() == expected_sha
            ):
                proto_id = str(existing_row["protocol_id"])
                existing_payload = existing_row.get("payload") if isinstance(existing_row.get("payload"), Mapping) else {}
                return _json_resp(
                    200,
                    {
                        "ok": True,
                        "persisted": True,
                        "is_practice": bool(existing_row.get("is_practice")),
                        "inserted": 0,
                        "deduplicated": True,
                        "protocol_id": proto_id,
                        "protocol_sha256": expected_sha,
                        "pdf_path": str(existing_pdf),
                        "pdf_url": f"/terenni-pwa/protokol/{quote(proto_id)}/pdf",
                        "attachments_url": f"/terenni-pwa/protokol/{quote(proto_id)}/prilohy",
                        "persisted_photos": existing_payload.get("persisted_photos") or [],
                        "persisted_signature": existing_payload.get("persisted_signature") or {},
                        "sync": {
                            "status": "ok",
                            "persisted": True,
                            "is_practice": bool(existing_row.get("is_practice")),
                            "deduplicated": True,
                            "idempotency_key": candidate_idem,
                            "spis_id": str(existing_row["spis_id"]),
                            "protocol_id": proto_id,
                            "protocol_sha256": expected_sha,
                            "spis_pdf_path": str(existing_pdf),
                        },
                    },
                )

    try:
        engine = _build_m13_engine(
            storage_dir,
            backend,
            paperless_consume_dir=None if is_practice else paperless_dir,
        )
    except Exception as exc:
        return _json_resp(503, {"ok": False, "persisted": False, "error_code": "REGISTR_MERIDEL_NEDOSTUPNY", "error": str(exc)})

    auth_tech_id = str((profile or {}).get("employee_id") or "").strip()

    if json_obj and ("items" in json_obj or "checklist" in json_obj):
        batch_payload = deepcopy(json_obj)
        if "items" in batch_payload and isinstance(batch_payload["items"], list):
            for it in batch_payload["items"]:
                if isinstance(it, dict):
                    if not str(it.get("technician_id") or "").strip() and auth_tech_id:
                        it["technician_id"] = auth_tech_id
                    if is_practice:
                        it["is_practice"] = True
        else:
            if not str(batch_payload.get("technician_id") or "").strip() and auth_tech_id:
                batch_payload["technician_id"] = auth_tech_id
            if is_practice:
                batch_payload["is_practice"] = True
    elif is_practice:
        spis_id = (form.get("spis_id") or "POL-2026-00413").strip().upper()
        idem_key = (form.get("idempotency_key") or f"cvicny-{spis_id.lower()}-{secrets.token_hex(4)}").strip()
        meter_code = (form.get("meter_code") or "MER-E2A-001").strip().upper()
        tech_id = (form.get("technician_id") or auth_tech_id or "3403").strip()
        today_iso = date.today().isoformat()
        tpl = engine.get_checklist_template("revize_ez")
        checklist: dict[str, Any] = {item["id"]: True for item in tpl}
        checklist["poznamka_zavady"] = "CVIČNÝ ZÁZNAM (simulace — mimo skutečný spis)."
        photos = []
        for idx in range(1, 6):
            b64 = m13._synthetic_png_b64(f"cvicny-{spis_id}-photo-{idx}")
            sha = hashlib.sha256(base64.b64decode(b64)).hexdigest()
            photos.append({
                "filename": f"cvicny-{spis_id}-{idx:02d}.png",
                "captured_at": f"{today_iso}T09:{10 + idx:02d}:00+01:00",
                "gps": {"lat": 50.0755, "lon": 14.4378, "accuracy_m": 5.0},
                "sha256": sha,
                "content_b64": b64,
            })
        batch_payload = {
            "client_sync_id": idem_key,
            "idempotency_key": idem_key,
            "spis_id": spis_id,
            "protocol_id": f"CVICNY-{spis_id}-{secrets.token_hex(3).upper()}",
            "dispatch_type": "revize_ez",
            "technician_id": tech_id,
            "is_practice": True,
            "locked_at": f"{today_iso}T09:42:00+01:00",
            "meter": {"evidencni_cislo": meter_code},
            "checklist": checklist,
            "photos": photos,
            "signature": {
                "signer_name": "Cvičný záznam Polarita",
                "signed_at": f"{today_iso}T09:40:00+01:00",
                "signature_svg": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 40"><path d="M5 25 L110 15" stroke="#0f172a"/></svg>',
                "signature_png_b64": m13._synthetic_png_b64(f"cvicny-sig-{spis_id}-{tech_id}"),
            },
        }
    else:
        return _json_resp(
            422,
            {
                "ok": False,
                "persisted": False,
                "error_code": "CHYBI_SKUTECNY_PROTOKOL",
                "error": "Produkční synchronizace /api/teren/sync vyžaduje úplná data protokolu (checklist, fotografie, podpis). Pro cvičnou simulaci použijte /api/teren/cvicny-sync.",
            },
        )

    try:
        sync_res = engine.sync_offline_batch(batch_payload)
    except m13.FieldPwaError as exc:
        return _json_resp(exc.http_status, exc.to_dict())

    items = sync_res.get("results") if "results" in sync_res else [sync_res]
    inserted = 0
    last_proto_id = ""
    last_sha = ""
    last_pdf_path = ""
    last_photos: list[dict[str, Any]] = []
    last_sig: dict[str, Any] = {}
    for res in items:
        proto_id = str(res.get("protocol_id") or "")
        idem = str(res.get("idempotency_key") or batch_payload.get("idempotency_key") or proto_id)
        spis = str(res.get("spis_id") or batch_payload.get("spis_id") or "")
        pdf_path_str = str(res.get("spis_pdf_path") or "").strip()
        paperless_pdf_str = str(res.get("paperless_pdf_path") or "").strip()
        proto_sha = str(res.get("protocol_sha256") or res.get("pdf_sha256") or "").strip()
        res_is_practice = bool(res.get("is_practice") or is_practice)

        # Tvrdá kontrola trvalé perzistence PDF před zápisem do DB a potvrzením klientovi.
        pdf_file = Path(pdf_path_str) if pdf_path_str else None
        if pdf_file is None or not pdf_file.is_file():
            return _json_resp(
                500,
                {
                    "ok": False,
                    "persisted": False,
                    "error_code": "PDF_NEULOZENO",
                    "error": f"Trvalý soubor PDF pro protokol {proto_id} nebyl nalezen na disku.",
                },
            )
        actual_sha = hashlib.sha256(pdf_file.read_bytes()).hexdigest()
        if not proto_sha or actual_sha != proto_sha:
            return _json_resp(
                500,
                {
                    "ok": False,
                    "persisted": False,
                    "error_code": "PDF_INTEGRITA_SELHALA",
                    "error": f"SHA-256 uloženého PDF pro protokol {proto_id} nesouhlasí.",
                },
            )

        meter_ev = str(
            res.get("meter_evidencni_cislo")
            or (batch_payload.get("meter") or {}).get("evidencni_cislo")
            or batch_payload.get("meter_evidencni_cislo")
            or ""
        )
        persisted_photos = list(res.get("persisted_photos") or [])
        persisted_sig = dict(res.get("persisted_signature") or {})
        saved = backend.save_pwa_protocol({
            "idempotency_key": idem,
            "spis_id": spis,
            "protocol_id": proto_id,
            "dispatch_type": str(res.get("dispatch_type") or batch_payload.get("dispatch_type") or "revize_ez"),
            "technician_id": str(res.get("technician_id") or batch_payload.get("technician_id") or auth_tech_id or "3403"),
            "meter_evidencni_cislo": meter_ev,
            "photos_count": int(res.get("photos_count") or len(persisted_photos)),
            "protocol_sha256": proto_sha,
            "pdf_path": str(pdf_file),
            "status": "PRACTICE" if res_is_practice else "SYNCED",
            "is_practice": res_is_practice,
            "payload": {
                "deduplicated": bool(res.get("deduplicated")),
                "is_practice": res_is_practice,
                "spis_pdf_path": str(pdf_file),
                "paperless_pdf_path": paperless_pdf_str,
                "paperless_doc_ref": str(res.get("paperless_doc_ref") or ""),
                "attachments_dir": str(res.get("attachments_dir") or ""),
                "persisted_photos": persisted_photos,
                "persisted_signature": persisted_sig,
            },
        })
        if saved:
            inserted += 1
        last_proto_id = proto_id
        last_sha = proto_sha
        last_pdf_path = str(pdf_file)
        last_photos = persisted_photos
        last_sig = persisted_sig

    return _json_resp(
        200,
        {
            "ok": True,
            "persisted": True,
            "is_practice": is_practice,
            "inserted": inserted,
            "deduplicated": inserted == 0,
            "protocol_id": last_proto_id,
            "protocol_sha256": last_sha,
            "pdf_path": last_pdf_path,
            "pdf_url": f"/terenni-pwa/protokol/{quote(last_proto_id)}/pdf" if last_proto_id else "",
            "attachments_url": f"/terenni-pwa/protokol/{quote(last_proto_id)}/prilohy" if last_proto_id else "",
            "persisted_photos": last_photos,
            "persisted_signature": last_sig,
            "sync": sync_res,
        },
    )


def _handle_teren_pdf(
    protocol_id: str,
    query: Mapping[str, list[str]],
    backend: Any,
    profile: Mapping[str, Any],
) -> tuple[int, str, bytes]:
    if not _is_authenticated_profile(profile):
        return _json_resp(403, {"ok": False, "error": "Stažení terénního protokolu vyžaduje přihlášení."})
    pid = (protocol_id or (query.get("protocol_id") or query.get("id") or [""])[0]).strip()
    if not pid:
        return _json_resp(400, {"ok": False, "error": "Chybí identifikátor protokolu."})
    row = backend.get_pwa_protocol(pid) if hasattr(backend, "get_pwa_protocol") else None
    if row is None:
        return _json_resp(404, {"ok": False, "error": f"Terénní protokol '{pid}' nebyl nalezen."})
    pdf_path = _resolve_persisted_teren_pdf(row)
    if pdf_path is None or not pdf_path.is_file():
        return _json_resp(404, {"ok": False, "error": f"Soubor PDF pro protokol '{pid}' není v trvalém úložišti dostupný."})
    pdf_bytes = pdf_path.read_bytes()
    actual_sha = hashlib.sha256(pdf_bytes).hexdigest()
    expected_sha = str(row.get("protocol_sha256") or "")
    if expected_sha and actual_sha != expected_sha:
        return _json_resp(
            500,
            {
                "ok": False,
                "error_code": "PDF_INTEGRITA_SELHALA",
                "error": "Otisk SHA-256 uloženého PDF nesouhlasí s evidencí v databázi.",
            },
        )
    return (200, "application/pdf", pdf_bytes)


def _handle_teren_attachments(
    protocol_id: str, backend: Any, profile: Mapping[str, Any]
) -> tuple[int, str, bytes]:
    if not _is_authenticated_profile(profile):
        return _json_resp(403, {"ok": False, "error": "Přílohy terénního protokolu vyžadují přihlášení."})
    row = backend.get_pwa_protocol(protocol_id) if hasattr(backend, "get_pwa_protocol") else None
    if row is None:
        return _json_resp(404, {"ok": False, "error": f"Terénní protokol '{protocol_id}' nebyl nalezen."})
    payload = row.get("payload") if isinstance(row.get("payload"), Mapping) else {}
    photos_out = []
    for ph in (payload.get("persisted_photos") or []):
        if not isinstance(ph, Mapping):
            continue
        p_path = _resolve_persisted_teren_path(str(ph.get("path") or ""))
        idx = int(ph.get("index") or 0)
        photos_out.append({
            "index": idx,
            "attachment_id": ph.get("attachment_id") or f"foto-{idx:02d}",
            "filename": ph.get("filename") or "",
            "sha256": ph.get("sha256") or "",
            "size_bytes": ph.get("size_bytes") or 0,
            "available": bool(p_path and p_path.is_file()),
            "download_url": f"/terenni-pwa/protokol/{quote(protocol_id)}/foto/{idx}",
        })
    sig_meta = payload.get("persisted_signature") if isinstance(payload.get("persisted_signature"), Mapping) else {}
    svg_p = _resolve_persisted_teren_path(str(sig_meta.get("svg_path") or ""))
    png_p = _resolve_persisted_teren_path(str(sig_meta.get("png_path") or ""))
    meta_p = _resolve_persisted_teren_path(str(sig_meta.get("meta_path") or ""))
    return _json_resp(
        200,
        {
            "ok": True,
            "protocol_id": str(row["protocol_id"]),
            "spis_id": str(row["spis_id"]),
            "is_practice": bool(row.get("is_practice")),
            "pdf_url": f"/terenni-pwa/protokol/{quote(protocol_id)}/pdf",
            "photos": photos_out,
            "signature": {
                "signer_name": sig_meta.get("signer_name") or "",
                "signed_at": sig_meta.get("signed_at") or "",
                "format": sig_meta.get("format") or "",
                "signature_sha256": sig_meta.get("signature_sha256") or "",
                "has_svg": bool(svg_p and svg_p.is_file()),
                "has_png": bool(png_p and png_p.is_file()),
                "has_meta": bool(meta_p and meta_p.is_file()),
                "download_url": f"/terenni-pwa/protokol/{quote(protocol_id)}/podpis",
            },
        },
    )


def _handle_teren_photo(
    protocol_id: str, photo_index: int, backend: Any, profile: Mapping[str, Any]
) -> tuple[int, str, bytes]:
    if not _is_authenticated_profile(profile):
        return _json_resp(403, {"ok": False, "error": "Stažení fotografie vyžaduje přihlášení."})
    row = backend.get_pwa_protocol(protocol_id) if hasattr(backend, "get_pwa_protocol") else None
    if row is None:
        return _json_resp(404, {"ok": False, "error": f"Terénní protokol '{protocol_id}' nebyl nalezen."})
    payload = row.get("payload") if isinstance(row.get("payload"), Mapping) else {}
    target = next(
        (ph for ph in (payload.get("persisted_photos") or []) if isinstance(ph, Mapping) and int(ph.get("index") or 0) == photo_index),
        None,
    )
    if target is None:
        return _json_resp(404, {"ok": False, "error": f"Fotografie #{photo_index} protokolu '{protocol_id}' nenalezena."})
    photo_path = _resolve_persisted_teren_path(str(target.get("path") or ""))
    if photo_path is None or not photo_path.is_file():
        return _json_resp(404, {"ok": False, "error": f"Soubor fotografie #{photo_index} není v úložišti dostupný."})
    data = photo_path.read_bytes()
    expected_sha = str(target.get("sha256") or "")
    if expected_sha and hashlib.sha256(data).hexdigest() != expected_sha:
        return _json_resp(500, {"ok": False, "error_code": "PRILOHA_INTEGRITA_SELHALA", "error": "SHA-256 uložené fotografie nesouhlasí."})
    ext = photo_path.suffix.lower()
    ct = "image/png" if ext == ".png" else ("image/webp" if ext == ".webp" else "image/jpeg")
    return (200, ct, data)


def _handle_teren_signature(
    protocol_id: str, query: Mapping[str, list[str]], backend: Any, profile: Mapping[str, Any]
) -> tuple[int, str, bytes]:
    if not _is_authenticated_profile(profile):
        return _json_resp(403, {"ok": False, "error": "Stažení podpisu vyžaduje přihlášení."})
    row = backend.get_pwa_protocol(protocol_id) if hasattr(backend, "get_pwa_protocol") else None
    if row is None:
        return _json_resp(404, {"ok": False, "error": f"Terénní protokol '{protocol_id}' nebyl nalezen."})
    payload = row.get("payload") if isinstance(row.get("payload"), Mapping) else {}
    sig_meta = payload.get("persisted_signature") if isinstance(payload.get("persisted_signature"), Mapping) else {}
    req_fmt = (query.get("format") or ["json"])[0].strip().lower()
    svg_p = _resolve_persisted_teren_path(str(sig_meta.get("svg_path") or ""))
    png_p = _resolve_persisted_teren_path(str(sig_meta.get("png_path") or ""))
    meta_p = _resolve_persisted_teren_path(str(sig_meta.get("meta_path") or ""))

    svg_bytes = svg_p.read_bytes() if (svg_p and svg_p.is_file()) else b""
    png_bytes = png_p.read_bytes() if (png_p and png_p.is_file()) else b""
    expected_sha = str(sig_meta.get("signature_sha256") or "")
    if expected_sha and (svg_bytes or png_bytes):
        if svg_bytes and png_bytes:
            actual_sig_sha = hashlib.sha256(svg_bytes + b"|" + png_bytes).hexdigest()
        elif svg_bytes:
            actual_sig_sha = hashlib.sha256(svg_bytes).hexdigest()
        else:
            actual_sig_sha = hashlib.sha256(png_bytes).hexdigest()
        if actual_sig_sha != expected_sha:
            return _json_resp(500, {"ok": False, "error_code": "PODPIS_INTEGRITA_SELHALA", "error": "SHA-256 uloženého podpisu nesouhlasí."})

    if req_fmt == "svg":
        if not svg_bytes:
            return _json_resp(404, {"ok": False, "error": "SVG podpis není pro tento protokol uložen."})
        return (200, "image/svg+xml; charset=utf-8", svg_bytes)
    if req_fmt == "png":
        if not png_bytes:
            return _json_resp(404, {"ok": False, "error": "PNG podpis není pro tento protokol uložen."})
        return (200, "image/png", png_bytes)
    stored_meta = json.loads(meta_p.read_text(encoding="utf-8")) if (meta_p and meta_p.is_file()) else dict(sig_meta)
    if not svg_bytes and not png_bytes:
        return _json_resp(404, {"ok": False, "error": "Originál podpisu není v úložišti dostupný."})
    return _json_resp(
        200,
        {
            "ok": True,
            "protocol_id": str(row["protocol_id"]),
            "signer_name": stored_meta.get("signer_name") or "",
            "signed_at": stored_meta.get("signed_at") or "",
            "format": stored_meta.get("format") or "",
            "signature_sha256": expected_sha,
            "signature_svg": svg_bytes.decode("utf-8") if svg_bytes else "",
            "signature_png_b64": base64.b64encode(png_bytes).decode("ascii") if png_bytes else "",
            "strokes": stored_meta.get("strokes") or [],
        },
    )


# =============================================================================
# M-14a: VAN-01 Sklad (/van-wms, /van-wms/vydat, /van-wms/prijem)
# =============================================================================

def _build_van_service_from_rows(stock_rows: list[dict[str, Any]]) -> m14a.VanWmsService:
    svc = m14a.VanWmsService()
    for r in stock_rows:
        is_drum = bool(r.get("is_cable_drum"))
        rem_mm = int(r.get("remaining_mm") or 0) if is_drum else 0
        svc.register_stock_item(
            m14a.VanStockItem(
                van_code=r["van_code"],
                sku=r["sku"],
                name=r["name"],
                gtin=r.get("gtin") or "",
                unit=r["unit"],
                unit_cost_czk=Decimal(str(r.get("unit_cost_czk") or "0.00")),
                unit_price_czk=Decimal(str(r.get("unit_cost_czk") or "0.00")),
                quantity=Decimal(str(r.get("qty") or "0")),
                is_cable_drum=is_drum,
                drum_id=r["sku"] if is_drum else None,
                lot=r.get("lot") or None,
                initial_mm=rem_mm,
                remaining_mm=rem_mm,
            )
        )
    return svc


def _render_van_movement_rows(movements: list[dict[str, Any]]) -> str:
    rows: list[str] = []
    for m in movements:
        spis = str(m.get("spis_id") or "")
        is_receipt = spis.startswith("PRIJEM") or str(m.get("movement_type") or "") == "PRIJEM"
        kind_badge = (
            '<span class="badge badge-ok">PŘÍJEM</span>'
            if is_receipt
            else '<span class="badge badge-warn">VÝDEJ</span>'
        )
        rows.append(
            f"<tr><td>{kind_badge}</td>"
            f"<td><code>{_esc(m.get('van_code') or 'VAN-01')}</code></td>"
            f"<td><code>{_esc(spis)}</code></td>"
            f"<td><code>{_esc(m['sku'])}</code></td>"
            f"<td>{_esc(m['qty'])}</td>"
            f"<td>{(_esc(m['length_mm']) + ' mm') if int(m.get('length_mm') or 0) > 0 else '—'}</td>"
            f"<td>{_esc(m['batch_cost_czk'])} Kč</td>"
            f"<td><code>{_esc(m['issued_by'])}</code></td></tr>"
        )
    return "".join(rows)


def _render_van_wms_page(
    backend: Any, profile: Mapping[str, Any], prefix: str, *, flash: str = "", flash_kind: str = "ok"
) -> str:
    p = prefix.rstrip("/")
    all_stock = backend.list_all_van_stock() if hasattr(backend, "list_all_van_stock") else backend.list_van_stock("VAN-01")
    van_stock = backend.list_van_stock("VAN-01")
    movements = backend.list_van_movements(20)
    stock_rows = "".join(
        f"<tr><td><code>{_esc(r['van_code'])}</code></td>"
        f"<td><code>{_esc(r['sku'])}</code></td>"
        f"<td>{_esc(r['name'])}</td>"
        f"<td><code>{_esc(r['lot'])}</code></td>"
        f"<td>{_esc(r['qty'])} {_esc(r['unit'])}</td>"
        f"<td>{(_esc(r['remaining_mm']) + ' mm') if r['is_cable_drum'] else '—'}</td>"
        f"<td>{_esc(r['unit_cost_czk'])} Kč</td></tr>"
        for r in all_stock
    )
    move_rows = _render_van_movement_rows(movements)
    sku_opts = "".join(
        f"<option value=\"{_esc(r['sku'])}\">{_esc(r['sku'])} — {_esc(r['name'])}</option>"
        for r in (van_stock or all_stock)
    )
    body = f"""
    <div class="card">
      <div class="top" style="margin-bottom:10px">
        <h2 style="margin:0">Sklad ve vozidle VAN-01 a skladech (M-14)</h2>
        <div class="row">
          <a class="btn" href="{_esc(p)}/van-wms/prijem">+ Příjem na sklad</a>
        </div>
      </div>
      <table>
        <thead><tr><th>Sklad</th><th>SKU</th><th>Položka</th><th>Šarže</th><th>Stav</th><th>Buben (mm)</th><th>Cena/j.</th></tr></thead>
        <tbody>{stock_rows}</tbody>
      </table>
    </div>
    <div class="card">
      <h2>Výdej z vozidla na zakázku (včetně kabelových bubnů v mm)</h2>
      <form method="post" action="{_esc(p)}/van-wms/vydat">
        <div class="fgrid">
          <div><label>Vozidlo / sklad</label><input name="van_code" value="VAN-01" required></div>
          <div><label>Spis zakázky</label><input name="spis_id" value="POL-2026-00101" required></div>
          <div><label>Položka (SKU)</label><select name="sku">{sku_opts}</select></div>
          <div><label>Množství (ks / m)</label><input name="qty" value="2" required></div>
          <div><label>Délka pro kabelový buben (mm)</label><input name="length_mm" value="0"></div>
        </div>
        <button class="btn" type="submit">Vydat na zakázku a odepsat z VAN-01</button>
      </form>
    </div>
    <div class="card">
      <h2>Poslední pohyby materiálu (výdeje i příjmy)</h2>
      <table>
        <thead><tr><th>Typ</th><th>Sklad</th><th>Spis / Doklad</th><th>SKU</th><th>Množství</th><th>Délka mm</th><th>Hodnota</th><th>Audit</th></tr></thead>
        <tbody>{move_rows or '<tr><td colspan="8">Zatím žádné pohyby</td></tr>'}</tbody>
      </table>
    </div>
    """
    return _render_page("M-14 VAN-01 Sklad", "Mobilní sklad vozidla, příjem zásob a kabelové bubny", body, prefix=prefix, profile=profile, flash=flash, flash_kind=flash_kind)


def _render_van_prijem_page(
    backend: Any, profile: Mapping[str, Any], prefix: str, *, flash: str = "", flash_kind: str = "ok"
) -> str:
    p = prefix.rstrip("/")
    all_stock = backend.list_all_van_stock() if hasattr(backend, "list_all_van_stock") else backend.list_van_stock("VAN-01")
    movements = backend.list_van_movements(15)
    receipt_moves = [
        m for m in movements
        if str(m.get("spis_id") or "").startswith("PRIJEM") or str(m.get("movement_type") or "") == "PRIJEM"
    ]
    sku_datalist = "".join(
        f"<option value=\"{_esc(r['sku'])}\">{_esc(r['van_code'])} · {_esc(r['name'])} ({_esc(r['qty'])} {_esc(r['unit'])})</option>"
        for r in all_stock
    )
    stock_rows = "".join(
        f"<tr><td><code>{_esc(r['van_code'])}</code></td>"
        f"<td><code>{_esc(r['sku'])}</code></td>"
        f"<td>{_esc(r['name'])}</td>"
        f"<td><code>{_esc(r['lot'])}</code></td>"
        f"<td><strong>{_esc(r['qty'])} {_esc(r['unit'])}</strong></td>"
        f"<td>{(_esc(r['remaining_mm']) + ' mm') if r['is_cable_drum'] else '—'}</td>"
        f"<td>{_esc(r['unit_cost_czk'])} Kč</td></tr>"
        for r in all_stock
    )
    move_rows = _render_van_movement_rows(receipt_moves)
    body = f"""
    <div class="card">
      <div class="top" style="margin-bottom:10px">
        <h2 style="margin:0">+ Příjem zboží na sklad (M-14 WMS)</h2>
        <div class="row">
          <a class="btn btn-sec" href="{_esc(p)}/van-wms">← Zpět na přehled skladu</a>
        </div>
      </div>
      <p>Navýšení existující skladové karty nebo založení nové položky (sklad <code>VAN-01</code>, <code>SKLAD-HLAVNI</code>, <code>MAIN-101</code>). Každý příjem zapisuje auditní pohyb typu <code>PRIJEM</code>.</p>
      <form method="post" action="{_esc(p)}/van-wms/prijem">
        <div class="fgrid">
          <div>
            <label>Sklad / dodávka</label>
            <input name="van_code" list="wms-warehouses" value="VAN-01" required>
            <datalist id="wms-warehouses">
              <option value="VAN-01">Servisní vůz VAN-01</option>
              <option value="SKLAD-HLAVNI">Hlavní sklad SKLAD-HLAVNI</option>
              <option value="MAIN-101">Centrální sklad MAIN-101</option>
              <option value="VAN-02">Servisní vůz VAN-02</option>
            </datalist>
          </div>
          <div>
            <label>SKU / kód položky (existující nebo nový)</label>
            <input name="sku" list="wms-skus" placeholder="např. CYKY-J-3X25" required>
            <datalist id="wms-skus">{sku_datalist}</datalist>
          </div>
          <div>
            <label>Název položky (povinné u nové položky)</label>
            <input name="name" placeholder="např. Kabel CYKY-J 3x2,5">
          </div>
          <div>
            <label>Jednotka</label>
            <select name="unit">
              <option value="ks">ks</option>
              <option value="m">m</option>
              <option value="bal">bal</option>
              <option value="sada">sada</option>
              <option value="kg">kg</option>
              <option value="l">l</option>
            </select>
          </div>
          <div>
            <label>Množství (&gt; 0)</label>
            <input name="qty" type="text" placeholder="např. 100" required>
          </div>
          <div>
            <label>Nákupní cena / j. (Kč)</label>
            <input name="unit_cost_czk" type="text" value="0.00">
          </div>
          <div>
            <label>Kabelový buben (mm)</label>
            <select name="is_cable_drum">
              <option value="0">Ne (kusový / metráž)</option>
              <option value="1">Ano (kabelový buben v mm)</option>
            </select>
          </div>
          <div>
            <label>Délka bubnu v mm (volitelné)</label>
            <input name="length_mm" type="text" value="0">
          </div>
          <div>
            <label>Šarže / LOT</label>
            <input name="lot" placeholder="např. LOT-2026-P01">
          </div>
          <div>
            <label>EAN / GTIN (8–14 číslic)</label>
            <input name="gtin" placeholder="např. 08594001112223">
          </div>
          <div>
            <label>GS1 kód (volitelné dekódování)</label>
            <input name="gs1_code" placeholder="(01)...(10)...">
          </div>
          <div>
            <label>Dodavatel</label>
            <input name="supplier" placeholder="např. K&amp;V ELEKTRO a.s.">
          </div>
          <div>
            <label>Číslo dodacího listu / faktury</label>
            <input name="document_no" placeholder="např. DL-2026-0412">
          </div>
          <div>
            <label>Poznámka</label>
            <input name="note" placeholder="Volitelná poznámka k příjmu">
          </div>
          <div>
            <label>Klíč idempotence (volitelné)</label>
            <input name="idempotency_key" placeholder="např. prijem-dl-2026-0412-1">
          </div>
        </div>
        <button class="btn" type="submit">Zapsat příjem na sklad</button>
      </form>
    </div>
    <div class="card">
      <h2>Aktuální stav zásob</h2>
      <table>
        <thead><tr><th>Sklad</th><th>SKU</th><th>Položka</th><th>Šarže</th><th>Stav</th><th>Buben (mm)</th><th>Cena/j.</th></tr></thead>
        <tbody>{stock_rows}</tbody>
      </table>
    </div>
    <div class="card">
      <h2>Poslední příjmy (PRIJEM)</h2>
      <table>
        <thead><tr><th>Typ</th><th>Sklad</th><th>Doklad</th><th>SKU</th><th>Množství</th><th>Délka mm</th><th>Hodnota</th><th>Audit</th></tr></thead>
        <tbody>{move_rows or '<tr><td colspan="8">Zatím žádné příjmy</td></tr>'}</tbody>
      </table>
    </div>
    """
    return _render_page("Příjem zboží na sklad", "M-14 WMS · naskladnění a auditní zápis PRIJEM", body, prefix=prefix, profile=profile, flash=flash, flash_kind=flash_kind)


def _parse_bool_flag(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    return str(val or "").strip().lower() in {"1", "true", "on", "yes", "ano"}


def _handle_van_receipt(
    raw_body: bytes, content_type: str, backend: Any, profile: Mapping[str, Any], prefix: str
) -> tuple[int, str, bytes]:
    form, _ = _parse_post_payload(raw_body, content_type)
    van_code = (form.get("van_code") or "VAN-01").strip().upper()
    sku = (form.get("sku") or "").strip().upper()
    name = (form.get("name") or "").strip()
    unit = (form.get("unit") or "ks").strip().lower()
    qty_raw = (form.get("qty") if form.get("qty") is not None else (form.get("quantity") or "")).strip()
    unit_cost_raw = (form.get("unit_cost_czk") or "").strip()
    is_drum_flag = _parse_bool_flag(form.get("is_cable_drum"))
    length_mm_raw = (form.get("length_mm") or "").strip()
    gtin = (form.get("gtin") or "").strip()
    lot = (form.get("lot") or "").strip()
    gs1_code = (form.get("gs1_code") or "").strip()
    supplier = (form.get("supplier") or "").strip()
    document_no = (form.get("document_no") or "").strip()
    note = (form.get("note") or "").strip()
    idem_raw = (form.get("idempotency_key") or "").strip()

    try:
        clean_idem = m14a.sanitize_text(idem_raw, field_name="idempotency_key", max_len=96) if idem_raw else ""
        if clean_idem and hasattr(backend, "has_van_receipt_idempotency") and backend.has_van_receipt_idempotency(clean_idem):
            msg = f"Idempotentní opakování: příjem s klíčem '{clean_idem}' už byl dříve zaevidován (sklad nebyl duplicitně navýšen)."
            return _html_resp(200, _render_van_prijem_page(backend, profile, prefix, flash=msg))

        all_stock = backend.list_all_van_stock() if hasattr(backend, "list_all_van_stock") else backend.list_van_stock(van_code)
        svc = _build_van_service_from_rows(all_stock)

        length_mm_val: int | None = None
        if length_mm_raw and length_mm_raw != "0":
            try:
                length_mm_val = int(length_mm_raw)
            except ValueError as exc:
                raise m14a.VanWmsProblem(400, "Pole 'length_mm' musí být celé číslo.", error_code="NEPLATNA_DELKA") from exc

        person_no = int(profile.get("employee_id") or "3403") if str(profile.get("employee_id") or "").isdigit() else 3403
        res = svc.prijmi_zbozi(
            van_code=van_code,
            sku=sku,
            quantity=qty_raw or None,
            person_no=person_no,
            name=name,
            unit=unit,
            unit_cost_czk=unit_cost_raw if unit_cost_raw != "" else None,
            gtin=gtin,
            lot=lot,
            gs1_code=gs1_code,
            is_cable_drum=is_drum_flag if is_drum_flag else None,
            length_mm=length_mm_val,
            supplier=supplier,
            document_no=document_no,
            note=note,
            idempotency_key=clean_idem or None,
        )
        updated = svc.get_stock_item(res["van_code"], res["sku"])
        mv = res["movement"]
        actor_parts = [f"PRIJEM:{person_no}"]
        if mv.get("supplier"):
            actor_parts.append(f"dodavatel={mv['supplier']}")
        if mv.get("document_no"):
            actor_parts.append(f"doklad={mv['document_no']}")
        if mv.get("note"):
            actor_parts.append(f"poznamka={mv['note']}")
        if clean_idem:
            actor_parts.append(f"idem={clean_idem}")
        actor_audit = " | ".join(actor_parts)[:500]

        backend.apply_van_receipt(
            van_code=updated.van_code,
            sku=updated.sku,
            name=updated.name,
            unit=updated.unit,
            gtin=updated.gtin,
            lot=updated.lot or "",
            unit_cost_czk=Decimal(str(mv["unit_cost_czk"])),
            is_cable_drum=updated.is_cable_drum,
            new_qty=Decimal(str(updated.quantity)),
            new_remaining_mm=int(updated.remaining_mm or 0),
            received_qty=Decimal(str(res["received_qty"])),
            length_mm=int(res["received_mm"] or 0),
            batch_cost_czk=Decimal(str(res["batch_cost_czk"])),
            receipt_ref=str(res["receipt_ref"]),
            received_by=actor_audit,
        )
        action_txt = "Založena nová položka a přijato" if res["created_new_item"] else "Přijato na existující položku"
        msg = (
            f"{action_txt} {res['received_qty']} {updated.unit} položky {updated.sku} "
            f"na sklad {updated.van_code} (nový stav: {updated.quantity} {updated.unit}, pohyb {res['receipt_ref']})."
        )
        return _html_resp(200, _render_van_prijem_page(backend, profile, prefix, flash=msg))
    except (m14a.VanWmsProblem, ValueError) as exc:
        status = exc.status if isinstance(exc, m14a.VanWmsProblem) else 400
        return _html_resp(status, _render_van_prijem_page(backend, profile, prefix, flash=str(exc), flash_kind="err"))


def _handle_van_issue(
    raw_body: bytes, content_type: str, backend: Any, profile: Mapping[str, Any], prefix: str
) -> tuple[int, str, bytes]:
    form, _ = _parse_post_payload(raw_body, content_type)
    van_code = (form.get("van_code") or "VAN-01").strip().upper()
    spis_id = (form.get("spis_id") or "POL-2026-00101").strip().upper()
    sku = (form.get("sku") or "").strip().upper()
    qty_raw = (form.get("qty") or "0").strip()
    length_mm_raw = (form.get("length_mm") or "0").strip()

    try:
        m14a.validate_van_code(van_code)
        m14a.validate_case_id(spis_id)
        stock_rows = backend.list_van_stock(van_code)
        target_row = next((r for r in stock_rows if r["sku"] == sku), None)
        if target_row is None:
            raise m14a.VanWmsProblem(404, f"Položka {sku} nebyla ve vozidle {van_code} nalezena.", error_code="POLOZKA_NENALEZENA")

        is_drum = bool(target_row["is_cable_drum"])
        unit_cost = Decimal(str(target_row.get("unit_cost_czk") or "0.00"))
        if is_drum:
            length_mm = int(length_mm_raw or "0")
            if length_mm <= 0:
                length_mm = m14a.meters_to_mm(qty_raw)
            if length_mm <= 0:
                raise m14a.VanWmsProblem(400, "Délka výdeje z kabelového bubnu musí být > 0 mm.", error_code="NEPLATNA_DELKA")
            issued_qty = (Decimal(length_mm) / Decimal("1000")).quantize(Decimal("0.001"))
        else:
            length_mm = 0
            try:
                issued_qty = Decimal(str(qty_raw).replace(",", ".")).quantize(Decimal("0.001"))
            except (InvalidOperation, ValueError) as exc:
                raise m14a.VanWmsProblem(400, f"Neplatné množství: {qty_raw!r}", error_code="NEPLATNE_MNOZSTVI") from exc
            if issued_qty <= Decimal("0"):
                raise m14a.VanWmsProblem(400, "Množství výdeje musí být > 0.", error_code="NEPLATNE_MNOZSTVI")

        batch_cost = (issued_qty * unit_cost).quantize(Decimal("0.01"))
        person_no = int(profile.get("employee_id") or "3403") if str(profile.get("employee_id") or "").isdigit() else 3403
        applied = backend.apply_van_issue(
            van_code=van_code,
            sku=sku,
            spis_id=spis_id,
            issued_qty=issued_qty,
            length_mm=length_mm,
            batch_cost_czk=batch_cost,
            issued_by=str(person_no),
            is_cable_drum=is_drum,
        )
        final_cost = applied.get("batch_cost_czk", str(batch_cost)) if isinstance(applied, Mapping) else str(batch_cost)
        final_qty = applied.get("issued_qty", str(issued_qty)) if isinstance(applied, Mapping) else str(issued_qty)
        msg = f"Vydáno {final_qty} {target_row['unit']} položky {sku} na spis {spis_id} (náklad {final_cost} Kč)."
        return _html_resp(200, _render_van_wms_page(backend, profile, prefix, flash=msg))
    except (m14a.VanWmsProblem, ValueError) as exc:
        status = exc.status if isinstance(exc, m14a.VanWmsProblem) else 400
        return _html_resp(status, _render_van_wms_page(backend, profile, prefix, flash=str(exc), flash_kind="err"))


# =============================================================================
# M-14b: S4 Dílenský terminál + Půjčovna měřidel (/dilna, /dilna/zkouska, /dilna/pujcovna)
# =============================================================================

def _resolve_workshop_technician(
    profile: Mapping[str, Any] | None, backend: Any = None
) -> tuple[int, bool]:
    """Ověří přihlášeného technika a EXPLICITNÍ záznam odborné způsobilosti (nikdy neodvozuje z kanceláře)."""
    if not _is_authenticated_profile(profile):
        raise m14b.TerminalProblem(
            403,
            "Kusové ověření vyžaduje přihlášenou identitu technika.",
            error_code="CHYBI_IDENTITA_TECHNIKA",
        )
    emp_raw = str((profile or {}).get("employee_id") or "").strip()
    if not emp_raw.isdigit():
        raise m14b.TerminalProblem(
            422,
            "Přihlášený profil nemá platné osobní číslo technika (employee_id 1001–9999).",
            error_code="CHYBI_IDENTITA_TECHNIKA",
        )
    person_no = int(emp_raw)
    if not (1001 <= person_no <= 9999):
        raise m14b.TerminalProblem(
            422,
            f"Osobní číslo technika '{person_no}' je mimo rozsah 1001–9999.",
            error_code="NEPLATNA_OSOBA",
        )
    explicit_comp = (profile or {}).get("workshop_competent")
    if explicit_comp is False:
        raise m14b.TerminalProblem(
            422,
            f"Technik {person_no} nemá platnou odbornou způsobilost pro dílenské ověření.",
            error_code="NEZPUSTILY_TECHNIK",
        )
    if (profile or {}).get("is_partner"):
        raise m14b.TerminalProblem(
            403,
            "Externí partner nesmí provádět interní kusové ověření rozváděče S4.",
            error_code="NEZPUSTILY_TECHNIK",
        )

    # Explicitní oprávnění: profilový grant `workshop_competent=True`, `competence_grants` nebo DB `dilna_zpusobilost`.
    # Způsobilost se NIKDY neodvozuje z kanceláře (`offices` / `department`) ani z pouhé role jednatele!
    has_profile_grant = explicit_comp is True
    if not has_profile_grant:
        today_iso = date.today().isoformat()
        for grant in ((profile or {}).get("competence_grants") or []):
            if isinstance(grant, str) and grant.strip().lower() in {"dilna_s4", "elektro_overeni"}:
                has_profile_grant = True
                break
            if isinstance(grant, Mapping):
                scope = str(grant.get("scope") or "").strip().lower()
                valid_until = str(grant.get("valid_until") or "").strip()[:10]
                if scope in {"dilna_s4", "elektro_overeni"} and bool(grant.get("active", True)):
                    if not valid_until or valid_until >= today_iso:
                        has_profile_grant = True
                        break

    has_backend_grant = False
    if not has_profile_grant and backend is not None and hasattr(backend, "has_workshop_competence"):
        has_backend_grant = bool(backend.has_workshop_competence(person_no))

    if not (has_profile_grant or has_backend_grant):
        raise m14b.TerminalProblem(
            422,
            f"Technik {person_no} nemá explicitní záznam odborné způsobilosti pro dílnu S4 (kancelář nestačí).",
            error_code="NEZPUSTILY_TECHNIK",
        )

    is_exec = bool((profile or {}).get("is_executive"))
    return person_no, is_exec


def _render_dilna_page(
    backend: Any, profile: Mapping[str, Any], prefix: str, *, flash: str = "", flash_kind: str = "ok"
) -> str:
    p = prefix.rstrip("/")
    vers = backend.list_dilna_verifications()
    rents = backend.list_pujcovna_reservations()
    meridla_err = ""
    try:
        meridla = backend.list_meridla()
    except Exception as exc:
        meridla = []
        meridla_err = f"Registr měřidel je nedostupný: {exc}"

    ver_rows = "".join(
        f"<tr><td><code>{_esc(v['verification_id'])}</code></td>"
        f"<td><code>{_esc(v['spis_id'])}</code></td>"
        f"<td><code>{_esc(v['switchboard_sn'])}</code></td>"
        f"<td>{_esc(v['points_checked'])}/9</td>"
        f"<td><span class='badge {'badge-ok' if v['verdict'] in ('PASSED', 'VYHOVUJE') else 'badge-err'}'>{_esc(v['verdict'])}</span></td>"
        f"<td><span class='badge {'badge-ok' if v['declaration_status'] == 'SIGNED' else 'badge-warn'}'>{_esc(v['declaration_status'])}</span></td>"
        f"<td><code>{_esc(str(v['protocol_sha256'])[:16])}…</code></td></tr>"
        for v in vers
    )
    unit_states = backend.list_dilna_unit_states() if hasattr(backend, "list_dilna_unit_states") else []
    label_rows_list: list[str] = []
    for ust in unit_states:
        u_info = ust.get("unit") if isinstance(ust.get("unit"), Mapping) else {}
        uid_u = str(u_info.get("unit_id") or "")
        spis_u = str(u_info.get("case_id") or "")
        mfr_u = str(u_info.get("manufacturer_name") or "")
        sn_u = str(u_info.get("serial_number") or "")
        ver_u = str(ust.get("latest_verification_id") or "")
        jobs_u = u_info.get("label_jobs") if isinstance(u_info.get("label_jobs"), Mapping) else {}
        for ltype_k, j_obj in jobs_u.items():
            if not isinstance(j_obj, Mapping):
                continue
            lid_s = str(j_obj.get("label_id") or "—")
            lstat = str(j_obj.get("status") or "BLOCKED")
            lver = int(j_obj.get("version") or 1)
            lsha = str(j_obj.get("artwork_sha256") or "")
            vurl = str(j_obj.get("verify_url") or "")
            links_parts: list[str] = []
            if lid_s != "—" and j_obj.get("artwork_path"):
                svg_href = f"{p}/dilna/stitek/soubor?label_id={quote(lid_s)}"
                links_parts.append(f"<a class='btn btn-sec' href='{_esc(svg_href)}' target='_blank'>Stáhnout / vytisknout SVG</a>")
            if vurl:
                links_parts.append(f"<a class='btn btn-sec' href='{_esc(vurl)}' target='_blank'>Veřejné ověření</a>")
            if lstat == "READY_FOR_PRINT" and lid_s != "—" and lsha:
                links_parts.append(
                    f"<form method='post' action='{_esc(p)}/dilna/stitek' style='display:inline-flex;gap:4px;align-items:center;margin-top:4px'>"
                    f"<input type='hidden' name='action' value='confirm'>"
                    f"<input type='hidden' name='unit_id' value='{_esc(uid_u)}'>"
                    f"<input type='hidden' name='label_type' value='{_esc(ltype_k)}'>"
                    f"<input type='hidden' name='label_id' value='{_esc(lid_s)}'>"
                    f"<input type='hidden' name='label_version' value='{lver}'>"
                    f"<input type='hidden' name='print_file_sha256' value='{_esc(lsha)}'>"
                    f"<input name='printer_job_id' placeholder='ZEBRA-...' required style='width:110px'>"
                    f"<button class='btn btn-sec' type='submit'>Potvrdit tisk</button></form>"
                )
            elif lstat == "AWAITING_QC" and lid_s != "—" and lsha:
                links_parts.append(
                    f"<form method='post' action='{_esc(p)}/dilna/stitek' style='display:inline-flex;gap:4px;align-items:center;margin-top:4px;flex-wrap:wrap'>"
                    f"<input type='hidden' name='action' value='qc'>"
                    f"<input type='hidden' name='unit_id' value='{_esc(uid_u)}'>"
                    f"<input type='hidden' name='label_type' value='{_esc(ltype_k)}'>"
                    f"<input type='hidden' name='label_id' value='{_esc(lid_s)}'>"
                    f"<input type='hidden' name='label_version' value='{lver}'>"
                    f"<input type='hidden' name='print_file_sha256' value='{_esc(lsha)}'>"
                    f"<select name='vystupni_kontrola_ok' required>"
                    f"<option value='' selected disabled>-- Vyberte výsledek QC --</option>"
                    f"<option value='true'>VYHOVUJE (schválit výstupní kontrolu)</option>"
                    f"<option value='false'>NEVYHOVUJE (zamítnout — nutný důvod)</option>"
                    f"</select>"
                    f"<input name='poznamka' placeholder='Poznámka / důvod QC' style='width:125px'>"
                    f"<button class='btn btn-sec' type='submit'>Výstupní kontrola QC</button></form>"
                )
            elif lstat == "QC_FAILED" and lid_s != "—" and lsha:
                links_parts.append(
                    f"<form method='post' action='{_esc(p)}/dilna/stitek' style='display:inline-flex;gap:4px;align-items:center;margin-top:4px;flex-wrap:wrap'>"
                    f"<input type='hidden' name='action' value='qc'>"
                    f"<input type='hidden' name='unit_id' value='{_esc(uid_u)}'>"
                    f"<input type='hidden' name='label_type' value='{_esc(ltype_k)}'>"
                    f"<input type='hidden' name='label_id' value='{_esc(lid_s)}'>"
                    f"<input type='hidden' name='label_version' value='{lver}'>"
                    f"<input type='hidden' name='print_file_sha256' value='{_esc(lsha)}'>"
                    f"<select name='vystupni_kontrola_ok' required>"
                    f"<option value='' selected disabled>-- Vyberte výsledek QC --</option>"
                    f"<option value='true'>VYHOVUJE (schválit po nápravě)</option>"
                    f"<option value='false'>NEVYHOVUJE (zamítnout — nutný důvod)</option>"
                    f"</select>"
                    f"<input name='naprava_poznamka' placeholder='Doložená náprava (povinné)' required style='width:160px'>"
                    f"<input name='poznamka' placeholder='Poznámka QC' style='width:110px'>"
                    f"<button class='btn btn-sec' type='submit'>Uvolnit po nápravě QC</button></form>"
                )
                links_parts.append(
                    f"<form method='post' action='{_esc(p)}/dilna/stitek' style='display:inline-flex;gap:4px;align-items:center;margin-top:4px;flex-wrap:wrap'>"
                    f"<input type='hidden' name='action' value='reprint'>"
                    f"<input type='hidden' name='unit_id' value='{_esc(uid_u)}'>"
                    f"<input type='hidden' name='label_type' value='{_esc(ltype_k)}'>"
                    f"<input type='hidden' name='nahrazuje_stitek_id' value='{_esc(lid_s)}'>"
                    f"<input name='duvod' placeholder='Důvod dotisku' required style='width:115px'>"
                    f"<input name='autorizace' placeholder='Ref. autorizace' required style='width:110px'>"
                    f"<button class='btn btn-sec' type='submit'>Řízený dotisk (1001)</button></form>"
                )
            vlink = " ".join(links_parts) if links_parts else "—"
            badge_cls = "badge-ok" if lstat == "PRINTED" else ("badge-err" if lstat in {"REVOKED", "BLOCKED", "QC_FAILED"} else "badge-warn")
            label_rows_list.append(
                f"<tr><td><code>{_esc(sn_u)}</code><br><small><code>{_esc(uid_u)}</code></small></td>"
                f"<td>{_esc(mfr_u)}<br><small><code>{_esc(spis_u)}</code></small></td>"
                f"<td><code>{_esc(ltype_k)}</code> (V{lver})</td>"
                f"<td><code>{_esc(lid_s)}</code></td>"
                f"<td><span class='badge {badge_cls}'>{_esc(lstat)}</span></td>"
                f"<td><code>{_esc(ver_u)}</code></td>"
                f"<td>{vlink}</td></tr>"
            )
    label_rows = "".join(label_rows_list)
    rent_rows = "".join(
        f"<tr><td><code>{_esc(r['reservation_id'])}</code></td>"
        f"<td><code>{_esc(r['asset_code'])}</code></td>"
        f"<td>{_esc(r['tenant_name'])}</td>"
        f"<td>{_esc(r['date_from'])} → {_esc(r['date_to'])}</td>"
        f"<td><span class='badge'>{_esc(r['status'])}</span></td></tr>"
        for r in rents
    )
    meter_opts = "".join(
        f"<option value=\"{_esc(m['evidencni_cislo'])}\">{_esc(m['evidencni_cislo'])} — {_esc(m['nazev'])} (platnost do {_esc(m['kalibrace_platna_do'])})</option>"
        for m in meridla
    )
    if not meter_opts:
        meter_opts = '<option value="">— Registr měřidel nevrátil žádné platné měřidlo —</option>'

    point_fields_html = "".join(
        f"<div><label for=\"dilna-pt-{_esc(pt['code'])}\">{pt['no']}. {_esc(pt['title'])}</label>"
        f"<select id=\"dilna-pt-{_esc(pt['code'])}\" name=\"point_{_esc(pt['code'])}\" required>"
        f"<option value=\"\" selected>— vyberte výsledek —</option>"
        f"<option value=\"VYHOVUJE\">VYHOVUJE</option>"
        f"<option value=\"NEVYHOVUJE\">NEVYHOVUJE</option>"
        f"</select></div>"
        for pt in m14b.VERIFICATION_POINTS
    )

    today_s = date.today().isoformat()
    to_s = (date.today() + timedelta(days=3)).isoformat()
    reg_warn = f'<div class="alert alert-err">{_esc(meridla_err)}</div>' if meridla_err else ""
    tech_label = _esc(f"{profile.get('full_name') or ''} ({profile.get('employee_id') or 'nepřihlášen'})".strip())
    body = f"""
    {reg_warn}
    <div class="split">
      <div class="card">
        <h2>Kusové ověření rozváděče S4</h2>
        <p>Přihlášený ověřující technik: <code>{tech_label}</code>. Všech 9 bodů, reálné naměřené hodnoty a fotografie štítku jsou povinné.</p>
        <form method="post" action="{_esc(p)}/dilna/zkouska">
          <div class="fgrid">
            <div><label for="dilna-spis-id">Spis ID</label><input id="dilna-spis-id" name="spis_id" placeholder="POL-2026-00101" required></div>
            <div><label for="dilna-switchboard-sn">Sériové číslo rozváděče</label><input id="dilna-switchboard-sn" name="switchboard_sn" placeholder="RH-2026-021" required></div>
            <div><label for="dilna-manufacturer-name">Výrobce rozváděče</label><input id="dilna-manufacturer-name" name="manufacturer_name" placeholder="Polarita s.r.o. nebo externí výrobce"></div>
            <div><label for="dilna-switchboard-type">Typ rozváděče</label><input id="dilna-switchboard-type" name="switchboard_type" placeholder="ROZVADEC-NN"></div>
            <div><label for="dilna-instrument-code">Měřicí přístroj (kontrola M-08)</label><select id="dilna-instrument-code" name="instrument_code" required>{meter_opts}</select></div>
            <div><label for="dilna-pe-ohm">Odpor / spojitost PE (Ohm, limit ≤ 0,10 Ohm)</label><input id="dilna-pe-ohm" name="pe_resistance_ohm" type="text" placeholder="např. 0.04" required></div>
            <div><label for="dilna-iso-mohm">Izolační odpor (MOhm, limit ≥ 1,0 MOhm)</label><input id="dilna-iso-mohm" name="insulation_resistance_mohm" type="text" placeholder="např. 485.0" required></div>
            <div><label for="dilna-label-photo-ref">Fotografie výrobního štítku (cesta/klíč)</label><input id="dilna-label-photo-ref" name="label_photo_ref" type="text" placeholder="stitky/RH-2026-021-stitek.jpg" required></div>
            <div><label for="dilna-label-photo-b64">Obsah fotografie štítku (Base64)</label><input id="dilna-label-photo-b64" name="label_photo_b64" type="text" placeholder="Base64 obsah souboru fotografie"></div>
            <div><label for="dilna-label-photo-sha256">SHA-256 fotografie štítku (64 hex znaků)</label><input id="dilna-label-photo-sha256" name="label_photo_sha256" type="text" placeholder="ověřovací SHA-256"></div>
            <div style="grid-column:1 / -1"><label for="dilna-defect-note">Popis závady (povinné při NEVYHOVUJE)</label><input id="dilna-defect-note" name="defect_note" type="text" placeholder="Vyplňte při nevyhovujícím bodu"></div>
            {point_fields_html}
          </div>
          <button class="btn" type="submit">Uložit 9bodové ověření rozváděče</button>
        </form>
      </div>
      <div class="card">
        <h2>Půjčovna měřidel a nástrojů</h2>
        <form method="post" action="{_esc(p)}/dilna/pujcovna">
          <div class="fgrid">
            <div><label for="pujcovna-asset-code">Přístroj (kontrola M-08)</label><select id="pujcovna-asset-code" name="asset_code" required>{meter_opts}</select></div>
            <div><label for="pujcovna-tenant-name">Nájemce</label><input id="pujcovna-tenant-name" name="tenant_name" placeholder="Elektro Partner s.r.o." required></div>
            <div><label for="pujcovna-date-from">Od</label><input id="pujcovna-date-from" name="date_from" value="{_esc(today_s)}" required></div>
            <div><label for="pujcovna-date-to">Do</label><input id="pujcovna-date-to" name="date_to" value="{_esc(to_s)}" required></div>
          </div>
          <button class="btn" type="submit">Rezervovat a vydat přístroj</button>
        </form>
      </div>
    </div>
    <div class="card">
      <h2>Výrobní štítky rozváděčů (Š1–Š2: tisk, potvrzení, výstupní kontrola, odvolání, dotisk)</h2>
      <p>Obslužná cesta <code>POST /dilna/stitek</code> navázaná na trvalý registr <code>dilna_stitky</code> a veřejné ověření <code>/dilna/stitek/overit</code>.</p>
      <form method="post" action="{_esc(p)}/dilna/stitek">
        <div class="fgrid">
          <div><label for="stitek-action">Akce</label><select id="stitek-action" name="action" required>
            <option value="print">print — vygenerovat tiskový soubor SVG+QR</option>
            <option value="confirm">confirm — potvrdit tiskovou úlohu (→ AWAITING_QC)</option>
            <option value="qc">qc — výslovná výstupní kontrola kusu (→ PLATNY)</option>
            <option value="void">void — zneplatnit ověření a štítky (1001)</option>
            <option value="reprint">reprint — povolit řízený dotisk V2 (1001)</option>
            <option value="sign">sign — podepsat prohlášení o shodě (1001)</option>
          </select></div>
          <div><label for="stitek-sn">Sériové číslo rozváděče</label><input id="stitek-sn" name="switchboard_sn" placeholder="RH-2026-021" required></div>
          <div><label for="stitek-unit-id">ID kusu (unit_id, volitelné)</label><input id="stitek-unit-id" name="unit_id" placeholder="UNIT-POL-..."></div>
          <div><label for="stitek-spis-id">Spis ID (při shodném S/N)</label><input id="stitek-spis-id" name="spis_id" placeholder="POL-2026-00910"></div>
          <div><label for="stitek-mfr">Výrobce (při shodném S/N)</label><input id="stitek-mfr" name="manufacturer_name" placeholder="Polarita s.r.o."></div>
          <div><label for="stitek-type">Typ štítku</label><select id="stitek-type" name="label_type"><option value="CE_NAMEPLATE">CE_NAMEPLATE</option><option value="PHE_BASIS">PHE_BASIS</option></select></div>
          <div><label for="stitek-ver-id">ID ověření (volitelné / pro void)</label><input id="stitek-ver-id" name="verification_id" placeholder="VER-S4-..."></div>
          <div><label for="stitek-label-id">ID štítku (párování confirm / qc)</label><input id="stitek-label-id" name="label_id" placeholder="LBL-..."></div>
          <div><label for="stitek-label-ver">Verze štítku (párování confirm / qc)</label><input id="stitek-label-ver" name="label_version" placeholder="1"></div>
          <div><label for="stitek-sha">SHA-256 souboru SVG (párování confirm / qc)</label><input id="stitek-sha" name="print_file_sha256" placeholder="64 hex znaků"></div>
          <div><label for="stitek-printer-job">ID tiskové úlohy (pro confirm)</label><input id="stitek-printer-job" name="printer_job_id" placeholder="ZEBRA-101-..."></div>
          <div><label for="stitek-qc-ok">Výstupní kontrola kusu (pro qc)</label><select id="stitek-qc-ok" name="vystupni_kontrola_ok"><option value="">— nevyplněno —</option><option value="true">VYHOVUJE (true)</option><option value="false">NEVYHOVUJE (false)</option></select></div>
          <div><label for="stitek-kontrolor">Osobní č. kontrolora (pro qc)</label><input id="stitek-kontrolor" name="kontrolor_person_no" placeholder="např. 3403 nebo 1001"></div>
          <div><label for="stitek-poznamka">Poznámka QC (povinné při zamítnutí)</label><input id="stitek-poznamka" name="poznamka" placeholder="Popis vady nebo výsledku kontroly"></div>
          <div><label for="stitek-naprava">Doložená náprava (pro uvolnění po QC_FAILED)</label><input id="stitek-naprava" name="naprava_poznamka" placeholder="Popis nápravy před novým uvolněním"></div>
          <div><label for="stitek-nahrazuje">Nahrazovaný štítek ID (pro reprint)</label><input id="stitek-nahrazuje" name="nahrazuje_stitek_id" placeholder="LBL-..."></div>
          <div><label for="stitek-autorizace">Reference autorizace (pro reprint)</label><input id="stitek-autorizace" name="autorizace" placeholder="DEC-REPRINT-..."></div>
          <div style="grid-column:1 / -1"><label for="stitek-duvod">Důvod (povinné pro void / reprint)</label><input id="stitek-duvod" name="reason" placeholder="Písemný důvod zneplatnění nebo dotisku"></div>
        </div>
        <button class="btn" type="submit">Provést akci štítku</button>
      </form>
      <table style="margin-top:12px">
        <thead><tr><th>Výrobní č. / Kus</th><th>Výrobce / Spis</th><th>Typ / Verze</th><th>ID štítku</th><th>Stav</th><th>Poslední ověření</th><th>Soubor &amp; ověření</th></tr></thead>
        <tbody>{label_rows or '<tr><td colspan="7">Zatím žádné vystavené štítky</td></tr>'}</tbody>
      </table>
    </div>
    <div class="card">
      <h2>Protokoly kusového ověřování S4</h2>
      <table>
        <thead><tr><th>ID ověření</th><th>Spis</th><th>Výrobní č.</th><th>Body</th><th>Verdikt</th><th>Prohlášení</th><th>SHA-256</th></tr></thead>
        <tbody>{ver_rows or '<tr><td colspan="7">Žádné záznamy</td></tr>'}</tbody>
      </table>
    </div>
    <div class="card">
      <h2>Rezervace půjčovny měřidel</h2>
      <table>
        <thead><tr><th>Rezervace</th><th>Přístroj</th><th>Nájemce</th><th>Termín</th><th>Stav</th></tr></thead>
        <tbody>{rent_rows or '<tr><td colspan="5">Žádné rezervace</td></tr>'}</tbody>
      </table>
    </div>
    """
    return _render_page("M-14 Dílna S4 & Půjčovna", "Kusové ověřování rozváděčů a zápůjčky s kalibračním zámkem", body, prefix=prefix, profile=profile, flash=flash, flash_kind=flash_kind)


def _handle_dilna_zkouska(
    raw_body: bytes, content_type: str, backend: Any, profile: Mapping[str, Any], prefix: str
) -> tuple[int, str, bytes]:
    form, json_obj = _parse_post_payload(raw_body, content_type)
    spis_id = (form.get("spis_id") or "").strip().upper()
    switchboard_sn = (form.get("switchboard_sn") or "").strip().upper()
    inst_code = (form.get("instrument_code") or "").strip().upper()

    if not spis_id or not switchboard_sn or not inst_code:
        return _html_resp(
            422,
            _render_dilna_page(
                backend,
                profile,
                prefix,
                flash="CHYBI_POVINNA_POLE: Spis ID, výrobní číslo rozváděče i měřicí přístroj jsou povinné.",
                flash_kind="err",
            ),
        )

    try:
        verifier_person_no, is_exec = _resolve_workshop_technician(profile, backend)
    except m14b.TerminalProblem as exc:
        return _html_resp(exc.status, _render_dilna_page(backend, profile, prefix, flash=f"{exc.error_code}: {exc}", flash_kind="err"))

    try:
        inst = backend.get_meridlo(inst_code)
    except Exception as exc:
        return _html_resp(
            503,
            _render_dilna_page(backend, profile, prefix, flash=f"REGISTR_MERIDEL_NEDOSTUPNY: {exc}", flash_kind="err"),
        )
    if inst is None:
        return _html_resp(404, _render_dilna_page(backend, profile, prefix, flash=f"Přístroj {inst_code} nenalezen v registru měřidel.", flash_kind="err"))

    today = date.today()
    try:
        m14b.check_m08_calibration_lock(inst, start_date=today, end_date=today, today=today)

        # 1. Povinné reálné naměřené hodnoty (žádné předvyplněné 0.04 Ohm / 485.0 MOhm).
        pe_raw = (form.get("pe_resistance_ohm") or "").strip().replace(",", ".")
        iso_raw = (form.get("insulation_resistance_mohm") or "").strip().replace(",", ".")
        if not pe_raw or not iso_raw:
            raise m14b.TerminalProblem(
                422,
                "Chybí skutečné naměřené hodnoty (pe_resistance_ohm a insulation_resistance_mohm jsou povinné).",
                error_code="CHYBI_HODNOTA_MERENI",
            )
        try:
            pe_val = Decimal(pe_raw)
            iso_val = Decimal(iso_raw)
        except (InvalidOperation, ValueError) as exc:
            raise m14b.TerminalProblem(
                422,
                "Naměřené hodnoty odporu PE a izolačního odporu musí být platná desetinná čísla.",
                error_code="NEPLATNA_HODNOTA_MERENI",
            ) from exc
        if not pe_val.is_finite() or not iso_val.is_finite() or pe_val < Decimal("0") or iso_val < Decimal("0"):
            raise m14b.TerminalProblem(
                422,
                "Naměřené hodnoty musí být konečná nezáporná čísla.",
                error_code="NEPLATNA_HODNOTA_MERENI",
            )

        # 2. Povinná OVĚŘENÁ fotografie štítku (skutečné nahrané bajty + SHA-256 nebo existující ověřený artefakt na disku).
        photo_ref = (form.get("label_photo_ref") or "").strip()
        photo_sha = (form.get("label_photo_sha256") or "").strip().lower()
        photo_b64 = (form.get("label_photo_b64") or "").strip()
        if not photo_ref or "demo" in photo_ref.lower():
            raise m14b.TerminalProblem(
                422,
                "Chybí skutečná fotografie výrobního štítku rozváděče (pole label_photo_ref; vzorové cesty jsou zakázány).",
                error_code="CHYBI_FOTO_STITKU",
            )
        if photo_sha and not _SHA256_HEX_RE.fullmatch(photo_sha):
            raise m14b.TerminalProblem(
                422,
                "Pole label_photo_sha256 musí být platný 64znakový hexadecimální SHA-256 otisk.",
                error_code="NEPLATNY_SHA256",
            )

        dilna_dir = _get_dilna_storage_dir()
        persisted_photo_path = ""
        photo_size_bytes = 0
        if photo_b64:
            try:
                photo_bytes = base64.b64decode(photo_b64, validate=True)
            except Exception as exc:
                raise m14b.TerminalProblem(
                    422,
                    "Pole label_photo_b64 neobsahuje platná binární data (Base64).",
                    error_code="CHYBI_FOTO_STITKU",
                ) from exc
            if len(photo_bytes) < 16:
                raise m14b.TerminalProblem(
                    422,
                    "Nahraná fotografie výrobního štítku je prázdná nebo příliš malá (< 16 B).",
                    error_code="CHYBI_FOTO_STITKU",
                )
            computed_photo_sha = hashlib.sha256(photo_bytes).hexdigest()
            if photo_sha and photo_sha != computed_photo_sha:
                raise m14b.TerminalProblem(
                    422,
                    "SHA-256 fotografie výrobního štítku nesouhlasí s nahraným obsahem.",
                    error_code="NEPLATNY_SHA256",
                )
            photo_sha = computed_photo_sha
            photo_size_bytes = len(photo_bytes)
        else:
            # Bez nahraných bajtů musí label_photo_ref ukazovat na skutečný existující soubor v úložišti dílny
            # a musí být doložen platný SHA-256 otisk (pouhý textový řetězec se vždy odmítá!).
            if not photo_sha:
                raise m14b.TerminalProblem(
                    422,
                    "Pouhý textový odkaz na fotografii nestačí: přiložte skutečný soubor (label_photo_b64) nebo ověřený artefakt s SHA-256.",
                    error_code="CHYBI_FOTO_STITKU",
                )
            rel_clean = photo_ref.lstrip("/")
            dilna_root = dilna_dir.resolve()
            cand_file = (dilna_root / rel_clean).resolve()
            try:
                cand_file.relative_to(dilna_root)
            except ValueError as exc:
                raise m14b.TerminalProblem(
                    422,
                    "Cesta k fotografii výrobního štítku leží mimo povolené úložiště dílny.",
                    error_code="CHYBI_FOTO_STITKU",
                ) from exc
            if not cand_file.is_file():
                raise m14b.TerminalProblem(
                    422,
                    f"Ověřená fotografie výrobního štítku '{photo_ref}' nebyla v úložišti nalezena (neověřený textový odkaz je odmítnut).",
                    error_code="CHYBI_FOTO_STITKU",
                )
            photo_bytes = cand_file.read_bytes()
            if len(photo_bytes) < 16:
                raise m14b.TerminalProblem(
                    422,
                    "Uložený soubor fotografie výrobního štítku je příliš malý (< 16 B).",
                    error_code="CHYBI_FOTO_STITKU",
                )
            actual_disk_sha = hashlib.sha256(photo_bytes).hexdigest()
            if actual_disk_sha != photo_sha:
                raise m14b.TerminalProblem(
                    422,
                    "SHA-256 souboru fotografie na disku nesouhlasí se zadaným label_photo_sha256.",
                    error_code="NEPLATNY_SHA256",
                )
            persisted_photo_path = str(cand_file)
            photo_size_bytes = len(photo_bytes)

        # 3. Povinné výsledky všech 9 bodů kusového ověření (žádné automatické VYHOVUJE).
        raw_points_map: Mapping[str, Any] = (
            json_obj.get("points") if isinstance(json_obj, dict) and isinstance(json_obj.get("points"), Mapping) else {}
        )
        submitted_verdicts: dict[str, str] = {}
        missing_pts: list[str] = []
        for pt in m14b.VERIFICATION_POINTS:
            code = pt["code"]
            raw_v = str(form.get(f"point_{code}") or raw_points_map.get(code) or "").strip().upper()
            if not raw_v:
                missing_pts.append(code)
            elif raw_v not in m14b.VALID_VERDICTS:
                raise m14b.TerminalProblem(
                    422,
                    f"Neplatný výrok '{raw_v}' pro bod '{code}'.",
                    error_code="NEPLATNY_VYROK",
                )
            else:
                submitted_verdicts[code] = raw_v
        if missing_pts:
            raise m14b.TerminalProblem(
                422,
                f"Checklist není úplný — chybí vyhodnocení bodů: {', '.join(missing_pts)}.",
                error_code="NEUPLNY_CHECKLIST",
            )

        defect_note = (form.get("defect_note") or "").strip()
        pe_exceeded = pe_val > _PE_RESISTANCE_MAX_OHM
        iso_below_min = iso_val < _INSULATION_RESISTANCE_MIN_MOHM

        # Alokace trvalého unikátního ID protokolu (PostgreSQL SEQUENCE / atomický čítač — žádná kolize VER-00001).
        if hasattr(backend, "allocate_dilna_verification_id"):
            allocated_ver_id = str(backend.allocate_dilna_verification_id())
        else:
            allocated_ver_id = f"VER-S4-{date.today().strftime('%Y%m%d')}-{secrets.token_hex(4).upper()}"

        if photo_b64:
            dilna_dir.mkdir(parents=True, exist_ok=True)
            dilna_root = dilna_dir.resolve()
            raw_ext = Path(photo_ref).suffix.lower()
            safe_ext = raw_ext if raw_ext in {".jpg", ".jpeg", ".png", ".webp", ".gif"} else ".bin"
            safe_sn = re.sub(r"[^A-Za-z0-9._-]", "_", switchboard_sn)[:40]
            saved_photo_file = (dilna_root / f"{allocated_ver_id}-{safe_sn}{safe_ext}").resolve()
            saved_photo_file.relative_to(dilna_root)
            tmp_photo = saved_photo_file.with_suffix(saved_photo_file.suffix + f".tmp.{secrets.token_hex(4)}")
            tmp_photo.write_bytes(photo_bytes)
            tmp_photo.replace(saved_photo_file)
            if hashlib.sha256(saved_photo_file.read_bytes()).hexdigest() != photo_sha:
                raise m14b.TerminalProblem(
                    500,
                    "Ověření SHA-256 uložené fotografie výrobního štítku selhalo.",
                    error_code="CHYBA_ULOZENI_FOTOGRAFIE",
                )
            persisted_photo_path = str(saved_photo_file)

        label_store = (
            backend.get_label_store()
            if hasattr(backend, "get_label_store")
            else (
                m14b.LabelRegistryPgStore(
                    vm=backend.vm,
                    database=backend.database,
                    timeout=float(backend.timeout),
                )
                if isinstance(backend, PgLhutnikBackend)
                else m14b.InMemoryLabelRegistryStore()
            )
        )
        spool_dir = _get_dilna_storage_dir() / "labels"
        mfr_name = str(form.get("manufacturer_name") or "Polarita s.r.o.").strip() or "Polarita s.r.o."
        type_desig = (
            str(form.get("switchboard_type") or form.get("type_designation") or "ROZVADEC-NN").strip()
            or "ROZVADEC-NN"
        )
        unit_id = _make_dilna_unit_id(spis_id, mfr_name, switchboard_sn)
        legacy_uid = f"UNIT-{switchboard_sn}"

        def _execute_zkouska_once() -> tuple[str, str, bool, str, str]:
            prev_unit_state = backend.get_dilna_unit_state(unit_id) if hasattr(backend, "get_dilna_unit_state") else None
            expected_state_ver: int | None = None
            staged_store = _StagedLabelStore(label_store)
            prior_signed_ver_ids: set[str] = set()

            if isinstance(prev_unit_state, dict) and isinstance(prev_unit_state.get("unit"), dict):
                prev_u = prev_unit_state["unit"]
                if str(prev_u.get("case_id") or "") != spis_id or str(prev_u.get("manufacturer_name") or "") != mfr_name:
                    raise m14b.TerminalProblem(
                        409,
                        "Rozváděč s tímto unit_id již patří jinému spisu nebo výrobci a nelze jej přepsat.",
                        error_code="KUS_NELZE_PREPISOVAT",
                    )
                expected_state_ver = int(prev_unit_state.get("state_version") or 1)
                for d_old in (prev_unit_state.get("declarations") or {}).values():
                    if isinstance(d_old, Mapping) and d_old.get("status") == "SIGNED" and d_old.get("verification_id"):
                        prior_signed_ver_ids.add(str(d_old["verification_id"]))
                workshop = _hydrate_workshop_from_state(
                    prev_unit_state,
                    label_store=staged_store,
                    spool_dir=spool_dir,
                    is_sample=bool(prev_unit_state.get("is_sample", False)),
                )
                workshop.units[unit_id].type_designation = type_desig
                workshop.units[unit_id].datum_vyroby = today.isoformat()
            else:
                workshop = m14b.WorkshopTerminalService(label_store=staged_store, label_spool_dir=spool_dir)
                workshop.register_unit(
                    m14b.SwitchboardUnit(
                        unit_id=unit_id,
                        case_id=spis_id,
                        serial_number=switchboard_sn,
                        type_designation=type_desig,
                        bom_ref="BOM-2026-021",
                        design_verification_ref="DES-OK",
                        passport_ref=f"PAS-{allocated_ver_id}",
                        manufacturer_name=mfr_name,
                        datum_vyroby=today.isoformat(),
                        required_serialized_bom=[],
                    )
                )
            workshop.set_person_competence(verifier_person_no, True)
            workshop.register_instrument(inst)
            ver = workshop.open_verification(
                unit_id=unit_id,
                verifier_person_no=verifier_person_no,
                verification_id=allocated_ver_id,
            )
            ver_id = ver["verification_id"]
            for pt in m14b.VERIFICATION_POINTS:
                code = pt["code"]
                verdict_val = submitted_verdicts[code]
                pt_defect = defect_note
                if code == "SHOCK_PROTECTION_PE":
                    if pe_exceeded:
                        verdict_val = "NEVYHOVUJE"
                        pt_defect = pt_defect or f"Naměřený odpor PE {pe_val} Ohm překračuje limit {_PE_RESISTANCE_MAX_OHM} Ohm."
                    workshop.record_verification_point(
                        verification_id=ver_id,
                        point_code=code,
                        method="MEASUREMENT",
                        verdict=verdict_val,
                        performed_by_person_no=verifier_person_no,
                        instrument_code=inst_code,
                        measured_value=str(pe_val),
                        measured_unit="Ohm",
                        defect_note=pt_defect if verdict_val == "NEVYHOVUJE" else None,
                        test_date=today,
                    )
                elif code == "DIELECTRIC_PROPERTIES":
                    if iso_below_min:
                        verdict_val = "NEVYHOVUJE"
                        pt_defect = pt_defect or f"Naměřený izolační odpor {iso_val} MOhm je pod limitem {_INSULATION_RESISTANCE_MIN_MOHM} MOhm."
                    workshop.record_verification_point(
                        verification_id=ver_id,
                        point_code=code,
                        method="ELECTRICAL_TEST",
                        verdict=verdict_val,
                        performed_by_person_no=verifier_person_no,
                        instrument_code=inst_code,
                        measured_value=str(iso_val),
                        measured_unit="MOhm",
                        defect_note=pt_defect if verdict_val == "NEVYHOVUJE" else None,
                        test_date=today,
                    )
                elif code == "WIRING_FUNCTION":
                    workshop.record_verification_point(
                        verification_id=ver_id,
                        point_code=code,
                        method="FUNCTION_TEST",
                        verdict=verdict_val,
                        performed_by_person_no=verifier_person_no,
                        defect_note=(pt_defect or f"Závada v bodu {code}") if verdict_val == "NEVYHOVUJE" else None,
                        test_date=today,
                    )
                else:
                    workshop.record_verification_point(
                        verification_id=ver_id,
                        point_code=code,
                        method="VISUAL",
                        verdict=verdict_val,
                        performed_by_person_no=verifier_person_no,
                        defect_note=(pt_defect or f"Závada v bodu {code}") if verdict_val == "NEVYHOVUJE" else None,
                        test_date=today,
                    )

            closed = workshop.close_verification(verification_id=ver_id, label_photo_keys=[photo_ref], test_date=today)
            overall_verdict = str(closed.get("overall_verdict") or "NEVYHOVUJE")
            closed_pass = closed.get("status") == "CLOSED_PASS" and overall_verdict == "VYHOVUJE"
            decl_id = str((closed.get("declaration") or {}).get("declaration_id") or "")

            signed_by_actor: int | None = None
            if not closed_pass or not decl_id:
                decl_status = "BLOCKED"
            elif is_exec:
                signed = workshop.sign_declaration_and_unlock_labels(
                    declaration_id=decl_id,
                    signer_person_no=verifier_person_no,
                    authorized_signer=True,
                )
                decl_obj = signed.get("declaration") if isinstance(signed, Mapping) else {}
                decl_status = str((decl_obj or {}).get("status") or "DRAFT")
                if decl_status == "SIGNED":
                    signed_by_actor = int((decl_obj or {}).get("signed_by_person_no") or verifier_person_no)
                else:
                    decl_status = "DRAFT"
            else:
                decl_status = "DRAFT"

            extra_unit_updates: list[tuple[str, Mapping[str, Any], int | None]] = []
            # Migrační ochrana: při NEVYHOVUJE atomicky zneplatníme i případný starý legacy záznam UNIT-<SN> téže firmy/spisu!
            if not closed_pass and legacy_uid != unit_id and hasattr(backend, "get_dilna_unit_state"):
                leg_state = backend.get_dilna_unit_state(legacy_uid)
                if isinstance(leg_state, dict) and isinstance(leg_state.get("unit"), dict):
                    leg_u = leg_state["unit"]
                    leg_sn = str(leg_u.get("serial_number") or "").strip().upper()
                    leg_mfr = str(leg_u.get("manufacturer_name") or "").strip().casefold()
                    leg_spis = str(leg_u.get("case_id") or "").strip().upper()
                    if leg_sn == switchboard_sn and leg_mfr == mfr_name.casefold() and (not leg_spis or leg_spis == spis_id):
                        leg_exp_ver = int(leg_state.get("state_version") or 1)
                        leg_ws = _hydrate_workshop_from_state(
                            leg_state,
                            label_store=staged_store,
                            spool_dir=spool_dir,
                            is_sample=bool(leg_state.get("is_sample", False)),
                        )
                        now_rev = datetime.now(timezone.utc).isoformat()
                        leg_unit_obj = leg_ws.units[legacy_uid]
                        rev_jobs: list[dict[str, Any]] = []
                        for lt_k, ljob in leg_unit_obj.label_jobs.items():
                            st_prev = ljob.get("status")
                            if st_prev == "READY":
                                ljob["status"] = "BLOCKED"
                            elif st_prev in {"READY_FOR_PRINT", "AWAITING_QC", "QC_FAILED", "PRINTED"}:
                                ljob["status"] = "REVOKED"
                                ljob["stav_cz"] = "ZNEPLATNENO"
                                ljob["revoked_at"] = now_rev
                                ljob["revoked_by_person_no"] = verifier_person_no
                                ljob["revoke_reason"] = "Nové kusové ověření rozváděče nevyhovělo (CLOSED_FAIL)."
                                ljob["recall"] = {
                                    "required": True,
                                    "status": "PENDING_REMOVAL",
                                    "old_label_id": ljob.get("label_id", ""),
                                    "old_artwork_sha256": ljob.get("artwork_sha256", ""),
                                    "reason": "Nové kusové ověření rozváděče nevyhovělo (CLOSED_FAIL).",
                                    "removed_at": None,
                                    "removed_by_person_no": None,
                                    "disposal_note": "",
                                    "photo_ref": "",
                                    "replaced_by_label_id": None,
                                }
                                leg_unit_obj.label_history.append(deepcopy(ljob))
                                leg_ws.revoked_labels.append(deepcopy(ljob))
                                rev_jobs.append(ljob)
                        if rev_jobs:
                            leg_ws._sync_labels_to_store_atomic(leg_unit_obj, rev_jobs)
                        for ld in leg_ws.declarations.values():
                            if ld.get("status") == "SIGNED" and ld.get("verification_id"):
                                prior_signed_ver_ids.add(str(ld["verification_id"]))
                            if ld.get("status") != "REVOKED":
                                ld["status"] = "REVOKED"
                        if leg_unit_obj.passport_ref:
                            leg_unit_obj.revoked_passport_ref = leg_unit_obj.passport_ref
                        leg_unit_obj.status = "VERIFIED_FAIL"
                        extra_unit_updates.append((
                            legacy_uid,
                            _serialize_workshop_unit_state(
                                leg_ws,
                                legacy_uid,
                                latest_verification_id=str(leg_state.get("latest_verification_id") or ""),
                                latest_declaration_id=str(leg_state.get("latest_declaration_id") or ""),
                            ),
                            leg_exp_ver,
                        ))

            ver_row = {
                "verification_id": ver_id,
                "spis_id": spis_id,
                "switchboard_sn": switchboard_sn,
                "points_checked": len(m14b.VERIFICATION_POINTS),
                "verdict": overall_verdict,
                "protocol_sha256": str(closed.get("protocol_sha256") or ""),
                "declaration_status": decl_status,
                "verifier_id": str(verifier_person_no),
                "instrument_code": inst_code,
                "payload_json": {
                    "unit_id": unit_id,
                    "manufacturer_name": mfr_name,
                    "switchboard_type": type_desig,
                    "type_designation": type_desig,
                    "declaration_id": decl_id,
                    "pe_resistance_ohm": str(pe_val),
                    "insulation_resistance_mohm": str(iso_val),
                    "label_photo_ref": photo_ref,
                    "label_photo_sha256": photo_sha,
                    "label_photo_path": persisted_photo_path,
                    "label_photo_size_bytes": photo_size_bytes,
                    "points": submitted_verdicts,
                    "verifier_person_no": verifier_person_no,
                    "signed_by_person_no": signed_by_actor,
                },
            }
            updated_unit_state = _serialize_workshop_unit_state(
                workshop,
                unit_id,
                latest_verification_id=ver_id,
                latest_declaration_id=decl_id or (str(prev_unit_state.get("latest_declaration_id") or "") if isinstance(prev_unit_state, dict) else ""),
            )
            prior_revoked_updates: list[tuple[str, str]] = []
            if not closed_pass and prior_signed_ver_ids:
                prior_revoked_updates = [(pvid, "REVOKED") for pvid in sorted(prior_signed_ver_ids)]

            if hasattr(backend, "commit_dilna_zkouska_tx"):
                backend.commit_dilna_zkouska_tx(
                    verification_row=ver_row,
                    unit_id=unit_id,
                    unit_state=updated_unit_state,
                    expected_state_version=expected_state_ver,
                    revoked_label_records=staged_store.staged_records,
                    verification_decl_updates=prior_revoked_updates,
                    extra_unit_state_updates=extra_unit_updates,
                )
            else:
                backend.save_dilna_verification(ver_row)
                if hasattr(backend, "save_dilna_unit_state"):
                    backend.save_dilna_unit_state(unit_id, updated_unit_state)
            return ver_id, overall_verdict, closed_pass, decl_status, unit_id

        # Bezpečnostní retry výhradně pro NEVYHOVUJE: souběžný konflikt nikdy nesmí ztratit hlášenou závadu,
        # zatímco starší souběžné VYHOVUJE dostane 409 a nikdy nepřepíše novější BLOCKED!
        will_fail = pe_exceeded or iso_below_min or any(v == "NEVYHOVUJE" for v in submitted_verdicts.values())
        max_attempts = 3 if will_fail else 1
        last_res: tuple[str, str, bool, str, str] | None = None
        for attempt in range(max_attempts):
            try:
                last_res = _execute_zkouska_once()
                break
            except m14b.TerminalProblem as exc:
                if will_fail and exc.status == 409 and exc.error_code in {"KONFLIKT_SOUBEZNEHO_TISKU", "KONFLIKT_SOUBEZNEHO_ZAPISU"} and attempt + 1 < max_attempts:
                    continue
                raise
        assert last_res is not None
        ver_id, overall_verdict, closed_pass, decl_status, unit_id = last_res
        if not closed_pass:
            return _html_resp(
                422,
                _render_dilna_page(
                    backend,
                    profile,
                    prefix,
                    flash=f"OVERENI_NEVYHOVUJE: Ověření {ver_id} rozváděče {switchboard_sn} ({unit_id}) neprošlo — podpis prohlášení je zablokován (BLOCKED) a případné štítky kusu byly zneplatněny.",
                    flash_kind="err",
                ),
            )
        return _html_resp(
            200,
            _render_dilna_page(
                backend,
                profile,
                prefix,
                flash=f"Ověření {ver_id} rozváděče {switchboard_sn} ({unit_id}) uloženo ({overall_verdict}, prohlášení {decl_status}).",
            ),
        )
    except m14b.TerminalProblem as exc:
        code_txt = f"{exc.error_code}: {exc}"
        return _html_resp(exc.status, _render_dilna_page(backend, profile, prefix, flash=code_txt, flash_kind="err"))


class _StagedLabelStore:
    """Proxy nad label_store: čtení deleguje živě, zápisy shromažďuje pro jednu atomickou SQL transakci."""

    def __init__(self, real_store: Any) -> None:
        self.real_store = real_store
        self.staged_records: list[dict[str, Any]] = []

    def get_label(self, label_id: str, version: int | None = None) -> dict[str, Any] | None:
        return self.real_store.get_label(label_id, version=version)

    def list_labels(self, **kwargs: Any) -> list[dict[str, Any]]:
        return self.real_store.list_labels(**kwargs)

    def upsert_labels_atomic(self, records: Sequence[dict[str, Any]]) -> None:
        for rec in records:
            self.staged_records.append(deepcopy(dict(rec)))

    def upsert_label(self, record: dict[str, Any]) -> None:
        self.staged_records.append(deepcopy(dict(record)))


def _make_dilna_unit_id(spis_id: str, manufacturer_name: str, switchboard_sn: str) -> str:
    """Jednoznačné ID kusu podle trojice (spis, výrobce, S/N) — různé firmy se stejným S/N nikdy nekolidují."""
    clean_spis = str(spis_id or "").strip().upper()
    clean_mfr = str(manufacturer_name or "Polarita s.r.o.").strip() or "Polarita s.r.o."
    clean_sn = str(switchboard_sn or "").strip().upper()
    mfr_tag = hashlib.sha256(clean_mfr.casefold().encode("utf-8")).hexdigest()[:8].upper()
    return f"UNIT-{clean_spis}-{mfr_tag}-{clean_sn}"


def _resolve_dilna_unit_state(
    backend: Any,
    *,
    unit_id_raw: str,
    ver_id_param: str,
    spis_id_param: str,
    manufacturer_param: str,
    switchboard_sn: str,
) -> tuple[str, dict[str, Any] | None]:
    """Jednoznačně vyhledá kus; při shodném S/N napříč firmami/spisy bez upřesnění vrátí 409."""
    if unit_id_raw:
        return unit_id_raw, (backend.get_dilna_unit_state(unit_id_raw) if hasattr(backend, "get_dilna_unit_state") else None)

    if ver_id_param:
        vrow = backend.get_dilna_verification(ver_id_param) if hasattr(backend, "get_dilna_verification") else None
        if vrow is None:
            for cand_v in backend.list_dilna_verifications():
                if str(cand_v.get("verification_id") or "").upper() == ver_id_param:
                    vrow = cand_v
                    break
        if vrow is not None:
            pj = vrow.get("payload_json") if isinstance(vrow.get("payload_json"), Mapping) else {}
            uid_from_ver = str(pj.get("unit_id") or "").strip().upper()
            if not uid_from_ver:
                uid_from_ver = _make_dilna_unit_id(
                    str(vrow.get("spis_id") or ""),
                    str(pj.get("manufacturer_name") or "Polarita s.r.o."),
                    str(vrow.get("switchboard_sn") or ""),
                )
            st = backend.get_dilna_unit_state(uid_from_ver) if hasattr(backend, "get_dilna_unit_state") else None
            if st is not None:
                return uid_from_ver, st

    if spis_id_param and manufacturer_param and switchboard_sn:
        direct_uid = _make_dilna_unit_id(spis_id_param, manufacturer_param, switchboard_sn)
        st = backend.get_dilna_unit_state(direct_uid) if hasattr(backend, "get_dilna_unit_state") else None
        if st is not None:
            return direct_uid, st

    if switchboard_sn:
        if hasattr(backend, "find_dilna_unit_states_by_sn"):
            all_sn_states = backend.find_dilna_unit_states_by_sn(switchboard_sn)
        elif hasattr(backend, "list_dilna_unit_states"):
            all_sn_states = backend.list_dilna_unit_states()
        else:
            all_sn_states = []
        matches: list[tuple[str, dict[str, Any]]] = []
        for ust in all_sn_states:
            u = ust.get("unit") if isinstance(ust.get("unit"), Mapping) else {}
            if str(u.get("serial_number") or "").strip().upper() != switchboard_sn:
                continue
            if spis_id_param and str(u.get("case_id") or "").strip().upper() != spis_id_param:
                continue
            if manufacturer_param and str(u.get("manufacturer_name") or "").strip().casefold() != manufacturer_param.casefold():
                continue
            uid_m = str(u.get("unit_id") or "").strip()
            if uid_m:
                matches.append((uid_m, ust))
        # Pokud pro stejnou trojici (spis, výrobce, S/N) existuje nový kanonický i migrovaný legacy řádek, upřednostníme kanonický
        if len(matches) > 1:
            identities = {
                (
                    str((m[1].get("unit") or {}).get("case_id") or "").strip().upper(),
                    str((m[1].get("unit") or {}).get("manufacturer_name") or "").strip().casefold(),
                )
                for m in matches
            }
            if len(identities) == 1:
                legacy_key = f"UNIT-{switchboard_sn}"
                canonical = [m for m in matches if m[0] != legacy_key]
                if len(canonical) == 1:
                    return canonical[0]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise m14b.TerminalProblem(
                409,
                f"Sériové číslo '{switchboard_sn}' existuje u více rozváděčů (různý spis nebo výrobce) — zadejte unit_id, spis_id nebo manufacturer_name.",
                error_code="NEJEDNOZNACNY_ROZVADEC",
                details={"matching_unit_ids": [m[0] for m in matches]},
            )
    if switchboard_sn and spis_id_param:
        return _make_dilna_unit_id(spis_id_param, manufacturer_param or "Polarita s.r.o.", switchboard_sn), None
    return (f"UNIT-{switchboard_sn}" if switchboard_sn else ""), None


def _handle_dilna_stitek_soubor(
    query: Mapping[str, list[str]], backend: Any, profile: Mapping[str, Any]
) -> tuple[int, str, bytes]:
    """Autentizované stažení vygenerovaného SVG souboru štítku pro oprávněnou dílenskou obsluhu."""
    try:
        _resolve_workshop_technician(profile, backend)
    except m14b.TerminalProblem as exc:
        return _json_resp(exc.status, exc.to_dict())

    wanted_id = (query.get("label_id") or query.get("id") or [""])[0].strip()
    if not wanted_id:
        return _json_resp(400, {"error_code": "CHYBI_ID_STITKU", "error": "Zadejte parametr label_id."})

    matched_job: dict[str, Any] | None = None
    target_states: list[dict[str, Any]] = []
    if hasattr(backend, "find_dilna_unit_state_by_label_id"):
        found_ust = backend.find_dilna_unit_state_by_label_id(wanted_id)
        if found_ust is not None:
            target_states = [found_ust]
    elif hasattr(backend, "list_dilna_unit_states"):
        target_states = backend.list_dilna_unit_states()

    for ust in target_states:
        u = ust.get("unit") if isinstance(ust.get("unit"), Mapping) else {}
        candidates = list((u.get("label_jobs") or {}).values()) + list(reversed(u.get("label_history") or []))
        for cand in candidates:
            if isinstance(cand, Mapping) and str(cand.get("label_id") or "") == wanted_id:
                matched_job = dict(cand)
                break
        if matched_job is not None:
            break

    if matched_job is None:
        return _json_resp(404, {"error_code": "STITEK_NENALEZEN", "error": f"Štítek '{wanted_id}' nebyl nalezen."})

    art_raw = str(matched_job.get("artwork_path") or matched_job.get("print_file_path") or "").strip()
    if not art_raw:
        return _json_resp(404, {"error_code": "TISKOVY_SOUBOR_CHYBI", "error": "Štítek nemá evidovaný tiskový soubor."})
    spool_root = (_get_dilna_storage_dir() / "labels").resolve()
    art_file = Path(art_raw).resolve()
    try:
        art_file.relative_to(spool_root)
    except ValueError:
        return _json_resp(403, {"error_code": "NEPLATNA_CESTA_SOUBORU", "error": "Tiskový soubor leží mimo úložiště dílny."})
    if not art_file.is_file():
        return _json_resp(404, {"error_code": "TISKOVY_SOUBOR_CHYBI", "error": "Tiskový soubor na disku neexistuje."})
    svg_bytes = art_file.read_bytes()
    expected_sha = str(matched_job.get("artwork_sha256") or "").strip().lower()
    if expected_sha and hashlib.sha256(svg_bytes).hexdigest() != expected_sha:
        return _json_resp(409, {"error_code": "TISKOVY_SOUBOR_ZMENEN", "error": "SHA-256 souboru SVG na disku nesouhlasí."})
    return (200, "image/svg+xml; charset=utf-8", svg_bytes)


def _strip_svg_from_job(job: Mapping[str, Any]) -> dict[str, Any]:
    cleaned = deepcopy(dict(job))
    cleaned.pop("print_file_svg", None)
    return cleaned


def _serialize_workshop_unit_state(
    workshop: m14b.WorkshopTerminalService,
    unit_id: str,
    *,
    latest_verification_id: str = "",
    latest_declaration_id: str = "",
) -> dict[str, Any]:
    unit = workshop.units[unit_id]
    clean_jobs = {k: _strip_svg_from_job(v) for k, v in unit.label_jobs.items()}
    clean_hist = [_strip_svg_from_job(h) for h in unit.label_history]
    clean_rev = [_strip_svg_from_job(r) for r in workshop.revoked_labels if r.get("label_id") in {h.get("label_id") for h in clean_hist} or r.get("unit_id") == unit_id]
    vers = {vid: deepcopy(v) for vid, v in workshop.verifications.items() if v.get("unit_id") == unit_id}
    decls = {did: deepcopy(d) for did, d in workshop.declarations.items() if d.get("unit_id") == unit_id}
    return {
        "unit": {
            "unit_id": unit.unit_id,
            "case_id": unit.case_id,
            "serial_number": unit.serial_number,
            "type_designation": unit.type_designation,
            "bom_ref": unit.bom_ref,
            "design_verification_ref": unit.design_verification_ref,
            "passport_ref": unit.passport_ref,
            "revoked_passport_ref": unit.revoked_passport_ref,
            "status": unit.status,
            "manufacturer_name": unit.manufacturer_name,
            "datum_vyroby": unit.datum_vyroby,
            "product_standard": unit.product_standard,
            "template_version": unit.template_version,
            "rated_voltage": unit.rated_voltage,
            "rated_current": unit.rated_current,
            "ip_rating": unit.ip_rating,
            "is_external_order": unit.is_external_order,
            "label_jobs": clean_jobs,
            "label_history": clean_hist,
        },
        "verifications": vers,
        "declarations": decls,
        "revoked_labels": clean_rev,
        "latest_verification_id": latest_verification_id or next(iter(reversed(list(vers.keys()))), ""),
        "latest_declaration_id": latest_declaration_id or next(iter(reversed(list(decls.keys()))), ""),
        "is_sample": bool(workshop.is_sample_mode),
    }


def _merge_and_save_dilna_unit_state(
    backend: Any,
    *,
    workshop: m14b.WorkshopTerminalService,
    unit_id: str,
    latest_verification_id: str,
    latest_declaration_id: str,
) -> None:
    fresh = _serialize_workshop_unit_state(
        workshop,
        unit_id,
        latest_verification_id=latest_verification_id,
        latest_declaration_id=latest_declaration_id,
    )
    prev = backend.get_dilna_unit_state(unit_id) if hasattr(backend, "get_dilna_unit_state") else None
    if not isinstance(prev, dict) or not isinstance(prev.get("unit"), dict):
        backend.save_dilna_unit_state(unit_id, fresh)
        return

    merged = deepcopy(prev)
    prev_unit = merged["unit"]
    fresh_unit = fresh["unit"]
    prev_jobs = prev_unit.get("label_jobs") if isinstance(prev_unit.get("label_jobs"), dict) else {}
    fresh_jobs = fresh_unit.get("label_jobs") if isinstance(fresh_unit.get("label_jobs"), dict) else {}
    # Zachováme dříve vydané / odvolané (REVOKED) štítky a historii; čerstvý pas a nová ověření přidáme.
    merged_jobs = deepcopy(prev_jobs)
    for ltype, fjob in fresh_jobs.items():
        if ltype not in merged_jobs or merged_jobs[ltype].get("status") == "BLOCKED":
            merged_jobs[ltype] = deepcopy(fjob)
    prev_unit["label_jobs"] = merged_jobs
    prev_unit["passport_ref"] = fresh_unit.get("passport_ref") or prev_unit.get("passport_ref")
    prev_unit["case_id"] = fresh_unit.get("case_id") or prev_unit.get("case_id")
    prev_unit["type_designation"] = fresh_unit.get("type_designation") or prev_unit.get("type_designation")
    prev_unit["manufacturer_name"] = fresh_unit.get("manufacturer_name") or prev_unit.get("manufacturer_name")
    prev_unit["datum_vyroby"] = fresh_unit.get("datum_vyroby") or prev_unit.get("datum_vyroby")
    prev_unit["status"] = fresh_unit.get("status") or prev_unit.get("status")
    merged.setdefault("verifications", {}).update(fresh.get("verifications") or {})
    merged.setdefault("declarations", {}).update(fresh.get("declarations") or {})
    merged["latest_verification_id"] = latest_verification_id
    if latest_declaration_id:
        merged["latest_declaration_id"] = latest_declaration_id
    backend.save_dilna_unit_state(unit_id, merged)


def _hydrate_workshop_from_state(
    unit_state: Mapping[str, Any],
    *,
    label_store: Any,
    spool_dir: Path,
    is_sample: bool = False,
) -> m14b.WorkshopTerminalService:
    ws = m14b.WorkshopTerminalService(
        label_store=label_store,
        label_spool_dir=spool_dir,
        is_sample_mode=is_sample,
    )
    u = unit_state["unit"]
    unit = m14b.SwitchboardUnit(
        unit_id=str(u["unit_id"]),
        case_id=str(u["case_id"]),
        serial_number=str(u["serial_number"]),
        type_designation=str(u.get("type_designation") or "ROZVADEC-NN"),
        bom_ref=str(u.get("bom_ref") or "BOM-2026-021"),
        design_verification_ref=str(u.get("design_verification_ref") or "DES-OK"),
        passport_ref=str(u.get("passport_ref") or ""),
        revoked_passport_ref=str(u.get("revoked_passport_ref") or ""),
        status=str(u.get("status") or "IN_VERIFICATION"),
        manufacturer_name=str(u.get("manufacturer_name") or "Polarita s.r.o."),
        datum_vyroby=str(u.get("datum_vyroby") or ""),
        product_standard=str(u.get("product_standard") or "vyrobkova-norma-rozvadece-nn"),
        template_version=str(u.get("template_version") or "S4-LBL-2026.1"),
        rated_voltage=str(u.get("rated_voltage") or "400/230 V AC, 50 Hz"),
        rated_current=str(u.get("rated_current") or "63 A"),
        ip_rating=str(u.get("ip_rating") or "IP40/20"),
        is_external_order=bool(u.get("is_external_order", False)),
        required_serialized_bom=[],
        label_jobs=deepcopy(u.get("label_jobs") or {}),
        label_history=deepcopy(u.get("label_history") or []),
    )
    ws.units[unit.unit_id] = unit
    ws.verifications = deepcopy(unit_state.get("verifications") or {})
    ws.declarations = deepcopy(unit_state.get("declarations") or {})
    ws.revoked_labels = deepcopy(unit_state.get("revoked_labels") or [])
    return ws


def _parse_bool_flag(raw: Any) -> bool | None:
    if isinstance(raw, bool):
        return raw
    txt = str(raw or "").strip().lower()
    if not txt:
        return None
    if txt in {"1", "true", "yes", "ano", "ok", "vyhovuje"}:
        return True
    if txt in {"0", "false", "no", "ne", "nevyhovuje"}:
        return False
    return None


def _handle_dilna_stitek(
    raw_body: bytes, content_type: str, backend: Any, profile: Mapping[str, Any], prefix: str
) -> tuple[int, str, bytes]:
    """Obslužná cesta portálu pro životní cyklus štítku: sign, print, confirm, qc, void, reprint."""
    form, json_obj = _parse_post_payload(raw_body, content_type)
    want_json = (
        str(form.get("format") or "").strip().lower() == "json"
        or (json_obj is not None and str(form.get("format") or "").strip().lower() != "html")
    )

    def _reply(status: int, *, flash: str, flash_kind: str = "ok", payload: Mapping[str, Any] | None = None) -> tuple[int, str, bytes]:
        if want_json:
            body = dict(payload or {})
            body.setdefault("ok", 200 <= status < 300)
            body.setdefault("message", flash)
            return _json_resp(status, body)
        return _html_resp(status, _render_dilna_page(backend, profile, prefix, flash=flash, flash_kind=flash_kind))

    try:
        actor_no, is_exec = _resolve_workshop_technician(profile, backend)
    except m14b.TerminalProblem as exc:
        return _reply(exc.status, flash=f"{exc.error_code}: {exc}", flash_kind="err", payload=exc.to_dict())

    action = str(form.get("action") or "").strip().lower()
    if action not in {"sign", "print", "confirm", "qc", "void", "reprint"}:
        return _reply(
            400,
            flash="NEPLATNA_AKCE: Povolené akce jsou sign, print, confirm, qc, void, reprint.",
            flash_kind="err",
            payload={"error_code": "NEPLATNA_AKCE"},
        )

    switchboard_sn = str(form.get("switchboard_sn") or form.get("serial_number") or "").strip().upper()
    unit_id_in = str(form.get("unit_id") or "").strip().upper()
    ver_id_param = str(form.get("verification_id") or "").strip().upper()
    spis_id_param = str(form.get("spis_id") or "").strip().upper()
    manufacturer_param = str(form.get("manufacturer_name") or "").strip()
    label_type = str(form.get("label_type") or "CE_NAMEPLATE").strip().upper()

    try:
        unit_id_raw, unit_state = _resolve_dilna_unit_state(
            backend,
            unit_id_raw=unit_id_in,
            ver_id_param=ver_id_param,
            spis_id_param=spis_id_param,
            manufacturer_param=manufacturer_param,
            switchboard_sn=switchboard_sn,
        )
    except m14b.TerminalProblem as exc:
        return _reply(exc.status, flash=f"{exc.error_code}: {exc}", flash_kind="err", payload=exc.to_dict())

    if not unit_id_raw:
        return _reply(
            422,
            flash="CHYBI_IDENTIFIKATOR_KUSU: Zadejte unit_id nebo switchboard_sn (+ spis_id / manufacturer_name).",
            flash_kind="err",
            payload={"error_code": "CHYBI_IDENTIFIKATOR_KUSU"},
        )
    if unit_state is None:
        return _reply(
            404,
            flash=f"ROZVADEC_NENALEZEN: Rozváděč '{unit_id_raw}' nemá v dílně evidované kusové ověření.",
            flash_kind="err",
            payload={"error_code": "ROZVADEC_NENALEZEN", "unit_id": unit_id_raw},
        )

    # P1 (5): Identita kusu (výrobce, spis, S/N) je neměnná — jakýkoli rozpor z formuláře se tvrdě odmítá 409!
    stored_u = unit_state.get("unit") if isinstance(unit_state.get("unit"), Mapping) else {}
    stored_mfr = str(stored_u.get("manufacturer_name") or "").strip()
    stored_spis = str(stored_u.get("case_id") or "").strip().upper()
    stored_sn = str(stored_u.get("serial_number") or "").strip().upper()
    if manufacturer_param and stored_mfr and manufacturer_param.casefold() != stored_mfr.casefold():
        return _reply(
            409,
            flash=f"ROZPOR_IDENTITY_KUSU: Zadaný výrobce '{manufacturer_param}' nesouhlasí s ověřeným výrobcem kusu '{stored_mfr}'.",
            flash_kind="err",
            payload={"error_code": "ROZPOR_IDENTITY_KUSU", "unit_id": unit_id_raw},
        )
    if spis_id_param and stored_spis and spis_id_param != stored_spis:
        return _reply(
            409,
            flash=f"ROZPOR_IDENTITY_KUSU: Zadaný spis '{spis_id_param}' nesouhlasí s ověřeným spisem kusu '{stored_spis}'.",
            flash_kind="err",
            payload={"error_code": "ROZPOR_IDENTITY_KUSU", "unit_id": unit_id_raw},
        )
    if switchboard_sn and stored_sn and switchboard_sn != stored_sn:
        return _reply(
            409,
            flash=f"ROZPOR_IDENTITY_KUSU: Zadané S/N '{switchboard_sn}' nesouhlasí s ověřeným S/N kusu '{stored_sn}'.",
            flash_kind="err",
            payload={"error_code": "ROZPOR_IDENTITY_KUSU", "unit_id": unit_id_raw},
        )

    prev_state_version = int(unit_state.get("state_version") or 1)
    real_label_store = (
        backend.get_label_store()
        if hasattr(backend, "get_label_store")
        else (
            m14b.LabelRegistryPgStore(vm=backend.vm, database=backend.database, timeout=float(backend.timeout))
            if isinstance(backend, PgLhutnikBackend)
            else m14b.InMemoryLabelRegistryStore()
        )
    )
    staged_store = _StagedLabelStore(real_label_store)
    spool_dir = _get_dilna_storage_dir() / "labels"
    is_sample = bool(_parse_bool_flag(form.get("is_sample")) is True or unit_state.get("is_sample"))
    workshop = _hydrate_workshop_from_state(
        unit_state,
        label_store=staged_store,
        spool_dir=spool_dir,
        is_sample=is_sample,
    )
    workshop.set_person_competence(actor_no, True)
    if is_exec:
        workshop.set_person_competence(1001, True)

    def _assert_paired_job_fields(cur_job: Mapping[str, Any]) -> str:
        sub_lid = str(form.get("label_id") or "").strip()
        sub_ver_raw = str(form.get("label_version") or "").strip()
        sub_sha = str(form.get("print_file_sha256") or form.get("artwork_sha256") or "").strip().lower()
        missing = [
            name for name, val in (
                ("label_id", sub_lid),
                ("label_version", sub_ver_raw),
                ("print_file_sha256", sub_sha),
            )
            if not val
        ]
        if missing:
            raise m14b.TerminalProblem(
                422,
                f"Akce '{action}' vyžaduje povinné spárování konkrétního štítku — chybí: {', '.join(missing)}.",
                error_code="CHYBI_PAROVANI_STITKU",
            )
        if sub_lid != str(cur_job.get("label_id") or ""):
            raise m14b.TerminalProblem(
                409,
                f"Zadané label_id '{sub_lid}' nesouhlasí s aktivním štítkem '{cur_job.get('label_id')}'.",
                error_code="STITEK_ID_NESOUHLASI",
            )
        if not sub_ver_raw.isdigit() or int(sub_ver_raw) != int(cur_job.get("version") or 0):
            raise m14b.TerminalProblem(
                409,
                f"Zadaná verze štítku '{sub_ver_raw}' nesouhlasí s verzí '{cur_job.get('version')}'.",
                error_code="STITEK_VERZE_NESOUHLASI",
            )
        if sub_sha != str(cur_job.get("artwork_sha256") or "").strip().lower():
            raise m14b.TerminalProblem(
                422,
                "SHA-256 otisk souboru nesouhlasí s vygenerovanou grafikou štítku.",
                error_code="NESOULAD_OTISKU_GRAFIKY",
            )
        return sub_sha

    def _commit_tx(
        *,
        latest_ver_id: str,
        latest_decl_id: str,
        decl_updates: Sequence[tuple[str, str]] = (),
        require_latest_ver_ok: bool = False,
    ) -> None:
        new_state = _serialize_workshop_unit_state(
            workshop,
            unit_id_raw,
            latest_verification_id=latest_ver_id,
            latest_declaration_id=latest_decl_id,
        )
        backend.commit_dilna_stitek_tx(
            unit_id=unit_id_raw,
            label_records=staged_store.staged_records,
            unit_state=new_state,
            expected_state_version=prev_state_version,
            verification_decl_updates=decl_updates,
            require_latest_ver_ok=require_latest_ver_ok,
        )

    newly_created_svg: Path | None = None
    try:
        latest_ver_id = str(unit_state.get("latest_verification_id") or "")
        latest_decl_id = str(unit_state.get("latest_declaration_id") or "")

        if action == "sign":
            if not is_exec and actor_no != 1001:
                raise m14b.TerminalProblem(403, "Prohlášení o shodě smí podepsat výhradně jednatel (1001).", error_code="PODPIS_POUZE_1001")
            decl_id = str(form.get("declaration_id") or latest_decl_id).strip()
            res = workshop.sign_declaration_and_unlock_labels(
                declaration_id=decl_id,
                signer_person_no=actor_no,
                authorized_signer=is_exec,
            )
            decl_ver_id = str((res.get("declaration") or {}).get("verification_id") or latest_ver_id)
            _commit_tx(
                latest_ver_id=latest_ver_id,
                latest_decl_id=decl_id,
                decl_updates=[(decl_ver_id, "SIGNED")] if decl_ver_id else (),
            )
            return _reply(200, flash=f"Prohlášení {decl_id} podepsáno a tisk štítků odemčen.", payload={"action": action, "unit_id": unit_id_raw, "result": res})

        if action == "print":
            # Výrobce, spis, S/N i typ se vždy berou výhradně z ověřených uložených dat kusu (nikdy přepisem z formuláře!)
            job = workshop.print_label(
                unit_id=unit_id_raw,
                label_type=label_type,
                person_no=actor_no,
                manufacturer_name=None,
                datum_vyroby=(str(form.get("datum_vyroby") or "").strip() or None),
                product_standard=(str(form.get("product_standard") or "").strip() or None),
                template_version=(str(form.get("template_version") or "").strip() or None),
                output_dir=spool_dir,
                confirm_physical_print=False,
            )
            if job.get("artwork_path"):
                newly_created_svg = Path(str(job["artwork_path"]))
            _commit_tx(latest_ver_id=latest_ver_id, latest_decl_id=latest_decl_id, require_latest_ver_ok=True)
            newly_created_svg = None
            pub = _strip_svg_from_job(job)
            pub["svg_download_path"] = f"/dilna/stitek/soubor?label_id={quote(str(job['label_id']))}"
            return _reply(
                200,
                flash=f"Štítek {job['label_id']} vygenerován ({job['status']}) a uložen na disk.",
                payload={"action": action, "unit_id": unit_id_raw, "label": pub},
            )

        if action == "confirm":
            cur_job = workshop.units[unit_id_raw].label_jobs.get(label_type) or {}
            eff_sha = _assert_paired_job_fields(cur_job)
            printer_job_id = str(form.get("printer_job_id") or "").strip()
            qc_opt = _parse_bool_flag(form.get("vystupni_kontrola_ok"))
            kontrolor_raw = str(form.get("kontrolor_person_no") or "").strip()
            kontrolor_no: int | None = None
            if kontrolor_raw:
                if not kontrolor_raw.isdigit():
                    raise m14b.TerminalProblem(422, "Osobní číslo kontrolora musí být celé číslo.", error_code="NEPLATNA_OSOBA")
                kontrolor_no = int(kontrolor_raw)
                if kontrolor_no == actor_no or (hasattr(backend, "has_workshop_competence") and backend.has_workshop_competence(kontrolor_no)):
                    workshop.set_person_competence(kontrolor_no, True)
            job = workshop.confirm_label_printed(
                unit_id=unit_id_raw,
                label_type=label_type,
                person_no=actor_no,
                print_file_sha256=eff_sha,
                printer_job_id=printer_job_id,
                photo_ref=str(form.get("photo_ref") or "").strip(),
                vystupni_kontrola_ok=qc_opt,
                kontrolor_person_no=kontrolor_no,
                vystupni_kontrola_poznamka=str(form.get("poznamka") or "").strip(),
            )
            _commit_tx(latest_ver_id=latest_ver_id, latest_decl_id=latest_decl_id, require_latest_ver_ok=True)
            pub = _strip_svg_from_job(job)
            return _reply(
                200,
                flash=f"Tisk štítku {job['label_id']} potvrzen ({job['status']}, úloha {job.get('printer_job_id')}).",
                payload={"action": action, "unit_id": unit_id_raw, "label": pub},
            )

        if action == "qc":
            cur_job = workshop.units[unit_id_raw].label_jobs.get(label_type) or {}
            _assert_paired_job_fields(cur_job)
            qc_val = _parse_bool_flag(form.get("vystupni_kontrola_ok"))
            if qc_val is None:
                raise m14b.TerminalProblem(
                    422,
                    "Výstupní kontrola kusu vyžaduje výslovnou hodnotu vystupni_kontrola_ok (true/false).",
                    error_code="CHYBI_VYSTUPNI_KONTROLA",
                )
            kontrolor_raw = str(form.get("kontrolor_person_no") or "").strip()
            if kontrolor_raw:
                if not kontrolor_raw.isdigit():
                    raise m14b.TerminalProblem(422, "Osobní číslo kontrolora musí být celé číslo.", error_code="NEPLATNA_OSOBA")
                kontrolor_no = int(kontrolor_raw)
                if kontrolor_no == actor_no or (hasattr(backend, "has_workshop_competence") and backend.has_workshop_competence(kontrolor_no)):
                    workshop.set_person_competence(kontrolor_no, True)
            else:
                kontrolor_no = actor_no
            job = workshop.record_label_output_qc(
                unit_id=unit_id_raw,
                label_type=label_type,
                kontrolor_person_no=kontrolor_no,
                vystupni_kontrola_ok=qc_val,
                poznamka=str(form.get("poznamka") or form.get("reason") or "").strip(),
                photo_ref=str(form.get("photo_ref") or "").strip(),
                naprava_poznamka=str(form.get("naprava_poznamka") or "").strip(),
            )
            _commit_tx(latest_ver_id=latest_ver_id, latest_decl_id=latest_decl_id, require_latest_ver_ok=True)
            pub = _strip_svg_from_job(job)
            if job.get("status") == "QC_FAILED":
                return _reply(
                    200,
                    flash=f"Výstupní kontrola štítku {job['label_id']} ZAMÍTNUTA (QC_FAILED) — zapsáno s důvodem a historií.",
                    flash_kind="err",
                    payload={"action": action, "unit_id": unit_id_raw, "qc_status": "FAILED", "label": pub},
                )
            return _reply(
                200,
                flash=f"Výstupní kontrola štítku {job['label_id']} schválena — stav {job['status']} (veřejně PLATNY).",
                payload={"action": action, "unit_id": unit_id_raw, "qc_status": "PASSED", "label": pub},
            )

        if action == "void":
            if not is_exec and actor_no != 1001:
                raise m14b.TerminalProblem(403, "Zneplatnit ověření a štítky smí pouze jednatel (1001).", error_code="VYHRAZENO_1001")
            target_ver = ver_id_param or latest_ver_id
            reason_txt = str(form.get("reason") or form.get("duvod") or "").strip()
            res = workshop.void_passed_verification(
                verification_id=target_ver,
                confirmed_by_person_no=1001,
                reason=reason_txt,
            )
            _commit_tx(
                latest_ver_id=latest_ver_id,
                latest_decl_id=latest_decl_id,
                decl_updates=[(target_ver, "REVOKED")] if target_ver else (),
            )
            return _reply(
                200,
                flash=f"Ověření {target_ver} zneplatněno — všechny štítky kusu jsou nyní ZNEPLATNENO.",
                payload={"action": action, "unit_id": unit_id_raw, "verification_id": target_ver, "revoked_count": len(res.get("revoked_labels") or [])},
            )

        # action == "reprint"
        if not is_exec and actor_no != 1001:
            raise m14b.TerminalProblem(403, "Řízený dotisk smí autorizovat pouze jednatel (1001).", error_code="VYHRAZENO_1001")
        duvod = str(form.get("duvod") or form.get("reason") or "").strip()
        autorizace = str(form.get("autorizace") or "").strip()
        nahrazuje_id = str(form.get("nahrazuje_stitek_id") or "").strip()
        res_job = workshop.authorize_controlled_reprint(
            unit_id=unit_id_raw,
            label_type=label_type,
            duvod=duvod,
            autorizace=autorizace,
            authorized_by_person_no=1001,
            nahrazuje_stitek_id=nahrazuje_id,
        )
        _commit_tx(latest_ver_id=latest_ver_id, latest_decl_id=latest_decl_id)
        return _reply(
            200,
            flash=f"Řízený dotisk V{res_job['version']} pro {unit_id_raw} ({label_type}) povolen (nahrazuje {nahrazuje_id}).",
            payload={"action": action, "unit_id": unit_id_raw, "label_job": _strip_svg_from_job(res_job)},
        )
    except m14b.TerminalProblem as exc:
        if newly_created_svg is not None and newly_created_svg.is_file():
            try:
                newly_created_svg.unlink()
            except OSError:
                pass
        return _reply(exc.status, flash=f"{exc.error_code}: {exc}", flash_kind="err", payload=exc.to_dict())
    except Exception as exc:
        if newly_created_svg is not None and newly_created_svg.is_file():
            try:
                newly_created_svg.unlink()
            except OSError:
                pass
        return _reply(503, flash=f"CHYBA_REGISTRU_STITKU: {exc}", flash_kind="err", payload={"error_code": "CHYBA_REGISTRU_STITKU", "error": str(exc)})


def _handle_dilna_pujcovna(
    raw_body: bytes, content_type: str, backend: Any, profile: Mapping[str, Any], prefix: str
) -> tuple[int, str, bytes]:
    form, _ = _parse_post_payload(raw_body, content_type)
    asset_code = (form.get("asset_code") or "").strip().upper()
    tenant_name = (form.get("tenant_name") or "").strip()
    date_from_s = (form.get("date_from") or date.today().isoformat()).strip()
    date_to_s = (form.get("date_to") or (date.today() + timedelta(days=3)).isoformat()).strip()

    if not asset_code or not tenant_name:
        return _html_resp(400, _render_dilna_page(backend, profile, prefix, flash="Přístroj a nájemce jsou povinné.", flash_kind="err"))

    try:
        inst = backend.get_meridlo(asset_code)
    except Exception as exc:
        return _html_resp(503, _render_dilna_page(backend, profile, prefix, flash=f"REGISTR_MERIDEL_NEDOSTUPNY: {exc}", flash_kind="err"))
    if inst is None:
        return _html_resp(404, _render_dilna_page(backend, profile, prefix, flash=f"Přístroj {asset_code} nenalezen.", flash_kind="err"))

    try:
        d_from = date.fromisoformat(date_from_s)
        d_to = date.fromisoformat(date_to_s)
        if d_to <= d_from:
            raise m14b.TerminalProblem(400, "Datum konce rezervace musí být po datu začátku.", error_code="NEPLATNY_ROZSAH_DAT")
        m14b.check_m08_calibration_lock(inst, start_date=d_from, end_date=d_to, today=date.today())
        res_id = f"RES-{date.today().strftime('%Y%m%d')}-{secrets.token_hex(3).upper()}"
        sha = hashlib.sha256(f"{res_id}:{asset_code}:{tenant_name}:{d_from}:{d_to}".encode()).hexdigest()
        backend.save_pujcovna_reservation({
            "reservation_id": res_id,
            "asset_code": asset_code,
            "tenant_name": tenant_name,
            "date_from": d_from.isoformat(),
            "date_to": d_to.isoformat(),
            "status": "ACTIVE",
            "handover_sha256": sha,
        })
        return _html_resp(200, _render_dilna_page(backend, profile, prefix, flash=f"Rezervace {res_id} pro {asset_code} vytvořena."))
    except m14b.TerminalProblem as exc:
        return _html_resp(exc.status, _render_dilna_page(backend, profile, prefix, flash=f"{exc.error_code}: {exc}", flash_kind="err"))
    except ValueError as exc:
        return _html_resp(400, _render_dilna_page(backend, profile, prefix, flash=str(exc), flash_kind="err"))


# =============================================================================
# M-15: SVJ Digitální kniha objektu (/svj, /svj/pozadavek, /svj/acl-audit)
# =============================================================================

def _resolve_svj_scope(profile: Mapping[str, Any] | None, backend: Any) -> tuple[bool, list[tuple[str, str]]]:
    """Vrátí `(is_unrestricted, allowed_org_building_pairs)` pro autentizovaného uživatele."""
    if not _is_authenticated_profile(profile):
        raise PermissionError("Přístup k SVJ portálu vyžaduje přihlášený účet.")
    prof = profile or {}
    emp_id = str(prof.get("employee_id") or "").strip()
    if bool(prof.get("is_executive")) or emp_id == "1001":
        return True, []

    pairs: set[tuple[str, str]] = set()
    # 1. Explicitní dvojice v profilu (`svj_grants`: [{"org_id": ..., "building_id": ...}] nebo tuple)
    for grant in (prof.get("svj_grants") or []):
        if isinstance(grant, Mapping):
            o = str(grant.get("org_id") or "").strip()
            b = str(grant.get("building_id") or "").strip()
            if o and b:
                pairs.add((o, b))
        elif isinstance(grant, (tuple, list)) and len(grant) == 2:
            o, b = str(grant[0]).strip(), str(grant[1]).strip()
            if o and b:
                pairs.add((o, b))

    # 2. Jednoznačná skalární dvojice `org_id` + `building_id` POUZE pokud nejsou přítomny žádné vícedílné seznamy
    # (NIKDY nesmí vznikat kartézský součin samostatných seznamů organizací a objektů!).
    has_multi_lists = bool(
        prof.get("allowed_orgs")
        or prof.get("svj_orgs")
        or prof.get("allowed_buildings")
        or prof.get("building_ids")
        or prof.get("svj_buildings")
    )
    single_org = str(prof.get("org_id") or "").strip()
    single_bld = str(prof.get("building_id") or "").strip()
    if single_org and single_bld and not has_multi_lists:
        pairs.add((single_org, single_bld))

    # 3. Databázová tabulka oprávnění `polarita_vlna34.svj_opravneni` podle e-mailu uživatele
    email = str(prof.get("email") or "").strip().lower()
    if email and hasattr(backend, "list_svj_permissions"):
        for rec in backend.list_svj_permissions(email):
            o = str(rec.get("org_id") or "").strip()
            b = str(rec.get("building_id") or "").strip()
            if o and b:
                pairs.add((o, b))

    if not pairs:
        raise PermissionError("Uživatel nemá přidělen žádný oprávněný objekt ani organizaci v SVJ portálu.")
    return False, sorted(pairs)


def _render_svj_page(
    backend: Any,
    profile: Mapping[str, Any],
    prefix: str,
    *,
    query: Mapping[str, list[str]] | None = None,
    flash: str = "",
    flash_kind: str = "ok",
    status_code: int = 200,
) -> tuple[int, str, bytes]:
    p = prefix.rstrip("/")
    try:
        is_unrestricted, allowed_pairs = _resolve_svj_scope(profile, backend)
    except PermissionError as exc:
        return _html_resp(403, _render_page("M-15 SVJ Portál", "Přístup odepřen", f"<div class='alert alert-err'>403 FORBIDDEN_BUILDING_ACL: {_esc(exc)}</div>", prefix=prefix, profile=profile))

    q = query or {}
    req_bld = (q.get("building_id") or [""])[0].strip()
    req_org = (q.get("org_id") or [""])[0].strip()
    if not is_unrestricted:
        allowed_blds = {b for _, b in allowed_pairs}
        allowed_orgs = {o for o, _ in allowed_pairs}
        if req_bld and req_bld not in allowed_blds:
            return _html_resp(403, _render_page("M-15 SVJ Portál", "Přístup odepřen", f"<div class='alert alert-err'>403 FORBIDDEN_BUILDING_ACL: Nemáte oprávnění k objektu {_esc(req_bld)}.</div>", prefix=prefix, profile=profile))
        if req_org and req_org not in allowed_orgs:
            return _html_resp(403, _render_page("M-15 SVJ Portál", "Přístup odepřen", f"<div class='alert alert-err'>403 FORBIDDEN_BUILDING_ACL: Nemáte oprávnění k organizaci {_esc(req_org)}.</div>", prefix=prefix, profile=profile))
        if req_org and req_bld and (req_org, req_bld) not in set(allowed_pairs):
            return _html_resp(403, _render_page("M-15 SVJ Portál", "Přístup odepřen", "<div class='alert alert-err'>403 FORBIDDEN_BUILDING_ACL: Kombinace organizace a objektu není pro váš účet povolena.</div>", prefix=prefix, profile=profile))

    reqs = backend.list_svj_requests(
        allowed_pairs=None if is_unrestricted else allowed_pairs,
        building_id=req_bld or None,
        org_id=req_org or None,
    )
    rows = "".join(
        f"<tr><td><code>{_esc(r['request_id'])}</code></td>"
        f"<td><code>{_esc(r['building_id'])}</code></td>"
        f"<td><code>{_esc(r['org_id'])}</code></td>"
        f"<td><strong>{_esc(r['title'])}</strong><br><small>{_esc(r['description'])}</small></td>"
        f"<td><span class='badge'>{_esc(r['priority'])}</span></td>"
        f"<td><span class='badge badge-ok'>{_esc(r['status'])}</span></td></tr>"
        for r in reqs
    )
    if is_unrestricted:
        scope_fields = (
            '<div><label for="svj-building-id">Objekt ID</label><input id="svj-building-id" name="building_id" placeholder="BLD-SLUNECNI-14" required></div>'
            '<div><label for="svj-org-id">Organizace ID</label><input id="svj-org-id" name="org_id" placeholder="ORG-SVJ-SLUNECNI" required></div>'
        )
        scope_badge = '<span class="badge badge-ok">Správcovský rozsah (vedení)</span>'
    else:
        bld_opts = "".join(
            f"<option value=\"{_esc(b)}\">{_esc(b)}</option>"
            for b in sorted({b for _, b in allowed_pairs})
        )
        org_opts = "".join(
            f"<option value=\"{_esc(o)}\">{_esc(o)}</option>"
            for o in sorted({o for o, _ in allowed_pairs})
        )
        scope_fields = (
            f'<div><label for="svj-building-id">Přidělený objekt</label><select id="svj-building-id" name="building_id" required>{bld_opts}</select></div>'
            f'<div><label for="svj-org-id">Přidělená organizace</label><select id="svj-org-id" name="org_id" required>{org_opts}</select></div>'
        )
        scope_badge = " ".join(f"<span class='badge'><code>{_esc(o)}</code> / <code>{_esc(b)}</code></span>" for o, b in allowed_pairs)

    body = f"""
    <div class="card">
      <h2>SVJ Digitální kniha objektu (M-15)</h2>
      <p>Izolovaný klientský portál s vynucenou ACL izolací na úrovni budovy a organizace. Rozsah účtu: {scope_badge}</p>
      <div class="row" style="margin-bottom:10px">
        <a class="btn btn-sec" href="{_esc(p)}/svj/acl-audit">Spustit živý 18/18 ACL pentest</a>
        <a class="btn btn-sec" href="{_esc(p)}/svj/acl-audit?format=json">ACL audit (JSON)</a>
      </div>
      <table>
        <thead><tr><th>ID</th><th>Objekt</th><th>Organizace</th><th>Požadavek</th><th>Priorita</th><th>Stav</th></tr></thead>
        <tbody>{rows or '<tr><td colspan="6">Žádné požadavky v přiřazeném rozsahu</td></tr>'}</tbody>
      </table>
    </div>
    <div class="card">
      <h2>Nový servisní požadavek SVJ</h2>
      <form method="post" action="{_esc(p)}/svj/pozadavek">
        <div class="fgrid">
          {scope_fields}
          <div><label for="svj-spis-id">Spis ID</label><input id="svj-spis-id" name="spis_id" placeholder="POL-2026-00101"></div>
          <div><label for="svj-priority">Priorita</label><select id="svj-priority" name="priority"><option value="NORMAL">NORMAL</option><option value="HIGH">HIGH</option><option value="URGENT">URGENT</option></select></div>
          <div style="grid-column:1 / -1"><label for="svj-title">Název požadavku</label><input id="svj-title" name="title" placeholder="Kontrola jištění společných prostor" required></div>
          <div style="grid-column:1 / -1"><label for="svj-description">Popis</label><textarea id="svj-description" name="description" rows="2" required></textarea></div>
        </div>
        <button class="btn" type="submit">Zapsat požadavek SVJ do PostgreSQL</button>
      </form>
    </div>
    """
    return _html_resp(status_code, _render_page("M-15 SVJ Portál", "Digitální kniha objektu a ACL izolace", body, prefix=prefix, profile=profile, flash=flash, flash_kind=flash_kind))


def _handle_svj_create(
    raw_body: bytes, content_type: str, backend: Any, profile: Mapping[str, Any], prefix: str
) -> tuple[int, str, bytes]:
    try:
        is_unrestricted, allowed_pairs = _resolve_svj_scope(profile, backend)
    except PermissionError as exc:
        return _html_resp(403, _render_page("M-15 SVJ Portál", "Přístup odepřen", f"<div class='alert alert-err'>403 FORBIDDEN_BUILDING_ACL: {_esc(exc)}</div>", prefix=prefix, profile=profile))

    form, _ = _parse_post_payload(raw_body, content_type)
    building_id = (form.get("building_id") or "").strip()
    org_id = (form.get("org_id") or "").strip()
    spis_id = (form.get("spis_id") or "").strip()
    title = (form.get("title") or "").strip()
    description = (form.get("description") or "").strip()
    priority = (form.get("priority") or "NORMAL").strip().upper()
    if priority not in {"LOW", "NORMAL", "HIGH", "URGENT"}:
        priority = "NORMAL"

    try:
        if not building_id or not org_id:
            raise ValueError("Identifikátory building_id a org_id jsou povinné.")
        m15.validate_identifier(building_id, kind="building_id")
        m15.validate_identifier(org_id, kind="org_id")
        if not is_unrestricted and (org_id, building_id) not in set(allowed_pairs):
            raise m15.ForbiddenBuildingAclError(
                message=f"Účet nemá oprávnění založit požadavek pro organizaci {org_id} a objekt {building_id}.",
                details={"org_id": org_id, "building_id": building_id},
            )
        if not title or not description:
            raise ValueError("Název a popis požadavku jsou povinné.")
        req_id = f"REQ-{date.today().strftime('%Y%m%d')}-{secrets.token_hex(3).upper()}"
        backend.save_svj_request({
            "request_id": req_id,
            "building_id": building_id,
            "org_id": org_id,
            "spis_id": spis_id,
            "title": title,
            "description": description,
            "priority": priority,
            "status": "NEW",
            "created_by": str(profile.get("email") or profile.get("uid") or ""),
        })
        return _render_svj_page(backend, profile, prefix, flash=f"Požadavek {req_id} pro {building_id} zapsán.", status_code=200)
    except (m15.PortalAccessError, ValueError) as exc:
        status = getattr(exc, "status_code", getattr(exc, "http_status", 400))
        return _render_svj_page(backend, profile, prefix, flash=str(exc), flash_kind="err", status_code=int(status))


def _handle_svj_acl_audit(query: Mapping[str, list[str]], profile: Mapping[str, Any], prefix: str) -> tuple[int, str, bytes]:
    report = m15.run_acl_pentest()
    if (query.get("format") or [""])[0] == "json":
        return _json_resp(200, report)
    checks = report.get("checks") or []
    rows = "".join(
        f"<tr><td>{_esc(c.get('name'))}</td><td><code>{_esc(c.get('expected'))} → {_esc(c.get('actual'))}</code></td>"
        f"<td><span class='badge {'badge-ok' if c.get('passed') else 'badge-err'}'>{'PASS' if c.get('passed') else 'FAIL'}</span></td></tr>"
        for c in checks
    )
    body = f"""
    <div class="card">
      <h2>Živý 18/18 ACL pentest SVJ portálu (M-15)</h2>
      <p>Výsledek: <strong>{_esc(report.get('passed_checks'))} / {_esc(report.get('total_checks'))}</strong> testů prošlo.</p>
      <table><thead><tr><th>Test</th><th>Očekáváno → Skutečnost</th><th>Stav</th></tr></thead><tbody>{rows}</tbody></table>
    </div>
    """
    return _html_resp(200, _render_page("M-15 ACL Audit", "Izolace budov a organizací", body, prefix=prefix, profile=profile))


# =============================================================================
# M-16: Jednoklikové potvrzení termínu + S3 Výběr nabídky (/jednoklik, ...)
# =============================================================================

def _make_quote_service(backend: Any, *, idempotency_key: str) -> m16.MultiTierQuoteService:
    def _submit_durable(proposal: Mapping[str, Any]) -> dict[str, Any]:
        if not hasattr(backend, "submit_decisions_proposal"):
            raise RuntimeError("DECISIONS_NEDOSTUPNE: Cílová služba Decisions není nakonfigurována.")
        return backend.submit_decisions_proposal(proposal, idempotency_key=idempotency_key)

    return m16.MultiTierQuoteService(submit_decisions_fn=_submit_durable)


def _render_jednoklik_page(
    backend: Any, profile: Mapping[str, Any], prefix: str, *, flash: str = "", flash_kind: str = "ok"
) -> str:
    p = prefix.rstrip("/")
    tokens = backend.list_jednoklik_tokens()
    selections = backend.list_nabidka_selections()
    tok_rows = "".join(
        f"<tr><td><code>{_esc(t['token_id'])}</code></td>"
        f"<td><code>{_esc(t['spis_id'])}</code></td>"
        f"<td>{_esc(t['scheduled_term'])}</td>"
        f"<td><span class='badge {'badge-ok' if t['status'] == 'ACTIVE' else 'badge-warn'}'>{_esc(t['status'])}</span></td>"
        f"<td><a class='btn btn-sec' href='{_esc(p)}/jednoklik/potvrdit?token={_esc(quote(str(t['token_value'])))}'>Otevřít 1-klik odkaz</a></td></tr>"
        for t in tokens
    )
    sel_rows = "".join(
        f"<tr><td><code>{_esc(s['selection_id'])}</code></td>"
        f"<td><code>{_esc(s['spis_id'])}</code></td>"
        f"<td>{_esc(s['client_name'])}</td>"
        f"<td><span class='badge'>{_esc(s['variant_code'])}</span></td>"
        f"<td>{_esc(s['monthly_czk'])} Kč/měs.</td>"
        f"<td><code>{_esc(s['decisions_ref'] or '—')}</code> "
        f"<span class='badge {'badge-ok' if s.get('handover_status') == 'DELIVERED' else 'badge-warn'}'>{_esc(s.get('handover_status') or 'PENDING')}</span></td>"
        f"<td>{_esc(s['esign_state'])}</td></tr>"
        for s in selections
    )
    body = f"""
    <div class="split">
      <div class="card">
        <h2>Vystavit 1-klik potvrzovací odkaz</h2>
        <form method="post" action="{_esc(p)}/jednoklik/vytvorit">
          <div class="fgrid">
            <div><label>Spis ID</label><input name="spis_id" value="POL-2026-00101" required></div>
            <div><label>Objekt ID</label><input name="building_id" value="BLD-SLUNECNI-14" required></div>
            <div><label>Navržený termín</label><input name="scheduled_term" value="2026-12-22 09:00" required></div>
          </div>
          <button class="btn" type="submit">Vygenerovat podepsaný jednorázový odkaz</button>
        </form>
      </div>
      <div class="card">
        <h2>S3 Výběr 3variantní nabídky</h2>
        <form method="post" action="{_esc(p)}/jednoklik/nabidka">
          <div class="fgrid">
            <div><label>Spis ID</label><input name="spis_id" value="POL-2026-00101" required></div>
            <div><label>Klient</label><input name="client_name" value="SVJ Sluneční 14" required></div>
            <div><label>Varianta</label><select name="variant_code"><option value="ZAKLAD">ZAKLAD</option><option value="STANDARD" selected>STANDARD</option><option value="ELEKTRO_SPRAVA_MRR">ELEKTRO_SPRAVA_MRR</option></select></div>
            <div><label>Kontaktní osoba</label><input name="contact_name" value="Jana Horáková" required></div>
            <div><label>Kontaktní e-mail</label><input name="contact_email" value="horakova@slunecni14.example" required></div>
          </div>
          <button class="btn" type="submit">Odeslat výběr do Decisions</button>
        </form>
      </div>
    </div>
    <div class="card">
      <h2>Jednorázové 1-klik tokeny (druhé kliknutí vrací 410 Gone)</h2>
      <table>
        <thead><tr><th>Token ID</th><th>Spis</th><th>Termín</th><th>Stav</th><th>Akce</th></tr></thead>
        <tbody>{tok_rows or '<tr><td colspan="5">Žádné tokeny</td></tr>'}</tbody>
      </table>
    </div>
    <div class="card">
      <h2>Vybrané varianty nabídek (S3 -> Decisions)</h2>
      <table>
        <thead><tr><th>ID</th><th>Spis</th><th>Klient</th><th>Varianta</th><th>Měsíčně</th><th>Decisions</th><th>eSign</th></tr></thead>
        <tbody>{sel_rows or '<tr><td colspan="7">Žádné výběry</td></tr>'}</tbody>
      </table>
    </div>
    """
    return _render_page("M-16 Jednoklik & Nabídky", "Podepsané jednorázové potvrzení termínu a S3 nabídky", body, prefix=prefix, profile=profile, flash=flash, flash_kind=flash_kind)


def _handle_jednoklik_create(
    raw_body: bytes, content_type: str, backend: Any, profile: Mapping[str, Any], prefix: str
) -> tuple[int, str, bytes]:
    form, _ = _parse_post_payload(raw_body, content_type)
    spis_id = (form.get("spis_id") or "POL-2026-00101").strip().upper()
    building_id = (form.get("building_id") or "BLD-SLUNECNI-14").strip()
    scheduled_term = (form.get("scheduled_term") or "2026-12-22 09:00").strip()
    try:
        svc = m16.SignedScheduleLinkService(secret_key=secrets.token_bytes(32))
        created = svc.create_link(
            case_id=spis_id,
            object_id=building_id,
            object_name=building_id,
            proposed_term=scheduled_term,
        )
        token_val = str(created["token"])
        token_id = f"TOK-{date.today().strftime('%Y%m%d')}-{secrets.token_hex(3).upper()}"
        expires = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
        backend.save_jednoklik_token({
            "token_id": token_id,
            "spis_id": spis_id,
            "building_id": building_id,
            "scheduled_term": scheduled_term,
            "token_value": token_val,
            "status": "ACTIVE",
            "confirmed_ip": "",
            "evidence_sha256": "",
            "expires_at": expires,
            "used_at": None,
        })
        return _html_resp(200, _render_jednoklik_page(backend, profile, prefix, flash=f"Jednorázový token {token_id} vytvořen."))
    except Exception as exc:
        return _html_resp(400, _render_jednoklik_page(backend, profile, prefix, flash=str(exc), flash_kind="err"))


def _is_jednoklik_expired(row: Mapping[str, Any]) -> bool:
    exp_raw = str(row.get("expires_at") or "").strip()
    if not exp_raw:
        return False
    try:
        dt = datetime.fromisoformat(exp_raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt <= datetime.now(timezone.utc)
    except ValueError:
        return False


def _handle_jednoklik_confirm_get(
    query: Mapping[str, list[str]], backend: Any, profile: Mapping[str, Any], prefix: str
) -> tuple[int, str, bytes]:
    """GET na potvrzovací odkaz NIKDY nemění stav (ochrana před e-mailovými náhledy / skenery)."""
    p = prefix.rstrip("/")
    tok = (query.get("token") or query.get("t") or [""])[0].strip()
    if not tok:
        return _html_resp(400, _render_page("M-16 Jednoklik", "Chybějící token", "<div class='card'><h1>Chybí token v URL</h1></div>", prefix=prefix, profile=profile))
    existing = backend.get_jednoklik_token(tok)
    if existing is None:
        return _html_resp(410, _render_page("M-16 Jednoklik", "Neplatný odkaz", "<div class='card'><h1>410 Gone — Odkaz neexistuje nebo byl zrušen</h1></div>", prefix=prefix, profile=profile))
    if existing.get("status") != "ACTIVE":
        return _html_resp(
            410,
            _render_page(
                "M-16 Jednoklik",
                "Odkaz již použit",
                f"<div class='card'><h1>410 Gone — Jednorázový odkaz již byl použit</h1>"
                f"<p>Spis: <code>{_esc(existing['spis_id'])}</code> · Termín: {_esc(existing['scheduled_term'])}</p>"
                f"<p>Původní důkazní SHA-256: <code>{_esc(existing.get('evidence_sha256') or '—')}</code></p></div>",
                prefix=prefix,
                profile=profile,
            ),
        )
    if _is_jednoklik_expired(existing):
        return _html_resp(410, _render_page("M-16 Jednoklik", "Platnost vypršela", "<div class='card'><h1>410 Gone — Platnost potvrzovacího odkazu vypršela</h1></div>", prefix=prefix, profile=profile))

    csrf_tok = _make_jednoklik_csrf(tok)
    body = f"""
    <div class="card">
      <h1>Potvrzení navrženého termínu revize</h1>
      <p>Otevřením odkazu se termín ještě nepotvrzuje. Zkontrolujte prosím údaje a potvrďte tlačítkem níže.</p>
      <p>Spis: <code>{_esc(existing['spis_id'])}</code> · Objekt: <code>{_esc(existing['building_id'])}</code></p>
      <p>Navržený termín: <strong>{_esc(existing['scheduled_term'])}</strong></p>
      <form method="post" action="{_esc(p)}/jednoklik/potvrdit">
        <input type="hidden" name="token" value="{_esc(tok)}">
        <input type="hidden" name="confirm_csrf" value="{_esc(csrf_tok)}">
        <button class="btn" type="submit">Výslovně potvrdit termín revize</button>
      </form>
    </div>
    """
    return _html_resp(200, _render_page("M-16 Potvrzení termínu", "Náhled podmínek před potvrzením", body, prefix=prefix, profile=profile))


def _handle_jednoklik_confirm_post(
    raw_body: bytes,
    content_type: str,
    backend: Any,
    profile: Mapping[str, Any],
    prefix: str,
    client_ip: str = "127.0.0.1",
) -> tuple[int, str, bytes]:
    """POST idempotentně potvrdí termín po ověření CSRF tokenu (opakované POST nevytváří duplicitní rezervaci)."""
    form, _ = _parse_post_payload(raw_body, content_type)
    tok = (form.get("token") or form.get("t") or "").strip()
    csrf_tok = (form.get("confirm_csrf") or "").strip()
    if not tok:
        return _html_resp(400, _render_page("M-16 Jednoklik", "Chybějící token", "<div class='card'><h1>Chybí token</h1></div>", prefix=prefix, profile=profile))
    if not _verify_jednoklik_csrf(tok, csrf_tok):
        return _html_resp(
            403,
            _render_page(
                "M-16 Jednoklik",
                "Neplatný CSRF token",
                "<div class='card'><h1>403 — Neplatný potvrzovací CSRF token</h1><p>Otevřete prosím odkaz znovu a potvrďte termín přes tlačítko ve formuláři.</p></div>",
                prefix=prefix,
                profile=profile,
            ),
        )

    existing = backend.get_jednoklik_token(tok)
    if existing is None:
        return _html_resp(410, _render_page("M-16 Jednoklik", "Neplatný odkaz", "<div class='card'><h1>410 Gone — Odkaz neexistuje nebo byl zrušen</h1></div>", prefix=prefix, profile=profile))
    if existing.get("status") == "USED":
        body = f"""
        <div class="card">
          <h1>Termín revize byl již dříve potvrzen</h1>
          <p>Opakované potvrzení nevytvořilo žádnou novou rezervaci (idempotentní odpověď).</p>
          <p>Spis: <code>{_esc(existing['spis_id'])}</code> · Objekt: <code>{_esc(existing['building_id'])}</code></p>
          <p>Potvrzený termín: <strong>{_esc(existing['scheduled_term'])}</strong></p>
          <p>Důkazní SHA-256: <code>{_esc(existing.get('evidence_sha256') or '')}</code></p>
        </div>
        """
        return _html_resp(200, _render_page("M-16 Potvrzení termínu", "Idempotentní potvrzení", body, prefix=prefix, profile=profile))
    if _is_jednoklik_expired(existing):
        return _html_resp(410, _render_page("M-16 Jednoklik", "Platnost vypršela", "<div class='card'><h1>410 Gone — Platnost odkazu vypršela</h1></div>", prefix=prefix, profile=profile))

    evidence_sha = hashlib.sha256(f"{tok}:{client_ip}:{datetime.now(timezone.utc).isoformat()}".encode()).hexdigest()
    consumed = backend.consume_jednoklik_token(tok, confirmed_ip=client_ip, evidence_sha256=evidence_sha)
    if consumed is None:
        # Souběžné druhé potvrzení — načteme původní spotřebovaný záznam idempotentně.
        reloaded = backend.get_jednoklik_token(tok)
        if reloaded is not None and reloaded.get("status") == "USED":
            consumed = reloaded
        else:
            return _html_resp(410, _render_page("M-16 Jednoklik", "Odkaz již použit", "<div class='card'><h1>410 Gone — Jednorázový odkaz nelze potvrdit</h1></div>", prefix=prefix, profile=profile))

    body = f"""
    <div class="card">
      <h1>Termín revize potvrzen</h1>
      <p>Spis: <code>{_esc(consumed['spis_id'])}</code> · Objekt: <code>{_esc(consumed['building_id'])}</code></p>
      <p>Potvrzený termín: <strong>{_esc(consumed['scheduled_term'])}</strong></p>
      <p>Důkazní SHA-256: <code>{_esc(consumed['evidence_sha256'])}</code></p>
    </div>
    """
    return _html_resp(200, _render_page("M-16 Potvrzení termínu", "Jednorázové potvrzení uloženo", body, prefix=prefix, profile=profile))


def _handle_jednoklik_nabidka(
    raw_body: bytes, content_type: str, backend: Any, profile: Mapping[str, Any], prefix: str
) -> tuple[int, str, bytes]:
    form, _ = _parse_post_payload(raw_body, content_type)
    spis_id = (form.get("spis_id") or "POL-2026-00101").strip().upper()
    client_name = (form.get("client_name") or "SVJ Sluneční 14").strip()
    variant_code = (form.get("variant_code") or "STANDARD").strip().upper()
    contact_name = (form.get("contact_name") or "Jana Horáková").strip()
    contact_email = (form.get("contact_email") or "horakova@slunecni14.example").strip()
    idem_key = (
        form.get("idempotency_key")
        or f"nabidka:{spis_id}:{variant_code}:{contact_email.lower()}"
    ).strip()

    existing_sel = (
        backend.get_nabidka_selection_by_idempotency(idem_key)
        if hasattr(backend, "get_nabidka_selection_by_idempotency")
        else None
    )
    sel_id = (
        str(existing_sel["selection_id"])
        if existing_sel is not None
        else f"SEL-{date.today().strftime('%Y%m%d')}-{secrets.token_hex(3).upper()}"
    )

    try:
        qsvc = _make_quote_service(backend, idempotency_key=idem_key)
        q = qsvc.build_quote(case_id=spis_id, client_name=client_name, object_name=client_name)
        v_preview = (q.get("variants_by_code") or {}).get(variant_code)
        if v_preview is None:
            raise ValueError(f"Neznámá varianta nabídky '{variant_code}'.")
        monthly = v_preview.get("monthly_without_vat_czk") or v_preview.get("price_without_vat_czk") or "4850.00"
    except Exception as exc:
        return _html_resp(400, _render_jednoklik_page(backend, profile, prefix, flash=str(exc), flash_kind="err"))

    # 1. Uložit výběr nejprve jako PENDING (dokud není ověřeno trvalé přijetí v cílové službě Decisions).
    pending_row = {
        "selection_id": sel_id,
        "idempotency_key": idem_key,
        "spis_id": spis_id,
        "client_name": client_name,
        "variant_code": variant_code,
        "monthly_czk": str(monthly),
        "contact_name": contact_name,
        "contact_email": contact_email,
        "decisions_ref": "",
        "handover_status": "PENDING",
        "esign_state": "PENDING_DECISIONS",
    }
    backend.save_nabidka_selection(pending_row)

    # 2. Odeslat návrh do trvalého úložiště Decisions a následně jej zpětně ověřit podle trvalého ID!
    try:
        sel = qsvc.select_variant(
            q,
            variant_code,
            client_contact={"name": contact_name, "email": contact_email},
            submit_to_decisions=True,
        )
        sub_res = sel.get("decisions_submission") if isinstance(sel.get("decisions_submission"), Mapping) else {}
        dec_ref = str(sub_res.get("decision_id") or sub_res.get("decisions_ref") or "").strip()
        if not sub_res.get("ok") or not dec_ref:
            raise RuntimeError("Cílová služba Decisions nevrátila trvalé ID přijatého návrhu.")
        verified = (
            backend.get_decisions_proposal(dec_ref)
            if hasattr(backend, "get_decisions_proposal")
            else None
        )
        if (
            not isinstance(verified, Mapping)
            or str(verified.get("decision_id") or "") != dec_ref
            or str(verified.get("spis_id") or "") != spis_id
        ):
            raise RuntimeError(
                f"PREDANI_NEOVERENO: Návrh '{dec_ref}' nebyl po zápisu dohledán v cílové službě Decisions."
            )
    except Exception as exc:
        return _html_resp(
            503,
            _render_jednoklik_page(
                backend,
                profile,
                prefix,
                flash=f"DECISIONS_NEDOSTUPNE: Výběr {sel_id} zůstává ve stavu PENDING (lze bezpečně opakovat): {exc}",
                flash_kind="err",
            ),
        )

    # 3. Teprve po zpětném ověření trvalého záznamu v Decisions označíme výběr jako DELIVERED.
    backend.save_nabidka_selection({
        **pending_row,
        "decisions_ref": dec_ref,
        "handover_status": "DELIVERED",
        "esign_state": "WAITING_CLIENT",
    })
    return _html_resp(
        200,
        _render_jednoklik_page(
            backend,
            profile,
            prefix,
            flash=f"Varianta {variant_code} předána do Decisions a ověřena pod ID {dec_ref} (DELIVERED).",
        ),
    )


# =============================================================================
# M-17: Veřejný asistent (/verejny-asistent)
# =============================================================================

def _render_verejny_asistent_page(profile: Mapping[str, Any], prefix: str) -> str:
    snippet_res = m17.render_chatwoot_widget_snippet("www.polarita.cz")
    caddy_res = m17.render_caddy_public_widget_block(("www.polarita.cz", "www.polarita.eu"))
    voice_active = m17.is_public_voice_guide_active()
    public_ok = m17.evaluate_public_widget_request("GET", "/public/api/v1/inboxes/1")
    admin_blocked = m17.evaluate_public_widget_request("POST", "/api/v1/accounts/1/conversations")
    body = f"""
    <div class="grid">
      <div class="card">
        <h2>Stav brány Veřejného asistenta (M-17)</h2>
        <p>Brána <code>private=true</code> (interní poznámka): <span class="badge badge-ok">AKTIVNÍ</span></p>
        <p>Veřejný průchod <code>/public/api/v1/inboxes/1</code>: <span class="badge badge-ok">{_esc(public_ok.get('allowed'))}</span></p>
        <p>Blokace interního API <code>/api/v1/accounts/1/...</code>: <span class="badge badge-ok">BLOKOVÁNO ({_esc(admin_blocked.get('http_status'))})</span></p>
        <p>Fáze B hlasový průvodce: <span class="badge {'badge-ok' if voice_active else 'badge-warn'}">{'AKTIVNÍ' if voice_active else 'VYPNUTO (čeká na schválení 1001)'}</span></p>
      </div>
      <div class="card">
        <h2>Caddy reverzní proxy pravidla (DMZ)</h2>
        <pre>{_esc(caddy_res.get('caddyfile_block') or json.dumps(caddy_res, ensure_ascii=False, indent=2))}</pre>
      </div>
    </div>
    <div class="card">
      <h2>Chatwoot CE widget snippet (www.polarita.cz)</h2>
      <pre>{_esc(snippet_res.get('snippet_html') or '')}</pre>
    </div>
    """
    return _render_page("M-17 Veřejný asistent", "Chatwoot CE widget, Caddy pravidla a fail-closed ochrana", body, prefix=prefix, profile=profile)


# =============================================================================
# M-19: OCR Faktur, 4-eyes & ISDOC XML (/ocr-faktur, /ocr-faktur/schvalit, /ocr-faktur/xml)
# =============================================================================

def _parse_payload_json(row: Mapping[str, Any]) -> dict[str, Any]:
    raw = row.get("payload_json")
    if raw is None:
        raw = row.get("payload")
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            return {}
    return {}


def _normalize_invoice_line(raw_line: Mapping[str, Any]) -> dict[str, str] | None:
    desc = str(raw_line.get("description") or raw_line.get("name") or raw_line.get("nazev") or "").strip()
    qty = raw_line.get("quantity") if raw_line.get("quantity") is not None else raw_line.get("mnozstvi")
    unit = str(raw_line.get("unit") or raw_line.get("jednotka") or "ks").strip()
    unit_price = raw_line.get("unit_price") if raw_line.get("unit_price") is not None else raw_line.get("cena_za_jednotku")
    vat_rate = raw_line.get("vat_rate") if raw_line.get("vat_rate") is not None else raw_line.get("sazba_dph")
    net = raw_line.get("total_without_vat") if raw_line.get("total_without_vat") is not None else raw_line.get("celkem_bez_dph")
    vat = raw_line.get("vat_amount") if raw_line.get("vat_amount") is not None else raw_line.get("dph")
    gross = raw_line.get("total_with_vat") if raw_line.get("total_with_vat") is not None else raw_line.get("celkem_s_dph")
    if not desc or qty in (None, "") or unit_price in (None, "") or vat_rate in (None, "") or net in (None, "") or vat in (None, "") or gross in (None, ""):
        return None
    return {
        "nazev": desc,
        "mnozstvi": str(qty),
        "jednotka": unit,
        "cena_za_jednotku": str(unit_price),
        "sazba_dph": str(vat_rate),
        "celkem_bez_dph": str(net),
        "dph": str(vat),
        "celkem_s_dph": str(gross),
    }


def _invoice_row_to_fields(row: Mapping[str, Any]) -> tuple[dict[str, Any], list[str], str]:
    """Extrahuje skutečná uložená pole z řádku DB a `payload_json` bez jakékoli syntézy vzorů."""
    payload = _parse_payload_json(row)
    raw_isdoc_xml = str(payload.get("raw_isdoc_xml") or "").strip()

    inv_no = str(payload.get("invoice_number") or payload.get("cislo_faktury") or row.get("cislo_faktury") or "").strip()
    sup_ico = str(payload.get("supplier_ico") or payload.get("dodavatel_ico") or row.get("dodavatel_ico") or "").strip()
    sup_dic = str(payload.get("supplier_dic") or payload.get("dodavatel_dic") or (f"CZ{sup_ico}" if sup_ico else "")).strip()
    sup_name = str(payload.get("supplier_name") or payload.get("dodavatel_nazev") or row.get("dodavatel_nazev") or "").strip()
    sup_account = str(
        payload.get("supplier_bank_account")
        or payload.get("dodavatel_ucet")
        or payload.get("supplier_iban")
        or payload.get("dodavatel_iban")
        or ""
    ).strip()
    sup_iban = str(payload.get("supplier_iban") or payload.get("dodavatel_iban") or "").strip()
    vs = str(payload.get("variable_symbol") or payload.get("vs") or "").strip()
    issue_date = str(payload.get("issue_date") or payload.get("datum_vystaveni") or "").strip()
    due_date = str(payload.get("due_date") or payload.get("datum_splatnosti") or "").strip()
    tax_date = str(payload.get("tax_date") or payload.get("duzp") or "").strip()
    currency = str(payload.get("currency") or payload.get("mena") or "").strip().upper()

    bez_raw = payload.get("total_without_vat") if payload.get("total_without_vat") not in (None, "") else row.get("celkem_bez_dph")
    sdph_raw = payload.get("total_with_vat") if payload.get("total_with_vat") not in (None, "") else row.get("celkem_s_dph")
    bez = Decimal(str(bez_raw)).quantize(Decimal("0.01")) if bez_raw not in (None, "") else None
    sdph = Decimal(str(sdph_raw)).quantize(Decimal("0.01")) if sdph_raw not in (None, "") else None
    dph_raw = payload.get("total_vat") if payload.get("total_vat") not in (None, "") else payload.get("dph_celkem")
    if dph_raw not in (None, ""):
        dph = Decimal(str(dph_raw)).quantize(Decimal("0.01"))
    elif bez is not None and sdph is not None:
        dph = (sdph - bez).quantize(Decimal("0.01"))
    else:
        dph = None

    raw_lines = payload.get("lines") if payload.get("lines") is not None else payload.get("polozky")
    lines: list[dict[str, str]] = []
    if isinstance(raw_lines, list):
        for item in raw_lines:
            if isinstance(item, Mapping):
                norm_line = _normalize_invoice_line(item)
                if norm_line is not None:
                    lines.append(norm_line)

    fields: dict[str, Any] = {
        "cislo_faktury": inv_no,
        "vs": vs,
        "dodavatel_ico": sup_ico,
        "dodavatel_dic": sup_dic,
        "dodavatel_nazev": sup_name,
        "dodavatel_ucet": sup_account,
        "dodavatel_iban": sup_iban,
        "odberatel_ico": str(row.get("odberatel_ico") or ""),
        "odberatel_dic": str(row.get("odberatel_dic") or ""),
        "odberatel_psc": str(row.get("odberatel_psc") or ""),
        "datum_vystaveni": issue_date,
        "datum_splatnosti": due_date,
        "duzp": tax_date,
        "celkem_bez_dph": str(bez) if bez is not None else "",
        "dph_celkem": str(dph) if dph is not None else "",
        "celkem_s_dph": str(sdph) if sdph is not None else "",
        "mena": currency,
        "polozky": lines,
    }

    missing: list[str] = []
    for key, label in (
        ("cislo_faktury", "invoice_number"),
        ("dodavatel_ico", "supplier_ico"),
        ("dodavatel_ucet", "supplier_bank_account"),
        ("vs", "variable_symbol"),
        ("datum_vystaveni", "issue_date"),
        ("datum_splatnosti", "due_date"),
        ("duzp", "tax_date"),
        ("mena", "currency"),
        ("celkem_bez_dph", "total_without_vat"),
        ("celkem_s_dph", "total_with_vat"),
    ):
        if not fields.get(key):
            missing.append(label)
    if not lines:
        missing.append("lines")
    return fields, missing, raw_isdoc_xml


def _extract_stored_adis_metadata(row: Mapping[str, Any], payload: Mapping[str, Any]) -> dict[str, Any]:
    """Extrahuje uloženou ADIS odpověď (původ, čas ověření, účty, částku) bez fabrikace čerstvého času."""
    adis_sub: Mapping[str, Any] = {}
    for key in ("adis_decision", "adis", "adis_verification", "adis_result", "adis_check"):
        cand = payload.get(key)
        if isinstance(cand, Mapping):
            adis_sub = cand
            break
    checked_at = (
        adis_sub.get("checked_at_utc")
        or adis_sub.get("verified_at_utc")
        or payload.get("adis_checked_at_utc")
        or row.get("adis_checked_at_utc")
    )
    source = (
        adis_sub.get("source")
        or adis_sub.get("zdroj")
        or payload.get("adis_source")
        or row.get("adis_source")
        or "stored_adis_record"
    )
    raw_accounts = (
        adis_sub.get("zverejnene_ucty")
        if adis_sub.get("zverejnene_ucty") is not None
        else adis_sub.get("verified_accounts")
        if adis_sub.get("verified_accounts") is not None
        else payload.get("adis_verified_accounts")
    )
    accounts: list[str] = []
    if isinstance(raw_accounts, (list, tuple)):
        accounts = [str(a).strip() for a in raw_accounts if str(a).strip()]
    single_verified = str(
        adis_sub.get("verified_bank_account")
        or adis_sub.get("verified_account")
        or adis_sub.get("overeny_ucet")
        or payload.get("adis_verified_account")
        or ""
    ).strip()
    if single_verified and single_verified not in accounts:
        accounts.append(single_verified)
    return {
        "stav": str(adis_sub.get("stav") or row.get("adis_status") or "").strip().upper(),
        "checked_at_utc": str(checked_at).strip() if checked_at not in (None, "") else None,
        "source": str(source).strip() or "stored_adis_record",
        "zverejnene_ucty": accounts,
        "nespolehlivy_platce": bool(adis_sub.get("nespolehlivy_platce", False)),
        "platce_dph": bool(adis_sub.get("platce_dph", True)),
        "verified_amount": (
            adis_sub.get("verified_amount")
            or adis_sub.get("verified_amount_with_vat")
            or adis_sub.get("original_amount")
            or payload.get("adis_verified_amount")
        ),
        "verified_currency": str(
            adis_sub.get("verified_currency")
            or adis_sub.get("currency")
            or payload.get("adis_verified_currency")
            or ""
        ).strip().upper(),
        "manual_decision_id": str(adis_sub.get("manual_decision_id") or payload.get("adis_manual_decision_id") or "").strip(),
    }


def _build_verified_adis_client_for_row(row: Mapping[str, Any], fields: Mapping[str, Any]) -> Any:
    """Sestaví lokálního ADIS klienta ze skutečně uložených ADIS metadat — NIKDY nefabrikujte `now()`!"""
    payload = _parse_payload_json(row)
    meta = _extract_stored_adis_metadata(row, payload)
    client = m19.LocalAdisRegistryClient()
    if str(row.get("adis_status") or "").upper() == "OK" and meta["stav"] == "OK":
        # Pokud uložený záznam nemá původní `checked_at_utc`, předáme `None` (fail-closed -> ADIS_EXPIROVANO).
        client.register_record(
            dic=str(fields.get("dodavatel_dic") or ""),
            ico=str(fields.get("dodavatel_ico") or ""),
            nespolehlivy_platce=meta["nespolehlivy_platce"],
            zverejnene_ucty=meta["zverejnene_ucty"],
            platce_dph=meta["platce_dph"],
            stav="OK",
            source=meta["source"],
            checked_at_utc=meta["checked_at_utc"],
        )
    return client


def _verify_row_adis_for_export(row: Mapping[str, Any], fields: Mapping[str, Any]) -> tuple[Any, dict[str, Any]]:
    """Ověří platnost, čerstvost (`checked_at_utc`), ověřený účet a částku uloženého ADIS ověření."""
    if str(row.get("adis_status") or "").upper() != "OK":
        raise ValueError(f"ADIS_NEOVERENO: Faktura {row.get('invoice_id')} nemá stav ADIS OK.")
    payload = _parse_payload_json(row)
    meta = _extract_stored_adis_metadata(row, payload)

    # Kontrola shody ověřené částky a měny oproti aktuální faktuře (pokud byla částka při ADIS zaznamenána).
    if meta["verified_amount"] not in (None, ""):
        try:
            ver_amt = Decimal(str(meta["verified_amount"]).replace(",", ".")).quantize(Decimal("0.01"))
            cur_amt = Decimal(str(fields.get("celkem_s_dph") or row.get("celkem_s_dph") or "0")).quantize(Decimal("0.01"))
        except (InvalidOperation, ValueError):
            ver_amt = None
            cur_amt = None
        if ver_amt is not None and cur_amt is not None and ver_amt != cur_amt:
            raise ValueError(
                f"ADIS_ZMENENA_CASTKA: Částka faktury ({cur_amt}) neodpovídá dříve ověřené částce v ADIS ({ver_amt}) — nutné nové ověření."
            )
    if meta["verified_currency"]:
        cur_currency = str(fields.get("mena") or "CZK").strip().upper()
        if meta["verified_currency"] != cur_currency:
            raise ValueError(
                f"ADIS_ZMENENA_MENA: Měna faktury ({cur_currency}) neodpovídá dříve ověřené měně v ADIS ({meta['verified_currency']})."
            )

    adis_client = _build_verified_adis_client_for_row(row, fields)
    fx_rates: dict[str, Decimal] | None = None
    cur_currency = str(fields.get("mena") or "CZK").strip().upper()
    if cur_currency != "CZK":
        fx_val = _extract_fx_rate_czk(row, payload, cur_currency)
        if fx_val is not None:
            fx_rates = {cur_currency: fx_val}
    adis_res = m19.check_adis_reliability(
        fields,
        adis_client=adis_client,
        fx_rates=fx_rates,
        allow_live_fx=False,
    )
    if not adis_res.get("ok"):
        err_code = str(adis_res.get("error_code") or "ADIS_NEOVERENO")
        err_msg = str(adis_res.get("message") or "ADIS ověření selhalo nebo vypršelo.")
        raise ValueError(f"{err_code}: {err_msg}")
    return adis_client, adis_res


def _export_invoice_xml_from_row(row: Mapping[str, Any]) -> tuple[bytes, str]:
    """Vyexportuje skutečné ISDOC XML uložené faktury nebo vyhodí `ValueError` při neúplných/expirovaných datech."""
    fields, missing, raw_isdoc_xml = _invoice_row_to_fields(row)
    adis_client, _adis_res = _verify_row_adis_for_export(row, fields)

    if raw_isdoc_xml:
        try:
            root = m19.ET.fromstring(raw_isdoc_xml.encode("utf-8"))
        except Exception as exc:
            raise ValueError(f"Uložené původní ISDOC XML není validní: {exc}") from exc
        if not root.tag.endswith("Invoice"):
            raise ValueError("Uložené původní ISDOC XML nemá kořenový element Invoice.")
        xml_bytes = raw_isdoc_xml.encode("utf-8")
        return xml_bytes, hashlib.sha256(xml_bytes).hexdigest()

    if missing:
        raise ValueError(
            "NEUPLNA_DATA_FAKTURY: Nelze vygenerovat ISDOC XML — chybí povinné údaje v payload_json: "
            + ", ".join(missing)
        )
    res = m19.export_uol_xml(fields, adis_client=adis_client)
    xml_bytes = str(res["xml"]).encode("utf-8")
    return xml_bytes, str(res["sha256"])


def _render_ocr_page(
    backend: Any,
    profile: Mapping[str, Any],
    prefix: str,
    *,
    selected_id: str = "",
    flash: str = "",
    flash_kind: str = "ok",
) -> str:
    p = prefix.rstrip("/")
    invoices = backend.list_ocr_invoices()
    sel = next((r for r in invoices if r["invoice_id"] == selected_id), invoices[0] if invoices else None)
    rows = "".join(
        f"<tr><td><a href='{_esc(p)}/ocr-faktur?invoice_id={_esc(quote(str(r['invoice_id'])))}'><code>{_esc(r['invoice_id'])}</code></a></td>"
        f"<td>{_esc(r['dodavatel_nazev'])}<br><small><code>{_esc(r['dodavatel_ico'])}</code></small></td>"
        f"<td><code>{_esc(r['cislo_faktury'])}</code></td>"
        f"<td>{_esc(r['celkem_s_dph'])} {_esc(_parse_payload_json(r).get('currency') or _parse_payload_json(r).get('mena') or 'Kč')}</td>"
        f"<td><span class='badge badge-ok'>{_esc(r['adis_status'])}</span></td>"
        f"<td>{_esc(r['substantive_status'])}<br><small><code>{_esc(r.get('substantive_actor') or '—')}</code></small></td>"
        f"<td>{_esc(r['liquidity_status'])}<br><small><code>{_esc(r.get('liquidity_actor') or '—')}</code></small></td>"
        f"<td><a class='btn btn-sec' href='{_esc(p)}/ocr-faktur/xml?invoice_id={_esc(quote(str(r['invoice_id'])))}'>ISDOC XML</a></td></tr>"
        for r in invoices
    )

    detail_html = ""
    if sel is not None:
        fields, missing, _raw_xml = _invoice_row_to_fields(sel)
        if missing:
            val = {"ok": False, "error_code": f"NEUPLNA_DATA_FAKTURY ({', '.join(missing)})"}
        else:
            val = m19.validate_invoice_hard_guards(fields, adis_client=_build_verified_adis_client_for_row(sel, fields))
        detail_html = f"""
        <div class="card">
          <h2>Side-by-side detail faktury <code>{_esc(sel['invoice_id'])}</code></h2>
          <div class="split">
            <div>
              <h3>Vytěžená pole &amp; tvrdé pojistky</h3>
              <p>Dodavatel: <strong>{_esc(sel['dodavatel_nazev'])}</strong> (<code>{_esc(sel['dodavatel_ico'])}</code>) · Účet: <code>{_esc(fields.get('dodavatel_ucet') or 'CHYBÍ')}</code></p>
              <p>Měna: <code>{_esc(fields.get('mena') or 'CHYBÍ')}</code> · VS: <code>{_esc(fields.get('vs') or '—')}</code> · Splatnost: <code>{_esc(fields.get('datum_splatnosti') or 'CHYBÍ')}</code></p>
              <p>Odběratel: <code>{_esc(sel['odberatel_ico'])}</code> · <code>{_esc(sel['odberatel_dic'])}</code> · PSČ <code>{_esc(sel['odberatel_psc'])}</code></p>
              <p>Validace pojistek: <span class="badge {'badge-ok' if val.get('ok') else 'badge-err'}">{'OK' if val.get('ok') else _esc(val.get('error_code'))}</span></p>
              <p>1. Věcné schválení: <code>{_esc(sel.get('substantive_status'))}</code> · aktér <code>{_esc(sel.get('substantive_actor') or '—')}</code> · Decisions <code>{_esc(sel.get('substantive_decisions_ref') or '—')}</code></p>
              <p>2. Uvolnění likvidity: <code>{_esc(sel.get('liquidity_status'))}</code> · aktér <code>{_esc(sel.get('liquidity_actor') or '—')}</code> · Decisions <code>{_esc(sel.get('liquidity_decisions_ref') or '—')}</code></p>
              <p>UOL XML SHA-256: <code>{_esc(sel.get('uol_xml_sha256') or '—')}</code></p>
            </div>
            <div>
              <h3>Oddělené 4-eyes schvalování (2 nezávislé kroky)</h3>
              <form method="post" action="{_esc(p)}/ocr-faktur/vecne-schvaleni" style="margin-bottom:12px">
                <input type="hidden" name="invoice_id" value="{_esc(sel['invoice_id'])}">
                <input type="hidden" name="step" value="substantive">
                <div class="fgrid">
                  <div><label for="ocr-sub-action">Krok 1: Věcné schválení (např. role 3701)</label>
                    <select id="ocr-sub-action" name="action">
                      <option value="substantive_approve">Schválit věcně (ponechá likviditu k uvolnění 1001)</option>
                      <option value="substantive_reject">Zamítnout věcně</option>
                    </select>
                  </div>
                </div>
                <button class="btn" type="submit">Uložit věcné schválení (krok 1)</button>
              </form>
              <form method="post" action="{_esc(p)}/ocr-faktur/likvidita">
                <input type="hidden" name="invoice_id" value="{_esc(sel['invoice_id'])}">
                <input type="hidden" name="step" value="liquidity">
                <div class="fgrid">
                  <div><label for="ocr-liq-action">Krok 2: Uvolnění likvidity (výhradně 1001, jiná osoba než krok 1)</label>
                    <select id="ocr-liq-action" name="action">
                      <option value="liquidity_release">Uvolnit k úhradě a připravit ORG-UOL XML</option>
                      <option value="liquidity_defer">Odložit kvůli cash-flow</option>
                    </select>
                  </div>
                </div>
                <div class="row">
                  <button class="btn" type="submit">Uložit rozhodnutí o likviditě (krok 2)</button>
                  <a class="btn btn-sec" href="{_esc(p)}/ocr-faktur/xml?invoice_id={_esc(quote(str(sel['invoice_id'])))}">Stáhnout ISDOC XML</a>
                </div>
              </form>
              <form method="post" action="{_esc(p)}/ocr-faktur/znovuotevrit" style="margin-top:10px">
                <input type="hidden" name="invoice_id" value="{_esc(sel['invoice_id'])}">
                <input type="hidden" name="step" value="reopen">
                <button class="btn btn-sec" type="submit">Znovu otevřít obě schvalovací osy (1001)</button>
              </form>
            </div>
          </div>
        </div>
        """
    body = f"""
    <div class="card">
      <h2>Přijaté faktury OCR &amp; ADIS brána (M-19)</h2>
      <table>
        <thead><tr><th>ID</th><th>Dodavatel</th><th>Číslo</th><th>Celkem s DPH</th><th>ADIS</th><th>Věcná osa</th><th>Likvidita</th><th>Export</th></tr></thead>
        <tbody>{rows or '<tr><td colspan="8">Žádné faktury</td></tr>'}</tbody>
      </table>
    </div>
    {detail_html}
    """
    return _render_page("M-19 OCR Faktur", "Kontrola IČO/DIČ/ADIS, 4-eyes schvalování a ORG-UOL XML", body, prefix=prefix, profile=profile, flash=flash, flash_kind=flash_kind)


def _handle_ocr_approve(
    raw_body: bytes,
    content_type: str,
    backend: Any,
    profile: Mapping[str, Any],
    prefix: str,
    *,
    forced_step: str | None = None,
) -> tuple[int, str, bytes]:
    if not _is_authenticated_profile(profile):
        return _html_resp(403, _render_ocr_page(backend, profile, prefix, flash="Schvalování faktur vyžaduje přihlášeného uživatele.", flash_kind="err"))

    form, _ = _parse_post_payload(raw_body, content_type)
    invoice_id = (form.get("invoice_id") or "").strip()
    action = (form.get("action") or "").strip().lower()
    step = (forced_step or form.get("step") or "").strip().lower()
    note = (form.get("note") or "").strip()

    if not step:
        if action in {"substantive_approve", "substantive_reject", "schvalit_k_uhrade", "zamitnout", "reject"}:
            step = "substantive"
        elif action in {"liquidity_release", "liquidity_defer", "uvolnit_k_uhrade", "odlozit_kvuli_cashflow"}:
            step = "liquidity"
        elif action in {"reopen", "znovuotevrit"}:
            step = "reopen"
        else:
            return _html_resp(
                400,
                _render_ocr_page(
                    backend,
                    profile,
                    prefix,
                    selected_id=invoice_id,
                    flash="VYHRAZENO_PRO_DVOUSTUPNOVE_SCHVALENI: Jednoklikové kombinované schválení je zakázáno. Proveďte samostatně krok 1 (věcné schválení) a krok 2 (uvolnění likvidity) dvěma odlišnými osobami.",
                    flash_kind="err",
                ),
            )

    row = backend.get_ocr_invoice(invoice_id)
    if row is None:
        return _html_resp(404, _render_ocr_page(backend, profile, prefix, flash=f"Faktura {invoice_id} nenalezena.", flash_kind="err"))

    actor_id = str(profile.get("employee_id") or "").strip()
    if not actor_id:
        return _html_resp(403, _render_ocr_page(backend, profile, prefix, selected_id=invoice_id, flash="Přihlášený účet nemá platné osobní číslo (employee_id) pro audit 4-eyes.", flash_kind="err"))

    now_iso = datetime.now(timezone.utc).isoformat()
    sub_st = str(row.get("substantive_status") or "ceka_na_schvaleni")
    liq_st = str(row.get("liquidity_status") or "ceka_na_schvaleni")
    sub_actor = str(row.get("substantive_actor") or "")
    xml_sha = str(row.get("uol_xml_sha256") or "")
    is_finalized = liq_st.strip().lower() in {"uvolnit_k_uhrade", "schvaleno"}

    def _persist_decision_atomic(
        *,
        decision_id: str,
        step_name: str,
        decision_val: str,
        new_sub_st: str,
        new_liq_st: str,
        new_xml_sha: str,
        new_decisions_ref: str,
        new_sub_actor: str | None = None,
        new_sub_at: str | None = None,
        new_sub_dec_ref: str | None = None,
        new_liq_actor: str | None = None,
        new_liq_at: str | None = None,
        new_liq_dec_ref: str | None = None,
    ) -> None:
        if hasattr(backend, "apply_ocr_decision_atomic"):
            backend.apply_ocr_decision_atomic(
                decision_id=decision_id,
                invoice_id=invoice_id,
                step=step_name,
                decision=decision_val,
                actor_id=actor_id,
                note=note,
                substantive_status=new_sub_st,
                liquidity_status=new_liq_st,
                uol_xml_sha256=new_xml_sha,
                decisions_ref=new_decisions_ref,
                substantive_actor=new_sub_actor,
                substantive_at=new_sub_at,
                substantive_decisions_ref=new_sub_dec_ref,
                liquidity_actor=new_liq_actor,
                liquidity_at=new_liq_at,
                liquidity_decisions_ref=new_liq_dec_ref,
            )
            return
        if hasattr(backend, "record_ocr_decision"):
            backend.record_ocr_decision(
                decision_id=decision_id,
                invoice_id=invoice_id,
                step=step_name,
                decision=decision_val,
                actor_id=actor_id,
                note=note,
            )
        backend.update_ocr_invoice(
            invoice_id,
            substantive_status=new_sub_st,
            liquidity_status=new_liq_st,
            uol_xml_sha256=new_xml_sha,
            decisions_ref=new_decisions_ref,
            substantive_actor=new_sub_actor,
            substantive_at=new_sub_at,
            substantive_decisions_ref=new_sub_dec_ref,
            liquidity_actor=new_liq_actor,
            liquidity_at=new_liq_at,
            liquidity_decisions_ref=new_liq_dec_ref,
        )

    if step == "reopen":
        is_fin_approver = bool(profile.get("is_executive") or actor_id == "1001")
        if not is_fin_approver:
            return _html_resp(
                403,
                _render_ocr_page(
                    backend,
                    profile,
                    prefix,
                    selected_id=invoice_id,
                    flash="OPRAVNENI_ZNUOTEVRENI: Znovu otevřít obě schvalovací osy smí výhradně oprávněný finanční schvalovatel (1001).",
                    flash_kind="err",
                ),
            )
        dec_id = f"DEC-REOPEN-{invoice_id}-{secrets.token_hex(4).upper()}"
        _persist_decision_atomic(
            decision_id=dec_id,
            step_name="znovuotevreni",
            decision_val="znovuotevrit_obe_osy",
            new_sub_st="ceka_na_schvaleni",
            new_liq_st="ceka_na_schvaleni",
            new_xml_sha="",
            new_decisions_ref=dec_id,
            new_sub_actor="",
            new_sub_at="",
            new_sub_dec_ref="",
            new_liq_actor="",
            new_liq_at="",
            new_liq_dec_ref="",
        )
        return _html_resp(
            200,
            _render_ocr_page(
                backend,
                profile,
                prefix,
                selected_id=invoice_id,
                flash=f"Faktura {invoice_id} byla znovu otevřena osobou {actor_id} — obě osy (věcná i likvidita) byly vynulovány ({dec_id}).",
            ),
        )

    if is_finalized:
        return _html_resp(
            409,
            _render_ocr_page(
                backend,
                profile,
                prefix,
                selected_id=invoice_id,
                flash=(
                    f"FAKTURA_UZAVRENA: Faktura {invoice_id} již byla finančně uvolněna ({liq_st}) a je uzavřená. "
                    "Jakákoli změna vyžaduje explicitní znovuotevření obou os (/ocr-faktur/znovuotevrit)."
                ),
                flash_kind="err",
            ),
        )

    if step == "substantive":
        if profile.get("is_partner"):
            return _html_resp(403, _render_ocr_page(backend, profile, prefix, selected_id=invoice_id, flash="Externí partner nesmí věcně schvalovat faktury.", flash_kind="err"))
        if action in {"substantive_reject", "zamitnout", "reject"}:
            decision = "zamitnout"
            new_sub_st = "zamitnuto"
        elif action in {"substantive_approve", "schvalit_k_uhrade", ""}:
            decision = "schvalit_k_uhrade"
            new_sub_st = "schvalit_k_uhrade"
        else:
            return _html_resp(400, _render_ocr_page(backend, profile, prefix, selected_id=invoice_id, flash=f"Neplatná akce věcného schválení: {action}", flash_kind="err"))

        dec_id = f"DEC-SUB-{invoice_id}-{secrets.token_hex(4).upper()}"
        # Věcné schválení NIKDY automaticky neuvolní likviditu (krok 2 zůstává nevyřízený!).
        new_liq_st = "zamitnuto" if new_sub_st == "zamitnuto" else ("ceka_na_schvaleni" if liq_st in ("", "ceka_na_schvaleni", "zamitnuto") else liq_st)
        _persist_decision_atomic(
            decision_id=dec_id,
            step_name="vecne_schvaleni",
            decision_val=decision,
            new_sub_st=new_sub_st,
            new_liq_st=new_liq_st,
            new_xml_sha="" if new_sub_st == "zamitnuto" else xml_sha,
            new_decisions_ref=dec_id,
            new_sub_actor=actor_id,
            new_sub_at=now_iso,
            new_sub_dec_ref=dec_id,
        )
        return _html_resp(
            200,
            _render_ocr_page(
                backend,
                profile,
                prefix,
                selected_id=invoice_id,
                flash=f"Krok 1 (věcné schválení) uložen osobou {actor_id}: {new_sub_st} (Decisions {dec_id}). Likvidita zůstává: {new_liq_st}.",
            ),
        )

    if step == "liquidity":
        is_fin_approver = bool(profile.get("is_executive") or actor_id == "1001")
        if not is_fin_approver:
            return _html_resp(
                403,
                _render_ocr_page(
                    backend,
                    profile,
                    prefix,
                    selected_id=invoice_id,
                    flash="OPRAVNENI_LIKVIDITA: Uvolnit nebo odložit likviditu smí výhradně oprávněný finanční schvalovatel (1001).",
                    flash_kind="err",
                ),
            )
        if sub_st != "schvalit_k_uhrade" or not sub_actor:
            return _html_resp(
                422,
                _render_ocr_page(
                    backend,
                    profile,
                    prefix,
                    selected_id=invoice_id,
                    flash="CHYBI_VECNE_SCHVALENI: Před uvolněním likvidity musí být faktura nejprve věcně schválena (krok 1).",
                    flash_kind="err",
                ),
            )
        if sub_actor == actor_id:
            return _html_resp(
                403,
                _render_ocr_page(
                    backend,
                    profile,
                    prefix,
                    selected_id=invoice_id,
                    flash=f"PORUSENI_CTYR_OCI: Osoba {actor_id} již provedla věcné schválení a nemůže sama uvolnit likviditu téže faktury.",
                    flash_kind="err",
                ),
            )
        if action in {"liquidity_defer", "odlozit_kvuli_cashflow", "defer"}:
            decision = "odlozit_kvuli_cashflow"
            new_liq_st = "odlozit_kvuli_cashflow"
            new_xml_sha = xml_sha
        elif action in {"liquidity_release", "uvolnit_k_uhrade", ""}:
            decision = "uvolnit_k_uhrade"
            new_liq_st = "uvolnit_k_uhrade"
            try:
                _xml_bytes, new_xml_sha = _export_invoice_xml_from_row(row)
            except ValueError as exc:
                return _html_resp(
                    422,
                    _render_ocr_page(backend, profile, prefix, selected_id=invoice_id, flash=str(exc), flash_kind="err"),
                )
        else:
            return _html_resp(400, _render_ocr_page(backend, profile, prefix, selected_id=invoice_id, flash=f"Neplatná akce likvidity: {action}", flash_kind="err"))

        dec_id = f"DEC-LIQ-{invoice_id}-{secrets.token_hex(4).upper()}"
        _persist_decision_atomic(
            decision_id=dec_id,
            step_name="schvaleni_likvidity",
            decision_val=decision,
            new_sub_st=sub_st,
            new_liq_st=new_liq_st,
            new_xml_sha=new_xml_sha,
            new_decisions_ref=dec_id,
            new_liq_actor=actor_id,
            new_liq_at=now_iso,
            new_liq_dec_ref=dec_id,
        )
        return _html_resp(
            200,
            _render_ocr_page(
                backend,
                profile,
                prefix,
                selected_id=invoice_id,
                flash=f"Krok 2 (likvidita) uložen osobou {actor_id}: {new_liq_st} (Decisions {dec_id}, věcně schválil {sub_actor}).",
            ),
        )

    return _html_resp(400, _render_ocr_page(backend, profile, prefix, selected_id=invoice_id, flash=f"Neznámý krok schvalování: {step}", flash_kind="err"))


def _handle_ocr_xml(query: Mapping[str, list[str]], backend: Any) -> tuple[int, str, bytes]:
    req_id = (query.get("invoice_id") or query.get("id") or [""])[0].strip()
    if not req_id:
        return _json_resp(404, {"ok": False, "error": "Chybí identifikátor faktury (invoice_id)."})
    row = backend.get_ocr_invoice(req_id)
    if row is None:
        return _json_resp(404, {"ok": False, "error": f"Faktura '{req_id}' nebyla nalezena."})
    try:
        xml_bytes, _sha = _export_invoice_xml_from_row(row)
    except ValueError as exc:
        return _json_resp(422, {"ok": False, "error_code": "NEUPLNA_DATA_FAKTURY", "error": str(exc)})
    return (200, "application/xml; charset=utf-8", xml_bytes)


# =============================================================================
# M-20: Cash-flow 13 týdnů & 4-osé sledování spisů (/cashflow, /cashflow/osa)
# =============================================================================

def _build_tracker_from_rows(rows: list[dict[str, Any]]) -> m20.FourAxisCaseTracker:
    tracker = m20.FourAxisCaseTracker()
    for r in rows:
        tracker.register_case(
            case_id=r["spis_id"],
            client_name=r["klient_nazev"],
            contract_value_czk=r["contract_value_czk"],
            obchodni=r["obchodni"],
            technicka=r["technicka"],
            fakturacni=r["fakturacni"],
            revizni_zarucni=r["revizni_zarucni"],
            billed_amount_czk=r["billed_amount_czk"],
        )
    return tracker


def _is_truthy_flag(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float, Decimal)):
        return bool(val)
    return str(val or "").strip().lower() in {"1", "true", "ano", "yes", "paid", "uhrazeno", "zaplaceno", "prepaid"}


def _is_invoice_already_paid(row: Mapping[str, Any], payload: Mapping[str, Any]) -> tuple[bool, str | None]:
    """Rozpozná již uhrazený doklad (předem nebo bankovně), který nesmí vstupovat jako budoucí odtok."""
    paid_at_raw = (
        row.get("paid_at")
        or row.get("datum_uhrady")
        or payload.get("paid_at")
        or payload.get("datum_uhrady")
        or payload.get("payment_date")
    )
    if paid_at_raw not in (None, ""):
        return True, str(paid_at_raw).strip()[:10]
    for flag_key in ("uhrazeno", "is_paid", "paid", "prepaid", "uhrazeno_predem"):
        if _is_truthy_flag(row.get(flag_key)) or _is_truthy_flag(payload.get(flag_key)):
            return True, None
    for st_key in ("payment_status", "stav_uhrady", "stav", "status", "substantive_status", "liquidity_status"):
        val = str(row.get(st_key) or payload.get(st_key) or "").strip().lower()
        if val in m20.PAID_PAYMENT_STATUSES:
            return True, None
    return False, None


def _extract_fx_rate_czk(row: Mapping[str, Any], payload: Mapping[str, Any], currency: str) -> Decimal | None:
    """Vyčte směnný kurz na CZK z řádku DB, `payload_json` nebo ČNB helperu."""
    cur = m20._normalize_currency(currency)
    if cur == "CZK":
        return Decimal("1")
    nested_fx = payload.get("fx") if isinstance(payload.get("fx"), Mapping) else {}
    for src in (row, payload, nested_fx):
        for key in ("fx_rate_czk", "fx_rate", "kurz_czk", "kurz", "exchange_rate", "cnb_rate"):
            raw = src.get(key)
            if raw not in (None, ""):
                try:
                    rate = Decimal(str(raw).strip().replace(",", "."))
                    if rate.is_finite() and rate > Decimal("0"):
                        return rate
                except (InvalidOperation, ValueError):
                    continue
    fx_date = str(payload.get("tax_date") or payload.get("duzp") or payload.get("issue_date") or "").strip() or None
    try:
        fx_info = m19.convert_amount_to_czk(Decimal("1.00"), cur, fx_date=fx_date, allow_live_fx=False)
        if fx_info.get("ok") and fx_info.get("fx_rate") is not None:
            rate = Decimal(str(fx_info["fx_rate"]))
            if rate.is_finite() and rate > Decimal("0"):
                return rate
    except Exception:
        pass
    return None


def _build_live_cashflow_prediction(backend: Any) -> dict[str, Any]:
    """Sestaví 13týdenní predikci cash-flow výhradně ze skutečných účetních dat v DB (žádná demo sada)."""
    try:
        bal_info = backend.get_latest_accounting_balance() if hasattr(backend, "get_latest_accounting_balance") else {"verified_snapshot": None, "last_data_at": None}
    except Exception as exc:
        return {
            "available": False,
            "reason": f"Výhled nedostupný — výpadek účetního zdroje ({exc})",
            "last_data_at": None,
            "prediction": None,
            "as_of": None,
        }

    snap = bal_info.get("verified_snapshot")
    last_data_at = bal_info.get("last_data_at")
    if not snap:
        return {
            "available": False,
            "reason": "Výhled nedostupný — chybí účetní zůstatek",
            "last_data_at": last_data_at,
            "prediction": None,
            "as_of": None,
        }

    try:
        issued_rows = backend.list_issued_invoices() if hasattr(backend, "list_issued_invoices") else []
        received_rows = backend.list_ocr_invoices()
    except Exception as exc:
        return {
            "available": False,
            "reason": f"Výhled nedostupný — chyba načtení faktur ({exc})",
            "last_data_at": last_data_at or snap.get("as_of"),
            "prediction": None,
            "as_of": snap.get("as_of"),
        }

    as_of_raw = str(snap.get("as_of") or date.today().isoformat())
    try:
        horizon_start = date.fromisoformat(as_of_raw[:10])
    except ValueError:
        horizon_start = date.today()

    issued_objs: list[m20.IssuedInvoice] = []
    for r in issued_rows:
        st = str(r.get("status") or "vystavena")
        if st not in m20.ALLOWED_ISSUED_INVOICE_STATUSES:
            st = "vystavena"
        iss_cur = m20._normalize_currency(str(r.get("currency") or r.get("mena") or "CZK"))
        iss_rate = _extract_fx_rate_czk(r, {}, iss_cur) if iss_cur != "CZK" else None
        iss_paid, iss_paid_at = _is_invoice_already_paid(r, {})
        if iss_cur != "CZK" and iss_rate is None:
            return {
                "available": False,
                "reason": f"Výhled nedostupný — chybí směnný kurz pro vydanou fakturu {r.get('invoice_id')} ({iss_cur})",
                "last_data_at": as_of_raw,
                "prediction": None,
                "as_of": as_of_raw,
            }
        issued_objs.append(
            m20.IssuedInvoice(
                invoice_id=str(r["invoice_id"]),
                case_id=str(r.get("spis_id") or "POL-2026-00001"),
                client_name=str(r.get("client_name") or ""),
                due_date=date.fromisoformat(str(r["due_date"])[:10]),
                amount_czk=Decimal(str(r["amount_czk"])),
                paid_czk=Decimal(str(r.get("paid_czk") or "0.00")),
                status=st,
                currency=iss_cur,
                fx_rate_czk=iss_rate,
                paid_at=iss_paid_at,
                is_paid=iss_paid,
            )
        )

    received_objs: list[m20.ReceivedInvoice] = []
    for r in received_rows:
        payload = _parse_payload_json(r)
        is_paid, paid_at_str = _is_invoice_already_paid(r, payload)
        if is_paid:
            # Již uhrazený doklad (např. uhrazeno předem / paid_at / payment_status=PAID) nikdy není budoucí výdaj.
            continue
        due_s = str(payload.get("due_date") or payload.get("datum_splatnosti") or "").strip()
        if not due_s:
            continue
        try:
            due_d = date.fromisoformat(due_s[:10])
        except ValueError:
            continue
        sub_st = str(r.get("substantive_status") or "ceka_na_schvaleni")
        liq_st = str(r.get("liquidity_status") or "ceka_na_schvaleni")
        if sub_st == "zamitnuto" or liq_st == "zamitnuto":
            appr = "zamitnuto"
        elif liq_st == "odlozit_kvuli_cashflow":
            appr = "odlozit_kvuli_cashflow"
        elif sub_st == "schvalit_k_uhrade" and liq_st in {"uvolnit_k_uhrade", "schvaleno"}:
            appr = "schvalit_k_uhrade"
        else:
            appr = "ceka_na_schvaleni"

        currency = m20._normalize_currency(
            str(r.get("currency") or r.get("mena") or payload.get("currency") or payload.get("mena") or "CZK")
        )
        raw_amount = Decimal(
            str(r.get("celkem_s_dph") if r.get("celkem_s_dph") not in (None, "") else payload.get("total_with_vat") or "0.00")
        )
        raw_paid = Decimal(str(r.get("paid_czk") or payload.get("paid_czk") or payload.get("uhrazeno_czk") or "0.00"))
        if currency == "CZK":
            amount_czk = raw_amount
            fx_rate = None
        else:
            fx_rate = _extract_fx_rate_czk(r, payload, currency)
            explicit_czk = r.get("amount_czk") or payload.get("amount_czk") or payload.get("celkem_s_dph_czk")
            if fx_rate is not None:
                amount_czk = (raw_amount * fx_rate).quantize(Decimal("0.01"))
            elif explicit_czk not in (None, ""):
                amount_czk = Decimal(str(explicit_czk)).quantize(Decimal("0.01"))
            else:
                return {
                    "available": False,
                    "reason": f"Výhled nedostupný — chybí směnný kurz (fx_rate_czk) pro přijatou fakturu {r.get('invoice_id')} v měně {currency}",
                    "last_data_at": as_of_raw,
                    "prediction": None,
                    "as_of": as_of_raw,
                }

        received_objs.append(
            m20.ReceivedInvoice(
                invoice_id=str(r["invoice_id"]),
                supplier_name=str(r.get("dodavatel_nazev") or ""),
                due_date=due_d,
                amount_czk=amount_czk,
                paid_czk=raw_paid,
                approval_status=appr,
                currency=currency,
                fx_rate_czk=fx_rate,
                original_amount=raw_amount if currency != "CZK" else None,
                paid_at=paid_at_str,
                is_paid=False,
            )
        )

    dataset = m20.CashFlowDataset(
        opening_balance_czk=Decimal(str(snap["balance_czk"])),
        min_reserve_czk=Decimal(str(snap.get("min_reserve_czk") or m20.DEFAULT_MIN_RESERVE_CZK)),
        issued_invoices=tuple(issued_objs),
        received_invoices=tuple(received_objs),
    )
    prediction = m20.CashFlow13WeekPredictor(dataset).predict(horizon_start=horizon_start)
    return {
        "available": True,
        "reason": "",
        "last_data_at": as_of_raw,
        "source_name": str(snap.get("source_name") or "ucto"),
        "account_snapshots": list(bal_info.get("account_snapshots") or [snap]),
        "prediction": prediction,
        "as_of": as_of_raw,
    }


def _render_cashflow_page(
    backend: Any,
    profile: Mapping[str, Any],
    prefix: str,
    query: Mapping[str, list[str]] | None = None,
    *,
    flash: str = "",
    flash_kind: str = "ok",
) -> str:
    p = prefix.rstrip("/")
    q = query or {}
    rows = backend.list_four_axis_cases()
    tracker = _build_tracker_from_rows(rows)
    leak = tracker.find_unbilled_completed_cases()

    f_obch = (q.get("obchodni") or [""])[0].strip()
    f_tech = (q.get("technicka") or [""])[0].strip()
    f_fakt = (q.get("fakturacni") or [""])[0].strip()
    f_rev = (q.get("revizni_zarucni") or [""])[0].strip()
    filtered = tracker.filter_cases(
        obchodni=f_obch or None,
        technicka=f_tech or None,
        fakturacni=f_fakt or None,
        revizni_zarucni=f_rev or None,
    )

    cf_state = _build_live_cashflow_prediction(backend)
    if cf_state["available"] and cf_state["prediction"] is not None:
        prediction = cf_state["prediction"]
        svg_chart = m20.render_cashflow_svg(prediction, width=960, height=290)
        base_weeks = prediction.scenarios["zakladni"].weeks
        week_rows = "".join(
            f"<tr><td>{_esc(w.week_label)} ({_esc(w.week_start.isoformat())} – {_esc(w.week_end.isoformat())})</td>"
            f"<td>{_esc(w.total_inflow_czk)} Kč</td>"
            f"<td>{_esc(w.total_outflow_czk)} Kč</td>"
            f"<td><strong>{_esc(w.closing_balance_czk)} Kč</strong></td></tr>"
            for w in base_weeks
        )
        account_snapshots = cf_state.get("account_snapshots") or []
        accounts_html = ""
        if account_snapshots:
            acc_rows = []
            for acc in account_snapshots:
                label, mode_desc = _describe_balance_source(str(acc.get("source_name") or "ucto"))
                bal_str = str(Decimal(str(acc.get("balance_czk") or "0.00")).quantize(Decimal("0.01")))
                acc_rows.append(
                    f"<tr><td>{_esc(label)}<br><small><code>{_esc(acc.get('source_name'))}</code></small></td>"
                    f"<td><strong>{_esc(bal_str)} Kč</strong></td>"
                    f"<td><code>{_esc(acc.get('as_of'))}</code></td>"
                    f"<td>{_esc(mode_desc)}</td></tr>"
                )
            accounts_html = (
                "<h3>Rozpis bankovních účtů</h3>"
                "<table><thead><tr><th>Účet / Zdroj</th><th>Zůstatek</th><th>Stav k</th><th>Režim ověření</th></tr></thead>"
                f"<tbody>{''.join(acc_rows)}</tbody></table>"
            )
        cf_card_body = (
            f"<p>Zdroj: <code>{_esc(cf_state.get('source_name'))}</code> · Stav dat k: <code>{_esc(cf_state.get('as_of'))}</code></p>"
            f"<p>Počáteční hotovost: <strong>{_esc(prediction.opening_balance_czk)} Kč</strong> · "
            f"Minimální rezerva: <strong>{_esc(prediction.min_reserve_czk)} Kč</strong> · "
            f"Nevyfakturováno po dokončení: <strong>{_esc(leak.unbilled_completed_total_czk)} Kč</strong> ({_esc(len(leak.findings))} spisů)</p>"
            f"{accounts_html}"
            f"<div style=\"overflow-x:auto\">{svg_chart}</div>"
            f"<table><thead><tr><th>Týden</th><th>Příjmy (základní)</th><th>Výdaje (základní)</th><th>Konečný zůstatek</th></tr></thead>"
            f"<tbody>{week_rows}</tbody></table>"
        )
    else:
        last_ts = str(cf_state.get("last_data_at") or "dosud nebyla načtena")
        cf_card_body = (
            f"<div class=\"alert alert-err\"><strong>{_esc(cf_state['reason'])}</strong></div>"
            f"<p>Poslední dostupná data: <code>{_esc(last_ts)}</code> · "
            f"Nevyfakturováno po dokončení: <strong>{_esc(leak.unbilled_completed_total_czk)} Kč</strong> ({_esc(len(leak.findings))} spisů)</p>"
        )

    unbilled_ids = {f.case.case_id for f in leak.findings}
    case_trs = "".join(
        f"<tr><td><code>{_esc(c.case_id)}</code>{' <span class=\"badge badge-err\">NEVYFAKTUROVÁNO!</span>' if c.case_id in unbilled_ids else ''}</td>"
        f"<td>{_esc(c.client_name)}</td>"
        f"<td><code>{_esc(c.axes['obchodni'])}</code></td>"
        f"<td><code>{_esc(c.axes['technicka'])}</code></td>"
        f"<td><code>{_esc(c.axes['fakturacni'])}</code></td>"
        f"<td><code>{_esc(c.axes['revizni_zarucni'])}</code></td>"
        f"<td>{_esc(c.billed_amount_czk)} / {_esc(c.contract_value_czk)} Kč</td></tr>"
        for c in filtered
    )
    spis_opts = "".join(f"<option value=\"{_esc(r['spis_id'])}\">{_esc(r['spis_id'])} — {_esc(r['klient_nazev'])}</option>" for r in rows)
    body = f"""
    <div class="card">
      <h2>13týdenní predikce cash-flow (M-20)</h2>
      {cf_card_body}
    </div>
    <div class="card">
      <h2>4-osé sledování spisů (filtr &amp; aktualizace osy)</h2>
      <form method="get" action="{_esc(p)}/cashflow" class="row" style="margin-bottom:12px">
        <select name="technicka" style="max-width:220px">
          <option value="">Technická osa (vše)</option>
          <option value="dokonceno_technicky"{' selected' if f_tech == 'dokonceno_technicky' else ''}>dokonceno_technicky</option>
          <option value="v_realizaci"{' selected' if f_tech == 'v_realizaci' else ''}>v_realizaci</option>
        </select>
        <select name="fakturacni" style="max-width:220px">
          <option value="">Fakturační osa (vše)</option>
          <option value="nefakturovano"{' selected' if f_fakt == 'nefakturovano' else ''}>nefakturovano</option>
          <option value="vyfakturovano"{' selected' if f_fakt == 'vyfakturovano' else ''}>vyfakturovano</option>
        </select>
        <button class="btn btn-sec" type="submit">Filtrovat</button>
      </form>
      <table>
        <thead><tr><th>Spis</th><th>Klient</th><th>Obchodní</th><th>Technická</th><th>Fakturační</th><th>Revizní</th><th>Fakturováno / Smlouva</th></tr></thead>
        <tbody>{case_trs or '<tr><td colspan="7">Žádné spisy neodpovídají filtru</td></tr>'}</tbody>
      </table>
    </div>
    <div class="card">
      <h2>Změnit stav vybrané osy spisu</h2>
      <form method="post" action="{_esc(p)}/cashflow/osa">
        <div class="fgrid">
          <div><label for="cf-spis-id">Spis</label><select id="cf-spis-id" name="spis_id">{spis_opts}</select></div>
          <div><label for="cf-axis">Osa</label><select id="cf-axis" name="axis"><option value="fakturacni">fakturacni</option><option value="technicka">technicka</option><option value="obchodni">obchodni</option><option value="revizni_zarucni">revizni_zarucni</option></select></div>
          <div><label for="cf-new-state">Nový stav</label><input id="cf-new-state" name="new_state" value="vyfakturovano" required></div>
          <div><label for="cf-billed-czk">Vyfakturovaná částka (Kč)</label><input id="cf-billed-czk" name="billed_amount_czk" value="148500.00"></div>
        </div>
        <button class="btn" type="submit">Aktualizovat osu v PostgreSQL</button>
      </form>
    </div>
    """
    return _render_page("M-20 Cash-flow & 4 osy", "Predikce likvidity a kontrola úniku tržeb", body, prefix=prefix, profile=profile, flash=flash, flash_kind=flash_kind)


def _handle_cashflow_osa(
    raw_body: bytes, content_type: str, backend: Any, profile: Mapping[str, Any], prefix: str
) -> tuple[int, str, bytes]:
    form, _ = _parse_post_payload(raw_body, content_type)
    spis_id = (form.get("spis_id") or "").strip().upper()
    axis = (form.get("axis") or "fakturacni").strip()
    new_state = (form.get("new_state") or "").strip()
    billed_raw = (form.get("billed_amount_czk") or "").strip()
    try:
        rows = backend.list_four_axis_cases()
        tracker = _build_tracker_from_rows(rows)
        billed_val = Decimal(billed_raw) if billed_raw else None
        tracker.update_axis(spis_id, axis, new_state, billed_amount_czk=billed_val)
        backend.update_four_axis_case(spis_id, axis=axis, new_state=new_state, billed_amount_czk=billed_val)
        return _html_resp(200, _render_cashflow_page(backend, profile, prefix, flash=f"Osa {axis} u spisu {spis_id} změněna na {new_state}."))
    except (ValueError, KeyError, InvalidOperation) as exc:
        return _html_resp(400, _render_cashflow_page(backend, profile, prefix, flash=str(exc), flash_kind="err"))


# =============================================================================
# M-21: Verzovaný BOM & CE pas rozváděče (/bom, /bom/revize, /bom/pas-ce.pdf)
# =============================================================================

def _bom_components_from_row(row: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw_comps = row.get("components") or []
    if isinstance(raw_comps, str) and raw_comps.strip():
        try:
            raw_comps = json.loads(raw_comps)
        except json.JSONDecodeError:
            raw_comps = []
    items: list[dict[str, Any]] = []
    for c in (raw_comps if isinstance(raw_comps, list) else []):
        if not isinstance(c, Mapping):
            continue
        sku = str(c.get("sku") or "").strip()
        if not sku:
            continue
        qty = c.get("qty") if c.get("qty") is not None else c.get("quantity", 1)
        items.append({
            "sku": sku,
            "name": str(c.get("name") or sku).strip(),
            "designation": str(c.get("designation") or sku).strip(),
            "manufacturer": str(c.get("manufacturer") or "").strip(),
            "unit": str(c.get("unit") or "ks").strip() or "ks",
            "quantity": qty,
            "unit_cost_czk": c.get("unit_cost_czk") if c.get("unit_cost_czk") is not None else "0.00",
            "power_loss_w": c.get("power_loss_w") if c.get("power_loss_w") is not None else "0.00",
        })
    return items


def _hydrate_bom_service(versions: list[dict[str, Any]]) -> m21.VersionedBomService:
    """Hydratuje `VersionedBomService` výhradně ze skutečných uložených dat kusovníku v DB (NIKDY z demo katalogu!)."""
    wh = m21.Main101Warehouse(m21.CENTRAL_WAREHOUSE_CODE)
    svc = m21.VersionedBomService(wh)
    if not versions:
        return svc
    ordered = sorted(versions, key=lambda r: int(r.get("version_no") or 1))
    # Zaregistrovat pouze skutečné komponenty z DB řádků tohoto BOM (bez ukázkového katalogu).
    for vx in ordered:
        for it in _bom_components_from_row(vx):
            wh.register_item(
                sku=it["sku"],
                name=it["name"],
                unit=it["unit"],
                on_hand_qty=Decimal("100"),
                unit_cost_czk=it["unit_cost_czk"],
                designation=it["designation"],
                manufacturer=it["manufacturer"],
                power_loss_w=it["power_loss_w"],
            )
    v1 = ordered[0]
    svc.create_bom_v1(
        bom_id=v1["bom_id"],
        case_id=v1["spis_id"],
        switchboard_serial=v1["switchboard_sn"],
        type_designation=str(v1.get("type_designation") or f"ROZVADEC-{v1['switchboard_sn']}"),
        items=_bom_components_from_row(v1),
        author_pid=3401,
        change_reason=v1["change_reason"],
        created_at=str(v1.get("created_at") or "") or None,
    )
    for vx in ordered[1:]:
        svc.create_next_version(
            bom_id=vx["bom_id"],
            items=_bom_components_from_row(vx),
            author_pid=3401,
            change_reason=vx["change_reason"],
            created_at=str(vx.get("created_at") or "") or None,
        )
    return svc


def _render_bom_page(
    backend: Any, profile: Mapping[str, Any], prefix: str, *, flash: str = "", flash_kind: str = "ok"
) -> str:
    p = prefix.rstrip("/")
    versions = backend.list_bom_versions()
    ver_rows = "".join(
        f"<tr><td><code>{_esc(v['bom_id'])}</code></td>"
        f"<td><strong>v{_esc(v['version_no'])}</strong></td>"
        f"<td><code>{_esc(v['spis_id'])}</code></td>"
        f"<td><code>{_esc(v['switchboard_sn'])}</code></td>"
        f"<td>{_esc(v['change_reason'])}</td>"
        f"<td>{_esc(v['total_cost_czk'])} Kč</td>"
        f"<td><code>{_esc(str(v['snapshot_sha256'])[:16])}…</code></td>"
        f"<td><a class='btn btn-sec' href='{_esc(p)}/bom/pas-ce.pdf?bom_id={_esc(quote(str(v['bom_id'])))}&version_no={_esc(v['version_no'])}'>CE pas PDF</a></td></tr>"
        for v in versions
    )
    latest_bom_id = versions[-1]["bom_id"] if versions else "BOM-2026-021"
    body = f"""
    <div class="card">
      <h2>Verzovaný kusovník rozváděčů (M-21)</h2>
      <table>
        <thead><tr><th>BOM ID</th><th>Verze</th><th>Spis</th><th>Rozváděč</th><th>Důvod změny</th><th>Cena</th><th>Snapshot SHA-256</th><th>Pas CE</th></tr></thead>
        <tbody>{ver_rows or '<tr><td colspan="8">Žádné BOM verze</td></tr>'}</tbody>
      </table>
    </div>
    <div class="card">
      <h2>Vytvořit novou revizi BOM (vN → vN+1)</h2>
      <form method="post" action="{_esc(p)}/bom/revize">
        <div class="fgrid">
          <div><label>BOM ID</label><input name="bom_id" value="{_esc(latest_bom_id)}" required></div>
          <div><label>Upravit SKU</label><input name="sku" value="JISTIC-B16-1P" required></div>
          <div><label>Nový počet (ks)</label><input name="qty" value="14" required></div>
          <div style="grid-column:1 / -1"><label>Důvod revize</label><input name="change_reason" value="Doplnění 2 jističů B16 pro rezervní okruhy" required></div>
        </div>
        <button class="btn" type="submit">Vytvořit novou neměnnou revizi BOM</button>
      </form>
    </div>
    """
    return _render_page("M-21 Verzovaný BOM & CE", "Neměnné revize kusovníku a pas rozváděče CE", body, prefix=prefix, profile=profile, flash=flash, flash_kind=flash_kind)


def _handle_bom_revize(
    raw_body: bytes, content_type: str, backend: Any, profile: Mapping[str, Any], prefix: str
) -> tuple[int, str, bytes]:
    form, _ = _parse_post_payload(raw_body, content_type)
    bom_id = (form.get("bom_id") or "BOM-2026-021").strip().upper()
    sku = (form.get("sku") or "JISTIC-B16-1P").strip().upper()
    qty_raw = (form.get("qty") or "14").strip()
    reason = (form.get("change_reason") or "Revize kusovníku přes portál").strip()

    versions = backend.list_bom_versions(bom_id)
    if not versions:
        return _html_resp(404, _render_bom_page(backend, profile, prefix, flash=f"BOM {bom_id} nenalezen.", flash_kind="err"))
    try:
        svc = _hydrate_bom_service(versions)
        rev = svc.revise_bom(
            bom_id=bom_id,
            author_pid=3401,
            change_reason=reason,
            update_quantities={sku: qty_raw},
        )
        next_no = int(versions[-1]["version_no"]) + 1
        ce = svc.generate_ce_passport_pdf(bom_id=bom_id, version_label=rev["version_label"])
        components = [
            {"sku": it["sku"], "name": it.get("name") or it["sku"], "qty": float(it["quantity"]), "unit_cost_czk": float(it["unit_cost_czk"])}
            for it in rev["items"]
        ]
        backend.save_bom_version({
            "bom_id": bom_id,
            "version_no": next_no,
            "spis_id": versions[-1]["spis_id"],
            "switchboard_sn": versions[-1]["switchboard_sn"],
            "change_reason": reason,
            "total_cost_czk": rev["cost_summary"]["total_cost_czk"],
            "snapshot_sha256": rev["immutable_snapshot_sha256"],
            "components": components,
            "ce_passport_sha256": ce["passport_sha256"],
        })
        return _html_resp(200, _render_bom_page(backend, profile, prefix, flash=f"Vytvořena revize {bom_id} v{next_no} (SHA {rev['immutable_snapshot_sha256'][:12]}…)."))
    except (m21.BomProblem, ValueError) as exc:
        status = exc.status if isinstance(exc, m21.BomProblem) else 400
        return _html_resp(status, _render_bom_page(backend, profile, prefix, flash=str(exc), flash_kind="err"))


def _handle_bom_ce_pdf(query: Mapping[str, list[str]], backend: Any) -> tuple[int, str, bytes]:
    bom_id = (query.get("bom_id") or query.get("id") or [""])[0].strip()
    if not bom_id:
        return _json_resp(404, {"ok": False, "error_code": "KUSOVNIK_NENALEZEN", "error": "Chybí identifikátor kusovníku (bom_id)."})
    versions = backend.list_bom_versions(bom_id)
    if not versions:
        return _json_resp(404, {"ok": False, "error_code": "KUSOVNIK_NENALEZEN", "error": f"Kusovník '{bom_id}' nebyl nalezen."})
    ordered = sorted(versions, key=lambda r: int(r.get("version_no") or 1))
    ver_no_raw = (query.get("version_no") or [""])[0].strip()
    ver_label: str | None = None
    if ver_no_raw:
        if not ver_no_raw.isdigit():
            return _json_resp(404, {"ok": False, "error_code": "VERZE_NENALEZENA", "error": f"Neplatné číslo verze '{ver_no_raw}'."})
        req_ver_no = int(ver_no_raw)
        match_idx = next((idx for idx, row in enumerate(ordered, 1) if int(row.get("version_no") or 0) == req_ver_no), None)
        if match_idx is None:
            return _json_resp(404, {"ok": False, "error_code": "VERZE_NENALEZENA", "error": f"Verze v{req_ver_no} kusovníku '{bom_id}' nebyla nalezena."})
        ver_label = f"v{match_idx}"
    svc = _hydrate_bom_service(ordered)
    res = svc.generate_ce_passport_pdf(bom_id=ordered[0]["bom_id"], version_label=ver_label)
    return (200, "application/pdf", res["pdf_bytes"])


# =============================================================================
# M-22: Školení, ConfBridge 8000, Scriberr .vtt & Waitlist FIFO (/skoleni, ...)
# =============================================================================

_SAMPLE_TRANSCRIPT_SEGMENTS: tuple[dict[str, Any], ...] = (
    {"start_s": 0.0, "end_s": 4.2, "speaker": "SPEAKER_00", "text": "Vítejte na praktickém školení měření a revizí Polarita."},
    {"start_s": 4.5, "end_s": 9.8, "speaker": "SPEAKER_00", "text": "Před každým měřením zkontrolujeme platnost kalibračního listu měřidla."},
    {"start_s": 10.1, "end_s": 15.0, "speaker": "SPEAKER_01", "text": "Protokol z dílny S4 má devět povinných bodů a zámek štítků."},
)


def _render_skoleni_page(
    backend: Any,
    profile: Mapping[str, Any],
    prefix: str,
    *,
    flash: str = "",
    flash_kind: str = "ok",
    conflict_confirm: Mapping[str, Any] | None = None,
) -> str:
    p = prefix.rstrip("/")
    active_terms = backend.list_exam_terms(active_only=True)
    all_terms = backend.list_exam_terms(active_only=False)
    entries = backend.list_waitlist()
    dialplan = m22.render_confbridge_dialplan(room="8000")

    term_manifest_map: dict[str, list[str]] = {}
    term_option_parts: list[str] = []
    for t in active_terms:
        t_tid = str(t["term_id"])
        t_code = str(t["term_code"])
        t_ver = str(t.get("term_version") or terminy_sluzba.compute_exam_term_version(t))
        term_manifest_map[t_code] = [t_tid, t_ver]
        term_option_parts.append(
            f"<option value='{_esc(t_code)}' data-term-id='{_esc(t_tid)}' data-term-version='{_esc(t_ver)}'>"
            f"{_esc(t_code)} — {_esc(t['course_code'])} · {_esc(t['exam_date'])} {_esc(t['start_time'])} "
            f"({int(t.get('confirmed_count') or 0)}/{int(t.get('capacity') or 12)} obsazeno, místnost: {_esc(t.get('room') or DEFAULT_EXAM_ROOM)})"
            f"</option>"
        )
    term_options = "".join(term_option_parts)
    if not term_options:
        term_options = "<option value=''>Žádné aktivní termíny 2027</option>"
    term_manifest_json = json.dumps(term_manifest_map, ensure_ascii=False, separators=(",", ":"))

    manage_options = "".join(
        f"<option value='{_esc(t['term_id'])}'>"
        f"{_esc(t['term_id'])} ({_esc(t['term_code'])}) · {_esc(t['exam_date'])} {_esc(t['start_time'])} [{_esc(t['status'])}]"
        f"</option>"
        for t in all_terms
    )

    course_options = (
        "<option value=''>Automaticky dle zvoleného kódu termínu</option>"
        + "".join(
            f"<option value='{_esc(cc)}'>{_esc(cc)} — {_esc(meta['course_name'])}</option>"
            for cc, meta in EXAM_COURSE_CATALOG.items()
        )
    )

    term_rows = "".join(
        f"<tr>"
        f"<td><code>{_esc(t['term_id'])}</code><br><small><code>{_esc(t.get('term_version') or terminy_sluzba.compute_exam_term_version(t))}</code></small></td>"
        f"<td><code>{_esc(t['term_code'])}</code></td>"
        f"<td><code>{_esc(t['course_code'])}</code></td>"
        f"<td>{_esc(t['exam_date'])} <strong>{_esc(t['start_time'])}</strong> ({_esc(format_exam_time_cz(str(t['start_time'])))})</td>"
        f"<td>{_esc(t.get('room') or DEFAULT_EXAM_ROOM)}</td>"
        f"<td>{int(t.get('confirmed_count') or 0)} / {int(t.get('capacity') or 12)} (waitlist: {int(t.get('waitlisted_count') or 0)})</td>"
        f"<td><span class='badge {'badge-ok' if t.get('status') == 'ACTIVE' else 'badge-err'}'>{_esc(t.get('status') or 'ACTIVE')}</span></td>"
        f"</tr>"
        for t in all_terms
    )

    rows = "".join(
        f"<tr><td>{_esc(e['id'])}</td>"
        f"<td><code>{_esc(e['term_code'])}</code>"
        + (f"<br><small>{_esc(e.get('exam_date'))} {_esc(e.get('start_time'))}</small>" if e.get("exam_date") else "")
        + "</td>"
        f"<td>{_esc(e['course_name'])}"
        + (f"<br><small><code>{_esc(e.get('course_code'))}</code></small>" if e.get("course_code") else "")
        + "</td>"
        f"<td>{_esc(e['participant_name'])} &lt;{_esc(e['participant_email'])}&gt;"
        + (f"<br><small><code>{_esc(e.get('ucastnik_kod'))}</code></small>" if e.get("ucastnik_kod") else "")
        + "</td>"
        f"<td><span class='badge {'badge-ok' if e['status'] == 'CONFIRMED' else ('badge-err' if str(e['status']).upper() in terminy_sluzba.CANCELLED_WAITLIST_STATUSES else 'badge-warn')}'>{_esc(e['status'])}</span></td></tr>"
        for e in entries
    )

    conflict_banner = ""
    if isinstance(conflict_confirm, Mapping) and isinstance(conflict_confirm.get("current_term"), Mapping):
        ct = conflict_confirm["current_term"]
        ct_tid = str(ct.get("term_id") or "")
        ct_ver = str(ct.get("term_version") or terminy_sluzba.compute_exam_term_version(ct))
        ct_sel = terminy_sluzba.encode_term_selection(ct_tid, ct_ver)
        ct_action = str(conflict_confirm.get("action") or "enroll")
        ct_email = str(conflict_confirm.get("participant_email") or "")
        ct_name = str(conflict_confirm.get("participant_name") or "")
        ct_ucastnik = str(conflict_confirm.get("ucastnik_kod") or "")
        ct_cc = str(conflict_confirm.get("course_code") or "")
        action_label = "Potvrdit přihlášku na nový termín" if ct_action != "cancel" else "Potvrdit odhlášení ze změněného termínu"
        confirm_form_html = (
            f"""
            <form method="post" action="{_esc(p)}/skoleni/waitlist" style="margin-top:10px">
              <input type="hidden" name="term_selection" value="{_esc(ct_sel)}">
              <input type="hidden" name="term_id" value="{_esc(ct_tid)}">
              <input type="hidden" name="term_version" value="{_esc(ct_ver)}">
              <input type="hidden" name="course_code" value="{_esc(ct_cc)}">
              <input type="hidden" name="action" value="{_esc(ct_action)}">
              <input type="hidden" name="participant_name" value="{_esc(ct_name)}">
              <input type="hidden" name="participant_email" value="{_esc(ct_email)}">
              <input type="hidden" name="ucastnik_kod" value="{_esc(ct_ucastnik)}">
              <button class="btn" type="submit">{_esc(action_label)} ({_esc(ct.get('exam_date'))} {_esc(ct.get('start_time'))})</button>
            </form>
            """
            if terminy_sluzba.is_term_active(ct.get("status"))
            else ""
        )
        conflict_banner = f"""
        <div class="card" role="alert" style="border-color:#f59e0b;background:#fffbeb">
          <h2 style="color:#92400e">Konflikt verze termínu (HTTP 409) — termín byl mezitím změněn</h2>
          <p>Původní otevřený formulář neodpovídá aktuálnímu rozpisu. Aktuální údaje termínu
          <code>{_esc(ct_tid)}</code>: <strong>{_esc(ct.get('exam_date'))} {_esc(ct.get('start_time'))}</strong>
          (<code>{_esc(ct.get('term_code'))}</code>, verze <code>{_esc(ct_ver)}</code>, stav <strong>{_esc(ct.get('status'))}</strong>).</p>
          {confirm_form_html}
        </div>
        """

    body = f"""
    {conflict_banner}
    <div class="split">
      <div class="card">
        <h2>Waitlist FIFO &amp; zápis na termín zkoušky 2027 (M-22)</h2>
        <form method="post" action="{_esc(p)}/skoleni/waitlist">
          <input type="hidden" name="term_manifest" value="{_esc(term_manifest_json)}">
          <div class="fgrid">
            <div><label>Termín zkoušky (2027 · stabilní ID + verze)</label><select name="term_code">{term_options}</select></div>
            <div><label>Ověření kurzu (volitelné)</label><select name="course_code">{course_options}</select></div>
            <div><label>Akce</label><select name="action"><option value="enroll">Zapsat účastníka (FIFO)</option><option value="cancel">Odhlásit a povýšit čekajícího</option></select></div>
            <div><label>Jméno účastníka</label><input name="participant_name" value="Lucie Veselá" required></div>
            <div><label>E-mail účastníka</label><input name="participant_email" value="lucie.vesela@partner.example" required></div>
            <div><label>Kód účastníka (volitelné · pro jednotnou evidenci zkoušek)</label><input name="ucastnik_kod" placeholder="UC-2027-001"></div>
          </div>
          <button class="btn" type="submit">Provést akci na waitlistu</button>
        </form>
      </div>
      <div class="card">
        <h2>Správa autoritativního rozpisu 2027</h2>
        <p>Přesun času nebo zrušení termínu se propíše podle stabilního <code>term_id</code> do portálu, komise, kalendáře i waitlistu.</p>
        <form method="post" action="{_esc(p)}/skoleni/termin">
          <div class="fgrid">
            <div><label>Autoritativní termín</label><select name="term_ref">{manage_options}</select></div>
            <div><label>Operace</label><select name="action"><option value="reschedule">Přesunout datum/čas</option><option value="cancel_term">Zrušit termín</option></select></div>
            <div><label>Nové datum (YYYY-MM-DD)</label><input name="new_date" placeholder="2027-01-28"></div>
            <div><label>Nový čas (HH:MM)</label><input name="new_start_time" placeholder="13:00"></div>
          </div>
          <button class="btn" type="submit">Aktualizovat termín</button>
          <a class="btn" href="{_esc(p)}/skoleni/terminy.json">Export JSON rozpisu</a>
        </form>
      </div>
    </div>
    <div class="card">
      <h2>Autoritativní rozpis prezenčních zkoušek 2027 (účastník · komise · kalendář · waitlist)</h2>
      <table>
        <thead><tr><th>Stabilní ID / verze</th><th>Rezervační kód</th><th>Kurz</th><th>Datum a čas</th><th>Místnost</th><th>Obsazenost</th><th>Stav</th></tr></thead>
        <tbody>{term_rows or '<tr><td colspan="7">Žádné vypsané termíny</td></tr>'}</tbody>
      </table>
    </div>
    <div class="split">
      <div class="card">
        <h2>Přihlášení účastníci a FIFO fronta</h2>
        <table>
          <thead><tr><th>Pořadí</th><th>Termín</th><th>Kurz</th><th>Účastník</th><th>Stav</th></tr></thead>
          <tbody>{rows or '<tr><td colspan="5">Prázdný waitlist</td></tr>'}</tbody>
        </table>
      </div>
      <div class="card">
        <h2>Air-gap Scriberr přepis &amp; ConfBridge 8000</h2>
        <p>Lokální air-gap přepis bez cloudu a bez hlasové biometrie.</p>
        <div class="row" style="margin-bottom:10px">
          <a class="btn" href="{_esc(p)}/skoleni/titulky.vtt">Stáhnout titulky (.vtt)</a>
        </div>
        <pre>{_esc(dialplan[:600])}</pre>
      </div>
    </div>
    """
    return _render_page("M-22 Školení & Scriberr", "ConfBridge 8000, air-gap titulky, rozpis 2027 a FIFO waitlist", body, prefix=prefix, profile=profile, flash=flash, flash_kind=flash_kind)


def _handle_skoleni_waitlist(
    raw_body: bytes, content_type: str, backend: Any, profile: Mapping[str, Any], prefix: str
) -> tuple[int, str, bytes]:
    form, _ = _parse_post_payload(raw_body, content_type)
    raw_selection = (form.get("term_selection") or "").strip()
    sel_tid, sel_ver = terminy_sluzba.parse_term_selection(raw_selection) if raw_selection else ("", "")
    term_id = (form.get("term_id") or "").strip() or sel_tid
    expected_term_version = (form.get("term_version") or form.get("expected_term_version") or "").strip() or sel_ver
    term_code = (form.get("term_code") or "").strip()
    if term_code and not term_id and "@" in term_code:
        parsed_tid, parsed_ver = terminy_sluzba.parse_term_selection(term_code)
        if parsed_ver:
            term_id = parsed_tid
            expected_term_version = expected_term_version or parsed_ver
            term_code = ""
    raw_manifest = (form.get("term_manifest") or "").strip()
    if raw_manifest and term_code and (not term_id or not expected_term_version):
        try:
            manifest = json.loads(raw_manifest)
            if isinstance(manifest, dict):
                entry = manifest.get(term_code)
                if isinstance(entry, list) and len(entry) >= 2:
                    if not term_id and isinstance(entry[0], str):
                        term_id = entry[0].strip()
                    if not expected_term_version and isinstance(entry[1], str):
                        expected_term_version = entry[1].strip()
        except (ValueError, TypeError):
            pass
    if not term_id and not term_code:
        active = backend.list_exam_terms(active_only=True)
        if active:
            term_id = str(active[0]["term_id"])
            term_code = str(active[0]["term_code"])
        else:
            term_code = "E2A-2027-01-14-0900"
    action = (form.get("action") or "enroll").strip()
    email = (form.get("participant_email") or "").strip().lower()
    full_name = (form.get("participant_name") or email or "Účastník").strip()
    ucastnik_kod = (form.get("ucastnik_kod") or form.get("participant_code") or "").strip()
    requested_course_code = (form.get("course_code") or "").strip()
    requested_course_name = (form.get("course_name") or "").strip()
    last_failed_exam_date = (
        form.get("last_failed_exam_date")
        or form.get("predchozi_neuspech_datum")
        or form.get("previous_fail_date")
        or ""
    ).strip()
    if not email:
        return _html_resp(400, _render_skoleni_page(backend, profile, prefix, flash="E-mail účastníka je povinný.", flash_kind="err"))

    lookup_ref = term_id or term_code
    auth_term = backend.get_exam_term(lookup_ref)
    if auth_term is not None:
        default_cap = int(auth_term.get("capacity") or 12)
        default_course = requested_course_name or str(auth_term.get("course_name") or "")
    else:
        default_cap = 2 if term_code == "TERM-2026-01" else (6 if term_code == "TERM-2026-02" else 12)
        default_course = requested_course_name or ""

    if action == "cancel":
        try:
            cancel_res = backend.cancel_waitlist_atomic(
                term_code=term_code,
                term_id=term_id,
                expected_term_version=expected_term_version,
                participant_email=email,
            )
        except terminy_sluzba.TermConflictError as exc:
            return _html_resp(
                409,
                _render_skoleni_page(
                    backend,
                    profile,
                    prefix,
                    flash=str(exc),
                    flash_kind="err",
                    conflict_confirm={
                        "current_term": exc.current_term,
                        "action": "cancel",
                        "participant_email": email,
                        "participant_name": full_name,
                        "course_code": requested_course_code,
                    },
                ),
            )
        except ValueError as exc:
            return _html_resp(400, _render_skoleni_page(backend, profile, prefix, flash=str(exc), flash_kind="err"))
        effective_cancel_code = str(auth_term["term_code"]) if auth_term is not None else (term_code or term_id)
        if not cancel_res.get("found"):
            if cancel_res.get("already_cancelled") or cancel_res.get("term_cancelled"):
                return _html_resp(
                    200,
                    _render_skoleni_page(
                        backend,
                        profile,
                        prefix,
                        flash=(
                            f"Termín {effective_cancel_code} i rezervace účastníka {email} jsou již zrušeny "
                            "(opakované odhlášení nezměnilo čekací listinu)."
                            if cancel_res.get("term_cancelled")
                            else f"Účastník {email} je již z termínu {effective_cancel_code} odhlášen (opakované odhlášení nezměnilo čekací listinu)."
                        ),
                    ),
                )
            return _html_resp(404, _render_skoleni_page(backend, profile, prefix, flash=f"Účastník {email} není v termínu {effective_cancel_code}.", flash_kind="err"))
        msg = f"Účastník {email} odhlášen."
        if cancel_res.get("promoted_email"):
            msg += f" FIFO povýšení: {cancel_res['promoted_email']} → CONFIRMED."
        return _html_resp(200, _render_skoleni_page(backend, profile, prefix, flash=msg))

    try:
        res = backend.enroll_waitlist_atomic(
            term_code=term_code,
            term_id=term_id,
            expected_term_version=expected_term_version,
            course_code=requested_course_code,
            course_name=default_course,
            capacity=default_cap,
            participant_email=email,
            participant_name=full_name,
            ucastnik_kod=ucastnik_kod,
            last_failed_exam_date=last_failed_exam_date,
        )
    except terminy_sluzba.TermConflictError as exc:
        return _html_resp(
            409,
            _render_skoleni_page(
                backend,
                profile,
                prefix,
                flash=str(exc),
                flash_kind="err",
                conflict_confirm={
                    "current_term": exc.current_term,
                    "action": "enroll",
                    "participant_email": email,
                    "participant_name": full_name,
                    "ucastnik_kod": ucastnik_kod,
                    "course_code": requested_course_code,
                },
            ),
        )
    except ValueError as exc:
        return _html_resp(400, _render_skoleni_page(backend, profile, prefix, flash=str(exc), flash_kind="err"))

    status = str(res.get("status") or "WAITLISTED")
    eff_code = str(res.get("term_code") or term_code or term_id)
    eff_tid = str(res.get("term_id") or "")
    tid_suffix = f" ({eff_tid})" if eff_tid else ""
    return _html_resp(200, _render_skoleni_page(backend, profile, prefix, flash=f"Účastník {email} zapsán na termín {eff_code}{tid_suffix} se stavem {status}."))


def _handle_skoleni_termin(
    raw_body: bytes, content_type: str, backend: Any, profile: Mapping[str, Any], prefix: str
) -> tuple[int, str, bytes]:
    form, _ = _parse_post_payload(raw_body, content_type)
    term_ref = (form.get("term_ref") or form.get("term_id") or form.get("term_code") or "").strip()
    action = (form.get("action") or "reschedule").strip().lower()
    if not term_ref:
        return _html_resp(400, _render_skoleni_page(backend, profile, prefix, flash="Chybí identifikátor termínu.", flash_kind="err"))
    try:
        if action in {"cancel", "cancel_term", "delete"}:
            reason = (form.get("reason") or "Zrušeno z interního portálu").strip()
            updated = backend.cancel_exam_term(term_ref, reason=reason)
            aff_conf = int(updated.get("affected_confirmed_count") or 0)
            aff_wl = int(updated.get("affected_waitlisted_count") or 0)
            msg = (
                f"Termín {updated['term_id']} ({updated['term_code']}) byl zrušen "
                f"(uzavřeno rezervací: {aff_conf} potvrzených, {aff_wl} na čekací listině)."
            )
        else:
            new_date = (form.get("new_date") or "").strip() or None
            new_start_time = (form.get("new_start_time") or "").strip() or None
            new_room = (form.get("new_room") or "").strip() or None
            updated = backend.reschedule_exam_term(
                term_ref,
                new_date=new_date,
                new_start_time=new_start_time,
                new_room=new_room,
            )
            msg = (
                f"Termín {updated['term_id']} byl přesunut na {updated['exam_date']} "
                f"{updated['start_time']} (nový kód {updated['term_code']})."
            )
    except ValueError as exc:
        return _html_resp(400, _render_skoleni_page(backend, profile, prefix, flash=str(exc), flash_kind="err"))
    return _html_resp(200, _render_skoleni_page(backend, profile, prefix, flash=msg))


# =============================================================================
# M-23: S6 Živá příručka (/prirucka, /prirucka/manual.pdf)
# =============================================================================

_S6_CHAPTERS: tuple[dict[str, Any], ...] = (
    {
        "chapterId": "01-kokpit-jednatel",
        "chapterTitle": "Kokpit jednatele a správa úkolů",
        "steps": [{"order": 1, "caption": "Přihlášení přes Keycloak SSO a přehled KPI firmy.", "screenshot": "01-kokpit.png", "path": "/"}],
    },
    {
        "chapterId": "02-terenni-pwa",
        "chapterTitle": "Terénní offline PWA a synchronizace",
        "steps": [{"order": 1, "caption": "Vyplnění checklistu bez signálu a idempotentní sync.", "screenshot": "02-teren.png", "path": "/teren"}],
    },
    {
        "chapterId": "03-sklad-van-dilna-s4",
        "chapterTitle": "VAN-01 sklad, kabelové bubny a dílna S4",
        "steps": [{"order": 1, "caption": "Výdej bubnu v mm na spis a 9bodové ověření rozváděče.", "screenshot": "03-dilna.png", "path": "/dilna"}],
    },
    {
        "chapterId": "04-svj-jednoklik",
        "chapterTitle": "SVJ portál, ACL izolace a jednoklikové potvrzení",
        "steps": [{"order": 1, "caption": "Podání požadavku SVJ a jednorázový 1-klik token (410 Gone).", "screenshot": "04-svj.png", "path": "/svj"}],
    },
    {
        "chapterId": "05-ocr-cashflow-bom",
        "chapterTitle": "OCR faktur, 13týdenní cash-flow a verzovaný BOM",
        "steps": [{"order": 1, "caption": "4-eyes schválení faktury, ISDOC XML export a pas rozváděče CE.", "screenshot": "05-finance.png", "path": "/ocr-faktur"}],
    },
    {
        "chapterId": "06-skoleni-podatelna",
        "chapterTitle": "Školení Akademie, ConfBridge 8000 a podatelna",
        "steps": [{"order": 1, "caption": "Air-gap titulky .vtt a FIFO čekací listina termínů.", "screenshot": "06-skoleni.png", "path": "/skoleni"}],
    },
)


def _render_prirucka_page(profile: Mapping[str, Any], prefix: str) -> str:
    p = prefix.rstrip("/")
    items = []
    for idx, ch in enumerate(_S6_CHAPTERS, 1):
        step = ch["steps"][0]
        findings = m23.scan_text_for_pii_and_secrets(step["caption"], ch["chapterId"])
        pii_badge = "<span class='badge badge-ok'>0 PII / 0 tajemství</span>" if not findings else "<span class='badge badge-err'>Nález</span>"
        items.append(
            f"<tr><td>{idx}</td><td><code>{_esc(ch['chapterId'])}</code></td>"
            f"<td><strong>{_esc(ch['chapterTitle'])}</strong><br><small>{_esc(step['caption'])}</small></td>"
            f"<td><a href='{_esc(p + step['path'])}'><code>{_esc(step['path'])}</code></a></td>"
            f"<td>{pii_badge}</td></tr>"
        )
    body = f"""
    <div class="card">
      <h2>Živá provozní příručka S6 — 6 kapitol (M-23)</h2>
      <p>Všechny kapitoly procházejí automatickou kontrolou proti úniku osobních údajů a tajemství.</p>
      <div class="row" style="margin-bottom:12px">
        <a class="btn" href="{_esc(p)}/prirucka/manual.pdf">Stáhnout kompletní PDF v1.4 příručku</a>
      </div>
      <table>
        <thead><tr><th>#</th><th>ID kapitoly</th><th>Název a postup</th><th>Živá routa</th><th>Bezpečnostní brána</th></tr></thead>
        <tbody>{''.join(items)}</tbody>
      </table>
    </div>
    """
    return _render_page("M-23 S6 Příručka", "Živá provozní příručka Polarita s.r.o.", body, prefix=prefix, profile=profile)


# =============================================================================
# Veřejné dispatch rozhraní pro polarita-muj-profil.py
# =============================================================================

def dispatch_get(
    path: str,
    query: dict[str, list[str]],
    profile: dict[str, Any],
    *,
    prefix: str = "",
    db: Any = None,
) -> tuple[int, str, bytes]:
    """Odbaví všechny GET požadavky modulů Vlny 3 a Vlny 4."""
    norm = _norm_path(path)
    backend = _get_backend(db)

    if norm == "/teren":
        return _html_resp(200, _render_teren_page(backend, profile, prefix))
    if norm == "/teren/offline":
        return _html_resp(200, m13.render_offline_fallback_html())
    if norm == "/teren/manifest.webmanifest":
        return (200, "application/manifest+json; charset=utf-8", m13.render_manifest_json().encode("utf-8"))
    if norm == "/teren/sw.js":
        return (200, "text/javascript; charset=utf-8", m13.render_service_worker_js().encode("utf-8"))
    if norm == "/teren/protokol.pdf":
        return _handle_teren_pdf("", query, backend, profile)
    pdf_match = _TERENNI_PDF_ROUTE_RE.fullmatch(norm)
    if pdf_match:
        return _handle_teren_pdf(pdf_match.group(1), query, backend, profile)
    att_match = _TERENNI_ATTACHMENTS_ROUTE_RE.fullmatch(norm)
    if att_match:
        return _handle_teren_attachments(att_match.group(1), backend, profile)
    photo_match = _TERENNI_PHOTO_ROUTE_RE.fullmatch(norm)
    if photo_match:
        return _handle_teren_photo(photo_match.group(1), int(photo_match.group(2)), backend, profile)
    sig_match = _TERENNI_SIGNATURE_ROUTE_RE.fullmatch(norm)
    if sig_match:
        return _handle_teren_signature(sig_match.group(1), query, backend, profile)
    if norm == "/api/teren/vyjezdy":
        return _handle_teren_dispatches(query, backend, profile)

    if norm == "/van-wms":
        return _html_resp(200, _render_van_wms_page(backend, profile, prefix))
    if norm == "/van-wms/prijem":
        return _html_resp(200, _render_van_prijem_page(backend, profile, prefix))

    if norm == "/dilna":
        return _html_resp(200, _render_dilna_page(backend, profile, prefix))
    if norm == "/dilna/stitek/soubor":
        return _handle_dilna_stitek_soubor(query, backend, profile)

    if norm == "/svj":
        return _render_svj_page(backend, profile, prefix, query=query)
    if norm == "/svj/acl-audit":
        return _handle_svj_acl_audit(query, profile, prefix)

    if norm == "/jednoklik":
        return _html_resp(200, _render_jednoklik_page(backend, profile, prefix))
    if norm == "/jednoklik/potvrdit":
        return _handle_jednoklik_confirm_get(query, backend, profile, prefix)

    if norm == "/verejny-asistent":
        return _html_resp(200, _render_verejny_asistent_page(profile, prefix))

    if norm == "/ocr-faktur":
        sel_id = (query.get("invoice_id") or [""])[0].strip()
        return _html_resp(200, _render_ocr_page(backend, profile, prefix, selected_id=sel_id))
    if norm == "/ocr-faktur/xml":
        return _handle_ocr_xml(query, backend)

    if norm == "/cashflow":
        return _html_resp(200, _render_cashflow_page(backend, profile, prefix, query=query))

    if norm == "/bom":
        return _html_resp(200, _render_bom_page(backend, profile, prefix))
    if norm == "/bom/pas-ce.pdf":
        return _handle_bom_ce_pdf(query, backend)

    if norm == "/skoleni":
        return _html_resp(200, _render_skoleni_page(backend, profile, prefix))
    if norm == "/skoleni/titulky.vtt":
        vtt = m22.generate_webvtt(_SAMPLE_TRANSCRIPT_SEGMENTS)
        return (200, "text/vtt; charset=utf-8", vtt.encode("utf-8"))
    if norm == "/skoleni/terminy.json":
        course_filter = (query.get("course_code") or [""])[0].strip() or None
        snap = build_exam_schedule_snapshot(backend, course_code=course_filter)
        return _json_resp(200, snap)

    if norm == "/prirucka":
        return _html_resp(200, _render_prirucka_page(profile, prefix))
    if norm == "/prirucka/manual.pdf":
        pdf_bytes, _sha = m23.generate_live_manual_pdf_v14(
            chapters=_S6_CHAPTERS,
            commit_sha="3350000000000000000000000000000000003350",
            generated_at=datetime.now(timezone.utc).isoformat(),
        )
        return (200, "application/pdf", pdf_bytes)

    if norm == "/hovory":
        return _render_hovory_response(backend, profile, prefix)
    if norm == "/hovory/audio":
        return _handle_hovory_audio(query, profile)

    if norm == "/posta":
        return _render_posta_response(backend, profile, prefix, query=query)

    return _html_resp(404, "<h1>404 Nenalezeno</h1>")


def dispatch_post(
    path: str,
    raw_body: bytes,
    content_type: str,
    profile: dict[str, Any],
    *,
    prefix: str = "",
    client_ip: str = "127.0.0.1",
    db: Any = None,
) -> tuple[int, str, bytes]:
    """Odbaví všechny POST formulářové a API mutace modulů Vlny 3 a Vlny 4."""
    norm = _norm_path(path)
    backend = _get_backend(db)

    if norm == "/api/teren/sync":
        return _handle_teren_sync(raw_body, content_type, backend, profile, is_practice_route=False)
    if norm == "/api/teren/cvicny-sync":
        return _handle_teren_sync(raw_body, content_type, backend, profile, is_practice_route=True)
    if norm == "/van-wms/vydat":
        return _handle_van_issue(raw_body, content_type, backend, profile, prefix)
    if norm == "/van-wms/prijem":
        return _handle_van_receipt(raw_body, content_type, backend, profile, prefix)
    if norm == "/dilna/zkouska":
        return _handle_dilna_zkouska(raw_body, content_type, backend, profile, prefix)
    if norm == "/dilna/stitek":
        return _handle_dilna_stitek(raw_body, content_type, backend, profile, prefix)
    if norm == "/dilna/pujcovna":
        return _handle_dilna_pujcovna(raw_body, content_type, backend, profile, prefix)
    if norm == "/svj/pozadavek":
        return _handle_svj_create(raw_body, content_type, backend, profile, prefix)
    if norm == "/jednoklik/vytvorit":
        return _handle_jednoklik_create(raw_body, content_type, backend, profile, prefix)
    if norm == "/jednoklik/potvrdit":
        return _handle_jednoklik_confirm_post(raw_body, content_type, backend, profile, prefix, client_ip=client_ip)
    if norm == "/jednoklik/nabidka":
        return _handle_jednoklik_nabidka(raw_body, content_type, backend, profile, prefix)
    if norm == "/ocr-faktur/schvalit":
        return _handle_ocr_approve(raw_body, content_type, backend, profile, prefix)
    if norm == "/ocr-faktur/vecne-schvaleni":
        return _handle_ocr_approve(raw_body, content_type, backend, profile, prefix, forced_step="substantive")
    if norm == "/ocr-faktur/likvidita":
        return _handle_ocr_approve(raw_body, content_type, backend, profile, prefix, forced_step="liquidity")
    if norm == "/ocr-faktur/znovuotevrit":
        return _handle_ocr_approve(raw_body, content_type, backend, profile, prefix, forced_step="reopen")
    if norm == "/cashflow/osa":
        return _handle_cashflow_osa(raw_body, content_type, backend, profile, prefix)
    if norm == "/bom/revize":
        return _handle_bom_revize(raw_body, content_type, backend, profile, prefix)
    if norm == "/skoleni/waitlist":
        return _handle_skoleni_waitlist(raw_body, content_type, backend, profile, prefix)
    if norm == "/skoleni/termin":
        return _handle_skoleni_termin(raw_body, content_type, backend, profile, prefix)
    if norm == "/hovory/kontakt":
        return _handle_hovory_save_contact(raw_body, content_type, backend, profile, prefix)
    if norm == "/posta/koncept":
        return _handle_posta_koncept(raw_body, content_type, backend, profile, prefix)
    if norm == "/posta/odeslat":
        return _handle_posta_odeslat(raw_body, content_type, backend, profile, prefix)
    if norm == "/posta/synchronizovat":
        return _handle_posta_synchronizovat(raw_body, content_type, backend, profile, prefix)

    return _html_resp(404, "<h1>404 Nenalezeno</h1>")


# =============================================================================
# Webová sekce /hovory — poslech nahrávek, živé přepisy, úkoly a adresář volajících
# =============================================================================

_SAFE_WAV_RE = re.compile(r"^[A-Za-z0-9_.-]{3,160}\.wav$")
_VOICE_SPOOL_DIR = Path(os.environ.get("POLARITA_VOICE_SPOOL", "/srv/polarita/data/voice-spool"))
_VOICE_TRANSCRIPTS_DIR = Path(os.environ.get("POLARITA_VOICE_TRANSCRIPTS", "/srv/polarita/data/voice-transcripts"))
_VOICE_LEGAL_DIR = Path(os.environ.get("POLARITA_VOICE_LEGAL_ARCHIVE", "/srv/polarita/data/voice-legal-archive"))


def _user_can_access_hovory(profile: dict[str, Any]) -> bool:
    """Přístup k nahrávkám a přepisům má výhradně majitel/vedení (11), finance (16) a IT bezpečnost (17) — fail-closed."""
    if not profile:
        return False
    office = str(profile.get("office") or profile.get("department") or "").strip()
    groups = " ".join(str(g) for g in (profile.get("groups") or []))
    if not office and not groups:
        return False
    return office in {"11", "16", "17"} or any(k in groups for k in ("11-vedeni", "16-finance", "17-it", "statutar", "jednatel"))


def _read_voice_agent_file(rel_path: str) -> str:
    local_override = os.environ.get("POLARITA_VOICE_AGENT_VAR_DIR")
    if local_override:
        p = Path(local_override) / rel_path
        return p.read_text(encoding="utf-8") if p.is_file() else ""
    try:
        proc = subprocess.run(
            ["incus", "exec", "voice-agent", "--", "cat", f"/var/lib/polarita-voice-agent/{rel_path}"],
            capture_output=True,
            timeout=5,
            check=False,
        )
        return proc.stdout.decode("utf-8", errors="replace") if proc.returncode == 0 else ""
    except Exception:
        return ""


def _write_voice_agent_caller_dir(data: dict[str, Any]) -> None:
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    local_override = os.environ.get("POLARITA_VOICE_AGENT_VAR_DIR")
    if local_override:
        p = Path(local_override) / "caller-directory.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(payload, encoding="utf-8")
        return
    subprocess.run(
        [
            "incus", "exec", "voice-agent", "--", "bash", "-lc",
            "cat > /var/lib/polarita-voice-agent/.caller-directory.tmp && "
            "chown polarita-voice:polarita-voice /var/lib/polarita-voice-agent/.caller-directory.tmp && "
            "chmod 0640 /var/lib/polarita-voice-agent/.caller-directory.tmp && "
            "mv /var/lib/polarita-voice-agent/.caller-directory.tmp /var/lib/polarita-voice-agent/caller-directory.json",
        ],
        input=payload.encode("utf-8"),
        capture_output=True,
        timeout=8,
        check=True,
    )


def _list_voice_wavs() -> list[dict[str, Any]]:
    wavs: list[dict[str, Any]] = []
    search_roots = [(_VOICE_SPOOL_DIR, "aktivni"), (_VOICE_LEGAL_DIR, "LEGAL_HOLD")]
    for root, scope in search_roots:
        if not root.is_dir():
            continue
        it = root.iterdir() if scope == "aktivni" else root.rglob("*.wav")
        for p in it:
            if not p.is_file() or p.suffix.lower() != ".wav":
                continue
            if not _SAFE_WAV_RE.fullmatch(p.name):
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_size <= 44:
                continue
            wavs.append(
                {
                    "name": p.name,
                    "scope": scope,
                    "size_kb": round(st.st_size / 1024.0, 1),
                    "mtime": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                    "mtime_ts": st.st_mtime,
                }
            )
    wavs.sort(key=lambda x: x["mtime_ts"], reverse=True)
    return wavs[:80]


def _load_voice_tasks_db(backend: Any) -> list[dict[str, Any]]:
    if hasattr(backend, "_query_json"):
        try:
            rows = backend._query_json(
                "SELECT call_id, transfer_hop, caller_phone, caller_name, agent_id, persona_name, "
                "transferred_to, category, priority, assigned_owner_id, assigned_owner_name, "
                "target_stream, legal_hold, duration_s, caller_transcript, ai_transcript, "
                "dialogue_json, paperclip_issue_id, status, "
                "to_char(created_at AT TIME ZONE 'Europe/Prague', 'YYYY-MM-DD HH24:MI') AS created_cz "
                "FROM polarita_vlna34.voice_call_tasks ORDER BY id DESC LIMIT 60;"
            )
            if isinstance(rows, list):
                return rows
        except Exception:
            pass
    return []


def _split_legacy_turns(raw_text: str) -> list[str]:
    """Rozdělí starší slepený přepis (před zavedením pole `dialogue`) na čitelné repliky."""
    txt = str(raw_text or "").strip()
    if not txt:
        return []
    if "\n" in txt:
        return [ln.strip() for ln in txt.splitlines() if ln.strip()]
    # Rozdělení v místech bez mezery za interpunkcí (např. '?Ne, ne' nebo 'MůžeteOmlouvám')
    parts = re.split(r"(?<=[.?!])(?=[A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ])|(?<=[a-záčďéěíňóřšťúůýž])(?=[A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ])", txt)
    return [p.strip() for p in parts if p.strip()]


def _render_dialogue_bubbles_html(
    dialogue: Any,
    *,
    caller_fallback: str = "",
    ai_fallback: str = "",
    caller_label: str = "Volající",
    ai_label: str = "ai",
    expanded: bool = False,
) -> str:
    """Vykreslí chronologický rozhovor jako barevně odlišené chat-bubliny."""
    turns: list[dict[str, Any]] = []
    if isinstance(dialogue, list) and dialogue:
        turns = [t for t in dialogue if isinstance(t, dict) and str(t.get("text") or "").strip()]
    else:
        # Fallback pro starší záznamy před nasazením pole `dialogue`: proložení replik po tazích
        ai_parts = _split_legacy_turns(ai_fallback)
        caller_parts = _split_legacy_turns(caller_fallback)
        n_max = max(len(ai_parts), len(caller_parts))
        for i in range(n_max):
            if i < len(ai_parts):
                turns.append({"ts": "—", "role": "ai", "speaker": ai_label, "text": ai_parts[i], "interrupted": False})
            if i < len(caller_parts):
                turns.append({"ts": "—", "role": "caller", "speaker": caller_label, "text": caller_parts[i], "interrupted": False})

    if not turns:
        return "<small style='color:#64748b'>Bez přepisu</small>"

    items_html: list[str] = []
    for t in turns:
        role = str(t.get("role") or "ai")
        ts = _esc(t.get("ts") or "00:00")
        spk = _esc(t.get("speaker") or (caller_label if role == "caller" else ai_label))
        txt = _esc(t.get("text") or "")
        if role == "system":
            items_html.append(
                "<div style='text-align:center;margin:8px 0;padding:5px 10px;border-radius:999px;"
                "background:#e2e8f0;color:#334155;font-size:12px;font-weight:600'>"
                f"[{ts}] {txt}</div>"
            )
        elif role == "caller":
            items_html.append(
                "<div style='margin:6px 0;padding:8px 11px;border-radius:10px;background:#eff6ff;"
                "border-left:4px solid #2563eb;font-size:13px;line-height:1.45'>"
                f"<div style='font-size:11.5px;font-weight:700;color:#1d4ed8;margin-bottom:2px'>[{ts}] {spk}</div>"
                f"<div style='color:#0f172a'>{txt}</div></div>"
            )
        else:
            intr = " <em style='color:#92400e'>… (přerušeno)</em>" if t.get("interrupted") else ""
            items_html.append(
                "<div style='margin:6px 0;padding:8px 11px;border-radius:10px;background:#f0fdf4;"
                "border-left:4px solid #16a34a;font-size:13px;line-height:1.45'>"
                f"<div style='font-size:11.5px;font-weight:700;color:#15803d;margin-bottom:2px'>[{ts}] {spk}</div>"
                f"<div style='color:#0f172a'>{txt}{intr}</div></div>"
            )

    open_attr = " open" if expanded else ""
    return (
        f"<details{open_attr} style='min-width:320px'>"
        f"<summary style='cursor:pointer;font-weight:600;font-size:12.5px;color:#0b5fff'>Zobrazit rozhovor ({len(turns)} replik)</summary>"
        f"<div style='margin-top:6px'>{''.join(items_html)}</div>"
        "</details>"
    )


def _load_live_calls_jsonl() -> list[dict[str, Any]]:
    raw = _read_voice_agent_file("live-calls.jsonl")
    out: list[dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                out.append(obj)
        except json.JSONDecodeError:
            continue
    out.reverse()
    return out[:60]


def _load_caller_directory() -> dict[str, dict[str, Any]]:
    raw = _read_voice_agent_file("caller-directory.json")
    try:
        data = json.loads(raw) if raw.strip() else {}
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


def _handle_hovory_audio(query: dict[str, list[str]], profile: dict[str, Any]) -> tuple[int, str, bytes]:
    if not _user_can_access_hovory(profile):
        return _html_resp(403, "<h1>403 Přístup odepřen</h1><p>Přístup k nahrávkám mají jen kanceláře 11, 16 a 17.</p>")
    fname = (query.get("file") or [""])[0].strip()
    if not _SAFE_WAV_RE.fullmatch(fname):
        return _html_resp(400, "<h1>400 Neplatný název souboru</h1>")
    for candidate in [_VOICE_SPOOL_DIR / fname, *(_VOICE_LEGAL_DIR.rglob(fname) if _VOICE_LEGAL_DIR.is_dir() else [])]:
        try:
            resolved = candidate.resolve()
            if resolved.is_file() and (
                str(resolved).startswith(str(_VOICE_SPOOL_DIR.resolve()))
                or str(resolved).startswith(str(_VOICE_LEGAL_DIR.resolve()))
            ):
                return (200, "audio/wav", resolved.read_bytes())
        except OSError:
            continue
    return _html_resp(404, "<h1>404 Nahrávka nenalezena</h1>")


def _handle_hovory_save_contact(
    raw_body: bytes,
    content_type: str,
    backend: Any,
    profile: dict[str, Any],
    prefix: str,
) -> tuple[int, str, bytes]:
    if not _user_can_access_hovory(profile):
        return _html_resp(403, "<h1>403 Přístup odepřen</h1>")
    form = _parse_form(raw_body, content_type)
    phone_raw = (form.get("phone") or "").strip()
    name = (form.get("name") or "").strip()
    company = (form.get("company") or "").strip()
    role = (form.get("role") or "").strip()
    note = (form.get("note") or "").strip()
    digits = "".join(ch for ch in phone_raw if ch.isdigit())
    if digits.startswith("00420") and len(digits) == 14:
        digits = digits[5:]
    elif digits.startswith("420") and len(digits) == 12:
        digits = digits[3:]
    if len(digits) < 7 or not name:
        return _render_hovory_response(backend, profile, prefix, notice="Zadejte platné telefonní číslo a jméno.", notice_kind="err")
    directory = _load_caller_directory()
    existing = directory.get(digits) or {}
    if existing.get("protected"):
        return _render_hovory_response(backend, profile, prefix, notice="Chráněný kontakt jednatele nelze přepsat přes formulář.", notice_kind="err")
    directory[digits] = {
        "phone": f"+420{digits}" if len(digits) == 9 else f"+{digits}",
        "name": name,
        "company": company,
        "role": role,
        "note": note,
        "protected": False,
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    try:
        _write_voice_agent_caller_dir(directory)
        return _render_hovory_response(backend, profile, prefix, notice=f"Kontakt {name} (+420{digits}) uložen do živého adresáře volajících.", notice_kind="ok")
    except Exception as exc:
        return _render_hovory_response(backend, profile, prefix, notice=f"Chyba ukládání adresáře: {exc}", notice_kind="err")


def _render_hovory_response(
    backend: Any,
    profile: dict[str, Any],
    prefix: str,
    *,
    notice: str = "",
    notice_kind: str = "ok",
) -> tuple[int, str, bytes]:
    if not _user_can_access_hovory(profile):
        return _html_resp(403, "<h1>403 Přístup odepřen</h1><p>Sekce /hovory je přístupná vedení (11), kanceláři (16) a IT bezpečnosti (17).</p>")
    p = prefix.rstrip("/")
    tasks = _load_voice_tasks_db(backend)
    live_calls = _load_live_calls_jsonl()
    wavs = _list_voice_wavs()
    directory = _load_caller_directory()

    alert_html = ""
    if notice:
        cls = "alert-ok" if notice_kind == "ok" else "alert-err"
        alert_html = f'<div class="alert {cls}">{_esc(notice)}</div>'

    # Tabulka 1: Přiřazené úkoly z hovorů (DB)
    task_rows = []
    for idx, t in enumerate(tasks):
        lh = '<span class="badge badge-err">LEGAL_HOLD</span>' if t.get("legal_hold") else '<span class="badge">90 dnů</span>'
        pc = f'<code>{_esc(t.get("paperclip_issue_id"))}</code>' if t.get("paperclip_issue_id") else "—"
        xfer = f' → <code>{_esc(t.get("transferred_to"))}</code>' if t.get("transferred_to") else ""
        c_lbl = f"{t.get('caller_name') or 'Volající'}" + (f" ({t.get('caller_phone')})" if t.get("caller_phone") else "")
        a_lbl = f"{t.get('persona_name') or 'ai'} (ai · {t.get('agent_id') or ''})"
        dlg_html = _render_dialogue_bubbles_html(
            t.get("dialogue_json"),
            caller_fallback=str(t.get("caller_transcript") or ""),
            ai_fallback=str(t.get("ai_transcript") or ""),
            caller_label=c_lbl,
            ai_label=a_lbl,
            expanded=(idx == 0),
        )
        task_rows.append(
            "<tr>"
            f"<td>{_esc(t.get('created_cz') or '')}<br><small>{_esc(t.get('duration_s'))} s</small></td>"
            f"<td><strong>{_esc(t.get('caller_name') or 'Neznámý')}</strong><br><code>{_esc(t.get('caller_phone') or '—')}</code></td>"
            f"<td>{_esc(t.get('persona_name'))} (<code>{_esc(t.get('agent_id'))}</code>){xfer}</td>"
            f"<td><span class='badge badge-warn'>{_esc(t.get('priority'))}</span> <code>{_esc(t.get('category'))}</code><br>{lh}</td>"
            f"<td><strong>{_esc(t.get('assigned_owner_name'))}</strong> (<code>{_esc(t.get('assigned_owner_id'))}</code>)<br><small>#{_esc(t.get('target_stream'))} · {pc}</small></td>"
            f"<td>{dlg_html}</td>"
            "</tr>"
        )
    if not task_rows:
        task_rows.append("<tr><td colspan='6'>Zatím žádné automaticky přiřazené úkoly v databázi — objeví se ihned po dalším hovoru.</td></tr>")

    # Tabulka 2: Živé přepisy Gemini 4 Live (live-calls.jsonl)
    live_rows = []
    for idx, c in enumerate(live_calls):
        xfer = f' → <code>{_esc(c.get("transferred_to"))}</code>' if c.get("transferred_to") else ""
        c_lbl = f"{c.get('caller_name') or 'Volající'}" + (f" ({c.get('caller_phone')})" if c.get("caller_phone") else "")
        a_lbl = f"{c.get('persona_name') or 'ai'} (ai · {c.get('agent_id') or ''})"
        dlg_html = _render_dialogue_bubbles_html(
            c.get("dialogue"),
            caller_fallback=str(c.get("caller_transcript") or ""),
            ai_fallback=str(c.get("ai_transcript") or ""),
            caller_label=c_lbl,
            ai_label=a_lbl,
            expanded=(idx == 0),
        )
        live_rows.append(
            "<tr>"
            f"<td><small>{_esc(c.get('timestamp'))}</small><br>{_esc(c.get('duration_s'))} s</td>"
            f"<td><strong>{_esc(c.get('caller_name') or '—')}</strong><br><code>{_esc(c.get('caller_phone') or '—')}</code></td>"
            f"<td>{_esc(c.get('persona_name'))} (<code>{_esc(c.get('agent_id'))}</code>, {_esc(c.get('voice'))}){xfer}</td>"
            f"<td>{dlg_html}</td>"
            "</tr>"
        )
    if not live_rows:
        live_rows.append("<tr><td colspan='4'>Žádné záznamy v live-calls.jsonl.</td></tr>")

    # Tabulka 3: Audio nahrávky (HTML5 přehrávač)
    wav_rows = []
    for w in wavs:
        audio_url = f"{p}/hovory/audio?file={quote(w['name'])}"
        badge = '<span class="badge badge-err">LEGAL_HOLD</span>' if w["scope"] == "LEGAL_HOLD" else '<span class="badge badge-ok">Aktivní (90 d)</span>'
        wav_rows.append(
            "<tr>"
            f"<td><code>{_esc(w['name'])}</code><br><small>{_esc(w['mtime'])} · {_esc(w['size_kb'])} KB</small></td>"
            f"<td>{badge}</td>"
            f"<td><audio controls preload='none' style='height:34px;width:300px' src='{_esc(audio_url)}'></audio> "
            f"<a class='btn btn-sec' style='padding:4px 10px;font-size:12px' href='{_esc(audio_url)}' download>WAV</a></td>"
            "</tr>"
        )
    if not wav_rows:
        wav_rows.append("<tr><td colspan='3'>Zatím žádné nové zvukové nahrávky (> 44 B) ve voice-spool. Objeví se automaticky po dalším hovoru.</td></tr>")

    # Tabulka 4: Adresář volajících (caller-directory.json)
    dir_rows = []
    for key, info in sorted(directory.items()):
        prot = '<span class="badge badge-ok">Chráněno</span>' if info.get("protected") else '<span class="badge">Adresář</span>'
        dir_rows.append(
            "<tr>"
            f"<td><code>{_esc(info.get('phone') or key)}</code></td>"
            f"<td><strong>{_esc(info.get('name'))}</strong></td>"
            f"<td>{_esc(info.get('company') or '—')}</td>"
            f"<td>{_esc(info.get('role') or '—')}</td>"
            f"<td><small>{_esc(info.get('note') or '—')}</small> {prot}</td>"
            "</tr>"
        )

    body = f"""
    {alert_html}
    <div class="card">
      <h2>Automaticky roztříděné úkoly z hovorů (8cestný router 3602 → Zulip + Paperclip)</h2>
      <p>Každý hovor po zavěšení automaticky vyhodnotí <code>polarita-voice-hub</code>, zařadí jej do 8 kategorií, odešle do příslušného kanálu Zulipu a založí sledovatelný tiket v Paperclipu pro odpovědného ai zaměstnance.</p>
      <table>
        <thead><tr><th>Čas / délka</th><th>Volající</th><th>Obsloužil</th><th>Kategorie / retence</th><th>Přiřazený vlastník</th><th>Přepis</th></tr></thead>
        <tbody>{''.join(task_rows)}</tbody>
      </table>
    </div>
    <div class="card">
      <h2>Audio nahrávky hovorů (přehrávač v prohlížeči)</h2>
      <p>Plné stereo záznamy z <code>/srv/polarita/data/voice-spool</code> (90 dnů) a neměnného archivu <code>LEGAL_HOLD</code>. Přístup mají výhradně vedení (11), kancelář (16) a IT bezpečnost (17).</p>
      <table>
        <thead><tr><th>Soubor a čas</th><th>Archiv</th><th>Přehrát / stáhnout</th></tr></thead>
        <tbody>{''.join(wav_rows)}</tbody>
      </table>
    </div>
    <div class="card">
      <h2>Živé přepisy hovorů (Gemini 4 Live · <code>live-calls.jsonl</code>)</h2>
      <table>
        <thead><tr><th>Čas / délka</th><th>Volající (CallerID)</th><th>ai zaměstnanec &amp; hlas</th><th>Přepis obou stran</th></tr></thead>
        <tbody>{''.join(live_rows)}</tbody>
      </table>
    </div>
    <div class="card">
      <h2>Adresář volajících (rozpoznání podle CallerID)</h2>
      <p>Podle těchto čísel Anna Sedláčková (3602) i všichni ostatní ai kolegové ihned poznají volajícího jménem.</p>
      <table>
        <thead><tr><th>Telefon</th><th>Jméno</th><th>Firma / SVJ</th><th>Role</th><th>Poznámka</th></tr></thead>
        <tbody>{''.join(dir_rows)}</tbody>
      </table>
      <h3>Přidat nebo upravit kontakt</h3>
      <form method="post" action="{_esc(p)}/hovory/kontakt">
        <div class="fgrid">
          <div><label>Telefonní číslo</label><input name="phone" placeholder="+420602111222" required></div>
          <div><label>Celé jméno</label><input name="name" placeholder="Jan Novák" required></div>
          <div><label>Firma / SVJ</label><input name="company" placeholder="SVJ Křižíkova"></div>
          <div><label>Role</label><input name="role" placeholder="předseda výboru"></div>
          <div><label>Poznámka</label><input name="note" placeholder="VIP klient"></div>
        </div>
        <button class="btn" type="submit">Uložit do adresáře volajících</button>
      </form>
    </div>
    """
    return _html_resp(200, _render_page("Hovory, nahrávky & přepisy", "Hlasová ústředna, nahrávky, živé přepisy a přiřazené úkoly", body, prefix=prefix, profile=profile))


# =============================================================================
# Webová sekce /posta — ostrá schránka info@polarita.cz (Forpsi RO IMAP + Režim A SMTP)
# =============================================================================

_POSTA_CATEGORY_META: dict[str, tuple[str, str]] = {
    "poptavka_servis": ("Poptávka / Servis", "badge-warn"),
    "komunikace_klient": ("Komunikace klient", "badge"),
    "faktura_ocr": ("Faktura OCR", "badge-ok"),
    "automat_notifikace": ("Automat / Notifikace", "badge"),
}

_POSTA_DRAFT_STATUS_META: dict[str, tuple[str, str]] = {
    "ceka_na_schvaleni": ("Čeká na schválení (1001)", "badge-warn"),
    "odeslano": ("Odesláno přes Forpsi SMTP", "badge-ok"),
    "zamitnuto": ("Zamítnuto", "badge"),
    "chyba_odeslani": ("Chyba odeslání", "badge-err"),
}


def _user_can_access_posta(profile: Mapping[str, Any]) -> bool:
    """Přístup ke schránce `info@polarita.cz` mají vedení (11), kancelář (16) a IT bezpečnost (17)."""
    if not profile:
        return False
    if profile.get("is_executive") or str(profile.get("employee_id") or "").strip() == "1001":
        return True
    offices = {str(o).strip() for o in (profile.get("offices") or [])}
    single_off = str(profile.get("office") or profile.get("department") or "").strip()
    if single_off:
        offices.add(single_off)
    if offices & {"11", "16", "17"}:
        return True
    groups = " ".join(str(g) for g in (profile.get("groups") or []))
    return any(k in groups for k in ("11-vedeni", "16-finance", "17-it", "statutar", "jednatel"))


def _user_can_send_posta(profile: Mapping[str, Any]) -> bool:
    """Odeslat koncept z `info@polarita.cz` v Režimu A smí výhradně jednatel (`1001`)."""
    approver = str(profile.get("employee_id") or profile.get("email") or "").strip()
    return info_posta.is_approved_executive(approver, profile=profile)


def _get_posta_store(backend: Any) -> Any:
    if hasattr(backend, "get_info_posta_backend"):
        return backend.get_info_posta_backend()
    return info_posta.PgInfoPostaBackend()


def _handle_posta_koncept(
    raw_body: bytes,
    content_type: str,
    backend: Any,
    profile: dict[str, Any],
    prefix: str,
) -> tuple[int, str, bytes]:
    if not _user_can_access_posta(profile):
        return _html_resp(403, "<h1>403 Přístup odepřen</h1><p>Pošta info@polarita.cz je přístupná vedení (11), kanceláři (16) a IT (17).</p>")

    form, _raw = _parse_post_payload(raw_body, content_type)
    action = (form.get("action") or "create_reply").strip()
    store = _get_posta_store(backend)
    actor = str(profile.get("employee_id") or profile.get("email") or "3602").strip()

    try:
        if action == "auto_reply":
            posta_id = int(form.get("posta_id") or "0")
            email_row = store.get_email(posta_id)
            if not email_row:
                return _render_posta_response(
                    backend, profile, prefix,
                    flash=f"Zpráva #{posta_id} nebyla nalezena.", flash_kind="err", status_code=404,
                )
            draft_data = info_posta.priprav_koncept_odpovedi(email_row, created_by=actor)
            created = store.create_draft(draft_data)
            return _render_posta_response(
                backend, profile, prefix, query={"filtr": ["koncepty"]},
                flash=(
                    f"ai koncept odpovědi #{created['id']} pro {created['to_addr']} byl uložen ve stavu "
                    "'Čeká na schválení' (Režim A — odesílá výhradně jednatel 1001)."
                ),
            )

        if action == "update_draft":
            koncept_id = int(form.get("koncept_id") or "0")
            to_addr = (form.get("to_addr") or "").strip()
            subject = (form.get("subject") or "").strip()
            body_text = (form.get("body_text") or "").strip()
            if not to_addr or not subject or not body_text:
                raise ValueError("Vyplňte příjemce, předmět i text konceptu.")
            info_posta._validate_recipient_email(to_addr)
            updated = store.update_draft(koncept_id, to_addr=to_addr, subject=subject, body_text=body_text)
            if not updated:
                raise ValueError(f"Koncept #{koncept_id} nebyl nalezen nebo už není ve stavu čekání na schválení.")
            return _render_posta_response(
                backend, profile, prefix, query={"filtr": ["koncepty"]},
                flash=f"Koncept #{koncept_id} byl aktualizován a čeká na schválení jednatele (1001).",
            )

        # create_reply nebo create_new
        posta_id_raw = (form.get("posta_id") or "").strip()
        posta_id_val: int | None = int(posta_id_raw) if posta_id_raw.isdigit() else None
        in_reply_to = ""
        if posta_id_val is not None:
            email_row = store.get_email(posta_id_val)
            if email_row:
                in_reply_to = str(email_row.get("message_id") or "")

        to_addr = (form.get("to_addr") or "").strip()
        subject = (form.get("subject") or "").strip()
        body_text = (form.get("body_text") or "").strip()
        if not to_addr or not subject or not body_text:
            raise ValueError("Vyplňte platného příjemce, předmět i text zprávy.")
        info_posta._validate_recipient_email(to_addr)

        created = store.create_draft({
            "posta_id": posta_id_val,
            "to_addr": to_addr,
            "subject": subject,
            "body_text": body_text,
            "in_reply_to": in_reply_to,
            "mode": info_posta.DEFAULT_SEND_MODE,
            "status": "ceka_na_schvaleni",
            "created_by": actor,
        })
        return _render_posta_response(
            backend, profile, prefix, query={"filtr": ["koncepty"]},
            flash=(
                f"Koncept #{created['id']} pro {created['to_addr']} byl uložen ke schválení (Režim A). "
                "E-mail nebyl odeslán — čeká na potvrzení jednatele (1001)."
            ),
        )
    except Exception as exc:
        return _render_posta_response(
            backend, profile, prefix,
            flash=f"Chyba ukládání konceptu: {exc}", flash_kind="err", status_code=400,
        )


def _handle_posta_odeslat(
    raw_body: bytes,
    content_type: str,
    backend: Any,
    profile: dict[str, Any],
    prefix: str,
) -> tuple[int, str, bytes]:
    if not _user_can_access_posta(profile):
        return _html_resp(403, "<h1>403 Přístup odepřen</h1>")
    if not _user_can_send_posta(profile):
        return _render_posta_response(
            backend, profile, prefix, query={"filtr": ["koncepty"]},
            flash="Režim A (draft_approval): schválit a odeslat e-mail z info@polarita.cz smí výhradně jednatel (1001).",
            flash_kind="err", status_code=403,
        )

    form, _raw = _parse_post_payload(raw_body, content_type)
    action = (form.get("action") or "approve_send").strip()
    store = _get_posta_store(backend)
    approver = str(profile.get("employee_id") or profile.get("email") or "").strip()

    try:
        koncept_id = int(form.get("koncept_id") or "0")
        if koncept_id <= 0:
            raise ValueError("Chybí platné ID konceptu.")

        if action == "reject":
            store.mark_draft_rejected(koncept_id, approved_by=approver)
            return _render_posta_response(
                backend, profile, prefix, query={"filtr": ["koncepty"]},
                flash=f"Koncept #{koncept_id} byl zamítnut a nebude odeslán.",
            )

        # Pokud jednatel upravil pole přímo před kliknutím na Schválit a odeslat, nejprve je uložíme
        if form.get("to_addr") and form.get("subject") and form.get("body_text"):
            info_posta._validate_recipient_email(form["to_addr"])
            store.update_draft(
                koncept_id,
                to_addr=form["to_addr"],
                subject=form["subject"],
                body_text=form["body_text"],
            )

        cfg = info_posta.load_forpsi_config()
        sent = info_posta.odesli_schvaleny_koncept(
            koncept_id,
            approved_by=approver,
            config=cfg,
            backend=store,
            profile=profile,
        )
        return _render_posta_response(
            backend, profile, prefix, query={"filtr": ["koncepty"]},
            flash=(
                f"Koncept #{koncept_id} schválen jednatelem ({approver}) a úspěšně odeslán z {cfg.user} "
                f"na {sent['to_addr']} (Message-ID: {sent['smtp_message_id']})."
            ),
        )
    except PermissionError as exc:
        return _render_posta_response(
            backend, profile, prefix, query={"filtr": ["koncepty"]},
            flash=str(exc), flash_kind="err", status_code=403,
        )
    except Exception as exc:
        return _render_posta_response(
            backend, profile, prefix, query={"filtr": ["koncepty"]},
            flash=f"Odeslání konceptu selhalo: {exc}", flash_kind="err", status_code=400,
        )


def _handle_posta_synchronizovat(
    raw_body: bytes,
    content_type: str,
    backend: Any,
    profile: dict[str, Any],
    prefix: str,
) -> tuple[int, str, bytes]:
    if not _user_can_access_posta(profile):
        return _html_resp(403, "<h1>403 Přístup odepřen</h1>")

    store = _get_posta_store(backend)
    try:
        cfg = info_posta.load_forpsi_config()
        res = info_posta.sync_info_mailbox(config=cfg, backend=store, enable_ocr=True)
        ocr_info = res.get("ocr") or {}
        flash_msg = (
            f"Synchronizace z Forpsi dokončena (read-only IMAP, BODY.PEEK[], od {res['since_date']}): "
            f"ve schránce {res['total_matching_uids']} zpráv, nově staženo {res['fetched_new']}, "
            f"vloženo {res['inserted_new']}, OCR faktur zpracováno: {ocr_info.get('ingested', 0)}."
        )
        if res.get("errors"):
            flash_msg += f" Upozornění ({len(res['errors'])}): {res['errors'][0]}"
        return _render_posta_response(backend, profile, prefix, flash=flash_msg, flash_kind="ok")
    except Exception as exc:
        return _render_posta_response(
            backend, profile, prefix,
            flash=f"Synchronizace z Forpsi selhala: {exc}", flash_kind="err", status_code=502,
        )


def _compute_isds_password_days_left(exp_raw: Any) -> int | None:
    raw = str(exp_raw or "").strip()[:10]
    if not _DATE_RE.match(raw):
        return None
    try:
        exp_d = date.fromisoformat(raw)
    except ValueError:
        return None
    return (exp_d - datetime.now(ZoneInfo("Europe/Prague")).date()).days


def _render_isds_live_card(backend: Any) -> str:
    if hasattr(backend, "get_isds_live_overview"):
        overview = backend.get_isds_live_overview(limit=20)
    else:
        overview = {
            "available": False,
            "databox_id": "w9bbdva",
            "password_expires_at": "",
            "password_days_left": None,
            "last_run": None,
            "stats": {"celkem": 0, "p1": 0, "camel": 0},
            "messages": [],
        }

    databox_id = str(overview.get("databox_id") or "w9bbdva")
    last_run = overview.get("last_run") if isinstance(overview.get("last_run"), Mapping) else None
    stats = overview.get("stats") if isinstance(overview.get("stats"), Mapping) else {}
    msgs = overview.get("messages") or []

    run_status = str((last_run or {}).get("status") or "").strip() or "Čeká na první běh"
    isds_mode = str((last_run or {}).get("isds_mode") or "paused").strip()
    env_mode = str((last_run or {}).get("env_mode") or "czebox").strip()
    finished_at = str((last_run or {}).get("finished_at") or "").strip()[:19].replace("T", " ")

    if run_status == "OK":
        status_cls = "badge-ok"
    elif run_status in {"PAUSED_NO_CREDENTIALS", "PAUSED_BY_POLICY", "Čeká na první běh"}:
        status_cls = "badge-warn"
    else:
        status_cls = "badge-err"

    exp_raw = str(overview.get("password_expires_at") or "").strip()
    days_left = overview.get("password_days_left")
    if exp_raw:
        if days_left is None:
            pw_html = f"<code>{_esc(exp_raw)}</code>"
        else:
            pw_cls = "badge-err" if days_left <= 7 else ("badge-warn" if days_left <= 14 else "badge-ok")
            pw_html = f"<code>{_esc(exp_raw)}</code> <span class='badge {pw_cls}'>{int(days_left)} dní</span>"
    else:
        pw_html = "<span class='badge'>nezjištěno</span>"

    pause_note = ""
    if isds_mode != "active_readonly" or run_status in {"PAUSED_NO_CREDENTIALS", "PAUSED_BY_POLICY"}:
        pause_note = (
            "<div class='alert' style='margin-top:10px;margin-bottom:8px'>"
            "Režim ISDS je bezpečně pozastaven (nulová síťová komunikace). "
            "Pro jednorázové vložení údajů pověřené osoby do trezoru OpenBao spusťte lokálně: "
            "<code>sudo /usr/local/sbin/polarita-isds-aktivace</code>."
            "</div>"
        )
    if not overview.get("available") and overview.get("error"):
        pause_note += (
            f"<div class='alert alert-err' style='margin-top:8px'>ISDS přehled není momentálně dostupný: "
            f"{_esc(str(overview.get('error')))}</div>"
        )

    rows_html: list[str] = []
    for m in msgs:
        dm_id = str(m.get("dm_id") or "")
        s_name = str(m.get("sender_name") or "").strip()
        s_id = str(m.get("sender_id") or "").strip()
        annot = str(m.get("annotation_sanitized") or "").strip()
        prio = str(m.get("priority") or "P2").strip()
        prio_cls = "badge-err" if prio == "P1" else ("badge-warn" if prio == "P2" else "badge")
        agent_id = str(m.get("target_agent_id") or "3602").strip()
        case_id = str(m.get("case_id") or "").strip()
        fikce = str(m.get("fikce_doruceni_at") or "")[:10]
        deadline = str(m.get("legal_deadline_at") or "")[:10]
        sha = str(m.get("zfo_sha256") or "")
        sha_short = sha[:12] if sha else "-"
        camel_badge = " <span class='badge badge-err'>CaMeL!</span>" if bool(m.get("camel_flagged")) else ""
        case_html = f"<br><small>Spis: <code>{_esc(case_id)}</code></small>" if case_id else ""
        sender_html = f"<strong>{_esc(s_name or s_id)}</strong>" + (f"<br><code>{_esc(s_id)}</code>" if s_id else "")
        rows_html.append(
            "<tr>"
            f"<td><code>{_esc(dm_id)}</code></td>"
            f"<td>{sender_html}</td>"
            f"<td>{_esc(annot)}{camel_badge}</td>"
            f"<td><span class='badge {prio_cls}'>{_esc(prio)}</span> <small>ai <code>{_esc(agent_id)}</code></small>{case_html}</td>"
            f"<td><small>Fikce: <code>{_esc(fikce or '-')}</code><br>Lhůta: <code>{_esc(deadline or '-')}</code></small></td>"
            f"<td><code title='{_esc(sha)}'>{_esc(sha_short)}</code></td>"
            "</tr>"
        )

    table_html = (
        "<table><thead><tr><th>dmID</th><th>Odesílatel</th><th>Věc (sanitizováno)</th>"
        "<th>Priorita / ai / Spis</th><th>Zákonné lhůty</th><th>SHA-256 (.zfo)</th></tr></thead>"
        f"<tbody>{''.join(rows_html)}</tbody></table>"
        if rows_html
        else "<p style='margin-top:8px'><small>V databázi zatím nejsou žádné stažené datové zprávy.</small></p>"
    )

    last_run_disp = f"<code>{_esc(finished_at)}</code>" if finished_at else "<small>dosud nespustěno</small>"
    return f"""
    <div class="card">
      <h2>Datová schránka ISDS (<code>{_esc(databox_id)}</code>)</h2>
      <p>Přísně <strong>Read-Only</strong> příjem (odesílání v kódu zamčeno), 10letý WORM archiv <code>.zfo</code> kompatibilní s <a href="https://www.datovka.cz/cs/" target="_blank" rel="noopener">CZ.NIC Datovkou</a> v <code>/srv/polarita/data/legal-archive/test/datova-schranka-zfo-10let</code> (denní synchronizace <code>06:50</code>).</p>
      <div class="row" style="gap:10px;margin-bottom:8px">
        <span>Stav synchronizace: <span class="badge {status_cls}">{_esc(run_status)}</span></span>
        <span>Režim: <code>{_esc(isds_mode)}</code> / <code>{_esc(env_mode)}</code></span>
        <span>Poslední běh: {last_run_disp}</span>
        <span>Platnost hesla: {pw_html}</span>
      </div>
      <div class="row" style="gap:10px;margin-bottom:4px">
        <span class="badge">Zpráv celkem: {int(stats.get('celkem') or 0)}</span>
        <span class="badge {'badge-err' if int(stats.get('p1') or 0) else ''}">Priorita P1: {int(stats.get('p1') or 0)}</span>
        <span class="badge {'badge-err' if int(stats.get('camel') or 0) else 'badge-ok'}">CaMeL příznaky: {int(stats.get('camel') or 0)}</span>
      </div>
      {pause_note}
      {table_html}
    </div>
    """


def _render_posta_response(
    backend: Any,
    profile: dict[str, Any],
    prefix: str,
    *,
    query: Mapping[str, list[str]] | None = None,
    flash: str = "",
    flash_kind: str = "ok",
    status_code: int = 200,
) -> tuple[int, str, bytes]:
    if not _user_can_access_posta(profile):
        return _html_resp(403, "<h1>403 Přístup odepřen</h1><p>Sekce /posta je přístupná vedení (11), kanceláři (16) a IT bezpečnosti (17).</p>")

    p = prefix.rstrip("/")
    qmap = query or {}
    filtr = (qmap.get("filtr") or ["vse"])[0].strip().lower()
    if filtr not in {"vse", "klienti", "faktury", "koncepty", "automaty"}:
        filtr = "vse"
    search_q = (qmap.get("q") or [""])[0].strip()

    store = _get_posta_store(backend)
    stats = store.get_stats()
    pending_drafts = store.list_drafts(status="ceka_na_schvaleni", limit=40)
    all_drafts = store.list_drafts(limit=40)
    emails = [] if filtr == "koncepty" else store.list_emails(filtr=filtr, search=search_q, limit=120)
    can_send = _user_can_send_posta(profile)

    def _tab_btn(key: str, label: str, count: int) -> str:
        cls = "btn" if filtr == key else "btn btn-sec"
        href = f"{p}/posta?filtr={key}" + (f"&q={quote(search_q)}" if search_q else "")
        return f'<a class="{cls}" href="{_esc(href)}">{_esc(label)} ({count})</a>'

    tabs_html = "".join([
        _tab_btn("vse", "Vše", stats.get("celkem", 0)),
        _tab_btn("klienti", "Klienti & Poptávky", stats.get("klienti_poptavky", 0)),
        _tab_btn("faktury", "Faktury", stats.get("faktura_ocr", 0)),
        _tab_btn("koncepty", "Koncepty ke schválení", stats.get("koncepty_cekajici", 0)),
        _tab_btn("automaty", "Automatické / Notifikace", stats.get("automat_notifikace", 0)),
    ])

    # Koncepty ke schválení (Režim A)
    draft_cards: list[str] = []
    for d in pending_drafts:
        did = int(d["id"])
        send_controls = (
            f'<button class="btn" type="submit" formaction="{_esc(p)}/posta/odeslat" '
            f'name="action" value="approve_send" '
            f'onclick="return confirm(\'Opravdu schválit a ihned odeslat tento e-mail z info@polarita.cz?\');">'
            f'Schválit a odeslat z info@polarita.cz</button>'
            f'<button class="btn btn-danger" type="submit" formaction="{_esc(p)}/posta/odeslat" '
            f'name="action" value="reject">Zamítnout koncept</button>'
            if can_send
            else '<span class="badge badge-warn">Odeslání v Režimu A vyžaduje přihlášení jednatele (1001)</span>'
        )
        posta_ref = f" · odpověď na zprávu #{int(d['posta_id'])}" if d.get("posta_id") else " · nový odchozí e-mail"
        draft_cards.append(
            f"<div style='border:1px solid #fcd34d;background:#fffbeb;border-radius:10px;padding:12px 14px;margin-bottom:12px'>"
            f"<div class='row' style='justify-content:space-between;margin-bottom:8px'>"
            f"<div><strong>Koncept #{did}</strong>{_esc(posta_ref)} · vytvořil: <code>{_esc(d.get('created_by') or '3602')}</code></div>"
            f"<span class='badge badge-warn'>Režim A: čeká na schválení jednatele (1001)</span>"
            f"</div>"
            f"<form method='post' action='{_esc(p)}/posta/koncept'>"
            f"<input type='hidden' name='koncept_id' value='{did}'>"
            f"<div class='fgrid'>"
            f"<div><label>Příjemce (To)</label><input name='to_addr' type='email' required value='{_esc(d.get('to_addr') or '')}'></div>"
            f"<div><label>Předmět (Subject)</label><input name='subject' type='text' required value='{_esc(d.get('subject') or '')}'></div>"
            f"</div>"
            f"<div style='margin-bottom:10px'><label style='display:block;font-size:12px;font-weight:600;color:var(--muted);margin-bottom:4px'>Text e-mailu (před odesláním lze upravit)</label>"
            f"<textarea name='body_text' rows='7' required>{_esc(d.get('body_text') or '')}</textarea></div>"
            f"<div class='row'>"
            f"<button class='btn btn-sec' type='submit' name='action' value='update_draft'>Uložit úpravu konceptu</button>"
            f"{send_controls}"
            f"</div></form></div>"
        )

    pending_section_html = ""
    if draft_cards or filtr == "koncepty":
        inner_drafts = "".join(draft_cards) if draft_cards else "<p>Aktuálně nečeká žádný koncept na schválení jednatele.</p>"
        pending_section_html = f"""
        <div class="card" style="border-color:#fcd34d">
          <h2>Koncepty ke schválení — Režim A (<code>draft_approval</code>)</h2>
          <p>Žádný e-mail se z <code>info@polarita.cz</code> neodešle automaticky. Každý koncept vyžaduje explicitní schválení jednatele (<code>1001</code>).</p>
          {inner_drafts}
        </div>
        """

    # Historie odeslaných / zamítnutých konceptů
    history_drafts = [d for d in all_drafts if d.get("status") != "ceka_na_schvaleni"]
    history_section_html = ""
    if history_drafts and (filtr == "koncepty" or len(history_drafts) > 0):
        h_rows = []
        for d in history_drafts[:20]:
            lbl, cls = _POSTA_DRAFT_STATUS_META.get(str(d.get("status") or ""), (str(d.get("status") or ""), "badge"))
            err = f"<br><small style='color:#991b1b'>{_esc(d.get('error_detail'))}</small>" if d.get("error_detail") else ""
            mid = f"<br><small><code>{_esc(d.get('smtp_message_id'))}</code></small>" if d.get("smtp_message_id") else ""
            h_rows.append(
                "<tr>"
                f"<td>#{int(d['id'])}<br><small>{_esc(d.get('created_cz') or str(d.get('created_at') or '')[:16])}</small></td>"
                f"<td><code>{_esc(d.get('to_addr') or '')}</code></td>"
                f"<td><strong>{_esc(d.get('subject') or '')}</strong>{mid}{err}</td>"
                f"<td><span class='badge {cls}'>{_esc(lbl)}</span></td>"
                f"<td><code>{_esc(d.get('approved_by') or '—')}</code></td>"
                "</tr>"
            )
        history_section_html = f"""
        <div class="card">
          <h2>Historie schválených a odeslaných e-mailů z <code>info@polarita.cz</code></h2>
          <table>
            <thead><tr><th># / Čas</th><th>Příjemce</th><th>Předmět / SMTP ID</th><th>Stav</th><th>Schválil</th></tr></thead>
            <tbody>{''.join(h_rows)}</tbody>
          </table>
        </div>
        """

    # Seznam zpráv ze schránky
    messages_section_html = ""
    if filtr != "koncepty":
        msg_rows: list[str] = []
        for em in emails:
            eid = int(em["id"])
            cat = str(em.get("category") or "komunikace_klient")
            cat_lbl, cat_cls = _POSTA_CATEGORY_META.get(cat, (cat, "badge"))
            prio = str(em.get("priority") or "P3")
            prio_cls = "badge-err" if prio == "P1" else ("badge-warn" if prio == "P2" else "badge")
            agent_id = str(em.get("target_agent_id") or "3602")
            agent_name = info_posta.AGENT_NAMES.get(agent_id, "Anna Sedláčková")
            att_list = em.get("attachment_names") or []
            if isinstance(att_list, str):
                try:
                    att_list = json.loads(att_list)
                except Exception:
                    att_list = []
            att_html = ""
            if att_list:
                att_badges = " ".join(f"<span class='badge' style='background:#f1f5f9;color:#334155'>📎 {_esc(a)}</span>" for a in att_list[:6])
                att_html = f"<div style='margin-top:4px'>{att_badges}</div>"
            ocr_html = ""
            if em.get("ocr_invoice_id"):
                inv_id = str(em["ocr_invoice_id"])
                ocr_html = f"<div style='margin-top:4px'><a class='badge badge-ok' style='text-decoration:none' href='{_esc(p)}/ocr-faktur?invoice_id={quote(inv_id)}'>OCR faktura: {_esc(inv_id)} →</a></div>"
            camel_html = (
                "<div style='margin-top:4px'><span class='badge badge-err'>CaMeL: podezření na prompt-injection</span></div>"
                if em.get("camel_flagged")
                else ""
            )
            received_disp = str(em.get("received_cz") or str(em.get("received_at") or "")[:16].replace("T", " "))
            from_disp = str(em.get("from_name") or "").strip()
            from_addr = str(em.get("from_addr") or "").strip()
            orig_subj = str(em.get("subject") or "(bez předmětu)").strip()
            reply_subj = orig_subj if orig_subj.lower().startswith("re:") else f"Re: {orig_subj}"
            body_text = str(em.get("body_text") or em.get("body_preview") or "")
            preview_short = str(em.get("body_preview") or "")[:180]
            st_lbl = str(em.get("status") or "nova")
            st_cls = "badge-ok" if st_lbl == "odpovezeno" else ("badge-warn" if st_lbl == "koncept_pripraven" else "badge")

            msg_rows.append(
                "<tr>"
                f"<td style='white-space:nowrap'><small>{_esc(received_disp)}</small><br><span class='badge {st_cls}'>{_esc(st_lbl)}</span></td>"
                f"<td><strong>{_esc(from_disp or from_addr)}</strong><br><code>{_esc(from_addr)}</code></td>"
                f"<td><strong>{_esc(orig_subj)}</strong><br><small style='color:#475569'>{_esc(preview_short)}</small>{att_html}{ocr_html}{camel_html}</td>"
                f"<td><span class='badge {cat_cls}'>{_esc(cat_lbl)}</span> <span class='badge {prio_cls}'>{_esc(prio)}</span><br>"
                f"<small>ai: <code>{_esc(agent_id)}</code> {_esc(agent_name)}</small></td>"
                f"<td style='min-width:260px'>"
                f"<details><summary style='cursor:pointer;font-weight:600;color:#0b5fff'>Otevřít text &amp; odpovědět</summary>"
                f"<pre style='white-space:pre-wrap;max-height:260px;overflow-y:auto;margin:8px 0'>{_esc(body_text)}</pre>"
                f"<form method='post' action='{_esc(p)}/posta/koncept' style='margin-bottom:8px'>"
                f"<input type='hidden' name='action' value='auto_reply'>"
                f"<input type='hidden' name='posta_id' value='{eid}'>"
                f"<button class='btn' type='submit'>Vygenerovat ai návrh odpovědi (Režim A)</button>"
                f"</form>"
                f"<form method='post' action='{_esc(p)}/posta/koncept' style='border-top:1px solid var(--line);padding-top:8px'>"
                f"<input type='hidden' name='action' value='create_reply'>"
                f"<input type='hidden' name='posta_id' value='{eid}'>"
                f"<div style='margin-bottom:6px'><label style='font-size:11.5px;font-weight:600;color:var(--muted)'>Příjemce</label><input name='to_addr' type='email' required value='{_esc(from_addr)}'></div>"
                f"<div style='margin-bottom:6px'><label style='font-size:11.5px;font-weight:600;color:var(--muted)'>Předmět</label><input name='subject' type='text' required value='{_esc(reply_subj)}'></div>"
                f"<div style='margin-bottom:6px'><label style='font-size:11.5px;font-weight:600;color:var(--muted)'>Vlastní koncept odpovědi</label><textarea name='body_text' rows='4' required placeholder='Dobrý den, ...'></textarea></div>"
                f"<button class='btn btn-sec' type='submit'>Uložit vlastní koncept ke schválení</button>"
                f"</form></details></td>"
                "</tr>"
            )
        if not msg_rows:
            msg_rows.append("<tr><td colspan='5'>Pro zvolený filtr nebo hledaný výraz nebyly nalezeny žádné zprávy.</td></tr>")

        messages_section_html = f"""
        <div class="card">
          <h2>Příchozí pošta <code>info@polarita.cz</code> (od 1. 12. 2026 · zobrazeno {len(emails)})</h2>
          <p>Čteno přísně v režimu <code>readonly=True</code> + <code>BODY.PEEK[]</code> — schránka u Forpsi zůstává 100 % nedotčená.</p>
          <table>
            <thead><tr><th>Přijato / Stav</th><th>Odesílatel</th><th>Předmět, náhled &amp; přílohy</th><th>Kategorie / ai</th><th>Obsah &amp; odpověď</th></tr></thead>
            <tbody>{''.join(msg_rows)}</tbody>
          </table>
        </div>
        """

    isds_card_html = _render_isds_live_card(backend)
    body = f"""
    <div class="grid" style="grid-template-columns:repeat(auto-fit,minmax(160px,1fr))">
      <div class="card" style="margin-bottom:0;padding:12px 14px"><div style="font-size:11.5px;font-weight:700;color:var(--muted);text-transform:uppercase">Celkem zpráv</div><strong style="font-size:24px">{stats.get('celkem', 0)}</strong></div>
      <div class="card" style="margin-bottom:0;padding:12px 14px"><div style="font-size:11.5px;font-weight:700;color:var(--muted);text-transform:uppercase">Klienti &amp; Poptávky</div><strong style="font-size:24px;color:#0b5fff">{stats.get('klienti_poptavky', 0)}</strong></div>
      <div class="card" style="margin-bottom:0;padding:12px 14px"><div style="font-size:11.5px;font-weight:700;color:var(--muted);text-transform:uppercase">Faktury (OCR)</div><strong style="font-size:24px;color:#0f766e">{stats.get('faktura_ocr', 0)}</strong></div>
      <div class="card" style="margin-bottom:0;padding:12px 14px"><div style="font-size:11.5px;font-weight:700;color:var(--muted);text-transform:uppercase">Koncepty ke schválení</div><strong style="font-size:24px;color:#b45309">{stats.get('koncepty_cekajici', 0)}</strong></div>
      <div class="card" style="margin-bottom:0;padding:12px 14px"><div style="font-size:11.5px;font-weight:700;color:var(--muted);text-transform:uppercase">Automatické</div><strong style="font-size:24px">{stats.get('automat_notifikace', 0)}</strong></div>
      <div class="card" style="margin-bottom:0;padding:12px 14px"><div style="font-size:11.5px;font-weight:700;color:var(--muted);text-transform:uppercase">CaMeL příznak</div><strong style="font-size:24px;color:{'#b91c1c' if stats.get('camel_flagged', 0) else '#0f766e'}">{stats.get('camel_flagged', 0)}</strong></div>
    </div>

    <div class="card" style="margin-top:14px">
      <div class="row" style="justify-content:space-between;margin-bottom:10px">
        <div class="row">{tabs_html}</div>
        <form method="post" action="{_esc(p)}/posta/synchronizovat" style="margin:0">
          <button class="btn" type="submit">Načíst nové e-maily teď</button>
        </form>
      </div>
      <form method="get" action="{_esc(p)}/posta" class="row" style="margin-bottom:10px">
        <input type="hidden" name="filtr" value="{_esc(filtr)}">
        <input name="q" type="search" value="{_esc(search_q)}" placeholder="Hledat odesílatele, předmět, text nebo OCR ID faktury..." style="max-width:440px">
        <button class="btn btn-sec" type="submit">Hledat</button>
        {f'<a class="btn btn-sec" href="{_esc(p)}/posta?filtr={_esc(filtr)}">Zrušit filtr</a>' if search_q else ''}
      </form>
      <details>
        <summary style="cursor:pointer;font-weight:600;color:#0b5fff">Napsat nový e-mail z info@polarita.cz (Režim A — přes schválení jednatele 1001)</summary>
        <form method="post" action="{_esc(p)}/posta/koncept" style="margin-top:10px">
          <input type="hidden" name="action" value="create_new">
          <div class="fgrid">
            <div><label>Příjemce (To)</label><input name="to_addr" type="email" required placeholder="klient@firma.cz"></div>
            <div><label>Předmět</label><input name="subject" type="text" required placeholder="Nabídka revize elektroinstalace — Polarita s.r.o."></div>
          </div>
          <div style="margin-bottom:10px">
            <label style="display:block;font-size:12px;font-weight:600;color:var(--muted);margin-bottom:4px">Text nového e-mailu</label>
            <textarea name="body_text" rows="5" required placeholder="Dobrý den,&#10;&#10;...&#10;&#10;S pozdravem,&#10;Polarita s.r.o.&#10;Tel.: +420 217 217 314 | info@polarita.cz"></textarea>
          </div>
          <button class="btn" type="submit">Uložit nový e-mail jako koncept ke schválení (Režim A)</button>
        </form>
      </details>
    </div>

    {isds_card_html}
    {pending_section_html}
    {messages_section_html}
    {history_section_html}
    """
    return _html_resp(
        status_code,
        _render_page(
            "Pošta info@polarita.cz",
            "Ostrá firemní schránka Forpsi (read-only IMAP) · Režim A schvalované odesílání",
            body,
            prefix=prefix,
            profile=profile,
            flash=flash,
            flash_kind=flash_kind,
        ),
    )
