# Centrální registr pravidelných hlídek (`Paperclip Routines`) · Polarita s.r.o.

Tento dokument definuje jednotný provozní standard a centrální evidenci všech automaticky plánovaných hlídek všech 20 `ai` agentů (`11001`–`18001`) v ostrém režimu **`LIVE`**.

## 1. Zásady správného fungování (AgentOps & FinOps standard)

1. **Zákaz slepých `heartbeat` timerů (`heartbeat.enabled = false`):**
   - Žádný z 20 `ai` agentů se nebudí naslepo každých X minut kvůli dotazu *„mám něco dělat?“* (eliminace prázdného pálení tokenů — *Empty Queue Burn*).
   - Agenti se budí výhradně **událostně** (nový přiřazený úkol, zmínka, alert z `Checkmk` / `comm-gateway`) nebo **cílenou plánovanou rutinou**.
2. **Jediný technický zdroj pravdy = `Paperclip Routines` (`db_paperclip`):**
   - Každá pravidelná hlídka je zavedena jako pojmenovaná, verzovaná rutina v tabulkách `routines` + `routine_triggers` (pásmo `Europe/Prague`, politika `concurrencyPolicy = coalesce_if_active`, `catchUpPolicy = skip_missed`) s auditovanou historií běhů `routine_runs`.
   - Mimo centrální registr nesmí běžet žádný soukromý cron ani skrytý timer.
3. **Jediný centrální správce evidence všech hlídek = Oddělení 17 (`17005 Viktor Šimek`, `ai-provoz`):**
   - `17005 Viktor Šimek` má v hostitelské bráně `polarita-agent-brana` exkluzivní (spolu s `11001 Marek Kovář`) **read-only MCP nástroj `rutiny`** napojený přes read-only PostgreSQL roli `brana_ro` přímo na `db_paperclip`.
   - Každý pracovní den v **`06:50`** (`HLIDKA-17005-DENNI-REGISTR`) provádí živý audit `rutiny.audit_overview`:
     - kontroluje stav všech aktivních rutin napříč odděleními `11`–`18` a výsledky jejich posledních běhů,
     - ověřuje, že `blind_heartbeats_enabled == 0` (žádný zapnutý slepý timer),
     - hlídá **Circuit Breaker** (`circuit_breaker_alerts` — při `≥ 2` selháních téže rutiny za 7 dnů eskaluje na `11001` a navrhuje pozastavení rutiny do opravy),
     - hlídá čerpání měsíčních rozpočtů všech 20 `ai` agentů proti stropu `470 USD / měsíc`.
   - Plný záznam ukládá do `#17-it-secops` (téma `provoz`) a 1řádkový souhrn do `#general` (téma `provoz`).
4. **Bezduplicitní vazba na ranní Denní přehled (`16002 Anna Sedláčková`):**
   - `16002 Anna Sedláčková` v **`07:00`** (`HLIDKA-16002-RANNI-PREHLED`) přebírá z `#general` 1řádkový stav registru od `17005` a zařazuje jej do ranního **Denního přehledu** pro jednatele (`1001`) a `ceo` (`11001`) — nic se neeviduje dvakrát.

---

## 2. Aktivní 1. vlna plánovaných rutin (`Europe/Prague`)

| Kód rutiny | Agent (Oddělení) | Rozvrh (`Europe/Prague`) | Používané živé MCP aplikace | Výstupní kanál (`Zulip`) |
| :--- | :--- | :--- | :--- | :--- |
| `HLIDKA-18001-DENNI` | `18001` Šárka Benešová (`18`) | Po–Pá `06:40` (`40 6 * * 1-5`) | `moodle`, `traccar`, `zulip` | `#18-hr-a-teren` (`provoz`) |
| `HLIDKA-17005-DENNI-REGISTR` | **`17005` Viktor Šimek (`17`)** | Po–Pá `06:50` (`50 6 * * 1-5`) | **`rutiny`**, `zulip` | `#17-it-secops` + 1 řádek `#general` (`provoz`) |
| `HLIDKA-16002-RANNI-PREHLED` | `16002` Anna Sedláčková (`16`) | Po–Pá `07:00` (`0 7 * * 1-5`) | `zulip`, `chatwoot`, `paperless`, `vikunja` | `#16-finance-a-kancelar` (`provoz`) |
| `HLIDKA-14004-AKADEMIE` | `14004` Martin Pokorný (`14`) | Po–Pá `08:00` (`0 8 * * 1-5`) | `moodle`, `zulip` | `#14-elektro-a-zakazky` (`provoz`) |
| `HLIDKA-13001-ESHOP-PODPORA` | `13001` Jakub Černý (`13`) | Po–Pá `08:30` a `15:00` (`30 8 * * 1-5`, `0 15 * * 1-5`) | `medusa`, `chatwoot`, `zulip` | `#13-eshop-a-nakup` (`provoz`) |
| `HLIDKA-12001-TYDENNI-ANALYTIKA` | `12001` Tomáš Dvořák (`12`) | Pondělí `08:30` (`30 8 * * 1`) | `umami`, `zulip` | `#12-marketing` (`provoz`) |
| `HLIDKA-17005-TYDENNI-AUDIT` | **`17005` Viktor Šimek (`17`)** | Pátek `15:00` (`0 15 * * 5`) | **`rutiny`**, `vault`, `zulip` | `#17-it-secops` + souhrn `#general` (`provoz`) |

---

## 3. Správa a rozšiřování registru

- **Nasazení / aktualizace (idempotentní):** `python3 /srv/polarita/infra/produkce/zapni-ai-oddeleni.py --routines --skip-tools --skip-live-patch --no-resume` (zdroj: `nasazeni/produkce/zapni-ai-oddeleni.py`).
- **Zavedení nové rutiny:** každá nová pravidelná rutina se přidává výhradně přes `zapni-ai-oddeleni.py` (zapsáno v Gitu + zrcadleno ve Vaultu v `00-Meta/registr-pravidelnych-hlidek.md`) po schválení jednatelem `1001`, aby ji `17005` okamžitě viděl v živém registru `rutiny`.
- **Zákaz obcházení RBAC:** `rutiny` je v `polarita-agent-brana` zpřístupněno výhradně pro `17005` a `11001` (ostatní agenti v oddělení `17` i ostatních odděleních dostávají deterministicky `FORBIDDEN`); `moodle` (jen čtení) je jmenovitě povoleno také pro `14004` (`skolitel`) bez rozšíření pro zbytek oddělení `14`.
