#!/usr/bin/python3
"""Switch all 20 Polarita agents in Paperclip cleanly from codex_local to native gemini_local.

Uses Paperclip's encrypted Company Secret `GEMINI_API_KEY` via `secret_ref`
(never reads or prints the secret value). Jednatel (STAT-1001) creates the
secret directly in Paperclip UI (Settings -> Secrets -> GEMINI_API_KEY).
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from typing import Any

COMPANY = "13f88077-751a-43e1-9b84-3f49b02242a3"
DEFAULT_CEO_MODEL = "gemini-4-neon"
DEFAULT_MODEL = "gemini-4-hydrogen"


def pc_api(path: str, method: str = "GET", body: Any = None) -> Any:
    raw = subprocess.check_output(
        [
            "incus",
            "exec",
            "-T",
            "paperclip-test",
            "--",
            "python3",
            "/run/polarita-stage2-prejimka-login/api.py",
            "--provozni",
        ],
        input=json.dumps({"path": path, "method": method, "body": body}),
        text=True,
        timeout=60,
    )
    return json.loads(raw) if raw.strip() else None


def find_gemini_secret() -> dict[str, Any] | None:
    secrets_list = pc_api(f"/companies/{COMPANY}/secrets")
    if isinstance(secrets_list, dict):
        secrets_list = secrets_list.get("secrets") or []
    for sec in secrets_list:
        name = str(sec.get("name", "")).strip().upper()
        key = str(sec.get("key", "")).strip().upper()
        if "GEMINI_API_KEY" in (name, key) or "GOOGLE_API_KEY" in (name, key):
            return sec
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="Read-only check for GEMINI_API_KEY company secret")
    ap.add_argument("--apply", action="store_true", help="Switch all 20 agents to gemini_local")
    ap.add_argument("--ceo-model", default=DEFAULT_CEO_MODEL, help=f"CEO (11001) Gemini model id (default: {DEFAULT_CEO_MODEL})")
    ap.add_argument("--model", default=DEFAULT_MODEL, help=f"Other agents Gemini model id (default: {DEFAULT_MODEL})")
    ap.add_argument("--skip-probe", action="store_true", help="Skip live hello probe (e.g. when credits are depleted)")
    args = ap.parse_args()

    sec = find_gemini_secret()
    if not sec:
        print(
            "WAITING: V Paperclipu zatím chybí tajemství GEMINI_API_KEY (Settings -> Secrets -> Add Secret).",
            file=sys.stderr,
        )
        return 3

    secret_id = sec["id"]
    print(
        json.dumps(
            {
                "found_secret": {
                    "id": secret_id,
                    "name": sec.get("name"),
                    "key": sec.get("key"),
                    "provider": sec.get("provider"),
                }
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    if args.check or not args.apply:
        return 0

    agents = pc_api(f"/companies/{COMPANY}/agents")
    switched = []
    for agent in sorted(agents, key=lambda x: (x.get("metadata") or {}).get("polaritaId", "99999")):
        aid = agent["id"]
        pid = (agent.get("metadata") or {}).get("polaritaId", "?")
        cfg = pc_api(f"/agents/{aid}/configuration")
        old_ac = dict(cfg.get("adapterConfig") or {})
        old_rc = dict(cfg.get("runtimeConfig") or {})

        new_ac = {
            k: v
            for k, v in old_ac.items()
            if k not in ("modelReasoningEffort", "search")
        }
        target_model = args.ceo_model if str(pid) == "11001" else args.model
        new_ac["command"] = "/usr/local/bin/gemini"
        new_ac["model"] = target_model
        new_ac["engine"] = "cli"
        env_map = dict(new_ac.get("env") or {})
        env_map["GEMINI_API_KEY"] = {
            "type": "secret_ref",
            "secretId": secret_id,
            "version": "latest",
        }
        new_ac["env"] = env_map

        # Detach exhausted OpenAI delegated subscription so Paperclip uses gemini_local + GEMINI_API_KEY.
        new_rc = {k: v for k, v in old_rc.items() if k != "aiConnection"}

        pc_api(
            f"/agents/{aid}",
            "PATCH",
            {
                "adapterType": "gemini_local",
                "adapterConfig": new_ac,
                "runtimeConfig": new_rc,
            },
        )
        switched.append(
            {
                "polaritaId": pid,
                "id": aid,
                "name": agent.get("name"),
                "adapterType": "gemini_local",
                "model": target_model,
            }
        )
        print(f"SWITCHED {pid} ({agent.get('name')}) -> gemini_local ({target_model})", flush=True)

    print(f"TOTAL SWITCHED: {len(switched)}/20")
    if args.skip_probe:
        return 0
    te = pc_api(
        f"/companies/{COMPANY}/adapters/gemini_local/test-environment",
        "POST",
        {
            "adapterConfig": {
                "command": "/usr/local/bin/gemini",
                "model": args.model,
                "engine": "cli",
                "env": {
                    "GEMINI_API_KEY": {
                        "type": "secret_ref",
                        "secretId": secret_id,
                        "version": "latest",
                    }
                },
            }
        },
    )
    print("TEST-ENVIRONMENT STATUS:", te.get("status"))
    for chk in te.get("checks") or []:
        print(f"  [{chk.get('level')}] {chk.get('code')}: {chk.get('message')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
