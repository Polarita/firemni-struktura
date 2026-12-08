#!/usr/bin/env python3
"""Minutový provozní watchdog Polarita s.r.o. (krok M-03 Master plánu).

Čistý Python 3 (pouze standardní knihovna, bez externích pip balíčků).
Provádí 3 deterministické hlídky a odesílá deduplikované alerty / RESOLVED
hlášení do interního Zulipu (`#17-it-secops`, téma `watchdog`):
  1. `check_stuck_agents`: zaseklé `heartbeat_runs` (`running` > 25 min) a agenti
     ve stavu `paused` / `pausing` bez otevřeného `budget_incidents` (> 15 min).
  2. `check_transcription_queue`: fronta nahrávek v `/var/spool/asterisk/monitor`
     bez přepisu `.txt`/`.json` (> 15 min) nebo soubory `.err` (neexistuje-li
     adresář před nasazením M-04/M-07, vrací čistý stav `ok`).
  3. `check_finops_quota`: otevřené `budget_incidents`, individuální čerpání
     kvóty agenta >= 90 % a celofiremní měsíční útrata >= 80 % ze stropu 470 USD.
"""

from __future__ import annotations

import argparse
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import socket
import ssl
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_CREDS_PATH = Path("/etc/polarita/agent-brana/brana-creds")
DEFAULT_SPOOL_DIR = "/var/spool/asterisk/monitor"
DEFAULT_STATE_PATH = "/var/lib/polarita-watchdog/state.json"
DEFAULT_LOG_PATH = "/var/lib/polarita-watchdog/watchdog.jsonl"
ZULIP_BASE_URL = "http://127.0.0.1:18465/api/v1"
ZULIP_STREAM = "17-it-secops"
ZULIP_TOPIC = "watchdog"
AUDIO_SUFFIXES = {".wav", ".ogg", ".flac"}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_utc_dt(value: Any) -> datetime | None:
    """Normalizuje datetime / ISO-8601 řetězec / epoch timestamp na UTC datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        text = re.sub(r"([+-]\d{2})$", r"\1:00", text)
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    return None


def resolve_creds_path(cli_creds_file: str | None = None) -> Path:
    if cli_creds_file:
        return Path(cli_creds_file)
    env_creds = os.environ.get("POLARITA_WATCHDOG_CREDS")
    if env_creds:
        return Path(env_creds)
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if cred_dir:
        return Path(cred_dir) / "brana-creds"
    return DEFAULT_CREDS_PATH


def load_credentials(creds_path: Path) -> dict[str, Any]:
    if creds_path.is_file():
        raw = creds_path.read_text(encoding="utf-8")
    else:
        cred_enc = creds_path.with_suffix(".cred")
        if not cred_enc.is_file():
            cred_enc = Path("/etc/polarita/agent-brana/brana-creds.cred")
        if cred_enc.is_file():
            import subprocess
            raw = subprocess.check_output(
                ["systemd-creds", "decrypt", "--name=brana-creds", str(cred_enc), "-"],
                text=True,
                timeout=15,
            )
        else:
            raise RuntimeError(f"Chybí soubor tajemství: {creds_path}")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise RuntimeError(f"Neplatný formát JSON v {creds_path}")
    return data


def pg_query_scalar(
    host: str,
    port: int,
    db: str,
    user: str,
    password: str,
    sql: str,
    timeout: float = 5.0,
) -> str | None:
    """Minimální pure-Python TLS + SCRAM-SHA-256 dotaz do PostgreSQL (jen čtení, 0 externích závislostí)."""
    raw_sock = socket.create_connection((host, port), timeout=timeout)
    try:
        raw_sock.sendall(struct.pack("!II", 8, 80877103))
        if raw_sock.recv(1) != b"S":
            raise RuntimeError("PostgreSQL odmítl TLS spojení.")
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        sock = ctx.wrap_socket(raw_sock, server_hostname=host)
    except Exception:
        raw_sock.close()
        raise

    def recv_exact(n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise EOFError("PostgreSQL ukončil spojení.")
            buf.extend(chunk)
        return bytes(buf)

    def read_msg() -> tuple[bytes, bytes]:
        mtype = recv_exact(1)
        (mlen,) = struct.unpack("!I", recv_exact(4))
        return mtype, recv_exact(mlen - 4)

    def send_msg(mtype: bytes, payload: bytes) -> None:
        sock.sendall(mtype + struct.pack("!I", len(payload) + 4) + payload)

    try:
        startup = struct.pack("!I", 196608) + f"user\x00{user}\x00database\x00{db}\x00\x00".encode("utf-8")
        sock.sendall(struct.pack("!I", len(startup) + 4) + startup)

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
        sock.close()


def pg_query_json(creds: dict[str, Any], sql: str, timeout: float = 10.0) -> list[dict[str, Any]]:
    host = creds.get("pg_ro_host")
    pw = creds.get("pg_ro_password")
    if not host or not pw:
        raise RuntimeError("Chybí konfigurace PG připojení (pg_ro_host / pg_ro_password).")
    raw = pg_query_scalar(
        host=str(host),
        port=int(creds.get("pg_ro_port", 5432)),
        db=str(creds.get("pg_ro_db", "db_paperclip")),
        user=str(creds.get("pg_ro_user", "brana_ro")),
        password=str(pw),
        sql=sql,
        timeout=timeout,
    )
    if not raw:
        return []
    parsed = json.loads(raw)
    return parsed if isinstance(parsed, list) else []


def check_stuck_agents(
    rows: list[dict[str, Any]],
    now_utc: datetime | str | int | float,
    max_running_minutes: int = 25,
) -> dict[str, Any]:
    """Hlídka 1: Zaseklé `heartbeat_runs` a nečekaně pozastavení agenti bez `budget_incidents`."""
    now_dt = _parse_utc_dt(now_utc)
    if now_dt is None:
        raise ValueError("Neplatný parametr now_utc.")

    running_limit = timedelta(minutes=max_running_minutes)
    pause_limit = timedelta(minutes=15)
    alerts: list[dict[str, Any]] = []

    for row in rows:
        if not isinstance(row, dict):
            continue
        kind = str(row.get("kind") or "").strip().lower()
        status = str(row.get("status") or row.get("run_status") or "").strip().lower()
        lifecycle = str(row.get("lifecycle_state") or "").strip().lower()
        pid = row.get("agent_pid") or row.get("pid") or row.get("agent_id") or "unknown"
        name = row.get("agent_name") or row.get("name") or ""
        agent_label = f"{pid} ({name})" if name else str(pid)

        is_run_row = kind == "heartbeat_run" or (kind != "agent" and status == "running" and "started_at" in row)
        if is_run_row and status == "running":
            started_at = _parse_utc_dt(row.get("started_at"))
            if started_at is not None:
                age = now_dt - started_at
                if age > running_limit:
                    run_id = row.get("run_id") or row.get("id") or "unknown"
                    age_min = age.total_seconds() / 60.0
                    alerts.append(
                        {
                            "fingerprint": f"stuck-run:{run_id}",
                            "check": "stuck_agents",
                            "severity": "critical",
                            "summary": (
                                f"Zaseklý heartbeat běh agenta {agent_label} "
                                f"ve stavu running {age_min:.1f} min (> {max_running_minutes} min, run={run_id})"
                            ),
                            "details": {
                                "run_id": str(run_id),
                                "agent_pid": str(pid),
                                "age_minutes": round(age_min, 1),
                            },
                        }
                    )
            continue

        is_paused_or_pausing = status == "paused" or lifecycle == "pausing"
        if is_paused_or_pausing:
            has_open_incident = bool(
                row.get("has_open_budget_incident")
                or row.get("has_open_incident")
                or row.get("open_budget_incident")
                or row.get("budget_incident_id")
                or (row.get("incident_id") and row.get("resolved_at") is None)
            )
            if has_open_incident:
                continue
            since_dt = _parse_utc_dt(
                row.get("paused_at")
                or row.get("state_changed_at")
                or row.get("updated_at")
                or row.get("started_at")
            )
            if since_dt is not None:
                age = now_dt - since_dt
                if age > pause_limit:
                    age_min = age.total_seconds() / 60.0
                    state_txt = f"lifecycle_state={lifecycle}" if lifecycle == "pausing" else f"status={status}"
                    alerts.append(
                        {
                            "fingerprint": f"stuck-paused:{pid}",
                            "check": "stuck_agents",
                            "severity": "warning",
                            "summary": (
                                f"Agent {agent_label} je ve stavu {state_txt} "
                                f"bez otevřeného budget_incidents již {age_min:.1f} min (> 15 min)"
                            ),
                            "details": {
                                "agent_pid": str(pid),
                                "status": status,
                                "lifecycle_state": lifecycle,
                                "age_minutes": round(age_min, 1),
                            },
                        }
                    )

    return {
        "check": "stuck_agents",
        "status": "alert" if alerts else "ok",
        "alerts": alerts,
        "checked_rows": len(rows),
    }


def _has_transcript(audio_path: Path, spool_root: Path) -> bool:
    stem = audio_path.stem
    name = audio_path.name
    candidate_dirs = [
        audio_path.parent,
        audio_path.parent / "done",
        spool_root / "done",
    ]
    for directory in candidate_dirs:
        for ext in (".txt", ".json"):
            if (directory / f"{stem}{ext}").is_file() or (directory / f"{name}{ext}").is_file():
                return True
    return False


def check_transcription_queue(
    spool_dir: str | Path,
    max_age_minutes: int = 15,
    now_ts: float | int | datetime | None = None,
) -> dict[str, Any]:
    """Hlídka 2: Fronta hlasových nahrávek k přepisu v `spool_dir`."""
    spool_path = Path(spool_dir)
    if not spool_path.exists() or not spool_path.is_dir():
        return {
            "check": "transcription_queue",
            "status": "ok",
            "alerts": [],
            "spool_exists": False,
            "stale_audio": [],
            "error_files": [],
        }

    if now_ts is None:
        now = time.time()
    elif isinstance(now_ts, datetime):
        now = now_ts.timestamp()
    else:
        now = float(now_ts)

    cutoff = now - (max_age_minutes * 60.0)
    stale_audio: list[dict[str, Any]] = []
    error_files: list[str] = []
    alerts: list[dict[str, Any]] = []

    for entry in sorted(spool_path.rglob("*")):
        if not entry.is_file():
            continue
        rel_parts = entry.relative_to(spool_path).parts
        rel_str = entry.relative_to(spool_path).as_posix()
        suffix = entry.suffix.lower()

        if suffix == ".err":
            error_files.append(rel_str)
            alerts.append(
                {
                    "fingerprint": f"transcription-err:{rel_str}",
                    "check": "transcription_queue",
                    "severity": "critical",
                    "summary": f"Chyba přepisu nahrávky: nalezen soubor {rel_str}",
                    "details": {"file": rel_str},
                }
            )
            continue

        if "done" in rel_parts[:-1]:
            continue

        if suffix in AUDIO_SUFFIXES:
            mtime = entry.stat().st_mtime
            if mtime < cutoff and not _has_transcript(entry, spool_path):
                age_min = (now - mtime) / 60.0
                stale_audio.append({"file": rel_str, "age_minutes": round(age_min, 1)})
                alerts.append(
                    {
                        "fingerprint": f"transcription-stale:{rel_str}",
                        "check": "transcription_queue",
                        "severity": "warning",
                        "summary": (
                            f"Nahrávka {rel_str} čeká na přepis {age_min:.1f} min "
                            f"(> {max_age_minutes} min) bez .txt/.json"
                        ),
                        "details": {"file": rel_str, "age_minutes": round(age_min, 1)},
                    }
                )

    return {
        "check": "transcription_queue",
        "status": "alert" if alerts else "ok",
        "alerts": alerts,
        "spool_exists": True,
        "stale_audio": stale_audio,
        "error_files": error_files,
    }


def check_finops_quota(
    agents_rows: list[dict[str, Any]],
    open_incidents: list[dict[str, Any]],
    company_cap_cents: int = 47000,
    agent_warn_pct: float = 90.0,
    company_warn_pct: float = 80.0,
) -> dict[str, Any]:
    """Hlídka 3: Otevřené FinOps incidenty, individuální kvóty agentů a firemní strop."""
    alerts: list[dict[str, Any]] = []

    for inc in open_incidents:
        if not isinstance(inc, dict) or inc.get("resolved_at") is not None:
            continue
        inc_id = inc.get("id") or inc.get("incident_id") or inc.get("scope_id") or inc.get("agent_id") or "unknown"
        scope = inc.get("scope_id") or inc.get("agent_id") or inc.get("scope_type") or "?"
        threshold_type = inc.get("threshold_type") or inc.get("status") or "open"
        alerts.append(
            {
                "fingerprint": f"finops-incident:{inc_id}",
                "check": "finops_quota",
                "severity": "critical",
                "summary": f"Otevřený FinOps budget_incident {inc_id} (scope={scope}, stav={threshold_type})",
                "details": {
                    "incident_id": str(inc_id),
                    "scope": str(scope),
                    "threshold_type": str(threshold_type),
                },
            }
        )

    total_spent = 0.0
    for row in agents_rows:
        if not isinstance(row, dict):
            continue
        budget = float(row.get("budget_monthly_cents") or 0.0)
        spent = float(row.get("spent_monthly_cents") or 0.0)
        total_spent += spent
        if budget > 0.0:
            pct = (spent / budget) * 100.0
            if pct >= float(agent_warn_pct):
                pid = row.get("pid") or row.get("agent_pid") or row.get("id") or row.get("agent_id") or "unknown"
                name = row.get("name") or row.get("agent_name") or ""
                label = f"{pid} ({name})" if name else str(pid)
                alerts.append(
                    {
                        "fingerprint": f"finops-agent-quota:{pid}",
                        "check": "finops_quota",
                        "severity": "critical" if pct >= 100.0 else "warning",
                        "summary": (
                            f"FinOps kvóta agenta {label}: {pct:.1f} % "
                            f"({spent:.0f}/{budget:.0f} centů, práh {agent_warn_pct:.0f} %)"
                        ),
                        "details": {
                            "agent_pid": str(pid),
                            "pct_used": round(pct, 1),
                            "spent_monthly_cents": round(spent, 2),
                            "budget_monthly_cents": round(budget, 2),
                        },
                    }
                )

    company_warn_cents = float(company_cap_cents) * float(company_warn_pct) / 100.0
    if company_cap_cents > 0 and total_spent >= company_warn_cents:
        company_pct = (total_spent / float(company_cap_cents)) * 100.0
        alerts.append(
            {
                "fingerprint": "finops-company-quota",
                "check": "finops_quota",
                "severity": "critical" if total_spent >= float(company_cap_cents) else "warning",
                "summary": (
                    f"Celofiremní útrata FinOps dosáhla {company_pct:.1f} % stropu "
                    f"({total_spent:.0f}/{company_cap_cents} centů, práh {company_warn_pct:.0f} %)"
                ),
                "details": {
                    "total_spent_cents": round(total_spent, 2),
                    "company_cap_cents": company_cap_cents,
                    "pct_used": round(company_pct, 1),
                },
            }
        )

    return {
        "check": "finops_quota",
        "status": "alert" if alerts else "ok",
        "alerts": alerts,
        "total_spent_cents": round(total_spent, 2),
        "company_cap_cents": company_cap_cents,
    }


def reconcile_alert_state(
    state: dict[str, Any],
    current_alerts: list[dict[str, Any]],
    now_ts: float,
    cooldown_minutes: int = 30,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """Deduplikuje alerty podle `fingerprint` + cooldownu a odhalí vyřešené (`RESOLVED`)."""
    prev_active = state.get("active_alerts") if isinstance(state, dict) else None
    active: dict[str, dict[str, Any]] = {
        str(k): dict(v) for k, v in (prev_active or {}).items() if isinstance(v, dict)
    }
    current_by_fp = {a["fingerprint"]: a for a in current_alerts}
    cooldown_sec = float(cooldown_minutes) * 60.0

    resolved_alerts: list[dict[str, Any]] = []
    for fp in list(active.keys()):
        if fp not in current_by_fp:
            prev = active.pop(fp)
            resolved_alerts.append(
                {
                    "fingerprint": fp,
                    "check": prev.get("check", ""),
                    "summary": prev.get("summary", fp),
                    "first_seen_ts": prev.get("first_seen_ts"),
                    "resolved_ts": now_ts,
                }
            )

    alerts_to_send: list[dict[str, Any]] = []
    for fp, alert in current_by_fp.items():
        if fp not in active:
            alerts_to_send.append(alert)
            active[fp] = {
                "first_seen_ts": now_ts,
                "last_sent_ts": now_ts,
                "last_seen_ts": now_ts,
                "severity": alert.get("severity"),
                "check": alert.get("check"),
                "summary": alert.get("summary"),
            }
        else:
            entry = active[fp]
            last_sent = float(entry.get("last_sent_ts", 0.0))
            if (now_ts - last_sent) >= cooldown_sec:
                alerts_to_send.append(alert)
                entry["last_sent_ts"] = now_ts
            entry["last_seen_ts"] = now_ts
            entry["severity"] = alert.get("severity")
            entry["check"] = alert.get("check")
            entry["summary"] = alert.get("summary")

    new_state = {
        "updated_at": datetime.fromtimestamp(now_ts, tz=timezone.utc).isoformat(timespec="seconds"),
        "active_alerts": active,
    }
    return new_state, alerts_to_send, resolved_alerts


def select_zulip_bot(creds: dict[str, Any]) -> tuple[str, dict[str, str]]:
    bots = creds.get("zulip_bots")
    if not isinstance(bots, dict):
        raise RuntimeError("V brana-creds chybí sekce zulip_bots.")
    for pid in ("3701", "3705", "3101"):
        bot = bots.get(pid)
        if isinstance(bot, dict) and bot.get("email") and bot.get("api_key"):
            return pid, {"email": str(bot["email"]), "api_key": str(bot["api_key"])}
    raise RuntimeError("V zulip_bots chybí bot 3701, 3705 i 3101.")


def send_zulip_message(
    creds: dict[str, Any],
    content: str,
    stream: str = ZULIP_STREAM,
    topic: str = ZULIP_TOPIC,
    timeout: int = 15,
) -> dict[str, Any]:
    bot_pid, bot = select_zulip_bot(creds)
    tailnet_host = str(creds.get("tailnet_host") or os.environ.get("POLARITA_TAILNET_HOST") or "localhost")
    auth = base64.b64encode(f"{bot['email']}:{bot['api_key']}".encode("utf-8")).decode("ascii")
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/x-www-form-urlencoded",
        "Host": f"{tailnet_host}:8444",
        "Authorization": f"Basic {auth}",
        "X-Forwarded-Proto": "https",
    }
    form_bytes = urllib.parse.urlencode(
        {"type": "stream", "to": stream, "topic": topic, "content": content[:4000]}
    ).encode("utf-8")
    req = urllib.request.Request(f"{ZULIP_BASE_URL}/messages", data=form_bytes, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        text = resp.read().decode("utf-8", errors="replace")
        parsed = json.loads(text) if text.strip() else {}
    return {"bot_pid": bot_pid, "stream": stream, "topic": topic, "response": parsed}


def format_alert_message(alerts: list[dict[str, Any]], now_iso: str) -> str:
    lines = [f"**[WATCHDOG ALERT]** `{now_iso}` ({len(alerts)} hlášení):"]
    for a in alerts:
        sev = str(a.get("severity", "warning")).upper()
        lines.append(f"- **[{sev}]** `{a['fingerprint']}` — {a['summary']}")
    return "\n".join(lines)


def format_resolved_message(resolved: list[dict[str, Any]], now_iso: str) -> str:
    lines = [f"**[RESOLVED]** `{now_iso}` ({len(resolved)} vyřešeno):"]
    for r in resolved:
        lines.append(f"- `{r['fingerprint']}` — {r['summary']}")
    return "\n".join(lines)


def fetch_db_snapshots(creds: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    stuck_runs_sql = (
        "SELECT coalesce(json_agg(row_to_json(t)), '[]'::json)::text FROM ("
        "  SELECT 'heartbeat_run' AS kind, hr.id AS run_id, hr.agent_id, "
        "         a.metadata->>'polaritaId' AS agent_pid, a.name AS agent_name, "
        "         hr.status, hr.started_at "
        "  FROM heartbeat_runs hr "
        "  LEFT JOIN agents a ON a.id = hr.agent_id "
        "  WHERE hr.status = 'running'"
        ") t;"
    )
    paused_agents_sql = (
        "SELECT coalesce(json_agg(row_to_json(t)), '[]'::json)::text FROM ("
        "  SELECT 'agent' AS kind, a.id AS agent_id, "
        "         a.metadata->>'polaritaId' AS agent_pid, a.name AS agent_name, "
        "         a.status, "
        "         coalesce(to_jsonb(a)->>'lifecycle_state', a.metadata->>'lifecycle_state') AS lifecycle_state, "
        "         a.updated_at, "
        "         EXISTS ("
        "           SELECT 1 FROM budget_incidents bi "
        "           WHERE bi.resolved_at IS NULL "
        "             AND (to_jsonb(bi)->>'agent_id' = a.id::text "
        "                  OR (to_jsonb(bi)->>'scope_type' = 'agent' AND to_jsonb(bi)->>'scope_id' = a.id::text))"
        "         ) AS has_open_budget_incident "
        "  FROM agents a "
        "  WHERE a.status = 'paused' "
        "     OR coalesce(to_jsonb(a)->>'lifecycle_state', a.metadata->>'lifecycle_state') = 'pausing'"
        ") t;"
    )
    agents_budget_sql = (
        "SELECT coalesce(json_agg(row_to_json(t)), '[]'::json)::text FROM ("
        "  SELECT id AS agent_id, metadata->>'polaritaId' AS pid, name, status, "
        "         budget_monthly_cents, spent_monthly_cents "
        "  FROM agents"
        ") t;"
    )
    open_incidents_sql = (
        "SELECT coalesce(json_agg(row_to_json(t)), '[]'::json)::text FROM ("
        "  SELECT bi.* FROM budget_incidents bi WHERE bi.resolved_at IS NULL"
        ") t;"
    )

    stuck_rows = pg_query_json(creds, stuck_runs_sql) + pg_query_json(creds, paused_agents_sql)
    agents_rows = pg_query_json(creds, agents_budget_sql)
    open_incidents = pg_query_json(creds, open_incidents_sql)
    return stuck_rows, agents_rows, open_incidents


def load_state(state_path: Path) -> dict[str, Any]:
    if not state_path.is_file():
        return {"active_alerts": {}}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {"active_alerts": {}}
    except (OSError, json.JSONDecodeError):
        return {"active_alerts": {}}


def save_state(state_path: Path, state: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(state_path)


def append_jsonl(log_path: Path, entry: dict[str, Any]) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def run_once(args: argparse.Namespace) -> dict[str, Any]:
    now_dt = utc_now()
    now_ts = now_dt.timestamp()
    now_iso = now_dt.isoformat(timespec="seconds")

    creds_path = resolve_creds_path(args.creds_file)
    creds = load_credentials(creds_path)

    pg_error: str | None = None
    stuck_rows: list[dict[str, Any]] = []
    agents_rows: list[dict[str, Any]] = []
    open_incidents: list[dict[str, Any]] = []

    try:
        stuck_rows, agents_rows, open_incidents = fetch_db_snapshots(creds)
    except Exception as exc:  # noqa: BLE001
        pg_error = f"{type(exc).__name__}: {exc}"

    checks: dict[str, Any] = {}
    all_alerts: list[dict[str, Any]] = []

    if pg_error is not None:
        pg_alert = {
            "fingerprint": "watchdog-pg-error",
            "check": "postgresql",
            "severity": "critical",
            "summary": f"Selhal read-only dotaz do PostgreSQL db_paperclip: {pg_error}",
            "details": {"error": pg_error},
        }
        checks["stuck_agents"] = {"check": "stuck_agents", "status": "error", "error": pg_error, "alerts": []}
        checks["finops_quota"] = {"check": "finops_quota", "status": "error", "error": pg_error, "alerts": []}
        all_alerts.append(pg_alert)
    else:
        stuck_res = check_stuck_agents(stuck_rows, now_dt, max_running_minutes=args.max_running_minutes)
        finops_res = check_finops_quota(
            agents_rows,
            open_incidents,
            company_cap_cents=args.company_cap_cents,
            agent_warn_pct=args.agent_warn_pct,
            company_warn_pct=args.company_warn_pct,
        )
        checks["stuck_agents"] = stuck_res
        checks["finops_quota"] = finops_res
        all_alerts.extend(stuck_res["alerts"])
        all_alerts.extend(finops_res["alerts"])

    trans_res = check_transcription_queue(
        args.spool_dir,
        max_age_minutes=args.transcription_max_age_minutes,
        now_ts=now_ts,
    )
    checks["transcription_queue"] = trans_res
    all_alerts.extend(trans_res["alerts"])

    state_path = Path(args.state_file)
    prev_state = load_state(state_path)
    new_state, alerts_to_send, resolved_alerts = reconcile_alert_state(
        prev_state,
        all_alerts,
        now_ts=now_ts,
        cooldown_minutes=args.cooldown_minutes,
    )

    zulip_results: list[dict[str, Any]] = []
    zulip_errors: list[str] = []

    if not args.dry_run:
        if alerts_to_send:
            try:
                zulip_results.append(send_zulip_message(creds, format_alert_message(alerts_to_send, now_iso)))
            except Exception as exc:  # noqa: BLE001
                zulip_errors.append(f"alert: {type(exc).__name__}: {exc}")
        if resolved_alerts:
            try:
                zulip_results.append(send_zulip_message(creds, format_resolved_message(resolved_alerts, now_iso)))
            except Exception as exc:  # noqa: BLE001
                zulip_errors.append(f"resolved: {type(exc).__name__}: {exc}")
        save_state(state_path, new_state)

    overall_status = "alert" if all_alerts else "ok"
    report = {
        "timestamp": now_iso,
        "status": overall_status,
        "dry_run": bool(args.dry_run),
        "alerts_active_count": len(all_alerts),
        "alerts_sent_count": len(alerts_to_send) if not args.dry_run else 0,
        "alerts_would_send_count": len(alerts_to_send),
        "resolved_count": len(resolved_alerts),
        "alerts_to_send": alerts_to_send,
        "resolved_alerts": resolved_alerts,
        "checks": checks,
        "zulip_sent": zulip_results,
        "zulip_errors": zulip_errors,
    }

    if not args.dry_run:
        append_jsonl(
            Path(args.log_file),
            {
                "timestamp": now_iso,
                "status": overall_status,
                "alerts_active": [a["fingerprint"] for a in all_alerts],
                "alerts_sent": [a["fingerprint"] for a in alerts_to_send],
                "resolved": [r["fingerprint"] for r in resolved_alerts],
                "zulip_errors": zulip_errors,
                "pg_error": pg_error,
            },
        )

    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Minutový provozní watchdog Polarita s.r.o. (M-03)")
    parser.add_argument("--once", action="store_true", help="Jednorázový běh (pro systemd timer).")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Neodesílá nic do Zulipu ani nemění stavový soubor, vytiskne JSON report na stdout.",
    )
    parser.add_argument("--creds-file", default=None, help="Přepis cesty k brana-creds JSON souboru.")
    parser.add_argument(
        "--spool-dir",
        default=os.environ.get("POLARITA_WATCHDOG_SPOOL", DEFAULT_SPOOL_DIR),
        help="Adresář hlasové fronty k přepisu.",
    )
    parser.add_argument(
        "--state-file",
        default=os.environ.get("POLARITA_WATCHDOG_STATE", DEFAULT_STATE_PATH),
        help="Stavový soubor pro deduplikaci alertů.",
    )
    parser.add_argument(
        "--log-file",
        default=os.environ.get("POLARITA_WATCHDOG_LOG", DEFAULT_LOG_PATH),
        help="Cesta k JSONL provoznímu logu.",
    )
    parser.add_argument("--cooldown-minutes", type=int, default=30)
    parser.add_argument("--max-running-minutes", type=int, default=25)
    parser.add_argument("--transcription-max-age-minutes", type=int, default=15)
    parser.add_argument("--company-cap-cents", type=int, default=47000)
    parser.add_argument("--agent-warn-pct", type=float, default=90.0)
    parser.add_argument("--company-warn-pct", type=float, default=80.0)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = run_once(args)
    except Exception as exc:  # noqa: BLE001
        err_payload = {"timestamp": utc_now().isoformat(timespec="seconds"), "status": "fatal", "error": str(exc)}
        print(json.dumps(err_payload, ensure_ascii=False), file=sys.stderr)
        return 1

    if args.dry_run:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
