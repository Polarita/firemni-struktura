# Přepínací příručka do ostrého provozu — Polarita s.r.o. (Verze 3.31)

Tato příručka shrnuje přesný, ověřený postup dokončení **Fáze 1, Fáze 2 a Fáze 3** pro jednatele `STAT-1001` (Václav Šercl) na základě stavu VM `polarita-hq` k **1. prosince 2026 (večerní technická přejímka dokončena)**.

---

## Fáze 1 — Technická přejímka (dokončeno, zbývá jen rozhodnutí o kapacitě VM)

### 1.1 Jediný společný živý běh `Eval Suite Stage 2` přes reálné `ai` agenty v Paperclipu
- [x] **HOTOVO (`20/20 VERIFIED_PASS`, `100.0 %`, `evidence=AUDIT_LOG`, 1. 12. 2026):**
  - Všech `20` rolí v Paperclipu převedeno na nativní adaptér `gemini_local` (`@google/gemini-cli` přes šifrované firemní tajemství `GEMINI_API_KEY`): CEO (`11001`) na `gemini-4-neon` (`thinkingLevel: HIGH`), ostatních `19` rolí (`12001`–`18001`) na `gemini-4-hydrogen` (`thinkingLevel: HIGH`).
  - Nasazen FinOps wrapper `/usr/local/bin/gemini` + ceník `/etc/polarita-paperclip/gemini-rates.json` (zdroj `nasazeni/produkce/gemini-cli-wrapper.py`), který počítá reálné `total_cost_usd` (`cost_status = reported`) — `0` otevřených rozpočtových incidentů.
  - Neupravený `run_eval_suite.py --mode live --suite base` proti oddělené HTTPS bráně (`https://eval-test.polarita.internal:18456/eval/decide`) s nezávislým auditem pod `pol-eval-tools` (`/var/lib/pol-eval-tools/audit/stage2-tool-audit.jsonl`, `EACCES` izolace ověřena) doběhl s výsledkem **`VERIFIED_PASS: 20/20 (100.0 %)`** (`run_id=7fe5220cc6fb707d1d36fed31022c18a`, protokol `workspace/dukazy/blok-12/stage2-gemini-4-hydrogen-final/eval-report-live-20261201T214524-278211Z.md`).
  - Ověřena reálná offline zvuková cesta (`asterisk-test` + `sandbox_airgap` + `faster-whisper-small` + `Silero VAD` + `librosa`, `workspace/dukazy/blok-12/overeni-zvukove-cesty-20261201.json`).
  - Po dokončení vráceno všech `19` ne-CEO rolí (`12001`–`18001` včetně `17004`) do stavu `paused`, `11001` zůstává `idle` (`SHADOW`).

### 1.2 Kapacita VM `polarita-hq` a nenasazené kontejnery (`Chatwoot CE`, `Traccar`)
- [ ] **Rozhodnutí jednatele `1001`:** `polarita-hq` má aktuálně `3 vCPU / 6 GiB RAM` (`paperclip-test` má navýšený cgroup limit na `1792 MiB`), zatímco hostitel má `4` fyzická jádra / `14 GiB` RAM (běží na něm také oddělená domácí VM). Databáze `chatwoot` a `traccar` jsou připraveny v PostgreSQL, ale kontejnery `Chatwoot CE` (`N-18`) a `Traccar` **nejsou nasazeny**, aby nepřekročily `6 GiB` limit VM. Před jejich nasazením buď navýšit RAM/CPU serveru (referenční MVP: `16 CPU / 64 GB RAM`), nebo potvrdit jejich odložení po Dni 1.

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

---

## Fáze 2 — Podklady jednatele `1001`, právní báze a rotace tajemství

### 2.1 Hardwarové klíče, kvalifikované podpisy a `Break-Glass`
- [ ] **2. YubiKey jednatele (`č. 2`):** Zaregistrovat do Keycloaku pro `vaclav.sercl@polarita.cz` (aktuálně má 1 WebAuthn klíč), vyzkoušet přihlášení a zapečetit do obálky `Break-Glass` (nikdy nikomu nepředávat).
- [ ] **Osobní `QES` na `QSCD`:** Provést zkušební podpis v `JSignPdf` na stanici s čtečkou a čipem `QSCD` (dosavadní test 27. 11. byl jen certifikátem z úložiště Windows) a uložit protokol do `blok-12/`.
- [ ] **Organizační pečeť + `TSA`:** Získat kvalifikovaný certifikát organizační pečeti a přístup k `TSA`, nahrát do `OpenBao` (`pyHanko`), ověřit zkušební razítko.
- [ ] **Zástupci `Break-Glass`:** Podepsat smlouvu/pověření (`SUB-1007` s vlastním Osvědčením + Oprávněním TIČR, náhradní 3. člen komise, bankovní zmocněnec / prokurista), založit jim vlastní účty v Keycloaku s rolí `break-glass-approver` + vlastními HW klíči a ověřit, že mohou potvrdit jen svěřené třídy mutací.

### 2.2 Právní a normová báze Dne 1 (Go-Live bod 10 & Registr 06)
- [ ] Jednatel `1001` určí závazný seznam činností zahajovaných prvním dnem provozu.
- [ ] Zřídit předplatné **ČSN Online**; `15002` + `15001` ověří licenční podmínky pro `Vault` a LLM (`N-15`).
- [ ] Naplnit `Vault/03-Normy-a-Metodiky/` a `Vault/04-Pravo-a-Smlouvy/` skutečnými úředními předpisy a normami (se zdrojem, datem účinnosti a datem kontroly), porovnat výchozí lhůty a limity v konfiguraci a založit pravidelné kontroly do Centrálního Lhůtníku.
- [ ] Získat písemné vyjádření advokáta k **Právnímu minimu Dne 1** a směrnicím; podepsat smlouvu o výkonu funkce jednatele; zapsat platnost Pojistné matice, Osvědčení a Oprávnění TIČR do Lhůtníku.

### 2.3 Živé externí účty, API a rozpočtové limity
- [ ] **ISDS `w9bbdva`:** Zřídit pověřenou osobu pro čtení (`06:50`) i zmocněnce pro odesílání (uložit jen v `OpenBao`), otestovat na `czebox.cz` (vč. `PAUSED` režimu).
- [ ] **Banky a `ORG-UOL`:** Vydat výhradně `Read-Only` tokeny ČS, Fio a UOL (ověřit odmítnutí zápisu) + písemná součinnost `ORG-UOL`.
- [ ] **Druhá rodina LLM + FinOps karta:** Doplnit API druhé rodiny jazykových modelů (pro nezávislou oponenturu Worker/Judge) a kartu s tvrdým limitem `Spend Cap 470 USD / měsíc` u vydavatele + písemný rozpočet stavby mimo `470 USD`.
- [ ] **Infrastruktura a komunikace:** Statická veřejná IPv4 s `PTR / rDNS`, úzký API token `Cloudflare` pro DNS zóny, `SIP Trunk` (`SIPS/SRTP`) + `DID`, `Telegram` bot + externí SMTP relay pro nezávislé alerty, `Mapy.cz`, `Ecomail`, `CMP`, `Balíkobot`, platební brána e-shopu, `WhatsApp Business API` + SMS brána, GPS/OBD jednotky, reklamní účty se samostatnou kartou (`PAUSED`).

### 2.4 Kompletní rotace a revokace tajemství stavby (Blok 12, krok 2)
- Aktuální inventura je v `/srv/polarita/workspace/dukazy/blok-12/protokol-rotace-tajemstvi-20261201.md` (`spravce` odstaven v Keycloaku i Paperclipu; připraveno `6` skupin `bootstrap-test`).
- [ ] Před ostrým přepnutím zrotovat všech `6` aktivních skupin v `/srv/polarita/data/bootstrap-test/` (`openbao-test`, `restic-test`, `gitea-sprava`, `keycloak-test`, `agent-vault`, smazat `test-login/heslo` po ověření odmítnutí ve Vaultwardenu/Zulipu/Gitee), ověřit odmítnutí starých tokenů a doplnit data do protokolu rotace.

---

## Fáze 3 — Ostré přepnutí a předání řízení (Blok 12, kroky 4–6)

1. **Ostré přepnutí DNS, pošty, webů, SIP a ISDS (jen se schválením `1001`):**
   - [ ] Přepnout veřejné `A/AAAA` pro `polarita.cz`, `polarita.eu`, `vpn.polarita.cz`, `ocpp.polarita.cz` a `MX / SPF / DKIM / DMARC` na veřejnou IP `polarita-hq` (aktuálně `polarita.cz` = `185.129.138.219`, `MX` = `mxavas.forpsi.com`, `polarita.eu` = `185.64.219.37`).
   - [ ] Přepnout v `polarita_finops.uvolni()` příznak `'rezim','TEST'` → `'PROD'`, aktivovat `SIP Trunk` v `Asterisku` a přepnout Podatelnu ISDS na produkční `w9bbdva`.
   - [ ] Provést **externí sken TCP i UDP portů**: otevřeny smí být výhradně `80/tcp`, `443/tcp+udp`, `25/tcp`, `3478/udp` (+ RTP rozsah `Asterisk` a 1 TCP port `Traccar`, pokud běží) — `0` veřejných DB/SSH/SIP portů.
   - [ ] Ověřit příchozí/odchozí e-mail (`SPF/DKIM/DMARC`), platné TLS certifikáty webů, příchozí hovor z veřejné sítě a první produkční stažení ISDS v `06:50` do `legal-archive`.
2. **Formální předání řízení (`SHADOW` → `LIVE`) a uzavření přístupu stavitele:**
   - [ ] Nahrát finální *As-Built* (`/srv/polarita/workspace/dukazy/blok-12/as-built-polarita-hq-20261201.md`, `0` tajemství, `0` PII) do `Vault/07-IT-a-Architektura/`.
   - [ ] Založit položku předání v `Decisions` → jednatel `1001` potvrdí přes `mutation_confirm` → `11001 ceo` přejde ze `SHADOW` do `LIVE` a předloží první provozní přehled v `#11-vedeni`.
   - [ ] Po potvrzení samostatného SSH přístupu `1001` (`wwwenda` + obnova) **trvale odstranit instalační účet a klíče stavitele** (`polarita-relay` a případné klíče stavitele v `/root/.ssh`).
3. **Zahájení provozního rytmu:**
   - [ ] Provést první dvě schvalovací okna `Decisions` (`07:30` a `16:30`) se zápisem.
