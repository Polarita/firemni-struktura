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

_SNAP_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
RTO_TARGET_SECONDS = 3600
RPO_TARGET_SECONDS = 900


def evaluate_dr_slos(rto_s, rpo_s, *, rto_target_s=RTO_TARGET_SECONDS, rpo_target_s=RPO_TARGET_SECONDS):
    """Vyhodnotí odděleně RTO a RPO vůči projektovým limitům (<= 60 min / <= 15 min)."""
    rto_val = round(float(rto_s), 3)
    rpo_val = round(float(rpo_s), 3)
    rto_ok = 0.0 <= rto_val <= float(rto_target_s)
    rpo_ok = 0.0 <= rpo_val <= float(rpo_target_s)
    return {
        "rto_s": rto_val,
        "rto_cil_s": int(rto_target_s),
        "rto_ok": rto_ok,
        "rpo_s": rpo_val,
        "rpo_cil_s": int(rpo_target_s),
        "rpo_ok": rpo_ok,
        "rto_rpo_ok": rto_ok and rpo_ok,
    }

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
        records = json.loads(rest(rest_env(),"snapshots","--json","--no-lock",snap,capture_output=True).stdout)
        if len(records)!=1 or records[0]["id"]!=snap:
            raise RuntimeError("Nejednoznačný snímek pro zkoušku")
        snap_dt = parse_utc_iso(records[0]["time"])
        if snap_dt is None:
            raise RuntimeError("Snímek neobsahuje platnou časovou značku")
        age = (datetime.now(timezone.utc) - snap_dt).total_seconds()
        pg.run("incus","init",prepared,name,"-p","default","-p","sandbox_airgap","-c","limits.memory=1536MiB")
        stack.callback(pg.run,"incus","delete","--force",name)
        pg.run("incus","start",name)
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
        with subprocess.Popen(["restic","--cacert",CA,"--no-cache","-o","rest.connections=4","dump",snap,"/"],env=rest_env(),
                              stdin=subprocess.DEVNULL,stdout=subprocess.PIPE) as dump:
            with dump.stdout:
                subprocess.run(["incus","exec","-T",name,"--","tar","-xf","-","--no-same-owner",
                                "-C","/var/tmp/obnova-polarita"],stdin=dump.stdout,check=True)
            if dump.wait():
                raise RuntimeError("Restic nedokončil čtení snapshotu")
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
        pitr_meta = None
        if subprocess.run(["incus","exec","-T",name,"--","test","-f","/var/tmp/obnova-polarita/pitr-cil.txt"]).returncode == 0:
            subprocess.run(["incus","exec","-T",name,"--","bash","-se"],input=(TEST/"zalohy/wal-obnov.sh").read_bytes(),check=True)
            if subprocess.run(["incus","exec","-T",name,"--","test","-f","/var/tmp/obnova-polarita/pitr-meta.json"]).returncode == 0:
                pitr_meta = json.loads(pg.inside(name,"cat","/var/tmp/obnova-polarita/pitr-meta.json").decode())
        phases["pitr_wal_s"] = round(time.monotonic() - phase_t0, 2)
        tx_info = select_last_recovered_tx(snap_dt, pitr_meta=pitr_meta, cluster_max_tx_utc=cluster_max_tx_utc)
        remote_link = resolve_remote_snapshot_linkage(snap, WORK / "posledni-offsite-zaloha.json")
        rto_elapsed = round(time.monotonic() - started)
        slo_eval = evaluate_dr_slos(rto_elapsed, tx_info["rpo_transakce_s"])
        evidence = {
            "restic_snapshot": snap,
            "snimek_cas_utc": tx_info["snimek_cas_utc"],
            "posledni_transakce_utc": tx_info["posledni_transakce_utc"],
            "posledni_transakce_zdroj": tx_info["posledni_transakce_zdroj"],
            "rpo_transakce_s": tx_info["rpo_transakce_s"],
            "rpo_s": slo_eval["rpo_s"],
            "rpo_cil_s": slo_eval["rpo_cil_s"],
            "rpo_ok": slo_eval["rpo_ok"],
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
            "rto_rpo_ok": slo_eval["rto_rpo_ok"],
            "faze_s": phases,
            "dokonceno_utc": datetime.now(timezone.utc).isoformat(),
        }
        mark = WORK/".overena-obnova-next"
        mark.write_text(json.dumps(evidence, ensure_ascii=False)+"\n")
        mark.replace(WORK/"posledni-overena-obnova.json")
        print(
            f"Z testovacího Restic snapshotu {snap} bylo v izolované instanci obnoveno všech 15 databází "
            f"(RTO={slo_eval['rto_s']} s/{slo_eval['rto_cil_s']} s [{'OK' if slo_eval['rto_ok'] else 'FAIL'}], "
            f"RPO={slo_eval['rpo_s']} s/{slo_eval['rpo_cil_s']} s [{'OK' if slo_eval['rpo_ok'] else 'FAIL'}])."
        )


if __name__=="__main__":
    main()
