#!/usr/bin/env python3
"""Lokální TTY aktivační nástroj jednatele (1001) pro ISDS w9bbdva -> OpenBao.

Bezpečnostní vlastnosti:
- Zadání přihlašovacího jména a hesla pověřené osoby z `mojedatovaschranka.cz` probíhá
  výhradně přes místní terminál (`/dev/tty`) s vypnutým echem (`termios`).
- Žádné heslo se nepředává přes argumenty příkazové řádky, neukládá na disk ani do chatu.
- JSON je předán rourou (`stdin`) přímo na `polarita-hq` do OpenBao (`test/data/stav-podatelny`).
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import termios
from typing import Any, TextIO

BRIDGE_SCRIPT = "/usr/local/lib/polarita-portal/polarita_isds_bridge.py"
INCUS_PROJECT = "polarita"
HQ_INSTANCE = "polarita-hq"
DEFAULT_DATABOX_ID = "w9bbdva"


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
        raise KeyboardInterrupt("Zadání hesla přerušeno.")
    return raw.rstrip("\r\n")


def _run_bridge(args: Sequence[str], *, stdin_json: Mapping_or_dict | None = None) -> dict[str, Any]:
    cmd = ["/usr/bin/python3", "-I", "-B", BRIDGE_SCRIPT, *args]
    if socket.gethostname().split(".")[0] != HQ_INSTANCE:
        cmd = ["incus", "exec", "-T", "--project", INCUS_PROJECT, HQ_INSTANCE, "--", *cmd]
    input_txt = json.dumps(stdin_json, ensure_ascii=False) if stdin_json is not None else None
    done = subprocess.run(cmd, input=input_txt, capture_output=True, text=True, timeout=60, check=False)
    if done.returncode != 0:
        err = (done.stderr or done.stdout or f"rc={done.returncode}").strip()
        raise RuntimeError(f"Volání ISDS mostu selhalo: {err}")
    return dict(json.loads(done.stdout))


Mapping_or_dict = dict[str, Any]


def run_interactive_tty(*, tty_path: str = "/dev/tty") -> int:
    with _TtyIO(tty_path) as tty:
        tty.write("=== Polarita ISDS Aktivace (lokální TTY -> OpenBao RAM) ===\n")
        tty.write("Zadávejte údaje výhradně pro Pověřenou osobu (pouze pro čtení) z mojedatovaschranka.cz.\n")
        databox_id = _prompt_line(tty, "ID datové schránky", default=DEFAULT_DATABOX_ID).lower()
        env_mode = _prompt_line(tty, "Prostředí (prod = mojedatovaschranka.cz / czebox)", default="prod").lower()
        if env_mode not in {"prod", "czebox"}:
            tty.write("[CHYBA] Prostředí musí být 'prod' nebo 'czebox'.\n")
            return 2
        username = _prompt_line(tty, "Přihlašovací jméno pověřené osoby ISDS")
        if not username or ":" in username:
            tty.write("[CHYBA] Přihlašovací jméno nesmí být prázdné ani obsahovat ':'.\n")
            return 2
        pw1 = _prompt_secret(tty, "Heslo pověřené osoby ISDS (nezobrazuje se)")
        pw2 = _prompt_secret(tty, "Potvrďte heslo znovu")
        if not pw1 or pw1 != pw2:
            tty.write("[CHYBA] Hesla se neshodují nebo jsou prázdná.\n")
            return 2
        isds_mode = _prompt_line(tty, "Režim po uložení (paused / active_readonly)", default="active_readonly").lower()
        if isds_mode not in {"paused", "active_readonly"}:
            tty.write("[CHYBA] Režim musí být 'paused' nebo 'active_readonly'.\n")
            return 2

        payload = {
            "databox_id": databox_id,
            "env_mode": env_mode,
            "isds_mode": isds_mode,
            "username": username,
            "password": pw1,
            "verify_connection": isds_mode == "active_readonly",
        }
        del pw1, pw2
        res = _run_bridge(["--store-credentials-stdin", "--json"], stdin_json=payload)
        del payload
        tty.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
        return 0 if res.get("ok") else 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Bezpečný TTY nástroj jednatele pro ISDS OpenBao.")
    parser.add_argument("--status", action="store_true", help="Vypíše aktuální stav ISDS v OpenBao bez hesel.")
    parser.add_argument("--set-mode", choices=["paused", "active_readonly"], default="", help="Přepne režim ISDS.")
    args = parser.parse_args(list(argv) if argv is not None else None)

    if os.getuid() != 0:
        print("Spusťte s právy root (sudo /usr/local/sbin/polarita-isds-aktivace).", file=sys.stderr)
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
