#!/usr/bin/env python3
"""Izolovaná mikroslužba firemní kognitivní paměti (CoALA: Epizodická + Bi-temporální sémantická + Audit).

Architektura je zcela generická (připravená pro oddělenou univerzální platformu „kontejner = kancelář“):
- Veškeré parametry jsou čteny z proměnných prostředí a z `/run/memory-service/` (tmpfs z OpenBao).
- Autorizace (`actor_office`) a ochrana proti memory poisoningu se vynucují deterministicky mimo LLM.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import threading
from typing import Any, Protocol


DEFAULT_LISTEN_HOST = os.environ.get("MEMORY_LISTEN_HOST", "0.0.0.0")
DEFAULT_LISTEN_PORT = int(os.environ.get("MEMORY_LISTEN_PORT", "8710"))
DEFAULT_PG_HOST = os.environ.get("MEMORY_PG_HOST", "10.239.33.12")
DEFAULT_PG_PORT = int(os.environ.get("MEMORY_PG_PORT", "5432"))
DEFAULT_PG_DB = os.environ.get("MEMORY_PG_DB", "db_memory")
DEFAULT_PG_USER = os.environ.get("MEMORY_PG_USER", "memory_svc")
DEFAULT_PG_SSLMODE = os.environ.get("MEMORY_PG_SSLMODE", "require")
DEFAULT_TOKEN_FILE = os.environ.get("MEMORY_TOKEN_FILE", "/run/memory-service/api-token")
DEFAULT_DB_PASS_FILE = os.environ.get("MEMORY_DB_PASS_FILE", "/run/memory-service/db-password")
ALLOWED_CLIENT_IPS: set[str] = {
    x.strip()
    for x in os.environ.get("MEMORY_ALLOWED_CLIENT_IPS", "127.0.0.1,10.239.32.1").split(",")
    if x.strip()
}

PRIVILEGED_OFFICES: set[str] = {
    x.strip()
    for x in os.environ.get("MEMORY_PRIVILEGED_OFFICES", "11,16,17").split(",")
    if x.strip()
}
GLOBAL_WRITER_OFFICES: set[str] = {
    x.strip()
    for x in os.environ.get("MEMORY_GLOBAL_WRITER_OFFICES", "11,17").split(",")
    if x.strip()
}
ALLOWED_OFFICES: set[str] = {"11", "12", "13", "14", "15", "16", "17", "18"}
ALLOWED_SOURCE_TYPES: set[str] = {
    "voice_call",
    "voice_callback",
    "paperclip_issue",
    "decision",
    "system",
}
ALLOWED_TRUST_TIERS: set[str] = {
    "TRUST_OWNER_VOICE",
    "TRUST_INTERNAL_AGENT",
    "TRUST_UNTRUSTED",
}


class MemoryPolicyError(PermissionError):
    """Porušení přístupové politiky nebo ochrany proti otravě paměti (HTTP 403)."""


class MemoryBackend(Protocol):
    def upsert_episode(self, payload: dict[str, Any]) -> dict[str, Any]: ...
    def query_episodes(
        self,
        *,
        actor_id: str,
        actor_office: str,
        query: str,
        source_type: str | None,
        office_filter: str | None,
        hours: int,
        limit: int,
    ) -> list[dict[str, Any]]: ...
    def upsert_fact(self, payload: dict[str, Any]) -> dict[str, Any]: ...
    def query_facts(
        self,
        *,
        actor_id: str,
        actor_office: str,
        query: str,
        office_filter: str | None,
        as_of: str | None,
        limit: int,
    ) -> list[dict[str, Any]]: ...
    def write_audit(
        self, *, actor_id: str, actor_office: str, action: str, allowed: bool, reason: str
    ) -> None: ...


def validate_episode_upsert(payload: dict[str, Any]) -> dict[str, Any]:
    source_type = str(payload.get("source_type") or "").strip()
    if source_type not in ALLOWED_SOURCE_TYPES:
        raise ValueError(f"Nepovolený source_type: {source_type}")
    source_ref = str(payload.get("source_ref") or "").strip()[:160]
    if not source_ref:
        raise ValueError("Chybí source_ref.")
    actor_id = str(payload.get("actor_id") or "").strip()[:64]
    if not actor_id:
        raise ValueError("Chybí actor_id.")
    trust_tier = str(payload.get("caller_trust_tier") or "TRUST_UNTRUSTED").strip()
    if trust_tier not in ALLOWED_TRUST_TIERS:
        raise ValueError(f"Nepovolený caller_trust_tier: {trust_tier}")
    office_scope = str(payload.get("office_scope") or "").strip()
    if office_scope not in ALLOWED_OFFICES and office_scope != "global":
        raise ValueError(f"Nepovolený office_scope: {office_scope}")
    title = str(payload.get("title") or "").strip()[:280]
    summary = str(payload.get("summary") or "").strip()[:4000]
    if not title or not summary:
        raise ValueError("Chybí title nebo summary epizody.")
    linked_issue_id = str(payload.get("linked_issue_id") or "").strip()[:64] or None
    occurred_at = str(payload.get("occurred_at") or "").strip() or None
    expires_at = str(payload.get("expires_at") or "").strip() or None
    extra = payload.get("payload_json")
    if not isinstance(extra, dict):
        extra = {}
    return {
        "source_type": source_type,
        "source_ref": source_ref,
        "actor_id": actor_id,
        "caller_trust_tier": trust_tier,
        "office_scope": office_scope,
        "title": title,
        "summary": summary,
        "payload_json": extra,
        "linked_issue_id": linked_issue_id,
        "occurred_at": occurred_at,
        "expires_at": expires_at,
    }


def validate_fact_upsert(payload: dict[str, Any]) -> dict[str, Any]:
    actor_id = str(payload.get("actor_id") or "").strip()[:64]
    actor_office = str(payload.get("actor_office") or "").strip()
    if not actor_id or actor_office not in ALLOWED_OFFICES:
        raise ValueError("Chybí platné actor_id nebo actor_office.")
    trust_tier = str(payload.get("trust_tier") or "").strip()
    if trust_tier == "TRUST_UNTRUSTED":
        raise MemoryPolicyError("Nedůvěryhodný externí vstup nesmí zapisovat do sémantické paměti.")
    if trust_tier not in ALLOWED_TRUST_TIERS:
        raise ValueError(f"Nepovolený trust_tier: {trust_tier}")
    office_scope = str(payload.get("office_scope") or actor_office).strip()
    if office_scope not in ALLOWED_OFFICES and office_scope != "global":
        raise ValueError(f"Nepovolený office_scope: {office_scope}")
    if office_scope == "global" and actor_office not in GLOBAL_WRITER_OFFICES:
        raise MemoryPolicyError("Pouze oprávněné řídicí/IT kanceláře mohou zapisovat globální fakta.")
    if office_scope != "global" and office_scope != actor_office and actor_office not in GLOBAL_WRITER_OFFICES:
        raise MemoryPolicyError("Nelze zapisovat fakta do cizí kanceláře.")
    subject = str(payload.get("subject") or "").strip()[:200]
    predicate = str(payload.get("predicate") or "").strip()[:120]
    object_value = str(payload.get("object_value") or "").strip()[:2000]
    provenance_source = str(payload.get("provenance_source") or "agent").strip()[:120]
    if not subject or not predicate or not object_value:
        raise ValueError("Chybí subject, predicate nebo object_value.")
    return {
        "actor_id": actor_id,
        "actor_office": actor_office,
        "trust_tier": trust_tier,
        "office_scope": office_scope,
        "subject": subject,
        "predicate": predicate,
        "object_value": object_value,
        "provenance_source": provenance_source,
        "provenance_actor": actor_id,
    }


def enforce_episode_query_policy(
    *, actor_office: str, source_type: str | None, office_filter: str | None
) -> None:
    if actor_office not in ALLOWED_OFFICES:
        raise MemoryPolicyError(f"Neznámá kancelář: {actor_office}")
    if actor_office in PRIVILEGED_OFFICES:
        return
    if source_type == "voice_call":
        raise MemoryPolicyError("Kancelář nemá oprávnění číst surové telefonní epizody.")
    if office_filter and office_filter not in (actor_office, "global"):
        raise MemoryPolicyError("Kancelář nesmí číst epizody cizího oddělení.")


def enforce_fact_query_policy(*, actor_office: str, office_filter: str | None) -> None:
    if actor_office not in ALLOWED_OFFICES:
        raise MemoryPolicyError(f"Neznámá kancelář: {actor_office}")
    if actor_office in PRIVILEGED_OFFICES:
        return
    if office_filter and office_filter not in (actor_office, "global"):
        raise MemoryPolicyError("Kancelář nesmí číst fakta cizího oddělení.")


class PostgresMemoryBackend:
    """Produkční PostgreSQL backend s podporou CoALA epizod, bi-temporálních faktů a auditu."""

    def __init__(self, *, host: str, port: int, dbname: str, user: str, password: str, sslmode: str) -> None:
        self._conn_kwargs = {
            "host": host,
            "port": port,
            "dbname": dbname,
            "user": user,
            "password": password,
            "sslmode": sslmode,
            "connect_timeout": 5,
        }

    def _connect(self):
        import psycopg2  # type: ignore
        return psycopg2.connect(**self._conn_kwargs)

    def write_audit(
        self, *, actor_id: str, actor_office: str, action: str, allowed: bool, reason: str
    ) -> None:
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO memory_audit_log (actor_id, office_scope, action, allowed, reason) "
                        "VALUES (%s, %s, %s, %s, %s)",
                        (actor_id[:64], actor_office[:32], action[:64], bool(allowed), reason[:500]),
                    )
        except Exception:
            pass

    def upsert_episode(self, payload: dict[str, Any]) -> dict[str, Any]:
        ep = validate_episode_upsert(payload)
        sql = """
        INSERT INTO memory_episodes (
            source_type, source_ref, actor_id, caller_trust_tier, office_scope,
            title, summary, payload_json, linked_issue_id, occurred_at, expires_at
        ) VALUES (
            %(source_type)s, %(source_ref)s, %(actor_id)s, %(caller_trust_tier)s, %(office_scope)s,
            %(title)s, %(summary)s, %(payload_json)s::jsonb, %(linked_issue_id)s,
            COALESCE(%(occurred_at)s::timestamptz, now()), %(expires_at)s::timestamptz
        )
        ON CONFLICT (source_type, source_ref) DO UPDATE SET
            actor_id = EXCLUDED.actor_id,
            caller_trust_tier = EXCLUDED.caller_trust_tier,
            office_scope = EXCLUDED.office_scope,
            title = EXCLUDED.title,
            summary = EXCLUDED.summary,
            payload_json = EXCLUDED.payload_json,
            linked_issue_id = COALESCE(EXCLUDED.linked_issue_id, memory_episodes.linked_issue_id),
            updated_at = now()
        RETURNING id::text, occurred_at;
        """
        params = {**ep, "payload_json": json.dumps(ep["payload_json"], ensure_ascii=False)}
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                row = cur.fetchone()
        return {"id": row[0], "occurred_at": row[1].isoformat(), **ep}

    def query_episodes(
        self,
        *,
        actor_id: str,
        actor_office: str,
        query: str,
        source_type: str | None,
        office_filter: str | None,
        hours: int,
        limit: int,
    ) -> list[dict[str, Any]]:
        enforce_episode_query_policy(actor_office=actor_office, source_type=source_type, office_filter=office_filter)
        clauses = ["(expires_at IS NULL OR expires_at > now())"]
        params: list[Any] = []
        if hours > 0:
            clauses.append("occurred_at >= now() - (%s || ' hours')::interval")
            params.append(int(hours))
        if actor_office not in PRIVILEGED_OFFICES:
            clauses.append("office_scope IN (%s, 'global')")
            params.append(actor_office)
            clauses.append("source_type <> 'voice_call'")
        elif office_filter:
            clauses.append("office_scope = %s")
            params.append(office_filter)
        if source_type:
            clauses.append("source_type = %s")
            params.append(source_type)
        q = query.strip()
        if q:
            like = f"%{q}%"
            clauses.append("(title ILIKE %s OR summary ILIKE %s OR COALESCE(linked_issue_id, '') ILIKE %s)")
            params.extend([like, like, like])
        sql = (
            "SELECT id::text, source_type, source_ref, actor_id, caller_trust_tier, office_scope, "
            "title, summary, payload_json, linked_issue_id, occurred_at "
            f"FROM memory_episodes WHERE {' AND '.join(clauses)} "
            "ORDER BY occurred_at DESC LIMIT %s;"
        )
        params.append(max(1, min(int(limit), 50)))
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                rows = cur.fetchall()
        return [
            {
                "id": r[0],
                "source_type": r[1],
                "source_ref": r[2],
                "actor_id": r[3],
                "caller_trust_tier": r[4],
                "office_scope": r[5],
                "title": r[6],
                "summary": r[7],
                "payload_json": r[8],
                "linked_issue_id": r[9],
                "occurred_at": r[10].isoformat() if r[10] else None,
            }
            for r in rows
        ]

    def upsert_fact(self, payload: dict[str, Any]) -> dict[str, Any]:
        fact = validate_fact_upsert(payload)
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO memory_facts "
                    "(subject, predicate, object_value, office_scope, trust_tier, provenance_source, provenance_actor) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id::text, valid_from;",
                    (
                        fact["subject"],
                        fact["predicate"],
                        fact["object_value"],
                        fact["office_scope"],
                        fact["trust_tier"],
                        fact["provenance_source"],
                        fact["provenance_actor"],
                    ),
                )
                new_id, valid_from = cur.fetchone()
                cur.execute(
                    "UPDATE memory_facts SET valid_to = now(), superseded_by = %s::uuid "
                    "WHERE subject = %s AND predicate = %s AND office_scope = %s "
                    "AND valid_to IS NULL AND id <> %s::uuid;",
                    (new_id, fact["subject"], fact["predicate"], fact["office_scope"], new_id),
                )
                superseded = cur.rowcount
        return {"id": new_id, "valid_from": valid_from.isoformat(), "superseded_count": superseded, **fact}

    def query_facts(
        self,
        *,
        actor_id: str,
        actor_office: str,
        query: str,
        office_filter: str | None,
        as_of: str | None,
        limit: int,
    ) -> list[dict[str, Any]]:
        enforce_fact_query_policy(actor_office=actor_office, office_filter=office_filter)
        clauses: list[str] = []
        params: list[Any] = []
        if as_of:
            clauses.append("valid_from <= %s::timestamptz AND (valid_to IS NULL OR valid_to > %s::timestamptz)")
            params.extend([as_of, as_of])
        else:
            clauses.append("valid_to IS NULL")
        if actor_office not in PRIVILEGED_OFFICES:
            clauses.append("office_scope IN (%s, 'global')")
            params.append(actor_office)
        elif office_filter:
            clauses.append("office_scope = %s")
            params.append(office_filter)
        q = query.strip()
        if q:
            like = f"%{q}%"
            clauses.append("(subject ILIKE %s OR predicate ILIKE %s OR object_value ILIKE %s)")
            params.extend([like, like, like])
        sql = (
            "SELECT id::text, subject, predicate, object_value, office_scope, trust_tier, "
            "provenance_source, provenance_actor, valid_from, valid_to "
            f"FROM memory_facts WHERE {' AND '.join(clauses)} "
            "ORDER BY valid_from DESC LIMIT %s;"
        )
        params.append(max(1, min(int(limit), 50)))
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                rows = cur.fetchall()
        return [
            {
                "id": r[0],
                "subject": r[1],
                "predicate": r[2],
                "object_value": r[3],
                "office_scope": r[4],
                "trust_tier": r[5],
                "provenance_source": r[6],
                "provenance_actor": r[7],
                "valid_from": r[8].isoformat() if r[8] else None,
                "valid_to": r[9].isoformat() if r[9] else None,
            }
            for r in rows
        ]


class InMemoryMemoryBackend:
    """In-memory implementace pro deterministické unit testy (shodná CoALA & RBAC pravidla)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.episodes: dict[tuple[str, str], dict[str, Any]] = {}
        self.facts: list[dict[str, Any]] = []
        self.audit: list[dict[str, Any]] = []
        self._seq = 0

    def _next_id(self) -> str:
        self._seq += 1
        return f"00000000-0000-4000-8000-{self._seq:012d}"

    def write_audit(
        self, *, actor_id: str, actor_office: str, action: str, allowed: bool, reason: str
    ) -> None:
        with self._lock:
            self.audit.append(
                {
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "actor_id": actor_id,
                    "office_scope": actor_office,
                    "action": action,
                    "allowed": bool(allowed),
                    "reason": reason,
                }
            )

    def upsert_episode(self, payload: dict[str, Any]) -> dict[str, Any]:
        ep = validate_episode_upsert(payload)
        now_iso = ep["occurred_at"] or datetime.now(timezone.utc).isoformat()
        with self._lock:
            key = (ep["source_type"], ep["source_ref"])
            prev = self.episodes.get(key)
            ep_id = prev["id"] if prev else self._next_id()
            rec = {"id": ep_id, "occurred_at": now_iso, **ep}
            if prev and not rec["linked_issue_id"]:
                rec["linked_issue_id"] = prev.get("linked_issue_id")
            self.episodes[key] = rec
            return dict(rec)

    def query_episodes(
        self,
        *,
        actor_id: str,
        actor_office: str,
        query: str,
        source_type: str | None,
        office_filter: str | None,
        hours: int,
        limit: int,
    ) -> list[dict[str, Any]]:
        enforce_episode_query_policy(actor_office=actor_office, source_type=source_type, office_filter=office_filter)
        q = query.strip().lower()
        with self._lock:
            items = list(self.episodes.values())
        out = []
        for item in sorted(items, key=lambda x: x["occurred_at"], reverse=True):
            if actor_office not in PRIVILEGED_OFFICES:
                if item["office_scope"] not in (actor_office, "global"):
                    continue
                if item["source_type"] == "voice_call":
                    continue
            elif office_filter and item["office_scope"] != office_filter:
                continue
            if source_type and item["source_type"] != source_type:
                continue
            if q and q not in (
                f"{item['title']} {item['summary']} {item.get('linked_issue_id') or ''}".lower()
            ):
                continue
            out.append(item)
            if len(out) >= limit:
                break
        return out

    def upsert_fact(self, payload: dict[str, Any]) -> dict[str, Any]:
        fact = validate_fact_upsert(payload)
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            new_id = self._next_id()
            superseded = 0
            for prev in self.facts:
                if (
                    prev["valid_to"] is None
                    and prev["subject"] == fact["subject"]
                    and prev["predicate"] == fact["predicate"]
                    and prev["office_scope"] == fact["office_scope"]
                ):
                    prev["valid_to"] = now_iso
                    prev["superseded_by"] = new_id
                    superseded += 1
            rec = {
                "id": new_id,
                "valid_from": now_iso,
                "valid_to": None,
                "superseded_by": None,
                **fact,
            }
            self.facts.append(rec)
            return {**rec, "superseded_count": superseded}

    def query_facts(
        self,
        *,
        actor_id: str,
        actor_office: str,
        query: str,
        office_filter: str | None,
        as_of: str | None,
        limit: int,
    ) -> list[dict[str, Any]]:
        enforce_fact_query_policy(actor_office=actor_office, office_filter=office_filter)
        q = query.strip().lower()
        with self._lock:
            items = list(self.facts)
        out = []
        for item in reversed(items):
            if as_of is None:
                if item["valid_to"] is not None:
                    continue
            else:
                if not (item["valid_from"] <= as_of and (item["valid_to"] is None or item["valid_to"] > as_of)):
                    continue
            if actor_office not in PRIVILEGED_OFFICES:
                if item["office_scope"] not in (actor_office, "global"):
                    continue
            elif office_filter and item["office_scope"] != office_filter:
                continue
            if q and q not in f"{item['subject']} {item['predicate']} {item['object_value']}".lower():
                continue
            out.append(item)
            if len(out) >= limit:
                break
        return out


def handle_memory_request(
    backend: MemoryBackend, path: str, data: dict[str, Any]
) -> tuple[int, dict[str, Any]]:
    actor_id = str(data.get("actor_id") or "system")
    actor_office = str(data.get("actor_office") or data.get("office_scope") or "")
    try:
        if path == "/episodes/upsert":
            res = backend.upsert_episode(data)
            backend.write_audit(actor_id=actor_id, actor_office=actor_office, action=path, allowed=True, reason="ok")
            return 200, {"ok": True, "episode": res}
        if path == "/episodes/query":
            items = backend.query_episodes(
                actor_id=actor_id,
                actor_office=str(data.get("actor_office") or ""),
                query=str(data.get("query") or ""),
                source_type=(str(data["source_type"]).strip() if data.get("source_type") else None),
                office_filter=(str(data["office_scope"]).strip() if data.get("office_scope") else None),
                hours=int(data.get("hours") or 168),
                limit=int(data.get("limit") or 15),
            )
            backend.write_audit(actor_id=actor_id, actor_office=actor_office, action=path, allowed=True, reason=f"rows={len(items)}")
            return 200, {"ok": True, "items": items}
        if path == "/facts/upsert":
            res = backend.upsert_fact(data)
            backend.write_audit(actor_id=actor_id, actor_office=actor_office, action=path, allowed=True, reason="ok")
            return 200, {"ok": True, "fact": res}
        if path == "/facts/query":
            items = backend.query_facts(
                actor_id=actor_id,
                actor_office=str(data.get("actor_office") or ""),
                query=str(data.get("query") or ""),
                office_filter=(str(data["office_scope"]).strip() if data.get("office_scope") else None),
                as_of=(str(data["as_of"]).strip() if data.get("as_of") else None),
                limit=int(data.get("limit") or 15),
            )
            backend.write_audit(actor_id=actor_id, actor_office=actor_office, action=path, allowed=True, reason=f"rows={len(items)}")
            return 200, {"ok": True, "items": items}
        return 404, {"ok": False, "error": "not_found"}
    except MemoryPolicyError as exc:
        backend.write_audit(actor_id=actor_id, actor_office=actor_office, action=path, allowed=False, reason=str(exc))
        return 403, {"ok": False, "error": str(exc)}
    except ValueError as exc:
        backend.write_audit(actor_id=actor_id, actor_office=actor_office, action=path, allowed=False, reason=str(exc))
        return 400, {"ok": False, "error": str(exc)}


def make_handler(backend: MemoryBackend, expected_token: str) -> type[BaseHTTPRequestHandler]:
    class MemoryHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            print(f"[memory-svc] {fmt % args}", flush=True)

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _client_allowed(self) -> bool:
            if not ALLOWED_CLIENT_IPS:
                return True
            peer_ip = str((self.client_address or ("", 0))[0] or "").strip()
            return peer_ip in ALLOWED_CLIENT_IPS

        def _check_auth(self) -> bool:
            if not self._client_allowed() or not expected_token:
                return False
            got = (self.headers.get("X-Memory-Token") or "").strip()
            return bool(got) and hmac.compare_digest(got, expected_token)

        def do_GET(self) -> None:
            if not self._client_allowed():
                self._send_json(403, {"ok": False, "error": "client_forbidden"})
                return
            if self.path in ("/health", "/healthz"):
                self._send_json(200, {"status": "ok", "service": "memory-service"})
                return
            self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:
            if not self._check_auth():
                self._send_json(403, {"ok": False, "error": "forbidden"})
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(min(length, 262144)) if length > 0 else b"{}"
                data = json.loads(raw.decode("utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("Payload musí být JSON objekt.")
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
                return
            code, body = handle_memory_request(backend, self.path, data)
            self._send_json(code, body)

    return MemoryHandler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Mikroslužba sdílené kognitivní paměti (CoALA).")
    parser.add_argument("--host", default=DEFAULT_LISTEN_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_LISTEN_PORT)
    parser.add_argument("--token-file", default=DEFAULT_TOKEN_FILE)
    parser.add_argument("--db-pass-file", default=DEFAULT_DB_PASS_FILE)
    args = parser.parse_args(argv)

    token = Path(args.token_file).read_text(encoding="utf-8").strip()
    db_pass = Path(args.db_pass_file).read_text(encoding="utf-8").strip()
    backend = PostgresMemoryBackend(
        host=DEFAULT_PG_HOST,
        port=DEFAULT_PG_PORT,
        dbname=DEFAULT_PG_DB,
        user=DEFAULT_PG_USER,
        password=db_pass,
        sslmode=DEFAULT_PG_SSLMODE,
    )
    srv = ThreadingHTTPServer((args.host, args.port), make_handler(backend, token))
    print(f"memory-service naslouchá na {args.host}:{args.port}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
