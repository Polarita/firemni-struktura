#!/usr/bin/env python3
"""Šifrovaná off-site replikace Restic záloh z polarita-hq na vzdálený append-only REST server (Blok 6, 3-2-1-1-0).

Čte výhradně necitlivou konfiguraci z /etc/polarita/restic-offsite/config.json a tajemství
dešifruje za běhu z TPM2 systemd-creds obálek do paměti (nikdy je netiskne ani neukládá v čitelné podobě).
"""
from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import urllib.parse

CONFIG_PATH = Path("/etc/polarita/restic-offsite/config.json")
LOCAL_PRISTUP_ROOT = Path("/srv/polarita/data/bootstrap-test/restic-test")
LOCAL_REPO = "rest:https://10.239.33.15:8443/polarita-test/firma/"
LOCAL_USER = "polarita-test"
LOCAL_CA = "/srv/polarita/infra/restic-test/server.crt"
LOCK_FILE = Path("/srv/polarita/infra/restic-test/.offsite-sync.lock")
RECEIPT_FILE = Path("/srv/polarita/infra/restic-test/posledni-offsite-zaloha.json")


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


def main() -> int:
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

    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOCK_FILE.open("w") as lf:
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
            copy_env = {
                **remote_env,
                "RESTIC_FROM_REPOSITORY": LOCAL_REPO.replace(
                    "https://",
                    f"https://{urllib.parse.quote(LOCAL_USER, safe='')}:{urllib.parse.quote(local_http, safe='')}@",
                    1,
                ),
                "RESTIC_FROM_PASSWORD": local_pass,
            }

            # 1. Zkontroluj / inicializuj vzdálený repozitář se shodnými chunker parametry
            probe = run_restic(str(combined_ca), remote_env, ["snapshots", "--no-lock", "--json"], check=False)
            if probe.returncode == 10:
                init_res = run_restic(
                    str(combined_ca),
                    copy_env,
                    ["init", "--repository-version", "2", "--copy-chunker-params"],
                    check=False,
                )
                if init_res.returncode != 0:
                    raise RuntimeError(f"Inicializace off-site repozitáře selhala ({init_res.returncode}): {init_res.stderr.strip()}")
            elif probe.returncode != 0:
                raise RuntimeError(f"Ověření off-site repozitáře selhalo ({probe.returncode}): {probe.stderr.strip()}")

            # 2. Zkopíruj všechny nové šifrované snímky (--no-lock na append-only repozitáři není nutné, ale copy tvoří nový snapshot)
            copy_res = run_restic(str(combined_ca), copy_env, ["copy"], check=False)
            if copy_res.returncode != 0:
                raise RuntimeError(f"Off-site restic copy selhalo ({copy_res.returncode}): {copy_res.stderr.strip()}")

            # 3. Ověř seznam snímků na off-site straně a zapiš necitlivé potvrzení
            snaps_res = run_restic(str(combined_ca), remote_env, ["snapshots", "--no-lock", "--json"], check=True)
            snaps = json.loads(snaps_res.stdout or "[]")
            snaps.sort(key=lambda s: s.get("time", ""))
            latest = snaps[-1] if snaps else {}
            cert_sha = hashlib.sha256(Path(remote_ca).read_bytes()).hexdigest()

            receipt = {
                "cas_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "pocet_snimku": len(snaps),
                "posledni_snimek_id": latest.get("id", ""),
                "posledni_snimek_cas": latest.get("time", ""),
                "ca_pem_sha256": cert_sha,
                "rezim": "append-only-rest-tls",
            }
            RECEIPT_FILE.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.chmod(RECEIPT_FILE, 0o600)
            print(json.dumps(receipt, ensure_ascii=False))
        finally:
            if combined_ca.exists():
                combined_ca.unlink()
    return 0


if __name__ == "__main__":
    sys.exit(main())
