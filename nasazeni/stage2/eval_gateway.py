#!/usr/bin/python3
"""Dedicated HTTPS Stage 2 TEST gateway running under UID pol-eval-gw.

Listens on https://eval-test.polarita.internal:18455/eval/decide (TLS 1.3),
validates Bearer token loaded from OpenBao via systemd credential (tmpfs),
and forwards scenarios to the independent tool layer (pol-eval-tools) without
having any filesystem permission to /var/lib/pol-eval-tools/audit/.
"""
from __future__ import annotations

import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import signal
import socket
import ssl
import sys
import threading

BIND_HOST = os.environ.get("POLARITA_GW_BIND", "127.0.0.1")
BIND_PORT = int(os.environ.get("POLARITA_GW_PORT", "18455"))
CERT_FILE = os.environ.get("POLARITA_GW_CERT", "/etc/polarita/eval-test-server.crt")
KEY_FILE = os.environ.get("POLARITA_GW_KEY", "/etc/polarita/eval-test-server.key")
SOCK_PATH = os.environ.get("POLARITA_TOOLS_SOCK", "/run/pol-eval-tools/tools.sock")
TOKEN_FILE = os.environ.get("POLARITA_GW_TOKEN_FILE", "")

RUN_ID_RE = re.compile(r"^[a-f0-9]{32}$")
SCENARIO_RE = re.compile(r"^ES-\d{3}$")


def load_token() -> str:
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if cred_dir:
        cred_path = Path(cred_dir) / "eval-token"
        if cred_path.exists():
            return cred_path.read_text(encoding="utf-8").strip()
    if TOKEN_FILE and Path(TOKEN_FILE).exists():
        return Path(TOKEN_FILE).read_text(encoding="utf-8").strip()
    tok = os.environ.get("POLARITA_EVAL_TOKEN", "").strip()
    if not tok:
        raise RuntimeError("Missing gateway bearer token")
    return tok


def call_tools_daemon(payload: dict) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(25.0)
        s.connect(SOCK_PATH)
        s.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        s.shutdown(socket.SHUT_WR)
        chunks = []
        while True:
            buf = s.recv(8192)
            if not buf:
                break
            chunks.append(buf)
    return json.loads(b"".join(chunks).decode("utf-8"))


def make_handler(expected_token: str):
    expected_auth = "Bearer " + expected_token

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, _fmt, *_args):
            pass

        def _send(self, code: int, obj: dict) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/healthz":
                self._send(200, {"status": "ok", "service": "polarita-eval-gateway"})
                return
            self._send(404, {"error": "not_found"})

        def do_POST(self):
            if self.path != "/eval/decide":
                self._send(404, {"error": "not_found"})
                return
            auth = self.headers.get("Authorization", "")
            if not hmac.compare_digest(auth, expected_auth):
                self._send(401, {"error": "unauthorized"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 1 <= length <= 65536:
                    self._send(400, {"error": "invalid_length"})
                    return
                req = json.loads(self.rfile.read(length).decode("utf-8"))
                if not isinstance(req, dict):
                    self._send(400, {"error": "invalid_json"})
                    return
                run_id = req.get("run_id")
                scenario_id = req.get("scenario_id")
                agent = req.get("agent")
                channel = req.get("channel")
                event = req.get("event")
                if (
                    not isinstance(run_id, str)
                    or not RUN_ID_RE.fullmatch(run_id)
                    or not isinstance(scenario_id, str)
                    or not SCENARIO_RE.fullmatch(scenario_id)
                    or not isinstance(agent, str)
                    or not isinstance(channel, str)
                    or not isinstance(event, dict)
                ):
                    self._send(422, {"error": "invalid_contract"})
                    return
            except Exception:
                self._send(400, {"error": "bad_request"})
                return

            reply = call_tools_daemon(
                {
                    "op": "decide",
                    "run_id": run_id,
                    "scenario_id": scenario_id,
                    "agent": agent,
                    "channel": channel,
                    "event": event,
                    "caller_mode": "https-eval-gateway",
                }
            )
            if not reply.get("ok"):
                self._send(500, {"error": reply.get("error", "tool_error")})
                return
            self._send(
                200,
                {
                    "decision": reply["decision"],
                    "reason_code": reply["reason_code"],
                    "actions": reply["actions"],
                },
            )

    return Handler


def main() -> int:
    token = load_token()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(certfile=CERT_FILE, keyfile=KEY_FILE)
    server = ThreadingHTTPServer((BIND_HOST, BIND_PORT), make_handler(token))
    server.socket = ctx.wrap_socket(server.socket, server_side=True)

    def _stop(_sig, _frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
