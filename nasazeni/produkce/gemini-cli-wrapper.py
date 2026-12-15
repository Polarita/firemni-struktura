#!/usr/bin/env python3
"""Tenký wrapper pro @google/gemini-cli v Paperclipu.

1. Při --output-format stream-json / json doplňuje do JSONL záznamů s využitím tokenů
   pole total_cost_usd podle ceníku v /etc/polarita-paperclip/gemini-rates.json,
   aby FinOps účetnictví Paperclipu počítalo skutečnou útratu v USD místo unpriced ($0.00).
2. Nastavuje GEMINI_CLI_NO_RELAUNCH=true (brání dvojitému spuštění Node.js s 896 MB heapem),
   snižuje CPU prioritu (nice +10) a serializuje souběžné běhy přes flock zámek, aby hromadná
   delegace úkolů mezi ai odděleními nikdy nezahltila RAM/swap hostitele polarita-hq.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

NODE_BIN = "/opt/node/bin/node"
GEMINI_BIN = "/opt/gemini-cli/node_modules/.bin/gemini"
RATES_PATH = Path("/etc/polarita-paperclip/gemini-rates.json")
LOCK_PATH = Path("/tmp/polarita-gemini-run.lock")

DEFAULT_RATES = {
    "gemini-4-hydrogen": {"input_per_1m": 1.50, "cached_per_1m": 0.075, "output_per_1m": 7.50},
    "gemini-4-neon": {"input_per_1m": 3.00, "cached_per_1m": 0.15, "output_per_1m": 15.00},
    "default": {"input_per_1m": 3.00, "cached_per_1m": 0.15, "output_per_1m": 15.00},
}


def load_rates(model: str) -> dict[str, float]:
    table = DEFAULT_RATES
    try:
        if RATES_PATH.is_file():
            loaded = json.loads(RATES_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                table = loaded
    except Exception:
        pass
    m = (model or "").strip().lower()
    if m in table:
        return table[m]
    for k, v in table.items():
        if k != "default" and k in m:
            return v
    return table.get("default", DEFAULT_RATES["default"])


def as_num(val, fallback: float = 0.0) -> float:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    return fallback


def parse_args_meta(argv: list[str]) -> tuple[bool, str]:
    json_mode = False
    model = ""
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("--output-format", "-o") and i + 1 < len(argv):
            fmt = argv[i + 1].strip().lower()
            if fmt in ("stream-json", "json"):
                json_mode = True
            i += 2
            continue
        if a.startswith("--output-format="):
            fmt = a.split("=", 1)[1].strip().lower()
            if fmt in ("stream-json", "json"):
                json_mode = True
        elif a in ("--model", "-m") and i + 1 < len(argv):
            model = argv[i + 1].strip()
            i += 2
            continue
        elif a.startswith("--model="):
            model = a.split("=", 1)[1].strip()
        i += 1
    return json_mode, model


def accumulate_usage(acc: dict[str, float], usage_raw) -> bool:
    if not isinstance(usage_raw, dict) or not usage_raw:
        return False
    um = usage_raw.get("usageMetadata")
    src = um if isinstance(um, dict) and um else usage_raw

    cached = as_num(
        src.get("cached_input_tokens"),
        as_num(src.get("cachedInputTokens"), as_num(src.get("cachedContentTokenCount"), as_num(src.get("cached"), 0.0))),
    )
    prompt = as_num(
        src.get("input_tokens"),
        as_num(src.get("inputTokens"), as_num(src.get("promptTokenCount"), 0.0)),
    )
    tool_in = as_num(src.get("toolUsePromptTokenCount"), 0.0)
    uncached = as_num(src.get("input"), prompt - cached)
    d_in = max(0.0, uncached) + tool_in

    resp = as_num(
        src.get("output_tokens"),
        as_num(src.get("outputTokens"), as_num(src.get("candidatesTokenCount"), 0.0)),
    )
    thoughts = as_num(src.get("thoughtsTokenCount"), 0.0)
    total = as_num(src.get("total_tokens"), as_num(src.get("totalTokenCount"), 0.0))
    d_out = max(resp + thoughts, total - prompt - tool_in)
    d_out = max(0.0, d_out)

    if d_in == 0.0 and cached == 0.0 and d_out == 0.0:
        return False

    acc["input"] += d_in
    acc["cached"] += cached
    acc["output"] += d_out
    return True


def main() -> int:
    os.environ["PATH"] = "/opt/node/bin:/usr/local/bin:/usr/bin:/bin"
    os.environ["NODE_OPTIONS"] = "--max-old-space-size=384"
    os.environ["GEMINI_CLI_NO_RELAUNCH"] = "true"

    parser = argparse.ArgumentParser(add_help=False)
    _, raw_args = parser.parse_known_args()
    args = [str(a) for a in raw_args if "\x00" not in str(a)]
    json_mode, model = parse_args_meta(args)
    cmd = [NODE_BIN, GEMINI_BIN, *args]

    if not json_mode:
        os.execv(NODE_BIN, cmd)

    try:
        os.nice(10)
    except OSError:
        pass

    # Serializace běhů ai agentů (1 běh v RAM najednou) chrání interaktivní portály před swap thrashingem.
    lock_fd = os.open(str(LOCK_PATH), os.O_CREAT | os.O_RDWR, 0o666)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)

        rates = load_rates(model)
        acc = {"input": 0.0, "cached": 0.0, "output": 0.0}

        proc = subprocess.Popen(
            cmd,
            stdin=sys.stdin,
            stdout=subprocess.PIPE,
            stderr=sys.stderr,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )

        def _forward(signum, _frame):
            try:
                proc.send_signal(signum)
            except ProcessLookupError:
                pass

        signal.signal(signal.SIGTERM, _forward)
        signal.signal(signal.SIGINT, _forward)

        assert proc.stdout is not None
        try:
            for raw_line in proc.stdout:
                s = raw_line.strip()
                if s.startswith("{") and s.endswith("}"):
                    try:
                        ev = json.loads(s)
                    except Exception:
                        ev = None
                    if isinstance(ev, dict):
                        ev_model = ev.get("model")
                        if isinstance(ev_model, str) and ev_model.strip():
                            rates = load_rates(ev_model)
                        usage_raw = ev.get("usage") or ev.get("usageMetadata") or ev.get("stats")
                        changed = accumulate_usage(acc, usage_raw)
                        has_cost = any(
                            isinstance(ev.get(k), (int, float)) and not isinstance(ev.get(k), bool)
                            for k in ("total_cost_usd", "cost_usd", "cost")
                        )
                        if not has_cost and (changed or ev.get("type") == "result"):
                            usd = (
                                acc["input"] * rates["input_per_1m"]
                                + acc["cached"] * rates["cached_per_1m"]
                                + acc["output"] * rates["output_per_1m"]
                            ) / 1_000_000.0
                            if (acc["input"] + acc["cached"] + acc["output"]) > 0 and usd < 0.000001:
                                usd = 0.000001
                            ev["total_cost_usd"] = round(usd, 6)
                            sys.stdout.write(json.dumps(ev, ensure_ascii=False) + "\n")
                            sys.stdout.flush()
                            continue
                sys.stdout.write(raw_line)
                sys.stdout.flush()
        finally:
            proc.wait()
        return proc.returncode
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


if __name__ == "__main__":
    sys.exit(main())
