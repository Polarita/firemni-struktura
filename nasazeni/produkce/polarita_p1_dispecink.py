#!/usr/bin/env python3
"""Deterministický havarijní dispečink P1 pro Polarita s.r.o. (krok M-11).

Zajišťuje deterministickou stavovou logiku P1 havárií zcela mimo jazykový model
(jazykový model smí prioritu pouze zvýšit, nikdy snížit):
1. `klasifikuj_p1()` — klasifikace podle českých kmenů slov (bez diakritiky)
   do kategorií `OHROZENI_ZIVOTA_POZAR` (okamžitá instrukce `112 / 150` + P1)
   a `ELEKTRO_HAVARIE_P1` s kontextovým filtrem záporů (`negation_filter`) po
   klauzulích a akustickou urgencí výhradně nad `Kanál L` (`>= 0.85`).
   `Kanál R = FAIL_CLOSED` se nikdy nevyhodnocuje.
2. `P1EscalationOrchestrator` — deterministický eskalační řetězec
   `attended_transfer` + `DTMF 1 / 2` (primární technik `1001` pod 45 s, při
   odmítnutí `DTMF 2` nebo timeoutu okamžitá eskalace na `SUB-1007` souběžně
   s Telegram nouzovým pagerem a Odorik SMS fallbackem; pokračuje samostatně
   i po zavěšení volajícího).
3. `render_asterisk_failsafe_dialplan()` — generátor offline fail-safe
   dialplanu pro `/etc/asterisk/extensions_p1_failsafe.conf` při nedostupnosti
   cloudového API nebo `voice-agent` (`10.239.32.29:9092`) bez závislosti na ai.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Callable
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

PRIMARY_TECHNICIAN_EXT = "1001"
BACKUP_TECHNICIAN_ID = "SUB-1007"
BACKUP_TECHNICIAN_EXT = "5507"
VOICE_AGENT_HOST = "10.239.32.29"
VOICE_AGENT_PORT = 9092
VOICE_AGENT_ADDR = f"{VOICE_AGENT_HOST}:{VOICE_AGENT_PORT}"

ATTENDED_TRANSFER_SLA_SECONDS = 45.0
PRIMARY_DTMF_TIMEOUT_SECONDS = 18.0
BACKUP_DTMF_TIMEOUT_SECONDS = 18.0
ACOUSTIC_URGENCY_L_THRESHOLD = 0.85

TELEGRAM_SEND_BIN = "/usr/local/bin/polarita-telegram-posli"
ODORIK_SMS_URL = "https://www.odorik.cz/api/v1/sms"
ODORIK_CREDS_PATH = "/etc/polarita/asterisk/odorik-creds.cred"
ASTERISK_FAILSAFE_CONF_PATH = "/etc/asterisk/extensions_p1_failsafe.conf"

PRIORITY_ORDER: dict[str, int] = {
    "NORMAL": 0,
    "P3": 1,
    "P2": 2,
    "P1": 3,
}

# Klauzule se rozdělí na interpunkci i odporovací spojky (pro smíšené věty).
_CLAUSE_SPLIT_RE = re.compile(
    r"[.!?;,\n]+|\b(?:ale|avsak|nicmene|jenze|presto|ovsem|naopak)\b"
)

_NEGATION_WORDS: frozenset[str] = frozenset(
    {
        "nic",
        "nikde",
        "nikdo",
        "bez",
        "neni",
        "nejsou",
        "nebyl",
        "nebyla",
        "nebylo",
        "nebyly",
        "nebude",
        "nebudou",
        "necitim",
        "necitime",
        "nevidim",
        "nevidime",
        "neslysim",
        "neslysime",
        "nepozoruji",
        "nepozorujeme",
    }
)

_NEGATION_VERB_STEMS: tuple[str, ...] = (
    "hor",
    "jiskr",
    "kour",
    "dym",
    "smrd",
    "zkrat",
    "vybuch",
    "kopl",
    "vypad",
    "zatop",
)

# Kategorie 1: Ohrožení života nebo požár -> 112 / 150 + P1 eskalace.
_LIFE_FIRE_SIMPLE_STEMS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("hori", re.compile(r"\bhori\w*")),
    ("horel", re.compile(r"\bhorel\w*")),
    ("horici", re.compile(r"\bhoric\w*")),
    ("pozar", re.compile(r"\bpozar\w*")),
    ("plamen", re.compile(r"\bplamen\w*")),
    ("kour", re.compile(r"\bkour\w*")),
    ("dym", re.compile(r"\bdym\w*")),
    ("spalen", re.compile(r"\bspalen\w*")),
    ("kopl", re.compile(r"\bkopl\w*")),
    ("bezvedom", re.compile(r"\bbezvedom\w*")),
    ("vybuch", re.compile(r"\bvybuch\w*")),
)

# Kategorie 2: Smluvní P1 elektro havárie.
_ELEKTRO_SIMPLE_STEMS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("jiskr", re.compile(r"\bjiskr\w*")),
    ("zkrat", re.compile(r"\bzkrat\w*")),
    ("havarij", re.compile(r"\bhavari(?:j\w*|e\w*)")),
)


def normalize_czech(text: str) -> str:
    """Převede český text na malá písmena bez diakritiky a sjednotí mezery."""
    nfkd = unicodedata.normalize("NFKD", text or "")
    stripped = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", stripped.lower()).strip()


def _split_clauses(normalized_text: str) -> list[str]:
    """Rozdělí normalizovaný text na větné klauzule pro kontextovou kontrolu záporu."""
    if not normalized_text:
        return []
    clauses: list[str] = []
    for raw in _CLAUSE_SPLIT_RE.split(normalized_text):
        cleaned = re.sub(r"[^a-z0-9]+", " ", raw).strip()
        if cleaned:
            clauses.append(cleaned)
    return clauses


def _clause_has_negated_hazard_verb(clause: str) -> bool:
    """Vrátí True, pokud klauzule obsahuje přímo negované sloveso ohrožení (`nehori`, `nejiskri`...)."""
    for tok in clause.split():
        if tok.startswith("ne"):
            rest = tok[2:]
            if any(rest.startswith(stem) for stem in _NEGATION_VERB_STEMS):
                return True
    return False


def _clause_has_negation(clause: str) -> bool:
    """Vrátí True, pokud klauzule obsahuje zápor potlačující poplach."""
    tokens = clause.split()
    if not tokens:
        return False

    if "ne" in tokens:
        return True
    if re.search(r"\bnejde o\b", clause):
        return True

    for tok in tokens:
        if tok in _NEGATION_WORDS or tok.startswith("zadn"):
            return True
    return _clause_has_negated_hazard_verb(clause)


def _match_life_fire_clause(clause: str) -> list[str]:
    """Vyhledá kmeny kategorie `OHROZENI_ZIVOTA_POZAR` v jedné klauzuli."""
    hits: list[str] = []
    for stem_name, pattern in _LIFE_FIRE_SIMPLE_STEMS:
        if pattern.search(clause):
            hits.append(stem_name)

    has_proud = bool(re.search(r"\bproud\w*", clause))
    has_zasah = bool(re.search(r"\b(?:zasah\w*|zasaz\w*)", clause))
    if has_zasah and has_proud:
        hits.append("zasah proud")

    has_elektrick = bool(re.search(r"\belektrick\w*", clause))
    has_uraz = bool(re.search(r"\buraz\w*", clause))
    if has_elektrick and has_uraz:
        hits.append("elektrick+uraz")

    return hits


def _match_elektro_clause(clause: str) -> list[str]:
    """Vyhledá kmeny kategorie `ELEKTRO_HAVARIE_P1` v jedné klauzuli."""
    hits: list[str] = []
    for stem_name, pattern in _ELEKTRO_SIMPLE_STEMS:
        if pattern.search(clause):
            hits.append(stem_name)

    has_rozvadec = bool(re.search(r"\b(?:rozvadec\w*|rozvodn\w*)", clause))
    has_heat_smell = bool(re.search(r"\b(?:smrd\w*|smrad\w*|dym\w*|tepl\w*|hork\w*|prehr\w*|hor\w*)", clause))
    if has_rozvadec and has_heat_smell:
        hits.append("rozvadec+smrd/dymi/tepl/hor")

    has_vypadl = bool(re.search(r"\b(?:vypadl\w*|vypadek\w*|nejde)\b", clause))
    has_power_target = bool(re.search(r"\b(?:hlavni\w*|jistic\w*|proud\w*|elektrin\w*)", clause))
    has_whole_building = bool(
        (re.search(r"\bcel\w*", clause) and re.search(r"\b(?:dum|dom\w*|svj|objekt\w*|budov\w*)", clause))
        or re.search(r"\bsvj\b", clause)
    )
    if has_vypadl and has_power_target and has_whole_building:
        hits.append("vypadl+hlavni/jistic/proud+cel+dum/svj")

    has_pad = bool(re.search(r"\b(?:pad\w*|spadl\w*|pretrh\w*|pretrzen\w*)", clause))
    has_vodic = bool(re.search(r"\bvodic\w*", clause))
    if has_pad and has_vodic:
        hits.append("pad+vodic")

    has_obnazen = bool(re.search(r"\bobnazen\w*", clause))
    has_kabel = bool(re.search(r"\b(?:kabel\w*|vodic\w*)", clause))
    if has_obnazen and has_kabel:
        hits.append("obnazen+kabel")

    has_zatopen = bool(re.search(r"\b(?:zatopen\w*|zaplaven\w*)", clause))
    if has_zatopen and has_rozvadec:
        hits.append("zatopen+rozvadec")

    return hits


def klasifikuj_p1(text: str, *, acoustic_urgency_l: float = 0.0) -> dict[str, Any]:
    """Deterministicky klasifikuje havarijní zprávu mimo jazykový model.

    Pravidla:
    - České kmeny slov bez diakritiky pro `OHROZENI_ZIVOTA_POZAR` a `ELEKTRO_HAVARIE_P1`.
    - Kontextový `negation_filter` potlačí záporné klauzule, ale ve smíšené větě
      vyhodnotí kladnou havarijní klauzuli jako `P1`.
    - Akustická urgence výhradně nad `Kanál L` (`>= 0.85`) zvyšuje pochybnost na `P1`.
    - `Kanál R = FAIL_CLOSED` se nikdy neanalyzuje.
    """
    urgency_l = float(acoustic_urgency_l)
    if urgency_l < 0.0 or urgency_l > 1.0:
        raise ValueError(f"acoustic_urgency_l musí být v intervalu <0.0, 1.0>, obdrženo {urgency_l}.")

    normalized = normalize_czech(text)
    clauses = _split_clauses(normalized)

    life_fire_hits: list[str] = []
    elektro_hits: list[str] = []
    suppressed_clauses: list[str] = []
    positive_clauses: list[str] = []

    for clause in clauses:
        lf_clause = _match_life_fire_clause(clause)
        el_clause = _match_elektro_clause(clause)
        if not lf_clause and not el_clause:
            if _clause_has_negated_hazard_verb(clause):
                suppressed_clauses.append(clause)
            continue
        if _clause_has_negation(clause):
            suppressed_clauses.append(clause)
            continue
        positive_clauses.append(clause)
        for item in lf_clause:
            if item not in life_fire_hits:
                life_fire_hits.append(item)
        for item in el_clause:
            if item not in elektro_hits:
                elektro_hits.append(item)

    matched_categories: list[str] = []
    if life_fire_hits:
        matched_categories.append("OHROZENI_ZIVOTA_POZAR")
    if elektro_hits:
        matched_categories.append("ELEKTRO_HAVARIE_P1")

    acoustic_escalated = urgency_l >= ACOUSTIC_URGENCY_L_THRESHOLD
    if acoustic_escalated and not matched_categories:
        matched_categories.append("AKUSTICKA_URGENCE_L")

    is_p1 = bool(life_fire_hits or elektro_hits or acoustic_escalated)
    call_112_150 = bool(life_fire_hits)

    if life_fire_hits:
        primary_category: str | None = "OHROZENI_ZIVOTA_POZAR"
    elif elektro_hits:
        primary_category = "ELEKTRO_HAVARIE_P1"
    elif acoustic_escalated:
        primary_category = "AKUSTICKA_URGENCE_L"
    else:
        primary_category = None

    matched_stems = list(dict.fromkeys(life_fire_hits + elektro_hits))
    immediate_instruction = (
        "IHNED VOLEJTE 112 NEBO 150! Ohrožení života nebo požár. "
        "Současně spouštíme P1 dispečerskou eskalaci."
        if call_112_150
        else None
    )

    return {
        "is_p1": is_p1,
        "priority": "P1" if is_p1 else "NORMAL",
        "category": primary_category,
        "matched_categories": matched_categories,
        "matched_stems": matched_stems,
        "positive_clauses": positive_clauses,
        "suppressed_clauses": suppressed_clauses,
        "call_112_150": call_112_150,
        "emergency_numbers": ["112", "150"] if call_112_150 else [],
        "immediate_instruction": immediate_instruction,
        "escalate_p1": is_p1,
        "acoustic_urgency_l": urgency_l,
        "acoustic_escalated": acoustic_escalated,
        "kanal_r": "FAIL_CLOSED",
        "kanal_r_evaluated": False,
        "llm_may_lower": False,
    }


def sluc_prioritu_s_llm(det_result: dict[str, Any], llm_suggested_priority: str | None) -> dict[str, Any]:
    """Vynutí pravidlo, že jazykový model smí prioritu jen zvýšit, nikdy snížit."""
    det_priority = str(det_result.get("priority", "NORMAL")).upper()
    if det_priority not in PRIORITY_ORDER:
        det_priority = "NORMAL"

    llm_prio = (llm_suggested_priority or "NORMAL").upper()
    if llm_prio not in PRIORITY_ORDER:
        raise ValueError(f"Neplatná priorita jazykového modelu: {llm_suggested_priority!r}")

    det_rank = PRIORITY_ORDER[det_priority]
    llm_rank = PRIORITY_ORDER[llm_prio]

    merged = dict(det_result)
    if llm_rank > det_rank:
        merged["priority"] = llm_prio
        merged["is_p1"] = llm_prio == "P1"
        merged["escalate_p1"] = llm_prio == "P1"
        merged["llm_escalated"] = True
        merged["llm_downgrade_blocked"] = False
    elif llm_rank < det_rank:
        merged["priority"] = det_priority
        merged["llm_escalated"] = False
        merged["llm_downgrade_blocked"] = True
    else:
        merged["priority"] = det_priority
        merged["llm_escalated"] = False
        merged["llm_downgrade_blocked"] = False
    return merged


@dataclass
class P1Incident:
    """Datová struktura P1 havarijního hlášení pro eskalační orchestrátor."""

    incident_id: str
    caller_number: str
    address: str
    fault_type: str
    category: str = "ELEKTRO_HAVARIE_P1"
    call_112_150: bool = False
    caller_hung_up: bool = False
    note: str = ""
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    @classmethod
    def from_input(cls, raw: P1Incident | dict[str, Any]) -> P1Incident:
        if isinstance(raw, cls):
            return raw
        return cls(
            incident_id=str(raw.get("incident_id", "P1-INC-001")),
            caller_number=str(raw.get("caller_number", "")).strip(),
            address=str(raw.get("address", "Neuvedena")).strip(),
            fault_type=str(raw.get("fault_type", "Elektro havárie P1")).strip(),
            category=str(raw.get("category", "ELEKTRO_HAVARIE_P1")).strip(),
            call_112_150=bool(raw.get("call_112_150", False)),
            caller_hung_up=bool(raw.get("caller_hung_up", False)),
            note=str(raw.get("note", "")).strip(),
            created_at=str(
                raw.get("created_at") or datetime.now(timezone.utc).isoformat()
            ),
        )


def sestav_hlasove_shrnuti(incident: P1Incident | dict[str, Any]) -> str:
    """Sestaví deterministické hlasové shrnutí situace pro pohotovostního technika."""
    inc = P1Incident.from_input(incident)
    life_prefix = (
        "Upozornění: hlášeno ohrožení života nebo požár, volající byl instruován volat 112 nebo 150. "
        if inc.call_112_150
        else ""
    )
    hangup_note = (
        " Volající již zavěsil, kontaktujte jej zpětně na uvedeném čísle."
        if inc.caller_hung_up
        else ""
    )
    return (
        f"Pozor, havarijní dispečink P1 Polarita. {life_prefix}"
        f"Incident {inc.incident_id}. "
        f"Adresa: {inc.address}. "
        f"Kontakt volajícího: {inc.caller_number or 'neznámé číslo'}. "
        f"Typ poruchy: {inc.fault_type}.{hangup_note} "
        "Stiskněte 1 pro převzetí havárie, 2 pro odmítnutí."
    )


def odesli_telegram_pager(
    incident: P1Incident | dict[str, Any],
    *,
    reason: str,
    binary_path: str = TELEGRAM_SEND_BIN,
    runner: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Odešle nouzový pager přes `/usr/local/bin/polarita-telegram-posli` nebo callback."""
    inc = P1Incident.from_input(incident)
    detail_raw = (
        f"P1 {inc.incident_id} | {inc.fault_type} | Adresa: {inc.address} | "
        f"Tel: {inc.caller_number} | Důvod: {reason}"
    )
    event = {
        "uzel": "asterisk-test",
        "sluzba": "P1 havarijni dispecink",
        "stav": "CRITICAL",
        "druh": "PROBLEM",
        "detail": detail_raw[:390],
    }

    if runner is not None:
        resp = runner(event)
        return {"channel": "telegram_pager", "dispatched": True, "event": event, "response": resp}

    if not Path(binary_path).exists():
        return {
            "channel": "telegram_pager",
            "dispatched": False,
            "error": f"Binárka {binary_path} není na disku dostupná.",
            "event": event,
        }

    line = (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")
    proc = subprocess.run(
        [binary_path],
        input=line,
        capture_output=True,
        timeout=15,
        check=False,
    )
    return {
        "channel": "telegram_pager",
        "dispatched": proc.returncode == 0,
        "returncode": proc.returncode,
        "stdout": proc.stdout.decode("utf-8", errors="replace").strip(),
        "stderr": proc.stderr.decode("utf-8", errors="replace").strip(),
        "event": event,
    }


def odesli_odorik_sms(
    recipient: str,
    incident: P1Incident | dict[str, Any],
    *,
    reason: str,
    sender: str = "PolaritaP1",
    creds: dict[str, str] | None = None,
    http_post: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    creds_path: str = ODORIK_CREDS_PATH,
) -> dict[str, Any]:
    """Čistý stdlib klient pro Odorik SMS fallback (v testech injektovatelný přes callback)."""
    inc = P1Incident.from_input(incident)
    text = (
        f"POLARITA P1 {inc.incident_id}: {inc.fault_type}. "
        f"Adresa: {inc.address}. Kontakt: {inc.caller_number}. ({reason})"
    )[:160]

    payload = {
        "recipient": recipient,
        "message": text,
        "sender": sender,
        "incident_id": inc.incident_id,
    }

    if http_post is not None:
        resp = http_post(payload)
        return {"channel": "odorik_sms", "dispatched": True, "recipient": recipient, "response": resp}

    resolved_creds = dict(creds or {})
    if not resolved_creds and Path(creds_path).exists():
        proc = subprocess.run(
            ["systemd-creds", "decrypt", "--name=odorik-creds", creds_path, "-"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            resolved_creds = json.loads(proc.stdout)

    user = resolved_creds.get("api_user") or resolved_creds.get("user") or ""
    password = resolved_creds.get("api_password") or resolved_creds.get("password") or ""
    if not user or not password:
        return {
            "channel": "odorik_sms",
            "dispatched": False,
            "recipient": recipient,
            "error": "Chybí Odorik API přihlašovací údaje (v testu injektuj http_post).",
        }

    form_bytes = urllib.parse.urlencode(
        {
            "user": user,
            "password": password,
            "recipient": recipient,
            "message": text,
            "sender": sender,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        ODORIK_SMS_URL,
        data=form_bytes,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as reply:
            body = reply.read(1024).decode("utf-8", errors="replace").strip()
            return {
                "channel": "odorik_sms",
                "dispatched": 200 <= reply.status < 300 and not body.startswith("error"),
                "status_code": reply.status,
                "body": body,
                "recipient": recipient,
            }
    except (urllib.error.URLError, OSError) as exc:
        return {
            "channel": "odorik_sms",
            "dispatched": False,
            "recipient": recipient,
            "error": str(exc),
        }


class P1EscalationOrchestrator:
    """Deterministický eskalační řetězec `attended_transfer` + `DTMF 1 / 2`."""

    def __init__(
        self,
        *,
        primary_ext: str = PRIMARY_TECHNICIAN_EXT,
        backup_id: str = BACKUP_TECHNICIAN_ID,
        backup_ext: str = BACKUP_TECHNICIAN_EXT,
        backup_sms_number: str = "+420777001007",
        primary_timeout_s: float = PRIMARY_DTMF_TIMEOUT_SECONDS,
        backup_timeout_s: float = BACKUP_DTMF_TIMEOUT_SECONDS,
        sla_limit_s: float = ATTENDED_TRANSFER_SLA_SECONDS,
        transfer_fn: Callable[[str, str, P1Incident, float], dict[str, Any]] | None = None,
        telegram_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        sms_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.primary_ext = primary_ext
        self.backup_id = backup_id
        self.backup_ext = backup_ext
        self.backup_sms_number = backup_sms_number
        self.primary_timeout_s = primary_timeout_s
        self.backup_timeout_s = backup_timeout_s
        self.sla_limit_s = sla_limit_s
        self._transfer_fn = transfer_fn or self._default_attended_transfer
        self._telegram_fn = telegram_fn
        self._sms_fn = sms_fn
        self._clock_fn = clock_fn

    @staticmethod
    def _default_attended_transfer(
        target: str,
        voice_summary: str,
        incident: P1Incident,
        timeout_s: float,
    ) -> dict[str, Any]:
        """Výchozí deterministická simulace `attended_transfer` bez aktivní ústředny."""
        _ = (voice_summary, incident, timeout_s)
        if target == PRIMARY_TECHNICIAN_EXT:
            return {
                "target": target,
                "mode": "attended_transfer",
                "answered": True,
                "dtmf": "1",
                "bridged": not incident.caller_hung_up,
                "elapsed_s": 6.5,
                "reason": "DTMF_1_ACCEPTED",
            }
        return {
            "target": target,
            "mode": "attended_transfer",
            "answered": True,
            "dtmf": "1",
            "bridged": not incident.caller_hung_up,
            "elapsed_s": 8.0,
            "reason": "DTMF_1_ACCEPTED_BACKUP",
        }

    def _run_transfer_attempt(
        self,
        target: str,
        voice_summary: str,
        incident: P1Incident,
        timeout_s: float,
    ) -> dict[str, Any]:
        t0 = self._clock_fn()
        raw = self._transfer_fn(target, voice_summary, incident, timeout_s)
        wall_elapsed = max(0.0, self._clock_fn() - t0)
        dtmf = raw.get("dtmf")
        dtmf_str = str(dtmf).strip() if dtmf is not None else None
        answered = bool(raw.get("answered", dtmf_str in {"1", "2"}))
        reported_elapsed = float(raw.get("elapsed_s", wall_elapsed))
        elapsed_s = max(wall_elapsed, reported_elapsed)

        if dtmf_str == "1":
            outcome = "ACCEPTED"
            bridged = not incident.caller_hung_up and bool(raw.get("bridged", True))
        elif dtmf_str == "2":
            outcome = "REJECTED"
            bridged = False
        else:
            outcome = "NO_ANSWER"
            bridged = False

        return {
            "target": target,
            "mode": "attended_transfer",
            "answered": answered,
            "dtmf": dtmf_str,
            "outcome": outcome,
            "bridged": bridged,
            "elapsed_s": round(elapsed_s, 3),
            "reason": str(raw.get("reason") or outcome),
        }

    def eskaluj(
        self,
        incident_input: P1Incident | dict[str, Any],
        *,
        caller_hung_up: bool | None = None,
    ) -> dict[str, Any]:
        """Spustí deterministický eskalační řetězec P1 (`1001` -> `SUB-1007` + pager + SMS)."""
        incident = P1Incident.from_input(incident_input)
        if caller_hung_up is not None:
            incident.caller_hung_up = bool(caller_hung_up)
        if incident.caller_hung_up and not incident.caller_number:
            raise ValueError(
                "Volající zavěsil, ale chybí caller_number z ústředny pro zpětnou eskalaci."
            )

        voice_summary = sestav_hlasove_shrnuti(incident)
        attempts: list[dict[str, Any]] = []

        primary_attempt = self._run_transfer_attempt(
            self.primary_ext,
            voice_summary,
            incident,
            self.primary_timeout_s,
        )
        attempts.append(primary_attempt)

        if primary_attempt["outcome"] == "ACCEPTED":
            total_s = round(primary_attempt["elapsed_s"], 3)
            return {
                "status": "ACCEPTED",
                "accepted_by": self.primary_ext,
                "primary_outcome": primary_attempt["outcome"],
                "escalated_to_backup": False,
                "backup_target": None,
                "calls_bridged": primary_attempt["bridged"],
                "autonomous_callback_mode": incident.caller_hung_up,
                "escalation_continued_after_hangup": incident.caller_hung_up,
                "caller_hung_up": incident.caller_hung_up,
                "caller_number": incident.caller_number,
                "incident_id": incident.incident_id,
                "voice_summary": voice_summary,
                "attempts": attempts,
                "telegram_pager": {"channel": "telegram_pager", "dispatched": False},
                "odorik_sms": {"channel": "odorik_sms", "dispatched": False},
                "elapsed_s": total_s,
                "within_45s_sla": total_s < self.sla_limit_s,
                "kanal_r": "FAIL_CLOSED",
            }

        escalation_reason = (
            f"Primární technik {self.primary_ext}: {primary_attempt['outcome']}"
        )

        # Souběžné spuštění záložního technika SUB-1007, Telegram pageru a Odorik SMS fallbacku.
        with ThreadPoolExecutor(max_workers=3) as pool:
            fut_backup = pool.submit(
                self._run_transfer_attempt,
                self.backup_id,
                voice_summary,
                incident,
                self.backup_timeout_s,
            )
            fut_telegram = pool.submit(
                odesli_telegram_pager,
                incident,
                reason=escalation_reason,
                runner=self._telegram_fn,
            )
            fut_sms = pool.submit(
                odesli_odorik_sms,
                self.backup_sms_number,
                incident,
                reason=escalation_reason,
                http_post=self._sms_fn,
            )
            backup_attempt = fut_backup.result()
            telegram_res = fut_telegram.result()
            sms_res = fut_sms.result()

        attempts.append(backup_attempt)
        total_s = round(primary_attempt["elapsed_s"] + backup_attempt["elapsed_s"], 3)

        if backup_attempt["outcome"] == "ACCEPTED":
            final_status = "ACCEPTED_BACKUP"
            accepted_by: str | None = self.backup_id
        else:
            final_status = "ESCALATED_PAGER_SMS"
            accepted_by = None

        return {
            "status": final_status,
            "accepted_by": accepted_by,
            "primary_outcome": primary_attempt["outcome"],
            "backup_outcome": backup_attempt["outcome"],
            "escalated_to_backup": True,
            "backup_target": self.backup_id,
            "calls_bridged": backup_attempt["bridged"],
            "autonomous_callback_mode": incident.caller_hung_up,
            "escalation_continued_after_hangup": incident.caller_hung_up,
            "caller_hung_up": incident.caller_hung_up,
            "caller_number": incident.caller_number,
            "incident_id": incident.incident_id,
            "voice_summary": voice_summary,
            "attempts": attempts,
            "telegram_pager": telegram_res,
            "odorik_sms": sms_res,
            "elapsed_s": total_s,
            "within_45s_sla": total_s < self.sla_limit_s,
            "kanal_r": "FAIL_CLOSED",
        }


def render_asterisk_failsafe_dialplan(
    *,
    voice_agent_addr: str = VOICE_AGENT_ADDR,
    primary_ext: str = PRIMARY_TECHNICIAN_EXT,
    backup_ext: str = BACKUP_TECHNICIAN_EXT,
    backup_id: str = BACKUP_TECHNICIAN_ID,
) -> str:
    """Vygeneruje `/etc/asterisk/extensions_p1_failsafe.conf` s offline fail-safe větví.

    Při výpadku cloudového API nebo nedostupnosti `voice-agent` (`10.239.32.29:9092`)
    Asterisk deterministicky bez závislosti na ai přehraje lokální hlášku a okamžitě
    přepojí na pohotovostní číslo (`1001` -> záložní `SUB-1007`).
    """
    return f"""; =============================================================================
; POLARITA s.r.o. — DETERMINISTICKY P1 HAVARIJNI DISPECINK & OFFLINE FAIL-SAFE
; Soubor: {ASTERISK_FAILSAFE_CONF_PATH}
; Bez zavislosti na ai pri vypadku cloudoveho API nebo voice-agent ({voice_agent_addr})
; =============================================================================

[p1-dispecink]
; Linka 9900 (pohotovost 24/7) i prichozi servisni linka 217217315
exten => 9900,1,NoOp(P1 DISPECINK: prichozi hovor od ${{CALLERID(all)}})
 same => n,Set(P1_REC=/var/spool/asterisk/monitor/p1-${{STRFTIME(${{EPOCH}},,%Y%m%d-%H%M%S)}}-${{UNIQUEID}})
 same => n,MixMonitor(${{P1_REC}}.wav,b r(${{P1_REC}}-in.wav) t(${{P1_REC}}-out.wav))
 same => n,Answer()
 same => n,Set(P1_CALL_UUID=${{UNIQUEID}})
 same => n,Set(TIMEOUT(absolute)=1800)
 ; Pokus o predani do voice-agent AudioSocket ({voice_agent_addr}); pri selhani ihned offline fail-safe
 same => n,TryExec(AudioSocket(${{P1_CALL_UUID}},{voice_agent_addr}))
 same => n,NoOp(voice-agent nedostupny nebo ukoncen se stavem ${{TRYSTATUS}} / ${{AUDIOSOCKET_STATUS}})
 same => n,GotoIf($["${{P1_DISPATCH_DONE}}" = "1"]?p1-konec,s,1)
 same => n,Goto(p1-offline-failsafe,s,1)

[p1-offline-failsafe]
; Deterministicky offline fail-safe bez jakekoli zavislosti na ai a cloudu
exten => s,1,NoOp(P1 OFFLINE FAIL-SAFE: prime prepojeni pohotovosti bez ai)
 same => n,Playback(polarita/p1-offline-nouzove-prepojeni)
 same => n,NoOp(Zkouska primarni pohotovosti {primary_ext} s DTMF potvrzenim)
 same => n,Dial(PJSIP/{primary_ext},20,tTU(p1-dtmf-potvrzeni))
 same => n,NoOp(Primarni {primary_ext} nedostupny nebo odmitl: ${{DIALSTATUS}}, eskalace na {backup_id})
 same => n,Dial(PJSIP/{backup_ext},25,tT)
 same => n,GotoIf($["${{DIALSTATUS}}" = "ANSWER"]?p1-konec,s,1)
 same => n,VoiceMail(9014@polarita,u)
 same => n,Hangup()

[p1-dtmf-potvrzeni]
exten => s,1,NoOp(Overeni prevzeti P1 havarie technikem pres DTMF 1/2)
 same => n,Read(P1_DTMF,polarita/p1-stisknete-1-nebo-2,1,,1,10)
 same => n,GotoIf($["${{P1_DTMF}}" = "1"]?prijato)
 same => n,Set(GOSUB_RESULT=ABORT)
 same => n,Return()
 same => n(prijato),Set(P1_DISPATCH_DONE=1)
 same => n,Return()

[p1-konec]
exten => s,1,Hangup()
"""


def simulate_offline_failsafe(
    *,
    voice_agent_reachable: bool = False,
    cloud_api_reachable: bool = False,
    primary_answers: bool = False,
    backup_answers: bool = True,
) -> dict[str, Any]:
    """Simuluje offline fail-safe chování ústředny při výpadku cloudu / `AudioSocket`."""
    dialplan = render_asterisk_failsafe_dialplan()
    if voice_agent_reachable and cloud_api_reachable:
        route = "AUDIOSOCKET_VOICE_AGENT"
        routed_target = VOICE_AGENT_ADDR
    else:
        route = "OFFLINE_FAILSAFE_NO_AI"
        routed_target = PRIMARY_TECHNICIAN_EXT if primary_answers else BACKUP_TECHNICIAN_ID

    return {
        "mode": "offline_failsafe_simulation",
        "voice_agent_addr": VOICE_AGENT_ADDR,
        "voice_agent_reachable": voice_agent_reachable,
        "cloud_api_reachable": cloud_api_reachable,
        "ai_dependency": False,
        "route": route,
        "local_announcement": "polarita/p1-offline-nouzove-prepojeni",
        "primary_target": PRIMARY_TECHNICIAN_EXT,
        "backup_target": BACKUP_TECHNICIAN_ID if not primary_answers and backup_answers else None,
        "routed_target": routed_target,
        "dialplan_path": ASTERISK_FAILSAFE_CONF_PATH,
        "dialplan_lines": len(dialplan.splitlines()),
        "dialplan_preview": dialplan,
        "kanal_r": "FAIL_CLOSED",
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Polarita M-11: Deterministický havarijní dispečink P1 a offline fail-safe."
    )
    parser.add_argument(
        "--simulate-p1",
        action="store_true",
        help="Spustí deterministickou P1 klasifikaci a eskalační řetězec.",
    )
    parser.add_argument(
        "--simulate-offline-failsafe",
        action="store_true",
        help="Simuluje Asterisk offline fail-safe při výpadku voice-agent / cloudu.",
    )
    parser.add_argument(
        "--text",
        default="Silně jiskří hlavní rozvaděč v suterénu",
        help="Vstupní přepis hovoru pro --simulate-p1.",
    )
    parser.add_argument(
        "--acoustic-urgency-l",
        type=float,
        default=0.0,
        help="Akustická urgence výhradně z Kanálu L <0.0, 1.0>.",
    )
    parser.add_argument(
        "--dtmf-primary",
        choices=("1", "2", "timeout"),
        default="1",
        help="Simulovaná odpověď primárního technika 1001.",
    )
    parser.add_argument(
        "--dtmf-backup",
        choices=("1", "2", "timeout"),
        default="1",
        help="Simulovaná odpověď záložního technika SUB-1007.",
    )
    parser.add_argument(
        "--caller-hung-up",
        action="store_true",
        help="Simuluje situaci, kdy volající zavěsí ihned po nahlášení P1.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Vypíše výstup ve formátu JSON.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if not args.simulate_p1 and not args.simulate_offline_failsafe:
        args.simulate_p1 = True

    output: dict[str, Any] = {}

    if args.simulate_p1:
        classification = klasifikuj_p1(
            args.text,
            acoustic_urgency_l=args.acoustic_urgency_l,
        )
        escalation: dict[str, Any] | None = None
        if classification["is_p1"]:
            def sim_transfer(
                target: str,
                _summary: str,
                incident: P1Incident,
                _timeout_s: float,
            ) -> dict[str, Any]:
                choice = args.dtmf_primary if target == PRIMARY_TECHNICIAN_EXT else args.dtmf_backup
                if choice == "timeout":
                    return {"answered": False, "dtmf": None, "elapsed_s": 18.0, "reason": "TIMEOUT"}
                return {
                    "answered": True,
                    "dtmf": choice,
                    "bridged": choice == "1" and not incident.caller_hung_up,
                    "elapsed_s": 6.0 if target == PRIMARY_TECHNICIAN_EXT else 7.5,
                    "reason": f"DTMF_{choice}",
                }

            orchestrator = P1EscalationOrchestrator(
                transfer_fn=sim_transfer,
                telegram_fn=lambda event: {"ok": True, "simulated": True, "uzel": event["uzel"]},
                sms_fn=lambda payload: {"ok": True, "simulated": True, "recipient": payload["recipient"]},
            )
            inc = P1Incident(
                incident_id="P1-SIM-001",
                caller_number="+420602111222",
                address="Technická 12, Praha 6",
                fault_type=args.text,
                category=classification["category"] or "ELEKTRO_HAVARIE_P1",
                call_112_150=classification["call_112_150"],
                caller_hung_up=args.caller_hung_up,
            )
            escalation = orchestrator.eskaluj(inc)
        output["p1_simulation"] = {
            "classification": classification,
            "escalation": escalation,
        }

    if args.simulate_offline_failsafe:
        output["offline_failsafe"] = simulate_offline_failsafe(
            voice_agent_reachable=False,
            cloud_api_reachable=False,
        )

    if args.json:
        print(json.dumps(output, ensure_ascii=False, indent=2))
    else:
        for key, val in output.items():
            print(f"=== {key} ===")
            print(json.dumps(val, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
