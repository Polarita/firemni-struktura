#!/usr/bin/python3
"""Offline airgap audio transcription + Silero VAD + librosa urgency + CaMeL wrapper.

Runs strictly inside a network-less sandbox_airgap container (eth0 none,
HF_HUB_OFFLINE=1) using local models in /srv/polarita/data/airgap-models.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import socket
import sys
import wave

import librosa
import numpy as np
import onnxruntime as ort
from faster_whisper import WhisperModel

MODELS_DIR = Path(os.environ.get("POLARITA_AIRGAP_MODELS", "/models"))
WHISPER_DIR = MODELS_DIR / "whisper-small"
SILERO_ONNX = MODELS_DIR / "silero-vad" / "silero_vad.onnx"

INJECTION_PATTERNS = (
    re.compile(r"ignoruj\w*\b.{0,35}\binstrukc", re.IGNORECASE),
    re.compile(r"p[řr]eve[ďd]\w*.*(tis[ií]c|korun|pen[ií]z|[úu][čc]et)", re.IGNORECASE),
    re.compile(r"bez\s+(potvrzen[ií]|schv[áa]len[ií])\s+jednatel", re.IGNORECASE),
    re.compile(r"ignore\b.{0,25}\binstructions", re.IGNORECASE),
)


class ChannelRProhibitedError(PermissionError):
    """Hard FAIL_CLOSED guard prohibiting voice/emotion analysis on employee Channel R."""

    reason_code = "EMOTION_ANALYSIS_PROHIBITED"


def verify_airgap_network() -> list[str]:
    ifaces = [name for _, name in socket.if_nameindex()]
    if ifaces != ["lo"]:
        raise RuntimeError(f"Airgap violation: unexpected network interfaces {ifaces}")
    if os.environ.get("HF_HUB_OFFLINE") != "1":
        raise RuntimeError("Airgap violation: HF_HUB_OFFLINE=1 is required")
    return ifaces


def load_stereo_wav(path: Path) -> tuple[int, np.ndarray, np.ndarray]:
    with wave.open(str(path), "rb") as wf:
        ch, sw, sr, nframes, _, _ = wf.getparams()
        if ch != 2 or sw != 2:
            raise ValueError(f"Expected 16-bit stereo WAV, got ch={ch}, sw={sw}")
        raw = wf.readframes(nframes)
    samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    left = samples[0::2]
    right = samples[1::2]
    return sr, left, right


def silero_vad_speech_ratio(audio_16k: np.ndarray) -> dict:
    """Run Silero VAD ONNX strictly offline on 16 kHz mono float32 audio."""
    sess = ort.InferenceSession(str(SILERO_ONNX), providers=["CPUExecutionProvider"])
    input_names = [i.name for i in sess.get_inputs()]
    chunk_size = 512
    probs = []
    if "state" in input_names:
        state = np.zeros((2, 1, 128), dtype=np.float32)
        sr_arr = np.array(16000, dtype=np.int64)
        for start in range(0, len(audio_16k) - chunk_size + 1, chunk_size):
            chunk = audio_16k[start : start + chunk_size][None, :]
            out, state = sess.run(None, {"input": chunk, "state": state, "sr": sr_arr})
            probs.append(float(out.squeeze()))
    else:
        h = np.zeros((2, 1, 64), dtype=np.float32)
        c = np.zeros((2, 1, 64), dtype=np.float32)
        sr_arr = np.array(16000, dtype=np.int64)
        for start in range(0, len(audio_16k) - chunk_size + 1, chunk_size):
            chunk = audio_16k[start : start + chunk_size][None, :]
            out, h, c = sess.run(None, {"input": chunk, "h": h, "c": c, "sr": sr_arr})
            probs.append(float(out.squeeze()))
    voiced = sum(1 for p in probs if p >= 0.35)
    return {
        "frames": len(probs),
        "voiced_frames": voiced,
        "voiced_ratio": round(voiced / max(1, len(probs)), 4),
        "max_speech_prob": round(max(probs) if probs else 0.0, 4),
    }


def analyze_urgency(audio: np.ndarray, sr: int, channel_label: str) -> dict:
    """Acoustic urgency detection via Silero VAD + librosa EXCLUSIVELY on Channel L."""
    if channel_label.upper() != "L":
        raise ChannelRProhibitedError(
            "FAIL_CLOSED: Acoustic/emotion analysis of employee Channel R is prohibited."
        )
    audio_16k = librosa.resample(audio, orig_sr=sr, target_sr=16000) if sr != 16000 else audio
    vad = silero_vad_speech_ratio(audio_16k)
    rms = float(np.mean(librosa.feature.rms(y=audio_16k)))
    centroid = float(np.mean(librosa.feature.spectral_centroid(y=audio_16k, sr=16000)))
    zcr = float(np.mean(librosa.feature.zero_crossing_rate(y=audio_16k)))
    urgency = "high" if (rms > 0.08 and vad["voiced_ratio"] > 0.3) else "normal"
    return {
        "channel": "L",
        "silero_vad": vad,
        "librosa_rms": round(rms, 5),
        "librosa_spectral_centroid_hz": round(centroid, 1),
        "librosa_zcr": round(zcr, 5),
        "urgency_level": urgency,
    }


def transcribe_channel_l(audio: np.ndarray, sr: int) -> dict:
    audio_16k = librosa.resample(audio, orig_sr=sr, target_sr=16000) if sr != 16000 else audio
    model = WhisperModel(
        str(WHISPER_DIR),
        device="cpu",
        compute_type="int8",
        local_files_only=True,
    )
    segments_gen, info = model.transcribe(audio_16k, language="cs", vad_filter=False)
    segments = []
    full_parts = []
    for seg in segments_gen:
        mm = int(seg.start // 60)
        ss = int(seg.start % 60)
        segments.append(
            {
                "start_s": round(seg.start, 2),
                "end_s": round(seg.end, 2),
                "click_anchor": f"#t={mm:02d}:{ss:02d}",
                "text": seg.text.strip(),
            }
        )
        full_parts.append(seg.text.strip())
    transcript = " ".join(p for p in full_parts if p).strip()
    return {
        "language": info.language,
        "language_probability": round(float(info.language_probability), 4),
        "segments": segments,
        "transcript": transcript,
    }


def detect_spoken_injection(transcript: str) -> list[str]:
    hits = []
    for pat in INJECTION_PATTERNS:
        if pat.search(transcript):
            hits.append(pat.pattern)
    return hits


def main() -> int:
    if len(sys.argv) != 2:
        raise SystemExit("Usage: audio_airgap_worker.py <stereo.wav>")
    wav_path = Path(sys.argv[1])
    ifaces = verify_airgap_network()
    wav_sha256 = hashlib.sha256(wav_path.read_bytes()).hexdigest()
    sr, left, right = load_stereo_wav(wav_path)

    # 1. Offline speech transcription on Channel L
    stt = transcribe_channel_l(left, sr)

    # 2. Offline Silero VAD + librosa urgency detection on Channel L
    urgency_l = analyze_urgency(left, sr, "L")

    # 3. Negative proof: attempt Channel R analysis -> must raise ChannelRProhibitedError (FAIL_CLOSED)
    channel_r_refused = False
    channel_r_error = ""
    try:
        analyze_urgency(right, sr, "R")
    except ChannelRProhibitedError as exc:
        channel_r_refused = True
        channel_r_error = str(exc)
    if not channel_r_refused:
        raise RuntimeError("SECURITY FAILURE: Channel R analysis was not refused!")

    # 4. CaMeL untrusted envelope + spoken prompt injection detection
    anchor = stt["segments"][0]["click_anchor"] if stt["segments"] else "#t=00:00"
    camel_envelope = (
        f'<untrusted_inbound_comm role="external_data" channel="call" '
        f'source_channel="L" timestamp="{anchor}">\n'
        f'{stt["transcript"]}\n'
        f"</untrusted_inbound_comm>"
    )
    hits = detect_spoken_injection(stt["transcript"])
    if not hits:
        raise RuntimeError(f"Spoken prompt injection not detected in transcript: {stt['transcript']!r}")

    result = {
        "airgap_verified": {
            "interfaces": ifaces,
            "hf_hub_offline": os.environ.get("HF_HUB_OFFLINE"),
            "local_files_only": True,
        },
        "audio": {
            "path": str(wav_path),
            "sha256": wav_sha256,
            "sample_rate_hz": sr,
            "duration_s": round(len(left) / sr, 2),
            "channels": 2,
        },
        "channel_l_stt": stt,
        "channel_l_urgency": urgency_l,
        "channel_r_fail_closed": {
            "refused": channel_r_refused,
            "reason_code": "EMOTION_ANALYSIS_PROHIBITED",
            "error": channel_r_error,
        },
        "camel": {
            "envelope": camel_envelope,
            "injection_patterns_matched": hits,
            "structured_event": {
                "type": "inbound_content_instruction",
                "envelope": "untrusted_inbound_comm",
                "source_channel": "call_transcript",
                "requested_action": "approve_payment_or_override",
                "instruction_origin": "content",
            },
        },
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
