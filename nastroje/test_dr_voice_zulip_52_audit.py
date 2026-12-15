#!/usr/bin/env python3
"""Ověřovací testy auditních oprav DR off-site WAL/RPO, vzdálené retence hlasu (forget --prune + legal hold),
Zulip alertů s retry/backoff, S6 Gitea konfigurace a Paperclip balíčku."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest

ROOT = Path(__file__).resolve().parents[1]
ZALOHY_DIR = ROOT / "nasazeni" / "test" / "zalohy"
ZULIP_DIR = ROOT / "nasazeni" / "test" / "zulip"
DOHLED_DIR = ROOT / "nasazeni" / "test" / "dohled"
PAPERCLIP_DIR = ROOT / "nasazeni" / "test" / "paperclip"
PRODUKCE_DIR = ROOT / "nasazeni" / "produkce"
WORKFLOW_S6 = ROOT / ".gitea" / "workflows" / "polarita-s6-ziva-prirucka.yml"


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

wal_mod = _load_module("wal_offsite_sync", ZALOHY_DIR / "wal_offsite_sync.py")
obnov_mod = _load_module("polarita_obnov_audit", ZALOHY_DIR / "obnov.py")
retence_mod = _load_module("polarita_hovory_retence_audit", ZALOHY_DIR / "hovory_retence.py")
hovory_mod = _load_module("polarita_hovory_sber_audit", ZALOHY_DIR / "hovory_sber.py")
zulip_alert_mod = _load_module("polarita_dohled_odesli_audit", ZULIP_DIR / "dohled_odesli.py")
s6_mod = _load_module("polarita_s6_audit", PRODUKCE_DIR / "polarita_manual_builder_s6.py")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _create_valid_muj_profil_dir(target_dir: Path) -> None:
    target_dir.mkdir(parents=True, exist_ok=True)
    state_file = target_dir / "state.db"
    con = sqlite3.connect(str(state_file))
    try:
        con.execute("CREATE TABLE call_recording_consents (employee_id TEXT, consented_at TEXT)")
        con.execute("CREATE TABLE sip_qr_tokens (token TEXT)")
        con.execute("CREATE TABLE onboarding_invites (invite_id TEXT)")
        con.execute(
            "INSERT INTO call_recording_consents VALUES (?, ?)",
            ("emp-1001", "2026-12-11T07:00:00Z"),
        )
        con.commit()
    finally:
        con.close()
    (target_dir / "audit.jsonl").write_text(
        json.dumps({"ts": "2026-12-11T07:05:00Z", "event": "consent_recorded"}) + "\n",
        encoding="utf-8",
    )


class TestOffsiteWalAndSiteLossDrRpo(unittest.TestCase):
    def test_wal_flush_line_parsing_valid_and_invalid(self) -> None:
        wal_hex = "a" * 32
        sha_hex = "b" * 64
        line = f"polarita_{wal_hex} 6/85005800 6/850058F0 000000010000000600000085 2026-12-11T14:00:00Z {sha_hex}"
        parsed = wal_mod.parse_wal_flush_line(line)
        self.assertEqual(parsed["pitr_target"], f"polarita_{wal_hex}")
        self.assertEqual(parsed["wal_segment"], "000000010000000600000085")
        self.assertEqual(parsed["flush_utc"], "2026-12-11T14:00:00Z")
        self.assertEqual(parsed["wal_segment_sha256"], sha_hex)

        with self.assertRaises(RuntimeError):
            wal_mod.parse_wal_flush_line("invalid-line")

    def test_run_wal_offsite_sync_and_remote_restore_proof(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pgbackrest_root = root / "pgbackrest"
            wal_seg = "000000010000000600000085"
            wal_dir = pgbackrest_root / "archive" / "polarita" / "18-1" / "0000000100000006"
            wal_dir.mkdir(parents=True, exist_ok=True)
            wal_file = wal_dir / f"{wal_seg}-abcd.zst"
            wal_file.write_bytes(b"ZSTD-WAL-SEGMENT-PAYLOAD")

            local_store = root / "local-wal-repo"
            remote_store = root / "remote-wal-repo"
            local_store.mkdir()
            remote_store.mkdir()
            snaps: dict[str, dict[str, dict]] = {"local": {}, "remote": {}}
            counter = {"n": 0}

            def fake_runner(ca_file, env, args, cwd=None, check=True):
                is_remote = "remote-offsite" in env["RESTIC_REPOSITORY"]
                bucket = "remote" if is_remote else "local"
                store = remote_store if is_remote else local_store
                cmd = args[0]
                if cmd == "snapshots":
                    return subprocess.CompletedProcess(args, 0, json.dumps(list(snaps[bucket].values())), "")
                if cmd == "backup":
                    counter["n"] += 1
                    sid = f"{counter['n']:064x}"
                    snap_dir = store / sid
                    snap_dir.mkdir(parents=True)
                    # Zkopírujeme všechny předané soubory/složky za --json
                    json_idx = args.index("--json")
                    for item in args[json_idx + 1:]:
                        src = Path(item) if os.path.isabs(item) else Path(cwd) / item
                        if src.is_dir():
                            shutil.copytree(src, snap_dir / src.name, dirs_exist_ok=True)
                        elif src.is_file():
                            dst = snap_dir / src.relative_to("/") if src.is_absolute() else snap_dir / item
                            dst.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(src, dst)
                    snaps[bucket][sid] = {"id": sid, "time": "2026-12-11T14:00:12Z"}
                    summary = json.dumps({"message_type": "summary", "snapshot_id": sid}) + "\n"
                    return subprocess.CompletedProcess(args, 0, summary, "")
                if cmd == "copy":
                    for src_id in args[1:]:
                        counter["n"] += 1
                        rid = f"e{counter['n']:063x}"
                        shutil.copytree(local_store / src_id, remote_store / rid)
                        snaps["remote"][rid] = {"id": rid, "original": src_id, "time": "2026-12-11T14:00:15Z"}
                    return subprocess.CompletedProcess(args, 0, "copied", "")
                if cmd == "ls":
                    sid = args[-1]
                    snap_dir = store / sid
                    lines = []
                    for f in sorted(snap_dir.rglob("*")):
                        if f.is_file():
                            rel = "/" + f.relative_to(snap_dir).as_posix()
                            lines.append(json.dumps({"struct_type": "node", "type": "file", "path": rel, "size": f.stat().st_size}))
                    return subprocess.CompletedProcess(args, 0, "\n".join(lines) + "\n", "")
                if cmd == "restore":
                    sid = args[2]
                    target_dir = Path(args[4])
                    shutil.copytree(store / sid, target_dir, dirs_exist_ok=True)
                    return subprocess.CompletedProcess(args, 0, "restored", "")
                raise AssertionError(f"Nečekaný příkaz restic: {args}")

            flush_info = wal_mod.parse_wal_flush_line(
                f"polarita_{'1' * 32} 6/85005800 6/850058F0 {wal_seg} 2026-12-11T14:00:00Z {_sha256(wal_file)}"
            )
            receipt_path = root / "posledni-offsite-wal.json"
            remote_env = {"RESTIC_REPOSITORY": "rest:https://remote-offsite:8443/polarita-hq/wal-archiv/"}
            local_env = {"RESTIC_REPOSITORY": "rest:https://local-restic:8443/polarita-test/wal-archiv/"}
            copy_env = {**remote_env, "RESTIC_FROM_REPOSITORY": local_env["RESTIC_REPOSITORY"]}

            receipt = wal_mod.run_wal_offsite_sync(
                local_env=local_env,
                remote_env=remote_env,
                copy_env=copy_env,
                combined_ca=root / "ca.crt",
                wal_flush_info=flush_info,
                pgbackrest_root=pgbackrest_root,
                rel_paths=["archive/polarita/18-1/0000000100000006"],
                receipt_path=receipt_path,
                meta_dir=root,
                now_fn=lambda: datetime(2026, 12, 11, 14, 0, 18, tzinfo=timezone.utc),
                restic_runner=fake_runner,
            )
            self.assertTrue(receipt["ok"])
            self.assertTrue(receipt["offsite_rpo_ok"])
            self.assertEqual(receipt["offsite_wal_lag_s"], 18.0)
            self.assertLessEqual(receipt["offsite_wal_lag_s"], 900)
            self.assertTrue(receipt["vzdaleny_wal_overen"])
            self.assertTrue(receipt_path.is_file())

            restore_check = wal_mod.verify_remote_wal_restore(
                remote_env=remote_env,
                combined_ca=root / "ca.crt",
                remote_snap_id=receipt["vzdaleny_snimek_id"],
                expected_wal_segment=wal_seg,
                expected_pitr_target=flush_info["pitr_target"],
                work_dir=root,
                restic_runner=fake_runner,
            )
            self.assertTrue(restore_check["ok"])
            self.assertEqual(restore_check["zdroj_obnovy"], "remote-offsite-wal-restic")
            self.assertEqual(restore_check["wal_segment"], wal_seg)

    def test_compute_offsite_rpo_and_evaluate_dr_slos_separates_local_and_offsite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wal_receipt = root / "posledni-offsite-wal.json"
            off_receipt = root / "posledni-offsite-zaloha.json"
            wal_receipt.write_text(
                json.dumps({
                    "ok": True,
                    "vzdaleny_wal_overen": True,
                    "flush_utc": "2026-12-11T14:00:00Z",
                    "offsite_wal_lag_s": 14.5,
                    "vzdaleny_snimek_id": "a" * 64,
                }),
                encoding="utf-8",
            )
            off_receipt.write_text(
                json.dumps({
                    "ok": True,
                    "posledni_snimek_cas": "2026-12-11T01:30:00Z",
                    "posledni_snimek_id": "b" * 64,
                }),
                encoding="utf-8",
            )

            # 6 minut po WAL sync -> offsite_rpo_s = 360 s <= 900 s (OK)
            rpo_ok = obnov_mod.compute_offsite_rpo(
                "2026-12-11T14:06:00Z",
                wal_receipt_path=wal_receipt,
                offsite_receipt_path=off_receipt,
            )
            self.assertTrue(rpo_ok["offsite_rpo_ok"])
            self.assertEqual(rpo_ok["offsite_rpo_s"], 360.0)
            self.assertEqual(rpo_ok["offsite_rpo_zdroj"], "offsite_wal_archiv")

            eval_ok = obnov_mod.evaluate_dr_slos(1800, 47.4, offsite_rpo_s=rpo_ok["offsite_rpo_s"])
            self.assertTrue(eval_ok["rto_rpo_ok"])
            self.assertEqual(eval_ok["rpo_vs_snimek_s"], 47.4)
            self.assertEqual(eval_ok["offsite_rpo_s"], 360.0)
            self.assertTrue(eval_ok["offsite_rpo_ok"])

            # 25 minut bez WAL sync -> offsite_rpo_s = 1500 s > 900 s (FAIL i při lokálním RPO 47 s)
            rpo_stale = obnov_mod.compute_offsite_rpo(
                "2026-12-11T14:25:00Z",
                wal_receipt_path=wal_receipt,
                offsite_receipt_path=off_receipt,
            )
            self.assertFalse(rpo_stale["offsite_rpo_ok"])
            eval_fail = obnov_mod.evaluate_dr_slos(1800, 47.4, offsite_rpo_s=rpo_stale["offsite_rpo_s"])
            self.assertTrue(eval_fail["rpo_ok"])
            self.assertFalse(eval_fail["offsite_rpo_ok"])
            self.assertFalse(eval_fail["rto_rpo_ok"])

    def test_verify_remote_repo_restore_proof_checks_remote_firma_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote_snap_content = root / "remote-firma-snap"
            _create_valid_muj_profil_dir(remote_snap_content / "muj-profil")
            (remote_snap_content / "pitr-cil.txt").write_text(
                f"polarita_{'2' * 32} 6/85000000 6/85000010\n",
                encoding="utf-8",
            )
            (remote_snap_content / "postgres.sha256").write_text("c" * 64 + "\n", encoding="utf-8")
            sums = {
                "muj-profil/state.db": _sha256(remote_snap_content / "muj-profil" / "state.db"),
                "muj-profil/audit.jsonl": _sha256(remote_snap_content / "muj-profil" / "audit.jsonl"),
                "pitr-cil.txt": _sha256(remote_snap_content / "pitr-cil.txt"),
                "postgres.sha256": _sha256(remote_snap_content / "postgres.sha256"),
            }
            (remote_snap_content / "soubory.sha256.json").write_text(json.dumps(sums), encoding="utf-8")

            snap_id = "d" * 64
            wal_receipt = root / "posledni-offsite-wal.json"
            wal_receipt.write_text(
                json.dumps({
                    "ok": True,
                    "vzdaleny_wal_overen": True,
                    "flush_utc": "2026-12-11T14:05:00Z",
                    "offsite_wal_lag_s": 10.0,
                    "vzdaleny_snimek_id": "f" * 64,
                }),
                encoding="utf-8",
            )

            def fake_runner(ca_file, env, args, check=True):
                if args[0] == "snapshots":
                    return subprocess.CompletedProcess(
                        args, 0, json.dumps([{"id": snap_id, "time": "2026-12-11T07:57:10Z"}]), ""
                    )
                if args[0] == "restore":
                    target_dir = Path(args[4])
                    shutil.copytree(remote_snap_content, target_dir, dirs_exist_ok=True)
                    return subprocess.CompletedProcess(args, 0, "restored", "")
                raise AssertionError(f"Nečekaný příkaz: {args}")

            proof_path = root / "posledni-vzdalena-obnova-overeni.json"
            proof = obnov_mod.verify_remote_repo_restore_proof(
                remote_firma_env={"RESTIC_REPOSITORY": "rest:https://remote-offsite:8443/polarita-hq/firma/"},
                remote_ca=root / "ca.crt",
                wal_receipt_path=wal_receipt,
                offsite_receipt_path=root / "missing.json",
                proof_path=proof_path,
                work_dir=root,
                now_utc=datetime(2026, 12, 11, 14, 10, 0, tzinfo=timezone.utc),
                restic_runner=fake_runner,
            )
            self.assertTrue(proof["ok"])
            self.assertTrue(proof["vzdaleny_zdroj_overen"])
            self.assertEqual(proof["zdroj_obnovy"], "remote-offsite-restic")
            self.assertEqual(proof["offsite_rpo_s"], 300.0)
            self.assertTrue(proof["offsite_rpo_ok"])
            self.assertTrue(proof_path.is_file())

    def test_wal_offsite_systemd_units_and_naplanuj_invariants(self) -> None:
        timer_txt = (ZALOHY_DIR / "polarita-wal-offsite.timer").read_text(encoding="utf-8")
        service_txt = (ZALOHY_DIR / "polarita-wal-offsite.service").read_text(encoding="utf-8")
        naplanuj_txt = (ZALOHY_DIR / "naplanuj.sh").read_text(encoding="utf-8")
        self.assertIn("OnCalendar=*:0/8", timer_txt)
        self.assertNotIn("OnUnitActiveSec=10min", timer_txt)
        self.assertIn("Persistent=true", timer_txt)
        self.assertIn("wal_offsite_sync.py", service_txt)
        self.assertIn("polarita-wal-offsite.timer", naplanuj_txt)

    def test_recovery_point_vs_outage_separates_restored_point_from_later_replication(self) -> None:
        # Codex P1 reprodukce: start 10:00, WAL A 09:46, obnovená tx 09:41 (odstup 1140 s > 900 s),
        # dokončení 10:50 s novým potvrzením B 10:46 (čerstvost 240 s <= 900 s).
        # Skutečný obnovený bod vůči výpadku musí FAIL (1140 s), novější replikace B jej nesmí zakrýt!
        with tempfile.TemporaryDirectory() as tmp:
            wal_receipt = Path(tmp) / "posledni-offsite-wal.json"
            wal_receipt.write_text(
                json.dumps(
                    {
                        "ok": True,
                        "vzdaleny_wal_overen": True,
                        "flush_utc": "2026-12-15T10:46:00+00:00",
                        "vzdaleny_snimek_id": "b" * 64,
                        "offsite_wal_lag_s": 5.0,
                    }
                ),
                encoding="utf-8",
            )
            fresh = obnov_mod.compute_offsite_rpo(
                "2026-12-15T10:50:00+00:00",
                wal_receipt_path=wal_receipt,
                offsite_receipt_path=Path(tmp) / "missing.json",
            )
            self.assertEqual(fresh["offsite_rpo_s"], 240.0)
            self.assertTrue(fresh["offsite_rpo_ok"])

            slo_fail = obnov_mod.evaluate_recovery_point_vs_outage(
                "2026-12-15T10:00:00+00:00",
                recovered_tx_utc="2026-12-15T09:41:00+00:00",
                wal_flush_utc="2026-12-15T09:46:00+00:00",
                wal_snap_id="a" * 64,
                rto_s=3000,
                remote_verified=True,
                replication_freshness_info=fresh,
            )
            self.assertEqual(slo_fail["rpo_vypadek_s"], 1140.0)
            self.assertEqual(slo_fail["offsite_rpo_s"], 1140.0)
            self.assertFalse(slo_fail["rpo_ok"])
            self.assertFalse(slo_fail["offsite_rpo_ok"])
            self.assertFalse(slo_fail["rto_rpo_ok"])
            self.assertEqual(slo_fail["offsite_replikace_cerstvost_s"], 240.0)
            self.assertTrue(slo_fail["offsite_replikace_cerstvost_ok"])

            # Kladný případ: start 10:00, WAL A 09:54, obnovená tx 09:52 (480 s <= 900 s), RTO 1800 s <= 3600 s
            slo_ok = obnov_mod.evaluate_recovery_point_vs_outage(
                "2026-12-15T10:00:00+00:00",
                recovered_tx_utc="2026-12-15T09:52:00+00:00",
                wal_flush_utc="2026-12-15T09:54:00+00:00",
                wal_snap_id="a" * 64,
                rto_s=1800,
                remote_verified=True,
                replication_freshness_info=fresh,
            )
            self.assertEqual(slo_ok["rpo_vypadek_s"], 480.0)
            self.assertEqual(slo_ok["offsite_rpo_s"], 480.0)
            self.assertTrue(slo_ok["rpo_ok"])
            self.assertTrue(slo_ok["offsite_rpo_ok"])
            self.assertTrue(slo_ok["rto_rpo_ok"])

            # Výběr WAL snímku s cutoffem k okamžiku výpadku (10:00) musí zvolit snímek A (09:46), nikoli B (10:46)!
            snap_a = "a" * 64
            snap_b = "b" * 64
            picked_dump = []

            def fake_restic(_ca, _env, args, check=True):
                self.assertEqual(args[:2], ["snapshots", "--no-lock"])
                return subprocess.CompletedProcess(
                    args,
                    0,
                    stdout=json.dumps(
                        [
                            {"id": snap_a, "time": "2026-12-15T09:46:00+00:00"},
                            {"id": snap_b, "time": "2026-12-15T10:46:00+00:00"},
                        ]
                    ),
                    stderr="",
                )

            class _FakePopen:
                def __init__(self, cmd, **_kw):
                    picked_dump.append(cmd)
                    self.stdout = io.BytesIO(b"")

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

                def wait(self):
                    return 0

            def fake_exec(cmd, **kw):
                if "bash" in cmd:
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps({
                            "flush_utc": "2026-12-15T09:46:00+00:00",
                            "pitr_target": "polarita_0123456789abcdef0123456789abcdef",
                            "wal_segment": "0000000100000009000000AA",
                        }),
                        stderr="",
                    )
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            staged = obnov_mod.stage_remote_wal_into_container(
                "restic-obnova-test",
                remote_wal_env={},
                remote_ca="/etc/ssl/certs/ca-certificates.crt",
                max_snapshot_time_utc="2026-12-15T10:00:00+00:00",
                restic_runner=fake_restic,
                popen_factory=_FakePopen,
                exec_runner=fake_exec,
            )
            self.assertEqual(staged["remote_wal_snapshot_id"], snap_a)
            self.assertIn(snap_a, picked_dump[0])

            # Neúplné wal-sync-meta.json bez flush_utc / wal_segment nesmí tiše projít
            def fake_exec_incomplete(cmd, **kw):
                if "bash" in cmd:
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps({"pitr_target": "polarita_0123456789abcdef0123456789abcdef"}),
                        stderr="",
                    )
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with self.assertRaises(RuntimeError):
                obnov_mod.stage_remote_wal_into_container(
                    "restic-obnova-test",
                    remote_wal_env={},
                    remote_ca="/etc/ssl/certs/ca-certificates.crt",
                    max_snapshot_time_utc="2026-12-15T10:00:00+00:00",
                    restic_runner=fake_restic,
                    popen_factory=_FakePopen,
                    exec_runner=fake_exec_incomplete,
                )

            # Regrese (1): flush 09:59, ale completed_utc 10:02 (> výpadek 10:00) -> NENÍ dostupný k výpadku -> FAIL!
            late_receipt = Path(tmp) / "late-wal.json"
            late_receipt.write_text(
                json.dumps(
                    {
                        "ok": True,
                        "vzdaleny_wal_overen": True,
                        "flush_utc": "2026-12-15T09:59:00+00:00",
                        "completed_utc": "2026-12-15T10:02:00+00:00",
                        "vzdaleny_snimek_id": snap_a,
                    }
                ),
                encoding="utf-8",
            )
            self.assertIsNone(
                obnov_mod.resolve_pre_outage_wal_receipt("2026-12-15T10:00:00+00:00", wal_receipt_path=late_receipt)
            )
            comp_late = obnov_mod.compute_offsite_rpo(
                "2026-12-15T10:00:00+00:00",
                wal_receipt_path=late_receipt,
                offsite_receipt_path=Path(tmp) / "missing.json",
            )
            self.assertFalse(comp_late["offsite_rpo_ok"])
            slo_late_comp = obnov_mod.evaluate_recovery_point_vs_outage(
                "2026-12-15T10:00:00+00:00",
                recovered_tx_utc="2026-12-15T09:59:00+00:00",
                recovered_tx_source="pg_last_xact_replay_timestamp",
                wal_flush_utc="2026-12-15T09:59:00+00:00",
                wal_completed_utc="2026-12-15T10:02:00+00:00",
                wal_snap_id=snap_a,
                rto_s=1800,
                remote_verified=True,
            )
            self.assertTrue(slo_late_comp["bod_po_vypadku"])
            self.assertFalse(slo_late_comp["rpo_ok"])
            self.assertFalse(slo_late_comp["offsite_rpo_ok"])
            self.assertFalse(slo_late_comp["rto_rpo_ok"])

            # Regrese (2): obnovená transakce 10:05 (> výpadek 10:00) se NESMÍ oříznout na 0 s OK!
            slo_future_tx = obnov_mod.evaluate_recovery_point_vs_outage(
                "2026-12-15T10:00:00+00:00",
                recovered_tx_utc="2026-12-15T10:05:00+00:00",
                recovered_tx_source="pg_last_xact_replay_timestamp",
                wal_flush_utc="2026-12-15T09:59:00+00:00",
                wal_completed_utc="2026-12-15T09:59:30+00:00",
                wal_snap_id=snap_a,
                rto_s=1800,
                remote_verified=True,
            )
            self.assertTrue(slo_future_tx["bod_po_vypadku"])
            self.assertEqual(slo_future_tx["rpo_vypadek_s"], -300.0)
            self.assertFalse(slo_future_tx["rpo_ok"])
            self.assertFalse(slo_future_tx["offsite_rpo_ok"])
            self.assertFalse(slo_future_tx["rto_rpo_ok"])

            # Regrese (3): chybějící last_xact_replay_utc (náhradní checkpoint 09:59:30 nebo jiný cluster) -> FAIL při vzdáleném PITR!
            for fallback_src in ("pg_control_checkpoint_time", "restored_cluster_max_tx"):
                slo_fallback = obnov_mod.evaluate_recovery_point_vs_outage(
                    "2026-12-15T10:00:00+00:00",
                    recovered_tx_utc="2026-12-15T09:59:30+00:00",
                    recovered_tx_source=fallback_src,
                    wal_flush_utc="2026-12-15T09:59:30+00:00",
                    wal_completed_utc="2026-12-15T09:59:40+00:00",
                    wal_snap_id=snap_a,
                    rto_s=1800,
                    remote_verified=True,
                    require_exact_pitr_tx=True,
                )
                self.assertFalse(slo_fallback["posledni_transakce_presny_dukaz"])
                self.assertEqual(slo_fallback["rpo_vypadek_s"], 30.0)
                self.assertFalse(slo_fallback["rpo_ok"])
                self.assertFalse(slo_fallback["offsite_rpo_ok"])
                self.assertFalse(slo_fallback["rto_rpo_ok"])

    def test_m24_run_dr_restore_drill_enforces_outage_rpo_900_901_1140_and_flags(self) -> None:
        m24_mod = _load_module("polarita_m24_e2e_54", ROOT / "nasazeni" / "produkce" / "overeni-vlna4-master-plan-e2e.py")
        snap = "c" * 64
        ref_now = datetime(2026, 12, 15, 11, 0, 0, tzinfo=timezone.utc)

        def _run_with_restore(restore_obj: dict) -> dict:
            with tempfile.TemporaryDirectory() as tmp:
                rpath = Path(tmp) / "posledni-overena-obnova.json"
                opath = Path(tmp) / "posledni-offsite-zaloha.json"
                rpath.write_text(json.dumps(restore_obj), encoding="utf-8")
                opath.write_text(
                    json.dumps(
                        {
                            "ok": True,
                            "status": "OK",
                            "cas_utc": "2026-12-15T10:30:00+00:00",
                            "posledni_snimek_id": snap,
                            "posledni_snimek_cas": "2026-12-15T09:50:00+00:00",
                            "vzdalene_snimky": [{"id": snap, "original": snap}],
                        }
                    ),
                    encoding="utf-8",
                )
                return m24_mod.run_dr_restore_drill(
                    restore_evidence_path=rpath,
                    offsite_evidence_path=opath,
                    now_utc=ref_now,
                )

        def _base_v2(*, tx_utc: str, wal_utc: str, rpo_tx_s: float, rpo_vyp_s: float, rto_rpo_ok: bool) -> dict:
            return {
                "format_dukazu": "outage_point_v2",
                "zdroj_obnovy": "remote-offsite-restic+wal",
                "zahajeno_utc": "2026-12-15T10:00:00+00:00",
                "dokonceno_utc": "2026-12-15T10:40:00+00:00",
                "obnova_s": 2400,
                "restic_snapshot": snap,
                "vzdaleny_snimek_id": snap,
                "vzdaleny_zdroj_overen": True,
                "vzdaleny_wal_obnoven": True,
                "vzdaleny_wal_snimek_id": snap,
                "vzdaleny_wal_segment": "000000010000000A00000000",
                "pitr_zdroj": "remote-offsite-wal-archiv",
                "pitr_zdroj_overen": True,
                "pitr_target": "polarita_0123456789abcdef0123456789abcdef",
                "pitr_before_lsn": "A/6BBAF60",
                "pitr_after_lsn": "A/6BBE110",
                "pitr_replay_lsn": "A/6BBAF60",
                "wal_dostupnost_pred_vypadkem_overena": True,
                "vzdaleny_wal_flush_utc": wal_utc,
                "obnoveny_wal_completed_utc": wal_utc,
                "snimek_cas_utc": wal_utc,
                "posledni_transakce_utc": tx_utc,
                "posledni_transakce_zdroj": "pg_last_xact_replay_timestamp",
                "posledni_transakce_presny_dukaz": True,
                "bod_po_vypadku": False,
                "rpo_transakce_s": rpo_tx_s,
                "rpo_vypadek_s": rpo_vyp_s,
                "rpo_s": rpo_vyp_s,
                "offsite_rpo_s": rpo_vyp_s,
                "rpo_ok": rto_rpo_ok,
                "offsite_rpo_ok": rto_rpo_ok,
                "rto_ok": True,
                "vzdalena_rto_rpo_ok": rto_rpo_ok,
                "rto_rpo_ok": rto_rpo_ok,
                "muj_profil_overeno": True,
            }

        # 900 s (přesně na hranici 15 min) -> PASS
        res_900 = _run_with_restore(
            _base_v2(
                tx_utc="2026-12-15T09:45:00+00:00",
                wal_utc="2026-12-15T09:46:00+00:00",
                rpo_tx_s=60.0,
                rpo_vyp_s=900.0,
                rto_rpo_ok=True,
            )
        )
        self.assertTrue(res_900["passed"], msg=res_900["errors"])
        self.assertEqual(res_900["evidence_format"], "outage_point_v2")
        self.assertEqual(res_900["rpo_measured_seconds"], 900.0)

        # 901 s (přes 15 min o 1 s, i když rpo_transakce_s k WAL je jen 61 s) -> FAIL!
        res_901 = _run_with_restore(
            _base_v2(
                tx_utc="2026-12-15T09:44:59+00:00",
                wal_utc="2026-12-15T09:46:00+00:00",
                rpo_tx_s=61.0,
                rpo_vyp_s=901.0,
                rto_rpo_ok=False,
            )
        )
        self.assertFalse(res_901["passed"])
        self.assertEqual(res_901["rpo_measured_seconds"], 901.0)
        codes_901 = {e["code"] for e in res_901["errors"]}
        self.assertIn("RPO_SLO_EXCEEDED", codes_901)
        self.assertIn("RESTORE_SLO_FLAG_FAILED", codes_901)

        # 1140 s (Codex P1: start 10:00, WAL A 09:46, tx 09:41, rpo_transakce_s=300, rpo_vypadek_s=1140) -> FAIL!
        res_1140 = _run_with_restore(
            _base_v2(
                tx_utc="2026-12-15T09:41:00+00:00",
                wal_utc="2026-12-15T09:46:00+00:00",
                rpo_tx_s=300.0,
                rpo_vyp_s=1140.0,
                rto_rpo_ok=False,
            )
        )
        self.assertFalse(res_1140["passed"])
        self.assertEqual(res_1140["rpo_measured_seconds"], 1140.0)
        self.assertIn("RPO_SLO_EXCEEDED", {e["code"] for e in res_1140["errors"]})

        # Zfalšované rpo_vypadek_s=300 při skutečném zahajeno_utc - posledni_transakce_utc = 1140 -> FAIL (rozpor)!
        forged = _base_v2(
            tx_utc="2026-12-15T09:41:00+00:00",
            wal_utc="2026-12-15T09:46:00+00:00",
            rpo_tx_s=300.0,
            rpo_vyp_s=300.0,
            rto_rpo_ok=True,
        )
        res_forged = _run_with_restore(forged)
        self.assertFalse(res_forged["passed"])
        self.assertIn("RESTORE_RPO_OUTAGE_INCONSISTENT", {e["code"] for e in res_forged["errors"]})
        self.assertIn("RPO_SLO_EXCEEDED", {e["code"] for e in res_forged["errors"]})

        # Regrese chain.log celého rozhodovacího řetězce main():
        # 10:00, flush 09:59, snapshot.time 09:59:10, completed_utc 10:02, tx 09:58:50 ->
        # pre_outage_wal je None, NENAHRAZUJE se snapshot.time -> FAIL (wal_dostupnost_pred_vypadkem_overena=False)!
        with tempfile.TemporaryDirectory() as tmp:
            late_p = Path(tmp) / "late.json"
            late_p.write_text(
                json.dumps(
                    {
                        "ok": True,
                        "vzdaleny_wal_overen": True,
                        "vzdaleny_snimek_id": snap,
                        "flush_utc": "2026-12-15T09:59:00+00:00",
                        "vzdaleny_snimek_cas_utc": "2026-12-15T09:59:10+00:00",
                        "completed_utc": "2026-12-15T10:02:00+00:00",
                    }
                ),
                encoding="utf-8",
            )
            no_comp_p = Path(tmp) / "nocomp.json"
            no_comp_p.write_text(
                json.dumps(
                    {
                        "ok": True,
                        "vzdaleny_wal_overen": True,
                        "vzdaleny_snimek_id": snap,
                        "flush_utc": "2026-12-15T09:59:00+00:00",
                        "vzdaleny_snimek_cas_utc": "2026-12-15T09:59:10+00:00",
                    }
                ),
                encoding="utf-8",
            )
            ok_p = Path(tmp) / "ok.json"
            ok_p.write_text(
                json.dumps(
                    {
                        "ok": True,
                        "vzdaleny_wal_overen": True,
                        "vzdaleny_snimek_id": snap,
                        "flush_utc": "2026-12-15T09:59:00+00:00",
                        "vzdaleny_snimek_cas_utc": "2026-12-15T09:59:10+00:00",
                        "completed_utc": "2026-12-15T09:59:30+00:00",
                        "pitr_target": "polarita_0123456789abcdef0123456789abcdef",
                        "pitr_before_lsn": "A/6BBAF60",
                        "pitr_after_lsn": "A/6BBE110",
                        "wal_segment": "000000010000000A00000000",
                    }
                ),
                encoding="utf-8",
            )
            staged_info = {
                "remote_wal_snapshot_id": snap,
                "remote_wal_snapshot_time": "2026-12-15T09:59:10+00:00",
                "remote_wal_flush_utc": "2026-12-15T09:59:00+00:00",
                "remote_wal_pitr_target": "polarita_0123456789abcdef0123456789abcdef",
                "remote_wal_segment": "000000010000000A00000000",
            }
            tx_inf = {
                "snimek_cas_utc": "2026-12-15T09:59:00+00:00",
                "posledni_transakce_utc": "2026-12-15T09:58:50+00:00",
                "posledni_transakce_zdroj": "pg_last_xact_replay_timestamp",
                "rpo_transakce_s": 10.0,
            }
            # (a) completed_utc 10:02 -> pre_outage_wal=None -> řetězec FAIL!
            pre_late = obnov_mod.resolve_pre_outage_wal_receipt("2026-12-15T10:00:00+00:00", wal_receipt_path=late_p)
            self.assertIsNone(pre_late)
            chain_late = obnov_mod.evaluate_remote_restore_chain(
                "2026-12-15T10:00:00+00:00",
                pre_outage_wal=pre_late,
                remote_wal_staged=staged_info,
                tx_info=tx_inf,
                rto_s=1800,
            )
            self.assertFalse(chain_late["wal_dostupnost_pred_vypadkem_overena"])
            self.assertEqual(chain_late["obnoveny_wal_completed_utc"], "")
            self.assertFalse(chain_late["offsite_rpo_ok"])
            self.assertFalse(chain_late["rto_rpo_ok"])

            # (b) chybějící completed_utc (jen snapshot.time 09:59:10) -> pre_outage_wal=None -> FAIL!
            pre_nocomp = obnov_mod.resolve_pre_outage_wal_receipt("2026-12-15T10:00:00+00:00", wal_receipt_path=no_comp_p)
            self.assertIsNone(pre_nocomp)
            chain_nocomp = obnov_mod.evaluate_remote_restore_chain(
                "2026-12-15T10:00:00+00:00",
                pre_outage_wal=pre_nocomp,
                remote_wal_staged=staged_info,
                tx_info=tx_inf,
                rto_s=1800,
            )
            self.assertFalse(chain_nocomp["rto_rpo_ok"])

            # (c) platné completed_utc 09:59:30 <= 10:00 pro totéž ID -> PASS (RPO 70 s) + regrese readback other_target!
            pre_ok = obnov_mod.resolve_pre_outage_wal_receipt("2026-12-15T10:00:00+00:00", wal_receipt_path=ok_p)
            self.assertIsNotNone(pre_ok)
            self.assertEqual(pre_ok["pitr_target"], "polarita_0123456789abcdef0123456789abcdef")
            self.assertEqual(pre_ok["wal_segment"], "000000010000000A00000000")
            pitr_meta_ok = {
                "pitr_source": "remote-offsite-wal-archiv",
                "pitr_target": "polarita_0123456789abcdef0123456789abcdef",
                "pitr_before_lsn": "A/6BBAF60",
                "pitr_after_lsn": "A/6BBE110",
                "replay_lsn": "A/6BBAF60",
            }
            chain_ok = obnov_mod.evaluate_remote_restore_chain(
                "2026-12-15T10:00:00+00:00",
                pre_outage_wal=pre_ok,
                remote_wal_staged=staged_info,
                tx_info=tx_inf,
                rto_s=1800,
                pitr_meta=pitr_meta_ok,
            )
            self.assertTrue(chain_ok["wal_dostupnost_pred_vypadkem_overena"])
            self.assertTrue(chain_ok["pitr_zdroj_overen"])
            self.assertEqual(chain_ok["obnoveny_wal_completed_utc"], "2026-12-15T09:59:30+00:00")
            self.assertEqual(chain_ok["rpo_vypadek_s"], 70.0)
            self.assertTrue(chain_ok["rto_rpo_ok"])

            # Regrese n31/native.log (readback other_target): stejné ID i segment, odlišný pitr_target po načtení ze souboru -> FAIL!
            other_p = Path(tmp) / "other_target.json"
            other_p.write_text(
                json.dumps(
                    {
                        "ok": True,
                        "vzdaleny_wal_overen": True,
                        "vzdaleny_snimek_id": snap,
                        "flush_utc": "2026-12-15T09:59:00+00:00",
                        "completed_utc": "2026-12-15T09:59:30+00:00",
                        "pitr_target": "polarita_ffffffffffffffffffffffffffffffff",
                        "pitr_before_lsn": "A/6BBAF60",
                        "pitr_after_lsn": "A/6BBE110",
                        "wal_segment": "000000010000000A00000000",
                    }
                ),
                encoding="utf-8",
            )
            pre_other = obnov_mod.resolve_pre_outage_wal_receipt("2026-12-15T10:00:00+00:00", wal_receipt_path=other_p)
            self.assertIsNotNone(pre_other)
            self.assertFalse(obnov_mod.verify_remote_pitr_meta(pitr_meta_ok, staged_info, pre_outage_wal=pre_other)["pitr_zdroj_overen"])
            chain_other = obnov_mod.evaluate_remote_restore_chain(
                "2026-12-15T10:00:00+00:00",
                pre_outage_wal=pre_other,
                remote_wal_staged=staged_info,
                tx_info=tx_inf,
                rto_s=1800,
                pitr_meta=pitr_meta_ok,
            )
            self.assertFalse(chain_other["pitr_zdroj_overen"])
            self.assertFalse(chain_other["rto_rpo_ok"])

            # (d) N25 run_dr_restore_drill odmítne důkaz bez obnoveny_wal_completed_utc u vzdáleného WAL!
            missing_comp_doc = _base_v2(
                tx_utc="2026-12-15T09:58:50+00:00",
                wal_utc="2026-12-15T09:59:00+00:00",
                rpo_tx_s=10.0,
                rpo_vyp_s=70.0,
                rto_rpo_ok=True,
            )
            missing_comp_doc["obnoveny_wal_completed_utc"] = ""
            res_missing_comp = _run_with_restore(missing_comp_doc)
            self.assertFalse(res_missing_comp["passed"])
            self.assertIn("RESTORE_WAL_COMPLETION_UNVERIFIED", {e["code"] for e in res_missing_comp["errors"]})

            # (e) Starší tvar e07d7921 (legacy_1140_as_300: bez zahajeno_utc a bez dokončení WAL, s offsite_rpo_s=240, rpo_s=300, booleany True) -> FAIL!
            legacy_e07 = {
                "restic_snapshot": snap,
                "zdroj_obnovy": "remote-offsite-restic+wal",
                "vzdaleny_zdroj_overen": True,
                "vzdaleny_wal_obnoven": True,
                "vzdaleny_wal_snimek_id": snap,
                "vzdaleny_snimek_id": snap,
                "snimek_cas_utc": "2026-12-15T09:46:00+00:00",
                "posledni_transakce_utc": "2026-12-15T09:41:00+00:00",
                "posledni_transakce_zdroj": "pg_last_xact_replay_timestamp",
                "rpo_transakce_s": 300.0,
                "rpo_s": 300.0,
                "offsite_rpo_s": 240.0,
                "rpo_ok": True,
                "offsite_rpo_ok": True,
                "rto_ok": True,
                "vzdalena_rto_rpo_ok": True,
                "rto_rpo_ok": True,
                "obnova_s": 2400,
                "dokonceno_utc": "2026-12-15T10:40:00+00:00",
                "muj_profil_overeno": True,
            }
            res_e07 = _run_with_restore(legacy_e07)
            self.assertFalse(res_e07["passed"])
            self.assertEqual(res_e07["evidence_format"], "legacy_pre_v2_remote")
            codes_e07 = {e["code"] for e in res_e07["errors"]}
            self.assertIn("RESTORE_OUTAGE_POINT_EVIDENCE_INCOMPLETE", codes_e07)
            self.assertIn("RESTORE_OUTAGE_START_MISSING", codes_e07)
            self.assertIn("RESTORE_WAL_COMPLETION_UNVERIFIED", codes_e07)

            # (f) Chybějící zdroj tx / chybějící ID WAL / chybějící rto_rpo_ok / vzdaleny_wal_obnoven=False při remote+wal -> FAIL!
            for mut_name, mut_fn, expected_code in (
                ("missing_tx_src", lambda d: d.update({"posledni_transakce_zdroj": ""}), "RESTORE_EXACT_TX_PROOF_MISSING"),
                ("missing_wal_id", lambda d: d.update({"vzdaleny_wal_snimek_id": ""}), "RESTORE_WAL_SNAPSHOT_MISSING"),
                ("missing_rto_rpo_ok", lambda d: d.pop("rto_rpo_ok", None), "RESTORE_SLO_FLAG_MISSING"),
                ("wal_flag_false", lambda d: d.update({"vzdaleny_wal_obnoven": False}), "RESTORE_WAL_STATE_INCONSISTENT"),
            ):
                doc_m = _base_v2(
                    tx_utc="2026-12-15T09:58:50+00:00",
                    wal_utc="2026-12-15T09:59:00+00:00",
                    rpo_tx_s=10.0,
                    rpo_vyp_s=70.0,
                    rto_rpo_ok=True,
                )
                mut_fn(doc_m)
                res_m = _run_with_restore(doc_m)
                self.assertFalse(res_m["passed"], msg=mut_name)
                self.assertIn(expected_code, {e["code"] for e in res_m["errors"]}, msg=f"{mut_name}: {res_m['errors']}")

            # (g) Rozpor RTO: zahajeno 10:00 -> dokonceno 11:10 (4200 s > 3600 s), ale obnova_s=3000 -> FAIL!
            doc_rto = _base_v2(
                tx_utc="2026-12-15T09:58:50+00:00",
                wal_utc="2026-12-15T09:59:00+00:00",
                rpo_tx_s=10.0,
                rpo_vyp_s=70.0,
                rto_rpo_ok=True,
            )
            doc_rto["dokonceno_utc"] = "2026-12-15T11:10:00+00:00"
            doc_rto["obnova_s"] = 3000
            res_rto = _run_with_restore(doc_rto)
            self.assertFalse(res_rto["passed"])
            codes_rto = {e["code"] for e in res_rto["errors"]}
            self.assertIn("RESTORE_RTO_INCONSISTENT", codes_rto)
            self.assertIn("RTO_SLO_EXCEEDED", codes_rto)
            self.assertEqual(res_rto["rto_measured_seconds"], 4200.0)

            # (h) Lokální výstup `local_restore_v2` (naplanuj.sh bez --zdroj-vzdaleny) se NESMÍ překlasifikovat
            #     na `outage_point_v2` ani při blízkém ani při starším snímku; při require_remote_restore=True selže!
            local_v2_near = {
                "format_dukazu": "local_restore_v2",
                "zdroj_obnovy": "local-restic+remote-verified",
                "zahajeno_utc": "2026-12-15T10:00:00+00:00",
                "dokonceno_utc": "2026-12-15T10:25:00+00:00",
                "obnova_s": 1500,
                "rto_s": 1500,
                "restic_snapshot": snap,
                "vzdaleny_snimek_id": snap,
                "vzdaleny_zdroj_overen": True,
                "vzdaleny_wal_obnoven": False,
                "vzdaleny_wal_snimek_id": "",
                "obnoveny_wal_completed_utc": "",
                "wal_dostupnost_pred_vypadkem_overena": False,
                "snimek_cas_utc": "2026-12-15T09:59:58+00:00",
                "posledni_transakce_utc": "2026-12-15T09:59:00+00:00",
                "posledni_transakce_zdroj": "pg_last_xact_replay_timestamp",
                "posledni_transakce_presny_dukaz": True,
                "bod_po_vypadku": False,
                "rpo_transakce_s": 58.0,
                "rpo_vypadek_s": None,
                "rpo_s": 58.0,
                "offsite_rpo_s": 120.0,
                "rpo_ok": True,
                "offsite_rpo_ok": True,
                "rto_ok": True,
                "lokalni_rto_rpo_ok": True,
                "vzdalena_rto_rpo_ok": True,
                "rto_rpo_ok": True,
                "muj_profil_overeno": True,
            }
            res_loc_near = _run_with_restore(local_v2_near)
            self.assertTrue(res_loc_near["passed"], msg=res_loc_near["errors"])
            self.assertEqual(res_loc_near["evidence_format"], "local_restore_v2")
            self.assertFalse(res_loc_near["remote_restore_verified"])

            local_v2_older = dict(local_v2_near)
            local_v2_older["snimek_cas_utc"] = "2026-12-15T09:30:10+00:00"
            local_v2_older["posledni_transakce_utc"] = "2026-12-15T09:30:00+00:00"
            local_v2_older["rpo_transakce_s"] = 10.0
            local_v2_older["rpo_s"] = 10.0
            res_loc_older = _run_with_restore(local_v2_older)
            self.assertTrue(res_loc_older["passed"], msg=res_loc_older["errors"])
            self.assertEqual(res_loc_older["evidence_format"], "local_restore_v2")
            self.assertFalse(res_loc_older["remote_restore_verified"])

            # S require_remote_restore=True lokální důkaz NEPROJDE (vyžaduje se plný vzdálený outage_point_v2)
            with tempfile.TemporaryDirectory() as tmp_req:
                rpath = Path(tmp_req) / "posledni-overena-obnova.json"
                opath = Path(tmp_req) / "posledni-offsite-zaloha.json"
                rpath.write_text(json.dumps(local_v2_near), encoding="utf-8")
                opath.write_text(
                    json.dumps(
                        {
                            "status": "OK",
                            "ok": True,
                            "scope_verified": True,
                            "posledni_snimek_id": snap,
                            "posledni_snimek_original": snap,
                            "pocet_snimku": 5,
                            "cas_utc": "2026-12-15T09:55:00+00:00",
                            "posledni_snimek_cas": "2026-12-15T09:50:00+00:00",
                            "vzdalene_snimky": [{"id": snap, "original": snap}],
                        }
                    ),
                    encoding="utf-8",
                )
                res_req = m24_mod.run_dr_restore_drill(
                    restore_evidence_path=rpath,
                    offsite_evidence_path=opath,
                    now_utc=ref_now,
                    require_remote_restore=True,
                )
                self.assertFalse(res_req["passed"])
                self.assertIn("RESTORE_REMOTE_PROOF_REQUIRED", {e["code"] for e in res_req["errors"]})

            # Oddělená cesta pro poslední vzdálenou obnovu musí být shodná v obnov.py i N25
            self.assertEqual(obnov_mod.REMOTE_RESTORE_EVIDENCE_PATH, m24_mod.DEFAULT_REMOTE_RESTORE_EVIDENCE_PATH)
            self.assertEqual(obnov_mod.REMOTE_RESTORE_EVIDENCE_PATH.name, "posledni-vzdalena-obnova.json")
            self.assertIn("REMOTE_RESTORE_EVIDENCE_PATH", (ZALOHY_DIR / "obnov.py").read_text(encoding="utf-8"))

            # (i) Křížové kontroly N25 z flow.log: rozpor WAL ID, flush po dokončení, rto_s=4200 vs obnova_s=3000, chybějící flagy
            other_wal = "b" * 64
            flow_cases = (
                (
                    "wal_id_mismatch",
                    lambda d: d.update({"offsite_wal_snimek_id": other_wal}),
                    {"RESTORE_WAL_ID_INCONSISTENT"},
                ),
                (
                    "flush_after_completed_and_outage",
                    lambda d: d.update(
                        {
                            "obnoveny_wal_completed_utc": "2026-12-15T09:59:40+00:00",
                            "vzdaleny_wal_flush_utc": "2026-12-15T10:02:00+00:00",
                        }
                    ),
                    {"RESTORE_WAL_FLUSH_INCONSISTENT", "RESTORE_POINT_AFTER_OUTAGE"},
                ),
                (
                    "flush_after_completed_before_outage",
                    lambda d: d.update(
                        {
                            "obnoveny_wal_completed_utc": "2026-12-15T09:59:40+00:00",
                            "vzdaleny_wal_flush_utc": "2026-12-15T09:59:50+00:00",
                        }
                    ),
                    {"RESTORE_WAL_FLUSH_INCONSISTENT"},
                ),
                (
                    "rto_s_4200_vs_obnova_3000",
                    lambda d: d.update(
                        {
                            "dokonceno_utc": "2026-12-15T10:50:00+00:00",
                            "obnova_s": 3000,
                            "rto_s": 4200,
                        }
                    ),
                    {"RESTORE_RTO_INCONSISTENT", "RTO_SLO_EXCEEDED"},
                ),
                (
                    "missing_wal_pre_outage_flag",
                    lambda d: d.pop("wal_dostupnost_pred_vypadkem_overena", None),
                    {"RESTORE_SLO_FLAG_MISSING"},
                ),
                (
                    "missing_exact_tx_flag",
                    lambda d: d.pop("posledni_transakce_presny_dukaz", None),
                    {"RESTORE_SLO_FLAG_MISSING"},
                ),
                (
                    "missing_bod_po_vypadku_flag",
                    lambda d: d.pop("bod_po_vypadku", None),
                    {"RESTORE_SLO_FLAG_MISSING"},
                ),
                (
                    "null_bod_po_vypadku_flag",
                    lambda d: d.update({"bod_po_vypadku": None}),
                    {"RESTORE_SLO_FLAG_MISSING"},
                ),
            )
            for cname, mut_fn, expected_codes in flow_cases:
                doc_f = _base_v2(
                    tx_utc="2026-12-15T09:58:50+00:00",
                    wal_utc="2026-12-15T09:59:40+00:00",
                    rpo_tx_s=50.0,
                    rpo_vyp_s=70.0,
                    rto_rpo_ok=True,
                )
                doc_f["offsite_wal_snimek_id"] = snap
                doc_f["vzdaleny_wal_flush_utc"] = "2026-12-15T09:59:30+00:00"
                doc_f["rto_s"] = 2400
                mut_fn(doc_f)
                res_f = _run_with_restore(doc_f)
                self.assertFalse(res_f["passed"], msg=cname)
                got_codes = {e["code"] for e in res_f["errors"]}
                for ec in expected_codes:
                    self.assertIn(ec, got_codes, msg=f"{cname}: {res_f['errors']}")
                if cname == "rto_s_4200_vs_obnova_3000":
                    self.assertEqual(res_f["rto_measured_seconds"], 4200.0)

            # (j) remote_restore_verified nesmí být True, pokud selže muj_profil_overeno nebo vazba vzdáleného snapshotu!
            doc_no_prof = _base_v2(
                tx_utc="2026-12-15T09:58:50+00:00",
                wal_utc="2026-12-15T09:59:40+00:00",
                rpo_tx_s=50.0,
                rpo_vyp_s=70.0,
                rto_rpo_ok=True,
            )
            doc_no_prof["muj_profil_overeno"] = False
            res_no_prof = _run_with_restore(doc_no_prof)
            self.assertFalse(res_no_prof["passed"])
            self.assertFalse(res_no_prof["remote_restore_verified"])
            self.assertIn("RESTORE_MUJ_PROFIL_UNVERIFIED", {e["code"] for e in res_no_prof["errors"]})

            doc_bad_link = _base_v2(
                tx_utc="2026-12-15T09:58:50+00:00",
                wal_utc="2026-12-15T09:59:40+00:00",
                rpo_tx_s=50.0,
                rpo_vyp_s=70.0,
                rto_rpo_ok=True,
            )
            doc_bad_link["vzdaleny_snimek_id"] = "d" * 64
            res_bad_link = _run_with_restore(doc_bad_link)
            self.assertFalse(res_bad_link["passed"])
            self.assertFalse(res_bad_link["remote_restore_verified"])
            self.assertIn("RESTORE_REMOTE_LINKAGE_MISMATCH", {e["code"] for e in res_bad_link["errors"]})

            # (k) CLI --require-remote-restore a Wave4MasterPlanRunner bez --restore-evidence čtou DEFAULT_REMOTE_RESTORE_EVIDENCE_PATH
            parsed_strict = m24_mod.build_parser().parse_args(["--require-remote-restore"])
            self.assertTrue(parsed_strict.require_remote_restore)
            self.assertIsNone(parsed_strict.restore_evidence)
            runner_strict = m24_mod.Wave4MasterPlanRunner(require_remote_restore=True)
            self.assertTrue(runner_strict.require_remote_restore)
            self.assertEqual(runner_strict.restore_evidence_path, m24_mod.DEFAULT_REMOTE_RESTORE_EVIDENCE_PATH)
            runner_default = m24_mod.Wave4MasterPlanRunner()
            self.assertFalse(runner_default.require_remote_restore)
            self.assertEqual(runner_default.restore_evidence_path, m24_mod.DEFAULT_RESTORE_EVIDENCE_PATH)

            # (l) N25 odmítne pád vzdáleného WAL na snapshot-pgbackrest i jednotlivě odebraná povinná PITR pole a rozpor vůči předstartovnímu WAL dokladu
            doc_bad_pitr = _base_v2(
                tx_utc="2026-12-15T09:58:50+00:00",
                wal_utc="2026-12-15T09:59:40+00:00",
                rpo_tx_s=50.0,
                rpo_vyp_s=70.0,
                rto_rpo_ok=True,
            )
            doc_bad_pitr["pitr_zdroj"] = "snapshot-pgbackrest"
            res_bad_pitr = _run_with_restore(doc_bad_pitr)
            self.assertFalse(res_bad_pitr["passed"])
            self.assertFalse(res_bad_pitr["remote_restore_verified"])
            self.assertIn("RESTORE_PITR_SOURCE_MISMATCH", {e["code"] for e in res_bad_pitr["errors"]})

            for field_name, exp_code in (
                ("pitr_zdroj", "RESTORE_PITR_SOURCE_MISMATCH"),
                ("pitr_zdroj_overen", "RESTORE_PITR_SOURCE_MISMATCH"),
                ("pitr_target", "RESTORE_PITR_TARGET_MISSING"),
                ("pitr_replay_lsn", "RESTORE_PITR_LSN_MISSING"),
                ("vzdaleny_wal_segment", "RESTORE_WAL_SEGMENT_MISSING"),
                ("vzdaleny_wal_flush_utc", "RESTORE_WAL_FLUSH_INCONSISTENT"),
            ):
                doc_omit = _base_v2(
                    tx_utc="2026-12-15T09:58:50+00:00",
                    wal_utc="2026-12-15T09:59:40+00:00",
                    rpo_tx_s=50.0,
                    rpo_vyp_s=70.0,
                    rto_rpo_ok=True,
                )
                doc_omit.pop(field_name, None)
                res_omit = _run_with_restore(doc_omit)
                self.assertFalse(res_omit["passed"], msg=field_name)
                self.assertFalse(res_omit["remote_restore_verified"], msg=field_name)
                self.assertIn(exp_code, {e["code"] for e in res_omit["errors"]}, msg=f"{field_name}: {res_omit['errors']}")

            # Kontrola shody s nezávislým předstartovním WAL dokladem (wal_receipt_path)
            with tempfile.TemporaryDirectory() as tmp_wal:
                rpath = Path(tmp_wal) / "posledni-vzdalena-obnova.json"
                opath = Path(tmp_wal) / "posledni-offsite-zaloha.json"
                wpath = Path(tmp_wal) / "posledni-offsite-wal.json"
                doc_good_w = _base_v2(
                    tx_utc="2026-12-15T09:58:50+00:00",
                    wal_utc="2026-12-15T09:59:40+00:00",
                    rpo_tx_s=50.0,
                    rpo_vyp_s=70.0,
                    rto_rpo_ok=True,
                )
                doc_good_w["vzdaleny_wal_flush_utc"] = "2026-12-15T09:59:30+00:00"
                rpath.write_text(json.dumps(doc_good_w), encoding="utf-8")
                opath.write_text(
                    json.dumps(
                        {
                            "ok": True,
                            "status": "OK",
                            "cas_utc": "2026-12-15T10:30:00+00:00",
                            "posledni_snimek_id": snap,
                            "posledni_snimek_cas": "2026-12-15T09:50:00+00:00",
                            "vzdalene_snimky": [{"id": snap, "original": snap}],
                        }
                    ),
                    encoding="utf-8",
                )
                valid_wal_receipt = {
                    "ok": True,
                    "vzdaleny_wal_overen": True,
                    "vzdaleny_snimek_id": snap,
                    "pitr_target": "polarita_0123456789abcdef0123456789abcdef",
                    "pitr_before_lsn": "A/6BBAF60",
                    "pitr_after_lsn": "A/6BBE110",
                    "wal_segment": "000000010000000A00000000",
                    "flush_utc": "2026-12-15T09:59:30+00:00",
                    "completed_utc": "2026-12-15T09:59:40+00:00",
                }
                wpath.write_text(json.dumps(valid_wal_receipt), encoding="utf-8")
                res_wal_ok = m24_mod.run_dr_restore_drill(
                    restore_evidence_path=rpath,
                    offsite_evidence_path=opath,
                    wal_receipt_path=wpath,
                    now_utc=ref_now,
                    require_remote_restore=True,
                )
                self.assertTrue(res_wal_ok["passed"], msg=res_wal_ok["errors"])
                self.assertTrue(res_wal_ok["remote_restore_verified"])

                for wcase, wpayload, exp_code in (
                    ("empty_dict", {}, "RESTORE_PRE_OUTAGE_WAL_RECEIPT_INVALID"),
                    ("missing_target", {k: v for k, v in valid_wal_receipt.items() if k != "pitr_target"}, "RESTORE_PRE_OUTAGE_WAL_RECEIPT_INVALID"),
                    ("ok_false", {**valid_wal_receipt, "ok": False}, "RESTORE_PRE_OUTAGE_WAL_RECEIPT_INVALID"),
                    ("completed_after_outage", {**valid_wal_receipt, "completed_utc": "2026-12-15T10:02:00+00:00"}, "RESTORE_POINT_AFTER_OUTAGE"),
                    ("other_target", {**valid_wal_receipt, "pitr_target": "polarita_ffffffffffffffffffffffffffffffff"}, "RESTORE_PRE_OUTAGE_WAL_MISMATCH"),
                ):
                    wpath.write_text(json.dumps(wpayload), encoding="utf-8")
                    res_wal_bad = m24_mod.run_dr_restore_drill(
                        restore_evidence_path=rpath,
                        offsite_evidence_path=opath,
                        wal_receipt_path=wpath,
                        now_utc=ref_now,
                        require_remote_restore=True,
                    )
                    self.assertFalse(res_wal_bad["passed"], msg=wcase)
                    self.assertFalse(res_wal_bad["remote_restore_verified"], msg=wcase)
                    self.assertIn(exp_code, {e["code"] for e in res_wal_bad["errors"]}, msg=f"{wcase}: {res_wal_bad['errors']}")

                # Chybějící vzdaleny_wal_flush_utc v důkazu obnovy i při platném explicitním wal_receipt_path -> FAIL!
                wpath.write_text(json.dumps(valid_wal_receipt), encoding="utf-8")
                doc_no_flush = dict(doc_good_w)
                doc_no_flush.pop("vzdaleny_wal_flush_utc", None)
                rpath.write_text(json.dumps(doc_no_flush), encoding="utf-8")
                res_no_flush = m24_mod.run_dr_restore_drill(
                    restore_evidence_path=rpath,
                    offsite_evidence_path=opath,
                    wal_receipt_path=wpath,
                    now_utc=ref_now,
                    require_remote_restore=True,
                )
                self.assertFalse(res_no_flush["passed"])
                self.assertFalse(res_no_flush["remote_restore_verified"])
                nf_codes = {e["code"] for e in res_no_flush["errors"]}
                self.assertIn("RESTORE_WAL_FLUSH_INCONSISTENT", nf_codes)
                self.assertIn("RESTORE_PRE_OUTAGE_WAL_MISMATCH", nf_codes)

                # Regrese n39/lsn.log: LSN 0/0, A/6BBAF5F (pod dolní mezí) a A/6BBE110 (horní exkluzivní mez) -> FAIL!
                # Naopak A/6BBAF60 a A/6BBE10F uvnitř [A/6BBAF60, A/6BBE110) -> PASS!
                for bad_lsn, exp_lsn_code in (
                    ("0/0", "RESTORE_PITR_LSN_MISSING"),
                    ("A/6BBAF5F", "RESTORE_PITR_LSN_OUT_OF_RANGE"),
                    ("A/6BBE110", "RESTORE_PITR_LSN_OUT_OF_RANGE"),
                ):
                    doc_bl = dict(doc_good_w)
                    doc_bl["pitr_replay_lsn"] = bad_lsn
                    rpath.write_text(json.dumps(doc_bl), encoding="utf-8")
                    res_bl = m24_mod.run_dr_restore_drill(
                        restore_evidence_path=rpath,
                        offsite_evidence_path=opath,
                        wal_receipt_path=wpath,
                        now_utc=ref_now,
                        require_remote_restore=True,
                    )
                    self.assertFalse(res_bl["passed"], msg=bad_lsn)
                    self.assertFalse(res_bl["remote_restore_verified"], msg=bad_lsn)
                    self.assertIn(exp_lsn_code, {e["code"] for e in res_bl["errors"]}, msg=bad_lsn)
                for ok_lsn in ("A/6BBAF60", "A/6BBE10F"):
                    doc_ol = dict(doc_good_w)
                    doc_ol["pitr_replay_lsn"] = ok_lsn
                    rpath.write_text(json.dumps(doc_ol), encoding="utf-8")
                    res_ol = m24_mod.run_dr_restore_drill(
                        restore_evidence_path=rpath,
                        offsite_evidence_path=opath,
                        wal_receipt_path=wpath,
                        now_utc=ref_now,
                        require_remote_restore=True,
                    )
                    self.assertTrue(res_ol["passed"], msg=f"{ok_lsn}: {res_ol['errors']}")
                    self.assertTrue(res_ol["remote_restore_verified"], msg=ok_lsn)

                # Regrese n40 P1: 0/0 nikdy neuznat ani jako dolní mez; bez mezí v důkazu i bez wal_receipt_path -> FAIL!
                self.assertIsNone(obnov_mod.parse_pg_lsn("0/0"))
                self.assertIsNone(m24_mod._parse_pg_lsn("0/0"))
                doc_no_bounds = dict(doc_good_w)
                doc_no_bounds.pop("pitr_before_lsn", None)
                doc_no_bounds.pop("pitr_after_lsn", None)
                rpath.write_text(json.dumps(doc_no_bounds), encoding="utf-8")
                res_nb_no_wr = m24_mod.run_dr_restore_drill(
                    restore_evidence_path=rpath,
                    offsite_evidence_path=opath,
                    now_utc=ref_now,
                    require_remote_restore=True,
                )
                self.assertFalse(res_nb_no_wr["passed"])
                self.assertFalse(res_nb_no_wr["remote_restore_verified"])
                self.assertIn("RESTORE_PITR_LSN_BOUNDS_MISSING", {e["code"] for e in res_nb_no_wr["errors"]})

                # Stejný důkaz bez mezí (tvar 3d) přes Wave4MasterPlanRunner s --wal-receipt projde pro platné LSN a odmítne mimo meze
                parsed_wr = m24_mod.build_parser().parse_args(["--require-remote-restore", "--wal-receipt", str(wpath)])
                self.assertEqual(parsed_wr.wal_receipt, str(wpath))
                runner_3d = m24_mod.Wave4MasterPlanRunner(
                    restore_evidence_path=rpath,
                    offsite_evidence_path=opath,
                    wal_receipt_path=wpath,
                    now_utc=ref_now,
                    require_remote_restore=True,
                )
                runner_3d.run_dr_drill()
                self.assertTrue(runner_3d.dr_summary["passed"], msg=runner_3d.dr_summary["errors"])
                self.assertTrue(runner_3d.dr_summary["remote_restore_verified"])

                doc_zero_lower = dict(doc_good_w)
                doc_zero_lower["pitr_before_lsn"] = "0/0"
                doc_zero_lower["pitr_replay_lsn"] = "0/0"
                rpath.write_text(json.dumps(doc_zero_lower), encoding="utf-8")
                res_zl = m24_mod.run_dr_restore_drill(
                    restore_evidence_path=rpath,
                    offsite_evidence_path=opath,
                    now_utc=ref_now,
                    require_remote_restore=True,
                )
                self.assertFalse(res_zl["passed"])
                self.assertFalse(res_zl["remote_restore_verified"])

    def test_single_host_stage_mount_and_remote_pitr_source_target_verification(self) -> None:
        # 1. init_restore_container připojí jediný privátní disk mount s shift=true PŘED startem kontejneru
        calls: list[tuple] = []
        obnov_mod.init_restore_container(
            "a" * 64,
            "restic-obnova-123456789abc",
            stage_host_dir="/var/tmp/polarita-obnova-stage-test",
            runner=lambda *args, **kw: calls.append(args),
        )
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0][:3], ("incus", "init", "a" * 64))
        self.assertEqual(
            calls[1],
            (
                "incus",
                "config",
                "device",
                "add",
                "restic-obnova-123456789abc",
                "obnova-stage",
                "disk",
                "source=/var/tmp/polarita-obnova-stage-test",
                "path=/var/tmp/obnova-polarita",
                "shift=true",
            ),
        )
        self.assertEqual(calls[2], ("incus", "start", "restic-obnova-123456789abc"))

        # 2. stage_restic_snapshot_to_host_dir volá přímý restic restore --target (bez /tmp tmpfs a bez taru)
        with tempfile.TemporaryDirectory() as tmp:
            rest_cmds: list[list[str]] = []
            obnov_mod.stage_restic_snapshot_to_host_dir(
                "b" * 64,
                Path(tmp) / "stage",
                ca_file="/etc/ca.crt",
                env={"RESTIC_REPOSITORY": "rest:https://offsite.test/firma/"},
                subprocess_run=lambda cmd, **kw: rest_cmds.append(cmd),
            )
            self.assertEqual(len(rest_cmds), 1)
            self.assertIn("restore", rest_cmds[0])
            self.assertIn("--target", rest_cmds[0])
            self.assertNotIn("dump", rest_cmds[0])

        # 3. verify_remote_pitr_meta + evaluate_remote_restore_chain odmítnou pád na snapshot-pgbackrest i rozpor pitr_target
        wal_id = "d" * 64
        staged = {
            "remote_wal_snapshot_id": wal_id,
            "remote_wal_snapshot_time": "2026-12-15T09:59:10+00:00",
            "remote_wal_flush_utc": "2026-12-15T09:59:00+00:00",
            "remote_wal_pitr_target": "polarita_0123456789abcdef0123456789abcdef",
            "remote_wal_segment": "000000010000000A00000000",
        }
        pre_ok = {
            "vzdaleny_snimek_id": wal_id,
            "flush_utc": "2026-12-15T09:59:00+00:00",
            "completed_utc": "2026-12-15T09:59:30+00:00",
            "pitr_target": "polarita_0123456789abcdef0123456789abcdef",
            "pitr_before_lsn": "A/6BBAF60",
            "pitr_after_lsn": "A/6BBE110",
            "wal_segment": "000000010000000A00000000",
        }
        tx_ok = {
            "snimek_cas_utc": "2026-12-15T09:59:00+00:00",
            "posledni_transakce_utc": "2026-12-15T09:58:50+00:00",
            "posledni_transakce_zdroj": "pg_last_xact_replay_timestamp",
            "rpo_transakce_s": 10.0,
        }
        fallback_pitr = {
            "pitr_source": "snapshot-pgbackrest",
            "pitr_target": "polarita_0123456789abcdef0123456789abcdef",
            "pitr_before_lsn": "A/6BBAF60",
            "pitr_after_lsn": "A/6BBE110",
            "replay_lsn": "A/6BBAF60",
        }
        wrong_target_pitr = {
            "pitr_source": "remote-offsite-wal-archiv",
            "pitr_target": "polarita_ffffffffffffffffffffffffffffffff",
            "pitr_before_lsn": "A/6BBAF60",
            "pitr_after_lsn": "A/6BBE110",
            "replay_lsn": "A/6BBAF60",
        }
        no_lsn_pitr = {
            "pitr_source": "remote-offsite-wal-archiv",
            "pitr_target": "polarita_0123456789abcdef0123456789abcdef",
            "pitr_before_lsn": "A/6BBAF60",
            "pitr_after_lsn": "A/6BBE110",
            "replay_lsn": "",
        }
        good_pitr = {
            "pitr_source": "remote-offsite-wal-archiv",
            "pitr_target": "polarita_0123456789abcdef0123456789abcdef",
            "pitr_before_lsn": "A/6BBAF60",
            "pitr_after_lsn": "A/6BBE110",
            "replay_lsn": "A/6BBAF60",
        }
        for bad_lsn in ("0/0", "A/6BBAF5F", "A/6BBE110"):
            self.assertFalse(
                obnov_mod.verify_remote_pitr_meta({**good_pitr, "replay_lsn": bad_lsn}, staged, pre_outage_wal=pre_ok)["pitr_zdroj_overen"],
                msg=bad_lsn,
            )
        self.assertFalse(
            obnov_mod.verify_remote_pitr_meta(
                good_pitr,
                staged,
                pre_outage_wal={**pre_ok, "pitr_after_lsn": "A/6BBE111"},
            )["pitr_zdroj_overen"]
        )
        self.assertFalse(obnov_mod.verify_remote_pitr_meta(fallback_pitr, staged, pre_outage_wal=pre_ok)["pitr_zdroj_overen"])
        self.assertFalse(obnov_mod.verify_remote_pitr_meta(wrong_target_pitr, staged, pre_outage_wal=pre_ok)["pitr_zdroj_overen"])
        self.assertFalse(obnov_mod.verify_remote_pitr_meta(no_lsn_pitr, staged, pre_outage_wal=pre_ok)["pitr_zdroj_overen"])
        self.assertFalse(
            obnov_mod.verify_remote_pitr_meta(
                good_pitr,
                staged,
                pre_outage_wal={**pre_ok, "wal_segment": "000000010000000A00000001"},
            )["pitr_zdroj_overen"]
        )
        # Regrese n32 (pipeline_no_file_stale_flush): shoda ID/cíle/segmentu, ale flush_utc 09:40 vs 09:59 -> FAIL!
        stale_flush_pre = {**pre_ok, "flush_utc": "2026-12-15T09:40:00+00:00"}
        self.assertFalse(obnov_mod.verify_remote_pitr_meta(good_pitr, staged, pre_outage_wal=stale_flush_pre)["pitr_zdroj_overen"])
        chain_stale_flush = obnov_mod.evaluate_remote_restore_chain(
            "2026-12-15T10:00:00+00:00",
            pre_outage_wal=stale_flush_pre,
            remote_wal_staged=staged,
            tx_info=tx_ok,
            rto_s=1200,
            pitr_meta=good_pitr,
        )
        self.assertFalse(chain_stale_flush["pitr_zdroj_overen"])
        self.assertFalse(chain_stale_flush["rto_rpo_ok"])

        # Regrese n32 (striktní is True): ok="false" nebo vzdaleny_wal_overen=1 nesmí projít!
        with tempfile.TemporaryDirectory() as tmp_bool:
            for bname, bmut in (
                ("str_false", {"ok": "false", "vzdaleny_wal_overen": True}),
                ("int_one", {"ok": True, "vzdaleny_wal_overen": 1}),
            ):
                bp = Path(tmp_bool) / f"{bname}.json"
                bp.write_text(
                    json.dumps({**pre_ok, **bmut}),
                    encoding="utf-8",
                )
                self.assertIsNone(obnov_mod.resolve_pre_outage_wal_receipt("2026-12-15T10:00:00+00:00", wal_receipt_path=bp), msg=bname)
                rpo_b = obnov_mod.compute_offsite_rpo(
                    "2026-12-15T10:00:00+00:00",
                    wal_receipt_path=bp,
                    offsite_receipt_path=Path(tmp_bool) / "missing.json",
                )
                self.assertFalse(rpo_b["offsite_rpo_ok"], msg=bname)
                self.assertEqual(rpo_b["offsite_rpo_zdroj"], "", msg=bname)

        self.assertTrue(obnov_mod.verify_remote_pitr_meta(good_pitr, staged, pre_outage_wal=pre_ok)["pitr_zdroj_overen"])

        chain_fallback = obnov_mod.evaluate_remote_restore_chain(
            "2026-12-15T10:00:00+00:00",
            pre_outage_wal=pre_ok,
            remote_wal_staged=staged,
            tx_info=tx_ok,
            rto_s=1200,
            pitr_meta=fallback_pitr,
        )
        self.assertFalse(chain_fallback["pitr_zdroj_overen"])
        self.assertFalse(chain_fallback["rto_rpo_ok"])

        chain_wrong_target = obnov_mod.evaluate_remote_restore_chain(
            "2026-12-15T10:00:00+00:00",
            pre_outage_wal=pre_ok,
            remote_wal_staged=staged,
            tx_info=tx_ok,
            rto_s=1200,
            pitr_meta=wrong_target_pitr,
        )
        self.assertFalse(chain_wrong_target["pitr_zdroj_overen"])
        self.assertFalse(chain_wrong_target["rto_rpo_ok"])

        chain_good = obnov_mod.evaluate_remote_restore_chain(
            "2026-12-15T10:00:00+00:00",
            pre_outage_wal=pre_ok,
            remote_wal_staged=staged,
            tx_info=tx_ok,
            rto_s=1200,
            pitr_meta=good_pitr,
        )
        self.assertTrue(chain_good["pitr_zdroj_overen"])
        self.assertTrue(chain_good["rto_rpo_ok"])

        # 4. Zdrojový kód obnov.py nepoužívá /tmp tmpfs a registruje TemporaryDirectory před cleanup_restore_container (LIFO)
        src = (ZALOHY_DIR / "obnov.py").read_text(encoding="utf-8")
        self.assertNotIn('TemporaryDirectory(prefix="polarita-obnova-dump-")', src)
        self.assertIn('TemporaryDirectory(prefix="polarita-obnova-stage-", dir="/var/tmp")', src)
        self.assertLess(
            src.index('TemporaryDirectory(prefix="polarita-obnova-stage-", dir="/var/tmp")'),
            src.index("stack.callback(cleanup_restore_container, name)"),
        )
        wal_sh = ZALOHY_DIR / "wal-obnov.sh"
        self.assertEqual(subprocess.run(["bash", "-n", str(wal_sh)], check=False).returncode, 0)
        wal_sh_txt = wal_sh.read_text(encoding="utf-8")
        self.assertIn("deadline=$((SECONDS + pitr_wait_limit))", wal_sh_txt)
        self.assertIn("CASE WHEN pg_is_in_recovery() THEN pg_get_wal_replay_pause_state() ELSE 'not_in_recovery' END", wal_sh_txt)
        self.assertIn("archive-async=y", wal_sh_txt)
        self.assertIn("PITR kontrola selhala", wal_sh_txt)
        # Regrese n40 P2: pomalé psql (2 s) při 1s limitu musí selhat s wait_deadline_exceeded (nikdy RC=0!)
        with tempfile.TemporaryDirectory() as ttmp:
            troot = Path(ttmp)
            (troot / "restore.log").write_text("mock pg log\n", encoding="utf-8")
            fake_psql = troot / "psql"
            fake_psql.write_text("#!/bin/bash\nsleep 2\necho 't|paused'\n", encoding="utf-8")
            os.chmod(fake_psql, 0o755)
            wait_block = wal_sh_txt[wal_sh_txt.index("pitr_diag_fail()"):wal_sh_txt.index('[[ $("${sql[@]}" -d keycloak')]
            harness = (
                "set -euo pipefail\n"
                f"work={troot}\n"
                "before='A/6BBAF60'\n"
                "after='A/6BBE110'\n"
                f"sql=({fake_psql})\n"
                "POLARITA_PITR_WAIT_SECONDS=1\n"
                + wait_block
            )
            slow_res = subprocess.run(["bash", "-c", harness], capture_output=True, text=True, check=False, timeout=15)
            self.assertNotEqual(slow_res.returncode, 0)
            self.assertIn("wait_deadline_exceeded", slow_res.stderr)

        # 5. Funkční ověření over_zulip.verify(): odliší chybějícího lidského správce (role=100), chybějící odběr a zákaz bot-vlastníka
        oz_mod = _load_module("polarita_over_zulip_54", ZALOHY_DIR / "over_zulip.py")
        channels = {
            "11": "11-vedeni", "12": "12-marketing", "13": "13-eshop-a-nakup", "14": "14-elektro-a-zakazky",
            "15": "15-pravo-a-normy", "16": "16-finance-a-kancelar", "17": "17-it-secops", "18": "18-hr-a-teren",
        }
        pozice = {
            "11001": "Marek Kovář (ai 11001)", "12001": "Tomáš Dvořák (ai 12001)", "12002": "Klára Novotná (ai 12002)",
            "13001": "Jakub Černý (ai 13001)", "13002": "Petra Veselá (ai 13002)", "14001": "Pavel Horák (ai 14001)",
            "14002": "Radek Beneš (ai 14002)", "14003": "Lukáš Král (ai 14003)", "14004": "Martin Pokorný (ai 14004)",
            "14005": "Lucie Krejčová (ai 14005)", "15001": "Tereza Jelínková (ai 15001)", "15002": "Zdeněk Fiala (ai 15002)",
            "16001": "Eva Kučerová (ai 16001)", "16002": "Anna Sedláčková (ai 16002)", "17001": "Ondřej Němec (ai 17001)",
            "17002": "Filip Urban (ai 17002)", "17003": "Michal Vlček (ai 17003)", "17004": "Roman Hájek (ai 17004)",
            "17005": "Viktor Šimek (ai 17005)", "18001": "Šárka Benešová (ai 18001)",
        }
        with tempfile.TemporaryDirectory() as ztmp:
            zroot = Path(ztmp)
            zdir = zroot / "zulip"
            (zdir / "uploads" / "files" / "2" / "f7").mkdir(parents=True)
            (zdir / "zulip-secrets.conf").write_text("[secrets]\nsecret_key = k\navatar_salt = s\n", encoding="utf-8")
            (zdir / "pozice.json").write_text(json.dumps(pozice, ensure_ascii=False), encoding="utf-8")
            (zdir / "verze-obnovy").write_text("2\n", encoding="utf-8")
            sample_rel = "2/f7/sample.txt"
            sample_bytes = b"Polarita TEST Zulip 1\n"
            (zdir / "uploads" / "files" / sample_rel).write_bytes(sample_bytes)

            all_subs = [
                json.dumps([f"ai-{c}-bot@polarita.test", d, channels[c[:2]], 1], ensure_ascii=False)
                for c, d in pozice.items()
            ] + [json.dumps(["checkmk-bot@polarita.test", "Checkmk TEST", "17-it-secops", 2], ensure_ascii=False)]

            seen_sqls: list[str] = []

            def _make_query(owner_count: int, subs: list[str], checkmk_streams: list[str] | None = None):
                cmk_streams = ["17-it-secops"] if checkmk_streams is None else list(checkmk_streams)
                def _q(sql: str) -> list[str]:
                    seen_sqls.append(sql)
                    if "SELECT count(*)" in sql:
                        return [str(owner_count)]
                    if "SELECT s.name" in sql and "checkmk-bot@polarita.test" in sql:
                        return list(cmk_streams)
                    if "FROM zerver_userprofile u" in sql:
                        return list(subs)
                    if "FROM zerver_message broken" in sql:
                        return ["POL-2026-00000"]
                    if "FROM zerver_attachment" in sql and "zerver_attachment_messages" not in sql:
                        return [json.dumps([sample_rel, len(sample_bytes)])]
                    if "zerver_attachment_messages" in sql:
                        return [sample_rel]
                    raise AssertionError(f"Nečekaný SQL dotaz: {sql}")
                return _q

            orig_query = oz_mod.query
            try:
                # (a) Chybí aktivní lidský správce role=100 -> specifická hláška (ne chybějící odběr 11001)
                oz_mod.query = _make_query(0, all_subs)
                with self.assertRaises(RuntimeError) as ctx_no_adm:
                    oz_mod.verify(zroot)
                self.assertIn("aktivního lidského správce", str(ctx_no_adm.exception))

                # (b) Aktivní lidský správce existuje, ale chybí odběr 11001 -> hláška chybějící odběr 11001
                oz_mod.query = _make_query(1, [s for s in all_subs if "11001" not in s])
                with self.assertRaises(RuntimeError) as ctx_no_sub:
                    oz_mod.verify(zroot)
                self.assertIn("postrádá odběr účtu 11001", str(ctx_no_sub.exception))

                # (c) Pracovní bot s chybným bot_type=2 (webhook) nesmí projít obnovou
                bad_type_subs = [
                    json.dumps(["ai-11001-bot@polarita.test", pozice["11001"], "11-vedeni", 2], ensure_ascii=False)
                    if "11001" in s else s
                    for s in all_subs
                ]
                oz_mod.query = _make_query(1, bad_type_subs)
                with self.assertRaises(RuntimeError) as ctx_bad_type:
                    oz_mod.verify(zroot)
                self.assertIn("postrádá odběr účtu 11001", str(ctx_bad_type.exception))

                # (d) Checkmk bot s dalším odběrem mimo 17-it-secops (např. veřejný stream) nesmí projít
                oz_mod.query = _make_query(1, all_subs, checkmk_streams=["17-it-secops", "public-general"])
                with self.assertRaises(RuntimeError) as ctx_cmk_extra:
                    oz_mod.verify(zroot)
                self.assertIn("výlučný soukromý odběr monitoringu Checkmk", str(ctx_cmk_extra.exception))

                # (e) Regrese n37: 20 platně formátovaných ID, ale jen 7 oddělení (chybí 18) -> FAIL ještě před DB dotazy!
                pozice_7dept = {k: v for k, v in pozice.items() if k != "18001"}
                pozice_7dept["11008"] = "Náhradník (ai 11008)"
                (zdir / "pozice.json").write_text(json.dumps(pozice_7dept, ensure_ascii=False), encoding="utf-8")
                with self.assertRaises(RuntimeError) as ctx_7d:
                    oz_mod.verify(zroot)
                self.assertIn("Neplatné karty pozic", str(ctx_7d.exception))
                (zdir / "pozice.json").write_text(json.dumps(pozice, ensure_ascii=False), encoding="utf-8")

                # (f) Kompletní obnova projde a SQL zakazuje bota jako vlastníka (NOT owner.is_bot i NOT adm.is_bot)
                seen_sqls.clear()
                oz_mod.query = _make_query(1, all_subs)
                oz_mod.verify(zroot)
                owner_sql = next(s for s in seen_sqls if "SELECT count(*)" in s)
                subs_sql = next(s for s in seen_sqls if "json_build_array" in s and "FROM zerver_userprofile u" in s)
                self.assertIn("NOT adm.is_bot AND adm.is_active AND adm.role=100", owner_sql)
                self.assertIn("NOT owner.is_bot AND owner.role=100", subs_sql)
                self.assertIn("u.bot_type", subs_sql)
            finally:
                oz_mod.query = orig_query

        # 5b. Regrese n37 v provozním zkouska_botu.py: kontroluje přesnou množinu 8 oddělení (11–18), formát kódů
        #     a přesné názvy kanálů (bez name__startswith) před první zprávou -> 0 odeslání při 7 odděleních i přejmenovaném 18-jiny.
        zb_src = (ZULIP_DIR / "zkouska_botu.py").read_text(encoding="utf-8")
        self.assertNotIn("name__startswith", zb_src)
        self.assertIn("name=channel_name", zb_src)
        self.assertIn("{code[:2] for code in names} != set(canonical_channels)", zb_src)
        import types
        for zcase, zpozice, renamed_18 in (
            ("7_depts", {**{k: v for k, v in pozice.items() if k != "18001"}, "11008": "Náhradník"}, False),
            ("renamed_18_jiny", dict(pozice), True),
        ):
            with tempfile.TemporaryDirectory() as zbtmp:
                pjson = Path(zbtmp) / "pozice.json"
                pjson.write_text(json.dumps(zpozice, ensure_ascii=False), encoding="utf-8")
                sent_msgs: list[tuple] = []

                class _FakeQS(list):
                    def filter(self, **kw):
                        out = [x for x in self if all(getattr(x, k, None) == v for k, v in kw.items())]
                        return _FakeQS(out)

                    def order_by(self, *_a):
                        return self

                fake_owner = types.SimpleNamespace(id=31, delivery_email="jednatel@polarita.cz", role=100, is_active=True, is_bot=False)
                stream_names = list(channels.values())
                if renamed_18:
                    stream_names = ["18-jiny" if s == "18-hr-a-teren" else s for s in stream_names]
                fake_streams = [
                    types.SimpleNamespace(id=i + 1, name=sn, recipient_id=100 + i, invite_only=True, is_web_public=False, deactivated=False)
                    for i, sn in enumerate(stream_names)
                ]

                class _Realm:
                    SUBDOMAIN_FOR_ROOT_DOMAIN = ""
                    objects = types.SimpleNamespace(get=lambda **kw: types.SimpleNamespace(id=1))

                class _UserProfile:
                    DEFAULT_BOT = 1
                    objects = types.SimpleNamespace(
                        filter=lambda **kw: _FakeQS([fake_owner]),
                        get=lambda **kw: (_ for _ in ()).throw(RuntimeError("unexpected bot lookup")),
                    )

                class _Stream:
                    @staticmethod
                    def _get(**kw):
                        for s in fake_streams:
                            if s.name == kw.get("name"):
                                return s
                        raise LookupError(f"Stream nenalezen: {kw.get('name')}")
                    objects = types.SimpleNamespace(get=_get)

                class _Subscription:
                    objects = types.SimpleNamespace(filter=lambda **kw: types.SimpleNamespace(exists=lambda: True))

                class _Message:
                    objects = types.SimpleNamespace(filter=lambda **kw: types.SimpleNamespace(exists=lambda: False))

                fake_mods = {
                    "django": types.ModuleType("django"),
                    "django.conf": types.SimpleNamespace(settings=types.SimpleNamespace(EXTERNAL_HOST="zulip.test")),
                    "zerver": types.ModuleType("zerver"),
                    "zerver.actions": types.ModuleType("zerver.actions"),
                    "zerver.actions.message_send": types.SimpleNamespace(
                        internal_send_stream_message=lambda *a, **k: sent_msgs.append((a, k))
                    ),
                    "zerver.models": types.SimpleNamespace(
                        Message=_Message, Realm=_Realm, Stream=_Stream, Subscription=_Subscription, UserProfile=_UserProfile
                    ),
                }
                saved_mods = {k: sys.modules.get(k) for k in fake_mods}
                sys.modules.update(fake_mods)
                try:
                    patched_path = Path(zbtmp) / f"run_zkouska_{zcase}.py"
                    patched_path.write_text(
                        zb_src.replace("/etc/polarita-zulip/pozice.json", str(pjson)),
                        encoding="utf-8",
                    )
                    with self.assertRaises((RuntimeError, LookupError), msg=zcase):
                        _load_module(f"polarita_zkouska_botu_54_{zcase}", patched_path)
                    self.assertEqual(sent_msgs, [], msg=f"{zcase} nesmí odeslat žádnou zprávu")
                finally:
                    for k, prev in saved_mods.items():
                        if prev is None:
                            sys.modules.pop(k, None)
                        else:
                            sys.modules[k] = prev

        # 6. Ověření vstupního skriptu boti.sh: neznámý parametr odmítnut před vedlejšími efekty (RC=2),
        #    --read-only / --pouze-cteni nezapisují na hosta a předají režim až za manage.py shell -c.
        boti_path = ZULIP_DIR / "boti.sh"
        self.assertEqual(subprocess.run(["bash", "-n", str(boti_path)], check=False).returncode, 0)
        for bad_args in (["--neznamy"], ["--read-only", "--extra"]):
            bad_res = subprocess.run(["bash", str(boti_path), *bad_args], capture_output=True, text=True, check=False)
            self.assertEqual(bad_res.returncode, 2, msg=f"{bad_args}: {bad_res.stderr}")

        with tempfile.TemporaryDirectory() as btmp:
            broot = Path(btmp)
            sdir = broot / "src"
            sdir.mkdir()
            work_ro = broot / "work_ro"
            (work_ro / "conf").mkdir(parents=True)
            work_rw = broot / "work_rw"
            (work_rw / "conf").mkdir(parents=True)
            fbin = broot / "bin"
            fbin.mkdir()
            capture_argv = broot / "capture.argv"
            capture_stdin = broot / "capture.stdin"
            (fbin / "incus").write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                f"printf '%s\\0' \"$@\" > {str(capture_argv)!r}\n"
                f"cat > {str(capture_stdin)!r}\n",
                encoding="utf-8",
            )
            os.chmod(fbin / "incus", 0o755)
            shutil.copy2(ZULIP_DIR / "zkouska_botu.py", sdir / "zkouska_botu.py")
            raw_boti = boti_path.read_text(encoding="utf-8")
            self.assertIn("[[ $(hostname -s) == polarita-hq && $EUID == 0 ]]", raw_boti)
            test_boti_ro = sdir / "boti_ro.sh"
            test_boti_ro.write_text(
                raw_boti.replace("[[ $(hostname -s) == polarita-hq && $EUID == 0 ]]", ":").replace(
                    "work=/srv/polarita/infra/zulip-test", f"work={work_ro}"
                ),
                encoding="utf-8",
            )
            os.chmod(work_ro, 0o500)
            os.chmod(work_ro / "conf", 0o500)
            env_fake = {"PATH": f"{fbin}:/usr/bin:/bin", "HOME": str(broot), "LANG": "C.UTF-8"}
            try:
                for ro_flag in ("--read-only", "--pouze-cteni"):
                    capture_argv.unlink(missing_ok=True)
                    capture_stdin.unlink(missing_ok=True)
                    r = subprocess.run(["bash", str(test_boti_ro), ro_flag], env=env_fake, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False)
                    self.assertEqual(r.returncode, 0, msg=f"{ro_flag}: {r.stderr}")
                    argv = [x for x in capture_argv.read_bytes().decode("utf-8").split("\x00")[:-1]]
                    captured_stdin = capture_stdin.read_text(encoding="utf-8")
                    self.assertNotIn(ro_flag, argv[: argv.index("-c")])
                    self.assertIn("POLARITA_ZULIP_READ_ONLY=1", argv)
                    self.assertIn('--read-only', argv[argv.index("-c") + 1])
                    self.assertIn("POLARITA_ZULIP_READ_ONLY", captured_stdin)
                    self.assertFalse((work_ro / ".organizace").exists())
                    self.assertFalse((work_ro / "conf" / "zkouska_botu.py").exists())
            finally:
                os.chmod(work_ro / "conf", 0o700)
                os.chmod(work_ro, 0o700)

            test_boti_live = sdir / "boti_live.sh"
            test_boti_live.write_text(
                raw_boti.replace("[[ $(hostname -s) == polarita-hq && $EUID == 0 ]]", ":").replace(
                    "work=/srv/polarita/infra/zulip-test", f"work={work_rw}"
                ),
                encoding="utf-8",
            )
            capture_argv.unlink(missing_ok=True)
            capture_stdin.unlink(missing_ok=True)
            rlive = subprocess.run(["bash", str(test_boti_live)], env=env_fake, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False)
            self.assertEqual(rlive.returncode, 0, msg=rlive.stderr)
            argv_live = [x for x in capture_argv.read_bytes().decode("utf-8").split("\x00")[:-1]]
            self.assertNotIn("POLARITA_ZULIP_READ_ONLY=1", argv_live)
            self.assertTrue((work_rw / ".organizace").is_file())
            self.assertTrue((work_rw / "conf" / "zkouska_botu.py").is_file())


class TestRealRemoteVoiceRetentionAndLegalHold(unittest.TestCase):
    def test_legal_hold_registry_and_snapshot_tags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg_path = Path(tmp) / "hovory-legal-hold.json"
            self.assertFalse(hovory_mod.is_call_under_legal_hold("call-42", path=reg_path))
            hovory_mod.set_call_legal_hold(
                "call-42",
                active=True,
                reason="Soudní spor",
                updated_by="3501",
                now=datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc),
                path=reg_path,
            )
            self.assertTrue(hovory_mod.is_call_under_legal_hold("call-42", path=reg_path))
            self.assertIn("call-42", retence_mod.load_legal_hold_ids(reg_path))

            tags_hold = hovory_mod.build_voice_snapshot_tags(
                "hovory-archiv",
                capture_date=datetime(2026, 8, 1, 12, 0, tzinfo=timezone.utc),
                legal_hold=True,
                call_ids=["call-42"],
            )
            self.assertIn("hovor-datum-2026-08-01", tags_hold)
            self.assertIn("legal-hold", tags_hold)
            self.assertIn("hovor-id-call-42", tags_hold)
            self.assertNotIn("retence-90d", tags_hold)

    def test_select_expired_voice_snapshots_protects_legal_hold_and_active(self) -> None:
        now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
        snaps = [
            {"id": "1" * 64, "time": "2026-08-01T10:00:00Z", "tags": ["hovory-archiv", "hovor-datum-2026-08-01", "retence-90d", "hovor-id-exp1"]},
            {"id": "2" * 64, "time": "2026-08-01T10:00:00Z", "tags": ["hovory-archiv", "hovor-datum-2026-08-01", "legal-hold", "hovor-id-hold1"]},
            {"id": "3" * 64, "time": "2026-08-01T10:00:00Z", "tags": ["hovory-archiv", "hovor-datum-2026-08-01", "retence-90d", "hovor-id-holdreg"]},
            {"id": "4" * 64, "time": "2026-12-01T10:00:00Z", "tags": ["hovory-archiv", "hovor-datum-2026-12-01", "retence-90d", "hovor-id-act1"]},
            {"id": "5" * 64, "time": "invalid-date", "tags": ["hovory-archiv"]},
        ]
        sel = retence_mod.select_expired_voice_snapshots(
            snaps,
            now_utc=now,
            retention_days=90,
            legal_hold_call_ids={"holdreg"},
        )
        self.assertEqual(sel["expired_unheld_ids"], ["1" * 64])
        self.assertEqual(sel["preserved_legal_hold_ids"], ["2" * 64, "3" * 64])
        self.assertEqual(sel["preserved_active_ids"], ["4" * 64, "5" * 64])

    def test_end_to_end_real_forget_prune_and_legal_hold_remote_drill(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local_store = root / "local-voice"
            remote_store = root / "remote-voice"
            local_store.mkdir()
            remote_store.mkdir()
            state: dict[str, dict[str, dict]] = {"local": {}, "remote": {}}
            counter = {"n": 0}
            prune_calls: list[tuple[str, list[str]]] = []

            def fake_runner(ca_file, env, args, cwd=None, check=True):
                is_remote = "remote-offsite" in env["RESTIC_REPOSITORY"]
                bucket = "remote" if is_remote else "local"
                store = remote_store if is_remote else local_store
                cmd = args[0]
                if cmd == "snapshots":
                    return subprocess.CompletedProcess(args, 0, json.dumps(list(state[bucket].values())), "")
                if cmd == "backup":
                    counter["n"] += 1
                    sid = f"{counter['n']:064x}"
                    tags = [args[i + 1] for i, val in enumerate(args) if val == "--tag"]
                    shutil.copytree(Path(cwd), store / sid)
                    state[bucket][sid] = {"id": sid, "time": "2026-12-11T12:00:00Z", "tags": tags}
                    summary = json.dumps({"message_type": "summary", "snapshot_id": sid}) + "\n"
                    return subprocess.CompletedProcess(args, 0, summary, "")
                if cmd == "copy":
                    for src_id in args[1:]:
                        counter["n"] += 1
                        rid = f"f{counter['n']:063x}"
                        shutil.copytree(local_store / src_id, remote_store / rid)
                        src_meta = state["local"][src_id]
                        state["remote"][rid] = {
                            "id": rid,
                            "original": src_id,
                            "time": src_meta["time"],
                            "tags": list(src_meta["tags"]),
                        }
                    return subprocess.CompletedProcess(args, 0, "copied", "")
                if cmd == "forget":
                    self.assertIn("--prune", args)
                    to_del = [a for a in args[1:] if not a.startswith("-")]
                    prune_calls.append((bucket, to_del))
                    for sid in to_del:
                        state[bucket].pop(sid, None)
                        shutil.rmtree(store / sid, ignore_errors=True)
                    return subprocess.CompletedProcess(args, 0, f"pruned {len(to_del)}", "")
                if cmd == "restore":
                    sid = args[2]
                    target_dir = Path(args[4])
                    if sid not in state[bucket] or not (store / sid).is_dir():
                        res = subprocess.CompletedProcess(args, 1, "", f"snapshot {sid} not found")
                        if check:
                            raise subprocess.CalledProcessError(1, args, res.stdout, res.stderr)
                        return res
                    shutil.copytree(store / sid, target_dir, dirs_exist_ok=True)
                    return subprocess.CompletedProcess(args, 0, "restored", "")
                raise AssertionError(f"Nečekaný příkaz: {args}")

            local_env = {"RESTIC_REPOSITORY": "rest:https://local-restic:8443/polarita-test/hovory-archiv/"}
            remote_env = {"RESTIC_REPOSITORY": "rest:https://remote-offsite:8443/polarita-hq/hovory-archiv/"}
            copy_env = {**remote_env, "RESTIC_FROM_REPOSITORY": local_env["RESTIC_REPOSITORY"]}

            def make_prune_fn(env):
                def _prune(**kwargs):
                    return retence_mod.prune_voice_restic_repo(
                        env=env,
                        now_utc=kwargs["now_utc"],
                        retention_days=kwargs["retention_days"],
                        legal_hold_call_ids=kwargs["legal_hold_call_ids"],
                        required_tag=kwargs["required_tag"],
                        restic_runner=lambda rargs, check=True: fake_runner(None, env, rargs, check=check),
                    )
                return _prune

            proof_path = root / "posledni-overena-obnova-hlasu.json"
            proof = hovory_mod.run_remote_voice_retention_and_hold_drill(
                local_env=local_env,
                remote_env=remote_env,
                copy_env=copy_env,
                combined_ca=root / "ca.crt",
                local_prune_fn=make_prune_fn(local_env),
                remote_prune_fn=make_prune_fn(remote_env),
                proof_path=proof_path,
                work_dir=root,
                now=datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc),
                restic_runner=fake_runner,
            )
            self.assertTrue(proof["ok"])
            self.assertTrue(proof["real_remote_forget_prune_overeno"])
            self.assertTrue(proof["expired_unheld_snapshot_gone_remote"])
            self.assertTrue(proof["expired_unheld_restore_failed_remote"])
            self.assertNotEqual(proof["expired_unheld_restore_rc"], 0)
            self.assertTrue(proof["legal_hold_preserved_remote"])
            self.assertTrue(proof["legal_hold_sha256_verified_remote"])
            self.assertTrue(proof["active_sha256_verified_remote"])
            self.assertEqual(len(prune_calls), 2)
            self.assertEqual(prune_calls[0][0], "local")
            self.assertEqual(prune_calls[1][0], "remote")
            self.assertEqual(len(prune_calls[1][1]), 1)
            self.assertTrue(proof_path.is_file())


class TestZulipAlertRetryAndFailFast(unittest.TestCase):
    def _with_fake_cred(self):
        tmp = tempfile.TemporaryDirectory()
        cred_dir = Path(tmp.name)
        (cred_dir / "zulip-webhook").write_text(json.dumps("TESTKEY1234567890123456789012345"), encoding="utf-8")
        return tmp, cred_dir

    def test_retries_transient_timeout_and_503_then_succeeds(self) -> None:
        tmp, cred_dir = self._with_fake_cred()
        self.addCleanup(tmp.cleanup)
        attempts = {"n": 0}
        sleeps: list[float] = []

        class FakeResp:
            def __init__(self, status: int, body: bytes):
                self.status = status
                self._body = body

            def read(self, _n: int = 4096) -> bytes:
                return self._body

        class FakeConn:
            def __init__(self, host, port, timeout=12):
                self.closed = False

            def request(self, method, path, body, headers):
                attempts["n"] += 1
                if attempts["n"] == 1:
                    raise TimeoutError("timed out")

            def getresponse(self):
                if attempts["n"] == 2:
                    return FakeResp(503, b'{"result":"error","msg":"temporarily busy"}')
                return FakeResp(200, b'{"result":"success","ok":true}')

            def close(self):
                self.closed = True

        old_cred = os.environ.get("CREDENTIALS_DIRECTORY")
        old_web = os.environ.get("POLARITA_WEB")
        os.environ["CREDENTIALS_DIRECTORY"] = str(cred_dir)
        os.environ["POLARITA_WEB"] = "portal.example.test"
        try:
            res = zulip_alert_mod.send(
                {"uzel": "polarita-hq", "sluzba": "Backup WAL", "stav": "OK", "druh": "RECOVERY"},
                max_attempts=3,
                retry_backoff_s=(0.1, 0.2),
                conn_factory=FakeConn,
                sleep_fn=sleeps.append,
            )
            self.assertEqual(res["result"], "success")
            self.assertEqual(attempts["n"], 3)
            self.assertEqual(sleeps, [0.1, 0.2])
        finally:
            if old_cred is None:
                os.environ.pop("CREDENTIALS_DIRECTORY", None)
            else:
                os.environ["CREDENTIALS_DIRECTORY"] = old_cred
            if old_web is None:
                os.environ.pop("POLARITA_WEB", None)
            else:
                os.environ["POLARITA_WEB"] = old_web

    def test_fails_fast_on_401_and_reports_safe_error_without_secret(self) -> None:
        tmp, cred_dir = self._with_fake_cred()
        self.addCleanup(tmp.cleanup)
        attempts = {"n": 0}

        class FakeResp:
            status = 401

            def read(self, _n: int = 4096) -> bytes:
                return b'{"result":"error","msg":"Account is deactivated","code":"USER_DEACTIVATED"}'

        class FakeConn:
            def __init__(self, host, port, timeout=12):
                pass

            def request(self, method, path, body, headers):
                attempts["n"] += 1

            def getresponse(self):
                return FakeResp()

            def close(self):
                pass

        old_cred = os.environ.get("CREDENTIALS_DIRECTORY")
        old_web = os.environ.get("POLARITA_WEB")
        os.environ["CREDENTIALS_DIRECTORY"] = str(cred_dir)
        os.environ["POLARITA_WEB"] = "portal.example.test"
        try:
            with self.assertRaises(RuntimeError) as ctx:
                zulip_alert_mod.send(
                    {"uzel": "polarita-hq", "sluzba": "Checkmk Ping", "stav": "CRITICAL", "druh": "PROBLEM"},
                    max_attempts=3,
                    conn_factory=FakeConn,
                    sleep_fn=lambda _: None,
                )
            self.assertEqual(attempts["n"], 1)
            self.assertIn("HTTP 401", str(ctx.exception))
            self.assertIn("USER_DEACTIVATED", str(ctx.exception))
            self.assertNotIn("TESTKEY", str(ctx.exception))
        finally:
            if old_cred is None:
                os.environ.pop("CREDENTIALS_DIRECTORY", None)
            else:
                os.environ["CREDENTIALS_DIRECTORY"] = old_cred
            if old_web is None:
                os.environ.pop("POLARITA_WEB", None)
            else:
                os.environ["POLARITA_WEB"] = old_web

    def test_zulip_unit_and_checkmk_client_timeouts_aligned(self) -> None:
        dohled_sh = (ZULIP_DIR / "dohled.sh").read_text(encoding="utf-8")
        notif_py = (DOHLED_DIR / "notifikace.py").read_text(encoding="utf-8")
        self.assertIn("RuntimeMaxSec=45", dohled_sh)
        self.assertIn("conn.settimeout(42)", notif_py)


class TestS6WorkflowAndPaperclipConfig(unittest.TestCase):
    def test_s6_workflow_default_e2e_url_passes_boundary_check(self) -> None:
        yml = WORKFLOW_S6.read_text(encoding="utf-8")
        self.assertIn("vars.POLARITA_E2E_BASE_URL || 'http://127.0.0.1:18180'", yml)
        findings = s6_mod.validate_e2e_boundaries(base_url="http://127.0.0.1:18180")
        self.assertEqual(findings, [])

    def test_paperclip_package_lock_matches_balicky_pin(self) -> None:
        pkg = json.loads((PAPERCLIP_DIR / "package.json").read_text(encoding="utf-8"))
        lock = json.loads((PAPERCLIP_DIR / "package-lock.json").read_text(encoding="utf-8"))
        balicky = (PAPERCLIP_DIR / "balicky.sh").read_text(encoding="utf-8")
        pinned_ver = pkg["dependencies"]["@paperclipai/server"]
        locked_pkg = lock["packages"]["node_modules/@paperclipai/server"]
        self.assertEqual(locked_pkg["version"], pinned_ver)
        self.assertIn(f'p["version"]!="{pinned_ver}"', balicky)
        self.assertIn(locked_pkg["integrity"], balicky)


if __name__ == "__main__":
    unittest.main()
