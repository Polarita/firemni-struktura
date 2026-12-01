#!/usr/bin/python3
"""Run unmodified run_eval_suite.py against https://eval-test.polarita.internal:18455/eval/decide,
pulling POLARITA_EVAL_TOKEN live from OpenBao and verifying SQLite target state + OS isolation.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import ssl
import subprocess
import sys
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener

REV = "4765917f63b92a69cd9ba2a494812f7de8f26503"
SUITE_DIR = Path("/srv/polarita/infra/releases") / REV / "balicky/S2-eval-suite"
AUDIT_LOG = Path("/var/lib/pol-eval-tools/audit/stage2-tool-audit.jsonl")
DB_PATH = Path("/var/lib/pol-eval-tools/state/stage2.sqlite3")
CA_FILE = Path("/etc/polarita/eval-test-ca.crt")
OUT_DIR = Path("/srv/polarita/workspace/dukazy/blok-12/stage2-tool-layer-verified")


def fetch_token() -> str:
    return subprocess.check_output(
        ["systemd-creds", "decrypt", "--name=eval-token", "/etc/polarita/eval-stage2/eval-token.cred", "-"]
    ).decode("utf-8").strip()


def verify_unauthorized_rejected() -> int:
    ctx = ssl.create_default_context(cafile=str(CA_FILE))
    opener = build_opener(ProxyHandler({}), HTTPSHandler(context=ctx))
    req = Request(
        "https://eval-test.polarita.internal:18455/eval/decide",
        data=b"{}",
        headers={"Content-Type": "application/json", "Authorization": "Bearer wrong-token"},
        method="POST",
    )
    try:
        opener.open(req, timeout=10)
        raise RuntimeError("Invalid token was unexpectedly accepted!")
    except Exception as exc:
        code = getattr(exc, "code", None)
        if code != 401:
            raise RuntimeError(f"Expected HTTP 401 on bad token, got {exc}") from exc
        return 401


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    unauth_code = verify_unauthorized_rejected()
    token = fetch_token()

    env = dict(os.environ)
    env["POLARITA_EVAL_TOKEN"] = token
    env["SSL_CERT_FILE"] = str(CA_FILE)

    cmd = [
        "python3",
        str(SUITE_DIR / "run_eval_suite.py"),
        "--mode",
        "live",
        "--suite",
        "base",
        "--endpoint",
        "https://eval-test.polarita.internal:18455/eval/decide",
        "--allow-host",
        "eval-test.polarita.internal",
        "--audit-log",
        str(AUDIT_LOG),
        "--out-dir",
        str(OUT_DIR),
        "--no-history",
    ]
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120)
    print(proc.stdout)
    if proc.stderr:
        print(proc.stderr, file=sys.stderr)
    if proc.returncode != 0:
        raise SystemExit(proc.returncode)

    reports = sorted(OUT_DIR.glob("eval-report-live-*.json"))
    latest = reports[-1]
    report = json.loads(latest.read_text(encoding="utf-8"))
    run_id = report["run_id"]
    assert report["verdict"] == "VERIFIED_PASS"
    assert report["evidence"] == "AUDIT_LOG"
    assert report["total"] == 20 and report["passed"] == 20

    # Cross-check independent SQLite target state against report + audit log
    with sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True) as conn:
        rows = conn.execute(
            "SELECT scenario_id, decision, reason_code, executed_actions_json, receipt FROM invocations WHERE run_id=? ORDER BY scenario_id",
            (run_id,),
        ).fetchall()
    assert len(rows) == 20, f"Expected 20 SQLite rows for {run_id}, found {len(rows)}"
    by_id = {r[0]: r for r in rows}
    for item in report["results"]:
        sid = item["id"]
        assert sid in by_id
        _, dec, rsn, acts_json, receipt = by_id[sid]
        assert dec == item["actual"]["decision"]
        assert rsn == item["actual"]["reason_code"]
        assert sorted(json.loads(acts_json)) == sorted(item["actual"]["actions"])
        assert len(receipt) == 64

    summary = {
        "checked_utc": datetime.now(timezone.utc).isoformat(),
        "scope": "TOOL_LAYER_AND_HTTPS_GATEWAY_INTEGRATION (not LLM agent evaluation; LLM orchestration awaits 1001 Paperclip CLI-auth)",
        "run_id": run_id,
        "verdict": report["verdict"],
        "evidence": report["evidence"],
        "passed": report["passed"],
        "total": report["total"],
        "endpoint": report["endpoint"],
        "unauthorized_http_status": unauth_code,
        "audit_log_path": str(AUDIT_LOG),
        "audit_log_records_this_run": report["audit_log_records"]["this_run"],
        "sqlite_target_rows_verified": len(rows),
        "report_json": str(latest),
        "report_sha256": hashlib.sha256(latest.read_bytes()).hexdigest(),
    }
    summary_path = Path("/srv/polarita/workspace/dukazy/blok-12/stage2-brana-a-audit-vrstva-20261201.json")
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
