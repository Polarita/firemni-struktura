"""Oddělené zálohy provozního zvuku, přepisů a zadrženého hlasového archivu (SHA-256 manifest)."""
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
from tempfile import TemporaryDirectory

from sber import BACKUPS, REPO, ensure_repo, provoz, rest, rest_env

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

_AUDIO_SUFFIXES = frozenset({".wav", ".flac", ".ogg", ".mp3", ".opus", ".gsm", ".pcm"})
_TRANSCRIPT_SUFFIXES = frozenset({".json", ".txt", ".srt", ".vtt", ".md"})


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
):
    """Připraví kopii všech tří aktivních hlasových adresářů a deterministický SHA-256 manifest."""
    stage_path = Path(stage_root)
    stage_path.mkdir(parents=True, exist_ok=True)
    sources = voice_archive_sources(
        legal_archive_dir=legal_archive_dir,
        transcripts_dir=transcripts_dir,
        spool_dir=spool_dir,
    )
    generated_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)

    files_map = {}
    sha_lines = []
    counts_by_area = {}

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
                }
                sha_lines.append(f"{digest}  {rel_posix}")
                area_count += 1
        counts_by_area[area] = area_count

    sorted_files = dict(sorted(files_map.items()))
    manifest = {
        "schema": "polarita.voice-archive-backup.v1",
        "generated_at_utc": generated_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sources": {area: str(sources[area]) for area in sorted(sources)},
        "counts_by_area": counts_by_area,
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


def collect_voice_archive(
    now=None,
    *,
    legal_archive_dir=None,
    transcripts_dir=None,
    spool_dir=None,
    repo_name=VOICE_ARCHIVE_REPO_DEFAULT,
    backup_dir=None,
    rest_env_fn=rest_env,
    ensure_repo_fn=ensure_repo,
    rest_fn=rest,
):
    """Zazálohuje všechny tři aktivní hlasové adresáře do Restic repozitáře s SHA-256 manifestem."""
    if repo_name != VOICE_ARCHIVE_REPO_DEFAULT and not re.fullmatch(
        r"zkouska-hovory-archiv-[a-f0-9]{24}", repo_name
    ):
        raise ValueError("Neplatný název repozitáře hlasového archivu")
    base_dir = Path(backup_dir) if backup_dir is not None else BACKUPS
    with TemporaryDirectory(dir=base_dir) as tmp:
        folder = Path(tmp)
        manifest = stage_voice_archive(
            folder,
            legal_archive_dir=legal_archive_dir,
            transcripts_dir=transcripts_dir,
            spool_dir=spool_dir,
            now=now,
        )
        env = rest_env_fn(REPO.replace("/firma/", "/" + repo_name + "/"))
        ensure_repo_fn(env)
        result = rest_fn(
            env,
            "backup",
            "--host",
            "polarita-hq",
            "--tag",
            repo_name,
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
    return {
        "repo": repo_name,
        "snapshot_id": snapshot_id,
        "manifest": manifest,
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


def main():
    if os.geteuid() or socket.gethostname().split(".")[0] != "polarita-hq":
        raise SystemExit("Sběr hovorů patří do firemní VM")
    os.umask(0o077)
    now = datetime.now(timezone.utc)
    with Path("/run/polarita-hovory-retence.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with provoz.manager() as manager:
            creds = provoz.key_for("hovory", manager)
        with closing(provoz.client(creds)) as s3:
            snapshots = collect(s3, now)
        archive_result = collect_voice_archive(now)
    print(
        f"Počet denních repozitářů obsahujících běžné hovory z tohoto sběru: {len(snapshots)}. "
        f"Hlasový archiv ({archive_result['repo']}): {archive_result['manifest']['file_count']} souborů, "
        f"snapshot {archive_result['snapshot_id']}."
    )


if __name__ == "__main__":
    main()
