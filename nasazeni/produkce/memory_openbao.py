#!/usr/bin/env python3
"""Doručení tajemství z OpenBao / TPM2-sealed systemd-creds do `tmpfs` (`/run`) pro kontejner `memory`."""

from __future__ import annotations

import fcntl
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys

sys.path.insert(0, "/srv/polarita/infra/openbao-test/bin")
import pristupy as p  # type: ignore

ROLE = os.environ.get("MEMORY_OPENBAO_ROLE", "memory-svc")
CONTAINER = os.environ.get("MEMORY_CONTAINER", "memory")
HOST_HOME = Path("/run/polarita-memory")
BRANA_GROUP = os.environ.get("MEMORY_BRANA_GROUP", "polarita-pamet")
TPM_CRED_DIR = Path("/etc/polarita/memory-svc")
TPM_CRED_FILE = TPM_CRED_DIR / "memory-svc.cred"

FILES = {
    "api-token": "memory/api-token",
    "db-password": "memory/db-password",
}

WRITE_TMPFS = """
import os, grp, tempfile, subprocess, hmac, sys, json
from pathlib import Path
if subprocess.check_output(['findmnt','-no','FSTYPE','/run']).strip() != b'tmpfs':
    raise RuntimeError('Vyžadováno tmpfs na /run')
folder = Path(sys.argv[1])
group_name = sys.argv[2]
allowed = tuple(sys.argv[3].split(','))
folder.mkdir(mode=0o750, exist_ok=True)
gid = grp.getgrnam(group_name).gr_gid
if folder.is_symlink() or folder.stat().st_uid != 0:
    raise PermissionError
os.chown(folder, 0, gid)
os.chmod(folder, 0o750)
changes = []
for name, value in json.load(sys.stdin).items():
    if name not in allowed:
        raise ValueError(f'Nepovolený klíč: {name}')
    path = folder / name
    data = (value + '\\n').encode()
    if not path.is_symlink() and path.is_file() and hmac.compare_digest(path.read_bytes(), data):
        os.chown(path, 0, gid)
        os.chmod(path, 0o640)
        continue
    fd, tmp = tempfile.mkstemp(dir=folder)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            os.fchown(f.fileno(), 0, gid)
            os.fchmod(f.fileno(), 0o640)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)
    changes.append(name)
print(len(changes))
"""


def _validate_values(values: dict[str, str]) -> dict[str, str]:
    if not re.fullmatch(r"[a-f0-9]{64}", str(values.get("api-token") or "")):
        raise ValueError("Neplatný formát api-token")
    if not re.fullmatch(r"[a-f0-9]{48,64}", str(values.get("db-password") or "")):
        raise ValueError("Neplatný formát db-password")
    return {"api-token": values["api-token"], "db-password": values["db-password"]}


def init_tpm_cred() -> bool:
    """Idempotentně vygeneruje a TPM2-zašifruje tajemství pro `memory` bez tisku hodnot."""
    TPM_CRED_DIR.mkdir(mode=0o700, exist_ok=True)
    os.chown(TPM_CRED_DIR, 0, 0)
    os.chmod(TPM_CRED_DIR, 0o700)
    if TPM_CRED_FILE.exists():
        st = TPM_CRED_FILE.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or stat.S_IMODE(st.st_mode) != 0o600:
            raise PermissionError("Chybná práva memory-svc.cred")
        return False
    raw = json.dumps(
        {
            "api-token": secrets.token_hex(32),
            "db-password": secrets.token_hex(24),
        }
    ).encode("utf-8")
    tmp = TPM_CRED_DIR / ".memory-svc.cred.tmp"
    try:
        subprocess.run(
            [
                "/usr/bin/systemd-creds",
                "encrypt",
                "--with-key=tpm2",
                "--tpm2-pcrs=7",
                "--name=memory-svc",
                "-",
                str(tmp),
            ],
            input=raw,
            capture_output=True,
            check=True,
            timeout=90,
        )
        os.chmod(tmp, 0o600)
        os.replace(tmp, TPM_CRED_FILE)
    finally:
        tmp.unlink(missing_ok=True)
    return True


def fetch(*, require_openbao: bool = False) -> tuple[dict[str, str], str]:
    """Načte tajemství prioritně z OpenBao role `memory-svc`; při `require_openbao=False` fallback na TPM2."""
    openbao_err: Exception | None = None
    try:
        if not (p.WORK / "uzamceno").exists():
            p.HTTP = p.build_opener(
                p.ProxyHandler({}),
                p.HTTPSHandler(context=p.ssl.create_default_context(cafile=str(p.WORK / "ca.crt"))),
            )
            with p.relace(p.recover("bao-sprava")) as manager:
                creds = p.credentials(ROLE, manager)
                with p.relace(creds) as session:
                    values: dict[str, str] = {}
                    for name, key in FILES.items():
                        res = p.request("GET", "test/data/" + key, token=session)
                        values[name] = res["data"]["data"]["value"]
                    return _validate_values(values), "openbao"
        else:
            openbao_err = RuntimeError("Trezor OpenBao je uzamčen.")
    except Exception as exc:
        openbao_err = exc

    if require_openbao:
        raise RuntimeError(f"OpenBao role {ROLE} není dostupná ({type(openbao_err).__name__ if openbao_err else 'unknown'})")

    if not TPM_CRED_FILE.is_file():
        raise RuntimeError("Chybí role memory-svc v OpenBao i soubor /etc/polarita/memory-svc/memory-svc.cred")
    dec = subprocess.run(
        ["/usr/bin/systemd-creds", "decrypt", "--name=memory-svc", str(TPM_CRED_FILE), "-"],
        capture_output=True,
        check=True,
        timeout=90,
    ).stdout
    return _validate_values(json.loads(dec.decode("utf-8"))), "tpm2"


def _run(cmd: list[str], data: bytes | None = None) -> bytes:
    return subprocess.run(cmd, input=data, capture_output=True, check=True, timeout=180).stdout


def setup_postgres_role(values: dict[str, str], *, pg_ct: str = "postgres-test") -> None:
    """Nastaví PostgreSQL roli `memory_svc` a databázi `db_memory` bez úniku hesla do logu."""
    pwd_q = "'" + values["db-password"].replace("'", "''") + "'"
    sql = (
        "DO $$ DECLARE v_pwd text := " + pwd_q + "; BEGIN "
        "IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'memory_svc') THEN "
        "EXECUTE 'CREATE ROLE memory_svc WITH LOGIN PASSWORD ' || quote_literal(v_pwd); "
        "ELSE "
        "EXECUTE 'ALTER ROLE memory_svc WITH PASSWORD ' || quote_literal(v_pwd); "
        "END IF; "
        "END $$; "
        "SELECT 'CREATE DATABASE db_memory OWNER memory_svc' "
        "WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'db_memory') \\gexec\n"
    )
    _run(["incus", "exec", "-T", pg_ct, "--", "su", "-", "postgres", "-c", "psql -v ON_ERROR_STOP=1"], data=sql.encode("utf-8"))


def sync(values: dict[str, str]) -> None:
    changed_ct = int(
        _run(
            [
                "incus",
                "exec",
                "-T",
                CONTAINER,
                "--",
                "python3",
                "-I",
                "-B",
                "-c",
                WRITE_TMPFS,
                "/run/memory-service",
                "memory-svc",
                "api-token,db-password",
            ],
            data=json.dumps(values).encode(),
        )
    )
    _run(
        [
            "python3",
            "-I",
            "-B",
            "-c",
            WRITE_TMPFS,
            str(HOST_HOME),
            BRANA_GROUP,
            "api-token",
        ],
        data=json.dumps({"api-token": values["api-token"]}).encode(),
    )
    if changed_ct:
        _run(["incus", "exec", "-T", CONTAINER, "--", "systemctl", "restart", "memory-service.service"])


def deliver(
    check: bool = False,
    init_tpm: bool = False,
    setup_pg: bool = False,
    require_openbao: bool = False,
) -> None:
    if os.getuid() != 0:
        raise PermissionError("Vyžadován root")
    os.umask(0o077)
    with open("/run/polarita-memory-openbao.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if init_tpm:
            created = init_tpm_cred()
            print(f"tpm_cred_initialized={created}")
        values, source = fetch(require_openbao=require_openbao)
        if check:
            print(f"Tajemství memory-svc ověřena (source={source}).")
            return
        if setup_pg:
            setup_postgres_role(values)
            print("PostgreSQL role memory_svc a databáze db_memory připraveny.")
        sync(values)
        print(f"Doručení tajemství pro kontejner memory dokončeno (source={source}).")


if __name__ == "__main__":
    try:
        deliver(
            check="--kontrola" in sys.argv,
            init_tpm="--init-tpm" in sys.argv,
            setup_pg="--setup-pg" in sys.argv,
            require_openbao="--require-openbao" in sys.argv,
        )
    except Exception as exc:
        print("Chyba doručení paměťových údajů:", type(exc).__name__, getattr(exc, "code", ""), file=sys.stderr)
        raise SystemExit(1)
