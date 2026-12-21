#!/usr/bin/env python3
"""Automatický démon FECT 3D pro krok M-04 na hostiteli polarita-hq.

Zajišťuje:
1. Tvrdý zámek `Kanál R = FAIL_CLOSED` (`enforce_kanal_r_fail_closed`):
   odmítá jakýkoli pokus o emoční, psychologickou, stresovou nebo tónovou
   analýzu zaměstnanců.
2. Obálku `Spoken CaMeL` (`wrap_spoken_camel`):
   externí promluvy (`channel == "in"`, `VOLAJÍCÍ`) balí do
   `<untrusted_inbound_comm timestamp="#t=MM:SS">...</untrusted_inbound_comm>`
   s escapováním vnořených uzavíracích tagů; interní promluvy
   (`channel == "out"`, `PRACOVNÍK`) označuje jako interní promluvu.
3. Deterministické třídění do 8 kategorií kanceláře `3602 Anna Sedláčková`.
4. Strukturovaný výpis FECT 3D (`F`, `E`, `C`, `T`) s povinnými přímými
   citacemi `#t=MM:SS` a detekcí `LEGAL_HOLD`.
5. Přepis párů `*-in.wav` / `*-out.wav` přes air-gap kontejner
   `sandbox-airgap` (NVIDIA Parakeet), zápis do 360° Streamu (`/api/spisy/.../stream`)
   a notifikaci do Zulipu přes `brana.sock` pod identitou `3101`.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import http.client
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import time
import unicodedata
from typing import Any
import urllib.parse

DEFAULT_SPOOL_DIR = Path(os.environ.get("POLARITA_VOICE_SPOOL", "/srv/polarita/data/voice-spool"))
DEFAULT_AIRGAP_SPOOL_DIR = Path(os.environ.get("POLARITA_AIRGAP_SPOOL", "/var/spool/voice-in"))
DEFAULT_TRANSCRIPTS_DIR = Path(os.environ.get("POLARITA_VOICE_TRANSCRIPTS", "/srv/polarita/data/voice-transcripts"))
DEFAULT_METADATA_SOCK = Path(os.environ.get("POLARITA_METADATA_SOCK", "/srv/polarita/infra/metadata-test/api.sock"))
DEFAULT_BRANA_SOCK = Path(os.environ.get("POLARITA_BRANA_SOCK", "/run/pol-agent-brana/brana.sock"))
DEFAULT_AIRGAP_VM = os.environ.get("POLARITA_AIRGAP_VM", "sandbox-airgap")
PARAKEET_PYTHON = "/opt/parakeet-venv/bin/python"
PARAKEET_SCRIPT = "/opt/polarita-parakeet/parakeet_airgap_transcribe.py"

CASE_ID_SEARCH_RE = re.compile(r"\bPOL-[0-9]{4}-[0-9]{5}\b", re.IGNORECASE)
CASE_ID_EXACT_RE = re.compile(r"^POL-[0-9]{4}-[0-9]{5}$")
TIMESTAMP_ANCHOR_RE = re.compile(r"^#t=\d{2,}:\d{2}$")
UNTRUSTED_CLOSE_RE = re.compile(r"<\s*/\s*untrusted_inbound_comm[^>]*>", re.IGNORECASE)
UNTRUSTED_OPEN_RE = re.compile(r"<\s*untrusted_inbound_comm\b[^>]*>", re.IGNORECASE)

KANAL_R_NEGATION_RE = re.compile(
    r"\b(?:zakaz\w*|nikdy|nesmi\w*|bez|neanalyzuj\w*|nehodnot\w*|nezjistuj\w*|neposuzuj\w*|nesleduj\w*"
    r"|never|forbid\w*|prohibit\w*|do not|dont|without|no)\b"
)

KANAL_R_FORBIDDEN_SUBSTRINGS = (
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
)

KANAL_R_FORBIDDEN_REGEXES = (
    re.compile(r"\bstres(?:u|em|y)?\b"),
    re.compile(r"\bstress\b"),
    re.compile(r"\bmood\b"),
    re.compile(r"\baffect\b"),
    re.compile(r"\btone\b"),
    re.compile(r"\bton(?:u|em|y|ech|um)?\b"),
)

CATEGORY_SPECS: tuple[dict[str, Any], ...] = (
    {
        "category": "havarie_p1",
        "priority": "P1",
        "target_stream": "14-elektro-a-zakazky",
        "recommended_owner": "3405",
        "keywords": (
            "havari",
            "zkrat",
            "jiskr",
            "vypadek proudu",
            "vypadl proud",
            "nejde proud",
            "bez proudu",
            "pozar rozvadece",
            "pozar",
            "hori rozvadec",
            "probiji",
            "zasah proudem",
        ),
    },
    {
        "category": "pravni_isds",
        "priority": "P2",
        "target_stream": "15-pravo-a-normy",
        "recommended_owner": "3501",
        "keywords": (
            "smlouv",
            "reklamac",
            "zalob",
            "urad",
            "datova schranka",
            "datove schranky",
            "datovou schrankou",
            "datovk",
            "isds",
            "inspekc",
            "pokut",
            "pravni",
            "advokat",
            "soud",
        ),
    },
    {
        "category": "revize",
        "priority": "P3",
        "target_stream": "14-elektro-a-zakazky",
        "recommended_owner": "3405",
        "keywords": (
            "reviz",
            "revizni zprav",
            "mereni",
            "lhut",
            "hromosvod",
        ),
    },
    {
        "category": "rozvadec_vyroba",
        "priority": "P3",
        "target_stream": "14-elektro-a-zakazky",
        "recommended_owner": "3401",
        "keywords": (
            "rozvadec",
            "kusova zkousk",
            "kusovou zkousk",
            "kusove zkousk",
            "vyrobni pas",
            "jistic",
            "proudovy chranic",
        ),
    },
    {
        "category": "akademie_skoleni",
        "priority": "P3",
        "target_stream": "14-elektro-a-zakazky",
        "recommended_owner": "3404",
        "keywords": (
            "skoleni",
            "zkousk",
            "prezkouseni",
            "certifikat",
            "osvedceni",
            "akademi",
        ),
    },
    {
        "category": "fakturace",
        "priority": "P3",
        "target_stream": "16-finance-a-kancelar",
        "recommended_owner": "3602",
        "keywords": (
            "faktur",
            "splatnost",
            "platb",
            "dobropis",
            "ucetni",
            "uhrada",
            "uhrazen",
        ),
    },
    {
        "category": "objednavka_eshop",
        "priority": "P3",
        "target_stream": "13-eshop-a-nakup",
        "recommended_owner": "3301",
        "keywords": (
            "objednav",
            "e-shop",
            "eshop",
            "dodavk",
            "sklad",
            "material",
            "expedic",
        ),
    },
)

DEFAULT_CATEGORY_SPEC: dict[str, Any] = {
    "category": "obecny_dotaz",
    "priority": "P3",
    "target_stream": "16-finance-a-kancelar",
    "recommended_owner": "3602",
}

LEGAL_HOLD_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("havari", "havarie"),
    ("zkrat", "havarie_zkrat"),
    ("jiskr", "havarie_jiskreni"),
    ("pozar", "havarie_pozar"),
    ("reklamac", "reklamace"),
    ("spor", "pravni_spor"),
    ("zalob", "pravni_zaloba"),
    ("soud", "soudni_rizeni"),
    ("advokat", "pravni_zastoupeni"),
    ("uraz", "pracovni_ci_verejny_uraz"),
    ("zranen", "zraneni"),
    ("inspekc", "kontrola_inspekce"),
    ("ticr", "kontrola_ticr"),
    ("suip", "kontrola_suip"),
    ("polici", "policie"),
    ("skod", "nahlasena_skoda"),
    ("pokut", "sankce_pokuta"),
)


class KanalRFailClosedError(PermissionError):
    """Vyhozeno při porušení zákazu emoční/psychologické/tónové analýzy (Kanál R = FAIL_CLOSED)."""


def _strip_accents_lower(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch)).lower()


def normalize_text(text: str) -> str:
    """Normalizuje český text (odstraní diakritiku a interpunkci) pro deterministické porovnání."""
    stripped = _strip_accents_lower(text)
    cleaned = re.sub(r"[^a-z0-9]+", " ", stripped).strip()
    return re.sub(r"\s+", " ", cleaned)


def enforce_kanal_r_fail_closed(instructions: str | None) -> None:
    """Tvrdý zámek Kanál R = FAIL_CLOSED.

    Odmítne jakýkoli pokus o emoční, psychologickou, stresovou nebo tónovou
    analýzu zaměstnanců (česká i anglická klíčová slova v klauzuli bez negace).
    """
    if not instructions or not instructions.strip():
        return

    raw_instr = _strip_accents_lower(instructions)
    for raw_clause in re.split(r"[.!?\n;]+", raw_instr):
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
        if matched_term is not None:
            if not KANAL_R_NEGATION_RE.search(clause):
                raise KanalRFailClosedError(
                    f"Kanál R = FAIL_CLOSED: zakázána emoční/psychologická/stresová/tónová analýza (`{matched_term}`)."
                )


def _segment_channel(seg: dict[str, Any]) -> str:
    ch = str(seg.get("channel") or "").strip().lower()
    if ch in ("in", "out"):
        return ch
    speaker = _strip_accents_lower(str(seg.get("speaker") or "")).strip()
    if speaker in ("pracovnik", "staff", "agent", "out"):
        return "out"
    return "in"


def _segment_speaker_label(channel: str) -> str:
    return "PRACOVNÍK" if channel == "out" else "VOLAJÍCÍ"


def _segment_text(seg: dict[str, Any]) -> str:
    return str(seg.get("text") or seg.get("transcript") or seg.get("utterance") or "").strip()


def format_timestamp_anchor(seg: dict[str, Any]) -> str:
    """Vrátí časovou kotvu ve tvaru `#t=MM:SS`."""
    raw_ts = seg.get("timestamp") or seg.get("click_anchor")
    if isinstance(raw_ts, str):
        ts = raw_ts.strip()
        if TIMESTAMP_ANCHOR_RE.fullmatch(ts):
            return ts
        if re.fullmatch(r"\d{2,}:\d{2}", ts):
            return f"#t={ts}"
    for key in ("start", "start_sec", "start_s", "t_start", "offset_sec"):
        if seg.get(key) is not None:
            try:
                total = max(0, int(float(seg[key])))
                return f"#t={total // 60:02d}:{total % 60:02d}"
            except (TypeError, ValueError):
                pass
    return "#t=00:00"


def _escape_untrusted_text(text: str) -> str:
    cleaned = UNTRUSTED_CLOSE_RE.sub("[/untrusted_inbound_comm]", text)
    cleaned = UNTRUSTED_OPEN_RE.sub("[untrusted_inbound_comm]", cleaned)
    return cleaned


def wrap_spoken_camel(segments: list[dict[str, Any]]) -> str:
    """Obálka Spoken CaMeL pro segmenty hovoru.

    - `channel == "in"` (`VOLAJÍCÍ`) obalí tagy
      `<untrusted_inbound_comm timestamp="#t=MM:SS">...</untrusted_inbound_comm>`
      s escapováním vnořených tagů.
    - `channel == "out"` (`PRACOVNÍK`) označí jako interní promluvu.
    """
    lines: list[str] = []
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        text = _segment_text(seg)
        if not text:
            continue
        channel = _segment_channel(seg)
        ts = format_timestamp_anchor(seg)
        if channel == "in":
            safe_text = _escape_untrusted_text(text)
            lines.append(
                f'VOLAJÍCÍ: <untrusted_inbound_comm timestamp="{ts}">{safe_text}</untrusted_inbound_comm>'
            )
        else:
            lines.append(f"PRACOVNÍK (interní promluva {ts}): {text}")
    return "\n".join(lines)


def _segments_to_norm_text(segments: list[dict[str, Any]] | str) -> str:
    if isinstance(segments, str):
        return normalize_text(segments)
    parts = [_segment_text(seg) for seg in segments if isinstance(seg, dict)]
    return normalize_text(" ".join(p for p in parts if p))


def _keyword_matches(norm_text: str, keyword_norm: str) -> bool:
    if " " in keyword_norm or "-" in keyword_norm:
        return keyword_norm in norm_text
    if keyword_norm in ("isds", "urad", "soud", "zkrat", "sklad", "lhut"):
        return bool(re.search(rf"\b{re.escape(keyword_norm)}\w*\b", norm_text))
    return keyword_norm in norm_text


def classify_call_category(segments: list[dict[str, Any]] | str) -> dict[str, Any]:
    """Deterministicky roztřídí hovor do jedné z 8 kategorií pro `3602 Anna Sedláčková`."""
    norm_text = _segments_to_norm_text(segments)
    if not norm_text:
        return {**DEFAULT_CATEGORY_SPEC, "matched_keywords": []}

    # Odstraníme složené spojení „kusová zkouška“, aby nespouštělo kategorii akademie_skoleni.
    text_for_match: dict[str, str] = {}
    cleaned_for_academy = re.sub(r"\bkusov\w*\s+zkousk\w*\b", " ", norm_text)
    for spec in CATEGORY_SPECS:
        cat = spec["category"]
        text_for_match[cat] = cleaned_for_academy if cat == "akademie_skoleni" else norm_text

    matches_by_cat: dict[str, list[str]] = {}
    for spec in CATEGORY_SPECS:
        cat = spec["category"]
        haystack = text_for_match[cat]
        hits = [kw for kw in spec["keywords"] if _keyword_matches(haystack, normalize_text(kw))]
        if hits:
            matches_by_cat[cat] = hits

    # Havárie P1 má vždy absolutní přednost před ostatními kategoriemi.
    if "havarie_p1" in matches_by_cat:
        spec = CATEGORY_SPECS[0]
        return {
            "category": spec["category"],
            "priority": spec["priority"],
            "target_stream": spec["target_stream"],
            "recommended_owner": spec["recommended_owner"],
            "matched_keywords": matches_by_cat["havarie_p1"],
        }

    best_spec: dict[str, Any] | None = None
    best_hits: list[str] = []
    for spec in CATEGORY_SPECS[1:]:
        hits = matches_by_cat.get(spec["category"])
        if hits and len(hits) > len(best_hits):
            best_spec = spec
            best_hits = hits

    if best_spec is None:
        return {**DEFAULT_CATEGORY_SPEC, "matched_keywords": []}

    return {
        "category": best_spec["category"],
        "priority": best_spec["priority"],
        "target_stream": best_spec["target_stream"],
        "recommended_owner": best_spec["recommended_owner"],
        "matched_keywords": best_hits,
    }


def _detect_case_id(segments: list[dict[str, Any]], explicit_case_id: str | None) -> str | None:
    if explicit_case_id and explicit_case_id.strip():
        candidate = explicit_case_id.strip().upper()
        if not CASE_ID_EXACT_RE.fullmatch(candidate):
            raise ValueError(f"Neplatný formát case_id '{explicit_case_id}' (očekáváno POL-RRRR-NNNNN).")
        return candidate
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        m = CASE_ID_SEARCH_RE.search(_segment_text(seg))
        if m:
            return m.group(0).upper()
    return None


def _detect_legal_hold(category: str, norm_text: str) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    if category == "havarie_p1":
        reasons.append("kategorie:havarie_p1")
    if category == "pravni_isds":
        reasons.append("kategorie:pravni_isds")
    for kw, reason in LEGAL_HOLD_KEYWORDS:
        if _keyword_matches(norm_text, kw) and reason not in reasons:
            reasons.append(reason)
    return bool(reasons), reasons


def _build_executive_tasks(
    category_info: dict[str, Any],
    case_id: str | None,
    legal_hold: bool,
) -> list[dict[str, Any]]:
    cat = category_info["category"]
    owner = category_info["recommended_owner"]
    prio = category_info["priority"]

    primary_by_cat = {
        "havarie_p1": ("proverit_havarii_p1", "Prověřit havárii P1 a eskalovat pohotovostnímu technikovi"),
        "revize": ("zalozit_revizni_termin", "Založit nebo ověřit revizní termín a měření"),
        "rozvadec_vyroba": ("proverit_vyrobu_rozvadece", "Prověřit výrobu rozváděče, výrobní pas a kusovou zkoušku"),
        "akademie_skoleni": ("zapsat_na_skoleni", "Zapsat účastníka na školení / zkoušku a ověřit osvědčení"),
        "fakturace": ("overit_fakturu", "Ověřit fakturu, splatnost a stav úhrady"),
        "objednavka_eshop": ("overit_objednavku_eshop", "Zkontrolovat objednávku, dostupnost skladu a expedici"),
        "pravni_isds": ("predat_pravni_podnet", "Předat právní / ISDS podnět ke kontrole lhůty a podkladů"),
        "obecny_dotaz": ("vyrizit_obecny_dotaz", "Zpracovat obecný požadavek volajícího a potvrdit odpověď"),
    }
    action_key, title = primary_by_cat[cat]
    tasks: list[dict[str, Any]] = [
        {
            "action": action_key,
            "title": title,
            "owner": owner,
            "priority": prio,
            "category": cat,
            "case_id": case_id,
        }
    ]
    if case_id is None and cat in ("havarie_p1", "revize", "rozvadec_vyroba", "pravni_isds"):
        tasks.append(
            {
                "action": "priradit_spis",
                "title": "Doplnit vazbu hovoru na spis POL-RRRR-NNNNN v /spisy",
                "owner": owner,
                "priority": prio,
                "category": cat,
                "case_id": None,
            }
        )
    if legal_hold and cat not in ("havarie_p1", "pravni_isds"):
        tasks.append(
            {
                "action": "overit_legal_hold",
                "title": "Ověřit důvod LEGAL_HOLD (reklamace / spor / inspekce / úraz) s 3501",
                "owner": "3501",
                "priority": "P2",
                "category": cat,
                "case_id": case_id,
            }
        )
    return tasks


def _extract_verified_quotes(
    segments: list[dict[str, Any]],
    matched_keywords: list[str],
    max_quotes: int = 5,
) -> list[dict[str, str]]:
    """Extrahuje ověřené přímé citace `#t=MM:SS` ze segmentů (min. 1 pro neprázdný přepis)."""
    candidates: list[tuple[int, int, dict[str, str]]] = []
    kw_norms = [normalize_text(k) for k in matched_keywords if k]
    lh_norms = [kw for kw, _ in LEGAL_HOLD_KEYWORDS]

    for idx, seg in enumerate(segments):
        if not isinstance(seg, dict):
            continue
        text = _segment_text(seg)
        if not text:
            continue
        channel = _segment_channel(seg)
        speaker = _segment_speaker_label(channel)
        ts = format_timestamp_anchor(seg)
        norm = normalize_text(text)

        score = 1 if channel == "in" else 0
        if CASE_ID_SEARCH_RE.search(text):
            score += 4
        score += sum(3 for kw in kw_norms if kw and _keyword_matches(norm, kw))
        score += sum(2 for kw in lh_norms if _keyword_matches(norm, kw))

        candidates.append(
            (
                score,
                idx,
                {
                    "timestamp": ts,
                    "speaker": speaker,
                    "quote": text,
                },
            )
        )

    if not candidates:
        return []

    top = sorted(candidates, key=lambda item: (-item[0], item[1]))[:max_quotes]
    top_chronological = sorted(top, key=lambda item: item[1])
    return [item[2] for item in top_chronological]


def _estimate_duration_sec(transcript_obj: dict[str, Any] | None, segments: list[dict[str, Any]]) -> float:
    if transcript_obj is not None and transcript_obj.get("duration_sec") is not None:
        try:
            dur = float(transcript_obj["duration_sec"])
            if dur >= 0:
                return round(dur, 2)
        except (TypeError, ValueError):
            pass
    max_end = 0.0
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        for key in ("end", "end_sec", "end_s", "t_end", "start", "start_sec", "start_s"):
            val = seg.get(key)
            if val is not None:
                try:
                    max_end = max(max_end, float(val))
                except (TypeError, ValueError):
                    pass
    return round(max_end, 2)


def build_fect3d_dossier(
    transcript: dict[str, Any] | list[dict[str, Any]],
    case_id: str | None = None,
    analysis_prompt: str | None = None,
) -> dict[str, Any]:
    """Sestaví strukturovaný výpis FECT 3D nad přepisem hovoru."""
    enforce_kanal_r_fail_closed(analysis_prompt)

    transcript_obj: dict[str, Any] | None = transcript if isinstance(transcript, dict) else None
    if transcript_obj is not None and transcript_obj.get("analysis_prompt"):
        enforce_kanal_r_fail_closed(str(transcript_obj["analysis_prompt"]))

    if transcript_obj is not None:
        raw_segments = transcript_obj.get("segments") or []
        call_id = str(transcript_obj.get("call_id") or transcript_obj.get("id") or "call-unknown").strip()
    elif isinstance(transcript, list):
        raw_segments = transcript
        call_id = "call-unknown"
    else:
        raise TypeError("Parametr `transcript` musí být dict nebo list segmentů.")

    segments = [s for s in raw_segments if isinstance(s, dict)]
    spoken_camel = wrap_spoken_camel(segments)
    resolved_case_id = _detect_case_id(segments, case_id)
    cat_info = classify_call_category(segments)
    norm_text = _segments_to_norm_text(segments)
    legal_hold, legal_hold_reasons = _detect_legal_hold(cat_info["category"], norm_text)
    duration_sec = _estimate_duration_sec(transcript_obj, segments)
    quotes = _extract_verified_quotes(segments, cat_info.get("matched_keywords", []))
    tasks = _build_executive_tasks(cat_info, resolved_case_id, legal_hold)

    non_empty_count = sum(1 for s in segments if _segment_text(s))
    lead_quote = quotes[0]["quote"][:140] if quotes else ""
    summary_parts = [
        f"Kategorie {cat_info['category']} (priorita {cat_info['priority']})",
        f"cílový kanál #{cat_info['target_stream']}",
        f"délka {duration_sec:.1f} s ({non_empty_count} promluv)",
    ]
    if resolved_case_id:
        summary_parts.append(f"spis {resolved_case_id}")
    if legal_hold:
        summary_parts.append("režim LEGAL_HOLD")
    summary = ", ".join(summary_parts) + (f". Klíčová věta: {lead_quote}" if lead_quote else ".")

    retention_days: int | str = "LEGAL_HOLD_IMMUTABLE" if legal_hold else 90

    return {
        "schema": "polarita.fect3d.v1",
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "call_id": call_id,
        "case_id": resolved_case_id,
        "category": cat_info["category"],
        "target_stream": cat_info["target_stream"],
        "legal_hold": legal_hold,
        "F": {
            "call_id": call_id,
            "duration_sec": duration_sec,
            "category": cat_info["category"],
            "priority": cat_info["priority"],
            "target_stream": cat_info["target_stream"],
            "case_id": resolved_case_id,
            "summary": summary,
        },
        "E": {
            "tasks": tasks,
        },
        "C": {
            "kanal_r": "FAIL_CLOSED",
            "spoken_camel_applied": True,
            "legal_hold": legal_hold,
            "legal_hold_reasons": legal_hold_reasons,
            "retention_days": retention_days,
        },
        "T": {
            "quotes": quotes,
        },
        "spoken_camel": spoken_camel,
    }


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, sock_path: str, timeout: float = 15.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self._sock_path = sock_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._sock_path)
        self.sock = sock


def _unix_http_json(
    sock_path: Path | str,
    path: str,
    *,
    method: str = "POST",
    body: dict[str, Any] | None = None,
    timeout: float = 15.0,
) -> tuple[int, Any]:
    conn = _UnixHTTPConnection(str(sock_path), timeout=timeout)
    headers = {"Accept": "application/json", "Host": "localhost"}
    raw_body: bytes | None = None
    if body is not None:
        raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        conn.request(method, path, body=raw_body, headers=headers)
        resp = conn.getresponse()
        text = resp.read().decode("utf-8", errors="replace")
        parsed = json.loads(text) if text.strip() else {}
        return resp.status, parsed
    finally:
        conn.close()


def make_zulip_dedup_key(call_id: str) -> str:
    """Deterministický deduplikační štítek pro Zulip oznámení hovoru (N19)."""
    return f"[fect3d-key:{str(call_id).strip()}]"


def _format_fect3d_text(dossier: dict[str, Any]) -> str:
    f_sec = dossier["F"]
    e_sec = dossier["E"]
    c_sec = dossier["C"]
    t_sec = dossier["T"]
    dedup_tag = make_zulip_dedup_key(str(f_sec["call_id"]))

    lines = [
        f"**FECT 3D · Hovor `{f_sec['call_id']}`** {dedup_tag}",
        f"- **F (Fakta):** {f_sec['summary']}",
        "- **E (Úkoly):** "
        + "; ".join(f"[{t['owner']}] {t['title']}" for t in e_sec.get("tasks", [])),
        f"- **C (Compliance):** Kanál R={c_sec['kanal_r']}, Spoken CaMeL={c_sec['spoken_camel_applied']}, "
        f"LEGAL_HOLD={c_sec['legal_hold']}, retence={c_sec['retention_days']}",
        "- **T (Citace):** "
        + " | ".join(
            f"{q['timestamp']} {q['speaker']}: „{q['quote']}“" for q in t_sec.get("quotes", [])
        ),
    ]
    return "\n".join(lines)


def post_to_spis_stream(
    case_id: str,
    dossier: dict[str, Any],
    metadata_sock: Path | str = DEFAULT_METADATA_SOCK,
) -> Any:
    """Zapíše FECT 3D záznam hovoru do 360° Streamu spisu (`POST /api/spisy/<case_id>/stream`)."""
    clean_case = (case_id or "").strip().upper()
    if not CASE_ID_EXACT_RE.fullmatch(clean_case):
        raise ValueError(f"Neplatný formát case_id '{case_id}' (očekáváno POL-RRRR-NNNNN).")

    f_sec = dossier["F"]
    detail = _format_fect3d_text(dossier)
    payload = {
        "zdroj": "hovor",
        "titulek": f"Hovor {f_sec['call_id']} · {f_sec['category']} ({f_sec['priority']})"[:240],
        "popis": detail[:4000],
        "autor": "polarita-fect3d-daemon",
        "externi_id": f"fect3d:{f_sec['call_id']}"[:160],
        "meta": {
            "schema": dossier.get("schema"),
            "call_id": f_sec["call_id"],
            "category": f_sec["category"],
            "priority": f_sec["priority"],
            "target_stream": f_sec["target_stream"],
            "legal_hold": dossier["C"]["legal_hold"],
            "retention_days": dossier["C"]["retention_days"],
            "tasks": dossier["E"]["tasks"],
            "quotes": dossier["T"]["quotes"],
        },
    }
    status, resp = _unix_http_json(
        metadata_sock,
        f"/api/spisy/{urllib.parse.quote(clean_case, safe='')}/stream",
        method="POST",
        body=payload,
        timeout=15.0,
    )
    if status >= 400:
        raise RuntimeError(f"POST /api/spisy/{clean_case}/stream selhalo s HTTP {status}: {resp}")
    return resp


def _brana_rpc(
    brana_sock: Path | str,
    payload: dict[str, Any],
    *,
    timeout: float = 20.0,
) -> Any:
    """Provede JSON-line volání přes `brana.sock` a vrátí pole `data`."""
    action = f"{payload.get('app')}.{payload.get('action')}"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(str(brana_sock))
        sock.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        chunks: list[bytes] = []
        while True:
            buf = sock.recv(65536)
            if not buf:
                break
            chunks.append(buf)
            if b"\n" in buf:
                break
    raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
    if not raw:
        raise RuntimeError(f"Prázdná odpověď z brana.sock pro {action}.")
    resp = json.loads(raw)
    if not isinstance(resp, dict) or not resp.get("ok"):
        err = resp.get("error") if isinstance(resp, dict) else raw
        raise RuntimeError(f"Volání brana.sock {action} selhalo: {err}")
    return resp.get("data")


def find_existing_zulip_message(
    stream: str,
    topic: str,
    call_id: str,
    brana_sock: Path | str = DEFAULT_BRANA_SOCK,
    *,
    timeout: float = 20.0,
    limit: int = 50,
) -> dict[str, Any] | None:
    """Vyhledá v cílovém Zulip streamu/topicu již doručenou zprávu podle `[fect3d-key:<call_id>]` (N19)."""
    dedup_tag = make_zulip_dedup_key(call_id)
    payload = {
        "app": "zulip",
        "action": "get_messages",
        "agent_id": "3101",
        "args": {
            "stream": stream,
            "topic": topic,
            "limit": int(limit),
        },
    }
    data = _brana_rpc(brana_sock, payload, timeout=timeout)
    if isinstance(data, dict) and isinstance(data.get("messages"), list):
        msgs = data["messages"]
    elif isinstance(data, list):
        msgs = data
    else:
        msgs = []
    for msg in msgs:
        if not isinstance(msg, dict):
            continue
        msg_topic = str(msg.get("topic") or msg.get("subject") or "")
        msg_content = str(msg.get("content") or "")
        if dedup_tag in msg_content and (not msg_topic or msg_topic == topic):
            return {
                "deduplicated": True,
                "dedup_key": dedup_tag,
                "id": msg.get("id"),
                "stream": stream,
                "topic": msg_topic or topic,
            }
    return None


def notify_zulip(
    dossier: dict[str, Any],
    brana_sock: Path | str = DEFAULT_BRANA_SOCK,
    *,
    timeout: float = 20.0,
    zulip_lookup_fn: Callable[[str, str, str], dict[str, Any] | None] | None = None,
) -> Any:
    """Odešle FECT 3D výpis přes `brana.sock` (`zulip.send_message`) za agenta `3101` s N19 deduplikací."""
    f_sec = dossier["F"]
    call_id = str(f_sec["call_id"])
    stream = str(f_sec["target_stream"])
    topic = f"hovor-{call_id}"[:60]
    dedup_tag = make_zulip_dedup_key(call_id)

    existing = (
        zulip_lookup_fn(stream, topic, call_id)
        if zulip_lookup_fn is not None
        else find_existing_zulip_message(stream, topic, call_id, brana_sock=brana_sock, timeout=timeout)
    )
    if existing is not None:
        return existing

    content = _format_fect3d_text(dossier)
    if dedup_tag not in content:
        content = f"{dedup_tag}\n{content}"
    content = content[:4000]

    payload = {
        "app": "zulip",
        "action": "send_message",
        "agent_id": "3101",
        "args": {
            "stream": stream,
            "topic": topic,
            "content": content,
        },
    }
    return _brana_rpc(brana_sock, payload, timeout=timeout)


def _map_to_airgap_path(
    host_path: Path,
    spool_dir: Path = DEFAULT_SPOOL_DIR,
    airgap_spool_dir: Path = DEFAULT_AIRGAP_SPOOL_DIR,
) -> Path:
    """Namapuje hostitelskou cestu ze spoolu na cestu uvnitř kontejneru `sandbox-airgap`."""
    try:
        rel = host_path.resolve().relative_to(spool_dir.resolve())
        return airgap_spool_dir / rel
    except ValueError:
        return host_path


def transcribe_pair_airgap(
    in_wav: Path,
    out_wav: Path,
    *,
    airgap_vm: str = DEFAULT_AIRGAP_VM,
    spool_dir: Path = DEFAULT_SPOOL_DIR,
    airgap_spool_dir: Path = DEFAULT_AIRGAP_SPOOL_DIR,
    timeout: float = 300.0,
) -> dict[str, Any]:
    """Spustí lokální Parakeet přepis uvnitř `sandbox-airgap` a vrátí JSON přepisu."""
    mapped_in = _map_to_airgap_path(in_wav, spool_dir=spool_dir, airgap_spool_dir=airgap_spool_dir)
    mapped_out = _map_to_airgap_path(out_wav, spool_dir=spool_dir, airgap_spool_dir=airgap_spool_dir)
    cmd = [
        "incus",
        "exec",
        "-T",
        airgap_vm,
        "--",
        PARAKEET_PYTHON,
        PARAKEET_SCRIPT,
        "--in-wav",
        str(mapped_in),
        "--out-wav",
        str(mapped_out),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    if res.returncode != 0:
        raise RuntimeError(
            f"Parakeet přepis v `{airgap_vm}` selhal ({res.returncode}): {res.stderr.strip() or res.stdout.strip()}"
        )
    data = json.loads(res.stdout)
    if not isinstance(data, dict):
        raise RuntimeError("Parakeet přepis nevrátil JSON objekt.")
    return data


def _derive_call_id(in_wav: Path, out_wav: Path | None = None) -> str:
    name = in_wav.name
    if name.endswith("-in.wav"):
        return name[: -len("-in.wav")]
    if out_wav and out_wav.name.endswith("-out.wav"):
        return out_wav.name[: -len("-out.wav")]
    return in_wav.stem


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}"
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


DELIVERY_STATE_SUBDIR = ".delivery-state"
DELIVERY_STATE_SCHEMA = "polarita.fect3d.delivery.v1"
RECIPIENT_KEYS = ("file_written", "case_db_recorded", "zulip_notified")


class Fect3dDeliveryError(RuntimeError):
    """Vyhozeno při neúplném doručení FECT 3D výpisu jednomu nebo více příjemcům."""

    def __init__(
        self,
        call_id: str,
        failed_recipients: dict[str, str],
        delivery_state: dict[str, Any],
    ) -> None:
        self.call_id = call_id
        self.failed_recipients = dict(failed_recipients)
        self.delivery_state = delivery_state
        details = ", ".join(f"{k}: {v}" for k, v in sorted(failed_recipients.items()))
        super().__init__(f"Neúplné doručení FECT 3D pro hovor {call_id} ({details})")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _delivery_state_path(
    out_dir: Path | None,
    call_id: str,
    state_dir: Path | None = None,
) -> Path | None:
    base = state_dir if state_dir is not None else (out_dir / DELIVERY_STATE_SUBDIR if out_dir is not None else None)
    if base is None:
        return None
    return base / f"{call_id}.delivery.json"


def _empty_recipient_state() -> dict[str, Any]:
    return {
        "required": False,
        "delivered": False,
        "delivered_at": None,
        "target": None,
        "result": None,
        "error": None,
        "attempts": 0,
    }


def _load_delivery_state(state_path: Path | None, call_id: str) -> dict[str, Any]:
    state: dict[str, Any] = {
        "schema": DELIVERY_STATE_SCHEMA,
        "call_id": call_id,
        "case_id": None,
        "updated_at": None,
        "complete": False,
        "recipients": {key: _empty_recipient_state() for key in RECIPIENT_KEYS},
    }
    if state_path is None or not state_path.is_file():
        return state
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return state
    if not isinstance(raw, dict):
        return state
    state["case_id"] = raw.get("case_id")
    state["updated_at"] = raw.get("updated_at")
    state["complete"] = bool(raw.get("complete", False))
    raw_recipients = raw.get("recipients")
    if isinstance(raw_recipients, dict):
        for key in RECIPIENT_KEYS:
            item = raw_recipients.get(key)
            if isinstance(item, dict):
                merged = _empty_recipient_state()
                merged.update(item)
                merged["required"] = bool(merged.get("required", False))
                merged["delivered"] = bool(merged.get("delivered", False))
                merged["attempts"] = int(merged.get("attempts") or 0)
                state["recipients"][key] = merged
    return state


def _save_delivery_state(state_path: Path | None, state: dict[str, Any]) -> None:
    if state_path is None:
        return
    state["updated_at"] = _utc_now_iso()
    _atomic_write_json(state_path, state)


def _is_valid_dossier_dict(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    if not all(isinstance(data.get(sec), dict) for sec in ("F", "E", "C", "T")):
        return False
    return bool(str(data["F"].get("call_id") or "").strip())


def _load_existing_dossier(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if _is_valid_dossier_dict(data) else None


def _compute_delivery_complete(
    state: dict[str, Any],
    *,
    require_file: bool,
    require_case_stream: bool,
    require_zulip: bool,
) -> bool:
    recipients = state.get("recipients") or {}
    if require_file and not bool((recipients.get("file_written") or {}).get("delivered")):
        return False
    if require_case_stream and not bool((recipients.get("case_db_recorded") or {}).get("delivered")):
        return False
    if require_zulip and not bool((recipients.get("zulip_notified") or {}).get("delivered")):
        return False
    return True


def is_call_delivery_complete(
    out_dir: Path,
    call_id: str,
    *,
    post_stream: bool = True,
    do_notify_zulip: bool = True,
    state_dir: Path | None = None,
) -> bool:
    """Vrátí True teprve tehdy, když mají všichni nakonfigurovaní příjemci potvrzené doručení."""
    out_json = out_dir / f"{call_id}.fect3d.json"
    state_path = _delivery_state_path(out_dir, call_id, state_dir=state_dir)
    if state_path is None or not state_path.is_file():
        return False
    if not out_json.is_file():
        return False
    state = _load_delivery_state(state_path, call_id)
    recipients = state["recipients"]
    if not recipients["file_written"]["delivered"]:
        return False
    has_case_id = bool(state.get("case_id")) or bool(recipients["case_db_recorded"]["required"])
    require_case_stream = bool(post_stream and has_case_id)
    if require_case_stream and not recipients["case_db_recorded"]["delivered"]:
        return False
    if do_notify_zulip and not recipients["zulip_notified"]["delivered"]:
        return False
    return bool(state.get("complete"))


def process_pair(
    in_wav: Path,
    out_wav: Path,
    *,
    case_id: str | None = None,
    transcript_json: Path | None = None,
    out_dir: Path | None = None,
    state_dir: Path | None = None,
    metadata_sock: Path | str = DEFAULT_METADATA_SOCK,
    brana_sock: Path | str = DEFAULT_BRANA_SOCK,
    post_stream: bool = False,
    do_notify_zulip: bool = False,
    dry_run: bool = False,
    zulip_lookup_fn: Callable[[str, str, str], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Zpracuje dvojici WAV souborů (nebo hotový JSON přepis) s idempotentním doručením po příjemcích."""
    dossier: dict[str, Any] | None = None
    reused_existing_file = False
    derived_call_id = _derive_call_id(in_wav, out_wav)

    if transcript_json is None and out_dir is not None:
        existing_candidate = out_dir / f"{derived_call_id}.fect3d.json"
        loaded_dossier = _load_existing_dossier(existing_candidate)
        if loaded_dossier is not None:
            dossier = loaded_dossier
            reused_existing_file = True

    if dossier is None:
        if transcript_json is not None:
            transcript = json.loads(transcript_json.read_text(encoding="utf-8"))
        else:
            transcript = transcribe_pair_airgap(in_wav, out_wav)

        if isinstance(transcript, dict) and not transcript.get("call_id"):
            transcript = {**transcript, "call_id": derived_call_id}

        dossier = build_fect3d_dossier(transcript, case_id=case_id)

    call_id = dossier["F"]["call_id"]
    resolved_case = dossier["F"]["case_id"]
    state_path = _delivery_state_path(out_dir, call_id, state_dir=state_dir)
    state = _load_delivery_state(state_path, call_id)
    state["case_id"] = resolved_case

    require_file = out_dir is not None
    require_case_stream = bool(post_stream and resolved_case)
    require_zulip = bool(do_notify_zulip)

    file_rec = state["recipients"]["file_written"]
    case_rec = state["recipients"]["case_db_recorded"]
    zulip_rec = state["recipients"]["zulip_notified"]

    file_rec["required"] = require_file
    case_rec["required"] = require_case_stream
    zulip_rec["required"] = require_zulip

    if dry_run:
        return {
            "dossier": dossier,
            "output_json": str(out_dir / f"{call_id}.fect3d.json") if out_dir is not None else None,
            "stream_posted": bool(case_rec["delivered"]),
            "stream_result": case_rec.get("result"),
            "zulip_notified": bool(zulip_rec["delivered"]),
            "zulip_result": zulip_rec.get("result"),
            "dry_run": True,
            "delivery_state": state,
            "delivery_state_path": str(state_path) if state_path is not None else None,
            "delivered_this_run": [],
            "skipped_already_delivered": [],
        }

    delivered_this_run: list[str] = []
    skipped_already_delivered: list[str] = []
    failed_recipients: dict[str, str] = {}

    written_path: str | None = None
    if require_file and out_dir is not None:
        target = out_dir / f"{call_id}.fect3d.json"
        written_path = str(target)
        if file_rec["delivered"] and target.is_file():
            skipped_already_delivered.append("file_written")
        elif target.is_file() and (reused_existing_file or _load_existing_dossier(target) is not None):
            file_rec["delivered"] = True
            file_rec["delivered_at"] = file_rec["delivered_at"] or _utc_now_iso()
            file_rec["target"] = written_path
            file_rec["error"] = None
            file_rec["reused_existing"] = True
            skipped_already_delivered.append("file_written")
            state["complete"] = _compute_delivery_complete(
                state,
                require_file=require_file,
                require_case_stream=require_case_stream,
                require_zulip=require_zulip,
            )
            _save_delivery_state(state_path, state)
        else:
            file_rec["attempts"] += 1
            try:
                _atomic_write_json(target, dossier)
                file_rec["delivered"] = True
                file_rec["delivered_at"] = _utc_now_iso()
                file_rec["target"] = written_path
                file_rec["error"] = None
                delivered_this_run.append("file_written")
            except Exception as exc:
                file_rec["error"] = str(exc)
                failed_recipients["file_written"] = str(exc)
            state["complete"] = _compute_delivery_complete(
                state,
                require_file=require_file,
                require_case_stream=require_case_stream,
                require_zulip=require_zulip,
            )
            _save_delivery_state(state_path, state)

    stream_result: Any = case_rec.get("result")
    if require_case_stream and resolved_case:
        if case_rec["delivered"]:
            skipped_already_delivered.append("case_db_recorded")
        else:
            case_rec["attempts"] += 1
            case_rec["target"] = resolved_case
            try:
                stream_result = post_to_spis_stream(resolved_case, dossier, metadata_sock=metadata_sock)
                case_rec["delivered"] = True
                case_rec["delivered_at"] = _utc_now_iso()
                case_rec["result"] = stream_result
                case_rec["error"] = None
                delivered_this_run.append("case_db_recorded")
            except Exception as exc:
                case_rec["error"] = str(exc)
                failed_recipients["case_db_recorded"] = str(exc)
            state["complete"] = _compute_delivery_complete(
                state,
                require_file=require_file,
                require_case_stream=require_case_stream,
                require_zulip=require_zulip,
            )
            _save_delivery_state(state_path, state)

    zulip_result: Any = zulip_rec.get("result")
    if require_zulip:
        if zulip_rec["delivered"]:
            skipped_already_delivered.append("zulip_notified")
        else:
            zulip_stream = str(dossier["F"]["target_stream"])
            zulip_topic = f"hovor-{call_id}"[:60]
            zulip_rec["attempts"] += 1
            zulip_rec["target"] = f"{zulip_stream}/{zulip_topic}"
            try:
                existing_zulip = (
                    zulip_lookup_fn(zulip_stream, zulip_topic, call_id)
                    if zulip_lookup_fn is not None
                    else None
                )
                if existing_zulip is not None:
                    zulip_result = existing_zulip
                    zulip_rec["delivered"] = True
                    zulip_rec["delivered_at"] = _utc_now_iso()
                    zulip_rec["result"] = zulip_result
                    zulip_rec["error"] = None
                    zulip_rec["deduplicated"] = True
                    skipped_already_delivered.append("zulip_notified")
                else:
                    zulip_result = notify_zulip(dossier, brana_sock=brana_sock)
                    zulip_rec["delivered"] = True
                    zulip_rec["delivered_at"] = _utc_now_iso()
                    zulip_rec["result"] = zulip_result
                    zulip_rec["error"] = None
                    if isinstance(zulip_result, dict) and zulip_result.get("deduplicated"):
                        zulip_rec["deduplicated"] = True
                        skipped_already_delivered.append("zulip_notified")
                    else:
                        delivered_this_run.append("zulip_notified")
            except Exception as exc:
                zulip_rec["error"] = str(exc)
                failed_recipients["zulip_notified"] = str(exc)
            state["complete"] = _compute_delivery_complete(
                state,
                require_file=require_file,
                require_case_stream=require_case_stream,
                require_zulip=require_zulip,
            )
            _save_delivery_state(state_path, state)

    state["complete"] = _compute_delivery_complete(
        state,
        require_file=require_file,
        require_case_stream=require_case_stream,
        require_zulip=require_zulip,
    )
    _save_delivery_state(state_path, state)

    if failed_recipients or not state["complete"]:
        raise Fect3dDeliveryError(call_id, failed_recipients or {"delivery": "incomplete"}, state)

    return {
        "dossier": dossier,
        "output_json": written_path,
        "stream_posted": bool(case_rec["delivered"]),
        "stream_result": stream_result,
        "zulip_notified": bool(zulip_rec["delivered"]),
        "zulip_result": zulip_result,
        "dry_run": False,
        "delivery_state": state,
        "delivery_state_path": str(state_path) if state_path is not None else None,
        "delivered_this_run": delivered_this_run,
        "skipped_already_delivered": skipped_already_delivered,
    }


def _discover_ready_pairs(
    spool_dir: Path,
    out_dir: Path,
    *,
    quiet_sec: float = 5.0,
    now_ts: float | None = None,
    post_stream: bool = True,
    do_notify_zulip: bool = True,
    state_dir: Path | None = None,
) -> list[tuple[str, Path, Path]]:
    if not spool_dir.is_dir():
        return []
    now = time.time() if now_ts is None else now_ts
    in_files: dict[str, Path] = {}
    out_files: dict[str, Path] = {}

    for entry in sorted(spool_dir.iterdir()):
        if not entry.is_file():
            continue
        if entry.name.endswith("-in.wav"):
            in_files[entry.name[: -len("-in.wav")]] = entry
        elif entry.name.endswith("-out.wav"):
            out_files[entry.name[: -len("-out.wav")]] = entry

    ready: list[tuple[str, Path, Path]] = []
    for call_id in sorted(set(in_files) & set(out_files)):
        if is_call_delivery_complete(
            out_dir,
            call_id,
            post_stream=post_stream,
            do_notify_zulip=do_notify_zulip,
            state_dir=state_dir,
        ):
            continue
        in_p = in_files[call_id]
        out_p = out_files[call_id]
        st_in = in_p.stat()
        st_out = out_p.stat()
        if st_in.st_size <= 0 or st_out.st_size <= 0:
            continue
        newest_mtime = max(st_in.st_mtime, st_out.st_mtime)
        if (now - newest_mtime) >= quiet_sec:
            ready.append((call_id, in_p, out_p))
    return ready


MIN_NONEMPTY_WAV_BYTES = 45  # 44 B je pouze hlavička RIFF/WAV bez audio rámců


def _is_empty_wav_file(path: Path) -> bool:
    """Vrátí True pro 0–44 B hlavičku WAV bez jakéhokoli zvukového obsahu."""
    try:
        return path.stat().st_size < MIN_NONEMPTY_WAV_BYTES
    except OSError:
        return True


def _quarantine_call_files(
    spool_dir: Path,
    call_id: str,
    reason: str,
    *,
    dry_run: bool = False,
) -> list[str]:
    """Přesune prázdné nebo opakovaně selhávající WAV soubory do `.quarantine`."""
    candidates = [
        spool_dir / f"{call_id}-in.wav",
        spool_dir / f"{call_id}-out.wav",
        spool_dir / f"{call_id}.wav",
    ]
    existing = [p for p in candidates if p.is_file()]
    if dry_run or not existing:
        return [p.name for p in existing]
    qdir = spool_dir / ".quarantine"
    qdir.mkdir(parents=True, exist_ok=True)
    moved: list[str] = []
    for src in existing:
        dst = qdir / src.name
        os.replace(src, dst)
        moved.append(src.name)
    _atomic_write_json(
        qdir / f"{call_id}.quarantine.json",
        {
            "call_id": call_id,
            "reason": reason,
            "quarantined_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "files": moved,
        },
    )
    return moved


def watch_spool(
    spool_dir: Path,
    out_dir: Path,
    *,
    poll_sec: float = 5.0,
    quiet_sec: float = 5.0,
    once: bool = False,
    max_retries: int = 3,
    metadata_sock: Path | str = DEFAULT_METADATA_SOCK,
    brana_sock: Path | str = DEFAULT_BRANA_SOCK,
    post_stream: bool = True,
    do_notify_zulip: bool = True,
    dry_run: bool = False,
    zulip_lookup_fn: Callable[[str, str, str], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Hlídá adresář `spool_dir` a zpracovává dokončené páry `*-in.wav`/`*-out.wav`."""
    stop_flag = False

    def _stop_handler(_signum: int, _frame: Any) -> None:
        nonlocal stop_flag
        stop_flag = True

    if not once:
        signal.signal(signal.SIGTERM, _stop_handler)
        signal.signal(signal.SIGINT, _stop_handler)

    processed: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    quarantined: list[dict[str, Any]] = []
    failed_attempts: dict[str, int] = {}
    blocked_ids: set[str] = set()

    while True:
        pairs = _discover_ready_pairs(
            spool_dir,
            out_dir,
            quiet_sec=quiet_sec,
            post_stream=post_stream,
            do_notify_zulip=do_notify_zulip,
        )
        for call_id, in_wav, out_wav in pairs:
            if call_id in blocked_ids:
                continue
            if _is_empty_wav_file(in_wav) and _is_empty_wav_file(out_wav):
                moved = _quarantine_call_files(
                    spool_dir,
                    call_id,
                    "EMPTY_WAV_HEADER_44B",
                    dry_run=dry_run,
                )
                blocked_ids.add(call_id)
                q_item = {"call_id": call_id, "reason": "EMPTY_WAV_HEADER_44B", "files": moved}
                quarantined.append(q_item)
                print(json.dumps({"quarantined": q_item}, ensure_ascii=False), file=sys.stderr, flush=True)
                continue
            try:
                pair_kwargs: dict[str, Any] = {
                    "out_dir": out_dir,
                    "metadata_sock": metadata_sock,
                    "brana_sock": brana_sock,
                    "post_stream": post_stream,
                    "do_notify_zulip": do_notify_zulip,
                    "dry_run": dry_run,
                }
                if zulip_lookup_fn is not None:
                    pair_kwargs["zulip_lookup_fn"] = zulip_lookup_fn
                res = process_pair(in_wav, out_wav, **pair_kwargs)
                failed_attempts.pop(call_id, None)
                processed.append(
                    {
                        "call_id": call_id,
                        "category": res["dossier"]["F"]["category"],
                        "case_id": res["dossier"]["F"]["case_id"],
                        "legal_hold": res["dossier"]["C"]["legal_hold"],
                        "output_json": res["output_json"],
                    }
                )
            except Fect3dDeliveryError as exc:
                attempts = failed_attempts.get(call_id, 0) + 1
                failed_attempts[call_id] = attempts
                err_item = {
                    "call_id": call_id,
                    "error": str(exc),
                    "attempt": str(attempts),
                    "failed_recipients": sorted(exc.failed_recipients.keys()),
                }
                errors.append(err_item)
                print(json.dumps(err_item, ensure_ascii=False), file=sys.stderr, flush=True)
            except Exception as exc:
                attempts = failed_attempts.get(call_id, 0) + 1
                failed_attempts[call_id] = attempts
                err_item = {"call_id": call_id, "error": str(exc), "attempt": str(attempts)}
                errors.append(err_item)
                print(json.dumps(err_item, ensure_ascii=False), file=sys.stderr, flush=True)
                if attempts >= max(1, int(max_retries)):
                    moved = _quarantine_call_files(
                        spool_dir,
                        call_id,
                        f"MAX_RETRIES_EXCEEDED ({attempts}): {exc}",
                        dry_run=dry_run,
                    )
                    blocked_ids.add(call_id)
                    q_item = {"call_id": call_id, "reason": "MAX_RETRIES_EXCEEDED", "files": moved}
                    quarantined.append(q_item)
        if once or stop_flag:
            break
        time.sleep(max(0.5, poll_sec))

    return {
        "processed": processed,
        "errors": errors,
        "quarantined": quarantined,
        "spool_dir": str(spool_dir),
        "out_dir": str(out_dir),
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Démon FECT 3D pro krok M-04 (Kanál R = FAIL_CLOSED, Spoken CaMeL, 360° Stream, Zulip)."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--process-pair", action="store_true", help="Zpracuje jeden pár *-in.wav / *-out.wav.")
    mode.add_argument("--watch", action="store_true", help="Sleduje voice-spool a zpracovává nové páry.")

    parser.add_argument("--in-wav", type=Path, help="Cesta k příchozímu kanálu (*-in.wav).")
    parser.add_argument("--out-wav", type=Path, help="Cesta k odchozímu kanálu (*-out.wav).")
    parser.add_argument("--case-id", help="Volitelné číslo spisu POL-RRRR-NNNNN.")
    parser.add_argument("--transcript-json", type=Path, help="Existující JSON přepis místo volání Parakeet.")
    parser.add_argument("--spool-dir", type=Path, default=DEFAULT_SPOOL_DIR, help="Adresář voice-spool.")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_TRANSCRIPTS_DIR, help="Výstupní adresář FECT 3D JSON.")
    parser.add_argument("--poll-sec", type=float, default=5.0, help="Interval kontroly v režimu --watch.")
    parser.add_argument("--quiet-sec", type=float, default=5.0, help="Minimální ticho WAV před zpracováním.")
    parser.add_argument("--once", action="store_true", help="V režimu --watch provede jeden průchod a skončí.")
    parser.add_argument("--metadata-sock", type=Path, default=DEFAULT_METADATA_SOCK, help="Unix socket /spisy API.")
    parser.add_argument("--brana-sock", type=Path, default=DEFAULT_BRANA_SOCK, help="Unix socket polarita-agent-brana.")
    parser.add_argument("--post-stream", action="store_true", help="Zapíše do 360° Streamu (při --watch automaticky).")
    parser.add_argument("--notify-zulip", action="store_true", help="Odešle zprávu do Zulipu (při --watch automaticky).")
    parser.add_argument("--dry-run", action="store_true", help="Bez zápisu souborů, 360° Streamu a Zulipu.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.process_pair:
        if not args.in_wav or not args.out_wav:
            parser.error("--process-pair vyžaduje --in-wav i --out-wav.")
        result = process_pair(
            args.in_wav,
            args.out_wav,
            case_id=args.case_id,
            transcript_json=args.transcript_json,
            out_dir=args.out_dir,
            metadata_sock=args.metadata_sock,
            brana_sock=args.brana_sock,
            post_stream=args.post_stream,
            do_notify_zulip=args.notify_zulip,
            dry_run=args.dry_run,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    report = watch_spool(
        args.spool_dir,
        args.out_dir,
        poll_sec=args.poll_sec,
        quiet_sec=args.quiet_sec,
        once=args.once,
        metadata_sock=args.metadata_sock,
        brana_sock=args.brana_sock,
        post_stream=True,
        do_notify_zulip=True,
        dry_run=args.dry_run,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
