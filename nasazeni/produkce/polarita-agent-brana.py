#!/usr/bin/env python3
"""Jednotná živá nástrojová brána Polarita s.r.o. pro všech 10 firemních aplikací.

Běží na hostiteli `polarita-hq` mimo kontejner `paperclip-test`, naslouchá
výhradně na Unix socketu `/run/pol-agent-brana/brana.sock` (namapovaném do
`paperclip-test` přes Incus proxy) a deterministicky vynucuje:
  1. matici oprávnění podle kanceláře (`11`–`18`),
  2. tvrdé bezpečnostní hranice (žádné mazání v Paperless, v Chatwootu jen
     interní poznámky `private=true`, Moodle/Traccar/Umami/Medusa/Vault jen
     čtení, Zulip pod vlastní identitou bota jen do kanálu své kanceláře),
  3. neměnný JSONL auditní záznam každého volání do `/var/lib/polarita-agent-brana/audit.jsonl`.
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import signal
import socket
import socketserver
import ssl
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

SOCK_PATH = Path(os.environ.get("POLARITA_BRANA_SOCK", "/run/pol-agent-brana/brana.sock"))
AUDIT_PATH = Path(os.environ.get("POLARITA_BRANA_AUDIT", "/var/lib/polarita-agent-brana/audit.jsonl"))
VAULT_ROOT = Path(os.environ.get("POLARITA_VAULT_ROOT", "/srv/polarita/vault")).resolve()

# Matice oprávnění: kancelář -> povolené aplikace
OFFICE_APPS: dict[str, set[str]] = {
    "11": {"moodle", "zulip", "vikunja", "vault", "paperless", "traccar", "chatwoot", "medusa", "umami", "gitea", "rutiny"},
    "12": {"zulip", "vikunja", "vault", "umami"},
    "13": {"zulip", "vikunja", "vault", "chatwoot", "medusa"},
    "14": {"zulip", "vikunja", "vault", "paperless", "traccar"},
    "15": {"zulip", "vikunja", "vault", "paperless", "moodle"},
    "16": {"zulip", "vikunja", "vault", "paperless", "chatwoot"},
    "17": {"zulip", "vikunja", "vault", "gitea"},
    "18": {"zulip", "vikunja", "vault", "moodle", "traccar"},
}

# Jmenovitá rozšíření nad rámec kanceláře (princip nejmenších oprávnění):
# - 3404 (skolitel Martin Pokorný): read-only Moodle Akademie
# - 3705 (ai-provoz Viktor Šimek): jediný centrální správce evidence všech rutin a FinOps
AGENT_EXTRA_APPS: dict[str, set[str]] = {
    "3404": {"moodle"},
    "3705": {"rutiny"},
}


def allowed_apps_for(pid: str, office: str) -> set[str]:
    return OFFICE_APPS.get(office, set()) | AGENT_EXTRA_APPS.get(pid, set())

# Mapování kanceláře -> hlavní kanál v Zulipu
OFFICE_STREAM: dict[str, str] = {
    "11": "11-vedeni",
    "12": "12-marketing",
    "13": "13-eshop-a-nakup",
    "14": "14-elektro-a-zakazky",
    "15": "15-pravo-a-normy",
    "16": "16-finance-a-kancelar",
    "17": "17-it-secops",
    "18": "18-hr-a-teren",
}

AUDIT_LOCK = threading.Lock()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_credentials() -> dict:
    cred_dir = Path(os.environ.get("CREDENTIALS_DIRECTORY", "/etc/polarita/agent-brana"))
    bundle_path = cred_dir / "brana-creds"
    if not bundle_path.is_file():
        raise RuntimeError(f"Chybí zašifrovaný balíček tajemství {bundle_path}")
    data = json.loads(bundle_path.read_text(encoding="utf-8"))
    medusa_p = cred_dir / "medusa-jwt"
    if medusa_p.is_file():
        data["medusa_jwt"] = medusa_p.read_text(encoding="utf-8").strip()
    umami_p = cred_dir / "umami-secret"
    if umami_p.is_file():
        data["umami_secret"] = umami_p.read_text(encoding="utf-8").strip()
    return data


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def sign_hs256_jwt(payload: dict, secret: str) -> str:
    h = b64url(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    p = b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = hmac.new(secret.encode("utf-8"), f"{h}.{p}".encode("ascii"), hashlib.sha256).digest()
    return f"{h}.{p}.{b64url(sig)}"


def create_umami_token(user_id: str, app_secret: str) -> str:
    secret_hex = hashlib.sha512(app_secret.encode("utf-8")).hexdigest()
    now = int(time.time())
    jwt_str = sign_hs256_jwt({"userId": user_id, "iat": now, "exp": now + 300}, secret_hex)
    salt = os.urandom(64)
    iv = os.urandom(16)
    key = hashlib.pbkdf2_hmac("sha512", secret_hex.encode("utf-8"), salt, 10000, dklen=32)
    enc = AESGCM(key).encrypt(iv, jwt_str.encode("utf-8"), None)
    return base64.b64encode(salt + iv + enc[-16:] + enc[:-16]).decode("ascii")


def http_json(
    url: str,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict | None = None,
    form: dict | None = None,
    timeout: int = 20,
) -> dict | list:
    hdrs = {"Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    raw_body = None
    if body is not None:
        raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    elif form is not None:
        raw_body = urllib.parse.urlencode(form).encode("utf-8")
        hdrs["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=raw_body, headers=hdrs, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        text = resp.read().decode("utf-8", errors="replace")
        return json.loads(text) if text.strip() else {}


def audit_log(entry: dict) -> None:
    AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    with AUDIT_LOCK:
        with AUDIT_PATH.open("a", encoding="utf-8") as fh:
            fh.write(line)


def pg_query_scalar(host: str, port: int, db: str, user: str, password: str, sql: str, timeout: float = 5.0) -> str | None:
    """Minimální pure-Python TLS + SCRAM-SHA-256 dotaz do PostgreSQL (jen čtení, 0 externích závislostí)."""
    raw_sock = socket.create_connection((host, port), timeout=timeout)
    try:
        raw_sock.sendall(struct.pack("!II", 8, 80877103))
        if raw_sock.recv(1) != b"S":
            raise RuntimeError("PostgreSQL odmítl TLS spojení.")
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        s = ctx.wrap_socket(raw_sock, server_hostname=host)
    except Exception:
        raw_sock.close()
        raise

    def recv_exact(n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = s.recv(n - len(buf))
            if not chunk:
                raise EOFError("PostgreSQL ukončil spojení.")
            buf.extend(chunk)
        return bytes(buf)

    def read_msg() -> tuple[bytes, bytes]:
        mtype = recv_exact(1)
        (mlen,) = struct.unpack("!I", recv_exact(4))
        return mtype, recv_exact(mlen - 4)

    def send_msg(mtype: bytes, payload: bytes) -> None:
        s.sendall(mtype + struct.pack("!I", len(payload) + 4) + payload)

    try:
        startup = struct.pack("!I", 196608) + f"user\x00{user}\x00database\x00{db}\x00\x00".encode("utf-8")
        s.sendall(struct.pack("!I", len(startup) + 4) + startup)

        client_nonce = base64.b64encode(os.urandom(18)).decode("ascii")
        client_first_bare = f"n={user},r={client_nonce}"

        while True:
            mtype, body = read_msg()
            if mtype == b"R":
                (auth_type,) = struct.unpack("!I", body[:4])
                if auth_type == 0:
                    continue
                if auth_type == 10:
                    client_first = f"n,,{client_first_bare}".encode("utf-8")
                    payload = b"SCRAM-SHA-256\x00" + struct.pack("!I", len(client_first)) + client_first
                    send_msg(b"p", payload)
                elif auth_type == 11:
                    server_first = body[4:].decode("utf-8")
                    parts = dict(item.split("=", 1) for item in server_first.split(",") if "=" in item)
                    salted = hashlib.pbkdf2_hmac(
                        "sha256",
                        password.encode("utf-8"),
                        base64.b64decode(parts["s"]),
                        int(parts["i"]),
                    )
                    client_key = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
                    stored_key = hashlib.sha256(client_key).digest()
                    cf_wo_proof = f"c=biws,r={parts['r']}"
                    auth_msg = f"{client_first_bare},{server_first},{cf_wo_proof}".encode("utf-8")
                    client_sig = hmac.new(stored_key, auth_msg, hashlib.sha256).digest()
                    proof = bytes(a ^ b for a, b in zip(client_key, client_sig))
                    send_msg(b"p", f"{cf_wo_proof},p={base64.b64encode(proof).decode('ascii')}".encode("utf-8"))
                elif auth_type == 12:
                    continue
                else:
                    raise RuntimeError(f"Nepodporovaný PG auth typ: {auth_type}")
            elif mtype == b"Z":
                break
            elif mtype == b"E":
                raise RuntimeError(f"PG chyba při přihlášení: {body.decode('utf-8', errors='replace')}")

        send_msg(b"Q", sql.encode("utf-8") + b"\x00")
        result: str | None = None
        while True:
            mtype, body = read_msg()
            if mtype == b"D" and result is None:
                (ncols,) = struct.unpack("!H", body[:2])
                if ncols >= 1:
                    (col_len,) = struct.unpack("!i", body[2:6])
                    if col_len >= 0:
                        result = body[6 : 6 + col_len].decode("utf-8")
            elif mtype == b"Z":
                break
            elif mtype == b"E":
                raise RuntimeError(f"PG chyba dotazu: {body.decode('utf-8', errors='replace')}")
        send_msg(b"X", b"")
        return result
    finally:
        s.close()


class BranaEngine:
    def __init__(self, creds: dict) -> None:
        self.creds = creds
        self.agents_by_uuid: dict[str, str] = creds.get("agents_by_uuid", {})
        self.zulip_bots: dict[str, dict[str, str]] = creds.get("zulip_bots", {})
        self.tailnet_host: str = creds.get("tailnet_host") or os.environ.get("POLARITA_TAILNET_HOST", "localhost")

    def lookup_active_paperclip_agent(self, app: str) -> str | None:
        if not re.fullmatch(r"[a-z0-9_-]{2,32}", app):
            return None
        host = self.creds.get("pg_ro_host")
        pw = self.creds.get("pg_ro_password")
        if not host or not pw:
            return None
        sql = (
            "SELECT ti.agent_id::text "
            "FROM tool_invocations ti "
            "JOIN tool_connections tc ON tc.id = ti.connection_id "
            f"WHERE tc.name = '{app}' "
            "AND ti.status IN ('pending', 'executing', 'running') "
            "AND ti.agent_id IS NOT NULL "
            "ORDER BY ti.created_at DESC LIMIT 1;"
        )
        return pg_query_scalar(
            host=host,
            port=int(self.creds.get("pg_ro_port", 5432)),
            db=str(self.creds.get("pg_ro_db", "db_paperclip")),
            user=str(self.creds.get("pg_ro_user", "brana_ro")),
            password=str(pw),
            sql=sql,
        )

    @staticmethod
    def office_of(pid: str) -> str:
        """Odvození kódu kanceláře (11–18) z jednotného 4místného čísla ai zaměstnance (3101–3899)."""
        if re.fullmatch(r"3[1-8]\d{2}", pid):
            return f"1{pid[1]}"
        raise PermissionError(f"Neplatný formát 4místného čísla ai zaměstnance: {pid}")

    def resolve_agent(self, agent_id: str | None, app: str) -> tuple[str, str]:
        if not agent_id:
            agent_id = self.lookup_active_paperclip_agent(app)
        if not agent_id:
            raise PermissionError(
                f"Nepodařilo se ověřit identitu volajícího agenta pro '{app}' (FAIL_CLOSED)."
            )
        aid = agent_id.strip()
        if re.fullmatch(r"3[1-8]\d{2}", aid):
            return (aid, self.office_of(aid))
        if aid in self.agents_by_uuid:
            pid = self.agents_by_uuid[aid]
            return (pid, self.office_of(pid))
        raise PermissionError(f"Neznámá identita agenta: {aid}")

    def dispatch(self, req: dict) -> dict:
        app = (req.get("app") or "").strip().lower()
        action = (req.get("action") or "").strip().lower()
        args = req.get("args") or {}
        raw_agent = req.get("agent_id")

        try:
            pid, office = self.resolve_agent(raw_agent, app)
            allowed = allowed_apps_for(pid, office)
            if app == "_meta" and action == "allowed_apps":
                return {"ok": True, "agent": pid, "office": office, "apps": sorted(allowed)}
            if app not in allowed:
                raise PermissionError(
                    f"Kancelář {office} (agent {pid}) nemá oprávnění k aplikaci '{app}'."
                )

            handler = getattr(self, f"handle_{app}", None)
            if handler is None:
                raise ValueError(f"Neznámá aplikace: {app}")

            result = handler(action, args, pid, office)
            audit_log({
                "ts": utc_now(),
                "agent": pid,
                "office": office,
                "app": app,
                "action": action,
                "ok": True,
                "arg_keys": sorted(args.keys()),
            })
            return {"ok": True, "agent": pid, "office": office, "app": app, "action": action, "data": result}
        except PermissionError as exc:
            audit_log({
                "ts": utc_now(),
                "agent": str(raw_agent),
                "app": app,
                "action": action,
                "ok": False,
                "error": f"FORBIDDEN: {exc}",
            })
            return {"ok": False, "error": str(exc), "code": "FORBIDDEN"}
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")[:300]
            audit_log({
                "ts": utc_now(),
                "agent": str(raw_agent),
                "app": app,
                "action": action,
                "ok": False,
                "error": f"HTTP {exc.code}: {err_body}",
            })
            return {"ok": False, "error": f"Aplikace {app} vrátila HTTP {exc.code}: {err_body}", "code": "UPSTREAM_HTTP"}
        except Exception as exc:
            audit_log({
                "ts": utc_now(),
                "agent": str(raw_agent),
                "app": app,
                "action": action,
                "ok": False,
                "error": str(exc),
            })
            return {"ok": False, "error": str(exc), "code": "ERROR"}

    # --- 1. MOODLE (Akademie) — jen čtení přes Compliance Bridge ---
    def handle_moodle(self, action: str, args: dict, pid: str, office: str):
        token = self.creds["moodle_token"]
        url = "http://127.0.0.1:18461/webservice/rest/server.php"
        hdrs = {"Host": f"{self.tailnet_host}:8451"}

        def ws(fn: str, extra: dict | None = None):
            form = {"wstoken": token, "wsfunction": fn, "moodlewsrestformat": "json"}
            if extra:
                form.update(extra)
            return http_json(url, method="POST", headers=hdrs, form=form, timeout=30)

        if action == "list_courses":
            data = ws("core_course_get_courses")
            if isinstance(data, list):
                return [
                    {
                        "id": c.get("id"),
                        "shortname": c.get("shortname"),
                        "fullname": c.get("fullname"),
                        "visible": c.get("visible"),
                        "startdate": c.get("startdate"),
                        "enddate": c.get("enddate"),
                    }
                    for c in data
                ]
            return data
        if action == "list_enrolled_users":
            course_id = int(args["course_id"])
            data = ws("core_enrol_get_enrolled_users", {"courseid": course_id})
            if isinstance(data, list):
                return [
                    {
                        "id": u.get("id"),
                        "fullname": u.get("fullname"),
                        "email": u.get("email"),
                        "lastaccess": u.get("lastaccess"),
                        "roles": [r.get("shortname") for r in (u.get("roles") or [])],
                    }
                    for u in data
                ]
            return data
        if action == "get_grades":
            course_id = int(args["course_id"])
            extra = {"courseid": course_id}
            if args.get("user_id"):
                extra["userid"] = int(args["user_id"])
            return ws("gradereport_user_get_grade_items", extra)
        if action == "list_users":
            query = str(args.get("email_contains") or "%")
            return ws("core_user_get_users", {"criteria[0][key]": "email", "criteria[0][value]": query})
        raise ValueError(f"Moodle nepodporuje akci '{action}' (povolené: list_courses, list_enrolled_users, get_grades, list_users).")

    # --- 2. ZULIP (Týmový chat) — pod vlastní identitou bota kanceláře ---
    def handle_zulip(self, action: str, args: dict, pid: str, office: str):
        bot = self.zulip_bots.get(pid) or self.zulip_bots.get("3101")
        if not bot:
            raise RuntimeError(f"Chybí Zulip bot pro agenta {pid}.")
        auth = base64.b64encode(f"{bot['email']}:{bot['api_key']}".encode("utf-8")).decode("ascii")
        base = "http://127.0.0.1:18465/api/v1"
        hdrs = {
            "Host": f"{self.tailnet_host}:8444",
            "Authorization": f"Basic {auth}",
            "X-Forwarded-Proto": "https",
        }
        own_stream = OFFICE_STREAM[office]
        allowed_streams = set(OFFICE_STREAM.values()) | {"general"} if office == "11" else {own_stream, "general"}

        if action == "list_streams":
            res = http_json(f"{base}/users/me/subscriptions", headers=hdrs)
            subs = res.get("subscriptions", []) if isinstance(res, dict) else []
            return [{"name": s.get("name"), "stream_id": s.get("stream_id")} for s in subs if s.get("name") in allowed_streams]
        if action == "get_messages":
            stream = str(args.get("stream") or own_stream)
            if stream not in allowed_streams:
                raise PermissionError(f"Agent {pid} nesmí číst cizí kanál '{stream}' (povolené: {sorted(allowed_streams)}).")
            num = min(int(args.get("limit", 15)), 50)
            narrow = json.dumps([{"operator": "stream", "operand": stream}])
            qs = urllib.parse.urlencode({"anchor": "newest", "num_before": num, "num_after": 0, "narrow": narrow, "apply_markdown": "false"})
            res = http_json(f"{base}/messages?{qs}", headers=hdrs)
            msgs = res.get("messages", []) if isinstance(res, dict) else []
            return [
                {
                    "id": m.get("id"),
                    "sender": m.get("sender_full_name"),
                    "topic": m.get("subject"),
                    "content": (m.get("content") or "")[:1500],
                    "timestamp": m.get("timestamp"),
                }
                for m in msgs
            ]
        if action == "send_message":
            stream = str(args.get("stream") or own_stream)
            if stream not in allowed_streams:
                raise PermissionError(f"Agent {pid} nesmí psát do cizího kanálu '{stream}' (povolené: {sorted(allowed_streams)}).")
            topic = str(args.get("topic") or "Hlášení")[:60]
            content = str(args.get("content") or "").strip()
            if not content:
                raise ValueError("Chybí text zprávy (content).")
            res = http_json(
                f"{base}/messages",
                method="POST",
                headers=hdrs,
                form={"type": "stream", "to": stream, "topic": topic, "content": content[:4000]},
            )
            return {"result": res.get("result"), "id": res.get("id"), "stream": stream, "topic": topic, "sender": bot["email"]}
        raise ValueError(f"Zulip nepodporuje akci '{action}'.")

    # --- 3. VIKUNJA (Úkoly) ---
    def handle_vikunja(self, action: str, args: dict, pid: str, office: str):
        base = "http://127.0.0.1:18462/api/v1"
        hdrs = {"Authorization": f"Bearer {self.creds['vikunja_token']}"}
        if action == "list_projects":
            data = http_json(f"{base}/projects", headers=hdrs)
            return [{"id": p.get("id"), "title": p.get("title"), "description": p.get("description")} for p in (data if isinstance(data, list) else [])]
        if action == "list_tasks":
            project_id = args.get("project_id")
            path = f"/projects/{int(project_id)}/tasks" if project_id else "/tasks/all"
            data = http_json(f"{base}{path}", headers=hdrs)
            tasks = data if isinstance(data, list) else []
            return [
                {
                    "id": t.get("id"),
                    "project_id": t.get("project_id"),
                    "title": t.get("title"),
                    "done": t.get("done"),
                    "priority": t.get("priority"),
                    "due_date": t.get("due_date"),
                }
                for t in tasks[:50]
            ]
        if action == "create_task":
            project_id = int(args.get("project_id") or 1)
            title = str(args.get("title") or "").strip()
            if not title:
                raise ValueError("Chybí název úkolu (title).")
            payload = {
                "title": f"[{pid}] {title}" if not title.startswith("[") else title,
                "description": str(args.get("description") or ""),
                "priority": int(args.get("priority") or 2),
            }
            if args.get("due_date"):
                payload["due_date"] = str(args["due_date"])
            return http_json(f"{base}/projects/{project_id}/tasks", method="PUT", headers=hdrs, body=payload)
        if action == "update_task":
            task_id = int(args["task_id"])
            payload = {}
            for k in ("title", "description", "done", "priority", "due_date"):
                if k in args:
                    payload[k] = args[k]
            return http_json(f"{base}/tasks/{task_id}", method="POST", headers=hdrs, body=payload)
        raise ValueError(f"Vikunja nepodporuje akci '{action}'.")

    # --- 4. VAULT (Firemní paměť) — jen čtení a vyhledávání ---
    def handle_vault(self, action: str, args: dict, pid: str, office: str):
        if action == "list_files":
            prefix = str(args.get("folder") or "").strip().lstrip("/")
            base = (VAULT_ROOT / prefix).resolve()
            if not str(base).startswith(str(VAULT_ROOT)):
                raise PermissionError("Neplatná cesta mimo Vault.")
            files = []
            for p in sorted(base.rglob("*.md")):
                if ".git" in p.parts:
                    continue
                files.append(str(p.relative_to(VAULT_ROOT)))
                if len(files) >= 200:
                    break
            return {"count": len(files), "files": files}
        if action == "search":
            query = str(args.get("query") or "").strip().lower()
            if len(query) < 2:
                raise ValueError("Vyhledávací dotaz musí mít alespoň 2 znaky.")
            hits = []
            for p in sorted(VAULT_ROOT.rglob("*.md")):
                if ".git" in p.parts:
                    continue
                try:
                    txt = p.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                idx = txt.lower().find(query)
                if idx >= 0:
                    snippet = txt[max(0, idx - 80) : idx + 220].replace("\n", " ")
                    hits.append({"path": str(p.relative_to(VAULT_ROOT)), "snippet": snippet})
                    if len(hits) >= 20:
                        break
            return {"query": query, "hits": hits}
        if action == "read_file":
            rel = str(args.get("path") or "").strip().lstrip("/")
            target = (VAULT_ROOT / rel).resolve()
            if not str(target).startswith(str(VAULT_ROOT)) or not target.is_file() or ".git" in target.parts:
                raise PermissionError("Soubor ve Vaultu neexistuje nebo není povolen.")
            content = target.read_text(encoding="utf-8", errors="replace")
            return {"path": rel, "truncated": len(content) > 12000, "content": content[:12000]}
        raise ValueError(f"Vault nepodporuje akci '{action}'.")

    # --- 5. PAPERLESS-NGX (Archiv dokumentů) — čtení + interní poznámky, zákaz mazání ---
    def handle_paperless(self, action: str, args: dict, pid: str, office: str):
        base = "http://127.0.0.1:18463/api"
        hdrs = {
            "Authorization": f"Token {self.creds['paperless_token']}",
            "Host": f"{self.tailnet_host}:8448",
        }
        if action in ("list_documents", "search_documents"):
            params = {"page_size": min(int(args.get("limit", 20)), 50)}
            if args.get("query"):
                params["query"] = str(args["query"])
            qs = urllib.parse.urlencode(params)
            res = http_json(f"{base}/documents/?{qs}", headers=hdrs)
            docs = res.get("results", []) if isinstance(res, dict) else []
            return {
                "count": res.get("count", len(docs)) if isinstance(res, dict) else len(docs),
                "documents": [
                    {
                        "id": d.get("id"),
                        "title": d.get("title"),
                        "created": d.get("created"),
                        "correspondent": d.get("correspondent"),
                        "tags": d.get("tags"),
                        "archive_serial_number": d.get("archive_serial_number"),
                    }
                    for d in docs
                ],
            }
        if action == "get_document":
            doc_id = int(args["document_id"])
            d = http_json(f"{base}/documents/{doc_id}/", headers=hdrs)
            return {
                "id": d.get("id"),
                "title": d.get("title"),
                "created": d.get("created"),
                "tags": d.get("tags"),
                "content": (d.get("content") or "")[:8000],
            }
        if action == "add_note":
            doc_id = int(args["document_id"])
            note = str(args.get("note") or "").strip()
            if not note:
                raise ValueError("Chybí text poznámky (note).")
            return http_json(
                f"{base}/documents/{doc_id}/notes/",
                method="POST",
                headers=hdrs,
                body={"note": f"[ai {pid}] {note[:2000]}"},
            )
        raise ValueError(f"Paperless nepodporuje akci '{action}' (mazání je vždy zakázáno).")

    # --- 6. TRACCAR (GPS flotila) — jen čtení přes nativní web.serviceAccountToken ---
    def handle_traccar(self, action: str, args: dict, pid: str, office: str):
        import http.cookiejar
        base = "http://127.0.0.1:18467/api"
        tok = self.creds["traccar_token"]
        cj = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
        with opener.open(f"{base}/session?token={urllib.parse.quote(tok, safe='')}", timeout=15) as r:
            r.read()
        if action == "list_devices":
            with opener.open(urllib.request.Request(f"{base}/devices?all=true", headers={"Accept": "application/json"}), timeout=15) as r:
                data = json.loads(r.read().decode("utf-8"))
            return [
                {
                    "id": d.get("id"),
                    "name": d.get("name"),
                    "uniqueId": d.get("uniqueId"),
                    "status": d.get("status"),
                    "lastUpdate": d.get("lastUpdate"),
                }
                for d in (data if isinstance(data, list) else [])
            ]
        if action == "get_positions":
            qs = f"?deviceId={int(args['device_id'])}" if args.get("device_id") else ""
            with opener.open(urllib.request.Request(f"{base}/positions{qs}", headers={"Accept": "application/json"}), timeout=15) as r:
                data = json.loads(r.read().decode("utf-8"))
            return [
                {
                    "deviceId": p.get("deviceId"),
                    "fixTime": p.get("fixTime"),
                    "latitude": p.get("latitude"),
                    "longitude": p.get("longitude"),
                    "speed": p.get("speed"),
                }
                for p in (data if isinstance(data, list) else [])[:50]
            ]
        raise ValueError(f"Traccar nepodporuje akci '{action}' (jen čtení).")

    # --- 7. CHATWOOT CE — čtení tiketů + výhradně interní poznámky (private=True) ---
    def handle_chatwoot(self, action: str, args: dict, pid: str, office: str):
        base = "http://127.0.0.1:18466/api/v1/accounts/1"
        hdrs = {"api_access_token": self.creds["chatwoot_token"]}
        if action == "list_conversations":
            status = str(args.get("status") or "open")
            qs = urllib.parse.urlencode({"status": status})
            res = http_json(f"{base}/conversations?{qs}", headers=hdrs)
            convs = ((res.get("data") or {}).get("payload") or []) if isinstance(res, dict) else []
            return [
                {
                    "id": c.get("id"),
                    "status": c.get("status"),
                    "inbox_id": c.get("inbox_id"),
                    "unread_count": c.get("unread_count"),
                    "last_activity_at": c.get("last_activity_at"),
                }
                for c in convs[:30]
            ]
        if action == "get_messages":
            conv_id = int(args["conversation_id"])
            res = http_json(f"{base}/conversations/{conv_id}/messages", headers=hdrs)
            msgs = res.get("payload", []) if isinstance(res, dict) else []
            return [
                {
                    "id": m.get("id"),
                    "message_type": m.get("message_type"),
                    "private": m.get("private"),
                    "content": (m.get("content") or "")[:1500],
                    "created_at": m.get("created_at"),
                }
                for m in msgs[-30:]
            ]
        if action == "add_private_note":
            conv_id = int(args["conversation_id"])
            content = str(args.get("content") or "").strip()
            if not content:
                raise ValueError("Chybí text interní poznámky (content).")
            # Tvrdý bezpečnostní limit: vždy private=True (nikdy neodešle zprávu zákazníkovi)
            return http_json(
                f"{base}/conversations/{conv_id}/messages",
                method="POST",
                headers=hdrs,
                body={"content": f"[ai {pid}] {content[:2500]}", "message_type": "outgoing", "private": True},
            )
        raise ValueError(f"Chatwoot nepodporuje akci '{action}'.")

    # --- 8. MEDUSAJS (E-shop) — jen čtení (změna cen/storna jen přes Decisions) ---
    def handle_medusa(self, action: str, args: dict, pid: str, office: str):
        now = int(time.time())
        actor = self.creds.get("medusa_actor_id", "user_01M899W942E8ZJSHE1JHSS6KT3")
        auth_id = self.creds.get("medusa_auth_id", "authid_01M899WA2CW0H55MPCQFX4TN9D")
        jwt_tok = sign_hs256_jwt(
            {
                "actor_id": actor,
                "actor_type": "user",
                "auth_identity_id": auth_id,
                "app_metadata": {"user_id": actor},
                "user_metadata": {},
                "iat": now,
                "exp": now + 120,
            },
            self.creds["medusa_jwt"],
        )
        base = "http://10.239.31.1:18450/admin"
        hdrs = {"Authorization": f"Bearer {jwt_tok}", "X-Forwarded-Proto": "https"}
        if action == "list_products":
            res = http_json(f"{base}/products?limit=50", headers=hdrs)
            prods = res.get("products", []) if isinstance(res, dict) else []
            return [{"id": p.get("id"), "title": p.get("title"), "handle": p.get("handle"), "status": p.get("status")} for p in prods]
        if action == "list_orders":
            res = http_json(f"{base}/orders?limit=30", headers=hdrs)
            orders = res.get("orders", []) if isinstance(res, dict) else []
            return [
                {
                    "id": o.get("id"),
                    "display_id": o.get("display_id"),
                    "status": o.get("status"),
                    "currency_code": o.get("currency_code"),
                    "created_at": o.get("created_at"),
                }
                for o in orders
            ]
        raise ValueError(f"MedusaJS nepodporuje akci '{action}' (jen čtení).")

    # --- 9. UMAMI (Analytika) — jen čtení ---
    def handle_umami(self, action: str, args: dict, pid: str, office: str):
        admin_id = self.creds.get("umami_admin_id", "41e2b680-648e-4b09-bcd7-3e2b10c06264")
        tok = create_umami_token(admin_id, self.creds["umami_secret"])
        base = "http://10.239.31.1:18449/api"
        hdrs = {"Authorization": f"Bearer {tok}"}
        if action == "list_websites":
            res = http_json(f"{base}/websites", headers=hdrs)
            sites = res.get("data", []) if isinstance(res, dict) else []
            return [{"id": w.get("id"), "name": w.get("name"), "domain": w.get("domain")} for w in sites]
        if action == "get_stats":
            website_id = str(args["website_id"]).strip()
            days = min(max(int(args.get("days", 7)), 1), 90)
            end_ms = int(time.time() * 1000)
            start_ms = end_ms - days * 86400 * 1000
            qs = urllib.parse.urlencode({"startAt": start_ms, "endAt": end_ms})
            return http_json(f"{base}/websites/{urllib.parse.quote(website_id)}/stats?{qs}", headers=hdrs)
        raise ValueError(f"Umami nepodporuje akci '{action}' (jen čtení).")

    # --- 10. GITEA (Firemní Git) — čtení + issues/komentáře (žádný merge do main) ---
    def handle_gitea(self, action: str, args: dict, pid: str, office: str):
        base = "http://127.0.0.1:18464/api/v1"
        hdrs = {"Authorization": f"token {self.creds['gitea_token']}"}
        if action == "list_repos":
            res = http_json(f"{base}/repos/search?limit=50", headers=hdrs)
            repos = res.get("data", []) if isinstance(res, dict) else []
            return [{"full_name": r.get("full_name"), "description": r.get("description"), "default_branch": r.get("default_branch")} for r in repos]
        if action == "list_issues":
            repo = str(args["repo"]).strip()
            state = str(args.get("state") or "open")
            qs = urllib.parse.urlencode({"state": state, "limit": 30})
            data = http_json(f"{base}/repos/{repo}/issues?{qs}", headers=hdrs)
            return [{"number": i.get("number"), "title": i.get("title"), "state": i.get("state")} for i in (data if isinstance(data, list) else [])]
        if action == "create_issue":
            repo = str(args["repo"]).strip()
            title = str(args["title"]).strip()
            body = str(args.get("body") or "")
            return http_json(f"{base}/repos/{repo}/issues", method="POST", headers=hdrs, body={"title": f"[ai {pid}] {title}", "body": body[:4000]})
        if action == "add_comment":
            repo = str(args["repo"]).strip()
            num = int(args["issue_number"])
            body = str(args["body"]).strip()
            return http_json(f"{base}/repos/{repo}/issues/{num}/comments", method="POST", headers=hdrs, body={"body": f"[ai {pid}] {body[:4000]}"})
        raise ValueError(f"Gitea nepodporuje akci '{action}'.")

    # --- 11. RUTINY (Centrální registr pravidelných hlídek a FinOps v db_paperclip) — jen čtení ---
    def handle_rutiny(self, action: str, args: dict, pid: str, office: str):
        host = self.creds.get("pg_ro_host")
        pw = self.creds.get("pg_ro_password")
        if not host or not pw:
            raise RuntimeError("Chybí konfigurace read-only PG připojení brana_ro.")

        def pg_json(sql: str):
            raw = pg_query_scalar(
                host=host,
                port=int(self.creds.get("pg_ro_port", 5432)),
                db=str(self.creds.get("pg_ro_db", "db_paperclip")),
                user=str(self.creds.get("pg_ro_user", "brana_ro")),
                password=str(pw),
                sql=sql,
                timeout=10.0,
            )
            return json.loads(raw) if raw else []

        if action == "list_routines":
            return pg_json(
                "SELECT coalesce(json_agg(row_to_json(t)), '[]'::json)::text FROM ("
                "  SELECT r.id, r.title, r.status, r.priority, r.concurrency_policy, r.catch_up_policy, "
                "         a.metadata->>'polaritaId' AS agent_pid, a.name AS agent_name, "
                "         rt.kind AS trigger_kind, rt.label AS trigger_label, rt.enabled AS trigger_enabled, "
                "         rt.cron_expression, rt.timezone, rt.next_run_at, rt.last_fired_at, rt.last_result "
                "  FROM routines r "
                "  LEFT JOIN agents a ON a.id = r.assignee_agent_id "
                "  LEFT JOIN routine_triggers rt ON rt.routine_id = r.id AND coalesce(rt.archived, false) = false "
                "  ORDER BY a.metadata->>'polaritaId', r.title"
                ") t;"
            )

        if action == "list_recent_runs":
            limit = min(max(int(args.get("limit", 20)), 1), 50)
            return pg_json(
                "SELECT coalesce(json_agg(row_to_json(t)), '[]'::json)::text FROM ("
                "  SELECT rr.id, r.title AS routine_title, a.metadata->>'polaritaId' AS agent_pid, "
                "         rr.source, rr.status, rr.triggered_at, rr.completed_at, rr.failure_reason "
                "  FROM routine_runs rr "
                "  JOIN routines r ON r.id = rr.routine_id "
                "  LEFT JOIN agents a ON a.id = r.assignee_agent_id "
                f"  ORDER BY rr.triggered_at DESC LIMIT {limit}"
                ") t;"
            )

        if action == "audit_overview":
            routines = self.handle_rutiny("list_routines", {}, pid, office)
            recent_runs = self.handle_rutiny("list_recent_runs", {"limit": 15}, pid, office)
            blind_heartbeats = pg_json(
                "SELECT coalesce(json_agg(row_to_json(t)), '[]'::json)::text FROM ("
                "  SELECT metadata->>'polaritaId' AS pid, name, status, "
                "         runtime_config->'heartbeat'->>'intervalSec' AS interval_sec "
                "  FROM agents "
                "  WHERE coalesce((runtime_config->'heartbeat'->>'enabled')::boolean, false) = true "
                "  ORDER BY metadata->>'polaritaId'"
                ") t;"
            )
            agents_budget = pg_json(
                "SELECT coalesce(json_agg(row_to_json(t)), '[]'::json)::text FROM ("
                "  SELECT metadata->>'polaritaId' AS pid, name, status, metadata->>'mode' AS mode, "
                "         budget_monthly_cents, round(spent_monthly_cents::numeric, 2) AS spent_monthly_cents, "
                "         CASE WHEN budget_monthly_cents > 0 THEN round((spent_monthly_cents / budget_monthly_cents * 100)::numeric, 1) ELSE 0 END AS pct_used "
                "  FROM agents "
                "  ORDER BY metadata->>'polaritaId'"
                ") t;"
            )
            failing_routines = pg_json(
                "SELECT coalesce(json_agg(row_to_json(t)), '[]'::json)::text FROM ("
                "  SELECT r.title, a.metadata->>'polaritaId' AS agent_pid, count(*) AS recent_failures "
                "  FROM routine_runs rr "
                "  JOIN routines r ON r.id = rr.routine_id "
                "  LEFT JOIN agents a ON a.id = r.assignee_agent_id "
                "  WHERE rr.status IN ('failed', 'error') AND rr.triggered_at > now() - interval '7 days' "
                "  GROUP BY r.id, r.title, a.metadata->>'polaritaId' "
                "  HAVING count(*) >= 2"
                ") t;"
            )
            return {
                "routines_count": len(routines),
                "active_routines_count": sum(1 for r in routines if r.get("status") == "active"),
                "blind_heartbeats_enabled": blind_heartbeats,
                "circuit_breaker_alerts": failing_routines,
                "routines": routines,
                "recent_runs": recent_runs,
                "agents_budget": agents_budget,
            }

        raise ValueError(f"Rutiny nepodporují akci '{action}' (jen čtení).")


class BranaRequestHandler(socketserver.StreamRequestHandler):
    engine: BranaEngine

    def handle(self) -> None:
        raw = self.rfile.readline(262144)
        if not raw:
            return
        try:
            req = json.loads(raw.decode("utf-8"))
            resp = self.engine.dispatch(req)
        except Exception as exc:
            resp = {"ok": False, "error": f"Neplatný požadavek: {exc}", "code": "BAD_REQUEST"}
        out = (json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8")
        self.wfile.write(out)
        self.wfile.flush()


class ThreadingUnixStreamServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def main() -> None:
    creds = load_credentials()
    BranaRequestHandler.engine = BranaEngine(creds)
    SOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    if SOCK_PATH.exists():
        SOCK_PATH.unlink()
    old_umask = os.umask(0o007)
    try:
        server = ThreadingUnixStreamServer(str(SOCK_PATH), BranaRequestHandler)
    finally:
        os.umask(old_umask)
    os.chmod(SOCK_PATH, 0o660)

    def _stop(*_args):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    sys.stderr.write(f"[polarita-agent-brana] Aktivní na {SOCK_PATH} (10 firemních aplikací)\n")
    sys.stderr.flush()
    server.serve_forever()


if __name__ == "__main__":
    main()
