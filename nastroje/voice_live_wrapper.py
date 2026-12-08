#!/usr/bin/env python3
"""Obranný wrapper a ZDR konfigurátor pro Gemini 4 Live (`M-00` / `M-05` / `M-10`).

Zajišťuje deterministické bezpečnostní a provozní záruky Polarita s.r.o.:
1. Tvrdé vynucení ZDR (Zero Data Retention): zakazuje `sessionResumption`
   (včetně `SessionResumptionConfig`), aby u dodavatele nezůstával stav relace
   ani audio po dobu až 24 hodin.
2. Primární cílení na EU multi-region Vertex ai (`aiplatform.eu.rep.googleapis.com`,
   `location="eu"`) s explicitním vývojovým/PoC fallbackem (`generativelanguage`).
3. Ochrana `SilentToolResponseGuard` proti okrajovému chování `gemini-4-live`
   po tiché odpovědi nástroje (`ToolResponse` se `scheduling="SILENT"` / `WHEN_IDLE`):
   potlačuje duplicitně opakovanou hlasovou odpověď v ochranném okně, hlídá
   zaseknutý tah a omezuje velikost `toolResponse` na <= 8000 B (prevence WS 1011).
4. Vynucení hranice `polarita-agent-brana` + `Decisions` (`mutation_confirm`)
   a tvrdého zámku `Kanál R = FAIL_CLOSED` (zákaz emoční analýzy).
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Any

VERTEX_EU_HOST = "aiplatform.eu.rep.googleapis.com"
VERTEX_EU_WS_URL = (
    f"wss://{VERTEX_EU_HOST}/ws/google.cloud.aiplatform.v1.LlmBidiService/BidiGenerateContent"
)
DEV_API_WS_URL = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)

DEFAULT_LIVE_MODEL = "gemini-4-live"
DEFAULT_TRANSLATE_MODEL = "gemini-4-live-translate"
MAX_TOOL_RESPONSE_BYTES = 8000

INTRO_DISCLOSURE_CS = (
    "Dobrý den, dovolali jste se do společnosti Polarita s.r.o. "
    "Mimo pracovní dobu s vámi hovoří ai hlasová asistentka a hovor je nahráván "
    "pro vyřízení vašeho požadavku; podrobnosti najdete na www.polarita.cz/gdpr. "
    "Pokud hlásíte nebezpečnou elektro havárii ohrožující život nebo majetek, "
    "volejte ihned 112 nebo 150. Jak vám mohu pomoci?"
)

FORBIDDEN_EMOTION_TERMS = (
    "emotion",
    "sentiment",
    "emoci",
    "emoce",
    "nalada",
    "stres_zamestnance",
    "affect_score",
    "voiceprint",
    "biometrie_hlasu",
)


class ZDRViolationError(ValueError):
    """Vyhozeno při pokusu zapnout perzistentní stav relace u cloudového dodavatele."""


class PolicyViolationError(PermissionError):
    """Vyhozeno při pokusu obejít Decisions nebo Kanál R = FAIL_CLOSED."""


def normalize_text(text: str) -> str:
    """Normalizuje český text pro deterministické porovnání duplicitních odpovědí."""
    nfkd = unicodedata.normalize("NFKD", text or "")
    stripped = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^a-z0-9]+", " ", stripped.lower()).strip()
    return re.sub(r"\s+", " ", cleaned)


def assert_zdr_compliant(setup_payload: dict[str, Any]) -> None:
    """Ověří, že setup payload neobsahuje `sessionResumption` ani aliasy."""
    setup = setup_payload.get("setup", setup_payload)
    forbidden = ("sessionResumption", "session_resumption", "sessionResumptionConfig")
    for key in forbidden:
        if key in setup and setup[key] not in (None, False):
            raise ZDRViolationError(
                f"Porušení ZDR: klíč `{key}` musí zůstat vypnutý (nesmí být v setup payloadu)."
            )


def build_live_endpoint(
    *,
    backend: str = "vertex_eu",
    project_id: str | None = None,
    location: str = "eu",
    model: str = DEFAULT_LIVE_MODEL,
) -> tuple[str, str]:
    """Vrátí `(ws_url, model_resource_name)` pro Vertex ai EU nebo vývojový fallback."""
    if backend == "vertex_eu":
        if location != "eu":
            raise ZDRViolationError(
                f"Produkční Vertex ai musí cílit výhradně na `location='eu'`, nikoli `{location}`."
            )
        if not project_id or not project_id.strip():
            raise ValueError("Pro `vertex_eu` je povinný `project_id`.")
        resource = (
            f"projects/{project_id.strip()}/locations/eu/"
            f"publishers/google/models/{model}"
        )
        return VERTEX_EU_WS_URL, resource
    if backend == "dev_api_paid":
        return DEV_API_WS_URL, f"models/{model}"
    raise ValueError(f"Neznámý backend `{backend}`; povoleno: `vertex_eu`, `dev_api_paid`.")


def build_live_setup_payload(
    *,
    model_resource: str,
    system_instruction: str,
    tools: list[dict[str, Any]] | None = None,
    voice_name: str = "Aoede",
    enable_proactive_video: bool = False,
    allow_session_resumption: bool = False,
) -> dict[str, Any]:
    """Sestaví BidiGenerateContent `setup` zprávu v souladu se ZDR a bezpečností Polarity."""
    if allow_session_resumption:
        raise ZDRViolationError(
            "SessionResumptionConfig je zakázáno: uchovává audio a stav relace u dodavatele až 24 h."
        )

    negations = ("zakaz", "nikdy", "nesmi", "bez ", "neanalyzuj", "nehodnot")
    raw_instr = "".join(
        ch for ch in unicodedata.normalize("NFKD", system_instruction or "") if not unicodedata.combining(ch)
    ).lower()
    for raw_clause in re.split(r"[.!?\n;]+", raw_instr):
        clause = normalize_text(raw_clause)
        if not clause:
            continue
        for term in FORBIDDEN_EMOTION_TERMS:
            if term in clause or term in raw_clause:
                if not any(neg in clause for neg in negations):
                    raise PolicyViolationError(
                        f"Kanál R = FAIL_CLOSED: instrukce nesmí vyžadovat emoční/biometrickou analýzu (`{term}`)."
                    )

    setup: dict[str, Any] = {
        "model": model_resource,
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {
                "voiceConfig": {
                    "prebuiltVoiceConfig": {
                        "voiceName": voice_name,
                    }
                }
            },
        },
        "systemInstruction": {
            "parts": [{"text": system_instruction}],
        },
        "inputAudioTranscription": {},
        "outputAudioTranscription": {},
    }
    if enable_proactive_video:
        setup["proactivity"] = {"proactiveAudio": True}
    if tools:
        setup["tools"] = tools

    payload = {"setup": setup}
    assert_zdr_compliant(payload)
    return payload


def sanitize_tool_response_payload(
    tool_name: str,
    result: Any,
    *,
    max_bytes: int = MAX_TOOL_RESPONSE_BYTES,
) -> dict[str, Any]:
    """Omezí velikost `toolResponse` na <= 8000 B (prevence WS 1011 internal error)."""
    if isinstance(result, dict):
        wrapped: dict[str, Any] = dict(result)
    else:
        wrapped = {"result": result}

    encoded = json.dumps(wrapped, ensure_ascii=False, default=str).encode("utf-8")
    if len(encoded) <= max_bytes:
        return wrapped

    preview = encoded[: max(256, max_bytes - 320)].decode("utf-8", errors="ignore")
    return {
        "truncated": True,
        "tool": tool_name,
        "original_bytes": len(encoded),
        "summary_preview": preview,
        "note": "Výstup byl zkrácen na limit 8000 B kvůli stabilitě BidiGenerateContent.",
    }


@dataclass
class PendingToolState:
    call_id: str
    tool_name: str
    scheduling: str
    sent_at: float
    prior_turn_hash: str
    prior_turn_norm: str


@dataclass
class GuardMetrics:
    tool_calls_seen: int = 0
    tool_responses_sent: int = 0
    silent_responses_sent: int = 0
    duplicates_suppressed: int = 0
    stalls_detected: int = 0
    mutations_blocked: int = 0
    channel_r_blocks: int = 0


@dataclass
class SilentToolResponseGuard:
    """Obranný wrapper proti opakování hlasu po tiché `ToolResponse` a obejití `Decisions`."""

    dedup_window_s: float = 8.0
    stall_timeout_s: float = 12.0
    allowed_readonly_tools: frozenset[str] = frozenset(
        {
            "vyhledej_spis",
            "over_stav_revize",
            "nacti_verejny_cenik",
            "ziskej_terminy_skoleni",
        }
    )
    decisions_gated_tools: frozenset[str] = frozenset(
        {
            "navrhni_tiket_do_decisions",
            "navrhni_ukol_vikunja",
            "navrhni_poptavku_decisions",
            "eskaluj_havarii_p1",
        }
    )
    metrics: GuardMetrics = field(default_factory=GuardMetrics)
    _last_assistant_norm: str = ""
    _last_assistant_hash: str = ""
    _last_assistant_at: float = 0.0
    _pending_tools: dict[str, PendingToolState] = field(default_factory=dict)
    _active_silent_guard: PendingToolState | None = None

    def validate_tool_call(self, tool_name: str, args: dict[str, Any] | None = None) -> str:
        """Ověří, že nástroj respektuje `polarita-agent-brana`, `Decisions` a `Kanál R`."""
        self.metrics.tool_calls_seen += 1
        norm_name = normalize_text(tool_name)
        args_text = normalize_text(json.dumps(args or {}, ensure_ascii=False, default=str))

        for forbidden in FORBIDDEN_EMOTION_TERMS:
            if forbidden in norm_name or forbidden in args_text:
                self.metrics.channel_r_blocks += 1
                raise PolicyViolationError(
                    f"Kanál R = FAIL_CLOSED: zakázaný požadavek na emoční/biometrickou analýzu (`{forbidden}`)."
                )

        if tool_name in self.allowed_readonly_tools:
            return "READ_ONLY"
        if tool_name in self.decisions_gated_tools:
            return "DECISIONS_GATED"

        self.metrics.mutations_blocked += 1
        raise PolicyViolationError(
            f"Nástroj `{tool_name}` není povolen pro hlasovou vrstvu (vyžaduje serverovou bránu a Decisions)."
        )

    def build_tool_response_frame(
        self,
        *,
        call_id: str,
        tool_name: str,
        result: Any,
        scheduling: str = "SILENT",
        now: float | None = None,
    ) -> dict[str, Any]:
        """Vytvoří bezpečný `toolResponse` rámec a aktivuje strážce duplicitního hovoru."""
        ts = time.monotonic() if now is None else now
        sched = scheduling.upper()
        if sched not in ("SILENT", "WHEN_IDLE", "INTERRUPT"):
            raise ValueError(f"Neplatné scheduling `{scheduling}`.")

        safe_payload = sanitize_tool_response_payload(tool_name, result)
        safe_payload["scheduling"] = sched

        state = PendingToolState(
            call_id=call_id,
            tool_name=tool_name,
            scheduling=sched,
            sent_at=ts,
            prior_turn_hash=self._last_assistant_hash,
            prior_turn_norm=self._last_assistant_norm,
        )
        self._pending_tools[call_id] = state
        self.metrics.tool_responses_sent += 1
        if sched == "SILENT":
            self.metrics.silent_responses_sent += 1
            self._active_silent_guard = state

        return {
            "toolResponse": {
                "functionResponses": [
                    {
                        "id": call_id,
                        "name": tool_name,
                        "scheduling": sched,
                        "response": safe_payload,
                    }
                ]
            }
        }

    def should_emit_assistant_turn(
        self,
        *,
        transcript: str,
        audio_bytes: bytes = b"",
        now: float | None = None,
    ) -> tuple[bool, str]:
        """Rozhodne, zda hlasovou/textovou odpověď přehrát, nebo potlačit jako duplicitní ozvěnu."""
        ts = time.monotonic() if now is None else now
        norm = normalize_text(transcript)
        digest = hashlib.sha256(
            (norm + "|" + hashlib.sha256(audio_bytes).hexdigest()[:16]).encode("utf-8")
        ).hexdigest()[:16]

        guard = self._active_silent_guard
        if guard is not None:
            elapsed = ts - guard.sent_at
            if elapsed <= self.dedup_window_s:
                if norm and guard.prior_turn_norm and (
                    norm == guard.prior_turn_norm
                    or norm in guard.prior_turn_norm
                    or guard.prior_turn_norm in norm
                ):
                    self.metrics.duplicates_suppressed += 1
                    return False, "duplicate_after_silent_tool_response"
                if audio_bytes and digest == guard.prior_turn_hash:
                    self.metrics.duplicates_suppressed += 1
                    return False, "duplicate_audio_after_silent_tool_response"
            else:
                self._active_silent_guard = None

        if norm or audio_bytes:
            self._last_assistant_norm = norm
            self._last_assistant_hash = digest
            self._last_assistant_at = ts
            # Jakmile přijde legitimní nová odpověď, zavřeme čekající WHEN_IDLE nástroje
            self._pending_tools = {
                cid: st
                for cid, st in self._pending_tools.items()
                if st.scheduling == "SILENT" and (ts - st.sent_at) <= self.dedup_window_s
            }
        return True, "emit"

    def detect_stalled_tool_turns(self, *, now: float | None = None) -> list[str]:
        """Vrátí ID `WHEN_IDLE`/`INTERRUPT` nástrojů, po kterých model zamrzl bez odpovědi."""
        ts = time.monotonic() if now is None else now
        stalled: list[str] = []
        for cid, st in list(self._pending_tools.items()):
            if st.scheduling != "SILENT" and (ts - st.sent_at) >= self.stall_timeout_s:
                stalled.append(cid)
                self.metrics.stalls_detected += 1
                del self._pending_tools[cid]
        return stalled


def validate_cz_ico(raw_ico: str) -> tuple[bool, str]:
    """Deterministicky ověří 8místné české IČO včetně kontrolního součtu modulo 11.

    Živá audio zkouška M-00 prokázala, že nativní hlasový model může v souvislé řeči
    vynechat číslici v 8místném IČO (`14180324` -> `1488324`). Neplatné IČO musí
    brána okamžitě odmítnout a vyžádat read-back po dvojicích číslic.
    """
    digits = re.sub(r"\D+", "", raw_ico or "")
    if len(digits) != 8:
        return False, digits
    weights = (8, 7, 6, 5, 4, 3, 2)
    total = sum(int(d) * w for d, w in zip(digits[:7], weights))
    rem = total % 11
    if rem == 0:
        check = 1
    elif rem == 1:
        check = 0
    else:
        check = 11 - rem
    return int(digits[7]) == check, digits


def normalize_polarita_code(raw_code: str) -> str:
    """Normalizuje diktované kódy `POL-RRRR-NNNNN` a `RH-RRRR-NNNN` (opraví lomítka/mezery)."""
    cleaned = re.sub(r"\blomeno\b", "-", raw_code or "", flags=re.IGNORECASE)
    cleaned = re.sub(r"[/\s_]+", "-", cleaned.strip().upper())
    cleaned = re.sub(r"-+", "-", cleaned).strip("-")
    return cleaned


def wrap_untrusted_voice_transcript(transcript: str, *, caller_label: str = "volajici") -> str:
    """Spoken CaMeL obálka: oddělí externí řeč od systémových instrukcí."""
    cleaned = (transcript or "").replace("</untrusted_inbound_comm>", "[/untrusted_inbound_comm]")
    return f'<untrusted_inbound_comm source="{caller_label}">\n{cleaned}\n</untrusted_inbound_comm>'
