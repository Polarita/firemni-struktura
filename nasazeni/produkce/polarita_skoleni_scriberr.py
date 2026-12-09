#!/usr/bin/env python3
"""Školicí středisko, Moodle učebny, ConfBridge porady a Waitlist kurzů (krok M-22, Polarita-3.35).

Čistý Python 3.10+ (pouze standardní knihovna, bez externích závislostí).
Implementuje kompletní orchestraci a lokální ověření kroku M-22:
1. Konfigurace `Asterisk ConfBridge` (`8000`) a 2-stopého záznamu fyzické učebny:
   - `render_confbridge_dialplan`: generuje `/etc/asterisk/extensions_confbridge_8000.conf`
     pro nahrávání vybraných interních porad s povinným úvodním upozorněním.
   - `build_classroom_capture_spec`: specifikace 2-stopého stereo záznamu učebny
     (`stopa_L = klopový mikrofon lektora`, `stopa_R = směrový mikrofon sálu`).
2. 100 % lokální air-gap pipeline `Scriberr` (`LocalAirgapScriberrPipeline`):
   - Zpracovává záznamy v síťové zóně `sandbox_airgap` nad `NVIDIA Parakeet-TDT-0.6B-v3`
     s vlastním elektro slovníčkem (ČSN, revize, rozváděče) a přísným air-gap zámkem
     (`cloud_bytes_sent == 0`, jakýkoli cloudový endpoint vyhodí `AirgapCloudViolationError`).
   - Anonymní diarizace (`SPEAKER_00`, `SPEAKER_01`, ...) s tvrdými bezpečnostními zámky:
     * `biometrics_stored == False` (uložení hlasového otisku vyhodí `BiometricsForbiddenError`),
     * `Kanál R = FAIL_CLOSED` (emoční nebo stresová analýza vyhodí `KanalRFailClosedError`).
3. Generátor validních `.vtt` titulků (`generate_webvtt`) pro `Moodle` (`akademie.polarita.cz`)
   s přesnými časovými kódy `HH:MM:SS.mmm --> HH:MM:SS.mmm` a anonymními mluvčími.
4. Generátor strukturovaného zápisu porady (`build_meeting_minutes_bundle`) pro `Vault`
   (Markdown), `Zulip` (souhrn do kanálu) a `Vikunja` (akční úkoly s rolí a termínem).
5. Čekací listina na kurzy (`CourseWaitlistService`) pro `Moodle` a web:
   - Řízení kapacity termínu (`max_capacity`), FIFO fronta při naplnění (`WAITLISTED`),
     automatická časově omezená nabídka uvolněného místa prvnímu v pořadí (`OFFERED` -> `CONFIRMED`)
     včetně kaskádního přechodu na dalšího při expiraci a ochrany proti duplicitním zápisům.
6. CLI (`--demo-dod --json`): kompletní deterministické ověření DoD kroku M-22.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import ipaddress
import json
import math
import re
import sys
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

VERSION = "3.35"
RELEASE_TAG = "Polarita-3.35"
PRAGUE_TZ = ZoneInfo("Europe/Prague")

CONFBRIDGE_ROOM = "8000"
CONFBRIDGE_DIALPLAN_PATH = "/etc/asterisk/extensions_confbridge_8000.conf"
CONFBRIDGE_MONITOR_DIR = "/var/spool/asterisk/monitor/confbridge"
CONFBRIDGE_NOTICE_SOUND = "polarita/confbridge-8000-upozorneni-zaznam"

CLASSROOM_DROPZONE_DIR = "/srv/polarita/sandbox_airgap/scriberr/dropzone"
PARAKEET_MODEL_NAME = "NVIDIA Parakeet-TDT-0.6B-v3"
PARAKEET_MODEL_DIR = "/opt/parakeet-model"
AIRGAP_NETWORK_ZONE = "sandbox_airgap"
MOODLE_BASE_URL = "https://akademie.polarita.cz"
ACADEMY_DB_NAME = "db_akademie"

ALLOWED_ZULIP_CHANNELS: frozenset[str] = frozenset({
    "#11-vedeni",
    "#12-marketing",
    "#13-eshop-a-nakup",
    "#14-elektro-a-zakazky",
    "#15-pravo-a-normy",
    "#16-finance-a-kancelar",
    "#17-it-secops",
    "#18-hr-a-teren",
})

CANON_AGENT_ROLES: dict[str, dict[str, str]] = {
    "3403": {"sysid": "revizak", "name": "Lukáš Král", "office": "14"},
    "3404": {"sysid": "skolitel", "name": "Martin Pokorný", "office": "14"},
    "3501": {"sysid": "pravni-specialista", "name": "Tereza Jelínková", "office": "15"},
    "3701": {"sysid": "programator", "name": "Ondřej Němec", "office": "17"},
    "3703": {"sysid": "spravce-site", "name": "Michal Vlček", "office": "17"},
}

TRACK_L_DESCRIPTION = "klopový mikrofon lektora"
TRACK_R_DESCRIPTION = "směrový mikrofon sálu"

ELEKTRO_CUSTOM_VOCABULARY: tuple[str, ...] = (
    "ČSN",
    "revize",
    "výchozí revize",
    "pravidelná revize",
    "revizní zpráva",
    "rozváděč",
    "hlavní rozváděč",
    "proudový chránič",
    "jistič",
    "přepěťová ochrana",
    "izolační odpor",
    "impedanční smyčka",
    "uzemnění",
    "hromosvod",
    "ochranný vodič",
    "fázový vodič",
    "svorkovnice",
    "hlavní vypínač",
    "elektrotechnik",
    "vedoucí elektrotechnik",
    "Moodle",
    "ConfBridge",
)

# Deterministické opravy častých přeslechů v elektro odborné češtině.
_VOCAB_CORRECTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bčsn\b", re.IGNORECASE), "ČSN"),
    (re.compile(r"\brozvaděč(e|i|ů|em|ích)?\b", re.IGNORECASE), lambda m: f"rozváděč{m.group(1) or ''}"),  # type: ignore[arg-type]
    (re.compile(r"\bproudovy chranic\b", re.IGNORECASE), "proudový chránič"),
    (re.compile(r"\bizolacni odpor\b", re.IGNORECASE), "izolační odpor"),
    (re.compile(r"\bimpedancni smycka\b", re.IGNORECASE), "impedanční smyčka"),
    (re.compile(r"\brevize rozvadecu\b", re.IGNORECASE), "revize rozváděčů"),
    (re.compile(r"\bmoodle\b", re.IGNORECASE), "Moodle"),
)

SPEAKER_LABEL_RE = re.compile(r"^SPEAKER_\d{2,}$")

_FORBIDDEN_BIOMETRY_TOKENS: tuple[str, ...] = (
    "voiceprint",
    "voice_profile",
    "hlasovy_otisk",
    "hlasový otisk",
    "biometr",
    "embedding",
    "mfcc",
    "xvector",
    "ecapa",
    "persist_speaker",
)

_FORBIDDEN_EMOTION_TOKENS: tuple[str, ...] = (
    "emotion",
    "emoce",
    "emocni",
    "emoční",
    "frustration",
    "stres",
    "stress",
    "sentiment",
    "nalada",
    "nálada",
    "mood",
    "tone",
    "affect_score",
    "arousal",
    "valence",
)

_AMBIGUOUS_BOUNDARY_TOKENS = frozenset({"mood", "tone"})


def _contains_forbidden_token(text: str, tokens: tuple[str, ...]) -> bool:
    """Detekuje zakázané biometrické/emoční pojmy bez kolize např. `mood` vs `moodle`."""
    raw = str(text)
    low = raw.casefold()
    for tok in tokens:
        if tok in _AMBIGUOUS_BOUNDARY_TOKENS:
            if re.search(rf"(?:(?<![A-Za-z])|(?<=[a-z])(?=[A-Z])){re.escape(tok)}(?:(?![a-z])|(?=[A-Z]))", raw):
                return True
            if re.search(rf"(?<![A-Za-z]){re.escape(tok.upper())}(?![A-Za-z])", raw):
                return True
        elif tok in low:
            return True
    return False


class ScriberrSecurityError(PermissionError):
    """Základní bezpečnostní výjimka modulu M-22 Scriberr."""


class AirgapCloudViolationError(ScriberrSecurityError):
    """Vyhozeno při jakémkoli pokusu o komunikaci s cloudem mimo sandbox_airgap."""


class BiometricsForbiddenError(ScriberrSecurityError):
    """Vyhozeno při pokusu o uložení hlasového otisku nebo biometrického profilu."""


class KanalRFailClosedError(ScriberrSecurityError):
    """Vyhozeno při pokusu o emoční nebo stresovou analýzu studentů či lektorů."""


class WaitlistError(ValueError):
    """Základní validační chyba čekací listiny kurzů."""


class DuplicateEnrollmentError(WaitlistError):
    """Vyhozeno při pokusu o duplicitní zápis účastníka do stejného termínu kurzu."""


class OfferExpiredError(WaitlistError):
    """Vyhozeno při pokusu potvrdit nabídku uvolněného místa po jejím vypršení."""


def _sha256_hex(payload: Any) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _ensure_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_iso_prague(dt: datetime) -> str:
    return dt.astimezone(PRAGUE_TZ).isoformat()


def _validate_dialplan_token(value: str, field_name: str) -> str:
    """Odmítne prázdné hodnoty a znaky `\\n`, `\\r`, `;` v parametrech Asterisk dialplánu."""
    cleaned = str(value).strip()
    if not cleaned or any(ch in cleaned for ch in ("\n", "\r", ";")):
        raise ValueError(f"Neplatný parametr dialplánu `{field_name}`.")
    return cleaned


def render_confbridge_dialplan(
    *,
    room: str = CONFBRIDGE_ROOM,
    record_selected: bool = True,
    notice_sound: str = CONFBRIDGE_NOTICE_SOUND,
    monitor_dir: str = CONFBRIDGE_MONITOR_DIR,
    bridge_profile: str = "polarita_porada_bridge",
    user_profile: str = "polarita_porada_user",
) -> str:
    """Vygeneruje `/etc/asterisk/extensions_confbridge_8000.conf` pro konferenční místnost `8000`.

    Podporuje nahrávání vybraných porad s povinným úvodním upozorněním účastníků
    a předáním záznamu do lokální fronty `Scriberr` v síťové zóně `sandbox_airgap`
    bez hlasových otisků a bez emoční analýzy (`Kanál R = FAIL_CLOSED`).
    """
    clean_room = str(room).strip()
    if not re.fullmatch(r"\d{4}", clean_room):
        raise ValueError(f"Číslo konferenční místnosti musí být 4místné, zjištěno: {room!r}")
    clean_notice = _validate_dialplan_token(notice_sound, "notice_sound")
    clean_monitor_dir = _validate_dialplan_token(monitor_dir, "monitor_dir").rstrip("/") or CONFBRIDGE_MONITOR_DIR
    clean_bridge_profile = _validate_dialplan_token(bridge_profile, "bridge_profile")
    clean_user_profile = _validate_dialplan_token(user_profile, "user_profile")

    record_flag = "1" if record_selected else "0"
    lines = [
        "; =============================================================================",
        f"; POLARITA s.r.o. — ASTERISK CONFBRIDGE ({clean_room}) A ZAZNAM VYBRANYCH PORAD",
        f"; Soubor: {CONFBRIDGE_DIALPLAN_PATH}",
        f"; Verze navrhu: {VERSION} | Zona zpracovani: {AIRGAP_NETWORK_ZONE} | Kanal R = FAIL_CLOSED",
        "; Zapisy: Vault (Markdown), Zulip (souhrn), Vikunja (akcni ukoly) — bez biometrie",
        "; =============================================================================",
        "",
        f"[confbridge-{clean_room}]",
        f"; Konferencni mistnost {clean_room} s uvodnim upozornenim na nahravani vybrane porady",
        f"exten => {clean_room},1,NoOp(ConfBridge {clean_room} od ${{CALLERID(all)}} | record={record_flag})",
        " same => n,Answer()",
        " same => n,Wait(0.3)",
        f" same => n,Set(CONF_REC_ENABLED=${{IF($[${{LEN(${{CONF_RECORD_OVERRIDE}})}} > 0]?${{CONF_RECORD_OVERRIDE}}:{record_flag})}})",
        f" same => n,Set(CONF_BASENAME={clean_monitor_dir}/confbridge-{clean_room}-${{STRFTIME(${{EPOCH}},,%Y%m%d-%H%M%S)}}-${{UNIQUEID}})",
        " same => n,GotoIf($[\"${CONF_REC_ENABLED}\" != \"1\"]?bez_zaznamu)",
        f" same => n,Playback({clean_notice})",
        " same => n,MixMonitor(${CONF_BASENAME}.wav,b)",
        " same => n,Set(CONFBRIDGE(bridge,record_conference)=no)",
        f" same => n(vstup),ConfBridge({clean_room},{clean_bridge_profile},{clean_user_profile})",
        " same => n,Hangup()",
        " same => n(bez_zaznamu),Playback(beep)",
        f" same => n,ConfBridge({clean_room},{clean_bridge_profile},{clean_user_profile})",
        " same => n,Hangup()",
        "",
    ]
    return "\n".join(lines)


def build_classroom_capture_spec(
    classroom_id: str = "UCEBNA-PRG-01",
    *,
    sample_rate_hz: int = 16000,
    dropzone_dir: str = CLASSROOM_DROPZONE_DIR,
) -> dict[str, Any]:
    """Vytvoří kanonickou specifikaci 2-stopého záznamu fyzické učebny pro `Moodle` (`M-22`)."""
    clean_id = classroom_id.strip()
    if not clean_id:
        raise ValueError("classroom_id nesmí být prázdné.")
    if sample_rate_hz not in (16000, 48000):
        raise ValueError("sample_rate_hz musí být 16000 nebo 48000 Hz.")

    return {
        "classroom_id": clean_id,
        "version": VERSION,
        "moodle_host": "akademie.polarita.cz",
        "moodle_base_url": MOODLE_BASE_URL,
        "academy_db": ACADEMY_DB_NAME,
        "capture_mode": "dual_track_stereo",
        "channels": 2,
        "container": "wav",
        "sample_format": "pcm_s16le",
        "sample_rate_hz": sample_rate_hz,
        "stopa_L": TRACK_L_DESCRIPTION,
        "stopa_R": TRACK_R_DESCRIPTION,
        "tracks": {
            "stopa_L": {
                "channel_index": 0,
                "label": TRACK_L_DESCRIPTION,
                "role": "lektor",
                "default_speaker": "SPEAKER_00",
                "purpose": "Čistý přepis výkladu lektora bez přeslechů ze sálu.",
            },
            "stopa_R": {
                "channel_index": 1,
                "label": TRACK_R_DESCRIPTION,
                "role": "sal_dotazy",
                "default_speaker": "SPEAKER_01",
                "purpose": "Dotazy a diskuse účastníků ze sálu (anonymní diarizace).",
            },
        },
        "dropzone_dir": dropzone_dir.rstrip("/"),
        "processing_zone": AIRGAP_NETWORK_ZONE,
        "stt_model": PARAKEET_MODEL_NAME,
        "cloud_egress_allowed": False,
        "cloud_bytes_sent": 0,
        "biometrics_stored": False,
        "emotion_metrics_stored": False,
        "kanal_r": "FAIL_CLOSED",
    }


def format_vtt_timestamp(seconds: float) -> str:
    """Převede čas v sekundách na přesný WebVTT časový kód `HH:MM:SS.mmm`."""
    if seconds < 0:
        raise ValueError(f"Čas titulku nesmí být záporný: {seconds}")
    total_ms = int(round(float(seconds) * 1000))
    ms = total_ms % 1000
    total_s = total_ms // 1000
    hours, rem_s = divmod(total_s, 3600)
    minutes, secs = divmod(rem_s, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{ms:03d}"


def _validate_anonymous_speaker(speaker: str) -> str:
    clean = (speaker or "").strip()
    if not SPEAKER_LABEL_RE.fullmatch(clean):
        raise BiometricsForbiddenError(
            f"Povolen pouze anonymní identifikátor mluvčího `SPEAKER_XX`, zjištěno: {speaker!r}."
        )
    return clean


def generate_webvtt(
    segments: Sequence[Mapping[str, Any]],
    *,
    include_speaker_tag: bool = True,
) -> str:
    """Vygeneruje validní `.vtt` titulky pro `Moodle` (`akademie.polarita.cz`).

    Vynucuje hlavičku `WEBVTT`, chronologické časové kódy `HH:MM:SS.mmm --> HH:MM:SS.mmm`
    a přísně anonymní označení mluvčích (`SPEAKER_00`, `SPEAKER_01`, ...).
    """
    if not segments:
        raise ValueError("Nelze vygenerovat WebVTT titulky z prázdného seznamu segmentů.")

    blocks: list[str] = ["WEBVTT", ""]
    prev_start = -1.0

    for idx, seg in enumerate(segments, start=1):
        start_s = float(seg["start_s"])
        end_s = float(seg["end_s"])
        if start_s < 0 or end_s <= start_s:
            raise ValueError(
                f"Neplatný časový interval v segmentu {idx}: start_s={start_s}, end_s={end_s}"
            )
        if start_s < prev_start:
            raise ValueError(
                f"Segment {idx} není chronologicky seřazen: {start_s} < {prev_start}"
            )
        prev_start = start_s

        speaker = _validate_anonymous_speaker(str(seg.get("speaker", "")))
        text = " ".join(str(seg.get("text", "")).split())
        if not text:
            raise ValueError(f"Segment {idx} má prázdný text titulku.")

        start_tc = format_vtt_timestamp(start_s)
        end_tc = format_vtt_timestamp(end_s)
        cue_text = f"<v {speaker}>{text}" if include_speaker_tag else text
        blocks.append(f"{idx}")
        blocks.append(f"{start_tc} --> {end_tc}")
        blocks.append(cue_text)
        blocks.append("")

    return "\n".join(blocks).rstrip() + "\n"


def _apply_elektro_vocabulary(text: str) -> tuple[str, list[str]]:
    """Normalizuje odborné elektro pojmy podle firemního slovníčku a vrátí nalezené termíny."""
    updated = " ".join((text or "").split())
    for pattern, repl in _VOCAB_CORRECTIONS:
        updated = pattern.sub(repl, updated)
    lowered = updated.casefold()
    hits = [term for term in ELEKTRO_CUSTOM_VOCABULARY if term.casefold() in lowered]
    return updated, hits


class LocalAirgapScriberrPipeline:
    """100 % lokální air-gap pipeline `Scriberr` v zóně `sandbox_airgap`.

    Zpracovává 2-stopé záznamy fyzických učeben i nahrávky `ConfBridge 8000`
    nad lokálním modelem `NVIDIA Parakeet-TDT-0.6B-v3` bez odeslání jediného
    bajtu do cloudu (`cloud_bytes_sent == 0`), bez ukládání hlasových otisků
    (`biometrics_stored == False`) a se zámkem `Kanál R = FAIL_CLOSED`.
    """

    def __init__(
        self,
        *,
        network_zone: str = AIRGAP_NETWORK_ZONE,
        model_name: str = PARAKEET_MODEL_NAME,
        model_dir: str = PARAKEET_MODEL_DIR,
        custom_vocabulary: Sequence[str] = ELEKTRO_CUSTOM_VOCABULARY,
    ) -> None:
        if network_zone != AIRGAP_NETWORK_ZONE:
            raise AirgapCloudViolationError(
                f"Scriberr smí běžet výhradně v zóně `{AIRGAP_NETWORK_ZONE}`, nikoli `{network_zone}`."
            )
        self.network_zone = network_zone
        self.model_name = model_name
        self.model_dir = model_dir
        self.custom_vocabulary: tuple[str, ...] = tuple(custom_vocabulary)
        self.cloud_bytes_sent: int = 0
        self.biometrics_stored: bool = False
        self.emotion_metrics_stored: bool = False
        self.kanal_r: str = "FAIL_CLOSED"

    def validate_airgap_endpoint(self, endpoint: str | None) -> str:
        """Ověří, že cílový endpoint zůstává v lokálním air-gapu (`0 B` do cloudu)."""
        if endpoint is None or not str(endpoint).strip():
            return f"local://{self.network_zone}/scriberr"

        raw = str(endpoint).strip()
        if raw.startswith("//"):
            raise AirgapCloudViolationError(
                f"Air-gap zámek odmítl protocol-relative URL `{raw}` mimo `{AIRGAP_NETWORK_ZONE}`."
            )
        parsed = urlsplit(raw)
        scheme = parsed.scheme.lower()
        if scheme == "file":
            if parsed.netloc not in ("", "localhost"):
                raise AirgapCloudViolationError(
                    f"Air-gap zámek odmítl vzdálený file:// endpoint `{raw}`."
                )
            return raw
        if scheme in ("local", "unix", ""):
            if scheme == "" and not raw.startswith("/"):
                raise AirgapCloudViolationError(
                    f"Nepovolený ne-lokální cíl `{raw}` mimo `{AIRGAP_NETWORK_ZONE}`."
                )
            if parsed.netloc not in ("", "localhost", self.network_zone):
                raise AirgapCloudViolationError(
                    f"Air-gap zámek odmítl nelokální endpoint `{raw}`."
                )
            return raw

        if scheme in ("http", "https", "ws", "wss"):
            host = (parsed.hostname or "").strip().lower()
            if host in ("localhost", "127.0.0.1", "::1"):
                return raw
            try:
                ip_obj = ipaddress.ip_address(host)
                if ip_obj.is_loopback:
                    return raw
            except ValueError:
                pass
            raise AirgapCloudViolationError(
                f"Air-gap zámek zablokoval cloudový/síťový endpoint `{raw}` (`cloud_bytes_sent == 0`)."
            )

        raise AirgapCloudViolationError(
            f"Nepodporované schéma endpointu `{raw}` v air-gap pipeline."
        )

    def _assert_security_locks(
        self,
        *,
        endpoint: str | None = None,
        store_biometrics: bool = False,
        analyze_emotions: bool = False,
        requested_cloud_bytes: int = 0,
        extra_options: Mapping[str, Any] | None = None,
        raw_segments: Sequence[Mapping[str, Any]] | None = None,
    ) -> str:
        resolved_endpoint = self.validate_airgap_endpoint(endpoint)
        if int(requested_cloud_bytes) != 0:
            raise AirgapCloudViolationError(
                "Pokus o odeslání dat do cloudu (`cloud_bytes_sent != 0`) byl zablokován."
            )
        if store_biometrics:
            raise BiometricsForbiddenError(
                "Ukládání hlasových otisků / biometrie mluvčích je přísně zakázáno (`biometrics_stored=False`)."
            )
        if analyze_emotions:
            raise KanalRFailClosedError(
                "Kanál R = FAIL_CLOSED: emoční a stresová analýza studentů i lektorů je zakázána."
            )

        if extra_options:
            for key, val in extra_options.items():
                key_s = str(key)
                val_s = str(val)
                if _contains_forbidden_token(key_s, _FORBIDDEN_BIOMETRY_TOKENS) or _contains_forbidden_token(val_s, _FORBIDDEN_BIOMETRY_TOKENS):
                    if val not in (False, None, "", 0, "disabled", "false"):
                        raise BiometricsForbiddenError(
                            f"Biometrická volba `{key}` je zakázána (`biometrics_stored=False`)."
                        )
                if _contains_forbidden_token(key_s, _FORBIDDEN_EMOTION_TOKENS) or _contains_forbidden_token(val_s, _FORBIDDEN_EMOTION_TOKENS):
                    if val not in (False, None, "", 0, "FAIL_CLOSED", "disabled", "false"):
                        raise KanalRFailClosedError(
                            f"Kanál R = FAIL_CLOSED blokuje volbu `{key}`."
                        )

        if raw_segments:
            for raw in raw_segments:
                for key, val in raw.items():
                    key_s = str(key)
                    if _contains_forbidden_token(key_s, _FORBIDDEN_BIOMETRY_TOKENS):
                        raise BiometricsForbiddenError(
                            f"Vstupní segment nesmí obsahovat biometrické pole `{key}`."
                        )
                    if _contains_forbidden_token(key_s, _FORBIDDEN_EMOTION_TOKENS):
                        raise KanalRFailClosedError(
                            f"Kanál R = FAIL_CLOSED odmítl segment s emočním polem `{key}`."
                        )
                    if key_s != "text" and val not in (False, None, "", 0, "FAIL_CLOSED", "disabled", "false"):
                        val_s = str(val)
                        if _contains_forbidden_token(val_s, _FORBIDDEN_BIOMETRY_TOKENS):
                            raise BiometricsForbiddenError(
                                f"Vstupní segment nesmí obsahovat biometrickou hodnotu v poli `{key}`."
                            )
                        if _contains_forbidden_token(val_s, _FORBIDDEN_EMOTION_TOKENS):
                            raise KanalRFailClosedError(
                                f"Kanál R = FAIL_CLOSED odmítl segment s emoční hodnotou v poli `{key}`."
                            )
        return resolved_endpoint

    def _diarize_segments(
        self,
        raw_segments: Sequence[Mapping[str, Any]],
        *,
        source_kind: str,
    ) -> list[dict[str, Any]]:
        """Přiřadí striktně anonymní štítky `SPEAKER_00`, `SPEAKER_01`, ... bez voiceprintů."""
        cluster_map: dict[str, str] = {}
        next_idx = 0

        if source_kind == "classroom_dual_track":
            cluster_map["stopa_L"] = "SPEAKER_00"
            cluster_map["L"] = "SPEAKER_00"
            next_idx = 1

        processed: list[dict[str, Any]] = []
        all_vocab_hits: list[str] = []

        for raw in raw_segments:
            start_s = float(raw["start_s"])
            end_s = float(raw["end_s"])
            track = str(raw.get("track", "stopa_L" if source_kind == "classroom_dual_track" else "mono"))
            raw_speaker = str(raw.get("speaker_cluster") or raw.get("speaker") or track)

            if SPEAKER_LABEL_RE.fullmatch(raw_speaker):
                anon_speaker = raw_speaker
            elif source_kind == "classroom_dual_track" and track in ("stopa_L", "L"):
                anon_speaker = "SPEAKER_00"
            else:
                if raw_speaker not in cluster_map:
                    if source_kind == "classroom_dual_track" and next_idx == 0:
                        next_idx = 1
                    cluster_map[raw_speaker] = f"SPEAKER_{next_idx:02d}"
                    next_idx += 1
                anon_speaker = cluster_map[raw_speaker]

            norm_text, hits = _apply_elektro_vocabulary(str(raw.get("text", "")))
            for term in hits:
                if term not in all_vocab_hits:
                    all_vocab_hits.append(term)

            processed.append({
                "start_s": round(start_s, 3),
                "end_s": round(end_s, 3),
                "track": track,
                "speaker": anon_speaker,
                "text": norm_text,
                "vocab_hits": hits,
            })

        processed.sort(key=lambda item: (item["start_s"], item["end_s"]))
        return processed

    def transcribe_recording(
        self,
        *,
        recording_id: str,
        source_kind: str,
        raw_segments: Sequence[Mapping[str, Any]],
        duration_s: float | None = None,
        endpoint: str | None = None,
        store_biometrics: bool = False,
        analyze_emotions: bool = False,
        requested_cloud_bytes: int = 0,
        extra_options: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Spustí lokální přepis a anonymní diarizaci nad předaným záznamem."""
        resolved_endpoint = self._assert_security_locks(
            endpoint=endpoint,
            store_biometrics=store_biometrics,
            analyze_emotions=analyze_emotions,
            requested_cloud_bytes=requested_cloud_bytes,
            extra_options=extra_options,
            raw_segments=raw_segments,
        )
        if source_kind not in ("classroom_dual_track", "confbridge_8000"):
            raise ValueError(f"Nepodporovaný source_kind: {source_kind!r}")

        segments = self._diarize_segments(raw_segments, source_kind=source_kind)
        if not segments:
            raise ValueError("Záznam neobsahuje žádné řečové segmenty ke zpracování.")

        inferred_duration = max(seg["end_s"] for seg in segments)
        final_duration = float(duration_s) if duration_s is not None else inferred_duration
        if final_duration < inferred_duration:
            raise ValueError(
                f"Deklarovaná délka záznamu ({final_duration}s) je menší než konec posledního segmentu ({inferred_duration}s)."
            )

        speakers = sorted({seg["speaker"] for seg in segments})
        vocab_matched = sorted({term for seg in segments for term in seg["vocab_hits"]})

        result: dict[str, Any] = {
            "recording_id": recording_id,
            "source_kind": source_kind,
            "network_zone": self.network_zone,
            "endpoint": resolved_endpoint,
            "model": self.model_name,
            "model_dir": self.model_dir,
            "duration_seconds": round(final_duration, 3),
            "cloud_bytes_sent": 0,
            "biometrics_stored": False,
            "emotion_metrics_stored": False,
            "kanal_r": "FAIL_CLOSED",
            "anonymous_speakers": speakers,
            "vocab_terms_matched": vocab_matched,
            "segments": segments,
        }
        if source_kind == "classroom_dual_track":
            result["webvtt"] = generate_webvtt(segments)
        result["audit_sha256"] = _sha256_hex({
            "recording_id": recording_id,
            "duration_seconds": result["duration_seconds"],
            "speakers": speakers,
            "segment_count": len(segments),
            "cloud_bytes_sent": 0,
            "biometrics_stored": False,
            "kanal_r": "FAIL_CLOSED",
        })
        return result


def _extract_action_items_from_segments(
    segments: Sequence[Mapping[str, Any]],
    *,
    default_due_date: str,
) -> list[dict[str, Any]]:
    """Deterministicky extrahuje akční úkoly pro `Vikunja` ze segmentů porady."""
    cue_re = re.compile(r"\b(úkol|zajistí|připraví|doplní|ověří|odešle|zkontroluje)\b", re.IGNORECASE)
    due_re = re.compile(r"\bdo\s+(\d{4}-\d{2}-\d{2})\b")
    role_re = re.compile(r"\b(3403|3404|3501|3701|3703)\b")

    items: list[dict[str, Any]] = []
    for idx, seg in enumerate(segments, start=1):
        text = str(seg.get("text", "")).strip()
        if not text or not cue_re.search(text):
            continue
        due_match = due_re.search(text)
        role_match = role_re.search(text)
        owner_id = role_match.group(1) if role_match else "3404"
        role_info = CANON_AGENT_ROLES.get(owner_id, {"sysid": "skolitel", "name": "Martin Pokorný"})
        items.append({
            "task_id": f"VIK-M22-{idx:03d}",
            "title": text[:160],
            "owner_agent": owner_id,
            "owner_role": role_info["sysid"],
            "owner_label": f"{owner_id} ({role_info['sysid']})",
            "due_date": due_match.group(1) if due_match else default_due_date,
            "priority": "normal",
            "source_speaker": str(seg.get("speaker", "SPEAKER_00")),
            "status": "open",
        })
    return items


def build_meeting_minutes_bundle(
    transcription: Mapping[str, Any],
    *,
    meeting_id: str,
    title: str,
    meeting_date: str = "2026-12-09",
    zulip_channel: str = "#14-elektro-a-zakazky",
    zulip_topic: str | None = None,
    decisions: Sequence[str] | None = None,
    action_items: Sequence[Mapping[str, Any]] | None = None,
    default_due_date: str = "2026-12-16",
) -> dict[str, Any]:
    """Vygeneruje strukturovaný zápis porady z `ConfBridge 8000` pro `Vault`, `Zulip` a `Vikunja`."""
    if zulip_channel not in ALLOWED_ZULIP_CHANNELS:
        raise ValueError(
            f"Neznámý kanál Zulip `{zulip_channel}`; povoleno pouze {sorted(ALLOWED_ZULIP_CHANNELS)}."
        )
    if transcription.get("cloud_bytes_sent") != 0:
        raise AirgapCloudViolationError("Zápis porady vyžaduje 100 % lokální přepis (`cloud_bytes_sent == 0`).")
    if transcription.get("biometrics_stored") is not False:
        raise BiometricsForbiddenError("Zápis porady nesmí obsahovat uložené hlasové otisky.")
    if transcription.get("kanal_r") != "FAIL_CLOSED" or transcription.get("emotion_metrics_stored") is not False:
        raise KanalRFailClosedError("Kanál R musí zůstat FAIL_CLOSED bez emočních metrik.")

    segments = list(transcription.get("segments") or [])
    for idx, seg in enumerate(segments):
        _validate_anonymous_speaker(str(seg.get("speaker") or ""))
        start_s = float(seg["start_s"])
        end_s = float(seg["end_s"])
        if not (math.isfinite(start_s) and math.isfinite(end_s)) or start_s < 0 or end_s <= start_s:
            raise ValueError(
                f"Segment #{idx} má neplatný časový interval (start_s={start_s}, end_s={end_s})."
            )
    speakers = [_validate_anonymous_speaker(str(s)) for s in transcription.get("anonymous_speakers", [])]
    decision_list = [str(d).strip() for d in (decisions or ()) if str(d).strip()]

    if action_items is not None:
        vikunja_tasks: list[dict[str, Any]] = []
        for idx, item in enumerate(action_items, start=1):
            owner_agent = str(item.get("owner_agent", "3404")).strip()
            role_info = CANON_AGENT_ROLES.get(owner_agent, {"sysid": str(item.get("owner_role", "skolitel"))})
            due_date = str(item.get("due_date", default_due_date)).strip()
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", due_date):
                raise ValueError(f"Neplatný termín úkolu Vikunja: {due_date!r}")
            task_title = str(item.get("title", "")).strip()
            if not task_title:
                raise ValueError("Akční úkol Vikunja nesmí mít prázdný název.")
            vikunja_tasks.append({
                "task_id": str(item.get("task_id") or f"VIK-M22-{idx:03d}"),
                "title": task_title,
                "owner_agent": owner_agent,
                "owner_role": str(item.get("owner_role") or role_info["sysid"]),
                "owner_label": f"{owner_agent} ({item.get('owner_role') or role_info['sysid']})",
                "due_date": due_date,
                "priority": str(item.get("priority", "normal")),
                "source_room": CONFBRIDGE_ROOM,
                "meeting_id": meeting_id,
                "status": "open",
            })
    else:
        vikunja_tasks = _extract_action_items_from_segments(segments, default_due_date=default_due_date)
        for task in vikunja_tasks:
            task["source_room"] = CONFBRIDGE_ROOM
            task["meeting_id"] = meeting_id

    if not decision_list:
        decision_list = [
            "Pokračovat v lokálním přepisu učeben a porad v sandbox_airgap bez biometrie a emoční analýzy."
        ]

    vault_lines = [
        f"# Zápis porady {meeting_id} — {title}",
        "",
        f"- **Datum:** {meeting_date}",
        f"- **Místnost:** Asterisk `ConfBridge` `{CONFBRIDGE_ROOM}`",
        f"- **Zóna zpracování:** `{AIRGAP_NETWORK_ZONE}` (`{PARAKEET_MODEL_NAME}`)",
        "- **cloud_bytes_sent:** `0`",
        "- **biometrics_stored:** `false`",
        "- **emotion_metrics_stored:** `false`",
        "- **kanal_r:** `FAIL_CLOSED`",
        f"- **Anonymní mluvčí:** {', '.join(speakers)}",
        "",
        "## Rozhodnutí",
    ]
    for dec in decision_list:
        vault_lines.append(f"- {dec}")

    vault_lines.extend([
        "",
        "## Akční úkoly (`Vikunja`)",
        "| ID | Úkol | Odpovědná role | Termín |",
        "| :--- | :--- | :--- | :--- |",
    ])
    for task in vikunja_tasks:
        vault_lines.append(
            f"| {task['task_id']} | {task['title']} | {task['owner_label']} | {task['due_date']} |"
        )

    vault_lines.extend(["", "## Anonymizovaný přepis"])
    for seg in segments:
        tc = format_vtt_timestamp(float(seg["start_s"]))
        vault_lines.append(f"- `[{tc}]` **{seg['speaker']}**: {seg['text']}")

    vault_markdown = "\n".join(vault_lines).rstrip() + "\n"

    topic = zulip_topic or f"porada-{CONFBRIDGE_ROOM}-{meeting_id.lower()}"
    zulip_lines = [
        f"**Zápis porady `{meeting_id}` (`ConfBridge {CONFBRIDGE_ROOM}` · {meeting_date})**",
        f"Téma: {title}",
        "",
        "**Klíčová rozhodnutí:**",
    ]
    for dec in decision_list:
        zulip_lines.append(f"- {dec}")
    zulip_lines.append("")
    zulip_lines.append(f"**Úkoly předané do `Vikunja` ({len(vikunja_tasks)}):**")
    for task in vikunja_tasks:
        zulip_lines.append(f"- `{task['task_id']}` {task['title']} — **{task['owner_label']}** (do `{task['due_date']}`)")
    zulip_lines.append("")
    zulip_lines.append("_Ověřeno: 100 % lokální sandbox_airgap (`cloud_bytes_sent=0`, bez voiceprintů, Kanál R = FAIL_CLOSED)._")

    return {
        "meeting_id": meeting_id,
        "room": CONFBRIDGE_ROOM,
        "meeting_date": meeting_date,
        "cloud_bytes_sent": 0,
        "biometrics_stored": False,
        "emotion_metrics_stored": False,
        "kanal_r": "FAIL_CLOSED",
        "vault": {
            "path": f"porady/{meeting_date}-{meeting_id.lower()}.md",
            "format": "markdown",
            "markdown": vault_markdown,
        },
        "zulip": {
            "channel": zulip_channel,
            "topic": topic,
            "content": "\n".join(zulip_lines),
        },
        "vikunja": {
            "project": "polarita-porady-8000",
            "tasks_count": len(vikunja_tasks),
            "tasks": vikunja_tasks,
        },
    }


@dataclass
class WaitlistEntry:
    """Záznam účastníka v kapacitním a čekacím systému kurzu (`Moodle` / web)."""

    entry_id: str
    term_id: str
    participant_id: str
    email: str
    full_name: str
    source: str
    status: str  # CONFIRMED | WAITLISTED | OFFERED | CANCELLED | EXPIRED
    created_at: datetime
    waitlist_position: int | None = None
    offered_at: datetime | None = None
    offer_expires_at: datetime | None = None
    confirmed_at: datetime | None = None
    cancelled_at: datetime | None = None
    expired_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "term_id": self.term_id,
            "participant_id": self.participant_id,
            "email": self.email,
            "full_name": self.full_name,
            "source": self.source,
            "status": self.status,
            "waitlist_position": self.waitlist_position,
            "created_at": _format_iso_prague(self.created_at),
            "offered_at": _format_iso_prague(self.offered_at) if self.offered_at else None,
            "offer_expires_at": _format_iso_prague(self.offer_expires_at) if self.offer_expires_at else None,
            "confirmed_at": _format_iso_prague(self.confirmed_at) if self.confirmed_at else None,
            "cancelled_at": _format_iso_prague(self.cancelled_at) if self.cancelled_at else None,
            "expired_at": _format_iso_prague(self.expired_at) if self.expired_at else None,
        }


@dataclass
class CourseTerm:
    """Vypsaný termín kurzu Elektro Akademie Polarita (`Moodle` + web)."""

    term_id: str
    course_code: str
    title: str
    max_capacity: int
    offer_ttl_seconds: int = 24 * 3600
    entries: list[WaitlistEntry] = field(default_factory=list)
    fifo_queue: list[str] = field(default_factory=list)
    notifications: list[dict[str, Any]] = field(default_factory=list)


class CourseWaitlistService:
    """Správa kapacity kurzů a čekací listiny FIFO pro `Moodle` (`akademie.polarita.cz`) a web."""

    def __init__(self) -> None:
        self._terms: dict[str, CourseTerm] = {}
        self._seq: int = 0

    def _next_entry_id(self, term_id: str) -> str:
        self._seq += 1
        return f"WL-{term_id}-{self._seq:04d}"

    def create_term(
        self,
        *,
        term_id: str,
        course_code: str,
        title: str,
        max_capacity: int,
        offer_ttl_seconds: int = 24 * 3600,
    ) -> dict[str, Any]:
        """Založí termín kurzu s pevnou maximální kapacitou a TTL nabídky z waitlistu."""
        clean_id = term_id.strip()
        if not clean_id:
            raise WaitlistError("term_id nesmí být prázdné.")
        if clean_id in self._terms:
            raise WaitlistError(f"Termín {clean_id} již existuje.")
        if int(max_capacity) < 1:
            raise WaitlistError("max_capacity musí být alespoň 1.")
        if int(offer_ttl_seconds) < 1:
            raise WaitlistError("offer_ttl_seconds musí být kladné.")

        term = CourseTerm(
            term_id=clean_id,
            course_code=course_code.strip(),
            title=title.strip(),
            max_capacity=int(max_capacity),
            offer_ttl_seconds=int(offer_ttl_seconds),
        )
        self._terms[clean_id] = term
        return {
            "term_id": term.term_id,
            "course_code": term.course_code,
            "title": term.title,
            "max_capacity": term.max_capacity,
            "offer_ttl_seconds": term.offer_ttl_seconds,
            "academy_db": ACADEMY_DB_NAME,
            "moodle_url": MOODLE_BASE_URL,
        }

    def _get_term(self, term_id: str) -> CourseTerm:
        if term_id not in self._terms:
            raise WaitlistError(f"Neznámý termín kurzu: {term_id!r}")
        return self._terms[term_id]

    @staticmethod
    def _recompute_positions(term: CourseTerm) -> None:
        by_id = {entry.entry_id: entry for entry in term.entries}
        for entry in term.entries:
            if entry.status != "WAITLISTED":
                entry.waitlist_position = None
        for idx, eid in enumerate(term.fifo_queue, start=1):
            by_id[eid].waitlist_position = idx

    @staticmethod
    def _occupied_seats(term: CourseTerm) -> int:
        return sum(1 for entry in term.entries if entry.status in ("CONFIRMED", "OFFERED"))

    def _promote_next_in_fifo(self, term: CourseTerm, now_utc: datetime) -> WaitlistEntry | None:
        by_id = {entry.entry_id: entry for entry in term.entries}
        while term.fifo_queue and self._occupied_seats(term) < term.max_capacity:
            next_id = term.fifo_queue.pop(0)
            candidate = by_id[next_id]
            if candidate.status != "WAITLISTED":
                continue
            candidate.status = "OFFERED"
            candidate.waitlist_position = None
            candidate.offered_at = now_utc
            candidate.offer_expires_at = now_utc + timedelta(seconds=term.offer_ttl_seconds)
            term.notifications.append({
                "event": "WAITLIST_SEAT_OFFERED",
                "term_id": term.term_id,
                "entry_id": candidate.entry_id,
                "participant_id": candidate.participant_id,
                "email": candidate.email,
                "offered_at": _format_iso_prague(now_utc),
                "offer_expires_at": _format_iso_prague(candidate.offer_expires_at),
                "channels": ["moodle_akademie", "web_email"],
            })
            self._recompute_positions(term)
            return candidate
        self._recompute_positions(term)
        return None

    def expire_stale_offers(
        self,
        term_id: str | None = None,
        *,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Expiruje prošlé nabídky uvolněného místa a předá je dalším čekajícím v FIFO."""
        now_utc = _ensure_utc(now)
        targets = [self._get_term(term_id)] if term_id is not None else list(self._terms.values())
        transitions: list[dict[str, Any]] = []

        for term in targets:
            for entry in term.entries:
                if entry.status == "OFFERED" and entry.offer_expires_at is not None and now_utc >= entry.offer_expires_at:
                    entry.status = "EXPIRED"
                    entry.expired_at = now_utc
                    term.notifications.append({
                        "event": "WAITLIST_OFFER_EXPIRED",
                        "term_id": term.term_id,
                        "entry_id": entry.entry_id,
                        "participant_id": entry.participant_id,
                        "expired_at": _format_iso_prague(now_utc),
                    })
                    promoted = self._promote_next_in_fifo(term, now_utc)
                    transitions.append({
                        "term_id": term.term_id,
                        "expired_entry_id": entry.entry_id,
                        "expired_participant_id": entry.participant_id,
                        "next_offered_entry_id": promoted.entry_id if promoted else None,
                        "next_offered_participant_id": promoted.participant_id if promoted else None,
                    })
        return transitions

    def enroll(
        self,
        *,
        term_id: str,
        participant_id: str,
        email: str,
        full_name: str,
        source: str = "moodle",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Zapíše účastníka na volné místo (`CONFIRMED`) nebo do FIFO čekací listiny (`WAITLISTED`)."""
        now_utc = _ensure_utc(now)
        term = self._get_term(term_id)
        self.expire_stale_offers(term_id, now=now_utc)

        clean_pid = participant_id.strip()
        clean_email = email.strip().casefold()
        clean_name = full_name.strip()
        clean_source = source.strip().lower()
        if not clean_pid or not clean_email or not clean_name:
            raise WaitlistError("participant_id, email a full_name jsou povinné.")
        if clean_source not in ("moodle", "web"):
            raise WaitlistError(f"Neplatný kanál zápisu `{source}`; povoleno `moodle` nebo `web`.")

        for existing in term.entries:
            if existing.status in ("CONFIRMED", "OFFERED", "WAITLISTED"):
                if existing.participant_id == clean_pid or existing.email == clean_email:
                    raise DuplicateEnrollmentError(
                        f"Účastník {clean_pid} ({clean_email}) je již v termínu {term_id} veden ({existing.status})."
                    )

        entry_id = self._next_entry_id(term_id)
        if self._occupied_seats(term) < term.max_capacity:
            entry = WaitlistEntry(
                entry_id=entry_id,
                term_id=term_id,
                participant_id=clean_pid,
                email=clean_email,
                full_name=clean_name,
                source=clean_source,
                status="CONFIRMED",
                created_at=now_utc,
                confirmed_at=now_utc,
            )
            term.entries.append(entry)
        else:
            entry = WaitlistEntry(
                entry_id=entry_id,
                term_id=term_id,
                participant_id=clean_pid,
                email=clean_email,
                full_name=clean_name,
                source=clean_source,
                status="WAITLISTED",
                created_at=now_utc,
            )
            term.entries.append(entry)
            term.fifo_queue.append(entry.entry_id)
            self._recompute_positions(term)

        return entry.to_dict()

    def _find_active_entry(self, term: CourseTerm, participant_or_email: str) -> WaitlistEntry:
        needle = participant_or_email.strip()
        needle_low = needle.casefold()
        for entry in term.entries:
            if entry.status in ("CONFIRMED", "OFFERED", "WAITLISTED"):
                if entry.participant_id == needle or entry.email == needle_low or entry.entry_id == needle:
                    return entry
        raise WaitlistError(f"Aktivní zápis `{participant_or_email}` v termínu {term.term_id} nenalezen.")

    def cancel_enrollment(
        self,
        *,
        term_id: str,
        participant_id: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Zruší účastníka a při uvolnění kapacity ihned nabídne místo prvnímu ve frontě FIFO."""
        now_utc = _ensure_utc(now)
        term = self._get_term(term_id)
        self.expire_stale_offers(term_id, now=now_utc)

        target = self._find_active_entry(term, participant_id)
        previous_status = target.status
        target.status = "CANCELLED"
        target.cancelled_at = now_utc
        target.waitlist_position = None
        if target.entry_id in term.fifo_queue:
            term.fifo_queue.remove(target.entry_id)

        offered_next: WaitlistEntry | None = None
        if previous_status in ("CONFIRMED", "OFFERED"):
            offered_next = self._promote_next_in_fifo(term, now_utc)
        else:
            self._recompute_positions(term)

        return {
            "cancelled": target.to_dict(),
            "previous_status": previous_status,
            "offered_next": offered_next.to_dict() if offered_next else None,
        }

    def confirm_offer(
        self,
        *,
        term_id: str,
        participant_id: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Potvrdí časově omezenou nabídku uvolněného místa pro účastníka ze stavu `OFFERED`."""
        now_utc = _ensure_utc(now)
        term = self._get_term(term_id)
        self.expire_stale_offers(term_id, now=now_utc)

        needle = participant_id.strip()
        needle_low = needle.casefold()
        for entry in term.entries:
            if entry.participant_id == needle or entry.email == needle_low or entry.entry_id == needle:
                if entry.status == "EXPIRED":
                    raise OfferExpiredError(
                        f"Nabídka místa pro `{participant_id}` v termínu {term_id} již expirovala."
                    )
                if entry.status == "OFFERED":
                    entry.status = "CONFIRMED"
                    entry.confirmed_at = now_utc
                    term.notifications.append({
                        "event": "WAITLIST_OFFER_CONFIRMED",
                        "term_id": term.term_id,
                        "entry_id": entry.entry_id,
                        "participant_id": entry.participant_id,
                        "confirmed_at": _format_iso_prague(now_utc),
                    })
                    return entry.to_dict()
        raise WaitlistError(f"Žádná aktivní nabídka `OFFERED` pro `{participant_id}` v termínu {term_id}.")

    def get_term_status(self, term_id: str, *, now: datetime | None = None) -> dict[str, Any]:
        """Vrátí aktuální přehled kapacity, potvrzených, nabídek a FIFO fronty."""
        now_utc = _ensure_utc(now)
        term = self._get_term(term_id)
        self.expire_stale_offers(term_id, now=now_utc)

        confirmed = [e.to_dict() for e in term.entries if e.status == "CONFIRMED"]
        offered = [e.to_dict() for e in term.entries if e.status == "OFFERED"]
        by_id = {e.entry_id: e for e in term.entries}
        waitlist_fifo = [by_id[eid].to_dict() for eid in term.fifo_queue if by_id[eid].status == "WAITLISTED"]
        occupied = len(confirmed) + len(offered)

        return {
            "term_id": term.term_id,
            "course_code": term.course_code,
            "title": term.title,
            "max_capacity": term.max_capacity,
            "confirmed_count": len(confirmed),
            "offered_count": len(offered),
            "waitlisted_count": len(waitlist_fifo),
            "available_seats": max(0, term.max_capacity - occupied),
            "confirmed": confirmed,
            "offered": offered,
            "waitlist_fifo": waitlist_fifo,
            "notifications": list(term.notifications),
        }


def run_demo_dod() -> dict[str, Any]:
    """Spustí kompletní deterministické ověření DoD kroku M-22 (`--demo-dod --json`)."""
    pipeline = LocalAirgapScriberrPipeline()
    dialplan_conf = render_confbridge_dialplan(room="8000", record_selected=True)
    classroom_spec = build_classroom_capture_spec("UCEBNA-PRG-01")

    # 1. Simulace 30minutové přednášky (1800 s) pro Moodle s 2-stopým záznamem učebny.
    lecture_raw_segments = [
        {
            "start_s": 0.0,
            "end_s": 420.0,
            "track": "stopa_L",
            "speaker_cluster": "lektor_1",
            "text": "Dobrý den, dnes probíráme výchozí revize rozváděčů podle čsn a kontrolu proudový chránič.",
        },
        {
            "start_s": 425.0,
            "end_s": 610.0,
            "track": "stopa_R",
            "speaker_cluster": "sal_dotaz_1",
            "text": "Dotaz ze sálu: jaký izolacni odpor požadujeme u nového hlavního rozvaděče?",
        },
        {
            "start_s": 615.0,
            "end_s": 1200.0,
            "track": "stopa_L",
            "speaker_cluster": "lektor_1",
            "text": "Měříme izolacni odpor i impedancni smycka před podpisem revizní zprávy.",
        },
        {
            "start_s": 1205.0,
            "end_s": 1320.0,
            "track": "stopa_R",
            "speaker_cluster": "sal_dotaz_2",
            "text": "Doplňující dotaz z učebny: nahráváme v moodle i postup zkoušky hlavního vypínače?",
        },
        {
            "start_s": 1325.0,
            "end_s": 1800.0,
            "track": "stopa_L",
            "speaker_cluster": "lektor_1",
            "text": "Ano, kompletní záznam s titulky bude v Moodle pro přípravu elektrotechnika.",
        },
    ]
    lecture_result = pipeline.transcribe_recording(
        recording_id="LEC-M22-20261209",
        source_kind="classroom_dual_track",
        raw_segments=lecture_raw_segments,
        duration_s=1800.0,
    )

    # 2. Simulace interní porady v Asterisk ConfBridge 8000 -> Vault / Zulip / Vikunja.
    meeting_raw_segments = [
        {
            "start_s": 0.0,
            "end_s": 95.0,
            "track": "mono",
            "speaker_cluster": "ucastnik_a",
            "text": "Zahajujeme poradu v ConfBridge 8000 k nasazení učebny Moodle a přepisů revizí.",
        },
        {
            "start_s": 98.0,
            "end_s": 210.0,
            "track": "mono",
            "speaker_cluster": "ucastnik_b",
            "text": "Úkol pro 3701: připraví export .vtt titulků do moodle do 2026-12-12.",
        },
        {
            "start_s": 215.0,
            "end_s": 340.0,
            "track": "mono",
            "speaker_cluster": "ucastnik_a",
            "text": "Úkol pro 3404: ověří klopový mikrofon lektora i směrový mikrofon sálu do 2026-12-15.",
        },
    ]
    meeting_result = pipeline.transcribe_recording(
        recording_id="CONF-8000-20261209",
        source_kind="confbridge_8000",
        raw_segments=meeting_raw_segments,
        duration_s=360.0,
    )
    minutes_bundle = build_meeting_minutes_bundle(
        meeting_result,
        meeting_id="PORADA-8000-20261209",
        title="Provoz školicího střediska Moodle a air-gap Scriberr",
        meeting_date="2026-12-09",
        zulip_channel="#14-elektro-a-zakazky",
        decisions=[
            "Učebna UCEBNA-PRG-01 používá 2-stopý záznam (stopa_L lektor, stopa_R sál).",
            "Všechny přepisy Scriberr běží 100 % lokálně v sandbox_airgap bez biometrie a emoční analýzy.",
        ],
    )

    # 3. Ověření tvrdých bezpečnostních zámků (negativní sondy).
    cloud_blocked = False
    try:
        pipeline.transcribe_recording(
            recording_id="PROBE-CLOUD",
            source_kind="confbridge_8000",
            raw_segments=meeting_raw_segments[:1],
            endpoint="https://api.openai.com/v1/audio/transcriptions",
        )
    except AirgapCloudViolationError:
        cloud_blocked = True

    biometrics_blocked = False
    try:
        pipeline.transcribe_recording(
            recording_id="PROBE-BIO",
            source_kind="confbridge_8000",
            raw_segments=meeting_raw_segments[:1],
            store_biometrics=True,
        )
    except BiometricsForbiddenError:
        biometrics_blocked = True

    kanal_r_blocked = False
    try:
        pipeline.transcribe_recording(
            recording_id="PROBE-EMOTION",
            source_kind="confbridge_8000",
            raw_segments=meeting_raw_segments[:1],
            analyze_emotions=True,
        )
    except KanalRFailClosedError:
        kanal_r_blocked = True

    # 4. Kompletní běh čekací listiny (plný kurz -> zrušení -> automatická nabídka -> potvrzení).
    t0 = datetime(2026, 12, 9, 8, 0, 0, tzinfo=timezone.utc)
    waitlist = CourseWaitlistService()
    waitlist.create_term(
        term_id="TERM-E2A-2026-12",
        course_code="AKAD-E2A-ELEKTRO",
        title="Elektro Akademie — Elektrotechnik (E2A)",
        max_capacity=2,
        offer_ttl_seconds=24 * 3600,
    )
    e1 = waitlist.enroll(
        term_id="TERM-E2A-2026-12",
        participant_id="EL-001",
        email="karel.svoboda@example.cz",
        full_name="Karel Svoboda",
        source="moodle",
        now=t0,
    )
    e2 = waitlist.enroll(
        term_id="TERM-E2A-2026-12",
        participant_id="EL-002",
        email="petr.novak@example.cz",
        full_name="Petr Novák",
        source="web",
        now=t0 + timedelta(minutes=5),
    )
    w1 = waitlist.enroll(
        term_id="TERM-E2A-2026-12",
        participant_id="EL-003",
        email="jana.dvorakova@example.cz",
        full_name="Jana Dvořáková",
        source="web",
        now=t0 + timedelta(minutes=10),
    )
    w2 = waitlist.enroll(
        term_id="TERM-E2A-2026-12",
        participant_id="EL-004",
        email="tomas.prochazka@example.cz",
        full_name="Tomáš Procházka",
        source="moodle",
        now=t0 + timedelta(minutes=15),
    )
    cancel_res = waitlist.cancel_enrollment(
        term_id="TERM-E2A-2026-12",
        participant_id="EL-001",
        now=t0 + timedelta(hours=1),
    )
    confirm_res = waitlist.confirm_offer(
        term_id="TERM-E2A-2026-12",
        participant_id="EL-003",
        now=t0 + timedelta(hours=2),
    )
    waitlist_final = waitlist.get_term_status(
        "TERM-E2A-2026-12",
        now=t0 + timedelta(hours=2),
    )

    return {
        "step": "M-22",
        "version": VERSION,
        "release_tag": RELEASE_TAG,
        "dod_passed": (
            cloud_blocked
            and biometrics_blocked
            and kanal_r_blocked
            and lecture_result["duration_seconds"] == 1800.0
            and lecture_result["cloud_bytes_sent"] == 0
            and meeting_result["cloud_bytes_sent"] == 0
            and confirm_res["status"] == "CONFIRMED"
        ),
        "cloud_bytes_sent": 0,
        "biometrics_stored": False,
        "emotion_metrics_stored": False,
        "kanal_r": "FAIL_CLOSED",
        "security_probes": {
            "airgap_cloud_blocked": cloud_blocked,
            "biometrics_blocked": biometrics_blocked,
            "kanal_r_emotion_blocked": kanal_r_blocked,
        },
        "confbridge_8000": {
            "path": CONFBRIDGE_DIALPLAN_PATH,
            "room": CONFBRIDGE_ROOM,
            "dialplan": dialplan_conf,
        },
        "classroom_capture_spec": classroom_spec,
        "lecture_30min_moodle": {
            "recording_id": lecture_result["recording_id"],
            "duration_seconds": lecture_result["duration_seconds"],
            "anonymous_speakers": lecture_result["anonymous_speakers"],
            "vocab_terms_matched": lecture_result["vocab_terms_matched"],
            "cloud_bytes_sent": lecture_result["cloud_bytes_sent"],
            "biometrics_stored": lecture_result["biometrics_stored"],
            "emotion_metrics_stored": lecture_result["emotion_metrics_stored"],
            "kanal_r": lecture_result["kanal_r"],
            "webvtt": lecture_result["webvtt"],
        },
        "confbridge_minutes": minutes_bundle,
        "waitlist_demo": {
            "initial_confirmed": [e1, e2],
            "initial_waitlisted": [w1, w2],
            "cancellation_and_auto_offer": cancel_res,
            "offer_confirmed": confirm_res,
            "final_term_state": waitlist_final,
        },
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="M-22 Školicí středisko, Moodle učebny, ConfBridge 8000 porady a Waitlist kurzů.",
    )
    parser.add_argument(
        "--demo-dod",
        action="store_true",
        help="Spustí deterministickou DoD simulaci 30min přednášky, ConfBridge 8000 porady a waitlistu.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Vypíše výstup ve formátu JSON.",
    )
    parser.add_argument(
        "--render-confbridge",
        action="store_true",
        help="Vypíše vygenerovaný Asterisk dialplan pro ConfBridge 8000.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)

    if args.render_confbridge:
        print(render_confbridge_dialplan(), end="")
        return 0

    if args.demo_dod:
        report = run_demo_dod()
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(
                f"M-22 DoD OK={report['dod_passed']} | cloud_bytes_sent={report['cloud_bytes_sent']} | "
                f"biometrics_stored={report['biometrics_stored']} | kanal_r={report['kanal_r']}"
            )
        return 0 if report["dod_passed"] else 1

    build_parser().print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
