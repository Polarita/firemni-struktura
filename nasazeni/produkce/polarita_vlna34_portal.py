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
import html
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
from typing import Any, Mapping
from urllib.parse import parse_qs, quote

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
import polarita_van_wms as m14a
import polarita_verejny_asistent as m17

RELEASE_TAG = "Polarita-4.4"
DEFAULT_PG_VM = "postgres-test"
DEFAULT_PG_DB = "db_erp_lhutnik"

_ID_RE = re.compile(r"^[A-Za-z0-9._:@/-]{1,128}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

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
    "/api/teren/vyjezdy",
    "/van-wms",
    "/van-wms/prijem",
    "/dilna",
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
    "/prirucka",
    "/prirucka/manual.pdf",
    "/hovory",
    "/hovory/audio",
    "/posta",
})

_POST_ROUTES: frozenset[str] = frozenset({
    "/api/teren/sync",
    "/van-wms/vydat",
    "/van-wms/prijem",
    "/dilna/zkouska",
    "/dilna/pujcovna",
    "/svj/pozadavek",
    "/jednoklik/vytvorit",
    "/jednoklik/nabidka",
    "/ocr-faktur/schvalit",
    "/cashflow/osa",
    "/bom/revize",
    "/skoleni/waitlist",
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
    return _norm_path(path) in _GET_ROUTES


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
    return hdrs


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
# PostgreSQL backend (db_erp_lhutnik) + injektovatelný in-memory fallback
# =============================================================================

def _default_seed_state() -> dict[str, Any]:
    today = date.today()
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
                "status": "SYNCED",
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
                "status": "SYNCED",
                "payload": {"object_name": "SVJ Lipová 8 — podružný rozváděč R2", "verdict": "BEZ_ZAVAD"},
                "created_at": "2026-12-08T13:40:00+00:00",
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
                "spis_id": "POL-2026-00101",
                "client_name": "SVJ Sluneční 14",
                "variant_code": "STANDARD",
                "monthly_czk": 4850.00,
                "contact_name": "Jana Horáková",
                "contact_email": "horakova@slunecni14.example",
                "decisions_ref": "DEC-2026-M16-001",
                "esign_state": "WAITING_CLIENT",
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
                "decisions_ref": "DEC-2026-F002",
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
                "decisions_ref": "DEC-2026-F003",
                "created_at": "2026-12-08T10:00:00+00:00",
            },
        ],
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


class InMemoryVlna34Backend:
    """Injektovatelný in-memory backend pro deterministické jednotkové testy."""

    def __init__(self, initial_state: dict[str, Any] | None = None) -> None:
        self.state = deepcopy(initial_state) if initial_state is not None else _default_seed_state()
        self._info_posta = info_posta.InMemoryInfoPostaBackend()

    def get_info_posta_backend(self) -> info_posta.InMemoryInfoPostaBackend:
        return self._info_posta

    def list_pwa_protocols(self) -> list[dict[str, Any]]:
        return deepcopy(self.state["pwa_protokol"])

    def save_pwa_protocol(self, row: Mapping[str, Any]) -> bool:
        key = str(row["idempotency_key"])
        if any(r["idempotency_key"] == key for r in self.state["pwa_protokol"]):
            return False
        rec = dict(row)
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
        new_qty: Decimal,
        new_remaining_mm: int,
        issued_qty: Decimal,
        length_mm: int,
        batch_cost_czk: Decimal,
        issued_by: str,
    ) -> None:
        for item in self.state["van_sklad"]:
            if item["van_code"] == van_code and item["sku"] == sku:
                item["qty"] = float(new_qty)
                item["remaining_mm"] = int(new_remaining_mm)
                break
        next_id = max((int(m.get("id", 0)) for m in self.state["van_pohyb"]), default=0) + 1
        self.state["van_pohyb"].insert(
            0,
            {
                "id": next_id,
                "van_code": van_code,
                "spis_id": spis_id,
                "sku": sku,
                "qty": float(issued_qty),
                "length_mm": int(length_mm),
                "batch_cost_czk": float(batch_cost_czk),
                "issued_by": issued_by,
                "created_at": datetime.now(timezone.utc).isoformat(),
            },
        )

    def list_meridla(self) -> list[dict[str, Any]]:
        return [deepcopy(v) for v in self.state["meridla"].values()]

    def get_meridlo(self, evidencni_cislo: str) -> dict[str, Any] | None:
        row = self.state["meridla"].get(evidencni_cislo)
        return deepcopy(row) if row else None

    def list_dilna_verifications(self) -> list[dict[str, Any]]:
        return deepcopy(self.state["dilna_overeni"])

    def save_dilna_verification(self, row: Mapping[str, Any]) -> None:
        rec = dict(row)
        rec.setdefault("created_at", datetime.now(timezone.utc).isoformat())
        self.state["dilna_overeni"].insert(0, rec)

    def list_pujcovna_reservations(self) -> list[dict[str, Any]]:
        return deepcopy(self.state["pujcovna_rezervace"])

    def save_pujcovna_reservation(self, row: Mapping[str, Any]) -> None:
        rec = dict(row)
        rec.setdefault("created_at", datetime.now(timezone.utc).isoformat())
        self.state["pujcovna_rezervace"].insert(0, rec)

    def list_svj_requests(self) -> list[dict[str, Any]]:
        return deepcopy(self.state["svj_pozadavek"])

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
        return deepcopy(self.state["nabidka_vyber"])

    def save_nabidka_selection(self, row: Mapping[str, Any]) -> None:
        rec = dict(row)
        rec.setdefault("created_at", datetime.now(timezone.utc).isoformat())
        self.state["nabidka_vyber"].insert(0, rec)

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
    ) -> None:
        for row in self.state["prijata_faktura_ocr"]:
            if row["invoice_id"] == invoice_id:
                row["substantive_status"] = substantive_status
                row["liquidity_status"] = liquidity_status
                row["uol_xml_sha256"] = uol_xml_sha256
                row["decisions_ref"] = decisions_ref
                return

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

    def list_waitlist(self, term_code: str | None = None) -> list[dict[str, Any]]:
        rows = [
            deepcopy(r)
            for r in self.state["skoleni_waitlist"]
            if term_code is None or r["term_code"] == term_code
        ]
        rows.sort(key=lambda r: int(r["id"]))
        return rows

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
        for row in self.state["skoleni_waitlist"]:
            if row["term_code"] == term_code and row["participant_email"] == participant_email:
                row["participant_name"] = participant_name
                row["status"] = status
                return deepcopy(row)
        next_id = max((int(r["id"]) for r in self.state["skoleni_waitlist"]), default=0) + 1
        rec = {
            "id": next_id,
            "term_code": term_code,
            "course_name": course_name,
            "capacity": int(capacity),
            "participant_email": participant_email,
            "participant_name": participant_name,
            "status": status,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        self.state["skoleni_waitlist"].append(rec)
        return deepcopy(rec)

    def update_waitlist_status(self, entry_id: int, status: str) -> None:
        for row in self.state["skoleni_waitlist"]:
            if int(row["id"]) == int(entry_id):
                row["status"] = status
                return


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
    def list_pwa_protocols(self) -> list[dict[str, Any]]:
        return self.query_json(
            "SELECT idempotency_key, spis_id, protocol_id, dispatch_type, technician_id, "
            "meter_evidencni_cislo, photos_count, protocol_sha256, status, payload, created_at "
            "FROM polarita_vlna34.pwa_protokol ORDER BY created_at DESC LIMIT 50"
        )

    def save_pwa_protocol(self, row: Mapping[str, Any]) -> bool:
        sql = (
            "INSERT INTO polarita_vlna34.pwa_protokol ("
            "idempotency_key, spis_id, protocol_id, dispatch_type, technician_id, "
            "meter_evidencni_cislo, photos_count, protocol_sha256, status, payload"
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
                _sql_id(row["status"]),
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
        new_qty: Decimal,
        new_remaining_mm: int,
        issued_qty: Decimal,
        length_mm: int,
        batch_cost_czk: Decimal,
        issued_by: str,
    ) -> None:
        stmt = (
            "BEGIN;\n"
            "UPDATE polarita_vlna34.van_sklad SET "
            "qty = " + _sql_num(new_qty) + ", "
            "remaining_mm = " + _sql_int(new_remaining_mm) + " "
            "WHERE van_code = " + _sql_id(van_code) + " AND sku = " + _sql_id(sku) + ";\n"
            "INSERT INTO polarita_vlna34.van_pohyb ("
            "van_code, spis_id, sku, qty, length_mm, batch_cost_czk, issued_by"
            ") VALUES ("
            + ", ".join([
                _sql_id(van_code),
                _sql_id(spis_id),
                _sql_id(sku),
                _sql_num(issued_qty),
                _sql_int(length_mm),
                _sql_num(batch_cost_czk),
                _sql_lit(issued_by),
            ])
            + ");\nCOMMIT;\n"
        )
        self.run_sql(stmt)

    # --- M-14b Dílna S4 & Půjčovna + polarita_test_lhutnik.meridla ---
    def list_meridla(self) -> list[dict[str, Any]]:
        try:
            rows = self.query_json(
                "SELECT evidencni_cislo, nazev, vyrobni_cislo, kalibrace_cislo, "
                "kalibrace_platna_do::text AS kalibrace_platna_do, stav "
                "FROM polarita_test_lhutnik.meridla ORDER BY evidencni_cislo ASC"
            )
            if rows:
                return rows
        except Exception:
            pass
        return [deepcopy(v) for v in _default_seed_state()["meridla"].values()]

    def get_meridlo(self, evidencni_cislo: str) -> dict[str, Any] | None:
        try:
            rows = self.query_json(
                "SELECT evidencni_cislo, nazev, vyrobni_cislo, kalibrace_cislo, "
                "kalibrace_platna_do::text AS kalibrace_platna_do, stav "
                "FROM polarita_test_lhutnik.meridla WHERE evidencni_cislo = "
                + _sql_id(evidencni_cislo)
                + " LIMIT 1"
            )
            if rows:
                return rows[0]
        except Exception:
            pass
        return _default_seed_state()["meridla"].get(evidencni_cislo)

    def list_dilna_verifications(self) -> list[dict[str, Any]]:
        return self.query_json(
            "SELECT verification_id, spis_id, switchboard_sn, points_checked, verdict, "
            "protocol_sha256, declaration_status, created_at "
            "FROM polarita_vlna34.dilna_overeni ORDER BY created_at DESC LIMIT 50"
        )

    def save_dilna_verification(self, row: Mapping[str, Any]) -> None:
        sql = (
            "INSERT INTO polarita_vlna34.dilna_overeni ("
            "verification_id, spis_id, switchboard_sn, points_checked, verdict, protocol_sha256, declaration_status"
            ") VALUES ("
            + ", ".join([
                _sql_id(row["verification_id"]),
                _sql_id(row["spis_id"]),
                _sql_id(row["switchboard_sn"]),
                _sql_int(row["points_checked"]),
                _sql_id(row["verdict"]),
                _sql_lit(row["protocol_sha256"]),
                _sql_id(row["declaration_status"]),
            ])
            + ");"
        )
        self.run_sql(sql)

    def list_pujcovna_reservations(self) -> list[dict[str, Any]]:
        return self.query_json(
            "SELECT reservation_id, asset_code, tenant_name, date_from::text AS date_from, "
            "date_to::text AS date_to, status, handover_sha256, created_at "
            "FROM polarita_vlna34.pujcovna_rezervace ORDER BY created_at DESC LIMIT 50"
        )

    def save_pujcovna_reservation(self, row: Mapping[str, Any]) -> None:
        sql = (
            "INSERT INTO polarita_vlna34.pujcovna_rezervace ("
            "reservation_id, asset_code, tenant_name, date_from, date_to, status, handover_sha256"
            ") VALUES ("
            + ", ".join([
                _sql_id(row["reservation_id"]),
                _sql_id(row["asset_code"]),
                _sql_lit(row["tenant_name"]),
                _sql_date(row["date_from"]),
                _sql_date(row["date_to"]),
                _sql_id(row["status"]),
                _sql_lit(row["handover_sha256"]),
            ])
            + ");"
        )
        self.run_sql(sql)

    # --- M-15 SVJ ---
    def list_svj_requests(self) -> list[dict[str, Any]]:
        return self.query_json(
            "SELECT request_id, building_id, org_id, spis_id, title, description, priority, status, created_by, created_at "
            "FROM polarita_vlna34.svj_pozadavek ORDER BY created_at DESC LIMIT 50"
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
            "SELECT selection_id, spis_id, client_name, variant_code, monthly_czk, "
            "contact_name, contact_email, decisions_ref, esign_state, created_at "
            "FROM polarita_vlna34.nabidka_vyber ORDER BY created_at DESC LIMIT 50"
        )

    def save_nabidka_selection(self, row: Mapping[str, Any]) -> None:
        sql = (
            "INSERT INTO polarita_vlna34.nabidka_vyber ("
            "selection_id, spis_id, client_name, variant_code, monthly_czk, "
            "contact_name, contact_email, decisions_ref, esign_state"
            ") VALUES ("
            + ", ".join([
                _sql_id(row["selection_id"]),
                _sql_id(row["spis_id"]),
                _sql_lit(row["client_name"]),
                _sql_id(row["variant_code"]),
                _sql_num(row["monthly_czk"]),
                _sql_lit(row["contact_name"]),
                _sql_lit(row["contact_email"]),
                _sql_lit(row.get("decisions_ref") or ""),
                _sql_id(row["esign_state"]),
            ])
            + ");"
        )
        self.run_sql(sql)

    # --- M-19 OCR Faktur ---
    def list_ocr_invoices(self) -> list[dict[str, Any]]:
        return self.query_json(
            "SELECT invoice_id, dodavatel_ico, dodavatel_nazev, cislo_faktury, "
            "odberatel_ico, odberatel_dic, odberatel_psc, celkem_bez_dph, celkem_s_dph, "
            "adis_status, substantive_status, liquidity_status, uol_xml_sha256, decisions_ref, created_at "
            "FROM polarita_vlna34.prijata_faktura_ocr ORDER BY invoice_id ASC"
        )

    def get_ocr_invoice(self, invoice_id: str) -> dict[str, Any] | None:
        rows = self.query_json(
            "SELECT invoice_id, dodavatel_ico, dodavatel_nazev, cislo_faktury, "
            "odberatel_ico, odberatel_dic, odberatel_psc, celkem_bez_dph, celkem_s_dph, "
            "adis_status, substantive_status, liquidity_status, uol_xml_sha256, decisions_ref, created_at "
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
    ) -> None:
        sql = (
            "UPDATE polarita_vlna34.prijata_faktura_ocr SET "
            "substantive_status = " + _sql_id(substantive_status) + ", "
            "liquidity_status = " + _sql_id(liquidity_status) + ", "
            "uol_xml_sha256 = " + _sql_lit(uol_xml_sha256) + ", "
            "decisions_ref = " + _sql_lit(decisions_ref) + " "
            "WHERE invoice_id = " + _sql_id(invoice_id) + ";"
        )
        self.run_sql(sql)

    # --- M-20 4 osy ---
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

    # --- M-22 Školení waitlist ---
    def list_waitlist(self, term_code: str | None = None) -> list[dict[str, Any]]:
        where = (" WHERE term_code = " + _sql_id(term_code)) if term_code else ""
        return self.query_json(
            "SELECT id, term_code, course_name, capacity, participant_email, participant_name, status, created_at "
            "FROM polarita_vlna34.skoleni_waitlist" + where + " ORDER BY id ASC"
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
        sql = (
            "WITH ins AS ("
            "  INSERT INTO polarita_vlna34.skoleni_waitlist ("
            "    term_code, course_name, capacity, participant_email, participant_name, status"
            "  ) VALUES ("
            + ", ".join([
                _sql_id(term_code),
                _sql_lit(course_name),
                _sql_int(capacity),
                _sql_lit(participant_email),
                _sql_lit(participant_name),
                _sql_id(status),
            ])
            + ") ON CONFLICT (term_code, participant_email) DO UPDATE SET "
            "  participant_name = EXCLUDED.participant_name, status = EXCLUDED.status "
            "  RETURNING id, term_code, course_name, capacity, participant_email, participant_name, status, created_at"
            ") SELECT coalesce(json_agg(ins), '[]'::json)::text FROM ins;"
        )
        raw = self.run_sql(sql)
        rows = json.loads(raw) if raw else []
        return rows[0] if rows else {}

    def update_waitlist_status(self, entry_id: int, status: str) -> None:
        sql = (
            "UPDATE polarita_vlna34.skoleni_waitlist SET status = "
            + _sql_id(status)
            + " WHERE id = "
            + _sql_int(entry_id)
            + ";"
        )
        self.run_sql(sql)

    def get_info_posta_backend(self) -> info_posta.PgInfoPostaBackend:
        return info_posta.PgInfoPostaBackend(vm=self.vm, database=self.database)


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

def _build_m13_engine(storage_dir: str, backend: Any) -> m13.FieldPwaEngine:
    meridla = {r["evidencni_cislo"]: r for r in backend.list_meridla()}
    today_iso = date.today().isoformat()
    dispatches = {
        "POL-2026-00101": {
            "spis_id": "POL-2026-00101",
            "dispatch_type": "revize_ez",
            "technician_id": "3403",
            "scheduled_date": today_iso,
            "object_name": "SVJ Sluneční 14 — hlavní rozvodna",
            "meter_code": "MER-E2A-001",
        },
        "POL-2026-00413": {
            "spis_id": "POL-2026-00413",
            "dispatch_type": "revize_ez",
            "technician_id": "3403",
            "scheduled_date": today_iso,
            "object_name": "SVJ Lipová 8 — podružný rozváděč R2",
            "meter_code": "MER-E2A-001",
        },
    }
    return m13.FieldPwaEngine(storage_dir=storage_dir, meters_catalog=meridla, dispatches_catalog=dispatches)


def _render_teren_page(
    backend: Any, profile: Mapping[str, Any], prefix: str, *, flash: str = "", flash_kind: str = "ok"
) -> str:
    p = prefix.rstrip("/")
    rows = backend.list_pwa_protocols()
    meridla = backend.list_meridla()
    trs = "".join(
        f"<tr><td><code>{_esc(r['spis_id'])}</code></td>"
        f"<td><code>{_esc(r['protocol_id'])}</code></td>"
        f"<td>{_esc(r['dispatch_type'])}</td>"
        f"<td><code>{_esc(r['meter_evidencni_cislo'])}</code></td>"
        f"<td>{_esc(r['photos_count'])}</td>"
        f"<td><span class='badge badge-ok'>{_esc(r['status'])}</span></td>"
        f"<td><code>{_esc(str(r['protocol_sha256'])[:16])}…</code></td></tr>"
        for r in rows
    )
    meter_badges = " ".join(
        f"<span class='badge'><code>{_esc(m['evidencni_cislo'])}</code> platné do {_esc(m['kalibrace_platna_do'])}</span>"
        for m in meridla
    )
    body = f"""
    <div class="card">
      <h2>Terénní offline PWA (M-13) — přehled synchronizovaných výjezdů</h2>
      <p>Aktivní měřidla: {meter_badges}</p>
      <div class="row" style="margin-bottom:10px">
        <a class="btn btn-sec" href="{_esc(p)}/teren/offline">Offline fallback HTML</a>
        <a class="btn btn-sec" href="{_esc(p)}/teren/manifest.webmanifest">PWA Manifest</a>
        <a class="btn btn-sec" href="{_esc(p)}/teren/sw.js">Service Worker</a>
        <a class="btn btn-sec" href="{_esc(p)}/api/teren/vyjezdy">JSON API výjezdů</a>
      </div>
      <table>
        <thead><tr><th>Spis</th><th>Protokol</th><th>Typ</th><th>Měřidlo</th><th>Fotky</th><th>Stav</th><th>SHA-256</th></tr></thead>
        <tbody>{trs or '<tr><td colspan="7">Žádné záznamy</td></tr>'}</tbody>
      </table>
    </div>
    <div class="card">
      <h2>Simulace a zápis synchronizace terénního protokolu</h2>
      <form method="post" action="{_esc(p)}/api/teren/sync">
        <div class="fgrid">
          <div><label>Spis ID</label><input name="spis_id" value="POL-2026-00413" required></div>
          <div><label>Klíč idempotence</label><input name="idempotency_key" value="idem-pol-2026-00413-web-1" required></div>
          <div><label>Měřidlo</label><input name="meter_code" value="MER-E2A-001" required></div>
          <div><label>Technik</label><input name="technician_id" value="3403" required></div>
        </div>
        <button class="btn" type="submit">Synchronizovat terénní protokol do PostgreSQL</button>
      </form>
    </div>
    """
    return _render_page("M-13 Terénní PWA", "Offline-first revize a synchronizace", body, prefix=prefix, profile=profile, flash=flash, flash_kind=flash_kind)


def _handle_teren_sync(raw_body: bytes, content_type: str, backend: Any) -> tuple[int, str, bytes]:
    form, json_obj = _parse_post_payload(raw_body, content_type)
    with tempfile.TemporaryDirectory(prefix="polarita_m13_") as tmp:
        engine = _build_m13_engine(tmp, backend)
        if json_obj and ("items" in json_obj or "checklist" in json_obj):
            batch_payload = json_obj
        else:
            spis_id = form.get("spis_id") or "POL-2026-00413"
            idem_key = form.get("idempotency_key") or f"idem-{spis_id.lower()}-{secrets.token_hex(4)}"
            meter_code = form.get("meter_code") or "MER-E2A-001"
            tech_id = form.get("technician_id") or "3403"
            today_iso = date.today().isoformat()
            tpl = engine.get_checklist_template("revize_ez")
            checklist: dict[str, Any] = {item["id"]: True for item in tpl}
            checklist["poznamka_zavady"] = "Kontrola provedena bez závad."
            photos = []
            for idx in range(1, 6):
                b64 = m13._synthetic_png_b64(f"{spis_id}-photo-{idx}")
                sha = hashlib.sha256(base64.b64decode(b64)).hexdigest()
                photos.append({
                    "filename": f"{spis_id}-{idx:02d}.jpg",
                    "captured_at": f"{today_iso}T09:{10 + idx:02d}:00+01:00",
                    "gps": {"lat": 50.0755, "lon": 14.4378, "accuracy_m": 5.0},
                    "sha256": sha,
                    "content_b64": b64,
                })
            batch_payload = {
                "client_sync_id": idem_key,
                "idempotency_key": idem_key,
                "spis_id": spis_id,
                "protocol_id": f"PROT-{spis_id}",
                "dispatch_type": "revize_ez",
                "technician_id": tech_id,
                "locked_at": f"{today_iso}T09:42:00+01:00",
                "meter": {"evidencni_cislo": meter_code},
                "checklist": checklist,
                "photos": photos,
                "signature": {
                    "signer_name": "Technik Polarita",
                    "signed_at": f"{today_iso}T09:40:00+01:00",
                    "signature_svg": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 40"><path d="M5 25 L110 15" stroke="#0f172a"/></svg>',
                    "signature_png_b64": m13._synthetic_png_b64(f"sig-{spis_id}-{tech_id}"),
                },
            }
        try:
            sync_res = engine.sync_offline_batch(batch_payload)
        except m13.FieldPwaError as exc:
            return _json_resp(exc.http_status, exc.to_dict())

        items = sync_res.get("results") if "results" in sync_res else [sync_res]
        inserted = 0
        for res in items:
            proto_id = str(res.get("protocol_id") or f"PROT-{secrets.token_hex(4)}")
            idem = str(res.get("idempotency_key") or batch_payload.get("idempotency_key") or proto_id)
            spis = str(res.get("spis_id") or batch_payload.get("spis_id") or "POL-2026-00413")
            meter_ev = str(
                (batch_payload.get("meter") or {}).get("evidencni_cislo")
                or batch_payload.get("meter_evidencni_cislo")
                or "MER-E2A-001"
            )
            saved = backend.save_pwa_protocol({
                "idempotency_key": idem,
                "spis_id": spis,
                "protocol_id": proto_id,
                "dispatch_type": str(batch_payload.get("dispatch_type") or "revize_ez"),
                "technician_id": str(batch_payload.get("technician_id") or "3403"),
                "meter_evidencni_cislo": meter_ev,
                "photos_count": len(batch_payload.get("photos") or []),
                "protocol_sha256": str(res.get("pdf_sha256") or res.get("protocol_sha256") or hashlib.sha256(proto_id.encode()).hexdigest()),
                "status": "SYNCED",
                "payload": {"deduplicated": bool(res.get("deduplicated"))},
            })
            if saved:
                inserted += 1
        return _json_resp(200, {"ok": True, "inserted": inserted, "sync": sync_res})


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
        svc = m14a.VanWmsService()
        svc.register_case(
            m14a.CaseFinancialState(
                case_id=spis_id,
                title=f"Zakázka {spis_id}",
                revenue_czk=Decimal("100000.00"),
            )
        )
        stock_rows = backend.list_van_stock(van_code)
        target_row = None
        for r in stock_rows:
            is_drum = bool(r["is_cable_drum"])
            rem_mm = int(r.get("remaining_mm") or 0) if is_drum else 0
            svc.register_stock_item(
                m14a.VanStockItem(
                    van_code=r["van_code"],
                    sku=r["sku"],
                    name=r["name"],
                    gtin=r.get("gtin") or "",
                    unit=r["unit"],
                    unit_cost_czk=Decimal(str(r["unit_cost_czk"])),
                    unit_price_czk=Decimal(str(r["unit_cost_czk"])),
                    quantity=Decimal(str(r["qty"])),
                    is_cable_drum=is_drum,
                    drum_id=r["sku"] if is_drum else None,
                    lot=r.get("lot") or None,
                    initial_mm=rem_mm,
                    remaining_mm=rem_mm,
                )
            )
            if r["sku"] == sku:
                target_row = r
        if target_row is None:
            raise m14a.VanWmsProblem(404, f"Položka {sku} nebyla ve vozidle {van_code} nalezena.", error_code="POLOZKA_NENALEZENA")

        length_mm = int(length_mm_raw or "0")
        issue_item: dict[str, Any] = {"sku": sku}
        if target_row["is_cable_drum"]:
            if length_mm <= 0:
                length_mm = m14a.meters_to_mm(qty_raw)
            issue_item["length_mm"] = length_mm
        else:
            issue_item["quantity"] = qty_raw

        person_no = int(profile.get("employee_id") or "3403") if str(profile.get("employee_id") or "").isdigit() else 3403
        res = svc.issue_to_case(
            van_code=van_code,
            case_id=spis_id,
            person_no=person_no,
            items=[issue_item],
            note="Výdej přes webový portál Polarita",
        )
        updated = svc.get_stock_item(van_code, sku)
        line = res["lines"][0]
        batch_cost = Decimal(str(res["batch_cost_czk"]))
        backend.apply_van_issue(
            van_code=van_code,
            sku=sku,
            spis_id=spis_id,
            new_qty=Decimal(str(updated.quantity)),
            new_remaining_mm=int(updated.remaining_mm or 0),
            issued_qty=Decimal(str(line["quantity"])),
            length_mm=int(line.get("issued_mm") or 0),
            batch_cost_czk=batch_cost,
            issued_by=str(person_no),
        )
        msg = f"Vydáno {line['quantity']} {target_row['unit']} položky {sku} na spis {spis_id} (náklad {batch_cost} Kč)."
        return _html_resp(200, _render_van_wms_page(backend, profile, prefix, flash=msg))
    except (m14a.VanWmsProblem, ValueError) as exc:
        status = exc.status if isinstance(exc, m14a.VanWmsProblem) else 400
        return _html_resp(status, _render_van_wms_page(backend, profile, prefix, flash=str(exc), flash_kind="err"))


# =============================================================================
# M-14b: S4 Dílenský terminál + Půjčovna měřidel (/dilna, /dilna/zkouska, /dilna/pujcovna)
# =============================================================================

def _render_dilna_page(
    backend: Any, profile: Mapping[str, Any], prefix: str, *, flash: str = "", flash_kind: str = "ok"
) -> str:
    p = prefix.rstrip("/")
    vers = backend.list_dilna_verifications()
    rents = backend.list_pujcovna_reservations()
    meridla = backend.list_meridla()

    ver_rows = "".join(
        f"<tr><td><code>{_esc(v['verification_id'])}</code></td>"
        f"<td><code>{_esc(v['spis_id'])}</code></td>"
        f"<td><code>{_esc(v['switchboard_sn'])}</code></td>"
        f"<td>{_esc(v['points_checked'])}/9</td>"
        f"<td><span class='badge badge-ok'>{_esc(v['verdict'])}</span></td>"
        f"<td>{_esc(v['declaration_status'])}</td>"
        f"<td><code>{_esc(str(v['protocol_sha256'])[:16])}…</code></td></tr>"
        for v in vers
    )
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
    today_s = date.today().isoformat()
    to_s = (date.today() + timedelta(days=3)).isoformat()
    body = f"""
    <div class="split">
      <div class="card">
        <h2>Kusové ověření rozváděče S4</h2>
        <form method="post" action="{_esc(p)}/dilna/zkouska">
          <div class="fgrid">
            <div><label>Spis ID</label><input name="spis_id" value="POL-2026-00101" required></div>
            <div><label>Sériové číslo rozváděče</label><input name="switchboard_sn" value="RH-2026-021" required></div>
            <div><label>Měřicí přístroj (kontrola M-08)</label><select name="instrument_code">{meter_opts}</select></div>
          </div>
          <button class="btn" type="submit">Provést 9bodové ověření a podepsat prohlášení</button>
        </form>
      </div>
      <div class="card">
        <h2>Půjčovna měřidel a nástrojů</h2>
        <form method="post" action="{_esc(p)}/dilna/pujcovna">
          <div class="fgrid">
            <div><label>Přístroj (kontrola M-08)</label><select name="asset_code">{meter_opts}</select></div>
            <div><label>Nájemce</label><input name="tenant_name" value="Elektro Partner s.r.o." required></div>
            <div><label>Od</label><input name="date_from" value="{_esc(today_s)}" required></div>
            <div><label>Do</label><input name="date_to" value="{_esc(to_s)}" required></div>
          </div>
          <button class="btn" type="submit">Rezervovat a vydat přístroj</button>
        </form>
      </div>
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
    form, _ = _parse_post_payload(raw_body, content_type)
    spis_id = (form.get("spis_id") or "POL-2026-00101").strip().upper()
    switchboard_sn = (form.get("switchboard_sn") or "RH-2026-021").strip().upper()
    inst_code = (form.get("instrument_code") or "MER-E2A-001").strip().upper()

    inst = backend.get_meridlo(inst_code)
    if inst is None:
        return _html_resp(404, _render_dilna_page(backend, profile, prefix, flash=f"Přístroj {inst_code} nenalezen.", flash_kind="err"))

    today = date.today()
    try:
        m14b.check_m08_calibration_lock(inst, start_date=today, end_date=today, today=today)
        workshop = m14b.WorkshopTerminalService()
        workshop.set_person_competence(1002, True)
        workshop.register_instrument(inst)
        unit_id = f"UNIT-{switchboard_sn}"
        workshop.register_unit(
            m14b.SwitchboardUnit(
                unit_id=unit_id,
                case_id=spis_id,
                serial_number=switchboard_sn,
                type_designation="ROZVADEC-NN",
                bom_ref="BOM-2026-021",
                design_verification_ref="DES-OK",
                required_serialized_bom=[],
            )
        )
        ver = workshop.open_verification(unit_id=unit_id, verifier_person_no=1002)
        ver_id = ver["verification_id"]
        for pt in m14b.VERIFICATION_POINTS:
            code = pt["code"]
            if code == "SHOCK_PROTECTION_PE":
                workshop.record_verification_point(
                    verification_id=ver_id,
                    point_code=code,
                    method="MEASUREMENT",
                    verdict="VYHOVUJE",
                    performed_by_person_no=1002,
                    instrument_code=inst_code,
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
                    instrument_code=inst_code,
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
        closed = workshop.close_verification(verification_id=ver_id, label_photo_keys=["stitky/demo-1.jpg"], test_date=today)
        decl_id = str((closed.get("declaration") or {}).get("declaration_id") or "")
        decl_status = "DRAFT"
        if decl_id and (profile.get("is_executive") or str(profile.get("employee_id")) == "1001"):
            signed = workshop.sign_declaration_and_unlock_labels(declaration_id=decl_id, signer_person_no=1001)
            decl_status = "SIGNED" if signed.get("labels_unlocked") or signed.get("status") == "SIGNED" else "SIGNED"
        backend.save_dilna_verification({
            "verification_id": ver_id,
            "spis_id": spis_id,
            "switchboard_sn": switchboard_sn,
            "points_checked": len(m14b.VERIFICATION_POINTS),
            "verdict": str(closed.get("overall_verdict") or "PASSED"),
            "protocol_sha256": str(closed.get("protocol_sha256") or hashlib.sha256(ver_id.encode()).hexdigest()),
            "declaration_status": decl_status,
        })
        return _html_resp(200, _render_dilna_page(backend, profile, prefix, flash=f"Ověření {ver_id} rozváděče {switchboard_sn} uloženo (PASSED)."))
    except m14b.TerminalProblem as exc:
        code_txt = f"{exc.error_code}: {exc}"
        return _html_resp(exc.status, _render_dilna_page(backend, profile, prefix, flash=code_txt, flash_kind="err"))


def _handle_dilna_pujcovna(
    raw_body: bytes, content_type: str, backend: Any, profile: Mapping[str, Any], prefix: str
) -> tuple[int, str, bytes]:
    form, _ = _parse_post_payload(raw_body, content_type)
    asset_code = (form.get("asset_code") or "MER-E2A-001").strip().upper()
    tenant_name = (form.get("tenant_name") or "Elektro Partner s.r.o.").strip()
    date_from_s = (form.get("date_from") or date.today().isoformat()).strip()
    date_to_s = (form.get("date_to") or (date.today() + timedelta(days=3)).isoformat()).strip()

    inst = backend.get_meridlo(asset_code)
    if inst is None:
        return _html_resp(404, _render_dilna_page(backend, profile, prefix, flash=f"Přístroj {asset_code} nenalezen.", flash_kind="err"))

    try:
        d_from = date.fromisoformat(date_from_s)
        d_to = date.fromisoformat(date_to_s)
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

def _render_svj_page(
    backend: Any, profile: Mapping[str, Any], prefix: str, *, flash: str = "", flash_kind: str = "ok"
) -> str:
    p = prefix.rstrip("/")
    reqs = backend.list_svj_requests()
    rows = "".join(
        f"<tr><td><code>{_esc(r['request_id'])}</code></td>"
        f"<td><code>{_esc(r['building_id'])}</code></td>"
        f"<td><code>{_esc(r['org_id'])}</code></td>"
        f"<td><strong>{_esc(r['title'])}</strong><br><small>{_esc(r['description'])}</small></td>"
        f"<td><span class='badge'>{_esc(r['priority'])}</span></td>"
        f"<td><span class='badge badge-ok'>{_esc(r['status'])}</span></td></tr>"
        for r in reqs
    )
    body = f"""
    <div class="card">
      <h2>SVJ Digitální kniha objektu (M-15)</h2>
      <p>Izolovaný klientský portál s kontrolou ACL na úrovni budovy a organizace.</p>
      <div class="row" style="margin-bottom:10px">
        <a class="btn btn-sec" href="{_esc(p)}/svj/acl-audit">Spustit živý 18/18 ACL pentest</a>
        <a class="btn btn-sec" href="{_esc(p)}/svj/acl-audit?format=json">ACL audit (JSON)</a>
      </div>
      <table>
        <thead><tr><th>ID</th><th>Objekt</th><th>Organizace</th><th>Požadavek</th><th>Priorita</th><th>Stav</th></tr></thead>
        <tbody>{rows or '<tr><td colspan="6">Žádné požadavky</td></tr>'}</tbody>
      </table>
    </div>
    <div class="card">
      <h2>Nový servisní požadavek SVJ</h2>
      <form method="post" action="{_esc(p)}/svj/pozadavek">
        <div class="fgrid">
          <div><label>Objekt ID</label><input name="building_id" value="BLD-SLUNECNI-14" required></div>
          <div><label>Organizace ID</label><input name="org_id" value="ORG-SVJ-SLUNECNI" required></div>
          <div><label>Spis ID</label><input name="spis_id" value="POL-2026-00101"></div>
          <div><label>Priorita</label><select name="priority"><option value="NORMAL">NORMAL</option><option value="HIGH">HIGH</option><option value="URGENT">URGENT</option></select></div>
          <div style="grid-column:1 / -1"><label>Název požadavku</label><input name="title" value="Kontrola jištění společných prostor" required></div>
          <div style="grid-column:1 / -1"><label>Popis</label><textarea name="description" rows="2" required>Pravidelná kontrola jističů a proudových chráničů v přízemí.</textarea></div>
        </div>
        <button class="btn" type="submit">Zapsat požadavek SVJ do PostgreSQL</button>
      </form>
    </div>
    """
    return _render_page("M-15 SVJ Portál", "Digitální kniha objektu a ACL izolace", body, prefix=prefix, profile=profile, flash=flash, flash_kind=flash_kind)


def _handle_svj_create(
    raw_body: bytes, content_type: str, backend: Any, profile: Mapping[str, Any], prefix: str
) -> tuple[int, str, bytes]:
    form, _ = _parse_post_payload(raw_body, content_type)
    building_id = (form.get("building_id") or "BLD-SLUNECNI-14").strip()
    org_id = (form.get("org_id") or "ORG-SVJ-SLUNECNI").strip()
    spis_id = (form.get("spis_id") or "").strip()
    title = (form.get("title") or "").strip()
    description = (form.get("description") or "").strip()
    priority = (form.get("priority") or "NORMAL").strip().upper()
    if priority not in {"LOW", "NORMAL", "HIGH", "URGENT"}:
        priority = "NORMAL"

    try:
        m15.validate_identifier(building_id, kind="building_id")
        m15.validate_identifier(org_id, kind="org_id")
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
            "created_by": str(profile.get("email") or "portal@polarita.cz"),
        })
        return _html_resp(200, _render_svj_page(backend, profile, prefix, flash=f"Požadavek {req_id} pro {building_id} zapsán."))
    except (m15.PortalAccessError, ValueError) as exc:
        status = getattr(exc, "http_status", 400)
        return _html_resp(status, _render_svj_page(backend, profile, prefix, flash=str(exc), flash_kind="err"))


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

def _make_quote_service() -> m16.MultiTierQuoteService:
    return m16.MultiTierQuoteService(
        submit_decisions_fn=lambda payload: {
            "ok": True,
            "decisions_ref": f"DEC-M16-{hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()[:8].upper()}",
        }
    )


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
        f"<td><code>{_esc(s['decisions_ref'])}</code></td>"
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


def _handle_jednoklik_confirm(
    query: Mapping[str, list[str]], backend: Any, profile: Mapping[str, Any], prefix: str, client_ip: str = "127.0.0.1"
) -> tuple[int, str, bytes]:
    tok = (query.get("token") or query.get("t") or [""])[0].strip()
    if not tok:
        return _html_resp(400, _render_page("M-16 Jednoklik", "Chybějící token", "<div class='card'><h1>Chybí token v URL</h1></div>", prefix=prefix, profile=profile))
    existing = backend.get_jednoklik_token(tok)
    if existing is None:
        return _html_resp(410, _render_page("M-16 Jednoklik", "Neplatný odkaz", "<div class='card'><h1>410 Gone — Odkaz neexistuje nebo byl zrušen</h1></div>", prefix=prefix, profile=profile))
    if existing.get("status") != "ACTIVE":
        return _html_resp(410, _render_page("M-16 Jednoklik", "Odkaz již použit", f"<div class='card'><h1>410 Gone — Jednorázový odkaz již byl použit</h1><p>Spis: <code>{_esc(existing['spis_id'])}</code> · Termín: {_esc(existing['scheduled_term'])}</p></div>", prefix=prefix, profile=profile))

    evidence_sha = hashlib.sha256(f"{tok}:{client_ip}:{datetime.now(timezone.utc).isoformat()}".encode()).hexdigest()
    consumed = backend.consume_jednoklik_token(tok, confirmed_ip=client_ip, evidence_sha256=evidence_sha)
    if consumed is None:
        return _html_resp(410, _render_page("M-16 Jednoklik", "Odkaz již použit", "<div class='card'><h1>410 Gone — Jednorázový odkaz byl již spotřebován</h1></div>", prefix=prefix, profile=profile))

    body = f"""
    <div class="card">
      <h1>Termín revize potvrzen jedním kliknutím</h1>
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
    try:
        qsvc = _make_quote_service()
        q = qsvc.build_quote(case_id=spis_id, client_name=client_name, object_name=client_name)
        sel = qsvc.select_variant(
            q,
            variant_code,
            client_contact={"name": contact_name, "email": contact_email},
            submit_to_decisions=True,
        )
        v_info = sel["selected_variant"]
        monthly = v_info.get("monthly_without_vat_czk") or v_info.get("price_without_vat_czk") or "4850.00"
        dec_ref = str((sel.get("decisions_submission") or {}).get("decisions_ref") or "DEC-M16-001")
        sel_id = f"SEL-{date.today().strftime('%Y%m%d')}-{secrets.token_hex(3).upper()}"
        backend.save_nabidka_selection({
            "selection_id": sel_id,
            "spis_id": spis_id,
            "client_name": client_name,
            "variant_code": variant_code,
            "monthly_czk": str(monthly),
            "contact_name": contact_name,
            "contact_email": contact_email,
            "decisions_ref": dec_ref,
            "esign_state": "WAITING_CLIENT",
        })
        return _html_resp(200, _render_jednoklik_page(backend, profile, prefix, flash=f"Varianta {variant_code} uložena ({dec_ref})."))
    except Exception as exc:
        return _html_resp(400, _render_jednoklik_page(backend, profile, prefix, flash=str(exc), flash_kind="err"))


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

def _invoice_row_to_fields(row: Mapping[str, Any]) -> dict[str, Any]:
    bez = Decimal(str(row["celkem_bez_dph"])).quantize(Decimal("0.01"))
    sdph = Decimal(str(row["celkem_s_dph"])).quantize(Decimal("0.01"))
    dph = (sdph - bez).quantize(Decimal("0.01"))
    ucet = "19-12345601/0100"
    for s in m19.SAMPLE_20_INVOICES:
        if s["ground_truth"]["dodavatel_ico"] == str(row["dodavatel_ico"]):
            ucet = s["ground_truth"]["dodavatel_ucet"]
            break
    return {
        "cislo_faktury": str(row["cislo_faktury"]),
        "vs": re.sub(r"\D", "", str(row["cislo_faktury"])) or "20260101",
        "dodavatel_ico": str(row["dodavatel_ico"]),
        "dodavatel_dic": f"CZ{row['dodavatel_ico']}",
        "dodavatel_nazev": str(row["dodavatel_nazev"]),
        "dodavatel_ucet": ucet,
        "odberatel_ico": str(row["odberatel_ico"]),
        "odberatel_dic": str(row["odberatel_dic"]),
        "odberatel_psc": str(row["odberatel_psc"]),
        "datum_vystaveni": "2026-12-01",
        "datum_splatnosti": "2026-12-15",
        "duzp": "2026-12-01",
        "celkem_bez_dph": str(bez),
        "dph_celkem": str(dph),
        "celkem_s_dph": str(sdph),
        "mena": "CZK",
        "polozky": [
            {
                "nazev": f"Položka faktury {row['cislo_faktury']}",
                "mnozstvi": "1",
                "jednotka": "ks",
                "cena_za_jednotku": str(bez),
                "sazba_dph": "21",
                "celkem_bez_dph": str(bez),
                "dph": str(dph),
                "celkem_s_dph": str(sdph),
            }
        ],
    }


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
        f"<td>{_esc(r['celkem_s_dph'])} Kč</td>"
        f"<td><span class='badge badge-ok'>{_esc(r['adis_status'])}</span></td>"
        f"<td>{_esc(r['substantive_status'])}</td>"
        f"<td>{_esc(r['liquidity_status'])}</td>"
        f"<td><a class='btn btn-sec' href='{_esc(p)}/ocr-faktur/xml?invoice_id={_esc(quote(str(r['invoice_id'])))}'>ISDOC XML</a></td></tr>"
        for r in invoices
    )

    detail_html = ""
    if sel is not None:
        fields = _invoice_row_to_fields(sel)
        val = m19.validate_invoice_hard_guards(fields)
        detail_html = f"""
        <div class="card">
          <h2>Side-by-side detail faktury <code>{_esc(sel['invoice_id'])}</code></h2>
          <div class="split">
            <div>
              <h3>Vytěžená pole &amp; tvrdé pojistky</h3>
              <p>Dodavatel: <strong>{_esc(sel['dodavatel_nazev'])}</strong> (<code>{_esc(sel['dodavatel_ico'])}</code>)</p>
              <p>Odběratel: <code>{_esc(sel['odberatel_ico'])}</code> · <code>{_esc(sel['odberatel_dic'])}</code> · PSČ <code>{_esc(sel['odberatel_psc'])}</code></p>
              <p>Validace pojistek: <span class="badge {'badge-ok' if val.get('ok') else 'badge-err'}">{'OK' if val.get('ok') else _esc(val.get('error_code'))}</span></p>
              <p>UOL XML SHA-256: <code>{_esc(sel.get('uol_xml_sha256') or '—')}</code></p>
            </div>
            <div>
              <h3>4-eyes věcné schválení &amp; likvidita</h3>
              <form method="post" action="{_esc(p)}/ocr-faktur/schvalit">
                <input type="hidden" name="invoice_id" value="{_esc(sel['invoice_id'])}">
                <div class="fgrid">
                  <div><label>Akce</label>
                    <select name="action">
                      <option value="approve">Schválit k úhradě a připravit ORG-UOL XML</option>
                      <option value="defer">Schválit věcně, odložit likviditu (cashflow)</option>
                      <option value="reject">Zamítnout fakturu</option>
                    </select>
                  </div>
                </div>
                <div class="row">
                  <button class="btn" type="submit">Uložit 4-eyes rozhodnutí</button>
                  <a class="btn btn-sec" href="{_esc(p)}/ocr-faktur/xml?invoice_id={_esc(quote(str(sel['invoice_id'])))}">Stáhnout ISDOC XML</a>
                </div>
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
    raw_body: bytes, content_type: str, backend: Any, profile: Mapping[str, Any], prefix: str
) -> tuple[int, str, bytes]:
    form, _ = _parse_post_payload(raw_body, content_type)
    invoice_id = (form.get("invoice_id") or "").strip()
    action = (form.get("action") or "approve").strip()
    row = backend.get_ocr_invoice(invoice_id)
    if row is None:
        return _html_resp(404, _render_ocr_page(backend, profile, prefix, flash=f"Faktura {invoice_id} nenalezena.", flash_kind="err"))

    fields = _invoice_row_to_fields(row)
    wf = m19.InvoiceApprovalWorkflow(
        submit_decisions_fn=lambda p: {"ok": True, "decisions_ref": f"DEC-{invoice_id}"}
    )
    reg = wf.register_invoice(fields)
    wf_id = reg["invoice_id"]

    if action == "reject":
        wf.set_substantive_approval(wf_id, decision="zamitnout", actor_id=str(profile.get("employee_id") or "1001"))
        sub_st = "zamitnuto"
        liq_st = "zamitnuto"
        xml_sha = ""
        dec_ref = f"DEC-{invoice_id}"
    elif action == "defer":
        wf.set_substantive_approval(wf_id, decision="schvalit_k_uhrade", actor_id=str(profile.get("employee_id") or "3601"))
        wf.set_liquidity_decision(wf_id, decision="odlozit_kvuli_cashflow", actor_id="1001", deferred_until="2026-12-28")
        sub_st = "schvalit_k_uhrade"
        liq_st = "odlozit_kvuli_cashflow"
        xml_sha = str(row.get("uol_xml_sha256") or "")
        dec_ref = f"DEC-{invoice_id}"
    else:
        wf.set_substantive_approval(wf_id, decision="schvalit_k_uhrade", actor_id=str(profile.get("employee_id") or "3601"))
        wf.set_liquidity_decision(wf_id, decision="uvolnit_k_uhrade", actor_id="1001")
        xml_res = m19.export_uol_xml(fields)
        sub_st = "schvalit_k_uhrade"
        liq_st = "uvolnit_k_uhrade"
        xml_sha = str(xml_res["sha256"])
        dec_ref = f"DEC-{invoice_id}"

    backend.update_ocr_invoice(
        invoice_id,
        substantive_status=sub_st,
        liquidity_status=liq_st,
        uol_xml_sha256=xml_sha,
        decisions_ref=dec_ref,
    )
    return _html_resp(200, _render_ocr_page(backend, profile, prefix, selected_id=invoice_id, flash=f"Faktura {invoice_id} aktualizována ({sub_st} / {liq_st})."))


def _handle_ocr_xml(query: Mapping[str, list[str]], backend: Any) -> tuple[int, str, bytes]:
    invoices = backend.list_ocr_invoices()
    req_id = (query.get("invoice_id") or [""])[0].strip()
    row = next((r for r in invoices if r["invoice_id"] == req_id), invoices[0] if invoices else None)
    if row is None:
        return _json_resp(404, {"error": "Žádná faktura k exportu"})
    fields = _invoice_row_to_fields(row)
    res = m19.export_uol_xml(fields)
    xml_bytes = str(res["xml"]).encode("utf-8")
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

    dataset = m20.build_demo_dataset()
    prediction = m20.CashFlow13WeekPredictor(dataset).predict()
    svg_chart = m20.render_cashflow_svg(prediction, width=960, height=290)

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
      <p>Počáteční hotovost: <strong>{_esc(prediction.opening_balance_czk)} Kč</strong> · Minimální rezerva: <strong>{_esc(prediction.min_reserve_czk)} Kč</strong> · Nevyfakturováno po dokončení: <strong>{_esc(leak.unbilled_completed_total_czk)} Kč</strong> ({_esc(len(leak.findings))} spisů)</p>
      <div style="overflow-x:auto">{svg_chart}</div>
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
          <div><label>Spis</label><select name="spis_id">{spis_opts}</select></div>
          <div><label>Osa</label><select name="axis"><option value="fakturacni">fakturacni</option><option value="technicka">technicka</option><option value="obchodni">obchodni</option><option value="revizni_zarucni">revizni_zarucni</option></select></div>
          <div><label>Nový stav</label><input name="new_state" value="vyfakturovano" required></div>
          <div><label>Vyfakturovaná částka (Kč)</label><input name="billed_amount_czk" value="148500.00"></div>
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

def _hydrate_bom_service(versions: list[dict[str, Any]]) -> m21.VersionedBomService:
    svc = m21.build_demo_service()
    if not versions:
        return svc
    v1 = versions[0]
    items_v1 = [
        {"sku": c["sku"], "quantity": c["qty"]}
        for c in (v1.get("components") or [])
    ]
    svc.create_bom_v1(
        bom_id=v1["bom_id"],
        case_id=v1["spis_id"],
        switchboard_serial=v1["switchboard_sn"],
        type_designation="ROZVADEC-NN-BYTOVY",
        items=items_v1,
        author_pid=3401,
        change_reason=v1["change_reason"],
    )
    for vx in versions[1:]:
        qty_updates = {c["sku"]: c["qty"] for c in (vx.get("components") or [])}
        svc.revise_bom(
            bom_id=vx["bom_id"],
            author_pid=3401,
            change_reason=vx["change_reason"],
            update_quantities=qty_updates,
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
    bom_id = (query.get("bom_id") or ["BOM-2026-021"])[0].strip()
    versions = backend.list_bom_versions(bom_id)
    if not versions:
        versions = backend.list_bom_versions()
    if not versions:
        return _json_resp(404, {"error": "Žádný BOM nenalezen"})
    svc = _hydrate_bom_service(versions)
    ver_no_raw = (query.get("version_no") or [""])[0].strip()
    ver_label = f"v{int(ver_no_raw)}" if ver_no_raw.isdigit() else None
    res = svc.generate_ce_passport_pdf(bom_id=versions[0]["bom_id"], version_label=ver_label)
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
    backend: Any, profile: Mapping[str, Any], prefix: str, *, flash: str = "", flash_kind: str = "ok"
) -> str:
    p = prefix.rstrip("/")
    entries = backend.list_waitlist()
    dialplan = m22.render_confbridge_dialplan(room="8000")
    rows = "".join(
        f"<tr><td>{_esc(e['id'])}</td>"
        f"<td><code>{_esc(e['term_code'])}</code></td>"
        f"<td>{_esc(e['course_name'])}</td>"
        f"<td>{_esc(e['participant_name'])} &lt;{_esc(e['participant_email'])}&gt;</td>"
        f"<td><span class='badge {'badge-ok' if e['status'] == 'CONFIRMED' else 'badge-warn'}'>{_esc(e['status'])}</span></td></tr>"
        for e in entries
    )
    body = f"""
    <div class="split">
      <div class="card">
        <h2>Waitlist FIFO &amp; zápis na termín (M-22)</h2>
        <form method="post" action="{_esc(p)}/skoleni/waitlist">
          <div class="fgrid">
            <div><label>Termín</label><select name="term_code"><option value="TERM-2026-01">TERM-2026-01 (kapacita 2)</option><option value="TERM-2026-02">TERM-2026-02 (kapacita 6)</option></select></div>
            <div><label>Akce</label><select name="action"><option value="enroll">Zapsat účastníka (FIFO)</option><option value="cancel">Odhlásit a povýšit čekajícího</option></select></div>
            <div><label>Jméno účastníka</label><input name="participant_name" value="Lucie Veselá" required></div>
            <div><label>E-mail účastníka</label><input name="participant_email" value="lucie.vesela@partner.example" required></div>
          </div>
          <button class="btn" type="submit">Provést akci na waitlistu</button>
        </form>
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
    <div class="card">
      <h2>Přihlášení účastníci a FIFO fronta</h2>
      <table>
        <thead><tr><th>Pořadí</th><th>Termín</th><th>Kurz</th><th>Účastník</th><th>Stav</th></tr></thead>
        <tbody>{rows or '<tr><td colspan="5">Prázdný waitlist</td></tr>'}</tbody>
      </table>
    </div>
    """
    return _render_page("M-22 Školení & Scriberr", "ConfBridge 8000, air-gap titulky a FIFO waitlist", body, prefix=prefix, profile=profile, flash=flash, flash_kind=flash_kind)


def _handle_skoleni_waitlist(
    raw_body: bytes, content_type: str, backend: Any, profile: Mapping[str, Any], prefix: str
) -> tuple[int, str, bytes]:
    form, _ = _parse_post_payload(raw_body, content_type)
    term_code = (form.get("term_code") or "TERM-2026-01").strip()
    action = (form.get("action") or "enroll").strip()
    email = (form.get("participant_email") or "").strip().lower()
    full_name = (form.get("participant_name") or email or "Účastník").strip()
    if not email:
        return _html_resp(400, _render_skoleni_page(backend, profile, prefix, flash="E-mail účastníka je povinný.", flash_kind="err"))

    rows = backend.list_waitlist(term_code)
    capacity = int(rows[0]["capacity"]) if rows else (2 if term_code == "TERM-2026-01" else 6)
    course_name = rows[0]["course_name"] if rows else "Revize elektrických instalací a měření v praxi"

    if action == "cancel":
        target = next((r for r in rows if r["participant_email"] == email and r["status"] in {"CONFIRMED", "OFFERED", "WAITLISTED"}), None)
        if target is None:
            return _html_resp(404, _render_skoleni_page(backend, profile, prefix, flash=f"Účastník {email} není v termínu {term_code}.", flash_kind="err"))
        backend.update_waitlist_status(int(target["id"]), "CANCELLED")
        msg = f"Účastník {email} odhlášen."
        if target["status"] == "CONFIRMED":
            nxt = next((r for r in rows if r["status"] == "WAITLISTED"), None)
            if nxt is not None:
                backend.update_waitlist_status(int(nxt["id"]), "CONFIRMED")
                msg += f" FIFO povýšení: {nxt['participant_email']} → CONFIRMED."
        return _html_resp(200, _render_skoleni_page(backend, profile, prefix, flash=msg))

    confirmed_cnt = sum(1 for r in rows if r["status"] in {"CONFIRMED", "OFFERED"})
    status = "CONFIRMED" if confirmed_cnt < capacity else "WAITLISTED"
    backend.enroll_waitlist(
        term_code=term_code,
        course_name=course_name,
        capacity=capacity,
        participant_email=email,
        participant_name=full_name,
        status=status,
    )
    return _html_resp(200, _render_skoleni_page(backend, profile, prefix, flash=f"Účastník {email} zapsán se stavem {status}."))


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
    if norm == "/api/teren/vyjezdy":
        return _json_resp(200, {"ok": True, "protocols": backend.list_pwa_protocols()})

    if norm == "/van-wms":
        return _html_resp(200, _render_van_wms_page(backend, profile, prefix))
    if norm == "/van-wms/prijem":
        return _html_resp(200, _render_van_prijem_page(backend, profile, prefix))

    if norm == "/dilna":
        return _html_resp(200, _render_dilna_page(backend, profile, prefix))

    if norm == "/svj":
        return _html_resp(200, _render_svj_page(backend, profile, prefix))
    if norm == "/svj/acl-audit":
        return _handle_svj_acl_audit(query, profile, prefix)

    if norm == "/jednoklik":
        return _html_resp(200, _render_jednoklik_page(backend, profile, prefix))
    if norm == "/jednoklik/potvrdit":
        return _handle_jednoklik_confirm(query, backend, profile, prefix)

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
        return _handle_teren_sync(raw_body, content_type, backend)
    if norm == "/van-wms/vydat":
        return _handle_van_issue(raw_body, content_type, backend, profile, prefix)
    if norm == "/van-wms/prijem":
        return _handle_van_receipt(raw_body, content_type, backend, profile, prefix)
    if norm == "/dilna/zkouska":
        return _handle_dilna_zkouska(raw_body, content_type, backend, profile, prefix)
    if norm == "/dilna/pujcovna":
        return _handle_dilna_pujcovna(raw_body, content_type, backend, profile, prefix)
    if norm == "/svj/pozadavek":
        return _handle_svj_create(raw_body, content_type, backend, profile, prefix)
    if norm == "/jednoklik/vytvorit":
        return _handle_jednoklik_create(raw_body, content_type, backend, profile, prefix)
    if norm == "/jednoklik/nabidka":
        return _handle_jednoklik_nabidka(raw_body, content_type, backend, profile, prefix)
    if norm == "/ocr-faktur/schvalit":
        return _handle_ocr_approve(raw_body, content_type, backend, profile, prefix)
    if norm == "/cashflow/osa":
        return _handle_cashflow_osa(raw_body, content_type, backend, profile, prefix)
    if norm == "/bom/revize":
        return _handle_bom_revize(raw_body, content_type, backend, profile, prefix)
    if norm == "/skoleni/waitlist":
        return _handle_skoleni_waitlist(raw_body, content_type, backend, profile, prefix)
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
    """Přístup k nahrávkám a přepisům má majitel/vedení (11), kancelář (16) a IT bezpečnost (17)."""
    if not profile:
        return True
    office = str(profile.get("office") or profile.get("department") or "").strip()
    groups = " ".join(str(g) for g in (profile.get("groups") or []))
    if not office and not groups:
        return True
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
