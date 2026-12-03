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
   - Přesune člověka v Keycloaku ze staré kanceláře do nové (okamžitě odebere stará děděná práva — nulový privilege creep).

3) odchod  (Leaver):
   - Nikdy nemaže účet (zachová auditní stopu), ale nastaví enabled=false v Keycloaku,
     ukončí všechny aktivní relace (logout), odebere spárované WebAuthn/FIDO2 klíče
     a deaktivuje účet v Zulipu.

Spouští se jako root na polarita-hq:
  python3 novy-zamestnanec.py nastup --cislo 1002 --jmeno Jan --prijmeni Novák --kancelar 14-elektro-revize --pobocka CZ-101 --typ EMP
  python3 novy-zamestnanec.py presun --email jan.novak@polarita.cz --kancelar 16-finance-kancelar
  python3 novy-zamestnanec.py odchod --email jan.novak@polarita.cz
"""
from __future__ import annotations

import argparse
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import time
import unicodedata
from urllib.parse import urlencode

REALM = "polarita"
ADMIN_REALM = f"/admin/realms/{REALM}"
IAM_CLIENT = "polarita-iam-sprava"
IAM_CRED_PATH = Path("/etc/polarita/iam-proxy/polarita-iam-sprava.cred")
PROFIL_DB_PATH = Path("/var/lib/polarita-muj-profil/state.db")
PROFIL_SCRIPT = Path("/usr/local/lib/polarita-portal/polarita-muj-profil.py")
PORTAL_ORIGIN = "https://reditelstvi.polarita.cz"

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


def kc_token() -> str:
    sec = subprocess.check_output(
        ["systemd-creds", "decrypt", f"--name={IAM_CLIENT}", str(IAM_CRED_PATH), "-"],
        text=True,
    ).strip()
    conn = HTTPConnection("10.239.32.11", 8080, timeout=60)
    form = urlencode({
        "grant_type": "client_credentials",
        "client_id": IAM_CLIENT,
        "client_secret": sec,
    }).encode("utf-8")
    try:
        conn.request(
            "POST",
            f"/identita/realms/{REALM}/protocol/openid-connect/token",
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


def kc_req(tok: str, method: str, path: str, data=None, ok_codes=(200, 201, 204)):
    conn = HTTPConnection("10.239.32.11", 8080, timeout=60)
    headers = {"Authorization": f"Bearer {tok}"}
    body = None
    if data is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    try:
        conn.request(method, "/identita" + path, body=body, headers=headers)
        res = conn.getresponse()
        raw = res.read()
        if res.status not in ok_codes:
            raise RuntimeError(f"Keycloak {method} {path} -> HTTP {res.status}: {raw.decode('utf-8', 'replace')[:250]}")
        return json.loads(raw) if raw else None
    finally:
        conn.close()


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
    inv_url = f"{PORTAL_ORIGIN}/muj-profil/pozvanka/{tok}"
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


def do_nastup(tok: str, args: argparse.Namespace) -> None:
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

    kc_req(tok, "PUT", f"{ADMIN_REALM}/users/{uid}/groups/{gid}")
    print(f"Keycloak: uživatel zařazen do skupiny {group_path}.")

    # Kmenoví zaměstnanci dostávají automaticky i Zulip účet + kanál své kanceláře
    if args.typ != "SUB":
        wanted_channels = OFFICE_ZULIP_CHANNELS.get(args.kancelar, ["general"])
        role_expr = "UserProfile.ROLE_REALM_OWNER" if args.kancelar == "11-vedeni" else "UserProfile.ROLE_MEMBER"
        py_zulip = (
            "from zerver.models import Realm, Stream, UserProfile; "
            "from zerver.actions.create_user import do_create_user; "
            "from zerver.actions.streams import bulk_add_subscriptions; "
            "r2 = Realm.objects.get(id=2); "
            f"u = UserProfile.objects.filter(delivery_email={email!r}, realm=r2).first(); "
            f"u = u or do_create_user(email={email!r}, password=None, realm=r2, full_name={f'{args.jmeno} {args.prijmeni}'!r}, role={role_expr}, acting_user=None); "
            f"streams = list(Stream.objects.filter(realm=r2, deactivated=False, name__in={wanted_channels!r})); "
            "bulk_add_subscriptions(r2, streams, [u], acting_user=None); "
            "print('ZULIP_OK:', u.id, [s.name for s in streams])"
        )
        subprocess.run(
            ["incus", "exec", "-T", "zulip-test", "--", "runuser", "-u", "zulip", "--",
             "/home/zulip/deployments/current/manage.py", "shell", "-c", py_zulip],
            check=True,
        )
    else:
        print("Zulip: přeskočeno pro externího partnera SUB (nulový přístup do interní firmy).")

    # Automatické zřízení živé SIP klapky v Asterisku + vystavení 48h pozvánky do /muj-profil
    full_name = f"{args.jmeno} {args.prijmeni}"
    mod = load_profil_module()
    if mod is not None:
        mod.ensure_sip_extension(args.cislo, full_name, rotate=False)
        print(f"Asterisk: živá SIP klapka [{args.cislo}] založena a aktivována v PJSIP.")
    print("\n--- Přehled zřízených služeb ---")
    print(f"  Stalwart Mail schránka: {email} (doména polarita.cz)")
    print(f"  Asterisk SIP klapka:    [{args.cislo}] callerid=\"{full_name} <{args.cislo}>\" (přihlášení QR kódem v /muj-profil)")
    print("  SSO aplikace:           připraveno okamžitě přes Keycloak (dle kanceláře/role).")
    issue_invite_and_print(args.cislo, email, full_name, args.typ, group_path)


def do_presun(tok: str, args: argparse.Namespace) -> None:
    users = kc_req(tok, "GET", f"{ADMIN_REALM}/users?{urlencode({'email': args.email, 'exact': 'true'})}")
    if len(users) != 1:
        raise SystemExit(f"Účet {args.email} nenalezen v Keycloaku")
    uid = users[0]["id"]
    new_path = f"/kancelare/{args.kancelar}"
    new_gid = find_group_id(tok, new_path)
    cur_groups = kc_req(tok, "GET", f"{ADMIN_REALM}/users/{uid}/groups")
    for g in cur_groups:
        if g.get("path", "").startswith("/kancelare/") and g["id"] != new_gid:
            kc_req(tok, "DELETE", f"{ADMIN_REALM}/users/{uid}/groups/{g['id']}")
            print(f"Odebrána stará kancelář: {g.get('path')}")
    kc_req(tok, "PUT", f"{ADMIN_REALM}/users/{uid}/groups/{new_gid}")
    kc_req(tok, "POST", f"{ADMIN_REALM}/users/{uid}/logout")
    print(f"PRESUN_OK: {args.email} -> {new_path} (aktivní relace ukončeny pro okamžité přenačtení práv)")


def do_odchod(tok: str, args: argparse.Namespace) -> None:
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
    py_zulip = (
        "from zerver.models import Realm, UserProfile; "
        "from zerver.actions.users import do_deactivate_user; "
        "r2 = Realm.objects.get(id=2); "
        f"u = UserProfile.objects.filter(delivery_email={args.email!r}, realm=r2, is_active=True).first(); "
        "do_deactivate_user(u, acting_user=None) if u else None; "
        "print('ZULIP_DEACTIVATED:', bool(u))"
    )
    subprocess.run(
        ["incus", "exec", "-T", "zulip-test", "--", "runuser", "-u", "zulip", "--",
         "/home/zulip/deployments/current/manage.py", "shell", "-c", py_zulip],
        check=True,
    )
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
    p_mv.add_argument("--kancelar", required=True, choices=sorted(OFFICE_ZULIP_CHANNELS.keys()))

    p_out = sub.add_parser("odchod", help="Bezpečně deaktivovat odcházejícího zaměstnance (Leaver)")
    p_out.add_argument("--email", required=True)

    p_inv = sub.add_parser("pozvanka", help="Vystavit čerstvou 48h nástupní pozvánku (E-mail + SMS) pro existující účet")
    p_inv.add_argument("--email", required=True)

    args = parser.parse_args()
    if os.geteuid() != 0 or socket.gethostname().split(".")[0] != "polarita-hq":
        raise SystemExit("Skript patří spustit jako root na polarita-hq")

    # Keycloak běží na 10.239.32.11:8080 (přímo z hostitele polarita-hq bez nsenter, takže funguje i Incus + Asterisk + SQLite)
    tok = kc_token()
    if args.cmd == "nastup":
        do_nastup(tok, args)
    elif args.cmd == "presun":
        do_presun(tok, args)
    elif args.cmd == "odchod":
        do_odchod(tok, args)
    elif args.cmd == "pozvanka":
        do_pozvanka(tok, args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
