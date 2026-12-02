#!/usr/bin/env python3
"""Idempotentní nastavení centrálního IAM (RBAC + ABAC) v Keycloaku 26 pro Polarita s.r.o.

Architektura dle NIST SP 800-162 (ABAC), NIST SP 800-207 (Zero Trust) a NIST SP 800-63B (AAL3):
- Skupiny (Groups) = pracoviště / kanceláře (11-vedeni až 18-lide-teren + partneri/sub-externi).
- Klientské role (Client Roles) = konkrétní oprávnění uvnitř každé aplikace (přiřazená skupinám, nikdy přímo lidem).
- Realm role = pouze celofiremní bezpečnostní perimetr (statutar, break-glass-approver, kmenovy, externi-sub).
- ABAC atributy uživatele = employee_id, branch_id (CZ-101…), employment_type (STAT|EMP|BRI|SUB).
- Žádná tajemství se netisknou; klientské klíče pro Traccar a oauth2-proxy se ukládají výhradně přes systemd-creds.

Spouští se jako root na polarita-hq:
  python3 nastav-iam-keycloak.py --jednatel-email <email> [--ts-host <host.ts.net>]
"""
from __future__ import annotations

import argparse
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
from urllib.parse import urlencode

REALM = "polarita"
ADMIN_REALM = f"/admin/realms/{REALM}"

PERIMETER_ROLES = {
    "statutar": "Jednatel společnosti (STAT-1001) s plnou správou",
    "break-glass-approver": "Nouzový schvalovatel v zastoupení (Break-Glass)",
    "kmenovy": "Kmenový zaměstnanec nebo brigádník Polarita s.r.o.",
    "externi-sub": "Externí smluvní partner (Certified Partner SUB)",
}

OFFICE_GROUPS = {
    "kancelare": [
        "11-vedeni",
        "12-marketing",
        "13-eshop-obchod",
        "14-elektro-revize",
        "15-pravo-normy",
        "16-finance-kancelar",
        "17-it-secops",
        "18-lide-teren",
    ],
    "partneri": [
        "sub-externi",
    ],
}

CLIENT_ROLES: dict[str, list[str]] = {
    "traccar": ["traccar-admin", "traccar-user"],
    "oauth2-proxy-chatwoot": ["chatwoot-admin", "chatwoot-agent"],
    "oauth2-proxy-paperclip": ["paperclip-board"],
    "oauth2-proxy-medusa": ["medusa-admin"],
    "umami": ["umami-viewer"],
    "zulip": ["zulip-owner", "zulip-member"],
    "vikunja": ["vikunja-user"],
    "paperless": ["paperless-admin", "paperless-user"],
    "moodle": ["moodle-admin", "moodle-user"],
    "gitea": ["gitea-admin", "gitea-user"],
    "oauth2-proxy-silverbullet": ["vault-write", "vault-read"],
    "reditelstvi-jednatel": ["reditelstvi-jednatel"],
}

# Mapování: skupina -> (realm role, {client_id: [client_roles]})
GROUP_GRANTS: dict[str, tuple[list[str], dict[str, list[str]]]] = {
    "/kancelare/11-vedeni": (
        ["statutar", "kmenovy"],
        {
            "realm-management": ["realm-admin"],
            "traccar": ["traccar-admin", "traccar-user"],
            "oauth2-proxy-chatwoot": ["chatwoot-admin", "chatwoot-agent"],
            "oauth2-proxy-paperclip": ["paperclip-board"],
            "oauth2-proxy-medusa": ["medusa-admin"],
            "umami": ["umami-viewer"],
            "zulip": ["zulip-owner", "zulip-member"],
            "vikunja": ["vikunja-user"],
            "paperless": ["paperless-admin", "paperless-user"],
            "moodle": ["moodle-admin", "moodle-user"],
            "gitea": ["gitea-admin", "gitea-user"],
            "oauth2-proxy-silverbullet": ["vault-write", "vault-read"],
            "reditelstvi-jednatel": ["reditelstvi-jednatel"],
        },
    ),
    "/kancelare/12-marketing": (
        ["kmenovy"],
        {
            "zulip": ["zulip-member"],
            "oauth2-proxy-silverbullet": ["vault-read"],
            "vikunja": ["vikunja-user"],
            "umami": ["umami-viewer"],
        },
    ),
    "/kancelare/13-eshop-obchod": (
        ["kmenovy"],
        {
            "zulip": ["zulip-member"],
            "vikunja": ["vikunja-user"],
            "oauth2-proxy-chatwoot": ["chatwoot-agent"],
            "oauth2-proxy-medusa": ["medusa-admin"],
        },
    ),
    "/kancelare/14-elektro-revize": (
        ["kmenovy"],
        {
            "zulip": ["zulip-member"],
            "oauth2-proxy-silverbullet": ["vault-read"],
            "paperless": ["paperless-user"],
            "vikunja": ["vikunja-user"],
            "moodle": ["moodle-user"],
            "traccar": ["traccar-user"],
        },
    ),
    "/kancelare/15-pravo-normy": (
        ["kmenovy"],
        {
            "zulip": ["zulip-member"],
            "oauth2-proxy-silverbullet": ["vault-write", "vault-read"],
            "paperless": ["paperless-user"],
        },
    ),
    "/kancelare/16-finance-kancelar": (
        ["kmenovy"],
        {
            "zulip": ["zulip-member"],
            "paperless": ["paperless-user"],
            "vikunja": ["vikunja-user"],
            "oauth2-proxy-chatwoot": ["chatwoot-agent"],
        },
    ),
    "/kancelare/17-it-secops": (
        ["kmenovy"],
        {
            "zulip": ["zulip-member"],
            "oauth2-proxy-silverbullet": ["vault-write", "vault-read"],
            "gitea": ["gitea-admin", "gitea-user"],
        },
    ),
    "/kancelare/18-lide-teren": (
        ["kmenovy"],
        {
            "zulip": ["zulip-member"],
            "vikunja": ["vikunja-user"],
            "moodle": ["moodle-user"],
            "traccar": ["traccar-user"],
        },
    ),
    "/partneri/sub-externi": (
        ["externi-sub"],
        {
            "moodle": ["moodle-user"],
        },
    ),
}


class KcApiError(RuntimeError):
    def __init__(self, method: str, path: str, status: int, detail: str = ""):
        self.status = status
        super().__init__(f"Keycloak {method} {path} -> HTTP {status}: {detail[:300]}")


class KcClient:
    def __init__(self, token: str):
        self.token = token

    def req(self, method: str, path: str, data=None, ok_codes=(200, 201, 204)):
        conn = HTTPConnection("127.0.0.1", 8080, timeout=60)
        headers = {"Authorization": f"Bearer {self.token}"}
        body = None
        if data is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        try:
            conn.request(method, "/identita" + path, body=body, headers=headers)
            res = conn.getresponse()
            raw = res.read()
            if res.status not in ok_codes:
                raise KcApiError(method, path, res.status, raw.decode("utf-8", "replace"))
            return json.loads(raw) if raw else None
        finally:
            conn.close()


def token_client_credentials(realm: str, client_id: str, client_secret: str) -> str:
    conn = HTTPConnection("127.0.0.1", 8080, timeout=60)
    form = urlencode({
        "grant_type": "client_credentials",
        "client_id": client_id,
        "client_secret": client_secret,
    }).encode("utf-8")
    try:
        conn.request(
            "POST",
            f"/identita/realms/{realm}/protocol/openid-connect/token",
            body=form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        res = conn.getresponse()
        raw = res.read()
        if res.status != 200:
            raise KcApiError("POST", f"/realms/{realm}/token", res.status, raw.decode("utf-8", "replace"))
        return json.loads(raw)["access_token"]
    finally:
        conn.close()


IAM_CLIENT = "polarita-iam-sprava"
IAM_CRED_PATH = Path("/etc/polarita/iam-proxy/polarita-iam-sprava.cred")


def decrypt_cred(path: Path, name: str) -> str:
    return subprocess.check_output(
        ["systemd-creds", "decrypt", f"--name={name}", str(path), "-"],
        text=True,
    ).strip()


def ensure_iam_service_client_token() -> str:
    """Získá přístupový token vyhrazeného servisního klienta polarita-iam-sprava (jen realm polarita)."""
    if not IAM_CRED_PATH.is_file():
        raise RuntimeError(f"Chybí šifrované tajemství {IAM_CRED_PATH}")
    sec = decrypt_cred(IAM_CRED_PATH, IAM_CLIENT)
    return token_client_credentials(REALM, IAM_CLIENT, sec)


def encrypt_cred(path: Path, name: str, plaintext: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    stage = path.with_suffix(".next")
    subprocess.run(
        ["systemd-creds", "encrypt", f"--name={name}", "-", str(stage)],
        input=plaintext.encode("utf-8"),
        check=True,
    )
    os.chmod(stage, 0o600)
    stage.replace(path)


def ensure_user_profile_attributes(kc: KcClient) -> None:
    prof = kc.req("GET", f"{ADMIN_REALM}/users/profile")
    existing = {a["name"] for a in prof.get("attributes", [])}
    custom_defs = [
        ("employee_id", "Osobní číslo (1001–9999)"),
        ("branch_id", "Kód pobočky (CZ-101…)"),
        ("employment_type", "Typ vztahu (STAT/EMP/BRI/SUB)"),
    ]
    changed = False
    for name, label in custom_defs:
        if name not in existing:
            prof["attributes"].append({
                "name": name,
                "displayName": label,
                "validations": {},
                "permissions": {"view": ["admin", "user"], "edit": ["admin"]},
                "multivalued": False,
            })
            changed = True
    if changed:
        kc.req("PUT", f"{ADMIN_REALM}/users/profile", prof)
        print("UserProfile: přidány ABAC atributy employee_id, branch_id, employment_type")


def ensure_realm_security(kc: KcClient) -> None:
    realm = kc.req("GET", ADMIN_REALM)
    realm["registrationAllowed"] = False
    realm["resetPasswordAllowed"] = False
    realm["bruteForceProtected"] = True
    realm["ssoSessionIdleTimeout"] = 1800
    realm["ssoSessionMaxLifespan"] = 36000
    kc.req("PUT", ADMIN_REALM, realm)
    print("Realm security: registration=false, bruteForce=true, idle=30m, max=10h")


def ensure_realm_roles(kc: KcClient) -> dict[str, dict]:
    existing = {r["name"]: r for r in kc.req("GET", f"{ADMIN_REALM}/roles")}
    for name, desc in PERIMETER_ROLES.items():
        if name not in existing:
            kc.req("POST", f"{ADMIN_REALM}/roles", {"name": name, "description": desc})
            existing[name] = kc.req("GET", f"{ADMIN_REALM}/roles/{name}")
            print(f"Realm role vytvořena: {name}")
    return existing


def ensure_groups(kc: KcClient) -> dict[str, str]:
    top_list = kc.req("GET", f"{ADMIN_REALM}/groups?briefRepresentation=false")
    top_map = {g["name"]: g for g in top_list}
    path_to_id: dict[str, str] = {}

    for parent_name, children in OFFICE_GROUPS.items():
        if parent_name not in top_map:
            kc.req("POST", f"{ADMIN_REALM}/groups", {"name": parent_name})
            top_list = kc.req("GET", f"{ADMIN_REALM}/groups?briefRepresentation=false")
            top_map = {g["name"]: g for g in top_list}
        parent = top_map[parent_name]
        parent_id = parent["id"]
        sub_list = kc.req("GET", f"{ADMIN_REALM}/groups/{parent_id}/children")
        sub_map = {g["name"]: g["id"] for g in sub_list}
        for child in children:
            if child not in sub_map:
                kc.req("POST", f"{ADMIN_REALM}/groups/{parent_id}/children", {"name": child})
                sub_list = kc.req("GET", f"{ADMIN_REALM}/groups/{parent_id}/children")
                sub_map = {g["name"]: g["id"] for g in sub_list}
                print(f"Skupina vytvořena: /{parent_name}/{child}")
            path_to_id[f"/{parent_name}/{child}"] = sub_map[child]
    return path_to_id


def ensure_client_scopes(kc: KcClient) -> dict[str, str]:
    scopes = {s["name"]: s for s in kc.req("GET", f"{ADMIN_REALM}/client-scopes")}
    result: dict[str, str] = {}

    # 1. polarita-org (ABAC atributy)
    if "polarita-org" not in scopes:
        kc.req("POST", f"{ADMIN_REALM}/client-scopes", {
            "name": "polarita-org",
            "description": "ABAC atributy organizace (employee_id, branch_id, employment_type)",
            "protocol": "openid-connect",
            "attributes": {"include.in.token.scope": "true", "display.on.consent.screen": "false"},
        })
        scopes = {s["name"]: s for s in kc.req("GET", f"{ADMIN_REALM}/client-scopes")}
    org_id = scopes["polarita-org"]["id"]
    result["polarita-org"] = org_id
    existing_mappers = {m["name"] for m in kc.req("GET", f"{ADMIN_REALM}/client-scopes/{org_id}/protocol-mappers/models")}
    for attr in ("employee_id", "branch_id", "employment_type"):
        if attr not in existing_mappers:
            kc.req("POST", f"{ADMIN_REALM}/client-scopes/{org_id}/protocol-mappers/models", {
                "name": attr,
                "protocol": "openid-connect",
                "protocolMapper": "oidc-usermodel-attribute-mapper",
                "config": {
                    "user.attribute": attr,
                    "claim.name": attr,
                    "jsonType.label": "String",
                    "id.token.claim": "true",
                    "access.token.claim": "true",
                    "userinfo.token.claim": "true",
                },
            })

    # 2. polarita-groups (cesty kanceláří)
    if "polarita-groups" not in scopes:
        kc.req("POST", f"{ADMIN_REALM}/client-scopes", {
            "name": "polarita-groups",
            "description": "Skupiny pracovišť Polarita (/kancelare/...)",
            "protocol": "openid-connect",
            "attributes": {"include.in.token.scope": "true", "display.on.consent.screen": "false"},
        })
        scopes = {s["name"]: s for s in kc.req("GET", f"{ADMIN_REALM}/client-scopes")}
    grp_id = scopes["polarita-groups"]["id"]
    result["polarita-groups"] = grp_id
    existing_grp_mappers = {m["name"] for m in kc.req("GET", f"{ADMIN_REALM}/client-scopes/{grp_id}/protocol-mappers/models")}
    if "groups" not in existing_grp_mappers:
        kc.req("POST", f"{ADMIN_REALM}/client-scopes/{grp_id}/protocol-mappers/models", {
            "name": "groups",
            "protocol": "openid-connect",
            "protocolMapper": "oidc-group-membership-mapper",
            "config": {
                "claim.name": "groups",
                "full.path": "true",
                "id.token.claim": "true",
                "access.token.claim": "true",
                "userinfo.token.claim": "true",
            },
        })

    # 3. Standardní scope "groups" (vyžadovaný např. Traccar OIDC)
    if "groups" not in scopes:
        kc.req("POST", f"{ADMIN_REALM}/client-scopes", {
            "name": "groups",
            "description": "Standardní OIDC scope groups (vyžadován klienty jako Traccar)",
            "protocol": "openid-connect",
            "attributes": {"include.in.token.scope": "true", "display.on.consent.screen": "false"},
        })
        scopes = {s["name"]: s for s in kc.req("GET", f"{ADMIN_REALM}/client-scopes")}
    result["groups"] = scopes["groups"]["id"]

    for sname in ("roles", "email", "profile"):
        if sname in scopes:
            result[sname] = scopes[sname]["id"]
    return result


def get_client(kc: KcClient, client_id: str) -> dict | None:
    rows = kc.req("GET", f"{ADMIN_REALM}/clients?{urlencode({'clientId': client_id})}")
    return rows[0] if rows else None


def ensure_client(kc: KcClient, client_id: str, cfg: dict) -> dict:
    cur = get_client(kc, client_id)
    if not cur:
        payload = {
            "clientId": client_id,
            "protocol": "openid-connect",
            "publicClient": False,
            "enabled": True,
            "standardFlowEnabled": True,
            "implicitFlowEnabled": False,
            "directAccessGrantsEnabled": False,
            "serviceAccountsEnabled": False,
            "fullScopeAllowed": False,
            "secret": secrets.token_urlsafe(40),
        }
        payload.update(cfg)
        kc.req("POST", f"{ADMIN_REALM}/clients", payload)
        print(f"Klient vytvořen: {client_id}")
        cur = get_client(kc, client_id)
        assert cur is not None
        return cur
    updated = dict(cur)
    for k, v in cfg.items():
        if k == "attributes":
            attrs = dict(updated.get("attributes") or {})
            attrs.update(v)
            updated["attributes"] = attrs
        else:
            updated[k] = v
    kc.req("PUT", f"{ADMIN_REALM}/clients/{cur['id']}", updated)
    return get_client(kc, client_id)


def attach_default_scope(kc: KcClient, client_uuid: str, scope_id: str) -> None:
    cur = {s["id"] for s in kc.req("GET", f"{ADMIN_REALM}/clients/{client_uuid}/default-client-scopes")}
    if scope_id not in cur:
        kc.req("PUT", f"{ADMIN_REALM}/clients/{client_uuid}/default-client-scopes/{scope_id}")


def ensure_client_roles_and_mappers(kc: KcClient, ts_host: str, scopes: dict[str, str]) -> dict[str, dict]:
    # 1. Noví / aktivovaní klienti
    managed_specs = {
        "traccar": {
            "enabled": True,
            "fullScopeAllowed": False,
            "redirectUris": [
                f"https://{ts_host}:8454/*",
                "https://traccar.int.polarita.cz/*",
                "org.traccar.manager:/api/session/openid/callback",
            ],
            "webOrigins": [f"https://{ts_host}:8454", "https://traccar.int.polarita.cz"],
            "attributes": {"pkce.code.challenge.method": ""},
        },
        "oauth2-proxy-chatwoot": {
            "enabled": True,
            "fullScopeAllowed": False,
            "redirectUris": [
                f"https://{ts_host}:8453/oauth2/callback",
                "https://chatwoot.int.polarita.cz/oauth2/callback",
            ],
            "webOrigins": [f"https://{ts_host}:8453", "https://chatwoot.int.polarita.cz"],
            "attributes": {"pkce.code.challenge.method": "S256"},
        },
        "oauth2-proxy-paperclip": {
            "enabled": True,
            "fullScopeAllowed": False,
            "redirectUris": [
                f"https://{ts_host}:8445/oauth2/callback",
                "https://paperclip.int.polarita.cz/oauth2/callback",
            ],
            "webOrigins": [f"https://{ts_host}:8445", "https://paperclip.int.polarita.cz"],
            "attributes": {"pkce.code.challenge.method": "S256"},
        },
        "oauth2-proxy-medusa": {
            "enabled": True,
            "fullScopeAllowed": False,
            "redirectUris": [
                f"https://{ts_host}:8450/oauth2/callback",
                "https://eshop.int.polarita.cz/oauth2/callback",
            ],
            "webOrigins": [f"https://{ts_host}:8450", "https://eshop.int.polarita.cz"],
            "attributes": {"pkce.code.challenge.method": "S256"},
        },
        "umami": {
            "enabled": True,
            "fullScopeAllowed": False,
            "redirectUris": [
                f"https://{ts_host}:8449/oauth2/callback",
                "https://umami.int.polarita.cz/oauth2/callback",
            ],
            "webOrigins": [f"https://{ts_host}:8449", "https://umami.int.polarita.cz"],
            "attributes": {"pkce.code.challenge.method": "S256"},
        },
    }
    clients: dict[str, dict] = {}
    for cid, spec in managed_specs.items():
        clients[cid] = ensure_client(kc, cid, spec)

    # Načíst ostatní existující klienty
    for cid in list(CLIENT_ROLES.keys()) + ["realm-management"]:
        if cid not in clients:
            c = get_client(kc, cid)
            if c:
                clients[cid] = c

    # Vypnout zastaralé fullScopeAllowed u zulip a připojit polarita-org
    if "zulip" in clients:
        z = dict(clients["zulip"])
        if z.get("fullScopeAllowed"):
            z["fullScopeAllowed"] = False
            kc.req("PUT", f"{ADMIN_REALM}/clients/{z['id']}", z)
            print("Zulip: vypnuto zastaralé fullScopeAllowed")

    # Vytvořit klientské role a připojit scope polarita-org + roles
    for cid, role_names in CLIENT_ROLES.items():
        c = clients.get(cid)
        if not c:
            continue
        cuuid = c["id"]
        attach_default_scope(kc, cuuid, scopes["polarita-org"])
        if "roles" in scopes:
            attach_default_scope(kc, cuuid, scopes["roles"])
        if cid != "traccar":
            attach_default_scope(kc, cuuid, scopes["polarita-groups"])
        elif "groups" in scopes:
            attach_default_scope(kc, cuuid, scopes["groups"])

        existing_roles = {r["name"]: r for r in kc.req("GET", f"{ADMIN_REALM}/clients/{cuuid}/roles")}
        for rname in role_names:
            if rname not in existing_roles:
                kc.req("POST", f"{ADMIN_REALM}/clients/{cuuid}/roles", {"name": rname})
                print(f"Klientská role vytvořena: {cid}:{rname}")

        # Pokud je fullScopeAllowed=False, explicitně povolit vlastní klientské role v scope-mappings klienta
        all_roles = kc.req("GET", f"{ADMIN_REALM}/clients/{cuuid}/roles")
        scoped = {r["id"] for r in kc.req("GET", f"{ADMIN_REALM}/clients/{cuuid}/scope-mappings/clients/{cuuid}")}
        missing_scope = [r for r in all_roles if r["id"] not in scoped]
        if missing_scope:
            kc.req("POST", f"{ADMIN_REALM}/clients/{cuuid}/scope-mappings/clients/{cuuid}", missing_scope)

    # Speciální čistý mapper pro Traccar: mapuje klientské role traccar -> claim "groups"
    if "traccar" in clients:
        tuuid = clients["traccar"]["id"]
        tmappers = {m["name"] for m in kc.req("GET", f"{ADMIN_REALM}/clients/{tuuid}/protocol-mappers/models")}
        if "traccar-roles-as-groups" not in tmappers:
            kc.req("POST", f"{ADMIN_REALM}/clients/{tuuid}/protocol-mappers/models", {
                "name": "traccar-roles-as-groups",
                "protocol": "openid-connect",
                "protocolMapper": "oidc-usermodel-client-role-mapper",
                "config": {
                    "usermodel.clientRoleMapping.clientId": "traccar",
                    "claim.name": "groups",
                    "multivalued": "true",
                    "jsonType.label": "String",
                    "id.token.claim": "true",
                    "access.token.claim": "true",
                    "userinfo.token.claim": "true",
                },
            })
            print("Traccar: přidán protocol mapper traccar-roles-as-groups")

    # Pro oauth2-proxy klienty (provider=keycloak-oidc) přidat audience + client-role mapper do resource_access
    for px_cid in ("oauth2-proxy-chatwoot", "oauth2-proxy-paperclip", "oauth2-proxy-medusa", "umami"):
        if px_cid in clients:
            puuid = clients[px_cid]["id"]
            pmappers = {m["name"] for m in kc.req("GET", f"{ADMIN_REALM}/clients/{puuid}/protocol-mappers/models")}
            if "audience-self" not in pmappers:
                kc.req("POST", f"{ADMIN_REALM}/clients/{puuid}/protocol-mappers/models", {
                    "name": "audience-self",
                    "protocol": "openid-connect",
                    "protocolMapper": "oidc-audience-mapper",
                    "config": {
                        "included.client.audience": px_cid,
                        "id.token.claim": "false",
                        "access.token.claim": "true",
                    },
                })
            if "client-roles-id-token" not in pmappers:
                kc.req("POST", f"{ADMIN_REALM}/clients/{puuid}/protocol-mappers/models", {
                    "name": "client-roles-id-token",
                    "protocol": "openid-connect",
                    "protocolMapper": "oidc-usermodel-client-role-mapper",
                    "config": {
                        "usermodel.clientRoleMapping.clientId": px_cid,
                        "claim.name": f"resource_access.{px_cid}.roles",
                        "multivalued": "true",
                        "jsonType.label": "String",
                        "id.token.claim": "true",
                        "access.token.claim": "true",
                        "userinfo.token.claim": "true",
                    },
                })

    return clients


def assign_group_grants(kc: KcClient, group_ids: dict[str, str], realm_roles: dict[str, dict], clients: dict[str, dict]) -> None:
    for gpath, (r_names, c_map) in GROUP_GRANTS.items():
        gid = group_ids[gpath]
        # Realm role
        cur_rr = {r["name"] for r in kc.req("GET", f"{ADMIN_REALM}/groups/{gid}/role-mappings/realm")}
        add_rr = [realm_roles[n] for n in r_names if n not in cur_rr and n in realm_roles]
        if add_rr:
            kc.req("POST", f"{ADMIN_REALM}/groups/{gid}/role-mappings/realm", add_rr)
        # Client role
        for cid, cr_names in c_map.items():
            c = clients.get(cid)
            if not c:
                continue
            cuuid = c["id"]
            all_cr = {r["name"]: r for r in kc.req("GET", f"{ADMIN_REALM}/clients/{cuuid}/roles")}
            cur_cr = {r["name"] for r in kc.req("GET", f"{ADMIN_REALM}/groups/{gid}/role-mappings/clients/{cuuid}")}
            add_cr = [all_cr[n] for n in cr_names if n not in cur_cr and n in all_cr]
            if add_cr:
                kc.req("POST", f"{ADMIN_REALM}/groups/{gid}/role-mappings/clients/{cuuid}", add_cr)
    print(f"Přiřazena děděná práva všem {len(GROUP_GRANTS)} skupinám pracovišť (0 přímých rolí na lidech)")


def configure_jednatel(kc: KcClient, email: str, group_ids: dict[str, str]) -> None:
    users = kc.req("GET", f"{ADMIN_REALM}/users?{urlencode({'email': email, 'exact': 'true'})}")
    if len(users) != 1:
        raise RuntimeError(f"Očekáván právě 1 účet pro {email}, nalezeno: {len(users)}")
    u = users[0]
    uid = u["id"]
    attrs = dict(u.get("attributes") or {})
    attrs["employee_id"] = ["1001"]
    attrs["branch_id"] = ["CZ-101"]
    attrs["employment_type"] = ["STAT"]
    u["attributes"] = attrs
    u["emailVerified"] = True
    u["enabled"] = True
    kc.req("PUT", f"{ADMIN_REALM}/users/{uid}", u)

    cur_groups = {g["id"] for g in kc.req("GET", f"{ADMIN_REALM}/users/{uid}/groups")}
    vedeni_id = group_ids["/kancelare/11-vedeni"]
    if vedeni_id not in cur_groups:
        kc.req("PUT", f"{ADMIN_REALM}/users/{uid}/groups/{vedeni_id}")
    print(f"Jednatel {email}: zařazen do /kancelare/11-vedeni + ABAC (1001 / CZ-101 / STAT)")


def export_encrypted_client_secrets(kc: KcClient, clients: dict[str, dict]) -> None:
    targets = {
        "traccar": (Path("/etc/polarita/traccar-test/oidc-traccar.cred"), "oidc-traccar"),
        "oauth2-proxy-chatwoot": (Path("/etc/polarita/iam-proxy/chatwoot-client.cred"), "chatwoot-client"),
        "oauth2-proxy-paperclip": (Path("/etc/polarita/iam-proxy/paperclip-client.cred"), "paperclip-client"),
        "oauth2-proxy-medusa": (Path("/etc/polarita/iam-proxy/medusa-client.cred"), "medusa-client"),
        "umami": (Path("/etc/polarita/iam-proxy/umami-client.cred"), "umami-client"),
    }
    for cid, (dest, cred_name) in targets.items():
        c = clients.get(cid)
        if not c:
            continue
        sec_val = kc.req("GET", f"{ADMIN_REALM}/clients/{c['id']}/client-secret")["value"]
        if not sec_val:
            raise RuntimeError(f"Chybí tajemství klienta {cid}")
        encrypt_cred(dest, cred_name, sec_val)
        print(f"Zašifrován client secret -> {dest} (systemd-creds)")


def main() -> int:
    parser = argparse.ArgumentParser(description="Nastavení centrálního IAM (RBAC + ABAC) v Keycloaku Polarity")
    parser.add_argument("--jednatel-email", required=True, help="Přihlašovací e-mail jednatele v Keycloaku")
    parser.add_argument("--ts-host", required=True, help="Tailscale DNS jméno uzlu (např. uzel.tailnet.ts.net)")
    parser.add_argument("--lokalne", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if os.geteuid() != 0 or socket.gethostname().split(".")[0] != "polarita-hq":
        raise SystemExit("Skript patří spustit jako root na polarita-hq")
    os.umask(0o077)

    if not args.lokalne:
        pid = json.loads(subprocess.check_output(["incus", "query", "/1.0/instances/keycloak-test/state"]))["pid"]
        cmd = ["nsenter", "--target", str(pid), "--net", "--", sys.executable, __file__,
               "--lokalne", "--jednatel-email", args.jednatel_email, "--ts-host", args.ts_host]
        return subprocess.call(cmd)

    tok = ensure_iam_service_client_token()
    kc = KcClient(tok)
    # Bezpečnostní kontrola: klient nesmí mít přístup do realmu master
    try:
        kc.req("GET", "/admin/realms/master/clients?max=1")
    except KcApiError as exc:
        if exc.status != 403:
            raise
    else:
        raise RuntimeError("Bezpečnostní chyba: polarita-iam-sprava má neočekávaný přístup do realmu master!")

    ensure_realm_security(kc)
    ensure_user_profile_attributes(kc)
    realm_roles = ensure_realm_roles(kc)
    group_ids = ensure_groups(kc)
    scopes = ensure_client_scopes(kc)
    clients = ensure_client_roles_and_mappers(kc, args.ts_host, scopes)
    assign_group_grants(kc, group_ids, realm_roles, clients)
    configure_jednatel(kc, args.jednatel_email, group_ids)
    export_encrypted_client_secrets(kc, clients)
    print("IAM_KEYCLOAK_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
