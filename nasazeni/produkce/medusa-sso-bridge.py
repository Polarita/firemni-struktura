#!/usr/bin/env python3
"""Bezheslový Keycloak -> MedusaJS Admin SSO most pro Polarita s.r.o.

Naslouchá pouze na privátní adrese 10.239.31.1:18458 za Caddy `forward_auth`
(polarita-medusa-oidc, role `oauth2-proxy-medusa:medusa-admin`).
Věří hlavičce `X-Auth-Request-Email` výhradně z Caddy (`10.239.31.10`),
ověří aktivního uživatele přes Medusa Admin API (`/admin/users`), podepíše
krátkodobý HS256 JWT pomocí `medusa-jwt` ze `systemd-creds`, vymění jej za
session cookie `pol_medusa_sid` přes `POST /auth/session` a přesměruje
prohlížeč rovnou do `/app/`.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.server
import json
import os
import socketserver
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

MEDUSA_INTERNAL_URL = os.environ.get("MEDUSA_INTERNAL_URL", "http://10.239.31.1:18450").rstrip("/")
BOOTSTRAP_ACTOR_ID = os.environ.get("MEDUSA_BOOTSTRAP_ACTOR_ID", "user_01M899W942E8ZJSHE1JHSS6KT3")
BOOTSTRAP_AUTH_ID = os.environ.get("MEDUSA_BOOTSTRAP_AUTH_ID", "authid_01M899WA2CW0H55MPCQFX4TN9D")
LISTEN_HOST = os.environ.get("SSO_BRIDGE_HOST", "10.239.31.1")
LISTEN_PORT = int(os.environ.get("SSO_BRIDGE_PORT", "18458"))
ALLOWED_TARGETS = ("/app/", "/app")


def load_jwt_secret() -> str:
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if cred_dir:
        cred_path = Path(cred_dir) / "medusa-jwt"
        if cred_path.is_file():
            return cred_path.read_text(encoding="utf-8").strip()
    env_secret = os.environ.get("MEDUSA_JWT_SECRET", "").strip()
    if env_secret:
        return env_secret
    raise RuntimeError("Chybí zašifrovaný medusa-jwt v CREDENTIALS_DIRECTORY.")


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def sign_hs256_jwt(payload: dict, secret: str) -> str:
    header = {"alg": "HS256", "typ": "JWT"}
    h_b64 = b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    p_b64 = b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{h_b64}.{p_b64}".encode("ascii")
    sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{h_b64}.{p_b64}.{b64url(sig)}"


def mint_medusa_jwt(actor_id: str, auth_identity_id: str, secret: str, ttl_seconds: int = 120) -> str:
    now = int(time.time())
    payload = {
        "actor_id": actor_id,
        "actor_type": "user",
        "auth_identity_id": auth_identity_id,
        "app_metadata": {"user_id": actor_id},
        "user_metadata": {},
        "iat": now,
        "exp": now + ttl_seconds,
    }
    return sign_hs256_jwt(payload, secret)


def find_medusa_user(email: str, secret: str) -> dict | None:
    admin_jwt = mint_medusa_jwt(BOOTSTRAP_ACTOR_ID, BOOTSTRAP_AUTH_ID, secret, ttl_seconds=60)
    query = urllib.parse.urlencode({"q": email, "limit": 50})
    req = urllib.request.Request(
        f"{MEDUSA_INTERNAL_URL}/admin/users?{query}",
        headers={
            "Authorization": f"Bearer {admin_jwt}",
            "Accept": "application/json",
            "X-Forwarded-Proto": "https",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    users = data.get("users") or []
    email_low = email.strip().lower()
    for user in users:
        if (user.get("email") or "").strip().lower() == email_low and not user.get("deleted_at"):
            return user
    return None


def create_medusa_session(user_id: str, secret: str) -> list[str]:
    user_jwt = mint_medusa_jwt(user_id, f"authid_sso_{user_id}", secret, ttl_seconds=120)
    req = urllib.request.Request(
        f"{MEDUSA_INTERNAL_URL}/auth/session",
        data=b"{}",
        headers={
            "Authorization": f"Bearer {user_jwt}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Forwarded-Proto": "https",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        cookies = resp.headers.get_all("Set-Cookie") or []
        resp.read()
    return cookies


def sanitize_target(raw_rd: str | None) -> str:
    if not raw_rd:
        return "/app/"
    if raw_rd.startswith("/app/") and not raw_rd.startswith("//") and not raw_rd.startswith("/app/login"):
        return raw_rd
    return "/app/"


class MedusaSSOHandler(http.server.BaseHTTPRequestHandler):
    jwt_secret: str = ""

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write(f"[medusa-sso] {self.address_string()} - {fmt % args}\n")
        sys.stderr.flush()

    def _send_text(self, code: int, message: str) -> None:
        body = message.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/healthz":
            self._send_text(200, "ok\n")
            return

        email = (self.headers.get("X-Auth-Request-Email") or "").strip().lower()
        if not email or "@" not in email:
            self._send_text(401, "Chybí ověřená identita z Keycloak.\n")
            return

        qs = urllib.parse.parse_qs(parsed.query)
        target = sanitize_target((qs.get("rd") or [None])[0])
        if parsed.path.startswith("/app/") and parsed.path != "/app/login":
            target = parsed.path + (f"?{parsed.query}" if parsed.query else "")

        try:
            user = find_medusa_user(email, self.jwt_secret)
            if not user:
                self.log_message("Uživatel %s nemá profil v MedusaJS Admin", email)
                self._send_text(
                    403,
                    "Účet má přístup přes Keycloak, ale nemá založený profil správce v MedusaJS.\n",
                )
                return

            cookies = create_medusa_session(user["id"], self.jwt_secret)
            if not cookies:
                raise RuntimeError("Medusa /auth/session nevrátila session cookie.")
        except urllib.error.HTTPError as exc:
            self.log_message("Chyba Medusa API %s pro %s", exc.code, email)
            self._send_text(502, "Chyba při navázání SSO relace v MedusaJS.\n")
            return
        except Exception as exc:
            self.log_message("Chyba SSO pro %s: %s", email, exc)
            self._send_text(502, "Chyba SSO mostu MedusaJS.\n")
            return

        self.send_response(302)
        self.send_header("Cache-Control", "no-store")
        for cookie in cookies:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Location", target)
        self.send_header("Content-Length", "0")
        self.end_headers()


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> None:
    MedusaSSOHandler.jwt_secret = load_jwt_secret()
    server = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), MedusaSSOHandler)
    sys.stderr.write(f"[medusa-sso] Naslouchám na http://{LISTEN_HOST}:{LISTEN_PORT}\n")
    sys.stderr.flush()
    server.serve_forever()


if __name__ == "__main__":
    main()
