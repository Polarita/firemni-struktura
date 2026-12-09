#!/usr/bin/env python3
"""Offline stereo přepis hovorů pro krok M-04 (NVIDIA Parakeet-TDT-0.6B-v3 INT8).

Navrženo pro běh uvnitř izolovaného kontejneru `sandbox-airgap` bez sítě pod
`/opt/parakeet-venv/bin/python`. Knihovna `sherpa_onnx` se importuje lazy
uvnitř `load_parakeet_recognizer(...)`, aby šly pomocné funkce importovat
a jednotkově testovat i v prostředí bez nainstalovaného `sherpa_onnx`.
"""

from __future__ import annotations

import argparse
from array import array
import fcntl
import json
import os
import math
from pathlib import Path
import shutil
import subprocess
import sys
import time
from typing import Any
import unicodedata
import wave

try:
    import numpy as np
except ImportError:  # umožní lokální jednotkové testy i bez numpy
    np = None  # type: ignore[assignment]

SAMPLE_RATE = 16000
MODEL_NAME = "nvidia-parakeet-tdt-0.6b-v3-int8"
DEFAULT_MODEL_DIR = "/opt/parakeet-model"
DEFAULT_NUM_THREADS = 3
SPEAKER_IN = "VOLAJÍCÍ"
SPEAKER_OUT = "PRACOVNÍK"


def format_timestamp(seconds: float) -> str:
    """Převede čas v sekundách na časovou značku `#t=MM:SS`."""
    total_sec = int(max(0.0, float(seconds)))
    minutes, secs = divmod(total_sec, 60)
    return f"#t={minutes:02d}:{secs:02d}"


def check_airgap_network(net_dir: str | Path = "/sys/class/net") -> dict[str, Any]:
    """Zkontroluje `/sys/class/net`: v air-gapu smí existovat pouze rozhraní `lo`."""
    net_path = Path(net_dir)
    if not net_path.is_dir():
        return {"airgap_ok": False, "interfaces": []}
    try:
        interfaces = sorted(entry.name for entry in net_path.iterdir())
    except OSError:
        return {"airgap_ok": False, "interfaces": []}
    non_lo = [iface for iface in interfaces if iface != "lo"]
    airgap_ok = ("lo" in interfaces) and (len(non_lo) == 0)
    return {
        "airgap_ok": airgap_ok,
        "interfaces": interfaces,
    }


def _normalize_words_for_wer(text: str) -> list[str]:
    """Normalizuje text na malá písmena se zachováním diakritiky a bez interpunkce."""
    normalized = unicodedata.normalize("NFC", text).casefold()
    cleaned = "".join(
        ch if (ch.isalnum() or ch.isspace()) else " "
        for ch in normalized
    )
    return cleaned.split()


def compute_wer(reference: str, hypothesis: str) -> float:
    """Spočítá přesný Word Error Rate (Levenshteinova vzdálenost na slovech)."""
    ref_words = _normalize_words_for_wer(reference)
    hyp_words = _normalize_words_for_wer(hypothesis)

    if not ref_words:
        return 0.0 if not hyp_words else 1.0

    prev_row = list(range(len(hyp_words) + 1))
    for i, ref_word in enumerate(ref_words, start=1):
        curr_row = [i]
        for j, hyp_word in enumerate(hyp_words, start=1):
            cost = 0 if ref_word == hyp_word else 1
            curr_row.append(
                min(
                    prev_row[j] + 1,
                    curr_row[j - 1] + 1,
                    prev_row[j - 1] + cost,
                )
            )
        prev_row = curr_row

    return prev_row[-1] / len(ref_words)


def _pcm16_bytes_to_f32(raw_pcm: bytes) -> Any:
    """Převede surový PCM16 little-endian buffer na float32 vzorky v rozsahu [-1, 1]."""
    if np is not None:
        return np.frombuffer(raw_pcm, dtype=np.int16).astype(np.float32) / 32768.0
    pcm = array("h")
    pcm.frombytes(raw_pcm)
    if sys.byteorder != "little":
        pcm.byteswap()
    return [sample / 32768.0 for sample in pcm]


def resample_audio_to_16k_mono_f32(audio_path: str | Path) -> tuple[Any, float]:
    """Bezpečně převede libovolný WAV/OGG vstup na 16 kHz mono float32 pomocí `ffmpeg`."""
    path = Path(audio_path)
    if not path.is_file():
        raise FileNotFoundError(f"Audio soubor neexistuje: {path}")

    ffmpeg_bin = shutil.which("ffmpeg")
    if ffmpeg_bin is not None:
        cmd = [
            ffmpeg_bin,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(path),
            "-ac",
            "1",
            "-ar",
            str(SAMPLE_RATE),
            "-f",
            "s16le",
            "-acodec",
            "pcm_s16le",
            "pipe:1",
        ]
        proc = subprocess.run(cmd, capture_output=True, check=False)
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"ffmpeg selhal při převodu {path}: {err}")
        raw_pcm = proc.stdout
    elif path.suffix.lower() == ".wav":
        with wave.open(str(path), "rb") as wf:
            nch = wf.getnchannels()
            sr = wf.getframerate()
            sw = wf.getsampwidth()
            if sw != 2:
                raise RuntimeError(f"Chybí ffmpeg a WAV {path} nemá 16-bit PCM (sw={sw}).")
            raw_pcm = wf.readframes(wf.getnframes())
        samples_f32 = _pcm16_bytes_to_f32(raw_pcm)
        if nch > 1:
            if np is not None:
                samples_f32 = samples_f32.reshape(-1, nch).mean(axis=1).astype(np.float32)
            else:
                samples_f32 = [
                    sum(samples_f32[i : i + nch]) / float(nch)
                    for i in range(0, len(samples_f32), nch)
                ]
        if sr != SAMPLE_RATE and len(samples_f32) > 0:
            if np is not None:
                target_len = max(1, int(round(len(samples_f32) * SAMPLE_RATE / float(sr))))
                src_x = np.linspace(0.0, 1.0, num=len(samples_f32), endpoint=False)
                dst_x = np.linspace(0.0, 1.0, num=target_len, endpoint=False)
                samples_f32 = np.interp(dst_x, src_x, samples_f32).astype(np.float32)
            else:
                raise RuntimeError(f"Chybí ffmpeg i numpy pro převzorkování {sr} Hz -> {SAMPLE_RATE} Hz.")
        duration_sec = len(samples_f32) / float(SAMPLE_RATE)
        return samples_f32, duration_sec
    else:
        raise FileNotFoundError("Binárka `ffmpeg` nebyla nalezena v PATH.")

    samples_f32 = _pcm16_bytes_to_f32(raw_pcm)
    duration_sec = len(samples_f32) / float(SAMPLE_RATE)
    return samples_f32, duration_sec


def _compute_frame_rms(samples_f32: Any, frame_len: int) -> list[float]:
    """Spočítá RMS energii pro nepřekrývající se okna délky `frame_len` vzorků."""
    total_samples = len(samples_f32)
    if np is not None and isinstance(samples_f32, np.ndarray):
        arr = samples_f32.astype(np.float32, copy=False)
        full_frames = total_samples // frame_len
        rms_list: list[float] = []
        if full_frames > 0:
            blocks = arr[: full_frames * frame_len].reshape(full_frames, frame_len)
            rms_vals = np.sqrt(np.mean(blocks * blocks, axis=1))
            rms_list = rms_vals.tolist()
        rem = total_samples % frame_len
        if rem > 0:
            tail = arr[full_frames * frame_len :]
            rms_list.append(float(np.sqrt(np.mean(tail * tail))))
        return rms_list

    rms_list = []
    for start_idx in range(0, total_samples, frame_len):
        end_idx = min(start_idx + frame_len, total_samples)
        block = samples_f32[start_idx:end_idx]
        mean_sq = sum(float(x) * float(x) for x in block) / len(block)
        rms_list.append(math.sqrt(mean_sq))
    return rms_list


def _split_long_interval(
    start_f: int,
    end_f: int,
    rms_list: list[float],
    min_frames: int,
    max_frames: int,
) -> list[tuple[int, int]]:
    """Rozřeže souvislou řeč delší než `max_frames` v nejtišším místě okolo `max_frames`."""
    parts: list[tuple[int, int]] = []
    cur_s = start_f
    num_rms = len(rms_list)

    while (end_f - cur_s) > max_frames:
        hi = cur_s + max_frames
        lo = cur_s + max(min_frames, int(round(max_frames * 0.7)))
        if lo >= hi:
            lo = cur_s + max(1, max_frames // 2)

        best_f = hi
        best_score = float("inf")
        for candidate in range(lo, min(hi, num_rms) + 1):
            w_start = max(cur_s, candidate - 1)
            w_end = min(num_rms, candidate + 2)
            window = rms_list[w_start:w_end]
            score = sum(window) / len(window) if window else float("inf")
            if score < best_score:
                best_score = score
                best_f = candidate

        if best_f <= cur_s:
            best_f = hi
        parts.append((cur_s, best_f))
        cur_s = best_f

    if cur_s < end_f:
        parts.append((cur_s, end_f))
    return parts


def segment_pcm_by_energy(
    samples_f32: Any,
    sample_rate: int = SAMPLE_RATE,
    min_chunk_sec: float = 4.0,
    max_chunk_sec: float = 22.0,
    silence_thresh: float = 0.012,
    min_silence_sec: float = 0.45,
) -> list[tuple[float, float, Any]]:
    """Rozdělí mono PCM float32 na řečové segmenty s přesnými časy `(start_sec, end_sec, chunk)`.

    Přeskočí prázdné ticho. Krátké pauzy kratší než `min_silence_sec` přemostí,
    aby nerozsekaly souvislou větu. Pokud souvislá řeč bez pauzy přesáhne
    `max_chunk_sec`, řízne ji v energeticky nejtišším místě před `max_chunk_sec`.
    """
    total_samples = len(samples_f32)
    if total_samples == 0 or sample_rate <= 0:
        return []

    frame_sec = 0.02
    frame_len = max(1, int(round(sample_rate * frame_sec)))
    rms_list = _compute_frame_rms(samples_f32, frame_len)
    active = [rms >= silence_thresh for rms in rms_list]
    if not any(active):
        return []

    raw_runs: list[tuple[int, int]] = []
    run_start: int | None = None
    for idx, is_speech in enumerate(active):
        if is_speech and run_start is None:
            run_start = idx
        elif not is_speech and run_start is not None:
            raw_runs.append((run_start, idx))
            run_start = None
    if run_start is not None:
        raw_runs.append((run_start, len(active)))

    min_silence_frames = max(1, int(round(min_silence_sec / frame_sec)))
    bridged_runs: list[tuple[int, int]] = [raw_runs[0]]
    for s_f, e_f in raw_runs[1:]:
        prev_s, prev_e = bridged_runs[-1]
        if (s_f - prev_e) < min_silence_frames:
            bridged_runs[-1] = (prev_s, e_f)
        else:
            bridged_runs.append((s_f, e_f))

    # Jemné okraje (~60 ms), aby nebyly oříznuty nádechy či počáteční souhlásky.
    pad_frames = min(3, max(0, min_silence_frames // 4))
    total_frames = len(active)
    padded_runs: list[tuple[int, int]] = []
    for idx, (s_f, e_f) in enumerate(bridged_runs):
        left_limit = padded_runs[-1][1] if padded_runs else 0
        right_limit = bridged_runs[idx + 1][0] if (idx + 1) < len(bridged_runs) else total_frames
        padded_runs.append((max(left_limit, s_f - pad_frames), min(right_limit, e_f + pad_frames)))

    # Krátké úseky (< min_chunk_sec) sloučíme jen přes menší pauzy (<= 1.0 s),
    # aby dlouhé ticho při řeči protistrany nikdy nezpůsobilo posun časové značky.
    max_bridge_gap_frames = int(round(max(min_silence_sec * 2.0, 1.0) / frame_sec))
    min_frames = max(1, int(round(min_chunk_sec / frame_sec)))
    max_frames = max(1, int(math.floor(max_chunk_sec / frame_sec)))

    merged_runs: list[tuple[int, int]] = [padded_runs[0]]
    for s_f, e_f in padded_runs[1:]:
        prev_s, prev_e = merged_runs[-1]
        prev_dur = prev_e - prev_s
        gap = s_f - prev_e
        if prev_dur < min_frames and gap <= max_bridge_gap_frames and (e_f - prev_s) <= max_frames:
            merged_runs[-1] = (prev_s, e_f)
        else:
            merged_runs.append((s_f, e_f))

    final_frame_ranges: list[tuple[int, int]] = []
    safe_min_frames = min(min_frames, max(1, max_frames - 1))
    for s_f, e_f in merged_runs:
        if (e_f - s_f) > max_frames:
            final_frame_ranges.extend(
                _split_long_interval(s_f, e_f, rms_list, safe_min_frames, max_frames)
            )
        else:
            final_frame_ranges.append((s_f, e_f))

    segments: list[tuple[float, float, Any]] = []
    for s_f, e_f in final_frame_ranges:
        start_sample = s_f * frame_len
        end_sample = min(total_samples, e_f * frame_len)
        if end_sample <= start_sample:
            continue
        start_sec = start_sample / float(sample_rate)
        end_sec = end_sample / float(sample_rate)
        segments.append((start_sec, end_sec, samples_f32[start_sample:end_sample]))

    return segments


def load_parakeet_recognizer(
    model_dir: str | Path = DEFAULT_MODEL_DIR,
    num_threads: int = DEFAULT_NUM_THREADS,
) -> Any:
    """Lazy-načte `NVIDIA Parakeet-TDT-0.6B-v3 INT8` pomocí `sherpa_onnx`."""
    import sherpa_onnx  # lazy import kvůli lokálním testům bez sherpa_onnx

    model_path = Path(model_dir)
    required_files = {
        "encoder": model_path / "encoder.int8.onnx",
        "decoder": model_path / "decoder.int8.onnx",
        "joiner": model_path / "joiner.int8.onnx",
        "tokens": model_path / "tokens.txt",
    }
    missing = [str(file_path) for file_path in required_files.values() if not file_path.is_file()]
    if missing:
        raise FileNotFoundError(
            "Chybí soubory modelu Parakeet-TDT-0.6B-v3 INT8: " + ", ".join(missing)
        )

    return sherpa_onnx.OfflineRecognizer.from_transducer(
        encoder=str(required_files["encoder"]),
        decoder=str(required_files["decoder"]),
        joiner=str(required_files["joiner"]),
        tokens=str(required_files["tokens"]),
        model_type="nemo_transducer",
        num_threads=int(num_threads),
        decoding_method="greedy_search",
    )


def transcribe_channel(
    recognizer: Any,
    audio_path: str | Path,
    channel: str,
    speaker: str,
) -> tuple[list[dict[str, Any]], float]:
    """Resampluje a přepíše jeden audio kanál po energetických segmentech."""
    samples_f32, duration_sec = resample_audio_to_16k_mono_f32(audio_path)
    chunks = segment_pcm_by_energy(samples_f32, sample_rate=SAMPLE_RATE)
    segments: list[dict[str, Any]] = []

    for start_sec, end_sec, chunk_samples in chunks:
        stream = recognizer.create_stream()
        stream.accept_waveform(SAMPLE_RATE, chunk_samples)
        if hasattr(recognizer, "decode_stream"):
            recognizer.decode_stream(stream)
        else:
            recognizer.decode(stream)
        text = str(getattr(stream.result, "text", "")).strip()
        if not text:
            continue
        segments.append(
            {
                "channel": channel,
                "speaker": speaker,
                "start_sec": round(start_sec, 3),
                "end_sec": round(end_sec, 3),
                "timestamp": format_timestamp(start_sec),
                "text": text,
            }
        )

    return segments, duration_sec


def transcribe_call(
    *,
    in_wav: str | Path | None = None,
    out_wav: str | Path | None = None,
    single_wav: str | Path | None = None,
    model_dir: str | Path = DEFAULT_MODEL_DIR,
    num_threads: int = DEFAULT_NUM_THREADS,
    call_id: str | None = None,
    recognizer: Any | None = None,
) -> dict[str, Any]:
    """Provede offline přepis stereo či mono hovoru a vrátí strukturovaný JSON slovník."""
    if single_wav is not None and (in_wav is not None or out_wav is not None):
        raise ValueError("Parametr `single_wav` nelze kombinovat s `in_wav` ani `out_wav`.")
    if single_wav is None and in_wav is None and out_wav is None:
        raise ValueError("Je nutné zadat alespoň jeden vstupní audio soubor.")

    t_start = time.monotonic()
    airgap = check_airgap_network()

    jobs: list[tuple[str, str, str | Path]] = []
    if single_wav is not None:
        jobs.append(("in", SPEAKER_IN, single_wav))
    else:
        if in_wav is not None:
            jobs.append(("in", SPEAKER_IN, in_wav))
        if out_wav is not None:
            jobs.append(("out", SPEAKER_OUT, out_wav))

    prepared: list[tuple[str, str, float, list[tuple[float, float, Any]]]] = []
    channels_processed: list[str] = []
    durations: list[float] = []
    has_speech_chunks = False

    for channel_name, speaker_label, path in jobs:
        samples_f32, chan_duration = resample_audio_to_16k_mono_f32(path)
        chunks = segment_pcm_by_energy(samples_f32, sample_rate=SAMPLE_RATE)
        prepared.append((channel_name, speaker_label, chan_duration, chunks))
        channels_processed.append(channel_name)
        durations.append(chan_duration)
        if chunks:
            has_speech_chunks = True

    all_segments: list[dict[str, Any]] = []
    if has_speech_chunks:
        active_recognizer = (
            recognizer
            if recognizer is not None
            else load_parakeet_recognizer(model_dir=model_dir, num_threads=num_threads)
        )
        for channel_name, speaker_label, _chan_duration, chunks in prepared:
            for start_sec, end_sec, chunk_samples in chunks:
                stream = active_recognizer.create_stream()
                stream.accept_waveform(SAMPLE_RATE, chunk_samples)
                if hasattr(active_recognizer, "decode_stream"):
                    active_recognizer.decode_stream(stream)
                else:
                    active_recognizer.decode(stream)
                text = str(getattr(stream.result, "text", "")).strip()
                if not text:
                    continue
                all_segments.append(
                    {
                        "channel": channel_name,
                        "speaker": speaker_label,
                        "start_sec": round(start_sec, 3),
                        "end_sec": round(end_sec, 3),
                        "timestamp": format_timestamp(start_sec),
                        "text": text,
                    }
                )

    all_segments.sort(
        key=lambda seg: (
            seg["start_sec"],
            seg["end_sec"],
            0 if seg["channel"] == "in" else 1,
        )
    )

    full_text = "\n".join(
        f"[{seg['timestamp']}] {seg['speaker']}: {seg['text']}"
        for seg in all_segments
    )

    duration_sec = round(max(durations) if durations else 0.0, 3)
    elapsed_sec = round(time.monotonic() - t_start, 3)
    rtf = round(elapsed_sec / duration_sec, 4) if duration_sec > 0.0 else 0.0

    return {
        "call_id": call_id,
        "model": MODEL_NAME,
        "airgap": airgap,
        "duration_sec": duration_sec,
        "elapsed_sec": elapsed_sec,
        "rtf": rtf,
        "channels_processed": channels_processed,
        "segments": all_segments,
        "full_text": full_text,
    }


def build_arg_parser() -> argparse.ArgumentParser:
    """Vytvoří CLI parser pro skript přepisu v `sandbox-airgap`."""
    parser = argparse.ArgumentParser(
        description="Offline stereo přepis hovorů Asterisk MixMonitor přes NVIDIA Parakeet-TDT-0.6B-v3 INT8."
    )
    parser.add_argument(
        "--in-wav",
        default=None,
        help="Cesta k souboru kanálu A (VOLAJÍCÍ, externí strana z -in.wav).",
    )
    parser.add_argument(
        "--out-wav",
        default=None,
        help="Cesta k souboru kanálu B (PRACOVNÍK, interní pracovník Polarity z -out.wav).",
    )
    parser.add_argument(
        "--single-wav",
        default=None,
        help="Cesta k jednomu mono souboru (označí se jako VOLAJÍCÍ).",
    )
    parser.add_argument(
        "--model-dir",
        default=DEFAULT_MODEL_DIR,
        help=f"Adresář s INT8 ONNX modelem Parakeet (výchozí: {DEFAULT_MODEL_DIR}).",
    )
    parser.add_argument(
        "--num-threads",
        type=int,
        default=DEFAULT_NUM_THREADS,
        help=f"Počet vláken pro ONNX Runtime (výchozí: {DEFAULT_NUM_THREADS}).",
    )
    parser.add_argument(
        "--output-json",
        default=None,
        help="Výstupní JSON soubor (pokud není zadán, vypíše se na stdout).",
    )
    parser.add_argument(
        "--call-id",
        default=None,
        help="Volitelný identifikátor hovoru.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.single_wav is not None and (args.in_wav is not None or args.out_wav is not None):
        parser.error("--single-wav nelze kombinovat s --in-wav ani --out-wav.")
    if args.single_wav is None and args.in_wav is None and args.out_wav is None:
        parser.error("Je nutné zadat --in-wav / --out-wav nebo --single-wav.")

    lock_path = Path(os.environ.get("PARAKEET_LOCK_PATH", "/tmp/parakeet-airgap.lock"))
    lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        result = transcribe_call(
            in_wav=args.in_wav,
            out_wav=args.out_wav,
            single_wav=args.single_wav,
            model_dir=args.model_dir,
            num_threads=args.num_threads,
            call_id=args.call_id,
        )
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)
    payload = json.dumps(result, ensure_ascii=False, indent=2)

    if args.output_json:
        out_path = Path(args.output_json)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(payload + "\n", encoding="utf-8")
    else:
        print(payload)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
