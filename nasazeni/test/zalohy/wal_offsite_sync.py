#!/usr/bin/env python3
"""Průběžná 10minutová off-site replikace PostgreSQL WAL + pgBackRest řetězce (RPO <= 15 min).

Ukládá šifrované přírůstkové WAL snímky do odděleného Restic repozitáře `wal-archiv`
(místně i na vzdáleném append-only cíli), ověřuje přítomnost čerstvého WAL segmentu
přímo na vzdáleném úložišti a zapisuje stavový doklad `posledni-offsite-wal.json`.
"""
from __future__ import annotations

from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import urllib.parse

from sber import CA, REPO, TEST, WORK, pg, rest_env, select_pgbackrest_paths

WAL_ARCHIVE_REPO_NAME = "wal-archiv"
WAL_OFFSITE_RECEIPT_PATH = WORK / "posledni-offsite-wal.json"
WAL_OFFSITE_LOCK_PATH = WORK / ".wal-offsite-sync.lock"
WAL_RESTIC_CACHE_DIR = Path("/var/cache/polarita-wal-offsite")
OFFSITE_CONFIG_PATH = Path("/etc/polarita/restic-offsite/config.json")
RPO_TARGET_SECONDS = 900
DEFAULT_INTERVAL_SECONDS = 600

_WAL_FLUSH_RE = re.compile(
    r"^(polarita_[0-9a-f]{32})\s+([0-9A-F]+/[0-9A-F]+)\s+([0-9A-F]+/[0-9A-F]+)\s+"
    r"([0-9A-F]{24})\s+(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)(?:\s+([0-9a-f]{64}))?$"
)


def parse_utc_timestamp(raw_ts):
    """Naparsuje RFC3339 časovou značku (včetně Z a nanosekund) na UTC datetime."""
    if isinstance(raw_ts, datetime):
        return raw_ts.replace(tzinfo=timezone.utc) if raw_ts.tzinfo is None else raw_ts.astimezone(timezone.utc)
    if not isinstance(raw_ts, str):
        return None
    text = raw_ts.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def derive_wal_repo_url(base_repo_url, repo_name=WAL_ARCHIVE_REPO_NAME):
    """Odvodí URL WAL Restic repozitáře z URL hlavního repozitáře /firma/."""
    clean = str(repo_name or "").strip().strip("/")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,62}", clean):
        raise ValueError(f"Neplatný název WAL repozitáře: {repo_name!r}")
    base = str(base_repo_url or "").strip()
    if "/firma/" in base:
        return base.replace("/firma/", f"/{clean}/", 1)
    if base.endswith("/firma"):
        return base[: -len("/firma")] + f"/{clean}/"
    return base.rstrip("/") + f"/{clean}/"


def parse_wal_flush_line(line):
    """Naparsuje výstupní řádek skriptu wal-offsite-sber.sh."""
    cleaned = str(line or "").strip()
    match = _WAL_FLUSH_RE.fullmatch(cleaned)
    if not match:
        raise RuntimeError(f"Neplatný výstup sběru WAL segmentu: {cleaned!r}")
    target, before_lsn, after_lsn, wal_segment, flush_utc, wal_sha = match.groups()
    flush_dt = parse_utc_timestamp(flush_utc)
    if flush_dt is None:
        raise RuntimeError(f"Neplatná časová značka WAL sběru: {flush_utc!r}")
    return {
        "pitr_target": target,
        "pitr_before_lsn": before_lsn,
        "pitr_after_lsn": after_lsn,
        "wal_segment": wal_segment,
        "flush_utc": flush_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "wal_segment_sha256": wal_sha or "",
    }


def _decrypt_offsite_cred(name, path):
    return subprocess.check_output(
        ["systemd-creds", "decrypt", f"--name={name}", str(path), "-"],
        text=True,
    ).strip()


def _default_restic_runner(ca_file, env, args, cwd=None, check=True):
    cache_flags = ["--no-cache"]
    try:
        WAL_RESTIC_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        os.chmod(WAL_RESTIC_CACHE_DIR, 0o700)
        cache_flags = ["--cache-dir", str(WAL_RESTIC_CACHE_DIR)]
    except OSError:
        pass
    cmd = ["restic", "--cacert", str(ca_file), *cache_flags, "-o", "rest.connections=2", *args]
    return subprocess.run(cmd, env=env, cwd=cwd, text=True, capture_output=True, check=check)


def _extract_remote_ls_files(raw_stdout):
    files = []
    for line in (raw_stdout or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict) or obj.get("struct_type") != "node":
            continue
        if obj.get("type") != "file":
            continue
        size = obj.get("size")
        if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
            continue
        path_val = str(obj.get("path") or "").strip()
        if path_val:
            files.append({"path": path_val, "size": size})
    return files


def _ensure_restic_repo(runner, combined_ca, env, *, init_env=None, copy_chunker=False):
    probe = runner(combined_ca, env, ["snapshots", "--no-lock", "--json"], check=False)
    if probe.returncode == 10:
        init_args = ["init", "--repository-version", "2"]
        if copy_chunker:
            init_args.append("--copy-chunker-params")
        res = runner(combined_ca, init_env or env, init_args, check=False)
        if res.returncode != 0:
            raise RuntimeError(f"Inicializace WAL repozitáře selhala ({res.returncode}): {res.stderr.strip()}")
    elif probe.returncode != 0:
        raise RuntimeError(f"Kontrola WAL repozitáře selhala ({probe.returncode}): {probe.stderr.strip()}")


def _sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def run_wal_offsite_sync(
    *,
    local_env,
    remote_env,
    copy_env,
    combined_ca,
    wal_flush_info,
    pgbackrest_root,
    rel_paths=None,
    receipt_path=WAL_OFFSITE_RECEIPT_PATH,
    repo_name=WAL_ARCHIVE_REPO_NAME,
    meta_dir=None,
    rpo_target_s=RPO_TARGET_SECONDS,
    interval_s=DEFAULT_INTERVAL_SECONDS,
    now_fn=None,
    restic_runner=None,
):
    """Zazálohuje aktivní řetězec pgBackRest + čerstvý WAL lokálně, replikuje off-site a ověří vzdálený snímek."""
    runner = restic_runner or _default_restic_runner
    clock = now_fn or (lambda: datetime.now(timezone.utc))

    flush_dt = parse_utc_timestamp(wal_flush_info["flush_utc"])
    if flush_dt is None:
        raise RuntimeError("Chybí platný UTC čas WAL flush pro výpočet off-site RPO")

    _ensure_restic_repo(runner, combined_ca, local_env)
    _ensure_restic_repo(runner, combined_ca, remote_env, init_env=copy_env, copy_chunker=True)

    backrest_dir = Path(pgbackrest_root)
    selected = list(rel_paths) if rel_paths is not None else select_pgbackrest_paths(backrest_dir)
    if not selected:
        selected = ["."]

    with TemporaryDirectory(prefix="polarita-wal-meta-", dir=meta_dir) as meta_tmp:
        meta_root = Path(meta_tmp)
        pitr_line = (
            f"{wal_flush_info['pitr_target']} "
            f"{wal_flush_info['pitr_before_lsn']} "
            f"{wal_flush_info['pitr_after_lsn']}"
        )
        pitr_file = meta_root / "pitr-cil.txt"
        meta_file = meta_root / "wal-sync-meta.json"
        pitr_file.write_text(pitr_line + "\n", encoding="utf-8")
        meta_payload = {
            "schema": "polarita.offsite-wal-meta.v1",
            "repo_name": repo_name,
            "pitr_target": wal_flush_info["pitr_target"],
            "pitr_before_lsn": wal_flush_info["pitr_before_lsn"],
            "pitr_after_lsn": wal_flush_info["pitr_after_lsn"],
            "wal_segment": wal_flush_info["wal_segment"],
            "wal_segment_sha256": wal_flush_info.get("wal_segment_sha256", ""),
            "flush_utc": wal_flush_info["flush_utc"],
            "selected_paths_count": len(selected),
        }
        meta_file.write_text(
            json.dumps(meta_payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

        backup_args = [
            "backup",
            "--host",
            "polarita-hq",
            "--tag",
            repo_name,
            "--tag",
            "wal-offsite",
            "--group-by",
            "host,tags",
            "--json",
            *selected,
            str(pitr_file),
            str(meta_file),
        ]
        backup_res = runner(combined_ca, local_env, backup_args, cwd=backrest_dir, check=True)
        local_snap_id = next(
            item["snapshot_id"]
            for item in map(json.loads, backup_res.stdout.splitlines())
            if item.get("message_type") == "summary"
        )

    copy_res = runner(combined_ca, copy_env, ["copy", local_snap_id], check=False)
    if copy_res.returncode != 0:
        raise RuntimeError(f"Off-site replikace WAL snímku selhala ({copy_res.returncode}): {copy_res.stderr.strip()}")

    remote_snaps_res = runner(combined_ca, remote_env, ["snapshots", "--no-lock", "--json"], check=True)
    remote_snaps = json.loads(remote_snaps_res.stdout or "[]")
    matched_remote = next(
        (
            row
            for row in reversed(remote_snaps)
            if str(row.get("original") or "").strip() == local_snap_id
            or str(row.get("id") or "").strip() == local_snap_id
        ),
        None,
    )
    if matched_remote is None:
        raise RuntimeError(f"Replikovaný WAL snímek {local_snap_id} nebyl nalezen na vzdáleném úložišti")
    remote_snap_id = str(matched_remote["id"])

    ls_res = runner(combined_ca, remote_env, ["ls", "--no-lock", "--json", remote_snap_id], check=True)
    remote_files = _extract_remote_ls_files(ls_res.stdout)
    wal_seg = wal_flush_info["wal_segment"]
    has_pitr = any(f["path"].endswith("/pitr-cil.txt") for f in remote_files)
    has_meta = any(f["path"].endswith("/wal-sync-meta.json") for f in remote_files)
    has_wal_seg = any(wal_seg in Path(f["path"]).name for f in remote_files)
    if not (has_pitr and has_meta and has_wal_seg):
        raise RuntimeError(
            f"Vzdálený WAL snímek {remote_snap_id} neobsahuje všechny povinné položky "
            f"(pitr={has_pitr}, meta={has_meta}, wal={has_wal_seg})"
        )

    completed_dt = clock().astimezone(timezone.utc)
    offsite_wal_lag_s = round(max(0.0, (completed_dt - flush_dt).total_seconds()), 3)
    offsite_rpo_ok = 0.0 <= offsite_wal_lag_s <= float(rpo_target_s)

    receipt = {
        "ok": offsite_rpo_ok,
        "status": "OK" if offsite_rpo_ok else "RPO_EXCEEDED",
        "schema": "polarita.offsite-wal-sync.v1",
        "repo_name": repo_name,
        "cas_utc": completed_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "flush_utc": wal_flush_info["flush_utc"],
        "completed_utc": completed_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "offsite_wal_lag_s": offsite_wal_lag_s,
        "rpo_cil_s": int(rpo_target_s),
        "offsite_rpo_ok": offsite_rpo_ok,
        "interval_s": int(interval_s),
        "pitr_target": wal_flush_info["pitr_target"],
        "pitr_before_lsn": wal_flush_info["pitr_before_lsn"],
        "pitr_after_lsn": wal_flush_info["pitr_after_lsn"],
        "wal_segment": wal_seg,
        "wal_segment_sha256": wal_flush_info.get("wal_segment_sha256", ""),
        "lokalni_repozitar": local_env["RESTIC_REPOSITORY"],
        "vzdaleny_repozitar": remote_env["RESTIC_REPOSITORY"],
        "lokalni_snimek_id": local_snap_id,
        "vzdaleny_snimek_id": remote_snap_id,
        "vzdaleny_snimek_original": str(matched_remote.get("original") or local_snap_id),
        "vzdaleny_snimek_cas_utc": str(matched_remote.get("time") or completed_dt.isoformat()),
        "vzdaleny_wal_overen": True,
        "vzdalene_soubory_pocet": len(remote_files),
        "rezim": "append-only-rest-tls",
    }

    if receipt_path is not None:
        dest = Path(receipt_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_mark = dest.parent / f".{dest.name}.next"
        tmp_mark.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(tmp_mark, 0o600)
        tmp_mark.replace(dest)

    return receipt


def verify_remote_wal_restore(
    *,
    remote_env,
    combined_ca,
    remote_snap_id,
    expected_wal_segment,
    expected_pitr_target=None,
    work_dir=None,
    restic_runner=None,
):
    """Ověří přímé stažení a integritu pitr-cil.txt, wal-sync-meta.json a WAL segmentu ze vzdáleného repozitáře."""
    runner = restic_runner or _default_restic_runner
    ls_res = runner(combined_ca, remote_env, ["ls", "--no-lock", "--json", remote_snap_id], check=True)
    remote_files = _extract_remote_ls_files(ls_res.stdout)
    pitr_remote = next((f["path"] for f in remote_files if f["path"].endswith("/pitr-cil.txt")), "")
    meta_remote = next((f["path"] for f in remote_files if f["path"].endswith("/wal-sync-meta.json")), "")
    wal_remote = next(
        (f["path"] for f in remote_files if expected_wal_segment in Path(f["path"]).name),
        "",
    )
    if not (pitr_remote and meta_remote and wal_remote):
        raise RuntimeError(
            f"Ve vzdáleném WAL snímku {remote_snap_id} chybí požadované cesty pro obnovu"
        )

    with TemporaryDirectory(prefix="polarita-wal-remote-verify-", dir=work_dir) as tmp:
        target_dir = Path(tmp)
        runner(
            combined_ca,
            remote_env,
            [
                "restore",
                "--no-lock",
                remote_snap_id,
                "--target",
                str(target_dir),
                "--include",
                pitr_remote,
                "--include",
                meta_remote,
                "--include",
                wal_remote,
            ],
            check=True,
        )
        restored_pitr = target_dir / pitr_remote.lstrip("/")
        restored_meta = target_dir / meta_remote.lstrip("/")
        restored_wal = target_dir / wal_remote.lstrip("/")
        for p in (restored_pitr, restored_meta, restored_wal):
            if not p.is_file() or p.stat().st_size <= 0:
                raise RuntimeError(f"Obnovený soubor ze vzdáleného WAL snímku chybí nebo je prázdný: {p}")

        pitr_text = restored_pitr.read_text(encoding="utf-8").strip()
        meta_obj = json.loads(restored_meta.read_text(encoding="utf-8"))
        if expected_pitr_target and not pitr_text.startswith(expected_pitr_target + " "):
            raise RuntimeError("Obnovený pitr-cil.txt neodpovídá očekávanému PITR cíli")
        if meta_obj.get("wal_segment") != expected_wal_segment:
            raise RuntimeError("Obnovený wal-sync-meta.json neodpovídá očekávanému WAL segmentu")
        return {
            "ok": True,
            "zdroj_obnovy": "remote-offsite-wal-restic",
            "vzdaleny_snimek_id": remote_snap_id,
            "pitr_target": meta_obj.get("pitr_target", ""),
            "wal_segment": expected_wal_segment,
            "obnoveny_wal_velikost_b": restored_wal.stat().st_size,
            "obnoveny_wal_archiv_sha256": _sha256_file(restored_wal),
            "flush_utc": meta_obj.get("flush_utc", ""),
        }


def build_live_wal_envs(repo_name=WAL_ARCHIVE_REPO_NAME):
    """Sestaví přihlašovací prostředí pro lokální a vzdálený WAL repozitář z TPM systemd-creds."""
    cfg = json.loads(OFFSITE_CONFIG_PATH.read_text(encoding="utf-8"))
    remote_http = _decrypt_offsite_cred("offsite-http", Path(cfg["http_cred"]))
    remote_pass = _decrypt_offsite_cred("offsite-repo", Path(cfg["repo_cred"]))
    local_env = rest_env(derive_wal_repo_url(REPO, repo_name))
    remote_repo = derive_wal_repo_url(cfg["repo_url"], repo_name)
    remote_env = {
        **os.environ,
        "RESTIC_REPOSITORY": remote_repo,
        "RESTIC_REST_USERNAME": cfg["username"],
        "RESTIC_REST_PASSWORD": remote_http,
        "RESTIC_PASSWORD": remote_pass,
        "GOMAXPROCS": "2",
        "GOMEMLIMIT": "256MiB",
    }
    local_user = local_env["RESTIC_REST_USERNAME"]
    local_http = local_env["RESTIC_REST_PASSWORD"]
    copy_env = {
        **remote_env,
        "RESTIC_FROM_REPOSITORY": local_env["RESTIC_REPOSITORY"].replace(
            "https://",
            f"https://{urllib.parse.quote(local_user, safe='')}:{urllib.parse.quote(local_http, safe='')}@",
            1,
        ),
        "RESTIC_FROM_PASSWORD": local_env["RESTIC_PASSWORD"],
    }
    return cfg, local_env, remote_env, copy_env


def run_live_wal_offsite_sync(*, verify_remote=False):
    """Spustí živý 10minutový sběr + off-site replikaci WAL na polarita-hq."""
    if os.geteuid() or socket.gethostname().split(".")[0] != "polarita-hq":
        raise SystemExit("Off-site WAL replikace patří do firemní VM polarita-hq")
    os.umask(0o077)
    cfg, local_env, remote_env, copy_env = build_live_wal_envs()
    WAL_OFFSITE_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with WAL_OFFSITE_LOCK_PATH.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        combined_ca = Path("/run/polarita-wal-offsite-combined-ca.crt")
        combined_ca.write_text(
            Path(CA).read_text(encoding="utf-8").strip()
            + "\n"
            + Path(cfg["ca_file"]).read_text(encoding="utf-8").strip()
            + "\n",
            encoding="utf-8",
        )
        os.chmod(combined_ca, 0o600)
        try:
            flush_script = Path(__file__).resolve().parent / "wal-offsite-sber.sh"
            if not flush_script.is_file():
                flush_script = TEST / "zalohy/wal-offsite-sber.sh"
            flush_out = subprocess.run(
                ["incus", "exec", "-T", pg.DB, "--", "bash", "-se"],
                input=flush_script.read_bytes(),
                stdout=subprocess.PIPE,
                check=True,
                timeout=360,
            ).stdout.decode().splitlines()[-1]
            wal_flush_info = parse_wal_flush_line(flush_out)
            # pgBackRest ukládá archivní WAL segmenty i backup.info atomicky (tmp -> rename),
            # takže pro 10minutový WAL sběr nepotřebujeme každých 10 min vytvářet/mazat ZFS snapshot.
            backrest_src = Path("/srv/polarita/data/postgres/test/pgbackrest")
            receipt = run_wal_offsite_sync(
                local_env=local_env,
                remote_env=remote_env,
                copy_env=copy_env,
                combined_ca=combined_ca,
                wal_flush_info=wal_flush_info,
                pgbackrest_root=backrest_src,
                receipt_path=WAL_OFFSITE_RECEIPT_PATH,
            )
            if verify_remote:
                restore_check = verify_remote_wal_restore(
                    remote_env=remote_env,
                    combined_ca=combined_ca,
                    remote_snap_id=receipt["vzdaleny_snimek_id"],
                    expected_wal_segment=receipt["wal_segment"],
                    expected_pitr_target=receipt["pitr_target"],
                )
                receipt["vzdalena_obnova_overeni"] = restore_check
                tmp_mark = WAL_OFFSITE_RECEIPT_PATH.parent / f".{WAL_OFFSITE_RECEIPT_PATH.name}.next"
                tmp_mark.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                os.chmod(tmp_mark, 0o600)
                tmp_mark.replace(WAL_OFFSITE_RECEIPT_PATH)
            return receipt
        finally:
            if combined_ca.exists():
                combined_ca.unlink()


def evaluate_wal_rpo_status(
    receipt_path=WAL_OFFSITE_RECEIPT_PATH,
    *,
    now_utc=None,
    limit_s=RPO_TARGET_SECONDS,
):
    """Vyhodnotí alarmový stav off-site WAL RPO (lag i stáří cas_utc/flush_utc vůči limitu 900 s)."""
    eff_now = (
        parse_utc_timestamp(now_utc)
        if now_utc is not None
        else datetime.now(timezone.utc)
    )
    if eff_now is None:
        eff_now = datetime.now(timezone.utc)
    path = Path(receipt_path)
    if not path.is_file():
        return {
            "ok": False,
            "alarm": True,
            "reason": "missing_receipt",
            "limit_s": int(limit_s),
            "offsite_wal_lag_s": None,
            "cas_age_s": None,
            "flush_age_s": None,
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {
            "ok": False,
            "alarm": True,
            "reason": "invalid_receipt_json",
            "limit_s": int(limit_s),
            "offsite_wal_lag_s": None,
            "cas_age_s": None,
            "flush_age_s": None,
        }
    if not isinstance(data, dict):
        return {
            "ok": False,
            "alarm": True,
            "reason": "invalid_receipt_type",
            "limit_s": int(limit_s),
            "offsite_wal_lag_s": None,
            "cas_age_s": None,
            "flush_age_s": None,
        }

    lag_raw = data.get("offsite_wal_lag_s")
    lag_s = (
        round(float(lag_raw), 3)
        if isinstance(lag_raw, (int, float)) and not isinstance(lag_raw, bool)
        else None
    )
    cas_dt = parse_utc_timestamp(data.get("cas_utc") or data.get("completed_utc"))
    flush_dt = parse_utc_timestamp(data.get("flush_utc"))
    cas_age_s = round(max(0.0, (eff_now - cas_dt).total_seconds()), 3) if cas_dt is not None else None
    flush_age_s = round(max(0.0, (eff_now - flush_dt).total_seconds()), 3) if flush_dt is not None else None

    reasons = []
    if data.get("ok") is not True:
        reasons.append("receipt_not_ok")
    if data.get("vzdaleny_wal_overen") is not True:
        reasons.append("remote_wal_unverified")
    if lag_s is None or lag_s < 0 or lag_s > float(limit_s):
        reasons.append("lag_exceeds_limit")
    if cas_age_s is None or cas_age_s > float(limit_s):
        reasons.append("cas_utc_stale")
    if flush_age_s is None or flush_age_s > float(limit_s):
        reasons.append("flush_utc_stale")

    ok = len(reasons) == 0
    return {
        "ok": ok,
        "alarm": not ok,
        "reason": "ok" if ok else ",".join(reasons),
        "reasons": reasons,
        "limit_s": int(limit_s),
        "offsite_wal_lag_s": lag_s,
        "cas_age_s": cas_age_s,
        "flush_age_s": flush_age_s,
        "cas_utc": str(data.get("cas_utc") or ""),
        "flush_utc": str(data.get("flush_utc") or ""),
        "vzdaleny_snimek_id": str(data.get("vzdaleny_snimek_id") or ""),
    }


def main():
    if "--zkontrolovat-rpo" in sys.argv[1:]:
        status = evaluate_wal_rpo_status()
        print(json.dumps(status, ensure_ascii=False, indent=2))
        if not status.get("ok"):
            raise SystemExit(2)
        return
    verify_remote = "--overit-vzdaleny-wal" in sys.argv[1:]
    receipt = run_live_wal_offsite_sync(verify_remote=verify_remote)
    print(json.dumps(receipt, ensure_ascii=False, indent=2))
    if not receipt.get("ok"):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
