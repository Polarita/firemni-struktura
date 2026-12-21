# Telefonní ústředna Polarita s.r.o. (Asterisk 22 — Ostrý interní provoz)

> **Stav:** **LIVE — OSTRÝ INTERNÍ I VEŘEJNÝ PROVOZ (Tailscale + Odorik SIP Trunk)** · nasazeno přes [zapni-asterisk.py](./zapni-asterisk.py), [zapni-odorik-trunk.py](./zapni-odorik-trunk.py) a samoobslužný portál [polarita-muj-profil.py](./polarita-muj-profil.py).
> **Jednotný 4místný číslovací plán:** Každé vnitřní číslo v ústředně je přísně **4místné (`1000–9999`)** a je 1:1 sjednoceno s firemním osobním číslem zaměstnanců i všech 20 `ai` kolegů (`3101`–`3801`).

---

## 0. Veřejná telefonní čísla Polarita s.r.o. (Praha `CZ-101` · Odorik SIP Trunk)

| Veřejné telefonní číslo | Odorik linka | Název linky | Interní cíl v Asterisku | Směrování a odchozí volba |
| :--- | :---: | :--- | :---: | :--- |
| **`+420 217 217 313`** | `796321` | **Jednatel** | **`1001`** (`7011`) | Příchozí: stereo záznam → zvoní `1001` (25 s, štítek *Jednatel*) → schránka `1001`. Odchozí: výchozí CLIP nebo prefix **`*1` + číslo**. |
| **`+420 217 217 314`** | `796322` | **Recepce** | **`1000`** (`3602`) | Příchozí: směruje na `1000` (ve dne `1001`, mimo prac. dobu noční `ai` recepční `3602` z `M-10`). Odchozí: prefix **`*2` + číslo**. |
| **`+420 217 217 315`** | `796323` | **Servis** | **`9900`** / **`7014`** | Příchozí: stereo záznam → zvoní `1001` (25 s, štítek *Servis*) → schránka `9014` (připraveno pro 24/7 `P1` dispečink z `M-11`). Odchozí: prefix **`*3` + číslo**. |

* **Odchozí volání z Linphone (`1001`):** libovolné 9místné české číslo (`XXXXXXXXX`) nebo mezinárodní (`+420...` / `00...`) odchází automaticky přes linku **Jednatel (`+420 217 217 313`)** se stereo záznamem; prefixy **`*1` / `*2` / `*3`** volí odchozí číslo.
* **Bezpečnost SIP Trunku:** `asterisk-test` se registruje **výhradně odchozím spojením** na `sip.odorik.cz:6688` (oddělený transport `5062`, přísný egress whitelist v `/etc/polarita/zones.nft` a NAT `/etc/polarita/asterisk-odorik.nft`, **0 veřejných příchozích portů**). SIP hesla jsou uložena výhradně šifrovaně v `/etc/polarita/asterisk/odorik-creds.cred` (`systemd-creds`, `0600`).

---

## 1. Sjednocený 4místný telefonní seznam Polarita s.r.o.

| Rozsah | Skupina | Pravidlo a význam |
| :--- | :--- | :--- |
| **`1000`** | **Hlavní recepce firmy** | Obecná linka firmy (`MixMonitor` stereo → vyzvání `1001` 20 s → celofiremní záznamník `9999`). Veřejná DDI koncovka `...00`. |
| **`1001`–`1099`** | **Kmenoví živí zaměstnanci (`STAT`, `EMP`)** | `1001` Václav Šercl (`STAT-1001`), `1002`–`1099` kmenoví zaměstnanci centrály `CZ-101`. Přesně odpovídá 100číselnému veřejnému DDI bloku (`...00`–`...99`). |
| **`2000`–`2999`** | **Budoucí pobočky (`CZ-102`+)** | Rezerva pro další pobočky a provozovny. |
| **`3000`, `3101`–`3899`** | **`ai` zaměstnanci (`3KPP`)** | `3000` obecná linka `ai` recepce (`→ 3602`); `3101`–`3801` přímé linky všech 20 `ai` kolegů podle kanceláří `11`–`18` (osobní diktát se stereo záznamem, připraveno pro živý hlas). |
| **`4000`–`4999`** | **Rezerva** | Budoucí projekty, dceřiné firmy a nová `ai` oddělení (`19`+). |
| **`5001`–`5999`** | **Brigádníci (`BRI`) a externí partneři (`SUB`)** | `5001`–`5499` brigádníci (`BRI`), `5501`–`5999` externí partneři / OSVČ (`SUB`). |
| **`6001`–`6999`** | **Zařízení a prostory** | `6001`–`6099` brány/vrátníky, `6101`–`6199` dílny, sklady, zasedací místnosti. |
| **`7011`–`7018`** | **Skupinové linky kanceláří (`11`–`18`)** | Volání celé kanceláři; při nepřijetí spadne do záznamníku téže kanceláře (`9011`–`9018`). |
| **`8000`, `8011`–`8018`** | **Konferenční místnosti (`ConfBridge`)** | `8000` celofiremní porada, `8011`–`8018` porady jednotlivých kanceláří `11`–`18`. |
| **`9000`–`9999`** | **Servis a záznamníky** | `9000` echo test · `9001` vlastní schránka · `9002` poslech `9999` · `9011`–`9018` záznamníky kanceláří `11`–`18` · `9099` interní dohled · `9900` rezerva pohotovost 24/7 · **`9999` společný firemní záznamník**. |

### Tabulka kanceláří (`70xx` / `80xx` / `90xx`)

| Kancelář | Oddělení | Skupinová linka | Porada (`ConfBridge`) | Záznamník / diktát | `ai` kolegové (`3KPP`) |
| :---: | :--- | :---: | :---: | :---: | :--- |
| **11** | Vedení společnosti | `7011` | `8011` | `9011` | `3101` Marek Kovář (`ceo`) |
| **12** | Marketing a obsah | `7012` | `8012` | `9012` | `3201` Tomáš Dvořák, `3202` Klára Novotná |
| **13** | E-shop, obchod a logistika | `7013` | `8013` | `9013` | `3301` Jakub Černý, `3302` Petra Veselá |
| **14** | Elektro, projekce, revize, Akademie | `7014` | `8014` | `9014` | `3401` Pavel Horák, `3402` Radek Beneš, `3403` Lukáš Král, `3404` Martin Pokorný, `3405` Lucie Krejčová |
| **15** | Právo, legislativa a normy | `7015` | `8015` | `9015` | `3501` Tereza Jelínková, `3502` Zdeněk Fiala |
| **16** | Finance, fakturace a kancelář | `7016` | `8016` | `9016` | `3601` Eva Kučerová, `3602` Anna Sedláčková |
| **17** | IT, vývoj a kyberbezpečnost | `7017` | `8017` | `9017` | `3701` Ondřej Němec, `3702` Filip Urban, `3703` Michal Vlček, `3704` Roman Hájek, `3705` Viktor Šimek |
| **18** | Lidé, HR, BOZP a terén | `7018` | `8018` | `9018` | `3801` Šárka Benešová |

---

## 2. Architektura a bezpečnostní parametry

- **Kontejner:** `asterisk-test` na `polarita-hq` (`10.239.32.28`, síť `app_internal`, `boot.autostart=true`, `limits.memory=512MiB`, `limits.processes=512`).
- **Síťová izolace (Tailscale-only):** Porty SIP `5060` (`UDP/TCP`) a RTP `10000–10040` (`UDP`, `rtpstart=10000`, `rtpend=10038`) jsou zpřístupněny výhradně přes Tailscale rozhraní `ts-reditelstvi` (`100.111.119.111` / `firma.polarita.cz`). **0 veřejných internetových SIP/RTP portů.**
- **SDP NAT & kodeky:** šablona endpointu `polarita-ep` vynucuje `media_address=100.111.119.111`, `rtp_symmetric=yes`, `force_rport=yes`, `rewrite_contact=yes`; aktivní kodeky `opus`, `alaw`, `ulaw` + překlad `codec_gsm.so`, `codec_g722.so`, `codec_a_mu.so`, `codec_resample.so`.
- **Šifrovaná tajemství:** Všechna SIP hesla a PINy hlasových schránek jsou uloženy výhradně šifrovaně v `/etc/polarita/asterisk/sip-creds.cred` (`systemd-creds`, `0600`).
- **Nastavení telefonu 1 QR kódem:** Každý zaměstnanec a partner si po přihlášení přes Keycloak SSO otevře `https://firma.polarita.cz/` a vygeneruje jednorázový 5minutový *burn-after-read* QR kód (`python3-segno` + `transient_provisioning=1`) pro **Linphone**.
- **Záznam hovorů a soukromí:** Nahrávky v `/var/spool/asterisk/monitor/` běží ve stereu (`-in.wav` / `-out.wav`); interní hovory ani kanál zaměstnance nikdy nepodléhají emoční analýze.

---

## 3. Živý hlasový tok jednatele, sdílená paměť a zpětná volání (`polarita-agent-callback`)

- **Kontext zpětného volání v dialplánu (`/etc/asterisk/extensions_voice_agent.conf`):** Kontext `[polarita-agent-callback]` přijímá interně vygenerované `.call` žádosti ze služby `polarita-voice-hub` (`10.239.32.1:18212`), spouští stereo záznam `MixMonitor` (`polarita-cb-${AGENT_ID}-...`) a spojuje hovor přes `AudioSocket` s `voice-agent` (`10.239.32.29:9092`) pod UUID `0000<agent>-0000-4000-8005-<hex12>`.
- **Decoupled Initiation:** Odchozí zpětné volání nikdy nepřijímá libovolné telefonní číslo — cílovou linku/zálohu `PJSIP` bere `polarita_voice_hub.py` výhradně z aktuálního ověřeného účtu `STAT` v Keycloaku a `/etc/polarita/voice-hub/prijemci.json`.
- **Sdílená paměť a detailní tok:** Kompletní popis izolovaného kontejneru `memory` (`10.239.32.30`), nástrojů `get_recent_executive_activity` / `create_or_update_voice_case`, stavového stroje `polarita_vlna34.voice_callbacks` a Telegram potvrzení `VOICE_BRIEF` je uveden v [SDILENA-PAMET-A-HLASOVY-TOK-2026.md](../../docs/SDILENA-PAMET-A-HLASOVY-TOK-2026.md).
