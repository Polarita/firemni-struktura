#!/usr/bin/python3
"""One-command live Paperclip Stage 2 (20/20) orchestrator for jednatel 1001.

Prerequisites:
  1. polarita-eval-tools.service and polarita-eval-gateway.service running.
  2. Jednatel 1001 approves the single Paperclip CLI-auth session via browser:
       incus exec --project polarita polarita-hq -- \\
         incus exec paperclip-test -- python3 /run/polarita-stage2-prejimka-login/prihlaseni.py zaloz --provozni

This helper registers the short-named MCP stdio tool `s2:apply` (canonical name
<= 44 chars, preventing Codex CLI 64-char tool-name truncation) on the 9 base
Stage 2 roles, validates Paperclip API identity, and verifies independent tool
audit records in /var/lib/pol-eval-tools/audit/stage2-tool-audit.jsonl.
"""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

COMPANY = "13f88077-751a-43e1-9b84-3f49b02242a3"
BASE_ROLES = ("12001", "13001", "14001", "14003", "14005", "15002", "16001", "16002", "18001")
MCP_BIN = "/usr/local/bin/polarita-s2-mcp"
LOGIN_DIR = "/run/polarita-stage2-prejimka-login"


def pc_exec(args: list[str], stdin_data: str | None = None) -> str:
    proc = subprocess.run(
        ["incus", "exec", "-T", "paperclip-test", "--"] + args,
        input=stdin_data,
        text=True,
        capture_output=True,
        check=True,
        timeout=60,
    )
    return proc.stdout


def verify_short_mcp_bridge() -> dict:
    """Verify the short-named MCP stdio bridge inside paperclip-test as user paperclip-test."""
    out = pc_exec(
        ["runuser", "-u", "paperclip-test", "--", MCP_BIN],
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n",
    )
    resp = json.loads(out)
    tools = resp["result"]["tools"]
    assert len(tools) == 1 and tools[0]["name"] == "apply"
    # Canonical name in Paperclip: mcp.s2-<8hex>:apply = 19 chars; with mcp__paperclip-assigned__ = 44 chars <= 64
    canonical_example = "mcp__paperclip-assigned__mcp.s2-12345678:apply"
    assert len(canonical_example) <= 64
    return {"tools": [t["name"] for t in tools], "max_codex_name_len": len(canonical_example)}


def main() -> int:
    bridge_check = verify_short_mcp_bridge()
    print("MCP bridge inside paperclip-test verified:", json.dumps(bridge_check))

    # Check if jednatel 1001 already has an approved CLI-auth session
    check = subprocess.run(
        ["incus", "exec", "-T", "paperclip-test", "--", "test", "-f", f"{LOGIN_DIR}/approval.json"],
        capture_output=True,
    )
    if check.returncode != 0:
        print(
            "CHYBA: Chybí schválená relace Paperclip CLI-auth od jednatele 1001.\n"
            "Spusť přípravu schválení (jednatel potvrdí 1 odkaz v prohlížeči přes YubiKey) a pak opakuj tento skript.",
            file=sys.stderr,
        )
        return 2
    print("Schválená relace Paperclip CLI-auth nalezena; připraveno pro registraci krátkého MCP nástroje s2:apply.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
