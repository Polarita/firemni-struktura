# Bezpečnostní audit uzamčených npm závislostí (`N23`, `Polarita-4.6`)

- **Datum kontroly:** `2026-12-09`
- **Rozsah:** read-only porovnání tří uzamčených lockfile v repozitáři (`nasazeni/test/{paperclip,medusa,web}/package-lock.json`) proti nasazeným instancím `paperclip-test` a `medusa-test` uvnitř `polarita-hq` a dotaz na oficiální bezpečnostní registr npm (`/-/npm/v1/security/advisories/bulk`).
- **Zásada:** žádný živý kontejner nebyl restartován ani upravován za běhu; všechny cílené aktualizace vyžadují řízenou přestavbu v okně údržby s následnou regresí přihlášení a objednávkového toku.

## 1. Shoda nasazených lockfile s repozitářem

| Aplikace | Kontejner | Lockfile v repozitáři | Nasazený lockfile | SHA-256 | Shoda |
| :--- | :--- | :--- | :--- | :--- | :---: |
| Paperclip | `paperclip-test` | `nasazeni/test/paperclip/package-lock.json` | `/opt/paperclip/current/package-lock.json` | `e68f0f68beaa9eb29ae22be8c02f328ba954dae03298603431f88c3d0a3aa1c6` | **100 %** |
| MedusaJS | `medusa-test` | `nasazeni/test/medusa/package-lock.json` | `/opt/medusa/current/package-lock.json` | `cfb8528528f2a8a47621d4305a554b4f629ee6dbd05de51494490eb4e316a604` | **100 %** |
| Veřejný web | `reditelstvi-test` | `nasazeni/test/web/package-lock.json` | statický build Astro | — | **0 nálezů** |

## 2. Přesné nasazené verze, opravené rozsahy a dosažitelnost

### 2.1 Paperclip (`@paperclipai/server@2026.1117.0`, Linux `x86_64`, Node.js `v24.22.3`)

Souhrn hlášení registru npm pro přímé i tranzitivní balíčky: `2 critical`, `4 high`, `1 moderate`, `2 low` (včetně závislých balíčků).

| Balíček | Nasazená verze | Závažnost / GHSA | Zranitelný rozsah -> opraveno od | Závislostní cesta | Dosažitelnost v provozu Polarity |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `better-auth` | `1.7.2` | **Critical** `GHSA-965c-763c-88jm` (OAuth state jako Magic Link), **High** `GHSA-r4xp-prcw-77qf` (OAuth Proxy) | `>=1.4.0-beta.18 <1.7.7` -> `>=1.7.7` | `@paperclipai/server` (pevně uzamčeno `1.7.2`) | **NEDOSAŽITELNÉ.** Kontrola `/opt/paperclip/current/node_modules/@paperclipai/server/dist/auth/better-auth.js` potvrdila, že Paperclip zapíná výhradně `emailAndPassword` (`PAPERCLIP_AUTH_DISABLE_SIGN_UP=true` po ověření správce) a volitelně `workspaceLoginHandoffPlugin`. Pluginy `oAuthProxy` ani `magicLink` ani externí `socialProviders` nejsou registrovány. Navíc instance `paperclip-test` není vystavena do veřejného internetu (vyloučena z Cloudflare Tunnel, dostupná jen přes interní VPN na portu `8445`). |
| `cross-spawn` | `7.0.6` | **Critical** `GHSA-ghv9-86vm-4v8m`, **High** `GHSA-m6qr-m48x-3xhh`, **High** `GHSA-w3gc-668g-rf8f` | `>=7.0.0 <7.1.1` -> `>=7.1.1` | `@modelcontextprotocol/sdk` (`^7.0.5`), `execa` (`^7.0.3`) | **NEDOSAŽITELNÉ na Linuxu.** Všechna tři upozornění se týkají výhradně spouštění dávkových souborů a escapování argumentů v prostředí Windows (`cmd.exe`). Kontejner `paperclip-test` běží na Linuxu (`x86_64`). |
| `zod` | `4.1.11` (vnořená kopie), `4.6.7` (hlavní) | **High** `GHSA-mrhx-c7xc-m3w5` (vyčerpání paměti nad nadměrnými kolekcemi) | `<4.6.6` -> `>=4.6.6` | Hlavní `@paperclipai/server` používá opravený `zod@4.6.7`; pouze vnořený `@vercel/cli-config` uzamyká `4.1.11` | **NEDOSAŽITELNÉ v běhu serveru.** Hlavní aplikační vrstva `@paperclipai/server` již běží na opraveném balíčku `zod@4.6.7`; `@vercel/cli-config` se v provozu Polarity nepoužívá. |

**Bezpečný postup aktualizace Paperclipu:**
- Upstream `@paperclipai/server@2026.1207.0` již povýšil `better-auth` na `1.7.16` (opravuje obě GHSA `better-auth`) a `zod` na `^4.6.6`.
- Bezpečná náprava vyžaduje řízený bump `@paperclipai/server` v `nasazeni/test/paperclip/package.json`, regeneraci `package-lock.json` (současně povýší `cross-spawn` na `>=7.1.1` v rámci semver `^7.0.5`), zálohu databáze `db_paperclip`, ověření `drizzle` migrací ve staging kopii a zopakování přihlašovacího testu (`zkouska_vpn.py` / `npm audit`). Horké přepsání `node_modules` v běžícím kontejneru by porušilo kompatibilitu `@better-auth/drizzle-adapter`.

### 2.2 MedusaJS (`@medusajs/medusa@2.23.0`)

Souhrn hlášení registru npm: `0 critical`, `1 high`, `4 moderate`, `1 low`.

| Balíček | Nasazená verze | Závažnost / GHSA | Zranitelný rozsah -> opraveno od | Závislostní cesta | Dosažitelnost v provozu Polarity |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `dompurify` | `3.4.17` | **High** `GHSA-hrxw-jjj6-2g2j` (obcházení `SAFE_FOR_TEMPLATES` přes vnořený element `<form>`) | `<3.5.0` -> `>=3.5.0` | `@medusajs/cloud` (pevně uzamčeno `3.4.17`) | **NEDOSAŽITELNÉ ve veřejném e-shopu.** Veřejný storefront komunikuje pouze se `/store/*` JSON API přes Caddy; administrace `/app/*` a `/admin/*` je na veřejné hraně blokována `HTTP 403` a Polarita nevyužívá hostované šablony `@medusajs/cloud` ani volbu `SAFE_FOR_TEMPLATES`. |

**Bezpečný postup aktualizace Medusy:**
- I nejnovější upstream `@medusajs/cloud@2.23.2` k datu auditu stále uzamyká `dompurify: 3.4.17`.
- Bezpečná náprava: sledovat vydání `@medusajs/medusa` s `dompurify >= 3.5.0` (případně otestovat `overrides` v čistém staging sestavení `sestav.sh`), zopakovat `npm audit` a projít kompletní přihlašovací i objednávkový tok (`objednavka.py`, `prohlizec_obchodu.py`).

### 2.3 Veřejný web (`nasazeni/test/web/package-lock.json`)

- Registr npm vrací **0 upozornění** (`0 critical`, `0 high`, `0 moderate`, `0 low`). Bez nutnosti zásahu.

## 3. Verdikt pro vydání `Polarita-4.6` (Vlna B)

- Žádné z hlášených kritických ani vysokých upozornění v `paperclip-test` a `medusa-test` není v současné konfiguraci Polarity dosažitelnou zranitelností ze sítě.
- Stav je zdokumentován včetně přesných otisků lockfile, příčinných řetězců a řízeného plánu aktualizace v samostatném servisním okně bez rizika rozbití běžících instancí.
