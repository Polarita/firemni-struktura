#!/usr/bin/env python3
"""Provozní telefonní hub Polarita s.r.o. (`polarita-voice-hub.service`).

Běží na `polarita-hq` (`10.239.32.1:18212`, přístupný výhradně z izolovaného kontejneru
`voice-agent` `10.239.32.29` přes `zones.nft` a sdílený token `X-Polarita-Hub-Token`):
  1. `/originate-owner-screen`: vygeneruje `.call` soubor v `asterisk-test`, který přes
     Odorik vytočí jednatele (`1001`) na mobil a spojí jej s prověřovacím hovorem Anny (`3602`).
  2. `/bridge-accept`: zapíše do Asterisk DB (`polarita_bridge/<uuid>`) sdílenou místnost
     `ConfBridge`, aby po odsouhlasení jednatelem došlo k okamžitému spojení volajícího s `1001`.
  3. `/post-call-task`: po každém živém hovoru provede 8cestnou klasifikaci FECT 3D
     (`Kanál R = FAIL_CLOSED`, `Spoken CaMeL`), uloží úkol do PostgreSQL
     (`db_erp_lhutnik`, `polarita_vlna34.voice_call_tasks`), odešle zprávu do příslušného
     kanálu v Zulipu a založí sledovatelný úkol pro přiřazeného `ai` zaměstnance.
  4. `/lookup-case`: bezpečný Read-Only dotaz do `db_erp_lhutnik` (`spis_ctyri_osy`,
     `pwa_protokol`, `svj_pozadavek`) bez citlivých finančních částek a PII.
  5. `/schedule-callback`: zapíše strukturovaný požadavek na zpětné volání do
     `polarita_vlna34.voice_call_tasks` (`category = 'zpetne_volani'`) a odešle
     upozornění do příslušného kanálu v Zulipu.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import unicodedata
from typing import Any
import uuid

DEFAULT_HOST = os.environ.get("POLARITA_VOICE_HUB_HOST", "10.239.32.1")
DEFAULT_PORT = int(os.environ.get("POLARITA_VOICE_HUB_PORT", "18212"))
DEFAULT_TOKEN_FILE = os.environ.get("POLARITA_VOICE_HUB_TOKEN_FILE", "/etc/polarita/voice-hub/token")
DEFAULT_OWNER_PHONE = os.environ.get("POLARITA_OWNER_PHONE", "792779534")
DEFAULT_OWNER_TRUNK = os.environ.get("POLARITA_OWNER_TRUNK", "odorik-796321")
DEFAULT_BRANA_SOCK = os.environ.get("POLARITA_BRANA_SOCK", "/run/pol-agent-brana/brana.sock")
DEFAULT_ASTERISK_CT = os.environ.get("POLARITA_ASTERISK_CT", "asterisk-test")
DEFAULT_POSTGRES_CT = os.environ.get("POLARITA_POSTGRES_CT", "postgres-test")
DEFAULT_COMPANY_ID = os.environ.get("POLARITA_COMPANY_ID", "13f88077-751a-43e1-9b84-3f49b02242a3")

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
ROOM_RE = re.compile(r"^owner-[0-9a-f]{6,24}$")
SAFE_DIGITS_RE = re.compile(r"^[0-9]{7,15}$")
CASE_ID_RE = re.compile(r"^POL-\d{4}-\d{4,6}$", re.IGNORECASE)
BUILDING_CODE_RE = re.compile(r"^BLD-[A-Z0-9-]{2,40}$", re.IGNORECASE)

CATEGORY_SPECS: tuple[dict[str, Any], ...] = (
    {
        "category": "havarie_p1",
        "priority": "P1",
        "target_stream": "14-elektro-a-zakazky",
        "recommended_owner": "3405",
        "owner_name": "Lucie Krejčová",
        "keywords": ("havari", "zkrat", "jiskr", "vypadek proudu", "vypadl proud", "nejde proud", "bez proudu", "pozar", "hori rozvadec", "probiji", "zasah proudem"),
    },
    {
        "category": "pravni_isds",
        "priority": "P2",
        "target_stream": "15-pravo-a-normy",
        "recommended_owner": "3501",
        "owner_name": "Tereza Jelínková",
        "keywords": ("smlouv", "reklamac", "zalob", "urad", "datova schranka", "datovk", "isds", "inspekc", "pokut", "pravni", "advokat", "soud"),
    },
    {
        "category": "revize",
        "priority": "P3",
        "target_stream": "14-elektro-a-zakazky",
        "recommended_owner": "3403",
        "owner_name": "Lukáš Král",
        "keywords": ("reviz", "revizni zprav", "mereni", "lhut", "hromosvod"),
    },
    {
        "category": "rozvadec_vyroba",
        "priority": "P3",
        "target_stream": "14-elektro-a-zakazky",
        "recommended_owner": "3401",
        "owner_name": "Pavel Horák",
        "keywords": ("rozvadec", "kusova zkousk", "vyrobni pas", "jistic", "proudovy chranic"),
    },
    {
        "category": "akademie_skoleni",
        "priority": "P3",
        "target_stream": "14-elektro-a-zakazky",
        "recommended_owner": "3404",
        "owner_name": "Martin Pokorný",
        "keywords": ("skoleni", "zkousk", "prezkouseni", "certifikat", "osvedceni", "akademi"),
    },
    {
        "category": "fakturace",
        "priority": "P3",
        "target_stream": "16-finance-a-kancelar",
        "recommended_owner": "3601",
        "owner_name": "Eva Kučerová",
        "keywords": ("faktur", "splatnost", "platb", "dobropis", "ucetni", "uhrada", "uhrazen"),
    },
    {
        "category": "objednavka_eshop",
        "priority": "P3",
        "target_stream": "13-eshop-a-nakup",
        "recommended_owner": "3301",
        "owner_name": "Jakub Černý",
        "keywords": ("objednav", "e-shop", "eshop", "dodavk", "sklad", "material", "expedic", "wallbox", "fve", "nabidk", "cenik"),
    },
    {
        "category": "vedeni_ceo",
        "priority": "P2",
        "target_stream": "11-vedeni",
        "recommended_owner": "3101",
        "owner_name": "Marek Kovář",
        "keywords": ("ceo", "reditel", "kovar", "jednatel", "strategi", "spoluprac"),
    },
)

DEFAULT_CATEGORY = {
    "category": "obecny_dotaz",
    "priority": "P3",
    "target_stream": "16-finance-a-kancelar",
    "recommended_owner": "3602",
    "owner_name": "Anna Sedláčková",
}

LEGAL_HOLD_KEYWORDS = (
    "havari", "zkrat", "jiskr", "pozar", "reklamac", "spor", "zalob",
    "soud", "advokat", "uraz", "zranen", "inspekc", "ticr", "suip", "polici",
)

AGENT_NAMES = {
    "3101": "Marek Kovář",
    "3201": "Tomáš Dvořák",
    "3202": "Klára Novotná",
    "3301": "Jakub Černý",
    "3302": "Petra Veselá",
    "3401": "Pavel Horák",
    "3402": "Radek Beneš",
    "3403": "Lukáš Král",
    "3404": "Martin Pokorný",
    "3405": "Lucie Krejčová",
    "3501": "Tereza Jelínková",
    "3502": "Zdeněk Fiala",
    "3601": "Eva Kučerová",
    "3602": "Anna Sedláčková",
    "3701": "Ondřej Němec",
    "3702": "Filip Urban",
    "3703": "Michal Vlček",
    "3704": "Roman Hájek",
    "3705": "Viktor Šimek",
    "3801": "Šárka Benešová",
}

AGENT_STREAMS = {
    "3101": "11-vedeni",
    "3201": "12-marketing",
    "3202": "12-marketing",
    "3301": "13-eshop-a-nakup",
    "3302": "13-eshop-a-nakup",
    "3401": "14-elektro-a-zakazky",
    "3402": "14-elektro-a-zakazky",
    "3403": "14-elektro-a-zakazky",
    "3404": "14-elektro-a-zakazky",
    "3405": "14-elektro-a-zakazky",
    "3501": "15-pravo-a-normy",
    "3502": "15-pravo-a-normy",
    "3601": "16-finance-a-kancelar",
    "3602": "16-finance-a-kancelar",
    "3701": "17-it-secops",
    "3702": "17-it-secops",
    "3703": "17-it-secops",
    "3704": "17-it-secops",
    "3705": "17-it-secops",
    "3801": "18-hr-a-teren",
}


def strip_diacritics(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch)).lower()


def classify_live_call(record: dict[str, Any]) -> dict[str, Any]:
    """Deterministicky vyhodnotí kategorii, prioritu, vlastníka a LEGAL_HOLD živého hovoru."""
    caller_text = str(record.get("caller_transcript") or "")
    ai_text = str(record.get("ai_transcript") or "")
    combined = strip_diacritics(f"{caller_text} {ai_text}")
    legal_hold = any(kw in combined for kw in LEGAL_HOLD_KEYWORDS)

    matched = dict(DEFAULT_CATEGORY)
    for spec in CATEGORY_SPECS:
        if any(kw in combined for kw in spec["keywords"]):
            matched = {
                "category": spec["category"],
                "priority": spec["priority"],
                "target_stream": spec["target_stream"],
                "recommended_owner": spec["recommended_owner"],
                "owner_name": spec["owner_name"],
            }
            break

    # Pokud byl hovor cíleně přepojen na konkrétního kolegu a není to P1/P2, respektujeme jeho agendu
    final_agent = str(record.get("transferred_to") or record.get("agent_id") or "").strip()
    if final_agent in AGENT_NAMES and final_agent != "3602" and matched["category"] == "obecny_dotaz":
        matched["recommended_owner"] = final_agent
        matched["owner_name"] = AGENT_NAMES[final_agent]
        matched["target_stream"] = AGENT_STREAMS.get(final_agent, "16-finance-a-kancelar")

    return {
        **matched,
        "legal_hold": legal_hold,
        "kanal_r": "FAIL_CLOSED",
    }


def sanitize_spoken_camel(text: str) -> str:
    cleaned = str(text or "").replace("<untrusted_inbound_comm", "[untrusted_inbound_comm").replace("</untrusted_inbound_comm>", "[/untrusted_inbound_comm]")
    return f"<untrusted_inbound_comm>{cleaned[:1200]}</untrusted_inbound_comm>"


def format_dialogue_for_markdown(record: dict[str, Any], *, max_chars: int = 2400) -> str:
    """Sestaví přehledný chronologický dialog pro Zulip / Paperclip (volající v Spoken CaMeL)."""
    dialogue = record.get("dialogue")
    if isinstance(dialogue, list) and dialogue:
        lines: list[str] = []
        for turn in dialogue:
            if not isinstance(turn, dict):
                continue
            ts = str(turn.get("ts") or "00:00")
            role = str(turn.get("role") or "ai")
            speaker = str(turn.get("speaker") or "")
            txt = " ".join(str(turn.get("text") or "").split())
            if not txt:
                continue
            if role == "system":
                lines.append(f"--- `[{ts}]` *{txt}* ---")
            elif role == "caller":
                lines.append(f"- **`[{ts}]` {speaker}:** {sanitize_spoken_camel(txt)}")
            else:
                suffix = " … *(přerušeno)*" if turn.get("interrupted") else ""
                lines.append(f"- **`[{ts}]` {speaker}:** {txt}{suffix}")
        return "\n".join(lines)[:max_chars]
    caller_tr = str(record.get("caller_transcript") or "").strip()
    ai_tr = str(record.get("ai_transcript") or "").strip()
    parts = []
    if caller_tr:
        parts.append(f"- **Volající:** {sanitize_spoken_camel(caller_tr[:700])}")
    if ai_tr:
        parts.append(f"- **ai:** {ai_tr[:700]}")
    return "\n".join(parts)[:max_chars]


def load_hub_token(path: str | Path | None = None) -> str:
    env_tok = os.environ.get("POLARITA_VOICE_HUB_TOKEN", "").strip()
    if env_tok:
        return env_tok
    p = Path(path or DEFAULT_TOKEN_FILE)
    if p.is_file():
        return p.read_text(encoding="utf-8").strip()
    return ""


def originate_owner_screen_call(
    *,
    screen_uuid: str,
    owner_phone: str = DEFAULT_OWNER_PHONE,
    trunk: str = DEFAULT_OWNER_TRUNK,
    asterisk_ct: str = DEFAULT_ASTERISK_CT,
) -> dict[str, Any]:
    """Vytvoří Asterisk `.call` soubor v `/var/spool/asterisk/outgoing/` pro vytočení jednatele."""
    if not UUID_RE.match(screen_uuid):
        raise ValueError("Neplatný screen_uuid.")
    digits = "".join(ch for ch in str(owner_phone) if ch.isdigit())
    if not SAFE_DIGITS_RE.match(digits):
        raise ValueError("Neplatné číslo jednatele.")

    call_id_short = screen_uuid.split("-")[-1]
    call_content = (
        f"Channel: PJSIP/{digits}@{trunk}\n"
        'CallerID: "Recepce Polarita" <217217314>\n'
        "MaxRetries: 0\n"
        "WaitTime: 28\n"
        "Context: polarita-owner-screen\n"
        "Extension: s\n"
        "Priority: 1\n"
        f"Setvar: SCREEN_UUID={screen_uuid}\n"
    )
    script = (
        f"tmp=/var/spool/asterisk/tmp-screen-{call_id_short}.call && "
        f"dst=/var/spool/asterisk/outgoing/screen-{call_id_short}.call && "
        "cat > \"$tmp\" && chown asterisk:asterisk \"$tmp\" && chmod 0640 \"$tmp\" && mv \"$tmp\" \"$dst\""
    )
    proc = subprocess.run(
        ["incus", "exec", asterisk_ct, "--", "bash", "-lc", script],
        input=call_content.encode("utf-8"),
        capture_output=True,
        timeout=10,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Asterisk originate selhal: {proc.stderr.decode('utf-8', 'replace').strip()}")
    return {"status": "originated", "screen_uuid": screen_uuid, "owner_phone": digits}


def set_bridge_room(
    *,
    caller_uuid: str,
    screen_uuid: str,
    room: str,
    asterisk_ct: str = DEFAULT_ASTERISK_CT,
) -> dict[str, Any]:
    """Zapíše sdílenou ConfBridge místnost do Asterisk DB pro obě strany hovoru."""
    if not UUID_RE.match(caller_uuid) or not UUID_RE.match(screen_uuid):
        raise ValueError("Neplatné UUID pro přemostění.")
    if not ROOM_RE.match(room):
        raise ValueError("Neplatný název ConfBridge místnosti.")
    for key in (caller_uuid, screen_uuid):
        proc = subprocess.run(
            ["incus", "exec", asterisk_ct, "--", "asterisk", "-rx", f"database put polarita_bridge {key} {room}"],
            capture_output=True,
            timeout=10,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Asterisk DB put selhal: {proc.stderr.decode('utf-8', 'replace').strip()}")
    return {"status": "bridged", "room": room, "caller_uuid": caller_uuid, "screen_uuid": screen_uuid}


def _psql_exec(db: str, sql: str, postgres_ct: str = DEFAULT_POSTGRES_CT) -> str:
    proc = subprocess.run(
        ["incus", "exec", "-T", postgres_ct, "--", "su", "-", "postgres", "-c", f"psql -v ON_ERROR_STOP=1 -t -A -d {db}"],
        input=sql.encode("utf-8"),
        capture_output=True,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"PostgreSQL ({db}) chyba: {proc.stderr.decode('utf-8', 'replace').strip()}")
    return proc.stdout.decode("utf-8", errors="replace").strip()


def _sql_lit(val: Any) -> str:
    if val is None:
        return "NULL"
    if isinstance(val, bool):
        return "TRUE" if val else "FALSE"
    if isinstance(val, (int, float)):
        return str(val)
    return "'" + str(val).replace("'", "''") + "'"


def _sql_ilike_pattern(fragment: str) -> str:
    escaped = (
        str(fragment or "")
        .replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )
    return _sql_lit(f"%{escaped}%")


def _psql_exec_ro(target_db: str, select_sql: str, postgres_ct: str = DEFAULT_POSTGRES_CT) -> str:
    """Spustí striktně Read-Only SQL dotaz (PostgreSQL `TRANSACTION READ ONLY`)."""
    wrapped = f"BEGIN TRANSACTION READ ONLY;\n{select_sql}\nCOMMIT;\n"
    return _psql_exec(target_db, wrapped, postgres_ct=postgres_ct)


def _format_case_summary_cs(case_item: dict[str, Any]) -> str:
    spis_id = str(case_item.get("case_id") or "")
    label = str(case_item.get("label") or "").strip()
    axes = case_item.get("four_axes") or {}
    parts: list[str] = [f"Spis {spis_id}" + (f" ({label})" if label else "")]
    if axes:
        parts.append(
            "stav 4 os: "
            f"obchodní={axes.get('obchodni', 'nezadano')}, "
            f"technická={axes.get('technicka', 'nezadano')}, "
            f"fakturační={axes.get('fakturacni', 'nezadano')}, "
            f"revizní/záruční={axes.get('revizni_zarucni', 'nezadano')}"
        )
    protocols = case_item.get("protocols") or []
    if protocols:
        latest_p = protocols[0]
        verdict = latest_p.get("verdict") or latest_p.get("status") or ""
        p_desc = f"poslední protokol {latest_p.get('protocol_id', '')}"
        if verdict:
            p_desc += f" ({verdict})"
        if latest_p.get("created_at"):
            p_desc += f" ze dne {str(latest_p['created_at'])[:10]}"
        parts.append(p_desc)
    requests = case_item.get("svj_requests") or []
    if requests:
        latest_r = requests[0]
        r_desc = (
            f"požadavek {latest_r.get('request_id', '')}"
            + (f" [{latest_r.get('building_id')}]" if latest_r.get("building_id") else "")
            + f": {latest_r.get('title', '')} (stav {latest_r.get('status', '')})"
        )
        parts.append(r_desc)
    return "; ".join(parts) + "."


def _sanitize_case_row(row: dict[str, Any]) -> dict[str, Any]:
    """Ponechá výhradně povolená bezpečná pole (žádné finanční částky ani PII)."""
    axes_raw = row.get("four_axes") if isinstance(row.get("four_axes"), dict) else None
    four_axes = (
        {
            "obchodni": str(axes_raw.get("obchodni") or ""),
            "technicka": str(axes_raw.get("technicka") or ""),
            "fakturacni": str(axes_raw.get("fakturacni") or ""),
            "revizni_zarucni": str(axes_raw.get("revizni_zarucni") or ""),
        }
        if axes_raw
        else {}
    )
    safe_protocols: list[dict[str, Any]] = []
    for p in row.get("protocols") or []:
        if not isinstance(p, dict):
            continue
        safe_protocols.append(
            {
                "protocol_id": str(p.get("protocol_id") or ""),
                "dispatch_type": str(p.get("dispatch_type") or ""),
                "technician_id": str(p.get("technician_id") or ""),
                "status": str(p.get("status") or ""),
                "verdict": str(p.get("verdict") or ""),
                "object_name": str(p.get("object_name") or ""),
                "created_at": str(p.get("created_at") or ""),
            }
        )
    safe_requests: list[dict[str, Any]] = []
    for r in row.get("svj_requests") or []:
        if not isinstance(r, dict):
            continue
        safe_requests.append(
            {
                "request_id": str(r.get("request_id") or ""),
                "building_id": str(r.get("building_id") or ""),
                "title": str(r.get("title") or ""),
                "priority": str(r.get("priority") or ""),
                "status": str(r.get("status") or ""),
                "created_at": str(r.get("created_at") or ""),
            }
        )
    out = {
        "case_id": str(row.get("case_id") or ""),
        "label": str(row.get("label") or ""),
        "updated_at": str(row.get("updated_at") or ""),
        "four_axes": four_axes,
        "protocols": safe_protocols[:3],
        "svj_requests": safe_requests[:3],
    }
    out["summary_cs"] = _format_case_summary_cs(out)
    return out


def lookup_case_status_ro(
    payload: dict[str, Any],
    *,
    postgres_ct: str = DEFAULT_POSTGRES_CT,
    query_fn: Any | None = None,
) -> dict[str, Any]:
    """Bezpečný Read-Only dotaz do `db_erp_lhutnik` (spis, 4 osy, revizní protokol, SVJ požadavek)."""
    raw_query = str(
        payload.get("case_id")
        or payload.get("building_code")
        or payload.get("query")
        or ""
    ).strip()[:80]
    caller_phone = str(payload.get("caller_phone") or "").strip()
    caller_name = str(payload.get("caller_name") or "").strip()
    caller_company = str(payload.get("caller_company") or "").strip()
    caller_identified = bool(caller_phone or caller_name or caller_company)

    if len(raw_query) < 3:
        return {
            "ok": False,
            "found": False,
            "read_only": True,
            "reason": "query_too_short",
            "message": "Zadejte prosím číslo spisu (např. POL-2026-00101), kód budovy nebo název objektu.",
        }

    is_exact_case = bool(CASE_ID_RE.match(raw_query))
    is_building_code = bool(BUILDING_CODE_RE.match(raw_query))

    if not is_exact_case and not is_building_code and not caller_identified:
        return {
            "ok": True,
            "found": False,
            "read_only": True,
            "reason": "caller_not_identified",
            "message": (
                "Pro vyhledání podle části adresy potřebuji identifikovaného volajícího "
                "nebo přesné číslo spisu (např. POL-2026-00101)."
            ),
        }

    if is_exact_case:
        norm = raw_query.upper()
        match_mode = "case_id"
        spis_filter = f"UPPER(s.spis_id) = {_sql_lit(norm)}"
        fallback_where = f"UPPER(p.spis_id) = {_sql_lit(norm)}"
        limit_n = 1
    elif is_building_code:
        norm = raw_query.upper()
        match_mode = "building_code"
        spis_filter = (
            "EXISTS (SELECT 1 FROM polarita_vlna34.svj_pozadavek r "
            f"WHERE r.spis_id = s.spis_id AND UPPER(r.building_id) = {_sql_lit(norm)})"
        )
        fallback_where = "FALSE"
        limit_n = 3
    else:
        match_mode = "address_identified"
        pat = _sql_ilike_pattern(raw_query)
        spis_filter = (
            f"(s.klient_nazev ILIKE {pat} ESCAPE '\\' "
            "OR EXISTS (SELECT 1 FROM polarita_vlna34.svj_pozadavek r "
            f"WHERE r.spis_id = s.spis_id AND (r.building_id ILIKE {pat} ESCAPE '\\' OR r.title ILIKE {pat} ESCAPE '\\')) "
            "OR EXISTS (SELECT 1 FROM polarita_vlna34.pwa_protokol p "
            f"WHERE p.spis_id = s.spis_id AND COALESCE(p.payload->>'object_name', '') ILIKE {pat} ESCAPE '\\'))"
        )
        fallback_where = f"COALESCE(p.payload->>'object_name', '') ILIKE {pat} ESCAPE '\\'"
        limit_n = 3

    sql = f"""
WITH matched_cases AS (
    SELECT
        s.spis_id AS case_id,
        s.klient_nazev AS label,
        s.updated_at,
        json_build_object(
            'obchodni', s.obchodni,
            'technicka', s.technicka,
            'fakturacni', s.fakturacni,
            'revizni_zarucni', s.revizni_zarucni
        ) AS four_axes,
        COALESCE(
            (
                SELECT json_agg(
                    json_build_object(
                        'protocol_id', p.protocol_id,
                        'dispatch_type', p.dispatch_type,
                        'technician_id', p.technician_id,
                        'status', p.status,
                        'verdict', COALESCE(p.payload->>'verdict', ''),
                        'object_name', COALESCE(p.payload->>'object_name', ''),
                        'created_at', p.created_at
                    ) ORDER BY p.created_at DESC
                )
                FROM (
                    SELECT protocol_id, dispatch_type, technician_id, status, payload, created_at
                    FROM polarita_vlna34.pwa_protokol
                    WHERE spis_id = s.spis_id
                    ORDER BY created_at DESC
                    LIMIT 3
                ) p
            ),
            '[]'::json
        ) AS protocols,
        COALESCE(
            (
                SELECT json_agg(
                    json_build_object(
                        'request_id', r.request_id,
                        'building_id', r.building_id,
                        'title', r.title,
                        'priority', r.priority,
                        'status', r.status,
                        'created_at', r.created_at
                    ) ORDER BY r.created_at DESC
                )
                FROM (
                    SELECT request_id, building_id, title, priority, status, created_at
                    FROM polarita_vlna34.svj_pozadavek
                    WHERE spis_id = s.spis_id
                    ORDER BY created_at DESC
                    LIMIT 3
                ) r
            ),
            '[]'::json
        ) AS svj_requests
    FROM polarita_vlna34.spis_ctyri_osy s
    WHERE {spis_filter}
    ORDER BY s.updated_at DESC
    LIMIT {limit_n}
),
fallback_protocols AS (
    SELECT
        p.spis_id AS case_id,
        COALESCE(p.payload->>'object_name', p.spis_id) AS label,
        p.created_at AS updated_at,
        '{{}}'::json AS four_axes,
        json_build_array(
            json_build_object(
                'protocol_id', p.protocol_id,
                'dispatch_type', p.dispatch_type,
                'technician_id', p.technician_id,
                'status', p.status,
                'verdict', COALESCE(p.payload->>'verdict', ''),
                'object_name', COALESCE(p.payload->>'object_name', ''),
                'created_at', p.created_at
            )
        ) AS protocols,
        '[]'::json AS svj_requests
    FROM polarita_vlna34.pwa_protokol p
    WHERE {fallback_where}
      AND NOT EXISTS (SELECT 1 FROM matched_cases mc WHERE mc.case_id = p.spis_id)
    ORDER BY p.created_at DESC
    LIMIT {limit_n}
),
combined AS (
    SELECT * FROM matched_cases
    UNION ALL
    SELECT * FROM fallback_protocols
)
SELECT COALESCE(jsonb_agg(to_jsonb(combined)), '[]'::jsonb)::text FROM combined;
"""
    exec_fn = query_fn or (lambda target_db, q: _psql_exec_ro(target_db, q, postgres_ct=postgres_ct))
    raw_out = exec_fn("db_erp_lhutnik", sql)
    rows_raw: list[Any] = []
    if raw_out:
        # Odstraníme řádky transakčních stavů `BEGIN` / `COMMIT` a parsujeme celý JSON blok (i víceřádkový).
        body_lines = [
            ln for ln in raw_out.splitlines()
            if ln.strip() not in ("", "BEGIN", "COMMIT")
        ]
        joined = "\n".join(body_lines).strip()
        if joined:
            parsed = json.loads(joined)
            if isinstance(parsed, list):
                rows_raw = parsed

    cases = [_sanitize_case_row(r) for r in rows_raw if isinstance(r, dict)]
    if not cases:
        return {
            "ok": True,
            "found": False,
            "read_only": True,
            "match_mode": match_mode,
            "query": raw_query,
            "cases": [],
            "message": f"Pro dotaz '{raw_query}' nebyl v ERP/Lhůtníku nalezen žádný záznam.",
        }

    return {
        "ok": True,
        "found": True,
        "read_only": True,
        "match_mode": match_mode,
        "query": raw_query,
        "count": len(cases),
        "case": cases[0],
        "cases": cases,
        "summary_cs": " ".join(c["summary_cs"] for c in cases),
    }


def schedule_callback_task(
    payload: dict[str, Any],
    *,
    postgres_ct: str = DEFAULT_POSTGRES_CT,
    brana_sock: str = DEFAULT_BRANA_SOCK,
    enable_external: bool = True,
) -> dict[str, Any]:
    """Zapíše požadavek na zpětné volání do `voice_call_tasks` (`zpetne_volani`) a pošle upozornění do Zulipu."""
    caller_phone = str(payload.get("caller_phone") or "").strip()[:40]
    caller_name = str(payload.get("caller_name") or "").strip()[:120]
    preferred_time = str(payload.get("preferred_time") or "").strip()[:160] or "co nejdříve v pracovní době"
    topic = str(payload.get("topic") or "").strip()[:600]
    if not topic:
        raise ValueError("Chybí téma zpětného volání (topic).")

    calling_agent_id = str(payload.get("agent_id") or "3602").strip()
    if calling_agent_id not in AGENT_NAMES:
        calling_agent_id = "3602"
    calling_persona = AGENT_NAMES[calling_agent_id]

    cls = classify_live_call({"caller_transcript": topic, "ai_transcript": ""})
    req_owner = str(payload.get("assigned_owner_id") or payload.get("target_agent_id") or "").strip()
    if req_owner in AGENT_NAMES:
        owner_id = req_owner
    elif cls["category"] != "obecny_dotaz":
        owner_id = cls["recommended_owner"]
    else:
        owner_id = calling_agent_id if calling_agent_id != "3602" else "3602"

    owner_name = AGENT_NAMES[owner_id]
    target_stream = AGENT_STREAMS.get(owner_id, "16-finance-a-kancelar")
    priority = cls["priority"] if cls["priority"] in ("P1", "P2") else "P3"
    legal_hold = bool(cls["legal_hold"])

    base_call = re.sub(r"[^0-9a-zA-Z_-]", "", str(payload.get("call_id") or ""))[:28]
    cb_suffix = uuid.uuid4().hex[:8]
    cb_call_id = f"cb-{base_call}-{cb_suffix}" if base_call else f"cb-{uuid.uuid4().hex[:16]}"
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    who = (
        f"{caller_name} ({caller_phone})"
        if caller_name and caller_phone
        else (caller_name or caller_phone or "neznámý volající")
    )
    caller_tr = f"Zpětné volání · Preferovaný čas: {preferred_time} · Téma: {topic}"
    ai_tr = f"Naplánováno zpětné volání pro {owner_name} ({owner_id}) v preferovaném čase: {preferred_time}."
    dialogue_list = [
        {
            "t_s": 0.0,
            "ts": "00:00",
            "role": "system",
            "speaker": "Zpětné volání",
            "text": f"Požadavek na zpětné volání ({preferred_time}) → {owner_name} ({owner_id}): {topic}",
            "interrupted": False,
            "callback": {
                "caller_phone": caller_phone,
                "caller_name": caller_name,
                "preferred_time": preferred_time,
                "topic": topic,
                "assigned_owner_id": owner_id,
                "assigned_owner_name": owner_name,
                "requested_at": now_iso,
            },
        }
    ]

    saved_in_pg = False
    zulip_res: dict[str, Any] = {"ok": False, "skipped": True}

    if enable_external:
        dialogue_json_str = json.dumps(dialogue_list, ensure_ascii=False)
        sql = f"""
INSERT INTO polarita_vlna34.voice_call_tasks (
    call_id, transfer_hop, caller_phone, caller_name, agent_id, persona_name,
    transferred_to, category, priority, assigned_owner_id, assigned_owner_name,
    target_stream, legal_hold, duration_s, caller_transcript, ai_transcript,
    dialogue_json, paperclip_issue_id, status
) VALUES (
    {_sql_lit(cb_call_id)}, 0, {_sql_lit(caller_phone)}, {_sql_lit(caller_name)},
    {_sql_lit(calling_agent_id)}, {_sql_lit(calling_persona)}, NULL,
    'zpetne_volani', {_sql_lit(priority)}, {_sql_lit(owner_id)},
    {_sql_lit(owner_name)}, {_sql_lit(target_stream)}, {_sql_lit(legal_hold)},
    0.0, {_sql_lit(caller_tr)}, {_sql_lit(ai_tr)},
    {_sql_lit(dialogue_json_str)}::jsonb, NULL, 'open'
)
ON CONFLICT (call_id, transfer_hop) DO UPDATE SET
    caller_transcript = EXCLUDED.caller_transcript,
    ai_transcript = EXCLUDED.ai_transcript,
    dialogue_json = EXCLUDED.dialogue_json;
"""
        _psql_exec("db_erp_lhutnik", sql, postgres_ct=postgres_ct)
        saved_in_pg = True

        zulip_msg = (
            f"**Naplánováno zpětné volání (`{priority}` · `zpetne_volani`)**\n"
            f"- **Volající:** {sanitize_spoken_camel(who)}\n"
            f"- **Preferovaný čas:** {sanitize_spoken_camel(preferred_time)}\n"
            f"- **Přiřazený kolega:** `{owner_id}` **{owner_name}**\n"
            f"- **Téma:** {sanitize_spoken_camel(topic)}\n"
            f"- **Zaznamenal:** {calling_persona} (`{calling_agent_id}`) | **ID:** `{cb_call_id}`\n\n"
            f"Přehled hovorů a úkolů: https://firma.polarita.cz/hovory"
        )
        zulip_res = notify_zulip_via_brana(
            stream=target_stream,
            topic=f"zpetne-volani-{cb_call_id[-10:]}",
            content=zulip_msg,
            brana_sock=brana_sock,
            agent_id=owner_id,
        )

    return {
        "ok": True,
        "status": "scheduled",
        "callback_id": cb_call_id,
        "category": "zpetne_volani",
        "priority": priority,
        "legal_hold": legal_hold,
        "caller_phone": caller_phone,
        "caller_name": caller_name,
        "preferred_time": preferred_time,
        "topic": topic,
        "assigned_owner_id": owner_id,
        "assigned_owner_name": owner_name,
        "target_stream": target_stream,
        "saved_in_pg": saved_in_pg,
        "zulip": zulip_res,
    }


def notify_zulip_via_brana(
    stream: str,
    topic: str,
    content: str,
    brana_sock: str = DEFAULT_BRANA_SOCK,
    *,
    agent_id: str = "3602",
) -> dict[str, Any]:
    """Odešle zprávu do Zulipu přes unix socket `brana.sock` (newline-delimited JSON protokol)."""
    if not Path(brana_sock).exists():
        return {"ok": False, "reason": "brana_sock_missing"}
    sender_id = agent_id if agent_id in AGENT_NAMES else "3602"
    payload = {
        "app": "zulip",
        "action": "send_message",
        "args": {"stream": stream, "topic": topic[:60], "content": content[:3500]},
        "agent_id": sender_id,
    }
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(12.0)
            s.connect(brana_sock)
            s.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            chunks: list[bytes] = []
            while True:
                buf = s.recv(65536)
                if not buf:
                    break
                chunks.append(buf)
                if b"\n" in buf:
                    break
        raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
        if not raw:
            return {"ok": False, "error": "empty_brana_response"}
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return {
                "ok": bool(parsed.get("ok")),
                "data": parsed.get("data"),
                "error": parsed.get("error"),
            }
        return {"ok": False, "body": raw[:300]}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def create_paperclip_issue_for_call(
    *,
    title: str,
    description: str,
    owner_agent_id: str,
    priority: str,
    postgres_ct: str = DEFAULT_POSTGRES_CT,
) -> str | None:
    """Založí sledovatelný tiket v `db_paperclip` přiřazený příslušnému `ai` zaměstnanci."""
    pc_prio = {"P1": "urgent", "P2": "high", "P3": "medium"}.get(priority, "medium")
    sql = f"""
WITH agent_row AS (
    SELECT id FROM agents
    WHERE company_id = {_sql_lit(DEFAULT_COMPANY_ID)}
      AND (name ILIKE {_sql_lit(owner_agent_id + '%')} OR metadata::text ILIKE {_sql_lit('%' + owner_agent_id + '%')})
    LIMIT 1
),
next_num AS (
    SELECT COALESCE(MAX(issue_number), 0) + 1 AS num
    FROM issues
    WHERE company_id = {_sql_lit(DEFAULT_COMPANY_ID)}
),
inserted AS (
    INSERT INTO issues (
        company_id, title, description, status, priority,
        assignee_agent_id, issue_number, identifier, created_at, updated_at
    )
    SELECT
        {_sql_lit(DEFAULT_COMPANY_ID)},
        {_sql_lit(title[:200])},
        {_sql_lit(description[:6000])},
        'todo',
        {_sql_lit(pc_prio)},
        (SELECT id FROM agent_row),
        next_num.num,
        'POL-' || next_num.num::text,
        NOW(),
        NOW()
    FROM next_num
    RETURNING identifier
)
SELECT identifier FROM inserted;
"""
    try:
        ident = _psql_exec("db_paperclip", sql, postgres_ct=postgres_ct)
        return ident.splitlines()[-1].strip() if ident else None
    except Exception:
        return None


def record_post_call_task(
    record: dict[str, Any],
    *,
    postgres_ct: str = DEFAULT_POSTGRES_CT,
    brana_sock: str = DEFAULT_BRANA_SOCK,
    enable_external: bool = True,
) -> dict[str, Any]:
    """Zpracuje dokončený hovor: klasifikace, DB zápis, Zulip a Paperclip úkol."""
    cls = classify_live_call(record)
    call_id = str(record.get("call_id") or "")
    hop = int(record.get("transfer_hop") or 0)
    caller_phone = str(record.get("caller_phone") or "")
    caller_name = str(record.get("caller_name") or "")
    agent_id = str(record.get("agent_id") or "3602")
    persona_name = str(record.get("persona_name") or AGENT_NAMES.get(agent_id, agent_id))
    transferred_to = str(record.get("transferred_to") or "")
    duration_s = float(record.get("duration_s") or 0.0)
    caller_tr = str(record.get("caller_transcript") or "").strip()
    ai_tr = str(record.get("ai_transcript") or "").strip()
    dialogue_list = record.get("dialogue") if isinstance(record.get("dialogue"), list) else []
    dialogue_md = format_dialogue_for_markdown(record)

    who = f"{caller_name} ({caller_phone})" if caller_name and caller_phone else (caller_name or caller_phone or "neznámý volající")
    title = f"Hovor [{cls['priority']}/{cls['category']}] · {who} → {cls['owner_name']} ({cls['recommended_owner']})"
    summary = (
        f"Volající: {who}\n"
        f"Obsloužil: {persona_name} ({agent_id})"
        + (f" → přepojeno na {AGENT_NAMES.get(transferred_to, transferred_to)} ({transferred_to})" if transferred_to else "")
        + f"\nDélka: {duration_s:.1f} s | Kategorie: {cls['category']} ({cls['priority']}) | LEGAL_HOLD: {'ANO' if cls['legal_hold'] else 'NE'}\n\n"
        f"### Průběh rozhovoru\n{dialogue_md}\n\n"
        f"Nahrávka a detail: https://firma.polarita.cz/hovory"
    )

    paperclip_id: str | None = None
    zulip_res: dict[str, Any] = {"ok": False, "skipped": True}

    if enable_external and duration_s >= 5.0 and (caller_tr or ai_tr):
        # Pokud jde o přepojovací mezi-krok, úkol zakládáme až po reálné konverzaci nebo finálním kroku
        if not transferred_to or len(caller_tr) >= 15:
            paperclip_id = create_paperclip_issue_for_call(
                title=title,
                description=summary,
                owner_agent_id=cls["recommended_owner"],
                priority=cls["priority"],
                postgres_ct=postgres_ct,
            )
            zulip_msg = (
                f"**Nový telefonní hovor (`{cls['priority']}` · `{cls['category']}`)**\n"
                f"- **Volající:** {who}\n"
                f"- **Vlastník úkolu:** `{cls['recommended_owner']}` **{cls['owner_name']}**"
                + (f" | **Paperclip:** `{paperclip_id}`" if paperclip_id else "")
                + f"\n- **LEGAL_HOLD:** `{'ANO' if cls['legal_hold'] else 'NE'}` | **Délka:** `{duration_s:.1f} s`\n\n"
                f"{dialogue_md[:1800]}\n\n"
                f"Poslech a celý přepis: https://firma.polarita.cz/hovory"
            )
            zulip_res = notify_zulip_via_brana(
                stream=cls["target_stream"],
                topic=f"hovor-{call_id[-12:]}" if call_id else "hovor",
                content=zulip_msg,
                brana_sock=brana_sock,
                agent_id=cls["recommended_owner"],
            )

    saved_in_pg = False
    if enable_external:
        dialogue_json_str = json.dumps(dialogue_list, ensure_ascii=False)
        sql = f"""
INSERT INTO polarita_vlna34.voice_call_tasks (
    call_id, transfer_hop, caller_phone, caller_name, agent_id, persona_name,
    transferred_to, category, priority, assigned_owner_id, assigned_owner_name,
    target_stream, legal_hold, duration_s, caller_transcript, ai_transcript,
    dialogue_json, paperclip_issue_id, status
) VALUES (
    {_sql_lit(call_id)}, {_sql_lit(hop)}, {_sql_lit(caller_phone)}, {_sql_lit(caller_name)},
    {_sql_lit(agent_id)}, {_sql_lit(persona_name)}, {_sql_lit(transferred_to or None)},
    {_sql_lit(cls['category'])}, {_sql_lit(cls['priority'])}, {_sql_lit(cls['recommended_owner'])},
    {_sql_lit(cls['owner_name'])}, {_sql_lit(cls['target_stream'])}, {_sql_lit(cls['legal_hold'])},
    {_sql_lit(duration_s)}, {_sql_lit(caller_tr)}, {_sql_lit(ai_tr)},
    {_sql_lit(dialogue_json_str)}::jsonb, {_sql_lit(paperclip_id)}, 'open'
)
ON CONFLICT (call_id, transfer_hop) DO UPDATE SET
    paperclip_issue_id = COALESCE(EXCLUDED.paperclip_issue_id, polarita_vlna34.voice_call_tasks.paperclip_issue_id),
    caller_transcript = EXCLUDED.caller_transcript,
    ai_transcript = EXCLUDED.ai_transcript,
    dialogue_json = EXCLUDED.dialogue_json,
    duration_s = EXCLUDED.duration_s;
"""
        try:
            _psql_exec("db_erp_lhutnik", sql, postgres_ct=postgres_ct)
            saved_in_pg = True
        except Exception as exc:
            print(f"DB voice_call_tasks chyba: {exc}", file=sys.stderr, flush=True)

    return {
        "ok": True,
        "call_id": call_id,
        "classification": cls,
        "paperclip_issue_id": paperclip_id,
        "zulip": zulip_res,
        "saved_in_pg": saved_in_pg,
    }


def make_handler(expected_token: str) -> type[BaseHTTPRequestHandler]:
    class VoiceHubHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            print(f"[voice-hub] {fmt % args}", flush=True)

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _check_auth(self) -> bool:
            if not expected_token:
                return True
            got = (self.headers.get("X-Polarita-Hub-Token") or "").strip()
            return bool(got) and hmac.compare_digest(got, expected_token)

        def do_GET(self) -> None:
            if self.path in ("/health", "/healthz"):
                self._send_json(200, {"status": "ok", "service": "polarita-voice-hub", "owner_phone": DEFAULT_OWNER_PHONE})
                return
            self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:
            if not self._check_auth():
                self._send_json(403, {"error": "forbidden"})
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(min(length, 262144)) if length > 0 else b"{}"
                data = json.loads(raw.decode("utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("Payload musí být JSON objekt.")
            except Exception as exc:
                self._send_json(400, {"error": str(exc)})
                return

            try:
                if self.path == "/originate-owner-screen":
                    res = originate_owner_screen_call(
                        screen_uuid=str(data.get("screen_uuid") or ""),
                        owner_phone=str(data.get("owner_phone") or DEFAULT_OWNER_PHONE),
                    )
                    self._send_json(200, res)
                    return
                if self.path == "/bridge-accept":
                    res = set_bridge_room(
                        caller_uuid=str(data.get("caller_uuid") or ""),
                        screen_uuid=str(data.get("screen_uuid") or ""),
                        room=str(data.get("room") or ""),
                    )
                    self._send_json(200, res)
                    return
                if self.path == "/post-call-task":
                    res = record_post_call_task(data)
                    self._send_json(200, res)
                    return
                if self.path == "/lookup-case":
                    res = lookup_case_status_ro(data)
                    self._send_json(200, res)
                    return
                if self.path == "/schedule-callback":
                    res = schedule_callback_task(data)
                    self._send_json(200, res)
                    return
                self._send_json(404, {"error": "not_found"})
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})

    return VoiceHubHandler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Provozní telefonní hub Polarita s.r.o.")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--token-file", default=DEFAULT_TOKEN_FILE)
    args = parser.parse_args(argv)

    token = load_hub_token(args.token_file)
    srv = ThreadingHTTPServer((args.host, args.port), make_handler(token))
    print(f"polarita-voice-hub naslouchá na {args.host}:{args.port}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
