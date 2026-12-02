#!/usr/bin/env python3
"""Bezheslový Keycloak -> Umami 3.5.0 SSO most pro Polarita s.r.o.

Naslouchá pouze na privátní adrese 10.239.31.1:18459 za Caddy `forward_auth`
(polarita-umami-oidc, role `umami:umami-viewer`).
Věří hlavičkám `X-Auth-Request-Email` a `X-Auth-Request-Groups` výhradně z Caddy
(`10.239.31.10`), ověří či automaticky založí uživatele přes Umami REST API
(kancelář 11 -> `admin`, kancelář 12 -> `view-only`), podepíše a zašifruje
nativní Umami secure token (HS256 JWT + AES-256-GCM / PBKDF2-SHA512 dle Umami 3.5.0)
pomocí `umami-secret` ze `systemd-creds` a přesměruje prohlížeč na nativní
`/sso?token=...&url=/`.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.server
import json
import os
import secrets
import socketserver
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

UMAMI_INTERNAL_URL = os.environ.get("UMAMI_INTERNAL_URL", "http://10.239.31.1:18449").rstrip("/")
BOOTSTRAP_ADMIN_ID = os.environ.get("UMAMI_BOOTSTRAP_ADMIN_ID", "41e2b680-648e-4b09-bcd7-3e2b10c06264")
ADMIN_GROUP = os.environ.get("UMAMI_ADMIN_GROUP", "/kancelare/11-vedeni")
LISTEN_HOST = os.environ.get("SSO_BRIDGE_HOST", "10.239.31.1")
LISTEN_PORT = int(os.environ.get("SSO_BRIDGE_PORT", "18459"))


def load_app_secret() -> str:
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if cred_dir:
        cred_path = Path(cred_dir) / "umami-secret"
        if cred_path.is_file():
            return cred_path.read_text(encoding="utf-8").strip()
    env_secret = os.environ.get("UMAMI_APP_SECRET", "").strip()
    if env_secret:
        return env_secret
    raise RuntimeError("Chybí zašifrovaný umami-secret v CREDENTIALS_DIRECTORY.")


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def sign_hs256_jwt(payload: dict, secret: str) -> str:
    header = {"alg": "HS256", "typ": "JWT"}
    h_b64 = b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    p_b64 = b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{h_b64}.{p_b64}".encode("ascii")
    sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{h_b64}.{p_b64}.{b64url(sig)}"


def create_umami_secure_token(user_id: str, app_secret: str, ttl_seconds: int = 36000) -> str:
    """Vytvoří bitově kompatibilní Umami 3.5.0 secure token."""
    secret_hex = hashlib.sha512(app_secret.encode("utf-8")).hexdigest()
    now = int(time.time())
    jwt_str = sign_hs256_jwt({"userId": user_id, "iat": now, "exp": now + ttl_seconds}, secret_hex)

    salt = os.urandom(64)
    iv = os.urandom(16)
    key = hashlib.pbkdf2_hmac("sha512", secret_hex.encode("utf-8"), salt, 10000, dklen=32)
    enc = AESGCM(key).encrypt(iv, jwt_str.encode("utf-8"), None)
    ciphertext, tag = enc[:-16], enc[-16:]
    return base64.b64encode(salt + iv + tag + ciphertext).decode("ascii")


def umami_api(method: str, path: str, admin_token: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {
        "Authorization": f"Bearer {admin_token}",
        "Accept": "application/json",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"{UMAMI_INTERNAL_URL}{path}", data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else {}


def ensure_umami_user(email: str, groups_hdr: str, app_secret: str) -> str:
    admin_token = create_umami_secure_token(BOOTSTRAP_ADMIN_ID, app_secret, ttl_seconds=120)
    email_low = email.strip().lower()
    groups = [g.strip() for g in groups_hdr.split(",") if g.strip()]
    desired_role = "admin" if ADMIN_GROUP in groups else "view-only"

    qs = urllib.parse.urlencode({"search": email_low, "pageSize": 50})
    listing = umami_api("GET", f"/api/admin/users?{qs}", admin_token)
    for item in listing.get("data") or []:
        if (item.get("username") or "").strip().lower() == email_low and not item.get("deletedAt"):
            user_id = item["id"]
            if item.get("role") != desired_role:
                try:
                    umami_api("POST", f"/api/users/{user_id}", admin_token, {"role": desired_role})
                except Exception:
                    pass
            return user_id

    created = umami_api(
        "POST",
        "/api/users",
        admin_token,
        {
            "username": email_low,
            "password": secrets.token_urlsafe(36),
            "role": desired_role,
        },
    )
    user_id = created.get("id")
    if not user_id:
        raise RuntimeError("Umami API nevrátilo ID nového uživatele.")
    return user_id


def sanitize_url(raw_url: str | None) -> str:
    if not raw_url:
        return "/"
    if raw_url.startswith("/") and not raw_url.startswith("//") and ":" not in raw_url and not raw_url.startswith("/login"):
        return raw_url
    return "/"


class UmamiSSOHandler(http.server.BaseHTTPRequestHandler):
    app_secret: str = ""

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write(f"[umami-sso] {self.address_string()} - {fmt % args}\n")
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
        groups = self.headers.get("X-Auth-Request-Groups") or ""
        if not email or "@" not in email:
            self._send_text(401, "Chybí ověřená identita z Keycloak.\n")
            return

        qs = urllib.parse.parse_qs(parsed.query)
        target_url = sanitize_url((qs.get("url") or qs.get("rd") or ["/"])[0])

        try:
            user_id = ensure_umami_user(email, groups, self.app_secret)
            token = create_umami_secure_token(user_id, self.app_secret, ttl_seconds=36000)
        except urllib.error.HTTPError as exc:
            self.log_message("Chyba Umami API %s pro %s", exc.code, email)
            self._send_text(502, "Chyba při navázání SSO relace v Umami.\n")
            return
        except Exception as exc:
            self.log_message("Chyba SSO pro %s: %s", email, exc)
            self._send_text(502, "Chyba SSO mostu Umami.\n")
            return

        dest = "/sso?" + urllib.parse.urlencode({"token": token, "url": target_url})
        self.send_response(302)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Location", dest)
        self.send_header("Content-Length", "0")
        self.end_headers()


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> None:
    UmamiSSOHandler.app_secret = load_app_secret()
    server = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), UmamiSSOHandler)
    sys.stderr.write(f"[umami-sso] Naslouchám na http://{LISTEN_HOST}:{LISTEN_PORT}\n")
    sys.stderr.flush()
    server.serve_forever()


if __name__ == "__main__":
    main()
