# Bezpečnostní audit uzamčených npm závislostí (`N23`, `Polarita-4.7`, aktualizace Vlny C)

- **Datum aktualizace a ověření:** `2026-12-10` (navazuje na nález `N23` z auditu `Polarita-4.7`, str. 5 a str. 10).
- **Rozsah:** tři uzamčené stromy JavaScriptu v repozitáři (`nasazeni/test/web`, `nasazeni/test/paperclip`, `nasazeni/test/medusa`), ověření proti oficiálnímu registru npm (`npm audit`), izolované sestavení webu a read-only ověření provozních hranic běžících instancí v `polarita-hq`.
- **Klíčová zásada oddělení (přejímka `N23`):** Tento dokument přísně odděluje **(1) skutečně odstraněné zranitelnosti (remediace v lockfile)** od **(2) formální akceptace zbytkového rizika u upstream-pinned závislostí**, které v lockfile zůstávají přítomny a jsou kryty ověřitelnými provozními hranicemi do řízeného stagingového povýšení. Akceptace rizika se nikdy nevydává za odstranění závislosti.
- **Provozní pravidlo:** žádný běžící kontejner (`paperclip-test`, `medusa-test`, `reditelstvi-test`) nebyl během auditu ani nápravy restartován ani upravován za běhu.

---

## 1. Odstraněné zranitelnosti (Remediace závislostí — stav `0/0/0/0`)

### 1.1 Veřejný web (`nasazeni/test/web/package.json` a `package-lock.json`) — **ODSTRANĚNO**

- **Výchozí stav v auditu `Polarita-4.7` (str. 5):** `0 critical / 0 high / 4 moderate / 0 low` (`astro@7.4.13` -> `svgo` -> `css-select@<=6.0.0` -> `css-what@<=8.0.0`; oznámení `GHSA-4x64-245j-54h4`, `GHSA-2xp8-p559-r942`, `GHSA-9j36-46c5-8qff`).
- **Provedená náprava (Vlna C, `2026-12-10`):**
  - Povýšení `astro` z `7.4.13` na `7.4.14` v `nasazeni/test/web/package.json`.
  - Přidání deterministických `overrides` na opravené verze `"css-select": "7.0.0"` a `"css-what": "8.1.0"` a čistá regenerace `nasazeni/test/web/package-lock.json`.
  - **SHA-256 nových souborů v repozitáři:**
    - `nasazeni/test/web/package.json`: `9e4f4443c3cdf619d39432d0ca6a179bedd3bfdcfec34b565b27255e4b4cdf88`
    - `nasazeni/test/web/package-lock.json`: `da8a36f8a48f9eae8abbde2ed74688645bd2281aca0ce281aa1e2d8874ff1d38`
- **Ověření po nápravě (izolovaná dočasná kopie v `polarita-hq`, Node.js `v24.22.3`, npm `11.19.1`):**
  1. `npm audit --registry=https://registry.npmjs.org` -> **`found 0 vulnerabilities`** (`0 critical`, `0 high`, `0 moderate`, `0 low`).
  2. `npm ci --ignore-scripts --no-audit --no-fund --registry=https://registry.npmjs.org` -> úspěšná čistá instalace `204` balíčků (shodný režim jako `nasazeni/test/web/sestav.sh`).
  3. `ASTRO_TELEMETRY_DISABLED=1 npm run build` -> **`14 page(s) built in 3.23s`**, `0` chyb, `0` varování (`llms.txt`, `llms-full.txt`, `sitemap.xml`, `robots.txt` i e-shop `/obchod/` bez chyb).
  4. `python3 over.py dist src/cenik-verejny.json` -> exit `0` (`Astro zveřejnilo 3 tarify podle schváleného ceníku, všechny podstránky, FAQ, články a GEO soubory.`).

---

## 2. Formální akceptace zbytkového rizika (NEJDE o odstranění závislosti)

> **Výslovné upozornění:** U níže uvedených dvou upstream aplikací (`Paperclip` a `MedusaJS`) **zůstávají uzamčené závislosti v lockfile beze změny**, takže `npm audit` nad jejich lockfile nadále hlásí níže uvedené počty položek. Do provedení řízené aktualizace ve stagingovém servisním okně se uplatňuje **formální, časově a technicky podmíněná akceptace rizika** podložená read-only ověřenými provozními hranicemi z `2026-12-10`.

### 2.1 Shoda uzamčených lockfile s nasazenými kontejnery (read-only ověřeno `2026-12-10`)

| Aplikace | Kontejner | Lockfile v repozitáři | Nasazený lockfile | SHA-256 | Shoda | Režim uzavření |
| :--- | :--- | :--- | :--- | :--- | :---: | :--- |
| Veřejný web | `reditelstvi-test` (statický build) | `nasazeni/test/web/package-lock.json` | cílový build Vlny C (`Polarita-4.7`) | `da8a36f8a48f9eae8abbde2ed74688645bd2281aca0ce281aa1e2d8874ff1d38` | připraveno | **Odstraněno (`0/0/0/0`)** |
| Paperclip | `paperclip-test` | `nasazeni/test/paperclip/package-lock.json` | `/opt/paperclip/current/package-lock.json` | `e68f0f68beaa9eb29ae22be8c02f328ba954dae03298603431f88c3d0a3aa1c6` | **100 %** | **Formální akceptace rizika** |
| MedusaJS | `medusa-test` | `nasazeni/test/medusa/package-lock.json` | `/opt/medusa/current/package-lock.json` | `cfb8528528f2a8a47621d4305a554b4f629ee6dbd05de51494490eb4e316a604` | **100 %** | **Formální akceptace rizika** |

### 2.2 Paperclip (`@paperclipai/server@2026.1117.0`, Linux `x86_64`, Node.js `v24.22.3`)

- **Aktuální stav lockfile (neodstraněno):** `2 critical`, `5 high`, `2 moderate`, `1 low` (audit `Polarita-4.7`, str. 5; reference `nasazeni/test/paperclip/package-lock.json` ř. `4281–4286` pro `better-auth@1.7.2`). Více položek náleží témuž řetězci závislostí.

| Balíček | Uzamčená verze | Závažnost / GHSA | Opraveno od | Řetězec závislostí | Ověřená provozní hranice (read-only `2026-12-10`) |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `better-auth` | `1.7.2` | **Critical** `GHSA-965c-763c-88jm`, **High** `GHSA-r4xp-prcw-77qf` | `>=1.7.7` | `@paperclipai/server` (pevně uzamčeno `1.7.2`) | 1) **Síťová izolace:** Paperclip je směrován výhradně přes interní Tailnet na portu `8445` (`nasazeni/test/hrana/Caddyfile:114` `@paperclip header_regexp Host ^[a-z0-9.-]+[.]ts[.]net:8445$`, `tailscale serve status` = `tailnet only`), není vystaven přes Cloudflare Tunnel.<br>2) **Vypnuté zranitelné moduly:** kontrola `/opt/paperclip/current/node_modules/@paperclipai/server/dist/auth/better-auth.js` potvrdila `0` výskytů `oAuthProxy`, `magicLink` i `socialProviders`; zapnuto je pouze `emailAndPassword` s `disableSignUp: config.authDisableSignUp`. |
| `cross-spawn` | `7.0.6` | **Critical** `GHSA-ghv9-86vm-4v8m`, **High** `GHSA-m6qr-m48x-3xhh`, **High** `GHSA-w3gc-668g-rf8f` | `>=7.1.1` | `@modelcontextprotocol/sdk` (`^7.0.5`), `execa` (`^7.0.3`) | **Platforma Linux `x86_64` (Windows N/A):** `uname -sm` v `paperclip-test` = `Linux x86_64`. Všechna tři GHSA se týkají výhradně zpracování dávkových souborů Windows (`cmd.exe`). |
| `zod` | `4.1.11` (vnořená kopie), `4.6.7` (hlavní) | **High** `GHSA-mrhx-c7xc-m3w5` | `>=4.6.6` | Hlavní `@paperclipai/server` používá opravený `zod@4.6.7`; pouze vnořený `@vercel/cli-config` drží `4.1.11` | **Hlavní runtime je již opraven:** `/opt/paperclip/current/node_modules/zod/package.json` hlásí `"version": "4.6.7"`; `@vercel/cli-config` se v provozu Polarity nespouští. |

- **Spouštěč příští aktualizace (odstranění závislosti ve stagingu):**
  - Povýšení `@paperclipai/server` na `>=2026.1207.0` (`better-auth >= 1.7.16`, `cross-spawn >= 7.1.1`) v řízeném servisním okně: záloha databáze `db_paperclip`, regenerace `nasazeni/test/paperclip/package-lock.json`, ověření `drizzle` migrací ve staging kopii, regresní zkouška přihlášení (`zkouska_vpn.py`) a kontrolní `npm audit` s nulovým počtem `critical/high`. Horký zásah do běžících `node_modules` je zakázán kvůli binární/schématové vazbě `@better-auth/drizzle-adapter`.

### 2.3 MedusaJS (`@medusajs/medusa@2.23.0`, Linux `x86_64`)

- **Aktuální stav lockfile (neodstraněno):** `0 critical`, `1 high`, `65 moderate`, `1 low` (audit `Polarita-4.7`, str. 5; reference `nasazeni/test/medusa/package-lock.json` ř. `8445–8450` pro `dompurify@3.4.17`).

| Balíček | Uzamčená verze | Závažnost / GHSA | Opraveno od | Řetězec závislostí | Ověřená provozní hranice (read-only `2026-12-10`) |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `dompurify` | `3.4.17` | **High** `GHSA-hrxw-jjj6-2g2j` (obcházení `SAFE_FOR_TEMPLATES` přes vnořený `<form>`) | `>=3.5.0` | `@medusajs/cloud` (pevně uzamčeno `3.4.17`) | 1) **Blokace administrace na veřejné hraně (`HTTP 403`):** přímý dotaz na veřejnou hranu vrátil `https://www.polarita.cz/admin -> 403` a `https://www.polarita.cz/app -> 403`.<br>2) **Pouze JSON Store API:** veřejný e-shop (`obchod/nakup.js`) komunikuje výhradně přes `/store/*` JSON API a nepoužívá hostované šablony `@medusajs/cloud` ani režim `SAFE_FOR_TEMPLATES`. |

- **Spouštěč příští aktualizace (odstranění závislosti ve stagingu):**
  - Vydání upstreamu `@medusajs/medusa` / `@medusajs/cloud` s `dompurify >= 3.5.0` (k datu ověření i `@medusajs/cloud@2.23.2` stále uzamyká `3.4.17`), případně otestování `overrides` v čistém staging sestavení `nasazeni/test/medusa/sestav.sh`, následované `npm audit` a kompletní regresí objednávkového toku (`objednavka.py`, `prohlizec_obchodu.py`).

---

## 3. Ověřitelný kontrolní seznam příkazů (Read-Only Boundary & Remediation Proofs)

Každý auditor může opakovatelně a bez zásahu do živého provozu ověřit všechny výše uvedené důkazy:

```bash
# 1. Veřejný web — kontrola 0 zranitelností a úplného 14stránkového sestavení (v izolované kopii)
npm ci --ignore-scripts --no-audit --no-fund --registry=https://registry.npmjs.org
npm audit --registry=https://registry.npmjs.org
ASTRO_TELEMETRY_DISABLED=1 npm run build
python3 over.py dist src/cenik-verejny.json

# 2. Paperclip — shoda lockfile, Linux x86_64, opravený hlavní zod a vypnuté OAuth/MagicLink pluginy
incus exec -T paperclip-test -- uname -sm
incus exec -T paperclip-test -- sha256sum /opt/paperclip/current/package-lock.json
incus exec -T paperclip-test -- python3 -c 'import json; print(json.load(open("/opt/paperclip/current/node_modules/zod/package.json"))["version"])'
incus exec -T paperclip-test -- grep -cE 'oAuthProxy|magicLink|socialProviders' /opt/paperclip/current/node_modules/@paperclipai/server/dist/auth/better-auth.js
tailscale serve status

# 3. MedusaJS — shoda lockfile a blokace /admin a /app na veřejné hraně (HTTP 403)
incus exec -T medusa-test -- sha256sum /opt/medusa/current/package-lock.json
curl -sk -o /dev/null -w '/admin -> %{http_code}\n' https://www.polarita.cz/admin
curl -sk -o /dev/null -w '/app -> %{http_code}\n' https://www.polarita.cz/app
```

---

## 4. Souhrnná matice stavu (`Polarita-4.7` · Vlna C)

| Komponenta | Stav `npm audit` (`Crit / High / Mod / Low`) | Klasifikace řešení | Zásah do živých kontejnerů |
| :--- | :---: | :--- | :---: |
| **Veřejný web** (`nasazeni/test/web`) | **`0 / 0 / 0 / 0`** | **Remediace (závislost odstraněna a ověřena buildem + `over.py`)** | žádný (čisté vydání v repozitáři) |
| **Paperclip** (`paperclip-test`) | `2 / 5 / 2 / 1` *(upstream-pinned)* | **Formální akceptace rizika** (Tailnet-only `:8445`, `oAuthProxy`/`magicLink`/`socialProviders` = `0`, Linux `x86_64`, hlavní `zod@4.6.7`) | žádný (naplánováno do servisního okna `@paperclipai/server >= 2026.1207.0`) |
| **MedusaJS** (`medusa-test`) | `0 / 1 / 65 / 1` *(upstream-pinned)* | **Formální akceptace rizika** (`/admin` a `/app` `HTTP 403` na veřejné hraně, veřejný web používá jen `/store/*` JSON) | žádný (čeká na upstream `dompurify >= 3.5.0` + staging regresi) |
