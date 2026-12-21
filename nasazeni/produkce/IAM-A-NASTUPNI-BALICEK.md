# Centrální IAM (Keycloak SSO), Nástupní balíček zaměstnance a provozní vylepšení — Polarita s.r.o.

Tento provozní návod dokumentuje schválenou a nasazenou architekturu jednotného přihlašování (**Keycloak 26**, `realm polarita`), opakovatelného životního cyklu zaměstnanců (**Joiner / Mover / Leaver**), dohledových alertů (**Telegram**) a kapacitního ladění databáze na uzlu `polarita-hq` (stav k **2. prosinci 2026**).

Neobsahuje žádné osobní údaje (`0` PII) ani žádné hodnoty hesel či tokenů (`0` tajemství).

---

## 1. Architektura centrálního přihlašování (`Keycloak`, `realm polarita`)

Architektura dodržuje standardy **NIST SP 800-162** (*ABAC*), **NIST SP 800-207** (*Zero Trust*), **NIST SP 800-63B** (*AAL3 FIDO2/WebAuthn*) a **RFC 7644** (deaktivace účtů místo mazání):

1. **Skupiny (`Groups`) = pracoviště / kancelář (*„Kdo jsi“*):**
   - `/kancelare/11-vedeni` — Útvar 11 (Vedení & Governance, dědí `statutar`, `kmenovy`, `realm-admin` a správcovské role všech aplikací vč. `Paperclip`, `Decisions`, `Traccar`, `Chatwoot`)
   - `/kancelare/12-marketing` — Oddělení 12 (`Zulip`, `Vault` čtení, `Vikunja`, `Umami`)
   - `/kancelare/13-eshop-obchod` — Oddělení 13 (`Zulip`, `Vikunja`, `Chatwoot`)
   - `/kancelare/14-elektro-revize` — Oddělení 14 (`Zulip`, `Vault` čtení, `Paperless`, `Vikunja`, `Moodle`, `Traccar`)
   - `/kancelare/15-pravo-normy` — Oddělení 15 (`Zulip`, `Vault` zápis, `Paperless`)
   - `/kancelare/16-finance-kancelar` — Oddělení 16 (`Zulip`, `Paperless`, `Vikunja`, `Chatwoot`)
   - `/kancelare/17-it-secops` — Oddělení 17 (`Zulip`, `Vault` zápis, `Gitea` admin)
   - `/kancelare/18-lide-teren` — Oddělení 18 (`Zulip`, `Vikunja`, `Moodle`, `Traccar`)
   - `/partneri/sub-externi` — Externí partneři `Certified Partner SUB` (jen `Moodle` + externí portál, nulový přístup do interní firmy)
2. **Klientské role (`Client Roles`) = oprávnění v aplikacích (*„Co smíš dělat“*):**
   - Přiřazují se výhradně **skupinám kanceláří**, nikdy jednotlivcům (eliminuje kumulaci práv při přesunu mezi kancelářemi).
   - Každý klient má vypnutý zastaralý přepínač `fullScopeAllowed` a používá jen minimální potřebné scope.
3. **ABAC atributy uživatele (Client Scope `polarita-org`):**
   - `employee_id` (`1001`–`9999`) — osobní číslo a zároveň vnitřní telefonní klapka `SIP`
   - `branch_id` (`CZ-101`, později `CZ-103`, `SK-201`…) — pobočka bez nutnosti duplikovat skupiny
   - `employment_type` (`STAT` | `EMP` | `BRI` | `SUB`)

### Opakovatelné nasazení / oprava IAM konfigurace
Zdrojový skript: `nasazeni/produkce/nastav-iam-keycloak.py` (nasazen na `polarita-hq:/srv/polarita/infra/produkce/nastav-iam-keycloak.py`).
Používá vyhrazeného servisního klienta `polarita-iam-sprava` (omezeného výhradně na `realm polarita`, ověřený `HTTP 403` vůči `master`, tajemství šifrováno přes `systemd-creds` v `/etc/polarita/iam-proxy/polarita-iam-sprava.cred`):

```bash
python3 /srv/polarita/infra/produkce/nastav-iam-keycloak.py \
  --jednatel-email <email-jednatele@polarita.cz>
```

---

## 2. Napojení aplikací na Keycloak SSO a RBAC brány

| Aplikace | Port (Tailscale) | Způsob napojení | Omezení přístupu |
| :--- | :---: | :--- | :--- |
| **Ředitelství jednatele** | `firma.polarita.cz` / `:443` | `oauth2-proxy` + Keycloak (`reditelstvi-jednatel`) | Jednatel `STAT-1001` (YubiKey) |
| **Zulip** | `:8444` | Nativní OIDC (`zulip`) | Kmenoví zaměstnanci (`email_verified=true`) |
| **Paperclip (`ai` & FinOps)** | `:8445` | `Caddy forward_auth` (`polarita-paperclip-oidc.service`, `10.239.31.1:18445`) + bezheslový SSO most `polarita-paperclip-sso.service` (`nasazeni/produkce/paperclip-sso-bridge.mjs`, port `3101`, Better Auth signed cookie) | Výhradně role `oauth2-proxy-paperclip:paperclip-board` (`/kancelare/11-vedeni`); automatické přihlášení existujících aktivních účtů z Keycloaku bez druhého hesla (`archived` / neznámé účty `403`) |
| **Vault (`SilverBullet`)** | `:8446` | `polarita-silverbullet-oidc.service` (`keycloak-oidc`, `--session-cookie-minimal`, role `vault-read` / `vault-write` bez statického seznamu e-mailů) | Kanceláře `11, 12, 14, 15, 16, 17` |
| **Vikunja** | `:8447` | Nativní OIDC (`vikunja`, JIT) | Kmenoví zaměstnanci |
| **Paperless-ngx** | `:8448` | Nativní OIDC (`paperless`) | Kanceláře `11, 14, 15, 16` |
| **Umami** | `:8449` | `Caddy forward_auth` (`polarita-umami-oidc.service`, `10.239.31.1:18456`, `--session-cookie-minimal`) + bezheslový SSO most `polarita-umami-sso.service` (`nasazeni/produkce/umami-sso-bridge.py`, port `18459`, nativní `/sso?token=...`) | Výhradně role `umami:umami-viewer` (`/kancelare/11, 12`); automatické založení účtu a přihlášení bez hesla (`11-vedeni` → `admin`, `12` → `view-only`) |
| **E-shop (`MedusaJS`)** | `:8450` | `Caddy forward_auth` (`polarita-medusa-oidc.service`, `10.239.31.1:18457`, `--session-cookie-minimal`, `/obchod/*` a `/store/*` veřejné pro zákazníky) + bezheslový SSO most `polarita-medusa-sso.service` (`nasazeni/produkce/medusa-sso-bridge.py`, port `18458`, `POST /auth/session`) | Výhradně role `oauth2-proxy-medusa:medusa-admin` (`/kancelare/11, 13`); automatické přihlášení do `/app/` přes `pol_medusa_sid` bez lokálního hesla |
| **Akademie (`Moodle`)** | `:8451` | Nativní OAuth2 (`moodle`, `alloweddomains=polarita.cz`, `requireconfirmation=0`) | Všichni vč. `sub-externi` (`11-vedeni` → správce akademie) |
| **Chatwoot CE** | `:8453` | `Caddy forward_auth` (`polarita-chatwoot-oidc.service`, `--session-cookie-minimal`, výjimka `/webhooks`, `ENABLE_ACCOUNT_SIGNUP=false`) + bezheslový SSO most `polarita-chatwoot-sso.service` (`nasazeni/produkce/chatwoot-sso-bridge.py`, Platform API `generate_sso_link`) | Výhradně role `oauth2-proxy-chatwoot:chatwoot-agent` (`/kancelare/11, 13, 16`); 1-klik automatické založení účtu a přihlášení bez hesla (`11-vedeni` → `administrator`, `13/16` → `agent`) |
| **Traccar (GPS)** | `:8454` | Nativní OpenID Connect (`traccar`, `openid.force=true`, `registration.readonly=true`, mapper `traccar-roles-as-groups`) | `openid.allowGroup=traccar-user`, `openid.adminGroup=traccar-admin` (`/kancelare/11, 14, 18`) |
| **Firemní Git (`Gitea`)** | `/git/` | Nativní OIDC (`gitea`) | Kanceláře `11, 17` |
| **Vaultwarden** | `/hesla/` | Záměrná *zero-knowledge* výjimka (`SIGNUPS_ALLOWED=false`, `INVITATIONS_ALLOWED=false`) | Jen pozvaní správci |

- **Úvodní rozcestník (`nasazeni/test/portal.go`):** doplněny přímé odkazy na **Chatwoot CE** (`/usr/local/share/polarita-chatwoot-url`), **Traccar** (`/usr/local/share/polarita-traccar-url`), **Správu uživatelů a kanceláří (Keycloak Admin)** (`/identita/admin/polarita/console/` — výhradně pro `realm polarita`, `master` zůstává na `404`) a odkaz **Decisions** přesměrován na celou frontu schvalování (`/POL/approvals`).

---

## 3. Standardní „Nástupní balíček zaměstnance“ (`Joiner / Mover / Leaver`)

Zdrojový skript: `nasazeni/produkce/novy-zamestnanec.py` (nasazen na `polarita-hq:/srv/polarita/infra/produkce/novy-zamestnanec.py`).

### Nástup nového zaměstnance (`nastup`)
Jedním příkazem vytvoří:
1. kanonický firemní e-mail `jmeno.prijmeni@polarita.cz` (bez diakritiky) a vnitřní telefonní klapku `SIP` shodnou s 4místným osobním číslem (`1001`–`9999`),
2. 1 centrální účet v Keycloaku s povinnou registrací hardwarového klíče (`webauthn-register`), zařazením do skupiny pracoviště a ABAC atributy (`employee_id`, `branch_id`, `employment_type`),
3. u kmenových pracovníků (`EMP`/`BRI`/`STAT`) účet v Zulipu (`Ředitelství Polarity`) + automatické členství v kanálu jejich kanceláře a `#general`,
4. podklad pro založení e-mailové schránky (`Stalwart Mail`) a klapky (`Asterisk PJSIP`).

```bash
# Zkušební náhled bez změn:
python3 /srv/polarita/infra/produkce/novy-zamestnanec.py nastup \
  --cislo 1002 --jmeno Jan --prijmeni Novák \
  --kancelar 14-elektro-revize --pobocka CZ-101 --typ EMP --dry-run

# Ostré založení:
python3 /srv/polarita/infra/produkce/novy-zamestnanec.py nastup \
  --cislo 1002 --jmeno Jan --prijmeni Novák \
  --kancelar 14-elektro-revize --pobocka CZ-101 --typ EMP
```

### Přesun mezi kancelářemi (`presun`)
Odebere starou skupinu `/kancelare/...`, přidá novou a ukončí aktivní relace, aby stará oprávnění okamžitě zanikla:
```bash
python3 /srv/polarita/infra/produkce/novy-zamestnanec.py presun \
  --email jan.novak@polarita.cz --kancelar 16-finance-kancelar
```

### Odchod zaměstnance (`odchod`)
Podle **RFC 7644** a **NIST SP 800-63B AAL3** nikdy nemaže záznam (zachovává auditní stopu), ale v jednom kroku:
- deaktivuje účet v Keycloaku (`enabled=false`),
- ukončí všechny aktivní relace (`logout`),
- odebere spárované WebAuthn/FIDO2 klíče a hesla,
- deaktivuje účet v Zulipu.
```bash
python3 /srv/polarita/infra/produkce/novy-zamestnanec.py odchod \
  --email jan.novak@polarita.cz
```

---

## 4. Provozní vylepšení nasazená a ověřená 2. 12. 2026

1. **Živé dohledové alerty `Checkmk` → Telegram:**
   - Zdrojový skript: `nasazeni/produkce/telegram_odesli.py` (nasazen v `/usr/local/lib/polarita-dohled/telegram_odesli.py`).
   - Jednotky: `polarita-telegram-alert.socket` (`/srv/polarita/data/checkmk/test/.telegram-alert.sock`) + `polarita-telegram-alert@.service` (`DynamicUser=yes`, `LoadCredentialEncrypted=telegram-alert:/etc/polarita/telegram-alert/telegram-alert.cred`, `SO_PEERCRED` kontrola UID `polarita` v `checkmk-test` a `root`, 3× automatický retry).
   - Hostitelský příkaz pro manuální testy a `OnFailure` hooky: `/usr/local/bin/polarita-telegram-posli <sluzba> <CRITICAL|OK|INFO> <PROBLEM|RECOVERY|TEST> [detail]`.
2. **Kapacita databázových spojení po nasazení kompletního stacku:**
   - `postgres-test` (`/etc/polarita-postgres/postgresql.conf`): navýšeno `max_connections` ze `48` na **`96`**.
   - `traccar-test` (`/srv/polarita/infra/traccar-test/conf/start.sh`): omezen HikariCP pool `database.maxPoolSize = 5` (místo výchozích 20 nečinných spojení).
3. **Izolace cookies a prevence `HTTP 431` na sdíleném tailnet hostiteli:**
   - Všech 5 OIDC bran na sdíleném tailnet hostiteli (`polarita-paperclip-oidc`, `polarita-chatwoot-oidc`, `polarita-umami-oidc`, `polarita-medusa-oidc` a `polarita-silverbullet-oidc` v `silverbullet-test`) přepnuto na `--session-cookie-minimal=true --cookie-refresh=0 --cookie-expire=8h` (každá relace zabere jedinou ~450 B cookie místo dělených 4+ KB tokenů) a doplněna výjimka `--skip-auth-route` pro `/favicon*`, `/manifest.json` a `/robots.txt` (aby paralelní požadavky prohlížeče bez cookies nenarušovaly relace při otevření více panelů najednou).
   - V `Caddyfile` (`/srv/polarita/infra/hrana/conf/Caddyfile`) zavedena přísná izolace cookies po aplikacích přes regex odmazávání cizích cookies (nikdy negeneruje prázdné `cookie=` hlavičky; `Traccar` dostává výhradně `JSESSIONID`, ostatní aplikace nedostávají cizí `__Secure-pol-*` cookies) — ověřeno souběžným testem 12 paralelních panelů (12/12 OK, 0× `431`).
4. **Oprava českého jazykového balíčku a výkonu Akademie (`Moodle :8451`):**
   - `akademie-test` (`/var/lib/polarita-akademie/<schema>/lang/cs` a `nasazeni/test/akademie/databaze.sh`): symlink na jazykový balíček `cs` nahrazen reálným adresářem vlastněným `www-data` — Moodle `DirectoryIterator::isDir()` symlink přeskakoval, takže `clean_param('cs', PARAM_LANG)` vracel prázdný řetězec a AJAX požadavky na nástěnce padaly chybou `invalidparameter`.
   - `akademie-test` (`/etc/php/8.4/fpm/pool.d/zz-akademie.conf` a `nasazeni/test/akademie/web.sh`): navýšeno `pm.max_children` ze `2` na **`4`** pro plynulé paralelní načítání nástěnky.
5. **Živé napojení všech 20 `ai` agentů na všech 10 firemních aplikací (`polarita-agent-brana`):**
   - Zdrojové skripty: `nasazeni/produkce/polarita-agent-brana.py` (hostitelská služba `polarita-agent-brana.service` na Unix socketu `/run/pol-agent-brana/brana.sock`), `nasazeni/produkce/polarita-brana-mcp.py` (`local_stdio` MCP most v `paperclip-test:/usr/local/bin/polarita-brana-mcp`) a `nasazeni/produkce/zapni-ai-oddeleni.py` (registrace všech 10 MCP nástrojů do Paperclipu a aktivace všech 20 `ai` agentů).
   - **Zero Trust & RBAC matice kanceláří:** kontejner `paperclip-test` zůstává síťově izolovaný (`paperclip.nft`), nemá žádná hesla ani přímý přístup do aplikací. Všech 10 aplikací (`moodle`, `zulip`, `vikunja`, `vault`, `paperless`, `traccar`, `chatwoot`, `medusa`, `umami`, `gitea`) je dosaženo výhradně přes hostitelské loopback proxy (`127.0.0.1:18461`–`18467`, `10.239.31.1:18449`–`18450`, read-only `/srv/polarita/vault`) se zašifrovaným balíčkem tajemství `/etc/polarita/agent-brana/brana-creds.cred` (`systemd-creds`).
   - **Tvrdé bezpečnostní limity vynucované kódem brány:** každá kancelář (`11`–`18`) vidí a smí volat jen své aplikace; `Zulip` píše pod vlastní identitou bota daného agenta (`3101`–`3801`) jen do kanálu své kanceláře a `#general`; `Paperless` zakazuje mazání; `Chatwoot` vynucuje `private=true` (pouze interní poznámky); `Moodle`, `Vault`, `Traccar`, `MedusaJS` a `Umami` jsou `read-only`; `Gitea` nepovoluje merge do `main`. Každé volání se zapisuje do neměnného auditního logu `/var/lib/polarita-agent-brana/audit.jsonl`.
   - **Nefalšovatelná identita volajícího a napojení na Gemini CLI i Tool Gateway:** v Paperclip Tool Gateway jsou registrovány všech 10 aplikací (`polarita.brana.<app>.v1`) s ověřováním aktivního volajícího agenta v `db_paperclip.tool_invocations` přes dedikovanou read-only PostgreSQL roli `brana_ro` (`hostssl`, `scram-sha-256`, `FAIL_CLOSED` bez fallbacku). Pro běžící Gemini CLI agenty (`engine: cli`) je v `/var/lib/paperclip/.gemini/settings.json` připojen jednotný MCP server `polarita` (`polarita-brana-mcp --all`), který každé kanceláři dynamicky vystaví výhradně její povolené nástroje.
   - **Ostrý provoz (`LIVE`) všech 20 `ai` agentů ověřen end-to-end:** všech 20 `ai` agentů (`3101`–`3801`) bylo přepnuto do ostrého režimu `LIVE` (`metadata.mode=LIVE`, `POLARITA_MODE=LIVE`, aktualizovaný hlavičkový blok v `AGENTS.md`, `0` pozastavených). Živý test na úkolu `POL-197` (`3801 Šárka Benešová`) prošel 100 % end-to-end: agentka samostatně načetla kurzy z `Moodle` (`list_courses`), pod svou identitou odeslala provozní hlášení do `Zulipu` `#18-hr-a-teren` (téma `provoz`) a uzavřela úkol se stavem `done`, přičemž každé volání bylo zaznamenáno v `/var/lib/polarita-agent-brana/audit.jsonl`.
6. **Centrální registr pravidelných hlídek (`Paperclip Routines`) a jediný správce evidence (`3705 Viktor Šimek`):**
   - Podle AgentOps / FinOps standardu zůstávají slepé timery `heartbeat.enabled = false` u všech 20 agentů (žádné prázdné pálení tokenů); všechny pravidelné kontroly běží jako verzované **`Paperclip Routines`** v pásmu `Europe/Prague` (`concurrencyPolicy = coalesce_if_active`, `catchUpPolicy = skip_missed`).
   - Jediným centrálním správcem evidence všech rutin je **Oddělení 17 — `3705 Viktor Šimek` (`ai-provoz`)**, kterému (a `3101`) byl do `polarita-agent-brana` přidán živý read-only MCP nástroj **`rutiny`** (`list_routines`, `list_recent_runs`, `audit_overview` nad `db_paperclip` přes read-only roli `brana_ro`). Ostatní agenti (vč. `3701`–`3704`) dostávají `FORBIDDEN`.
   - Jmenovitým rozšířením `AGENT_EXTRA_APPS` získal `3404 Martin Pokorný` (`skolitel`) read-only přístup k `Moodle` (bez rozšíření na zbytek oddělení `14`).
   - Zavedena 1. vlna **7 aktivních rutin (8 cron spouštěčů)** pokrývající `3801` (`06:40`), `3705` (`06:50` denní audit registru + pátek `15:00` týdenní audit), `3602` (`07:00` ranní Denní přehled s převzetím 1řádkového stavu od `3705`), `3404` (`08:00` Moodle), `3301` (`08:30` a `15:00` MedusaJS + Chatwoot) a `3201` (pondělí `08:30` Umami). Podrobný registr je uložen v `nasazeni/produkce/REGISTR-PRAVIDELNYCH-HLIDEK.md` a zrcadlen ve Vaultu (`00-Meta/registr-pravidelnych-hlidek.md`).
7. **Telefonní ústředna `Asterisk 22` (`PJSIP`) v ostrém interním provozu (za Tailscale VPN):**
   - Zdrojový skript: `nasazeni/produkce/zapni-asterisk.py`, dokumentace: `nasazeni/produkce/TELEFONNI-USTREDNA-ASTERISK.md` (zrcadlena ve Vaultu `07-IT-a-Architektura/telefonni-ustredna-asterisk.md`).
   - Kontejner `asterisk-test` převeden do trvalého ostrého provozu (`10.239.32.28` v `app_internal`, `boot.autostart=true`, `limits.memory=512MiB`, `limits.processes=512`, `TasksMax=256`, minimalizovaný `modules.conf` s `autoload=no` bez `chan_sip`).
   - Zpřístupněno **výhradně přes Tailscale VPN** (`ts-reditelstvi` `100.111.119.111` / `firma.polarita.cz`, `tcp/udp 5060` + `udp 10000-10040`, `0` veřejných SIP/RTP portů) v `/etc/polarita/reditelstvi-vpn.nft` a `/etc/polarita/zones.nft`.
   - Aktivní ostré linky: **`1000`** (hlavní recepce — stereo `MixMonitor`, zvoní 20 s na `1001` → schránka `3602`), **`1001`** (Václav Šercl, max 5 zařízení Linphone), **`3602`** (přímý záznamník/diktát recepce), **`9000`** (Echo test RTP), **`9001`** (poslech hlasové schránky `1000`). Tajemství jsou šifrována v `/etc/polarita/asterisk/sip-creds.cred` (`systemd-creds`). Ověřeno živě autentizovaným SIP Digest `REGISTER` (`200 OK`) i `TCP/5060` přes Tailscale VPN.
8. **Univerzální osobní nástupní a samoobslužný portál zaměstnanců a partnerů (`https://firma.polarita.cz/`):**
   - Zdrojové skripty: `nasazeni/produkce/polarita-muj-profil.py` (`polarita-muj-profil.service`, `127.0.0.1:18203`, pure-Python + vestavěný QR SVG generátor bez externích CDN), `nasazeni/produkce/nasad-muj-profil.py` (založení OIDC klienta `polarita-muj-profil`, nasazení `polarita-profil-oidc.service` na `127.0.0.1:18202` a routy v HAProxy `/etc/polarita/reditelstvi-tls.cfg`) a rozšířený `nasazeni/produkce/novy-zamestnanec.py`.
   - **Striktní oddělení od portálu jednatele:** `/prehled` a `/decisions` zůstávají chráněny výhradně pro `STAT-1001` (`__Host-polarita-jednatel`); `/muj-profil` má vlastní OIDC bránu (`__Host-polarita-profil`, PKCE S256) pro všechny aktivní zaměstnance (`STAT`/`EMP`/`BRI`) i partnery (`SUB`), přičemž každý uživatel vidí výhradně svou kartu načtenou v reálném čase z Keycloaku a jen aplikace své kanceláře/role (`SUB` vidí pouze `Moodle` a telefon).
   - **Jednorázové QR nastavení telefonu (`Linphone Remote Provisioning`):** po 1-klik potvrzení seznámení s nahráváním firemních hovorů vygeneruje `/muj-profil` 256bitový token platný `5 minut` jako QR kód (`https://firma.polarita.cz//telefon/provision/<token>.xml`). Po prvním stažení XML se token okamžitě spálí (*burn-after-read* — 2. pokus = `410 Gone`). K dispozici je také 1-klik otočení SIP hesla při ztrátě telefonu s okamžitým `pjsip reload` v Asterisku.
   - **Nástupní pozvánky E-mail + SMS a webové přijetí/odchod (jen vedení):** vedení (`STAT-1001` / `/kancelare/11-vedeni`) může přímo z webového formuláře na `/muj-profil` (s automatickým předvyplněním dalšího volného osobního čísla `1002+` a ochranou proti deaktivaci `1001`) nebo přes CLI `novy-zamestnanec.py nastup` / `pozvanka` / `odchod` jedním klikem přijmout nového zaměstnance či partnera (`Keycloak` + `Zulip` + `Asterisk SIP` + 48h E-mail/SMS pozvánka), znovu vystavit pozvánku nebo bezpečně deaktivovat odcházející osobu. Ověřeno živě 6/6 HTTPS E2E + 3/3 RBAC testy.

---

## 5. Kognitivní paměť (`memory`) a bezpečnost hlasového přístupu (prosinec 2026)

1. **Izolovaný kontejner `memory` (`10.239.32.30`) a MCP napojení:** Kognitivní databáze `db_memory` (epizody a bi-temporální fakta) běží odděleně v kontejneru `memory` za `memory-service.service` (`:8710`) se správou tajemství přes `memory_openbao.py --require-openbao` výhradně z nativní OpenBao AppRole `memory-svc` (`test/data/memory/{api-token,db-password}`) do `tmpfs` `/run` (dočasná TPM2 záloha z `/etc` odstraněna). Všech 20 agentů přistupuje ke své kancelářské paměti přes `polarita-agent-brana` (`app="memory"`), s tvrdým RBAC vynucením na bráně i v DB vrstvě a zákazem zápisu `TRUST_UNTRUSTED` do sémantických faktů (`HTTP 403`).
2. **Autoritativní ověření jednatele na lince `3101`/`3602`:** Přístup k provoznímu přehledu (`/executive-activity`) a aktivaci odchozích zpětných volání (`/voice-case` → `polarita_vlna34.voice_callbacks` → `[polarita-agent-callback]`) vynucuje `polarita_voice_hub.py` proti registrované roli `STAT` v Keycloaku a `prijemci.json`.
3. **Fail-closed portál `/hovory` a oprava `E2BIG` / `polarita-fect3d`:** `/hovory` zamítá prázdný profil či chybějící skupiny, `live-calls.jsonl` používá práva `0640`, `polarita-fect3d-daemon.py` čte airgap soubory z `/var/spool/voice-in` a Paperclip Gemini CLI adaptér omezuje velikost argumentů proti `spawn E2BIG`. Detailní popis je v [SDILENA-PAMET-A-HLASOVY-TOK-2026.md](../../docs/SDILENA-PAMET-A-HLASOVY-TOK-2026.md).
