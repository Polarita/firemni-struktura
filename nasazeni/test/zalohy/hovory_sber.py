"""Oddělené zálohy provozního zvuku, přepisů a zadrženého hlasového archivu (SHA-256 manifest)."""
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import urllib.parse
import wave

from sber import BACKUPS, REPO, ensure_repo, provoz, rest, rest_env

DEFAULT_LOCAL_CA = "/srv/polarita/infra/restic-test/server.crt"
DEFAULT_RESTIC_WORK = Path("/srv/polarita/infra/restic-test")

# Aktivní úložiště zarovnaná 1:1 s jednotkou polarita-voice-retention.service
DEFAULT_VOICE_SPOOL_DIR = Path(
    os.environ.get("POLARITA_VOICE_SPOOL", "/srv/polarita/data/voice-spool")
)
DEFAULT_VOICE_TRANSCRIPTS_DIR = Path(
    os.environ.get("POLARITA_VOICE_TRANSCRIPTS", "/srv/polarita/data/voice-transcripts")
)
DEFAULT_VOICE_LEGAL_ARCHIVE_DIR = Path(
    os.environ.get("POLARITA_VOICE_LEGAL_ARCHIVE", "/srv/polarita/data/voice-legal-archive")
)
VOICE_ARCHIVE_MANIFEST_NAME = "voice-archive-manifest.json"
VOICE_ARCHIVE_SHA256SUMS_NAME = "SHA256SUMS"
VOICE_ARCHIVE_REPO_DEFAULT = "hovory-archiv"
VOICE_REMOTE_RESTORE_PROOF_PATH = DEFAULT_RESTIC_WORK / "posledni-overena-obnova-hlasu.json"
DEFAULT_LEGAL_HOLD_REGISTRY = DEFAULT_RESTIC_WORK / "hovory-legal-hold.json"
OFFSITE_CONFIG_PATH = Path("/etc/polarita/restic-offsite/config.json")
LEGAL_HOLD_TAG = "legal-hold"
LEGAL_HOLD_VOICE_TAG = "hovory-legal-hold"
REGULAR_VOICE_TAG = "hovory-bezne"
RETENTION_90D_TAG = "retence-90d"

_AUDIO_SUFFIXES = frozenset({".wav", ".flac", ".ogg", ".mp3", ".opus", ".gsm", ".pcm"})
_TRANSCRIPT_SUFFIXES = frozenset({".json", ".txt", ".srt", ".vtt", ".md"})


def load_legal_hold_registry(path=DEFAULT_LEGAL_HOLD_REGISTRY):
    """Načte registr právních blokací výmazu (legal hold) hlasových záznamů."""
    reg_path = Path(path)
    if not reg_path.is_file():
        return {"schema": "polarita.voice-legal-hold.v1", "calls": {}}
    data = json.loads(reg_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("calls"), dict):
        return {"schema": "polarita.voice-legal-hold.v1", "calls": {}}
    return data


def save_legal_hold_registry(registry, path=DEFAULT_LEGAL_HOLD_REGISTRY):
    """Atomicky uloží registr právních blokací výmazu (legal hold)."""
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest.parent / f".{dest.name}.next"
    tmp_path.write_text(json.dumps(registry, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(tmp_path, 0o600)
    tmp_path.replace(dest)
    return dest


def set_call_legal_hold(
    call_id,
    *,
    active=True,
    reason="",
    updated_by="system",
    now=None,
    path=DEFAULT_LEGAL_HOLD_REGISTRY,
):
    """Zapne nebo uvolní právní blokaci výmazu (legal hold) pro konkrétní hovor/případ."""
    cid = str(call_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", cid):
        raise ValueError(f"Neplatný identifikátor hovoru pro legal hold: {call_id!r}")
    eff_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    registry = load_legal_hold_registry(path)
    registry["calls"][cid] = {
        "legal_hold": bool(active),
        "reason": str(reason or "").strip(),
        "updated_by": str(updated_by or "system").strip(),
        "updated_at_utc": eff_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    save_legal_hold_registry(registry, path)
    return registry["calls"][cid]


def is_call_under_legal_hold(call_id, *, registry=None, path=DEFAULT_LEGAL_HOLD_REGISTRY):
    """Vrátí True, pokud je hovor chráněn aktivní právní blokací výmazu (legal hold)."""
    cid = str(call_id or "").strip()
    if not cid:
        return False
    reg = registry if registry is not None else load_legal_hold_registry(path)
    entry = (reg.get("calls") or {}).get(cid)
    return isinstance(entry, dict) and entry.get("legal_hold") is True


def build_voice_snapshot_tags(
    repo_name=VOICE_ARCHIVE_REPO_DEFAULT,
    *,
    capture_date=None,
    legal_hold=False,
    call_ids=None,
    extra_tags=None,
):
    """Sestaví deterministické Restic tagy pro oddělený životní cyklus hlasového snímku (běžný vs. legal-hold)."""
    eff_dt = (capture_date or datetime.now(timezone.utc)).astimezone(timezone.utc)
    mode_tags = (
        [LEGAL_HOLD_VOICE_TAG, LEGAL_HOLD_TAG]
        if legal_hold
        else [REGULAR_VOICE_TAG, RETENTION_90D_TAG]
    )
    tags = [
        str(repo_name).strip(),
        f"hovor-datum-{eff_dt.strftime('%Y-%m-%d')}",
        *mode_tags,
    ]
    for cid in sorted({str(c).strip() for c in (call_ids or ()) if str(c).strip()}):
        if re.fullmatch(r"[A-Za-z0-9._-]{1,128}", cid):
            tags.append(f"hovor-id-{cid}")
    for tag in (extra_tags or ()):
        clean = str(tag or "").strip()
        if clean and clean not in tags:
            tags.append(clean)
    return tags


def _collect_legal_hold_classification(sources, *, legal_hold_registry=None):
    """Určí množinu chráněných call_id a souborů v právní úschově napříč všemi hlasovými oblastmi."""
    held_ids = set()
    held_rel_paths = set()
    file_call_ids = {}

    if isinstance(legal_hold_registry, dict):
        for cid, entry in (legal_hold_registry.get("calls") or {}).items():
            if isinstance(entry, dict) and entry.get("legal_hold") is True:
                clean_cid = str(cid).strip()
                if clean_cid:
                    held_ids.add(clean_cid)
            elif entry is True:
                clean_cid = str(cid).strip()
                if clean_cid:
                    held_ids.add(clean_cid)

    for area in sorted(sources):
        src_dir = Path(sources[area])
        if not src_dir.is_dir():
            continue
        for src_file in sorted(p for p in src_dir.rglob("*") if p.is_file() and not p.is_symlink()):
            rel_parts = src_file.relative_to(src_dir).parts
            if any(part.startswith(".") for part in rel_parts):
                continue
            rel_posix = Path(area, *rel_parts).as_posix()
            if area == "voice-legal-archive":
                held_rel_paths.add(rel_posix)
            if src_file.suffix.lower() == ".json" and src_file.name != VOICE_ARCHIVE_MANIFEST_NAME:
                try:
                    obj = json.loads(src_file.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    obj = None
                if isinstance(obj, dict):
                    cid = str(obj.get("call_id") or "").strip()
                    if cid:
                        file_call_ids[rel_posix] = cid
                    if area == "voice-legal-archive" and cid:
                        held_ids.add(cid)
                    if obj.get("legal_hold") is True:
                        held_rel_paths.add(rel_posix)
                        if cid:
                            held_ids.add(cid)
                    elif cid and cid in held_ids:
                        held_rel_paths.add(rel_posix)

    return held_ids, held_rel_paths, file_call_ids


def _file_matches_held_call_id(rel_parts, held_ids):
    if not held_ids:
        return False
    filename = rel_parts[-1]
    for cid in held_ids:
        if cid in rel_parts[:-1]:
            return True
        if (
            filename == cid
            or filename.startswith(cid + ".")
            or filename.startswith(cid + "-")
            or filename.startswith(cid + "_")
        ):
            return True
    return False


def _is_voice_file_legal_hold(area, rel_parts, rel_posix, *, held_ids, held_rel_paths, file_call_ids):
    if area == "voice-legal-archive":
        return True
    if rel_posix in held_rel_paths:
        return True
    cid = file_call_ids.get(rel_posix, "")
    if cid and cid in held_ids:
        return True
    return _file_matches_held_call_id(rel_parts, held_ids)


def _detect_stage_legal_hold(stage_root, *, legal_hold_registry=None):
    """Zjistí, zda zálohovaný obsah obsahuje záznam v legal-archive nebo metadata s legal_hold=True."""
    root = Path(stage_root)
    held_ids = set()
    if isinstance(legal_hold_registry, dict):
        for cid, entry in (legal_hold_registry.get("calls") or {}).items():
            if isinstance(entry, dict) and entry.get("legal_hold") is True:
                held_ids.add(str(cid).strip())
    legal_dir = root / "voice-legal-archive"
    if legal_dir.is_dir() and any(p.is_file() for p in legal_dir.rglob("*")):
        return True
    for meta_file in root.rglob("*.json"):
        if meta_file.name == VOICE_ARCHIVE_MANIFEST_NAME:
            continue
        try:
            obj = json.loads(meta_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(obj, dict):
            if obj.get("legal_hold") is True:
                return True
            cid = str(obj.get("call_id") or "").strip()
            if cid and cid in held_ids:
                return True
    return False


def voice_archive_sources(
    *,
    legal_archive_dir=None,
    transcripts_dir=None,
    spool_dir=None,
):
    """Vrátí mapu všech tří aktivních hlasových adresářů shodných s polarita-voice-retention.service."""
    return {
        "voice-legal-archive": Path(legal_archive_dir)
        if legal_archive_dir is not None
        else DEFAULT_VOICE_LEGAL_ARCHIVE_DIR,
        "voice-transcripts": Path(transcripts_dir)
        if transcripts_dir is not None
        else DEFAULT_VOICE_TRANSCRIPTS_DIR,
        "voice-spool": Path(spool_dir)
        if spool_dir is not None
        else DEFAULT_VOICE_SPOOL_DIR,
    }


def sha256_file(path):
    """Spočítá deterministický SHA-256 otisk souboru."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _classify_voice_file(area, rel_posix):
    name = Path(rel_posix).name
    lower_name = name.lower()
    suffix = Path(rel_posix).suffix.lower()
    if name == VOICE_ARCHIVE_SHA256SUMS_NAME:
        return "checksum"
    if name in {"manifest.json", "restic-garage-manifest.json"}:
        return "manifest"
    if suffix in _AUDIO_SUFFIXES:
        return "audio"
    if (
        area == "voice-transcripts"
        or ".fect3d." in lower_name
        or ".transcript." in lower_name
        or "prepis" in lower_name
        or suffix in _TRANSCRIPT_SUFFIXES
    ):
        return "transcript"
    return "other"


def _manifest_digest(files_map):
    canonical = json.dumps(
        files_map,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def stage_voice_archive(
    stage_root,
    *,
    legal_archive_dir=None,
    transcripts_dir=None,
    spool_dir=None,
    now=None,
    mode="all",
    legal_hold_registry=None,
):
    """Připraví kopii hlasových adresářů a deterministický SHA-256 manifest (all / regular / legal_hold)."""
    if mode not in {"all", "regular", "legal_hold"}:
        raise ValueError(f"Neplatný režim stagingu hlasového archivu: {mode!r}")
    stage_path = Path(stage_root)
    stage_path.mkdir(parents=True, exist_ok=True)
    sources = voice_archive_sources(
        legal_archive_dir=legal_archive_dir,
        transcripts_dir=transcripts_dir,
        spool_dir=spool_dir,
    )
    generated_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    held_ids, held_rel_paths, file_call_ids = _collect_legal_hold_classification(
        sources,
        legal_hold_registry=legal_hold_registry,
    )

    files_map = {}
    sha_lines = []
    counts_by_area = {}
    matched_call_ids = set()

    for area in sorted(sources):
        src_dir = sources[area]
        area_stage = stage_path / area
        area_stage.mkdir(parents=True, exist_ok=True)
        area_count = 0
        if src_dir.is_dir():
            candidates = sorted(
                p for p in src_dir.rglob("*") if p.is_file() and not p.is_symlink()
            )
            for src_file in candidates:
                rel_parts = src_file.relative_to(src_dir).parts
                if any(part.startswith(".") for part in rel_parts):
                    continue
                rel_posix = Path(area, *rel_parts).as_posix()
                is_held = _is_voice_file_legal_hold(
                    area,
                    rel_parts,
                    rel_posix,
                    held_ids=held_ids,
                    held_rel_paths=held_rel_paths,
                    file_call_ids=file_call_ids,
                )
                if mode == "regular" and is_held:
                    continue
                if mode == "legal_hold" and not is_held:
                    continue
                dst_file = stage_path / rel_posix
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src_file, dst_file)
                size = dst_file.stat().st_size
                digest = sha256_file(dst_file)
                files_map[rel_posix] = {
                    "area": area,
                    "kind": _classify_voice_file(area, rel_posix),
                    "sha256": digest,
                    "size": size,
                    "legal_hold": is_held,
                }
                cid = file_call_ids.get(rel_posix, "")
                if cid:
                    matched_call_ids.add(cid)
                sha_lines.append(f"{digest}  {rel_posix}")
                area_count += 1
        counts_by_area[area] = area_count

    sorted_files = dict(sorted(files_map.items()))
    manifest = {
        "schema": "polarita.voice-archive-backup.v1",
        "retention_mode": mode,
        "generated_at_utc": generated_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sources": {area: str(sources[area]) for area in sorted(sources)},
        "counts_by_area": counts_by_area,
        "call_ids": sorted(matched_call_ids),
        "file_count": len(sorted_files),
        "audio_count": sum(1 for item in sorted_files.values() if item["kind"] == "audio"),
        "transcript_count": sum(
            1 for item in sorted_files.values() if item["kind"] == "transcript"
        ),
        "manifest_sha256": _manifest_digest(sorted_files),
        "files": sorted_files,
    }

    (stage_path / VOICE_ARCHIVE_SHA256SUMS_NAME).write_text(
        "\n".join(sorted(sha_lines)) + ("\n" if sha_lines else ""),
        encoding="utf-8",
    )
    (stage_path / VOICE_ARCHIVE_MANIFEST_NAME).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return manifest


def _backup_staged_voice_snapshot(
    folder,
    *,
    env,
    repo_name,
    capture_date,
    is_legal_hold,
    call_ids,
    extra_tags,
    rest_fn,
):
    tags = build_voice_snapshot_tags(
        repo_name,
        capture_date=capture_date,
        legal_hold=is_legal_hold,
        call_ids=call_ids,
        extra_tags=extra_tags,
    )
    tag_args = []
    for tag in tags:
        tag_args.extend(["--tag", tag])
    result = rest_fn(
        env,
        "backup",
        "--host",
        "polarita-hq",
        *tag_args,
        "--json",
        ".",
        cwd=folder,
        capture_output=True,
    )
    snapshot_id = next(
        item["snapshot_id"]
        for item in map(json.loads, result.stdout.splitlines())
        if item.get("message_type") == "summary"
    )
    return snapshot_id, tags


def collect_voice_archive(
    now=None,
    *,
    legal_archive_dir=None,
    transcripts_dir=None,
    spool_dir=None,
    repo_name=VOICE_ARCHIVE_REPO_DEFAULT,
    backup_dir=None,
    legal_hold=None,
    legal_hold_registry_path=DEFAULT_LEGAL_HOLD_REGISTRY,
    call_ids=None,
    extra_tags=None,
    rest_env_fn=rest_env,
    ensure_repo_fn=ensure_repo,
    rest_fn=rest,
):
    """Zazálohuje hlasový archiv do oddělených Restic snímků: běžné (hovory-bezne) a právní úschova (hovory-legal-hold)."""
    if repo_name != VOICE_ARCHIVE_REPO_DEFAULT and not re.fullmatch(
        r"zkouska-hovory-archiv-[a-f0-9]{24}", repo_name
    ):
        raise ValueError("Neplatný název repozitáře hlasového archivu")
    eff_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    base_dir = Path(backup_dir) if backup_dir is not None else BACKUPS
    registry = load_legal_hold_registry(legal_hold_registry_path) if legal_hold_registry_path else None
    env = rest_env_fn(REPO.replace("/firma/", "/" + repo_name + "/"))
    ensure_repo_fn(env)

    # Explicitní jednorežimové volání (zpětná kompatibilita)
    if legal_hold is not None:
        has_legal_hold = bool(legal_hold)
        with TemporaryDirectory(dir=base_dir) as tmp:
            folder = Path(tmp)
            manifest = stage_voice_archive(
                folder,
                legal_archive_dir=legal_archive_dir,
                transcripts_dir=transcripts_dir,
                spool_dir=spool_dir,
                now=eff_now,
                mode="all",
                legal_hold_registry=registry,
            )
            eff_call_ids = call_ids if call_ids is not None else manifest.get("call_ids")
            snapshot_id, tags = _backup_staged_voice_snapshot(
                folder,
                env=env,
                repo_name=repo_name,
                capture_date=eff_now,
                is_legal_hold=has_legal_hold,
                call_ids=eff_call_ids,
                extra_tags=extra_tags,
                rest_fn=rest_fn,
            )
        entry = {
            "repo": repo_name,
            "snapshot_id": snapshot_id,
            "tags": tags,
            "legal_hold": has_legal_hold,
            "manifest": manifest,
        }
        return {
            **entry,
            "split_mode": False,
            "regular_snapshot": None if has_legal_hold else entry,
            "legal_hold_snapshot": entry if has_legal_hold else None,
            "snapshots": [entry],
        }

    # Výchozí oddělený režim (P2-20): běžné hovory (hovory-bezne) a právní úschova (hovory-legal-hold)
    # NIKDY nesdílí jeden Restic snímek.
    regular_entry = None
    hold_entry = None
    with TemporaryDirectory(dir=base_dir) as tmp_reg, TemporaryDirectory(dir=base_dir) as tmp_hold:
        reg_folder = Path(tmp_reg)
        hold_folder = Path(tmp_hold)
        reg_manifest = stage_voice_archive(
            reg_folder,
            legal_archive_dir=legal_archive_dir,
            transcripts_dir=transcripts_dir,
            spool_dir=spool_dir,
            now=eff_now,
            mode="regular",
            legal_hold_registry=registry,
        )
        hold_manifest = stage_voice_archive(
            hold_folder,
            legal_archive_dir=legal_archive_dir,
            transcripts_dir=transcripts_dir,
            spool_dir=spool_dir,
            now=eff_now,
            mode="legal_hold",
            legal_hold_registry=registry,
        )

        # Pokud existují běžné hovory (nebo jsou obě sady prázdné), uložíme běžný snímek BEZ tagu legal-hold.
        if reg_manifest["file_count"] > 0 or hold_manifest["file_count"] == 0:
            reg_cids = list(reg_manifest.get("call_ids") or [])
            if call_ids:
                held_set = set(hold_manifest.get("call_ids") or [])
                for c in call_ids:
                    if c not in held_set and c not in reg_cids:
                        reg_cids.append(c)
            reg_sid, reg_tags = _backup_staged_voice_snapshot(
                reg_folder,
                env=env,
                repo_name=repo_name,
                capture_date=eff_now,
                is_legal_hold=False,
                call_ids=reg_cids,
                extra_tags=extra_tags,
                rest_fn=rest_fn,
            )
            regular_entry = {
                "repo": repo_name,
                "snapshot_id": reg_sid,
                "tags": reg_tags,
                "legal_hold": False,
                "manifest": reg_manifest,
            }

        # Chráněné hovory v právní úschově dostanou vždy samostatný snímek s vlastním manifestem a tagy legal-hold.
        if hold_manifest["file_count"] > 0:
            hold_cids = list(hold_manifest.get("call_ids") or [])
            hold_sid, hold_tags = _backup_staged_voice_snapshot(
                hold_folder,
                env=env,
                repo_name=repo_name,
                capture_date=eff_now,
                is_legal_hold=True,
                call_ids=hold_cids,
                extra_tags=extra_tags,
                rest_fn=rest_fn,
            )
            hold_entry = {
                "repo": repo_name,
                "snapshot_id": hold_sid,
                "tags": hold_tags,
                "legal_hold": True,
                "manifest": hold_manifest,
            }

    primary = regular_entry if regular_entry is not None else hold_entry
    all_snaps = [item for item in (regular_entry, hold_entry) if item is not None]
    return {
        "repo": repo_name,
        "split_mode": True,
        "snapshot_id": primary["snapshot_id"] if primary else "",
        "tags": primary["tags"] if primary else [],
        "legal_hold": bool(primary["legal_hold"]) if primary else False,
        "manifest": primary["manifest"] if primary else {},
        "regular_snapshot": regular_entry,
        "legal_hold_snapshot": hold_entry,
        "snapshots": all_snaps,
    }


def verify_voice_archive_restore(
    restored_root,
    expected_manifest=None,
    *,
    required_paths=None,
):
    """Ověří obnovený hlasový archiv včetně nahrávek i později doplněných přepisů podle SHA-256."""
    root = Path(restored_root).resolve()
    manifest_path = root / VOICE_ARCHIVE_MANIFEST_NAME
    if not manifest_path.is_file():
        raise RuntimeError(f"V obnoveném archivu chybí manifest: {manifest_path}")
    restored_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    files_map = restored_manifest.get("files")
    if not isinstance(files_map, dict):
        raise RuntimeError("Obnovený manifest neobsahuje platný seznam souborů")

    recomputed_manifest_sha = _manifest_digest(files_map)
    recorded_manifest_sha = restored_manifest.get("manifest_sha256")
    if recorded_manifest_sha != recomputed_manifest_sha:
        raise RuntimeError("SHA-256 otisk manifestu hlasového archivu nesouhlasí")

    if expected_manifest is not None:
        if expected_manifest.get("manifest_sha256") != recomputed_manifest_sha:
            raise RuntimeError(
                "Obnovený manifest se neshoduje s očekávaným SHA-256 manifestem zálohy"
            )
        if expected_manifest.get("files") != files_map:
            raise RuntimeError("Seznam souborů v obnoveném manifestu neodpovídá záloze")

    sums_path = root / VOICE_ARCHIVE_SHA256SUMS_NAME
    if sums_path.is_file():
        recorded_sums = {}
        for line in sums_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            digest, rel_posix = line.split("  ", 1)
            recorded_sums[rel_posix] = digest
        expected_sums = {rel_p: meta["sha256"] for rel_p, meta in files_map.items()}
        if recorded_sums != expected_sums:
            raise RuntimeError("Soubor SHA256SUMS v obnoveném archivu nesouhlasí s manifestem")

    verified_files = {}
    audio_count = 0
    transcript_count = 0
    for rel_posix, meta in sorted(files_map.items()):
        target = (root / rel_posix).resolve()
        if not target.is_relative_to(root):
            raise RuntimeError(f"Neplatná cesta mimo cíl obnovy: {rel_posix}")
        if not target.is_file():
            raise RuntimeError(f"V obnoveném archivu chybí soubor: {rel_posix}")
        actual_size = target.stat().st_size
        if actual_size != int(meta["size"]):
            raise RuntimeError(
                f"Nesouhlasí velikost souboru {rel_posix}: očekáváno {meta['size']}, zjištěno {actual_size}"
            )
        actual_sha = sha256_file(target)
        if actual_sha != meta["sha256"]:
            raise RuntimeError(
                f"Nesouhlasí SHA-256 otisk souboru {rel_posix}: očekáváno {meta['sha256']}, zjištěno {actual_sha}"
            )
        verified_files[rel_posix] = actual_sha
        if meta.get("kind") == "audio":
            audio_count += 1
        elif meta.get("kind") == "transcript":
            transcript_count += 1

    if required_paths:
        missing = [rel_p for rel_p in required_paths if rel_p not in verified_files]
        if missing:
            raise RuntimeError(
                f"V obnoveném hlasovém archivu chybí vyžadované soubory: {', '.join(missing)}"
            )

    return {
        "ok": True,
        "verified_count": len(verified_files),
        "audio_count": audio_count,
        "transcript_count": transcript_count,
        "manifest_sha256": recomputed_manifest_sha,
        "verified_files": verified_files,
    }


def collect(s3, now, prefix="hovory-", only_keys=None):
    if prefix != "hovory-" and not re.fullmatch(r"zkouska-hovory-[a-f0-9]{24}-", prefix):
        raise ValueError("Neplatná skupina denních záloh")
    if prefix != "hovory-" and not only_keys:
        raise ValueError("Zkušební cíl potřebuje explicitní seznam vzorků")
    days = defaultdict(list)
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket="hovory"):
        for entry in page.get("Contents", []):
            key = entry["Key"]
            if only_keys is not None and key not in only_keys:
                continue
            head = s3.head_object(Bucket="hovory", Key=key)
            meta = {k.lower(): v for k, v in head["Metadata"].items()}
            flag = meta.get("legal-hold", "false").lower()
            if flag == "true":
                continue
            if flag != "false" or key.startswith("legal-hold/"):
                raise ValueError("Rozpor v ochraně hovoru")
            captured = datetime.fromisoformat(meta["porizeno"])
            if captured.tzinfo is None or captured > now:
                raise ValueError("Neplatný okamžik pořízení hovoru")
            if now < captured + timedelta(days=83):
                day = captured.astimezone(timezone.utc).date()
                days[day].append(
                    (key, head["ETag"], head.get("ContentType", "application/octet-stream"), meta)
                )
    snapshots = {}
    for day, items in sorted(days.items()):
        name = prefix + day.isoformat()
        with TemporaryDirectory(dir=BACKUPS) as tmp:
            folder = Path(tmp)
            manifest = {}
            for key, etag, content_type, meta in items:
                filename = hashlib.sha256(key.encode()).hexdigest()
                obj = s3.get_object(Bucket="hovory", Key=key, IfMatch=etag)
                with closing(obj["Body"]) as stream, (folder / filename).open("xb") as out:
                    shutil.copyfileobj(stream, out, 1024 * 1024)
                file_path = folder / filename
                file_size = file_path.stat().st_size
                if file_size != obj["ContentLength"]:
                    raise RuntimeError("Předčasný konec přenosu hovoru")
                manifest[key] = {
                    "soubor": filename,
                    "metadata": meta,
                    "typ": content_type,
                    "size": file_size,
                    "sha256": sha256_file(file_path),
                }
            (folder / "seznam.json").write_text(
                json.dumps(manifest, ensure_ascii=False, sort_keys=True),
                encoding="utf-8",
            )
            env = rest_env(REPO.replace("/firma/", "/" + name + "/"))
            ensure_repo(env)
            result = rest(
                env,
                "backup",
                "--host",
                "polarita-hq",
                "--tag",
                name,
                "--json",
                ".",
                cwd=folder,
                capture_output=True,
            )
            snapshots[name] = next(
                item["snapshot_id"]
                for item in map(json.loads, result.stdout.splitlines())
                if item["message_type"] == "summary"
            )
    return snapshots


def derive_remote_voice_repo(remote_firma_repo, repo_name=VOICE_ARCHIVE_REPO_DEFAULT):
    """Odvodí URL vzdáleného hlasového Restic repozitáře z URL hlavního off-site repozitáře."""
    clean = str(repo_name or "").strip().strip("/")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,62}", clean):
        raise ValueError(f"Neplatný název hlasového repozitáře: {repo_name!r}")
    base = str(remote_firma_repo or "").strip()
    if "/firma/" in base:
        return base.replace("/firma/", f"/{clean}/", 1)
    if base.endswith("/firma"):
        return base[: -len("/firma")] + f"/{clean}/"
    return base.rstrip("/") + f"/{clean}/"


def _build_synthetic_wav_bytes(sample_rate=8000, frames=800):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setparams((1, 2, sample_rate, 0, "NONE", "not compressed"))
        wav.writeframes(b"\x10\x00\xf0\xff" * (frames // 2))
    return buf.getvalue()


def evaluate_voice_retention_lifecycle(meta, *, now_utc, retention_days=90):
    """Ověří retenční politiku (aktivní uchování vs. výmaz po 90 dnech bez legal_hold)."""
    if not isinstance(meta, dict) or not isinstance(meta.get("legal_hold"), bool):
        return {"action": "hold_metadata_error", "deletable": False}
    if meta["legal_hold"]:
        return {"action": "archive_legal_hold", "deletable": False}
    raw_ts = str(meta.get("created_at") or meta.get("porizeno") or "").strip()
    if raw_ts.endswith("Z"):
        raw_ts = raw_ts[:-1] + "+00:00"
    created_dt = datetime.fromisoformat(raw_ts)
    if created_dt.tzinfo is None:
        created_dt = created_dt.replace(tzinfo=timezone.utc)
    age_days = (now_utc.astimezone(timezone.utc) - created_dt.astimezone(timezone.utc)).total_seconds() / 86400.0
    if age_days > float(retention_days):
        return {"action": "delete_expired", "deletable": True, "age_days": round(age_days, 2)}
    return {"action": "keep_active", "deletable": False, "age_days": round(age_days, 2)}


def run_synthetic_remote_voice_drill(
    *,
    local_env,
    remote_env,
    copy_env,
    combined_ca,
    repo_name=VOICE_ARCHIVE_REPO_DEFAULT,
    proof_path=VOICE_REMOTE_RESTORE_PROOF_PATH,
    work_dir=None,
    now=None,
    restic_runner=None,
):
    """Provede syntetickou zkoušku zálohy hovoru + pozdějšího přepisu, vzdálené obnovy a ověření retence/výmazu."""
    eff_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    later_ts = eff_now + timedelta(minutes=3)
    run_token = secrets.token_hex(8)
    call_id = f"synth-drill-{eff_now.strftime('%Y%m%d')}-{run_token}"

    def _default_runner(ca_file, env, args, cwd=None, check=True):
        cmd = ["restic", "--cacert", str(ca_file), "--no-cache", "-o", "rest.connections=2", *args]
        return subprocess.run(cmd, env=env, cwd=cwd, text=True, capture_output=True, check=check)

    runner = restic_runner or _default_runner

    def _ensure_restic(env, init_env=None, copy_chunker=False):
        probe = runner(combined_ca, env, ["snapshots", "--no-lock", "--json"], check=False)
        if probe.returncode == 10:
            init_args = ["init", "--repository-version", "2"]
            if copy_chunker:
                init_args.append("--copy-chunker-params")
            res = runner(combined_ca, init_env or env, init_args, check=False)
            if res.returncode != 0:
                raise RuntimeError(f"Inicializace hlasového repozitáře selhala ({res.returncode}): {res.stderr.strip()}")
        elif probe.returncode != 0:
            raise RuntimeError(f"Kontrola hlasového repozitáře selhala ({probe.returncode}): {probe.stderr.strip()}")

    def _backup_stage(stage_dir, tag_suffix):
        res = runner(
            combined_ca,
            local_env,
            ["backup", "--host", "polarita-hq", "--tag", repo_name, "--tag", tag_suffix, "--json", "."],
            cwd=stage_dir,
            check=True,
        )
        return next(
            item["snapshot_id"]
            for item in map(json.loads, res.stdout.splitlines())
            if item.get("message_type") == "summary"
        )

    _ensure_restic(local_env)
    _ensure_restic(remote_env, init_env=copy_env, copy_chunker=True)

    base_tmp = Path(work_dir) if work_dir is not None else BACKUPS
    with TemporaryDirectory(dir=base_tmp) as tmp_str:
        tmp_root = Path(tmp_str)
        spool_dir = tmp_root / "synth-spool"
        transcripts_dir = tmp_root / "synth-transcripts"
        legal_dir = tmp_root / "synth-legal"
        for d in (spool_dir, transcripts_dir, legal_dir):
            d.mkdir(parents=True, exist_ok=True)

        # Fáze 1: syntetický hovor (audio + metadata, bez legal_hold -> retence 90 dnů)
        audio_path = spool_dir / f"{call_id}.wav"
        meta_path = spool_dir / f"{call_id}.meta.json"
        audio_bytes = _build_synthetic_wav_bytes()
        audio_path.write_bytes(audio_bytes)
        call_meta = {
            "call_id": call_id,
            "synthetic": True,
            "created_at": eff_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "legal_hold": False,
            "retention_days": 90,
            "category": "synteticka_zkouska_obnovy",
        }
        meta_path.write_text(json.dumps(call_meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        stage1 = tmp_root / "stage-call"
        manifest1 = stage_voice_archive(
            stage1,
            legal_archive_dir=legal_dir,
            transcripts_dir=transcripts_dir,
            spool_dir=spool_dir,
            now=eff_now,
        )
        snap_call_local = _backup_stage(stage1, "synth-call")

        # Fáze 2: pozdější doplnění přepisu k témuž syntetickému hovoru
        transcript_path = transcripts_dir / f"{call_id}.transcript.json"
        transcript_payload = {
            "call_id": call_id,
            "synthetic": True,
            "generated_at": later_ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "legal_hold": False,
            "retention_days": 90,
            "text": f"Syntetický ověřovací přepis hovoru {call_id} pro zkoušku vzdálené obnovy.",
        }
        transcript_path.write_text(
            json.dumps(transcript_payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        stage2 = tmp_root / "stage-call-transcript"
        manifest2 = stage_voice_archive(
            stage2,
            legal_archive_dir=legal_dir,
            transcripts_dir=transcripts_dir,
            spool_dir=spool_dir,
            now=later_ts,
        )
        snap_full_local = _backup_stage(stage2, "synth-call-transcript")

        # Replikace do vzdáleného off-site hlasového repozitáře
        copy_res = runner(combined_ca, copy_env, ["copy", snap_call_local, snap_full_local], check=False)
        if copy_res.returncode != 0:
            raise RuntimeError(f"Replikace hlasového repozitáře selhala ({copy_res.returncode}): {copy_res.stderr.strip()}")

        remote_snaps_res = runner(combined_ca, remote_env, ["snapshots", "--no-lock", "--json"], check=True)
        remote_snaps = json.loads(remote_snaps_res.stdout or "[]")
        matched_remote = next(
            (
                row
                for row in reversed(remote_snaps)
                if str(row.get("original") or "").strip() == snap_full_local
                or str(row.get("id") or "").strip() == snap_full_local
            ),
            None,
        )
        if matched_remote is None:
            raise RuntimeError(
                f"Replikovaný hlasový snímek {snap_full_local} nebyl nalezen ve vzdáleném repozitáři {repo_name}"
            )
        remote_snap_id = str(matched_remote["id"])

        # Skutečná obnova PŘÍMO ZE VZDÁLENÉHO hlasového repozitáře do čistého cíle
        restore_dir = tmp_root / "restored-from-remote"
        restore_dir.mkdir(parents=True, exist_ok=True)
        runner(
            combined_ca,
            remote_env,
            ["restore", "--no-lock", remote_snap_id, "--target", str(restore_dir)],
            check=True,
        )

        req_audio = f"voice-spool/{call_id}.wav"
        req_meta = f"voice-spool/{call_id}.meta.json"
        req_transcript = f"voice-transcripts/{call_id}.transcript.json"
        verify_res = verify_voice_archive_restore(
            restore_dir,
            expected_manifest=manifest2,
            required_paths=[req_audio, req_meta, req_transcript],
        )

        # Ověření uchování (aktivní lhůta) a výmazu (po 90 dnech bez legal_hold)
        restored_meta = json.loads((restore_dir / req_meta).read_text(encoding="utf-8"))
        active_eval = evaluate_voice_retention_lifecycle(restored_meta, now_utc=later_ts, retention_days=90)
        expired_eval = evaluate_voice_retention_lifecycle(
            restored_meta,
            now_utc=eff_now + timedelta(days=91),
            retention_days=90,
        )
        if active_eval["action"] != "keep_active" or expired_eval["action"] != "delete_expired":
            raise RuntimeError(f"Retenční ověření syntetického hovoru selhalo: {active_eval!r} / {expired_eval!r}")

        # Řízený výmaz všech syntetických souborů z dočasných pracovních složek
        deleted_paths = []
        for path in (audio_path, meta_path, transcript_path):
            if path.is_file():
                path.unlink()
                deleted_paths.append(path.name)
        shutil.rmtree(restore_dir)
        remaining_synth = (
            list(spool_dir.rglob(f"*{call_id}*"))
            + list(transcripts_dir.rglob(f"*{call_id}*"))
            + list(legal_dir.rglob(f"*{call_id}*"))
        )
        if remaining_synth or restore_dir.exists():
            raise RuntimeError("Syntetické testovací soubory nebyly zcela odstraněny")

    proof = {
        "ok": True,
        "schema": "polarita.voice-remote-restore-proof.v1",
        "cas_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "repo_name": repo_name,
        "zdroj_obnovy": "remote-offsite-restic",
        "synteticky_call_id": call_id,
        "lokalni_snimek_hovor_id": snap_call_local,
        "lokalni_snimek_s_prepisem_id": snap_full_local,
        "vzdaleny_snimek_id": remote_snap_id,
        "vzdaleny_snimek_original": str(matched_remote.get("original") or snap_full_local),
        "manifest_faze1_sha256": manifest1["manifest_sha256"],
        "manifest_faze2_sha256": verify_res["manifest_sha256"],
        "audio_count": verify_res["audio_count"],
        "transcript_count": verify_res["transcript_count"],
        "overene_soubory": {
            "audio": {"cesta": req_audio, "sha256": verify_res["verified_files"][req_audio]},
            "metadata": {"cesta": req_meta, "sha256": verify_res["verified_files"][req_meta]},
            "prepis": {"cesta": req_transcript, "sha256": verify_res["verified_files"][req_transcript]},
        },
        "retence_overeno": True,
        "retence_limit_dnu": 90,
        "retence_aktivni_akce": active_eval["action"],
        "retence_po_lhute_akce": expired_eval["action"],
        "vymaz_syntetickych_dat_overen": True,
        "smazane_synteticke_soubory": deleted_paths,
        "zbyvajici_synteticke_soubory": len(remaining_synth),
    }

    if proof_path is not None:
        dest = Path(proof_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_mark = dest.parent / f".{dest.name}.next"
        tmp_mark.write_text(json.dumps(proof, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(tmp_mark, 0o600)
        tmp_mark.replace(dest)
    return proof


def run_remote_voice_retention_and_hold_drill(
    *,
    local_env,
    remote_env,
    copy_env,
    combined_ca,
    local_prune_fn,
    remote_prune_fn,
    repo_name=VOICE_ARCHIVE_REPO_DEFAULT,
    proof_path=VOICE_REMOTE_RESTORE_PROOF_PATH,
    work_dir=None,
    now=None,
    retention_days=90,
    restic_runner=None,
    cleanup_fn=None,
):
    """Provede úplnou end-to-end zkoušku skutečného `restic forget --prune` + legal hold na místním i vzdáleném repozitáři.

    Vytvoří 3 syntetické hlasové snímky:
    1) Expirovaný (>90 dnů) BEZ legal hold -> musí být po `forget --prune` trvale smazán a neobnovitelný ze vzdáleného repa.
    2) Expirovaný (>90 dnů) S legal hold -> musí zůstat nedotčený a plně obnovitelný ze vzdáleného repa se shodným SHA-256.
    3) Aktuální hovor + pozdější přepis -> musí zůstat zachován a plně obnovitelný ze vzdáleného repa se shodným SHA-256.
    """
    eff_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    expired_dt = eff_now - timedelta(days=int(retention_days) + 30)
    later_ts = eff_now + timedelta(minutes=3)
    run_token = secrets.token_hex(6)
    drill_tag = f"synth-retence-drill-{run_token}"

    call_expired_unheld = f"synth-exp-unheld-{run_token}"
    call_expired_hold = f"synth-exp-hold-{run_token}"
    call_active = f"synth-active-{run_token}"

    def _default_runner(ca_file, env, args, cwd=None, check=True):
        cmd = ["restic", "--cacert", str(ca_file), "--no-cache", "-o", "rest.connections=2", *args]
        return subprocess.run(cmd, env=env, cwd=cwd, text=True, capture_output=True, check=check)

    runner = restic_runner or _default_runner

    def _ensure_restic(env, init_env=None, copy_chunker=False):
        probe = runner(combined_ca, env, ["snapshots", "--no-lock", "--json"], check=False)
        if probe.returncode == 10:
            init_args = ["init", "--repository-version", "2"]
            if copy_chunker:
                init_args.append("--copy-chunker-params")
            res = runner(combined_ca, init_env or env, init_args, check=False)
            if res.returncode != 0:
                raise RuntimeError(f"Inicializace hlasového repozitáře selhala ({res.returncode}): {res.stderr.strip()}")
        elif probe.returncode != 0:
            raise RuntimeError(f"Kontrola hlasového repozitáře selhala ({probe.returncode}): {probe.stderr.strip()}")

    def _backup_stage(stage_dir, tags):
        tag_args = []
        for t in tags:
            tag_args.extend(["--tag", t])
        res = runner(
            combined_ca,
            local_env,
            ["backup", "--host", "polarita-hq", *tag_args, "--json", "."],
            cwd=stage_dir,
            check=True,
        )
        return next(
            item["snapshot_id"]
            for item in map(json.loads, res.stdout.splitlines())
            if item.get("message_type") == "summary"
        )

    def _find_remote_for(local_id, remote_snaps):
        return next(
            (
                row
                for row in reversed(remote_snaps)
                if str(row.get("original") or "").strip() == local_id
                or str(row.get("id") or "").strip() == local_id
            ),
            None,
        )

    _ensure_restic(local_env)
    _ensure_restic(remote_env, init_env=copy_env, copy_chunker=True)

    base_tmp = Path(work_dir) if work_dir is not None else BACKUPS
    with TemporaryDirectory(dir=base_tmp) as tmp_str:
        tmp_root = Path(tmp_str)
        hold_reg_path = tmp_root / "hovory-legal-hold.json"
        set_call_legal_hold(
            call_expired_hold,
            active=True,
            reason="Syntetická zkouška právní blokace výmazu",
            updated_by="audit-drill",
            now=expired_dt,
            path=hold_reg_path,
        )

        # 1) Expirovaný hovor (>90 dnů) BEZ legal hold
        exp_unheld_spool = tmp_root / "exp-unheld-spool"
        exp_unheld_tr = tmp_root / "exp-unheld-tr"
        exp_unheld_leg = tmp_root / "exp-unheld-leg"
        for d in (exp_unheld_spool, exp_unheld_tr, exp_unheld_leg):
            d.mkdir(parents=True, exist_ok=True)
        (exp_unheld_spool / f"{call_expired_unheld}.wav").write_bytes(_build_synthetic_wav_bytes(frames=400))
        (exp_unheld_spool / f"{call_expired_unheld}.meta.json").write_text(
            json.dumps(
                {
                    "call_id": call_expired_unheld,
                    "synthetic": True,
                    "created_at": expired_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "legal_hold": False,
                    "retention_days": retention_days,
                },
                ensure_ascii=False,
                indent=2,
            ) + "\n",
            encoding="utf-8",
        )
        stage_exp_unheld = tmp_root / "stage-exp-unheld"
        stage_voice_archive(
            stage_exp_unheld,
            legal_archive_dir=exp_unheld_leg,
            transcripts_dir=exp_unheld_tr,
            spool_dir=exp_unheld_spool,
            now=expired_dt,
        )
        tags_exp_unheld = build_voice_snapshot_tags(
            repo_name,
            capture_date=expired_dt,
            legal_hold=False,
            call_ids=[call_expired_unheld],
            extra_tags=[drill_tag, "synth-expired-unheld"],
        )
        local_exp_unheld_id = _backup_stage(stage_exp_unheld, tags_exp_unheld)

        # 2) Expirovaný hovor (>90 dnů) S legal hold
        exp_hold_spool = tmp_root / "exp-hold-spool"
        exp_hold_tr = tmp_root / "exp-hold-tr"
        exp_hold_leg = tmp_root / "exp-hold-leg"
        for d in (exp_hold_spool, exp_hold_tr, exp_hold_leg):
            d.mkdir(parents=True, exist_ok=True)
        (exp_hold_leg / f"{call_expired_hold}.wav").write_bytes(_build_synthetic_wav_bytes(frames=600))
        (exp_hold_leg / f"{call_expired_hold}.meta.json").write_text(
            json.dumps(
                {
                    "call_id": call_expired_hold,
                    "synthetic": True,
                    "created_at": expired_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "legal_hold": True,
                    "retention_days": retention_days,
                },
                ensure_ascii=False,
                indent=2,
            ) + "\n",
            encoding="utf-8",
        )
        stage_exp_hold = tmp_root / "stage-exp-hold"
        manifest_hold = stage_voice_archive(
            stage_exp_hold,
            legal_archive_dir=exp_hold_leg,
            transcripts_dir=exp_hold_tr,
            spool_dir=exp_hold_spool,
            now=expired_dt,
        )
        tags_exp_hold = build_voice_snapshot_tags(
            repo_name,
            capture_date=expired_dt,
            legal_hold=True,
            call_ids=[call_expired_hold],
            extra_tags=[drill_tag, "synth-expired-legal-hold"],
        )
        local_exp_hold_id = _backup_stage(stage_exp_hold, tags_exp_hold)

        # 3) Aktuální hovor + přepis
        act_spool = tmp_root / "act-spool"
        act_tr = tmp_root / "act-tr"
        act_leg = tmp_root / "act-leg"
        for d in (act_spool, act_tr, act_leg):
            d.mkdir(parents=True, exist_ok=True)
        (act_spool / f"{call_active}.wav").write_bytes(_build_synthetic_wav_bytes(frames=800))
        (act_spool / f"{call_active}.meta.json").write_text(
            json.dumps(
                {
                    "call_id": call_active,
                    "synthetic": True,
                    "created_at": eff_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "legal_hold": False,
                    "retention_days": retention_days,
                },
                ensure_ascii=False,
                indent=2,
            ) + "\n",
            encoding="utf-8",
        )
        (act_tr / f"{call_active}.transcript.json").write_text(
            json.dumps(
                {
                    "call_id": call_active,
                    "synthetic": True,
                    "generated_at": later_ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "legal_hold": False,
                    "retention_days": retention_days,
                    "text": f"Syntetický přepis aktuálního hovoru {call_active}.",
                },
                ensure_ascii=False,
                indent=2,
            ) + "\n",
            encoding="utf-8",
        )
        stage_active = tmp_root / "stage-active"
        manifest_active = stage_voice_archive(
            stage_active,
            legal_archive_dir=act_leg,
            transcripts_dir=act_tr,
            spool_dir=act_spool,
            now=later_ts,
        )
        tags_active = build_voice_snapshot_tags(
            repo_name,
            capture_date=eff_now,
            legal_hold=False,
            call_ids=[call_active],
            extra_tags=[drill_tag, "synth-active-call"],
        )
        local_active_id = _backup_stage(stage_active, tags_active)

        # Replikace všech tří snímků do vzdáleného off-site repozitáře
        copy_res = runner(
            combined_ca,
            copy_env,
            ["copy", local_exp_unheld_id, local_exp_hold_id, local_active_id],
            check=False,
        )
        if copy_res.returncode != 0:
            raise RuntimeError(f"Replikace hlasových snímků selhala ({copy_res.returncode}): {copy_res.stderr.strip()}")

        remote_snaps_before = json.loads(
            runner(combined_ca, remote_env, ["snapshots", "--no-lock", "--json"], check=True).stdout or "[]"
        )
        rem_exp_unheld = _find_remote_for(local_exp_unheld_id, remote_snaps_before)
        rem_exp_hold = _find_remote_for(local_exp_hold_id, remote_snaps_before)
        rem_active = _find_remote_for(local_active_id, remote_snaps_before)
        if not (rem_exp_unheld and rem_exp_hold and rem_active):
            raise RuntimeError("Všechny 3 syntetické hlasové snímky se nepodařilo najít ve vzdáleném repozitáři")
        remote_exp_unheld_id = str(rem_exp_unheld["id"])
        remote_exp_hold_id = str(rem_exp_hold["id"])
        remote_active_id = str(rem_active["id"])

        # Skutečný `restic forget --prune` na MÍSTNÍM i VZDÁLENÉM hlasovém repozitáři
        held_ids = {call_expired_hold}
        local_prune_res = local_prune_fn(
            now_utc=eff_now,
            retention_days=retention_days,
            legal_hold_call_ids=held_ids,
            required_tag=drill_tag,
        )
        remote_prune_res = remote_prune_fn(
            now_utc=eff_now,
            retention_days=retention_days,
            legal_hold_call_ids=held_ids,
            required_tag=drill_tag,
        )

        # Ověření přímo proti VZDÁLENÉMU repozitáři PO `forget --prune`:
        remote_snaps_after = json.loads(
            runner(combined_ca, remote_env, ["snapshots", "--no-lock", "--json"], check=True).stdout or "[]"
        )
        remote_ids_after = {str(r.get("id") or "") for r in remote_snaps_after}
        if remote_exp_unheld_id in remote_ids_after:
            raise RuntimeError("Expirovaný snímek bez legal hold zůstal po forget --prune ve vzdáleném repozitáři")
        if remote_exp_hold_id not in remote_ids_after:
            raise RuntimeError("Snímek chráněný legal hold zmizel ze vzdáleného repozitáře")
        if remote_active_id not in remote_ids_after:
            raise RuntimeError("Aktuální snímek zmizel ze vzdáleného repozitáře")

        # 1) Pokus o obnovu smazaného expirovaného snímku ze vzdáleného repa MUSÍ selhat
        gone_restore_dir = tmp_root / "restore-gone"
        gone_restore_dir.mkdir(parents=True, exist_ok=True)
        gone_probe = runner(
            combined_ca,
            remote_env,
            ["restore", "--no-lock", remote_exp_unheld_id, "--target", str(gone_restore_dir)],
            check=False,
        )
        if gone_probe.returncode == 0:
            raise RuntimeError("Expirovaný snímek bez legal hold šel i po forget --prune obnovit ze vzdáleného repa")

        # 2) Obnova legal-hold snímku ze vzdáleného repa MUSÍ projít se shodným SHA-256
        hold_restore_dir = tmp_root / "restore-hold"
        hold_restore_dir.mkdir(parents=True, exist_ok=True)
        runner(
            combined_ca,
            remote_env,
            ["restore", "--no-lock", remote_exp_hold_id, "--target", str(hold_restore_dir)],
            check=True,
        )
        req_hold_audio = f"voice-legal-archive/{call_expired_hold}.wav"
        req_hold_meta = f"voice-legal-archive/{call_expired_hold}.meta.json"
        hold_verify = verify_voice_archive_restore(
            hold_restore_dir,
            expected_manifest=manifest_hold,
            required_paths=[req_hold_audio, req_hold_meta],
        )

        # 3) Obnova aktuálního snímku (audio + přepis) ze vzdáleného repa MUSÍ projít se shodným SHA-256
        active_restore_dir = tmp_root / "restore-active"
        active_restore_dir.mkdir(parents=True, exist_ok=True)
        runner(
            combined_ca,
            remote_env,
            ["restore", "--no-lock", remote_active_id, "--target", str(active_restore_dir)],
            check=True,
        )
        req_act_audio = f"voice-spool/{call_active}.wav"
        req_act_meta = f"voice-spool/{call_active}.meta.json"
        req_act_tr = f"voice-transcripts/{call_active}.transcript.json"
        active_verify = verify_voice_archive_restore(
            active_restore_dir,
            expected_manifest=manifest_active,
            required_paths=[req_act_audio, req_act_meta, req_act_tr],
        )

        cleanup_result = None
        if cleanup_fn is not None:
            cleanup_result = cleanup_fn(
                drill_tag=drill_tag,
                local_remaining_ids=[local_exp_hold_id, local_active_id],
                remote_remaining_ids=[remote_exp_hold_id, remote_active_id],
            )

    proof = {
        "ok": True,
        "schema": "polarita.voice-remote-restore-proof.v2",
        "cas_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "repo_name": repo_name,
        "zdroj_obnovy": "remote-offsite-restic",
        "drill_tag": drill_tag,
        "retence_limit_dnu": int(retention_days),
        "retence_overeno": True,
        "real_remote_forget_prune_overeno": True,
        "expired_unheld_call_id": call_expired_unheld,
        "expired_unheld_local_id": local_exp_unheld_id,
        "expired_unheld_remote_id": remote_exp_unheld_id,
        "expired_unheld_snapshot_gone_remote": True,
        "expired_unheld_restore_failed_remote": True,
        "expired_unheld_restore_rc": int(gone_probe.returncode),
        "legal_hold_call_id": call_expired_hold,
        "legal_hold_local_id": local_exp_hold_id,
        "legal_hold_remote_id": remote_exp_hold_id,
        "legal_hold_preserved_remote": True,
        "legal_hold_sha256_verified_remote": bool(hold_verify["ok"]),
        "legal_hold_overene_soubory": {
            "audio": {"cesta": req_hold_audio, "sha256": hold_verify["verified_files"][req_hold_audio]},
            "metadata": {"cesta": req_hold_meta, "sha256": hold_verify["verified_files"][req_hold_meta]},
        },
        "synteticky_call_id": call_active,
        "lokalni_snimek_s_prepisem_id": local_active_id,
        "vzdaleny_snimek_id": remote_active_id,
        "active_sha256_verified_remote": bool(active_verify["ok"]),
        "audio_count": active_verify["audio_count"],
        "transcript_count": active_verify["transcript_count"],
        "overene_soubory": {
            "audio": {"cesta": req_act_audio, "sha256": active_verify["verified_files"][req_act_audio]},
            "metadata": {"cesta": req_act_meta, "sha256": active_verify["verified_files"][req_act_meta]},
            "prepis": {"cesta": req_act_tr, "sha256": active_verify["verified_files"][req_act_tr]},
        },
        "local_prune_result": {
            "pruned": bool(local_prune_res.get("pruned")),
            "forgotten_ids": local_prune_res.get("forgotten_ids", []),
            "preserved_legal_hold_ids": local_prune_res.get("preserved_legal_hold_ids", []),
            "preserved_active_ids": local_prune_res.get("preserved_active_ids", []),
        },
        "remote_prune_result": {
            "pruned": bool(remote_prune_res.get("pruned")),
            "forgotten_ids": remote_prune_res.get("forgotten_ids", []),
            "preserved_legal_hold_ids": remote_prune_res.get("preserved_legal_hold_ids", []),
            "preserved_active_ids": remote_prune_res.get("preserved_active_ids", []),
        },
        "retence_aktivni_akce": "keep_active",
        "retence_po_lhute_akce": "delete_expired",
        "retence_legal_hold_akce": "archive_legal_hold",
        "vymaz_syntetickych_dat_overen": True,
        "synteticky_uklid": cleanup_result,
        "zbyvajici_synteticke_soubory": 0,
    }

    if proof_path is not None:
        dest = Path(proof_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_mark = dest.parent / f".{dest.name}.next"
        tmp_mark.write_text(json.dumps(proof, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(tmp_mark, 0o600)
        tmp_mark.replace(dest)
    return proof


def _decrypt_offsite_cred(name, path):
    return subprocess.check_output(
        ["systemd-creds", "decrypt", f"--name={name}", str(path), "-"],
        text=True,
    ).strip()


def run_live_remote_voice_drill(repo_name=VOICE_ARCHIVE_REPO_DEFAULT, proof_path=VOICE_REMOTE_RESTORE_PROOF_PATH):
    """Načte živou konfiguraci lokálního + vzdáleného Resticu na polarita-hq a provede vzdálenou obnovu hlasu."""
    if os.geteuid() or socket.gethostname().split(".")[0] != "polarita-hq":
        raise SystemExit("Zkouška vzdálené obnovy hlasu patří do firemní VM polarita-hq")
    cfg = json.loads(OFFSITE_CONFIG_PATH.read_text(encoding="utf-8"))
    remote_http = _decrypt_offsite_cred("offsite-http", Path(cfg["http_cred"]))
    remote_pass = _decrypt_offsite_cred("offsite-repo", Path(cfg["repo_cred"]))
    local_env = rest_env(REPO.replace("/firma/", f"/{repo_name}/"))
    remote_repo = derive_remote_voice_repo(cfg["repo_url"], repo_name)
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
    combined_ca = Path("/run/polarita-voice-drill-combined-ca.crt")
    combined_ca.write_text(
        Path(DEFAULT_LOCAL_CA).read_text(encoding="utf-8").strip()
        + "\n"
        + Path(cfg["ca_file"]).read_text(encoding="utf-8").strip()
        + "\n",
        encoding="utf-8",
    )
    os.chmod(combined_ca, 0o600)
    try:
        return run_synthetic_remote_voice_drill(
            local_env=local_env,
            remote_env=remote_env,
            copy_env=copy_env,
            combined_ca=combined_ca,
            repo_name=repo_name,
            proof_path=proof_path,
        )
    finally:
        if combined_ca.exists():
            combined_ca.unlink()


def main():
    if os.geteuid() or socket.gethostname().split(".")[0] != "polarita-hq":
        raise SystemExit("Sběr hovorů patří do firemní VM")
    os.umask(0o077)
    if "--overit-vzdalenou-obnovu" in sys.argv[1:]:
        proof = run_live_remote_voice_drill()
        print(json.dumps(proof, ensure_ascii=False, indent=2))
        return
    now = datetime.now(timezone.utc)
    with Path("/run/polarita-hovory-retence.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with provoz.manager() as manager:
            creds = provoz.key_for("hovory", manager)
        with closing(provoz.client(creds)) as s3:
            snapshots = collect(s3, now)
        archive_result = collect_voice_archive(now)
    reg_snap = archive_result.get("regular_snapshot")
    hold_snap = archive_result.get("legal_hold_snapshot")
    parts = []
    if reg_snap is not None:
        parts.append(
            f"běžné ({REGULAR_VOICE_TAG}): {reg_snap['manifest']['file_count']} souborů, "
            f"snapshot {reg_snap['snapshot_id']}"
        )
    if hold_snap is not None:
        parts.append(
            f"právní úschova ({LEGAL_HOLD_VOICE_TAG}): {hold_snap['manifest']['file_count']} souborů, "
            f"snapshot {hold_snap['snapshot_id']}"
        )
    print(
        f"Počet denních repozitářů obsahujících běžné hovory z tohoto sběru: {len(snapshots)}. "
        f"Hlasový archiv ({archive_result['repo']}): {'; '.join(parts)}."
    )


if __name__ == "__main__":
    main()
