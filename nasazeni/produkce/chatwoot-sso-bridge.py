#!/usr/bin/env python3
"""Bezheslový SSO most z Keycloak OIDC (Caddy forward_auth) do Chatwoot CE přes oficiální Platform API.

Bezpečnostní model:
- Naslouchá výhradně na interním rozhraní dmz_edge (10.239.31.1:18455), dostupném jen z caddy-test po úspěšném
  Caddy forward_auth (oauth2-proxy s kontrolou role oauth2-proxy-chatwoot:chatwoot-agent).
- Čte ověřené hlavičky X-Auth-Request-Email a X-Auth-Request-Groups, automaticky založí nebo spáruje uživatele
  v Chatwoot CE přes Platform API (s náhodným nepoužívaným interním heslem), přiřadí roli (administrator pro
  chatwoot-admin z kanceláře 11-vedeni, jinak agent) a přesměruje prohlížeč na jednorázovou URL generate_sso_link.
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
from urllib.error import HTTPError
from urllib.request import Request, urlopen

CHATWOOT_BASE = os.environ.get("CHATWOOT_INTERNAL_URL", "http://10.239.32.25:3000").rstrip("/")
ACCOUNT_ID = os.environ.get("CHATWOOT_ACCOUNT_ID", "1")
BIND_HOST = os.environ.get("SSO_BRIDGE_HOST", "10.239.31.1")
BIND_PORT = int(os.environ.get("SSO_BRIDGE_PORT", "18455"))
EMAIL_RE = re.compile(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$")


def platform_token() -> str:
    cred_dir = Path(os.environ["CREDENTIALS_DIRECTORY"])
    return (cred_dir / "chatwoot-platform").read_text(encoding="utf-8").strip()


def cw_api(method: str, path: str, payload: dict | None = None) -> dict:
    url = f"{CHATWOOT_BASE}{path}"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = Request(
        url,
        data=data,
        method=method,
        headers={
            "api_access_token": platform_token(),
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    with urlopen(req, timeout=15) as res:
        raw = res.read()
        return json.loads(raw) if raw else {}


def pretty_name_from_email(email: str) -> str:
    local = email.split("@", 1)[0]
    parts = [p.capitalize() for p in re.split(r"[._-]+", local) if p]
    return " ".join(parts) or local


def provision_and_sso_url(email: str, groups_hdr: str) -> str:
    is_admin = (
        "chatwoot-admin" in groups_hdr
        or "/kancelare/11-vedeni" in groups_hdr
    )
    role = "administrator" if is_admin else "agent"
    display_name = pretty_name_from_email(email)

    # 1. Idempotentní založení / dohledání uživatele (náhodné interní heslo uživatel nikdy nezná ani nepoužívá)
    dummy_pw = f"Pol!{secrets.token_urlsafe(24)}9a"
    user = cw_api("POST", "/platform/api/v1/users", {
        "name": display_name,
        "display_name": display_name,
        "email": email,
        "password": dummy_pw,
    })
    uid = user["id"]

    # 2. Idempotentní přiřazení k účtu Polarita s.r.o. se správnou rolí dle kanceláře
    try:
        cw_api("POST", f"/platform/api/v1/accounts/{ACCOUNT_ID}/account_users", {
            "user_id": uid,
            "role": role,
        })
    except HTTPError as exc:
        if exc.code not in (409, 422):
            raise

    # 3. Vygenerovat jednorázovou 5minutovou SSO přihlašovací URL
    login = cw_api("GET", f"/platform/api/v1/users/{uid}/login")
    sso_url = login.get("url", "")
    if not sso_url or "sso_auth_token=" not in sso_url:
        raise RuntimeError("Chatwoot Platform API nevrátilo platnou SSO URL")
    return sso_url


class SsoHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/healthz":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"OK\n")
            return

        email = (self.headers.get("X-Auth-Request-Email") or "").strip().lower()
        groups = self.headers.get("X-Auth-Request-Groups") or ""
        if not EMAIL_RE.match(email):
            self.send_response(401)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write("Chybí ověřená identita z Keycloaku.".encode("utf-8"))
            return

        try:
            url = provision_and_sso_url(email, groups)
        except Exception as exc:
            self.send_response(502)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(f"Chatwoot SSO chyba: {exc}".encode("utf-8"))
            return

        self.send_response(302)
        self.send_header("Location", url)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def log_message(self, fmt: str, *args) -> None:
        return


def main() -> int:
    server = ThreadingHTTPServer((BIND_HOST, BIND_PORT), SsoHandler)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
