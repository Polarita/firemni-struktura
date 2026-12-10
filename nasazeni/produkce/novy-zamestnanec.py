#!/usr/bin/env python3
"""Opakovatelný nástupní a odchodový balíček zaměstnance (Joiner / Mover / Leaver) — Polarita s.r.o.

Realizuje jednotný životní cyklus podle standardů NIST SP 800-162 (ABAC), NIST SP 800-63B (AAL3)
a RFC 7644 (deaktivace místo mazání):

1) nastup  (Joiner):
   - Vygeneruje kanonický e-mail jmeno.prijmeni@polarita.cz a vnitřní SIP klapku dle osobního čísla (1001–9999).
   - Založí 1 centrální účet v Keycloaku (realm polarita) s povinnou registrací YubiKey (webauthn-register),
     zařadí do skupiny pracoviště (/kancelare/XX-... nebo /partneri/sub-externi) a zapíše ABAC atributy
     (employee_id, branch_id, employment_type). Žádné přímé role na člověku!
   - Kmenovým zaměstnancům (EMP/BRI/STAT) založí účet v Zulipu (Ředitelství Polarity) a přihlásí je do kanálu
     jejich kanceláře + #general.
   - Připraví konfiguraci vnitřní SIP klapky (Asterisk PJSIP) a e-mailové schránky (Stalwart Mail).

2) presun  (Mover):
   - Přesune člověka v Keycloaku ze staré kanceláře do nové (okamžitě odebere stará děděná práva — nulový privilege creep)
     a synchronizuje jeho roli a odběry kanálů v Zulipu (odebere vlastnickou/admin roli i staré kanály).

3) odchod  (Leaver):
   - Nikdy nemaže účet (zachová auditní stopu), ale nastaví enabled=false v Keycloaku,
     ukončí všechny aktivní relace (logout), odebere spárované WebAuthn/FIDO2 klíče
     a deaktivuje účet v Zulipu.

4) navrat  (Re-hire):
   - Znovu aktivuje dříve vyřazeného zaměstnance v Keycloaku (včetně povinné nové registrace YubiKey),
     reaktivuje jeho účet v Zulipu, nastaví cílovou roli a odběry kanálů a obnoví SIP klapku i pozvánku.

Spouští se jako root na polarita-hq:
  python3 novy-zamestnanec.py nastup --cislo 1002 --jmeno Jan --prijmeni Novák --kancelar 14-elektro-revize --pobocka CZ-101 --typ EMP
  python3 novy-zamestnanec.py presun --email jan.novak@polarita.cz --kancelar 16-finance-kancelar
  python3 novy-zamestnanec.py odchod --email jan.novak@polarita.cz
  python3 novy-zamestnanec.py navrat --email jan.novak@polarita.cz --kancelar 14-elektro-revize
"""
from __future__ import annotations

import argparse
import base64
from http.client import HTTPConnection, HTTPSConnection
import json
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import ssl
import subprocess
import sys
import time
from typing import Any
import unicodedata
from urllib.parse import urlencode, urlparse

REALM = "polarita"
ADMIN_REALM = f"/admin/realms/{REALM}"
IAM_CLIENT = "polarita-iam-sprava"
IAM_CRED_PATH = Path("/etc/polarita/iam-proxy/polarita-iam-sprava.cred")
PROFIL_DB_PATH = Path("/var/lib/polarita-muj-profil/state.db")
PROFIL_SCRIPT = Path("/usr/local/lib/polarita-portal/polarita-muj-profil.py")
PORTAL_ORIGIN = "https://firma.polarita.cz"
DEFAULT_KEYCLOAK_URL = "https://auth.polarita.cz"
KEYCLOAK_URL = os.environ.get("POLARITA_KEYCLOAK_URL") or os.environ.get("POLARITA_AUTH_ORIGIN") or DEFAULT_KEYCLOAK_URL
KEYCLOAK_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

ZULIP_ROLE_OWNER = 100
ZULIP_ROLE_ADMIN = 200
ZULIP_ROLE_MEMBER = 400

OFFICE_ZULIP_CHANNELS = {
    "11-vedeni": ["11-vedeni", "general"],
    "12-marketing": ["12-marketing", "general"],
    "13-eshop-obchod": ["13-eshop-nakup", "13-eshop-a-nakup", "general"],
    "14-elektro-revize": ["14-elektro-a-zakazky", "general"],
    "15-pravo-normy": ["15-pravo-a-normy", "general"],
    "16-finance-kancelar": ["16-finance-a-kancelar", "general"],
    "17-it-secops": ["17-it-secops", "general"],
    "18-lide-teren": ["18-hr-a-teren", "general"],
}
ALL_OFFICE_ZULIP_CHANNELS: list[str] = sorted(
    {ch for chs in OFFICE_ZULIP_CHANNELS.values() for ch in chs if ch != "general"}
)


def slugify_ascii(text: str) -> str:
    norm = unicodedata.normalize("NFKD", text.strip())
    ascii_only = "".join(ch for ch in norm if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", "", ascii_only.lower())


def canonical_email(jmeno: str, prijmeni: str, cislo: str | None = None) -> str:
    fn = slugify_ascii(jmeno)
    ln = slugify_ascii(prijmeni)
    if not fn or not ln:
        raise ValueError("Jméno i příjmení musí obsahovat alespoň jedno písmeno")
    if cislo:
        return f"{fn}.{ln}.{cislo}@polarita.cz"
    return f"{fn}.{ln}@polarita.cz"


def resolve_unique_email(tok: str, jmeno: str, prijmeni: str, cislo: str) -> str:
    """První osoba daného jména dostane jmeno.prijmeni@polarita.cz; při shodě jména jiného člověka jmeno.prijmeni.<cislo>@polarita.cz."""
    base = canonical_email(jmeno, prijmeni)
    found = kc_req(tok, "GET", f"{ADMIN_REALM}/users?{urlencode({'email': base, 'exact': 'true'})}") or []
    if not found:
        return base
    owner_emp = ((found[0].get("attributes") or {}).get("employee_id") or [""])[0].strip()
    if owner_emp == cislo:
        return base
    return canonical_email(jmeno, prijmeni, cislo=cislo)


def build_keycloak_ssl_context(ca_file: str | None = None) -> ssl.SSLContext:
    """Vytvoří přísný ověřený TLS kontext pro Keycloak (`CERT_REQUIRED` + `check_hostname=True`)."""
    ca = ca_file if ca_file is not None else (os.environ.get("POLARITA_KEYCLOAK_CA_FILE", "").strip() or None)
    if ca and not Path(ca).is_file():
        raise FileNotFoundError(f"Chybí CA certifikát pro Keycloak: {ca}")
    ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=ca)
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def resolve_keycloak_base_url(base_url: str | None = None) -> str:
    raw = (
        base_url
        or os.environ.get("POLARITA_KEYCLOAK_URL", "").strip()
        or KEYCLOAK_URL
        or DEFAULT_KEYCLOAK_URL
    ).strip().rstrip("/")
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError(f"Neplatná adresa Keycloaku bez hostitele: {raw!r}")
    if scheme == "https":
        return raw
    if scheme == "http":
        if host in KEYCLOAK_LOOPBACK_HOSTS:
            return raw
        raise ValueError(
            f"Nešifrované HTTP připojení ke Keycloaku na nelokální hostitel '{host}' je zakázáno (vyžadováno ověřené HTTPS/TLS)."
        )
    raise ValueError(f"Nepodporované schéma URL pro Keycloak: {scheme!r} (vyžadováno https://).")


def open_keycloak_connection(
    base_url: str | None = None,
    *,
    timeout: float = 60.0,
    ca_file: str | None = None,
) -> tuple[HTTPConnection | HTTPSConnection, str]:
    """Otevře ověřené HTTPS spojení ke Keycloaku (plaintext HTTP jen na loopbacku pro testy)."""
    validated = resolve_keycloak_base_url(base_url)
    parsed = urlparse(validated)
    scheme = parsed.scheme.lower()
    host = parsed.hostname or ""
    base_path = parsed.path.rstrip("/")
    prefix = base_path if base_path.endswith("/identita") else f"{base_path}/identita"
    if scheme == "https":
        ctx = build_keycloak_ssl_context(ca_file=ca_file)
        return HTTPSConnection(host, parsed.port or 443, timeout=timeout, context=ctx), prefix
    return HTTPConnection(host, parsed.port or 80, timeout=timeout), prefix


def kc_token(base_url: str | None = None, *, ca_file: str | None = None) -> str:
    sec = subprocess.check_output(
        ["systemd-creds", "decrypt", f"--name={IAM_CLIENT}", str(IAM_CRED_PATH), "-"],
        text=True,
    ).strip()
    conn, prefix = open_keycloak_connection(base_url, timeout=60, ca_file=ca_file)
    form = urlencode({
        "grant_type": "client_credentials",
        "client_id": IAM_CLIENT,
        "client_secret": sec,
    }).encode("utf-8")
    try:
        conn.request(
            "POST",
            f"{prefix}/realms/{REALM}/protocol/openid-connect/token",
            body=form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        res = conn.getresponse()
        raw = res.read()
        if res.status != 200:
            raise RuntimeError(f"Keycloak token selhal: HTTP {res.status} {raw.decode('utf-8', 'replace')[:200]}")
        return json.loads(raw)["access_token"]
    finally:
        conn.close()


def kc_req(
    tok: str,
    method: str,
    path: str,
    data=None,
    ok_codes=(200, 201, 204),
    *,
    base_url: str | None = None,
    ca_file: str | None = None,
):
    conn, prefix = open_keycloak_connection(base_url, timeout=60, ca_file=ca_file)
    headers = {"Authorization": f"Bearer {tok}"}
    body = None
    if data is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    try:
        conn.request(method, prefix + path, body=body, headers=headers)
        res = conn.getresponse()
        raw = res.read()
        if res.status not in ok_codes:
            raise RuntimeError(f"Keycloak {method} {path} -> HTTP {res.status}: {raw.decode('utf-8', 'replace')[:250]}")
        return json.loads(raw) if raw else None
    finally:
        conn.close()


def zulip_target_role(kancelar: str) -> int:
    """Určí cílovou místní roli v Zulipu podle zařazení do kanceláře (11-vedeni = vlastník, ostatní = člen 400)."""
    return ZULIP_ROLE_OWNER if kancelar == "11-vedeni" else ZULIP_ROLE_MEMBER


def zulip_target_channels(kancelar: str) -> list[str]:
    """Vrátí cílový seznam Zulip kanálů pro danou kancelář."""
    return list(OFFICE_ZULIP_CHANNELS.get(kancelar, ["general"]))


def zulip_channels_to_remove(kancelar: str) -> list[str]:
    """Vrátí spravované kancelářské/vedoucí kanály Zulipu, ze kterých musí být uživatel odhlášen."""
    wanted = set(zulip_target_channels(kancelar))
    return [ch for ch in ALL_OFFICE_ZULIP_CHANNELS if ch not in wanted]


class ZulipRestClient:
    """Volitelný HTTP(S) REST klient pro správu uživatelů, rolí a odběrů v Zulipu."""

    def __init__(
        self,
        base_url: str,
        admin_email: str,
        admin_api_key: str,
        *,
        ca_file: str | None = None,
        timeout: float = 20.0,
    ) -> None:
        parsed = urlparse(base_url.strip().rstrip("/"))
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").strip().lower()
        if not host:
            raise ValueError(f"Neplatná adresa Zulip API: {base_url!r}")
        if scheme == "http" and host not in KEYCLOAK_LOOPBACK_HOSTS:
            raise ValueError(
                f"Nešifrované HTTP spojení do Zulipu na nelokální hostitel '{host}' je zakázáno."
            )
        if scheme not in ("https", "http"):
            raise ValueError(f"Nepodporované schéma URL pro Zulip: {scheme!r}")
        self.base_url = base_url.strip().rstrip("/")
        self.scheme = scheme
        self.host = host
        self.port = parsed.port or (443 if scheme == "https" else 80)
        base_path = parsed.path.rstrip("/")
        self.api_prefix = base_path if base_path.endswith("/api/v1") else f"{base_path}/api/v1"
        self.ca_file = ca_file
        self.timeout = timeout
        auth_bytes = f"{admin_email}:{admin_api_key}".encode("utf-8")
        self._auth_header = "Basic " + base64.b64encode(auth_bytes).decode("ascii")

    def request(self, method: str, endpoint: str, form: dict[str, Any] | None = None) -> dict[str, Any]:
        if self.scheme == "https":
            ctx = build_keycloak_ssl_context(ca_file=self.ca_file)
            conn: HTTPConnection | HTTPSConnection = HTTPSConnection(self.host, self.port, timeout=self.timeout, context=ctx)
        else:
            conn = HTTPConnection(self.host, self.port, timeout=self.timeout)
        path = f"{self.api_prefix}{endpoint}"
        headers = {"Authorization": self._auth_header, "Accept": "application/json"}
        body: bytes | None = None
        if form is not None:
            encoded = urlencode({k: str(v) for k, v in form.items()})
            if method.upper() in ("GET", "DELETE"):
                sep = "&" if "?" in path else "?"
                path = f"{path}{sep}{encoded}"
            else:
                headers["Content-Type"] = "application/x-www-form-urlencoded"
                body = encoded.encode("utf-8")
        try:
            conn.request(method.upper(), path, body=body, headers=headers)
            res = conn.getresponse()
            raw = res.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip() else {}
            if res.status >= 400 or (isinstance(parsed, dict) and parsed.get("result") == "error"):
                raise RuntimeError(f"Zulip {method} {endpoint} selhalo (HTTP {res.status}): {raw[:250]}")
            return parsed if isinstance(parsed, dict) else {"data": parsed}
        finally:
            conn.close()

    def find_user_by_email(self, email: str) -> dict[str, Any] | None:
        target = email.strip().lower()
        resp = self.request("GET", "/users")
        for member in resp.get("members") or []:
            cand_delivery = str(member.get("delivery_email") or "").strip().lower()
            cand_email = str(member.get("email") or "").strip().lower()
            if target in (cand_delivery, cand_email):
                return member
        return None

    def create_user(self, email: str, full_name: str) -> dict[str, Any]:
        return self.request(
            "POST",
            "/users",
            form={
                "email": email,
                "full_name": full_name or email,
                "password": secrets.token_urlsafe(24),
            },
        )

    def reactivate_user(self, user_id: int) -> dict[str, Any]:
        return self.request("POST", f"/users/{int(user_id)}/reactivate")

    def deactivate_user(self, user_id: int) -> dict[str, Any]:
        return self.request("DELETE", f"/users/{int(user_id)}")

    def update_user_role(self, user_id: int, role: int) -> dict[str, Any]:
        return self.request("PATCH", f"/users/{int(user_id)}", form={"role": int(role)})

    def add_subscriptions(self, email: str, streams: list[str]) -> dict[str, Any]:
        if not streams:
            return {"result": "success"}
        return self.request(
            "POST",
            "/users/me/subscriptions",
            form={
                "subscriptions": json.dumps([{"name": s} for s in streams], ensure_ascii=False),
                "principals": json.dumps([email], ensure_ascii=False),
            },
        )

    def remove_subscriptions(self, email: str, streams: list[str]) -> dict[str, Any]:
        if not streams:
            return {"result": "success"}
        return self.request(
            "DELETE",
            "/users/me/subscriptions",
            form={
                "subscriptions": json.dumps(streams, ensure_ascii=False),
                "principals": json.dumps([email], ensure_ascii=False),
            },
        )


def _zulip_rest_client_from_env() -> ZulipRestClient | None:
    api_url = os.environ.get("POLARITA_ZULIP_API_URL", "").strip()
    admin_email = os.environ.get("POLARITA_ZULIP_ADMIN_EMAIL", "").strip()
    admin_key = os.environ.get("POLARITA_ZULIP_ADMIN_KEY", "").strip()
    if api_url and admin_email and admin_key:
        return ZulipRestClient(
            api_url,
            admin_email,
            admin_key,
            ca_file=os.environ.get("POLARITA_ZULIP_CA_FILE", "").strip() or None,
        )
    return None


def sync_zulip_user_via_rest(
    client: ZulipRestClient,
    *,
    email: str,
    kancelar: str,
    full_name: str = "",
    create_if_missing: bool = False,
    reactivate: bool = False,
) -> dict[str, Any]:
    """Synchronizuje stav (reaktivace), roli a odběry kanálů v Zulipu přes REST API."""
    target_role = zulip_target_role(kancelar)
    wanted_channels = zulip_target_channels(kancelar)
    remove_channels = zulip_channels_to_remove(kancelar)

    user = client.find_user_by_email(email)
    created = False
    if user is None:
        if not create_if_missing:
            return {
                "status": "missing",
                "email": email,
                "user_id": None,
                "is_active": False,
                "created": False,
                "reactivated": False,
                "role_changed": False,
                "previous_role": None,
                "role": target_role,
                "added_streams": [],
                "removed_streams": [],
            }
        created_resp = client.create_user(email, full_name or email)
        created = True
        user = client.find_user_by_email(email) or {
            "user_id": created_resp.get("user_id"),
            "email": email,
            "is_active": True,
            "role": ZULIP_ROLE_MEMBER,
        }

    user_id = int(user["user_id"])
    was_active = bool(user.get("is_active", True))
    prev_role = int(user.get("role", ZULIP_ROLE_MEMBER))

    reactivated = False
    if reactivate and not was_active:
        client.reactivate_user(user_id)
        reactivated = True
        was_active = True

    role_changed = False
    if prev_role != target_role:
        client.update_user_role(user_id, target_role)
        role_changed = True

    if remove_channels:
        client.remove_subscriptions(email, remove_channels)
    if wanted_channels:
        client.add_subscriptions(email, wanted_channels)

    return {
        "status": "ok",
        "email": email,
        "user_id": user_id,
        "is_active": was_active,
        "created": created,
        "reactivated": reactivated,
        "role_changed": role_changed,
        "previous_role": prev_role,
        "role": target_role,
        "added_streams": wanted_channels,
        "removed_streams": remove_channels,
    }


def build_zulip_sync_shell_script(
    *,
    email: str,
    kancelar: str,
    full_name: str = "",
    create_if_missing: bool = False,
    reactivate: bool = False,
) -> str:
    """Sestaví idempotentní Django shell skript pro synchronizaci aktivity, role a kanálů v Zulipu."""
    target_role = zulip_target_role(kancelar)
    wanted_channels = zulip_target_channels(kancelar)
    remove_channels = zulip_channels_to_remove(kancelar)
    display_name = full_name or email
    return "\n".join(
        [
            "import json",
            "from zerver.models import Realm, Stream, Subscription, UserProfile",
            "from zerver.actions.create_user import do_create_user, do_reactivate_user",
            "from zerver.actions.users import do_change_user_role",
            "from zerver.actions.streams import bulk_add_subscriptions, bulk_remove_subscriptions",
            "r2 = Realm.objects.get(id=2)",
            f"u = UserProfile.objects.filter(delivery_email__iexact={email!r}, realm=r2).first()",
            "created = False",
            "reactivated = False",
            "role_changed = False",
            f"target_role = {target_role!r}",
            f"if u is None and {bool(create_if_missing)!r}:",
            f"    u = do_create_user(email={email!r}, password=None, realm=r2, full_name={display_name!r}, role=target_role, acting_user=None)",
            "    created = True",
            "if u is None:",
            "    print('ZULIP_SYNC_OK:', json.dumps({'status': 'missing', 'user_id': None, 'is_active': False, 'created': False, 'reactivated': False, 'role_changed': False, 'role': target_role, 'added_streams': [], 'removed_streams': []}))",
            "else:",
            "    prev_role = u.role",
            f"    if {bool(reactivate)!r} and not u.is_active:",
            "        do_reactivate_user(u, acting_user=None)",
            "        u.refresh_from_db()",
            "        reactivated = True",
            "    if u.role != target_role:",
            "        do_change_user_role(u, target_role, acting_user=None, notify=False)",
            "        u.refresh_from_db()",
            "        role_changed = True",
            f"    remove_candidates = list(Stream.objects.filter(realm=r2, name__in={remove_channels!r}))",
            "    active_rids = set(Subscription.objects.filter(user_profile=u, active=True, recipient_id__in=[s.recipient_id for s in remove_candidates]).values_list('recipient_id', flat=True))",
            "    to_remove = [s for s in remove_candidates if s.recipient_id in active_rids]",
            "    if to_remove:",
            "        bulk_remove_subscriptions(r2, [u], to_remove, acting_user=None)",
            f"    to_add = list(Stream.objects.filter(realm=r2, deactivated=False, name__in={wanted_channels!r}))",
            "    if to_add:",
            "        bulk_add_subscriptions(r2, to_add, [u], acting_user=None)",
            "    print('ZULIP_SYNC_OK:', json.dumps({'status': 'ok', 'user_id': u.id, 'is_active': bool(u.is_active), 'created': created, 'reactivated': reactivated, 'role_changed': role_changed, 'previous_role': prev_role, 'role': u.role, 'added_streams': [s.name for s in to_add], 'removed_streams': [s.name for s in to_remove]}))",
        ]
    )


def sync_zulip_user(
    *,
    email: str,
    kancelar: str,
    full_name: str = "",
    create_if_missing: bool = False,
    reactivate: bool = False,
    zulip_client: ZulipRestClient | None = None,
) -> dict[str, Any]:
    """Synchronizuje uživatele v Zulipu (aktivita, role, kanály) přes REST API nebo Django shell."""
    client = zulip_client or _zulip_rest_client_from_env()
    if client is not None:
        return sync_zulip_user_via_rest(
            client,
            email=email,
            kancelar=kancelar,
            full_name=full_name,
            create_if_missing=create_if_missing,
            reactivate=reactivate,
        )
    py_zulip = build_zulip_sync_shell_script(
        email=email,
        kancelar=kancelar,
        full_name=full_name,
        create_if_missing=create_if_missing,
        reactivate=reactivate,
    )
    proc = subprocess.run(
        [
            "incus", "exec", "-T", "zulip-test", "--", "runuser", "-u", "zulip", "--",
            "/home/zulip/deployments/current/manage.py", "shell", "-c", py_zulip,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    for line in (proc.stdout or "").splitlines():
        if line.startswith("ZULIP_SYNC_OK:"):
            raw_json = line.split("ZULIP_SYNC_OK:", 1)[1].strip()
            return json.loads(raw_json)
    return {
        "status": "ok",
        "email": email,
        "role": zulip_target_role(kancelar),
        "added_streams": zulip_target_channels(kancelar),
        "removed_streams": zulip_channels_to_remove(kancelar),
    }


def deactivate_zulip_user(email: str, *, zulip_client: ZulipRestClient | None = None) -> bool:
    """Deaktivuje účet v Zulipu (zachová historii zpráv)."""
    client = zulip_client or _zulip_rest_client_from_env()
    if client is not None:
        user = client.find_user_by_email(email)
        if user and user.get("is_active", True):
            client.deactivate_user(int(user["user_id"]))
            return True
        return False
    py_zulip = (
        "from zerver.models import Realm, UserProfile; "
        "from zerver.actions.users import do_deactivate_user; "
        "r2 = Realm.objects.get(id=2); "
        f"u = UserProfile.objects.filter(delivery_email__iexact={email!r}, realm=r2, is_active=True).first(); "
        "do_deactivate_user(u, acting_user=None) if u else None; "
        "print('ZULIP_DEACTIVATED:', bool(u))"
    )
    proc = subprocess.run(
        [
            "incus", "exec", "-T", "zulip-test", "--", "runuser", "-u", "zulip", "--",
            "/home/zulip/deployments/current/manage.py", "shell", "-c", py_zulip,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return "ZULIP_DEACTIVATED: True" in (proc.stdout or "")


def find_group_id(tok: str, target_path: str) -> str:
    parts = [p for p in target_path.strip("/").split("/") if p]
    if len(parts) != 2:
        raise ValueError(f"Očekávána cesta skupiny /kancelare/<nazev> nebo /partneri/<nazev>, zadáno: {target_path}")
    top_list = kc_req(tok, "GET", f"{ADMIN_REALM}/groups?briefRepresentation=false")
    parent = next((g for g in top_list if g["name"] == parts[0]), None)
    if not parent:
        raise RuntimeError(f"Chybí nadřazená skupina /{parts[0]} — spusť nejprve nastav-iam-keycloak.py")
    children = kc_req(tok, "GET", f"{ADMIN_REALM}/groups/{parent['id']}/children")
    child = next((g for g in children if g["name"] == parts[1]), None)
    if not child:
        raise RuntimeError(f"Skupina {target_path} neexistuje v Keycloaku")
    return child["id"]


def load_profil_module():
    import importlib.util
    if not PROFIL_SCRIPT.is_file():
        return None
    spec = importlib.util.spec_from_file_location("polarita_muj_profil", str(PROFIL_SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def issue_invite_and_print(emp_id: str, email: str, full_name: str, emp_type: str, office_label: str) -> None:
    mod = load_profil_module()
    if mod is None:
        print("Pozvánka: polarita-muj-profil není nasazen, přeskakuji generování pozvánky.")
        return
    mod.init_db()
    target = {
        "employee_id": emp_id,
        "email": email,
        "full_name": full_name,
        "employment_type": emp_type,
        "groups": [office_label],
    }
    tok, _ = mod.create_onboarding_invite(target, created_by="cli:novy-zamestnanec")
    inv_url = f"{PORTAL_ORIGIN}/pozvanka/{tok}"
    texts = mod.build_invite_texts(target, inv_url)
    print("\n=== NÁSTUPNÍ POZVÁNKA (PLATNOST 48 HODIN) ===")
    print(f"Odkaz: {inv_url}\n")
    print("--- Text do E-mailu ---")
    print(texts["email_text"])
    print("\n--- Text do SMS ---")
    print(texts["sms_text"])


def revoke_sip_and_tokens(emp_id: str, email: str) -> None:
    mod = load_profil_module()
    if mod is not None and emp_id:
        with mod.SIP_LOCK:
            data = mod.load_sip_store()
            exts = data.get("extensions") or {}
            if emp_id in exts:
                del exts[emp_id]
                mod.save_sip_store(data)
                mod.sync_asterisk_from_store(data)
                print(f"Asterisk: SIP klapka [{emp_id}] okamžitě odstraněna a PJSIP přenačten.")
    if PROFIL_DB_PATH.is_file():
        now = int(time.time())
        con = sqlite3.connect(PROFIL_DB_PATH)
        try:
            con.execute("UPDATE sip_qr_tokens SET used_at = ? WHERE email = ? AND used_at IS NULL", (now, email))
            con.execute("DELETE FROM onboarding_invites WHERE email = ?", (email,))
            con.commit()
        finally:
            con.close()
        print(f"Profil: všechny aktivní QR a zvací tokeny pro {email} zneplatněny.")


def do_pozvanka(tok: str, args: argparse.Namespace) -> None:
    users = kc_req(tok, "GET", f"{ADMIN_REALM}/users?{urlencode({'email': args.email, 'exact': 'true'})}")
    if len(users) != 1 or not users[0].get("enabled", False):
        raise SystemExit(f"Aktivní účet {args.email} nenalezen v Keycloaku")
    u = users[0]
    attrs = u.get("attributes") or {}
    emp_id = (attrs.get("employee_id") or [""])[0].strip()
    emp_type = (attrs.get("employment_type") or ["EMP"])[0].strip()
    full_name = f"{u.get('firstName') or ''} {u.get('lastName') or ''}".strip() or args.email
    groups = kc_req(tok, "GET", f"{ADMIN_REALM}/users/{u['id']}/groups") or []
    office_label = ", ".join(g.get("path", "") for g in groups) or emp_type
    mod = load_profil_module()
    if mod and re.fullmatch(r"[1-9][0-9]{3}", emp_id):
        mod.ensure_sip_extension(emp_id, full_name, rotate=False)
    issue_invite_and_print(emp_id, args.email, full_name, emp_type, office_label)


def do_nastup(tok: str, args: argparse.Namespace, *, zulip_client: ZulipRestClient | None = None) -> None:
    if not re.fullmatch(r"[1-9][0-9]{3}", args.cislo):
        raise SystemExit("Osobní číslo musí být 4místné (1001–9999)")
    if not re.fullmatch(r"[A-Z]{2}-[1-9][0-9]{2}", args.pobocka):
        raise SystemExit("Kód pobočky musí mít tvar např. CZ-101, SK-201")

    email = args.email or resolve_unique_email(tok, args.jmeno, args.prijmeni, args.cislo)
    group_path = "/partneri/sub-externi" if args.typ == "SUB" else f"/kancelare/{args.kancelar}"
    gid = find_group_id(tok, group_path)

    print("=== NÁSTUPNÍ BALÍČEK ZAMĚSTNANCE (JOINER) ===")
    print(f"  Jméno:         {args.jmeno} {args.prijmeni}")
    print(f"  Osobní číslo:  {args.typ}-{args.cislo} (SIP klapka: {args.cislo})")
    print(f"  Firemní email: {email}")
    print(f"  Skupina IAM:   {group_path}")
    print(f"  Pobočka ABAC:  {args.pobocka}")
    if args.dry_run:
        print("DRY-RUN: žádné změny neprovedeny.")
        return

    existing = kc_req(tok, "GET", f"{ADMIN_REALM}/users?{urlencode({'email': email, 'exact': 'true'})}")
    if existing:
        uid = existing[0]["id"]
        print(f"Keycloak: účet {email} už existuje ({uid}), aktualizuji atributy a skupinu.")
        u = existing[0]
        attrs = dict(u.get("attributes") or {})
        attrs.update({
            "employee_id": [args.cislo],
            "branch_id": [args.pobocka],
            "employment_type": [args.typ],
        })
        u["attributes"] = attrs
        u["enabled"] = True
        u["emailVerified"] = True
        kc_req(tok, "PUT", f"{ADMIN_REALM}/users/{uid}", u)
    else:
        kc_req(tok, "POST", f"{ADMIN_REALM}/users", {
            "username": email,
            "email": email,
            "firstName": args.jmeno,
            "lastName": args.prijmeni,
            "enabled": True,
            "emailVerified": True,
            "requiredActions": ["webauthn-register"],
            "attributes": {
                "employee_id": [args.cislo],
                "branch_id": [args.pobocka],
                "employment_type": [args.typ],
            },
        })
        created = kc_req(tok, "GET", f"{ADMIN_REALM}/users?{urlencode({'email': email, 'exact': 'true'})}")
        uid = created[0]["id"]
        print(f"Keycloak: založen centrální účet {email} ({uid}) s povinnou registrací YubiKey (webauthn-register).")

    cur_groups = kc_req(tok, "GET", f"{ADMIN_REALM}/users/{uid}/groups") or []
    for g in cur_groups:
        gp = g.get("path", "")
        if (gp.startswith("/kancelare/") or gp.startswith("/partneri/")) and g["id"] != gid:
            kc_req(tok, "DELETE", f"{ADMIN_REALM}/users/{uid}/groups/{g['id']}")
    kc_req(tok, "PUT", f"{ADMIN_REALM}/users/{uid}/groups/{gid}")
    print(f"Keycloak: uživatel zařazen do skupiny {group_path}.")

    # Kmenoví zaměstnanci dostávají automaticky i Zulip účet (příp. reaktivaci) + cílovou roli a kanály
    full_name = f"{args.jmeno} {args.prijmeni}"
    if args.typ != "SUB":
        zres = sync_zulip_user(
            email=email,
            kancelar=args.kancelar,
            full_name=full_name,
            create_if_missing=True,
            reactivate=True,
            zulip_client=zulip_client,
        )
        print(f"Zulip: synchronizováno {zres}")
    else:
        deactivate_zulip_user(email, zulip_client=zulip_client)
        print("Zulip: přeskočeno pro externího partnera SUB (nulový přístup do interní firmy).")

    # Automatické zřízení živé SIP klapky v Asterisku + vystavení 48h pozvánky do /muj-profil
    mod = load_profil_module()
    if mod is not None:
        mod.ensure_sip_extension(args.cislo, full_name, rotate=False)
        print(f"Asterisk: živá SIP klapka [{args.cislo}] založena a aktivována v PJSIP.")
    print("\n--- Přehled zřízených služeb ---")
    print(f"  Stalwart Mail schránka: {email} (doména polarita.cz)")
    print(f"  Asterisk SIP klapka:    [{args.cislo}] callerid=\"{full_name} <{args.cislo}>\" (přihlášení QR kódem v /muj-profil)")
    print("  SSO aplikace:           připraveno okamžitě přes Keycloak (dle kanceláře/role).")
    issue_invite_and_print(args.cislo, email, full_name, args.typ, group_path)


def do_presun(tok: str, args: argparse.Namespace, *, zulip_client: ZulipRestClient | None = None) -> dict[str, Any]:
    users = kc_req(tok, "GET", f"{ADMIN_REALM}/users?{urlencode({'email': args.email, 'exact': 'true'})}")
    if len(users) != 1:
        raise SystemExit(f"Účet {args.email} nenalezen v Keycloaku")
    u = users[0]
    uid = u["id"]
    attrs = dict(u.get("attributes") or {})
    cur_groups = kc_req(tok, "GET", f"{ADMIN_REALM}/users/{uid}/groups") or []

    # X07: Nejprve vyhodnoť externí / interní vztah a stávající skupiny PŘED jakoukoli mutací v Keycloaku.
    current_emp_type = ((attrs.get("employment_type") or [""])[0] or "").strip().upper()
    has_partner_group = any(g.get("path", "").startswith("/partneri/") for g in cur_groups)
    is_current_external = (current_emp_type == "SUB") or has_partner_group

    requested_typ = (getattr(args, "typ", "") or "").strip().upper()
    if requested_typ and requested_typ not in {"STAT", "EMP", "BRI", "SUB"}:
        raise ValueError(f"Neplatný typ pracovního vztahu '{requested_typ}'. Povoleno: STAT, EMP, BRI, SUB.")

    if is_current_external and not requested_typ:
        raise ValueError(
            f"Účet {args.email} je veden jako externista (employment_type={current_emp_type or 'SUB'}, "
            f"partneri={has_partner_group}). Přesun do interní kanceláře /kancelare/{args.kancelar} "
            "vyžaduje výslovně schválenou změnu vztahu (--typ EMP|BRI|STAT) nebo ponechání v /partneri/sub-externi (--typ SUB)."
        )

    target_emp_type = requested_typ or current_emp_type or "EMP"
    if target_emp_type == "SUB":
        new_path = "/partneri/sub-externi"
    else:
        if not getattr(args, "kancelar", ""):
            raise ValueError("Pro přesun interního zaměstnance uveďte cílovou kancelář (--kancelar).")
        new_path = f"/kancelare/{args.kancelar}"

    new_gid = find_group_id(tok, new_path)

    # X07: Odeber VŠECHNY konfliktní interní i externí skupiny PŘED přiřazením cílové skupiny (žádné souběžné členství ani při částečném selhání).
    removed_groups: list[str] = []
    already_in_target = False
    for g in cur_groups:
        gp = g.get("path", "")
        if g["id"] == new_gid:
            already_in_target = True
            continue
        if gp.startswith("/kancelare/") or gp.startswith("/partneri/"):
            kc_req(tok, "DELETE", f"{ADMIN_REALM}/users/{uid}/groups/{g['id']}")
            removed_groups.append(gp)
            print(f"Odebrána stará skupina: {gp}")

    if current_emp_type != target_emp_type:
        attrs["employment_type"] = [target_emp_type]
        u["attributes"] = attrs
        kc_req(tok, "PUT", f"{ADMIN_REALM}/users/{uid}", u)
        print(f"Keycloak: typ vztahu aktualizován {current_emp_type or 'unset'} -> {target_emp_type}.")

    if not already_in_target:
        kc_req(tok, "PUT", f"{ADMIN_REALM}/users/{uid}/groups/{new_gid}")
    kc_req(tok, "POST", f"{ADMIN_REALM}/users/{uid}/logout")

    full_name = f"{u.get('firstName') or ''} {u.get('lastName') or ''}".strip() or args.email
    zulip_result: dict[str, Any] | None = None
    if target_emp_type != "SUB":
        zulip_result = sync_zulip_user(
            email=args.email,
            kancelar=args.kancelar,
            full_name=full_name,
            create_if_missing=is_current_external,
            reactivate=is_current_external,
            zulip_client=zulip_client,
        )
        print(f"Zulip: role a kanály přenastaveny pro {args.email} -> {zulip_result}")
    else:
        deactivated = deactivate_zulip_user(args.email, zulip_client=zulip_client)
        zulip_result = {"status": "deactivated" if deactivated else "inactive", "is_active": False}
        print(f"Zulip: externí partner SUB nemá interní účet ({args.email} -> {zulip_result}).")
    print(f"PRESUN_OK: {args.email} -> {new_path} (Keycloak, Zulip i aktivní relace synchronizovány)")
    return {
        "email": args.email,
        "group_path": new_path,
        "employment_type": target_emp_type,
        "removed_groups": removed_groups,
        "zulip": zulip_result,
    }


def do_navrat(tok: str, args: argparse.Namespace, *, zulip_client: ZulipRestClient | None = None) -> dict[str, Any]:
    """Znovu aktivuje dříve deaktivovaného zaměstnance v Keycloaku, Zulipu i Asterisku."""
    users = kc_req(tok, "GET", f"{ADMIN_REALM}/users?{urlencode({'email': args.email, 'exact': 'true'})}")
    if len(users) != 1:
        raise SystemExit(f"Účet {args.email} nenalezen v Keycloaku")
    u = users[0]
    uid = u["id"]
    attrs = dict(u.get("attributes") or {})
    emp_id = (attrs.get("employee_id") or [""])[0].strip()
    emp_type = (getattr(args, "typ", "") or (attrs.get("employment_type") or ["EMP"])[0]).strip() or "EMP"
    branch_id = (getattr(args, "pobocka", "") or (attrs.get("branch_id") or ["CZ-101"])[0]).strip() or "CZ-101"
    if not re.fullmatch(r"[A-Z]{2}-[1-9][0-9]{2}", branch_id):
        raise SystemExit("Kód pobočky musí mít tvar např. CZ-101, SK-201")
    attrs["employment_type"] = [emp_type]
    attrs["branch_id"] = [branch_id]
    u["attributes"] = attrs
    u["enabled"] = True
    u["emailVerified"] = True
    req_actions = list(u.get("requiredActions") or [])
    if "webauthn-register" not in req_actions:
        req_actions.append("webauthn-register")
    u["requiredActions"] = req_actions
    kc_req(tok, "PUT", f"{ADMIN_REALM}/users/{uid}", u)

    cur_groups = kc_req(tok, "GET", f"{ADMIN_REALM}/users/{uid}/groups") or []
    target_kancelar = (getattr(args, "kancelar", "") or "").strip()
    if emp_type != "SUB" and not target_kancelar:
        for g in cur_groups:
            gp = g.get("path", "")
            if gp.startswith("/kancelare/"):
                cand = gp.removeprefix("/kancelare/").strip("/")
                if cand in OFFICE_ZULIP_CHANNELS:
                    target_kancelar = cand
                    break
        if not target_kancelar:
            raise SystemExit("Pro návrat zaměstnance uveďte --kancelar (účet nemá přiřazenou žádnou kancelář).")

    target_group_path = "/partneri/sub-externi" if emp_type == "SUB" else f"/kancelare/{target_kancelar}"
    target_gid = find_group_id(tok, target_group_path)
    for g in cur_groups:
        gp = g.get("path", "")
        if (gp.startswith("/kancelare/") or gp.startswith("/partneri/")) and g["id"] != target_gid:
            kc_req(tok, "DELETE", f"{ADMIN_REALM}/users/{uid}/groups/{g['id']}")
    kc_req(tok, "PUT", f"{ADMIN_REALM}/users/{uid}/groups/{target_gid}")

    full_name = f"{u.get('firstName') or ''} {u.get('lastName') or ''}".strip() or args.email
    zulip_result: dict[str, Any] | None = None
    if emp_type != "SUB":
        zulip_result = sync_zulip_user(
            email=args.email,
            kancelar=target_kancelar,
            full_name=full_name,
            create_if_missing=True,
            reactivate=True,
            zulip_client=zulip_client,
        )
        print(f"Zulip: účet reaktivován a práva obnovena pro {args.email} -> {zulip_result}")
    else:
        deactivate_zulip_user(args.email, zulip_client=zulip_client)
        print("Zulip: externí partner SUB nemá interní účet.")

    mod = load_profil_module()
    if mod is not None and re.fullmatch(r"[1-9][0-9]{3}", emp_id):
        mod.ensure_sip_extension(emp_id, full_name, rotate=False)
        print(f"Asterisk: SIP klapka [{emp_id}] obnovena.")
    if emp_id:
        issue_invite_and_print(emp_id, args.email, full_name, emp_type, target_group_path)

    print(f"NAVRAT_OK: {args.email} -> {target_group_path} (Keycloak i Zulip reaktivovány)")
    return {"email": args.email, "group_path": target_group_path, "zulip": zulip_result}


def do_odchod(tok: str, args: argparse.Namespace, *, zulip_client: ZulipRestClient | None = None) -> None:
    users = kc_req(tok, "GET", f"{ADMIN_REALM}/users?{urlencode({'email': args.email, 'exact': 'true'})}")
    if len(users) != 1:
        raise SystemExit(f"Účet {args.email} nenalezen v Keycloaku")
    u = users[0]
    uid = u["id"]

    # 1. Deaktivace (nikdy DELETE kvůli auditu)
    u["enabled"] = False
    kc_req(tok, "PUT", f"{ADMIN_REALM}/users/{uid}", u)
    # 2. Okamžité ukončení všech aktivních relací (OIDC logout)
    kc_req(tok, "POST", f"{ADMIN_REALM}/users/{uid}/logout")
    # 3. Odebrání FIDO2/WebAuthn klíčů (NIST SP 800-63B AAL3)
    creds = kc_req(tok, "GET", f"{ADMIN_REALM}/users/{uid}/credentials") or []
    removed_creds = 0
    for c in creds:
        if c.get("type") in ("webauthn", "webauthn-passwordless", "otp", "password"):
            kc_req(tok, "DELETE", f"{ADMIN_REALM}/users/{uid}/credentials/{c['id']}")
            removed_creds += 1
    print(f"Keycloak: účet {args.email} DEAKTIVOVÁN (zachován pro audit), relace ukončeny, odebráno {removed_creds} pověření.")

    # 4. Deaktivace v Zulipu (zachová historii zpráv)
    deactivated = deactivate_zulip_user(args.email, zulip_client=zulip_client)
    print(f"Zulip: deaktivace účtu {args.email} -> {deactivated}")
    emp_id = ((u.get("attributes") or {}).get("employee_id") or [""])[0].strip()
    revoke_sip_and_tokens(emp_id, args.email)
    print("ODCHOD_OK: Přístupy v celé firmě (Keycloak, Zulip, Asterisk SIP, pozvánky/QR) zneplatněny.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Nástupní, přesunový a odchodový balíček zaměstnance Polarita s.r.o.")
    parser.add_argument("--lokalne", action="store_true", help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_in = sub.add_parser("nastup", help="Založit nového zaměstnance (Joiner)")
    p_in.add_argument("--cislo", required=True, help="4místné osobní číslo (1001–9999) = SIP klapka")
    p_in.add_argument("--jmeno", required=True)
    p_in.add_argument("--prijmeni", required=True)
    p_in.add_argument("--kancelar", required=True, choices=sorted(OFFICE_ZULIP_CHANNELS.keys()))
    p_in.add_argument("--pobocka", default="CZ-101")
    p_in.add_argument("--typ", default="EMP", choices=["STAT", "EMP", "BRI", "SUB"])
    p_in.add_argument("--email", default="", help="Volitelný vlastní e-mail (výchozí jmeno.prijmeni@polarita.cz)")
    p_in.add_argument("--dry-run", action="store_true")

    p_mv = sub.add_parser("presun", help="Přesunout zaměstnance do jiné kanceláře (Mover)")
    p_mv.add_argument("--email", required=True)
    p_mv.add_argument("--kancelar", default="", choices=[""] + sorted(OFFICE_ZULIP_CHANNELS.keys()))
    p_mv.add_argument(
        "--typ",
        default="",
        choices=["", "STAT", "EMP", "BRI", "SUB"],
        help="Výslovně schválená změna pracovního vztahu (vyžadováno při převodu externisty SUB).",
    )

    p_out = sub.add_parser("odchod", help="Bezpečně deaktivovat odcházejícího zaměstnance (Leaver)")
    p_out.add_argument("--email", required=True)

    p_ret = sub.add_parser("navrat", help="Znovu aktivovat vracejícího se zaměstnance (Re-hire)")
    p_ret.add_argument("--email", required=True)
    p_ret.add_argument("--kancelar", default="", choices=[""] + sorted(OFFICE_ZULIP_CHANNELS.keys()))
    p_ret.add_argument("--pobocka", default="")
    p_ret.add_argument("--typ", default="", choices=["", "STAT", "EMP", "BRI", "SUB"])

    p_inv = sub.add_parser("pozvanka", help="Vystavit čerstvou 48h nástupní pozvánku (E-mail + SMS) pro existující účet")
    p_inv.add_argument("--email", required=True)

    args = parser.parse_args()
    if os.geteuid() != 0 or socket.gethostname().split(".")[0] != "polarita-hq":
        raise SystemExit("Skript patří spustit jako root na polarita-hq")

    tok = kc_token()
    try:
        if args.cmd == "nastup":
            do_nastup(tok, args)
        elif args.cmd == "presun":
            do_presun(tok, args)
        elif args.cmd == "odchod":
            do_odchod(tok, args)
        elif args.cmd == "navrat":
            do_navrat(tok, args)
        elif args.cmd == "pozvanka":
            do_pozvanka(tok, args)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
