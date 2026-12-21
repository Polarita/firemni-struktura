#!/usr/bin/env python3
"""MCP local_stdio most uvnitř `paperclip-test` pro `polarita-agent-brana`.

Spouští se s `--all` nebo pro konkrétní aplikaci (`--app ...`), automaticky
rozpozná volajícího `ai` agenta z proměnné prostředí `PAPERCLIP_AGENT_ID` nebo
z pracovního adresáře `/agents/<uuid>/`, podmíněně zaregistruje výhradně
povolené nástroje a akce podle jeho role (např. `3601` nedostane žádný
zápisový ani návrhový nástroj) a předá požadavek přes Unix socket
`/run/pol-agent-brana/brana.sock` na hostitelskou bránu `polarita-agent-brana.service`.
"""

from __future__ import annotations

import argparse
import copy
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
            "description": "Centrální registr pravidelných hlídek (Paperclip Routines) a FinOps všech 20 ai agentů (jen čtení, výhradně pro 3705 a 3101): list_routines, list_recent_runs(limit?), audit_overview.",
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
    "spisy": [
        {
            "name": "call",
            "description": "ERP /spisy (2-krokové vyhledávání pro FinOps úsporu + návrhy mutací výhradně přes Decisions s validate_only=true): search_ids(query?, branch?, client_id?, limit?), get_detail(case_id, include_stream?), list_clients(query?, limit?), propose_spis_vazba(case_id, klient_id?, objekt_id?, zarizeni_id?, reason, validate_only?), propose_stream_note(case_id, zdroj, titulek, detail?, odkaz?, validate_only?).",
            "inputSchema": {
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "search_ids",
                            "get_detail",
                            "list_clients",
                            "propose_spis_vazba",
                            "propose_stream_note",
                        ],
                    },
                    "query": {"type": "string"},
                    "branch": {"type": "integer"},
                    "client_id": {"type": "string"},
                    "limit": {"type": "integer"},
                    "case_id": {"type": "string"},
                    "include_stream": {"type": "boolean"},
                    "klient_id": {"type": "string"},
                    "objekt_id": {"type": "string"},
                    "zarizeni_id": {"type": "string"},
                    "reason": {"type": "string"},
                    "zdroj": {"type": "string", "enum": ["email", "chatwoot", "hovor", "paperless", "fotka", "revize", "faktura", "zapis"]},
                    "titulek": {"type": "string"},
                    "detail": {"type": "string"},
                    "odkaz": {"type": "string"},
                    "validate_only": {"type": "boolean", "description": "Pokud true, provede pouze dry-run validaci vstupu bez zápisu do DB i bez založení Decisions."},
                },
            },
        }
    ],
    "lhutnik": [
        {
            "name": "call",
            "description": "ERP Lhůtník, zkoušky Akademie (Clean Room bez PII), měřidla a obchodní KPI (/lhutnik/, /zkousky, /lhutnik/meridla, /api/kpi): search_deadlines(query?, limit?), get_kpi, list_exams, list_instruments(query?, stav?, semafor?), revision_instrument_header(case_id), propose_deadline_alert(case_id, datum_do, poznamka, validate_only?).",
            "inputSchema": {
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "search_deadlines",
                            "get_kpi",
                            "list_exams",
                            "list_instruments",
                            "revision_instrument_header",
                            "propose_deadline_alert",
                        ],
                    },
                    "query": {"type": "string"},
                    "limit": {"type": "integer"},
                    "stav": {"type": "string"},
                    "semafor": {"type": "string"},
                    "case_id": {"type": "string"},
                    "datum_do": {"type": "string", "description": "Datum ve formátu YYYY-MM-DD."},
                    "poznamka": {"type": "string"},
                    "validate_only": {"type": "boolean", "description": "Pokud true, provede pouze dry-run validaci bez zápisu do DB i bez Decisions."},
                },
            },
        }
    ],
    "wms": [
        {
            "name": "call",
            "description": "Elektro WMS sklad MAIN-101 (2-krokové vyhledávání + návrhy výdeje přes Decisions s validate_only=true): list_warehouses, search_stock_ids(query?, limit?), get_stock_detail(item_id), propose_stock_issue(case_id, sku, quantity, unit?, warehouse?, reason, validate_only?).",
            "inputSchema": {
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "list_warehouses",
                            "search_stock_ids",
                            "get_stock_detail",
                            "propose_stock_issue",
                        ],
                    },
                    "query": {"type": "string"},
                    "limit": {"type": "integer"},
                    "item_id": {"type": "string"},
                    "case_id": {"type": "string"},
                    "sku": {"type": "string"},
                    "quantity": {"type": "number"},
                    "unit": {"type": "string", "enum": ["ks", "m", "bal", "sada", "kg"]},
                    "warehouse": {"type": "string", "enum": ["MAIN-101"]},
                    "reason": {"type": "string"},
                    "validate_only": {"type": "boolean", "description": "Pokud true, provede pouze dry-run validaci bez zápisu do DB i bez Decisions."},
                },
            },
        }
    ],
    "memory": [
        {
            "name": "call",
            "description": (
                "Sdílená firemní CoALA paměť Polarity (izolovaná podle kanceláře): "
                "recent_episodes(hours?, limit?, query?, source_type?, office_scope?), "
                "search_episodes(query, hours?, limit?, source_type?, office_scope?), "
                "search_facts(query?, limit?, office_scope?, as_of?), "
                "record_fact(subject, predicate, object_value, office_scope?)."
            ),
            "inputSchema": {
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["recent_episodes", "search_episodes", "search_facts", "record_fact"],
                    },
                    "query": {"type": "string"},
                    "source_type": {
                        "type": "string",
                        "enum": ["voice_call", "voice_callback", "paperclip_issue", "decision", "system"],
                    },
                    "office_scope": {"type": "string"},
                    "hours": {"type": "integer"},
                    "limit": {"type": "integer"},
                    "as_of": {"type": "string"},
                    "subject": {"type": "string"},
                    "predicate": {"type": "string"},
                    "object_value": {"type": "string"},
                },
            },
        }
    ],
}

WRITE_ACTION_NAMES: set[str] = {
    "send_message",
    "create_task",
    "update_task",
    "add_note",
    "add_private_note",
    "create_issue",
    "add_comment",
    "propose_spis_vazba",
    "propose_stream_note",
    "propose_deadline_alert",
    "propose_stock_issue",
    "record_fact",
}


def filter_tool_schema(app: str, allowed_actions: list[str], tool_name: str, read_only: bool = False) -> dict | None:
    """Podmíněně sestaví definici MCP nástroje pouze s povolenými akcemi daného agenta."""
    if app not in APP_TOOLS or not allowed_actions:
        return None
    tool = copy.deepcopy(APP_TOOLS[app][0])
    tool["name"] = tool_name
    action_prop = tool["inputSchema"]["properties"]["action"]
    valid_enum = [a for a in action_prop["enum"] if a in allowed_actions]
    if not valid_enum:
        return None
    action_prop["enum"] = valid_enum
    has_write = any(a in WRITE_ACTION_NAMES for a in valid_enum)
    if not has_write:
        # Pro Read-Only agenta odstraň i parametry používané výhradně pro zápis/návrhy
        for prop_key in ("validate_only", "reason", "klient_id", "objekt_id", "zarizeni_id", "zdroj", "titulek", "detail", "odkaz", "datum_do", "poznamka", "sku", "quantity", "unit", "warehouse", "note", "content", "topic", "title", "description", "priority", "due_date", "done", "body", "subject", "predicate", "object_value"):
            tool["inputSchema"]["properties"].pop(prop_key, None)
        base_desc = tool["description"].split(":", 1)[0]
        badge = " [READ-ONLY]" if read_only else ""
        tool["description"] = f"{base_desc}{badge}: povolené akce {', '.join(valid_enum)}."
    return tool


def build_tools_for_agent(
    all_mode: bool,
    single_app: str | None,
    aid: str | None,
    brana_caller=None,
) -> list[dict]:
    """Podmíněná registrace MCP nástrojů podle živého RBAC z `polarita-agent-brana` (FAIL_CLOSED)."""
    caller = brana_caller or call_brana
    if not aid:
        return []
    try:
        meta = caller({"app": "_meta", "action": "allowed_tools", "args": {}, "agent_id": aid})
    except Exception:
        return []
    if not meta.get("ok") or not isinstance(meta.get("apps"), dict):
        return []
    apps_map: dict[str, list[str]] = meta["apps"]
    read_only = bool(meta.get("read_only", False))
    tools: list[dict] = []
    if all_mode:
        for app in sorted(apps_map.keys()):
            t = filter_tool_schema(app, apps_map[app], tool_name=app, read_only=read_only)
            if t is not None:
                tools.append(t)
    elif single_app and single_app in apps_map:
        t = filter_tool_schema(single_app, apps_map[single_app], tool_name="call", read_only=read_only)
        if t is not None:
            tools.append(t)
    return tools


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
                    "serverInfo": {"name": server_name, "version": "1.2.0"},
                },
            )
        elif method == "notifications/initialized":
            continue
        elif method == "tools/list":
            aid = detect_agent_id(args.agent_id)
            tools = build_tools_for_agent(args.all, args.app, aid)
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
