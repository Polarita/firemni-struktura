#!/usr/bin/env python3
"""Retenční cyklus hlasových záznamů a FECT 3D výpisů (90 dnů / LEGAL_HOLD) pro krok M-04.

Prochází `/srv/polarita/data/voice-spool` a `/srv/polarita/data/voice-transcripts`:
- Hovory označené `legal_hold: true` atomicky zkopíruje do
  `/srv/polarita/data/voice-legal-archive/<rok>/<call_id>/`, nastaví `chmod 0444`,
  spočítá `SHA256SUMS` a zapíše manifest pro `Garage` / `Restic` offsite zálohu.
- Běžné provozní hovory (bez `legal_hold`) starší než `90` dnů (konfigurovatelné
  `--retention-days 90`) odstraní (při `--dry-run` jen vypíše JSON report).
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any

DEFAULT_SPOOL_DIR = Path(os.environ.get("POLARITA_VOICE_SPOOL", "/srv/polarita/data/voice-spool"))
DEFAULT_TRANSCRIPTS_DIR = Path(os.environ.get("POLARITA_VOICE_TRANSCRIPTS", "/srv/polarita/data/voice-transcripts"))
DEFAULT_LEGAL_ARCHIVE_DIR = Path(
    os.environ.get("POLARITA_VOICE_LEGAL_ARCHIVE", "/srv/polarita/data/voice-legal-archive")
)
DEFAULT_GARAGE_BUCKET = os.environ.get("POLARITA_GARAGE_LEGAL_BUCKET", "polarita-voice-legal-archive")


def _to_epoch_ts(value: Any) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        dt = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
        return dt.timestamp()
    if isinstance(value, str):
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    raise ValueError(f"Nepodporovaný časový údaj: {value!r}")


def _extract_record_ts(rec: dict[str, Any], fallback_ts: float) -> float:
    for key in ("created_at", "generated_at", "timestamp", "mtime", "ts"):
        val = rec.get(key)
        if val is not None:
            try:
                return _to_epoch_ts(val)
            except ValueError:
                pass
    return fallback_ts


def _extract_legal_hold_explicit(rec: dict[str, Any]) -> tuple[bool, bool | None]:
    """Vrátí `(has_explicit_bool, value)` pro příznak `legal_hold` (nikdy nedomýšlí False z chybějících dat)."""
    found_bools: list[bool] = []
    if "legal_hold" in rec and isinstance(rec["legal_hold"], bool):
        found_bools.append(rec["legal_hold"])
    c_sec = rec.get("C")
    if isinstance(c_sec, dict) and "legal_hold" in c_sec and isinstance(c_sec["legal_hold"], bool):
        found_bools.append(c_sec["legal_hold"])
    if not found_bools:
        return False, None
    return True, any(found_bools)


def _extract_legal_hold(rec: dict[str, Any]) -> bool:
    has_explicit, val = _extract_legal_hold_explicit(rec)
    if has_explicit and val is not None:
        return val
    # Fail-closed: neznámý stav legal_hold nikdy nepovažujeme za bezpečný ke smazání.
    return True


def plan_retention_actions(
    records: list[dict[str, Any]],
    now_ts: float | int | datetime,
    retention_days: int | float = 90,
) -> dict[str, Any]:
    """Čistě testovatelná plánovací funkce retenčního cyklu (90 dnů / LEGAL_HOLD / fail-closed při vadných metadatech)."""
    if retention_days < 0:
        raise ValueError("Parametr retention_days nesmí být záporný.")

    now_epoch = _to_epoch_ts(now_ts)
    retention_sec = float(retention_days) * 86400.0
    cutoff_ts = now_epoch - retention_sec

    actions: list[dict[str, Any]] = []
    alerts: list[dict[str, Any]] = []
    counts = {
        "total": 0,
        "archive_legal_hold": 0,
        "keep_legal_hold": 0,
        "hold_metadata_error": 0,
        "delete_expired": 0,
        "keep_active": 0,
    }

    for rec in records:
        if not isinstance(rec, dict):
            continue
        call_id = str(rec.get("call_id") or "").strip()
        if not call_id:
            continue

        counts["total"] += 1
        rec_ts = _extract_record_ts(rec, now_epoch)
        age_sec = max(0.0, now_epoch - rec_ts)
        age_days = round(age_sec / 86400.0, 2)
        has_explicit_lh, explicit_lh = _extract_legal_hold_explicit(rec)
        metadata_error = str(rec.get("metadata_error") or "").strip() or None
        metadata_ok_flag = rec.get("metadata_ok")
        is_metadata_unverified = (
            bool(metadata_error)
            or (metadata_ok_flag is False)
            or (not has_explicit_lh)
        )
        metadata_ok = not is_metadata_unverified
        legal_hold = bool(explicit_lh) if has_explicit_lh else True

        archived = bool(rec.get("archived", False))
        year_val = rec.get("year")
        if year_val is None:
            year_val = datetime.fromtimestamp(rec_ts, tz=timezone.utc).year
        files = [str(p) for p in (rec.get("files") or [])]

        if is_metadata_unverified:
            action_name = "hold_metadata_error"
            err_detail = metadata_error or "chybějící nebo neúplná metadata (nelze ověřit legal_hold)"
            reason = f"FAIL-CLOSED zadrženo: {err_detail}"
            alerts.append(
                {
                    "severity": "critical",
                    "code": "METADATA_UNREADABLE_HOLD",
                    "call_id": call_id,
                    "age_days": age_days,
                    "reason": reason,
                    "metadata_error": err_detail,
                    "files": files,
                }
            )
        elif legal_hold:
            if not archived:
                action_name = "archive_legal_hold"
                reason = "legal_hold=true: vyžaduje neměnnou archivaci (chmod 0444 + SHA256SUMS)"
            else:
                action_name = "keep_legal_hold"
                reason = "legal_hold=true: již archivováno v neměnném archivu"
        elif age_sec > retention_sec:
            action_name = "delete_expired"
            reason = f"stáří {age_days} d > limit {retention_days} d bez legal_hold"
        else:
            action_name = "keep_active"
            reason = f"stáří {age_days} d <= limit {retention_days} d"

        counts[action_name] += 1
        actions.append(
            {
                "call_id": call_id,
                "action": action_name,
                "legal_hold": legal_hold,
                "metadata_ok": metadata_ok,
                "metadata_error": metadata_error if is_metadata_unverified else None,
                "archived": archived,
                "age_days": age_days,
                "created_ts": rec_ts,
                "year": int(year_val),
                "case_id": rec.get("case_id"),
                "category": rec.get("category"),
                "reason": reason,
                "files": files,
            }
        )

    return {
        "now_ts": now_epoch,
        "retention_days": retention_days,
        "cutoff_ts": cutoff_ts,
        "summary": counts,
        "alerts": alerts,
        "actions": actions,
    }


def _call_id_from_spool_file(name: str) -> str:
    for suffix in ("-in.wav", "-out.wav", ".in.wav", ".out.wav", ".fect3d.json", ".transcript.json", ".meta.json", ".wav", ".json"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return Path(name).stem


def collect_call_records(
    spool_dir: Path,
    transcripts_dir: Path,
    legal_archive_dir: Path,
) -> list[dict[str, Any]]:
    """Posbírá záznamy hovorů ze `voice-spool` a `voice-transcripts`."""
    by_call: dict[str, dict[str, Any]] = {}

    def ensure_entry(cid: str) -> dict[str, Any]:
        if cid not in by_call:
            by_call[cid] = {
                "call_id": cid,
                "legal_hold": None,
                "metadata_ok": False,
                "metadata_error": None,
                "metadata_errors": [],
                "case_id": None,
                "category": None,
                "created_at": None,
                "mtime": None,
                "files": [],
                "fect3d_path": None,
                "archived": False,
            }
        return by_call[cid]

    for directory in (spool_dir, transcripts_dir):
        if not directory.is_dir():
            continue
        for path in sorted(directory.iterdir()):
            if not path.is_file() or path.name.startswith("."):
                continue
            cid = _call_id_from_spool_file(path.name)
            entry = ensure_entry(cid)
            entry["files"].append(str(path))
            mtime = path.stat().st_mtime
            if entry["mtime"] is None or mtime < entry["mtime"]:
                entry["mtime"] = mtime

            is_meta_candidate = (
                path.name.endswith((".fect3d.json", ".meta.json"))
                or (path.name.endswith(".json") and directory == transcripts_dir)
            )
            if is_meta_candidate:
                try:
                    raw_text = path.read_text(encoding="utf-8")
                    data = json.loads(raw_text)
                except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                    entry["metadata_errors"].append(f"Nečitelná/poškozená metadata {path.name}: {exc}")
                    continue
                if not isinstance(data, dict):
                    entry["metadata_errors"].append(
                        f"Neplatný kořenový typ metadat {path.name}: očekáván JSON objekt"
                    )
                    continue
                has_explicit_lh, lh_val = _extract_legal_hold_explicit(data)
                if not has_explicit_lh:
                    entry["metadata_errors"].append(
                        f"Neúplná metadata {path.name}: chybí explicitní booleovský příznak legal_hold"
                    )
                    continue
                entry["fect3d_path"] = str(path)
                c_sec = data.get("C") if isinstance(data.get("C"), dict) else {}
                f_sec = data.get("F") if isinstance(data.get("F"), dict) else {}
                prev_lh = entry["legal_hold"]
                entry["legal_hold"] = bool(prev_lh) or bool(lh_val) if prev_lh is not None else bool(lh_val)
                entry["metadata_ok"] = True
                entry["case_id"] = f_sec.get("case_id") or data.get("case_id") or entry["case_id"]
                entry["category"] = f_sec.get("category") or data.get("category") or entry["category"]
                if data.get("generated_at"):
                    entry["created_at"] = data["generated_at"]

    records: list[dict[str, Any]] = []
    for cid in sorted(by_call):
        entry = by_call[cid]
        if entry["metadata_errors"]:
            entry["metadata_ok"] = False
            entry["metadata_error"] = "; ".join(entry["metadata_errors"])
            entry["legal_hold"] = None
        elif not entry["metadata_ok"] or not isinstance(entry["legal_hold"], bool):
            entry["metadata_ok"] = False
            entry["metadata_error"] = "Chybí ověřitelný soubor metadat hovoru (nelze potvrdit legal_hold=false)"
            entry["legal_hold"] = None
        ref_ts = _extract_record_ts(entry, float(entry["mtime"] or 0.0))
        year = datetime.fromtimestamp(ref_ts, tz=timezone.utc).year
        entry["year"] = year
        arch_dir = legal_archive_dir / str(year) / cid
        entry["archived"] = (arch_dir / "SHA256SUMS").is_file() and (arch_dir / "manifest.json").is_file()
        records.append(entry)
    return records


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _atomic_copy_readonly(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        # Neměnnou archivní kopii nikdy nepřepisujeme.
        return
    tmp = dest.parent / f".{dest.name}.tmp.{os.getpid()}"
    try:
        shutil.copyfile(src, tmp)
        with tmp.open("rb") as fh:
            os.fsync(fh.fileno())
        os.replace(tmp, dest)
        os.chmod(dest, 0o444)
    finally:
        if tmp.exists():
            tmp.unlink()


def _atomic_write_readonly(dest: Path, content: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        return
    tmp = dest.parent / f".{dest.name}.tmp.{os.getpid()}"
    try:
        tmp.write_text(content, encoding="utf-8")
        with tmp.open("rb") as fh:
            os.fsync(fh.fileno())
        os.replace(tmp, dest)
        os.chmod(dest, 0o444)
    finally:
        if tmp.exists():
            tmp.unlink()


def _atomic_write_json(dest: Path, payload: Any) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".{dest.name}.tmp.{os.getpid()}"
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            tmp.unlink()


def archive_legal_hold_call(
    action_item: dict[str, Any],
    legal_archive_dir: Path,
    *,
    garage_bucket: str = DEFAULT_GARAGE_BUCKET,
) -> dict[str, Any]:
    """Atomicky uloží hovor s `legal_hold: true` do neměnného archivu (`chmod 0444` + `SHA256SUMS`)."""
    call_id = action_item["call_id"]
    year = str(action_item["year"])
    dest_dir = legal_archive_dir / year / call_id
    dest_dir.mkdir(parents=True, exist_ok=True)

    archived_files: list[str] = []
    for raw_src in sorted(set(action_item.get("files") or [])):
        src = Path(raw_src)
        if not src.is_file():
            continue
        dest = dest_dir / src.name
        _atomic_copy_readonly(src, dest)
        archived_files.append(src.name)

    sha_lines: list[str] = []
    sha_map: dict[str, str] = {}
    for fname in sorted(archived_files):
        fpath = dest_dir / fname
        digest = _sha256_file(fpath)
        sha_map[fname] = digest
        sha_lines.append(f"{digest}  {fname}")

    sha_path = dest_dir / "SHA256SUMS"
    _atomic_write_readonly(sha_path, "\n".join(sha_lines) + ("\n" if sha_lines else ""))

    manifest = {
        "schema": "polarita.voice-legal-archive.v1",
        "call_id": call_id,
        "year": int(year),
        "case_id": action_item.get("case_id"),
        "category": action_item.get("category"),
        "legal_hold": True,
        "immutable_mode": "0444",
        "archived_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "archive_dir": str(dest_dir),
        "offsite_targets": {
            "garage_bucket": garage_bucket,
            "garage_prefix": f"{year}/{call_id}/",
            "restic_path": str(dest_dir),
        },
        "sha256sums_sha256": _sha256_file(sha_path),
        "files": sha_map,
    }
    manifest_path = dest_dir / "manifest.json"
    _atomic_write_readonly(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")

    return manifest


def write_offsite_index_manifest(
    legal_archive_dir: Path,
    *,
    garage_bucket: str = DEFAULT_GARAGE_BUCKET,
) -> Path | None:
    """Zapíše souhrnný manifest všech `LEGAL_HOLD` složek pro Garage / Restic offsite zálohu."""
    if not legal_archive_dir.is_dir():
        return None
    entries: list[dict[str, Any]] = []
    for manifest_file in sorted(legal_archive_dir.glob("*/*/manifest.json")):
        try:
            entries.append(json.loads(manifest_file.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            continue

    index_payload = {
        "schema": "polarita.voice-legal-offsite-index.v1",
        "updated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "garage_bucket": garage_bucket,
        "restic_include_path": str(legal_archive_dir),
        "entries_count": len(entries),
        "entries": entries,
    }
    index_path = legal_archive_dir / "restic-garage-manifest.json"
    _atomic_write_json(index_path, index_payload)
    return index_path


def run_retention(
    *,
    spool_dir: Path = DEFAULT_SPOOL_DIR,
    transcripts_dir: Path = DEFAULT_TRANSCRIPTS_DIR,
    legal_archive_dir: Path = DEFAULT_LEGAL_ARCHIVE_DIR,
    retention_days: int | float = 90,
    dry_run: bool = False,
    now_ts: float | None = None,
    garage_bucket: str = DEFAULT_GARAGE_BUCKET,
) -> dict[str, Any]:
    """Provede retenční cyklus a vrátí JSON report."""
    now = datetime.now(timezone.utc).timestamp() if now_ts is None else now_ts
    records = collect_call_records(spool_dir, transcripts_dir, legal_archive_dir)
    plan = plan_retention_actions(records, now_ts=now, retention_days=retention_days)

    archived_manifests: list[dict[str, Any]] = []
    deleted_files: list[str] = []
    index_manifest: str | None = None

    if not dry_run:
        for item in plan["actions"]:
            if item["action"] == "archive_legal_hold":
                manifest = archive_legal_hold_call(
                    item,
                    legal_archive_dir,
                    garage_bucket=garage_bucket,
                )
                archived_manifests.append(manifest)
            elif item["action"] == "delete_expired":
                # Obrana do hloubky: nikdy nemažeme bez ověřených metadat a explicitního legal_hold=False.
                if item.get("legal_hold") is not False or item.get("metadata_ok") is not True or item.get("metadata_error"):
                    continue
                for raw_path in item["files"]:
                    fpath = Path(raw_path)
                    if fpath.is_file():
                        fpath.unlink()
                        deleted_files.append(str(fpath))

        if archived_manifests or legal_archive_dir.is_dir():
            idx = write_offsite_index_manifest(legal_archive_dir, garage_bucket=garage_bucket)
            if idx is not None:
                index_manifest = str(idx)

    alerts = list(plan.get("alerts") or [])
    return {
        "dry_run": dry_run,
        "spool_dir": str(spool_dir),
        "transcripts_dir": str(transcripts_dir),
        "legal_archive_dir": str(legal_archive_dir),
        "plan": plan,
        "alerts": alerts,
        "hold_errors_count": len(alerts),
        "executed": {
            "archived_count": len(archived_manifests),
            "held_metadata_error_count": len(alerts),
            "deleted_files_count": len(deleted_files),
            "deleted_files": deleted_files,
            "offsite_index_manifest": index_manifest,
        },
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Retenční cyklus hlasových nahrávek Polarita (90 dnů / LEGAL_HOLD)."
    )
    parser.add_argument("--spool-dir", type=Path, default=DEFAULT_SPOOL_DIR, help="Adresář voice-spool.")
    parser.add_argument(
        "--transcripts-dir", type=Path, default=DEFAULT_TRANSCRIPTS_DIR, help="Adresář FECT 3D přepisů."
    )
    parser.add_argument(
        "--legal-archive-dir",
        type=Path,
        default=DEFAULT_LEGAL_ARCHIVE_DIR,
        help="Cílový neměnný archiv pro LEGAL_HOLD.",
    )
    parser.add_argument("--retention-days", type=float, default=90.0, help="Retence běžných hovorů ve dnech (90).")
    parser.add_argument("--garage-bucket", default=DEFAULT_GARAGE_BUCKET, help="Název Garage bucketu pro manifest.")
    parser.add_argument("--dry-run", action="store_true", help="Nevytváří archiv ani nemaže soubory; jen JSON report.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    report = run_retention(
        spool_dir=args.spool_dir,
        transcripts_dir=args.transcripts_dir,
        legal_archive_dir=args.legal_archive_dir,
        retention_days=args.retention_days,
        dry_run=args.dry_run,
        garage_bucket=args.garage_bucket,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if report.get("hold_errors_count", 0) > 0:
        print(
            f"VAROVÁNÍ: {report['hold_errors_count']} hovorů zadrženo FAIL-CLOSED kvůli nečitelným/neúplným metadatům.",
            file=sys.stderr,
        )
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
