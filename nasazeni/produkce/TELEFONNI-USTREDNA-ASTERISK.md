# Telefonní ústředna Polarita s.r.o. (Asterisk 22 — Ostrý interní provoz)

> **Stav:** **LIVE — OSTRÝ INTERNÍ PROVOZ (Tailscale-only)** · nasazeno přes [zapni-asterisk.py](./zapni-asterisk.py) a samoobslužný portál [polarita-muj-profil.py](./polarita-muj-profil.py).
> **Jednotný 4místný číslovací plán:** Každé vnitřní číslo v ústředně je přísně **4místné (`1000–9999`)** a je 1:1 sjednoceno s firemním osobním číslem zaměstnanců i všech 20 `ai` kolegů (`3101`–`3801`).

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
- **Síťová izolace (Tailscale-only):** Porty SIP `5060` (`UDP/TCP`) a RTP `10000–10040` (`UDP`, `rtpstart=10000`, `rtpend=10038`) jsou zpřístupněny výhradně přes Tailscale rozhraní `ts-reditelstvi` (`100.111.119.111` / `reditelstvi.polarita.cz`). **0 veřejných internetových SIP/RTP portů.**
- **SDP NAT & kodeky:** šablona endpointu `polarita-ep` vynucuje `media_address=100.111.119.111`, `rtp_symmetric=yes`, `force_rport=yes`, `rewrite_contact=yes`; aktivní kodeky `opus`, `alaw`, `ulaw` + překlad `codec_gsm.so`, `codec_g722.so`, `codec_a_mu.so`, `codec_resample.so`.
- **Šifrovaná tajemství:** Všechna SIP hesla a PINy hlasových schránek jsou uloženy výhradně šifrovaně v `/etc/polarita/asterisk/sip-creds.cred` (`systemd-creds`, `0600`).
- **Nastavení telefonu 1 QR kódem:** Každý zaměstnanec a partner si po přihlášení přes Keycloak SSO otevře `https://reditelstvi.polarita.cz/muj-profil` a vygeneruje jednorázový 5minutový *burn-after-read* QR kód (`python3-segno` + `transient_provisioning=1`) pro **Linphone**.
- **Záznam hovorů a soukromí:** Nahrávky v `/var/spool/asterisk/monitor/` běží ve stereu (`-in.wav` / `-out.wav`); interní hovory ani kanál zaměstnance nikdy nepodléhají emoční analýze.
