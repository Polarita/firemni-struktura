#!/usr/bin/env python3
"""Regresní a kryptografické testy bezheslového SSO mostu pro Paperclip."""

from __future__ import annotations

import base64
import hashlib
import hmac
from pathlib import Path
import shutil
import subprocess
import unittest
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
BRIDGE_MJS = ROOT / "nasazeni" / "produkce" / "paperclip-sso-bridge.mjs"
BRIDGE_TEST_MJS = ROOT / "nasazeni" / "produkce" / "paperclip-sso-bridge.test.mjs"
SERVICE_UNIT = ROOT / "nasazeni" / "produkce" / "polarita-paperclip-sso.service"
VSTUP_NFT = ROOT / "nasazeni" / "test" / "paperclip" / "vstup.nft"
ZONES_NFT = ROOT / "nasazeni" / "test" / "zones.nft"


class TestPaperclipSsoBridge(unittest.TestCase):
    def test_files_present_and_hardened(self) -> None:
        mjs = BRIDGE_MJS.read_text(encoding="utf-8")
        unit = SERVICE_UNIT.read_text(encoding="utf-8")
        nft = VSTUP_NFT.read_text(encoding="utf-8")

        # Generický bez firemních řetězců natvrdo (pravidlo 5) a bez tajemství
        self.assertNotIn("polarita.cz", mjs)
        self.assertIn("company_memberships", mjs)
        self.assertIn("cm.status = 'active'", mjs)
        self.assertIn('Cache-Control": "no-store"', mjs)
        self.assertIn("__Secure-${cookiePrefix}.session_token", mjs)

        # Systemd hardening a čtení tajemství jen z tmpfs (/run/secrets)
        for line in (
            "User=paperclip-test",
            "PGPASSWORD_FILE=/run/secrets/pg-db_paperclip",
            "AUTH_SECRET_FILE=/run/secrets/paperclip-auth",
            "TRUSTED_PROXY_IPS=10.239.31.10",
            "NoNewPrivileges=true",
            "ProtectSystem=strict",
            "ProtectHome=true",
            "PrivateTmp=true",
        ):
            self.assertIn(line, unit)

        # L3/L4 firewall otevírá pouze porty 3100, 3101 mezi caddy-test a paperclip-test
        self.assertIn("tcp dport { 3100, 3101 }", nft)
        self.assertIn("tcp sport { 3100, 3101 }", nft)
        zones = ZONES_NFT.read_text(encoding="utf-8")
        self.assertIn("ip daddr 10.239.32.18 tcp dport { 3100, 3101 }", zones)
        self.assertIn("ip saddr 10.239.32.18 ip daddr 10.239.31.10 tcp sport { 3100, 3101 }", zones)

    def test_better_auth_hmac_cookie_vector(self) -> None:
        secret = "test-better-auth-secret-of-sufficient-length-48chars"
        token = "randomTokenSample1234567890abcDE"
        sig = base64.b64encode(hmac.new(secret.encode("utf-8"), token.encode("utf-8"), hashlib.sha256).digest()).decode("ascii")
        expected = quote(f"{token}.{sig}", safe="")
        self.assertTrue(expected.startswith(f"{token}."))
        self.assertIn("%3D", expected)

    def test_node_suite_when_runtime_available(self) -> None:
        node_bin = shutil.which("node") or ("/opt/node/bin/node" if Path("/opt/node/bin/node").is_file() else "")
        if not node_bin:
            self.skipTest("Lokální hostitel nemá Node.js (Node testovací sada běží uvnitř paperclip-test).")
        proc = subprocess.run([node_bin, "--test", str(BRIDGE_TEST_MJS)], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
