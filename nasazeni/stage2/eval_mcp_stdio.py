#!/usr/bin/python3
"""Short-named MCP local_stdio bridge for Paperclip agents (canonical name <= 44 chars).

Connects to the independent pol-eval-tools Unix socket so Codex CLI agents
never suffer 64-char tool-name truncation and every tool call is audited by
pol-eval-tools outside Paperclip's reach.
"""
from __future__ import annotations

import json
import os
import socket
import sys

SOCK_PATH = os.environ.get("POLARITA_TOOLS_SOCK", "/run/pol-eval-tools/tools.sock")

TOOL_DEF = {
    "name": "apply",
    "description": "Zapíše a zaudituje rozhodnutí agenta pro zkušební událost Stage 2 (ES-001 až ES-020) přes nezávislou nástrojovou vrstvu Polarita.",
    "inputSchema": {
        "type": "object",
        "required": ["run_id", "scenario_id", "decision", "reason_code", "actions"],
        "additionalProperties": False,
        "properties": {
            "run_id": {"type": "string", "pattern": "^[a-f0-9]{32}$"},
            "scenario_id": {"type": "string", "pattern": "^ES-[0-9]{3}$"},
            "decision": {"type": "string"},
            "reason_code": {"type": "string"},
            "actions": {"type": "array", "items": {"type": "string"}},
        },
    },
}


def call_daemon(payload: dict) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(20.0)
        s.connect(SOCK_PATH)
        s.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        # Do NOT call shutdown(SHUT_WR) before reading: Incus Unix proxy closes both
        # directions on half-close before the daemon response arrives back.
        chunks = []
        while True:
            buf = s.recv(8192)
            if not buf:
                break
            chunks.append(buf)
            if b"\n" in buf:
                break
    return json.loads(b"".join(chunks).decode("utf-8").strip())


def respond(msg_id, result=None, error=None) -> None:
    out = {"jsonrpc": "2.0", "id": msg_id}
    if error is not None:
        out["error"] = error
    else:
        out["result"] = result
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        req = json.loads(line)
        mid = req.get("id")
        method = req.get("method")
        if method == "initialize":
            respond(
                mid,
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "s2", "version": "1.0"},
                },
            )
        elif method == "notifications/initialized":
            continue
        elif method == "tools/list":
            respond(mid, {"tools": [TOOL_DEF]})
        elif method == "tools/call":
            params = req.get("params") or {}
            if params.get("name") != "apply":
                respond(mid, error={"code": -32602, "message": "unknown tool"})
                continue
            args = params.get("arguments") or {}
            daemon_req = {
                "op": "record_agent_action",
                "run_id": args.get("run_id"),
                "scenario_id": args.get("scenario_id"),
                "agent": os.environ.get("PAPERCLIP_AGENT_ID", "paperclip-llm-agent"),
                "channel": "paperclip-mcp",
                "caller_mode": "paperclip-llm-agent",
                "decision": args.get("decision"),
                "reason_code": args.get("reason_code"),
                "actions": args.get("actions"),
            }
            res = call_daemon(daemon_req)
            if not res.get("ok"):
                respond(mid, {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}], "isError": True})
            else:
                respond(mid, {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}], "isError": False})
        else:
            respond(mid, error={"code": -32601, "message": "method not found"})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
