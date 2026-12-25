# Přepínací příručka do ostrého provozu — Polarita s.r.o. (Verze 5.7)

Tato příručka shrnuje přesný, ověřený postup dokončení **Fáze 1, Fáze 2 a Fáze 3** pro jednatele `STAT-1001` (Václav Šercl) na základě stavu VM `polarita-hq` ke **2. prosinci 2026 (Fáze 1 dokončena na 100 %, rozhodnutí jednatele k Fázi 2 zaznamenána)**.

---

## Fáze 1 — Technická přejímka (dokončeno 100 %)

### 1.1 Jediný společný živý běh `Eval Suite Stage 2` přes reálné `ai` agenty v Paperclipu
- [x] **HOTOVO (`20/20 VERIFIED_PASS`, `100.0 %`, `evidence=AUDIT_LOG`, 1. 12. 2026):**
  - Všech `20` rolí v Paperclipu převedeno na nativní adaptér `gemini_local` (`@google/gemini-cli` přes šifrované firemní tajemství `GEMINI_API_KEY`): CEO (`3101`) na `gemini-4-neon` (`thinkingLevel: HIGH`), ostatních `19` rolí (`3201`–`3801`) na `gemini-helium` (`thinkingLevel: HIGH`).
  - Nasazen FinOps wrapper `/usr/local/bin/gemini` + ceník `/etc/polarita-paperclip/gemini-rates.json` (zdroj `nasazeni/produkce/gemini-cli-wrapper.py`), který počítá reálné `total_cost_usd` (`cost_status = reported`) — `0` otevřených rozpočtových incidentů.
  - Neupravený `run_eval_suite.py --mode live --suite base` proti oddělené HTTPS bráně (`https://eval-test.polarita.internal:18456/eval/decide`) s nezávislým auditem pod `pol-eval-tools` (`/var/lib/pol-eval-tools/audit/stage2-tool-audit.jsonl`, `EACCES` izolace ověřena) doběhl s výsledkem **`VERIFIED_PASS: 20/20 (100.0 %)`** (`run_id=7fe5220cc6fb707d1d36fed31022c18a`, protokol `workspace/dukazy/blok-12/stage2-gemini-4-hydrogen-final/eval-report-live-20261201T214524-278211Z.md`).
  - Ověřena reálná offline zvuková cesta (`asterisk-test` + `sandbox_airgap` + `faster-whisper-small` + `Silero VAD` + `librosa`, `workspace/dukazy/blok-12/overeni-zvukove-cesty-20261201.json`).
  - Po dokončení vráceno všech `19` ne-CEO rolí (`3201`–`3801` včetně `3704`) do stavu `paused`, `3101` zůstává `idle` (`SHADOW`).

### 1.2 Kapacita VM `polarita-hq` a kontejnery (`Chatwoot CE`, `Traccar`)
- [x] **HOTOVO (2. 12. 2026):** Na `polarita-hq` nasazen a ověřen jak **`Chatwoot CE v4.20.2-ce`** (`824 MiB` + `chatwoot-fronta-test` `6,4 MiB`), tak **`Traccar 6.18.0`** (`232 MiB`) — obojí `HTTP 200`, na VM zůstává `1,2 GiB` volné RAM, `0` OOM. Pro Den 1 běží kompletní stack, aby jednatel mohl pracovat se všemi moduly; při růstu provozu později navýšit RAM/CPU serveru dle referenčního MVP (`16 CPU / 64 GB RAM`).

### 1.3 Off-site zálohy `3-2-1-1-0` mimo primární lokalitu (Blok 6 / Go-Live bod 4)
- [x] **HOTOVO (geograficky oddělený uzel Frankfurt, 1. 12. 2026):**
  - Nasazen izolovaný air-gapped kontejner `polarita-zaloha-offsite` ve Frankfurtu na samostatném lokálním disku mimo primární clusterový Ceph (`--append-only --private-repos --tls`, nulový odchozí internet, nulové SSH, nulový přístup k Incus API).
  - Na `polarita-hq` nasazen replikační skript `nasazeni/produkce/offsite-restic-sync.py` s TPM2-vázanými `systemd-creds`, těsným pravidlem ve firewallu `/etc/polarita/reditelstvi-vpn.nft` (pouze zpětný provoz TLS na port `8443` záložního uzlu) a denním časovačem `polarita-restic-offsite.timer` (`02:30 Europe/Prague`); na vzdáleném uzlu běží týdenní lokální retence a kontrola integrity (`polarita-offsite-retence.timer`).
  - Všechny 4 povinné zkoušky **PASS** (`workspace/dukazy/blok-12/offsite-frankfurt-overeni-20261201.md`): šifrovaný přenos všech snapshotů, nezávislý `restic check --read-data-subset=10%` bez chyby, negativní test mazání `restic forget` z `polarita-hq` = **`403 Forbidden`** (`0 / 1 files deleted`) a negativní test SSH `TCP/22` z `polarita-hq` = **zablokováno**.

### 1.4 Migrace schvalovacích pohledů FinOps a Decisions + předstartovní obnova a PITR WAL
- [x] **HOTOVO (1. 12. 2026, `100 % PASS`):**
  - Idempotentní migrace `nasazeni/produkce/migrace-finops-decisions-jednatel.sql` aplikována v `db_paperclip` (schvalování FinOps i Decisions navázáno na osobního jednatele `vaclav.sercl@polarita.cz` s rolí `instance_admin` místo bootstrap účtu).
  - Plná izolovaná předstartovní obnova `obnov.py` v `sandbox_airgap` (0 síťových karet) i `pgBackRest` PITR WAL obnova skončily **100 % PASS** napříč všemi `3 313` soubory, `15/15` databázemi PostgreSQL (`postgres.sha256` shoda), OpenBao Raft, Headscale, Stalwart, Zulip, Gitea, Paperclip, Decisions i FinOps (`workspace/dukazy/blok-12/predstartovni-obnova-20261201.md`, `posledni-overena-obnova.json`).
  - *Poznámka pro ostré přepnutí ve Fázi 3:* přepnout v `polarita_finops.uvolni()` příznak `'rezim','TEST'` → `'PROD'` současně se zahájením ostrého provozu.

### 1.5 Centrální IAM (`Keycloak`), Nástupní balíček zaměstnance a živé alerty `Telegram`
- [x] **HOTOVO (2. 12. 2026, 100 % ověřeno):**
  - **Centrální IAM (`nasazeni/produkce/nastav-iam-keycloak.py`):** založeno `9` skupin pracovišť (`/kancelare/11-vedeni` až `18-lide-teren` + `/partneri/sub-externi`), per-app klientské role přiřazené výhradně skupinám (`0` přímých rolí na lidech), ABAC atributy (`employee_id`, `branch_id`, `employment_type`), vypnuto zastaralé `fullScopeAllowed` u Zulipu, nastaveno `email_verified=true` a účet jednatele v Zulipu.
  - **Nativní OIDC + RBAC brány (100 % interních webových aplikací):** `Traccar` (`:8454`) napojen nativně na Keycloak OIDC (`openid.force=true`, `openid.allowGroup=traccar-user`, `openid.adminGroup=traccar-admin`, `registration.readonly=true`, `database.maxPoolSize=5`); `Chatwoot CE` (`:8453`, vč. bezheslového Platform API SSO mostu `chatwoot-sso-bridge.py`), `Paperclip` (`:8445`), `Umami` (`:8449`) a `MedusaJS Admin` (`:8450/app/`, veřejný `/obchod/` ponechán pro zákazníky) chráněny `Caddy forward_auth` + `oauth2-proxy` s Keycloak RBAC (`--allowed-role`, `cookie-refresh=5m`). Na úvodní rozcestník (`nasazeni/test/portal.go`) doplněny **Chatwoot CE**, **Traccar**, **Správa uživatelů a kanceláří (Keycloak Admin)** (`/identita/admin/polarita/console/`, `master` zůstává `404`) a celá fronta **Decisions** (`/POL/approvals`).
  - **Nástupní, přesunový a odchodový balíček (`nasazeni/produkce/novy-zamestnanec.py`):** opakovatelný CLI pro `nastup` / `presun` / `odchod` (e-mail `jmeno.prijmeni@polarita.cz`, SIP klapka `1001–9999`, Keycloak + YubiKey AAL3, Zulip kanál kanceláře, bezpečná deaktivace bez mazání).
  - **Živé Telegram alerty (`nasazeni/produkce/telegram_odesli.py`):** `polarita-telegram-alert.socket` + `systemd-creds` + 3× retry, reálně ověřeno z `Checkmk` i z hostitele (`/usr/local/bin/polarita-telegram-posli`).
  - **Kapacita DB:** `postgres-test` navýšeno `max_connections` ze `48` na `96`.
  - Kompletní provozní návod: `nasazeni/produkce/IAM-A-NASTUPNI-BALICEK.md` (zrcadleno i ve firemní paměti `Vault`).

---

## Fáze 2 — Podklady jednatele `1001`, právní báze a rotace tajemství

### 2.1 Hardwarové klíče, kvalifikované podpisy a `Break-Glass`
- [x] **2. YubiKey jednatele (`č. 2`, HOTOVO 2. 12. 2026):** Ověřeno v DB Keycloaku pro `vaclav.sercl@polarita.cz` — registrovány 2 hardwarové WebAuthn klíče (`a5599f04` záložní z 27. 11. + `6438d4bd` hlavní YubiKey 5C NFC z 2. 12. 2026); záložní klíč uložit v zapečetěné obálce `Break-Glass`.
- [ ] **Osobní `QES` na `QSCD`:** Zapsáno na společnou objednávku u PostSignum (`TokenME EVO` + `QES`). **Rozhodnutí jednatele `1001` (3. 12. 2026):** pro rozjezd revizí používá jednatel stávající platný osobní softwarový certifikát PostSignum; po doručení čipu `QSCD` provést zkušební podpis v `JSignPdf` a uložit protokol do `blok-12/`.
- [ ] **Organizační pečeť + `TSA`:** Odloženo na pokyn jednatele (`3. 12. 2026`) až na fázi automatického razítkování odchozích faktur a archivních PDF ze serveru (`OpenBao` + `pyHanko`).
- [x] **Zástupci `Break-Glass` (rozhodnutí jednatele 2. 12. 2026):** Pro Den 1 bez externích zástupců `Break-Glass`; při případné nepřítomnosti jednatele zůstávají všechny závazné úkony bezpečně ve stavu `PAUSED` do návratu `1001` (záloha = 2. YubiKey v trezoru).

### 2.2 Právní a normová báze Dne 1 (Go-Live bod 10 & Registr 06)
- [x] **Rozsah činností Dne 1 (rozhodnutí jednatele 2. 12. 2026):** **Revize**; osobní `Osvědčení RT` jednatel má.
- [x] **Předplatné ČSN Online:** Jednatel má aktivní přístup (`csnonline.agentura-cas.cz`); před ostrým přepnutím `3502` + `3501` ověří licenční podmínky pro `Vault` a LLM (`N-15`).
- [ ] Naplnit `Vault/03-Normy-a-Metodiky/` a `Vault/04-Pravo-a-Smlouvy/` skutečnými úředními předpisy a normami pro rozsah Revizí (se zdrojem, datem účinnosti a datem kontroly), porovnat výchozí lhůty a limity v konfiguraci a založit pravidelné kontroly do Centrálního Lhůtníku.
- [ ] Získat písemné vyjádření advokáta k **Právnímu minimu Dne 1** / VOP a směrnicím; podepsat smlouvu o výkonu funkce jednatele; zapsat data expirace (Osvědčení RT, firemní Oprávnění TIČR, kalibrace měřidel, Pojistná matice) do Lhůtníku.

### 2.3 Živé externí účty, API a rozpočtové limity
- [x] **ISDS `w9bbdva` (rozhodnutí: plná automatika čtení `06:50` — most nasazen 25. 12. 2026, čeká na zadání údajů pověřené osoby jednatelem):** Nasazena migrace `polarita_isds` (`002_isds_podatelna.sql` v `db_erp_lhutnik`), přísně Read-Only SOAP/HTTPS most `polarita_isds_bridge.py` (`isds_send_executed=False`, striktní vazba 5 read-only operací na WSDL endpointy — `SignedMessageDownload` na `/DS/dz`, zákaz `CreateMessage` i SOAP body smugglingu, Expat + UTF-8 XXE ochrana a blokace HTTP 302, WORM archiv `.zfo` na 10 let kompatibilní s CZ.NIC Datovkou, `CaMeL` sanitizace, zákonné lhůty a fikce doručení `+10` dní), denní časovač `polarita-isds-sync.timer` (`06:50`), živá karta v `/posta` i bezpečný lokální aktivační nástroj jednatele `/usr/local/sbin/polarita-isds-aktivace` (`0750 root:root`, zapisuje výhradně do `OpenBao` `test/data/stav-podatelny` s rolí `isds-podatelna-bridge`). Výchozí stav je bezpečně uzamčený (`PAUSED_NO_CREDENTIALS`, nulový síťový provoz) — po založení pověřené osoby (výhradně ke čtení) na `mojedatovaschranka.cz` zadá jednatel `1001` údaje lokálně příkazem `sudo /usr/local/sbin/polarita-isds-aktivace` (nejprve test na `czebox.cz`, poté přepnutí na `prod` + `active_readonly`).
- [x] **Banky a `ORG-UOL` (Fio banka RO API + ČS zůstatek z avíz HOTOVO 25. 12. 2026; ČS přímé API & UOL dojezdově):** Ostrý `Read-Only` Fio API token (`2902115850/2010`) uložen výhradně v `OpenBao` (`test/data/banky-cteni`, AppRole `16001-ucetni`); nasazena migrace `polarita_finance` (`001_fio_ro_sync_and_pairing.sql`), produkční most `polarita_fio_ro_sync.py` (`payment_executed=False`, `allow_redirects=False`, `Decimal`, `CaMeL` sanitizace) a denní časovač `polarita-fio-ro-sync.timer` (`06:15`), který zapisuje ověřený zůstatek do `/cashflow` (`ucetni_zustatek`) a páruje faktury i objednávky Moodle. Navíc `polarita_info_posta.py` (`parse_cs_balance_snapshot` / `upsert_cs_balance_snapshot` + `--sync-cs-balance-backfill`) vyčítá z DKIM+SPF ověřených avíz České spořitelny (`6359094389/0800`) orientační zůstatek do `ucetni_zustatek` a `/cashflow` zobrazuje bezpečný víceúčtový součet i rozpis obou účtů (Fio + ČS). Paperclip tikety `POL-295` i `POL-372` uzavřeny (`done`).
- [ ] **Druhá rodina LLM + FinOps strop:** Jako druhou rodinu (*Judge*) zvolil jednatel **Anthropic Claude přes Google (Vertex / Model Garden)** — doplnit Vertex/Claude adaptér do Paperclipu před přepnutím; **nepřekročitelný měsíční limit už je nastaven přímo v Google API** (vedle 3 softwarových prahů v `polarita_finops`), náklady stavby vést účetně mimo provozní strop `470 USD`.
- [ ] **Infrastruktura a komunikace (Den 1 — Revize + E-shop Comgate):** Vnitřní síť přes Tailscale, veřejná IPv4 přidělena od **O2** (před ostrým přepnutím pošty ověřit statičnost, `PTR / rDNS` a port `25/tcp`); DNS `polarita.cz` / `polarita.eu` u **Cloudflare / Forpsi** (SPF + 2048b DKIM `f2019` + DMARC pro `polarita.cz` ověřeno `pass`); **ostré transakční SMTP přes OpenBao (`test/data/stalwart-mx` + `polarita-smtp-relay.service` na `10.239.32.1:18225` pro `akademie-test` a `medusa-test` bez plaintext `.env` na disku) HOTOVO 25. 12. 2026**; **technická vrstva platební brány Comgate (`polarita_comgate_bridge.py`, Medusa `/store/polarita-payment/create`, Caddy `POST /hooks/payment/comgate`, `003_comgate_platby_a_doklady.sql`, OpenBao slot `test/data/agent-13001`, `/usr/local/sbin/polarita-brana-aktivace`, skrytí `izolacni-paska-test`, `POL-303` done) HOTOVO 25. 12. 2026 (čeká na smluvní klíče Comgate od `1001`)**; **Telegram** alert bot aktivní; doplnit `SIP Trunk` (`SIPS/SRTP` + `DID`) a `Mapy.cz` API. *(`Balíkobot`, `Ecomail`, `CMP`, `WhatsApp Business API` + SMS brána, GPS/OBD jednotky a reklamní účty odloženy **až po Dni 1**.)*

### 2.4 Kompletní rotace a revokace tajemství stavby (Blok 12, krok 2)
- Aktuální inventura je v `/srv/polarita/workspace/dukazy/blok-12/protokol-rotace-tajemstvi-20261201.md` (`spravce` odstaven v Keycloaku i Paperclipu; připraveno `6` skupin `bootstrap-test`).
- [x] **Večerní rotace tajemství a servisní okno (HOTOVO 3. 12. 2026, schváleno `1001` a koordinováno s CEO `3101` přes `POL-212`):**
  - **Skartováno a odstaveno (`test-login`):** soubor `test-login/heslo` skartován (`shred -u`), vypnut zastaralý časovač `polarita-umami-sber.timer`, zneplatněno heslo `spravce` v Umami.
  - **Otočeno a negativně/pozitivně ověřeno (`old=401/rejected`, `new=200/OK`):** `agent-vault` (DB role `pol_vault_read` a `pol_vault_index` + živý test `agent_vault search`), `gitea-sprava` (`polarita-sprava-gitu` + nová TPM2 obálka), `restic-test` (`restic-http` + nový bcrypt `htpasswd`), `keycloak-test` (`polarita-sprava-klientu-test` + nová TPM2 obálka).
  - **Ověření účtu `polarita-relay`:** zjištěno, že nejde o shellový účet stavitele, ale o přísně omezený port-forwarding tunel bez shellu (`command="/bin/false"`, `permitopen="127.0.0.1:18184"`) — ponechán v platnosti.
  - [x] **Osobní předávací ceremoniál OpenBao `1001` (HOTOVO 25. 12. 2026):** `3 z 5` obnovovacích klíčů OpenBao přerotovány jednateli `1001` přes `/usr/local/sbin/polarita-ceremonial-openbao`, dočasné soubory `/etc/polarita-test-obnova/` i `obnova-podily.cms` skartovány.

### 2.5 Servisní okno výkonu, studeného startu a off-site záloh (`3. 12. 2026`)
- [x] **Výkon `polarita-hq` navýšen (po studeném Ceph snapshotu `pred-udrzbou-20261203`):** `4 vCPU` / `8 704 MiB RAM` (`8,5 GiB`), trvalý strop ZFS ARC `options zfs zfs_arc_max=536870912` (`/etc/modprobe.d/zfs.conf`) a `vm.swappiness=10` (`/etc/sysctl.d/99-polarita-vm.conf`) — odstraněno zahlcování swapu při zálohách Restic.
- [x] **Oprava 2 skrytých chyb studeného startu:** hostitelská brána `polarita-agent-brana.service` přeřazena na `Before=incus.service` (odstraněn kruhový deadlock s `paperclip-test`) a do `paperclip-test` doplněn `/etc/tmpfiles.d/pol-agent-brana.conf` pro adresář socketu `/run/pol-agent-brana`.
- [x] **Oprava prevence výpadku hypervizoru po aktualizaci balíků (`needrestart`):** výjimka `/etc/needrestart/conf.d/99-polarita-hypervisor.conf` rozšířena na všech online uzlech clusteru na `qr(^incus(-startup|-user|-lxcfs)?(\.service)?$)` a obnoven off-site záložní uzel i kontejner `polarita-zaloha-offsite` (`RUNNING`, `0` chyb).
- [x] **Veřejné přepnutí DNS a webů na Cloudflare (`3. 12. 2026`):** ostré domény `www.polarita.cz`, `www.polarita.eu` (přes Cloudflare Tunnel `polarita-public`), automatická obnova TLS `ACME DNS-01`, `SPF`/`DMARC` a čistá registrace Linphone na `firma.polarita.cz` jsou v plném ostrém provozu.

---

## Fáze 3 — Ostré přepnutí a předání řízení (Blok 12, kroky 4–6)

1. **Ostré přepnutí DNS, pošty, webů, SIP a ISDS (jen se schválením `1001`):**
   - [x] Veřejné weby (`www.polarita.cz`, `polarita.eu`, `firma.polarita.cz`) nasazeny za Cloudflare Tunnel (`caddy-test`); `0` veřejně vystavených DB/SSH/SIP portů (`polarita_reditelstvi_vpn` + `zones.nft`).
   - [x] V `polarita_finops.uvolni()` přepnuto `'rezim','PROD'`; Krok E (OpenBao + watchdog), Krok A (Fio RO API + ČS zůstatek v `/cashflow`), Krok B (ostrý transakční SMTP přes OpenBao `test/data/stalwart-mx` + `polarita-smtp-relay.service` na `10.239.32.1:18225`), **Krok C (ISDS `w9bbdva` — přísně read-only most `polarita_isds_bridge.py`, `polarita-isds-sync.timer` `06:50`, `/posta`, `/usr/local/sbin/polarita-isds-aktivace`)** i **Krok D (Comgate platební most `polarita_comgate_bridge.py`, Medusa `/store/polarita-payment/create` → B2C/B2B Moodle + `FAK-RRRR-NNNNN`, Caddy `POST /hooks/payment/comgate`, OpenBao `test/data/agent-13001`, `/usr/local/sbin/polarita-brana-aktivace`, `POL-303` `done`)** jsou dokončeny a nasazeny (25. 12. 2026); zbývá lokální vložení smluvních klíčů jednatelem (`polarita-isds-aktivace`, `polarita-brana-aktivace`) a odborné schválení banky otázek/PDF v `POL-307` garantem.
   - [x] Po přidání `db_memory` a úpravách FinOps kvót na `$15/agent` aktualizovány `nasazeni/test/databaze/otisk.py` (`16` uživatelských DB), `over_paperclip.py` (ověřený dodatek sekce 7 + živá kvóta) a `over_rozhodnuti.py`, opravena retence zpětných hovorů (`polarita-voice-retention.py` + `MixMonitor`), kontrola přepisů ve watchdogu i periodický časovač `polarita-memory-openbao.timer`; `polarita-restic-sber.service`, `polarita-restic-offsite.service`, plná izolovaná DR obnova `polarita-restic-obnova.service` (`154 s`, Checkmk `0.0 h`) i `polarita-voice-retention.service` doběhly čistě (`0` chyb). Zbývá jen zadání klíčů `w9bbdva` a `Comgate` jednatelem přes `/usr/local/sbin/*-aktivace` a odborné schválení `POL-307`.
2. **Formální předání řízení (`SHADOW` → `LIVE`) a uzavření přístupu stavitele (Krok E — 23. 12. 2026):**
   - [x] Publikován aktuální sanitizovaný *As-Built* (`docs/AS-BUILT-POLARITA-HQ-20261223.md`, `0` tajemství, `0` PII) do `Vault/07-IT-a-Architektura/`.
   - [x] Připraven a otestován (`--dry-run`) předávací nástroj jednatele `/usr/local/sbin/polarita-ceremonial-openbao` (`nasazeni/produkce/ceremonial-openbao-1001.py`) na uzlu `ejpovice` pro bezpečnou osobní rotaci `3 z 5` obnovovacích klíčů OpenBao a následnou skartaci `/etc/polarita-test-obnova/`.
   - [x] Vyčištěna historicky zablokovaná fronta zastaralých testovacích úkolů v Paperclipu (ponecháno `6` reálně rozpracovaných úkolů + vlákno `POL-7`) a opraveno hlášení `soft` FinOps incidentů v `polarita-watchdog.py`.
   - [x] Jednatel `1001` spustil `sudo /usr/local/sbin/polarita-ceremonial-openbao` na svém lokálním terminálu (`25. 12. 2026`) a bezpečně uložil nových 5 obnovovacích klíčů OpenBao (`3 z 5`).
3. **Zahájení provozního rytmu:**
   - [ ] Provést první dvě schvalovací okna `Decisions` (`07:30` a `16:30`) se zápisem.

---

## Pravidlo pojmenování produkčních kontejnerů a servisní dluh (`3. 12. 2026`)

- **Rozhodnutí jednatele `STAT-1001` (3. 12. 2026):** Přípona `-test` v názvech produkčních kontejnerů (`postgres-test`, `paperclip-test`, `reditelstvi-test`, `asterisk-test` aj.) byla **chybou převzetí původní testovací VM (`aa2c3b6`) přímo do ostrého provozu** — k jejímu zavlečení do produkce nemělo dojít.
- **Závazné pravidlo od 3. 12. 2026:**
  1. **Žádný nový kontejner, služba ani URL nesmí nést příponu `-test`** (viz kanonické názvy v `software/02-virtualizace-a-kontejnery.md`: `postgres`, `keycloak`, `paperclip`, `asterisk`, `caddy`, `medusa`, `zulip`, `moodle`, `vaultwarden`, `checkmk`, `portal`…).
  2. **Veškeré uživatelské URL na `https://firma.polarita.cz` jsou vyčištěny (`523a94b`):** `/spisy`, `/lhutnik/`, `/konfigurator`, `/dohled`, `/telefon`, `/hesla/`, `https://novy.polarita.cz/`, `https://shop.polarita.eu/` (`0` výskytů `-test`).
  3. **Plánovaný servisní zásah (technický dluh):** Stávající kontejnery `*-test` na `polarita-hq` čistě přejmenovat přes `incus rename` + sjednocení `systemd` jednotek a skriptů v jednom plánovaném servisním okně (po ověřené záloze), aby zmizela přípona `-test` i z interní vrstvy serveru.
