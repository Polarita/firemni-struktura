# Sdílená firemní paměť (CoALA) a živý hlasový tok s jednatelem (prosinec 2026)

> **Stav:** **NASAZENO V PRODUKCI (`polarita-hq`)** · prosinec 2026  
> **Principy:** Čistá modulární architektura („kontejner = kancelář“), nulová nepodmíněná duplikace úkolů, nulové tajné hodnoty na disku nebo v repozitáři (`systemd-creds` + `tmpfs` `/run/...`), přísná autorizace mimo LLM.

---

## 1. Izolovaný kontejner firemní paměti (`memory` · `10.239.32.30`)

Kognitivní paměť je zcela oddělena od kontejneru `voice-agent` i od aplikací v samostatném Incus kontejneru `memory` (`Ubuntu 26.04.1 LTS`, síť `app_internal`, IP `10.239.32.30`, limit `1` vCPU, `512 MiB` RAM):

- **Služba:** `memory-service.service` ([memory_service.py](../nasazeni/produkce/memory_service.py), HTTP API na `10.239.32.30:8710`, autentizace hlavičkou `X-Memory-Token` z `tmpfs` `/run/memory-service/api-token`).
- **Tajemství:** Načítána správcem [memory_openbao.py](../nasazeni/produkce/memory_openbao.py) (`--require-openbao`) výhradně z nativní OpenBao AppRole `memory-svc` (`openbao-test`, KV v2 cesty `test/data/memory/api-token` a `test/data/memory/db-password`, zaregistrováno skriptem [zaregistruj-memory-openbao.py](../nasazeni/produkce/zaregistruj-memory-openbao.py)) do `tmpfs` (`/run/memory-service` a hostitelského `/run/polarita-memory`). Dočasná TPM2 kopie na `/etc` byla po převodu odstraněna.
- **Databáze a firewall (`zones.nft`):** V PostgreSQL (`postgres-test`, `10.239.33.12:5432`) běží vyhrazená databáze `db_memory` a role `memory_svc` (`scram-sha-256`, `hostssl`, `sslmode=require`). Síťově je povolen pouze provoz `10.239.32.30 -> 10.239.33.12:5432` a klientské volání z `polarita-hq` (`10.239.32.1`).
- **CoALA schéma ([memory_schema.sql](../nasazeni/produkce/memory_schema.sql)):**
  1. `memory_episodes` — epizodická paměť (`voice_call`, `voice_callback`, `paperclip_issue`, `decision`, `system`) s klasifikací důvěryhodnosti (`TRUST_OWNER_VOICE`, `TRUST_INTERNAL_AGENT`, `TRUST_UNTRUSTED`), kanceláří a vazbou `linked_issue_id`.
  2. `memory_facts` — bi-temporální sémantická paměť (`valid_from`, `valid_until`, `tx_from`, `tx_until`) umožňující verzovat a zneplatňovat fakta bez ztráty historie.
  3. `memory_audit_log` — neměnný záznam čtení, zápisů a zamítnutých pokusů.
- **Anti-poisoning a RBAC mimo LLM:**
  - `TRUST_UNTRUSTED` vstup (neznámý/neověřený externí volající) má **zakázaný zápis** do sémantické paměti (`HTTP 403`).
  - Privilegované kanceláře (`11` vedení, `16` finance/kancelář, `17` IT) mohou číst surové `voice_call` epizody; ostatní oddělení (`12`–`15`, `18`) dostávají na `voice_call` i cizí oddělení `HTTP 403`.
- **MCP vystavení pro všech 20 `ai` agentů ([polarita-agent-brana.py](../nasazeni/produkce/polarita-agent-brana.py) a [polarita-brana-mcp.py](../nasazeni/produkce/polarita-brana-mcp.py)):**
  - Přes unix socket `/run/pol-agent-brana/brana.sock` a uvnitř `paperclip-test` přes `/usr/local/bin/polarita-brana-mcp --all` je pro všech 20 `ai` agentů (vč. sekce 7 v `AGENTS.md`) registrován MCP nástroj `memory` se schopnostmi `recent_episodes`, `search_episodes`, `search_facts`, `record_fact` a s tvrdým RBAC vynucením na straně MCP i služby `memory`.

---

## 2. Jediný zdroj pravdy pro hlasové hovory a nástroje jednatele

Veškerá logika identity volajícího, zakládání úkolů i práce s pamětí leží v hostitelské službě `polarita-voice-hub.service` ([polarita_voice_hub.py](../nasazeni/produkce/polarita_voice_hub.py), `10.239.32.1:18212`); izolovaný kontejner `voice-agent` ([polarita_voice_agent.py](../nasazeni/produkce/polarita_voice_agent.py), `10.239.32.29`) nemá přístup k databázím, OpenBao ani ke Keycloaku.

1. **`POST /caller-context`:** Při hovoru na linkách `3101` (CEO) a `3602` (Recepce) ověří `polarita_voice_hub` telefonní číslo volajícího (`is_owner_phone`) striktně vůči aktivní osobě `STAT` v Keycloaku a jejímu ověřenému záložnímu cíli v `prijemci.json`. Pouze při shodě povolí živé executive nástroje a předá stručný přehled čerstvých epizod/úkolů.
2. **`POST /executive-activity` (`get_recent_executive_activity`):** Fail-closed kontrola (jakékoli jiné číslo nebo jiná linka než `3101`/`3602` končí `HTTP 403`). Vrací sloučený živý přehled z `memory`, `db_paperclip.issues` a `polarita_vlna34.voice_callbacks`.
3. **`POST /voice-case` (`create_or_update_voice_case`):** Jediný zdroj pravdy pro založení nebo doplnění případu během hovoru:
   - respektuje výslovné `target_agent_id` z hovoru (nepřepisuje jej pokusem regexu po skončení hovoru),
   - založí právě **1** Paperclip tiket (`db_paperclip.issues`) přes živé HTTP API Paperclipu v `paperclip-test` (`POST /api/companies/.../issues`, s okamžitým nativním probuzením agenta; při nedostupnosti API provede SQL zápis do `issues` i `agent_wakeup_requests` s `reason='issue_assigned'`) nebo přidá komentář do existujícího (`issue_comments`),
   - zapíše/aktualizuje `polarita_vlna34.voice_call_tasks` a epizodu v `memory`,
   - při `request_callback=true` a ověřeném jednateli (`TRUST_OWNER_VOICE`) vloží požadavek do `polarita_vlna34.voice_callbacks` (`PENDING_WORK`) a odešle okamžité potvrzení do Telegramu (`VOICE_BRIEF`).
4. **Deduplikace po zavěšení (`record_post_call_task`):** Po skončení hovoru převezme `active_voice_case` z proběhlého hovoru (příp. ze záznamu `voice_call_tasks`), nezakládá druhý duplicitní tiket a celý přepis připojí jako chronologický komentář ke stejnému tiketu + uloží epizodu do `memory`.

---

## 3. Event-driven zpětná volání (`voice_callbacks`) a Telegram `VOICE_BRIEF`

- **Tabulka:** `polarita_vlna34.voice_callbacks` v `db_erp_lhutnik` (schéma [vlna34_schema.sql](../nasazeni/produkce/vlna34_schema.sql)). **Decoupled Initiation:** tabulka neukládá žádné libovolné cílové telefonní číslo; dispečer vždy volá pouze registrovaný cíl role `STAT` v Keycloaku/`prijemci.json`.
- **Stavový stroj (`CallbackDispatcher` v `polarita_voice_hub.py`):**
  - `PENDING_WORK` → hlídá stav tiketu v `db_paperclip.issues`; po přechodu do `done` uloží `result_summary` a přepne na `READY_TO_DIAL` (u `cancelled`/`blocked` nebo neověřeného volajícího rovnou `FALLBACK_TELEGRAM`).
  - **Noční klid & Cooldown:** Mimo `P1` odkládá volání mezi `21:00` a `08:00` (`Europe/Prague`) s jednorázovým ranním avízem přes Telegram; mezi odchozími pokusy vynucuje `300 s` cooldown a nevolá, pokud je linka jednatele obsazena.
  - **`DIALING` → `4000-8005`:** Vygeneruje jednorázový `.call` soubor přes `polarita_ustredna.Pbx` na kontext `[polarita-agent-callback]` v `asterisk-test` se stereo `MixMonitor` a AudioSocket UUID `0000<agent>-0000-4000-8005-<hex12>`.
  - **`voice-agent` (`_run_outbound_callback_call`):** Načte výsledek z `GET /callback-context/<hex12>`, vede krátký hovor pod identitou řešitele (`target_agent_id`) a při zavěšení nahlásí `POST /callback-complete`.
  - **`DELIVERED` / `RETRY_WAIT` / `FALLBACK_TELEGRAM`:** Při úspěchu shrne výsledek a odešle stručný Telegram `VOICE_BRIEF`; po vyčerpání pokusů doručí kompletní výsledek přes [telegram_odesli.py](../nasazeni/produkce/telegram_odesli.py) (`druh="VOICE_BRIEF"`).

---

## 4. Doprovodné opravy stability a bezpečnosti (prosinec 2026)

1. **Paperclip `spawn E2BIG` ([oprav-paperclip-gemini-e2big.py](../nasazeni/produkce/oprav-paperclip-gemini-e2big.py)):** Omezena délka `wakePrompt` (`24 000` znaků) a celkového UTF-8 `--prompt` argumentu (`96 000` B) v adaptéru `@paperclipai/adapter-gemini-local`, aby velké prompty neshazovaly spouštění agentů chybou `Argument list too long`.
2. **`polarita-fect3d` (`sandbox-airgap`) ([polarita-fect3d-daemon.py](../nasazeni/produkce/polarita-fect3d-daemon.py)):** Opraveno mapování cest `.quarantine` na reálný airgap adresář `/var/spool/voice-in`; zadržené hovory z 20.–21. 12. úspěšně do-přepsány do `/srv/polarita/data/voice-transcripts/`.
3. **Oprávnění přepisů a portálu `/hovory`:** `_user_can_access_hovory` v [polarita_vlna34_portal.py](../nasazeni/produkce/polarita_vlna34_portal.py) opraveno na přísné fail-closed při prázdném profilu nebo chybějících skupinách; soubor `/var/lib/polarita-voice-agent/live-calls.jsonl` držen s právy `0640`.
