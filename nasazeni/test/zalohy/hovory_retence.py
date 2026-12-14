"""Retence hlasových záloh: denní repozitáře i skutečný `restic forget --prune` s podporou legal hold."""
from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys

STORE = Path("/var/lib/restic-test/data/polarita-test")
DEFAULT_RETENTION_DAYS = 90
LEGAL_HOLD_TAG = "legal-hold"
LEGAL_HOLD_VOICE_TAG = "hovory-legal-hold"
REGULAR_VOICE_TAG = "hovory-bezne"
_DATE_TAG_RE = re.compile(r"^hovor-datum-(\d{4}-\d{2}-\d{2})$")
_CALL_ID_TAG_RE = re.compile(r"^hovor-id-([A-Za-z0-9._-]+)$")


def _parse_utc_iso(raw_ts):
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


def load_legal_hold_ids(legal_hold_path):
    """Načte množinu call_id chráněných právní blokací výmazu (legal hold)."""
    if not legal_hold_path:
        return set()
    path = Path(legal_hold_path)
    if not path.is_file():
        return set()
    data = json.loads(path.read_text(encoding="utf-8"))
    held = set()
    if isinstance(data, dict):
        calls = data.get("calls")
        if isinstance(calls, dict):
            for cid, entry in calls.items():
                if isinstance(entry, dict) and entry.get("legal_hold") is True:
                    held.add(str(cid).strip())
                elif entry is True:
                    held.add(str(cid).strip())
        elif isinstance(data.get("legal_hold_ids"), list):
            for cid in data["legal_hold_ids"]:
                if str(cid).strip():
                    held.add(str(cid).strip())
    elif isinstance(data, list):
        for cid in data:
            if str(cid).strip():
                held.add(str(cid).strip())
    return held


def extract_snapshot_retention_info(snapshot, *, legal_hold_call_ids=None):
    """Vyhodnotí datum pořízení a příznak legal hold jednoho Restic snímku z jeho tagů a času."""
    tags = [str(t).strip() for t in (snapshot.get("tags") or []) if str(t).strip()]
    tag_set = set(tags)
    call_ids = set()
    tagged_date = None
    for tag in tags:
        dm = _DATE_TAG_RE.fullmatch(tag)
        if dm:
            parsed_d = date.fromisoformat(dm.group(1))
            tagged_date = datetime(parsed_d.year, parsed_d.month, parsed_d.day, tzinfo=timezone.utc)
        cm = _CALL_ID_TAG_RE.fullmatch(tag)
        if cm:
            call_ids.add(cm.group(1))

    held_registry = set(legal_hold_call_ids or ())
    has_hold_tag = (LEGAL_HOLD_TAG in tag_set) or (LEGAL_HOLD_VOICE_TAG in tag_set)
    has_hold_reg = bool(call_ids & held_registry)
    legal_hold = has_hold_tag or has_hold_reg

    effective_dt = tagged_date or _parse_utc_iso(snapshot.get("time"))
    return {
        "id": str(snapshot.get("id") or "").strip(),
        "tags": tags,
        "call_ids": sorted(call_ids),
        "legal_hold": legal_hold,
        "legal_hold_source": (
            "tag+registry" if (has_hold_tag and has_hold_reg)
            else "tag" if has_hold_tag
            else "registry" if has_hold_reg
            else ""
        ),
        "effective_dt": effective_dt,
    }


def select_expired_voice_snapshots(
    snapshots,
    *,
    now_utc,
    retention_days=DEFAULT_RETENTION_DAYS,
    legal_hold_call_ids=None,
    required_tag=None,
):
    """Rozdělí hlasové Restic snímky na expirované bez blokace (ke smazání), blokované legal hold a aktivní."""
    eff_now = _parse_utc_iso(now_utc)
    if eff_now is None:
        raise ValueError("Chybí platný čas now_utc pro vyhodnocení retence")
    req_tag = str(required_tag or "").strip()

    expired_unheld_ids = []
    preserved_legal_hold_ids = []
    preserved_active_ids = []
    skipped_unfiltered_ids = []
    details = []

    for snap in snapshots:
        if not isinstance(snap, dict):
            continue
        info = extract_snapshot_retention_info(snap, legal_hold_call_ids=legal_hold_call_ids)
        snap_id = info["id"]
        if not snap_id:
            continue
        if req_tag and req_tag not in info["tags"]:
            skipped_unfiltered_ids.append(snap_id)
            continue

        if info["legal_hold"]:
            preserved_legal_hold_ids.append(snap_id)
            details.append({
                "id": snap_id,
                "decision": "preserve_legal_hold",
                "legal_hold": True,
                "legal_hold_source": info["legal_hold_source"],
                "tags": info["tags"],
            })
            continue

        eff_dt = info["effective_dt"]
        if eff_dt is None:
            # Fail-closed: snímek bez určitelného data nikdy automaticky nemažeme.
            preserved_active_ids.append(snap_id)
            details.append({
                "id": snap_id,
                "decision": "preserve_unknown_date",
                "legal_hold": False,
                "tags": info["tags"],
            })
            continue

        age_days = (eff_now - eff_dt).total_seconds() / 86400.0
        if age_days > float(retention_days):
            expired_unheld_ids.append(snap_id)
            details.append({
                "id": snap_id,
                "decision": "forget_expired",
                "legal_hold": False,
                "age_days": round(age_days, 2),
                "tags": info["tags"],
            })
        else:
            preserved_active_ids.append(snap_id)
            details.append({
                "id": snap_id,
                "decision": "preserve_active",
                "legal_hold": False,
                "age_days": round(age_days, 2),
                "tags": info["tags"],
            })

    return {
        "expired_unheld_ids": expired_unheld_ids,
        "preserved_legal_hold_ids": preserved_legal_hold_ids,
        "preserved_active_ids": preserved_active_ids,
        "skipped_unfiltered_ids": skipped_unfiltered_ids,
        "details": details,
    }


def _find_restic_bin(explicit=None):
    if explicit:
        return explicit
    for candidate in ("/usr/local/bin/restic", "/usr/bin/restic", "restic"):
        found = shutil.which(candidate)
        if found:
            return found
    return "restic"


def prune_voice_restic_repo(
    repo_path=None,
    *,
    env=None,
    ca_file=None,
    now_utc=None,
    retention_days=DEFAULT_RETENTION_DAYS,
    legal_hold_call_ids=None,
    required_tag=None,
    dry_run=False,
    restic_bin=None,
    restic_runner=None,
):
    """Provede skutečný `restic forget --prune` nad expirovanými snímky bez legal hold a ověří stav po výmazu."""
    eff_now = _parse_utc_iso(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    run_env = dict(os.environ if env is None else env)
    if repo_path is not None:
        run_env["RESTIC_REPOSITORY"] = str(repo_path)

    binary = _find_restic_bin(restic_bin)

    def _default_runner(args, check=True):
        cmd = [binary, "--no-cache"]
        if ca_file:
            cmd.extend(["--cacert", str(ca_file)])
        cmd.extend(args)
        return subprocess.run(cmd, env=run_env, text=True, capture_output=True, check=check)

    runner = restic_runner or _default_runner

    snaps_before_res = runner(["snapshots", "--no-lock", "--json"], check=True)
    snaps_before = json.loads(snaps_before_res.stdout or "[]")
    selection = select_expired_voice_snapshots(
        snaps_before,
        now_utc=eff_now,
        retention_days=retention_days,
        legal_hold_call_ids=legal_hold_call_ids,
        required_tag=required_tag,
    )

    to_forget = selection["expired_unheld_ids"]
    pruned = False
    forget_stdout = ""
    if to_forget and not dry_run:
        forget_res = runner(["forget", "--prune", *to_forget], check=True)
        forget_stdout = (forget_res.stdout or "").strip()
        pruned = True

    snaps_after_res = runner(["snapshots", "--no-lock", "--json"], check=True)
    snaps_after = json.loads(snaps_after_res.stdout or "[]")
    after_ids = {str(s.get("id") or "").strip() for s in snaps_after if isinstance(s, dict)}

    if dry_run:
        verified_gone = False
    else:
        still_present = [sid for sid in to_forget if sid in after_ids]
        if still_present:
            raise RuntimeError(f"Expirované snímky zůstaly po forget --prune v repozitáři: {still_present}")
        verified_gone = True

    missing_hold = [sid for sid in selection["preserved_legal_hold_ids"] if sid not in after_ids]
    if missing_hold:
        raise RuntimeError(f"Snímky chráněné legal hold zmizely po retenci: {missing_hold}")
    missing_active = [sid for sid in selection["preserved_active_ids"] if sid not in after_ids]
    if missing_active:
        raise RuntimeError(f"Aktivní snímky ve lhůtě zmizely po retenci: {missing_active}")

    return {
        "ok": True,
        "repo": run_env.get("RESTIC_REPOSITORY", ""),
        "cas_utc": eff_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "retention_days": int(retention_days),
        "required_tag": str(required_tag or ""),
        "dry_run": bool(dry_run),
        "pruned": pruned,
        "verified_gone": verified_gone,
        "verified_preserved": True,
        "forgotten_ids": to_forget,
        "preserved_legal_hold_ids": selection["preserved_legal_hold_ids"],
        "preserved_active_ids": selection["preserved_active_ids"],
        "snapshots_before": len(snaps_before),
        "snapshots_after": len(snaps_after),
        "forget_summary": forget_stdout[:400],
        "details": selection["details"],
    }


def prune(today, probe=None):
    if socket.gethostname().split(".")[0] != "restic-test" or not os.path.ismount("/var/lib/restic-test"):
        raise RuntimeError("Výmaz vyžaduje datový svazek samostatného záložního cíle")
    prefix = "hovory-"
    if probe is not None:
        if not re.fullmatch("[0-9a-f]{24}", probe):
            raise ValueError("Neplatná testovací skupina")
        prefix = "zkouska-hovory-" + probe + "-"
    removed = 0
    for folder in STORE.iterdir():
        name = folder.name.removeprefix(".expirace-")
        if not re.fullmatch(re.escape(prefix) + r"\d{4}-\d{2}-\d{2}", name):
            continue
        captured_day = date.fromisoformat(name[-10:])
        if today < captured_day + timedelta(days=DEFAULT_RETENTION_DAYS):
            continue
        if folder.is_symlink() or not folder.is_dir():
            raise RuntimeError("Neočekávaný typ cesty na místním záložním cíli")
        pending = STORE / (".expirace-" + name)
        if folder != pending:
            folder.rename(pending)
        shutil.rmtree(pending)
        removed += 1
    print("Počet vyřazených denních repozitářů běžných hovorů:", removed)


def _run_restic_cli(argv):
    parser = argparse.ArgumentParser(description="Skutečná retence hlasového Restic repozitáře (forget --prune + legal hold).")
    parser.add_argument("--restic-repo", required=True, help="Cesta nebo URL hlasového Restic repozitáře.")
    parser.add_argument("--retention-days", type=int, default=DEFAULT_RETENTION_DAYS)
    parser.add_argument("--legal-hold-file", default=None)
    parser.add_argument("--tag", default=None, help="Volitelný filtr tagu pro cílenou retenci/zkoušku.")
    parser.add_argument("--now-utc", default=None)
    parser.add_argument("--ca-file", default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    held_ids = load_legal_hold_ids(args.legal_hold_file)
    result = prune_voice_restic_repo(
        args.restic_repo,
        ca_file=args.ca_file,
        now_utc=args.now_utc,
        retention_days=args.retention_days,
        legal_hold_call_ids=held_ids,
        required_tag=args.tag,
        dry_run=args.dry_run,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    if len(sys.argv) == 1:
        prune(datetime.now(timezone.utc).date())
    elif len(sys.argv) == 4 and sys.argv[1] == "--zkouska":
        prune(date.fromisoformat(sys.argv[3]), sys.argv[2])
    elif "--restic-repo" in sys.argv[1:]:
        _run_restic_cli(sys.argv[1:])
    else:
        raise SystemExit("Neplatné argumenty retence")
