#!/usr/bin/env python3
"""Automatické obnovování Let's Encrypt certifikátů (auth + firma.polarita.cz) přes Cloudflare DNS-01.

Tajemství API tokenu čte výhradně ze šifrovaného systemd-creds souboru
`/etc/polarita/acme-cloudflare/cf-api-token.cred`, zapíše jej jen po dobu běhu do
dočasného souboru s právy 0600 v `0700` složce a po skončení jej bezpečně smaže.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile

CRED_PATH = Path("/etc/polarita/acme-cloudflare/cf-api-token.cred")
ACME_BASE = Path("/srv/polarita/data/acme-reditelstvi")
DOMAINS = ("auth.polarita.cz", "firma.polarita.cz")


def load_cf_token() -> str:
    return subprocess.check_output(
        ["systemd-creds", "decrypt", "--name=cf-api-token", str(CRED_PATH), "-"],
        text=True,
    ).strip()


def normalize_renewal_conf(domain: str, ini_path: Path) -> None:
    conf = ACME_BASE / "config" / "renewal" / f"{domain}.conf"
    if not conf.is_file():
        return
    lines = conf.read_text(encoding="utf-8").splitlines()
    out: list[str] = []
    seen_auth = False
    seen_creds = False
    seen_prop = False
    for line in lines:
        s = line.strip()
        if s.startswith("manual_auth_hook") or s.startswith("manual_cleanup_hook"):
            continue
        if s.startswith("authenticator"):
            out.append("authenticator = dns-cloudflare")
            seen_auth = True
            continue
        if s.startswith("dns_cloudflare_credentials"):
            out.append(f"dns_cloudflare_credentials = {ini_path}")
            seen_creds = True
            continue
        if s.startswith("dns_cloudflare_propagation_seconds"):
            out.append("dns_cloudflare_propagation_seconds = 25")
            seen_prop = True
            continue
        out.append(line)
    if not seen_auth:
        out.append("authenticator = dns-cloudflare")
    if not seen_creds:
        out.append(f"dns_cloudflare_credentials = {ini_path}")
    if not seen_prop:
        out.append("dns_cloudflare_propagation_seconds = 25")
    conf.write_text("\n".join(out) + "\n", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description="Obnova certifikátů Polarita přes Cloudflare DNS-01")
    ap.add_argument("--dry-run", action="store_true", help="Simulace proti Let's Encrypt staging bez přepisu certifikátů")
    args = ap.parse_args()

    token = load_cf_token()
    with tempfile.TemporaryDirectory(prefix="polarita-cf-acme-") as tmpdir:
        os.chmod(tmpdir, 0o700)
        ini_path = Path(tmpdir) / "cf.ini"
        fd = os.open(str(ini_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, f"dns_cloudflare_api_token = {token}\n".encode("utf-8"))
        finally:
            os.close(fd)

        for dom in DOMAINS:
            normalize_renewal_conf(dom, ini_path)

        # certbot renew nepodporuje více --cert-name najednou -> spustíme pro každou doménu čistě zvlášť
        rc = 0
        for dom in DOMAINS:
            per_cmd = [
                "certbot",
                "renew",
                "--non-interactive",
                "--no-random-sleep-on-renew",
                "--cert-name", dom,
                "--config-dir", str(ACME_BASE / "config"),
                "--work-dir", str(ACME_BASE / "work"),
                "--logs-dir", str(ACME_BASE / "logs"),
                "--authenticator", "dns-cloudflare",
                "--dns-cloudflare-credentials", str(ini_path),
                "--dns-cloudflare-propagation-seconds", "15",
            ]
            if args.dry_run:
                per_cmd.append("--dry-run")
            else:
                per_cmd.extend(["--deploy-hook", "systemctl restart polarita-reditelstvi-tls.service"])
            print(f"[acme-cf] Obnovuji {dom} (dry_run={args.dry_run})...", flush=True)
            res = subprocess.run(per_cmd)
            if res.returncode != 0:
                rc = res.returncode
        return rc


if __name__ == "__main__":
    sys.exit(main())
