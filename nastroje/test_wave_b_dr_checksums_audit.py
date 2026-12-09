#!/usr/bin/env python3
"""Regresní testy pro Wave B (Polarita-4.6): N25 (reálné DR důkazy), N29 (e2e/ sada S6), N30 (SHA-256 binárky) a N23 (npm audit).

Spuštění:
  /tmp/ci-venv/bin/python3 -m unittest -v nastroje/test_wave_b_dr_checksums_audit.py
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import importlib.util
import inspect
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PROD_DIR = ROOT / "nasazeni" / "produkce"
NASTROJE_DIR = ROOT / "nastroje"
E2E_DIR = ROOT / "e2e"

E2E_V4_SCRIPT = PROD_DIR / "overeni-vlna4-master-plan-e2e.py"
CF_TUNNEL_SCRIPT = PROD_DIR / "zapni-cloudflare-tunel.py"
RESTIC_WIN_PS1 = PROD_DIR / "offsite-restic-windows.ps1"
S6_BUILDER_SCRIPT = PROD_DIR / "polarita_manual_builder_s6.py"
S6_WORKFLOW = ROOT / ".gitea" / "workflows" / "polarita-s6-ziva-prirucka.yml"
NPM_AUDIT_DOC = ROOT / "dokumenty" / "bezpecnost-npm-audit-4.6.md"

REF_NOW_UTC = datetime(2026, 12, 9, 18, 0, 0, tzinfo=timezone.utc)
VALID_SNAP = "b" * 64


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul z {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _write_json(path: Path, payload: dict) -> Path:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


class TestWaveBRealDrEvidenceN25(unittest.TestCase):
    """N25: Ověření reálných DR důkazů obnovy a off-site zálohy (bez simulace a bez tvrdého 2.5 min RPO)."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.dr_mod = _load_module("wave_b_overeni_vlna4", E2E_V4_SCRIPT)

    def test_no_hardcoded_simulated_rpo_in_script(self) -> None:
        src = E2E_V4_SCRIPT.read_text(encoding="utf-8")
        drill_src = inspect.getsource(self.dr_mod.run_dr_restore_drill)
        self.assertNotIn("wal_pitr_lag_minutes", src)
        self.assertNotIn("2.5", drill_src)
        self.assertIn("/srv/polarita/infra/restic-test/posledni-overena-obnova.json", src)
        self.assertIn("/srv/polarita/infra/restic-test/posledni-offsite-zaloha.json", src)

    def test_fresh_verified_restore_and_offsite_pass_with_real_computed_rpo_rto(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            restore_p = _write_json(
                root / "posledni-overena-obnova.json",
                {
                    "restic_snapshot": VALID_SNAP,
                    "vek_zalohy_s": 192,
                    "obnova_s": 1939,
                    "dokonceno_utc": "2026-12-08T15:44:47+00:00",
                },
            )
            offsite_p = _write_json(
                root / "posledni-offsite-zaloha.json",
                {
                    "ok": True,
                    "status": "OK",
                    "cas_utc": "2026-12-09T16:54:16Z",
                    "pocet_snimku": 13,
                    "posledni_snimek_id": VALID_SNAP,
                    "posledni_snimek_cas": "2026-12-09T01:32:47+01:00",
                },
            )
            res = self.dr_mod.run_dr_restore_drill(
                restore_evidence_path=restore_p,
                offsite_evidence_path=offsite_p,
                now_utc=REF_NOW_UTC,
            )
            self.assertTrue(res["passed"])
            self.assertEqual(res["errors"], [])
            self.assertAlmostEqual(res["rpo_measured_minutes"], round(192 / 60.0, 4), places=4)
            self.assertAlmostEqual(res["rto_measured_minutes"], round(1939 / 60.0, 4), places=4)
            self.assertEqual(res["restic_snapshot_id"], VALID_SNAP)
            self.assertEqual(res["offsite_status"], "OK")
            self.assertTrue(res["offsite_verified"])

    def test_missing_or_corrupt_evidence_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            res_missing = self.dr_mod.run_dr_restore_drill(
                restore_evidence_path=root / "none1.json",
                offsite_evidence_path=root / "none2.json",
                now_utc=REF_NOW_UTC,
            )
            self.assertFalse(res_missing["passed"])
            codes = {e["code"] for e in res_missing["errors"]}
            self.assertIn("RESTORE_EVIDENCE_MISSING", codes)
            self.assertIn("OFFSITE_EVIDENCE_MISSING", codes)

            bad_restore = root / "bad-restore.json"
            bad_restore.write_text("{not-json", encoding="utf-8")
            bad_offsite = root / "bad-offsite.json"
            bad_offsite.write_text("[]", encoding="utf-8")
            res_bad = self.dr_mod.run_dr_restore_drill(
                restore_evidence_path=bad_restore,
                offsite_evidence_path=bad_offsite,
                now_utc=REF_NOW_UTC,
            )
            self.assertFalse(res_bad["passed"])
            bad_codes = {e["code"] for e in res_bad["errors"]}
            self.assertIn("RESTORE_EVIDENCE_INVALID_JSON", bad_codes)
            self.assertIn("OFFSITE_EVIDENCE_INVALID_JSON", bad_codes)

    def test_stale_evidence_or_bad_offsite_status_or_slo_breach_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Stale restore (> 168h) + stale offsite snapshot (> 36h)
            r1 = _write_json(
                root / "r1.json",
                {
                    "restic_snapshot": VALID_SNAP,
                    "vek_zalohy_s": 120,
                    "obnova_s": 600,
                    "dokonceno_utc": "2026-12-01T15:00:00+00:00",
                },
            )
            o1 = _write_json(
                root / "o1.json",
                {
                    "ok": True,
                    "status": "OK",
                    "cas_utc": "2026-12-09T17:00:00Z",
                    "pocet_snimku": 5,
                    "posledni_snimek_cas": "2026-12-07T00:00:00Z",
                },
            )
            res1 = self.dr_mod.run_dr_restore_drill(
                restore_evidence_path=r1,
                offsite_evidence_path=o1,
                now_utc=REF_NOW_UTC,
            )
            self.assertFalse(res1["passed"])
            codes1 = {e["code"] for e in res1["errors"]}
            self.assertIn("RESTORE_EVIDENCE_STALE", codes1)
            self.assertIn("OFFSITE_SNAPSHOT_STALE", codes1)

            # 2. Missing status on offsite receipt + RPO/RTO over SLO
            r2 = _write_json(
                root / "r2.json",
                {
                    "restic_snapshot": VALID_SNAP,
                    "vek_zalohy_s": 960,
                    "obnova_s": 3900,
                    "dokonceno_utc": "2026-12-09T10:00:00+00:00",
                },
            )
            o2 = _write_json(
                root / "o2.json",
                {
                    "cas_utc": "2026-12-09T17:00:00Z",
                    "pocet_snimku": 13,
                },
            )
            res2 = self.dr_mod.run_dr_restore_drill(
                restore_evidence_path=r2,
                offsite_evidence_path=o2,
                now_utc=REF_NOW_UTC,
            )
            self.assertFalse(res2["passed"])
            codes2 = {e["code"] for e in res2["errors"]}
            self.assertIn("RPO_SLO_EXCEEDED", codes2)
            self.assertIn("RTO_SLO_EXCEEDED", codes2)
            self.assertIn("OFFSITE_STATUS_NOT_OK", codes2)

            # 3. CLI exit code 1 when evidence is missing
            proc = subprocess.run(
                [
                    sys.executable,
                    str(E2E_V4_SCRIPT),
                    "--json",
                    "--restore-evidence",
                    str(root / "missing-cli-r.json"),
                    "--offsite-evidence",
                    str(root / "missing-cli-o.json"),
                    "--now-utc",
                    REF_NOW_UTC.isoformat(),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(proc.returncode, 1)
            cli_payload = json.loads(proc.stdout)
            self.assertFalse(cli_payload["overall_ok"])
            self.assertFalse(cli_payload["dr_restore_drill"]["passed"])


class TestWaveBS6E2ESuiteN29(unittest.TestCase):
    """N29: Spustitelná kořenová sada e2e/ pro živou příručku S6 odpovídající Gitea workflow."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.s6_mod = _load_module("wave_b_s6_builder", S6_BUILDER_SCRIPT)

    def test_e2e_package_config_and_six_process_specs_exist(self) -> None:
        self.assertTrue(E2E_DIR.is_dir(), "Chybí kořenová složka e2e/")
        pkg_path = E2E_DIR / "package.json"
        cfg_path = E2E_DIR / "playwright.config.mjs"
        krok_path = E2E_DIR / "krok.ts"
        self.assertTrue(pkg_path.is_file())
        self.assertTrue(cfg_path.is_file())
        self.assertTrue(krok_path.is_file())

        pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
        self.assertIn("@playwright/test", pkg.get("devDependencies", {}))
        self.assertIn("playwright test", pkg.get("scripts", {}).get("test", ""))

        cfg_text = cfg_path.read_text(encoding="utf-8")
        self.assertIn("POLARITA_E2E_BASE_URL", cfg_text)
        self.assertIn("defineConfig", cfg_text)

        for proc_id, _ in self.s6_mod.COVERED_PROCESSES:
            spec_file = E2E_DIR / f"{proc_id}.spec.ts"
            self.assertTrue(spec_file.is_file(), f"Chybí E2E specifikace pro S6 proces: {spec_file}")

    def test_all_e2e_specs_pass_s6_security_and_boundary_gates(self) -> None:
        specs = {p.name: p.read_text(encoding="utf-8") for p in sorted(E2E_DIR.glob("*.spec.ts"))}
        self.assertGreaterEqual(len(specs), 6)
        findings = self.s6_mod.validate_e2e_boundaries(
            base_url="https://e2e.example.test",
            e2e_specs=specs,
        )
        self.assertEqual(findings, [], f"Bezpečnostní brána S6 našla nálezy v e2e/: {findings}")

        for p in sorted(E2E_DIR.iterdir()):
            if p.is_file():
                pii_findings = self.s6_mod.scan_text_for_pii_and_secrets(
                    p.read_text(encoding="utf-8"),
                    source_label=p.name,
                )
                self.assertEqual(pii_findings, [], f"PII/tajemství v {p.name}: {pii_findings}")

    def test_workflow_invokes_e2e_config_consistently(self) -> None:
        yml = S6_WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("e2e/package.json", yml)
        self.assertIn("e2e/playwright.config.mjs", yml)
        self.assertIn("--config=e2e/playwright.config.mjs", yml)
        self.assertIn("validate_e2e_boundaries", yml)


class TestWaveBBinaryChecksumsN30(unittest.TestCase):
    """N30: Pevně ukotvené verze a povinné ověření SHA-256 před instalací/spuštěním."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.cf_mod = _load_module("wave_b_cf_tunnel", CF_TUNNEL_SCRIPT)

    def test_cloudflared_script_pins_version_and_forbids_unverified_latest(self) -> None:
        src = CF_TUNNEL_SCRIPT.read_text(encoding="utf-8")
        self.assertNotIn("releases/latest/download", src)
        self.assertRegex(self.cf_mod.CLOUDFLARED_VERSION, r"^[0-9]{4}\.[0-9]{1,2}\.[0-9]+$")
        for arch in ("amd64", "arm64"):
            self.assertIn(arch, self.cf_mod.CLOUDFLARED_SHA256)
            self.assertRegex(self.cf_mod.CLOUDFLARED_SHA256[arch], r"^[0-9a-f]{64}$")

        with self.assertRaises(ValueError):
            self.cf_mod.resolve_cloudflared_release(version="latest", arch="amd64")

        with self.assertRaises(ValueError):
            self.cf_mod.resolve_cloudflared_release(version="2026.12.1", arch="amd64", environ={})

        ver, arch, sha, url = self.cf_mod.resolve_cloudflared_release(
            version="2026.12.1",
            expected_sha256="c" * 64,
            arch="arm64",
            environ={},
        )
        self.assertEqual((ver, arch, sha), ("2026.12.1", "arm64", "c" * 64))
        self.assertEqual(
            url,
            "https://github.com/cloudflare/cloudflared/releases/download/2026.12.1/cloudflared-linux-arm64",
        )

    def test_cloudflared_install_passes_on_matching_sha256_and_upgrades_existing(self) -> None:
        good_bytes = b"#!/bin/sh\necho cloudflared-pinned-ok\n"
        good_sha = hashlib.sha256(good_bytes).hexdigest()

        with tempfile.TemporaryDirectory() as tmp:
            bin_path = Path(tmp) / "cloudflared"
            downloads: list[str] = []

            def fake_dl(url: str, dest: Path) -> None:
                downloads.append(url)
                dest.write_bytes(good_bytes)

            # 1. Čistá instalace se shodným SHA-256
            res1 = self.cf_mod.ensure_verified_cloudflared_binary(
                bin_path=bin_path,
                version="2026.11.2",
                expected_sha256=good_sha,
                arch="amd64",
                downloader=fake_dl,
                environ={},
            )
            self.assertEqual(res1["status"], "installed")
            self.assertEqual(res1["sha256"], good_sha)
            self.assertEqual(len(downloads), 1)
            self.assertTrue(bin_path.is_file())
            self.assertEqual(stat.S_IMODE(bin_path.stat().st_mode), 0o755)

            # 2. Idempotentní opakování bez zbytečného stahování
            res2 = self.cf_mod.ensure_verified_cloudflared_binary(
                bin_path=bin_path,
                version="2026.11.2",
                expected_sha256=good_sha,
                arch="amd64",
                downloader=fake_dl,
                environ={},
            )
            self.assertEqual(res2["status"], "verified_existing")
            self.assertEqual(len(downloads), 1)

            # 3. Přechod na novou schválenou verzi ze stávající binárky
            v2_bytes = b"#!/bin/sh\necho cloudflared-v2-ok\n"
            v2_sha = hashlib.sha256(v2_bytes).hexdigest()

            def fake_dl_v2(url: str, dest: Path) -> None:
                downloads.append(url)
                dest.write_bytes(v2_bytes)

            res3 = self.cf_mod.ensure_verified_cloudflared_binary(
                bin_path=bin_path,
                version="2026.12.1",
                expected_sha256=v2_sha,
                arch="amd64",
                downloader=fake_dl_v2,
                environ={},
            )
            self.assertEqual(res3["status"], "installed")
            self.assertEqual(bin_path.read_bytes(), v2_bytes)

    def test_cloudflared_install_fails_closed_and_deletes_temp_on_sha256_mismatch(self) -> None:
        expected_sha = "d" * 64
        tampered_bytes = b"#!/bin/sh\necho TAMPERED\n"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_path = root / "cloudflared"

            def tampered_dl(_url: str, dest: Path) -> None:
                dest.write_bytes(tampered_bytes)

            with self.assertRaises(RuntimeError) as ctx:
                self.cf_mod.ensure_verified_cloudflared_binary(
                    bin_path=bin_path,
                    version="2026.11.2",
                    expected_sha256=expected_sha,
                    arch="amd64",
                    downloader=tampered_dl,
                    environ={},
                )
            self.assertIn("SHA-256", str(ctx.exception))
            self.assertFalse(bin_path.exists(), "Neověřená binárka nesmí být nainstalována.")
            leftovers = list(root.iterdir())
            self.assertEqual(leftovers, [], f"Dočasný soubor po selhání SHA-256 nebyl smazán: {leftovers}")

    def test_windows_restic_script_enforces_pinned_version_and_sha256_before_extract(self) -> None:
        ps1 = RESTIC_WIN_PS1.read_text(encoding="utf-8")
        self.assertIn('$RestServerVersion = "0.14.0"', ps1)
        self.assertIn("98e31e33816861722e0f04c7f56811a3ff2f37e006def217ad6eda8e438c9d82", ps1)
        self.assertIn("b870395b8b51feca23d187cca5993aaf9e4998442e6ab78cce78ee72fc619969", ps1)
        self.assertIn("Get-FileHash -Path $zipPath -Algorithm SHA256", ps1)

        idx_hash = ps1.index("Get-FileHash -Path $zipPath -Algorithm SHA256")
        idx_throw_mismatch = ps1.index("Kontrola SHA-256", idx_hash)
        idx_expand = ps1.index("Expand-Archive -Path $zipPath")
        self.assertLess(idx_hash, idx_throw_mismatch)
        self.assertLess(idx_throw_mismatch, idx_expand)
        self.assertIn("Remove-Item -Force -ErrorAction SilentlyContinue $zipPath", ps1[idx_hash:idx_expand])


class TestWaveBNpmAuditRecordN23(unittest.TestCase):
    """N23: Auditní záznam přesných verzí, dosažitelnosti a bezpečného plánu aktualizace."""

    def test_npm_audit_document_exists_and_respects_kanon(self) -> None:
        self.assertTrue(NPM_AUDIT_DOC.is_file(), "Chybí dokumenty/bezpecnost-npm-audit-4.6.md")
        text = NPM_AUDIT_DOC.read_text(encoding="utf-8")
        for needle in ("better-auth", "1.7.2", "cross-spawn", "7.0.6", "dompurify", "3.4.17", "NEDOSAŽITELNÉ"):
            self.assertIn(needle, text)

        canon = json.loads((NASTROJE_DIR / "kanon.json").read_text(encoding="utf-8"))
        for rule in canon["forbidden"]:
            if rule.get("scope") == "core":
                continue
            self.assertIsNone(
                re.search(rule["pattern"], text),
                f"Dokument porušil pravidlo kanon.json: {rule['reason']}",
            )


if __name__ == "__main__":
    unittest.main()
