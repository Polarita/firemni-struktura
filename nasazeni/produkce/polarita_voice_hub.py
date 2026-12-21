#!/usr/bin/env python3
"""Provozní telefonní hub Polarita s.r.o. (`polarita-voice-hub.service`).

Běží na `polarita-hq` (`10.239.32.1:18212`, přístupný výhradně z izolovaného kontejneru
`voice-agent` `10.239.32.29` přes `zones.nft` a sdílený token `X-Polarita-Hub-Token`):
  1. `/screen-transfer`: vygeneruje `.call` soubor v `asterisk-test`, který vytočí
     klapku příjemce. Pouze u oprávněného držitele může použít zálohu.
  2. `/bridge-accept`: zapíše do Asterisk DB (`polarita_bridge/<uuid>`) sdílenou místnost
     `ConfBridge`, pro spojení po výslovném souhlasu příjemce.
  3. `/post-call-task`: po každém živém hovoru provede 8cestnou klasifikaci FECT 3D
     (`Kanál R = FAIL_CLOSED`, `Spoken CaMeL`), uloží úkol do PostgreSQL
     (`db_erp_lhutnik`, `polarita_vlna34.voice_call_tasks`), odešle zprávu do příslušného
     kanálu v Zulipu a založí sledovatelný úkol pro přiřazeného `ai` zaměstnance.
  4. `/lookup-case`: bezpečný Read-Only dotaz do `db_erp_lhutnik` (`spis_ctyri_osy`,
     `pwa_protokol`, `svj_pozadavek`) bez citlivých finančních částek a PII.
  5. `/schedule-callback`: zapíše strukturovaný požadavek na zpětné volání do
     `polarita_vlna34.voice_call_tasks` (`category = 'zpetne_volani'`) a odešle
     upozornění do příslušného kanálu v Zulipu.
  6. `/internal-request`: žádost o zavolání na vlastní klapku po ověření identity.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hmac
import hashlib
import time
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
from functools import lru_cache
import unicodedata
from typing import Any
import urllib.error
import urllib.request
import uuid
from zoneinfo import ZoneInfo

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import polarita_telefon as phone
from polarita_ustredna import Pbx
from polarita_adresar import AI_DIRECTORY, BY_ROLE, NAMES as AGENT_NAMES, RECEPTION, VERSION

DEFAULT_HOST = os.environ.get("POLARITA_VOICE_HUB_HOST", "10.239.32.1")
DEFAULT_PORT = int(os.environ.get("POLARITA_VOICE_HUB_PORT", "18212"))
DEFAULT_TOKEN_FILE = os.environ.get("POLARITA_VOICE_HUB_TOKEN_FILE", "/run/polarita-telefon/hub-token")
DEFAULT_BRANA_SOCK = os.environ.get("POLARITA_BRANA_SOCK", "/run/pol-agent-brana/brana.sock")
DEFAULT_ASTERISK_CT = os.environ.get("POLARITA_ASTERISK_CT", "asterisk-test")
DEFAULT_POSTGRES_CT = os.environ.get("POLARITA_POSTGRES_CT", "postgres-test")
DEFAULT_PAPERCLIP_CT = os.environ.get("POLARITA_PAPERCLIP_CT", "paperclip-test")
DEFAULT_PAPERCLIP_HOST = os.environ.get("POLARITA_PAPERCLIP_HOST", "127.0.0.1:3100")
DEFAULT_COMPANY_ID = os.environ.get("POLARITA_COMPANY_ID", "13f88077-751a-43e1-9b84-3f49b02242a3")
DEFAULT_MEMORY_HOST = os.environ.get("POLARITA_MEMORY_HOST", "10.239.32.30")
DEFAULT_MEMORY_PORT = int(os.environ.get("POLARITA_MEMORY_PORT", "8710"))
DEFAULT_MEMORY_TOKEN_FILE = os.environ.get("POLARITA_MEMORY_TOKEN_FILE", "/run/polarita-memory/api-token")
DEFAULT_TELEGRAM_SOCK = os.environ.get(
    "POLARITA_TELEGRAM_SOCK",
    "/srv/polarita/data/checkmk/test/.telegram-alert.sock",
)
DEFAULT_QUIET_START_HOUR = int(os.environ.get("POLARITA_CALLBACK_QUIET_START", "21"))
DEFAULT_QUIET_END_HOUR = int(os.environ.get("POLARITA_CALLBACK_QUIET_END", "8"))
DEFAULT_CALLBACK_COOLDOWN_S = int(os.environ.get("POLARITA_CALLBACK_COOLDOWN_S", "300"))
DEFAULT_CALLBACK_POLL_S = int(os.environ.get("POLARITA_CALLBACK_POLL_S", "20"))
PRAGUE_TZ = ZoneInfo("Europe/Prague")
CALLBACK_HEX12_RE = re.compile(r"^[0-9a-f]{12}$")
EXECUTIVE_TOOL_AGENTS = frozenset({BY_ROLE.get("ceo", "3101"), RECEPTION})

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
ROOM_RE = re.compile(r"^owner-[0-9a-f]{6,24}$")
CASE_ID_RE = re.compile(r"^POL-\d{4}-\d{4,6}$", re.IGNORECASE)
BUILDING_CODE_RE = re.compile(r"^BLD-[A-Z0-9-]{2,40}$", re.IGNORECASE)

CATEGORY_SPECS: tuple[dict[str, Any], ...] = (
    {
        "category": "havarie_p1",
        "priority": "P1",
        "target_stream": "14-elektro-a-zakazky",
        "recommended_owner": BY_ROLE.get("zakazky", RECEPTION),
        "owner_name": AGENT_NAMES[BY_ROLE.get("zakazky", RECEPTION)],
        "keywords": ("havari", "zkrat", "jiskr", "vypadek proudu", "vypadl proud", "nejde proud", "bez proudu", "pozar", "hori rozvadec", "probiji", "zasah proudem"),
    },
    {
        "category": "pravni_isds",
        "priority": "P2",
        "target_stream": "15-pravo-a-normy",
        "recommended_owner": BY_ROLE.get("pravni-specialista", RECEPTION),
        "owner_name": AGENT_NAMES[BY_ROLE.get("pravni-specialista", RECEPTION)],
        "keywords": ("smlouv", "reklamac", "zalob", "urad", "datova schranka", "datovk", "isds", "inspekc", "pokut", "pravni", "advokat", "soud"),
    },
    {
        "category": "revize",
        "priority": "P3",
        "target_stream": "14-elektro-a-zakazky",
        "recommended_owner": BY_ROLE.get("revizak", RECEPTION),
        "owner_name": AGENT_NAMES[BY_ROLE.get("revizak", RECEPTION)],
        "keywords": ("reviz", "revizni zprav", "mereni", "lhut", "hromosvod"),
    },
    {
        "category": "rozvadec_vyroba",
        "priority": "P3",
        "target_stream": "14-elektro-a-zakazky",
        "recommended_owner": BY_ROLE.get("projektant", RECEPTION),
        "owner_name": AGENT_NAMES[BY_ROLE.get("projektant", RECEPTION)],
        "keywords": ("rozvadec", "kusova zkousk", "vyrobni pas", "jistic", "proudovy chranic"),
    },
    {
        "category": "akademie_skoleni",
        "priority": "P3",
        "target_stream": "14-elektro-a-zakazky",
        "recommended_owner": BY_ROLE.get("skolitel", RECEPTION),
        "owner_name": AGENT_NAMES[BY_ROLE.get("skolitel", RECEPTION)],
        "keywords": ("skoleni", "zkousk", "prezkouseni", "certifikat", "osvedceni", "akademi"),
    },
    {
        "category": "fakturace",
        "priority": "P3",
        "target_stream": "16-finance-a-kancelar",
        "recommended_owner": BY_ROLE.get("ucetni", RECEPTION),
        "owner_name": AGENT_NAMES[BY_ROLE.get("ucetni", RECEPTION)],
        "keywords": ("faktur", "splatnost", "platb", "dobropis", "ucetni", "uhrada", "uhrazen"),
    },
    {
        "category": "objednavka_eshop",
        "priority": "P3",
        "target_stream": "13-eshop-a-nakup",
        "recommended_owner": BY_ROLE.get("eshop", RECEPTION),
        "owner_name": AGENT_NAMES[BY_ROLE.get("eshop", RECEPTION)],
        "keywords": ("objednav", "e-shop", "eshop", "dodavk", "sklad", "material", "expedic", "wallbox", "fve", "nabidk", "cenik"),
    },
    {
        "category": "vedeni_ceo",
        "priority": "P2",
        "target_stream": "11-vedeni",
        "recommended_owner": BY_ROLE.get("ceo", RECEPTION),
        "owner_name": AGENT_NAMES[BY_ROLE.get("ceo", RECEPTION)],
        "keywords": ("ceo", "reditel", "kovar", "jednatel", "strategi", "spoluprac"),
    },
)

DEFAULT_CATEGORY = {
    "category": "obecny_dotaz",
    "priority": "P3",
    "target_stream": "16-finance-a-kancelar",
    "recommended_owner": BY_ROLE.get("tajemnik", RECEPTION),
    "owner_name": AGENT_NAMES[BY_ROLE.get("tajemnik", RECEPTION)],
}

LEGAL_HOLD_KEYWORDS = (
    "havari", "zkrat", "jiskr", "pozar", "reklamac", "spor", "zalob",
    "soud", "advokat", "uraz", "zranen", "inspekc", "ticr", "suip", "polici",
)

_DEPARTMENT_STREAMS = {
    "11": "11-vedeni",
    "12": "12-marketing",
    "13": "13-eshop-a-nakup",
    "14": "14-elektro-a-zakazky",
    "15": "15-pravo-a-normy",
    "16": "16-finance-a-kancelar",
    "17": "17-it-secops",
    "18": "18-hr-a-teren",
}
AGENT_STREAMS = {ext: _DEPARTMENT_STREAMS[dept] for ext, _, _, _, dept in AI_DIRECTORY if dept in _DEPARTMENT_STREAMS}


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
    if final_agent in AGENT_NAMES and final_agent != RECEPTION and matched["category"] == "obecny_dotaz":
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



_SCREEN_ID = re.compile(r"00009001-0000-4000-8002-[0-9a-f]{12}")


def _fallback_channel(person, policy, caller_uuid):
    """Pouze předem schválená záloha konkrétního příjemce při živém předání."""
    target = policy.get("fallback")
    if person.role != "STAT" or not isinstance(target, dict):
        return None
    digits, trunk = target.get("number"), target.get("trunk")
    if (not isinstance(digits, str) or not re.fullmatch(r"(?:420)?[0-9]{9}", digits)
            or not isinstance(trunk, str) or not re.fullmatch(r"odorik-[0-9]+", trunk)):
        return None
    marker, node = caller_uuid.split("-")[-2:]
    # Zobrazené číslo pouze brání smyčce. U skrytého čísla zálohu nelze ověřit.
    if marker == "8000" or (marker == "8001" and node[-9:] == digits[-9:]):
        return None
    return f"PJSIP/{digits}@{trunk}"


@lru_cache(maxsize=1)
def _profile():
    # Stejné čtení Keycloaku jako v osobním profilu. Identitu určuje služba.
    import importlib.util
    spec = importlib.util.spec_from_file_location("_telefon_profil", Path(__file__).with_name("polarita-muj-profil.py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_control = Pbx(DEFAULT_ASTERISK_CT)


def _pbx(command: str) -> str:
    return _control.request("cli", command)


def _has_internal_contact(ext: str) -> bool:
    if not phone.employee(ext):
        raise ValueError("Neplatná klapka.")
    output = _pbx("pjsip show aor " + ext)
    if not re.search(r"(?m)^\s*Aor:\s+" + ext + r"\s", output):
        raise RuntimeError("Ústředna nepotvrdila stav klapky.")
    return any(re.match(r"^\s*Contact:\s+" + ext + "/", line) and "Avail" in line.split()
               for line in output.splitlines())


def _live_sip(call_id, ext=None):
    return bool(_waiting_channel(call_id, _pbx("core show channels concise"), ext))


def _submit_call(asterisk_ct: str, content: str) -> None:
    if asterisk_ct != DEFAULT_ASTERISK_CT or _control.request("call", content) != "queued":
        raise RuntimeError("Ústředna nepotvrdila přijetí žádosti.")


def place_internal(person):
    """Jediný výstup pro samoobsluhu, nikdy nepoužívá veřejnou telefonní síť."""
    ext = person.extension
    if not _has_internal_contact(ext):
        return "unavailable"
    if phone.resolve(_profile(), ext) != person:
        return "changed"
    if not phone.reserve(person, "internal"):
        return "recent"
    callback = f"0000{RECEPTION}-0000-4000-8003-{uuid.uuid4().hex[:12]}"
    _submit_call(DEFAULT_ASTERISK_CT, (
        f"Channel: PJSIP/{ext}\n"
        f'CallerID: "Recepce Polarita" <{RECEPTION}>\n'
        "MaxRetries: 0\nWaitTime: 25\n"
        "Application: AudioSocket\n"
        f"Data: {callback},10.239.32.29:9092\n"
    ))
    print(f"telefon internal queued ext={ext}", flush=True)
    return "queued"


def request_self(call_id, ext, after_hangup):
    sip = phone.SIP_ID.fullmatch(call_id)
    if sip:
        origin = sip.group(1)
        if not phone.employee(origin) or (ext and ext != origin):
            return {"status": "not_allowed", "instruction": "Volat lze pouze na vlastní klapku."}
        if after_hangup is not True:
            return {"status": "ask", "instruction": "Zeptej se, zda máš zavolat po zavěšení. Vyčkej na ano."}
        if not _live_sip(call_id, origin):
            return {"status": "unverified", "instruction": "Nabídni volání z přihlášeného profilu."}
        person = phone.resolve(_profile(), origin)
        if not person:
            return {"status": "unverified"}
        queued = phone.issue(person, "hangup", seconds=1800, key=call_id)
        if queued != call_id:
            return {"status": "recent"}
        return {"status": "deferred", "instruction": "Zavoláš na stejnou klapku po zavěšení do 30 minut."}
    if not re.fullmatch(r"0000[0-9]{4}-[0-9]{4}-4000-800[01]-[0-9]{12}", call_id):
        return {"status": "not_allowed"}
    if not phone.employee(ext):
        return {"status": "ask", "instruction": "Zeptej se na vlastní čtyřmístnou klapku zaměstnance."}
    person = phone.resolve(_profile(), ext)
    if person:
        phone.issue(person, "confirm")
    # Stejná odpověď i pro neobsazenou klapku. CallerID není přihlášení.
    return {"status": "awaiting_profile", "instruction":
            "Zatím nic nevyzvání. Řekni, ať do pěti minut otevře Firemní telefon ve svém "
            "přihlášeném profilu na firma.polarita.cz a potvrdí vlastní žádost. Nikdy nežádej heslo."}


def finish_self(call_id):
    sip = phone.SIP_ID.fullmatch(call_id)
    if not sip:
        return "denied"
    ext = sip.group(1)
    if _live_sip(call_id, ext):
        return "busy"
    person = phone.resolve(_profile(), ext)
    if not person or not phone.consume(call_id, person.key, "hangup"):
        return "expired"
    return place_internal(person)


RING_INTERNAL = 15
RING_MOBILE = 20
DIAL_BUDGET = 58.0


def _waiting_channel(call_id, channels, ext=None):
    """Jediný živý kanál tohoto volajícího. UUID ani číslo z hovoru samy nestačí."""
    result = []
    for row in channels.splitlines():
        fields = row.split("!")
        if (len(fields) >= 7 and re.fullmatch(r"PJSIP/[a-zA-Z0-9_.-]+-[a-f0-9]+", fields[0])
                and (not ext or fields[0].startswith(f"PJSIP/{ext}-"))
                and fields[4:6] == ["Up", "AudioSocket"]
                and fields[6].split(",")[0] == call_id):
            result.append(fields[0])
    return result[0] if len(result) == 1 else None


def _busy(extension, channels):
    """Obsazenou klapku nevyrušuj ani v případě, že telefon nabízí druhý hovor."""
    return any(len(fields) >= 5 and fields[0].startswith(f"PJSIP/{extension}-")
               and fields[4] in {"Up", "Ring", "Ringing", "Dialing", "Busy"}
               for fields in (line.split("!") for line in channels.splitlines()))


def _screen_channel(screen, channels, *, answered=True):
    # Kanál ;1 mluví s recepcí. ;2 vytáčí jedinou, předem ověřenou destinaci.
    pattern = r"Local/[im]" + re.escape(screen[-12:]) + r"@polarita-screen-dial-[a-f0-9]+;1"
    for row in channels.splitlines():
        fields = row.split("!")
        if not re.fullmatch(pattern, fields[0]):
            continue
        if not answered or (len(fields) >= 7 and fields[1] == "polarita-owner-screen"
                            and fields[4:6] == ["Up", "AudioSocket"]
                            and fields[6].split(",")[0] == screen):
            return fields[0]
    return None


def _retryable(outcome):
    """Jen potvrzený neúspěch PŘED zvednutím. Zvláště CHANUNAVAIL-21 je odmítnutí."""
    status, _, cause = outcome.partition("-")
    if status == "BUSY":
        return cause in {"0", "17"}
    if status == "NOANSWER":
        return cause in {"0", "18", "19", "20"}
    return status in {"CHANUNAVAIL", "CONGESTION"} and cause in {
        "0", "3", "17", "18", "19", "20", "27", "34", "38", "41", "42", "44"}


def _stop_screen(screen):
    rows = _pbx("core show channels concise")
    channel = _screen_channel(screen, rows, answered=False)
    if channel:
        _pbx("channel request hangup " + channel)


def _screen_result(screen, caller, key, deadline):
    """Druhé číslo dovolí výhradně výsledek aplikace Dial, nikdy jen uplynutí času."""
    seen = False
    while time.monotonic() < deadline:
        channels = _pbx("core show channels concise")
        if not _waiting_channel(caller, channels):
            _stop_screen(screen)
            return "cancelled"
        if _screen_channel(screen, channels):
            return "answered"
        active = _screen_channel(screen, channels, answered=False)
        if active:
            seen = True
        else:
            result = _pbx("database get polarita_screen " + key)
            found = re.search(r"(?m)^Value: ([A-Z]+-[0-9]+)$", result)
            if found:
                _pbx("database del polarita_screen " + key)
                return found[1]
            if seen:
                return "ended"
        time.sleep(0.25)
    _stop_screen(screen)
    return "timeout"


def _grant(screen_uuid, caller_uuid, destination):
    # Při změně záložního čísla nelze vydaný souhlas přenést na jiné číslo.
    proof = hashlib.sha256(destination.encode()).hexdigest()
    return f"{screen_uuid}:{caller_uuid}:{proof}"


def _dial_screen(person, screen, caller, destination, deadline):
    mobile = "@" in destination
    seconds = RING_MOBILE if mobile else RING_INTERNAL
    key = ("m" if mobile else "i") + screen[-12:]
    sip = phone.SIP_ID.fullmatch(caller)
    waiting = _waiting_channel(caller, _pbx("core show channels concise"), sip[1] if sip else None)
    if not waiting or time.monotonic() + seconds + 2 >= deadline:
        return "cancelled"
    caller_id = "217217314" if mobile else RECEPTION
    grant = _grant(screen, caller, destination)
    phone.issue(person, "screening", seconds=90, key=grant)
    result = None
    try:
        _submit_call(DEFAULT_ASTERISK_CT, (
            f"Channel: Local/{key}@polarita-screen-dial/n\n"
            f'CallerID: "Recepce Polarita" <{caller_id}>\n'
            f"MaxRetries: 0\nWaitTime: {seconds + 4}\n"
            "Context: polarita-owner-screen\nExtension: s\nPriority: 1\n"
            f"Setvar: SCREEN_UUID={screen}\nSetvar: WAITING_CHANNEL={waiting}\n"
            f"Setvar: SCREEN_TARGET={destination}\nSetvar: RING_SECONDS={seconds}\n"
            f"Setvar: DIAL_BY={int(time.time()) + 6}\n"
        ))
        result = _screen_result(screen, caller, key, min(time.monotonic() + seconds + 5, deadline))
        print(f"telefon screen leg={'mobile' if mobile else 'internal'} result={result}", flush=True)
        return result
    finally:
        if result != "answered":
            phone.consume(grant, person.key, "screening")


def originate_screen_call(*, screen_uuid, caller_uuid, extension):
    """Klapka a nejvýše jedna záloha, výhradně v rámci téhož živého hovoru."""
    deadline = time.monotonic() + DIAL_BUDGET
    if (not _SCREEN_ID.fullmatch(screen_uuid) or not re.fullmatch(
            r"0000[0-9]{4}-[0-9]{4}-4000-800[014]-[0-9]{12}", caller_uuid)
            or (extension != "STAT" and not phone.employee(extension))):
        raise ValueError("Neplatný požadavek na přepojení.")
    unavailable = {"status": "unavailable"}
    pf = _profile()
    sip = phone.SIP_ID.fullmatch(caller_uuid)
    if not _live_sip(caller_uuid, sip[1] if sip else None):
        return unavailable
    person = phone.recipient(pf, extension)
    if not person:
        return {"status": "ambiguous" if extension == "STAT" else "unavailable"}
    if sip and sip[1] == person.extension:
        return unavailable
    policy = phone.preferences(person)
    if policy.get("screen", True) is not True:
        return unavailable
    fallback = _fallback_channel(person, policy, caller_uuid)
    contact = _has_internal_contact(person.extension)
    channels = _pbx("core show channels concise")
    online = contact and not _busy(person.extension, channels)

    def is_live(screen):
        return _screen_channel(screen, channels, answered=False) is not None

    if not (online or fallback) or not phone.reserve_screen(person, caller_uuid, is_live=is_live):
        return unavailable
    if online:
        result = _dial_screen(person, screen_uuid, caller_uuid, "PJSIP/" + person.extension, deadline)
        if result == "answered":
            return {"status": "originated"}
        if not fallback or not _retryable(result) or not _live_sip(caller_uuid):
            return unavailable
        # Během zvonění se mohlo změnit přiřazení role nebo oprávnění k záloze.
        if phone.recipient(pf, extension) != person:
            return unavailable
    current = phone.preferences(person)
    if (not fallback or current.get("screen", True) is not True
            or _fallback_channel(person, current, caller_uuid) != fallback):
        return unavailable
    result = _dial_screen(person, screen_uuid, caller_uuid, fallback, deadline)
    return {"status": "originated"} if result == "answered" else unavailable


def authorize_bridge(data):
    screen = str(data.get("screen_uuid", ""))
    caller = str(data.get("caller_uuid", ""))
    room = str(data.get("room", ""))
    ext = str(data.get("extension", ""))
    if (not _SCREEN_ID.fullmatch(screen) or not UUID_RE.fullmatch(caller)
            or room != "owner-" + screen[-12:]):
        return False
    person = phone.recipient(_profile(), ext)
    if not person:
        return False
    policy = phone.preferences(person)
    channels = _pbx("core show channels concise")
    channel = _screen_channel(screen, channels)
    if not channel or not _waiting_channel(caller, channels) or policy.get("screen", True) is not True:
        return False
    destination = (_fallback_channel(person, policy, caller) if channel.startswith("Local/m")
                   else "PJSIP/" + person.extension)
    return bool(destination and phone.consume(_grant(screen, caller, destination), person.key, "screening"))


def set_bridge_room(*, caller_uuid, screen_uuid, room):
    """Přemostění potvrď teprve po ověření obou záznamů, při chybě proveď úklid."""
    if (not UUID_RE.fullmatch(caller_uuid) or not _SCREEN_ID.fullmatch(screen_uuid)
            or room != "owner-" + screen_uuid[-12:]):
        raise ValueError("Neplatná místnost pro spojení.")
    keys = (screen_uuid, caller_uuid)
    channels = _pbx("core show channels concise")
    peers = (_waiting_channel(caller_uuid, channels), _screen_channel(screen_uuid, channels))
    if not all(peers):
        raise RuntimeError("Hovor již není aktivní.")
    try:
        for key, peer in zip(keys, peers):
            entry = room + ":" + peer
            _pbx(f"database put polarita_bridge {key} {entry}")
            if "Value: " + entry not in _pbx(f"database get polarita_bridge {key}").splitlines():
                raise RuntimeError("Ústředna nepotvrdila spojení.")
        channels = _pbx("core show channels concise")
        if peers != (_waiting_channel(caller_uuid, channels), _screen_channel(screen_uuid, channels)):
            raise RuntimeError("Jeden z účastníků již zavěsil.")
    except Exception:
        for key in keys:
            try:
                _pbx(f"database del polarita_bridge {key}")
            except Exception:
                print("telefon bridge cleanup=failed", flush=True)
        raise
    return {"status": "bridge_requested"}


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


def _psql_query_json(target_db: str, select_sql: str, postgres_ct: str = DEFAULT_POSTGRES_CT) -> Any:
    """Spustí Read-Only SQL dotaz a bezpečně rozparsuje multi-line JSON i přes `BEGIN` / `COMMIT` z `psql`."""
    raw = _psql_exec_ro(target_db, select_sql, postgres_ct=postgres_ct)
    body = "\n".join(
        line for line in (raw or "").splitlines()
        if line.strip() not in ("", "BEGIN", "COMMIT")
    ).strip()
    return json.loads(body) if body else []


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

    calling_agent_id = str(payload.get("agent_id") or RECEPTION).strip()
    if calling_agent_id not in AGENT_NAMES:
        calling_agent_id = RECEPTION
    calling_persona = AGENT_NAMES[calling_agent_id]

    cls = classify_live_call({"caller_transcript": topic, "ai_transcript": ""})
    req_owner = str(payload.get("assigned_owner_id") or payload.get("target_agent_id") or "").strip()
    if req_owner in AGENT_NAMES:
        owner_id = req_owner
    elif cls["category"] != "obecny_dotaz":
        owner_id = cls["recommended_owner"]
    else:
        owner_id = calling_agent_id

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
    agent_id: str = RECEPTION,
) -> dict[str, Any]:
    """Odešle zprávu do Zulipu přes unix socket `brana.sock` (newline-delimited JSON protokol)."""
    if not Path(brana_sock).exists():
        return {"ok": False, "reason": "brana_sock_missing"}
    sender_id = agent_id if agent_id in AGENT_NAMES else RECEPTION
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


_OWNER_CACHE_LOCK = threading.Lock()
_OWNER_CACHE: dict[str, Any] = {"ts": 0.0, "target": None}


def _normalize_phone_digits(raw: str) -> str:
    digits = re.sub(r"\D+", "", str(raw or ""))
    return digits[-9:] if len(digits) >= 9 else digits


def _resolve_registered_owner_target(*, profile_mod: Any | None = None) -> dict[str, Any] | None:
    """Načte registrovanou linku a schválený záložní mobil jednatele (STAT) z Keycloaku a `prijemci.json`."""
    try:
        pf = profile_mod or _profile()
        person = phone.recipient(pf, "STAT")
        if not person:
            return None
        policy = phone.preferences(person)
        target = policy.get("fallback") if isinstance(policy, dict) else None
        if not isinstance(target, dict):
            return None
        digits = target.get("number")
        trunk = target.get("trunk")
        if (
            not isinstance(digits, str)
            or not re.fullmatch(r"(?:420)?[0-9]{9}", digits)
            or not isinstance(trunk, str)
            or not re.fullmatch(r"odorik-[0-9]+", trunk)
        ):
            return None
        return {
            "uid": person.uid,
            "extension": person.extension,
            "number": digits,
            "trunk": trunk,
            "channel": f"PJSIP/{digits}@{trunk}",
        }
    except Exception:
        return None


def resolve_owner_target_cached(*, force_refresh: bool = False) -> dict[str, Any] | None:
    now = time.monotonic()
    with _OWNER_CACHE_LOCK:
        if not force_refresh and (now - float(_OWNER_CACHE["ts"])) < 60.0:
            return _OWNER_CACHE["target"]
    target = _resolve_registered_owner_target()
    with _OWNER_CACHE_LOCK:
        _OWNER_CACHE["ts"] = now
        _OWNER_CACHE["target"] = target
    return target


def is_owner_phone(caller_phone: str, *, owner_target: dict[str, Any] | None = None) -> bool:
    """Ověří přísně fail-closed, zda CallerID odpovídá registrovanému jednateli."""
    raw = str(caller_phone or "").strip()
    if not raw:
        return False
    target = owner_target if owner_target is not None else resolve_owner_target_cached()
    if not isinstance(target, dict):
        return False
    ext = str(target.get("extension") or "").strip()
    if ext and raw == ext:
        return True
    caller_norm = _normalize_phone_digits(raw)
    owner_norm = _normalize_phone_digits(str(target.get("number") or ""))
    return len(caller_norm) == 9 and len(owner_norm) == 9 and hmac.compare_digest(caller_norm, owner_norm)


def _load_memory_token(path: str | Path | None = None) -> str:
    env_tok = os.environ.get("POLARITA_MEMORY_TOKEN", "").strip()
    if env_tok:
        return env_tok
    p = Path(path or DEFAULT_MEMORY_TOKEN_FILE)
    try:
        if p.is_file():
            return p.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    return ""


def _memory_post(
    path: str,
    payload: dict[str, Any],
    *,
    memory_url: str | None = None,
    memory_token: str | None = None,
    timeout: float = 6.0,
) -> dict[str, Any]:
    """Bezpečné interní volání izolované služby `memory` (10.239.32.30:8710)."""
    token = memory_token if memory_token is not None else _load_memory_token()
    if not token:
        return {"ok": False, "error": "memory_token_missing"}
    base = (memory_url or f"http://{DEFAULT_MEMORY_HOST}:{DEFAULT_MEMORY_PORT}").rstrip("/")
    req = urllib.request.Request(
        f"{base}{path}",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Memory-Token": token,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            return json.loads(raw) if raw else {"ok": True}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:300]
        return {"ok": False, "status": exc.code, "error": body or str(exc)}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _office_from_stream(stream_or_agent: str) -> str:
    val = str(stream_or_agent or "").strip()
    if val in AGENT_STREAMS:
        val = AGENT_STREAMS[val]
    if val in _DEPARTMENT_STREAMS:
        return val
    m = re.match(r"^(1[1-8])-", val)
    return m.group(1) if m else "11"


def _send_telegram_voice_brief(
    sluzba: str,
    detail: str,
    *,
    sock_path: str = DEFAULT_TELEGRAM_SOCK,
) -> dict[str, Any]:
    """Odešle stručnou zprávu do Telegramu jednatele přes `.telegram-alert.sock` (`VOICE_BRIEF`)."""
    p = Path(sock_path)
    if not p.exists():
        return {"ok": False, "reason": "telegram_sock_missing"}
    msg = {
        "uzel": "polarita-hq",
        "sluzba": str(sluzba or "Hlasový briefing")[:80],
        "stav": "INFO",
        "druh": "VOICE_BRIEF",
        "detail": str(detail or "").strip()[:900],
    }
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(6.0)
            s.connect(str(p))
            s.sendall((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
            raw = s.recv(8192).decode("utf-8", errors="replace").strip()
        return json.loads(raw) if raw else {"ok": True}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _sync_voice_episode(
    *,
    source_type: str = "voice_call",
    source_ref: str,
    actor_id: str,
    is_owner: bool,
    office_scope: str,
    title: str,
    summary: str,
    linked_issue_id: str | None = None,
    payload_json: dict[str, Any] | None = None,
    memory_url: str | None = None,
    memory_token: str | None = None,
) -> dict[str, Any]:
    trust_tier = "TRUST_OWNER_VOICE" if is_owner else "TRUST_UNTRUSTED"
    return _memory_post(
        "/episodes/upsert",
        {
            "source_type": source_type,
            "source_ref": str(source_ref or uuid.uuid4().hex)[:160],
            "actor_id": str(actor_id or RECEPTION)[:64],
            "caller_trust_tier": trust_tier,
            "office_scope": _office_from_stream(office_scope),
            "title": str(title or "Hlasová událost")[:280],
            "summary": str(summary or "")[:4000],
            "linked_issue_id": linked_issue_id,
            "payload_json": payload_json or {},
        },
        memory_url=memory_url,
        memory_token=memory_token,
    )


def _upsert_paperclip_comment(
    issue_identifier: str,
    body: str,
    *,
    postgres_ct: str = DEFAULT_POSTGRES_CT,
) -> bool:
    """Doplní chronologický komentář ke stávajícímu Paperclip tiketu podle identifier (`POL-...`)."""
    ident = str(issue_identifier or "").strip().upper()
    text = str(body or "").strip()
    if not re.fullmatch(r"POL-\d{1,8}", ident) or not text:
        return False
    sql = f"""
WITH target_issue AS (
    SELECT id, company_id FROM issues
    WHERE company_id = {_sql_lit(DEFAULT_COMPANY_ID)}
      AND identifier = {_sql_lit(ident)}
    LIMIT 1
)
INSERT INTO issue_comments (company_id, issue_id, body, created_at, updated_at)
SELECT company_id, id, {_sql_lit(text[:6000])}, NOW(), NOW()
FROM target_issue
RETURNING id;
"""
    try:
        out = _psql_exec("db_paperclip", sql, postgres_ct=postgres_ct)
        return bool(out.strip())
    except Exception:
        return False


def _lookup_existing_call_owner(
    call_id: str,
    transfer_hop: int,
    *,
    postgres_ct: str = DEFAULT_POSTGRES_CT,
) -> dict[str, str] | None:
    if not call_id:
        return None
    sql = f"""
SELECT COALESCE(json_agg(t), '[]'::json)::text
FROM (
    SELECT assigned_owner_id, assigned_owner_name, target_stream, COALESCE(paperclip_issue_id, '') AS paperclip_issue_id
    FROM polarita_vlna34.voice_call_tasks
    WHERE call_id = {_sql_lit(call_id)}
      AND transfer_hop = {_sql_lit(int(transfer_hop))}
    LIMIT 1
) t;
"""
    try:
        rows = _psql_query_json("db_erp_lhutnik", sql, postgres_ct=postgres_ct)
        if isinstance(rows, list) and rows:
            row = rows[0]
            return {
                "assigned_owner_id": str(row.get("assigned_owner_id") or ""),
                "assigned_owner_name": str(row.get("assigned_owner_name") or ""),
                "target_stream": str(row.get("target_stream") or ""),
                "paperclip_issue_id": str(row.get("paperclip_issue_id") or ""),
            }
    except Exception:
        pass
    return None


def _query_recent_paperclip_activity(*, postgres_ct: str = DEFAULT_POSTGRES_CT, limit: int = 8) -> list[dict[str, Any]]:
    sql = f"""
SELECT COALESCE(json_agg(t), '[]'::json)::text
FROM (
    SELECT
        i.identifier,
        i.title,
        i.status,
        i.priority,
        COALESCE(a.name, '') AS assignee_name,
        to_char(i.updated_at AT TIME ZONE 'Europe/Prague', 'YYYY-MM-DD HH24:MI') AS updated_prague,
        COALESCE((
            SELECT LEFT(c.body, 320)
            FROM issue_comments c
            WHERE c.issue_id = i.id
            ORDER BY c.created_at DESC
            LIMIT 1
        ), '') AS last_comment
    FROM issues i
    LEFT JOIN agents a ON a.id = i.assignee_agent_id
    WHERE i.company_id = {_sql_lit(DEFAULT_COMPANY_ID)}
      AND i.updated_at >= NOW() - INTERVAL '48 hours'
    ORDER BY i.updated_at DESC
    LIMIT {max(1, min(int(limit), 20))}
) t;
"""
    try:
        rows = _psql_query_json("db_paperclip", sql, postgres_ct=postgres_ct)
        return rows if isinstance(rows, list) else []
    except Exception:
        return []


def _query_recent_callbacks(*, postgres_ct: str = DEFAULT_POSTGRES_CT, limit: int = 6) -> list[dict[str, Any]]:
    sql = f"""
SELECT COALESCE(json_agg(t), '[]'::json)::text
FROM (
    SELECT
        callback_hex12,
        paperclip_issue_id,
        target_agent_id,
        target_agent_name,
        topic,
        priority,
        status,
        attempts,
        LEFT(result_summary, 280) AS result_summary,
        to_char(updated_at AT TIME ZONE 'Europe/Prague', 'YYYY-MM-DD HH24:MI') AS updated_prague
    FROM polarita_vlna34.voice_callbacks
    WHERE created_at >= NOW() - INTERVAL '72 hours'
    ORDER BY updated_at DESC
    LIMIT {max(1, min(int(limit), 15))}
) t;
"""
    try:
        rows = _psql_query_json("db_erp_lhutnik", sql, postgres_ct=postgres_ct)
        return rows if isinstance(rows, list) else []
    except Exception:
        return []


def get_caller_context(
    payload: dict[str, Any],
    *,
    owner_target: dict[str, Any] | None = None,
    postgres_ct: str = DEFAULT_POSTGRES_CT,
    memory_url: str | None = None,
    memory_token: str | None = None,
    enable_external: bool = True,
) -> dict[str, Any]:
    """Ověří důvěryhodnost čísla volajícího pro zapnutí executive nástrojů a stručného kontextu."""
    caller_phone = str(payload.get("caller_phone") or "").strip()
    agent_id = str(payload.get("agent_id") or RECEPTION).strip()
    owner_ok = is_owner_phone(caller_phone, owner_target=owner_target)
    exec_enabled = bool(owner_ok and agent_id in EXECUTIVE_TOOL_AGENTS)
    recent_summary = ""
    if exec_enabled and enable_external:
        parts: list[str] = []
        ep_res = _memory_post(
            "/episodes/query",
            {"actor_id": agent_id, "actor_office": "11", "hours": 48, "limit": 3},
            memory_url=memory_url,
            memory_token=memory_token,
        )
        episodes = (ep_res.get("items") or ep_res.get("episodes")) if isinstance(ep_res, dict) else None
        if isinstance(episodes, list) and episodes:
            parts.append(
                "Nedávné epizody: "
                + "; ".join(f"{e.get('title', '')[:70]}" for e in episodes[:3] if isinstance(e, dict))
            )
        issues = _query_recent_paperclip_activity(postgres_ct=postgres_ct, limit=3)
        if issues:
            parts.append(
                "Aktivní úkoly: "
                + "; ".join(f"{i.get('identifier')} ({i.get('status')}): {str(i.get('title') or '')[:60]}" for i in issues[:3])
            )
        recent_summary = " | ".join(parts)[:700]
    return {
        "ok": True,
        "is_owner": owner_ok,
        "executive_tools_enabled": exec_enabled,
        "recent_summary": recent_summary,
    }


def get_executive_activity(
    payload: dict[str, Any],
    *,
    owner_target: dict[str, Any] | None = None,
    postgres_ct: str = DEFAULT_POSTGRES_CT,
    memory_url: str | None = None,
    memory_token: str | None = None,
    enable_external: bool = True,
) -> dict[str, Any]:
    """Načte živý přehled firmy z `memory`, Paperclipu a fronty zpětných volání (jen pro ověřeného jednatele)."""
    caller_phone = str(payload.get("caller_phone") or "").strip()
    agent_id = str(payload.get("agent_id") or "").strip()
    if agent_id not in EXECUTIVE_TOOL_AGENTS or not is_owner_phone(caller_phone, owner_target=owner_target):
        raise PermissionError("Přístup k provoznímu přehledu má pouze ověřený jednatel na lince 3101 nebo 3602.")

    hours = max(1, min(int(payload.get("hours") or 48), 168))
    limit = max(1, min(int(payload.get("limit") or 6), 15))
    query = str(payload.get("query") or "").strip()[:120]

    episodes: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    callbacks: list[dict[str, Any]] = []
    if enable_external:
        ep_res = _memory_post(
            "/episodes/query",
            {
                "actor_id": agent_id,
                "actor_office": "11",
                "query": query,
                "hours": hours,
                "limit": limit,
            },
            memory_url=memory_url,
            memory_token=memory_token,
        )
        ep_items = (ep_res.get("items") or ep_res.get("episodes")) if isinstance(ep_res, dict) else None
        if isinstance(ep_items, list):
            episodes = ep_items
        issues = _query_recent_paperclip_activity(postgres_ct=postgres_ct, limit=limit)
        callbacks = _query_recent_callbacks(postgres_ct=postgres_ct, limit=min(limit, 6))

    summary_lines: list[str] = []
    if issues:
        summary_lines.append(
            "Paperclip úkoly: "
            + "; ".join(
                f"{it.get('identifier')} [{it.get('status')}] {str(it.get('title') or '')[:70]}"
                + (f" ({it.get('assignee_name')})" if it.get("assignee_name") else "")
                for it in issues[:4]
            )
        )
    if callbacks:
        summary_lines.append(
            "Zpětná volání: "
            + "; ".join(
                f"{cb.get('paperclip_issue_id') or cb.get('callback_hex12')} [{cb.get('status')}] "
                f"{cb.get('target_agent_name')}: {str(cb.get('topic') or '')[:60]}"
                for cb in callbacks[:3]
            )
        )
    if episodes:
        summary_lines.append(
            "Paměť firmy: "
            + "; ".join(
                f"[{ep.get('source_type')}] {str(ep.get('title') or '')[:75]}"
                for ep in episodes[:4]
                if isinstance(ep, dict)
            )
        )

    return {
        "ok": True,
        "hours": hours,
        "episodes": episodes,
        "issues": issues,
        "callbacks": callbacks,
        "summary_cs": " ".join(summary_lines)[:1500] or "Za zvolené období nebyly nalezeny žádné nové záznamy.",
    }


def create_or_update_voice_case(
    payload: dict[str, Any],
    *,
    owner_target: dict[str, Any] | None = None,
    postgres_ct: str = DEFAULT_POSTGRES_CT,
    brana_sock: str = DEFAULT_BRANA_SOCK,
    memory_url: str | None = None,
    memory_token: str | None = None,
    telegram_sock: str = DEFAULT_TELEGRAM_SOCK,
    enable_external: bool = True,
) -> dict[str, Any]:
    """Jediný zdroj pravdy pro vytvoření/aktualizaci hlasového případu, Paperclip tiketu a případného callbacku."""
    title = str(payload.get("title") or "").strip()[:180]
    summary = str(payload.get("summary") or "").strip()[:2400]
    if not title or not summary:
        raise ValueError("Chybí název (title) nebo zadání (summary) požadavku.")

    call_id = str(payload.get("call_id") or "").strip() or f"vc-{uuid.uuid4().hex[:16]}"
    transfer_hop = int(payload.get("transfer_hop") or 0)
    caller_phone = str(payload.get("caller_phone") or "").strip()[:40]
    caller_name = str(payload.get("caller_name") or "").strip()[:120]
    agent_id = str(payload.get("agent_id") or RECEPTION).strip()
    if agent_id not in AGENT_NAMES:
        agent_id = RECEPTION

    explicit_target = str(payload.get("target_agent_id") or "").strip()
    cls = classify_live_call({"caller_transcript": f"{title} {summary}", "ai_transcript": "", "agent_id": agent_id})
    if explicit_target in AGENT_NAMES:
        owner_id = explicit_target
        owner_name = AGENT_NAMES[explicit_target]
        target_stream = AGENT_STREAMS.get(explicit_target, "16-finance-a-kancelar")
    else:
        owner_id = cls["recommended_owner"]
        owner_name = cls["owner_name"]
        target_stream = cls["target_stream"]

    req_prio = str(payload.get("priority") or "").strip().upper()
    priority = req_prio if req_prio in ("P1", "P2", "P3") else cls["priority"]
    legal_hold = bool(cls["legal_hold"])
    owner_verified = is_owner_phone(caller_phone, owner_target=owner_target)
    trust_tier = "TRUST_OWNER_VOICE" if owner_verified else "TRUST_UNTRUSTED"
    request_callback = bool(payload.get("request_callback"))
    preferred_time = str(payload.get("preferred_time") or "").strip()[:160] or "po vyřízení"

    existing = _lookup_existing_call_owner(call_id, transfer_hop, postgres_ct=postgres_ct) if enable_external else None
    requested_issue = str(payload.get("paperclip_issue_id") or "").strip().upper()
    paperclip_id = requested_issue or ((existing or {}).get("paperclip_issue_id") or "") or None
    who = f"{caller_name} ({caller_phone})" if caller_name and caller_phone else (caller_name or caller_phone or "volající")

    callback_hex12: str | None = None
    telegram_res: dict[str, Any] = {"ok": False, "skipped": True}
    memory_res: dict[str, Any] = {"ok": False, "skipped": True}
    zulip_res: dict[str, Any] = {"ok": False, "skipped": True}

    if enable_external:
        issue_desc = (
            f"Zadavatel: {who}\n"
            f"Přijal hlasový hovor: {AGENT_NAMES.get(agent_id, agent_id)} ({agent_id})\n"
            f"Řešitel úkolu: {owner_name} ({owner_id})\n"
            f"Zpětné zavolání po vyřízení: {'ANO (' + preferred_time + ')' if request_callback else 'NE'}\n\n"
            f"### Zadání\n{summary}"
        )
        if paperclip_id:
            _upsert_paperclip_comment(paperclip_id, f"**Doplnění z hovoru:**\n{summary}", postgres_ct=postgres_ct)
        else:
            paperclip_id = create_paperclip_issue_for_call(
                title=f"Hovor [{priority}] · {title}",
                description=issue_desc,
                owner_agent_id=owner_id,
                priority=priority,
                postgres_ct=postgres_ct,
            )

        dialogue_list = [
            {
                "t_s": 0.0,
                "ts": "00:00",
                "role": "system",
                "speaker": "Úkol z hovoru",
                "text": f"Založeno pro {owner_name} ({owner_id}): {title}",
                "interrupted": False,
            }
        ]
        sql_task = f"""
INSERT INTO polarita_vlna34.voice_call_tasks (
    call_id, transfer_hop, caller_phone, caller_name, agent_id, persona_name,
    transferred_to, category, priority, assigned_owner_id, assigned_owner_name,
    target_stream, legal_hold, duration_s, caller_transcript, ai_transcript,
    dialogue_json, paperclip_issue_id, status
) VALUES (
    {_sql_lit(call_id)}, {_sql_lit(transfer_hop)}, {_sql_lit(caller_phone)}, {_sql_lit(caller_name)},
    {_sql_lit(agent_id)}, {_sql_lit(AGENT_NAMES.get(agent_id, agent_id))}, NULL,
    {_sql_lit(cls['category'])}, {_sql_lit(priority)}, {_sql_lit(owner_id)},
    {_sql_lit(owner_name)}, {_sql_lit(target_stream)}, {_sql_lit(legal_hold)},
    0.0, {_sql_lit(summary)}, {_sql_lit(title)},
    {_sql_lit(json.dumps(dialogue_list, ensure_ascii=False))}::jsonb,
    {_sql_lit(paperclip_id)}, 'open'
)
ON CONFLICT (call_id, transfer_hop) DO UPDATE SET
    assigned_owner_id = EXCLUDED.assigned_owner_id,
    assigned_owner_name = EXCLUDED.assigned_owner_name,
    target_stream = EXCLUDED.target_stream,
    priority = EXCLUDED.priority,
    paperclip_issue_id = COALESCE(polarita_vlna34.voice_call_tasks.paperclip_issue_id, EXCLUDED.paperclip_issue_id);
"""
        _psql_exec("db_erp_lhutnik", sql_task, postgres_ct=postgres_ct)

        zulip_res = notify_zulip_via_brana(
            stream=target_stream,
            topic=f"ukol-{(paperclip_id or call_id)[-10:]}",
            content=(
                f"**Hlasové zadání `{priority}` → `{owner_id}` {owner_name}**"
                + (f" (`{paperclip_id}`)" if paperclip_id else "")
                + f"\n- **Zadavatel:** {sanitize_spoken_camel(who)}\n- **Zadání:** {sanitize_spoken_camel(title)}"
            ),
            brana_sock=brana_sock,
            agent_id=owner_id,
        )
        memory_res = _sync_voice_episode(
            source_type="voice_call",
            source_ref=f"{call_id}:{transfer_hop}",
            actor_id=owner_id,
            is_owner=owner_verified,
            office_scope=target_stream,
            title=title,
            summary=summary,
            linked_issue_id=paperclip_id,
            payload_json={"assigned_owner_id": owner_id, "request_callback": request_callback},
            memory_url=memory_url,
            memory_token=memory_token,
        )

        if request_callback:
            callback_hex12 = uuid.uuid4().hex[:12]
            sql_cb = f"""
INSERT INTO polarita_vlna34.voice_callbacks (
    callback_hex12, call_id, paperclip_issue_id, target_agent_id, target_agent_name,
    caller_trust_tier, preferred_time, topic, priority, status, next_attempt_at
) VALUES (
    {_sql_lit(callback_hex12)}, {_sql_lit(call_id)}, {_sql_lit(paperclip_id or '')},
    {_sql_lit(owner_id)}, {_sql_lit(owner_name)}, {_sql_lit(trust_tier)},
    {_sql_lit(preferred_time)}, {_sql_lit(title)}, {_sql_lit(priority)}, 'PENDING_WORK', NOW()
);
"""
            _psql_exec("db_erp_lhutnik", sql_cb, postgres_ct=postgres_ct)
            telegram_res = _send_telegram_voice_brief(
                "Hlasový úkol se zpětným voláním",
                (
                    f"Úkol {paperclip_id or call_id} předán: {owner_name} ({owner_id}).\n"
                    f"Téma: {title}\n"
                    + (
                        f"Jakmile jej {owner_name} dokončí, zavolá vám zpět ({preferred_time})."
                        if owner_verified
                        else "Pozn.: Volající není ověřený jednatel — automatické odchozí volání se neaktivuje."
                    )
                ),
                sock_path=telegram_sock,
            )

    return {
        "ok": True,
        "call_id": call_id,
        "assigned_owner_id": owner_id,
        "assigned_owner_name": owner_name,
        "target_stream": target_stream,
        "priority": priority,
        "paperclip_issue_id": paperclip_id,
        "callback_hex12": callback_hex12,
        "caller_trust_tier": trust_tier,
        "memory": memory_res,
        "zulip": zulip_res,
        "telegram": telegram_res,
    }


def create_paperclip_issue_for_call(
    *,
    title: str,
    description: str,
    owner_agent_id: str,
    priority: str,
    postgres_ct: str = DEFAULT_POSTGRES_CT,
    paperclip_ct: str = DEFAULT_PAPERCLIP_CT,
    paperclip_host: str = DEFAULT_PAPERCLIP_HOST,
    use_http_api: bool = True,
) -> str | None:
    """Založí tiket v Paperclipu přes živé HTTP API (okamžitý wakeup agenta), příp. SQL + agent_wakeup_requests fallback."""
    pc_prio = {"P1": "urgent", "P2": "high", "P3": "medium"}.get(priority, "medium")

    if use_http_api:
        meta_sql = f"""
SELECT COALESCE(json_agg(t), '[]'::json)::text
FROM (
    SELECT
        (
            SELECT id::text FROM agents
            WHERE company_id = {_sql_lit(DEFAULT_COMPANY_ID)}
              AND (
                  metadata->>'polaritaId' = {_sql_lit(owner_agent_id)}
                  OR name ILIKE {_sql_lit(owner_agent_id + '%')}
                  OR metadata::text ILIKE {_sql_lit('%' + owner_agent_id + '%')}
              )
            LIMIT 1
        ) AS agent_uuid,
        (
            SELECT token FROM session
            WHERE user_id = '5P0M7QzuIu3w5g4Qser9Ns3ANT9A6QXZ'
              AND expires_at > NOW()
            ORDER BY expires_at DESC
            LIMIT 1
        ) AS session_token
) t;
"""
        try:
            meta_rows = _psql_query_json("db_paperclip", meta_sql, postgres_ct=postgres_ct)
            meta = meta_rows[0] if isinstance(meta_rows, list) and meta_rows else {}
            agent_uuid = str(meta.get("agent_uuid") or "").strip()
            session_tok = str(meta.get("session_token") or "").strip()
            if agent_uuid and session_tok:
                helper = (
                    "import base64, hashlib, hmac, http.client, json, sys, urllib.parse\n"
                    "req = json.loads(sys.stdin.read())\n"
                    "secret = open('/run/secrets/paperclip-auth', 'r', encoding='utf-8').read().strip()\n"
                    "tok = req['token']\n"
                    "sig = base64.b64encode(hmac.new(secret.encode(), tok.encode(), hashlib.sha256).digest()).decode()\n"
                    "val = tok + '.' + urllib.parse.quote(sig, safe='')\n"
                    "cookie = f'paperclip-default.session_token={val}; __Secure-paperclip-default.session_token={val}'\n"
                    "conn = http.client.HTTPConnection('127.0.0.1', 3100, timeout=25)\n"
                    "host = req['host']\n"
                    "scheme = 'http' if host.startswith(('127.0.0.1', 'localhost')) else 'https'\n"
                    "hdrs = {'Host': host, 'Origin': scheme + '://' + host, 'X-Forwarded-Proto': scheme, "
                    "'Accept': 'application/json', 'Content-Type': 'application/json', 'Cookie': cookie}\n"
                    "conn.request('POST', req['path'], json.dumps(req['body']).encode('utf-8'), hdrs)\n"
                    "resp = conn.getresponse()\n"
                    "raw = resp.read().decode('utf-8', errors='replace')\n"
                    "if resp.status >= 400:\n"
                    "    raise SystemExit(f'HTTP {resp.status}')\n"
                    "print(raw)\n"
                )
                req_payload = {
                    "token": session_tok,
                    "host": paperclip_host,
                    "path": f"/api/companies/{DEFAULT_COMPANY_ID}/issues",
                    "body": {
                        "title": title[:200],
                        "description": description[:6000],
                        "status": "todo",
                        "priority": pc_prio,
                        "assigneeAgentId": agent_uuid,
                    },
                }
                proc = subprocess.run(
                    ["incus", "exec", "-T", paperclip_ct, "--", "python3", "-c", helper],
                    input=json.dumps(req_payload, ensure_ascii=False).encode("utf-8"),
                    capture_output=True,
                    timeout=30,
                    check=False,
                )
                if proc.returncode == 0 and proc.stdout:
                    created = json.loads(proc.stdout.decode("utf-8", errors="replace"))
                    ident = str(created.get("identifier") or "").strip()
                    if ident:
                        return ident
                err_hint = proc.stderr.decode("utf-8", errors="replace").strip()[:200]
                print(
                    f"Paperclip HTTP API rc={proc.returncode} ({owner_agent_id}): {err_hint}",
                    file=sys.stderr,
                    flush=True,
                )
        except Exception as exc:
            print(f"Paperclip HTTP API fallback na SQL ({owner_agent_id}): {type(exc).__name__}", file=sys.stderr, flush=True)

    sql = f"""
WITH agent_row AS (
    SELECT id FROM agents
    WHERE company_id = {_sql_lit(DEFAULT_COMPANY_ID)}
      AND (
          metadata->>'polaritaId' = {_sql_lit(owner_agent_id)}
          OR name ILIKE {_sql_lit(owner_agent_id + '%')}
          OR metadata::text ILIKE {_sql_lit('%' + owner_agent_id + '%')}
      )
    LIMIT 1
),
next_num AS (
    UPDATE companies
    SET issue_counter = GREATEST(
        issue_counter,
        COALESCE((SELECT MAX(issue_number) FROM issues WHERE company_id = {_sql_lit(DEFAULT_COMPANY_ID)}), 0)
    ) + 1
    WHERE id = {_sql_lit(DEFAULT_COMPANY_ID)}
    RETURNING issue_counter AS num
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
    RETURNING id, identifier, assignee_agent_id
),
wake AS (
    INSERT INTO agent_wakeup_requests (
        company_id, agent_id, source, trigger_detail, reason,
        payload, status, requested_by_actor_type, requested_by_actor_id
    )
    SELECT
        {_sql_lit(DEFAULT_COMPANY_ID)},
        inserted.assignee_agent_id,
        'assignment',
        'system',
        'issue_assigned',
        jsonb_build_object('issueId', inserted.id::text),
        'queued',
        'system',
        'polarita-voice-hub'
    FROM inserted
    WHERE inserted.assignee_agent_id IS NOT NULL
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
    memory_url: str | None = None,
    memory_token: str | None = None,
    owner_target: dict[str, Any] | None = None,
    enable_external: bool = True,
) -> dict[str, Any]:
    """Zpracuje dokončený hovor: zachová explicitní vlastnictví z hovoru, zapíše DB, Zulip, Paperclip a `memory`."""
    cls = classify_live_call(record)
    call_id = str(record.get("call_id") or "")
    hop = int(record.get("transfer_hop") or 0)
    caller_phone = str(record.get("caller_phone") or "")
    caller_name = str(record.get("caller_name") or "")
    agent_id = str(record.get("agent_id") or RECEPTION)
    persona_name = str(record.get("persona_name") or AGENT_NAMES.get(agent_id, agent_id))
    transferred_to = str(record.get("transferred_to") or "")
    duration_s = float(record.get("duration_s") or 0.0)
    caller_tr = str(record.get("caller_transcript") or "").strip()
    ai_tr = str(record.get("ai_transcript") or "").strip()
    dialogue_list = record.get("dialogue") if isinstance(record.get("dialogue"), list) else []
    dialogue_md = format_dialogue_for_markdown(record)

    active_case = record.get("active_voice_case") if isinstance(record.get("active_voice_case"), dict) else {}
    existing_case = (
        _lookup_existing_call_owner(call_id, hop, postgres_ct=postgres_ct)
        if enable_external and not active_case
        else None
    )
    resolved_owner_id = str(
        active_case.get("assigned_owner_id")
        or (existing_case or {}).get("assigned_owner_id")
        or ""
    ).strip()
    if resolved_owner_id in AGENT_NAMES:
        cls["recommended_owner"] = resolved_owner_id
        cls["owner_name"] = AGENT_NAMES[resolved_owner_id]
        cls["target_stream"] = str(
            active_case.get("target_stream")
            or (existing_case or {}).get("target_stream")
            or AGENT_STREAMS.get(resolved_owner_id, cls["target_stream"])
        )

    existing_issue_id = str(
        active_case.get("paperclip_issue_id")
        or (existing_case or {}).get("paperclip_issue_id")
        or ""
    ).strip() or None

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

    paperclip_id: str | None = existing_issue_id
    zulip_res: dict[str, Any] = {"ok": False, "skipped": True}
    memory_res: dict[str, Any] = {"ok": False, "skipped": True}
    owner_verified = is_owner_phone(caller_phone, owner_target=owner_target)

    if enable_external and duration_s >= 5.0 and (caller_tr or ai_tr):
        # Pokud jde o přepojovací mezi-krok, úkol zakládáme až po reálné konverzaci nebo finálním kroku
        if not transferred_to or len(caller_tr) >= 15:
            if existing_issue_id:
                _upsert_paperclip_comment(
                    existing_issue_id,
                    f"### Celý průběh hlasového hovoru ({duration_s:.1f} s)\n{dialogue_md}",
                    postgres_ct=postgres_ct,
                )
            else:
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
    assigned_owner_id = COALESCE(NULLIF(polarita_vlna34.voice_call_tasks.assigned_owner_id, ''), EXCLUDED.assigned_owner_id),
    assigned_owner_name = COALESCE(NULLIF(polarita_vlna34.voice_call_tasks.assigned_owner_name, ''), EXCLUDED.assigned_owner_name),
    paperclip_issue_id = COALESCE(polarita_vlna34.voice_call_tasks.paperclip_issue_id, EXCLUDED.paperclip_issue_id),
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

        if duration_s >= 5.0 and (caller_tr or ai_tr):
            memory_res = _sync_voice_episode(
                source_type="voice_call",
                source_ref=f"{call_id}:{hop}",
                actor_id=cls["recommended_owner"],
                is_owner=owner_verified,
                office_scope=cls["target_stream"],
                title=title,
                summary=summary[:3500],
                linked_issue_id=paperclip_id,
                payload_json={
                    "agent_id": agent_id,
                    "transferred_to": transferred_to or None,
                    "duration_s": duration_s,
                    "priority": cls["priority"],
                    "category": cls["category"],
                },
                memory_url=memory_url,
                memory_token=memory_token,
            )

    return {
        "ok": True,
        "call_id": call_id,
        "classification": cls,
        "paperclip_issue_id": paperclip_id,
        "zulip": zulip_res,
        "memory": memory_res,
        "saved_in_pg": saved_in_pg,
    }


def is_quiet_hours(
    now: datetime | None = None,
    *,
    start_hour: int = DEFAULT_QUIET_START_HOUR,
    end_hour: int = DEFAULT_QUIET_END_HOUR,
) -> bool:
    """Určí, zda platí noční klid v časové zóně Europe/Prague (standardně 21:00–08:00)."""
    dt = now.astimezone(PRAGUE_TZ) if now is not None else datetime.now(PRAGUE_TZ)
    h = dt.hour
    if start_hour > end_hour:
        return h >= start_hour or h < end_hour
    return start_hour <= h < end_hour


def _next_morning_prague_iso(now: datetime | None = None, *, end_hour: int = DEFAULT_QUIET_END_HOUR) -> str:
    dt = now.astimezone(PRAGUE_TZ) if now is not None else datetime.now(PRAGUE_TZ)
    target = dt.replace(hour=end_hour, minute=0, second=0, microsecond=0)
    if target <= dt:
        from datetime import timedelta
        target = target + timedelta(days=1)
    return target.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def originate_agent_callback_call(
    *,
    callback_hex12: str,
    agent_id: str,
    agent_name: str = "",
    owner_target: dict[str, Any] | None = None,
    asterisk_ct: str = DEFAULT_ASTERISK_CT,
) -> dict[str, Any]:
    """Vytvoří odchozí .call soubor v Asterisku výhradně na registrovaný cíl jednatele (Decoupled Initiation)."""
    hex12 = str(callback_hex12 or "").strip().lower()
    if not CALLBACK_HEX12_RE.fullmatch(hex12):
        raise ValueError("Neplatný identifikátor zpětného volání.")
    aid = str(agent_id or "").strip()
    if aid not in AGENT_NAMES:
        raise ValueError("Neplatná klapka ai agenta.")
    target = owner_target if owner_target is not None else _resolve_registered_owner_target()
    if not isinstance(target, dict) or not target.get("channel"):
        raise RuntimeError("Není dostupný žádný ověřený cíl jednatele (STAT fallback).")

    persona_name = agent_name or AGENT_NAMES[aid]
    cb_uuid = f"0000{aid}-0000-4000-8005-{hex12}"
    channel = str(target["channel"])
    call_body = (
        f"Channel: {channel}\n"
        f'CallerID: "Polarita {persona_name}" <217217314>\n'
        "MaxRetries: 0\n"
        "WaitTime: 30\n"
        "Context: polarita-agent-callback\n"
        "Extension: s\n"
        "Priority: 1\n"
        f"Setvar: CALLBACK_UUID={cb_uuid}\n"
        f"Setvar: AGENT_ID={aid}\n"
    )
    _submit_call(asterisk_ct, call_body)
    return {
        "ok": True,
        "status": "dialing",
        "callback_hex12": hex12,
        "callback_uuid": cb_uuid,
        "agent_id": aid,
    }


def fetch_callback_context(
    callback_hex12: str,
    *,
    postgres_ct: str = DEFAULT_POSTGRES_CT,
) -> dict[str, Any] | None:
    """Načte detail zpětného volání pro `voice-agent` (`GET /callback-context/<hex12>`)."""
    hex12 = str(callback_hex12 or "").strip().lower()
    if not CALLBACK_HEX12_RE.fullmatch(hex12):
        raise ValueError("Neplatné callback_hex12.")
    sql = f"""
SELECT COALESCE(json_agg(t), '[]'::json)::text
FROM (
    SELECT
        callback_hex12,
        call_id,
        paperclip_issue_id,
        target_agent_id,
        target_agent_name,
        caller_trust_tier,
        preferred_time,
        topic,
        priority,
        status,
        result_summary,
        attempts,
        max_attempts
    FROM polarita_vlna34.voice_callbacks
    WHERE callback_hex12 = {_sql_lit(hex12)}
    LIMIT 1
) t;
"""
    rows = _psql_query_json("db_erp_lhutnik", sql, postgres_ct=postgres_ct)
    if isinstance(rows, list) and rows:
        return {"ok": True, **rows[0]}
    return None


def complete_callback_call(
    payload: dict[str, Any],
    *,
    postgres_ct: str = DEFAULT_POSTGRES_CT,
    memory_url: str | None = None,
    memory_token: str | None = None,
    telegram_sock: str = DEFAULT_TELEGRAM_SOCK,
    enable_external: bool = True,
) -> dict[str, Any]:
    """Zpracuje výsledek odchozího callback hovoru (`DELIVERED` vs `RETRY_WAIT` / `FALLBACK_TELEGRAM`)."""
    hex12 = str(payload.get("callback_hex12") or "").strip().lower()
    if not CALLBACK_HEX12_RE.fullmatch(hex12):
        raise ValueError("Neplatné callback_hex12.")
    delivered = bool(payload.get("delivered"))
    duration_s = float(payload.get("duration_s") or 0.0)
    dialogue_text = str(payload.get("dialogue_text") or "").strip()[:2400]
    err_reason = str(payload.get("error") or "").strip()[:300]

    cb = fetch_callback_context(hex12, postgres_ct=postgres_ct) if enable_external else None
    if enable_external and cb is None:
        raise ValueError(f"Callback {hex12} nebyl nalezen.")

    attempts = int((cb or {}).get("attempts") or 0)
    max_attempts = int((cb or {}).get("max_attempts") or 2)
    issue_id = str((cb or {}).get("paperclip_issue_id") or "")
    agent_id = str((cb or {}).get("target_agent_id") or BY_ROLE.get("ceo", "3101"))
    agent_name = str((cb or {}).get("target_agent_name") or AGENT_NAMES.get(agent_id, agent_id))
    topic = str((cb or {}).get("topic") or "")
    result_summary = str((cb or {}).get("result_summary") or "")

    if delivered:
        new_status = "DELIVERED"
        next_sql = "NULL"
        delivered_sql = "NOW()"
    elif attempts < max_attempts:
        new_status = "RETRY_WAIT"
        next_sql = f"NOW() + INTERVAL '{max(60, DEFAULT_CALLBACK_COOLDOWN_S)} seconds'"
        delivered_sql = "NULL"
    else:
        new_status = "FALLBACK_TELEGRAM"
        next_sql = "NULL"
        delivered_sql = "NOW()"

    if enable_external:
        sql = f"""
UPDATE polarita_vlna34.voice_callbacks
SET status = {_sql_lit(new_status)},
    next_attempt_at = {next_sql},
    delivered_at = {delivered_sql},
    last_error = {_sql_lit(err_reason)},
    updated_at = NOW()
WHERE callback_hex12 = {_sql_lit(hex12)};
"""
        _psql_exec("db_erp_lhutnik", sql, postgres_ct=postgres_ct)
        if issue_id and dialogue_text:
            _upsert_paperclip_comment(
                issue_id,
                f"### Zpětné volání ({new_status} · {duration_s:.1f} s)\n{dialogue_text}",
                postgres_ct=postgres_ct,
            )

    telegram_res: dict[str, Any] = {"ok": False, "skipped": True}
    memory_res: dict[str, Any] = {"ok": False, "skipped": True}
    if enable_external:
        if new_status in ("DELIVERED", "FALLBACK_TELEGRAM"):
            header = (
                f"Zpětné volání vyřízeno ({agent_name})"
                if new_status == "DELIVERED"
                else f"Výsledek úkolu doručen zprávou ({agent_name})"
            )
            detail = (
                f"Úkol {issue_id or hex12}: {topic}\n"
                + (f"Výsledek: {result_summary[:450]}\n" if result_summary else "")
                + (f"Poznámka z hovoru: {dialogue_text[:280]}" if delivered and dialogue_text else "")
            ).strip()
            telegram_res = _send_telegram_voice_brief(header, detail, sock_path=telegram_sock)

        memory_res = _sync_voice_episode(
            source_type="voice_callback",
            source_ref=hex12,
            actor_id=agent_id,
            is_owner=str((cb or {}).get("caller_trust_tier") or "") == "TRUST_OWNER_VOICE",
            office_scope=AGENT_STREAMS.get(agent_id, "11-vedeni"),
            title=f"Zpětné volání ({new_status}): {topic[:180]}",
            summary=dialogue_text or result_summary or f"Stav zpětného volání: {new_status}",
            linked_issue_id=issue_id or None,
            payload_json={"status": new_status, "attempts": attempts, "duration_s": duration_s},
            memory_url=memory_url,
            memory_token=memory_token,
        )

    return {
        "ok": True,
        "callback_hex12": hex12,
        "status": new_status,
        "telegram": telegram_res,
        "memory": memory_res,
    }


class CallbackDispatcher:
    """Událostmi řízený dispečer zpětných volání pro `voice_callbacks`."""

    def __init__(
        self,
        *,
        postgres_ct: str = DEFAULT_POSTGRES_CT,
        asterisk_ct: str = DEFAULT_ASTERISK_CT,
        telegram_sock: str = DEFAULT_TELEGRAM_SOCK,
        poll_interval_s: int = DEFAULT_CALLBACK_POLL_S,
        cooldown_s: int = DEFAULT_CALLBACK_COOLDOWN_S,
        owner_target_fn: Any = None,
        channels_fn: Any = None,
        originate_fn: Any = None,
    ) -> None:
        self.postgres_ct = postgres_ct
        self.asterisk_ct = asterisk_ct
        self.telegram_sock = telegram_sock
        self.poll_interval_s = max(5, int(poll_interval_s))
        self.cooldown_s = max(30, int(cooldown_s))
        self._owner_target_fn = owner_target_fn or resolve_owner_target_cached
        self._channels_fn = channels_fn or (lambda: _pbx("core show channels concise"))
        self._originate_fn = originate_fn or originate_agent_callback_call
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_dial_monotonic = 0.0
        self._quiet_notified: set[str] = set()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="callback-dispatcher", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)

    def _loop(self) -> None:
        while not self._stop.wait(self.poll_interval_s):
            try:
                self.run_once()
            except Exception as exc:
                print(f"[callback-dispatcher] warn: {exc}", file=sys.stderr, flush=True)

    def _reap_stuck_dialing(self) -> None:
        sql = """
SELECT COALESCE(json_agg(t), '[]'::json)::text
FROM (
    SELECT callback_hex12, attempts, max_attempts, paperclip_issue_id, target_agent_id, target_agent_name, topic, result_summary
    FROM polarita_vlna34.voice_callbacks
    WHERE status = 'DIALING' AND dialed_at < NOW() - INTERVAL '90 seconds'
) t;
"""
        for row in _psql_query_json("db_erp_lhutnik", sql, postgres_ct=self.postgres_ct):
            hex12 = str(row["callback_hex12"])
            complete_callback_call(
                {"callback_hex12": hex12, "delivered": False, "error": "dial_timeout_90s"},
                postgres_ct=self.postgres_ct,
                telegram_sock=self.telegram_sock,
                enable_external=True,
            )

    def _sync_pending_work(self) -> None:
        sql = """
SELECT COALESCE(json_agg(t), '[]'::json)::text
FROM (
    SELECT callback_hex12, paperclip_issue_id, target_agent_id, target_agent_name, caller_trust_tier, topic, priority
    FROM polarita_vlna34.voice_callbacks
    WHERE status = 'PENDING_WORK'
    ORDER BY created_at ASC
    LIMIT 20
) t;
"""
        pending = _psql_query_json("db_erp_lhutnik", sql, postgres_ct=self.postgres_ct)
        if not pending:
            return
        idents = [str(r.get("paperclip_issue_id") or "").strip() for r in pending if r.get("paperclip_issue_id")]
        issue_map: dict[str, dict[str, Any]] = {}
        if idents:
            in_list = ", ".join(_sql_lit(i) for i in idents)
            q_pc = f"""
SELECT COALESCE(json_agg(t), '[]'::json)::text
FROM (
    SELECT
        i.identifier,
        i.status,
        COALESCE((
            SELECT c.body FROM issue_comments c
            WHERE c.issue_id = i.id
            ORDER BY c.created_at DESC
            LIMIT 1
        ), i.description, '') AS result_text
    FROM issues i
    WHERE i.company_id = {_sql_lit(DEFAULT_COMPANY_ID)}
      AND i.identifier IN ({in_list})
) t;
"""
            pc_rows = _psql_query_json("db_paperclip", q_pc, postgres_ct=self.postgres_ct)
            issue_map = {str(r["identifier"]): r for r in pc_rows}

        for row in pending:
            hex12 = str(row["callback_hex12"])
            ident = str(row.get("paperclip_issue_id") or "").strip()
            pc = issue_map.get(ident)
            if not pc:
                continue
            st = str(pc.get("status") or "").lower()
            res_text = str(pc.get("result_text") or "").strip()[:2000]
            trust = str(row.get("caller_trust_tier") or "")
            if st == "done":
                if trust != "TRUST_OWNER_VOICE":
                    _psql_exec(
                        "db_erp_lhutnik",
                        f"UPDATE polarita_vlna34.voice_callbacks SET status = 'FALLBACK_TELEGRAM', "
                        f"result_summary = {_sql_lit(res_text)}, delivered_at = NOW(), updated_at = NOW() "
                        f"WHERE callback_hex12 = {_sql_lit(hex12)};",
                        postgres_ct=self.postgres_ct,
                    )
                    _send_telegram_voice_brief(
                        f"Úkol {ident} dokončen ({row.get('target_agent_name')})",
                        f"{row.get('topic')}\nVýsledek: {res_text[:550]}",
                        sock_path=self.telegram_sock,
                    )
                else:
                    _psql_exec(
                        "db_erp_lhutnik",
                        f"UPDATE polarita_vlna34.voice_callbacks SET status = 'READY_TO_DIAL', "
                        f"result_summary = {_sql_lit(res_text)}, next_attempt_at = NOW(), updated_at = NOW() "
                        f"WHERE callback_hex12 = {_sql_lit(hex12)};",
                        postgres_ct=self.postgres_ct,
                    )
            elif st in ("cancelled", "blocked"):
                _psql_exec(
                    "db_erp_lhutnik",
                    f"UPDATE polarita_vlna34.voice_callbacks SET status = 'FALLBACK_TELEGRAM', "
                    f"result_summary = {_sql_lit(res_text)}, last_error = {_sql_lit('issue_' + st)}, "
                    f"delivered_at = NOW(), updated_at = NOW() WHERE callback_hex12 = {_sql_lit(hex12)};",
                    postgres_ct=self.postgres_ct,
                )
                _send_telegram_voice_brief(
                    f"Úkol {ident} ({st})",
                    f"{row.get('topic')}\nDetail: {res_text[:550]}",
                    sock_path=self.telegram_sock,
                )

    def run_once(self, *, now: datetime | None = None) -> dict[str, Any]:
        self._reap_stuck_dialing()
        self._sync_pending_work()

        sql_ready = """
SELECT COALESCE(json_agg(t), '[]'::json)::text
FROM (
    SELECT callback_hex12, paperclip_issue_id, target_agent_id, target_agent_name,
           caller_trust_tier, topic, priority, result_summary, attempts, max_attempts
    FROM polarita_vlna34.voice_callbacks
    WHERE status IN ('READY_TO_DIAL', 'RETRY_WAIT')
      AND caller_trust_tier = 'TRUST_OWNER_VOICE'
      AND (next_attempt_at IS NULL OR next_attempt_at <= NOW())
    ORDER BY (CASE WHEN priority = 'P1' THEN 0 ELSE 1 END), created_at ASC
    LIMIT 1
) t;
"""
        ready_rows = _psql_query_json("db_erp_lhutnik", sql_ready, postgres_ct=self.postgres_ct)
        if not ready_rows:
            return {"ok": True, "action": "idle"}

        row = ready_rows[0]
        hex12 = str(row["callback_hex12"])
        prio = str(row.get("priority") or "P2").upper()
        if prio != "P1" and is_quiet_hours(now=now):
            morning_iso = _next_morning_prague_iso(now=now)
            _psql_exec(
                "db_erp_lhutnik",
                f"UPDATE polarita_vlna34.voice_callbacks SET status = 'RETRY_WAIT', "
                f"next_attempt_at = {_sql_lit(morning_iso)}::timestamptz, updated_at = NOW() "
                f"WHERE callback_hex12 = {_sql_lit(hex12)};",
                postgres_ct=self.postgres_ct,
            )
            if hex12 not in self._quiet_notified:
                self._quiet_notified.add(hex12)
                _send_telegram_voice_brief(
                    f"Výsledek připraven na ráno ({row.get('target_agent_name')})",
                    (
                        f"Úkol {row.get('paperclip_issue_id') or hex12} je hotový. Kvůli nočnímu klidu zavoláme po 08:00.\n"
                        f"Shrnutí: {str(row.get('result_summary') or '')[:550]}"
                    ),
                    sock_path=self.telegram_sock,
                )
            return {"ok": True, "action": "quiet_deferred", "callback_hex12": hex12}

        now_mono = time.monotonic()
        if self._last_dial_monotonic and (now_mono - self._last_dial_monotonic) < self.cooldown_s:
            return {"ok": True, "action": "cooldown", "callback_hex12": hex12}

        owner_target = self._owner_target_fn()
        if not isinstance(owner_target, dict) or not owner_target.get("channel"):
            return {"ok": False, "action": "missing_owner_target", "callback_hex12": hex12}

        try:
            channels = str(self._channels_fn() or "")
        except Exception:
            channels = ""
        ext = str(owner_target.get("extension") or "")
        mob_digits = _normalize_phone_digits(str(owner_target.get("number") or ""))
        if (ext and _busy(ext, channels)) or (len(mob_digits) == 9 and mob_digits in channels):
            return {"ok": True, "action": "busy_deferred", "callback_hex12": hex12}

        _psql_exec(
            "db_erp_lhutnik",
            f"UPDATE polarita_vlna34.voice_callbacks SET status = 'DIALING', attempts = attempts + 1, "
            f"dialed_at = NOW(), updated_at = NOW() WHERE callback_hex12 = {_sql_lit(hex12)};",
            postgres_ct=self.postgres_ct,
        )
        try:
            dial_res = self._originate_fn(
                callback_hex12=hex12,
                agent_id=str(row.get("target_agent_id") or BY_ROLE.get("ceo", "3101")),
                agent_name=str(row.get("target_agent_name") or ""),
                owner_target=owner_target,
                asterisk_ct=self.asterisk_ct,
            )
            self._last_dial_monotonic = time.monotonic()
            return {"ok": True, "action": "dialing", "callback_hex12": hex12, "dial": dial_res}
        except Exception as exc:
            complete_callback_call(
                {"callback_hex12": hex12, "delivered": False, "error": str(exc)[:250]},
                postgres_ct=self.postgres_ct,
                telegram_sock=self.telegram_sock,
                enable_external=True,
            )
            return {"ok": False, "action": "dial_error", "callback_hex12": hex12, "error": str(exc)}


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
                return False
            got = (self.headers.get("X-Polarita-Hub-Token") or "").strip()
            return bool(got) and hmac.compare_digest(got, expected_token)

        def do_GET(self) -> None:
            if self.path in ("/health", "/healthz"):
                self._send_json(200, {"status": "ok", "service": "polarita-voice-hub",
                                      "pbx_ready": _control.ready()})
                return
            if self.path.startswith("/callback-context/"):
                if not self._check_auth():
                    self._send_json(403, {"error": "forbidden"})
                    return
                hex12 = self.path.split("/callback-context/", 1)[1].split("?", 1)[0].strip().lower()
                if not CALLBACK_HEX12_RE.fullmatch(hex12):
                    self._send_json(400, {"error": "invalid_callback_id"})
                    return
                try:
                    ctx = fetch_callback_context(hex12)
                except Exception as exc:
                    self._send_json(500, {"error": str(exc)})
                    return
                if not ctx:
                    self._send_json(404, {"error": "not_found"})
                    return
                self._send_json(200, ctx)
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
                if self.path in ("/bridge-accept",
                                 "/internal-request", "/internal-finish", "/screen-transfer"):
                    if (not expected_token or data.get("agent_id") != RECEPTION
                            or self.headers.get("X-Polarita-Roster") != VERSION):
                        self._send_json(403, {"error": "forbidden"})
                        return
                if self.path == "/internal-request":
                    if set(data) - {"agent_id", "caller_uuid", "extension", "after_hangup"}:
                        raise ValueError("Neplatná pole žádosti.")
                    self._send_json(200, request_self(str(data.get("caller_uuid", "")),
                                                      str(data.get("extension", "")), data.get("after_hangup")))
                    return
                if self.path == "/internal-finish":
                    self._send_json(200, {"status": finish_self(str(data.get("caller_uuid", "")))})
                    return
                if self.path == "/screen-transfer":
                    if set(data) != {"agent_id", "screen_uuid", "caller_uuid", "extension"}:
                        raise ValueError("Neplatná pole přepojení.")
                    result = originate_screen_call(
                        caller_uuid=str(data["caller_uuid"]), screen_uuid=str(data["screen_uuid"]),
                        extension=str(data["extension"]),
                    )
                    self._send_json(200, result)
                    return
                if self.path == "/bridge-accept":
                    if not authorize_bridge(data):
                        self._send_json(403, {"error": "forbidden"})
                        return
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
                if self.path == "/caller-context":
                    res = get_caller_context(data)
                    self._send_json(200, res)
                    return
                if self.path == "/executive-activity":
                    res = get_executive_activity(data)
                    self._send_json(200, res)
                    return
                if self.path == "/voice-case":
                    res = create_or_update_voice_case(data)
                    self._send_json(200, res)
                    return
                if self.path == "/callback-complete":
                    res = complete_callback_call(data)
                    self._send_json(200, res)
                    return
                self._send_json(404, {"error": "not_found"})
            except PermissionError as exc:
                self._send_json(403, {"error": str(exc)})
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
            except Exception as exc:
                if self.path in ("/screen-transfer", "/bridge-accept", "/internal-request", "/internal-finish"):
                    print(f"telefon {self.path} error={type(exc).__name__}", flush=True)
                    self._send_json(503, {"error": "unavailable"})
                else:
                    self._send_json(500, {"error": str(exc)})

    return VoiceHubHandler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Provozní telefonní hub Polarita s.r.o.")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--token-file", default=DEFAULT_TOKEN_FILE)
    parser.add_argument("--no-callback-dispatcher", action="store_true")
    args = parser.parse_args(argv)

    token = load_hub_token(args.token_file)
    if not token:
        raise SystemExit("Chybí přístupový token telefonní služby.")
    srv = ThreadingHTTPServer((args.host, args.port), make_handler(token))
    threading.Thread(target=_control.warmup, daemon=True).start()
    dispatcher: CallbackDispatcher | None = None
    if not args.no_callback_dispatcher:
        dispatcher = CallbackDispatcher()
        dispatcher.start()
    print(f"polarita-voice-hub naslouchá na {args.host}:{args.port}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if dispatcher is not None:
            dispatcher.stop()
        srv.server_close()
        _control.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
