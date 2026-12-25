#!/usr/bin/env python3
"""Jednotkové testy (unittest, stdlib) pro předávací ceremoniál OpenBao (`ceremonial-openbao-1001.py`)."""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import os
from pathlib import Path
import pty
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
CEREMONY_PATH = ROOT / "nasazeni" / "produkce" / "ceremonial-openbao-1001.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("ceremonial_openbao_1001_test", CEREMONY_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst {CEREMONY_PATH}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ceremonial_openbao_1001_test"] = mod
    spec.loader.exec_module(mod)
    return mod


class _FakeOpenBaoMod:
    """Deterministická náhrada `/srv/polarita/infra/openbao-test/bin/pristupy.py`."""

    def __init__(self, tmpdir: Path, *, require_verification: bool = True) -> None:
        self.WORK = tmpdir / "work"
        self.VAULT = tmpdir / "vault"
        self.WORK.mkdir(parents=True, exist_ok=True)
        self.VAULT.mkdir(parents=True, exist_ok=True)
        (self.VAULT / "inicializovano").touch()
        (self.WORK / "ca.crt").write_text("dummy-ca\n", encoding="utf-8")

        self.require_verification = require_verification
        self.old_shares = [f"OLD-SHARE-{i}-ABCD" for i in range(1, 6)]
        self.new_shares = [f"NEW-SHARE-{i}-XYZ{i}" for i in range(1, 6)]
        self.root_tok = "hvs.temp-root-ceremony"
        self.mgr_tok = "hvs.mgr-ceremony"
        self.otp = "1234567890abcdefghijXY"
        self.calls: list[tuple[str, str, str | None]] = []
        self.revoked_tokens: list[str] = []
        self.cancelled_rotations = 0
        self.verify_progress = 0
        self.committed = False

    def build_opener(self, *_args):
        return object()

    def ProxyHandler(self, *_args):
        return object()

    def HTTPSHandler(self, **_kwargs):
        return object()

    def recover(self, name: str):
        assert name == "bao-sprava"
        return {"role_id": "rid", "secret_id": "sid"}

    def login(self, creds: dict):
        assert creds == {"role_id": "rid", "secret_id": "sid"}
        return self.mgr_tok

    def expect_forbidden(self, method: str, path: str, token: str):
        assert token in self.revoked_tokens, f"Token {token} měl být již revokován"

    def request(self, method: str, path: str, body=None, token=None):
        self.calls.append((method, path, token))
        if path == "auth/token/revoke-self" and method == "POST":
            if token:
                self.revoked_tokens.append(token)
            return {}
        if path == "sys/generate-root-token/attempt" and method == "POST":
            assert token == self.mgr_tok
            return {"data": {"nonce": "gr-nonce", "required": 3, "otp": self.otp}}
        if path == "sys/generate-root-token/update" and method == "POST":
            assert token == self.mgr_tok
            key = body["key"]
            assert key in self.old_shares
            if not hasattr(self, "_gr_seen"):
                self._gr_seen = []
            self._gr_seen.append(key)
            done = len(self._gr_seen) == 3
            raw = self.root_tok.encode("utf-8")
            xored = bytes(a ^ b for a, b in zip(raw, self.otp.encode("ascii"), strict=True))
            return {
                "data": {
                    "complete": done,
                    "encoded_token": base64.b64encode(xored).decode("ascii") if done else "",
                }
            }

        assert token == self.root_tok, f"Neočekávaný token pro {method} {path}: {token}"

        if path == "sys/rotate/recovery/init" and method == "DELETE":
            self.cancelled_rotations += 1
            return {}
        if path == "sys/rotate/recovery/verify" and method == "DELETE":
            return {}
        if path == "sys/rotate/recovery/init" and method == "POST":
            assert body == {"secret_shares": 5, "secret_threshold": 3, "require_verification": True}
            self._rot_seen = []
            return {"data": {"nonce": "rot-nonce", "required": 3, "started": True}}
        if path == "sys/rotate/recovery/update" and method == "POST":
            assert body["nonce"] == "rot-nonce"
            assert body["key"] in self.old_shares
            self._rot_seen.append(body["key"])
            done = len(self._rot_seen) == 3
            if not done:
                return {"data": {"complete": False, "progress": len(self._rot_seen), "required": 3}}
            return {
                "data": {
                    "complete": True,
                    "keys_base64": list(self.new_shares),
                    "verification_required": self.require_verification,
                    "verification_nonce": "ver-nonce" if self.require_verification else "",
                }
            }
        if path == "sys/rotate/recovery/verify" and method == "POST":
            assert body["nonce"] == "ver-nonce"
            assert body["key"] in self.new_shares
            self.verify_progress += 1
            done = self.verify_progress == 3
            if done:
                self.committed = True
            return {"data": {"complete": done, "nonce": "ver-nonce"}}

        raise AssertionError(f"Neznámé volání OpenBao: {method} {path}")


class _FakeTty:
    """Obousměrná simulace `/dev/tty` se samostatným vstupem a výstupem."""

    def __init__(self, input_text: str) -> None:
        self._in = io.StringIO(input_text)
        self._out = io.StringIO()

    def readline(self) -> str:
        return self._in.readline()

    def write(self, s: str) -> int:
        return self._out.write(s)

    def flush(self) -> None:
        self._out.flush()

    def getvalue(self) -> str:
        return self._out.getvalue()


class TestCeremonialOpenBao(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_module()

    def test_non_tty_interactive_fails_closed(self) -> None:
        with (
            patch.object(sys.stdin, "isatty", return_value=False),
            patch.object(sys.stdout, "isatty", return_value=False),
        ):
            with self.assertRaises(self.mod.CeremonyError):
                self.mod.require_interactive_tty()

    def test_owner_tty_verification_accepts_exact_suffixes_and_phrase(self) -> None:
        keys = [f"SHARE-{i}-AB{i}9" for i in range(1, 6)]
        tty_buf = _FakeTty("AB19\nAB59\nPOTVRZUJI ULOZENI\n")
        ok = self.mod.prompt_owner_verification(tty_buf, keys)
        self.assertTrue(ok)
        rendered = tty_buf.getvalue()
        for k in keys:
            self.assertIn(k, rendered)

    def test_owner_tty_verification_rejects_cancel_and_never_confirms(self) -> None:
        keys = [f"SHARE-{i}-AB{i}9" for i in range(1, 6)]
        tty_buf = _FakeTty("WRONG\nAB59\nPOTVRZUJI ULOZENI\nZRUSIT\n")
        ok = self.mod.prompt_owner_verification(tty_buf, keys)
        self.assertFalse(ok)

    def test_hq_rotate_commit_verifies_shreds_and_revokes_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_p = _FakeOpenBaoMod(tmp_path)
            cms_file = tmp_path / "obnova-podily.cms"
            cms_file.write_bytes(b"encrypted-cms")
            shredded: list[Path] = []
            mem_calls: list[bool] = []

            in_stream = io.StringIO(
                json.dumps({"shares": fake_p.old_shares[:3]}) + "\n" + json.dumps({"action": "commit"}) + "\n"
            )
            out_stream = io.StringIO()

            with patch.object(self.mod.ssl, "create_default_context", return_value=object()):
                rc = self.mod.hq_rotate_session(
                    fake_p,
                    in_stream,
                    out_stream,
                    cms_path=cms_file,
                    shred_fn=lambda p: shredded.append(p),
                    memory_update_fn=lambda: (mem_calls.append(True) or True),
                )
            self.assertEqual(rc, 0)
            lines = [json.loads(line) for line in out_stream.getvalue().splitlines() if line.strip()]
            self.assertEqual(lines[0]["event"], "new_shares")
            self.assertEqual(lines[0]["keys"], fake_p.new_shares)
            self.assertTrue(lines[0]["verification_required"])
            self.assertEqual(lines[1], {"event": "committed", "memory_updated": True})

            self.assertTrue(fake_p.committed)
            self.assertEqual(fake_p.verify_progress, 3)
            self.assertEqual(shredded, [cms_file])
            self.assertEqual(mem_calls, [True])
            self.assertIn(fake_p.root_tok, fake_p.revoked_tokens)
            self.assertIn(fake_p.mgr_tok, fake_p.revoked_tokens)

    def test_hq_rotate_abort_cancels_rotation_keeps_cms_and_revokes_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_p = _FakeOpenBaoMod(tmp_path)
            cms_file = tmp_path / "obnova-podily.cms"
            cms_file.write_bytes(b"encrypted-cms")
            shredded: list[Path] = []

            in_stream = io.StringIO(
                json.dumps({"shares": fake_p.old_shares[:3]}) + "\n" + json.dumps({"action": "abort"}) + "\n"
            )
            out_stream = io.StringIO()

            with patch.object(self.mod.ssl, "create_default_context", return_value=object()):
                rc = self.mod.hq_rotate_session(
                    fake_p,
                    in_stream,
                    out_stream,
                    cms_path=cms_file,
                    shred_fn=lambda p: shredded.append(p),
                    memory_update_fn=lambda: True,
                )
            self.assertEqual(rc, 1)
            lines = [json.loads(line) for line in out_stream.getvalue().splitlines() if line.strip()]
            self.assertEqual(lines[0]["event"], "new_shares")
            self.assertEqual(lines[1], {"event": "aborted"})
            self.assertFalse(fake_p.committed)
            self.assertEqual(fake_p.verify_progress, 0)
            self.assertEqual(shredded, [])
            self.assertTrue(cms_file.is_file())
            self.assertGreaterEqual(fake_p.cancelled_rotations, 2)
            self.assertIn(fake_p.root_tok, fake_p.revoked_tokens)
            self.assertIn(fake_p.mgr_tok, fake_p.revoked_tokens)

    def test_over_paperclip_strip_verified_memory_section(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "over_paperclip_test", ROOT / "nasazeni" / "test" / "zalohy" / "over_paperclip.py"
        )
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        base = "# Instrukce agenta\nPravidlo 1.\n"
        self.assertEqual(mod.strip_verified_memory_section(base), base.encode("utf-8"))

        canonical_footer = (
            "\n## 7. Sdílená firemní paměť (MCP nástroj `memory`)\n\n"
            "Pro práci se sdílenou firemní CoALA pamětí používej výhradně MCP nástroj `memory` (`polarita-brana-mcp`):\n"
            "- `recent_episodes` / `search_episodes` — vyhledání čerstvých epizod "
            "(rozhodnutí, tikety, systémové události; surové `voice_call` jsou přístupné jen oprávněným řídicím kancelářím `11`, `16`, `17`).\n"
            "- `search_facts` — dotaz na aktuální i historická bi-temporální fakta firmy/kanceláře.\n"
            "- `record_fact` — uložení nového ověřeného faktu (`subject`, `predicate`, `object_value`) do paměti své kanceláře.\n"
        )
        combined = base + "\n" + canonical_footer
        self.assertEqual(mod.strip_verified_memory_section(combined), base.encode("utf-8"))

        tampered = combined.replace("kanceláře.", "jiného.")
        with self.assertRaises(RuntimeError):
            mod.strip_verified_memory_section(tampered)

    def test_require_interactive_tty_works_on_real_non_seekable_pty(self) -> None:
        master_fd, slave_fd = pty.openpty()
        try:
            slave_name = os.ttyname(slave_fd)
            with (
                patch.object(sys.stdin, "isatty", return_value=True),
                patch.object(sys.stdout, "isatty", return_value=True),
            ):
                tty_io = self.mod.require_interactive_tty(tty_path=slave_name)
                try:
                    tty_io.write("TEST_PROMPT\n")
                    tty_io.flush()
                    out = os.read(master_fd, 64)
                    self.assertIn(b"TEST_PROMPT", out)
                    os.write(master_fd, b"POTVRZUJI ULOZENI\n")
                    self.assertEqual(tty_io.readline().strip(), "POTVRZUJI ULOZENI")
                finally:
                    tty_io.close()
        finally:
            os.close(slave_fd)
            os.close(master_fd)


if __name__ == "__main__":
    unittest.main()
