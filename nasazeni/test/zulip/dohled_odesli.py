"""Přijme stav Checkmk na privátním Unix socketu a zavolá nativní webhook Zulipu."""
from datetime import datetime, timezone
import errno
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import signal
import socket
import struct
import sys
import time
from urllib.parse import urlencode

TRANSIENT_HTTP_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_RETRY_BACKOFF_S = (1.5, 3.0)
DEFAULT_HTTP_TIMEOUT_S = 12


def _extract_safe_zulip_error(raw_body):
    """Vrátí zkrácený diagnostický popis chyby Zulipu bez jakýchkoli tajemství."""
    try:
        parsed = json.loads(raw_body)
        if isinstance(parsed, dict):
            code = str(parsed.get("code") or "").strip()
            msg = str(parsed.get("msg") or "").strip()
            parts = [p for p in (code, msg) if p]
            if parts:
                return " / ".join(parts)[:180]
    except (ValueError, TypeError):
        pass
    return ""


def send(
    event,
    *,
    max_attempts=DEFAULT_MAX_ATTEMPTS,
    retry_backoff_s=DEFAULT_RETRY_BACKOFF_S,
    timeout_s=DEFAULT_HTTP_TIMEOUT_S,
    conn_factory=HTTPConnection,
    sleep_fn=time.sleep,
):
    host, service, status, kind = (event[k] for k in ("uzel","sluzba","stav","druh"))
    if host != "polarita-hq" or (status,kind) not in (
        ("CRITICAL","PROBLEM"), ("DOWN","PROBLEM"), ("OK","RECOVERY"), ("UP","RECOVERY")
    ):
        raise ValueError("Neznámý typ události")
    if not isinstance(service,str) or not re.fullmatch(r"[\w .:/()\-]{1,128}",service):
        raise ValueError("Neplatný název služby")
    credentials = Path(os.environ["CREDENTIALS_DIRECTORY"])
    key = json.loads((credentials/"zulip-webhook").read_bytes())
    message = f"Checkmk TEST · {host} · {service} · {status} ({kind})"
    fields = {"api_key":key, "stream":"17-it-secops", "topic":f"POL-{datetime.now(timezone.utc).year}-00000",
              "payload":json.dumps({"text":message},ensure_ascii=False)}
    encoded = urlencode(fields)
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Host": os.environ["POLARITA_WEB"] + ":8444",
    }
    attempts = max(1, int(max_attempts))
    last_error = None
    for attempt in range(1, attempts + 1):
        conn = conn_factory("127.0.0.1", 18184, timeout=timeout_s)
        try:
            conn.request("POST", "/api/v1/external/slack_incoming", encoded, headers=headers)
            reply = conn.getresponse()
            raw_body = reply.read(4096)
            if reply.status == 200:
                data = json.loads(raw_body)
                if data.get("result") != "success" or data.get("ok") is not True:
                    raise RuntimeError("Zulip nepotvrdil webhook")
                return data
            detail = _extract_safe_zulip_error(raw_body)
            err_msg = f"Zulip vrátil HTTP {reply.status}" + (f" ({detail})" if detail else "")
            if reply.status in TRANSIENT_HTTP_STATUSES and attempt < attempts:
                last_error = RuntimeError(err_msg)
            else:
                raise RuntimeError(err_msg)
        except (TimeoutError, OSError, HTTPException) as exc:
            if attempt >= attempts:
                raise
            last_error = exc
        finally:
            conn.close()
        delay_idx = min(attempt - 1, len(retry_backoff_s) - 1) if retry_backoff_s else -1
        if delay_idx >= 0 and retry_backoff_s[delay_idx] > 0:
            sleep_fn(retry_backoff_s[delay_idx])
    raise last_error or RuntimeError("Doručení webhooku do Zulipu selhalo")


def _redirect_stdout_to_devnull() -> None:
    """Přesměruje FD 1 na /dev/null a vyprázdní buffer, aby Python při ukončení neskončil kódem 120."""
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
    except OSError:
        return
    try:
        os.dup2(devnull, 1)
    except OSError:
        pass
    finally:
        try:
            os.close(devnull)
        except OSError:
            pass
    try:
        sys.stdout.flush()
    except OSError:
        pass


def _write_client_ack(payload: str = "OK\n", *, stream=None) -> bool:
    """Bezpečně zapíše potvrzení klientovi na socket; předčasné zavření socketu nezpůsobí exit 120."""
    out = sys.stdout if stream is None else stream
    try:
        out.write(payload)
        out.flush()
        return True
    except (BrokenPipeError, ConnectionResetError):
        if stream is None:
            _redirect_stdout_to_devnull()
        return False
    except OSError as exc:
        if exc.errno in (errno.EPIPE, errno.ECONNRESET, errno.ESHUTDOWN):
            if stream is None:
                _redirect_stdout_to_devnull()
            return False
        raise


def main() -> int:
    if hasattr(signal, "SIGPIPE"):
        signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    with socket.fromfd(0, socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        _, uid, _ = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
        if uid != int(os.environ["POLARITA_NOTIFY_UID"]):
            raise SystemExit("Oznámení nepochází od účtu lokality Checkmk")
    line = sys.stdin.buffer.readline(2049)
    if not line.endswith(b"\n") or len(line) > 2048:
        raise SystemExit("Neplatná délka oznámení")
    send(json.loads(line))
    _write_client_ack("OK\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
