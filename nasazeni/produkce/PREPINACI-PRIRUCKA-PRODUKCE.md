# Přepínací příručka do ostrého provozu — Polarita s.r.o. (Verze 3.31)

Tato příručka shrnuje přesný, ověřený postup dokončení **Fáze 1, Fáze 2 a Fáze 3** pro jednatele `STAT-1001` (Václav Šercl) na základě stavu VM `polarita-hq` k **1. prosince 2026**.

---

## Fáze 1 — Dokončení technické přejímky (zbývající kroky)

### 1.1 Jediný společný živý běh `Eval Suite Stage 2` přes reálné `ai` agenty v Paperclipu
Oddělená HTTPS brána (`https://eval-test.polarita.internal:18455/eval/decide`, `pol-eval-gw`), nezávislá auditní nástrojová vrstva (`pol-eval-tools`, `/var/lib/pol-eval-tools/audit/stage2-tool-audit.jsonl`, `EACCES` izolace ověřena) i krátký MCP můstek (`polarita-s2-mcp`, jméno `<= 46` znaků — trvale odstraňuje zkracování v Codex CLI) jsou nasazeny a ověřeny (`20/20 VERIFIED_PASS`, `evidence=AUDIT_LOG`, HTTP `401` pro chybný token).

Protože přihlášení do Paperclip Board API vyžaduje osobní schválení jednatele `1001` v prohlížeči přes YubiKey:
1. Otevři žádost o dočasnou přejímací relaci Paperclip CLI-auth:
   ```bash
   sudo incus exec --project polarita polarita-hq -- \
     incus exec paperclip-test -- python3 /srv/polarita/infra/stage2-test/prijeti-cli/prihlaseni.py zaloz --provozni
   ```
2. Otevři vypsaný odkaz `https://<VPN-jméno-portálu>:8445/cli-auth/...` v prohlížeči a potvrď osobním účtem `vaclav.sercl@polarita.cz`.
3. Zaregistruj krátký MCP nástroj `s2:apply` na 9 rolích základní sady a spusť jeden společný živý běh `ES-001` až `ES-020` s nezávislým auditem v `/var/lib/pol-eval-tools/audit/stage2-tool-audit.jsonl` (po doběhnutí vrať všechny ne-CEO role včetně `17004` do stavu `paused`).

### 1.2 Kapacita VM `polarita-hq` a nenasazené kontejnery (`Chatwoot CE`, `Traccar`)
- Aktuální stav: `polarita-hq` má `3 vCPU / 6 GiB RAM` (využito `5,57 GiB` RAM + swap), hostitel `ejpovice` má `4` fyzická jádra / `14 GiB` RAM (běží na něm také `polarita-home-serclovi-doma` s `3,5 GiB`).
- Databáze `chatwoot` a `traccar` jsou připraveny v PostgreSQL, ale kontejnery `Chatwoot CE` (`N-18`) a `Traccar` **nejsou nasazeny**, aby nepřekročily `6 GiB` limit VM.
- **Rozhodnutí jednatele `1001`:** před jejich nasazením buď navýšit RAM/CPU serveru (referenční MVP: `16 CPU / 64 GB RAM`), nebo potvrdit jejich odložení po Dni 1.

### 1.3 Off-site zálohy `3-2-1-1-0` mimo primární lokalitu (Blok 6 / Go-Live bod 4)
- Předstartovní izolovaná obnova dnešního Restic snapshotu (`fb7be407...`, 1. 12. 2026) ověřila v `sandbox_airgap` bez síťové karty všech `3 202` souborů, OpenTofu/Incus, Headscale SQLite + loopback, Stalwart RocksDB, Git + Vaultwarden, Garage, OpenBao Raft, **všech 15 databází PostgreSQL (bitová shoda `postgres.sha256`)**, Zulip, Giteu, Paperclip i Decisions (`workspace/dukazy/blok-12/predstartovni-obnova-20261201.md`).
- **Odhalená skutečná závada po převzetí `instance_admin` (`1.4` níže):** krok `over_finops` (`over_rozhodnuti.py:70`) selhal i v nedělním běhu `29. 11. 2026`, protože pohled `polarita_finops.hlasovani` má stále natvrdo zapsaný filtr `u.email='spravce@polarita.test'` + `instance_admin` (od 27. 11. drží `instance_admin` jednatel `1001`). Po aplikaci migrace `1.4` a sladění dokladu zopakovat `obnov.py` včetně PITR (`wal-obnov.sh`).
- Pro splnění pravidla „jiná fyzická lokalita + klíč jen u `1001`, bez SSH z `polarita-hq`“ spusť jako `root` na vzdáleném uzlu mimo hlavní lokalitu (jiný geografický uzel ve VPN nebo cloudový uzel `eu-frankfurt-1`, nikoli uzel ve stejné lokální síti LAN):
  ```bash
  bash nasazeni/produkce/offsite-restic-setup.sh <VPN-IP-záložního-uzlu> 8443 /srv/polarita-offsite-restic
  ```
- Vygenerované přihlašovací údaje (`--append-only`) ulož do OpenBao na `polarita-hq`, zkopíruj `server.crt` a přepni `polarita-restic-sber.service` na vzdálený repozitář. Ověř, že `ssh` z `polarita-hq` na záložní uzel je odmítnuto a že `restic forget` z `polarita-hq` vrátí chybu (append-only).

### 1.4 Migrace schvalovacích pohledů FinOps a Decisions na osobní účet jednatele `1001`
- Při předstartovní obnově 1. 12. 2026 bylo odhaleno, že v `db_paperclip` mají pohledy `polarita_finops.hlasovani` (`nasazeni/test/finops/rozpocet.sql`) i `polarita.test_overene_hlasovani` (`nasazeni/test/decisions/paperclip.sql`) natvrdo podmínku `u.email = 'spravce@polarita.test'`. V produkci by proto odmítly schválení P1 od jednatele `vaclav.sercl@polarita.cz`.
- Připravená idempotentní migrace je v `nasazeni/produkce/migrace-finops-decisions-jednatel.sql`. Jednatel `1001` ji zkontroluje a spustí při přepnutí do produkce (spolu s přepnutím `'rezim','TEST'` → `'PROD'` v `polarita_finops.uvolni()`), poté znovu ověří plný průchod `obnov.py` včetně PITR WAL.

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
- Aktuální inventura je v `/srv/polarita/workspace/dukazy/blok-12/protokol-rotace-tajemstvi-20261201.md`.
- Po dokončení předstartovní obnovy a `Stage 2` zrotovat všech 6 aktivních skupin v `/srv/polarita/data/bootstrap-test/` (`openbao-test`, `restic-test`, `gitea-sprava`, `keycloak-test`, `agent-vault`, smazat `test-login/heslo` po ověření odmítnutí v Vaultwardenu/Zulipu/Gitee), ověřit odmítnutí starých tokenů a doplnit data do protokolu rotace.

---

## Fáze 3 — Ostré přepnutí a předání řízení (Blok 12, kroky 4–6)

1. **Ostré přepnutí DNS, pošty, webů, SIP a ISDS (jen se schválením `1001`):**
   - Přepnout veřejné `A/AAAA` pro `polarita.cz`, `polarita.eu`, `vpn.polarita.cz`, `ocpp.polarita.cz` a `MX / SPF / DKIM / DMARC` na veřejnou IP `polarita-hq` (aktuálně `polarita.cz` = `185.129.138.219`, `MX` = `mxavas.forpsi.com`, `polarita.eu` = `185.64.219.37`).
   - Aktivovat `SIP Trunk` v `Asterisku` a přepnout Podatelnu ISDS na produkční `w9bbdva`.
   - Provést **externí sken TCP i UDP portů**: otevřeny smí být výhradně `80/tcp`, `443/tcp+udp`, `25/tcp`, `3478/udp` (+ RTP rozsah `Asterisk` a 1 TCP port `Traccar`, pokud běží) — `0` veřejných DB/SSH/SIP portů.
   - Ověřit příchozí/odchozí e-mail (`SPF/DKIM/DMARC`), platné TLS certifikáty webů, příchozí hovor z veřejné sítě a první produkční stažení ISDS v `06:50` do `legal-archive`.
2. **Formální předání řízení (`SHADOW` → `LIVE`) a uzavření přístupu stavitele:**
   - Nahrát finální *As-Built* (`/srv/polarita/workspace/dukazy/blok-12/as-built-polarita-hq-20261201.md`, `0` tajemství, `0` PII) do `Vault/07-IT-a-Architektura/`.
   - Založit položku předání v `Decisions` → jednatel `1001` potvrdí přes `mutation_confirm` → `11001 ceo` přejde ze `SHADOW` do `LIVE` a předloží první provozní přehled v `#11-vedeni`.
   - Po potvrzení samostatného SSH přístupu `1001` (`wwwenda` + obnova) **trvale odstranit instalační účet a klíče stavitele** (`polarita-relay` a případné klíče stavitele v `/root/.ssh`).
3. **Zahájení provozního rytmu:**
   - Provést první dvě schvalovací okna `Decisions` (`07:30` a `16:30`) se zápisem.
