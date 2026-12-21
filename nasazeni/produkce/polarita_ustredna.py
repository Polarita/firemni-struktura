"""Jedno řízené spojení hlasové služby s ústřednou přes Incus.

V kontejneru běží pod účtem ústředny po dobu života roury. Žádný síťový
port, přihlášení ani trvalý soubor s číslem volajícího. Obsah hovoru
nepatří do argumentů programu ani do výstupů chyb.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import select
import subprocess
import sys
import tempfile
import threading
import time


def _spool(content, deadline, spool=Path("/var/spool/asterisk")):
    if len(content) > 1024 or not content.startswith("Channel: ") or "\x00" in content:
        raise ValueError("Chybná žádost.")
    with tempfile.NamedTemporaryFile(dir=spool / "tmp", prefix="recepce-", delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(content.encode())
            f.close()
            if time.time() >= deadline:
                raise TimeoutError
            tmp.rename(spool / "outgoing" / (tmp.name + ".call"))
        finally:
            tmp.unlink(missing_ok=True)
    return "queued"


def _command(cmd):
    # Všechny pokyny skládá služba. Web ani hlasový model neposkytují text příkazu.
    if not re.fullmatch(
        r"core show channels (?:concise|count)|pjsip show aor [0-9]{4}|"
        r"database (?:get|del) polarita_screen [im][a-f0-9]{12}|"
        r"database (?:get|del) polarita_bridge [a-f0-9-]{36}|"
        r"database put polarita_bridge [a-f0-9-]{36} owner-[a-f0-9]{12}:"
        r"(?:PJSIP/[a-zA-Z0-9_.-]+-[a-f0-9]+|Local/[im][a-f0-9]{12}@polarita-screen-dial-[a-f0-9]+;1)|"
        r"channel request hangup Local/[im][a-f0-9]{12}@polarita-screen-dial-[a-f0-9]+;1",
        cmd
    ):
        raise ValueError("Neznámý pokyn.")
    return subprocess.run(["/usr/sbin/asterisk", "-rx", cmd], capture_output=True,
                          timeout=2, check=True, text=True).stdout


def _worker():
    os.chdir("/")
    for line in sys.stdin:
        try:
            op, value, deadline = json.loads(line)
            if time.time() >= deadline or op not in ("call", "cli"):
                raise ValueError
            result = _spool(value, deadline) if op == "call" else _command(value)
        except Exception:
            result = None
        print(json.dumps(result), flush=True)


class Pbx:
    """Krátké atomické operace, žádný zámek během zvonění. Neopakuj nejasný pokus."""

    def __init__(self, instance):
        self.instance = instance
        self.proc = None
        self.lock = threading.Lock()
        self.connected = False

    def ready(self):
        p = self.proc
        return bool(self.connected and p and p.poll() is None)

    def _start(self):
        return subprocess.Popen(
            ["incus", "exec", "-T", self.instance, "--", "runuser", "-u", "asterisk", "--",
             "/usr/bin/python3", "-I", "-B", "-u", "-c", Path(__file__).read_text(encoding="utf-8")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)

    def _end(self):
        self.connected = False
        p, self.proc = self.proc, None
        if p:
            p.stdin.close()
            p.stdout.close()
            if p.poll() is None:
                try:
                    p.wait(timeout=0.4)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait(timeout=1)

    def close(self):
        with self.lock:
            self._end()

    def request(self, op, value, *, timeout=4.0):
        end = time.monotonic() + timeout
        if not self.lock.acquire(timeout=timeout):
            raise TimeoutError("Ústředna je zaneprázdněná.")
        try:
            if self.proc is None or self.proc.poll() is not None:
                self._end()
                # První čtení v samoobsluze nebo po restartu kontejneru zahrnuje start Incus.
                # Čas pro zápis žádosti o vytočení se tím neprodlužuje.
                if op == "cli" and value.startswith(("pjsip show aor ", "core show channels ")):
                    end = max(end, time.monotonic() + 22)
                self.proc = self._start()
            p = self.proc
            remaining = max(0.0, end - time.monotonic())
            msg = (json.dumps([op, value, time.time() + remaining]) + "\n").encode()
            if not remaining or len(msg) > 4096 or p.stdin.write(msg) != len(msg):
                raise TimeoutError("Pokyn nebyl potvrzen.")
            buf = bytearray()
            while not buf.endswith(b"\n"):
                left = end - time.monotonic()
                if left <= 0 or not select.select([p.stdout], [], [], left)[0]:
                    raise TimeoutError("Ústředna neodpověděla včas.")
                block = os.read(p.stdout.fileno(), 65536)
                if not block or len(buf) > 1048576:
                    raise RuntimeError("Spojení s ústřednou bylo přerušeno.")
                buf += block
            result = json.loads(buf)
            if not isinstance(result, str):
                raise RuntimeError("Ústředna pokyn nepotvrdila.")
            self.connected = True
            return result
        except Exception:
            self._end()
            raise
        finally:
            self.lock.release()

    def warmup(self):
        try:
            self.request("cli", "core show channels count", timeout=45)
        except Exception:
            print("telefon pbx=unavailable", flush=True)


if __name__ == "__main__":
    _worker()
