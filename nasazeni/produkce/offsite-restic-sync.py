#!/usr/bin/env python3
"""Šifrovaná off-site replikace Restic záloh z polarita-hq na vzdálený append-only REST server (Blok 6, 3-2-1-1-0).

Čte výhradně necitlivou konfiguraci z /etc/polarita/restic-offsite/config.json a tajemství
dešifruje za běhu z TPM2 systemd-creds obálek do paměti (nikdy je netiskne ani neukládá v čitelné podobě).

Tvrdé kontroly integrity a čerstvosti (N26):
- Vzdálený repozitář nesmí mít prázdný seznam snímků.
- Nejnovější vzdálený snímek nesmí být starší než limit čerstvosti (výchozí 36 h).
- Nejnovější lokální snapshot ID musí být po `restic copy` přítomno mezi vzdálenými snímky (`id` nebo `original`).
- Rozsah nejnovějšího vzdáleného snímku musí pokrývat kritické cesty souhlasů a auditní evidence portálu.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import contextmanager
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any
import urllib.parse

CONFIG_PATH = Path("/etc/polarita/restic-offsite/config.json")
LOCAL_PRISTUP_ROOT = Path("/srv/polarita/data/bootstrap-test/restic-test")
LOCAL_REPO = "rest:https://10.239.33.15:8443/polarita-test/firma/"
LOCAL_USER = "polarita-test"
LOCAL_CA = "/srv/polarita/infra/restic-test/server.crt"
LOCK_FILE = Path("/srv/polarita/infra/restic-test/.offsite-sync.lock")
SBER_LOCK_FILE = Path("/srv/polarita/infra/restic-test/.sber")
RECEIPT_FILE = Path("/srv/polarita/infra/restic-test/posledni-offsite-zaloha.json")
VOICE_ARCHIVE_REPO_NAME = "hovory-archiv"
VOICE_RECEIPT_FILE = Path("/srv/polarita/infra/restic-test/posledni-offsite-hovory.json")
DEFAULT_VOICE_REQUIRED_SCOPE_PATHS: tuple[str, ...] = (
    "/voice-archive-manifest.json",
)

DEFAULT_MAX_SNAPSHOT_AGE_HOURS = 36.0
DEFAULT_REQUIRED_SCOPE_PATHS: tuple[str, ...] = (
    "/var/lib/polarita-muj-profil/state.db",
    "/var/lib/polarita-muj-profil/audit.jsonl",
)


def decrypt_cred(name: str, path: Path) -> str:
    return subprocess.check_output(
        ["systemd-creds", "decrypt", f"--name={name}", str(path), "-"],
        text=True,
    ).strip()


def run_restic(ca_file: str, env: dict[str, str], args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    cmd = [
        "restic",
        "--cacert", ca_file,
        "--no-cache",
        "-o", "rest.connections=2",
        *args,
    ]
    return subprocess.run(cmd, env=env, text=True, capture_output=True, check=check)


def parse_restic_timestamp(raw_time: Any) -> dt.datetime | None:
    """Naparsuje RFC3339 časovou značku Restic (včetně nanosekund a `Z`) na UTC datetime."""
    if isinstance(raw_time, dt.datetime):
        return raw_time.replace(tzinfo=dt.timezone.utc) if raw_time.tzinfo is None else raw_time.astimezone(dt.timezone.utc)
    if not isinstance(raw_time, str):
        return None
    text = raw_time.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    # Oříznutí nanosekund (>6 desetinných míst) na mikrosekundy pro Python fromisoformat
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _normalize_posix_path(path_str: str) -> str:
    cleaned = str(path_str or "").strip().replace("\\", "/")
    if not cleaned:
        return ""
    if cleaned != "/":
        cleaned = cleaned.rstrip("/")
    return cleaned


def _path_satisfies_requirement(candidate_path: str, required_path: str) -> bool:
    """Ověří, zda konkrétní souborová položka snímku přesně odpovídá požadovanému souboru souhlasů/auditu.

    NIKDY nepřijímá pouhý nadřazený adresář (např. /var/lib/polarita-muj-profil) jako důkaz existence souborů (N26).
    """
    cand = _normalize_posix_path(candidate_path)
    req = _normalize_posix_path(required_path)
    if not cand or not req:
        return False
    if cand == req:
        return True
    cand_parts = [p for p in cand.split("/") if p]
    req_parts = [p for p in req.split("/") if p]
    if not cand_parts or not req_parts:
        return False
    # Název souboru musí sedět přesně (zabrání shodě nadřazeného adresáře).
    if cand_parts[-1] != req_parts[-1]:
        return False
    if len(req_parts) >= 2:
        req_parent = req_parts[-2]
        if len(cand_parts) >= 2:
            cand_parent = cand_parts[-2]
            if cand_parent == req_parent or req_parent.endswith("-" + cand_parent):
                return True
        return False
    return True


def parse_restic_ls_json_files(raw_stdout: str) -> list[dict[str, Any]]:
    """Vytáhne výhradně neprázdné soubory (`type == "file"`, `size > 0`) z výstupu `restic ls --json`."""
    files: list[dict[str, Any]] = []
    for line in (raw_stdout or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, Mapping) or obj.get("struct_type") != "node":
            continue
        if obj.get("type") != "file":
            continue
        raw_size = obj.get("size")
        if not isinstance(raw_size, int) or isinstance(raw_size, bool) or raw_size <= 0:
            continue
        norm_path = _normalize_posix_path(str(obj.get("path") or ""))
        if not norm_path:
            continue
        files.append({"path": norm_path, "type": "file", "size": raw_size})
    return files


def parse_restic_ls_json_paths(raw_stdout: str) -> list[str]:
    """Vytáhne cesty neprázdných souborů (`type == "file"`, `size > 0`) z výstupu `restic ls --json`."""
    return [entry["path"] for entry in parse_restic_ls_json_files(raw_stdout)]


def _snapshot_sort_key(snap: Mapping[str, Any]) -> tuple[float, str]:
    parsed = parse_restic_timestamp(snap.get("time"))
    ts = parsed.timestamp() if parsed is not None else -1.0
    return (ts, str(snap.get("id") or ""))


def _local_snapshot_present_in_remote(
    local_snap: Mapping[str, Any],
    remote_snaps: Sequence[Mapping[str, Any]],
) -> bool:
    local_id = str(local_snap.get("id") or "").strip()
    local_short = str(local_snap.get("short_id") or "").strip()
    if not local_id and not local_short:
        return False
    for rsnap in remote_snaps:
        rid = str(rsnap.get("id") or "").strip()
        rorig = str(rsnap.get("original") or "").strip()
        rshort = str(rsnap.get("short_id") or "").strip()
        if local_id and local_id in {rid, rorig}:
            return True
        if local_id and len(local_id) >= 8 and (rid.startswith(local_id) or rorig.startswith(local_id)):
            return True
        if local_short and (local_short == rshort or (rorig and rorig.startswith(local_short))):
            return True
    return False


def resolve_required_scope_paths(
    *,
    cli_paths: Sequence[str] | None = None,
    cfg: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Určí seznam povinných cest souhlasů a auditní evidence pro kontrolu rozsahu zálohy."""
    if cli_paths:
        cleaned = tuple(p.strip() for p in cli_paths if p and p.strip())
        if cleaned:
            return cleaned
    env = os.environ if environ is None else environ
    env_raw = str(env.get("POLARITA_OFFSITE_REQUIRED_PATHS") or "").strip()
    if env_raw:
        cleaned = tuple(p.strip() for p in env_raw.split(",") if p.strip())
        if cleaned:
            return cleaned
    if isinstance(cfg, Mapping) and isinstance(cfg.get("required_paths"), list):
        cleaned = tuple(str(p).strip() for p in cfg["required_paths"] if str(p).strip())
        if cleaned:
            return cleaned
    return DEFAULT_REQUIRED_SCOPE_PATHS


def resolve_max_age_hours(
    *,
    cli_max_age: float | None = None,
    cfg: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
) -> float:
    """Určí maximální povolené stáří nejnovějšího vzdáleného snímku v hodinách (výchozí 36 h)."""
    if cli_max_age is not None:
        return float(cli_max_age)
    env = os.environ if environ is None else environ
    env_raw = str(env.get("POLARITA_OFFSITE_MAX_AGE_HOURS") or "").strip()
    if env_raw:
        return float(env_raw)
    if isinstance(cfg, Mapping) and cfg.get("max_age_hours") is not None:
        return float(cfg["max_age_hours"])
    return DEFAULT_MAX_SNAPSHOT_AGE_HOURS


def verify_offsite_sync_state(
    remote_snapshots: Sequence[Mapping[str, Any]],
    local_snapshots: Sequence[Mapping[str, Any]],
    *,
    now_utc: dt.datetime | None = None,
    max_age_hours: float = DEFAULT_MAX_SNAPSHOT_AGE_HOURS,
    required_paths: Iterable[str] = DEFAULT_REQUIRED_SCOPE_PATHS,
    snapshot_entries: Sequence[Any] | None = None,
    snapshot_files: Sequence[Mapping[str, Any]] | None = None,
    ls_failed: bool = False,
) -> dict[str, Any]:
    """Ověří čerstvost off-site zálohy, přítomnost nejnovějšího lokálního snímku a rozsah souhlasů/auditu (N26)."""
    eff_now = (
        (now_utc.astimezone(dt.timezone.utc) if now_utc.tzinfo else now_utc.replace(tzinfo=dt.timezone.utc))
        if now_utc is not None
        else dt.datetime.now(dt.timezone.utc)
    )
    req_paths = tuple(str(p).strip() for p in required_paths if str(p).strip())
    errors: list[dict[str, str]] = []

    remote_sorted = sorted((dict(s) for s in remote_snapshots if isinstance(s, Mapping)), key=_snapshot_sort_key)
    local_sorted = sorted((dict(s) for s in local_snapshots if isinstance(s, Mapping)), key=_snapshot_sort_key)

    latest_remote = remote_sorted[-1] if remote_sorted else {}
    latest_local = local_sorted[-1] if local_sorted else {}

    latest_remote_id = str(latest_remote.get("id") or "")
    latest_remote_original = str(latest_remote.get("original") or "").strip()
    latest_remote_time = str(latest_remote.get("time") or "")
    latest_local_id = str(latest_local.get("id") or "")
    latest_remote_age_hours: float | None = None

    replicated_snapshots: list[dict[str, str]] = []
    for rsnap in remote_sorted:
        rid = str(rsnap.get("id") or "").strip()
        if rid:
            replicated_snapshots.append(
                {
                    "id": rid,
                    "original": str(rsnap.get("original") or "").strip(),
                    "time": str(rsnap.get("time") or "").strip(),
                }
            )

    # 1. Vzdálený seznam snímků nesmí být prázdný
    if not remote_sorted:
        errors.append(
            {
                "code": "REMOTE_SNAPSHOTS_EMPTY",
                "message": "Vzdálený off-site Restic repozitář neobsahuje žádný snapshot.",
            }
        )
    else:
        # 2. Čerstvost nejnovějšího vzdáleného snímku (výchozí <= 36 h)
        latest_dt = parse_restic_timestamp(latest_remote_time)
        if latest_dt is None:
            errors.append(
                {
                    "code": "REMOTE_SNAPSHOT_TIME_INVALID",
                    "message": f"Nejnovější vzdálený snapshot '{latest_remote_id}' nemá platnou časovou značku ({latest_remote_time!r}).",
                }
            )
        else:
            age_hours = (eff_now - latest_dt).total_seconds() / 3600.0
            latest_remote_age_hours = round(age_hours, 2)
            if age_hours > float(max_age_hours):
                errors.append(
                    {
                        "code": "REMOTE_SNAPSHOT_STALE",
                        "message": (
                            f"Nejnovější vzdálený snapshot '{latest_remote_id}' je starý {latest_remote_age_hours:.2f} h "
                            f"(překračuje limit čerstvosti {float(max_age_hours):.1f} h)."
                        ),
                    }
                )

    # 3. Nejnovější lokální snapshot musí existovat a být replikován na vzdálený server
    latest_local_replicated = False
    if not local_sorted:
        errors.append(
            {
                "code": "LOCAL_SNAPSHOTS_EMPTY",
                "message": "Lokální Restic repozitář neobsahuje žádný snapshot k replikaci.",
            }
        )
    else:
        latest_local_replicated = _local_snapshot_present_in_remote(latest_local, remote_sorted)
        if not latest_local_replicated:
            errors.append(
                {
                    "code": "LATEST_LOCAL_SNAPSHOT_MISSING_ON_REMOTE",
                    "message": (
                        f"Nejnovější lokální snapshot '{latest_local_id}' chybí na vzdáleném off-site serveru "
                        f"po dokončení replikace."
                    ),
                }
            )

    # 4. Přísné ověření rozsahu zálohy přes reálné soubory z `restic ls --json` (`type == "file"`, `size > 0`).
    #    Pouhý nadřazený adresář v snapshot["paths"] ani položka `type == "dir"` NIKDY nestačí (N26).
    remote_paths = [str(p) for p in (latest_remote.get("paths") or []) if str(p).strip()]
    verified_file_nodes: list[dict[str, Any]] = []
    raw_file_sources: list[Any] = []
    if snapshot_files is not None:
        raw_file_sources.extend(snapshot_files)
    if snapshot_entries is not None:
        raw_file_sources.extend(snapshot_entries)
    for item in raw_file_sources:
        if not isinstance(item, Mapping):
            continue
        if item.get("type") != "file":
            continue
        raw_size = item.get("size")
        if not isinstance(raw_size, int) or isinstance(raw_size, bool) or raw_size <= 0:
            continue
        norm_p = _normalize_posix_path(str(item.get("path") or ""))
        if norm_p:
            verified_file_nodes.append({"path": norm_p, "type": "file", "size": raw_size})

    missing_paths: list[str] = []
    verified_required_files: dict[str, dict[str, Any]] = {}
    if req_paths:
        if ls_failed:
            errors.append(
                {
                    "code": "REMOTE_SNAPSHOT_LS_FAILED",
                    "message": (
                        f"Nepodařilo se přečíst obsah nejnovějšího vzdáleného snímku '{latest_remote_id}' "
                        f"pomocí `restic ls --json`."
                    ),
                }
            )
        for req_p in req_paths:
            matched_node = next(
                (node for node in verified_file_nodes if _path_satisfies_requirement(node["path"], req_p)),
                None,
            )
            if matched_node is not None:
                verified_required_files[req_p] = {
                    "path": matched_node["path"],
                    "size": matched_node["size"],
                }
            else:
                missing_paths.append(req_p)
        if missing_paths:
            errors.append(
                {
                    "code": "MISSING_REQUIRED_BACKUP_PATHS",
                    "message": (
                        "Nejnovější vzdálený snapshot nedoložil neprázdné soubory (type=file, size>0) pro: "
                        + ", ".join(missing_paths)
                    ),
                }
            )

    ok = len(errors) == 0
    return {
        "ok": ok,
        "status": "OK" if ok else "FAILED",
        "errors": errors,
        "remote_snapshot_count": len(remote_sorted),
        "local_snapshot_count": len(local_sorted),
        "latest_remote_id": latest_remote_id,
        "latest_remote_original": latest_remote_original,
        "latest_remote_time": latest_remote_time,
        "latest_remote_age_hours": latest_remote_age_hours,
        "max_age_hours": float(max_age_hours),
        "latest_local_id": latest_local_id,
        "latest_local_replicated": latest_local_replicated,
        "remote_paths": remote_paths,
        "required_paths": list(req_paths),
        "missing_paths": missing_paths,
        "verified_required_files": verified_required_files,
        "replicated_snapshots": replicated_snapshots,
        "scope_verified": len(missing_paths) == 0 and bool(remote_sorted) and not ls_failed,
    }


def run_offsite_sync(
    *,
    combined_ca: str,
    remote_env: dict[str, str],
    local_env: dict[str, str],
    copy_env: dict[str, str],
    cert_sha: str,
    receipt_file: Path | None = RECEIPT_FILE,
    max_age_hours: float = DEFAULT_MAX_SNAPSHOT_AGE_HOURS,
    required_paths: Iterable[str] = DEFAULT_REQUIRED_SCOPE_PATHS,
    now_utc: dt.datetime | None = None,
    restic_runner: Callable[[str, dict[str, str], list[str], bool], subprocess.CompletedProcess[str]] = run_restic,
) -> tuple[int, dict[str, Any]]:
    """Spustí off-site `restic copy`, ověří čerstvost/přítomnost lokálního snímku/rozsah a zapíše potvrzení jen při úspěchu."""
    eff_now = (
        (now_utc.astimezone(dt.timezone.utc) if now_utc.tzinfo else now_utc.replace(tzinfo=dt.timezone.utc))
        if now_utc is not None
        else dt.datetime.now(dt.timezone.utc)
    )

    # 1. Zkontroluj / inicializuj vzdálený repozitář se shodnými chunker parametry
    probe = restic_runner(combined_ca, remote_env, ["snapshots", "--no-lock", "--json"], False)
    if probe.returncode == 10:
        init_res = restic_runner(
            combined_ca,
            copy_env,
            ["init", "--repository-version", "2", "--copy-chunker-params"],
            False,
        )
        if init_res.returncode != 0:
            raise RuntimeError(f"Inicializace off-site repozitáře selhala ({init_res.returncode}): {init_res.stderr.strip()}")
    elif probe.returncode != 0:
        raise RuntimeError(f"Ověření off-site repozitáře selhalo ({probe.returncode}): {probe.stderr.strip()}")

    # 2. Zkopíruj všechny nové šifrované snímky
    copy_res = restic_runner(combined_ca, copy_env, ["copy"], False)
    if copy_res.returncode != 0:
        raise RuntimeError(f"Off-site restic copy selhalo ({copy_res.returncode}): {copy_res.stderr.strip()}")

    # 3. Načti lokální i vzdálené snímky po replikaci
    local_snaps_res = restic_runner(combined_ca, local_env, ["snapshots", "--no-lock", "--json"], True)
    local_snaps = json.loads(local_snaps_res.stdout or "[]")
    if not isinstance(local_snaps, list):
        local_snaps = []

    remote_snaps_res = restic_runner(combined_ca, remote_env, ["snapshots", "--no-lock", "--json"], True)
    remote_snaps = json.loads(remote_snaps_res.stdout or "[]")
    if not isinstance(remote_snaps, list):
        remote_snaps = []

    # Vždy ověříme skutečné neprázdné soubory uvnitř nejnovějšího vzdáleného snímku přes `restic ls --json` (N26).
    req_tuple = tuple(str(p).strip() for p in required_paths if str(p).strip())
    remote_sorted = sorted((dict(s) for s in remote_snaps if isinstance(s, Mapping)), key=_snapshot_sort_key)
    latest_remote_id = str(remote_sorted[-1].get("id") or "").strip() if remote_sorted else ""
    snapshot_files: list[dict[str, Any]] = []
    ls_failed = False
    if req_tuple and latest_remote_id:
        ls_res = restic_runner(
            combined_ca,
            remote_env,
            ["ls", "--no-lock", "--json", latest_remote_id],
            False,
        )
        if ls_res.returncode == 0 and ls_res.stdout:
            snapshot_files = parse_restic_ls_json_files(ls_res.stdout)
        else:
            ls_failed = True

    verification = verify_offsite_sync_state(
        remote_snaps,
        local_snaps,
        now_utc=eff_now,
        max_age_hours=max_age_hours,
        required_paths=req_tuple,
        snapshot_files=snapshot_files,
        ls_failed=ls_failed,
    )

    receipt: dict[str, Any] = {
        "ok": verification["ok"],
        "status": verification["status"],
        "cas_utc": eff_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "pocet_snimku": verification["remote_snapshot_count"],
        "posledni_snimek_id": verification["latest_remote_id"],
        "posledni_snimek_original": verification["latest_remote_original"],
        "posledni_snimek_cas": verification["latest_remote_time"],
        "posledni_lokalni_snimek_id": verification["latest_local_id"],
        "lokalni_snimek_replikovan": verification["latest_local_replicated"],
        "stari_snimku_hodin": verification["latest_remote_age_hours"],
        "max_stari_hodin": verification["max_age_hours"],
        "scope_verified": verification["scope_verified"],
        "required_paths": verification["required_paths"],
        "missing_paths": verification["missing_paths"],
        "verified_required_files": verification["verified_required_files"],
        "replikovane_snimky": verification["replicated_snapshots"],
        "errors": verification["errors"],
        "ca_pem_sha256": cert_sha,
        "rezim": "append-only-rest-tls",
    }

    if not verification["ok"]:
        return 1, receipt

    if receipt_file is not None:
        receipt_file.parent.mkdir(parents=True, exist_ok=True)
        receipt_file.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(receipt_file, 0o600)
    return 0, receipt


def derive_named_repo_url(base_repo_url: str, repo_name: str = VOICE_ARCHIVE_REPO_NAME) -> str:
    """Odvodí URL samostatného Restic repozitáře (např. hovory-archiv) ze základního URL /firma/."""
    clean_name = str(repo_name or "").strip().strip("/")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,62}", clean_name):
        raise ValueError(f"Neplatný název Restic repozitáře: {repo_name!r}")
    base = str(base_repo_url or "").strip()
    if "/firma/" in base:
        return base.replace("/firma/", f"/{clean_name}/", 1)
    if base.endswith("/firma"):
        return base[: -len("/firma")] + f"/{clean_name}/"
    return base.rstrip("/") + f"/{clean_name}/"


def run_voice_offsite_sync(
    *,
    combined_ca: str,
    remote_env: dict[str, str],
    local_env: dict[str, str],
    copy_env: dict[str, str],
    cert_sha: str,
    repo_name: str = VOICE_ARCHIVE_REPO_NAME,
    receipt_file: Path | None = VOICE_RECEIPT_FILE,
    max_age_hours: float = DEFAULT_MAX_SNAPSHOT_AGE_HOURS,
    required_paths: Iterable[str] = DEFAULT_VOICE_REQUIRED_SCOPE_PATHS,
    now_utc: dt.datetime | None = None,
    restic_runner: Callable[[str, dict[str, str], list[str], bool], subprocess.CompletedProcess[str]] = run_restic,
) -> tuple[int, dict[str, Any]]:
    """Synchronizuje samostatný hlasový Restic repozitář (hovory-archiv) na vzdálený off-site uzel."""
    voice_remote_env = {
        **remote_env,
        "RESTIC_REPOSITORY": derive_named_repo_url(remote_env["RESTIC_REPOSITORY"], repo_name),
    }
    voice_local_env = {
        **local_env,
        "RESTIC_REPOSITORY": derive_named_repo_url(local_env["RESTIC_REPOSITORY"], repo_name),
    }
    voice_copy_env = {
        **copy_env,
        "RESTIC_REPOSITORY": voice_remote_env["RESTIC_REPOSITORY"],
        "RESTIC_FROM_REPOSITORY": derive_named_repo_url(copy_env["RESTIC_FROM_REPOSITORY"], repo_name),
    }
    rc, receipt = run_offsite_sync(
        combined_ca=combined_ca,
        remote_env=voice_remote_env,
        local_env=voice_local_env,
        copy_env=voice_copy_env,
        cert_sha=cert_sha,
        receipt_file=None,
        max_age_hours=max_age_hours,
        required_paths=required_paths,
        now_utc=now_utc,
        restic_runner=restic_runner,
    )
    receipt["repo_name"] = repo_name
    receipt["vzdaleny_repozitar"] = voice_remote_env["RESTIC_REPOSITORY"]
    receipt["lokalni_repozitar"] = voice_local_env["RESTIC_REPOSITORY"]
    if rc == 0 and receipt_file is not None:
        receipt_file.parent.mkdir(parents=True, exist_ok=True)
        receipt_file.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(receipt_file, 0o600)
    return rc, receipt


def _build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Šifrovaná off-site replikace Restic záloh Polarita s kontrolou čerstvosti a rozsahu (N26)."
    )
    p.add_argument(
        "--max-age-hours",
        type=float,
        default=None,
        help=f"Maximální povolené stáří nejnovějšího vzdáleného snímku v hodinách (výchozí {DEFAULT_MAX_SNAPSHOT_AGE_HOURS}).",
    )
    p.add_argument(
        "--required-path",
        action="append",
        dest="required_paths",
        default=None,
        help="Povinná cesta souhlasů/auditu v záloze (lze uvést opakovaně).",
    )
    p.add_argument(
        "--skip-voice",
        action="store_true",
        help="Přeskočí off-site replikaci samostatného hlasového repozitáře hovory-archiv.",
    )
    p.add_argument(
        "--voice-only",
        action="store_true",
        help="Provede pouze off-site replikaci samostatného hlasového repozitáře hovory-archiv.",
    )
    return p


@contextmanager
def coordinate_with_sber(sber_lock_file: Path | None = SBER_LOCK_FILE):
    """Sdíleným zámkem nad `.sber` zabrání souběhu off-site replikace s běžícím sběrem zálohy."""
    if sber_lock_file is None:
        yield
        return
    sber_lock_file.parent.mkdir(parents=True, exist_ok=True)
    with sber_lock_file.open("a") as sber_lf:
        try:
            fcntl.flock(sber_lf.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            print(
                "[offsite] Probíhá sběr místní zálohy (.sber), čekám na jeho dokončení před replikací.",
                file=sys.stderr,
                flush=True,
            )
            fcntl.flock(sber_lf.fileno(), fcntl.LOCK_SH)
        try:
            yield
        finally:
            fcntl.flock(sber_lf.fileno(), fcntl.LOCK_UN)


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else [])

    if os.geteuid() != 0:
        raise RuntimeError("Vyžaduje práva root uvnitř polarita-hq.")
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    remote_repo = cfg["repo_url"]
    remote_user = cfg["username"]
    remote_ca = cfg["ca_file"]
    remote_http = decrypt_cred("offsite-http", Path(cfg["http_cred"]))
    remote_pass = decrypt_cred("offsite-repo", Path(cfg["repo_cred"]))

    local_http = decrypt_cred("restic-http", LOCAL_PRISTUP_ROOT / "restic-http.cred")
    local_pass = decrypt_cred("restic-repozitar", LOCAL_PRISTUP_ROOT / "restic-repozitar.cred")

    max_age_hours = resolve_max_age_hours(cli_max_age=args.max_age_hours, cfg=cfg)
    required_paths = resolve_required_scope_paths(cli_paths=args.required_paths, cfg=cfg)

    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with coordinate_with_sber(SBER_LOCK_FILE), LOCK_FILE.open("w") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

        # Sloučený dočasný CA bundle (lokální + off-site certifikát) pro restic copy
        combined_ca = Path("/run/polarita-offsite-combined-ca.crt")
        combined_ca.write_text(
            Path(LOCAL_CA).read_text(encoding="utf-8").strip()
            + "\n"
            + Path(remote_ca).read_text(encoding="utf-8").strip()
            + "\n",
            encoding="utf-8",
        )
        os.chmod(combined_ca, 0o600)

        try:
            remote_env = {
                **os.environ,
                "RESTIC_REPOSITORY": remote_repo,
                "RESTIC_REST_USERNAME": remote_user,
                "RESTIC_REST_PASSWORD": remote_http,
                "RESTIC_PASSWORD": remote_pass,
                "GOMAXPROCS": "2",
                "GOMEMLIMIT": "256MiB",
            }
            local_env = {
                **os.environ,
                "RESTIC_REPOSITORY": LOCAL_REPO,
                "RESTIC_REST_USERNAME": LOCAL_USER,
                "RESTIC_REST_PASSWORD": local_http,
                "RESTIC_PASSWORD": local_pass,
                "GOMAXPROCS": "2",
                "GOMEMLIMIT": "256MiB",
            }
            copy_env = {
                **remote_env,
                "RESTIC_FROM_REPOSITORY": LOCAL_REPO.replace(
                    "https://",
                    f"https://{urllib.parse.quote(LOCAL_USER, safe='')}:{urllib.parse.quote(local_http, safe='')}@",
                    1,
                ),
                "RESTIC_FROM_PASSWORD": local_pass,
            }
            cert_sha = hashlib.sha256(Path(remote_ca).read_bytes()).hexdigest()
            if args.voice_only:
                vrc, voice_receipt = run_voice_offsite_sync(
                    combined_ca=str(combined_ca),
                    remote_env=remote_env,
                    local_env=local_env,
                    copy_env=copy_env,
                    cert_sha=cert_sha,
                    receipt_file=VOICE_RECEIPT_FILE,
                    max_age_hours=max_age_hours,
                )
                print(json.dumps(voice_receipt, ensure_ascii=False))
                if vrc != 0:
                    print(
                        "CHYBA off-site replikace hlasového archivu Restic: "
                        + "; ".join(e["message"] for e in voice_receipt.get("errors") or []),
                        file=sys.stderr,
                    )
                return vrc

            rc, receipt = run_offsite_sync(
                combined_ca=str(combined_ca),
                remote_env=remote_env,
                local_env=local_env,
                copy_env=copy_env,
                cert_sha=cert_sha,
                receipt_file=RECEIPT_FILE,
                max_age_hours=max_age_hours,
                required_paths=required_paths,
            )
            if not args.skip_voice:
                vrc, voice_receipt = run_voice_offsite_sync(
                    combined_ca=str(combined_ca),
                    remote_env=remote_env,
                    local_env=local_env,
                    copy_env=copy_env,
                    cert_sha=cert_sha,
                    receipt_file=VOICE_RECEIPT_FILE,
                    max_age_hours=max_age_hours,
                )
                receipt["hovory_archiv"] = {
                    "ok": voice_receipt["ok"],
                    "repo_name": voice_receipt["repo_name"],
                    "pocet_snimku": voice_receipt["pocet_snimku"],
                    "posledni_snimek_id": voice_receipt["posledni_snimek_id"],
                    "posledni_snimek_original": voice_receipt["posledni_snimek_original"],
                    "errors": voice_receipt.get("errors") or [],
                }
                if vrc != 0:
                    rc = vrc
            print(json.dumps(receipt, ensure_ascii=False))
            if rc != 0:
                all_errs = list(receipt.get("errors") or [])
                if isinstance(receipt.get("hovory_archiv"), dict):
                    all_errs.extend(receipt["hovory_archiv"].get("errors") or [])
                print(
                    "CHYBA off-site replikace Restic: "
                    + "; ".join(e["message"] for e in all_errs),
                    file=sys.stderr,
                )
            return rc
        finally:
            if combined_ca.exists():
                combined_ca.unlink()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
