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
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PROD_DIR = ROOT / "nasazeni" / "produkce"
RETENTION_PY = PROD_DIR / "polarita-voice-retention.py"
OFFSITE_PY = PROD_DIR / "offsite-restic-sync.py"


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

    def _run_mocked_sync(
        self,
        *,
        local_snaps: list[dict],
        remote_snaps: list[dict],
        ls_stdout: str = "",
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
                return subprocess.CompletedProcess(args, 0, stdout=ls_stdout, stderr="")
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
        local = [{"id": self.local_snap_id, "time": self.fresh_time, "paths": ["/var/lib/polarita-muj-profil"]}]
        rc, report, receipt_path = self._run_mocked_sync(local_snaps=local, remote_snaps=[])
        self.assertEqual(rc, 1)
        self.assertFalse(report["ok"])
        self.assertEqual(report["status"], "FAILED")
        codes = {e["code"] for e in report["errors"]}
        self.assertIn("REMOTE_SNAPSHOTS_EMPTY", codes)
        self.assertIn("LATEST_LOCAL_SNAPSHOT_MISSING_ON_REMOTE", codes)
        self.assertFalse(receipt_path.exists())

    def test_02_fails_when_latest_remote_snapshot_is_stale_over_36h(self) -> None:
        local = [{"id": self.local_snap_id, "time": self.stale_time, "paths": ["/var/lib/polarita-muj-profil"]}]
        remote = [{
            "id": self.remote_copy_id,
            "original": self.local_snap_id,
            "time": self.stale_time,
            "paths": ["/var/lib/polarita-muj-profil"],
        }]
        rc, report, receipt_path = self._run_mocked_sync(local_snaps=local, remote_snaps=remote, max_age_hours=36.0)
        self.assertEqual(rc, 1)
        self.assertFalse(report["ok"])
        self.assertEqual(report["status"], "FAILED")
        self.assertEqual([e["code"] for e in report["errors"]], ["REMOTE_SNAPSHOT_STALE"])
        self.assertGreater(report["stari_snimku_hodin"], 36.0)
        self.assertFalse(receipt_path.exists())

    def test_03_fails_when_latest_local_snapshot_id_missing_from_remote(self) -> None:
        older_id = "c" * 64
        local = [
            {"id": older_id, "time": (self.now - timedelta(hours=10)).strftime("%Y-%m-%dT%H:%M:%SZ"), "paths": ["/var/lib/polarita-muj-profil"]},
            {"id": self.local_snap_id, "time": self.fresh_time, "paths": ["/var/lib/polarita-muj-profil"]},
        ]
        remote = [
            {
                "id": self.remote_copy_id,
                "original": older_id,
                "time": (self.now - timedelta(hours=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "paths": ["/var/lib/polarita-muj-profil"],
            }
        ]
        rc, report, receipt_path = self._run_mocked_sync(local_snaps=local, remote_snaps=remote)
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
            json.dumps({"struct_type": "node", "path": "/cluster.sql.gz"}),
            json.dumps({"struct_type": "node", "path": "/legal-archive/call-1.wav"}),
        ])
        rc, report, receipt_path = self._run_mocked_sync(local_snaps=local, remote_snaps=remote, ls_stdout=ls_only_pg)
        self.assertEqual(rc, 1)
        self.assertFalse(report["ok"])
        self.assertFalse(report["scope_verified"])
        self.assertEqual([e["code"] for e in report["errors"]], ["MISSING_REQUIRED_BACKUP_PATHS"])
        self.assertIn("/var/lib/polarita-muj-profil/state.db", report["missing_paths"])
        self.assertIn("/var/lib/polarita-muj-profil/audit.jsonl", report["missing_paths"])
        self.assertFalse(receipt_path.exists())

    def test_05_succeeds_for_fresh_replicated_snapshot_with_consent_and_audit_paths(self) -> None:
        # Scénář A: Přímé cesty v snapshot["paths"] (rodičovský adresář /var/lib/polarita-muj-profil)
        local = [{"id": self.local_snap_id, "time": self.fresh_time, "paths": ["/srv/polarita/backups", "/var/lib/polarita-muj-profil"]}]
        remote = [{
            "id": self.remote_copy_id,
            "original": self.local_snap_id,
            "time": self.fresh_time,
            "paths": ["/srv/polarita/backups", "/var/lib/polarita-muj-profil"],
        }]
        rc, report, receipt_path = self._run_mocked_sync(local_snaps=local, remote_snaps=remote)
        self.assertEqual(rc, 0, msg=report)
        self.assertTrue(report["ok"])
        self.assertEqual(report["status"], "OK")
        self.assertTrue(report["lokalni_snimek_replikovan"])
        self.assertTrue(report["scope_verified"])
        self.assertEqual(report["missing_paths"], [])
        self.assertEqual(report["errors"], [])
        self.assertTrue(receipt_path.is_file())
        saved_receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(saved_receipt["posledni_snimek_id"], self.remote_copy_id)
        self.assertEqual(saved_receipt["posledni_lokalni_snimek_id"], self.local_snap_id)

        # Scénář B: Staged backup snapshot, kde jsou souhlasy a audit ověřeny přes `restic ls --json`
        remote_staged = [{
            "id": self.local_snap_id,
            "time": self.fresh_time,
            "paths": ["/srv/polarita/backups/stage-tmp"],
        }]
        ls_with_audit = "\n".join([
            json.dumps({"struct_type": "node", "path": "/polarita-muj-profil/state.db"}),
            json.dumps({"struct_type": "node", "path": "/polarita-muj-profil/audit.jsonl"}),
        ])
        rc2, report2, _ = self._run_mocked_sync(
            local_snaps=local,
            remote_snaps=remote_staged,
            ls_stdout=ls_with_audit,
        )
        self.assertEqual(rc2, 0, msg=report2)
        self.assertTrue(report2["ok"])
        self.assertTrue(report2["scope_verified"])


if __name__ == "__main__":
    unittest.main()
