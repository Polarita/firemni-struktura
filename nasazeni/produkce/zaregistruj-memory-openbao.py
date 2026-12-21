#!/usr/bin/env python3
"""Jednorázová registrace nativní role `memory-svc` a přenos tajemství do OpenBao (`openbao-test`).

Bezpečnostní zásady:
- Vyžaduje 3 z 5 obnovovacích podílů na stdin jako JSON pole (nikdy neukládá na disk).
- Dočasný root token existuje pouze v RAM a ve `finally` je okamžitě revokován + ověřen přes 403.
- Aktuální politiku `sprava-test` zásadně načítá a pouze aditivně doplňuje (nikdy nepřepíše cizí role).
- Žádná tajná hodnota ani podíl se nikde neloguje ani netiskne.
"""

from __future__ import annotations

import base64
import fcntl
import hmac
import json
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
from urllib.error import HTTPError

ROLE = "memory-svc"
FILES = {
    "api-token": "memory/api-token",
    "db-password": "memory/db-password",
}
TPM_CRED_FILE = Path("/etc/polarita/memory-svc/memory-svc.cred")

MEMORY_ACL_POLICY = (
    'path "auth/token/revoke-self" { capabilities = ["update"] }\n'
    'path "test/data/memory/api-token" { capabilities = ["read"] }\n'
    'path "test/data/memory/db-password" { capabilities = ["read"] }\n'
)

SPRAVA_ADDITIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (f"auth/approle/role/{ROLE}/role-id", ("read",)),
    (f"auth/approle/role/{ROLE}/secret-id", ("update",)),
    ("test/metadata/memory/*", ("read",)),
    ("test/data/memory/*", ("create", "update")),
)


def allow_rule(path: str, caps: tuple[str, ...]) -> str:
    return "path " + json.dumps(path) + " { capabilities = " + json.dumps(list(caps)) + " }\n"


def merge_sprava_policy(existing_policy: str) -> str:
    """Aditivně doplní oprávnění pro `memory-svc` do existující politiky `sprava-test`."""
    base = str(existing_policy or "")
    if 'path "auth/token/revoke-self"' not in base:
        raise RuntimeError("Načtená politika sprava-test neobsahuje očekávaná základní pravidla (fail-closed).")
    out = base if base.endswith("\n") else (base + "\n")
    for path, caps in SPRAVA_ADDITIONS:
        marker = "path " + json.dumps(path)
        if marker not in out:
            out += allow_rule(path, caps)
    return out


def _validate_secret_values(values: dict[str, str]) -> dict[str, str]:
    api_tok = str(values.get("api-token") or "").strip()
    db_pwd = str(values.get("db-password") or "").strip()
    if not re.fullmatch(r"[a-f0-9]{64}", api_tok):
        raise ValueError("Neplatný formát api-token.")
    if not re.fullmatch(r"[a-f0-9]{48,64}", db_pwd):
        raise ValueError("Neplatný formát db-password.")
    return {"api-token": api_tok, "db-password": db_pwd}


def _load_current_secrets_from_ram() -> dict[str, str]:
    if TPM_CRED_FILE.is_file():
        dec = subprocess.run(
            ["/usr/bin/systemd-creds", "decrypt", "--name=memory-svc", str(TPM_CRED_FILE), "-"],
            capture_output=True,
            check=True,
            timeout=60,
        ).stdout
        return _validate_secret_values(json.loads(dec.decode("utf-8")))

    api_tok = subprocess.check_output(
        ["incus", "exec", "-T", "memory", "--", "cat", "/run/memory-service/api-token"],
        timeout=15,
    ).decode("utf-8")
    db_pwd = subprocess.check_output(
        ["incus", "exec", "-T", "memory", "--", "cat", "/run/memory-service/db-password"],
        timeout=15,
    ).decode("utf-8")
    return _validate_secret_values({"api-token": api_tok, "db-password": db_pwd})


def _quorum_root_token(p_mod, manager_token: str, shares: list[str]) -> str:
    def api(method: str, path: str, body=None):
        out = p_mod.request(method, "sys/generate-root-token/" + path, body, manager_token)
        return out.get("data", out)

    attempt = api("POST", "attempt", {})
    if attempt.get("required") != 3 or len(set(shares)) != 3:
        raise RuntimeError("Počet obnovovacích podílů nesouhlasí s prahem OpenBao (3).")
    try:
        result = None
        for idx, share in enumerate(shares, 1):
            result = api("POST", "update", {"nonce": attempt["nonce"], "key": share})
            if result["complete"] != (idx == 3):
                raise RuntimeError("OpenBao odmítlo zadané podíly obnovy.")
        encoded = result["encoded_token"]
        encrypted = base64.b64decode(encoded + "=" * (-len(encoded) % 4))
        return bytes(a ^ b for a, b in zip(encrypted, attempt["otp"].encode(), strict=True)).decode()
    except Exception:
        try:
            api("DELETE", "attempt", None)
        except Exception:
            pass
        raise


def main() -> int:
    if os.getuid() != 0:
        raise PermissionError("Vyžadován root.")
    os.umask(0o077)
    bin_dir = "/srv/polarita/infra/openbao-test/bin"
    if bin_dir not in sys.path:
        sys.path.insert(0, bin_dir)
    import pristupy as p  # type: ignore

    if (p.WORK / "uzamceno").exists() or not (p.VAULT / "inicializovano").exists():
        raise RuntimeError("OpenBao trezor není odemčený a inicializovaný.")

    shares = json.load(sys.stdin)
    if not isinstance(shares, list) or len(shares) != 3 or not all(isinstance(s, str) and s.strip() for s in shares):
        raise ValueError("Na stdin se očekává JSON pole přesně 3 obnovovacích podílů.")

    current_secrets = _load_current_secrets_from_ram()

    p.HTTP = p.build_opener(
        p.ProxyHandler({}),
        p.HTTPSHandler(context=ssl.create_default_context(cafile=str(p.WORK / "ca.crt"))),
    )
    manager = p.login(p.recover("bao-sprava"))
    try:
        root_tok = _quorum_root_token(p, manager, [s.strip() for s in shares])
        try:
            p.request("POST", "sys/policies/acl/" + ROLE, {"policy": MEMORY_ACL_POLICY}, root_tok)
            p.request(
                "POST",
                "auth/approle/role/" + ROLE,
                {
                    "token_policies": [ROLE],
                    "token_no_default_policy": True,
                    "token_ttl": "120s",
                    "token_max_ttl": "120s",
                    "secret_id_num_uses": 1,
                    "secret_id_ttl": "120s",
                    "secret_id_bound_cidrs": ["10.239.33.1/32"],
                    "token_bound_cidrs": ["10.239.33.1/32"],
                },
                root_tok,
            )
            cur_sprava_raw = p.request("GET", "sys/policies/acl/" + p.MAINT, token=root_tok)
            cur_policy = (cur_sprava_raw.get("data") or cur_sprava_raw).get("policy") or (
                cur_sprava_raw.get("data") or cur_sprava_raw
            ).get("rules") or ""
            merged_sprava = merge_sprava_policy(cur_policy)
            p.request("POST", "sys/policies/acl/" + p.MAINT, {"policy": merged_sprava}, root_tok)

            for name, kv_path in FILES.items():
                p.request("POST", "test/data/" + kv_path, {"data": {"value": current_secrets[name]}}, root_tok)
        finally:
            try:
                p.request("POST", "auth/token/revoke-self", {}, root_tok)
            except Exception:
                pass
        p.expect_forbidden("GET", "auth/token/lookup-self", root_tok)

        # Ověření čistě pod omezenou AppRole `memory-svc` po revokaci root tokenu
        with p.relace(p.credentials(ROLE, manager)) as mem_tok:
            for name, kv_path in FILES.items():
                got = p.request("GET", "test/data/" + kv_path, token=mem_tok)["data"]["data"]["value"]
                if not hmac.compare_digest(got, current_secrets[name]):
                    raise RuntimeError(f"Hodnota {kv_path} z OpenBao nesouhlasí s běžící hodnotou.")
            p.expect_forbidden("GET", "test/data/banky-cteni", mem_tok)
            p.expect_forbidden("POST", "test/data/" + FILES["api-token"], mem_tok, {"data": {"value": "x"}})
    finally:
        try:
            p.request("POST", "auth/token/revoke-self", {}, manager)
        except Exception:
            pass

    print("OPENBAO_MEMORY_SVC_OK", flush=True)
    return 0


if __name__ == "__main__":
    lock_path = Path("/srv/polarita/infra/openbao-test/.pristupy-lock")
    with lock_path.open("a") as lock_fh:
        fcntl.flock(lock_fh, fcntl.LOCK_EX)
        raise SystemExit(main())
