#!/usr/bin/env python3
"""Ověřovací testy auditních oprav DR off-site WAL/RPO, vzdálené retence hlasu (forget --prune + legal hold),
Zulip alertů s retry/backoff, S6 Gitea konfigurace a Paperclip balíčku."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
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
    if importlib.util.find_spec("boto3") is None and "boto3" not in sys.modules:
        sys.modules["boto3"] = types.ModuleType("boto3")
    if importlib.util.find_spec("botocore") is None and "botocore" not in sys.modules:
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
        self.assertIn("OnUnitActiveSec=10min", timer_txt)
        self.assertIn("Persistent=true", timer_txt)
        self.assertIn("wal_offsite_sync.py", service_txt)
        self.assertIn("polarita-wal-offsite.timer", naplanuj_txt)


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
