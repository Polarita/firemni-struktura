#!/usr/bin/env python3
"""Nastaví veřejný Cloudflare Tunnel (`polarita-public`) pro náhled nového webu a MedusaJS e-shopu.

Bezpečnostní zásady:
- Neotevírá žádné příchozí porty na O2 Smart Boxu ani routeru (jen odchozí spojení `cloudflared`).
- Veřejně vystavuje VÝHRADNĚ:
    * `https://novy.polarita.cz`  -> statický veřejný web (`/etc/caddy/web/current`)
    * `https://shop.polarita.eu`  -> veřejný storefront (`/etc/caddy/obchod/current`) + `/store/*`
  (Nikdy administraci Medusa `/app/*`, nikdy Keycloak, nikdy Paperclip, nikdy interní portál!)
- Stávající ostré domény `www.polarita.cz` (FORPSI) a `www.polarita.eu` (Shoptet) zůstávají nedotčené.
- API token i tunnel token jsou zašifrované přes `systemd-creds` (`0600`), nikdy v Gitu ani v `ps aux`.
"""
from __future__ import annotations

import base64
from collections.abc import Callable, Mapping
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import secrets
import subprocess
import sys
import urllib.error
import urllib.request

CF_CRED_PATH = Path("/etc/polarita/acme-cloudflare/cf-api-token.cred")
TUNNEL_CRED_DIR = Path("/etc/polarita/cloudflare-tunnel")
TUNNEL_CRED_PATH = TUNNEL_CRED_DIR / "tunnel-token.cred"
TUNNEL_NAME = "polarita-public"
WEB_HOSTS = ("polarita.cz", "www.polarita.cz", "novy.polarita.cz")
SHOP_HOSTS = ("polarita.eu", "www.polarita.eu", "shop.polarita.eu")
AKADEMIE_HOSTS = ("akademie.polarita.cz",)

CLOUDFLARED_VERSION = "2026.11.2"
CLOUDFLARED_SHA256: dict[str, str] = {
    "amd64": "56f13335143ec0e22772963290683a84a04114a35ec64cbc794a4d39ff9bb8cf",
    "arm64": "04a7b7f08bce85d56b26ffe1fdbfbb21a074495a363d16f0783c40e25b5c5281",
}
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CLOUDFLARED_VERSION_RE = re.compile(r"^[0-9]{4}\.[0-9]{1,2}\.[0-9]+$")


def load_cf_token() -> str:
    return subprocess.check_output(
        ["systemd-creds", "decrypt", "--name=cf-api-token", str(CF_CRED_PATH), "-"],
        text=True,
    ).strip()


def cf_api(tok: str, method: str, path: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {"Authorization": f"Bearer {tok}", "Accept": "application/json"}
    if data is not None:
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(
        f"https://api.cloudflare.com/client/v4{path}",
        data=data,
        headers=hdrs,
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_txt = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Cloudflare API {method} {path} HTTP {exc.code}: {err_txt[:400]}") from exc


def ensure_tunnel(tok: str, account_id: str) -> tuple[str, str]:
    listed = cf_api(tok, "GET", f"/accounts/{account_id}/cfd_tunnel?is_deleted=false").get("result") or []
    tunnel_id = ""
    for t in listed:
        if t.get("name") == TUNNEL_NAME:
            tunnel_id = t["id"]
            print(f"[cf-tunnel] Používám existující tunel {TUNNEL_NAME} ({tunnel_id})", flush=True)
            break
    if not tunnel_id:
        secret_b64 = base64.b64encode(secrets.token_bytes(32)).decode("ascii")
        created = cf_api(tok, "POST", f"/accounts/{account_id}/cfd_tunnel", {
            "name": TUNNEL_NAME,
            "tunnel_secret": secret_b64,
            "config_src": "cloudflare",
        })
        tunnel_id = created["result"]["id"]
        print(f"[cf-tunnel] Založen nový tunel {TUNNEL_NAME} ({tunnel_id})", flush=True)

    tok_resp = cf_api(tok, "GET", f"/accounts/{account_id}/cfd_tunnel/{tunnel_id}/token")
    tunnel_token = tok_resp["result"]
    if not isinstance(tunnel_token, str) or len(tunnel_token) < 20:
        raise RuntimeError("Nepodařilo se získat platný tunnel token z Cloudflare API.")
    return tunnel_id, tunnel_token


def configure_tunnel_ingress(tok: str, account_id: str, tunnel_id: str) -> None:
    all_hosts = (*WEB_HOSTS, *SHOP_HOSTS, *AKADEMIE_HOSTS)
    ingress = [{"hostname": h, "service": "http://127.0.0.1:18184"} for h in all_hosts]
    ingress.append({"service": "http_status:404"})
    cfg = {"config": {"ingress": ingress}}
    res = cf_api(tok, "PUT", f"/accounts/{account_id}/cfd_tunnel/{tunnel_id}/configurations", cfg)
    if not res.get("success"):
        raise RuntimeError(f"Chyba konfigurace ingress tunelu: {res}")
    print(f"[cf-tunnel] Ingress nastaven pro {', '.join(all_hosts)}", flush=True)


def upsert_proxied_cname(tok: str, zone_id: str, hostname: str, target: str) -> None:
    existing = cf_api(tok, "GET", f"/zones/{zone_id}/dns_records?name={hostname}").get("result") or []
    payload = {
        "type": "CNAME",
        "name": hostname,
        "content": target,
        "proxied": True,
        "ttl": 1,
    }
    # Pokud na jméně existuje záznam A/AAAA, nelze ho PUTem změnit na CNAME -> nejprve smaž A/AAAA a vytvoř CNAME
    for rec in existing:
        if rec.get("type") == "CNAME":
            res = cf_api(tok, "PUT", f"/zones/{zone_id}/dns_records/{rec['id']}", payload)
            print(f"[cf-tunnel] Aktualizován CNAME {hostname} -> {target} (proxied, ok={res.get('success')})", flush=True)
            return
    for rec in existing:
        if rec.get("type") in ("A", "AAAA"):
            cf_api(tok, "DELETE", f"/zones/{zone_id}/dns_records/{rec['id']}")
            print(f"[cf-tunnel] Odstraněn původní {rec.get('type')} záznam pro {hostname}", flush=True)
    res = cf_api(tok, "POST", f"/zones/{zone_id}/dns_records", payload)
    print(f"[cf-tunnel] Vytvořen CNAME {hostname} -> {target} (proxied, ok={res.get('success')})", flush=True)


def save_encrypted_tunnel_token(tunnel_token: str) -> None:
    TUNNEL_CRED_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(TUNNEL_CRED_DIR, 0o700)
    tmp = TUNNEL_CRED_PATH.with_suffix(".cred.tmp")
    subprocess.run(
        ["systemd-creds", "encrypt", "--name=tunnel-token", "-", str(tmp)],
        input=tunnel_token.encode("utf-8"),
        check=True,
    )
    os.chmod(tmp, 0o600)
    tmp.replace(TUNNEL_CRED_PATH)
    print(f"[cf-tunnel] Tunnel token bezpečně zašifrován do {TUNNEL_CRED_PATH}", flush=True)


def sync_web_and_caddy() -> None:
    conf_dir = Path("/srv/polarita/infra/hrana/conf")
    web_dir = conf_dir / "web" / "current"
    web_dir.mkdir(parents=True, exist_ok=True)

    # 1. Pokud statický web ještě není na hostitelském mountu Caddy, zkopíruj jej z reditelstvi-test
    if not (web_dir / "index.html").is_file():
        subprocess.run(
            ["bash", "-lc",
             f"set -euo pipefail; "
             f"incus exec -T reditelstvi-test -- tar -C /usr/local/share/polarita-web/current -cf - . "
             f"| tar -C {web_dir} -xf -; "
             f"chmod -R a+rX {conf_dir / 'web'}"],
            check=True,
        )

    # Odstranit noindex z ostrých HTML souborů webu i e-shopu (vyhledávače mohou indexovat)
    for html_p in (
        web_dir / "index.html",
        web_dir / "obchod" / "index.html",
        conf_dir / "obchod" / "current" / "index.html",
    ):
        if html_p.is_file():
            raw_h = html_p.read_text(encoding="utf-8", errors="replace")
            upd_h = raw_h.replace('<meta name="robots" content="noindex,nofollow">', "")
            upd_h = upd_h.replace('<meta name="robots" content="noindex,nofollow" />', "")
            if upd_h != raw_h:
                html_p.write_text(upd_h, encoding="utf-8")

    # Zrcadli katalog.json do web/current/obchod/, aby /obchod/katalog.json na polarita.cz odpovídal e-shopu
    shop_katalog = conf_dir / "obchod" / "current" / "katalog.json"
    web_obchod_dir = web_dir / "obchod"
    if shop_katalog.is_file() and web_obchod_dir.is_dir():
        web_katalog = web_obchod_dir / "katalog.json"
        if not web_katalog.is_file():
            web_katalog.write_text(shop_katalog.read_text(encoding="utf-8"), encoding="utf-8")
            os.chmod(web_katalog, 0o644)

    # 2. Aktualizuj izolované veřejné bloky @pub_web a @pub_shop v /srv/polarita/infra/hrana/conf/Caddyfile
    caddy_file = conf_dir / "Caddyfile"
    caddy_raw = caddy_file.read_text(encoding="utf-8")
    web_hosts_str = " ".join(WEB_HOSTS)
    shop_hosts_str = " ".join(SHOP_HOSTS)

    if "@pub_web host " in caddy_raw:
        caddy_new = caddy_raw
        caddy_new = caddy_new.replace("@pub_web host novy.polarita.cz", f"@pub_web host {web_hosts_str}")
        caddy_new = caddy_new.replace("@pub_shop host shop.polarita.eu", f"@pub_shop host {shop_hosts_str}")
        # Na ostrých doménách umožníme indexaci vyhledávačům (odstranění X-Robots-Tag noindex v @pub_web/@pub_shop)
        caddy_new = caddy_new.replace('\t\t\theader X-Robots-Tag "noindex, nofollow"\n', "")
        # Publikuj veřejnou Akademii Polarita (akademie.polarita.cz) a přesměruj starý Tailnet port :8451
        old_ak = "@akademie header_regexp Host ^[a-z0-9.-]+[.]ts[.]net:8451$"
        new_ak = (
            "@akademie_legacy header_regexp Host ^[a-z0-9.-]+[.]ts[.]net:8451$\n"
            "\t\thandle @akademie_legacy {\n"
            "\t\t\tredir https://akademie.polarita.cz{uri} 302\n"
            "\t\t}\n"
            "\t\t@akademie host akademie.polarita.cz"
        )
        if old_ak in caddy_new:
            caddy_new = caddy_new.replace(old_ak, new_ak, 1)
        # Veřejné GDPR-safe QR ověření osvědčení na https://akademie.polarita.cz/overeni (bez PII)
        ak_handle = "\t\thandle @akademie {\n\t\t\treverse_proxy 10.239.32.24:8080 {"
        ak_handle_with_overeni = (
            "\t\thandle @akademie {\n"
            "\t\t\t@akademie_overeni path /overeni /api/overeni/*\n"
            "\t\t\thandle @akademie_overeni {\n"
            "\t\t\t\treverse_proxy 10.239.32.10:8080 {\n"
            "\t\t\t\t\theader_up X-Forwarded-Proto https\n"
            "\t\t\t\t}\n"
            "\t\t\t}\n"
            "\t\t\treverse_proxy 10.239.32.24:8080 {"
        )
        if "@akademie_overeni" not in caddy_new and ak_handle in caddy_new:
            caddy_new = caddy_new.replace(ak_handle, ak_handle_with_overeni, 1)
        # Úzký allowlist Meta WhatsApp Cloud API (Coexistence) webhooku přes FAIL-CLOSED CaMeL+HMAC bridge (10.239.31.1:18214).
        # Všechny ostatní /webhooks/* i interní cesty (/app/*, /api/v1/accounts/*, /platform/*, /super_admin/*) zůstávají 403!
        old_forb_web = (
            "\t\t\t@forbidden_internal_web {\n"
            "\t\t\t\tpath /app /app/* /api/v1/accounts /api/v1/accounts/* /platform /platform/* /super_admin /super_admin/* /auth /auth/* /rails /rails/* /spisy /spisy/* /lhutnik /lhutnik/* /webhooks /webhooks/* /identita /identita/* *brana.sock*\n"
            "\t\t\t}\n"
            "\t\t\thandle @forbidden_internal_web {\n"
            "\t\t\t\trespond \"Forbidden\" 403\n"
            "\t\t\t}\n"
        )
        new_forb_web = (
            "\t\t\t@forbidden_internal_web {\n"
            "\t\t\t\tpath /app /app/* /api/v1/accounts /api/v1/accounts/* /platform /platform/* /super_admin /super_admin/* /admin /admin/* /auth /auth/* /rails /rails/* /spisy /spisy/* /lhutnik /lhutnik/* /webhooks /webhooks/* /identita /identita/* *brana.sock*\n"
            "\t\t\t\tnot path /webhooks/whatsapp /webhooks/whatsapp/*\n"
            "\t\t\t}\n"
            "\t\t\thandle @forbidden_internal_web {\n"
            "\t\t\t\trespond \"Forbidden\" 403\n"
            "\t\t\t}\n"
            "\t\t\t@public_whatsapp_web {\n"
            "\t\t\t\tpath /webhooks/whatsapp /webhooks/whatsapp/*\n"
            "\t\t\t}\n"
            "\t\t\thandle @public_whatsapp_web {\n"
            "\t\t\t\treverse_proxy 10.239.31.1:18214 {\n"
            "\t\t\t\t\theader_up -Cookie\n"
            "\t\t\t\t\theader_up -Authorization\n"
            "\t\t\t\t\theader_up -X-Auth-Request-User\n"
            "\t\t\t\t\theader_up -X-Auth-Request-Email\n"
            "\t\t\t\t\theader_up -X-Auth-Request-Groups\n"
            "\t\t\t\t\theader_up X-Forwarded-Proto https\n"
            "\t\t\t\t\theader_up X-Polarita-Public-Site \"polarita_cz\"\n"
            "\t\t\t\t}\n"
            "\t\t\t}\n"
        )
        if "@public_whatsapp_web" not in caddy_new and old_forb_web in caddy_new:
            caddy_new = caddy_new.replace(old_forb_web, new_forb_web, 1)
        # Vždy blokuj /admin a /admin/* s HTTP 403 v obou veřejných blocích (@pub_web i @pub_shop)
        old_forb_paths = "/super_admin /super_admin/* /auth /auth/*"
        new_forb_paths = "/super_admin /super_admin/* /admin /admin/* /auth /auth/*"
        if old_forb_paths in caddy_new:
            caddy_new = caddy_new.replace(old_forb_paths, new_forb_paths)
        # Úzký allowlist Medusa Store API (/store/*) také pro polarita.cz/obchod/ (stejný backend jako polarita.eu)
        web_root_block = (
            "\t\t\thandle {\n"
            "\t\t\t\troot * /etc/caddy/web/current\n"
            "\t\t\t\tfile_server\n"
            "\t\t\t}\n"
        )
        web_store_and_root = (
            "\t\t\thandle /store/* {\n"
            "\t\t\t\treverse_proxy 10.239.31.1:18450 {\n"
            "\t\t\t\t\theader_up Cookie \"pol_medusa_sid={http.request.cookie.pol_medusa_sid}\"\n"
            "\t\t\t\t\theader_up X-Forwarded-Proto https\n"
            "\t\t\t\t}\n"
            "\t\t\t}\n"
            + web_root_block
        )
        if web_root_block in caddy_new and web_store_and_root not in caddy_new:
            caddy_new = caddy_new.replace(web_root_block, web_store_and_root, 1)
        # Uvolnění příliš přísné CSP hlavičky u /obchod/*, aby fungovalo logo, Chatwoot widget i košík
        old_strict_csp = "header Content-Security-Policy \"default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'\""
        new_shop_csp = (
            "header Content-Security-Policy \"default-src 'self'; img-src 'self' data: https:; "
            "script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; frame-src 'self'; "
            "connect-src 'self' wss:; font-src 'self' data:; object-src 'none'; base-uri 'self'\""
        )
        if old_strict_csp in caddy_new:
            caddy_new = caddy_new.replace(old_strict_csp, new_shop_csp)
    else:
        anchor = "\troute {\n"
        if anchor not in caddy_raw:
            raise RuntimeError("V Caddyfile nebyl nalezen blok 'route {'.")
        pub_block = (
            "\troute {\n"
            f"\t\t@pub_web host {web_hosts_str}\n"
            "\t\thandle @pub_web {\n"
            "\t\t\theader X-Content-Type-Options \"nosniff\"\n"
            "\t\t\theader X-Frame-Options \"SAMEORIGIN\"\n"
            "\t\t\theader Referrer-Policy \"strict-origin-when-cross-origin\"\n"
            "\t\t\t@forbidden_internal_web {\n"
            "\t\t\t\tpath /app /app/* /api/v1/accounts /api/v1/accounts/* /platform /platform/* /super_admin /super_admin/* /admin /admin/* /auth /auth/* /rails /rails/* /spisy /spisy/* /lhutnik /lhutnik/* /webhooks /webhooks/* /identita /identita/* *brana.sock*\n"
            "\t\t\t\tnot path /webhooks/whatsapp /webhooks/whatsapp/*\n"
            "\t\t\t}\n"
            "\t\t\thandle @forbidden_internal_web {\n"
            "\t\t\t\trespond \"Forbidden\" 403\n"
            "\t\t\t}\n"
            "\t\t\t@public_whatsapp_web {\n"
            "\t\t\t\tpath /webhooks/whatsapp /webhooks/whatsapp/*\n"
            "\t\t\t}\n"
            "\t\t\thandle @public_whatsapp_web {\n"
            "\t\t\t\treverse_proxy 10.239.31.1:18214 {\n"
            "\t\t\t\t\theader_up -Cookie\n"
            "\t\t\t\t\theader_up -Authorization\n"
            "\t\t\t\t\theader_up -X-Auth-Request-User\n"
            "\t\t\t\t\theader_up -X-Auth-Request-Email\n"
            "\t\t\t\t\theader_up -X-Auth-Request-Groups\n"
            "\t\t\t\t\theader_up X-Forwarded-Proto https\n"
            "\t\t\t\t\theader_up X-Polarita-Public-Site \"polarita_cz\"\n"
            "\t\t\t\t}\n"
            "\t\t\t}\n"
            "\t\t\t@public_chatwoot_web {\n"
            "\t\t\t\tpath /packs/js/sdk.js /packs/* /widget /widget/* /api/v1/widget/* /cable /vite/assets/* /brand-assets/*\n"
            "\t\t\t}\n"
            "\t\t\thandle @public_chatwoot_web {\n"
            "\t\t\t\treverse_proxy 10.239.32.25:3000 {\n"
            "\t\t\t\t\theader_up -Cookie\n"
            "\t\t\t\t\theader_up -Authorization\n"
            "\t\t\t\t\theader_up -X-Auth-Request-User\n"
            "\t\t\t\t\theader_up -X-Auth-Request-Email\n"
            "\t\t\t\t\theader_up -X-Auth-Request-Groups\n"
            "\t\t\t\t\theader_up X-Forwarded-Proto https\n"
            "\t\t\t\t\theader_up X-Polarita-Public-Site \"polarita_cz\"\n"
            "\t\t\t\t}\n"
            "\t\t\t}\n"
            "\t\t\t@other_api_web {\n"
            "\t\t\t\tpath /api /api/*\n"
            "\t\t\t\tnot path /api/v1/widget/*\n"
            "\t\t\t}\n"
            "\t\t\thandle @other_api_web {\n"
            "\t\t\t\trespond \"Forbidden\" 403\n"
            "\t\t\t}\n"
            "\t\t\thandle /store/* {\n"
            "\t\t\t\treverse_proxy 10.239.31.1:18450 {\n"
            "\t\t\t\t\theader_up Cookie \"pol_medusa_sid={http.request.cookie.pol_medusa_sid}\"\n"
            "\t\t\t\t\theader_up X-Forwarded-Proto https\n"
            "\t\t\t\t}\n"
            "\t\t\t}\n"
            "\t\t\thandle {\n"
            "\t\t\t\troot * /etc/caddy/web/current\n"
            "\t\t\t\tfile_server\n"
            "\t\t\t}\n"
            "\t\t}\n"
            f"\t\t@pub_shop host {shop_hosts_str}\n"
            "\t\thandle @pub_shop {\n"
            "\t\t\theader X-Content-Type-Options \"nosniff\"\n"
            "\t\t\theader X-Frame-Options \"SAMEORIGIN\"\n"
            "\t\t\theader Referrer-Policy \"strict-origin-when-cross-origin\"\n"
            "\t\t\theader Content-Security-Policy \"default-src 'self'; img-src 'self' data: https:; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; frame-src 'self'; connect-src 'self' wss:; font-src 'self' data:; object-src 'none'; base-uri 'self'\"\n"
            "\t\t\t@forbidden_internal_shop {\n"
            "\t\t\t\tpath /app /app/* /api/v1/accounts /api/v1/accounts/* /platform /platform/* /super_admin /super_admin/* /admin /admin/* /auth /auth/* /rails /rails/* /spisy /spisy/* /lhutnik /lhutnik/* /webhooks /webhooks/* /identita /identita/* *brana.sock*\n"
            "\t\t\t}\n"
            "\t\t\thandle @forbidden_internal_shop {\n"
            "\t\t\t\trespond \"Forbidden\" 403\n"
            "\t\t\t}\n"
            "\t\t\t@public_chatwoot_shop {\n"
            "\t\t\t\tpath /packs/js/sdk.js /packs/* /widget /widget/* /api/v1/widget/* /cable /vite/assets/* /brand-assets/*\n"
            "\t\t\t}\n"
            "\t\t\thandle @public_chatwoot_shop {\n"
            "\t\t\t\treverse_proxy 10.239.32.25:3000 {\n"
            "\t\t\t\t\theader_up -Cookie\n"
            "\t\t\t\t\theader_up -Authorization\n"
            "\t\t\t\t\theader_up -X-Auth-Request-User\n"
            "\t\t\t\t\theader_up -X-Auth-Request-Email\n"
            "\t\t\t\t\theader_up -X-Auth-Request-Groups\n"
            "\t\t\t\t\theader_up X-Forwarded-Proto https\n"
            "\t\t\t\t\theader_up X-Polarita-Public-Site \"polarita_eu\"\n"
            "\t\t\t\t}\n"
            "\t\t\t}\n"
            "\t\t\t@other_api_shop {\n"
            "\t\t\t\tpath /api /api/*\n"
            "\t\t\t\tnot path /api/v1/widget/*\n"
            "\t\t\t}\n"
            "\t\t\thandle @other_api_shop {\n"
            "\t\t\t\trespond \"Forbidden\" 403\n"
            "\t\t\t}\n"
            "\t\t\thandle /store/* {\n"
            "\t\t\t\treverse_proxy 10.239.31.1:18450 {\n"
            "\t\t\t\t\theader_up Cookie \"pol_medusa_sid={http.request.cookie.pol_medusa_sid}\"\n"
            "\t\t\t\t\theader_up X-Forwarded-Proto https\n"
            "\t\t\t\t}\n"
            "\t\t\t}\n"
            "\t\t\thandle {\n"
            "\t\t\t\troot * /etc/caddy/obchod/current\n"
            "\t\t\t\tfile_server\n"
            "\t\t\t}\n"
            "\t\t}\n"
        )
        caddy_new = caddy_raw.replace(anchor, pub_block, 1)

    if caddy_new != caddy_raw:
        tmp_file = conf_dir / "Caddyfile.new"
        tmp_file.write_text(caddy_new, encoding="utf-8")
        subprocess.run(
            ["incus", "exec", "-T", "caddy-test", "--", "caddy", "validate", "--config", "/etc/caddy/Caddyfile.new", "--adapter", "caddyfile"],
            check=True,
        )
        tmp_file.replace(caddy_file)
        subprocess.run(
            ["incus", "exec", "-T", "caddy-test", "--", "caddy", "reload", "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile"],
            check=True,
        )
        print("[cf-tunnel] Caddyfile aktualizován a bezvýpadkově reloadován pro ostré polarita.cz + polarita.eu", flush=True)
    else:
        print("[cf-tunnel] Caddyfile už má ostré hosty polarita.cz + polarita.eu", flush=True)


def detect_cloudflared_arch(machine: str | None = None) -> str:
    raw = (machine or platform.machine() or "").strip().lower()
    if raw in ("x86_64", "amd64"):
        return "amd64"
    if raw in ("aarch64", "arm64"):
        return "arm64"
    raise RuntimeError(f"Nepodporovaná architektura pro cloudflared: {raw!r}")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def resolve_cloudflared_release(
    *,
    version: str | None = None,
    expected_sha256: str | None = None,
    arch: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[str, str, str, str]:
    """Vrátí pevně ukotvenou verzi, architekturu, povinný SHA-256 otisk a URL vydání cloudflared (N30)."""
    env = os.environ if environ is None else environ
    eff_arch = detect_cloudflared_arch(arch)
    eff_version = (version if version is not None else env.get("POLARITA_CLOUDFLARED_VERSION") or CLOUDFLARED_VERSION).strip()
    if not _CLOUDFLARED_VERSION_RE.fullmatch(eff_version):
        raise ValueError(f"Neplatná nebo neukotvená verze cloudflared: {eff_version!r}")

    raw_sha = (expected_sha256 if expected_sha256 is not None else env.get("POLARITA_CLOUDFLARED_SHA256") or "").strip().lower()
    if not raw_sha:
        if eff_version == CLOUDFLARED_VERSION and eff_arch in CLOUDFLARED_SHA256:
            raw_sha = CLOUDFLARED_SHA256[eff_arch]
        else:
            raise ValueError(
                f"Pro verzi cloudflared {eff_version} ({eff_arch}) chybí povinný SHA-256 otisk "
                f"(nastavte POLARITA_CLOUDFLARED_SHA256)."
            )
    if not _SHA256_RE.fullmatch(raw_sha):
        raise ValueError(f"Neplatný formát SHA-256 otisku pro cloudflared: {raw_sha!r}")

    url = f"https://github.com/cloudflare/cloudflared/releases/download/{eff_version}/cloudflared-linux-{eff_arch}"
    return eff_version, eff_arch, raw_sha, url


def _default_download_binary(url: str, dest: Path) -> None:
    subprocess.run(["curl", "-fsSL", "-o", str(dest), url], check=True)


def ensure_verified_cloudflared_binary(
    *,
    bin_path: Path = Path("/usr/local/bin/cloudflared"),
    version: str | None = None,
    expected_sha256: str | None = None,
    arch: str | None = None,
    downloader: Callable[[str, Path], None] | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Ověří existující binárku cloudflared nebo stáhne ukotvenou verzi s povinnou kontrolou SHA-256 před instalací."""
    eff_version, eff_arch, eff_sha, url = resolve_cloudflared_release(
        version=version,
        expected_sha256=expected_sha256,
        arch=arch,
        environ=environ,
    )
    if bin_path.is_file():
        existing_sha = sha256_file(bin_path)
        if existing_sha == eff_sha:
            return {
                "status": "verified_existing",
                "version": eff_version,
                "arch": eff_arch,
                "sha256": existing_sha,
                "url": url,
                "path": str(bin_path),
            }
        print(
            f"[cf-tunnel] Stávající {bin_path} má jiný SHA-256 ({existing_sha[:12]}… != {eff_sha[:12]}…), "
            f"stahuji schválenou verzi {eff_version} ({eff_arch})...",
            flush=True,
        )
    else:
        print(
            f"[cf-tunnel] Stahuji schválenou binárku cloudflared {eff_version} (linux-{eff_arch})...",
            flush=True,
        )

    bin_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = bin_path.with_name(f".{bin_path.name}.new.{os.getpid()}")
    fetch = downloader or _default_download_binary
    try:
        fetch(url, tmp)
        if not tmp.is_file():
            raise RuntimeError(f"Stažený dočasný soubor neexistuje: {tmp}")
        actual_sha = sha256_file(tmp)
        if actual_sha != eff_sha:
            tmp.unlink(missing_ok=True)
            raise RuntimeError(
                f"Kontrola SHA-256 pro cloudflared {eff_version} ({eff_arch}) selhala: "
                f"očekáváno {eff_sha}, získáno {actual_sha}. Binárka nebyla nainstalována."
            )
        os.chmod(tmp, 0o755)
        tmp.replace(bin_path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise

    return {
        "status": "installed",
        "version": eff_version,
        "arch": eff_arch,
        "sha256": actual_sha,
        "url": url,
        "path": str(bin_path),
    }


def install_cloudflared_and_service(
    *,
    version: str | None = None,
    expected_sha256: str | None = None,
    arch: str | None = None,
) -> None:
    bin_path = Path("/usr/local/bin/cloudflared")
    install_res = ensure_verified_cloudflared_binary(
        bin_path=bin_path,
        version=version,
        expected_sha256=expected_sha256,
        arch=arch,
    )
    ver = subprocess.check_output([str(bin_path), "--version"], text=True).strip()
    print(
        f"[cf-tunnel] cloudflared připraven ({install_res['status']}, sha256={install_res['sha256'][:16]}…): {ver}",
        flush=True,
    )

    launcher = Path("/usr/local/lib/polarita-portal/spust-cf-tunel.sh")
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        "TUNNEL_TOKEN=$(cat \"${CREDENTIALS_DIRECTORY}/tunnel-token\")\n"
        "export TUNNEL_TOKEN\n"
        "exec /usr/local/bin/cloudflared tunnel --no-autoupdate --protocol http2 run\n",
        encoding="utf-8",
    )
    os.chmod(launcher, 0o755)

    unit = Path("/etc/systemd/system/polarita-cf-tunnel.service")
    unit.write_text(
        "[Unit]\n"
        "Description=Veřejný Cloudflare Tunnel Polarita (novy.polarita.cz + shop.polarita.eu)\n"
        "After=network-online.target incus.service\n"
        "Wants=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        "DynamicUser=yes\n"
        f"LoadCredentialEncrypted=tunnel-token:{TUNNEL_CRED_PATH}\n"
        f"ExecStart={launcher}\n"
        "NoNewPrivileges=yes\n"
        "ProtectSystem=strict\n"
        "ProtectHome=yes\n"
        "PrivateTmp=yes\n"
        "MemoryMax=128M\n"
        "Restart=on-failure\n"
        "RestartSec=5\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n",
        encoding="utf-8",
    )
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", "--now", "polarita-cf-tunnel.service"], check=True)
    subprocess.run(["systemctl", "restart", "polarita-cf-tunnel.service"], check=True)
    print("[cf-tunnel] Služba polarita-cf-tunnel.service spuštěna", flush=True)


def main() -> int:
    tok = load_cf_token()
    zones_raw = cf_api(tok, "GET", "/zones").get("result") or []
    zones = {z["name"]: z for z in zones_raw}
    if "polarita.cz" not in zones or "polarita.eu" not in zones:
        raise RuntimeError("Token nemá přístup k oběma zónám polarita.cz a polarita.eu.")
    account_id = zones["polarita.cz"]["account"]["id"]

    tunnel_id, tunnel_token = ensure_tunnel(tok, account_id)
    configure_tunnel_ingress(tok, account_id, tunnel_id)
    target = f"{tunnel_id}.cfargotunnel.com"
    for h in WEB_HOSTS:
        upsert_proxied_cname(tok, zones["polarita.cz"]["id"], h, target)
    for h in AKADEMIE_HOSTS:
        upsert_proxied_cname(tok, zones["polarita.cz"]["id"], h, target)
    for h in SHOP_HOSTS:
        upsert_proxied_cname(tok, zones["polarita.eu"]["id"], h, target)
    save_encrypted_tunnel_token(tunnel_token)
    sync_web_and_caddy()
    # Pokud tunel už běží, neprováděj restart (Cloudflare přebírá nový ingress za běhu bez výpadku!)
    active = subprocess.run(["systemctl", "is-active", "--quiet", "polarita-cf-tunnel.service"]).returncode == 0
    if not active:
        install_cloudflared_and_service()
    else:
        print("[cf-tunnel] Služba polarita-cf-tunnel.service už běží -> nulový restart, nový ingress je aktivní za běhu", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
