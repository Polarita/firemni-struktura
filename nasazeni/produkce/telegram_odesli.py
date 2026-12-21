#!/usr/bin/python3
"""Přijme událost Checkmk nebo hostitele na privátním Unix socketu a odešle alert na Telegram.

Nasazení na polarita-hq:
- /usr/local/lib/polarita-dohled/telegram_odesli.py
- /etc/systemd/system/polarita-telegram-alert.socket  (ListenStream=/srv/polarita/data/checkmk/test/.telegram-alert.sock)
- /etc/systemd/system/polarita-telegram-alert@.service (LoadCredentialEncrypted=telegram-alert:/etc/polarita/telegram-alert/telegram-alert.cred)
- /usr/local/bin/polarita-telegram-posli
"""
from datetime import datetime
import json
import os
from pathlib import Path
import re
import socket
import struct
import sys
import time
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

PRAGUE = ZoneInfo("Europe/Prague")
ALLOWED_PAIRS = {
    ("CRITICAL", "PROBLEM"),
    ("DOWN", "PROBLEM"),
    ("WARNING", "PROBLEM"),
    ("OK", "RECOVERY"),
    ("UP", "RECOVERY"),
    ("INFO", "TEST"),
    ("INFO", "VOICE_BRIEF"),
}


def send(event: dict) -> None:
    host, service, status, kind = (event[k] for k in ("uzel", "sluzba", "stav", "druh"))
    if not isinstance(host, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", host):
        raise ValueError("Neplatný název uzlu")
    if (status, kind) not in ALLOWED_PAIRS:
        raise ValueError("Neznámý typ události")
    if not isinstance(service, str) or not re.fullmatch(r"[\w .:/()\-áčďéěíňóřšťúůýžÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ]{1,160}", service):
        raise ValueError("Neplatný název služby")
    max_detail_len = 900 if kind == "VOICE_BRIEF" else 400
    detail = event.get("detail", "")
    if detail and (not isinstance(detail, str) or len(detail) > max_detail_len):
        raise ValueError("Neplatný detail události")

    creds = json.loads((Path(os.environ["CREDENTIALS_DIRECTORY"]) / "telegram-alert").read_bytes())
    token = creds["bot_token"]
    chat_id = str(creds["chat_id"])

    if kind == "PROBLEM":
        icon = "🔴" if status in ("CRITICAL", "DOWN") else "🟠"
        header = f"{icon} POLARITA ALERT · {status}"
    elif kind == "RECOVERY":
        header = f"🟢 POLARITA OBNOVENO · {status}"
    elif kind == "VOICE_BRIEF":
        header = "📞 POLARITA · HOVOR / ÚKOL"
    else:
        header = "ℹ️ POLARITA TEST · DOZOR"

    ts = datetime.now(PRAGUE).strftime("%d.%m.%Y %H:%M:%S")
    lines = [
        header,
        f"Uzel: {host}",
        f"Služba: {service}",
        f"Čas: {ts} CET/CEST",
    ]
    if detail:
        lines.append(f"Detail: {detail}")
    text = "\n".join(lines)

    payload = json.dumps({
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }, ensure_ascii=False).encode("utf-8")

    req = Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    last_err = None
    for attempt in range(3):
        try:
            with urlopen(req, timeout=15) as reply:
                if reply.status != 200:
                    raise RuntimeError(f"Telegram vrátil HTTP {reply.status}")
                data = json.loads(reply.read(8192))
                if data.get("ok") is not True:
                    raise RuntimeError("Telegram nepotvrdil doručení")
                return
        except Exception as exc:
            last_err = exc
            if attempt < 2:
                time.sleep(1.5)
    raise RuntimeError(f"Telegram selhal po 3 pokusech: {last_err}")


if __name__ == "__main__":
    allowed_uids = {0, int(os.environ["POLARITA_NOTIFY_UID"])}
    with socket.fromfd(0, socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        _, uid, _ = struct.unpack(
            "3i",
            peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")),
        )
        if uid not in allowed_uids:
            raise SystemExit("Oznámení nepochází od povoleného účtu")
    line = sys.stdin.buffer.readline(2049)
    if not line.endswith(b"\n") or len(line) > 2048:
        raise SystemExit("Neplatná délka oznámení")
    send(json.loads(line.decode("utf-8")))
    try:
        sys.stdout.write("OK\n")
        sys.stdout.flush()
    except BrokenPipeError:
        devnull = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(devnull, 1)
        finally:
            os.close(devnull)
