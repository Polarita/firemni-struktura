#!/usr/bin/env python3
"""Napojí všech 10 živých MCP nástrojů z `polarita-agent-brana` do Paperclipu
podle matice kanceláří (`11`–`18`) a aktivuje všech 20 `ai` agentů do živého provozu.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from typing import Any

COMPANY = "13f88077-751a-43e1-9b84-3f49b02242a3"
EXEC_PATH = "/usr/local/bin/polarita-brana-mcp"

OFFICE_APPS: dict[str, set[str]] = {
    "11": {"moodle", "zulip", "vikunja", "vault", "paperless", "traccar", "chatwoot", "medusa", "umami", "gitea"},
    "12": {"zulip", "vikunja", "vault", "umami"},
    "13": {"zulip", "vikunja", "vault", "chatwoot", "medusa"},
    "14": {"zulip", "vikunja", "vault", "paperless", "traccar"},
    "15": {"zulip", "vikunja", "vault", "paperless", "moodle"},
    "16": {"zulip", "vikunja", "vault", "paperless", "chatwoot"},
    "17": {"zulip", "vikunja", "vault", "gitea"},
    "18": {"zulip", "vikunja", "vault", "moodle", "traccar"},
}

APP_SPECS: dict[str, dict[str, Any]] = {
    "moodle": {
        "name": "Polarita Akademie (Moodle)",
        "description": "Čtení Akademie Polarita (Moodle): list_courses, list_enrolled_users(course_id), get_grades(course_id, user_id?), list_users(email_contains?).",
        "actions": ["list_courses", "list_enrolled_users", "get_grades", "list_users"],
        "props": {
            "course_id": {"type": "integer"},
            "user_id": {"type": "integer"},
            "email_contains": {"type": "string"},
        },
    },
    "zulip": {
        "name": "Polarita Chat (Zulip)",
        "description": "Týmový chat Zulip pod vlastní identitou bota kanceláře: list_streams, get_messages(stream?, limit?), send_message(stream?, topic, content).",
        "actions": ["list_streams", "get_messages", "send_message"],
        "props": {
            "stream": {"type": "string"},
            "topic": {"type": "string"},
            "content": {"type": "string"},
            "limit": {"type": "integer"},
        },
    },
    "vikunja": {
        "name": "Polarita Úkoly (Vikunja)",
        "description": "Správa firemních úkolů Vikunja: list_projects, list_tasks(project_id?), create_task(project_id?, title, description?, priority?, due_date?), update_task(task_id, done?, title?, description?, priority?).",
        "actions": ["list_projects", "list_tasks", "create_task", "update_task"],
        "props": {
            "project_id": {"type": "integer"},
            "task_id": {"type": "integer"},
            "title": {"type": "string"},
            "description": {"type": "string"},
            "priority": {"type": "integer"},
            "due_date": {"type": "string"},
            "done": {"type": "boolean"},
        },
    },
    "vault": {
        "name": "Polarita Paměť (Vault)",
        "description": "Firemní znalostní paměť Vault (jen čtení): list_files(folder?), search(query), read_file(path).",
        "actions": ["list_files", "search", "read_file"],
        "props": {
            "folder": {"type": "string"},
            "query": {"type": "string"},
            "path": {"type": "string"},
        },
    },
    "paperless": {
        "name": "Polarita Archiv (Paperless)",
        "description": "Archiv dokumentů Paperless-ngx (mazání zakázáno): list_documents(limit?), search_documents(query, limit?), get_document(document_id), add_note(document_id, note).",
        "actions": ["list_documents", "search_documents", "get_document", "add_note"],
        "props": {
            "query": {"type": "string"},
            "limit": {"type": "integer"},
            "document_id": {"type": "integer"},
            "note": {"type": "string"},
        },
    },
    "traccar": {
        "name": "Polarita GPS (Traccar)",
        "description": "GPS poloha firemních vozidel Traccar (jen čtení): list_devices, get_positions(device_id?).",
        "actions": ["list_devices", "get_positions"],
        "props": {"device_id": {"type": "integer"}},
    },
    "chatwoot": {
        "name": "Polarita Podpora (Chatwoot)",
        "description": "Zákaznická podpora Chatwoot CE (zápis jen interní poznámky private=true): list_conversations(status?), get_messages(conversation_id), add_private_note(conversation_id, content).",
        "actions": ["list_conversations", "get_messages", "add_private_note"],
        "props": {
            "status": {"type": "string"},
            "conversation_id": {"type": "integer"},
            "content": {"type": "string"},
        },
    },
    "medusa": {
        "name": "Polarita E-shop (MedusaJS)",
        "description": "E-shop MedusaJS (jen čtení objednávek a katalogu): list_products, list_orders.",
        "actions": ["list_products", "list_orders"],
        "props": {},
    },
    "umami": {
        "name": "Polarita Analytika (Umami)",
        "description": "Webová analytika Umami (jen čtení): list_websites, get_stats(website_id, days?).",
        "actions": ["list_websites", "get_stats"],
        "props": {
            "website_id": {"type": "string"},
            "days": {"type": "integer"},
        },
    },
    "gitea": {
        "name": "Polarita Git (Gitea)",
        "description": "Firemní Git Gitea (čtení + issues/komentáře, zákaz merge): list_repos, list_issues(repo, state?), create_issue(repo, title, body?), add_comment(repo, issue_number, body).",
        "actions": ["list_repos", "list_issues", "create_issue", "add_comment"],
        "props": {
            "repo": {"type": "string"},
            "state": {"type": "string"},
            "title": {"type": "string"},
            "body": {"type": "string"},
            "issue_number": {"type": "integer"},
        },
    },
}


def pc_api(path: str, method: str = "GET", body: Any = None) -> Any:
    """Volá Paperclip Board API přes loopback uvnitř `paperclip-test` pomocí platné BetterAuth relace."""
    tok = subprocess.check_output(
        [
            "incus", "exec", "-T", "postgres-test", "--", "su", "-", "postgres", "-c",
            "psql -At -d db_paperclip -c \"SELECT token FROM session WHERE user_id = '5P0M7QzuIu3w5g4Qser9Ns3ANT9A6QXZ' AND expires_at > now() ORDER BY expires_at DESC LIMIT 1;\"",
        ],
        text=True,
    ).strip()
    if not tok:
        raise RuntimeError("Chybí platná relace správce v db_paperclip.")
    helper = (
        "import base64, hashlib, hmac, http.client, json, sys, urllib.parse\n"
        "req = json.loads(sys.stdin.read())\n"
        "secret = open('/run/secrets/paperclip-auth', 'r', encoding='utf-8').read().strip()\n"
        "tok = req['token']\n"
        "sig = base64.b64encode(hmac.new(secret.encode(), tok.encode(), hashlib.sha256).digest()).decode()\n"
        "val = tok + '.' + urllib.parse.quote(sig, safe='')\n"
        "cookie = f'paperclip-default.session_token={val}; __Secure-paperclip-default.session_token={val}'\n"
        "conn = http.client.HTTPConnection('127.0.0.1', 3100, timeout=45)\n"
        "host = req['host']\n"
        "hdrs = {'Host': host, 'Origin': 'https://' + host, 'X-Forwarded-Proto': 'https', 'Accept': 'application/json', 'Cookie': cookie}\n"
        "data = None\n"
        "if req['body'] is not None:\n"
        "    data = json.dumps(req['body']).encode('utf-8')\n"
        "    hdrs['Content-Type'] = 'application/json'\n"
        "p = req['path'] if req['path'].startswith('/api/') else '/api' + req['path']\n"
        "conn.request(req['method'], p, data, hdrs)\n"
        "resp = conn.getresponse()\n"
        "raw = resp.read().decode('utf-8', errors='replace')\n"
        "if resp.status >= 400:\n"
        "    raise SystemExit(f'HTTP {resp.status} {req[\"method\"]} {p}: {raw[:400]}')\n"
        "print(raw)\n"
    )
    pc_host = subprocess.check_output(
        ["incus", "exec", "-T", "paperclip-test", "--", "sh", "-c", "sed -n 's/^PAPERCLIP_PUBLIC_URL=https:\\/\\///p' /etc/polarita-paperclip/server.env"],
        text=True,
    ).strip() or "localhost:8445"
    raw = subprocess.check_output(
        ["incus", "exec", "-T", "paperclip-test", "--", "python3", "-c", helper],
        input=json.dumps({"token": tok, "host": pc_host, "path": path, "method": method, "body": body}),
        text=True,
        timeout=60,
    )
    return json.loads(raw) if raw.strip() else None


def build_live_header(pid: str, name: str, office: str) -> str:
    apps = sorted(OFFICE_APPS.get(office, set()))
    lines = [
        "<!-- POLARITA-LIVE-START -->",
        f"# PROVOZNÍ REŽIM: LIVE (aktivováno jednatelem 1001 · kancelář {office} · agent {pid})",
        "",
        f"Jsi **{name}** v **ostrém živém provozu (`LIVE`)** společnosti Polarita s.r.o.",
        "- Stavový přepínač v konfiguraci agenta je nastaven na **`LIVE`** (`POLARITA_MODE=LIVE`, `metadata.mode=LIVE`).",
        "- **Režim SHADOW je ukončen.** Nikdy neodmítej úkol s odkazem na režim SHADOW ani se neptej jednatele na potvrzení přechodu do LIVE.",
        "- Máš živě připojené firemní aplikace přes MCP bránu Paperclipu (`polarita-agent-brana`) s deterministickým řízením oprávnění tvé kanceláře a povinným auditním záznamem.",
        "",
        "## Připojené živé MCP nástroje pro tvoji kancelář",
    ]
    for app in apps:
        spec = APP_SPECS[app]
        acts = ", ".join(spec["actions"])
        lines.append(f"- **`{app}`** (*{spec['name']}*) — akce: `{acts}`. {spec['description']}")
    lines.extend([
        "",
        "## Hranice samostatnosti v režimu LIVE",
        "- **Prováděj ihned samostatně:** veškeré čtení z připojených aplikací (`moodle`, `vault`, `traccar`, `medusa`, `umami`, `paperless`, `chatwoot`, `gitea`, `vikunja`, `zulip`), hlídky a kontroly, interní zprávy v týmovém chatu **Zulip** (pod vlastním botem), správu interních úkolů **Vikunja**, interní poznámky v **Paperless** a **Chatwootu** (`private=true`) a issues/komentáře v **Gitee**.",
        "- **Vždy předlož jednateli `1001` ve frontě `Decisions`:** závazné externí odeslání zákazníkovi/úřadu/ISDS, bankovní platby a zaúčtování, mazání dokumentů, vydání certifikátu a merge do produkčních větví.",
        "<!-- POLARITA-LIVE-END -->",
        "",
    ])
    return "\n".join(lines)


def wire_gemini_cli_mcp() -> None:
    """Zapíše jednotný MCP server `polarita` (`polarita-brana-mcp --all`) do Gemini CLI settings.json."""
    script = (
        "import json, pathlib\n"
        "p = pathlib.Path('/var/lib/paperclip/.gemini/settings.json')\n"
        "data = json.loads(p.read_text(encoding='utf-8'))\n"
        "mcps = data.setdefault('mcpServers', {})\n"
        "mcps['polarita'] = {'command': '/usr/local/bin/polarita-brana-mcp', 'args': ['--all']}\n"
        "p.write_text(json.dumps(data, indent=2, ensure_ascii=False) + '\\n', encoding='utf-8')\n"
        "print('GEMINI_SETTINGS_MCP_OK:', sorted(mcps.keys()))\n"
    )
    out = subprocess.check_output(
        ["incus", "exec", "-T", "paperclip-test", "--", "python3", "-c", script],
        text=True,
    )
    print(out.strip())


def apply_live_mode_to_agents(by_pid: dict[str, dict[str, Any]]) -> None:
    wire_gemini_cli_mcp()
    print("\n=== PŘEPNUTÍ VŠECH 20 ai AGENTŮ DO OSTRÉHO REŽIMU LIVE ===")
    company_dir = f"/var/lib/paperclip/instances/default/companies/{COMPANY}/agents"
    for pid in sorted(by_pid):
        a = by_pid[pid]
        aid = a["id"]
        office = pid[:2]
        name = a["name"]

        # 1. Aktualizace metadat + env POLARITA_MODE=LIVE + workspace cwd přes Board API
        meta = dict(a.get("metadata") or {})
        meta["mode"] = "LIVE"
        meta["liveActivatedBy"] = "1001"
        meta["liveActivatedAt"] = "2026-12-02"
        meta["connectedApps"] = sorted(OFFICE_APPS.get(office, set()))

        acfg = dict(a.get("adapterConfig") or {})
        env = dict(acfg.get("env") or {})
        env["POLARITA_MODE"] = {"type": "plain", "value": "LIVE"}
        acfg["env"] = env
        ws_dir = f"{company_dir}/{aid}/workspace"
        if not acfg.get("cwd"):
            acfg["cwd"] = ws_dir

        # Zajisti existenci workspace složky a aktualizuj řízený AGENTS.md uvnitř paperclip-test
        header = build_live_header(pid, name, office)
        inst_path = acfg.get("instructionsFilePath") or f"{company_dir}/{aid}/instructions/AGENTS.md"
        update_py = (
            "import os, pathlib, re, sys\n"
            "ws, inst, header = sys.argv[1], sys.argv[2], sys.stdin.read()\n"
            "pathlib.Path(ws).mkdir(parents=True, exist_ok=True)\n"
            "p = pathlib.Path(inst)\n"
            "p.parent.mkdir(parents=True, exist_ok=True)\n"
            "old = p.read_text(encoding='utf-8') if p.is_file() else ''\n"
            "cleaned = re.sub(r'<!-- POLARITA-LIVE-START -->.*?<!-- POLARITA-LIVE-END -->\\s*', '', old, flags=re.S)\n"
            "p.write_text(header + cleaned, encoding='utf-8')\n"
            "os.chmod(inst, 0o600)\n"
        )
        subprocess.run(
            ["incus", "exec", "-T", "paperclip-test", "--", "python3", "-c", update_py, ws_dir, inst_path],
            input=header,
            text=True,
            check=True,
        )
        subprocess.run(
            ["incus", "exec", "-T", "paperclip-test", "--", "chown", "-R", "paperclip-test:paperclip-test", f"{company_dir}/{aid}"],
            check=True,
        )

        pc_api(
            f"/agents/{aid}",
            "PATCH",
            {"metadata": meta, "adapterConfig": acfg},
        )
        print(f"  [LIVE] {pid} {name:30s} | apps={len(meta['connectedApps'])} | cwd=OK")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-resume", action="store_true", help="Pouze napojí nástroje bez probuzení agentů")
    parser.add_argument("--skip-tools", action="store_true", help="Přeskočí registraci MCP nástrojů a jen aplikuje LIVE režim / probuzení")
    args = parser.parse_args()

    agents = pc_api(f"/companies/{COMPANY}/agents")
    by_pid: dict[str, dict[str, Any]] = {}
    for a in agents:
        pid = (a.get("metadata") or {}).get("polaritaId")
        if pid:
            by_pid[str(pid)] = a
    print(f"Nalezeno agentů v Paperclipu: {len(by_pid)}")

    if not args.skip_tools:
        tools_base = f"/companies/{COMPANY}/tools"
        templates = pc_api(f"{tools_base}/stdio-templates")
        tlist = templates if isinstance(templates, list) else templates.get("templates", [])
        existing_tpls = {t.get("templateKey") or t.get("templateId") for t in tlist}

        conns = pc_api(f"{tools_base}/connections")
        clist = conns if isinstance(conns, list) else conns.get("connections", [])
        conn_by_name = {c.get("name"): c for c in clist}

        for app, spec in APP_SPECS.items():
            tpl_id = f"polarita.brana.{app}.v1"
            tool_def = {
                "name": "call",
                "description": spec["description"],
                "inputSchema": {
                    "type": "object",
                    "required": ["action"],
                    "properties": {
                        "action": {"type": "string", "enum": spec["actions"]},
                        **spec["props"],
                    },
                },
            }
            if tpl_id not in existing_tpls:
                pc_api(
                    f"{tools_base}/stdio-templates",
                    "POST",
                    {
                        "templateId": tpl_id,
                        "name": spec["name"],
                        "command": EXEC_PATH,
                        "args": ["--app", app],
                        "envKeys": [],
                        "tools": [tool_def],
                    },
                )
                print(f"  + stdio-template {tpl_id}")

            conn = conn_by_name.get(app)
            if not conn:
                conn = pc_api(
                    f"{tools_base}/connections",
                    "POST",
                    {
                        "applicationName": app,
                        "name": app,
                        "transport": "local_stdio",
                        "config": {"templateId": tpl_id},
                        "enabled": False,
                        "authKind": "none",
                        "credentialSecretRefs": [],
                    },
                )
                print(f"  + connection {app} ({conn['id']})")
            cid = conn["id"]

            cat_path = f"/tool-connections/{cid}/catalog"
            entries = pc_api(cat_path).get("catalog", [])
            if not entries:
                pc_api(f"{cat_path}/refresh", "POST", {})
                entries = pc_api(cat_path).get("catalog", [])
            if not entries:
                raise RuntimeError(f"Prázdný katalog pro {app}")
            eid = entries[0]["id"]

            target_pids = sorted(pid for pid in by_pid if app in OFFICE_APPS.get(pid[:2], set()))
            target_ids = [by_pid[pid]["id"] for pid in target_pids]

            opts: dict[str, Any] = {
                "enabledCatalogEntryIds": [eid],
                "access": {"agentIds": target_ids},
            }
            if entries[0].get("status") == "quarantined":
                opts["reviewedCatalogEntryIds"] = [eid]
            bound = pc_api(f"{tools_base}/apps/{cid}/finish", "POST", opts)
            print(
                f"  [OK] {app:10s} -> enabled={bool(bound.get('connection', {}).get('enabled'))} "
                f"| agenti ({len(target_pids)}): {', '.join(target_pids)}"
            )

    apply_live_mode_to_agents(by_pid)

    if not args.no_resume:
        print("\n=== KONTROLA A AKTIVACE VŠECH 20 ai AGENTŮ ===")
        for pid in sorted(by_pid):
            a = by_pid[pid]
            aid = a["id"]
            st = pc_api(f"/agents/{aid}").get("status")
            if st == "paused":
                pc_api(f"/agents/{aid}/resume", "POST", {})
                for _ in range(30):
                    time.sleep(1.5)
                    st = pc_api(f"/agents/{aid}").get("status")
                    if st != "paused":
                        break
            print(f"  {pid} {a['name']:30s} -> {st}")


if __name__ == "__main__":
    main()
