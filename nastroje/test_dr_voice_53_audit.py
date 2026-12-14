#!/usr/bin/env python3
"""Ověřovací testy vlny H-4 (DR obnova, vzdálená údržba, WAL RPO a oddělení hlasových snímků):
- P1-12: Zapisovatelný pracovní prostor týdenní vzdálené údržby bez rozvolnění zabezpečení,
- P1-10: Timeout incus init >= 600 s, úklid kontejneru při chybě a režim vzdáleného WAL,
- P1-11: Alarm při překročení 900 s (lag i stáří cas_utc/flush_utc) v wal_offsite_sync a dohled/sbirej,
- P2-20: Oddělení běžných hovorů (hovory-bezne) a právní úschovy (hovory-legal-hold + legal-hold)
         ve smíšené dávce + důkaz smazání běžného a zachování chráněného po 90 dnech.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import types
import unittest

ROOT = Path(__file__).resolve().parents[1]
ZALOHY_DIR = ROOT / "nasazeni" / "test" / "zalohy"
DOHLED_DIR = ROOT / "nasazeni" / "test" / "dohled"
PRODUKCE_DIR = ROOT / "nasazeni" / "produkce"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul {name} z {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _ensure_optional_boto_stubs() -> None:
    if "boto3" not in sys.modules and importlib.util.find_spec("boto3") is None:
        sys.modules["boto3"] = types.ModuleType("boto3")
    if "botocore" not in sys.modules and importlib.util.find_spec("botocore") is None:
        botocore_mod = types.ModuleType("botocore")
        config_mod = types.ModuleType("botocore.config")
        exceptions_mod = types.ModuleType("botocore.exceptions")
        setattr(config_mod, "Config", type("Config", (), {}))
        setattr(exceptions_mod, "ClientError", type("ClientError", (Exception,), {}))
        sys.modules["botocore"] = botocore_mod
        sys.modules["botocore.config"] = config_mod
        sys.modules["botocore.exceptions"] = exceptions_mod


if str(ZALOHY_DIR) not in sys.path:
    sys.path.insert(0, str(ZALOHY_DIR))

_ensure_optional_boto_stubs()

obnov_mod = _load_module("polarita_obnov_53_audit", ZALOHY_DIR / "obnov.py")
wal_mod = _load_module("wal_offsite_sync", ZALOHY_DIR / "wal_offsite_sync.py")
hovory_mod = _load_module("polarita_hovory_sber_53_audit", ZALOHY_DIR / "hovory_sber.py")
retence_mod = _load_module("polarita_hovory_retence_53_audit", ZALOHY_DIR / "hovory_retence.py")
sbirej_mod = _load_module("polarita_dohled_sbirej_53_audit", DOHLED_DIR / "sbirej.py")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class TestP112OffsiteWeeklyMaintenanceHardening(unittest.TestCase):
    def test_offsite_setup_script_provides_scoped_writable_dirs_with_strict_hardening(self) -> None:
        setup_sh = (PRODUKCE_DIR / "offsite-restic-setup.sh").read_text(encoding="utf-8")
        self.assertIn("ProtectSystem=strict", setup_sh)
        self.assertIn("NoNewPrivileges=true", setup_sh)
        self.assertIn("ProtectHome=true", setup_sh)
        self.assertIn("PrivateTmp=true", setup_sh)
        self.assertIn("StateDirectory=polarita-offsite-retence", setup_sh)
        self.assertIn("CacheDirectory=polarita-offsite-retence", setup_sh)
        self.assertIn("RuntimeDirectory=polarita-offsite-retence", setup_sh)
        self.assertIn("Environment=TMPDIR=/var/cache/polarita-offsite-retence/tmp", setup_sh)
        self.assertIn("Environment=XDG_CACHE_HOME=/var/cache/polarita-offsite-retence", setup_sh)
        self.assertIn("check --read-data-subset=5%", setup_sh)
        self.assertIn("posledni-tydenni-udrzba.json", setup_sh)


class TestP110ObnovTimeoutCleanupAndRemoteWal(unittest.TestCase):
    def test_init_restore_container_uses_600s_timeout_for_incus_init(self) -> None:
        self.assertGreaterEqual(obnov_mod.INCUS_INIT_TIMEOUT_SECONDS, 600)
        calls: list[tuple[tuple, dict]] = []

        def fake_runner(*args, **kwargs):
            calls.append((args, kwargs))
            return b""

        obnov_mod.init_restore_container("a" * 64, "restic-obnova-1234567890ab", runner=fake_runner)
        self.assertEqual(len(calls), 2)
        init_args, init_kwargs = calls[0]
        self.assertEqual(init_args[:3], ("incus", "init", "a" * 64))
        self.assertEqual(init_kwargs["timeout"], 600)
        start_args, start_kwargs = calls[1]
        self.assertEqual(start_args, ("incus", "start", "restic-obnova-1234567890ab"))
        self.assertGreaterEqual(start_kwargs["timeout"], 300)

    def test_cleanup_restore_container_swallows_timeout_error_safely(self) -> None:
        seen = []

        def fake_subproc(cmd, **kwargs):
            seen.append((cmd, kwargs))
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=120)

        obnov_mod.cleanup_restore_container("restic-obnova-deadbeef1234", subprocess_run=fake_subproc)
        self.assertEqual(seen[0][0], ["incus", "delete", "--force", "restic-obnova-deadbeef1234"])

    def test_stage_remote_wal_into_container_selects_latest_snapshot_and_reads_meta(self) -> None:
        snap_old = "1" * 64
        snap_new = "2" * 64
        exec_calls = []

        def fake_restic(ca, env, args, check=True):
            self.assertEqual(args[0], "snapshots")
            payload = [
                {"id": snap_old, "time": "2026-12-14T13:40:00Z"},
                {"id": snap_new, "time": "2026-12-14T13:50:00Z"},
            ]
            return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")

        class FakePopen:
            def __init__(self, cmd, **kwargs):
                self.cmd = cmd
                self.stdout = io.BytesIO(b"FAKE-TAR-STREAM")

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def wait(self):
                return 0

        def fake_exec(cmd, **kwargs):
            exec_calls.append(cmd)
            if "bash" in cmd:
                meta = {
                    "flush_utc": "2026-12-14T13:49:40Z",
                    "pitr_target": "polarita_" + "a" * 32,
                    "wal_segment": "000000010000000900000054",
                }
                return subprocess.CompletedProcess(cmd, 0, json.dumps(meta), "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        res = obnov_mod.stage_remote_wal_into_container(
            "restic-obnova-abcdef012345",
            remote_wal_env={"RESTIC_REPOSITORY": "rest:https://offsite:8443/polarita-hq/wal-archiv/"},
            remote_ca="/tmp/ca.crt",
            restic_runner=fake_restic,
            popen_factory=FakePopen,
            exec_runner=fake_exec,
        )
        self.assertEqual(res["remote_wal_snapshot_id"], snap_new)
        self.assertEqual(res["remote_wal_flush_utc"], "2026-12-14T13:49:40Z")
        self.assertEqual(res["remote_wal_segment"], "000000010000000900000054")
        self.assertEqual(len(exec_calls), 3)

    def test_wal_obnov_script_supports_remote_wal_chain(self) -> None:
        wal_sh = (ZALOHY_DIR / "wal-obnov.sh").read_text(encoding="utf-8")
        self.assertIn("remote-offsite-wal-archiv", wal_sh)
        self.assertIn("pitr_source", wal_sh)
        self.assertIn("pg_last_xact_replay_timestamp()", wal_sh)

    def test_evaluate_dr_slos_separates_local_and_remote_and_fails_closed_when_offsite_missing(self) -> None:
        """Když chybí vzdálený doklad (offsite_rpo_ok=False nebo vzdaleny_zdroj_overen=False),
        lokalni_rto_rpo_ok je True, ale vzdalena_rto_rpo_ok i celkové rto_rpo_ok MUSÍ být False.
        """
        # 1) Chybějící doklad o vzdálené kopii (offsite_rpo_s=None, offsite_rpo_ok=False)
        res_missing = obnov_mod.evaluate_dr_slos(
            1800,
            35,
            offsite_rpo_s=None,
            offsite_rpo_ok=False,
            vzdaleny_zdroj_overen=False,
            require_offsite=True,
        )
        self.assertTrue(res_missing["rto_ok"])
        self.assertTrue(res_missing["rpo_ok"])
        self.assertTrue(res_missing["lokalni_rto_rpo_ok"])
        self.assertFalse(res_missing["offsite_rpo_ok"])
        self.assertFalse(res_missing["vzdalena_rto_rpo_ok"])
        self.assertFalse(res_missing["rto_rpo_ok"])

        # 2) Explicitní offsite_rpo_s=None i bez dalších příznaků nesmí vrátit rto_rpo_ok=True
        res_none = obnov_mod.evaluate_dr_slos(1800, 35, offsite_rpo_s=None)
        self.assertTrue(res_none["lokalni_rto_rpo_ok"])
        self.assertFalse(res_none["vzdalena_rto_rpo_ok"])
        self.assertFalse(res_none["rto_rpo_ok"])

        # 3) Čerstvé offsite RPO, ale vzdaleny_zdroj_overen=False -> vzdalena_rto_rpo_ok i rto_rpo_ok jsou False
        res_unverified = obnov_mod.evaluate_dr_slos(
            1800,
            35,
            offsite_rpo_s=120.0,
            offsite_rpo_ok=True,
            vzdaleny_zdroj_overen=False,
            require_offsite=True,
        )
        self.assertTrue(res_unverified["lokalni_rto_rpo_ok"])
        self.assertFalse(res_unverified["vzdalena_rto_rpo_ok"])
        self.assertFalse(res_unverified["rto_rpo_ok"])

        # 4) Vše splněno (RTO <= 3600, RPO <= 900, offsite_rpo_ok=True, vzdaleny_zdroj_overen=True) -> vše True
        res_ok = obnov_mod.evaluate_dr_slos(
            1800,
            35,
            offsite_rpo_s=120.0,
            offsite_rpo_ok=True,
            vzdaleny_zdroj_overen=True,
            require_offsite=True,
        )
        self.assertTrue(res_ok["lokalni_rto_rpo_ok"])
        self.assertTrue(res_ok["vzdalena_rto_rpo_ok"])
        self.assertTrue(res_ok["rto_rpo_ok"])


class TestP111WalRpo900sMonitoringAlarm(unittest.TestCase):
    def _write_receipt(self, path: Path, payload: dict) -> None:
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def test_sbirej_registers_offsite_wal_rpo_probe(self) -> None:
        self.assertIn("Off-site WAL RPO", sbirej_mod.PROBES)

    def test_alarm_triggers_on_lag_over_900s_and_on_stale_cas_utc_or_flush_utc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            receipt = Path(tmp) / "posledni-offsite-wal.json"
            now_dt = datetime(2026, 12, 14, 14, 0, 0, tzinfo=timezone.utc)
            now_ts = now_dt.timestamp()

            # 1) Zdravý stav: lag 25 s, stáří 120 s -> OK (0)
            self._write_receipt(receipt, {
                "ok": True,
                "vzdaleny_wal_overen": True,
                "cas_utc": "2026-12-14T13:58:00Z",
                "flush_utc": "2026-12-14T13:57:35Z",
                "offsite_wal_lag_s": 25.0,
            })
            st_ok = wal_mod.evaluate_wal_rpo_status(receipt, now_utc=now_dt)
            self.assertTrue(st_ok["ok"])
            self.assertFalse(st_ok["alarm"])
            code, metrics, msg = sbirej_mod.offsite_wal_rpo(str(receipt), now_ts=now_ts)
            self.assertEqual(code, 0)
            self.assertIn("wal_lag=25.0s", metrics)
            self.assertIn("OK", msg)

            # 2) Varování: stáří 800 s (> 750 s, <= 900 s) -> WARN (1)
            self._write_receipt(receipt, {
                "ok": True,
                "vzdaleny_wal_overen": True,
                "cas_utc": "2026-12-14T13:47:00Z",
                "flush_utc": "2026-12-14T13:46:40Z",
                "offsite_wal_lag_s": 20.0,
            })
            code_w, _, _ = sbirej_mod.offsite_wal_rpo(str(receipt), now_ts=now_ts)
            self.assertEqual(code_w, 1)

            # 3) ALARM: offsite_wal_lag_s > 900 s (i při čerstvém cas_utc!)
            self._write_receipt(receipt, {
                "ok": True,
                "vzdaleny_wal_overen": True,
                "cas_utc": "2026-12-14T13:59:30Z",
                "flush_utc": "2026-12-14T13:59:00Z",
                "offsite_wal_lag_s": 901.5,
            })
            st_lag = wal_mod.evaluate_wal_rpo_status(receipt, now_utc=now_dt)
            self.assertFalse(st_lag["ok"])
            self.assertTrue(st_lag["alarm"])
            self.assertIn("lag_exceeds_limit", st_lag["reasons"])
            code_lag, _, msg_lag = sbirej_mod.offsite_wal_rpo(str(receipt), now_ts=now_ts)
            self.assertEqual(code_lag, 2)
            self.assertIn("ALARM", msg_lag)

            # 4) ALARM: now - cas_utc > 900 s (mezera mezi přenosy > 15 min)
            self._write_receipt(receipt, {
                "ok": True,
                "vzdaleny_wal_overen": True,
                "cas_utc": "2026-12-14T13:44:00Z",
                "flush_utc": "2026-12-14T13:43:30Z",
                "offsite_wal_lag_s": 30.0,
            })
            st_stale = wal_mod.evaluate_wal_rpo_status(receipt, now_utc=now_dt)
            self.assertFalse(st_stale["ok"])
            self.assertTrue(st_stale["alarm"])
            self.assertIn("cas_utc_stale", st_stale["reasons"])
            self.assertIn("flush_utc_stale", st_stale["reasons"])
            code_stale, _, msg_stale = sbirej_mod.offsite_wal_rpo(str(receipt), now_ts=now_ts)
            self.assertEqual(code_stale, 2)
            self.assertIn("ALARM", msg_stale)

            # 5) ALARM: chybějící doklad
            receipt.unlink()
            st_miss = wal_mod.evaluate_wal_rpo_status(receipt, now_utc=now_dt)
            self.assertFalse(st_miss["ok"])
            code_miss, _, _ = sbirej_mod.offsite_wal_rpo(str(receipt), now_ts=now_ts)
            self.assertEqual(code_miss, 2)


class TestP220MixedVoiceBatchSeparateSnapshotsAnd90dRetention(unittest.TestCase):
    def test_mixed_batch_separates_regular_and_legal_hold_and_prunes_only_regular_after_90d(self) -> None:
        """Smíšená dávka (1 běžný expirovaný + 1 chráněný legal-hold expirovaný):
        1) collect_voice_archive vytvoří 2 oddělené snímky (hovory-bezne vs. hovory-legal-hold + legal-hold),
        2) po 90 dnech `forget --prune` běžný hovor odstraní (obnova selže RC=1),
        3) chráněný `legal-hold` hovor zůstane zachován a obnovitelný se shodným SHA-256.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spool_dir = root / "voice-spool"
            transcripts_dir = root / "voice-transcripts"
            legal_dir = root / "voice-legal-archive"
            backup_tmp = root / "backup-tmp"
            repo_store = root / "restic-repo-store"
            for d in (spool_dir, transcripts_dir, legal_dir, backup_tmp, repo_store):
                d.mkdir(parents=True)

            capture_dt = datetime(2026, 8, 1, 10, 0, 0, tzinfo=timezone.utc)
            now_after_90d = capture_dt + timedelta(days=120)

            # Běžný expirovaný hovor (bez legal_hold)
            regular_cid = "call-bezny-exp-001"
            regular_wav_bytes = b"RIFF\x24\x00\x00\x00WAVEfmt-REGULAR-CALL-53-AUDIT"
            regular_meta_bytes = json.dumps(
                {
                    "call_id": regular_cid,
                    "created_at": capture_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "legal_hold": False,
                    "retention_days": 90,
                },
                ensure_ascii=False,
                sort_keys=True,
            ).encode("utf-8")
            regular_tr_bytes = json.dumps(
                {
                    "call_id": regular_cid,
                    "legal_hold": False,
                    "text": "Běžný provozní hovor podléhající 90denní retenci.",
                },
                ensure_ascii=False,
                sort_keys=True,
            ).encode("utf-8")
            (spool_dir / f"{regular_cid}.wav").write_bytes(regular_wav_bytes)
            (spool_dir / f"{regular_cid}.meta.json").write_bytes(regular_meta_bytes)
            (transcripts_dir / f"{regular_cid}.transcript.json").write_bytes(regular_tr_bytes)

            # Chráněný expirovaný hovor v právní úschově (legal_hold=True + voice-legal-archive)
            hold_cid = "call-hold-exp-002"
            hold_wav_bytes = b"RIFF\x24\x00\x00\x00WAVEfmt-LEGAL-HOLD-CALL-53-AUDIT"
            hold_meta_bytes = json.dumps(
                {
                    "call_id": hold_cid,
                    "created_at": capture_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "legal_hold": True,
                    "retention_days": 90,
                },
                ensure_ascii=False,
                sort_keys=True,
            ).encode("utf-8")
            hold_tr_bytes = json.dumps(
                {
                    "call_id": hold_cid,
                    "legal_hold": True,
                    "text": "Chráněný hovor v právní úschově.",
                },
                ensure_ascii=False,
                sort_keys=True,
            ).encode("utf-8")
            (legal_dir / f"{hold_cid}.wav").write_bytes(hold_wav_bytes)
            (legal_dir / f"{hold_cid}.meta.json").write_bytes(hold_meta_bytes)
            (transcripts_dir / f"{hold_cid}.transcript.json").write_bytes(hold_tr_bytes)

            expected_hold_wav_sha = _sha256_bytes(hold_wav_bytes)
            expected_hold_meta_sha = _sha256_bytes(hold_meta_bytes)
            expected_hold_tr_sha = _sha256_bytes(hold_tr_bytes)

            reg_path = root / "hovory-legal-hold.json"
            hovory_mod.set_call_legal_hold(
                hold_cid,
                active=True,
                reason="Právní úschova - smíšený test P2-20",
                updated_by="audit-53",
                now=capture_dt,
                path=reg_path,
            )

            # Simulovaný Restic backend s reálnou persistencí souborů, forget --prune a restore RC=1
            snapshots_db: dict[str, dict] = {}
            counter = {"n": 0}

            def fake_rest(_env, *args, cwd=None, check=True, **_kwargs):
                cmd = args[0]
                if cmd == "backup":
                    counter["n"] += 1
                    sid = f"{counter['n']:064x}"
                    tags = [args[i + 1] for i, v in enumerate(args) if v == "--tag"]
                    shutil.copytree(Path(cwd), repo_store / sid)
                    snapshots_db[sid] = {
                        "id": sid,
                        "time": capture_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "tags": tags,
                    }
                    summary = json.dumps({"message_type": "summary", "snapshot_id": sid}) + "\n"
                    return subprocess.CompletedProcess(args, 0, stdout=summary, stderr="")
                raise AssertionError(f"Nečekaný příkaz rest_fn: {args}")

            def fake_retence_runner(args, check=True):
                cmd = args[0]
                if cmd == "snapshots":
                    return subprocess.CompletedProcess(args, 0, json.dumps(list(snapshots_db.values())), "")
                if cmd == "forget":
                    self.assertIn("--prune", args)
                    to_del = [a for a in args[1:] if not a.startswith("-")]
                    for sid in to_del:
                        snapshots_db.pop(sid, None)
                        shutil.rmtree(repo_store / sid, ignore_errors=True)
                    return subprocess.CompletedProcess(args, 0, f"pruned {len(to_del)}", "")
                if cmd == "restore":
                    sid = args[2]
                    target = Path(args[4])
                    if sid not in snapshots_db or not (repo_store / sid).is_dir():
                        res = subprocess.CompletedProcess(args, 1, "", f"snapshot {sid} not found")
                        if check:
                            raise subprocess.CalledProcessError(1, args, res.stdout, res.stderr)
                        return res
                    shutil.copytree(repo_store / sid, target, dirs_exist_ok=True)
                    return subprocess.CompletedProcess(args, 0, "restored", "")
                raise AssertionError(f"Nečekaný příkaz retence runneru: {args}")

            # 1) Jediný společný sběr nad smíšenou dávkou -> MUSÍ vytvořit 2 oddělené snímky
            result = hovory_mod.collect_voice_archive(
                now=capture_dt,
                legal_archive_dir=legal_dir,
                transcripts_dir=transcripts_dir,
                spool_dir=spool_dir,
                backup_dir=backup_tmp,
                legal_hold_registry_path=reg_path,
                rest_env_fn=lambda repo: {"RESTIC_REPOSITORY": repo},
                ensure_repo_fn=lambda _env: None,
                rest_fn=fake_rest,
            )

            self.assertTrue(result["split_mode"])
            self.assertEqual(len(result["snapshots"]), 2)

            reg_snap = result["regular_snapshot"]
            hold_snap = result["legal_hold_snapshot"]
            self.assertIsNotNone(reg_snap)
            self.assertIsNotNone(hold_snap)
            self.assertNotEqual(reg_snap["snapshot_id"], hold_snap["snapshot_id"])

            # Kontrola tagů a obsahu běžného snímku
            self.assertIn("hovory-bezne", reg_snap["tags"])
            self.assertIn("retence-90d", reg_snap["tags"])
            self.assertNotIn("legal-hold", reg_snap["tags"])
            self.assertNotIn("hovory-legal-hold", reg_snap["tags"])
            self.assertEqual(reg_snap["manifest"]["retention_mode"], "regular")
            self.assertEqual(
                set(reg_snap["manifest"]["files"].keys()),
                {
                    f"voice-spool/{regular_cid}.wav",
                    f"voice-spool/{regular_cid}.meta.json",
                    f"voice-transcripts/{regular_cid}.transcript.json",
                },
            )

            # Kontrola tagů a obsahu chráněného snímku
            self.assertIn("hovory-legal-hold", hold_snap["tags"])
            self.assertIn("legal-hold", hold_snap["tags"])
            self.assertNotIn("retence-90d", hold_snap["tags"])
            self.assertNotIn("hovory-bezne", hold_snap["tags"])
            self.assertEqual(hold_snap["manifest"]["retention_mode"], "legal_hold")
            self.assertEqual(
                set(hold_snap["manifest"]["files"].keys()),
                {
                    f"voice-legal-archive/{hold_cid}.wav",
                    f"voice-legal-archive/{hold_cid}.meta.json",
                    f"voice-transcripts/{hold_cid}.transcript.json",
                },
            )

            # 2) Po 90 dnech (120 dnů) spustíme skutečný forget --prune
            prune_res = retence_mod.prune_voice_restic_repo(
                env={"RESTIC_REPOSITORY": "rest:https://offsite:8443/polarita-hq/hovory-archiv/"},
                now_utc=now_after_90d,
                retention_days=90,
                legal_hold_call_ids=retence_mod.load_legal_hold_ids(reg_path),
                restic_runner=fake_retence_runner,
            )
            self.assertTrue(prune_res["ok"])
            self.assertTrue(prune_res["pruned"])
            self.assertEqual(prune_res["forgotten_ids"], [reg_snap["snapshot_id"]])
            self.assertEqual(prune_res["preserved_legal_hold_ids"], [hold_snap["snapshot_id"]])

            # 3) Pokus o obnovu běžného expirovaného hovoru MUSÍ selhat s RC=1
            restore_reg_dir = root / "restore-regular"
            restore_reg_dir.mkdir()
            reg_restore_probe = fake_retence_runner(
                ["restore", "--no-lock", reg_snap["snapshot_id"], "--target", str(restore_reg_dir)],
                check=False,
            )
            self.assertEqual(reg_restore_probe.returncode, 1)

            # 4) Obnova chráněného legal-hold hovoru MUSÍ projít se shodným SHA-256
            restore_hold_dir = root / "restore-hold"
            restore_hold_dir.mkdir()
            hold_restore_probe = fake_retence_runner(
                ["restore", "--no-lock", hold_snap["snapshot_id"], "--target", str(restore_hold_dir)],
                check=True,
            )
            self.assertEqual(hold_restore_probe.returncode, 0)
            verified = hovory_mod.verify_voice_archive_restore(
                restore_hold_dir,
                expected_manifest=hold_snap["manifest"],
                required_paths=[
                    f"voice-legal-archive/{hold_cid}.wav",
                    f"voice-legal-archive/{hold_cid}.meta.json",
                    f"voice-transcripts/{hold_cid}.transcript.json",
                ],
            )
            self.assertTrue(verified["ok"])
            self.assertEqual(verified["verified_files"][f"voice-legal-archive/{hold_cid}.wav"], expected_hold_wav_sha)
            self.assertEqual(verified["verified_files"][f"voice-legal-archive/{hold_cid}.meta.json"], expected_hold_meta_sha)
            self.assertEqual(verified["verified_files"][f"voice-transcripts/{hold_cid}.transcript.json"], expected_hold_tr_sha)

    def test_mixed_batch_separates_registry_only_legal_hold_in_spool(self) -> None:
        """I když je hovor pod legal-hold jen v registru a leží ve voice-spool, oddělí se od běžného hovoru."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spool_dir = root / "voice-spool"
            tr_dir = root / "voice-transcripts"
            leg_dir = root / "voice-legal-archive"
            backup_tmp = root / "backup-tmp"
            for d in (spool_dir, tr_dir, leg_dir, backup_tmp):
                d.mkdir(parents=True)

            t0 = datetime(2026, 8, 1, 10, 0, 0, tzinfo=timezone.utc)
            (spool_dir / "normal-101.wav").write_bytes(b"WAV-NORMAL")
            (spool_dir / "held-202.wav").write_bytes(b"WAV-HELD-BY-REG")

            reg_path = root / "hovory-legal-hold.json"
            hovory_mod.set_call_legal_hold("held-202", active=True, reason="Registr", now=t0, path=reg_path)

            idx = {"n": 0}

            def fake_rest(_env, *args, **_kwargs):
                idx["n"] += 1
                sid = f"{idx['n']:064x}"
                return subprocess.CompletedProcess(args, 0, json.dumps({"message_type": "summary", "snapshot_id": sid}) + "\n", "")

            res = hovory_mod.collect_voice_archive(
                now=t0,
                legal_archive_dir=leg_dir,
                transcripts_dir=tr_dir,
                spool_dir=spool_dir,
                backup_dir=backup_tmp,
                legal_hold_registry_path=reg_path,
                rest_env_fn=lambda repo: {"RESTIC_REPOSITORY": repo},
                ensure_repo_fn=lambda _env: None,
                rest_fn=fake_rest,
            )
            self.assertEqual(set(res["regular_snapshot"]["manifest"]["files"].keys()), {"voice-spool/normal-101.wav"})
            self.assertEqual(set(res["legal_hold_snapshot"]["manifest"]["files"].keys()), {"voice-spool/held-202.wav"})
            self.assertIn("hovory-bezne", res["regular_snapshot"]["tags"])
            self.assertNotIn("legal-hold", res["regular_snapshot"]["tags"])
            self.assertIn("hovory-legal-hold", res["legal_hold_snapshot"]["tags"])
            self.assertIn("legal-hold", res["legal_hold_snapshot"]["tags"])


if __name__ == "__main__":
    unittest.main()
