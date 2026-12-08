#!/usr/bin/env python3
"""Serverový backend modul pro krok M-05: Živá hlasová ai sekretářka (3602 / 3101)
a Proactive Video v Kokpitu (firma.polarita.cz).

Čistý Python 3 stdlib (nulové externí pip závislosti). Zajišťuje:
1. Konfiguraci person (`3602` Anna Sedláčková, `3101` Marek Kovář) a RBAC ověření
   uživatele (`offices`, `is_exec`, `user_name`, `employee_id`).
2. Načtení Gemini API klíče výhradně na serveru (`load_gemini_api_key()`) bez jeho
   úniku do HTTP odpovědí nebo logů.
3. Vydání jednorázového krátkodobého tokenu (`mint_ephemeral_token()`) přes
   `POST https://generativelanguage.googleapis.com/v1alpha/auth_tokens` s `uses=1`,
   ZDR režimem (bez `sessionResumption`), tvrdým zámkem `Kanál R = FAIL_CLOSED`,
   pravidlem `Decisions` a typovanými deklaracemi nástrojů pro `BidiGenerateContentConstrained`.
4. Serverové provedení hlasem vyvolaných nástrojů (`execute_voice_tool()`) výhradně
   přes `/run/pol-agent-brana/brana.sock` se serverem vynuceným `agent_id` a tvrdou
   kontrolou `Kanál R = FAIL_CLOSED` na všech vstupech.
"""

from __future__ import annotations

import base64
import copy
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import socket
import ssl
import struct
import subprocess
from typing import Any, Callable
import unicodedata
import urllib.error
import urllib.request

DEFAULT_GEMINI_LIVE_MODEL = "models/gemini-2.5-flash-native-audio-preview-12-2025"
AUTH_TOKENS_URL = "https://generativelanguage.googleapis.com/v1alpha/auth_tokens"
BIDI_CONSTRAINED_WS_URL = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1alpha.GenerativeService.BidiGenerateContentConstrained"
)
DEFAULT_BRANA_SOCK = "/run/pol-agent-brana/brana.sock"
DEFAULT_GEMINI_CRED_PATH = "/etc/polarita/muj-profil/gemini-api-key.cred"
DEFAULT_BRANA_CRED_PATH = "/etc/polarita/agent-brana/brana-creds.cred"
COMPANY_ID = os.environ.get("POLARITA_COMPANY_ID", "13f88077-751a-43e1-9b84-3f49b02242a3")

VALID_OFFICES: frozenset[str] = frozenset({"11", "12", "13", "14", "15", "16", "17", "18"})
KEY_EXEC_OFFICES: frozenset[str] = frozenset({"11", "14", "16", "17"})
VALID_STREAM_SOURCES: tuple[str, ...] = (
    "email",
    "chatwoot",
    "hovor",
    "paperless",
    "fotka",
    "revize",
    "faktura",
    "zapis",
)
VALID_WMS_UNITS: tuple[str, ...] = ("ks", "m", "bal", "sada", "kg")
CASE_ID_RE = re.compile(r"^POL-[0-9]{4}-[0-9]{5}$")

KANAL_R_NEGATION_RE = re.compile(
    r"\b(?:zakaz\w*|nikdy|nesmi\w*|bez|neanalyzuj\w*|nehodnot\w*|nezjistuj\w*|neposuzuj\w*|nesleduj\w*"
    r"|never|forbid\w*|prohibit\w*|do not|dont|without|no)\b"
)

KANAL_R_FORBIDDEN_SUBSTRINGS: tuple[str, ...] = (
    "emotion",
    "emocn",
    "emoce",
    "emoci",
    "sentiment",
    "nalad",
    "stres_zamestnance",
    "stresov",
    "affect_score",
    "voiceprint",
    "biometrie_hlasu",
    "biometr",
    "psycholog",
    "psychick",
    "ton_hlasu",
    "ton hlasu",
    "tonova analyz",
    "tonalni",
    "tone_analysis",
    "tone analysis",
    "voice_tone",
    "voice tone",
    "hlasovy otisk",
    "detekce lzi",
    "lie detection",
    "frustrac",
    "agresiv",
    "aggression",
    "rozpolozeni",
    "arousal",
    "valence",
    "nervozit",
    "vyhoreni",
    "burnout",
)

KANAL_R_FORBIDDEN_REGEXES: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bstres(?:u|em|y|ech|um)?\b"),
    re.compile(r"\bstress(?:ed|ful)?\b"),
    re.compile(r"\bmood\b"),
    re.compile(r"\baffect\b"),
    re.compile(r"\btone\b"),
    re.compile(r"\bton(?:u|em|y|ech|um)?\b"),
)


class KanalRFailClosedError(PermissionError):
    """Vyhozeno při pokusu o emoční/psychologickou/stresovou/tónovou analýzu (Kanál R = FAIL_CLOSED)."""


def _strip_accents_lower(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch)).lower()


def normalize_text(text: str) -> str:
    """Normalizuje český text (bez diakritiky a interpunkce) pro deterministickou kontrolu."""
    stripped = _strip_accents_lower(text)
    cleaned = re.sub(r"[^a-z0-9]+", " ", stripped).strip()
    return re.sub(r"\s+", " ", cleaned)


def enforce_kanal_r_fail_closed(text: str | None) -> None:
    """Tvrdý zámek Kanál R = FAIL_CLOSED.

    Odmítne jakýkoli pokus o emoční, psychologickou, stresovou nebo tónovou
    analýzu zaměstnanců (česká i anglická klíčová slova v klauzuli bez negace).
    """
    if not text or not text.strip():
        return

    raw_text = _strip_accents_lower(text)
    for raw_clause in re.split(r"[.!?\n;]+", raw_text):
        clause = normalize_text(raw_clause)
        if not clause:
            continue
        matched_term: str | None = None
        for term in KANAL_R_FORBIDDEN_SUBSTRINGS:
            if term in clause or term in raw_clause:
                matched_term = term
                break
        if matched_term is None:
            for pattern in KANAL_R_FORBIDDEN_REGEXES:
                m = pattern.search(clause)
                if m:
                    matched_term = m.group(0)
                    break
        if matched_term is not None and not KANAL_R_NEGATION_RE.search(clause):
            raise KanalRFailClosedError(
                f"Kanál R = FAIL_CLOSED: zakázána emoční/psychologická/stresová/tónová analýza (`{matched_term}`)."
            )


def _scan_arguments_for_kanal_r(value: Any) -> None:
    """Rekurzivně prověří všechny řetězce ve vstupních argumentech proti Kanál R = FAIL_CLOSED."""
    if isinstance(value, str):
        enforce_kanal_r_fail_closed(value)
        return
    if isinstance(value, dict):
        for k, v in value.items():
            if isinstance(k, str):
                enforce_kanal_r_fail_closed(k)
            _scan_arguments_for_kanal_r(v)
        return
    if isinstance(value, (list, tuple, set)):
        for item in value:
            _scan_arguments_for_kanal_r(item)


def _build_system_instruction(persona_id: str, name: str, office: str, role_desc: str) -> str:
    return (
        f"Jsi {name} ({persona_id}), {role_desc} ve společnosti Polarita s.r.o. (kancelář {office}). "
        "Komunikuješ česky, stručně, věcně a profesionálně v interním Kokpitu. "
        "TVRDÝ ZÁMEK Kanál R = FAIL_CLOSED: platí přísný zákaz jakékoli emoční, psychologické, "
        "stresové nebo tónové analýzy zaměstnanců a zákaz hlasové biometrie; každý takový požadavek ihned odmítni. "
        "PRAVIDLO Decisions: nikdy nevytvářej přímé závazné změny v ERP, lhůtníku ani skladu; "
        "veškeré návrhy zápisů do spisu, termínů, výdejů materiálu ze skladu MAIN-101 i nových úkolů "
        "předávej výhradně přes typované nástroje do schvalovací fronty Decisions. "
        "PROACTIVE VIDEO: při sdílení kamery z terénu nebo u rozváděče čti pouze technické štítky, "
        "kódy přístrojů a čísla spisů POL-RRRR-NNNNN; nadiktovaná čísla IČO a spisů vždy zopakuj pro potvrzení."
    )


PERSONAS: dict[str, dict[str, Any]] = {
    "3602": {
        "id": "3602",
        "agent_id": "3602",
        "name": "Anna Sedláčková",
        "display_name": "Anna Sedláčková — Hlasová ai sekretářka, kancelář 16",
        "office": "16",
        "voice_name": "Aoede",
        "allowed_offices": VALID_OFFICES,
        "system_instruction": _build_system_instruction(
            "3602",
            "Anna Sedláčková",
            "16",
            "hlasová ai sekretářka a podatelna",
        ),
    },
    "3101": {
        "id": "3101",
        "agent_id": "3101",
        "name": "Marek Kovář",
        "display_name": "Marek Kovář — CEO, kancelář 11",
        "office": "11",
        "voice_name": "Charon",
        "allowed_offices": KEY_EXEC_OFFICES,
        "system_instruction": _build_system_instruction(
            "3101",
            "Marek Kovář",
            "11",
            "výkonný ředitel provozu (CEO)",
        ),
    },
}


VOICE_TOOL_DECLARATIONS: list[dict[str, Any]] = [
    {
        "name": "hledat_spisy",
        "description": "Vyhledá spisy v ERP jádru Polarita (krok 1: kompaktní seznam ID bez detailů).",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Hledaný dotaz (název, klient, číslo spisu)."},
                "limit": {"type": "integer", "description": "Maximální počet výsledků (1–50)."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "detail_spisu",
        "description": "Načte detail konkrétního spisu POL-RRRR-NNNNN (krok 2), volitelně včetně 360° streamu.",
        "parameters": {
            "type": "object",
            "properties": {
                "case_id": {"type": "string", "description": "Identifikátor spisu ve formátu POL-RRRR-NNNNN."},
                "include_stream": {"type": "boolean", "description": "Zda načíst i položky 360° streamu."},
            },
            "required": ["case_id"],
        },
    },
    {
        "name": "stav_revizi_a_kpi",
        "description": "Vrátí souhrnný přehled stavu revizí, lhůt a provozních KPI přes polarita-agent-brana.",
        "parameters": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "seznam_zkousek",
        "description": "Vrátí přehled zkoušek a platností odborné způsobilosti z lhůtníku (GDPR Clean Room).",
        "parameters": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "navrhnout_zapis_spisu",
        "description": "Navrhne zápis události do 360° streamu spisu přes frontu Decisions (mutated=False).",
        "parameters": {
            "type": "object",
            "properties": {
                "case_id": {"type": "string", "description": "Číslo spisu POL-RRRR-NNNNN."},
                "zdroj": {
                    "type": "string",
                    "enum": list(VALID_STREAM_SOURCES),
                    "description": "Zdroj události 360° streamu.",
                },
                "titulek": {"type": "string", "description": "Titulek zápisu (3–180 znaků)."},
                "detail": {"type": "string", "description": "Podrobný popis zápisu (max 1000 znaků)."},
                "validate_only": {"type": "boolean", "description": "Dry-run validace bez odeslání do Decisions."},
            },
            "required": ["case_id", "zdroj", "titulek"],
        },
    },
    {
        "name": "navrhnout_termin_lhutnik",
        "description": "Navrhne nový termín nebo upozornění v lhůtníku u spisu přes frontu Decisions (mutated=False).",
        "parameters": {
            "type": "object",
            "properties": {
                "case_id": {"type": "string", "description": "Číslo spisu POL-RRRR-NNNNN."},
                "datum_do": {"type": "string", "description": "Datum termínu ve formátu YYYY-MM-DD."},
                "poznamka": {"type": "string", "description": "Poznámka k termínu (5–500 znaků)."},
                "validate_only": {"type": "boolean", "description": "Dry-run validace bez odeslání do Decisions."},
            },
            "required": ["case_id", "datum_do", "poznamka"],
        },
    },
    {
        "name": "navrhnout_vydej_sklad",
        "description": "Navrhne výdej materiálu ze skladu MAIN-101 ke spisu přes frontu Decisions (mutated=False).",
        "parameters": {
            "type": "object",
            "properties": {
                "case_id": {"type": "string", "description": "Číslo spisu POL-RRRR-NNNNN."},
                "sku": {"type": "string", "description": "Kód skladové položky SKU."},
                "quantity": {"type": "number", "description": "Požadované množství (> 0)."},
                "unit": {
                    "type": "string",
                    "enum": list(VALID_WMS_UNITS),
                    "description": "Měrná jednotka (výchozí ks).",
                },
                "reason": {"type": "string", "description": "Důvod výdeje (5–500 znaků)."},
                "validate_only": {"type": "boolean", "description": "Dry-run validace bez odeslání do Decisions."},
            },
            "required": ["case_id", "sku", "quantity", "reason"],
        },
    },
    {
        "name": "navrhnout_ukol",
        "description": "Navrhne nový úkol (při zadání case_id přes 360° stream spisu, jinak přes frontu Decisions; mutated=False).",
        "parameters": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Název úkolu (min. 5 znaků)."},
                "description": {"type": "string", "description": "Podrobný popis úkolu."},
                "case_id": {"type": "string", "description": "Volitelné číslo spisu POL-RRRR-NNNNN."},
                "priority": {"type": "string", "description": "Volitelná priorita úkolu (např. P1, P2, P3)."},
                "validate_only": {"type": "boolean", "description": "Dry-run validace bez odeslání do Decisions."},
            },
            "required": ["title"],
        },
    },
]

_TOOL_DECL_MAP: dict[str, dict[str, Any]] = {d["name"]: d for d in VOICE_TOOL_DECLARATIONS}


def get_live_model() -> str:
    """Vrátí aktivní model Gemini Live z env `POLARITA_GEMINI_LIVE_MODEL`."""
    raw = os.environ.get("POLARITA_GEMINI_LIVE_MODEL", "").strip()
    if not raw:
        return DEFAULT_GEMINI_LIVE_MODEL
    if "/" not in raw:
        return f"models/{raw}"
    return raw


def load_gemini_api_key() -> str:
    """Načte Gemini API klíč výhradně na serveru (nikdy jej nevrací klientovi ani do logů)."""
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY", "").strip()
    if cred_dir:
        cred_file = Path(cred_dir) / "gemini-api-key"
        if cred_file.is_file():
            val = cred_file.read_text(encoding="utf-8").strip()
            if val:
                return val

    env_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if env_key:
        return env_key

    cred_enc = Path(os.environ.get("POLARITA_GEMINI_CRED_PATH", DEFAULT_GEMINI_CRED_PATH))
    if cred_enc.is_file():
        proc = subprocess.run(
            ["systemd-creds", "decrypt", "--name=gemini-api-key", str(cred_enc), "-"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
        raise RuntimeError("Dešifrování gemini-api-key přes systemd-creds selhalo.")

    raise RuntimeError(
        "Chybí Gemini API klíč (CREDENTIALS_DIRECTORY/gemini-api-key, GEMINI_API_KEY ani systemd-creds)."
    )


def _authorize_user_for_persona(persona: str, user_ctx: dict[str, Any] | None) -> dict[str, Any]:
    """Ověří platnost persony a RBAC oprávnění uživatele."""
    persona_id = str(persona or "").strip()
    if persona_id not in PERSONAS:
        raise ValueError(f"Neznámá hlasová persona '{persona_id}' (povoleno: 3602, 3101).")
    if not isinstance(user_ctx, dict):
        raise PermissionError("Chybí ověřený uživatelský kontext (user_ctx).")

    raw_offices = user_ctx.get("offices") or []
    if isinstance(raw_offices, str):
        raw_offices = [raw_offices]
    offices = {str(o).strip() for o in raw_offices if str(o).strip()}
    valid_user_offices = offices & VALID_OFFICES

    is_exec = bool(user_ctx.get("is_exec", user_ctx.get("is_executive", False)))
    employee_id = str(user_ctx.get("employee_id") or "").strip()
    user_name = str(user_ctx.get("user_name") or user_ctx.get("full_name") or "").strip()

    if not is_exec and not valid_user_offices:
        raise PermissionError(
            f"Přístup odepřen: uživatel nemá ověřenou kancelář (11–18) pro personu {persona_id}."
        )

    if persona_id == "3101":
        if not is_exec and not (valid_user_offices & KEY_EXEC_OFFICES):
            raise PermissionError(
                "Přístup odepřen: persona 3101 (CEO Marek Kovář) je dostupná pouze vedení nebo kancelářím 11, 14, 16, 17."
            )

    return {
        "persona": persona_id,
        "offices": sorted(valid_user_offices),
        "is_exec": is_exec,
        "employee_id": employee_id,
        "user_name": user_name,
    }


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_http_json_response(raw_resp: Any) -> dict[str, Any]:
    """Bezpečně přečte JSON ze stdlib HTTP odpovědi i z testovacího mocku."""
    if isinstance(raw_resp, dict):
        return raw_resp
    if hasattr(raw_resp, "__enter__") and hasattr(raw_resp, "__exit__"):
        with raw_resp as stream:
            raw_data = stream.read()
    elif hasattr(raw_resp, "read"):
        raw_data = raw_resp.read()
    else:
        raw_data = raw_resp

    if isinstance(raw_data, bytes):
        text = raw_data.decode("utf-8", errors="replace")
    elif isinstance(raw_data, str):
        text = raw_data
    else:
        raise RuntimeError("Neočekávaný formát odpovědi z auth_tokens API.")

    parsed = json.loads(text) if text.strip() else {}
    if not isinstance(parsed, dict):
        raise RuntimeError("Odpověď auth_tokens API není JSON objekt.")
    return parsed


def mint_ephemeral_token(
    persona: str,
    user_ctx: dict[str, Any],
    api_key: str | None = None,
    http_opener: Any = None,
) -> dict[str, Any]:
    """Vydá jednorázový krátkodobý token (`uses=1`) pro přímé WebSocket spojení prohlížeče."""
    auth_ctx = _authorize_user_for_persona(persona, user_ctx)
    persona_cfg = PERSONAS[auth_ctx["persona"]]

    key = (api_key or "").strip() or load_gemini_api_key()
    model = get_live_model()

    # Tvrdá kontrola systémového promptu proti Kanálu R ještě před odesláním
    system_instruction = persona_cfg["system_instruction"]
    enforce_kanal_r_fail_closed(system_instruction)

    now = datetime.now(timezone.utc)
    expire_time = _iso_utc(now + timedelta(minutes=15))
    new_session_expire_time = _iso_utc(now + timedelta(seconds=60))

    tools_declarations = copy.deepcopy(VOICE_TOOL_DECLARATIONS)
    request_payload: dict[str, Any] = {
        "uses": 1,
        "expireTime": expire_time,
        "newSessionExpireTime": new_session_expire_time,
        "bidiGenerateContentSetup": {
            "model": model,
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "voiceConfig": {
                        "prebuiltVoiceConfig": {
                            "voiceName": persona_cfg["voice_name"],
                        }
                    }
                },
            },
            "systemInstruction": {
                "parts": [{"text": system_instruction}],
            },
            "inputAudioTranscription": {},
            "outputAudioTranscription": {},
            "proactivity": {"proactiveAudio": True},
            "tools": [{"functionDeclarations": tools_declarations}],
        },
    }

    body_bytes = json.dumps(request_payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        AUTH_TOKENS_URL,
        data=body_bytes,
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": key,
        },
        method="POST",
    )

    opener = http_opener if http_opener is not None else urllib.request.build_opener()
    try:
        if hasattr(opener, "open") and callable(opener.open):
            raw_resp = opener.open(req, timeout=15)
        elif callable(opener):
            raw_resp = opener(req)
        else:
            raise TypeError("http_opener musí poskytovat metodu open() nebo být callable.")
        resp_data = _read_http_json_response(raw_resp)
    except urllib.error.HTTPError as exc:
        err_text = ""
        try:
            err_text = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            err_text = str(exc)
        safe_err = err_text.replace(key, "[REDACTED]") if key else err_text
        raise RuntimeError(f"Chyba auth_tokens API (HTTP {exc.code}): {safe_err}") from exc

    token_name = str(resp_data.get("name") or "").strip()
    if not token_name:
        raise RuntimeError("Odpověď auth_tokens API neobsahuje název jednorázového tokenu (`name`).")

    result: dict[str, Any] = {
        "ok": True,
        "token": token_name,
        "ws_url": BIDI_CONSTRAINED_WS_URL,
        "model": model,
        "persona": persona_cfg["id"],
        "persona_name": persona_cfg["display_name"],
        "uses": 1,
        "expires_at": expire_time,
        "new_session_expires_at": new_session_expire_time,
        "tools": tools_declarations,
        "proactive_video_enabled": True,
        "kanal_r": "FAIL_CLOSED",
    }

    serialized = json.dumps(result, ensure_ascii=False)
    if key and key in serialized:
        raise RuntimeError("Kritická bezpečnostní chyba: Gemini API klíč nesmí být součástí návratové hodnoty.")

    return result


def call_brana(payload: dict[str, Any]) -> dict[str, Any]:
    """Odešle požadavek na Unix socket `/run/pol-agent-brana/brana.sock`."""
    sock_path = os.environ.get("POLARITA_BRANA_SOCK", DEFAULT_BRANA_SOCK)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(35.0)
        s.connect(sock_path)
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
        raise RuntimeError("Prázdná odpověď z polarita-agent-brana.")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise RuntimeError("Neplatná odpověď z polarita-agent-brana.")
    return parsed


def _parse_validate_only(raw: Any) -> bool:
    if raw is None:
        return False
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        norm = raw.strip().lower()
        if norm in ("true", "1", "yes", "ano"):
            return True
        if norm in ("false", "0", "no", "ne", ""):
            return False
    raise ValueError("Parametr 'validate_only' musí být boolean (true/false).")


def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _pg_query_scalar(host: str, port: int, db: str, user: str, password: str, sql: str, timeout: float = 8.0) -> str | None:
    """Minimální pure-Python TLS + SCRAM-SHA-256 dotaz do PostgreSQL pro zápis návrhu do Decisions."""
    raw_sock = socket.create_connection((host, port), timeout=timeout)
    try:
        raw_sock.sendall(struct.pack("!II", 8, 80877103))
        if raw_sock.recv(1) != b"S":
            raise RuntimeError("PostgreSQL odmítl TLS spojení.")
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        s = ctx.wrap_socket(raw_sock, server_hostname=host)
    except Exception:
        raw_sock.close()
        raise

    def recv_exact(n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = s.recv(n - len(buf))
            if not chunk:
                raise EOFError("PostgreSQL ukončil spojení.")
            buf.extend(chunk)
        return bytes(buf)

    def read_msg() -> tuple[bytes, bytes]:
        mtype = recv_exact(1)
        (mlen,) = struct.unpack("!I", recv_exact(4))
        return mtype, recv_exact(mlen - 4)

    def send_msg(mtype: bytes, payload: bytes) -> None:
        s.sendall(mtype + struct.pack("!I", len(payload) + 4) + payload)

    try:
        startup = struct.pack("!I", 196608) + f"user\x00{user}\x00database\x00{db}\x00\x00".encode("utf-8")
        s.sendall(struct.pack("!I", len(startup) + 4) + startup)
        client_nonce = base64.b64encode(os.urandom(18)).decode("ascii")
        client_first_bare = f"n={user},r={client_nonce}"

        while True:
            mtype, body = read_msg()
            if mtype == b"R":
                (auth_type,) = struct.unpack("!I", body[:4])
                if auth_type == 0:
                    continue
                if auth_type == 10:
                    client_first = f"n,,{client_first_bare}".encode("utf-8")
                    send_msg(b"p", b"SCRAM-SHA-256\x00" + struct.pack("!I", len(client_first)) + client_first)
                elif auth_type == 11:
                    server_first = body[4:].decode("utf-8")
                    parts = dict(item.split("=", 1) for item in server_first.split(",") if "=" in item)
                    salted = hashlib.pbkdf2_hmac(
                        "sha256",
                        password.encode("utf-8"),
                        base64.b64decode(parts["s"]),
                        int(parts["i"]),
                    )
                    client_key = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
                    stored_key = hashlib.sha256(client_key).digest()
                    cf_wo_proof = f"c=biws,r={parts['r']}"
                    auth_msg = f"{client_first_bare},{server_first},{cf_wo_proof}".encode("utf-8")
                    client_sig = hmac.new(stored_key, auth_msg, hashlib.sha256).digest()
                    proof = bytes(a ^ b for a, b in zip(client_key, client_sig))
                    send_msg(b"p", f"{cf_wo_proof},p={base64.b64encode(proof).decode('ascii')}".encode("utf-8"))
                elif auth_type == 12:
                    continue
                else:
                    raise RuntimeError(f"Nepodporovaná PG autentizace: {auth_type}")
            elif mtype == b"Z":
                break
            elif mtype == b"E":
                raise RuntimeError(f"Chyba PG autentizace: {body.decode('utf-8', errors='replace')}")

        send_msg(b"Q", sql.encode("utf-8") + b"\x00")
        scalar: str | None = None
        while True:
            mtype, body = read_msg()
            if mtype == b"D":
                (ncols,) = struct.unpack("!H", body[:2])
                if ncols >= 1:
                    (col_len,) = struct.unpack("!i", body[2:6])
                    if col_len >= 0:
                        scalar = body[6 : 6 + col_len].decode("utf-8", errors="replace")
            elif mtype == b"E":
                raise RuntimeError(f"Chyba PG dotazu: {body.decode('utf-8', errors='replace')}")
            elif mtype == b"Z":
                break
        send_msg(b"X", b"")
        return scalar
    finally:
        s.close()


def _load_brana_creds() -> dict[str, Any]:
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY", "").strip()
    if cred_dir:
        bundle = Path(cred_dir) / "brana-creds"
        if bundle.is_file():
            return json.loads(bundle.read_text(encoding="utf-8"))
    plain_path = Path("/etc/polarita/agent-brana/brana-creds")
    if plain_path.is_file():
        return json.loads(plain_path.read_text(encoding="utf-8"))
    cred_enc = Path(os.environ.get("POLARITA_BRANA_CRED_PATH", DEFAULT_BRANA_CRED_PATH))
    if cred_enc.is_file():
        proc = subprocess.run(
            ["systemd-creds", "decrypt", "--name=brana-creds", str(cred_enc), "-"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return json.loads(proc.stdout)
    raise RuntimeError("Chybí konfigurace brana-creds pro předání návrhu úkolu do Decisions.")


def _submit_task_decision_to_pg(decision_payload: dict[str, Any]) -> str:
    creds = _load_brana_creds()
    host = creds.get("pg_ro_host")
    pw = creds.get("pg_ro_password")
    pid = str(decision_payload.get("requestedByPid") or "")
    uuids_by_pid = {v: k for k, v in (creds.get("agents_by_uuid") or {}).items()}
    agent_uuid = uuids_by_pid.get(pid)
    if not host or not pw or not agent_uuid:
        raise RuntimeError(f"Chybí DB konfigurace nebo UUID agenta {pid} pro založení Decisions.")
    payload_json = json.dumps(decision_payload, ensure_ascii=False)
    sql = (
        "SELECT public.brana_submit_decision("
        f"{_sql_literal(COMPANY_ID)}::uuid, "
        f"{_sql_literal(agent_uuid)}::uuid, "
        f"{_sql_literal(payload_json)}::jsonb"
        ")::text;"
    )
    approval_id = _pg_query_scalar(
        host=str(host),
        port=int(creds.get("pg_ro_port", 5432)),
        db=str(creds.get("pg_ro_db", "db_paperclip")),
        user=str(creds.get("pg_ro_user", "brana_ro")),
        password=str(pw),
        sql=sql,
    )
    if not approval_id:
        raise RuntimeError("Nepodařilo se založit návrh úkolu ve frontě Decisions.")
    return approval_id.strip()


def _error_response(
    *,
    tool_name: str,
    persona: str,
    code: str,
    error: str,
    agent_id: str | None = None,
    data: Any = None,
) -> dict[str, Any]:
    resp: dict[str, Any] = {
        "ok": False,
        "tool": tool_name,
        "persona": persona,
        "source": "polarita-agent-brana",
        "kanal_r": "FAIL_CLOSED",
        "mutated": False,
        "code": code,
        "error": error,
        "data": data,
    }
    if agent_id is not None:
        resp["agent_id"] = agent_id
    return resp


def _ok_response(
    *,
    tool_name: str,
    persona: str,
    agent_id: str,
    data: Any,
) -> dict[str, Any]:
    if isinstance(data, dict) and data.get("mutated") is True:
        return _error_response(
            tool_name=tool_name,
            persona=persona,
            agent_id=agent_id,
            code="MUTATION_FORBIDDEN",
            error="Hlasová vrstva nesmí provádět přímé mutace mimo frontu Decisions.",
        )
    return {
        "ok": True,
        "tool": tool_name,
        "persona": persona,
        "agent_id": agent_id,
        "source": "polarita-agent-brana",
        "kanal_r": "FAIL_CLOSED",
        "mutated": False,
        "data": data,
    }


def _invoke_brana_tool(
    *,
    tool_name: str,
    persona: str,
    enforced_agent_id: str,
    app: str,
    action: str,
    brana_args: dict[str, Any],
    caller: Callable[[dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    req = {
        "app": app,
        "action": action,
        "args": brana_args,
        "agent_id": enforced_agent_id,
    }
    try:
        brana_resp = caller(req)
    except Exception as exc:
        return _error_response(
            tool_name=tool_name,
            persona=persona,
            agent_id=enforced_agent_id,
            code="BRANA_UNAVAILABLE",
            error=f"Volání polarita-agent-brana selhalo: {exc}",
        )

    if not isinstance(brana_resp, dict):
        return _error_response(
            tool_name=tool_name,
            persona=persona,
            agent_id=enforced_agent_id,
            code="BRANA_INVALID_RESPONSE",
            error="Brána vrátila neplatný formát odpovědi.",
        )

    if not brana_resp.get("ok"):
        return _error_response(
            tool_name=tool_name,
            persona=persona,
            agent_id=enforced_agent_id,
            code=str(brana_resp.get("code") or "BRANA_ERROR"),
            error=str(brana_resp.get("error") or "Volání brány bylo odmítnuto."),
            data=brana_resp.get("data"),
        )

    return _ok_response(
        tool_name=tool_name,
        persona=persona,
        agent_id=enforced_agent_id,
        data=brana_resp.get("data"),
    )


def execute_voice_tool(
    persona: str,
    tool_name: str,
    arguments: dict[str, Any] | None,
    user_ctx: dict[str, Any],
    brana_caller: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    *,
    decisions_submitter: Callable[[dict[str, Any]], str] | None = None,
) -> dict[str, Any]:
    """Provede hlasem vyvolaný nástroj přes serverovou bránu s RBAC, Decisions a Kanál R = FAIL_CLOSED."""
    persona_str = str(persona or "").strip()
    tool_str = str(tool_name or "").strip()

    try:
        auth_ctx = _authorize_user_for_persona(persona_str, user_ctx)
    except ValueError as exc:
        return _error_response(
            tool_name=tool_str,
            persona=persona_str,
            code="UNKNOWN_PERSONA",
            error=str(exc),
        )
    except PermissionError as exc:
        return _error_response(
            tool_name=tool_str,
            persona=persona_str,
            code="FORBIDDEN",
            error=str(exc),
        )

    enforced_agent_id = PERSONAS[auth_ctx["persona"]]["agent_id"]
    args = dict(arguments) if isinstance(arguments, dict) else {}

    # Tvrdá kontrola Kanál R = FAIL_CLOSED na název nástroje i všechny řetězce v argumentech
    try:
        enforce_kanal_r_fail_closed(tool_str)
        _scan_arguments_for_kanal_r(args)
    except KanalRFailClosedError as exc:
        return _error_response(
            tool_name=tool_str,
            persona=auth_ctx["persona"],
            agent_id=enforced_agent_id,
            code="KANAL_R_FORBIDDEN",
            error=str(exc),
        )

    if tool_str not in _TOOL_DECL_MAP:
        return _error_response(
            tool_name=tool_str,
            persona=auth_ctx["persona"],
            agent_id=enforced_agent_id,
            code="UNKNOWN_TOOL",
            error=f"Neznámý nebo nepovolený hlasový nástroj '{tool_str}'.",
        )

    caller = brana_caller if brana_caller is not None else call_brana

    if tool_str == "hledat_spisy":
        query = str(args.get("query") or "").strip()
        if not query:
            return _error_response(
                tool_name=tool_str,
                persona=auth_ctx["persona"],
                agent_id=enforced_agent_id,
                code="VALIDATION_ERROR",
                error="Parametr 'query' je povinný.",
            )
        brana_args: dict[str, Any] = {"query": query[:120]}
        if args.get("limit") is not None:
            try:
                brana_args["limit"] = min(max(int(args["limit"]), 1), 50)
            except (TypeError, ValueError):
                return _error_response(
                    tool_name=tool_str,
                    persona=auth_ctx["persona"],
                    agent_id=enforced_agent_id,
                    code="VALIDATION_ERROR",
                    error="Parametr 'limit' musí být celé číslo.",
                )
        return _invoke_brana_tool(
            tool_name=tool_str,
            persona=auth_ctx["persona"],
            enforced_agent_id=enforced_agent_id,
            app="spisy",
            action="search_ids",
            brana_args=brana_args,
            caller=caller,
        )

    if tool_str == "detail_spisu":
        case_id = str(args.get("case_id") or "").strip().upper()
        if not CASE_ID_RE.fullmatch(case_id):
            return _error_response(
                tool_name=tool_str,
                persona=auth_ctx["persona"],
                agent_id=enforced_agent_id,
                code="VALIDATION_ERROR",
                error=f"Neplatný formát čísla spisu '{case_id}' (očekáváno POL-RRRR-NNNNN).",
            )
        return _invoke_brana_tool(
            tool_name=tool_str,
            persona=auth_ctx["persona"],
            enforced_agent_id=enforced_agent_id,
            app="spisy",
            action="get_detail",
            brana_args={
                "case_id": case_id,
                "include_stream": bool(args.get("include_stream", False)),
            },
            caller=caller,
        )

    if tool_str == "stav_revizi_a_kpi":
        return _invoke_brana_tool(
            tool_name=tool_str,
            persona=auth_ctx["persona"],
            enforced_agent_id=enforced_agent_id,
            app="lhutnik",
            action="get_kpi",
            brana_args={},
            caller=caller,
        )

    if tool_str == "seznam_zkousek":
        return _invoke_brana_tool(
            tool_name=tool_str,
            persona=auth_ctx["persona"],
            enforced_agent_id=enforced_agent_id,
            app="lhutnik",
            action="list_exams",
            brana_args={},
            caller=caller,
        )

    if tool_str == "navrhnout_zapis_spisu":
        try:
            validate_only = _parse_validate_only(args.get("validate_only"))
        except ValueError as exc:
            return _error_response(
                tool_name=tool_str,
                persona=auth_ctx["persona"],
                agent_id=enforced_agent_id,
                code="VALIDATION_ERROR",
                error=str(exc),
            )
        case_id = str(args.get("case_id") or "").strip().upper()
        zdroj = str(args.get("zdroj") or "").strip().lower()
        titulek = str(args.get("titulek") or "").strip()
        detail = str(args.get("detail") or "").strip()
        if not CASE_ID_RE.fullmatch(case_id):
            return _error_response(
                tool_name=tool_str,
                persona=auth_ctx["persona"],
                agent_id=enforced_agent_id,
                code="VALIDATION_ERROR",
                error=f"Neplatný formát čísla spisu '{case_id}' (očekáváno POL-RRRR-NNNNN).",
            )
        if zdroj not in VALID_STREAM_SOURCES:
            return _error_response(
                tool_name=tool_str,
                persona=auth_ctx["persona"],
                agent_id=enforced_agent_id,
                code="VALIDATION_ERROR",
                error=f"Neplatný zdroj '{zdroj}' (povolené: {', '.join(VALID_STREAM_SOURCES)}).",
            )
        if len(titulek) < 3 or len(titulek) > 180:
            return _error_response(
                tool_name=tool_str,
                persona=auth_ctx["persona"],
                agent_id=enforced_agent_id,
                code="VALIDATION_ERROR",
                error="Pole 'titulek' musí mít délku 3–180 znaků.",
            )
        return _invoke_brana_tool(
            tool_name=tool_str,
            persona=auth_ctx["persona"],
            enforced_agent_id=enforced_agent_id,
            app="spisy",
            action="propose_stream_note",
            brana_args={
                "case_id": case_id,
                "zdroj": zdroj,
                "titulek": titulek,
                "detail": detail[:1000],
                "validate_only": validate_only,
            },
            caller=caller,
        )

    if tool_str == "navrhnout_termin_lhutnik":
        try:
            validate_only = _parse_validate_only(args.get("validate_only"))
        except ValueError as exc:
            return _error_response(
                tool_name=tool_str,
                persona=auth_ctx["persona"],
                agent_id=enforced_agent_id,
                code="VALIDATION_ERROR",
                error=str(exc),
            )
        case_id = str(args.get("case_id") or "").strip().upper()
        datum_do = str(args.get("datum_do") or "").strip()
        poznamka = str(args.get("poznamka") or "").strip()
        return _invoke_brana_tool(
            tool_name=tool_str,
            persona=auth_ctx["persona"],
            enforced_agent_id=enforced_agent_id,
            app="lhutnik",
            action="propose_deadline_alert",
            brana_args={
                "case_id": case_id,
                "datum_do": datum_do,
                "poznamka": poznamka,
                "validate_only": validate_only,
            },
            caller=caller,
        )

    if tool_str == "navrhnout_vydej_sklad":
        try:
            validate_only = _parse_validate_only(args.get("validate_only"))
        except ValueError as exc:
            return _error_response(
                tool_name=tool_str,
                persona=auth_ctx["persona"],
                agent_id=enforced_agent_id,
                code="VALIDATION_ERROR",
                error=str(exc),
            )
        return _invoke_brana_tool(
            tool_name=tool_str,
            persona=auth_ctx["persona"],
            enforced_agent_id=enforced_agent_id,
            app="wms",
            action="propose_stock_issue",
            brana_args={
                "case_id": str(args.get("case_id") or "").strip().upper(),
                "sku": str(args.get("sku") or "").strip(),
                "quantity": args.get("quantity"),
                "unit": str(args.get("unit") or "ks").strip().lower(),
                "reason": str(args.get("reason") or "").strip(),
                "validate_only": validate_only,
            },
            caller=caller,
        )

    if tool_str == "navrhnout_ukol":
        title = str(args.get("title") or "").strip()
        if len(title) < 5:
            return _error_response(
                tool_name=tool_str,
                persona=auth_ctx["persona"],
                agent_id=enforced_agent_id,
                code="VALIDATION_ERROR",
                error="Název úkolu ('title') musí mít alespoň 5 znaků.",
            )
        try:
            validate_only = _parse_validate_only(args.get("validate_only"))
        except ValueError as exc:
            return _error_response(
                tool_name=tool_str,
                persona=auth_ctx["persona"],
                agent_id=enforced_agent_id,
                code="VALIDATION_ERROR",
                error=str(exc),
            )

        description = str(args.get("description") or "").strip()
        case_id = str(args.get("case_id") or "").strip().upper()
        priority = str(args.get("priority") or "").strip()

        if case_id:
            if not CASE_ID_RE.fullmatch(case_id):
                return _error_response(
                    tool_name=tool_str,
                    persona=auth_ctx["persona"],
                    agent_id=enforced_agent_id,
                    code="VALIDATION_ERROR",
                    error=f"Neplatný formát čísla spisu '{case_id}' (očekáváno POL-RRRR-NNNNN).",
                )
            titulek = f"[ÚKOL] {title}"[:180]
            detail_parts = []
            if priority:
                detail_parts.append(f"Priorita: {priority}")
            if description:
                detail_parts.append(description)
            if auth_ctx["employee_id"] or auth_ctx["user_name"]:
                who = " ".join(p for p in (auth_ctx["employee_id"], auth_ctx["user_name"]) if p)
                detail_parts.append(f"Zadal hlasem: {who}")
            detail = " | ".join(detail_parts)[:1000]
            return _invoke_brana_tool(
                tool_name=tool_str,
                persona=auth_ctx["persona"],
                enforced_agent_id=enforced_agent_id,
                app="spisy",
                action="propose_stream_note",
                brana_args={
                    "case_id": case_id,
                    "zdroj": "zapis",
                    "titulek": titulek,
                    "detail": detail,
                    "validate_only": validate_only,
                },
                caller=caller,
            )

        proposal = {
            "target": "decisions_task",
            "operation": "PROPOSE_TASK",
            "title": title,
            "description": description[:1000],
            "priority": priority or "P3",
            "requested_by_employee_id": auth_ctx["employee_id"] or None,
            "requested_by_name": auth_ctx["user_name"] or None,
        }
        if validate_only:
            return _ok_response(
                tool_name=tool_str,
                persona=auth_ctx["persona"],
                agent_id=enforced_agent_id,
                data={
                    "validated": True,
                    "dry_run": True,
                    "mutated": False,
                    "submitted_to_decisions": False,
                    "would_require_decisions": True,
                    "proposal": proposal,
                },
            )

        decision_payload = {
            "title": f"Hlasový návrh úkolu · {title}"[:220],
            "summary": (
                f"Hlasová persona {enforced_agent_id} navrhuje úkol '{title}'"
                + (f" (priorita {priority})" if priority else "")
                + (f": {description[:500]}" if description else ".")
            ),
            "source": "polarita-agent-brana",
            "requestedByPid": enforced_agent_id,
            "requestedByOffice": PERSONAS[auth_ctx["persona"]]["office"],
            "mutationConfirm": True,
            "proposal": proposal,
        }
        submitter = decisions_submitter if decisions_submitter is not None else _submit_task_decision_to_pg
        try:
            approval_id = submitter(decision_payload)
        except Exception as exc:
            return _error_response(
                tool_name=tool_str,
                persona=auth_ctx["persona"],
                agent_id=enforced_agent_id,
                code="DECISIONS_ERROR",
                error=f"Nepodařilo se zapsat návrh úkolu do fronty Decisions: {exc}",
            )

        return _ok_response(
            tool_name=tool_str,
            persona=auth_ctx["persona"],
            agent_id=enforced_agent_id,
            data={
                "validated": True,
                "dry_run": False,
                "mutated": False,
                "submitted_to_decisions": True,
                "approval_id": approval_id,
                "status": "pending",
                "proposal": proposal,
            },
        )

    return _error_response(
        tool_name=tool_str,
        persona=auth_ctx["persona"],
        agent_id=enforced_agent_id,
        code="UNKNOWN_TOOL",
        error=f"Neznámý nástroj '{tool_str}'.",
    )
