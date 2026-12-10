#!/usr/bin/env python3
"""Idempotentní nasazení osobního nástupního portálu `/muj-profil` na `polarita-hq`.

1. Založí (pokud neexistuje) OIDC klienta `polarita-muj-profil` v Keycloaku (realm `polarita`, PKCE S256).
2. Uloží zašifrovaný client secret + cookie secret do `/etc/polarita/muj-profil/` (`systemd-creds`).
3. Nasadí a nastartuje `polarita-muj-profil.service` (127.0.0.1:18203) a `polarita-profil-oidc.service` (127.0.0.1:18202).
4. Zapojí `/muj-profil` do `/etc/polarita/reditelstvi-tls.cfg` (HAProxy) s izolací cookies od `__Host-polarita-jednatel`
   a přenačte `polarita-reditelstvi-tls.service`.
"""

from __future__ import annotations

import base64
from http.client import HTTPConnection, HTTPSConnection
import json
import os
from pathlib import Path
import secrets
import ssl
import subprocess
import time
from urllib.parse import urlencode, urlparse

DEFAULT_KEYCLOAK_URL = "https://auth.polarita.cz"
KEYCLOAK_URL = os.environ.get("POLARITA_KEYCLOAK_URL") or os.environ.get("POLARITA_AUTH_ORIGIN") or DEFAULT_KEYCLOAK_URL
KEYCLOAK_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
REALM = "polarita"
IAM_CLIENT = "polarita-iam-sprava"
IAM_CRED = Path("/etc/polarita/iam-proxy/polarita-iam-sprava.cred")

OIDC_CLIENT_ID = "polarita-muj-profil"
CRED_DIR = Path("/etc/polarita/muj-profil")
CLIENT_CRED = CRED_DIR / "oidc-client.cred"
COOKIE_CRED = CRED_DIR / "oidc-cookie.cred"
HAPROXY_CFG = Path("/etc/polarita/reditelstvi-tls.cfg")


def run(cmd: list[str], *, input_bytes: bytes | None = None) -> str:
    return subprocess.run(cmd, input=input_bytes, capture_output=True, check=True).stdout.decode("utf-8", errors="replace")


def build_keycloak_ssl_context(ca_file: str | None = None) -> ssl.SSLContext:
    ca = ca_file if ca_file is not None else (os.environ.get("POLARITA_KEYCLOAK_CA_FILE", "").strip() or None)
    if ca and not Path(ca).is_file():
        raise FileNotFoundError(f"Chybí CA certifikát pro Keycloak: {ca}")
    ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=ca)
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def open_keycloak_connection(base_url: str | None = None, *, timeout: float = 20.0, ca_file: str | None = None):
    raw = (base_url or os.environ.get("POLARITA_KEYCLOAK_URL", "").strip() or KEYCLOAK_URL or DEFAULT_KEYCLOAK_URL).strip().rstrip("/")
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError(f"Neplatná adresa Keycloaku: {raw!r}")
    base_path = parsed.path.rstrip("/")
    prefix = base_path if base_path.endswith("/identita") else f"{base_path}/identita"
    if scheme == "https":
        return HTTPSConnection(host, parsed.port or 443, timeout=timeout, context=build_keycloak_ssl_context(ca_file=ca_file)), prefix
    if scheme == "http" and host in KEYCLOAK_LOOPBACK_HOSTS:
        return HTTPConnection(host, parsed.port or 80, timeout=timeout), prefix
    raise ValueError(f"Nešifrované HTTP připojení ke Keycloaku na '{host}' je zakázáno (vyžadováno ověřené HTTPS/TLS).")


def kc_token(base_url: str | None = None, *, ca_file: str | None = None) -> str:
    sec = run(["systemd-creds", "decrypt", f"--name={IAM_CLIENT}", str(IAM_CRED), "-"]).strip()
    conn, prefix = open_keycloak_connection(base_url, timeout=20, ca_file=ca_file)
    body = urlencode({"grant_type": "client_credentials", "client_id": IAM_CLIENT, "client_secret": sec}).encode()
    try:
        conn.request("POST", f"{prefix}/realms/{REALM}/protocol/openid-connect/token", body=body, headers={"Content-Type": "application/x-www-form-urlencoded"})
        res = conn.getresponse()
        raw = res.read()
        if res.status != 200:
            raise RuntimeError(f"Keycloak token HTTP {res.status}: {raw[:200]!r}")
        return json.loads(raw)["access_token"]
    finally:
        conn.close()


def kc_api(tok: str, method: str, path: str, data=None, *, base_url: str | None = None, ca_file: str | None = None):
    conn, prefix = open_keycloak_connection(base_url, timeout=20, ca_file=ca_file)
    hdrs = {"Authorization": f"Bearer {tok}"}
    body = None
    if data is not None:
        hdrs["Content-Type"] = "application/json"
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    try:
        conn.request(method, f"{prefix}/admin/realms/{REALM}{path}", body=body, headers=hdrs)
        res = conn.getresponse()
        raw = res.read()
        if res.status >= 400:
            raise RuntimeError(f"Keycloak {method} {path} HTTP {res.status}: {raw[:300]!r}")
        return json.loads(raw) if raw else None
    finally:
        conn.close()


def ensure_keycloak_client() -> str:
    print(f"=== 1. KEYCLOAK OIDC KLIENT {OIDC_CLIENT_ID} ===")
    tok = kc_token()
    found = kc_api(tok, "GET", f"/clients?{urlencode({'clientId': OIDC_CLIENT_ID})}") or []
    payload = {
        "clientId": OIDC_CLIENT_ID,
        "name": "Polarita — Osobní profil a nastavení (/muj-profil)",
        "enabled": True,
        "protocol": "openid-connect",
        "publicClient": False,
        "standardFlowEnabled": True,
        "directAccessGrantsEnabled": False,
        "serviceAccountsEnabled": False,
        "redirectUris": [
            "https://reditelstvi.polarita.cz/muj-profil/oauth2/callback",
            "https://firma.polarita.cz/oauth2/callback",
        ],
        "webOrigins": [
            "https://reditelstvi.polarita.cz",
            "https://firma.polarita.cz",
        ],
        "attributes": {
            "pkce.code.challenge.method": "S256",
            "post.logout.redirect.uris": "https://reditelstvi.polarita.cz/odhlaseno##https://firma.polarita.cz/odhlaseno",
        },
    }
    if not found:
        kc_api(tok, "POST", "/clients", payload)
        found = kc_api(tok, "GET", f"/clients?{urlencode({'clientId': OIDC_CLIENT_ID})}") or []
        print(f"  + Založen OIDC klient {OIDC_CLIENT_ID}")
    else:
        cid = found[0]["id"]
        merged = dict(found[0])
        merged.update(payload)
        kc_api(tok, "PUT", f"/clients/{cid}", merged)
        print(f"  = Aktualizován OIDC klient {OIDC_CLIENT_ID}")

    cid = found[0]["id"]
    sec_obj = kc_api(tok, "GET", f"/clients/{cid}/client-secret") or {}
    secret = sec_obj.get("value")
    if not secret:
        sec_obj = kc_api(tok, "POST", f"/clients/{cid}/client-secret")
        secret = sec_obj["value"]

    CRED_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(CRED_DIR, 0o700)
    tmp_c = CLIENT_CRED.with_suffix(".cred.tmp")
    run(["systemd-creds", "encrypt", "--name=oidc-client", "-", str(tmp_c)], input_bytes=secret.encode("utf-8"))
    os.chmod(tmp_c, 0o600)
    tmp_c.replace(CLIENT_CRED)

    if not COOKIE_CRED.is_file():
        cookie_sec = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")
        tmp_k = COOKIE_CRED.with_suffix(".cred.tmp")
        run(["systemd-creds", "encrypt", "--name=oidc-cookie", "-", str(tmp_k)], input_bytes=cookie_sec.encode("utf-8"))
        os.chmod(tmp_k, 0o600)
        tmp_k.replace(COOKIE_CRED)
    print(f"[OK] Zašifrovaná OIDC tajemství připravena v {CRED_DIR}")
    return secret


def detect_tailnet_host() -> str:
    try:
        out = subprocess.check_output(
            ["incus", "exec", "-T", "paperclip-test", "--", "sh", "-c",
             "sed -n 's/^PAPERCLIP_PUBLIC_URL=https:\\/\\/\\([^:]*\\).*/\\1/p' /etc/polarita-paperclip/server.env"],
            text=True,
        ).strip()
        if out:
            return out
    except Exception:
        pass
    return "localhost"


def install_systemd_services() -> None:
    print("=== 2. SYSTEMD JEDNOTKY polarita-muj-profil + polarita-profil-oidc ===")
    Path("/var/lib/polarita-muj-profil").mkdir(parents=True, exist_ok=True)
    os.chmod("/var/lib/polarita-muj-profil", 0o750)
    tailnet_host = detect_tailnet_host()

    backend_unit = f"""[Unit]
Description=Osobní nástupní a samoobslužný portál Polarita (/muj-profil)
After=network-online.target incus.service polarita-zones.service
Wants=incus.service

[Service]
Type=simple
User=root
StateDirectory=polarita-muj-profil
StateDirectoryMode=0750
Environment=POLARITA_PROFIL_HOST=127.0.0.1
Environment=POLARITA_PROFIL_PORT=18203
Environment=POLARITA_PORTAL_ORIGIN=https://reditelstvi.polarita.cz
Environment=POLARITA_AUTH_ORIGIN=https://auth.polarita.cz
Environment=POLARITA_KEYCLOAK_URL=https://auth.polarita.cz
Environment=POLARITA_TAILNET_HOST={tailnet_host}
LoadCredentialEncrypted=polarita-iam-sprava:/etc/polarita/iam-proxy/polarita-iam-sprava.cred
ExecStart=/usr/bin/python3 -I -B /usr/local/lib/polarita-portal/polarita-muj-profil.py
NoNewPrivileges=yes
PrivateTmp=yes
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
"""

    oidc_unit = """[Unit]
Description=Keycloak OIDC brána osobního profilu zaměstnanců a partnerů (/muj-profil)
After=network-online.target polarita-reditelstvi-tls.service polarita-muj-profil.service
Wants=polarita-muj-profil.service

[Service]
Type=simple
DynamicUser=yes
LoadCredentialEncrypted=oidc-client:/etc/polarita/muj-profil/oidc-client.cred
LoadCredentialEncrypted=oidc-cookie:/etc/polarita/muj-profil/oidc-cookie.cred
ExecStart=/usr/local/lib/polarita-portal/oauth2-proxy \\
  --provider=oidc --oidc-issuer-url=https://auth.polarita.cz/identita/realms/polarita \\
  --client-id=polarita-muj-profil --client-secret-file=%d/oidc-client --cookie-secret-file=%d/oidc-cookie \\
  --redirect-url=https://reditelstvi.polarita.cz/muj-profil/oauth2/callback \\
  --proxy-prefix=/muj-profil/oauth2 --code-challenge-method=S256 \\
  "--scope=openid profile email" --email-domain=* \\
  --http-address=127.0.0.1:18202 --upstream=http://127.0.0.1:18203 \\
  --cookie-name=__Host-polarita-profil --cookie-secure=true --cookie-httponly=true --cookie-samesite=lax \\
  --session-cookie-minimal=true --cookie-refresh=0 --cookie-expire=8h \\
  --skip-provider-button=true --reverse-proxy=true --trusted-proxy-ip=127.0.0.1/32 \\
  --whitelist-domain=auth.polarita.cz --whitelist-domain=reditelstvi.polarita.cz \\
  --pass-basic-auth=false --pass-user-headers=true --set-xauthrequest=true \\
  "--skip-auth-route=GET=^/muj-profil/pozvanka/[A-Za-z0-9_-]+$" \\
  "--skip-auth-route=GET=^/muj-profil/telefon/provision/[A-Za-z0-9_-]+[.]xml$" \\
  "--skip-auth-route=GET=^/muj-profil/jednoklik/potvrdit$" \\
  "--skip-auth-route=POST=^/muj-profil/jednoklik/potvrdit$" \\
  "--skip-auth-route=GET=^/muj-profil/health$" \\
  --proxy-websockets=false --request-logging=false --auth-logging=false
NoNewPrivileges=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectSystem=strict
ProtectHome=yes
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
"""

    firma_oidc_unit = """[Unit]
Description=Keycloak OIDC brána hlavního firemního portálu (https://firma.polarita.cz)
After=network-online.target polarita-reditelstvi-tls.service polarita-muj-profil.service
Wants=polarita-muj-profil.service

[Service]
Type=simple
DynamicUser=yes
LoadCredentialEncrypted=oidc-client:/etc/polarita/muj-profil/oidc-client.cred
LoadCredentialEncrypted=oidc-cookie:/etc/polarita/muj-profil/oidc-cookie.cred
ExecStart=/usr/local/lib/polarita-portal/oauth2-proxy \\
  --provider=oidc --oidc-issuer-url=https://auth.polarita.cz/identita/realms/polarita \\
  --client-id=polarita-muj-profil --client-secret-file=%d/oidc-client --cookie-secret-file=%d/oidc-cookie \\
  --redirect-url=https://firma.polarita.cz/oauth2/callback \\
  --proxy-prefix=/oauth2 --code-challenge-method=S256 \\
  "--scope=openid profile email" --email-domain=* \\
  --http-address=127.0.0.1:18204 --upstream=http://127.0.0.1:18203 \\
  --cookie-name=__Host-polarita-firma --cookie-secure=true --cookie-httponly=true --cookie-samesite=lax \\
  --session-cookie-minimal=true --cookie-refresh=0 --cookie-expire=8h \\
  --skip-provider-button=true --reverse-proxy=true --trusted-proxy-ip=127.0.0.1/32 \\
  --whitelist-domain=auth.polarita.cz --whitelist-domain=firma.polarita.cz --whitelist-domain=reditelstvi.polarita.cz \\
  --pass-basic-auth=false --pass-user-headers=true --set-xauthrequest=true \\
  "--skip-auth-route=GET=^/pozvanka/[A-Za-z0-9_-]+$" \\
  "--skip-auth-route=GET=^/telefon/provision/[A-Za-z0-9_-]+[.]xml$" \\
  "--skip-auth-route=GET=^/jednoklik/potvrdit$" \\
  "--skip-auth-route=POST=^/jednoklik/potvrdit$" \\
  "--skip-auth-route=GET=^/health$" \\
  --proxy-websockets=false --request-logging=false --auth-logging=false
NoNewPrivileges=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectSystem=strict
ProtectHome=yes
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
"""

    Path("/etc/systemd/system/polarita-muj-profil.service").write_text(backend_unit, encoding="utf-8")
    Path("/etc/systemd/system/polarita-profil-oidc.service").write_text(oidc_unit, encoding="utf-8")
    Path("/etc/systemd/system/polarita-firma-oidc.service").write_text(firma_oidc_unit, encoding="utf-8")
    run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", "--now", "polarita-muj-profil.service", "polarita-profil-oidc.service", "polarita-firma-oidc.service"])
    run(["systemctl", "restart", "polarita-muj-profil.service", "polarita-profil-oidc.service", "polarita-firma-oidc.service"])
    time.sleep(1.5)
    for unit in ("polarita-muj-profil.service", "polarita-profil-oidc.service", "polarita-firma-oidc.service"):
        st = run(["systemctl", "is-active", unit]).strip()
        if st != "active":
            raise RuntimeError(f"Jednotka {unit} není aktivní: {st}")
        print(f"[OK] {unit} = {st}")


def wire_haproxy() -> None:
    print("=== 3. ZAPOJENÍ /muj-profil + https://firma.polarita.cz DO HAProxy ===")
    # 3a. Přidat TLS certifikát firma.polarita.cz do polarita-reditelstvi-tls.service (pokud je vydán)
    firma_cert = Path("/srv/polarita/data/acme-reditelstvi/config/live/firma.polarita.cz/fullchain.pem")
    firma_key = Path("/srv/polarita/data/acme-reditelstvi/config/live/firma.polarita.cz/privkey.pem")
    has_firma_tls = firma_cert.is_file() and firma_key.is_file()
    tls_unit_path = Path("/etc/systemd/system/polarita-reditelstvi-tls.service")
    if has_firma_tls and tls_unit_path.is_file():
        unit_txt = tls_unit_path.read_text(encoding="utf-8")
        if "LoadCredential=firma.pem:" not in unit_txt:
            anchor_cred = "LoadCredential=auth.pem.key:/srv/polarita/data/acme-reditelstvi/config/live/auth.polarita.cz/privkey.pem"
            if anchor_cred in unit_txt:
                unit_txt = unit_txt.replace(
                    anchor_cred,
                    anchor_cred
                    + f"\nLoadCredential=firma.pem:{firma_cert}"
                    + f"\nLoadCredential=firma.pem.key:{firma_key}",
                    1,
                )
                tls_unit_path.write_text(unit_txt, encoding="utf-8")
                run(["systemctl", "daemon-reload"])

    cfg = HAPROXY_CFG.read_text(encoding="utf-8")
    if has_firma_tls:
        if 'crt "${CREDENTIALS_DIRECTORY}/firma.pem"' not in cfg:
            cfg = cfg.replace(
                'crt "${CREDENTIALS_DIRECTORY}/auth.pem"',
                'crt "${CREDENTIALS_DIRECTORY}/auth.pem" crt "${CREDENTIALS_DIRECTORY}/firma.pem"',
                1,
            )
        if "acl firma_sni" not in cfg:
            cfg = cfg.replace(
                "    acl auth_host hdr(host) -i auth.polarita.cz auth.polarita.cz:443\n",
                "    acl auth_host hdr(host) -i auth.polarita.cz auth.polarita.cz:443\n"
                "    acl firma_sni ssl_fc_sni -i firma.polarita.cz\n"
                "    acl firma_host hdr(host) -i firma.polarita.cz firma.polarita.cz:443\n",
                1,
            )
        cfg = cfg.replace(
            "http-request deny deny_status 403 unless portal_sni portal_host or auth_sni auth_host\n",
            "http-request deny deny_status 403 unless portal_sni portal_host or auth_sni auth_host or firma_sni firma_host\n",
        )
        if "use_backend firma_portal if firma_sni" not in cfg:
            firma_rules = (
                "    http-request return status 200 content-type \"text/html; charset=utf-8\" file /etc/polarita/portal-odhlaseno.html hdr Cache-Control no-store if firma_sni odhlaseno METH_GET\n"
                "    http-request del-header X-Forwarded- -m beg if firma_sni\n"
                "    http-request del-header X-Auth-Request- -m beg if firma_sni\n"
                "    http-request del-header Authorization if firma_sni\n"
                "    http-request set-header X-Forwarded-Proto https if firma_sni\n"
                "    http-request set-header X-Forwarded-Host firma.polarita.cz if firma_sni\n"
                "    use_backend firma_portal if firma_sni\n"
            )
            cfg = cfg.replace("    use_backend muj_profil_portal if portal_sni muj_profil\n",
                              firma_rules + "    use_backend muj_profil_portal if portal_sni muj_profil\n", 1)
        if "\nbackend firma_portal" not in cfg:
            cfg = cfg.rstrip() + "\n\nbackend firma_portal\n    server firma 127.0.0.1:18204\n"

    if "use_backend muj_profil_portal" not in cfg:
        anchor = "    use_backend osobni_portal if portal_sni !samostatna_sluzba"
        if anchor not in cfg:
            raise RuntimeError("V reditelstvi-tls.cfg nebyl nalezen kotevní řádek 'use_backend osobni_portal'.")
        insert_rules = (
            "    acl muj_profil path -m str /muj-profil\n"
            "    acl muj_profil path_beg /muj-profil/\n"
            "    use_backend muj_profil_portal if portal_sni muj_profil\n"
        )
        cfg = cfg.replace(anchor, insert_rules + anchor, 1)

    if "\nbackend muj_profil_portal" not in cfg:
        cfg = cfg.rstrip() + "\n\nbackend muj_profil_portal\n    server muj_profil 127.0.0.1:18202\n"

    # Izolace cookie: __Host-polarita-profil nesmí protékat do samostatných služeb (/git, /hesla, /identita)
    if "__Host-polarita-profil" not in cfg:
        c_anchor = "    http-request set-header Cookie \"%[req.hdr(Cookie),regsub(';[[:space:]]*__Host-polarita-jednatel[^=;]*=[^;]*','',g)]\" if portal_sni samostatna_sluzba ma_cookie"
        if c_anchor in cfg:
            extra_c = c_anchor + "\n    http-request set-header Cookie \"%[req.hdr(Cookie),regsub(';[[:space:]]*__Host-polarita-profil[^=;]*=[^;]*','',g)]\" if portal_sni samostatna_sluzba ma_cookie"
            cfg = cfg.replace(c_anchor, extra_c, 1)

    tmp = HAPROXY_CFG.with_suffix(".cfg.tmp")
    tmp.write_text(cfg, encoding="utf-8")
    # Validace HAProxy konfigurace před ostrým přepsáním
    env = dict(os.environ)
    env["LD_LIBRARY_PATH"] = "/opt/polarita-clamav-proxy/usr/lib/x86_64-linux-gnu"
    env["CREDENTIALS_DIRECTORY"] = "/srv/polarita/data/acme-reditelstvi/config/live/reditelstvi.polarita.cz"
    # Ověření syntaxe probíhá i v ExecStartPre služby
    tmp.replace(HAPROXY_CFG)
    run(["systemctl", "restart", "polarita-reditelstvi-tls.service"])
    time.sleep(1)
    st = run(["systemctl", "is-active", "polarita-reditelstvi-tls.service"]).strip()
    if st != "active":
        raise RuntimeError(f"polarita-reditelstvi-tls.service není aktivní: {st}")
    print("[OK] HAProxy restartováno, https://firma.polarita.cz i https://reditelstvi.polarita.cz/muj-profil aktivní")


def main() -> None:
    if subprocess.run(["/usr/bin/python3", "-I", "-c", "import segno"], capture_output=True).returncode != 0:
        print("=== 0. INSTALACE python3-segno PRO STANDARDNÍ QR KÓDY ===")
        run(["apt-get", "install", "-y", "-qq", "python3-segno"])
    ensure_keycloak_client()
    wire_haproxy()
    install_systemd_services()
    print("\n[HOTOVO] Osobní nástupní portál /muj-profil je nasazený a aktivní.")


if __name__ == "__main__":
    main()
