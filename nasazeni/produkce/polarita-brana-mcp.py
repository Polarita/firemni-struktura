#!/usr/bin/env python3
"""MCP local_stdio most uvnitř `paperclip-test` pro `polarita-agent-brana`.

Spouští se pro konkrétní aplikaci (`--app moodle|zulip|vikunja|vault|paperless|
traccar|chatwoot|medusa|umami|gitea`), automaticky rozpozná volajícího `ai`
agenta z proměnné prostředí `PAPERCLIP_AGENT_ID` nebo z pracovního adresáře
`/agents/<uuid>/` a předá požadavek přes Unix socket `/run/pol-agent-brana/brana.sock`
na nezávislou hostitelskou bránu `polarita-agent-brana.service`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import sys

SOCK_PATH = os.environ.get("POLARITA_BRANA_SOCK", "/run/pol-agent-brana/brana.sock")

APP_TOOLS: dict[str, list[dict]] = {
    "moodle": [
        {
            "name": "call",
            "description": "Čtení Akademie Polarita (Moodle): akce list_courses, list_enrolled_users(course_id), get_grades(course_id, user_id?), list_users(email_contains?).",
            "inputSchema": {
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": ["list_courses", "list_enrolled_users", "get_grades", "list_users"]},
                    "course_id": {"type": "integer"},
                    "user_id": {"type": "integer"},
                    "email_contains": {"type": "string"},
                },
            },
        }
    ],
    "zulip": [
        {
            "name": "call",
            "description": "Týmový chat Zulip pod vlastní identitou bota kanceláře: list_streams, get_messages(stream?, limit?), send_message(stream?, topic, content).",
            "inputSchema": {
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": ["list_streams", "get_messages", "send_message"]},
                    "stream": {"type": "string"},
                    "topic": {"type": "string"},
                    "content": {"type": "string"},
                    "limit": {"type": "integer"},
                },
            },
        }
    ],
    "vikunja": [
        {
            "name": "call",
            "description": "Správa firemních úkolů Vikunja: list_projects, list_tasks(project_id?), create_task(project_id?, title, description?, priority?, due_date?), update_task(task_id, done?, title?, description?, priority?).",
            "inputSchema": {
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": ["list_projects", "list_tasks", "create_task", "update_task"]},
                    "project_id": {"type": "integer"},
                    "task_id": {"type": "integer"},
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                    "priority": {"type": "integer"},
                    "due_date": {"type": "string"},
                    "done": {"type": "boolean"},
                },
            },
        }
    ],
    "vault": [
        {
            "name": "call",
            "description": "Firemní znalostní paměť Vault (jen čtení): list_files(folder?), search(query), read_file(path).",
            "inputSchema": {
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": ["list_files", "search", "read_file"]},
                    "folder": {"type": "string"},
                    "query": {"type": "string"},
                    "path": {"type": "string"},
                },
            },
        }
    ],
    "paperless": [
        {
            "name": "call",
            "description": "Archiv dokumentů Paperless-ngx (mazání zakázáno): list_documents(limit?), search_documents(query, limit?), get_document(document_id), add_note(document_id, note).",
            "inputSchema": {
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": ["list_documents", "search_documents", "get_document", "add_note"]},
                    "query": {"type": "string"},
                    "limit": {"type": "integer"},
                    "document_id": {"type": "integer"},
                    "note": {"type": "string"},
                },
            },
        }
    ],
    "traccar": [
        {
            "name": "call",
            "description": "GPS poloha firemních vozidel Traccar (jen čtení): list_devices, get_positions(device_id?).",
            "inputSchema": {
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": ["list_devices", "get_positions"]},
                    "device_id": {"type": "integer"},
                },
            },
        }
    ],
    "chatwoot": [
        {
            "name": "call",
            "description": "Zákaznická podpora Chatwoot CE (zápis jen interní poznámky private=true): list_conversations(status?), get_messages(conversation_id), add_private_note(conversation_id, content).",
            "inputSchema": {
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": ["list_conversations", "get_messages", "add_private_note"]},
                    "status": {"type": "string"},
                    "conversation_id": {"type": "integer"},
                    "content": {"type": "string"},
                },
            },
        }
    ],
    "medusa": [
        {
            "name": "call",
            "description": "E-shop MedusaJS (jen čtení objednávek a katalogu): list_products, list_orders.",
            "inputSchema": {
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": ["list_products", "list_orders"]},
                },
            },
        }
    ],
    "umami": [
        {
            "name": "call",
            "description": "Webová analytika Umami (jen čtení): list_websites, get_stats(website_id, days?).",
            "inputSchema": {
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": ["list_websites", "get_stats"]},
                    "website_id": {"type": "string"},
                    "days": {"type": "integer"},
                },
            },
        }
    ],
    "gitea": [
        {
            "name": "call",
            "description": "Firemní Git Gitea (čtení + issues/komentáře, zákaz merge): list_repos, list_issues(repo, state?), create_issue(repo, title, body?), add_comment(repo, issue_number, body).",
            "inputSchema": {
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": ["list_repos", "list_issues", "create_issue", "add_comment"]},
                    "repo": {"type": "string"},
                    "state": {"type": "string"},
                    "title": {"type": "string"},
                    "body": {"type": "string"},
                    "issue_number": {"type": "integer"},
                },
            },
        }
    ],
    "rutiny": [
        {
            "name": "call",
            "description": "Centrální registr pravidelných hlídek (Paperclip Routines) a FinOps všech 20 ai agentů (jen čtení, výhradně pro 17005 a 11001): list_routines, list_recent_runs(limit?), audit_overview.",
            "inputSchema": {
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": ["list_routines", "list_recent_runs", "audit_overview"]},
                    "limit": {"type": "integer"},
                },
            },
        }
    ],
}


def detect_agent_id(explicit: str | None) -> str | None:
    if explicit:
        return explicit
    for env_key in ("PAPERCLIP_AGENT_ID", "POLARITA_AGENT_ID", "AGENT_ID"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return val
    cwd = os.getcwd()
    m = re.search(r"/agents/([0-9a-f-]{36})(?:/|$)", cwd)
    if m:
        return m.group(1)
    return None


def call_brana(payload: dict) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(35.0)
        s.connect(SOCK_PATH)
        s.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        chunks = []
        while True:
            buf = s.recv(65536)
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


def main() -> None:
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--app", choices=sorted(APP_TOOLS.keys()))
    group.add_argument("--all", action="store_true", help="Vystaví všechny povolené aplikace kanceláře pod jejich názvy (moodle, zulip, ...)")
    parser.add_argument("--agent-id", default=None)
    args = parser.parse_args()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        msg_id = msg.get("id")
        method = msg.get("method")
        if method == "initialize":
            server_name = "polarita-brana" if args.all else f"polarita-{args.app}"
            respond(
                msg_id,
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": server_name, "version": "1.1.0"},
                },
            )
        elif method == "notifications/initialized":
            continue
        elif method == "tools/list":
            if args.all:
                aid = detect_agent_id(args.agent_id)
                allowed_apps = sorted(APP_TOOLS.keys())
                if aid:
                    try:
                        meta = call_brana({"app": "_meta", "action": "allowed_apps", "args": {}, "agent_id": aid})
                        if meta.get("ok") and isinstance(meta.get("apps"), list):
                            allowed_apps = [a for a in meta["apps"] if a in APP_TOOLS]
                    except Exception:
                        pass
                tools = [{**APP_TOOLS[a][0], "name": a} for a in allowed_apps]
            else:
                tools = APP_TOOLS[args.app]
            respond(msg_id, {"tools": tools})
        elif method == "tools/call":
            params = msg.get("params") or {}
            tool_name = str(params.get("name") or "").strip().lower()
            app = tool_name if args.all else args.app
            tool_args = dict(params.get("arguments") or {})
            action = tool_args.pop("action", "")
            req = {
                "app": app,
                "action": action,
                "args": tool_args,
                "agent_id": detect_agent_id(args.agent_id),
            }
            try:
                res = call_brana(req)
                is_err = not bool(res.get("ok"))
                respond(
                    msg_id,
                    {
                        "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}],
                        "isError": is_err,
                    },
                )
            except Exception as exc:
                respond(
                    msg_id,
                    {
                        "content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)}],
                        "isError": True,
                    },
                )
        elif msg_id is not None:
            respond(msg_id, error={"code": -32601, "message": f"Method not found: {method}"})


if __name__ == "__main__":
    main()
