#!/usr/bin/env python3
"""Lokální TTY aktivační nástroj jednatele (1001) pro platební bránu Comgate -> OpenBao.

Bezpečnostní vlastnosti:
- Zadání `merchant` ID a `secret` ze smlouvy Comgate probíhá výhradně přes
  místní terminál (`/dev/tty`) s vypnutým echem (`termios`).
- Žádný secret se nepředává přes CLI argumenty, neukládá na disk ani do chatu.
- JSON se posílá rourou (`stdin`) přímo na `polarita-hq` do OpenBao (`test/data/agent-13001`).
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
import os
import socket
import subprocess
import sys
import termios
from typing import Any, TextIO

BRIDGE_SCRIPT = "/usr/local/lib/polarita-portal/polarita_comgate_bridge.py"
INCUS_PROJECT = "polarita"
HQ_INSTANCE = "polarita-hq"


class _TtyIO:
    """Obousměrná textová obálka nad neseekovatelným znakovým zařízením (`/dev/tty`)."""

    def __init__(self, tty_path: str = "/dev/tty") -> None:
        r_fd: int | None = None
        w_fd: int | None = None
        self._reader: TextIO | None = None
        self._writer: TextIO | None = None
        try:
            r_fd = os.open(tty_path, os.O_RDONLY | os.O_NOCTTY)
            w_fd = os.open(tty_path, os.O_WRONLY | os.O_NOCTTY)
            self._reader = os.fdopen(r_fd, "r", encoding="utf-8", buffering=1)
            r_fd = None
            self._writer = os.fdopen(w_fd, "w", encoding="utf-8", buffering=1)
            w_fd = None
        except Exception:
            if self._reader is not None:
                self._reader.close()
            elif r_fd is not None:
                os.close(r_fd)
            if self._writer is not None:
                self._writer.close()
            elif w_fd is not None:
                os.close(w_fd)
            raise

    def readline(self) -> str:
        assert self._reader is not None
        return self._reader.readline()

    def write(self, data: str) -> int:
        assert self._writer is not None
        return self._writer.write(data)

    def flush(self) -> None:
        assert self._writer is not None
        self._writer.flush()

    def fileno_in(self) -> int:
        assert self._reader is not None
        return self._reader.fileno()

    def close(self) -> None:
        try:
            if self._writer is not None:
                self._writer.close()
        finally:
            if self._reader is not None:
                self._reader.close()

    def __enter__(self) -> _TtyIO:
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()


def _prompt_line(tty: _TtyIO, label: str, *, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    tty.write(f"{label}{suffix}: ")
    tty.flush()
    val = tty.readline()
    if val == "":
        raise KeyboardInterrupt("Vstup přerušen.")
    clean = val.strip()
    return clean if clean else default


def _prompt_secret(tty: _TtyIO, label: str) -> str:
    fd = tty.fileno_in()
    old_attrs = None
    if os.isatty(fd):
        old_attrs = termios.tcgetattr(fd)
        new_attrs = list(old_attrs)
        new_attrs[3] = new_attrs[3] & ~termios.ECHO
        termios.tcsetattr(fd, termios.TCSADRAIN, new_attrs)
    try:
        tty.write(f"{label}: ")
        tty.flush()
        raw = tty.readline()
    finally:
        if old_attrs is not None:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)
        tty.write("\n")
        tty.flush()
    if raw == "":
        raise KeyboardInterrupt("Zadání secretu přerušeno.")
    return raw.rstrip("\r\n")


def _run_bridge(args: Sequence[str], *, stdin_json: dict[str, Any] | None = None) -> dict[str, Any]:
    cmd = ["/usr/bin/python3", "-I", "-B", BRIDGE_SCRIPT, *args]
    if socket.gethostname().split(".")[0] != HQ_INSTANCE:
        cmd = ["incus", "exec", "-T", "--project", INCUS_PROJECT, HQ_INSTANCE, "--", *cmd]
    input_txt = json.dumps(stdin_json, ensure_ascii=False) if stdin_json is not None else None
    done = subprocess.run(cmd, input=input_txt, capture_output=True, text=True, timeout=60, check=False)
    if done.returncode != 0:
        err = (done.stderr or done.stdout or f"rc={done.returncode}").strip()
        raise RuntimeError(f"Volání Comgate mostu selhalo: {err}")
    return dict(json.loads(done.stdout))


def run_interactive_tty(*, tty_path: str = "/dev/tty") -> int:
    with _TtyIO(tty_path) as tty:
        tty.write("=== Polarita Comgate Aktivace (lokální TTY -> OpenBao RAM) ===\n")
        merchant = _prompt_line(tty, "Comgate Merchant ID (ze smlouvy Comgate)")
        if not merchant:
            tty.write("[CHYBA] Merchant ID nesmí být prázdné.\n")
            return 2
        s1 = _prompt_secret(tty, "Comgate Secret (nezobrazuje se)")
        s2 = _prompt_secret(tty, "Potvrďte Comgate Secret znovu")
        if not s1 or s1 != s2:
            tty.write("[CHYBA] Zadané hodnoty se neshodují nebo jsou prázdné.\n")
            return 2
        mode = _prompt_line(tty, "Režim brány po uložení (paused / test / live)", default="test").lower()
        if mode not in {"paused", "test", "live"}:
            tty.write("[CHYBA] Režim musí být 'paused', 'test' nebo 'live'.\n")
            return 2

        payload = {"merchant": merchant, "secret": s1, "mode": mode}
        del s1, s2
        res = _run_bridge(["--store-credentials-stdin", "--json"], stdin_json=payload)
        del payload
        tty.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
        return 0 if res.get("ok") else 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Bezpečný TTY nástroj jednatele pro Comgate OpenBao.")
    parser.add_argument("--status", action="store_true", help="Vypíše aktuální stav Comgate v OpenBao bez tajemství.")
    parser.add_argument("--set-mode", choices=["paused", "test", "live"], default="", help="Přepne režim brány.")
    args = parser.parse_args(list(argv) if argv is not None else None)

    if os.getuid() != 0:
        print("Spusťte s právy root (sudo /usr/local/sbin/polarita-brana-aktivace).", file=sys.stderr)
        return 1
    if args.status:
        res = _run_bridge(["--status", "--json"])
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    if args.set_mode:
        res = _run_bridge(["--set-mode", args.set_mode, "--json"])
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    return run_interactive_tty()


if __name__ == "__main__":
    raise SystemExit(main())
