#!/usr/bin/env python3
"""Jednotná živá nástrojová brána Polarita s.r.o. pro firemní aplikace a ERP/WMS.

Běží na hostiteli `polarita-hq` mimo kontejner `paperclip-test`, naslouchá
výhradně na Unix socketu `/run/pol-agent-brana/brana.sock` (namapovaném do
`paperclip-test` přes Incus proxy) a deterministicky vynucuje:
  1. matici oprávnění podle kanceláře (`11`–`18`) a podmíněnou registraci akcí
     podle role (`3601` Eva Kučerová je přísně Read-Only bez zápisových nástrojů),
  2. tvrdé bezpečnostní hranice (žádné mazání v Paperless, v Chatwootu jen
     interní poznámky `private=true`, Moodle/Traccar/Umami/Medusa/Vault jen
     čtení, Zulip pod vlastní identitou bota jen do kanálu své kanceláře),
  3. dvoukrokové vyhledávání (`search_ids` -> `get_detail`) pro FinOps úsporu,
     povinnou dry-run validaci `validate_only=true` a směrování veškerých
     návrhů mutací ERP/WMS výhradně přes frontu `Decisions` (`request_board_approval`),
  4. neměnný JSONL auditní záznam každého volání do `/var/lib/polarita-agent-brana/audit.jsonl`.
"""

from __future__ import annotations

import base64
from datetime import date, datetime, timezone
import hashlib
import hmac
import http.client
import json
import math
import os
from pathlib import Path
import re
import signal
import socket
import socketserver
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from uuid import UUID

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import polarita_pg_client  # noqa: E402

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except ImportError:  # pragma: no cover - testy v čistém CI venv bez cryptography
    AESGCM = None  # type: ignore[assignment]

SOCK_PATH = Path(os.environ.get("POLARITA_BRANA_SOCK", "/run/pol-agent-brana/brana.sock"))
AUDIT_PATH = Path(os.environ.get("POLARITA_BRANA_AUDIT", "/var/lib/polarita-agent-brana/audit.jsonl"))
VAULT_ROOT = Path(os.environ.get("POLARITA_VAULT_ROOT", "/srv/polarita/vault")).resolve()
METADATA_SOCK = Path(os.environ.get("POLARITA_METADATA_SOCK", "/srv/polarita/infra/metadata-test/api.sock"))
COMPANY_ID = os.environ.get("POLARITA_COMPANY_ID", "13f88077-751a-43e1-9b84-3f49b02242a3")

# Matice oprávnění: kancelář -> povolené aplikace
OFFICE_APPS: dict[str, set[str]] = {
    "11": {"moodle", "zulip", "vikunja", "vault", "paperless", "traccar", "chatwoot", "medusa", "umami", "gitea", "rutiny", "spisy", "lhutnik", "wms", "memory"},
    "12": {"zulip", "vikunja", "vault", "umami", "memory"},
    "13": {"zulip", "vikunja", "vault", "chatwoot", "medusa", "wms", "spisy", "memory"},
    "14": {"zulip", "vikunja", "vault", "paperless", "traccar", "spisy", "lhutnik", "wms", "memory"},
    "15": {"zulip", "vikunja", "vault", "paperless", "moodle", "spisy", "lhutnik", "memory"},
    "16": {"zulip", "vikunja", "vault", "paperless", "chatwoot", "spisy", "lhutnik", "memory"},
    "17": {"zulip", "vikunja", "vault", "gitea", "spisy", "lhutnik", "wms", "memory"},
    "18": {"zulip", "vikunja", "vault", "moodle", "traccar", "spisy", "lhutnik", "memory"},
}

# Jmenovitá rozšíření nad rámec kanceláře (princip nejmenších oprávnění):
# - 3404 (skolitel Martin Pokorný): read-only Moodle Akademie
# - 3705 (ai-provoz Viktor Šimek): jediný centrální správce evidence všech rutin a FinOps
AGENT_EXTRA_APPS: dict[str, set[str]] = {
    "3404": {"moodle"},
    "3705": {"rutiny"},
}

# Agenti s přísným Read-Only profilem: v MCP `tools/list` ani při `dispatch`
# nedostanou ŽÁDNOU zápisovou ani návrhovou (mutační) akci.
READ_ONLY_AGENTS: set[str] = {"3601"}

# Jednotná definice čtecích a zápisových/návrhových akcí pro podmíněnou registraci MCP nástrojů.
APP_READ_ACTIONS: dict[str, tuple[str, ...]] = {
    "moodle": ("list_courses", "list_enrolled_users", "get_grades", "list_users"),
    "zulip": ("list_streams", "get_messages"),
    "vikunja": ("list_projects", "list_tasks"),
    "vault": ("list_files", "search", "read_file"),
    "paperless": ("list_documents", "search_documents", "get_document"),
    "traccar": ("list_devices", "get_positions"),
    "chatwoot": ("list_conversations", "get_messages"),
    "medusa": ("list_products", "list_orders"),
    "umami": ("list_websites", "get_stats"),
    "gitea": ("list_repos", "list_issues"),
    "rutiny": ("list_routines", "list_recent_runs", "audit_overview"),
    "spisy": ("search_ids", "get_detail", "list_clients"),
    "lhutnik": ("search_deadlines", "get_kpi", "list_exams", "list_instruments", "revision_instrument_header"),
    "wms": ("search_stock_ids", "get_stock_detail", "list_warehouses"),
    "memory": ("recent_episodes", "search_episodes", "search_facts"),
}

APP_WRITE_ACTIONS: dict[str, tuple[str, ...]] = {
    "zulip": ("send_message",),
    "vikunja": ("create_task", "update_task"),
    "paperless": ("add_note",),
    "chatwoot": ("add_private_note",),
    "gitea": ("create_issue", "add_comment"),
    "spisy": ("propose_spis_vazba", "propose_stream_note"),
    "lhutnik": ("propose_deadline_alert",),
    "wms": ("propose_stock_issue",),
    "memory": ("record_fact",),
}

# Kanceláře s omezeným Read-Only přístupem ke konkrétní aplikaci
OFFICE_READ_ONLY_APPS: dict[str, set[str]] = {
    "13": {"spisy"},
}

VALID_STREAM_SOURCES: set[str] = {
    "email", "chatwoot", "hovor", "paperless", "fotka", "revize", "faktura", "zapis",
}
VALID_WMS_UNITS: set[str] = {"ks", "m", "bal", "sada", "kg"}
CASE_ID_RE = re.compile(r"^POL-[0-9]{4}-[0-9]{5}$")
SKU_RE = re.compile(r"^[A-Za-z0-9._-]{2,64}$")


class ValidationError(ValueError):
    """Chyba deterministické validace vstupu (nikdy nezapisuje do DB ani Decisions)."""


def allowed_apps_for(pid: str, office: str) -> set[str]:
    return OFFICE_APPS.get(office, set()) | AGENT_EXTRA_APPS.get(pid, set())


def allowed_actions_for(pid: str, office: str, app: str) -> list[str]:
    """Vrátí přesný seznam povolených akcí daného agenta pro danou aplikaci."""
    if app not in allowed_apps_for(pid, office):
        return []
    read_acts = list(APP_READ_ACTIONS.get(app, ()))
    if pid in READ_ONLY_AGENTS or app in OFFICE_READ_ONLY_APPS.get(office, set()):
        return read_acts
    write_acts = list(APP_WRITE_ACTIONS.get(app, ()))
    return read_acts + write_acts


def allowed_tools_map(pid: str, office: str) -> dict[str, list[str]]:
    """Mapa povolených aplikací a akcí pro podmíněnou registraci v MCP `tools/list`."""
    out: dict[str, list[str]] = {}
    for app in sorted(allowed_apps_for(pid, office)):
        acts = allowed_actions_for(pid, office, app)
        if acts:
            out[app] = acts
    return out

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

# Výslovné write-only výjimky pro doručování hlášení bez práva čtení cizího kanálu
AGENT_EXTRA_WRITE_STREAMS: dict[str, frozenset[str]] = {
    "3602": frozenset({"11-vedeni"}),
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
    if AESGCM is None:
        raise RuntimeError("Knihovna cryptography není dostupná pro šifrování Umami tokenu.")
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


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, sock_path: str, timeout: float = 15.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self._sock_path = sock_path

    def connect(self) -> None:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(self._sock_path)
        self.sock = s


def unix_http_json(
    sock_path: Path | str,
    path: str,
    method: str = "GET",
    body: dict | None = None,
    timeout: float = 15.0,
) -> tuple[int, dict | list]:
    """Read-only / API volání na lokální Unix HTTP socket (metadata-schema-kernel)."""
    conn = _UnixHTTPConnection(str(sock_path), timeout=timeout)
    hdrs = {"Accept": "application/json", "Host": "localhost"}
    raw_body = None
    if body is not None:
        raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    try:
        conn.request(method, path, body=raw_body, headers=hdrs)
        resp = conn.getresponse()
        text = resp.read().decode("utf-8", errors="replace")
        parsed = json.loads(text) if text.strip() else {}
        return resp.status, parsed
    finally:
        conn.close()


def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def audit_log(entry: dict) -> None:
    AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    with AUDIT_LOCK:
        with AUDIT_PATH.open("a", encoding="utf-8") as fh:
            fh.write(line)


def pg_query_scalar(
    host: str,
    port: int,
    db: str,
    user: str,
    password: str,
    sql: str,
    timeout: float = 5.0,
    *,
    ca_file: str | Path | None = None,
    server_hostname: str | None = None,
) -> str | None:
    """Deleguje TLS (verify-full) + SCRAM-SHA-256 dotaz do sdíleného klienta `polarita_pg_client`."""
    return polarita_pg_client.pg_query_scalar(
        host=host,
        port=port,
        db=db,
        user=user,
        password=password,
        sql=sql,
        timeout=timeout,
        ca_file=ca_file,
        server_hostname=server_hostname,
    )


class BranaEngine:
    def __init__(self, creds: dict) -> None:
        self.creds = creds
        self.agents_by_uuid: dict[str, str] = creds.get("agents_by_uuid", {})
        self.uuids_by_pid: dict[str, str] = {pid: uid for uid, pid in self.agents_by_uuid.items()}
        self.zulip_bots: dict[str, dict[str, str]] = creds.get("zulip_bots", {})
        self.tailnet_host: str = creds.get("tailnet_host") or os.environ.get("POLARITA_TAILNET_HOST", "localhost")
        self.metadata_sock: Path = Path(creds.get("metadata_sock") or METADATA_SOCK)
        self.company_id: str = str(creds.get("company_id") or COMPANY_ID)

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
            ca_file=self.creds.get("pg_ro_ca_file"),
            server_hostname=self.creds.get("pg_ro_server_hostname"),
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
            if app == "_meta" and action == "allowed_tools":
                return {
                    "ok": True,
                    "agent": pid,
                    "office": office,
                    "read_only": pid in READ_ONLY_AGENTS,
                    "apps": allowed_tools_map(pid, office),
                }
            if app not in allowed:
                raise PermissionError(
                    f"Kancelář {office} (agent {pid}) nemá oprávnění k aplikaci '{app}'."
                )
            permitted_actions = allowed_actions_for(pid, office, app)
            if action not in permitted_actions:
                if pid in READ_ONLY_AGENTS and action in APP_WRITE_ACTIONS.get(app, ()):
                    raise PermissionError(
                        f"Agent {pid} má přísně Read-Only profil a nesmí volat zápisovou/návrhovou akci '{app}.{action}'."
                    )
                if action in APP_WRITE_ACTIONS.get(app, ()):
                    raise PermissionError(
                        f"Kancelář {office} (agent {pid}) má pro '{app}' pouze Read-Only přístup (akce '{action}' zakázána)."
                    )
                raise ValueError(
                    f"Aplikace '{app}' nepodporuje akci '{action}' (povolené: {', '.join(permitted_actions)})."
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
        except ValidationError as exc:
            audit_log({
                "ts": utc_now(),
                "agent": str(raw_agent),
                "app": app,
                "action": action,
                "ok": False,
                "error": f"VALIDATION_ERROR: {exc}",
            })
            return {"ok": False, "error": str(exc), "code": "VALIDATION_ERROR", "mutated": False}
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
        hdrs = {"Host": self.creds.get("moodle_host") or "akademie.polarita.cz"}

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
        bot = self.zulip_bots.get(pid)
        if not bot:
            raise PermissionError(f"Chybí Zulip bot pro agenta {pid} (FAIL_CLOSED).")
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
            res = http_json(f"{base}/users/me/subscriptions", headers=hdrs, timeout=45)
            subs = res.get("subscriptions", []) if isinstance(res, dict) else []
            return [{"name": s.get("name"), "stream_id": s.get("stream_id")} for s in subs if s.get("name") in allowed_streams]
        if action == "get_messages":
            stream = str(args.get("stream") or own_stream)
            if stream not in allowed_streams:
                raise PermissionError(f"Agent {pid} nesmí číst cizí kanál '{stream}' (povolené: {sorted(allowed_streams)}).")
            num = min(int(args.get("limit", 15)), 50)
            narrow = json.dumps([{"operator": "stream", "operand": stream}])
            qs = urllib.parse.urlencode({"anchor": "newest", "num_before": num, "num_after": 0, "narrow": narrow, "apply_markdown": "false"})
            res = http_json(f"{base}/messages?{qs}", headers=hdrs, timeout=45)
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
            allowed_write_streams = allowed_streams | set(AGENT_EXTRA_WRITE_STREAMS.get(pid, ()))
            if stream not in allowed_write_streams:
                raise PermissionError(f"Agent {pid} nesmí psát do cizího kanálu '{stream}' (povolené: {sorted(allowed_write_streams)}).")
            topic = str(args.get("topic") or "Hlášení")[:60]
            content = str(args.get("content") or "").strip()
            if not content:
                raise ValueError("Chybí text zprávy (content).")
            res = http_json(
                f"{base}/messages",
                method="POST",
                headers=hdrs,
                form={"type": "stream", "to": stream, "topic": topic, "content": content[:4000]},
                timeout=45,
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
                ca_file=self.creds.get("pg_ro_ca_file"),
                server_hostname=self.creds.get("pg_ro_server_hostname"),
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

    # --- Pomocné metody pro ERP/WMS (Decisions gate + metadata-schema-kernel + Medusa JWT) ---
    def _metadata_get(self, path: str) -> tuple[int, dict | list]:
        return unix_http_json(self.metadata_sock, path, method="GET", timeout=15.0)

    def _medusa_headers(self) -> dict[str, str]:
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
        return {"Authorization": f"Bearer {jwt_tok}", "X-Forwarded-Proto": "https"}

    @staticmethod
    def _parse_validate_only(args: dict) -> bool:
        raw = args.get("validate_only", False)
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, str) and raw.strip().lower() in ("true", "1", "yes"):
            return True
        if isinstance(raw, str) and raw.strip().lower() in ("false", "0", "no", ""):
            return False
        raise ValidationError("Parametr 'validate_only' musí být boolean (true/false).")

    @staticmethod
    def _validate_case_id_format(raw: object) -> str:
        case_id = str(raw or "").strip().upper()
        if not CASE_ID_RE.fullmatch(case_id):
            raise ValidationError(f"Neplatný formát čísla spisu '{case_id}' (očekáváno POL-RRRR-NNNNN).")
        return case_id

    @staticmethod
    def _validate_uuid(raw: object, field: str) -> str:
        val = str(raw or "").strip()
        try:
            return str(UUID(val))
        except Exception as exc:
            raise ValidationError(f"Neplatné UUID v poli '{field}': {val}") from exc

    def _require_existing_case(self, case_id: str) -> dict:
        status, data = self._metadata_get(f"/api/spisy/{urllib.parse.quote(case_id, safe='')}")
        if status == 404 or not isinstance(data, dict) or not data.get("case_id"):
            raise ValidationError(f"Spis '{case_id}' v /spisy neexistuje.")
        if status >= 400:
            raise RuntimeError(f"Metadata API vrátilo HTTP {status} pro spis '{case_id}'.")
        return data

    def submit_decision(
        self,
        pid: str,
        office: str,
        title: str,
        summary: str,
        proposal: dict,
    ) -> str:
        """Zapíše návrh mutace výhradně jako `pending` žádost ve frontě Paperclip `Decisions`.

        Nikdy nemění obchodní databázi `db_erp_lhutnik` ani sklad `MAIN-101` přímo.
        """
        host = self.creds.get("pg_ro_host")
        pw = self.creds.get("pg_ro_password")
        if not host or not pw:
            raise RuntimeError("Chybí konfigurace DB připojení pro předání návrhu do Decisions.")
        agent_uuid = self.uuids_by_pid.get(pid)
        if not agent_uuid:
            raise RuntimeError(f"Chybí UUID agenta {pid} pro založení Decisions.")
        payload = {
            "title": title[:220],
            "summary": summary[:2000],
            "source": "polarita-agent-brana",
            "requestedByPid": pid,
            "requestedByOffice": office,
            "mutationConfirm": True,
            "proposal": proposal,
        }
        payload_json = json.dumps(payload, ensure_ascii=False)
        sql = (
            "SELECT public.brana_submit_decision("
            f"{_sql_literal(self.company_id)}::uuid, "
            f"{_sql_literal(agent_uuid)}::uuid, "
            f"{_sql_literal(payload_json)}::jsonb"
            ")::text;"
        )
        approval_id = pg_query_scalar(
            host=host,
            port=int(self.creds.get("pg_ro_port", 5432)),
            db=str(self.creds.get("pg_ro_db", "db_paperclip")),
            user=str(self.creds.get("pg_ro_user", "brana_ro")),
            password=str(pw),
            sql=sql,
            timeout=10.0,
            ca_file=self.creds.get("pg_ro_ca_file"),
            server_hostname=self.creds.get("pg_ro_server_hostname"),
        )
        if not approval_id:
            raise RuntimeError("Nepodařilo se založit požadavek ve frontě Decisions.")
        return approval_id.strip()

    def _finalize_proposal(
        self,
        pid: str,
        office: str,
        validate_only: bool,
        title: str,
        summary: str,
        proposal: dict,
    ) -> dict:
        if validate_only:
            return {
                "validated": True,
                "dry_run": True,
                "mutated": False,
                "submitted_to_decisions": False,
                "would_require_decisions": True,
                "proposal": proposal,
            }
        approval_id = self.submit_decision(pid, office, title, summary, proposal)
        return {
            "validated": True,
            "dry_run": False,
            "mutated": False,
            "submitted_to_decisions": True,
            "approval_id": approval_id,
            "status": "pending",
            "proposal": proposal,
        }

    # --- 12. SPISY (/spisy — ERP jádro Klient/SVJ -> Objekt -> Zařízení -> Spis + 360° Stream) ---
    def handle_spisy(self, action: str, args: dict, pid: str, office: str):
        if action == "search_ids":
            # Dvoukrokové vyhledávání (krok 1): vrací jen kompaktní seznam ID bez detailů/streamu (FinOps úspora)
            params: dict[str, str] = {}
            if args.get("query"):
                params["q"] = str(args["query"]).strip()[:120]
            if args.get("branch"):
                params["branch_id"] = str(int(args["branch"]))
            if args.get("client_id"):
                params["klient_id"] = self._validate_uuid(args["client_id"], "client_id")
            qs = f"?{urllib.parse.urlencode(params)}" if params else ""
            status, rows = self._metadata_get(f"/api/spisy{qs}")
            if status >= 400:
                raise RuntimeError(f"/api/spisy vrátilo HTTP {status}.")
            limit = min(max(int(args.get("limit", 20)), 1), 50)
            if isinstance(rows, dict):
                items = rows.get("spisy") or rows.get("items") or []
            elif isinstance(rows, list):
                items = rows
            else:
                items = []
            compact = [
                {
                    "case_id": r.get("case_id"),
                    "nazev": r.get("nazev") or r.get("predmet"),
                    "odbor": r.get("odbor") or r.get("branch_id"),
                    "stav": r.get("stav"),
                    "klient": r.get("klient_nazev"),
                }
                for r in items[:limit]
                if isinstance(r, dict)
            ]
            return {
                "step": "1_compact_ids",
                "total_matched": len(items),
                "returned": len(compact),
                "items": compact,
                "next_step_hint": "Pro detail zavolej spisy.get_detail(case_id).",
            }

        if action == "get_detail":
            # Dvoukrokové vyhledávání (krok 2): načte detail konkrétního spisu
            case_id = self._validate_case_id_format(args.get("case_id"))
            karta = self._require_existing_case(case_id)
            out = {"step": "2_detail", "case": karta}
            if bool(args.get("include_stream", False)):
                st_status, st_rows = self._metadata_get(f"/api/spisy/{urllib.parse.quote(case_id, safe='')}/stream")
                out["stream"] = st_rows[:30] if st_status == 200 and isinstance(st_rows, list) else []
            return out

        if action == "list_clients":
            status, rows = self._metadata_get("/api/klienti")
            if status >= 400:
                raise RuntimeError(f"/api/klienti vrátilo HTTP {status}.")
            items = rows if isinstance(rows, list) else []
            q = str(args.get("query") or "").strip().lower()
            if q:
                items = [
                    r for r in items
                    if isinstance(r, dict)
                    and (q in str(r.get("nazev") or "").lower() or q in str(r.get("ico") or "").lower())
                ]
            limit = min(max(int(args.get("limit", 30)), 1), 50)
            return [
                {
                    "id": r.get("id"),
                    "nazev": r.get("nazev"),
                    "typ": r.get("typ"),
                    "ico": r.get("ico"),
                    "pocet_objektu": r.get("pocet_objektu"),
                    "pocet_spisu": r.get("pocet_spisu"),
                }
                for r in items[:limit]
                if isinstance(r, dict)
            ]

        if action == "propose_spis_vazba":
            validate_only = self._parse_validate_only(args)
            case_id = self._validate_case_id_format(args.get("case_id"))
            reason = str(args.get("reason") or "").strip()
            if len(reason) < 5 or len(reason) > 500:
                raise ValidationError("Pole 'reason' musí mít délku 5–500 znaků.")
            vazba: dict[str, str] = {}
            for fld in ("klient_id", "objekt_id", "zarizeni_id"):
                if args.get(fld):
                    vazba[fld] = self._validate_uuid(args[fld], fld)
            if not vazba:
                raise ValidationError("Je nutné zadat alespoň jedno z polí: klient_id, objekt_id, zarizeni_id.")
            karta = self._require_existing_case(case_id)
            proposal = {
                "target": "erp_spisy",
                "operation": "PUT /api/spisy/{case_id}/vazba",
                "case_id": case_id,
                "case_name": karta.get("nazev"),
                "vazba": vazba,
                "reason": reason,
            }
            return self._finalize_proposal(
                pid,
                office,
                validate_only,
                title=f"ERP Spis {case_id} · Návrh změny vazby ({pid})",
                summary=f"Agent {pid} (kancelář {office}) navrhuje upravit hierarchickou vazbu spisu {case_id}: {reason}",
                proposal=proposal,
            )

        if action == "propose_stream_note":
            validate_only = self._parse_validate_only(args)
            case_id = self._validate_case_id_format(args.get("case_id"))
            zdroj = str(args.get("zdroj") or "").strip().lower()
            if zdroj not in VALID_STREAM_SOURCES:
                raise ValidationError(
                    f"Neplatný zdroj 360° streamu '{zdroj}' (povolené: {', '.join(sorted(VALID_STREAM_SOURCES))})."
                )
            titulek = str(args.get("titulek") or "").strip()
            if len(titulek) < 3 or len(titulek) > 180:
                raise ValidationError("Pole 'titulek' musí mít délku 3–180 znaků.")
            detail = str(args.get("detail") or "").strip()[:1000]
            odkaz = str(args.get("odkaz") or "").strip()
            if odkaz and not (odkaz.startswith("/") or odkaz.startswith("https://")):
                raise ValidationError("Pole 'odkaz' musí být relativní cesta (/...) nebo https:// URL.")
            karta = self._require_existing_case(case_id)
            proposal = {
                "target": "erp_spisy",
                "operation": "POST /api/spisy/{case_id}/stream",
                "case_id": case_id,
                "case_name": karta.get("nazev"),
                "zdroj": zdroj,
                "titulek": titulek,
                "detail": detail,
                "odkaz": odkaz or None,
            }
            return self._finalize_proposal(
                pid,
                office,
                validate_only,
                title=f"ERP Spis {case_id} · Návrh zápisu do 360° streamu ({pid})",
                summary=f"Agent {pid} navrhuje přidat událost [{zdroj}] '{titulek}' do 360° streamu spisu {case_id}.",
                proposal=proposal,
            )

        raise ValueError(f"Spisy nepodporují akci '{action}'.")

    # --- 13. LHŮTNÍK (/lhutnik/ + /api/kpi + /api/hledat) ---
    def handle_lhutnik(self, action: str, args: dict, pid: str, office: str):
        is_exec = "1" if office == "11" else "0"
        if action == "search_deadlines":
            query = str(args.get("query") or "").strip()[:120]
            limit = min(max(int(args.get("limit", 20)), 1), 50)
            qs = urllib.parse.urlencode({"q": query or "POL", "offices": office, "exec": is_exec, "limit": str(limit)})
            status, data = self._metadata_get(f"/api/hledat?{qs}")
            if status >= 400 or not isinstance(data, dict):
                raise RuntimeError(f"/api/hledat vrátilo HTTP {status}.")
            hits = [
                {
                    "id": h.get("zdroj_id"),
                    "titulek": h.get("titulek"),
                    "podtitulek": h.get("podtitulek"),
                    "odkaz": h.get("odkaz"),
                    "druh": h.get("druh"),
                }
                for h in (data.get("vysledky") or [])
                if isinstance(h, dict) and h.get("druh") in ("termin", "spis")
            ]
            return {
                "step": "1_compact_ids",
                "query": query or "POL",
                "returned": len(hits[:limit]),
                "items": hits[:limit],
            }

        if action == "get_kpi":
            qs = urllib.parse.urlencode({"offices": office, "exec": is_exec})
            status, data = self._metadata_get(f"/api/kpi?{qs}")
            if status == 403:
                raise PermissionError(
                    str(data.get("error")) if isinstance(data, dict) and data.get("error") else "KPI vyžaduje kancelář 11/14/16."
                )
            if status >= 400:
                raise RuntimeError(f"/api/kpi vrátilo HTTP {status}.")
            return data

        if action == "list_exams":
            # GDPR Clean Room přehled zkoušek a platností (bez osobních údajů)
            status, data = self._metadata_get("/api/zkousky")
            if status >= 400:
                raise RuntimeError(f"/api/zkousky vrátilo HTTP {status}.")
            return data

        if action == "list_instruments":
            # Přehled měřidel se semafory kalibrací a odkazy na Paperless kalibrační listy
            params: dict[str, str] = {}
            if args.get("stav"):
                params["stav"] = str(args["stav"]).strip()[:40]
            if args.get("semafor"):
                params["semafor"] = str(args["semafor"]).strip()[:40]
            if args.get("query"):
                params["q"] = str(args["query"]).strip()[:120]
            qs = f"?{urllib.parse.urlencode(params)}" if params else ""
            status, data = self._metadata_get(f"/api/meridla{qs}")
            if status >= 400:
                raise RuntimeError(f"/api/meridla vrátilo HTTP {status}.")
            return data

        if action == "revision_instrument_header":
            # Automaticky předvyplněná hlavička měřidel pro revizní zprávu spisu
            case_id = self._validate_case_id_format(args.get("case_id") or args.get("spis"))
            path = f"/api/revize/{urllib.parse.quote(case_id, safe='')}/hlavicka-meridel"
            status, data = self._metadata_get(path)
            if status == 404:
                raise ValidationError(f"Spis '{case_id}' v /spisy neexistuje.")
            if status >= 400:
                raise RuntimeError(f"{path} vrátilo HTTP {status}.")
            return data

        if action == "propose_deadline_alert":
            validate_only = self._parse_validate_only(args)
            case_id = self._validate_case_id_format(args.get("case_id"))
            datum_do = str(args.get("datum_do") or "").strip()
            try:
                parsed_date = date.fromisoformat(datum_do)
            except ValueError as exc:
                raise ValidationError(f"Neplatné datum 'datum_do' ('{datum_do}', očekáváno YYYY-MM-DD).") from exc
            poznamka = str(args.get("poznamka") or "").strip()
            if len(poznamka) < 5 or len(poznamka) > 500:
                raise ValidationError("Pole 'poznamka' musí mít délku 5–500 znaků.")
            karta = self._require_existing_case(case_id)
            proposal = {
                "target": "erp_lhutnik",
                "operation": "PROPOSE_DEADLINE_ALERT",
                "case_id": case_id,
                "case_name": karta.get("nazev"),
                "datum_do": parsed_date.isoformat(),
                "poznamka": poznamka,
            }
            return self._finalize_proposal(
                pid,
                office,
                validate_only,
                title=f"Lhůtník {case_id} · Návrh termínu {parsed_date.isoformat()} ({pid})",
                summary=f"Agent {pid} navrhuje zapsat/upozornit na termín {parsed_date.isoformat()} u spisu {case_id}: {poznamka}",
                proposal=proposal,
            )

        raise ValueError(f"Lhůtník nepodporuje akci '{action}'.")

    # --- 14. ELEKTRO WMS (Sklad MAIN-101 přes MedusaJS Admin API + Decisions gate) ---
    def handle_wms(self, action: str, args: dict, pid: str, office: str):
        base = "http://10.239.31.1:18450/admin"
        hdrs = self._medusa_headers()

        if action == "list_warehouses":
            res = http_json(f"{base}/stock-locations?limit=20", headers=hdrs, timeout=25)
            locs = res.get("stock_locations", []) if isinstance(res, dict) else []
            return [
                {
                    "id": loc.get("id"),
                    "name": loc.get("name"),
                    "warehouse_code": "MAIN-101" if "MAIN-101" in str(loc.get("name") or "").upper() else loc.get("name"),
                    "city": (loc.get("address") or {}).get("city") if isinstance(loc.get("address"), dict) else None,
                }
                for loc in locs
            ]

        if action == "search_stock_ids":
            # Dvoukrokové vyhledávání skladu MAIN-101 (krok 1: kompaktní ID/SKU)
            limit = min(max(int(args.get("limit", 20)), 1), 50)
            q = str(args.get("query") or "").strip()
            params: dict[str, str] = {"limit": str(limit)}
            if q:
                params["q"] = q[:120]
            qs = urllib.parse.urlencode(params)
            res = http_json(f"{base}/inventory-items?{qs}", headers=hdrs, timeout=25)
            items = res.get("inventory_items", []) if isinstance(res, dict) else []
            compact = [
                {
                    "id": it.get("id"),
                    "sku": it.get("sku"),
                    "title": it.get("title"),
                    "warehouse": "MAIN-101",
                }
                for it in items[:limit]
                if isinstance(it, dict)
            ]
            return {
                "step": "1_compact_ids",
                "warehouse": "MAIN-101",
                "total_matched": res.get("count", len(compact)) if isinstance(res, dict) else len(compact),
                "returned": len(compact),
                "items": compact,
                "next_step_hint": "Pro stavy a rezervace zavolej wms.get_stock_detail(item_id).",
            }

        if action == "get_stock_detail":
            item_id = str(args.get("item_id") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9_-]{4,80}", item_id):
                raise ValidationError(f"Neplatný identifikátor skladové položky 'item_id': {item_id}")
            res = http_json(f"{base}/inventory-items/{urllib.parse.quote(item_id, safe='')}", headers=hdrs, timeout=25)
            item = res.get("inventory_item", res) if isinstance(res, dict) else {}
            levels = item.get("location_levels") or []
            return {
                "step": "2_detail",
                "warehouse": "MAIN-101",
                "id": item.get("id"),
                "sku": item.get("sku"),
                "title": item.get("title"),
                "description": item.get("description"),
                "requires_shipping": item.get("requires_shipping"),
                "location_levels": [
                    {
                        "location_id": lv.get("location_id"),
                        "stocked_quantity": lv.get("stocked_quantity"),
                        "reserved_quantity": lv.get("reserved_quantity"),
                        "available_quantity": lv.get("available_quantity"),
                    }
                    for lv in levels
                    if isinstance(lv, dict)
                ],
            }

        if action == "propose_stock_issue":
            validate_only = self._parse_validate_only(args)
            case_id = self._validate_case_id_format(args.get("case_id"))
            sku = str(args.get("sku") or "").strip()
            if not SKU_RE.fullmatch(sku):
                raise ValidationError(f"Neplatný kód SKU '{sku}' (povoleno 2–64 znaků [A-Za-z0-9._-]).")
            raw_qty = args.get("quantity")
            if isinstance(raw_qty, bool) or not isinstance(raw_qty, (int, float)):
                raise ValidationError("Pole 'quantity' musí být kladné číslo.")
            qty = float(raw_qty)
            if not math.isfinite(qty) or qty <= 0 or qty > 100000:
                raise ValidationError("Pole 'quantity' musí být v intervalu (0, 100000].")
            unit = str(args.get("unit") or "ks").strip().lower()
            if unit not in VALID_WMS_UNITS:
                raise ValidationError(f"Neplatná jednotka '{unit}' (povolené: {', '.join(sorted(VALID_WMS_UNITS))}).")
            warehouse = str(args.get("warehouse") or "MAIN-101").strip().upper()
            if warehouse != "MAIN-101":
                raise ValidationError(f"Nepovolený sklad '{warehouse}' (jediný centrální sklad je MAIN-101).")
            reason = str(args.get("reason") or "").strip()
            if len(reason) < 5 or len(reason) > 500:
                raise ValidationError("Pole 'reason' musí mít délku 5–500 znaků.")
            karta = self._require_existing_case(case_id)
            proposal = {
                "target": "elektro_wms",
                "operation": "PROPOSE_STOCK_ISSUE",
                "warehouse": warehouse,
                "case_id": case_id,
                "case_name": karta.get("nazev"),
                "sku": sku,
                "quantity": int(qty) if qty.is_integer() else qty,
                "unit": unit,
                "reason": reason,
            }
            return self._finalize_proposal(
                pid,
                office,
                validate_only,
                title=f"WMS MAIN-101 · Návrh výdeje {proposal['quantity']} {unit} {sku} pro {case_id} ({pid})",
                summary=f"Agent {pid} navrhuje výdej materiálu {sku} ({proposal['quantity']} {unit}) ze skladu MAIN-101 na zakázku {case_id}: {reason}",
                proposal=proposal,
            )

        raise ValueError(f"WMS nepodporuje akci '{action}'.")

    # --- 15. SDÍLENÁ COALA PAMĚŤ (izolovaný kontejner `memory` s RBAC na úrovni DB) ---
    def handle_memory(self, action: str, args: dict, pid: str, office: str):
        base = os.environ.get("POLARITA_MEMORY_URL", "http://10.239.32.30:8710").rstrip("/")
        tok_path = Path(os.environ.get("POLARITA_MEMORY_TOKEN_FILE", "/run/polarita-memory/api-token"))
        if not tok_path.is_file():
            raise RuntimeError("Chybí paměťový token v /run/polarita-memory/api-token.")
        tok = tok_path.read_text(encoding="utf-8").strip()
        hdrs = {"X-Memory-Token": tok}

        def _mem_call(endpoint: str, body: dict):
            res = http_json(f"{base}{endpoint}", method="POST", headers=hdrs, body=body, timeout=10)
            if not isinstance(res, dict) or not res.get("ok"):
                raise RuntimeError(str((res or {}).get("error") or "Paměťová služba odmítla požadavek."))
            return res

        # RBAC identita je VŽDY odvozena deterministicky ze serveru (nikdy z LLM argumentů).
        if action in ("recent_episodes", "search_episodes"):
            query = str(args.get("query") or "").strip()[:160]
            if action == "search_episodes" and not query:
                raise ValidationError("Akce search_episodes vyžaduje parametr 'query'.")
            hours = min(max(int(args.get("hours") or 168), 1), 2160)
            limit = min(max(int(args.get("limit") or 12), 1), 30)
            payload = {
                "actor_id": pid,
                "actor_office": office,
                "query": query,
                "hours": hours,
                "limit": limit,
            }
            if args.get("source_type"):
                payload["source_type"] = str(args["source_type"]).strip()
            if args.get("office_scope"):
                payload["office_scope"] = str(args["office_scope"]).strip()
            return _mem_call("/episodes/query", payload)

        if action == "search_facts":
            query = str(args.get("query") or "").strip()[:160]
            limit = min(max(int(args.get("limit") or 12), 1), 30)
            payload = {
                "actor_id": pid,
                "actor_office": office,
                "query": query,
                "limit": limit,
            }
            if args.get("as_of"):
                payload["as_of"] = str(args["as_of"]).strip()[:64]
            if args.get("office_scope"):
                payload["office_scope"] = str(args["office_scope"]).strip()
            return _mem_call("/facts/query", payload)

        if action == "record_fact":
            subject = str(args.get("subject") or "").strip()
            predicate = str(args.get("predicate") or "").strip()
            object_value = str(args.get("object_value") or "").strip()
            if not subject or not predicate or not object_value:
                raise ValidationError("Akce record_fact vyžaduje subject, predicate a object_value.")
            scope = str(args.get("office_scope") or office).strip()
            return _mem_call(
                "/facts/upsert",
                {
                    "actor_id": pid,
                    "actor_office": office,
                    "trust_tier": "TRUST_INTERNAL_AGENT",
                    "office_scope": scope,
                    "subject": subject[:200],
                    "predicate": predicate[:120],
                    "object_value": object_value[:2000],
                    "provenance_source": f"brana_mcp:{pid}",
                },
            )

        raise ValueError(f"Paměť nepodporuje akci '{action}'.")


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
    sys.stderr.write(f"[polarita-agent-brana] Aktivní na {SOCK_PATH} ({len(APP_READ_ACTIONS)} firemních aplikací + RBAC/Decisions)\n")
    sys.stderr.flush()
    server.serve_forever()


if __name__ == "__main__":
    main()
