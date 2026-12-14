"""Restic otevře přes ověřené TLS vlastní snapshot a obnoví obsah přímo do instance bez síťové karty."""
from contextlib import ExitStack, closing
from datetime import datetime, timezone
import time
import base64
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import sqlite3
import subprocess
import sys

from sber import CA,WORK,TEST,pg,provoz,rest,rest_env
import hashlib
from tempfile import TemporaryDirectory

_SNAP_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
RTO_TARGET_SECONDS = 3600
RPO_TARGET_SECONDS = 900
INCUS_INIT_TIMEOUT_SECONDS = 600
INCUS_START_TIMEOUT_SECONDS = 300
OFFSITE_CONFIG_PATH = Path("/etc/polarita/restic-offsite/config.json")
REMOTE_VERIFY_PROOF_PATH = WORK / "posledni-vzdalena-obnova-overeni.json"


_UNSET = object()


def evaluate_dr_slos(
    rto_s,
    rpo_s,
    *,
    offsite_rpo_s=_UNSET,
    offsite_rpo_ok=None,
    vzdaleny_zdroj_overen=None,
    require_offsite=None,
    rto_target_s=RTO_TARGET_SECONDS,
    rpo_target_s=RPO_TARGET_SECONDS,
):
    """Vyhodnotí odděleně lokální (lokalni_rto_rpo_ok) a vzdálenou obnovu (vzdalena_rto_rpo_ok) vůči limitům (<= 60 min / <= 15 min)."""
    rto_val = round(float(rto_s), 3)
    rpo_val = round(float(rpo_s), 3)
    rto_ok = 0.0 <= rto_val <= float(rto_target_s)
    rpo_ok = 0.0 <= rpo_val <= float(rpo_target_s)
    local_ok = rto_ok and rpo_ok

    offsite_context_given = (
        offsite_rpo_s is not _UNSET
        or offsite_rpo_ok is not None
        or vzdaleny_zdroj_overen is not None
    )
    enforce_offsite = (
        bool(require_offsite) if require_offsite is not None else offsite_context_given
    )

    if offsite_rpo_s is _UNSET or offsite_rpo_s is None:
        offsite_val = None
        eff_offsite_ok = False
    else:
        offsite_val = round(float(offsite_rpo_s), 3)
        eff_offsite_ok = 0.0 <= offsite_val <= float(rpo_target_s)
    if offsite_rpo_ok is not None:
        eff_offsite_ok = bool(eff_offsite_ok and bool(offsite_rpo_ok))

    if vzdaleny_zdroj_overen is not None:
        eff_remote_verified = bool(vzdaleny_zdroj_overen)
    else:
        eff_remote_verified = offsite_val is not None and eff_offsite_ok

    remote_ok = bool(local_ok and eff_offsite_ok and eff_remote_verified)
    overall_ok = remote_ok if enforce_offsite else local_ok

    result = {
        "rto_s": rto_val,
        "rto_cil_s": int(rto_target_s),
        "rto_ok": rto_ok,
        "rpo_s": rpo_val,
        "rpo_vs_snimek_s": rpo_val,
        "rpo_cil_s": int(rpo_target_s),
        "rpo_ok": rpo_ok,
        "lokalni_rto_rpo_ok": local_ok,
        "offsite_rpo_s": offsite_val,
        "offsite_rpo_ok": eff_offsite_ok,
        "vzdaleny_zdroj_overen": eff_remote_verified,
        "vzdalena_rto_rpo_ok": remote_ok,
        "rto_rpo_ok": overall_ok,
    }
    return result


def compute_offsite_rpo(
    reference_utc,
    *,
    wal_receipt_path=WORK / "posledni-offsite-wal.json",
    offsite_receipt_path=WORK / "posledni-offsite-zaloha.json",
    rpo_target_s=RPO_TARGET_SECONDS,
):
    """Spočítá stáří nejčerstvějšího obnovitelného off-site záznamu (WAL nebo snapshot) vůči okamžiku výpadku."""
    ref_dt = parse_utc_iso(reference_utc)
    if ref_dt is None:
        ref_dt = datetime.now(timezone.utc)

    candidates = []
    wal_lag = None
    wal_snap = ""
    wal_path = Path(wal_receipt_path)
    if wal_path.is_file():
        try:
            wdata = json.loads(wal_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            wdata = None
        if isinstance(wdata, dict) and wdata.get("ok") and wdata.get("vzdaleny_wal_overen"):
            wal_dt = parse_utc_iso(wdata.get("flush_utc")) or parse_utc_iso(wdata.get("vzdaleny_snimek_cas_utc"))
            if wal_dt is not None:
                wal_lag = wdata.get("offsite_wal_lag_s")
                wal_snap = str(wdata.get("vzdaleny_snimek_id") or "")
                candidates.append(("offsite_wal_archiv", wal_dt, wal_snap))

    off_path = Path(offsite_receipt_path)
    if off_path.is_file():
        try:
            odata = json.loads(off_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            odata = None
        if isinstance(odata, dict) and odata.get("ok"):
            off_dt = parse_utc_iso(odata.get("posledni_snimek_cas")) or parse_utc_iso(odata.get("cas_utc"))
            if off_dt is not None:
                candidates.append(("offsite_firma_snapshot", off_dt, str(odata.get("posledni_snimek_id") or "")))

    if not candidates:
        return {
            "offsite_rpo_s": None,
            "offsite_rpo_ok": False,
            "offsite_rpo_zdroj": "",
            "offsite_rpo_cas_utc": "",
            "offsite_wal_lag_s": wal_lag,
            "offsite_wal_snimek_id": wal_snap,
            "rpo_cil_s": int(rpo_target_s),
        }

    chosen_src, chosen_dt, chosen_snap = max(candidates, key=lambda row: row[1])
    offsite_rpo_s = round(max(0.0, (ref_dt - chosen_dt).total_seconds()), 3)
    return {
        "offsite_rpo_s": offsite_rpo_s,
        "offsite_rpo_ok": 0.0 <= offsite_rpo_s <= float(rpo_target_s),
        "offsite_rpo_zdroj": chosen_src,
        "offsite_rpo_cas_utc": chosen_dt.isoformat(),
        "offsite_rpo_snimek_id": chosen_snap,
        "offsite_wal_lag_s": wal_lag,
        "offsite_wal_snimek_id": wal_snap,
        "rpo_cil_s": int(rpo_target_s),
    }


def load_remote_offsite_env(cfg_path=OFFSITE_CONFIG_PATH, repo_override=None):
    """Načte přihlašovací údaje vzdáleného off-site Restic repozitáře z TPM systemd-creds."""
    cfg = json.loads(Path(cfg_path).read_text(encoding="utf-8"))
    remote_http = subprocess.check_output(
        ["systemd-creds", "decrypt", "--name=offsite-http", str(cfg["http_cred"]), "-"],
        text=True,
    ).strip()
    remote_pass = subprocess.check_output(
        ["systemd-creds", "decrypt", "--name=offsite-repo", str(cfg["repo_cred"]), "-"],
        text=True,
    ).strip()
    repo_url = repo_override or cfg["repo_url"]
    env = {
        **os.environ,
        "RESTIC_REPOSITORY": repo_url,
        "RESTIC_REST_USERNAME": cfg["username"],
        "RESTIC_REST_PASSWORD": remote_http,
        "RESTIC_PASSWORD": remote_pass,
        "GOMAXPROCS": "2",
        "GOMEMLIMIT": "256MiB",
    }
    return cfg, env


def _sha256_path(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_remote_repo_restore_proof(
    *,
    remote_firma_env,
    remote_ca,
    remote_snap_id=None,
    remote_wal_env=None,
    wal_receipt_path=WORK / "posledni-offsite-wal.json",
    offsite_receipt_path=WORK / "posledni-offsite-zaloha.json",
    proof_path=REMOTE_VERIFY_PROOF_PATH,
    work_dir=None,
    now_utc=None,
    restic_runner=None,
):
    """Provede přímé čtení a obnovu kritických dat z VZDÁLENÉHO off-site repozitáře (firma + wal-archiv)."""
    def _default_runner(ca_file, env, args, check=True):
        cmd = ["restic", "--cacert", str(ca_file), "--no-cache", "-o", "rest.connections=2", *args]
        return subprocess.run(cmd, env=env, text=True, capture_output=True, check=check)

    runner = restic_runner or _default_runner
    eff_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)

    snaps_res = runner(remote_ca, remote_firma_env, ["snapshots", "--no-lock", "--json"], check=True)
    snaps = json.loads(snaps_res.stdout or "[]")
    if not snaps:
        raise RuntimeError("Vzdálený off-site repozitář firma neobsahuje žádný snímek")
    if remote_snap_id:
        chosen = next((s for s in snaps if str(s.get("id") or "") == remote_snap_id), None)
        if chosen is None:
            raise RuntimeError(f"Vzdálený snímek {remote_snap_id} nebyl nalezen na off-site cíli")
    else:
        chosen = sorted(snaps, key=lambda s: str(s.get("time") or ""))[-1]
    snap_id = str(chosen["id"])

    with TemporaryDirectory(prefix="polarita-remote-dr-verify-", dir=work_dir) as tmp:
        target = Path(tmp)
        runner(
            remote_ca,
            remote_firma_env,
            [
                "restore",
                "--no-lock",
                snap_id,
                "--target",
                str(target),
                "--include",
                "/soubory.sha256.json",
                "--include",
                "/muj-profil",
                "--include",
                "/pitr-cil.txt",
                "--include",
                "/postgres.sha256",
            ],
            check=True,
        )
        sums_file = target / "soubory.sha256.json"
        if not sums_file.is_file():
            raise RuntimeError("Ve vzdáleně obnoveném snímku chybí soubory.sha256.json")
        sums = json.loads(sums_file.read_text(encoding="utf-8"))
        for rel_check in ("muj-profil/state.db", "muj-profil/audit.jsonl", "pitr-cil.txt", "postgres.sha256"):
            restored_file = target / rel_check
            if not restored_file.is_file() or restored_file.stat().st_size <= 0:
                raise RuntimeError(f"Ve vzdáleně obnoveném snímku chybí {rel_check}")
            if rel_check in sums and _sha256_path(restored_file) != sums[rel_check]:
                raise RuntimeError(f"SHA-256 nesouhlasí po vzdálené obnově pro {rel_check}")
        profil_info = verify_restored_muj_profil(target / "muj-profil")
        pitr_line = (target / "pitr-cil.txt").read_text(encoding="utf-8").strip()

    wal_remote_info = None
    wal_path = Path(wal_receipt_path)
    if remote_wal_env is not None and wal_path.is_file():
        wdata = json.loads(wal_path.read_text(encoding="utf-8"))
        wal_snap_id = str(wdata.get("vzdaleny_snimek_id") or "").strip()
        wal_seg = str(wdata.get("wal_segment") or "").strip()
        if wal_snap_id and wal_seg:
            import wal_offsite_sync
            wal_remote_info = wal_offsite_sync.verify_remote_wal_restore(
                remote_env=remote_wal_env,
                combined_ca=remote_ca,
                remote_snap_id=wal_snap_id,
                expected_wal_segment=wal_seg,
                expected_pitr_target=wdata.get("pitr_target"),
                work_dir=work_dir,
                restic_runner=runner,
            )

    offsite_rpo = compute_offsite_rpo(
        eff_now,
        wal_receipt_path=wal_receipt_path,
        offsite_receipt_path=offsite_receipt_path,
    )
    proof = {
        "ok": bool(profil_info.get("muj_profil_overeno")) and bool(offsite_rpo.get("offsite_rpo_ok")),
        "schema": "polarita.remote-dr-restore-proof.v1",
        "cas_utc": eff_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "zdroj_obnovy": "remote-offsite-restic",
        "vzdaleny_zdroj_overen": True,
        "vzdaleny_firma_snimek_id": snap_id,
        "vzdaleny_firma_snimek_cas": str(chosen.get("time") or ""),
        "pitr_cil_vzdaleny": pitr_line,
        "muj_profil_overeno": bool(profil_info.get("muj_profil_overeno")),
        "muj_profil_souhlasy_pocet": profil_info.get("muj_profil_souhlasy_pocet", 0),
        "muj_profil_audit_zaznamu": profil_info.get("muj_profil_audit_zaznamu", 0),
        "vzdaleny_wal_obnova": wal_remote_info,
        "offsite_rpo_s": offsite_rpo["offsite_rpo_s"],
        "offsite_rpo_ok": offsite_rpo["offsite_rpo_ok"],
        "offsite_rpo_zdroj": offsite_rpo["offsite_rpo_zdroj"],
        "offsite_rpo_cas_utc": offsite_rpo["offsite_rpo_cas_utc"],
        "offsite_wal_lag_s": offsite_rpo["offsite_wal_lag_s"],
        "rpo_cil_s": RPO_TARGET_SECONDS,
    }
    if proof_path is not None:
        dest = Path(proof_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_mark = dest.parent / f".{dest.name}.next"
        tmp_mark.write_text(json.dumps(proof, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(tmp_mark, 0o600)
        tmp_mark.replace(dest)
    return proof

_IN_CONTAINER_MUJ_PROFIL_VERIFY = r"""
import json, sqlite3, sys
from pathlib import Path

root = Path("/var/tmp/obnova-polarita")
mp = root / "muj-profil"
state_path = mp / "state.db"
audit_path = mp / "audit.jsonl"
if not state_path.is_file() or state_path.stat().st_size <= 0:
    raise SystemExit("V obnovenem snimku chybi nebo je prazdny muj-profil/state.db")
if not audit_path.is_file() or audit_path.stat().st_size <= 0:
    raise SystemExit("V obnovenem snimku chybi nebo je prazdny muj-profil/audit.jsonl")

con = sqlite3.connect(f"file:{state_path}?mode=ro", uri=True)
try:
    chk = con.execute("PRAGMA integrity_check").fetchone()
    if chk != ("ok",):
        raise SystemExit(f"Neplatna integrita obnoveneho state.db: {chk!r}")
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    required_tables = ("call_recording_consents", "sip_qr_tokens", "onboarding_invites")
    missing_tables = [t for t in required_tables if t not in tables]
    if missing_tables:
        raise SystemExit(f"V obnovenem state.db chybi tabulky: {missing_tables}")
    counts = {t: int(con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]) for t in required_tables}
    consents_ok = int(con.execute(
        "SELECT count(*) FROM call_recording_consents WHERE length(trim(employee_id)) > 0 AND length(trim(consented_at)) > 0"
    ).fetchone()[0])
    if consents_ok < 1:
        raise SystemExit("Obnoveny state.db neobsahuje zadny platny vecny zaznam souhlasu s nahravanim")
finally:
    con.close()

audit_lines = [ln for ln in audit_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
if not audit_lines:
    raise SystemExit("Obnoveny audit.jsonl neobsahuje zadny zaznam")
latest_audit_ts = ""
for ln in audit_lines:
    obj = json.loads(ln)
    if not isinstance(obj, dict):
        raise SystemExit("Neplatny zaznam v obnovenem audit.jsonl")
    ts_val = str(obj.get("ts") or "").strip()
    if ts_val and ts_val > latest_audit_ts:
        latest_audit_ts = ts_val

archive_dir = root / "legal-archive"
archive_records = 0
if archive_dir.is_dir():
    archive_records = len(list(archive_dir.glob("*/*/*/zaznam.json"))) + len(
        list((archive_dir / "hovory-legal-hold-10let").glob("*/*/dokument.json"))
    )

print(json.dumps({
    "muj_profil_overeno": True,
    "state_bytes": state_path.stat().st_size,
    "audit_bytes": audit_path.stat().st_size,
    "muj_profil_souhlasy_pocet": consents_ok,
    "muj_profil_audit_zaznamu": len(audit_lines),
    "muj_profil_tabulky": counts,
    "posledni_audit_utc": latest_audit_ts,
    "archiv_zaznamu_pocet": archive_records,
}, ensure_ascii=False))
"""


def parse_utc_iso(raw_ts):
    """Naparsuje ISO-8601 / RFC3339 čas (včetně Z a nanosekund) na UTC datetime."""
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


def verify_restored_muj_profil(muj_profil_dir, legal_archive_dir=None):
    """Ověří obnovenou SQLite DB souhlasů (state.db) a audit.jsonl osobního profilu (N26)."""
    mp = Path(muj_profil_dir)
    state_path = mp / "state.db"
    audit_path = mp / "audit.jsonl"
    if not state_path.is_file() or state_path.stat().st_size <= 0:
        raise RuntimeError(f"V obnoveném snímku chybí nebo je prázdný soubor {state_path}")
    if not audit_path.is_file() or audit_path.stat().st_size <= 0:
        raise RuntimeError(f"V obnoveném snímku chybí nebo je prázdný soubor {audit_path}")

    with closing(sqlite3.connect(f"file:{state_path}?mode=ro", uri=True)) as con:
        chk = con.execute("PRAGMA integrity_check").fetchone()
        if chk != ("ok",):
            raise RuntimeError(f"Neplatná integrita obnoveného state.db: {chk!r}")
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        required_table_queries = {
            "call_recording_consents": "SELECT count(*) FROM call_recording_consents",
            "sip_qr_tokens": "SELECT count(*) FROM sip_qr_tokens",
            "onboarding_invites": "SELECT count(*) FROM onboarding_invites",
        }
        missing_tables = [t for t in required_table_queries if t not in tables]
        if missing_tables:
            raise RuntimeError(f"V obnoveném state.db chybí tabulky: {missing_tables}")
        counts = {t: int(con.execute(q).fetchone()[0]) for t, q in required_table_queries.items()}
        consents_ok = int(con.execute(
            "SELECT count(*) FROM call_recording_consents WHERE length(trim(employee_id)) > 0 AND length(trim(consented_at)) > 0"
        ).fetchone()[0])
        if consents_ok < 1:
            raise RuntimeError("Obnovený state.db neobsahuje žádný platný věcný záznam souhlasu s nahráváním")

    audit_lines = [ln for ln in audit_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if not audit_lines:
        raise RuntimeError("Obnovený audit.jsonl neobsahuje žádný záznam")
    latest_audit_ts = ""
    for ln in audit_lines:
        obj = json.loads(ln)
        if not isinstance(obj, dict):
            raise RuntimeError("Neplatný JSON záznam v obnoveném audit.jsonl")
        ts_val = str(obj.get("ts") or "").strip()
        if ts_val and ts_val > latest_audit_ts:
            latest_audit_ts = ts_val

    archive_records = 0
    if legal_archive_dir is not None and Path(legal_archive_dir).is_dir():
        arch = Path(legal_archive_dir)
        archive_records = len(list(arch.glob("*/*/*/zaznam.json"))) + len(
            list((arch / "hovory-legal-hold-10let").glob("*/*/dokument.json"))
        )

    return {
        "muj_profil_overeno": True,
        "state_bytes": state_path.stat().st_size,
        "audit_bytes": audit_path.stat().st_size,
        "muj_profil_souhlasy_pocet": consents_ok,
        "muj_profil_audit_zaznamu": len(audit_lines),
        "muj_profil_tabulky": counts,
        "posledni_audit_utc": latest_audit_ts,
        "archiv_zaznamu_pocet": archive_records,
    }


def select_last_recovered_tx(snapshot_time_utc, *, pitr_meta=None, cluster_max_tx_utc=None):
    """Určí skutečný UTC čas poslední obnovené transakce a reálné RPO vůči bodu zálohy (N25)."""
    snap_dt = parse_utc_iso(snapshot_time_utc)
    if snap_dt is None:
        raise RuntimeError("Chybí platný UTC čas snímku pro výpočet RPO")

    candidates = []
    if isinstance(pitr_meta, dict):
        candidates.append(("pg_last_xact_replay_timestamp", pitr_meta.get("last_xact_replay_utc")))
        candidates.append(("pg_control_checkpoint_time", pitr_meta.get("checkpoint_utc")))
    candidates.append(("restored_cluster_max_tx", cluster_max_tx_utc))

    chosen_source = ""
    chosen_dt = None
    for source_name, raw_val in candidates:
        dt_val = parse_utc_iso(raw_val)
        if dt_val is not None:
            chosen_source = source_name
            chosen_dt = dt_val
            break

    if chosen_dt is None:
        raise RuntimeError("Nepodařilo se určit čas poslední obnovené transakce (posledni_transakce_utc)")

    rpo_tx_s = round(max(0.0, (snap_dt - chosen_dt).total_seconds()), 3)
    return {
        "snimek_cas_utc": snap_dt.isoformat(),
        "posledni_transakce_utc": chosen_dt.isoformat(),
        "posledni_transakce_zdroj": chosen_source,
        "rpo_transakce_s": rpo_tx_s,
        "pitr_replay_lsn": str((pitr_meta or {}).get("replay_lsn") or ""),
    }


def resolve_remote_snapshot_linkage(local_snap, offsite_receipt_path):
    """Dohledá odpovídající vzdálený off-site snapshot ID pro obnovený lokální snímek (N25)."""
    snap = str(local_snap or "").strip()
    path = Path(offsite_receipt_path)
    if not _SNAP_HEX_RE.fullmatch(snap) or not path.is_file():
        return {"vzdaleny_snimek_id": "", "vzdaleny_zdroj_id": ""}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"vzdaleny_snimek_id": "", "vzdaleny_zdroj_id": ""}
    if not isinstance(data, dict):
        return {"vzdaleny_snimek_id": "", "vzdaleny_zdroj_id": ""}

    matched = ""
    replicated = data.get("replikovane_snimky")
    if isinstance(replicated, list):
        for item in reversed(replicated):
            if not isinstance(item, dict):
                continue
            rid = str(item.get("id") or "").strip()
            rorig = str(item.get("original") or "").strip()
            if _SNAP_HEX_RE.fullmatch(rid) and snap in {rid, rorig}:
                matched = rid
                break

    if not matched:
        latest_remote = str(data.get("posledni_snimek_id") or "").strip()
        latest_orig = str(data.get("posledni_snimek_original") or "").strip()
        latest_local = str(data.get("posledni_lokalni_snimek_id") or "").strip()
        if _SNAP_HEX_RE.fullmatch(latest_remote) and snap in {latest_remote, latest_orig, latest_local}:
            matched = latest_remote

    return {"vzdaleny_snimek_id": matched, "vzdaleny_zdroj_id": matched}


def init_restore_container(
    prepared,
    name,
    *,
    runner=None,
    init_timeout_s=INCUS_INIT_TIMEOUT_SECONDS,
    start_timeout_s=INCUS_START_TIMEOUT_SECONDS,
):
    """Vytvoří a spustí izolovaný obnovovací Incus kontejner s bezpečným limitem pro zátěž (P1-10)."""
    run_fn = runner or pg.run
    run_fn(
        "incus",
        "init",
        prepared,
        name,
        "-p",
        "default",
        "-p",
        "sandbox_airgap",
        "-c",
        "limits.memory=1536MiB",
        timeout=int(init_timeout_s),
    )
    run_fn("incus", "start", name, timeout=int(start_timeout_s))


def cleanup_restore_container(ct_name, *, subprocess_run=None, timeout_s=120):
    """Bezpečně odstraní dočasný obnovovací kontejner bez maskování původní výjimky."""
    run_fn = subprocess_run or subprocess.run
    try:
        run_fn(
            ["incus", "delete", "--force", ct_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=int(timeout_s),
        )
    except (subprocess.SubprocessError, OSError):
        pass


def _extract_restic_snapshot_into_container(
    name,
    snap_id,
    *,
    ca_file,
    env,
    target_dir,
    timeout_s=600,
):
    """Stáhne Restic snapshot do dočasného taru a přenese přes incus file push (bez křehkého websocket stdin)."""
    remote_tar = f"/var/tmp/obnova-snap-{secrets.token_hex(4)}.tar"
    with TemporaryDirectory(prefix="polarita-obnova-dump-") as tmp_dir:
        local_tar = Path(tmp_dir) / "snap.tar"
        with local_tar.open("wb") as out_f:
            subprocess.run(
                ["restic", "--cacert", str(ca_file), "--no-cache", "-o", "rest.connections=4", "dump", snap_id, "/"],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=out_f,
                check=True,
                timeout=timeout_s,
            )
        subprocess.run(
            ["incus", "file", "push", str(local_tar), f"{name}{remote_tar}"],
            check=True,
            timeout=timeout_s,
        )
    try:
        subprocess.run(
            [
                "incus", "exec", "-T", name, "--",
                "tar", "-xf", remote_tar, "--no-same-owner", "-C", target_dir,
            ],
            check=True,
            timeout=timeout_s,
        )
    finally:
        subprocess.run(
            ["incus", "exec", "-T", name, "--", "rm", "-f", remote_tar],
            check=False,
            timeout=30,
        )


def stage_remote_wal_into_container(
    name,
    *,
    remote_wal_env,
    remote_ca,
    remote_wal_snap_id=None,
    restic_runner=None,
    popen_factory=None,
    exec_runner=None,
):
    """Stáhne nejnovější vzdálený WAL řetězec (wal-archiv) přímo do obnovovacího kontejneru pro PITR."""
    def _default_restic(ca_file, env, args, check=True):
        cmd = ["restic", "--cacert", str(ca_file), "--no-cache", "-o", "rest.connections=4", *args]
        return subprocess.run(cmd, env=env, text=True, capture_output=True, check=check)

    runner = restic_runner or _default_restic
    snaps_res = runner(remote_ca, remote_wal_env, ["snapshots", "--no-lock", "--json"], check=True)
    snaps = json.loads(snaps_res.stdout or "[]")
    if not snaps:
        raise RuntimeError("Vzdálený off-site repozitář wal-archiv neobsahuje žádný snímek")
    if remote_wal_snap_id:
        chosen = next((s for s in snaps if str(s.get("id") or "") == remote_wal_snap_id), None)
        if chosen is None:
            raise RuntimeError(f"Vzdálený WAL snímek {remote_wal_snap_id} nebyl nalezen")
    else:
        chosen = sorted(snaps, key=lambda s: str(s.get("time") or ""))[-1]
    wal_snap_id = str(chosen["id"])

    run_exec = exec_runner or subprocess.run
    run_exec(
        ["incus", "exec", "-T", name, "--", "install", "-d", "-m", "0700", "/var/tmp/obnova-polarita/remote-wal"],
        check=True,
        timeout=60,
    )
    if exec_runner is None and popen_factory is None:
        _extract_restic_snapshot_into_container(
            name,
            wal_snap_id,
            ca_file=remote_ca,
            env=remote_wal_env,
            target_dir="/var/tmp/obnova-polarita/remote-wal",
            timeout_s=600,
        )
    else:
        popen_cls = popen_factory or subprocess.Popen
        with popen_cls(
            ["restic", "--cacert", str(remote_ca), "--no-cache", "-o", "rest.connections=4", "dump", wal_snap_id, "/"],
            env=remote_wal_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
        ) as dump:
            with dump.stdout:
                run_exec(
                    [
                        "incus",
                        "exec",
                        "-T",
                        name,
                        "--",
                        "tar",
                        "-xf",
                        "-",
                        "--no-same-owner",
                        "-C",
                        "/var/tmp/obnova-polarita/remote-wal",
                    ],
                    stdin=dump.stdout,
                    check=True,
                    timeout=600,
                )
            if dump.wait():
                raise RuntimeError("Restic nedokončil čtení vzdáleného WAL snímku")

    normalize_script = (
        "set -euo pipefail\n"
        "rw=/var/tmp/obnova-polarita/remote-wal\n"
        "pitr=$(find \"$rw\" -maxdepth 4 -type f -name 'pitr-cil.txt' | head -n 1)\n"
        "meta=$(find \"$rw\" -maxdepth 4 -type f -name 'wal-sync-meta.json' | head -n 1)\n"
        "test -n \"$pitr\" && cp -f \"$pitr\" \"$rw/pitr-cil.txt\"\n"
        "if [ -n \"$meta\" ]; then cp -f \"$meta\" \"$rw/wal-sync-meta.json\"; cat \"$rw/wal-sync-meta.json\"; else echo '{}'; fi\n"
    )
    meta_out = run_exec(
        ["incus", "exec", "-T", name, "--", "bash", "-ec", normalize_script],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout.strip()
    meta_obj = json.loads(meta_out) if meta_out else {}
    return {
        "remote_wal_snapshot_id": wal_snap_id,
        "remote_wal_snapshot_time": str(chosen.get("time") or ""),
        "remote_wal_flush_utc": str(meta_obj.get("flush_utc") or ""),
        "remote_wal_pitr_target": str(meta_obj.get("pitr_target") or ""),
        "remote_wal_segment": str(meta_obj.get("wal_segment") or ""),
    }


def _query_cluster_max_tx_utc(name):
    """Dotáže obnovený cluster (db_paperclip) na poslední čas transakce/auditu jako záložní zdroj."""
    query = (
        "SELECT to_char(max(ts) AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US\"+00:00\"') FROM ("
        "SELECT max(updated_at) AS ts FROM public.approvals "
        "UNION ALL "
        "SELECT max(created_at) AS ts FROM public.activity_log"
        ") t;"
    )
    try:
        out = subprocess.check_output(
            ["incus", "exec", "-T", name, "--", "runuser", "-u", "postgres", "--",
             "psql", "-XqAt", "-U", "obnova_test", "-d", "db_paperclip", "-c", query],
            text=True,
            timeout=30,
        ).strip()
        return out or None
    except Exception:
        return None


def main():
    if os.geteuid() or socket.gethostname().split(".")[0]!="polarita-hq":
        raise RuntimeError("Obnova patří do firemní VM")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    os.umask(0o077)
    args = sys.argv[1:]
    if "--overit-vzdaleny-zdroj" in args:
        import wal_offsite_sync
        cfg, remote_firma_env = load_remote_offsite_env()
        remote_wal_repo = wal_offsite_sync.derive_wal_repo_url(cfg["repo_url"])
        _, remote_wal_env = load_remote_offsite_env(repo_override=remote_wal_repo)
        proof = verify_remote_repo_restore_proof(
            remote_firma_env=remote_firma_env,
            remote_ca=cfg["ca_file"],
            remote_wal_env=remote_wal_env,
        )
        print(json.dumps(proof, ensure_ascii=False, indent=2))
        if not proof.get("ok"):
            raise SystemExit(1)
        return

    use_remote = "--zdroj-vzdaleny" in args or "--zdroj-vzdaleny-wal" in args
    use_remote_wal = use_remote and ("--bez-vzdaleneho-wal" not in args)
    remote_wal_env = None
    if use_remote:
        import wal_offsite_sync
        cfg, active_env = load_remote_offsite_env()
        active_ca = str(cfg["ca_file"])
        if use_remote_wal:
            remote_wal_repo = wal_offsite_sync.derive_wal_repo_url(cfg["repo_url"])
            _, remote_wal_env = load_remote_offsite_env(repo_override=remote_wal_repo)
        snaps_raw = subprocess.run(
            ["restic", "--cacert", active_ca, "--no-cache", "-o", "rest.connections=4", "snapshots", "--json", "--no-lock"],
            env=active_env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        all_remote = json.loads(snaps_raw or "[]")
        if not all_remote:
            raise RuntimeError("Vzdálený off-site repozitář neobsahuje žádný snímek")
        snap = str(sorted(all_remote, key=lambda r: str(r.get("time") or ""))[-1]["id"])
    else:
        active_env = rest_env()
        active_ca = CA
        snap=(WORK/"posledni-otisk").read_text().strip()
        if not _SNAP_HEX_RE.fullmatch(snap):
            raise RuntimeError("Chybí dokončená testovací záloha")
    base,prepared = (WORK/"obraz-otisky").read_text().split()
    if not all(re.fullmatch(r"[a-f0-9]{64}",value) for value in (base,prepared)):
        raise RuntimeError("Chybějí platné otisky místního obnovovacího obrazu")
    name="restic-obnova-"+secrets.token_hex(6)
    with ExitStack() as stack:
        lock=stack.enter_context((WORK/".obnova").open("a"))
        fcntl.flock(lock,fcntl.LOCK_EX)
        capacity = stack.enter_context(Path("/run/polarita-test-zatez.lock").open("a"))
        fcntl.flock(capacity, fcntl.LOCK_EX)
        started = time.monotonic()
        phases = {}
        phase_t0 = started
        records = json.loads(
            subprocess.run(
                ["restic", "--cacert", active_ca, "--no-cache", "-o", "rest.connections=4", "snapshots", "--json", "--no-lock", snap],
                env=active_env,
                check=True,
                capture_output=True,
                text=True,
            ).stdout
        )
        if len(records)!=1 or records[0]["id"]!=snap:
            raise RuntimeError("Nejednoznačný snímek pro zkoušku")
        snap_dt = parse_utc_iso(records[0]["time"])
        if snap_dt is None:
            raise RuntimeError("Snímek neobsahuje platnou časovou značku")
        age = (datetime.now(timezone.utc) - snap_dt).total_seconds()
        stack.callback(cleanup_restore_container, name)
        init_restore_container(prepared, name)
        pg.start_restore_cluster(name)
        # Dočasný ověřovací cluster v izolované instanci může vypnout fsync a navýšit paměť pro rychlý import.
        # Pozn.: ALTER SYSTEM nelze spustit ve složeném `-c` (implicitní transakce), proto předáváme přes stdin.
        pg.inside(name,"runuser","-u","postgres","--","psql","-Xq","-v","ON_ERROR_STOP=1","-U","obnova_test","-d","postgres",
                  data=(
                      b"ALTER SYSTEM SET fsync = 'off';\n"
                      b"ALTER SYSTEM SET full_page_writes = 'off';\n"
                      b"ALTER SYSTEM SET synchronous_commit = 'off';\n"
                      b"ALTER SYSTEM SET maintenance_work_mem = '64MB';\n"
                      b"ALTER SYSTEM SET checkpoint_timeout = '30min';\n"
                  ))
        pg.inside(name,"runuser","-u","postgres","--",pg.PG+"pg_ctl","-D","/var/lib/postgresql/obnova",
                  "-l","/var/lib/postgresql/obnova/restore.log","-m","fast","-w","restart")
        pg.inside(name,"install","-d","-m","0700","/var/tmp/obnova-polarita")
        phases["incus_init_s"] = round(time.monotonic() - phase_t0, 2)
        phase_t0 = time.monotonic()
        _extract_restic_snapshot_into_container(
            name,
            snap,
            ca_file=active_ca,
            env=active_env,
            target_dir="/var/tmp/obnova-polarita",
            timeout_s=600,
        )
        phases["restic_dump_s"] = round(time.monotonic() - phase_t0, 2)
        phase_t0 = time.monotonic()
        subprocess.run(["incus","file","push","--mode=0755","/srv/polarita/infra/openbao-test/bin/bao",name+"/var/tmp/bao"],check=True)
        subprocess.run(["incus","file","push","--mode=0644",str(TEST/"zalohy/over_soubory.py"),name+"/var/tmp/over_soubory.py"],check=True)
        for filename in ("inzenyring.py","over_infrastrukturu.py","identita_vpn.py","over_zulip.py","over_paperclip.py","over_rozhodnuti.py"):
            subprocess.run(["incus","file","push","--mode=0644",str(TEST/"zalohy"/filename),name+"/var/tmp/"+filename],check=True)
        subprocess.run(["incus","exec","-T",name,"--","python3","/var/tmp/over_soubory.py"],check=True)
        profil_raw = subprocess.check_output(
            ["incus", "exec", "-T", name, "--", "python3", "-c", _IN_CONTAINER_MUJ_PROFIL_VERIFY],
            text=True,
            timeout=60,
        ).strip()
        profil_info = json.loads(profil_raw)
        phases["over_soubory_s"] = round(time.monotonic() - phase_t0, 2)
        phase_t0 = time.monotonic()
        subprocess.run(["incus","file","push","--mode=0400",str(TEST/"zalohy/obnov_raft.py"),name+"/run/obnov_raft.py"],check=True)
        seal = pg.run("systemd-creds","decrypt","--name=bao-pecet",str(provoz.p.VAULT/"pecet.cred"),"-")
        payload = {"seal":base64.b64encode(seal).decode(),"manager":provoz.p.recover("bao-sprava")}
        subprocess.run(["incus","exec","-T",name,"--","python3","/run/obnov_raft.py"],
                       input=json.dumps(payload).encode(), check=True, timeout=240)
        phases["openbao_s"] = round(time.monotonic() - phase_t0, 2)
        phase_t0 = time.monotonic()
        # Import zapisuje do dočasného izolovaného clusteru. Po jeho dokončení vynutíme zápis celého WAL.
        pg.run("incus","exec","-T",name,"--","bash","-ec", """
set -euo pipefail
psql=(runuser -u postgres -- psql -Xq -v ON_ERROR_STOP=1 -U obnova_test -d postgres)
gzip -dc /var/tmp/obnova-polarita/cluster.sql.gz |
    runuser -u postgres -- env PGOPTIONS='-c synchronous_commit=off' psql -Xq -v ON_ERROR_STOP=1 -U obnova_test -d postgres >/dev/null
"${psql[@]}" -c CHECKPOINT >/dev/null
""", timeout=1800)
        saved=pg.inside(name,"cat","/var/tmp/obnova-polarita/postgres.sha256").decode().strip()
        if pg.proof(name,"obnova_test").hex()!=saved:
            raise RuntimeError("Schémata databází, účty nebo identita po obnově nesouhlasí")
        cluster_max_tx_utc = _query_cluster_max_tx_utc(name)
        phases["postgres_logical_s"] = round(time.monotonic() - phase_t0, 2)
        phase_t0 = time.monotonic()
        subprocess.run(["incus","exec","-T",name,"--","python3","/var/tmp/over_zulip.py"],check=True)
        subprocess.run(["incus","exec","-T",name,"--","python3","/var/tmp/over_paperclip.py"],check=True)
        subprocess.run(["incus","exec","-T",name,"--","python3","/var/tmp/over_rozhodnuti.py"],check=True)
        phases["app_verify_s"] = round(time.monotonic() - phase_t0, 2)
        phase_t0 = time.monotonic()
        # Před PITR obnovou zastavíme první dočasný PostgreSQL cluster a uvolníme paměť i disk.
        pg.inside(name,"bash","-ec",
                  "runuser -u postgres -- /usr/lib/postgresql/18/bin/pg_ctl -D /var/lib/postgresql/obnova -m fast -w stop >/dev/null 2>&1 || true; "
                  "rm -rf /var/lib/postgresql/obnova /var/tmp/obnova-polarita/cluster.sql.gz")
        remote_wal_staged = None
        if use_remote_wal and remote_wal_env is not None:
            remote_wal_staged = stage_remote_wal_into_container(
                name,
                remote_wal_env=remote_wal_env,
                remote_ca=active_ca,
            )
            phases["remote_wal_fetch_s"] = round(time.monotonic() - phase_t0, 2)
            phase_t0 = time.monotonic()
        pitr_meta = None
        if (
            remote_wal_staged is not None
            or subprocess.run(["incus","exec","-T",name,"--","test","-f","/var/tmp/obnova-polarita/pitr-cil.txt"]).returncode == 0
        ):
            subprocess.run(["incus","exec","-T",name,"--","bash","-se"],input=(TEST/"zalohy/wal-obnov.sh").read_bytes(),check=True)
            if subprocess.run(["incus","exec","-T",name,"--","test","-f","/var/tmp/obnova-polarita/pitr-meta.json"]).returncode == 0:
                pitr_meta = json.loads(pg.inside(name,"cat","/var/tmp/obnova-polarita/pitr-meta.json").decode())
        phases["pitr_wal_s"] = round(time.monotonic() - phase_t0, 2)
        rpo_ref_dt = snap_dt
        if remote_wal_staged is not None:
            wal_ref_dt = parse_utc_iso(remote_wal_staged.get("remote_wal_flush_utc")) or parse_utc_iso(
                remote_wal_staged.get("remote_wal_snapshot_time")
            )
            if wal_ref_dt is not None:
                rpo_ref_dt = wal_ref_dt
        tx_info = select_last_recovered_tx(rpo_ref_dt, pitr_meta=pitr_meta, cluster_max_tx_utc=cluster_max_tx_utc)
        remote_link = (
            {"vzdaleny_snimek_id": snap, "vzdaleny_zdroj_id": snap}
            if use_remote
            else resolve_remote_snapshot_linkage(snap, WORK / "posledni-offsite-zaloha.json")
        )
        remote_verified = bool(use_remote)
        if not use_remote and OFFSITE_CONFIG_PATH.is_file():
            try:
                import wal_offsite_sync
                rcfg, rfirma_env = load_remote_offsite_env()
                rwal_repo = wal_offsite_sync.derive_wal_repo_url(rcfg["repo_url"])
                _, rwal_env = load_remote_offsite_env(repo_override=rwal_repo)
                rproof = verify_remote_repo_restore_proof(
                    remote_firma_env=rfirma_env,
                    remote_ca=rcfg["ca_file"],
                    remote_snap_id=remote_link["vzdaleny_snimek_id"] or None,
                    remote_wal_env=rwal_env,
                )
                remote_verified = bool(rproof.get("vzdaleny_zdroj_overen"))
            except Exception:
                remote_verified = False
        now_done = datetime.now(timezone.utc)
        offsite_rpo_info = compute_offsite_rpo(now_done)
        rto_elapsed = round(time.monotonic() - started)
        slo_eval = evaluate_dr_slos(
            rto_elapsed,
            tx_info["rpo_transakce_s"],
            offsite_rpo_s=offsite_rpo_info["offsite_rpo_s"],
            offsite_rpo_ok=offsite_rpo_info["offsite_rpo_ok"],
            vzdaleny_zdroj_overen=remote_verified,
            require_offsite=True,
        )
        evidence = {
            "restic_snapshot": snap,
            "zdroj_obnovy": (
                "remote-offsite-restic+wal" if (use_remote and remote_wal_staged is not None)
                else "remote-offsite-restic" if use_remote
                else "local-restic+remote-verified" if remote_verified
                else "local-restic"
            ),
            "vzdaleny_zdroj_overen": remote_verified,
            "vzdaleny_wal_obnoven": remote_wal_staged is not None,
            "vzdaleny_wal_snimek_id": (remote_wal_staged or {}).get("remote_wal_snapshot_id", ""),
            "vzdaleny_wal_flush_utc": (remote_wal_staged or {}).get("remote_wal_flush_utc", ""),
            "vzdaleny_wal_segment": (remote_wal_staged or {}).get("remote_wal_segment", ""),
            "pitr_zdroj": str((pitr_meta or {}).get("pitr_source") or "snapshot-pgbackrest"),
            "snimek_cas_utc": tx_info["snimek_cas_utc"],
            "posledni_transakce_utc": tx_info["posledni_transakce_utc"],
            "posledni_transakce_zdroj": tx_info["posledni_transakce_zdroj"],
            "rpo_transakce_s": tx_info["rpo_transakce_s"],
            "rpo_vs_snimek_s": slo_eval["rpo_vs_snimek_s"],
            "rpo_s": slo_eval["rpo_s"],
            "rpo_cil_s": slo_eval["rpo_cil_s"],
            "rpo_ok": slo_eval["rpo_ok"],
            "offsite_rpo_s": offsite_rpo_info["offsite_rpo_s"],
            "offsite_rpo_ok": offsite_rpo_info["offsite_rpo_ok"],
            "offsite_rpo_zdroj": offsite_rpo_info["offsite_rpo_zdroj"],
            "offsite_rpo_cas_utc": offsite_rpo_info["offsite_rpo_cas_utc"],
            "offsite_wal_lag_s": offsite_rpo_info["offsite_wal_lag_s"],
            "offsite_wal_snimek_id": offsite_rpo_info["offsite_wal_snimek_id"],
            "pitr_replay_lsn": tx_info["pitr_replay_lsn"],
            "vzdaleny_snimek_id": remote_link["vzdaleny_snimek_id"],
            "vzdaleny_zdroj_id": remote_link["vzdaleny_zdroj_id"],
            "muj_profil_overeno": bool(profil_info.get("muj_profil_overeno")),
            "muj_profil_souhlasy_pocet": profil_info.get("muj_profil_souhlasy_pocet", 0),
            "muj_profil_audit_zaznamu": profil_info.get("muj_profil_audit_zaznamu", 0),
            "muj_profil_tabulky": profil_info.get("muj_profil_tabulky", {}),
            "vek_zalohy_s": round(age),
            "obnova_s": rto_elapsed,
            "rto_s": slo_eval["rto_s"],
            "rto_cil_s": slo_eval["rto_cil_s"],
            "rto_ok": slo_eval["rto_ok"],
            "lokalni_rto_rpo_ok": slo_eval["lokalni_rto_rpo_ok"],
            "vzdalena_rto_rpo_ok": slo_eval["vzdalena_rto_rpo_ok"],
            "rto_rpo_ok": slo_eval["rto_rpo_ok"],
            "faze_s": phases,
            "dokonceno_utc": now_done.isoformat(),
        }
        mark = WORK/".overena-obnova-next"
        mark.write_text(json.dumps(evidence, ensure_ascii=False)+"\n")
        mark.replace(WORK/"posledni-overena-obnova.json")
        print(
            f"Z Restic snapshotu {snap} ({evidence['zdroj_obnovy']}) bylo v izolované instanci obnoveno všech 15 databází "
            f"(RTO={slo_eval['rto_s']} s/{slo_eval['rto_cil_s']} s [{'OK' if slo_eval['rto_ok'] else 'FAIL'}], "
            f"RPO_snimek={slo_eval['rpo_vs_snimek_s']} s, "
            f"offsite_RPO={offsite_rpo_info['offsite_rpo_s']} s/{slo_eval['rpo_cil_s']} s "
            f"[{'OK' if offsite_rpo_info['offsite_rpo_ok'] else 'FAIL'}])."
        )


if __name__=="__main__":
    main()
