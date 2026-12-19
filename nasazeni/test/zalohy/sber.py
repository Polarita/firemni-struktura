"""Sestaví šifrovanou zálohu dat testovacího ředitelství v účelovém repozitáři."""
from contextlib import closing, contextmanager
import fcntl
import gzip
import hashlib
import json
import os
import re
from pathlib import Path
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.request import Request

from pristup import CA, REPO, credential
import infrastruktura
import inzenyring
TEST = Path(__file__).resolve().parent.parent
sys.path.insert(0,str(TEST/"objekty"))
import provoz
sys.path.insert(0,str(TEST/"databaze"))
import obnova as pg
sys.path.insert(0,str(TEST/"pamet"))
from znalosti import DOCS

WORK = Path("/srv/polarita/infra/restic-test")
BACKUPS = Path("/srv/polarita/backups")
STAGE_PREFIX = "sber-"

PAPERCLIP_EXCLUDED_REL_PATHS = frozenset({
    ".codex",
    ".gemini/tmp",
    ".gemini/history",
    "instances/default/data/run-logs",
    "instances/default/data/workspace-operation-logs",
    "instances/default/isolated-workspace-attempts",
    "instances/default/isolated-workspaces",
    "instances/default/locks",
})
PAPERCLIP_EXCLUDED_COMPANY_DIRS = frozenset({"codex-home", "acp-engine"})
PAPERCLIP_EXCLUDED_DIRNAMES = frozenset({
    "__pycache__",
    "node_modules",
    ".venv",
    ".cache",
    ".pytest_cache",
    ".mypy_cache",
})


def log_phase(name, started_monotonic):
    """Vypíše dobu běhu dílčí fáze sběru bez jakýchkoli citlivých údajů."""
    elapsed = max(0.0, time.monotonic() - started_monotonic)
    print(f"[sber] faze={name} trvani={elapsed:.1f}s", flush=True)


def cleanup_stale_stages(backups_dir=BACKUPS, prefix=STAGE_PREFIX):
    """Odstraní pouze předchozí nedokončené pracovní složky sber-* (volat pod výlučným zámkem .sber)."""
    removed = []
    root = Path(backups_dir)
    if not root.is_dir():
        return removed
    for entry in sorted(root.iterdir()):
        if entry.is_dir() and not entry.is_symlink() and entry.name.startswith(prefix):
            shutil.rmtree(entry)
            removed.append(entry.name)
            print(f"[sber] odstranena nedokoncena pracovni slozka {entry.name}", flush=True)
    return removed


def rest_env(repo=REPO):
    return {**os.environ,"RESTIC_REPOSITORY":repo,"RESTIC_REST_USERNAME":"polarita-test",
            "RESTIC_REST_PASSWORD":credential("restic-http"),"RESTIC_PASSWORD":credential("restic-repozitar"),
            "GOMAXPROCS":"4","GOMEMLIMIT":"384MiB"}


def rest(env,*args,check=True,**kwargs):
    return subprocess.run(["restic","--cacert",CA,"--no-cache","-o","rest.connections=4",*args],
                          env=env,check=check,**kwargs)


def ensure_repo(env):
    r=rest(env,"snapshots","--no-lock","--json",check=False,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
    if r.returncode==10:
        rest(env,"init","--repository-version","2",stdout=subprocess.DEVNULL)
    elif r.returncode:
        raise RuntimeError("Otevření záložního repozitáře selhalo s kódem "+str(r.returncode))


@contextmanager
def snapshot(dataset):
    if not dataset.startswith("polarita_zfs/"):
        raise ValueError("Chybný dataset sběru")
    base=Path(subprocess.check_output(["zfs","get","-Ho","value","mountpoint",dataset],text=True).strip())
    if str(base) == "legacy":
        targets=subprocess.check_output(["findmnt","-rn","-S",dataset,"-o","TARGET"],text=True).splitlines()
        if len(targets) != 1 or not Path(targets[0]).is_absolute():
            raise ValueError("Sběr vyžaduje jednoznačný připojený ZFS dataset.")
        base=Path(targets[0])
    mark="restic-sber-"+secrets.token_hex(8)
    name=dataset+"@"+mark
    subprocess.run(["zfs","snapshot",name],check=True)
    try:
        yield base/".zfs/snapshot"/mark
    finally:
        subprocess.run(["zfs","destroy",name],check=True)


def copytree(src,dst):
    shutil.copytree(src,dst,symlinks=True)


def hashfile(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream,"sha256").hexdigest()


def make_paperclip_ignore(source_root, stats=None):
    """Vyloučí pouze nepodstatné cache, dočasné soubory a běhové logy ve složce paperclip."""
    base = Path(source_root).resolve()

    def _ignore(dirpath, names):
        cur = Path(dirpath).resolve()
        try:
            rel = cur.relative_to(base).as_posix()
        except ValueError:
            return []
        rel_norm = "" if rel == "." else rel
        ignored = []
        for name in names:
            if name in PAPERCLIP_EXCLUDED_DIRNAMES:
                ignored.append(name)
                continue
            child_rel = f"{rel_norm}/{name}" if rel_norm else name
            if child_rel in PAPERCLIP_EXCLUDED_REL_PATHS:
                ignored.append(name)
                continue
            parts = child_rel.split("/")
            if (
                len(parts) == 5
                and parts[0] == "instances"
                and parts[1] == "default"
                and parts[2] == "companies"
                and parts[4] in PAPERCLIP_EXCLUDED_COMPANY_DIRS
            ):
                ignored.append(name)
        if stats is not None and ignored:
            stats["skipped_dirs"] = int(stats.get("skipped_dirs", 0)) + len(ignored)
        return ignored

    return _ignore


def copyfile_hashed(src, dst, root, sums, chunk_size=1024 * 1024):
    """Zkopíruje soubor z src do dst, zachová metadata a za jedno čtení spočítá SHA-256."""
    src_path = Path(src)
    dst_path = Path(dst)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    with src_path.open("rb") as fin, dst_path.open("wb") as fout:
        while True:
            buf = fin.read(chunk_size)
            if not buf:
                break
            fout.write(buf)
            digest.update(buf)
    shutil.copystat(src_path, dst_path, follow_symlinks=False)
    sums[str(dst_path.relative_to(root))] = digest.hexdigest()


def copytree_hashed(src, dst, root, sums, ignore=None):
    """Rekurzivně zkopíruje strom bez dvojího čtení a rovnou doplní SHA-256 do sums."""
    src_root = Path(src)
    dst_root = Path(dst)
    root_path = Path(root)

    def _walk(cur_src, cur_dst):
        cur_dst.mkdir(parents=True, exist_ok=True)
        entries = sorted(os.scandir(cur_src), key=lambda e: e.name)
        excluded = set(ignore(str(cur_src), [e.name for e in entries])) if ignore is not None else set()
        for entry in entries:
            if entry.name in excluded:
                continue
            src_item = cur_src / entry.name
            dst_item = cur_dst / entry.name
            if entry.is_symlink():
                os.symlink(os.readlink(src_item), dst_item)
            elif entry.is_dir(follow_symlinks=False):
                _walk(src_item, dst_item)
            elif entry.is_file(follow_symlinks=False):
                copyfile_hashed(src_item, dst_item, root_path, sums)
        shutil.copystat(cur_src, cur_dst, follow_symlinks=False)

    _walk(src_root, dst_root)


def collect_muj_profil(root, source_dir=None):
    """Zazálohuje state.db (SQLite online backup API) a audit.jsonl osobního profilu (N26)."""
    src_dir = Path(source_dir) if source_dir is not None else Path(
        os.environ.get("POLARITA_PROFIL_STATE", "/var/lib/polarita-muj-profil")
    )
    state_src = src_dir / "state.db"
    audit_src = src_dir / "audit.jsonl"
    if not state_src.is_file() or state_src.stat().st_size <= 0:
        raise RuntimeError(f"Chybí nebo je prázdná databáze osobního profilu: {state_src}")
    if not audit_src.is_file() or audit_src.stat().st_size <= 0:
        raise RuntimeError(f"Chybí nebo je prázdný auditní log osobního profilu: {audit_src}")

    target = root / "muj-profil"
    target.mkdir(parents=True, exist_ok=True)
    state_dst = target / "state.db"
    audit_dst = target / "audit.jsonl"

    with closing(sqlite3.connect(f"file:{state_src}?mode=ro", uri=True)) as src_con:
        with closing(sqlite3.connect(str(state_dst))) as dst_con:
            src_con.backup(dst_con)

    if not state_dst.is_file() or state_dst.stat().st_size <= 0:
        raise RuntimeError("Online záloha state.db osobního profilu vytvořila prázdný soubor")
    with closing(sqlite3.connect(f"file:{state_dst}?mode=ro", uri=True)) as verify_con:
        chk = verify_con.execute("PRAGMA integrity_check").fetchone()
        if chk != ("ok",):
            raise RuntimeError(f"Neplatná integrita zálohy state.db osobního profilu: {chk!r}")

    shutil.copyfile(audit_src, audit_dst)
    if not audit_dst.is_file() or audit_dst.stat().st_size <= 0:
        raise RuntimeError("Kopie audit.jsonl osobního profilu je prázdná")
    audit_lines = [ln for ln in audit_dst.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if not audit_lines:
        raise RuntimeError("Auditní log audit.jsonl osobního profilu neobsahuje žádný záznam")
    for line in audit_lines:
        row = json.loads(line)
        if not isinstance(row, dict):
            raise RuntimeError("Neplatný JSON záznam v audit.jsonl osobního profilu")
    return {
        "state_bytes": state_dst.stat().st_size,
        "audit_bytes": audit_dst.stat().st_size,
        "audit_records": len(audit_lines),
    }


def select_pgbackrest_paths(pgbackrest_root, stanza="polarita"):
    """Vybere minimální konzistentní řetězec pgBackRest (latest + rodičovská full záloha + WAL od startu)."""
    root = Path(pgbackrest_root)
    backup_dir = root / "backup" / stanza
    archive_dir = root / "archive" / stanza
    latest_link = backup_dir / "latest"
    info_path = backup_dir / "backup.info"
    if not latest_link.is_symlink() or not info_path.is_file():
        return ["."]
    latest_label = os.readlink(latest_link).strip("/")
    if not latest_label or "/" in latest_label:
        return ["."]

    in_current = False
    latest_meta = None
    for raw_line in info_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if line.startswith("[") and line.endswith("]"):
            in_current = (line == "[backup:current]")
            continue
        if in_current and line.startswith(latest_label + "="):
            _, raw_json = line.split("=", 1)
            latest_meta = json.loads(raw_json)
            break
    if not isinstance(latest_meta, dict):
        return ["."]

    needed_labels = []
    for ref in (latest_meta.get("backup-reference") or []):
        ref_str = str(ref).strip()
        if ref_str and ref_str not in needed_labels:
            needed_labels.append(ref_str)
    if latest_label not in needed_labels:
        needed_labels.append(latest_label)

    selected = []
    for rel_name in ("backup.info", "backup.info.copy", "latest"):
        candidate = backup_dir / rel_name
        if candidate.exists() or candidate.is_symlink():
            selected.append(f"backup/{stanza}/{rel_name}")
    for label in needed_labels:
        if not (backup_dir / label).is_dir():
            return ["."]
        selected.append(f"backup/{stanza}/{label}")

    wal_start = str(latest_meta.get("backup-archive-start") or "").strip().upper()
    if archive_dir.is_dir():
        for rel_name in ("archive.info", "archive.info.copy"):
            if (archive_dir / rel_name).is_file():
                selected.append(f"archive/{stanza}/{rel_name}")
        wal_prefix_min = wal_start[:16] if len(wal_start) == 24 else ""
        for entry in sorted(archive_dir.iterdir()):
            if not entry.is_dir():
                continue
            for sub in sorted(entry.iterdir()):
                sub_rel = sub.relative_to(root).as_posix()
                if not sub.is_dir():
                    selected.append(sub_rel)
                    continue
                if wal_prefix_min and len(sub.name) == 16 and sub.name.upper() < wal_prefix_min:
                    continue
                if not wal_start or len(wal_start) != 24 or len(sub.name) != 16 or sub.name.upper() > wal_prefix_min:
                    selected.append(sub_rel)
                    continue
                for wal_file in sorted(sub.iterdir()):
                    seg = wal_file.name[:24].upper()
                    if len(seg) < 24 or not re.fullmatch(r"[0-9A-F]{24}", seg) or seg >= wal_start:
                        selected.append(wal_file.relative_to(root).as_posix())
    return selected or ["."]


def collect(root):
    # Nejprve posbíráme všechny nedatabázové zdroje, aby PITR bod a export PostgreSQL
    # proběhly těsně před Restic snapshotem (minimalizace RPO odstupu transakce od snímku).
    t_sources = time.monotonic()
    sums = {}
    with snapshot("polarita_zfs/data/incus/pool/containers/postgres-test") as src:
        inzenyring.sber(src/"rootfs",root/"inzenyring")
    with snapshot("polarita_zfs/vault") as src:
        target=root/"znalosti"
        target.mkdir()
        for name in (".git",*DOCS):
            copytree_hashed(src/name,target/name,root,sums)
        copyfile_hashed(src/".gitignore",target/".gitignore",root,sums)
    with snapshot("polarita_zfs/data/vaultwarden") as src:
        copytree_hashed(src/"test",root/"vaultwarden",root,sums)
    with snapshot("polarita_zfs/data/gitea") as src:
        copytree_hashed(src/"test/git",root/"gitea",root,sums)
        for name in ("lfs","attachments","avatars","repo-avatars","packages","repo-archive","actions_log","actions_artifacts"):
            extra=src/"test/data"/name
            if extra.is_dir():
                copytree_hashed(extra,root/"gitea-data"/name,root,sums)
    with snapshot("polarita_zfs/data/legal-archive/test") as src:
        target=root/"legal-archive"
        target.mkdir()
        for area in provoz.hovory.uloz.AREAS:
            copytree_hashed(src/area,target/area,root,sums)
    collect_muj_profil(root)
    t_bao = time.monotonic()
    with provoz.manager() as admin:
        token = provoz.p.login(provoz.p.credentials("reditelstvi-test", admin))
        try:
            value = provoz.p.request("GET", "test/data/reditelstvi", token=token)["data"]["data"]["vzorek"]
            (root/"openbao.sha256").write_text(hashlib.sha256(value.encode()).hexdigest()+"\n")
        finally:
            provoz._revoke_best_effort(token)
        req=Request(provoz.p.BASE+"sys/storage/raft/snapshot",headers={"X-Vault-Token":admin})
        with provoz.p.HTTP.open(req,timeout=180) as remote,(root/"openbao.snap").open("xb") as out:
            shutil.copyfileobj(remote,out)
    log_phase("openbao_snapshot", t_bao)

    t_garage = time.monotonic()
    for bucket in [name for name in provoz.p.BUCKETS if name != "hovory"]:
        with provoz.manager() as admin:
            key = provoz.key_for(bucket, admin)
        dst=root/"garage"/bucket
        dst.mkdir(parents=True)
        listing=[]
        with closing(provoz.client(key)) as s3:
            for pages in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket):
                for obj in pages.get("Contents",[]):
                    name=obj["Key"]
                    filename=hashlib.sha256(name.encode()).hexdigest()
                    reply=s3.get_object(Bucket=bucket,Key=name,IfMatch=obj["ETag"])
                    with closing(reply["Body"]) as stream,(dst/filename).open("xb") as out:
                        shutil.copyfileobj(stream,out,1024*1024)
                    if reply["ETag"]!=obj["ETag"] or (dst/filename).stat().st_size!=reply["ContentLength"]:
                        raise RuntimeError("Garage změnila objekt během sběru")
                    listing.append({"klic":name,"soubor":filename,"metadata":reply["Metadata"],"typ":reply.get("ContentType","application/octet-stream")})
        (dst/"seznam.json").write_text(json.dumps(listing,ensure_ascii=False))
    log_phase("garage_buckets", t_garage)
    chat = root / "zulip"
    chat.mkdir()
    with snapshot("polarita_zfs/data/zulip") as source:
        app = source / "aplikace"
        copyfile_hashed(app / "zulip-secrets.conf", chat / "zulip-secrets.conf", root, sums)
        copytree_hashed(app / "uploads", chat / "uploads", root, sums)
    copyfile_hashed("/srv/polarita/infra/zulip-test/conf/pozice.json", chat / "pozice.json", root, sums)
    (chat / "verze-obnovy").write_text("2\n")
    t_pc = time.monotonic()
    paperclip_stats = {"skipped_dirs": 0}
    with snapshot("polarita_zfs/data/paperclip") as source:
        target = root / "paperclip"
        target.mkdir()
        copyfile_hashed(source / "pozice.json", target / "pozice.json", root, sums)
        if (source / "rozhodnuti.json").exists():
            copyfile_hashed(source / "rozhodnuti.json", target / "rozhodnuti.json", root, sums)
        if (source / "finops.json").exists():
            copyfile_hashed(source / "finops.json", target / "finops.json", root, sums)
        copytree_hashed(source / "test", target / "data", root, sums, ignore=make_paperclip_ignore(source / "test", paperclip_stats))
    print(f"[sber] paperclip_optimalizace preskoceno_slozek={paperclip_stats['skipped_dirs']}", flush=True)
    log_phase("paperclip_copy", t_pc)
    infrastruktura.collect(root, snapshot)
    log_phase("zdroje_pred_db", t_sources)
    # Dohashování pouze dosud nezaúčtovaných souborů před vytvořením PITR bodu PostgreSQL.
    t_hashes = time.monotonic()
    for f in root.rglob("*"):
        if not f.is_symlink() and f.is_file():
            rel = str(f.relative_to(root))
            if rel not in sums:
                sums[rel] = hashfile(f)
    log_phase("hashovani_pred_db", t_hashes)
    # PostgreSQL logický export + čerstvý PITR WAL bod + minimální pgBackRest řetězec až na konci sběru.
    t_dump = time.monotonic()
    original = pg.proof(pg.DB,"postgres").hex()
    with subprocess.Popen(["incus","exec","-T",pg.DB,"--","runuser","-u","postgres","--",
                           pg.PG+"pg_dumpall","--no-tablespaces"],stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE,stderr=subprocess.DEVNULL) as dump:
        with dump.stdout, gzip.open(root/"cluster.sql.gz","wb",compresslevel=1) as out:
            shutil.copyfileobj(dump.stdout,out)
        if dump.wait():
            raise RuntimeError("Export databází selhal")
    if pg.proof(pg.DB,"postgres").hex()!=original:
        raise RuntimeError("Během sběru se změnila struktura databází")
    (root/"postgres.sha256").write_text(original+"\n")
    log_phase("pg_dumpall", t_dump)
    t_wal = time.monotonic()
    point = subprocess.run(["incus","exec","-T",pg.DB,"--","bash","-se"],
                           input=(TEST/"zalohy/wal-sber.sh").read_bytes(),stdout=subprocess.PIPE,
                           check=True,timeout=1800).stdout.decode().splitlines()[-1]
    if not re.fullmatch(r"polarita_[0-9a-f]{32} [0-9A-F]+/[0-9A-F]+ [0-9A-F]+/[0-9A-F]+", point):
        raise RuntimeError("Chybí cílový bod obnovy v potvrzeném WAL segmentu")
    (root/"pitr-cil.txt").write_text(point+"\n")
    log_phase("wal_sber", t_wal)
    t_backrest = time.monotonic()
    with snapshot("polarita_zfs/data/postgres") as src:
        backrest_src = src / "test/pgbackrest"
        rel_paths = select_pgbackrest_paths(backrest_src)
        subprocess.run(["tar","-cf",str(root/"pgbackrest.tar"),"-C",str(backrest_src),*rel_paths],check=True)
    log_phase("pgbackrest_tar", t_backrest)
    for rel_name in ("cluster.sql.gz", "postgres.sha256", "pitr-cil.txt", "pgbackrest.tar"):
        sums[rel_name] = hashfile(root / rel_name)
    (root/"soubory.sha256.json").write_text(json.dumps(sums,sort_keys=True))
    return len(sums)


def backup():
    t_total=time.monotonic()
    env=rest_env()
    ensure_repo(env)
    cleanup_stale_stages(BACKUPS)
    with TemporaryDirectory(prefix=STAGE_PREFIX,dir=BACKUPS) as stage:
        root=Path(stage)
        t_collect=time.monotonic()
        count=collect(root)
        log_phase("collect",t_collect)
        t_restic=time.monotonic()
        result=rest(env,"backup","--json","--host","polarita-hq","--tag","firma-test",".",cwd=root,stdout=subprocess.PIPE)
        log_phase("restic_backup",t_restic)
    summary=[json.loads(line) for line in result.stdout.splitlines()]
    snap=next(row["snapshot_id"] for row in summary if row["message_type"]=="summary")
    t_check=time.monotonic()
    rest(env,"check","--read-data",stdout=subprocess.DEVNULL)
    log_phase("restic_check",t_check)
    temp=WORK/".posledni-otisk"
    temp.write_text(snap+"\n")
    temp.replace(WORK/"posledni-otisk")
    log_phase("celkem",t_total)
    print(f"Restic uložil {count} souborů v šifrovaném snapshotu {snap} a přečetl data při kontrole.",flush=True)
    return snap


if __name__=="__main__":
    if socket.gethostname().split(".")[0]!="polarita-hq" or os.geteuid():
        raise SystemExit("Záloha patří do firemní VM")
    os.umask(0o077)
    with (WORK/".sber").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        backup()
