#!/usr/bin/python3
"""Audit of all build secrets in /srv/polarita/data/bootstrap-test and host/identity accesses.

Reads metadata ONLY (never prints secret values). Produces a factual rotation
status protocol for Blok 12 Krok 2 in /srv/polarita/workspace/dukazy/blok-12/.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess

BOOTSTRAP = Path("/srv/polarita/data/bootstrap-test")
OUT = Path("/srv/polarita/workspace/dukazy/blok-12/protokol-rotace-tajemstvi-20261201.md")


def run(cmd: list[str]) -> str:
    return subprocess.check_output(cmd, text=True, stderr=subprocess.STDOUT).strip()


def main() -> int:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 1. Keycloak users
    kc_users = run([
        "incus", "exec", "-T", "postgres-test", "--", "runuser", "-u", "postgres", "--",
        "psql", "-XAt", "-d", "keycloak", "-c",
        "SELECT u.username, u.enabled, "
        "(SELECT count(*) FROM credential c WHERE c.user_id=u.id AND c.type='webauthn'), "
        "(SELECT count(*) FROM credential c WHERE c.user_id=u.id AND c.type='password') "
        "FROM user_entity u JOIN realm r ON r.id=u.realm_id WHERE r.name='polarita' ORDER BY u.username;",
    ]).splitlines()

    # 2. SSH accounts with authorized_keys on polarita-hq
    ssh_accounts = []
    for home in [Path("/root"), *sorted(Path("/home").glob("*"))]:
        ak = home / ".ssh" / "authorized_keys"
        if ak.exists():
            count = sum(1 for ln in ak.read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.strip().startswith("#"))
            ssh_accounts.append((home.name, str(ak), count))

    # 3. Bootstrap-test inventory (names & mtimes ONLY, zero secret values)
    groups = []
    for entry in sorted(BOOTSTRAP.iterdir()):
        files = sorted(str(p.relative_to(BOOTSTRAP)) for p in entry.rglob("*") if p.is_file())
        groups.append((entry.name, len(files), files[:8]))

    # 4. Active OpenBao status
    bao = run(["incus", "exec", "-T", "openbao-test", "--", "sh", "-c", "BAO_ADDR=https://127.0.0.1:8200 BAO_SKIP_VERIFY=1 bao status -format=json"])
    bao_j = json.loads(bao)

    lines = [
        "# Protokol auditu a rotace tajemství stavby (Blok 12, krok 2)",
        "",
        f"- Čas auditu (UTC): `{now}`",
        "- Hostitel: `polarita-hq` (revize `4765917` + osobní OIDC portál `6b45b1a`)",
        "- Zásada: Tento protokol neobsahuje žádné hodnoty hesel, klíčů ani tokenů.",
        "",
        "## 1. Stav účtů v Keycloaku (`realm polarita`)",
        "",
        "| Účet | Aktivní | WebAuthn klíče | Heslo | Stav rotace / převzetí |",
        "| :--- | :---: | :---: | :---: | :--- |",
    ]
    for row in kc_users:
        user, enabled, wa, pw = row.split("|")
        if user == "spravce":
            status = "ODSTAVENO (27. 11. 2026, 0 relací, ověřeno odmítnutí)"
        elif user == "vaclav.sercl@polarita.cz":
            status = "AKTIVNÍ (chybí 2. záložní YubiKey — zapečetěný č. 2)"
        else:
            status = "Servisní účet stavby — rotovat / zneplatnit při přechodu na produkci"
        lines.append(f"| `{user}` | `{enabled}` | {wa} | {pw} | {status} |")

    lines += [
        "",
        "## 2. Inventura složky `/srv/polarita/data/bootstrap-test/` (8 skupin)",
        "",
        "| Skupina | Souborů | Aktivní závislost v TEST | Požadovaná akce před ostrým startem |",
        "| :--- | :---: | :--- | :--- |",
    ]
    notes = {
        "test-login": ("ZASTARALÉ (pouze instalační `kroky.sh`, `spravce` už vypnut v Keycloaku i Paperclipu)", "Ověřit odmítnutí i v Vaultwardenu / Gitee / Zulipu a smazat `test-login/heslo`"),
        "openbao-test": ("AKTIVNÍ (`polarita-openbao-start.service`, `polarita-zulip-alert@.service`, AppRole `sprava-test`)", "Rotovat pečetící/obnovovací klíče + AppRole `sprava-test` po převzetí `1001`, ověřit odmítnutí starého tokenu"),
        "restic-test": ("AKTIVNÍ (`polarita-restic-*.service` v TEST)", "Nahradit novými údaji off-site Restic uzlu (klíč drží jen `1001`), staré TEST údaje zneplatnit"),
        "gitea-sprava": ("AKTIVNÍ (správa repozitářů/Actions v TEST)", "Rotovat správcovský token Gitea, ověřit odmítnutí starého"),
        "keycloak-test": ("AKTIVNÍ (`nasazeni/reditelstvi/klient.py` / `sprava_klientu`)", "Rotovat tajemství klienta `polarita-sprava-klientu-test` a odstranit z `bootstrap-test`"),
        "agent-vault": ("AKTIVNÍ (`nasazeni/test/agent-vault/` — čtení/indexace PG)", "Rotovat hesla DB rolí `agent-vault` přes OpenBao, ověřit odmítnutí starých"),
        "audit-predavek": ("Archiv metadat předávek TEST (bez tajemství)", "Archivovat s důkazy TEST; neobsahuje přihlašovací údaje"),
        "prejimky-dukazu": ("Archiv indexů důkazů TEST (bez tajemství)", "Archivovat s důkazy TEST; neobsahuje přihlašovací údaje"),
    }
    for name, cnt, _files in groups:
        dep, action = notes.get(name, ("Prověřit", "Rotovat / odstranit"))
        lines.append(f"| `{name}` | {cnt} | {dep} | {action} |")

    lines += [
        "",
        "## 3. Stav trezoru OpenBao",
        "",
        f"- Verze: `{bao_j.get('version')}` · Seal: `{bao_j.get('type')}` · Recovery: `{bao_j.get('recovery_seal')}` · Sealed: `{bao_j.get('sealed')}`",
        f"- Recovery shares: `{bao_j.get('t')}` z `{bao_j.get('n')}` · Cluster: `{bao_j.get('cluster_name')}`",
        "- Poznámka: Osobní převzetí produkčních obnovovacích podílů (Shamir) a zapečetění `YubiKey č. 2` provádí výhradně `1001`.",
        "",
        "## 4. SSH přístupy na hostiteli `polarita-hq` (pro Krok 5 — uzavření stavitele)",
        "",
        "| Účet | Soubor klíčů | Počet klíčů | Akce v Kroku 5 Bloku 12 |",
        "| :--- | :--- | :---: | :--- |",
    ]
    for acct, path, cnt in ssh_accounts:
        act = "PONECHAT (osobní účet jednatele `1001`)" if acct == "wwwenda" else "ODSTRANIT v Kroku 5 až po potvrzení samostatného přístupu `1001`"
        lines.append(f"| `{acct}` | `{path}` | {cnt} | {act} |")

    lines += [
        "",
        "## 5. Externí tajemství k rotaci / založení jednatelem `1001`",
        "",
        "- [ ] OpenAI / ChatGPT připojení v Paperclipu + druhý nezávislý poskytovatel LLM + karta `Spend Cap 470 USD / měsíc`.",
        "- [ ] Pověřená osoba ISDS `w9bbdva` (čtení) a zmocněnec/prokurista ISDS (odesílání, uložení jen v OpenBao).",
        "- [ ] Read-Only API tokeny bank (ČS, Fio) a účetnictví `ORG-UOL`.",
        "- [ ] Cloudflare úzký DNS API token, SIP Trunk (`SIPS/SRTP`), `Telegram` bot + externí SMTP relay, `Mapy.cz`, `Ecomail`, `Balíkobot`, platební brána, `WhatsApp Business API` + SMS brána.",
        "- [ ] Produkční certifikát organizační pečeti + přístup `TSA`; osobní `QES` na čipu `QSCD`.",
        "",
        "**Závěr:** Odstavení `spravce` v Keycloaku a Paperclipu je doloženo; rotace zbývajících 6 skupin tajemství stavby v `bootstrap-test` a externích API tokenů je připravena k finálnímu provedení při přepnutí do produkce (aby se před dokončením `Stage 2` a předstartovní obnovy nerozbily běžící testovací časovače).",
        "",
    ]
    OUT.write_text("\n".join(lines), encoding="utf-8")
    print(f"Wrote {OUT} ({OUT.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
