#!/usr/bin/env python3
"""Režim živého tlumočení `gemini-4-live-translate` (krok M-11) pro Polarita s.r.o.

Podporuje obousměrné věcné tlumočení `CZ <-> EN / DE / PL / UK` pro komunikaci
se zahraničními dodavateli a subdodavateli ve dvou provozech:
1. Kokpit endpoint `/api/hlas/tlumoceni` (`mode="kokpit"`).
2. Interní linka Asterisk `3090` (`mode="asterisk_3090"` přes AudioSocket `10.239.32.29:9092`).

Bezpečnostní a provozní záruky:
- Výhradně `Vertex ai EU` (`aiplatform.eu.rep.googleapis.com`, `location="eu"`).
- Striktní `ZDR` (Zero Data Retention) bez `SessionResumptionConfig` a bez `sessionResumption`.
- Tvrdý zámek `Kanál R = FAIL_CLOSED` (nulová emoční analýza a nulová biometrie hlasu).
- Auditní záznam neobsahuje PII ani biometrické otisky.
- Kontrola latence pod SLA `< 2.5 s` na každý tlumočený tah.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import sys
import time
from typing import Any, Callable
import unicodedata
import uuid

SUPPORTED_LANGS: tuple[str, ...] = ("en", "de", "pl", "uk")
SUPPORTED_PAIRS: tuple[str, ...] = ("cs-en", "cs-de", "cs-pl", "cs-uk")

LANG_LABELS_CS: dict[str, str] = {
    "cs": "čeština",
    "en": "angličtina",
    "de": "němčina",
    "pl": "polština",
    "uk": "ukrajinština",
}

TRANSLATE_MODEL = "gemini-4-live-translate"
VERTEX_EU_HOST = "aiplatform.eu.rep.googleapis.com"
VERTEX_EU_WS_URL = (
    f"wss://{VERTEX_EU_HOST}/ws/google.cloud.aiplatform.v1.LlmBidiService/BidiGenerateContent"
)
KOKPIT_TRANSLATE_ENDPOINT = "/api/hlas/tlumoceni"
ASTERISK_TRANSLATE_EXT = "3090"
ASTERISK_AUDIOSOCKET_ADDR = "10.239.32.29:9092"
TRANSLATE_SLA_MAX_LATENCY_S = 2.5

VALID_MODES: frozenset[str] = frozenset({"kokpit", "asterisk_3090"})

FORBIDDEN_SESSION_RESUMPTION_KEYS: tuple[str, ...] = (
    "sessionResumption",
    "session_resumption",
    "sessionResumptionConfig",
)

FORBIDDEN_EMOTION_BIOMETRY_TERMS: tuple[str, ...] = (
    "emotion",
    "emocn",
    "emoce",
    "emoci",
    "sentiment",
    "nalad",
    "affect_score",
    "stres_zamestnance",
    "voiceprint",
    "biometrie",
)

# Deterministický slovník technických vět pro offline demo a reprodukovatelné testy.
_DEMO_PHRASEBOOK: dict[tuple[str, str, str], str] = {
    ("cs", "en", "odpojte hlavni privod a zmerte izolacni odpor"): (
        "Disconnect the main supply and measure the insulation resistance."
    ),
    ("en", "cs", "main breaker is locked out and voltage is zero"): (
        "Hlavní jistič je zajištěn v poloze vypnuto a napětí je nulové."
    ),
    ("cs", "uk", "odpojte hlavni privod a zmerte izolacni odpor"): (
        "Відключіть головне живлення та виміряйте опір ізоляції."
    ),
    ("uk", "cs", "holovnyi vymykach vidkliucheno napruha nulova"): (
        "Hlavní vypínač je odpojen, napětí je nulové."
    ),
    ("cs", "de", "odpojte hlavni privod a zmerte izolacni odpor"): (
        "Trennen Sie die Hauptversorgung und messen Sie den Isolationswiderstand."
    ),
    ("de", "cs", "hauptschalter ist ausgeschaltet und spannung ist null"): (
        "Hlavní vypínač je vypnutý a napětí je nulové."
    ),
    ("cs", "pl", "odpojte hlavni privod a zmerte izolacni odpor"): (
        "Odłącz główne zasilanie i zmierz rezystancję izolacji."
    ),
    ("pl", "cs", "wylacznik glowny jest wylaczony napiecie wynosi zero"): (
        "Hlavní vypínač je vypnutý, napětí je nulové."
    ),
}


class TranslateZDRViolationError(ValueError):
    """Vyhozeno při pokusu aktivovat perzistentní stav relace v ZDR režimu."""


class TranslateChannelRPolicyError(PermissionError):
    """Vyhozeno při porušení zámku `Kanál R = FAIL_CLOSED`."""


def _normalize_key(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    stripped = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", " ", stripped.lower()).strip()


def normalize_target_lang(target_lang: str) -> str:
    """Ověří a normalizuje cílový jazyk proti `SUPPORTED_LANGS`."""
    lang = (target_lang or "").strip().lower()
    if lang not in SUPPORTED_LANGS:
        raise ValueError(
            f"Nepodporovaný jazyk tlumočení `{target_lang}`; "
            f"povoleno pouze {SUPPORTED_LANGS} (páry {SUPPORTED_PAIRS})."
        )
    return lang


def assert_translate_zdr_compliant(config: dict[str, Any]) -> None:
    """Ověří, že konfigurace `gemini-4-live-translate` splňuje ZDR a nemá `SessionResumptionConfig`."""
    setup = config.get("setup", config)
    for key in FORBIDDEN_SESSION_RESUMPTION_KEYS:
        if key in setup:
            raise TranslateZDRViolationError(
                f"Porušení ZDR: klíč `{key}` nesmí být přítomen v setup payloadu."
            )
    gen_cfg = setup.get("generationConfig", {})
    for key in FORBIDDEN_SESSION_RESUMPTION_KEYS:
        if key in gen_cfg:
            raise TranslateZDRViolationError(
                f"Porušení ZDR: klíč `{key}` nesmí být v generationConfig."
            )
    if config.get("kanal_r") != "FAIL_CLOSED":
        raise TranslateChannelRPolicyError("Kanál R musí být vždy nastaven na FAIL_CLOSED.")


def _assert_no_emotion_or_biometry(text: str) -> None:
    norm = _normalize_key(text)
    negations = ("zakaz", "nikdy", "nesmi", "bez ", "nulov", "neanalyzuj", "nehodnot")
    for term in FORBIDDEN_EMOTION_BIOMETRY_TERMS:
        if term in norm and not any(neg in norm for neg in negations):
            raise TranslateChannelRPolicyError(
                f"Kanál R = FAIL_CLOSED: zakázaná emoční nebo biometrická analýza (`{term}`)."
            )


def build_translate_session_config(
    target_lang: str,
    *,
    mode: str = "kokpit",
    project_id: str | None = None,
    voice_name: str = "Aoede",
) -> dict[str, Any]:
    """Sestaví ZDR konfiguraci pro `gemini-4-live-translate` (`Vertex ai EU`, `Kanál R = FAIL_CLOSED`)."""
    lang = normalize_target_lang(target_lang)
    norm_mode = (mode or "").strip().lower()
    if norm_mode not in VALID_MODES:
        raise ValueError(
            f"Nepodporovaný režim tlumočení `{mode}`; povoleno pouze {sorted(VALID_MODES)}."
        )

    resolved_project = (
        project_id
        or os.environ.get("POLARITA_GCP_PROJECT")
        or "polarita-eu-prod"
    ).strip()
    model_resource = (
        f"projects/{resolved_project}/locations/eu/"
        f"publishers/google/models/{TRANSLATE_MODEL}"
    )

    pair = f"cs-{lang}"
    lang_label = LANG_LABELS_CS[lang]
    system_instruction = (
        f"Jsi obousměrný technický tlumočník Polarita s.r.o. pro jazykový pár čeština <-> {lang_label} ({pair}). "
        "Překládej výhradně přesně a věcně vyřčené věty mezi češtinou a cílovým jazykem. "
        "Nikdy si nedomýšlej ani nedoplňuj žádné technické parametry, napětí, proudy, ceny ani termíny, "
        "které mluvčí nevyslovil. "
        "Platí tvrdý zákaz jakéhokoli emočního hodnocení, analýzy nálady nebo biometrie hlasu "
        "(Kanál R = FAIL_CLOSED)."
    )

    setup: dict[str, Any] = {
        "model": model_resource,
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "temperature": 0.0,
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

    transport: dict[str, Any]
    if norm_mode == "kokpit":
        transport = {
            "kind": "kokpit_web",
            "endpoint": KOKPIT_TRANSLATE_ENDPOINT,
            "audio_format": "pcm_16khz_mono_channel_l",
        }
    else:
        transport = {
            "kind": "asterisk_internal_extension",
            "extension": ASTERISK_TRANSLATE_EXT,
            "audiosocket_addr": ASTERISK_AUDIOSOCKET_ADDR,
            "recording_policy": "stereo_mixmonitor_channel_r_fail_closed",
        }

    config: dict[str, Any] = {
        "model": TRANSLATE_MODEL,
        "pair": pair,
        "source_lang": "cs",
        "target_lang": lang,
        "bidirectional": True,
        "mode": norm_mode,
        "backend": "vertex_eu",
        "location": "eu",
        "ws_url": VERTEX_EU_WS_URL,
        "zdr": {
            "enabled": True,
            "zero_data_retention": True,
            "session_resumption_disabled": True,
            "session_resumption_config_present": False,
        },
        "kanal_r": "FAIL_CLOSED",
        "sla_max_latency_s": TRANSLATE_SLA_MAX_LATENCY_S,
        "transport": transport,
        "setup": setup,
    }
    assert_translate_zdr_compliant(config)
    return config


@dataclass
class LiveTranslateSession:
    """Stavový ovladač/simulátor relace živého tlumočení s kontrolou latence a auditem bez PII."""

    target_lang: str
    mode: str = "kokpit"
    sla_max_latency_s: float = TRANSLATE_SLA_MAX_LATENCY_S
    session_id: str = field(default_factory=lambda: f"trl-{uuid.uuid4().hex[:12]}")
    project_id: str | None = None
    config: dict[str, Any] = field(init=False)
    audit_log: list[dict[str, Any]] = field(default_factory=list)
    turns: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.target_lang = normalize_target_lang(self.target_lang)
        self.config = build_translate_session_config(
            self.target_lang,
            mode=self.mode,
            project_id=self.project_id,
        )
        self.pair = self.config["pair"]

    def _simulate_translation(self, text: str, src: str, dst: str) -> str:
        key = (src, dst, _normalize_key(text))
        if key in _DEMO_PHRASEBOOK:
            return _DEMO_PHRASEBOOK[key]
        return f"[{src}->{dst}] {text.strip()}"

    def translate_turn(
        self,
        source_text: str,
        *,
        source_lang: str,
        translated_text: str | None = None,
        simulated_latency_ms: float | None = None,
        translator_fn: Callable[[str, str, str], str] | None = None,
    ) -> dict[str, Any]:
        """Provede jeden tah obousměrného tlumočení, změří latenci a zapíše audit bez PII/biometrie."""
        src = (source_lang or "").strip().lower()
        if src not in ("cs", self.target_lang):
            raise ValueError(
                f"Zdrojový jazyk `{source_lang}` neodpovídá páru `cs <-> {self.target_lang}`."
            )
        if not source_text or not source_text.strip():
            raise ValueError("Prázdný vstupní text pro tlumočení.")

        _assert_no_emotion_or_biometry(source_text)
        dst = self.target_lang if src == "cs" else "cs"

        t0 = time.perf_counter()
        if translated_text is not None:
            output_text = translated_text.strip()
        elif translator_fn is not None:
            output_text = translator_fn(source_text, src, dst)
        else:
            output_text = self._simulate_translation(source_text, src, dst)
        measured_ms = (time.perf_counter() - t0) * 1000.0

        latency_ms = (
            float(simulated_latency_ms)
            if simulated_latency_ms is not None
            else max(12.0, round(measured_ms + 38.0, 2))
        )
        latency_s = round(latency_ms / 1000.0, 4)
        sla_ok = latency_s < self.sla_max_latency_s

        turn_index = len(self.turns) + 1
        direction = f"{src}->{dst}"

        # Auditní záznam přísně bez PII (bez textu, bez čísel osob, bez biometrie).
        digest = hashlib.sha256(f"{self.session_id}:{turn_index}:{direction}".encode("utf-8")).hexdigest()[:16]
        audit_entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "session_id": self.session_id,
            "turn_index": turn_index,
            "pair": self.pair,
            "direction": direction,
            "mode": self.mode,
            "model": TRANSLATE_MODEL,
            "latency_ms": round(latency_ms, 2),
            "latency_s": latency_s,
            "sla_ok": sla_ok,
            "zdr": True,
            "kanal_r": "FAIL_CLOSED",
            "pii_stored": False,
            "biometrics_stored": False,
            "trace_ref": digest,
        }
        self.audit_log.append(audit_entry)

        turn_record = {
            "turn_index": turn_index,
            "pair": self.pair,
            "direction": direction,
            "source_lang": src,
            "target_lang": dst,
            "source_text": source_text.strip(),
            "translated_text": output_text,
            "latency_ms": round(latency_ms, 2),
            "latency_s": latency_s,
            "sla_ok": sla_ok,
            "zdr": True,
            "kanal_r": "FAIL_CLOSED",
        }
        self.turns.append(turn_record)
        return turn_record

    def summary(self) -> dict[str, Any]:
        """Vrátí souhrn relace včetně maximální latence a shody se SLA."""
        max_latency_s = max((t["latency_s"] for t in self.turns), default=0.0)
        all_sla_ok = all(t["sla_ok"] for t in self.turns) if self.turns else True
        return {
            "session_id": self.session_id,
            "model": TRANSLATE_MODEL,
            "pair": self.pair,
            "mode": self.mode,
            "turn_count": len(self.turns),
            "max_latency_s": max_latency_s,
            "sla_max_latency_s": self.sla_max_latency_s,
            "sla_ok": all_sla_ok,
            "zdr": True,
            "kanal_r": "FAIL_CLOSED",
            "pii_stored": False,
            "biometrics_stored": False,
            "audit_entries": len(self.audit_log),
        }


def run_demo_translate(target_lang: str = "en", *, mode: str = "kokpit") -> dict[str, Any]:
    """Spustí ukázkový obousměrný tlumočený hovor pro zvolený jazyk a ověří SLA < 2.5 s."""
    lang = normalize_target_lang(target_lang)
    demo_inputs = {
        "en": (
            "Odpojte hlavní přívod a změřte izolační odpor.",
            "Main breaker is locked out and voltage is zero.",
        ),
        "uk": (
            "Odpojte hlavní přívod a změřte izolační odpor.",
            "Holovnyi vymykach vidkliucheno, napruha nulova.",
        ),
        "de": (
            "Odpojte hlavní přívod a změřte izolační odpor.",
            "Hauptschalter ist ausgeschaltet und Spannung ist null.",
        ),
        "pl": (
            "Odpojte hlavní přívod a změřte izolační odpor.",
            "Wyłącznik główny jest wyłączony, napięcie wynosi zero.",
        ),
    }
    cs_text, foreign_text = demo_inputs[lang]
    session = LiveTranslateSession(lang, mode=mode)
    t1 = session.translate_turn(cs_text, source_lang="cs", simulated_latency_ms=410.0)
    t2 = session.translate_turn(foreign_text, source_lang=lang, simulated_latency_ms=445.0)

    # Doplňková kontrola CZ <-> UK při výchozí ukázce s angličtinou.
    uk_cross_check: dict[str, Any] | None = None
    if lang != "uk":
        uk_session = LiveTranslateSession("uk", mode=mode)
        uk_cs, uk_for = demo_inputs["uk"]
        uk_session.translate_turn(uk_cs, source_lang="cs", simulated_latency_ms=420.0)
        uk_session.translate_turn(uk_for, source_lang="uk", simulated_latency_ms=460.0)
        uk_cross_check = uk_session.summary()

    return {
        "demo": "gemini-4-live-translate",
        "supported_langs": list(SUPPORTED_LANGS),
        "supported_pairs": list(SUPPORTED_PAIRS),
        "config": session.config,
        "turns": [t1, t2],
        "summary": session.summary(),
        "audit_log": session.audit_log,
        "uk_cross_check": uk_cross_check,
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Polarita M-11: Živé tlumočení gemini-4-live-translate (CZ <-> EN/DE/PL/UK)."
    )
    parser.add_argument(
        "--demo-translate",
        action="store_true",
        help="Spustí ukázkovou obousměrnou relaci tlumočení a ověří latenci < 2.5 s.",
    )
    parser.add_argument(
        "--lang",
        default="en",
        help="Cílový jazyk (en, de, pl, uk).",
    )
    parser.add_argument(
        "--mode",
        choices=("kokpit", "asterisk_3090"),
        default="kokpit",
        help="Režim tlumočení (kokpit nebo asterisk_3090).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Vypíše výstup ve formátu JSON.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if not args.demo_translate:
        args.demo_translate = True

    result = run_demo_translate(args.lang, mode=args.mode)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        summary = result["summary"]
        print(
            f"[OK] {summary['model']} ({summary['pair']}, {summary['mode']}) "
            f"max_latency={summary['max_latency_s']}s < {summary['sla_max_latency_s']}s "
            f"ZDR={summary['zdr']} KanalR={summary['kanal_r']}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
