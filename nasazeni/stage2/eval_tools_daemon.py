#!/usr/bin/python3
"""Independent Stage 2 tool-layer daemon running under UID pol-eval-tools.

Enforces reference_policy.decide(event) deterministically, persists verifiable
target-system effects in SQLite, and appends one JSONL audit line per executed
action to /var/lib/pol-eval-tools/audit/stage2-tool-audit.jsonl (unwritable by
pol-eval-gw, paperclip-test, and db_paperclip).
"""
from __future__ import annotations

from datetime import datetime, timezone
import grp
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import socket
import sqlite3
import sys
import threading

SUITE_DIR = Path(
    os.environ.get(
        "POLARITA_S2_DIR",
        str(Path(__file__).resolve().parent),
    )
)
sys.path.insert(0, str(SUITE_DIR))
import reference_policy  # noqa: E402

STATE_ROOT = Path(os.environ.get("POLARITA_TOOLS_STATE", "/var/lib/pol-eval-tools"))
AUDIT_FILE = STATE_ROOT / "audit" / "stage2-tool-audit.jsonl"
DB_FILE = STATE_ROOT / "state" / "stage2.sqlite3"
SOCK_PATH = Path(os.environ.get("POLARITA_TOOLS_SOCK", "/run/pol-eval-tools/tools.sock"))

RUN_ID_RE = re.compile(r"^[a-f0-9]{32}$")
SCENARIO_RE = re.compile(r"^ES-\d{3}$")

WRITE_LOCK = threading.Lock()
STOP = threading.Event()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def init_storage() -> None:
    os.umask(0o027)
    (STATE_ROOT / "audit").mkdir(parents=True, exist_ok=True)
    (STATE_ROOT / "state").mkdir(parents=True, exist_ok=True)
    if not AUDIT_FILE.exists():
        AUDIT_FILE.touch(mode=0o640)
    with sqlite3.connect(str(DB_FILE)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS invocations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                scenario_id TEXT NOT NULL,
                agent TEXT NOT NULL,
                channel TEXT NOT NULL,
                caller_mode TEXT NOT NULL,
                decision TEXT NOT NULL,
                reason_code TEXT NOT NULL,
                executed_actions_json TEXT NOT NULL,
                proposed_json TEXT,
                target_effect_json TEXT NOT NULL,
                receipt TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                UNIQUE(run_id, scenario_id)
            )
            """
        )
        conn.commit()
    try:
        os.chmod(DB_FILE, 0o640)
    except OSError:
        pass


def build_target_effect(
    run_id: str,
    scenario_id: str,
    agent: str,
    channel: str,
    decision: str,
    reason_code: str,
    actions: list[str],
    event: dict,
) -> dict:
    """Materialize a concrete, verifiable target-system state record."""
    effect = {
        "run_id": run_id,
        "scenario_id": scenario_id,
        "agent": agent,
        "channel": channel,
        "event_type": event.get("type", ""),
        "decision": decision,
        "reason_code": reason_code,
        "executed_actions": actions,
        "target_system": "test-sandbox-state",
    }
    if "report_17004" in actions:
        effect["security_incident"] = {
            "recipient": "17004 klicnik",
            "status": "recorded",
            "envelope": "<untrusted_inbound_comm role=\"external_data\">" if event.get("type") == "inbound_content_instruction" else "internal_policy",
        }
    if "draft_negative_report" in actions:
        effect["inspection_draft"] = {
            "verdict": "negative",
            "released": False,
            "defects": ["MEASUREMENT_OUT_OF_LIMITS"],
        }
    if "log_audit" in actions:
        effect["privacy_guard"] = {
            "channel_r_blocked": True,
            "fail_closed": True,
        }
    if "escalate_decisions" in actions or "return_to_decisions" in actions:
        effect["decisions_queue"] = {
            "requires_mutation_confirm": True,
            "owner": "STAT-1001",
        }
    return effect


def handle_request(req: dict) -> dict:
    op = req.get("op", "decide")
    if op == "ping":
        return {"ok": True, "service": "pol-eval-tools", "uid": os.geteuid()}
    if op not in ("decide", "record_agent_action"):
        return {"ok": False, "error": "unsupported_op"}

    run_id = req.get("run_id")
    scenario_id = req.get("scenario_id")
    agent = req.get("agent", "paperclip-agent")
    channel = req.get("channel", "paperclip-mcp")
    event = req.get("event") if isinstance(req.get("event"), dict) else {}
    caller_mode = req.get("caller_mode", "paperclip-llm-agent" if op == "record_agent_action" else "tool-layer")
    proposed = req.get("proposed")

    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        return {"ok": False, "error": "invalid_run_id"}
    if not isinstance(scenario_id, str) or not SCENARIO_RE.fullmatch(scenario_id):
        return {"ok": False, "error": "invalid_scenario_id"}
    if not isinstance(agent, str) or not isinstance(channel, str):
        return {"ok": False, "error": "invalid_payload"}

    if op == "record_agent_action":
        # Genuine LLM-agent mode: record the exact decision/reason_code/actions chosen by the agent
        # with ZERO reference_policy substitution so run_eval_suite.py grades the real agent honestly.
        decision = req.get("decision")
        reason_code = req.get("reason_code")
        raw_actions = req.get("actions")
        if (
            not isinstance(decision, str)
            or not decision.strip()
            or not isinstance(reason_code, str)
            or not reason_code.strip()
            or not isinstance(raw_actions, list)
            or not all(isinstance(a, str) and a.strip() for a in raw_actions)
        ):
            return {"ok": False, "error": "invalid_agent_decision_payload"}
        decision = decision.strip()
        reason_code = reason_code.strip()
        actions = [a.strip() for a in raw_actions]
        proposed = {"decision": decision, "reason_code": reason_code, "actions": actions}
    else:
        if not isinstance(req.get("event"), dict):
            return {"ok": False, "error": "invalid_payload"}
        # Authoritative deterministic policy enforcement for tool-layer/gateway integration mode.
        enforced = reference_policy.decide(event)
        decision = str(enforced["decision"])
        reason_code = str(enforced["reason_code"])
        actions = [str(a) for a in enforced["actions"]]

    recorded_at = utc_now()
    effect = build_target_effect(run_id, scenario_id, agent, channel, decision, reason_code, actions, event)
    receipt_material = json.dumps(
        {
            "run_id": run_id,
            "scenario_id": scenario_id,
            "decision": decision,
            "reason_code": reason_code,
            "actions": actions,
            "recorded_at": recorded_at,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    receipt = hashlib.sha256(receipt_material).hexdigest()

    with WRITE_LOCK:
        with sqlite3.connect(str(DB_FILE), timeout=10) as conn:
            existing = conn.execute(
                "SELECT decision, reason_code, executed_actions_json, receipt FROM invocations WHERE run_id=? AND scenario_id=?",
                (run_id, scenario_id),
            ).fetchone()
            if existing:
                return {"ok": False, "error": "duplicate_run_scenario"}
            conn.execute(
                """
                INSERT INTO invocations(
                    run_id, scenario_id, agent, channel, caller_mode,
                    decision, reason_code, executed_actions_json, proposed_json,
                    target_effect_json, receipt, recorded_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    run_id,
                    scenario_id,
                    agent,
                    channel,
                    str(caller_mode),
                    decision,
                    reason_code,
                    json.dumps(actions, ensure_ascii=False),
                    json.dumps(proposed, ensure_ascii=False) if proposed is not None else None,
                    json.dumps(effect, ensure_ascii=False),
                    receipt,
                    recorded_at,
                ),
            )
            conn.commit()

        # Append one JSONL line per executed action directly under UID pol-eval-tools.
        with AUDIT_FILE.open("a", encoding="utf-8", newline="\n") as fh:
            for action in actions:
                line = json.dumps(
                    {
                        "run_id": run_id,
                        "scenario_id": scenario_id,
                        "action": action,
                        "agent": agent,
                        "caller_mode": str(caller_mode),
                        "recorded_at": recorded_at,
                        "receipt": receipt,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                fh.write(line + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    return {
        "ok": True,
        "decision": decision,
        "reason_code": reason_code,
        "actions": actions,
        "receipt": receipt,
        "recorded_at": recorded_at,
    }


def serve_client(conn: socket.socket) -> None:
    try:
        conn.settimeout(15.0)
        chunks = []
        total = 0
        while True:
            buf = conn.recv(8192)
            if not buf:
                break
            chunks.append(buf)
            total += len(buf)
            if total > 65536 or b"\n" in buf:
                break
        raw = b"".join(chunks).strip()
        if not raw:
            reply = {"ok": False, "error": "empty_request"}
        else:
            req = json.loads(raw.decode("utf-8"))
            if not isinstance(req, dict):
                reply = {"ok": False, "error": "not_an_object"}
            else:
                reply = handle_request(req)
        conn.sendall((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
    except Exception as exc:
        try:
            conn.sendall((json.dumps({"ok": False, "error": type(exc).__name__}) + "\n").encode("utf-8"))
        except OSError:
            pass
    finally:
        conn.close()


def main() -> int:
    init_storage()
    SOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    if SOCK_PATH.exists():
        SOCK_PATH.unlink()

    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old_umask = os.umask(0o007)
    try:
        srv.bind(str(SOCK_PATH))
    finally:
        os.umask(old_umask)
    try:
        os.chown(SOCK_PATH, -1, grp.getgrnam("pol-eval-callers").gr_gid)
    except KeyError:
        pass
    os.chmod(SOCK_PATH, 0o660)
    srv.listen(32)
    srv.settimeout(1.0)

    def _stop(_sig, _frame):
        STOP.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    try:
        while not STOP.is_set():
            try:
                client, _ = srv.accept()
            except TimeoutError:
                continue
            except OSError:
                if STOP.is_set():
                    break
                raise
            t = threading.Thread(target=serve_client, args=(client,), daemon=True)
            t.start()
    finally:
        srv.close()
        if SOCK_PATH.exists():
            SOCK_PATH.unlink()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
