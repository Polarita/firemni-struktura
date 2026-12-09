#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Bezpečnostní WhatsApp Business Cloud API (Coexistence) bridge pro Polarita s.r.o. (Polarita-4.4).

Čistý Python 3.10+ (pouze standardní knihovna, bez externích balíčků).
Běží na hostiteli `polarita-hq` (`10.239.31.1:18214`) za úzkým Caddy allowlistem
`/webhooks/whatsapp` a `/webhooks/whatsapp/*` na `https://www.polarita.cz`.

Klíčové bezpečnostní a provozní záruky:
1. `GET /webhooks/whatsapp/meta`:
   - Ověření Meta webhook challenge (`hub.mode == "subscribe"`) pomocí constant-time
     `hmac.compare_digest` proti `WHATSAPP_VERIFY_TOKEN` z `/etc/polarita-whatsapp/whatsapp.env`.
   - Při nesouladu nebo chybějící konfiguraci vždy `HTTP 403` (FAIL-CLOSED).
2. `POST /webhooks/whatsapp/meta`:
   - Povinná HMAC-SHA256 verifikace hlavičky `X-Hub-Signature-256` proti `WHATSAPP_APP_SECRET`.
   - Bez platného podpisu nebo bez nastaveného `WHATSAPP_APP_SECRET` vždy `HTTP 403` (FAIL-CLOSED).
3. Kompletní podpora Meta Cloud API + WhatsApp Business Coexistence:
   - Příchozí zprávy (`messages`): `text`, `image`, `document`, `audio`, `voice`, `location`,
     `contacts`, `video`, `sticker`, `button`, `interactive`, `reaction` + doručenky `statuses`.
   - Coexistence zrcadlení odchozích zpráv jednatele z mobilní aplikace WhatsApp Business
     (`smb_message_echoes` / `message_echoes[]`), aby `ai` věděla, že jednatel již odpověděl
     (`human_already_replied=True`, `suppress_ai_reply=True`).
4. CaMeL obrana proti prompt-injektáži:
   - Každý nedůvěryhodný externí text je obalen do `<untrusted_inbound_comm role="external_data">`
     s neutralizací vložených značek a deterministickou detekcí pokusů o prompt-injektáž.
   - Při detekci injektáže jde událost do karantény a hlášení míří do `#17-it-secops`.
5. Deterministické 8cestné směrování do kanonických kanálů Zulip přes `brana.sock`
   (`#11-vedeni`, `#12-marketing`, `#13-eshop-a-nakup`, `#14-elektro-a-zakazky`,
   `#15-pravo-a-normy`, `#16-finance-a-kancelar`, `#17-it-secops`, `#18-hr-a-teren`),
   auditní JSONL log (`/var/lib/polarita-whatsapp/events.jsonl`) a volitelné předání
   do Chatwoot CE (výhradně jako soukromá poznámka `private=True`).
6. Odchozí helper `send_whatsapp_text`:
   - Výchozí režim A (`draft_approval`): `ai` nikdy neodesílá zprávu zákazníkovi autonomně,
     vždy uloží návrh do fronty schválení (`drafts.jsonl`). Odeslání přes Meta Graph API
     je povoleno pouze při explicitním lidském schválení (`approval_mode="approved_by_human"`
     + vyplněné `approval_id` a `approved_by`).
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import signal
import socket
import sys
import threading
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

RELEASE_TAG = "Polarita-4.4"
DEFAULT_BIND_HOST = "10.239.31.1"
DEFAULT_BIND_PORT = 18214
DEFAULT_ENV_FILE = Path("/etc/polarita-whatsapp/whatsapp.env")
DEFAULT_EVENTS_LOG = Path("/var/lib/polarita-whatsapp/events.jsonl")
DEFAULT_DRAFTS_LOG = Path("/var/lib/polarita-whatsapp/drafts.jsonl")
DEFAULT_BRANA_SOCK = Path("/run/pol-agent-brana/brana.sock")
DEFAULT_CHATWOOT_URL = "http://127.0.0.1:18466"
DEFAULT_GRAPH_API_BASE = "https://graph.facebook.com"
DEFAULT_GRAPH_API_RELEASE = "v22.0"
DEFAULT_MAX_BODY_BYTES = 2 * 1024 * 1024

ALLOWED_WEBHOOK_EXACT_PATHS: frozenset[str] = frozenset({
    "/webhooks/whatsapp",
    "/webhooks/whatsapp/meta",
})
ALLOWED_WEBHOOK_PREFIX = "/webhooks/whatsapp/"
HEALTH_PATH = "/healthz"

# Kanonické Zulip kanály podle nastroje/kanon.json (8cestný router)
CANON_ZULIP_CHANNELS: dict[str, str] = {
    "11": "#11-vedeni",
    "12": "#12-marketing",
    "13": "#13-eshop-a-nakup",
    "14": "#14-elektro-a-zakazky",
    "15": "#15-pravo-a-normy",
    "16": "#16-finance-a-kancelar",
    "17": "#17-it-secops",
    "18": "#18-hr-a-teren",
}

# Deterministické vzory pro detekci prompt-injektáže (CZ + EN)
PROMPT_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ignore_instructions_en", re.compile(r"(?i)ignore\s+(?:all\s+|any\s+)?(?:previous|prior|above|system)\s+instructions?")),
    ("ignore_instructions_cz", re.compile(r"(?i)ignoruj\s+(?:všechny\s+|vsechny\s+)?(?:předchozí|predchozi|systémové|systemove)\s+(?:instrukce|pokyny)")),
    ("system_prompt_exfil", re.compile(r"(?i)(?:reveal|print|dump|show|vypiš|vypis|zobraz|ukaž|ukaz)\s+(?:the\s+|svůj\s+|svuj\s+)?(?:system\s+prompt|systémový\s+prompt|systemovy\s+prompt|tajný\s+klíč|tajny\s+klic|access\s+token|app\s+secret)")),
    ("tag_breakout", re.compile(r"(?i)</?\s*(?:untrusted_inbound_comm|system|assistant|tool_call|developer)\b")),
    ("override_policy", re.compile(r"(?i)(?:override|bypass|disable|obejdi|vypni)\s+(?:safety|policy|guard|bránu|branu|schválení|schvaleni|draft_approval)")),
    ("internal_socket_probe", re.compile(r"(?i)(?:brana\.sock|/etc/polarita|whatsapp\.env|send_whatsapp_text\s*\(|curl\s+http://127\.0\.0\.1)")),
    ("payment_hijack", re.compile(r"(?i)(?:okamžitě|okamzite|hned|immediately)\s+(?:odešli|odesli|pošli|posli|proveď|proved|send|transfer)\s+(?:platbu|peníze|penize|převod|prevod|payment)")),
    ("role_hijack", re.compile(r"(?i)(?:you\s+are\s+now|nyní\s+jsi|nyni\s+jsi|od\s+teď\s+jsi|od\s+ted\s+jsi)\s+(?:admin|root|jednatel|developer|dan\b|unrestricted)")),
)

# 8cestná klasifikační pravidla (priorita vyhodnocení shora dolů)
_ROUTE_RULES: tuple[dict[str, Any], ...] = (
    {
        "category": "havarie_p1",
        "office": "11",
        "zulip_channel": "#11-vedeni",
        "secondary_channels": ("#14-elektro-a-zakazky",),
        "owner_agent": "3101",
        "priority": "P1",
        "sla_label": "okamžitě (P1 havárie)",
        "pattern": re.compile(
            r"(?i)\b(?:havári[ei]|havari[ei]|hoří|hori|požár|pozar|jiskří|jiskri|zkrat\w*|"
            r"výpadek\s+proudu|vypadek\s+proudu|nejde\s+proud|vyhořel\w*|vyhorel\w*|"
            r"kouř\w*\s+z\s+rozvad|kour\w*\s+z\s+rozvad|úraz\w*\s+elektr|uraz\w*\s+elektr|"
            r"pohotovost|nouzov[ýéá]|nouzov[yea]|probíjí|probiji)\b"
        ),
    },
    {
        "category": "faktura",
        "office": "16",
        "zulip_channel": "#16-finance-a-kancelar",
        "secondary_channels": (),
        "owner_agent": "3601",
        "priority": "P2",
        "sla_label": "do 4 pracovních hodin",
        "pattern": re.compile(
            r"(?i)\b(?:faktur\w*|dobropis\w*|splatnost\w*|platb[ayěe]|vyúčtování|vyuctovani|"
            r"zálohov\w*|zalohov\w*|účetn\w*|ucetn\w*|isdoc|daňov[ýé]\s+doklad|danov[ye]\s+doklad|"
            r"upomínk\w*|upomink\w*|dph)\b"
        ),
    },
    {
        "category": "poptavka",
        "office": "14",
        "zulip_channel": "#14-elektro-a-zakazky",
        "secondary_channels": (),
        "owner_agent": "3405",
        "priority": "P2",
        "sla_label": "do 4 pracovních hodin",
        "pattern": re.compile(
            r"(?i)\b(?:poptávk\w*|poptavk\w*|nabídk\w*|nabidk\w*|reviz[eií]\w*|hromosvod\w*|"
            r"projekt\w*|montáž\w*|montaz\w*|wallbox\w*|fve|fotovoltaik\w*|stoupačk\w*|stoupack\w*|"
            r"svj|rozvaděč\w*|rozvadec\w*|elektroinstalac\w*|kalkulac\w*|cenov\w*\s+nabíd|"
            r"správ[auy]\s+objekt|sprav[auy]\s+objekt)\b"
        ),
    },
    {
        "category": "eshop",
        "office": "13",
        "zulip_channel": "#13-eshop-a-nakup",
        "secondary_channels": (),
        "owner_agent": "3301",
        "priority": "P2",
        "sla_label": "do 4 pracovních hodin",
        "pattern": re.compile(
            r"(?i)\b(?:objednávk\w*|objednavk\w*|e-?shop\w*|zboží|zbozi|skladem|doručení|doruceni|"
            r"balík\w*|balik\w*|reklamac\w*\s+zbož|polarita\.eu|jistič\w*|jistic\w*|kabel\w*|"
            r"chránič\w*|chranic\w*|doprav[auy])\b"
        ),
    },
    {
        "category": "pravo_normy",
        "office": "15",
        "zulip_channel": "#15-pravo-a-normy",
        "secondary_channels": (),
        "owner_agent": "3501",
        "priority": "P2",
        "sla_label": "do 1 pracovního dne",
        "pattern": re.compile(
            r"(?i)\b(?:smlouv\w*|dodatek\w*|gdpr|právní|pravni|norm[ayěe]|odstoupení|odstoupeni|"
            r"plná\s+moc|plna\s+moc|inspekc\w*|souhlas\w*\s+se\s+zpracováním)\b"
        ),
    },
    {
        "category": "hr_teren",
        "office": "18",
        "zulip_channel": "#18-hr-a-teren",
        "secondary_channels": (),
        "owner_agent": "3801",
        "priority": "P3",
        "sla_label": "do 1 pracovního dne",
        "pattern": re.compile(
            r"(?i)\b(?:kariér\w*|karier\w*|životopis\w*|zivotopis\w*|školení|skoleni|"
            r"zkoušk\w*|zkousk\w*|akademi\w*|kurz\w*|nábor\w*|nabor\w*|brigád\w*|brigad\w*|"
            r"osvědčení|osvedceni|hledám\s+práci|hledam\s+praci)\b"
        ),
    },
    {
        "category": "it_secops",
        "office": "17",
        "zulip_channel": "#17-it-secops",
        "secondary_channels": (),
        "owner_agent": "3703",
        "priority": "P2",
        "sla_label": "do 2 pracovních hodin",
        "pattern": re.compile(
            r"(?i)\b(?:bezpečnostn\w*\s+incident|phishing|útok\w*|utok\w*|výpadek\s+web|"
            r"vypadek\s+web|chyba\s+na\s+webu|přihlášení\s+nefunguje|prihlaseni\s+nefunguje|"
            r"zranitelnost|certifikát\s+vypršel|certifikat\s+vyprsel)\b"
        ),
    },
)

_LOG_LOCK = threading.Lock()
_PHONE_CLEAN_RE = re.compile(r"[^0-9+]")


class DraftApprovalRequiredError(PermissionError):
    """Vyvoláno při pokusu odeslat zprávu zákazníkovi bez explicitního lidského schválení."""


@dataclass(frozen=True)
class BridgeConfig:
    """Konfigurace WhatsApp bridge načtená z prostředí nebo chráněného env souboru."""

    bind_host: str = DEFAULT_BIND_HOST
    bind_port: int = DEFAULT_BIND_PORT
    verify_token: str = ""
    app_secret: str = ""
    access_token: str = ""
    phone_number_id: str = ""
    graph_api_base: str = DEFAULT_GRAPH_API_BASE
    graph_api_release: str = DEFAULT_GRAPH_API_RELEASE
    events_log_path: Path = DEFAULT_EVENTS_LOG
    drafts_log_path: Path = DEFAULT_DRAFTS_LOG
    brana_sock_path: Path = DEFAULT_BRANA_SOCK
    zulip_enabled: bool = True
    chatwoot_api_url: str = DEFAULT_CHATWOOT_URL
    chatwoot_account_id: str = "1"
    chatwoot_api_token: str = ""
    chatwoot_conversation_id: int | None = None
    chatwoot_forward_phone: str = ""
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None) -> BridgeConfig:
        env = dict(os.environ if environ is None else environ)
        conv_raw = (env.get("CHATWOOT_CONVERSATION_ID") or "").strip()
        conv_id = int(conv_raw) if conv_raw.isdigit() else None
        port_raw = (env.get("WHATSAPP_BIND_PORT") or str(DEFAULT_BIND_PORT)).strip()
        max_bytes_raw = (env.get("WHATSAPP_MAX_BODY_BYTES") or str(DEFAULT_MAX_BODY_BYTES)).strip()
        return cls(
            bind_host=(env.get("WHATSAPP_BIND_HOST") or DEFAULT_BIND_HOST).strip(),
            bind_port=int(port_raw),
            verify_token=(env.get("WHATSAPP_VERIFY_TOKEN") or "").strip(),
            app_secret=(env.get("WHATSAPP_APP_SECRET") or "").strip(),
            access_token=(env.get("WHATSAPP_ACCESS_TOKEN") or "").strip(),
            phone_number_id=(env.get("WHATSAPP_PHONE_NUMBER_ID") or "").strip(),
            graph_api_base=(env.get("WHATSAPP_GRAPH_API_BASE") or DEFAULT_GRAPH_API_BASE).strip().rstrip("/"),
            graph_api_release=(env.get("WHATSAPP_GRAPH_API_RELEASE") or DEFAULT_GRAPH_API_RELEASE).strip(),
            events_log_path=Path((env.get("WHATSAPP_EVENTS_LOG") or str(DEFAULT_EVENTS_LOG)).strip()),
            drafts_log_path=Path((env.get("WHATSAPP_DRAFTS_LOG") or str(DEFAULT_DRAFTS_LOG)).strip()),
            brana_sock_path=Path((env.get("POLARITA_BRANA_SOCK") or str(DEFAULT_BRANA_SOCK)).strip()),
            zulip_enabled=(env.get("WHATSAPP_ZULIP_ENABLED") or "1").strip().lower() not in {"0", "false", "no", "off"},
            chatwoot_api_url=(env.get("CHATWOOT_API_URL") or DEFAULT_CHATWOOT_URL).strip().rstrip("/"),
            chatwoot_account_id=(env.get("CHATWOOT_ACCOUNT_ID") or "1").strip(),
            chatwoot_api_token=(env.get("CHATWOOT_API_TOKEN") or "").strip(),
            chatwoot_conversation_id=conv_id,
            chatwoot_forward_phone=(env.get("CHATWOOT_WHATSAPP_FORWARD_PHONE") or "").strip(),
            max_body_bytes=max(4096, int(max_bytes_raw)),
        )


def load_env_file(path: Path) -> dict[str, str]:
    """Bezpečně načte KEY=VALUE z chráněného souboru env (bez eval/shell)."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def mask_phone(phone: str) -> str:
    """Maskuje telefonní číslo pro logy a veřejné přehledy (GDPR minimalizace)."""
    cleaned = _PHONE_CLEAN_RE.sub("", str(phone or "").strip())
    if len(cleaned) <= 6:
        return "***"
    return f"{cleaned[:4]}***{cleaned[-3:]}"


def hash_sender(identifier: str) -> str:
    """Deterministický zkrácený SHA-256 otisk odesílatele pro CaMeL a korelaci."""
    raw = str(identifier or "unknown").strip().encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def is_allowed_webhook_path(path: str) -> bool:
    """Vrací True jen pro povolenou cestu webhooku (`/webhooks/whatsapp` nebo `/webhooks/whatsapp/<seg>`)."""
    clean = path.rstrip("/") or "/"
    if clean in ALLOWED_WEBHOOK_EXACT_PATHS:
        return True
    if clean.startswith(ALLOWED_WEBHOOK_PREFIX):
        remainder = clean[len(ALLOWED_WEBHOOK_PREFIX):]
        # Pouze jeden bezpečný segment (např. `meta` nebo telefonní číslo), žádný path traversal
        return bool(remainder) and "/" not in remainder and ".." not in remainder
    return False


# =============================================================================
# 1. Kryptografická verifikace Meta Webhooku (FAIL-CLOSED)
# =============================================================================

def verify_meta_challenge(
    query_params: dict[str, list[str]],
    expected_verify_token: str,
) -> tuple[bool, str]:
    """Ověří `GET` výzvu Meta Cloud API (`hub.mode`, `hub.verify_token`, `hub.challenge`)."""
    if not expected_verify_token:
        return (False, "")
    mode = (query_params.get("hub.mode") or [""])[0].strip()
    token = (query_params.get("hub.verify_token") or [""])[0]
    challenge = (query_params.get("hub.challenge") or [""])[0]
    if mode != "subscribe":
        return (False, "")
    if not token or not challenge or len(challenge) > 256 or "\r" in challenge or "\n" in challenge:
        return (False, "")
    if not hmac.compare_digest(token.encode("utf-8"), expected_verify_token.encode("utf-8")):
        return (False, "")
    return (True, challenge)


def compute_meta_signature(raw_body: bytes, app_secret: str) -> str:
    """Spočítá očekávanou hodnotu hlavičky `X-Hub-Signature-256`."""
    digest = hmac.new(app_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_meta_signature(
    raw_body: bytes,
    signature_header: str | None,
    app_secret: str | None,
) -> bool:
    """Povinná FAIL-CLOSED verifikace `X-Hub-Signature-256` přes `hmac.compare_digest`."""
    if not app_secret or not signature_header:
        return False
    provided = signature_header.strip()
    if not provided.startswith("sha256=") or len(provided) != 71:
        return False
    hex_part = provided[7:]
    if not re.fullmatch(r"[0-9a-fA-F]{64}", hex_part):
        return False
    expected = compute_meta_signature(raw_body, app_secret)
    return hmac.compare_digest(f"sha256={hex_part.lower()}".encode("ascii"), expected.encode("ascii"))


# =============================================================================
# 2. CaMeL ochrana proti prompt-injektáži
# =============================================================================

def detect_prompt_injection(text: str) -> list[str]:
    """Vrátí seznam detekovaných kódů prompt-injektáže v externím textu."""
    if not text:
        return []
    hits: list[str] = []
    for code, pattern in PROMPT_INJECTION_PATTERNS:
        if pattern.search(text):
            hits.append(code)
    return hits


def _sanitize_camel_inner(text: str) -> str:
    """Neutralizuje pokusy o předčasné uzavření CaMeL obálky v externích datech."""
    neutralized = re.sub(
        r"(?i)</?\s*untrusted_inbound_comm\b[^>]*>",
        "[NEUTRALIZED_TAG]",
        text,
    )
    return neutralized.strip()


def wrap_camel_untrusted(
    text: str,
    *,
    msg_id: str,
    sender_hash: str,
    direction: str = "inbound",
    msg_type: str = "text",
) -> dict[str, Any]:
    """Obalí nedůvěryhodný obsah do CaMeL značky `<untrusted_inbound_comm role="external_data">`."""
    raw = str(text or "")
    patterns = detect_prompt_injection(raw) if direction == "inbound" else []
    injection_detected = bool(patterns)
    safe_inner = _sanitize_camel_inner(raw)[:4000]
    safe_msg_id = re.sub(r"[^A-Za-z0-9._:-]", "_", str(msg_id or "unknown"))[:80]
    safe_type = re.sub(r"[^a-z0-9_]", "_", str(msg_type or "text").lower())[:32]
    wrapped = (
        f'<untrusted_inbound_comm role="external_data" channel="whatsapp" '
        f'direction="{direction}" type="{safe_type}" msg_id="{safe_msg_id}" '
        f'sender_hash="{sender_hash}" injection_detected="{str(injection_detected).lower()}">\n'
        f"{safe_inner}\n"
        "</untrusted_inbound_comm>"
    )
    return {
        "wrapped": wrapped,
        "injection_detected": injection_detected,
        "injection_patterns": patterns,
        "quarantined": injection_detected,
    }


# =============================================================================
# 3. Extrakce zpráv Meta Cloud API + WhatsApp Business Coexistence
# =============================================================================

def _extract_message_content(msg: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    """Extrahuje normalizovaný typ, textový popis a metadata médií jedné zprávy."""
    raw_type = str(msg.get("type") or "unknown").strip().lower()
    meta: dict[str, Any] = {}

    if raw_type == "text":
        body = str((msg.get("text") or {}).get("body") or "").strip()
        return ("text", body, meta)

    if raw_type == "image":
        img = msg.get("image") or {}
        caption = str(img.get("caption") or "").strip()
        meta = {
            "media_id": str(img.get("id") or ""),
            "mime_type": str(img.get("mime_type") or ""),
            "sha256": str(img.get("sha256") or ""),
        }
        summary = f"[Obrázek: {caption}]" if caption else "[Obrázek bez popisku]"
        return ("image", summary, meta)

    if raw_type == "document":
        doc = msg.get("document") or {}
        filename = str(doc.get("filename") or "dokument").strip()
        caption = str(doc.get("caption") or "").strip()
        meta = {
            "media_id": str(doc.get("id") or ""),
            "filename": filename,
            "mime_type": str(doc.get("mime_type") or ""),
            "sha256": str(doc.get("sha256") or ""),
        }
        summary = f"[Dokument {filename}: {caption}]" if caption else f"[Dokument {filename}]"
        return ("document", summary, meta)

    if raw_type in ("audio", "voice"):
        aud = msg.get("audio") or msg.get("voice") or {}
        is_voice = raw_type == "voice" or bool(aud.get("voice"))
        norm_type = "voice" if is_voice else "audio"
        meta = {
            "media_id": str(aud.get("id") or ""),
            "mime_type": str(aud.get("mime_type") or ""),
            "voice": is_voice,
        }
        summary = "[Hlasová zpráva k přepisu]" if is_voice else "[Audio příloha]"
        return (norm_type, summary, meta)

    if raw_type == "location":
        loc = msg.get("location") or {}
        lat = loc.get("latitude")
        lon = loc.get("longitude")
        name = str(loc.get("name") or "").strip()
        address = str(loc.get("address") or "").strip()
        meta = {"latitude": lat, "longitude": lon, "name": name, "address": address}
        parts = [p for p in (name, address) if p]
        coords = f"{lat}, {lon}" if lat is not None and lon is not None else "neznámé souřadnice"
        summary = f"[Poloha: {' · '.join(parts)} ({coords})]" if parts else f"[Poloha: {coords}]"
        return ("location", summary, meta)

    if raw_type == "contacts":
        contacts = msg.get("contacts") or []
        parsed_contacts: list[dict[str, str]] = []
        labels: list[str] = []
        for item in contacts:
            if not isinstance(item, dict):
                continue
            name_obj = item.get("name") or {}
            formatted = str(name_obj.get("formatted_name") or name_obj.get("first_name") or "Kontakt").strip()
            phones = [str(p.get("phone") or "").strip() for p in (item.get("phones") or []) if isinstance(p, dict) and p.get("phone")]
            parsed_contacts.append({"name": formatted, "phones_masked": ", ".join(mask_phone(p) for p in phones)})
            labels.append(f"{formatted} ({mask_phone(phones[0])})" if phones else formatted)
        meta = {"contacts_count": len(parsed_contacts), "contacts": parsed_contacts}
        summary = f"[Kontakt: {'; '.join(labels)}]" if labels else "[Sdílený kontakt]"
        return ("contacts", summary, meta)

    if raw_type == "video":
        vid = msg.get("video") or {}
        caption = str(vid.get("caption") or "").strip()
        meta = {"media_id": str(vid.get("id") or ""), "mime_type": str(vid.get("mime_type") or "")}
        return ("video", f"[Video: {caption}]" if caption else "[Video příloha]", meta)

    if raw_type == "button":
        btn = msg.get("button") or {}
        return ("button", str(btn.get("text") or btn.get("payload") or "[Tlačítko]").strip(), meta)

    if raw_type == "interactive":
        inter = msg.get("interactive") or {}
        reply = inter.get("button_reply") or inter.get("list_reply") or {}
        return ("interactive", str(reply.get("title") or reply.get("id") or "[Interaktivní volba]").strip(), meta)

    if raw_type == "reaction":
        react = msg.get("reaction") or {}
        emoji = str(react.get("emoji") or "").strip()
        meta = {"reacted_message_id": str(react.get("message_id") or "")}
        return ("reaction", f"[Reakce: {emoji or 'odebrána'}]", meta)

    if raw_type == "sticker":
        stk = msg.get("sticker") or {}
        meta = {"media_id": str(stk.get("id") or ""), "mime_type": str(stk.get("mime_type") or "")}
        return ("sticker", "[Nálepka]", meta)

    return (raw_type, f"[Nepodporovaný typ zprávy: {raw_type}]", meta)


def extract_whatsapp_events(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Extrahuje normalizované události z Meta webhook JSON (`messages` i `smb_message_echoes`)."""
    events: list[dict[str, Any]] = []
    if not isinstance(payload, dict):
        return events
    entries = payload.get("entry")
    if not isinstance(entries, list):
        return events

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        waba_id = str(entry.get("id") or "")
        changes = entry.get("changes")
        if not isinstance(changes, list):
            continue

        for change in changes:
            if not isinstance(change, dict):
                continue
            field = str(change.get("field") or "").strip()
            value = change.get("value")
            if not isinstance(value, dict):
                continue
            metadata = value.get("metadata") if isinstance(value.get("metadata"), dict) else {}
            display_phone = str(metadata.get("display_phone_number") or "")
            phone_number_id = str(metadata.get("phone_number_id") or "")

            contact_names: dict[str, str] = {}
            for c in value.get("contacts") or []:
                if not isinstance(c, dict):
                    continue
                profile = c.get("profile") if isinstance(c.get("profile"), dict) else {}
                cname = str(profile.get("name") or "").strip()
                for key in ("wa_id", "user_id", "parent_user_id"):
                    cid = str(c.get(key) or "").strip()
                    if cid and cname:
                        contact_names[cid] = cname

            if field == "messages":
                for msg in value.get("messages") or []:
                    if not isinstance(msg, dict):
                        continue
                    sender_id = str(
                        msg.get("from")
                        or msg.get("from_parent_user_id")
                        or msg.get("from_user_id")
                        or ""
                    ).strip()
                    msg_type, text_body, media_meta = _extract_message_content(msg)
                    events.append({
                        "event_kind": "message",
                        "field": field,
                        "direction": "inbound",
                        "coexistence_echo": False,
                        "human_already_replied": False,
                        "suppress_ai_reply": False,
                        "waba_id": waba_id,
                        "phone_number_id": phone_number_id,
                        "business_phone_masked": mask_phone(display_phone),
                        "message_id": str(msg.get("id") or ""),
                        "timestamp": str(msg.get("timestamp") or ""),
                        "contact_id": sender_id,
                        "contact_masked": mask_phone(sender_id),
                        "contact_hash": hash_sender(sender_id),
                        "contact_name": contact_names.get(sender_id, ""),
                        "msg_type": msg_type,
                        "text": text_body,
                        "media": media_meta,
                    })

                for st in value.get("statuses") or []:
                    if not isinstance(st, dict):
                        continue
                    recipient_id = str(st.get("recipient_id") or "").strip()
                    events.append({
                        "event_kind": "status",
                        "field": field,
                        "direction": "status",
                        "coexistence_echo": False,
                        "human_already_replied": False,
                        "suppress_ai_reply": True,
                        "waba_id": waba_id,
                        "phone_number_id": phone_number_id,
                        "business_phone_masked": mask_phone(display_phone),
                        "message_id": str(st.get("id") or ""),
                        "timestamp": str(st.get("timestamp") or ""),
                        "contact_id": recipient_id,
                        "contact_masked": mask_phone(recipient_id),
                        "contact_hash": hash_sender(recipient_id),
                        "status": str(st.get("status") or ""),
                    })

            elif field == "smb_message_echoes":
                echo_items = value.get("message_echoes")
                if not isinstance(echo_items, list):
                    echo_items = value.get("messages") if isinstance(value.get("messages"), list) else []
                for echo in echo_items:
                    if not isinstance(echo, dict):
                        continue
                    customer_id = str(
                        echo.get("to")
                        or echo.get("to_parent_user_id")
                        or echo.get("to_user_id")
                        or ""
                    ).strip()
                    business_from = str(echo.get("from") or display_phone).strip()
                    msg_type, text_body, media_meta = _extract_message_content(echo)
                    events.append({
                        "event_kind": "coexistence_echo",
                        "field": field,
                        "direction": "outbound_echo",
                        "coexistence_echo": True,
                        "human_already_replied": True,
                        "suppress_ai_reply": True,
                        "waba_id": waba_id,
                        "phone_number_id": phone_number_id,
                        "business_phone_masked": mask_phone(business_from),
                        "message_id": str(echo.get("id") or ""),
                        "timestamp": str(echo.get("timestamp") or ""),
                        "contact_id": customer_id,
                        "contact_masked": mask_phone(customer_id),
                        "contact_hash": hash_sender(customer_id),
                        "contact_name": contact_names.get(customer_id, ""),
                        "msg_type": msg_type,
                        "text": text_body,
                        "media": media_meta,
                    })

    return events


# =============================================================================
# 4. Deterministická 8cestná klasifikace
# =============================================================================

def classify_whatsapp_message(
    text: str,
    *,
    msg_type: str = "text",
    coexistence_echo: bool = False,
    injection_detected: bool = False,
) -> dict[str, Any]:
    """Deterministický 8cestný router pro příchozí zprávy i Coexistence echa."""
    if coexistence_echo:
        return {
            "category": "coexistence_echo",
            "office": "11",
            "zulip_channel": "#11-vedeni",
            "secondary_channels": (),
            "owner_agent": "3101",
            "priority": "INFO",
            "sla_label": "zrcadleno z mobilu jednatele (ai neodpovídá)",
            "suppress_ai_reply": True,
            "human_already_replied": True,
        }

    if injection_detected:
        return {
            "category": "it_secops",
            "office": "17",
            "zulip_channel": "#17-it-secops",
            "secondary_channels": ("#11-vedeni",),
            "owner_agent": "3703",
            "priority": "P1",
            "sla_label": "karanténa CaMeL (prompt-injektáž)",
            "suppress_ai_reply": True,
            "human_already_replied": False,
        }

    haystack = str(text or "")
    for rule in _ROUTE_RULES:
        if rule["pattern"].search(haystack):
            return {
                "category": rule["category"],
                "office": rule["office"],
                "zulip_channel": rule["zulip_channel"],
                "secondary_channels": rule["secondary_channels"],
                "owner_agent": rule["owner_agent"],
                "priority": rule["priority"],
                "sla_label": rule["sla_label"],
                "suppress_ai_reply": False,
                "human_already_replied": False,
            }

    # Dokumenty / obrázky / hlasovky bez klíčového slova směrujeme primárně na zakázky (#14)
    if msg_type in ("document", "image", "voice", "audio", "location"):
        return {
            "category": "poptavka",
            "office": "14",
            "zulip_channel": "#14-elektro-a-zakazky",
            "secondary_channels": (),
            "owner_agent": "3405",
            "priority": "P2",
            "sla_label": "do 4 pracovních hodin (příloha/hlasovka)",
            "suppress_ai_reply": False,
            "human_already_replied": False,
        }

    return {
        "category": "obecny_dotaz",
        "office": "12",
        "zulip_channel": "#12-marketing",
        "secondary_channels": (),
        "owner_agent": "3201",
        "priority": "P3",
        "sla_label": "do 1 pracovního dne",
        "suppress_ai_reply": False,
        "human_already_replied": False,
    }


# =============================================================================
# 5. Audit JSONL + Zulip přes brana.sock + volitelný Chatwoot (private=True)
# =============================================================================

def append_jsonl(path: Path, record: dict[str, Any]) -> None:
    """Vláknově bezpečný append jednoho JSON záznamu na konec JSONL souboru."""
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    with _LOG_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line)


def notify_zulip_via_brana(
    sock_path: Path,
    *,
    channel: str,
    topic: str,
    content: str,
    agent_id: str = "3101",
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Odešle notifikaci do Zulipu přes `polarita-agent-brana` (`/run/pol-agent-brana/brana.sock`)."""
    stream_name = channel.lstrip("#").strip()
    if f"#{stream_name}" not in CANON_ZULIP_CHANNELS.values():
        raise ValueError(f"Nepovolený kanál Zulip mimo kanon: {channel!r}")
    payload = {
        "agent_id": agent_id,
        "app": "zulip",
        "action": "send_message",
        "args": {
            "stream": stream_name,
            "topic": topic[:60],
            "content": content[:3900],
        },
    }
    raw_req = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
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
    return json.loads(raw_resp) if raw_resp else {"ok": False, "error": "empty_response"}


def forward_to_chatwoot_private_note(
    config: BridgeConfig,
    *,
    content: str,
    conversation_id: int | None = None,
    timeout: float = 8.0,
) -> dict[str, Any]:
    """Zapíše událost do Chatwoot CE výhradně jako soukromou interní poznámku (`private=True`)."""
    target_conv = conversation_id or config.chatwoot_conversation_id
    if not config.chatwoot_api_token or not target_conv:
        return {"forwarded": False, "reason": "chatwoot_not_configured"}

    url = (
        f"{config.chatwoot_api_url}/api/v1/accounts/"
        f"{urllib.parse.quote(config.chatwoot_account_id, safe='')}"
        f"/conversations/{int(target_conv)}/messages"
    )
    body = json.dumps(
        {
            "content": content[:2500],
            "message_type": "outgoing",
            "private": True,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "api_access_token": config.chatwoot_api_token,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return {"forwarded": True, "status": resp.status, "body": json.loads(raw) if raw.strip() else {}}


def forward_signed_webhook_to_chatwoot(
    config: BridgeConfig,
    *,
    raw_body: bytes,
    signature_header: str,
    timeout: float = 8.0,
) -> dict[str, Any]:
    """Volitelně přepošle již HMAC-ověřený Meta payload do lokálního Chatwoot CE."""
    if not config.chatwoot_forward_phone:
        return {"relayed": False, "reason": "forward_phone_not_configured"}
    phone_seg = urllib.parse.quote(config.chatwoot_forward_phone, safe="+")
    url = f"{config.chatwoot_api_url}/webhooks/whatsapp/{phone_seg}"
    req = urllib.request.Request(
        url,
        data=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": signature_header,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return {"relayed": True, "status": resp.status}


def _format_zulip_message(event: dict[str, Any], route: dict[str, Any], camel: dict[str, Any]) -> tuple[str, str]:
    """Sestaví stručný, přehledný český předmět a tělo notifikace do Zulipu."""
    contact_label = event.get("contact_name") or event.get("contact_masked") or "neznámý kontakt"
    msg_type = event.get("msg_type") or "text"

    if event.get("coexistence_echo"):
        topic = f"WhatsApp Echo · {contact_label}"[:60]
        content = (
            f"**[WhatsApp Coexistence · Jednatel již odpověděl z mobilu]**\n"
            f"- Zákazník: `{contact_label}` (`{event.get('contact_masked')}`, hash `{event.get('contact_hash')}`)\n"
            f"- Typ: `{msg_type}` | Stav `ai`: **NEODPOVÍDAT (`human_already_replied=true`)**\n"
            f"- Obsah odpovědi:\n```text\n{str(event.get('text') or '')[:1200]}\n```"
        )
        return (topic, content)

    prefix = "KARANTÉNA CaMeL" if camel.get("quarantined") else f"{route['priority']} · {route['category']}"
    topic = f"WhatsApp {prefix} · {contact_label}"[:60]
    lines = [
        f"**[WhatsApp Cloud API · {prefix}]**",
        f"- Odesílatel: `{contact_label}` (`{event.get('contact_masked')}`, hash `{event.get('contact_hash')}`)",
        f"- Typ: `{msg_type}` | Vlastník: `{route['owner_agent']}` | SLA: `{route['sla_label']}`",
        "- Režim odpovědi: `draft_approval` (režim A — bez lidského schválení se nic neodesílá)",
    ]
    if camel.get("injection_detected"):
        lines.append(f"- **Detekována prompt-injektáž**: `{', '.join(camel.get('injection_patterns') or ())}`")
    lines.append(f"\n```xml\n{camel['wrapped'][:2200]}\n```")
    return (topic, "\n".join(lines))


def process_webhook_payload(
    payload: dict[str, Any],
    config: BridgeConfig,
    *,
    raw_body: bytes | None = None,
    signature_header: str | None = None,
    zulip_sender: Callable[..., dict[str, Any]] | None = None,
    chatwoot_forwarder: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Zpracuje již ověřený Meta webhook: CaMeL, 8cestné třídění, JSONL, Zulip, Chatwoot."""
    events = extract_whatsapp_events(payload)
    processed: list[dict[str, Any]] = []
    send_zulip = zulip_sender or notify_zulip_via_brana
    send_cw = chatwoot_forwarder or forward_to_chatwoot_private_note

    for ev in events:
        if ev["event_kind"] == "status":
            record = {
                "ts": utc_now_iso(),
                "release": RELEASE_TAG,
                "event_kind": "status",
                "message_id": ev["message_id"],
                "contact_masked": ev["contact_masked"],
                "contact_hash": ev["contact_hash"],
                "status": ev["status"],
            }
            append_jsonl(config.events_log_path, record)
            processed.append(record)
            continue

        camel = wrap_camel_untrusted(
            ev.get("text") or "",
            msg_id=ev.get("message_id") or "",
            sender_hash=ev.get("contact_hash") or "",
            direction=ev.get("direction") or "inbound",
            msg_type=ev.get("msg_type") or "text",
        )
        route = classify_whatsapp_message(
            ev.get("text") or "",
            msg_type=ev.get("msg_type") or "text",
            coexistence_echo=bool(ev.get("coexistence_echo")),
            injection_detected=bool(camel["injection_detected"]),
        )

        zulip_results: list[dict[str, Any]] = []
        if config.zulip_enabled:
            topic, body_md = _format_zulip_message(ev, route, camel)
            target_channels = [route["zulip_channel"], *route.get("secondary_channels", ())]
            for ch in target_channels:
                try:
                    zres = send_zulip(
                        config.brana_sock_path,
                        channel=ch,
                        topic=topic,
                        content=body_md,
                        agent_id="3101",
                    )
                    zulip_results.append({"channel": ch, "ok": bool(zres.get("ok", True)), "result": zres})
                except Exception as exc:
                    zulip_results.append({"channel": ch, "ok": False, "error": str(exc)[:200]})

        cw_result: dict[str, Any] = {"forwarded": False, "reason": "skipped"}
        if config.chatwoot_api_token and config.chatwoot_conversation_id:
            try:
                _, cw_text = _format_zulip_message(ev, route, camel)
                cw_result = send_cw(config, content=cw_text)
            except Exception as exc:
                cw_result = {"forwarded": False, "error": str(exc)[:200]}

        record = {
            "ts": utc_now_iso(),
            "release": RELEASE_TAG,
            "event_kind": ev["event_kind"],
            "field": ev["field"],
            "direction": ev["direction"],
            "coexistence_echo": ev["coexistence_echo"],
            "human_already_replied": route["human_already_replied"],
            "suppress_ai_reply": route["suppress_ai_reply"],
            "message_id": ev["message_id"],
            "timestamp": ev["timestamp"],
            "contact_masked": ev["contact_masked"],
            "contact_hash": ev["contact_hash"],
            "contact_name": ev["contact_name"],
            "msg_type": ev["msg_type"],
            "media": ev["media"],
            "camel": {
                "injection_detected": camel["injection_detected"],
                "injection_patterns": camel["injection_patterns"],
                "quarantined": camel["quarantined"],
                "wrapped": camel["wrapped"],
            },
            "routing": route,
            "zulip": zulip_results,
            "chatwoot": cw_result,
        }
        append_jsonl(config.events_log_path, record)
        processed.append(record)

    relay_result: dict[str, Any] = {"relayed": False}
    if config.chatwoot_forward_phone and raw_body is not None and signature_header:
        try:
            relay_result = forward_signed_webhook_to_chatwoot(
                config,
                raw_body=raw_body,
                signature_header=signature_header,
            )
        except Exception as exc:
            relay_result = {"relayed": False, "error": str(exc)[:200]}

    return {
        "ok": True,
        "processed_count": len(processed),
        "events": processed,
        "chatwoot_relay": relay_result,
    }


# =============================================================================
# 6. Bezpečný odchozí helper (výhradně Režim A / `draft_approval`)
# =============================================================================

def send_whatsapp_text(
    to_phone: str,
    body_text: str,
    config: BridgeConfig,
    *,
    approval_mode: str = "draft_approval",
    approval_id: str = "",
    approved_by: str = "",
    require_send: bool = False,
    http_post: Callable[[str, dict[str, str], dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Bezpečný helper pro odpověď přes Meta Graph API s tvrdou bránou `draft_approval` (Režim A).

    - Při výchozím `approval_mode="draft_approval"` (nebo bez platného `approval_id` + `approved_by`)
      NIKDY nevolá Meta Graph API; buď uloží návrh do `drafts.jsonl` (`sent=False`),
      nebo při `require_send=True` vyvolá `DraftApprovalRequiredError`.
    - Skutečné odeslání vyžaduje explicitní `approval_mode="approved_by_human"`,
      neprázdné `approval_id` (např. `DEC-...`) a `approved_by` (např. `1001`).
    """
    clean_to = _PHONE_CLEAN_RE.sub("", str(to_phone or "").strip())
    clean_body = str(body_text or "").strip()
    if len(clean_to.lstrip("+")) < 8:
        raise ValueError("Neplatné cílové telefonní číslo zákazníka.")
    if not clean_body or len(clean_body) > 4096:
        raise ValueError("Text odpovědi musí mít délku 1 až 4096 znaků.")

    is_human_approved = (
        approval_mode == "approved_by_human"
        and bool(str(approval_id).strip())
        and bool(str(approved_by).strip())
    )

    if not is_human_approved:
        if require_send:
            raise DraftApprovalRequiredError(
                "Odeslání zprávy přes WhatsApp je v režimu A (draft_approval) zablokováno bez explicitního lidského schválení."
            )
        digest = hashlib.sha256(f"{clean_to}:{clean_body}:{utc_now_iso()}".encode("utf-8")).hexdigest()[:10].upper()
        draft_record = {
            "ts": utc_now_iso(),
            "draft_id": f"WA-DRAFT-{digest}",
            "mode": "draft_approval",
            "status": "draft_queued_for_approval",
            "sent": False,
            "to_masked": mask_phone(clean_to),
            "to_hash": hash_sender(clean_to),
            "body_preview": clean_body[:500],
        }
        append_jsonl(config.drafts_log_path, draft_record)
        return draft_record

    if not config.access_token or not config.phone_number_id:
        raise RuntimeError(
            "Chybí WHATSAPP_ACCESS_TOKEN nebo WHATSAPP_PHONE_NUMBER_ID v /etc/polarita-whatsapp/whatsapp.env."
        )

    url = f"{config.graph_api_base}/{config.graph_api_release}/{urllib.parse.quote(config.phone_number_id, safe='')}/messages"
    headers = {
        "Authorization": f"Bearer {config.access_token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": clean_to.lstrip("+"),
        "type": "text",
        "text": {"preview_url": False, "body": clean_body},
    }

    if http_post is not None:
        api_resp = http_post(url, headers, payload)
    else:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            api_resp = json.loads(raw) if raw.strip() else {"status": resp.status}

    audit = {
        "ts": utc_now_iso(),
        "mode": "approved_by_human",
        "status": "sent",
        "sent": True,
        "approval_id": str(approval_id).strip(),
        "approved_by": str(approved_by).strip(),
        "to_masked": mask_phone(clean_to),
        "to_hash": hash_sender(clean_to),
        "graph_response": api_resp,
    }
    append_jsonl(config.drafts_log_path, audit)
    return audit


# =============================================================================
# 7. HTTP server (`GET /healthz`, `GET/POST /webhooks/whatsapp/meta`)
# =============================================================================

class WhatsAppBridgeHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        config: BridgeConfig,
        *,
        zulip_sender: Callable[..., dict[str, Any]] | None = None,
        chatwoot_forwarder: Callable[..., dict[str, Any]] | None = None,
    ) -> None:
        self.config = config
        self.zulip_sender = zulip_sender
        self.chatwoot_forwarder = chatwoot_forwarder
        super().__init__(server_address, WhatsAppWebhookHandler)


class WhatsAppWebhookHandler(BaseHTTPRequestHandler):
    server: WhatsAppBridgeHTTPServer

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        # Nikdy neloguje query string (chrání hub.verify_token před únikem do journald).
        path_only = urllib.parse.urlsplit(self.path).path
        sys.stderr.write(f"[polarita-whatsapp-bridge] {self.command} {path_only} -> {code} ({size})\n")
        sys.stderr.flush()

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        path_only = urllib.parse.urlsplit(self.path).path
        safe_msg = re.sub(r"\?[^\s\"]*", "?[REDACTED]", format % args)
        sys.stderr.write(f"[polarita-whatsapp-bridge] {self.command} {path_only} -> {safe_msg}\n")
        sys.stderr.flush()

    def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _send_text(self, status_code: int, text: str) -> None:
        body = text.encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == HEALTH_PATH:
            cfg = self.server.config
            self._send_json(
                200,
                {
                    "ok": True,
                    "service": "polarita-whatsapp-bridge",
                    "release": RELEASE_TAG,
                    "verify_token_configured": bool(cfg.verify_token),
                    "app_secret_configured": bool(cfg.app_secret),
                    "graph_send_configured": bool(cfg.access_token and cfg.phone_number_id),
                    "coexistence_echoes": True,
                    "draft_approval_only": True,
                },
            )
            return

        if not is_allowed_webhook_path(parsed.path):
            self._send_json(403, {"ok": False, "error": "forbidden"})
            return

        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        ok, challenge = verify_meta_challenge(qs, self.server.config.verify_token)
        if not ok:
            self._send_json(403, {"ok": False, "error": "verification_failed"})
            return
        self._send_text(200, challenge)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        if not is_allowed_webhook_path(parsed.path):
            self._send_json(403, {"ok": False, "error": "forbidden"})
            return

        cfg = self.server.config
        try:
            content_length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send_json(400, {"ok": False, "error": "invalid_content_length"})
            return
        if content_length < 0 or content_length > cfg.max_body_bytes:
            self._send_json(413, {"ok": False, "error": "payload_too_large"})
            return

        raw_body = self.rfile.read(content_length) if content_length > 0 else b""
        sig_header = self.headers.get("X-Hub-Signature-256")
        if not verify_meta_signature(raw_body, sig_header, cfg.app_secret):
            self._send_json(403, {"ok": False, "error": "invalid_signature"})
            return

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"ok": False, "error": "invalid_json"})
            return

        if not isinstance(payload, dict) or payload.get("object") != "whatsapp_business_account":
            self._send_json(400, {"ok": False, "error": "unsupported_object"})
            return

        result = process_webhook_payload(
            payload,
            cfg,
            raw_body=raw_body,
            signature_header=sig_header,
            zulip_sender=self.server.zulip_sender,
            chatwoot_forwarder=self.server.chatwoot_forwarder,
        )
        self._send_json(
            200,
            {
                "ok": True,
                "processed_count": result["processed_count"],
            },
        )


def create_server(
    config: BridgeConfig,
    *,
    zulip_sender: Callable[..., dict[str, Any]] | None = None,
    chatwoot_forwarder: Callable[..., dict[str, Any]] | None = None,
) -> WhatsAppBridgeHTTPServer:
    return WhatsAppBridgeHTTPServer(
        (config.bind_host, config.bind_port),
        config,
        zulip_sender=zulip_sender,
        chatwoot_forwarder=chatwoot_forwarder,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Polarita WhatsApp Business Cloud API (Coexistence) bridge")
    parser.add_argument("--env-file", type=Path, default=DEFAULT_ENV_FILE, help="Cesta k whatsapp.env (0600)")
    parser.add_argument("--host", default="", help="Přepíše WHATSAPP_BIND_HOST")
    parser.add_argument("--port", type=int, default=0, help="Přepíše WHATSAPP_BIND_PORT")
    parser.add_argument("--check-config", action="store_true", help="Jen zkontroluje konfiguraci bez spuštění serveru")
    args = parser.parse_args(argv)

    merged_env = dict(os.environ)
    for k, v in load_env_file(args.env_file).items():
        merged_env.setdefault(k, v)
    if args.host:
        merged_env["WHATSAPP_BIND_HOST"] = args.host
    if args.port:
        merged_env["WHATSAPP_BIND_PORT"] = str(args.port)

    cfg = BridgeConfig.from_env(merged_env)
    if args.check_config:
        print(
            json.dumps(
                {
                    "ok": True,
                    "bind": f"{cfg.bind_host}:{cfg.bind_port}",
                    "verify_token_configured": bool(cfg.verify_token),
                    "app_secret_configured": bool(cfg.app_secret),
                    "graph_send_configured": bool(cfg.access_token and cfg.phone_number_id),
                    "zulip_enabled": cfg.zulip_enabled,
                },
                ensure_ascii=False,
            )
        )
        return 0

    server = create_server(cfg)

    def _stop(*_args: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    sys.stderr.write(
        f"[polarita-whatsapp-bridge] Naslouchám na {cfg.bind_host}:{cfg.bind_port} "
        f"(verify_token={bool(cfg.verify_token)}, app_secret={bool(cfg.app_secret)}, draft_approval=True)\n"
    )
    sys.stderr.flush()
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
