#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Přejímací jednotkové testy (unittest, stdlib) pro N24 (voice retention fail-closed) a N26 (off-site Restic).

Testované moduly:
  - nasazeni/produkce/polarita-voice-retention.py
  - nasazeni/produkce/offsite-restic-sync.py
"""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
PROD_DIR = ROOT / "nasazeni" / "produkce"
ZALOHY_DIR = ROOT / "nasazeni" / "test" / "zalohy"
RETENTION_PY = PROD_DIR / "polarita-voice-retention.py"
OFFSITE_PY = PROD_DIR / "offsite-restic-sync.py"
SBER_PY = ZALOHY_DIR / "sber.py"
OBNOV_PY = ZALOHY_DIR / "obnov.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul z {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


retention = _load_module("polarita_voice_retention_n24", RETENTION_PY)
offsite = _load_module("polarita_offsite_restic_sync_n26", OFFSITE_PY)


class TestVoiceRetentionFailClosedN24(unittest.TestCase):
    """N24: Nečitelná, poškozená nebo chybějící metadata nikdy nesmí vést ke smazání nahrávky."""

    def test_01_corrupt_missing_and_incomplete_metadata_over_90_days_fail_closed_then_repair(self) -> None:
        now = datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc)
        old_dt = now - timedelta(days=105)
        old_ts = old_dt.timestamp()

        with tempfile.TemporaryDirectory(prefix="polarita_n24_") as tmp:
            root = Path(tmp)
            spool_dir = root / "voice-spool"
            transcripts_dir = root / "voice-transcripts"
            legal_archive_dir = root / "voice-legal-archive"
            spool_dir.mkdir()
            transcripts_dir.mkdir()

            # 1. Hovor s poškozeným (nečitelným) JSON metadatem, starý 105 dnů (> 90 dnů)
            cid_corrupt = "call-105d-corrupt"
            corrupt_in = spool_dir / f"{cid_corrupt}-in.wav"
            corrupt_out = spool_dir / f"{cid_corrupt}-out.wav"
            corrupt_meta = transcripts_dir / f"{cid_corrupt}.fect3d.json"
            corrupt_in.write_bytes(b"RIFF-AUDIO-IN-CORRUPT")
            corrupt_out.write_bytes(b"RIFF-AUDIO-OUT-CORRUPT")
            corrupt_meta.write_text("{broken json: [unterminated", encoding="utf-8")
            for p in (corrupt_in, corrupt_out, corrupt_meta):
                os.utime(p, (old_ts, old_ts))

            # 2. Hovor zcela bez souboru metadat, starý 105 dnů
            cid_missing = "call-105d-no-meta"
            missing_wav = spool_dir / f"{cid_missing}-in.wav"
            missing_wav.write_bytes(b"RIFF-AUDIO-NO-META")
            os.utime(missing_wav, (old_ts, old_ts))

            # 3. Hovor s neúplným JSON (chybí explicitní booleovský příznak legal_hold), starý 105 dnů
            cid_incomplete = "call-105d-incomplete"
            inc_wav = spool_dir / f"{cid_incomplete}-in.wav"
            inc_meta = transcripts_dir / f"{cid_incomplete}.fect3d.json"
            inc_wav.write_bytes(b"RIFF-AUDIO-INCOMPLETE")
            inc_meta.write_text(
                json.dumps({"call_id": cid_incomplete, "generated_at": old_dt.isoformat()}),
                encoding="utf-8",
            )
            for p in (inc_wav, inc_meta):
                os.utime(p, (old_ts, old_ts))

            # Běh 1 (před opravou): VŠECHNY 3 záznamy MUSÍ být zadrženy FAIL-CLOSED, 0 smazaných souborů!
            rep1 = retention.run_retention(
                spool_dir=spool_dir,
                transcripts_dir=transcripts_dir,
                legal_archive_dir=legal_archive_dir,
                retention_days=90,
                dry_run=False,
                now_ts=now.timestamp(),
            )
            self.assertEqual(rep1["executed"]["deleted_files_count"], 0)
            self.assertEqual(rep1["hold_errors_count"], 3)
            self.assertEqual(rep1["plan"]["summary"]["hold_metadata_error"], 3)
            self.assertEqual(rep1["plan"]["summary"]["delete_expired"], 0)
            alert_ids = {a["call_id"] for a in rep1["alerts"]}
            self.assertEqual(alert_ids, {cid_corrupt, cid_missing, cid_incomplete})
            self.assertTrue(all(a["code"] == "METADATA_UNREADABLE_HOLD" for a in rep1["alerts"]))

            for p in (corrupt_in, corrupt_out, corrupt_meta, missing_wav, inc_wav, inc_meta):
                self.assertTrue(p.exists(), f"FAIL-CLOSED porušen — soubor byl smazán: {p}")

            # CLI vrátí nenulový návratový kód (2) při přítomnosti zadržených poškozených metadat
            out_buf, err_buf = io.StringIO(), io.StringIO()
            with redirect_stdout(out_buf), redirect_stderr(err_buf):
                rc_err = retention.main([
                    "--spool-dir", str(spool_dir),
                    "--transcripts-dir", str(transcripts_dir),
                    "--legal-archive-dir", str(legal_archive_dir),
                    "--retention-days", "90",
                    "--dry-run",
                ])
            self.assertEqual(rc_err, 2)
            self.assertIn("FAIL-CLOSED", err_buf.getvalue())

            # Oprava metadat:
            # - cid_corrupt -> opraveno na platný JSON s legal_hold=False (má se smazat)
            corrupt_meta.write_text(
                json.dumps({
                    "schema": "polarita.fect3d.v1",
                    "generated_at": old_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "call_id": cid_corrupt,
                    "legal_hold": False,
                    "C": {"legal_hold": False},
                }),
                encoding="utf-8",
            )
            # - cid_missing -> doplněna platná metadata s legal_hold=True (má se neměnně archivovat, NE smazat)
            missing_meta = transcripts_dir / f"{cid_missing}.fect3d.json"
            missing_meta.write_text(
                json.dumps({
                    "schema": "polarita.fect3d.v1",
                    "generated_at": old_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "call_id": cid_missing,
                    "legal_hold": True,
                    "C": {"legal_hold": True},
                }),
                encoding="utf-8",
            )
            # - cid_incomplete -> doplněn explicitní legal_hold=False (má se smazat)
            inc_meta.write_text(
                json.dumps({
                    "schema": "polarita.fect3d.v1",
                    "generated_at": old_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "call_id": cid_incomplete,
                    "legal_hold": False,
                }),
                encoding="utf-8",
            )

            # Běh 2 (po opravě metadat): expirované bez legal_hold se smažou, legal_hold=True se archivuje!
            rep2 = retention.run_retention(
                spool_dir=spool_dir,
                transcripts_dir=transcripts_dir,
                legal_archive_dir=legal_archive_dir,
                retention_days=90,
                dry_run=False,
                now_ts=now.timestamp(),
            )
            self.assertEqual(rep2["hold_errors_count"], 0)
            self.assertEqual(rep2["alerts"], [])
            self.assertEqual(rep2["plan"]["summary"]["delete_expired"], 2)
            self.assertEqual(rep2["plan"]["summary"]["archive_legal_hold"], 1)
            self.assertEqual(rep2["executed"]["deleted_files_count"], 5)  # 3 + 2 soubory
            self.assertEqual(rep2["executed"]["archived_count"], 1)

            for deleted_p in (corrupt_in, corrupt_out, corrupt_meta, inc_wav, inc_meta):
                self.assertFalse(deleted_p.exists(), f"Po opravě metadat měl být expirovaný soubor smazán: {deleted_p}")
            self.assertTrue(missing_wav.exists())
            arch_dir = legal_archive_dir / str(old_dt.year) / cid_missing
            self.assertTrue((arch_dir / "SHA256SUMS").is_file())
            self.assertEqual(stat.S_IMODE((arch_dir / "SHA256SUMS").stat().st_mode), 0o444)


class TestOffsiteResticSyncN26(unittest.TestCase):
    """N26: Kontrola prázdného seznamu, čerstvosti (<= 36 h), přítomnosti lokálního snímku a rozsahu souhlasů/auditu."""

    def setUp(self) -> None:
        self.now = datetime(2026, 12, 9, 6, 0, 0, tzinfo=timezone.utc)
        self.fresh_time = (self.now - timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%S.123456789Z")
        self.stale_time = (self.now - timedelta(hours=40)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.local_snap_id = "a" * 64
        self.remote_copy_id = "b" * 64
        self.valid_ls_stdout = "\n".join([
            json.dumps({"struct_type": "snapshot", "id": self.remote_copy_id}),
            json.dumps({"struct_type": "node", "type": "dir", "path": "/muj-profil", "size": 0}),
            json.dumps({"struct_type": "node", "type": "file", "path": "/muj-profil/state.db", "size": 28672}),
            json.dumps({"struct_type": "node", "type": "file", "path": "/muj-profil/audit.jsonl", "size": 4303}),
        ])

    def _run_mocked_sync(
        self,
        *,
        local_snaps: list[dict],
        remote_snaps: list[dict],
        ls_stdout: str = "",
        ls_returncode: int = 0,
        max_age_hours: float = 36.0,
        required_paths: tuple[str, ...] = offsite.DEFAULT_REQUIRED_SCOPE_PATHS,
    ) -> tuple[int, dict, Path]:
        def fake_restic(_ca: str, env: dict[str, str], args: list[str], _check: bool) -> subprocess.CompletedProcess[str]:
            repo = env.get("RESTIC_REPOSITORY", "")
            cmd = args[0]
            if cmd == "copy":
                return subprocess.CompletedProcess(args, 0, stdout="copied\n", stderr="")
            if cmd == "snapshots":
                payload = local_snaps if repo == "local-repo" else remote_snaps
                return subprocess.CompletedProcess(args, 0, stdout=json.dumps(payload), stderr="")
            if cmd == "ls":
                return subprocess.CompletedProcess(args, ls_returncode, stdout=ls_stdout, stderr="" if ls_returncode == 0 else "ls error")
            raise AssertionError(f"Nečekaný restic příkaz: {args}")

        tmp_dir = Path(tempfile.mkdtemp(prefix="polarita_n26_"))
        self.addCleanup(lambda: (tmp_dir / "receipt.json").unlink(missing_ok=True) or tmp_dir.rmdir())
        receipt_path = tmp_dir / "receipt.json"
        rc, report = offsite.run_offsite_sync(
            combined_ca="/tmp/dummy-ca.pem",
            remote_env={"RESTIC_REPOSITORY": "remote-repo"},
            local_env={"RESTIC_REPOSITORY": "local-repo"},
            copy_env={"RESTIC_REPOSITORY": "remote-repo", "RESTIC_FROM_REPOSITORY": "local-repo"},
            cert_sha="0" * 64,
            receipt_file=receipt_path,
            max_age_hours=max_age_hours,
            required_paths=required_paths,
            now_utc=self.now,
            restic_runner=fake_restic,
        )
        return rc, report, receipt_path

    def test_01_fails_when_remote_snapshot_list_is_empty(self) -> None:
        local = [{"id": self.local_snap_id, "time": self.fresh_time, "paths": ["/srv/polarita/backups/stage-tmp"]}]
        rc, report, receipt_path = self._run_mocked_sync(local_snaps=local, remote_snaps=[])
        self.assertEqual(rc, 1)
        self.assertFalse(report["ok"])
        self.assertEqual(report["status"], "FAILED")
        codes = {e["code"] for e in report["errors"]}
        self.assertIn("REMOTE_SNAPSHOTS_EMPTY", codes)
        self.assertIn("LATEST_LOCAL_SNAPSHOT_MISSING_ON_REMOTE", codes)
        self.assertFalse(receipt_path.exists())

    def test_02_fails_when_latest_remote_snapshot_is_stale_over_36h(self) -> None:
        local = [{"id": self.local_snap_id, "time": self.stale_time, "paths": ["/srv/polarita/backups/stage-tmp"]}]
        remote = [{
            "id": self.remote_copy_id,
            "original": self.local_snap_id,
            "time": self.stale_time,
            "paths": ["/srv/polarita/backups/stage-tmp"],
        }]
        rc, report, receipt_path = self._run_mocked_sync(
            local_snaps=local,
            remote_snaps=remote,
            ls_stdout=self.valid_ls_stdout,
            max_age_hours=36.0,
        )
        self.assertEqual(rc, 1)
        self.assertFalse(report["ok"])
        self.assertEqual(report["status"], "FAILED")
        self.assertEqual([e["code"] for e in report["errors"]], ["REMOTE_SNAPSHOT_STALE"])
        self.assertGreater(report["stari_snimku_hodin"], 36.0)
        self.assertFalse(receipt_path.exists())

    def test_03_fails_when_latest_local_snapshot_id_missing_from_remote(self) -> None:
        older_id = "c" * 64
        local = [
            {"id": older_id, "time": (self.now - timedelta(hours=10)).strftime("%Y-%m-%dT%H:%M:%SZ"), "paths": ["/srv/polarita/backups/stage-tmp"]},
            {"id": self.local_snap_id, "time": self.fresh_time, "paths": ["/srv/polarita/backups/stage-tmp"]},
        ]
        remote = [
            {
                "id": self.remote_copy_id,
                "original": older_id,
                "time": (self.now - timedelta(hours=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "paths": ["/srv/polarita/backups/stage-tmp"],
            }
        ]
        rc, report, receipt_path = self._run_mocked_sync(
            local_snaps=local,
            remote_snaps=remote,
            ls_stdout=self.valid_ls_stdout,
        )
        self.assertEqual(rc, 1)
        self.assertFalse(report["ok"])
        self.assertFalse(report["lokalni_snimek_replikovan"])
        self.assertEqual([e["code"] for e in report["errors"]], ["LATEST_LOCAL_SNAPSHOT_MISSING_ON_REMOTE"])
        self.assertFalse(receipt_path.exists())

    def test_04_fails_when_consent_or_audit_path_is_missing_from_backup_scope(self) -> None:
        local = [{"id": self.local_snap_id, "time": self.fresh_time, "paths": ["/srv/polarita/backups/postgres"]}]
        remote = [{
            "id": self.remote_copy_id,
            "original": self.local_snap_id,
            "time": self.fresh_time,
            "paths": ["/srv/polarita/backups/postgres"],
        }]
        ls_only_pg = "\n".join([
            json.dumps({"struct_type": "snapshot", "id": self.remote_copy_id}),
            json.dumps({"struct_type": "node", "type": "file", "path": "/cluster.sql.gz", "size": 1024}),
            json.dumps({"struct_type": "node", "type": "file", "path": "/legal-archive/call-1.wav", "size": 2048}),
        ])
        rc, report, receipt_path = self._run_mocked_sync(local_snaps=local, remote_snaps=remote, ls_stdout=ls_only_pg)
        self.assertEqual(rc, 1)
        self.assertFalse(report["ok"])
        self.assertFalse(report["scope_verified"])
        self.assertEqual([e["code"] for e in report["errors"]], ["MISSING_REQUIRED_BACKUP_PATHS"])
        self.assertIn("/var/lib/polarita-muj-profil/state.db", report["missing_paths"])
        self.assertIn("/var/lib/polarita-muj-profil/audit.jsonl", report["missing_paths"])
        self.assertFalse(receipt_path.exists())

    def test_05_fails_when_snapshot_only_lists_parent_directory_or_zero_size_files(self) -> None:
        """N26: Pouhý rodičovský adresář (/var/lib/polarita-muj-profil, type=='dir') ani 0B soubor NESMÍ projít."""
        local = [{"id": self.local_snap_id, "time": self.fresh_time, "paths": ["/srv/polarita/backups", "/var/lib/polarita-muj-profil"]}]
        remote = [{
            "id": self.remote_copy_id,
            "original": self.local_snap_id,
            "time": self.fresh_time,
            "paths": ["/srv/polarita/backups", "/var/lib/polarita-muj-profil"],
        }]

        # A) restic ls vypíše jen nadřazený adresář (type == "dir")
        ls_only_dir = "\n".join([
            json.dumps({"struct_type": "snapshot", "id": self.remote_copy_id}),
            json.dumps({"struct_type": "node", "type": "dir", "path": "/var/lib/polarita-muj-profil", "size": 0}),
            json.dumps({"struct_type": "node", "type": "dir", "path": "/muj-profil", "size": 4096}),
        ])
        rc_dir, rep_dir, receipt_dir = self._run_mocked_sync(local_snaps=local, remote_snaps=remote, ls_stdout=ls_only_dir)
        self.assertEqual(rc_dir, 1)
        self.assertFalse(rep_dir["ok"])
        self.assertFalse(rep_dir["scope_verified"])
        self.assertEqual([e["code"] for e in rep_dir["errors"]], ["MISSING_REQUIRED_BACKUP_PATHS"])
        self.assertIn("/var/lib/polarita-muj-profil/state.db", rep_dir["missing_paths"])
        self.assertIn("/var/lib/polarita-muj-profil/audit.jsonl", rep_dir["missing_paths"])
        self.assertFalse(receipt_dir.exists())

        # B) soubory mají size == 0 -> MUSÍ selhat
        ls_zero_size = "\n".join([
            json.dumps({"struct_type": "node", "type": "file", "path": "/muj-profil/state.db", "size": 0}),
            json.dumps({"struct_type": "node", "type": "file", "path": "/muj-profil/audit.jsonl", "size": 0}),
        ])
        rc_zero, rep_zero, _ = self._run_mocked_sync(local_snaps=local, remote_snaps=remote, ls_stdout=ls_zero_size)
        self.assertEqual(rc_zero, 1)
        self.assertFalse(rep_zero["ok"])
        self.assertEqual([e["code"] for e in rep_zero["errors"]], ["MISSING_REQUIRED_BACKUP_PATHS"])

        # C) pouze jeden ze dvou souborů (chybí audit.jsonl) -> MUSÍ selhat
        ls_partial = "\n".join([
            json.dumps({"struct_type": "node", "type": "file", "path": "/muj-profil/state.db", "size": 28672}),
        ])
        rc_part, rep_part, _ = self._run_mocked_sync(local_snaps=local, remote_snaps=remote, ls_stdout=ls_partial)
        self.assertEqual(rc_part, 1)
        self.assertEqual(rep_part["missing_paths"], ["/var/lib/polarita-muj-profil/audit.jsonl"])

        # D) selhání samotného `restic ls` -> MUSÍ selhat
        rc_ls_err, rep_ls_err, _ = self._run_mocked_sync(local_snaps=local, remote_snaps=remote, ls_returncode=1)
        self.assertEqual(rc_ls_err, 1)
        codes_err = {e["code"] for e in rep_ls_err["errors"]}
        self.assertIn("REMOTE_SNAPSHOT_LS_FAILED", codes_err)
        self.assertIn("MISSING_REQUIRED_BACKUP_PATHS", codes_err)

    def test_06_succeeds_for_fresh_replicated_snapshot_with_verified_non_empty_files(self) -> None:
        # Scénář A: Staged sběr ze sber.py (/muj-profil/state.db + /muj-profil/audit.jsonl)
        local = [{"id": self.local_snap_id, "time": self.fresh_time, "paths": ["/srv/polarita/backups/stage-tmp"]}]
        remote = [{
            "id": self.remote_copy_id,
            "original": self.local_snap_id,
            "time": self.fresh_time,
            "paths": ["/srv/polarita/backups/stage-tmp"],
        }]
        rc, report, receipt_path = self._run_mocked_sync(
            local_snaps=local,
            remote_snaps=remote,
            ls_stdout=self.valid_ls_stdout,
        )
        self.assertEqual(rc, 0, msg=report)
        self.assertTrue(report["ok"])
        self.assertEqual(report["status"], "OK")
        self.assertTrue(report["lokalni_snimek_replikovan"])
        self.assertTrue(report["scope_verified"])
        self.assertEqual(report["missing_paths"], [])
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["verified_required_files"]["/var/lib/polarita-muj-profil/state.db"]["size"], 28672)
        self.assertEqual(report["verified_required_files"]["/var/lib/polarita-muj-profil/audit.jsonl"]["size"], 4303)
        self.assertTrue(receipt_path.is_file())
        saved_receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(saved_receipt["posledni_snimek_id"], self.remote_copy_id)
        self.assertEqual(saved_receipt["posledni_snimek_original"], self.local_snap_id)
        self.assertEqual(saved_receipt["posledni_lokalni_snimek_id"], self.local_snap_id)
        self.assertEqual(len(saved_receipt["replikovane_snimky"]), 1)
        self.assertEqual(saved_receipt["replikovane_snimky"][0]["original"], self.local_snap_id)

        # Scénář B: Přímé cesty /var/lib/polarita-muj-profil/{state.db,audit.jsonl} jako type=="file", size > 0
        ls_direct = "\n".join([
            json.dumps({"struct_type": "node", "type": "file", "path": "/var/lib/polarita-muj-profil/state.db", "size": 16384}),
            json.dumps({"struct_type": "node", "type": "file", "path": "/var/lib/polarita-muj-profil/audit.jsonl", "size": 512}),
        ])
        rc2, report2, _ = self._run_mocked_sync(
            local_snaps=local,
            remote_snaps=remote,
            ls_stdout=ls_direct,
        )
        self.assertEqual(rc2, 0, msg=report2)
        self.assertTrue(report2["ok"])
        self.assertTrue(report2["scope_verified"])

    def test_07_sber_collect_muj_profil_online_backup_and_obnov_verify(self) -> None:
        """N26: sber.py provede SQLite online backup state.db + kopii audit.jsonl a obnov.py ověří integritu a věcný záznam."""
        stub_pristup = types.ModuleType("pristup")
        stub_pristup.CA = "/tmp/ca"
        stub_pristup.REPO = "rest:https://127.0.0.1:8443/test/"
        stub_pristup.credential = lambda _n: "dummy"
        stub_znalosti = types.ModuleType("znalosti")
        stub_znalosti.DOCS = ()
        stubs = {
            "pristup": stub_pristup,
            "infrastruktura": types.ModuleType("infrastruktura"),
            "inzenyring": types.ModuleType("inzenyring"),
            "provoz": types.ModuleType("provoz"),
            "obnova": types.ModuleType("obnova"),
            "znalosti": stub_znalosti,
        }
        with patch.dict(sys.modules, stubs):
            sber_mod = _load_module("polarita_sber_n26_test", SBER_PY)
            with patch.dict(sys.modules, {"sber": sber_mod}):
                obnov_mod = _load_module("polarita_obnov_n26_test", OBNOV_PY)

        with tempfile.TemporaryDirectory(prefix="polarita_sber_mp_") as tmp:
            root = Path(tmp)
            src_dir = root / "src-muj-profil"
            stage_root = root / "stage"
            src_dir.mkdir()
            stage_root.mkdir()

            # Naplnění SQLite state.db s tabulkou souhlasů + audit.jsonl
            con = sqlite3.connect(str(src_dir / "state.db"))
            try:
                con.executescript(
                    """
                    CREATE TABLE sip_qr_tokens (token TEXT PRIMARY KEY, employee_id TEXT NOT NULL);
                    CREATE TABLE onboarding_invites (token TEXT PRIMARY KEY, employee_id TEXT NOT NULL);
                    CREATE TABLE call_recording_consents (
                        employee_id TEXT PRIMARY KEY,
                        email TEXT NOT NULL,
                        consented_at TEXT NOT NULL
                    );
                    INSERT INTO call_recording_consents (employee_id, email, consented_at)
                    VALUES ('1001', 'jednatel@polarita.test', '2026-12-03T18:23:00+00:00');
                    """
                )
                con.commit()
            finally:
                con.close()

            (src_dir / "audit.jsonl").write_text(
                json.dumps({"ts": "2026-12-03T18:23:00+00:00", "event": "consent_recorded", "employee_id": "1001"}) + "\n",
                encoding="utf-8",
            )

            collected = sber_mod.collect_muj_profil(stage_root, source_dir=src_dir)
            self.assertGreater(collected["state_bytes"], 0)
            self.assertGreater(collected["audit_bytes"], 0)
            self.assertEqual(collected["audit_records"], 1)
            self.assertTrue((stage_root / "muj-profil" / "state.db").is_file())
            self.assertTrue((stage_root / "muj-profil" / "audit.jsonl").is_file())

            verified = obnov_mod.verify_restored_muj_profil(stage_root / "muj-profil")
            self.assertTrue(verified["muj_profil_overeno"])
            self.assertEqual(verified["muj_profil_souhlasy_pocet"], 1)
            self.assertEqual(verified["muj_profil_audit_zaznamu"], 1)
            self.assertEqual(verified["posledni_audit_utc"], "2026-12-03T18:23:00+00:00")

            # Chybějící audit.jsonl -> sber.collect_muj_profil selže fail-closed
            (src_dir / "audit.jsonl").unlink()
            with self.assertRaises(RuntimeError):
                sber_mod.collect_muj_profil(root / "stage-fail", source_dir=src_dir)


if __name__ == "__main__":
    unittest.main()
