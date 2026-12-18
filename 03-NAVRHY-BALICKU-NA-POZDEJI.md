# Registr rozvojových balíčků `S1–S7` — zapracováno ve Verzi 2.0 jako `Bloky 13–19` · Polarita s.r.o.

> **Účel dokumentu:** Tento dokument byl do Verze 1.8 zásobníkem návrhů „na později“. **Ve Verzi 2.0 (`Polarita-2.0`) jsou všechny balíčky `S1–S7` zapracovány** do složky [`balicky/`](./balicky/README.md) jako samostatně spustitelné **`Bloky 13–19`** (Rozvojová Etapa II = `Bloky 13–18`, Strategická Etapa III = `Blok 19`) a tento dokument slouží jako jejich **registr**: uchovává stav každého balíčku, co u něj zbývá, a odkaz na řídicí dokument bloku. Podrobná zadání balíčků byla z tohoto dokumentu ve Verzi 2.3 odstraněna, protože je plně převzaly řídicí dokumenty bloků ve složce `balicky/`; původní znění zadání zůstává v historii repozitáře (značka `Polarita-2.2`). Balíčky rozšiřují jádro **`Etapy I: Bloky 0 – 12`** dle [`README.md`](./README.md) a navazují přímo na schválenou strukturu oddělení `11–18`, `20 ai` specialistů (`3101`–`3801`) a pevný měsíční strop `470 USD / měsíc`.
> **Právní, ceníkové a testovací minimum patří do Etapy I.** V blocích 0, 8 a 9 instalační ai ověří označené vzory směrnic, doložky o sledování zaměstnanců, záznamu GDPR, smlouvy o dílo, dohody o vozidle s obecnou odpovědností za škodu, protokolu `Break-Glass` a základního sazebníku. Texty pro veřejné použití správce po převzetí projde s advokátem a zveřejní potvrzenou verzi. Bloky 7 a 12 používají základních 20 scénářů YAML a `Promptfoo`. Sadu a referenční politiku čtou přímo z repozitáře. Balíčky `S1–S3` níže proto nepředstavují blokující předpoklad startu, nýbrž nadstavbovou automatizaci pro **Rozvojovou Etapu II**; žádný z `Bloků 13–19` se nespouští před `12/12 PASS` Go-Live Gate.
> **Co je součástí jádra Etapy I (`README` + `00` + `software/00–11`):** Vylepšení `P1–P3`, centrální Podatelna ISDS `w9bbdva` (`Po–Pá 06:50` s ověřením na `czebox.cz` a režimem `PAUSED` v neobsazené nepřítomnosti), `Elektro WMS` + `fleet-gps-bridge`, legislativní a provozní blok `M1–M4`, vzory Draivix `D1–D5` (vč. sjednocení analytiky na **`Umami` nad `PostgreSQL`** s **`0× MySQL`, `0× MongoDB`**), vlna **`N1–N8`** (*`metadata-schema-kernel`, 360° Karta spisu s tlačítky „Pracuj“, `cz-sk-registry-kernel` s DB mutexem číselných řad, `Mapy.cz` shlukování výjezdů + maticový bezkolizní kalendář zdrojů, `MIT` nástroje `AigisCode` + `polarita-ads-mcp` + `Worker/Judge worktree` + `claude-powerline-rust`, webová Kalkulačka rizik SVJ/B2B, 48h digitální převzetí šanonů a partnerský model `100 % realizace + trvalé % z MRR`*) **i kompletní komunikační a hlasová páteř `K1–K5`** (*softwarová ústředna `Asterisk` + `WebRTC` + `Linphone` se stereo nahráváním `90 dnů / LEGAL_HOLD`, lokální `WhisperX` + `Silero VAD + librosa` (`MIT / ISC`) s akustickou urgencí na `Kanálu L` a zákazem emoční analýzy zaměstnanců podle předpisů EU o umělé inteligenci, 8cestný `CaMeL` router `comm-gateway` s vrstvenou obranou `<untrusted_inbound_comm>`, interní týmová komunikace `Zulip` s tématy `POL-RRRR-NNNNN`, poštovní server `Stalwart Mail` `JMAP / IMAP IDLE / ManageSieve` a zákaznický omnichannel `Chatwoot CE` (veřejně jen widget a webhooky kanálů, vše ostatní za `Headscale VPN + oauth2-proxy`)*).
> **Zásada aktivace:** Každý balíček `S1–S7` níže je samostatně spustitelný v Etapě II / III bez nutnosti měnit organizační schémata nebo navyšovat počet `ai` agentů (`20`) či strop `470 USD / měsíc`.
> **Co znamená „zapracováno“:** Balíčky `S1–S3` jsou ve složce `balicky/` spustitelné a ověřené spuštěním; balíčky `S4–S7` jsou úplné specifikace s realizačními prompty a ověřitelnými podmínkami dokončení. Konfigurátor S3 je dostupný po přihlášení do testovacího ředitelství ve VM `polarita-hq`. Nasazení dalších částí každého balíčku dokládá jeho vlastní přejímací protokol.

---

## Přehled zapracovaných balíčků (`S1 – S7` = `Bloky 13 – 19`)

| Kód / Blok | Název balíčku | Primární oddělení a `ai` agenti | Doporučené pořadí nasazení | Původ návrhu | Stav |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`S1`** · [`Blok 13`](./balicky/S1-generator-cistopisu/README.md) | **Automatizovaný generátor PDF čistopisů smluv a protokolů (`Typst / HTML→PDF` nadstavba)** | Odd. `15` (`3501`, `3502`), Odd. `13` (`3301`), Odd. `14` (`3405`), Odd. `16` (`3602`), Odd. `18` (`3801`) | **1. (Rozvojová Etapa II — automatizace sazby nad právním minimem potvrzeným advokátem po převzetí)** | Interní audit Polarita | Spustitelné a ověřené; čeká převod potvrzeného právního minima do šablon |
| **`S2`** · [`Blok 14`](./balicky/S2-eval-suite/README.md) | **Rozšířená CI regresní sada `Eval Suite 100+` (syntetické audio stopy + webový dashboard)** | Odd. `17` (`3704`, `3705`), Odd. `15` (`3501`, `3502`) | **2. (Rozvojová Etapa II — rozšíření základních `20 YAML` testů z `Bloku 7`)** | Interní audit Polarita | Spustitelné a ověřené (`157/157`) |
| **`S3`** · [`Blok 15`](./balicky/S3-konfigurator-a-tarify/README.md) | **Interaktivní konfigurátor balíčků na klíč a rozšířená GTM kniha tarifů MRR** | Odd. `12` (`3201`, `3202`), Odd. `14` (`3402`, `3405`), Odd. `16` (`3601`) | **3. (Rozvojová Etapa II — obchodní škálování nad základním ceníkem z `Bloku 9`)** | Interní audit + vzor Draivix | Spustitelné; výchozí ceny schválil `1001` (15. 11. 2026) |
| **`S4`** · [`Blok 16`](./balicky/S4-dilensky-terminal-a-pujcovna/README.md) | **Dotykový Dílenský terminál rozváděčů (platná norma pro rozváděče nízkého napětí) + Půjčovna měřidel a elektrocentrál** | Odd. `13` (`3301`), Odd. `14` (`3401`, `3403`), Odd. `17` (`3701`) | **4. (Rozvojová Etapa II — rozšíření výroby a servisu)** | Inspirace Draivix (`Sklad a výroba` / `Projekty a servis`) | Specifikace připravená k vývoji |
| **`S5`** · [`Blok 17`](./balicky/S5-podpis-a-hlasova-recepcni/README.md) | **Dvoustranný elektronický podpis smluv (poskytovatel dle rozhodnutí `R-03`, např. `Signi / BankID`) a noční 24/7 hlasová `ai` recepční (nad `Asterisk ARI`)** | Odd. `12` (`3202`), Odd. `14` (`3405`), Odd. `16` (`3602`), Odd. `17` (`3701`) | **5. (Rozvojová Etapa II — bezpapírové uzavírání SoD a noční záchyt havárií)** | Nadstavba nad `K1–K5` + vzor Draivix (`Signi`) | Specifikace připravená k vývoji |
| **`S6`** · [`Blok 18`](./balicky/S6-ziva-prirucka-e2e/README.md) | **Samo-dokumentující E2E testy (živá příručka ze screenshotů) a 30min vývojová smyčka** | Odd. `17` (`3701`, `3702`, `3704`, `3705`) | **6. (Rozvojová Etapa II — průmyslová automatizace interního UI)** | Inspirace Draivix (`K2 Case Study` & `codex-runner`) | Specifikace připravená k vývoji |
| **`S7`** · [`Blok 19`](./balicky/S7-polarita-elektro-cloud/README.md) | **Vertikální oborový SaaS „Polarita Elektro Cloud“ (`N9` — spin-off elektro jádra)** | Odd. `11` (`3101`), Odd. `14`, Odd. `15`, Odd. `17` (`3701`–`3705`) | **7. (Strategická Etapa III — po 12–18 měs. a dosažení návrhových prahů brány `Go / No-Go`, bod `R-04`)** | Inspirace TRITON IT → Draivix (`N9`) | Architektura připravena; spuštění podmíněno bránou |

---

## Co je zapracováno a co zbývá

| Balíček · Blok | Zapracováno (od Verze 2.0) | Zbývá | Řídicí dokument |
| :--- | :--- | :--- | :--- |
| **`S1`** · `Blok 13` | Spustitelné a ověřené spuštěním: 15 šablon v 8 sestavách, vzorová data, generátor `generate_pdfs.py` (15 PDF, 69 stran, vodoznak `VZOR`), manifest pro `mutation_confirm` a testy (všechny skončí `OK`). | Převod právního minima potvrzeného advokátem po převzetí systému do šablon (nová znění posoudí `3501` a potvrdí advokát), normová revize sestavy č. 5 (`3502`) a nasazení do `sandbox_airgap`. | [`balicky/S1-generator-cistopisu/README.md`](./balicky/S1-generator-cistopisu/README.md) |
| **`S2`** · `Blok 14` | Spustitelné a ověřené spuštěním: 157 scénářů (20 základních `ES-001`–`ES-020` + 137 rozšířených, 17 se syntetickou stereo stopou), referenční politika, hodnotitel `run_eval_suite.py`, testy a trendový report; dry-run `VERIFIED_PASS 157/157`. | Úloha v `Gitea Actions` a živý běh proti `paperclip-orchestrator` (stereo stopy jsou tónové makety, ne řeč). | [`balicky/S2-eval-suite/README.md`](./balicky/S2-eval-suite/README.md) |
| **`S3`** · `Blok 15` | Spustitelné a ověřené spuštěním: `cenik.json`, cenové jádro `pricing.py` (s testy), konfigurátor, kniha tarifů MRR a kalkulační a provizní matice. | Výchozí ceny schválil `1001` dne 15. 11. 2026 beze změn. Zbývá zápis schválení do `Decisions`, porovnání cen s trhem a převod konfigurátoru do webu `polarita.cz`. | [`balicky/S3-konfigurator-a-tarify/README.md`](./balicky/S3-konfigurator-a-tarify/README.md) |
| **`S4`** · `Blok 16` | Úplná specifikace: řídicí dokument se třemi prompty, dvě schémata pro `metadata-schema-kernel`, checklist kusového ověření a předávací protokol půjčovny. | Vývoj PWA, hardware kiosku a ceník půjčovny (rozhodnutí `1001`). | [`balicky/S4-dilensky-terminal-a-pujcovna/README.md`](./balicky/S4-dilensky-terminal-a-pujcovna/README.md) |
| **`S5`** · `Blok 17` | Úplná specifikace: řídicí dokument se třemi prompty, podpisový workflow, scénář hlasové recepční a příklad konfigurace. | Výběr poskytovatele a úrovní elektronického podpisu (`3501` + `1001`), vývoj `esign-bridge` a `voice-agent`. | [`balicky/S5-podpis-a-hlasova-recepcni/README.md`](./balicky/S5-podpis-a-hlasova-recepcni/README.md) |
| **`S6`** · `Blok 18` | Úplná specifikace: řídicí dokument se třemi prompty, pravidla 30min smyčky a vzorový test `Playwright` (nespuštěn — aplikace ještě neexistuje). | Vývoj testů a generátoru příručky nad nasazeným systémem. | [`balicky/S6-ziva-prirucka-e2e/README.md`](./balicky/S6-ziva-prirucka-e2e/README.md) |
| **`S7`** · `Blok 19` | Architektura Strategické Etapy III: řídicí dokument se třemi prompty, brána `Go / No-Go`, vzor `Row-Level Security`, struktura tarifů a osnova licenčních podmínek. | Spuštění je podmíněno splněním a podpisem brány `Go / No-Go`; SaaS není spuštěn ani nabízen. | [`balicky/S7-polarita-elektro-cloud/README.md`](./balicky/S7-polarita-elektro-cloud/README.md) |

Neověřené právní a normové údaje balíčků a hodnoty čekající na rozhodnutí jednatele `1001` eviduje [`06-REGISTR-OVERENI-PRAVA-A-NOREM.md`](./06-REGISTR-OVERENI-PRAVA-A-NOREM.md).

---

## Jak balíčky aktivovat

1. Po `12/12 PASS` Go-Live Gate (`Blok 12`) zvol podle obchodních priorit blok `13–18`; doporučené pořadí je vzestupné.
2. Otevři řídicí dokument bloku ve složce [`balicky/`](./balicky/README.md) a postupuj podle jeho tří promptů; blok je uzavřen splněním všech položek kapitoly 4 (`DoD`) a zápisem do `Decisions`.
3. V chatu stačí zadat například:
   - *„Spusť `Blok 13` — nech zrevidovat šablony `S1` a nasaď generátor čistopisů.“*
   - *„Zapoj sadu `S2` (`Eval Suite 100+`) do `Gitea Actions` podle `Bloku 14`.“*
   - *„Připrav ceník ke schválení a nasaď konfigurátor podle `Bloku 15`.“*
   - *„Vyviň balíček `S4` / `S5` / `S6` podle řídicího dokumentu `Bloku 16` / `17` / `18`.“*
4. `Blok 19` (`S7`) se nespouští pokynem, ale splněním a podpisem brány `Go / No-Go`.

## Zásobník dalších návrhů (`S8+`)

Navazující rozvoj nad rámec `S1–S7` (sjednocení hlasové `ai` vrstvy `S8` — `gemini-4-live`, `Parakeet-TDT-0.6B-v3`, živá sekretářka v Kokpitu, `Scriberr` pro učebny `Moodle` a porady — a ERP/terénních/SVJ rozšíření `S9` inspirovaných architekturou Draivix a vybranými open-source repozitáři) je podrobně rozpracován krok za krokem (`M-00` až `M-24`) v dokumentu [`07-MASTER-PLAN-ROZVOJE-ERP-A-HLASOVE-KOMUNIKACE-2026.md`](./07-MASTER-PLAN-ROZVOJE-ERP-A-HLASOVE-KOMUNIKACE-2026.md). Každá vlna a jednotlivé kroky se aktivují postupným rozhodnutím jednatele `1001` v `Decisions` bez navýšení počtu `ai` (`20`) či stropu `470 USD / měsíc`.

### Hlášení chyb z aplikací Polarita

- [ ] **Návrh z 17. 12. 2026 k pozdějšímu posouzení.** Prověřit, co už pokrývají Checkmk, testy Playwright v S6, Gitea a Paperclip. Porovnat vlastní řešení s nástroji Sentry nebo GlitchTip a Jam.dev nebo Marker.io.
- [ ] Ověřit na testovací chybě automatické zachycení a seskupení výjimek na webu i serveru. Zaznamenat verzi, čas, místo chyby a identifikátor požadavku.
- [ ] Navrhnout tlačítko **Nahlásit chybu** s popisem, volitelným snímkem nebo krátkým záznamem a očištěnými údaji z konzole a sítě. Před odesláním umožnit kontrolu příloh. Vyloučit hesla, tokeny, cookies a osobní údaje.
- [ ] Ověřit předání do jednoho vývojářského úkolu s odkazem na opravu a výsledkem opakovaného testu. Při dalším výskytu téže chyby aktualizovat původní úkol. Zvážit Gitea Issues a Paperclip před zavedením další služby.

### Přeinstalace cílového produkčního NVMe serveru na Ubuntu Linux a přesun Polarity

- [ ] **Rozhodnutí z 18. 12. 2026 (čeká na pokyn jednatele po přípravě serveru).** Před přeinstalací cílového produkčního serveru zabezpečit/uchovat stávající data na sekundárním HDD (`10 TB`) a stav běžících testovacích kontejnerů, přepojit síťovou kartu ze 100 Mb/s na 1 Gb/s a zvážit zálohu napájení (UPS).
- [ ] Čistá instalace **Ubuntu Linux** přímo na cílový produkční NVMe server (`2 TB NVMe SSD` + `10 TB HDD`, `32 GiB RAM`), zprovoznění KVM (`/dev/kvm`), Incus s podporou VM (`qemu` + `swtpm` / TPM 2.0), ZFS na NVMe, Tailscale a znovupřipojení do clusteru Incus.
- [ ] Teprve po přípravě Linuxu provést ostrou zkušební obnovu celé `polarita-hq` ze vzdáleného off-site uzlu na NVMe (16–20 GiB pevné RAM, 8–10 vCPU, přezapečetění `systemd-creds` / OpenBao na nové vTPM), projít povinnou nezávislou červenou oponenturou a řízeně přepnout ostrý provoz (Tailscale, Cloudflare Tunnel, Odorik SIP); vzdálený off-site uzel zachovat výhradně jako nezávislou 3-2-1-1-0 zálohu a sekundární 10 TB HDD využít pro druhou šifrovanou kopii.

### Nový obecný GitHub projekt: univerzální firemní platforma („kontejner = kancelář“)

- [ ] **Rozhodnutí z 18. 12. 2026 (spustit po dotažení Polarity do produkčního stavu a přesunu na NVMe produkční server).** Stávající repozitář ponechat samostatně pro firmu Polarita s.r.o. a založit nový samostatný GitHub repozitář pro obecnou multi-oborovou firemní platformu (stáhnout na libovolný server, nakonfigurovat a spustit např. pro *Pekárny Chloupek* či jakoukoli jinou firmu).
- [ ] Odstranit natvrdo zadrátované názvy firmy (`polarita*`) a prostředí (`*-test`) z kontejnerů, cest, jednotek i skriptů — použít generické názvy jádrových služeb (`postgres`, `keycloak`, `openbao`, `vaultwarden`, `paperclip`, `zulip`, `stalwart-mx`, `asterisk`, `paperless`, `vikunja`, `gitea`, `checkmk`, `restic`, `caddy`, `portal`) a veškerou identitu firmy číst z jednoho manifestu (`firma.yaml`) + volitelných oborových modulů (blueprints).
- [ ] Navrhnout izolaci **každý kontejner = jedna kancelář / oddělení firmy** (vlastní výpočetní limity, síťová pravidla, oprávnění v OpenBao/Keycloaku a napojení `ai` specialistů oddělení), aby zátěž nebo úprava jednoho oddělení nemohla shodit jinou kancelář ani jádro firmy.
- [ ] Postupně a bezpečně (bez výpadku běžící Polarity) odstraňovat zbytečné tvrdé vazby na `polarita`/`-test` i při dalších úpravách kódu Polarity.

### Optimalizace rychlosti nočních záloh (`sber.py`)

- [ ] Prověřit obsah složky `paperclip` (která na Ceph HDD trvala ~62 min při kopírování `zdroje_pred_db` a výrazně prodloužila `hashovani_pred_db`), bezpečně vyčlenit nebo vyloučit pouze nepodstatné dočasné, cache a log soubory (nikdy zdrojová data ani konfiguraci) a vyhnout se zbytečnému dvojímu kopírování a hashování při zachování plné obnovitelnosti a kontroly integrity.
- [ ] Změřit zkrácení doby běhu po optimalizaci a následně po přesunu `polarita-hq` na NVMe SSD cílového produkčního serveru.
