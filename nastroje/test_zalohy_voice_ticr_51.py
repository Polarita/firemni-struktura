#!/usr/bin/env python3
"""Jednotkové testy oprav vlny Polarita 5.1: DR RTO/RPO, vzdálená obnova hlasu a měsíční kontrola TIČR."""

from __future__ import annotations

from datetime import datetime, timezone
import importlib.util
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
PRODUKCE_DIR = ROOT / "nasazeni" / "produkce"
NASTROJE_DIR = ROOT / "nastroje"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul {name} z {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _ensure_optional_boto_stubs() -> None:
    """V čistém CI venv bez `boto3`/`botocore` doplní lehké stuby pro import `sber.py` -> `provoz.py`."""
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

sber_mod = _load_module("polarita_sber_51", ZALOHY_DIR / "sber.py")
obnov_mod = _load_module("polarita_obnov_51", ZALOHY_DIR / "obnov.py")
hovory_mod = _load_module("polarita_hovory_51", ZALOHY_DIR / "hovory_sber.py")
offsite_mod = _load_module("polarita_offsite_51", PRODUKCE_DIR / "offsite-restic-sync.py")
ticr_mod = _load_module("polarita_ticr_51", NASTROJE_DIR / "ticr_mesicni_kontrola.py")


class TestDrRtoRpoOptimization(unittest.TestCase):
    def test_select_pgbackrest_paths_keeps_only_active_chain_and_recent_wal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bdir = root / "backup" / "polarita"
            adir = root / "archive" / "polarita"
            for label in (
                "20261129-000332F",
                "20261129-000332F_20261130-000415D",
                "20261206-001137F",
                "20261206-001137F_20261211-000847D",
            ):
                (bdir / label).mkdir(parents=True, exist_ok=True)
                (bdir / label / "backup.manifest").write_text("ok", encoding="utf-8")
            (bdir / "latest").symlink_to("20261206-001137F_20261211-000847D")
            (bdir / "backup.info").write_text(
                "\n".join(
                    [
                        "[backup:current]",
                        '20261129-000332F={"backup-archive-start":"0000000100000001000000B4","backup-type":"full"}',
                        (
                            '20261206-001137F_20261211-000847D={'
                            '"backup-archive-start":"000000010000000600000065",'
                            '"backup-reference":["20261206-001137F"],"backup-type":"diff"}'
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            (bdir / "backup.info.copy").write_text("copy", encoding="utf-8")

            (adir / "18-1" / "0000000100000005").mkdir(parents=True, exist_ok=True)
            (adir / "18-1" / "0000000100000005" / "0000000100000005000000FF-old.zst").write_bytes(b"old")
            (adir / "18-1" / "0000000100000006").mkdir(parents=True, exist_ok=True)
            (adir / "18-1" / "0000000100000006" / "000000010000000600000064-prev.zst").write_bytes(b"prev")
            (adir / "18-1" / "0000000100000006" / "000000010000000600000065-start.zst").write_bytes(b"start")
            (adir / "18-1" / "0000000100000006" / "000000010000000600000066-after.zst").write_bytes(b"after")
            (adir / "archive.info").write_text("info", encoding="utf-8")

            selected = sber_mod.select_pgbackrest_paths(root)
            self.assertIn("backup/polarita/20261206-001137F", selected)
            self.assertIn("backup/polarita/20261206-001137F_20261211-000847D", selected)
            self.assertNotIn("backup/polarita/20261129-000332F", selected)
            self.assertNotIn("backup/polarita/20261129-000332F_20261130-000415D", selected)
            self.assertNotIn("archive/polarita/18-1/0000000100000005", selected)
            self.assertNotIn(
                "archive/polarita/18-1/0000000100000006/000000010000000600000064-prev.zst",
                selected,
            )
            self.assertIn(
                "archive/polarita/18-1/0000000100000006/000000010000000600000065-start.zst",
                selected,
            )
            self.assertIn(
                "archive/polarita/18-1/0000000100000006/000000010000000600000066-after.zst",
                selected,
            )

    def test_select_pgbackrest_paths_fallback_when_incomplete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(sber_mod.select_pgbackrest_paths(Path(tmp)), ["."])

    def test_evaluate_dr_slos_separates_rto_and_rpo(self) -> None:
        ok = obnov_mod.evaluate_dr_slos(1420, 85.5)
        self.assertTrue(ok["rto_ok"])
        self.assertTrue(ok["rpo_ok"])
        self.assertTrue(ok["rto_rpo_ok"])
        self.assertEqual(ok["rto_cil_s"], 3600)
        self.assertEqual(ok["rpo_cil_s"], 900)

        rto_fail = obnov_mod.evaluate_dr_slos(3866, 120.0)
        self.assertFalse(rto_fail["rto_ok"])
        self.assertTrue(rto_fail["rpo_ok"])
        self.assertFalse(rto_fail["rto_rpo_ok"])

        rpo_fail = obnov_mod.evaluate_dr_slos(1500, 1510.541)
        self.assertTrue(rpo_fail["rto_ok"])
        self.assertFalse(rpo_fail["rpo_ok"])
        self.assertFalse(rpo_fail["rto_rpo_ok"])

    def test_dr_scripts_order_and_scheduling_invariants(self) -> None:
        sber_src = (ZALOHY_DIR / "sber.py").read_text(encoding="utf-8")
        # Non-DB collection must run before PostgreSQL export & PITR restore point
        self.assertLess(sber_src.index("infrastruktura.collect"), sber_src.index("wal-sber.sh"))
        self.assertIn("select_pgbackrest_paths", sber_src)

        wal_sber_src = (ZALOHY_DIR / "wal-sber.sh").read_text(encoding="utf-8")
        self.assertIn("pg_current_xact_id()", wal_sber_src)

        obnov_src = (ZALOHY_DIR / "obnov.py").read_text(encoding="utf-8")
        self.assertIn("limits.memory=1536MiB", obnov_src)
        self.assertIn("evaluate_dr_slos", obnov_src)
        self.assertIn('"rto_ok"', obnov_src)
        self.assertIn('"rpo_ok"', obnov_src)

        naplanuj_src = (ZALOHY_DIR / "naplanuj.sh").read_text(encoding="utf-8")
        self.assertIn('nice_line="Nice=0"', naplanuj_src)
        self.assertIn('io_prio_line="IOSchedulingPriority=4"', naplanuj_src)


class TestRemoteVoiceRepositoryAndDrill(unittest.TestCase):
    def test_derive_voice_repo_urls(self) -> None:
        base = "rest:https://100.64.0.10:8443/polarita-hq/firma/"
        self.assertEqual(
            offsite_mod.derive_named_repo_url(base, "hovory-archiv"),
            "rest:https://100.64.0.10:8443/polarita-hq/hovory-archiv/",
        )
        self.assertEqual(
            hovory_mod.derive_remote_voice_repo(base),
            "rest:https://100.64.0.10:8443/polarita-hq/hovory-archiv/",
        )
        with self.assertRaises(ValueError):
            offsite_mod.derive_named_repo_url(base, "../bad")

    def test_voice_offsite_sync_initializes_copies_and_writes_receipt(self) -> None:
        calls: list[list[str]] = []
        now = datetime(2026, 12, 11, 7, 30, tzinfo=timezone.utc)
        local_snap = "a" * 64
        remote_snap = "b" * 64
        remote_inited = {"ready": False}

        def fake_runner(ca_file, env, args, check=True):
            calls.append(args)
            repo = env["RESTIC_REPOSITORY"]
            if args[:3] == ["snapshots", "--no-lock", "--json"]:
                if "100.64.0.10" in repo and not remote_inited["ready"]:
                    return subprocess.CompletedProcess(args, 10, "", "not initialized")
                if "100.64.0.10" in repo:
                    payload = [{"id": remote_snap, "original": local_snap, "time": "2026-12-11T07:20:00Z"}]
                else:
                    payload = [{"id": local_snap, "time": "2026-12-11T07:20:00Z"}]
                return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")
            if args[0] == "init":
                remote_inited["ready"] = True
                return subprocess.CompletedProcess(args, 0, "created", "")
            if args == ["copy"]:
                return subprocess.CompletedProcess(args, 0, "copied", "")
            if args[:3] == ["ls", "--no-lock", "--json"]:
                line = json.dumps({"struct_type": "node", "type": "file", "path": "/voice-archive-manifest.json", "size": 512})
                return subprocess.CompletedProcess(args, 0, line + "\n", "")
            raise AssertionError(f"Nečekané volání restic: {args}")

        with tempfile.TemporaryDirectory() as tmp:
            receipt_file = Path(tmp) / "posledni-offsite-hovory.json"
            rc, receipt = offsite_mod.run_voice_offsite_sync(
                combined_ca="/tmp/ca.crt",
                remote_env={"RESTIC_REPOSITORY": "rest:https://100.64.0.10:8443/polarita-hq/firma/"},
                local_env={"RESTIC_REPOSITORY": "rest:https://10.239.33.15:8443/polarita-test/firma/"},
                copy_env={
                    "RESTIC_REPOSITORY": "rest:https://100.64.0.10:8443/polarita-hq/firma/",
                    "RESTIC_FROM_REPOSITORY": "rest:https://u:p@10.239.33.15:8443/polarita-test/firma/",
                },
                cert_sha="f" * 64,
                receipt_file=receipt_file,
                now_utc=now,
                restic_runner=fake_runner,
            )
            self.assertEqual(rc, 0)
            self.assertTrue(receipt["ok"])
            self.assertEqual(receipt["repo_name"], "hovory-archiv")
            self.assertTrue(receipt["vzdaleny_repozitar"].endswith("/hovory-archiv/"))
            self.assertTrue(receipt_file.is_file())
            self.assertIn(["init", "--repository-version", "2", "--copy-chunker-params"], calls)

    def test_synthetic_remote_voice_drill_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            local_store = tmp_path / "local-store"
            remote_store = tmp_path / "remote-store"
            local_store.mkdir()
            remote_store.mkdir()
            state: dict[str, dict[str, dict]] = {"local": {}, "remote": {}}
            counter = {"n": 0}

            def fake_runner(ca_file, env, args, cwd=None, check=True):
                is_remote = "remote-host" in env["RESTIC_REPOSITORY"]
                bucket = "remote" if is_remote else "local"
                store = remote_store if is_remote else local_store
                cmd = args[0]
                if cmd == "snapshots":
                    rows = list(state[bucket].values())
                    return subprocess.CompletedProcess(args, 0, json.dumps(rows), "")
                if cmd == "backup":
                    counter["n"] += 1
                    snap_id = f"{counter['n']:064x}"
                    shutil.copytree(Path(cwd), store / snap_id)
                    state[bucket][snap_id] = {"id": snap_id, "time": "2026-12-11T07:00:00Z"}
                    summary = json.dumps({"message_type": "summary", "snapshot_id": snap_id}) + "\n"
                    return subprocess.CompletedProcess(args, 0, summary, "")
                if cmd == "copy":
                    for src_id in args[1:]:
                        counter["n"] += 1
                        rem_id = f"f{counter['n']:063x}"
                        shutil.copytree(local_store / src_id, remote_store / rem_id)
                        state["remote"][rem_id] = {
                            "id": rem_id,
                            "original": src_id,
                            "time": "2026-12-11T07:05:00Z",
                        }
                    return subprocess.CompletedProcess(args, 0, "copied", "")
                if cmd == "restore":
                    snap_id = args[2]
                    target_dir = Path(args[4])
                    shutil.copytree(remote_store / snap_id, target_dir, dirs_exist_ok=True)
                    return subprocess.CompletedProcess(args, 0, "restored", "")
                raise AssertionError(f"Nečekaný příkaz: {args}")

            proof_path = tmp_path / "posledni-overena-obnova-hlasu.json"
            proof = hovory_mod.run_synthetic_remote_voice_drill(
                local_env={"RESTIC_REPOSITORY": "rest:https://local-host:8443/polarita-test/hovory-archiv/"},
                remote_env={"RESTIC_REPOSITORY": "rest:https://remote-host:8443/polarita-hq/hovory-archiv/"},
                copy_env={"RESTIC_REPOSITORY": "rest:https://remote-host:8443/polarita-hq/hovory-archiv/"},
                combined_ca=tmp_path / "ca.crt",
                proof_path=proof_path,
                work_dir=tmp_path,
                now=datetime(2026, 12, 11, 7, 0, tzinfo=timezone.utc),
                restic_runner=fake_runner,
            )
            self.assertTrue(proof["ok"])
            self.assertEqual(proof["zdroj_obnovy"], "remote-offsite-restic")
            self.assertEqual(proof["audio_count"], 1)
            self.assertEqual(proof["transcript_count"], 2)
            self.assertTrue(proof["retence_overeno"])
            self.assertEqual(proof["retence_aktivni_akce"], "keep_active")
            self.assertEqual(proof["retence_po_lhute_akce"], "delete_expired")
            self.assertTrue(proof["vymaz_syntetickych_dat_overen"])
            self.assertEqual(proof["zbyvajici_synteticke_soubory"], 0)
            self.assertTrue(proof_path.is_file())


class TestMonthlyTicrAutomation(unittest.TestCase):
    SAMPLE_HTML_V1 = """
    <html><head><title>EZ testové otázky / TIČR</title></head><body>
    <p><a href="/soubor/ez-testove-otazky-2025-zip/">Testy pro písemnou část zkoušky</a> - platné do 31.12.2026</p>
    <p><a href="/soubor/ez-testove-otazky-od-2027-01-01-zip/">Testy pro písemnou část zkoušky</a> - platné od 1.1.2027</p>
    </body></html>
    """
    SAMPLE_HTML_V2 = SAMPLE_HTML_V1.replace(
        "</body>",
        '<p><a href="/soubor/ez-testove-otazky-od-2027-06-01-zip/">Aktualizace sad 2027</a></p></body>',
    )

    def test_monthly_ticr_lifecycle_baseline_unchanged_changed_and_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)

            rec1 = ticr_mod.run_monthly_ticr_check(
                state_dir=state_dir,
                now_utc=datetime(2026, 12, 11, 6, 30, tzinfo=timezone.utc),
                fetcher=lambda _u: {"ok": True, "http_status": 200, "html": self.SAMPLE_HTML_V1, "error": ""},
            )
            self.assertTrue(rec1["ok"])
            self.assertEqual(rec1["stav_zmeny"], "initial_baseline")
            self.assertEqual(rec1["pocet_sad"], 2)
            self.assertEqual(rec1["vlastnik"]["id"], "3404")
            self.assertEqual(
                rec1["dotcene_kurzy"],
                ["AKAD-POUCENA", "AKAD-E2A", "AKAD-VEDOUCI", "AKAD-TRENAZER-RT"],
            )
            self.assertTrue((state_dir / "2026-12-11-ticr-kontrola.json").is_file())
            self.assertTrue((state_dir / "2026-12-11-ticr-kontrola.md").is_file())

            rec2 = ticr_mod.run_monthly_ticr_check(
                state_dir=state_dir,
                now_utc=datetime(2027, 1, 1, 6, 30, tzinfo=timezone.utc),
                fetcher=lambda _u: {"ok": True, "http_status": 200, "html": self.SAMPLE_HTML_V1, "error": ""},
            )
            self.assertEqual(rec2["stav_zmeny"], "unchanged")
            self.assertFalse(rec2["zmena_detekovana"])

            rec3 = ticr_mod.run_monthly_ticr_check(
                state_dir=state_dir,
                now_utc=datetime(2027, 2, 1, 6, 30, tzinfo=timezone.utc),
                fetcher=lambda _u: {"ok": True, "http_status": 200, "html": self.SAMPLE_HTML_V2, "error": ""},
            )
            self.assertEqual(rec3["stav_zmeny"], "changed")
            self.assertTrue(rec3["zmena_detekovana"])
            self.assertEqual(rec3["pocet_sad"], 3)
            self.assertEqual(rec3["schvaleni_garant"]["stav"], "vyzaduje_schvaleni_zmeny")

            rec4 = ticr_mod.run_monthly_ticr_check(
                state_dir=state_dir,
                now_utc=datetime(2027, 3, 1, 6, 30, tzinfo=timezone.utc),
                fetcher=lambda _u: {"ok": False, "http_status": 503, "html": "", "error": "HTTP 503"},
            )
            self.assertFalse(rec4["ok"])
            self.assertEqual(rec4["stav_zmeny"], "fetch_error")

    def test_systemd_units_present_and_monthly_schedule_valid(self) -> None:
        timer_txt = (PRODUKCE_DIR / "polarita-ticr-mesicni-kontrola.timer").read_text(encoding="utf-8")
        service_txt = (PRODUKCE_DIR / "polarita-ticr-mesicni-kontrola.service").read_text(encoding="utf-8")
        self.assertIn("OnCalendar=*-*-01 07:30:00", timer_txt)
        self.assertIn("Persistent=true", timer_txt)
        self.assertIn("ticr_mesicni_kontrola.py", service_txt)


if __name__ == "__main__":
    unittest.main()
